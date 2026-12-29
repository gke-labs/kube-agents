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
	"os"
	"strconv"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The OKF memory curator (a2a/cmd/curator): a standalone, credential-free pod
// that ingests learning outcomes from NATS, indexes OKF records into Hindsight,
// publishes the active blueprint digest, and answers semantic memory queries.
// The operator renders this workload only when A2A_CURATOR is "true".
const (
	// a2aCuratorEnvVar enables the curator pod under mode next when set to "true".
	a2aCuratorEnvVar = "A2A_CURATOR"
	// a2aCuratorAgentEnvVar is set to a2aCuratorAgentEnvValue on the agent container only when the
	// curator is rendered, the same condition under which the agent's bus identity holds the curator
	// subjects (a2aAgentIdentity). The scan gate's curator calls key on it, so without the curator
	// they make no bus call the authmap would refuse (#9190).
	a2aCuratorAgentEnvVar   = "A2A_CURATOR_ENABLED"
	a2aCuratorAgentEnvValue = "true"

	a2aCuratorComponent       = "curator"
	a2aCuratorContainer       = "curator"
	a2aCuratorNameSuffix      = "-curator"
	a2aCuratorNetpolSuffix    = "-curator-netpol"
	a2aCuratorNetpolComponent = a2aCuratorComponent + "-netpol"

	// The curator binary ships in the tools image (a2aToolsImage) alongside /mcp.
	a2aCuratorCommand = "/curator"

	a2aCuratorStatusPort = 8080
	a2aCuratorPortName   = "status"
	a2aCuratorHealthPath = "/healthz"
	a2aCuratorReadyPath  = "/readyz"

	a2aCuratorStateVolume    = "curator-state"
	a2aCuratorStateMountPath = "/var/lib/curator"
	a2aCuratorRepoDir        = "/var/lib/curator/knowledge-store"

	a2aCuratorHindsightPort = 8888

	a2aCuratorEnvGoMemLimit = "GOMEMLIMIT"
	// a2aCuratorProjectQueryEnvVar, "true", lets the curator answer the
	// project memory query (a2a/memory projectQueryEnabled).
	a2aCuratorProjectQueryEnvVar = "CURATOR_PROJECT_QUERY"
	a2aCuratorGoMemLimitPercent  = 85

	a2aCuratorReadinessPeriod  = 5
	a2aCuratorReadinessFailure = 3
	a2aCuratorLivenessPeriod   = 10
	a2aCuratorLivenessFailure  = 6
	a2aCuratorStartupPeriod    = 5
	a2aCuratorStartupFailure   = 60

	a2aCuratorCPURequest    = "50m"
	a2aCuratorCPULimit      = "500m"
	a2aCuratorMemoryRequest = "64Mi"
	a2aCuratorMemoryLimit   = "256Mi"

	a2aCuratorFenceIndex = 2

	// credentialProxyCuratorAudience is the curator pod's audience for
	// calling POST /v1/vcs/snapshot on credential-proxy.
	credentialProxyCuratorAudience       = "kubeagents-credential-proxy-curator" // #nosec G101 -- Token audience name, not a credential
	credentialProxyCuratorAudienceEnvVar = "CREDENTIAL_PROXY_CURATOR_AUDIENCE"   // #nosec G101 -- Env var name, not a credential
	credentialProxyCuratorCallersEnvVar  = "CREDENTIAL_PROXY_CURATOR_CALLERS"    // #nosec G101 -- Env var name, not a credential

	a2aCuratorBrokerTokenVolume   = "curator-broker-token"                         // #nosec G101 -- Volume name, not a credential
	a2aCuratorBrokerTokenMountDir = "/var/run/secrets/kubeagents/credential-proxy" // #nosec G101 -- Mount path, not a credential
	a2aCuratorBrokerTokenKey      = "token"                                        // #nosec G101 -- Projected file name, not a credential
	a2aCuratorBrokerTokenTTL      = 3600

	a2aCuratorBrokerURLEnvVar       = "CREDENTIAL_PROXY_URL"
	a2aCuratorBrokerTokenFileEnvVar = "CREDENTIAL_PROXY_TOKEN_FILE" // #nosec G101 -- Env var name, not a credential
)

// a2aCuratorGoMemLimit returns 85 percent of the curator memory limit in bytes.
func a2aCuratorGoMemLimit() string {
	limit := resource.MustParse(a2aCuratorMemoryLimit)
	return strconv.FormatInt(limit.Value()*a2aCuratorGoMemLimitPercent/100, 10)
}

// a2aCuratorEnabled reports whether the operator renders the curator pod.
func a2aCuratorEnabled() bool {
	return os.Getenv(a2aCuratorEnvVar) == "true"
}

func a2aCuratorName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + a2aCuratorNameSuffix
}

func a2aCuratorNetpolName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + a2aCuratorNetpolSuffix
}

func a2aCuratorPodSelector(agent *agentv1alpha1.PlatformAgent) map[string]string {
	return map[string]string{
		"app":                           a2aCuratorName(agent),
		"kubeagents.x-k8s.io/component": a2aCuratorComponent,
	}
}

// a2aCuratorNATSPeers returns the curator pod peer for port 4222 on the NATS
// NetworkPolicy when A2A_CURATOR is enabled.
func a2aCuratorNATSPeers(agent *agentv1alpha1.PlatformAgent) []networkingv1.NetworkPolicyPeer {
	if !a2aCuratorEnabled() {
		return nil
	}
	return []networkingv1.NetworkPolicyPeer{{PodSelector: &metav1.LabelSelector{
		MatchLabels: a2aCuratorPodSelector(agent),
	}}}
}

// a2aCuratorBrokerCaller returns the TokenReview username for the curator pod's ServiceAccount.
func a2aCuratorBrokerCaller(agent *agentv1alpha1.PlatformAgent) string {
	return fmt.Sprintf("system:serviceaccount:%s:%s", agent.Namespace, a2aCuratorName(agent))
}

// a2aCuratorBrokerPeers returns the curator pod peer for credential-proxy ingress when A2A_CURATOR is enabled.
func a2aCuratorBrokerPeers(agent *agentv1alpha1.PlatformAgent) []networkingv1.NetworkPolicyPeer {
	if !a2aCuratorEnabled() {
		return nil
	}
	return []networkingv1.NetworkPolicyPeer{{PodSelector: &metav1.LabelSelector{
		MatchLabels: a2aCuratorPodSelector(agent),
	}}}
}

// a2aCuratorAgentEnv returns the agent container's curator signal when A2A_CURATOR is enabled, and
// nothing otherwise.
func a2aCuratorAgentEnv() []corev1.EnvVar {
	if !a2aCuratorEnabled() {
		return nil
	}
	return []corev1.EnvVar{{Name: a2aCuratorAgentEnvVar, Value: a2aCuratorAgentEnvValue}}
}

// a2aCuratorBrokerEnv returns the credential-proxy environment variables conferring the curator role when A2A_CURATOR is enabled.
func a2aCuratorBrokerEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if !a2aCuratorEnabled() {
		return nil
	}
	return []corev1.EnvVar{
		{Name: credentialProxyCuratorAudienceEnvVar, Value: credentialProxyCuratorAudience},
		{Name: credentialProxyCuratorCallersEnvVar, Value: a2aCuratorBrokerCaller(agent)},
	}
}

// buildA2ACuratorServiceAccount builds the dedicated ServiceAccount for the
// curator pod. No Role or ClusterRole binds to this ServiceAccount.
func buildA2ACuratorServiceAccount(agent *agentv1alpha1.PlatformAgent) *corev1.ServiceAccount {
	return &corev1.ServiceAccount{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ServiceAccount"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aCuratorName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, a2aCuratorComponent),
		},
	}
}

// buildA2ACuratorDeployment builds the credential-free curator Deployment.
// reconcileA2ACurator adds the curator's inference gateway key, once served.
func buildA2ACuratorDeployment(agent *agentv1alpha1.PlatformAgent) *appsv1.Deployment {
	name := a2aCuratorName(agent)
	selector := a2aCuratorPodSelector(agent)
	podLabels := a2aLabels(agent, a2aCuratorComponent)
	for k, v := range selector {
		podLabels[k] = v
	}

	probe := func(path string, period, failure int32) *corev1.Probe {
		return &corev1.Probe{
			ProbeHandler: corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{
				Path: path, Port: intstr.FromInt32(a2aCuratorStatusPort),
			}},
			PeriodSeconds:    period,
			FailureThreshold: failure,
		}
	}

	return &appsv1.Deployment{
		TypeMeta:   metav1.TypeMeta{APIVersion: "apps/v1", Kind: "Deployment"},
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: a2aLabels(agent, a2aCuratorComponent)},
		Spec: appsv1.DeploymentSpec{
			Replicas: ptr.To(int32(1)),
			Strategy: appsv1.DeploymentStrategy{Type: appsv1.RecreateDeploymentStrategyType},
			Selector: &metav1.LabelSelector{MatchLabels: selector},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: podLabels},
				Spec: corev1.PodSpec{
					ServiceAccountName:           name,
					AutomountServiceAccountToken: ptr.To(false),
					DNSConfig:                    brokerCallerPodDNSConfig(),
					SecurityContext: &corev1.PodSecurityContext{
						RunAsNonRoot:   ptr.To(true),
						RunAsUser:      ptr.To(a2aToolsRunAsUser),
						FSGroup:        ptr.To(a2aToolsFSGroup),
						SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
					},
					Volumes: []corev1.Volume{
						a2aBusTokenVolumeSource(),
						a2aNATSCABundleVolume(agent),
						{
							Name: a2aCuratorBrokerTokenVolume,
							VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{
								DefaultMode: ptr.To(int32(0400)),
								Sources: []corev1.VolumeProjection{{ServiceAccountToken: &corev1.ServiceAccountTokenProjection{
									Audience:          credentialProxyCuratorAudience,
									ExpirationSeconds: ptr.To(int64(a2aCuratorBrokerTokenTTL)),
									Path:              a2aCuratorBrokerTokenKey,
								}}},
							}},
						},
						{
							Name: a2aCuratorStateVolume,
							VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{
								SizeLimit: ptr.To(resource.MustParse(a2aCuratorStateSizeLimit)),
							}},
						},
						a2aCuratorGitopsStateVolume(agent),
					},
					Containers: []corev1.Container{{
						Name:       a2aCuratorContainer,
						Image:      a2aToolsImage(),
						Command:    []string{a2aCuratorCommand, "daemon", "--repo", a2aCuratorRepoDir},
						WorkingDir: "/",
						Env: []corev1.EnvVar{
							{Name: "NATS_URL", Value: a2aNATSClientURL(agent)},
							a2aNATSCAFileEnvVar(),
							{Name: a2aBusUserEnv, Value: a2aCuratorUser},
							{Name: "CURATOR_STATUS_LISTEN", Value: fmt.Sprintf(":%d", a2aCuratorStatusPort)},
							{Name: "CURATOR_REPO_DIR", Value: a2aCuratorRepoDir},
							{Name: a2aCuratorBrokerURLEnvVar, Value: credentialProxyBaseURL(agent)},
							{Name: a2aCuratorBrokerTokenFileEnvVar, Value: a2aCuratorBrokerTokenMountDir + "/" + a2aCuratorBrokerTokenKey},
							{Name: hindsightAPIURLEnv, Value: hindsightAPIURL(agent)},
							{Name: "LITELLM_BASE_URL", Value: fmt.Sprintf("http://inference-gateway.%s.svc.cluster.local/v1", agent.Namespace)},
							{Name: a2aCuratorEnvGoMemLimit, Value: a2aCuratorGoMemLimit()},
							// Rendered with the project query's export and the
							// curator's publish on its reply subjects, so the
							// curator subscribes only where it can answer.
							{Name: a2aCuratorProjectQueryEnvVar, Value: "true"},
						},
						Ports: []corev1.ContainerPort{{Name: a2aCuratorPortName, ContainerPort: a2aCuratorStatusPort}},
						VolumeMounts: []corev1.VolumeMount{
							a2aBusTokenVolumeMount(),
							a2aNATSCABundleMount(),
							{Name: a2aCuratorBrokerTokenVolume, MountPath: a2aCuratorBrokerTokenMountDir, ReadOnly: true},
							{Name: a2aCuratorStateVolume, MountPath: a2aCuratorStateMountPath},
							{Name: a2aCuratorGitopsStateVolumeName, MountPath: a2aCuratorGitopsStateMountPath, ReadOnly: true},
						},
						StartupProbe:    probe(a2aCuratorHealthPath, a2aCuratorStartupPeriod, a2aCuratorStartupFailure),
						ReadinessProbe:  probe(a2aCuratorReadyPath, a2aCuratorReadinessPeriod, a2aCuratorReadinessFailure),
						LivenessProbe:   probe(a2aCuratorHealthPath, a2aCuratorLivenessPeriod, a2aCuratorLivenessFailure),
						Resources:       a2aCuratorResources(),
						SecurityContext: hardenedSecurityContext(),
					}},
				},
			},
		},
	}
}

func a2aCuratorResources() corev1.ResourceRequirements {
	resources := a2aResources(
		a2aCuratorCPURequest,
		a2aCuratorMemoryRequest,
		a2aCuratorCPULimit,
		a2aCuratorMemoryLimit,
	)
	resources.Requests[corev1.ResourceEphemeralStorage] = resource.MustParse(a2aCuratorEphemeralRequest)
	resources.Limits[corev1.ResourceEphemeralStorage] = resource.MustParse(a2aCuratorEphemeralRequest)
	return resources
}

// buildA2ACuratorNetworkPolicy restricts ingress to the curator pod's status/metrics
// listener from the GMP collector namespace and limits egress to cluster DNS,
// NATS, LiteLLM, hindsight-api, and credential-proxy.
func buildA2ACuratorNetworkPolicy(agent *agentv1alpha1.PlatformAgent, dnsClusterIPs []string) *networkingv1.NetworkPolicy {
	dnsPeers := clusterDNSPeers(dnsClusterIPs)
	ingress := []networkingv1.NetworkPolicyIngressRule{
		{
			From: []networkingv1.NetworkPolicyPeer{{
				NamespaceSelector: &metav1.LabelSelector{
					MatchLabels: map[string]string{labelMetadataName: gmpNamespace},
				},
			}},
			Ports: []networkingv1.NetworkPolicyPort{tcpPort(a2aCuratorStatusPort)},
		},
	}
	egress := []networkingv1.NetworkPolicyEgressRule{
		{
			Ports: []networkingv1.NetworkPolicyPort{udpPort(a2aDNSPort), tcpPort(a2aDNSPort)},
			To:    dnsPeers,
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
		{
			Ports: []networkingv1.NetworkPolicyPort{
				tcpPort(a2aLiteLLMServicePort),
				tcpPort(a2aLiteLLMUpstreamPort),
				tcpPort(a2aLiteLLMContainerPort),
			},
			To: []networkingv1.NetworkPolicyPeer{
				namespacedPodPeer(agent.Namespace, map[string]string{"app": "litellm"}),
			},
		},
		hindsightEgressRule(agent),
		{
			Ports: []networkingv1.NetworkPolicyPort{tcpPort(credentialProxyPort)},
			To: []networkingv1.NetworkPolicyPeer{
				namespacedPodPeer(agent.Namespace, credentialProxySelector(agent)),
			},
		},
	}

	return &networkingv1.NetworkPolicy{
		TypeMeta: metav1.TypeMeta{APIVersion: "networking.k8s.io/v1", Kind: "NetworkPolicy"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aCuratorNetpolName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, a2aCuratorNetpolComponent),
		},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{MatchLabels: a2aCuratorPodSelector(agent)},
			PolicyTypes: []networkingv1.PolicyType{
				networkingv1.PolicyTypeIngress,
				networkingv1.PolicyTypeEgress,
			},
			Ingress: ingress,
			Egress:  egress,
		},
	}
}

// reconcileA2ACurator applies the curator ServiceAccount and Deployment when
// A2A_CURATOR is enabled, or removes them when the flag is off.
func (r *PlatformAgentReconciler) reconcileA2ACurator(ctx context.Context, agent *agentv1alpha1.PlatformAgent, busHeld bool) error {
	if !a2aCuratorEnabled() {
		return r.removeA2ACurator(ctx, agent)
	}
	sa := buildA2ACuratorServiceAccount(agent)
	dep := buildA2ACuratorDeployment(agent)
	// The curator class's inference gateway key, once the gateway serves it
	// (inference_key_callers.go): the one Secret the curator reads.
	withInferenceKeyEnv(&dep.Spec.Template.Spec, a2aCuratorContainer, inferenceKeyCallersFrom(ctx), inferenceKeyClassCurator, curatorInferenceKeyEnv)
	objs := []client.Object{sa}
	if !busHeld {
		objs = append(objs, dep)
	} else if err := r.Get(ctx, client.ObjectKeyFromObject(dep), &appsv1.Deployment{}); errors.IsNotFound(err) {
		objs = append(objs, dep)
	} else if err != nil {
		return err
	}
	for _, obj := range objs {
		if err := ctrl.SetControllerReference(agent, obj, r.Scheme); err != nil {
			return err
		}
		if err := r.applyManaged(ctx, agent, obj); err != nil {
			return fmt.Errorf("failed to apply the curator's %T: %w", obj, err)
		}
	}
	return nil
}

// removeA2ACurator deletes owned curator resources when A2A_CURATOR is off,
// holding the NetworkPolicy until all curator pods terminate.
func (r *PlatformAgentReconciler) removeA2ACurator(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	noPodLeft := func() (bool, error) {
		pods := &corev1.PodList{}
		if err := r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace),
			client.MatchingLabels(a2aCuratorPodSelector(agent))); err != nil {
			return false, fmt.Errorf("failed to list the curator's pods: %w", err)
		}
		return len(pods.Items) == 0, nil
	}
	for i, entry := range r.a2aCuratorObjects(agent) {
		var ready func() (bool, error)
		if i == a2aCuratorFenceIndex {
			ready = noPodLeft
		}
		if err := r.deleteA2AObjectIfOwned(ctx, agent, entry.obj, entry.reader, ready); err != nil {
			return fmt.Errorf("failed to remove the curator's %T: %w", entry.obj, err)
		}
	}
	return nil
}

// a2aCuratorObjects returns the curator Deployment, ServiceAccount, and fence.
func (r *PlatformAgentReconciler) a2aCuratorObjects(agent *agentv1alpha1.PlatformAgent) []a2aTeardownEntry {
	ns := agent.Namespace
	return []a2aTeardownEntry{
		{&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: a2aCuratorName(agent), Namespace: ns}}, r.Client},
		{&corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: a2aCuratorName(agent), Namespace: ns}}, r.Client},
		{&networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: a2aCuratorNetpolName(agent), Namespace: ns}}, r.Client},
	}
}

const (
	// a2aCuratorGitopsStateVolumeName mounts the project_repos list of the
	// agent's gitops-state ConfigMap, where the curator learns which
	// repositories it indexes into the project bank alone, never the shared
	// one (curator.go configuredProjectEntry).
	a2aCuratorGitopsStateVolumeName = "gitops-state"
	// a2aCuratorGitopsStateMountPath is the curator's defaultPodStateDir.
	a2aCuratorGitopsStateMountPath = "/etc/gitops"
)

// a2aCuratorGitopsStateVolume projects project_repos alone. Mounting
// managed_repos or context_repos too would turn on the curator's role checks
// against them (resolveConfiguredRepoRole) on every install, refusing index
// requests it serves today. Optional, so an install whose ConfigMap is
// missing, or has no project_repos, starts the curator as before.
func a2aCuratorGitopsStateVolume(agent *agentv1alpha1.PlatformAgent) corev1.Volume {
	items := []corev1.KeyToPath{{Key: gitopsStateProjectReposKey, Path: gitopsStateProjectReposKey}}
	return corev1.Volume{
		Name: a2aCuratorGitopsStateVolumeName,
		VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
			LocalObjectReference: corev1.LocalObjectReference{Name: agent.Name + gitopsStateConfigMapSuffix},
			Items:                items,
			DefaultMode:          ptr.To(int32(0444)),
			Optional:             ptr.To(true),
		}},
	}
}
