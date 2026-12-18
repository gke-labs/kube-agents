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
	"slices"
	"strings"
	"testing"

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
				if !reads {
					t.Errorf("%s: the broker may not read %s", name, a2aTaskCredentialEndSubject)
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
