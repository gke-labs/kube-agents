/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

	http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"encoding/json"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// natsSubjectMatches reports whether a NATS subject pattern matches a literal
// subject: `*` is any one token, `>` one or more remaining tokens.
func natsSubjectMatches(pattern, subject string) bool {
	p := strings.Split(pattern, ".")
	s := strings.Split(subject, ".")
	for i, tok := range p {
		if tok == ">" {
			return len(s) > i
		}
		if i >= len(s) || (tok != "*" && tok != s[i]) {
			return false
		}
	}
	return len(p) == len(s)
}

func TestNATSSubjectMatches(t *testing.T) {
	subject := a2aSessionTurnEndSubject
	for pattern, want := range map[string]bool{
		">":                            true,
		"credential.>":                 true,
		"credential.session.>":         true,
		"credential.*.turnend":         true,
		"*.*.*":                        true,
		"credential.session.turnend":   true,
		"credential.session.turnend.>": false,
		"credential.session":           false,
		"credential.*":                 false,
		"a2a.>":                        false,
		"*.*":                          false,
		"*.*.*.*":                      false,
		"credential.session.turnends":  false,
	} {
		if got := natsSubjectMatches(pattern, subject); got != want {
			t.Errorf("natsSubjectMatches(%q, %q) = %v, want %v", pattern, subject, got, want)
		}
	}
}

// publishReaches says whether a publish allow/deny pair lets its holder
// publish the turn-end subject: an allow matches it and no deny does.
func publishReaches(allow, deny []string) bool {
	matches := func(list []string) bool {
		return slices.ContainsFunc(list, func(p string) bool { return natsSubjectMatches(p, a2aSessionTurnEndSubject) })
	}
	return matches(allow) && !matches(deny)
}

// The broker identity's grants, exactly (cron epic #4685, piece 4 widened
// them): it subscribes to the turn-end subject, the schedule answers and the
// task credential end subject, and
// publishes the schedule asks and its own inbox, nothing else, on the broker's own
// ServiceAccount, through the callout, in the gateway's account.
func TestTheBrokerIdentityHoldsTurnEndsAndScheduleAsksAlone(t *testing.T) {
	agent := identityTestAgent()
	var found []a2aIdentity
	for _, id := range a2aIdentities(agent) {
		if id.user == a2aBrokerBusUser {
			found = append(found, id)
		}
	}
	if len(found) != 1 {
		t.Fatalf("%d broker principals rendered, want 1", len(found))
	}
	id := found[0]
	switch {
	case !slices.Equal(id.subscribe, []string{a2aSessionTurnEndSubject, "credential.schedule.reply.>", "credential.task.end"}):
		t.Errorf("subscribe %q, want only %q, the schedule answers and %q", id.subscribe, a2aSessionTurnEndSubject, a2aTaskCredentialEndSubject)
	case !slices.Equal(id.publish, []string{"credential.schedule.ask.*", "_INBOX.broker.>"}):
		t.Errorf("publish %q, want only the schedule asks and its own inbox", id.publish)
	case len(id.denyPublish) != 0:
		t.Errorf("publish deny %q, want none: the allow is the whole surface", id.denyPublish)
	case len(id.denySubscribe) != 0 || id.narrowing != "" || id.credsKey != "":
		t.Errorf("deny-subscribe %q narrowing %q creds %q, want none", id.denySubscribe, id.narrowing, id.credsKey)
	case id.auth != a2aAuthCallout || id.account != a2aAccountControl:
		t.Errorf("auth %v account %q, want the callout and %q, the gateway's account", id.auth, id.account, a2aAccountControl)
	case id.serviceAccount != a2aServiceAccountName(agent.Namespace, agentServiceAccountName(agent)):
		t.Errorf("keyed on %q, want the broker's ServiceAccount", id.serviceAccount)
	}
	for _, s := range slices.Concat(id.publish, id.subscribe) {
		if strings.HasPrefix(s, "$JS.") {
			t.Errorf("it holds JetStream subject %q", s)
		}
	}
	if publishReaches(id.publish, id.denyPublish) {
		t.Error("the revocation principal may publish turn ends")
	}

	// And the map entry the callout mints from carries the same.
	doc, err := renderA2AAuthMap(agent, nil)
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range doc.Identities {
		if e.User != a2aBrokerBusUser {
			continue
		}
		if !slices.Equal(e.Grants.Subscribe, id.subscribe) || !slices.Equal(e.Grants.Publish, id.publish) ||
			!slices.Equal(e.Grants.DenyPublish, id.denyPublish) || len(e.Grants.DenySubscribe) != 0 {
			t.Errorf("map entry grants %+v differ from the identity's", e.Grants)
		}
		return
	}
	t.Fatal("the map carries no broker entry")
}

// An override of the broker's ServiceAccount that names another principal's
// account leaves the revocation entry out rather than breaking the map.
func TestACollidingBrokerServiceAccountLeavesTheRevocationEntryOut(t *testing.T) {
	agent := identityTestAgent()
	for _, sa := range []string{a2aVerifierName(agent), a2aSessionServiceAccountName(agent), webConsoleServiceAccountName(agent), "default"} {
		agent.Spec.Security = &agentv1alpha1.SecuritySpec{ServiceAccountName: sa}
		for _, id := range a2aIdentities(agent) {
			if id.user == a2aBrokerBusUser {
				t.Errorf("broker on %q: the revocation entry is rendered", sa)
			}
		}
		if _, _, err := buildA2AAuthMapConfigMaps(agent, nil, nil); err != nil {
			t.Errorf("broker on %q: %v", sa, err)
		}
	}
}

var (
	confQuoted       = regexp.MustCompile(`"([^"]*)"`)
	confExportImport = regexp.MustCompile(`\{\s*(?:stream|service):\s*"([^"]+)"`)
	// An import is a nested map, `{ stream: { account: X, subject: "..." }, to: "..." }`:
	// every quoted string on its line is a subject it carries (the import's own
	// subject, or a `to:` remap), so each is checked.
	confImport       = regexp.MustCompile(`\{\s*(?:stream|service):\s*\{[^\n]*`)
	confListSubjects = func(s string) []string {
		var out []string
		for _, m := range confQuoted.FindAllStringSubmatch(s, -1) {
			out = append(out, m[1])
		}
		return out
	}
)

// confPublish reads one static user's publish lists out of its rendered
// block. unrestricted is a block with no publish direction at all, which
// the server reads as publish anywhere in the account.
func confPublish(block string) (allow, deny []string, unrestricted bool) {
	i := strings.Index(block, "publish {")
	if i < 0 {
		return nil, nil, true
	}
	section := block[i:]
	if j := strings.Index(section, "subscribe {"); j >= 0 {
		section = section[:j]
	}
	if a := strings.Index(section, "allow = ["); a >= 0 {
		end := strings.Index(section[a:], "]")
		allow = confListSubjects(section[a : a+end])
	}
	if d := strings.Index(section, "deny = ["); d >= 0 {
		end := strings.Index(section[d:], "]")
		deny = confListSubjects(section[d : d+end])
	}
	return allow, deny, false
}

// Only the gateway may publish a session turn's end, across everything the
// operator renders: every static user in nats.conf (the callout's own and
// sys among them), every account export and import, every callout map entry
// in a default and a curator render, and every identity-map fixture the
// callout suite runs against (profiles, dispatcher, bus migration). Narrowed
// entries carry no grants here; what the callout derives for them is
// measured on a live server in a2a/authcallout
// (TestOnlyTheGatewayReachesTheBrokerPrincipal).
//
// sys is the one static user with no publish list, which the server reads as
// unrestricted within its account, $SYS. Its publishes cannot reach the
// gateway's account: no export or import names a subject the turn-end
// subject matches, asserted below. It is allowed by name, not by shape, so a
// second unrestricted user fails here.
func TestOnlyTheGatewayMayPublishSessionTurnEnds(t *testing.T) {
	withOperatorBusPrincipal(t)
	agent := authMapTestAgent()

	conf := string(buildA2ANATSConfigSecret(agent, a2aTestCreds(), a2aTestCalloutKeys(t), nil).Data["nats.conf"])
	users := a2aConfUserNames(a2aClusterBlockRe.ReplaceAllString(conf, ""))
	if !slices.Contains(users, a2aGatewayUser) || !slices.Contains(users, a2aCalloutConfUser) || !slices.Contains(users, a2aSysTestUser) {
		t.Fatalf("nats.conf users %v lack the gateway, the callout or sys", users)
	}
	for _, user := range users {
		allow, deny, unrestricted := confPublish(a2aConfUserBlock(t, conf, user))
		switch {
		case unrestricted && user == a2aSysTestUser:
			// $SYS; see above.
		case unrestricted:
			t.Errorf("static user %q has no publish list: it may publish anything, turn ends included", user)
		case user == a2aGatewayUser:
			if !publishReaches(allow, deny) {
				t.Errorf("the gateway's static user may not publish %s", a2aSessionTurnEndSubject)
			}
		case publishReaches(allow, deny):
			t.Errorf("static user %q may publish %s (allow %q, deny %q)", user, a2aSessionTurnEndSubject, allow, deny)
		}
	}
	imports := confImport.FindAllString(conf, -1)
	if len(imports) == 0 {
		t.Fatal("no account imports found in the rendered nats.conf; the import check would pass vacuously")
	}
	for _, line := range imports {
		for _, q := range confQuoted.FindAllStringSubmatch(line, -1) {
			if natsSubjectMatches(q[1], a2aSessionTurnEndSubject) {
				t.Errorf("an account import line carries %s across accounts: %s", a2aSessionTurnEndSubject, line)
			}
		}
	}
	for _, m := range confExportImport.FindAllStringSubmatch(conf, -1) {
		if natsSubjectMatches(m[1], a2aSessionTurnEndSubject) {
			t.Errorf("an account export or import of %q carries %s across accounts", m[1], a2aSessionTurnEndSubject)
		}
	}

	type entry struct {
		User      string `json:"user"`
		Narrowing string `json:"narrowing"`
		Grants    struct {
			Publish     []string `json:"publish"`
			DenyPublish []string `json:"denyPublish"`
		} `json:"grants"`
	}
	type doc struct {
		Identities []entry `json:"identities"`
	}
	maps := map[string][]entry{}
	render := func(name string) {
		d, err := renderA2AAuthMap(agent, []agentv1alpha1.AgentProfile{testAgentProfile(agent.Namespace, "auditor")})
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		body, err := json.Marshal(d)
		if err != nil {
			t.Fatal(err)
		}
		var parsed doc
		if err := json.Unmarshal(body, &parsed); err != nil {
			t.Fatal(err)
		}
		maps[name] = parsed.Identities
	}
	render("default render")
	t.Setenv(a2aCuratorEnvVar, "true")
	render("curator render")
	fixtures, err := filepath.Glob(filepath.Join(filepath.Dir(filepath.Clean(calloutFixturePath)), "rendered-identity-map*.json"))
	if err != nil || len(fixtures) < 5 {
		t.Fatalf("identity-map fixtures %v: %v", fixtures, err)
	}
	for _, path := range fixtures {
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		var parsed doc
		if err := json.Unmarshal(raw, &parsed); err != nil {
			t.Fatalf("%s: %v", path, err)
		}
		maps[filepath.Base(path)] = parsed.Identities
	}
	for name, ids := range maps {
		sawRevocations := false
		for _, e := range ids {
			if e.User == a2aBrokerBusUser {
				sawRevocations = true
			}
			if e.Narrowing == "" && len(e.Grants.Publish) == 0 {
				t.Errorf("%s: %q carries no publish allow; the callout refuses that, but this walk cannot vouch for it", name, e.User)
			}
			reaches := publishReaches(e.Grants.Publish, e.Grants.DenyPublish)
			if e.User == a2aGatewayUser {
				if !reaches {
					t.Errorf("%s: the gateway's callout entry may not publish %s", name, a2aSessionTurnEndSubject)
				}
				continue
			}
			if reaches {
				t.Errorf("%s: %q may publish %s (allow %q, deny %q)", name, e.User, a2aSessionTurnEndSubject, e.Grants.Publish, e.Grants.DenyPublish)
			}
		}
		// The migration's freeze admits its own principals alone, so its
		// fixture is the one map without the entry.
		if !sawRevocations && !strings.Contains(name, "migration") {
			t.Errorf("%s carries no broker entry", name)
		}
	}
}

// brokerWithSessionCredentials renders the broker Deployment with the session
// pods' cluster view on and, when public is non-empty, a session-signing key.
func brokerWithSessionCredentials(t *testing.T, public string) (*agentv1alpha1.PlatformAgent, *appsv1.Deployment) {
	t.Helper()
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	agent := a2aTestAgent()
	dep := buildCredentialProxyDeploymentForPlugins(agent, "hash", nil, allBrokerCallersOwned,
		credentialProxyProfileConfig{SessionSigningPublic: public}, false)
	return agent, dep
}

func revocationEnv(c corev1.Container, name string) (string, bool) {
	for _, e := range c.Env {
		if e.Name == name {
			return e.Value, true
		}
	}
	return "", false
}

// With session credentials on, the broker pod runs as the account the
// revocation principal is keyed on, projects a bus-audience token into the
// broker container, and carries the switch, the bus address and its CA.
func TestTheBrokerPresentsTheTokenTheRevocationPrincipalIsKeyedOn(t *testing.T) {
	agent, dep := brokerWithSessionCredentials(t, "CSESSIONKEY")
	spec := dep.Spec.Template.Spec
	var identity *a2aIdentity
	for _, id := range a2aIdentities(agent) {
		if id.user == a2aBrokerBusUser {
			cp := id
			identity = &cp
		}
	}
	if identity == nil {
		t.Fatal("no broker principal")
	}
	if want := a2aServiceAccountName(agent.Namespace, spec.ServiceAccountName); identity.serviceAccount != want {
		t.Errorf("the principal is keyed on %q; the broker pod presents %q", identity.serviceAccount, want)
	}
	var token *corev1.Volume
	for i, v := range spec.Volumes {
		if v.Name == a2aBusTokenVolume {
			token = &spec.Volumes[i]
		}
	}
	if token == nil || token.Projected == nil || len(token.Projected.Sources) != 1 ||
		token.Projected.Sources[0].ServiceAccountToken == nil ||
		token.Projected.Sources[0].ServiceAccountToken.Audience != a2aBusTokenAudience {
		t.Fatalf("the broker pod projects no a2a-bus token: %+v", token)
	}
	c := spec.Containers[0]
	if c.Name != credentialProxyContainerName {
		t.Fatalf("container %q", c.Name)
	}
	mounts := map[string]string{}
	for _, m := range c.VolumeMounts {
		mounts[m.Name] = m.MountPath
	}
	if mounts[a2aBusTokenVolume] != a2aBusTokenPath || mounts[a2aNATSCABundleVolumeName] == "" {
		t.Errorf("mounts %v lack the bus token at %s or the bus CA", mounts, a2aBusTokenPath)
	}
	if v, _ := revocationEnv(c, credentialProxySessionRevocationsEnvVar); v != "1" {
		t.Errorf("%s = %q, want 1", credentialProxySessionRevocationsEnvVar, v)
	}
	if v, _ := revocationEnv(c, credentialProxyNATSURLEnvVar); v != a2aNATSClientURL(agent) {
		t.Errorf("NATS_URL = %q, want %q", v, a2aNATSClientURL(agent))
	}
	if v, _ := revocationEnv(c, a2aNATSCAFileEnv); v != a2aNATSCAFile() {
		t.Errorf("NATS_CA_FILE = %q, want %q", v, a2aNATSCAFile())
	}
	// The inbox owner the revocation process reads (sessionrevoke.InboxOwner)
	// is the identity's user, from the same constant (#9149).
	if v, _ := revocationEnv(c, a2aBusUserEnv); v != identity.user || v != "broker" {
		t.Errorf("%s = %q, want the identity's user %q, broker", a2aBusUserEnv, v, identity.user)
	}
	doc, err := renderA2AAuthMap(agent, nil)
	if err != nil {
		t.Fatal(err)
	}
	inMap := false
	for _, e := range doc.Identities {
		if e.ServiceAccount == identity.serviceAccount {
			if v, _ := revocationEnv(c, a2aBusUserEnv); e.User != v {
				t.Errorf("the map's entry on the broker's ServiceAccount is %q; the broker's %s is %q", e.User, a2aBusUserEnv, v)
			}
			inMap = true
		}
	}
	if !inMap {
		t.Error("the map carries no entry on the broker's ServiceAccount")
	}
	// The check socket is in the container's own runtime emptyDir, which no
	// other container in the pod mounts.
	if len(spec.Containers) != 1 {
		t.Errorf("the broker pod has %d containers; the runtime directory would be shared", len(spec.Containers))
	}
	for _, ic := range spec.InitContainers {
		for _, m := range ic.VolumeMounts {
			if m.Name == "credential-proxy-runtime" {
				t.Errorf("init container %s mounts the runtime directory", ic.Name)
			}
		}
	}
	if mounts["credential-proxy-runtime"] != "/var/run/credential-proxy" {
		t.Errorf("the runtime directory is at %q, not where the check socket goes", mounts["credential-proxy-runtime"])
	}
	// The exec tier, built from this Deployment, carries none of it.
	exec := buildCredentialProxyExecTierDeployment(agent, dep.DeepCopy()).Spec.Template.Spec
	for _, v := range exec.Volumes {
		if v.Name == a2aBusTokenVolume || v.Name == a2aNATSCABundleVolumeName {
			t.Errorf("the exec tier keeps volume %s", v.Name)
		}
	}
	for _, c := range exec.Containers {
		for _, m := range c.VolumeMounts {
			if m.Name == a2aBusTokenVolume || m.Name == a2aNATSCABundleVolumeName {
				t.Errorf("the exec tier keeps mount %s", m.Name)
			}
		}
		for _, name := range []string{credentialProxySessionRevocationsEnvVar, credentialProxyNATSURLEnvVar, a2aNATSCAFileEnv, a2aBusUserEnv} {
			if _, ok := revocationEnv(c, name); ok {
				t.Errorf("the exec tier keeps %s", name)
			}
		}
	}
}

// Without a session-signing key, or without the cluster view, the broker
// carries none of it.
func TestTheBrokerRunsNoRevocationProcessWithoutSessionCredentials(t *testing.T) {
	_, dep := brokerWithSessionCredentials(t, "")
	spec := dep.Spec.Template.Spec
	for _, v := range spec.Volumes {
		if v.Name == a2aBusTokenVolume {
			t.Error("a bus token is projected with no session-signing key")
		}
	}
	for _, name := range []string{credentialProxySessionRevocationsEnvVar, credentialProxyNATSURLEnvVar, a2aNATSCAFileEnv, a2aBusUserEnv} {
		if _, ok := revocationEnv(spec.Containers[0], name); ok {
			t.Errorf("%s is rendered with no session-signing key", name)
		}
	}
}

// a2aSysTestUser is sysIdentity's user.
const a2aSysTestUser = "sys"

// The web console's ServiceAccount carries its bus principal (#9208): no
// profile or broker override may take the name, and no other identity is
// keyed on it.
func TestTheWebConsoleServiceAccountIsReservedAndKeysOnePrincipal(t *testing.T) {
	agent := identityTestAgent()
	sa := webConsoleServiceAccountName(agent)
	if sa != agent.Name+"-web-console" {
		t.Fatalf("webConsoleServiceAccountName = %q; the chart names it <agent>-web-console", sa)
	}
	if _, reserved := reservedProfileServiceAccounts(agent)[sa]; !reserved {
		t.Errorf("%s is not in reservedProfileServiceAccounts, so a profile or a broker override could claim it", sa)
	}
	var keyed []string
	for _, id := range a2aIdentities(agent) {
		if id.serviceAccount == a2aServiceAccountName(agent.Namespace, sa) {
			keyed = append(keyed, id.user)
		}
	}
	if !slices.Equal(keyed, []string{a2aWebConsoleBusUser}) {
		t.Errorf("principals keyed on %s = %v, want [%s]", sa, keyed, a2aWebConsoleBusUser)
	}
}
