package controller

import (
	"reflect"
	"testing"

	networkingv1 "k8s.io/api/networking/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// webConsoleBusRules are the bus NetworkPolicy's ingress rules that name the
// web console pod.
func webConsoleBusRules(np *networkingv1.NetworkPolicy) []networkingv1.NetworkPolicyIngressRule {
	var out []networkingv1.NetworkPolicyIngressRule
	for _, rule := range np.Spec.Ingress {
		for _, p := range rule.From {
			if p.PodSelector != nil && p.PodSelector.MatchLabels["app.kubernetes.io/name"] == webConsolePodName {
				out = append(out, rule)
				break
			}
		}
	}
	return out
}

// #9346: with spec.integration.console.webConsoleBus set, the bus
// NetworkPolicy admits the web console pod of that release, and nothing
// else, to the client port alone, in the agent's namespace. Unset, the
// policy is exactly what it was, so an install without the switch keeps
// today's NetworkPolicy byte for byte.
func TestTheWebConsoleReachesTheBusOnlyWithItsSwitchOn(t *testing.T) {
	off := a2aTestAgent()
	before := buildA2ANATSNetworkPolicy(off)
	if rules := webConsoleBusRules(before); len(rules) != 0 {
		t.Fatalf("with the switch off the bus admits the web console: %+v", rules)
	}
	withConsoleOnly := a2aTestAgent()
	withConsoleOnly.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{Console: &agentv1alpha1.ConsoleIntegrationSpec{}}
	if got := buildA2ANATSNetworkPolicy(withConsoleOnly); !reflect.DeepEqual(got, before) {
		t.Fatalf("a console block without webConsoleBus changed the policy")
	}

	on := a2aTestAgent()
	on.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{Console: &agentv1alpha1.ConsoleIntegrationSpec{
		WebConsoleBus: &agentv1alpha1.WebConsoleBusSpec{Instance: "kube-agents"},
	}}
	after := buildA2ANATSNetworkPolicy(on)
	rules := webConsoleBusRules(after)
	if len(rules) != 1 {
		t.Fatalf("rules naming the web console = %d, want 1", len(rules))
	}
	rule := rules[0]
	if len(rule.Ports) != 1 || rule.Ports[0].Port == nil || rule.Ports[0].Port.IntVal != a2aNATSClientPort {
		t.Fatalf("ports = %+v, want the client port %d alone", rule.Ports, a2aNATSClientPort)
	}
	if len(rule.From) != 1 {
		t.Fatalf("peers = %+v, want the web console alone", rule.From)
	}
	peer := rule.From[0]
	want := map[string]string{"app.kubernetes.io/name": "web-console", "app.kubernetes.io/instance": "kube-agents"}
	if peer.NamespaceSelector != nil || peer.IPBlock != nil || !reflect.DeepEqual(peer.PodSelector.MatchLabels, want) || len(peer.PodSelector.MatchExpressions) != 0 {
		t.Fatalf("peer = %+v, want exactly %v in the agent's namespace", peer, want)
	}
	// Every other rule is unchanged.
	if len(after.Spec.Ingress) != len(before.Spec.Ingress)+1 || !reflect.DeepEqual(after.Spec.Ingress[:len(before.Spec.Ingress)], before.Spec.Ingress) {
		t.Fatalf("the switch changed rules other than its own")
	}
}
