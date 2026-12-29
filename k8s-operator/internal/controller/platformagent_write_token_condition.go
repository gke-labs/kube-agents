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

// platformagent_write_token_condition.go — the WriteTokenUnavailable
// condition (docs/designs/token-request-failure-reason.md, rows 1 to 3).
//
// A github.com repository that the agent writes to gets its write token from
// the token minter. Two setup faults leave such a repository with no token,
// and neither showed outside the credential broker's log: the minter is not
// installed, and the repository gets no minter policy. The condition is
// present only in one of those two states. It does not change Ready or the
// phase: the agent runs, and each other repository still gets its token.
//
// The operator computes it from the repository lists and from one read of the
// minter policy ConfigMap, at each status pass. It reads no pod and calls no
// forge, and no watch starts a pass when that ConfigMap changes.

import (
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

const (
	// writeTokenUnavailableConditionType is present while a github.com
	// repository of managed_repos cannot get a write token for one of the two
	// reasons below, and absent otherwise.
	writeTokenUnavailableConditionType = "WriteTokenUnavailable"
	// writeTokenReasonMinterNotInstalled: the minter policy ConfigMap is absent
	// or has no base template, which is what the policy sync reads to learn
	// that the chart installed the minter.
	writeTokenReasonMinterNotInstalled = "MinterNotInstalled"
	// writeTokenReasonRepositoryWithoutPolicy: the minter is installed, and the
	// policy sync gives a repository of managed_repos that it can read no
	// policy.
	writeTokenReasonRepositoryWithoutPolicy = "RepositoryWithoutPolicy"
	// writeTokenMinterPage names the page of the docs site that has the setup
	// of the minter, in plain words. A condition message carries no URL, and
	// no copy of a page title, which could go out of step with the page.
	writeTokenMinterPage = "the token minter page of the docs"
	// writeTokenNextPass says when the condition follows a change of the minter
	// policy ConfigMap: no watch names that ConfigMap.
	writeTokenNextPass = "The operator reads the ConfigMap again at its next pass"
	// The two causes for which the policy sync gives a readable github.com
	// repository no policy, as the message words them.
	writeTokenCauseOtherOrganization = "in another organization than %s, the one the token minter is scoped to"
	writeTokenCauseBaseTemplateName  = "its policy key would be the base template " + minterBaseTemplateKey
	// writeTokenEntryNameFormat names an entry by list and index, in the form
	// that minterBareRepos gives an entry it cannot read.
	writeTokenEntryNameFormat = "%s[%d]"
	// writeTokenEntryCauseFormat is one named entry of the message, with its
	// cause, and writeTokenMoreFormat is the count behind the named entries.
	writeTokenEntryCauseFormat = "%s (%s)"
	writeTokenMoreFormat       = " and %d more"
	// The two messages. Each counts entries of the list and not repositories:
	// one repository in two spellings is two entries. Their names do not start
	// with writeToken as the other names of this file do: gosec (G101) reads
	// that word in the name of a constant with a long text as a credential.
	minterNotInstalledEntriesFormat = "ConfigMap %s is absent or has no %s, so the GitHub token minter is not installed in this namespace, and %d GitHub %s of %s in ConfigMap %s that the agent writes to cannot get a write token; " +
		"install the minter, see %s. %s"
	entryWithoutMinterPolicyFormat = "%d GitHub %s of %s in ConfigMap %s that the agent writes to %s no token minter policy, so no write token: %s; see %s"
	writeTokenEntryWord            = "entry"
	writeTokenEntriesWord          = "entries"
	writeTokenGetsWord             = "gets"
	writeTokenGetWord              = "get"
)

// writeTokenUnavailableReasons are the reasons the condition carries, for its
// row of the conditions table.
var writeTokenUnavailableReasons = []string{
	writeTokenReasonMinterNotInstalled,
	writeTokenReasonRepositoryWithoutPolicy,
}

// writeTokenUnavailable is what one pass knows of the condition. A pass that
// cannot tell (known is false) leaves the condition as it stands. A known
// state with an empty reason removes it.
type writeTokenUnavailable struct {
	known   bool
	reason  string
	message string
}

// writeTokenEntry is one github.com entry of managed_repos that the policy
// sync can read: its name by list and index, never by value (minterBareRepos
// says why), and, in cause, why the sync gives it no policy ("" when it gets
// one).
type writeTokenEntry struct {
	name  string
	cause string
}

// writeTokenEntries are the github.com entries of managed_repos that the
// policy sync can read and that it does not take as project repositories.
// Each one goes to minterBareRepos alone, so the question "does this entry
// get a policy" has its answer in that one function: with no primary
// organisation, an entry that reads as a repository and comes back with no
// name is the one whose policy key would be the base template; with the
// primary organisation, an entry that comes back with no name is in another
// one. The project rule is the sync's too (planMinterPolicySync): it reads
// project_repos with the primary organisation, and a managed entry whose name
// that list holds, in any letter case, gets the read policy of a project
// repository and no write policy, so it is not here. An entry that the sync
// cannot read is not here either, and neither is a bare name, which the agent
// does not serve. A list that does not parse is an error, for each of the
// three lists: the sync parses each one before it writes a policy.
func writeTokenEntries(managedReposStr, contextReposStr, projectReposStr, primaryOrg string) ([]writeTokenEntry, error) {
	entries, positions, err := parseManagedRepoEntriesAt(managedReposStr)
	if err != nil {
		return nil, err
	}
	if _, err := parseManagedRepoEntries(contextReposStr); err != nil {
		return nil, err
	}
	projects, _, err := minterBareRepos(logr.Discard(), projectReposStr, primaryOrg, agentv1alpha1.DefaultGitHubHost, gitopsStateProjectReposKey)
	if err != nil {
		return nil, err
	}
	var out []writeTokenEntry
	for i, entry := range entries {
		if entry.Type != agentv1alpha1.GitProviderGitHub {
			continue
		}
		one, err := json.Marshal([]agentv1alpha1.ManagedRepoEntry{entry})
		if err != nil {
			return nil, err
		}
		anyOrg, unreadable, err := minterBareRepos(logr.Discard(), string(one), "", agentv1alpha1.DefaultGitHubHost, gitopsStateManagedReposKey)
		if err != nil {
			return nil, err
		}
		if len(unreadable) > 0 {
			continue
		}
		found := writeTokenEntry{name: fmt.Sprintf(writeTokenEntryNameFormat, gitopsStateManagedReposKey, positions[i])}
		// synced is the name under which the sync has this entry, "" when it
		// gives the entry no policy.
		synced := ""
		switch {
		case len(anyOrg) == 0:
			found.cause = writeTokenCauseBaseTemplateName
		case primaryOrg == "":
			synced = anyOrg[0]
		default:
			inPrimary, _, err := minterBareRepos(logr.Discard(), string(one), primaryOrg, agentv1alpha1.DefaultGitHubHost, gitopsStateManagedReposKey)
			if err != nil {
				return nil, err
			}
			if len(inPrimary) == 0 {
				found.cause = fmt.Sprintf(writeTokenCauseOtherOrganization, primaryOrg)
			} else {
				synced = inPrimary[0]
			}
		}
		if synced != "" && containsFold(projects, synced) {
			continue
		}
		out = append(out, found)
	}
	return out, nil
}

// containsFold reports whether names holds name in any letter case: GitHub's
// names are case-insensitive.
func containsFold(names []string, name string) bool {
	for _, n := range names {
		if strings.EqualFold(n, name) {
			return true
		}
	}
	return false
}

// writeTokenUnavailableStatus is the condition for this pass. It is not known
// where the pass cannot read a ConfigMap, and in the three states in which
// the policy sync stops and leaves the policies as they were: one of the
// three repository lists does not parse, the git integration does not
// resolve, or validation refuses what the organisation is read from
// (minterPrimaryOrg). A validation error that does not stop the sync does
// not stop this either. An install whose GitHub host is a GitHub Enterprise
// Server gets no condition: the design leaves that host out.
func (r *PlatformAgentReconciler) writeTokenUnavailableStatus(ctx context.Context, agent *agentv1alpha1.PlatformAgent) writeTokenUnavailable {
	absent := writeTokenUnavailable{known: true}
	if minterGitHubHost(agent) != agentv1alpha1.DefaultGitHubHost {
		return absent
	}
	primaryOrg, skip := minterPrimaryOrg(agent)
	if skip != "" {
		return writeTokenUnavailable{}
	}
	lists := &corev1.ConfigMap{}
	listsName := agent.Name + gitopsStateConfigMapSuffix
	if err := r.Get(ctx, client.ObjectKey{Name: listsName, Namespace: agent.Namespace}, lists); err != nil {
		if errors.IsNotFound(err) {
			return absent
		}
		return writeTokenUnavailable{}
	}
	entries, err := writeTokenEntries(lists.Data[gitopsStateManagedReposKey], lists.Data[gitopsStateContextReposKey], lists.Data[gitopsStateProjectReposKey], primaryOrg)
	if err != nil {
		return writeTokenUnavailable{}
	}
	if len(entries) == 0 {
		return absent
	}
	minterCM := &corev1.ConfigMap{}
	installed := true
	if err := r.Get(ctx, client.ObjectKey{Name: minterConfigMapName, Namespace: agent.Namespace}, minterCM); err != nil {
		if !errors.IsNotFound(err) {
			return writeTokenUnavailable{}
		}
		installed = false
	}
	if !installed || strings.TrimSpace(minterCM.Data[minterBaseTemplateKey]) == "" {
		return writeTokenUnavailable{known: true, reason: writeTokenReasonMinterNotInstalled, message: writeTokenMinterNotInstalledMessage(listsName, len(entries))}
	}
	var withoutPolicy []writeTokenEntry
	for _, entry := range entries {
		if entry.cause != "" {
			withoutPolicy = append(withoutPolicy, entry)
		}
	}
	if len(withoutPolicy) == 0 {
		return absent
	}
	return writeTokenUnavailable{known: true, reason: writeTokenReasonRepositoryWithoutPolicy, message: writeTokenWithoutPolicyMessage(listsName, withoutPolicy)}
}

// writeTokenMinterNotInstalledMessage says what the operator read: it read
// the ConfigMap and no pod, so a minter that runs with a ConfigMap of another
// name reads as not installed.
func writeTokenMinterNotInstalledMessage(listsName string, entries int) string {
	return fmt.Sprintf(minterNotInstalledEntriesFormat,
		minterConfigMapName, minterBaseTemplateKey, entries, plural(entries, writeTokenEntryWord, writeTokenEntriesWord), gitopsStateManagedReposKey, listsName, writeTokenMinterPage, writeTokenNextPass)
}

// writeTokenWithoutPolicyMessage names at most minterHeldEntriesShown entries,
// each with its cause, and then a count, as minterHeldMessage does.
func writeTokenWithoutPolicyMessage(listsName string, entries []writeTokenEntry) string {
	shown := make([]string, 0, minterHeldEntriesShown)
	for _, entry := range entries[:min(len(entries), minterHeldEntriesShown)] {
		shown = append(shown, fmt.Sprintf(writeTokenEntryCauseFormat, entry.name, entry.cause))
	}
	named := strings.Join(shown, hostPathDroppedEntrySeparator)
	if extra := len(entries) - minterHeldEntriesShown; extra > 0 {
		named += fmt.Sprintf(writeTokenMoreFormat, extra)
	}
	return fmt.Sprintf(entryWithoutMinterPolicyFormat,
		len(entries), plural(len(entries), writeTokenEntryWord, writeTokenEntriesWord), gitopsStateManagedReposKey, listsName, plural(len(entries), writeTokenGetsWord, writeTokenGetWord), named, writeTokenMinterPage)
}

// plural is one for a count of 1 and many otherwise.
func plural(count int, one, many string) string {
	if count == 1 {
		return one
	}
	return many
}

// writeTokenUnavailableConditionCurrent reports whether the condition already
// says what this pass knows. An unknown state counts as current, because the
// writer leaves the condition alone.
func writeTokenUnavailableConditionCurrent(agent *agentv1alpha1.PlatformAgent, state writeTokenUnavailable) bool {
	if !state.known {
		return true
	}
	existing := meta.FindStatusCondition(agent.Status.Conditions, writeTokenUnavailableConditionType)
	if state.reason == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == state.reason && existing.Message == state.message
}

// setWriteTokenUnavailableCondition writes the condition, removes it when the
// state has no reason, and leaves it alone when the state is unknown. The
// caller does the API write.
func setWriteTokenUnavailableCondition(agent *agentv1alpha1.PlatformAgent, state writeTokenUnavailable, now metav1.Time) {
	if !state.known {
		return
	}
	if state.reason == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, writeTokenUnavailableConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               writeTokenUnavailableConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             state.reason,
		Message:            state.message,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}
