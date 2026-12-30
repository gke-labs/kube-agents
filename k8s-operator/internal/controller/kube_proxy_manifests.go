package controller

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"encoding/pem"
	"fmt"
	"math/big"
	"os"
	"path"
	"strconv"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	policyv1 "k8s.io/api/policy/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/memlimit"
)

const (
	// The kube-api proxy URL on the gateway's platform-agent container
	// (buildPodTemplateSpec); gke_endpoint.KUBE_PROXY_ENVS reads it.
	kubeProxyInUseURLEnv                 = "KUBE_PROXY_IN_USE_URL"
	kubeProxyPort                  int32 = 8443
	kubeProxyMetricsPort           int32 = 8444
	kubeProxyMetricsPortName             = "kube-metrics"            // #nosec G101 -- Container port name, not a credential
	kubeProxyMetricsPortEnv              = "KUBE_PROXY_METRICS_PORT" // #nosec G101 -- Environment variable name, not a credential
	kubeProxyImageEnvVar                 = "KUBE_PROXY_IMAGE"
	kubeProxyRepositoryName              = "kube-proxy"
	kubeProxyCABundleSuffix              = "-kube-proxy-ca-bundle"
	kubeProxyTLSVolumeName               = "kube-proxy-tls" // #nosec G101 -- Volume name, not a credential
	kubeProxyTLSMountPath                = "/var/run/secrets/kubeagents/kube-proxy-tls"
	kubeProxyCAVolumeName                = "kube-proxy-ca"
	kubeProxyCAMountPath                 = "/var/run/secrets/kubeagents/kube-proxy-ca"
	kubeProxyCACertFile                  = kubeProxyCAMountPath + "/ca.crt"
	kubeProxyCPURequest                  = "100m"
	kubeProxyMemoryRequest               = "512Mi"
	kubeProxyCPULimit                    = "1"
	kubeProxyMemoryLimit                 = "1Gi"
	kubeProxyTLSHashAnnotation           = "kubeagents.x-k8s.io/tls-cert-hash"
	kubeProxyTLSClockSkew                = 5 * time.Minute
	kubeProxyTLSValidity                 = 10 * 365 * 24 * time.Hour
	kubeProxySecretDefaultMode           = int32(0440)
	kubeAPITokenExpirationSeconds        = int64(3600)
	kubeAPITokenVolumeName               = "event-watcher-ksa-token"
	kubeRootCAConfigMapName              = "kube-root-ca.crt"
	kubeProxyProbeInitialDelay           = int32(2)
	kubeProxyProbePeriod                 = int32(10)
	kubeProxyProbeTimeout                = int32(5)
	kubeProxyProbeFailureThreshold       = int32(3)

	// kubeProxyReplicas is two because every sandbox kubectl goes through
	// this proxy: on one replica a rollout or an eviction drops them all.
	// What the proxy holds is per-pod cache (TokenReview results, upstream
	// endpoints, token sources) that each replica fills on its own, so
	// either replica answers any request.
	kubeProxyReplicas = int32(2)
	// kubeProxyPreStopSleepSeconds holds SIGTERM until the terminating
	// replica's endpoint removal has propagated, so connections opened in
	// that window still reach a listening server. It plus the proxy's 10s
	// shutdown timeout fits the default 30s grace period. The native sleep
	// handler, because the image is distroless and has no sleep binary; it
	// is on by default from Kubernetes 1.30. A 1.29 apiserver drops it, and
	// a kubelet older than 1.30 logs FailedPreStopHook and skips the wait.
	kubeProxyPreStopSleepSeconds = int64(5)
	// kubeProxyRolloutMaxUnavailable rolls one replica at a time with no
	// surge (kubeProxyRolloutMaxSurge), so a rollout never needs pod or
	// CPU quota beyond the running count: a surge pod in a namespace at its
	// ResourceQuota pends and wedges the rollout. The other replica keeps
	// serving while the first restarts.
	kubeProxyRolloutMaxUnavailable = int32(1)
	kubeProxyRolloutMaxSurge       = int32(0)
	// kubeProxyPDBMaxUnavailable lets a drain evict one replica and makes
	// it wait for that one to be Ready before the second goes. Always
	// maxUnavailable, never minAvailable:
	// agents/platform/governance/obtainability_audit_sop.md §3.3 and §3.4.
	kubeProxyPDBMaxUnavailable = int32(1)
	// The spread is advisory (ScheduleAnyway) so a single-node install still
	// schedules both replicas; pod-template-hash scopes the skew to one
	// ReplicaSet, as a2aVerifierSpreadMatchLabelKey explains.
	kubeProxySpreadTopologyKey   = "kubernetes.io/hostname"
	kubeProxySpreadMaxSkew       = int32(1)
	kubeProxySpreadMatchLabelKey = "pod-template-hash"

	// kubeProxyHostClusterIDEnv names the gke_-shaped cluster ID that kube-proxy
	// aliases to its in-cluster API server (k8s-api-proxy/pkg/proxyserver).
	kubeProxyHostClusterIDEnv = "KUBE_PROXY_HOST_CLUSTER_ID"
	gkeClusterIDPrefix        = "gke_"
	gkeClusterIDSeparator     = "_"
)

// GOMEMLIMIT, the Go runtime's soft heap limit, is set to
// kubeProxyGoMemLimitPercent of kubeProxyMemoryLimit (kubeProxyGoMemLimit), so
// the collector works harder as the response cache and in-flight bodies push
// the heap toward the container's limit.
const kubeProxyGoMemLimitPercent = 85

// kubeProxyGoMemLimit is the kube-proxy container's GOMEMLIMIT:
// kubeProxyGoMemLimitPercent of its memory limit, in bytes (912680550 for
// 1Gi), derived from kubeProxyMemoryLimit so a change to the limit carries over.
func kubeProxyGoMemLimit() string {
	limit := resource.MustParse(kubeProxyMemoryLimit)
	return strconv.FormatInt(limit.Value()*kubeProxyGoMemLimitPercent/100, 10)
}

func kubeProxyName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-kube-proxy"
}

func kubeProxyTLSSecretName(agent *agentv1alpha1.PlatformAgent) string {
	return agentv1alpha1.KubeProxyTLSSecretName(agent.Name)
}

func kubeProxyCABundleName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + kubeProxyCABundleSuffix
}

func kubeProxySelector(agent *agentv1alpha1.PlatformAgent) map[string]string {
	return map[string]string{
		"app":                           kubeProxyName(agent),
		"kubeagents.x-k8s.io/component": "kube-proxy",
	}
}

// kubeProxyMode is kube-proxy's policy mode (k8s-api-proxy's KUBE_PROXY_MODE):
// reads, plus writes carrying a server-side dry run. The gateway gets the same
// value (A2A_KUBE_PROXY_MODE) and passes it to session pods, whose kubectl
// wrapper treats a failed write as refused only under a read-only mode.
const kubeProxyMode = "read-only-dry-run"

// kubeProxyPlatformNamespaceEnv names the platform namespace on kube-proxy: the
// variable the broker reads it from (credential_proxy.py's
// PLATFORM_NAMESPACE_ENV) and kube-proxy/taskgate's PlatformNamespaceEnv.
const kubeProxyPlatformNamespaceEnv = "KUBE_DEFAULT_NAMESPACE"

func kubeProxyURL(agent *agentv1alpha1.PlatformAgent) string {
	return fmt.Sprintf("https://%s.%s.svc.cluster.local:%d",
		kubeProxyName(agent), agent.Namespace, kubeProxyPort)
}

func resolveKubeProxyImage() string {
	if override := os.Getenv(kubeProxyImageEnvVar); override != "" {
		return override
	}
	if operatorImage := os.Getenv(operatorImageEnvVar); operatorImage != "" {
		return deriveImageFromOperator(operatorImage, kubeProxyRepositoryName)
	}
	if agentImage := os.Getenv(platformAgentImageEnvVar); agentImage != "" {
		return deriveImageFromOperator(agentImage, kubeProxyRepositoryName)
	}
	return "ghcr.io/gke-labs/kube-agents/" + kubeProxyRepositoryName + ":" + DefaultPlatformAgentVersion
}

func buildKubeProxyService(agent *agentv1alpha1.PlatformAgent) *corev1.Service {
	svc := &corev1.Service{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "Service"},
		ObjectMeta: metav1.ObjectMeta{Name: kubeProxyName(agent), Namespace: agent.Namespace},
		Spec: corev1.ServiceSpec{
			Selector: kubeProxySelector(agent),
			Ports: []corev1.ServicePort{
				{
					Name:       "https",
					Port:       kubeProxyPort,
					TargetPort: intstr.FromString("https"),
					Protocol:   corev1.ProtocolTCP,
				},
				{
					Name:       kubeProxyMetricsPortName,
					Port:       kubeProxyMetricsPort,
					TargetPort: intstr.FromString(kubeProxyMetricsPortName),
					Protocol:   corev1.ProtocolTCP,
				},
			},
		},
	}
	withCommonLabels(svc, agent)
	return svc
}

func kubeProxyOTelEnvVars(agent *agentv1alpha1.PlatformAgent, endpoint string, disabled bool) []corev1.EnvVar {
	envs := otelTelemetryEnvVars("platform", agent.Name, agent.Namespace, endpoint, disabled)
	for i := range envs {
		if envs[i].Name == "OTEL_SERVICE_NAME" {
			envs[i].Value = kubeProxyName(agent)
		}
	}
	return envs
}

func hostClusterContextName(agent *agentv1alpha1.PlatformAgent) string {
	if h := agent.Spec.Harness; h != nil && h.ProjectID != "" && h.Location != "" && h.ClusterName != "" && !harnessOnKind(h) {
		return fmt.Sprintf("gke_%s_%s_%s", h.ProjectID, h.Location, h.ClusterName)
	}
	return inClusterContextName
}

// kubeProxyHostClusterID is the gke_ ID of the cluster the install runs in, from the
// harness's project, location and cluster name, or "" when any is unset (kind, or an
// install that names none). kube-proxy checks in-cluster against the exclusions as it;
// with none, in-cluster is refused while any cluster is excluded.
func kubeProxyHostClusterID(agent *agentv1alpha1.PlatformAgent) string {
	harness := agent.Spec.Harness
	if harness == nil || harnessOnKind(harness) || harness.ProjectID == "" || harness.Location == "" || harness.ClusterName == "" {
		return ""
	}
	return gkeClusterIDPrefix + harness.ProjectID + gkeClusterIDSeparator + harness.Location + gkeClusterIDSeparator + harness.ClusterName
}

// kubeProxyKindHostClusterID is the gke_-shaped cluster ID kube-proxy aliases to
// its in-cluster API server on kind (harnessOnKind), where profile workers and
// session pods address the host cluster by (projectId, location, clusterName)
// and there is no GKE Container API to discover it from. Empty outside kind or
// when any component is unset.
func kubeProxyKindHostClusterID(agent *agentv1alpha1.PlatformAgent) string {
	harness := agent.Spec.Harness
	if harness == nil || !harnessOnKind(harness) || harness.ProjectID == "" || harness.Location == "" || harness.ClusterName == "" {
		return ""
	}
	return gkeClusterIDPrefix + harness.ProjectID + gkeClusterIDSeparator + harness.Location + gkeClusterIDSeparator + harness.ClusterName
}

// kubeProxyAllowedCaller is the TokenReview username kube-proxy admits for its
// own audience (CREDENTIAL_PROXY_ALLOWED_CALLERS): the shell sandbox's
// ServiceAccount.
func kubeProxyAllowedCaller(agent *agentv1alpha1.PlatformAgent) string {
	return fmt.Sprintf("system:serviceaccount:%s:%s", agent.Namespace, shellSandboxServiceAccountName(agent))
}

// buildKubeProxyDeployment is kube-proxy with no AgentProfile worker to gate:
// what an install without profiles renders.
func buildKubeProxyDeployment(agent *agentv1alpha1.PlatformAgent, otlpEndpoint string, otlpDisabled bool, tlsCertHash string) *appsv1.Deployment {
	return buildKubeProxyDeploymentForProfiles(agent, otlpEndpoint, otlpDisabled, tlsCertHash, credentialProxyProfileConfig{})
}

// buildKubeProxyDeploymentForProfiles is kube-proxy with the task credential
// gate's environment for gate (kubeProxyProfileEnv); the zero value renders
// none.
func buildKubeProxyDeploymentForProfiles(agent *agentv1alpha1.PlatformAgent, otlpEndpoint string, otlpDisabled bool, tlsCertHash string, gate credentialProxyProfileConfig) *appsv1.Deployment {
	return buildKubeProxyDeploymentWithGateEnv(agent, otlpEndpoint, otlpDisabled, tlsCertHash, kubeProxyProfileEnv(gate))
}

// buildKubeProxyDeploymentWithGateEnv is kube-proxy with gateEnv as its task
// credential gate's environment: what kubeProxyProfileEnv renders, or what a
// live Deployment carries when the profile configuration could not be read
// (kubeProxyGateEnvFor).
func buildKubeProxyDeploymentWithGateEnv(agent *agentv1alpha1.PlatformAgent, otlpEndpoint string, otlpDisabled bool, tlsCertHash string, gateEnv []corev1.EnvVar) *appsv1.Deployment {
	saName := agentServiceAccountName(agent)
	podLabels := commonLabels(agent)
	for k, v := range kubeProxySelector(agent) {
		podLabels[k] = v
	}

	var podAnnotations map[string]string
	if tlsCertHash != "" {
		podAnnotations = map[string]string{
			kubeProxyTLSHashAnnotation: tlsCertHash,
		}
	}
	if scopedSAPoolEnabled(agent) {
		if policyHash, err := getConfigMapHash(kubeProxyPolicyView(buildCredentialProxyPolicyConfigMap(agent))); err == nil && policyHash != "" {
			if podAnnotations == nil {
				podAnnotations = make(map[string]string)
			}
			podAnnotations["kubeagents.x-k8s.io/proxy-policy-hash"] = policyHash
		}
	}

	var affinity *corev1.Affinity
	var nodeSelector map[string]string
	var tolerations []corev1.Toleration
	if agent.Spec.Deployment != nil && agent.Spec.Deployment.Availability != nil {
		affinity = agent.Spec.Deployment.Availability.Affinity
		nodeSelector = agent.Spec.Deployment.Availability.NodeSelector
		tolerations = agent.Spec.Deployment.Availability.Tolerations
	}

	pullPolicy := corev1.PullAlways
	if agent.Spec.Deployment != nil && agent.Spec.Deployment.ImagePullPolicy != nil {
		pullPolicy = *agent.Spec.Deployment.ImagePullPolicy
	}

	allowedCallers := kubeProxyAllowedCaller(agent)
	envVars := []corev1.EnvVar{
		{Name: "KUBE_PROXY_LISTEN_ADDR", Value: fmt.Sprintf(":%d", kubeProxyPort)},
		{Name: kubeProxyMetricsPortEnv, Value: strconv.Itoa(int(kubeProxyMetricsPort))},
		{Name: "KUBE_PROXY_TLS_CERT_FILE", Value: kubeProxyTLSMountPath + "/tls.crt"},
		{Name: "KUBE_PROXY_TLS_KEY_FILE", Value: kubeProxyTLSMountPath + "/tls.key"},
		{Name: "KUBE_PROXY_MODE", Value: kubeProxyMode},
		{Name: "KUBE_PROXY_REDACT_SECRETS", Value: "true"},
		{Name: memlimit.GoMemLimitEnv, Value: kubeProxyGoMemLimit()},
		{Name: "CREDENTIAL_PROXY_AUDIENCE", Value: credentialProxyAudience},
		{Name: "CREDENTIAL_PROXY_ALLOWED_CALLERS", Value: allowedCallers},
		// The host API server by its full name. The proxy's own default is
		// kubernetes.default.svc, a 2-dot name that this pod's ndots:2 would
		// ask the upstream resolver for first (publicAPICallerPodNdots).
		{Name: "CREDENTIAL_PROXY_KUBE_API_SERVER", Value: inClusterAPIServer},
		{Name: "CREDENTIAL_PROXY_KUBE_CA_FILE", Value: kubeAPIAccessMountPath + "/ca.crt"},
		{Name: "CREDENTIAL_PROXY_KUBE_TOKEN_FILE", Value: kubeAPIAccessMountPath + "/token"},
		// The platform namespace: the agent's namespace, under the name the broker
		// reads it by. The task credential gate's log read rule reads it
		// (kube-proxy/taskgate, PlatformNamespaceEnv), so it renders with or
		// without the gate's own variables.
		{Name: kubeProxyPlatformNamespaceEnv, Value: agent.Namespace},
		// The tier permissions file: the gate holds a worker's requests to its
		// tier's rules there (#9367). A missing file narrows no tier.
		{Name: kubeProxyTierPermissionsFileEnv, Value: tierPermissionsFilePath()},
	}
	if a2aSessionClusterViewEnabled(agent) {
		envVars = append(envVars,
			corev1.EnvVar{Name: "CREDENTIAL_PROXY_SESSION_AUDIENCE", Value: credentialProxySessionAudience},
			corev1.EnvVar{Name: "CREDENTIAL_PROXY_SESSION_CALLERS", Value: a2aSessionBrokerCaller(agent)},
		)
	}
	envVars = append(envVars, gateEnv...)
	envVars = append(envVars, kubeProxyOTelEnvVars(agent, otlpEndpoint, otlpDisabled)...)
	// spec.scope.exclude.clusters: kube-proxy refuses every request to an excluded
	// cluster's API from the same scope.json the credential broker reads, and checks
	// in-cluster as the cluster the harness names (kubeProxyHostClusterID).
	envVars = append(envVars, corev1.EnvVar{Name: "KUBE_PROXY_SCOPE_FILE", Value: path.Join(brokerScopeDir, scopeFileName)})
	// The per-tier identity switch, only while it is active
	// (platformagent_tier_identity.go).
	envVars = append(envVars, tierIdentityEnv(agent)...)
	// And, while the switch is set, the resolved scope its own readiness
	// rounds read the clusters from (#9521), as the broker's probe does.
	envVars = append(envVars, tierIdentityScopeEnv(agent)...)
	// spec.hold: the same refusal from a file that changes without a roll.
	envVars = append(envVars, corev1.EnvVar{Name: kubeProxyHoldFileEnvVar, Value: holdFilePath()})
	if host := kubeProxyHostClusterID(agent); host != "" {
		envVars = append(envVars, corev1.EnvVar{Name: "KUBE_PROXY_EXCLUDE_HOST_CLUSTER_ID", Value: host})
	}
	kindHost := kubeProxyKindHostClusterID(agent)
	if kindHost != "" {
		envVars = append(envVars, corev1.EnvVar{Name: kubeProxyHostClusterIDEnv, Value: kindHost})
	}
	if universe := effectiveUniverseDomain(agent); isCustomUniverseDomain(universe) {
		envVars = append(envVars,
			corev1.EnvVar{Name: kubeProxyUniverseDomainEnv, Value: universe},
			corev1.EnvVar{Name: agentv1alpha1.GoogleCloudUniverseDomainEnv, Value: universe},
		)
	} else if kindHost != "" {
		// KUBE_PROXY_HOST_CLUSTER_ID starts with gke_, which makes kube-proxy
		// probe the GCE metadata server for its universe domain when unset.
		// Pinning the commercial default keeps startup offline on kind.
		envVars = append(envVars, corev1.EnvVar{Name: kubeProxyUniverseDomainEnv, Value: agentv1alpha1.DefaultUniverseDomain})
	}

	// The outbound proxy and its CA bundle (spec.proxy): kube-proxy calls the GKE
	// API, Google's token endpoints and the fleet control planes, all outside
	// the cluster. The built-in NO_PROXY keeps the local API server, the
	// metadata server and in-cluster Services off the proxy. The
	// bundle is read the way the A2A gateway reads it: Go trusts the mounted
	// directory beside the image's roots, which a cluster's DNS endpoint and
	// Google's APIs are verified against. A control plane reached by IP address
	// is verified against the cluster's own CA, bundle or not. Its
	// NetworkPolicy limits ingress only, so it takes no egress rule.
	envVars = append(envVars, proxyEnv(agent)...)
	envVars = append(envVars, outboundCAGoEnv(agent)...)

	volumeMounts := []corev1.VolumeMount{
		{Name: kubeProxyTLSVolumeName, MountPath: kubeProxyTLSMountPath, ReadOnly: true},
		{Name: kubeAPITokenVolumeName, MountPath: kubeAPIAccessMountPath, ReadOnly: true},
		scopeConfigMount(brokerScopeDir),
		holdMount(),
		profileIdentitiesMount(),
		tierPermissionsMount(),
	}

	volumes := []corev1.Volume{
		scopeConfigVolume(agent),
		holdVolume(agent),
		profileIdentitiesVolume(agent, kubeProxySecretDefaultMode),
		tierPermissionsVolumeSource(agent),
		{
			Name: kubeProxyTLSVolumeName,
			VolumeSource: corev1.VolumeSource{
				Secret: &corev1.SecretVolumeSource{
					SecretName:  kubeProxyTLSSecretName(agent),
					DefaultMode: ptr.To(kubeProxySecretDefaultMode),
				},
			},
		},
		{
			Name: kubeAPITokenVolumeName,
			VolumeSource: corev1.VolumeSource{
				Projected: &corev1.ProjectedVolumeSource{
					DefaultMode: ptr.To(kubeProxySecretDefaultMode),
					Sources: []corev1.VolumeProjection{
						{
							ServiceAccountToken: &corev1.ServiceAccountTokenProjection{
								ExpirationSeconds: ptr.To(kubeAPITokenExpirationSeconds),
								Path:              "token",
							},
						},
						{
							ConfigMap: &corev1.ConfigMapProjection{
								LocalObjectReference: corev1.LocalObjectReference{Name: kubeRootCAConfigMapName},
								Items:                []corev1.KeyToPath{{Key: "ca.crt", Path: "ca.crt"}},
							},
						},
					},
				},
			},
		},
	}

	if credentialProxyFederation(agent) != nil {
		envVars = append(envVars, buildCredentialProxyFederationEnv(agent)...)
		volumeMounts = append(volumeMounts,
			corev1.VolumeMount{Name: credentialProxyWIFTokenVolume, MountPath: credentialProxyWIFTokenPath, ReadOnly: true},
		)
		volumes = append(volumes, buildCredentialProxyFederationVolume(agent)...)
	}

	if scopedSAPoolEnabled(agent) {
		envVars = append(envVars,
			corev1.EnvVar{Name: "CREDENTIAL_PROXY_SCOPED_SA_POOL", Value: "1"},
			corev1.EnvVar{Name: "CREDENTIAL_PROXY_SCOPED_SA_POOL_FILE", Value: scopedSAPoolMountPath},
		)
		volumeMounts = append(volumeMounts, corev1.VolumeMount{
			Name:      "credential-proxy-policy",
			MountPath: scopedSAPoolMountPath,
			SubPath:   scopedSAPoolKey,
			ReadOnly:  true,
		})
		volumes = append(volumes, corev1.Volume{
			Name: "credential-proxy-policy",
			VolumeSource: corev1.VolumeSource{
				ConfigMap: &corev1.ConfigMapVolumeSource{
					LocalObjectReference: corev1.LocalObjectReference{
						Name: agent.Name + "-credential-proxy-policy",
					},
				},
			},
		})
	}

	container := corev1.Container{
		Name:            kubeProxyContainerName,
		Image:           resolveKubeProxyImage(),
		ImagePullPolicy: pullPolicy,
		Env:             envVars,
		Ports: []corev1.ContainerPort{
			{
				Name:          "https",
				ContainerPort: kubeProxyPort,
				Protocol:      corev1.ProtocolTCP,
			},
			{
				Name:          kubeProxyMetricsPortName,
				ContainerPort: kubeProxyMetricsPort,
				Protocol:      corev1.ProtocolTCP,
			},
		},
		ReadinessProbe: &corev1.Probe{
			ProbeHandler: corev1.ProbeHandler{
				HTTPGet: &corev1.HTTPGetAction{
					Path:   "/_kube_proxy/healthz",
					Port:   intstr.FromString("https"),
					Scheme: corev1.URISchemeHTTPS,
				},
			},
			InitialDelaySeconds: kubeProxyProbeInitialDelay,
			PeriodSeconds:       kubeProxyProbePeriod,
			TimeoutSeconds:      kubeProxyProbeTimeout,
			FailureThreshold:    kubeProxyProbeFailureThreshold,
		},
		Resources: corev1.ResourceRequirements{
			Requests: corev1.ResourceList{
				corev1.ResourceCPU:    resource.MustParse(kubeProxyCPURequest),
				corev1.ResourceMemory: resource.MustParse(kubeProxyMemoryRequest),
			},
			Limits: corev1.ResourceList{
				corev1.ResourceCPU:    resource.MustParse(kubeProxyCPULimit),
				corev1.ResourceMemory: resource.MustParse(kubeProxyMemoryLimit),
			},
		},
		VolumeMounts: append(append(volumeMounts, outboundCAMounts(agent)...), tierIdentityScopeMounts(agent)...),
		Lifecycle: &corev1.Lifecycle{
			PreStop: &corev1.LifecycleHandler{
				Sleep: &corev1.SleepAction{Seconds: kubeProxyPreStopSleepSeconds},
			},
		},
		SecurityContext: &corev1.SecurityContext{
			AllowPrivilegeEscalation: ptr.To(false),
			ReadOnlyRootFilesystem:   ptr.To(true),
			Capabilities:             &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}},
		},
	}

	dep := &appsv1.Deployment{
		TypeMeta:   metav1.TypeMeta{APIVersion: "apps/v1", Kind: "Deployment"},
		ObjectMeta: metav1.ObjectMeta{Name: kubeProxyName(agent), Namespace: agent.Namespace},
		Spec: appsv1.DeploymentSpec{
			Replicas: ptr.To(kubeProxyReplicas),
			Strategy: appsv1.DeploymentStrategy{
				Type: appsv1.RollingUpdateDeploymentStrategyType,
				RollingUpdate: &appsv1.RollingUpdateDeployment{
					MaxUnavailable: ptr.To(intstr.FromInt32(kubeProxyRolloutMaxUnavailable)),
					MaxSurge:       ptr.To(intstr.FromInt32(kubeProxyRolloutMaxSurge)),
				},
			},
			Selector: &metav1.LabelSelector{MatchLabels: kubeProxySelector(agent)},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{
					Labels:      podLabels,
					Annotations: podAnnotations,
				},
				Spec: corev1.PodSpec{
					// ndots:2, see publicAPICallerPodNdots.
					DNSConfig:                    publicAPICallerPodDNSConfig(),
					ServiceAccountName:           saName,
					AutomountServiceAccountToken: ptr.To(false),
					SecurityContext: &corev1.PodSecurityContext{
						FSGroup:        ptr.To(agentFSGroup),
						RunAsUser:      ptr.To(sandboxUID),
						RunAsNonRoot:   ptr.To(true),
						SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
					},
					ImagePullSecrets: resolveImagePullSecrets(agent.Spec.Deployment),
					Affinity:         affinity,
					NodeSelector:     nodeSelector,
					Tolerations:      tolerations,
					TopologySpreadConstraints: []corev1.TopologySpreadConstraint{{
						MaxSkew:           kubeProxySpreadMaxSkew,
						TopologyKey:       kubeProxySpreadTopologyKey,
						WhenUnsatisfiable: corev1.ScheduleAnyway,
						LabelSelector:     &metav1.LabelSelector{MatchLabels: kubeProxySelector(agent)},
						MatchLabelKeys:    []string{kubeProxySpreadMatchLabelKey},
					}},
					Containers: []corev1.Container{container},
					Volumes:    append(append(volumes, outboundCAVolumes(agent)...), tierIdentityScopeVolumes(agent)...),
				},
			},
		},
	}
	withCommonLabels(dep, agent)
	dep.Labels["app"] = kubeProxyName(agent)
	return dep
}

// buildKubeProxyPDB renders the proxy's PodDisruptionBudget with the
// Deployment's name and selector, so the budget cannot select another
// workload's pods. AlwaysAllow lets a Running but NotReady replica be evicted,
// so a broken rollout does not hold a node drain.
func buildKubeProxyPDB(agent *agentv1alpha1.PlatformAgent) *policyv1.PodDisruptionBudget {
	pdb := &policyv1.PodDisruptionBudget{
		TypeMeta:   metav1.TypeMeta{APIVersion: "policy/v1", Kind: "PodDisruptionBudget"},
		ObjectMeta: metav1.ObjectMeta{Name: kubeProxyName(agent), Namespace: agent.Namespace},
		Spec: policyv1.PodDisruptionBudgetSpec{
			MaxUnavailable:             ptr.To(intstr.FromInt32(kubeProxyPDBMaxUnavailable)),
			Selector:                   &metav1.LabelSelector{MatchLabels: kubeProxySelector(agent)},
			UnhealthyPodEvictionPolicy: ptr.To(policyv1.AlwaysAllow),
		},
	}
	withCommonLabels(pdb, agent)
	return pdb
}

func buildKubeProxyNetworkPolicy(agent *agentv1alpha1.PlatformAgent) *networkingv1.NetworkPolicy {
	tcp := corev1.ProtocolTCP
	callers := []networkingv1.NetworkPolicyPeer{
		{PodSelector: &metav1.LabelSelector{MatchLabels: shellSandboxSelector(agent)}},
	}
	if a2aSessionClusterViewEnabled(agent) {
		callers = append(callers, networkingv1.NetworkPolicyPeer{
			PodSelector: &metav1.LabelSelector{MatchLabels: a2aSessionPodSelector()},
		})
	}
	np := &networkingv1.NetworkPolicy{
		TypeMeta:   metav1.TypeMeta{APIVersion: "networking.k8s.io/v1", Kind: "NetworkPolicy"},
		ObjectMeta: metav1.ObjectMeta{Name: kubeProxyName(agent), Namespace: agent.Namespace},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{MatchLabels: kubeProxySelector(agent)},
			PolicyTypes: []networkingv1.PolicyType{networkingv1.PolicyTypeIngress},
			Ingress: []networkingv1.NetworkPolicyIngressRule{
				{
					From: callers,
					Ports: []networkingv1.NetworkPolicyPort{{
						Protocol: &tcp,
						Port:     ptr.To(intstr.FromInt32(kubeProxyPort)),
					}},
				},
				{
					From: []networkingv1.NetworkPolicyPeer{{
						NamespaceSelector: &metav1.LabelSelector{
							MatchLabels: map[string]string{labelMetadataName: gmpNamespace},
						},
					}},
					Ports: []networkingv1.NetworkPolicyPort{tcpPort(kubeProxyMetricsPort)},
				},
			},
		},
	}
	withCommonLabels(np, agent)
	return np
}

// kubeProxyNetworkPolicyWithOperatorPeer is kube-proxy's policy as
// buildKubeProxyNetworkPolicy renders it, plus the operator-peer rule on the
// metrics port, so the operator can read each replica's loaded profile map
// generation (kubeagents_kube_proxy_profile_gate_info) from its pod IP, as it
// already reads the broker's. The rule goes last: withKubeProxyProfilePeer
// widens rule 0, the proxy port, and nothing may widen this one.
func kubeProxyNetworkPolicyWithOperatorPeer(agent *agentv1alpha1.PlatformAgent, operatorNamespace string) *networkingv1.NetworkPolicy {
	np := buildKubeProxyNetworkPolicy(agent)
	if rule, ok := operatorMetricsIngressRule(operatorNamespace, kubeProxyMetricsPort); ok {
		np.Spec.Ingress = append(np.Spec.Ingress, rule)
	}
	return np
}

func generateKubeProxyTLSBundle(serviceName, namespace string) (caPEM, certPEM, keyPEM []byte, err error) {
	now := time.Now().Add(-kubeProxyTLSClockSkew)
	notAfter := now.Add(kubeProxyTLSValidity)

	caKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, nil, nil, err
	}
	caTemplate := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: serviceName + "-ca"},
		NotBefore:             now,
		NotAfter:              notAfter,
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageCRLSign | x509.KeyUsageDigitalSignature,
		BasicConstraintsValid: true,
		IsCA:                  true,
	}
	caDER, err := x509.CreateCertificate(rand.Reader, caTemplate, caTemplate, &caKey.PublicKey, caKey)
	if err != nil {
		return nil, nil, nil, err
	}
	caCert, err := x509.ParseCertificate(caDER)
	if err != nil {
		return nil, nil, nil, err
	}

	srvKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, nil, nil, err
	}
	dnsNames := []string{
		serviceName,
		fmt.Sprintf("%s.%s", serviceName, namespace),
		fmt.Sprintf("%s.%s.svc", serviceName, namespace),
		fmt.Sprintf("%s.%s.svc.cluster.local", serviceName, namespace),
	}
	srvTemplate := &x509.Certificate{
		SerialNumber: big.NewInt(2),
		Subject:      pkix.Name{CommonName: serviceName},
		NotBefore:    now,
		NotAfter:     notAfter,
		KeyUsage:     x509.KeyUsageDigitalSignature | x509.KeyUsageKeyEncipherment,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		DNSNames:     dnsNames,
	}
	srvDER, err := x509.CreateCertificate(rand.Reader, srvTemplate, caCert, &srvKey.PublicKey, caKey)
	if err != nil {
		return nil, nil, nil, err
	}
	srvKeyDER, err := x509.MarshalECPrivateKey(srvKey)
	if err != nil {
		return nil, nil, nil, err
	}

	caPEM = pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: caDER})
	certPEM = pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: srvDER})
	keyPEM = pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: srvKeyDER})
	return caPEM, certPEM, keyPEM, nil
}

func kubeProxyTLSSecretHash(data map[string][]byte) string {
	sum := sha256.New()
	sum.Write(data["ca.crt"])
	sum.Write([]byte{0})
	sum.Write(data["tls.crt"])
	sum.Write([]byte{0})
	sum.Write(data["tls.key"])
	return hex.EncodeToString(sum.Sum(nil))
}

func (r *PlatformAgentReconciler) ensureKubeProxyTLSSecret(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (string, error) {
	secretName := kubeProxyTLSSecretName(agent)
	existing := &corev1.Secret{}
	err := r.a2aReader().Get(ctx, client.ObjectKey{Name: secretName, Namespace: agent.Namespace}, existing)
	if err == nil {
		if !metav1.IsControlledBy(existing, agent) {
			return "", fmt.Errorf("kube-proxy TLS Secret %s/%s already exists and is not owned by PlatformAgent %s", agent.Namespace, secretName, agent.Name)
		}
		if len(existing.Data["ca.crt"]) > 0 && len(existing.Data["tls.crt"]) > 0 && len(existing.Data["tls.key"]) > 0 {
			if err := r.ensureKubeProxyCABundle(ctx, agent, existing.Data["ca.crt"]); err != nil {
				return "", err
			}
			return kubeProxyTLSSecretHash(existing.Data), nil
		}
	} else if !errors.IsNotFound(err) {
		return "", fmt.Errorf("failed to get kube-proxy TLS Secret %s/%s: %w", agent.Namespace, secretName, err)
	}

	caPEM, certPEM, keyPEM, genErr := generateKubeProxyTLSBundle(kubeProxyName(agent), agent.Namespace)
	if genErr != nil {
		return "", fmt.Errorf("failed to generate kube-proxy TLS bundle: %w", genErr)
	}

	bundleData := map[string][]byte{
		"ca.crt":  caPEM,
		"tls.crt": certPEM,
		"tls.key": keyPEM,
	}
	bundleHash := kubeProxyTLSSecretHash(bundleData)

	if errors.IsNotFound(err) {
		secret := &corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{
				Name:      secretName,
				Namespace: agent.Namespace,
				Labels:    commonLabels(agent),
			},
			Type: corev1.SecretTypeOpaque,
			Data: bundleData,
		}
		if err := ctrl.SetControllerReference(agent, secret, r.Scheme); err != nil {
			return "", err
		}
		if err := r.Create(ctx, secret); err != nil {
			return "", err
		}
		return bundleHash, r.ensureKubeProxyCABundle(ctx, agent, caPEM)
	}

	existing.Data = bundleData
	if err := r.Update(ctx, existing); err != nil {
		return "", err
	}
	return bundleHash, r.ensureKubeProxyCABundle(ctx, agent, caPEM)
}

func (r *PlatformAgentReconciler) ensureKubeProxyCABundle(ctx context.Context, agent *agentv1alpha1.PlatformAgent, caPEM []byte) error {
	bundle := &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      kubeProxyCABundleName(agent),
			Namespace: agent.Namespace,
			Labels:    commonLabels(agent),
		},
		Data: map[string]string{"ca.crt": string(caPEM)},
	}
	if err := ctrl.SetControllerReference(agent, bundle, r.Scheme); err != nil {
		return err
	}
	if err := r.applyManaged(ctx, agent, bundle); err != nil {
		return fmt.Errorf("failed to apply kube-proxy CA bundle ConfigMap: %w", err)
	}
	return nil
}

// kubeProxyPodReadName names kube-proxy's pod-read Role and RoleBinding:
// <agent>-kube-proxy-pod-read.
func kubeProxyPodReadName(agent *agentv1alpha1.PlatformAgent) string {
	return kubeProxyName(agent) + "-pod-read"
}

// buildKubeProxyPodReadRole lets kube-proxy read one pod at a time in the
// agent's namespace, to hold each request to the pod its token was issued to:
// the TokenReview names the pod, the pod's addresses come from this read, and
// the request's peer has to be one of them (podBinder in
// k8s-api-proxy/pkg/tokenreview/podbinding.go).
//
// `get` on pods, namespaced, in the agent's namespace, where the <agent>-shell
// pod and, under the session pods' cluster view, the A2A session pods run (the
// callers buildKubeProxyNetworkPolicy admits, both by pod selector in this
// namespace, and the only ServiceAccounts CREDENTIAL_PROXY_ALLOWED_CALLERS and
// CREDENTIAL_PROXY_SESSION_CALLERS name). AgentProfile workers present tokens
// from the profile namespace, which gets the same Role
// (buildKubeProxyProfilePodReadRole). resourceNames can't narrow it, because
// the pods it reads are named at runtime.
//
// A backstop, not a narrowing: kube-proxy runs as agentServiceAccountName,
// which the minimal audit ClusterRole (buildMinimalPlatformRoleWithSecrets)
// already grants get, list and watch on pods cluster-wide. This Role is what
// the check needs on its own terms, so it keeps working if that cluster-wide
// grant is ever narrowed or moved off kube-proxy's ServiceAccount.
//
// A chart rollback does not remove this Role or its binding: the operator
// renders them, not the chart, and an older operator does not know them. They
// stay, owned by the PlatformAgent, until it is deleted; they grant nothing
// beyond the minimal ClusterRole's pod read.
func buildKubeProxyPodReadRole(agent *agentv1alpha1.PlatformAgent) *rbacv1.Role {
	role := &rbacv1.Role{
		TypeMeta:   metav1.TypeMeta{APIVersion: "rbac.authorization.k8s.io/v1", Kind: "Role"},
		ObjectMeta: metav1.ObjectMeta{Name: kubeProxyPodReadName(agent), Namespace: agent.Namespace},
		Rules: []rbacv1.PolicyRule{{
			APIGroups: []string{""},
			Resources: []string{"pods"},
			Verbs:     []string{"get"},
		}},
	}
	withCommonLabels(role, agent)
	return role
}

// buildKubeProxyPodReadRoleBinding binds that Role to kube-proxy's
// ServiceAccount.
func buildKubeProxyPodReadRoleBinding(agent *agentv1alpha1.PlatformAgent) *rbacv1.RoleBinding {
	binding := &rbacv1.RoleBinding{
		TypeMeta:   metav1.TypeMeta{APIVersion: "rbac.authorization.k8s.io/v1", Kind: "RoleBinding"},
		ObjectMeta: metav1.ObjectMeta{Name: kubeProxyPodReadName(agent), Namespace: agent.Namespace},
		RoleRef:    rbacv1.RoleRef{APIGroup: "rbac.authorization.k8s.io", Kind: "Role", Name: kubeProxyPodReadName(agent)},
		Subjects:   []rbacv1.Subject{{Kind: "ServiceAccount", Name: agentServiceAccountName(agent), Namespace: agent.Namespace}},
	}
	withCommonLabels(binding, agent)
	return binding
}

// reconcileKubeProxy applies kube-proxy. profileRead is the reading the
// credential broker's profile role renders from in the same pass
// (credentialProxyProfileConfigFor); kube-proxy's task credential gate and its
// profile peer render from it too (kube_proxy_profiles.go), and from nothing
// on an install without profiles. Its objects in the profile namespace are
// reconciled last, from the same reading (reconcileKubeProxyProfileObjects),
// so they are in step on every pass kube-proxy is; a failure there is the
// profile namespace's and is not returned. It returns what it rendered for
// profiles.
func (r *PlatformAgentReconciler) reconcileKubeProxy(ctx context.Context, agent *agentv1alpha1.PlatformAgent, otlpEndpoint string, otlpDisabled bool, profileRead credentialProxyProfileRead) (kubeProxyProfileState, error) {
	none := kubeProxyProfileState{}
	tlsHash, err := r.ensureKubeProxyTLSSecret(ctx, agent)
	if err != nil {
		return none, err
	}
	gate, gateEnv, err := r.kubeProxyGateEnvFor(ctx, agent, profileRead)
	if err != nil {
		return none, err
	}
	// One reading of the profile fence a pass, and none on an install that
	// renders no gate: the peer here and the profile namespace's objects
	// below both wait on it. The A2A stack applies the fence later in a
	// pass, so both follow a new fence by one pass.
	admitProfiles := len(gateEnv) > 0 && r.kubeProxyProfilePeerFenced(ctx, agent)
	state := kubeProxyProfileState{gate: gate, read: profileRead.err == nil, fenced: admitProfiles}

	objs := []client.Object{
		// Before the Deployment: its pods refuse every pod-token request
		// they can't match to its pod, which needs this read.
		buildKubeProxyPodReadRole(agent),
		buildKubeProxyPodReadRoleBinding(agent),
		buildKubeProxyService(agent),
		buildKubeProxyDeploymentWithGateEnv(agent, otlpEndpoint, otlpDisabled, tlsHash, gateEnv),
		buildKubeProxyPDB(agent),
		withKubeProxyProfilePeer(kubeProxyNetworkPolicyWithOperatorPeer(agent, r.OperatorNamespace), agent, admitProfiles),
	}
	for _, obj := range objs {
		if err := ctrl.SetControllerReference(agent, obj, r.Scheme); err != nil {
			return none, fmt.Errorf("failed to set controller reference on kube-proxy %T %s/%s: %w", obj, obj.GetNamespace(), obj.GetName(), err)
		}
		if pdb, isPDB := obj.(*policyv1.PodDisruptionBudget); isPDB {
			if err := r.clearForeignPDBBudgetField(ctx, pdb); err != nil {
				return none, err
			}
		}
		if err := r.applyManaged(ctx, agent, obj); err != nil {
			return none, fmt.Errorf("failed to apply kube-proxy %T %s/%s: %w", obj, obj.GetNamespace(), obj.GetName(), err)
		}
	}
	state.objects = r.reconcileKubeProxyProfileObjects(ctx, agent, state)
	// Read back only where the answer is used: with a gate, behind the
	// fence, with the profile namespace's objects applied.
	state.rolledOut = state.gate.enabled() && state.fenced && state.objects && r.kubeProxyGateRolledOut(ctx, agent)
	// And every replica holds the map the pass wrote, by its own report or,
	// where it can't report, by the rollout (kubeProxyHoldsProfileMap): a
	// replica on an older map would refuse a newly bound profile's worker.
	if state.rolledOut && state.read {
		held, err := r.kubeProxyHoldsProfileMap(ctx, agent, profileRead, time.Now())
		if err != nil {
			logf.FromContext(ctx).Info("kube-proxy's loaded profile map could not be read; the workers' kube-proxy route is kept as it is",
				"name", agent.Name, "namespace", agent.Namespace, "error", err.Error())
		} else {
			state.mapHeld = &held
		}
		state.rolledOut = err == nil && held.holds
	}
	return state, nil
}
