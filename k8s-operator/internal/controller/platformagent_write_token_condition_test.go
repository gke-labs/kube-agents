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
	"fmt"
	"reflect"
	"strings"
	"testing"

	"github.com/go-logr/logr"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The WriteTokenUnavailable condition. Every repository here is synthetic.

const (
	writeTokenOrg      = "write-token-org"
	writeTokenOtherOrg = "another-org"
)

func writeTokenAgent() *agentv1alpha1.PlatformAgent {
	agent := sizedAgent("")
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		IntegrationSpec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{Org: writeTokenOrg}},
	}
	return agent
}

// writeTokenList is a repository list of GitHub entries with these URLs.
func writeTokenList(t *testing.T, urls ...string) string {
	t.Helper()
	entries := make([]agentv1alpha1.ManagedRepoEntry, 0, len(urls))
	for _, url := range urls {
		entries = append(entries, agentv1alpha1.ManagedRepoEntry{Type: agentv1alpha1.GitProviderGitHub, URL: url})
	}
	body, err := json.Marshal(entries)
	if err != nil {
		t.Fatalf("building the repository list: %v", err)
	}
	return string(body)
}

func writeTokenRepo(org, name string) string {
	return "https://github.com/" + org + "/" + name
}

func writeTokenMinter() *corev1.ConfigMap {
	return minterLimitBase(minterLimitTinyTemplate)
}

// writeTokenFixture is a reconciler over one agent and its repository lists,
// and with each object of objs.
type writeTokenFixture struct {
	t     *testing.T
	r     *PlatformAgentReconciler
	cl    client.Client
	agent *agentv1alpha1.PlatformAgent
	state *corev1.ConfigMap
}

func newWriteTokenFixture(t *testing.T, agent *agentv1alpha1.PlatformAgent, managed string, objs ...client.Object) *writeTokenFixture {
	t.Helper()
	state := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace},
		Data:       map[string]string{gitopsStateManagedReposKey: managed},
	}
	r, cl := sizeFixture(t, agent, append([]client.Object{state}, objs...)...)
	return &writeTokenFixture{t: t, r: r, cl: cl, agent: agent, state: state}
}

func (f *writeTokenFixture) stored() *agentv1alpha1.PlatformAgent {
	f.t.Helper()
	got := &agentv1alpha1.PlatformAgent{}
	if err := f.cl.Get(context.Background(), client.ObjectKeyFromObject(f.agent), got); err != nil {
		f.t.Fatalf("get agent: %v", err)
	}
	return got
}

func (f *writeTokenFixture) setList(key, list string) {
	f.t.Helper()
	ctx := context.Background()
	cm := &corev1.ConfigMap{}
	if err := f.cl.Get(ctx, client.ObjectKeyFromObject(f.state), cm); err != nil {
		f.t.Fatalf("get the lists: %v", err)
	}
	cm.Data[key] = list
	if err := f.cl.Update(ctx, cm); err != nil {
		f.t.Fatalf("update the lists: %v", err)
	}
}

// readyPass runs the ready status writer of r and returns the stored agent.
func (f *writeTokenFixture) readyPass(r *PlatformAgentReconciler) *agentv1alpha1.PlatformAgent {
	f.t.Helper()
	ctx := context.Background()
	got := f.stored()
	if _, _, err := r.updateStatusReady(ctx, got, "", otlpSourceNone, r.resolveNetpolProfile(ctx, got), a2aStateFrom(f.t, ctx, r, got)); err != nil {
		f.t.Fatalf("updateStatusReady: %v", err)
	}
	return f.stored()
}

// parkedPass runs the parked status writer of r and returns the stored agent.
func (f *writeTokenFixture) parkedPass(r *PlatformAgentReconciler, rendered workloadRenderState) *agentv1alpha1.PlatformAgent {
	f.t.Helper()
	if err := r.updateStatusDegraded(context.Background(), f.stored(), reasonShellSandboxKeysMissing, "the sandbox keypair Secret is missing", rendered); err != nil {
		f.t.Fatalf("updateStatusDegraded: %v", err)
	}
	return f.stored()
}

// failingReads is the reconciler of f with each read of the ConfigMap name
// failing.
func (f *writeTokenFixture) failingReads(name string) *PlatformAgentReconciler {
	failing := interceptor.NewClient(f.cl.(client.WithWatch), interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, isCM := obj.(*corev1.ConfigMap); isCM && key.Name == name {
				return fmt.Errorf("injected read failure")
			}
			return c.Get(ctx, key, obj, opts...)
		},
	})
	return &PlatformAgentReconciler{Client: failing, APIReader: failing, Scheme: f.r.Scheme, Recorder: f.r.Recorder}
}

func writeTokenCondition(agent *agentv1alpha1.PlatformAgent) *metav1.Condition {
	return meta.FindStatusCondition(agent.Status.Conditions, writeTokenUnavailableConditionType)
}

// Each github.com entry that the policy sync can read is named by list and
// index, with the cause for which it gets no policy. Another forge's entry, an
// entry that the sync cannot read and a project repository are not named. The
// index is the place in the list as written: the first entry has no URL, so
// the parser of the list drops it, and each index after it stays.
func TestWriteTokenEntriesNameEachRepositoryTheAgentWritesTo(t *testing.T) {
	gitlab, err := json.Marshal([]agentv1alpha1.ManagedRepoEntry{
		{Type: agentv1alpha1.GitProviderGitHub, URL: ""},
		{Type: agentv1alpha1.GitProviderGitHub, URL: writeTokenRepo(writeTokenOrg, "one")},
		{Type: "gitlab", URL: "https://gitlab.com/group/project"},
		{Type: agentv1alpha1.GitProviderGitHub, URL: writeTokenRepo(writeTokenOtherOrg, "two")},
		{Type: agentv1alpha1.GitProviderGitHub, URL: "not a url"},
		{Type: agentv1alpha1.GitProviderGitHub, URL: writeTokenRepo(writeTokenOrg, "default")},
		{Type: agentv1alpha1.GitProviderGitHub, URL: writeTokenRepo(writeTokenOrg, "Project")},
		{Type: agentv1alpha1.GitProviderGitHub, URL: writeTokenOtherOrg + "/three"},
	})
	if err != nil {
		t.Fatal(err)
	}
	projects := writeTokenList(t, writeTokenRepo(writeTokenOrg, "project"))
	otherOrganization := fmt.Sprintf(writeTokenCauseOtherOrganization, writeTokenOrg)

	got, err := writeTokenEntries(string(gitlab), "", projects, writeTokenOrg)
	if err != nil {
		t.Fatalf("writeTokenEntries: %v", err)
	}
	want := []writeTokenEntry{
		{name: "managed_repos[1]"},
		{name: "managed_repos[3]", cause: otherOrganization},
		{name: "managed_repos[5]", cause: writeTokenCauseBaseTemplateName},
		{name: "managed_repos[7]", cause: otherOrganization},
	}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("writeTokenEntries =\n %+v\nwant\n %+v", got, want)
	}

	// With no primary organisation the sync accepts each one, so only the
	// base template name is a cause.
	got, err = writeTokenEntries(string(gitlab), "", projects, "")
	if err != nil {
		t.Fatalf("writeTokenEntries with no primary organisation: %v", err)
	}
	want = []writeTokenEntry{
		{name: "managed_repos[1]"},
		{name: "managed_repos[3]"},
		{name: "managed_repos[5]", cause: writeTokenCauseBaseTemplateName},
		{name: "managed_repos[7]"},
	}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("writeTokenEntries with no primary organisation =\n %+v\nwant\n %+v", got, want)
	}

	// The cause of each named entry is what the policy sync does with the
	// whole list: an entry with a cause gets no policy key, each other one does.
	bare, _, err := minterBareRepos(logr.Discard(), string(gitlab), writeTokenOrg, agentv1alpha1.DefaultGitHubHost, gitopsStateManagedReposKey)
	if err != nil {
		t.Fatal(err)
	}
	if want := []string{"Project", "one"}; !reflect.DeepEqual(bare, want) {
		t.Errorf("the policy sync reads %v from the same list, want %v", bare, want)
	}

	// The sync stops on each of the three lists that does not parse.
	for name, lists := range map[string][3]string{
		"managed_repos": {"not a repository list", "", ""},
		"context_repos": {string(gitlab), "not a repository list", ""},
		"project_repos": {string(gitlab), "", "not a repository list"},
	} {
		if _, err := writeTokenEntries(lists[0], lists[1], lists[2], writeTokenOrg); err == nil {
			t.Errorf("a %s text that does not parse gave no error", name)
		}
	}
}

// The project rule is the rule of the policy sync: project_repos is read with
// the primary organisation. A project repository of another organisation
// takes no managed entry out, and a managed entry of another organisation is
// named also when a project repository of the primary one has its name. Each
// case is held against the policy keys that the sync plans for the same lists.
func TestWriteTokenEntriesFollowTheProjectRuleOfThePolicySync(t *testing.T) {
	agent := writeTokenAgent()
	otherOrganization := fmt.Sprintf(writeTokenCauseOtherOrganization, writeTokenOrg)
	for _, tc := range []struct {
		name       string
		managed    string
		project    string
		want       []writeTokenEntry
		writeScope bool
	}{
		{
			name:       "a project repository of another organisation with the same name",
			managed:    writeTokenRepo(writeTokenOrg, "shared"),
			project:    writeTokenRepo(writeTokenOtherOrg, "shared"),
			want:       []writeTokenEntry{{name: "managed_repos[0]"}},
			writeScope: true,
		},
		{
			name:    "a managed entry of another organisation with the name of a project repository",
			managed: writeTokenRepo(writeTokenOtherOrg, "shared"),
			project: writeTokenRepo(writeTokenOrg, "shared"),
			want:    []writeTokenEntry{{name: "managed_repos[0]", cause: otherOrganization}},
		},
		{
			name:    "a project repository of the primary organisation, in another letter case",
			managed: writeTokenRepo(writeTokenOrg, "Shared"),
			project: writeTokenRepo(writeTokenOrg, "shared"),
		},
	} {
		managed, project := writeTokenList(t, tc.managed), writeTokenList(t, tc.project)
		got, err := writeTokenEntries(managed, "", project, writeTokenOrg)
		if err != nil {
			t.Fatalf("%s: writeTokenEntries: %v", tc.name, err)
		}
		if !reflect.DeepEqual(got, tc.want) {
			t.Errorf("%s: writeTokenEntries =\n %+v\nwant\n %+v", tc.name, got, tc.want)
		}
		plan, ok := planMinterPolicySync(logr.Discard(), agent, writeTokenMinter(), managed, "", project)
		if !ok || plan.object == nil {
			t.Fatalf("%s: the policy sync planned nothing", tc.name)
		}
		policy, has := plan.object.Data["shared"+minterPolicyKeySuffix]
		if !has {
			policy, has = plan.object.Data["Shared"+minterPolicyKeySuffix]
		}
		if wantWrite := renderRepoPolicy(minterLimitTinyTemplate, []string{"shared"}); tc.writeScope != (has && policy == wantWrite) {
			t.Errorf("%s: the sync gives the write policy = %v, want %v (keys: %d)", tc.name, has && policy == wantWrite, tc.writeScope, len(plan.object.Data))
		}
	}
}

// MinterNotInstalled: a github.com repository that the agent writes to, and
// the minter policy ConfigMap absent or with no base template. The condition
// goes at the pass after the minter is installed, and Ready and the phase are
// the same with it and without it.
func TestTheStatusPassReportsATokenMinterThatIsNotInstalled(t *testing.T) {
	f := newWriteTokenFixture(t, writeTokenAgent(), writeTokenList(t, writeTokenRepo(writeTokenOrg, "one"), writeTokenRepo(writeTokenOtherOrg, "two")))
	ctx := context.Background()

	got := f.readyPass(f.r)
	cond := writeTokenCondition(got)
	if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != writeTokenReasonMinterNotInstalled {
		t.Fatalf("no minter ConfigMap: %s = %+v, want %s", writeTokenUnavailableConditionType, cond, writeTokenReasonMinterNotInstalled)
	}
	for _, want := range []string{"ConfigMap " + minterConfigMapName + " is absent or has no " + minterBaseTemplateKey, "2 GitHub entries of managed_repos in ConfigMap " + f.state.Name, writeTokenMinterPage, writeTokenNextPass} {
		if !strings.Contains(cond.Message, want) {
			t.Errorf("the message does not have %q:\n%s", want, cond.Message)
		}
	}
	if strings.Contains(cond.Message, writeTokenOtherOrg) || strings.Contains(cond.Message, "://") {
		t.Errorf("the message names a repository or holds a URL:\n%s", cond.Message)
	}
	if d := meta.FindStatusCondition(got.Status.Conditions, degradedConditionType); d != nil && d.Status == metav1.ConditionTrue {
		t.Errorf("Degraded is %s/%s", d.Status, d.Reason)
	}
	withCondition := got
	if again := f.readyPass(f.r); again.ResourceVersion != withCondition.ResourceVersion {
		t.Errorf("a status pass over unchanged state wrote the CR")
	}

	// A ConfigMap with no base template is the same state.
	empty := writeTokenMinter()
	empty.Data[minterBaseTemplateKey] = "  \n"
	if err := f.cl.Create(ctx, empty); err != nil {
		t.Fatalf("create the minter ConfigMap: %v", err)
	}
	if cond := writeTokenCondition(f.readyPass(f.r)); cond == nil || cond.Reason != writeTokenReasonMinterNotInstalled {
		t.Fatalf("a minter ConfigMap with no base template: %s = %+v", writeTokenUnavailableConditionType, cond)
	}

	// The minter is installed and each repository is in the primary
	// organisation: the next pass removes the condition.
	f.setList(gitopsStateManagedReposKey, writeTokenList(t, writeTokenRepo(writeTokenOrg, "one")))
	installed := &corev1.ConfigMap{}
	if err := f.cl.Get(ctx, client.ObjectKeyFromObject(empty), installed); err != nil {
		t.Fatalf("get the minter ConfigMap: %v", err)
	}
	installed.Data[minterBaseTemplateKey] = minterLimitTinyTemplate
	if err := f.cl.Update(ctx, installed); err != nil {
		t.Fatalf("update the minter ConfigMap: %v", err)
	}
	got = f.readyPass(f.r)
	if cond := writeTokenCondition(got); cond != nil {
		t.Fatalf("the minter is installed: %s is still present: %+v", writeTokenUnavailableConditionType, cond)
	}
	ready, readyBefore := meta.FindStatusCondition(got.Status.Conditions, readyConditionType), meta.FindStatusCondition(withCondition.Status.Conditions, readyConditionType)
	if got.Status.Phase != withCondition.Status.Phase || ready == nil || readyBefore == nil || ready.Status != readyBefore.Status || ready.Reason != readyBefore.Reason {
		t.Errorf("the condition changed Ready or the phase: %s %+v with it, %s %+v without it", withCondition.Status.Phase, readyBefore, got.Status.Phase, ready)
	}

	// No repository that the agent writes to: no condition, also with no minter.
	if err := f.cl.Delete(ctx, installed); err != nil {
		t.Fatalf("delete the minter ConfigMap: %v", err)
	}
	if cond := writeTokenCondition(f.readyPass(f.r)); cond == nil {
		t.Fatalf("the minter is gone again: %s is absent", writeTokenUnavailableConditionType)
	}
	f.setList(gitopsStateManagedReposKey, "")
	if cond := writeTokenCondition(f.readyPass(f.r)); cond != nil {
		t.Fatalf("no repository in the list: %s is present: %+v", writeTokenUnavailableConditionType, cond)
	}
}

// RepositoryWithoutPolicy: the minter is installed and the policy sync gives a
// repository no policy. The message names at most three entries by list and
// index, each with its cause, then a count, and no entry by its value.
func TestTheStatusPassReportsRepositoriesWithNoMinterPolicy(t *testing.T) {
	list := writeTokenList(t,
		writeTokenRepo(writeTokenOrg, "one"),
		writeTokenRepo(writeTokenOtherOrg, "two"),
		writeTokenRepo(writeTokenOrg, "default"),
		writeTokenRepo(writeTokenOtherOrg, "three"),
		writeTokenRepo(writeTokenOtherOrg, "four"),
		writeTokenRepo(writeTokenOtherOrg, "five"),
	)
	f := newWriteTokenFixture(t, writeTokenAgent(), list, writeTokenMinter())

	got := f.readyPass(f.r)
	cond := writeTokenCondition(got)
	if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != writeTokenReasonRepositoryWithoutPolicy {
		t.Fatalf("%s = %+v, want %s", writeTokenUnavailableConditionType, cond, writeTokenReasonRepositoryWithoutPolicy)
	}
	otherOrganization := fmt.Sprintf(writeTokenCauseOtherOrganization, writeTokenOrg)
	named := "managed_repos[1] (" + otherOrganization + "), managed_repos[2] (" + writeTokenCauseBaseTemplateName + "), managed_repos[3] (" + otherOrganization + ") and 2 more"
	for _, want := range []string{"5 GitHub entries of managed_repos in ConfigMap " + f.state.Name, "get no token minter policy", named, writeTokenMinterPage} {
		if !strings.Contains(cond.Message, want) {
			t.Errorf("the message does not have %q:\n%s", want, cond.Message)
		}
	}
	for _, value := range []string{writeTokenOtherOrg, "two", "three", "four", "five", "://"} {
		if strings.Contains(cond.Message, value) {
			t.Errorf("the message has %q, a part of an entry's value:\n%s", value, cond.Message)
		}
	}
	if d := meta.FindStatusCondition(got.Status.Conditions, degradedConditionType); d != nil && d.Status == metav1.ConditionTrue {
		t.Errorf("Degraded is %s/%s", d.Status, d.Reason)
	}
	if again := f.readyPass(f.r); again.ResourceVersion != got.ResourceVersion {
		t.Errorf("a status pass over unchanged state wrote the CR")
	}

	// One entry: the message counts one and names it.
	f.setList(gitopsStateManagedReposKey, writeTokenList(t, writeTokenRepo(writeTokenOrg, "one"), writeTokenRepo(writeTokenOtherOrg, "two")))
	cond = writeTokenCondition(f.readyPass(f.r))
	if cond == nil || !strings.Contains(cond.Message, "1 GitHub entry of managed_repos in ConfigMap") || !strings.Contains(cond.Message, "gets no token minter policy") || !strings.HasSuffix(strings.Split(cond.Message, "; see ")[0], "managed_repos[1] ("+otherOrganization+")") {
		t.Fatalf("one repository in another organisation: %+v", cond)
	}

	// An entry that the sync cannot read is not this condition's.
	f.setList(gitopsStateManagedReposKey, writeTokenList(t, writeTokenRepo(writeTokenOrg, "one"), "not a url"))
	if cond := writeTokenCondition(f.readyPass(f.r)); cond != nil {
		t.Fatalf("an entry that the sync cannot read: %s is present: %+v", writeTokenUnavailableConditionType, cond)
	}

	// Each repository in the primary organisation: the pass removes it.
	f.setList(gitopsStateManagedReposKey, writeTokenList(t, writeTokenRepo(writeTokenOrg, "one"), writeTokenRepo(writeTokenOtherOrg, "two")))
	if cond := writeTokenCondition(f.readyPass(f.r)); cond == nil {
		t.Fatalf("the repository in another organisation is back: %s is absent", writeTokenUnavailableConditionType)
	}
	f.setList(gitopsStateManagedReposKey, writeTokenList(t, writeTokenRepo(writeTokenOrg, "one")))
	if cond := writeTokenCondition(f.readyPass(f.r)); cond != nil {
		t.Fatalf("each repository has a policy: %s is still present: %+v", writeTokenUnavailableConditionType, cond)
	}
}

// A pass that cannot tell leaves the condition as it stands: a failed read of
// a ConfigMap, and the states in which the policy sync stops (one of the
// three repository lists does not parse; validation refuses what the
// organisation is read from). A validation error that does not stop the sync
// does not stop the condition.
func TestWriteTokenUnavailableStaysWhereAPassCannotTell(t *testing.T) {
	list := writeTokenList(t, writeTokenRepo(writeTokenOrg, "one"))
	f := newWriteTokenFixture(t, writeTokenAgent(), list)
	ctx := context.Background()

	before := writeTokenCondition(f.readyPass(f.r))
	if before == nil {
		t.Fatalf("no minter ConfigMap: %s is absent", writeTokenUnavailableConditionType)
	}
	same := func(what string, agent *agentv1alpha1.PlatformAgent) {
		t.Helper()
		if cond := writeTokenCondition(agent); cond == nil || cond.Reason != before.Reason || cond.Message != before.Message {
			t.Errorf("%s: %s = %+v, want it as it stood", what, writeTokenUnavailableConditionType, cond)
		}
	}

	// Each of the three lists: the policy sync stops on a text that does not
	// parse, so the minter ConfigMap of the next step gets no policy, and the
	// condition must not go as if each repository had one.
	if err := f.cl.Create(ctx, writeTokenMinter()); err != nil {
		t.Fatalf("create the minter ConfigMap: %v", err)
	}
	for key, good := range map[string]string{gitopsStateManagedReposKey: list, gitopsStateContextReposKey: "", gitopsStateProjectReposKey: ""} {
		f.setList(key, "not a repository list")
		if state := f.r.writeTokenUnavailableStatus(ctx, f.stored()); state.known {
			t.Errorf("a %s text that does not parse counts as known: %+v", key, state)
		}
		same("a "+key+" text that does not parse", f.readyPass(f.r))
		f.setList(key, good)
	}
	minterCM := &corev1.ConfigMap{}
	if err := f.cl.Get(ctx, client.ObjectKey{Name: minterConfigMapName, Namespace: f.agent.Namespace}, minterCM); err != nil {
		t.Fatalf("get the minter ConfigMap: %v", err)
	}
	if err := f.cl.Delete(ctx, minterCM); err != nil {
		t.Fatalf("delete the minter ConfigMap: %v", err)
	}

	for _, name := range []string{f.state.Name, minterConfigMapName} {
		failing := f.failingReads(name)
		if state := failing.writeTokenUnavailableStatus(ctx, f.stored()); state.known {
			t.Errorf("a failed read of ConfigMap %s counts as known: %+v", name, state)
		}
		same("a failed read of ConfigMap "+name+", ready writer", f.readyPass(failing))
		same("a failed read of ConfigMap "+name+", parked writer", f.parkedPass(failing, workloadRendered))
	}

	// Validation refuses the GitHub forge that the organisation is read from:
	// the policy sync stops, and so the pass cannot tell.
	refused := f.stored()
	refused.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
		Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Provider: agentv1alpha1.GitProviderGitHub, Namespace: "not_an_organisation"}},
		Repositories: []agentv1alpha1.RepositorySpec{
			{Forge: "github", Repository: "one", Role: agentv1alpha1.RepositoryRoleGitOps},
		},
	}}
	if _, skip := minterPrimaryOrg(refused); skip == "" {
		t.Fatalf("the policy sync does not stop for the test's refused forge")
	}
	if state := f.r.writeTokenUnavailableStatus(ctx, refused); state.known {
		t.Errorf("a refused GitHub forge counts as known: %+v", state)
	}

	// A declaration that does not resolve (both spellings are set): the policy
	// sync stops, and the pass cannot tell. The host of such a declaration
	// reads as github.com, so the pass does not take it for another host's
	// install and remove the condition.
	unresolved := f.stored()
	unresolved.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
		GitHub: &agentv1alpha1.GitHubSpec{Org: writeTokenOrg},
		Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Provider: agentv1alpha1.GitProviderGitHub, Namespace: writeTokenOrg}},
	}}
	if _, err := unresolved.Spec.Integration.ResolveGit(); err == nil {
		t.Fatalf("the test's declaration with both spellings resolves")
	}
	if state := f.r.writeTokenUnavailableStatus(ctx, unresolved); state.known {
		t.Errorf("a git integration that does not resolve counts as known: %+v", state)
	}

	// Validation refuses a context repository, which the organisation is not
	// read from: the policy sync runs, and the pass tells as the sync does.
	outside := f.stored()
	outside.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
		Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Provider: agentv1alpha1.GitProviderGitHub, Namespace: writeTokenOrg}},
		Repositories: []agentv1alpha1.RepositorySpec{
			{Forge: "github", Repository: "one", Role: agentv1alpha1.RepositoryRoleGitOps},
			{Forge: "github", Repository: "docs", Namespace: "not_an_organisation", Role: agentv1alpha1.RepositoryRoleContext},
		},
	}}
	if outside.Spec.Integration.ValidateGit() == nil {
		t.Fatalf("the test's context repository is not refused")
	}
	if _, skip := minterPrimaryOrg(outside); skip != "" {
		t.Fatalf("the policy sync stops for a refused context repository: %s", skip)
	}
	if state := f.r.writeTokenUnavailableStatus(ctx, outside); !state.known || state.reason != writeTokenReasonMinterNotInstalled {
		t.Errorf("a refused context repository: %+v, want a known state with %s", state, writeTokenReasonMinterNotInstalled)
	}

	// A GitHub Enterprise Server install gets no condition.
	ghes := f.stored()
	ghes.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
		Forges: []agentv1alpha1.ForgeSpec{{Name: "ghe", Provider: agentv1alpha1.GitProviderGitHub, Host: "ghe.example.com", Namespace: writeTokenOrg}},
	}}
	if state := f.r.writeTokenUnavailableStatus(ctx, ghes); !state.known || state.reason != "" {
		t.Errorf("a GitHub Enterprise Server install: %+v, want a known state with no reason", state)
	}
}

// The parked status writer carries the condition too, rendered or not: it
// writes it, a second parked pass writes nothing, and a parked pass after the
// minter is installed removes it.
func TestAParkedPassCarriesWriteTokenUnavailable(t *testing.T) {
	for _, rendered := range []workloadRenderState{workloadRendered, workloadNotRendered, brokerNotReconciled} {
		f := newWriteTokenFixture(t, writeTokenAgent(), writeTokenList(t, writeTokenRepo(writeTokenOrg, "one")))
		ctx := context.Background()

		got := f.parkedPass(f.r, rendered)
		if cond := writeTokenCondition(got); cond == nil || cond.Reason != writeTokenReasonMinterNotInstalled {
			t.Fatalf("rendered=%v: %s = %+v, want %s", rendered, writeTokenUnavailableConditionType, cond, writeTokenReasonMinterNotInstalled)
		}
		if again := f.parkedPass(f.r, rendered); again.ResourceVersion != got.ResourceVersion {
			t.Errorf("rendered=%v: a second parked pass wrote the CR", rendered)
		}

		if err := f.cl.Create(ctx, writeTokenMinter()); err != nil {
			t.Fatalf("create the minter ConfigMap: %v", err)
		}
		if cond := writeTokenCondition(f.parkedPass(f.r, rendered)); cond != nil {
			t.Errorf("rendered=%v: the minter is installed and a parked pass left %s: %+v", rendered, writeTokenUnavailableConditionType, cond)
		}
	}
}

// Through Reconcile, on the lists that the operator writes from the
// declaration: one repository in the primary organisation and one in another.
// With no minter ConfigMap the condition reads MinterNotInstalled; with the
// minter installed it names the second entry of managed_repos, and no value.
func TestReconcileReportsWriteTokenUnavailableFromTheDeclaration(t *testing.T) {
	agent := sizedAgent("")
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
		Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Provider: agentv1alpha1.GitProviderGitHub, Namespace: writeTokenOrg}},
		Repositories: []agentv1alpha1.RepositorySpec{
			{Forge: "github", Repository: "infra", Role: agentv1alpha1.RepositoryRoleGitOps},
			{Forge: "github", Repository: "service", Namespace: writeTokenOtherOrg, Role: agentv1alpha1.RepositoryRoleManaged},
		},
	}}
	if err := agent.Spec.Integration.ValidateGit(); err != nil {
		t.Fatalf("the test's declaration is refused: %v", err)
	}
	r, cl := sizeFixture(t, agent)
	ctx := context.Background()

	got := reconcileOnce(t, r, cl, agent)
	got = reconcileOnce(t, r, cl, got)
	lists := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace}, lists); err != nil {
		t.Fatalf("get the lists: %v", err)
	}
	cond := writeTokenCondition(got)
	if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != writeTokenReasonMinterNotInstalled || !strings.Contains(cond.Message, "2 GitHub entries") {
		t.Fatalf("no minter ConfigMap: %s = %+v (managed_repos: %s)", writeTokenUnavailableConditionType, cond, lists.Data[gitopsStateManagedReposKey])
	}

	if err := cl.Create(ctx, writeTokenMinter()); err != nil {
		t.Fatalf("create the minter ConfigMap: %v", err)
	}
	got = reconcileOnce(t, r, cl, got)
	cond = writeTokenCondition(got)
	if cond == nil || cond.Reason != writeTokenReasonRepositoryWithoutPolicy || !strings.Contains(cond.Message, "managed_repos[1] ("+fmt.Sprintf(writeTokenCauseOtherOrganization, writeTokenOrg)+")") {
		t.Fatalf("the minter is installed: %s = %+v (managed_repos: %s)", writeTokenUnavailableConditionType, cond, lists.Data[gitopsStateManagedReposKey])
	}
	if strings.Contains(cond.Message, writeTokenOtherOrg) || strings.Contains(cond.Message, "service") {
		t.Errorf("the message names the repository by its value:\n%s", cond.Message)
	}
	// The policy sync of the same passes gave the first repository a policy
	// and the second one none.
	minterCM := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Name: minterConfigMapName, Namespace: agent.Namespace}, minterCM); err != nil {
		t.Fatalf("get the minter ConfigMap: %v", err)
	}
	if _, ok := minterCM.Data["infra"+minterPolicyKeySuffix]; !ok {
		t.Errorf("the repository of the primary organisation has no policy key (%d keys)", len(minterCM.Data))
	}
	if _, ok := minterCM.Data["service"+minterPolicyKeySuffix]; ok {
		t.Errorf("the repository of another organisation has a policy key")
	}
}

// The condition is written and cleared on its reason and message, and an
// unknown state changes nothing.
func TestTheWriteTokenUnavailableConditionFollowsItsState(t *testing.T) {
	agent := writeTokenAgent()
	now := metav1.Now()
	absent := writeTokenUnavailable{known: true}
	first := writeTokenUnavailable{known: true, reason: writeTokenReasonMinterNotInstalled, message: "first"}
	second := writeTokenUnavailable{known: true, reason: writeTokenReasonRepositoryWithoutPolicy, message: "first"}

	if !writeTokenUnavailableConditionCurrent(agent, absent) || writeTokenUnavailableConditionCurrent(agent, first) {
		t.Fatalf("an absent condition is not current for the absent state only")
	}
	setWriteTokenUnavailableCondition(agent, first, now)
	if !writeTokenUnavailableConditionCurrent(agent, first) || writeTokenUnavailableConditionCurrent(agent, second) || writeTokenUnavailableConditionCurrent(agent, absent) {
		t.Fatalf("the written condition is not current for its own state only")
	}
	setWriteTokenUnavailableCondition(agent, writeTokenUnavailable{}, now)
	if !writeTokenUnavailableConditionCurrent(agent, writeTokenUnavailable{}) || !writeTokenUnavailableConditionCurrent(agent, first) {
		t.Fatalf("an unknown state changed the condition")
	}
	setWriteTokenUnavailableCondition(agent, absent, now)
	if len(agent.Status.Conditions) != 0 {
		t.Fatalf("the absent state left the condition in place")
	}
}
