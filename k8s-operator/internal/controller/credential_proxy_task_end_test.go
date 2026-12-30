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
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// reachesTaskEnd says whether an allow/deny pair reaches the task
// credential end subject: an allow matches it and no deny does.
func reachesTaskEnd(allow, deny []string) bool {
	matches := func(list []string) bool {
		return slices.ContainsFunc(list, func(p string) bool { return natsSubjectMatches(p, a2aTaskCredentialEndSubject) })
	}
	return matches(allow) && !matches(deny)
}

// The subject is the a2a module's lib.TaskCredentialEndSubject, spelled
// again here.
func TestTaskCredentialEndSubjectIsTheLibraryOne(t *testing.T) {
	if a2aTaskCredentialEndSubject != "credential.task.end" {
		t.Fatalf("a2aTaskCredentialEndSubject = %q", a2aTaskCredentialEndSubject)
	}
}

// The dispatcher's identity publishes the task credential end subject and
// does not subscribe to it, bucketed or not.
func TestTheDispatcherPublishesTaskCredentialEnds(t *testing.T) {
	agent := identityTestAgent()
	id := dispatcherIdentity(agent, agent.Namespace, nil, nil)
	if !slices.Contains(id.publish, a2aTaskCredentialEndSubject) {
		t.Errorf("the dispatcher's publish %q lacks %s", id.publish, a2aTaskCredentialEndSubject)
	}
	if slices.ContainsFunc(id.subscribe, func(p string) bool { return natsSubjectMatches(p, a2aTaskCredentialEndSubject) }) {
		t.Errorf("the dispatcher's subscribe %q reaches %s", id.subscribe, a2aTaskCredentialEndSubject)
	}
	for _, bucketed := range []string{"true", "false"} {
		t.Run("bucketed="+bucketed, func(t *testing.T) {
			t.Setenv(a2aDispatcherBucketedGrantsEnvVar, bucketed)
			e := dispatcherMapEntry(agent, []agentv1alpha1.AgentProfile{testAgentProfile(agent.Namespace, "auditor")}, nil, nil)
			if !reachesTaskEnd(e.Grants.Publish, e.Grants.DenyPublish) {
				t.Errorf("the dispatcher's map entry may not publish %s: %q", a2aTaskCredentialEndSubject, e.Grants.Publish)
			}
		})
	}
}

// Only the dispatcher may publish the task credential end subject, and only
// the broker identity subscribe to it: in the static nats.conf (no static
// user reaches it, and no export or import carries it across accounts), in
// the rendered map, and in every identity-map fixture the callout suite
// parses.
func TestOnlyTheDispatcherPublishesAndOnlyTheBrokerReadsTaskCredentialEnds(t *testing.T) {
	withOperatorBusPrincipal(t)
	agent := authMapTestAgent()

	conf := string(buildA2ANATSConfigSecret(agent, a2aTestCreds(), a2aTestCalloutKeys(t), nil).Data["nats.conf"])
	users := a2aConfUserNames(a2aClusterBlockRe.ReplaceAllString(conf, ""))
	if len(users) == 0 {
		t.Fatal("no nats.conf users")
	}
	for _, user := range users {
		allow, deny, unrestricted := confPublish(a2aConfUserBlock(t, conf, user))
		if unrestricted {
			if user != a2aSysTestUser {
				t.Errorf("static user %q has no publish list", user)
			}
			continue
		}
		if reachesTaskEnd(allow, deny) {
			t.Errorf("static user %q may publish %s (allow %q, deny %q)", user, a2aTaskCredentialEndSubject, allow, deny)
		}
	}
	for _, m := range confExportImport.FindAllStringSubmatch(conf, -1) {
		if natsSubjectMatches(m[1], a2aTaskCredentialEndSubject) {
			t.Errorf("an account export or import of %q carries %s across accounts", m[1], a2aTaskCredentialEndSubject)
		}
	}
	for _, line := range confImport.FindAllString(conf, -1) {
		for _, q := range confQuoted.FindAllStringSubmatch(line, -1) {
			if natsSubjectMatches(q[1], a2aTaskCredentialEndSubject) {
				t.Errorf("an account import line carries %s across accounts: %s", a2aTaskCredentialEndSubject, line)
			}
		}
	}

	type entry struct {
		User      string `json:"user"`
		Narrowing string `json:"narrowing"`
		Grants    struct {
			Publish       []string `json:"publish"`
			DenyPublish   []string `json:"denyPublish"`
			Subscribe     []string `json:"subscribe"`
			DenySubscribe []string `json:"denySubscribe"`
		} `json:"grants"`
	}
	type doc struct {
		Identities []entry `json:"identities"`
	}
	maps := map[string][]entry{}
	d, err := renderA2AAuthMap(agent, []agentv1alpha1.AgentProfile{testAgentProfile(agent.Namespace, "auditor")})
	if err != nil {
		t.Fatal(err)
	}
	bare, err := renderA2AAuthMap(agent, nil)
	if err != nil {
		t.Fatal(err)
	}
	bareBody, err := json.Marshal(bare)
	if err != nil {
		t.Fatal(err)
	}
	var bareDoc doc
	if err := json.Unmarshal(bareBody, &bareDoc); err != nil {
		t.Fatal(err)
	}
	maps["render with no profile"] = bareDoc.Identities
	body, err := json.Marshal(d)
	if err != nil {
		t.Fatal(err)
	}
	var rendered doc
	if err := json.Unmarshal(body, &rendered); err != nil {
		t.Fatal(err)
	}
	maps["render"] = rendered.Identities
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
		var sawDispatcher, sawBroker bool
		// Exactly one reader where the map carries a profile entry (the
		// broker's profile callers, whose task credentials it verifies):
		// the task reader's own entry where it is rendered (no session
		// view), else the broker. None without one.
		profileEntries := slices.ContainsFunc(ids, func(e entry) bool { return e.Narrowing == a2aNarrowingProfile })
		taskReader := slices.ContainsFunc(ids, func(e entry) bool { return e.User == a2aBrokerTaskEndsBusUser })
		if taskReader && !profileEntries {
			t.Errorf("%s: the task reader is rendered with no profile entry", name)
		}
		for _, e := range ids {
			publishes := reachesTaskEnd(e.Grants.Publish, e.Grants.DenyPublish)
			reads := reachesTaskEnd(e.Grants.Subscribe, e.Grants.DenySubscribe)
			switch e.User {
			case a2aDispatcherUser:
				sawDispatcher = true
				if !publishes {
					t.Errorf("%s: the dispatcher may not publish %s", name, a2aTaskCredentialEndSubject)
				}
				if reads {
					t.Errorf("%s: the dispatcher may read %s", name, a2aTaskCredentialEndSubject)
				}
			case a2aBrokerBusUser:
				sawBroker = true
				if want := profileEntries && !taskReader; reads != want {
					t.Errorf("%s: the broker reads %s: %v, want %v", name, a2aTaskCredentialEndSubject, reads, want)
				}
				if publishes {
					t.Errorf("%s: the broker may publish %s", name, a2aTaskCredentialEndSubject)
				}
			case a2aBrokerTaskEndsBusUser:
				if !reads || publishes {
					t.Errorf("%s: the task reader reads %s: %v, publishes it: %v", name, a2aTaskCredentialEndSubject, reads, publishes)
				}
			default:
				if publishes {
					t.Errorf("%s: %q may publish %s", name, e.User, a2aTaskCredentialEndSubject)
				}
				if reads {
					t.Errorf("%s: %q may read %s", name, e.User, a2aTaskCredentialEndSubject)
				}
			}
		}
		if strings.Contains(name, "migration") || strings.Contains(name, "before-9149") {
			continue
		}
		if !sawBroker {
			t.Errorf("%s carries no broker entry", name)
		}
		if !sawDispatcher && strings.Contains(name, "dispatcher") {
			t.Errorf("%s carries no dispatcher entry", name)
		}
	}
}

// brokerWithTaskCredentials renders the broker Deployment with profile
// callers and the task-signing key, and the session view on or off.
func brokerWithTaskCredentials(t *testing.T, sessionView bool, profiles credentialProxyProfileConfig) (*agentv1alpha1.PlatformAgent, *appsv1.Deployment) {
	t.Helper()
	t.Setenv(a2aSessionClusterViewEnvVar, strconv.FormatBool(sessionView))
	agent := a2aTestAgent()
	return agent, buildCredentialProxyDeploymentForPlugins(agent, "hash", nil, allBrokerCallersOwned, profiles, false)
}

// A broker that verifies task credentials runs the revocation process with
// its task half whatever the session view: the switch, the bus address, its
// CA and the identity's user, once each, and the bus token. With the session
// half on too, both switches and still one bus environment.
func TestTheBrokerRunsTheTaskHalfWheneverItVerifiesTaskCredentials(t *testing.T) {
	for _, tc := range []struct {
		name        string
		sessionView bool
		session     string
		session1    bool
	}{
		{"no session view", false, "", false},
		{"session view, no session key", true, "", false},
		{"session view and key", true, "CSESSIONKEY", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			profiles := profileBrokerConfig()
			profiles.SessionSigningPublic = tc.session
			agent, dep := brokerWithTaskCredentials(t, tc.sessionView, profiles)
			spec := dep.Spec.Template.Spec
			c := spec.Containers[0]
			if v, _ := revocationEnv(c, credentialProxyTaskRevocationsEnvVar); v != "1" {
				t.Errorf("%s = %q, want 1", credentialProxyTaskRevocationsEnvVar, v)
			}
			if _, ok := revocationEnv(c, credentialProxySessionRevocationsEnvVar); ok != tc.session1 {
				t.Errorf("%s rendered %v, want %v", credentialProxySessionRevocationsEnvVar, ok, tc.session1)
			}
			// Without the session view the task reader's identity, its
			// token alone; with it, the broker's identity and its token.
			wantEnv := map[string]string{
				credentialProxyNATSURLEnvVar: a2aNATSClientURL(agent),
				a2aNATSCAFileEnv:             a2aNATSCAFile(),
				a2aBusUserEnv:                a2aBrokerBusUser,
			}
			wantVolume, wantAudience, otherVolume, wantPath := a2aBusTokenVolume, a2aBusTokenAudience, a2aBrokerTaskEndsTokenVolume, a2aBusTokenPath
			if !tc.sessionView {
				wantEnv[a2aBusUserEnv] = a2aBrokerTaskEndsBusUser
				wantEnv[a2aBusTokenFileEnv] = a2aBrokerTaskEndsTokenPath + "/token"
				wantVolume, wantAudience, otherVolume, wantPath = a2aBrokerTaskEndsTokenVolume, a2aBrokerTaskEndsTokenAudience, a2aBusTokenVolume, a2aBrokerTaskEndsTokenPath
			} else if _, ok := revocationEnv(c, a2aBusTokenFileEnv); ok {
				t.Errorf("%s rendered with the session view", a2aBusTokenFileEnv)
			}
			for name, want := range wantEnv {
				if n := brokerEnvCount(c.Env, name); n != 1 {
					t.Errorf("%s rendered %d times, want once", name, n)
				}
				if v, _ := revocationEnv(c, name); v != want {
					t.Errorf("%s = %q, want %q", name, v, want)
				}
			}
			var token *corev1.Volume
			for i, v := range spec.Volumes {
				switch v.Name {
				case wantVolume:
					token = &spec.Volumes[i]
				case otherVolume:
					t.Errorf("volume %s is projected too", otherVolume)
				}
			}
			if token == nil || token.Projected == nil || token.Projected.Sources[0].ServiceAccountToken == nil ||
				token.Projected.Sources[0].ServiceAccountToken.Audience != wantAudience {
				t.Errorf("no %s token is projected for the revocation process: %+v", wantAudience, token)
			}
			mounted := false
			for _, m := range c.VolumeMounts {
				if m.Name == wantVolume && m.MountPath == wantPath {
					mounted = true
				}
				if m.Name == otherVolume {
					t.Errorf("mount %s is rendered too", otherVolume)
				}
			}
			if !mounted {
				t.Errorf("%s is not mounted at %s", wantVolume, wantPath)
			}
			exec := buildCredentialProxyExecTierDeployment(agent, dep.DeepCopy()).Spec.Template.Spec
			for _, ec := range exec.Containers {
				for _, name := range []string{credentialProxyTaskRevocationsEnvVar, credentialProxySessionRevocationsEnvVar, credentialProxyNATSURLEnvVar, a2aBusUserEnv, a2aBusTokenFileEnv} {
					if _, ok := revocationEnv(ec, name); ok {
						t.Errorf("the exec tier keeps %s", name)
					}
				}
				for _, m := range ec.VolumeMounts {
					if m.Name == a2aBusTokenVolume || m.Name == a2aBrokerTaskEndsTokenVolume {
						t.Errorf("the exec tier keeps mount %s", m.Name)
					}
				}
			}
			for _, v := range exec.Volumes {
				if v.Name == a2aBusTokenVolume || v.Name == a2aBrokerTaskEndsTokenVolume {
					t.Errorf("the exec tier keeps volume %s", v.Name)
				}
			}
		})
	}
}

// With no profile caller, or no task-signing key, the broker runs no task
// half, and with no session half either no process at all.
func TestTheBrokerRunsNoTaskHalfWithoutTaskCredentials(t *testing.T) {
	noKey := profileBrokerConfig()
	noKey.TaskSigningPublic = ""
	for name, profiles := range map[string]credentialProxyProfileConfig{
		"no profile caller": {TaskSigningPublic: testTaskSigningPublic},
		"no signing key":    noKey,
	} {
		t.Run(name, func(t *testing.T) {
			_, dep := brokerWithTaskCredentials(t, false, profiles)
			spec := dep.Spec.Template.Spec
			for _, v := range spec.Volumes {
				if v.Name == a2aBusTokenVolume || v.Name == a2aBrokerTaskEndsTokenVolume {
					t.Errorf("bus token %s is projected", v.Name)
				}
			}
			for _, name := range []string{credentialProxyTaskRevocationsEnvVar, credentialProxySessionRevocationsEnvVar, credentialProxyNATSURLEnvVar, a2aBusUserEnv} {
				if _, ok := revocationEnv(spec.Containers[0], name); ok {
					t.Errorf("%s is rendered", name)
				}
			}
		})
	}
}

// With the session view, the map grants the broker the task credential end
// subject exactly when it carries a profile entry, as the last of its
// subscribe list, and renders no task reader. Without it, the broker's entry
// is unchanged and the task reader's own entry carries the subject: on the
// broker's ServiceAccount and its own audience, subscribing to the subject
// and its own inbox and publishing on its own inbox, nothing else.
func TestTheTaskEndGrantRendersOnTheBrokerOrTheTaskReader(t *testing.T) {
	withOperatorBusPrincipal(t)
	agent := authMapTestAgent()
	auditor := []agentv1alpha1.AgentProfile{testAgentProfile(agent.Namespace, "auditor")}
	entries := func(profiles []agentv1alpha1.AgentProfile) map[string]a2aAuthMapIdentity {
		d, err := renderA2AAuthMap(agent, profiles)
		if err != nil {
			t.Fatal(err)
		}
		out := map[string]a2aAuthMapIdentity{}
		for _, e := range d.Identities {
			out[e.User] = e
		}
		return out
	}
	base := []string{a2aSessionTurnEndSubject, a2aScheduleReplyWildcard}
	for _, view := range []bool{true, false} {
		t.Run("session view "+strconv.FormatBool(view), func(t *testing.T) {
			t.Setenv(a2aSessionClusterViewEnvVar, strconv.FormatBool(view))
			none := entries(nil)
			if got := none[a2aBrokerBusUser].Grants.Subscribe; !slices.Equal(got, base) {
				t.Errorf("with no profile: broker subscribe %q", got)
			}
			if _, ok := none[a2aBrokerTaskEndsBusUser]; ok {
				t.Error("with no profile: the task reader is rendered")
			}
			some := entries(auditor)
			broker := some[a2aBrokerBusUser]
			if !slices.Equal(broker.Grants.Publish, []string{"credential.schedule.ask.*", "_INBOX.broker.>"}) || broker.Audience != "" {
				t.Errorf("with a profile: broker publish %q audience %q", broker.Grants.Publish, broker.Audience)
			}
			reader, rendered := some[a2aBrokerTaskEndsBusUser]
			if view {
				if want := []string{"credential.session.turnend", "credential.schedule.reply.>", "credential.task.end"}; !slices.Equal(broker.Grants.Subscribe, want) {
					t.Errorf("with a profile: broker subscribe %q", broker.Grants.Subscribe)
				}
				if rendered {
					t.Error("the task reader is rendered with the session view")
				}
				return
			}
			if !slices.Equal(broker.Grants.Subscribe, base) {
				t.Errorf("with a profile, no session view: broker subscribe %q", broker.Grants.Subscribe)
			}
			if !rendered {
				t.Fatal("no task reader with a profile and no session view")
			}
			want := a2aAuthMapIdentity{
				ServiceAccount: broker.ServiceAccount, Audience: a2aBrokerTaskEndsTokenAudience,
				User: "broker-taskends", Account: a2aAccountControl,
				Grants: a2aAuthMapGrants{Publish: []string{"_INBOX.broker-taskends.>"}, Subscribe: []string{"credential.task.end", "_INBOX.broker-taskends.>"}},
			}
			if !reflect.DeepEqual(reader, want) {
				t.Errorf("the task reader's entry is %+v, want %+v", reader, want)
			}
		})
	}
	for _, id := range a2aIdentities(agent) {
		if id.user == a2aBrokerBusUser && slices.Contains(id.subscribe, a2aTaskCredentialEndSubject) {
			t.Error("the broker identity's own grants carry the task subject; the map adds it")
		}
	}
}

// One install with a bound profile and no session view, read as the
// reconciler reads it: the broker's profile config turns on the task half,
// and the callout map rendered from the same profiles grants the broker the
// subject. With no profile, neither.
func TestAnInstallWithTaskSigningAndNoSessionViewRunsTheTaskHalf(t *testing.T) {
	t.Setenv(a2aSessionClusterViewEnvVar, "false")
	withOperatorBusPrincipal(t)
	scheme := setupScheme()
	ctx := context.Background()
	for _, withProfile := range []bool{true, false} {
		t.Run(strconv.FormatBool(withProfile), func(t *testing.T) {
			agent := a2aTestAgent()
			agent.UID = "agent-uid"
			objs := []client.Object{agent, profileNamespaceObject(agent)}
			var bound []agentv1alpha1.AgentProfile
			if withProfile {
				profile := testAgentProfile(agent.Namespace, "auditor")
				objs = append(objs, &profile)
				bound = append(bound, profile)
			}
			cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).Build()
			r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
			cfg, err := r.credentialProxyProfileConfigFor(ctx, agent)
			if err != nil {
				t.Fatal(err)
			}
			dep := buildCredentialProxyDeploymentForPlugins(agent, "hash", nil, allBrokerCallersOwned, cfg, false)
			c := dep.Spec.Template.Spec.Containers[0]
			v, on := revocationEnv(c, credentialProxyTaskRevocationsEnvVar)
			if on != withProfile || (on && v != "1") {
				t.Errorf("%s = %q (rendered %v), want rendered %v", credentialProxyTaskRevocationsEnvVar, v, on, withProfile)
			}
			if _, ok := revocationEnv(c, credentialProxySessionRevocationsEnvVar); ok {
				t.Errorf("%s rendered with no session view", credentialProxySessionRevocationsEnvVar)
			}
			doc, err := renderA2AAuthMap(agent, bound)
			if err != nil {
				t.Fatal(err)
			}
			reader := false
			for _, e := range doc.Identities {
				switch e.User {
				case a2aBrokerBusUser:
					if slices.Contains(e.Grants.Subscribe, a2aTaskCredentialEndSubject) {
						t.Errorf("the broker reads %s with no session view", a2aTaskCredentialEndSubject)
					}
				case a2aBrokerTaskEndsBusUser:
					reader = slices.Contains(e.Grants.Subscribe, a2aTaskCredentialEndSubject) && e.Audience == a2aBrokerTaskEndsTokenAudience
				}
			}
			if reader != withProfile {
				t.Errorf("the task reader reads %s: %v, want %v", a2aTaskCredentialEndSubject, reader, withProfile)
			}
			for _, v := range dep.Spec.Template.Spec.Volumes {
				if v.Name == a2aBusTokenVolume {
					t.Error("the broker identity's token is mounted with no session view")
				}
			}
		})
	}
}

// The callout is started with every extra audience a map entry is keyed on:
// a token for the task reader's audience is otherwise refused before the
// map is read.
func TestTheCalloutAcceptsTheTaskReadersAudience(t *testing.T) {
	t.Setenv(a2aSessionClusterViewEnvVar, "false")
	withOperatorBusPrincipal(t)
	agent := authMapTestAgent()
	dep := buildA2ACalloutDeployment(agent, "", 1)
	var extras []string
	for _, c := range dep.Spec.Template.Spec.Containers {
		for _, e := range c.Env {
			if e.Name == "A2A_TOKEN_EXTRA_AUDIENCES" {
				extras = strings.Split(e.Value, ",")
			}
		}
	}
	d, err := renderA2AAuthMap(agent, []agentv1alpha1.AgentProfile{testAgentProfile(agent.Namespace, "auditor")})
	if err != nil {
		t.Fatal(err)
	}
	seen := false
	for _, e := range d.Identities {
		if e.Audience == "" {
			continue
		}
		seen = true
		if !slices.Contains(extras, e.Audience) {
			t.Errorf("entry %q is keyed on audience %q, which the callout's extra audiences %q leave out", e.User, e.Audience, extras)
		}
	}
	if !seen {
		t.Fatal("no entry keyed on an extra audience was rendered")
	}
}

// With profile entries and the session view on, the broker's own identity
// reads the task subject and the narrow task reader isn't rendered: the
// combination no rendered fixture holds. Not parallel: the session view is
// read from the operator's environment.
func TestWithTheSessionViewTheBrokerReadsTaskCredentialEnds(t *testing.T) {
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	agent := authMapTestAgent()
	d, err := renderA2AAuthMap(agent, []agentv1alpha1.AgentProfile{testAgentProfile(agent.Namespace, "auditor")})
	if err != nil {
		t.Fatal(err)
	}
	body, err := json.Marshal(d)
	if err != nil {
		t.Fatal(err)
	}
	var rendered struct {
		Identities []struct {
			User   string `json:"user"`
			Grants struct {
				Publish       []string `json:"publish"`
				DenyPublish   []string `json:"denyPublish"`
				Subscribe     []string `json:"subscribe"`
				DenySubscribe []string `json:"denySubscribe"`
			} `json:"grants"`
		} `json:"identities"`
	}
	if err := json.Unmarshal(body, &rendered); err != nil {
		t.Fatal(err)
	}
	var brokerReads, dispatcherPublishes bool
	for _, e := range rendered.Identities {
		reads := reachesTaskEnd(e.Grants.Subscribe, e.Grants.DenySubscribe)
		publishes := reachesTaskEnd(e.Grants.Publish, e.Grants.DenyPublish)
		switch e.User {
		case a2aBrokerTaskEndsBusUser:
			t.Errorf("the task reader is rendered with the session view on")
		case a2aBrokerBusUser:
			brokerReads = reads
			if publishes {
				t.Errorf("the broker may publish %s", a2aTaskCredentialEndSubject)
			}
		case a2aDispatcherUser:
			dispatcherPublishes = publishes
			if reads {
				t.Errorf("the dispatcher may read %s", a2aTaskCredentialEndSubject)
			}
		default:
			if reads || publishes {
				t.Errorf("%s reaches %s (read %v, publish %v)", e.User, a2aTaskCredentialEndSubject, reads, publishes)
			}
		}
	}
	if !brokerReads {
		t.Errorf("the broker doesn't read %s with the session view on", a2aTaskCredentialEndSubject)
	}
	if !dispatcherPublishes {
		t.Errorf("the dispatcher may not publish %s", a2aTaskCredentialEndSubject)
	}
}
