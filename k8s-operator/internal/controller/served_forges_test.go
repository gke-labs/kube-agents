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
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// TestServedForgesMatchTheSharedRows holds servedForgesJSON to the served
// column of tests/data/served_forge_keys.json, for the forge configuration of
// each row. The broker's registry is held to the same column for the same
// configuration (agents/platform/scripts/test_credential_proxy.py), so the
// value the gateway reads names the forges the broker builds.
func TestServedForgesMatchTheSharedRows(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "data", "served_forge_keys.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Cases []struct {
			Name   string                      `json:"name"`
			Forges []agentv1alpha1.BrokerForge `json:"forges"`
			Served []string                    `json:"served"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	checked := 0
	for _, c := range doc.Cases {
		if c.Served == nil {
			continue
		}
		want, _ := json.Marshal(c.Served)
		if got := servedForgesJSON(c.Forges); got != string(want) {
			t.Errorf("%s: servedForgesJSON = %s, want %s", c.Name, got, want)
		}
		checked++
	}
	if checked < 4 {
		t.Fatalf("%d rows with a served value, want the whole table", checked)
	}
}

// The operator owns the served_forges key: written from the forge
// configuration the broker is handed while the gateway runs the project
// recall, put back after an administrator's edit, and removed when the
// recall stops.
func TestReconcileGitopsStateServedForges(t *testing.T) {
	scheme := setupScheme()
	fakeClient := fake.NewClientBuilder().WithScheme(scheme).Build()
	r := &PlatformAgentReconciler{Client: fakeClient, Scheme: scheme, Recorder: record.NewFakeRecorder(8)}
	ctx := context.Background()
	t.Setenv(a2aCuratorEnvVar, "true")
	agent := gitlabAgent("gitlab-token")
	agent.ObjectMeta = metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"}
	agent.Spec.ProjectPlanner = &agentv1alpha1.ProjectPlannerSpec{Profile: "project-planner"}
	cmKey := client.ObjectKey{Name: "test-agent-gitops-state", Namespace: "test-ns"}
	get := func() *corev1.ConfigMap {
		t.Helper()
		var cm corev1.ConfigMap
		if err := fakeClient.Get(ctx, cmKey, &cm); err != nil {
			t.Fatalf("get: %v", err)
		}
		return &cm
	}
	reconcile := func() {
		t.Helper()
		if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
			t.Fatal(err)
		}
	}
	const both = `["github:github.com","gitlab:gitlab.com"]`

	reconcile()
	if got := get().Data[gitopsStateServedForgesKey]; got != both {
		t.Errorf("created with served_forges = %q, want %s", got, both)
	}
	// An administrator's edit, wider or narrower, is put back.
	for _, edit := range []string{`["github:github.com","gitlab:gitlab.com","gitea:git.example.com"]`, `[]`, `junk`} {
		cm := get()
		cm.Data[gitopsStateServedForgesKey] = edit
		if err := fakeClient.Update(ctx, cm); err != nil {
			t.Fatal(err)
		}
		reconcile()
		if got := get().Data[gitopsStateServedForgesKey]; got != both {
			t.Errorf("after an edit to %s, served_forges = %q, want %s", edit, got, both)
		}
	}
	// Removed with the administrator's edit too: the operator writes it back.
	cm := get()
	delete(cm.Data, gitopsStateServedForgesKey)
	if err := fakeClient.Update(ctx, cm); err != nil {
		t.Fatal(err)
	}
	reconcile()
	if got := get().Data[gitopsStateServedForgesKey]; got != both {
		t.Errorf("after the key was removed, served_forges = %q, want %s", got, both)
	}
	// A GitLab forge with no credential serves nothing, so the broker is
	// handed no configuration and builds GitHub at github.com alone.
	agent.Spec.Integration.Forges[1].CredentialsRef = nil
	reconcile()
	if got := get().Data[gitopsStateServedForgesKey]; got != `["github:github.com"]` {
		t.Errorf("with no GitLab credential, served_forges = %q, want github.com alone", got)
	}
	// With no planner the gateway reads nothing, and the key goes.
	agent.Spec.ProjectPlanner = nil
	reconcile()
	if got, ok := get().Data[gitopsStateServedForgesKey]; ok {
		t.Errorf("with no planner, served_forges = %q, want no key", got)
	}
}

// A gitops-state ConfigMap created for a planner install carries the key,
// and one for any other install doesn't.
func TestTheGitopsStateConfigMapCarriesServedForgesForAPlannerAlone(t *testing.T) {
	t.Setenv(a2aCuratorEnvVar, "true")
	agent := gitlabAgent("gitlab-token")
	if _, ok := buildGitopsStateConfigMap(agent).Data[gitopsStateServedForgesKey]; ok {
		t.Error("an install with no planner carries served_forges")
	}
	agent.Spec.ProjectPlanner = &agentv1alpha1.ProjectPlannerSpec{Profile: "project-planner"}
	if got := buildGitopsStateConfigMap(agent).Data[gitopsStateServedForgesKey]; got != `["github:github.com","gitlab:gitlab.com"]` {
		t.Errorf("served_forges = %q, want GitHub and gitlab.com", got)
	}
	t.Setenv(a2aCuratorEnvVar, "false")
	if _, ok := buildGitopsStateConfigMap(agent).Data[gitopsStateServedForgesKey]; ok {
		t.Error("an install with the curator off carries served_forges")
	}
}

// TestServedForgePathsMatchTheSharedRows holds servedForgePathsJSON to the
// served_paths column of tests/data/served_forge_keys.json, for the forge
// configuration of each row: each forge's allowedPaths as the broker is
// handed them, or null. The broker's parse is held to the same rows'
// broker column (agents/platform/scripts/test_credential_proxy.py), and the
// gateway reads the value back to the gateway column.
func TestServedForgePathsMatchTheSharedRows(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "data", "served_forge_keys.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Cases []struct {
			Name   string                      `json:"name"`
			Forges []agentv1alpha1.BrokerForge `json:"forges"`
			Paths  map[string][]string         `json:"served_paths"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	checked, restricted := 0, 0
	for _, c := range doc.Cases {
		if c.Paths == nil {
			continue
		}
		want, _ := json.Marshal(c.Paths)
		if got := servedForgePathsJSON(c.Forges); got != string(want) {
			t.Errorf("%s: servedForgePathsJSON = %s, want %s", c.Name, got, want)
		}
		for _, paths := range c.Paths {
			if paths != nil {
				restricted++
			}
		}
		checked++
	}
	if checked < 9 || restricted < 8 {
		t.Fatalf("%d rows with a served_paths value (%d restricted forges), want the whole table", checked, restricted)
	}
}

// Every forge servedForgesJSON names has a served_forge_paths entry, null
// where it carries no allowedPaths, and a second forge at an entry keeps the
// first's.
func TestServedForgePathsJSON(t *testing.T) {
	for name, c := range map[string]struct {
		forges []agentv1alpha1.BrokerForge
		want   string
	}{
		"no configuration": {nil, `{"github:github.com":null}`},
		"an empty allowedPaths": {[]agentv1alpha1.BrokerForge{
			{Provider: "github", Host: "ghe.example.com"},
			{Provider: "gitlab", Host: "gitlab.example.com", AllowedPaths: []string{}},
		}, `{"github:ghe.example.com":null,"gitlab:gitlab.example.com":null}`},
		"handed as written, keys sorted and folded": {[]agentv1alpha1.BrokerForge{
			{Provider: "github", Host: "github.com"},
			{Provider: " GitLab ", Host: "GitLab.Example.com", AllowedPaths: []string{"Zeta/sub", "acme"}},
			{Provider: "gitlab", Host: "gitlab.example.com", AllowedPaths: []string{"second"}},
			{Provider: "bitbucket", Host: "bitbucket.org", AllowedPaths: []string{"acme"}},
		}, `{"bitbucket:bitbucket.org":["acme"],"github:github.com":null,"gitlab:gitlab.example.com":["Zeta/sub","acme"]}`},
	} {
		if got := servedForgePathsJSON(c.forges); got != c.want {
			t.Errorf("%s: servedForgePathsJSON = %s, want %s", name, got, c.want)
		}
	}
}

// The operator owns served_forge_paths as it owns served_forges: written
// from the forge configuration the broker is handed while the gateway runs
// the project recall, put back after an administrator's edit or removal, and
// removed when the recall stops.
func TestReconcileGitopsStateServedForgePaths(t *testing.T) {
	scheme := setupScheme()
	fakeClient := fake.NewClientBuilder().WithScheme(scheme).Build()
	r := &PlatformAgentReconciler{Client: fakeClient, Scheme: scheme, Recorder: record.NewFakeRecorder(8)}
	ctx := context.Background()
	t.Setenv(a2aCuratorEnvVar, "true")
	agent := gitlabAgent("gitlab-token")
	agent.ObjectMeta = metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"}
	agent.Spec.ProjectPlanner = &agentv1alpha1.ProjectPlannerSpec{Profile: "project-planner"}
	cmKey := client.ObjectKey{Name: "test-agent-gitops-state", Namespace: "test-ns"}
	get := func() *corev1.ConfigMap {
		t.Helper()
		var cm corev1.ConfigMap
		if err := fakeClient.Get(ctx, cmKey, &cm); err != nil {
			t.Fatalf("get: %v", err)
		}
		return &cm
	}
	reconcile := func() {
		t.Helper()
		if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
			t.Fatal(err)
		}
	}
	want := servedForgePathsJSON(brokerForges(agent))
	var parsed map[string][]string
	if err := json.Unmarshal([]byte(want), &parsed); err != nil || len(parsed["gitlab:gitlab.com"]) == 0 || parsed["github:github.com"] != nil {
		t.Fatalf("the fixture's value %s (%v) restricts no GitLab path, or restricts GitHub", want, err)
	}

	reconcile()
	if got := get().Data[gitopsStateServedForgePathsKey]; got != want {
		t.Errorf("created with served_forge_paths = %q, want %s", got, want)
	}
	// An administrator's edit, wider or narrower, is put back.
	for _, edit := range []string{`{"github:github.com":null,"gitlab:gitlab.com":null}`, `{}`, `junk`} {
		cm := get()
		cm.Data[gitopsStateServedForgePathsKey] = edit
		if err := fakeClient.Update(ctx, cm); err != nil {
			t.Fatal(err)
		}
		reconcile()
		if got := get().Data[gitopsStateServedForgePathsKey]; got != want {
			t.Errorf("after an edit to %s, served_forge_paths = %q, want %s", edit, got, want)
		}
	}
	cm := get()
	delete(cm.Data, gitopsStateServedForgePathsKey)
	if err := fakeClient.Update(ctx, cm); err != nil {
		t.Fatal(err)
	}
	reconcile()
	if got := get().Data[gitopsStateServedForgePathsKey]; got != want {
		t.Errorf("after the key was removed, served_forge_paths = %q, want %s", got, want)
	}
	// No GitLab credential: the broker gets no configuration, github.com alone.
	agent.Spec.Integration.Forges[1].CredentialsRef = nil
	reconcile()
	if got := get().Data[gitopsStateServedForgePathsKey]; got != `{"github:github.com":null}` {
		t.Errorf("with no GitLab credential, served_forge_paths = %q, want github.com alone", got)
	}
	// With no planner the gateway reads nothing, and the key goes.
	agent.Spec.ProjectPlanner = nil
	reconcile()
	if got, ok := get().Data[gitopsStateServedForgePathsKey]; ok {
		t.Errorf("with no planner, served_forge_paths = %q, want no key", got)
	}
}

// A gitops-state ConfigMap created for a planner install is seeded with
// served_forge_paths, and one for any other install isn't.
func TestTheGitopsStateConfigMapCarriesServedForgePathsForAPlannerAlone(t *testing.T) {
	t.Setenv(a2aCuratorEnvVar, "true")
	agent := gitlabAgent("gitlab-token")
	if _, ok := buildGitopsStateConfigMap(agent).Data[gitopsStateServedForgePathsKey]; ok {
		t.Error("an install with no planner carries served_forge_paths")
	}
	agent.Spec.ProjectPlanner = &agentv1alpha1.ProjectPlannerSpec{Profile: "project-planner"}
	if got, want := buildGitopsStateConfigMap(agent).Data[gitopsStateServedForgePathsKey], servedForgePathsJSON(brokerForges(agent)); got != want || got == "" {
		t.Errorf("served_forge_paths = %q, want %s", got, want)
	}
	t.Setenv(a2aCuratorEnvVar, "false")
	if _, ok := buildGitopsStateConfigMap(agent).Data[gitopsStateServedForgePathsKey]; ok {
		t.Error("an install with the curator off carries served_forge_paths")
	}
}
