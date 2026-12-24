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
	"path"
	"strconv"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	policyv1 "k8s.io/api/policy/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/apimachinery/pkg/util/validation"
	"k8s.io/apimachinery/pkg/util/validation/field"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The exec pods' ephemeral storage, their own and not the broker's (5Gi state,
// 2Gi /tmp, 8Gi limit). An exec command's output is held in memory, its
// TMPDIR is on the state volume, and its gcloud writes no log files
// (GCLOUD_FILE_LOGGING_OFF_ENV in credential_proxy.py), so the state volume
// holds the command HOME (gcloud's config, kubectl's discovery cache: about
// 0.3MiB a cluster, 1.9MiB with the OpenAPI schemas), the kubeconfigs and
// the commands' TMPDIR.
// Measured at the 8-slot cap with file logging on, gcloud's logs alone grew
// about 386KiB a command, some 3.3GiB a day (#4536); with it off the volume
// stays at the HOME's size. /tmp holds only Envoy's rendered config. The
// limit holds both caps and leaves the rest for the writable layer and the
// logs. Fixed, as cpu and
// memory are: an override of the broker's ephemeral-storage does not reach
// the tier.
const (
	credentialProxyExecTierStateSizeLimit        = "1Gi"
	credentialProxyExecTierTmpSizeLimit          = "256Mi"
	credentialProxyExecTierEphemeralStorageLimit = "2Gi"
)

// The exec pods' readiness probe, tighter than the stateful broker's (10s
// period, 5s timeout, 3 failures). A draining exec pod answers /healthz with
// 503 (HEALTHZ_DRAINING_PAYLOAD in credential_proxy.py), at once, so three
// failures 3s apart take it out of its Service in about 9s: at one replica a
// caller's connect then fails over to the stateful broker instead of reading
// `draining` until the replacement is Ready. Three failures, not one, so a
// single slow probe on a healthy pod does not eject it: at one replica an
// ApiSession whose connect fails stays on the stateful broker for the rest of
// the session (credential_proxy_client.py), and CredentialProxyExecReady would
// flip on each miss. The 2s timeout is ample for a handler that returns a
// constant. The stateful broker keeps its own 5s/10s/5s/3 probe (under
// sizingProfile: auto it uses active-standby RollingUpdate on :8766 handoff).
const (
	credentialProxyExecTierReadinessPeriodSeconds    int32 = 3
	credentialProxyExecTierReadinessTimeoutSeconds   int32 = 2
	credentialProxyExecTierReadinessFailureThreshold int32 = 3
)

// How long an exec pod may take to stop (credential-broker-exec-tier.md §9
// step 0). RollingUpdate keeps another replica serving while one rolls, so the
// exec role drains for as long as the longest command it admits
// (EXEC_SHUTDOWN_DRAIN_SECONDS, 360s, in credential_proxy.py), not for the
// broker's bounded drain. tests/test_credential_proxy_drain_budget.py holds
// these against the runtime's and the entrypoint's figures.
const (
	// The longest a command may run: credential_proxy.py's --timeout-seconds
	// default, which no install can change, because the operator reserves
	// CREDENTIAL_PROXY_TIMEOUT_SECONDS.
	credentialProxyCommandTimeoutSeconds int64 = 300
	// How long a request may wait for a command slot (credential_proxy.py's
	// COMMAND_SLOT_WAIT_SECONDS). The drain does not refuse a request already
	// waiting, so one queued at SIGTERM can be admitted and run for the whole
	// timeout.
	credentialProxyCommandSlotWaitSeconds int64 = 60
	// What the stop does after the drain: the runtime's 5s end wait for the
	// commands it ended, the entrypoint's poll, and its kill of Envoy
	// (EXEC_RUNTIME_DRAIN_SECONDS, 370s, in deploy/shared/start-services.sh).
	credentialProxyExecTierStopMarginSeconds int64 = 20
	// The kubelet's wait between SIGTERM and SIGKILL for an exec pod: the
	// timeout, the slot wait and the margin. A literal, so the drain-budget
	// test reads the value that ships; TestTheExecTierHoldsItsLongestCommand
	// holds it to the sum. An idle exec pod still exits after its 3s settle.
	credentialProxyExecTierTerminationGraceSeconds int64 = 380
)

// The exec tier (docs/designs/credential-broker-exec-tier.md §3.3, names in
// §12): stateless broker replicas beside the stateful broker, serving /v1/exec
// and /v1/gcp/ only. Every name the tier renders is derived here.
const (
	credentialProxyExecTierSuffix         = "-credential-proxy-exec-tier"          // #nosec G101 -- Resource name suffix, not a credential
	credentialProxyExecTierComponent      = "credential-proxy-exec-tier"           // #nosec G101 -- Label value, not a credential
	credentialProxyExecTierReplicasSuffix = "-credential-proxy-exec-tier-replicas" // #nosec G101 -- Resource name suffix, not a credential
	// The ConfigMap's key and where its directory is mounted. A directory
	// mount, not a SubPath one: the kubelet refreshes a directory mount when
	// the ConfigMap changes, so a scale change reaches the running pods
	// without a new pod template (§3.5).
	credentialProxyExecTierReplicasKey       = "replicas"                            // #nosec G101 -- ConfigMap key, not a credential
	credentialProxyExecTierReplicasMountPath = "/etc/credential-proxy-exec-tier"     // #nosec G101 -- Mount path, not a credential
	credentialProxyExecTierReplicasVolume    = "credential-proxy-exec-tier-replicas" // #nosec G101 -- Volume name, not a credential
	credentialProxyExecTierReplicasFileEnv   = "CREDENTIAL_PROXY_EXEC_REPLICAS_FILE" // #nosec G101 -- Environment variable name, not a credential
	credentialProxyRoleEnv                   = "CREDENTIAL_PROXY_ROLE"               // #nosec G101 -- Environment variable name, not a credential
	credentialProxyExecRole                  = "exec"
	// Requests equal limits on every cluster mode (§3.3): the 2Gi request is
	// the floor of §4.2's admission rule, and the CPU request reserves the two
	// cores §8.4 plans with. There is no override field.
	credentialProxyExecTierCPU    = "2"
	credentialProxyExecTierMemory = "2Gi"
	// A PodDisruptionBudget only from two replicas: at one, maxUnavailable 1
	// guards nothing, and the tier being off means callers use the stateful
	// broker. The same maxUnavailable bounds the Deployment's rollout.
	credentialProxyExecTierPDBMinReplicas = 2
	credentialProxyExecTierMaxUnavailable = 1
	// The broker container's request port name, which the Service targets.
	credentialProxyExecTierPortName = "cred-proxy"
	labelAppKey                     = "app"
	labelComponentKey               = "kubeagents.x-k8s.io/component"
	// The tier's Service name and its `app` label value are the agent's name
	// and the suffix, and both are capped at 63 characters, so with the tier
	// on the agent's name is capped at 63 minus the suffix.
	credentialProxyExecTierMaxAgentName       = validation.DNS1035LabelMaxLength - len(credentialProxyExecTierSuffix)
	credentialProxyExecTierNameRefusalFmt     = "the agent's name %q is %d characters; with spec.deployment.credentialProxy.exec.replicas above 0 it must be at most %d, so <name>%s fits the 63-character Service name and label value. Rename the agent, or set exec.replicas to 0"
	conditionReasonInvalidCredentialProxyExec = "InvalidCredentialProxyExec"
	invalidExecTierReplicasMsgFmt             = "Invalid spec.deployment.credentialProxy.exec.replicas (%s); the exec tier is not rendered, and every command goes to the stateful broker until it is corrected"
	// The broker's token for the github-token-minter: a projected
	// ServiceAccount token, so the by-source Secret filter keeps it, and the
	// exec role has no use for it (no TOKEN_BROKER_URL, and the minter's
	// NetworkPolicy admits only pods with has-credential-proxy). Dropped by
	// name; the broker's volume and mount use the same constant. Named without
	// credential words, which gosec's G101 reads as a hardcoded credential.
	brokerMinterVolume       = "credential-proxy-ksa-token"
	execTierDroppedMinterEnv = "KSA_TOKEN_FILE"
	// The callers' address for the tier (§12): the sandbox and the session
	// pods read CREDENTIAL_PROXY_EXEC_URL; the A2A gateway reads its own
	// name and passes the URL to the session pods it spawns.
	credentialProxyExecURLEnv    = "CREDENTIAL_PROXY_EXEC_URL"     // #nosec G101 -- Environment variable name, not a credential
	a2aCredentialProxyExecURLEnv = "A2A_CREDENTIAL_PROXY_EXEC_URL" // #nosec G101 -- Environment variable name, not a credential
)

// credentialProxyExecTierEnvDropped names the broker env the exec tier does
// not carry: the routes that read it are refused on an exec pod (§12), and
// the relays are not started there.
var credentialProxyExecTierEnvDropped = map[string]bool{
	"TOKEN_BROKER_URL":       true,
	execTierDroppedMinterEnv: true,
	// The minter's organization: only the minter routes read it, and they
	// are the stateful broker's.
	"GITHUB_ORG":                    true,
	"GOOGLE_CHAT_PROJECT_ID":        true,
	googleChatServiceAccountEnvVar:  true,
	"GOOGLE_CHAT_SUBSCRIPTION_NAME": true,
	// The audit-report store's address, token file and profiles
	// (audit_report_store.go): the store routes are the stateful broker's.
	auditReportStoreURLEnv:       true,
	auditReportStoreTokenFileEnv: true,
	auditReportProfilesEnv:       true,
	// The A2A gateway's Chat relay settings: the exec tier runs no relay, and
	// a subscription change must not roll every exec replica.
	a2aGoogleChatSubscriptionEnvVar:      true,
	credentialProxyA2AChatAudienceEnvVar: true,
	// The Teams inbound receiver's audience: the intake is the stateful
	// broker's route, so an exec pod confers no teams-inbound role. Its
	// callers binding stays, holding the receiver's account to its audience.
	credentialProxyTeamsInboundAudienceEnvVar: true,
	credentialProxyStandbyEnv:                 true,
	credentialProxyControlFileEnv:             true,
	credentialProxyPeerHealthURLEnv:           true,
	// Not CREDENTIAL_PROXY_A2A_CHAT_CALLERS: the exec tier inherits the
	// allowed callers, the A2A gateway among them on every install, and
	// the binding is what holds that account to the a2a-chat audience. The
	// exec tier confers no a2a-chat role, so there it is refused every
	// audience. The value changes only when the allowed callers do (#6090).
	// The A2A report reader's audience: the store routes are the stateful
	// broker's, so an exec pod confers no a2a-reports role. Its callers
	// binding stays, holding the gateway's account to its own audiences.
	credentialProxyA2AReportsAudienceEnvVar: true,
	// The Teams caller word gates the Teams relay routes, which an exec pod
	// refuses anyway; moving Teams between the gateway and Hermes must not roll
	// every exec replica.
	credentialProxyTeamsA2ACallerEnvVar: true,
	// The table of streams for findings writes: an exec pod answers each
	// findings path 404 and relays no write, so it gets no copy.
	credentialProxyFindingsWriteStreamsEnv: true,
	// The broker's revocation process (credential_proxy_session_revocations.go):
	// start-services.sh runs it in the broker role only, and an exec pod
	// carries no bus token for it.
	credentialProxySessionRevocationsEnvVar: true,
	credentialProxyTaskRevocationsEnvVar:    true,
	credentialProxyNATSURLEnvVar:            true,
	a2aNATSCAFileEnv:                        true,
	a2aBusUserEnv:                           true,
	a2aBusTokenFileEnv:                      true,
	// The schedule tool's switch: its calls relay through the revocation
	// process, which an exec pod doesn't run.
	a2aMintRunClaimsEnvVar: true,
	// The external MCP server list: the relay is the stateful broker's, and
	// an exec pod mounts no credential of a server.
	externalMCPServersEnv: true,
}

func credentialProxyExecTierName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + credentialProxyExecTierSuffix
}

func credentialProxyExecTierReplicasName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + credentialProxyExecTierReplicasSuffix
}

// credentialProxyExecTierSelector is the tier's own selector. It does not
// match credentialProxySelector, so the stateful broker's Service does not
// send chat and workspace calls to an exec pod, and the reverse.
func credentialProxyExecTierSelector(agent *agentv1alpha1.PlatformAgent) map[string]string {
	return map[string]string{
		labelAppKey:       credentialProxyExecTierName(agent),
		labelComponentKey: credentialProxyExecTierComponent,
	}
}

// credentialProxyExecTierReplicas is spec.deployment.credentialProxy.exec.replicas,
// with unset as 0.
func credentialProxyExecTierReplicas(agent *agentv1alpha1.PlatformAgent) int32 {
	d := agent.Spec.Deployment
	if d == nil || d.CredentialProxy == nil || d.CredentialProxy.Exec == nil || d.CredentialProxy.Exec.Replicas == nil {
		return 0
	}
	return *d.CredentialProxy.Exec.Replicas
}

// ValidateCredentialProxyExec refuses an agent name too long for the tier's
// objects while the tier is on. The admission webhook calls it at apply, and
// the reconciler before rendering the tier, because the chart installs with
// the webhook off.
func ValidateCredentialProxyExec(agent *agentv1alpha1.PlatformAgent, path *field.Path) field.ErrorList {
	if credentialProxyExecTierReplicas(agent) <= 0 || len(agent.Name) <= credentialProxyExecTierMaxAgentName {
		return nil
	}
	return field.ErrorList{field.Invalid(path, agent.Name, fmt.Sprintf(credentialProxyExecTierNameRefusalFmt,
		agent.Name, len(agent.Name), credentialProxyExecTierMaxAgentName, credentialProxyExecTierSuffix))}
}

// credentialProxyExecTierEnabled reports whether the tier renders, and with it
// whether callers get its URL and an egress peer to it: a positive count, and
// an agent name the tier's objects fit.
func credentialProxyExecTierEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	return credentialProxyExecTierReplicas(agent) > 0 && len(ValidateCredentialProxyExec(agent, nil)) == 0
}

// credentialProxyExecTierURL is the exec Service's address, for the callers'
// CREDENTIAL_PROXY_EXEC_URL.
func credentialProxyExecTierURL(agent *agentv1alpha1.PlatformAgent) string {
	return fmt.Sprintf("http://%s.%s.svc.cluster.local:%d",
		credentialProxyExecTierName(agent), agent.Namespace, credentialProxyPort)
}

// credentialProxyExecTierPodPeer selects the tier's pods in the agent's
// namespace, for a caller's egress rule in that namespace.
func credentialProxyExecTierPodPeer(agent *agentv1alpha1.PlatformAgent) networkingv1.NetworkPolicyPeer {
	return networkingv1.NetworkPolicyPeer{PodSelector: &metav1.LabelSelector{MatchLabels: credentialProxyExecTierSelector(agent)}}
}

// credentialProxyExecTierResources is the broker container's resources with
// cpu and memory fixed at the tier's figures on both sides, and
// ephemeral-storage at the tier's own limit: a namespace quota on
// ephemeral-storage refuses a pod that declares none.
func credentialProxyExecTierResources(broker corev1.ResourceRequirements) corev1.ResourceRequirements {
	out := corev1.ResourceRequirements{Requests: corev1.ResourceList{}, Limits: corev1.ResourceList{}}
	for name, q := range broker.Requests {
		out.Requests[name] = q.DeepCopy()
	}
	for name, q := range broker.Limits {
		out.Limits[name] = q.DeepCopy()
	}
	for _, list := range []corev1.ResourceList{out.Requests, out.Limits} {
		list[corev1.ResourceCPU] = resource.MustParse(credentialProxyExecTierCPU)
		list[corev1.ResourceMemory] = resource.MustParse(credentialProxyExecTierMemory)
	}
	// The broker's request (withEphemeralStorageRequest, or its override's)
	// follows the tier's limit.
	out.Limits[corev1.ResourceEphemeralStorage] = resource.MustParse(credentialProxyExecTierEphemeralStorageLimit)
	if _, ok := out.Requests[corev1.ResourceEphemeralStorage]; ok {
		out.Requests[corev1.ResourceEphemeralStorage] = resource.MustParse(credentialProxyExecTierEphemeralStorageLimit)
	}
	return out
}

// credentialProxyExecTierLimitBytes is a size, in bytes, for the broker's
// watermark gate (credentialProxyStateLimitEnv, credentialProxyTmpLimitEnv).
func credentialProxyExecTierLimitBytes(size string) string {
	q := resource.MustParse(size)
	return strconv.FormatInt(q.Value(), 10)
}

// buildCredentialProxyExecTierDeployment derives the tier's Deployment from the
// stateful broker's, as rendered for this reconcile, so the image, the policy,
// the caller authentication and the profile identities stay the same on both.
// What differs:
//   - its own name, selector and labels, without has-credential-proxy, which
//     opens the github-token-minter to a pod;
//   - the replica count and RollingUpdate with maxUnavailable 1 and maxSurge
//     0: no exec call keeps state across calls, a second replica serves while
//     one rolls, and a rollout needs no surge Pod. A stopping pod keeps its cpu
//     and quota until it exits, so a step whose replacement has no room waits
//     for it. A stopping pod fails its readiness probe and leaves the Service
//     in about 9s (credentialProxyExecTierReadinessPeriodSeconds and the
//     threshold), so at one replica callers fall back to the stateful broker
//     until the replacement is Ready;
//   - the grace period (credentialProxyExecTierTerminationGraceSeconds): the
//     exec role drains on SIGTERM for as long as the longest command it
//     admits, not for the broker's bounded drain;
//   - CREDENTIAL_PROXY_ROLE=exec, and the replica count mounted from the
//     ConfigMap;
//   - cpu, memory and ephemeral-storage fixed at the tier's figures, its own
//     state and /tmp emptyDir caps (credentialProxyExecTierStateSizeLimit),
//     the watermark gate's two limits set to those caps, and the slot cap pinned
//     to credentialProxyMaxConcurrentCommands ("8") so stateful sizing-profile
//     steps do not roll fixed-2Gi exec pods unnecessarily;
//   - no Secret: no Secret-backed volume (forge credentials and CA bundles
//     included) and no env read from one (chat, Teams and plugin credentials),
//     dropped by source rather than by name so a Secret the broker gains later
//     does not reach N exec pods; and no forge, relay or workspace settings.
//     Two Secret volumes are kept, by name. The outbound proxy's CA bundle
//     (outboundCAVolumeName): it holds public certificates, the exec pod
//     keeps the proxy variables, and a brokered command sent through a proxy
//     that re-signs HTTPS fails on the certificate without it. And the
//     profile identity map (profileIdentitiesVolumeName), which names
//     ServiceAccounts and which an exec pod binds profile callers to;
//   - no github-token-minter token, which is projected rather than a Secret.
func buildCredentialProxyExecTierDeployment(agent *agentv1alpha1.PlatformAgent, broker *appsv1.Deployment) *appsv1.Deployment {
	dep := broker.DeepCopy()
	dep.Spec.Template.Spec.TerminationGracePeriodSeconds = ptr.To(credentialProxyExecTierTerminationGraceSeconds)
	name := credentialProxyExecTierName(agent)
	selector := credentialProxyExecTierSelector(agent)
	dep.ObjectMeta = metav1.ObjectMeta{Name: name, Namespace: agent.Namespace}
	withCommonLabels(dep, agent)
	dep.Labels[labelAppKey] = name
	dep.Spec.Replicas = ptr.To(credentialProxyExecTierReplicas(agent))
	dep.Spec.Strategy = appsv1.DeploymentStrategy{
		Type: appsv1.RollingUpdateDeploymentStrategyType,
		RollingUpdate: &appsv1.RollingUpdateDeployment{
			MaxUnavailable: ptr.To(intstr.FromInt32(credentialProxyExecTierMaxUnavailable)),
			// Set, because the API server would default it to 25% and so ask
			// for a surge pod on every rollout.
			MaxSurge: ptr.To(intstr.FromInt32(0)),
		},
	}
	dep.Spec.Selector = &metav1.LabelSelector{MatchLabels: selector}

	podLabels := commonLabels(agent)
	for k, v := range selector {
		podLabels[k] = v
	}
	dep.Spec.Template.Labels = podLabels
	delete(dep.Spec.Template.Annotations, secretEnvHashAnnotation)
	delete(dep.Spec.Template.Annotations, credentialProxyTemplateHashAnnotation)

	// The audit-report store's token goes too: a projected ServiceAccount
	// token, which the by-source filter keeps, and an exec pod runs brokered
	// commands and never calls the store.
	// So do the bus token and CA of the broker's revocation process
	// (credential_proxy_session_revocations.go): an exec pod runs none.
	dropped := map[string]bool{brokerMinterVolume: true, auditReportStoreTokenVolume: true,
		a2aBusTokenVolume: true, a2aBrokerTaskEndsTokenVolume: true, a2aNATSCABundleVolumeName: true}
	// Two Secrets stay: the outbound CA, and the profile identity map, which
	// names ServiceAccounts and holds no credential, and which an exec pod
	// verifies a profile caller's task credential against as the broker does.
	for _, v := range dep.Spec.Template.Spec.Volumes {
		if volumeHoldsSecret(v) && v.Name != outboundCAVolumeName && v.Name != profileIdentitiesVolumeName {
			dropped[v.Name] = true
		}
	}
	forgeEnv := map[string]bool{}
	for _, e := range buildVCSForgesEnv(agent) {
		forgeEnv[e.Name] = true
	}
	// By path, because the forge configuration is a SubPath of the policy
	// volume, which the exec pod keeps.
	forgeMounts := map[string]bool{}
	for _, m := range buildVCSForgesVolumeMounts(agent) {
		forgeMounts[m.MountPath] = true
	}

	spec := &dep.Spec.Template.Spec
	volumes := spec.Volumes[:0]
	for _, v := range spec.Volumes {
		if dropped[v.Name] {
			continue
		}
		// The tier's own caps (credentialProxyExecTierStateSizeLimit): the
		// broker's are sized for its vcs scratch, which an exec pod never
		// holds.
		if v.EmptyDir != nil {
			switch v.Name {
			case credentialProxyStateVolumeName:
				v.EmptyDir.SizeLimit = ptr.To(resource.MustParse(credentialProxyExecTierStateSizeLimit))
			case credentialProxyTmpVolumeName:
				v.EmptyDir.SizeLimit = ptr.To(resource.MustParse(credentialProxyExecTierTmpSizeLimit))
			}
		}
		volumes = append(volumes, v)
	}
	spec.Volumes = append(volumes, corev1.Volume{
		Name: credentialProxyExecTierReplicasVolume,
		VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
			LocalObjectReference: corev1.LocalObjectReference{Name: credentialProxyExecTierReplicasName(agent)},
		}},
	})

	for i := range spec.Containers {
		c := &spec.Containers[i]
		if c.Name != credentialProxyContainerName {
			continue
		}
		if c.ReadinessProbe != nil {
			c.ReadinessProbe.PeriodSeconds = credentialProxyExecTierReadinessPeriodSeconds
			c.ReadinessProbe.TimeoutSeconds = credentialProxyExecTierReadinessTimeoutSeconds
			c.ReadinessProbe.FailureThreshold = credentialProxyExecTierReadinessFailureThreshold
		}
		env := c.Env[:0]
		for _, e := range c.Env {
			if forgeEnv[e.Name] || credentialProxyExecTierEnvDropped[e.Name] || e.Name == credentialProxyRoleEnv {
				continue
			}
			if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil {
				continue
			}
			// The watermark gate measures each scratch volume against the
			// figure the kubelet evicts it on: the tier's own caps, and the
			// slot cap stays at credentialProxyMaxConcurrentCommands ("8") on fixed 2Gi.
			switch e.Name {
			case credentialProxyStateLimitEnv:
				e.Value = credentialProxyExecTierLimitBytes(credentialProxyExecTierStateSizeLimit)
			case credentialProxyTmpLimitEnv:
				e.Value = credentialProxyExecTierLimitBytes(credentialProxyExecTierTmpSizeLimit)
			case credentialProxyMaxConcurrentCommandsEnv:
				e.Value = credentialProxyMaxConcurrentCommands
			}
			env = append(env, e)
		}
		c.Env = append(env,
			corev1.EnvVar{Name: credentialProxyRoleEnv, Value: credentialProxyExecRole},
			corev1.EnvVar{Name: credentialProxyExecTierReplicasFileEnv, Value: path.Join(credentialProxyExecTierReplicasMountPath, credentialProxyExecTierReplicasKey)},
		)
		envFrom := c.EnvFrom[:0]
		for _, src := range c.EnvFrom {
			if src.SecretRef == nil {
				envFrom = append(envFrom, src)
			}
		}
		c.EnvFrom = envFrom
		mounts := c.VolumeMounts[:0]
		for _, m := range c.VolumeMounts {
			// The external MCP server list is a SubPath of the policy volume
			// too; its credentials are Secret volumes, dropped by source.
			if !dropped[m.Name] && !forgeMounts[m.MountPath] && m.MountPath != externalMCPServersMountPath {
				mounts = append(mounts, m)
			}
		}
		c.VolumeMounts = append(mounts, corev1.VolumeMount{
			Name: credentialProxyExecTierReplicasVolume, MountPath: credentialProxyExecTierReplicasMountPath, ReadOnly: true,
		})
		c.Resources = credentialProxyExecTierResources(c.Resources)
	}
	return dep
}

func buildCredentialProxyExecTierService(agent *agentv1alpha1.PlatformAgent) *corev1.Service {
	svc := &corev1.Service{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "Service"},
		ObjectMeta: metav1.ObjectMeta{Name: credentialProxyExecTierName(agent), Namespace: agent.Namespace},
		Spec: corev1.ServiceSpec{
			Selector: credentialProxyExecTierSelector(agent),
			Ports: []corev1.ServicePort{{
				Name:       credentialProxyExecTierPortName,
				Port:       credentialProxyPort,
				TargetPort: intstr.FromString(credentialProxyExecTierPortName),
			}},
		},
	}
	withCommonLabels(svc, agent)
	return svc
}

// volumeHoldsSecret reports whether a volume's content comes from a Secret,
// directly or as a projected source.
func volumeHoldsSecret(v corev1.Volume) bool {
	if v.Secret != nil {
		return true
	}
	if v.Projected != nil {
		for _, src := range v.Projected.Sources {
			if src.Secret != nil {
				return true
			}
		}
	}
	return false
}

// buildCredentialProxyExecTierReplicasConfigMap holds the replica count the
// exec pods read on each admission request (§3.5).
func buildCredentialProxyExecTierReplicasConfigMap(agent *agentv1alpha1.PlatformAgent) *corev1.ConfigMap {
	cm := &corev1.ConfigMap{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{Name: credentialProxyExecTierReplicasName(agent), Namespace: agent.Namespace},
		Data: map[string]string{
			credentialProxyExecTierReplicasKey: strconv.Itoa(int(credentialProxyExecTierReplicas(agent))),
		},
	}
	withCommonLabels(cm, agent)
	return cm
}

// buildCredentialProxyExecTierPDB guards voluntary evictions such as a node
// drain at two replicas or more; a rollout is RollingUpdate's job. AlwaysAllow,
// because a replica that is not Ready serves nothing, so holding its eviction
// only holds the drain.
func buildCredentialProxyExecTierPDB(agent *agentv1alpha1.PlatformAgent) *policyv1.PodDisruptionBudget {
	alwaysAllow := policyv1.AlwaysAllow
	pdb := &policyv1.PodDisruptionBudget{
		TypeMeta:   metav1.TypeMeta{APIVersion: "policy/v1", Kind: "PodDisruptionBudget"},
		ObjectMeta: metav1.ObjectMeta{Name: credentialProxyExecTierName(agent), Namespace: agent.Namespace},
		Spec: policyv1.PodDisruptionBudgetSpec{
			MaxUnavailable:             ptr.To(intstr.FromInt32(credentialProxyExecTierMaxUnavailable)),
			Selector:                   &metav1.LabelSelector{MatchLabels: credentialProxyExecTierSelector(agent)},
			UnhealthyPodEvictionPolicy: &alwaysAllow,
		},
	}
	withCommonLabels(pdb, agent)
	return pdb
}

// buildCredentialProxyExecTierNetworkPolicy admits the tier's callers (§3.3):
// the sandbox, the session pods under the session pods' cluster view, and the profile
// namespace while there is a profile caller, on the credentialed port; and the
// metrics port to Managed Prometheus and, where it is set, the operator. No
// gateway and no agent pod: neither calls /v1/exec.
func buildCredentialProxyExecTierNetworkPolicy(agent *agentv1alpha1.PlatformAgent, operatorNamespace string, profiles credentialProxyProfileConfig) *networkingv1.NetworkPolicy {
	tcp := corev1.ProtocolTCP
	callers := []networkingv1.NetworkPolicyPeer{
		{PodSelector: &metav1.LabelSelector{MatchLabels: shellSandboxSelector(agent)}},
	}
	if a2aSessionClusterViewEnabled(agent) {
		callers = append(callers, networkingv1.NetworkPolicyPeer{PodSelector: &metav1.LabelSelector{MatchLabels: a2aSessionPodSelector()}})
	}
	if profiles.enabled() {
		callers = append(callers, credentialProxyProfilePeer(agent))
	}
	np := &networkingv1.NetworkPolicy{
		TypeMeta:   metav1.TypeMeta{APIVersion: "networking.k8s.io/v1", Kind: "NetworkPolicy"},
		ObjectMeta: metav1.ObjectMeta{Name: credentialProxyExecTierName(agent), Namespace: agent.Namespace},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{MatchLabels: credentialProxyExecTierSelector(agent)},
			PolicyTypes: []networkingv1.PolicyType{networkingv1.PolicyTypeIngress},
			Ingress: []networkingv1.NetworkPolicyIngressRule{
				{
					From: callers,
					Ports: []networkingv1.NetworkPolicyPort{{
						Protocol: &tcp,
						Port:     ptr.To(intstr.FromInt32(credentialProxyPort)),
					}},
				},
				{
					From: []networkingv1.NetworkPolicyPeer{{
						NamespaceSelector: &metav1.LabelSelector{
							MatchLabels: map[string]string{labelMetadataName: gmpNamespace},
						},
					}},
					Ports: []networkingv1.NetworkPolicyPort{tcpPort(credentialProxyMetricsPort)},
				},
			},
		},
	}
	if rule, ok := operatorMetricsIngressRule(operatorNamespace, credentialProxyMetricsPort); ok {
		np.Spec.Ingress = append(np.Spec.Ingress, rule)
	}
	withCommonLabels(np, agent)
	return np
}

// reconcileCredentialProxyExecTier applies the tier at a positive replica
// count and removes it at 0. broker is the stateful broker's Deployment as
// this reconcile rendered it.
func (r *PlatformAgentReconciler) reconcileCredentialProxyExecTier(ctx context.Context, agent *agentv1alpha1.PlatformAgent, broker *appsv1.Deployment, profiles credentialProxyProfileConfig) error {
	replicas := credentialProxyExecTierReplicas(agent)
	if errs := ValidateCredentialProxyExec(agent, nil); len(errs) > 0 {
		// Refused: rendered as off, and said so. The objects could not be
		// created under a name past 63 characters anyway.
		logf.FromContext(ctx).Info("refusing spec.deployment.credentialProxy.exec.replicas; the exec tier is not rendered",
			"name", agent.Name, "namespace", agent.Namespace, "refusal", errs[0].Detail)
		r.recordEvent(agent, corev1.EventTypeWarning, conditionReasonInvalidCredentialProxyExec, errs[0].Detail)
		replicas = 0
	}
	if replicas <= 0 {
		return r.removeCredentialProxyExecTier(ctx, agent)
	}
	pdb := buildCredentialProxyExecTierPDB(agent)
	objs := []client.Object{
		buildCredentialProxyExecTierReplicasConfigMap(agent),
		buildCredentialProxyExecTierService(agent),
		buildCredentialProxyExecTierNetworkPolicy(agent, r.OperatorNamespace, profiles),
		buildCredentialProxyExecTierDeployment(agent, broker),
	}
	if replicas >= credentialProxyExecTierPDBMinReplicas {
		objs = append(objs, pdb)
	} else if err := r.deleteA2AObjectIfOwned(ctx, agent, pdb, r.Client, nil); err != nil {
		return fmt.Errorf("failed to delete credential proxy exec tier PodDisruptionBudget: %w", err)
	}
	for _, obj := range objs {
		if err := ctrl.SetControllerReference(agent, obj, r.Scheme); err != nil {
			return fmt.Errorf("failed to set controller reference on credential proxy exec tier %T %s/%s: %w", obj, obj.GetNamespace(), obj.GetName(), err)
		}
		if p, ok := obj.(*policyv1.PodDisruptionBudget); ok {
			if err := r.clearForeignPDBBudgetField(ctx, p); err != nil {
				return err
			}
		}
		if err := r.applyManaged(ctx, agent, obj); err != nil {
			return fmt.Errorf("failed to apply credential proxy exec tier %T %s/%s: %w", obj, obj.GetNamespace(), obj.GetName(), err)
		}
	}
	return nil
}

// removeCredentialProxyExecTier deletes the tier's objects the agent owns,
// the workload first and the NetworkPolicy last, so no exec pod is left
// running without its fence.
func (r *PlatformAgentReconciler) removeCredentialProxyExecTier(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	ns := agent.Namespace
	name := credentialProxyExecTierName(agent)
	objs := []client.Object{
		&policyv1.PodDisruptionBudget{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns}},
		&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns}},
		&corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns}},
		&corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: credentialProxyExecTierReplicasName(agent), Namespace: ns}},
	}
	for _, obj := range objs {
		if err := r.deleteA2AObjectIfOwned(ctx, agent, obj, r.Client, nil); err != nil {
			return fmt.Errorf("failed to delete credential proxy exec tier %T %s/%s: %w", obj, ns, obj.GetName(), err)
		}
	}
	np := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns}}
	return r.deleteA2AObjectIfOwned(ctx, agent, np, r.Client, func() (bool, error) {
		return r.credentialProxyExecTierPodsGone(ctx, agent)
	})
}

// credentialProxyExecTierPodsGone holds the fence's delete until no exec pod
// is left.
func (r *PlatformAgentReconciler) credentialProxyExecTierPodsGone(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	pods := &corev1.PodList{}
	if err := r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels(credentialProxyExecTierSelector(agent))); err != nil {
		return false, err
	}
	return len(pods.Items) == 0, nil
}
