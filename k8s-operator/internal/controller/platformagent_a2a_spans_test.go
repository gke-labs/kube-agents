package controller

import (
	"context"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func spanTestAgent(endpoint string) *agentv1alpha1.PlatformAgent {
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "pa", Namespace: "kubeagents-system"}}
	if endpoint != "" {
		agent.Spec.Telemetry = &agentv1alpha1.TelemetrySpec{OTLPEndpoint: endpoint}
	}
	return agent
}

func envMap(env []corev1.EnvVar) map[string]string {
	m := map[string]string{}
	for _, e := range env {
		m[e.Name] = e.Value
	}
	return m
}

func TestA2ASpanExportEnvNamesTheCollectorOrTurnsExportOff(t *testing.T) {
	agent := spanTestAgent("")
	on := envMap(a2aSpanExportEnv(agent, a2aGatewaySpanServiceSuffix, a2aSpanCollector{endpoint: "http://otel.obs.svc:4318"}))
	want := map[string]string{
		"OTEL_SERVICE_NAME":           "pa-a2a-gateway",
		"OTEL_EXPORTER_OTLP_ENDPOINT": "http://otel.obs.svc:4318",
		"OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
	}
	if len(on) != len(want) {
		t.Fatalf("export on: env %v, want %v", on, want)
	}
	for k, v := range want {
		if on[k] != v {
			t.Errorf("export on: %s = %q, want %q", k, on[k], v)
		}
	}

	off := envMap(a2aSpanExportEnv(agent, a2aDispatcherSpanServiceSuffix, a2aSpanCollector{disabled: true}))
	if off["OTEL_SDK_DISABLED"] != "true" || off["OTEL_SERVICE_NAME"] != "pa-a2a-dispatcher" {
		t.Errorf("export off: env %v, want OTEL_SDK_DISABLED=true and the dispatcher's service name", off)
	}
	if _, ok := off["OTEL_EXPORTER_OTLP_ENDPOINT"]; ok {
		t.Errorf("export off: env %v names an endpoint", off)
	}
}

func TestResolveA2ASpanCollectorTakesTheAgentsLadder(t *testing.T) {
	r := &PlatformAgentReconciler{}
	c := r.resolveA2ASpanCollector(context.Background(), spanTestAgent("http://otel-collector.observability.svc.cluster.local:4318"))
	if c.disabled || c.namespace != "observability" || c.endpoint != "http://otel-collector.observability.svc.cluster.local:4318" {
		t.Errorf("in-cluster collector: got %+v, want export on to namespace observability", c)
	}
	c = r.resolveA2ASpanCollector(context.Background(), spanTestAgent("https://otlp.vendor.example.com"))
	if c.disabled || c.namespace != "" {
		t.Errorf("collector outside the cluster: got %+v, want export on with no namespace to name", c)
	}
}

func TestTheGatewayEgressPolicyReachesTheSpanCollectorAlone(t *testing.T) {
	agent := spanTestAgent("")
	without := buildA2AGatewayEgressPolicy(agent, nil, nil)
	with := buildA2AGatewayEgressPolicyWithCollector(agent, nil, nil, "observability")
	if got, want := len(with.Spec.Egress), len(without.Spec.Egress)+1; got != want {
		t.Fatalf("with a collector: %d rules, want %d (one more than without)", got, want)
	}
	var found int
	for _, rule := range with.Spec.Egress {
		for _, peer := range rule.To {
			if peer.NamespaceSelector == nil || peer.NamespaceSelector.MatchLabels["kubernetes.io/metadata.name"] != "observability" {
				continue
			}
			found++
			if len(rule.Ports) != 1 || rule.Ports[0].Port == nil || rule.Ports[0].Port.IntValue() != a2aSpanCollectorPort {
				t.Errorf("the collector rule's ports are %v, want TCP %d alone", rule.Ports, a2aSpanCollectorPort)
			}
			if peer.PodSelector != nil || peer.IPBlock != nil {
				t.Errorf("the collector rule's peer is %+v, want the namespace alone", peer)
			}
		}
	}
	if found != 1 {
		t.Errorf("the policy has %d rules to the collector's namespace, want 1", found)
	}
	if rule := otlpSpanEgressRule(""); rule != nil {
		t.Errorf("no collector namespace: got rule %+v, want none", rule)
	}
}

func TestWithA2ASpanExportEnvTouchesTheNamedContainerAlone(t *testing.T) {
	spec := corev1.PodSpec{Containers: []corev1.Container{{Name: "gateway"}, {Name: "sidecar"}}}
	withA2ASpanExportEnv(&spec, "gateway", []corev1.EnvVar{{Name: "OTEL_SERVICE_NAME", Value: "x"}})
	if len(spec.Containers[0].Env) != 1 || len(spec.Containers[1].Env) != 0 {
		t.Errorf("env landed as %v / %v, want on the gateway container alone", spec.Containers[0].Env, spec.Containers[1].Env)
	}
}
