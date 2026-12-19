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
// as scripts. The CRD holds the built-in tier name unattended to scriptsOnly;
// the gateway hands a scheduled run's children to a profile listing any tier
// of the unattended mode (#9769), or setting spec.scheduledChildren Accept
// (#9485), so the operator refuses a helper profile without scriptsOnly that
// lists a Tier of that mode under another name or sets Accept.

const helperTierRefusalWords = "a helper profile takes scheduled work only as scripts"

func TestAHelperProfileWithACustomUnattendedModeTierNeedsScriptsOnly(t *testing.T) {
	agent := a2aTestAgent()
	for _, c := range []struct {
		name        string
		profile     string
		scriptsOnly bool
		tiers       []string
		refused     string // the tier the refusal names, "" for a profile that renders
	}{
		{"helpers with a Tier of the unattended mode", "helpers", false, []string{"read", "nightly"}, "nightly"},
		{"helpers-cluster with that Tier", "helpers-cluster", false, []string{"read", "nightly"}, "nightly"},
		{"that Tier alone", "helpers", false, []string{"nightly"}, "nightly"},
		// Two conflict and neither renders; the profile lists them all the same.
		{"two Tiers of the unattended mode", "helpers", false, []string{"read", "nightly", "weekly"}, "nightly"},
		{"with scriptsOnly", "helpers", true, []string{"read", "nightly"}, ""},
		// The CRD and its ratchet hold the built-in name: a helper profile an
		// earlier chart rendered with unattended and no scriptsOnly stays served.
		{"an older chart's helpers profile: the built-in name, no scriptsOnly", "helpers", false, []string{"read", "unattended"}, ""},
		// Before scriptsOnly, the chart rendered the helper profile with
		// unattended alone.
		{"an older chart's helpers profile: unattended alone, no scriptsOnly", "helpers", false, []string{"unattended"}, ""},
		{"a Tier of the interactive mode", "helpers", false, []string{"read", "oncall"}, ""},
		{"control: another profile with that Tier", "cluster", false, []string{"read", "nightly"}, ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			p := testAgentProfile("test-ns", c.profile, func(p *agentv1alpha1.AgentProfile) {
				p.Spec.AllowedTiers = c.tiers
				p.Spec.ScriptsOnly = c.scriptsOnly
			})
			n := *narrowedCopy(&p, decideTiers(&p, boundTierCatalog(), nil))
			r := resolveAgentProfileIdentities(agent, []agentv1alpha1.AgentProfile{n})[c.profile]
			if c.refused == "" {
				if r.refused != nil {
					t.Fatalf("refused: %v; want it rendered", r.refused)
				}
				if len(r.identities) == 0 {
					t.Fatalf("rendered with no identities; want the profile served")
				}
				return
			}
			if r.refused == nil {
				t.Fatalf("rendered with the identities %+v; want the profile refused", r.identities)
			}
			if r.reason != reasonAgentProfileInvalid || !strings.Contains(r.refused.Error(), helperTierRefusalWords) || !strings.Contains(r.refused.Error(), `"`+c.refused+`"`) {
				t.Fatalf("refused with %s: %v; want %s with %q and the tier %q", r.reason, r.refused, reasonAgentProfileInvalid, helperTierRefusalWords, c.refused)
			}
			if len(r.identities) != 0 {
				t.Fatalf("a refused profile has the identities %+v", r.identities)
			}
		})
	}
}

// spec.scheduledChildren Accept (#9485) takes a scheduled run's children with
// no unattended tier at all, past the CRD's scriptsOnly rule, so the same
// refusal holds a helper profile that sets it without scriptsOnly.
func TestAHelperProfileThatAcceptsScheduledChildrenNeedsScriptsOnly(t *testing.T) {
	agent := a2aTestAgent()
	accept, refuse := agentv1alpha1.AgentProfileScheduledChildrenAccept, agentv1alpha1.AgentProfileScheduledChildrenRefuse
	for _, c := range []struct {
		name, profile, value string
		scriptsOnly          bool
		tiers                []string
		refused              bool
	}{
		{"helpers with Accept", "helpers", accept, false, []string{"read"}, true},
		{"helpers-cluster with Accept", "helpers-cluster", accept, false, []string{"read"}, true},
		{"an older chart's helpers profile, with Accept added", "helpers", accept, false, []string{"read", "unattended"}, true},
		{"helpers-cluster with Accept and scriptsOnly", "helpers-cluster", accept, true, []string{"read"}, false},
		{"helpers with Refuse", "helpers", refuse, false, []string{"read"}, false},
		{"an older chart's helpers profile, the field unset", "helpers", "", false, []string{"read", "unattended"}, false},
		{"control: another profile with Accept", "cluster", accept, false, []string{"read"}, false},
		{"control: a name that only starts with helpers", "helpers-clusters", accept, false, []string{"read"}, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			p := testAgentProfile("test-ns", c.profile, func(p *agentv1alpha1.AgentProfile) {
				p.Spec.AllowedTiers = c.tiers
				p.Spec.ScheduledChildren = c.value
				p.Spec.ScriptsOnly = c.scriptsOnly
			})
			n := *narrowedCopy(&p, decideTiers(&p, boundTierCatalog(), nil))
			r := resolveAgentProfileIdentities(agent, []agentv1alpha1.AgentProfile{n})[c.profile]
			if !c.refused {
				if r.refused != nil {
					t.Fatalf("refused: %v; want it rendered", r.refused)
				}
				if len(r.identities) == 0 {
					t.Fatalf("rendered with no identities; want the profile served")
				}
				return
			}
			if r.refused == nil || r.reason != reasonAgentProfileInvalid || !strings.Contains(r.refused.Error(), helperTierRefusalWords) || !strings.Contains(r.refused.Error(), "spec.scheduledChildren is Accept") {
				t.Fatalf("refused with %s: %v; want %s with %q naming spec.scheduledChildren", r.reason, r.refused, reasonAgentProfileInvalid, helperTierRefusalWords)
			}
			if len(r.identities) != 0 {
				t.Fatalf("a refused profile has the identities %+v", r.identities)
			}
		})
	}
}
