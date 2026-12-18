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
	"slices"
	"strconv"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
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
	if err != nil {
		t.Fatal(err)
	}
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
		// The broker reads the subject exactly where the map carries a
		// profile entry: the broker's profile callers, whose task
		// credentials it verifies (credentialProxyTaskRevocationsEnabled).
		profileEntries := slices.ContainsFunc(ids, func(e entry) bool { return e.Narrowing == a2aNarrowingProfile })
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
				if reads != profileEntries {
					t.Errorf("%s: the broker reads %s: %v; the map carries a profile entry: %v", name, a2aTaskCredentialEndSubject, reads, profileEntries)
				}
				if publishes {
					t.Errorf("%s: the broker may publish %s", name, a2aTaskCredentialEndSubject)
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
			for name, want := range map[string]string{
				credentialProxyNATSURLEnvVar: a2aNATSClientURL(agent),
				a2aNATSCAFileEnv:             a2aNATSCAFile(),
				a2aBusUserEnv:                a2aBrokerBusUser,
			} {
				if n := brokerEnvCount(c.Env, name); n != 1 {
					t.Errorf("%s rendered %d times, want once", name, n)
				}
				if v, _ := revocationEnv(c, name); v != want {
					t.Errorf("%s = %q, want %q", name, v, want)
				}
			}
			var token bool
			for _, v := range spec.Volumes {
				if v.Name == a2aBusTokenVolume {
					token = true
				}
			}
			if !token {
				t.Error("no bus token is projected for the revocation process")
			}
			exec := buildCredentialProxyExecTierDeployment(agent, dep.DeepCopy()).Spec.Template.Spec
			for _, ec := range exec.Containers {
				for _, name := range []string{credentialProxyTaskRevocationsEnvVar, credentialProxySessionRevocationsEnvVar, credentialProxyNATSURLEnvVar, a2aBusUserEnv} {
					if _, ok := revocationEnv(ec, name); ok {
						t.Errorf("the exec tier keeps %s", name)
					}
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
				if v.Name == a2aBusTokenVolume {
					t.Error("a bus token is projected")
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

// The map grants the broker the task credential end subject exactly when it
// carries a profile entry, and the grant is the last of its subscribe list.
func TestTheBrokersTaskEndGrantRendersWithProfileEntries(t *testing.T) {
	withOperatorBusPrincipal(t)
	agent := authMapTestAgent()
	broker := func(profiles []agentv1alpha1.AgentProfile) []string {
		d, err := renderA2AAuthMap(agent, profiles)
		if err != nil {
			t.Fatal(err)
		}
		for _, e := range d.Identities {
			if e.User == a2aBrokerBusUser {
				return e.Grants.Subscribe
			}
		}
		t.Fatal("no broker entry")
		return nil
	}
	if got := broker(nil); !slices.Equal(got, []string{a2aSessionTurnEndSubject, a2aScheduleReplyWildcard}) {
		t.Errorf("with no profile: subscribe %q", got)
	}
	if got := broker([]agentv1alpha1.AgentProfile{testAgentProfile(agent.Namespace, "auditor")}); !slices.Equal(got,
		[]string{"credential.session.turnend", "credential.schedule.reply.>", "credential.task.end"}) {
		t.Errorf("with a profile: subscribe %q", got)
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
			for _, e := range doc.Identities {
				if e.User == a2aBrokerBusUser {
					if got := slices.Contains(e.Grants.Subscribe, a2aTaskCredentialEndSubject); got != withProfile {
						t.Errorf("the broker reads %s: %v, want %v", a2aTaskCredentialEndSubject, got, withProfile)
					}
				}
			}
		})
	}
}
