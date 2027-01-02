// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package controller

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// declaredReposAgent is a PlatformAgent on one github.com forge in the
// test-org organisation, declaring repos.
func declaredReposAgent(name string, repos ...agentv1alpha1.RepositorySpec) *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
				Forges:       []agentv1alpha1.ForgeSpec{{Name: "github", Namespace: "test-org"}},
				Repositories: repos,
			}},
			Harness: &agentv1alpha1.HarnessSpec{ProjectID: "test-project", Location: "us-central1", ClusterName: "test-cluster"},
		},
	}
}

func declaredRepo(repository, role string) agentv1alpha1.RepositorySpec {
	return agentv1alpha1.RepositorySpec{Forge: "github", Repository: repository, Role: role}
}

// reconciledGitopsState runs reconcileGitopsStateConfigMap for agent over a
// stored ConfigMap holding data, and returns the ConfigMap after it.
func reconciledGitopsState(t *testing.T, agent *agentv1alpha1.PlatformAgent, data map[string]string, extra ...client.Object) (*corev1.ConfigMap, client.Client, *PlatformAgentReconciler) {
	t.Helper()
	scheme := setupScheme()
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: agent.Name + "-gitops-state", Namespace: agent.Namespace},
		Data:       data,
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(append([]client.Object{agent, cm}, extra...)...).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	if err := r.reconcileGitopsStateConfigMap(context.Background(), agent); err != nil {
		t.Fatalf("reconcileGitopsStateConfigMap() = %v", err)
	}
	got := &corev1.ConfigMap{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(cm), got); err != nil {
		t.Fatal(err)
	}
	return got, cl, r
}

// The decision for a repository the spec declares with role context while
// managed_repos holds it, hand-added or left from an earlier role: the spec's
// role decides and the entry is removed. This test alone holds that decision
// (declaredContextLeavesManagedRepos).
func TestARepositoryDeclaredContextLeavesManagedRepos(t *testing.T) {
	agent := declaredReposAgent("moved",
		declaredRepo("infra-v2", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("infra", agentv1alpha1.RepositoryRoleContext))
	got, cl, r := reconciledGitopsState(t, agent, map[string]string{
		"managed_repos": `[{"type":"github","url":"https://github.com/test-org/infra"}]`,
		"gitops_repo":   `{"type":"github","url":"https://github.com/test-org/infra"}`,
	})
	if want := `[{"type":"github","url":"https://github.com/test-org/infra-v2"}]`; got.Data["managed_repos"] != want {
		t.Errorf("managed_repos = %s, expected %s", got.Data["managed_repos"], want)
	}
	if want := `[{"type":"github","url":"https://github.com/test-org/infra"}]`; got.Data["context_repos"] != want {
		t.Errorf("context_repos = %s, expected %s", got.Data["context_repos"], want)
	}
	if want := `{"type":"github","url":"https://github.com/test-org/infra-v2"}`; got.Data["gitops_repo"] != want {
		t.Errorf("gitops_repo = %s, expected %s", got.Data["gitops_repo"], want)
	}

	// A second pass over the result writes nothing.
	before := got.ResourceVersion
	if err := r.reconcileGitopsStateConfigMap(context.Background(), agent); err != nil {
		t.Fatalf("second reconcileGitopsStateConfigMap() = %v", err)
	}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(got), got); err != nil {
		t.Fatal(err)
	}
	if got.ResourceVersion != before {
		t.Errorf("a second reconcile rewrote the ConfigMap")
	}
}

func TestManagedReposWithoutDeclaredContext(t *testing.T) {
	if !declaredContextLeavesManagedRepos {
		t.Skip("a repository declared context stays in managed_repos")
	}
	const declared = `[{"type":"github","url":"https://github.com/test-org/infra"}]`
	gitlab := `[{"type":"gitlab","url":"https://gitlab.example.com/group/infra"}]`
	tests := []struct {
		name    string
		stored  string
		context string
		managed string
		want    string
	}{
		{name: "the declared spelling", stored: declared, want: `[]`},
		{name: "a .git suffix", stored: `[{"type":"github","url":"https://github.com/test-org/infra.git"}]`, want: `[]`},
		{name: "a remote", stored: `[{"type":"github","url":"git@github.com:test-org/infra.git"}]`, want: `[]`},
		{name: "a bare owner/name", stored: `[{"type":"github","url":"test-org/infra"}]`, want: `[]`},
		// The broker's write gate lowercases the host and the path.
		{name: "another case", stored: `[{"type":"github","url":"https://github.com/Test-Org/Infra"}]`, want: `[]`},
		{name: "another repository", stored: `[{"type":"github","url":"https://github.com/test-org/apps"}]`},
		{name: "another type", stored: `[{"type":"gitlab","url":"https://github.com/test-org/infra"}]`},
		{name: "another host", stored: `[{"type":"gitlab","url":"https://gitlab.com/group/infra"}]`, context: gitlab},
		{name: "a self-managed host", stored: gitlab, context: gitlab, want: `[]`},
		{name: "a spelling the agent skips", stored: `[{"type":"github","url":"https://www.github.com/test-org/infra"}]`},
		{
			name:   "the entries that stay keep their content and order",
			stored: `[{"type":"github","url":"https://github.com/test-org/a","note":"kept"}, {"type":"github","url":"https://github.com/test-org/infra"}, {"type":"github","url":""}, {"type":"github","url":"https://github.com/test-org/b"}]`,
			want:   `[{"type":"github","url":"https://github.com/test-org/a","note":"kept"},{"type":"github","url":""},{"type":"github","url":"https://github.com/test-org/b"}]`,
		},
		// The broker reads no entry here, and the operator's own parser, which
		// the minter policy sync reads, reads the declared repository.
		{name: "keys in another letter case", stored: `[{"Type":"github","URL":"https://github.com/test-org/infra"}]`, want: `[]`},
		{name: "a list that does not parse", stored: `[{"type":"github","url":"https://github.com/test-org/infra"}`},
		{name: "a value that is not a list", stored: `null`},
		{name: "an empty value", stored: ``},
		{name: "no context repository declared", stored: declared, context: `-`},
		// Two declarations of one repository never add and remove it in turn.
		{name: "also declared as managed, in another case", stored: `[{"type":"github","url":"https://github.com/Test-Org/Infra"}]`, managed: `[{"type":"github","url":"https://github.com/Test-Org/Infra"}]`},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			seed := map[string]string{"context_repos": declared, "managed_repos": tc.managed}
			if tc.context == "-" {
				delete(seed, "context_repos")
			} else if tc.context != "" {
				seed["context_repos"] = tc.context
			}
			got, removed := managedReposWithoutDeclaredContext(tc.stored, seed)
			if tc.want == "" {
				if len(removed) > 0 || got != tc.stored {
					t.Errorf("got %s, removed %v; expected the list left as it is", got, removed)
				}
				return
			}
			if len(removed) == 0 || got != tc.want {
				t.Errorf("got %s, removed %v; expected %s", got, removed, tc.want)
			}
		})
	}
}

// A reconcile that removes entries says so in one Event, naming them by the
// position each had and never by value; a pass that removes nothing emits
// none.
func TestARemovalIsReportedInOneEvent(t *testing.T) {
	if !declaredContextLeavesManagedRepos {
		t.Skip("a repository declared context stays in managed_repos")
	}
	scheme := setupScheme()
	agent := declaredReposAgent("evented",
		declaredRepo("infra-v2", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("infra", agentv1alpha1.RepositoryRoleContext),
		declaredRepo("docs", agentv1alpha1.RepositoryRoleContext))
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "evented-gitops-state", Namespace: "test-ns"},
		Data: map[string]string{
			"managed_repos": `[{"type":"github","url":"https://github.com/test-org/infra-v2"},{"type":"github","url":"https://github.com/test-org/infra"}]`,
		},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, cm).Build()
	recorder := record.NewFakeRecorder(8)
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: recorder}
	pass := func() []string {
		t.Helper()
		if err := r.reconcileGitopsStateConfigMap(context.Background(), agent); err != nil {
			t.Fatalf("reconcileGitopsStateConfigMap() = %v", err)
		}
		var events []string
		for len(recorder.Events) > 0 {
			events = append(events, <-recorder.Events)
		}
		return events
	}

	events := pass()
	want := "Warning ManagedRepositoryRemoved Removed 1 repository from the pull-request list (managed_repos[1]) because spec.integration.repositories declares it read-only (role: context). " +
		"An entry added to the list by hand for such a repository is removed again each time. " +
		"To allow pull requests there, set its role to managed in spec.integration.repositories."
	if len(events) != 1 || events[0] != want {
		t.Fatalf("events = %q, expected the one event %q", events, want)
	}
	if events := pass(); len(events) != 0 {
		t.Errorf("a pass that removed nothing emitted %q", events)
	}

	// Two entries added back by hand are removed again, in one event.
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(cm), cm); err != nil {
		t.Fatal(err)
	}
	cm.Data["managed_repos"] = `[{"type":"github","url":"https://x:ghp_notarealtoken@github.com/test-org/docs"},{"type":"github","url":"https://github.com/test-org/infra-v2"},{"type":"github","url":"https://github.com/test-org/infra"}]`
	if err := cl.Update(context.Background(), cm); err != nil {
		t.Fatal(err)
	}
	events = pass()
	if len(events) != 1 || !strings.Contains(events[0], "Removed 2 repositories from the pull-request list (managed_repos[0], managed_repos[2]) because") {
		t.Fatalf("events = %q, expected one event naming both positions", events)
	}
	if strings.Contains(events[0], "ghp_") || strings.Contains(events[0], "github.com") {
		t.Errorf("event %q quotes an entry's value", events[0])
	}
}

// A context declaration that validation refuses is not seeded, so it removes
// nothing.
func TestARefusedContextDeclarationRemovesNothing(t *testing.T) {
	agent := declaredReposAgent("refused",
		declaredRepo("infra-v2", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("infra", agentv1alpha1.RepositoryRoleContext))
	agent.Spec.Integration.Repositories[1].Forge = "undeclared"
	const stored = `[{"type":"github","url":"https://github.com/test-org/infra"}]`
	got, _, _ := reconciledGitopsState(t, agent, map[string]string{"managed_repos": stored})
	if !strings.Contains(got.Data["managed_repos"], "test-org/infra\"") {
		t.Errorf("managed_repos = %s, expected the entry of the refused declaration kept", got.Data["managed_repos"])
	}
}

// A role that moves back puts the repository in managed_repos again, and
// keeps its context_repos entry with what an administrator added to it.
func TestARoleMovedBackToGitOpsIsSeededAgain(t *testing.T) {
	agent := declaredReposAgent("back", declaredRepo("infra", agentv1alpha1.RepositoryRoleGitOps))
	const pinned = `[{"type":"github","url":"https://github.com/test-org/infra","ref":"release"}]`
	got, _, _ := reconciledGitopsState(t, agent, map[string]string{"managed_repos": `[]`, "context_repos": pinned})
	if want := `[{"type":"github","url":"https://github.com/test-org/infra"}]`; got.Data["managed_repos"] != want {
		t.Errorf("managed_repos = %s, expected %s", got.Data["managed_repos"], want)
	}
	if got.Data["context_repos"] != pinned {
		t.Errorf("context_repos = %s, expected it untouched", got.Data["context_repos"])
	}
}

// The token minter policy of a removed repository goes from the write scope
// to the read-only one in the same pass.
func TestARemovedManagedEntryLosesItsWritePolicyInTheSamePass(t *testing.T) {
	if !declaredContextLeavesManagedRepos {
		t.Skip("a repository declared context stays in managed_repos")
	}
	agent := declaredReposAgent("minted",
		declaredRepo("infra-v2", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("infra", agentv1alpha1.RepositoryRoleContext))
	minterCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "github-token-minter-config",
			Namespace:   "test-ns",
			Annotations: map[string]string{AnnotationManagedMinterKeys: "infra.yaml"},
		},
		Data: map[string]string{
			"default.yaml": minterTemplateWithReadScope,
			"infra.yaml":   renderRepoPolicy(minterTemplateWithReadScope, []string{"infra"}),
		},
	}
	_, cl, _ := reconciledGitopsState(t, agent, map[string]string{
		"managed_repos": `[{"type":"github","url":"https://github.com/test-org/infra"}]`,
	}, minterCM)
	got := &corev1.ConfigMap{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(minterCM), got); err != nil {
		t.Fatal(err)
	}
	scopes := minterPolicyScopes(t, got.Data["infra.yaml"])
	if _, hasWrite := scopes["platform-agent-scope"]; hasWrite || len(scopes) != 1 {
		t.Errorf("infra.yaml scopes = %v, expected the read scope alone", scopes)
	}
	if _, hasWrite := minterPolicyScopes(t, got.Data["infra-v2.yaml"])["platform-agent-scope"]; !hasWrite {
		t.Errorf("infra-v2.yaml has no write scope")
	}
}

func TestManagedReposNotDeclaredMessage(t *testing.T) {
	declaring := declaredReposAgent("warned",
		declaredRepo("infra", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("apps", agentv1alpha1.RepositoryRoleManaged),
		declaredRepo("docs", agentv1alpha1.RepositoryRoleContext))
	entry := func(repo string) string {
		return `{"type":"github","url":"https://github.com/test-org/` + repo + `"}`
	}
	list := func(entries ...string) string { return "[" + strings.Join(entries, ",") + "]" }
	const secret = "ghp_notarealtoken"

	declaringProject := declaredReposAgent("project",
		declaredRepo("infra", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("records", agentv1alpha1.RepositoryRoleProject))
	noIntegration := declaredReposAgent("none")
	noIntegration.Spec.Integration = nil
	noRepositories := declaredReposAgent("chat-only")
	alias := declaredReposAgent("alias")
	alias.Spec.Integration.IntegrationSpec = agentv1alpha1.IntegrationSpec{
		GitHub: &agentv1alpha1.GitHubSpec{GitRepo: "https://github.com/test-org/infra"},
	}
	refused := declaredReposAgent("refused", declaredRepo("infra", agentv1alpha1.RepositoryRoleGitOps))
	refused.Spec.Integration.Repositories[0].Forge = "undeclared"

	tests := []struct {
		name      string
		agent     *agentv1alpha1.PlatformAgent
		stored    string
		wantKnown bool
		want      []string
	}{
		{name: "every entry declared", agent: declaring, stored: list(entry("infra"), entry("apps")), wantKnown: true},
		{name: "a declared entry in another spelling and case", agent: declaring, stored: `[{"type":"github","url":"git@github.com:Test-Org/Infra.git"}]`, wantKnown: true},
		{
			name: "an entry the spec does not name", agent: declaring, stored: list(entry("infra"), entry("old")), wantKnown: true,
			want: []string{"ConfigMap warned-gitops-state holds 1 managed_repos entry that spec.integration.repositories does not declare with role gitops, managed or project: managed_repos[1]. "},
		},
		{
			name: "one entry is 'it'", agent: declaring, stored: list(entry("old")), wantKnown: true,
			want: []string{"The agent can open pull requests on it and holds write access to it. "},
		},
		{
			name: "several entries are 'them'", agent: declaring, stored: list(entry("old"), entry("older")), wantKnown: true,
			want: []string{"The agent can open pull requests on them and holds write access to them. "},
		},
		// Declared, and the broker refuses every write to a project repository.
		{name: "an entry the spec declares as project", agent: declaringProject, stored: list(entry("infra"), entry("records")), wantKnown: true},
		{
			name: "a blank entry does not shift the positions, and the value is not quoted", agent: declaring, wantKnown: true,
			stored: `[{"type":"github","url":""},{"type":"github","url":"https://x:` + secret + `@github.com/test-org/old"}]`,
			want:   []string{"managed_repos[1]"},
		},
		{
			name: "more than three", agent: declaring, wantKnown: true,
			stored: list(entry("a"), entry("infra"), entry("b"), entry("c"), entry("d"), entry("e")),
			want:   []string{"holds 5 managed_repos entries", ": managed_repos[0], managed_repos[2], managed_repos[3] and 2 more. "},
		},
		{name: "the deprecated alias names its one repository", agent: alias, stored: list(entry("infra"), entry("old")), wantKnown: true, want: []string{"managed_repos[1]"}},
		{name: "no integration", agent: noIntegration, stored: list(entry("old")), wantKnown: true},
		{name: "no repository declared", agent: noRepositories, stored: list(entry("old")), wantKnown: true},
		{name: "an empty list", agent: declaring, stored: `[]`, wantKnown: true},
		{name: "no list", agent: declaring, stored: ``, wantKnown: true},
		{name: "a list that does not parse", agent: declaring, stored: `[{`},
		{name: "a refused git integration", agent: refused, stored: list(entry("old"))},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			msg, known := managedReposNotDeclaredMessage(tc.agent, tc.agent.Name+"-gitops-state", tc.stored)
			if known != tc.wantKnown {
				t.Fatalf("known = %v, expected %v (message %q)", known, tc.wantKnown, msg)
			}
			if len(tc.want) == 0 && msg != "" {
				t.Errorf("message = %q, expected none", msg)
			}
			for _, want := range tc.want {
				if !strings.Contains(msg, want) {
					t.Errorf("message %q does not contain %q", msg, want)
				}
			}
			if strings.Contains(msg, secret) || strings.Contains(msg, "github.com/") {
				t.Errorf("message %q quotes an entry's value", msg)
			}
		})
	}
}

// The status pass can read the ConfigMap as it was before the pass's own
// update. An entry the reconcile removes is then still in the list it reads,
// and the condition does not name it: it names what the list holds once the
// removal is applied, at the positions of that list.
func TestTheConditionDoesNotNameAnEntryTheReconcileRemoves(t *testing.T) {
	agent := declaredReposAgent("stale",
		declaredRepo("infra", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("docs", agentv1alpha1.RepositoryRoleContext))
	entry := func(repo string) string {
		return `{"type":"github","url":"https://github.com/test-org/` + repo + `"}`
	}
	msg, known := managedReposNotDeclaredMessage(agent, "stale-gitops-state", "["+entry("docs")+","+entry("infra")+"]")
	if !known {
		t.Fatal("known = false")
	}
	if declaredContextLeavesManagedRepos {
		if msg != "" {
			t.Errorf("message = %q, expected none for an entry the reconcile removes", msg)
		}
	} else if !strings.Contains(msg, "managed_repos[0]") {
		t.Errorf("message = %q, expected the entry that stays named", msg)
	}
	msg, _ = managedReposNotDeclaredMessage(agent, "stale-gitops-state", "["+entry("docs")+","+entry("infra")+","+entry("old")+"]")
	want := ": managed_repos[2]. "
	if declaredContextLeavesManagedRepos {
		want = ": managed_repos[1]. "
	}
	if !strings.Contains(msg, want) {
		t.Errorf("message = %q, expected it to contain %q", msg, want)
	}
}

// On a GitHub Enterprise Server install the condition reads an entry on the
// install's host, as the broker does there: a stored spelling only the
// broker's key matches is the repository the spec declares managed, and is
// not named. An entry for another repository on that host is.
func TestTheConditionReadsAnEntryOnTheGitHubEnterpriseHost(t *testing.T) {
	agent := declaredReposAgent("enterprise",
		declaredRepo("infra", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("apps", agentv1alpha1.RepositoryRoleManaged))
	agent.Spec.Integration.Forges = []agentv1alpha1.ForgeSpec{{Name: "github", Provider: "github", Host: "ghe.example.com", Namespace: "test-org"}}
	entry := func(repo string) string {
		return `{"type":"github","url":"https://ghe.example.com/test-org/` + repo + `?tab=readme"}`
	}
	msg, known := managedReposNotDeclaredMessage(agent, "enterprise-gitops-state", "["+entry("apps")+"]")
	if !known {
		t.Fatal("known = false")
	}
	if msg != "" {
		t.Errorf("message = %q, expected none for the repository the spec declares managed", msg)
	}
	msg, _ = managedReposNotDeclaredMessage(agent, "enterprise-gitops-state", "["+entry("apps")+","+entry("old")+"]")
	if !strings.Contains(msg, "holds 1 managed_repos entry that") || !strings.Contains(msg, ": managed_repos[1]. ") {
		t.Errorf("message = %q, expected it to name managed_repos[1] alone", msg)
	}
}

// The credential broker's _parse_repos_json reads the keys `type` and `url`
// exactly; the operator's parser matches a key in any letter case and keeps
// the one written last. The condition names an element when either reader
// reads it as a repository the spec does not declare, so a second key in
// capitals does not hide the entry the broker grants a write on.
func TestTheConditionNamesAnEntryEitherReaderReadsAsNotDeclared(t *testing.T) {
	agent := declaredReposAgent("twins",
		declaredRepo("infra", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("apps", agentv1alpha1.RepositoryRoleManaged))
	const (
		infra = `{"type":"github","url":"https://github.com/test-org/infra"}`
		named = "ConfigMap twins-gitops-state holds 1 managed_repos entry that spec.integration.repositories does not declare with role gitops, managed or project: managed_repos[1]. "
	)
	for _, c := range []struct {
		name    string
		element string
		want    string
	}{
		{
			name:    "the broker reads an undeclared url, the operator a declared URL in capitals",
			element: `{"type":"github","url":"https://github.com/test-org/rogue","URL":"https://github.com/test-org/infra"}`,
			want:    named,
		},
		{
			name:    "the broker reads an undeclared url, the operator a blank URL in capitals",
			element: `{"type":"github","url":"https://github.com/test-org/rogue","URL":""}`,
			want:    named,
		},
		{
			name:    "the broker reads an undeclared entry, the operator a blank TYPE in capitals",
			element: `{"type":"github","url":"https://github.com/test-org/rogue","TYPE":""}`,
			want:    named,
		},
		{
			name:    "the broker reads a declared url, the operator an undeclared URL in capitals",
			element: `{"type":"github","url":"https://github.com/test-org/infra","URL":"https://github.com/test-org/rogue"}`,
			want:    named,
		},
		{
			name:    "only the operator reads the entry, from keys in capitals",
			element: `{"TYPE":"github","URL":"https://github.com/test-org/rogue"}`,
			want:    named,
		},
		{
			name:    "both readers read a declared repository",
			element: `{"type":"github","url":"https://github.com/test-org/infra","URL":"https://github.com/test-org/apps"}`,
		},
		{
			name:    "neither reader reads an entry",
			element: `{"type":"github","url":"","URL":""}`,
		},
	} {
		t.Run(c.name, func(t *testing.T) {
			stored := "[" + infra + "," + c.element + "]"
			if _, err := parseManagedRepos(stored); err != nil {
				t.Fatalf("parseManagedRepos(%s) = %v; the list is to be one CorruptManagedRepos does not report", stored, err)
			}
			msg, known := managedReposNotDeclaredMessage(agent, "twins-gitops-state", stored)
			if !known {
				t.Fatalf("known = false (message %q)", msg)
			}
			if c.want == "" && msg != "" {
				t.Errorf("message = %q, expected none", msg)
			}
			if !strings.Contains(msg, c.want) {
				t.Errorf("message = %q, expected it to contain %q", msg, c.want)
			}
		})
	}
}

// Only role context removes an entry: a repository the spec declares with
// role project stays in managed_repos, where the broker refuses its writes.
func TestARepositoryDeclaredProjectStaysInManagedRepos(t *testing.T) {
	agent := declaredReposAgent("project",
		declaredRepo("infra", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("records", agentv1alpha1.RepositoryRoleProject))
	const stored = `[{"type":"github","url":"https://github.com/test-org/infra"},{"type":"github","url":"https://github.com/test-org/records"}]`
	got, _, _ := reconciledGitopsState(t, agent, map[string]string{"managed_repos": stored})
	if got.Data["managed_repos"] != stored {
		t.Errorf("managed_repos = %s, expected it untouched: %s", got.Data["managed_repos"], stored)
	}
	if want := `[{"type":"github","url":"https://github.com/test-org/records"}]`; got.Data["project_repos"] != want {
		t.Errorf("project_repos = %s, expected %s", got.Data["project_repos"], want)
	}
}

// A role move adds the new gitops repository at the front of the list in the
// pass that removes the former one. The Event names the removed entry by the
// position it had in the ConfigMap as the reconcile read it, where a person
// saw it, not by the one it had after the addition.
func TestARoleMoveNamesTheRemovedEntryWhereItWasStored(t *testing.T) {
	if !declaredContextLeavesManagedRepos {
		t.Skip("a repository declared context stays in managed_repos")
	}
	scheme := setupScheme()
	agent := declaredReposAgent("role-move",
		declaredRepo("infra-v2", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("infra", agentv1alpha1.RepositoryRoleContext))
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "role-move-gitops-state", Namespace: "test-ns"},
		Data: map[string]string{
			"managed_repos": `[{"type":"github","url":"https://github.com/test-org/infra"},{"type":"github","url":"https://github.com/test-org/apps"}]`,
		},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, cm).Build()
	recorder := record.NewFakeRecorder(8)
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: recorder}
	if err := r.reconcileGitopsStateConfigMap(context.Background(), agent); err != nil {
		t.Fatalf("reconcileGitopsStateConfigMap() = %v", err)
	}
	got := &corev1.ConfigMap{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(cm), got); err != nil {
		t.Fatal(err)
	}
	if want := `[{"type":"github","url":"https://github.com/test-org/infra-v2"},{"type":"github","url":"https://github.com/test-org/apps"}]`; got.Data["managed_repos"] != want {
		t.Errorf("managed_repos = %s, expected %s", got.Data["managed_repos"], want)
	}
	want := "Warning ManagedRepositoryRemoved Removed 1 repository from the pull-request list (managed_repos[0]) because spec.integration.repositories declares it read-only (role: context). " +
		"An entry added to the list by hand for such a repository is removed again each time. " +
		"To allow pull requests there, set its role to managed in spec.integration.repositories."
	if len(recorder.Events) != 1 {
		t.Fatalf("recorded %d events, expected one", len(recorder.Events))
	}
	if event := <-recorder.Events; event != want {
		t.Errorf("event = %q, expected %q", event, want)
	}
}

// The Event follows the write: a reconcile whose ConfigMap update fails has
// removed nothing, and records no Event.
func TestAFailedUpdateRecordsNoRemovalEvent(t *testing.T) {
	if !declaredContextLeavesManagedRepos {
		t.Skip("a repository declared context stays in managed_repos")
	}
	scheme := setupScheme()
	agent := declaredReposAgent("failing",
		declaredRepo("infra-v2", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("infra", agentv1alpha1.RepositoryRoleContext))
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "failing-gitops-state", Namespace: "test-ns"},
		Data:       map[string]string{"managed_repos": `[{"type":"github","url":"https://github.com/test-org/infra"}]`},
	}
	base := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, cm).Build()
	cl := interceptor.NewClient(base, interceptor.Funcs{
		Update: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
			return apierrors.NewServiceUnavailable("apiserver is restarting")
		},
	})
	recorder := record.NewFakeRecorder(8)
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: recorder}
	if err := r.reconcileGitopsStateConfigMap(context.Background(), agent); err == nil {
		t.Fatal("reconcileGitopsStateConfigMap() = nil, expected the update's error")
	}
	if len(recorder.Events) != 0 {
		t.Errorf("a failed update recorded %q", <-recorder.Events)
	}
}

// An update that removes nothing records no removal Event: one that adds a
// declared repository and writes the gitops_repo key.
func TestAnUpdateThatOnlyAddsRecordsNoRemovalEvent(t *testing.T) {
	scheme := setupScheme()
	agent := declaredReposAgent("adding",
		declaredRepo("infra", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("docs", agentv1alpha1.RepositoryRoleContext))
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "adding-gitops-state", Namespace: "test-ns"},
		Data:       map[string]string{"managed_repos": `[{"type":"github","url":"https://github.com/test-org/apps"}]`},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, cm).Build()
	recorder := record.NewFakeRecorder(8)
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: recorder}
	if err := r.reconcileGitopsStateConfigMap(context.Background(), agent); err != nil {
		t.Fatalf("reconcileGitopsStateConfigMap() = %v", err)
	}
	got := &corev1.ConfigMap{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(cm), got); err != nil {
		t.Fatal(err)
	}
	if want := `[{"type":"github","url":"https://github.com/test-org/infra"},{"type":"github","url":"https://github.com/test-org/apps"}]`; got.Data["managed_repos"] != want {
		t.Fatalf("managed_repos = %s, expected the update to add the gitops repository: %s", got.Data["managed_repos"], want)
	}
	if len(recorder.Events) != 0 {
		t.Errorf("an update that removed nothing recorded %q", <-recorder.Events)
	}
}

// The reconcile writes the condition for an entry the spec does not name,
// keeps the entry, leaves Ready and Degraded to the workload, and removes the
// condition once the entry is gone.
func TestReconcileReportsManagedReposTheSpecDoesNotDeclare(t *testing.T) {
	scheme := setupScheme()
	agent := declaredReposAgent("undeclared", declaredRepo("infra-v2", agentv1alpha1.RepositoryRoleGitOps))
	const handAdded = `{"type":"github","url":"https://github.com/test-org/by-hand"}`
	state := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "undeclared-gitops-state", Namespace: "test-ns"},
		Data: map[string]string{
			"managed_repos": `[{"type":"github","url":"https://github.com/test-org/infra-v2"},` + handAdded + `]`,
		},
	}
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, state, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: "undeclared", Namespace: "test-ns"}}
	ctx := context.Background()
	reconcile := func() *agentv1alpha1.PlatformAgent {
		t.Helper()
		for range 2 {
			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatalf("Reconcile() = %v", err)
			}
		}
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, req.NamespacedName, got); err != nil {
			t.Fatalf("get agent: %v", err)
		}
		return got
	}

	got := reconcile()
	if err := cl.Get(ctx, client.ObjectKeyFromObject(state), state); err != nil {
		t.Fatal(err)
	}
	if want := `[{"type":"github","url":"https://github.com/test-org/infra-v2"},` + handAdded + `]`; state.Data["managed_repos"] != want {
		t.Errorf("managed_repos = %s, expected %s", state.Data["managed_repos"], want)
	}
	cond := meta.FindStatusCondition(got.Status.Conditions, managedReposNotDeclaredConditionType)
	if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != managedReposNotDeclaredReason {
		t.Fatalf("%s = %v, expected True/%s", managedReposNotDeclaredConditionType, cond, managedReposNotDeclaredReason)
	}
	if !strings.Contains(cond.Message, "managed_repos[1]") || strings.Contains(cond.Message, "by-hand") {
		t.Errorf("message %q: expected the kept entry named by its position alone", cond.Message)
	}
	if degraded := meta.FindStatusCondition(got.Status.Conditions, "Degraded"); degraded != nil && degraded.Status == metav1.ConditionTrue {
		t.Errorf("Degraded = %v; the condition does not degrade the agent", degraded)
	}

	// A pass over unchanged state writes no status.
	before := got.ResourceVersion
	if again := reconcile(); again.ResourceVersion != before {
		t.Errorf("a pass over unchanged state rewrote the PlatformAgent")
	}

	state.Data["managed_repos"] = `[{"type":"github","url":"https://github.com/test-org/infra-v2"}]`
	if err := cl.Update(ctx, state); err != nil {
		t.Fatal(err)
	}
	if cond := meta.FindStatusCondition(reconcile().Status.Conditions, managedReposNotDeclaredConditionType); cond != nil {
		t.Errorf("%s = %v after the entry was removed, expected it absent", managedReposNotDeclaredConditionType, cond)
	}
}

// A stored entry in a spelling the credential broker reads and the operator's
// own parser refuses is the declared repository all the same: declared
// context, it leaves managed_repos with its Event, and declared managed, the
// condition does not call it undeclared.
func TestASpellingOnlyTheBrokerReadsIsTheDeclaredRepository(t *testing.T) {
	if !declaredContextLeavesManagedRepos {
		t.Skip("declaredContextLeavesManagedRepos is false: nothing is removed")
	}
	for _, spelling := range []string{
		"https://github.com/test-org/%s?tab=readme",
		"https://github.com/test-org/%s#readme",
		"user:x@github.com:test-org/%s.git",
		"git+ssh://github.com/test-org/%s",
	} {
		t.Run(spelling, func(t *testing.T) {
			agent := declaredReposAgent("spelled",
				declaredRepo("infra", agentv1alpha1.RepositoryRoleGitOps),
				declaredRepo("apps", agentv1alpha1.RepositoryRoleManaged),
				declaredRepo("docs", agentv1alpha1.RepositoryRoleContext))
			stored, err := json.Marshal([]agentv1alpha1.ManagedRepoEntry{
				{Type: "github", URL: "https://github.com/test-org/infra"},
				{Type: "github", URL: fmt.Sprintf(spelling, "docs")},
				{Type: "github", URL: fmt.Sprintf(spelling, "apps")},
				// Read by the broker as another repository: it stays, and is named.
				{Type: "github", URL: fmt.Sprintf(spelling, "docs-v2")},
			})
			if err != nil {
				t.Fatal(err)
			}
			scheme := setupScheme()
			cm := &corev1.ConfigMap{
				ObjectMeta: metav1.ObjectMeta{Name: "spelled-gitops-state", Namespace: agent.Namespace},
				Data:       map[string]string{"managed_repos": string(stored)},
			}
			recorder := record.NewFakeRecorder(4)
			r := &PlatformAgentReconciler{
				Client:   fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, cm).Build(),
				Scheme:   scheme,
				Recorder: recorder,
			}
			if err := r.reconcileGitopsStateConfigMap(context.Background(), agent); err != nil {
				t.Fatalf("reconcileGitopsStateConfigMap() = %v", err)
			}
			got := &corev1.ConfigMap{}
			if err := r.Get(context.Background(), client.ObjectKeyFromObject(cm), got); err != nil {
				t.Fatal(err)
			}
			kept, err := json.Marshal([]agentv1alpha1.ManagedRepoEntry{
				{Type: "github", URL: "https://github.com/test-org/infra"},
				{Type: "github", URL: fmt.Sprintf(spelling, "apps")},
				{Type: "github", URL: fmt.Sprintf(spelling, "docs-v2")},
				// The add path compares as the operator's parser reads, so it
				// seeds the declared spelling beside the stored one.
				{Type: "github", URL: "https://github.com/test-org/apps"},
			})
			if err != nil {
				t.Fatal(err)
			}
			if got.Data["managed_repos"] != string(kept) {
				t.Errorf("managed_repos = %s, expected %s", got.Data["managed_repos"], kept)
			}
			select {
			case event := <-recorder.Events:
				if !strings.Contains(event, "ManagedRepositoryRemoved") || !strings.Contains(event, "(managed_repos[1])") {
					t.Errorf("event = %q, expected one ManagedRepositoryRemoved naming managed_repos[1]", event)
				}
			default:
				t.Error("no Event for the removed entry")
			}
			// The condition agrees with the removal, before it and after it:
			// only the entry that is another repository is undeclared.
			for name, list := range map[string]string{"as stored": string(stored), "as written": got.Data["managed_repos"]} {
				msg, known := managedReposNotDeclaredMessage(agent, cm.Name, list)
				if !known || !strings.Contains(msg, "holds 1 managed_repos entry that") {
					t.Errorf("%s: message = %q, known = %v; expected the one entry the spec does not declare", name, msg, known)
				}
			}
			if msg, _ := managedReposNotDeclaredMessage(agent, cm.Name, got.Data["managed_repos"]); !strings.Contains(msg, ": managed_repos[2]. ") {
				t.Errorf("message = %q, expected it to name managed_repos[2]", msg)
			}
		})
	}
}

// The same on Azure DevOps, whose clone and web URLs hold a `/_git/` the
// broker reads the repository without: a stored URL with `/_git/` and a
// `?version=` query, which the operator's own parser refuses, is the declared
// repository. Declared context, it leaves managed_repos with its Event, and
// declared managed, the condition does not call it undeclared.
func TestAnAzureDevOpsURLWithGitSegmentAndQueryIsTheDeclaredRepository(t *testing.T) {
	if !declaredContextLeavesManagedRepos {
		t.Skip("declaredContextLeavesManagedRepos is false: nothing is removed")
	}
	const spelling = "https://dev.azure.com/myorg/myproj/_git/%s?version=GBmain"
	azure := func(url string) agentv1alpha1.ManagedRepoEntry {
		return agentv1alpha1.ManagedRepoEntry{Type: "azure-devops", URL: url}
	}
	agent := declaredReposAgent("azure",
		agentv1alpha1.RepositorySpec{Forge: "ado", Repository: "gitops", Role: agentv1alpha1.RepositoryRoleGitOps},
		agentv1alpha1.RepositorySpec{Forge: "ado", Repository: "apps", Role: agentv1alpha1.RepositoryRoleManaged},
		agentv1alpha1.RepositorySpec{Forge: "ado", Repository: "infra", Role: agentv1alpha1.RepositoryRoleContext})
	agent.Spec.Integration.Forges = []agentv1alpha1.ForgeSpec{{
		Name: "ado", Provider: "azure-devops", Namespace: "myorg/myproj", CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "ado-token"},
	}}
	stored, err := json.Marshal([]agentv1alpha1.ManagedRepoEntry{
		azure("https://dev.azure.com/myorg/myproj/gitops"),
		azure(fmt.Sprintf(spelling, "infra")),
		azure(fmt.Sprintf(spelling, "apps")),
		// Read by the broker as another repository: it stays, and is named.
		azure(fmt.Sprintf(spelling, "infra-v2")),
	})
	if err != nil {
		t.Fatal(err)
	}
	scheme := setupScheme()
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "azure-gitops-state", Namespace: agent.Namespace},
		Data:       map[string]string{"managed_repos": string(stored)},
	}
	recorder := record.NewFakeRecorder(4)
	r := &PlatformAgentReconciler{
		Client:   fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, cm).Build(),
		Scheme:   scheme,
		Recorder: recorder,
	}
	if err := r.reconcileGitopsStateConfigMap(context.Background(), agent); err != nil {
		t.Fatalf("reconcileGitopsStateConfigMap() = %v", err)
	}
	got := &corev1.ConfigMap{}
	if err := r.Get(context.Background(), client.ObjectKeyFromObject(cm), got); err != nil {
		t.Fatal(err)
	}
	if want := `[{"type":"azure-devops","url":"https://dev.azure.com/myorg/myproj/infra"}]`; got.Data["context_repos"] != want {
		t.Errorf("context_repos = %s, expected %s", got.Data["context_repos"], want)
	}
	kept, err := json.Marshal([]agentv1alpha1.ManagedRepoEntry{
		azure("https://dev.azure.com/myorg/myproj/gitops"),
		azure(fmt.Sprintf(spelling, "apps")),
		azure(fmt.Sprintf(spelling, "infra-v2")),
		// The add path compares as the operator's parser reads, so it seeds
		// the declared spelling beside the stored one.
		azure("https://dev.azure.com/myorg/myproj/apps"),
	})
	if err != nil {
		t.Fatal(err)
	}
	if got.Data["managed_repos"] != string(kept) {
		t.Errorf("managed_repos = %s, expected %s", got.Data["managed_repos"], kept)
	}
	select {
	case event := <-recorder.Events:
		if !strings.Contains(event, "ManagedRepositoryRemoved") || !strings.Contains(event, "(managed_repos[1])") {
			t.Errorf("event = %q, expected one ManagedRepositoryRemoved naming managed_repos[1]", event)
		}
	default:
		t.Error("no Event for the removed entry")
	}
	// The condition agrees with the removal, before it and after it: only the
	// entry that is another repository is undeclared.
	for name, list := range map[string]string{"as stored": string(stored), "as written": got.Data["managed_repos"]} {
		msg, known := managedReposNotDeclaredMessage(agent, cm.Name, list)
		if !known || !strings.Contains(msg, "holds 1 managed_repos entry that") {
			t.Errorf("%s: message = %q, known = %v; expected the one entry the spec does not declare", name, msg, known)
		}
	}
	if msg, _ := managedReposNotDeclaredMessage(agent, cm.Name, got.Data["managed_repos"]); !strings.Contains(msg, ": managed_repos[2]. ") {
		t.Errorf("message = %q, expected it to name managed_repos[2]", msg)
	}
}

// The removal reads every forge's entry as the broker does, on the install's
// GitHub host, and leaves an entry the broker reads as another repository.
func TestTheRemovalReadsEachForgeAsTheBrokerDoes(t *testing.T) {
	if !declaredContextLeavesManagedRepos {
		t.Skip("declaredContextLeavesManagedRepos is false: nothing is removed")
	}
	tests := []struct {
		name        string
		githubHost  string
		context     string
		stored      string
		wantRemoved bool
	}{
		{name: "GitLab subgroup project, a query", context: `{"type":"gitlab","url":"https://gitlab.com/group/sub/project"}`,
			stored: `{"type":"gitlab","url":"https://gitlab.com/Group/Sub/Project?ref=main"}`, wantRemoved: true},
		{name: "self-managed GitLab, another scheme", context: `{"type":"gitlab","url":"https://gitlab.example.com/group/project"}`,
			stored: `{"type":"gitlab","url":"git+ssh://gitlab.example.com/group/project"}`, wantRemoved: true},
		{name: "GitHub Enterprise Server, a fragment", githubHost: "ghe.example.com", context: `{"type":"github","url":"https://ghe.example.com/test-org/infra"}`,
			stored: `{"type":"github","url":"https://ghe.example.com/test-org/infra#readme"}`, wantRemoved: true},
		{name: "Azure DevOps, /_git/ and a query", context: `{"type":"azure-devops","url":"https://dev.azure.com/myorg/myproj/infra"}`,
			stored: `{"type":"azure-devops","url":"https://dev.azure.com/myorg/myproj/_git/infra?version=GBmain"}`, wantRemoved: true},
		{name: "Azure DevOps, a project's default repository without a scheme", context: `{"type":"azure-devops","url":"https://dev.azure.com/myorg/myproj/myproj"}`,
			stored: `{"type":"azure-devops","url":"dev.azure.com/MyOrg/_git/MyProj"}`, wantRemoved: true},
		{name: "Azure DevOps Server, /_git/ and a query", context: `{"type":"azure-devops","url":"https://ado.example.com/DefaultCollection/myproj/infra"}`,
			stored: `{"type":"azure-devops","url":"https://ado.example.com/DefaultCollection/myproj/_git/infra?version=GBmain"}`, wantRemoved: true},
		{name: "another Azure DevOps repository of the project stays", context: `{"type":"azure-devops","url":"https://dev.azure.com/myorg/myproj/infra"}`,
			stored: `{"type":"azure-devops","url":"https://dev.azure.com/myorg/myproj/_git/infra-v2?version=GBmain"}`},
		{name: "the parent of a GitLab subgroup project stays", context: `{"type":"gitlab","url":"https://gitlab.com/group/sub/project"}`,
			stored: `{"type":"gitlab","url":"https://gitlab.com/group/sub?ref=main"}`},
		{name: "another type stays", context: `{"type":"gitlab","url":"https://gitlab.com/group/project"}`,
			stored: `{"type":"gitea","url":"https://gitlab.com/group/project?ref=main"}`},
		{name: "github.com stays on a GitHub Enterprise Server install", githubHost: "ghe.example.com", context: `{"type":"github","url":"https://ghe.example.com/test-org/infra"}`,
			stored: `{"type":"github","url":"https://github.com/test-org/infra?tab=readme"}`},
		{name: "a GitHub Enterprise Server host stays on a github.com install", context: `{"type":"github","url":"https://github.com/test-org/infra"}`,
			stored: `{"type":"github","url":"https://ghe.example.com/test-org/infra?tab=readme"}`},
		{name: "a longer path stays", context: `{"type":"github","url":"https://github.com/test-org/infra"}`,
			stored: `{"type":"github","url":"https://github.com/test-org/infra/tree?tab=readme"}`},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			seed := map[string]string{"managed_repos": `[]`, "context_repos": "[" + tc.context + "]"}
			if tc.githubHost != "" {
				seed["github_host"] = tc.githubHost
			}
			stored := "[" + tc.stored + "]"
			got, removed := managedReposWithoutDeclaredContext(stored, seed)
			if tc.wantRemoved && (got != `[]` || len(removed) != 1 || removed[0] != 0) {
				t.Errorf("got %s with positions %v, expected the entry removed", got, removed)
			}
			if !tc.wantRemoved && (got != stored || removed != nil) {
				t.Errorf("got %s with positions %v, expected the list as stored", got, removed)
			}
		})
	}
}

// The removal reads the list element by element, as the credential broker's
// _parse_repos_json does: an element that is not an entry stays as it is
// written and does not hold the removal of a declared-context entry beside
// it. agents/platform/scripts/test_gitops_workspace.py reads the same file
// and holds that the broker no longer reads the declared repository as
// managed in what this writes.
func TestTheRemovalReadsAListElementByElement(t *testing.T) {
	if !declaredContextLeavesManagedRepos {
		t.Skip("a repository declared context stays in managed_repos")
	}
	raw, err := os.ReadFile("testdata/managed_repos_mixed_lists.json")
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		Declared agentv1alpha1.ManagedRepoEntry `json:"declared"`
		Cases    []struct {
			Name    string `json:"name"`
			Stored  string `json:"stored"`
			After   string `json:"after"`
			Removed []int  `json:"removed"`
			Refused bool   `json:"refused"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Cases) == 0 {
		t.Fatal("no cases in testdata/managed_repos_mixed_lists.json")
	}
	declared, err := json.Marshal([]agentv1alpha1.ManagedRepoEntry{table.Declared})
	if err != nil {
		t.Fatal(err)
	}
	seed := map[string]string{"context_repos": string(declared)}
	for _, c := range table.Cases {
		t.Run(c.Name, func(t *testing.T) {
			got, removed := managedReposWithoutDeclaredContext(c.Stored, seed)
			if got != c.After || !slices.Equal(removed, c.Removed) {
				t.Fatalf("got %q, removed %v; expected %q, removed %v", got, removed, c.After, c.Removed)
			}
			// A list that is not JSON is one the status reports as
			// CorruptManagedRepos, and the broker reads no entry from it.
			if c.Refused {
				if _, err := parseManagedRepos(c.Stored); err == nil {
					t.Errorf("parseManagedRepos(%q) read the list; expected it refused", c.Stored)
				}
				if got != c.Stored {
					t.Errorf("got %q; expected the list left as it is", got)
				}
			}
			// What it wrote holds nothing more to remove, and is not rewritten.
			if again, removed := managedReposWithoutDeclaredContext(got, seed); again != got || len(removed) != 0 {
				t.Errorf("a second removal over %q gave %q, removed %v", got, again, removed)
			}
		})
	}
}

// A reconcile over a list that holds an element that is not an entry removes
// the declared-context entry, and its Event names the position the entry had
// in the ConfigMap, counting every element. The add path and the
// ManagedRepositoriesNotDeclared condition still leave such a list alone:
// CorruptManagedRepos reports it.
func TestAReconcileRemovesADeclaredContextEntryFromAMixedList(t *testing.T) {
	if !declaredContextLeavesManagedRepos {
		t.Skip("a repository declared context stays in managed_repos")
	}
	const (
		stored = `["legacy-note", {"type":"github","url":"https://github.com/test-org/apps?a=1&b=2"}, {"type":"github","url":"https://github.com/test-org/ctx"}]`
		want   = `["legacy-note",{"type":"github","url":"https://github.com/test-org/apps?a=1&b=2"}]`
	)
	scheme := setupScheme()
	agent := declaredReposAgent("mixed",
		declaredRepo("infra", agentv1alpha1.RepositoryRoleGitOps),
		declaredRepo("ctx", agentv1alpha1.RepositoryRoleContext))
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "mixed-gitops-state", Namespace: agent.Namespace},
		Data:       map[string]string{"managed_repos": stored},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, cm).Build()
	recorder := record.NewFakeRecorder(4)
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: recorder}
	pass := func() []string {
		t.Helper()
		if err := r.reconcileGitopsStateConfigMap(context.Background(), agent); err != nil {
			t.Fatalf("reconcileGitopsStateConfigMap() = %v", err)
		}
		if err := cl.Get(context.Background(), client.ObjectKeyFromObject(cm), cm); err != nil {
			t.Fatal(err)
		}
		var events []string
		for len(recorder.Events) > 0 {
			events = append(events, <-recorder.Events)
		}
		return events
	}

	events := pass()
	if got := cm.Data["managed_repos"]; got != want {
		t.Errorf("managed_repos = %s, expected %s", got, want)
	}
	if len(events) != 1 || !strings.Contains(events[0], "Removed 1 repository from the pull-request list (managed_repos[2]) because") {
		t.Errorf("events = %q, expected one event naming managed_repos[2]", events)
	}
	// The gitops repository is not added to a list the add path cannot parse.
	if strings.Contains(cm.Data["managed_repos"], "test-org/infra") {
		t.Errorf("managed_repos = %s; the add path wrote into a list it does not parse", cm.Data["managed_repos"])
	}
	version := cm.ResourceVersion
	if events := pass(); len(events) != 0 || cm.ResourceVersion != version {
		t.Errorf("a second pass emitted %q and wrote resourceVersion %s after %s", events, cm.ResourceVersion, version)
	}
	for _, list := range []string{stored, want} {
		if msg, known := managedReposNotDeclaredMessage(agent, cm.Name, list); known || msg != "" {
			t.Errorf("managedReposNotDeclaredMessage(%s) = %q, %v; expected the condition left as it stands", list, msg, known)
		}
	}
}
