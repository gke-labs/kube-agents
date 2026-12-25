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

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// TestEachHeldPartOfAPinPolicyIsHeldEnvtest stores each pin's rendered
// policy in a real API server and changes it one part at a time: each
// variable and each validation removed, each variable loosened, and a
// repository variable declared a second time at the end. Each change the API
// server stores reads as not in force, for the reason given; a variable
// removed is refused by the API server, as every validation that names it no
// longer compiles. The policy as rendered reads in force before and after
// each change.
func TestEachHeldPartOfAPinPolicyIsHeldEnvtest(t *testing.T) {
	pinRepositories(t)
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: pinTestNS}})
	fleetAudit := chartFleetAuditProfile(t, fleetAuditPinProfile)
	fleetAudit.Namespace = pinTestNS
	for _, c := range []struct {
		pin        profilePin
		policyFile string
		profile    *agentv1alpha1.AgentProfile
	}{
		{helpersProfilePin, helpersPinPolicyFile, pinnedHelpersProfileFor(t)},
		{fleetAuditProfilePin, fleetAuditPinPolicyFile, fleetAudit},
	} {
		t.Run(c.pin.profile, func(t *testing.T) {
			mustCreate(ctx, t, admin, c.profile.DeepCopy())
			applyAdmissionPolicyFile(ctx, t, admin, c.policyFile)
			checker := profilePinChecker{policies: admin, profiles: admin}
			key := types.NamespacedName{Name: c.pin.policy}
			var rendered admissionregistrationv1.ValidatingAdmissionPolicy
			if err := admin.Get(ctx, key, &rendered); err != nil {
				t.Fatal(err)
			}
			// The API server's admission takes up a stored policy a moment
			// after the write, and the dry-run runs what it has taken up, so
			// the rendered policy is waited for.
			inForce := func(t *testing.T, when string) {
				t.Helper()
				pinEventually(t, when+": the policy as rendered reads in force", func() (bool, string) {
					read := checker.read(ctx, pinTestNS, c.pin)
					return read.inForce(), read.notInForce
				})
			}
			inForce(t, "before the changes")
			cases := append(heldPartPinCases(c.pin), pinCase{
				name: "a repository variable declared again at the end",
				policy: func(p *admissionregistrationv1.ValidatingAdmissionPolicy) bool {
					p.Spec.Variables = append(p.Spec.Variables, admissionregistrationv1.Variable{Name: profilePinHarnessRepositoryName, Expression: `"registry.example/elsewhere"`})
					return true
				},
				why: "it declares the variable harnessRepository more than once",
			})
			stored := 0
			for _, pc := range cases {
				t.Run(pc.name, func(t *testing.T) {
					var live admissionregistrationv1.ValidatingAdmissionPolicy
					if err := admin.Get(ctx, key, &live); err != nil {
						t.Fatal(err)
					}
					pc.policy(&live)
					if err := admin.Update(ctx, &live); err != nil {
						// Only a variable removed may be refused: every
						// one is named by a validation, which then does not
						// compile, and the API server keeps the rendered
						// policy. Every other change is stored.
						if !strings.HasSuffix(pc.name, " removed") || !strings.HasPrefix(pc.name, "the variable ") {
							t.Fatalf("the API server refuses the change: %v", err)
						}
						t.Logf("the API server refuses the change: %v", err)
						inForce(t, "after a refused change")
						return
					}
					stored++
					if read := checker.read(ctx, pinTestNS, c.pin); read.inForce() || !strings.Contains(read.notInForce, pc.why) {
						t.Errorf("read = %+v, want not in force naming %q", read, pc.why)
					}
					if err := admin.Get(ctx, key, &live); err != nil {
						t.Fatal(err)
					}
					live.Spec = rendered.Spec
					if err := admin.Update(ctx, &live); err != nil {
						t.Fatalf("restore the rendered policy: %v", err)
					}
					inForce(t, "after the policy is restored")
				})
			}
			t.Logf("%d of %d changes stored by the API server", stored, len(cases))
		})
	}
}
