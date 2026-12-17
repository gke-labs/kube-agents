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
	"slices"
	"strings"
	"testing"

	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// unattendedRepositoriesIntegration is a GitHub forge and a GitLab forge at
// its own host, each with one repository.
func unattendedRepositoriesIntegration() *agentv1alpha1.PlatformAgentIntegrationSpec {
	return &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
		Forges: []agentv1alpha1.ForgeSpec{
			{Name: "gh", Namespace: "acme"},
			forgeWithCredential("gl", agentv1alpha1.GitProviderGitLab, "gitlab.example.com", "platform"),
		},
		Repositories: []agentv1alpha1.RepositorySpec{
			repositoryOn("gh", "infra", agentv1alpha1.RepositoryRoleGitOps),
			repositoryOn("gl", "apps", agentv1alpha1.RepositoryRoleManaged),
		},
	}}
}

// A repository of an entry that does not resolve is named with its entry and
// the reason. A repository that resolves, an entry with an empty list and an
// entry with no list are not named.
func TestARepositoryOfAnEntryThatDoesNotResolveIsNamedWithItsReason(t *testing.T) {
	entries := []agentv1alpha1.AgentScheduleUnattendedWrite{
		unattendedEntryWithRepositories("first",
			unattendedRepository("gh", "github.com", "acme/infra"),
			unattendedRepository("gl", "gitlab.example.com", "platform/apps"),
			unattendedRepository("gl", "gitlab.com", "platform/apps"),
			unattendedRepository("no-such-forge", "github.com", "acme/infra"),
		),
		unattendedEntryWithRepositories("second",
			unattendedRepository("gl", "gitlab.example.com", "platform/apps.git"),
		),
		unattendedEntryWithRepositories("empty"),
		unattendedEntry("no-list", agentv1alpha1.AgentScheduleWriteFamilyProposal),
	}
	got := unattendedRepositoriesWithNoRow(entries, unattendedRepositoriesIntegration())
	want := []struct{ item, reason string }{
		{"first: platform/apps on the forge gl at gitlab.com (", "not at \"gitlab.com\""},
		{"first: acme/infra on the forge no-such-forge at github.com (", "no forge named \"no-such-forge\""},
		{"second: platform/apps.git on the forge gl at gitlab.example.com (", "is not a repository of the forge \"gl\""},
	}
	if len(got) != len(want) {
		t.Fatalf("the repositories with no row = %q, want %d of them", got, len(want))
	}
	for i, w := range want {
		if !strings.HasPrefix(got[i], w.item) || !strings.Contains(got[i], w.reason) {
			t.Errorf("the repository %d = %q, want it to start with %q and to give the reason %q", i, got[i], w.item, w.reason)
		}
	}

	problems := unattendedWriteProblems{noRow: got}
	if !problems.any() {
		t.Error("a repository with no row is nothing to say")
	}
	message := problems.message()
	if !strings.HasPrefix(message, unattendedWritesNoRowText+": ") {
		t.Errorf("the message = %q, want it to start with %q", message, unattendedWritesNoRowText)
	}
	for _, item := range got {
		if !strings.Contains(message, item) {
			t.Errorf("the message does not name %q: %s", item, message)
		}
	}
	// No entry and no family is left out of spec.writes for it.
	if strings.Contains(message, unattendedWritesNotCopiedText) {
		t.Errorf("the message says that an entry or a family is not copied: %s", message)
	}

	if got := unattendedRepositoriesWithNoRow(entries[2:], unattendedRepositoriesIntegration()); len(got) != 0 {
		t.Errorf("an empty list and no list: %q, want none", got)
	}
}

// With no spec.integration no forge is declared, and with a spec.integration
// that does not resolve each repository gets that reason.
func TestARepositoryOfAnEntryHasNoRowWithoutAForgeDeclaration(t *testing.T) {
	entries := []agentv1alpha1.AgentScheduleUnattendedWrite{
		unattendedEntryWithRepositories("first", unattendedRepository("github", "github.com", "acme/infra")),
	}
	for name, tc := range map[string]struct {
		integration *agentv1alpha1.PlatformAgentIntegrationSpec
		reason      string
	}{
		"no spec.integration":         {nil, "no forge named \"github\""},
		"an empty spec.integration":   {&agentv1alpha1.PlatformAgentIntegrationSpec{}, "no forge named \"github\""},
		"the two spellings at a time": {&agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{Org: "acme", GitRepo: "infra"}, Forges: []agentv1alpha1.ForgeSpec{{Name: "gh"}}}}, "spec.integration does not resolve: "},
	} {
		got := unattendedRepositoriesWithNoRow(entries, tc.integration)
		if len(got) != 1 || !strings.HasPrefix(got[0], "first: acme/infra on the forge github at github.com (") || !strings.Contains(got[0], tc.reason) {
			t.Errorf("%s: %q, want the one repository with the reason %q", name, got, tc.reason)
		}
	}
	// The deprecated alias declares one forge, named github.
	alias := &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{Org: "acme", GitRepo: "infra"}}}
	if got := unattendedRepositoriesWithNoRow(entries, alias); len(got) != 0 {
		t.Errorf("the deprecated alias: %q, want a row", got)
	}
}

// The message names the repositories that fit in its budget, in their order,
// and counts the rest. It has its place between the entries that a row does
// not take and the entries that the operator does not use. With the largest
// list and the longest texts, the message stays below what the CRD stores.
func TestTheMessageNamesTheRepositoriesWithNoRowThatFit(t *testing.T) {
	var noRow []string
	for i := range 100 {
		noRow = append(noRow, fmt.Sprintf("entry: acme/%s-%03d on the forge gone at github.com (a reason)", strings.Repeat("r", 40), i))
	}
	message := unattendedWriteProblems{noRow: noRow}.message()
	named := 0
	for i, item := range noRow {
		if !strings.Contains(message, item) {
			continue
		}
		if named != i {
			t.Fatalf("the message names the repository %d and not the repository %d", i, named)
		}
		named++
	}
	if named == 0 || named == len(noRow) {
		t.Fatalf("the message names %d of %d repositories, want a part of them", named, len(noRow))
	}
	if want := fmt.Sprintf(", and %d more", len(noRow)-named); !strings.HasSuffix(message, want) {
		t.Errorf("the message ends %q, want %q", message[len(message)-40:], want)
	}
	if few := (unattendedWriteProblems{noRow: noRow[:3]}).message(); strings.Contains(few, "more") {
		t.Errorf("three short repositories fit, and the message counts a rest: %q", few)
	}

	// The largest list: 64 entries of 32 repositories. The text of one
	// repository holds a path of 512 characters four times.
	const (
		mostEntries, mostRepositories = 64, 32
		conditionMessageMax           = 32768
	)
	long := strings.Repeat("p", 512)
	worst := unattendedWriteProblems{}
	for e := range mostEntries {
		name := fmt.Sprintf("%s-%02d", strings.Repeat("e", 60), e)
		worst.unknown = append(worst.unknown, name)
		worst.cut = append(worst.cut, fmt.Sprintf(unattendedWriteFamilyFormat, name, agentv1alpha1.AgentScheduleWriteFamilyProposal))
		worst.unused = append(worst.unused, unattendedWriteUnused{name: name, why: unattendedWriteUnusedBeforeInForce})
		for range mostRepositories {
			worst.noRow = append(worst.noRow, fmt.Sprintf(unattendedWritesNoRowFormat, name, long, strings.Repeat("f", 63), strings.Repeat("h", 253), long+long+long))
		}
	}
	if got := len(worst.message()); got >= conditionMessageMax {
		t.Errorf("the message of the largest list has %d characters, want fewer than %d", got, conditionMessageMax)
	}

	all := unattendedWriteProblems{
		unknown: []string{"no-such-schedule"},
		noRow:   noRow[:1],
		unused:  []unattendedWriteUnused{{name: "older", why: unattendedWriteUnusedBeforeInForce}},
	}.message()
	notCopied := strings.Index(all, unattendedWritesNotCopiedText)
	repositories := strings.Index(all, unattendedWritesNoRowText)
	unused := strings.Index(all, "older")
	if notCopied < 0 || repositories < notCopied || unused < repositories {
		t.Errorf("the message = %q, want the entries that a row does not take, then the repositories, then the entries that are not used", all)
	}
}

// The pass reads the repositories of an entry that the operator uses. The
// condition names a repository that does not resolve, the copy to spec.writes
// stays, and a forge declaration that gives the repository a row clears the
// condition. The repositories of an entry that the operator does not use are
// not read.
func TestThePassNamesARepositoryOfAUsedEntryThatDoesNotResolve(t *testing.T) {
	ctx := context.Background()
	policy, binding := unattendedPolicyObjects(t)
	agent := unattendedTestAgent()
	agent.Spec.Integration = unattendedRepositoriesIntegration()
	g := newBuiltinRig(t, agent, unattendedTestRows(), policy, binding)
	unattendedSettledRecord(t, g)

	entry := unattendedEntryWithRepositories(unattendedRowCeiling,
		unattendedRepository("gh", "github.com", "acme/infra"),
		unattendedRepository("added", "gitlab.added.example", "team/apps"),
	)
	unattendedSetList(t, g, entry)
	cond, _ := g.pass(t)
	if cond == nil || cond.Reason != builtinSchedulesReasonUnattendedWriteNotHonoured ||
		!strings.Contains(cond.Message, unattendedRowCeiling+": team/apps on the forge added at gitlab.added.example (") ||
		strings.Contains(cond.Message, "acme/infra") {
		t.Fatalf("a repository on a forge that is not declared: condition = %+v, want %s naming that repository and no other", cond, builtinSchedulesReasonUnattendedWriteNotHonoured)
	}
	if got := unattendedWritesOf(t, g, unattendedRowCeiling); !slices.Equal(got, unattendedProposal()) {
		t.Errorf("spec.writes = %v, want %v: a repository with no row changes no copy", got, unattendedProposal())
	}

	// The forge is declared, with a repository on it: the repository has its row.
	stored := &agentv1alpha1.PlatformAgent{}
	if err := g.c.Get(ctx, client.ObjectKeyFromObject(g.agent), stored); err != nil {
		t.Fatal(err)
	}
	stored.Spec.Integration.Forges = append(stored.Spec.Integration.Forges,
		forgeWithCredential("added", agentv1alpha1.GitProviderGitLab, "gitlab.added.example", "team"))
	if err := g.c.Update(ctx, stored); err != nil {
		t.Fatal(err)
	}
	if cond, _ := g.pass(t); cond != nil {
		t.Errorf("with the forge declared: condition = %+v, want none", cond)
	}

	// An entry that the operator does not use: the policy is gone when the
	// entry arrives. The condition names the entry and not its repository.
	if err := g.c.Delete(ctx, policy); err != nil {
		t.Fatal(err)
	}
	unattendedSetList(t, g, unattendedEntryWithRepositories(unattendedRowNone,
		unattendedRepository("no-such-forge", "github.com", "acme/other")))
	cond, _ = g.pass(t)
	if cond == nil || !strings.Contains(cond.Message, unattendedRowNone) || strings.Contains(cond.Message, unattendedWritesNoRowText) || strings.Contains(cond.Message, "acme/other") {
		t.Errorf("an entry that is not used: condition = %+v, want the entry named and no repository", cond)
	}
}
