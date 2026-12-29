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
	"slices"
	"strings"
	"testing"
	"time"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The table of writes of unattended_repository_console_writes_test.go on a
// real API server, with the admission policy of the web console
// (config/admission/web-console-cr-policy.yaml) and the admission policy of
// the unattended writes list (config/admission/unattended-writes-policy.yaml)
// as they ship.

const (
	// The refusal of an admission policy names the policy.
	admissionPolicyRefusal = "ValidatingAdmissionPolicy"
	consolePolicyRefusal   = admissionPolicyRefusal + " 'kube-agents-web-console-cr'"
	// The text of that policy for a write that would move the install's
	// GitHub host.
	consolePolicyGitHubHostRefusal = "may not change the install's GitHub host"
	// A write of the console that its policy refuses, and the admin's write
	// that takes it back: the probe that waits for the policy.
	consolePolicyProbe     = `{"spec":{"deployment":{"env":[{"name":"WATCHER_ALERT_EXCLUDE","value":"*"}]}}}`
	consolePolicyProbeBack = `{"spec":{"deployment":null}}`
)

// awaitConsolePolicy returns once the API server refuses, with the text of
// the console's policy, a write of the console's account to a field that is
// not the console's.
func (g *unattendedPolicyRig) awaitConsolePolicy(t *testing.T, name string) {
	t.Helper()
	patch := func(c client.Client, body string) error {
		return c.Patch(g.ctx, g.agent(name), client.RawPatch(types.MergePatchType, []byte(body)))
	}
	deadline := time.Now().Add(webConsoleCRPolicyActivation)
	for {
		err := patch(g.clients[webConsoleCRPolicyConsole], consolePolicyProbe)
		if err != nil && strings.Contains(err.Error(), unattendedListConsoleRuleText) {
			return
		}
		if err == nil {
			if err := patch(g.admin, consolePolicyProbeBack); err != nil {
				t.Fatal(err)
			}
		}
		if time.Now().After(deadline) {
			t.Fatalf("the console's policy was not enforced within %s (last patch: %v)", webConsoleCRPolicyActivation, err)
		}
		time.Sleep(unattendedPolicyPoll)
	}
}

// TestNoAdmittedConsoleWriteChangesHowAnUnattendedRepositoryResolvesEnvtest
// sends each write of the table of
// TestNoConsoleWriteChangesHowAnUnattendedRepositoryResolves to a real API
// server as the web console's ServiceAccount. The two shipped admission
// policies are in force, and an entry with a repository is stored. The API
// server admits a write or refuses it. After each admitted write the test
// resolves each item on the stored object and holds the assert of that test:
// an item never has two rows that differ. So the table is held to what the
// policies admit.
//
// An admitted write also leaves the install's GitHub host and the stored
// entry as they are: the first is why the table of that test stops at a write
// that would move the host.
func TestNoAdmittedConsoleWriteChangesHowAnUnattendedRepositoryResolvesEnvtest(t *testing.T) {
	g := newUnattendedPolicyRig(t, "unattended-repository-console-writes")
	applyAdmissionPolicyFile(g.ctx, t, g.admin, unattendedWritesPolicyFile)
	applyAdmissionPolicyFile(g.ctx, t, g.admin, webConsoleCRPolicyFile)
	g.awaitEnforced(t, true)
	entry := g.entryWithRepositories(unattendedPolicyRowFirst, unattendedPolicyAdmin, repositoryFleet)
	if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(unattendedPolicyAgent, entry)); err != nil {
		t.Fatal(err)
	}
	g.awaitConsolePolicy(t, unattendedPolicyAgent)
	console := g.clients[webConsoleCRPolicyConsole]

	admitted, refusedByThePolicy, refusedForTheGitHubHost, refusedByTheSchema, itemsWithRow := 0, 0, 0, 0, 0
	for _, declaration := range unattendedDeclarations() {
		// declare is the admin's write of the declaration, with no annotation.
		declare := func() *agentv1alpha1.PlatformAgent {
			t.Helper()
			stored := g.stored(t, unattendedPolicyAgent)
			stored.Annotations = nil
			stored.Spec.Integration = declaration.agent.Spec.Integration.DeepCopy()
			if err := g.admin.Update(g.ctx, stored); err != nil {
				t.Fatalf("%s: the admin's write of the declaration: %v", declaration.name, err)
			}
			return stored
		}
		seen := newUnattendedRowsSeen(declaration)
		seen.note(t, declare(), "the declaration")
		for _, write := range consoleWritesOf(declaration.agent) {
			current := declare()
			for _, step := range write.steps {
				next := current.DeepCopy()
				step(next)
				if err := console.Patch(g.ctx, next, client.MergeFrom(current)); err != nil {
					switch {
					case strings.Contains(err.Error(), consolePolicyRefusal):
						refusedByThePolicy++
						if strings.Contains(err.Error(), consolePolicyGitHubHostRefusal) {
							refusedForTheGitHubHost++
						}
						t.Logf("refused by the console's policy: %s, the write %s: %v", declaration.name, write.name, err)
					case apierrors.IsInvalid(err) && !strings.Contains(err.Error(), admissionPolicyRefusal):
						// The schema of the CRD. A refusal of another admission
						// policy is no such refusal: it ends the test below.
						refusedByTheSchema++
					default:
						t.Fatalf("%s, the write %s: %v, want the write admitted, or refused by the console's policy or by the schema", declaration.name, write.name, err)
					}
					// The later write of a pair builds on this one.
					break
				}
				admitted++
				stored := g.stored(t, unattendedPolicyAgent)
				if before, after := gitHubHostOf(current), gitHubHostOf(stored); before != after {
					t.Errorf("%s, the write %s: admitted, and the install's GitHub host moved from %q to %q", declaration.name, write.name, before, after)
				}
				current = stored
				seen.note(t, current, "the write "+write.name)
			}
		}
		itemsWithRow += seen.check(t)
	}
	t.Logf("%d writes admitted, %d refused by the console's policy, %d refused by the schema; %d items with a row", admitted, refusedByThePolicy, refusedByTheSchema, itemsWithRow)
	// The test is empty if no item has a row or no write is admitted. The
	// table test stops at a write that would move the install's GitHub host,
	// because the policy holds that host: one such write must get here, past
	// the schema, and the policy must refuse it.
	if itemsWithRow == 0 || admitted == 0 || refusedForTheGitHubHost == 0 {
		t.Fatalf("%d items with a row, %d writes admitted, %d refused by the console's policy for the install's GitHub host; the test needs each one", itemsWithRow, admitted, refusedForTheGitHubHost)
	}
	if got := g.storedRepositories(t, unattendedPolicyAgent)[unattendedPolicyRowFirst]; !slices.Equal(got, entry.Repositories) {
		t.Errorf("the repositories of the stored entry are %+v after the console's writes, want %+v", got, entry.Repositories)
	}
}

// TestTheConsolesPolicyAloneRefusesAChangeOfTheRepositoriesOfAnEntryEnvtest:
// with the console's own policy in the cluster and the policy of the list not
// there, the web console's ServiceAccount changes no repository of a stored
// entry. TestTheUnattendedWritesPolicyHoldsTheRepositoriesOfAnEntry has the
// other half: the policy of the list alone refuses the console too.
func TestTheConsolesPolicyAloneRefusesAChangeOfTheRepositoriesOfAnEntryEnvtest(t *testing.T) {
	g := newUnattendedPolicyRig(t, "unattended-repository-console-alone")
	applyAdmissionPolicyFile(g.ctx, t, g.admin, webConsoleCRPolicyFile)
	entry := g.entryWithRepositories(unattendedPolicyRowFirst, unattendedPolicyAdmin, repositoryFleet, repositoryApps)
	if err := g.clients[unattendedPolicyAdmin].Create(g.ctx, g.agent(unattendedPolicyAgent, entry)); err != nil {
		t.Fatal(err)
	}
	g.awaitConsolePolicy(t, unattendedPolicyAgent)

	otherPath := repositoryFleet
	otherPath.Path = "example/other"
	changes := []struct {
		name         string
		repositories []agentv1alpha1.AgentScheduleUnattendedRepository
	}{
		{"one repository more", []agentv1alpha1.AgentScheduleUnattendedRepository{repositoryFleet, repositoryApps, repositoryMore}},
		{"one repository less", []agentv1alpha1.AgentScheduleUnattendedRepository{repositoryFleet}},
		{"no repository", nil},
		{"another path on one repository", []agentv1alpha1.AgentScheduleUnattendedRepository{otherPath, repositoryApps}},
		{"the repositories in another order", []agentv1alpha1.AgentScheduleUnattendedRepository{repositoryApps, repositoryFleet}},
	}
	// send is the account's merge patch that changes the repositories of the
	// stored entry and nothing else.
	send := func(c client.Client, repositories []agentv1alpha1.AgentScheduleUnattendedRepository) error {
		t.Helper()
		current := g.stored(t, unattendedPolicyAgent)
		next := current.DeepCopy()
		next.Spec.Schedules.UnattendedWrites[0].Repositories = repositories
		return c.Patch(g.ctx, next, client.MergeFrom(current))
	}
	for _, tc := range changes {
		err := send(g.clients[webConsoleCRPolicyConsole], tc.repositories)
		if err == nil || !strings.Contains(err.Error(), consolePolicyRefusal) || !strings.Contains(err.Error(), unattendedListConsoleRuleText) {
			t.Errorf("the console, %s: err=%v, want the refusal of the console's policy (%q)", tc.name, err, unattendedListConsoleRuleText)
		}
	}
	if got := g.storedRepositories(t, unattendedPolicyAgent)[unattendedPolicyRowFirst]; !slices.Equal(got, entry.Repositories) {
		t.Fatalf("the stored repositories changed under the console's refused writes: %+v", got)
	}
	// The control: another account makes each change.
	for _, tc := range changes {
		if err := send(g.clients[unattendedPolicyAdmin], tc.repositories); err != nil {
			t.Errorf("another account, %s: refused, want admitted: %v", tc.name, err)
		}
	}
}
