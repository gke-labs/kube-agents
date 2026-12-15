package controller

import (
	"context"

	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Task spans from the A2A gateway and the profile dispatcher
// (docs/designs/profile-pod-telemetry.md, "Task spans"). Both export over
// OTLP/HTTP to the collector resolveOTLPEndpoint settles on, the same one the
// agent's own pod exports to, and only these two: no span leaves a profile
// worker. The gateway's egress policy is default-deny, so it gets one rule to
// the collector (otlpSpanEgressRule); the dispatcher's egress is not fenced.

const (
	// a2aSpanCollectorPort is the collector's OTLP/HTTP port: the only
	// protocol the exporters are given (a2aSpanExportEnv), so the gateway's
	// rule names it alone.
	a2aSpanCollectorPort = 4318
	// a2aSpanExportProtocol is the OTLP protocol the two exporters use, the
	// one otelTelemetryEnvVars sets for the agent.
	a2aSpanExportProtocol = "http/protobuf"
	// a2aGatewaySpanServiceSuffix and a2aDispatcherSpanServiceSuffix name the
	// two services their spans are recorded under.
	a2aGatewaySpanServiceSuffix    = "-a2a-gateway"
	a2aDispatcherSpanServiceSuffix = "-a2a-dispatcher"
)

// a2aSpanCollector is where this pass's spans go: the endpoint
// resolveOTLPEndpoint resolved (cached, so a second read in one pass costs no
// API call), whether export is off because the cluster has no collector, and
// the collector's in-cluster namespace, empty for an endpoint outside the
// cluster or with export off.
type a2aSpanCollector struct {
	endpoint  string
	disabled  bool
	namespace string
}

func (r *PlatformAgentReconciler) resolveA2ASpanCollector(ctx context.Context, agent *agentv1alpha1.PlatformAgent) a2aSpanCollector {
	endpoint, source := r.resolveOTLPEndpoint(ctx, agent)
	c := a2aSpanCollector{endpoint: endpoint, disabled: source == otlpSourceNone}
	if c.endpoint == "" {
		c.endpoint = managedOTelEndpoint
	}
	if !c.disabled {
		c.namespace = otlpCollectorNamespace(c.endpoint)
	}
	return c
}

// a2aSpanExportEnv is the export configuration of one of the two span
// sources: the service name always, and either the endpoint and protocol or
// OTEL_SDK_DISABLED, which the binaries read as "no exporter".
func a2aSpanExportEnv(agent *agentv1alpha1.PlatformAgent, serviceSuffix string, c a2aSpanCollector) []corev1.EnvVar {
	env := []corev1.EnvVar{{Name: "OTEL_SERVICE_NAME", Value: agent.Name + serviceSuffix}}
	if c.disabled {
		return append(env, corev1.EnvVar{Name: "OTEL_SDK_DISABLED", Value: "true"})
	}
	return append(env,
		corev1.EnvVar{Name: "OTEL_EXPORTER_OTLP_ENDPOINT", Value: c.endpoint},
		corev1.EnvVar{Name: "OTEL_EXPORTER_OTLP_PROTOCOL", Value: a2aSpanExportProtocol},
	)
}

// withA2ASpanExportEnv appends the export configuration to the named
// container of a pod spec.
func withA2ASpanExportEnv(spec *corev1.PodSpec, container string, env []corev1.EnvVar) {
	for i := range spec.Containers {
		if spec.Containers[i].Name == container {
			spec.Containers[i].Env = append(spec.Containers[i].Env, env...)
			return
		}
	}
}

// otlpSpanEgressRule is the gateway egress policy's rule to the collector:
// TCP 4318 to the pods of the collector's namespace. Nil when the collector
// has no in-cluster namespace to name (export off, or an endpoint outside the
// cluster), so the policy gains nothing there.
func otlpSpanEgressRule(collectorNamespace string) *networkingv1.NetworkPolicyEgressRule {
	if collectorNamespace == "" {
		return nil
	}
	return &networkingv1.NetworkPolicyEgressRule{
		Ports: []networkingv1.NetworkPolicyPort{tcpPort(a2aSpanCollectorPort)},
		To: []networkingv1.NetworkPolicyPeer{{
			NamespaceSelector: &metav1.LabelSelector{
				MatchLabels: map[string]string{labelMetadataName: collectorNamespace},
			},
		}},
	}
}
