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
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const pinStaleLabel = "kubeagents.x-k8s.io/pin-stale-probe"

// TestAPinCheckOfAStaleProfileRereadsItEnvtest: in a real API server, with
// each pin's policy enforced, a check given the profile at a resourceVersion
// since changed (as a cache behind the API server gives it) meets a
// conflict, reads the profile once more uncached, and reads in force.
func TestAPinCheckOfAStaleProfileRereadsItEnvtest(t *testing.T) {
	for _, c := range pinProbeCases() {
		t.Run(c.name, func(t *testing.T) {
			pinRepositories(t)
			admin, key := pinProbeServer(t, c)
			ctx := context.Background()
			applyAdmissionPolicyFile(ctx, t, admin, c.policyFile)
			awaitPinProbeOutcome(ctx, t, admin, key, c.pin, c.pin.policy, profilePinProbeRefusedByPolicyOutcome)

			var stale agentv1alpha1.AgentProfile
			if err := admin.Get(ctx, key, &stale); err != nil {
				t.Fatal(err)
			}
			// A change the policy admits moves the stored resourceVersion.
			changed := stale.DeepCopy()
			if changed.Labels == nil {
				changed.Labels = map[string]string{}
			}
			changed.Labels[pinStaleLabel] = "1"
			if err := admin.Update(ctx, changed); err != nil {
				t.Fatalf("change the profile under the policy: %v", err)
			}
			if changed.ResourceVersion == stale.ResourceVersion {
				t.Fatalf("the change kept resourceVersion %s", stale.ResourceVersion)
			}

			fresh := &pinRereadCounter{Reader: admin}
			checker := profilePinChecker{policies: admin, profiles: admin, fresh: fresh}
			read := checker.decide(ctx, pinTestNS, c.pin, profilePinGateFor(c.pin), &stale, nil)
			if !read.inForce() || fresh.gets != 1 {
				t.Errorf("the check of the profile at resourceVersion %s (stored: %s): %+v after %d re-reads, want in force after 1", stale.ResourceVersion, changed.ResourceVersion, read, fresh.gets)
			}
		})
	}
}
