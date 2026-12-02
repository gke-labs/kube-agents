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
	"net"
	"path"
	"strconv"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The console server: serves the console page, hands it the console bus
// credential, and proxies its websocket to the bus on 9222. It is reached with
// `kubectl port-forward svc/<agent>-a2a-console 8080:8080` and nothing else.
// The Service is ClusterIP and the pod's ingress is deny-all, so the only way
// in is the node path the port-forward takes.
const (
	// Release surface, resolved by a2aReleaseImage like the gateway, the
	// worker and the callout (the comment on a2aGatewayImageName says how).
	a2aConsoleImageName   = "a2a-console"
	a2aConsoleImageEnvVar = "A2A_CONSOLE_IMAGE"

	a2aConsoleComponent    = "console"
	a2aConsoleContainer    = "console"
	a2aConsoleNameSuffix   = "-a2a-console"
	a2aConsoleNetpolSuffix = "-a2a-console-netpol"
	// a2aConsoleNetpolComponent labels the console's deny-all NetworkPolicy;
	// derived from a2aConsoleComponent so the two can't drift apart.
	a2aConsoleNetpolComponent = a2aConsoleComponent + "-netpol"

	// Untyped on purpose, like a2aNATSClientPort: the host list wants an int
	// and the container port wants an int32.
	a2aConsolePort       = 8080
	a2aConsolePortName   = "http"
	a2aConsoleHealthPath = "/healthz"

	// One key of the creds Secret, mounted as a directory rather than a
	// subPath so a rotated password reaches the pod.
	a2aConsoleKeyVolume = "console-key"
	a2aConsoleMountDir  = "/var/run/secrets/a2a-console"
	// 0440 with FSGroup below: the kubelet makes the file group-owned by the
	// pod's fsGroup, so UID 1000 reads it and nobody else in the pod exists
	// to.
	a2aConsoleCredsFileMode int32 = 0o440
	a2aConsoleFSGroup       int64 = 1000
	// The container's non-root user. Distinct from a2aConsoleFSGroup only in
	// name: both name UID 1000, one as the process owner and one as the
	// group the kubelet grants the mounted file to.
	a2aConsoleRunAsUser int64 = 1000

	// The Host values the server answers to: the browser's own address bar
	// through the documented port-forward. A different local port is refused
	// with a 421 naming this one, which is cheaper to diagnose than a bus 403.
	a2aConsoleLocalHost    = "localhost"
	a2aConsoleLoopbackHost = "127.0.0.1"
	a2aConsoleHostSep      = ","
	// The console server's own origin as the browser asserts it: plain http,
	// because the browser's end of the port-forward is.
	a2aConsoleOriginScheme = "http://"
	// The bus URL the proxy dials: https, because the websocket listener
	// serves TLS (renderA2ANATSConf), and not wss, because the proxy is an
	// HTTP reverse proxy that upgrades the connection itself.
	a2aConsoleBusScheme = "https://"
	a2aConsoleOriginSep = ", "

	// The binary's environment (a2a/cmd/console).
	a2aConsoleEnvBusURL       = "CONSOLE_BUS_URL"
	a2aConsoleEnvUser         = "CONSOLE_USER"
	a2aConsoleEnvPasswordFile = "CONSOLE_PASSWORD_FILE"
	a2aConsoleEnvAllowedHosts = "CONSOLE_ALLOWED_HOSTS"
	// a2aConsoleMemoryLimitEnvVar carries the container's memory limit in
	// bytes, written by the Downward API from its own limits.memory
	// (a2aConsoleMemoryLimitResource), which the console turns into the Go
	// runtime's soft memory limit (nine tenths of it; an explicit GOMEMLIMIT
	// wins). The same name the chart's web console reads, so the two console
	// binaries share one contract. Read from the container itself so that
	// on Autopilot it is the limit the cluster admitted, a clamp to the
	// request included, rather than a2aConsoleMemoryLimit.
	a2aConsoleMemoryLimitEnvVar   = "WEB_CONSOLE_MEMORY_LIMIT_BYTES"
	a2aConsoleMemoryLimitResource = "limits.memory"

	a2aConsoleReadinessPeriod  = 5
	a2aConsoleReadinessFailure = 3
	a2aConsoleLivenessPeriod   = 10
	a2aConsoleLivenessFailure  = 6
	// Sized for GKE Autopilot without Pod bursting, which sets each limit
	// to its request: the request is what the console then runs under, so
	// it is the figure that has to hold a page served with the bus proxy
	// behind it, and the limit is the room it gets where bursting is on.
	// The requests pair sits in the 1 to 6.5 GiB per vCPU band Autopilot
	// admits unchanged (and above the 50m it raises smaller CPU requests
	// to), so the stored Deployment matches the render on every apply.
	a2aConsoleCPURequest    = "100m"
	a2aConsoleMemoryRequest = "128Mi"
	a2aConsoleMemoryLimit   = "256Mi"
	// A namespace ResourceQuota on limits.cpu refuses a pod with a container
	// that declares no CPU limit, so the console needs one (#3847). Measured
	// over seven days on the dev installs (2026-10-30, 1-minute rates, five
	// next-mode installs): p99 0.4m, peak 10m. A limit only throttles, and a
	// 1-minute rate hides sub-minute bursts, so it takes the band the callout
	// and verifier use rather than a multiple of that near-zero peak.
	a2aConsoleCPULimit = "500m"
)

func a2aConsoleImage() string {
	return a2aReleaseImage(a2aConsoleImageEnvVar, a2aConsoleImageName)
}

func a2aConsoleName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + a2aConsoleNameSuffix
}

func a2aConsoleNetpolName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + a2aConsoleNetpolSuffix
}

// a2aConsoleHosts is what the browser puts in Host through the documented
// port-forward, under either loopback name.
func a2aConsoleHosts() []string {
	port := strconv.Itoa(a2aConsolePort)
	return []string{
		net.JoinHostPort(a2aConsoleLocalHost, port),
		net.JoinHostPort(a2aConsoleLoopbackHost, port),
	}
}

// a2aConsoleOriginList is the nats.conf allowed_origins body: the console
// server's origin as the browser asserts it. The proxy forwards Origin
// unchanged, so this is the list the bus checks.
func a2aConsoleOriginList() string {
	hosts := a2aConsoleHosts()
	quoted := make([]string, 0, len(hosts))
	for _, h := range hosts {
		quoted = append(quoted, strconv.Quote(a2aConsoleOriginScheme+h))
	}
	return strings.Join(quoted, a2aConsoleOriginSep)
}

// a2aNATSWebSocketURL is the bus's websocket listener as the proxy dials it.
// The host is one of the serving certificate's SANs (a2aNATSDNSNames), which
// the proxy verifies against the CA bundle.
func a2aNATSWebSocketURL(agent *agentv1alpha1.PlatformAgent) string {
	return fmt.Sprintf("%s%s.%s.svc:%d", a2aConsoleBusScheme, a2aNATSName(agent), agent.Namespace, a2aNATSWebSocketPort)
}

// buildA2AConsoleDeployment renders the console server.
func buildA2AConsoleDeployment(agent *agentv1alpha1.PlatformAgent) *appsv1.Deployment {
	name := a2aConsoleName(agent)
	selector := map[string]string{"app": name}
	podLabels := a2aLabels(agent, a2aConsoleComponent)
	podLabels["app"] = name

	return &appsv1.Deployment{
		TypeMeta:   metav1.TypeMeta{APIVersion: "apps/v1", Kind: "Deployment"},
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: a2aLabels(agent, a2aConsoleComponent)},
		Spec: appsv1.DeploymentSpec{
			// One. It serves a page to whoever holds a port-forward, and a
			// port-forward picks one pod anyway.
			Replicas: ptr.To(int32(1)),
			// Recreate, as the gateway is: at one replica the RollingUpdate
			// default needs a surge Pod, which can stall under the namespace
			// pod quota (#977, #1267). Set from the first render, because
			// switching an applied Deployment to Recreate later trips the
			// server-defaulted rollingUpdate block (a2aGatewayRecreateStrategyPatch).
			Strategy: appsv1.DeploymentStrategy{Type: appsv1.RecreateDeploymentStrategyType},
			Selector: &metav1.LabelSelector{MatchLabels: selector},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: podLabels},
				Spec: corev1.PodSpec{
					ImagePullSecrets: resolveImagePullSecrets(agent.Spec.Deployment),
					// It never talks to the API server.
					AutomountServiceAccountToken: ptr.To(false),
					SecurityContext: &corev1.PodSecurityContext{
						RunAsNonRoot:   ptr.To(true),
						RunAsUser:      ptr.To(a2aConsoleRunAsUser),
						FSGroup:        ptr.To(a2aConsoleFSGroup),
						SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
					},
					Volumes: []corev1.Volume{{
						Name: a2aConsoleKeyVolume,
						VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{
							SecretName: a2aCredsSecretName(agent),
							// One key out of a Secret that holds every static
							// user's password. TestTheConsoleCredentialVolumeProjectsOneKey
							// pins it. Optional, so a Secret missing the key
							// still lets the pod start: the file is then
							// absent and the server answers /config.json with
							// its designed 503 instead of the pod sitting in
							// ContainerCreating.
							Items: []corev1.KeyToPath{{
								Key:  a2aConsolePasswordKey,
								Path: a2aConsolePasswordKey,
								Mode: ptr.To(a2aConsoleCredsFileMode),
							}},
							Optional: ptr.To(true),
						}},
					},
						// The bus CA the proxy verifies the websocket
						// listener against. Not optional: without it the
						// server refuses to start rather than dial the bus
						// unverified.
						a2aNATSCABundleVolume(agent),
					},
					Containers: []corev1.Container{{
						Name:  a2aConsoleContainer,
						Image: a2aConsoleImage(),
						// The image's WORKDIR is distroless's /home/nonroot,
						// 0700 owned by 65532, and this pod imposes 1000. The
						// server opens everything by absolute path and writes
						// nothing, so "/" is enough (#1259,
						// hardenedSecurityContext()).
						WorkingDir: "/",
						Env: []corev1.EnvVar{
							{Name: a2aConsoleEnvBusURL, Value: a2aNATSWebSocketURL(agent)},
							{Name: a2aConsoleEnvUser, Value: a2aConsoleConfUser},
							{Name: a2aConsoleEnvPasswordFile, Value: path.Join(a2aConsoleMountDir, a2aConsolePasswordKey)},
							{Name: a2aConsoleEnvAllowedHosts, Value: strings.Join(a2aConsoleHosts(), a2aConsoleHostSep)},
							a2aNATSCAFileEnvVar(),
							{Name: a2aConsoleMemoryLimitEnvVar, ValueFrom: &corev1.EnvVarSource{ResourceFieldRef: &corev1.ResourceFieldSelector{
								Resource: a2aConsoleMemoryLimitResource,
							}}},
						},
						Ports: []corev1.ContainerPort{{Name: a2aConsolePortName, ContainerPort: a2aConsolePort}},
						VolumeMounts: []corev1.VolumeMount{{
							Name:      a2aConsoleKeyVolume,
							MountPath: a2aConsoleMountDir,
							ReadOnly:  true,
						}, a2aNATSCABundleMount()},
						// /healthz is the one path the server answers for any
						// Host. The kubelet sends the pod IP, which the Host
						// check would refuse everywhere else.
						ReadinessProbe: &corev1.Probe{
							ProbeHandler: corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{
								Path: a2aConsoleHealthPath, Port: intstr.FromInt32(a2aConsolePort),
							}},
							PeriodSeconds:    a2aConsoleReadinessPeriod,
							FailureThreshold: a2aConsoleReadinessFailure,
						},
						LivenessProbe: &corev1.Probe{
							ProbeHandler: corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{
								Path: a2aConsoleHealthPath, Port: intstr.FromInt32(a2aConsolePort),
							}},
							PeriodSeconds:    a2aConsoleLivenessPeriod,
							FailureThreshold: a2aConsoleLivenessFailure,
						},
						Resources: corev1.ResourceRequirements{
							Requests: corev1.ResourceList{
								corev1.ResourceCPU:    resource.MustParse(a2aConsoleCPURequest),
								corev1.ResourceMemory: resource.MustParse(a2aConsoleMemoryRequest),
							},
							Limits: corev1.ResourceList{
								corev1.ResourceCPU:    resource.MustParse(a2aConsoleCPULimit),
								corev1.ResourceMemory: resource.MustParse(a2aConsoleMemoryLimit),
							},
						},
						SecurityContext: &corev1.SecurityContext{
							AllowPrivilegeEscalation: ptr.To(false),
							ReadOnlyRootFilesystem:   ptr.To(true),
							Capabilities:             &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}},
							SeccompProfile:           &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
						},
					}},
				},
			},
		},
	}
}

// buildA2AConsoleService is what `kubectl port-forward svc/...` names.
func buildA2AConsoleService(agent *agentv1alpha1.PlatformAgent) *corev1.Service {
	name := a2aConsoleName(agent)
	return &corev1.Service{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "Service"},
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: a2aLabels(agent, a2aConsoleComponent)},
		Spec: corev1.ServiceSpec{
			Type:     corev1.ServiceTypeClusterIP,
			Selector: map[string]string{"app": name},
			Ports: []corev1.ServicePort{{
				Name:       a2aConsolePortName,
				Port:       a2aConsolePort,
				TargetPort: intstr.FromInt32(a2aConsolePort),
			}},
		},
	}
}

// buildA2AConsoleNetworkPolicy is deny-all ingress on the console pod. Any pod
// that reached it could GET /config.json and read the console password, so no
// pod reaches it. The port-forward and the kubelet's probes enter from the
// node, which NetworkPolicy doesn't govern, so both still work.
func buildA2AConsoleNetworkPolicy(agent *agentv1alpha1.PlatformAgent) *networkingv1.NetworkPolicy {
	return &networkingv1.NetworkPolicy{
		TypeMeta: metav1.TypeMeta{APIVersion: "networking.k8s.io/v1", Kind: "NetworkPolicy"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aConsoleNetpolName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, a2aConsoleNetpolComponent),
		},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{MatchLabels: map[string]string{"app": a2aConsoleName(agent)}},
			PolicyTypes: []networkingv1.PolicyType{networkingv1.PolicyTypeIngress},
		},
	}
}

// networkPolicyEnforcementAnnotation is the record an install leaves on its
// PlatformAgent of whether the cluster enforces NetworkPolicy: the Terraform
// composition (which install.sh runs) stamps absent-accepted from what it read
// of the cluster when the install proceeded onto one that enforces none, and a
// direct Helm install can set it through platformAgent.annotations.
const (
	networkPolicyEnforcementAnnotation = "kubeagents.x-k8s.io/network-policy-enforcement"
	networkPolicyAbsentAccepted        = "absent-accepted"
)

// a2aConsoleCondition says on the PlatformAgent why the A2A console isn't
// run; absent while it is.
const (
	a2aConsoleCondition                   = "A2AConsole"
	a2aConsoleReasonNetworkPolicyRequired = "NetworkPolicyNotEnforced"
)

// a2aConsoleRefused is whether the install is recorded as running on a
// cluster that enforces no NetworkPolicy. The A2A console requires
// NetworkPolicy enforcement, so on such an install the operator runs no
// console server and the bus accepts no console login (consoleLoginWithheld;
// the name stays reserved). The
// value is read trimmed and case-blind, as the operator reads its other
// annotations.
func a2aConsoleRefused(agent *agentv1alpha1.PlatformAgent) bool {
	return strings.EqualFold(strings.TrimSpace(agent.Annotations[networkPolicyEnforcementAnnotation]), networkPolicyAbsentAccepted)
}

// a2aConsoleRefusedMessage is the A2AConsole condition's message.
func a2aConsoleRefusedMessage() string {
	return fmt.Sprintf("the A2A console requires NetworkPolicy enforcement, and this PlatformAgent records %s: %s, so the console isn't run; "+
		"enforce NetworkPolicy on the cluster (Dataplane V2 or Calico) and re-run the installer, which clears the record, to run it again",
		networkPolicyEnforcementAnnotation, networkPolicyAbsentAccepted)
}

// reconcileA2AConsole applies the console server. Its fence is applied by
// reconcileA2ANetworkFences with the bus's and the sessions', so that it
// holds through the skew freeze like they do. On an install that enforces no
// NetworkPolicy (a2aConsoleRefused) it removes the console server it owns
// instead, and applies none.
func (r *PlatformAgentReconciler) reconcileA2AConsole(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	if a2aConsoleRefused(agent) {
		return r.removeA2AConsole(ctx, agent)
	}
	for _, obj := range []client.Object{
		buildA2AConsoleDeployment(agent),
		buildA2AConsoleService(agent),
	} {
		if err := ctrl.SetControllerReference(agent, obj, r.Scheme); err != nil {
			return err
		}
		if err := r.applyManaged(ctx, agent, obj); err != nil {
			return fmt.Errorf("failed to apply A2A console %T: %w", obj, err)
		}
	}
	return nil
}

// removeA2AConsole deletes the console server's Deployment and Service when
// this PlatformAgent controls them; one it doesn't control is left alone.
func (r *PlatformAgentReconciler) removeA2AConsole(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	for _, obj := range []client.Object{&appsv1.Deployment{}, &corev1.Service{}} {
		err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aConsoleName(agent)}, obj)
		switch {
		case apierrors.IsNotFound(err):
			continue
		case err != nil:
			return fmt.Errorf("failed to read A2A console %T: %w", obj, err)
		}
		if !metav1.IsControlledBy(obj, agent) {
			continue
		}
		if err := r.Delete(ctx, obj); err != nil && !apierrors.IsNotFound(err) {
			return fmt.Errorf("failed to remove A2A console %T: %w", obj, err)
		}
	}
	return nil
}

// syncA2AConsole writes the A2AConsole condition: False, with the reason,
// while the console is refused (a2aConsoleRefused), and removed otherwise. A
// Warning event goes out once, when the condition is first stored.
func (r *PlatformAgentReconciler) syncA2AConsole(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	if !a2aConsoleRefused(agent) {
		if meta.RemoveStatusCondition(&agent.Status.Conditions, a2aConsoleCondition) {
			return r.Status().Update(ctx, agent)
		}
		return nil
	}
	msg := a2aConsoleRefusedMessage()
	prior := meta.FindStatusCondition(agent.Status.Conditions, a2aConsoleCondition)
	first := prior == nil || prior.Reason != a2aConsoleReasonNetworkPolicyRequired || prior.Message != msg
	if !meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type: a2aConsoleCondition, Status: metav1.ConditionFalse, Reason: a2aConsoleReasonNetworkPolicyRequired,
		Message: msg, ObservedGeneration: agent.Generation,
	}) {
		return nil
	}
	if err := r.Status().Update(ctx, agent); err != nil {
		return err
	}
	if first {
		r.recordEvent(agent, "Warning", a2aConsoleReasonNetworkPolicyRequired, msg)
	}
	return nil
}
