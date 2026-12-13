package controller

import (
	"context"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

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
			name:     "1 cluster with 100 authored PRs promotes to medium",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), ProposalsAuthored: ptr.To[int64](100)},
			wantTier: sizingProfileMedium,
		},
		{
			name:     "1 cluster with 500 authored PRs promotes to fleet",
			usage:    agentv1alpha1.AgentUsageStatus{ClustersRegistered: ptr.To[int64](1), ProposalsAuthored: ptr.To[int64](500)},
			wantTier: sizingProfileFleet,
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

func TestUsageFleetShapeForPoll(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileAuto, sizingProfileSmall, nil, nil)
	scraped := []usageScrapedPod{
		{FleetShape: &usageFleetShape{Nodes: 100, NodePools: 10, Controllers: 50, Pods: 500, MaxClusterPods: 300}},
		{FleetShape: &usageFleetShape{Nodes: 250, NodePools: 25, Controllers: 80, Pods: 900, MaxClusterPods: 600}},
	}
	got, known := usageFleetShapeForPoll(agent, scraped, false)
	if !known || got == nil {
		t.Fatalf("usageFleetShapeForPoll = (%v, %v), want known non-nil", got, known)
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
