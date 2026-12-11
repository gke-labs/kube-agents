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
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/netip"
	"net/url"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	networkingv1 "k8s.io/api/networking/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	litellmNetworkPolicyName = "litellm-policy"
	litellmDeploymentName    = "litellm"
	litellmAppName           = "litellm"
	// litellmContainerName is the LiteLLM container in the chart's pod, the
	// one the usage poller reads and the CI log collector tails; the
	// replay-shadow proxy under the same app label never uses it.
	litellmContainerName = "litellm-container"
	podLabelApp          = "app"

	litellmPort  int32 = 8080
	dnsPort            = 53
	httpsPort    int32 = 443
	httpPort     int32 = 80
	otlpGRPCPort int32 = 4317

	gmpNamespace         = "gke-gmp-system"
	kubeSystemNamespace  = "kube-system"
	kubeDNSAppLabel      = "kube-dns"
	nodeLocalDNSAppLabel = "node-local-dns"
	labelK8sApp          = "k8s-app"
	labelMetadataName    = "kubernetes.io/metadata.name"

	dnsNodeLocalLinkLocalCIDR = "169.254.20.10/32"
	metadataLinkLocalCIDR     = metadataLinkLocalIP + "/32"
	internetAnywhereCIDR      = "0.0.0.0/0"
	internetAnywhereIPv6CIDR  = "::/0"
	rfc1918Block10            = "10.0.0.0/8"
	rfc1918Block172           = "172.16.0.0/12"
	rfc1918Block192           = "192.168.0.0/16"
	rfc6598CGNAT              = "100.64.0.0/10"
	linkLocalIPv4Block        = "169.254.0.0/16"
	ipv6ULA                   = "fc00::/7"
	ipv6LinkLocal             = "fe80::/10"
	ipv6Multicast             = "ff00::/8"

	netpolAPIVersion = "networking.k8s.io/v1"
	netpolKind       = "NetworkPolicy"

	// AnnotationEnableLiteLLMNetworkPolicy toggles operator management of litellm-policy.
	// When set to "false", the operator stops generating litellm-policy and deletes any managed copy.
	AnnotationEnableLiteLLMNetworkPolicy = "kubeagents.x-k8s.io/enable-litellm-network-policy"
	// AnnotationOTLPCollectorNamespace specifies the namespace of the OpenTelemetry collector
	// when it cannot be derived from the endpoint host.
	AnnotationOTLPCollectorNamespace = "kubeagents.x-k8s.io/otlp-collector-namespace"
	// AnnotationLiteLLMUpstreamEgress carries the one extra egress rule LiteLLM needs to
	// reach a self-hosted or private model server, as compact JSON naming either an
	// in-cluster namespace or a list of CIDRs, plus a port. The chart stamps it from
	// litellm.openaiCompatible; the operator never sees the provider itself.
	AnnotationLiteLLMUpstreamEgress = "kubeagents.x-k8s.io/litellm-upstream-egress"
	disabledValue                   = "false"

	// maxLiteLLMUpstreamCIDRs bounds the cidrs list in AnnotationLiteLLMUpstreamEgress.
	maxLiteLLMUpstreamCIDRs = 50
	minTCPPortNumber        = 1
	maxTCPPortNumber        = 65535

	// labelInferenceEndpointOptIn is required on any cross-namespace target
	// before litellm-policy will open egress to an in-cluster custom model
	// Service in that namespace.
	labelInferenceEndpointOptIn = "kubeagents.x-k8s.io/inference-endpoint"
	labelOptInTrue              = "true"

	managedByHelm      = "Helm"
	managedByKustomize = "kustomize"
)

// buildLiteLLMNetworkPolicy builds the operator-managed NetworkPolicy for the LiteLLM gateway.
// It allows:
// Ingress:
//   - Port 8080 from pods in the same namespace (the agent and sidecars)
//   - Port 8080 from gke-gmp-system namespace (Prometheus scraping)
//   - Port 8080 from the AgentProfile namespace, on next installs, once that
//     namespace's own fence is in place (agentprofile_namespace.go)
//
// Egress:
//   - Port 53 (UDP/TCP) to kube-dns, node-local-dns, 169.254.20.10/32, 169.254.169.254/32,
//     and discovered cluster DNS VIPs (profile.DNSClusterIPs)
//   - Port 443 (TCP) to 0.0.0.0/0 and ::/0 except private/link-local/multicast space (outbound model provider APIs)
//   - Port 80 (TCP) to 169.254.169.254/32 (GCP metadata server pre-NAT / eBPF)
//   - Port 988 (or profile.MetadataDaemonPort) (TCP) to 169.254.169.254/32 and profile.MetadataDaemonIP/32
//     (GKE Workload Identity host-network daemon post-NAT / iptables, if profile.MetadataDaemonIP != "")
//   - Ports 4317, 4318 (TCP) to litellmOTLPCollectorNamespace(agent) (if non-empty)
//   - The model server's port (TCP) to the namespace or CIDRs in
//     AnnotationLiteLLMUpstreamEgress (if set and valid; see litellmUpstreamEgressRule)
//   - The outbound proxy's rules (profile.ProxyEgress, from spec.proxy.egress)
func buildLiteLLMNetworkPolicy(agent *agentv1alpha1.PlatformAgent, profile netpolProfile) *networkingv1.NetworkPolicy {
	ingressRules := []networkingv1.NetworkPolicyIngressRule{
		{
			Ports: []networkingv1.NetworkPolicyPort{
				tcpPort(litellmPort),
			},
			From: []networkingv1.NetworkPolicyPeer{
				{
					PodSelector: &metav1.LabelSelector{},
				},
			},
		},
		{
			Ports: []networkingv1.NetworkPolicyPort{
				tcpPort(litellmPort),
			},
			From: []networkingv1.NetworkPolicyPeer{
				{
					NamespaceSelector: &metav1.LabelSelector{
						MatchLabels: map[string]string{
							labelMetadataName: gmpNamespace,
						},
					},
				},
			},
		},
	}

	// Profile pods, from their own namespace (agentprofile_namespace.go).
	ingressRules = append(ingressRules, networkingv1.NetworkPolicyIngressRule{
		Ports: []networkingv1.NetworkPolicyPort{tcpPort(litellmPort)},
		From:  []networkingv1.NetworkPolicyPeer{profileNamespacePeer(agent)},
	})

	dnsPeers := []networkingv1.NetworkPolicyPeer{
		namespacedPodPeer(kubeSystemNamespace, map[string]string{labelK8sApp: kubeDNSAppLabel}),
		namespacedPodPeer(kubeSystemNamespace, map[string]string{labelK8sApp: nodeLocalDNSAppLabel}),
		{
			IPBlock: &networkingv1.IPBlock{
				CIDR: dnsNodeLocalLinkLocalCIDR,
			},
		},
		{
			IPBlock: &networkingv1.IPBlock{
				CIDR: metadataLinkLocalCIDR,
			},
		},
	}

	dnsIPs := profile.DNSClusterIPs
	if len(dnsIPs) == 0 {
		// Deliberately narrower than the static copy: it relies on the discovered VIP
		// instead of a 0.0.0.0/0-except-RFC1918 fallback, which is the residual gap Part C closes.
		dnsIPs = []string{defaultDNSClusterIP}
	}
	dnsIPPeers := formatCIDRPeers(dnsIPs, false)
	if len(dnsIPPeers) == 0 {
		dnsIPPeers = formatCIDRPeers([]string{defaultDNSClusterIP}, false)
	}
	dnsPeers = append(dnsPeers, peersNotAlreadyPresent(dnsPeers, dnsIPPeers)...)

	egressRules := []networkingv1.NetworkPolicyEgressRule{
		// 1. Cluster DNS
		{
			Ports: []networkingv1.NetworkPolicyPort{
				udpPort(dnsPort),
				tcpPort(dnsPort),
			},
			To: dnsPeers,
		},
		// 2. HTTPS to external model APIs (OpenAI, Anthropic, Vertex, etc.), excluding RFC 1918 private space, CGNAT, and link-local
		{
			Ports: []networkingv1.NetworkPolicyPort{
				tcpPort(httpsPort),
			},
			To: []networkingv1.NetworkPolicyPeer{
				{
					IPBlock: &networkingv1.IPBlock{
						CIDR: internetAnywhereCIDR,
						Except: []string{
							rfc1918Block10,
							rfc1918Block172,
							rfc1918Block192,
							rfc6598CGNAT,
							linkLocalIPv4Block,
						},
					},
				},
				{
					IPBlock: &networkingv1.IPBlock{
						CIDR: internetAnywhereIPv6CIDR,
						Except: []string{
							ipv6ULA,
							ipv6LinkLocal,
							ipv6Multicast,
						},
					},
				},
			},
		},
		// 3. GCP Metadata Server (pre-NAT link-local address, port 80)
		{
			Ports: []networkingv1.NetworkPolicyPort{
				tcpPort(httpPort),
			},
			To: []networkingv1.NetworkPolicyPeer{
				{
					IPBlock: &networkingv1.IPBlock{
						CIDR: metadataLinkLocalCIDR,
					},
				},
			},
		},
	}

	// 4. GKE Workload Identity host-network daemon (conditional, port 988 or profile.MetadataDaemonPort)
	if profile.MetadataDaemonIP != "" {
		metadataDaemonPeers := formatCIDRPeers([]string{metadataLinkLocalIP, profile.MetadataDaemonIP}, true)
		port := profile.MetadataDaemonPort
		if port == 0 {
			port = metadataDaemonDefaultPort
		}
		egressRules = append(egressRules, networkingv1.NetworkPolicyEgressRule{
			Ports: []networkingv1.NetworkPolicyPort{
				tcpPort(port),
			},
			To: metadataDaemonPeers,
		})
	}

	// 5. OpenTelemetry Collector (conditional)
	if collectorNs := litellmOTLPCollectorNamespace(agent); collectorNs != "" {
		egressRules = append(egressRules, networkingv1.NetworkPolicyEgressRule{
			Ports: []networkingv1.NetworkPolicyPort{
				tcpPort(otlpGRPCPort),
				tcpPort(otlpHTTPPort),
			},
			To: []networkingv1.NetworkPolicyPeer{
				{
					NamespaceSelector: &metav1.LabelSelector{
						MatchLabels: map[string]string{
							labelMetadataName: collectorNs,
						},
					},
				},
			},
		})
	}

	// 6. Self-hosted or private model server (conditional)
	if upstreamRule := litellmUpstreamEgressRule(agent); upstreamRule != nil {
		egressRules = append(egressRules, *upstreamRule)
	}
	if customRules := litellmCustomModelEgressRules(agent); len(customRules) > 0 {
		egressRules = append(egressRules, customRules...)
	}

	// 7. The outbound proxy (spec.proxy.egress): the chart gives LiteLLM the
	// proxy variables, and the model provider is then reached through it
	// (a model server under rule 6 is still reached directly).
	egressRules = append(egressRules, profile.ProxyEgress...)

	return &networkingv1.NetworkPolicy{
		TypeMeta: metav1.TypeMeta{
			APIVersion: netpolAPIVersion,
			Kind:       netpolKind,
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      litellmNetworkPolicyName,
			Namespace: agent.Namespace,
			Labels: map[string]string{
				labelName: litellmAppName,
			},
		},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{
				MatchLabels: map[string]string{
					podLabelApp: litellmAppName,
				},
			},
			PolicyTypes: []networkingv1.PolicyType{
				networkingv1.PolicyTypeIngress,
				networkingv1.PolicyTypeEgress,
			},
			Ingress: ingressRules,
			Egress:  egressRules,
		},
	}
}

// litellmOTLPCollectorNamespace resolves the collector namespace for the LiteLLM NetworkPolicy.
// LiteLLM's OTLP exporter is statically configured by Helm (defaulting to gke-managed-otel)
// and does not participate in the agent's dynamic runtime discovery.
// The ladder resolves the same inputs the same way as Helm's
// kube-agents.otlpCollectorNamespace, except for an endpoint that names no
// in-cluster Service while the LiteLLM exporter is off, where it deliberately differs:
//  1. AnnotationOTLPCollectorNamespace on the PlatformAgent CR if set and valid.
//  2. The namespace extracted from agent.Spec.Telemetry.OTLPEndpoint if specified.
//     An endpoint that names no in-cluster Service yields "", and the caller emits
//     no OTLP rule. The static Helm render does the same with litellm.otel on, and
//     keeps gke-managed-otel there with it off.
//  3. With no endpoint at all, managedOTelCollectorNamespace ("gke-managed-otel").
func litellmOTLPCollectorNamespace(agent *agentv1alpha1.PlatformAgent) string {
	if ns := trimmedAnnotation(agent, AnnotationOTLPCollectorNamespace); ns != "" {
		// A DNS-1123 label, not merely a valid label value: this value is written
		// into a kubernetes.io/metadata.name selector (buildLiteLLMNetworkPolicy's
		// OTLP peer), which the API server only ever sets to a namespace's own
		// DNS-1123 name. A valid-label-value-but-not-DNS-1123 namespace (uppercase,
		// say) would pass IsValidLabelValue and emit a rule whose selector matches
		// no namespace -- an OTLP egress rule that silently admits nothing.
		if errs := validation.IsDNS1123Label(ns); len(errs) == 0 {
			return ns
		}
		logf.Log.Info("Ignoring invalid annotation value: must be a DNS-1123 label", "annotation", AnnotationOTLPCollectorNamespace, "value", ns)
	}
	if agent != nil && agent.Spec.Telemetry != nil && agent.Spec.Telemetry.OTLPEndpoint != "" {
		return otlpCollectorNamespace(agent.Spec.Telemetry.OTLPEndpoint)
	}
	return managedOTelCollectorNamespace
}

// litellmUpstreamEgress is the JSON shape of AnnotationLiteLLMUpstreamEgress:
// exactly one of Namespace or CIDRs, plus the TCP port LiteLLM dials.
type litellmUpstreamEgress struct {
	Namespace string   `json:"namespace,omitempty"`
	CIDRs     []string `json:"cidrs,omitempty"`
	Port      int      `json:"port"`
}

// litellmUpstreamEgressRule turns AnnotationLiteLLMUpstreamEgress into the egress rule
// that lets LiteLLM reach its model server, or nil when the annotation is absent or
// invalid. Invalid is logged and ignored, as for AnnotationOTLPCollectorNamespace: the
// rest of the policy is still worth applying, and the server is then unreachable rather
// than reachable through a rule nobody checked.
func litellmUpstreamEgressRule(agent *agentv1alpha1.PlatformAgent) *networkingv1.NetworkPolicyEgressRule {
	raw := trimmedAnnotation(agent, AnnotationLiteLLMUpstreamEgress)
	if raw == "" {
		return nil
	}
	rule, err := parseLiteLLMUpstreamEgress(raw)
	if err != nil {
		logf.Log.Info("Ignoring invalid annotation value", "annotation", AnnotationLiteLLMUpstreamEgress, "value", raw, "reason", err.Error())
		return nil
	}
	return rule
}

// blockedCustomEndpointNamespaces are system namespaces that a custom model
// annotation may never open LiteLLM egress toward.
var blockedCustomEndpointNamespaces = map[string]bool{
	"kube-system":        true,
	"kube-public":        true,
	"kube-node-lease":    true,
	"gke-system":         true,
	"gke-managed-system": true,
	"istio-system":       true,
}

// litellmCustomModelEgressRules derives scoped TCP egress rules from validated
// Web Console custom-models annotations so LiteLLM can reach in-cluster
// Services (<svc>, <svc>.<ns>.svc[.cluster.local]) and literal private/VPC IPs
// without opening broad RFC1918 egress. Cross-namespace Services require the
// target namespace to carry kubeagents.x-k8s.io/inference-endpoint=true, and
// system namespaces plus blocked loopback/link-local/metadata/multicast/unspecified
// addresses are rejected.
func litellmCustomModelEgressRules(agent *agentv1alpha1.PlatformAgent) []networkingv1.NetworkPolicyEgressRule {
	raw := trimmedAnnotation(agent, customModelsAnnotation)
	if raw == "" {
		return nil
	}
	entries, err := parseCustomModelsAnnotation(raw)
	if err != nil || len(entries) == 0 {
		return nil
	}
	seen := map[string]bool{}
	var rules []networkingv1.NetworkPolicyEgressRule
	for _, entry := range entries {
		peer, port, key, ok := customModelEgressPeer(entry.APIBase, entry.TargetPort, agent.Namespace)
		if !ok || seen[key] {
			continue
		}
		seen[key] = true
		rules = append(rules, networkingv1.NetworkPolicyEgressRule{
			Ports: []networkingv1.NetworkPolicyPort{tcpPort(port)},
			To:    []networkingv1.NetworkPolicyPeer{peer},
		})
	}
	return rules
}

func customModelEgressPeer(apiBase string, targetPort int, defaultNamespace string) (networkingv1.NetworkPolicyPeer, int32, string, bool) {
	u, err := url.Parse(apiBase)
	if err != nil || u.Hostname() == "" {
		return networkingv1.NetworkPolicyPeer{}, 0, "", false
	}
	port := int32(httpPort)
	if strings.EqualFold(u.Scheme, schemeHTTPS) {
		port = int32(httpsPort)
	}
	if rawPort := u.Port(); rawPort != "" {
		var parsed int32
		if _, err := fmt.Sscanf(rawPort, "%d", &parsed); err != nil || parsed < minTCPPortNumber || parsed > maxTCPPortNumber {
			return networkingv1.NetworkPolicyPeer{}, 0, "", false
		}
		port = parsed
	}
	host := strings.ToLower(strings.TrimSuffix(u.Hostname(), "."))
	if ip := net.ParseIP(host); ip != nil {
		if isBlockedCustomEndpointIP(ip) {
			return networkingv1.NetworkPolicyPeer{}, 0, "", false
		}
		// Literal IPs have no Service DNAT; always open the URL port itself.
		cidr := ip.String() + "/32"
		if ip.To4() == nil {
			cidr = ip.String() + "/128"
		}
		key := fmt.Sprintf("ip:%s:%d", cidr, port)
		return networkingv1.NetworkPolicyPeer{
			IPBlock: &networkingv1.IPBlock{CIDR: cidr},
		}, port, key, true
	}
	// In-cluster Service DNS: bare <service> (same namespace as PlatformAgent),
	// <service>.<namespace>.svc, or <service>.<namespace>.svc.cluster.local.
	parts := strings.Split(host, ".")
	var ns string
	switch {
	case len(parts) == 1 && len(validation.IsDNS1123Label(host)) == 0 && len(validation.IsDNS1123Label(defaultNamespace)) == 0:
		ns = defaultNamespace
	case len(parts) == 3 && parts[2] == "svc" &&
		len(validation.IsDNS1123Label(parts[0])) == 0 && len(validation.IsDNS1123Label(parts[1])) == 0:
		ns = parts[1]
	case len(parts) == 5 && parts[2] == "svc" && parts[3] == "cluster" && parts[4] == "local" &&
		len(validation.IsDNS1123Label(parts[0])) == 0 && len(validation.IsDNS1123Label(parts[1])) == 0:
		ns = parts[1]
	}
	if ns != "" {
		if blockedCustomEndpointNamespaces[ns] {
			return networkingv1.NetworkPolicyPeer{}, 0, "", false
		}
		// When the Service translates to a different container targetPort,
		// NetworkPolicy matches the post-DNAT pod port rather than the Service port.
		if targetPort >= minTCPPortNumber && targetPort <= maxTCPPortNumber {
			port = int32(targetPort) // #nosec G115 -- bounds checked to [1, 65535]
		}
		matchLabels := map[string]string{labelMetadataName: ns}
		if ns != defaultNamespace {
			matchLabels[labelInferenceEndpointOptIn] = labelOptInTrue
		}
		key := fmt.Sprintf("ns:%s:%d", ns, port)
		return networkingv1.NetworkPolicyPeer{
			NamespaceSelector: &metav1.LabelSelector{
				MatchLabels: matchLabels,
			},
		}, port, key, true
	}
	return networkingv1.NetworkPolicyPeer{}, 0, "", false
}

// parseLiteLLMUpstreamEgress decodes and validates one AnnotationLiteLLMUpstreamEgress
// value. Strict, and exactly one JSON value: a misspelled key that decoded to nothing
// would drop the destination, and anything after the first value would go unread.
func parseLiteLLMUpstreamEgress(raw string) (*networkingv1.NetworkPolicyEgressRule, error) {
	var upstream litellmUpstreamEgress
	dec := json.NewDecoder(strings.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&upstream); err != nil {
		return nil, fmt.Errorf("not valid JSON for this annotation: %w", err)
	}
	if extra := dec.Decode(new(json.RawMessage)); extra != io.EOF {
		return nil, fmt.Errorf("it has content after the first JSON value")
	}
	if upstream.Port < minTCPPortNumber || upstream.Port > maxTCPPortNumber {
		return nil, fmt.Errorf("port %d is outside %d-%d", upstream.Port, minTCPPortNumber, maxTCPPortNumber)
	}
	hasNamespace := upstream.Namespace != ""
	hasCIDRs := upstream.CIDRs != nil
	if hasNamespace == hasCIDRs {
		return nil, fmt.Errorf("exactly one of namespace or cidrs must be set")
	}
	ports := []networkingv1.NetworkPolicyPort{tcpPort(int32(upstream.Port))}

	if hasNamespace {
		// A DNS-1123 label for the same reason litellmOTLPCollectorNamespace insists on
		// one: kubernetes.io/metadata.name only ever holds such a name.
		if errs := validation.IsDNS1123Label(upstream.Namespace); len(errs) != 0 {
			return nil, fmt.Errorf("namespace %q is not a DNS-1123 label", upstream.Namespace)
		}
		return &networkingv1.NetworkPolicyEgressRule{
			Ports: ports,
			To: []networkingv1.NetworkPolicyPeer{
				{
					NamespaceSelector: &metav1.LabelSelector{
						MatchLabels: map[string]string{
							labelMetadataName: upstream.Namespace,
						},
					},
				},
			},
		}, nil
	}

	if len(upstream.CIDRs) == 0 || len(upstream.CIDRs) > maxLiteLLMUpstreamCIDRs {
		return nil, fmt.Errorf("cidrs must hold 1 to %d entries, got %d", maxLiteLLMUpstreamCIDRs, len(upstream.CIDRs))
	}
	for _, entry := range upstream.CIDRs {
		if reason := litellmUpstreamCIDRRefusal(entry); reason != "" {
			return nil, fmt.Errorf("%s", reason)
		}
	}
	return &networkingv1.NetworkPolicyEgressRule{
		Ports: ports,
		To:    formatCIDRPeers(upstream.CIDRs, true),
	}, nil
}

// litellmUpstreamCIDRRefusal returns why one cidrs entry may not be rendered, or "" if
// it may. normalizeCIDRTarget applies the /12 and /48 floors and collapses IPv4-mapped
// forms. The link-local and metadata checks then keep this rule from being a way round
// the policy's own refusal of those ranges: the model server is never on them, and the
// metadata server hands out the gateway's Workload Identity credentials.
func litellmUpstreamCIDRRefusal(entry string) string {
	ipNet, ok := normalizeCIDRTarget(entry, true)
	if !ok {
		return fmt.Sprintf("%q is not a CIDR or address, or is broader than /%d (IPv4) or /%d (IPv6)", entry, minIPv4CIDRPrefix, minIPv6CIDRPrefix)
	}
	prefix, err := netip.ParsePrefix(ipNet.String())
	if err != nil {
		return fmt.Sprintf("%q is not a valid CIDR", entry)
	}
	for _, block := range []string{linkLocalIPv4Block, ipv6LinkLocal} {
		if prefix.Overlaps(netip.MustParsePrefix(block)) {
			return fmt.Sprintf("%q overlaps the link-local range %s", entry, block)
		}
	}
	for _, address := range metadataServerAddresses {
		if addr, addrErr := netip.ParseAddr(address); addrErr == nil && prefix.Contains(addr) {
			return fmt.Sprintf("%q contains the metadata server address %s", entry, address)
		}
	}
	return ""
}

// deleteManagedLiteLLMPolicy deletes litellm-policy in agent.Namespace only if it is
// managed by the operator (has app.kubernetes.io/managed-by: platformagent-controller).
func (r *PlatformAgentReconciler) deleteManagedLiteLLMPolicy(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	var netpol networkingv1.NetworkPolicy
	err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: litellmNetworkPolicyName}, &netpol)
	if err != nil {
		if errors.IsNotFound(err) {
			return nil
		}
		return fmt.Errorf("failed to get NetworkPolicy %s/%s: %w", agent.Namespace, litellmNetworkPolicyName, err)
	}

	// Never delete a policy that wasn't created by this controller.
	if netpol.Labels != nil && netpol.Labels[labelManagedBy] == fieldOwner {
		if err := r.Delete(ctx, &netpol); err != nil {
			if !errors.IsNotFound(err) {
				return fmt.Errorf("failed to delete managed NetworkPolicy %s/%s: %w", netpol.Namespace, netpol.Name, err)
			}
		} else {
			logf.FromContext(ctx).Info("Deleted managed LiteLLM NetworkPolicy", "namespace", netpol.Namespace, "name", netpol.Name)
		}
	}
	return nil
}

// canAdoptLiteLLMPolicy reports whether existingNetpol can be adopted and managed by the operator.
// It allows adopting policies previously managed by the operator or legacy static policies
// deployed as part of kube-agents (via Helm or Kustomize). Externally-managed policies are preserved.
func canAdoptLiteLLMPolicy(netpol *networkingv1.NetworkPolicy) bool {
	if netpol.Labels == nil {
		return false
	}
	managedBy := netpol.Labels[labelManagedBy]
	if managedBy == fieldOwner {
		return true
	}
	// An empty managed-by label alongside part-of: kube-agents is treated as project-owned
	// (legacy static manifests without explicit managed-by tool attribution).
	if netpol.Labels[labelPartOf] == partOfKubeAgents && (strings.EqualFold(managedBy, managedByHelm) || strings.EqualFold(managedBy, managedByKustomize) || managedBy == "") {
		return true
	}
	return false
}

// reconcileLiteLLMNetworkPolicy manages the litellm-policy NetworkPolicy when LiteLLM is
// present in the agent namespace and networkPolicy generation is enabled.
//
// Lifecycle design: litellm-policy is owned by Deployment/litellm via an OwnerReference (and has
// NO OwnerReference to PlatformAgent), decoupling its runtime object identity from the agent CR.
// When PlatformAgent is deleted while LiteLLM is still running, litellm-policy is preserved to prevent
// fail-open credential exposure. When Deployment/litellm is deleted (e.g. during helm uninstall),
// Kubernetes garbage collection cleans up litellm-policy automatically.
//
// Safe deletion: If network policy generation is disabled (spec.networkPolicy.enabled == false or
// kubeagents.x-k8s.io/enable-litellm-network-policy == "false") or the LiteLLM deployment is not
// found in the namespace, deleteManagedLiteLLMPolicy is called, which deletes the policy only if
// it bears app.kubernetes.io/managed-by: platformagent-controller. Hand-authored
// or unmanaged policies are never deleted.
func (r *PlatformAgentReconciler) reconcileLiteLLMNetworkPolicy(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profile netpolProfile) error {
	if !profile.Generated || strings.EqualFold(trimmedAnnotation(agent, AnnotationEnableLiteLLMNetworkPolicy), disabledValue) {
		return r.deleteManagedLiteLLMPolicy(ctx, agent)
	}

	var litellmDep appsv1.Deployment
	if err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: litellmDeploymentName}, &litellmDep); err != nil {
		if errors.IsNotFound(err) {
			return r.deleteManagedLiteLLMPolicy(ctx, agent)
		}
		return fmt.Errorf("failed to get LiteLLM deployment in namespace %s: %w", agent.Namespace, err)
	}
	if litellmDep.DeletionTimestamp != nil {
		return r.deleteManagedLiteLLMPolicy(ctx, agent)
	}

	// Safe adoption: if litellm-policy already exists and is managed by an external entity
	// (e.g. hand-authored or external tool without part-of: kube-agents), do not overwrite it.
	var existingNetpol networkingv1.NetworkPolicy
	if err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: litellmNetworkPolicyName}, &existingNetpol); err == nil {
		if !canAdoptLiteLLMPolicy(&existingNetpol) {
			managedBy := ""
			if existingNetpol.Labels != nil {
				managedBy = existingNetpol.Labels[labelManagedBy]
			}
			logf.FromContext(ctx).Info("Skipping LiteLLM NetworkPolicy reconciliation: existing policy is not managed by kube-agents",
				"namespace", agent.Namespace, "name", litellmNetworkPolicyName, "managedBy", managedBy)
			return nil
		}
	} else if !errors.IsNotFound(err) {
		return fmt.Errorf("failed to check existing NetworkPolicy %s/%s: %w", agent.Namespace, litellmNetworkPolicyName, err)
	}

	netpol := buildLiteLLMNetworkPolicy(agent, profile)
	// LiteLLM admits the profile namespace only once that namespace's own
	// fence is in place (agentprofile_namespace.go).
	fenced, err := r.profileFenced(ctx, agent)
	if err != nil {
		// Read failures withhold the peer, the safe direction, and stop
		// nothing else (profileNamespaceFailure).
		r.profileNamespaceFailure(ctx, agent, "read for LiteLLM's policy", err)
	}
	if !fenced {
		withoutProfilePeer(netpol, agent)
	}
	if agent.Spec.Telemetry != nil && agent.Spec.Telemetry.OTLPEndpoint != "" && otlpCollectorNamespace(agent.Spec.Telemetry.OTLPEndpoint) == "" {
		if litellmOTLPCollectorNamespace(agent) == "" {
			// Not a warning: an external endpoint on port 443 is a supported shape, and the
			// exporter leaves over the policy's 443 rule. A collector namespace is the remedy
			// only when the collector is in fact in-cluster behind a host that hides it.
			logf.FromContext(ctx).Info("LiteLLM OTLP endpoint names no in-cluster Service; emitting no OTLP egress rule, the exporter uses the port-443 rule (set the otlp-collector-namespace annotation if the collector is in-cluster)",
				"namespace", agent.Namespace, "endpoint", agent.Spec.Telemetry.OTLPEndpoint)
		}
	}
	if err := controllerutil.SetOwnerReference(&litellmDep, netpol, r.Scheme); err != nil {
		return fmt.Errorf("failed to set owner reference on LiteLLM NetworkPolicy: %w", err)
	}
	if err := r.applyManaged(ctx, agent, netpol); err != nil {
		return fmt.Errorf("failed to apply NetworkPolicy %s/%s: %w", netpol.Namespace, netpol.Name, err)
	}
	return nil
}
