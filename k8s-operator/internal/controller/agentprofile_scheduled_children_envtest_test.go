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
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// spec.scheduledChildren (#9485) takes Accept or Refuse. A scheduled run's
// child runs at read, so Accept needs read in allowedTiers (absent
// allowedTiers is read), or it would be a setting with no effect. Refuse
// needs nothing: it only narrows.
func TestTheAgentProfileCRDHoldsScheduledChildren(t *testing.T) {
	c, _ := startEnvtest(t)
	ctx := context.Background()
	const ns = "agentprofile-scheduled-children"
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}}); err != nil {
		t.Fatal(err)
	}
	const needsRead = "spec.scheduledChildren Accept needs read in spec.allowedTiers"
	read, unattended := agentv1alpha1.AgentProfileTierRead, agentv1alpha1.AgentProfileTierUnattended
	for _, tc := range []struct {
		name    string
		value   string
		tiers   []string
		refused string // words of the refusal, "" when admitted
	}{
		{"Accept with read", agentv1alpha1.AgentProfileScheduledChildrenAccept, []string{read}, ""},
		{"Accept with allowedTiers absent, which is read", agentv1alpha1.AgentProfileScheduledChildrenAccept, nil, ""},
		{"Accept with read and unattended", agentv1alpha1.AgentProfileScheduledChildrenAccept, []string{read, unattended}, ""},
		{"Accept without read", agentv1alpha1.AgentProfileScheduledChildrenAccept, []string{unattended}, needsRead},
		{"Refuse without read", agentv1alpha1.AgentProfileScheduledChildrenRefuse, []string{unattended}, ""},
		{"Refuse with read and unattended", agentv1alpha1.AgentProfileScheduledChildrenRefuse, []string{read, unattended}, ""},
		{"a value outside the enum", "Script", []string{read}, "Unsupported value"},
		{"Accept in lower case", "accept", []string{read}, "Unsupported value"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := testAgentProfile(ns, "kids", func(p *agentv1alpha1.AgentProfile) {
				p.Spec.AllowedTiers = tc.tiers
				p.Spec.ScheduledChildren = tc.value
			})
			p.ResourceVersion, p.Generation, p.UID = "", 0, ""
			err := c.Create(ctx, &p)
			if err == nil {
				defer func() {
					if derr := c.Delete(ctx, &p); derr != nil {
						t.Errorf("delete: %v", derr)
					}
				}()
			}
			if tc.refused == "" {
				if err != nil {
					t.Fatalf("create: %v", err)
				}
				return
			}
			if err == nil || !strings.Contains(err.Error(), tc.refused) {
				t.Fatalf("create = %v, want refused with %q", err, tc.refused)
			}
		})
	}
}
