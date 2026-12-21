package controller

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func TestSizingAutoMultiAxisProactiveFloor(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name     string
		usage    agentv1alpha1.AgentUsageStatus
		wantTier string
	}{
		{
			name:     "small across every axis stays small",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), FleetNodes: ptr.To[int64](200), FleetNodePools: ptr.To[int64](10), FleetControllers: ptr.To[int64](100), FleetPods: ptr.To[int64](1000), FleetMaxClusterPods: ptr.To[int64](1000), ProposalsAuthored: ptr.To[int64](20), RemediationsOpen: ptr.To[int64](5)},
			wantTier: sizingProfileSmall,
		},
		{
			name:     "1 cluster with 1000 nodes promotes to medium",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), FleetNodes: ptr.To[int64](1000)},
			wantTier: sizingProfileMedium,
		},
		{
			name:     "1 cluster with 15000 nodes promotes to fleet",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), FleetNodes: ptr.To[int64](15000)},
			wantTier: sizingProfileFleet,
		},
		{
			name:     "1 cluster with 100 node pools promotes to medium",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), FleetNodePools: ptr.To[int64](100)},
			wantTier: sizingProfileMedium,
		},
		{
			name:     "1 cluster with 500 node pools promotes to fleet",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), FleetNodePools: ptr.To[int64](500)},
			wantTier: sizingProfileFleet,
		},
		{
			name:     "1 cluster with 500 controllers promotes to medium",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), FleetControllers: ptr.To[int64](500)},
			wantTier: sizingProfileMedium,
		},
		{
			name:     "1 cluster with 3000 controllers promotes to fleet",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), FleetControllers: ptr.To[int64](3000)},
			wantTier: sizingProfileFleet,
		},
		{
			name:     "1 cluster with 5000 fleet pods promotes to medium",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), FleetPods: ptr.To[int64](5000)},
			wantTier: sizingProfileMedium,
		},
		{
			name:     "1 cluster with 30000 fleet pods promotes to fleet",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), FleetPods: ptr.To[int64](30000)},
			wantTier: sizingProfileFleet,
		},
		{
			name:     "1 cluster with 2500 max cluster pods promotes to medium",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), FleetMaxClusterPods: ptr.To[int64](2500)},
			wantTier: sizingProfileMedium,
		},
		{
			name:     "1 cluster with 7500 max cluster pods promotes to fleet",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), FleetMaxClusterPods: ptr.To[int64](7500)},
			wantTier: sizingProfileFleet,
		},
		{
			name:     "high lifetime proposalsAuthored does not raise floor above small",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), ProposalsAuthored: ptr.To[int64](500)},
			wantTier: sizingProfileSmall,
		},
		{
			name:     "1 cluster with 25 open remediations promotes to medium",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), RemediationsOpen: ptr.To[int64](25)},
			wantTier: sizingProfileMedium,
		},
		{
			name:     "1 cluster with 100 open remediations promotes to fleet",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), RemediationsOpen: ptr.To[int64](100)},
			wantTier: sizingProfileFleet,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			agent := sizingAgent(sizingProfileAuto, sizingProfileSmall, nil, nil)
			agent.Status.Usage = tc.usage
			scheme := setupScheme()
			cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithStatusSubresource(agent).Build()
			r := &PlatformAgentReconciler{
				Client:            cl,
				APIReader:         cl,
				Scheme:            scheme,
				autopilot:         true,
				autopilotResolved: true,
			}
			if err := r.resolveSizingTier(context.Background(), agent); err != nil {
				t.Fatalf("resolveSizingTier: %v", err)
			}
			if agent.Status.EffectiveSizingTier != tc.wantTier {
				t.Fatalf("EffectiveSizingTier = %q, want %q", agent.Status.EffectiveSizingTier, tc.wantTier)
			}
		})
	}
}

func TestSizingAutopilotRequestsScaleAcrossTiersInAutopilotBand(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileAuto, sizingProfileSmall, nil, nil)
	for _, tc := range []struct {
		tier           sizingTier
		wantSidecarCPU string
		wantSidecarMem string
		wantShellCPU   string
		wantShellMem   string
	}{
		{sizingTierSmall, agentAPIAuthCPURequest, agentAPIAuthMemoryRequest, shellSandboxCPURequest, shellSandboxMemoryRequest},
		{sizingTierMedium, agentAPIAuthMediumAutopilotCPURequest, agentAPIAuthMediumAutopilotMemoryRequest, shellSandboxMediumAutopilotCPURequest, shellSandboxMediumAutopilotMemoryRequest},
		{sizingTierFleet, agentAPIAuthFleetAutopilotCPURequest, agentAPIAuthFleetAutopilotMemoryRequest, shellSandboxFleetAutopilotCPURequest, shellSandboxFleetAutopilotMemoryRequest},
	} {
		sidecar := resolveAgentAPIAuthResourcesFor(agent.Spec.Deployment, true, tc.tier)
		assertQuantity(t, sidecar.Requests, corev1.ResourceCPU, tc.wantSidecarCPU)
		assertQuantity(t, sidecar.Requests, corev1.ResourceMemory, tc.wantSidecarMem)
		if sidecar.Requests.Cpu().Cmp(*sidecar.Limits.Cpu()) > 0 {
			t.Fatalf("tier %s sidecar requests.cpu %s > limits.cpu %s", tc.tier, sidecar.Requests.Cpu(), sidecar.Limits.Cpu())
		}
		if sidecar.Requests.Memory().Cmp(*sidecar.Limits.Memory()) > 0 {
			t.Fatalf("tier %s sidecar requests.memory %s > limits.memory %s", tc.tier, sidecar.Requests.Memory(), sidecar.Limits.Memory())
		}

		shell := resolveShellSandboxResourcesFor(agent, true, tc.tier)
		assertQuantity(t, shell.Requests, corev1.ResourceCPU, tc.wantShellCPU)
		assertQuantity(t, shell.Requests, corev1.ResourceMemory, tc.wantShellMem)
		if shell.Requests.Cpu().Cmp(*shell.Limits.Cpu()) > 0 {
			t.Fatalf("tier %s shell requests.cpu %s > limits.cpu %s", tc.tier, shell.Requests.Cpu(), shell.Limits.Cpu())
		}
		if shell.Requests.Memory().Cmp(*shell.Limits.Memory()) > 0 {
			t.Fatalf("tier %s shell requests.memory %s > limits.memory %s", tc.tier, shell.Requests.Memory(), shell.Limits.Memory())
		}
	}
}

func TestSizingMultiAxisFloorBlocksIdleStepDown(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 11, 10, 0, 0, 0, time.UTC)
	agent := sizingAgent(sizingProfileAuto, sizingProfileFleet, ptr.To[int64](2), nil)
	agent.Status.Usage.FleetPods = ptr.To[int64](35000)
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithStatusSubresource(agent).Build()
	r := &PlatformAgentReconciler{
		Client:            cl,
		APIReader:         cl,
		Scheme:            scheme,
		autopilot:         true,
		autopilotResolved: true,
		nowFn:             func() time.Time { return now },
		UtilizationReader: func(context.Context, *agentv1alpha1.PlatformAgent) (SizingUtilizationSample, error) {
			return idleSample(now), nil
		},
	}
	if err := r.resolveSizingTier(context.Background(), agent); err != nil {
		t.Fatalf("t=0 resolveSizingTier: %v", err)
	}
	now = now.Add(time.Hour)
	if err := r.resolveSizingTier(context.Background(), agent); err != nil {
		t.Fatalf("t=60m resolveSizingTier: %v", err)
	}
	if agent.Status.EffectiveSizingTier != sizingProfileFleet {
		t.Fatalf("EffectiveSizingTier = %q after 60m idle with 35000 pods, want fleet", agent.Status.EffectiveSizingTier)
	}
}

func TestFoldUsageBodyParsesFleetShapeMetrics(t *testing.T) {
	t.Parallel()
	body := strings.Join([]string{
		`process_start_time_seconds 1700000000`,
		`k8s_event_watcher_events_injected_total{cluster="c1"} 12`,
		`k8s_event_watcher_cluster_up{cluster="c1",project="p1",location="us-central1"} 1`,
		`k8s_event_watcher_fleet_nodes 18000`,
		`k8s_event_watcher_fleet_node_pools 640`,
		`k8s_event_watcher_fleet_controllers 3500`,
		`k8s_event_watcher_fleet_pods 42000`,
		`k8s_event_watcher_fleet_max_cluster_pods 8200`,
		`k8s_event_watcher_fleet_shape_clusters{outcome="counted"} 3`,
		`k8s_event_watcher_fleet_shape_clusters{outcome="failed"} 0`,
	}, "\n") + "\n"
	reading, err := foldUsageBody(strings.NewReader(body), []string{usageCounterEventsIngested}, nil)
	if err != nil {
		t.Fatalf("foldUsageBody: %v", err)
	}
	if reading.FleetShape == nil {
		t.Fatalf("reading.FleetShape = nil, want populated")
	}
	if reading.FleetShape.Nodes != 18000 || reading.FleetShape.NodePools != 640 ||
		reading.FleetShape.Controllers != 3500 || reading.FleetShape.Pods != 42000 ||
		reading.FleetShape.MaxClusterPods != 8200 {
		t.Fatalf("reading.FleetShape = %+v, want {18000 640 3500 42000 8200}", *reading.FleetShape)
	}
}

func TestFoldUsageBodySuppressesFleetShapeWhenUncountedOrStarting(t *testing.T) {
	t.Parallel()
	uncounted := strings.Join([]string{
		`process_start_time_seconds 1700000000`,
		`k8s_event_watcher_events_injected_total{cluster="c1"} 0`,
		`k8s_event_watcher_fleet_nodes 0`,
		`k8s_event_watcher_fleet_shape_clusters{outcome="counted"} 0`,
	}, "\n") + "\n"
	reading, err := foldUsageBody(strings.NewReader(uncounted), []string{usageCounterEventsIngested}, nil)
	if err != nil {
		t.Fatalf("foldUsageBody(uncounted): %v", err)
	}
	if reading.FleetShape != nil {
		t.Fatalf("uncounted FleetShape = %+v, want nil", *reading.FleetShape)
	}

	starting := strings.Join([]string{
		`process_start_time_seconds 1700000000`,
		`k8s_event_watcher_events_injected_total{cluster="c1"} 0`,
		`k8s_event_watcher_watch_set_ready 0`,
		`k8s_event_watcher_fleet_nodes 500`,
		`k8s_event_watcher_fleet_shape_clusters{outcome="counted"} 1`,
	}, "\n") + "\n"
	reading, err = foldUsageBody(strings.NewReader(starting), []string{usageCounterEventsIngested}, nil)
	if err != nil {
		t.Fatalf("foldUsageBody(starting): %v", err)
	}
	if reading.FleetShape != nil {
		t.Fatalf("watchSetStarting FleetShape = %+v, want nil", *reading.FleetShape)
	}
}

// A watcher older than the node pool series carries the other fleet-shape
// series without it. The node pool field is then absent, not 0: the watcher
// did not count zero node pools.
func TestFoldUsageBodyLeavesNodePoolsAbsentWithoutItsSeries(t *testing.T) {
	t.Parallel()
	body := strings.Join([]string{
		`k8s_event_watcher_fleet_shape_clusters{outcome="counted"} 2`,
		`k8s_event_watcher_fleet_nodes 40`,
		`k8s_event_watcher_fleet_controllers 300`,
		`k8s_event_watcher_fleet_pods 900`,
		`k8s_event_watcher_fleet_max_cluster_pods 500`,
	}, "\n") + "\n"
	reading, err := foldUsageBody(strings.NewReader(body), []string{usageCounterEventsIngested}, nil)
	if err != nil {
		t.Fatalf("foldUsageBody: %v", err)
	}
	if reading.FleetShape == nil {
		t.Fatalf("reading.FleetShape = nil, want the counted shape")
	}
	nodes, nodePools, _, _, _ := usageFleetShapeFields(reading.FleetShape)
	if nodes == nil || *nodes != 40 {
		t.Errorf("nodes = %v, want 40", nodes)
	}
	if nodePools != nil {
		t.Errorf("nodePools = %d, want absent: the body has no %s series", *nodePools, fleetNodePoolsSeries)
	}
}

func TestUsageFleetShapeForPoll(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileAuto, sizingProfileSmall, nil, nil)
	scraped := []usageScrapedPod{
		{FleetShape: &usageFleetShape{Nodes: 100, NodePools: 25, NodePoolsSeen: true, Controllers: 50, Pods: 500, MaxClusterPods: 300}},
		{FleetShape: &usageFleetShape{Nodes: 250, Controllers: 80, Pods: 900, MaxClusterPods: 600}},
	}
	got, known := usageFleetShapeForPoll(agent, scraped, false)
	if !known || got == nil {
		t.Fatalf("usageFleetShapeForPoll = (%v, %v), want known non-nil", got, known)
	}
	// One replica's watcher exports the node pool series and one does not:
	// the reading has the count.
	if _, nodePools, _, _, _ := usageFleetShapeFields(got); nodePools == nil || *nodePools != 25 {
		t.Fatalf("nodePools = %v, want 25 from the replica that exports the series", nodePools)
	}
	if got.Nodes != 250 || got.NodePools != 25 || got.Controllers != 80 || got.Pods != 900 || got.MaxClusterPods != 600 {
		t.Fatalf("usageFleetShapeForPoll = %+v, want max across replicas", *got)
	}
	cleared, knownDown := usageFleetShapeForPoll(agent, scraped, true)
	if !knownDown || cleared != nil {
		t.Fatalf("watcherDown usageFleetShapeForPoll = (%v, %v), want (nil, true)", cleared, knownDown)
	}
	zeroClusters := []usageScrapedPod{{Clusters: &usageClusterGauges{Registered: 0, Monitored: 0}}}
	clearedZero, knownZero := usageFleetShapeForPoll(agent, zeroClusters, false)
	if !knownZero || clearedZero != nil {
		t.Fatalf("zero-cluster usageFleetShapeForPoll = (%v, %v), want (nil, true)", clearedZero, knownZero)
	}
	pendingProbe := []usageScrapedPod{{Clusters: &usageClusterGauges{Registered: 3, Monitored: 3}}}
	held, knownPending := usageFleetShapeForPoll(agent, pendingProbe, false)
	if knownPending || held != nil {
		t.Fatalf("pending-probe usageFleetShapeForPoll = (%v, %v), want (nil, false)", held, knownPending)
	}
}

func TestSizingAutopilotOverrideBandAndStandardRefusal(t *testing.T) {
	t.Parallel()
	// Standard: setting limits.memory below the default request without
	// requests.memory must not silently lower the request; validation refuses it.
	stdAuth := sizingAgent(sizingProfileAuto, sizingProfileFleet, nil, nil)
	stdAuth.Spec.Deployment.AgentAPIAuth = &agentv1alpha1.AgentAPIAuthSpec{
		Resources: &corev1.ResourceRequirements{
			Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("256Mi")},
		},
	}
	if errs, _ := ValidateAgentAPIAuthResources(stdAuth, agentAPIAuthResourcesPath); len(errs) == 0 {
		t.Fatalf("ValidateAgentAPIAuthResources accepted limits.memory=256Mi below Standard default request")
	}

	stdShell := sizingAgent(sizingProfileAuto, sizingProfileFleet, nil, nil)
	stdShell.Spec.Harness = &agentv1alpha1.HarnessSpec{
		Experimental: &agentv1alpha1.ExperimentalSpec{
			ShellSandbox: &agentv1alpha1.ShellSandboxSpec{
				Resources: &corev1.ResourceRequirements{
					Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("256Mi")},
				},
			},
		},
	}
	if errs, _ := ValidateShellSandboxResources(stdShell, shellSandboxResourcesPath); len(errs) == 0 {
		t.Fatalf("ValidateShellSandboxResources accepted limits.memory=256Mi below Standard default request")
	}

	// Autopilot fleet (1 CPU / 4Gi): lowering limits.memory to 512Mi without
	// setting requests lowers requests.memory to 512Mi and clamps requests.cpu
	// from 1 down to 500m to stay inside Autopilot's 1 GiB/vCPU band floor.
	apAuth := sizingAgent(sizingProfileAuto, sizingProfileFleet, nil, nil)
	apAuth.Spec.Deployment.AgentAPIAuth = &agentv1alpha1.AgentAPIAuthSpec{
		Resources: &corev1.ResourceRequirements{
			Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("512Mi")},
		},
	}
	gotAuth := resolveAgentAPIAuthResourcesFor(apAuth.Spec.Deployment, true, sizingTierFleet)
	assertQuantity(t, gotAuth.Requests, corev1.ResourceMemory, "512Mi")
	assertQuantity(t, gotAuth.Requests, corev1.ResourceCPU, "500m")

	apShell := sizingAgent(sizingProfileAuto, sizingProfileFleet, nil, nil)
	apShell.Spec.Harness = &agentv1alpha1.HarnessSpec{
		Experimental: &agentv1alpha1.ExperimentalSpec{
			ShellSandbox: &agentv1alpha1.ShellSandboxSpec{
				Resources: &corev1.ResourceRequirements{
					Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("512Mi")},
				},
			},
		},
	}
	gotShell := resolveShellSandboxResourcesFor(apShell, true, sizingTierFleet)
	assertQuantity(t, gotShell.Requests, corev1.ResourceMemory, "512Mi")
	assertQuantity(t, gotShell.Requests, corev1.ResourceCPU, "500m")
}

func TestValidateAgentAPIAuthAndShellAutopilotWarnings(t *testing.T) {
	t.Parallel()

	// 1. No false band warning: medium Autopilot requests 500m CPU, so 3Gi memory
	// is 6.0 GiB/vCPU (inside [1, 6.5]), whereas Standard 150m would warn 20 GiB/vCPU.
	aaMed3Gi := sizingAgent(sizingProfileMedium, sizingProfileMedium, nil, nil)
	aaMed3Gi.Spec.Deployment.AgentAPIAuth = &agentv1alpha1.AgentAPIAuthSpec{
		Resources: &corev1.ResourceRequirements{
			Requests: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("3Gi")},
		},
	}
	if errs, warns := ValidateAgentAPIAuthResources(aaMed3Gi, agentAPIAuthResourcesPath); len(errs) != 0 || len(warns) != 0 {
		t.Fatalf("agentAPIAuth medium requests.memory=3Gi: errs=%v warns=%v, want none", errs, warns)
	}

	// 2. Limit-only clamp warning names the Autopilot 2Gi request, and emits no
	// warning when limits.memory=2Gi matches the Autopilot request.
	aaMedLim2Gi := sizingAgent(sizingProfileMedium, sizingProfileMedium, nil, nil)
	aaMedLim2Gi.Spec.Deployment.AgentAPIAuth = &agentv1alpha1.AgentAPIAuthSpec{
		Resources: &corev1.ResourceRequirements{
			Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("2Gi")},
		},
	}
	if errs, warns := ValidateAgentAPIAuthResources(aaMedLim2Gi, agentAPIAuthResourcesPath); len(errs) != 0 || len(warns) != 0 {
		t.Fatalf("agentAPIAuth medium limits.memory=2Gi: errs=%v warns=%v, want none", errs, warns)
	}

	aaMedLim3Gi := sizingAgent(sizingProfileMedium, sizingProfileMedium, nil, nil)
	aaMedLim3Gi.Spec.Deployment.AgentAPIAuth = &agentv1alpha1.AgentAPIAuthSpec{
		Resources: &corev1.ResourceRequirements{
			Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("3Gi")},
		},
	}
	errs, warns := ValidateAgentAPIAuthResources(aaMedLim3Gi, agentAPIAuthResourcesPath)
	if len(errs) != 0 || len(warns) != 1 || !strings.Contains(warns[0], "2Gi") {
		t.Fatalf("agentAPIAuth medium limits.memory=3Gi: errs=%v warns=%v, want 1 warning naming 2Gi", errs, warns)
	}

	// 3. Missed band warning caught: fleet Autopilot requests 4Gi memory, so
	// requests.cpu=100m alone is 40 GiB/vCPU (outside band).
	aaFleetCPU := sizingAgent(sizingProfileFleet, sizingProfileFleet, nil, nil)
	aaFleetCPU.Spec.Deployment.AgentAPIAuth = &agentv1alpha1.AgentAPIAuthSpec{
		Resources: &corev1.ResourceRequirements{
			Requests: corev1.ResourceList{corev1.ResourceCPU: resource.MustParse("100m")},
		},
	}
	errs, warns = ValidateAgentAPIAuthResources(aaFleetCPU, agentAPIAuthResourcesPath)
	if len(errs) != 0 || len(warns) != 1 || !strings.Contains(warns[0], "4Gi") {
		t.Fatalf("agentAPIAuth fleet requests.cpu=100m: errs=%v warns=%v, want 1 band warning naming 4Gi", errs, warns)
	}

	// Same Autopilot warning semantics for shellSandbox.
	shMedLim3Gi := sizingAgent(sizingProfileMedium, sizingProfileMedium, nil, nil)
	shMedLim3Gi.Spec.Harness = &agentv1alpha1.HarnessSpec{
		Experimental: &agentv1alpha1.ExperimentalSpec{
			ShellSandbox: &agentv1alpha1.ShellSandboxSpec{
				Resources: &corev1.ResourceRequirements{
					Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("3Gi")},
				},
			},
		},
	}
	errs, warns = ValidateShellSandboxResources(shMedLim3Gi, shellSandboxResourcesPath)
	if len(errs) != 0 || len(warns) != 1 || !strings.Contains(warns[0], "2Gi") {
		t.Fatalf("shellSandbox medium limits.memory=3Gi: errs=%v warns=%v, want 1 warning naming 2Gi", errs, warns)
	}

	shFleetCPU := sizingAgent(sizingProfileFleet, sizingProfileFleet, nil, nil)
	shFleetCPU.Spec.Harness = &agentv1alpha1.HarnessSpec{
		Experimental: &agentv1alpha1.ExperimentalSpec{
			ShellSandbox: &agentv1alpha1.ShellSandboxSpec{
				Resources: &corev1.ResourceRequirements{
					Requests: corev1.ResourceList{corev1.ResourceCPU: resource.MustParse("100m")},
				},
			},
		},
	}
	errs, warns = ValidateShellSandboxResources(shFleetCPU, shellSandboxResourcesPath)
	if len(errs) != 0 || len(warns) != 1 || !strings.Contains(warns[0], "4Gi") {
		t.Fatalf("shellSandbox fleet requests.cpu=100m: errs=%v warns=%v, want 1 band warning naming 4Gi", errs, warns)
	}
}

func TestUsageFleetShapeClearsAfterAllProbesFailStreak(t *testing.T) {
	t.Parallel()
	poller := &UsageCounterPoller{r: &PlatformAgentReconciler{}}
	agent := sizingAgent(sizingProfileAuto, sizingProfileSmall, nil, nil)
	agent.Namespace = "default"
	agent.Name = "fleet-agent"
	allFailed := []usageScrapedPod{{Clusters: &usageClusterGauges{Registered: 3, Monitored: 3}}}

	// Miss 1: holds prior fleet-shape reading across a single poll before first probe completes.
	down := poller.noteFleetShapeReading(agent, false)
	if down {
		t.Fatalf("miss 1: noteFleetShapeReading = true, want false")
	}
	got, known := usageFleetShapeForPoll(agent, allFailed, down)
	if known || got != nil {
		t.Fatalf("miss 1: usageFleetShapeForPoll = (%v, %v), want (nil, false)", got, known)
	}

	// Miss 2 (reaches usageScrapeFailureEventStreak): clears stale fleet* fields.
	down = poller.noteFleetShapeReading(agent, false)
	if !down {
		t.Fatalf("miss 2: noteFleetShapeReading = false, want true")
	}
	got, known = usageFleetShapeForPoll(agent, allFailed, down)
	if !known || got != nil {
		t.Fatalf("miss 2: usageFleetShapeForPoll = (%v, %v), want (nil, true)", got, known)
	}

	// Recovery resets the streak so a subsequent single miss holds again.
	if poller.noteFleetShapeReading(agent, true) {
		t.Fatalf("recovery: noteFleetShapeReading = true, want false")
	}
	if poller.noteFleetShapeReading(agent, false) {
		t.Fatalf("post-recovery miss 1: noteFleetShapeReading = true, want false")
	}

	// Departed CR entries are pruned when a sweep finishes without them.
	poller.forgetDepartedNewerFieldRecords(map[string]bool{})
	if len(poller.fleetShapeMisses) != 0 {
		t.Fatalf("fleetShapeMisses after prune = %v, want empty", poller.fleetShapeMisses)
	}
}

func TestFoldUsageBodyRejectsOverflowingFleetShapeGauge(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name string
		body string
	}{
		{
			name: "overflowing fleet nodes",
			body: "k8s_event_watcher_fleet_shape_clusters{outcome=\"counted\"} 2\nk8s_event_watcher_fleet_nodes 1e19\n",
		},
		{
			name: "overflowing fleet node pools",
			body: "k8s_event_watcher_fleet_shape_clusters{outcome=\"counted\"} 2\nk8s_event_watcher_fleet_node_pools 1e19\n",
		},
		{
			name: "overflowing fleet controllers",
			body: "k8s_event_watcher_fleet_shape_clusters{outcome=\"counted\"} 2\nk8s_event_watcher_fleet_controllers 1e19\n",
		},
		{
			name: "overflowing fleet pods",
			body: "k8s_event_watcher_fleet_shape_clusters{outcome=\"counted\"} 2\nk8s_event_watcher_fleet_pods 1e19\n",
		},
		{
			name: "overflowing fleet max cluster pods",
			body: "k8s_event_watcher_fleet_shape_clusters{outcome=\"counted\"} 2\nk8s_event_watcher_fleet_max_cluster_pods 1e19\n",
		},
		{
			name: "overflowing counted clusters",
			body: "k8s_event_watcher_fleet_shape_clusters{outcome=\"counted\"} 1e19\nk8s_event_watcher_fleet_nodes 50\n",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			_, err := foldUsageBody(strings.NewReader(tc.body), []string{usageCounterEventsIngested}, nil)
			var scrapeErr *usageScrapeError
			if !errors.As(err, &scrapeErr) || scrapeErr.Kind != usageScrapeKindSample {
				t.Fatalf("foldUsageBody err = %v, want *usageScrapeError{Kind: %q}", err, usageScrapeKindSample)
			}
		})
	}
}

func TestClusterTypeReadErrorDoesNotRenderStandardGatewayOrShell(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileMedium, sizingProfileMedium, nil, nil)
	agent.Namespace = "default"
	agent.Name = "ap-agent"
	agent.UID = "uid-ap-agent"
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		Experimental: &agentv1alpha1.ExperimentalSpec{
			ShellSandbox: &agentv1alpha1.ShellSandboxSpec{Enabled: ptr.To(true)},
		},
	}

	// Pre-existing Autopilot medium gateway and shell workloads.
	gw := buildDeployment(agent, "cfg", "fb", "set", "pol", nil, renderOptions{autopilot: true})
	sh := buildShellSandboxStatefulSetFor(agent, shellSandboxAuthorizedKeysSecretName(agent), credentialProxySandboxURL(agent), "set", true)

	proxyKey := client.ObjectKey{Namespace: agent.Namespace, Name: credentialProxyName(agent)}
	readErr := errors.New("apiserver cache unavailable")

	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, gw, sh).
		WithInterceptorFuncs(interceptor.Funcs{
			Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
				if key == proxyKey {
					if _, isDep := obj.(*appsv1.Deployment); isDep {
						return readErr
					}
				}
				return c.Get(ctx, key, obj, opts...)
			},
		}).
		Build()

	r := &PlatformAgentReconciler{
		Client:            cl,
		APIReader:         cl,
		Scheme:            scheme,
		autopilotResolved: false,
	}

	if err := r.reconcileWorkload(context.Background(), agent, "cfg", "fb", "set", "pol", nil, "", true); !errors.Is(err, readErr) {
		t.Fatalf("reconcileWorkload err = %v, want %v", err, readErr)
	}
	if err := r.reconcileShellSandbox(context.Background(), agent, "set"); !errors.Is(err, readErr) {
		t.Fatalf("reconcileShellSandbox err = %v, want %v", err, readErr)
	}

	// Stored gateway and shell must retain their Autopilot medium requests (500m / 2Gi).
	gotGW := &appsv1.Deployment{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(gw), gotGW); err != nil {
		t.Fatalf("get gateway: %v", err)
	}
	aa := sizedContainer(gotGW.Spec.Template, agentAPIAuthContainerName)
	if aa == nil {
		t.Fatalf("agent-api-auth container missing")
	}
	assertQuantity(t, aa.Resources.Requests, corev1.ResourceCPU, agentAPIAuthMediumAutopilotCPURequest)
	assertQuantity(t, aa.Resources.Requests, corev1.ResourceMemory, agentAPIAuthMediumAutopilotMemoryRequest)

	gotSH := &appsv1.StatefulSet{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(sh), gotSH); err != nil {
		t.Fatalf("get shell: %v", err)
	}
	sc := sizedContainer(gotSH.Spec.Template, shellSandboxContainerName)
	if sc == nil {
		t.Fatalf("shell container missing")
	}
	assertQuantity(t, sc.Resources.Requests, corev1.ResourceCPU, shellSandboxMediumAutopilotCPURequest)
	assertQuantity(t, sc.Resources.Requests, corev1.ResourceMemory, shellSandboxMediumAutopilotMemoryRequest)
}

func TestSizingSameTierAutopilotUpgradeQuotaPreflight(t *testing.T) {
	t.Parallel()
	cases := []struct {
		tier           string
		clusters       int64
		wantSidecarMem string
		wantShellMem   string
	}{
		{
			tier:           sizingProfileMedium,
			clusters:       12,
			wantSidecarMem: agentAPIAuthMediumAutopilotMemoryRequest,
			wantShellMem:   shellSandboxMediumAutopilotMemoryRequest,
		},
		{
			tier:           sizingProfileFleet,
			clusters:       30,
			wantSidecarMem: agentAPIAuthFleetAutopilotMemoryRequest,
			wantShellMem:   shellSandboxFleetAutopilotMemoryRequest,
		},
	}
	for _, tc := range cases {
		t.Run("tier="+tc.tier, func(t *testing.T) {
			t.Parallel()
			agent := sizingAgent(sizingProfileAuto, tc.tier, nil, nil)
			agent.Namespace = "default"
			agent.Name = "upgrade-agent"
			agent.UID = "uid-upgrade"
			agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
				Experimental: &agentv1alpha1.ExperimentalSpec{
					ShellSandbox: &agentv1alpha1.ShellSandboxSpec{Enabled: ptr.To(true)},
				},
			}
			agent.Status.Usage.ClustersRegistered = ptr.To(tc.clusters)

			// Existing gateway and shell running pre-upgrade requests (150m/384Mi, 200m/512Mi).
			gw := buildDeployment(agent, "cfg", "fb", "set", "pol", nil, renderOptions{autopilot: false})
			sh := buildShellSandboxStatefulSetFor(agent, shellSandboxAuthorizedKeysSecretName(agent), credentialProxySandboxURL(agent), "set", false)

			// Tight quota: only 1Gi free memory, whereas medium needs +3200Mi and fleet needs +7296Mi.
			quota := &corev1.ResourceQuota{
				ObjectMeta: metav1.ObjectMeta{Name: "ns-quota", Namespace: agent.Namespace},
				Spec: corev1.ResourceQuotaSpec{
					Hard: corev1.ResourceList{
						corev1.ResourceRequestsMemory: resource.MustParse("5Gi"),
					},
				},
				Status: corev1.ResourceQuotaStatus{
					Used: corev1.ResourceList{
						corev1.ResourceRequestsMemory: resource.MustParse("4Gi"),
					},
				},
			}

			scheme := setupScheme()
			cl := fake.NewClientBuilder().
				WithScheme(scheme).
				WithObjects(agent, gw, sh, quota).
				WithStatusSubresource(agent).
				WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
				Build()
			r := &PlatformAgentReconciler{
				Client:            cl,
				APIReader:         cl,
				Scheme:            scheme,
				autopilot:         true,
				autopilotResolved: true,
			}

			if err := r.resolveSizingTier(context.Background(), agent); err != nil {
				t.Fatalf("resolveSizingTier (tight quota): %v", err)
			}
			cond := meta.FindStatusCondition(agent.Status.Conditions, sizingCappedByQuotaConditionType)
			if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != sizingCappedByQuotaReason {
				t.Fatalf("SizingCappedByQuota = %+v, want True (%s)", cond, sizingCappedByQuotaReason)
			}
			if !r.isSizingUpgradeHeld(agent) {
				t.Fatalf("isSizingUpgradeHeld = false, want true while quota is short")
			}

			// Reconciling gateway and shell while held must keep pre-upgrade requests (150m/384Mi, 200m/512Mi).
			if err := r.reconcileWorkload(context.Background(), agent, "cfg", "fb", "set", "pol", nil, "", true); err != nil {
				t.Fatalf("reconcileWorkload (held): %v", err)
			}
			if err := r.reconcileShellSandbox(context.Background(), agent, "set"); err != nil {
				t.Fatalf("reconcileShellSandbox (held): %v", err)
			}
			gotGW := &appsv1.Deployment{}
			if err := cl.Get(context.Background(), client.ObjectKeyFromObject(gw), gotGW); err != nil {
				t.Fatalf("get gateway: %v", err)
			}
			assertQuantity(t, sizedContainer(gotGW.Spec.Template, agentAPIAuthContainerName).Resources.Requests, corev1.ResourceMemory, agentAPIAuthMemoryRequest)
			gotSH := &appsv1.StatefulSet{}
			if err := cl.Get(context.Background(), client.ObjectKeyFromObject(sh), gotSH); err != nil {
				t.Fatalf("get shell: %v", err)
			}
			assertQuantity(t, sizedContainer(gotSH.Spec.Template, shellSandboxContainerName).Resources.Requests, corev1.ResourceMemory, shellSandboxMemoryRequest)

			// Raise quota to 16Gi (12Gi free) -> preflight passes, hold clears, and gateway/shell upgrade.
			quota.Spec.Hard[corev1.ResourceRequestsMemory] = resource.MustParse("16Gi")
			if err := cl.Update(context.Background(), quota); err != nil {
				t.Fatalf("update quota: %v", err)
			}
			if err := r.resolveSizingTier(context.Background(), agent); err != nil {
				t.Fatalf("resolveSizingTier (raised quota): %v", err)
			}
			if cond := meta.FindStatusCondition(agent.Status.Conditions, sizingCappedByQuotaConditionType); cond != nil {
				t.Fatalf("SizingCappedByQuota after raising quota = %+v, want nil", cond)
			}
			if r.isSizingUpgradeHeld(agent) {
				t.Fatalf("isSizingUpgradeHeld = true after raising quota, want false")
			}
			if err := r.reconcileWorkload(context.Background(), agent, "cfg", "fb", "set", "pol", nil, "", true); err != nil {
				t.Fatalf("reconcileWorkload (released): %v", err)
			}
			if err := r.reconcileShellSandbox(context.Background(), agent, "set"); err != nil {
				t.Fatalf("reconcileShellSandbox (released): %v", err)
			}
			if err := cl.Get(context.Background(), client.ObjectKeyFromObject(gw), gotGW); err != nil {
				t.Fatalf("get gateway after release: %v", err)
			}
			assertQuantity(t, sizedContainer(gotGW.Spec.Template, agentAPIAuthContainerName).Resources.Requests, corev1.ResourceMemory, tc.wantSidecarMem)
			if err := cl.Get(context.Background(), client.ObjectKeyFromObject(sh), gotSH); err != nil {
				t.Fatalf("get shell after release: %v", err)
			}
			assertQuantity(t, sizedContainer(gotSH.Spec.Template, shellSandboxContainerName).Resources.Requests, corev1.ResourceMemory, tc.wantShellMem)
		})
	}
}

func TestSameTierAutopilotUpgradePreflightWhenDesiredDiffers(t *testing.T) {
	t.Parallel()

	// Autopilot install latched at medium with 30 clusters (floor desires fleet)
	// and only 1Gi of free memory quota. Pre-upgrade gateway/shell pods read as
	// unsettled so the step-up to fleet is held; the desired != running branch
	// must still run the same-tier Autopilot upgrade preflight and keep the
	// pre-upgrade requests until quota headroom is raised.
	agent := sizingAgent(sizingProfileAuto, sizingProfileMedium, nil, nil)
	agent.Namespace = "default"
	agent.Name = "upgrade-desired-differs"
	agent.UID = "uid-upgrade-desired-differs"
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		Experimental: &agentv1alpha1.ExperimentalSpec{
			ShellSandbox: &agentv1alpha1.ShellSandboxSpec{Enabled: ptr.To(true)},
		},
	}
	agent.Status.Usage.ClustersRegistered = ptr.To(int64(30))

	gw := buildDeployment(agent, "cfg", "fb", "set", "pol", nil, renderOptions{autopilot: false})
	sh := buildShellSandboxStatefulSetFor(agent, shellSandboxAuthorizedKeysSecretName(agent), credentialProxySandboxURL(agent), "set", false)

	quota := &corev1.ResourceQuota{
		ObjectMeta: metav1.ObjectMeta{Name: "ns-quota", Namespace: agent.Namespace},
		Spec: corev1.ResourceQuotaSpec{
			Hard: corev1.ResourceList{
				corev1.ResourceRequestsMemory: resource.MustParse("5Gi"),
			},
		},
		Status: corev1.ResourceQuotaStatus{
			Used: corev1.ResourceList{
				corev1.ResourceRequestsMemory: resource.MustParse("4Gi"),
			},
		},
	}

	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, gw, sh, quota).
		WithStatusSubresource(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{
		Client:            cl,
		APIReader:         cl,
		Scheme:            scheme,
		autopilot:         true,
		autopilotResolved: true,
	}

	if err := r.resolveSizingTier(context.Background(), agent); err != nil {
		t.Fatalf("resolveSizingTier (desired=fleet, tight quota): %v", err)
	}
	if agent.Status.EffectiveSizingTier != sizingProfileMedium {
		t.Fatalf("EffectiveSizingTier = %q, want %q", agent.Status.EffectiveSizingTier, sizingProfileMedium)
	}
	cond := meta.FindStatusCondition(agent.Status.Conditions, sizingCappedByQuotaConditionType)
	if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != sizingCappedByQuotaReason {
		t.Fatalf("SizingCappedByQuota = %+v, want True (%s)", cond, sizingCappedByQuotaReason)
	}
	if !r.isSizingUpgradeHeld(agent) {
		t.Fatalf("isSizingUpgradeHeld = false, want true while quota is short and desired != running")
	}

	if err := r.reconcileWorkload(context.Background(), agent, "cfg", "fb", "set", "pol", nil, "", true); err != nil {
		t.Fatalf("reconcileWorkload (held): %v", err)
	}
	if err := r.reconcileShellSandbox(context.Background(), agent, "set"); err != nil {
		t.Fatalf("reconcileShellSandbox (held): %v", err)
	}
	gotGW := &appsv1.Deployment{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(gw), gotGW); err != nil {
		t.Fatalf("get gateway: %v", err)
	}
	assertQuantity(t, sizedContainer(gotGW.Spec.Template, agentAPIAuthContainerName).Resources.Requests, corev1.ResourceMemory, agentAPIAuthMemoryRequest)
	gotSH := &appsv1.StatefulSet{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(sh), gotSH); err != nil {
		t.Fatalf("get shell: %v", err)
	}
	assertQuantity(t, sizedContainer(gotSH.Spec.Template, shellSandboxContainerName).Resources.Requests, corev1.ResourceMemory, shellSandboxMemoryRequest)

	// Raising quota releases the same-tier upgrade hold so medium pods can roll to Autopilot medium requests.
	quota.Spec.Hard[corev1.ResourceRequestsMemory] = resource.MustParse("16Gi")
	if err := cl.Update(context.Background(), quota); err != nil {
		t.Fatalf("update quota: %v", err)
	}
	if err := r.resolveSizingTier(context.Background(), agent); err != nil {
		t.Fatalf("resolveSizingTier (desired=fleet, raised quota): %v", err)
	}
	if r.isSizingUpgradeHeld(agent) {
		t.Fatalf("isSizingUpgradeHeld = true after raising quota, want false")
	}
	if err := r.reconcileWorkload(context.Background(), agent, "cfg", "fb", "set", "pol", nil, "", true); err != nil {
		t.Fatalf("reconcileWorkload (released): %v", err)
	}
	if err := r.reconcileShellSandbox(context.Background(), agent, "set"); err != nil {
		t.Fatalf("reconcileShellSandbox (released): %v", err)
	}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(gw), gotGW); err != nil {
		t.Fatalf("get gateway after release: %v", err)
	}
	assertQuantity(t, sizedContainer(gotGW.Spec.Template, agentAPIAuthContainerName).Resources.Requests, corev1.ResourceMemory, agentAPIAuthMediumAutopilotMemoryRequest)
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(sh), gotSH); err != nil {
		t.Fatalf("get shell after release: %v", err)
	}
	assertQuantity(t, sizedContainer(gotSH.Spec.Template, shellSandboxContainerName).Resources.Requests, corev1.ResourceMemory, shellSandboxMediumAutopilotMemoryRequest)
}

// TestSameTierAutopilotUpgradePreflightOnRollback reaches the two rollback
// branches of resolveSizingTier (a refused step and a stalled surge) on an
// Autopilot install whose gateway and shell still carry the requests the
// previous operator rendered. The latch rolls back from fleet to medium, and
// the namespace quota has no room for medium's Autopilot rows, so each branch
// has to run the same-tier upgrade preflight and hold the two workloads at the
// requests they run at.
func TestSameTierAutopilotUpgradePreflightOnRollback(t *testing.T) {
	t.Parallel()
	const quotaName = "platform-baseline-quota"
	now := time.Date(2026, 12, 17, 18, 0, 0, 0, time.UTC)
	cases := []struct {
		name string
		// arrange drives the pass into the row's rollback and returns the
		// objects that do it; proxy is the credential proxy Deployment at the
		// fleet tier's Autopilot render.
		arrange    func(agent *agentv1alpha1.PlatformAgent, proxy *appsv1.Deployment) []client.Object
		wantReason string
		// wantInMessage is part of the rollback's own message, which the
		// condition carries on this pass.
		wantInMessage string
	}{
		{
			name: "refused step",
			arrange: func(agent *agentv1alpha1.PlatformAgent, proxy *appsv1.Deployment) []client.Object {
				asked := renderedCredentialProxyResourcesAt(agent.Spec.Deployment, true, sizingTierFleet).Requests[corev1.ResourceMemory]
				refusedByQuota(proxy, credentialProxyName(agent)+"-7d9f8b6c4", quotaName, asked.String())
				return nil
			},
			wantReason:    sizingCappedByQuotaReason,
			wantInMessage: "exceeded quota: " + quotaName,
		},
		{
			name: "stalled surge",
			arrange: func(agent *agentv1alpha1.PlatformAgent, _ *appsv1.Deployment) []client.Object {
				agent.Status.Sizing = &agentv1alpha1.SizingStatus{
					ActiveTier:  sizingProfileFleet,
					DesiredTier: sizingProfileFleet,
					Trigger:     sizingTriggerClusterCount,
				}
				since := metav1.NewTime(now.Add(-sizingSurgePendingTimeout - time.Second))
				brokerPod := func(suffix, latched string) *corev1.Pod {
					at := sizingAgent(sizingProfileAuto, latched, nil, nil)
					return &corev1.Pod{
						ObjectMeta: metav1.ObjectMeta{
							Name:      credentialProxyName(agent) + suffix,
							Namespace: agent.Namespace,
							Labels:    credentialProxySelector(agent),
						},
						Spec: *buildCredentialProxyDeploymentForPlugins(at, "pol", nil, allBrokerCallersOwned, credentialProxyProfileConfig{}, true).Spec.Template.Spec.DeepCopy(),
					}
				}
				active := brokerPod("-medium-active", sizingProfileMedium)
				active.CreationTimestamp = metav1.NewTime(now.Add(-time.Hour))
				active.Status = corev1.PodStatus{Phase: corev1.PodRunning}
				pending := brokerPod("-fleet-surge", sizingProfileFleet)
				pending.CreationTimestamp = since
				pending.Status = corev1.PodStatus{
					Phase: corev1.PodPending,
					Conditions: []corev1.PodCondition{{
						Type:               corev1.PodScheduled,
						Status:             corev1.ConditionFalse,
						Reason:             string(corev1.PodReasonUnschedulable),
						Message:            "0/3 nodes are available: Insufficient memory",
						LastTransitionTime: since,
					}},
				}
				return []client.Object{active, pending}
			},
			wantReason:    sizingCappedByCapacityReason,
			wantInMessage: "-fleet-surge",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			agent := sizingAgent(sizingProfileAuto, sizingProfileFleet, ptr.To[int64](25), nil)
			agent.UID = "uid-upgrade-rollback"
			agent.Spec.Harness.Experimental = &agentv1alpha1.ExperimentalSpec{
				ShellSandbox: &agentv1alpha1.ShellSandboxSpec{Enabled: ptr.To(true)},
			}

			// The gateway and shell as the previous operator rendered them on
			// Autopilot: the small row's requests (150m/384Mi, 200m/512Mi).
			gw := buildDeployment(agent, "cfg", "fb", "set", "pol", nil, renderOptions{autopilot: false})
			sh := buildShellSandboxStatefulSetFor(agent, shellSandboxAuthorizedKeysSecretName(agent), credentialProxySandboxURL(agent), "set", false)
			proxy := sizedWorkloadsOn(agent, sizingTierFleet, true)[0].(*appsv1.Deployment)
			// 1Gi free; medium's Autopilot rows add 3200Mi to the two workloads.
			quota := sizingQuota(quotaName, "10Gi", "9Gi")
			objs := append([]client.Object{agent, gw, sh, proxy, quota}, tc.arrange(agent, proxy)...)

			scheme := setupScheme()
			cl := fake.NewClientBuilder().
				WithScheme(scheme).
				WithObjects(objs...).
				WithStatusSubresource(agent).
				WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
				Build()
			r := &PlatformAgentReconciler{
				Client:            cl,
				APIReader:         cl,
				Scheme:            scheme,
				Recorder:          record.NewFakeRecorder(8),
				OperatorNamespace: agent.Namespace,
				autopilot:         true,
				autopilotResolved: true,
				nowFn:             func() time.Time { return now },
			}

			if err := r.resolveSizingTier(context.Background(), agent); err != nil {
				t.Fatalf("resolveSizingTier: %v", err)
			}
			if agent.Status.EffectiveSizingTier != sizingProfileMedium {
				t.Fatalf("EffectiveSizingTier = %q, want %q: the pass did not roll back", agent.Status.EffectiveSizingTier, sizingProfileMedium)
			}
			cond := meta.FindStatusCondition(agent.Status.Conditions, sizingCappedByQuotaConditionType)
			if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != tc.wantReason || !strings.Contains(cond.Message, tc.wantInMessage) {
				t.Fatalf("SizingCappedByQuota = %+v, want True (%s) naming %q: the pass did not take this row's rollback branch", cond, tc.wantReason, tc.wantInMessage)
			}
			// Errorf, so the renders below are checked whatever the flag says.
			if !r.isSizingUpgradeHeld(agent) {
				t.Errorf("isSizingUpgradeHeld = false after the rollback to medium, want true while the quota is short")
			}

			if err := r.reconcileWorkload(context.Background(), agent, "cfg", "fb", "set", "pol", nil, "", true); err != nil {
				t.Fatalf("reconcileWorkload: %v", err)
			}
			if err := r.reconcileShellSandbox(context.Background(), agent, "set"); err != nil {
				t.Fatalf("reconcileShellSandbox: %v", err)
			}
			gotGW := &appsv1.Deployment{}
			if err := cl.Get(context.Background(), client.ObjectKeyFromObject(gw), gotGW); err != nil {
				t.Fatalf("get gateway: %v", err)
			}
			aa := sizedContainer(gotGW.Spec.Template, agentAPIAuthContainerName)
			if aa == nil {
				t.Fatalf("agent-api-auth container missing")
			}
			assertQuantity(t, aa.Resources.Requests, corev1.ResourceCPU, agentAPIAuthCPURequest)
			assertQuantity(t, aa.Resources.Requests, corev1.ResourceMemory, agentAPIAuthMemoryRequest)
			gotSH := &appsv1.StatefulSet{}
			if err := cl.Get(context.Background(), client.ObjectKeyFromObject(sh), gotSH); err != nil {
				t.Fatalf("get shell: %v", err)
			}
			sc := sizedContainer(gotSH.Spec.Template, shellSandboxContainerName)
			if sc == nil {
				t.Fatalf("shell container missing")
			}
			assertQuantity(t, sc.Resources.Requests, corev1.ResourceCPU, shellSandboxCPURequest)
			assertQuantity(t, sc.Resources.Requests, corev1.ResourceMemory, shellSandboxMemoryRequest)
		})
	}
}
