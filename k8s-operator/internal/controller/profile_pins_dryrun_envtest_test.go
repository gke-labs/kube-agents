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
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	pinDryRunActivation = 30 * time.Second
	pinDryRunPoll       = 250 * time.Millisecond
	pinDryRunLabel      = "kubeagents.x-k8s.io/pin-dry-run-probe"
)

// TestAnEmptyDryRunPatchOfAProfileIsHeldToItsPinEnvtest: in a real API
// server, a server-side dry-run of the empty merge patch {} on an AgentProfile
// goes through the admission policy that pins it. Each profile is changed to
// a shape its policy refuses while the policy is absent; once the policy and
// binding are back, the empty patch is refused, as is a patch that changes a
// label. With the profile in its pinned shape the empty patch is admitted.
func TestAnEmptyDryRunPatchOfAProfileIsHeldToItsPinEnvtest(t *testing.T) {
	pinRepositories(t)
	harness, persona := helpersPolicyRepositories(t, helpersPinPolicyFile)
	fleetAudit := chartFleetAuditProfile(t, fleetAuditPinProfile)
	cases := []struct {
		name, policyFile string
		pin              profilePin
		pinned           *agentv1alpha1.AgentProfile
		loosen           func(*agentv1alpha1.AgentProfile)
	}{
		{
			name:       "helpers, sa-role-watch repointed",
			policyFile: helpersPinPolicyFile,
			pin:        helpersProfilePin,
			pinned:     pinnedHelpersProfile(helpersProfileName, harness+":1.2.3", persona+":1.2.3", saRoleWatchAt(helpersSaRoleWatchPath)),
			loosen: func(p *agentv1alpha1.AgentProfile) {
				p.Spec.Scripts = []agentv1alpha1.AgentProfileScript{saRoleWatchAt("/opt/kube-agents/scripts/fleet-audit/collect.py")}
			},
		},
		{
			name:       "fleet-audit, a tool added",
			policyFile: fleetAuditPinPolicyFile,
			pin:        fleetAuditProfilePin,
			pinned:     fleetAudit,
			loosen: func(p *agentv1alpha1.AgentProfile) {
				p.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "py", Image: "registry.example/tools:1"}}
			},
		},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			cfg, scheme := startEnvtestConfig(t)
			admin, err := client.New(cfg, client.Options{Scheme: scheme})
			if err != nil {
				t.Fatal(err)
			}
			ctx := context.Background()
			mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: pinTestNS}})
			mustCreate(ctx, t, admin, c.pinned.DeepCopy())
			key := types.NamespacedName{Namespace: c.pinned.Namespace, Name: c.pinned.Name}

			// The policy absent: the profile is changed to the loosened shape.
			var live agentv1alpha1.AgentProfile
			if err := admin.Get(ctx, key, &live); err != nil {
				t.Fatal(err)
			}
			c.loosen(&live)
			if err := admin.Update(ctx, &live); err != nil {
				t.Fatalf("loosen the profile with no policy: %v", err)
			}

			// The policy and binding back. A dry-run that changes a label shows
			// the policy is loaded; the empty patch must then be refused too.
			applyAdmissionPolicyFile(ctx, t, admin, c.policyFile)
			labelPatch := []byte(`{"metadata":{"labels":{"` + pinDryRunLabel + `":"1"}}}`)
			deadline := time.Now().Add(pinDryRunActivation)
			for {
				err := pinDryRunPatch(ctx, admin, key, labelPatch)
				if apierrors.IsForbidden(err) || apierrors.IsInvalid(err) {
					break
				}
				if time.Now().After(deadline) {
					t.Fatalf("the policy did not refuse a label change of the loosened profile within %s (last: %v)", pinDryRunActivation, err)
				}
				time.Sleep(pinDryRunPoll)
			}
			if err := admin.Get(ctx, key, &live); err != nil {
				t.Fatal(err)
			}
			err = pinDryRunPatch(ctx, admin, key, profilePinDryRunPatch(live.ResourceVersion))
			if !apierrors.IsForbidden(err) && !apierrors.IsInvalid(err) {
				t.Fatalf("the empty dry-run patch of the loosened profile: %v, want a refusal from the policy", err)
			}
			t.Logf("the empty dry-run patch of the loosened profile: %v", err)
			// The pin check reads it so; for fleet-audit the dry-run is the
			// only check that sees the added tool.
			checker := profilePinChecker{policies: admin, profiles: admin}
			if read := checker.read(ctx, pinTestNS, c.pin); read.inForce() || (c.pin.profile == fleetAuditProfileName && !strings.Contains(read.notInForce, "is refused")) {
				t.Errorf("the pin check of the loosened profile: %+v, want not in force (for fleet-audit, the dry-run refused)", read)
			}

			// Restored to the pinned shape (the policy admits that), the empty
			// patch is admitted.
			if err := admin.Get(ctx, key, &live); err != nil {
				t.Fatal(err)
			}
			stale := live.DeepCopy()
			live.Spec = c.pinned.Spec
			if err := admin.Update(ctx, &live); err != nil {
				t.Fatalf("restore the pinned shape: %v", err)
			}
			if err := pinDryRunPatch(ctx, admin, key, profilePinDryRunPatch(live.ResourceVersion)); err != nil {
				t.Fatalf("the empty dry-run patch of the pinned profile: %v", err)
			}
			// The dry-run carries the resourceVersion the check read: a
			// profile changed since then is refused with a conflict, so what
			// the check read is never taken for what is stored.
			if err := pinDryRunPatch(ctx, admin, key, profilePinDryRunPatch(stale.ResourceVersion)); !apierrors.IsConflict(err) {
				t.Errorf("the dry-run patch at the resourceVersion read before the change: %v, want a conflict", err)
			}
			if why, stale := checker.dryRunRefused(ctx, stale); why != fmt.Sprintf(profilePinDryRunStale, c.pin.profile) || !stale {
				t.Errorf("the pin check's dry-run of the profile as read before the change: %q (stale %v), want %q, stale", why, stale, fmt.Sprintf(profilePinDryRunStale, c.pin.profile))
			}
			if read := checker.read(ctx, pinTestNS, c.pin); !read.inForce() {
				t.Errorf("the pin check of the pinned profile: %+v, want in force", read)
			}
		})
	}
}

// pinDryRunPatch sends a server-side dry-run merge patch of the AgentProfile.
func pinDryRunPatch(ctx context.Context, c client.Client, key types.NamespacedName, patch []byte) error {
	p := &agentv1alpha1.AgentProfile{ObjectMeta: metav1.ObjectMeta{Namespace: key.Namespace, Name: key.Name}}
	return c.Patch(ctx, p, client.RawPatch(types.MergePatchType, patch), client.DryRunAll)
}
