// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package controller

import (
	"context"
	"slices"
	"testing"

	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// kube-proxy's applied policy is the builder's plus one rule: the operator's
// pods, in the operator's namespace, on the metrics port, and nothing else.
// The shape is pinned against literals, not against operatorMetricsIngressRule,
// which a widening edit would widen along with the comparison.
func TestKubeProxyPolicyAdmitsTheOperatorOnTheMetricsPortOnly(t *testing.T) {
	tcp := ptr.To(corev1.ProtocolTCP)
	want := networkingv1.NetworkPolicyIngressRule{
		From: []networkingv1.NetworkPolicyPeer{{
			NamespaceSelector: &metav1.LabelSelector{MatchLabels: map[string]string{"kubernetes.io/metadata.name": policyTestOperatorNamespace}},
			PodSelector:       &metav1.LabelSelector{MatchLabels: map[string]string{operatorPodNameLabel: operatorPodNameValue}},
		}},
		Ports: []networkingv1.NetworkPolicyPort{{Protocol: tcp, Port: ptr.To(intstr.FromInt32(8444))}},
	}
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"no session view": shellSandboxTestAgent(),
		"session view":    a2aTestAgent(),
	} {
		built := buildKubeProxyNetworkPolicy(agent)
		applied := kubeProxyNetworkPolicyWithOperatorPeer(agent, policyTestOperatorNamespace)
		if len(applied.Spec.Ingress) != len(built.Spec.Ingress)+1 {
			t.Fatalf("%s: the applied policy has %d ingress rules, the builder's %d; want exactly one more", name, len(applied.Spec.Ingress), len(built.Spec.Ingress))
		}
		if !equality.Semantic.DeepEqual(applied.Spec.Ingress[:len(built.Spec.Ingress)], built.Spec.Ingress) ||
			!equality.Semantic.DeepEqual(applied.Spec.PodSelector, built.Spec.PodSelector) ||
			!equality.Semantic.DeepEqual(applied.Spec.PolicyTypes, built.Spec.PolicyTypes) {
			t.Errorf("%s: the applied policy differs from the builder's beyond the appended rule", name)
		}
		if got := applied.Spec.Ingress[len(applied.Spec.Ingress)-1]; !equality.Semantic.DeepEqual(got, want) {
			t.Errorf("%s: the operator rule is\n %+v\nwant\n %+v", name, got, want)
		}
		if rules := operatorRules(applied, policyTestOperatorNamespace); len(rules) != 1 {
			t.Errorf("%s: %d rules reach the operator, want 1: %+v", name, len(rules), rules)
		}

		// The profile peer widens the proxy port's rule and never the operator's.
		fenced := withKubeProxyProfilePeer(kubeProxyNetworkPolicyWithOperatorPeer(agent, policyTestOperatorNamespace), agent, true)
		peer := profileNamespacePeer(agent)
		for i, rule := range fenced.Spec.Ingress {
			has := slices.ContainsFunc(rule.From, func(p networkingv1.NetworkPolicyPeer) bool { return equality.Semantic.DeepEqual(p, peer) })
			if has != (i == 0) {
				t.Errorf("%s: the profile peer is admitted by rule %d (%+v): %v, want only rule 0", name, i, rule.Ports, has)
			}
		}
		if got := fenced.Spec.Ingress[len(fenced.Spec.Ingress)-1]; !equality.Semantic.DeepEqual(got, want) {
			t.Errorf("%s: with the profile peer, the operator rule is %+v", name, got)
		}

		// A namespace the operator can't be admitted under renders the builder's
		// policy unchanged.
		for _, ns := range []string{"", policyTestMalformedNamespace, policyTestNonDNS1123Namespace} {
			if got := kubeProxyNetworkPolicyWithOperatorPeer(agent, ns); !equality.Semantic.DeepEqual(got, built) {
				t.Errorf("%s: under namespace %q the policy changes, want the builder's:\n got %+v", name, ns, got.Spec.Ingress)
			}
		}
	}
}

// Reconciled with the operator in a namespace of its own, kube-proxy's and the
// broker's applied policies admit the operator's pods in the operator's
// namespace, not pods in the agent's that carry the operator's label. Every
// golden renders the agent in the operator's namespace, so only a reconcile
// with the two apart tells which namespace the call site passes.
func TestTheProxyPoliciesNameTheOperatorsOwnNamespace(t *testing.T) {
	ctx := context.Background()
	agent := a2aTestAgent()
	if agent.Namespace == policyTestOperatorNamespace {
		t.Fatalf("the agent's namespace is the operator's (%s); the test needs them apart", agent.Namespace)
	}
	cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme(), OperatorNamespace: policyTestOperatorNamespace}
	if _, err := r.reconcileKubeProxy(ctx, agent, "", true, credentialProxyProfileRead{}); err != nil {
		t.Fatalf("reconcileKubeProxy: %v", err)
	}
	if _, err := r.reconcileCredentialProxy(ctx, agent, brokerTestPolicyHash, nil, allBrokerCallersOwned, credentialProxyProfileRead{}); err != nil {
		t.Fatalf("reconcileCredentialProxy: %v", err)
	}
	for name, port := range map[string]int32{
		kubeProxyName(agent):       kubeProxyMetricsPort,
		credentialProxyName(agent): credentialProxyMetricsPort,
	} {
		var np networkingv1.NetworkPolicy
		if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: name}, &np); err != nil {
			t.Fatalf("%s NetworkPolicy: %v", name, err)
		}
		rules := operatorRules(&np, policyTestOperatorNamespace)
		if len(rules) != 1 {
			t.Errorf("%s: %d rules admit the operator's namespace, want 1: %+v", name, len(rules), np.Spec.Ingress)
			continue
		}
		if got := operatorPeerRules(&np)[port]; got.NamespaceSelector == nil || got.NamespaceSelector.MatchLabels["kubernetes.io/metadata.name"] != policyTestOperatorNamespace {
			t.Errorf("%s: the operator peer on %d is %+v, want the operator's namespace %s", name, port, got, policyTestOperatorNamespace)
		}
		// A peer with the operator's pod label and no namespace selector, or one
		// naming another namespace, admits labelled pods outside the operator's.
		for _, rule := range np.Spec.Ingress {
			for _, peer := range rule.From {
				if peer.PodSelector == nil || peer.PodSelector.MatchLabels[operatorPodNameLabel] != operatorPodNameValue {
					continue
				}
				if peer.NamespaceSelector == nil || !equality.Semantic.DeepEqual(peer.NamespaceSelector.MatchLabels, map[string]string{"kubernetes.io/metadata.name": policyTestOperatorNamespace}) {
					t.Errorf("%s: an operator-labelled peer outside the operator's namespace: %+v", name, peer)
				}
			}
		}
	}
}
