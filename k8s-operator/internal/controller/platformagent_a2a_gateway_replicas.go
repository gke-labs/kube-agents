package controller

import (
	"context"
	"fmt"
	"os"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	policyv1 "k8s.io/api/policy/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The A2A gateway at more than one replica (docs/designs/gateway-replicas.md,
// "Operator changes"): one replica holds the Lease and does the work, the
// others stand by. The operator renders more than one only once it knows the
// gateway image runs the election, since a gateway from before it holds no
// Lease and would act beside an elected one.
const (
	// gatewayElectedConditionType records that a gateway pod holds the Lease,
	// and the image it runs, in the message.
	gatewayElectedConditionType = "GatewayElected"
	gatewayElectedReason        = "LeaseHeld"
	// a2aGatewayDefaultReplicas is the replica count under next when the CR
	// names none: the active replica and one standby.
	a2aGatewayDefaultReplicas = int32(2)
	// a2aGatewayMaxReplicas is the CRD's maximum, held here too for a CR an
	// older CRD admitted: the count feeds the namespace pod quota.
	a2aGatewayMaxReplicas = int32(5)
	// a2aGatewayPDBMaxUnavailable lets a drain take one replica at a time.
	a2aGatewayPDBMaxUnavailable = 1
	// a2aGatewaySpreadTopologyKey spreads the replicas over zones, so a zone
	// outage leaves a standby. ScheduleAnyway, so a one-zone install still
	// schedules both.
	a2aGatewaySpreadTopologyKey = "topology.kubernetes.io/zone"
	a2aGatewaySpreadMaxSkew     = 1
	// a2aGatewaySpreadMatchLabelKey counts only the current ReplicaSet's pods,
	// as the callout's spread does, so a rollout's surge pod isn't placed
	// against the pods it replaces.
	a2aGatewaySpreadMatchLabelKey = "pod-template-hash"
	// a2aGatewayElectionRecheck is how soon a pass comes back to look for an
	// election while the gateway is held at one replica. Longer than the
	// pending stack's 30s requeue, so a pass waiting on a roll still comes
	// back sooner than a settled one.
	a2aGatewayElectionRecheck = 60 * time.Second
	// a2aGatewaySurgePods is the extra pod a rolling update of two or more
	// replicas starts before it stops an old one (maxSurge 1).
	a2aGatewaySurgePods = int64(1)
	// a2aGatewayScaleSettleRecheck is how soon a pass comes back while a
	// switch to Recreate waits for the Deployment controller to observe the
	// replica change written before it (a2aGatewayRecreateStepFor). The
	// Deployment watch usually wakes the pass first.
	a2aGatewayScaleSettleRecheck = 10 * time.Second
	// a2aGatewayScaleSettleWarnAfter is how long that wait runs before it is
	// logged at the default level: past it, the Deployment controller isn't
	// observing the gateway Deployment.
	a2aGatewayScaleSettleWarnAfter = 2 * time.Minute
)

// a2aGatewayReplicas is the replica count the CR asks for under next:
// spec.deployment.availability.a2aGateway.replicas, or two.
func a2aGatewayReplicas(agent *agentv1alpha1.PlatformAgent) int32 {
	if d := agent.Spec.Deployment; d != nil && d.Availability != nil && d.Availability.A2AGateway != nil {
		if r := d.Availability.A2AGateway.Replicas; r != nil && *r >= 1 {
			return min(*r, a2aGatewayMaxReplicas)
		}
	}
	return a2aGatewayDefaultReplicas
}

// a2aGatewayImageFromRelease reports whether the gateway image comes from
// the operator's own release (a2aReleaseImage's second rung), which runs the
// election by construction: no A2A_GATEWAY_IMAGE pin, and an operator image
// that names a tag.
func a2aGatewayImageFromRelease() bool {
	if os.Getenv(a2aGatewayImageEnvVar) != "" {
		return false
	}
	op := os.Getenv(operatorImageEnvVar)
	return op != "" && imageRefHasTag(op)
}

// observeA2AGatewayElection reads which image the pod holding the gateway's
// Lease runs. It returns nil when it can't tell (no Lease, no holder, the
// holder's pod gone, a read that failed), so the caller keeps what the CR
// already records rather than dropping replicas on a transient miss.
func (r *PlatformAgentReconciler) observeA2AGatewayElection(ctx context.Context, agent *agentv1alpha1.PlatformAgent) *string {
	// The holder's pod through the same lookup the TASKS wait reads
	// (a2aGatewayLeader): only a live pod of this gateway's Deployment
	// counts, since a Lease taken by something else proves nothing about the
	// image the operator renders.
	leader, err := r.a2aGatewayLeader(ctx, agent)
	if err != nil {
		logf.FromContext(ctx).V(1).Info("the A2A gateway Lease holder could not be read", "err", err.Error())
		return nil
	}
	if leader == nil {
		return nil
	}
	for _, c := range leader.Pod.Spec.Containers {
		if c.Name == a2aGatewayContainerName {
			return ptr.To(c.Image)
		}
	}
	return nil
}

// gatewayElectedImage is the image the GatewayElected condition should
// name, or "" for none. observed is what observeA2AGatewayElection read this
// pass (nil when it couldn't tell, or didn't run). The condition describes
// the gateway that's running: it's cleared with the election off, and when
// the gateway rolls to an image outside the operator's release
// that no elected pod has run yet.
func gatewayElectedImage(agent *agentv1alpha1.PlatformAgent, observed *string) string {
	if !a2aGatewayElectionEnabled() {
		return ""
	}
	elected := ""
	if c := meta.FindStatusCondition(agent.Status.Conditions, gatewayElectedConditionType); c != nil && c.Status == metav1.ConditionTrue {
		elected = c.Message
	}
	if observed != nil {
		elected = *observed
	}
	if elected != "" && elected != a2aGatewayImage() && !a2aGatewayImageFromRelease() {
		return ""
	}
	return elected
}

func gatewayElectedConditionCurrent(agent *agentv1alpha1.PlatformAgent, image string) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, gatewayElectedConditionType)
	if image == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue && existing.Message == image
}

func setGatewayElectedCondition(agent *agentv1alpha1.PlatformAgent, image string, now metav1.Time) {
	if image == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, gatewayElectedConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               gatewayElectedConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             gatewayElectedReason,
		Message:            image,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

// a2aGatewayScaleOutAllowed reports whether elected may scale the gateway
// out this pass. An election read this pass on that image may. A record
// carried from an earlier pass only keeps a gateway already scaled out with
// the election's env: it proves the image can elect, not that the running
// pods do, and an operator rolled back and forward again leaves a record
// over a gateway running unelected.
func a2aGatewayScaleOutAllowed(observed *string, elected string, live *appsv1.Deployment, exists bool) bool {
	if elected == "" {
		return false
	}
	if observed != nil && *observed == elected {
		return true
	}
	if !exists || live.Spec.Strategy.Type != appsv1.RollingUpdateDeploymentStrategyType {
		return false
	}
	for _, c := range live.Spec.Template.Spec.Containers {
		if c.Name != a2aGatewayContainerName {
			continue
		}
		for _, e := range c.Env {
			if e.Name == a2aGatewayLeaseEnvVar {
				return true
			}
		}
	}
	return false
}

// minPositive is the smaller positive duration, or zero when neither is positive.
func minPositive(a, b time.Duration) time.Duration {
	if a <= 0 {
		if b <= 0 {
			return 0
		}
		return b
	}
	if b <= 0 || a <= b {
		return a
	}
	return b
}

// scaleOutA2AGateway renders the CR's replica count and a rolling update
// once elected names a gateway that runs the election on the image rendered
// (gatewayElectedImage has already dropped any other). Until then the
// Deployment stays as buildA2AGatewayDeployment renders it: one replica,
// Recreate. Two or more roll with a surge pod, so the new pod comes up as a
// standby before an old one stops; one rolls by stopping the old pod first,
// for a namespace with no room for a surge.
func scaleOutA2AGateway(dep *appsv1.Deployment, agent *agentv1alpha1.PlatformAgent, elected string) {
	if elected == "" {
		return
	}
	replicas := a2aGatewayReplicas(agent)
	surge, unavailable := intstr.FromInt32(1), intstr.FromInt32(0)
	if replicas == 1 {
		surge, unavailable = intstr.FromInt32(0), intstr.FromInt32(1)
	}
	dep.Spec.Replicas = ptr.To(replicas)
	dep.Spec.Strategy = appsv1.DeploymentStrategy{
		Type:          appsv1.RollingUpdateDeploymentStrategyType,
		RollingUpdate: &appsv1.RollingUpdateDeployment{MaxSurge: &surge, MaxUnavailable: &unavailable},
	}
}

// a2aGatewayTopologySpread spreads the gateway's replicas over zones.
func a2aGatewayTopologySpread(agent *agentv1alpha1.PlatformAgent) []corev1.TopologySpreadConstraint {
	return []corev1.TopologySpreadConstraint{{
		MaxSkew:           a2aGatewaySpreadMaxSkew,
		TopologyKey:       a2aGatewaySpreadTopologyKey,
		WhenUnsatisfiable: corev1.ScheduleAnyway,
		LabelSelector:     &metav1.LabelSelector{MatchLabels: map[string]string{"app": a2aGatewayName(agent)}},
		MatchLabelKeys:    []string{a2aGatewaySpreadMatchLabelKey},
	}}
}

// a2aGatewayStandbyPods is what the gateway adds to the namespace pod quota
// beyond the one pod a2aQuotaHeadroom counts: its standbys, and a rolling
// update's surge pod, while the CR asks for more than one replica under the
// election. No golden renders the scale-out (no pod holds the Lease there), so
// it's counted apart, as the MCP server is.
func a2aGatewayStandbyPods(agent *agentv1alpha1.PlatformAgent) int64 {
	if !a2aGatewayElectionEnabled() {
		return 0
	}
	replicas := int64(a2aGatewayReplicas(agent))
	if replicas <= 1 {
		return 0
	}
	return replicas - 1 + a2aGatewaySurgePods
}

// reconcileA2AGatewayPDB applies the gateway's budget while it runs more than
// one replica and removes it otherwise. A hand-set minAvailable is cleared
// first, as for every budget this controller owns (clearForeignPDBBudgetField).
func (r *PlatformAgentReconciler) reconcileA2AGatewayPDB(ctx context.Context, agent *agentv1alpha1.PlatformAgent, scaledOut bool) error {
	pdb := buildA2AGatewayPDB(agent)
	if !scaledOut {
		return r.deleteA2AObjectIfOwned(ctx, agent, pdb, r.Client, nil)
	}
	if err := ctrl.SetControllerReference(agent, pdb, r.Scheme); err != nil {
		return err
	}
	if err := r.clearForeignPDBBudgetField(ctx, pdb); err != nil {
		return err
	}
	if err := r.applyManaged(ctx, agent, pdb); err != nil {
		return fmt.Errorf("failed to apply A2A gateway PodDisruptionBudget: %w", err)
	}
	return nil
}

// buildA2AGatewayPDB lets a drain take one gateway replica at a time.
// AlwaysAllow, as the callout's budget has: a replica that isn't Ready
// (the bus down, a lease not yet read) never holds a drain.
func buildA2AGatewayPDB(agent *agentv1alpha1.PlatformAgent) *policyv1.PodDisruptionBudget {
	return &policyv1.PodDisruptionBudget{
		TypeMeta: metav1.TypeMeta{APIVersion: "policy/v1", Kind: "PodDisruptionBudget"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aGatewayName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "gateway"),
		},
		Spec: policyv1.PodDisruptionBudgetSpec{
			MaxUnavailable:             ptr.To(intstr.FromInt32(a2aGatewayPDBMaxUnavailable)),
			Selector:                   &metav1.LabelSelector{MatchLabels: map[string]string{"app": a2aGatewayName(agent)}},
			UnhealthyPodEvictionPolicy: ptr.To(policyv1.AlwaysAllow),
		},
	}
}

// a2aGatewayRecreateStep is what a pass writes to the gateway Deployment
// when its render may switch the live object to Recreate.
type a2aGatewayRecreateStep int

const (
	// a2aGatewayApplyAll applies the render in one write.
	a2aGatewayApplyAll a2aGatewayRecreateStep = iota
	// a2aGatewayScaleFirst writes only the render's replica count, leaving
	// the live strategy and template, and applies the rest on a later pass.
	a2aGatewayScaleFirst
	// a2aGatewayWaitForScale writes nothing: the replica change is written
	// and the Deployment controller hasn't observed it yet.
	a2aGatewayWaitForScale
)

// a2aGatewayRecreateStepFor decides how the render reaches the live gateway
// Deployment (#9399). The Deployment controller treats a replica change as a
// scaling event, and its scaling path scales proportionally only under
// RollingUpdate: a write that sets Recreate and changes the replica count
// while a rolling update has two ReplicaSets active is never rolled out, and
// every later sync sees the same scaling event. So a switch to Recreate that
// also changes the replica count changes the count first, under the live
// strategy, and switches once the controller has observed it, with the count
// then unchanged. A switch with the count unchanged, and any write to a
// Deployment already on Recreate, roll in one write.
func a2aGatewayRecreateStepFor(live *appsv1.Deployment, exists bool, dep *appsv1.Deployment) a2aGatewayRecreateStep {
	if !exists || dep.Spec.Strategy.Type != appsv1.RecreateDeploymentStrategyType || live.Spec.Strategy.Type == appsv1.RecreateDeploymentStrategyType {
		return a2aGatewayApplyAll
	}
	if ptr.Deref(live.Spec.Replicas, 1) != ptr.Deref(dep.Spec.Replicas, 1) {
		return a2aGatewayScaleFirst
	}
	if live.Status.ObservedGeneration < live.Generation {
		return a2aGatewayWaitForScale
	}
	return a2aGatewayApplyAll
}

// a2aGatewayScaleHold is one wait on the Deployment controller: the
// generation waited on, and when the wait began.
type a2aGatewayScaleHold struct {
	generation int64
	since      time.Time
	logged     bool
}

// noteA2AGatewayScaleHold records a pass that holds the switch to Recreate
// for the Deployment controller, and logs it at the default level once the
// wait on one generation passes a2aGatewayScaleSettleWarnAfter.
func (r *PlatformAgentReconciler) noteA2AGatewayScaleHold(ctx context.Context, agent *agentv1alpha1.PlatformAgent, live *appsv1.Deployment, now time.Time) {
	key := client.ObjectKeyFromObject(agent)
	held := a2aGatewayScaleHold{generation: live.Generation, since: now}
	if v, ok := r.gatewayScaleHeld.Load(key); ok {
		if prev := v.(a2aGatewayScaleHold); prev.generation == live.Generation {
			held = prev
		}
	}
	log := logf.FromContext(ctx).WithValues("deployment", live.Name, "generation", live.Generation,
		"observedGeneration", live.Status.ObservedGeneration, "waiting", now.Sub(held.since).Round(time.Second))
	if !held.logged && now.Sub(held.since) >= a2aGatewayScaleSettleWarnAfter {
		log.Info("the Deployment controller hasn't observed the A2A gateway Deployment's replica change; its switch to Recreate is held until it does")
		held.logged = true
	} else {
		log.V(1).Info("holding the A2A gateway Deployment's switch to Recreate until the Deployment controller observes its replica change")
	}
	r.gatewayScaleHeld.Store(key, held)
}
