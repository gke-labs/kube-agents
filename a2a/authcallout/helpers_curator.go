/*
Copyright 2026 The Kubernetes Authors.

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

package authcallout

import (
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The decision-memory curator's bus subjects, for the helpers profile's
// scripts (#9951): the memory sweeps that move off the Hermes
// github-repo-watcher job query the curator and publish outcomes to it. The
// operator names the same subjects for the agent's own identity
// (platformagent_a2a_identities.go a2aMemoryQuerySubject,
// a2aCuratorOutcomesSubject, a2aMemoryReplyAgentSubjects); a test holds them
// equal.
const (
	// helpersCuratorProfile is the one profile whose pods get the curator
	// subjects: the profile the operator renders for helper scripts.
	helpersCuratorProfile = "helpers"
	// helpersCuratorTier is the one tier of it that gets them: the tier a
	// helper schedule's script runs on (the chart's only allowedTiers entry).
	helpersCuratorTier = "unattended"
	// curatorIdentityUser is the curator's own bus user, which the operator
	// writes into the map only while it renders the curator (a2aCuratorUser,
	// under a2aCuratorEnabled). Its presence is the grant's condition.
	curatorIdentityUser = "curator"

	curatorQuerySubject    = "a2a.memory.query"
	curatorOutcomesSubject = "a2a.topics.agent.platform.curator-outcomes"
	// curatorReplyPrefix plus the pod's own name and ".>" is the only reply
	// subscription: the curator answers on a2a.memory.reply.<caller>.<nonce>.
	curatorReplyPrefix = "a2a.memory.reply."
)

// helpersCuratorGrants is what a helpers-profile pod connection on its
// unattended tier gets beyond profileGrants: the curator's query and outcome subjects to publish on, and
// replies on its own prefix only. Nothing for any other profile, nothing
// while the served map holds no curator identity (the operator renders the
// curator, and so writes that identity, only when the curator is on), and
// nothing when the pod name isn't one subject token, so the reply prefix can
// never cover another pod's replies ("a" would otherwise match "a.b"'s).
// Brian's decision on #9951 (I-879).
func helpersCuratorGrants(m *IdentityMap, profile, tier, pod string) (Grants, bool) {
	if profile != helpersCuratorProfile || tier != helpersCuratorTier || !lib.ValidSubjectToken(pod) || !mapServesCurator(m) {
		return Grants{}, false
	}
	return Grants{
		Publish:   []string{curatorQuerySubject, curatorOutcomesSubject},
		Subscribe: []string{curatorReplyPrefix + pod + ".>"},
	}, true
}

// mapServesCurator reports whether m holds the curator's own identity: a
// plain entry (not narrowed on a pod or a profile) whose user is the
// curator's. A narrowed entry is named for what it narrows on, never
// "curator", but it is excluded anyway.
func mapServesCurator(m *IdentityMap) bool {
	if m == nil {
		return false
	}
	for _, id := range m.Identities {
		if id.User == curatorIdentityUser && id.Narrowing == "" {
			return true
		}
	}
	return false
}
