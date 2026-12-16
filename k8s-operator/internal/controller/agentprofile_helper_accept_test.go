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
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The helper profiles, helpers and helpers-cluster, take scheduled work only
// as scripts. spec.scheduledChildren Accept takes a scheduled run's children
// without the tier name the CRD's scriptsOnly rule reads, so the operator
// refuses a helper profile that sets it without scriptsOnly.
func TestAHelperProfileThatAcceptsScheduledChildrenNeedsScriptsOnly(t *testing.T) {
	agent := a2aTestAgent()
	const words = "a helper profile takes scheduled work only as scripts"
	accept, refuse := agentv1alpha1.AgentProfileScheduledChildrenAccept, agentv1alpha1.AgentProfileScheduledChildrenRefuse
	for _, c := range []struct {
		name, profile, value string
		scriptsOnly          bool
		refused              bool
	}{
		{"helpers with Accept", "helpers", accept, false, true},
		{"helpers-cluster with Accept", "helpers-cluster", accept, false, true},
		{"helpers-cluster with Accept and scriptsOnly", "helpers-cluster", accept, true, false},
		{"helpers with Refuse", "helpers", refuse, false, false},
		{"helpers with the field unset", "helpers", "", false, false},
		{"control: another profile with Accept", "cluster", accept, false, false},
		{"control: a name that only starts with helpers", "helpers-clusters", accept, false, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			p := testAgentProfile("test-ns", c.profile, func(p *agentv1alpha1.AgentProfile) {
				p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead}
				p.Spec.ScheduledChildren = c.value
				p.Spec.ScriptsOnly = c.scriptsOnly
			})
			n := *narrowedCopy(&p, decideTiers(&p, catalogWith(nil), nil))
			r := resolveAgentProfileIdentities(agent, []agentv1alpha1.AgentProfile{n})[c.profile]
			if !c.refused {
				if r.refused != nil {
					t.Fatalf("refused: %v; want it rendered", r.refused)
				}
				return
			}
			if r.refused == nil || r.reason != reasonAgentProfileInvalid || !strings.Contains(r.refused.Error(), words) {
				t.Fatalf("refused with %s: %v; want %s with %q", r.reason, r.refused, reasonAgentProfileInvalid, words)
			}
			if len(r.identities) != 0 {
				t.Fatalf("a refused profile has the identities %+v", r.identities)
			}
		})
	}
}
