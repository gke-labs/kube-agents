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
	"fmt"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The unattended writes admission policy
// (config/admission/unattended-writes-policy.yaml) in a real API server: who
// may set an entry of spec.schedules.unattendedWrites, what the web console
// may do to the list, and that the operator takes each copy out of
// spec.writes while the policy or its binding is not in the cluster.

const (
	unattendedPolicyAgent = "platform-agent"
	// Two accounts that may write the PlatformAgent, so only the policy tells
	// them apart.
	unattendedPolicyAdmin    = "list-admin"
	unattendedPolicyPipeline = "pipeline"
	// Parts of the policy's two messages that no other refusal has.
	unattendedPolicySetByRefusal   = "setBy must be the user name of the account that makes the write"
	unattendedPolicyConsoleRefusal = "the web console may not change spec.schedules.unattendedWrites"
	// The policy takes a moment to be enforced after it is stored, and to stop
	// after it is deleted. The limit is a far backstop, not a measure.
	unattendedPolicyActivation  = 30 * time.Second
	unattendedPolicyPoll        = 250 * time.Millisecond
	unattendedPolicyEventBuffer = 64

	unattendedPolicyRowFirst  = "first-with-a-ceiling"
	unattendedPolicyRowSecond = "second-with-a-ceiling"
	// unattendedListMaxEntries is the CRD's MaxItems of the list.
	unattendedListMaxEntries = 64
	// unattendedRepositoriesMaxItems is the CRD's MaxItems of the repositories
	// of one entry.
	unattendedRepositoriesMaxItems = 32
)

var unattendedWritesPolicyFile = filepath.Join("..", "..", "config", "admission", "unattended-writes-policy.yaml")

func serviceAccountUsername(namespace, name string) string {
	return "system:serviceaccount:" + namespace + ":" + name
}

// unattendedPolicyRig is an API server with one namespace and three
// ServiceAccounts that may write its PlatformAgents: two plain accounts and
// the web console's.
type unattendedPolicyRig struct {
	ctx       context.Context
	namespace string
	admin     client.Client
	clients   map[string]client.Client
}

func newUnattendedPolicyRig(t *testing.T, namespace string) *unattendedPolicyRig {
	t.Helper()
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	g := &unattendedPolicyRig{ctx: context.Background(), namespace: namespace, admin: admin, clients: map[string]client.Client{}}
	mustCreate(g.ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})
	mustCreate(g.ctx, t, admin, &rbacv1.Role{
		ObjectMeta: metav1.ObjectMeta{Name: "cr-write", Namespace: namespace},
		Rules: []rbacv1.PolicyRule{{
			APIGroups: []string{agentv1alpha1.GroupVersion.Group}, Resources: []string{"platformagents"},
			Verbs: []string{"get", "create", "update", "patch", "delete"},
		}},
	})
	binding := &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "cr-write", Namespace: namespace},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: "cr-write"},
	}
	for _, sa := range []string{unattendedPolicyAdmin, unattendedPolicyPipeline, webConsoleCRPolicyConsole} {
		mustCreate(g.ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: sa, Namespace: namespace}})
		binding.Subjects = append(binding.Subjects, rbacv1.Subject{Kind: rbacv1.ServiceAccountKind, Name: sa, Namespace: namespace})
		g.clients[sa] = impersonatedClientWith(t, cfg, scheme, namespace, sa)
	}
	mustCreate(g.ctx, t, admin, binding)
	return g
}

func (g *unattendedPolicyRig) username(sa string) string {
	return serviceAccountUsername(g.namespace, sa)
}

// entry is an entry for row that names sa's user name in setBy.
func (g *unattendedPolicyRig) entry(row, sa string, families ...agentv1alpha1.AgentScheduleWriteFamily) agentv1alpha1.AgentScheduleUnattendedWrite {
	return agentv1alpha1.AgentScheduleUnattendedWrite{Name: row, Families: families, SetBy: g.username(sa)}
}

func (g *unattendedPolicyRig) agent(name string, entries ...agentv1alpha1.AgentScheduleUnattendedWrite) *agentv1alpha1.PlatformAgent {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: g.namespace},
		Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{
			ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
		}},
	}
	if len(entries) > 0 {
		agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{UnattendedWrites: entries}
	}
	return agent
}

func (g *unattendedPolicyRig) stored(t *testing.T, name string) *agentv1alpha1.PlatformAgent {
	t.Helper()
	agent := &agentv1alpha1.PlatformAgent{}
	if err := g.admin.Get(g.ctx, types.NamespacedName{Namespace: g.namespace, Name: name}, agent); err != nil {
		t.Fatal(err)
	}
	return agent
}

// setList is sa's update of the stored PlatformAgent with entries as its list.
func (g *unattendedPolicyRig) setList(t *testing.T, sa, name string, entries ...agentv1alpha1.AgentScheduleUnattendedWrite) error {
	t.Helper()
	agent := g.stored(t, name)
	if agent.Spec.Schedules == nil {
		agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{}
	}
	agent.Spec.Schedules.UnattendedWrites = entries
	return g.clients[sa].Update(g.ctx, agent)
}

// awaitEnforced returns once the pipeline's create of a PlatformAgent whose
// entry names another account is refused with the policy's message, when
// enforced is true, or admitted, when it is false.
func (g *unattendedPolicyRig) awaitEnforced(t *testing.T, enforced bool) {
	t.Helper()
	deadline := time.Now().Add(unattendedPolicyActivation)
	for {
		probe := g.agent("probe", g.entry(unattendedPolicyRowFirst, unattendedPolicyAdmin))
		err := g.clients[unattendedPolicyPipeline].Create(g.ctx, probe)
		refused := err != nil && strings.Contains(err.Error(), unattendedPolicySetByRefusal)
		if err == nil {
			if err := g.admin.Delete(g.ctx, probe); err != nil {
				t.Fatal(err)
			}
		}
		if refused == enforced && (refused || err == nil) {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("after %s the policy is enforced = %v, want %v (last create: %v)", unattendedPolicyActivation, refused, enforced, err)
		}
		time.Sleep(unattendedPolicyPoll)
	}
}

// TestTheUnattendedWritesPolicyHoldsSetByToTheRequester: a new or changed
// entry is admitted only with the requester's user name in setBy; an entry
// that is equal to the stored one passes for every requester.
func TestTheUnattendedWritesPolicyHoldsSetByToTheRequester(t *testing.T) {
	g := newUnattendedPolicyRig(t, "unattended-writes-setby")
	applyAdmissionPolicyFile(g.ctx, t, g.admin, unattendedWritesPolicyFile)
	g.awaitEnforced(t, true)
	proposal := agentv1alpha1.AgentScheduleWriteFamilyProposal
	mine := g.entry(unattendedPolicyRowFirst, unattendedPolicyAdmin, proposal)

	if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(unattendedPolicyAgent, mine)); err != nil {
		t.Fatalf("an account creating its own entry: refused, want admitted: %v", err)
	}
	admitted := func(what string, err error) {
		t.Helper()
		if err != nil {
			t.Errorf("%s: refused, want admitted: %v", what, err)
		}
	}
	refused := func(what string, err error, names ...string) {
		t.Helper()
		if err == nil || !strings.Contains(err.Error(), unattendedPolicySetByRefusal) {
			t.Errorf("%s: err=%v, want the policy's refusal (%q)", what, err, unattendedPolicySetByRefusal)
			return
		}
		for _, name := range names {
			if !strings.Contains(err.Error(), name) {
				t.Errorf("%s: the refusal does not name %q: %v", what, name, err)
			}
		}
	}

	// An unchanged list from another account, with a change of another field.
	agent := g.stored(t, unattendedPolicyAgent)
	agent.Spec.Schedules.SuspendAll = true
	admitted("another account sending the unchanged list with another field changed", g.clients[unattendedPolicyPipeline].Update(g.ctx, agent))

	// A new entry and a changed entry that name another account.
	refused("another account adding an entry that names the first account",
		g.setList(t, unattendedPolicyPipeline, unattendedPolicyAgent, mine, g.entry(unattendedPolicyRowSecond, unattendedPolicyAdmin, proposal)),
		unattendedPolicyRowSecond, g.username(unattendedPolicyAdmin), g.username(unattendedPolicyPipeline))
	refused("another account changing the stored entry and keeping its setBy",
		g.setList(t, unattendedPolicyPipeline, unattendedPolicyAgent, g.entry(unattendedPolicyRowFirst, unattendedPolicyAdmin)),
		unattendedPolicyRowFirst)
	if got := g.stored(t, unattendedPolicyAgent).Spec.Schedules.UnattendedWrites; !slices.EqualFunc(got, []agentv1alpha1.AgentScheduleUnattendedWrite{mine}, unattendedEntriesEqual) {
		t.Fatalf("the stored list changed under the refused writes: %+v", got)
	}

	// A family added to another account's entry, under that account's name.
	admitted("the first account taking the family out of its own entry",
		g.setList(t, unattendedPolicyAdmin, unattendedPolicyAgent, g.entry(unattendedPolicyRowFirst, unattendedPolicyAdmin)))
	refused("another account adding a family to the stored entry and keeping its setBy",
		g.setList(t, unattendedPolicyPipeline, unattendedPolicyAgent, mine), unattendedPolicyRowFirst)
	admitted("the first account putting the family back", g.setList(t, unattendedPolicyAdmin, unattendedPolicyAgent, mine))

	// The same writes with the requester's own name.
	admitted("another account adding an entry that names itself",
		g.setList(t, unattendedPolicyPipeline, unattendedPolicyAgent, mine, g.entry(unattendedPolicyRowSecond, unattendedPolicyPipeline, proposal)))
	admitted("another account changing the stored entry under its own name",
		g.setList(t, unattendedPolicyPipeline, unattendedPolicyAgent,
			g.entry(unattendedPolicyRowFirst, unattendedPolicyPipeline), g.entry(unattendedPolicyRowSecond, unattendedPolicyPipeline, proposal)))
	// A removal gives nothing, and passes for every requester.
	admitted("the first account removing the entries", g.setList(t, unattendedPolicyAdmin, unattendedPolicyAgent))
}

func unattendedEntriesEqual(a, b agentv1alpha1.AgentScheduleUnattendedWrite) bool {
	return a.Name == b.Name && a.SetBy == b.SetBy && slices.Equal(a.Families, b.Families)
}

// TestAWholeObjectUpdateFromGoTypesPassesThePolicyWithAnEmptyFamiliesList: an
// entry stored with `families: []` comes back from the operator's types with
// no families key. The policy reads the two as the same entry, so the
// operator's whole-object updates pass under any account: the reconcile that
// adds the finalizer, and the update that removes it. A family added under
// another account's name is still refused.
func TestAWholeObjectUpdateFromGoTypesPassesThePolicyWithAnEmptyFamiliesList(t *testing.T) {
	g := newUnattendedPolicyRig(t, "unattended-writes-empty-families")
	applyAdmissionPolicyFile(g.ctx, t, g.admin, unattendedWritesPolicyFile)
	g.awaitEnforced(t, true)
	key := types.NamespacedName{Namespace: g.namespace, Name: unattendedPolicyAgent}
	if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(unattendedPolicyAgent)); err != nil {
		t.Fatal(err)
	}
	// A merge patch, because a Go client cannot send an empty list.
	empty := `{"spec":{"schedules":{"unattendedWrites":[{"name":"` + unattendedPolicyRowFirst + `","families":[],"setBy":"` + g.username(unattendedPolicyAdmin) + `"}]}}}`
	if err := g.clients[unattendedPolicyAdmin].Patch(g.ctx, g.agent(unattendedPolicyAgent), client.RawPatch(types.MergePatchType, []byte(empty))); err != nil {
		t.Fatalf("storing an entry with an empty families list: %v", err)
	}
	storedFamilies := func() (any, bool) {
		t.Helper()
		list := storedUnattendedList(g.ctx, t, g.admin, key)
		if len(list) != 1 {
			t.Fatalf("the stored list has %d entries, want 1", len(list))
		}
		families, found := list[0].(map[string]any)["families"]
		return families, found
	}
	if families, found := storedFamilies(); !found || len(families.([]any)) != 0 {
		t.Fatalf("the stored entry has families = %v (found: %v), want an empty list as written; the fixture would not show the case", families, found)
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
	if list := g.stored(t, unattendedPolicyAgent).Spec.Schedules.UnattendedWrites; len(list) != 1 || list[0].SetBy != g.username(unattendedPolicyAdmin) {
		t.Errorf("the stored list after the operator's update = %+v, want the one entry with its setBy", list)
	}

	// Another account's whole-object update of another field.
	agent := g.stored(t, unattendedPolicyAgent)
	agent.Spec.Schedules.SuspendAll = true
	if err := g.clients[unattendedPolicyPipeline].Update(g.ctx, agent); err != nil {
		t.Errorf("another account's whole-object update of another field: refused, want admitted: %v", err)
	}
	// The update that removes the finalizer, in the operator's form.
	agent = g.stored(t, unattendedPolicyAgent)
	controllerutil.RemoveFinalizer(agent, platformAgentFinalizer)
	if err := g.admin.Update(g.ctx, agent); err != nil {
		t.Errorf("the whole-object update that removes the finalizer: refused, want admitted: %v", err)
	}
	// The entry is still held: a family under the first account's name.
	if err := g.setList(t, unattendedPolicyPipeline, unattendedPolicyAgent, g.entry(unattendedPolicyRowFirst, unattendedPolicyAdmin, agentv1alpha1.AgentScheduleWriteFamilyProposal)); err == nil || !strings.Contains(err.Error(), unattendedPolicySetByRefusal) {
		t.Errorf("another account adding a family to the entry: err=%v, want the policy's refusal (%q)", err, unattendedPolicySetByRefusal)
	}
}

// TestTheUnattendedWritesListHoldsItsShapeEnvtest: the CRD refuses a family
// that is not `proposal`, an entry with no setBy, two entries of one name and
// a list of more than 64 entries, and it stores an entry of the right shape.
func TestTheUnattendedWritesListHoldsItsShapeEnvtest(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const namespace = "unattended-writes-shape"
	mustCreate(ctx, t, c, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})
	entry := func(name string, families ...any) map[string]any {
		return map[string]any{"name": name, "families": families, "setBy": "admin@example.com"}
	}
	withList := func(name string, list ...any) *unstructured.Unstructured {
		t.Helper()
		content, err := runtime.DefaultUnstructuredConverter.ToUnstructured(unattendedListPlatformAgent(namespace, name, false, nil))
		if err != nil {
			t.Fatal(err)
		}
		obj := &unstructured.Unstructured{Object: content}
		obj.SetGroupVersionKind(platformAgentGVK)
		if err := unstructured.SetNestedSlice(obj.Object, list, "spec", "schedules", unattendedListField); err != nil {
			t.Fatal(err)
		}
		return obj
	}
	var tooMany []any
	for i := range unattendedListMaxEntries + 1 {
		tooMany = append(tooMany, entry(fmt.Sprintf("schedule-%d", i), "proposal"))
	}
	// An entry with repositories as its list; an item is a map so that a case
	// can leave a key out.
	withRepositories := func(repositories ...any) map[string]any {
		e := entry("a", "proposal")
		e["repositories"] = repositories
		return e
	}
	repository := func(forge, host, path string) map[string]any {
		return map[string]any{"forge": forge, "host": host, "path": path}
	}
	fleet := repository("github", "github.com", "example/fleet")
	var tooManyRepositories []any
	for i := range unattendedRepositoriesMaxItems + 1 {
		tooManyRepositories = append(tooManyRepositories, repository("github", "github.com", fmt.Sprintf("example/repository-%d", i)))
	}
	for _, tc := range []struct {
		name string
		list []any
		want string
	}{
		{"a family that is not proposal", []any{entry("a", "issue")}, "Unsupported value"},
		{"an entry with no setBy", []any{map[string]any{"name": "a", "families": []any{"proposal"}}}, "Required value"},
		{"two entries of one name", []any{entry("a", "proposal"), entry("a")}, "Duplicate value"},
		{"more entries than the limit", tooMany, fmt.Sprintf("at most %d", unattendedListMaxEntries)},
		{"a repository with no forge", []any{withRepositories(map[string]any{"host": "github.com", "path": "example/fleet"})}, "Required value"},
		{"a repository with no host", []any{withRepositories(map[string]any{"forge": "github", "path": "example/fleet"})}, "Required value"},
		{"a repository with no path", []any{withRepositories(map[string]any{"forge": "github", "host": "github.com"})}, "Required value"},
		{"a forge that is no forge name", []any{withRepositories(repository("GitHub", "github.com", "example/fleet"))}, "should match"},
		{"a host with a port", []any{withRepositories(repository("github", "github.com:443", "example/fleet"))}, "should match"},
		{"a host with a path", []any{withRepositories(repository("github", "github.com/example", "fleet/manifests"))}, "should match"},
		{"an empty host", []any{withRepositories(repository("github", "", "example/fleet"))}, "host"},
		{"a path of one segment", []any{withRepositories(repository("github", "github.com", "fleet"))}, "should match"},
		{"a path that is a URL", []any{withRepositories(repository("github", "github.com", "https://github.com/example/fleet"))}, "should match"},
		{"a path with a space", []any{withRepositories(repository("github", "github.com", "example/fleet manifests"))}, "should match"},
		{"a path that starts with a slash", []any{withRepositories(repository("github", "github.com", "/example/fleet"))}, "should match"},
		{"a path with a segment of two dots", []any{withRepositories(repository("github", "github.com", "example/../fleet"))}, "should match"},
		{"a path with a segment of one dot", []any{withRepositories(repository("github", "github.com", "./fleet"))}, "should match"},
		{"a path that ends in a segment of dots", []any{withRepositories(repository("github", "github.com", "example/..."))}, "should match"},
		{"a forge name above its length", []any{withRepositories(repository(strings.Repeat("f", 64), "github.com", "example/fleet"))}, "Too long"},
		{"a host above its length", []any{withRepositories(repository("github", strings.Repeat("h", 254), "example/fleet"))}, "Too long"},
		{"a path above its length", []any{withRepositories(repository("github", "github.com", "example/"+strings.Repeat("p", 505)))}, "Too long"},
		{"more repositories than the limit", []any{withRepositories(tooManyRepositories...)}, fmt.Sprintf("at most %d", unattendedRepositoriesMaxItems)},
	} {
		err := c.Create(ctx, withList("refused", tc.list...))
		if err == nil {
			t.Errorf("%s: stored, want refused", tc.name)
			if err := c.Delete(ctx, withList("refused")); err != nil {
				t.Fatal(err)
			}
			continue
		}
		if !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: refused with %v, want it to say %q", tc.name, err, tc.want)
		}
	}
	if err := c.Create(ctx, withList("stored", entry("a", "proposal"), entry("b"))); err != nil {
		t.Errorf("two entries of the right shape: refused, want stored: %v", err)
	}
	// An entry with two repositories, one with an empty list, one with the
	// limit of repositories, and one with the strings of an item at their
	// lengths and a segment that starts with a dot. The list is atomic and is
	// stored as written. Its items differ: the CRD refuses a repository that
	// is in the list two times.
	empty := entry("b")
	empty["repositories"] = []any{}
	full := entry("c", "proposal")
	full["repositories"] = tooManyRepositories[:unattendedRepositoriesMaxItems]
	atTheLengths := entry("d", "proposal")
	atTheLengths["repositories"] = []any{
		repository(strings.Repeat("f", 63), strings.Repeat("h", 253), ".github/"+strings.Repeat("p", 504)),
		fleet, repository("github", "github.com", "example/apps"),
	}
	if err := c.Create(ctx, withList("stored-with-repositories",
		withRepositories(fleet, repository("gitlab", "gitlab.example.com", "group/subgroup/apps")), empty, full, atTheLengths)); err != nil {
		t.Fatalf("entries with repositories of the right shape: refused, want stored: %v", err)
	}
	list := storedUnattendedList(ctx, t, c, types.NamespacedName{Namespace: namespace, Name: "stored-with-repositories"})
	if len(list) != 4 {
		t.Fatalf("the stored list has %d entries, want 4", len(list))
	}
	for i, want := range []int{2, 0, unattendedRepositoriesMaxItems, 3} {
		stored, _ := list[i].(map[string]any)["repositories"].([]any)
		if len(stored) != want {
			t.Errorf("entry %d: the stored entry has %d repositories, want %d", i, len(stored), want)
		}
	}
}

// TestARepositoryIsInTheListOfAnEntryOneTimeEnvtest: the CRD refuses an entry
// whose repositories hold one repository two times, and a host with an
// upper-case letter, at a create and at an update. It compares the items as
// written: a second item that differs in its forge, in its host, in the case
// of a letter of its path, in a .git at the end of its path or in the
// spelling of its host is another repository, and is stored.
func TestARepositoryIsInTheListOfAnEntryOneTimeEnvtest(t *testing.T) {
	// The texts of the rule name the three keys of an item. With one more
	// key, "one repository" needs a new reading in those texts and here.
	if n := reflect.TypeFor[agentv1alpha1.AgentScheduleUnattendedRepository]().NumField(); n != 3 {
		t.Fatalf("an item of repositories has %d keys, want the 3 that the texts of the rule name: forge, host and path", n)
	}
	cfg, scheme := startEnvtestConfig(t)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const (
		namespace = "unattended-writes-one-time"
		// The message of the CRD's rule, and the words of a refused pattern.
		oneTime  = "a repository is in the list one time"
		noMatch  = "should match"
		maxItems = unattendedRepositoriesMaxItems
	)
	mustCreate(ctx, t, c, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})
	repository := func(forge, host, path string) map[string]any {
		return map[string]any{"forge": forge, "host": host, "path": path}
	}
	// A PlatformAgent with one entry that holds the repositories.
	withRepositories := func(name string, repositories ...any) *unstructured.Unstructured {
		t.Helper()
		content, err := runtime.DefaultUnstructuredConverter.ToUnstructured(unattendedListPlatformAgent(namespace, name, false, nil))
		if err != nil {
			t.Fatal(err)
		}
		obj := &unstructured.Unstructured{Object: content}
		obj.SetGroupVersionKind(platformAgentGVK)
		entry := map[string]any{"name": "a", "families": []any{"proposal"}, "setBy": "admin@example.com", "repositories": repositories}
		if err := unstructured.SetNestedSlice(obj.Object, []any{entry}, "spec", "schedules", unattendedListField); err != nil {
			t.Fatal(err)
		}
		return obj
	}
	fleet := repository("github", "github.com", "example/fleet")
	apps := repository("github", "github.com", "example/apps")
	// A full list of repositories that differ, and a full list whose last
	// item is its first item again.
	var full []any
	for i := range maxItems {
		full = append(full, repository("github", "github.com", fmt.Sprintf("example/repository-%d", i)))
	}
	fullWithOneTwoTimes := append(slices.Clone(full[:maxItems-1]), full[0])

	for _, tc := range []struct {
		name         string
		repositories []any
		want         string
	}{
		{"one repository two times", []any{fleet, repository("github", "github.com", "example/fleet")}, oneTime},
		{"one repository two times with another one between", []any{fleet, apps, fleet}, oneTime},
		{"the last two items are one repository", []any{fleet, apps, repository("github", "github.com", "example/apps")}, oneTime},
		{"a full list with its first repository again at the end", fullWithOneTwoTimes, oneTime},
		// One host for each of the six character classes of the pattern,
		// with one upper-case letter at the place of that class.
		{"a host with an upper-case first letter", []any{repository("github", "Github.com", "example/fleet")}, noMatch},
		{"a host with an upper-case letter inside its first label", []any{repository("github", "gitHub.com", "example/fleet")}, noMatch},
		{"a host with an upper-case last letter of its first label", []any{repository("github", "githuB.com", "example/fleet")}, noMatch},
		{"a host with an upper-case first letter of a later label", []any{repository("github", "git.Example.com", "example/fleet")}, noMatch},
		{"a host with an upper-case letter inside a later label", []any{repository("github", "git.exAmple.com", "example/fleet")}, noMatch},
		{"a host with an upper-case last letter of a later label", []any{repository("github", "git.examplE.com", "example/fleet")}, noMatch},
	} {
		err := c.Create(ctx, withRepositories("refused", tc.repositories...))
		if err == nil {
			t.Errorf("%s: stored, want refused", tc.name)
			if err := c.Delete(ctx, withRepositories("refused")); err != nil {
				t.Fatal(err)
			}
			continue
		}
		if !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: refused with %v, want it to say %q", tc.name, err, tc.want)
		}
	}

	for i, tc := range []struct {
		name         string
		repositories []any
	}{
		{"two paths that differ only in the case of a letter", []any{fleet, repository("github", "github.com", "example/Fleet")}},
		{"a path with .git at its end beside the path without it", []any{fleet, repository("github", "github.com", "example/fleet.git")}},
		{"one host and one path under two forges", []any{fleet, repository("mirror", "github.com", "example/fleet")}},
		{"one path on two hosts", []any{fleet, repository("github", "git.example.com", "example/fleet")}},
		{"one path on github.com and on www.github.com", []any{fleet, repository("github", "www.github.com", "example/fleet")}},
		{"a full list of repositories that differ", full},
	} {
		name := fmt.Sprintf("stored-%d", i)
		if err := c.Create(ctx, withRepositories(name, tc.repositories...)); err != nil {
			t.Errorf("%s: refused, want stored: %v", tc.name, err)
			continue
		}
		list := storedUnattendedList(ctx, t, c, types.NamespacedName{Namespace: namespace, Name: name})
		if len(list) != 1 {
			t.Fatalf("%s: the stored list has %d entries, want 1", tc.name, len(list))
		}
		if stored, _ := list[0].(map[string]any)["repositories"].([]any); !reflect.DeepEqual(stored, tc.repositories) {
			t.Errorf("%s: the stored repositories = %v, want them as written: %v", tc.name, stored, tc.repositories)
		}
	}

	// An update of a stored list is held as a create is.
	const updated = "updated"
	if err := c.Create(ctx, withRepositories(updated, fleet)); err != nil {
		t.Fatalf("an entry with one repository: refused, want stored: %v", err)
	}
	key := types.NamespacedName{Namespace: namespace, Name: updated}
	update := func(repositories ...any) error {
		t.Helper()
		obj := &unstructured.Unstructured{}
		obj.SetGroupVersionKind(platformAgentGVK)
		if err := c.Get(ctx, key, obj); err != nil {
			t.Fatal(err)
		}
		want := withRepositories(updated, repositories...)
		list, _, err := unstructured.NestedSlice(want.Object, "spec", "schedules", unattendedListField)
		if err != nil {
			t.Fatal(err)
		}
		if err := unstructured.SetNestedSlice(obj.Object, list, "spec", "schedules", unattendedListField); err != nil {
			t.Fatal(err)
		}
		return c.Update(ctx, obj)
	}
	for _, tc := range []struct {
		name         string
		repositories []any
		want         string
	}{
		{"an update that gives a stored list one of its repositories again", []any{fleet, apps, fleet}, oneTime},
		{"an update that gives a stored list a host with an upper-case letter", []any{fleet, repository("github", "Github.com", "example/apps")}, noMatch},
	} {
		err := update(tc.repositories...)
		if err == nil {
			t.Errorf("%s: stored, want refused", tc.name)
			continue
		}
		if !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: refused with %v, want it to say %q", tc.name, err, tc.want)
		}
	}
	if err := update(fleet, apps); err != nil {
		t.Errorf("an update to a list of repositories that differ: refused, want stored: %v", err)
	}
	list := storedUnattendedList(ctx, t, c, key)
	if len(list) != 1 {
		t.Fatalf("after the updates the stored list has %d entries, want 1", len(list))
	}
	if stored, _ := list[0].(map[string]any)["repositories"].([]any); !reflect.DeepEqual(stored, []any{fleet, apps}) {
		t.Errorf("after the updates the stored repositories = %v, want %v", stored, []any{fleet, apps})
	}
}

// TestTheUnattendedWritesPolicyKeepsTheWebConsoleOutOfTheList: with the
// console's own policy not in the cluster and a list stored, the web console's
// ServiceAccount can add, remove and change no entry, also under its own
// name, and its writes that leave the list as it is are admitted.
func TestTheUnattendedWritesPolicyKeepsTheWebConsoleOutOfTheList(t *testing.T) {
	g := newUnattendedPolicyRig(t, "unattended-writes-console")
	applyAdmissionPolicyFile(g.ctx, t, g.admin, unattendedWritesPolicyFile)
	g.awaitEnforced(t, true)
	proposal := agentv1alpha1.AgentScheduleWriteFamilyProposal
	stored := g.entry(unattendedPolicyRowFirst, unattendedPolicyAdmin, proposal)
	if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(unattendedPolicyAgent, stored)); err != nil {
		t.Fatal(err)
	}
	console := g.clients[webConsoleCRPolicyConsole]
	patch := func(body string) error {
		return console.Patch(g.ctx, g.agent(unattendedPolicyAgent), client.RawPatch(types.MergePatchType, []byte(body)))
	}
	own := `{"name":"` + unattendedPolicyRowSecond + `","families":["proposal"],"setBy":"` + g.username(webConsoleCRPolicyConsole) + `"}`
	kept := `{"name":"` + unattendedPolicyRowFirst + `","families":["proposal"],"setBy":"` + g.username(unattendedPolicyAdmin) + `"}`
	for _, tc := range []struct{ name, body string }{
		{"an entry added under the console's own name", `{"spec":{"schedules":{"unattendedWrites":[` + kept + `,` + own + `]}}}`},
		{"the entry changed to the console's own name", `{"spec":{"schedules":{"unattendedWrites":[{"name":"` + unattendedPolicyRowFirst + `","setBy":"` + g.username(webConsoleCRPolicyConsole) + `"}]}}}`},
		{"the list removed", `{"spec":{"schedules":{"unattendedWrites":null}}}`},
		{"the schedules block removed", `{"spec":{"schedules":null}}`},
	} {
		if err := patch(tc.body); err == nil || !strings.Contains(err.Error(), unattendedPolicyConsoleRefusal) {
			t.Errorf("the console, %s: err=%v, want the policy's refusal (%q)", tc.name, err, unattendedPolicyConsoleRefusal)
		}
	}
	if got := g.stored(t, unattendedPolicyAgent).Spec.Schedules.UnattendedWrites; !slices.EqualFunc(got, []agentv1alpha1.AgentScheduleUnattendedWrite{stored}, unattendedEntriesEqual) {
		t.Fatalf("the stored list changed under the console's refused writes: %+v", got)
	}
	// The console's writes that leave the list as it is, while a list is stored.
	for _, tc := range []struct{ name, body string }{
		{"its own annotation", `{"metadata":{"annotations":{"kubeagents.x-k8s.io/active-model":"claude"}}}`},
		{"spec.integration", `{"spec":{"integration":{"forges":[{"name":"github","namespace":"gke-labs"}],` +
			`"repositories":[{"forge":"github","repository":"gke-labs/kube-agents","role":"gitops"}]}}}`},
		{"the list sent again as it is stored", `{"spec":{"schedules":{"unattendedWrites":[` + kept + `]}}}`},
	} {
		if err := patch(tc.body); err != nil {
			t.Errorf("the console, %s: refused, want admitted: %v", tc.name, err)
		}
	}
	// A PlatformAgent with no list: the console's write passes, and it can
	// still add no entry.
	const plain = "no-list"
	if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(plain)); err != nil {
		t.Fatal(err)
	}
	if err := console.Patch(g.ctx, g.agent(plain), client.RawPatch(types.MergePatchType, []byte(`{"metadata":{"annotations":{"kubeagents.x-k8s.io/active-model":"gemini"}}}`))); err != nil {
		t.Errorf("the console, its own annotation on a PlatformAgent with no list: refused, want admitted: %v", err)
	}
	if err := console.Patch(g.ctx, g.agent(plain), client.RawPatch(types.MergePatchType, []byte(`{"spec":{"schedules":{"unattendedWrites":[`+own+`]}}}`))); err == nil || !strings.Contains(err.Error(), unattendedPolicyConsoleRefusal) {
		t.Errorf("the console, a first entry on a PlatformAgent with no list: err=%v, want the policy's refusal (%q)", err, unattendedPolicyConsoleRefusal)
	}
}

// TestTheOperatorUsesTheListOnlyWhileThePolicyIsInTheCluster runs the operator
// of this commit against the shipped policy file. With the policy and its
// binding in the cluster an entry that arrives is copied to spec.writes of its
// built-in. With either gone the next pass takes the copy out and the condition
// says so. With both back the copy is not back: the operator keeps a record,
// and an entry that it did not see arrive while the two were there stays
// unused until it is removed and set again. An entry written in between, with
// the account that entry states, is never in use.
func TestTheOperatorUsesTheListOnlyWhileThePolicyIsInTheCluster(t *testing.T) {
	g := newUnattendedPolicyRig(t, "unattended-writes-operator")
	applyAdmissionPolicyFile(g.ctx, t, g.admin, unattendedWritesPolicyFile)
	g.awaitEnforced(t, true)
	proposal := agentv1alpha1.AgentScheduleWriteFamilyProposal
	ceiling := func(row *builtinSchedule) { row.WriteCeiling = []agentv1alpha1.AgentScheduleWriteFamily{proposal} }
	rows := []builtinSchedule{builtinTestRow(unattendedPolicyRowFirst, ceiling), builtinTestRow(unattendedPolicyRowSecond, ceiling)}
	profile := testAgentProfile(g.namespace, rows[0].Spec.ProfileRef.Name)
	mustCreate(g.ctx, t, g.admin, &profile)
	first := g.entry(unattendedPolicyRowFirst, unattendedPolicyAdmin, proposal)
	if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(unattendedPolicyAgent)); err != nil {
		t.Fatal(err)
	}
	r := &PlatformAgentReconciler{
		Client: g.admin, APIReader: g.admin, Scheme: g.admin.Scheme(), Recorder: record.NewFakeRecorder(unattendedPolicyEventBuffer),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return rows },
	}
	pass := func() *metav1.Condition {
		t.Helper()
		cond, _, err := r.reconcileBuiltinSchedules(g.ctx, g.stored(t, unattendedPolicyAgent))
		if err != nil {
			t.Fatalf("reconciling the built-in schedules: %v", err)
		}
		return cond
	}
	writes := func(row string) []agentv1alpha1.AgentScheduleWriteFamily {
		t.Helper()
		sched := &agentv1alpha1.AgentSchedule{}
		if err := g.admin.Get(g.ctx, types.NamespacedName{Namespace: g.namespace, Name: row}, sched); err != nil {
			t.Fatal(err)
		}
		return sched.Spec.Writes
	}
	// set is the first account's update of the list, and the pass after it.
	set := func(entries ...agentv1alpha1.AgentScheduleUnattendedWrite) *metav1.Condition {
		t.Helper()
		if err := g.setList(t, unattendedPolicyAdmin, unattendedPolicyAgent, entries...); err != nil {
			t.Fatal(err)
		}
		return pass()
	}
	want := []agentv1alpha1.AgentScheduleWriteFamily{proposal}
	// settle moves the operator's clock past the settle time and runs a pass:
	// the stored record is settled after it.
	clock := unattendedTestClockOf(r, time.Unix(1000, 0))
	settle := func() {
		t.Helper()
		clock.pastTheSettleTime()
		pass()
		if record := g.stored(t, unattendedPolicyAgent).Status.UnattendedWrites; record == nil || !record.Settled {
			t.Fatalf("after the settle time and a pass the record = %+v, want it settled", record)
		}
	}

	// The operator sees the policy and its binding for the settle time, and
	// then the entry arrives.
	if cond := pass(); cond != nil {
		t.Errorf("the policy and its binding are there, no entry: condition = %+v, want none", cond)
	}
	settle()
	if cond := set(first); cond != nil {
		t.Errorf("the policy and its binding are there: condition = %+v, want none", cond)
	}
	if got := writes(unattendedPolicyRowFirst); !slices.Equal(got, want) {
		t.Fatalf("the policy and its binding are there: spec.writes = %v, want %v", got, want)
	}

	policy := &admissionregistrationv1.ValidatingAdmissionPolicy{}
	binding := &admissionregistrationv1.ValidatingAdmissionPolicyBinding{}
	for _, object := range []client.Object{policy, binding} {
		if err := g.admin.Get(g.ctx, client.ObjectKey{Name: unattendedWritesPolicyName}, object); err != nil {
			t.Fatal(err)
		}
	}
	// The entries that stay in the list beside the first one.
	var others []agentv1alpha1.AgentScheduleUnattendedWrite
	for _, gone := range []struct {
		kind   string
		object client.Object
	}{{"ValidatingAdmissionPolicyBinding", binding}, {"ValidatingAdmissionPolicy", policy}} {
		if err := g.admin.Delete(g.ctx, gone.object); err != nil {
			t.Fatal(err)
		}
		cond := pass()
		if cond == nil || cond.Reason != builtinSchedulesReasonUnattendedWriteNotHonoured || !strings.Contains(cond.Message, gone.kind) {
			t.Errorf("without the %s: condition = %+v, want %s naming it", gone.kind, cond, builtinSchedulesReasonUnattendedWriteNotHonoured)
		}
		if got := writes(unattendedPolicyRowFirst); len(got) != 0 {
			t.Errorf("without the %s: spec.writes = %v, want the earlier copy taken out", gone.kind, got)
		}
		gone.object.SetResourceVersion("")
		gone.object.SetUID("")
		if gone.kind == "ValidatingAdmissionPolicy" {
			// An entry written while the policy is gone names an account that
			// did not make the write, and nothing checks it.
			g.awaitEnforced(t, false)
			between := g.entry(unattendedPolicyRowSecond, unattendedPolicyAdmin, proposal)
			if err := g.setList(t, unattendedPolicyPipeline, unattendedPolicyAgent, first, between); err != nil {
				t.Fatalf("an entry written while the policy is gone: %v", err)
			}
			others = append(others, between)
			if pass(); len(writes(unattendedPolicyRowSecond)) != 0 {
				t.Errorf("without the policy: the entry written in between is in use: spec.writes = %v", writes(unattendedPolicyRowSecond))
			}
		}
		if err := g.admin.Create(g.ctx, gone.object); err != nil {
			t.Fatal(err)
		}
		// With both back the operator still does not use the entry, and says so.
		cond = pass()
		if cond == nil || cond.Reason != builtinSchedulesReasonUnattendedWriteNotHonoured ||
			!strings.Contains(cond.Message, unattendedPolicyRowFirst) || !strings.Contains(cond.Message, "set it again") {
			t.Errorf("with the %s back: condition = %+v, want %s naming the entry and what to do", gone.kind, cond, builtinSchedulesReasonUnattendedWriteNotHonoured)
		}
		if got := writes(unattendedPolicyRowFirst); len(got) != 0 {
			t.Errorf("with the %s back: spec.writes = %v, want no copy before the entry is set again", gone.kind, got)
		}
		// Removed, one pass, and set again by the account that it names.
		if cond := set(others...); (cond == nil) != (len(others) == 0) || (cond != nil && strings.Contains(cond.Message, unattendedPolicyRowFirst)) {
			t.Errorf("with the %s back and the entry removed: condition = %+v, want it to name only the other entries: %v", gone.kind, cond, others)
		}
		settle()
		if cond := set(append(slices.Clone(others), first)...); (cond == nil) != (len(others) == 0) || (cond != nil && strings.Contains(cond.Message, unattendedPolicyRowFirst)) {
			t.Errorf("with the %s back and the entry set again: condition = %+v, want it to name only the other entries: %v", gone.kind, cond, others)
		}
		if got := writes(unattendedPolicyRowFirst); !slices.Equal(got, want) {
			t.Errorf("with the %s back and the entry set again: spec.writes = %v, want %v", gone.kind, got, want)
		}
	}
	// The entry written in between is not in use, with the policy back and
	// after later passes. It states an account that did not write it.
	if got := writes(unattendedPolicyRowSecond); len(got) != 0 {
		t.Errorf("with the policy back: spec.writes of the entry written in between = %v, want none", got)
	}
	if cond := pass(); cond == nil || !strings.Contains(cond.Message, unattendedPolicyRowSecond) {
		t.Errorf("with the policy back: condition = %+v, want it to name the entry written in between", cond)
	}
	list := g.stored(t, unattendedPolicyAgent).Spec.Schedules.UnattendedWrites
	if len(list) != 2 || list[0].SetBy != g.username(unattendedPolicyAdmin) || list[0].Name != unattendedPolicyRowSecond {
		t.Errorf("the stored list = %+v, want the entry written in between with the account it states", list)
	}
}
