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
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/go-logr/logr"
	"github.com/go-logr/logr/funcr"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	apivalidation "k8s.io/apimachinery/pkg/api/validation"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The repository list at its limit of 2,000 entries: what the API server
// accepts, what the token minter can hold, and what the operator renders.
// Every repository here is synthetic.

const (
	// repositoryLimit is MaxItems on spec.integration.repositories.
	repositoryLimit = 2000
	// envVarValueLimit is the longest single environment variable Linux
	// starts a process with (MAX_ARG_STRLEN, 32 pages of 4 KiB).
	envVarValueLimit = 131072
	// objectSizeLimit is the largest request the API server stores by
	// default (etcd's 1.5 MiB request limit).
	objectSizeLimit = 3 * 1024 * 1024 / 2
	// steadyPassFactor is how many times longer than the first reconcile
	// of a 2,000-repository install a settled one may take.
	steadyPassFactor = 4
)

// limitRepositories is n declared repositories on forge: one gitops, the
// rest managed, named repo-00000 on.
func limitRepositories(forge string, n int) []agentv1alpha1.RepositorySpec {
	repos := make([]agentv1alpha1.RepositorySpec, 0, n)
	for i, name := range minterLimitRepos(0, n, 0) {
		role := agentv1alpha1.RepositoryRoleManaged
		if i == 0 {
			role = agentv1alpha1.RepositoryRoleGitOps
		}
		repos = append(repos, agentv1alpha1.RepositorySpec{Forge: forge, Repository: name, Role: role})
	}
	return repos
}

// limitGitHubAgent declares n repositories on a GitHub forge, which mints
// through the token minter.
func limitGitHubAgent(n int) *agentv1alpha1.PlatformAgent {
	agent := sizedAgent("")
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
		Forges:       []agentv1alpha1.ForgeSpec{{Name: "github", Namespace: minterLimitOrg}},
		Repositories: limitRepositories("github", n),
	}}
	return agent
}

// limitGitLabAgent declares n repositories on a GitLab forge, which holds a
// stored token and has no minter.
func limitGitLabAgent(n int) *agentv1alpha1.PlatformAgent {
	agent := sizedAgent("")
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
		Forges: []agentv1alpha1.ForgeSpec{{Name: "gitlab", Provider: "gitlab", Namespace: "limit-group",
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitlab-token"}}},
		Repositories: limitRepositories("gitlab", n),
	}}
	return agent
}

// limitMinterCapacity is the largest n for which limitGitHubAgent(n) is not
// refused on a fresh install with the chart's default policy.
func limitMinterCapacity(t *testing.T) int {
	t.Helper()
	policy := chartMinterDefaultPolicy(t)
	firstRefused := sort.Search(repositoryLimit+1, func(n int) bool {
		if n == 0 {
			return false
		}
		agent := limitGitHubAgent(n)
		_, cl := sizeFixture(t, agent, minterLimitBase(policy))
		msg, err := MinterListRefusal(context.Background(), cl, agent)
		if err != nil {
			t.Fatalf("MinterListRefusal at %d: %v", n, err)
		}
		return msg != ""
	})
	if firstRefused > repositoryLimit {
		t.Fatalf("no list up to %d repositories is refused", repositoryLimit)
	}
	return firstRefused - 1
}

func limitReadyCondition(agent *agentv1alpha1.PlatformAgent) metav1.Condition {
	if c := meta.FindStatusCondition(agent.Status.Conditions, readyConditionType); c != nil {
		return *c
	}
	return metav1.Condition{}
}

func limitStateLists(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent) (map[string]string, bool) {
	t.Helper()
	cm := &corev1.ConfigMap{}
	err := cl.Get(context.Background(), client.ObjectKey{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace}, cm)
	if apierrors.IsNotFound(err) {
		return nil, false
	}
	if err != nil {
		t.Fatalf("get gitops state: %v", err)
	}
	return cm.Data, true
}

func limitMinter(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent) *corev1.ConfigMap {
	t.Helper()
	cm := &corev1.ConfigMap{}
	if err := cl.Get(context.Background(), client.ObjectKey{Name: minterConfigMapName, Namespace: agent.Namespace}, cm); err != nil {
		t.Fatalf("get minter ConfigMap: %v", err)
	}
	return cm
}

func limitDeployments(t *testing.T, cl client.Client) map[string]string {
	t.Helper()
	var list appsv1.DeploymentList
	if err := cl.List(context.Background(), &list); err != nil {
		t.Fatalf("list deployments: %v", err)
	}
	out := map[string]string{}
	for _, d := range list.Items {
		out[d.Name] = d.ResourceVersion
	}
	return out
}

// limitSetRepositories stores a new repository list on the agent, as an
// edit of the spec.
func limitSetRepositories(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent, repos []agentv1alpha1.RepositorySpec, forges ...agentv1alpha1.ForgeSpec) {
	t.Helper()
	ctx := context.Background()
	stored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), stored); err != nil {
		t.Fatalf("get agent: %v", err)
	}
	stored.Spec.Integration.Repositories = repos
	stored.Spec.Integration.Forges = append(stored.Spec.Integration.Forges, forges...)
	if err := cl.Update(ctx, stored); err != nil {
		t.Fatalf("update agent: %v", err)
	}
}

// TestTheRepositoryListTakesTwoThousandEntriesEnvtest is the limit against a
// real API server. The server installs the CRD only when every CEL rule's
// estimated cost at maxItems fits its budget, so a started server is that
// proof; it then accepts a PlatformAgent with exactly 2,000 repositories,
// each naming the last of the 16 forges the schema allows (the costliest
// evaluation of the "names a declared forge" rule), and refuses 2,001.
func TestTheRepositoryListTakesTwoThousandEntriesEnvtest(t *testing.T) {
	cl, _ := startEnvtest(t)
	ctx := context.Background()

	const namespace = "repository-limit"
	if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}}); err != nil {
		t.Fatalf("creating namespace: %v", err)
	}
	const forgeCount = 16
	forges := make([]agentv1alpha1.ForgeSpec, 0, forgeCount)
	for i := range forgeCount {
		forges = append(forges, agentv1alpha1.ForgeSpec{
			Name: fmt.Sprintf("gitlab-%02d", i), Provider: "gitlab", Host: fmt.Sprintf("gitlab-%02d.example.com", i), Namespace: "limit-group",
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitlab-token"},
		})
	}
	lastForge := forges[forgeCount-1].Name
	newAgent := func(name string, n int) *agentv1alpha1.PlatformAgent {
		return &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
			Spec: agentv1alpha1.PlatformAgentSpec{
				Harness: &agentv1alpha1.HarnessSpec{
					ProjectID:   envtestHarnessProject,
					Location:    envtestHarnessLocation,
					ClusterName: envtestHarnessCluster,
				},
				Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
					Forges:       forges,
					Repositories: limitRepositories(lastForge, n),
				}},
			},
		}
	}

	atLimit := newAgent("at-limit", repositoryLimit)
	if err := cl.Create(ctx, atLimit); err != nil {
		t.Fatalf("a PlatformAgent with %d repositories is refused: %v", repositoryLimit, err)
	}
	stored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(atLimit), stored); err != nil {
		t.Fatalf("get: %v", err)
	}
	if got := len(stored.Spec.Integration.Repositories); got != repositoryLimit {
		t.Fatalf("stored %d repositories, want %d", got, repositoryLimit)
	}

	err := cl.Create(ctx, newAgent("over-limit", repositoryLimit+1))
	if !apierrors.IsInvalid(err) {
		t.Fatalf("a PlatformAgent with %d repositories: want Invalid, got %v", repositoryLimit+1, err)
	}
	if want := fmt.Sprintf("must have at most %d items", repositoryLimit); !strings.Contains(err.Error(), want) {
		t.Fatalf("the refusal does not say %q: %v", want, err)
	}
}

// The refusal is at the size the sync itself computes: the largest list the
// minter policy ConfigMap holds is accepted, one more repository is refused,
// and the message states the count, both sizes, both limits and how many
// fit, with no repository name in it.
func TestTheMinterListRefusalIsAtTheSizeTheSyncComputes(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	capacity := limitMinterCapacity(t)
	t.Logf("with the chart's default policy the minter policy ConfigMap holds %d repositories", capacity)
	if capacity < 1200 || capacity > 1500 {
		t.Fatalf("capacity = %d repositories; the docs say about 1,300", capacity)
	}

	fits := limitGitHubAgent(capacity)
	_, cl := sizeFixture(t, fits, minterLimitBase(policy))
	if msg, err := MinterListRefusal(context.Background(), cl, fits); err != nil || msg != "" {
		t.Fatalf("%d repositories: refusal %q, err %v", capacity, msg, err)
	}
	// What is accepted is what the sync writes whole.
	synced := minterLimitSync(t, minterLimitBase(policy), minterLimitRepos(0, capacity, 0))
	if got := len(parseManagedKeysAnnotation(synced.Annotations[AnnotationManagedMinterKeys])); got != capacity {
		t.Fatalf("the sync wrote %d policies for the %d repositories accepted", got, capacity)
	}

	over := limitGitHubAgent(capacity + 1)
	_, cl = sizeFixture(t, over, minterLimitBase(policy))
	msg, err := MinterListRefusal(context.Background(), cl, over)
	if err != nil {
		t.Fatalf("MinterListRefusal: %v", err)
	}
	plan, ok := planMinterPolicySync(logr.Discard(), over, minterLimitBase(policy), minterLimitList(t, minterLimitRepos(0, capacity+1, 0)), "", "")
	if !ok {
		t.Fatalf("no plan for the refused list")
	}
	want := fmt.Sprintf("the token minter cannot hold a policy for each GitHub repository the repository lists would hold with this spec merged in: "+
		"%d repositories, 0 of them in the lists already; ConfigMap github-token-minter-config would hold %d bytes of data (limit %d) and %d bytes of annotations (limit %d); "+
		"about %d repositories fit. Shorten spec.integration.repositories, or remove entries from the repository lists in ConfigMap %s",
		capacity+1, plan.dataBytes, corev1.MaxSecretSize, plan.annotationBytes, apivalidation.TotalAnnotationSizeLimitB, capacity, over.Name+gitopsStateConfigMapSuffix)
	if msg != want {
		t.Fatalf("refusal:\n got %q\nwant %q", msg, want)
	}
	t.Logf("the refusal: %s", msg)
	if plan.dataBytes <= corev1.MaxSecretSize {
		t.Fatalf("the refused list plans %d bytes of data, inside the limit", plan.dataBytes)
	}
	if strings.Contains(msg, "repo-") || strings.Contains(msg, minterLimitOrg) {
		t.Fatalf("the refusal names a repository or the organisation: %q", msg)
	}
}

// A fresh install with a list the minter cannot hold applies nothing: no
// repository list, no minter policy, no workload. Shortening the list clears
// the refusal and the install comes up.
func TestAFreshInstallOverTheMinterLimitAppliesNothing(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	capacity := limitMinterCapacity(t)
	agent := limitGitHubAgent(capacity + 1)
	r, cl := sizeFixture(t, agent, minterLimitBase(policy))

	got := reconcileOnce(t, r, cl, agent)
	ready := limitReadyCondition(got)
	if got.Status.Phase != degradedPhase || ready.Status != metav1.ConditionFalse || ready.Reason != reasonMinterPolicyListRefused {
		t.Fatalf("phase %q, Ready %s/%s; want Degraded, False/%s", got.Status.Phase, ready.Status, ready.Reason, reasonMinterPolicyListRefused)
	}
	if !strings.Contains(ready.Message, fmt.Sprintf("about %d repositories fit", capacity)) || !strings.HasSuffix(ready.Message, minterListRefusedParkedSuffix) {
		t.Fatalf("Ready message: %q", ready.Message)
	}
	if strings.Contains(ready.Message, "repo-") {
		t.Fatalf("the Ready message names a repository: %q", ready.Message)
	}
	if _, exists := limitStateLists(t, cl, agent); exists {
		t.Fatalf("the gitops-state ConfigMap was created for a refused list")
	}
	if keys := minterLimitKeyHashes(limitMinter(t, cl, agent)); len(keys) != 0 {
		t.Fatalf("%d minter policies were written for a refused list", len(keys))
	}
	if deployments := limitDeployments(t, cl); len(deployments) != 0 {
		t.Fatalf("workloads were rendered for a refused list: %v", deployments)
	}
	// A quiet pass writes nothing.
	settled := got.ResourceVersion
	if again := reconcileOnce(t, r, cl, agent); again.ResourceVersion != settled {
		t.Fatalf("a second pass over the refused list wrote the PlatformAgent")
	}

	limitSetRepositories(t, cl, agent, limitRepositories("github", capacity))
	got = reconcileOnce(t, r, cl, agent)
	if ready := limitReadyCondition(got); ready.Reason == reasonMinterPolicyListRefused {
		t.Fatalf("the shortened list is still refused: %q", ready.Message)
	}
	lists, exists := limitStateLists(t, cl, agent)
	if !exists {
		t.Fatalf("the shortened list was not seeded")
	}
	if entries, err := parseManagedRepoEntries(lists[gitopsStateManagedReposKey]); err != nil || len(entries) != capacity {
		t.Fatalf("managed_repos holds %d entries (err %v), want %d", len(entries), err, capacity)
	}
	if keys := minterLimitKeyHashes(limitMinter(t, cl, agent)); len(keys) != capacity {
		t.Fatalf("%d minter policies, want %d", len(keys), capacity)
	}
	if deployments := limitDeployments(t, cl); len(deployments) == 0 {
		t.Fatalf("no workload was rendered once the list fits")
	}
}

// An install that fitted, edited to a list that does not, keeps what it had:
// the lists, every minter policy and the workloads are as the last accepted
// spec left them. A repository an administrator removes from the lists still
// loses its policy while the spec stands refused, and shortening the spec
// clears the refusal.
func TestAnEditOverTheMinterLimitKeepsTheLastAppliedState(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	capacity := limitMinterCapacity(t)
	const before = 100
	agent := limitGitHubAgent(before)
	r, cl := sizeFixture(t, agent, minterLimitBase(policy))
	ctx := context.Background()

	got := reconcileOnce(t, r, cl, agent)
	if ready := limitReadyCondition(got); ready.Reason == reasonMinterPolicyListRefused {
		t.Fatalf("%d repositories are refused: %q", before, ready.Message)
	}
	listsBefore, _ := limitStateLists(t, cl, agent)
	policiesBefore := minterLimitKeyHashes(limitMinter(t, cl, agent))
	if len(policiesBefore) != before {
		t.Fatalf("%d minter policies before the edit, want %d", len(policiesBefore), before)
	}
	// Settle, so the workloads' resource versions are the steady state.
	reconcileOnce(t, r, cl, agent)
	deploymentsBefore := limitDeployments(t, cl)
	if len(deploymentsBefore) == 0 {
		t.Fatalf("no workload before the edit")
	}

	limitSetRepositories(t, cl, agent, limitRepositories("github", capacity+1))
	got = reconcileOnce(t, r, cl, agent)
	ready := limitReadyCondition(got)
	if got.Status.Phase != degradedPhase || ready.Reason != reasonMinterPolicyListRefused {
		t.Fatalf("phase %q, Ready %s/%s; want Degraded and %s", got.Status.Phase, ready.Status, ready.Reason, reasonMinterPolicyListRefused)
	}
	listsAfter, _ := limitStateLists(t, cl, agent)
	for _, key := range []string{gitopsStateManagedReposKey, gitopsStateContextReposKey, gitopsStateProjectReposKey} {
		if listsAfter[key] != listsBefore[key] {
			t.Fatalf("%s changed under a refused spec", key)
		}
	}
	policiesAfter := minterLimitKeyHashes(limitMinter(t, cl, agent))
	if len(policiesAfter) != len(policiesBefore) {
		t.Fatalf("%d minter policies after the refused edit, %d before", len(policiesAfter), len(policiesBefore))
	}
	for key, hash := range policiesBefore {
		if policiesAfter[key] != hash {
			t.Fatalf("a minter policy changed under a refused spec")
		}
	}
	for name, version := range limitDeployments(t, cl) {
		if deploymentsBefore[name] != version {
			t.Fatalf("Deployment %s was written under a refused spec", name)
		}
	}

	// An administrator's removal from the lists is still a revocation.
	state := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace}, state); err != nil {
		t.Fatalf("get gitops state: %v", err)
	}
	state.Data[gitopsStateManagedReposKey] = minterLimitList(t, minterLimitRepos(0, before-1, 0))
	if err := cl.Update(ctx, state); err != nil {
		t.Fatalf("update gitops state: %v", err)
	}
	got = reconcileOnce(t, r, cl, agent)
	if ready := limitReadyCondition(got); ready.Reason != reasonMinterPolicyListRefused {
		t.Fatalf("after the removal: Ready %s/%s", ready.Status, ready.Reason)
	}
	removed := minterLimitRepos(before-1, 1, 0)[0] + minterPolicyKeySuffix
	policiesAfter = minterLimitKeyHashes(limitMinter(t, cl, agent))
	if _, held := policiesAfter[removed]; held || len(policiesAfter) != before-1 {
		t.Fatalf("the removed repository kept its policy under a refused spec (%d policies)", len(policiesAfter))
	}

	limitSetRepositories(t, cl, agent, limitRepositories("github", before+1))
	got = reconcileOnce(t, r, cl, agent)
	if ready := limitReadyCondition(got); ready.Reason == reasonMinterPolicyListRefused {
		t.Fatalf("the shortened list is still refused: %q", ready.Message)
	}
	if keys := minterLimitKeyHashes(limitMinter(t, cl, agent)); len(keys) != before+1 {
		t.Fatalf("%d minter policies after the list was shortened, want %d", len(keys), before+1)
	}
}

// limitSettledInstall is a GitHub install of n repositories that fits,
// reconciled until settled, with the minter policies it holds.
func limitSettledInstall(t *testing.T, n int) (*PlatformAgentReconciler, client.Client, *agentv1alpha1.PlatformAgent, map[string][32]byte) {
	t.Helper()
	agent := limitGitHubAgent(n)
	r, cl := sizeFixture(t, agent, minterLimitBase(chartMinterDefaultPolicy(t)))
	reconcileOnce(t, r, cl, agent)
	reconcileOnce(t, r, cl, agent)
	policies := minterLimitKeyHashes(limitMinter(t, cl, agent))
	if len(policies) != n {
		t.Fatalf("%d minter policies on the settled install, want %d", len(policies), n)
	}
	return r, cl, agent, policies
}

// limitEditIntegration stores an edit of the agent's spec.integration.
func limitEditIntegration(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent, edit func(*agentv1alpha1.PlatformAgentIntegrationSpec)) {
	t.Helper()
	ctx := context.Background()
	stored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), stored); err != nil {
		t.Fatalf("get agent: %v", err)
	}
	edit(stored.Spec.Integration)
	if err := cl.Update(ctx, stored); err != nil {
		t.Fatalf("update agent: %v", err)
	}
}

func limitSamePolicies(t *testing.T, got, want map[string][32]byte) {
	t.Helper()
	if len(got) != len(want) {
		t.Fatalf("%d minter policies under the refused spec, %d before it", len(got), len(want))
	}
	for key, hash := range want {
		if got[key] != hash {
			t.Fatalf("a minter policy changed under the refused spec")
		}
	}
}

// A refused pass writes no minter policy from the refused spec. The policy
// sync takes the organisation and the GitHub host from the spec, so a refused
// edit that also changes either must not reach it: it would prune every
// working policy, or write policies for the organisation the refused spec
// names. A repository an administrator removes from the stored lists still
// loses its policy.
func TestARefusedSpecIsNotWhatTheMinterPoliciesAreSyncedFrom(t *testing.T) {
	capacity := limitMinterCapacity(t)
	const before = 100
	ctx := context.Background()
	refused := func(t *testing.T, r *PlatformAgentReconciler, cl client.Client, agent *agentv1alpha1.PlatformAgent) {
		t.Helper()
		got := reconcileOnce(t, r, cl, agent)
		if ready := limitReadyCondition(got); ready.Reason != reasonMinterPolicyListRefused {
			t.Fatalf("Ready %s/%s: %s; want %s", ready.Status, ready.Reason, ready.Message, reasonMinterPolicyListRefused)
		}
	}

	t.Run("an edit that also changes the organisation prunes nothing", func(t *testing.T) {
		r, cl, agent, policies := limitSettledInstall(t, before)
		limitEditIntegration(t, cl, agent, func(in *agentv1alpha1.PlatformAgentIntegrationSpec) {
			in.Forges[0].Namespace = "other-org"
			in.Repositories = limitRepositories("github", capacity+1)
		})
		refused(t, r, cl, agent)
		limitSamePolicies(t, minterLimitKeyHashes(limitMinter(t, cl, agent)), policies)

		// An administrator's removal from the stored lists is still a
		// revocation, with the refused spec naming another organisation.
		state := &corev1.ConfigMap{}
		if err := cl.Get(ctx, client.ObjectKey{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace}, state); err != nil {
			t.Fatalf("get gitops state: %v", err)
		}
		state.Data[gitopsStateManagedReposKey] = minterLimitList(t, minterLimitRepos(0, before-1, 0))
		if err := cl.Update(ctx, state); err != nil {
			t.Fatalf("update gitops state: %v", err)
		}
		refused(t, r, cl, agent)
		after := minterLimitKeyHashes(limitMinter(t, cl, agent))
		removed := minterLimitRepos(before-1, 1, 0)[0] + minterPolicyKeySuffix
		if _, held := after[removed]; held || len(after) != before-1 {
			t.Fatalf("the removed repository kept its policy (%d policies, want %d)", len(after), before-1)
		}
	})

	t.Run("an edit that also changes the GitHub host prunes nothing", func(t *testing.T) {
		r, cl, agent, policies := limitSettledInstall(t, before)
		limitEditIntegration(t, cl, agent, func(in *agentv1alpha1.PlatformAgentIntegrationSpec) {
			in.Forges[0].Provider = agentv1alpha1.GitProviderGitHub
			in.Forges[0].Host = "ghe.example.com"
			in.Repositories = limitRepositories("github", capacity+50)
		})
		refused(t, r, cl, agent)
		limitSamePolicies(t, minterLimitKeyHashes(limitMinter(t, cl, agent)), policies)
	})

	t.Run("an edit that names another organisation grants it nothing", func(t *testing.T) {
		r, cl, agent, policies := limitSettledInstall(t, before)
		// Repositories of another organisation in the stored lists: the
		// minter is scoped to the install's organisation and holds no policy
		// for them.
		const elsewhere = 5
		state := &corev1.ConfigMap{}
		if err := cl.Get(ctx, client.ObjectKey{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace}, state); err != nil {
			t.Fatalf("get gitops state: %v", err)
		}
		entries, err := parseManagedRepoEntries(state.Data[gitopsStateManagedReposKey])
		if err != nil {
			t.Fatal(err)
		}
		for i := range elsewhere {
			entries = append(entries, agentv1alpha1.ManagedRepoEntry{Type: agentv1alpha1.GitProviderGitHub, URL: fmt.Sprintf("https://github.com/other-org/elsewhere-%d", i)})
		}
		body, err := json.Marshal(entries)
		if err != nil {
			t.Fatal(err)
		}
		state.Data[gitopsStateManagedReposKey] = string(body)
		if err := cl.Update(ctx, state); err != nil {
			t.Fatalf("update gitops state: %v", err)
		}
		reconcileOnce(t, r, cl, agent)
		limitSamePolicies(t, minterLimitKeyHashes(limitMinter(t, cl, agent)), policies)

		limitEditIntegration(t, cl, agent, func(in *agentv1alpha1.PlatformAgentIntegrationSpec) {
			in.Forges[0].Namespace = "other-org"
			in.Repositories = limitRepositories("github", capacity+1)
		})
		refused(t, r, cl, agent)
		after := minterLimitKeyHashes(limitMinter(t, cl, agent))
		for i := range elsewhere {
			if _, granted := after[fmt.Sprintf("elsewhere-%d%s", i, minterPolicyKeySuffix)]; granted {
				t.Fatalf("a refused spec was granted a minter policy for its organisation's repository")
			}
		}
		limitSamePolicies(t, after, policies)
	})
}

// A list written before its size could be judged, because the minter policy
// ConfigMap was not there on the first reconcile or had no base template, is
// refused once it can be: it is past the limit and the minter holds a policy
// for none of it. Admission still admits a spec that adds nothing to those
// lists, so the list can be shortened; the refusal clears when the stored
// lists fit.
func TestAListWrittenBeforeTheMinterConfigMapIsRefusedOnceItCanBeSized(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	capacity := limitMinterCapacity(t)
	const extra = 50
	ctx := context.Background()

	for _, tc := range []struct {
		name string
		// early is the minter policy ConfigMap on the first reconcile, or nil.
		early *corev1.ConfigMap
	}{
		{"no minter policy ConfigMap on the first reconcile", nil},
		{"a minter policy ConfigMap with an empty base template", minterLimitBase("")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := limitGitHubAgent(capacity + extra)
			var objs []client.Object
			if tc.early != nil {
				objs = append(objs, tc.early)
			}
			r, cl := sizeFixture(t, agent, objs...)

			got := reconcileOnce(t, r, cl, agent)
			if ready := limitReadyCondition(got); ready.Reason == reasonMinterPolicyListRefused {
				t.Fatalf("refused before the list could be sized: %q", ready.Message)
			}
			lists, _ := limitStateLists(t, cl, agent)
			if entries, err := parseManagedRepoEntries(lists[gitopsStateManagedReposKey]); err != nil || len(entries) != capacity+extra {
				t.Fatalf("managed_repos holds %d entries (err %v), want %d", len(entries), err, capacity+extra)
			}

			// The base template arrives.
			if tc.early == nil {
				if err := cl.Create(ctx, minterLimitBase(policy)); err != nil {
					t.Fatal(err)
				}
			} else {
				minter := limitMinter(t, cl, agent)
				minter.Data[minterBaseTemplateKey] = policy
				if err := cl.Update(ctx, minter); err != nil {
					t.Fatal(err)
				}
			}
			got = reconcileOnce(t, r, cl, agent)
			ready := limitReadyCondition(got)
			if got.Status.Phase != degradedPhase || ready.Reason != reasonMinterPolicyListRefused {
				t.Fatalf("phase %q, Ready %s/%s; want Degraded and %s", got.Status.Phase, ready.Status, ready.Reason, reasonMinterPolicyListRefused)
			}
			for _, want := range []string{
				fmt.Sprintf("hold %d GitHub repositories and the operator has written a token minter policy for none of them", capacity+extra),
				fmt.Sprintf("about %d repositories fit", capacity),
				"Remove entries from the lists",
			} {
				if !strings.Contains(ready.Message, want) {
					t.Fatalf("the Ready message does not say %q: %q", want, ready.Message)
				}
			}
			if strings.Contains(ready.Message, "repo-") || strings.Contains(ready.Message, minterLimitOrg) {
				t.Fatalf("the Ready message names a repository or the organisation: %q", ready.Message)
			}
			// Nothing stored says why no policy is held, so the message
			// gives no cause.
			if strings.Contains(ready.Message, "written before") {
				t.Fatalf("the Ready message states a cause it cannot know: %q", ready.Message)
			}
			if keys := minterLimitKeyHashes(limitMinter(t, cl, agent)); len(keys) != 0 {
				t.Fatalf("%d minter policies were written for lists that do not fit", len(keys))
			}

			// Admission judges what a spec adds: this one adds nothing.
			stored := &agentv1alpha1.PlatformAgent{}
			if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), stored); err != nil {
				t.Fatal(err)
			}
			if msg, err := MinterListRefusal(ctx, cl, stored); err != nil || msg != "" {
				t.Fatalf("admission refuses a spec that adds nothing to the lists: %q, err %v", msg, err)
			}

			// Shortening the spec alone leaves the stored lists as they are.
			limitSetRepositories(t, cl, agent, limitRepositories("github", capacity))
			got = reconcileOnce(t, r, cl, agent)
			if ready := limitReadyCondition(got); ready.Reason != reasonMinterPolicyListRefused {
				t.Fatalf("with the lists still past the limit: Ready %s/%s", ready.Status, ready.Reason)
			}
			// So does declaring no repository at all.
			limitSetRepositories(t, cl, agent, nil)
			got = reconcileOnce(t, r, cl, agent)
			if ready := limitReadyCondition(got); ready.Reason != reasonMinterPolicyListRefused {
				t.Fatalf("a spec with no repositories released lists still past the limit: Ready %s/%s", ready.Status, ready.Reason)
			}
			// Removing the entries from the lists too clears it.
			state := &corev1.ConfigMap{}
			if err := cl.Get(ctx, client.ObjectKey{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace}, state); err != nil {
				t.Fatal(err)
			}
			state.Data[gitopsStateManagedReposKey] = minterLimitList(t, minterLimitRepos(0, capacity, 0))
			if err := cl.Update(ctx, state); err != nil {
				t.Fatal(err)
			}
			got = reconcileOnce(t, r, cl, agent)
			if ready := limitReadyCondition(got); ready.Reason == reasonMinterPolicyListRefused {
				t.Fatalf("lists that fit are still refused: %q", ready.Message)
			}
			if keys := minterLimitKeyHashes(limitMinter(t, cl, agent)); len(keys) != capacity {
				t.Fatalf("%d minter policies once the lists fit, want %d", len(keys), capacity)
			}
		})
	}
}

// The stored-list refusal asks whether the operator wrote a policy for any
// listed repository, which is a key the managed-keys annotation tracks. The
// chart and the kustomize template both create the minter policy ConfigMap
// with a policy for the install's primary repository beside default.yaml,
// and no annotation: that key is not one the operator wrote, so lists past
// the limit beside it are refused as they are beside default.yaml alone. An
// install whose operator wrote policies, however few, is not refused: it
// reconciles under MinterPolicyOverLimit as before.
func TestTheStoredListRefusalCountsThePoliciesTheOperatorWrote(t *testing.T) {
	// Both templates carry the key this test builds.
	for path, key := range map[string]string{
		minterChartTemplatePath: "  {{ $repo }}.yaml: |",
		"../../config/integrations/github/configmap.yaml.template": "  ${GITHUB_REPO}.yaml: |",
	} {
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(raw), key) || strings.Contains(string(raw), AnnotationManagedMinterKeys) {
			t.Fatalf("%s no longer renders the primary repository's policy without the managed-keys annotation; this test's ConfigMap is not the template's", path)
		}
	}
	policy := chartMinterDefaultPolicy(t)
	capacity := limitMinterCapacity(t)
	const (
		over = 50
		few  = 20
	)
	names := minterLimitRepos(0, capacity+over, 0)
	primary := names[0] + minterPolicyKeySuffix
	fromTemplate := func() *corev1.ConfigMap {
		cm := minterLimitBase(policy)
		cm.Data[primary] = renderRepoPolicy(policy, []string{names[0]})
		return cm
	}
	synced := func(base *corev1.ConfigMap, repos []string) *corev1.ConfigMap {
		cm := minterLimitSync(t, base, repos)
		cm.ResourceVersion = ""
		return cm
	}
	emptied := synced(minterLimitBase(policy), names[1:1+few])
	for key := range minterLimitKeyHashes(emptied) {
		delete(emptied.Data, key)
	}
	for _, c := range []struct {
		name    string
		minter  *corev1.ConfigMap
		refused bool
	}{
		{"default.yaml alone", minterLimitBase(policy), true},
		{"policies the operator tracks, removed from the data by hand", emptied, true},
		{"the template's ConfigMap: default.yaml and the primary repository's policy, nothing tracked", fromTemplate(), true},
		{"policies the operator tracks, for no listed repository", synced(minterLimitBase(policy), []string{"gone-a", "gone-b"}), true},
		{"an upgraded install: the operator wrote a few of the policies", synced(minterLimitBase(policy), names[1:1+few]), false},
		{"the operator wrote every policy that fits, and the list then grew", synced(minterLimitBase(policy), names[:capacity]), false},
		{"the template's ConfigMap once the operator has adopted the primary repository's policy", synced(fromTemplate(), names[:1]), false},
	} {
		t.Run(c.name, func(t *testing.T) {
			agent := limitGitHubAgent(1)
			state := &corev1.ConfigMap{
				ObjectMeta: metav1.ObjectMeta{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace},
				Data:       map[string]string{gitopsStateManagedReposKey: minterLimitList(t, names)},
			}
			_, cl := sizeFixture(t, agent, c.minter, state)
			msg, stored, err := minterListVerdict(context.Background(), cl, agent, true)
			if err != nil {
				t.Fatal(err)
			}
			if refused := msg != ""; refused != c.refused || stored != c.refused {
				t.Fatalf("refused %v (as stored lists: %v), want %v: %q", refused, stored, c.refused, msg)
			}
			if c.refused && !strings.Contains(msg, fmt.Sprintf("hold %d GitHub repositories", len(names))) {
				t.Fatalf("the refusal does not count the stored lists: %q", msg)
			}
		})
	}

	// Through the reconcile, on the template's ConfigMap: parked, and the
	// template's policy is left as the template wrote it.
	agent := limitGitHubAgent(1)
	state := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace},
		Data:       map[string]string{gitopsStateManagedReposKey: minterLimitList(t, names)},
	}
	r, cl := sizeFixture(t, agent, fromTemplate(), state)
	got := reconcileOnce(t, r, cl, agent)
	if ready := limitReadyCondition(got); got.Status.Phase != degradedPhase || ready.Reason != reasonMinterPolicyListRefused {
		t.Fatalf("phase %q, Ready %s/%s; want Degraded and %s", got.Status.Phase, ready.Status, ready.Reason, reasonMinterPolicyListRefused)
	}
	minter := limitMinter(t, cl, agent)
	if keys := minterLimitKeyHashes(minter); len(keys) != 1 || minter.Annotations[AnnotationManagedMinterKeys] != "" ||
		minter.Data[primary] != renderRepoPolicy(policy, []string{names[0]}) {
		t.Fatalf("the parked pass changed the template's ConfigMap: %d policies, annotation %q", len(keys), minter.Annotations[AnnotationManagedMinterKeys])
	}
}

// limitPaddedOver is a declaration limitPaddedInstall's minter policy
// ConfigMap cannot hold: its padded base policy leaves room for about 250.
const limitPaddedOver = 400

// limitPaddedInstall is limitSettledInstall on a base policy padded to about
// 4 KiB, so a few hundred repositories pass the limit and a refusal does not
// take a declaration of well over a thousand.
func limitPaddedInstall(t *testing.T, n int, edit func(*agentv1alpha1.PlatformAgent)) (*PlatformAgentReconciler, client.Client, *agentv1alpha1.PlatformAgent, map[string][32]byte) {
	t.Helper()
	agent := limitGitHubAgent(n)
	if edit != nil {
		edit(agent)
	}
	policy := chartMinterDefaultPolicy(t)
	head, rest, _ := strings.Cut(policy, "\n")
	r, cl := sizeFixture(t, agent, minterLimitBase(head+"\n# "+strings.Repeat("p", 4096)+"\n"+rest))
	reconcileOnce(t, r, cl, agent)
	reconcileOnce(t, r, cl, agent)
	policies := minterLimitKeyHashes(limitMinter(t, cl, agent))
	if len(policies) != n {
		t.Fatalf("%d minter policies on the settled install, want %d", len(policies), n)
	}
	return r, cl, agent, policies
}

// limitStoreList stores value under key in the agent's gitops-state ConfigMap.
func limitStoreList(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent, key, value string) {
	t.Helper()
	ctx := context.Background()
	state := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace}, state); err != nil {
		t.Fatalf("get gitops state: %v", err)
	}
	state.Data[key] = value
	if err := cl.Update(ctx, state); err != nil {
		t.Fatalf("update gitops state: %v", err)
	}
}

// A stored list that does not parse leaves nothing to size, so a spec that
// adds GitHub repositories to another list is not merged past it: the pass
// returns an error that names the list and merges nothing, reports the list
// on the status under the reason a list that does not parse already has, and
// admission's half of the check returns the same error (the webhook admits on
// it with a warning). Once the list is repaired the same spec is refused. A
// spec that adds nothing reconciles as before. null is not an empty list to
// any reader of these lists, so it is broken here too.
func TestAStoredListThatDoesNotParseIsNotMergedPast(t *testing.T) {
	const before = 100
	ctx := context.Background()
	for _, broken := range []string{"{broken", "null"} {
		t.Run("context_repos is "+broken, func(t *testing.T) {
			r, cl, agent, policies := limitPaddedInstall(t, before, nil)
			limitStoreList(t, cl, agent, gitopsStateContextReposKey, broken)
			// A spec that adds nothing still reconciles.
			if ready := limitReadyCondition(reconcileOnce(t, r, cl, agent)); ready.Reason == reasonMinterPolicyListRefused {
				t.Fatalf("a spec that adds nothing was refused: %q", ready.Message)
			}

			limitSetRepositories(t, cl, agent, limitRepositories("github", limitPaddedOver))
			_, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
			if err == nil || !strings.Contains(err.Error(), gitopsStateContextReposKey+" in ConfigMap "+agent.Name+gitopsStateConfigMapSuffix+" does not parse") {
				t.Fatalf("Reconcile returned %v; want an error that names the list that does not parse", err)
			}
			if strings.Contains(err.Error(), "broken") || strings.Contains(err.Error(), "repo-") {
				t.Fatalf("the error quotes a list value: %v", err)
			}
			lists, _ := limitStateLists(t, cl, agent)
			if entries, perr := parseManagedRepoEntries(lists[gitopsStateManagedReposKey]); perr != nil || len(entries) != before {
				t.Fatalf("managed_repos holds %d entries (err %v) after a pass that could not size the lists, want %d", len(entries), perr, before)
			}
			limitSamePolicies(t, minterLimitKeyHashes(limitMinter(t, cl, agent)), policies)
			got := &agentv1alpha1.PlatformAgent{}
			if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
				t.Fatal(err)
			}
			ready := limitReadyCondition(got)
			if got.Status.Phase != degradedPhase || ready.Status != metav1.ConditionFalse || ready.Reason != conditionReasonCorruptManagedRepos ||
				!strings.Contains(ready.Message, gitopsStateContextReposKey+" in ConfigMap "+agent.Name+gitopsStateConfigMapSuffix+" does not parse") {
				t.Fatalf("phase %q, Ready %s/%s: %q; want Degraded and %s naming the list", got.Status.Phase, ready.Status, ready.Reason, ready.Message, conditionReasonCorruptManagedRepos)
			}
			if strings.Contains(ready.Message, "broken") || strings.Contains(ready.Message, "repo-") {
				t.Fatalf("the Ready message quotes a list value: %q", ready.Message)
			}
			if msg, err := MinterListRefusal(ctx, cl, got); err == nil || msg != "" {
				t.Fatalf("admission's check returned %q, err %v; want the error the webhook warns on", msg, err)
			}

			// Repaired, the same spec is refused and still nothing is merged.
			limitStoreList(t, cl, agent, gitopsStateContextReposKey, "[]")
			if ready := limitReadyCondition(reconcileOnce(t, r, cl, agent)); ready.Reason != reasonMinterPolicyListRefused {
				t.Fatalf("once the list parses: Ready %s/%s, want %s", ready.Status, ready.Reason, reasonMinterPolicyListRefused)
			}
			lists, _ = limitStateLists(t, cl, agent)
			if entries, perr := parseManagedRepoEntries(lists[gitopsStateManagedReposKey]); perr != nil || len(entries) != before {
				t.Fatalf("managed_repos holds %d entries (err %v) under the refusal, want %d", len(entries), perr, before)
			}
		})
	}
}

// A spec the GitHub organisation cannot be read from leaves nothing to size
// either: the sync skips it before it parses a list. A refused entry on a
// second GitHub forge with another namespace is one. A spec that adds GitHub
// repositories is then not merged: the pass returns an error that says why,
// and writes nothing. Without the bad entry the same spec is refused for its
// size. A spec that carries the bad entry and adds nothing reconciles.
func TestASpecWhoseOrganisationDoesNotResolveIsNotMergedPast(t *testing.T) {
	const before = 100
	ctx := context.Background()
	r, cl, agent, policies := limitPaddedInstall(t, before, nil)
	other := agentv1alpha1.ForgeSpec{Name: "github-other", Namespace: "other-org"}
	refused := agentv1alpha1.RepositorySpec{Forge: "github-other", Repository: "gitlab.com/x/y", Role: agentv1alpha1.RepositoryRoleManaged}

	limitSetRepositories(t, cl, agent, append(limitRepositories("github", before), refused), other)
	stored := reconcileOnce(t, r, cl, agent)
	if _, skip := minterPrimaryOrg(stored); skip == "" {
		t.Fatalf("the fixture's organisation resolves; the case needs one that does not")
	}
	limitSamePolicies(t, minterLimitKeyHashes(limitMinter(t, cl, agent)), policies)

	limitSetRepositories(t, cl, agent, append(limitRepositories("github", limitPaddedOver), refused))
	// The status a settled install can carry into the edit: it must not be
	// left standing.
	stale := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), stale); err != nil {
		t.Fatal(err)
	}
	stale.Status.Phase = "Running"
	meta.SetStatusCondition(&stale.Status.Conditions, metav1.Condition{Type: "Ready", Status: metav1.ConditionTrue, Reason: "Running", Message: "ready"})
	if err := cl.Status().Update(ctx, stale); err != nil {
		t.Fatal(err)
	}
	_, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
	if err == nil || !strings.Contains(err.Error(), "cannot be checked against the token minter's size") || !strings.Contains(err.Error(), "organisation") {
		t.Fatalf("Reconcile returned %v; want an error that says the organisation cannot be read", err)
	}
	held := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), held); err != nil {
		t.Fatal(err)
	}
	ready := limitReadyCondition(held)
	if held.Status.Phase != degradedPhase || ready.Status != metav1.ConditionFalse || ready.Reason != conditionReasonInvalidGitRepoURL {
		t.Fatalf("phase %q, Ready %s/%s: %q; want Degraded and %s in place of the earlier Ready=True", held.Status.Phase, ready.Status, ready.Reason, ready.Message, conditionReasonInvalidGitRepoURL)
	}
	for _, want := range []string{
		fmt.Sprintf("integration.repositories[%d].repository", limitPaddedOver),
		"cannot be checked against the token minter's size",
		"is not rendered until spec.integration is corrected",
	} {
		if !strings.Contains(ready.Message, want) {
			t.Fatalf("the Ready message does not say %q: %q", want, ready.Message)
		}
	}
	lists, _ := limitStateLists(t, cl, agent)
	if entries, perr := parseManagedRepoEntries(lists[gitopsStateManagedReposKey]); perr != nil || len(entries) != before {
		t.Fatalf("managed_repos holds %d entries (err %v) after a pass that could not size the lists, want %d", len(entries), perr, before)
	}
	limitSamePolicies(t, minterLimitKeyHashes(limitMinter(t, cl, agent)), policies)
	got := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
		t.Fatal(err)
	}
	if msg, err := MinterListRefusal(ctx, cl, got); err == nil || msg != "" {
		t.Fatalf("admission's check returned %q, err %v; want the error the webhook warns on", msg, err)
	}

	// With the entry removed the organisation resolves and the list is sized.
	limitSetRepositories(t, cl, agent, limitRepositories("github", limitPaddedOver))
	if ready := limitReadyCondition(reconcileOnce(t, r, cl, agent)); ready.Reason != reasonMinterPolicyListRefused {
		t.Fatalf("once the organisation resolves: Ready %s/%s, want %s", ready.Status, ready.Reason, reasonMinterPolicyListRefused)
	}
	lists, _ = limitStateLists(t, cl, agent)
	if entries, perr := parseManagedRepoEntries(lists[gitopsStateManagedReposKey]); perr != nil || len(entries) != before {
		t.Fatalf("managed_repos holds %d entries (err %v) under the refusal, want %d", len(entries), perr, before)
	}
}

// A first install can be in that state from its first pass: one GitHub forge
// with no namespace, repositories written owner/name, one mistyped
// repository the agent writes to, and a minter policy ConfigMap with a base
// template. The pass returns the error, merges and renders nothing, still
// applies the network guardrails, and the status says which field is refused.
// The mistyped value here carries a token, as a clone URL can: the log names
// the field and never the value, and neither does the returned error.
func TestAFirstInstallWhoseOrganisationDoesNotResolveReportsTheField(t *testing.T) {
	const (
		declared = 10
		token    = "ghp_PROBESECRET123"
	)
	var logged []string
	ctx := logf.IntoContext(context.Background(), funcr.New(func(_, args string) { logged = append(logged, args) }, funcr.Options{}))
	agent := limitGitHubAgent(declared)
	agent.Spec.Integration.Forges[0].Namespace = ""
	for i := range agent.Spec.Integration.Repositories {
		agent.Spec.Integration.Repositories[i].Repository = minterLimitOrg + "/" + agent.Spec.Integration.Repositories[i].Repository
	}
	agent.Spec.Integration.Repositories = append(agent.Spec.Integration.Repositories,
		agentv1alpha1.RepositorySpec{Forge: "github", Repository: "https://" + token + "@github.com/" + minterLimitOrg, Role: agentv1alpha1.RepositoryRoleManaged})
	r, cl := sizeFixture(t, agent, minterLimitBase(chartMinterDefaultPolicy(t)))

	_, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
	if err == nil || !strings.Contains(err.Error(), "cannot be checked against the token minter's size") {
		t.Fatalf("Reconcile returned %v; want the error for a spec that cannot be sized", err)
	}
	if strings.Contains(err.Error(), token) {
		t.Fatalf("the returned error, which the operator logs, quotes the refused value: %v", err)
	}
	field := fmt.Sprintf("integration.repositories[%d].repository", declared)
	fieldLogged := false
	for _, line := range logged {
		if strings.Contains(line, token) {
			t.Fatalf("a log line quotes the refused value: %s", line)
		}
		fieldLogged = fieldLogged || (strings.Contains(line, "cannot be checked against the token minter's size") && strings.Contains(line, field))
	}
	if !fieldLogged {
		t.Fatalf("no log line reports the hold with the refused field %s: %q", field, logged)
	}
	policies := &networkingv1.NetworkPolicyList{}
	if err := cl.List(ctx, policies, client.InNamespace(agent.Namespace)); err != nil {
		t.Fatal(err)
	}
	if len(policies.Items) == 0 {
		t.Fatalf("the held pass applied no network guardrail")
	}
	got := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
		t.Fatal(err)
	}
	ready := limitReadyCondition(got)
	if got.Status.Phase != degradedPhase || ready.Status != metav1.ConditionFalse || ready.Reason != conditionReasonInvalidGitRepoURL {
		t.Fatalf("phase %q, Ready %s/%s: %q; want Degraded and %s", got.Status.Phase, ready.Status, ready.Reason, ready.Message, conditionReasonInvalidGitRepoURL)
	}
	if want := fmt.Sprintf("integration.repositories[%d].repository", declared); !strings.Contains(ready.Message, want) {
		t.Fatalf("the Ready message does not name the refused field %s: %q", want, ready.Message)
	}
	if _, exists := limitStateLists(t, cl, agent); exists {
		t.Fatalf("the repository lists were written on a pass that could not size them")
	}
	if keys := minterLimitKeyHashes(limitMinter(t, cl, agent)); len(keys) != 0 {
		t.Fatalf("%d minter policies were written on a pass that could not size the lists", len(keys))
	}
	if deployments := limitDeployments(t, cl); len(deployments) != 0 {
		t.Fatalf("workloads were rendered on a pass that could not size the lists: %v", deployments)
	}
}

// The error for a list that does not parse is for GitHub additions only, and
// only where a list would change.
func TestAListThatDoesNotParseHoldsOnlyGitHubAdditions(t *testing.T) {
	const before = 100
	ctx := context.Background()

	t.Run("a stored-token forge's repository is merged beside it", func(t *testing.T) {
		r, cl, agent, policies := limitPaddedInstall(t, before, nil)
		limitStoreList(t, cl, agent, gitopsStateProjectReposKey, "{broken")
		gitlab := agentv1alpha1.ForgeSpec{Name: "gitlab", Provider: "gitlab", Namespace: "limit-group",
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitlab-token"}}
		limitSetRepositories(t, cl, agent, append(limitRepositories("github", before),
			agentv1alpha1.RepositorySpec{Forge: "gitlab", Repository: "docs", Role: agentv1alpha1.RepositoryRoleContext}), gitlab)
		reconcileOnce(t, r, cl, agent)
		lists, _ := limitStateLists(t, cl, agent)
		if !strings.Contains(lists[gitopsStateContextReposKey], "gitlab.com/limit-group/docs") {
			t.Fatalf("the GitLab context repository was not merged beside a list that does not parse: %q", lists[gitopsStateContextReposKey])
		}
		limitSamePolicies(t, minterLimitKeyHashes(limitMinter(t, cl, agent)), policies)
	})

	t.Run("one GitHub repository is held too, since nothing can be sized", func(t *testing.T) {
		r, cl, agent, policies := limitPaddedInstall(t, before, nil)
		limitStoreList(t, cl, agent, gitopsStateContextReposKey, "{broken")
		limitSetRepositories(t, cl, agent, limitRepositories("github", before+1))
		if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}); err == nil || !strings.Contains(err.Error(), "does not parse") {
			t.Fatalf("Reconcile returned %v; want the error for the list that does not parse", err)
		}
		lists, _ := limitStateLists(t, cl, agent)
		if entries, perr := parseManagedRepoEntries(lists[gitopsStateManagedReposKey]); perr != nil || len(entries) != before {
			t.Fatalf("managed_repos holds %d entries (err %v), want %d", len(entries), perr, before)
		}
		limitSamePolicies(t, minterLimitKeyHashes(limitMinter(t, cl, agent)), policies)
	})

	t.Run("the broken list is the one the spec adds to", func(t *testing.T) {
		r, cl, agent, policies := limitPaddedInstall(t, before, nil)
		limitStoreList(t, cl, agent, gitopsStateManagedReposKey, "{broken")
		limitSetRepositories(t, cl, agent, limitRepositories("github", limitPaddedOver))
		// No list would change, so there is nothing to hold: the pass runs,
		// the merge leaves the list alone and the sync skips.
		reconcileOnce(t, r, cl, agent)
		lists, _ := limitStateLists(t, cl, agent)
		if lists[gitopsStateManagedReposKey] != "{broken" {
			t.Fatalf("the list that does not parse was rewritten")
		}
		limitSamePolicies(t, minterLimitKeyHashes(limitMinter(t, cl, agent)), policies)
	})
}

// The parked pass prunes from the stored lists alone, and reads them as the
// full sync does: every list counts, a bare repository name stands for the
// policy of that name, the GitHub host is the one the ConfigMap records, and
// an entry no organisation makes readable holds every prune and is named in
// the status message.
func TestTheParkedPruneReadsTheStoredListsAsTheSyncDoes(t *testing.T) {
	const before = 100
	gone := minterLimitRepos(before-1, 1, 0)[0] + minterPolicyKeySuffix
	park := func(t *testing.T, r *PlatformAgentReconciler, cl client.Client, agent *agentv1alpha1.PlatformAgent) metav1.Condition {
		t.Helper()
		limitSetRepositories(t, cl, agent, limitRepositories("github", limitPaddedOver))
		ready := limitReadyCondition(reconcileOnce(t, r, cl, agent))
		if ready.Reason != reasonMinterPolicyListRefused {
			t.Fatalf("Ready %s/%s: %s; want %s", ready.Status, ready.Reason, ready.Message, reasonMinterPolicyListRefused)
		}
		return ready
	}
	// entries is the stored managed_repos with its last repository removed.
	entries := func(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent) []agentv1alpha1.ManagedRepoEntry {
		t.Helper()
		lists, _ := limitStateLists(t, cl, agent)
		all, err := parseManagedRepoEntries(lists[gitopsStateManagedReposKey])
		if err != nil || len(all) != before {
			t.Fatalf("managed_repos holds %d entries (err %v), want %d", len(all), err, before)
		}
		return all[:before-1]
	}
	store := func(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent, key string, list []agentv1alpha1.ManagedRepoEntry) {
		t.Helper()
		body, err := json.Marshal(list)
		if err != nil {
			t.Fatal(err)
		}
		limitStoreList(t, cl, agent, key, string(body))
	}

	t.Run("a bare repository name keeps its own policy and holds no prune", func(t *testing.T) {
		r, cl, agent, _ := limitPaddedInstall(t, before, nil)
		kept := entries(t, cl, agent)
		bare := minterLimitRepos(before-2, 1, 0)[0]
		kept[before-2] = agentv1alpha1.ManagedRepoEntry{Type: agentv1alpha1.GitProviderGitHub, URL: bare}
		store(t, cl, agent, gitopsStateManagedReposKey, kept)
		ready := park(t, r, cl, agent)
		after := minterLimitKeyHashes(limitMinter(t, cl, agent))
		if _, held := after[gone]; held || len(after) != before-1 {
			t.Fatalf("the removed repository kept its policy beside a bare name (%d policies, want %d)", len(after), before-1)
		}
		if _, held := after[bare+minterPolicyKeySuffix]; !held {
			t.Fatalf("the bare-named repository lost its policy")
		}
		if strings.Contains(ready.Message, "No minter policy is pruned while parked") {
			t.Fatalf("the status reports a held prune for a bare name: %q", ready.Message)
		}
	})

	t.Run("a context repository keeps its policy", func(t *testing.T) {
		r, cl, agent, _ := limitPaddedInstall(t, before, nil)
		const contextRepo = "context-only"
		store(t, cl, agent, gitopsStateContextReposKey, []agentv1alpha1.ManagedRepoEntry{
			{Type: agentv1alpha1.GitProviderGitHub, URL: "https://github.com/" + minterLimitOrg + "/" + contextRepo}})
		reconcileOnce(t, r, cl, agent)
		if _, held := minterLimitKeyHashes(limitMinter(t, cl, agent))[contextRepo+minterPolicyKeySuffix]; !held {
			t.Fatalf("the context repository got no policy from the accepted spec")
		}
		store(t, cl, agent, gitopsStateManagedReposKey, entries(t, cl, agent))
		park(t, r, cl, agent)
		after := minterLimitKeyHashes(limitMinter(t, cl, agent))
		if _, held := after[contextRepo+minterPolicyKeySuffix]; !held {
			t.Fatalf("the context repository lost its policy under the refused spec")
		}
		if _, held := after[gone]; held || len(after) != before {
			t.Fatalf("the removed repository kept its policy (%d policies, want %d)", len(after), before)
		}
	})

	t.Run("an entry no organisation makes readable holds the prune and is reported", func(t *testing.T) {
		r, cl, agent, policies := limitPaddedInstall(t, before, nil)
		kept := append(entries(t, cl, agent), agentv1alpha1.ManagedRepoEntry{Type: agentv1alpha1.GitProviderGitHub, URL: "not a repository"})
		store(t, cl, agent, gitopsStateManagedReposKey, kept)
		ready := park(t, r, cl, agent)
		limitSamePolicies(t, minterLimitKeyHashes(limitMinter(t, cl, agent)), policies)
		for _, want := range []string{
			"No minter policy is pruned while parked",
			fmt.Sprintf("%s[%d]", gitopsStateManagedReposKey, before-1),
		} {
			if !strings.Contains(ready.Message, want) {
				t.Fatalf("the Ready message does not say %q: %q", want, ready.Message)
			}
		}
		if strings.Contains(ready.Message, "not a repository") {
			t.Fatalf("the Ready message quotes the entry: %q", ready.Message)
		}
	})

	t.Run("a GitHub Enterprise Server install revokes a removed entry", func(t *testing.T) {
		r, cl, agent, _ := limitPaddedInstall(t, before, func(agent *agentv1alpha1.PlatformAgent) {
			agent.Spec.Integration.Forges[0].Provider = agentv1alpha1.GitProviderGitHub
			agent.Spec.Integration.Forges[0].Host = "ghe.example.com"
		})
		store(t, cl, agent, gitopsStateManagedReposKey, entries(t, cl, agent))
		park(t, r, cl, agent)
		after := minterLimitKeyHashes(limitMinter(t, cl, agent))
		if _, held := after[gone]; held || len(after) != before-1 {
			t.Fatalf("the removed repository kept its policy on a GitHub Enterprise Server install (%d policies, want %d)", len(after), before-1)
		}
	})

	// The one difference from the full sync: under a spec that declares no
	// organisation the full sync cannot read a bare name and prunes nothing.
	// The parked prune does not read the spec, so the bare name keeps its
	// policy and only a key no entry names goes.
	t.Run("under a spec with no organisation a bare name keeps its policy", func(t *testing.T) {
		r, cl, agent, _ := limitPaddedInstall(t, before, nil)
		// The stored list now names other repositories, more than fit and
		// none with a policy, and one of the settled ones by its bare name.
		bare := minterLimitRepos(before-2, 1, 0)[0]
		list := []agentv1alpha1.ManagedRepoEntry{{Type: agentv1alpha1.GitProviderGitHub, URL: bare}}
		for _, name := range minterLimitRepos(1000, limitPaddedOver, 0) {
			list = append(list, agentv1alpha1.ManagedRepoEntry{Type: agentv1alpha1.GitProviderGitHub, URL: "https://github.com/" + minterLimitOrg + "/" + name})
		}
		store(t, cl, agent, gitopsStateManagedReposKey, list)
		// No namespace on the forge and no repository: no organisation is
		// read from the spec.
		limitEditIntegration(t, cl, agent, func(in *agentv1alpha1.PlatformAgentIntegrationSpec) {
			in.Forges[0].Namespace = ""
			in.Repositories = nil
		})
		got := reconcileOnce(t, r, cl, agent)
		if org, skip := minterPrimaryOrg(got); org != "" || skip != "" {
			t.Fatalf("the fixture's spec resolves organisation %q (skip %q); the case needs none", org, skip)
		}
		if ready := limitReadyCondition(got); ready.Reason != reasonMinterPolicyListRefused {
			t.Fatalf("Ready %s/%s: %s; want %s", ready.Status, ready.Reason, ready.Message, reasonMinterPolicyListRefused)
		}
		after := minterLimitKeyHashes(limitMinter(t, cl, agent))
		if _, held := after[bare+minterPolicyKeySuffix]; !held || len(after) != 1 {
			t.Fatalf("%d policies, bare name kept %v; want the bare-named repository's policy alone: every other key is named by no entry", len(after), held)
		}
	})
}

// "About N repositories fit" counts the plan's repositories in key order, also
// while an entry nobody can read holds every prune. With 1,000 policies held
// and 500 repositories added, the figure is what fits of all 1,500, whether
// the added names sort before the held ones or after, and the same as with
// no such entry. A held policy the lists no longer name stays in the
// ConfigMap for as long as the prune is held, and takes its room.
func TestTheCapacityInARefusalCountsThePlanInKeyOrderWhileThePruneIsHeld(t *testing.T) {
	const (
		held  = 1000
		added = 500
		stale = 100
	)
	policy := chartMinterDefaultPolicy(t)
	named := func(prefix string, n int) []string {
		out := make([]string, 0, n)
		for i := range n {
			out = append(out, fmt.Sprintf("%s-%05d", prefix, i))
		}
		return out
	}
	unreadable := func(list string) string {
		return strings.TrimSuffix(list, "]") + `,{"type":"github","url":"not a url"}]`
	}
	capacity := func(minter *corev1.ConfigMap, list string, wantHeld bool) int {
		t.Helper()
		plan, ok := planMinterPolicySync(logr.Discard(), minterLimitAgent(), minter.DeepCopy(), list, "", "")
		if !ok || !plan.overLimit() || (len(plan.unreadable) > 0) != wantHeld {
			t.Fatalf("the plan: ok=%v overLimit=%v unreadable=%v, want a plan past the limit with the prune held: %v", ok, plan.overLimit(), plan.unreadable, wantHeld)
		}
		return minterPolicyCapacity(minter, plan)
	}
	tracked := named("m", held)
	minter := minterLimitSync(t, minterLimitBase(policy), tracked)
	for _, c := range []struct{ name, prefix string }{
		{"the added names sort before the held ones", "a"},
		{"the added names sort after the held ones", "z"},
	} {
		t.Run(c.name, func(t *testing.T) {
			list := minterLimitList(t, append(append([]string{}, tracked...), named(c.prefix, added)...))
			want := capacity(minter, list, false)
			if want <= held {
				t.Fatalf("with every entry readable %d repositories fit; the fixture must hold more than the %d it holds already", want, held)
			}
			if got := capacity(minter, unreadable(list), true); got != want {
				t.Fatalf("with the prune held, about %d repositories fit; with every entry readable, %d", got, want)
			}
		})
	}
	t.Run("a held policy the lists no longer name takes its room", func(t *testing.T) {
		withStale := minterLimitSync(t, minterLimitBase(policy), append(append([]string{}, tracked...), named("stale", stale)...))
		list := minterLimitList(t, append(append([]string{}, tracked...), named("a", added)...))
		pruned, kept := capacity(withStale, list, false), capacity(withStale, unreadable(list), true)
		// The stale names are as long as the others, give or take a policy
		// for the annotation's share.
		if kept >= pruned || kept < pruned-stale-stale/10 {
			t.Fatalf("with %d stale policies kept, about %d repositories fit; with them pruned, %d", stale, kept, pruned)
		}
	})
}

// The refusal counts what the merged lists would hold, not what the spec
// declares: with the lists full and a spec that declares two repositories,
// one of them new, it is one repository past what fits, and both remedies
// are named.
func TestTheRefusalCountsTheMergedLists(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	capacity := limitMinterCapacity(t)
	names := minterLimitRepos(0, capacity, 0)
	agent := limitGitHubAgent(1)
	agent.Spec.Integration.Repositories = append(agent.Spec.Integration.Repositories,
		agentv1alpha1.RepositorySpec{Forge: "github", Repository: "one-more", Role: agentv1alpha1.RepositoryRoleManaged})
	minter := minterLimitSync(t, minterLimitBase(policy), names)
	minter.ResourceVersion = ""
	state := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace},
		Data:       map[string]string{gitopsStateManagedReposKey: minterLimitList(t, names)},
	}
	_, cl := sizeFixture(t, agent, minter, state)
	msg, err := MinterListRefusal(context.Background(), cl, agent)
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{
		fmt.Sprintf("with this spec merged in: %d repositories, %d of them in the lists already", capacity+1, capacity),
		"Shorten spec.integration.repositories, or remove entries from the repository lists in ConfigMap " + state.Name,
	} {
		if !strings.Contains(msg, want) {
			t.Fatalf("the refusal does not say %q: %q", want, msg)
		}
	}
	if strings.Contains(msg, "this declares") || strings.Contains(msg, "one-more") {
		t.Fatalf("the refusal reads as a count of the declaration, or names a repository: %q", msg)
	}
}

// A ConfigMap the size check cannot read fails the pass, which is retried:
// the PlatformAgent is not parked on a read error, and nothing is written.
func TestAReadErrorInTheMinterCheckRetriesWithoutParking(t *testing.T) {
	capacity := limitMinterCapacity(t)
	agent := limitGitHubAgent(capacity + 1)
	r, cl := sizeFixture(t, agent, minterLimitBase(chartMinterDefaultPolicy(t)))
	ctx := context.Background()
	unreadable := interceptor.NewClient(cl.(client.WithWatch), interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*corev1.ConfigMap); ok && key.Name == minterConfigMapName {
				return errors.New("the API server is unreachable")
			}
			return c.Get(ctx, key, obj, opts...)
		},
	})
	failing := &PlatformAgentReconciler{Client: unreadable, APIReader: unreadable, Scheme: r.Scheme, Recorder: r.Recorder}
	if _, err := failing.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}); err == nil || !strings.Contains(err.Error(), "unreachable") {
		t.Fatalf("Reconcile returned %v; want the read error, so the pass is retried", err)
	}
	got := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
		t.Fatal(err)
	}
	if ready := limitReadyCondition(got); got.Status.Phase == degradedPhase || ready.Reason == reasonMinterPolicyListRefused {
		t.Fatalf("a read error parked the PlatformAgent: phase %q, Ready %s/%s", got.Status.Phase, ready.Status, ready.Reason)
	}
	if _, exists := limitStateLists(t, cl, agent); exists {
		t.Fatalf("the repository lists were written on a pass that could not size them")
	}
	if deployments := limitDeployments(t, cl); len(deployments) != 0 {
		t.Fatalf("workloads were rendered on a pass that could not size the list: %v", deployments)
	}
	// With the ConfigMap readable again the same list is refused.
	if ready := limitReadyCondition(reconcileOnce(t, r, cl, agent)); ready.Reason != reasonMinterPolicyListRefused {
		t.Fatalf("once readable: Ready %s/%s, want %s", ready.Status, ready.Reason, reasonMinterPolicyListRefused)
	}
}

// An install whose lists are already past the limit when this operator first
// reconciles it (a CRD raised by hand, on the release before) is not refused:
// its spec adds nothing, so it reconciles as before, with the policies it has
// and Degraded/MinterPolicyOverLimit. Adding a GitHub repository to it is
// refused; adding a stored-token forge's repository is not.
func TestAnInstallAlreadyOverTheMinterLimitReconcilesAsBefore(t *testing.T) {
	policy := chartMinterDefaultPolicy(t)
	capacity := limitMinterCapacity(t)
	const extra = 50
	declared := capacity + extra
	agent := limitGitHubAgent(declared)
	// The state the release before left: every declared repository in the
	// lists, and a minter policy for each one that fitted.
	names := minterLimitRepos(0, declared, 0)
	minter := minterLimitSync(t, minterLimitSync(t, minterLimitBase(policy), names[:capacity]), names)
	minter.ResourceVersion = ""
	held := len(minterLimitKeyHashes(minter))
	if held != capacity {
		t.Fatalf("the fixture holds %d policies, want %d", held, capacity)
	}
	state := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace},
		Data:       map[string]string{gitopsStateManagedReposKey: minterLimitList(t, names)},
	}
	r, cl := sizeFixture(t, agent, minter, state)

	got := reconcileOnce(t, r, cl, agent)
	if ready := limitReadyCondition(got); ready.Reason == reasonMinterPolicyListRefused {
		t.Fatalf("an install already over the limit is refused on upgrade: %q", ready.Message)
	}
	d := meta.FindStatusCondition(got.Status.Conditions, degradedConditionType)
	if d == nil || d.Status != metav1.ConditionTrue || d.Reason != conditionReasonMinterPolicyOverLimit {
		t.Fatalf("Degraded = %+v, want %s as before", d, conditionReasonMinterPolicyOverLimit)
	}
	if !strings.Contains(d.Message, fmt.Sprintf("%d of them have no minter policy", extra)) {
		t.Fatalf("Degraded message: %q", d.Message)
	}
	if keys := minterLimitKeyHashes(limitMinter(t, cl, agent)); len(keys) != held {
		t.Fatalf("%d minter policies after the upgrade pass, %d before", len(keys), held)
	}
	if deployments := limitDeployments(t, cl); len(deployments) == 0 {
		t.Fatalf("no workload was rendered for an install already over the limit")
	}

	// One more GitHub repository: refused.
	limitSetRepositories(t, cl, agent, limitRepositories("github", declared+1))
	got = reconcileOnce(t, r, cl, agent)
	if ready := limitReadyCondition(got); ready.Reason != reasonMinterPolicyListRefused {
		t.Fatalf("adding a GitHub repository past the limit: Ready %s/%s", ready.Status, ready.Reason)
	}
	if lists, _ := limitStateLists(t, cl, agent); lists[gitopsStateManagedReposKey] != state.Data[gitopsStateManagedReposKey] {
		t.Fatalf("managed_repos changed under a refused spec")
	}

	// A stored-token forge's repository instead: the minter holds nothing
	// for it, so it is not the minter's to refuse.
	gitlab := agentv1alpha1.ForgeSpec{Name: "gitlab", Provider: "gitlab", Namespace: "limit-group",
		CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitlab-token"}}
	limitSetRepositories(t, cl, agent, append(limitRepositories("github", declared),
		agentv1alpha1.RepositorySpec{Forge: "gitlab", Repository: "project", Role: agentv1alpha1.RepositoryRoleManaged}), gitlab)
	got = reconcileOnce(t, r, cl, agent)
	if ready := limitReadyCondition(got); ready.Reason == reasonMinterPolicyListRefused {
		t.Fatalf("a GitLab repository is refused for the minter: %q", ready.Message)
	}
	lists, _ := limitStateLists(t, cl, agent)
	if !strings.Contains(lists[gitopsStateManagedReposKey], "gitlab.com/limit-group/project") {
		t.Fatalf("the GitLab repository was not added to managed_repos")
	}
}

// A stored-token install at the limit is never checked against the minter:
// not with a minter policy ConfigMap in the namespace, and not without one.
// The pass renders the whole install, and nothing it renders passes a size
// limit: no object the API server would refuse, no ConfigMap past 1 MiB of
// data, no annotations past 256 KiB, no environment variable Linux would
// refuse to start the process with.
func TestATwoThousandRepositoryGitLabInstallRendersInsideEveryLimit(t *testing.T) {
	for name, objs := range map[string][]client.Object{
		"no minter ConfigMap": nil,
		"a minter ConfigMap":  {minterLimitBase(chartMinterDefaultPolicy(t))},
	} {
		t.Run(name, func(t *testing.T) {
			agent := limitGitLabAgent(repositoryLimit)
			r, cl := sizeFixture(t, agent, objs...)
			ctx := context.Background()
			if msg, err := MinterListRefusal(ctx, cl, agent); err != nil || msg != "" {
				t.Fatalf("a GitLab list is checked against the minter: %q, err %v", msg, err)
			}

			started := time.Now()
			got := reconcileOnce(t, r, cl, agent)
			first := time.Since(started)
			if ready := limitReadyCondition(got); ready.Reason == reasonMinterPolicyListRefused {
				t.Fatalf("a GitLab list is refused: %q", ready.Message)
			}
			started = time.Now()
			reconcileOnce(t, r, cl, agent)
			steady := time.Since(started)
			t.Logf("reconcile of %d repositories: first pass %s, steady pass %s", repositoryLimit, first.Round(time.Millisecond), steady.Round(time.Millisecond))
			// A steady pass compared every declared repository with every
			// stored one, parsing both: 17 seconds and more at this size, 8
			// times the first pass, which has no stored list to compare
			// with. With exact spellings looked up, the two take about the
			// same time. Compared with each other, not with a clock, so a
			// loaded machine does not decide it.
			if steady > steadyPassFactor*first {
				t.Errorf("a steady pass over %d repositories took %s, more than %d times the first pass's %s", repositoryLimit, steady, steadyPassFactor, first)
			}

			lists, exists := limitStateLists(t, cl, agent)
			if !exists {
				t.Fatalf("no gitops-state ConfigMap")
			}
			entries, err := parseManagedRepoEntries(lists[gitopsStateManagedReposKey])
			if err != nil || len(entries) != repositoryLimit {
				t.Fatalf("managed_repos holds %d entries (err %v), want %d", len(entries), err, repositoryLimit)
			}
			if len(objs) > 0 {
				if keys := minterLimitKeyHashes(limitMinter(t, cl, agent)); len(keys) != 0 {
					t.Fatalf("%d minter policies were written for GitLab repositories", len(keys))
				}
			}

			var configMaps corev1.ConfigMapList
			if err := cl.List(ctx, &configMaps); err != nil {
				t.Fatalf("list ConfigMaps: %v", err)
			}
			largest, largestName := 0, ""
			for i := range configMaps.Items {
				cm := &configMaps.Items[i]
				size := minterConfigMapDataBytes(cm)
				if size > largest {
					largest, largestName = size, cm.Name
				}
				if !minterConfigMapFits(cm) {
					t.Errorf("ConfigMap %s holds %d bytes of data and %d of annotations", cm.Name, size, minterConfigMapAnnotationBytes(cm))
				}
			}
			t.Logf("largest ConfigMap: %s, %d bytes of data (limit %d)", largestName, largest, corev1.MaxSecretSize)

			var deployments appsv1.DeploymentList
			if err := cl.List(ctx, &deployments); err != nil {
				t.Fatalf("list Deployments: %v", err)
			}
			var statefulSets appsv1.StatefulSetList
			if err := cl.List(ctx, &statefulSets); err != nil {
				t.Fatalf("list StatefulSets: %v", err)
			}
			if len(deployments.Items) == 0 {
				t.Fatalf("no Deployment was rendered")
			}
			check := func(kind, name string, obj any, spec corev1.PodSpec) {
				body, err := json.Marshal(obj)
				if err != nil {
					t.Fatalf("encoding %s %s: %v", kind, name, err)
				}
				if len(body) > objectSizeLimit {
					t.Errorf("%s %s is %d bytes, past the API server's %d", kind, name, len(body), objectSizeLimit)
				}
				for _, c := range append(append([]corev1.Container{}, spec.InitContainers...), spec.Containers...) {
					for _, env := range c.Env {
						if len(env.Value) > envVarValueLimit {
							t.Errorf("%s %s container %s: %s is %d bytes, past the %d Linux starts a process with",
								kind, name, c.Name, env.Name, len(env.Value), envVarValueLimit)
						}
					}
				}
			}
			for i := range deployments.Items {
				check("Deployment", deployments.Items[i].Name, &deployments.Items[i], deployments.Items[i].Spec.Template.Spec)
			}
			for i := range statefulSets.Items {
				check("StatefulSet", statefulSets.Items[i].Name, &statefulSets.Items[i], statefulSets.Items[i].Spec.Template.Spec)
			}
			stored, err := json.Marshal(got)
			if err != nil {
				t.Fatalf("encoding the PlatformAgent: %v", err)
			}
			t.Logf("the PlatformAgent with %d repositories is %d bytes", repositoryLimit, len(stored))
			if len(stored) > objectSizeLimit {
				t.Errorf("the PlatformAgent is %d bytes, past the API server's %d", len(stored), objectSizeLimit)
			}
		})
	}
}

// CREDENTIAL_PROXY_PINNED_BASES named every gitops or managed repository
// that sets baseBranch, in one environment variable. At 2,000 repositories
// with a base branch each that was past what Linux starts a process with.
//
// The pinned-bases step of the repository-scale work moved the list to a
// mounted file and keeps the variable only while the list fits it, so this,
// once an expected failure, is a plain assertion: the variable is rendered
// for the 2,000 pinned repositories and it fits.
func TestThePinnedBasesOfTwoThousandRepositoriesFitTheirVariable(t *testing.T) {
	agent := limitGitLabAgent(repositoryLimit)
	for i := range agent.Spec.Integration.Repositories {
		agent.Spec.Integration.Repositories[i].BaseBranch = "release"
	}
	if pins := len(pinnedBases(agent)); pins != repositoryLimit {
		t.Fatalf("the fixture pins %d bases, want %d", pins, repositoryLimit)
	}
	rendered := false
	for _, env := range credentialProxyBaseEnv(pinnedBasesJSON(agent)) {
		if len(env.Value) > envVarValueLimit {
			t.Errorf("%s is %d bytes at %d repositories, past the %d Linux starts a process with", env.Name, len(env.Value), repositoryLimit, envVarValueLimit)
		}
		if env.Name == credentialProxyPinnedBasesEnv {
			rendered = true
		}
	}
	if !rendered {
		t.Fatalf("%s is not rendered for %d pinned repositories", credentialProxyPinnedBasesEnv, repositoryLimit)
	}
}

const (
	limitCRDName = "platformagents.kubeagents.x-k8s.io"
	// limitPatchedMaxItems is a limit raised by hand past this release's.
	limitPatchedMaxItems = 3000
	limitPatchedStored   = 2500
)

// limitCRDWithMaxItems is this release's PlatformAgent CRD with maxItems on
// spec.integration.repositories set to maxItems, and the release's own
// document.
func limitCRDWithMaxItems(t *testing.T, maxItems int) (patched []byte, full map[string]any) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(envtestCRDDir, platformAgentCRDFile))
	if err != nil {
		t.Fatalf("reading the CRD: %v", err)
	}
	if err := yaml.Unmarshal(raw, &full); err != nil {
		t.Fatalf("parsing the CRD: %v", err)
	}
	var doc map[string]any
	if err := yaml.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("parsing the CRD: %v", err)
	}
	set := 0
	for _, version := range doc["spec"].(map[string]any)["versions"].([]any) {
		root := version.(map[string]any)["schema"].(map[string]any)["openAPIV3Schema"].(map[string]any)
		spec := root["properties"].(map[string]any)["spec"].(map[string]any)
		integration := spec["properties"].(map[string]any)["integration"].(map[string]any)
		repositories := integration["properties"].(map[string]any)["repositories"].(map[string]any)
		if got := repositories["maxItems"]; fmt.Sprint(got) != fmt.Sprint(repositoryLimit) {
			t.Fatalf("the shipped CRD's maxItems is %v, want %d", got, repositoryLimit)
		}
		repositories["maxItems"] = maxItems
		set++
	}
	if set == 0 {
		t.Fatal("the CRD has no repositories list to patch")
	}
	patched, err = yaml.Marshal(doc)
	if err != nil {
		t.Fatalf("serialising the patched CRD: %v", err)
	}
	return patched, full
}

// An install whose CRD was patched by hand to a higher limit, holding more
// than 2,000 repositories, survives the upgrade to this release's CRD: the
// stored PlatformAgent is still read, its status and metadata writes and an
// edit elsewhere in the spec go through (the API server holds a write to the
// limit only when the write changes the list), and the list itself can only
// be saved again at 2,000 or fewer.
func TestAListStoredOverTheLimitSurvivesTheCRDUpgradeEnvtest(t *testing.T) {
	patched, full := limitCRDWithMaxItems(t, limitPatchedMaxItems)
	crdDir := t.TempDir()
	entries, err := os.ReadDir(envtestCRDDir)
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range entries {
		body := patched
		if entry.Name() != platformAgentCRDFile {
			if body, err = os.ReadFile(filepath.Join(envtestCRDDir, entry.Name())); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.WriteFile(filepath.Join(crdDir, entry.Name()), body, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	cfg, scheme := startEnvtestConfigWithCRDs(t, crdDir)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const ns = "repository-limit-upgrade"
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}}); err != nil {
		t.Fatal(err)
	}
	newAgent := func(name string, n int) *agentv1alpha1.PlatformAgent {
		agent := limitGitLabAgent(n)
		agent.ObjectMeta = metav1.ObjectMeta{Name: name, Namespace: ns}
		agent.Spec.Harness = &agentv1alpha1.HarnessSpec{ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster}
		return agent
	}
	if err := c.Create(ctx, newAgent("patched", limitPatchedStored)); err != nil {
		t.Fatalf("storing %d repositories under the patched CRD: %v", limitPatchedStored, err)
	}

	live := &unstructured.Unstructured{}
	live.SetGroupVersionKind(schema.GroupVersionKind{Group: "apiextensions.k8s.io", Version: "v1", Kind: "CustomResourceDefinition"})
	if err := c.Get(ctx, client.ObjectKey{Name: limitCRDName}, live); err != nil {
		t.Fatalf("reading the served CRD: %v", err)
	}
	live.Object["spec"] = full["spec"]
	if err := c.Update(ctx, live); err != nil {
		t.Fatalf("upgrading the CRD: %v", err)
	}
	// This release's limit is in force once a fresh list over it is refused.
	deadline := time.Now().Add(crdSettleTimeout)
	for i := 0; ; i++ {
		probe := newAgent(fmt.Sprintf("probe-%03d", i), repositoryLimit+1)
		err := c.Create(ctx, probe)
		if err != nil {
			if !strings.Contains(err.Error(), fmt.Sprintf("must have at most %d items", repositoryLimit)) {
				t.Fatalf("the probe was refused for another reason: %v", err)
			}
			break
		}
		if err := c.Delete(ctx, probe); err != nil {
			t.Fatalf("deleting a probe admitted under the patched CRD: %v", err)
		}
		if time.Now().After(deadline) {
			t.Fatalf("the upgraded CRD never refused %d repositories", repositoryLimit+1)
		}
		time.Sleep(200 * time.Millisecond)
	}

	get := func() *agentv1alpha1.PlatformAgent {
		t.Helper()
		var agent agentv1alpha1.PlatformAgent
		if err := c.Get(ctx, client.ObjectKey{Namespace: ns, Name: "patched"}, &agent); err != nil {
			t.Fatalf("get: %v", err)
		}
		return &agent
	}
	agent := get()
	if got := len(agent.Spec.Integration.Repositories); got != limitPatchedStored {
		t.Fatalf("the stored list reads back with %d repositories, want %d", got, limitPatchedStored)
	}
	agent.Status.Phase = degradedPhase
	if err := c.Status().Update(ctx, agent); err != nil {
		t.Errorf("status write after the upgrade: %v", err)
	}
	agent = get()
	agent.Finalizers = append(agent.Finalizers, platformAgentFinalizer)
	if err := c.Update(ctx, agent); err != nil {
		t.Errorf("finalizer write after the upgrade: %v", err)
	}
	agent = get()
	agent.Spec.Harness.Location = "another-location"
	if err := c.Update(ctx, agent); err != nil {
		t.Errorf("an edit elsewhere in the spec after the upgrade: %v", err)
	}

	// The list itself is held to this release's limit once it changes.
	agent = get()
	agent.Spec.Integration.Repositories = limitRepositories("gitlab", repositoryLimit+100)
	if err := c.Update(ctx, agent); !apierrors.IsInvalid(err) {
		t.Errorf("shortening the list to %d: want Invalid, got %v", repositoryLimit+100, err)
	}
	agent = get()
	agent.Spec.Integration.Repositories = limitRepositories("gitlab", repositoryLimit)
	if err := c.Update(ctx, agent); err != nil {
		t.Errorf("shortening the list to %d: %v", repositoryLimit, err)
	}
	agent = get()
	agent.Finalizers = nil
	if err := c.Update(ctx, agent); err != nil {
		t.Fatalf("clearing the finalizer: %v", err)
	}
}
