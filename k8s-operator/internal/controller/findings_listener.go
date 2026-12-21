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

// The findings listener: the broker's door to the findings routes of Session
// KV (docs/designs/platform-as-profile-state-homes.md, "How the broker holds
// a read").
//
// The image holds the listener (agents/platform/scripts/findings_listener.py)
// and its start (start_findings_listener in start-services.sh), which runs it
// in agent-api-auth only when FINDINGS_LISTENER_ENABLED is 1.
//
// The read allowlist is a setting of the install: the operator reads
// findingsReadPairsOperatorEnv from its own environment (the chart value
// operator.findingsReadPairs, empty by default). One entry has the form
// <profile>:<stream>, each part a DNS-1123 label. Unset, empty, or with no
// entry of that form, the operator renders nothing for the listener and no
// list on the broker. When the allowlist names a pair, it renders, in the
// form of the audit-report store (audit_report_store.go):
//
//   - on agent-api-auth, the switch, the subject the listener accepts, the
//     name prefix of the broker's pods, and the port;
//   - on the broker, a projected token bound to findingsListenerAudience at
//     the path the broker reads it from, the listener's address, and the
//     allowlist;
//   - the Service <agent>-findings;
//   - in <agent>-gateway-netpol, one more ingress rule: the broker's pods to
//     the port. In the gateway policy for the reason the store's rule is: an
//     operator rollback drops it.
//
// The names are reserved on every install, so mergeCredentialProxyEnv drops
// them from spec.deployment.env, and a pod of the broker's exec tier gets
// neither the token nor the two broker names.

import (
	"context"
	"fmt"
	"os"
	"sort"
	"strings"

	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/apimachinery/pkg/util/validation"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// On agent-api-auth: the switch start-services.sh reads, the one subject
	// the listener accepts, and the name prefix of the broker Deployment's
	// pods (see auditReportStoreAllowedPodPrefixEnv for why the subject alone
	// is not the broker).
	findingsListenerEnabledEnv          = "FINDINGS_LISTENER_ENABLED"
	findingsListenerAllowedSubjectEnv   = "FINDINGS_LISTENER_ALLOWED_SUBJECT"
	findingsListenerAllowedPodPrefixEnv = "FINDINGS_LISTENER_ALLOWED_POD_PREFIX"
	// The variable the listener reads its key from. The listener's start
	// (findings_key.py) derives the value from the Session KV key and sets it
	// for the listener's process alone.
	findingsListenerKeyEnv = "FINDINGS_LISTENER_API_KEY"
	// The value of the switch that starts the listener.
	findingsListenerEnabledValue = "1"

	// findingsListenerPort is the listener's port, the number
	// findings_listener.py binds (its LISTEN_PORT).
	findingsListenerPort     = int32(8701)
	findingsListenerPortName = "findings"
	// findingsListenerSuffix names the Service, and through it the address
	// the broker dials: the one place that holds the name. Shorter than the
	// report store's suffix, so an agent name that fits that Service fits
	// this one.
	findingsListenerSuffix = "-findings"
	// findingsListenerAudience is the one audience the listener accepts and
	// the only audience the broker's relay sends
	// (findings_listener.AUDIENCE).
	findingsListenerAudience = "kubeagents-findings-listener"
	// The broker's projected token for the listener. The mount path and the
	// file name are a constant of the broker code, which no environment name
	// gives: the broker reads the token at exactly
	// findingsListenerTokenMountPath/findingsListenerTokenFile. Named without
	// credential words, which gosec's G101 reads as a hardcoded credential.
	findingsListenerTokenVolume            = "findings-listener-ksa"
	findingsListenerTokenMountPath         = "/var/run/secrets/kubeagents/findings-listener" // #nosec G101 -- Mount path, not a credential
	findingsListenerTokenFile              = "token"
	findingsListenerTokenExpirationSeconds = int64(3600)
	findingsListenerTokenMode              = int32(0400)

	// On the broker: where the listener is. The relay takes one form of
	// address, the one findingsListenerURL renders.
	findingsListenerURLEnv = "FINDINGS_LISTENER_URL"
	// findingsListenerURLFormat is that form: the Service's name, the
	// namespace and the port. Fully qualified, in the form
	// auditReportStoreURLFormat has, so the broker's pod resolves it as
	// written (publicAPICallerPodNdots).
	findingsListenerURLFormat = "http://%s.%s.svc.cluster.local:%d"
	// findingsListenerPodNameSeparator ends the broker Deployment's name in
	// the name of each of its pods.
	findingsListenerPodNameSeparator = "-"
	// And the read allowlist the broker reads: the pairs of a profile and a
	// stream whose runs may read findings. Unset means no profile task reads
	// findings.
	findingsReadPairsEnv = "CREDENTIAL_PROXY_FINDINGS_READ_PAIRS"
	// findingsReadPairsOperatorEnv is the setting of the install, read
	// from the operator's own environment: a comma-separated list of entries
	// of the form <profile>:<stream>.
	findingsReadPairsOperatorEnv = "A2A_FINDINGS_READ_PAIRS"
	findingsReadPairsSeparator   = ","
	// findingsReadPairPartSeparator stands between the profile and the stream
	// of an entry. Neither part holds it.
	findingsReadPairPartSeparator = ":"
)

// findingsListenerEnvNames are reserved in mergeCredentialProxyEnv:
// spec.deployment.env reaches agent-api-auth, and the switch, the subject and
// the pod-name prefix of the listener are not values for a CR to set. The
// key's name is reserved too: the listener's start sets it.
var findingsListenerEnvNames = []string{
	findingsListenerEnabledEnv,
	findingsListenerAllowedSubjectEnv,
	findingsListenerAllowedPodPrefixEnv,
	findingsListenerKeyEnv,
}

// findingsReadEnvNames are the broker's two names, reserved in
// mergeCredentialProxyEnv on every install: spec.deployment.env reaches the
// broker and its exec tier, and a CR names neither the listener's address
// nor the pairs that read findings.
var findingsReadEnvNames = []string{
	findingsListenerURLEnv,
	findingsReadPairsEnv,
}

// findingsReadPairs is the read allowlist of the install: the entries of
// findingsReadPairsOperatorEnv, parsed as the broker parses its list. An
// entry that is not <profile>:<stream> of two DNS-1123 labels is dropped; the
// result is sorted and holds each entry once, so the render does not change
// with the order typed.
func findingsReadPairs() []string {
	seen := map[string]bool{}
	var pairs []string
	for _, raw := range strings.Split(os.Getenv(findingsReadPairsOperatorEnv), findingsReadPairsSeparator) {
		entry := strings.TrimSpace(raw)
		// With no separator the stream is empty; with a second one it is in
		// the stream. Neither is a label.
		profile, stream, _ := strings.Cut(entry, findingsReadPairPartSeparator)
		if seen[entry] || len(validation.IsDNS1123Label(profile)) > 0 || len(validation.IsDNS1123Label(stream)) > 0 {
			continue
		}
		seen[entry] = true
		pairs = append(pairs, entry)
	}
	sort.Strings(pairs)
	return pairs
}

// findingsListenerRendered reports whether the read allowlist names a
// pair: the one case in which the operator renders the listener's switch,
// token, port, Service and policy rule, and the list on the broker.
func findingsListenerRendered() bool {
	return len(findingsReadPairs()) > 0
}

func findingsListenerName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + findingsListenerSuffix
}

// findingsListenerURL is the address the broker dials, in the one form its
// relay takes: the listener's Service in the namespace of the install, the
// port written out, no path.
func findingsListenerURL(agent *agentv1alpha1.PlatformAgent) string {
	return fmt.Sprintf(findingsListenerURLFormat, findingsListenerName(agent), agent.Namespace, findingsListenerPort)
}

// findingsListenerSidecarEnv is the listener's switch, subject and pod-name
// prefix on agent-api-auth; nothing when the allowlist names no pair. The
// subject and the prefix are the broker's, as for the report store.
func findingsListenerSidecarEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if !findingsListenerRendered() {
		return nil
	}
	return []corev1.EnvVar{
		{Name: findingsListenerEnabledEnv, Value: findingsListenerEnabledValue},
		{Name: findingsListenerAllowedSubjectEnv, Value: auditReportStoreAllowedSubject(agent)},
		{Name: findingsListenerAllowedPodPrefixEnv, Value: credentialProxyName(agent) + findingsListenerPodNameSeparator},
	}
}

// findingsListenerSidecarPorts is the listener's port on agent-api-auth.
func findingsListenerSidecarPorts() []corev1.ContainerPort {
	if !findingsListenerRendered() {
		return nil
	}
	return []corev1.ContainerPort{{Name: findingsListenerPortName, ContainerPort: findingsListenerPort}}
}

// findingsListenerBrokerVolumes is the broker's projected token for the
// listener: one audience, so the API server does not accept it as a client
// credential and the listener accepts nothing else. The exec tier drops it
// (credential_proxy_exec_tier.go).
func findingsListenerBrokerVolumes() []corev1.Volume {
	if !findingsListenerRendered() {
		return nil
	}
	return []corev1.Volume{{Name: findingsListenerTokenVolume, VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{
		DefaultMode: ptr.To(findingsListenerTokenMode),
		Sources: []corev1.VolumeProjection{{ServiceAccountToken: &corev1.ServiceAccountTokenProjection{
			Audience: findingsListenerAudience, ExpirationSeconds: ptr.To(findingsListenerTokenExpirationSeconds), Path: findingsListenerTokenFile,
		}}},
	}}}}
}

func findingsListenerBrokerMounts() []corev1.VolumeMount {
	if !findingsListenerRendered() {
		return nil
	}
	return []corev1.VolumeMount{{Name: findingsListenerTokenVolume, MountPath: findingsListenerTokenMountPath, ReadOnly: true}}
}

// findingsListenerBrokerEnv is the listener's address and the read allowlist
// on the broker. No name gives the token's path: the broker holds it as a
// constant.
func findingsListenerBrokerEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	pairs := findingsReadPairs()
	if len(pairs) == 0 {
		return nil
	}
	return []corev1.EnvVar{
		{Name: findingsListenerURLEnv, Value: findingsListenerURL(agent)},
		{Name: findingsReadPairsEnv, Value: strings.Join(pairs, findingsReadPairsSeparator)},
	}
}

// buildFindingsListenerService fronts the listener on the gateway pod.
func buildFindingsListenerService(agent *agentv1alpha1.PlatformAgent) *corev1.Service {
	svc := &corev1.Service{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "Service"},
		ObjectMeta: metav1.ObjectMeta{Name: findingsListenerName(agent), Namespace: agent.Namespace},
		Spec: corev1.ServiceSpec{
			Type:     corev1.ServiceTypeClusterIP,
			Selector: gatewayPodSelector(agent),
			// The target is the port's number, the one the listener binds.
			Ports: []corev1.ServicePort{{
				Name:       findingsListenerPortName,
				Protocol:   corev1.ProtocolTCP,
				Port:       findingsListenerPort,
				TargetPort: intstr.FromInt32(findingsListenerPort),
			}},
		},
	}
	withCommonLabels(svc, agent)
	return svc
}

// findingsListenerIngressRules is the rule <agent>-gateway-netpol carries
// when the allowlist names a pair: the broker's pods, by the selector its
// Deployment's pods carry (credentialProxySelector), to the listener's port,
// and nothing else to it. The exec tier's pods carry another app label and
// are not admitted. The listener verifies the broker's token as well, which
// is the whole control where policies are off or not enforced.
func findingsListenerIngressRules(agent *agentv1alpha1.PlatformAgent) []networkingv1.NetworkPolicyIngressRule {
	if !findingsListenerRendered() {
		return nil
	}
	return []networkingv1.NetworkPolicyIngressRule{{
		From: []networkingv1.NetworkPolicyPeer{{
			PodSelector: &metav1.LabelSelector{MatchLabels: credentialProxySelector(agent)},
		}},
		Ports: []networkingv1.NetworkPolicyPort{tcpPort(findingsListenerPort)},
	}}
}

// reconcileFindingsListener applies the listener's Service when the
// allowlist names a pair. Otherwise it deletes a Service this agent
// controls, so an install whose setting was taken back holds what an install
// that never set it holds.
func (r *PlatformAgentReconciler) reconcileFindingsListener(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	if !findingsListenerRendered() {
		return r.deleteFindingsListenerService(ctx, agent)
	}
	svc := buildFindingsListenerService(agent)
	if err := ctrl.SetControllerReference(agent, svc, r.Scheme); err != nil {
		return fmt.Errorf("failed to set controller reference on findings listener Service %s/%s: %w", svc.Namespace, svc.Name, err)
	}
	if err := r.applyManaged(ctx, agent, svc); err != nil {
		return fmt.Errorf("failed to apply findings listener Service %s/%s: %w", svc.Namespace, svc.Name, err)
	}
	return nil
}

// deleteFindingsListenerService deletes the listener's Service, read first
// and deleted only when this agent controls it. The apply of
// reconcileFindingsListener makes this agent the controller of a same-named
// Service that has none, as the report store's apply does, so such a Service
// that exists while the allowlist names a pair is deleted here too.
func (r *PlatformAgentReconciler) deleteFindingsListenerService(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	key := types.NamespacedName{Namespace: agent.Namespace, Name: findingsListenerName(agent)}
	svc := &corev1.Service{}
	if err := r.Get(ctx, key, svc); err != nil {
		if apierrors.IsNotFound(err) {
			return nil
		}
		return fmt.Errorf("failed to get findings listener Service %s: %w", key, err)
	}
	if !metav1.IsControlledBy(svc, agent) {
		return nil
	}
	if err := r.Delete(ctx, svc); err != nil && !apierrors.IsNotFound(err) {
		return fmt.Errorf("failed to delete findings listener Service %s: %w", key, err)
	}
	return nil
}
