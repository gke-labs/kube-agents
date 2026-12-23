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
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	goerrors "errors"
	"fmt"
	"math"
	"os"
	"slices"
	"strconv"
	"strings"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The AgentProfile dispatcher (#3655; contract on #3655 and its addenda): the
// only reader of the profiles' shared durables and the only writer of
// PROFILE_LEASES. This file renders what it runs on. The binary is PR 3's.
const (
	// a2aDispatcherImageEnvVar overrides the dispatcher's image. Unset, the
	// operator runs the release set's, derived as its other A2A images are
	// (a2aDispatcherReleaseImage); a2aProfileDispatcherEnvVar is the switch.
	// a2aDispatcherImageName is its name in the release set, which it is
	// built and published under already; a2aDispatcherReleaseImage resolves
	// it.
	a2aDispatcherImageName   = "a2a-dispatcher"
	a2aDispatcherImageEnvVar = "A2A_DISPATCHER_IMAGE"
	// a2aProfileDispatcherEnvVar turns the dispatcher off at "false", the
	// one value that does; the chart sets it from
	// operator.profileDispatcher.enabled.
	a2aProfileDispatcherEnvVar = "A2A_PROFILE_DISPATCHER"

	// a2aDispatcherUser is the dispatcher's NATS user, and so its inbox
	// prefix and its verifier caller name. The binary spells the same string.
	a2aDispatcherUser = "dispatcher"

	// a2aDispatcherBucketedGrantsEnvVar switches the dispatcher's bucketed
	// grants (#5381). On (the default), the dispatcher's map entry carries
	// only its control connection's fixed grants and the draining profiles'
	// names, the callout derives each bucket connection's per-profile grants
	// from the profile entries, and the operator renders the same switch onto
	// the dispatcher, which opens its bucket connections. "false" restores
	// the single connection with every grant in the map. The dispatcher's
	// image must move with the operator's: one from before the bucket
	// connections ignores the switch, binds no durable on its control
	// connection, and stays not Ready, which is loud, not silent.
	a2aDispatcherBucketedGrantsEnvVar = "A2A_DISPATCHER_BUCKETED_GRANTS"

	// a2aNarrowingDispatcher is the callout's NarrowingDispatcher, and
	// a2aDispatcherBuckets is lib.DispatcherBuckets. This module can't import
	// either; the callout suite parses the rendered map, and the bucket count
	// is spelled again only to reserve the bucket users here.
	a2aNarrowingDispatcher = "dispatcher"
	a2aDispatcherBuckets   = 32

	a2aDispatcherContainerName = "dispatcher"
	a2aDispatcherStatusPort    = 8080

	// a2aDispatcherMetricsPort is the dispatcher's metrics-only listener
	// (A2A_DISPATCHER_METRICS_PORT in a2a/cmd/dispatcher): its task counter
	// and duration (a2a/dispatch/metrics.go), and nothing else. One constant
	// renders the env var, the container port and the dispatcher's fence
	// (buildA2ADispatcherNetworkPolicy); the chart's
	// <agent>-a2a-dispatcher-monitoring PodMonitoring scrapes the same number.
	a2aDispatcherMetricsPort     int32 = 9098
	a2aDispatcherMetricsPortName       = "metrics"
	a2aDispatcherMetricsPortEnv        = "A2A_DISPATCHER_METRICS_PORT"

	// a2aDispatchConfigKey is lib.DispatchConfigKey; this module can't
	// import lib, and the dispatch-config test decodes the rendered
	// ConfigMap into lib's type to hold the two equal.
	a2aDispatchConfigKey = "dispatch.json"

	a2aDispatcherCPURequest    = "50m"
	a2aDispatcherMemoryRequest = "64Mi"
	a2aDispatcherCPULimit      = "500m"
	a2aDispatcherMemoryLimit   = "256Mi"

	// The worker pod labels the dispatcher selects pools by
	// (lib.ProfilePoolSelector), and the component value that distinguishes
	// a worker pod from the profile's ServiceAccounts.
	agentProfileWorkerComponent = "agentprofile-worker"
)

// a2aDispatcherImage is the dispatcher's image, or nothing when
// A2A_PROFILE_DISPATCHER turns it off. On by default: the release set's
// image (a2aDispatcherReleaseImage), with A2A_DISPATCHER_IMAGE the override.
func a2aDispatcherImage() string {
	if strings.TrimSpace(os.Getenv(a2aProfileDispatcherEnvVar)) == "false" {
		return ""
	}
	return a2aDispatcherReleaseImage()
}

// a2aDispatcherReleaseImage is the dispatcher's image as the release set
// resolves it, the way the verifier's is (a2aReleaseImage), with
// A2A_DISPATCHER_IMAGE still the override.
func a2aDispatcherReleaseImage() string {
	return strings.TrimSpace(a2aReleaseImage(a2aDispatcherImageEnvVar, a2aDispatcherImageName))
}

// a2aDispatcherEnabled reports whether this operator renders the dispatcher:
// unless A2A_PROFILE_DISPATCHER is "false".
func a2aDispatcherEnabled() bool { return a2aDispatcherImage() != "" }

// a2aDispatcherBucketedGrants reports whether the dispatcher's entry narrows
// on "dispatcher": on unless A2A_DISPATCHER_BUCKETED_GRANTS is exactly
// "false". Any other value, unset included, is on.
func a2aDispatcherBucketedGrants() bool {
	return strings.TrimSpace(os.Getenv(a2aDispatcherBucketedGrantsEnvVar)) != "false"
}

// dispatcherMapEntry is the dispatcher's identity-map entry. With bucketed
// grants off, it lists every grant: the fixed set, plus every admitted and
// draining profile's subjects (dispatcherIdentity). With them on (#5381), it
// narrows on "dispatcher". Its grants are then the fixed set alone, for the
// control connection, plus the draining profiles' names. The callout derives
// every per-profile subject from the profile entries (lib.DispatcherGrants),
// so the entry's size no longer grows with the profile count.
// held names the bound profiles kept out of the dispatcher
// (a2aHeldProfileNames). Unbucketed, the entry is built from the dispatchable
// profiles alone and leaves them out already; bucketed, the callout derives
// grants from every profile entry, so the entry lists them for it to skip.
func dispatcherMapEntry(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, draining []a2aDispatchProfile, held []string) a2aAuthMapIdentity {
	if !a2aDispatcherBucketedGrants() {
		entry, _ := a2aDispatcherMapEntry(agent, profiles, draining)
		return entry
	}
	id := dispatcherIdentity(agent, agent.Namespace, nil, nil)
	var drainingNames []string
	for _, d := range draining {
		if !slices.Contains(drainingNames, d.Name) {
			drainingNames = append(drainingNames, d.Name)
		}
	}
	return a2aAuthMapIdentity{
		ServiceAccount: id.serviceAccount,
		User:           id.user,
		Account:        id.account,
		Grants:         a2aAuthMapGrants{Publish: id.publish, Subscribe: id.subscribe},
		Narrowing:      a2aNarrowingDispatcher,
		Draining:       drainingNames,
		Held:           held,
	}
}

// a2aHeldProfileNames is the profiles the map renders entries for that are
// not dispatchable, sorted: the ones the profile hold keeps out of the
// dispatcher. Read off the rendered profile entries rather than the bound
// list, so a refused profile (no entry, and out of dispatchable too) is never
// listed, every name listed has passed its entry's checks, and the list lasts
// only as long as a hold does. Sorted, so the map's version doesn't move with
// the order the cache lists profiles in.
func a2aHeldProfileNames(entries []a2aAuthMapIdentity, dispatchable []agentv1alpha1.AgentProfile) []string {
	var held []string
	for _, e := range entries {
		if e.Narrowing != a2aNarrowingProfile || e.Profile == "" || slices.Contains(held, e.Profile) {
			continue
		}
		if slices.ContainsFunc(dispatchable, func(d agentv1alpha1.AgentProfile) bool { return d.Name == e.Profile }) {
			continue
		}
		held = append(held, e.Profile)
	}
	slices.Sort(held)
	return held
}

func a2aDispatcherName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-dispatcher"
}

func a2aDispatchConfigName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-dispatch"
}

func a2aDispatcherPodSelector(agent *agentv1alpha1.PlatformAgent) map[string]string {
	return map[string]string{"app": a2aDispatcherName(agent)}
}

// buildA2ADispatcherNetworkPolicy fences the dispatcher's pods: ingress from
// the collector's namespace on the metrics port and nothing else, as the A2A
// gateway's own fence does for its metrics listener (buildA2AGatewayFencePolicy,
// #2473). The listener binds every interface, and its counter names every
// profile and tier and how often each failed, so without a policy selecting
// the pod any pod on the network could read it. Nothing else dials the
// dispatcher: it dials the bus and the API server, and the kubelet's probes on
// the status port are node traffic, which NetworkPolicy does not govern under
// Dataplane V2. No operator rule: the operator reads none of these counters.
// Egress stays open; the fence is about who reads the counter.
func buildA2ADispatcherNetworkPolicy(agent *agentv1alpha1.PlatformAgent) *networkingv1.NetworkPolicy {
	return &networkingv1.NetworkPolicy{
		TypeMeta: metav1.TypeMeta{APIVersion: "networking.k8s.io/v1", Kind: "NetworkPolicy"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aDispatcherName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "dispatcher-netpol"),
		},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{MatchLabels: a2aDispatcherPodSelector(agent)},
			PolicyTypes: []networkingv1.PolicyType{networkingv1.PolicyTypeIngress},
			Ingress: []networkingv1.NetworkPolicyIngressRule{{
				From: []networkingv1.NetworkPolicyPeer{{
					NamespaceSelector: &metav1.LabelSelector{
						MatchLabels: map[string]string{labelMetadataName: gmpNamespace},
					},
				}},
				Ports: []networkingv1.NetworkPolicyPort{tcpPort(a2aDispatcherMetricsPort)},
			}},
		},
	}
}

// dispatcherIdentity is the dispatcher's bus principal. Every grant, and why:
//
//   - its durables on PROFILE_SUBMITS (profile-<profile>-<tier>-<kind>,
//     which only the operator creates): INFO to bind, MSG.NEXT to fetch, and
//     $JS.ACK on them to ack, nak and send the in-progress heartbeats a held
//     message lives on. No CONSUMER.CREATE: the durables are the operator's.
//     Each durable is named rather than PROFILE_SUBMITS.*, so a dispatcher
//     reads only the durables its config derives. The grants are fixed for a
//     connection, so the dispatcher reconnects when its config adds a
//     durable (contract on #3655).
//   - PROFILE_LEASES, which it alone writes: put and delete on $KV, INFO and
//     direct get, and CONSUMER.CREATE/DELETE on the bucket's stream for the
//     ordered consumer that lists a (profile, tier)'s keys after a restart.
//   - the hand-off: publish offers and abandons on a2a.dispatch.*.*.<pod>, and
//     read accepts and lease renewals on .accept and .lease beneath them. The
//     pod token in those subjects is the only identity it trusts.
//   - terminal failures on a task's .supervisor subject: a refusal at
//     admission, an expired lease, a deadline. That subject is where a
//     task's supervisor writes the terminal it synthesizes
//     (lib.TaskSupervisorSubject), so .events stays the executor's alone.
//     Named per profile it dispatches for, a2a.tasks.<profile>.*.supervisor,
//     so it can't write a session's or the bridge's. TASKS refuses rollup
//     headers, so this publisher can't purge the stream.
//   - the verifier, for CheckProfileRun, on its own caller subject, with
//     answers in its own reply namespace.
//   - stop records (contract addendum 9), per profile it dispatches for:
//     subscribe on a2a.stop.<profile>.*, and a direct get of the same
//     subjects on DISPATCH_STOPS to catch up after a restart. The gateway is
//     their only writer.
//   - a task credential's end (a2aTaskCredentialEndSubject): publish only,
//     core NATS, outside a2a.*. The dispatcher mints the credentials and is
//     the subject's one writer. The broker is its one reader, as
//     brokerBusIdentity or brokerTaskEndsIdentity (credential_proxy_session_revocations.go).
//
// No subscribe on a2a.tasks.> or a2a.submit.>: it reads submissions only
// through its durables, and never a task's .in or .events.
func dispatcherIdentity(agent *agentv1alpha1.PlatformAgent, ns string, profiles, durables []string) a2aIdentity {
	const leases = "KV_PROFILE_LEASES"
	var perProfile []string
	for _, d := range durables {
		perProfile = append(perProfile,
			"$JS.API.CONSUMER.INFO."+a2aProfileSubmitStream+"."+d,
			"$JS.API.CONSUMER.MSG.NEXT."+a2aProfileSubmitStream+"."+d,
			"$JS.ACK."+a2aProfileSubmitStream+"."+d+".>",
		)
	}
	var stops []string
	for _, p := range profiles {
		perProfile = append(perProfile,
			"a2a.tasks."+p+".*.supervisor",
			// The six-token form (lib.ProfileSupervisorSubject, #5301),
			// named per profile, never a wildcard over the profile token:
			// the dispatch config's profileSupervisorForm picks which form
			// the dispatcher writes, and both are granted through the
			// upgrade window.
			"a2a.tasks.p."+p+".*.supervisor",
			// A stop record's catch-up read after a restart, by subject.
			"$JS.API.DIRECT.GET."+a2aDispatchStopStream+"."+a2aDispatchStopPrefix+p+".*",
		)
		stops = append(stops, a2aDispatchStopPrefix+p+".*")
	}
	return a2aIdentity{
		user:    a2aDispatcherUser,
		account: a2aAccountControl,
		comment: "the AgentProfile dispatcher: reads the profiles' durables, writes PROFILE_LEASES, " +
			"hands tasks to workers, and fails a task it can't run (#3655)",
		auth:           a2aAuthCallout,
		serviceAccount: a2aServiceAccountName(ns, a2aDispatcherName(agent)),
		publish: append(perProfile,
			"$KV.PROFILE_LEASES.>",
			"$JS.API.STREAM.INFO."+leases,
			"$JS.API.DIRECT.GET."+leases+".>",
			"$JS.API.CONSUMER.CREATE."+leases+".>",
			"$JS.API.CONSUMER.DELETE."+leases+".*",
			// The key listing and watch run an ordered push consumer with
			// flow control, which the client answers on $JS.FC. Listings
			// as large as a test can make didn't reach flow control (the
			// listing is headers-only), so this is held for the larger
			// ones that do, as the gateway's and the bridge's are.
			"$JS.FC."+leases+".>",
			"a2a.dispatch.*.*.*",
			"a2a.cap.verify."+a2aDispatcherUser,
			a2aTaskCredentialEndSubject,
			"_INBOX."+a2aDispatcherUser+".>",
		),
		subscribe: append(stops,
			"a2a.dispatch.*.*.*.accept",
			"a2a.dispatch.*.*.*.lease",
			"a2a.cap.reply."+a2aDispatcherUser+".>",
			"_INBOX."+a2aDispatcherUser+".>",
		),
	}
}

// The dispatcher signs task credentials (#3889, contract addendum 8) with the
// task-signing seed from #4130's Secret, mounted into its container alone:
// read-only, mode 0400, by file and not by env, and with no Secret read in its
// RBAC. Nothing else in the install mounts or references that key
// (TestOnlyTheDispatcherHoldsTheTaskSigningSeed).
const (
	// a2aDispatcherUID is the dispatcher's user, and its FSGroup, so the
	// seed's group read reaches it.
	a2aDispatcherUID = 1000

	a2aTaskSigningSeedFileEnvVar = "A2A_TASK_SIGNING_SEED_FILE"
	a2aTaskSigningSeedVolume     = "task-signing-seed"
	a2aTaskSigningSeedMountPath  = "/var/run/kube-agents/task-signing"
	a2aTaskSigningSeedFile       = "seed"
)

func a2aTaskSigningSeedVolumeSource(agent *agentv1alpha1.PlatformAgent) corev1.Volume {
	return corev1.Volume{
		Name: a2aTaskSigningSeedVolume,
		VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{
			SecretName:  a2aTaskSigningKeyName(agent),
			Items:       []corev1.KeyToPath{{Key: a2aTaskSigningSeedKey, Path: a2aTaskSigningSeedFile}},
			DefaultMode: ptr.To(int32(0o400)),
		}},
	}
}

// a2aTaskCredentialMaxLifetimeEnv is the one lifetime ceiling the minter and
// both verifiers read: the callout and the broker refuse a credential past
// it, and the dispatcher mints none past it once its minting (#4346) reads
// it. Rendered from one resolver for
// all three, because a dispatcher minting longer than a verifier allows has
// every credential refused, which fails every profile task.
func a2aTaskCredentialMaxLifetimeEnv(agent *agentv1alpha1.PlatformAgent) corev1.EnvVar {
	return corev1.EnvVar{Name: credentialProxyTaskCredentialMaxLifetimeEnvVar, Value: resolveProfileMaxTaskDeadline(agent).String()}
}

func buildA2ADispatcherServiceAccount(agent *agentv1alpha1.PlatformAgent) *corev1.ServiceAccount {
	return &corev1.ServiceAccount{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ServiceAccount"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aDispatcherName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "dispatcher"),
		},
	}
}

// a2aTaskSigningKeyHashAnnotation carries a2aTaskSigningKeyHash on the
// dispatcher's pod template.
const a2aTaskSigningKeyHashAnnotation = "kubeagents.x-k8s.io/task-signing-key-hash"

// a2aTaskSigningKeyHash is a short digest of the task-signing key's public
// half: it changes exactly when the key does, and names nothing secret.
func a2aTaskSigningKeyHash(public string) string {
	sum := sha256.Sum256([]byte(public))
	return hex.EncodeToString(sum[:])[:16]
}

// buildA2ADispatcherDeployment runs one dispatcher, replaced with Recreate:
// two at once would each hold their own share of every durable's in-flight
// count and enforce the ceiling against half the picture. The gap Recreate
// leaves is what restartGraceSeconds covers.
// a2aDispatcherResources adds an ephemeral-storage request and equal limit,
// for the container's own log, to its CPU and memory, as the bus's config
// reloader does: the dispatcher writes nothing else to disk.
func a2aDispatcherResources() corev1.ResourceRequirements {
	resources := a2aResources(a2aDispatcherCPURequest, a2aDispatcherMemoryRequest, a2aDispatcherCPULimit, a2aDispatcherMemoryLimit)
	resources.Requests[corev1.ResourceEphemeralStorage] = resource.MustParse(emptyDirLogsAllowance)
	resources.Limits[corev1.ResourceEphemeralStorage] = resource.MustParse(emptyDirLogsAllowance)
	return resources
}

func buildA2ADispatcherDeployment(agent *agentv1alpha1.PlatformAgent) *appsv1.Deployment {
	// The install's tier table (#6091). Nothing in the dispatcher reads it:
	// its report-credential mint takes a tier's mode from the dispatch config
	// (unattendedFor), and the broker checks the mode again from its own mount.
	tiersVolume, tiersMount, tiersEnv := a2aTiersVolumeAndMount(agent)
	name := a2aDispatcherName(agent)
	selector := a2aDispatcherPodSelector(agent)
	podLabels := a2aLabels(agent, "dispatcher")
	for k, v := range selector {
		podLabels[k] = v
	}
	return &appsv1.Deployment{
		TypeMeta:   metav1.TypeMeta{APIVersion: "apps/v1", Kind: "Deployment"},
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: a2aLabels(agent, "dispatcher")},
		Spec: appsv1.DeploymentSpec{
			Replicas: ptr.To(int32(1)),
			Selector: &metav1.LabelSelector{MatchLabels: selector},
			Strategy: appsv1.DeploymentStrategy{Type: appsv1.RecreateDeploymentStrategyType},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: podLabels},
				Spec: corev1.PodSpec{
					ImagePullSecrets:   resolveImagePullSecrets(agent.Spec.Deployment),
					ServiceAccountName: name,
					// The API token is for its two watches: the dispatch
					// ConfigMap and the worker pods (its Roles). The bus
					// token is the projected one, as on every callout
					// principal.
					AutomountServiceAccountToken: ptr.To(true),
					SecurityContext: &corev1.PodSecurityContext{
						RunAsNonRoot: ptr.To(true),
						RunAsUser:    ptr.To(int64(a2aDispatcherUID)),
						// The seed is a Secret volume, whose files the kubelet
						// writes as root. A projected token is owned by
						// RunAsUser, a Secret's file isn't, so without a group
						// the 0400 seed is unreadable to this UID and the
						// dispatcher can't start. With FSGroup the kubelet makes
						// it root:<FSGroup> and adds group read, 0440.
						FSGroup:        ptr.To(int64(a2aDispatcherUID)),
						SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
					},
					Containers: []corev1.Container{{
						Name:       a2aDispatcherContainerName,
						Image:      a2aDispatcherImage(),
						WorkingDir: "/",
						Env: []corev1.EnvVar{
							{Name: "NATS_URL", Value: a2aNATSClientURL(agent)},
							a2aNATSCAFileEnvVar(),
							{Name: "POD_NAMESPACE", ValueFrom: &corev1.EnvVarSource{FieldRef: &corev1.ObjectFieldSelector{
								FieldPath: "metadata.namespace",
							}}},
							{Name: "DISPATCH_CONFIGMAP", Value: a2aDispatchConfigName(agent)},
							{Name: a2aTaskSigningSeedFileEnvVar, Value: a2aTaskSigningSeedMountPath + "/" + a2aTaskSigningSeedFile},
							a2aTaskCredentialMaxLifetimeEnv(agent),
							// The same switch as the dispatcher's map entry,
							// so the process opens its bucket connections
							// exactly when the callout splits its grants.
							{Name: a2aDispatcherBucketedGrantsEnvVar, Value: strconv.FormatBool(a2aDispatcherBucketedGrants())},
							tiersEnv,
							{Name: a2aDispatcherMetricsPortEnv, Value: strconv.Itoa(int(a2aDispatcherMetricsPort))},
						},
						VolumeMounts: []corev1.VolumeMount{a2aBusTokenVolumeMount(), a2aNATSCABundleMount(),
							{Name: a2aTaskSigningSeedVolume, MountPath: a2aTaskSigningSeedMountPath, ReadOnly: true}, tiersMount},
						Ports: []corev1.ContainerPort{{Name: "status", ContainerPort: a2aDispatcherStatusPort},
							{Name: a2aDispatcherMetricsPortName, ContainerPort: a2aDispatcherMetricsPort}},
						ReadinessProbe: &corev1.Probe{
							ProbeHandler: corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{
								Path: "/readyz", Port: intstr.FromInt32(a2aDispatcherStatusPort),
							}},
							PeriodSeconds:    5,
							FailureThreshold: 3,
						},
						LivenessProbe: &corev1.Probe{
							ProbeHandler: corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{
								Path: "/healthz", Port: intstr.FromInt32(a2aDispatcherStatusPort),
							}},
							PeriodSeconds:    10,
							FailureThreshold: 6,
						},
						Resources:       a2aDispatcherResources(),
						SecurityContext: hardenedSecurityContext(),
					}},
					Volumes: []corev1.Volume{a2aBusTokenVolumeSource(), a2aNATSCABundleVolume(agent), a2aTaskSigningSeedVolumeSource(agent), tiersVolume},
				},
			},
		},
	}
}

// buildA2ADispatcherConfigRole lets the dispatcher read its one ConfigMap,
// by name, as the callout reads the identity map.
func buildA2ADispatcherConfigRole(agent *agentv1alpha1.PlatformAgent) *rbacv1.Role {
	return &rbacv1.Role{
		TypeMeta:   metav1.TypeMeta{APIVersion: "rbac.authorization.k8s.io/v1", Kind: "Role"},
		ObjectMeta: metav1.ObjectMeta{Name: a2aDispatcherName(agent), Namespace: agent.Namespace, Labels: a2aLabels(agent, "dispatcher")},
		Rules: []rbacv1.PolicyRule{{
			APIGroups:     []string{""},
			Resources:     []string{"configmaps"},
			ResourceNames: []string{a2aDispatchConfigName(agent)},
			Verbs:         []string{"get", "list", "watch"},
		}},
	}
}

func buildA2ADispatcherConfigRoleBinding(agent *agentv1alpha1.PlatformAgent) *rbacv1.RoleBinding {
	return &rbacv1.RoleBinding{
		TypeMeta:   metav1.TypeMeta{APIVersion: "rbac.authorization.k8s.io/v1", Kind: "RoleBinding"},
		ObjectMeta: metav1.ObjectMeta{Name: a2aDispatcherName(agent), Namespace: agent.Namespace, Labels: a2aLabels(agent, "dispatcher")},
		RoleRef:    rbacv1.RoleRef{APIGroup: "rbac.authorization.k8s.io", Kind: "Role", Name: a2aDispatcherName(agent)},
		Subjects:   []rbacv1.Subject{{Kind: "ServiceAccount", Name: a2aDispatcherName(agent), Namespace: agent.Namespace}},
	}
}

// buildA2ADispatcherPodsRole lets the dispatcher see which worker pods are
// ready, in the profile namespace. RBAC can't limit a list to a label
// selector, so it covers every pod there; the namespace holds only profile
// workers, and it is read-only, with no exec, logs or secrets. It lives in
// the profile namespace and so carries no owner reference (they can't cross
// namespaces); the agent's labels mark it as this agent's, as on the
// profile fence.
func buildA2ADispatcherPodsRole(agent *agentv1alpha1.PlatformAgent) *rbacv1.Role {
	return &rbacv1.Role{
		TypeMeta:   metav1.TypeMeta{APIVersion: "rbac.authorization.k8s.io/v1", Kind: "Role"},
		ObjectMeta: metav1.ObjectMeta{Name: a2aDispatcherName(agent), Namespace: profileNamespaceName(agent), Labels: a2aLabels(agent, "dispatcher")},
		Rules: []rbacv1.PolicyRule{{
			APIGroups: []string{""},
			Resources: []string{"pods"},
			Verbs:     []string{"get", "list", "watch"},
		}},
	}
}

func buildA2ADispatcherPodsRoleBinding(agent *agentv1alpha1.PlatformAgent) *rbacv1.RoleBinding {
	return &rbacv1.RoleBinding{
		TypeMeta:   metav1.TypeMeta{APIVersion: "rbac.authorization.k8s.io/v1", Kind: "RoleBinding"},
		ObjectMeta: metav1.ObjectMeta{Name: a2aDispatcherName(agent), Namespace: profileNamespaceName(agent), Labels: a2aLabels(agent, "dispatcher")},
		RoleRef:    rbacv1.RoleRef{APIGroup: "rbac.authorization.k8s.io", Kind: "Role", Name: a2aDispatcherName(agent)},
		Subjects:   []rbacv1.Subject{{Kind: "ServiceAccount", Name: a2aDispatcherName(agent), Namespace: agent.Namespace}},
	}
}

// dispatchReserves are the child and interactive reserves the dispatcher
// enforces. They are disjoint shares of the ceiling, and together leave at
// least one slot reserved for neither, so top-level unattended work can always
// run. The child reserve comes first, because without it waiting parents can
// deadlock the ceiling; the interactive reserve (wantInteractiveReserve) gets
// what is left. A ceiling of 1 reserves nothing: every task runs alone, and a
// parent there can never start a child.
func dispatchReserves(agent *agentv1alpha1.PlatformAgent, ceiling int) (child, interactive int) {
	if ceiling < 2 {
		return 0, 0
	}
	// From the ceiling given, not the agent's: the shortfall advice asks
	// what other ceilings would do.
	child = min(wantChildReserve(agent, ceiling), ceiling-1)
	interactive = min(wantInteractiveReserve(ceiling), ceiling-1-child)
	return child, interactive
}

// wantChildReserve is the child reserve a ceiling asks for before trimming:
// the CR's childReserve, else max(1, ceil(ceiling/3)).
func wantChildReserve(agent *agentv1alpha1.PlatformAgent, ceiling int) int {
	if t := profileTuning(agent); t != nil && t.ChildReserve != nil {
		return *t.ChildReserve
	}
	return max(1, (ceiling+2)/3)
}

// wantInteractiveReserve is the interactive reserve a ceiling asks for before
// trimming: max(1, ceiling/3 rounded to the nearest). Rounded rather than up,
// as the child reserve is, so the two reserves together never grow faster
// than the ceiling: raising the ceiling never lowers the shared slots left
// for top-level unattended work (#9356). Rounded up, both took a slot at
// 7, 10, 13 and so on, and a ceiling of 7 left fewer shared slots than 6.
func wantInteractiveReserve(ceiling int) int {
	return max(1, (ceiling+1)/3)
}

// reasonProfileDeadlineCapped is the Warning Event on the PlatformAgent when a
// profile's activeDeadlineSeconds is past the install's task deadline cap.
const reasonProfileDeadlineCapped = "ProfileDeadlineCapped"

// cappedTaskDeadline is a profile's task deadline in seconds, clamped to the
// install's cap (resolveProfileMaxTaskDeadline), and whether it was clamped.
// The cap isn't a CRD maximum on activeDeadlineSeconds: on an existing field
// that would wedge every profile already above it.
func cappedTaskDeadline(agent *agentv1alpha1.PlatformAgent, p *agentv1alpha1.AgentProfile) (int, bool) {
	limit := int(resolveProfileMaxTaskDeadline(agent) / time.Second)
	if d := int(p.Spec.Lifecycle.ActiveDeadlineSeconds); d <= limit {
		return d, false
	}
	return limit, true
}

// reasonProfileReservesShort is the Warning Event on the PlatformAgent when
// its profile ceiling is too small to honour every reserve #3660 promises.
const reasonProfileReservesShort = "ProfileReservesShort"

// dispatchReservesShortfall says which reserve the ceiling can't honour in
// full, or "". The promises are wantChildReserve and wantInteractiveReserve;
// dispatchReserves trims them to leave a slot for top-level unattended work,
// child first.
func dispatchReservesShortfall(agent *agentv1alpha1.PlatformAgent, ceiling, child, interactive int) string {
	promised := wantInteractiveReserve(ceiling)
	wantChild := wantChildReserve(agent, ceiling)
	var short []string
	if child < wantChild {
		short = append(short, fmt.Sprintf("the child reserve is %d of %d", child, wantChild))
	}
	if interactive < promised {
		short = append(short, fmt.Sprintf("the interactive reserve is %d of %d", interactive, promised))
	}
	if len(short) == 0 {
		return ""
	}
	advice := "No ceiling up to 1000 honours them; lower spec.harness.tuning.profiles.childReserve."
	if c := smallestHonouringCeiling(agent, ceiling); c > 0 {
		advice = fmt.Sprintf("Raise the ceiling (or maxInProgress, which it defaults to) to at least %d.", c)
	}
	return fmt.Sprintf("spec.harness.tuning.profiles.ceiling %d is too small to honour every reserve and leave a slot for top-level unattended work: %s. %s",
		ceiling, strings.Join(short, ", "), advice)
}

// smallestHonouringCeiling is the smallest ceiling above this one at which
// dispatchReserves honours both reserves in full, or 0 if none up to the
// CRD's maximum does. It searches rather than solving, so it stays right if
// either promise changes shape.
func smallestHonouringCeiling(agent *agentv1alpha1.PlatformAgent, ceiling int) int {
	for c := ceiling + 1; c <= 1000; c++ {
		child, interactive := dispatchReserves(agent, c)
		if dispatchReservesShortfall0(agent, c, child, interactive) {
			return c
		}
	}
	return 0
}

// dispatchReservesShortfall0 reports whether both reserves are honoured in
// full at ceiling, without building the message.
func dispatchReservesShortfall0(agent *agentv1alpha1.PlatformAgent, ceiling, child, interactive int) bool {
	return child >= wantChildReserve(agent, ceiling) && interactive >= wantInteractiveReserve(ceiling)
}

// dispatcherGrantNames are the profiles the dispatch config lists and every
// durable under them, in its order: the names the dispatcher's grants
// enumerate. A config that doesn't render gives none
// (dispatcherGrantNamesErr says why).
func dispatcherGrantNames(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, draining []a2aDispatchProfile) (names, durables []string) {
	names, durables, _ = dispatcherGrantNamesErr(agent, profiles, draining)
	return names, durables
}

// dispatcherGrantNamesErr is dispatcherGrantNames with the render's error,
// for a caller to whom no names is not a safe answer (the profile names file:
// applyA2AProfileNames).
func dispatcherGrantNamesErr(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, draining []a2aDispatchProfile) (names, durables []string, err error) {
	cfg, err := desiredDispatchConfigDraining(agent, profiles, draining)
	if err != nil {
		return nil, nil, err
	}
	for _, p := range cfg.Profiles {
		names = append(names, p.Name)
		for _, d := range p.Durables {
			durables = append(durables, d.Name)
		}
	}
	return names, durables, nil
}

// a2aDispatchConfig is lib.DispatchConfig as this module renders it; the
// dispatch-config test decodes the render into lib's type.
type a2aDispatchConfig struct {
	Version            string `json:"version"`
	Namespace          string `json:"namespace"`
	ProfileNamespace   string `json:"profileNamespace"`
	Ceiling            int    `json:"ceiling"`
	InteractiveReserve int    `json:"interactiveReserve"`
	ChildReserve       int    `json:"childReserve"`
	// ScriptReserve is lib.DispatchConfig's (#9351): the script share,
	// resolveProfileScriptReserve. 0 is left out, as an older operator's
	// config has it, which keeps script runs on the shared slots.
	ScriptReserve        int `json:"scriptReserve,omitempty"`
	LeaseSeconds         int `json:"leaseSeconds"`
	RenewSeconds         int `json:"renewSeconds"`
	RestartGraceSeconds  int `json:"restartGraceSeconds"`
	AcceptTimeoutSeconds int `json:"acceptTimeoutSeconds"`
	// SubmitRetentionSeconds is lib.DispatchConfig's: PROFILE_SUBMITS' max
	// age, the longer of the constant the provision script creates it with
	// and the live stream's as its Job reports it (dispatchSubmitRetentionSeconds).
	SubmitRetentionSeconds int `json:"submitRetentionSeconds,omitempty"`
	// ProfileSupervisorForm is lib.DispatchConfig's (#5301): "profile" once
	// the six-token form is safe to write (a2aProfileSupervisorFormFor),
	// empty otherwise.
	ProfileSupervisorForm string               `json:"profileSupervisorForm,omitempty"`
	Profiles              []a2aDispatchProfile `json:"profiles"`
	// JobLabels go on every Job the dispatcher creates (lib.DispatchConfig
	// JobLabels): the agent's, so a teardown deletes only this agent's
	// Jobs, and dispatchJobLabel. Set only when some profile has a Job
	// template.
	JobLabels map[string]string `json:"jobLabels,omitempty"`
}

// a2aDispatchJobTemplateRef is lib.DispatchJobTemplateRef.
type a2aDispatchJobTemplateRef struct {
	// Name is the param's name, kept here for the operator's own use and not
	// written (#5479): it is always the profile's own param, which the
	// dispatcher derives (lib.DispatchJobTemplateName).
	Name string `json:"-"`
	Hash string `json:"hash"`
	// PerTier is lib.DispatchJobTemplateRef's (#5646): the profile has a
	// template at each live tier, all under Hash.
	PerTier bool `json:"perTier,omitempty"`
}

type a2aDispatchProfile struct {
	Name  string   `json:"name"`
	Tiers []string `json:"tiers"`
	// UnattendedTier is lib.DispatchProfile's: the profile's unattended-mode
	// tier when it is a Tier resource, not the built-in (#3659).
	UnattendedTier        string             `json:"unattendedTier,omitempty"`
	Concurrency           int                `json:"concurrency"`
	QueueTimeoutSeconds   int                `json:"queueTimeoutSeconds"`
	ActiveDeadlineSeconds int                `json:"activeDeadlineSeconds"`
	Parameters            []a2aCardParameter `json:"parameters,omitempty"`
	// Pinned is lib.DispatchProfile's: the profile has spec.clusterRef
	// (#6667). Omitted when false.
	Pinned bool `json:"pinned,omitempty"`
	// Scripts is lib.DispatchProfile's: the profile's spec.scripts (#5622).
	Scripts []a2aDispatchScript `json:"scripts,omitempty"`
	// RepositoryReads is lib.DispatchProfile's: the profile's
	// spec.repositoryReads (#8290).
	RepositoryReads bool `json:"repositoryReads,omitempty"`
	// ScriptsOnly is lib.DispatchProfile's: spec.scriptsOnly (#5622).
	ScriptsOnly bool `json:"scriptsOnly,omitempty"`
	// Durables are the shared durables the operator creates for the profile,
	// one per (tier, kind), which its grant names list
	// (dispatcherGrantNames). They aren't written (#5479): the dispatcher
	// derives the same set from tiers and drainingTiers, pinned by the
	// shared fixture a2a/lib/testdata/rendered-dispatch-durables.json.
	Durables []a2aDispatchDurable `json:"-"`
	// JobTemplateRef names the renderings of the DispatchJobTemplates the
	// dispatcher stamps the profile's Jobs from (lib.DispatchProfile.JobTemplateRef),
	// one per live tier under Job mode (agentprofile_job_template.go): its
	// unattended tasks', and at every tier its permit-carrying tasks' (#5646).
	// The templates themselves aren't copied in: a two-tier profile's would
	// be most of the config's bytes, and the params already hold them.
	JobTemplateRef *a2aDispatchJobTemplateRef `json:"jobTemplateRef,omitempty"`
	// DrainingUntil is lib.DispatchProfile's (#5074): set on a profile that
	// has left the install, which is listed with no durables until then.
	DrainingUntil time.Time `json:"drainingUntil,omitzero"`
	// DrainingTiers is lib.DispatchProfile's (#3659, 2b-ii): tiers that left
	// a live profile and still drain (agentprofile_tier_drain.go).
	DrainingTiers []a2aDrainingTier `json:"drainingTiers,omitempty"`
}

// a2aDispatchScript is lib.DispatchScript.
type a2aDispatchScript struct {
	Name           string `json:"name"`
	Path           string `json:"path"`
	TimeoutSeconds int    `json:"timeoutSeconds"`
	// Bus is spec.scripts[].bus, rendered only on the helpers profile
	// (helpersProfileName, lib.ScriptBusProfile): the auth callout grants the
	// decision-memory curator's subjects to its pods alone (#9951).
	Bus bool `json:"bus,omitempty"`
}

// a2aDrainingTier is lib.DrainingTier.
type a2aDrainingTier struct {
	Tier  string    `json:"tier"`
	Mode  string    `json:"mode"`
	Until time.Time `json:"until"`
	// Ending is lib.DrainingTier's (#5850): an administrator ending this
	// drain now (endTierDrainAnnotation).
	Ending bool `json:"ending,omitempty"`
}

type a2aDispatchDurable struct {
	Tier string `json:"tier"`
	Kind string `json:"kind"`
	Name string `json:"name"`
}

// The submission kinds, lib.SubmitKindTop and lib.SubmitKindChild.
var a2aSubmitKinds = []string{"top", "child"}

// profileDurableName is lib.ProfileDurableName.
func profileDurableName(profile, tier, kind string) string {
	return fmt.Sprintf("profile-%s-%s-%s", profile, tier, kind)
}

// a2aMaxSubmitRetention is lib.MaxSubmitRetention, the longest retention a
// dispatch config may carry (the operator can't import lib; the dispatcher's
// Validate refuses a longer one and keeps its last good config).
const a2aMaxSubmitRetention = 365 * 24 * time.Hour

// dispatchSubmitRetentionSeconds is the submit retention the dispatch config
// carries: the longer of this operator's a2aProfileSubmitMaxAge and the live
// stream's, as the provision Job last reported it (#4948), capped at
// a2aMaxSubmitRetention. A stream with no age limit, or one longer than the
// cap, gets the cap, and its tombstones are kept that long, not as long as
// the stream (the dispatcher refuses a longer retention). With no report yet
// it is the constant, as before. The comparison is in seconds, so a value
// no Duration can hold still lands on the cap.
func dispatchSubmitRetentionSeconds(agent *agentv1alpha1.PlatformAgent) int {
	render, ceiling := int64(a2aProfileSubmitMaxAge/time.Second), int64(a2aMaxSubmitRetention/time.Second)
	retention := render
	if live := agent.Status.ProfileSubmitMaxAgeSeconds; live != nil {
		if *live == 0 || *live > ceiling {
			retention = ceiling
		} else {
			retention = max(retention, *live)
		}
	}
	return int(retention)
}

// desiredDispatchConfig is what the dispatcher reads for this agent: every
// value resolved, and the profiles that have a rendered identity, each with
// the durables the operator creates for it, one per (tier, kind).
func desiredDispatchConfig(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) (a2aDispatchConfig, error) {
	return desiredDispatchConfigWith(agent, profiles, nil, nil)
}

// desiredDispatchConfigDraining is desiredDispatchConfig with the profiles
// still draining (drainingDispatchProfiles) listed after the live ones: no
// durables, so nothing new is dispatched for them, but listed, so the
// dispatcher keeps their .supervisor grant (dispatcherGrantNames) and the
// terminals of the tasks they still hold reach their requesters.
func desiredDispatchConfigDraining(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, draining []a2aDispatchProfile) (a2aDispatchConfig, error) {
	return desiredDispatchConfigWith(agent, profiles, nil, draining)
}

// desiredDispatchConfigWith is desiredDispatchConfigDraining with each
// profile's Job templates, by profile name (dispatchJobTemplates).
// Only a live profile takes one: a draining profile is listed as
// drainingDispatchProfiles built it, with no durables and no template, since
// nothing new is dispatched for it.
func desiredDispatchConfigWith(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, jobTemplates map[string]profileJobTemplates, draining []a2aDispatchProfile) (a2aDispatchConfig, error) {
	cfg := dispatchConfigHeader(agent)
	cfg.ScriptReserve = resolveProfileScriptReserve(agent, profiles)
	resolved := resolveAgentProfileIdentities(agent, profiles)
	for i := range profiles {
		p := &profiles[i]
		if resolved[p.Name].refused != nil {
			continue
		}
		cfg.Profiles = append(cfg.Profiles, dispatchProfileEntry(agent, p, jobTemplates[p.Name]))
	}
	live := map[string]bool{}
	for _, p := range cfg.Profiles {
		live[p.Name] = true
	}
	for _, p := range draining {
		if !live[p.Name] {
			cfg.Profiles = append(cfg.Profiles, p)
		}
	}
	slices.SortFunc(cfg.Profiles, func(a, b a2aDispatchProfile) int { return strings.Compare(a.Name, b.Name) })
	if len(jobTemplates) > 0 {
		cfg.JobLabels = dispatchJobLabels(agent)
	}
	return cfg, stampDispatchConfigVersion(&cfg)
}

// stampDispatchConfigVersion sets cfg.Version to the digest of the rest of the
// config, so the version follows the content.
func stampDispatchConfigVersion(cfg *a2aDispatchConfig) error {
	cfg.Version = ""
	body, err := json.Marshal(cfg)
	if err != nil {
		return err
	}
	sum := sha256.Sum256(body)
	cfg.Version = hex.EncodeToString(sum[:dispatchConfigVersionBytes])
	return nil
}

// dispatchConfigHeader is the dispatch config with no profiles: the
// install-wide settings every config carries.
func dispatchConfigHeader(agent *agentv1alpha1.PlatformAgent) a2aDispatchConfig {
	ceiling := resolveProfileCeiling(agent)
	child, interactive := dispatchReserves(agent, ceiling)
	return a2aDispatchConfig{
		Namespace:              agent.Namespace,
		ProfileNamespace:       profileNamespaceName(agent),
		Ceiling:                ceiling,
		InteractiveReserve:     interactive,
		ChildReserve:           child,
		LeaseSeconds:           resolveProfileLeaseSeconds(agent),
		RenewSeconds:           resolveProfileRenewSeconds(agent),
		RestartGraceSeconds:    resolveProfileRestartGraceSeconds(agent),
		AcceptTimeoutSeconds:   resolveProfileAcceptTimeoutSeconds(agent),
		SubmitRetentionSeconds: dispatchSubmitRetentionSeconds(agent),
		Profiles:               []a2aDispatchProfile{},
	}
}

// dispatchProfileEntry is one live profile's entry in the dispatch config,
// with its Job templates when it has them.
func dispatchProfileEntry(agent *agentv1alpha1.PlatformAgent, p *agentv1alpha1.AgentProfile, jobTemplates profileJobTemplates) a2aDispatchProfile {
	unattendedTier := unattendedTierOf(p)
	if unattendedTier == agentv1alpha1.AgentProfileTierUnattended {
		unattendedTier = "" // the built-in, which the dispatcher knows
	}
	dp := a2aDispatchProfile{
		Name:                  p.Name,
		Tiers:                 liveTiersOf(p),
		UnattendedTier:        unattendedTier,
		Concurrency:           int(p.Spec.Concurrency),
		QueueTimeoutSeconds:   int(p.QueueTimeout()),
		ActiveDeadlineSeconds: func() int { d, _ := cappedTaskDeadline(agent, p); return d }(),
		Durables:              []a2aDispatchDurable{},
		JobTemplateRef:        dispatchJobTemplateRef(p.Name, jobTemplates),
		RepositoryReads:       p.Spec.RepositoryReads,
		ScriptsOnly:           p.Spec.ScriptsOnly,
		Pinned:                p.Spec.ClusterRef != nil,
	}
	for _, param := range p.Spec.Parameters {
		dp.Parameters = append(dp.Parameters, a2aCardParameter{Name: param.Name, Required: param.Required})
	}
	// A script's run fits the task's deadline as rendered, which the
	// install's limit may cap below spec.lifecycle's.
	for _, sc := range p.Spec.Scripts {
		dp.Scripts = append(dp.Scripts, a2aDispatchScript{Name: sc.Name, Path: sc.Path,
			TimeoutSeconds: min(int(sc.TimeoutSeconds), dp.ActiveDeadlineSeconds),
			Bus:            sc.Bus && p.Name == helpersProfileName})
	}
	drains, ending := drainingTiersOf(p), endingTiersOf(p)
	for _, tier := range p.AllowedTierList() {
		if until, ok := drains[tier]; ok {
			dp.DrainingTiers = append(dp.DrainingTiers, a2aDrainingTier{Tier: tier, Mode: tierModeOf(p, tier), Until: until, Ending: ending[tier]})
		}
	}
	// The draining tiers' durables too, so what is queued at them is read
	// and refused tier-withdrawn rather than left with no terminal.
	for _, tier := range p.AllowedTierList() {
		for _, kind := range a2aSubmitKinds {
			dp.Durables = append(dp.Durables, a2aDispatchDurable{Tier: tier, Kind: kind, Name: profileDurableName(p.Name, tier, kind)})
		}
	}
	return dp
}

// dispatchConfigVersionBytes is how much of the config's digest its Version
// keeps.
const dispatchConfigVersionBytes = 8

// a2aDrainingMargin is how long past the longest task deadline a profile that
// has left the install stays draining: the dispatcher fails a task still held
// at its deadline and retries that terminal, which needs the grant (#5074).
const a2aDrainingMargin = 15 * time.Minute

// a2aDrainingWindow is how long a profile that has left the install drains:
// the longest deadline any of its tasks can carry, plus a2aDrainingMargin. A
// task keeps the deadline it was confirmed with, which the profile's or the
// install's later, lower limit doesn't shorten, so the window is the hard
// ceiling on every task deadline (spec.harness.tuning.profiles.
// maxTaskDeadlineSeconds may only be lowered from its default), not the
// profile's current one.
const a2aDrainingWindow = time.Duration(agentv1alpha1.DefaultProfileMaxTaskDeadlineSeconds)*time.Second + a2aDrainingMargin

// drainingDispatchProfiles is the profiles the applied dispatch config lists
// that the render no longer does (live names it), still draining at now: a
// profile listed live there drains from now for a2aDrainingWindow; one
// already draining keeps its DrainingUntil, so the render is stable, until
// that passes. A draining profile has no durables. The applied config is the
// state: with none, nothing drains.
//
// The applied config is a ConfigMap, and a draining profile's name becomes a
// grant on the dispatcher's identity (dispatcherGrantNames), so only what the
// render would itself produce is carried forward: a name and tiers that are
// subject tokens, once each, the limits within the render's range (the
// deadline under its 6h ceiling), and a time no later than the window from
// now; nothing else of the entry. An entry that isn't is
// dropped, and grants nothing.
func drainingDispatchProfiles(applied *a2aDispatchConfig, live map[string]bool, now time.Time, reserved ...string) []a2aDispatchProfile {
	if applied == nil {
		return nil
	}
	var out []a2aDispatchProfile
	seen := map[string]bool{}
	for _, a := range applied.Profiles {
		// A reserved addressee is no profile's name (the operator refuses a
		// live profile named for one), so an applied entry naming one is
		// not one this operator wrote, and would grant the dispatcher that
		// addressee's .supervisor subject. Nor is any other name a2aCanDrainAs
		// refuses (a principal's, a map user's, a bucket user's): a live
		// profile may hold one, but the map's mirror refuses it as a draining
		// name, so carrying it would fail the whole map (#5553, rounds 1-2).
		if live[a.Name] || seen[a.Name] || !isDNS1123LabelToken(a.Name) || len(a.Tiers) == 0 ||
			!a2aCanDrainAs(a.Name, reserved) ||
			slices.ContainsFunc(a.Tiers, func(t string) bool { return !isDNS1123LabelToken(t) }) {
			continue
		}
		seen[a.Name] = true
		// A time past the window is not one this operator wrote: it is
		// clamped, so no entry keeps a grant longer than a drain can need.
		until := a.DrainingUntil
		if until.IsZero() || until.After(now.Add(a2aDrainingWindow)) {
			until = now.Add(a2aDrainingWindow).Truncate(time.Second).UTC()
		} else if !now.Before(until) {
			continue
		}
		// The profile's own unattended-mode tier, while it drains too: the
		// dispatcher reads it to clean up that tier's Jobs and to count its
		// adopted tasks on the unattended side (unattendedFor). Carried only
		// when it is one of the entry's tiers.
		unattendedTier := ""
		if slices.Contains(a.Tiers, a.UnattendedTier) {
			unattendedTier = a.UnattendedTier
		}
		out = append(out, a2aDispatchProfile{
			Name:           a.Name,
			Tiers:          slices.Clone(a.Tiers),
			UnattendedTier: unattendedTier,
			Concurrency:    max(a.Concurrency, 1),
			// The limits within the render's own range, so the dispatcher's
			// Validate takes the entry whatever was written into it.
			QueueTimeoutSeconds:   min(max(a.QueueTimeoutSeconds, 0), math.MaxInt32),
			ActiveDeadlineSeconds: min(max(a.ActiveDeadlineSeconds, 0), agentv1alpha1.DefaultProfileMaxTaskDeadlineSeconds),
			Durables:              []a2aDispatchDurable{},
			DrainingUntil:         until,
		})
	}
	return out
}

// dispatchDraining reads the applied dispatch config and returns the
// profiles of it still draining against this render. None applied (NotFound)
// drains nothing. A read that fails otherwise is an error for the pass, which
// then applies neither render: rendering without the set would drop every
// drain, and the next pass would have nothing left to carry forward. An
// applied body that doesn't decode can't be read on any pass, so it is a
// Warning and drains nothing, rather than stop the stack for good; it takes
// an edit of an object only the operator writes.
func (r *PlatformAgentReconciler) dispatchDraining(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) ([]a2aDispatchProfile, error) {
	cm := &corev1.ConfigMap{}
	if err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}, cm); err != nil {
		if apierrors.IsNotFound(err) {
			return nil, nil
		}
		return nil, fmt.Errorf("reading the applied dispatch config for the draining profiles: %w", err)
	}
	var applied a2aDispatchConfig
	if err := json.Unmarshal([]byte(cm.Data[a2aDispatchConfigKey]), &applied); err != nil {
		r.recordEvent(agent, corev1.EventTypeWarning, reasonDispatchConfigUnreadable,
			fmt.Sprintf("the applied dispatch config %s does not decode (%v); no profile that has left the install is kept draining", cm.Name, err))
		return nil, nil
	}
	cfg, err := desiredDispatchConfig(agent, profiles)
	if err != nil {
		return nil, err
	}
	live := map[string]bool{}
	for _, p := range cfg.Profiles {
		live[p.Name] = true
	}
	return drainingDispatchProfiles(&applied, live, time.Now(), a2aDrainingNameExclusions(agent)...), nil
}

// dispatchConfigHeldProfiles is what a pass that found the profile namespace
// absent renders the dispatch config's live profiles from, and whether it
// holds at all. It holds only the absence's own effect, dropping every
// profile: the profiles kept live are the ones the applied config lists live
// that are still bound and admitted (bound, reconcileA2AStack's), rendered
// from their current specs, so a profile removed, refused or narrowed
// meanwhile reaches the config as on any pass, and one newly bound waits for
// the namespace as it would have. Only a config that lists live profiles has
// any to hold; an absent one, or one listing only draining profiles, is
// written as rendered.
//
// The hold lasts a2aDrainingWindow from the time
// profileNamespaceAbsentSinceAnnotation records, the existing bound on how
// long a profile that has left the install keeps its grant: a namespace gone
// that long is gone, and its profiles then drain for the same window again,
// as a removal's do. A missing, malformed or future time starts the window
// now, so no value on the object holds the config forever. Read uncached, so
// a pass right after the write doesn't miss it and restart the window.
func (r *PlatformAgentReconciler) dispatchConfigHeldProfiles(ctx context.Context, agent *agentv1alpha1.PlatformAgent, bound []agentv1alpha1.AgentProfile) ([]agentv1alpha1.AgentProfile, bool, error) {
	live, err := r.dispatchConfigLiveProfiles(ctx, agent)
	if err != nil || len(live) == 0 {
		return nil, false, err
	}
	cm := &corev1.ConfigMap{}
	if err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}, cm); err != nil {
		if apierrors.IsNotFound(err) {
			return nil, false, nil
		}
		return nil, false, fmt.Errorf("reading the applied dispatch config to hold it: %w", err)
	}
	now := time.Now()
	if r.profileHoldNow != nil {
		now = r.profileHoldNow()
	}
	since, err := time.Parse(time.RFC3339, cm.Annotations[profileNamespaceAbsentSinceAnnotation])
	if err != nil || since.After(now) {
		since = now
		base := cm.DeepCopy()
		if cm.Annotations == nil {
			cm.Annotations = map[string]string{}
		}
		cm.Annotations[profileNamespaceAbsentSinceAnnotation] = now.UTC().Format(time.RFC3339)
		if err := r.Patch(ctx, cm, client.MergeFrom(base)); err != nil {
			return nil, false, fmt.Errorf("recording when the profile namespace went absent on the dispatch config: %w", err)
		}
	}
	if now.Sub(since) >= a2aDrainingWindow {
		logf.FromContext(ctx).Info("profile namespace absent past the hold window; the dispatch config's profiles drain",
			"configmap", cm.Name, "absentSince", since.UTC().Format(time.RFC3339), "window", a2aDrainingWindow)
		return nil, false, nil
	}
	var held []agentv1alpha1.AgentProfile
	for _, p := range bound {
		if live[p.Name] {
			held = append(held, p)
		}
	}
	return held, true, nil
}

// clearProfileNamespaceAbsentSince ends a hold's window once the profile
// namespace reads present, so a later absence starts a fresh one. From the
// cache, as this runs every such pass: a stale copy without the annotation
// only puts the clear off to the next pass.
func (r *PlatformAgentReconciler) clearProfileNamespaceAbsentSince(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	cm := &corev1.ConfigMap{}
	if err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}, cm); err != nil {
		if apierrors.IsNotFound(err) {
			return nil
		}
		return fmt.Errorf("reading the dispatch config to end its hold: %w", err)
	}
	if _, ok := cm.Annotations[profileNamespaceAbsentSinceAnnotation]; !ok {
		return nil
	}
	base := cm.DeepCopy()
	delete(cm.Annotations, profileNamespaceAbsentSinceAnnotation)
	if err := r.Patch(ctx, cm, client.MergeFrom(base)); err != nil {
		return fmt.Errorf("ending the dispatch config's hold: %w", err)
	}
	return nil
}

// reasonDispatchConfigUnreadable is the Warning when the applied dispatch
// config doesn't decode, so no draining profile can be carried forward.
const reasonDispatchConfigUnreadable = "DispatchConfigUnreadable"

func buildA2ADispatchConfigMap(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, draining []a2aDispatchProfile) (*corev1.ConfigMap, error) {
	return buildA2ADispatchConfigMapWith(agent, profiles, nil, draining)
}

// buildA2ADispatchConfigMapWith is buildA2ADispatchConfigMap with the
// profiles' Job templates.
func buildA2ADispatchConfigMapWith(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, jobTemplates map[string]profileJobTemplates, draining []a2aDispatchProfile) (*corev1.ConfigMap, error) {
	return buildA2ADispatchConfigMapForm(agent, profiles, jobTemplates, draining, "")
}

// buildA2ADispatchConfigMapForm is buildA2ADispatchConfigMapWith with the
// profile supervisor form the dispatcher is to write (#5301).
func buildA2ADispatchConfigMapForm(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, jobTemplates map[string]profileJobTemplates, draining []a2aDispatchProfile, supervisorForm string) (*corev1.ConfigMap, error) {
	cfg, err := desiredDispatchConfigWith(agent, profiles, jobTemplates, draining)
	if err != nil {
		return nil, err
	}
	if supervisorForm != "" {
		// Part of the digest, so the version moves when the switch flips.
		// Empty, the field is omitted and the version is the one an older
		// operator renders.
		cfg.ProfileSupervisorForm = supervisorForm
		if err := stampDispatchConfigVersion(&cfg); err != nil {
			return nil, err
		}
	}
	// Compact, not indented: indentation roughly doubles a Job template, and
	// the whole config has to fit one ConfigMap (gke-labs/kube-agents#5479).
	body, err := json.Marshal(cfg)
	if err != nil {
		return nil, err
	}
	return &corev1.ConfigMap{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{Name: a2aDispatchConfigName(agent), Namespace: agent.Namespace, Labels: a2aLabels(agent, "dispatcher")},
		Data:       map[string]string{a2aDispatchConfigKey: string(body)},
	}, nil
}

// reconcileA2ADispatcher renders the dispatcher when this operator has an
// image for it, and removes what it rendered when it doesn't. The objects in
// the agent's namespace are owned by the agent; the pod-read Role and its
// binding in the profile namespace are marked by the agent's labels and
// follow the profile-namespace rule: a failure there is returned for the
// caller to log, and the rest still lands.
func (r *PlatformAgentReconciler) reconcileA2ADispatcher(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, profileNamespaceReady bool) (profileErr error, err error) {
	draining, err := r.dispatchDraining(ctx, agent, profiles)
	if err != nil {
		return nil, err
	}
	return r.reconcileA2ADispatcherDraining(ctx, agent, profiles, profileNamespaceReady, draining)
}

// reconcileA2ADispatcherDraining is reconcileA2ADispatcher with the draining
// profiles given: reconcileA2AStack reads them once a pass and hands the same
// set to the identity map, so the two never disagree on a profile's grant.
func (r *PlatformAgentReconciler) reconcileA2ADispatcherDraining(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, profileNamespaceReady bool, draining []a2aDispatchProfile) (profileErr error, err error) {
	_, profileErr, err = r.reconcileA2ADispatcherWithJobMode(ctx, agent, profiles, profileNamespaceReady, draining, "")
	return profileErr, err
}

// reconcileA2ADispatcherWithJobMode is reconcileA2ADispatcherDraining, also
// returning what this pass made of Job mode, for the DispatcherJobMode
// condition Reconcile writes on its way out (syncDispatcherJobMode). It
// renders the dispatcher's fence itself (fenced false); reconcileA2AStack
// calls reconcileA2ADispatcherHolding instead, with what this pass's fences
// applied, so this chain (reconcileA2ADispatcher, ...Draining, ...WithJobMode)
// is the tests' way in, for a pass with no fences pass ahead of it.
// jobModeTornDown when the pass tore Job mode down: the dispatcher disabled
// and removed, or the signal off and the gate-off sweep done. nil when the
// pass made nothing of it: a read that answered neither way and changed
// nothing, or a teardown that failed partway. Returned with the errors too,
// since a step after the Jobs Role failing doesn't undo what the pass did to
// it.
func (r *PlatformAgentReconciler) reconcileA2ADispatcherWithJobMode(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, profileNamespaceReady bool, draining []a2aDispatchProfile, supervisorForm string) (jobModeVerdict *metav1.Condition, profileErr error, err error) {
	return r.reconcileA2ADispatcherHolding(ctx, agent, profiles, profileNamespaceReady, dispatchConfigHold{}, draining, supervisorForm, false)
}

// dispatchConfigHold is what reconcileA2AStack's one reading of the profile
// namespace says about the dispatch config: absent when the pass dropped its
// bound profiles only because the namespace read absent, with bound the
// profiles it dropped that the identity map admits.
type dispatchConfigHold struct {
	absent bool
	bound  []agentv1alpha1.AgentProfile
}

// profileNamespaceAbsentSinceAnnotation is on the dispatch ConfigMap while a
// hold runs: when a pass first found the profile namespace absent with the
// config listing live profiles (RFC 3339). On the object, not in memory, so
// an operator restarted mid-window continues the same window.
// reconcileA2AStack clears it on any pass that reads the namespace present.
const profileNamespaceAbsentSinceAnnotation = "kubeagents.x-k8s.io/profile-namespace-absent-since"

// reconcileA2ADispatcherHolding is reconcileA2ADispatcherWithJobMode for a
// pass that may have dropped bound profiles only because the profile
// namespace read absent (hold, reconcileA2AStack's). Such a pass holds what
// the absence alone would take: the not-ready gate below already keeps the
// pools, their CA bundle and the dispatcher's pod-read Role, and the dispatch
// config keeps listing the profiles it listed live, rendered from their
// current specs (dispatchConfigHeldProfiles), rather than being rewritten
// without them (gke-labs/kube-agents#9533), for a2aDrainingWindow from the
// first such pass. Past that the namespace is taken as gone: the profiles
// drain as for a removal. The pass after the namespace is back renders the
// config from the profiles again.
//
// fenced says the pass's fences (reconcileA2ANetworkFences) already wrote the
// dispatcher's fence, so it is left out of this render and a running install
// applies it once per pass.
func (r *PlatformAgentReconciler) reconcileA2ADispatcherHolding(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, profileNamespaceReady bool, hold dispatchConfigHold, draining []a2aDispatchProfile, supervisorForm string, fenced bool) (jobModeVerdict *metav1.Condition, profileErr error, err error) {
	// Past the size one identity-map shard can carry, the map leaves the
	// dispatcher's entry out, so it is torn down as though switched off; the
	// DispatcherCeiling condition says why (gke-labs/kube-agents#5381). The
	// dispatch config is still written, with the draining profiles alone: they
	// are read from it, with their deadlines, so the teardown lasts until those
	// drains run out rather than one pass. The live profiles stay out, so the
	// write fits whichever limit was passed; nothing dispatches for them.
	overCeiling := false
	if a2aDispatcherEnabled() {
		_, over, cerr := a2aDispatcherCeiling(agent, profiles, draining)
		if cerr != nil {
			return nil, nil, cerr
		}
		overCeiling = over
	}
	if !a2aDispatcherEnabled() || overCeiling {
		profileErr, err = r.removeA2ADispatcher(ctx, agent, overCeiling)
		if overCeiling && err == nil {
			cm, berr := buildA2ADispatchConfigMap(agent, nil, draining)
			if berr == nil {
				berr = ctrl.SetControllerReference(agent, cm, r.Scheme)
			}
			if berr == nil {
				berr = r.applyManaged(ctx, agent, cm)
			}
			err = berr
		}
		if profileErr == nil && err == nil {
			jobModeVerdict = jobModeTornDown
		}
		return jobModeVerdict, profileErr, err
	}
	// One rendering of each unattended profile's Job template, into the
	// dispatch config and into the admission policy's params, so the two
	// never differ.
	imageVolumes := r.imageVolumeSupported(agent)
	// The task-signing key first: the Job templates carry its public half,
	// and the Deployment below mounts its seed, which the pod can't start
	// without. #4130 made the key; this only ensures it exists.
	signingKey, err := r.ensureA2ATaskSigningKeySecret(ctx, agent)
	if err != nil {
		return nil, nil, fmt.Errorf("failed to ensure the A2A task-signing key for the dispatcher: %w", err)
	}
	jobTemplates := dispatchJobTemplates(agent, profiles, imageVolumes, signingKey.Public)
	// Each tier's inference gateway key, once the gateway serves it, into the
	// one rendering both readers take (inference_key_callers.go).
	withTierInferenceKeys(jobTemplates, inferenceKeyCallersFrom(ctx))
	// And kube-proxy for the worker's kubectl, by the pass's reading, as the
	// warm pools get it (kube_proxy_profiles.go). On keep each template keeps
	// what its applied param has. A failed read of those is the profile
	// namespace's failure, handled below with the others: no param is
	// rewritten on a guess, Job mode is off for the pass as for any failed
	// read of the params (the dispatcher's Jobs Role and its templates come
	// back on the next), and the agent's own namespace carries on.
	routeErr := r.routeDispatchJobTemplates(ctx, agent, jobTemplates)
	// Wanted: the chart's signal, and the policy in the cluster as
	// rendered. A read that answers neither way changes nothing.
	signal := dispatcherJobPolicyRendered()
	jobMode := signal
	if jobMode {
		ok, why, err := r.dispatcherJobPolicyInPlace(ctx)
		if err != nil {
			return nil, nil, fmt.Errorf("check the dispatcher Job admission policy: %w", err)
		}
		if !ok {
			jobMode = false
			msg := fmt.Sprintf("A2A_DISPATCHER_JOB_POLICY is set but the dispatcher Job admission policy is not in place (%s), %s", why, jobModeOffConsequence)
			r.recordEvent(agent, corev1.EventTypeWarning, reasonDispatcherJobPolicyMissing, msg)
			jobModeVerdict = jobModeOff(jobModeReasonPolicyMissing, msg)
		}
	}
	// Wanted, the params and the Jobs Role come before the dispatch config
	// that names the templates, so the config never says Job mode while the
	// dispatcher can't run one. Any failure, or a profile namespace not
	// ready or not selected by the policy's binding (the binding selects
	// profile namespaces by labels it may lack), or a policy not in place,
	// revokes the Jobs Role alone and leaves the templates out, so unattended
	// tasks have no worker (the warm pools serve the read tier only) and are
	// refused no-worker at admission, and confirmed changes are refused
	// change-needs-job; Jobs already running stay, since the policy holds
	// only creates and each was held to its template when made. Only the
	// signal off (a deliberate gate-off) tears Job mode down, below.
	// revokeErr is the !jobMode arm's revoke, which the gate-off sweep
	// below starts from rather than repeat; bundleCopied spares the pool
	// pass a second copy of the CA bundle.
	var jobErr, revokeErr error
	var bundleCopied bool
	switch {
	case !jobMode:
		jobTemplates = nil
		revokeErr = r.revokeDispatcherJobsRole(ctx, agent)
		jobErr = revokeErr
	case routeErr != nil:
		jobTemplates = nil
		jobErr = goerrors.Join(routeErr, r.revokeDispatcherJobsRole(ctx, agent))
		jobModeVerdict = jobModeGrantFailed(jobErr)
	case !profileNamespaceReady:
		jobTemplates = nil
		jobErr = r.revokeDispatcherJobsRole(ctx, agent)
		jobModeVerdict = jobModeOff(jobModeReasonNamespaceNotReady, fmt.Sprintf(
			"the profile namespace %s is not ready (absent, without the chart's markers, or its network fence not applied this pass), %s",
			profileNamespaceName(agent), jobModeOffConsequence))
	default:
		selected, err := r.profileNamespaceSelectedByJobPolicy(ctx, agent)
		if err != nil || !selected {
			if err == nil {
				msg := fmt.Sprintf("the profile namespace %s lacks the %s=%s label the dispatcher Job admission policy selects it by, %s",
					profileNamespaceName(agent), labelPartOf, partOfKubeAgents, jobModeOffConsequence)
				r.recordEvent(agent, corev1.EventTypeWarning, reasonDispatcherJobPolicyMissing, msg)
				jobModeVerdict = jobModeOff(jobModeReasonNamespaceNotSelected, msg)
			}
			jobTemplates = nil
			jobErr = goerrors.Join(err, r.revokeDispatcherJobsRole(ctx, agent))
			if err != nil {
				jobModeVerdict = jobModeGrantFailed(jobErr)
			}
			break
		}
		// The NATS CA bundle the Job pods mount, copied before the templates
		// and the Jobs Role are published, so no Job is created on a bundle
		// that isn't there.
		if len(jobTemplates) > 0 {
			if err := r.copyProfileCABundle(ctx, agent); err != nil {
				jobTemplates = nil
				jobErr = goerrors.Join(err, r.revokeDispatcherJobsRole(ctx, agent))
				jobModeVerdict = jobModeGrantFailed(jobErr)
				break
			}
			bundleCopied = true
		}
		if err := r.reconcileDispatchJobParams(ctx, agent, jobTemplates); err != nil {
			jobTemplates = nil
			jobErr = goerrors.Join(err, r.revokeDispatcherJobsRole(ctx, agent))
			jobModeVerdict = jobModeGrantFailed(jobErr)
			// A foreign param stands until somebody removes it, which no
			// retry does, so it has a reason of its own; its error says
			// which object.
			if goerrors.As(err, new(errForeignDispatchJobParam)) {
				jobModeVerdict = jobModeOff(jobModeReasonForeignJobTemplate, err.Error())
			}
			break
		}
		jobModeVerdict = jobModeOn(profileNamespaceName(agent))
		for _, obj := range []client.Object{buildA2ADispatcherJobsRole(agent), buildA2ADispatcherJobsRoleBinding(agent)} {
			if err := r.applyManaged(ctx, agent, obj); err != nil {
				jobTemplates = nil
				jobErr = goerrors.Join(fmt.Errorf("the dispatcher's Jobs %T: %w", obj, err), r.revokeDispatcherJobsRole(ctx, agent))
				jobModeVerdict = jobModeGrantFailed(jobErr)
				break
			}
		}
	}
	// A profile whose Job pods would never schedule got no template; the
	// error names it, as the pool path's does.
	jobErr = goerrors.Join(dispatchJobToolsProblems(agent, profiles, imageVolumes), jobErr)
	for i := range profiles {
		if jobTemplates[profiles[i].Name] == nil {
			continue
		}
		if problem := autopilotRatioProblem(&profiles[i]); problem != "" {
			r.recordEvent(agent, corev1.EventTypeWarning, reasonProfileJobResources, "AgentProfile "+profiles[i].Name+": "+problem)
		}
	}
	// Held, the config's live profiles are the held ones, with no Job
	// template (Job mode is off while the namespace is not ready), and its
	// draining ones are read against them, so a profile that left meanwhile
	// drains as it would have.
	cmProfiles, cmDraining := profiles, draining
	if hold.absent {
		held, holding, err := r.dispatchConfigHeldProfiles(ctx, agent, hold.bound)
		if err != nil {
			return jobModeVerdict, nil, err
		}
		if holding {
			if cmDraining, err = r.dispatchDraining(ctx, agent, held); err != nil {
				return jobModeVerdict, nil, err
			}
			cmProfiles = held
			logf.FromContext(ctx).Info("profile namespace not ready; the dispatch config keeps the profiles it lists live rather than dropping them",
				"namespace", profileNamespaceName(agent), "profiles", len(held))
		}
	}
	cm, err := buildA2ADispatchConfigMapForm(agent, cmProfiles, jobTemplates, cmDraining, supervisorForm)
	if err != nil {
		return jobModeVerdict, nil, fmt.Errorf("failed to render the dispatch config: %w", err)
	}
	// A ceiling too small for every reserve is said out loud, so nobody
	// finds out by interactive users waiting.
	ceiling := resolveProfileCeiling(agent)
	child, interactive := dispatchReserves(agent, ceiling)
	if msg := dispatchReservesShortfall(agent, ceiling, child, interactive); msg != "" {
		r.recordEvent(agent, corev1.EventTypeWarning, reasonProfileReservesShort, msg)
	}
	resolved := resolveAgentProfileIdentities(agent, profiles)
	for i := range profiles {
		// Only profiles the dispatch config admits: a refused one has no
		// tasks to cap, and its condition says why it's refused.
		if resolved[profiles[i].Name].refused != nil {
			continue
		}
		if d, capped := cappedTaskDeadline(agent, &profiles[i]); capped {
			r.recordEvent(agent, corev1.EventTypeWarning, reasonProfileDeadlineCapped, fmt.Sprintf(
				"AgentProfile %s: spec.lifecycle.activeDeadlineSeconds %d is clamped to %ds by the install's task deadline cap (spec.harness.tuning.profiles.maxTaskDeadlineSeconds), so its tasks end at %ds",
				profiles[i].Name, profiles[i].Spec.Lifecycle.ActiveDeadlineSeconds, d, d))
		}
	}
	dispatcher := buildA2ADispatcherDeployment(agent)
	withA2ASpanExportEnv(&dispatcher.Spec.Template.Spec, a2aDispatcherContainerName, a2aSpanExportEnv(agent, a2aDispatcherSpanServiceSuffix, r.resolveA2ASpanCollector(ctx, agent)))
	// The seed is a file mount, so a repaired key wouldn't reach a running
	// dispatcher. A hash of its public half on the pod template rolls the
	// dispatcher when the key changes, as the callout rolls on its env.
	dispatcher.Spec.Template.Annotations = map[string]string{a2aTaskSigningKeyHashAnnotation: a2aTaskSigningKeyHash(signingKey.Public)}
	// The identity before the Deployment that mounts a token for it, and the
	// config and its Role before the pod that watches them.
	owned := []client.Object{
		buildA2ADispatcherServiceAccount(agent),
		cm,
		buildA2ADispatcherConfigRole(agent),
		buildA2ADispatcherConfigRoleBinding(agent),
	}
	// The fence before the pod whose listener it guards, unless this pass's
	// fences already applied it (reconcileA2ANetworkFences).
	if !fenced {
		owned = append(owned, buildA2ADispatcherNetworkPolicy(agent))
	}
	owned = append(owned, dispatcher)
	for _, obj := range owned {
		if err := ctrl.SetControllerReference(agent, obj, r.Scheme); err != nil {
			return jobModeVerdict, nil, err
		}
		if err := r.applyManaged(ctx, agent, obj); err != nil {
			return jobModeVerdict, nil, fmt.Errorf("failed to apply the A2A dispatcher's %T: %w", obj, err)
		}
	}
	if !profileNamespaceReady {
		return jobModeVerdict, jobErr, nil
	}
	for _, obj := range []client.Object{buildA2ADispatcherPodsRole(agent), buildA2ADispatcherPodsRoleBinding(agent)} {
		if err := r.applyManaged(ctx, agent, obj); err != nil {
			return jobModeVerdict, fmt.Errorf("the dispatcher's pod-read %T: %w", obj, err), nil
		}
	}
	// Gated off: what an earlier pass rendered goes, before the pools, so
	// the CA bundle (which the Job pods mount too) goes after the Jobs.
	// The !jobMode arm has revoked the Jobs Role, deleteDispatcherJobResources'
	// first step, so the sweep goes on from there.
	var sweepErr error
	if !signal {
		sweepErr = revokeErr
		if sweepErr == nil {
			sweepErr = r.deleteDispatcherJobsAndTemplates(ctx, agent)
		}
	}
	// The warm pools the dispatcher hands interactive tasks to
	// (agentprofile_pool.go). A failure there is the profile namespace's,
	// like the quota's. With no pool the CA bundle stays while Job mode is
	// signalled: a revoke or a transient failure above leaves templates out
	// but running Jobs in place, and their pods mount it. Only the gate-off
	// sweep, once it has deleted the Jobs, lets it go.
	poolErr := r.reconcileProfilePools(ctx, agent, profiles, resolved, bundleCopied, signal || sweepErr != nil)
	if !signal {
		if sweepErr == nil {
			jobModeVerdict = jobModeTornDown
		}
		return jobModeVerdict, goerrors.Join(poolErr, sweepErr), nil
	}
	return jobModeVerdict, goerrors.Join(jobErr, poolErr), nil
}

// removeA2ADispatcher deletes what reconcileA2ADispatcher rendered: the
// owned objects only if this agent controls them, and the profile namespace's
// Role and binding only if they carry this agent's labels.
func (r *PlatformAgentReconciler) removeA2ADispatcher(ctx context.Context, agent *agentv1alpha1.PlatformAgent, keepDispatchConfig bool) (profileErr error, err error) {
	// The pools and their bundle go first, whatever the deletes after them
	// do: their pods hold bus and broker tokens, and nothing dispatches to
	// them once the dispatcher is off.
	profileErr = r.deleteDispatcherPodsRBAC(ctx, agent)
	name := a2aDispatcherName(agent)
	var errs []error
	for _, obj := range []client.Object{
		&appsv1.Deployment{}, &networkingv1.NetworkPolicy{}, &rbacv1.RoleBinding{}, &rbacv1.Role{}, &corev1.ServiceAccount{},
	} {
		if err := r.deleteIfControlled(ctx, agent, obj, types.NamespacedName{Namespace: agent.Namespace, Name: name}); err != nil {
			errs = append(errs, err)
		}
	}
	if keepDispatchConfig {
		return profileErr, goerrors.Join(errs...)
	}
	if err := r.deleteIfControlled(ctx, agent, &corev1.ConfigMap{}, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}); err != nil {
		errs = append(errs, err)
	}
	return profileErr, goerrors.Join(errs...)
}

// deleteDispatcherPodsRBAC removes what the dispatcher left in the profile
// namespace: its pod-read Role and binding, this agent's warm pools, and Job
// mode's Jobs, Job templates and Jobs Role (deleteDispatcherJobResources),
// each if it carries this agent's labels.
func (r *PlatformAgentReconciler) deleteDispatcherPodsRBAC(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	// Each runs whatever the others return: the warm pools have no owner
	// reference, so nothing else would reclaim pods holding bus and broker
	// tokens.
	return goerrors.Join(r.deleteDispatcherPodReadRBAC(ctx, agent), r.deleteProfilePools(ctx, agent), r.deleteDispatcherJobResources(ctx, agent))
}

// deleteDispatcherPodReadRBAC removes the dispatcher's pod-read Role and
// binding from the profile namespace, if they carry this agent's labels.
// Read uncached: Role is a kind this controller doesn't watch.
func (r *PlatformAgentReconciler) deleteDispatcherPodReadRBAC(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	key := types.NamespacedName{Namespace: profileNamespaceName(agent), Name: a2aDispatcherName(agent)}
	for _, obj := range []client.Object{&rbacv1.RoleBinding{}, &rbacv1.Role{}} {
		if err := r.a2aReader().Get(ctx, key, obj); err != nil {
			if apierrors.IsNotFound(err) {
				continue
			}
			return fmt.Errorf("the dispatcher's pod-read %T: %w", obj, err)
		}
		if !agentLabelsMark(obj, agent) {
			continue
		}
		if err := client.IgnoreNotFound(r.Delete(ctx, obj)); err != nil {
			return fmt.Errorf("deleting the dispatcher's pod-read %T: %w", obj, err)
		}
	}
	return nil
}

// deleteIfControlled deletes the named object if this agent controls it.
func (r *PlatformAgentReconciler) deleteIfControlled(ctx context.Context, agent *agentv1alpha1.PlatformAgent, obj client.Object, key types.NamespacedName) error {
	// Uncached for the kinds this controller doesn't watch (Role,
	// RoleBinding), so the read doesn't start a cluster-wide informer.
	reader := client.Reader(r.Client)
	switch obj.(type) {
	case *rbacv1.Role, *rbacv1.RoleBinding:
		reader = r.a2aReader()
	}
	if err := reader.Get(ctx, key, obj); err != nil {
		return client.IgnoreNotFound(err)
	}
	if !metav1.IsControlledBy(obj, agent) {
		return nil
	}
	return client.IgnoreNotFound(r.Delete(ctx, obj))
}

// agentLabelsMark reports whether obj carries this agent's a2a labels, the
// ownership test for objects in the profile namespace.
func agentLabelsMark(obj client.Object, agent *agentv1alpha1.PlatformAgent) bool {
	return agentLabelsMarkComponent(obj, agent, "dispatcher")
}

// agentLabelsMarkComponent is agentLabelsMark for an object of another
// component: it carries this agent's labels with that component.
func agentLabelsMarkComponent(obj client.Object, agent *agentv1alpha1.PlatformAgent, component string) bool {
	want := a2aLabels(agent, component)
	got := obj.GetLabels()
	for k, v := range want {
		if got[k] != v {
			return false
		}
	}
	return true
}

// a2aDrainingNameExclusions are the names, beyond the bucket users, that
// can't be a draining profile's: the static principals, every user the map
// renders (the callout-authenticated principals included), and the callout's
// own user. One list, read by drainingDispatchProfiles and by the map's
// mirror alike (a2aCanDrainAs), so nothing carried into draining is refused
// later (#5553, round 2).
func a2aDrainingNameExclusions(agent *agentv1alpha1.PlatformAgent) []string {
	// The dispatcher's and the operator's users are rendered by their own
	// paths, not a2aIdentities, so they are named here.
	names := append([]string{a2aCalloutConfUser, a2aDispatcherUser, a2aOperatorBusUser}, a2aStaticPrincipalNames(agent)...)
	for _, id := range a2aIdentities(agent) {
		names = append(names, id.user)
	}
	return names
}

// a2aCanDrainAs reports whether name can be a draining profile's: not a
// reserved addressee, not one of excluded (a2aDrainingNameExclusions, plus a
// map's own entry users where the caller has them), and not a dispatcher
// bucket user, whatever the switch says.
func a2aCanDrainAs(name string, excluded []string) bool {
	return !slices.Contains(a2aReservedAddressees(), name) && !slices.Contains(excluded, name) && !isDispatcherBucketUser(name)
}
