package controller

import (
	"context"
	"fmt"
	"github.com/go-logr/logr"

	networkingv1 "k8s.io/api/networking/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	ctrl "sigs.k8s.io/controller-runtime"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The A2A gateway's egress policy (#6553).
//
// Every other policy selecting the gateway pod is ingress-only (the gateway's
// own fence and the doors' copies, buildA2AGatewayNetworkPolicy), so until
// this one its outbound traffic was whatever the pod network allowed. This
// policy is default-deny egress with an allowlist of what the gateway calls:
//
//   - cluster DNS (clusterDNSPeers, port 53);
//   - the NATS bus's pods, on the client port;
//   - the credential broker's pods, on its port: the Google Chat adapter's
//     relay and the report reader both go through it;
//   - the Kubernetes API server, for the session spawner, the replica lease
//     and the ConfigMaps the gateway reads and records into, together with the
//     install's custom egress CIDRs (AnnotationCustomEgressCIDRs), on the same
//     ports, as the agent gateway's policy takes them: the documented place
//     for a private endpoint (a Private Service Connect address, say) that an
//     install's pods reach in place of a public one;
//   - on an install whose memory provider is Hindsight-backed, hindsight-api's
//     pods on its port: the gateway recalls and retains per-user memory for the
//     session route there (#6538), the same edge the curator's policy has
//     (hindsightEgressRule), and the one hindsight-api's ingress already admits;
//   - TCP 443 outside the private, link-local and shared ranges, for the chat
//     platforms the gateway dials directly (Slack, Discord) and the A2A door's
//     token check. A NetworkPolicy cannot name a host, so the platforms are an
//     address range, the same one the agent gateway's policy uses
//     (publicHTTPSEgressRule);
//   - the OpenTelemetry collector, on OTLP/HTTP, for the gateway's task spans:
//     the namespace of the collector resolveOTLPEndpoint settled on
//     (otlpSpanEgressRule), and nothing when export is off or the collector
//     is outside the cluster.
//
// Egress only. The ingress fences stay as they are, and a policy with Egress
// alone in its PolicyTypes leaves ingress to them.
//
// It renders and goes with the gateway's own fence: applied where that fence
// is (reconcileA2ANetworkFences, and reconcileA2A on the first render), so
// the Deployment never runs without it, and removed with it when the gateway
// is held for the callout (removeA2AGatewayFence). Like that fence, it does
// not follow spec.networkPolicy.enabled: the flag withholds the agent
// gateway's policy, not the A2A stack's.
//
// Its addresses are the reconcile's: the DNS ladder ungated, as the session
// fence resolves it (a2aSessionDNSClusterIPs), and the API server's targets
// (apiServerEgressTargets, with the custom egress CIDRs), with the same
// defaults the scope publisher's policy falls back to.

// a2aGatewayEgressComponent labels the policy among the A2A objects.
const a2aGatewayEgressComponent = "gateway-egress"

// a2aGatewayEgressName is the gateway egress policy's name.
func a2aGatewayEgressName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-gateway-egress"
}

// publicHTTPSEgressRule is TCP 443 to every address outside the private,
// link-local and shared ranges, IPv4 and IPv6: the external HTTPS rule of the
// agent gateway's policy (buildNetworkPolicy) and of the A2A gateway's
// (buildA2AGatewayEgressPolicy). One copy, so the two cannot drift apart.
func publicHTTPSEgressRule() networkingv1.NetworkPolicyEgressRule {
	return networkingv1.NetworkPolicyEgressRule{
		Ports: []networkingv1.NetworkPolicyPort{tcpPort(apiServerHTTPSPort)},
		To: []networkingv1.NetworkPolicyPeer{
			{
				IPBlock: &networkingv1.IPBlock{
					CIDR:   "0.0.0.0/0",
					Except: []string{"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16"},
				},
			},
			{
				IPBlock: &networkingv1.IPBlock{
					CIDR:   "::/0",
					Except: []string{"fc00::/7", "fe80::/10", "ff00::/8"},
				},
			},
		},
	}
}

// hindsightEgressRule is TCP 8888 to hindsight-api's pods in the agent's
// namespace: the curator's edge (buildA2ACuratorEgressPolicy) and, on a
// Hindsight install, the gateway's. One copy, so the two cannot drift apart.
func hindsightEgressRule(agent *agentv1alpha1.PlatformAgent) networkingv1.NetworkPolicyEgressRule {
	return networkingv1.NetworkPolicyEgressRule{
		Ports: []networkingv1.NetworkPolicyPort{tcpPort(a2aCuratorHindsightPort)},
		To: []networkingv1.NetworkPolicyPeer{
			namespacedPodPeer(agent.Namespace, map[string]string{
				"app.kubernetes.io/name":      "hindsight",
				"app.kubernetes.io/component": "api",
			}),
		},
	}
}

// buildA2AGatewayEgressPolicy is buildA2AGatewayEgressPolicyWithCollector with
// no collector: the policy without the span rule.
func buildA2AGatewayEgressPolicy(agent *agentv1alpha1.PlatformAgent, apiCIDRs, dnsIPs []string) *networkingv1.NetworkPolicy {
	return buildA2AGatewayEgressPolicyWithCollector(agent, apiCIDRs, dnsIPs, "")
}

// buildA2AGatewayEgressPolicyWithCollector renders the gateway's egress policy
// for the API server targets and cluster DNS addresses the reconcile resolved
// (with none, the defaults the other policies fall back to), and the span
// rule to collectorNamespace when it is not empty.
func buildA2AGatewayEgressPolicyWithCollector(agent *agentv1alpha1.PlatformAgent, apiCIDRs, dnsIPs []string, collectorNamespace string) *networkingv1.NetworkPolicy {
	if len(dnsIPs) == 0 {
		dnsIPs = []string{defaultDNSClusterIP}
	}
	apiPeers := formatCIDRPeers(apiCIDRs, true)
	if len(apiPeers) == 0 {
		apiPeers = formatCIDRPeers([]string{defaultAPIServerClusterIP}, true)
	}
	// Hindsight only where the gateway is given its URL
	// (buildA2AGatewayDeployment): an install without it keeps the policy
	// as it was.
	var memoryRules []networkingv1.NetworkPolicyEgressRule
	if memoryProviderIsHindsightBacked(resolveMemoryProvider(agent)) {
		memoryRules = append(memoryRules, hindsightEgressRule(agent))
	}
	if rule := otlpSpanEgressRule(collectorNamespace); rule != nil {
		memoryRules = append(memoryRules, *rule)
	}
	return &networkingv1.NetworkPolicy{
		TypeMeta: metav1.TypeMeta{APIVersion: "networking.k8s.io/v1", Kind: "NetworkPolicy"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aGatewayEgressName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, a2aGatewayEgressComponent),
		},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{MatchLabels: map[string]string{"app": a2aGatewayName(agent)}},
			PolicyTypes: []networkingv1.PolicyType{networkingv1.PolicyTypeEgress},
			// The proxy's rules last (spec.proxy.egress): the gateway is given
			// the proxy variables, so it must reach the proxy. A rule dropped
			// by the checks is logged where the profile resolves it
			// (resolveNetpolProfile), once, not again here.
			Egress: append([]networkingv1.NetworkPolicyEgressRule{
				{
					Ports: []networkingv1.NetworkPolicyPort{udpPort(a2aDNSPort), tcpPort(a2aDNSPort)},
					To:    clusterDNSPeers(dnsIPs),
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
					Ports: []networkingv1.NetworkPolicyPort{tcpPort(credentialProxyPort)},
					To:    []networkingv1.NetworkPolicyPeer{namespacedPodPeer(agent.Namespace, credentialProxySelector(agent))},
				},
				{
					Ports: []networkingv1.NetworkPolicyPort{
						tcpPort(apiServerHTTPSPort), tcpPort(apiServerAltPort), tcpPort(apiServerProxyPort),
					},
					To: apiPeers,
				},
				publicHTTPSEgressRule(),
			}, append(memoryRules, proxyEgressRules(logr.Discard(), agent)...)...),
		},
	}
}

// a2aGatewayEgressPolicy is the gateway's egress policy with this reconcile's
// addresses resolved.
func (r *PlatformAgentReconciler) a2aGatewayEgressPolicy(ctx context.Context, agent *agentv1alpha1.PlatformAgent, dnsIPs []string) *networkingv1.NetworkPolicy {
	return buildA2AGatewayEgressPolicyWithCollector(agent, r.apiServerEgressTargets(ctx, agent, true), dnsIPs, r.resolveA2ASpanCollector(ctx, agent).namespace)
}

// applyA2AGatewayEgress applies the gateway's egress policy, owned by agent.
func (r *PlatformAgentReconciler) applyA2AGatewayEgress(ctx context.Context, agent *agentv1alpha1.PlatformAgent, dnsIPs []string) error {
	np := r.a2aGatewayEgressPolicy(ctx, agent, dnsIPs)
	if err := ctrl.SetControllerReference(agent, np, r.Scheme); err != nil {
		return err
	}
	if err := r.applyManaged(ctx, agent, np); err != nil {
		return fmt.Errorf("failed to apply A2A NetworkPolicy %s: %w", np.Name, err)
	}
	return nil
}
