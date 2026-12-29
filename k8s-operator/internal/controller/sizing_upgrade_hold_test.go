package controller

import (
	"context"
	"errors"
	"fmt"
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

// upgradeHoldRig is an Autopilot install under sizingProfile: auto whose
// gateway and shell still carry the requests the previous operator rendered
// (150m/384Mi, 200m/512Mi), with the credential proxy at the latched tier's
// Autopilot row.
type upgradeHoldRig struct {
	r       *PlatformAgentReconciler
	cl      client.Client
	agent   *agentv1alpha1.PlatformAgent
	gateway *appsv1.Deployment
	shell   *appsv1.StatefulSet
}

func newUpgradeHoldRig(t *testing.T, latched string, clusters int64, funcs interceptor.Funcs, objs ...client.Object) *upgradeHoldRig {
	t.Helper()
	agent := sizingAgent(sizingProfileAuto, latched, ptr.To(clusters), nil)
	agent.UID = "uid-upgrade-hold"
	agent.Spec.Harness.Experimental = &agentv1alpha1.ExperimentalSpec{
		ShellSandbox: &agentv1alpha1.ShellSandboxSpec{Enabled: ptr.To(true)},
	}
	tier, _ := parseSizingTier(latched)
	gateway := buildDeployment(agent, "cfg", "fb", "set", "pol", nil, renderOptions{autopilot: false})
	shell := buildShellSandboxStatefulSetFor(agent, shellSandboxAuthorizedKeysSecretName(agent), credentialProxySandboxURL(agent), "set", false)
	proxy := sizedWorkloadsOn(agent, tier, true)[0]
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(append([]client.Object{agent, gateway, shell, proxy}, objs...)...).
		WithStatusSubresource(agent).
		WithInterceptorFuncs(funcs).
		Build()
	r := &PlatformAgentReconciler{
		Client:            cl,
		APIReader:         cl,
		Scheme:            scheme,
		Recorder:          record.NewFakeRecorder(8),
		autopilot:         true,
		autopilotResolved: true,
	}
	return &upgradeHoldRig{r: r, cl: cl, agent: agent, gateway: gateway, shell: shell}
}

// renderedRequests reconciles the gateway and the shell and returns the
// requests the sidecar and the shell container then carry.
func (rig *upgradeHoldRig) renderedRequests(t *testing.T) (sidecar, shell corev1.ResourceList) {
	t.Helper()
	ctx := context.Background()
	if err := rig.r.reconcileWorkload(ctx, rig.agent, "cfg", "fb", "set", "pol", nil, "", true); err != nil {
		t.Fatalf("reconcileWorkload: %v", err)
	}
	if err := rig.r.reconcileShellSandbox(ctx, rig.agent, "set"); err != nil {
		t.Fatalf("reconcileShellSandbox: %v", err)
	}
	gotGW := &appsv1.Deployment{}
	if err := rig.cl.Get(ctx, client.ObjectKeyFromObject(rig.gateway), gotGW); err != nil {
		t.Fatalf("get gateway: %v", err)
	}
	gotSH := &appsv1.StatefulSet{}
	if err := rig.cl.Get(ctx, client.ObjectKeyFromObject(rig.shell), gotSH); err != nil {
		t.Fatalf("get shell: %v", err)
	}
	aa := sizedContainer(gotGW.Spec.Template, agentAPIAuthContainerName)
	sc := sizedContainer(gotSH.Spec.Template, shellSandboxContainerName)
	if aa == nil || sc == nil {
		t.Fatalf("sized containers missing: sidecar %v, shell %v", aa != nil, sc != nil)
	}
	return aa.Resources.Requests, sc.Resources.Requests
}

func (rig *upgradeHoldRig) assertPreUpgradeRequests(t *testing.T) {
	t.Helper()
	sidecar, shell := rig.renderedRequests(t)
	assertQuantity(t, sidecar, corev1.ResourceCPU, agentAPIAuthCPURequest)
	assertQuantity(t, sidecar, corev1.ResourceMemory, agentAPIAuthMemoryRequest)
	assertQuantity(t, shell, corev1.ResourceCPU, shellSandboxCPURequest)
	assertQuantity(t, shell, corev1.ResourceMemory, shellSandboxMemoryRequest)
}

// A LimitRange the medium tier's Autopilot rows cross holds the same-tier
// upgrade: the condition names the LimitRange and the two workloads keep the
// requests they run at.
func TestSameTierAutopilotUpgradeHoldsOnALimitRange(t *testing.T) {
	t.Parallel()
	limits := &corev1.LimitRange{
		ObjectMeta: metav1.ObjectMeta{Name: "container-ceiling", Namespace: "kubeagents-system"},
		Spec: corev1.LimitRangeSpec{Limits: []corev1.LimitRangeItem{{
			Type: corev1.LimitTypeContainer,
			Max:  corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("1Gi")},
		}}},
	}
	rig := newUpgradeHoldRig(t, sizingProfileMedium, 12, fakeServerSideApplyInterceptors(), limits)
	if err := rig.r.resolveSizingTier(context.Background(), rig.agent); err != nil {
		t.Fatalf("resolveSizingTier: %v", err)
	}
	cond := meta.FindStatusCondition(rig.agent.Status.Conditions, sizingCappedByQuotaConditionType)
	if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != sizingCappedByLimitRangeReason {
		t.Errorf("SizingCappedByQuota = %+v, want True (%s)", cond, sizingCappedByLimitRangeReason)
	}
	if !rig.r.isSizingUpgradeHeld(rig.agent) {
		t.Errorf("isSizingUpgradeHeld = false, want true while the LimitRange refuses the Autopilot rows")
	}
	// The upgrade moves the sidecar and the shell. The broker also crosses
	// this LimitRange, and it is not the container the condition names.
	if cond != nil && (!strings.Contains(cond.Message, agentAPIAuthContainerName+" container") || strings.Contains(cond.Message, credentialProxyContainerName)) {
		t.Errorf("message = %q, want it to name %s and not %s", cond.Message, agentAPIAuthContainerName, credentialProxyContainerName)
	}
	rig.assertPreUpgradeRequests(t)
}

// The same-tier upgrade reads a LimitRange for the two containers it moves. A
// ceiling that only the broker's row crosses, on a cluster that clamps limits
// to requests, does not bound the upgrade.
func TestSameTierAutopilotUpgradeReadsALimitRangeForItsOwnContainers(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileAuto, sizingProfileMedium, ptr.To[int64](12), nil)
	ranges := []corev1.LimitRange{{
		ObjectMeta: metav1.ObjectMeta{Name: "container-ceiling", Namespace: "kubeagents-system"},
		Spec: corev1.LimitRangeSpec{Limits: []corev1.LimitRangeItem{{
			Type: corev1.LimitTypeContainer,
			Max:  corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("3Gi")},
		}}},
	}}
	all := sizingLimitRangeBound(agent, true, true, ranges, nil, sizingTierMedium)
	if all == nil || all.container != credentialProxyContainerName {
		t.Fatalf("sizingLimitRangeBound = %+v, want the broker's row to cross the ceiling: the fixture proves nothing otherwise", all)
	}
	if crossed := sizingLimitRangeBoundFor(sizingSameTierAutopilotUpgradeTargets(agent, sizingTierMedium), true, ranges, nil); crossed != nil {
		t.Errorf("the upgrade's containers cross the ceiling on %s, want none", crossed.container)
	}
}

// The gateway and the shell are admitted apart. A gateway that runs above its
// row (an override the administrator removed) rolls down, and that reduction
// does not pay for the shell's increase in the upgrade's step.
func TestSameTierUpgradeStepDoesNotNetTheGatewayAgainstTheShell(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileAuto, sizingProfileMedium, ptr.To[int64](12), nil)
	template := func(name string, cpu, memory string) corev1.PodTemplateSpec {
		requests := corev1.ResourceList{corev1.ResourceCPU: resource.MustParse(cpu), corev1.ResourceMemory: resource.MustParse(memory)}
		return corev1.PodTemplateSpec{Spec: corev1.PodSpec{Containers: []corev1.Container{{
			Name:      name,
			Resources: corev1.ResourceRequirements{Requests: requests, Limits: requests.DeepCopy()},
		}}}}
	}
	shellRow := renderedShellSandboxResourcesAt(agent, true, sizingTierMedium).Requests
	templates := map[string]corev1.PodTemplateSpec{
		// Above the medium row on both names: its roll is a reduction.
		agentAPIAuthContainerName: template(agentAPIAuthContainerName, "4", "16Gi"),
		shellSandboxContainerName: template(shellSandboxContainerName, "200m", "512Mi"),
	}
	step, hasIncrease := sizingSameTierAutopilotUpgradeStep(agent, false, templates, sizingTierMedium)
	if !hasIncrease {
		t.Fatalf("hasIncrease = false, want true: the shell rolls up to its row")
	}
	want := shellRow[corev1.ResourceMemory].DeepCopy()
	want.Sub(resource.MustParse("512Mi"))
	if got := step.requests[corev1.ResourceMemory]; got.Cmp(want) != 0 {
		t.Errorf("requests.memory = %s, want %s: the shell's increase alone", got.String(), want.String())
	}
}

// The pass reads the cluster type for the hold and again for the renders. A
// failed read in the sizing step must end the pass: an answer of Standard
// would clear the hold, and a later read that succeeds would then render the
// Autopilot rows with no check.
func TestAFailedClusterTypeReadEndsTheSizingPassAndKeepsTheHold(t *testing.T) {
	t.Parallel()
	rig := newHeldTierStepRig(t, sizingProfileMedium, 12, "")
	proxyName := credentialBrokerName(rig.agent)
	rig.r.autopilotResolved = false
	rig.r.DiscoveryClient = &mockAutopilotDiscovery{serverGroupsErr: fmt.Errorf("connection refused")}
	rig.r.Client = interceptor.NewClient(rig.cl.(client.WithWatch), interceptor.Funcs{
		Get: func(ctx context.Context, cl client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, isDeployment := obj.(*appsv1.Deployment); isDeployment && key.Name == proxyName {
				return fmt.Errorf("the API server did not answer")
			}
			return cl.Get(ctx, key, obj, opts...)
		},
	})
	if err := rig.r.resolveSizingTier(context.Background(), rig.agent); err == nil {
		t.Errorf("resolveSizingTier = nil with the cluster type unreadable, want the error")
	}
	if !rig.r.isSizingUpgradeHeld(rig.agent) {
		t.Errorf("isSizingUpgradeHeld = false after a failed cluster type read, want the hold kept")
	}
}

// A step down while the upgrade is held renders the gateway and the shell at
// the Standard rows, so a LimitRange is read for those rows. Here a Pod
// ceiling admits the gateway pod with the held sidecar and not with the
// medium Autopilot sidecar: the step down goes ahead and the hold stays.
func TestAStepDownWhileHeldReadsALimitRangeAtTheHeldRows(t *testing.T) {
	t.Parallel()
	t0 := time.Date(2026, 12, 18, 9, 0, 0, 0, time.UTC)
	now := t0
	agent := sizingAgent(sizingProfileAuto, sizingProfileFleet, ptr.To[int64](3), nil)
	agent.Status.Sizing = &agentv1alpha1.SizingStatus{
		ActiveTier:         sizingProfileFleet,
		DesiredTier:        sizingProfileFleet,
		Trigger:            sizingTriggerUtilization,
		LastTransitionTime: ptr.To(metav1.NewTime(t0)),
	}
	proxy := sizedWorkloadsOn(agent, sizingTierFleet, true)[0]
	standard := sizedWorkloadsOn(agent, sizingTierFleet, false)
	gateway := standard[1].(*appsv1.Deployment)
	agentMemory := corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("6656Mi")}
	gateway.Spec.Template.Spec.Containers[0].Resources = corev1.ResourceRequirements{Requests: agentMemory, Limits: agentMemory.DeepCopy()}
	// Limits follow requests, as on Autopilot without Pod bursting.
	objs := autopilotClamped([]client.Object{proxy, gateway, standard[2]})
	// 6656Mi and the held 384Mi sidecar fit under 8Gi; 6656Mi and the medium
	// Autopilot sidecar's 2Gi do not.
	ceiling := &corev1.LimitRange{
		ObjectMeta: metav1.ObjectMeta{Name: "pod-ceiling", Namespace: "kubeagents-system"},
		Spec: corev1.LimitRangeSpec{Limits: []corev1.LimitRangeItem{{
			Type: corev1.LimitTypePod,
			Max:  corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("8Gi")},
		}}},
	}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).
		WithObjects(append([]client.Object{agent, ceiling}, objs...)...).
		WithStatusSubresource(agent).Build()
	r := &PlatformAgentReconciler{
		Client:            cl,
		APIReader:         cl,
		Scheme:            scheme,
		Recorder:          record.NewFakeRecorder(32),
		autopilot:         true,
		autopilotResolved: true,
		nowFn:             func() time.Time { return now },
		UtilizationReader: func(context.Context, *agentv1alpha1.PlatformAgent) (SizingUtilizationSample, error) {
			return idleSample(now), nil
		},
	}
	if err := r.resolveSizingTier(context.Background(), agent); err != nil {
		t.Fatalf("first pass: %v", err)
	}
	if !r.isSizingUpgradeHeld(agent) {
		t.Fatalf("isSizingUpgradeHeld = false after the first pass, want the ceiling to hold the upgrade at fleet")
	}
	now = t0.Add(sizingTransitionCooldown)
	if err := r.resolveSizingTier(context.Background(), agent); err != nil {
		t.Fatalf("second pass: %v", err)
	}
	if got := agent.Status.EffectiveSizingTier; got != sizingProfileMedium {
		t.Errorf("EffectiveSizingTier = %q, want %q: the held rows fit under the ceiling", got, sizingProfileMedium)
	}
	if !r.isSizingUpgradeHeld(agent) {
		t.Errorf("isSizingUpgradeHeld = false after the step down, want true: the medium Autopilot sidecar does not fit")
	}
}

// Two steps that the namespace admits apart need the room of each: a
// reduction in one does not pay for the other's increase.
func TestSizingStepSumLeavesAReductionOut(t *testing.T) {
	t.Parallel()
	memory := func(quantity string) corev1.ResourceList {
		return corev1.ResourceList{corev1.ResourceMemory: resource.MustParse(quantity)}
	}
	sum := sizingStepSum(
		sizingStep{requests: memory("4Gi"), limits: memory("4Gi"), surgePods: 1},
		sizingStep{requests: memory("-3Gi"), limits: memory("2Gi")},
	)
	if got := sum.requests[corev1.ResourceMemory]; got.Cmp(resource.MustParse("4Gi")) != 0 {
		t.Errorf("requests.memory = %s, want 4Gi", got.String())
	}
	if got := sum.limits[corev1.ResourceMemory]; got.Cmp(resource.MustParse("6Gi")) != 0 {
		t.Errorf("limits.memory = %s, want 6Gi", got.String())
	}
	if sum.surgePods != 1 {
		t.Errorf("surgePods = %d, want 1", sum.surgePods)
	}
}

// heldTierStepRig is an auto-sized Autopilot install latched at a tier with
// the broker at that tier's Autopilot row, the gateway and the shell at the
// rows the previous operator rendered, and one requests.memory quota.
type heldTierStepRig struct {
	r     *PlatformAgentReconciler
	cl    client.Client
	agent *agentv1alpha1.PlatformAgent
	quota *corev1.ResourceQuota
	now   time.Time
}

func newHeldTierStepRig(t *testing.T, latched string, clusters int64, operatorNamespace string) *heldTierStepRig {
	t.Helper()
	rig := &heldTierStepRig{now: time.Date(2026, 12, 18, 9, 0, 0, 0, time.UTC)}
	tier, _ := parseSizingTier(latched)
	rig.agent = sizingAgent(sizingProfileAuto, latched, ptr.To(clusters), nil)
	rig.agent.Status.Sizing = &agentv1alpha1.SizingStatus{
		ActiveTier:         latched,
		DesiredTier:        latched,
		Trigger:            sizingTriggerUtilization,
		LastTransitionTime: ptr.To(metav1.NewTime(rig.now)),
	}
	proxy := sizedWorkloadsOn(rig.agent, tier, true)[0]
	standard := sizedWorkloadsOn(rig.agent, tier, false)
	// 1Gi free: the same-tier upgrade does not fit, so the first pass holds it.
	rig.quota = sizingQuota("platform-baseline-quota", "100Gi", "99Gi")
	scheme := setupScheme()
	rig.cl = fake.NewClientBuilder().WithScheme(scheme).
		WithObjects(rig.agent, proxy, standard[1], standard[2], rig.quota).
		WithStatusSubresource(rig.agent).Build()
	rig.r = &PlatformAgentReconciler{
		Client:            rig.cl,
		APIReader:         rig.cl,
		Scheme:            scheme,
		Recorder:          record.NewFakeRecorder(32),
		autopilot:         true,
		autopilotResolved: true,
		OperatorNamespace: operatorNamespace,
		nowFn:             func() time.Time { return rig.now },
		UtilizationReader: func(context.Context, *agentv1alpha1.PlatformAgent) (SizingUtilizationSample, error) {
			return idleSample(rig.now), nil
		},
	}
	if err := rig.r.resolveSizingTier(context.Background(), rig.agent); err != nil {
		t.Fatalf("first pass: %v", err)
	}
	if !rig.r.isSizingUpgradeHeld(rig.agent) || rig.agent.Status.EffectiveSizingTier != latched {
		t.Fatalf("after the first pass: tier %q, held %v; want %q and held", rig.agent.Status.EffectiveSizingTier, rig.r.isSizingUpgradeHeld(rig.agent), latched)
	}
	return rig
}

// setFree leaves free of the quota's requests.memory unused.
func (rig *heldTierStepRig) setFree(t *testing.T, free string) {
	t.Helper()
	live := &corev1.ResourceQuota{}
	if err := rig.cl.Get(context.Background(), client.ObjectKeyFromObject(rig.quota), live); err != nil {
		t.Fatalf("get quota: %v", err)
	}
	used := live.Spec.Hard[corev1.ResourceRequestsMemory].DeepCopy()
	used.Sub(resource.MustParse(free))
	live.Status.Used[corev1.ResourceRequestsMemory] = used
	if err := rig.cl.Update(context.Background(), live); err != nil {
		t.Fatalf("update quota: %v", err)
	}
}

// While the same-tier upgrade is held, the gateway and the shell run below
// the running tier's Autopilot rows, so a step up rolls them from there. The
// quota gate has to measure that roll: the tier step alone is 8Gi here, and
// the roll from the held templates is 11392Mi.
func TestAStepUpWhileTheUpgradeIsHeldMeasuresTheRollFromTheHeldRows(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct{ free, want string }{
		{free: "9Gi", want: sizingProfileMedium},
		{free: "11391Mi", want: sizingProfileMedium},
		{free: "11392Mi", want: sizingProfileFleet},
	} {
		t.Run(tc.free, func(t *testing.T) {
			t.Parallel()
			rig := newHeldTierStepRig(t, sizingProfileMedium, 30, "")
			rig.setFree(t, tc.free)
			if err := rig.r.resolveSizingTier(context.Background(), rig.agent); err != nil {
				t.Fatalf("second pass: %v", err)
			}
			if got := rig.agent.Status.EffectiveSizingTier; got != tc.want {
				t.Errorf("EffectiveSizingTier = %q with %s free, want %q", got, tc.free, tc.want)
			}
		})
	}
}

// A step down with the broker's surge and the release of a held upgrade ask
// the quota for room in the same pass. The step down goes ahead on the
// surge's room alone; the hold stays unless the quota takes the two together
// (4Gi of surge and 3200Mi of upgrade here).
func TestAStepDownReleasesAHeldUpgradeOnlyWhenTheQuotaTakesBoth(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		free string
		held bool
	}{
		{free: "5Gi", held: true},
		{free: "7295Mi", held: true},
		{free: "7296Mi", held: false},
	} {
		t.Run(tc.free, func(t *testing.T) {
			t.Parallel()
			rig := newHeldTierStepRig(t, sizingProfileFleet, 3, "kubeagents-system")
			rig.setFree(t, tc.free)
			rig.now = rig.now.Add(sizingTransitionCooldown)
			if err := rig.r.resolveSizingTier(context.Background(), rig.agent); err != nil {
				t.Fatalf("second pass: %v", err)
			}
			if got := rig.agent.Status.EffectiveSizingTier; got != sizingProfileMedium {
				t.Fatalf("EffectiveSizingTier = %q with %s free, want %q: the surge fits", got, tc.free, sizingProfileMedium)
			}
			if got := rig.r.isSizingUpgradeHeld(rig.agent); got != tc.held {
				t.Errorf("isSizingUpgradeHeld = %v with %s free, want %v", got, tc.free, tc.held)
			}
		})
	}
}

// A ResourceQuota scoped by PriorityClass needs admission's answer on the
// class the pods get. While the dry run that asks is refused the upgrade is
// held, although the quota itself has room.
func TestSameTierAutopilotUpgradeHoldsWhileThePriorityClassIsUnanswered(t *testing.T) {
	t.Parallel()
	scoped := sizingQuota("cluster-services-quota", "100Gi", "1Gi")
	scoped.Spec.ScopeSelector = &corev1.ScopeSelector{MatchExpressions: []corev1.ScopedResourceSelectorRequirement{
		{ScopeName: corev1.ResourceQuotaScopePriorityClass, Operator: corev1.ScopeSelectorOpIn, Values: []string{"cluster-services"}},
	}}
	funcs := fakeServerSideApplyInterceptors()
	funcs.Create = func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
		if _, isPod := obj.(*corev1.Pod); isPod {
			return errors.New("admission webhook denied the dry run")
		}
		return c.Create(ctx, obj, opts...)
	}
	rig := newUpgradeHoldRig(t, sizingProfileMedium, 12, funcs, scoped)
	if err := rig.r.resolveSizingTier(context.Background(), rig.agent); err != nil {
		t.Fatalf("resolveSizingTier: %v", err)
	}
	if !rig.r.isSizingUpgradeHeld(rig.agent) {
		t.Errorf("isSizingUpgradeHeld = false, want true until admission answers the priority class")
	}
	rig.assertPreUpgradeRequests(t)
}

// An explicit profile is applied without the quota check, so a hold set under
// auto ends when the CR names the tier: the two workloads take the Autopilot
// rows on the next pass.
func TestExplicitProfileClearsTheSameTierUpgradeHold(t *testing.T) {
	t.Parallel()
	rig := newUpgradeHoldRig(t, sizingProfileMedium, 12, fakeServerSideApplyInterceptors(), sizingQuota("platform-baseline-quota", "10Gi", "9Gi"))
	if err := rig.r.resolveSizingTier(context.Background(), rig.agent); err != nil {
		t.Fatalf("resolveSizingTier (auto): %v", err)
	}
	if !rig.r.isSizingUpgradeHeld(rig.agent) {
		t.Fatalf("isSizingUpgradeHeld = false under auto with 1Gi free, want true")
	}
	rig.agent.Spec.Deployment.SizingProfile = sizingProfileMedium
	if err := rig.r.resolveSizingTier(context.Background(), rig.agent); err != nil {
		t.Fatalf("resolveSizingTier (explicit medium): %v", err)
	}
	if rig.r.isSizingUpgradeHeld(rig.agent) {
		t.Errorf("isSizingUpgradeHeld = true under an explicit profile, want false")
	}
	sidecar, shell := rig.renderedRequests(t)
	assertQuantity(t, sidecar, corev1.ResourceMemory, agentAPIAuthMediumAutopilotMemoryRequest)
	assertQuantity(t, shell, corev1.ResourceMemory, shellSandboxMediumAutopilotMemoryRequest)
}

// A held upgrade leaves the gateway and the shell at the Standard rows, which
// is where they settle. The settled check has to compare them there, or the
// hold would stop every tier step: here an idle fleet install steps down to
// medium while the hold stands.
func TestHeldSameTierUpgradeStillStepsDown(t *testing.T) {
	t.Parallel()
	t0 := time.Date(2026, 12, 18, 9, 0, 0, 0, time.UTC)
	now := t0
	agent := sizingAgent(sizingProfileAuto, sizingProfileFleet, ptr.To[int64](3), nil)
	agent.Status.Sizing = &agentv1alpha1.SizingStatus{
		ActiveTier:         sizingProfileFleet,
		DesiredTier:        sizingProfileFleet,
		Trigger:            sizingTriggerUtilization,
		LastTransitionTime: ptr.To(metav1.NewTime(t0)),
	}
	// Settled workloads: the proxy at fleet's Autopilot row, the gateway and
	// the shell at the rows the previous operator rendered on Autopilot.
	proxy := sizedWorkloadsOn(agent, sizingTierFleet, true)[0]
	standard := sizedWorkloadsOn(agent, sizingTierFleet, false)
	// 1Gi free: no room for fleet's or medium's Autopilot rows on the two
	// workloads, so the upgrade is held at either tier.
	quota := sizingQuota("platform-baseline-quota", "20Gi", "19Gi")
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).
		WithObjects(agent, proxy, standard[1], standard[2], quota).
		WithStatusSubresource(agent).Build()
	r := &PlatformAgentReconciler{
		Client:            cl,
		APIReader:         cl,
		Scheme:            scheme,
		Recorder:          record.NewFakeRecorder(8),
		autopilot:         true,
		autopilotResolved: true,
		nowFn:             func() time.Time { return now },
		UtilizationReader: func(context.Context, *agentv1alpha1.PlatformAgent) (SizingUtilizationSample, error) {
			return idleSample(now), nil
		},
	}
	if err := r.resolveSizingTier(context.Background(), agent); err != nil {
		t.Fatalf("first pass: %v", err)
	}
	if !r.isSizingUpgradeHeld(agent) {
		t.Fatalf("isSizingUpgradeHeld = false after the first pass, want true with 1Gi free")
	}
	if waiting := r.sizingTierUnsettledWorkload(context.Background(), agent, sizingTierFleet); waiting != "" {
		t.Errorf("sizingTierUnsettledWorkload = %q while held, want settled at the rows the hold renders", waiting)
	}
	now = t0.Add(sizingTransitionCooldown)
	if err := r.resolveSizingTier(context.Background(), agent); err != nil {
		t.Fatalf("pass after the soak and the cooldown: %v", err)
	}
	if agent.Status.EffectiveSizingTier != sizingProfileMedium {
		t.Fatalf("EffectiveSizingTier = %q, want %q: the held upgrade stopped the step down", agent.Status.EffectiveSizingTier, sizingProfileMedium)
	}
	if !r.isSizingUpgradeHeld(agent) {
		t.Errorf("isSizingUpgradeHeld = false after the step down, want true: medium's Autopilot rows do not fit either")
	}
}

// A watcher outage clears the cluster count but not remediationsOpen, which
// the broker reports. The floor is then still known, and a pass with no
// cluster count and no utilization sample must keep a standing cap.
func TestStandingCapSurvivesAWatcherOutageWithOpenRemediations(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileAuto, sizingProfileSmall, ptr.To[int64](12), nil)
	agent.Status.Usage.RemediationsOpen = ptr.To[int64](3)
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).
		WithObjects(sizingFixtures(agent, sizingQuota("platform-baseline-quota", "10Gi", "8Gi"))...).
		WithStatusSubresource(agent).Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(8), OperatorNamespace: "kubeagents-system", autopilotResolved: true}
	if err := r.resolveSizingTier(context.Background(), agent); err != nil {
		t.Fatalf("first pass: %v", err)
	}
	if cond := meta.FindStatusCondition(agent.Status.Conditions, sizingCappedByQuotaConditionType); cond == nil || cond.Status != metav1.ConditionTrue {
		t.Fatalf("SizingCappedByQuota = %+v after the first pass, want True: the fixture did not cap the step", cond)
	}
	agent.Status.Usage.ClustersRegistered = nil
	agent.Status.Usage.ClustersMonitored = nil
	if err := r.resolveSizingTier(context.Background(), agent); err != nil {
		t.Fatalf("pass during the outage: %v", err)
	}
	if cond := meta.FindStatusCondition(agent.Status.Conditions, sizingCappedByQuotaConditionType); cond == nil || cond.Status != metav1.ConditionTrue {
		t.Fatalf("SizingCappedByQuota = %+v during the outage, want the standing cap kept", cond)
	}
}

// The fleet-shape fields clear through the poll after the probes miss for the
// event streak, and hold across one missed poll.
func TestUsagePoller_FleetShapeHoldsOneMissAndClearsAfterTheStreak(t *testing.T) {
	created := usageClock(0).Add(-time.Hour)
	h := newUsageHarness(t, usageTestAgent(created), usageDefaultObjects(created)...)
	h.stub.set(gatewayAddr(), 100, ptr.To(1.0))
	h.stub.set(brokerAddr(), 0, nil)
	h.stub.setClusters(gatewayAddr(), 3, 3)
	h.stub.setFleetShape(gatewayAddr(), &usageFleetShape{Nodes: 1200, NodePools: 40, NodePoolsSeen: true, Controllers: 300, Pods: 6000, MaxClusterPods: 2600})
	h.poll(5)
	if status := h.status(); gaugeValue(status.FleetNodes) != 1200 || gaugeValue(status.FleetNodePools) != 40 || gaugeValue(status.FleetPods) != 6000 {
		t.Fatalf("after a counted probe: %+v, want the fleet-shape fields written", status)
	}
	// Every probe fails: the watcher still reports its clusters, and no body
	// carries a fleet shape.
	h.stub.setFleetShape(gatewayAddr(), nil)
	h.poll(10)
	if status := h.status(); status.FleetNodes == nil || *status.FleetNodes != 1200 {
		t.Fatalf("after one missed probe: fleetNodes = %v, want 1200 held", status.FleetNodes)
	}
	h.poll(15)
	status := h.status()
	if status.FleetNodes != nil || status.FleetNodePools != nil || status.FleetControllers != nil || status.FleetPods != nil || status.FleetMaxClusterPods != nil {
		t.Fatalf("after the miss streak: %+v, want the fleet-shape fields cleared", status)
	}
	if status.ClustersRegistered == nil || *status.ClustersRegistered != 3 {
		t.Fatalf("after the miss streak: clustersRegistered = %v, want 3 kept", status.ClustersRegistered)
	}
}
