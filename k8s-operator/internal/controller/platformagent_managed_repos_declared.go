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
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"strings"

	"github.com/go-logr/logr"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// managed_repos against the declaration. The reconcile removes an entry whose
// repository the spec declares with role context, and the
// ManagedRepositoriesNotDeclared condition names the entries the spec does
// not declare with role gitops, managed or project, which the operator keeps.
const (
	// declaredContextLeavesManagedRepos is the one switch for a repository
	// the spec declares with role context while managed_repos holds it:
	// true removes the entry, so the spec's role decides. With false the
	// entry stays, and the condition names it like any entry the spec does
	// not declare.
	declaredContextLeavesManagedRepos = true

	managedReposNotDeclaredConditionType = "ManagedRepositoriesNotDeclared"
	managedReposNotDeclaredReason        = "EntryNotInSpec"
	// managedReposNotDeclaredShown caps how many entries the message names.
	managedReposNotDeclaredShown = 3
	// The message names an entry by list and index, never by value: an entry
	// is an administrator-written URL, which can carry a credential.
	managedReposEntryFmt   = managedReposConfigMapKey + "[%d]"
	managedReposEntrySep   = ", "
	managedReposMoreFmt    = " and %d more"
	managedReposOneEntry   = "1 " + managedReposConfigMapKey + " entry"
	managedReposEntriesFmt = "%d " + managedReposConfigMapKey + " entries"
	// managedReposNotDeclaredFmt takes the ConfigMap, the count
	// (managedReposOneEntry or managedReposEntriesFmt), the entries, and the
	// pronoun for them twice (managedReposIt or managedReposThem).
	managedReposNotDeclaredFmt = "ConfigMap %s holds %s that spec.integration.repositories does not declare with role gitops, managed or project: %s. " +
		"The agent can open pull requests on %s and holds write access to %s. " +
		"The operator does not remove an entry the spec does not name: declare it, or remove it from the ConfigMap"
	managedReposIt   = "it"
	managedReposThem = "them"
	// managedRepoRemovedReason is the Event of a reconcile that removed
	// managed_repos entries the spec declares with role context: a Warning,
	// as GitHubHostChanged is, since the agent loses write access there. Its
	// message names the entries as the condition does, by the position each
	// had in the list as the reconcile read it (managedReposPruned).
	managedRepoRemovedReason = "ManagedRepositoryRemoved"
	managedRepoRemovedOneFmt = "Removed 1 repository from the pull-request list (%s) because spec.integration.repositories declares it read-only (role: context). " +
		"An entry added to the list by hand for such a repository is removed again each time. " +
		"To allow pull requests there, set its role to managed in spec.integration.repositories."
	managedRepoRemovedManyFmt = "Removed %d repositories from the pull-request list (%s) because spec.integration.repositories declares them read-only (role: context). " +
		"An entry added to the list by hand for such a repository is removed again each time. " +
		"To allow pull requests there, set the repository's role to managed in spec.integration.repositories."
	// repoListStart, repoListSeparator and repoListEnd write a list from its
	// elements.
	repoListStart     = "["
	repoListSeparator = ","
	repoListEnd       = "]"
	// repoEntryTypeField and repoEntryURLField are the keys of an entry, as
	// ManagedRepoEntry's JSON tags and the broker's parser name them.
	repoEntryTypeField = "type"
	repoEntryURLField  = "url"
)

// sameRepoToTheBroker reports whether a stored entry and a declared one name
// one repository as the credential broker's write gate reads them, on an
// install whose GitHub host is githubHost. The gate keys an entry by
// brokerRepoKey, lowercased and in a wider syntax than sameManagedRepo's
// parser reads, so a stored `Org/Infra` or `.../infra?tab=readme` admits a
// write to `org/infra`. sameManagedRepo stays as it is, because the add path
// must seed the declared spelling beside another one; a removal that used it
// alone would leave such an entry writable.
func sameRepoToTheBroker(stored, declared agentv1alpha1.ManagedRepoEntry, githubHost string) bool {
	if sameManagedRepo(stored, declared) {
		return true
	}
	storedKey, read := brokerRepoKey(stored, githubHost)
	if !read {
		return false
	}
	declaredKey, read := brokerRepoKey(declared, githubHost)
	return read && storedKey == declaredKey
}

// declaredRepoLookup answers, for one list of declared repositories, whether
// a stored entry names one of them: sameRepoToTheBroker(stored, d, githubHost)
// for some d of the list. It is built once for a list, so a pass over the
// stored entries reads each declared repository once: comparing every stored
// entry with every declared one parses both sides each time, and at 2,000
// entries that took one status pass tens of seconds.
//
// The three sets are the three ways sameRepoToTheBroker says yes: the same
// type and URL as written, the same identity to sameManagedRepo (an identity
// holds the type), and the same key in the broker's write gate.
type declaredRepoLookup struct {
	githubHost string
	exact      map[agentv1alpha1.ManagedRepoEntry]struct{}
	identities map[managedRepoIdentity]struct{}
	brokerKeys map[string]struct{}
}

func newDeclaredRepoLookup(declared []agentv1alpha1.ManagedRepoEntry, githubHost string) *declaredRepoLookup {
	lookup := &declaredRepoLookup{
		githubHost: githubHost,
		exact:      make(map[agentv1alpha1.ManagedRepoEntry]struct{}, len(declared)),
		identities: make(map[managedRepoIdentity]struct{}, len(declared)),
		brokerKeys: make(map[string]struct{}, len(declared)),
	}
	for _, d := range declared {
		lookup.exact[agentv1alpha1.ManagedRepoEntry{Type: d.Type, URL: d.URL}] = struct{}{}
		if id, ok := seededRepoIdentity(d); ok {
			lookup.identities[id] = struct{}{}
		}
		if key, read := brokerRepoKey(d, githubHost); read {
			lookup.brokerKeys[key] = struct{}{}
		}
	}
	return lookup
}

// names reports whether stored names one of the lookup's repositories.
func (l *declaredRepoLookup) names(stored agentv1alpha1.ManagedRepoEntry) bool {
	if _, same := l.exact[agentv1alpha1.ManagedRepoEntry{Type: stored.Type, URL: stored.URL}]; same {
		return true
	}
	if id, ok := storedRepoIdentity(stored); ok {
		if _, same := l.identities[id]; same {
			return true
		}
	}
	if key, read := brokerRepoKey(stored, l.githubHost); read {
		if _, same := l.brokerKeys[key]; same {
			return true
		}
	}
	return false
}

// repoElementReadings is the entry one element of a stored list is to each of
// its two readers, with the type and the url trimmed as that reader trims
// them. The operator's own parser (parseManagedRepoEntriesAt, which the add
// path and the minter policy sync read) matches a key in any letter case.
// The broker's _parse_repos_json reads the keys `type` and `url` exactly, and
// the last one where a key is written twice. A reader that finds no type or
// no url has no entry, and an element neither reads is not an entry.
//
// The broker turns a type or a url that is not a string into text
// (`str(5)`, `str(["..."])`). That text is a type no forge has, or a url that
// names no repository: a number, `True`, `None`, or text in `[...]` or
// `{...}`, whose last path segment holds the closing bracket. So such an
// element grants no write, and has no reading here.
func repoElementReadings(item []byte) []agentv1alpha1.ManagedRepoEntry {
	var readings []agentv1alpha1.ManagedRepoEntry
	var entry agentv1alpha1.ManagedRepoEntry
	if err := json.Unmarshal(item, &entry); err == nil {
		if kind, url := strings.TrimSpace(entry.Type), strings.TrimSpace(entry.URL); kind != "" && url != "" {
			readings = append(readings, agentv1alpha1.ManagedRepoEntry{Type: kind, URL: url})
		}
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(item, &fields); err != nil {
		return readings
	}
	var kind, url string
	for field, into := range map[string]*string{repoEntryTypeField: &kind, repoEntryURLField: &url} {
		value, written := fields[field]
		if !written {
			return readings
		}
		// JSON's null leaves the string empty, and the broker's "None" is no
		// forge and no repository.
		if err := json.Unmarshal(value, into); err != nil {
			return readings
		}
	}
	if kind, url = brokerTrimSpace(kind), brokerTrimSpace(url); kind != "" && url != "" {
		readings = append(readings, agentv1alpha1.ManagedRepoEntry{Type: kind, URL: url})
	}
	return readings
}

// managedReposWithoutDeclaredContext is the stored managed_repos value with
// every entry removed whose repository the seed (the data of
// buildGitopsStateConfigMap) declares with role context, and the positions
// the removed entries had in the stored list, counting every element. An
// entry the seed also declares as gitops or managed stays, so two
// declarations of one repository never add and remove it in turn.
//
// The stored list is read element by element, as the credential broker's
// _parse_repos_json reads it (agents/platform/scripts/gitops_workspace.py):
// an element that is not an entry does not hold the removal of an entry
// beside it, and an element is removed when either of its readers
// (repoElementReadings) reads it as such a repository. The elements that
// stay keep their order and are written back byte for byte; only the
// whitespace around the list and between its elements goes. A stored value
// that is not a JSON list, and a seed list that does not parse, leave the
// value as it is.
func managedReposWithoutDeclaredContext(stored string, seed map[string]string) (string, []int) {
	if !declaredContextLeavesManagedRepos || strings.TrimSpace(stored) == "" {
		return stored, nil
	}
	declaredContext, err := parseManagedRepoEntries(seed[gitopsStateContextReposKey])
	if err != nil || len(declaredContext) == 0 {
		return stored, nil
	}
	declaredManaged, err := parseManagedRepoEntries(seed[gitopsStateManagedReposKey])
	if err != nil {
		return stored, nil
	}
	// Trimmed as the broker trims it, which is more than
	// parseManagedRepoEntriesAt trims: a value the broker reads as a list is
	// not refused here for its padding. A value that is not a list fails
	// here, or, as JSON's null, has no element to remove.
	var raw []json.RawMessage
	if err := json.Unmarshal([]byte(brokerTrimSpace(stored)), &raw); err != nil {
		return stored, nil
	}
	githubHost := seed[gitopsStateGitHubHostKey]
	contextRepos, managedRepos := newDeclaredRepoLookup(declaredContext, githubHost), newDeclaredRepoLookup(declaredManaged, githubHost)
	var removed []int
	kept := make([][]byte, 0, len(raw))
	for position, item := range raw {
		declaredContextOnly := false
		for _, entry := range repoElementReadings(item) {
			if contextRepos.names(entry) && !managedRepos.names(entry) {
				declaredContextOnly = true
			}
		}
		if declaredContextOnly {
			removed = append(removed, position)
			continue
		}
		// An element that is not an entry is kept: the operator does not
		// rewrite what it does not understand.
		kept = append(kept, item)
	}
	if len(removed) == 0 {
		return stored, nil
	}
	// Joined, not marshalled: json.Marshal would respell an element, escaping
	// `&`, `<` and `>` and dropping its whitespace.
	return repoListStart + string(bytes.Join(kept, []byte(repoListSeparator))) + repoListEnd, removed
}

// managedReposPruned is what the reconcile writes for managed_repos and what
// it reports: merged (the list with this pass's additions) without the
// entries the seed declares with role context, and the positions those
// entries had in asRead, the list as the pass read it. The additions can put
// a gitops repository at the front, so a position in merged is not where a
// person saw the entry. The additions are declared gitops or managed, which
// the removal keeps, so both lists lose the same entries; if they ever did
// not, the positions are merged's.
func managedReposPruned(logger logr.Logger, asRead, merged string, seed map[string]string) (string, []int) {
	out, removed := managedReposWithoutDeclaredContext(merged, seed)
	if len(removed) == 0 {
		return merged, nil
	}
	if _, stored := managedReposWithoutDeclaredContext(asRead, seed); len(stored) == len(removed) {
		removed = stored
	}
	// Positions, not the entries: a URL can carry a credential.
	logger.Info("removing managed_repos entries the spec declares with role context", "positions", removed)
	return out, removed
}

// managedReposShown names at most managedReposNotDeclaredShown of positions
// as managed_repos[i], and counts the rest.
func managedReposShown(positions []int) string {
	var named []string
	for _, position := range positions[:min(len(positions), managedReposNotDeclaredShown)] {
		named = append(named, fmt.Sprintf(managedReposEntryFmt, position))
	}
	shown := strings.Join(named, managedReposEntrySep)
	if extra := len(positions) - len(named); extra > 0 {
		shown += fmt.Sprintf(managedReposMoreFmt, extra)
	}
	return shown
}

// recordManagedReposRemoved emits the ManagedRepositoryRemoved Event for the
// entries a reconcile removed, and nothing for a pass that removed none.
func (r *PlatformAgentReconciler) recordManagedReposRemoved(agent *agentv1alpha1.PlatformAgent, removed []int) {
	switch len(removed) {
	case 0:
	case 1:
		r.recordEvent(agent, corev1.EventTypeWarning, managedRepoRemovedReason, fmt.Sprintf(managedRepoRemovedOneFmt, managedReposShown(removed)))
	default:
		r.recordEvent(agent, corev1.EventTypeWarning, managedRepoRemovedReason, fmt.Sprintf(managedRepoRemovedManyFmt, len(removed), managedReposShown(removed)))
	}
}

// managedReposNotDeclaredMessage is the ManagedRepositoriesNotDeclared
// message for a stored managed_repos value, or "" when the condition is to be
// absent. known is false when the pass cannot tell, and the condition then
// stays as it stands: the git integration is refused or does not resolve, or
// the list does not parse (CorruptManagedRepos reports that). A spec that
// declares no repository at all has nothing to compare the list with, so it
// carries no condition: its lists are kept by hand.
//
// An entry the spec declares with role project is declared, and the broker
// refuses every write to a project repository, so it is not named. Neither is
// an entry the reconcile removes (managedReposWithoutDeclaredContext): the
// status pass can read the ConfigMap as it was before this pass's update,
// and would otherwise name, for one pass, an entry that is already gone.
//
// The list is read element by element, as the removal reads it: an element is
// named when either of its readers (repoElementReadings) reads it as a
// repository the spec does not declare. The broker grants a write on its own
// reading, and the minter policy sync on the operator's.
func managedReposNotDeclaredMessage(agent *agentv1alpha1.PlatformAgent, configMapName, stored string) (msg string, known bool) {
	if agent.Spec.Integration == nil {
		return "", true
	}
	if agent.Spec.Integration.ValidateGit() != nil {
		return "", false
	}
	resolved, err := agent.Spec.Integration.ResolveGit()
	if err != nil {
		return "", false
	}
	if resolved == nil || len(resolved.Repositories) == 0 {
		return "", true
	}
	var declared []agentv1alpha1.ManagedRepoEntry
	for _, role := range []string{agentv1alpha1.RepositoryRoleGitOps, agentv1alpha1.RepositoryRoleManaged, agentv1alpha1.RepositoryRoleProject} {
		for _, repo := range resolved.Accepted(role) {
			entry, err := repo.ManagedRepoEntry()
			if err != nil {
				return "", false
			}
			declared = append(declared, entry)
		}
	}
	seed := buildGitopsStateConfigMap(agent).Data
	stored, _ = managedReposWithoutDeclaredContext(stored, seed)
	// parseManagedRepoEntriesAt says whether the list parses, as
	// CorruptManagedRepos does. Its entries are the operator's reading alone,
	// so the elements are read again below, each by both of its readers.
	if _, _, err := parseManagedRepoEntriesAt(stored); err != nil {
		return "", false
	}
	var raw []json.RawMessage
	if list := strings.TrimSpace(stored); list != "" {
		if err := json.Unmarshal([]byte(list), &raw); err != nil {
			return "", false
		}
	}
	lookup := newDeclaredRepoLookup(declared, seed[gitopsStateGitHubHostKey])
	var undeclared []int
	for position, item := range raw {
		for _, entry := range repoElementReadings(item) {
			if !lookup.names(entry) {
				undeclared = append(undeclared, position)
				break
			}
		}
	}
	if len(undeclared) == 0 {
		return "", true
	}
	holds, pronoun := managedReposOneEntry, managedReposIt
	if len(undeclared) > 1 {
		holds, pronoun = fmt.Sprintf(managedReposEntriesFmt, len(undeclared)), managedReposThem
	}
	return fmt.Sprintf(managedReposNotDeclaredFmt, configMapName, holds, managedReposShown(undeclared), pronoun, pronoun), true
}

// managedReposNotDeclaredStatus reads the gitops-state ConfigMap and returns
// managedReposNotDeclaredMessage for it. A ConfigMap that is absent holds no
// entry; a failed read leaves the condition as it stands.
func (r *PlatformAgentReconciler) managedReposNotDeclaredStatus(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (msg string, known bool) {
	name := agent.Name + gitopsStateConfigMapSuffix
	cm := &corev1.ConfigMap{}
	if err := r.Get(ctx, client.ObjectKey{Name: name, Namespace: agent.Namespace}, cm); err != nil {
		return "", errors.IsNotFound(err)
	}
	return managedReposNotDeclaredMessage(agent, name, cm.Data[gitopsStateManagedReposKey])
}

// managedReposNotDeclaredConditionCurrent reports whether the
// ManagedRepositoriesNotDeclared condition already says msg, where "" means
// absent.
func managedReposNotDeclaredConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, managedReposNotDeclaredConditionType)
	if msg == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == managedReposNotDeclaredReason && existing.Message == msg
}

// setManagedReposNotDeclaredCondition writes the
// ManagedRepositoriesNotDeclared condition, or removes it when msg is "". The
// caller does the API write.
func setManagedReposNotDeclaredCondition(agent *agentv1alpha1.PlatformAgent, msg string, now metav1.Time) {
	if msg == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, managedReposNotDeclaredConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               managedReposNotDeclaredConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             managedReposNotDeclaredReason,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}
