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

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// #1933: a driftDetector.enabled: true the gate turns off used to leave no
// trace anywhere. Each way the gate refuses it now writes one Warning Event
// naming what to fix, and the gate and the Event agree on every case.
func TestADriftDetectorTheOperatorTurnsOffIsAnEventOnTheCR(t *testing.T) {
	tests := []struct {
		name  string
		edit  func(*agentv1alpha1.HarnessSpec)
		wants []string // empty: honoured, no Event
	}{
		{name: "full triple", edit: func(*agentv1alpha1.HarnessSpec) {}},
		{
			name:  "no project",
			edit:  func(h *agentv1alpha1.HarnessSpec) { h.ProjectID = "" },
			wants: []string{"spec.harness.projectId must be set"},
		},
		{
			name:  "no location or cluster name",
			edit:  func(h *agentv1alpha1.HarnessSpec) { h.Location, h.ClusterName = "", "" },
			wants: []string{"spec.harness.location, spec.harness.clusterName must be set"},
		},
		{
			name:  "a project number",
			edit:  func(h *agentv1alpha1.HarnessSpec) { h.ProjectID = "123456789012" },
			wants: []string{`spec.harness.projectId "123456789012" is a project number`},
		},
		{
			name: "a project number and no location",
			edit: func(h *agentv1alpha1.HarnessSpec) { h.ProjectID, h.Location = "123456789012", "" },
			wants: []string{
				"spec.harness.location must be set",
				`spec.harness.projectId "123456789012" is a project number`,
			},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			agent := agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{Enabled: ptr.To(true)})
			agent.UID = types.UID("uid-" + tt.name)
			tt.edit(agent.Spec.Harness)
			rec := record.NewFakeRecorder(4)
			(&PlatformAgentReconciler{Recorder: rec}).recordDriftDetectorNotHonoured(agent)
			events := drainEvents(rec)

			if got, want := driftDetectorEnabled(agent), len(tt.wants) == 0; got != want {
				t.Errorf("driftDetectorEnabled = %v, want %v", got, want)
			}
			if len(tt.wants) == 0 {
				if len(events) != 0 {
					t.Errorf("an honoured detector recorded %q", events)
				}
				return
			}
			if len(events) != 1 {
				t.Fatalf("got %d Events, want 1: %q", len(events), events)
			}
			for _, want := range append([]string{corev1.EventTypeWarning, reasonDriftDetectorNotStarted}, tt.wants...) {
				if !strings.Contains(events[0], want) {
					t.Errorf("Event %q does not contain %q", events[0], want)
				}
			}
		})
	}
}

// Off is the ordinary state for every install without the drift-pubsub module,
// so an absent block, an absent switch and enabled: false all stay quiet, even
// with no harness triple at all.
func TestADriftDetectorNobodyAskedForWritesNoEvent(t *testing.T) {
	for name, drift := range map[string]*agentv1alpha1.DriftDetectorSpec{
		"no block":       nil,
		"no switch":      {},
		"enabled: false": {Enabled: ptr.To(false)},
	} {
		t.Run(name, func(t *testing.T) {
			agent := agentWithDriftDetector(drift)
			agent.UID = types.UID("uid-quiet-" + name)
			agent.Spec.Harness.ProjectID, agent.Spec.Harness.Location, agent.Spec.Harness.ClusterName = "", "", ""
			rec := record.NewFakeRecorder(4)
			(&PlatformAgentReconciler{Recorder: rec}).recordDriftDetectorNotHonoured(agent)
			if events := drainEvents(rec); len(events) != 0 {
				t.Errorf("recorded %q", events)
			}
		})
	}
	agent := newTestPlatformAgent()
	agent.Spec.Harness = nil
	rec := record.NewFakeRecorder(4)
	(&PlatformAgentReconciler{Recorder: rec}).recordDriftDetectorNotHonoured(agent)
	if events := drainEvents(rec); len(events) != 0 {
		t.Errorf("no harness recorded %q", events)
	}
}

// The Event is written once per generation, not every reconcile: client-go's
// spam filter shares one Warning budget per object, so a standing
// misconfiguration repeated each pass would crowd out the CR's other Warnings.
// A spec edit writes it again, and fixing the spec clears the record so a later
// regression is reported too.
func TestTheDriftDetectorEventIsWrittenOncePerGeneration(t *testing.T) {
	agent := agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{Enabled: ptr.To(true)})
	agent.UID = types.UID("uid-once-per-generation")
	agent.Generation = 1
	agent.Spec.Harness.ClusterName = ""
	rec := record.NewFakeRecorder(8)
	r := &PlatformAgentReconciler{Recorder: rec}

	r.recordDriftDetectorNotHonoured(agent)
	r.recordDriftDetectorNotHonoured(agent)
	if events := drainEvents(rec); len(events) != 1 {
		t.Fatalf("two reconciles of one generation wrote %d Events, want 1: %q", len(events), events)
	}

	agent.Generation = 2
	r.recordDriftDetectorNotHonoured(agent)
	if events := drainEvents(rec); len(events) != 1 {
		t.Errorf("a new generation wrote %d Events, want 1: %q", len(events), events)
	}

	agent.Spec.Harness.ClusterName = "test-cluster"
	r.recordDriftDetectorNotHonoured(agent)
	agent.Spec.Harness.ClusterName = ""
	r.recordDriftDetectorNotHonoured(agent)
	if events := drainEvents(rec); len(events) != 1 {
		t.Errorf("a regression after a fix in the same generation wrote %d Events, want 1: %q", len(events), events)
	}
}

// The wiring: one Reconcile of a CR whose enabled: true the operator turns off
// writes the Warning. Deleting the call from Reconcile turns this red, which
// the tests above, calling the recorder directly, would not.
func TestReconcileWritesTheDriftDetectorEvent(t *testing.T) {
	agent := agentWithDriftDetector(&agentv1alpha1.DriftDetectorSpec{Enabled: ptr.To(true)})
	agent.Spec.Harness.ClusterName = ""
	r, cl := sizeFixture(t, agent)
	reconcileOnce(t, r, cl, agent)

	rec := r.Recorder.(*record.FakeRecorder)
	var found []string
	for _, event := range drainEvents(rec) {
		if strings.Contains(event, reasonDriftDetectorNotStarted) {
			found = append(found, event)
		}
	}
	if len(found) != 1 || !strings.Contains(found[0], "spec.harness.clusterName must be set") {
		t.Errorf("Reconcile wrote %q, want one %s Warning naming spec.harness.clusterName", found, reasonDriftDetectorNotStarted)
	}
}
