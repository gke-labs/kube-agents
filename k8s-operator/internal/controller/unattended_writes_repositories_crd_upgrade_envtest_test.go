package controller

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// The rule of `repositories` of an unattended-writes entry in this
	// release's CRD, as the file has it, and its message. The old-value part
	// of the rule lets a status write pass on Kubernetes 1.32 and earlier for
	// a list that was stored with a repeat. On the test API server of this
	// package the test passes without that part too, so this text is what
	// holds the part here: change it only with a run on 1.32.
	unattendedRepositoriesRuleBlock = "                            x-kubernetes-validations:\n" +
		"                              - message: a repository is in the list one time\n" +
		"                                optionalOldSelf: true\n" +
		"                                rule:\n" +
		"                                  (oldSelf.hasValue() && oldSelf.value() == self)\n" +
		"                                  || self.all(r, self.exists_one(s, s == r))\n"
	unattendedRepositoriesRuleWords = "a repository is in the list one time"
	// The pattern of `host` of a repository in this release's CRD, the
	// pattern that the field had before it, and the words of its refusal.
	unattendedRepositoryHostPattern        = `^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$`
	unattendedRepositoryHostEarlierPattern = `^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*$`
	unattendedRepositoryHostWords          = "should match"
)

// platformAgentCRDBeforeTheRepositoriesRule is this release's PlatformAgent
// CRD with the rule of `repositories` taken out and the pattern of `host`
// swapped for the earlier one, so a test can create what an install could
// hold before the rule, then move the CRD to this release's under it.
func platformAgentCRDBeforeTheRepositoriesRule(t *testing.T) (earlier []byte, full map[string]any) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(envtestCRDDir, platformAgentCRDFile))
	if err != nil {
		t.Fatalf("reading the CRD: %v", err)
	}
	if err := yaml.Unmarshal(raw, &full); err != nil {
		t.Fatalf("parsing the CRD: %v", err)
	}
	text := string(raw)
	line := "pattern: " + unattendedRepositoryHostPattern + "\n"
	for name, piece := range map[string]string{"the rule of repositories": unattendedRepositoriesRuleBlock, "the pattern of the host": line} {
		if got := strings.Count(text, piece); got != 1 {
			t.Fatalf("the CRD file has %s %d times, want 1; the fixture would not be an upgrade", name, got)
		}
	}
	text = strings.Replace(text, unattendedRepositoriesRuleBlock, "", 1)
	text = strings.Replace(text, line, "pattern: "+unattendedRepositoryHostEarlierPattern+"\n", 1)
	return []byte(text), full
}

// A PlatformAgent whose entry holds one repository two times, or a host with
// an upper-case letter, stays writable after the CRD gets the rule and the
// lower-case pattern. The rule passes a list that an update leaves as it is
// stored, and the API server does not hold a stored host that did not change
// to the new pattern. So a write of another field, of another key of the
// entry, of the finalizers and of the status passes, and a delete ends. The
// rule and the pattern hold for each change of the list: a change that keeps
// the repeat or the host is refused, and a change that makes each item right
// is stored. The API server finds the stored list of an entry by the name of
// the entry: entries in another order pass, and an entry under another name
// is a new list.
func TestAListStoredBeforeTheRepositoriesRuleStaysWritableAfterTheCRDGetsIt(t *testing.T) {
	earlier, full := platformAgentCRDBeforeTheRepositoriesRule(t)
	crdDir := t.TempDir()
	if err := os.WriteFile(filepath.Join(crdDir, platformAgentCRDFile), earlier, 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, scheme := startEnvtestConfigWithCRDs(t, crdDir)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const ns = "unattended-repositories-crd-upgrade"
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}}); err != nil {
		t.Fatal(err)
	}
	repository := func(host, path string) agentv1alpha1.AgentScheduleUnattendedRepository {
		return agentv1alpha1.AgentScheduleUnattendedRepository{Forge: "github", Host: host, Path: path}
	}
	withList := func(name string, finalizer bool, repositories ...agentv1alpha1.AgentScheduleUnattendedRepository) *agentv1alpha1.PlatformAgent {
		return unattendedListPlatformAgent(ns, name, finalizer, &agentv1alpha1.PlatformAgentSchedulesSpec{
			UnattendedWrites: []agentv1alpha1.AgentScheduleUnattendedWrite{{
				Name:         "a",
				Families:     []agentv1alpha1.AgentScheduleWriteFamily{agentv1alpha1.AgentScheduleWriteFamilyProposal},
				SetBy:        "admin@example.com",
				Repositories: repositories,
			}},
		})
	}
	fleet, apps := repository("github.com", "example/fleet"), repository("github.com", "example/apps")
	cases := []struct {
		name string
		// stored is the list under the earlier CRD; words are in the refusal
		// of a change that keeps its fault; right is the list without it.
		stored []agentv1alpha1.AgentScheduleUnattendedRepository
		words  string
		right  []agentv1alpha1.AgentScheduleUnattendedRepository
	}{
		{"one-repository-two-times", []agentv1alpha1.AgentScheduleUnattendedRepository{fleet, fleet}, unattendedRepositoriesRuleWords,
			[]agentv1alpha1.AgentScheduleUnattendedRepository{fleet}},
		{"a-host-with-upper-case", []agentv1alpha1.AgentScheduleUnattendedRepository{repository("GitHub.com", "example/fleet")}, unattendedRepositoryHostWords,
			[]agentv1alpha1.AgentScheduleUnattendedRepository{fleet}},
	}
	for _, tc := range cases {
		if err := c.Create(ctx, withList(tc.name, false, tc.stored...)); err != nil {
			t.Fatalf("%s: creating the PlatformAgent under the earlier CRD: %v", tc.name, err)
		}
		if err := c.Create(ctx, withList(tc.name+"-deleted", true, tc.stored...)); err != nil {
			t.Fatalf("%s: creating the PlatformAgent with a finalizer under the earlier CRD: %v", tc.name, err)
		}
	}
	// One PlatformAgent with two entries: the first holds a repeat.
	const twoEntries, repeatEntry, otherEntry, renamedEntry = "two-entries", "a", "b", "c"
	withTwoEntries := unattendedListPlatformAgent(ns, twoEntries, false, &agentv1alpha1.PlatformAgentSchedulesSpec{
		UnattendedWrites: []agentv1alpha1.AgentScheduleUnattendedWrite{
			{Name: repeatEntry, SetBy: "admin@example.com", Repositories: []agentv1alpha1.AgentScheduleUnattendedRepository{fleet, fleet}},
			{Name: otherEntry, SetBy: "admin@example.com", Repositories: []agentv1alpha1.AgentScheduleUnattendedRepository{apps}},
		},
	})
	if err := c.Create(ctx, withTwoEntries); err != nil {
		t.Fatalf("%s: creating the PlatformAgent under the earlier CRD: %v", twoEntries, err)
	}

	live := &unstructured.Unstructured{}
	live.SetGroupVersionKind(schema.GroupVersionKind{Group: "apiextensions.k8s.io", Version: "v1", Kind: "CustomResourceDefinition"})
	if err := c.Get(ctx, client.ObjectKey{Name: platformAgentCRDName}, live); err != nil {
		t.Fatalf("reading the served CRD: %v", err)
	}
	live.Object["spec"] = full["spec"]
	if err := c.Update(ctx, live); err != nil {
		t.Fatalf("moving the CRD to this release's: %v", err)
	}

	// The rule is in force once a new PlatformAgent with a repeat is refused.
	// Until the server takes the new CRD such a create is still admitted, so
	// each try has its own name and an admitted one is deleted.
	refused := func(err error, words string) bool {
		return apierrors.IsInvalid(err) && strings.Contains(err.Error(), words)
	}
	deadline := time.Now().Add(crdSettleTimeout)
	for i := 0; ; i++ {
		probe := withList(fmt.Sprintf("new-%03d", i), false, fleet, fleet)
		err := c.Create(ctx, probe)
		if refused(err, unattendedRepositoriesRuleWords) {
			break
		}
		if err != nil {
			t.Fatalf("a new PlatformAgent with a repeat: %v", err)
		}
		if err := c.Delete(ctx, probe); err != nil {
			t.Fatalf("deleting a PlatformAgent admitted under the earlier CRD: %v", err)
		}
		if time.Now().After(deadline) {
			t.Fatalf("the rule was not in force after %s", crdSettleTimeout)
		}
		time.Sleep(crdSettlePoll)
	}

	for _, tc := range cases {
		get := func(name string) *agentv1alpha1.PlatformAgent {
			t.Helper()
			var agent agentv1alpha1.PlatformAgent
			if err := c.Get(ctx, client.ObjectKey{Namespace: ns, Name: name}, &agent); err != nil {
				t.Fatalf("%s: get: %v", name, err)
			}
			return &agent
		}

		agent := get(tc.name)
		agent.Spec.Harness.Location = "another-location"
		if err := c.Update(ctx, agent); err != nil {
			t.Errorf("%s: an update of another field, with the stored list as it is: %v", tc.name, err)
		}

		agent = get(tc.name)
		agent.Spec.Schedules.UnattendedWrites[0].Families = nil
		if err := c.Update(ctx, agent); err != nil {
			t.Errorf("%s: an update of another key of the entry, with the stored list as it is: %v", tc.name, err)
		}

		agent = get(tc.name)
		agent.Finalizers = append(agent.Finalizers, "unattended-repositories.test/finalizer")
		if err := c.Update(ctx, agent); err != nil {
			t.Errorf("%s: an update that adds a finalizer: %v", tc.name, err)
		}

		agent = get(tc.name)
		agent.Status.ObservedGeneration = agent.Generation
		if err := c.Status().Update(ctx, agent); err != nil {
			t.Errorf("%s: an update of the status: %v", tc.name, err)
		}

		agent = get(tc.name)
		agent.Spec.Schedules.UnattendedWrites[0].Repositories = append(agent.Spec.Schedules.UnattendedWrites[0].Repositories, apps)
		if err := c.Update(ctx, agent); !refused(err, tc.words) {
			t.Errorf("%s: an update that changes the list and keeps its fault: %v, want a refusal with %q", tc.name, err, tc.words)
		}

		agent = get(tc.name)
		if got := agent.Spec.Schedules.UnattendedWrites[0].Repositories; !reflect.DeepEqual(got, tc.stored) {
			t.Errorf("%s: the stored repositories are %v, want them as they were stored: %v", tc.name, got, tc.stored)
		}
		agent.Spec.Schedules.UnattendedWrites[0].Repositories = tc.right
		if err := c.Update(ctx, agent); err != nil {
			t.Errorf("%s: an update that makes each item of the list right: %v", tc.name, err)
		}

		// The PlatformAgent with the operator's finalizer and the stored
		// list as it is: its delete ends when the finalizer goes.
		deleted := get(tc.name + "-deleted")
		if err := c.Delete(ctx, deleted); err != nil {
			t.Errorf("%s: the delete of the PlatformAgent with a finalizer: %v", tc.name, err)
		}
		deleted = get(tc.name + "-deleted")
		deleted.Finalizers = nil
		if err := c.Update(ctx, deleted); err != nil {
			t.Errorf("%s: the update that removes the finalizer of the deleted PlatformAgent: %v", tc.name, err)
		}
		var gone agentv1alpha1.PlatformAgent
		if err := c.Get(ctx, client.ObjectKey{Namespace: ns, Name: tc.name + "-deleted"}, &gone); !apierrors.IsNotFound(err) {
			t.Errorf("%s: the deleted PlatformAgent after its finalizer went: %v, want not found", tc.name, err)
		}
	}

	// The stored list of an entry is found by the name of the entry.
	var both agentv1alpha1.PlatformAgent
	if err := c.Get(ctx, client.ObjectKey{Namespace: ns, Name: twoEntries}, &both); err != nil {
		t.Fatalf("%s: get: %v", twoEntries, err)
	}
	entries := both.Spec.Schedules.UnattendedWrites
	entries[0], entries[1] = entries[1], entries[0]
	if err := c.Update(ctx, &both); err != nil {
		t.Errorf("%s: the two entries in the other order, each list as it is stored: %v", twoEntries, err)
	}
	if err := c.Get(ctx, client.ObjectKey{Namespace: ns, Name: twoEntries}, &both); err != nil {
		t.Fatalf("%s: get: %v", twoEntries, err)
	}
	for i := range both.Spec.Schedules.UnattendedWrites {
		if both.Spec.Schedules.UnattendedWrites[i].Name == repeatEntry {
			both.Spec.Schedules.UnattendedWrites[i].Name = renamedEntry
		}
	}
	if err := c.Update(ctx, &both); !refused(err, unattendedRepositoriesRuleWords) {
		t.Errorf("%s: the entry with the stored repeat under another name: %v, want a refusal with %q", twoEntries, err, unattendedRepositoriesRuleWords)
	}
}
