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
	"strconv"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	policyv1 "k8s.io/api/policy/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The capability verifier: the third workload on the A2A plane, and the only
// principal on the bus that may read the `cap` bucket.
//
// Why it is a workload of its own rather than a library every component links.
// The capability chain lives in KV, and the whole design (see
// docs/architecture/09-capability-envelope.md) rests on nobody but the verifier
// being able to read it: a broker that can read a capability can also copy one,
// and copying is indistinguishable from holding. That is a subject-permission
// property, and a subject permission attaches to a bus principal, so "only the
// verifier reads" is only true if the verifier is a principal — which means a
// ServiceAccount, which means a pod. Linking the walk into the gateway and the
// executor would give both of them the read, and there would be no boundary
// left to state.
//
// It answers requests on `a2a.cap.verify.<caller>` and replies on
// `a2a.cap.reply.<caller>.*`. The caller identity is the LAST subject token of
// the request, not anything in the payload, and the server is what makes that
// trustworthy: a principal may only publish on its own verify token. So this
// Deployment's grants and the callout's derived session grants are two halves
// of one mechanism, not two configurations that happen to agree.
//
// Availability, stated rather than implied: while no verifier is ready, every
// task is REFUSED. Not queued and not degraded — an executor that cannot reach
// a verifier fails closed, which is the correct direction and an expensive one.
// Hence two replicas in a queue group, a rollout that never drops to zero, and
// a readiness probe that reports the bus connection rather than the process
// being alive. The rollout strategy protects a rollout and nothing else: a
// node drain goes through the eviction API, which reads PodDisruptionBudgets
// and not Deployment strategies, so the budget below is what keeps a drain
// from taking the second replica while the first is still rescheduling, and
// the spread constraint is what keeps the two off one node in the first place
// (#2058).

const (
	// Release surface, on the same terms as the gateway, the worker and the
	// auth callout: a bare name, resolved through a2aReleaseImage, with the
	// registry and tag taken from OPERATOR_IMAGE when it carries one and
	// from the agent image otherwise. a2aGatewayImageName carries the full
	// argument for the shape. The enumerations that have to name all four
	// live in platformagent_a2a_manifests.go, hack/check-image-inventory.sh,
	// images.json and docs/site/src/content/docs/deploy/docker-images.md.
	a2aVerifierImageName   = "a2a-verifier"
	a2aVerifierImageEnvVar = "A2A_VERIFIER_IMAGE"

	// a2aVerifierStatusPort serves readiness and health. Same number as the
	// callout's, on a different pod.
	a2aVerifierStatusPort = 8080

	// a2aVerifierPDBMaxUnavailable is the budget's one field, and it is
	// maxUnavailable rather than minAvailable for buildPlatformPDB's reason:
	// agents/platform/governance/obtainability_audit_sop.md §3.3 ("Always
	// maxUnavailable, never minAvailable") and §3.4, where minAvailable
	// against a replica count that has since shrunk is the budget that
	// wedges every drain, auto-repair and scale-down on the cluster until a
	// human deletes it. One at two replicas means a drain may evict one
	// verifier and must wait for it to be ready again before the other goes,
	// which is the whole protection: zero ready verifiers is every task
	// refused, terminally.
	a2aVerifierPDBMaxUnavailable = 1

	// The spread constraint, per §3.8 of the same SOP: one entry, maxSkew 1,
	// keyed on the node. Hostname rather than zone because the failure this
	// guards is one node's drain taking both replicas, and a zone key is
	// satisfied by two pods on one node. A topology spread rather than pod
	// anti-affinity because it is the shape §3.8's remediation prescribes
	// and the shape the chart already renders for its own multi-replica
	// workloads (charts/kube-agents/templates/_helpers.tpl,
	// kube-agents.topologySpreadConstraints, whose comment is the canonical
	// home for the argument); the operator renders neither mechanism
	// anywhere else, so that helper is the precedent this follows. Being
	// advisory, the spread has no audit behind it here: §3.19, the check for
	// a spread the scheduler ignored, reads placement off the EndpointSlices
	// of a Service the workload backs, and nothing fronts the verifier with
	// one. The budget is the enforced half; the spread is a preference.
	a2aVerifierSpreadTopologyKey = "kubernetes.io/hostname"
	a2aVerifierSpreadMaxSkew     = 1
	// a2aVerifierSpreadMatchLabelKey scopes the skew to one ReplicaSet, for
	// the chart helper's reason. Without it the constraint counts old and
	// new pods together during a rollout: with two nodes holding one replica
	// each, the surge pod lands beside an old one, the controller deletes
	// the old pod that shares a node, and the second new pod then sees a tie
	// and can land beside the first — both live verifiers on one node until
	// the next rollout, which is the placement this constraint exists to
	// prevent, reached through ordinary use. pod-template-hash is the label
	// the Deployment controller stamps per revision, and the field is on by
	// default from Kubernetes 1.27 (MatchLabelKeysInPodTopologySpread),
	// inside the chart's 1.29 floor (charts/kube-agents/Chart.yaml,
	// kubeVersion ">=1.29.0-0"). The floor is doing work here rather than
	// being a footnote: on a server with that gate off the API server DROPS
	// the field at admission, silently — the render test still passes, the
	// pods still schedule, and the rollout re-co-location above happens
	// unseen. Nothing here reads the live object back for it; the floor is
	// what rules the case out.
	a2aVerifierSpreadMatchLabelKey = "pod-template-hash"
)

func a2aVerifierImage() string {
	return a2aReleaseImage(a2aVerifierImageEnvVar, a2aVerifierImageName)
}

// buildA2AVerifierServiceAccount is the verifier's identity, and it is a bus
// identity: unlike the callout — which cannot authenticate through itself and
// so holds a password — the verifier authenticates with a projected token the
// callout resolves, like the provision Job and every session pod.
//
// That is a deliberate difference from the gateway, which still holds a static
// nats.conf password. No shared secret exists for the component that can read
// every capability in flight, and none should: a Secret read would otherwise
// be a capability read. The gateway's password is a sequencing artefact and is
// recorded as one; this account is what the shape looks like when it is right.
//
// It holds no RBAC. The token exists to be presented to NATS.
func buildA2AVerifierServiceAccount(agent *agentv1alpha1.PlatformAgent) *corev1.ServiceAccount {
	return &corev1.ServiceAccount{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ServiceAccount"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aVerifierName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "verifier"),
		},
	}
}

// a2aVerifierPodSelector is the one label set that names the verifier's pods
// and nothing else in the namespace. The Deployment selects on it, the pods
// carry it, and the NetworkPolicy, the PodDisruptionBudget and the spread
// constraint all select on it — through this function rather than each
// spelling the map, so that a budget or a fence cannot drift onto a selector
// the pods no longer match. It is deliberately NOT a2aLabels: those are shared
// by every component of the next stack, and a budget keyed on them would
// count the callout's and the gateway's pods toward the verifier's allowance.
//
// A fresh map on every call, because the Deployment builder extends its copy
// into the pod labels.
func a2aVerifierPodSelector(agent *agentv1alpha1.PlatformAgent) map[string]string {
	return map[string]string{"app": a2aVerifierName(agent)}
}

// buildA2AVerifierDeployment renders the service with the capability
// bucket's floor age, which is the bound on an install no profile raises
// past it. reconcileA2AVerifier renders it with the computed bound.
func buildA2AVerifierDeployment(agent *agentv1alpha1.PlatformAgent) *appsv1.Deployment {
	return buildA2AVerifierDeploymentWithCapAge(agent, a2aCapBucketMinAge)
}

// buildA2AVerifierDeploymentWithCapAge renders the service, passing capAge,
// the capability bucket's age bound (a2aCapBucketAge), to the verifier: at
// start it raises an existing bucket's max age to it (#8958).
func buildA2AVerifierDeploymentWithCapAge(agent *agentv1alpha1.PlatformAgent, capAge time.Duration) *appsv1.Deployment {
	name := a2aVerifierName(agent)
	labels := a2aLabels(agent, "verifier")
	selector := a2aVerifierPodSelector(agent)
	podLabels := a2aLabels(agent, "verifier")
	for k, v := range selector {
		podLabels[k] = v
	}

	dep := &appsv1.Deployment{
		TypeMeta:   metav1.TypeMeta{APIVersion: "apps/v1", Kind: "Deployment"},
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: labels},
		Spec: appsv1.DeploymentSpec{
			// Two, for the callout's reason turned up one notch: one replica
			// is a single point of failure in front of every task, not only
			// in front of every new connection. They join a NATS queue group,
			// so exactly one answers each verify request.
			Replicas: ptr.To(int32(2)),
			Selector: &metav1.LabelSelector{MatchLabels: selector},
			Strategy: appsv1.DeploymentStrategy{
				Type: appsv1.RollingUpdateDeploymentStrategyType,
				RollingUpdate: &appsv1.RollingUpdateDeployment{
					// Never drop below the running count. A moment with zero
					// ready verifiers is a moment when every submission is
					// refused, and the refusal is terminal on the task — the
					// executor does not retry it.
					MaxUnavailable: ptr.To(intstr.FromInt32(0)),
					MaxSurge:       ptr.To(intstr.FromInt32(1)),
				},
			},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: podLabels},
				Spec: corev1.PodSpec{
					ImagePullSecrets:   resolveImagePullSecrets(agent.Spec.Deployment),
					ServiceAccountName: name,
					// Two replicas on two nodes, so that the drain the budget
					// rate-limits is a drain of one of them. Advisory
					// (ScheduleAnyway), not required, for two reasons that
					// compound. A single-node dev install has to come up,
					// and a required spread on the hostname would leave its
					// second replica Pending forever. And this Deployment
					// rolls with MaxUnavailable 0 / MaxSurge 1, so a roll
					// needs a THIRD verifier pod to schedule while the two
					// old ones hold their nodes: on a two-node cluster a
					// DoNotSchedule spread has nowhere to put it, the surge
					// pod pends, and the rollout never completes. The SOP's
					// §3.8 prescribes ScheduleAnyway for the same reason.
					TopologySpreadConstraints: []corev1.TopologySpreadConstraint{{
						MaxSkew:           a2aVerifierSpreadMaxSkew,
						TopologyKey:       a2aVerifierSpreadTopologyKey,
						WhenUnsatisfiable: corev1.ScheduleAnyway,
						LabelSelector:     &metav1.LabelSelector{MatchLabels: a2aVerifierPodSelector(agent)},
						MatchLabelKeys:    []string{a2aVerifierSpreadMatchLabelKey},
					}},
					// No default-audience token. The only credential this pod
					// carries is the projected bus token below, and the
					// account it names holds no RBAC, so a second token would
					// be a credential with no purpose on the one pod whose
					// reads are the design's secret.
					AutomountServiceAccountToken: ptr.To(false),
					SecurityContext: &corev1.PodSecurityContext{
						RunAsNonRoot:   ptr.To(true),
						RunAsUser:      ptr.To(int64(1000)),
						SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
					},
					Containers: []corev1.Container{{
						Name:  a2aVerifierContainerName,
						Image: a2aVerifierImage(),
						// #1259, on the same distroless base the gateway and
						// the callout carry it for: the image's WORKDIR
						// /home/nonroot is 0700 owned by 65532, and this pod
						// runs as 1000. Latent today because the binary never
						// stats ".", which is exactly why it is set here
						// rather than left for the change that would.
						WorkingDir: "/",
						Env: []corev1.EnvVar{
							{Name: "NATS_URL", Value: a2aNATSClientURL(agent)},
							a2aNATSCAFileEnvVar(),
							// NATS_USER is deliberately ABSENT. The binary
							// takes the static-password path only when it is
							// set, and warns when it does; unset is the
							// projected-token path, which is the one this
							// Deployment means.
							{Name: "POD_NAMESPACE", ValueFrom: &corev1.EnvVarSource{FieldRef: &corev1.ObjectFieldSelector{
								FieldPath: "metadata.namespace",
							}}},
							// The bucket's age bound, in whole seconds. A
							// change rolls the verifier, whose start raises
							// the bucket's age to it.
							{Name: a2aCapBucketMaxAgeEnv, Value: strconv.Itoa(int(capAge / time.Second))},
						},
						VolumeMounts: []corev1.VolumeMount{a2aBusTokenVolumeMount(), a2aNATSCABundleMount()},
						Ports:        []corev1.ContainerPort{{Name: "status", ContainerPort: a2aVerifierStatusPort}},
						ReadinessProbe: &corev1.Probe{
							ProbeHandler: corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{
								Path: "/readyz", Port: intstr.FromInt32(a2aVerifierStatusPort),
							}},
							PeriodSeconds:    5,
							FailureThreshold: 3,
						},
						// Liveness does not consult the bus, on the callout's
						// reasoning: a verifier that cannot reach NATS should
						// leave the queue group, not restart. The client
						// reconnects on its own backoff and a restart discards
						// nothing useful while making the outage longer.
						LivenessProbe: &corev1.Probe{
							ProbeHandler: corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{
								Path: "/healthz", Port: intstr.FromInt32(a2aVerifierStatusPort),
							}},
							PeriodSeconds:    10,
							FailureThreshold: 6,
						},
						// Named constants through the shared builder, which is
						// where the rest of the next stack's sizes live; the
						// reasoning for a cpu limit as well as a memory one is
						// with them.
						Resources: a2aResources(a2aVerifierCPURequest, a2aVerifierMemoryRequest,
							a2aVerifierCPULimit, a2aVerifierMemoryLimit),
						SecurityContext: hardenedSecurityContext(),
					}},
					Volumes: []corev1.Volume{a2aBusTokenVolumeSource(), a2aNATSCABundleVolume(agent)},
				},
			},
		},
	}
	withA2ATiersFile(agent, &dep.Spec.Template.Spec, a2aVerifierContainerName)
	return dep
}

// buildA2AVerifierPDB is the eviction-side half of the availability statement
// above. The rollout strategy keeps a ROLLOUT from dropping to zero ready
// verifiers; nothing in a Deployment keeps a node DRAIN from doing it, because
// a drain evicts through the eviction API, and the only object that API
// consults is a PodDisruptionBudget whose selector matches the pod. The
// platform PDB (buildPlatformPDB) selects `app: <agent>-gateway` and so does
// not reach these pods — obtainability_audit_sop.md §3.3's `no-pdb` finding,
// on the one workload here whose outage is a terminal refusal rather than a
// retry.
//
// Selector and name come from the same helpers as the Deployment's, so the
// budget cannot be left selecting pods a later edit relabelled; the test
// asserts equality with the Deployment's selector rather than that a budget
// exists. maxUnavailable: 1, never minAvailable — the constant's comment has
// the argument. Labelled as a verifier object so a residue sweep sees it.
//
// The budget counts READY pods, and this workload's readiness is borrowed
// from a sibling, which is why the unhealthy-pod policy below is not left at
// its default.
func buildA2AVerifierPDB(agent *agentv1alpha1.PlatformAgent) *policyv1.PodDisruptionBudget {
	return &policyv1.PodDisruptionBudget{
		TypeMeta: metav1.TypeMeta{APIVersion: "policy/v1", Kind: "PodDisruptionBudget"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aVerifierName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "verifier"),
		},
		Spec: policyv1.PodDisruptionBudgetSpec{
			MaxUnavailable: ptr.To(intstr.FromInt32(a2aVerifierPDBMaxUnavailable)),
			Selector:       &metav1.LabelSelector{MatchLabels: a2aVerifierPodSelector(agent)},
			// AlwaysAllow rather than the IfHealthyBudget default. /readyz
			// is "connected to the bus and bound to the bucket", so while
			// the bus is down (a single-server bus restarting, or every
			// server of a cluster gone) — or its PVC is Pending, or the
			// provision Job has failed — BOTH
			// verifiers are Running and NotReady. Under the default that
			// is currentHealthy 0 against desiredHealthy 1, zero
			// disruptions allowed, and the eviction API answering 429 for
			// either pod until the bus returns, which in the failed-Job
			// and Pending-PVC cases is never without a human: a budget
			// guarding a workload that is already fully down, and holding
			// the drain of the node it sits on for nothing. KEP-3017 added
			// this policy for exactly that shape. A Running pod that is
			// not Ready may be evicted regardless of the budget, and
			// maxUnavailable: 1 still governs the ready ones, which are
			// the only ones whose loss refuses a task. On by default since
			// 1.27, inside the chart's 1.29 floor.
			UnhealthyPodEvictionPolicy: ptr.To(policyv1.AlwaysAllow),
		},
	}
}

// buildA2AVerifierNetworkPolicy fences the verifier: DNS and the bus, nothing
// else, in either direction.
//
// The callout gets no policy of its own because it must reach the API server
// to run a TokenReview. The verifier must not — it never talks to Kubernetes,
// its ServiceAccount holds no RBAC, and its only credential is delivered by
// the kubelet through a volume rather than fetched over the network. So the
// egress allowlist is two destinations, and the absence of a 443 rule is the
// control: a verifier that has been made to run somebody else's code cannot
// carry what it read out of the cluster over the pod network.
//
// Ingress carries no rules on purpose. Nothing dials the verifier — requests
// arrive over NATS, which is egress from here — so a listener on this pod that
// something could reach would be an accident. The readiness and liveness
// probes enter from the node over the kubelet path, which NetworkPolicy does
// not govern, so they are unaffected; the status port is deliberately fronted
// by no Service for the same reason.
func buildA2AVerifierNetworkPolicy(agent *agentv1alpha1.PlatformAgent, dnsClusterIPs []string) *networkingv1.NetworkPolicy {
	return &networkingv1.NetworkPolicy{
		TypeMeta: metav1.TypeMeta{APIVersion: "networking.k8s.io/v1", Kind: "NetworkPolicy"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aVerifierNetpolName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "verifier-netpol"),
		},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{MatchLabels: a2aVerifierPodSelector(agent)},
			PolicyTypes: []networkingv1.PolicyType{
				networkingv1.PolicyTypeIngress,
				networkingv1.PolicyTypeEgress,
			},
			Egress: []networkingv1.NetworkPolicyEgressRule{
				{
					Ports: []networkingv1.NetworkPolicyPort{udpPort(a2aDNSPort), tcpPort(a2aDNSPort)},
					To:    clusterDNSPeers(dnsClusterIPs),
				},
				{
					Ports: []networkingv1.NetworkPolicyPort{tcpPort(a2aNATSClientPort)},
					To: []networkingv1.NetworkPolicyPeer{
						namespacedPodPeer(agent.Namespace, map[string]string{
							labelPartOf:       a2aPartOf,
							a2aComponentLabel: "nats",
						}),
					},
				},
			},
		},
	}
}

// reconcileA2AVerifier applies the verifier's objects in dependency order: the
// identity first, because the Deployment mounts a token for it and a pod that
// names a missing ServiceAccount is rejected at admission; the budget after
// the Deployment whose pods it selects.
// Its fence is not applied here: it rides the shared NetworkPolicy loop in
// reconcileA2ANetworkFences with the bus and session fences, so all three appear and
// disappear with the stack they fence, including through the skew freeze.
//
// The budget goes through clearForeignPDBBudgetField on its way to the apply,
// as the platform budget does in reconcilePodDisruptionBudget. A PDB is the
// one object a forced server-side apply cannot recover from a hand edit: its
// two budget fields are mutually exclusive, the apply does not remove a field
// it never owned, and the merged object is refused. Without the clear, an
// administrator who set minAvailable on this budget would fail every
// reconcile of the CR from then on — the fences and the provision Job after
// this step included.
func (r *PlatformAgentReconciler) reconcileA2AVerifier(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	capAge, _, err := r.a2aCapBucketAgeFor(ctx, agent)
	if err != nil {
		return err
	}
	owned := []client.Object{
		buildA2AVerifierServiceAccount(agent),
		buildA2AVerifierDeploymentWithCapAge(agent, capAge),
		buildA2AVerifierPDB(agent),
	}
	for _, obj := range owned {
		if err := ctrl.SetControllerReference(agent, obj, r.Scheme); err != nil {
			return err
		}
		if pdb, isPDB := obj.(*policyv1.PodDisruptionBudget); isPDB {
			if err := r.clearForeignPDBBudgetField(ctx, pdb); err != nil {
				return err
			}
		}
		if err := r.applyManaged(ctx, agent, obj); err != nil {
			return fmt.Errorf("failed to apply A2A verifier %T: %w", obj, err)
		}
	}
	return nil
}
