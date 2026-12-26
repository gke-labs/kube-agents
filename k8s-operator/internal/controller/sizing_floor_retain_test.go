package controller

import (
	"context"
	"testing"
	"time"

	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// floorAxis is one reading the fleet-shape floor takes besides the cluster
// count, with the thresholds that earn medium and fleet.
type floorAxis struct {
	name   string
	set    func(*agentv1alpha1.AgentUsageStatus, int64)
	medium int64
	fleet  int64
}

func floorAxes() []floorAxis {
	return []floorAxis{
		{"fleetNodes", func(u *agentv1alpha1.AgentUsageStatus, v int64) { u.FleetNodes = ptr.To(v) }, sizingMediumFleetNodesThreshold, sizingFleetFleetNodesThreshold},
		{"fleetNodePools", func(u *agentv1alpha1.AgentUsageStatus, v int64) { u.FleetNodePools = ptr.To(v) }, sizingMediumFleetNodePoolsThreshold, sizingFleetFleetNodePoolsThreshold},
		{"fleetControllers", func(u *agentv1alpha1.AgentUsageStatus, v int64) { u.FleetControllers = ptr.To(v) }, sizingMediumFleetControllersThreshold, sizingFleetFleetControllersThreshold},
		{"fleetPods", func(u *agentv1alpha1.AgentUsageStatus, v int64) { u.FleetPods = ptr.To(v) }, sizingMediumFleetPodsThreshold, sizingFleetFleetPodsThreshold},
		{"fleetMaxClusterPods", func(u *agentv1alpha1.AgentUsageStatus, v int64) { u.FleetMaxClusterPods = ptr.To(v) }, sizingMediumMaxClusterPodsThreshold, sizingFleetMaxClusterPodsThreshold},
		{"remediationsOpen", func(u *agentv1alpha1.AgentUsageStatus, v int64) { u.RemediationsOpen = ptr.To(v) }, sizingMediumRemediationsOpenThreshold, sizingFleetRemediationsOpenThreshold},
	}
}

// pctOf is pct percent of threshold, rounded down.
func pctOf(threshold, pct int64) int64 { return threshold * pct / 100 }

// The floor steps up at a threshold and releases at 80% of it, and the band
// keeps only a tier the install already runs at.
func TestObservedSizingFloorRetainBand(t *testing.T) {
	t.Parallel()
	for _, axis := range floorAxes() {
		rows := []struct {
			name    string
			value   int64
			running sizingTier
			want    sizingTier
		}{
			{"100% of medium from small earns medium", axis.medium, sizingTierSmall, sizingTierMedium},
			{"90% of medium from small earns nothing", pctOf(axis.medium, 90), sizingTierSmall, sizingTierSmall},
			{"90% of medium at medium keeps medium", pctOf(axis.medium, 90), sizingTierMedium, sizingTierMedium},
			{"80% of medium at medium keeps medium", sizingRetainThreshold(axis.medium), sizingTierMedium, sizingTierMedium},
			{"79% of medium at medium releases to small", pctOf(axis.medium, 79), sizingTierMedium, sizingTierSmall},
			{"100% of fleet from medium earns fleet", axis.fleet, sizingTierMedium, sizingTierFleet},
			{"90% of fleet from medium stays medium", pctOf(axis.fleet, 90), sizingTierMedium, sizingTierMedium},
			{"90% of fleet at fleet keeps fleet", pctOf(axis.fleet, 90), sizingTierFleet, sizingTierFleet},
			{"79% of fleet at fleet releases to medium", pctOf(axis.fleet, 79), sizingTierFleet, sizingTierMedium},
			{"90% of medium at fleet keeps medium only", pctOf(axis.medium, 90), sizingTierFleet, sizingTierMedium},
		}
		for _, row := range rows {
			t.Run(axis.name+"/"+row.name, func(t *testing.T) {
				t.Parallel()
				agent := sizingAgent(sizingProfileAuto, row.running.String(), ptr.To[int64](3), nil)
				axis.set(&agent.Status.Usage, row.value)
				got, known := observedSizingFloor(agent, row.running)
				if !known || got != row.want {
					t.Errorf("observedSizingFloor(%s=%d, running %s) = %s (known %v), want %s", axis.name, row.value, row.running, got, known, row.want)
				}
			})
		}
	}
}

// The cluster count keeps its thresholds: a count below 10 holds no tier,
// whatever the install runs at.
func TestObservedSizingFloorLeavesTheClusterCountUnbanded(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileAuto, sizingProfileMedium, ptr.To(sizingMediumClusterThreshold-1), nil)
	if got, _ := observedSizingFloor(agent, sizingTierMedium); got != sizingTierSmall {
		t.Errorf("observedSizingFloor(%d clusters, running medium) = %s, want small", sizingMediumClusterThreshold-1, got)
	}
}

// One axis at a time through the resolver, on an idle install: a reading under
// the threshold earns nothing, a reading at the threshold steps up on that
// pass, a reading that falls back to 90% keeps the tier past the idle soak and
// the cooldown, and a reading at 79% lets the step down run its normal course.
func TestSizingFloorRetainBandHoldsAHoveringReading(t *testing.T) {
	t.Parallel()
	for _, axis := range floorAxes() {
		t.Run(axis.name, func(t *testing.T) {
			t.Parallel()
			t0 := time.Date(2026, 12, 18, 9, 0, 0, 0, time.UTC)
			now := t0
			agent := sizingAgent(sizingProfileAuto, sizingProfileSmall, ptr.To[int64](3), nil)
			scheme := setupScheme()
			cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithStatusSubresource(agent).Build()
			r := &PlatformAgentReconciler{
				Client:            cl,
				APIReader:         cl,
				Scheme:            scheme,
				Recorder:          record.NewFakeRecorder(16),
				OperatorNamespace: "kubeagents-system",
				nowFn:             func() time.Time { return now },
				UtilizationReader: func(context.Context, *agentv1alpha1.PlatformAgent) (SizingUtilizationSample, error) {
					return idleSample(now), nil
				},
			}
			pass := func(at time.Time, value int64) string {
				t.Helper()
				now = at
				axis.set(&agent.Status.Usage, value)
				if err := r.resolveSizingTier(context.Background(), agent); err != nil {
					t.Fatalf("resolveSizingTier at %s with %s=%d: %v", at.Sub(t0), axis.name, value, err)
				}
				return agent.Status.EffectiveSizingTier
			}

			if got := pass(t0, pctOf(axis.medium, 90)); got != sizingProfileSmall {
				t.Fatalf("at 90%% from small: tier = %q, want small: the band must not step up", got)
			}
			if got := pass(t0.Add(time.Minute), axis.medium); got != sizingProfileMedium {
				t.Fatalf("at 100%%: tier = %q, want medium on the one reading", got)
			}

			hover := pctOf(axis.medium, 90)
			stepped := t0.Add(time.Minute)
			for _, after := range []time.Duration{time.Minute, sizingStepDownSoakDuration + time.Minute, sizingTransitionCooldown + time.Minute, 2 * sizingTransitionCooldown} {
				if got := pass(stepped.Add(after), hover); got != sizingProfileMedium {
					t.Fatalf("at 90%%, %s after the step up: tier = %q, want medium held by the retain band", after, got)
				}
			}

			released := stepped.Add(2*sizingTransitionCooldown + time.Minute)
			low := pctOf(axis.medium, 79)
			if got := pass(released, low); got != sizingProfileMedium {
				t.Fatalf("at 79%%, first pass: tier = %q, want medium until the idle soak ends", got)
			}
			if got := pass(released.Add(sizingStepDownSoakDuration+time.Minute), low); got != sizingProfileSmall {
				t.Fatalf("at 79%%, after the idle soak: tier = %q, want small", got)
			}
		})
	}
}
