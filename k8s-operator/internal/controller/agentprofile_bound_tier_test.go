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

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// A profile with spec.targetShape (the mark of a bound profile,
// docs/designs/profile-namespace-bound.md, "The profile and the binding")
// takes no tier of the unattended mode. The CRD refuses the tier name
// unattended for such a profile. It reads the name only, so the operator
// refuses a Tier of that mode under another name, and the built-in name that
// an edited CRD admitted.

// boundTierRefusalWords are in the refusal of a marked profile with a tier of
// the unattended mode, so a refusal for another reason fails its case.
const boundTierRefusalWords = "a profile with spec.targetShape takes no unattended-mode tier"

// boundTierCatalog has the built-in tiers and three Tier resources: nightly
// and weekly, of the unattended mode, and oncall, of the interactive mode.
func boundTierCatalog() tierCatalog {
	return catalogWith(map[string]string{"nightly": tierModeUnattended, "weekly": tierModeUnattended, "oncall": tierModeInteractive})
}

// narrowedProfile is a profile as the renderers get it: narrowed to the tiers
// that render, with their modes.
func narrowedProfile(name string, marked bool, tiers ...string) agentv1alpha1.AgentProfile {
	p := testAgentProfile("test-ns", name, func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = tiers
		if marked {
			p.Spec.TargetShape = agentv1alpha1.AgentProfileTargetShapeNamespace
		}
	})
	return *narrowedCopy(&p, decideTiers(&p, boundTierCatalog(), nil))
}

// Each case is one profile. The refusal must name spec.targetShape and the
// tier, with the reason InvalidProfile. The controls: the same tiers with no
// mark render as before, and a marked profile with a Tier of the interactive
// mode renders.
func TestABoundProfileWithAnUnattendedModeTierIsRefused(t *testing.T) {
	agent := a2aTestAgent()
	for _, c := range []struct {
		name    string
		marked  bool
		tiers   []string
		refused string // the tier that the refusal names, "" for a profile that renders
	}{
		{"a Tier of the unattended mode under another name", true, []string{"read", "nightly"}, "nightly"},
		{"that Tier alone", true, []string{"nightly"}, "nightly"},
		{"the built-in name, as an edited CRD admits it", true, []string{"read", "unattended"}, "unattended"},
		// Two tiers of the unattended mode conflict, and neither renders
		// (decideTiers). The profile lists them, so it is refused all the same.
		{"two Tiers of the unattended mode, which conflict", true, []string{"read", "nightly", "weekly"}, "nightly"},
		{"the built-in name beside a Tier of the unattended mode", true, []string{"read", "unattended", "nightly"}, "unattended"},
		{"a Tier of the interactive mode", true, []string{"read", "oncall"}, ""},
		{"the read tier alone", true, []string{"read"}, ""},
		{"control: no mark, a Tier of the unattended mode", false, []string{"read", "nightly"}, ""},
		{"control: no mark, the built-in name", false, []string{"read", "unattended"}, ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			p := narrowedProfile("tse", c.marked, c.tiers...)
			r := resolveAgentProfileIdentities(agent, []agentv1alpha1.AgentProfile{p})["tse"]
			if c.refused == "" {
				if r.refused != nil {
					t.Fatalf("refused: %v; want it rendered", r.refused)
				}
				if len(r.identities) != len(c.tiers) {
					t.Fatalf("identities %+v, want one for each of %v", r.identities, c.tiers)
				}
				return
			}
			if r.refused == nil {
				t.Fatalf("rendered with the identities %+v; want the profile refused", r.identities)
			}
			if r.reason != reasonAgentProfileInvalid || !strings.Contains(r.refused.Error(), boundTierRefusalWords) || !strings.Contains(r.refused.Error(), `"`+c.refused+`"`) {
				t.Fatalf("refused with %s: %v; want %s with %q and the tier %q", r.reason, r.refused, reasonAgentProfileInvalid, boundTierRefusalWords, c.refused)
			}
			if len(r.identities) != 0 {
				t.Fatalf("a refused profile has the identities %+v", r.identities)
			}
		})
	}
}

// The profile is refused whole: the dispatch config has no entry for it, so
// the dispatcher starts no task of it at any tier. The same profile with no
// mark keeps its entry with its unattended-mode tier.
func TestARefusedBoundProfileHasNoDispatchEntry(t *testing.T) {
	agent := a2aTestAgent()
	marked := narrowedProfile("bound", true, "read", "nightly")
	plain := narrowedProfile("plain", false, "read", "nightly")
	cfg, err := desiredDispatchConfig(agent, []agentv1alpha1.AgentProfile{marked, plain})
	if err != nil {
		t.Fatal(err)
	}
	unattendedTier := map[string]string{}
	for _, p := range cfg.Profiles {
		unattendedTier[p.Name] = p.UnattendedTier
	}
	if _, ok := unattendedTier["bound"]; ok {
		t.Errorf("the dispatch config has an entry for the refused profile: %+v", cfg.Profiles)
	}
	if got, ok := unattendedTier["plain"]; !ok || got != "nightly" {
		t.Errorf("control: the profile with no mark has the entry %q (there: %v), want its unattended-mode tier nightly", got, ok)
	}
}

// The AgentProfile controller writes the refusal to the status and makes no
// ServiceAccount for the profile. The same profile with no mark renders.
func TestTheControllerRefusesABoundProfileWithAnUnattendedModeTier(t *testing.T) {
	withOperatorBusPrincipal(t)
	agent := a2aTestAgent()
	nightly := &agentv1alpha1.Tier{ObjectMeta: metav1.ObjectMeta{Name: "nightly", Namespace: agent.Namespace}, Spec: agentv1alpha1.TierSpec{Mode: tierModeUnattended}}
	bound := testAgentProfile(agent.Namespace, "bound", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = []string{"read", "nightly"}
		p.Spec.TargetShape = agentv1alpha1.AgentProfileTargetShapeNamespace
	})
	plain := testAgentProfile(agent.Namespace, "plain", func(p *agentv1alpha1.AgentProfile) { p.Spec.AllowedTiers = []string{"read", "nightly"} })
	h := newProfileHarness(t, agent, nightly, &bound, &plain)

	h.reconcile(agent.Namespace, "bound")
	got := h.profile(agent.Namespace, "bound")
	c := condition(got, agentv1alpha1.AgentProfileConditionIdentityReady)
	if c.Status != metav1.ConditionFalse || c.Reason != reasonAgentProfileInvalid || !strings.Contains(c.Message, boundTierRefusalWords) || !strings.Contains(c.Message, `"nightly"`) {
		t.Errorf("IdentityReady = %s/%s: %s; want False/%s with %q and the tier", c.Status, c.Reason, c.Message, reasonAgentProfileInvalid, boundTierRefusalWords)
	}
	for _, tier := range []string{"read", "nightly"} {
		if sa, ok := h.serviceAccount(profileNamespaceName(agent), agentProfileServiceAccountName(got, tier)); ok {
			t.Errorf("the refused profile has the ServiceAccount %s for the tier %s", sa.Name, tier)
		}
	}
	if len(h.dir.publishes) != 0 {
		t.Errorf("the refused profile has a card: %v", h.dir.publishes)
	}

	h.reconcile(agent.Namespace, "plain")
	if c := condition(h.profile(agent.Namespace, "plain"), agentv1alpha1.AgentProfileConditionIdentityReady); c.Status != metav1.ConditionTrue {
		t.Errorf("control: the profile with no mark has IdentityReady = %s/%s: %s; want True", c.Status, c.Reason, c.Message)
	}
}

// Two listed tiers of the unattended mode conflict, and neither renders. The
// controller refuses a marked profile that lists them all the same, in each
// pass, also when it lists no other tier. The same list with no mark renders
// at its other tier, with the conflict in TiersRendered.
func TestTheControllerRefusesABoundProfileWithTwoUnattendedModeTiers(t *testing.T) {
	withOperatorBusPrincipal(t)
	agent := a2aTestAgent()
	tier := func(name string) *agentv1alpha1.Tier {
		return &agentv1alpha1.Tier{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace}, Spec: agentv1alpha1.TierSpec{Mode: tierModeUnattended}}
	}
	profile := func(name string, marked bool, tiers ...string) *agentv1alpha1.AgentProfile {
		p := testAgentProfile(agent.Namespace, name, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.AllowedTiers = tiers
			if marked {
				p.Spec.TargetShape = agentv1alpha1.AgentProfileTargetShapeNamespace
			}
		})
		return &p
	}
	h := newProfileHarness(t, agent, tier("nightly"), tier("weekly"),
		profile("bound", true, "read", "nightly", "weekly"), profile("only", true, "nightly", "weekly"), profile("plain", false, "read", "nightly", "weekly"))

	for _, name := range []string{"bound", "bound", "only"} {
		h.reconcile(agent.Namespace, name)
		got := h.profile(agent.Namespace, name)
		c := condition(got, agentv1alpha1.AgentProfileConditionIdentityReady)
		if c.Status != metav1.ConditionFalse || c.Reason != reasonAgentProfileInvalid || !strings.Contains(c.Message, boundTierRefusalWords) || !strings.Contains(c.Message, `"nightly"`) {
			t.Errorf("%s: IdentityReady = %s/%s: %s; want False/%s with %q and the tier", name, c.Status, c.Reason, c.Message, reasonAgentProfileInvalid, boundTierRefusalWords)
		}
		if sa, ok := h.serviceAccount(profileNamespaceName(agent), agentProfileServiceAccountName(got, "read")); ok {
			t.Errorf("%s: the refused profile has the ServiceAccount %s", name, sa.Name)
		}
	}
	if len(h.dir.publishes) != 0 {
		t.Errorf("a refused profile has a card: %v", h.dir.publishes)
	}

	h.reconcile(agent.Namespace, "plain")
	plain := h.profile(agent.Namespace, "plain")
	if c := condition(plain, agentv1alpha1.AgentProfileConditionIdentityReady); c.Status != metav1.ConditionTrue {
		t.Errorf("control: the profile with no mark has IdentityReady = %s/%s: %s; want True", c.Status, c.Reason, c.Message)
	}
	if c := condition(plain, agentv1alpha1.AgentProfileConditionTiersRendered); c.Status != metav1.ConditionFalse || c.Reason != reasonTierModeConflict {
		t.Errorf("control: the profile with no mark has TiersRendered = %s/%s: %s; want False/%s", c.Status, c.Reason, c.Message, reasonTierModeConflict)
	}
}
