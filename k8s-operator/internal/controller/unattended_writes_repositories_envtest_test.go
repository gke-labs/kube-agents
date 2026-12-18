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
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The repositories of an entry of spec.schedules.unattendedWrites under the
// unattended writes admission policy
// (config/admission/unattended-writes-policy.yaml) in a real API server: the
// policy compares the list as one value, so a change of an item, of a key of
// an item or of the order is a change of the entry.

const (
	// unattendedRepositoriesKey is the key of the list in an entry.
	unattendedRepositoriesKey = "repositories"
	// unattendedRepositoriesClause is the comparison of the list in the
	// policy's unchecked variable, with one space between its words.
	unattendedRepositoriesClause = " && (has(o.repositories) ? o.repositories : []) == (has(e.repositories) ? e.repositories : [])"
	// The strings of an item in the full list: a forge name of 63 characters,
	// a host of about 100 and a path of about 150. The whole object stays
	// below the size that the API server stores (64 entries of 32 items).
	fullListForgePad   = 38
	fullListHostLabels = 8
	fullListPathGroups = 18
)

// The repositories that the tests of this file write.
var (
	repositoryFleet = agentv1alpha1.AgentScheduleUnattendedRepository{Forge: "github", Host: "github.com", Path: "example/fleet"}
	repositoryApps  = agentv1alpha1.AgentScheduleUnattendedRepository{Forge: "github", Host: "github.com", Path: "example/apps"}
	repositoryMore  = agentv1alpha1.AgentScheduleUnattendedRepository{Forge: "gitlab", Host: "gitlab.example.com", Path: "group/subgroup/more"}
)

// entryWithRepositories is an entry for row with the proposal family that
// names sa's user name in setBy and has repositories as its list.
func (g *unattendedPolicyRig) entryWithRepositories(row, sa string, repositories ...agentv1alpha1.AgentScheduleUnattendedRepository) agentv1alpha1.AgentScheduleUnattendedWrite {
	entry := g.entry(row, sa, agentv1alpha1.AgentScheduleWriteFamilyProposal)
	entry.Repositories = repositories
	return entry
}

// storedRepositories is the repositories of each stored entry, by the name of
// the entry.
func (g *unattendedPolicyRig) storedRepositories(t *testing.T, name string) map[string][]agentv1alpha1.AgentScheduleUnattendedRepository {
	t.Helper()
	out := map[string][]agentv1alpha1.AgentScheduleUnattendedRepository{}
	agent := g.stored(t, name)
	if agent.Spec.Schedules == nil {
		return out
	}
	for _, entry := range agent.Spec.Schedules.UnattendedWrites {
		out[entry.Name] = entry.Repositories
	}
	return out
}

// updateWithNoRepositoriesKey is sa's update of the whole stored PlatformAgent
// with the repositories key taken out of each entry. It is the update that an
// operator sends whose types do not have the key: the object goes through
// those types, and the key is not in what comes back.
func (g *unattendedPolicyRig) updateWithNoRepositoriesKey(t *testing.T, sa, name string) error {
	t.Helper()
	obj := &unstructured.Unstructured{}
	obj.SetGroupVersionKind(platformAgentGVK)
	if err := g.admin.Get(g.ctx, types.NamespacedName{Namespace: g.namespace, Name: name}, obj); err != nil {
		t.Fatal(err)
	}
	list, found, err := unstructured.NestedSlice(obj.Object, "spec", "schedules", unattendedListField)
	if err != nil || !found {
		t.Fatalf("the stored PlatformAgent has no list (found: %v): %v", found, err)
	}
	for _, entry := range list {
		delete(entry.(map[string]any), unattendedRepositoriesKey)
	}
	if err := unstructured.SetNestedSlice(obj.Object, list, "spec", "schedules", unattendedListField); err != nil {
		t.Fatal(err)
	}
	return g.clients[sa].Update(g.ctx, obj)
}

// TestTheUnattendedWritesPolicyHoldsTheRepositoriesOfAnEntry: a change of the
// repositories of a stored entry is admitted only with the requester's user
// name in setBy. The list is compared as one value: one item more or less, a
// change of the forge, the host or the path of an item, and another order are
// each a change. An equal list passes for every requester, and the web
// console's ServiceAccount changes no list.
func TestTheUnattendedWritesPolicyHoldsTheRepositoriesOfAnEntry(t *testing.T) {
	g := newUnattendedPolicyRig(t, "unattended-writes-repositories")
	applyAdmissionPolicyFile(g.ctx, t, g.admin, unattendedWritesPolicyFile)
	g.awaitEnforced(t, true)
	mine := g.entryWithRepositories(unattendedPolicyRowFirst, unattendedPolicyAdmin, repositoryFleet, repositoryApps)
	if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(unattendedPolicyAgent, mine)); err != nil {
		t.Fatalf("an account creating its own entry with repositories: refused, want admitted: %v", err)
	}
	with := func(sa string, repositories ...agentv1alpha1.AgentScheduleUnattendedRepository) error {
		t.Helper()
		// The entry keeps the first account's name in setBy.
		return g.setList(t, sa, unattendedPolicyAgent, g.entryWithRepositories(unattendedPolicyRowFirst, unattendedPolicyAdmin, repositories...))
	}
	otherForge, otherHost, otherPath := repositoryFleet, repositoryFleet, repositoryFleet
	otherForge.Forge = "github-two"
	otherHost.Host = "github.example.com"
	otherPath.Path = "example/other"
	changes := []struct {
		name         string
		repositories []agentv1alpha1.AgentScheduleUnattendedRepository
	}{
		{"one repository more", []agentv1alpha1.AgentScheduleUnattendedRepository{repositoryFleet, repositoryApps, repositoryMore}},
		{"one repository less", []agentv1alpha1.AgentScheduleUnattendedRepository{repositoryFleet}},
		{"no repository", nil},
		{"another forge on one repository", []agentv1alpha1.AgentScheduleUnattendedRepository{otherForge, repositoryApps}},
		{"another host on one repository", []agentv1alpha1.AgentScheduleUnattendedRepository{otherHost, repositoryApps}},
		{"another path on one repository", []agentv1alpha1.AgentScheduleUnattendedRepository{otherPath, repositoryApps}},
		{"the repositories in another order", []agentv1alpha1.AgentScheduleUnattendedRepository{repositoryApps, repositoryFleet}},
	}

	// Another account, with the entry's setBy as it is stored.
	for _, tc := range changes {
		err := with(unattendedPolicyPipeline, tc.repositories...)
		if err == nil || !strings.Contains(err.Error(), unattendedPolicySetByRefusal) || !strings.Contains(err.Error(), unattendedPolicyRowFirst) {
			t.Errorf("another account, %s: err=%v, want the policy's refusal (%q) with the entry's name", tc.name, err, unattendedPolicySetByRefusal)
		}
	}
	if got := g.storedRepositories(t, unattendedPolicyAgent)[unattendedPolicyRowFirst]; !slices.Equal(got, mine.Repositories) {
		t.Fatalf("the stored repositories changed under the refused writes: %+v", got)
	}

	// An equal list from another account, with a change of another field.
	agent := g.stored(t, unattendedPolicyAgent)
	agent.Spec.Schedules.SuspendAll = true
	if err := g.clients[unattendedPolicyPipeline].Update(g.ctx, agent); err != nil {
		t.Errorf("another account sending the equal repositories with another field changed: refused, want admitted: %v", err)
	}

	// The web console's ServiceAccount, with the console's own policy not in
	// the cluster.
	consoleBody := `{"spec":{"schedules":{"unattendedWrites":[{"name":"` + unattendedPolicyRowFirst + `","families":["proposal"],"setBy":"` +
		g.username(unattendedPolicyAdmin) + `","repositories":[{"forge":"github","host":"github.com","path":"example/fleet"}]}]}}}`
	if err := g.clients[webConsoleCRPolicyConsole].Patch(g.ctx, g.agent(unattendedPolicyAgent), client.RawPatch(types.MergePatchType, []byte(consoleBody))); err == nil || !strings.Contains(err.Error(), unattendedPolicyConsoleRefusal) {
		t.Errorf("the console taking a repository out of the stored entry: err=%v, want the policy's refusal (%q)", err, unattendedPolicyConsoleRefusal)
	}

	// The account in setBy makes each change, and the list is stored as sent.
	for _, tc := range changes {
		if err := with(unattendedPolicyAdmin, tc.repositories...); err != nil {
			t.Errorf("the account in setBy, %s: refused, want admitted: %v", tc.name, err)
			continue
		}
		if got := g.storedRepositories(t, unattendedPolicyAgent)[unattendedPolicyRowFirst]; !slices.Equal(got, tc.repositories) {
			t.Errorf("the account in setBy, %s: the stored repositories are %+v, want %+v", tc.name, got, tc.repositories)
		}
	}
}

// TestAWholeObjectUpdateFromGoTypesPassesThePolicyWithRepositories: an entry
// with repositories, and one stored with `repositories: []`, come back from
// the operator's types as the policy reads them, so the operator's
// whole-object updates pass under any account: the reconcile that adds the
// finalizer, and the update that removes it. The stored repositories are the
// same after them. A repository added under another account's name is still
// refused.
func TestAWholeObjectUpdateFromGoTypesPassesThePolicyWithRepositories(t *testing.T) {
	g := newUnattendedPolicyRig(t, "unattended-writes-repositories-go-types")
	applyAdmissionPolicyFile(g.ctx, t, g.admin, unattendedWritesPolicyFile)
	g.awaitEnforced(t, true)
	key := types.NamespacedName{Namespace: g.namespace, Name: unattendedPolicyAgent}
	if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(unattendedPolicyAgent)); err != nil {
		t.Fatal(err)
	}
	// A merge patch, because a Go client cannot send an empty list.
	body := `{"spec":{"schedules":{"unattendedWrites":[` +
		`{"name":"` + unattendedPolicyRowFirst + `","families":["proposal"],"setBy":"` + g.username(unattendedPolicyAdmin) + `","repositories":[` +
		`{"forge":"github","host":"github.com","path":"example/fleet"},{"forge":"github","host":"github.com","path":"example/apps"}]},` +
		`{"name":"` + unattendedPolicyRowSecond + `","setBy":"` + g.username(unattendedPolicyAdmin) + `","repositories":[]}]}}}`
	if err := g.clients[unattendedPolicyAdmin].Patch(g.ctx, g.agent(unattendedPolicyAgent), client.RawPatch(types.MergePatchType, []byte(body))); err != nil {
		t.Fatalf("storing an entry with repositories and one with an empty list: %v", err)
	}
	list := storedUnattendedList(g.ctx, t, g.admin, key)
	if len(list) != 2 {
		t.Fatalf("the stored list has %d entries, want 2", len(list))
	}
	if repositories, found := list[1].(map[string]any)[unattendedRepositoriesKey]; !found || len(repositories.([]any)) != 0 {
		t.Fatalf("the second stored entry has repositories = %v (found: %v), want an empty list as written; the fixture would not show the case", repositories, found)
	}
	want := []agentv1alpha1.AgentScheduleUnattendedRepository{repositoryFleet, repositoryApps}
	same := func(after string) {
		t.Helper()
		stored := g.storedRepositories(t, unattendedPolicyAgent)
		if got := stored[unattendedPolicyRowFirst]; !slices.Equal(got, want) {
			t.Errorf("after %s the first entry has the repositories %+v, want %+v", after, got, want)
		}
		if got := stored[unattendedPolicyRowSecond]; len(got) != 0 {
			t.Errorf("after %s the second entry has the repositories %+v, want none", after, got)
		}
	}

	// The first pass of the operator's reconcile adds the finalizer with a
	// whole-object update from its types, under an account that is not setBy.
	r := &PlatformAgentReconciler{
		Client: g.admin, APIReader: g.admin, Scheme: g.admin.Scheme(), Recorder: record.NewFakeRecorder(unattendedPolicyEventBuffer),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return nil },
	}
	if _, err := r.Reconcile(g.ctx, ctrl.Request{NamespacedName: key}); err != nil {
		t.Fatalf("the reconcile that adds the finalizer: %v", err)
	}
	if got := g.stored(t, unattendedPolicyAgent); !slices.Contains(got.Finalizers, platformAgentFinalizer) {
		t.Fatalf("the reconcile added no finalizer: %v", got.Finalizers)
	}
	same("the whole-object update that adds the finalizer")

	// Another account's whole-object update of another field.
	agent := g.stored(t, unattendedPolicyAgent)
	agent.Spec.Schedules.SuspendAll = true
	if err := g.clients[unattendedPolicyPipeline].Update(g.ctx, agent); err != nil {
		t.Errorf("another account's whole-object update of another field: refused, want admitted: %v", err)
	}
	same("another account's whole-object update of another field")
	// The update that removes the finalizer, in the operator's form.
	agent = g.stored(t, unattendedPolicyAgent)
	controllerutil.RemoveFinalizer(agent, platformAgentFinalizer)
	if err := g.admin.Update(g.ctx, agent); err != nil {
		t.Errorf("the whole-object update that removes the finalizer: refused, want admitted: %v", err)
	}
	same("the whole-object update that removes the finalizer")
	// The entries are still held: a repository under the first account's name.
	if err := g.setList(t, unattendedPolicyPipeline, unattendedPolicyAgent,
		g.entryWithRepositories(unattendedPolicyRowFirst, unattendedPolicyAdmin, repositoryFleet, repositoryApps, repositoryMore),
		g.entry(unattendedPolicyRowSecond, unattendedPolicyAdmin)); err == nil || !strings.Contains(err.Error(), unattendedPolicySetByRefusal) {
		t.Errorf("another account adding a repository to the entry: err=%v, want the policy's refusal (%q)", err, unattendedPolicySetByRefusal)
	}
}

// policyFileWithNoRepositoriesClause writes the shipped policy file with the
// comparison of the repositories taken out of its unchecked variable, and
// returns the path. It is the control of the tests of that comparison.
func policyFileWithNoRepositoriesClause(t *testing.T) string {
	t.Helper()
	policy, binding := loadAdmissionPolicyFile(t, unattendedWritesPolicyFile)
	changed := false
	for i, variable := range policy.Spec.Variables {
		if variable.Name != "unchecked" {
			continue
		}
		expression := normalizeCEL(variable.Expression)
		if strings.Count(expression, unattendedRepositoriesClause) != 1 {
			t.Fatalf("the unchecked variable does not have the comparison of the repositories one time: %s", expression)
		}
		policy.Spec.Variables[i].Expression = strings.Replace(expression, unattendedRepositoriesClause, "", 1)
		changed = true
	}
	if !changed {
		t.Fatal("the policy has no unchecked variable")
	}
	var documents []string
	for _, object := range []any{
		struct {
			APIVersion string                                                `json:"apiVersion"`
			Kind       string                                                `json:"kind"`
			Metadata   map[string]string                                     `json:"metadata"`
			Spec       admissionregistrationv1.ValidatingAdmissionPolicySpec `json:"spec"`
		}{admissionregistrationv1.SchemeGroupVersion.String(), "ValidatingAdmissionPolicy", map[string]string{"name": policy.Name}, policy.Spec},
		struct {
			APIVersion string                                                       `json:"apiVersion"`
			Kind       string                                                       `json:"kind"`
			Metadata   map[string]string                                            `json:"metadata"`
			Spec       admissionregistrationv1.ValidatingAdmissionPolicyBindingSpec `json:"spec"`
		}{admissionregistrationv1.SchemeGroupVersion.String(), "ValidatingAdmissionPolicyBinding", map[string]string{"name": binding.Name}, binding.Spec},
	} {
		raw, err := yaml.Marshal(object)
		if err != nil {
			t.Fatal(err)
		}
		documents = append(documents, string(raw))
	}
	path := filepath.Join(t.TempDir(), "unattended-writes-policy-with-no-repositories.yaml")
	if err := os.WriteFile(path, []byte(strings.Join(documents, "---\n")), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// TestAnOperatorWithNoRepositoriesKeyAndThePolicy holds what the policy does
// with the whole-object update of an operator whose types do not have the
// repositories key, as an operator image that goes back alone is. That update
// sends each entry with no list. It passes while no entry has a repository,
// and it is refused while one has: for the policy it is a change of the entry
// under another account's name. The control: with the comparison taken out of
// the policy file, the same update passes, so the refusal comes from the
// comparison. In each case no stored entry has a repository that the account
// in setBy did not write.
func TestAnOperatorWithNoRepositoriesKeyAndThePolicy(t *testing.T) {
	t.Run("the shipped policy", func(t *testing.T) {
		g := newUnattendedPolicyRig(t, "unattended-writes-older-operator")
		applyAdmissionPolicyFile(g.ctx, t, g.admin, unattendedWritesPolicyFile)
		g.awaitEnforced(t, true)
		const plain, listed = "entry-with-no-repository", "entry-with-repositories"
		if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(plain, g.entry(unattendedPolicyRowFirst, unattendedPolicyAdmin, agentv1alpha1.AgentScheduleWriteFamilyProposal))); err != nil {
			t.Fatal(err)
		}
		if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(listed, g.entryWithRepositories(unattendedPolicyRowFirst, unattendedPolicyAdmin, repositoryFleet, repositoryApps))); err != nil {
			t.Fatal(err)
		}
		if err := g.updateWithNoRepositoriesKey(t, unattendedPolicyPipeline, plain); err != nil {
			t.Errorf("an entry with no repository: the update is refused, want admitted: %v", err)
		}
		err := g.updateWithNoRepositoriesKey(t, unattendedPolicyPipeline, listed)
		if err == nil || !strings.Contains(err.Error(), unattendedPolicySetByRefusal) {
			t.Errorf("an entry with repositories: err=%v, want the policy's refusal (%q)", err, unattendedPolicySetByRefusal)
		}
		if got := g.storedRepositories(t, listed)[unattendedPolicyRowFirst]; !slices.Equal(got, []agentv1alpha1.AgentScheduleUnattendedRepository{repositoryFleet, repositoryApps}) {
			t.Errorf("the stored repositories after the refused update are %+v, want the two that the account in setBy wrote", got)
		}
	})
	t.Run("the control with the comparison taken out", func(t *testing.T) {
		g := newUnattendedPolicyRig(t, "unattended-writes-control")
		applyAdmissionPolicyFile(g.ctx, t, g.admin, policyFileWithNoRepositoriesClause(t))
		g.awaitEnforced(t, true)
		if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(unattendedPolicyAgent, g.entryWithRepositories(unattendedPolicyRowFirst, unattendedPolicyAdmin, repositoryFleet, repositoryApps))); err != nil {
			t.Fatal(err)
		}
		if err := g.updateWithNoRepositoriesKey(t, unattendedPolicyPipeline, unattendedPolicyAgent); err != nil {
			t.Fatalf("the update is refused, want admitted: %v", err)
		}
		stored := g.stored(t, unattendedPolicyAgent).Spec.Schedules.UnattendedWrites
		if len(stored) != 1 || stored[0].SetBy != g.username(unattendedPolicyAdmin) || len(stored[0].Repositories) != 0 {
			t.Errorf("the stored list after the update is %+v, want the one entry with its setBy and no repository", stored)
		}
	})
}

// TestAFullListWithFullRepositoriesPassesThePolicy: a list with the most
// entries, each with the most repositories, is inside what the API server
// spends on the policy's expressions. A change of the last repository of the
// last entry is admitted for the account in setBy, and it is refused for
// another account with the policy's own message, not with an error of the
// evaluation.
func TestAFullListWithFullRepositoriesPassesThePolicy(t *testing.T) {
	g := newUnattendedPolicyRig(t, "unattended-writes-full-list")
	applyAdmissionPolicyFile(g.ctx, t, g.admin, unattendedWritesPolicyFile)
	g.awaitEnforced(t, true)
	full := func(lastPath string) []agentv1alpha1.AgentScheduleUnattendedWrite {
		entries := make([]agentv1alpha1.AgentScheduleUnattendedWrite, 0, unattendedListMaxEntries)
		for i := range unattendedListMaxEntries {
			repositories := make([]agentv1alpha1.AgentScheduleUnattendedRepository, 0, unattendedRepositoriesMaxItems)
			for j := range unattendedRepositoriesMaxItems {
				repositories = append(repositories, agentv1alpha1.AgentScheduleUnattendedRepository{
					Forge: "a-forge-with-a-long-name-" + strings.Repeat("x", fullListForgePad),
					Host:  "git." + strings.Repeat("long-label.", fullListHostLabels) + "example.com",
					Path:  fmt.Sprintf("example-organisation-%d/%srepository-%d", i, strings.Repeat("group/", fullListPathGroups), j),
				})
			}
			entries = append(entries, g.entryWithRepositories(fmt.Sprintf("schedule-%d", i), unattendedPolicyAdmin, repositories...))
		}
		last := &entries[len(entries)-1]
		last.Repositories[len(last.Repositories)-1].Path = lastPath
		return entries
	}
	if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(unattendedPolicyAgent, full("example/first")...)); err != nil {
		t.Fatalf("the account in setBy creating the full list: refused, want admitted: %v", err)
	}
	err := g.setList(t, unattendedPolicyPipeline, unattendedPolicyAgent, full("example/second")...)
	lastEntry := fmt.Sprintf("schedule-%d", unattendedListMaxEntries-1)
	if err == nil || !strings.Contains(err.Error(), unattendedPolicySetByRefusal) || !strings.Contains(err.Error(), lastEntry) {
		t.Errorf("another account changing the last repository of the last entry: err=%v, want the policy's refusal (%q) with the entry %s", err, unattendedPolicySetByRefusal, lastEntry)
	}
	if err := g.setList(t, unattendedPolicyAdmin, unattendedPolicyAgent, full("example/second")...); err != nil {
		t.Errorf("the account in setBy changing the last repository of the last entry: refused, want admitted: %v", err)
	}
	// An equal full list from another account, with another field changed.
	agent := g.stored(t, unattendedPolicyAgent)
	agent.Spec.Schedules.SuspendAll = true
	if err := g.clients[unattendedPolicyPipeline].Update(g.ctx, agent); err != nil {
		t.Errorf("another account sending the equal full list with another field changed: refused, want admitted: %v", err)
	}
}
