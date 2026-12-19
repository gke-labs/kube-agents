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
	goerrors "errors"
	"fmt"
	"net"
	"net/http"
	"reflect"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/go-logr/logr"
	"github.com/nats-io/nats.go"
	appsv1 "k8s.io/api/apps/v1"
	coordinationv1 "k8s.io/api/coordination/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	nodev1 "k8s.io/api/node/v1"
	policyv1 "k8s.io/api/policy/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	storagev1 "k8s.io/api/storage/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	apivalidation "k8s.io/apimachinery/pkg/api/validation"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/discovery"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/profilepod"
)

// PlatformAgentControllerName is the name this controller records Events
// under (main.go hands it to the manager's recorder): the same name it
// manages fields under, held to that by definition rather than by a second
// copy of the string.
const PlatformAgentControllerName = fieldOwner

const (
	// a2aPendingRequeue is how soon a pass comes back while the A2A stack is
	// still coming up or its gateway is held or waking.
	a2aPendingRequeue      = 30 * time.Second
	platformAgentFinalizer = "kubeagents.x-k8s.io/finalizer"
	// usageStatusReprobeInterval is how long a CR stays marked as served by a
	// CRD without status.usage before the Ready writer probes again (see
	// prunedUsageStatus). The RBAC self-check's cadence, for the same reason:
	// the condition changes when someone applies something, not on a schedule,
	// and one status write per interval is a cost nobody notices.
	usageStatusReprobeInterval  = 5 * time.Minute
	observedVersionPrunedLogMsg = "API server pruned status.observedVersion from PlatformAgent status update; CRD may be older than the operator, pausing writes for this field"
	reprobeInLogKey             = "reprobeIn"
	minIPv4CIDRPrefix           = 12
	minIPv6CIDRPrefix           = 48
	maxCIDRsPerAnnotation       = 50

	// The three keys of the <agent>-gitops-state ConfigMap the minter policy is
	// synced from: managed_repos renders write policies, context_repos and
	// project_repos read-only ones. gitops_workspace.py names the same three
	// keys on the agent side.
	gitopsStateManagedReposKey = "managed_repos"
	gitopsStateContextReposKey = "context_repos"
	gitopsStateProjectReposKey = "project_repos"
	// gitopsStateGitHubHostKey is the install's GitHub host, written only when
	// it is a GitHub Enterprise Server host. The agent reads it, with
	// github.com as the default, so a github.com install carries no key.
	gitopsStateGitHubHostKey = "github_host"
	// gitopsStateGitOpsRepoKey is the repository with role gitops, as one
	// managed_repos entry ({"type", "url"}). The operator writes it only when
	// exactly one repository has that role, and removes it when none has or
	// when two have it. The
	// fleet audit reads it (gitops_workspace.get_gitops_repo) to choose the
	// repository for its ledger issue when several repositories are managed.
	gitopsStateGitOpsRepoKey = "gitops_repo"
	// minterConfigMapName is the minty rule ConfigMap the chart and the kustomize
	// template render; minterBaseTemplateKey is the policy every rendered key is
	// derived from.
	minterConfigMapName   = "github-token-minter-config"
	minterBaseTemplateKey = "default.yaml"
	// minterPolicyKeySuffix turns a bare repository name into its policy key. A
	// repository whose key would be minterBaseTemplateKey is skipped: rendering
	// it would overwrite the template every other policy is derived from.
	minterPolicyKeySuffix = ".yaml"
	// minterReadScope is the scope a context repository's policy carries and
	// nothing else: contents: read, as the chart's default.yaml declares it. A
	// default.yaml without it predates the read grant and renders no context
	// policies. minterScopeField and minterRepositoriesField are the minty v2
	// rule fields the read-only rendering rewrites.
	minterReadScope         = "platform-agent-read-scope"
	minterScopeField        = "scope"
	minterRepositoriesField = "repositories"
	// minterSweepScope reads contents, pull requests and issues for a managed
	// repository. renderRepoPolicy carries it over from default.yaml with the
	// write scope; renderReadOnlyPolicy keeps minterReadScope alone, so a
	// context repository's policy never carries it.
	minterSweepScope = "platform-agent-sweep-scope"

	// metadataLinkLocalIP is the address a workload dials for GCP metadata and Workload
	// Identity tokens. It is only ever the pre-DNAT destination.
	metadataLinkLocalIP = "169.254.169.254"
	// metadataDaemonIP is where GKE's node-local metadata daemon actually listens, on
	// TCP 988. On the iptables datapath (Dataplane V1) the node DNATs
	// 169.254.169.254:80 to 169.254.169.252:988 in nat PREROUTING — before NetworkPolicy
	// is evaluated — so a policy that permits only the link-local address drops every
	// token fetch. Dataplane V2 (eBPF) evaluates policy pre-NAT at the socket layer,
	// so the 169.254.169.254/32 on port 80 rule satisfies it directly.
	//
	// Ref:
	// - https://cloud.google.com/kubernetes-engine/docs/how-to/network-policy
	// - https://docs.cilium.io/en/stable/security/policy/layer3/
	// - https://github.com/cilium/cilium/issues/12277 (CIDR rules don't match node IPs without --policy-cidr-match-mode=nodes)
	metadataDaemonIP = "169.254.169.252"

	// How long applyShellSandboxStatefulSet waits for an orphan-propagation
	// delete to finish before giving the reconcile back. Orphan collection is
	// a finalizer removal on one object, so it lands in milliseconds; the
	// budget is for an overloaded garbage collector, not for the normal case,
	// and expiry requeues rather than fails the recreation.
	shellSandboxDeleteTimeout = 5 * time.Second
	// The gap between reads while that wait runs.
	shellSandboxDeletePollInterval = 100 * time.Millisecond

	// How long applyCredentialProxyDeployment waits for its foreground delete.
	// Longer than the sandbox's budget because this one waits on a pod to
	// terminate and not only on a finalizer: foreground propagation holds the
	// Deployment until the ReplicaSet and its pod are gone, and the broker has a
	// termination grace period to serve out. Expiry requeues, so overshooting
	// costs a reconcile rather than the recreation.
	credentialProxyDeleteTimeout = 60 * time.Second

	AnnotationAPIServerCIDR           = "kubeagents.x-k8s.io/apiserver-cidr"
	AnnotationCustomEgressCIDRs       = "kubeagents.x-k8s.io/custom-egress-cidrs"
	AnnotationEnableFQDNNetworkPolicy = "kubeagents.x-k8s.io/enable-fqdn-network-policy"
	AnnotationManagedMinterKeys       = "kubeagents.x-k8s.io/managed-minter-keys"

	// GKE Autopilot API groups and resources used to detect Autopilot clusters where Warden restricts Image volumes.
	gkeAutopilotAPIGroup                     = "auto.gke.io"
	gkeAutopilotAllowlistedWorkloadsResource = "allowlistedworkloads"
	gkeAutopilotDefaultGroupVersion          = "auto.gke.io/v1"

	pluginFailureReasonImagePull = "ImagePullFailed"
	pluginFailureReasonStaging   = "StagingFailed"
	exitCodeCommandNotFound      = int32(127)
	pluginStagingContainerPrefix = "stage-"

	reasonContainerCreating = "ContainerCreating"
	reasonPodInitializing   = "PodInitializing"
	reasonContainerError    = "Error"
	reasonCrashLoopBackOff  = "CrashLoopBackOff"

	// readyConditionType and degradedPhase are the condition and the phase
	// getDeploymentStatusDetails reads back off the CR when a pod read failed.
	// The four phases this controller writes are these constants and never
	// a literal: usagePhases (usage_gauges.go) exports them, and a test holds
	// the package to it.
	readyConditionType = "Ready"
	provisioningPhase  = "Provisioning"
	readyPhase         = "Ready"
	degradedPhase      = "Degraded"
	// pausedPhase is the phase of an install whose gateway runs zero replicas
	// because spec.deployment.scaleToZero asked for it, from the pass that sees
	// the scale-down converged until the field is cleared. Without it a paused
	// install read Provisioning with the start-up message, the same words as a
	// rollout that never finishes, and nothing on the CR told the two apart.
	pausedPhase = "Paused"
	// reasonScaledToZero and scaledToZeroMessage are the Ready condition under
	// pausedPhase. Ready stays False: a paused agent answers nothing.
	// scaledToZeroNotReadyMsgFmt is the message when a workload that is not
	// scaled with the gateway (the shell sandbox, the broker, the A2A stack)
	// has no ready replica either: the pause is still the phase, but the
	// message may not claim "not failing" over a workload the pod scan found
	// no fault in and that is nonetheless not up. %s is the not-ready list.
	reasonScaledToZero         = "ScaledToZero"
	scaledToZeroMessage        = "Gateway runs zero replicas because spec.deployment.scaleToZero is true; the install is paused, not failing. Set scaleToZero to false to resume"
	scaledToZeroNotReadyMsgFmt = "Gateway runs zero replicas because spec.deployment.scaleToZero is true; the install is paused, and it is also waiting for %s to become ready. Set scaleToZero to false to resume"
	// podScanMessagePrefixContainer and podScanMessagePrefixPod open every
	// message getDeploymentStatusDetails writes, and nothing else that writes
	// the Ready condition opens with either: the refusals in Reconcile name a
	// Secret, a mode or a git URL. They are how a pass that could not read the
	// pods tells a fault it is holding for itself from one another writer put
	// there, which it must not re-assert after that writer's cause has gone.
	podScanMessagePrefixContainer = "Container '"
	podScanMessagePrefixPod       = "Pod "

	// a2aVerifierContainerName is the verifier Deployment's only container
	// (buildA2AVerifierDeployment). The pod scan names it to tell the one
	// crash loop that is the a2a stack still coming up from a real fault;
	// see getDeploymentStatusDetails.
	a2aVerifierContainerName = "verifier"

	// The condition reporting that cluster event ingestion has been switched off
	// on the spec. It is written only in that state — see updateStatusReady.
	eventWatcherConditionType  = "EventWatcher"
	eventWatcherDisabledReason = "DisabledBySpec"
	// Long, because the reader of `kubectl describe` is the person who has to
	// decide whether this is still wanted. It has to say what stopped, that
	// nothing will turn it back on, and how to turn it back on.
	eventWatcherDisabledMessage = "Cluster event ingestion is disabled by spec.harness.eventWatcher.enabled=false. " +
		"The k8s-event-watcher is not started, so no cluster warning reaches the agent and no autonomous triage " +
		"session is created from one; the pod stays Ready regardless. Nothing restores this automatically — set " +
		"spec.harness.eventWatcher.enabled=true (or remove the field) to start watching again."

	// The condition reporting that spec.deployment.availability.replicas asks
	// for more gateway replicas than supportedGatewayReplicas and the render
	// runs fewer. Written only while the spec asks for more, on the
	// EventWatcher pattern above, and carried by both status writers on the
	// VolumesDropped terms below, because the cap happens at render as the
	// hostPath strip does. The message says what the operator runs instead,
	// both reasons a second replica does not start, and how to clear it,
	// because the author of a CR the webhook never saw (the chart ships it
	// off) finds out from `kubectl describe`.
	replicasLimitedConditionType = "ReplicasLimited"
	replicasLimitedReason        = "HighAvailabilityNotSupported"
	// replicasLimitedMessageFormat takes the requested count.
	replicasLimitedMessageFormat = "spec.deployment.availability.replicas is %d, and the operator runs the gateway at " +
		"one replica at most: high availability is not supported yet. Above one replica the gateway's platform-agent " +
		"container runs leader_elect.py, which needs an in-cluster ServiceAccount token that container deliberately " +
		"does not have (the Pod sets automountServiceAccountToken: false), so it exits at startup. The data volumes " +
		"an install creates at one replica are also ReadWriteOnce, so a replica scheduled on another node cannot " +
		"attach them. Set replicas to 1, or remove it, to clear this condition. The multi-replica redesign is " +
		"https://github.com/gke-labs/kube-agents/issues/3016."

	// The condition reporting that the A2A gateway holds a chat backend with
	// no home channel to post to. Under next the gateway, not the agent, makes
	// the proactive posts (alerts, drift, scheduled reports), and it arms them
	// only on a home channel; a reply in a conversation still arrives, so an
	// install without one looks healthy while every unprompted post is
	// dropped (#3320). Written only in that state, like EventWatcher, and it
	// leaves Ready alone: chat works, and some installs want no posts.
	// a2aBusConversionRefusedConditionType is retired: the operator that
	// refused a bus conversion wrote it, and this one migrates instead
	// (A2ABusMigrating). It is only ever removed, from a CR an earlier
	// operator wrote it to.
	a2aBusConversionRefusedConditionType = "A2ABusConversionRefused"

	homeChannelUnsetConditionType = "HomeChannelUnset"
	homeChannelUnsetReason        = "NoHomeChannel"
	// The condition reporting that a next install has no chat platform at
	// all, so nothing the agent raises unprompted reaches anyone in chat and
	// its findings are read from the repository and the report store. The
	// counterpart of HomeChannelUnset for the install that chose no chat;
	// informational, written and cleared with it, not Degraded (#4055).
	noChatPlatformConditionType = "NoChatPlatform"
	noChatPlatformReason        = "NoChatPlatform"
	// noChatPlatformMessageFormat takes where the audit findings go: with a
	// GitOps repository registered they reach it as well as the report
	// store; with none, the report store alone. The audits are what the
	// store holds; an alert's triage still runs on the board, and the other
	// scheduled reports have no store of their own.
	noChatPlatformMessageFormat = "Neither Google Chat nor Slack is enabled, so the agent's proactive posts -- " +
		"alerts, drift reports, scheduled reports -- have no chat to go to. Its audit findings %s; alerts are still triaged " +
		"on the board, and other scheduled reports are not delivered. Ask the agent for the audits in the web console, if it is enabled, " +
		"or read the volume with kubectl exec. Enable spec.integration.slack or spec.integration.googleChat " +
		"(SLACK_* or GOOGLE_CHAT_* in install.env) to deliver them in chat."
	noChatPlatformWithRepo = "stay in the report store on the data volume and reach the GitOps repository (ledger issues, fix pull requests)"
	noChatPlatformNoRepo   = "stay in the report store on the data volume alone, since no GitOps repository is registered"
	// The condition reporting that spec.harness.experimental.shellSandbox.image
	// pins an image other than the one this operator runs
	// (operatorShellSandboxImage). The pin survives every upgrade of the
	// operator and the agent, and a sandbox older than the agent fails each
	// kubectl call at the credential proxy with a refusal that names neither
	// the pin nor the image (#4966). Informational, like NoChatPlatform: a
	// deliberate pin to a mirror or a test build is allowed, so it leaves Ready
	// alone and is written only in that state.
	shellSandboxImagePinnedConditionType = "ShellSandboxPinned"
	shellSandboxImagePinnedReason        = "ImageDiffersFromOperator"
	// shellSandboxImagePinnedMessageFormat takes the pinned image and the
	// operator's own.
	shellSandboxImagePinnedMessageFormat = "spec.harness.experimental.shellSandbox.image pins %s, but this operator runs %s. " +
		"A sandbox older than the agent fails its kubectl calls at the credential proxy with a policy refusal. " +
		"Clear the field to run the operator's image, or set it to the matching build."
	// homeChannelUnsetMessageFormat takes the backend, the CR field, the
	// install.env clause (homeChannelUnsetViaInstallEnvFormat, or "" for a
	// backend the installer has no key for), what the field holds, and
	// where the posts go meanwhile (one of the sentences below).
	homeChannelUnsetMessageFormat = "The A2A gateway holds %[1]s and %[2]s is empty, so the agent's " +
		"proactive posts -- alerts, drift reports, scheduled reports -- %[5]s; " +
		"replies in a conversation still arrive. Set %[2]s%[3]s to %[4]s to deliver them."
	// homeChannelUnsetViaInstallEnvFormat takes the install.env key that
	// sets the CR field, for the backends the installer configures.
	homeChannelUnsetViaInstallEnvFormat = " (%s in install.env)"
	// homeChannelUnsetKept is the meanwhile for each backend without a home
	// when no armed backend has one: the agent still sends, the gateway
	// refuses and keeps (a2a/gateway/notify_refused.go).
	homeChannelUnsetKept = "are refused by the gateway, which keeps them and posts one digest into the channel once it is set"
	// homeChannelUnsetToGchat, homeChannelUnsetToSlackRoute and
	// homeChannelUnsetToTeams are the meanwhile when another armed backend
	// has a home: the agent sends home posts only to the platforms with
	// one, the CR's list and then a learned channel or space
	// (agents/platform/scripts/chat_notify.py, routed_platforms).
	homeChannelUnsetToGchat      = "go to Google Chat's home channel meanwhile"
	homeChannelUnsetToSlackRoute = "go to Slack's home channel meanwhile"
	homeChannelUnsetToTeams      = "go to Microsoft Teams' home channel meanwhile"
	// homeChannelUnsetJoin joins the sentences when both backends lack a home.
	homeChannelUnsetJoin = " "
	// What homeChannelUnsetMessageFormat takes for Google Chat: the backend,
	// the CR field, the install.env key and what the field holds.
	homeChannelUnsetGchatBackend = "Google Chat"
	homeChannelUnsetGchatField   = "spec.integration.googleChat.homeChannel"
	homeChannelUnsetGchatEnvKey  = "GOOGLE_CHAT_HOME_CHANNEL"
	homeChannelUnsetGchatHolds   = "a Chat space name (spaces/<id>)"

	// The condition reporting that the render left a hostPath volume out of
	// the agent Pod. Written only while the spec carries one, on the
	// EventWatcher pattern above, and not a Degraded state: the Pod runs, the
	// author's other volumes are in it, and the CR says what was left out and
	// why. See hostPathVolumes for the drop itself.
	//
	// Both status writers carry it, updateStatusReady and
	// updateStatusDegraded, because the strip happens at render and the render
	// is above both of them: some refusals park the CR on Degraded after the
	// Pod has already been written (A2AProvisionFailed, A2ATLSSecretHeld,
	// ShellSandboxKeysMissing, and A2ACredsSecretUnowned when the A2A stack's
	// own ensure meets it), and ShellSandboxKeysMissing is where a bare
	// `helm install` sits indefinitely -- the chart renders the sandbox's
	// authorized-keys Secret only when a public key is supplied. That is the
	// same chart-default install the webhook is off on, so the one park most
	// likely to hold a dropped hostPath was the one saying nothing about it.
	//
	// The Degraded writer carries it on those only. The other
	// refusals return before the render (ForbiddenVolumeMount,
	// ShellSandboxCannotBeDisabled, RuntimeClassNotFound,
	// EgressAllowlistRefused, and A2ACredsSecretUnowned where the ensure
	// before the workload meets it), so the Pod left running on such a pass is
	// whatever the previous pass rendered -- and on an operator rolled out
	// over a CR whose Deployment a pre-fix render gave real hostPath mounts,
	// writing the condition there would report the mounts gone while they are
	// still in the Pod, on every requeue tick for as long as the refusal
	// stands. A condition asserting a security property must not be able to
	// say True where the property does not hold. See workloadRenderState.
	hostPathDroppedConditionType = "VolumesDropped"
	hostPathDroppedReason        = "HostPathVolumeDropped"
	watcherTokenDroppedReason    = "WatcherTokenVolumeDropped" // #nosec G101 -- Condition reason, not a credential
	caBundleDroppedReason        = "A2ACABundleEntryDropped"
	gatewayVolumeDroppedReason   = "OperatorVolumeEntryDropped"
	managedClaimDroppedReason    = "ManagedClaimEntryDropped"
	storageDroppedReason         = "StorageEntryDropped"
	pluginVolumeDroppedReason    = "PluginVolumeEntryDropped"
	// hostPathDroppedEntryFormat renders one dropped entry as the author would
	// find it in the spec: field, index, name, and the host path it asked for.
	hostPathDroppedEntryFormat = "%s[%d] %q (hostPath %s)"
	// hostPathDroppedMessageFormat takes the joined entries and then the
	// rollout clause below, which is "" on most passes. It says what is left
	// out, that the mounts go with it, what keeping them would have cost, why
	// admission did not stop it, and how to clear the condition, because
	// `kubectl describe` is where the author of a CR the webhook never saw
	// finds out.
	//
	// It speaks about the Pod template the operator renders, not about the Pod
	// that is running, because the template is the whole of what this
	// controller observes. reconcileWorkload server-side-applies it and
	// returns once the API server has accepted it; nothing waits on the
	// rollout. The gateway runs as one replica under Recreate today
	// (supportedGatewayReplicas), which shrinks this window to the replacement;
	// above one replica the strategy would be RollingUpdate at maxUnavailable 1,
	// so Pods from the revision before it --
	// on an operator rolled out over a CR a pre-fix render gave real hostPath
	// mounts, Pods that really do mount them -- keep running until the roll
	// finishes, and indefinitely if it stalls. "Left out of the agent Pod"
	// asserted a property of those Pods too, and Ready does not offset it:
	// updateStatusReady decides the phase from ReadyReplicas, which counts
	// ready Pods across every ReplicaSet the Deployment owns.
	hostPathDroppedMessageFormat = "hostPath volumes are forbidden and are left out of the Pod template the operator " +
		"renders, along with every volumeMount naming them: %s. Keeping them would give the agent container, which is " +
		"where model output runs, access to the node's filesystem at those paths.%s The admission webhook refuses " +
		"these when it runs, and this CR was admitted without it (the Helm chart ships operator.webhooks.enabled=false, " +
		"and one enabled through the chart fails open at its default failurePolicy: Ignore). Remove the entries from " +
		"the spec to clear this condition."
	// hostPathDroppedRollingClause fills the second slot on a pass that can see
	// the roll of that template is not finished. A separate sentence rather
	// than a hedge on the first one, so the reader who does not get it reads an
	// unqualified statement, and leading with a space because the slot sits
	// directly after a full stop.
	hostPathDroppedRollingClause = " That template is still rolling out, so Pods from an earlier revision may still be " +
		"running with these volumes mounted."
	// watcherAudienceDroppedEntryFormat and watcherAudienceDroppedMessageFormat are
	// the same condition's report of the other volumes the render strips:
	// those that would hand a container the watchers' broker token (see
	// watcherTokenSourceNames). The webhook refuses the reserved name but not a
	// projection of the watcher audience under another name, so without this a
	// sidecar would lose a mount its author wrote with nothing in status to say
	// why.
	watcherAudienceDroppedEntryFormat       = "%s[%d] %q"
	watcherContainerMountDroppedEntryFormat = "%s[%d].volumeMounts[%d] %q"
	extraVolumeMountsField                  = "spec.deployment.extraVolumeMounts"
	initContainersField                     = "spec.deployment.initContainers"
	sidecarsField                           = "spec.deployment.sidecars"
	watcherAudienceDroppedMessageFormat     = "Volumes that would deliver the credential proxy's watcher token are left out " +
		"of the Pod template the operator renders, along with every volumeMount naming them: %s. That token belongs " +
		"to the gateway's agent-api-auth container alone; any other container holding it would hold the broker's " +
		"watcher role on every fleet cluster. Remove the entries from the spec to clear this condition."
	// caBundleDroppedMessageFormat is the same condition's report of the
	// entries the render strips for shadowing the bus CA bundle (#3698):
	// a2aStripCABundleVolume and a2aStripCABundleMountPath. The webhook
	// refuses them, so a CR reaches the strip only when admission did not
	// run, or was admitted before the reservation existed.
	caBundleDroppedMountEntryFormat = "%s[%d] %q (mountPath %s)"
	storagesField                   = "spec.deployment.storages"
	caBundleDroppedMessageFormat    = "Entries that would shadow the A2A bus CA bundle are left out of the Pod template " +
		"the operator renders: %s. The agent Pod carries the operator's bundle as volume " + agentv1alpha1.A2ANATSCAVolumeName +
		", mounted at " + agentv1alpha1.A2ANATSCAMountPath + " in the platform-agent container; a second volume of that " +
		"name, or a mount at, under or above that path, is refused by the API server or replaces or hides the bundle. " +
		"A container that mounts " + agentv1alpha1.A2ANATSCAVolumeName + " by name gets the operator's bundle. Remove " +
		"the entries from the spec to clear this condition."
	// gatewayVolumeDroppedMessageFormat is the same condition's report of the
	// entries stripGatewayReservedVolumes and the credential mount strips
	// take (#8853). The webhook refuses them, so a CR reaches the strip only
	// when admission did not run, or for a credential mount the stored object
	// already had (the webhook's ratchet).
	gatewayVolumeDroppedMessageFormat = "Entries that shadow a volume the operator renders into the agent Pod, or mount " +
		"one of its credential volumes, are left out of the Pod template the operator renders: %s. A second volume under " +
		"one of those names is refused by the API server. The credential volumes are mounted only by the operator's " +
		"own containers, and by the declared bridge sidecar for the two the rendered bridge carries (" +
		agentCredentialProxyTokenVolume + ", " + shellSandboxClientKeyVolume + "). A container that mounts any other " +
		"operator volume by name gets the operator's volume. Remove the entries from the spec to clear this condition."
	// managedClaimDroppedMessageFormat is the same condition's report of the
	// volume sources the render leaves out for naming a claim the operator
	// or the chart manages for another component, and the mounts of their
	// volumes. The webhook refuses a new one and admits a stored one, so a
	// CR reaches the drop when admission did not run or for an entry the
	// stored object already had.
	managedClaimDroppedEntryFormat   = "%s[%d] %q (claim %q)"
	managedClaimDroppedMessageFormat = "Volume sources that name a claim the operator or the chart manages for another " +
		"component are left out of the Pod template the operator renders, along with every volumeMount naming their " +
		"volumes: %s. A PlatformAgent volume source may name the agent's own claims (<name>-data and system-metadata) " +
		"and claims of its own, not those. Remove the entries from the spec to clear this condition."
	// storageDroppedMessageFormat is the same condition's report of the
	// storages StorageDropped leaves out (#9045), each with why. The webhook
	// refuses them, so a CR reaches this only when admission did not run.
	storageDroppedMessageFormat = "Storages whose volume or claim the API server would refuse are left out of the Pod " +
		"template the operator renders, with their mount, and the mounts of an invalid name's volume on the spec's " +
		"containers: %s. No claim is created for them; one an earlier operator created stays until the PlatformAgent is " +
		"deleted. Each storage renders a volume named after it with \"" + storageVolumeNameSuffix + "\" appended, and a " +
		"claim named after it. The volume name must not be one the operator renders into the agent Pod, and must be a " +
		"valid volume name: lowercase letters, digits and '-', starting with a letter or digit, at most 63 characters, so " +
		"a storage name of at most 59. The claim name must also end with a letter or digit. Rename or remove the storage " +
		"to clear this condition."
	// storageDroppedEntryFormat names one dropped storage, its volume name and
	// why; storageClaimDroppedEntryFormat one dropped for its claim name.
	storageDroppedEntryFormat      = "%s[%d] %q (volume %q %s)"
	storageClaimDroppedEntryFormat = "%s[%d] %q (claim %q is not a valid claim name)"
	storageCollidesWhy             = "is an operator volume"
	storageInvalidWhy              = "is not a valid volume name"
	// pluginVolumeDroppedMessageFormat is the same condition's report of the
	// entries the render drops for an attached plugin's volume name (#9034).
	// The webhook cannot refuse them: plugins attach through their own
	// spec.agentRef, so the collision exists only once one is attached.
	// A storage is named with the volume it renders, since that is the name
	// that collides; its claim is still created.
	pluginVolumeDroppedEntryFormat   = "%s[%d] %q (volume of AgentPlugin %q)"
	pluginStorageDroppedEntryFormat  = "%s[%d] %q (volume %q of AgentPlugin %q)"
	pluginVolumeDroppedMessageFormat = "Entries under the volume name of an attached AgentPlugin are left out of the " +
		"Pod template the operator renders, along with every volumeMount naming them: %s. The plugin's volume " +
		"keeps the name, and a second volume under it is refused by the API server. A storage keeps its claim. " +
		"Rename the volumes or storages, and the mounts naming them, to clear this condition."
	hostPathDroppedEntrySeparator = ", "
	// hostPathDroppedEntryBudget bounds the joined entries, and
	// hostPathDroppedOverflowFormat counts whatever did not fit. Volume names
	// and host paths are the author's, and neither the CRD nor this controller
	// bounds their length or their number, while the CRD schema caps a
	// condition message at 32768 characters -- so an unbounded list is one
	// spec away from failing the whole status write, Ready and the phase and
	// every other condition with it, on every pass, for as long as the entries
	// stay in the spec. The budget is far under the cap because the message is
	// read in `kubectl describe`, where the first few entries are what anyone
	// acts on.
	hostPathDroppedEntryBudget    = 4096
	hostPathDroppedOverflowFormat = ", and %d more"
	// hostPathDroppedEntryEllipsis marks a single entry cut to fit the budget,
	// which takes one name or one path longer than the whole list is allowed
	// to be.
	hostPathDroppedEntryEllipsis = "..."

	// The condition reporting that a data claim is smaller than the resolved
	// data volume size (spec.storage.size, or agentDataStorageSize) and its
	// StorageClass cannot expand it, so growDataClaim leaves it as it is.
	// Written only in that state and removed otherwise, on the VolumesDropped
	// pattern. A namespace quota refusal and a claim not yet bound do not set
	// it: those are logged, and the next pass can succeed. Both status writers
	// carry it, because reconcilePVC runs before every Degraded park but one.
	dataVolumeExpansionConditionType = "DataVolumeNotExpanded"
	dataVolumeExpansionBlockedReason = "StorageClassCannotExpand"
	// dataVolumeExpansionMessageFormat takes the claim, its current request,
	// the resolved size and one of the three sentences below that say why.
	dataVolumeExpansionMessageFormat = "Claim %s requests %s, and the data volume size (spec.storage.size or the " +
		"operator default, raised for spec.storage.expectedClusterProfiles on the agent's claim) is %s. %s The " +
		"operator leaves the claim at its current size."
	dataVolumeNoStorageClassReason  = "The claim names no StorageClass, so it cannot expand."
	dataVolumeStorageClassGoneFmt   = "StorageClass %q does not exist, so the claim cannot expand."
	dataVolumeStorageClassFixedFmt  = "StorageClass %q does not allow volume expansion. Set allowVolumeExpansion: true on the class to let the claim grow."
	dataVolumeExpansionMsgSeparator = " "
	// The Warning Event for an agent data claim below
	// ResolveAgentDataStorageSize that will not grow: a claim the operator does
	// not control (made or adopted by hand), or one whose StorageClass cannot
	// expand it, which DataVolumeNotExpanded also reports. An Event rather than
	// a second condition reason, so the condition's API is unchanged.
	dataVolumeUndersizedReason   = "DataVolumeUndersized"
	dataVolumeUndersizedFormat   = "Claim %s requests %s, below the %s the data volume should have (spec.storage.size or the operator default, raised for spec.storage.expectedClusterProfiles). %s"
	dataVolumeUnownedSentence    = "The claim is not controlled by this PlatformAgent, so the operator leaves its size to whoever made it; resize it by hand."
	dataVolumeCannotGrowSentence = "Its StorageClass cannot expand it; see the DataVolumeNotExpanded condition."

	conditionReasonInvalidGitRepoURL   = "InvalidGitRepoURL"
	conditionReasonCorruptManagedRepos = "CorruptManagedRepos"
	// credentialBrokerDownMessageSuffix follows the Provisioning message
	// while the credential broker is the workload (or one of them) with no
	// ready replica: an eviction, a drain or a Recreate rollout of its one
	// pod. The workload's name alone says what to describe, not what the
	// install is doing meanwhile, and that is what the reader watching a
	// silent chat needs. Brokered commands are the shell's kubectl, git, gh
	// and gcloud, every one of which dials the broker's Service. The Chat
	// clause is added only where googleChatEnabled: the A2A gateway pulls
	// Chat through the broker's relay and the messages wait in Pub/Sub,
	// whereas Slack on a next install is the gateway's own socket, and an
	// install with no Chat has no such queue to name.
	credentialBrokerDownMessageSuffix     = "; while the credential broker is away, brokered commands fail" // #nosec G101 -- Condition message, not a credential
	credentialBrokerDownChatMessageSuffix = " and Google Chat messages wait in Pub/Sub"                     // #nosec G101 -- Condition message, not a credential
	// conditionReasonInvalidCredentialProxyResources: the CR's
	// spec.deployment.credentialProxy.resources fails
	// ValidateCredentialProxyResources, so the override is ignored and the
	// proxy Deployment is rendered at the sizing profile's row.
	conditionReasonInvalidCredentialProxyResources = "InvalidCredentialProxyResources"
	invalidCredentialProxyResourcesMsgFmt          = "Invalid spec.deployment.credentialProxy.resources (%s); the override is ignored and the credential-proxy Deployment runs at the sizing profile's row (the operator's defaults under small) until it is corrected" // #nosec G101 -- Condition message, not a credential
	// conditionReasonInvalidAgentAPIAuthResources: the CR's
	// spec.deployment.agentAPIAuth.resources fails ValidateAgentAPIAuthResources,
	// so the override is ignored and the agent-api-auth sidecar is rendered at
	// the sizing profile's row.
	conditionReasonInvalidAgentAPIAuthResources = "InvalidAgentAPIAuthResources"
	invalidAgentAPIAuthResourcesMsgFmt          = "Invalid spec.deployment.agentAPIAuth.resources (%s); the override is ignored and the agent-api-auth sidecar runs at the sizing profile's row (the operator's defaults under small) until it is corrected" // #nosec G101 -- Condition message, not a credential
	// conditionReasonInvalidShellSandboxResources: the CR's
	// spec.harness.experimental.shellSandbox.resources fails
	// ValidateShellSandboxResources, so the override is ignored and the shell
	// StatefulSet is rendered at the sizing profile's row.
	conditionReasonInvalidShellSandboxResources = "InvalidShellSandboxResources"
	invalidShellSandboxResourcesMsgFmt          = "Invalid spec.harness.experimental.shellSandbox.resources (%s); the override is ignored and the shell sandbox runs at the sizing profile's row (the operator's defaults under small) until it is corrected" // #nosec G101 -- Condition message, not a credential
	// conditionReasonMinterPruningHeld: a GitHub repository entry the minter
	// sync cannot read holds every tracked policy, so a repository removed
	// from the lists keeps its write policy until the entry is fixed.
	conditionReasonMinterPruningHeld = "MinterPruningHeld"
	// conditionReasonMinterPolicyOverLimit: the minter policy ConfigMap
	// would pass the API server's size limits with every active repository's
	// policy, so the repositories it does not hold yet get none
	// (planMinterPolicySync) and cannot be minted for.
	conditionReasonMinterPolicyOverLimit = "MinterPolicyOverLimit"
	// reasonMinterPolicyListRefused: the repository lists, with the declared
	// repositories added, need more minter policies than the minter policy
	// ConfigMap can hold. The reconcile does not render the spec
	// (minterListVerdict).
	reasonMinterPolicyListRefused = "MinterPolicyListRefused"
	// minterListRefusedFmt is the refusal of a spec that adds repositories, for
	// the admission webhook and the reconcile both: how many GitHub
	// repositories the lists would hold with the spec merged in, how many of
	// them the lists hold already, the two sizes against their limits, how
	// many repositories fit, and the two remedies. Counts and sizes only, as
	// minterPolicyOverLimitMessage: a repository value can carry a credential.
	minterListRefusedFmt = "the token minter cannot hold a policy for each GitHub repository the repository lists would hold with this spec merged in: " +
		"%d repositories, %d of them in the lists already; ConfigMap %s would hold %d bytes of data (limit %d) and %d bytes of annotations (limit %d); " +
		"about %d repositories fit. Shorten spec.integration.repositories, or remove entries from the repository lists in ConfigMap %s"
	// minterListRefusedParkedSuffix is what the reconcile adds to
	// minterListRefusedFmt: what it did with the refused spec.
	minterListRefusedParkedSuffix = ". This spec is not rendered: no declared repository is added to the repository lists or the minter policies, " +
		"and the workloads keep the last rendered spec until the lists fit. Still applied from it: spec.hold, the schedule-runners list and the network guardrails"
	// minterListStoredRefusedFmt is the reconcile's refusal of lists that are
	// already stored past the limit with no minter policy the operator wrote
	// for any of their repositories: lists written while the minter policy
	// ConfigMap was absent or had no base template, so their size could not be
	// judged. The same counts as minterListRefusedFmt.
	minterListStoredRefusedFmt = "the repository lists in ConfigMap %s hold %d GitHub repositories and the operator has written a token minter policy for none of them: " +
		"ConfigMap %s would hold %d bytes of data (limit %d) and %d bytes of annotations (limit %d); about %d repositories fit. " +
		"Remove entries from the lists, and from spec.integration.repositories so they are not added again"
	// minterListStoredRefusedParkedSuffix is what the reconcile adds to
	// minterListStoredRefusedFmt. It gives no cause: the lists may have been
	// written before the minter policy ConfigMap could be sized, or the
	// policies removed by hand, and nothing stored says which.
	minterListStoredRefusedParkedSuffix = ". No minter policy is written, " +
		"and the workloads keep the last rendered spec until the lists fit. Still applied from the spec: spec.hold, the schedule-runners list and the network guardrails"
	// minterListUnparseableFmt is the error of a pass whose spec adds GitHub
	// repositories to the repository lists while a stored list does not parse, so the token
	// minter's size cannot be judged (minterListVerdict): the ConfigMap and
	// the list. The list's value is not quoted: it can carry a credential.
	minterListUnparseableFmt = "the repository lists cannot be checked against the token minter's size: %s in ConfigMap %s does not parse as a JSON list. " +
		"This spec adds GitHub repositories to the lists and is not rendered until the list is repaired"
	// minterListOrgUnresolvedFmt is the error of a pass whose spec adds
	// GitHub repositories to the repository lists while the GitHub
	// organisation the minter is scoped to cannot be read from the spec, so
	// the token minter's size cannot be judged (minterListVerdict): why it
	// cannot be read, as minterPrimaryOrg words it.
	minterListOrgUnresolvedFmt = "the repository lists cannot be checked against the token minter's size: %s. " +
		"This spec adds GitHub repositories to the lists and is not rendered until spec.integration is corrected"
	// minterListHoldGitProblemsFmt puts what ValidateGit refuses in front
	// of a hold's message on the status: the problems, then the hold.
	minterListHoldGitProblemsFmt = "Invalid git integration (%s); %s"
	// minterPruneHeldParkedFmt is what the reconcile adds to a refusal when
	// the parked pass could not prune (pruneStoredMinterPolicies): the
	// ConfigMap and the lists or entries that hold it, named as
	// minterHeldMessage names them.
	minterPruneHeldParkedFmt = ". No minter policy is pruned while parked, so a repository removed from the lists keeps its policy: " +
		"these in ConfigMap %s cannot be read (%s)"
	// minterPruneAnyOrg stands in for the organisation where the parked
	// prune reads a GitHub entry that names none (a bare repository name):
	// the full sync reads it under the spec's organisation, which a refused
	// pass does not read, and the policy key is the name under any.
	minterPruneAnyOrg = "any-organisation"
	// minterPolicyNearLimitConditionType is present while the minter policy
	// ConfigMap, with every active repository's policy, is past
	// minterPolicyNearLimitPercent of a size limit, and absent otherwise.
	minterPolicyNearLimitConditionType = "MinterPolicyNearLimit"
	minterPolicyNearLimitReason        = "ConfigMapSize"
	minterPolicyNearLimitPercent       = 75
	// agentRepoRefMaxLength is repo_ref.py's MAX_REPO_LENGTH: the agent
	// refuses a managed_repos value longer than this before parsing it.
	agentRepoRefMaxLength = 256
	// minterHeldEntriesShown caps how many held entries the condition names.
	minterHeldEntriesShown = 3
	// minterHeldMoreFmt counts the held entries past minterHeldEntriesShown.
	minterHeldMoreFmt          = " and %d more"
	gitopsStateConfigMapSuffix = "-gitops-state"
	managedReposConfigMapKey   = "managed_repos"

	reasonRuntimeClassNotFound = "RuntimeClassNotFound"
	reasonForbiddenVolumeMount = "ForbiddenVolumeMount"
	// reasonReservedServiceAccount: spec.security.serviceAccountName names a
	// ServiceAccount the operator creates for another workload. See
	// ReservedServiceAccountOverride.
	reasonReservedServiceAccount = "ReservedServiceAccountName"
	// reasonRestrictedServiceAccount: spec.security.serviceAccountName is a
	// name the broker may not run as. See RestrictedServiceAccountOverride.
	reasonRestrictedServiceAccount = "RestrictedServiceAccountName"
)

var (
	missingShellMessageMarkers = []string{
		"/bin/sh",
		"no such file or directory",
		"executable file not found",
	}

	platformAgentGroupResource = agentv1alpha1.GroupVersion.WithResource("platformagents").GroupResource()
)

// PlatformAgentReconciler reconciles a PlatformAgent object
type PlatformAgentReconciler struct {
	client.Client
	// self is the operator's own username, asked once (operatorUsername).
	self            platformAgentSelf
	Scheme          *runtime.Scheme
	DiscoveryClient discovery.DiscoveryInterface

	// prunedUsageStatus records, per CR, when the served CRD was last seen to
	// drop status.usage on a write: the operator is running ahead of its CRD.
	// While the record is fresh the Ready writer stops gating on
	// status.usage.activeInterfaces, because a field the schema prunes reads
	// back absent on every pass and would otherwise cost a status write per
	// reconcile — the loop the observedGeneration witness was moved for. After
	// usageStatusReprobeInterval the record expires and the next pass writes
	// once: that lands the field if the CRD has been applied since, and records
	// the pruning again if not. So an applied CRD shows up within one interval
	// on a quiet install, at once when the Ready writer next writes for any
	// other reason (the other status writers carry the field through as read,
	// so a Degraded pass lands nothing new), and a skewed install costs one
	// status write and one log line per interval. The steady-state
	// requeue is capped at the interval while a record is held
	// (usageStatusRequeue), so the probe is scheduled rather than left to the
	// next event. Keyed by ObjectKey, value time.Time; cleared by any write
	// whose echo carries the field, and when the CR is deleted.
	prunedUsageStatus sync.Map
	// prunedBusReplicasStatus records, per CR, when a status write was last
	// seen to come back without status.busReplicas: an operator rolled ahead
	// of the CRD that adds the field. While a record is fresh the status
	// writers leave the field out of their unchanged checks, so the write the
	// API server prunes does not repeat on every pass (busReplicasStatusCurrent).
	prunedBusReplicasStatus sync.Map
	// busWalkProgress is the bus version walk's memory per PlatformAgent UID
	// (*a2aBusWalkProgress): the hop it is on and its passing reads.
	busWalkProgress sync.Map
	// busHopsIgnoredWarned is, per PlatformAgent UID, the reason
	// A2A_NATS_HOP_IMAGES was last reported ignored (warnA2ABusHopsIgnored).
	busHopsIgnoredWarned sync.Map
	// busServersSeen is each PlatformAgent's bus pods (UID, start time,
	// image, phase, restart count) at the last read of their /varz, so a
	// steady bus is read again only when a pod changes (a2aBusPodsChanged).
	busServersSeen sync.Map
	// busServersSettled is, per PlatformAgent UID, whether the last read of
	// the bus servers found every server that answered at the record; a bus counts
	// as steady only when it did (a2aBusServersSettled).
	busServersSettled sync.Map
	// busWalkMigrationNoted records, per CR and recorded hop, that the Event
	// saying a busReplicas change waits for the walk has gone.
	busWalkMigrationNoted sync.Map
	// heldBusMigrationWarned records, per CR, the run and phase of an
	// unknown-leg run whose hold Warning this process has sent, so the
	// Warning goes once per run and phase rather than once per pass. Kept
	// here and not in status, so nothing the run's own operator reads changes
	// while it is held (holdUnknownBusMigrationLeg). A restart sends it once
	// more. Keyed by ObjectKey, value "<run>/<phase>".
	heldBusMigrationWarned sync.Map
	// a2aKVCompactFailureLogged holds the UIDs of failed session-state
	// compact Jobs already logged, each against its agent's key, so a failed
	// run is logged once rather than on every pass until its TTL
	// (reconcileA2ASessionStateCompact).
	a2aKVCompactFailureLogged sync.Map
	// a2aKVCompactForeignLogged holds, per agent key, the UID of the latest
	// Job under a compact name the agent does not control, so it is said
	// once rather than every pass. One entry per agent, replaced each time.
	a2aKVCompactForeignLogged sync.Map
	// busReshapeRefused records, per CR, the bus-reshape request and the
	// reason this process last reported for not starting it, so the Event
	// goes once per request and kind of reason, not once per pass. Keyed by
	// ObjectKey, value "<nonce>/<kind>".
	busReshapeRefused sync.Map
	// gatewayScaleHeld records, per CR, the gateway Deployment generation a
	// switch to Recreate is waiting on and when the wait began
	// (a2aGatewayScaleHold), so a kube-controller-manager that never
	// observes the scale is logged once past a2aGatewayScaleSettleWarnAfter
	// rather than looking like an operator hang. Keyed by ObjectKey. A
	// restart starts the clock again.
	gatewayScaleHeld sync.Map
	// prunedBusMigrationStatus records, per CR, that a status write carrying
	// status.busMigration came back without it: the served CRD predates the
	// field. A run the API server drops is gone by the next pass, which would
	// start another, so while a record is held no run starts
	// (resolveA2ABusReplicas). Unlike prunedBusReplicasStatus it is not
	// reprobed on a timer: the only probe is starting a run, whose first
	// pass already rolls the callout into the freeze or runs the pin Job.
	// Cleared by an echo that carries the field, and when the CR is deleted;
	// a restart of the operator after the CRD is applied clears it too.
	prunedBusMigrationStatus sync.Map
	// singleServerBusWarned holds, per CR, the UID of the one-server bus pod
	// the A2ABusSingleServer Event last named (noteA2ABusSingleServer), so
	// the Event is written once per pod, not on every pass. Cleared when the
	// bus is not one server, and when the CR is deleted.
	singleServerBusWarned sync.Map
	// prunedObservedVersion records, per CR, when a status write was last
	// seen to come back without status.observedVersion: an operator rolled
	// ahead of the CRD that adds the field. While fresh, updateStatusReady
	// leaves ObservedVersion out of its unchanged check so the write the API
	// server prunes does not repeat on every pass.
	prunedObservedVersion sync.Map
	// driftDetectorNotHonouredRecorded holds, per CR, the UID, generation and
	// message recordDriftDetectorNotHonoured last wrote, so the Warning is
	// written once per generation rather than every reconcile.
	driftDetectorNotHonouredRecorded sync.Map

	// prunedNewerFields records, per CR (usagePollKey) and per newer
	// status.usage field -- the cluster gauges as one (usageNewerFieldGauges),
	// the proposal readings as one (usageNewerFieldReadings), the two people
	// readings as one (usageNewerFieldPeople), the nine origin readings as one
	// (usageNewerFieldOrigins), the four stockout proposal readings as one
	// (usageNewerFieldStockoutProposals), the three inference totals as one
	// (usageNewerFieldInference), lastHumanActiveTime, and each other
	// counter after the first schema by its name -- the last poll in which the usage counters poller wrote the field
	// and it came back absent: a served CRD at a previous schema, which has
	// the first-schema counters and not every later field. A record per field
	// because each suppresses the writes it covers for the interval and the
	// fields such a CRD does serve should keep landing. The poller writes and
	// reads the records (newerFieldPruned, noteNewerFieldEcho); the usage
	// gauges' publish reads them on every reconcile, at any age, to hold the
	// pruned fields' samples back (heldUsageFields). Cleared per field by an
	// echo that carries it, per CR by the poller's sweep of departed CRs and
	// when the CR is deleted. updateStatusReady also records status.inference
	// here (inferenceNewerField, through noteInferenceEcho) when the Ready
	// write's echo drops the block, reads it through inferencePruned, and
	// clears it when an echo carries the pair. Under prunedNewerFieldsMu.
	prunedNewerFieldsMu sync.Mutex
	prunedNewerFields   map[string]map[string]time.Time
	// HermesCronGauge reads the agent's kubeagents_hermes_cron_jobs gauge
	// (platformagent_hermes_cron_gauge.go); nil uses the pod scrape. Tests set it.
	HermesCronGauge hermesCronGaugeFunc
	// hermesCronGauges holds each CR's last gauge reading for
	// hermesCronGaugeMaxAge, so a burst of reconciles scrapes the pod once.
	// Under hermesCronGaugesMu.
	hermesCronGaugesMu sync.Mutex
	hermesCronGauges   map[string]hermesCronGaugeReading
	// prunedSizingTier records, per CR, the last write of
	// status.effectiveSizingTier whose echo came back without the field: a
	// served CRD that predates it. resolveSizingTier's write gate treats ""
	// as settled while the record is fresh (usageStatusReprobeInterval), so an
	// operator rolled ahead of its CRD writes and logs the tier once per
	// interval rather than on every pass. Keyed by ObjectKey, value time.Time;
	// cleared by an echo that carries the field, and when the CR is deleted.
	prunedSizingTier   sync.Map
	prunedSizingStatus sync.Map
	sizingUtilState    sync.Map
	sizingNextRequeue  sync.Map

	// steppedBackAt records, per CR, when resolveSizingTier last stepped the
	// sizing latch back from a pod admission refused on a quota
	// (sizingRefusedStep); the gate measures no step up for
	// sizingStepBackHoldInterval after it (sizingStepBackHeld). Keyed by
	// ObjectKey, value time.Time; cleared when the CR is deleted. In memory
	// by design: a restart forgets the hold and measures on the next settled
	// pass.
	steppedBackAt sync.Map

	// credentialProxyWarningsLogged records, per CR, the spec generation whose
	// credential-proxy resources warnings reconcileCredentialProxy last logged,
	// so each generation logs them once. Keyed by ObjectKey, value int64;
	// cleared when the CR is deleted.
	credentialProxyWarningsLogged sync.Map

	// agentAPIAuthWarningsLogged records, per CR, the spec generation whose
	// agent-api-auth resources warnings reconcileWorkload last logged, so each
	// generation logs them once. Keyed by ObjectKey, value int64; cleared when
	// the CR is deleted. Separate from the proxy's gate: the two containers'
	// overrides change independently.
	agentAPIAuthWarningsLogged sync.Map

	// shellSandboxWarningsLogged records, per CR, the spec generation whose
	// shell-sandbox resources warnings reconcileShellSandbox last logged, so
	// each generation logs them once. Keyed by ObjectKey, value int64; cleared
	// when the CR is deleted. Its own gate, as the two above: the overrides
	// change independently.
	shellSandboxWarningsLogged sync.Map

	// kanbanAdmissionWarningsLogged records, per CR, the spec generation whose
	// zero-slot kanban.admission warning reconcileConfigMap last logged, so each
	// generation logs it once. Keyed by ObjectKey, value int64; cleared when
	// the CR is fixed or deleted.
	kanbanAdmissionWarningsLogged sync.Map

	// a2aChartPodsWarned records, per CR, the spec generation and the
	// chart-pods Warning last reported (a2aQuotaAgent), so each generation and
	// reason warns once. Keyed by ObjectKey, value
	// a2aChartPodsWarning; cleared when the CR is deleted.
	a2aChartPodsWarned sync.Map

	// kubeProxyProfileObjectsAbsent records, per CR, that kube-proxy's
	// objects in the profile namespace were found gone or removed while its
	// gate was off, so the passes after it don't read for them again
	// (reconcileKubeProxyProfileObjects). In memory: an operator restart
	// looks once more.
	kubeProxyProfileObjectsAbsent sync.Map

	// sessionCapWarned records, per CR, the SessionCapFitted Warning last
	// recorded (resolveA2ASessionCap), so a cap fitted to the same width
	// warns once rather than on every pass. Keyed by ObjectKey, value the
	// event message; cleared when the CR is deleted and when the cap is no
	// longer fitted.
	sessionCapWarned sync.Map
	// sessionCapPruned records, per CR, when a write's echo came back
	// without the cap (resolveA2ASessionCap), and sessionWarmPruned when one
	// came back with the cap but without status.effectiveWarmSessions, which
	// renders no warm pod until a reprobe finds the field kept.
	// sessionCapReadings is the last known reading of each CR's TASKS width
	// (a2aTasksLiveWidth). All three are keyed by ObjectKey and cleared when
	// the CR is deleted.
	sessionWarmPruned  sync.Map
	sessionCapPruned   sync.Map
	sessionCapReadings sync.Map

	// replicasLimitedLogged records, per CR, the spec generation whose replica
	// cap reconcileWorkload last logged, so each generation logs it once
	// rather than on every requeue. Keyed by ObjectKey, value int64; cleared
	// when the CR is deleted.
	replicasLimitedLogged sync.Map

	// dataVolumeExpansion records, per data claim, what the last growDataClaim
	// pass found: the DataVolumeNotExpanded sentence for that claim, or "" when
	// nothing blocks it. Keyed by the claim's ObjectKey, value string. A claim
	// with no entry was not read by this process yet, and the status writers
	// then leave the condition as it stands. Cleared when the CR is deleted.
	dataVolumeExpansion sync.Map

	// dataVolumeUndersizedWarned records, per data claim, the
	// DataVolumeUndersized Event this process last wrote, so a claim that stays
	// in the same state is warned about once rather than on every pass. Keyed by
	// the claim's ObjectKey, value string; removed when the claim is no longer
	// undersized and cleared when the CR is deleted.
	dataVolumeUndersizedWarned sync.Map

	// foreignFieldMemory holds, per CR, which foreign pod-template fields
	// reportForeignTemplateFields has written an Event for while they stay.
	// Keyed by the CR's ObjectKey, value *foreignFieldMemory; cleared when the
	// CR is deleted.
	foreignFieldMemory sync.Map

	// gatewayLeaseSeen records each A2A gateway Lease this process has seen
	// exist, and gatewayLeaseGoneAt when it first saw a seen one missing:
	// a deletion's recreate is held back from then (ensureA2AGatewayLease).
	// Keyed by the Lease's ObjectKey; cleared when the CR is deleted.
	gatewayLeaseSeen   sync.Map
	gatewayLeaseGoneAt sync.Map
	// gatewayLeaseHold overrides a2aGatewayLeaseRecreateHold; tests only.
	gatewayLeaseHold time.Duration
	// profileHoldNow is the clock the dispatch config's absent-namespace
	// hold reads (profileNamespaceAbsentSinceAnnotation); nil is time.Now.
	// Tests only.
	profileHoldNow func() time.Time

	// APIReader reads straight from the API server, bypassing the manager's cache.
	// Collector discovery looks at Services in namespaces this operator otherwise never
	// touches, and a cached read there would have the manager start — and keep — an
	// informer watching every Service in the cluster, to serve a handful of reads an
	// hour. Nil falls back to the cached client, which is what tests supply.
	APIReader client.Reader

	// RBAC reports the permissions this controller's RBAC markers declare and
	// the API server denies it — an image deployed ahead of its ClusterRole
	// (#1009). Nil never probes, which is what tests and the golden harness
	// supply; see rbac_selfcheck.go.
	RBAC *RBACChecker

	// agentProfilesUnreadable is set at setup when the role cannot read
	// AgentProfiles (AgentProfileAccessDenied). The watch is skipped then, and
	// the identity map renders no profiles rather than listing a kind whose
	// informer would never sync.
	agentProfilesUnreadable bool

	// tiersUnreadable is the same for Tiers (TierAccessDenied): the Tier
	// watch is skipped and the tiers file renders an empty list, which serves
	// the compiled-in tiers, rather than listing a kind whose informer would
	// never sync and stall every next-mode reconcile.
	tiersUnreadable bool
	// schedulesUnreadable is set when the AgentSchedule CRD is missing or the
	// role can't read schedules (SetupWithManager): the built-in renderer
	// then reads and writes no schedule, rather than fail every pass.
	schedulesUnreadable bool

	// Recorder writes Events on the PlatformAgent. Nil records nothing, which
	// is what tests and the golden harness supply (recordEvent).
	//
	// The line between a condition and an Event, drawn once here so the two
	// do not drift. A condition is for a state this reconciler converges on
	// and re-derives on every pass from what it renders and reads back
	// (VolumesDropped, BusProvisioned, A2AGateway, BusCredentialsReady): the
	// pass that owns it writes it, keeps it current and removes it. An Event
	// is for a fact about the live install that something this reconciler
	// ran discovered and no later pass can re-derive without running it
	// again: what the provision Job found on the live TASKS stream
	// (reportA2AProvisionFindings). VolumesDropped went to a condition when
	// there was no recorder, and it stays one, because it is also a state the
	// render re-derives on every pass. An Event costs create;patch on events
	// in the namespaced Role (the Event lands in the agent's namespace),
	// which the RBAC self-check names when an image runs ahead of its role.
	Recorder record.EventRecorder
	// BuiltinSchedules, when set, replaces the built-in schedule table the
	// reconciler renders (builtinSchedules), whatever A2A_AGENT_SCHEDULES
	// says. Tests set it.
	BuiltinSchedules func(*agentv1alpha1.PlatformAgent) []builtinSchedule

	// BrokerControlClient overrides the HTTP client used to query
	// credential-proxy /control/* and /metrics listeners in tests.
	BrokerControlClient *http.Client
	// TierIdentityResults reads the broker's tier-identity probe results;
	// nil reads them from the broker's control listener. Tests inject a fake.
	TierIdentityResults tierIdentityResultsSource
	tierIdentityReads   tierIdentityCache

	// UtilizationReader overrides live PodMetrics + broker /metrics collection
	// for proactive auto-sizing in tests.
	UtilizationReader func(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (SizingUtilizationSample, error)

	// nowFn overrides wall-clock time for deterministic soak/cooldown tests.
	nowFn func() time.Time

	// parkedSince is when this operator process first saw each parked agent
	// (platformagent_park.go), by UID. In memory: a restart starts the
	// settle period again, which only delays a wind-down.
	parkedMu    sync.Mutex
	parkedSince map[types.UID]time.Time

	// busConfigLoadTime stands in for reading a bus server's config_load_time
	// from its /varz (a2aBusReadVarz), in tests. Nil reads it.
	busConfigLoadTime func(ctx context.Context, agent *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (string, error)
	// busVarz stands in for reading a bus server's /varz, in tests: for a
	// reload (a2aBusVarz), where it wins over busConfigLoadTime, which
	// answers a fixed start, and for the version read
	// (a2aBusRunningVersionOf), which busConfigLoadTime doesn't serve.
	busVarz func(ctx context.Context, agent *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error)
	// proxyGeneration stands in for reading a proxy replica's loaded profile
	// map generation from its metrics port (readProxyGeneration), in tests.
	proxyGeneration proxyGenerationReader
	// profileIdentitiesWrittenAt stands in for reading when the identities
	// Secret was written (a2aBusConfigWrittenAt), in tests: the fake client
	// keeps no managedFields.
	profileIdentitiesWrittenAt func(live *corev1.Secret) (time.Time, bool)
	// busConfigWrittenAt stands in for reading when the live bus config
	// Secret was written (a2aBusConfigWrittenAt), in tests: the fake client
	// keeps no managedFields.
	busConfigWrittenAt func(live *corev1.Secret) (time.Time, bool)
	// busTLSWrittenAt stands in for reading when the bus's TLS Secret was
	// last written (a2aBusWatched), in tests: the fake client keeps no
	// managedFields.
	busTLSWrittenAt func(tls *corev1.Secret) (time.Time, bool)
	// busStreamState stands in for reading each bus stream's state from the
	// monitoring endpoint (a2aBusStreamState), in tests.
	busStreamState func(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error)
	// busServerViews stands in for reading each bus server's /jsz
	// (readA2ABusServerViews) in tests.
	busServerViews func(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet) ([]a2aBusServerView, error)
	// busServerStreams stands in for reading one bus server's streams and
	// their replica groups (readA2ABusServerStreams), for tests.
	busServerStreams func(ctx context.Context, agent *agentv1alpha1.PlatformAgent, pod string) (map[string]a2aBusStreamCluster, error)
	// busTopicsStateConn opens the bus connection used to append missing
	// rendered subjects to TOPICS-STATE when the provision Job reports them
	// missing (appendTopicsStateSubjects). Nil defaults to
	// operatorTopicsStateConn, which dials the bus as the operator principal
	// when operatorBusPrincipal() is configured.
	busTopicsStateConn func(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*nats.Conn, error)

	// clusterImageVolumes caches the cluster-wide ImageVolume capability. Server
	// version cannot change without an API server restart, so resolving it once
	// avoids a discovery round-trip on every reconcile of every agent. Only an
	// authoritative probe sets imageVolumeResolved; a failed probe is retried.
	imageVolumeMu       sync.Mutex
	imageVolumeResolved bool
	clusterImageVolumes bool

	// autopilot caches whether the cluster is GKE Autopilot, which picks the
	// credential proxy's default requests (resolveCredentialProxyResourcesFor).
	// The cluster type cannot change under a running operator, so only an
	// authoritative probe sets autopilotResolved; a failed one is retried, and
	// meanwhile the proxy keeps the cluster type it was rendered for, from its
	// cluster-type annotation or, without one, its requests; else Standard
	// (liveCredentialProxyAutopilot).
	autopilotMu       sync.Mutex
	autopilotResolved bool
	autopilot         bool

	// APIServerIP configures the Kubernetes API server control-plane egress CIDR
	// for generated NetworkPolicy manifests.
	APIServerIP string

	// APIServerCIDROverride configures static CIDR overrides for the Kubernetes API server
	// (e.g. from KUBERNETES_API_SERVER_CIDR).
	APIServerCIDROverride string

	// DNSClusterIPOverride configures static override for the Cluster DNS Service ClusterIP
	// (e.g. from KUBERNETES_DNS_CLUSTER_IP or --kubernetes-dns-cluster-ip).
	DNSClusterIPOverride string

	// MetadataDaemonIPOverride configures static override for the Workload Identity metadata daemon IP
	// (e.g. from KUBERNETES_METADATA_DAEMON_IP or --kubernetes-metadata-daemon-ip).
	MetadataDaemonIPOverride string

	// OperatorNamespace is the namespace this operator's pods run in, from
	// POD_NAMESPACE (OperatorNamespaceEnv), which both install paths set on
	// the manager container from the Downward API. The gateway and broker
	// NetworkPolicies admit the operator's pods in it on the metrics ports,
	// for the usage counters poller (usage_counters_poller.go); empty, as
	// under `make run` off the cluster, renders no such rule.
	OperatorNamespace string

	// calloutStatus reads an auth callout pod's /status for the
	// A2AIdentityMapApplied condition (#4487); nil is the HTTP reader.
	calloutStatus calloutStatusReader

	// inferenceKeyProbe asks an inference gateway pod what it answers to a
	// caller key, for the InferenceKeysServed condition (inference_keys.go);
	// nil is the HTTP prober. inferenceKeysServedFor holds, per agent, the
	// map and pods the last Served verdict probed, so a pass with nothing
	// new sends no probe.
	inferenceKeyProbe      inferenceKeyProber
	inferenceKeysServedFor sync.Map
	// inferenceKeysCRD caches whether the served PlatformAgent CRD has
	// status.inferenceKeys, per CRD resourceVersion.
	inferenceKeysCRD inferenceKeysCRDCache

	// UniverseDomainDetector probes the GKE metadata server for the host
	// cluster's Google Cloud API universe domain; nil in offline unit and
	// golden tests disables the network probe.
	UniverseDomainDetector   func(ctx context.Context) (domain string, determined bool)
	universeDomainMu         sync.Mutex
	universeDomainResolved   bool
	discoveredUniverseDomain string

	// otelEndpoint caches the discovered OpenTelemetry collector, cluster-wide — there
	// is one collector per cluster, not one per agent. Unlike the ImageVolume
	// capability this expires (otelDiscoveryTTL): a Service can appear or move at any
	// time. See discoveredOTLPEndpoint for the "" / not-determined distinction.
	// otelProbedAt is when a probe was last attempted, successful or not. It exists
	// only to rate-limit retries: an inconclusive probe caches nothing, so without a
	// floor an API outage has every reconcile of every agent re-run the whole sweep.
	otelMu         sync.Mutex
	otelResolved   bool
	otelEndpoint   string
	otelResolvedAt time.Time
	otelProbedAt   time.Time
}

// The markers below are the operator's whole Kubernetes authority: controller-gen renders them
// into config/rbac/role.yaml, and hack/sync-chart-manifests.sh copies that into the chart. A
// marker without `namespace=` lands in the ClusterRole; one with it lands in the Role document
// beside it, which both install paths bind in the install namespace and in the profile
// namespace. Each cluster-scoped rule is here for one of four reasons, named on the rule
// or the group it sits in:
//
//   - CR: the PlatformAgent, AgentPlugin and AgentProfile resources, which the manager watches
//     in every namespace because nothing fixes the namespace a CR is created in.
//   - render: an object kind the operator creates for an agent, in that agent's namespace or
//     the profile namespace beside it, and watches through a cluster-wide informer for drift.
//     The reads stay cluster-scoped for that informer; the writes are namespaced.
//   - escalation prevention: a read the operator never does itself but must hold, because
//     buildMinimalPlatformRole grants it to the agent's audit ClusterRole and the API server
//     refuses to let a subject grant a permission it does not hold.
//   - operator read: something the operator reads by name or lists for itself.
//
// Every rendered kind is split the same way Secrets are: `get`, `list` and `watch` cluster-wide,
// `create`, `update`, `patch` and `delete` in the Role document, because the operator writes each
// of them only in the namespace of the PlatformAgent it reconciles or that namespace's profile
// namespace. The ClusterRole carries no write verb on a namespaced kind other than the custom
// resources. tests/test_operator_secrets_grant.py and the C5 conformance test pin that shape;
// docs/designs/operator-namespaced-write-verbs.md is the inventory and the reasoning.
//
// CR. Every write verb here has a caller, and tests/test_operator_secrets_grant.py names it
// per verb: `update` on platformagents is the finalizer (Add/RemoveFinalizer with r.Update)
// and `patch` the bus-stream annotation merge patch; the status writes are Status().Update
// and Status().Patch; `update` on platformagents/finalizers is what the API server's
// owner-references admission requires of an owner whose rendered objects carry
// blockOwnerDeletion (SetControllerReference). The reads are the informers (list, watch),
// the Lists outside them (the webhook's, the usage poller's, the bus-stream check's) and the
// uncached Gets of a PlatformAgent (r.APIReader, podReader, a2aReader). The reads on
// platformagents/status are escalation prevention: buildPlatformLocalRole grants the agent's
// local Role get;list;watch on platformagents and platformagents/status, and the API server
// refuses a Role whose grantor does not hold every verb in it (a grant on the resource does
// not cover the subresource), so without them reconcileRBAC fails on every new agent. `get`
// on the other status subresources and on agentplugins has no sender and stays as the read
// half of a kind the controller writes or watches. The operator never creates or deletes a
// PlatformAgent, and never updates an AgentPlugin's status whole, so those verbs are not here.
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=platformagents,verbs=get;list;watch;update;patch
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=platformagents/status,verbs=get;list;watch;update;patch
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=platformagents/finalizers,verbs=update
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=agentplugins,verbs=get;list;watch
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=agentplugins/status,verbs=get;patch
// Render: the agent, broker, gateway and bus workloads, and the profile pools. Reads cluster-wide
// (the informers; escalation prevention); writes namespaced.
// +kubebuilder:rbac:groups=apps,resources=deployments;statefulsets,verbs=get;list;watch
// +kubebuilder:rbac:groups=apps,resources=deployments;statefulsets,verbs=create;update;patch;delete,namespace=kubeagents-system
// Escalation prevention, with two operator reads on the same grant: resolveNetpolProfile
// reads the gke-metadata-server DaemonSet to discover its port (issue #747 B4), and
// a2aCalloutHasOlderPods lists ReplicaSets to tell an old callout pod from a new one.
// +kubebuilder:rbac:groups=apps,resources=daemonsets;replicasets,verbs=get;list;watch
// Render: the agent's ServiceAccounts, data claims, config, Services and (mode next) session
// pods; escalation prevention for the reads. The pod writes are a dry-run create (the sizing
// probe), the stuck-NATS-pod delete, and what the gateway Role grants. Reads cluster-wide; writes
// namespaced.
// +kubebuilder:rbac:groups="",resources=serviceaccounts;persistentvolumeclaims;configmaps;services;pods,verbs=get;list;watch
// +kubebuilder:rbac:groups="",resources=serviceaccounts;persistentvolumeclaims;configmaps;services;pods,verbs=create;update;patch;delete,namespace=kubeagents-system
// Render: `jobs` for the mode-next provisioning Job and the scope publisher, and what the
// dispatcher's Jobs Role grants in the profile namespace. Reads cluster-wide; writes namespaced.
// +kubebuilder:rbac:groups=batch,resources=jobs,verbs=get;list;watch
// +kubebuilder:rbac:groups=batch,resources=jobs,verbs=create;update;patch;delete,namespace=kubeagents-system
// `dispatchjobtemplates` are the dispatcher Job admission policy's params in
// <ns>-profiles (agentprofile_job_template.go), which the operator alone
// writes; no Role it renders grants a write on the kind (the dispatcher's Jobs
// Role grants get, to read the template its config names), and the built-in
// admin and edit roles don't aggregate it. `podtemplates` create only: the server-side dry
// run that defaults a Job template (defaultedJobTemplate), which stores
// nothing. The writes are namespaced like every other rendered kind's. The
// reads stay cluster-wide, like every other kind's, for the teardown walk:
// deleteDispatcherJobsAndTemplates lists the kind in <ns>-profiles on every
// deletion, without checking that the namespace or a RoleBinding in it
// exists, so a namespaced read would be a 403 wherever that RoleBinding is
// absent (the API server authorises a namespaced list before it looks for
// the namespace). The install creates the profile namespace and binds the
// namespaced Role there in the same apply (the chart, or config/profiles
// under make deploy), which is what lets the namespaced
// writes reach it (the ClusterRole form approved by @bnaylor on 2026-10-30
// and 2026-10-31, #3655 PR 6, predates that binding).
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=dispatchjobtemplates,verbs=get;list
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=dispatchjobtemplates,verbs=create;update;patch;delete,namespace=kubeagents-system
// +kubebuilder:rbac:groups="",resources=podtemplates,verbs=create,namespace=kubeagents-system
// `get` on the dispatcher Job admission policy and its binding: before the
// dispatcher gets its Jobs Role, the operator checks both are in the cluster
// as rendered (dispatcherJobPolicyInPlace). Read by name, uncached; no list,
// watch or write. Pending @bnaylor's sign-off (#3655 PR 6).
// +kubebuilder:rbac:groups=admissionregistration.k8s.io,resources=validatingadmissionpolicies;validatingadmissionpolicybindings,resourceNames=kube-agents-a2a-dispatcher-job,verbs=get
// Escalation prevention for `nodes`, `namespaces`, `events`, `persistentvolumes` and `pods/log`,
// which buildMinimalPlatformRole grants to the agent audit ClusterRole (the operator never reads
// an Event; the Recorder's writes are the next marker). Operator reads: `limitranges` (the sizing
// profile reads the agent namespace's LimitRange) and `endpoints` (the control-plane endpoint for
// the egress policy).
// +kubebuilder:rbac:groups="",resources=namespaces;nodes;events;persistentvolumes;limitranges;endpoints;pods/log,verbs=get;list;watch
// events create;patch: the Recorder's writes (see the field); patch is what
// the recorder uses to bump the count on a repeat of the same Event. An Event
// lands in the namespace of the PlatformAgent it is about, or the operator's
// own for the leader-election recorder, so the grant is namespaced.
// +kubebuilder:rbac:groups="",resources=events,verbs=create;patch,namespace=kubeagents-system
// Render: the `resourcequotas` writes exist for the mode-next session-pod quota (the
// enforcement half of the session cap) and the profile quota; everything else only
// reads quotas. Reads cluster-wide; writes namespaced.
// +kubebuilder:rbac:groups="",resources=resourcequotas,verbs=get;list;watch
// +kubebuilder:rbac:groups="",resources=resourcequotas,verbs=create;update;patch;delete,namespace=kubeagents-system
// Operator read. storageclasses get: growDataClaim reads a data claim's class by name, around
// the cache, to learn whether the claim can expand. Read-only, and no list or
// watch, so a cached read cannot be added by accident.
// +kubebuilder:rbac:groups=storage.k8s.io,resources=storageclasses,verbs=get
// Escalation prevention: the audit ClusterRole's read set. The operator itself reads none of
// these but `runtimeclasses` (validateRuntimeClass resolves the sandbox's class by name).
// +kubebuilder:rbac:groups=metrics.k8s.io,resources=nodes;pods,verbs=get;list;watch
// +kubebuilder:rbac:groups=autoscaling,resources=horizontalpodautoscalers,verbs=get;list;watch
// +kubebuilder:rbac:groups=batch,resources=cronjobs;jobs,verbs=get;list;watch
// +kubebuilder:rbac:groups=node.k8s.io,resources=runtimeclasses,verbs=get;list;watch
// +kubebuilder:rbac:groups=networking.k8s.io,resources=ingresses,verbs=get;list;watch
// Render: the agent's leader Role grants `leases` in its namespace, so the operator must hold
// the verbs it grants there; the gateway lease and the operator's own election lease are in the
// same namespaces. Reads cluster-wide (the Lease informer); writes namespaced.
// +kubebuilder:rbac:groups=coordination.k8s.io,resources=leases,verbs=get;list;watch
// +kubebuilder:rbac:groups=coordination.k8s.io,resources=leases,verbs=create;update;patch;delete,namespace=kubeagents-system
// Render: the agent's egress and ingress policies, the profile fence and the disruption
// budgets. Reads cluster-wide; writes namespaced.
// +kubebuilder:rbac:groups=networking.k8s.io,resources=networkpolicies,verbs=get;list;watch
// +kubebuilder:rbac:groups=networking.k8s.io,resources=networkpolicies,verbs=create;update;patch;delete,namespace=kubeagents-system
// +kubebuilder:rbac:groups=networking.gke.io,resources=fqdnnetworkpolicies,verbs=get;list;watch
// +kubebuilder:rbac:groups=networking.gke.io,resources=fqdnnetworkpolicies,verbs=create;update;patch;delete,namespace=kubeagents-system
// +kubebuilder:rbac:groups=policy,resources=poddisruptionbudgets,verbs=get;list;watch
// +kubebuilder:rbac:groups=policy,resources=poddisruptionbudgets,verbs=create;update;patch;delete,namespace=kubeagents-system
// Render: the agent's RBAC. The cluster-scoped objects are the audit ClusterRole and its
// binding (kubeagents:minimal:<ns>:<name>), the broker's TokenReview ClusterRole and binding
// (kubeagents:tokenreview:<ns>:<name>) and, under mode next, the callout's binding
// (kubeagents:a2a-callout-tokenreview:<ns>:<name>); the namespaced ones are the local, leader,
// gateway, callout, dispatcher and scope-publisher Roles. Every name carries the agent's
// namespace and name, so `resourceNames` cannot pin them, and the informers that watch them for
// drift need unscoped `list` and `watch`. The Role and RoleBinding writes are namespaced: the
// operator renders them in the agent's namespace and the profile namespace and nowhere else.
// What bounds the cluster-scoped grant is the API server's escalation check: the operator holds
// no `escalate`, so no role it authors or binds can carry a permission the operator does not
// itself hold, and the one `bind` below is scoped by name.
// +kubebuilder:rbac:groups=rbac.authorization.k8s.io,resources=clusterroles;clusterrolebindings,verbs=get;list;watch;create;update;patch;delete
// +kubebuilder:rbac:groups=rbac.authorization.k8s.io,resources=roles;rolebindings,verbs=get;list;watch
// +kubebuilder:rbac:groups=rbac.authorization.k8s.io,resources=roles;rolebindings,verbs=create;update;patch;delete,namespace=kubeagents-system
// The split credential broker verifies its callers with a TokenReview. The operator has to
// hold that permission in order to grant it; it confers no read access and cannot mint a token.
// +kubebuilder:rbac:groups=authentication.k8s.io,resources=tokenreviews,verbs=create
//
// The A2A auth callout also verifies callers with a TokenReview, and under mode next the
// operator binds it to the built-in system:auth-delegator ClusterRole. RBAC escalation
// prevention refuses that binding unless the operator either holds every permission in the
// role it is granting or holds `bind` on that role by name. It holds tokenreviews/create
// above but not subjectaccessreviews/create, which system:auth-delegator also carries — so
// without this line the binding is refused at runtime and the callout never gets TokenReview,
// on every install that turns next on. Measured against a real API server, not inferred:
// without it, "attempting to grant RBAC permissions not currently held"; with it, allowed.
// `bind` scoped by resourceNames is the narrow form — it permits granting this one role and
// confers none of its permissions on the operator itself.
// +kubebuilder:rbac:groups=rbac.authorization.k8s.io,resources=clusterroles,resourceNames="system:auth-delegator",verbs=bind
// Escalation prevention: buildMinimalPlatformRole grants CRD reads to the agent. The operator
// also reads the PlatformAgent CRD itself, by name and uncached, to check its schema has
// status.inferenceKeys before writing any inference gateway key (servedCRDHasInferenceKeys).
// +kubebuilder:rbac:groups=apiextensions.k8s.io,resources=customresourcedefinitions,verbs=get;list;watch
// The GitOps reconcilers' objects, read-only, for the same escalation-prevention reason
// as `nodes` above: buildMinimalPlatformRole grants them to the agent, so the operator
// must hold them to apply that role. The operator itself never reads them.
// +kubebuilder:rbac:groups=argoproj.io,resources=applications,verbs=get;list;watch
// +kubebuilder:rbac:groups=kustomize.toolkit.fluxcd.io,resources=kustomizations,verbs=get;list;watch
// +kubebuilder:rbac:groups=source.toolkit.fluxcd.io,resources=gitrepositories;ocirepositories,verbs=get;list;watch
// +kubebuilder:rbac:groups=configsync.gke.io,resources=rootsyncs;reposyncs,verbs=get;list;watch
//
// Secrets, read, cluster-wide. `get` is for two by-name readers: checkShellSandboxKeys asks
// whether the sandbox's authorized-keys Secret exists so the status can say so, and never reads
// a value out of one; stampSecretEnvHash reads the values of the Secret keys a pod consumes as
// environment and digests them onto the pod template, so rotating one rolls the pod
// (platformagent_secret_hash.go). `list` and `watch` are escalation prevention only:
// the agent's audit ClusterRole can carry `get`/`list`/`watch` on `secrets` (when
// spec.security.disallowSecretsRead is false, or an existing install's live role already holds
// the rule; resolveMinimalRoleSecretsRead) (read through `<agent>-kube-proxy`, where KUBE_PROXY_REDACT_SECRETS=true strips
// `.data`, `.stringData` and `last-applied-configuration`), and the API server refuses a grant
// the operator does not hold. The operator itself never lists or watches a Secret: every read
// goes by name through r.APIReader (a2aReader), never the manager's cache, because a cached Get
// of a type the manager does not watch would start a cluster-wide Secret informer and hold
// every Secret in the cluster in memory. tests/test_operator_secrets_grant.py refuses a
// Secret list call or a Secret informer in controller code. resolveMinimalRoleSecretsRead reads the
// self-check's denial of these two verbs (rbacSecretsListLabel, rbacSecretsWatchLabel) to keep
// an upgraded install's minimal role as it is, which is why this marker stays cluster-scoped:
// a namespaced tuple is labelled differently and the match would miss.
// +kubebuilder:rbac:groups="",resources=secrets,verbs=get;list;watch
//
// Secrets, write, namespaced. The operator writes a Secret only in the namespace of the
// PlatformAgent it reconciles and in that namespace's profile namespace (every call site
// builds its key from agent.Namespace or profileNamespaceName(agent)), so the write verbs are
// a Role: `namespace=` makes controller-gen render a Role beside the ClusterRole in role.yaml,
// the kustomize overlay rewrites the literal to the deployed namespace and config/profiles
// carries the copy for the profile namespace, and the chart renders the same rules as a Role
// in the release namespace and in the profile namespace. A PlatformAgent in any other
// namespace needs that Role and a RoleBinding there. The writers:
// ensureKubeProxyTLSSecret creates and renews the kube-proxy TLS Secret on every install;
// ensureProfileIdentitiesSecret creates and rewrites the profile identity map's Secret on every
// install; ensureCredentialProxyControlSecret creates the broker's control Secret under
// `sizingProfile: auto`; the
// mode-next A2A stack creates, repairs, patches and deletes the NATS credentials, config, TLS,
// callout-key, inject-token, door-token and MCP-access Secrets it generates; and
// reconcileInferenceKeys creates and repairs the inference gateway caller-key Secrets and their
// map in the install namespace, and creates, repairs and deletes the profile tiers' key Secrets
// in the profile namespace. Because the Role is bound in those two namespaces alone, the
// operator can write a Secret nowhere else.
// +kubebuilder:rbac:groups="",resources=secrets,verbs=create;update;patch;delete,namespace=kubeagents-system

// isPlatformAgentConflict reports whether err is an optimistic concurrency conflict
// (409 Conflict) specifically on a PlatformAgent custom resource (Group: kubeagents.x-k8s.io,
// Resource/Kind: platformagents). Conflicts on owned objects (ConfigMaps, Secrets, Deployments,
// NetworkPolicies) return false so they propagate as reconciler errors and surface in
// controller_runtime_reconcile_errors_total (#2281).
func isPlatformAgentConflict(err error) bool {
	if !errors.IsConflict(err) {
		return false
	}
	var statusErr *errors.StatusError
	if goerrors.As(err, &statusErr) && statusErr.ErrStatus.Details != nil {
		d := statusErr.ErrStatus.Details
		return d.Group == platformAgentGroupResource.Group && d.Kind == platformAgentGroupResource.Resource
	}
	return false
}

func (r *PlatformAgentReconciler) Reconcile(ctx context.Context, req ctrl.Request) (result ctrl.Result, retErr error) {
	log := logf.FromContext(ctx)

	// Optimistic concurrency conflicts (409 Conflict) on PlatformAgent updates
	// (spec, finalizer, or status updates) occur when owned-object watch events
	// race ahead of the status watch stream or when concurrent reconcile passes
	// update the CR. Instead of letting controller-runtime log an unhandled
	// Reconciler error and increment reconcile_errors_total, requeue cleanly
	// via the workqueue rate limiter so the informer cache catches up and the
	// next pass reconciles against the fresh ResourceVersion (#2281).
	// Owned-object conflicts (e.g. ConfigMaps, Secrets, Deployments) are not
	// caught here and propagate as errors to preserve telemetry and diagnostics.
	defer func() {
		if isPlatformAgentConflict(retErr) {
			log.Info("PlatformAgent update conflict; requeuing cleanly",
				"name", req.Name,
				"namespace", req.Namespace,
				"error", retErr,
			)
			result = ctrl.Result{Requeue: true}
			retErr = nil
		}
	}()

	instance := &agentv1alpha1.PlatformAgent{}
	if err := r.Get(ctx, req.NamespacedName, instance); err != nil {
		if errors.IsNotFound(err) {
			// The AgentPlugin watch enqueues spec.agentRef, so this also fires for
			// plugins pointing at an agent that does not exist. Tell them so, rather
			// than leaving a mistyped agentRef silently statusless forever.
			r.markOrphanedPlugins(ctx, req.Namespace, req.Name)
			usageMetrics.forget(req.Namespace, req.Name)
			inferenceMetrics.forget(req.Namespace, req.Name)
		}
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	// The pass's profile-namespace failures, for the ProfileNamespaceReady
	// condition the status writers set (profile_namespace_condition.go).
	ctx = withProfileNamespaceFailures(ctx)
	// The cluster's other PlatformAgents, for the SinglePlatformAgent
	// condition the status writers set (platformagent_single.go).
	ctx = r.withPlatformAgentPeers(ctx, instance)
	// The pass's foreign pod-template fields, for the ForeignPodTemplateFields
	// condition the status writers set (foreign_template_fields.go).
	ctx = withForeignTemplateFields(ctx)
	// The pass's held broker handoff, for the CredentialProxyHandoffHeld
	// condition the status writers set (credential_proxy_handoff_currency.go).
	ctx = withCredentialProxyHandoffHeld(ctx)
	// A bus migration's Jobs and pods are not watched, so while one runs
	// every return polls it (busMigrationRequeue), whichever branch it takes;
	// a clean requeue and an error keep their own retry.
	defer func() {
		if retErr != nil || result.Requeue {
			return
		}
		if d := busMigrationRequeue(instance); d > 0 && (result.RequeueAfter == 0 || result.RequeueAfter > d) {
			result.RequeueAfter = d
		}
	}()
	// The gauges carry the CR as read, on every reconcile: an operator restart
	// serves the fleet on its first pass, and a status write by any writer is
	// published on the reconcile it re-enqueues, so no writer publishes itself.
	// While the served CRD prunes a status.usage field the zero read back
	// means unknown, not idle, so that field's sample is held back, the whole
	// block or field by field as the writers recorded it (heldUsageFields).
	usageMetrics.publishPhase(instance)
	inferenceMetrics.publish(instance)
	usageMetrics.publishUsageExcept(instance, r.heldUsageFields(instance))

	log.Info("Reconciling PlatformAgent", "name", instance.Name, "namespace", instance.Namespace)

	// projectId became required, but CRs stored before that change still
	// reconcile. Without the full triple the credential proxy bootstrap is
	// skipped and kubectl silently resolves to localhost:8080, so say so
	// loudly rather than letting the agent discover it at runtime.
	if h := instance.Spec.Harness; h == nil || h.ProjectID == "" || h.Location == "" || h.ClusterName == "" {
		log.Info("WARNING: spec.harness needs projectId, location, and clusterName; "+
			"without all three the credential proxy skips its kubeconfig bootstrap and kubectl will not reach any cluster",
			"name", instance.Name, "namespace", instance.Namespace)
	}

	// The forge declaration is checked against its provider's rules at
	// admission. CRs stored before a rule tightened still reconcile, but
	// subsequent updates will be rejected by the validating webhook until
	// corrected. Warn loudly so an administrator discovers un-updatable CRs
	// immediately upon operator upgrade. Both spellings go through ValidateGit,
	// the same call admission makes, so the warning cannot pass a declaration
	// the webhook refuses. It names the refused fields, not their values: a
	// clone URL can carry a token, and this is logged on every reconcile.
	if instance.Spec.Integration != nil {
		if err := instance.Spec.Integration.ValidateGit(); err != nil {
			log.Info("WARNING: spec.integration.forges/repositories (or the deprecated spec.integration.github) is invalid; "+
				"updates to this PlatformAgent will be rejected by the admission webhook until corrected",
				"name", instance.Name, "namespace", instance.Namespace, "fields", gitProblemFields(&instance.Spec.Integration.IntegrationSpec))
		}
		r.recordIntegrationWarnings(instance)
	}
	r.recordRetiredBridgeExecutor(instance)
	// 1. Intercept Deletion
	if !instance.ObjectMeta.DeletionTimestamp.IsZero() {
		r.forgetA2ABusWalk(instance)
		r.forgetParked(instance.UID)
		return r.handleDeletion(ctx, instance)
	}

	// After the deletion intercept: a CR on its way out needs no advice on its
	// spec, and a pass after handleDeletion forgot the record would re-insert it.
	r.recordDriftDetectorNotHonoured(instance)

	// 1a. spec.hold, for kube-proxy and the broker, before any step that can
	// fail or park the reconcile: an operator's kill switch must not wait on an
	// unrelated fault. In no pod-template hash: both re-read the mounted file,
	// so a hold rolls nothing.
	if err := r.reconcileHoldConfigMap(ctx, instance); err != nil {
		return ctrl.Result{}, err
	}

	// 1b. Move a stored spec.mode "today" to "next" (mode_migration.go). The
	// render below does not read the field; this keeps the object truthful.
	if migrated, err := r.migrateRetiredMode(ctx, instance); err != nil || migrated {
		return ctrl.Result{}, err
	}

	// 2. Add Finalizer if not present
	if !controllerutil.ContainsFinalizer(instance, platformAgentFinalizer) {
		controllerutil.AddFinalizer(instance, platformAgentFinalizer)
		if err := r.Update(ctx, instance); err != nil {
			return ctrl.Result{}, err
		}
		// Return immediately after update to fetch the fresh ResourceVersion, preventing OptimisticLockErrors
		return ctrl.Result{}, nil
	}

	// 2a. The AgentSchedule creator policy's param in this namespace
	// (schedule_runners.go), before any step that can fail or park the pass:
	// a schedule reconcile reads it, and must not find a list that left out a
	// gateway, or kept one whose agent is gone.
	if err := r.syncScheduleRunners(ctx, instance); err != nil {
		return ctrl.Result{}, err
	}

	// 2c. Say on the status when the ClusterRole is behind this image, before
	// any step that could fail on it: a reconcile that errors below never
	// reaches updateStatusReady, and without this the only trace of the skew
	// is the `Reconciler error` loop itself (#1009). Writes status and carries
	// on; nothing here withholds a step.
	rbacDegraded, err := r.reportRBACSkew(ctx, instance)
	if err != nil {
		return ctrl.Result{}, err
	}

	// 2d. BusCredentialsReady, written on the way out rather than at a point in
	// the sequence below.
	//
	// It was at the bottom, under everything, which meant a reconcile that
	// parked Degraded above it neither wrote it nor cleared it. Moving it up to
	// just after the bus step fixed two of those parks and left four: the
	// refusals at 9b, 9c, 10 and 11e all return above the bus
	// step, and the bus step cannot move above them because it renders on top
	// of what they withhold. There is no position in the sequence that works,
	// so this is not a position in the sequence.
	//
	// Skipping the write is worse than it sounds, and the reason is
	// updateStatusDegraded: it writes Ready alone and preserves every other
	// condition, so the last BusCredentialsReady stands unchallenged for as
	// long as the refusal does. The CR reports a callout serving a named map
	// version through a Deployment that may since have lost every replica.
	//
	// DispatcherJobMode is written on the way out for the same reasons, from
	// the dispatcher step's verdict (syncDispatcherJobMode). A pass that did
	// not reach it leaves it as it was.
	busCredsMapVersion := ""
	var dispatcherJobMode, dispatcherCeiling, inferenceKeysServed, proxyProfileMapLoaded *metav1.Condition
	exitWrite := func(condition string, err error) {
		if err == nil {
			return
		}
		if retErr == nil {
			retErr = err
			return
		}
		// The reconcile is already failing and will requeue. If the
		// failure is already a PlatformAgent conflict being requeued cleanly,
		// a subsequent conflict writing the condition is the same race
		// and should not log an Error with a stack trace.
		if isPlatformAgentConflict(retErr) && errors.IsConflict(err) {
			log.Info("Conflict writing "+condition+"; pass already requeuing on conflict", "error", err)
		} else {
			log.Error(err, "could not write "+condition)
		}
	}
	defer func() {
		exitWrite(busCredentialsReadyCondition, r.syncBusCredentialsReady(ctx, instance, true, busCredsMapVersion))
		exitWrite(dispatcherCeilingCondition, r.syncDispatcherCeiling(ctx, instance, dispatcherCeiling))
		exitWrite(sessionHarnessCondition, r.syncSessionHarness(ctx, instance))
		exitWrite(runClaimsCondition, r.syncRunClaims(ctx, instance))
		exitWrite(a2aConsoleCondition, r.clearRetiredA2AConsoleCondition(ctx, instance))
		exitWrite(inferenceKeysServedCondition, r.syncInferenceKeysServed(ctx, instance, inferenceKeysServed))
		exitWrite(proxyProfileMapLoadedCondition, r.syncProxyProfileMapLoaded(ctx, instance, proxyProfileMapLoaded))
		// Last, so it outlives every status writer of its pass
		// (TestDispatcherJobModeOutlivesTheStatusWritersOfItsPass).
		exitWrite(dispatcherJobModeCondition, r.syncDispatcherJobMode(ctx, instance, dispatcherJobMode))
	}()

	// 2y. One PlatformAgent per namespace (platformagent_park.go): a newer
	// agent in a namespace that holds an older one is parked. It renders
	// nothing below, winds down what it already runs, and acts on nothing
	// of the active agent's. After 2a (the namespace's ScheduleRunners lists
	// only the active agent's gateway) and the status steps above, before
	// any refusal or render.
	if parked, res, err := r.parkIfNotActive(ctx, instance); parked {
		return res, err
	}

	// Whether the provenance admission policy holds
	// (platformagent_provenance_policy.go), before the Hermes cron step, which
	// trusts the migration's marks only while it does. Here, ahead of every
	// refusal and of steps 3-9, any of which may end the pass: the condition
	// is documented as read fresh on every reconcile, and it depends on none
	// of them, so a refused or failing pass must not leave it stale or unset.
	r.reconcileProvenancePolicy(ctx, instance)

	// 2z. Refuse an override that names one of the operator's own
	// ServiceAccounts, before step 3 writes it with the broker's Workload
	// Identity annotation. The webhook refuses it at admission, but the chart
	// ships the webhook off and it fails open, so this is the check that holds.
	// The same rescue as the volume refusal below: keep the guardrails, render
	// no workload. A restricted name (RestrictedServiceAccountName) is refused
	// the same way, under its own reason.
	saReason, msg := reasonReservedServiceAccount, ReservedServiceAccountOverride(instance)
	if msg == "" {
		saReason, msg = reasonRestrictedServiceAccount, RestrictedServiceAccountOverride(instance)
	}
	if msg != "" {
		log.Info(msg)
		guardrailErr := r.reconcileAgentNetworkGuardrails(ctx, instance)
		if statusErr := r.updateStatusDegraded(ctx, instance, saReason, msg, brokerNotReconciled); statusErr != nil {
			return ctrl.Result{}, statusErr
		}
		if guardrailErr != nil {
			return ctrl.Result{}, guardrailErr
		}
		return ctrl.Result{}, nil
	}

	// 2z'. Refuse a repository declaration the token minter cannot hold
	// (minterListVerdict), before this step renders anything: not the
	// repository lists, not a minter policy, not a workload. The webhook
	// refuses the same spec at admission where it is on, but the chart ships
	// it off and it admits on a read error, so this is the check that holds.
	// What already runs keeps running as it was last rendered. A read error
	// here returns the error: the pass is retried, nothing is rendered and
	// nothing is parked on it. A stored list that does not parse, or an
	// organisation that does not resolve, under a spec that adds GitHub
	// repositories to the lists returns an error too, and nothing is merged
	// or rendered, but that one is reported on the status
	// (minterListHoldError).
	//
	// A refused pass writes nothing that is read from the refused spec. It
	// still prunes the minter policies of repositories that have left the
	// stored lists (pruneStoredMinterPolicies), which reads the stored state
	// alone, so an administrator's removal is a revocation while parked too.
	minterRefusal, minterRefusalStored, err := minterListVerdict(ctx, r.Client, instance, true)
	if err != nil {
		// A hold is an input an administrator has to repair, so it is
		// reported on the status, with what ValidateGit refuses in front
		// where there is any: the field path of the entry is what says where
		// to look. The reason is an existing one: InvalidGitRepoURL, which a
		// refused entry already has, and CorruptManagedRepos, which until
		// now was for managed_repos alone and here also names a
		// context_repos or project_repos that does not parse. The error is
		// still returned, and nothing is merged or rendered. A read error
		// stays bare: it is retried and nothing is reported for it.
		//
		// The status quotes the refused value, as the InvalidGitRepoURL
		// status always has. The log line does not: it names the fields, as
		// the warning above does, because a clone URL can carry a token and
		// this is logged on every retry. The hold's own text, which is also
		// the returned error, quotes no value.
		var hold *minterListHoldError
		if goerrors.As(err, &hold) {
			message := hold.Error()
			fields := ""
			if instance.Spec.Integration != nil {
				if gitErr := instance.Spec.Integration.ValidateGit(); gitErr != nil {
					message = fmt.Sprintf(minterListHoldGitProblemsFmt, gitProblemList(gitErr), message)
					fields = gitProblemFields(&instance.Spec.Integration.IntegrationSpec)
				}
			}
			log.Info(hold.Error(), "fields", fields)
			guardrailErr := r.reconcileAgentNetworkGuardrails(ctx, instance)
			if statusErr := r.updateStatusDegraded(ctx, instance, hold.reason, message, brokerNotReconciled); statusErr != nil {
				return ctrl.Result{}, statusErr
			}
			if guardrailErr != nil {
				return ctrl.Result{}, guardrailErr
			}
		}
		return ctrl.Result{}, err
	}
	if minterRefusal != "" {
		if minterRefusalStored {
			minterRefusal += minterListStoredRefusedParkedSuffix
		} else {
			minterRefusal += minterListRefusedParkedSuffix
		}
		log.Info(minterRefusal)
		guardrailErr := r.reconcileAgentNetworkGuardrails(ctx, instance)
		pruneHeld, syncErr := r.pruneStoredMinterPolicies(ctx, instance)
		if len(pruneHeld) > 0 {
			minterRefusal += fmt.Sprintf(minterPruneHeldParkedFmt, instance.Name+gitopsStateConfigMapSuffix, minterHeldShown(pruneHeld))
		}
		if statusErr := r.updateStatusDegraded(ctx, instance, reasonMinterPolicyListRefused, minterRefusal, brokerNotReconciled); statusErr != nil {
			return ctrl.Result{}, statusErr
		}
		if guardrailErr != nil {
			return ctrl.Result{}, guardrailErr
		}
		return ctrl.Result{}, syncErr
	}

	// 3. Reconcile Service Account (with Workload Identity annotation): the
	// broker's. And the gateway's own, which carries none.
	if err := r.reconcileServiceAccount(ctx, instance); err != nil {
		return ctrl.Result{}, err
	}
	if err := r.reconcileGatewayServiceAccount(ctx, instance); err != nil {
		return ctrl.Result{}, err
	}
	// 3b. Reconcile RBAC (ClusterRole and ClusterRoleBindings)
	if err := r.reconcileRBAC(ctx, instance); err != nil {
		return ctrl.Result{}, err
	}

	// 4. Reconcile PVC for agent persistent data
	if err := r.reconcilePVC(ctx, instance); err != nil {
		return ctrl.Result{}, err
	}

	// 5. Resolve agent plugins
	agentPlugins, err := r.resolveAgentPlugins(ctx, instance)
	if err != nil {
		return ctrl.Result{}, err
	}
	// The same list, for the status writers' report of the CR volumes the
	// render drops under a plugin's volume name (#9034).
	ctx = withAttachedPlugins(ctx, agentPlugins)
	// And the image-volume answer, resolved once here for the render and the
	// status writers both, so the writers report the staging-name drop the
	// render made (#9120).
	ctx = withImageVolumeSupport(ctx, r.imageVolumeSupported(instance))

	// 5b. Which callers send their inference gateway key on this pass, read
	// once, before the first render that depends on it (the managed config
	// below), so every render of the pass agrees (inference_key_callers.go).
	inferenceKeyCallers, err := r.servedInferenceKeyCallers(ctx, instance)
	if err != nil {
		return ctrl.Result{}, err
	}
	ctx = withInferenceKeyCallers(ctx, inferenceKeyCallers)

	// 6. Reconcile ConfigMap (config.yaml content)
	configMapHash, err := r.reconcileConfigMap(ctx, instance, agentPlugins)
	if err != nil {
		return ctrl.Result{}, err
	}

	// 7. Reconcile Fluent Bit ConfigMap
	fluentBitHash, err := r.reconcileFluentBitConfigMap(ctx, instance)
	if err != nil {
		return ctrl.Result{}, err
	}

	// 8. Reconcile Settings ConfigMap
	settingsHash, err := r.reconcileSettingsConfigMap(ctx, instance)
	if err != nil {
		return ctrl.Result{}, err
	}

	// Reconcile Gitops State ConfigMap (create-only to avoid overwriting agent updates)
	if err := r.reconcileGitopsStateConfigMap(ctx, instance); err != nil {
		return ctrl.Result{}, err
	}

	// 9. Reconcile Credential Proxy Policy ConfigMap
	proxyPolicyHash, err := r.reconcileCredentialProxyPolicyConfigMap(ctx, instance)
	if err != nil {
		return ctrl.Result{}, err
	}
	// The event watcher's alert-exclude rules. In no pod-template hash: the
	// watcher reads the mounted file again, so a change rolls nothing.
	if err := r.reconcileEventWatcherAlertExcludeConfigMap(ctx, instance); err != nil {
		return ctrl.Result{}, err
	}
	// The gateway's annotation leaves out what only the broker reads, so a
	// forge configuration change rolls the broker and not the gateway.
	gatewayPolicyHash, err := getConfigMapHash(gatewayPolicyView(buildCredentialProxyPolicyConfigMap(instance)))
	if err != nil {
		return ctrl.Result{}, err
	}

	// 9b. Refuse a CR that mounts the broker's own volumes into the agent container.
	//
	// The guardrail reconcile before the refusal is the rule step 11e states at
	// length: a refusal withholds the workload, and it must not also withhold a
	// NetworkPolicy, because a policy that stops being reconciled is one an
	// operator can delete permanently — and with nothing selecting the agent Pod,
	// NetworkPolicy permits all egress. Read 11e for why; both refusals here are
	// the same hazard and take the same rescue.
	if msg := validateExtraVolumeMounts(instance, agentPlugins...); msg != "" {
		log.Info(msg)
		guardrailErr := r.reconcileAgentNetworkGuardrails(ctx, instance)
		if statusErr := r.updateStatusDegraded(ctx, instance, reasonForbiddenVolumeMount, msg, brokerNotReconciled); statusErr != nil {
			return ctrl.Result{}, statusErr
		}
		if guardrailErr != nil {
			return ctrl.Result{}, guardrailErr
		}
		return ctrl.Result{}, nil
	}

	// 9c. Refuse a CR that asks for the shell sandbox to be switched off.
	//
	// A refusal rather than a silent override: the request cannot be honoured —
	// see validateShellSandbox — and answering it by rendering the opposite
	// leaves an operator reading a field off the running CR that describes
	// nothing. Returning here withholds every later step, so the agent keeps
	// whatever it is already running rather than being half-reconfigured.
	if reason, msg := validateShellSandbox(instance); reason != "" {
		log.Info(msg)
		guardrailErr := r.reconcileAgentNetworkGuardrails(ctx, instance)
		if statusErr := r.updateStatusDegraded(ctx, instance, reason, msg, brokerNotReconciled); statusErr != nil {
			return ctrl.Result{}, statusErr
		}
		if guardrailErr != nil {
			return ctrl.Result{}, guardrailErr
		}
		return ctrl.Result{}, nil
	}

	// 9d. Refuse a CR whose explicit spec.harness.universeDomain disagrees with
	// the host cluster's GKE metadata server: one PlatformAgent spans a single
	// universe domain and must never send tokens across universe boundaries.
	// When node-local 169.254.169.254 fails transiently, requeue without
	// rendering cross-universe workloads or overwriting status.
	reason, msg, transientUniverseProbe := r.validateUniverseDomain(ctx, instance)
	if transientUniverseProbe {
		log.Info("GKE metadata server universe-domain probe timed out or failed transiently; requeueing before rendering workloads")
		if guardrailErr := r.reconcileAgentNetworkGuardrails(ctx, instance); guardrailErr != nil {
			return ctrl.Result{}, guardrailErr
		}
		return ctrl.Result{RequeueAfter: universeDomainMetadataRetryWindow}, nil
	}
	if reason != "" {
		log.Info(msg)
		guardrailErr := r.reconcileAgentNetworkGuardrails(ctx, instance)
		if statusErr := r.updateStatusDegraded(ctx, instance, reason, msg, brokerNotReconciled); statusErr != nil {
			return ctrl.Result{}, statusErr
		}
		if guardrailErr != nil {
			return ctrl.Result{}, guardrailErr
		}
		return ctrl.Result{}, nil
	}

	// 10. Validate RuntimeClass if specified
	if rcName, err := r.validateRuntimeClass(ctx, instance); err != nil {
		if errors.IsNotFound(err) {
			// The name comes back from the check rather than being read off
			// spec.deployment here: the sandbox has a RuntimeClass field of its
			// own, and dereferencing the agent's would panic on a CR that names
			// only the sandbox one.
			msg := fmt.Sprintf("RuntimeClass '%s' is not configured in this cluster. For GKE Standard, enable GKE Sandbox by provisioning a gVisor node pool first. In GKE Autopilot, gVisor is supported automatically.", rcName)
			log.Info(msg)
			guardrailErr := r.reconcileAgentNetworkGuardrails(ctx, instance)
			if statusErr := r.updateStatusDegraded(ctx, instance, reasonRuntimeClassNotFound, msg, brokerNotReconciled); statusErr != nil {
				return ctrl.Result{}, statusErr
			}
			if guardrailErr != nil {
				return ctrl.Result{}, guardrailErr
			}
			return ctrl.Result{RequeueAfter: 30 * time.Second}, nil
		}
		return ctrl.Result{}, fmt.Errorf("failed to validate RuntimeClass: %w", err)
	}

	// 10a. Resolve the sizing tier the three sized containers render at, and
	// write it to status with the SizingCappedByQuota condition, before the
	// sandbox, the broker and the gateway below read renderedSizingTier. Above
	// the renders rather than in the Ready writer so the status says what the
	// pods run even when a later step of this pass fails, and so a pass that
	// parks Degraded below still leaves the latch where this pass moved it.
	if err := r.resolveSizingTier(ctx, instance); err != nil {
		return ctrl.Result{}, err
	}
	// The agent image's Hermes cron off-switch, before the render copy: the
	// agent container's builder reads what it records
	// (platformagent_hermes_cron.go).
	if err := r.reconcileHermesCron(ctx, instance, resolveAgentImage(instance.Spec.Deployment, defaultPlatformAgentImage())); err != nil {
		return ctrl.Result{}, err
	}
	// The per-tier identity switch, before the render copy: the gateway, broker
	// and kube-proxy builders read the activation it records
	// (platformagent_tier_identity.go).
	if err := r.reconcileTierIdentity(ctx, instance); err != nil {
		return ctrl.Result{}, err
	}
	// Stamp the resolved universe domain onto a render copy so every manifest
	// builder sees metadata-discovered custom universes even when
	// spec.harness.universeDomain is omitted, while keeping instance.Status
	// untouched for updateStatusReady / updateStatusDegraded.
	renderAgent := instance.DeepCopy()
	renderAgent.Status.ResolvedUniverseDomain, renderAgent.Status.UniverseDomainSource = r.resolvedUniverseDomainPair(ctx, instance)
	// The session cap, fitted to the TASKS stream's live width
	// (platformagent_a2a_session_cap.go), before anything renders from the
	// route: the platform agent container's and the gateway's
	// A2A_DEFAULT_ADDRESSEE read it, and so does the session pods' cluster
	// view (a2aSessionClusterViewEnabled), which kube-proxy and the broker
	// render below in 10b and 11. All of them render from this one reading,
	// so a pass can't render the view on the broker and off on the gateway
	// (#6987).
	r.resolveA2ASessionCap(ctx, renderAgent, instance)

	// 10b. Grant the broker and kube-proxy the one verb they need to authenticate
	// their callers, and reconcile kube-proxy before the shell sandbox so the TLS
	// CA Secret and proxy Service exist before the shell mounts and dials them.
	if err := r.reconcileCredentialBrokerTokenReviewRBAC(ctx, renderAgent); err != nil {
		return ctrl.Result{}, err
	}
	// And the pod read that holds each caller to its own pod, before the
	// broker that refuses every pod-token request without it.
	if err := r.reconcileCredentialBrokerPodReadRBAC(ctx, renderAgent); err != nil {
		return ctrl.Result{}, err
	}
	otlpEndpoint, otlpSource := r.resolveOTLPEndpoint(ctx, renderAgent)
	otlpDisabled := otlpSource == otlpSourceNone
	// The profile role (#3889): the AgentProfile identities and the
	// task-signing public key, or nothing on an install without profiles.
	// Read once, here, for kube-proxy's task credential gate and the broker's
	// profile role in 11, so the two render one identity map and one key. A
	// failed read is the broker step's to return, as it was when the broker
	// read it: kube-proxy and the shell sandbox reconcile first, and
	// kube-proxy keeps the gate it is running with.
	var brokerProfiles credentialProxyProfileRead
	brokerProfiles.config, brokerProfiles.err = r.credentialProxyProfileConfigFor(ctx, renderAgent)
	// The identity map's Secret, before either proxy names the map's hash.
	// A failed write is a failed read: kube-proxy keeps the gate it runs
	// with, and the broker step returns it.
	if brokerProfiles.err == nil {
		rollout, err := r.ensureProfileIdentitiesSecret(ctx, renderAgent, brokerProfiles.config)
		if err != nil {
			brokerProfiles.err = err
		}
		brokerProfiles.config.Rollout = rollout
	}
	// kube-proxy's objects in the profile namespace reconcile with it, here,
	// so every pass that reconciles kube-proxy keeps them in step: a pass
	// that returns below (11e's refusal, a failed step) still carries a new
	// CA to the copy and still removes the pod read when the gate goes off.
	kubeProxyProfiles, err := r.reconcileKubeProxy(ctx, renderAgent, otlpEndpoint, otlpDisabled, brokerProfiles)
	if err != nil {
		return ctrl.Result{}, err
	}
	// Whether this pass points AgentProfile workers' kubectl at kube-proxy:
	// on, off, or keep what is applied, for the profile fence, the warm pools
	// and the Job templates rendered below (kube_proxy_profiles.go). A pass
	// that reaches the fence without this reading keeps too.
	ctx = withProfileKubeProxyRoute(ctx, kubeProxyProfiles.route())
	// The session-signing public key, for the broker's session role, which
	// renders only under the session pods' cluster view. Read after
	// kube-proxy, which never renders it, so a failed read leaves kube-proxy's
	// gate alone; it is the broker step's to return, as the profile read's is.
	if brokerProfiles.err == nil && a2aSessionClusterViewEnabled(renderAgent) {
		key, err := r.ensureA2ASessionSigningKeySecret(ctx, renderAgent)
		if err != nil {
			brokerProfiles.err = fmt.Errorf("failed to ensure the A2A session-signing key for the credential proxy: %w", err)
		} else {
			brokerProfiles.config.SessionSigningPublic = key.Public
		}
	}

	// 10c. Reconcile the shell sandbox before the credential proxy, and both before
	// the workload that connects to them. Neither client blocks on the proxy — the
	// wrapped CLIs report it unavailable and the chat relay retries its poll — but
	// on a first install this order means the sandbox's ServiceAccount exists
	// before the broker starts authenticating callers against it.
	if err := r.reconcileShellSandbox(ctx, renderAgent, settingsHash); err != nil {
		return ctrl.Result{}, err
	}

	// 11. Reconcile the credential proxy: its own Deployment, its Service and the
	// NetworkPolicy narrowing who may reach it.
	// Whether the broker may admit the MCP pod's ServiceAccount: read here
	// because the broker renders before the A2A stack that would otherwise
	// answer it (a2aMCPIdentityOwned).
	mcpIdentityOwned, err := r.a2aMCPIdentityOwned(ctx, renderAgent)
	if err != nil {
		return ctrl.Result{}, err
	}
	// And the scope publisher's, for the same reason (scopePublisherIdentityOwned).
	scopeIdentityOwned, err := r.scopePublisherIdentityOwned(ctx, renderAgent)
	if err != nil {
		return ctrl.Result{}, err
	}
	owned := brokerCallerOwnership{mcp: mcpIdentityOwned, scope: scopeIdentityOwned}
	handoffRequeue, err := r.reconcileCredentialProxy(ctx, renderAgent, proxyPolicyHash, agentPlugins, owned, brokerProfiles)
	if err != nil {
		return ctrl.Result{}, err
	}
	// 11a. Whether every kube-proxy, broker and exec-tier replica holds the
	// map this pass wrote (proxy_profile_confirm.go). When they all do, the
	// map's profiles are recorded as confirmed, which releases a newly bound
	// one to dispatch and its card below; ProxyProfileMapLoaded names a
	// replica that holds it up, and is written on the way out.
	// A failed read holds the new profiles one more recheck and nothing
	// else: the rest of the pass goes on.
	proxyProfileMap, err := r.reconcileProxyProfileMap(ctx, renderAgent, brokerProfiles, kubeProxyProfiles, time.Now())
	if err != nil {
		log.Info("the proxies' loaded profile map could not be read or recorded; newly bound profiles stay held",
			"name", instance.Name, "namespace", instance.Namespace, "error", err.Error())
		proxyProfileMap = proxyProfileMapPass{requeue: proxyProfileMapRecheck}
	}
	proxyProfileMapLoaded = proxyProfileMap.verdict
	earlyRequeue := func(base time.Duration) time.Duration {
		d := minPositive(base, handoffRequeue)
		d = minPositive(d, proxyProfileMap.requeue)
		d = minPositive(d, r.sizingStepBackRequeue(instance))
		return minPositive(d, r.sizingAutoRequeue(instance))
	}

	// 11e. Refuse an allowlist destination the policy will not render.
	//
	// Immediately before the workload, deliberately: an operator who asked for
	// the agent Pod to be denied the metadata server must not get a running
	// agent that silently is not. Below the broker reconcile, also
	// deliberately: this refusal is about one destination, and it should not
	// stop the broker being reconciled the way the layout refusal at 10c must.
	if reason, msg := validateEgressAllowlist(renderAgent); reason != "" {
		log.Info(msg)
		// Returning here withholds the workload, the Service, the
		// PodDisruptionBudget, the legacy cleanup and updateStatusReady. What
		// it must not withhold is a guardrail, and the agent Pod has two:
		// <name>-gateway-netpol, which is reconciled below in the normal path
		// and so is reconciled here as well, and <name>-sandbox-metadata-deny,
		// which step 12b renders.
		//
		// Both have to survive a refusal for the same reason. An operator
		// triaging an EgressAllowlistRefused who deletes them gets neither back
		// until the spec is fixed, and with nothing selecting the agent Pod
		// NetworkPolicy permits all egress — so the outcome is wide-open egress
		// behind a Degraded status that names only the allowlist. The gateway
		// policy is unconditional because it has nothing to do with either
		// refusal; it is the Pod's baseline and it predates this field.
		// Steps 9b, 9c, 10, and this one take the same rescue: reconcile network
		// guardrails via reconcileAgentNetworkGuardrails, recording Degraded status
		// before returning any guardrail error so neither the agent gateway policy
		// nor the litellm policy is stranded when reconciliation pauses at Degraded.
		guardrailErr := r.reconcileAgentNetworkGuardrails(ctx, renderAgent)
		if statusErr := r.updateStatusDegraded(ctx, instance, reason, msg, workloadNotRendered); statusErr != nil {
			return ctrl.Result{}, statusErr
		}
		if guardrailErr != nil {
			return ctrl.Result{}, guardrailErr
		}
		return ctrl.Result{RequeueAfter: earlyRequeue(30 * time.Second)}, nil
	}

	// 12. Reconcile the Agent Sandbox Pod with its Envoy credential sidecar.
	netpolProf := r.resolveNetpolProfile(ctx, renderAgent)
	// The home-channel record, read once per pass: the projection in the
	// A2A render and both condition writers take this value, so the file
	// and the condition never disagree within one pass.
	homeRec, err := r.homeChannelRecordFor(ctx, renderAgent)
	if err != nil {
		return ctrl.Result{}, err
	}
	// The bus creds Secret before the agent Deployment, which can read keys of
	// it from the first render: the rendered bridge's password, and the
	// activity-hook key the agent holds beside any bridge, rendered or declared
	// (a2aActivityHookWanted). The A2A stack below ensures it as well, but runs
	// after the workload, so on a fresh install the first render would digest
	// the Secret as absent (secretEnvHash) and the next pass, finding it, would
	// change the pod template and roll the agent a second time (#5962). The
	// stack ensures it on every pass, so ensuring it here first changes when,
	// not whether; the ensure is idempotent and returns the Secret when it is
	// there.
	if _, err := r.ensureA2ACredsSecret(ctx, renderAgent); err != nil {
		// A Secret at its name that this PlatformAgent does not control is
		// refused, not adopted (its passwords are of unknown origin). That
		// waits on a person deleting it, so the pass parks Degraded naming the
		// Secret and the remedy rather than failing with nothing in status,
		// and looks again on a timer: the delete raises no event this
		// controller watches. It parks before the workload renders, so it
		// takes step 11e's rescue and reconciles the network guardrails first.
		var unowned *a2aCredsSecretUnownedError
		if goerrors.As(err, &unowned) {
			log.Info(unowned.Error())
			guardrailErr := r.reconcileAgentNetworkGuardrails(ctx, renderAgent)
			if statusErr := r.updateStatusDegraded(ctx, instance, reasonA2ACredsSecretUnowned, unowned.Error(), workloadNotRendered); statusErr != nil {
				return ctrl.Result{}, statusErr
			}
			if guardrailErr != nil {
				return ctrl.Result{}, guardrailErr
			}
			return ctrl.Result{RequeueAfter: earlyRequeue(a2aCredsSecretUnownedRequeue)}, nil
		}
		return ctrl.Result{}, fmt.Errorf("failed to ensure A2A NATS creds: %w", err)
	}
	// 12a. The inference gateway's caller keys and their map, and whether
	// every gateway pod has loaded the map yet (inference_keys.go), before the
	// workloads that will carry the keys. It never fails the pass; the
	// condition is written on the way out (2d).
	inferenceKeys := r.reconcileInferenceKeys(ctx, renderAgent)
	inferenceKeysServed = inferenceKeys.condition
	// A gateway pod that hasn't admitted a caller key yet: the kubelet's
	// refresh of the mounted map moves nothing the operator watches, so
	// every return from here looks again by then, as for a bus migration.
	defer func() {
		if retErr != nil || result.Requeue {
			return
		}
		if d := inferenceKeys.requeue; d > 0 && (result.RequeueAfter == 0 || result.RequeueAfter > d) {
			result.RequeueAfter = d
		}
	}()
	if err := r.reconcileWorkload(ctx, renderAgent, configMapHash, fluentBitHash, settingsHash, gatewayPolicyHash, agentPlugins, otlpEndpoint, otlpDisabled); err != nil {
		return ctrl.Result{}, err
	}

	// 12b. Reconcile the agent Pod's default-deny egress policy, if it has one.
	if err := r.reconcileAgentEgressPolicy(ctx, renderAgent, r.agentEgressDNSClusterIPs(ctx, renderAgent, netpolProf), otlpEndpoint); err != nil {
		return ctrl.Result{}, err
	}

	// Reconcile Service
	if err := r.reconcileService(ctx, renderAgent); err != nil {
		return ctrl.Result{}, err
	}
	// Reconcile PodDisruptionBudget
	if err := r.reconcilePodDisruptionBudget(ctx, renderAgent); err != nil {
		return ctrl.Result{}, err
	}
	// Reconcile NetworkPolicy
	if err := r.reconcileNetworkPolicy(ctx, renderAgent, netpolProf, otlpEndpoint, otlpDisabled); err != nil {
		return ctrl.Result{}, err
	}
	if err := r.reconcileLiteLLMNetworkPolicy(ctx, renderAgent, netpolProf); err != nil {
		return ctrl.Result{}, err
	}
	// The audit-report store's Service (audit_report_store.go); its ingress
	// rule is in the gateway policy above.
	if err := r.reconcileAuditReportStore(ctx, renderAgent); err != nil {
		return ctrl.Result{}, err
	}
	if err := r.deleteLegacyCredentialIsolationResources(ctx, renderAgent); err != nil {
		return ctrl.Result{}, err
	}

	// The A2A stack: NATS, the auth callout, the gateway, the capability
	// verifier, the provisioning Job and the tiers. Every install renders it.
	a2aState, err := r.reconcileA2A(ctx, renderAgent, homeRec)
	// The A2A stack ran on the render copy and recorded what it resolved in
	// that copy's status: the bus's server count, a migration's run record
	// and its phases, the conditions it sets directly. The status writers
	// below write instance, so all of it is carried back, with the version a
	// write made on the copy (#6298). Only the copy's universe-domain pair
	// stays behind: it was stamped on for the renders, and the Ready writer
	// records the resolved pair itself.
	//
	// Not on a failed pass: a migration step changes its record before the
	// work it records (a give-up marked before its cleanup, a terminal phase
	// before its teardown) and leaves the change behind when the work fails,
	// for the next pass to redo. The deferred writers would persist it, and
	// the work would never be redone. instance takes the stored status
	// instead, which holds what this pass did write, such as a new run's
	// record.
	if err == nil {
		adoptRenderedStatus(instance, renderAgent)
	} else {
		r.adoptStoredStatus(ctx, instance)
	}
	// For the deferred write at 2d, failed pass or not: a step after
	// the dispatcher's failing doesn't undo what it did to Job mode.
	dispatcherJobMode = a2aState.dispatcherJobMode
	dispatcherCeiling = a2aState.dispatcherCeiling
	// A bus TLS Secret the operator deleted to replace, held by another
	// controller's finalizers: nothing this pass can do clears it, and as a
	// bare error it would retry with nothing in status saying why. Park it
	// Degraded with the Secret and its finalizers named, and come back on a
	// timer, since a foreign Secret's finalizer going raises no watched event.
	var tlsHeld *a2aTLSSecretHeldError
	if goerrors.As(err, &tlsHeld) {
		if statusErr := r.updateStatusDegraded(ctx, instance, reasonA2ATLSSecretHeld, tlsHeld.Error(), workloadRendered); statusErr != nil {
			return ctrl.Result{}, statusErr
		}
		return ctrl.Result{RequeueAfter: earlyRequeue(a2aTLSSecretHeldRequeue)}, nil
	}
	// The A2A stack ensures the bus creds Secret again; one planted between
	// the ensure before the workload and this one parks the same way.
	var credsUnowned *a2aCredsSecretUnownedError
	if goerrors.As(err, &credsUnowned) {
		log.Info(credsUnowned.Error())
		if statusErr := r.updateStatusDegraded(ctx, instance, reasonA2ACredsSecretUnowned, credsUnowned.Error(), workloadRendered); statusErr != nil {
			return ctrl.Result{}, statusErr
		}
		return ctrl.Result{RequeueAfter: earlyRequeue(a2aCredsSecretUnownedRequeue)}, nil
	}
	if err != nil {
		return ctrl.Result{}, err
	}
	// The bus version walk reads its gate again by a2aBusWalkPoll, and
	// nothing watched changes once a step's roll has settled, so every return
	// from here comes back by then, as for a bus migration.
	defer func() {
		if retErr != nil || result.Requeue {
			return
		}
		result.RequeueAfter = requeueNoLaterThan(result.RequeueAfter, a2aState.busWalkRequeue)
	}()
	// The record travelled into the render (the projection) and travels on
	// the state to every status writer below, the failed and parked paths
	// included, so the file and the condition follow one read. The failed
	// render path returns a state of its own, so it is set here too.
	a2aState.homeRecord = homeRec

	// The version this pass rendered, for the deferred write at 2d. Empty on
	// every path that did not get here, where the write reads it back off the
	// ConfigMap the callout watches instead.
	busCredsMapVersion = a2aState.AuthMapVersion

	// 9. Update status phase.
	if a2aState.failed {
		// The render-derived conditions first (syncA2AConditions): this
		// pass withheld or lit the gateway and may have seen an earlier
		// Job complete, and the Degraded writer below knows none of it.
		if err := r.syncA2AConditions(ctx, instance, a2aState); err != nil {
			return ctrl.Result{}, err
		}
		if statusErr := r.updateStatusDegraded(ctx, instance, "A2AProvisionFailed", a2aState.message, workloadRendered); statusErr != nil {
			return ctrl.Result{}, statusErr
		}
		return ctrl.Result{RequeueAfter: earlyRequeue(30 * time.Second)}, nil
	}

	// 13. Report an install whose sandbox keypair was never generated.
	//
	// Last, below every reconcile step, because unlike the refusals above it this
	// one withholds nothing: everything is already applied, and the StatefulSet is
	// wanted in place so the pod starts on its own the moment the Secret appears.
	// What is withheld is the Ready status, which would otherwise be the only
	// thing an operator sees while no command the agent runs can execute.
	//
	// Requeued rather than watched. Secrets are not in this controller's watch
	// set, and adding them for one check would wake every reconcile on every
	// Secret write in the namespace.
	if reason, msg := r.checkShellSandboxKeys(ctx, instance); reason != "" {
		log.Info(msg)
		// Same as the failed-Job path: an install can sit here for days,
		// and its render-derived conditions have to follow the renders it
		// keeps doing.
		if err := r.syncA2AConditions(ctx, instance, a2aState); err != nil {
			return ctrl.Result{}, err
		}
		if statusErr := r.updateStatusDegraded(ctx, instance, reason, msg, workloadRendered); statusErr != nil {
			return ctrl.Result{}, statusErr
		}
		return ctrl.Result{RequeueAfter: earlyRequeue(30 * time.Second)}, nil
	}

	phase, tasksWaitRequeue, err := r.updateStatusReady(ctx, instance, otlpEndpoint, otlpSource, netpolProf, a2aState)
	if err != nil {
		return ctrl.Result{}, err
	}

	// A plugin image that cannot be pulled only surfaces on the pod seconds after the
	// workload is written, and Pods are not watched here. Requeue while the picture is
	// still incomplete so both the failure and the later recovery reach plugin status.
	if pluginStatusNeedsRecheck(agentPlugins, phase == "Ready") {
		// The TASKS wait's threshold pass may be due sooner (below).
		return ctrl.Result{RequeueAfter: earlyRequeue(pluginRecheckRequeue(tasksWaitRequeue, a2aState.busWalkRequeue))}, nil
	}

	// A2A provisioning still running — Jobs are not watched (see a2aReader),
	// so completion, failure, and the TTL removing a finished Job are all
	// invisible without a requeue. A provision Job held for the callout
	// (a2aProvisionState.jobHeld) is a pass with done=false, so it rides
	// this term too.
	//
	// gatewayHeld shares the requeue rather than getting its own: the gateway
	// is waiting on a callout replica that is both ready and on the current
	// spec (a2aCalloutCanServeANewGateway), and the pass that finally sees one
	// has to be a pass that happens. The callout Deployment is owned and its
	// status changes do trigger one, but a gate that only converges because
	// something else is watched is a gate with a hidden dependency -- and the
	// predicate's false negatives, a terminated pod still counted and an
	// informer copy older than the pass's own apply, clear on a Deployment
	// event the requeue does not need to wait for.
	// gatewayWaking shares it too: on an install upgraded from an operator
	// that darkened its gateway, the A2AGateway condition is kept until the
	// scaled-up replica is ready, and the pass that clears it should not
	// depend on the Deployment's status event alone.
	// busHeld shares it for the gateway's reason: the bus waits on the
	// callout's rollout, and the pass that sees it finish has to happen.
	// calloutMap shares it too: a map the callouts are still loading, or
	// pods that didn't answer, changes nothing the operator watches when it
	// settles, so the pass that sees it settle has to be scheduled.
	// a2aBusNeedsRecheck adds a bus server short of the count while a
	// quorum serves, for the same reason.
	if r.a2aBusNeedsRecheck(ctx, instance, a2aState) {
		requeue := a2aPendingRequeue
		// A held-back Lease recreate can be due sooner (ensureA2AGatewayLease).
		if a2aState.leaseRequeue > 0 {
			requeue = min(requeue, a2aState.leaseRequeue)
		}
		// So can a pending bus reload's recheck (planA2ABusReload).
		if a2aState.busReloadRequeue > 0 {
			requeue = min(requeue, a2aState.busReloadRequeue)
		}
		if a2aState.busWalkRequeue > 0 {
			requeue = min(requeue, a2aState.busWalkRequeue)
		}
		// And a profile held for the bus's config (a2aDispatchableProfiles).
		if a2aState.profileHoldRequeue > 0 {
			requeue = min(requeue, a2aState.profileHoldRequeue)
		}
		// And the built-in schedule renderer's next look (a replaced
		// schedule's deletion, a write that raced), which nothing watched
		// marks.
		if a2aState.builtinSchedulesRequeue > 0 {
			requeue = min(requeue, a2aState.builtinSchedulesRequeue)
		}
		// And the next session-state compact Job (the hour).
		if a2aState.kvCompactRequeue > 0 {
			requeue = min(requeue, a2aState.kvCompactRequeue)
		}
		// So can the TASKS wait's threshold pass (a2aGatewayTasksWaitMessage).
		return ctrl.Result{RequeueAfter: earlyRequeue(minPositive(tasksWaitRequeue, requeue))}, nil
	}

	// An out-of-date ClusterRole is fixed by someone re-applying the manifests,
	// which triggers no reconcile of its own, so poll while the condition
	// stands rather than leave it until an unrelated event (rbac_selfcheck.go).
	if rbacDegraded {
		requeue := rbacReprobeInterval
		// A held-back Lease recreate is due sooner (ensureA2AGatewayLease).
		if a2aState.leaseRequeue > 0 {
			requeue = min(requeue, a2aState.leaseRequeue)
		}
		// So is a stuck bus pod's replacement (replaceStuckA2ANATSPod).
		if a2aState.busPodRequeue > 0 {
			requeue = min(requeue, a2aState.busPodRequeue)
		}
		// And a bus config reload still pending (planA2ABusReload).
		if a2aState.busReloadRequeue > 0 {
			requeue = min(requeue, a2aState.busReloadRequeue)
		}
		if a2aState.busWalkRequeue > 0 {
			requeue = min(requeue, a2aState.busWalkRequeue)
		}
		// And a profile held for the bus's config (a2aDispatchableProfiles).
		if a2aState.profileHoldRequeue > 0 {
			requeue = min(requeue, a2aState.profileHoldRequeue)
		}
		// And the built-in schedule renderer's next look (a replaced
		// schedule's deletion, a write that raced), which nothing watched
		// marks.
		if a2aState.builtinSchedulesRequeue > 0 {
			requeue = min(requeue, a2aState.builtinSchedulesRequeue)
		}
		if credentialProxyExecShort(instance) {
			requeue = min(requeue, credentialProxyExecShortRequeue)
		}
		// And a tier drain's end (#5850), which nothing watched marks.
		if a2aState.drainEndRequeue > 0 {
			requeue = min(requeue, a2aState.drainEndRequeue)
		}
		// And the next session-state compact Job (the hour).
		if a2aState.kvCompactRequeue > 0 {
			requeue = min(requeue, a2aState.kvCompactRequeue)
		}
		// And the TASKS wait's threshold pass (a2aGatewayTasksWaitMessage).
		return ctrl.Result{RequeueAfter: earlyRequeue(minPositive(tasksWaitRequeue, requeue))}, nil
	}

	// Secret material reaches the gateway as environment, and a container's
	// environment is fixed for the life of the pod. Secrets are deliberately
	// outside this controller's watch set (see the grant above), so nothing
	// wakes a reconcile when one changes: the pass that re-reads them is the
	// only thing that notices a rotated key, and it has to be asked for.
	// stampSecretEnvHash does the reading; this is what guarantees it happens
	// while nothing else about the agent is changing.
	requeueAfter := secretEnvReprobeInterval

	// Default and None are the telemetry outcomes that can improve without anything else
	// changing — someone installs a collector and nothing about this agent is touched.
	// Reconciles are event-driven and can be quiet for hours, so nudge the probe rather
	// than wait for an unrelated event. Every other source is explicit or already found
	// something, and needs no polling. None especially: it is the outcome that leaves the
	// agent exporting nowhere, so it is the one an operator most wants picked up promptly
	// once they install a collector. Taken as a deadline rather than the answer, because
	// the secret re-read above has one of its own and the sooner of the two wins. The two
	// intervals are equal today, so this min picks neither — it is here so that shortening
	// one of them later does not silently lengthen the other.
	if otlpSource == otlpSourceDefault || otlpSource == otlpSourceNone {
		requeueAfter = min(requeueAfter, otelRediscoverAfter)
	}
	// A served CRD without status.usage is fixed by someone applying the CRD,
	// which triggers no reconcile of its own, so while the pruning record is
	// held the probe is scheduled at its interval rather than left to the next
	// event — the same pairing rbacDegraded has above. Without this the record
	// would expire and sit until the fifteen-minute requeue.
	requeueAfter = min(requeueAfter, r.usageStatusRequeue(instance))
	// A sizing step back's hold ends at a time (sizingStepBackHoldInterval),
	// and the settled lower row sends no event for it, so the pass that
	// measures the step again is scheduled for the hold's end.
	requeueAfter = min(requeueAfter, r.sizingStepBackRequeue(instance))
	requeueAfter = min(requeueAfter, r.sizingAutoRequeue(instance))
	if handoffRequeue > 0 {
		requeueAfter = min(requeueAfter, handoffRequeue)
	}
	// An A2A gateway waiting for TASKS on a provisioned bus turns Degraded at
	// a threshold, and pods are not watched, so the pass that writes it is
	// scheduled, from the status pass's own read (a2aGatewayTasksWaitMessage).
	if tasksWaitRequeue > 0 {
		requeueAfter = min(requeueAfter, tasksWaitRequeue)
	}
	// The scope publisher's next run, or the moment its document goes stale:
	// Jobs are not watched, so the pass that starts the run and the pass
	// that turns ScopeResolved False have to be asked for.
	if a2aState.scopeRequeue > 0 {
		requeueAfter = min(requeueAfter, a2aState.scopeRequeue)
	}
	// A replaced built-in schedule whose deletion is still in flight: the
	// pass that creates the built-in is asked for.
	if a2aState.builtinSchedulesRequeue > 0 {
		requeueAfter = min(requeueAfter, a2aState.builtinSchedulesRequeue)
	}
	// A deleted gateway Lease whose recreate is being held back: nothing
	// else wakes the pass that creates it.
	if a2aState.leaseRequeue > 0 {
		requeueAfter = min(requeueAfter, a2aState.leaseRequeue)
	}
	// A bus pod stuck on an old revision inside its grace period: the pass
	// that replaces it has to be asked for, since pods are not watched.
	if a2aState.busPodRequeue > 0 {
		requeueAfter = min(requeueAfter, a2aState.busPodRequeue)
	}
	// A bus config reload not yet confirmed: nothing watched moves when the
	// bus's config_load_time does.
	if a2aState.busReloadRequeue > 0 {
		requeueAfter = min(requeueAfter, a2aState.busReloadRequeue)
	}
	if a2aState.busWalkRequeue > 0 {
		requeueAfter = min(requeueAfter, a2aState.busWalkRequeue)
	}
	// A newly bound profile held until every bus server has loaded its
	// config: a single server's reload landing moves nothing watched.
	if a2aState.profileHoldRequeue > 0 {
		requeueAfter = min(requeueAfter, a2aState.profileHoldRequeue)
	}
	// A proxy replica not yet on the map: its reload moves nothing watched.
	if proxyProfileMap.requeue > 0 {
		requeueAfter = min(requeueAfter, proxyProfileMap.requeue)
	}
	// A tier drain ending: its teardown is the pass after its end.
	if a2aState.drainEndRequeue > 0 {
		requeueAfter = min(requeueAfter, a2aState.drainEndRequeue)
	}
	// The next session-state compact Job: nothing watched marks the hour.
	if a2aState.kvCompactRequeue > 0 {
		requeueAfter = min(requeueAfter, a2aState.kvCompactRequeue)
	}
	// An exec tier short of its count: the scheduler's verdict lands on a pod,
	// which is not watched, so the pass that reads it has to be asked for.
	if credentialProxyExecShort(instance) {
		requeueAfter = min(requeueAfter, credentialProxyExecShortRequeue)
	}
	return ctrl.Result{RequeueAfter: requeueAfter}, nil
}

// usageStatusRequeue is how soon the steady-state requeue has to fire for the
// pruned-status probe: the interval while a record is held for this CR, the
// whole usage block's, status.busReplicas', status.inference's,
// status.observedVersion's, status.universeDomain's, status.sizing's,
// status.hermesCron's or its remaining's (hermesCronPruned, hermesCronRemainingPruned), or, on the session route,
// status.effectiveSessionCap's (sessionCapStatusPruned) or
// status.effectiveWarmSessions' (sessionWarmStatusPruned). With no record it
// returns the secret re-read's interval, the ceiling the caller already
// applies, so the min it feeds leaves the caller's value alone.
func (r *PlatformAgentReconciler) usageStatusRequeue(agent *agentv1alpha1.PlatformAgent) time.Duration {
	if r.usageStatusPruned(agent) || r.busReplicasStatusPruned(agent) || r.inferencePruned(agent) || r.observedVersionPruned(agent) || r.universeDomainPruned(agent) || r.sizingStatusPruned(agent) || r.sessionCapStatusPruned(agent) || r.sessionWarmStatusPruned(agent) || r.hermesCronPruned(agent) || r.hermesCronRemainingPruned(agent) {
		return usageStatusReprobeInterval
	}
	return secretEnvReprobeInterval
}

// pluginStatusNeedsRecheck reports whether plugin status is still provisional.
//
// While the agent has not reached Ready its pod may yet fail to pull a plugin image, so
// a plugin currently marked Ready cannot be trusted as final. Once a plugin is in
// ImagePullFailed we keep looking so that fixing the image clears the condition. Both
// conditions settle, so this terminates rather than requeueing forever.
func pluginStatusNeedsRecheck(plugins []*agentv1alpha1.AgentPlugin, agentReady bool) bool {
	if len(plugins) == 0 {
		return false
	}
	if !agentReady {
		return true
	}
	for _, plugin := range plugins {
		cond := meta.FindStatusCondition(plugin.Status.Conditions, "Ready")
		if cond == nil || cond.Reason == "ImagePullFailed" {
			return true
		}
	}
	return false
}

func (r *PlatformAgentReconciler) handleDeletion(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (ctrl.Result, error) {
	if controllerutil.ContainsFinalizer(agent, platformAgentFinalizer) {
		// Drop this agent's gateway from the namespace's ScheduleRunners
		// first (its deletion timestamp leaves it out), so no run-now
		// exemption outlives the agent; the last agent's pass deletes it.
		if err := r.reconcileScheduleRunners(ctx, agent.Namespace); err != nil {
			// The CRD unserved or the grant missing never holds a deletion:
			// there is no list to keep in place.
			var blocked *scheduleRunnersBlockedError
			if !goerrors.As(err, &blocked) {
				return ctrl.Result{}, err
			}
			logf.FromContext(ctx).Error(err, "the ScheduleRunners list can't be written; deletion carries on")
		}
		// The self-check stops probing this agent's namespace and its profile
		// namespace: once the agent is gone their RoleBindings may go too, and
		// that must not stand as a denial on the agents that remain.
		r.RBAC.Forget(agent.Namespace)
		r.RBAC.Forget(profileNamespaceName(agent))
		// Delete the credential broker's TokenReview grant, if the split ever
		// created one. cleanupAgentRBAC's label-driven pass also reaps it under
		// deleteAll, but only when the grant carries the instance labels — one
		// applied before applyManaged stamped them would be orphaned
		// cluster-scoped RBAC. Named explicitly for that reason.
		tokenReviewName := fmt.Sprintf("kubeagents:tokenreview:%s:%s", agent.Namespace, agent.Name)
		crbTokenReview := &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{Name: tokenReviewName}}
		if err := client.IgnoreNotFound(r.Delete(ctx, crbTokenReview)); err != nil {
			return ctrl.Result{}, err
		}
		crTokenReview := &rbacv1.ClusterRole{ObjectMeta: metav1.ObjectMeta{Name: tokenReviewName}}
		if err := client.IgnoreNotFound(r.Delete(ctx, crTokenReview)); err != nil {
			return ctrl.Result{}, err
		}
		if err := r.cleanupAgentRBAC(ctx, agent, true); err != nil {
			return ctrl.Result{}, err
		}
		// With another agent in the namespace, this one's profile fence goes
		// too, once that agent's own profile fence is in place: it selects
		// every pod in the profile namespace, so left behind it widens the
		// remaining agent's fence (platformagent_park.go). A lone agent's is
		// left for the chart's uninstall (removeProfileQuotaOnDeletion).
		if err := r.deleteProfileFenceBesideAnotherAgent(ctx, agent); err != nil {
			return ctrl.Result{}, err
		}

		// The auth callout's ClusterRoleBinding, which nothing else reclaims.
		//
		// It is cluster-scoped, so it carries no owner reference — the garbage
		// collector treats a cluster-scoped object owned by a namespaced one as
		// an orphan and deletes it immediately, which is worse than leaking it.
		// cleanupAgentRBAC's label sweeps do not reach it either: the first
		// selects agent-name/agent-namespace labels that commonLabels does not
		// set, and the instance-label sweeps select part-of=kube-agents, which
		// a2aLabels overrides to a2a-next.
		//
		// Left behind, it is a standing grant of tokenreviews/create and
		// subjectaccessreviews/create to a ServiceAccount name in a namespace,
		// surviving the workload it was minted for — so anyone who can later
		// create a ServiceAccount of that name inherits it. This is the one
		// way the stack goes away.
		if err := r.deleteA2ACalloutClusterRoleBinding(ctx, agent); err != nil {
			return ctrl.Result{}, err
		}
		// The profile namespace's quota and fence carry no owner reference
		// (agentprofile_namespace.go). The quota is removed last, below; the
		// fence stays until the chart's uninstall deletes the namespace.
		//
		// The dispatcher's warm pools there go, with their CA bundle copy
		// (their pods hold bus and broker tokens), and so does its pod-read
		// binding, for the ClusterRoleBinding's reason above: left behind,
		// anyone who later creates a ServiceAccount of the dispatcher's name
		// inherits pod read in that namespace. A failure is logged and never
		// holds the finalizer, under the profile-namespace rule.
		if err := r.deleteDispatcherPodsRBAC(ctx, agent); err != nil {
			r.profileNamespaceFailure(ctx, agent, "delete the dispatcher's warm pools, bundle copy or pod-read Role on deletion", err)
		}
		// The broker's pod-read Role and binding there, for the same reason.
		if err := r.deleteCredentialBrokerProfilePodRead(ctx, agent); err != nil {
			r.profileNamespaceFailure(ctx, agent, "delete the credential broker's pod-read Role on deletion", err)
		}
		// And kube-proxy's, with its CA bundle copy.
		if err := r.deleteKubeProxyProfileNamespace(ctx, agent, true); err != nil {
			r.profileNamespaceFailure(ctx, agent, "delete kube-proxy's pod-read Role or CA bundle copy on deletion", err)
		}
		r.kubeProxyProfileObjectsAbsent.Delete(client.ObjectKeyFromObject(agent))
		// The profile tiers' inference gateway keys there go too: nothing
		// else reclaims them. The ones in the agent's namespace go with
		// their owner reference.
		r.removeInferenceKeysOnDeletion(ctx, agent)

		// Delete managed litellm-policy during finalizer teardown only if Deployment/litellm
		// is absent or terminating. litellm-policy is owned by Deployment/litellm (via OwnerReference)
		// so that deleting PlatformAgent does not strip NetworkPolicy protection while LiteLLM
		// is still running. When Deployment/litellm is deleted (e.g. helm uninstall), Kubernetes
		// garbage collection cleans up litellm-policy automatically.
		var litellmDep appsv1.Deployment
		depErr := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: litellmDeploymentName}, &litellmDep)
		if depErr != nil && !errors.IsNotFound(depErr) {
			return ctrl.Result{}, fmt.Errorf("failed to get LiteLLM deployment during deletion cleanup: %w", depErr)
		}
		if errors.IsNotFound(depErr) || (depErr == nil && litellmDep.DeletionTimestamp != nil) {
			if err := r.deleteManagedLiteLLMPolicy(ctx, agent); err != nil {
				return ctrl.Result{}, err
			}
		}

		// The bus StatefulSet is marked for deletion first, and its claims
		// reaped only once it is. The CR's finalizer keeps the StatefulSet
		// alive (its owner isn't deleted yet), and a claim deleted under a
		// live StatefulSet is recreated with its pod: a fresh claim, provisioned in whatever zone
		// that pod lands, which then outlives the StatefulSet (WhenDeleted is
		// Retain). A reinstall reuses it pinned to that zone, and on a
		// three-server bus that zone's node can already hold another server,
		// so the third never schedules (the hostname spread refuses it).
		if wait, err := r.deleteA2ANATSStatefulSetFirst(ctx, agent); err != nil {
			return ctrl.Result{}, err
		} else if wait {
			return ctrl.Result{RequeueAfter: a2aNATSDeletionRecheck}, nil
		}

		// The NATS StatefulSet's volumeClaimTemplate PVCs have no owner
		// reference (nothing from a template does), so without this a
		// deleted next-mode agent leaks a 40Gi JetStream volume per server.
		// Every ordinal the bus can have, not just the current replica count:
		// claims can outlive their servers (a StatefulSet deleted with the
		// CR's finalizer still pending, or a scale-down, which keeps the claims
		// it removes in this release: WhenScaled is Retain until #4225), so
		// every ordinal is checked. Guarded by
		// the instance label the claim template stamps, because a name is not
		// ownership: a PVC squatting one of these names that this render did
		// not create is left alone rather than destroyed.
		for ordinal := range a2aNATSMaxReplicas {
			a2aPVC := &corev1.PersistentVolumeClaim{}
			pvcKey := client.ObjectKey{Name: a2aNATSDataClaimName(agent, ordinal), Namespace: agent.Namespace}
			switch err := r.Client.Get(ctx, pvcKey, a2aPVC); {
			case err == nil:
				if a2aPVC.Labels[labelInstance] == instanceLabel(agent.Namespace, agent.Name) {
					if err := client.IgnoreNotFound(r.Delete(ctx, a2aPVC)); err != nil {
						return ctrl.Result{}, err
					}
				}
			case client.IgnoreNotFound(err) != nil:
				return ctrl.Result{}, err
			}
		}

		// The profile namespace's quota, left behind, caps a successor's
		// profile pods. Last, so a refused delete held for its bounded retry
		// (removeProfileQuotaOnDeletion) holds back nothing else, and the
		// quota still caps the warm pools until they're gone; every step
		// above is idempotent across the retries.
		if wait := r.removeProfileQuotaOnDeletion(ctx, agent, time.Now()); wait > 0 {
			return ctrl.Result{RequeueAfter: wait}, nil
		}

		// Resource is deleted. Safe to remove finalizer and update.
		r.forgetUsageStatus(agent)
		r.credentialProxyWarningsLogged.Delete(client.ObjectKeyFromObject(agent))
		r.agentAPIAuthWarningsLogged.Delete(client.ObjectKeyFromObject(agent))
		r.shellSandboxWarningsLogged.Delete(client.ObjectKeyFromObject(agent))
		r.kanbanAdmissionWarningsLogged.Delete(client.ObjectKeyFromObject(agent))
		r.a2aChartPodsWarned.Delete(client.ObjectKeyFromObject(agent))
		r.sessionCapWarned.Delete(client.ObjectKeyFromObject(agent))
		r.sessionWarmPruned.Delete(client.ObjectKeyFromObject(agent))
		r.sessionCapPruned.Delete(client.ObjectKeyFromObject(agent))
		r.sessionCapReadings.Delete(client.ObjectKeyFromObject(agent))
		r.replicasLimitedLogged.Delete(client.ObjectKeyFromObject(agent))
		r.forgetDataVolumeExpansion(agent)
		r.forgetA2AGatewayLease(agent)
		r.forgetForeignTemplateFields(agent)
		controllerutil.RemoveFinalizer(agent, platformAgentFinalizer)
		if err := r.Update(ctx, agent); err != nil {
			return ctrl.Result{}, err
		}
	}
	return ctrl.Result{}, nil
}

// applyManaged stamps the recommended labels onto obj and applies it.
//
// Every object this controller writes goes through here, so a newly added
// resource cannot reach the cluster unlabelled. Owner references are still set
// by the caller: the cluster-scoped RBAC objects deliberately have none,
// because a namespaced owner cannot own a cluster-scoped resource.
//
// A Deployment then has the pod-template fields another manager added
// reported (reportForeignTemplateFields): the apply takes back what the
// render sets but leaves what another manager added.
func (r *PlatformAgentReconciler) applyManaged(ctx context.Context, agent *agentv1alpha1.PlatformAgent, obj client.Object) error {
	withCommonLabels(obj, agent)
	if err := r.Patch(ctx, obj, client.Apply, client.ForceOwnership, client.FieldOwner(fieldOwner)); err != nil {
		return err
	}
	if dep, ok := obj.(*appsv1.Deployment); ok {
		r.reportForeignTemplateFields(ctx, agent, dep)
	}
	return nil
}

func (r *PlatformAgentReconciler) reconcileServiceAccount(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	if agent.Spec.Security != nil && agent.Spec.Security.ServiceAccountName != "" && len(agent.Spec.Security.ServiceAccountAnnotations) == 0 {
		return nil
	}

	saName := agent.Name
	var annotations map[string]string
	if agent.Spec.Security != nil {
		if agent.Spec.Security.ServiceAccountName != "" {
			saName = agent.Spec.Security.ServiceAccountName
		}
		annotations = agent.Spec.Security.ServiceAccountAnnotations
	}

	return ReconcileServiceAccount(ctx, r.Client, r.Scheme, agent, saName, agent.Namespace, annotations, commonLabels(agent), fieldOwner)
}

// reconcileGatewayServiceAccount mints the gateway Pod's own ServiceAccount,
// with no annotations, so it resolves to no Google identity. Unconditional:
// a user-owned spec.security.serviceAccountName is the broker's now.
func (r *PlatformAgentReconciler) reconcileGatewayServiceAccount(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	return ReconcileServiceAccount(ctx, r.Client, r.Scheme, agent, gatewayServiceAccountName(agent), agent.Namespace, nil, commonLabels(agent), fieldOwner)
}

func (r *PlatformAgentReconciler) reconcilePVC(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	dataClaim := buildPVC(agent)
	pvcs := []*corev1.PersistentVolumeClaim{
		dataClaim,
		buildSystemPVC(agent),
	}
	customPVCs, err := buildCustomPVCs(agent)
	if err != nil {
		return fmt.Errorf("failed to build custom PVCs: %w", err)
	}
	pvcs = append(pvcs, customPVCs...)
	for _, pvc := range pvcs {
		if err := r.reconcilePersistentVolumeClaim(ctx, agent, pvc); err != nil {
			return err
		}
	}
	// The data claim follows ResolveAgentDataStorageSize on an existing install too.
	// reconcilePersistentVolumeClaim is create-only, so without this a size
	// raised to stop the volume filling would reach new installs only, and
	// every install that already had the problem would keep it.
	//
	// The sandbox's claim grows first. It is the destination of the mirror, so
	// a park, an error or a refusal between the two grows leaves it at its full
	// size before the agent's grows. The agent's claim can be the larger one by
	// spec.storage.expectedClusterProfiles: that budget is for the session
	// stores, which the mirror does not copy. This also runs before
	// reconcileShellSandbox applies the StatefulSet.
	r.growShellSandboxDataClaim(ctx, agent)
	key := client.ObjectKeyFromObject(dataClaim)
	growth := r.growDataClaim(ctx, key, dataClaim.Spec.Resources.Requests[corev1.ResourceStorage], agent)
	r.noteDataClaimGrowth(key, growth)
	r.warnUndersizedDataClaim(agent, key, growth)
	return nil
}

func (r *PlatformAgentReconciler) reconcilePersistentVolumeClaim(ctx context.Context, agent *agentv1alpha1.PlatformAgent, pvc *corev1.PersistentVolumeClaim) error {
	if err := ctrl.SetControllerReference(agent, pvc, r.Scheme); err != nil {
		return err
	}
	// PVCs are created once and never updated here (growDataClaim widens the
	// data claims' size and nothing else), so this labels new claims only;
	// claims from before this change stay unlabelled until they are recreated.
	withCommonLabels(pvc, agent)

	found := &corev1.PersistentVolumeClaim{}
	err := r.Get(ctx, client.ObjectKey{Name: pvc.Name, Namespace: pvc.Namespace}, found)
	if err != nil {
		if errors.IsNotFound(err) {
			return r.Create(ctx, pvc)
		}
		return err
	}
	return nil
}

func (r *PlatformAgentReconciler) reconcileConfigMap(ctx context.Context, agent *agentv1alpha1.PlatformAgent, agentPlugins []*agentv1alpha1.AgentPlugin) (string, error) {
	key := client.ObjectKeyFromObject(agent)
	if refusal := kanbanAdmissionRefusal(agent); refusal != "" {
		if logged, ok := r.kanbanAdmissionWarningsLogged.Load(key); !ok || logged.(int64) != agent.Generation {
			logf.FromContext(ctx).Info("kanban.admission sets memoryBudgetMiB below workerRssCapMiB; single worker RSS cap exceeds pod admission budget until resolved",
				"name", agent.Name, "namespace", agent.Namespace, "refusal", refusal)
			r.kanbanAdmissionWarningsLogged.Store(key, agent.Generation)
		}
		r.recordEvent(agent, corev1.EventTypeWarning, conditionReasonInvalidKanbanAdmission, refusal)
	} else {
		r.kanbanAdmissionWarningsLogged.Delete(key)
	}

	// The agent's model.api_key reads its inference gateway key from the env
	// the pod template carries in the same pass (inference_key_callers.go).
	apiKey := agentPlaceholderAPIKey
	if inferenceKeyCallersFrom(ctx).sends(inferenceKeyClassAgent) {
		apiKey = agentInferenceKeyConfigRef
	}
	cm := buildConfigMapWith(agent, agentPlugins, apiKey)
	if err := ctrl.SetControllerReference(agent, cm, r.Scheme); err != nil {
		return "", err
	}

	err := r.applyManaged(ctx, agent, cm)
	if err != nil {
		return "", err
	}

	hash, err := getConfigMapHash(cm)
	if err != nil {
		return "", err
	}
	return hash, nil
}

func (r *PlatformAgentReconciler) reconcileFluentBitConfigMap(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (string, error) {
	cm := buildFluentBitConfigMap(agent)
	if err := ctrl.SetControllerReference(agent, cm, r.Scheme); err != nil {
		return "", err
	}

	err := r.applyManaged(ctx, agent, cm)
	if err != nil {
		return "", err
	}

	hash, err := getConfigMapHash(cm)
	if err != nil {
		return "", err
	}
	return hash, nil
}

func (r *PlatformAgentReconciler) reconcileSettingsConfigMap(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (string, error) {
	cm := buildSettingsConfigMap(agent)
	if err := ctrl.SetControllerReference(agent, cm, r.Scheme); err != nil {
		return "", err
	}

	err := r.applyManaged(ctx, agent, cm)
	if err != nil {
		return "", err
	}

	hash, err := getConfigMapHash(cm)
	if err != nil {
		return "", err
	}
	return hash, nil
}

func parseManagedRepoEntries(raw string) ([]agentv1alpha1.ManagedRepoEntry, error) {
	entries, _, err := parseManagedRepoEntriesAt(raw)
	return entries, err
}

// parseManagedRepoEntriesAt is parseManagedRepoEntries with each entry's index
// in the JSON array, which a blank entry it drops would otherwise shift.
func parseManagedRepoEntriesAt(raw string) ([]agentv1alpha1.ManagedRepoEntry, []int, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return nil, nil, nil
	}
	if !strings.HasPrefix(raw, "[") {
		return nil, nil, fmt.Errorf("managed_repos JSON must be an array starting with '['")
	}
	var entries []agentv1alpha1.ManagedRepoEntry
	if err := json.Unmarshal([]byte(raw), &entries); err != nil {
		return nil, nil, fmt.Errorf("failed to unmarshal managed_repos JSON: %w", err)
	}
	var res []agentv1alpha1.ManagedRepoEntry
	var positions []int
	for i, e := range entries {
		u := strings.TrimSpace(e.URL)
		t := strings.TrimSpace(e.Type)
		if u != "" && t != "" {
			res = append(res, agentv1alpha1.ManagedRepoEntry{Type: t, URL: u})
			positions = append(positions, i)
		}
	}
	return res, positions, nil
}

func parseManagedRepos(raw string) ([]string, error) {
	entries, err := parseManagedRepoEntries(raw)
	if err != nil {
		return nil, err
	}
	var res []string
	for _, e := range entries {
		res = append(res, e.URL)
	}
	return res, nil
}

// reconcileGitopsStateConfigMap ensures the <agent-name>-gitops-state ConfigMap exists to track
// the agent's repositories. The repositories declared in spec.integration.repositories (or the
// deprecated spec.integration.github.gitRepo) are seeded into it — the GitOps and managed ones
// into managed_repos, the context ones into context_repos, the project ones into project_repos — and kept present on subsequent
// reconciles without removing any additional repositories added to the ConfigMap.
//
// Repository lifecycle and removal:
// The reconciler adds each declared repository to its list if it is not already present in
// the ConfigMap, preserving all existing entries. A missing GitOps repository goes to the front
// of managed_repos, because agent-side consumers read the first entry as the GitOps repository;
// the rest are appended. An entry already present is never moved. Repository removal/unregistration is
// administrator-driven via the ConfigMap: to unregister a repository, remove its entry directly
// from the list in the <agent-name>-gitops-state ConfigMap. If the repository to be removed is
// declared on the CR, remove it there as well so the reconciler does not re-append it on
// subsequent passes.
func (r *PlatformAgentReconciler) reconcileGitopsStateConfigMap(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	logger := logf.FromContext(ctx)
	cm := buildGitopsStateConfigMap(agent)
	if err := ctrl.SetControllerReference(agent, cm, r.Scheme); err != nil {
		return err
	}

	found := &corev1.ConfigMap{}
	err := r.Get(ctx, client.ObjectKey{Name: cm.Name, Namespace: cm.Namespace}, found)
	if err != nil {
		if errors.IsNotFound(err) {
			withCommonLabels(cm, agent)
			if err := r.Create(ctx, cm); err != nil {
				return err
			}
			return r.syncGithubTokenMinterConfigMap(ctx, agent, cm.Data[gitopsStateManagedReposKey], cm.Data[gitopsStateContextReposKey], cm.Data[gitopsStateProjectReposKey])
		}
		return err
	}

	// For each list the CR seeds, ensure its repositories are recorded without
	// overwriting other dynamically added repositories (mergeSeededRepoLists).
	updated := false
	for key, merged := range mergeSeededRepoLists(logger, agent, cm.Data, found.Data, found.Name) {
		if found.Data == nil {
			found.Data = map[string]string{}
		}
		found.Data[key] = merged
		updated = true
	}
	// The GitHub host key is the operator's alone: written from the
	// declaration, and removed when the declaration names github.com. A
	// declaration that does not resolve leaves it as it is, as it leaves the
	// lists.
	if wantHost, resolved := declaredGitHubHost(agent); resolved {
		haveHost, present := found.Data[gitopsStateGitHubHostKey]
		if (haveHost != wantHost && wantHost != "") || (wantHost == "" && present) {
			previous, next := haveHost, wantHost
			if previous == "" {
				previous = agentv1alpha1.DefaultGitHubHost
			}
			if next == "" {
				next = agentv1alpha1.DefaultGitHubHost
			}
			r.recordEvent(agent, corev1.EventTypeWarning, conditionReasonGitHubHostChanged, fmt.Sprintf(
				"the install's GitHub host changed from %s to %s; the first GitHub forge declared decides it, and repositories registered on %s are no longer served",
				previous, next, previous))
			if found.Data == nil {
				found.Data = map[string]string{}
			}
			if wantHost == "" {
				delete(found.Data, gitopsStateGitHubHostKey)
			} else {
				found.Data[gitopsStateGitHubHostKey] = wantHost
			}
			updated = true
		}
	}
	// The GitOps repository key is the operator's alone too: written from
	// the declaration, and removed when no repository has role gitops. A
	// declaration that does not resolve, or a gitops repository that
	// validation refuses, leaves it as it is, as it leaves the lists.
	if wantRepo, resolved := declaredGitOpsRepo(agent); resolved {
		haveRepo, present := found.Data[gitopsStateGitOpsRepoKey]
		if (wantRepo == "" && present) || (wantRepo != "" && haveRepo != wantRepo) {
			if found.Data == nil {
				found.Data = map[string]string{}
			}
			if wantRepo == "" {
				delete(found.Data, gitopsStateGitOpsRepoKey)
			} else {
				found.Data[gitopsStateGitOpsRepoKey] = wantRepo
			}
			logger.Info("updating the GitOps repository key in the gitops state ConfigMap",
				"configMap", found.Name, "key", gitopsStateGitOpsRepoKey, "removed", wantRepo == "")
			updated = true
		}
	}
	if updated {
		if err := r.Update(ctx, found); err != nil {
			return err
		}
	}

	return r.syncGithubTokenMinterConfigMap(ctx, agent, found.Data[gitopsStateManagedReposKey], found.Data[gitopsStateContextReposKey], found.Data[gitopsStateProjectReposKey])
}

// pruneStoredMinterPolicies is the minter step of a pass that refuses the
// spec (minterListVerdict): it removes the operator's minter policies for
// repositories that no stored list names any more, and does nothing else.
//
// It reads nothing from agent's spec, which the pass has refused. The full
// sync takes the organisation and the GitHub host from the spec, so run under
// a refused spec that changes either it would prune every working policy, or
// write policies for the refused organisation. Here the host is the one the
// gitops-state ConfigMap records, every organisation counts, and nothing is
// added or rewritten: a policy goes only when no GitHub entry in any stored
// list has its repository's name. That keeps a repository an administrator
// removes from the lists a revocation while the spec stands refused. A move
// from managed_repos to a read-only list is not applied until the spec is
// accepted.
//
// A GitHub entry that names no organisation (a bare repository name) keeps
// the policy of that name. The full sync reads it under the spec's
// organisation, and its policy key is the name whichever organisation that
// is, so each list is read a second time under a stand-in organisation
// (minterPruneAnyOrg) for those entries alone.
//
// As in the full sync, a list that does not parse or an entry that cannot be
// read under any organisation holds every prune; held names them (a list by
// its key, an entry by list and index) for the parked status message. Without
// the gitops-state ConfigMap, on an install that has never reconciled, there
// is nothing to prune.
func (r *PlatformAgentReconciler) pruneStoredMinterPolicies(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (held []string, err error) {
	logger := logf.FromContext(ctx)
	state := &corev1.ConfigMap{}
	if err := r.Get(ctx, client.ObjectKey{Name: agent.Name + gitopsStateConfigMapSuffix, Namespace: agent.Namespace}, state); err != nil {
		return nil, client.IgnoreNotFound(err)
	}
	minterCM := &corev1.ConfigMap{}
	if err := r.Get(ctx, client.ObjectKey{Name: minterConfigMapName, Namespace: agent.Namespace}, minterCM); err != nil {
		return nil, client.IgnoreNotFound(err)
	}
	tracked := parseManagedKeysAnnotation(minterCM.Annotations[AnnotationManagedMinterKeys])
	if len(tracked) == 0 {
		return nil, nil
	}
	githubHost := state.Data[gitopsStateGitHubHostKey]
	if githubHost == "" {
		githubHost = agentv1alpha1.DefaultGitHubHost
	}
	var listed []string
	for _, key := range []string{gitopsStateManagedReposKey, gitopsStateContextReposKey, gitopsStateProjectReposKey} {
		bare, _, err := minterBareRepos(logr.Discard(), state.Data[key], "", githubHost, key)
		if err != nil {
			held = append(held, key)
			continue
		}
		// The entries that name no organisation, and what no organisation
		// makes readable.
		bareNamed, unreadable, _ := minterBareRepos(logr.Discard(), state.Data[key], minterPruneAnyOrg, githubHost, key)
		held = append(held, unreadable...)
		listed = append(append(listed, bare...), bareNamed...)
	}
	if len(held) > 0 {
		logger.Info("keeping every tracked minter policy under a refused spec: stored repository lists or entries cannot be read", "held", held)
		return held, nil
	}
	pruned := false
	for key := range tracked {
		if key == minterBaseTemplateKey {
			continue
		}
		name := strings.TrimSuffix(key, minterPolicyKeySuffix)
		if slices.ContainsFunc(listed, func(repo string) bool { return strings.EqualFold(repo, name) }) {
			continue
		}
		delete(minterCM.Data, key)
		delete(tracked, key)
		pruned = true
	}
	if !pruned {
		return nil, nil
	}
	minterCM.Annotations[AnnotationManagedMinterKeys] = serializeManagedKeysAnnotation(tracked)
	return nil, r.Update(ctx, minterCM)
}

// mergeSeededRepoLists works out what reconcileGitopsStateConfigMap writes to
// the repository lists: for each list the CR seeds (seed, the data of
// buildGitopsStateConfigMap), the stored value with the declared repositories
// it lacks added. It returns only the lists that change, and modifies nothing.
// A list that cannot be parsed, on either side, is left as it is: the
// ConfigMap is administrator-writable, and rewriting a value the operator
// does not understand would lose it.
func mergeSeededRepoLists(logger logr.Logger, agent *agentv1alpha1.PlatformAgent, seed, stored map[string]string, configMapName string) map[string]string {
	changed := map[string]string{}
	gitops := seededGitOpsEntry(agent)
	for _, key := range []string{gitopsStateManagedReposKey, gitopsStateContextReposKey, gitopsStateProjectReposKey} {
		seeded := seed[key]
		if seeded == "" {
			continue
		}
		existing := strings.TrimSpace(stored[key])
		if existing == "" {
			changed[key] = seeded
			continue
		}
		specEntries, err := parseManagedRepoEntries(seeded)
		if err != nil {
			logger.Error(err, "skipping gitops state reconcile due to unparseable spec repository JSON", "list", key)
			continue
		}
		existingEntries, err := parseManagedRepoEntries(existing)
		if err != nil {
			logger.Error(err, "skipping gitops state reconcile due to unparseable existing list in ConfigMap",
				"configMap", configMapName, "list", key)
			continue
		}
		// A GitOps repository the list lacks goes first rather than last. The
		// entries carry no role, and the agent's token refresh mints for the
		// first managed entry when no repository is named, so appending would
		// leave whichever repository was first before -- the previous GitOps
		// repository, typically -- the one the token is scoped to. An entry
		// already in the list is never moved.
		// Both lookups stand for sameManagedRepo(stored, declared) over every
		// stored entry, which parses both sides: at 2,000 entries that took a
		// reconcile, and the admission webhook's call, from milliseconds to
		// tens of seconds. An entry spelt exactly as seeded, which is every
		// entry of a list the operator wrote, is found in exact. Any other is
		// found by what it resolves to, in resolved, which is built at the
		// first declared repository with no exact match.
		exact := make(map[agentv1alpha1.ManagedRepoEntry]struct{}, len(existingEntries))
		for _, ee := range existingEntries {
			exact[agentv1alpha1.ManagedRepoEntry{Type: ee.Type, URL: ee.URL}] = struct{}{}
		}
		var resolved map[managedRepoIdentity]struct{}
		var front, missing []agentv1alpha1.ManagedRepoEntry
		for _, se := range specEntries {
			_, present := exact[agentv1alpha1.ManagedRepoEntry{Type: se.Type, URL: se.URL}]
			if !present {
				if resolved == nil {
					resolved = make(map[managedRepoIdentity]struct{}, len(existingEntries))
					for _, ee := range existingEntries {
						if id, ok := storedRepoIdentity(ee); ok {
							resolved[id] = struct{}{}
						}
					}
				}
				if id, ok := seededRepoIdentity(se); ok {
					_, present = resolved[id]
				}
			}
			if !present {
				if key == gitopsStateManagedReposKey && gitops != nil && sameManagedRepo(se, *gitops) {
					front = append(front, se)
				} else {
					missing = append(missing, se)
				}
				// The added entry is a stored one to the declared repositories
				// after it.
				exact[agentv1alpha1.ManagedRepoEntry{Type: se.Type, URL: se.URL}] = struct{}{}
				if id, ok := storedRepoIdentity(se); ok {
					resolved[id] = struct{}{}
				}
			}
		}
		if len(front)+len(missing) > 0 {
			merged, err := mergeRepoEntries(existing, front, missing)
			if err != nil {
				logger.Error(err, "skipping gitops state reconcile; could not append to the list", "list", key)
				continue
			}
			changed[key] = merged
		}
	}
	return changed
}

// twoGitOpsLogged holds the PlatformAgents, as namespace/name, for which
// declaredGitOpsRepo has logged two gitops repositories. An entry goes when
// the declaration has one gitops repository or none again.
var twoGitOpsLogged sync.Map

// declaredGitOpsRepo is the value of the gitops_repo key: the managed_repos
// entry of the one repository with role gitops, as JSON, or "" when no
// repository has that role. resolved is false when the key must stay as it
// is: the declaration does not resolve, or the gitops repository is refused.
//
// The CRD admits at most one gitops repository, and Accepted refuses a second
// one. If two get through all the same (an API server without the CEL rule),
// the key is removed and not written: the agent must not use either one as
// the GitOps repository until the declaration is corrected. Problems reports
// the second one in the status conditions.
func declaredGitOpsRepo(agent *agentv1alpha1.PlatformAgent) (value string, resolved bool) {
	if agent.Spec.Integration == nil {
		return "", true
	}
	ri, err := agent.Spec.Integration.ResolveGit()
	if err != nil {
		return "", false
	}
	declared := ri.WithRole(agentv1alpha1.RepositoryRoleGitOps)
	if len(declared) <= 1 {
		twoGitOpsLogged.Delete(agent.Namespace + "/" + agent.Name)
	}
	switch {
	case len(declared) == 0:
		return "", true
	case len(declared) > 1:
		// Once for each PlatformAgent, not on every reconcile: Problems
		// already reports the second one in the status conditions.
		if _, logged := twoGitOpsLogged.LoadOrStore(agent.Namespace+"/"+agent.Name, true); !logged {
			manifestsLog.Info("not writing the GitOps repository key: more than one repository has role gitops",
				"key", gitopsStateGitOpsRepoKey, "count", len(declared),
				"namespace", agent.Namespace, "name", agent.Name)
		}
		return "", true
	}
	accepted := ri.Accepted(agentv1alpha1.RepositoryRoleGitOps)
	if len(accepted) != 1 {
		return "", false
	}
	entry, err := accepted[0].ManagedRepoEntry()
	if err != nil {
		return "", false
	}
	encoded, err := json.Marshal(entry)
	if err != nil {
		return "", false
	}
	return string(encoded), true
}

// conditionReasonGitHubHostChanged is the Event reason for a reconcile that
// moves the install's GitHub host.
const conditionReasonGitHubHostChanged = "GitHubHostChanged"

// declaredGitHubHost is the GitHub host the gitops-state ConfigMap carries:
// "" for github.com, so a github.com install carries no key, and the GitHub
// Enterprise Server host otherwise. resolved is false when the declaration
// does not resolve, and the key is then left as it is.
func declaredGitHubHost(agent *agentv1alpha1.PlatformAgent) (host string, resolved bool) {
	if agent.Spec.Integration == nil {
		return "", true
	}
	ri, err := agent.Spec.Integration.ResolveGit()
	if err != nil {
		return "", false
	}
	// A declared GitHub forge that validation refuses holds the key as it
	// is, as a refusal holds the minter's organisation and the egress: a typo
	// in the instance's forge must not move the install back to github.com.
	if ri.GitHubForgeRefused() {
		return "", false
	}
	if h := ri.GitHubHost(); h != agentv1alpha1.DefaultGitHubHost {
		return h, true
	}
	return "", true
}

// mergeRepoEntries puts front before a repository list's JSON and back after
// it, keeping every existing element's content as written; encoding/json only
// compacts its whitespace. Round-tripping the list through ManagedRepoEntry
// would drop what that type does not model — a context_repos entry's `ref`,
// or any field an administrator or a later agent version adds — and the
// entries parseManagedRepoEntries skips as incomplete.
func mergeRepoEntries(existing string, front, back []agentv1alpha1.ManagedRepoEntry) (string, error) {
	var raw []json.RawMessage
	if err := json.Unmarshal([]byte(existing), &raw); err != nil {
		return "", err
	}
	encode := func(entries []agentv1alpha1.ManagedRepoEntry) ([]json.RawMessage, error) {
		var out []json.RawMessage
		for _, e := range entries {
			b, err := json.Marshal(e)
			if err != nil {
				return nil, err
			}
			out = append(out, b)
		}
		return out, nil
	}
	head, err := encode(front)
	if err != nil {
		return "", err
	}
	tail, err := encode(back)
	if err != nil {
		return "", err
	}
	raw = append(append(head, raw...), tail...)
	out, err := json.Marshal(raw)
	if err != nil {
		return "", err
	}
	return string(out), nil
}

// sameManagedRepo reports whether two managed_repos URLs name one repository.
//
// A string comparison is not enough across an upgrade. An entry written by
// hand, or by an older operator, can spell the repository the operator now
// seeds canonically as "https://github.com/o/r" with a ".git" suffix or as a
// remote. Comparing the strings would append a second entry for the same
// repository: the agent would sweep it twice, and the old spelling would
// stay, since removal is administrator-driven by design. An entry in another
// case is another spelling to the agent, which compares managed slugs exactly,
// so it is seeded beside it, as a string comparison always did.
//
// Only an entry the agent reads counts as present, since treating one it
// skips as the seeded repository would leave the agent with none. The agent
// matches the type exactly, so "GitHub" is not "github", and it reads a GitHub
// entry only on github.com or as the bare owner/name shorthand, so
// "https://www.github.com/o/r" and a schemeless "www.github.com/o/r" are
// skipped. An unregistered type, and values the provider cannot resolve, are
// not treated as equal either: this ConfigMap is administrator-writable, so a
// value the operator does not understand is one it must leave alone.
func sameManagedRepo(existing, seeded agentv1alpha1.ManagedRepoEntry) bool {
	if existing.Type != seeded.Type {
		return false
	}
	if existing.URL == seeded.URL {
		return true
	}
	stored, ok := storedRepoIdentity(existing)
	if !ok {
		return false
	}
	declared, ok := seededRepoIdentity(seeded)
	return ok && stored == declared
}

// managedRepoIdentity is what sameManagedRepo compares once the spellings
// differ: the entry's type as written, the host the entry is resolved on, and
// the host and path it resolves to there. A stored entry and a seeded one
// name one repository when their identities are equal, so
// mergeSeededRepoLists looks a declared repository up among the stored
// entries without comparing it with each.
type managedRepoIdentity struct {
	entryType, resolvedOn, host, path string
}

// storedRepoIdentity is the identity of an entry as it is stored in a
// repository list, and false for an entry the agent skips or the provider
// cannot resolve: such an entry is the same repository as a seeded one only
// when the two are spelt alike.
func storedRepoIdentity(existing agentv1alpha1.ManagedRepoEntry) (managedRepoIdentity, bool) {
	// repo_ref.py reads a host after a remote's first `@` where git and this
	// parser read it after the last, so the agent skips an entry with two.
	if strings.Count(existing.URL, "@") > 1 {
		return managedRepoIdentity{}, false
	}
	// The agent refuses a value over its bound before it reads the syntax;
	// this parser's bound is MaxGitRepoURLLength, so userinfo can push an
	// entry past the agent's and still resolve here.
	if utf8.RuneCountInString(strings.TrimSpace(existing.URL)) > agentRepoRefMaxLength {
		return managedRepoIdentity{}, false
	}
	provider, err := agentv1alpha1.LookupGitProvider(existing.Type)
	if err != nil {
		return managedRepoIdentity{}, false
	}
	// The provider lifts every spelling of its host out of a schemeless path,
	// dropping a `user@` before it; the agent lifts only the canonical one,
	// and only bare, so `git@github.com/o/r` (an scp remote with its colon
	// mistyped) is one it skips, like any other host.
	if url := strings.TrimLeft(strings.TrimSpace(existing.URL), "/"); !strings.Contains(url, "://") {
		if first, _, _ := strings.Cut(url, "/"); strings.Contains(first, "@") && !strings.Contains(first, ":") {
			return managedRepoIdentity{}, false
		}
	}
	parsed, err := provider.ParseRepoRef(existing.URL)
	if err != nil {
		return managedRepoIdentity{}, false
	}
	// The entry is resolved on the host it names, and is the seeded
	// repository only where that is the host the seeded one is resolved on.
	// A bare owner/name names no host. The agent reads it for GitHub only on
	// github.com; on a GitHub Enterprise Server install it skips it.
	host := parsed.Host
	if host == "" {
		if provider.Name != agentv1alpha1.GitProviderGitHub {
			return managedRepoIdentity{}, false
		}
		host = provider.DefaultHost
	}
	ref, err := provider.Resolve(host, existing.URL, "")
	if err != nil {
		return managedRepoIdentity{}, false
	}
	// The path compares exactly. GitHub folds case, but the agent's readers of
	// managed_repos do not: the `--repo` allowlists and the token scope match
	// the spelling, so an entry in another case is not the declared one to
	// them, and counting it present would refuse `--repo` spelt as declared.
	return managedRepoIdentity{entryType: existing.Type, resolvedOn: host, host: ref.Host, path: ref.Path}, true
}

// seededRepoIdentity is the identity of an entry the operator seeds from the
// declaration: resolved on its provider's default host, or, for a provider
// with self-managed instances, on the host the entry names. It is false for
// an entry that does not resolve there.
func seededRepoIdentity(seeded agentv1alpha1.ManagedRepoEntry) (managedRepoIdentity, bool) {
	provider, err := agentv1alpha1.LookupGitProvider(seeded.Type)
	if err != nil {
		return managedRepoIdentity{}, false
	}
	host := provider.DefaultHost
	if provider.SelfManaged {
		parsed, err := provider.ParseRepoRef(seeded.URL)
		if err != nil || parsed.Host == "" {
			return managedRepoIdentity{}, false
		}
		host = parsed.Host
	}
	ref, err := provider.Resolve(host, seeded.URL, "")
	if err != nil {
		return managedRepoIdentity{}, false
	}
	return managedRepoIdentity{entryType: seeded.Type, resolvedOn: host, host: ref.Host, path: ref.Path}, true
}

func parseManagedKeysAnnotation(ann string) map[string]struct{} {
	keys := make(map[string]struct{})
	if strings.TrimSpace(ann) == "" {
		return keys
	}
	for _, k := range strings.Split(ann, ",") {
		k = strings.TrimSpace(k)
		if k != "" {
			keys[k] = struct{}{}
		}
	}
	return keys
}

func serializeManagedKeysAnnotation(keys map[string]struct{}) string {
	var list []string
	for k := range keys {
		list = append(list, k)
	}
	sort.Strings(list)
	return strings.Join(list, ",")
}

var minterRepoRegex = regexp.MustCompile(`(?m)^(\s*repositories:\s*\n)(?:\s*-\s*.*?\n)+`)

func renderRepoPolicy(baseTemplate string, repos []string) string {
	return minterRepoRegex.ReplaceAllStringFunc(baseTemplate, func(match string) string {
		lines := strings.Split(match, "\n")
		prefix := lines[0]
		indent := ""
		for _, ch := range prefix {
			if ch == ' ' || ch == '\t' {
				indent += string(ch)
			} else {
				break
			}
		}
		itemIndent := indent + "  "
		var sb strings.Builder
		sb.WriteString(prefix)
		for _, r := range repos {
			sb.WriteString("\n")
			sb.WriteString(itemIndent)
			sb.WriteString("- '")
			sb.WriteString(r)
			sb.WriteString("'")
		}
		sb.WriteString("\n")
		return sb.String()
	})
}

// renderReadOnlyPolicy renders the policy a context repository gets: baseTemplate
// with its scope map reduced to minterReadScope alone and that scope's
// repositories replaced by repos. Everything else at the top level (version,
// rule) is carried over as parsed.
//
// Parsed rather than edited by regex like renderRepoPolicy, because dropping
// the write scope is a structural edit: a text substitution that removes one
// mapping from a block it did not author is how a policy ends up carrying a
// scope nobody meant it to. sigs.k8s.io/yaml marshals through JSON, so keys come
// out sorted and the rendering is stable across reconciles.
//
// The second return is false when baseTemplate does not parse or carries no
// minterReadScope; the caller then renders no context policies rather than
// inventing a scope the minter was never told about.
func renderReadOnlyPolicy(baseTemplate string, repos []string) (string, bool) {
	var doc map[string]interface{}
	if err := yaml.Unmarshal([]byte(baseTemplate), &doc); err != nil || doc == nil {
		return "", false
	}
	scopes, ok := doc[minterScopeField].(map[string]interface{})
	if !ok {
		return "", false
	}
	readScope, ok := scopes[minterReadScope].(map[string]interface{})
	if !ok {
		return "", false
	}
	repoList := make([]interface{}, 0, len(repos))
	for _, repo := range repos {
		repoList = append(repoList, repo)
	}
	readScope[minterRepositoriesField] = repoList
	doc[minterScopeField] = map[string]interface{}{minterReadScope: readScope}
	rendered, err := yaml.Marshal(doc)
	if err != nil {
		return "", false
	}
	return string(rendered), true
}

// minterBareRepos returns the bare repository names in reposStr (a managed_repos
// or context_repos JSON list) that belong to primaryOrg, deduplicated and
// sorted. An empty primaryOrg accepts every organisation, as the managed sync
// always has. listName is for the log lines only. A list that is not JSON is
// an error, never an empty result: the caller skips the whole sync on it,
// because an empty result would read as "no repositories" and prune every
// policy the operator tracks. An entry that does not resolve is returned in
// unreadable, so the caller can tell a repository that left the list from one
// it could not read. It is named by list and index, as "managed_repos[2]",
// never by value: a hand-written clone URL can carry a credential, and the
// names reach the operator's log and the CR's status. The parser's errors
// quote the value too, so they are not logged either.
//
// githubHost is the install's GitHub host, which the minter mints for:
// github.com, or a GitHub Enterprise Server host. On a GitHub Enterprise
// Server install, a GitHub entry that names github.com is another host's
// repository, which the minter cannot mint for and the broker does not serve:
// it is skipped, not unreadable, so it does not hold pruning.
func minterBareRepos(logger logr.Logger, reposStr, primaryOrg, githubHost, listName string) (bare, unreadable []string, err error) {
	reposStr = strings.TrimSpace(reposStr)
	if reposStr == "" {
		return nil, nil, nil
	}
	entries, positions, err := parseManagedRepoEntriesAt(reposStr)
	if err != nil {
		return nil, nil, fmt.Errorf("unparseable %s in ConfigMap: %w", listName, err)
	}
	seen := make(map[string]struct{}, len(entries))
	for i, entry := range entries {
		// Another forge's entry is not the minter's: it never had a policy, and
		// the agent skips it by type too. Read as a GitHub URL it would be
		// unreadable, and hold every tracked policy for as long as it is listed.
		if entry.Type != agentv1alpha1.GitProviderGitHub {
			logger.V(1).Info("skipping a non-GitHub repository entry in minter policy sync", "list", listName, "index", positions[i], "type", entry.Type)
			continue
		}
		fullRepo := entry.URL
		// On a GitHub Enterprise Server install a bare owner/name names no
		// host, and the agent skips it (gitops_workspace), so the minter does
		// too: a write policy for a repository the agent never serves would
		// widen the token for nothing.
		if githubHost != agentv1alpha1.DefaultGitHubHost {
			// A port is skipped too: the agent reads a GitHub Enterprise
			// Server entry only without one (gitops_workspace._names_a_port).
			if agentEntryNamesAPort(fullRepo) {
				logger.Info("skipping a GitHub repository entry with a port in minter policy sync; the agent does not serve it",
					"list", listName, "index", positions[i], "githubHost", githubHost)
				continue
			}
			if ref, perr := agentv1alpha1.ParseRepoRef(fullRepo); perr == nil && ref.Host == "" {
				logger.Info("skipping a GitHub repository entry with no host in minter policy sync; on a GitHub Enterprise Server install an entry names its host",
					"list", listName, "index", positions[i], "githubHost", githubHost)
				continue
			}
		}
		slug, err := agentv1alpha1.GitHubRepoSlugOnHost(fullRepo, primaryOrg, githubHost)
		agentSpelling, spelled := agentURLSpelling(fullRepo)
		if err != nil && spelled {
			slug, err = agentv1alpha1.GitHubRepoSlugOnHost(agentSpelling, primaryOrg, githubHost)
		}
		if err != nil && githubHost != agentv1alpha1.DefaultGitHubHost && onGitHubDotCom(fullRepo, agentSpelling, spelled) {
			logger.Info("skipping a github.com repository entry in minter policy sync; the minter mints for the install's GitHub host",
				"list", listName, "index", positions[i], "githubHost", githubHost)
			continue
		}
		if err != nil {
			entryName := fmt.Sprintf("%s[%d]", listName, positions[i])
			logger.Info("skipping a repository entry the minter policy sync cannot read", "entry", entryName)
			unreadable = append(unreadable, entryName)
			continue
		}
		parts := strings.SplitN(slug, "/", 2)
		if len(parts) != 2 {
			continue
		}
		repoOrg, bareRepo := parts[0], parts[1]
		if primaryOrg != "" && !strings.EqualFold(repoOrg, primaryOrg) {
			logger.Info("skipping cross-org repository in minter policy sync; minter is scoped to primary org",
				"list", listName, "repo", slug, "repoOrg", repoOrg, "primaryOrg", primaryOrg)
			continue
		}
		if bareRepo+minterPolicyKeySuffix == minterBaseTemplateKey {
			// The base template is never claimed: a policy rendered under its
			// key becomes the template the next reconcile derives every policy
			// from, and a read-only rendering there strips the write scope from
			// every managed repository.
			logger.Info("skipping repository whose minter policy key would be the base template",
				"list", listName, "repo", slug, "key", minterBaseTemplateKey)
			continue
		}
		if _, exists := seen[bareRepo]; exists {
			continue
		}
		seen[bareRepo] = struct{}{}
		bare = append(bare, bareRepo)
	}
	sort.Strings(bare)
	return bare, unreadable, nil
}

// agentPortRegex is gitops_workspace._PORT_RE: a URL, or a bare host:port/path,
// that names a port.
var agentPortRegex = regexp.MustCompile(`(?i)^(?:[a-z][a-z0-9+.-]*://)?(?:[^/@]+@)?[^/:]+:\d+(?:/|$)`)

// agentEntryNamesAPort reports whether a registered URL names a port, as the
// agent reads it.
func agentEntryNamesAPort(value string) bool {
	return agentPortRegex.MatchString(strings.TrimSpace(value))
}

// onGitHubDotCom reports whether a GitHub entry that the install's GitHub
// Enterprise Server host refused reads as a github.com repository, as written
// or as the agent spells it. A bare name never reaches it: it resolves onto
// the declared host.
func onGitHubDotCom(fullRepo, agentSpelling string, spelled bool) bool {
	if _, err := agentv1alpha1.CleanRepoSlugWithOrg(fullRepo, ""); err == nil {
		return true
	}
	if !spelled {
		return false
	}
	_, err := agentv1alpha1.CleanRepoSlugWithOrg(agentSpelling, "")
	return err == nil
}

// agentURLSchemeRegex is the scheme urlsplit recognises before `://`.
var agentURLSchemeRegex = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9+.-]*$`)

// agentURLSpelling reads a URL as the agent does, and returns it as the
// `https://host/path` that names the same repository, for the parser to read
// or refuse. The agent takes any URL through urlsplit, whose scheme is not
// allowlisted (`git+ssh://`, `file://github.com/...`), whose hostname is the
// text after the last `@` and before the first colon, never validating a port,
// and whose path ends at a query or fragment; tabs and line breaks anywhere in
// the value are deleted before any of that. This parser refuses all of
// those, but the agent uses such an entry, so the minter must count it rather
// than hold every policy for an entry that is not broken. What the agent
// refuses stays refused: a value over its length bound, an empty host, and a
// path that is one segment once the port slot is gone
// (`https://github.com:owner/repo`).
func agentURLSpelling(value string) (string, bool) {
	// The bound is checked as the agent does, in code points and before
	// urlsplit deletes every tab, carriage return and newline in the value.
	text := strings.TrimSpace(value)
	if utf8.RuneCountInString(text) > agentRepoRefMaxLength {
		return "", false
	}
	text = strings.NewReplacer("\t", "", "\r", "", "\n", "").Replace(text)
	scheme, rest, ok := strings.Cut(text, "://")
	if !ok || !agentURLSchemeRegex.MatchString(scheme) {
		return "", false
	}
	if cut := strings.IndexAny(rest, "?#"); cut != -1 {
		rest = rest[:cut]
	}
	authority, path, _ := strings.Cut(rest, "/")
	// urlsplit refuses a bracket without its pair anywhere in the netloc.
	if strings.Contains(authority, "[") != strings.Contains(authority, "]") {
		return "", false
	}
	if at := strings.LastIndex(authority, "@"); at != -1 {
		// With any bracket in the userinfo, urlsplit requires the host to be
		// an address literal, so it refuses every GitHub spelling.
		if strings.ContainsAny(authority[:at], "[]") {
			return "", false
		}
		authority = authority[at+1:]
	}
	if strings.HasPrefix(authority, "[") {
		return "", false
	}
	host, _, _ := strings.Cut(authority, ":")
	if host == "" {
		return "", false
	}
	return "https://" + host + "/" + path, true
}

// minterGitHubHost is the GitHub host the minter mints for: the declaration's
// one GitHub host, or github.com when nothing declares one or the declaration
// does not resolve.
func minterGitHubHost(agent *agentv1alpha1.PlatformAgent) string {
	if agent.Spec.Integration == nil {
		return agentv1alpha1.DefaultGitHubHost
	}
	resolved, err := agent.Spec.Integration.ResolveGit()
	if err != nil || resolved == nil {
		return agentv1alpha1.DefaultGitHubHost
	}
	return resolved.GitHubHost()
}

// minterPrimaryOrg is the organisation the minter policies are scoped to, or,
// in skip, why the sync must leave them as they were.
func minterPrimaryOrg(agent *agentv1alpha1.PlatformAgent) (primaryOrg, skip string) {
	if agent.Spec.Integration == nil {
		return "", ""
	}
	resolved, err := agent.Spec.Integration.ResolveGit()
	if err != nil {
		// Both spellings set. Nothing can say which forge the organisation
		// is read from, and an empty primaryOrg would accept every
		// organisation, so leave the policies as they were. The reconcile
		// status already reports the declaration.
		return "", "git integration does not resolve: " + err.Error()
	}
	// An empty primaryOrg accepts every organisation, and a primary
	// organisation chosen from what validation left standing can be
	// another forge's or another repository's. Where validation refused
	// something the organisation is read from, syncing would widen or
	// move the policies rather than leave them as they were. Skip the
	// sync until the declaration is fixed; the reconcile status already
	// reports it.
	if resolved.ScopeRefused(agentv1alpha1.GitProviderGitHub) {
		return "", "validation refuses something the github organisation is read from"
	}
	return resolved.PrimaryNamespace(agentv1alpha1.GitProviderGitHub), ""
}

// minterHeldEntries returns the GitHub repository entries that stop
// syncGithubTokenMinterConfigMap from pruning, for the Degraded condition: a
// revocation that silently does not happen is what a condition reports. It is
// nil where the sync would not run, or would have nothing to prune: no minter
// ConfigMap, no base template, or no policy the operator tracks.
func (r *PlatformAgentReconciler) minterHeldEntries(ctx context.Context, agent *agentv1alpha1.PlatformAgent, managedReposStr, contextReposStr, projectReposStr string) []string {
	minterCM := &corev1.ConfigMap{}
	if err := r.Get(ctx, client.ObjectKey{Name: minterConfigMapName, Namespace: agent.Namespace}, minterCM); err != nil {
		return nil
	}
	if strings.TrimSpace(minterCM.Data[minterBaseTemplateKey]) == "" ||
		len(parseManagedKeysAnnotation(minterCM.Annotations[AnnotationManagedMinterKeys])) == 0 {
		return nil
	}
	primaryOrg, skip := minterPrimaryOrg(agent)
	if skip != "" {
		return nil
	}
	githubHost := minterGitHubHost(agent)
	_, managed, errManaged := minterBareRepos(logr.Discard(), managedReposStr, primaryOrg, githubHost, gitopsStateManagedReposKey)
	_, contextHeld, errContext := minterBareRepos(logr.Discard(), contextReposStr, primaryOrg, githubHost, gitopsStateContextReposKey)
	_, projectHeld, errProject := minterBareRepos(logr.Discard(), projectReposStr, primaryOrg, githubHost, gitopsStateProjectReposKey)
	if errManaged != nil || errContext != nil || errProject != nil {
		return nil
	}
	return slices.Concat(managed, contextHeld, projectHeld)
}

// minterHeldMessage names at most minterHeldEntriesShown held entries, by the
// list-and-index names minterBareRepos gives them: the values are
// administrator-written URLs that can carry a credential, and the Degraded
// message is readable by anyone who can read the PlatformAgent.
func minterHeldMessage(cmName string, held []string) string {
	return fmt.Sprintf("GitHub repository entries in ConfigMap %s cannot be read (%s); no minter policy is pruned, so a repository removed from the lists keeps its write policy, until they are corrected or removed", cmName, minterHeldShown(held))
}

// minterHeldShown lists at most minterHeldEntriesShown of held and counts
// the rest.
func minterHeldShown(held []string) string {
	shown := strings.Join(held[:min(len(held), minterHeldEntriesShown)], hostPathDroppedEntrySeparator)
	if extra := len(held) - minterHeldEntriesShown; extra > 0 {
		shown += fmt.Sprintf(minterHeldMoreFmt, extra)
	}
	return shown
}

// minterPolicyPlanForStatus is the plan the next minter policy sync makes,
// for MinterPolicyNearLimit and MinterPolicyOverLimit. ok is false where the
// sync would not run, as minterHeldEntries' nil.
func (r *PlatformAgentReconciler) minterPolicyPlanForStatus(ctx context.Context, agent *agentv1alpha1.PlatformAgent, managedReposStr, contextReposStr, projectReposStr string) (minterPolicyPlan, bool) {
	minterCM := &corev1.ConfigMap{}
	if err := r.Get(ctx, client.ObjectKey{Name: minterConfigMapName, Namespace: agent.Namespace}, minterCM); err != nil {
		return minterPolicyPlan{}, false
	}
	return planMinterPolicySync(logr.Discard(), agent, minterCM, managedReposStr, contextReposStr, projectReposStr)
}

// minterPolicyOverLimitMessage is the Degraded message for
// MinterPolicyOverLimit: counts and sizes only, no repository names.
func minterPolicyOverLimitMessage(plan minterPolicyPlan) string {
	held := ""
	if plan.rewritesHeld {
		held = "; the policies it holds keep their current content, since rewriting them from default.yaml would not fit either, and only removals are written"
	}
	return fmt.Sprintf("ConfigMap %s would hold %d bytes of data and %d bytes of annotations with a policy for each of the %d active GitHub repositories, past the API server's limits (%d and %d); "+
		"%d of them have no minter policy and cannot be minted for until repositories are removed from the lists%s",
		minterConfigMapName, plan.dataBytes, plan.annotationBytes, plan.repositories, corev1.MaxSecretSize, apivalidation.TotalAnnotationSizeLimitB, plan.withheld, held)
}

// minterPolicyNearLimitMessage is the MinterPolicyNearLimit condition's
// message, or "" when the condition is to be absent: at or below
// minterPolicyNearLimitPercent of both limits, or no sync to plan.
func minterPolicyNearLimitMessage(plan minterPolicyPlan, ok bool) string {
	if !ok {
		return ""
	}
	dataNear := plan.dataBytes*100 > corev1.MaxSecretSize*minterPolicyNearLimitPercent
	annotationNear := plan.annotationBytes*100 > apivalidation.TotalAnnotationSizeLimitB*minterPolicyNearLimitPercent
	if !dataNear && !annotationNear {
		return ""
	}
	return fmt.Sprintf("ConfigMap %s holds %d bytes of data (limit %d) and %d bytes of annotations (limit %d) for %d active GitHub repositories, past %d%% of a limit; "+
		"past the limit, new repositories get no minter policy",
		minterConfigMapName, plan.dataBytes, corev1.MaxSecretSize, plan.annotationBytes, apivalidation.TotalAnnotationSizeLimitB, plan.repositories, minterPolicyNearLimitPercent)
}

// minterPolicyNearLimitStatus is the MinterPolicyNearLimit message for this
// pass, and whether the pass could tell. With a sync to plan it measures the
// plan. With none (a git integration or repository list that cannot be read,
// or no list at all) it measures the minter policy ConfigMap as it stands,
// counting the policies the operator tracks in it, and an absent ConfigMap
// holds nothing. Only a failed read of that ConfigMap leaves the condition as
// it was.
func (r *PlatformAgentReconciler) minterPolicyNearLimitStatus(ctx context.Context, agent *agentv1alpha1.PlatformAgent, plan minterPolicyPlan, ok bool) (string, bool) {
	if ok {
		return minterPolicyNearLimitMessage(plan, true), true
	}
	cm := &corev1.ConfigMap{}
	if err := r.Get(ctx, client.ObjectKey{Name: minterConfigMapName, Namespace: agent.Namespace}, cm); err != nil {
		if errors.IsNotFound(err) {
			return "", true
		}
		return "", false
	}
	current := minterPolicyPlan{
		dataBytes:       minterConfigMapDataBytes(cm),
		annotationBytes: minterConfigMapAnnotationBytes(cm),
		repositories:    len(parseManagedKeysAnnotation(cm.Annotations[AnnotationManagedMinterKeys])),
	}
	return minterPolicyNearLimitMessage(current, true), true
}

// minterPolicyNearLimitConditionCurrent reports whether the
// MinterPolicyNearLimit condition already says msg, where "" means absent.
func minterPolicyNearLimitConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, minterPolicyNearLimitConditionType)
	if msg == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == minterPolicyNearLimitReason && existing.Message == msg
}

// setMinterPolicyNearLimitCondition writes the MinterPolicyNearLimit
// condition, or removes it when msg is "". The caller does the API write.
func setMinterPolicyNearLimitCondition(agent *agentv1alpha1.PlatformAgent, msg string, now metav1.Time) {
	if msg == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, minterPolicyNearLimitConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               minterPolicyNearLimitConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             minterPolicyNearLimitReason,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

// syncGithubTokenMinterConfigMap ensures that for every repository in managed_repos that belongs
// to the primary GitHub organization (minterPrimaryOrg, from the declaration), a corresponding <repo>.yaml
// entry exists in github-token-minter-config ConfigMap, and that every same-organization
// repository in context_repos or project_repos has a <repo>.yaml carrying the read-only scope alone.
// Repositories belonging to a different organization are skipped because the minter instance is
// bound to the primary organization directory (/etc/minty/<primary-org>/).
//
// A managed repository's policy is default.yaml with the repository list replaced by that one
// repository (renderRepoPolicy). A context repository's policy is default.yaml reduced to
// minterReadScope, listing that one repository (renderReadOnlyPolicy): the broker mints from it
// for its own clone and nothing else, so a private context repository is readable without a
// write token ever covering it. A repository in both lists is managed and keeps the write
// rendering. A project repository's policy is a context one's: the broker mints it only for the
// planner's and the curator's reads. A repository in project_repos is never managed, as the
// broker's write gate has it, so it renders read-only whatever else lists it. A default.yaml without the read scope renders neither.
//
// One repository per key, not the whole list in every key. Each key used to carry every same-org
// repository of its kind, which made the ConfigMap quadratic in the repository count: with the
// chart's default.yaml it crossed the API server's 1 MiB object limit near 119 managed
// repositories, and from there no repository could be onboarded. The broker mints a write token
// per repository to match (agents/platform/scripts/github_token_refresh.py), as it always has
// for read and sweep tokens.
//
// Key ownership contract:
// The operator owns every <repo>.yaml key for an active managed or context repository (including
// adopting pre-rendered chart or template keys). Hand-editing <repo>.yaml keys for active
// repositories is unsupported: custom edits will be overwritten with policy rendered from
// default.yaml on reconcile, and the key will be pruned when the repository is unregistered from
// every list — unless a GitHub entry in any list cannot be read, which holds all pruning
// (Degraded/MinterPruningHeld) until it is fixed. Keys for repositories present in neither list
// (and default.yaml itself) are never claimed or pruned.
func (r *PlatformAgentReconciler) syncGithubTokenMinterConfigMap(ctx context.Context, agent *agentv1alpha1.PlatformAgent, managedReposStr, contextReposStr, projectReposStr string) error {
	logger := logf.FromContext(ctx)
	minterCM := &corev1.ConfigMap{}
	err := r.Get(ctx, client.ObjectKey{Name: minterConfigMapName, Namespace: agent.Namespace}, minterCM)
	if err != nil {
		if errors.IsNotFound(err) {
			return nil
		}
		return err
	}
	plan, ok := planMinterPolicySync(logger, agent, minterCM, managedReposStr, contextReposStr, projectReposStr)
	if !ok {
		return nil
	}
	if plan.withheld > 0 || plan.rewritesHeld {
		logger.Info("withholding minter policy writes: the ConfigMap would pass the API server's size limits",
			"configMap", minterConfigMapName, "dataBytes", plan.dataBytes, "annotationBytes", plan.annotationBytes,
			"repositories", plan.repositories, "withheld", plan.withheld, "rewritesHeld", plan.rewritesHeld)
	}
	if !plan.updated {
		return nil
	}
	minterCM.Data = plan.object.Data
	minterCM.Annotations = plan.object.Annotations
	return r.Update(ctx, minterCM)
}

// minterPolicyPlan is what one minter policy sync writes, worked out without
// writing it: the sync applies it, and the status pass reads its sizes for
// MinterPolicyNearLimit and MinterPolicyOverLimit.
type minterPolicyPlan struct {
	// object is a copy of the ConfigMap as the sync would leave it; nil
	// only if even the prune-only plan does not fit, which a stored object
	// the API server accepted cannot reach.
	object *corev1.ConfigMap
	// updated is whether object differs from what is stored.
	updated bool
	// dataBytes and annotationBytes are the sizes the API server's
	// validation counts (the values of data, and the keys and values of the
	// annotations) for the object with every active repository's policy,
	// whether or not it fits.
	dataBytes       int
	annotationBytes int
	// repositories is how many active repositories should have a policy.
	repositories int
	// withheld is how many of them get no policy, because adding theirs would
	// take the object past a limit. Zero while everything fits.
	withheld int
	// written is how many of them have a policy the operator wrote: a key it
	// tracks in the managed-keys annotation. A key that is only present, such
	// as the primary repository's policy the chart and the kustomize template
	// create beside default.yaml, is not one.
	written int
	// rewritesHeld is set when even the held policies, rewritten from the
	// base template, would not fit: they keep their current content, and
	// only prunes are written.
	rewritesHeld bool
	// expected is each active repository's policy by key, and unreadable the
	// entries that hold pruning, for minterPolicyCapacity.
	expected   map[string]string
	unreadable []string
	// unparseableList is set, on a plan returned with ok false, to the key
	// of the repository list that does not parse, where that is why the sync
	// does not run.
	unparseableList string
	// orgUnresolved is set, on a plan returned with ok false, to why the
	// GitHub organisation could not be read from the spec (minterPrimaryOrg),
	// where that is why the sync does not run.
	orgUnresolved string
}

// overLimit is whether the plan leaves a repository without its policy, or a
// held policy without its rewrite.
func (p minterPolicyPlan) overLimit() bool {
	return p.withheld > 0 || p.rewritesHeld
}

// minterPolicyCapacity is how many of the plan's repositories, taken in key
// order, minterCM can hold a policy for within the API server's limits. It
// measures the same object the sync would write (applyMinterPolicies), so the
// base template, the keys the operator does not own and the managed-keys
// annotation all count. Policies differ in size with the repository's name
// and role, so for another choice of repositories the number is approximate.
//
// While an unreadable entry holds the prune (plan.unreadable), the sync keeps
// every key the operator tracks. The plan's own keys past the first n are
// taken out of each probe all the same, or the probe would measure the first
// n beside every policy already held, and report fewer than the ConfigMap
// holds. A tracked key the plan does not name stays, as the sync keeps it.
func minterPolicyCapacity(minterCM *corev1.ConfigMap, plan minterPolicyPlan) int {
	keys := make([]string, 0, len(plan.expected))
	for key := range plan.expected {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	fits := func(n int) bool {
		subset := make(map[string]string, n)
		for _, key := range keys[:n] {
			subset[key] = plan.expected[key]
		}
		candidate := minterCM.DeepCopy()
		if candidate.Data == nil {
			candidate.Data = map[string]string{}
		}
		if len(plan.unreadable) > 0 {
			tracked := parseManagedKeysAnnotation(candidate.Annotations[AnnotationManagedMinterKeys])
			dropped := false
			for _, key := range keys[n:] {
				if _, ok := tracked[key]; ok {
					delete(candidate.Data, key)
					delete(tracked, key)
					dropped = true
				}
			}
			if dropped {
				candidate.Annotations[AnnotationManagedMinterKeys] = serializeManagedKeysAnnotation(tracked)
			}
		}
		applyMinterPolicies(logr.Discard(), candidate, subset, plan.unreadable)
		return minterConfigMapFits(candidate)
	}
	// The first count that does not fit; one less is the capacity.
	return max(sort.Search(len(keys)+1, func(n int) bool { return !fits(n) })-1, 0)
}

// MinterListRefusal is why agent's declared repositories are refused for the
// token minter at admission, or "" when they are not: the part of
// minterListVerdict that judges what the spec adds. An edit that adds nothing
// to the repository lists is never refused here, so a list can always be
// shortened.
func MinterListRefusal(ctx context.Context, reader client.Reader, agent *agentv1alpha1.PlatformAgent) (string, error) {
	msg, _, err := minterListVerdict(ctx, reader, agent, false)
	return msg, err
}

// minterListVerdict is the one rule the admission webhook and the reconcile
// share for the token minter's size: msg is why agent's repository
// declaration is refused, or "" when it is not.
//
// The operator adds each declared repository to the gitops-state lists and
// writes one minter policy per same-organisation GitHub repository in them.
// A declaration whose additions would take the minter policy ConfigMap past
// the API server's limits is refused whole, so an install is never left with
// repositories the agent is told about and cannot mint a token for.
//
// It refuses what this spec adds. A spec that adds nothing to the lists is
// not refused for it, so an install whose lists are already past the limit
// (an upgrade from a hand-raised CRD, or lists edited in the ConfigMap) keeps
// reconciling as before, under MinterPolicyOverLimit; and an addition that
// leaves the minter policy ConfigMap no larger than the stored lists already
// make it (another forge's repositories) is not the minter's to refuse.
//
// One case is refused without an addition, and only where storedToo is set,
// which the reconcile does and the webhook does not: the lists are past the
// limit and the operator has written a policy for none of their repositories
// (minterPolicyPlan.written: a policy the chart or the kustomize template
// created for the primary repository is not one). stored
// is true for it. That is a list written while its size could not be judged:
// the minter policy ConfigMap arrived after the first reconcile, or had no
// base template yet. No policy was ever written for it, so withholding as
// before would leave an install that mints for nothing. An install that was
// past the limit before this check existed holds the policies it had, and is
// never refused this way.
//
// A declaration with no GitHub repository adds no minter policy: a
// stored-token forge has none. The webhook reads nothing for it and never
// refuses it. The reconcile still makes the stored-list check, so emptying
// spec.integration.repositories does not release lists refused that way.
// Without a minter policy ConfigMap, or a base template in it, the size
// cannot be judged and nothing is refused.
//
// A stored list that does not parse (broken JSON, or anything that is not a
// JSON array, null included: no reader in this package takes null for an
// empty list) leaves nothing to size either, and neither does a spec the
// GitHub organisation cannot be read from (minterPrimaryOrg: a refused entry
// the organisation is read from), which the sync skips before it parses
// anything. Where the merge would add a GitHub repository to a list all the
// same (mergeAddsAGitHubRepository), that is an error (minterListHoldError):
// the reconcile reports it on the status, returns it and retries, so nothing
// is merged that could not be judged, and the webhook admits with a warning. Merging would put the lists past the
// limit unseen, and once the list was repaired the additions would already be
// stored, where they are not refused.
func minterListVerdict(ctx context.Context, reader client.Reader, agent *agentv1alpha1.PlatformAgent, storedToo bool) (msg string, stored bool, err error) {
	seed := buildGitopsStateConfigMap(agent)
	if !storedToo && !seedsAGitHubRepository(seed.Data) {
		return "", false, nil
	}
	minterCM := &corev1.ConfigMap{}
	if err := reader.Get(ctx, client.ObjectKey{Name: minterConfigMapName, Namespace: agent.Namespace}, minterCM); err != nil {
		return "", false, client.IgnoreNotFound(err)
	}
	state := &corev1.ConfigMap{}
	if err := reader.Get(ctx, client.ObjectKey{Name: seed.Name, Namespace: agent.Namespace}, state); err != nil && !errors.IsNotFound(err) {
		return "", false, err
	}
	changed := mergeSeededRepoLists(logr.Discard(), agent, seed.Data, state.Data, seed.Name)
	list := func(key string) string {
		if merged, ok := changed[key]; ok {
			return merged
		}
		return state.Data[key]
	}
	plan, ok := planMinterPolicySync(logr.Discard(), agent, minterCM, list(gitopsStateManagedReposKey), list(gitopsStateContextReposKey), list(gitopsStateProjectReposKey))
	if !ok && mergeAddsAGitHubRepository(changed, state.Data) {
		if plan.unparseableList != "" {
			return "", false, &minterListHoldError{reason: conditionReasonCorruptManagedRepos,
				message: fmt.Sprintf(minterListUnparseableFmt, plan.unparseableList, seed.Name)}
		}
		if plan.orgUnresolved != "" {
			return "", false, &minterListHoldError{reason: conditionReasonInvalidGitRepoURL,
				message: fmt.Sprintf(minterListOrgUnresolvedFmt, plan.orgUnresolved)}
		}
	}
	if !ok || !plan.overLimit() {
		return "", false, nil
	}
	// With nothing to merge, plan is the plan of the stored lists already,
	// and the spec adds nothing to refuse.
	if len(changed) > 0 {
		before, beforeOK := planMinterPolicySync(logr.Discard(), agent, minterCM, state.Data[gitopsStateManagedReposKey], state.Data[gitopsStateContextReposKey], state.Data[gitopsStateProjectReposKey])
		// What the spec adds makes the minter policy ConfigMap larger than the
		// stored lists already make it.
		if !(beforeOK && before.overLimit() && plan.dataBytes <= before.dataBytes && plan.annotationBytes <= before.annotationBytes) {
			inLists := 0
			if beforeOK {
				inLists = before.repositories
			}
			return fmt.Sprintf(minterListRefusedFmt, plan.repositories, inLists, minterConfigMapName,
				plan.dataBytes, corev1.MaxSecretSize, plan.annotationBytes, apivalidation.TotalAnnotationSizeLimitB,
				minterPolicyCapacity(minterCM, plan), seed.Name), false, nil
		}
	}
	if storedToo && plan.repositories > 0 && plan.written == 0 {
		return fmt.Sprintf(minterListStoredRefusedFmt, seed.Name, plan.repositories, minterConfigMapName,
			plan.dataBytes, corev1.MaxSecretSize, plan.annotationBytes, apivalidation.TotalAnnotationSizeLimitB,
			minterPolicyCapacity(minterCM, plan)), true, nil
	}
	return "", false, nil
}

// minterListHoldError is minterListVerdict's error for a spec that cannot be
// sized because of an input an administrator has to repair: a stored list
// that does not parse, or a GitHub organisation that cannot be read from the
// spec. reason is the existing status reason it is reported under:
// InvalidGitRepoURL for the organisation, and CorruptManagedRepos for the
// list, which is a new use of that reason where the list is context_repos or
// project_repos. message quotes no repository value. The reconcile
// reports it on the status and returns it; the webhook admits on it with a
// warning. A read error is never one.
type minterListHoldError struct {
	reason  string
	message string
}

func (e *minterListHoldError) Error() string { return e.message }

// mergeAddsAGitHubRepository is whether changed (the lists
// mergeSeededRepoLists would write) holds a GitHub entry that stored does
// not: an addition the token minter would owe a policy. The merge only
// appends, so a list adds one where it holds more GitHub entries than it did.
// A changed list that does not parse counts.
func mergeAddsAGitHubRepository(changed, stored map[string]string) bool {
	gitHubEntries := func(list string) (int, error) {
		entries, err := parseManagedRepoEntries(list)
		n := 0
		for _, e := range entries {
			if e.Type == agentv1alpha1.GitProviderGitHub {
				n++
			}
		}
		return n, err
	}
	for key, merged := range changed {
		after, err := gitHubEntries(merged)
		if err != nil {
			return true
		}
		// stored[key] parses, or the merge would have left the list alone.
		if before, _ := gitHubEntries(stored[key]); after > before {
			return true
		}
	}
	return false
}

// seedsAGitHubRepository is whether any repository list of seed (the data of
// buildGitopsStateConfigMap) holds a GitHub entry: the only kind the token
// minter holds a policy for. A list that does not parse counts, so the caller
// goes on to the check that reports it.
func seedsAGitHubRepository(seed map[string]string) bool {
	for _, key := range []string{gitopsStateManagedReposKey, gitopsStateContextReposKey, gitopsStateProjectReposKey} {
		if seed[key] == "" {
			continue
		}
		entries, err := parseManagedRepoEntries(seed[key])
		if err != nil {
			return true
		}
		if slices.ContainsFunc(entries, func(e agentv1alpha1.ManagedRepoEntry) bool { return e.Type == agentv1alpha1.GitProviderGitHub }) {
			return true
		}
	}
	return false
}

// minterConfigMapDataBytes is the size the API server holds a ConfigMap's
// data to (corev1.MaxSecretSize): the values of data and binaryData, keys
// not counted.
func minterConfigMapDataBytes(cm *corev1.ConfigMap) int {
	total := 0
	for _, v := range cm.Data {
		total += len(v)
	}
	for _, v := range cm.BinaryData {
		total += len(v)
	}
	return total
}

// minterConfigMapAnnotationBytes is the size the API server holds an
// object's annotations to (apivalidation.TotalAnnotationSizeLimitB).
func minterConfigMapAnnotationBytes(cm *corev1.ConfigMap) int {
	total := 0
	for k, v := range cm.Annotations {
		total += len(k) + len(v)
	}
	return total
}

func minterConfigMapFits(cm *corev1.ConfigMap) bool {
	return minterConfigMapDataBytes(cm) <= corev1.MaxSecretSize &&
		minterConfigMapAnnotationBytes(cm) <= apivalidation.TotalAnnotationSizeLimitB
}

// planMinterPolicySync works out the sync for minterCM, which it does not
// modify. ok is false where the sync does not run (no base template, nothing
// tracked and nothing listed, the organisation unresolved, a list that does
// not parse).
//
// Where every active repository's policy fits the API server's limits, the
// plan writes them all. Where it does not, the plan withholds the policies
// the ConfigMap does not hold yet and still rewrites and prunes the ones it
// does, so a repository removed from the lists loses its policy as before;
// an Update the API server would refuse would hold the prune too. Where even
// that does not fit (a base template grown past the limit), the held
// policies keep their current content and only prunes are written.
func planMinterPolicySync(logger logr.Logger, agent *agentv1alpha1.PlatformAgent, minterCM *corev1.ConfigMap, managedReposStr, contextReposStr, projectReposStr string) (minterPolicyPlan, bool) {
	if minterCM.Data == nil {
		return minterPolicyPlan{}, false
	}

	baseTemplate, ok := minterCM.Data[minterBaseTemplateKey]
	if !ok || strings.TrimSpace(baseTemplate) == "" {
		return minterPolicyPlan{}, false
	}

	managedReposStr = strings.TrimSpace(managedReposStr)
	contextReposStr = strings.TrimSpace(contextReposStr)
	projectReposStr = strings.TrimSpace(projectReposStr)

	// Read operator-managed keys from annotation
	existingAnn := ""
	if minterCM.Annotations != nil {
		existingAnn = minterCM.Annotations[AnnotationManagedMinterKeys]
	}
	operatorManagedKeys := parseManagedKeysAnnotation(existingAnn)

	// If every list is empty and no keys are tracked as operator-managed, no-op to avoid touching unmanaged keys.
	if managedReposStr == "" && contextReposStr == "" && projectReposStr == "" && len(operatorManagedKeys) == 0 {
		return minterPolicyPlan{}, false
	}

	primaryOrg, skip := minterPrimaryOrg(agent)
	if skip != "" {
		logger.Info("skipping minter policy sync: " + skip)
		return minterPolicyPlan{orgUnresolved: skip}, false
	}

	// Every list is parsed before anything is computed from any: an
	// unparseable one skips the sync and leaves the ConfigMap as it is, as the
	// managed-only sync always did. Treating it as empty would prune every
	// tracked policy and break every write until the JSON was repaired.
	githubHost := minterGitHubHost(agent)
	allBareRepos, unreadableManaged, err := minterBareRepos(logger, managedReposStr, primaryOrg, githubHost, gitopsStateManagedReposKey)
	if err != nil {
		logger.Error(err, "skipping minter policy sync due to unparseable repository list in ConfigMap", "list", gitopsStateManagedReposKey)
		return minterPolicyPlan{unparseableList: gitopsStateManagedReposKey}, false
	}
	contextCandidates, unreadableContext, err := minterBareRepos(logger, contextReposStr, primaryOrg, githubHost, gitopsStateContextReposKey)
	if err != nil {
		logger.Error(err, "skipping minter policy sync due to unparseable repository list in ConfigMap", "list", gitopsStateContextReposKey)
		return minterPolicyPlan{unparseableList: gitopsStateContextReposKey}, false
	}
	projectCandidates, unreadableProject, err := minterBareRepos(logger, projectReposStr, primaryOrg, githubHost, gitopsStateProjectReposKey)
	if err != nil {
		logger.Error(err, "skipping minter policy sync due to unparseable repository list in ConfigMap", "list", gitopsStateProjectReposKey)
		return minterPolicyPlan{unparseableList: gitopsStateProjectReposKey}, false
	}
	unreadable := slices.Concat(unreadableManaged, unreadableContext, unreadableProject)
	// A project repository is never managed, whatever else lists it, in any
	// letter case (GitHub's names are case-insensitive): the broker's write
	// gate refuses it, so no write policy covers it either.
	allBareRepos = slices.DeleteFunc(allBareRepos, func(bareRepo string) bool {
		return slices.ContainsFunc(projectCandidates, func(p string) bool { return strings.EqualFold(p, bareRepo) })
	})
	// Otherwise managed wins: a repository registered in managed_repos and
	// context_repos is written to, so its policy is the write one, and it is
	// left out of the read-only list. Context and project repositories render
	// alike.
	var contextBareRepos []string
	for _, bareRepo := range slices.Concat(contextCandidates, projectCandidates) {
		if !slices.Contains(allBareRepos, bareRepo) && !slices.Contains(contextBareRepos, bareRepo) {
			contextBareRepos = append(contextBareRepos, bareRepo)
		}
	}

	// key -> the content it must hold. No capacity hint: both lengths come from
	// ConfigMap JSON, and CodeQL (go/allocation-size-overflow) flags their sum
	// as an allocation size that untrusted input could overflow.
	expected := make(map[string]string)
	for _, bareRepo := range allBareRepos {
		expected[bareRepo+minterPolicyKeySuffix] = renderRepoPolicy(baseTemplate, []string{bareRepo})
	}
	for _, bareRepo := range contextBareRepos {
		readContent, ok := renderReadOnlyPolicy(baseTemplate, []string{bareRepo})
		if !ok {
			logger.Info("skipping context_repos and project_repos in minter policy sync; default.yaml has no read-only scope",
				"scope", minterReadScope, "repos", contextBareRepos)
			break
		}
		expected[bareRepo+minterPolicyKeySuffix] = readContent
	}

	written := 0
	for key := range expected {
		_, tracked := operatorManagedKeys[key]
		if _, exists := minterCM.Data[key]; exists && tracked {
			written++
		}
	}
	full := minterCM.DeepCopy()
	fullUpdated := applyMinterPolicies(logger, full, expected, unreadable)
	plan := minterPolicyPlan{
		dataBytes:       minterConfigMapDataBytes(full),
		annotationBytes: minterConfigMapAnnotationBytes(full),
		repositories:    len(expected),
		written:         written,
		expected:        expected,
		unreadable:      unreadable,
	}
	if minterConfigMapFits(full) {
		plan.object, plan.updated = full, fullUpdated
		return plan, true
	}
	held := make(map[string]string, len(expected))
	for key, content := range expected {
		if _, exists := minterCM.Data[key]; exists {
			held[key] = content
		}
	}
	plan.withheld = len(expected) - len(held)
	reduced := minterCM.DeepCopy()
	reducedUpdated := applyMinterPolicies(logger, reduced, held, unreadable)
	if minterConfigMapFits(reduced) {
		plan.object, plan.updated = reduced, reducedUpdated
		return plan, true
	}
	// Even the held policies, rewritten, do not fit (a base template grown
	// past the limit). Prune all the same: every held key keeps the bytes it
	// has, so the plan only removes, and the stored object, which the API
	// server accepted, can only shrink. A revocation never waits on a rewrite.
	plan.rewritesHeld = true
	current := make(map[string]string, len(held))
	for key := range held {
		current[key] = minterCM.Data[key]
	}
	pruned := minterCM.DeepCopy()
	prunedUpdated := applyMinterPolicies(logger, pruned, current, unreadable)
	if minterConfigMapFits(pruned) {
		plan.object, plan.updated = pruned, prunedUpdated
	}
	return plan, true
}

// applyMinterPolicies writes expected (key to policy) into minterCM and
// prunes the operator's keys that are no longer active, unless unreadable
// holds pruning, keeping the managed-keys annotation in step. It reports
// whether anything changed.
func applyMinterPolicies(logger logr.Logger, minterCM *corev1.ConfigMap, expected map[string]string, unreadable []string) bool {
	operatorManagedKeys := parseManagedKeysAnnotation(minterCM.Annotations[AnnotationManagedMinterKeys])
	updated := false

	// Ensure every active repository has its policy entry. The operator claims and owns every
	// <repo>.yaml key for an active repository: if unmanaged (!managed), it adopts the key and
	// overwrites it with rendered policy derived from default.yaml. Hand-editing <repo>.yaml for an
	// active repository is unsupported; when the repository is later unregistered, the key is pruned.
	for key, expectedContent := range expected {
		currentVal, exists := minterCM.Data[key]
		_, managed := operatorManagedKeys[key]
		if !exists || !managed || currentVal != expectedContent {
			minterCM.Data[key] = expectedContent
			operatorManagedKeys[key] = struct{}{}
			updated = true
		}
	}

	// Prune policy entries ONLY for repositories that were previously managed by the operator but are no longer active.
	// An entry this release cannot read may be the repository a tracked policy is for -- a spelling
	// an earlier release accepted, hand-added to the ConfigMap -- and nothing says which. Pruning
	// then would revoke a policy that was working, so the sync only adds until every entry reads.
	if len(unreadable) > 0 {
		logger.Info("keeping every tracked minter policy: some repository entries cannot be read", "entries", unreadable)
	} else {
		for key := range operatorManagedKeys {
			if key == minterBaseTemplateKey {
				continue
			}
			if _, active := expected[key]; !active {
				delete(minterCM.Data, key)
				delete(operatorManagedKeys, key)
				updated = true
			}
		}
	}

	if updated {
		if minterCM.Annotations == nil {
			minterCM.Annotations = make(map[string]string)
		}
		minterCM.Annotations[AnnotationManagedMinterKeys] = serializeManagedKeysAnnotation(operatorManagedKeys)
	}
	return updated
}

func (r *PlatformAgentReconciler) reconcileCredentialProxyPolicyConfigMap(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (string, error) {
	cm := buildCredentialProxyPolicyConfigMap(agent)
	if err := ctrl.SetControllerReference(agent, cm, r.Scheme); err != nil {
		return "", err
	}
	if err := r.applyManaged(ctx, agent, cm); err != nil {
		return "", err
	}
	return getConfigMapHash(cm)
}

func (r *PlatformAgentReconciler) reconcileEventWatcherAlertExcludeConfigMap(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	cm := buildEventWatcherAlertExcludeConfigMap(agent)
	if err := ctrl.SetControllerReference(agent, cm, r.Scheme); err != nil {
		return err
	}
	return r.applyManaged(ctx, agent, cm)
}

func (r *PlatformAgentReconciler) reconcileWorkload(ctx context.Context, agent *agentv1alpha1.PlatformAgent, configHash, fluentBitHash, settingsHash, policyHash string, agentPlugins []*agentv1alpha1.AgentPlugin, otlpEndpoint string, otlpDisabled bool) error {
	imageVolumeSupported, ok := imageVolumeSupportFrom(ctx)
	if !ok {
		imageVolumeSupported = r.imageVolumeSupported(agent)
	}
	r.updatePluginStatuses(ctx, agent, agentPlugins, imageVolumeSupported)

	opts := renderOptions{imageVolumeSupported: imageVolumeSupported, stagerImage: stagerImageRef(), otlpEndpoint: otlpEndpoint, otlpDisabled: otlpDisabled,
		inferenceKeys: inferenceKeyCallersFrom(ctx)}
	held, err := r.heldGitHubOrg(ctx, agent)
	if err != nil {
		return err
	}
	opts.heldGitHubOrg = held
	if !r.agentProfilesUnreadable {
		profiles, err := boundAgentProfiles(ctx, r.Client, agent, r.tiersUnreadable)
		if err != nil {
			return err
		}
		opts.enabledProfiles = enabledAgentProfileNames(agent, profiles)
	} else {
		heldProfiles, err := r.heldEnabledProfiles(ctx, agent)
		if err != nil {
			return err
		}
		opts.enabledProfiles = heldProfiles
	}

	// The replica cap is applied inside the render (resolveDeploymentReplicasAndStrategy);
	// this only says so in the operator log, once per spec generation. The
	// ReplicasLimited condition carries the same fact on the CR.
	if gatewayReplicasCapped(agent.Spec.Deployment) {
		renderedReplicas, _ := resolveDeploymentReplicasAndStrategy(agent.Spec.Deployment)
		capKey := client.ObjectKeyFromObject(agent)
		if logged, ok := r.replicasLimitedLogged.Load(capKey); !ok || logged.(int64) != agent.Generation {
			logf.FromContext(ctx).Info("spec.deployment.availability.replicas is above the supported gateway replica count; rendering the gateway at one replica at most",
				"name", agent.Name, "namespace", agent.Namespace,
				"requestedReplicas", requestedGatewayReplicas(agent.Spec.Deployment),
				"renderedReplicas", renderedReplicas,
				"tracking", "https://github.com/gke-labs/kube-agents/issues/3016")
			r.replicasLimitedLogged.Store(capKey, agent.Generation)
		}
	} else {
		r.replicasLimitedLogged.Delete(client.ObjectKeyFromObject(agent))
	}

	// Note: Switching between Deployment and StatefulSet causes a full delete+recreate of the workload.
	// This will incur downtime and potentially stuck pods if RWO volumes take time to unbind.
	// This is an acceptable tradeoff since switching replicas/storage requires an explicit CRD update,
	// with one exception: the operator upgrade that introduced supportedGatewayReplicas moves a
	// StatefulSet gateway (replicas > 1 over RWO storage) to the Deployment on its first pass.
	// A refused spec.deployment.agentAPIAuth.resources renders the sidecar at the
	// operator's defaults rather than withholding the gateway, so the rest of the
	// Pod keeps flowing and updateStatusReady reports the refusal as Degraded.
	// Computed above the Deployment/StatefulSet fork so both gateway builders
	// receive the stripped CR, not only the Deployment. The webhook, where it is
	// on, has already refused the edit at apply.
	gatewayAgent := agent
	apiAuthRefusal, apiAuthWarnings := agentAPIAuthResourcesRefusal(agent)
	// Logged once per spec generation (as the proxy's warnings are), so a
	// webhook-off install still hears the Autopilot band and limit-without-request
	// notes the validator computes for a valid-but-shaped override.
	apiAuthKey := client.ObjectKeyFromObject(agent)
	if logged, ok := r.agentAPIAuthWarningsLogged.Load(apiAuthKey); !ok || logged.(int64) != agent.Generation {
		for _, warning := range apiAuthWarnings {
			logf.FromContext(ctx).Info("WARNING: "+warning, "name", agent.Name, "namespace", agent.Namespace)
		}
		r.agentAPIAuthWarningsLogged.Store(apiAuthKey, agent.Generation)
	}
	if apiAuthRefusal != "" {
		logf.FromContext(ctx).Info("refusing spec.deployment.agentAPIAuth.resources; the agent-api-auth sidecar is rendered at the sizing profile's row",
			"name", agent.Name, "namespace", agent.Namespace, "refusal", apiAuthRefusal)
		r.recordEvent(agent, corev1.EventTypeWarning, conditionReasonInvalidAgentAPIAuthResources, apiAuthRefusal)
		gatewayAgent = agent.DeepCopy()
		gatewayAgent.Spec.Deployment.AgentAPIAuth = nil
	}

	if useStatefulSet(agent) {
		dep := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: agent.Name + "-gateway", Namespace: agent.Namespace}}
		if err := client.IgnoreNotFound(r.Delete(ctx, dep)); err != nil {
			return fmt.Errorf("failed to cleanup legacy Deployment: %w", err)
		}

		sts := buildStatefulSet(gatewayAgent, configHash, fluentBitHash, settingsHash, policyHash, agentPlugins, opts)
		if err := r.stampSecretEnvHash(ctx, agent, sts, &sts.Spec.Template); err != nil {
			return err
		}
		if err := ctrl.SetControllerReference(agent, sts, r.Scheme); err != nil {
			return err
		}
		return r.applyManaged(ctx, agent, sts)
	}

	sts := &appsv1.StatefulSet{ObjectMeta: metav1.ObjectMeta{Name: agent.Name + "-gateway", Namespace: agent.Namespace}}
	if err := client.IgnoreNotFound(r.Delete(ctx, sts)); err != nil {
		return fmt.Errorf("failed to cleanup legacy StatefulSet: %w", err)
	}

	dep := buildDeployment(gatewayAgent, configHash, fluentBitHash, settingsHash, policyHash, agentPlugins, opts)
	if err := r.stampSecretEnvHash(ctx, agent, dep, &dep.Spec.Template); err != nil {
		return err
	}
	if err := ctrl.SetControllerReference(agent, dep, r.Scheme); err != nil {
		return err
	}
	return r.applyManaged(ctx, agent, dep)
}

// heldGatewayEnvValue returns the literal value of envName on the live
// gateway's platform-agent container. The workload kind the CR selects is read
// first, then the other one, because a storage switch renders the new kind
// while the old one still carries the value. Neither existing holds nothing,
// as on a first install.
func (r *PlatformAgentReconciler) heldGatewayEnvValue(ctx context.Context, agent *agentv1alpha1.PlatformAgent, envName, errSuffix string) (string, error) {
	if r.Client == nil {
		return "", nil
	}
	kinds := []client.Object{&appsv1.Deployment{}, &appsv1.StatefulSet{}}
	if useStatefulSet(agent) {
		kinds[0], kinds[1] = kinds[1], kinds[0]
	}
	key := client.ObjectKey{Namespace: agent.Namespace, Name: agent.Name + gatewayAppSuffix}
	for _, live := range kinds {
		if err := r.Get(ctx, key, live); err != nil {
			if errors.IsNotFound(err) {
				continue
			}
			return "", fmt.Errorf("reading the live gateway's %s to hold it%s: %w", envName, errSuffix, err)
		}
		for _, container := range podTemplateOf(live).Spec.Containers {
			if container.Name != appNamePlatformAgent {
				continue
			}
			for _, env := range container.Env {
				if env.Name == envName && env.ValueFrom == nil {
					return env.Value, nil
				}
			}
		}
		return "", nil
	}
	return "", nil
}

// heldGitHubOrg returns the GITHUB_ORG the live gateway carries, read only
// while the declaration cannot name the organisation: it does not resolve, or
// validation refuses something the organisation is read from. The minter sync
// leaves its policies as they were in that state, and the pod does the same.
// Rendering the variable unset would roll the gateway and switch off the
// agent's cross-organisation guard for as long as the refusal lasts, on an
// upgrade from a release that accepted the spelling now refused.
//
// The hold lasts only as long as each pass re-reads it, so a read that fails
// is returned and the pass retried: rendering the variable unset would apply
// the loss, and every later pass would read it back. The workload kind the CR
// selects is read first, then the other one, because a storage switch renders
// the new kind while the old one still carries the value. Neither existing
// holds nothing, as on a first install.
func (r *PlatformAgentReconciler) heldGitHubOrg(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (string, error) {
	if agent.Spec.Integration == nil || r.Client == nil {
		return "", nil
	}
	resolved, err := agent.Spec.Integration.ResolveGit()
	if err == nil && !resolved.ScopeRefused(agentv1alpha1.GitProviderGitHub) {
		return "", nil
	}
	return r.heldGatewayEnvValue(ctx, agent, "GITHUB_ORG", " while the git declaration is refused")
}

// heldBrokerGitHubOrg returns the GITHUB_ORG the live broker carries, read
// only while the minter policy sync skips (minterPrimaryOrg), as heldGitHubOrg
// does for the gateway. The sync leaves the minter's policies as they were in
// that state, and the broker names owners to the minter as bound to it, so it
// keeps the organization too rather than rolling without it. A read that fails
// is returned and the pass retried; no broker yet holds nothing.
func (r *PlatformAgentReconciler) heldBrokerGitHubOrg(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (string, error) {
	if agent.Spec.Integration == nil || r.Client == nil {
		return "", nil
	}
	if _, skip := minterPrimaryOrg(agent); skip == "" {
		return "", nil
	}
	live := &appsv1.Deployment{}
	if err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: credentialProxyName(agent)}, live); err != nil {
		if errors.IsNotFound(err) {
			return "", nil
		}
		return "", fmt.Errorf("reading the live broker's GITHUB_ORG to hold it while the git declaration is refused: %w", err)
	}
	for _, container := range live.Spec.Template.Spec.Containers {
		if container.Name != credentialProxyContainerName {
			continue
		}
		for _, env := range container.Env {
			if env.Name == "GITHUB_ORG" && env.ValueFrom == nil {
				return env.Value, nil
			}
		}
	}
	return "", nil
}

// heldEnabledProfiles returns the KUBE_AGENTS_ENABLED_PROFILES value the live
// gateway carries when the AgentProfile list cannot be freshly rendered
// (`agentProfilesUnreadable`), so the gateway pod is not rolled and an already
// enabled optional Hermes profile (`tse`) is not archived meanwhile.
func (r *PlatformAgentReconciler) heldEnabledProfiles(ctx context.Context, agent *agentv1alpha1.PlatformAgent) ([]string, error) {
	val, err := r.heldGatewayEnvValue(ctx, agent, enabledProfilesEnvVar, "")
	if err != nil || val == "" {
		return nil, err
	}
	return strings.Split(val, ","), nil
}

// deleteLegacyCredentialIsolationResources removes the workload objects left
// behind by the two-pod layout that shipped in fb99cd1 and was collapsed back
// into a sidecar in 9b2b7e8. Nothing recreates these names, so leaving them
// running would leave a second, unreconciled copy of the agent alive.
//
// The <name>-credential-proxy Deployment and Service used to be on this list.
// They are not legacy any more — they carry the same names again, and
// reconcileCredentialProxy applies them on every pass. Leaving them here
// deleted the object the reconcile had just applied, every pass.
// credentialProxySelector reproduces the pre-#368 labels so those objects are
// adopted rather than orphaned.
//
// It also deliberately does NOT touch the <name>-sandbox-metadata-deny
// NetworkPolicy. That object is a guardrail, not a workload: it denies the
// sandbox egress to the link-local metadata server. Deleting it removed a
// control this controller no longer creates, and the rule this controller keeps
// is that it does not delete, weaken, or stop reconciling a guardrail it did
// not create. A cluster operator who applies that policy by
// hand, or a future release that renders it again, has to be able to rely on
// it surviving a reconcile. A stale NetworkPolicy fails closed; a stale
// Deployment does not, which is why the two are treated differently here.
//
// Leaving it on the list was also a live bug, not only a doctrinal one. The
// operator stopped creating the policy, so nothing in the wild owns it, and a
// hand-applied copy hit the IsControlledBy guard below and failed the whole
// reconcile with "refusing to delete unowned legacy *v1.NetworkPolicy" on
// every pass. This step runs after RBAC, the ConfigMaps, the workload, the
// Service and the NetworkPolicy, so what the failure blocked was
// updateStatusReady: the CR's status silently stopped tracking reality while
// an admin followed the documented deletion path straight onto the error path.
//
// The guard itself no longer fails the reconcile either: an object under one
// of the two names that this PlatformAgent does not control is skipped and
// logged, as the A2A removals skip theirs (#3871). It is not ours to delete,
// and this runs on every reconcile in both modes, so refusing would stop
// everything after it until a person deleted the object.
func (r *PlatformAgentReconciler) deleteLegacyCredentialIsolationResources(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	resources := []client.Object{
		&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: agent.Name + "-sandbox", Namespace: agent.Namespace}},
		&corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: agent.Name + "-sandbox", Namespace: agent.Namespace}},
	}
	for _, resource := range resources {
		if err := r.Get(ctx, client.ObjectKeyFromObject(resource), resource); err != nil {
			if client.IgnoreNotFound(err) != nil {
				return err
			}
			continue
		}
		if !metav1.IsControlledBy(resource, agent) {
			logf.FromContext(ctx).V(1).Info("skipping unowned legacy object under a reserved name",
				"kind", fmt.Sprintf("%T", resource), "namespace", resource.GetNamespace(), "name", resource.GetName())
			continue
		}
		if err := client.IgnoreNotFound(r.Delete(ctx, resource)); err != nil {
			return err
		}
	}
	return nil
}

// reconcileShellSandbox creates or removes the agent's shell sandbox — the pod its
// terminal, file and code-execution tools run in when the ssh backend is on. The
// manifests and the reasoning behind them are in shell_sandbox_manifests.go.
//
// There is no off path. Every agent gets a sandbox, because every command the
// agent runs executes there — see validateShellSandbox for why the CR cannot ask
// for anything else.
//
// The credential proxy is never a container of this StatefulSet, so what the
// sandbox is handed is the broker's Service URL. credentialProxySandboxURL is
// the one place that decides, and credential_proxy_manifests.go carries the
// reasoning.
func (r *PlatformAgentReconciler) reconcileShellSandbox(ctx context.Context, agent *agentv1alpha1.PlatformAgent, settingsHash string) error {
	if _, err := r.ensureKubeProxyTLSSecret(ctx, agent); err != nil {
		return err
	}

	// The resources override is checked here as well as at admission, because
	// the chart installs with the webhook off. Rendered, a request above its
	// limit is refused by the API server as Invalid, which
	// applyShellSandboxStatefulSet reads as an immutable-field change and
	// answers by deleting the running sandbox. Refused, the override is ignored
	// rather than the StatefulSet withheld: it is rendered at the operator's
	// default resources, so the image, the settings hash and the keys keep
	// flowing, and updateStatusReady reports the refusal as Degraded. The
	// warnings are logged once per spec generation, with the same in-memory
	// gate reconcileCredentialProxy uses and for the reasons given there.
	refusal, warnings := shellSandboxResourcesRefusal(agent)
	key := client.ObjectKeyFromObject(agent)
	if logged, ok := r.shellSandboxWarningsLogged.Load(key); !ok || logged.(int64) != agent.Generation {
		for _, warning := range warnings {
			logf.FromContext(ctx).Info("WARNING: "+warning, "name", agent.Name, "namespace", agent.Namespace)
		}
		r.shellSandboxWarningsLogged.Store(key, agent.Generation)
	}
	rendered := agent
	if refusal != "" {
		logf.FromContext(ctx).Info("refusing spec.harness.experimental.shellSandbox.resources; the shell sandbox is rendered at the sizing profile's row",
			"name", agent.Name, "namespace", agent.Namespace, "refusal", refusal)
		r.recordEvent(agent, corev1.EventTypeWarning, conditionReasonInvalidShellSandboxResources, refusal)
		rendered = agent.DeepCopy()
		rendered.Spec.Harness.Experimental.ShellSandbox.Resources = nil
	}
	sts := buildShellSandboxStatefulSet(rendered, shellSandboxAuthorizedKeysSecretName(agent), credentialProxySandboxURL(agent), settingsHash)
	objs := []client.Object{
		buildShellSandboxServiceAccount(agent),
		buildShellSandboxService(agent),
		sts,
		buildShellSandboxNetworkPolicy(agent, r.shellSandboxDNSClusterIPs(ctx, agent)),
	}
	for _, obj := range objs {
		if err := ctrl.SetControllerReference(agent, obj, r.Scheme); err != nil {
			return fmt.Errorf("failed to set controller reference on shell sandbox %T %s/%s: %w", obj, obj.GetNamespace(), obj.GetName(), err)
		}
		apply := r.applyManaged
		if obj == sts {
			apply = r.applyShellSandboxStatefulSet
		}
		if err := apply(ctx, agent, obj); err != nil {
			return fmt.Errorf("failed to apply shell sandbox %T %s/%s: %w", obj, obj.GetNamespace(), obj.GetName(), err)
		}
	}
	return nil
}

// shellSandboxDNSClusterIPs is the resolved cluster DNS VIP list for the sandbox
// policy's DNS rule.
//
// Always ungated, unlike agentEgressDNSClusterIPs, which reads the profile first.
// The sandbox policy renders on every reconcile — spec.networkPolicy.enabled
// withholds the gateway policy and nothing else — so a profile that returned early
// because that flag is false would hand this rule an empty list and pin it to the
// fallback VIP, silently discarding the documented dnsClusterIPs override on the
// one policy that is still enforcing. The flag gates the gateway policy, not DNS
// resolution.
//
// The nil check below is not shared with agentEgressDNSClusterIPs: that one reaches
// its copy only on a path where spec.networkPolicy is provably set, while this runs
// on every reconcile, including the common CR that omits the block entirely.
func (r *PlatformAgentReconciler) shellSandboxDNSClusterIPs(ctx context.Context, agent *agentv1alpha1.PlatformAgent) []string {
	return r.ungatedDNSClusterIPs(ctx, agent)
}

// ungatedDNSClusterIPs runs the DNS resolution ladder with
// spec.networkPolicy.enabled lifted, for the policies that render whatever
// that flag says. Shared by the sandbox policy and the A2A session fence:
// both are policies the flag does not withhold, so both need the documented
// dnsClusterIPs override to survive it, and one copy of that rule is one
// place to correct it.
func (r *PlatformAgentReconciler) ungatedDNSClusterIPs(ctx context.Context, agent *agentv1alpha1.PlatformAgent) []string {
	if agent.Spec.NetworkPolicy == nil || agent.Spec.NetworkPolicy.Enabled == nil {
		return r.resolveNetpolProfile(ctx, agent).DNSClusterIPs
	}
	ungated := agent.DeepCopy()
	ungated.Spec.NetworkPolicy.Enabled = nil
	return r.resolveNetpolProfile(ctx, ungated).DNSClusterIPs
}

// growShellSandboxDataClaim widens the sandbox's data claim to ResolveDataStorageSize:
// the agent's claim without the per-profile budget, which covers session stores
// the mirror does not copy.
//
// A StatefulSet's volumeClaimTemplate sizes only the claims it creates, so an
// install from before the current ResolveDataStorageSize keeps the size it was
// given however the template changes — and that claim is the destination
// sandbox_mirror.py copies the agent's working directories into. The mirror
// already refuses to fill the volume it is given, so a claim this could not
// grow means a bounded migration, not a broken one. reconcilePVC calls it
// before the agent's own claim grows and before the StatefulSet is applied,
// because the template can no longer resize a claim that already exists.
func (r *PlatformAgentReconciler) growShellSandboxDataClaim(ctx context.Context, agent *agentv1alpha1.PlatformAgent) {
	// The StatefulSet's template creates this claim, so no controller reference
	// points at it; nothing else makes a claim of this name.
	key := client.ObjectKey{Name: shellSandboxDataClaimName(agent), Namespace: agent.Namespace}
	r.noteDataClaimGrowth(key, r.growDataClaim(ctx, key, ResolveDataStorageSize(agent), nil))
}

// dataClaimGrowth is what growDataClaim found for one claim.
type dataClaimGrowth struct {
	claim      string
	have, want resource.Quantity
	// unowned is true for a claim the owner passed to growDataClaim does not
	// control, which growDataClaim leaves at its size.
	unowned bool
	// cannotExpand is "" unless the claim is below want and its StorageClass
	// cannot expand it. Then it is the sentence that says why.
	cannotExpand string
}

// message is this claim's part of the DataVolumeNotExpanded message, or ""
// when nothing blocks the claim.
func (g dataClaimGrowth) message() string {
	if g.cannotExpand == "" {
		return ""
	}
	return fmt.Sprintf(dataVolumeExpansionMessageFormat, g.claim, g.have.String(), g.want.String(), g.cannotExpand)
}

// noteDataClaimGrowth records what growDataClaim found for the claim at key,
// for the status writers. A nil growth is a claim that could not be read, and
// the previous record stays.
func (r *PlatformAgentReconciler) noteDataClaimGrowth(key client.ObjectKey, growth *dataClaimGrowth) {
	if growth == nil {
		return
	}
	r.dataVolumeExpansion.Store(key, growth.message())
}

// dataVolumeExpansionMessage is the DataVolumeNotExpanded message for the
// agent's two data claims, agent claim first, or "" when neither is blocked.
// known is false until this process has read both claims; the status writers
// then leave the condition as it stands, because a claim not yet read can be
// the one the condition names.
func (r *PlatformAgentReconciler) dataVolumeExpansionMessage(agent *agentv1alpha1.PlatformAgent) (msg string, known bool) {
	var parts []string
	for _, key := range dataClaimKeys(agent) {
		recorded, ok := r.dataVolumeExpansion.Load(key)
		if !ok {
			return "", false
		}
		if part := recorded.(string); part != "" {
			parts = append(parts, part)
		}
	}
	return strings.Join(parts, dataVolumeExpansionMsgSeparator), true
}

// forgetDataVolumeExpansion drops the CR's claim records when the CR goes away.
func (r *PlatformAgentReconciler) forgetDataVolumeExpansion(agent *agentv1alpha1.PlatformAgent) {
	for _, key := range dataClaimKeys(agent) {
		r.dataVolumeExpansion.Delete(key)
		r.dataVolumeUndersizedWarned.Delete(key)
	}
}

// warnUndersizedDataClaim writes one DataVolumeUndersized Warning Event when
// the agent's data claim is below the size it should have and will not grow,
// and again only when what it says changes. A nil growth (the claim could not
// be read) leaves the record alone; a claim that is not undersized, or that
// growDataClaim patched, clears it, so a later shortfall is warned about anew.
func (r *PlatformAgentReconciler) warnUndersizedDataClaim(agent *agentv1alpha1.PlatformAgent, key client.ObjectKey, growth *dataClaimGrowth) {
	if growth == nil {
		return
	}
	var why string
	switch {
	case growth.have.IsZero() || growth.have.Cmp(growth.want) >= 0:
	case growth.unowned:
		why = dataVolumeUnownedSentence
	case growth.cannotExpand != "":
		why = dataVolumeCannotGrowSentence
	}
	if why == "" {
		r.dataVolumeUndersizedWarned.Delete(key)
		return
	}
	msg := fmt.Sprintf(dataVolumeUndersizedFormat, growth.claim, growth.have.String(), growth.want.String(), why)
	if previous, ok := r.dataVolumeUndersizedWarned.Load(key); ok && previous.(string) == msg {
		return
	}
	r.dataVolumeUndersizedWarned.Store(key, msg)
	r.recordEvent(agent, corev1.EventTypeWarning, dataVolumeUndersizedReason, msg)
}

// dataClaimKeys are the two data claims: the agent's own, which
// ResolveAgentDataStorageSize sizes, and the sandbox's, which
// ResolveDataStorageSize sizes.
func dataClaimKeys(agent *agentv1alpha1.PlatformAgent) []client.ObjectKey {
	return []client.ObjectKey{
		client.ObjectKeyFromObject(buildPVC(agent)),
		{Name: shellSandboxDataClaimName(agent), Namespace: agent.Namespace},
	}
}

// dataVolumeExpansionConditionCurrent reports whether the DataVolumeNotExpanded
// condition already says msg, where "" means the condition is to be absent. An
// unknown state counts as current, because the writer leaves it alone.
func dataVolumeExpansionConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string, known bool) bool {
	if !known {
		return true
	}
	existing := meta.FindStatusCondition(agent.Status.Conditions, dataVolumeExpansionConditionType)
	if msg == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == dataVolumeExpansionBlockedReason && existing.Message == msg
}

// setDataVolumeExpansionCondition writes the DataVolumeNotExpanded condition,
// removes it when msg is "", and leaves it alone when the state is unknown.
// The caller does the API write.
func setDataVolumeExpansionCondition(agent *agentv1alpha1.PlatformAgent, msg string, known bool, now metav1.Time) {
	if !known {
		return
	}
	if msg == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, dataVolumeExpansionConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               dataVolumeExpansionConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             dataVolumeExpansionBlockedReason,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

// dataClaimCannotExpand reads the claim's StorageClass and returns the
// sentence that says why the claim cannot expand, or "" when it can. A claim
// with no class name cannot expand, and neither can one whose class is gone:
// the API server's resize admission refuses both. The read goes around the
// cache, because the role grants get on storageclasses and nothing more, and
// a cached read would start an informer that cannot list. When the read fails
// for another reason (an image ahead of its ClusterRole, say), this returns ""
// with read false, and the patch is the test, as it was before the class was
// read.
func (r *PlatformAgentReconciler) dataClaimCannotExpand(ctx context.Context, pvc *corev1.PersistentVolumeClaim) (reason string, read bool) {
	className := ptr.Deref(pvc.Spec.StorageClassName, "")
	if className == "" {
		return dataVolumeNoStorageClassReason, true
	}
	reader := client.Reader(r.Client)
	if r.APIReader != nil {
		reader = r.APIReader
	}
	class := &storagev1.StorageClass{}
	if err := reader.Get(ctx, client.ObjectKey{Name: className}, class); err != nil {
		if errors.IsNotFound(err) {
			return fmt.Sprintf(dataVolumeStorageClassGoneFmt, className), true
		}
		logf.FromContext(ctx).Info("could not read the data claim's StorageClass; the patch decides whether it can grow",
			"claim", pvc.Name, "storageClass", className, "reason", err.Error())
		return "", false
	}
	if !ptr.Deref(class.AllowVolumeExpansion, false) {
		return fmt.Sprintf(dataVolumeStorageClassFixedFmt, className), true
	}
	return "", true
}

// growDataClaim widens an existing claim to `want`. A claim that is absent is
// a first install, where whatever creates it sizes it; a claim at or above
// `want` is left alone, so a size an administrator raised by hand is never
// undone. With a non-nil owner, a claim the owner does not control is left
// alone too: reconcilePersistentVolumeClaim adopts a claim of the right name
// whoever made it, and one an administrator made by hand, smaller on purpose,
// stays theirs to size. Expansion is online; the volume stays mounted and its
// pod keeps running.
//
// Best-effort, and never an error of the reconcile. A StorageClass without
// allowVolumeExpansion is how an administrator configured the cluster, and
// failing the reconcile over it would take the whole agent down to fix a volume
// that is merely smaller than we would like. Before the patch it reads the
// claim's StorageClass, and when the class cannot expand the claim it skips the
// patch and returns the reason, which the DataVolumeNotExpanded condition
// carries. Every other refusal is logged. The result is nil when the claim
// could not be read, or when neither the class read nor the patch said whether
// the claim can grow; the previous record then stands.
func (r *PlatformAgentReconciler) growDataClaim(ctx context.Context, key client.ObjectKey, want resource.Quantity, owner metav1.Object) *dataClaimGrowth {
	log := logf.FromContext(ctx)
	growth := &dataClaimGrowth{claim: key.Name, want: want}

	pvc := &corev1.PersistentVolumeClaim{}
	if err := r.Get(ctx, key, pvc); err != nil {
		if client.IgnoreNotFound(err) != nil {
			log.Error(err, "could not read the data claim", "claim", key.Name)
			return nil
		}
		return growth
	}
	have := pvc.Spec.Resources.Requests[corev1.ResourceStorage]
	growth.have = have
	if owner != nil && !metav1.IsControlledBy(pvc, owner) {
		log.Info("the data claim is not the operator's; leaving its size alone", "claim", key.Name)
		growth.unowned = true
		return growth
	}

	if have.Cmp(want) >= 0 {
		// The spec asks for enough. Whether the volume has it is a different
		// question: the API server admits a resize on the StorageClass alone, and
		// a failure after that (the project's disk quota, say) leaves the spec at
		// the new size and status.capacity at the old one, with the reason on the
		// claim's events rather than on any error this function would see.
		if capacity, ok := pvc.Status.Capacity[corev1.ResourceStorage]; ok && capacity.Cmp(want) < 0 {
			log.Info("the data claim's resize has not landed; the claim's events and status.capacity say why",
				"claim", key.Name, "spec", have.String(), "capacity", capacity.String())
		}
		return growth
	}

	cannotExpand, classRead := r.dataClaimCannotExpand(ctx, pvc)
	if growth.cannotExpand = cannotExpand; growth.cannotExpand != "" {
		log.Info("the data claim's StorageClass cannot expand it; the DataVolumeNotExpanded condition says so",
			"claim", key.Name, "have", have.String(), "want", want.String(), "reason", growth.cannotExpand)
		return growth
	}

	patched := pvc.DeepCopy()
	patched.Spec.Resources.Requests[corev1.ResourceStorage] = want
	if err := r.Patch(ctx, patched, client.MergeFrom(pvc)); err != nil {
		// An admission refusal repeats identically on every reconcile until
		// someone changes the cluster: a namespace quota (Forbidden), a class
		// this process could not read that refuses expansion (Forbidden), or a
		// claim not yet bound (Invalid), which binds and then takes the next
		// pass. State, not an error of ours; Info with the API's reason, so the
		// line that recurs every quarter hour is not an Error with a stack trace.
		if errors.IsForbidden(err) || errors.IsInvalid(err) {
			log.Info("the API server refused the data claim's growth; the StorageClass, a namespace storage quota, or a claim not yet bound decides this",
				"claim", key.Name, "have", have.String(), "want", want.String(), "reason", err.Error())
		} else {
			log.Error(err, "could not grow the data claim",
				"claim", key.Name, "have", have.String(), "want", want.String())
		}
		// With the class unread, a refusal does not say whether the class can
		// expand the claim, so the previous record stands.
		if !classRead {
			return nil
		}
		return growth
	}
	// Acceptance, not growth: the resize itself is the CSI driver's, and it lands
	// when status.capacity follows the spec.
	log.Info("requested growth of the data claim", "claim", key.Name, "from", have.String(), "to", want.String())
	return growth
}

// applyShellSandboxStatefulSet applies the StatefulSet, recreating it when the
// API server refuses the update.
//
// Only replicas, ordinals, template, updateStrategy,
// persistentVolumeClaimRetentionPolicy and minReadySeconds are mutable on a
// StatefulSet. Any change to volumeClaimTemplates therefore comes back 422
// Invalid, which without this would error-loop the reconcile on every install
// that already has a sandbox — and take the rest of the agent's reconcile with
// it. Deleting with Orphan propagation leaves the pod and its claims running and
// the replacement adopts the pod by selector, so the shell stays up across the
// swap and the sandbox's disk is never at risk. awaitStatefulSetGone is what
// makes the re-apply a creation rather than another update of the object that
// is on its way out.
func (r *PlatformAgentReconciler) applyShellSandboxStatefulSet(ctx context.Context, agent *agentv1alpha1.PlatformAgent, obj client.Object) error {
	err := r.applyManaged(ctx, agent, obj)
	if !errors.IsInvalid(err) {
		return err
	}

	log := logf.FromContext(ctx)
	log.Info("the sandbox StatefulSet needs an immutable field changed; recreating it with the pod left running",
		"statefulset", obj.GetName(), "reason", err.Error())

	orphan := metav1.DeletePropagationOrphan
	existing := &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{Name: obj.GetName(), Namespace: obj.GetNamespace()},
	}
	if delErr := r.Delete(ctx, existing, &client.DeleteOptions{PropagationPolicy: &orphan}); client.IgnoreNotFound(delErr) != nil {
		return fmt.Errorf("failed to delete the sandbox StatefulSet for recreation: %w", delErr)
	}
	if err := r.awaitStatefulSetGone(ctx, client.ObjectKeyFromObject(obj)); err != nil {
		return err
	}
	return r.applyManaged(ctx, agent, obj)
}

// awaitStatefulSetGone blocks until a deleted StatefulSet has left the API
// server, or the budget above runs out.
//
// Delete returns once the object is marked, not once it is gone: orphan
// propagation puts the `orphan` finalizer on it and the garbage collector
// clears the ownerReferences off the pod and the claims before removing that
// finalizer. Applying the replacement inside that window addresses the object
// that is still terminating, so it is validated against the immutable fields
// the recreation exists to change and comes back Invalid a second time — and on
// the runs where it does not, the collector deletes what the apply just wrote
// and the agent has no sandbox until some later reconcile happens to find the
// name free.
//
// Running out of budget is not a failure of the recreation, only of doing it in
// this pass: the error requeues, the delete has already been accepted, and the
// next reconcile finds the name free and applies. Say that in the message, so
// the log line does not read as an agent stuck without a shell.
func (r *PlatformAgentReconciler) awaitStatefulSetGone(ctx context.Context, key client.ObjectKey) error {
	deadline := time.Now().Add(shellSandboxDeleteTimeout)
	for {
		err := r.Get(ctx, key, &appsv1.StatefulSet{})
		if errors.IsNotFound(err) {
			return nil
		}
		if err != nil {
			return fmt.Errorf("failed to read the sandbox StatefulSet %s/%s while waiting for its deletion: %w", key.Namespace, key.Name, err)
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("the sandbox StatefulSet %s/%s is still terminating %s after it was deleted for recreation; retrying on the next reconcile", key.Namespace, key.Name, shellSandboxDeleteTimeout)
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(shellSandboxDeletePollInterval):
		}
	}
}

// reconcileCredentialProxy creates the broker's own pod: the Deployment that runs
// it, the Service its callers reach it through, and the NetworkPolicy that
// narrows who may connect.
//
// One placement, so there is nothing to swing. The gateway's chat relay clients
// and the sandbox's wrapped CLIs both dial the Service, and neither has any
// business knowing where the relays run. credential_proxy_manifests.go carries
// the reasoning for why the pod is its own.
//
// profileRead is the pass's one reading of the profile role's configuration
// (credentialProxyProfileConfigFor), which kube-proxy's gate rendered from too.
// A failed reading is returned here, before the broker's Deployment renders.
func (r *PlatformAgentReconciler) reconcileCredentialProxy(ctx context.Context, agent *agentv1alpha1.PlatformAgent, policyHash string, agentPlugins []*agentv1alpha1.AgentPlugin, owned brokerCallerOwnership, profileRead credentialProxyProfileRead) (time.Duration, error) {
	// A pinned-bases document no ConfigMap can hold is refused before this
	// step writes any of its objects, so the running broker keeps the bases
	// it started on (credential_proxy_pinned_bases.go). The steps of the
	// pass before this one have run by then.
	pinnedBasesDocument := pinnedBasesJSON(agent)
	if msg := pinnedBasesOverLimit(agent, pinnedBasesDocument); msg != "" {
		r.recordEvent(agent, corev1.EventTypeWarning, reasonPinnedBasesOverLimit, msg)
		return 0, goerrors.New(msg)
	}
	// The control Secret, for standby's handoff where the operator can reach the
	// broker, and whenever the tier-identity switch is set: the broker then
	// mounts it (credentialProxyControlMounted), and the operator reads its
	// tier-identity results behind it.
	if credentialProxyControlSecretWanted(agent, r.canControlBroker()) {
		if err := r.ensureCredentialProxyControlSecret(ctx, agent); err != nil {
			return 0, fmt.Errorf("failed to ensure credential proxy control Secret: %w", err)
		}
	}
	var objs []client.Object
	// The pinned bases go first: the Deployment below mounts them, and its
	// pods must start on the list its template's hash was taken from.
	if pinnedBasesDocument != "" {
		objs = append(objs, buildPinnedBasesConfigMap(agent, pinnedBasesDocument))
	}
	objs = append(objs, buildCredentialProxyService(agent))
	// The resources override is checked here as well as at admission, because
	// the chart installs with the webhook off. Rendered, an override under the
	// floor runs the broker with its budget off, and a request above its limit
	// is refused by the API server as Invalid, which
	// applyCredentialProxyDeployment reads as an immutable-field change and
	// answers by deleting the running proxy. Refused, the override is ignored
	// rather than the Deployment withheld: the Deployment is rendered at the
	// operator's default resources, so the image, the policy hash that rolls
	// the pod for a pool-mapping change, the Secret env hash and the caller and
	// egress env keep flowing, and updateStatusReady reports the refusal as
	// Degraded.
	refusal, warnings := credentialProxyResourcesRefusal(agent)
	// The warnings are logged once per spec generation: every pass that follows
	// reads the same spec and would repeat them indefinitely, with no way to
	// acknowledge one, and the webhook, where it is on, has already said each
	// once at apply. The gate is held in memory, keyed on the generation this
	// step last logged, rather than on status.observedGeneration: the
	// forbidden-mount, shell-sandbox and RuntimeClass refusals run before this
	// step and record the generation as observed, so a generation that first
	// went Degraded there would reach this step already observed and never log.
	// The residue is that an operator restart logs each CR's warnings once more.
	key := client.ObjectKeyFromObject(agent)
	if logged, ok := r.credentialProxyWarningsLogged.Load(key); !ok || logged.(int64) != agent.Generation {
		for _, warning := range warnings {
			logf.FromContext(ctx).Info("WARNING: "+warning, "name", agent.Name, "namespace", agent.Namespace)
		}
		r.credentialProxyWarningsLogged.Store(key, agent.Generation)
	}
	rendered := agent
	if refusal != "" {
		logf.FromContext(ctx).Info("refusing spec.deployment.credentialProxy.resources; the credential-proxy Deployment is rendered at the sizing profile's row",
			"name", agent.Name, "namespace", agent.Namespace, "refusal", refusal)
		r.recordEvent(agent, corev1.EventTypeWarning, conditionReasonInvalidCredentialProxyResources, refusal)
		rendered = agent.DeepCopy()
		rendered.Spec.Deployment.CredentialProxy = nil
	}
	// This pod, not the gateway, is where the Slack and Teams tokens and the
	// model-provider keys are read out of a Secret as environment, so it needs
	// the same digest — see platformagent_secret_hash.go. Stamping only the
	// gateway would have left the credentials most likely to be rotated
	// reaching a container that never restarts. (On a Slack-armed next install
	// the Slack pair is read by the A2A gateway instead, which reconcileA2A
	// stamps.)
	if profileRead.err != nil {
		return 0, profileRead.err
	}
	profiles := profileRead.config
	heldOrg, err := r.heldBrokerGitHubOrg(ctx, agent)
	if err != nil {
		return 0, err
	}
	profiles.HeldGitHubOrg = heldOrg
	profiles.PinnedBases = &pinnedBasesDocument
	autopilot, recorded, err := r.credentialProxyAutopilot(ctx, agent)
	if err != nil {
		return 0, err
	}
	proxy := buildCredentialProxyDeploymentForPlugins(rendered, policyHash, agentPlugins, owned, profiles, autopilot)
	// The annotation records a cluster type, so only a definite answer, or the
	// annotation it carries forward, writes one; a guess from the requests is
	// rendered but not recorded, or the next failed check would read it back
	// as fact.
	if !recorded {
		delete(proxy.Annotations, credentialProxyClusterTypeAnnotation)
	}
	if !r.canControlBroker() {
		disableCredentialProxyStandby(proxy)
	} else if credentialProxyActiveStandby(agent) {
		hasLegacy, err := r.hasLegacyCredentialProxyPod(ctx, agent)
		if err != nil {
			return 0, err
		}
		if hasLegacy {
			// Keep Recreate (with standby env on template) until pre-standby pods
			// are gone so the old ReplicaSet scales to 0 instead of recreating an active peer.
			keepCredentialProxyStrategyRecreate(proxy)
		}
	}
	if err := r.stampSecretEnvHash(ctx, agent, proxy, &proxy.Spec.Template); err != nil {
		return 0, err
	}
	stampCredentialProxyTemplateHash(&proxy.Spec.Template)
	objs = append(objs, proxy)
	// The exec tier is derived from this render, copied before the apply: the
	// apply decodes the server's merged object into proxy, which carries
	// fields other managers set on the broker, such as a rollout restart's
	// annotation, and the tier would take them as its own.
	execBase := proxy.DeepCopy()
	// The budget after the Deployment whose pods it selects, as the callout's
	// and the verifier's are.
	objs = append(objs, buildCredentialProxyPDB(agent))
	objs = append(objs, withCredentialProxyProfilePeer(credentialProxyNetworkPolicyWithOperatorPeer(agent, r.OperatorNamespace), agent, profiles))
	for _, obj := range objs {
		if err := ctrl.SetControllerReference(agent, obj, r.Scheme); err != nil {
			return 0, fmt.Errorf("failed to set controller reference on credential proxy %T %s/%s: %w", obj, obj.GetNamespace(), obj.GetName(), err)
		}
		apply := r.applyManaged
		if _, isDeployment := obj.(*appsv1.Deployment); isDeployment {
			apply = r.applyCredentialProxyDeployment
		}
		// A hand-set minAvailable on the budget would make every apply merge
		// to both fields and be refused, failing this step and the
		// NetworkPolicy after it on every pass; the clear is the callout's.
		if pdb, isPDB := obj.(*policyv1.PodDisruptionBudget); isPDB {
			if err := r.clearForeignPDBBudgetField(ctx, pdb); err != nil {
				return 0, err
			}
		}
		if err := apply(ctx, agent, obj); err != nil {
			return 0, fmt.Errorf("failed to apply credential proxy %T %s/%s: %w", obj, obj.GetNamespace(), obj.GetName(), err)
		}
	}
	handoffRequeue, err := r.reconcileCredentialProxyHandoff(ctx, agent, proxy)
	if err != nil {
		return 0, err
	}
	if err := r.reconcileCredentialProxyExecTier(ctx, agent, execBase, profiles); err != nil {
		return 0, err
	}
	// With no base pinned neither Deployment applied above mounts the
	// pinned-bases ConfigMap any more (the exec tier's is a copy of the
	// broker's), and the one an earlier pass wrote goes, last.
	if pinnedBasesDocument == "" {
		stale := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: pinnedBasesConfigMapName(agent), Namespace: agent.Namespace}}
		if err := r.deleteA2AObjectIfOwned(ctx, agent, stale, r.Client, nil); err != nil {
			return 0, fmt.Errorf("failed to delete the pinned-bases ConfigMap %s/%s: %w", stale.Namespace, stale.Name, err)
		}
	}
	return handoffRequeue, nil
}

// applyCredentialProxyDeployment applies the broker's Deployment, recreating it
// when the API server refuses the update.
//
// spec.selector is immutable on a Deployment, and this Deployment's selector
// changed. An install that ran the broker in its own pod before this PR — the
// old splitCredentialBrokerPod field — matched on `app` alone; the selector now
// also carries kubeagents.x-k8s.io/component=credential-proxy. Without this the
// apply comes back 422 Invalid on every reconcile, forever, and takes the rest
// of the agent's reconcile with it: the Service has already been applied by
// then, so its endpoints are empty, every credentialed command fails, and the CR
// still reads Ready because the status update is never reached.
//
// Foreground propagation rather than the Orphan the StatefulSet uses. Orphaning
// works there because the replacement adopts the running pod by selector; here
// the selector is the thing that changed and the new labels are not a superset,
// so nothing would ever adopt the old pod. It would sit in the namespace
// unowned, unreferenced by the Service, and still mounting the broker's
// credentials. Deleting it costs the outage that the label change makes
// unavoidable, and the outage is bounded by one pod start.
func (r *PlatformAgentReconciler) applyCredentialProxyDeployment(ctx context.Context, agent *agentv1alpha1.PlatformAgent, obj client.Object) error {
	err := r.applyManaged(ctx, agent, obj)
	if !errors.IsInvalid(err) {
		return err
	}

	log := logf.FromContext(ctx)
	log.Info("the credential broker Deployment needs an immutable field changed; recreating it",
		"deployment", obj.GetName(), "reason", err.Error())

	foreground := metav1.DeletePropagationForeground
	existing := &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: obj.GetName(), Namespace: obj.GetNamespace()},
	}
	if delErr := r.Delete(ctx, existing, &client.DeleteOptions{PropagationPolicy: &foreground}); client.IgnoreNotFound(delErr) != nil {
		return fmt.Errorf("failed to delete the credential broker Deployment for recreation: %w", delErr)
	}
	if err := r.awaitCredentialProxyDeploymentGone(ctx, client.ObjectKeyFromObject(obj)); err != nil {
		return err
	}
	return r.applyManaged(ctx, agent, obj)
}

// awaitCredentialProxyDeploymentGone blocks until the deleted Deployment has left
// the API server, or the budget runs out.
//
// Same reason as awaitStatefulSetGone: Delete returns once the object is marked,
// and an apply issued inside that window addresses the object that is still
// terminating, so it is validated against the immutable field the recreation
// exists to change and comes back Invalid a second time. Running out of budget
// requeues — the delete has been accepted, and the next reconcile finds the name
// free.
func (r *PlatformAgentReconciler) awaitCredentialProxyDeploymentGone(ctx context.Context, key client.ObjectKey) error {
	deadline := time.Now().Add(credentialProxyDeleteTimeout)
	for {
		err := r.Get(ctx, key, &appsv1.Deployment{})
		if errors.IsNotFound(err) {
			return nil
		}
		if err != nil {
			return fmt.Errorf("failed to read the credential broker Deployment %s/%s while waiting for its deletion: %w", key.Namespace, key.Name, err)
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("the credential broker Deployment %s/%s is still terminating %s after it was deleted for recreation; retrying on the next reconcile", key.Namespace, key.Name, credentialProxyDeleteTimeout)
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(shellSandboxDeletePollInterval):
		}
	}
}

// reconcileCredentialBrokerTokenReviewRBAC applies, or removes, the one verb the
// broker needs to authenticate the callers it can no longer take on trust.
//
// Unconditional, because the broker is always off the agent's Pod: it stops
// treating loopback as the control and reviews every bearer token it is handed.
// This shipped once gated on a field an install could leave unset, and an
// install that left it unset got a runtime asking the API server a question it
// had no permission to ask. The TokenReview came back 403, which the
// authenticator correctly treats as a rejection rather than an allow, and every
// credentialed command in the sandbox failed with a 401 about the caller
// instead of a message about the missing rule.
func (r *PlatformAgentReconciler) reconcileCredentialBrokerTokenReviewRBAC(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	tokenReviewName := fmt.Sprintf("kubeagents:tokenreview:%s:%s", agent.Namespace, agent.Name)

	// One verb on one virtual resource, which grants no read access to anything.
	role := buildCredentialBrokerTokenReviewRole(agent)
	if err := r.applyManaged(ctx, agent, role); err != nil {
		return fmt.Errorf("failed to reconcile credential broker TokenReview ClusterRole: %w", err)
	}
	binding := buildClusterRoleBinding(agent, tokenReviewName, role.Name)
	if err := r.applyManaged(ctx, agent, binding); err != nil {
		return fmt.Errorf("failed to reconcile credential broker TokenReview ClusterRoleBinding: %w", err)
	}
	return nil
}

// deleteIfManaged removes a cluster-scoped object this controller created.
// Cluster-scoped objects cannot carry an owner reference to a namespaced agent,
// so the managed-by label is the only evidence of provenance there is.
func (r *PlatformAgentReconciler) deleteIfManaged(ctx context.Context, object client.Object) error {
	if err := r.Get(ctx, client.ObjectKeyFromObject(object), object); err != nil {
		return client.IgnoreNotFound(err)
	}
	if object.GetLabels()[labelManagedBy] != fieldOwner {
		return fmt.Errorf("refusing to delete unmanaged %T %s", object, object.GetName())
	}
	return client.IgnoreNotFound(r.Delete(ctx, object))
}

// reasonEgressAllowlistRefused refuses the contents of an egress policy: the
// policy is fine and still gets rendered, minus the destinations that were
// refused.
const reasonEgressAllowlistRefused = "EgressAllowlistRefused"

// validateEgressPolicy returns a Degraded reason and message when
// spec.security.egressPolicy asks for something the operator cannot honestly
// render, or "" when it can.
//
// One case: an operator-supplied destination the policy refuses to render. The
// builder drops those rather than narrowing them, and a silently dropped rule
// is its own failure — an operator who added a rule to restore GitHub would get
// a Ready agent, an unreachable github.com, and nothing in kubectl describe to
// connect the two. So the refusal is surfaced here rather than left in a log
// line the operator has no reason to read.
//
// There used to be a second, and it is worth knowing why it is gone: the policy
// denies the agent Pod the link-local metadata server, a NetworkPolicy selects
// Pods rather than containers, and a broker sharing the Pod would have lost the
// metadata server with it. The broker is now always in a Pod of its own, so the
// combination the refusal named cannot be expressed.
func validateEgressPolicy(agent *agentv1alpha1.PlatformAgent) (string, string) {
	return validateEgressAllowlist(agent)
}
func validateEgressAllowlist(agent *agentv1alpha1.PlatformAgent) (string, string) {
	if !agentEgressPolicyEnabled(agent) {
		return "", ""
	}
	if refusals := egressAllowlistRefusals(agent); len(refusals) > 0 {
		return reasonEgressAllowlistRefused, "spec.security.egressAllowlist names destinations the operator " +
			"will not render, so the agent is not being reconciled rather than being given a policy that " +
			"quietly omits them: " + strings.Join(refusals, "; ") +
			". Note that an ipBlock \"except\" clause does not rescue a range containing a metadata " +
			"address — NAT rewrites the destination before the policy is evaluated " +
			"(kubernetes/kubernetes#68078). Split the range around it instead."
	}
	return "", ""
}

// reconcileAgentNetworkGuardrails keeps the agent Pod's NetworkPolicies
// maintained on a reconcile that is about to bail out over its egress spec.
//
// A refusal withholds the workload. It must not also withhold a guardrail,
// because a guardrail that stops being reconciled is a guardrail an operator
// can delete permanently — and deleting every policy that selects the agent
// Pod does not leave it restricted, it leaves NetworkPolicy permitting all
// egress. That the CR reads Degraded at the time makes it worse rather than
// better: the status names one bad CIDR while the Pod's egress is wide open.
//
// All of the policies are reconciled whatever the refusal was (steps 9b, 9c, 10,
// 11e).
// <name>-gateway-netpol is the Pod's baseline, it predates spec.security.egressPolicy,
// and no refusal is an objection to it; <name>-sandbox-metadata-deny is the refused policy
// itself, and the builder has already dropped the offending destination, so
// what is left to render is a good policy minus one rule. Under spec.mode: next
// the A2A fences join them, for the reason reconcileA2ANetworkFences states: they
// are applied from reconcileA2A, which every path here returns before reaching,
// and the session fence is the whole of what confines a session pod. litellm-policy
// rides along too, after the agent's own: it selects a different Pod, so a failure
// on its side (a transient Get on Deployment/litellm, say) must not cost the
// agent's guardrails a requeue cycle. Every step runs even when an earlier one
// fails, and the errors are joined so none of them is hidden.
func (r *PlatformAgentReconciler) reconcileAgentNetworkGuardrails(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	guardrailAgent, skipFQDN := r.guardrailAgentForUniverse(ctx, agent)
	otlpEndpoint, otlpSource := r.resolveOTLPEndpoint(ctx, guardrailAgent)
	netpolProf := r.resolveNetpolProfile(ctx, guardrailAgent)
	var errs []error
	if err := r.reconcileNetworkPolicyWithFQDN(ctx, guardrailAgent, netpolProf, otlpEndpoint, otlpSource == otlpSourceNone, skipFQDN); err != nil {
		errs = append(errs, err)
	}
	if err := r.reconcileAgentEgressPolicy(ctx, guardrailAgent, r.agentEgressDNSClusterIPs(ctx, guardrailAgent, netpolProf), otlpEndpoint); err != nil {
		errs = append(errs, err)
	}
	// No server count is resolved here: this path does not reconcile the
	// bus, so it must not write status.busReplicas or announce a
	// conversion, and the bus fence does not depend on the count.
	if _, _, _, err := r.reconcileA2ANetworkFencesNow(ctx, guardrailAgent); err != nil {
		var pnErr *profileNamespaceError
		if goerrors.As(err, &pnErr) {
			r.profileNamespaceFailure(ctx, guardrailAgent, "fence", pnErr.err)
		} else {
			errs = append(errs, err)
		}
	}
	if err := r.reconcileLiteLLMNetworkPolicy(ctx, guardrailAgent, netpolProf); err != nil {
		errs = append(errs, err)
	}
	// A refused pass never reaches reconcileA2A, so the retired A2A console
	// an older release ran is removed here too (removeRetiredA2AConsole).
	if err := r.removeRetiredA2AConsole(ctx, agent); err != nil {
		errs = append(errs, err)
	}
	return goerrors.Join(errs...)
}

// agentEgressDNSClusterIPs is the resolved cluster DNS VIP list for the agent
// egress policy's DNS rule.
//
// In the ordinary shape it is the profile's own answer. When
// spec.networkPolicy.enabled is false, resolveNetpolProfile returns before the
// DNS ladder runs — correct for the gateway policy, which that flag withholds,
// and exactly wrong for this one: that flag creates the only shape where the
// egress policy stands alone and enforces, so it is where a hard-coded
// fallback VIP is a total egress block on a VIP-matching dataplane and where
// the documented dnsClusterIPs override must still work. Re-run the ladder
// with the gate lifted; the flag gates the gateway policy, not DNS
// resolution.
func (r *PlatformAgentReconciler) agentEgressDNSClusterIPs(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profile netpolProfile) []string {
	if profile.Generated {
		return profile.DNSClusterIPs
	}
	if !agentEgressPolicyEnabled(agent) {
		// Nothing will render, so skip the discovery round-trip.
		return nil
	}
	ungated := agent.DeepCopy()
	ungated.Spec.NetworkPolicy.Enabled = nil
	return r.resolveNetpolProfile(ctx, ungated).DNSClusterIPs
}

// reconcileAgentEgressPolicy renders the agent Pod's default-deny egress policy.
//
// It applies the policy when spec.security.egressPolicy asks for it, and
// otherwise does nothing at all — note that "nothing at all" includes not
// deleting. An egress policy is a guardrail, and this controller does not
// remove one it did not create, which is the mistake that left
// <name>-sandbox-metadata-deny deleted on every reconcile; see
// deleteLegacyCredentialIsolationResources. A cluster operator who applies
// their own policy under this name, or who turns the field off after the
// operator rendered one, keeps a closed door rather than silently getting an
// open one.
//
// The cost is a stale policy after an opt-out: the door stays shut for anything
// the agent Pod later needs to reach. The egressPolicy CRD field description
// carries that warning, so it reaches kubectl explain.
//
// otlpEndpoint is the endpoint resolveOTLPEndpoint returned for this
// reconcile; the policy's OTel rule names the namespace it reads off it, so
// the two policies selecting the agent Pod cannot disagree about where the
// collector is (#1080). An empty endpoint keeps the managed namespace — see
// the rule's comment in buildAgentEgressNetworkPolicy for why that differs
// from the gateway policy.
func (r *PlatformAgentReconciler) reconcileAgentEgressPolicy(ctx context.Context, agent *agentv1alpha1.PlatformAgent, dnsClusterIPs []string, otlpEndpoint string) error {
	if !agentEgressPolicyEnabled(agent) {
		return nil
	}
	log := logf.FromContext(ctx)

	// validateEgressPolicy has already refused the reconcile if any of these
	// fired, so reaching the loop below means something calls this builder on a
	// path that skipped validation. Log it rather than assume: the drop is what
	// keeps the rendered object safe, and a silent drop is the failure mode
	// this guard exists for.
	policy, dropped := buildAgentEgressNetworkPolicy(agent, dnsClusterIPs, otlpCollectorNamespace(otlpEndpoint))
	for _, reason := range dropped {
		log.Info("WARNING: dropped an egressAllowlist destination that would widen the policy onto the "+
			"metadata server or the open internet. It was dropped, not narrowed: an ipBlock \"except\" "+
			"clause does not reliably block the metadata server (kubernetes/kubernetes#68078).",
			"agent", agent.Name, "namespace", agent.Namespace, "destination", reason)
	}
	if err := ctrl.SetControllerReference(agent, policy, r.Scheme); err != nil {
		return err
	}
	if err := r.applyManaged(ctx, agent, policy); err != nil {
		return fmt.Errorf("failed to reconcile agent egress NetworkPolicy: %w", err)
	}
	log.Info("agent Pod egress is default-deny with an allowlist; the metadata server is not on it. "+
		"This does nothing unless the cluster CNI enforces NetworkPolicy, which the operator cannot "+
		"detect, and it is unioned with every other policy selecting this Pod — including the "+
		"gateway policy this operator renders unless spec.networkPolicy.enabled is false, which "+
		"permits TCP 443 to any address outside the private, link-local and shared ranges unless an "+
		"FQDNNetworkPolicy is applied in its place.",
		"policy", policy.Name, "rules", len(policy.Spec.Egress))
	return nil
}

func (r *PlatformAgentReconciler) reconcileService(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	svc := buildPlatformService(agent)
	if err := ctrl.SetControllerReference(agent, svc, r.Scheme); err != nil {
		return fmt.Errorf("failed to set controller reference on Service %s/%s: %w", svc.Namespace, svc.Name, err)
	}
	if err := r.applyManaged(ctx, agent, svc); err != nil {
		return fmt.Errorf("failed to apply Service %s/%s: %w", svc.Namespace, svc.Name, err)
	}
	return nil
}

func (r *PlatformAgentReconciler) reconcilePodDisruptionBudget(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	pdb := buildPlatformPDB(agent)
	if err := ctrl.SetControllerReference(agent, pdb, r.Scheme); err != nil {
		return fmt.Errorf("failed to set controller reference on PodDisruptionBudget %s/%s: %w", pdb.Namespace, pdb.Name, err)
	}
	if err := r.clearForeignPDBBudgetField(ctx, pdb); err != nil {
		return err
	}
	if err := r.applyManaged(ctx, agent, pdb); err != nil {
		return fmt.Errorf("failed to apply PodDisruptionBudget %s/%s: %w", pdb.Namespace, pdb.Name, err)
	}
	return nil
}

// clearForeignPDBBudgetField removes whichever of minAvailable/maxUnavailable
// the desired budget does not use, when the live object carries it anyway.
//
// Every other object this controller reconciles recovers from hand-edits on its
// own, because a server-side apply with ForceOwnership takes back any field it
// sets. A PodDisruptionBudget does not, and the failure is permanent rather than
// cosmetic. The two budget fields are mutually exclusive, so the apply cannot
// simply overwrite the foreign one: SSA does not remove fields it never owned,
// leaving the merged object with both set, which the API server rejects with
// "minAvailable and maxUnavailable cannot be both set". That error fails the
// whole Reconcile, so every step after this one — the NetworkPolicy included —
// stops running until someone deletes the stray field by hand. An administrator
// tightening the singleton default to minAvailable is all it takes; observed
// while drain-testing this budget.
//
// Nulling the field through a merge patch deletes it from the object, and with
// it the other manager's claim in managedFields, so the apply that follows is
// unambiguous. This runs on the way to a normal apply, not just after damage:
// when the live object already agrees, the switch falls through and nothing is
// patched.
func (r *PlatformAgentReconciler) clearForeignPDBBudgetField(ctx context.Context, desired *policyv1.PodDisruptionBudget) error {
	return r.clearForeignPDBBudgetFieldFrom(ctx, r.Client, desired)
}

// clearForeignPDBBudgetFieldFrom is clearForeignPDBBudgetField reading the
// live budget through reader: the profile namespace's budgets are read
// uncached (a2aReader), as everything the operator writes there is.
func (r *PlatformAgentReconciler) clearForeignPDBBudgetFieldFrom(ctx context.Context, reader client.Reader, desired *policyv1.PodDisruptionBudget) error {
	var live policyv1.PodDisruptionBudget
	if err := reader.Get(ctx, client.ObjectKeyFromObject(desired), &live); err != nil {
		if errors.IsNotFound(err) {
			return nil
		}
		return fmt.Errorf("failed to get PodDisruptionBudget %s/%s: %w", desired.Namespace, desired.Name, err)
	}

	var foreign string
	switch {
	case desired.Spec.MaxUnavailable != nil && live.Spec.MinAvailable != nil:
		foreign = "minAvailable"
	case desired.Spec.MinAvailable != nil && live.Spec.MaxUnavailable != nil:
		foreign = "maxUnavailable"
	default:
		return nil
	}

	patch := client.RawPatch(types.MergePatchType, fmt.Appendf(nil, `{"spec":{%q:null}}`, foreign))
	if err := r.Patch(ctx, &live, patch); err != nil {
		return fmt.Errorf("failed to clear %s on PodDisruptionBudget %s/%s: %w", foreign, desired.Namespace, desired.Name, err)
	}
	return nil
}

func (r *PlatformAgentReconciler) reconcileNetworkPolicy(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profile netpolProfile, otlpEndpoint string, otlpDisabled bool) error {
	return r.reconcileNetworkPolicyWithFQDN(ctx, agent, profile, otlpEndpoint, otlpDisabled, false)
}

func (r *PlatformAgentReconciler) reconcileNetworkPolicyWithFQDN(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profile netpolProfile, otlpEndpoint string, otlpDisabled bool, skipFQDNReconcile bool) error {
	if !profile.Generated {
		var existingNetpol networkingv1.NetworkPolicy
		if err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name + "-gateway-netpol"}, &existingNetpol); err == nil {
			if metav1.IsControlledBy(&existingNetpol, agent) {
				if err := r.Delete(ctx, &existingNetpol); err != nil && !errors.IsNotFound(err) {
					return fmt.Errorf("failed to delete disabled NetworkPolicy %s/%s: %w", existingNetpol.Namespace, existingNetpol.Name, err)
				}
				logf.FromContext(ctx).Info("Deleted owner-referenced NetworkPolicy because spec.networkPolicy.enabled is false", "namespace", existingNetpol.Namespace, "name", existingNetpol.Name)
			}
		} else if !errors.IsNotFound(err) {
			return fmt.Errorf("failed to get NetworkPolicy %s/%s: %w", agent.Namespace, agent.Name+"-gateway-netpol", err)
		}

		// Read before deleting, and check ownership, exactly as the NetworkPolicy
		// above does. The name is agent-prefixed and namespaced, so a collision is
		// unlikely -- but "enabled: false" is a request to stop managing policy, not
		// a licence to delete a policy somebody else created under that name.
		//
		// The FQDN cleanup on the ENABLED path below (fqdnEnabled == false) deletes
		// the same name unguarded, and deliberately still does: an operator old
		// enough to have created that policy without an owner reference would leave
		// it behind here, and FQDN filtering the user just switched off would keep
		// applying. That risk is not worth taking on this path, where the whole
		// point is to stop managing policy at all.
		fqdnNetpol := &unstructured.Unstructured{}
		fqdnNetpol.SetGroupVersionKind(schema.GroupVersionKind{
			Group:   "networking.gke.io",
			Version: "v1alpha1",
			Kind:    "FQDNNetworkPolicy",
		})
		fqdnName := agent.Name + "-fqdn-netpol"
		if err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: fqdnName}, fqdnNetpol); err == nil {
			if metav1.IsControlledBy(fqdnNetpol, agent) {
				if err := r.Delete(ctx, fqdnNetpol); err != nil && !isCRDNotInstalledError(err) {
					return fmt.Errorf("failed to clean up disabled FQDNNetworkPolicy %s/%s: %w", agent.Namespace, fqdnName, err)
				}
				logf.FromContext(ctx).Info("Deleted owner-referenced FQDNNetworkPolicy because spec.networkPolicy.enabled is false", "namespace", agent.Namespace, "name", fqdnName)
			}
		} else if !isCRDNotInstalledError(err) {
			return fmt.Errorf("failed to get FQDNNetworkPolicy %s/%s: %w", agent.Namespace, fqdnName, err)
		}
		return nil
	}

	apiTargets := r.apiServerEgressTargets(ctx, agent, true)

	// 1. Reconcile or clean up companion FQDNNetworkPolicy (networking.gke.io/v1alpha1) on GKE Dataplane V2 clusters
	fqdnEnabled := isFQDNNetworkPolicyEnabled(agent)
	if skipFQDNReconcile {
		// On a cold-start metadata timeout with no prior resolved universe, or
		// with a prior value the validators refuse, leave
		// any existing FQDNNetworkPolicy untouched rather than rendering default
		// commercial domains or deleting a previously applied sovereign policy.
		// Probe CRD presence via List (not Get, because isCRDNotInstalledError treats
		// a named-object NotFound as CRD absence): an empty list means the CRD is
		// installed so fqdnEnabled stays true (failing closed without blanket
		// 0.0.0.0/0:443 egress) until the universe is resolved.
		if fqdnEnabled {
			fqdnList := &unstructured.UnstructuredList{}
			fqdnList.SetGroupVersionKind(schema.GroupVersionKind{
				Group:   "networking.gke.io",
				Version: "v1alpha1",
				Kind:    "FQDNNetworkPolicyList",
			})
			if err := r.List(ctx, fqdnList, client.InNamespace(agent.Namespace), client.Limit(1)); err != nil {
				if isCRDNotInstalledError(err) {
					fqdnEnabled = false
				} else {
					return fmt.Errorf("failed to check FQDNNetworkPolicy CRD in %s: %w", agent.Namespace, err)
				}
			}
		}
	} else if fqdnEnabled {
		fqdnNetpol := buildFQDNNetworkPolicy(agent)
		if err := ctrl.SetControllerReference(agent, fqdnNetpol, r.Scheme); err != nil {
			return fmt.Errorf("failed to set controller reference on FQDNNetworkPolicy %s/%s: %w", fqdnNetpol.GetNamespace(), fqdnNetpol.GetName(), err)
		}
		if err := r.applyManaged(ctx, agent, fqdnNetpol); err != nil {
			if isCRDNotInstalledError(err) {
				logf.FromContext(ctx).Info("FQDNNetworkPolicy CRD (networking.gke.io/v1alpha1) not present in cluster; keeping blanket external egress rule", "error", err)
				fqdnEnabled = false
			} else {
				return fmt.Errorf("failed to apply FQDNNetworkPolicy %s/%s: %w", fqdnNetpol.GetNamespace(), fqdnNetpol.GetName(), err)
			}
		}
	} else {
		fqdnNetpol := &unstructured.Unstructured{}
		fqdnNetpol.SetGroupVersionKind(schema.GroupVersionKind{
			Group:   "networking.gke.io",
			Version: "v1alpha1",
			Kind:    "FQDNNetworkPolicy",
		})
		fqdnNetpol.SetName(agent.Name + "-fqdn-netpol")
		fqdnNetpol.SetNamespace(agent.Namespace)
		if err := r.Delete(ctx, fqdnNetpol); err != nil && !isCRDNotInstalledError(err) {
			return fmt.Errorf("failed to clean up disabled FQDNNetworkPolicy %s/%s: %w", fqdnNetpol.GetNamespace(), fqdnNetpol.GetName(), err)
		}
	}

	// 2. Build and reconcile standard NetworkPolicy (omits blanket external HTTPS egress only if replacement FQDN policy is active)
	netpol := buildNetworkPolicy(agent, apiTargets, profile, fqdnEnabled, otlpEndpoint, otlpDisabled)
	if err := ctrl.SetControllerReference(agent, netpol, r.Scheme); err != nil {
		return fmt.Errorf("failed to set controller reference on NetworkPolicy %s/%s: %w", netpol.Namespace, netpol.Name, err)
	}
	if err := r.applyManaged(ctx, agent, netpol); err != nil {
		return fmt.Errorf("failed to apply NetworkPolicy %s/%s: %w", netpol.Namespace, netpol.Name, err)
	}

	return nil
}

// agentRBACName reports whether name is one of agent's kubeagents-named RBAC
// objects: every such name the operator has given one, current or legacy, is
// kubeagents:<role>:<namespace>:<name> (cluster-scoped minimal, tokenreview,
// viewer, explorer; namespaced local and leader). The sweeps select candidates
// by something several agents can share: the instance label is namespace + "-"
// + name, cut at 63 characters, so namespace team with agent a-x and namespace
// team-a with agent x share one; and two agents in one namespace can bind the
// same ServiceAccount. A namespace or a name cannot hold a colon, so the
// suffix can tell them apart.
func agentRBACName(name string, agent *agentv1alpha1.PlatformAgent) bool {
	return strings.HasPrefix(name, "kubeagents:") && strings.HasSuffix(name, ":"+agent.Namespace+":"+agent.Name)
}

// cleanupAgentRBAC dynamically purges un-wanted or all RBAC resources for a PlatformAgent.
// When deleteAll is true (called during finalization), all RBAC resources are deleted.
// When deleteAll is false (called during reconcile), active canonical bindings (minimal, local, leader) are preserved.
func (r *PlatformAgentReconciler) cleanupAgentRBAC(ctx context.Context, agent *agentv1alpha1.PlatformAgent, deleteAll bool) error {
	saName := agent.Name
	if agent.Spec.Security != nil && agent.Spec.Security.ServiceAccountName != "" {
		saName = agent.Spec.Security.ServiceAccountName
	}
	minimalBindingName := fmt.Sprintf("kubeagents:minimal:%s:%s", agent.Namespace, agent.Name)
	localBindingName := fmt.Sprintf("kubeagents:local:%s:%s", agent.Namespace, agent.Name)
	leaderBindingName := fmt.Sprintf("kubeagents:leader:%s:%s", agent.Namespace, agent.Name)
	// The credential broker's TokenReview grant is applied by
	// reconcileCredentialBrokerTokenReviewRBAC on every reconcile, through applyManaged,
	// which stamps the same instance labels this cleanup selects on. Reaping
	// it here would delete what the same pass just applied — the reconcile
	// would never stabilize. Spared like the minimal binding; deleteAll
	// (the finalizer path) still removes it.
	tokenReviewName := fmt.Sprintf("kubeagents:tokenreview:%s:%s", agent.Namespace, agent.Name)

	// 1. Fast, dynamic cleanup of ClusterRoleBindings using targeted label selectors (current and legacy instance labels)
	var labeledClusterRoleBindings rbacv1.ClusterRoleBindingList
	if err := r.List(ctx, &labeledClusterRoleBindings, client.MatchingLabels{
		"kubeagents.x-k8s.io/agent-name":      agent.Name,
		"kubeagents.x-k8s.io/agent-namespace": agent.Namespace,
	}); err != nil {
		return fmt.Errorf("failed to list labeled ClusterRoleBindings: %w", err)
	}
	for i := range labeledClusterRoleBindings.Items {
		crb := &labeledClusterRoleBindings.Items[i]
		if !deleteAll && (crb.Name == minimalBindingName || crb.Name == tokenReviewName) {
			continue
		}
		if (strings.HasPrefix(crb.Name, "kubeagents:") || strings.HasPrefix(crb.Name, "kubeagents-")) && crb.DeletionTimestamp.IsZero() {
			if err := client.IgnoreNotFound(r.Delete(ctx, crb)); err != nil {
				return fmt.Errorf("failed to clean up legacy ClusterRoleBinding %s: %w", crb.Name, err)
			}
		}
	}

	// The instance label is not unique to an agent (agentRBACName), so
	// what these two sweeps select by it is deleted only under this agent's name.
	instLabel := instanceLabel(agent.Namespace, agent.Name)
	var legacyLabeledCRBs rbacv1.ClusterRoleBindingList
	if err := r.List(ctx, &legacyLabeledCRBs, client.MatchingLabels{
		"app.kubernetes.io/instance": instLabel,
		"app.kubernetes.io/part-of":  "kube-agents",
	}); err != nil {
		return fmt.Errorf("failed to list legacy labeled ClusterRoleBindings: %w", err)
	}
	for i := range legacyLabeledCRBs.Items {
		crb := &legacyLabeledCRBs.Items[i]
		if !deleteAll && (crb.Name == minimalBindingName || crb.Name == tokenReviewName) {
			continue
		}
		if agentRBACName(crb.Name, agent) && crb.DeletionTimestamp.IsZero() {
			if err := client.IgnoreNotFound(r.Delete(ctx, crb)); err != nil {
				return fmt.Errorf("failed to clean up legacy ClusterRoleBinding %s: %w", crb.Name, err)
			}
		}
	}

	// 2. Dynamic cleanup of ClusterRoles using label selector
	var legacyClusterRoles rbacv1.ClusterRoleList
	if err := r.List(ctx, &legacyClusterRoles, client.MatchingLabels{
		"app.kubernetes.io/instance": instLabel,
		"app.kubernetes.io/part-of":  "kube-agents",
	}); err != nil {
		return fmt.Errorf("failed to list legacy ClusterRoles: %w", err)
	}
	for i := range legacyClusterRoles.Items {
		cr := &legacyClusterRoles.Items[i]
		if !deleteAll && (cr.Name == fmt.Sprintf("kubeagents:minimal:%s:%s", agent.Namespace, agent.Name) || cr.Name == tokenReviewName) {
			continue
		}
		if agentRBACName(cr.Name, agent) && cr.DeletionTimestamp.IsZero() {
			if err := client.IgnoreNotFound(r.Delete(ctx, cr)); err != nil {
				return fmt.Errorf("failed to delete legacy ClusterRole %s: %w", cr.Name, err)
			}
		}
	}

	// 4. Dynamically clean up RoleBindings in the agent's namespace (with SA swap protection).
	// The subject alone does not name one agent: two agents in a namespace can bind
	// the same ServiceAccount (spec.security.serviceAccountName), so a binding is
	// this agent's only under its name as well (agentRBACName).
	var existingRoleBindings rbacv1.RoleBindingList
	if err := r.List(ctx, &existingRoleBindings, client.InNamespace(agent.Namespace)); err != nil {
		return fmt.Errorf("failed to list RoleBindings in namespace %s: %w", agent.Namespace, err)
	}
	for i := range existingRoleBindings.Items {
		rb := &existingRoleBindings.Items[i]
		// Preserve local and leader bindings during reconciliation. The
		// broker's and kube-proxy's pod-read bindings are bound to saName too;
		// their <name>-...-pod-read names never pass agentRBACName, so sparing
		// them by name is a second guard. reconcileCredentialBrokerPodReadRBAC
		// and reconcileKubeProxy apply them every pass.
		if !deleteAll && (rb.Name == localBindingName || rb.Name == leaderBindingName || rb.Name == credentialBrokerPodReadName(agent) || rb.Name == kubeProxyPodReadName(agent)) {
			continue
		}
		isTargetSA := false
		for _, subj := range rb.Subjects {
			if subj.Kind == "ServiceAccount" &&
				(subj.Namespace == "" || subj.Namespace == agent.Namespace) &&
				(subj.Name == saName || subj.Name == agent.Name) {
				isTargetSA = true
				break
			}
		}
		if isTargetSA && agentRBACName(rb.Name, agent) && rb.DeletionTimestamp.IsZero() {
			if err := client.IgnoreNotFound(r.Delete(ctx, rb)); err != nil {
				return fmt.Errorf("failed to clean up legacy RoleBinding %s: %w", rb.Name, err)
			}
		}
	}

	// 5. Clean up local and leader Role/RoleBindings if deleteAll is requested
	if deleteAll {
		rLeader := &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Name: leaderBindingName, Namespace: agent.Namespace}}
		if err := client.IgnoreNotFound(r.Delete(ctx, rLeader)); err != nil {
			return fmt.Errorf("failed to delete leader Role %s: %w", leaderBindingName, err)
		}

		rbLeader := &rbacv1.RoleBinding{ObjectMeta: metav1.ObjectMeta{Name: leaderBindingName, Namespace: agent.Namespace}}
		if err := client.IgnoreNotFound(r.Delete(ctx, rbLeader)); err != nil {
			return fmt.Errorf("failed to delete leader RoleBinding %s: %w", leaderBindingName, err)
		}

		rLocal := &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Name: localBindingName, Namespace: agent.Namespace}}
		if err := client.IgnoreNotFound(r.Delete(ctx, rLocal)); err != nil {
			return fmt.Errorf("failed to delete local Role %s: %w", localBindingName, err)
		}

		rbLocal := &rbacv1.RoleBinding{ObjectMeta: metav1.ObjectMeta{Name: localBindingName, Namespace: agent.Namespace}}
		if err := client.IgnoreNotFound(r.Delete(ctx, rbLocal)); err != nil {
			return fmt.Errorf("failed to delete local RoleBinding %s: %w", localBindingName, err)
		}
	}

	return nil
}

func clusterRoleGrantsCoreSecrets(role *rbacv1.ClusterRole) bool {
	if role == nil {
		return false
	}
	for _, rule := range role.Rules {
		if slices.Contains(rule.APIGroups, "") && slices.Contains(rule.Resources, "secrets") {
			return true
		}
	}
	return false
}

func (r *PlatformAgentReconciler) resolveMinimalRoleSecretsRead(ctx context.Context, agent *agentv1alpha1.PlatformAgent, minimalRoleName string) (bool, error) {
	if agent.Spec.Security != nil && agent.Spec.Security.DisallowSecretsRead != nil {
		return !*agent.Spec.Security.DisallowSecretsRead, nil
	}
	if r.RBAC != nil {
		denied := r.RBAC.Denied()
		if slices.Contains(denied, rbacSecretsListLabel) || slices.Contains(denied, rbacSecretsWatchLabel) {
			return false, nil
		}
	}
	var existing rbacv1.ClusterRole
	err := r.Get(ctx, client.ObjectKey{Name: minimalRoleName}, &existing)
	if errors.IsNotFound(err) {
		// A new install defaults to no `secrets` rule. An existing install whose
		// minimal ClusterRole was deleted or renamed reads as new here and comes
		// back without the rule; spec.security.disallowSecretsRead: false adds it.
		return false, nil
	}
	if err != nil {
		return false, fmt.Errorf("failed to read minimal ClusterRole %s: %w", minimalRoleName, err)
	}
	return clusterRoleGrantsCoreSecrets(&existing), nil
}

func (r *PlatformAgentReconciler) reconcileRBAC(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	minimalBindingName := fmt.Sprintf("kubeagents:minimal:%s:%s", agent.Namespace, agent.Name)
	localBindingName := fmt.Sprintf("kubeagents:local:%s:%s", agent.Namespace, agent.Name)
	leaderBindingName := fmt.Sprintf("kubeagents:leader:%s:%s", agent.Namespace, agent.Name)

	// Reconcile minimal read-only audit ClusterRole and ClusterRoleBinding
	allowSecretsRead, err := r.resolveMinimalRoleSecretsRead(ctx, agent, minimalBindingName)
	if err != nil {
		return err
	}
	minimalRole := buildMinimalPlatformRoleWithSecrets(agent, allowSecretsRead)
	if err := r.applyManaged(ctx, agent, minimalRole); err != nil {
		return fmt.Errorf("failed to reconcile minimal ClusterRole: %w", err)
	}

	crbMinimal := buildClusterRoleBinding(agent, minimalBindingName, minimalRole.Name)
	// The gateway's own ServiceAccount takes the same read-only grant: its
	// operator-rendered agent-api-auth container watches and joins the
	// management cluster with an in-cluster token, while the agent container
	// mounts no Kubernetes token (AutomountServiceAccountToken is false).
	crbMinimal.Subjects = append(crbMinimal.Subjects, gatewaySubject(agent))
	if err := r.applyManaged(ctx, agent, crbMinimal); err != nil {
		return fmt.Errorf("failed to reconcile minimal ClusterRoleBinding: %w", err)
	}

	// Reconcile namespace-scoped Role and RoleBinding for inspecting PlatformAgent CRs
	localRole := buildPlatformLocalRole(agent)
	if err := ctrl.SetControllerReference(agent, localRole, r.Scheme); err != nil {
		return fmt.Errorf("failed to set controller reference on local Role: %w", err)
	}
	if err := r.applyManaged(ctx, agent, localRole); err != nil {
		return fmt.Errorf("failed to reconcile local Role: %w", err)
	}

	localBinding := buildRoleBinding(agent, localBindingName, localRole.Name)
	// The gateway's drift detector joins audit records by reading the object
	// they name, PlatformAgents included (cmd/drift-detector/join.go). Same
	// read-only grant, a second principal.
	localBinding.Subjects = append(localBinding.Subjects, gatewaySubject(agent))
	if err := ctrl.SetControllerReference(agent, localBinding, r.Scheme); err != nil {
		return fmt.Errorf("failed to set controller reference on local RoleBinding: %w", err)
	}
	if err := r.applyManaged(ctx, agent, localBinding); err != nil {
		return fmt.Errorf("failed to reconcile local RoleBinding: %w", err)
	}

	// Reconcile leader election Role and RoleBinding
	leaderRole := buildPlatformLeaderRole(agent)
	if err := ctrl.SetControllerReference(agent, leaderRole, r.Scheme); err != nil {
		return fmt.Errorf("failed to set controller reference on leader Role: %w", err)
	}
	if err := r.applyManaged(ctx, agent, leaderRole); err != nil {
		return fmt.Errorf("failed to reconcile leader Role: %w", err)
	}

	rbLeader := buildLeaderRoleBinding(agent, leaderBindingName, leaderRole.Name)
	if err := ctrl.SetControllerReference(agent, rbLeader, r.Scheme); err != nil {
		return fmt.Errorf("failed to set controller reference on leader RoleBinding: %w", err)
	}
	if err := r.applyManaged(ctx, agent, rbLeader); err != nil {
		return fmt.Errorf("failed to reconcile leader RoleBinding: %w", err)
	}

	// Clean up legacy or un-canonical RBAC definitions after new roles are applied (Zero-Downtime Upgrade)
	if err := r.cleanupAgentRBAC(ctx, agent, false); err != nil {
		return err
	}

	return nil
}

// splitWorkloadStatus is one workload the gateway's readiness does not cover,
// read back so Ready can depend on it: the two the credential-broker split made
// mandatory, and on a next install the A2A gateway as well.
type splitWorkloadStatus struct {
	// name is the object's name, and what the Provisioning message reports.
	name string
	// kind is "StatefulSet" or "Deployment", so the message says which to describe.
	kind string
	// ready is the workload's ReadyReplicas; zero when the object is absent.
	ready int32
	// detail, when set, follows the name in the Provisioning message: the
	// A2A gateway's not-ready elected leader (a2aGatewayReadyByLeader).
	detail string
	// recheck is how soon the status pass should look again, 0 for no need:
	// the A2A gateway's leader handover grace, or the follow-up on a
	// not-ready leader, neither of which an event announces.
	recheck time.Duration
}

// readSplitWorkloads reads the shell sandbox StatefulSet and the credential broker
// Deployment, and on an install that renders the A2A stack, the A2A gateway
// Deployment.
//
// Ready has to depend on all of them. Before the split the credential runtime was a native
// sidecar of the gateway pod, so a broker that could not start held the gateway out of
// readiness and the existing pod scan reported why. Splitting it into its own pod took
// that away: the gateway now becomes Ready on its own while the model cannot run a single
// command, because the shell it runs them in does not exist. sandbox_mirror returns
// EXIT_OK when its wait times out, so nothing else in the gateway notices either.
//
// A read error other than NotFound is returned to the caller, which fails the reconcile
// rather than reporting a readiness it could not check. NotFound is not an error here: it
// is the ordinary state between applying the objects and the API server serving them back,
// and it reads as not-ready, which is what it is.
// The second result is the A2AGateway condition's message, non-empty only
// while a gateway an older operator darkened is coming back (a2a.gatewayWaking)
// and has no ready replica: a2aGatewayWakingMessage. That gateway is counted,
// as the not-ready workload it is. Every next install runs its gateway (on the
// console door alone when no chat backend is configured), so the gateway is
// always a workload here; the only time it is absent is the callout hold, and
// then it counts as not ready.
func (r *PlatformAgentReconciler) readSplitWorkloads(ctx context.Context, agent *agentv1alpha1.PlatformAgent, a2a a2aProvisionState) ([]splitWorkloadStatus, string, error) {
	shell := &appsv1.StatefulSet{}
	shellName := shellSandboxName(agent)
	if err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: shellName}, shell); err != nil {
		if !errors.IsNotFound(err) {
			return nil, "", fmt.Errorf("failed to get shell sandbox StatefulSet for status update: %w", err)
		}
		shell.Status.ReadyReplicas = 0
	}

	broker := &appsv1.Deployment{}
	brokerName := credentialBrokerName(agent)
	if err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: brokerName}, broker); err != nil {
		if !errors.IsNotFound(err) {
			return nil, "", fmt.Errorf("failed to get credential broker Deployment for status update: %w", err)
		}
		broker.Status.ReadyReplicas = 0
	}

	workloads := []splitWorkloadStatus{
		{name: shellName, kind: "StatefulSet", ready: shell.Status.ReadyReplicas},
		{name: brokerName, kind: "Deployment", ready: broker.Status.ReadyReplicas},
	}

	// The A2A gateway stands in the same relation to Ready as those two: a next
	// install without one cannot serve an A2A request at all, and nothing about the
	// agent gateway's own readiness says so. It is also the one workload here that
	// the operator withholds ON PURPOSE -- a2aGatewayWaitsForCallout holds the first
	// creation until one auth callout replica is ready on the current spec -- and
	// until that hold is counted, the CR reports Ready: True with no dispatcher in
	// the namespace. The hold stays; it stops being silent. BusCredentialsReady is
	// not the signal for it: that condition asks for every replica, so it reads
	// False through holds the gate has already released.
	gatewayCond := ""
	// The rest of the stack the mode renders counts too (#1701): a next
	// install whose NATS is not up, whose callout serves nothing, or
	// whose bus was never provisioned cannot serve an A2A request either,
	// and until these were counted the CR read Ready over every one of
	// those states (quota refusals, image pulls, a Job burning its
	// backoff). NATS and the callout are read here; the Job's answer
	// arrives in a2a from the pass's own read of it (below).
	nats := &appsv1.StatefulSet{}
	natsName := a2aNATSName(agent)
	if err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: natsName}, nats); err != nil {
		if !errors.IsNotFound(err) {
			return nil, "", fmt.Errorf("failed to get A2A NATS StatefulSet for status update: %w", err)
		}
		nats.Status.ReadyReplicas = 0
	}
	callout := &appsv1.Deployment{}
	calloutName := a2aCalloutName(agent)
	if err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: calloutName}, callout); err != nil {
		if !errors.IsNotFound(err) {
			return nil, "", fmt.Errorf("failed to get A2A auth callout Deployment for status update: %w", err)
		}
		callout.Status.ReadyReplicas = 0
	}
	// The Job counts until the bus has been provisioned once. After that a
	// Job that is absent or running again is the TTL re-run (the finished
	// Job is removed a day after completion and create-if-absent builds
	// it again; a2aProvisionJobName's comment) or a digest change, both
	// of which re-run an idempotent script against a bus that is already
	// there, and neither should flip a Ready install to Provisioning for
	// the minute it takes. "Provisioned once" is the BusProvisioned
	// condition, which only a pass that saw the Job complete writes
	// (updateStatusReady, below); this pass's own sighting counts too, so
	// the first completion is Ready on the pass that sees it. Not the
	// Ready condition: an install upgraded from an operator that never
	// counted the Job carries a Ready=True that says nothing about the
	// bus, and a latch seeded from it would never count the Job at all.
	// The Job itself is not read again here; reconcileA2A read it this
	// pass and a2a carries the answer. A Failed Job is
	// A2AProvisionFailed's, before this runs.
	jobName := a2a.jobName
	if jobName == "" {
		jobName = strings.TrimSuffix(agent.Name+a2aProvisionJobNameInfix, "-")
	}
	var provisioned int32
	if a2a.done || busProvisioned(agent) {
		provisioned = 1
	}
	workloads = append(workloads,
		splitWorkloadStatus{name: natsName, kind: "StatefulSet", ready: a2aNATSServingReplicas(nats)},
		splitWorkloadStatus{name: calloutName, kind: "Deployment", ready: callout.Status.ReadyReplicas},
		splitWorkloadStatus{name: jobName, kind: "Job", ready: provisioned},
	)

	gateway := &appsv1.Deployment{}
	gatewayName := a2aGatewayName(agent)
	if err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: gatewayName}, gateway); err != nil {
		if !errors.IsNotFound(err) {
			return nil, "", fmt.Errorf("failed to get A2A gateway Deployment for status update: %w", err)
		}
		// Absent: the callout gate is holding it (or the API server has
		// not served the apply back yet), and it counts as not ready.
		// The render confirmed a waking gateway live, so a miss here is
		// this read's lag, and the condition stays.
		if a2a.gatewayWaking {
			gatewayCond = a2aGatewayWakingMessage
		}
		workloads = append(workloads, splitWorkloadStatus{name: gatewayName, kind: "Deployment", ready: 0})
	} else {
		// Coming back from dark (an upgraded install): the condition
		// stays until a replica is ready, by this read rather than the
		// render's, so a pod that turned ready since the render clears
		// it on this pass.
		if a2a.gatewayWaking && gateway.Status.ReadyReplicas == 0 {
			gatewayCond = a2aGatewayWakingMessage
		}
		// Elected replicas: Ready follows the leader, which alone binds
		// the relay, rather than a standby that reads Ready
		// (a2aGatewayReadyByLeader).
		ready, leader, recheck := r.a2aGatewayReadyByLeader(ctx, agent, gateway, time.Now())
		w := splitWorkloadStatus{name: gatewayName, kind: "Deployment", ready: ready, recheck: recheck}
		if leader != "" {
			w.detail = "(elected leader " + leader + " not ready)"
		}
		workloads = append(workloads, w)
	}

	return workloads, gatewayCond, nil
}

// busProvisioned reports whether this CR has recorded the bus provisioned
// once (the BusProvisioned condition, True).
func busProvisioned(agent *agentv1alpha1.PlatformAgent) bool {
	return meta.IsStatusConditionTrue(agent.Status.Conditions, busProvisionedConditionType)
}

// The two conditions the A2A render derives, shared by both status writers
// on the hostPathDroppedConditionCurrent / setHostPathDroppedCondition
// pattern: a pass that rendered the stack keeps them true of that render
// whichever phase it ends on, and each writer gates its write on the
// *Current answer so a quiet pass stays quiet (#1392).
//
// a2aGatewayConditionCurrent reports whether the CR's A2AGateway condition
// already says what this pass found, where "" means the condition is to be
// absent. The only message this operator writes is the way back's, so the
// reason is always a2aGatewayWakingReason; a legacy NoChatBackend condition
// is therefore never current, and the writer replaces or removes it.
func a2aGatewayConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, a2aGatewayConditionType)
	if msg == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionFalse &&
		existing.Reason == a2aGatewayWakingReason && existing.Message == msg
}

// a2aGatewayConditionStands reports whether the CR carries the A2AGateway
// condition: the legacy NoChatBackend an older operator wrote when it
// darkened the gateway, or this operator's WaitingForReplica on the way back.
// The way back reads it to keep the condition until the scaled-up gateway is
// ready (gatewayWaking).
func a2aGatewayConditionStands(agent *agentv1alpha1.PlatformAgent) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, a2aGatewayConditionType)
	return existing != nil && existing.Status == metav1.ConditionFalse &&
		(existing.Reason == a2aGatewayLegacyDarkReason || existing.Reason == a2aGatewayWakingReason)
}

// a2aMCPIdentityConditionCurrent and setA2AMCPIdentityCondition carry the
// MCP server condition (a2aMCPIdentityConditionType): present, True, with
// the reason a2aProvisionState.mcpNotRendered names, while the door is on
// and an unowned object holds one of the server's reserved names; absent
// otherwise. Same shape as the gateway's, and written by both status
// writers (updateStatusReady and syncA2AConditions), so the ordinary Ready
// pass and a Degraded park both carry it.
func a2aMCPIdentityConditionCurrent(agent *agentv1alpha1.PlatformAgent, reason string) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, a2aMCPIdentityConditionType)
	if reason == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == reason && existing.Message == a2aMCPNotRenderedMessage(agent, reason)
}

func setA2AMCPIdentityCondition(agent *agentv1alpha1.PlatformAgent, reason string, now metav1.Time) {
	if reason == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, a2aMCPIdentityConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               a2aMCPIdentityConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             reason,
		Message:            a2aMCPNotRenderedMessage(agent, reason),
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

// setA2AGatewayCondition writes the A2AGateway condition on the EventWatcher
// pattern: present while the state holds, removed the pass it stops holding.
// The only state is the way back on an upgraded install (a gateway an older
// operator ran at zero replicas, scaled to one and not ready yet). Not
// Degraded: the message says the gateway is waiting for its replica, and
// the Ready condition says on what.
func setA2AGatewayCondition(agent *agentv1alpha1.PlatformAgent, msg string, now metav1.Time) {
	if msg == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, a2aGatewayConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               a2aGatewayConditionType,
		Status:             metav1.ConditionFalse,
		Reason:             a2aGatewayWakingReason,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

// a2aVerifierNotReady reports whether the CR should carry the A2AVerifier
// condition: the stack is rendered, the verifier Deployment exists, and no
// replica of it is ready.
//
// Existence is part of the test on purpose. An absent Deployment is the
// ordinary shape of a pass that has not rendered it yet, and reconcileA2A
// creates it every pass, so "absent" is not a state an install sits in --
// whereas reporting it would put the condition on every install for the
// first seconds of its life. What this is for is the durable case: the
// Deployment is there and its pods cannot run.
//
// The second result is whether this pass has an answer at all, and it is the
// reason "not ready" is not a plain bool. A read error leaves the condition
// alone rather than asserting either way: the API server being unreachable is
// not a fact about the verifier, it is already the reconcile's problem, and
// the next pass re-reads. Returning false for it would not be neutral --
// setA2AVerifierCondition REMOVES the condition on false -- so a single
// transient Get error on a settled install would clear a correct "the verifier
// has no ready replica" off the CR and report the stack healthy until the next
// pass put it back.
//
// An absent Deployment is a real answer (not ready is false; see above) and a
// read error is not, so NotFound is not folded in with the rest.
func (r *PlatformAgentReconciler) a2aVerifierNotReady(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (notReady, known bool) {
	verifier := &appsv1.Deployment{}
	if err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aVerifierName(agent)}, verifier); err != nil {
		if errors.IsNotFound(err) {
			return false, true
		}
		return false, false
	}
	return verifier.Status.ReadyReplicas == 0, true
}

// a2aVerifierConditionCurrent reports whether the CR's A2AVerifier condition
// already says what this pass would write.
func a2aVerifierConditionCurrent(agent *agentv1alpha1.PlatformAgent, notReady, known bool) bool {
	// Unknown contributes no change: this pass would not touch the
	// condition, so it cannot be the reason to write status.
	if !known {
		return true
	}
	existing := meta.FindStatusCondition(agent.Status.Conditions, a2aVerifierConditionType)
	if !notReady {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionFalse &&
		existing.Reason == a2aVerifierNotReadyReason
}

// setA2AVerifierCondition writes the verifier condition on the same
// present-while-it-holds pattern as A2AGateway. Not Degraded, and not a Ready
// row: see a2aVerifierConditionType for why the CR stays Ready through this.
func setA2AVerifierCondition(agent *agentv1alpha1.PlatformAgent, notReady, known bool, now metav1.Time) {
	// No answer this pass, so whatever the CR already says stands.
	if !known {
		return
	}
	if !notReady {
		meta.RemoveStatusCondition(&agent.Status.Conditions, a2aVerifierConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               a2aVerifierConditionType,
		Status:             metav1.ConditionFalse,
		Reason:             a2aVerifierNotReadyReason,
		Message:            a2aVerifierNotReadyMessage,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

// wantBusProvisioned is the provisioned-once record's desired presence:
// sticky once this pass or an earlier one saw the Job complete.
func wantBusProvisioned(agent *agentv1alpha1.PlatformAgent, a2a a2aProvisionState) bool {
	return a2a.done || busProvisioned(agent)
}

// busProvisionedConditionCurrent reports whether the CR already carries the
// record as wanted. Present is compared on status alone: the message keeps
// naming the Job that first provisioned the bus, so a re-run under a new
// digest is not a write.
func busProvisionedConditionCurrent(agent *agentv1alpha1.PlatformAgent, want bool) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, busProvisionedConditionType)
	if !want {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue
}

func setBusProvisionedCondition(agent *agentv1alpha1.PlatformAgent, want bool, jobName string, now metav1.Time) {
	switch {
	case !want:
		meta.RemoveStatusCondition(&agent.Status.Conditions, busProvisionedConditionType)
	case !busProvisioned(agent):
		meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
			Type:   busProvisionedConditionType,
			Status: metav1.ConditionTrue,
			Reason: busProvisionedReason,
			Message: fmt.Sprintf("provisioning Job %s completed; the Job's later re-runs (the 24h TTL, a digest change) do not hold Ready",
				jobName),
			ObservedGeneration: agent.Generation,
			LastTransitionTime: now,
		})
	}
}

// syncA2AConditions keeps the render-derived conditions true of this
// pass on the paths that rendered the stack and then park Degraded
// (A2AProvisionFailed, ShellSandboxKeysMissing), where updateStatusDegraded
// is handed the CR and the refusal and nothing else. Not A2ATLSSecretHeld,
// nor A2ACredsSecretUnowned from the A2A stack's own ensure: those parks
// return from inside reconcileA2A, before the bus is reconciled, so the
// conditions this keeps are left as the last full pass wrote them. Without it an install
// upgraded from an operator that darkened its gateway, parked on a failing
// Job re-run, would keep the legacy NoChatBackend condition with the gateway
// running, and an install parked on missing sandbox keys for a day would never record
// the completion its Job reached, so the TTL re-run would count the Job
// again. Its own status write, gated on both *Current answers, so a parked
// pass whose conditions already match writes nothing.
func (r *PlatformAgentReconciler) syncA2AConditions(ctx context.Context, agent *agentv1alpha1.PlatformAgent, a2a a2aProvisionState) error {
	gatewayMsg := ""
	if a2a.gatewayWaking {
		// The render's ready count, not a fresh read: this writer reads no
		// workloads, and the requeue brings the pass that clears it.
		gatewayMsg = a2aGatewayWakingMessage
	}
	want := wantBusProvisioned(agent, a2a)
	verifierNotReady, verifierKnown := r.a2aVerifierNotReady(ctx, agent)
	// The home-channel advisory rides here too: a rendered stack parked
	// Degraded still runs a gateway that drops proactive posts, and a bare
	// helm install parks on ShellSandboxKeysMissing indefinitely (#3320).
	homeMsg := homeChannelUnsetMessage(agent, a2a.homeRecord)
	noChatMsg := noChatPlatformMsg(agent)
	// So does the sandbox pin: an old sandbox is a likely cause of the park.
	sandboxPinnedMsg := shellSandboxImagePinnedMsg(agent)
	if a2aGatewayConditionCurrent(agent, gatewayMsg) && busProvisionedConditionCurrent(agent, want) &&
		profileSupervisorFormConditionCurrent(agent, a2a.profileSupervisorFormLatch, a2a.profileSupervisorFormHeldBy) &&
		a2aVerifierConditionCurrent(agent, verifierNotReady, verifierKnown) &&
		homeChannelUnsetConditionCurrent(agent, homeMsg) &&
		noChatPlatformConditionCurrent(agent, noChatMsg) &&
		shellSandboxImagePinnedConditionCurrent(agent, sandboxPinnedMsg) &&
		a2aMCPIdentityConditionCurrent(agent, a2a.mcpNotRendered) &&
		retiredConversionRefusedAbsent(agent) &&
		busMigratingConditionCurrent(agent) && busMigrationStatusCurrent(agent, a2a) &&
		a2aCalloutStalledConditionCurrent(agent, a2a.calloutStalled) &&
		a2aBusImageHeldConditionCurrent(agent, a2a.busImageHeld) &&
		a2aBusVersionConditionCurrent(agent, a2a.busVersion) &&
		a2aProvisionRetryingConditionCurrent(agent, a2a.provisionRetrying) &&
		a2aBusMetaConditionCurrent(agent, a2a.busMeta) &&
		a2aIdentityMapAppliedConditionCurrent(agent, a2a.calloutMap) &&
		scopeResolvedConditionCurrent(agent, a2a.scopeCondition) &&
		scopeClustersListedConditionCurrent(agent, a2a.scopeClustersCondition) &&
		tierPermissionsConditionCurrent(agent, a2a.tierPermissions) &&
		builtinSchedulesConditionCurrent(agent, a2a.builtinSchedulesCondition) &&
		r.busReplicasStatusCurrent(agent, a2a.busReplicasPersisted) &&
		gatewayElectedConditionCurrent(agent, gatewayElectedImage(agent, a2a.gatewayElected)) {
		return nil
	}
	if r.liveAgentSatisfies(ctx, agent, func(live *agentv1alpha1.PlatformAgent) bool {
		wantLive := wantBusProvisioned(live, a2a)
		return a2aGatewayConditionCurrent(live, gatewayMsg) && busProvisionedConditionCurrent(live, wantLive) &&
			profileSupervisorFormConditionCurrent(live, a2a.profileSupervisorFormLatch, a2a.profileSupervisorFormHeldBy) &&
			homeChannelUnsetConditionCurrent(live, homeChannelUnsetMessage(live, a2a.homeRecord)) &&
			noChatPlatformConditionCurrent(live, noChatPlatformMsg(live)) &&
			shellSandboxImagePinnedConditionCurrent(live, shellSandboxImagePinnedMsg(live)) &&
			a2aMCPIdentityConditionCurrent(live, a2a.mcpNotRendered) &&
			retiredConversionRefusedAbsent(live) &&
			reflect.DeepEqual(live.Status.BusMigration, agent.Status.BusMigration) && busMigratingConditionCurrent(live) &&
			a2aCalloutStalledConditionCurrent(live, a2a.calloutStalled) &&
			a2aBusImageHeldConditionCurrent(live, a2a.busImageHeld) &&
			a2aBusVersionConditionCurrent(live, a2a.busVersion) &&
			a2aProvisionRetryingConditionCurrent(live, a2a.provisionRetrying) &&
			a2aBusMetaConditionCurrent(live, a2a.busMeta) &&
			a2aIdentityMapAppliedConditionCurrent(live, a2a.calloutMap) &&
			scopeResolvedConditionCurrent(live, a2a.scopeCondition) &&
			scopeClustersListedConditionCurrent(live, a2a.scopeClustersCondition) &&
			tierPermissionsConditionCurrent(live, a2a.tierPermissions) &&
			builtinSchedulesConditionCurrent(live, a2a.builtinSchedulesCondition) &&
			(r.busReplicasStatusPruned(agent) || live.Status.BusReplicas == agent.Status.BusReplicas) &&
			gatewayElectedConditionCurrent(live, gatewayElectedImage(live, a2a.gatewayElected))
	}) {
		return nil
	}
	now := metav1.Now()
	setA2AGatewayCondition(agent, gatewayMsg, now)
	setBusProvisionedCondition(agent, want, a2a.jobName, now)
	setProfileSupervisorFormCondition(agent, a2a.profileSupervisorFormLatch, a2a.profileSupervisorFormHeldBy, now)
	setA2AVerifierCondition(agent, verifierNotReady, verifierKnown, now)
	setHomeChannelUnsetCondition(agent, homeMsg, now)
	setNoChatPlatformCondition(agent, noChatMsg, now)
	setShellSandboxImagePinnedCondition(agent, sandboxPinnedMsg, now)
	setA2AMCPIdentityCondition(agent, a2a.mcpNotRendered, now)
	meta.RemoveStatusCondition(&agent.Status.Conditions, a2aBusConversionRefusedConditionType)
	setBusMigratingCondition(agent, now)
	setA2ACalloutStalledCondition(agent, a2a.calloutStalled, now)
	setA2ABusImageHeldCondition(agent, a2a.busImageHeld, now)
	setA2ABusVersionCondition(agent, a2a.busVersion, now)
	retryingRose := setA2AProvisionRetryingCondition(agent, a2a.provisionRetrying, now)
	setA2ABusMetaCondition(agent, a2a.busMeta, now)
	setA2AIdentityMapAppliedCondition(agent, a2a.calloutMap, now)
	setScopeResolvedCondition(agent, a2a.scopeCondition, now)
	setScopeClustersListedCondition(agent, a2a.scopeClustersCondition, now)
	setTierPermissionsCondition(agent, a2a.tierPermissions, now)
	setBuiltinSchedulesCondition(agent, a2a.builtinSchedulesCondition, now)
	setGatewayElectedCondition(agent, gatewayElectedImage(agent, a2a.gatewayElected), now)
	writtenBusReplicas, wroteBusMigration := agent.Status.BusReplicas, agent.Status.BusMigration != nil
	if err := r.Status().Update(ctx, agent); err != nil {
		return err
	}
	r.noteProvisionRetrying(agent, retryingRose, a2a.provisionRetrying)
	r.noteBusReplicasEcho(agent, writtenBusReplicas)
	r.noteBusMigrationEcho(agent, wroteBusMigration)
	return nil
}

// noteProvisionRetrying records A2AProvisionRetrying's Warning event after
// the status write that set a new message, so it fires once per rise the
// operator sees, not once per pass that never saved it.
func (r *PlatformAgentReconciler) noteProvisionRetrying(agent *agentv1alpha1.PlatformAgent, rose bool, msg string) {
	if rose {
		r.recordEvent(agent, corev1.EventTypeWarning, a2aProvisionRetryingReason, msg)
	}
}

// adoptRenderedStatus carries the render copy's status and resourceVersion
// back into instance, keeping instance's own universe-domain pair (see
// adoptRenderedStatus's caller).
func adoptRenderedStatus(instance, rendered *agentv1alpha1.PlatformAgent) {
	domain, source := instance.Status.ResolvedUniverseDomain, instance.Status.UniverseDomainSource
	instance.Status = *rendered.Status.DeepCopy()
	instance.Status.ResolvedUniverseDomain, instance.Status.UniverseDomainSource = domain, source
	instance.ResourceVersion = rendered.ResourceVersion
}

// adoptStoredStatus replaces instance's status and version with the stored
// ones, read past the cache, after a failed pass (see its caller). A read
// that fails leaves instance as it is: a deferred write against a version
// this pass moved then conflicts and the pass is redone.
func (r *PlatformAgentReconciler) adoptStoredStatus(ctx context.Context, instance *agentv1alpha1.PlatformAgent) {
	var reader client.Reader = r.Client
	if r.APIReader != nil {
		reader = r.APIReader
	}
	live := &agentv1alpha1.PlatformAgent{}
	if err := reader.Get(ctx, client.ObjectKeyFromObject(instance), live); err != nil {
		logf.FromContext(ctx).Error(err, "could not read the stored PlatformAgent after a failed pass")
		return
	}
	instance.Status = live.Status
	instance.ResourceVersion = live.ResourceVersion
}

// busReplicasStatusCurrent reports whether status.busReplicas needs no write:
// the CR already carried the count this pass resolved (persisted, read before
// resolveA2ABusReplicas set the in-memory copy), or the served CRD was seen to
// prune the field recently, in which case writing it would only be pruned
// again and wake the next pass through the unfiltered watch.
func (r *PlatformAgentReconciler) busReplicasStatusCurrent(agent *agentv1alpha1.PlatformAgent, persisted int32) bool {
	return r.busReplicasStatusPruned(agent) || persisted == agent.Status.BusReplicas
}

// busReplicasStatusPruned reports a fresh record that the served CRD drops
// status.busReplicas (noteBusReplicasEcho), reprobed on the status.usage
// cadence.
func (r *PlatformAgentReconciler) busReplicasStatusPruned(agent *agentv1alpha1.PlatformAgent) bool {
	recorded, pruned := r.prunedBusReplicasStatus.Load(client.ObjectKeyFromObject(agent))
	return pruned && time.Since(recorded.(time.Time)) < usageStatusReprobeInterval
}

// noteBusReplicasEcho reads the server's copy back after a status write. The
// response is decoded into agent through a target-zeroing decoder (see
// noteUsageStatusEcho), so a field the served CRD does not know comes back 0
// although a count was written. Writing 0 says nothing either way.
func (r *PlatformAgentReconciler) noteBusReplicasEcho(agent *agentv1alpha1.PlatformAgent, written int32) {
	if written == 0 {
		return
	}
	key := client.ObjectKeyFromObject(agent)
	if agent.Status.BusReplicas == written {
		r.prunedBusReplicasStatus.Delete(key)
		return
	}
	r.prunedBusReplicasStatus.Store(key, time.Now())
}

// noteBusMigrationEcho reads status.busMigration back after a status write,
// as noteBusReplicasEcho does status.busReplicas: written says the write
// carried a run, and an echo without one is the served CRD pruning it.
func (r *PlatformAgentReconciler) noteBusMigrationEcho(agent *agentv1alpha1.PlatformAgent, written bool) {
	if !written {
		return
	}
	key := client.ObjectKeyFromObject(agent)
	if agent.Status.BusMigration != nil {
		r.prunedBusMigrationStatus.Delete(key)
		return
	}
	r.prunedBusMigrationStatus.Store(key, time.Now())
}

// busMigrationStatusPruned reports a record that the served CRD drops
// status.busMigration (noteBusMigrationEcho).
func (r *PlatformAgentReconciler) busMigrationStatusPruned(agent *agentv1alpha1.PlatformAgent) bool {
	_, pruned := r.prunedBusMigrationStatus.Load(client.ObjectKeyFromObject(agent))
	return pruned
}

// liveAgentSatisfies checks whether the uncached live object already satisfies pred.
// If it does, live status and ResourceVersion are adopted into agent (so subsequent
// deferred writers operate on the fresh version), and returns true. If the live object
// is from a different generation, adoption is refused.
func (r *PlatformAgentReconciler) liveAgentSatisfies(ctx context.Context, agent *agentv1alpha1.PlatformAgent, pred func(*agentv1alpha1.PlatformAgent) bool) bool {
	if r.APIReader == nil {
		return false
	}
	live := &agentv1alpha1.PlatformAgent{}
	if err := r.APIReader.Get(ctx, client.ObjectKeyFromObject(agent), live); err != nil {
		return false
	}
	if live.Generation == agent.Generation && pred(live) {
		agent.Status = *live.Status.DeepCopy()
		agent.ResourceVersion = live.ResourceVersion
		return true
	}
	return false
}

// updateStatusReady writes the agent's status and returns the phase it settled on, so
// the caller can decide whether the agent is still converging, and the requeue the
// A2A gateway's TASKS wait needs (0 for none; a2aGatewayTasksWaitMessage). otlpEndpoint, otlpSource,
// and netpolProfile are the resolved telemetry and network policy wiring; they are reported
// rather than derived because discovery is otherwise invisible to anyone reading the CR.
// a2a is what reconcileA2A found this pass: whether the
// provisioning Job is complete and what it is called, so the status write neither
// re-reads the Job nor re-renders it to learn its name.
func (r *PlatformAgentReconciler) updateStatusReady(ctx context.Context, agent *agentv1alpha1.PlatformAgent, otlpEndpoint, otlpSource string, netpolProfile netpolProfile, a2a a2aProvisionState) (string, time.Duration, error) {
	// One leader read for the whole pass: Ready (readSplitWorkloads) and the
	// TASKS-wait reason both ask, and should see the same holder.
	ctx = withA2AGatewayLeaderMemo(ctx)
	newDeploymentStatusName := ""
	newDeploymentStatusReadyReplicas := int32(0)
	newObservedVersion := ""
	var errWorkload error

	// Whether the gateway workload may still be running Pods from a revision
	// older than the template reconcileWorkload just applied. It qualifies the
	// VolumesDropped message below, which otherwise asserts a security
	// property of Pods the apply has not reached yet. Read off the object this
	// function already fetches, so it costs no extra API call.
	//
	// Two terms, because neither is sound alone. UpdatedReplicas < Replicas is
	// the direct reading -- Replicas counts every non-terminated Pod the
	// selector matches, UpdatedReplicas only those from the current revision --
	// but both are as of Status.ObservedGeneration, so immediately after an
	// apply they describe the previous template and can read equal while every
	// Pod is old. ObservedGeneration < Generation catches exactly that window.
	//
	// It over-reports on a workload that has only just been created: no Pods
	// exist, the status is zeroes, and the generation term holds until the
	// workload controller writes back. That is the safe direction, because the
	// clause weakens the condition's claim -- a spurious one under-claims the
	// drop rather than over-claiming it -- and it clears on the next pass.
	workloadRollIncomplete := rolloutNotKnownIncomplete

	if useStatefulSet(agent) {
		sts := &appsv1.StatefulSet{}
		errWorkload = r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name + "-gateway"}, sts)
		if errWorkload != nil && !errors.IsNotFound(errWorkload) {
			return "", 0, fmt.Errorf("failed to get StatefulSet for status update: %w", errWorkload)
		}
		if errWorkload == nil {
			newDeploymentStatusName = sts.Name
			newDeploymentStatusReadyReplicas = sts.Status.ReadyReplicas
			newObservedVersion = workloadObservedVersion(sts.Spec.Template.Spec.Containers)
			// The ordered roll has the same window: replicas > 1 over RWO
			// storage takes this path, and the StatefulSet controller replaces
			// Pods one at a time.
			workloadRollIncomplete = statefulSetRollIncomplete(sts)
		}
	} else {
		dep := &appsv1.Deployment{}
		errWorkload = r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name + "-gateway"}, dep)
		if errWorkload != nil && !errors.IsNotFound(errWorkload) {
			return "", 0, fmt.Errorf("failed to get Deployment for status update: %w", errWorkload)
		}
		if errWorkload == nil {
			newDeploymentStatusName = dep.Name
			newDeploymentStatusReadyReplicas = dep.Status.ReadyReplicas
			newObservedVersion = workloadObservedVersion(dep.Spec.Template.Spec.Containers)
			workloadRollIncomplete = deploymentRollIncomplete(dep)
		}
	}

	// Fetch actual PVC
	pvc := &corev1.PersistentVolumeClaim{}
	errPVC := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name + "-data"}, pvc)
	if errPVC != nil && !errors.IsNotFound(errPVC) {
		return "", 0, fmt.Errorf("failed to get PVC for status update: %w", errPVC)
	}
	newStorageStatusBound := false
	if errPVC == nil {
		newStorageStatusBound = (pvc.Status.Phase == corev1.ClaimBound)
	}

	// Fetch actual Service
	svc := &corev1.Service{}
	errSvc := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name}, svc)
	if errSvc != nil && !errors.IsNotFound(errSvc) {
		return "", 0, fmt.Errorf("failed to get Service for status update: %w", errSvc)
	}
	newServiceStatusEndpoint := ""
	newAddress := ""
	if errSvc == nil {
		newServiceStatusEndpoint = fmt.Sprintf("http://%s.%s.svc.cluster.local:8642", svc.Name, svc.Namespace)
		newAddress = fmt.Sprintf("%s.%s.svc.cluster.local", svc.Name, svc.Namespace)
	}

	// The workloads the gateway's own readiness does not cover. Read before the phase
	// is decided, because Ready is a claim about every one of them and not about the
	// gateway alone.
	splitWorkloads, a2aGatewayMsg, errSplit := r.readSplitWorkloads(ctx, agent, a2a)
	if errSplit != nil {
		return "", 0, errSplit
	}
	notReady := make([]string, 0, len(splitWorkloads))
	brokerNotReady := false
	var splitRecheck time.Duration
	for _, w := range splitWorkloads {
		if w.recheck > 0 && (splitRecheck == 0 || w.recheck < splitRecheck) {
			splitRecheck = w.recheck
		}
		if w.ready == 0 {
			entry := fmt.Sprintf("%s %s", w.kind, w.name)
			if w.detail != "" {
				entry += " " + w.detail
			}
			notReady = append(notReady, entry)
			if w.name == credentialBrokerName(agent) {
				brokerNotReady = true
			}
		}
	}

	// Determine Phase and Condition
	newPhase := provisioningPhase
	condStatus := metav1.ConditionFalse
	condReason := "Provisioning"
	condMsg := "Waiting for deployment replicas to be ready"
	switch {
	case errWorkload == nil && newDeploymentStatusReadyReplicas > 0 && len(notReady) == 0:
		newPhase = readyPhase
		condStatus = metav1.ConditionTrue
		condReason = "Reconciled"
		condMsg = "Gateway, shell sandbox and credential broker are all ready"
		condMsg = "Gateway, shell sandbox, credential broker, NATS, auth callout, bus provisioning and A2A gateway are all ready"
		// A quorum serves, so Ready stands, but a server short of
		// the configured count is a bus one failure from an outage
		// and is said here: the pod scan below does not run on a
		// Ready pass.
		if note := r.a2aNATSShortNote(ctx, agent); note != "" {
			condMsg += ". " + note
		}
	case errWorkload == nil:
		// The bucket question the scan asks is "has this install ever
		// provisioned the bus", not "did this pass watch the Job finish".
		// a2a.done is only the latter: the Job carries a 24h
		// TTLSecondsAfterFinished and a spec-digested name, so it is reaped
		// daily and re-rendered on any operator upgrade that changes the
		// digest, and done is false for the whole re-run while the bucket
		// has existed the entire time. busProvisioned is the sticky record
		// of the first completion, and the disjunction is the same one
		// readSplitWorkloads and wantBusProvisioned already use.
		if phaseOverride, reasonOverride, msgOverride := r.getDeploymentStatusDetails(ctx, agent, a2a.done || busProvisioned(agent)); reasonOverride != "Provisioning" {
			newPhase = phaseOverride
			condReason = reasonOverride
			condMsg = msgOverride
		} else if scaleToZeroRequested(agent.Spec.Deployment) && newDeploymentStatusReadyReplicas == 0 {
			// A gateway at zero because the spec asked for it. After the pod
			// scan, so a fault in the workloads that keep running (the shell
			// sandbox, the broker, the A2A stack) still reads Degraded; before
			// the start-up wait, which is what this install is not. Only once
			// the scale-down converged: a replica still serving is still Ready,
			// and the first arm has said so.
			newPhase = pausedPhase
			condReason = reasonScaledToZero
			condMsg = scaledToZeroMessage
			if len(notReady) > 0 {
				// The arm below never reaches a paused install (it needs a
				// gateway replica), so the not-ready list is named here, as
				// it would be there, rather than hidden behind the pause.
				condMsg = fmt.Sprintf(scaledToZeroNotReadyMsgFmt, strings.Join(notReady, " and "))
			}
		} else if newDeploymentStatusReadyReplicas > 0 && len(notReady) > 0 {
			// The gateway is up and the pod scan found no fault to name, so the
			// generic "waiting for replicas" message would point at the one
			// workload that is fine. Say which of the other two is missing.
			condMsg = fmt.Sprintf("Waiting for %s to become ready", strings.Join(notReady, " and "))
			if brokerNotReady {
				condMsg += credentialBrokerDownMessageSuffix
				if googleChatEnabled(agent) {
					condMsg += credentialBrokerDownChatMessageSuffix
				}
			}
		}
	}

	gitRepoErr := error(nil)
	if agent.Spec.Integration != nil {
		gitRepoErr = agent.Spec.Integration.ValidateGit()
	}

	managedReposErr := error(nil)
	var minterHeld []string
	var minterPlan minterPolicyPlan
	minterPlanOK := false
	if gitRepoErr == nil {
		cmName := agent.Name + gitopsStateConfigMapSuffix
		cm := &corev1.ConfigMap{}
		if err := r.Get(ctx, client.ObjectKey{Name: cmName, Namespace: agent.Namespace}, cm); err == nil {
			if raw, ok := cm.Data[managedReposConfigMapKey]; ok && strings.TrimSpace(raw) != "" {
				if _, err := parseManagedRepos(raw); err != nil {
					managedReposErr = err
				}
			}
			if managedReposErr == nil {
				minterHeld = r.minterHeldEntries(ctx, agent, cm.Data[gitopsStateManagedReposKey], cm.Data[gitopsStateContextReposKey], cm.Data[gitopsStateProjectReposKey])
				minterPlan, minterPlanOK = r.minterPolicyPlanForStatus(ctx, agent, cm.Data[gitopsStateManagedReposKey], cm.Data[gitopsStateContextReposKey], cm.Data[gitopsStateProjectReposKey])
			}
		}
	}

	// The A2A gateway still waiting for TASKS on a provisioned bus
	// (a2aGatewayTasksWaitMessage): read once per pass, only while that
	// Deployment is short of ready replicas and the bus is up. The requeue
	// it needs goes back to Reconcile with the phase, so the pass that
	// writes the reason is scheduled without a second read.
	a2aTasksWaitMsg, a2aTasksWaitRequeue := r.a2aGatewayTasksWaitMessage(ctx, agent)
	// The A2A gateway leader's recheck rides the same returned requeue: both
	// are reads of pods and a Lease that send the operator no event.
	if splitRecheck > 0 && (a2aTasksWaitRequeue <= 0 || splitRecheck < a2aTasksWaitRequeue) {
		a2aTasksWaitRequeue = splitRecheck
	}

	degradedStatus := metav1.ConditionFalse
	degradedReason := ""
	// The Degraded message is the Ready one unless a branch says otherwise.
	degradedMsg := ""
	if gitRepoErr != nil {
		newPhase = degradedPhase
		condStatus = metav1.ConditionFalse
		// The reason string stays InvalidGitRepoURL: it is on the status of
		// running resources and in tests, and renaming it would be a second,
		// unrelated break. The message names the declaration rather than the
		// two fields only the deprecated alias has.
		condReason = conditionReasonInvalidGitRepoURL
		degradedReason = conditionReasonInvalidGitRepoURL
		// Not "GitOps disabled": with the lists, every entry validation
		// accepts is still seeded, the gitops repository included. Two kinds
		// of withheld entry are not in the problem list, so the message names
		// them: the repositories on a refused forge, and the managed ones
		// while the gitops repository is refused.
		withheld := ""
		if resolved, err := agent.Spec.Integration.ResolveGit(); err == nil {
			if n := len(resolved.OnRefusedForge()); n == 1 {
				withheld += ", nor is the repository on a refused forge"
			} else if n > 1 {
				withheld += fmt.Sprintf(", nor are the %d repositories on a refused forge", n)
			}
			if gitopsRefusalWithholdsManaged(resolved) {
				withheld += ", and no managed repository is seeded while the gitops repository is refused, since the agent reads the first managed_repos entry as its GitOps repository"
			}
		}
		condMsg = fmt.Sprintf("Invalid git integration (%s); the refused entries are not seeded%s. Admission webhook will reject updates to this resource until corrected", gitProblemList(gitRepoErr), withheld)
		degradedStatus = metav1.ConditionTrue
	} else if managedReposErr != nil {
		newPhase = degradedPhase
		condStatus = metav1.ConditionFalse
		condReason = conditionReasonCorruptManagedRepos
		degradedReason = conditionReasonCorruptManagedRepos
		condMsg = fmt.Sprintf("Corrupt %s in ConfigMap %s%s (%s); GitOps disabled", managedReposConfigMapKey, agent.Name, gitopsStateConfigMapSuffix, managedReposErr.Error())
		degradedStatus = metav1.ConditionTrue
	} else if len(minterHeld) > 0 {
		// Degraded only: the agent runs and every readable repository still
		// gets its policy, so Ready and the phase keep what the workload says.
		degradedStatus = metav1.ConditionTrue
		degradedReason = conditionReasonMinterPruningHeld
		degradedMsg = minterHeldMessage(agent.Name+gitopsStateConfigMapSuffix, minterHeld)
	} else if minterPlanOK && minterPlan.overLimit() {
		// Degraded only, as the held minter entry above: every repository
		// that has a policy still mints, and the ones withheld cannot, which
		// is lost function, so it ranks with the held entries, below them.
		degradedStatus = metav1.ConditionTrue
		degradedReason = conditionReasonMinterPolicyOverLimit
		degradedMsg = minterPolicyOverLimitMessage(minterPlan)
	} else if busStreams := busStreamsMissingCondition(agent); busStreams != nil {
		// Degraded only, as the held minter entry above: the bus-stream
		// poller owns BusStreamsPresent and the recovery
		// (platformagent_a2a_bus_streams.go); this names the loss on the
		// condition a reader looks at first. Ahead of the resource
		// refusals, because it reports lost function.
		degradedStatus = metav1.ConditionTrue
		degradedReason = conditionReasonA2ABusStreamsMissing
		degradedMsg = busStreams.Message
	} else if a2aTasksWaitMsg != "" {
		// Degraded only, as the held minter entry above: Ready and the phase
		// keep what the workload says (Provisioning, naming the gateway), and
		// this says why the wait is not provisioning's. It reports lost
		// function, so it ranks above the resource refusals below; a
		// confirmed loss of the streams (A2ABusStreamsMissing, #5474) ranks
		// above it.
		degradedStatus = metav1.ConditionTrue
		degradedReason = conditionReasonA2AGatewayWaitingForTasks
		degradedMsg = a2aTasksWaitMsg
	} else if slackFailed := slackConnectionFailedCondition(agent); slackFailed != nil {
		// Degraded only, as A2ABusStreamsMissing and A2AGatewayWaitingForTasks
		// above: Ready and the phase keep what the workloads say so an
		// external Slack outage does not drop the console, A2A doors, or
		// gateway PodDisruptionBudget, while broken Slack auth.test / Socket
		// Mode connectivity surfaces clearly on Degraded.
		degradedStatus = metav1.ConditionTrue
		degradedReason = conditionReasonSlackConnectionFailed
		degradedMsg = slackFailed.Message
	} else if outside := busMetaOutsideCondition(agent); outside != nil {
		// Degraded only, as the poller reasons above: the bus-stream poller
		// owns A2ABusServersCurrent (platformagent_a2a_bus_meta_poll.go).
		// Lost redundancy rather than lost function, since the other
		// servers hold every stream's quorum, so it ranks below the reasons
		// above and above the resource refusals, which leave workloads on
		// defaults that still serve.
		degradedStatus = metav1.ConditionTrue
		degradedReason = conditionReasonA2ABusServerOutsideMetaGroup
		degradedMsg = outside.Message
	} else if a2a.busVersion.reason == a2aBusVersionReasonHopStuck {
		// The bus version walk stopped on a hop (#8031): the bus serves on a
		// version upstream supports, so it ranks with the meta group's lost
		// redundancy, below it, and above the resource refusals.
		degradedStatus = metav1.ConditionTrue
		degradedReason = conditionReasonA2ABusVersionHopStuck
		degradedMsg = a2a.busVersion.message
	} else if reason, msg := specResourceDegraded(agent); reason != "" {
		// The spec's resource, exec-tier, and admission refusals, last: the
		// resource and exec checks leave workloads at the operator's defaults,
		// InvalidKanbanAdmission keeps rendering the resolved budget (so a low
		// resource limit never spawns into OOM), and the reasons above report
		// lost function and must not be masked by them (specResourceDegraded).
		degradedStatus = metav1.ConditionTrue
		degradedReason = reason
		degradedMsg = msg
	}
	if degradedMsg == "" {
		degradedMsg = condMsg
	}

	// Cluster event ingestion, reported only while it is switched off. A
	// permanently-present condition would have to read True on every healthy
	// install, and True here could only ever mean "the operator asked for a
	// watcher" — it is not a liveness check, and a watcher that dies leaves the
	// pod Ready with nothing to show for it. Claiming otherwise on every CR is
	// worse than saying nothing, so the condition exists only in the state that
	// is genuinely worth reporting: somebody pressed the emergency stop.
	eventWatcherOn := eventWatcherEnabled(agent)
	existingWatcherCond := meta.FindStatusCondition(agent.Status.Conditions, eventWatcherConditionType)
	// Message is compared alongside Status and Reason, as the Ready and Degraded
	// terms below do. Reason is a constant here, so the only way the text can
	// differ is a release that rewords eventWatcherDisabledMessage — and that
	// message is the recovery instruction a reader gets from `kubectl describe`.
	// Leaving it out would freeze the previous release's wording on every
	// install still holding the stop, since nothing else about them changes.
	eventWatcherUnchanged := (eventWatcherOn && existingWatcherCond == nil) ||
		(!eventWatcherOn && existingWatcherCond != nil && existingWatcherCond.Status == metav1.ConditionFalse &&
			existingWatcherCond.Reason == eventWatcherDisabledReason && existingWatcherCond.Message == eventWatcherDisabledMessage)

	// A hostPath volume the render left out of the Pod template, reported
	// while the spec still carries one and absent otherwise. Message is
	// compared for the same reason EventWatcher's is: it names the entries,
	// and an edit that swaps one hostPath for another has to change what the
	// CR says. workloadRollIncomplete rides in the same string, so the
	// comparison covers it without a term of its own -- a roll finishing is
	// one status write, not a write per pass (#1392).
	attachedPluginVols := attachedPluginVolumesFrom(ctx)
	hostPathDroppedMsg := hostPathDroppedMessage(agent, workloadRollIncomplete, attachedPluginVols)
	hostPathDroppedUnchanged := hostPathDroppedConditionCurrent(agent, hostPathDroppedMsg, attachedPluginVols)
	// ContainersDropped, on the same terms: the CR containers the render left
	// out under an operator container's name (#9120).
	attachedStaging := attachedPluginStagingFrom(ctx)
	containersDroppedMsg := containersDroppedMessage(agent, attachedStaging)
	containersDroppedUnchanged := containersDroppedConditionCurrent(agent, containersDroppedMsg, attachedStaging)
	// A full pass: no failure means a clean one, so the condition goes.
	profileNamespaceMsg := profileNamespaceFailuresFrom(ctx).message()
	profileNamespaceUnchanged := profileNamespaceConditionCurrent(agent, profileNamespaceMsg, true)
	// Foreign pod-template fields, on the same terms: what this pass found,
	// cleared by a full pass that found none. A Deployment the pass didn't
	// apply is looked at again first, so its fields aren't cleared unseen.
	r.recheckUnappliedForeignTemplateFields(ctx, agent)
	foreignFieldsMsg := foreignTemplateFieldsFrom(ctx).message()
	foreignFieldsUnchanged := foreignTemplateFieldsConditionCurrent(agent, foreignFieldsMsg, true)
	// The cluster's other PlatformAgents, as this pass read them.
	peers := platformAgentPeersFrom(ctx)
	singlePlatformAgentUnchanged := singlePlatformAgentConditionCurrent(agent, peers)
	// A held broker handoff, on the same terms: what this pass held, cleared
	// by a full pass that held nothing.
	handoffHeldMsg := credentialProxyHandoffHeldFrom(ctx).message()
	handoffHeldUnchanged := credentialProxyHandoffHeldConditionCurrent(agent, handoffHeldMsg, true)

	// The replica cap, the same class: present while the spec asks for more
	// gateway replicas than the render runs, absent otherwise, and compared on
	// its message so a changed count is one write.
	replicasLimitedMsg := replicasLimitedMessage(agent)
	replicasLimitedUnchanged := replicasLimitedConditionCurrent(agent, replicasLimitedMsg)
	// MinterPolicyNearLimit, the same class: present while the minter policy
	// ConfigMap is near a size limit, compared on its message.
	// A pass that cannot read the minter policy ConfigMap leaves it as it is.
	minterNearLimitMsg, minterNearLimitKnown := r.minterPolicyNearLimitStatus(ctx, agent, minterPlan, minterPlanOK)
	minterNearLimitUnchanged := !minterNearLimitKnown || minterPolicyNearLimitConditionCurrent(agent, minterNearLimitMsg)
	// WriteTokenUnavailable, the same class: present while a github.com
	// repository that the agent writes to gets no write token for a setup
	// cause. A pass that cannot tell leaves it as it is.
	writeToken := r.writeTokenUnavailableStatus(ctx, agent)
	writeTokenUnchanged := writeTokenUnavailableConditionCurrent(agent, writeToken)
	execReady := r.readCredentialProxyExecReady(ctx, agent)
	execReadyUnchanged := credentialProxyExecReadyCurrent(agent, execReady)

	// The home-channel advisory, from the spec and the record this pass read,
	// compared on its message for the same reason EventWatcher's is.
	homeChannelUnsetMsg := homeChannelUnsetMessage(agent, a2a.homeRecord)
	homeChannelUnsetUnchanged := homeChannelUnsetConditionCurrent(agent, homeChannelUnsetMsg)
	// Its counterpart for the install with no chat platform, same shape.
	noChatPlatformMsgNow := noChatPlatformMsg(agent)
	noChatPlatformUnchanged := noChatPlatformConditionCurrent(agent, noChatPlatformMsgNow)
	// The sandbox image pin, the same class: from the spec and the operator's
	// own image, compared on its message.
	sandboxPinnedMsg := shellSandboxImagePinnedMsg(agent)
	sandboxPinnedUnchanged := shellSandboxImagePinnedConditionCurrent(agent, sandboxPinnedMsg)

	// The retired conversion refusal an earlier operator may have left.
	conversionRefusedUnchanged := retiredConversionRefusedAbsent(agent)
	busMigratingUnchanged := busMigratingConditionCurrent(agent)

	// The A2AGateway condition, same class as EventWatcher and for the same
	// reason it needs its own term: on an upgraded install, the way back
	// from dark can leave the Ready phase and message exactly as they were
	// (another workload holding Provisioning both times), and without a term
	// here the early return below would keep a legacy NoChatBackend, or a
	// WaitingForReplica, condition on a CR whose gateway is running.
	a2aGatewayUnchanged := a2aGatewayConditionCurrent(agent, a2aGatewayMsg)

	// The provisioned-once record, same shape (wantBusProvisioned).
	busProvisionedWanted := wantBusProvisioned(agent, a2a)
	busProvisionedUnchanged := busProvisionedConditionCurrent(agent, busProvisionedWanted)
	// The supervisor-form latch (#5301), same shape: computed here so a
	// settled pass that reaches the switch still writes it.
	profileSupervisorFormUnchanged := profileSupervisorFormConditionCurrent(agent, a2a.profileSupervisorFormLatch, a2a.profileSupervisorFormHeldBy)
	// The verifier term has to be computed here, with the others, rather than
	// read at the write below: the early return a few lines down is what
	// decides whether there is a write at all. Left out of the check, the
	// condition is only ever written on a pass that some *other* status change
	// already dirtied -- so on a settled Ready install, the one state it exists
	// to report (verifier loses its last replica, nothing else moves) never
	// reaches status, and the recovery never clears it. That is the shape the
	// A2AGateway and BusProvisioned terms above are in, and for the same
	// reason.
	verifierNotReady, verifierKnown := r.a2aVerifierNotReady(ctx, agent)
	a2aVerifierUnchanged := a2aVerifierConditionCurrent(agent, verifierNotReady, verifierKnown)
	a2aMCPServerUnchanged := a2aMCPIdentityConditionCurrent(agent, a2a.mcpNotRendered)
	a2aCalloutStalledUnchanged := a2aCalloutStalledConditionCurrent(agent, a2a.calloutStalled)
	a2aBusImageHeldUnchanged := a2aBusImageHeldConditionCurrent(agent, a2a.busImageHeld)
	a2aBusVersionUnchanged := a2aBusVersionConditionCurrent(agent, a2a.busVersion)
	a2aProvisionRetryingUnchanged := a2aProvisionRetryingConditionCurrent(agent, a2a.provisionRetrying)
	a2aBusMetaUnchanged := a2aBusMetaConditionCurrent(agent, a2a.busMeta)
	identityMapAppliedUnchanged := a2aIdentityMapAppliedConditionCurrent(agent, a2a.calloutMap)
	scopeResolvedUnchanged := scopeResolvedConditionCurrent(agent, a2a.scopeCondition) &&
		scopeClustersListedConditionCurrent(agent, a2a.scopeClustersCondition)
	tierPermissionsUnchanged := tierPermissionsConditionCurrent(agent, a2a.tierPermissions)
	builtinSchedulesUnchanged := builtinSchedulesConditionCurrent(agent, a2a.builtinSchedulesCondition)
	gatewayElected := gatewayElectedImage(agent, a2a.gatewayElected)
	gatewayElectedUnchanged := gatewayElectedConditionCurrent(agent, gatewayElected)

	// A data claim its StorageClass cannot expand, from what growDataClaim
	// recorded on this pass, compared on its message like VolumesDropped.
	dataVolumeMsg, dataVolumeKnown := r.dataVolumeExpansionMessage(agent)
	dataVolumeExpansionUnchanged := dataVolumeExpansionConditionCurrent(agent, dataVolumeMsg, dataVolumeKnown)

	existingCond := meta.FindStatusCondition(agent.Status.Conditions, "Ready")
	existingDegradedCond := meta.FindStatusCondition(agent.Status.Conditions, "Degraded")
	// A Degraded/RBACIncomplete condition is reportRBACSkew's, and this function
	// leaves it in place below; it must count as unchanged here too, or every
	// pass under an out-of-date ClusterRole writes status, re-enqueues itself
	// through the unfiltered PlatformAgent watch, and reconciles continuously.
	rbacDegradedPreserved := degradedStatus == metav1.ConditionFalse && existingDegradedCond != nil &&
		existingDegradedCond.Reason == reasonRBACIncomplete
	degradedUnchanged := (degradedStatus == metav1.ConditionFalse && existingDegradedCond == nil) || rbacDegradedPreserved ||
		(degradedStatus == metav1.ConditionTrue && existingDegradedCond != nil && existingDegradedCond.Status == metav1.ConditionTrue && existingDegradedCond.Reason == degradedReason && existingDegradedCond.Message == degradedMsg)

	// From the spec alone, so it is resolved here rather than passed in like the
	// telemetry and policy results, which take a discovery to produce.
	newActiveInterfaces := resolveActiveInterfaces(agent)

	// The install's default model, read from its LiteLLM config, with the reasoning
	// effort its entry states (empty on a found read when it states none). A negative
	// clears every field; a failed read keeps what the status carries, so a transient
	// error never blanks it. While the served CRD prunes the block the write is held
	// like activeInterfaces; while it prunes the effort alone, only a write that would
	// change nothing the CRD keeps is held (inferencePairUnchanged).
	newInference := agent.Status.Inference
	switch model, read := r.readInferenceModel(ctx, agent); read {
	case inferenceReadFound:
		newInference = &agentv1alpha1.InferenceStatus{Provider: model.Provider, Model: model.Model, ReasoningEffort: model.ReasoningEffort}
	case inferenceReadNegative:
		newInference = &agentv1alpha1.InferenceStatus{}
	}
	inferenceUnchanged := inferenceStatusEqual(agent.Status.Inference, newInference) ||
		(r.inferencePruned(agent) && inferencePairUnchanged(agent.Status.Inference, newInference))

	resolvedUniverseDomain, universeDomainSource := r.resolvedUniverseDomainPair(ctx, agent)
	universeDomainUnchanged := r.universeDomainPruned(agent) ||
		(agent.Status.ResolvedUniverseDomain == resolvedUniverseDomain &&
			agent.Status.UniverseDomainSource == universeDomainSource)
	effectiveDomain := resolvedUniverseDomain
	if effectiveDomain == "" {
		effectiveDomain = effectiveUniverseDomain(agent)
	}
	externalEgressMsg := externalModelEgressMessage(effectiveDomain, newInference)
	externalEgressUnchanged := externalModelEgressConditionCurrent(agent, externalEgressMsg)

	// Check if anything actually changed. The generation is in the list so that
	// a spec edit which changes nothing derived here still gets one write:
	// without it the status would keep describing the previous generation and
	// a reader could not tell that the operator had seen the new one (#534).
	// The witness is the Ready condition's observedGeneration rather than the
	// top-level field, deliberately: the two are written together, but a CRD
	// that predates status.observedGeneration prunes the top-level copy on
	// every write while the condition's has always been in the schema. Keyed
	// on the pruned copy, an operator rolled ahead of its CRD would write on
	// every pass, and each write wakes the next through the unfiltered watch.
	if agent.Status.Phase == newPhase &&
		(r.observedVersionPruned(agent) || agent.Status.ObservedVersion == newObservedVersion) &&
		agent.Status.DeploymentStatus.Name == newDeploymentStatusName &&
		agent.Status.DeploymentStatus.ReadyReplicas == newDeploymentStatusReadyReplicas &&
		agent.Status.StorageStatus.Bound == newStorageStatusBound &&
		agent.Status.ServiceStatus.Endpoint == newServiceStatusEndpoint &&
		agent.Status.Address == newAddress &&
		agent.Status.Telemetry.OTLPEndpoint == otlpEndpoint &&
		agent.Status.Telemetry.OTLPEndpointSource == otlpSource &&
		networkPolicyStatusUnchanged(agent.Status.NetworkPolicy, netpolProfile) &&
		(r.usageStatusPruned(agent) || slices.Equal(agent.Status.Usage.ActiveInterfaces, newActiveInterfaces)) &&
		inferenceUnchanged &&
		universeDomainUnchanged &&
		externalEgressUnchanged &&
		degradedUnchanged &&
		eventWatcherUnchanged &&
		homeChannelUnsetUnchanged &&
		conversionRefusedUnchanged &&
		busMigratingUnchanged && busMigrationStatusCurrent(agent, a2a) &&
		noChatPlatformUnchanged &&
		sandboxPinnedUnchanged &&
		hostPathDroppedUnchanged &&
		containersDroppedUnchanged &&
		profileNamespaceUnchanged &&
		foreignFieldsUnchanged &&
		singlePlatformAgentUnchanged &&
		handoffHeldUnchanged &&
		replicasLimitedUnchanged &&
		minterNearLimitUnchanged &&
		writeTokenUnchanged &&
		execReadyUnchanged &&
		a2aGatewayUnchanged &&
		busProvisionedUnchanged && profileSupervisorFormUnchanged &&
		r.busReplicasStatusCurrent(agent, a2a.busReplicasPersisted) &&
		a2aVerifierUnchanged && a2aMCPServerUnchanged && a2aCalloutStalledUnchanged && a2aBusImageHeldUnchanged && a2aBusVersionUnchanged && a2aProvisionRetryingUnchanged && a2aBusMetaUnchanged && identityMapAppliedUnchanged && scopeResolvedUnchanged && tierPermissionsUnchanged && builtinSchedulesUnchanged &&
		gatewayElectedUnchanged &&
		dataVolumeExpansionUnchanged &&
		existingCond != nil && existingCond.Status == condStatus && existingCond.Reason == condReason && existingCond.Message == condMsg &&
		existingCond.ObservedGeneration == agent.Generation {
		return newPhase, a2aTasksWaitRequeue, nil
	}

	// Apply updates
	agent.Status.Phase = newPhase
	agent.Status.ObservedGeneration = agent.Generation
	agent.Status.ObservedVersion = newObservedVersion
	agent.Status.DeploymentStatus.Name = newDeploymentStatusName
	agent.Status.DeploymentStatus.ReadyReplicas = newDeploymentStatusReadyReplicas
	agent.Status.StorageStatus.Bound = newStorageStatusBound
	agent.Status.ServiceStatus.Endpoint = newServiceStatusEndpoint
	agent.Status.Address = newAddress
	agent.Status.Telemetry.OTLPEndpoint = otlpEndpoint
	agent.Status.Telemetry.OTLPEndpointSource = otlpSource
	agent.Status.NetworkPolicy.Generated = netpolProfile.Generated
	agent.Status.NetworkPolicy.DNSClusterIPs = append([]string(nil), netpolProfile.DNSClusterIPs...)
	agent.Status.NetworkPolicy.DNSClusterIPsSource = netpolProfile.DNSSource
	agent.Status.NetworkPolicy.MetadataDaemonIP = netpolProfile.MetadataDaemonIP
	agent.Status.NetworkPolicy.MetadataDaemonPort = netpolProfile.MetadataDaemonPort
	agent.Status.NetworkPolicy.MetadataDaemonIPSource = netpolProfile.MetadataDaemonSource
	// The one usage field this writer owns. The counters beside it are carried
	// through as read: Update sends the whole status, so leaving them alone
	// here is what keeps them intact once something does write them.
	agent.Status.Usage.ActiveInterfaces = newActiveInterfaces
	agent.Status.Inference = newInference
	agent.Status.ResolvedUniverseDomain = resolvedUniverseDomain
	agent.Status.UniverseDomainSource = universeDomainSource

	now := metav1.Now()
	agent.Status.LastReconcileTime = &now

	condition := metav1.Condition{
		Type:               "Ready",
		Status:             condStatus,
		Reason:             condReason,
		Message:            condMsg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	}
	meta.SetStatusCondition(&agent.Status.Conditions, condition)

	if degradedStatus == metav1.ConditionTrue {
		degradedCond := metav1.Condition{
			Type:               "Degraded",
			Status:             metav1.ConditionTrue,
			Reason:             degradedReason,
			Message:            degradedMsg,
			ObservedGeneration: agent.Generation,
			LastTransitionTime: now,
		}
		meta.SetStatusCondition(&agent.Status.Conditions, degradedCond)
	} else if degraded := meta.FindStatusCondition(agent.Status.Conditions, degradedConditionType); degraded != nil && degraded.Reason != reasonRBACIncomplete {
		// A Degraded/RBACIncomplete condition is reportRBACSkew's to clear, on
		// the pass where the probe comes back clean; a Ready workload does not
		// mean the ClusterRole caught up with the image.
		meta.RemoveStatusCondition(&agent.Status.Conditions, degradedConditionType)
	}

	if eventWatcherOn {
		meta.RemoveStatusCondition(&agent.Status.Conditions, eventWatcherConditionType)
	} else {
		meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
			Type:               eventWatcherConditionType,
			Status:             metav1.ConditionFalse,
			Reason:             eventWatcherDisabledReason,
			Message:            eventWatcherDisabledMessage,
			ObservedGeneration: agent.Generation,
			LastTransitionTime: now,
		})
	}

	setHomeChannelUnsetCondition(agent, homeChannelUnsetMsg, now)
	meta.RemoveStatusCondition(&agent.Status.Conditions, a2aBusConversionRefusedConditionType)
	setBusMigratingCondition(agent, now)
	setNoChatPlatformCondition(agent, noChatPlatformMsgNow, now)
	setShellSandboxImagePinnedCondition(agent, sandboxPinnedMsg, now)
	setHostPathDroppedCondition(agent, hostPathDroppedMsg, now, attachedPluginVols)
	setContainersDroppedCondition(agent, containersDroppedMsg, now, attachedStaging)
	setProfileNamespaceCondition(agent, profileNamespaceMsg, true, now)
	setSinglePlatformAgentCondition(agent, peers, now)
	setForeignTemplateFieldsCondition(agent, foreignFieldsMsg, true, now)
	setCredentialProxyHandoffHeldCondition(agent, handoffHeldMsg, true, now)
	setReplicasLimitedCondition(agent, replicasLimitedMsg, now)
	if minterNearLimitKnown {
		setMinterPolicyNearLimitCondition(agent, minterNearLimitMsg, now)
	}
	setWriteTokenUnavailableCondition(agent, writeToken, now)
	setCredentialProxyExecReadyCondition(agent, execReady, now)

	setA2AGatewayCondition(agent, a2aGatewayMsg, now)
	setBusProvisionedCondition(agent, busProvisionedWanted, a2a.jobName, now)
	setProfileSupervisorFormCondition(agent, a2a.profileSupervisorFormLatch, a2a.profileSupervisorFormHeldBy, now)
	setA2AVerifierCondition(agent, verifierNotReady, verifierKnown, now)
	setA2AMCPIdentityCondition(agent, a2a.mcpNotRendered, now)
	setA2ACalloutStalledCondition(agent, a2a.calloutStalled, now)
	setA2ABusImageHeldCondition(agent, a2a.busImageHeld, now)
	setA2ABusVersionCondition(agent, a2a.busVersion, now)
	retryingRose := setA2AProvisionRetryingCondition(agent, a2a.provisionRetrying, now)
	setA2ABusMetaCondition(agent, a2a.busMeta, now)
	setA2AIdentityMapAppliedCondition(agent, a2a.calloutMap, now)
	setScopeResolvedCondition(agent, a2a.scopeCondition, now)
	setScopeClustersListedCondition(agent, a2a.scopeClustersCondition, now)
	setTierPermissionsCondition(agent, a2a.tierPermissions, now)
	setBuiltinSchedulesCondition(agent, a2a.builtinSchedulesCondition, now)
	setGatewayElectedCondition(agent, gatewayElected, now)
	setDataVolumeExpansionCondition(agent, dataVolumeMsg, dataVolumeKnown, now)
	setExternalModelEgressCondition(agent, externalEgressMsg, now)

	writtenBusReplicas, wroteBusMigration := agent.Status.BusReplicas, agent.Status.BusMigration != nil
	// Copied before the write: decoding the response may reuse the pointer's target.
	var wroteInference *inferenceModel
	if newInference != nil {
		wroteInference = &inferenceModel{Provider: newInference.Provider, Model: newInference.Model, ReasoningEffort: newInference.ReasoningEffort}
	}
	if err := r.Status().Update(ctx, agent); err != nil {
		return newPhase, a2aTasksWaitRequeue, err
	}
	r.noteProvisionRetrying(agent, retryingRose, a2a.provisionRetrying)
	r.noteUsageStatusEcho(ctx, agent, newActiveInterfaces)
	r.noteBusReplicasEcho(agent, writtenBusReplicas)
	r.noteBusMigrationEcho(agent, wroteBusMigration)
	r.noteInferenceEcho(ctx, agent, wroteInference)
	r.noteUniverseDomainEcho(ctx, agent, resolvedUniverseDomain, universeDomainSource)
	r.noteObservedVersionEcho(ctx, agent, newObservedVersion)
	return newPhase, a2aTasksWaitRequeue, nil
}

// heldUsageFields is the usage gauges' view of the served-CRD skew for one
// CR: nil when nothing is held; every exported field when the whole block is
// pruned (prunedUsageStatus, at any age) or the block reads entirely empty,
// which is a pruned status before this process records it; else the fields
// whose own record is held (prunedNewerFields, at any age), which a CRD at an
// intermediate schema prunes while it serves the rest. Age is the writers'
// reprobe gate, not this one: a sample must not lapse into zero with it.
func (r *PlatformAgentReconciler) heldUsageFields(agent *agentv1alpha1.PlatformAgent) map[string]bool {
	if _, pruned := r.prunedUsageStatus.Load(client.ObjectKeyFromObject(agent)); pruned || usageBlockEmpty(&agent.Status.Usage) {
		return usageExportFieldSet(nil)
	}
	r.prunedNewerFieldsMu.Lock()
	defer r.prunedNewerFieldsMu.Unlock()
	records := r.prunedNewerFields[usagePollKey(agent)]
	if len(records) == 0 {
		return nil
	}
	held := map[string]bool{}
	for record := range records {
		for _, field := range usageExportFieldsOfRecord(record) {
			held[field] = true
		}
	}
	return held
}

// usageStatusPruned reports whether the served CRD has been seen to drop
// status.usage for this CR within the last usageStatusReprobeInterval (see
// prunedUsageStatus on the reconciler). A stale record reads false, which is
// what makes the next pass probe.
func (r *PlatformAgentReconciler) usageStatusPruned(agent *agentv1alpha1.PlatformAgent) bool {
	recorded, pruned := r.prunedUsageStatus.Load(client.ObjectKeyFromObject(agent))
	if !pruned {
		return false
	}
	return time.Since(recorded.(time.Time)) < usageStatusReprobeInterval
}

// noteUsageStatusEcho reads the server's copy of the status back after the
// Ready writer's write. controller-runtime decodes the response into agent
// through a decoder that zeroes the target first (apiutil's target-zeroing
// decoder), so a status.usage the served CRD does not know comes back empty
// although a non-empty list was just written — a merging decoder would leave
// the written list in place and this check would never fire. A resolved list
// that is itself empty says nothing either way and is left alone: nil and
// empty compare equal in the gate, so it cannot loop. noteUsageEcho records
// what the echo said.
func (r *PlatformAgentReconciler) noteUsageStatusEcho(ctx context.Context, agent *agentv1alpha1.PlatformAgent, written []string) {
	if len(written) == 0 {
		return
	}
	r.noteUsageEcho(ctx, agent, len(agent.Status.Usage.ActiveInterfaces) != 0)
}

// noteUsageEcho is the one record both status.usage writers keep: echoed
// false is a write whose status.usage fields came back absent, the pruning,
// recorded with the time so that each writer skips the field until the next
// probe and logged once per record; echoed true clears it. The Ready writer
// calls it with whether activeInterfaces came back, the usage counters poller
// with whether the counters did.
func (r *PlatformAgentReconciler) noteUsageEcho(ctx context.Context, agent *agentv1alpha1.PlatformAgent, echoed bool) {
	key := client.ObjectKeyFromObject(agent)
	if echoed {
		r.prunedUsageStatus.Delete(key)
		return
	}
	// Said once per record, not once per write: a status write for any
	// other reason while the record is fresh re-records silently.
	fresh := r.usageStatusPruned(agent)
	r.prunedUsageStatus.Store(key, time.Now())
	if !fresh {
		logf.FromContext(ctx).Info("the served CRD has no status.usage; apply this release's CRD to get status.usage, which is probed again after the interval",
			"platformagent", key.String(), "reprobeAfter", usageStatusReprobeInterval.String())
	}
}

// observedVersionPruned reports whether this CR was recently seen to drop
// status.observedVersion on write (an operator rolled ahead of the CRD).
// Returning true pauses repeat writes for usageStatusReprobeInterval so the
// unchanged check skips status updates until the CRD is updated.
func (r *PlatformAgentReconciler) observedVersionPruned(agent *agentv1alpha1.PlatformAgent) bool {
	if r == nil || agent == nil {
		return false
	}
	v, ok := r.prunedObservedVersion.Load(client.ObjectKeyFromObject(agent))
	if !ok {
		return false
	}
	at, ok := v.(time.Time)
	if !ok {
		return false
	}
	if time.Since(at) < usageStatusReprobeInterval {
		return true
	}
	r.prunedObservedVersion.Delete(client.ObjectKeyFromObject(agent))
	return false
}

// noteObservedVersionEcho compares the non-empty ObservedVersion we wrote
// against what the API server returned. An older CRD that omits
// status.observedVersion strips it on write; recording that suppresses repeat
// status updates for usageStatusReprobeInterval.
func (r *PlatformAgentReconciler) noteObservedVersionEcho(ctx context.Context, agent *agentv1alpha1.PlatformAgent, written string) {
	if r == nil || agent == nil || written == "" {
		return
	}
	key := client.ObjectKeyFromObject(agent)
	if agent.Status.ObservedVersion == written {
		r.prunedObservedVersion.Delete(key)
		return
	}
	alreadyNoted := r.observedVersionPruned(agent)
	r.prunedObservedVersion.Store(key, time.Now())
	if !alreadyNoted {
		logf.FromContext(ctx).Info(observedVersionPrunedLogMsg, reprobeInLogKey, usageStatusReprobeInterval.String())
	}
}

// forgetUsageStatus drops the CR's pruning records when the CR goes away, so the
// maps do not keep an entry per deleted name for the life of the process.
func (r *PlatformAgentReconciler) forgetUsageStatus(agent *agentv1alpha1.PlatformAgent) {
	r.prunedUsageStatus.Delete(client.ObjectKeyFromObject(agent))
	r.prunedBusReplicasStatus.Delete(client.ObjectKeyFromObject(agent))
	r.prunedBusMigrationStatus.Delete(client.ObjectKeyFromObject(agent))
	r.singleServerBusWarned.Delete(client.ObjectKeyFromObject(agent))
	r.prunedObservedVersion.Delete(client.ObjectKeyFromObject(agent))
	r.driftDetectorNotHonouredRecorded.Delete(client.ObjectKeyFromObject(agent))
	r.prunedSizingTier.Delete(client.ObjectKeyFromObject(agent))
	r.prunedSizingStatus.Delete(client.ObjectKeyFromObject(agent))
	r.sizingUtilState.Delete(client.ObjectKeyFromObject(agent))
	r.sizingNextRequeue.Delete(client.ObjectKeyFromObject(agent))
	r.steppedBackAt.Delete(client.ObjectKeyFromObject(agent))
	r.heldBusMigrationWarned.Delete(client.ObjectKeyFromObject(agent))
	r.busReshapeRefused.Delete(client.ObjectKeyFromObject(agent))
	r.gatewayScaleHeld.Delete(client.ObjectKeyFromObject(agent))
	r.a2aKVCompactForeignLogged.Delete(client.ObjectKeyFromObject(agent))
	r.a2aKVCompactFailureLogged.Range(func(uid, owner any) bool {
		if owner == client.ObjectKeyFromObject(agent) {
			r.a2aKVCompactFailureLogged.Delete(uid)
		}
		return true
	})
	r.forgetHermesCronGauge(agent)
	r.prunedNewerFieldsMu.Lock()
	delete(r.prunedNewerFields, usagePollKey(agent))
	r.prunedNewerFieldsMu.Unlock()
}

// homeChannelUnsetMessage is the HomeChannelUnset condition's message for this
// spec and the home-channel record, or "" when the condition is to be absent:
// the A2A stack holds no chat backend, or each one it holds has a home
// channel, from the CR or admitted from the record. With every armed backend
// lacking one, the message carries a sentence per backend, Chat first, then
// Teams, then Slack, and each says the gateway keeps the posts; with one
// lacking it, its sentence says the posts go to another's home channel
// meanwhile (the first of Chat, Slack, Teams that has one, which is how
// chat_notify.py routes them). A malformed home channel is not this
// condition's: the gateway refuses it at start and says so. With the CR
// field empty, a Chat or Slack base sentence carries at most one more: why
// the record did not stand in (manual, not an id, refused), or that a
// mention sets it. Teams names no install.env key: the installer has none,
// and the guide sets the CR field directly.
func homeChannelUnsetMessage(agent *agentv1alpha1.PlatformAgent, rec homeChannelRecord) string {
	var parts []string
	if msg := gchatHomeChannelUnsetMessage(agent, rec); msg != "" {
		parts = append(parts, msg)
	}
	if msg := teamsHomeChannelUnsetMessage(agent, rec); msg != "" {
		parts = append(parts, msg)
	}
	if msg := slackHomeChannelUnsetMessage(agent, rec); msg != "" {
		parts = append(parts, msg)
	}
	return strings.Join(parts, homeChannelUnsetJoin)
}

// gchatHomeChannelUnsetMessage is homeChannelUnsetMessage's Google Chat
// sentence, or "" when Chat is not armed or has a home channel.
func gchatHomeChannelUnsetMessage(agent *agentv1alpha1.PlatformAgent, rec homeChannelRecord) string {
	if !a2aChatArmed(agent) || strings.TrimSpace(agent.Spec.Integration.GoogleChat.HomeChannel) != "" || rec.gchat.space != "" {
		return ""
	}
	meanwhile := homeChannelUnsetKept
	switch {
	case a2aSlackHasHome(agent, rec):
		meanwhile = homeChannelUnsetToSlackRoute
	case a2aTeamsHasHome(agent):
		meanwhile = homeChannelUnsetToTeams
	}
	msg := fmt.Sprintf(homeChannelUnsetMessageFormat, homeChannelUnsetGchatBackend,
		homeChannelUnsetGchatField, fmt.Sprintf(homeChannelUnsetViaInstallEnvFormat, homeChannelUnsetGchatEnvKey), homeChannelUnsetGchatHolds, meanwhile)
	switch {
	case gchatHomeChannelPolicy(agent) == gchatHomeChannelPolicyManual:
		return msg + homeChannelUnsetManualSuffix
	case rec.gchat.recorded == homeChannelRecordMalformed:
		return msg + gchatHomeChannelUnsetMalformedSuffix
	case rec.gchat.recorded != "" && rec.gchat.refused != "":
		return msg + fmt.Sprintf(homeChannelUnsetRefusedRecordedFormat, rec.gchat.recorded, rec.gchat.refused)
	case rec.gchat.refused != "":
		return msg + fmt.Sprintf(homeChannelUnsetRefusedCandidateFormat, rec.gchat.refused)
	}
	return msg + gchatHomeChannelUnsetLearnSuffix
}

// teamsHomeChannelUnsetMessage is homeChannelUnsetMessage's Microsoft Teams
// sentence, or "" when the gateway's Teams backend is not armed or has a
// home channel. Teams has no learned channel and no install.env key.
func teamsHomeChannelUnsetMessage(agent *agentv1alpha1.PlatformAgent, rec homeChannelRecord) string {
	if !a2aTeamsArmed(agent) || strings.TrimSpace(agent.Spec.Integration.Teams.HomeChannel) != "" {
		return ""
	}
	meanwhile := homeChannelUnsetKept
	switch {
	case a2aGchatHasEffectiveHome(agent, rec):
		meanwhile = homeChannelUnsetToGchat
	case a2aSlackHasHome(agent, rec):
		meanwhile = homeChannelUnsetToSlackRoute
	}
	return fmt.Sprintf(homeChannelUnsetMessageFormat, "Microsoft Teams",
		"spec.integration.teams.homeChannel", "", "a Teams conversation id (19:<id>@thread.tacv2 for a channel, a:<id> for a personal chat)", meanwhile)
}

// slackHomeChannelUnsetMessage is homeChannelUnsetMessage's Slack sentence,
// or "" when Slack is not armed or has a home channel.
func slackHomeChannelUnsetMessage(agent *agentv1alpha1.PlatformAgent, rec homeChannelRecord) string {
	if !a2aSlackArmed(agent) || strings.TrimSpace(agent.Spec.Integration.Slack.HomeChannel) != "" || rec.channel != "" {
		return ""
	}
	meanwhile := homeChannelUnsetKept
	switch {
	case a2aGchatHasEffectiveHome(agent, rec):
		meanwhile = homeChannelUnsetToGchat
	case a2aTeamsHasHome(agent):
		meanwhile = homeChannelUnsetToTeams
	}
	msg := fmt.Sprintf(homeChannelUnsetMessageFormat, "Slack",
		"spec.integration.slack.homeChannel", fmt.Sprintf(homeChannelUnsetViaInstallEnvFormat, "SLACK_HOME_CHANNEL"),
		"a channel id (C... or G...)", meanwhile)
	switch {
	case slackHomeChannelPolicy(agent) == slackHomeChannelPolicyManual:
		return msg + homeChannelUnsetManualSuffix
	case rec.recorded == homeChannelRecordMalformed:
		return msg + homeChannelUnsetMalformedSuffix
	case rec.recorded != "" && rec.refused != "":
		return msg + fmt.Sprintf(homeChannelUnsetRefusedRecordedFormat, rec.recorded, rec.refused)
	case rec.refused != "":
		return msg + fmt.Sprintf(homeChannelUnsetRefusedCandidateFormat, rec.refused)
	}
	return msg + homeChannelUnsetLearnSuffix
}

// noChatPlatformMsg is the NoChatPlatform condition's message for this spec,
// or "" when the condition is to be absent: the install has a chat platform
// the agent's proactive posts reach (HomeChannelUnset then says what a
// missing home channel costs). Teams counts with the gateway backend armed,
// which is when the delivery resolver names it; on the Hermes path it never
// did, and that is unchanged here.
func noChatPlatformMsg(agent *agentv1alpha1.PlatformAgent) string {
	if googleChatEnabled(agent) || slackEnabled(agent) || a2aTeamsArmed(agent) {
		return ""
	}
	where := noChatPlatformNoRepo
	if agent.Spec.Integration != nil {
		if ri, err := agent.Spec.Integration.ResolveGit(); err == nil && len(ri.Accepted(agentv1alpha1.RepositoryRoleGitOps)) > 0 {
			where = noChatPlatformWithRepo
		}
	}
	return fmt.Sprintf(noChatPlatformMessageFormat, where)
}

// noChatPlatformConditionCurrent reports whether the NoChatPlatform condition
// already says msg, where "" means the condition is to be absent.
func noChatPlatformConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, noChatPlatformConditionType)
	if msg == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == noChatPlatformReason && existing.Message == msg
}

// setNoChatPlatformCondition writes the NoChatPlatform condition, or removes
// it when msg is "". The caller does the API write.
func setNoChatPlatformCondition(agent *agentv1alpha1.PlatformAgent, msg string, now metav1.Time) {
	if msg == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, noChatPlatformConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               noChatPlatformConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             noChatPlatformReason,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

// shellSandboxImagePinnedMsg is the ShellSandboxPinned condition's message,
// or "" when the condition is to be absent: the CR pins no sandbox image, or
// pins the one the operator runs anyway.
func shellSandboxImagePinnedMsg(agent *agentv1alpha1.PlatformAgent) string {
	spec := shellSandboxSpec(agent)
	if spec == nil || spec.Image == "" {
		return ""
	}
	own := operatorShellSandboxImage()
	if spec.Image == own {
		return ""
	}
	return fmt.Sprintf(shellSandboxImagePinnedMessageFormat, spec.Image, own)
}

// shellSandboxImagePinnedConditionCurrent reports whether the
// ShellSandboxPinned condition already says msg, where "" means the
// condition is to be absent.
func shellSandboxImagePinnedConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, shellSandboxImagePinnedConditionType)
	if msg == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == shellSandboxImagePinnedReason && existing.Message == msg
}

// setShellSandboxImagePinnedCondition writes the ShellSandboxPinned
// condition, or removes it when msg is "". The caller does the API write.
func setShellSandboxImagePinnedCondition(agent *agentv1alpha1.PlatformAgent, msg string, now metav1.Time) {
	if msg == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, shellSandboxImagePinnedConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               shellSandboxImagePinnedConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             shellSandboxImagePinnedReason,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

// homeChannelUnsetConditionCurrent reports whether the HomeChannelUnset
// condition already says msg, where "" means the condition is to be absent.
func homeChannelUnsetConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, homeChannelUnsetConditionType)
	if msg == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == homeChannelUnsetReason && existing.Message == msg
}

// setHomeChannelUnsetCondition writes the HomeChannelUnset condition, or
// removes it when msg is "". The caller does the API write.
func setHomeChannelUnsetCondition(agent *agentv1alpha1.PlatformAgent, msg string, now metav1.Time) {
	if msg == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, homeChannelUnsetConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               homeChannelUnsetConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             homeChannelUnsetReason,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

// volumesDroppedReason returns the VolumesDropped condition's Reason for the
// entries the render strips: HostPathVolumeDropped whenever a hostPath volume
// is among them, WatcherTokenVolumeDropped when a watcher-token volume or
// mount is and no hostPath is, A2ACABundleEntryDropped when entries
// shadowing the bus CA bundle are among them, InferenceKeySourceDropped
// when volumes sourcing an inference key Secret are and none of those is,
// ManagedClaimEntryDropped
// when entries naming a managed claim are and none of those is,
// OperatorVolumeEntryDropped when the entries gatewayVolumeDroppedEntries
// names are, StorageEntryDropped when storages are and none of those is,
// and PluginVolumeEntryDropped when only plugin-volume entries are.
func volumesDroppedReason(agent *agentv1alpha1.PlatformAgent, pv pluginVolumes) string {
	if len(hostPathVolumes(agent)) > 0 {
		return hostPathDroppedReason
	}
	if len(watcherTokenDroppedEntries(agent)) > 0 {
		return watcherTokenDroppedReason
	}
	if len(caBundleDroppedEntries(agent)) > 0 {
		return caBundleDroppedReason
	}
	if len(inferenceKeySourceDroppedEntries(agent)) > 0 {
		return inferenceKeySourceDroppedReason
	}
	if len(managedClaimDroppedEntries(agent)) > 0 {
		return managedClaimDroppedReason
	}
	if len(gatewayVolumeDroppedEntries(agent)) > 0 {
		return gatewayVolumeDroppedReason
	}
	if len(storageDroppedEntries(agent)) == 0 && len(pluginVolumeDroppedEntries(agent, pv)) > 0 {
		return pluginVolumeDroppedReason
	}
	return storageDroppedReason
}

// hostPathDroppedConditionCurrent reports whether the VolumesDropped condition
// on the CR already says msg, where "" means the condition is to be absent.
// Both status writers gate their write on this -- the Degraded one only on the
// passes that rendered, which are the only ones it may write the condition on
// at all -- because a condition rewritten on every pass re-enqueues the CR
// through the unfiltered watch (see updateStatusDegraded for what that costs).
//
// With pv unknown and a spec the plugin list could change the answer for
// (pluginVolumeStatusUnknown), the condition as it stands is current: the
// caller cannot say a plugin-volume drop went away.
func hostPathDroppedConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string, pv pluginVolumes) bool {
	if pluginVolumeStatusUnknown(agent, pv) {
		return true
	}
	existing := meta.FindStatusCondition(agent.Status.Conditions, hostPathDroppedConditionType)
	if msg == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == volumesDroppedReason(agent, pv) && existing.Message == msg
}

// setHostPathDroppedCondition writes the VolumesDropped condition, or removes
// it when msg is "" because the spec carries no dropped volumes or mounts any
// more. The caller does the API write.
//
// With pv unknown it leaves the condition alone, on the terms
// hostPathDroppedConditionCurrent gives.
func setHostPathDroppedCondition(agent *agentv1alpha1.PlatformAgent, msg string, now metav1.Time, pv pluginVolumes) {
	if pluginVolumeStatusUnknown(agent, pv) {
		return
	}
	if msg == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, hostPathDroppedConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               hostPathDroppedConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             volumesDroppedReason(agent, pv),
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

// replicasLimitedMessage is the ReplicasLimited condition's message, or ""
// when the spec asks for no more gateway replicas than the render runs and the
// condition is to be absent.
func replicasLimitedMessage(agent *agentv1alpha1.PlatformAgent) string {
	if !gatewayReplicasCapped(agent.Spec.Deployment) {
		return ""
	}
	return fmt.Sprintf(replicasLimitedMessageFormat, requestedGatewayReplicas(agent.Spec.Deployment))
}

// replicasLimitedConditionCurrent reports whether the ReplicasLimited
// condition on the CR already says msg, where "" means absent. Both status
// writers gate their write on it, as they do on hostPathDroppedConditionCurrent.
func replicasLimitedConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, replicasLimitedConditionType)
	if msg == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == replicasLimitedReason && existing.Message == msg
}

// setReplicasLimitedCondition writes the ReplicasLimited condition, or
// removes it when msg is "". The caller does the API write.
func setReplicasLimitedCondition(agent *agentv1alpha1.PlatformAgent, msg string, now metav1.Time) {
	if msg == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, replicasLimitedConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               replicasLimitedConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             replicasLimitedReason,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

// oldPodsPossible says whether Pods from a revision older than the template
// this pass rendered may still be running, and is the argument
// hostPathDroppedMessage takes to decide whether the message carries
// hostPathDroppedRollingClause. Named rather than a bare bool because it is
// not a property of the CR the callers are holding: it is read off the
// workload, and a caller that cannot see the workload has to say so rather
// than say no.
type oldPodsPossible bool

const (
	// rolloutIncomplete is the workload not having finished rolling the
	// applied template out, and also the workload not being readable at all
	// -- see gatewayRollIncomplete for why those share an answer.
	rolloutIncomplete oldPodsPossible = true
	// rolloutNotKnownIncomplete is the workload's own status saying the roll
	// is done, which is as far as the operator can see.
	rolloutNotKnownIncomplete oldPodsPossible = false
)

// deploymentRollIncomplete and statefulSetRollIncomplete are the two-term roll
// test, in one place because both status writers ask it. updateStatusReady
// carries the argument for the two terms; neither is sound alone.
func deploymentRollIncomplete(dep *appsv1.Deployment) oldPodsPossible {
	return oldPodsPossible(dep.Status.ObservedGeneration < dep.Generation ||
		dep.Status.UpdatedReplicas < dep.Status.Replicas)
}

func statefulSetRollIncomplete(sts *appsv1.StatefulSet) oldPodsPossible {
	return oldPodsPossible(sts.Status.ObservedGeneration < sts.Generation ||
		sts.Status.UpdatedReplicas < sts.Status.Replicas)
}

// gatewayRollIncomplete answers the same question for a caller that is not
// already holding the gateway workload, by reading it back.
//
// The read does not reach the API server. SetupWithManager Owns both the
// Deployment and the StatefulSet, so the manager's cache already watches them
// and r.Get is served from that informer's store; r.APIReader is the uncached
// reader and this is deliberately not it. That is why the Degraded path can
// afford to qualify its wording on a parked CR, which an earlier round of this
// change assumed it could not.
//
// A workload it cannot read counts as still rolling. NotFound is not sorted
// out from a real read error, because the safe answer is the same for both and
// it is the same direction the two terms already err in on a workload that has
// only just been created: the clause weakens the condition's claim, so a
// spurious one under-reports a drop that did happen rather than asserting one
// that did not.
func (r *PlatformAgentReconciler) gatewayRollIncomplete(ctx context.Context, agent *agentv1alpha1.PlatformAgent) oldPodsPossible {
	key := types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name + "-gateway"}
	if useStatefulSet(agent) {
		sts := &appsv1.StatefulSet{}
		if err := r.Get(ctx, key, sts); err != nil {
			return rolloutIncomplete
		}
		return statefulSetRollIncomplete(sts)
	}
	dep := &appsv1.Deployment{}
	if err := r.Get(ctx, key, dep); err != nil {
		return rolloutIncomplete
	}
	return deploymentRollIncomplete(dep)
}

// hostPathDroppedMessage is the VolumesDropped condition's message for the
// hostPath entries the render left out of the Pod template, or "" when the
// spec carries none and the condition is to be absent.
func hostPathDroppedMessage(agent *agentv1alpha1.PlatformAgent, oldPods oldPodsPossible, pv pluginVolumes) string {
	var parts []string
	if dropped := hostPathVolumes(agent); len(dropped) > 0 {
		entries := make([]string, 0, len(dropped))
		for _, d := range dropped {
			entries = append(entries, fmt.Sprintf(hostPathDroppedEntryFormat, d.field, d.index, d.name, d.path))
		}
		rolling := ""
		if oldPods {
			rolling = hostPathDroppedRollingClause
		}
		parts = append(parts, fmt.Sprintf(hostPathDroppedMessageFormat, hostPathDroppedEntryList(entries), rolling))
	}
	if entries := watcherTokenDroppedEntries(agent); len(entries) > 0 {
		parts = append(parts, fmt.Sprintf(watcherAudienceDroppedMessageFormat, hostPathDroppedEntryList(entries)))
	}
	if entries := caBundleDroppedEntries(agent); len(entries) > 0 {
		parts = append(parts, fmt.Sprintf(caBundleDroppedMessageFormat, hostPathDroppedEntryList(entries)))
	}
	if entries := inferenceKeySourceDroppedEntries(agent); len(entries) > 0 {
		parts = append(parts, fmt.Sprintf(inferenceKeySourceDroppedMessageFormat, hostPathDroppedEntryList(entries)))
	}
	if entries := gatewayVolumeDroppedEntries(agent); len(entries) > 0 {
		parts = append(parts, fmt.Sprintf(gatewayVolumeDroppedMessageFormat, hostPathDroppedEntryList(entries)))
	}
	if entries := managedClaimDroppedEntries(agent); len(entries) > 0 {
		parts = append(parts, fmt.Sprintf(managedClaimDroppedMessageFormat, hostPathDroppedEntryList(entries)))
	}
	if entries := storageDroppedEntries(agent); len(entries) > 0 {
		parts = append(parts, fmt.Sprintf(storageDroppedMessageFormat, hostPathDroppedEntryList(entries)))
	}
	if entries := pluginVolumeDroppedEntries(agent, pv); len(entries) > 0 {
		parts = append(parts, fmt.Sprintf(pluginVolumeDroppedMessageFormat, hostPathDroppedEntryList(entries)))
	}
	return strings.Join(parts, " ")
}

// storageDroppedEntries names, field and index, each storage StorageDropped
// leaves out, with its volume or claim name and why, then each mount of an
// invalid name's volume on the spec's containers. The same predicates as
// renderedStorages and the render's mount strip, read back against the spec.
func storageDroppedEntries(agent *agentv1alpha1.PlatformAgent) []string {
	if agent.Spec.Deployment == nil {
		return nil
	}
	var entries []string
	for i, st := range agent.Spec.Deployment.Storages {
		switch {
		case StorageVolumeNameInvalid(st.Name):
			entries = append(entries, fmt.Sprintf(storageDroppedEntryFormat, storagesField, i, st.Name, StorageVolumeName(st.Name), storageInvalidWhy))
		case StorageClaimNameInvalid(st.Name):
			entries = append(entries, fmt.Sprintf(storageClaimDroppedEntryFormat, storagesField, i, st.Name, st.Name))
		case StorageVolumeNameCollides(agent, st.Name):
			entries = append(entries, fmt.Sprintf(storageDroppedEntryFormat, storagesField, i, st.Name, StorageVolumeName(st.Name), storageCollidesWhy))
		}
	}
	// A mount the managed-claim part already names is not named again.
	mounts := storageDroppedVolumeNames(agent)
	for name := range managedClaimVolumeNames(agent) {
		delete(mounts, name)
	}
	return append(entries, volumeMountDroppedEntries(agent, mounts)...)
}

// caBundleDroppedEntries names, field and index, each user entry the render
// strips for shadowing the bus CA bundle: a volume on either volume list under
// the bundle's name, and an extraVolumeMounts entry or a storage whose mount
// path is at, under or above the bundle's. The same predicates as
// a2aStripCABundleVolume and a2aStripCABundleMountPath, read back against the
// spec.
func caBundleDroppedEntries(agent *agentv1alpha1.PlatformAgent) []string {
	if agent.Spec.Deployment == nil {
		return nil
	}
	var entries []string
	for _, list := range []struct {
		field   string
		volumes []corev1.Volume
	}{
		{hostPathExtraVolumesField, agent.Spec.Deployment.ExtraVolumes},
		{hostPathSidecarVolumesField, agent.Spec.Deployment.SidecarVolumes},
	} {
		for i, v := range list.volumes {
			if v.Name == a2aNATSCABundleVolumeName {
				entries = append(entries, fmt.Sprintf(watcherAudienceDroppedEntryFormat, list.field, i, v.Name))
			}
		}
	}
	for i, m := range agent.Spec.Deployment.ExtraVolumeMounts {
		if agentv1alpha1.A2ANATSCAMountPathOverlaps(m.MountPath) {
			entries = append(entries, fmt.Sprintf(caBundleDroppedMountEntryFormat, extraVolumeMountsField, i, m.Name, m.MountPath))
		}
	}
	for i, st := range agent.Spec.Deployment.Storages {
		if agentv1alpha1.A2ANATSCAMountPathOverlaps(st.MountPath) {
			entries = append(entries, fmt.Sprintf(caBundleDroppedMountEntryFormat, storagesField, i, st.Name, st.MountPath))
		}
	}
	return entries
}

// gatewayVolumeDroppedEntries names, field and index, each user entry the
// render strips under platformagent_gateway_volume_names.go: a volume on either
// volume list under a reserved operator name, and a mount of one of the
// operator's credential volumes on extraVolumeMounts, an init container, or a
// sidecar other than the declared bridge (which keeps the executor volumes).
// The same predicates as the strips, read back against the spec.
func gatewayVolumeDroppedEntries(agent *agentv1alpha1.PlatformAgent) []string {
	if agent.Spec.Deployment == nil {
		return nil
	}
	var entries []string
	for _, list := range []struct {
		field   string
		volumes []corev1.Volume
	}{
		{hostPathExtraVolumesField, agent.Spec.Deployment.ExtraVolumes},
		{hostPathSidecarVolumesField, agent.Spec.Deployment.SidecarVolumes},
	} {
		for i, v := range list.volumes {
			if GatewayVolumeNameReserved(agent, v.Name) {
				entries = append(entries, fmt.Sprintf(watcherAudienceDroppedEntryFormat, list.field, i, v.Name))
			}
		}
	}
	for i, m := range agent.Spec.Deployment.ExtraVolumeMounts {
		if GatewayVolumeMountRefused(m.Name, false) {
			entries = append(entries, fmt.Sprintf(watcherAudienceDroppedEntryFormat, extraVolumeMountsField, i, m.Name))
		}
	}
	for _, list := range []struct {
		field      string
		containers []corev1.Container
		sidecars   bool
	}{
		{initContainersField, agent.Spec.Deployment.InitContainers, false},
		{sidecarsField, agent.Spec.Deployment.Sidecars, true},
	} {
		for ci, c := range list.containers {
			onBridge := list.sidecars && a2aIsBridgeSidecar(c)
			for mi, m := range c.VolumeMounts {
				if GatewayVolumeMountRefused(m.Name, onBridge) {
					entries = append(entries, fmt.Sprintf(watcherContainerMountDroppedEntryFormat, list.field, ci, mi, m.Name))
				}
			}
		}
	}
	return entries
}

// watcherTokenDroppedEntries names, field and index, each user volume and bare
// reserved-volume mount the render strips for delivering the watcher token: the
// set watcherTokenSourceNames builds, read back against the two volume lists,
// plus any mount on the three user-authored mount lists that names the reserved
// watcher-token volume directly.
func watcherTokenDroppedEntries(agent *agentv1alpha1.PlatformAgent) []string {
	if agent.Spec.Deployment == nil {
		return nil
	}
	sources := watcherTokenSourceNames(agent)
	var entries []string
	for _, list := range []struct {
		field   string
		volumes []corev1.Volume
	}{
		{hostPathExtraVolumesField, agent.Spec.Deployment.ExtraVolumes},
		{hostPathSidecarVolumesField, agent.Spec.Deployment.SidecarVolumes},
	} {
		for i, v := range list.volumes {
			if sources[v.Name] {
				entries = append(entries, fmt.Sprintf(watcherAudienceDroppedEntryFormat, list.field, i, v.Name))
			}
		}
	}
	for i, m := range agent.Spec.Deployment.ExtraVolumeMounts {
		if m.Name == watcherTokenVolume {
			entries = append(entries, fmt.Sprintf(watcherAudienceDroppedEntryFormat, extraVolumeMountsField, i, m.Name))
		}
	}
	for _, list := range []struct {
		field      string
		containers []corev1.Container
	}{
		{initContainersField, agent.Spec.Deployment.InitContainers},
		{sidecarsField, agent.Spec.Deployment.Sidecars},
	} {
		for ci, c := range list.containers {
			for mi, m := range c.VolumeMounts {
				if m.Name == watcherTokenVolume {
					entries = append(entries, fmt.Sprintf(watcherContainerMountDroppedEntryFormat, list.field, ci, mi, m.Name))
				}
			}
		}
	}
	return entries
}

// hostPathDroppedEntryList joins as many entries as fit in
// hostPathDroppedEntryBudget and counts the rest, so that the message stays
// under the 32768 characters the CRD schema allows a condition message
// whatever the spec asks for. See hostPathDroppedEntryBudget for why an
// unbounded list is not an option: the status write that carries it is the
// whole status write.
func hostPathDroppedEntryList(entries []string) string {
	var b strings.Builder
	listed := 0
	for _, entry := range entries {
		want := len(entry)
		if listed > 0 {
			want += len(hostPathDroppedEntrySeparator)
		}
		if b.Len()+want > hostPathDroppedEntryBudget {
			break
		}
		if listed > 0 {
			b.WriteString(hostPathDroppedEntrySeparator)
		}
		b.WriteString(entry)
		listed++
	}
	if listed == 0 {
		// A single entry over the whole budget, which takes one author-chosen
		// name or path longer than the message may be. Say as much of it as
		// fits: a cut name is still something to search the spec for, and a
		// message naming nothing at all is not.
		b.WriteString(truncateToValidUTF8(entries[0], hostPathDroppedEntryBudget-len(hostPathDroppedEntryEllipsis)))
		b.WriteString(hostPathDroppedEntryEllipsis)
		listed = 1
	}
	if rest := len(entries) - listed; rest > 0 {
		fmt.Fprintf(&b, hostPathDroppedOverflowFormat, rest)
	}
	return b.String()
}

// gitProblemList lists ValidateGit's problems under the same budget as the
// dropped hostPath entries. There is one problem per refused list entry, and
// each can quote an author-chosen repository of up to 2048 characters, so the
// joined error is just as able to fail the whole status write.
func gitProblemList(err error) string {
	problems := []error{err}
	if joined, ok := err.(interface{ Unwrap() []error }); ok {
		problems = joined.Unwrap()
	}
	entries := make([]string, 0, len(problems))
	for _, p := range problems {
		entries = append(entries, p.Error())
	}
	return hostPathDroppedEntryList(entries)
}

// gitProblemFields names the fields ValidateGit refuses, within the status
// message budget, and never their values. A declaration the operator cannot
// resolve at all is named by that error, which quotes nothing.
func gitProblemFields(in *agentv1alpha1.IntegrationSpec) string {
	resolved, err := in.ResolveGit()
	if err != nil {
		return err.Error()
	}
	var fields []string
	for _, p := range resolved.Problems() {
		fields = append(fields, "integration."+p.Path.String())
	}
	return hostPathDroppedEntryList(fields)
}

// truncateToValidUTF8 cuts s to at most max bytes, dropping any rune the cut
// lands in the middle of. The API server stores strings as UTF-8, so a message
// ending in half a rune is a write that either fails or is silently rewritten.
func truncateToValidUTF8(s string, max int) string {
	if len(s) <= max {
		return s
	}
	return strings.ToValidUTF8(s[:max], "")
}

func networkPolicyStatusUnchanged(status agentv1alpha1.NetworkPolicyStatus, profile netpolProfile) bool {
	if status.Generated != profile.Generated {
		return false
	}
	if status.DNSClusterIPsSource != profile.DNSSource {
		return false
	}
	if status.MetadataDaemonIP != profile.MetadataDaemonIP {
		return false
	}
	if status.MetadataDaemonPort != profile.MetadataDaemonPort {
		return false
	}
	if status.MetadataDaemonIPSource != profile.MetadataDaemonSource {
		return false
	}
	if len(status.DNSClusterIPs) != len(profile.DNSClusterIPs) {
		return false
	}
	for i := range status.DNSClusterIPs {
		if status.DNSClusterIPs[i] != profile.DNSClusterIPs[i] {
			return false
		}
	}
	return true
}

// podReader returns the reader every Pod read goes through, and it is the live
// API server for the same reason a2aReader is. No Owns() or Watches() names
// Pods, so a cached Pod read is what starts their informer — and it starts a
// cluster-wide one: client.InNamespace on a cached List filters the store after
// the fact, it does not scope the watch. The cached client would hold every Pod
// in the cluster to serve reads of a handful of this install's own (#3493), and
// Pods outnumber every other kind in most clusters, so this one reader is the
// difference between a cache that scales with the install and one that scales
// with the cluster it runs on.
//
// What it costs instead, per agent and in steady state: 36 lists an hour from
// the usage poll (its four groups share three distinct selectors, every
// usageCountersPollInterval), one per reconcile while the CR has plugins, and
// three more per reconcile while the agent is not Ready — five of those where
// the A2A stack renders — one per reconcile while the exec tier is short
// of its count (credentialProxyExecUnschedulablePod), and one Get of the bus
// pod per reconcile while a bus replica is not on the StatefulSet's update
// revision (replaceStuckA2ANATSPod), and one Get of the bus pod per reconcile
// on a one-server bus with no migration in flight (noteA2ABusSingleServer), and
// one list of the gateway's pods a minute while spec.schedules.hermesCron is in
// effect (scrapeHermesCronGauge, cached per agent). Each is namespace-scoped and label-selected
// server-side, and controller-runtime leaves client-side rate limiting off
// (cfg.QPS = -1, API Priority and Fairness instead), so they queue behind
// nothing of the operator's own.
//
// Nil falls back to the cached client, which is what tests supply.
func (r *PlatformAgentReconciler) podReader() client.Reader {
	if r.APIReader != nil {
		return r.APIReader
	}
	return r.Client
}

// podScanWroteMessage reports whether a stored Ready-condition message is one
// getDeploymentStatusDetails wrote, which is the only kind it may hold on a
// pass that could not read the pods.
func podScanWroteMessage(message string) bool {
	return strings.HasPrefix(message, podScanMessagePrefixContainer) ||
		strings.HasPrefix(message, podScanMessagePrefixPod)
}

// capBucketProvisioned is "this install has provisioned the bus at least
// once", which is this operator's only cheap proxy for "the capability bucket
// exists". It qualifies exactly one container's crash loop; see the verifier
// paragraph below. Callers pass the sticky reading -- a2a.done for the pass
// that watched the Job finish, OR the provisioned-once record for every pass
// after it -- because the Job is reaped and re-rendered while the bucket it
// made stays put.
func (r *PlatformAgentReconciler) getDeploymentStatusDetails(ctx context.Context, agent *agentv1alpha1.PlatformAgent, capBucketProvisioned bool) (phase string, reason string, message string) {
	phase = provisioningPhase
	reason = "Provisioning"
	message = "Waiting for deployment replicas to be ready"

	// Every pod Ready is a claim about, gateway first so an install with a fault in
	// more than one of them reports the same sentence it always has. The middle two
	// are here because the faults this function names are exactly the ones the split
	// introduced a new way to hit: a runtimeClassName the cluster has no node pool
	// for, and a sandbox or broker image tag nothing published. Neither is visible
	// from the gateway's own pod any more.
	selectors := []map[string]string{
		{"app": agent.Name + "-gateway"},
		shellSandboxSelector(agent),
		{"app": credentialProxyName(agent)},
	}

	// Appended last, for that same reason, one release later: readSplitWorkloads
	// made the A2A gateway gate Ready, and a workload that gates Ready and is never
	// scanned leaves an operator with nothing to act on. Unscanned, a gateway pod in
	// ImagePullBackOff or CrashLoopBackOff reads as "Waiting for Deployment
	// <agent>-a2a-gateway to become ready" indefinitely -- which is also what the
	// deliberate callout hold says, and what a slow scheduler says, so the phase
	// distinguishes none of the three. Scanned, the container fault names itself.
	//
	// Last rather than first: the ordering above is load-bearing, and an install
	// faulting in more than one workload has to keep reporting the sentence it
	// always did.
	selectors = append(selectors, map[string]string{"app": a2aGatewayName(agent)})

	// The verifier, for the opposite reason to the gateway's and so worth its own
	// paragraph: it is scanned precisely because it does NOT gate Ready.
	//
	// readSplitWorkloads leaves it out on purpose -- a verifier rollout should not
	// flip a serving install to Provisioning, and the CRD page says so. But every
	// executor turns a Check that gets no answer into a terminal rejected, so a
	// verifier stuck in ImagePullBackOff refuses every submission while the CR
	// reports Ready=True. Not gating is the decision; reporting nothing is not.
	// Scanned, the operator at least reads the container fault instead of a green
	// CR and a bus that rejects everything.
	//
	// The reference is a2aReleaseImage's: A2A_VERIFIER_IMAGE if set, else derived
	// from the operator's tag, else from the agent image (b1ee482e graduated it off
	// the private dev-registry default it had when this paragraph was first
	// written). All three rungs can name something unpullable -- an override typo,
	// a release whose verifier image was never pushed, an unreachable registry --
	// so the fault stays worth scanning for; it is just no longer the default.
	//
	// This is the one selector here whose pod is not counted toward Ready, so it
	// cannot by itself move a CR off Ready, and the ordering note above still
	// holds. It CAN move the phase, though, which is the thing to keep in mind
	// when reading the paragraph above as a safety argument: the reason it adds
	// turns a Provisioning into a Degraded an operator will act on. That is
	// wanted for an unoverridden image and wrong for the bucket wait, and the
	// pod loop below draws the line.
	selectors = append(selectors, map[string]string{"app": a2aVerifierName(agent)})

	// The bus's servers. On a multi-server bus the StatefulSet counts toward
	// Ready once a quorum serves (a2aNATSServingReplicas), so a server stuck
	// Pending under the hostname spread or failing its image pull can leave
	// the CR Ready; updateStatusReady's message names it then
	// (a2aNATSShortNote). While the CR is not Ready, this scan carries the
	// pod's reason to the status.
	selectors = append(selectors, map[string]string{"app": a2aNATSName(agent)})

	pods := make([]corev1.Pod, 0)
	// A read that failed is not a selector that matched nothing, and since
	// podReader goes to the API server it can fail for a reason outside this
	// install: an apiserver rollout, a 429. Skipping the selector keeps every
	// fault this pass could still see -- one found below wins, whichever
	// selector it came from -- but finding none is then not evidence that none
	// exists, and "none" is not an inert answer here. The caller's default in
	// this arm IS this function's default (updateStatusReady: Provisioning /
	// "Waiting for deployment replicas to be ready"), it writes it whenever the
	// scan does not override, and the write re-enqueues the CR through an
	// unfiltered watch -- so a scan that went blind would clear a Degraded the
	// last pass wrote, then restore it, for every agent on the install while
	// the control plane is away.
	//
	// So a pass that could not read every selector falls back to the fault the
	// CR already carries instead of to the default. That answer equals what is
	// stored, which is what makes it safe: the change check finds nothing
	// moved and writes nothing at all.
	//
	// Only a fault this scan itself wrote, though, which is what the message
	// prefixes test. Degraded with Ready=False is also what Reconcile's
	// refusals write (ShellSandboxKeysMissing, A2AProvisionFailed) and what
	// this pass's own git checks write, and those clear on evidence this pass
	// has already gathered -- the Secret now exists. Re-asserting one of those because a Pod
	// list got a 429 would contradict a check that ran, and on a spec edit the
	// generation witness forces the write out, stamping a refusal as current
	// against the generation that fixed it.
	var unread error
	unreadSelectors := 0
	for _, selector := range selectors {
		podList := &corev1.PodList{}
		if err := r.podReader().List(ctx, podList, client.InNamespace(agent.Namespace), client.MatchingLabels(selector)); err != nil {
			unread, unreadSelectors = err, unreadSelectors+1
			continue
		}
		pods = append(pods, podList.Items...)
	}
	if unread != nil {
		// One line per pass rather than one per selector: the causes above take
		// every selector down together, and this runs on a 30s requeue.
		logf.FromContext(ctx).Error(unread, "could not list every one of the agent's pods for the status scan; a fault this pass does not find is left as the CR last reported it",
			"selectorsUnread", unreadSelectors, "selectorsTried", len(selectors))
		if held := meta.FindStatusCondition(agent.Status.Conditions, readyConditionType); agent.Status.Phase == degradedPhase &&
			held != nil && podScanWroteMessage(held.Message) {
			phase, reason, message = agent.Status.Phase, held.Reason, held.Message
		}
	}
	if len(pods) == 0 {
		return phase, reason, message
	}

	for _, pod := range pods {
		if !pod.DeletionTimestamp.IsZero() {
			continue
		}

		// 1. Check container waiting states (CrashLoopBackOff, ImagePullBackOff, ErrImagePull, etc.)
		//
		// Init statuses first, and PodInitializing filtered out with
		// ContainerCreating. Both were measured on a cluster rather than reasoned
		// about, because the obvious theory is wrong: while a pod is stuck in Init
		// the kubelet does populate ContainerStatuses -- every app container sits
		// there waiting with reason PodInitializing. So the old code did find a
		// waiting container and did report Degraded. What it reported was
		// "PodInitializing", which names no fault and points at a container that is
		// only waiting its turn, while the init container that actually failed to
		// pull went unmentioned. The credential proxy is a native sidecar now, so
		// the container that strands the pod is usually in the init list.
		//
		// Scanning init first and skipping the two placeholder reasons gets the
		// reason an operator can act on: ImagePullBackOff on the container that has
		// it, rather than PodInitializing on one that does not.
		initThenApp := make([]corev1.ContainerStatus, 0, len(pod.Status.InitContainerStatuses)+len(pod.Status.ContainerStatuses))
		initThenApp = append(initThenApp, pod.Status.InitContainerStatuses...)
		initThenApp = append(initThenApp, pod.Status.ContainerStatuses...)
		// A verifier crash loop in the window before the provision Job completes
		// is the a2a stack still coming up, not a fault, and it is the one crash
		// loop here the scan has to not report.
		//
		// The two dependencies the verifier can outrun no longer restart it at
		// all: a bus that is not answering yet and a bucket the Job has not
		// created yet are both waited out in-process (a2a/cmd/verifier's
		// bindStore). What can still end the process in this same window is
		// authentication. reconcileA2A applies the callout one step before the
		// verifier, and applying it is not the same as it serving; a bus that
		// refuses the same identity twice running aborts nats.go's reconnect
		// loop for good (processAuthError), which the verifier answers by
		// exiting so the pod restarts. That is right of the verifier and
		// transient on a fresh install. Meanwhile `notReady` holds "bus
		// provisioning" until the Job completes, which keeps updateStatusReady
		// in the `case errWorkload == nil:` arm -- the arm that calls this scan.
		// So without this, a fresh `next` install can spend that window
		// reporting Degraded/CrashLoopBackOff for a stack that is merely not up
		// yet. Before the verifier joined the selectors that window read
		// Provisioning, and it has to go on reading Provisioning.
		//
		// Narrow on purpose, three ways: this container, this reason, and only
		// while the bucket is unprovisioned. ImagePullBackOff on the verifier is
		// a real fault at any time -- it is the fault this selector was added
		// for, and unreachable at any of a2aReleaseImage's three rungs -- and a
		// crash loop that outlives the install's first provisioning is the
		// verifier failing at something other than coming up -- which is why
		// capBucketProvisioned has to be the sticky reading and not this
		// pass's Job status, or a TTL re-run would file a real fault here.
		//
		// Suppressing rather than skipping the pod: a verifier pod can carry a
		// genuine fault on another container in the same window, and the loop
		// below still has to find it.
		crashIsTheBucketWait := !capBucketProvisioned && pod.Labels["app"] == a2aVerifierName(agent)

		for _, cs := range initThenApp {
			if crashIsTheBucketWait && cs.Name == a2aVerifierContainerName &&
				cs.State.Waiting != nil && cs.State.Waiting.Reason == reasonCrashLoopBackOff {
				continue
			}
			if cs.State.Waiting != nil && cs.State.Waiting.Reason != "" &&
				cs.State.Waiting.Reason != reasonContainerCreating && cs.State.Waiting.Reason != reasonPodInitializing {
				phase = degradedPhase
				reason = cs.State.Waiting.Reason
				message = fmt.Sprintf("Container '%s' in pod %s is waiting: %s - %s", cs.Name, pod.Name, cs.State.Waiting.Reason, cs.State.Waiting.Message)
				if isPluginStagingContainer(cs.Name) {
					if cs.LastTerminationState.Terminated != nil {
						term := cs.LastTerminationState.Terminated
						if stagesWithShell(pod.Spec, cs.Name) && isMissingShellFailure(term.ExitCode, term.Message) {
							message = fmt.Sprintf("Container '%s' in pod %s is waiting: %s - staging failed (exit code %d): plugin image may be outdated or missing /bin/sh (init container staging requires a minimal shell such as busybox:musl or alpine)", cs.Name, pod.Name, cs.State.Waiting.Reason, term.ExitCode) + stagerFallbackNote()
						}
					} else if stagesWithShell(pod.Spec, cs.Name) && isMissingShellFailure(0, cs.State.Waiting.Message) {
						message = fmt.Sprintf("Container '%s' in pod %s is waiting: %s - staging failed: plugin image may be outdated or missing /bin/sh (init container staging requires a minimal shell such as busybox:musl or alpine)", cs.Name, pod.Name, cs.State.Waiting.Reason) + stagerFallbackNote()
					}
				}
				return phase, reason, message
			}
			if isPluginStagingContainer(cs.Name) && cs.State.Terminated != nil && cs.State.Terminated.ExitCode != 0 {
				phase = degradedPhase
				reason = cs.State.Terminated.Reason
				if reason == "" {
					reason = reasonContainerError
				}
				message = fmt.Sprintf("Container '%s' in pod %s terminated with exit code %d: %s", cs.Name, pod.Name, cs.State.Terminated.ExitCode, cs.State.Terminated.Message)
				if stagesWithShell(pod.Spec, cs.Name) && isMissingShellFailure(cs.State.Terminated.ExitCode, cs.State.Terminated.Message) {
					message = fmt.Sprintf("Container '%s' in pod %s failed to stage plugin (exit code %d): plugin image may be outdated or missing /bin/sh (init container staging requires a minimal shell such as busybox:musl or alpine)", cs.Name, pod.Name, cs.State.Terminated.ExitCode) + stagerFallbackNote()
				}
				return phase, reason, message
			}
		}

		// 2. Check pod scheduling conditions (Unschedulable due to node selector/affinity/gVisor)
		for _, cond := range pod.Status.Conditions {
			if cond.Type == corev1.PodScheduled && cond.Status == corev1.ConditionFalse && cond.Reason == "Unschedulable" {
				phase = degradedPhase
				reason = "PodUnschedulable"
				// The CR's RuntimeClass explains a pod that asked for one. A
				// pod that did not (the bus's servers, held Pending by the
				// hostname spread) is unschedulable for its own reason, which
				// is the scheduler's message.
				if requested := requestedRuntimeClasses(agent); len(requested) > 0 && pod.Spec.RuntimeClassName != nil && *pod.Spec.RuntimeClassName != "" {
					// Plural only when the CR really does name two, which takes
					// the agent pod and the sandbox having deliberately been
					// given different runtimes. Every other install reads the
					// sentence this condition has always produced.
					noun := "RuntimeClass"
					if len(requested) > 1 {
						noun = "RuntimeClasses"
					}
					quoted := make([]string, 0, len(requested))
					for _, name := range requested {
						quoted = append(quoted, fmt.Sprintf("'%s'", name))
					}
					message = fmt.Sprintf("Pod %s is waiting to be scheduled because no nodes in the cluster match the requested %s %s. For GKE Standard, enable GKE Sandbox by provisioning a gVisor node pool.", pod.Name, noun, strings.Join(quoted, ", "))
				} else {
					cleanMsg := strings.TrimSuffix(strings.TrimSpace(cond.Message), ".")
					message = fmt.Sprintf("Pod %s cannot be scheduled onto any available node: %s.", pod.Name, cleanMsg)
				}
				return phase, reason, message
			}
		}
	}

	return phase, reason, message
}

// checkShellSandboxKeys returns a Degraded reason and message when the Secret the
// sandbox mounts its authorized_keys from does not exist, or "" when it does.
//
// A read error other than NotFound returns "" as well. This runs after every object
// is applied and its only job is to phrase a status; an API blip must not turn a
// healthy agent Degraded on a claim this function could not check.
//
// The read goes through r.APIReader. Secrets are the one type the manager's cache does not
// already hold, and a cached Get of an unwatched type starts a cluster-wide informer that
// holds every Secret in the cluster in operator memory and blocks in WaitForCacheSync
// wherever list/watch on secrets is trimmed from manager-role.
func (r *PlatformAgentReconciler) checkShellSandboxKeys(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (string, string) {
	reader := r.APIReader
	if reader == nil {
		reader = r.Client
	}
	if reader == nil {
		return "", ""
	}
	name := shellSandboxAuthorizedKeysSecretName(agent)
	err := reader.Get(ctx, types.NamespacedName{Name: name, Namespace: agent.Namespace}, &corev1.Secret{})
	if err == nil || !errors.IsNotFound(err) {
		return "", ""
	}
	return reasonShellSandboxKeysMissing, shellSandboxKeysMissingMessage(name)
}

// validateRuntimeClass returns the name it could not resolve alongside the
// error, because the caller's Degraded message names it and the error alone
// does not carry it back.
func (r *PlatformAgentReconciler) validateRuntimeClass(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (string, error) {
	for _, rcName := range requestedRuntimeClasses(agent) {
		rc := &nodev1.RuntimeClass{}
		if err := r.Get(ctx, types.NamespacedName{Name: rcName}, rc); err != nil {
			return rcName, err
		}
	}
	return "", nil
}

// requestedRuntimeClasses is every RuntimeClass this CR asks for, deduplicated.
//
// Two pods can name one now — the agent's, and the sandbox's, which is a
// separate field because the two workloads do not want the same runtime. Both
// are checked here rather than each at its own builder because the failure is
// the same failure and the operator already has one message for it: a
// RuntimeClass that does not exist leaves the pod Pending with nothing in the CR
// that explains why, and that is worth catching before either object is applied.
func requestedRuntimeClasses(agent *agentv1alpha1.PlatformAgent) []string {
	var names []string
	add := func(name *string) {
		if name == nil || *name == "" {
			return
		}
		if slices.Contains(names, *name) {
			return
		}
		names = append(names, *name)
	}
	if agent.Spec.Deployment != nil && agent.Spec.Deployment.Availability != nil {
		add(agent.Spec.Deployment.Availability.RuntimeClassName)
	}
	add(shellSandboxRuntimeClassName(agent))
	return names
}

// workloadRenderState says how far the reconcile pass parking the agent on
// Degraded got, and is the argument updateStatusDegraded takes to decide
// which conditions it may touch: VolumesDropped and ReplicasLimited only after
// the render, CredentialProxyExecReady only after the credential broker's
// reconcile. Named rather than a bare value because the answer is not obvious
// from the call site: the refusals read top to bottom and only their position
// in Reconcile says which side of reconcileCredentialProxy and
// reconcileWorkload they are on.
type workloadRenderState int

const (
	// brokerNotReconciled is the refusals above reconcileCredentialProxy,
	// which return with the broker and its exec tier untouched:
	// ReservedServiceAccountName, RestrictedServiceAccountName, ForbiddenVolumeMount,
	// ShellSandboxCannotBeDisabled, RuntimeClassNotFound, UniverseDomainMismatch.
	brokerNotReconciled workloadRenderState = iota
	// workloadNotRendered is the refusals between the broker's reconcile and
	// the render, which return with the workload untouched:
	// EgressAllowlistRefused, and A2ACredsSecretUnowned from the ensure
	// before the workload.
	workloadNotRendered
	// workloadRendered is the refusals below the render: A2AProvisionFailed,
	// A2ATLSSecretHeld, ShellSandboxKeysMissing, and A2ACredsSecretUnowned
	// when the A2A stack's own ensure meets a Secret planted mid-pass.
	workloadRendered
)

// degradedStatusCurrent reports whether the given PlatformAgent's status matches
// what updateStatusDegraded would write. The comparison is keyed on phase, the Ready
// condition's status, reason, message, and observedGeneration, plus the rendered-gated
// VolumesDropped, ContainersDropped and ReplicasLimited conditions, the DataVolumeNotExpanded condition,
// which is not gated, and the CredentialProxyExecReady condition, which execReady
// leaves out (known false) on a pass that did not reconcile the broker.
func degradedStatusCurrent(agent *agentv1alpha1.PlatformAgent, reason, message string, rendered workloadRenderState, hostPathDroppedMsg string, pv pluginVolumes, containersDroppedMsg string, ps pluginStaging, replicasLimitedMsg, dataVolumeMsg string, dataVolumeKnown bool, execReady credentialProxyExecReadyRead) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, "Ready")
	if existing == nil ||
		agent.Status.Phase != "Degraded" ||
		existing.Status != metav1.ConditionFalse ||
		existing.Reason != reason ||
		existing.Message != message ||
		existing.ObservedGeneration != agent.Generation ||
		!dataVolumeExpansionConditionCurrent(agent, dataVolumeMsg, dataVolumeKnown) ||
		!credentialProxyExecReadyCurrent(agent, execReady) {
		return false
	}
	// Degraded following poller-owned conditions (BusStreamsPresent,
	// SlackConnected and A2ABusServersCurrent) on a park (#5707): read from
	// the agent itself, so the
	// live re-check below judges the live object.
	if edit, _ := parkBusStreamsDegraded(agent); edit != busStreamsDegradedKeep {
		return false
	}
	if rendered != workloadRendered {
		return true
	}
	return hostPathDroppedConditionCurrent(agent, hostPathDroppedMsg, pv) &&
		containersDroppedConditionCurrent(agent, containersDroppedMsg, ps) &&
		replicasLimitedConditionCurrent(agent, replicasLimitedMsg)
}

// updateStatusDegraded parks the agent on a refusal: phase Degraded, and a
// Ready=False condition carrying the reason and message. It writes only when
// something it is about to write differs from what the status already holds.
//
// The gate matters because the PlatformAgent watch has no predicate, so every
// status write re-enqueues the object at once. Without it a CR held on any
// refusal wrote status on every pass: each requeue tick wrote, the write woke
// an echo pass through the watch, and the echo wrote again. The chain stopped
// there only because metav1.Time serializes to the second — the echo's write
// was byte-identical to the one before it, and the API server drops such an
// update without an etcd write, a resourceVersion bump or a watch event.
// Measured, on envtest and on a live install, that was two reconciles and two
// status-write requests (so two API-server audit entries) per 30s tick, with
// resourceVersion and lastReconcileTime moving every tick, for as long as the
// refusal stood (#1392). The comparison is keyed on the phase, the condition's
// status, reason, message and observedGeneration — everything this function
// writes except the timestamps. LastReconcileTime is deliberately not in the
// key: it is stamped with `now`, so including it would make every pass a
// change; and it is not refreshed on a quiet pass, which is what
// updateStatusReady does and what the field's own doc says — it is the time of
// the last status write, not of the last pass.
// The generation witness is the condition's observedGeneration rather than the
// top-level field, for the reason updateStatusReady gives: a CRD that predates
// status.observedGeneration prunes the top-level copy on every write.
//
// rendered says how far the caller got: past reconcileWorkload gates the
// VolumesDropped and ReplicasLimited conditions, and past
// reconcileCredentialProxy gates CredentialProxyExecReady. See
// workloadRenderState.
func (r *PlatformAgentReconciler) updateStatusDegraded(ctx context.Context, agent *agentv1alpha1.PlatformAgent, reason, message string, rendered workloadRenderState) error {
	// VolumesDropped rides along on a pass that rendered, because the strip it
	// reports happens at render and three of the refusals that land here
	// render first (see the condition's own comment). It is in the comparison
	// as well as the write: without that, a CR parked on one of those refusals
	// with an unchanged Ready would leave the condition unwritten forever.
	//
	// A pre-render refusal neither writes it nor clears it. Not writes,
	// because the Pod still running is the previous pass's and the strip may
	// never have reached it; not clears, because a condition already on the CR
	// was written by a pass that did render, and that render is still what the
	// running Pod is -- so it is left exactly as it stands, stale wording and
	// all, until a pass renders again and refreshes or removes it. That errs
	// towards over-reporting a drop that has happened, never towards claiming
	// one that has not. It drops out of the comparison on those passes for the
	// same reason: a term no write can satisfy would make every requeue tick a
	// status write (#1392).
	hostPathDroppedMsg := ""
	attachedPluginVols := attachedPluginVolumesFrom(ctx)
	if rendered == workloadRendered {
		// Qualified the same way updateStatusReady qualifies it. That function
		// reads the roll off the gateway workload it fetches anyway; this one
		// is handed the CR and the refusal and nothing else, so it reads the
		// workload back through gatewayRollIncomplete, which is a cache hit
		// and not an API request. A CR parked on one of these three refusals
		// has exactly the same window as one reading Ready -- the render
		// applied a template and the apply returns before the Pods carrying
		// the hostPath are gone -- so saying it more strongly here would be
		// the one wording that can claim a security property the cluster does
		// not have.
		//
		// Only asked when there is something to report. On the CRs that never
		// carried a hostPath, which is nearly all of them, a parked pass does
		// no workload read at all.
		oldPods := rolloutNotKnownIncomplete
		if len(hostPathVolumes(agent)) > 0 {
			oldPods = r.gatewayRollIncomplete(ctx, agent)
		}
		hostPathDroppedMsg = hostPathDroppedMessage(agent, oldPods, attachedPluginVols)
	}
	// ContainersDropped rides along on the same terms as VolumesDropped: the
	// drop happens at render (#9120).
	containersDroppedMsg := ""
	attachedStaging := attachedPluginStagingFrom(ctx)
	if rendered == workloadRendered {
		containersDroppedMsg = containersDroppedMessage(agent, attachedStaging)
	}
	// ReplicasLimited rides along on the same terms as VolumesDropped: the cap
	// happens at render, so only a pass that rendered writes or clears it.
	replicasLimitedMsg := ""
	if rendered == workloadRendered {
		replicasLimitedMsg = replicasLimitedMessage(agent)
	}
	// DataVolumeNotExpanded rides along on every park, rendered or not:
	// reconcilePVC grows the agent's claim before every refusal but the
	// reserved- and restricted-ServiceAccount ones, and on those the record is the previous
	// pass's, which still describes the claims. An unknown state (no claim
	// read by this process yet) leaves the condition as it stands.
	dataVolumeMsg, dataVolumeKnown := r.dataVolumeExpansionMessage(agent)
	// WriteTokenUnavailable rides along on every park too: it comes from the
	// repository lists and the minter policy ConfigMap, which no refusal
	// changes. A park that cannot read them leaves the condition as it stands.
	writeToken := r.writeTokenUnavailableStatus(ctx, agent)
	// CredentialProxyExecReady on every park that reconciled the broker,
	// rendered or not: the tier is applied before the egress allowlist refusal
	// parks unrendered, and a park can last days (ShellSandboxKeysMissing). A
	// park above the broker's reconcile leaves it as it stands, on the
	// VolumesDropped reasoning: the tier was neither applied nor removed, so a
	// read would follow exec.replicas ahead of the cluster.
	execReady := credentialProxyExecReadyRead{}
	if rendered != brokerNotReconciled {
		execReady = r.readCredentialProxyExecReady(ctx, agent)
	}
	// A park reached few of the profile-namespace sites, so it writes a
	// failure it hit and never clears one.
	profileNamespaceMsg := profileNamespaceFailuresFrom(ctx).message()
	// Foreign pod-template fields, on the same terms: a park writes what it
	// found and never clears. A park stops partway, so every Deployment the
	// pass didn't reach is looked at again first (from the API server, with
	// its remembered scope): without that, a message holding only the early
	// Deployments' findings would replace the condition and drop the rest.
	r.recheckUnappliedForeignTemplateFields(ctx, agent)
	foreignFieldsMsg := foreignTemplateFieldsFrom(ctx).message()
	peers := platformAgentPeersFrom(ctx)
	// A held broker handoff, the same: a park writes it and never clears.
	handoffHeldMsg := credentialProxyHandoffHeldFrom(ctx).message()
	if degradedStatusCurrent(agent, reason, message, rendered, hostPathDroppedMsg, attachedPluginVols, containersDroppedMsg, attachedStaging, replicasLimitedMsg, dataVolumeMsg, dataVolumeKnown, execReady) &&
		writeTokenUnavailableConditionCurrent(agent, writeToken) &&
		profileNamespaceConditionCurrent(agent, profileNamespaceMsg, false) &&
		foreignTemplateFieldsConditionCurrent(agent, foreignFieldsMsg, false) &&
		credentialProxyHandoffHeldConditionCurrent(agent, handoffHeldMsg, false) &&
		singlePlatformAgentConditionCurrent(agent, peers) {
		return nil
	}

	// If the cached agent missed the status condition due to watch event lag,
	// check the live object before attempting an Update that would conflict (409).
	if r.liveAgentSatisfies(ctx, agent, func(live *agentv1alpha1.PlatformAgent) bool {
		return degradedStatusCurrent(live, reason, message, rendered, hostPathDroppedMsg, attachedPluginVols, containersDroppedMsg, attachedStaging, replicasLimitedMsg, dataVolumeMsg, dataVolumeKnown, execReady) &&
			writeTokenUnavailableConditionCurrent(live, writeToken) &&
			profileNamespaceConditionCurrent(live, profileNamespaceMsg, false) &&
			foreignTemplateFieldsConditionCurrent(live, foreignFieldsMsg, false) &&
			credentialProxyHandoffHeldConditionCurrent(live, handoffHeldMsg, false) &&
			singlePlatformAgentConditionCurrent(live, peers)
	}) {
		return nil
	}

	agent.Status.Phase = degradedPhase
	agent.Status.ObservedGeneration = agent.Generation
	now := metav1.Now()
	agent.Status.LastReconcileTime = &now

	condition := metav1.Condition{
		Type:               "Ready",
		Status:             metav1.ConditionFalse,
		Reason:             reason,
		Message:            message,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	}
	meta.SetStatusCondition(&agent.Status.Conditions, condition)
	if rendered == workloadRendered {
		setHostPathDroppedCondition(agent, hostPathDroppedMsg, now, attachedPluginVols)
		setContainersDroppedCondition(agent, containersDroppedMsg, now, attachedStaging)
		setReplicasLimitedCondition(agent, replicasLimitedMsg, now)
	}
	setCredentialProxyExecReadyCondition(agent, execReady, now)
	setDataVolumeExpansionCondition(agent, dataVolumeMsg, dataVolumeKnown, now)
	setWriteTokenUnavailableCondition(agent, writeToken, now)
	setProfileNamespaceCondition(agent, profileNamespaceMsg, false, now)
	setForeignTemplateFieldsCondition(agent, foreignFieldsMsg, false, now)
	setCredentialProxyHandoffHeldCondition(agent, handoffHeldMsg, false, now)
	setSinglePlatformAgentCondition(agent, peers, now)
	// Degraded is updateStatusReady's to rank, and a park returns before it
	// runs; the poller-owned reasons (BusStreamsPresent / A2ABusStreamsMissing,
	// SlackConnected / SlackConnectionFailed and A2ABusServersCurrent /
	// A2ABusServerOutsideMetaGroup) follow their pollers here
	// through a park (parkBusStreamsDegraded).
	edit, busStreams := parkBusStreamsDegraded(agent)
	applyParkBusStreamsDegraded(agent, edit, busStreams, now)
	return r.Status().Update(ctx, agent)
}

// conditionReasonIntegrationWarning is the Event reason for a declaration that
// is valid but does nothing.
const conditionReasonIntegrationWarning = "IntegrationWarning"

// recordIntegrationWarnings writes each of the integration's Warnings() as a
// Warning Event on the PlatformAgent. Admission returns the same warnings, but
// the chart ships the webhook off, and on such an install a credentialed forge
// the broker is not given would otherwise leave no trace: the status is Ready,
// because nothing is invalid. Each warning names a field path and a provider,
// never a repository value, so nothing a clone URL carries reaches an Event.
// The API server aggregates a repeated Event, so writing it on every
// reconcile raises its count rather than adding one per pass.
func (r *PlatformAgentReconciler) recordIntegrationWarnings(agent *agentv1alpha1.PlatformAgent) {
	if agent.Spec.Integration == nil {
		return
	}
	// An external MCP server item that the operator does not give to the
	// broker: an item that the Go list does not know, or one whose
	// credentialsRef names a Secret with a name form of the operator's
	// Secrets, the Secret of a forge's credentialsRef, or a key of the shared
	// credentials Secret that the chart or the operator uses, which only the
	// webhook refuses at admission.
	for _, warning := range agent.Spec.Integration.ExternalMCPServerWarnings() {
		r.recordEvent(agent, corev1.EventTypeWarning, conditionReasonIntegrationWarning, warning)
	}
	resolved, err := agent.Spec.Integration.ResolveGit()
	if err != nil {
		return
	}
	for _, warning := range resolved.Warnings() {
		r.recordEvent(agent, corev1.EventTypeWarning, conditionReasonIntegrationWarning, warning)
	}
}

// reasonDriftDetectorNotStarted is the Event reason for a driftDetector.enabled:
// true the operator turned off (driftDetectorNotHonoured).
const reasonDriftDetectorNotStarted = "DriftDetectorNotStarted"

// recordDriftDetectorNotHonoured writes a Warning Event on an agent whose
// driftDetector.enabled: true is turned off for want of the harness triple or
// for a numeric projectId, naming the fields to fix (#1933). An Event rather
// than a status condition: a condition would change the CRD's status contract
// for one field, and an Event needs no grant the operator lacks.
//
// Once per generation and message, not every reconcile: client-go's spam
// filter shares one Warning budget per object across every reason, so a
// standing misconfiguration written each pass would crowd out the controller's
// other Warnings on the same CR. A spec edit, or an operator restart, writes it
// again.
func (r *PlatformAgentReconciler) recordDriftDetectorNotHonoured(agent *agentv1alpha1.PlatformAgent) {
	reason := driftDetectorNotHonoured(agent)
	objKey := client.ObjectKeyFromObject(agent)
	if reason == "" {
		r.driftDetectorNotHonouredRecorded.Delete(objKey)
		return
	}
	key := fmt.Sprintf("%s\x00%d\x00%s", agent.UID, agent.Generation, reason)
	if prev, loaded := r.driftDetectorNotHonouredRecorded.Swap(objKey, key); loaded && prev == key {
		return
	}
	r.recordEvent(agent, corev1.EventTypeWarning, reasonDriftDetectorNotStarted, reason)
}

// recordEvent writes an Event on obj through the manager's recorder, and
// nothing when there is none: tests and the golden harness build the
// reconciler without one, and no pass depends on an Event having been
// written.
func (r *PlatformAgentReconciler) recordEvent(obj runtime.Object, eventType, reason, message string) {
	if r.Recorder == nil {
		return
	}
	r.Recorder.Event(obj, eventType, reason, message)
}

// SetupWithManager sets up the controller with the Manager.
func (r *PlatformAgentReconciler) SetupWithManager(mgr ctrl.Manager) error {
	if r.DiscoveryClient == nil && mgr != nil && mgr.GetConfig() != nil {
		dc, err := discovery.NewDiscoveryClientForConfig(mgr.GetConfig())
		if err != nil {
			// Not fatal — the operator still reconciles agents without plugins. But the
			// ImageVolume probe fails closed, so without this client every AgentPlugin
			// goes Degraded; say why rather than leaving it to be inferred.
			logf.Log.WithName("platformagent-controller").Error(err,
				"Failed to build discovery client; ImageVolume support cannot be detected and "+
					"AgentPlugins will be reported as Degraded unless the "+
					"kubeagents.x-k8s.io/enable-image-volumes annotation is set")
		} else {
			r.DiscoveryClient = dc
		}
	}

	if r.APIReader == nil && mgr != nil {
		r.APIReader = mgr.GetAPIReader()
	}
	if r.busTopicsStateConn == nil {
		r.busTopicsStateConn = r.operatorTopicsStateConn
	}

	bld := ctrl.NewControllerManagedBy(mgr).
		For(&agentv1alpha1.PlatformAgent{}).
		Owns(&appsv1.Deployment{}).
		Owns(&appsv1.StatefulSet{}).
		Owns(&corev1.ServiceAccount{}).
		Owns(&corev1.PersistentVolumeClaim{}).
		Owns(&corev1.ConfigMap{}).
		Owns(&corev1.Service{}).
		Owns(&networkingv1.NetworkPolicy{}).
		Owns(&policyv1.PodDisruptionBudget{}).
		// The A2A gateway's Lease, so a deletion is seen and the Lease
		// recreated (ensureA2AGatewayLease). The cache holds only Leases
		// carrying a2aGatewayLeaseLabel (ManagerCacheOptions).
		Owns(&coordinationv1.Lease{}, builder.WithPredicates(a2aGatewayLeaseEvents)).
		// Every other PlatformAgent, on a create, a delete or the start of a
		// deletion, so each rewrites its SinglePlatformAgent condition.
		Watches(&agentv1alpha1.PlatformAgent{}, handler.EnqueueRequestsFromMapFunc(enqueueOtherPlatformAgents(mgr.GetClient())),
			builder.WithPredicates(platformAgentPeerEvents))

	enqueueAgentsInNamespace := func(ctx context.Context, namespace string) []reconcile.Request {
		var list agentv1alpha1.PlatformAgentList
		if err := mgr.GetClient().List(ctx, &list, client.InNamespace(namespace)); err != nil {
			return nil
		}
		var reqs []reconcile.Request
		for _, agent := range list.Items {
			reqs = append(reqs, reconcile.Request{
				NamespacedName: types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name},
			})
		}
		return reqs
	}

	// A PlatformAgent's deletion promotes the next oldest agent in its
	// namespace, which is parked until then (platformagent_park.go): enqueue
	// the others so that one renders without waiting for its park requeue.
	bld = bld.Watches(
		&agentv1alpha1.PlatformAgent{},
		handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
			var others []reconcile.Request
			for _, req := range enqueueAgentsInNamespace(ctx, obj.GetNamespace()) {
				if req.Name != obj.GetName() {
					others = append(others, req)
				}
			}
			return others
		}),
		builder.WithPredicates(predicate.Funcs{
			CreateFunc:  func(event.CreateEvent) bool { return false },
			UpdateFunc:  func(event.UpdateEvent) bool { return false },
			DeleteFunc:  func(event.DeleteEvent) bool { return true },
			GenericFunc: func(event.GenericEvent) bool { return false },
		}),
	)

	// Only register AgentPlugin watch if CRD exists in cluster RESTMapper
	gvk := agentv1alpha1.GroupVersion.WithKind("AgentPlugin")
	if mgr != nil && mgr.GetRESTMapper() != nil {
		if _, err := mgr.GetRESTMapper().RESTMapping(gvk.GroupKind(), gvk.Version); err == nil {
			bld = bld.Watches(
				&agentv1alpha1.AgentPlugin{},
				handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
					ext, ok := obj.(*agentv1alpha1.AgentPlugin)
					if !ok {
						return nil
					}
					if ext.Spec.AgentRef != "" {
						return []reconcile.Request{
							{NamespacedName: types.NamespacedName{Namespace: ext.Namespace, Name: ext.Spec.AgentRef}},
						}
					}
					return enqueueAgentsInNamespace(ctx, ext.Namespace)
				}),
				// Status writes on AgentPlugin come from this controller. Without a
				// generation filter each of those writes would re-enqueue the agent that
				// produced it.
				builder.WithPredicates(predicate.GenerationChangedPredicate{}),
			)
		} else {
			logf.Log.WithName("platformagent-controller").Info(
				"AgentPlugin CRD is not installed on cluster; skipping AgentPlugin watch. " +
					"Restart the operator after installing the CRD to enable plugin reconciliation.")
		}
	}

	// Tiers feed the tiers ConfigMap (platformagent_a2a_tiers.go), so a Tier
	// created, edited or deleted re-renders it. Registered only when the CRD
	// is installed.
	tierGVK := agentv1alpha1.GroupVersion.WithKind("Tier")
	if denied := TierAccessDenied(r.RBAC); len(denied) > 0 {
		r.tiersUnreadable = true
		logf.Log.WithName("platformagent-controller").Info(
			"The operator's role cannot read Tiers; skipping the Tier watch and rendering no install-defined tiers. Restart the operator after applying the current ClusterRole.",
			"denied", denied)
	} else if mgr != nil && mgr.GetRESTMapper() != nil {
		if _, err := mgr.GetRESTMapper().RESTMapping(tierGVK.GroupKind(), tierGVK.Version); err == nil {
			bld = bld.Watches(
				&agentv1alpha1.Tier{},
				handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
					return enqueueAgentsInNamespace(ctx, obj.GetNamespace())
				}),
				// The Tier reconciler writes status; only spec changes,
				// creates and deletes change the file.
				builder.WithPredicates(predicate.GenerationChangedPredicate{}),
			)
		}
	}

	// The built-in AgentSchedules (reconcileBuiltinSchedules), so an edit to
	// one, or its deletion, is put back. Spec and deletion only: a schedule's
	// status moves at every slot, and the PlatformAgent pass needn't follow
	// it. Registered only when the CRD is installed and the role reads
	// schedules: an operator image ahead of its CRD or ClusterRole would
	// otherwise never sync the informer, and the manager would stop. Without
	// it the renderer reads and writes no schedule (schedulesUnreadable).
	scheduleGVK := agentv1alpha1.GroupVersion.WithKind("AgentSchedule")
	if denied := AgentScheduleAccessDenied(r.RBAC); len(denied) > 0 {
		r.schedulesUnreadable = true
		logf.Log.WithName("platformagent-controller").Info(
			"The operator's role cannot read AgentSchedules; rendering no built-in schedules. Restart the operator after applying the current ClusterRole.",
			"denied", denied)
	} else if mgr != nil && mgr.GetRESTMapper() != nil {
		if _, err := mgr.GetRESTMapper().RESTMapping(scheduleGVK.GroupKind(), scheduleGVK.Version); err == nil {
			bld = bld.Owns(&agentv1alpha1.AgentSchedule{}, builder.WithPredicates(predicate.GenerationChangedPredicate{}))
		} else {
			r.schedulesUnreadable = true
			logf.Log.WithName("platformagent-controller").Info(
				"The AgentSchedule CRD isn't installed; rendering no built-in schedules. Restart the operator after applying the chart's CRDs.")
		}
	}

	// A namespace's ScheduleRunners list (schedule_runners.go) is put back
	// by its agents' next pass: an edit or a deletion requeues every agent
	// that owns it. Registered only when the CRD is served and the role reads
	// it, like the AgentSchedule watch above.
	runnersGVK := agentv1alpha1.GroupVersion.WithKind("ScheduleRunners")
	if mgr != nil && mgr.GetRESTMapper() != nil && len(ScheduleRunnersReadDenied(r.RBAC)) == 0 {
		if _, err := mgr.GetRESTMapper().RESTMapping(runnersGVK.GroupKind(), runnersGVK.Version); err == nil {
			bld = bld.Watches(&agentv1alpha1.ScheduleRunners{},
				handler.EnqueueRequestForOwner(mgr.GetScheme(), mgr.GetRESTMapper(), &agentv1alpha1.PlatformAgent{}))
		}
	}

	// AgentProfiles feed the identity map, so a profile created, edited or
	// deleted re-renders it. Registered only when the CRD is installed, like
	// AgentPlugin's watch above.
	profileGVK := agentv1alpha1.GroupVersion.WithKind("AgentProfile")
	if mgr != nil && mgr.GetRESTMapper() != nil {
		_, err := mgr.GetRESTMapper().RESTMapping(profileGVK.GroupKind(), profileGVK.Version)
		denied := AgentProfileAccessDenied(r.RBAC)
		watch, unreadable := agentProfileWatchPlan(err, denied)
		switch {
		case unreadable:
			r.agentProfilesUnreadable = true
			logf.Log.WithName("platformagent-controller").Info(
				"The operator's role cannot read AgentProfiles; skipping the AgentProfile watch and rendering no profile identities. Restart the operator after applying the current ClusterRole.",
				"denied", denied)
		case watch:
			bld = bld.Watches(
				&agentv1alpha1.AgentProfile{},
				handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
					return enqueueAgentsInNamespace(ctx, obj.GetNamespace())
				}),
				// The AgentProfile reconciler writes status. Spec changes,
				// creates and deletes change the map; status.renderedTiers
				// also picks the incumbent unattended tier, but it changes
				// only on a pass that a spec or Tier change started, which
				// enqueues this controller too.
				// The end-tier-drain annotation too (#5850): it changes no
				// generation, and the dispatch config this pass writes is
				// where the end takes effect.
				builder.WithPredicates(predicate.Or(predicate.GenerationChangedPredicate{}, endTierDrainChanged())),
			).Watches(
				// Whether a profile gets a map entry also depends on its
				// operator-created ServiceAccounts (a foreign one under
				// such a name keeps it out: agentProfileServiceAccountIsForeign),
				// and those are the profile's, not the agent's, so Owns()
				// above never fires for them. They live in the profile
				// namespace, which maps to the agent beside it.
				&corev1.ServiceAccount{},
				handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
					agentNS, ok := agentNamespaceOfProfileServiceAccount(obj.GetNamespace())
					if !ok {
						return nil
					}
					return enqueueAgentsInNamespace(ctx, agentNS)
				}),
				builder.WithPredicates(predicate.NewPredicateFuncs(func(obj client.Object) bool {
					return strings.HasPrefix(obj.GetName(), agentProfileServiceAccountPrefix)
				})),
			)
		default:
			logf.Log.WithName("platformagent-controller").Info(
				"AgentProfile CRD is not installed on cluster; skipping AgentProfile watch.")
		}
	}

	return bld.
		Watches(
			&rbacv1.ClusterRoleBinding{},
			handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
				parts := strings.Split(obj.GetName(), ":") // format: kubeagents:<role>:<namespace>:<name>
				if len(parts) == 4 && parts[0] == "kubeagents" {
					return []reconcile.Request{{NamespacedName: types.NamespacedName{Namespace: parts[2], Name: parts[3]}}}
				}
				return nil
			}),
		).
		Watches(
			&rbacv1.ClusterRole{},
			handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
				parts := strings.Split(obj.GetName(), ":") // format: kubeagents:<role>:<namespace>:<name>
				if len(parts) == 4 && parts[0] == "kubeagents" {
					return []reconcile.Request{{NamespacedName: types.NamespacedName{Namespace: parts[2], Name: parts[3]}}}
				}
				return nil
			}),
		).
		Watches(
			&rbacv1.RoleBinding{},
			handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
				parts := strings.Split(obj.GetName(), ":") // format: kubeagents:<role>:<namespace>:<name>
				if len(parts) == 4 && parts[0] == "kubeagents" {
					return []reconcile.Request{{NamespacedName: types.NamespacedName{Namespace: parts[2], Name: parts[3]}}}
				}
				return nil
			}),
		).
		Watches(
			&rbacv1.Role{},
			handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
				parts := strings.Split(obj.GetName(), ":") // format: kubeagents:<role>:<namespace>:<name>
				if len(parts) == 4 && parts[0] == "kubeagents" {
					return []reconcile.Request{{NamespacedName: types.NamespacedName{Namespace: parts[2], Name: parts[3]}}}
				}
				return nil
			}),
		).
		Watches(
			&networkingv1.NetworkPolicy{},
			handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
				// A profile fence carries no owner reference, so Owns()
				// never maps it: re-reconcile its agent when it is created,
				// changed or deleted, so the bus and LiteLLM stop admitting
				// a namespace whose fence is gone, and LiteLLM admits one
				// the pass after its fence lands.
				if agent, ok := agentOfProfileFence(obj); ok {
					return []reconcile.Request{{NamespacedName: agent}}
				}
				if obj.GetName() != litellmNetworkPolicyName {
					return nil
				}
				return enqueueAgentsInNamespace(ctx, obj.GetNamespace())
			}),
			builder.WithPredicates(predicate.ResourceVersionChangedPredicate{}),
		).
		Watches(
			&appsv1.Deployment{},
			handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
				if obj.GetName() != litellmDeploymentName {
					return nil
				}
				return enqueueAgentsInNamespace(ctx, obj.GetNamespace())
			}),
			builder.WithPredicates(predicate.GenerationChangedPredicate{}),
		).
		Watches(
			&corev1.ConfigMap{},
			handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
				return liteLLMConfigMapRequests(ctx, obj, enqueueAgentsInNamespace)
			}),
			builder.WithPredicates(predicate.ResourceVersionChangedPredicate{}),
		).
		Named("platformagent").
		Complete(r)
}

func isCRDNotInstalledError(err error) bool {
	if err == nil {
		return false
	}
	if meta.IsNoMatchError(err) || errors.IsNotFound(err) {
		return true
	}
	msg := err.Error()
	return strings.Contains(msg, "no matches for kind") ||
		strings.Contains(msg, "could not find the requested resource") ||
		strings.Contains(msg, "failed to get restmapping")
}

func (r *PlatformAgentReconciler) resolveAgentPlugins(ctx context.Context, agent *agentv1alpha1.PlatformAgent) ([]*agentv1alpha1.AgentPlugin, error) {
	var extList agentv1alpha1.AgentPluginList
	if err := r.List(ctx, &extList, client.InNamespace(agent.Namespace)); err != nil {
		if isCRDNotInstalledError(err) {
			logf.Log.WithName("platformagent-controller").Info("AgentPlugin CRD is not installed on cluster; skipping plugin resolution", "namespace", agent.Namespace)
			return nil, nil
		}
		return nil, err
	}

	var matching []*agentv1alpha1.AgentPlugin
	for i := range extList.Items {
		ext := &extList.Items[i]
		if ext.Spec.AgentRef == agent.Name {
			matching = append(matching, ext)
		}
	}

	slices.SortFunc(matching, func(a, b *agentv1alpha1.AgentPlugin) int {
		return strings.Compare(a.Name, b.Name)
	})

	return matching, nil
}

// isImageVolumeSupported reports whether OCI image volumes may be attached for the
// given agent.
//
// The check fails closed: if the cluster capability cannot be established, image
// volumes are treated as unsupported. Mounting an unsupported ImageVolume makes the
// API server reject the entire Deployment, which would take the agent down rather
// than merely leaving its plugins unloaded — so an unknown answer must mean "no".
// The enable-image-volumes annotation is an explicit operator override and wins over
// discovery in both directions, which is how 1.33/1.34 clusters that have the feature
// gate turned on manually opt back in.
func isImageVolumeSupported(dc discovery.DiscoveryInterface, agent *agentv1alpha1.PlatformAgent) bool {
	if agent != nil && agent.Annotations != nil {
		if val, ok := agent.Annotations["kubeagents.x-k8s.io/enable-image-volumes"]; ok {
			return strings.EqualFold(strings.TrimSpace(val), "true")
		}
	}
	supported, _ := clusterImageVolumeSupport(dc)
	return supported
}

// isGKEAutopilot probes the API server for GKE Autopilot specific API resources.
// It returns:
//   - isAutopilot: true if allowlistedworkloads is found under the auto.gke.io API group.
//   - determined: true if the determination is authoritative. Returns false if transient
//     discovery errors (network failures, 503, timeouts) prevented establishing cluster type.
func isGKEAutopilot(dc discovery.DiscoveryInterface) (isAutopilot bool, determined bool) {
	if dc == nil {
		return false, false
	}
	defer func() {
		if r := recover(); r != nil {
			isAutopilot = false
			determined = false
		}
	}()

	groups, err := dc.ServerGroups()
	if err != nil || groups == nil {
		return false, false
	}

	var autoGroup *metav1.APIGroup
	for i := range groups.Groups {
		if groups.Groups[i].Name == gkeAutopilotAPIGroup {
			autoGroup = &groups.Groups[i]
			break
		}
	}
	if autoGroup == nil {
		// The API server responded with its API groups and auto.gke.io is absent:
		// authoritatively not an Autopilot cluster.
		return false, true
	}

	// Collect versions to probe, checking PreferredVersion first if available.
	versionsToCheck := make([]string, 0, len(autoGroup.Versions)+1)
	if autoGroup.PreferredVersion.GroupVersion != "" {
		versionsToCheck = append(versionsToCheck, autoGroup.PreferredVersion.GroupVersion)
	}
	for _, gv := range autoGroup.Versions {
		if gv.GroupVersion != "" && !slices.Contains(versionsToCheck, gv.GroupVersion) {
			versionsToCheck = append(versionsToCheck, gv.GroupVersion)
		}
	}
	if len(versionsToCheck) == 0 {
		versionsToCheck = append(versionsToCheck, gkeAutopilotDefaultGroupVersion)
	}

	hasTransientError := false
	for _, gv := range versionsToCheck {
		resList, err := dc.ServerResourcesForGroupVersion(gv)
		if err != nil {
			if !errors.IsNotFound(err) {
				hasTransientError = true
			}
			continue
		}
		if resList == nil {
			continue
		}
		for _, r := range resList.APIResources {
			if r.Name == gkeAutopilotAllowlistedWorkloadsResource {
				return true, true
			}
		}
	}

	if hasTransientError {
		return false, false
	}
	return false, true
}

// clusterImageVolumeSupport probes the API server for ImageVolume support.
//
// determined reports whether the answer is authoritative. When the capability cannot be
// established — no discovery client, an unreachable API server, an unparseable version,
// or a transient discovery failure probing Autopilot resources — supported is false and
// determined is false: the caller must fail closed for this pass but must not remember
// the answer, because the next probe may succeed.
func clusterImageVolumeSupport(dc discovery.DiscoveryInterface) (supported bool, determined bool) {
	log := logf.Log.WithName("platformagent-controller")
	const override = "Set the kubeagents.x-k8s.io/enable-image-volumes annotation to override."

	if dc == nil {
		log.Info("No discovery client available to verify ImageVolume support; assuming unsupported. " + override)
		return false, false
	}
	ver, err := dc.ServerVersion()
	if err != nil {
		log.Error(err, "Failed to query server version to verify ImageVolume support; assuming unsupported. "+override)
		return false, false
	}

	major, errMajor := strconv.Atoi(strings.TrimRight(ver.Major, "+"))
	minorStr := strings.Split(strings.TrimRight(ver.Minor, "+"), ".")[0]
	minor, errMinor := strconv.Atoi(minorStr)
	if errMajor != nil || errMinor != nil {
		log.Info("Could not parse server version to verify ImageVolume support; assuming unsupported. "+override,
			"major", ver.Major, "minor", ver.Minor)
		return false, false
	}

	// Kubernetes < 1.35 does not support native ImageVolumeSource on any cluster type.
	if major < 1 || (major == 1 && minor < 35) {
		return false, true
	}

	// GKE Autopilot clusters enforce GKE Warden admission policies (autopilot-volume-type-limitation)
	// that reject the Image volume type. On Autopilot, fall back to initContainer/emptyDir staging.
	// On GKE Standard (and non-GKE clusters), ImageVolumeSource is supported natively on Kubernetes 1.35+.
	autopilot, determined := isGKEAutopilot(dc)
	if !determined {
		log.Info("Could not determine whether cluster is GKE Autopilot due to discovery failure; assuming unsupported. " + override)
		return false, false
	}
	if autopilot {
		log.Info("GKE Autopilot cluster detected; using initContainer plugin staging fallback. " + override)
		return false, true
	}

	return true, true
}

// imageVolumeSupported resolves the cluster ImageVolume capability and reuses it for
// subsequent reconciles. Only an authoritative answer is cached: a transient discovery
// failure must not pin every plugin to Degraded until the operator restarts. Per-agent
// annotation overrides are evaluated on every call, since those change without a restart.
func (r *PlatformAgentReconciler) imageVolumeSupported(agent *agentv1alpha1.PlatformAgent) bool {
	if agent != nil && agent.Annotations != nil {
		if val, ok := agent.Annotations["kubeagents.x-k8s.io/enable-image-volumes"]; ok {
			return strings.EqualFold(strings.TrimSpace(val), "true")
		}
	}

	r.imageVolumeMu.Lock()
	defer r.imageVolumeMu.Unlock()
	if r.imageVolumeResolved {
		return r.clusterImageVolumes
	}
	supported, determined := clusterImageVolumeSupport(r.DiscoveryClient)
	if determined {
		r.clusterImageVolumes = supported
		r.imageVolumeResolved = true
	}
	return supported
}

// clusterAutopilot reports whether the cluster is GKE Autopilot, from
// discovery (isGKEAutopilot), and reuses an authoritative answer. An answer
// discovery could not give is (false, false) and is asked again on the next
// reconcile; the caller decides what to render meanwhile
// (liveCredentialProxyAutopilot).
func (r *PlatformAgentReconciler) clusterAutopilot() (autopilot bool, determined bool) {
	r.autopilotMu.Lock()
	defer r.autopilotMu.Unlock()
	if r.autopilotResolved {
		return r.autopilot, true
	}
	autopilot, determined = isGKEAutopilot(r.DiscoveryClient)
	if !determined {
		logf.Log.WithName("platformagent-controller").Info("Could not determine whether cluster is GKE Autopilot due to discovery failure; rendering the credential proxy for the cluster type it was last rendered for, else Standard, until discovery answers.")
		return false, false
	}
	r.autopilot = autopilot
	r.autopilotResolved = true
	return autopilot, true
}

// credentialProxyAutopilot is the cluster type the credential proxy is rendered
// at: discovery's answer, or, while discovery cannot give one, the type the
// running proxy was last rendered for (liveCredentialProxyAutopilot). recorded
// reports whether the type is one to write to the proxy's cluster-type
// annotation. The render and the sizing reads (sizingAutopilot) both use it,
// so sizing measures and compares the proxy at the requests it runs at.
func (r *PlatformAgentReconciler) credentialProxyAutopilot(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (autopilot bool, recorded bool, err error) {
	if autopilot, determined := r.clusterAutopilot(); determined {
		return autopilot, true, nil
	}
	return r.liveCredentialProxyAutopilot(ctx, agent)
}

// liveCredentialProxyAutopilot picks the cluster type to render the proxy at
// while discovery cannot say: the one the running proxy was last rendered for.
// Rendering the Standard requests over a proxy running at the Autopilot ones
// would restart it (its Deployment is Recreate), and again once discovery
// answers. The type is read from credentialProxyClusterTypeAnnotation, which
// holds across a CR edit and an operator upgrade that moves the defaults. A
// Deployment an older operator wrote has no annotation, so the type is then
// the one whose requests, for this CR, the proxy already carries. The requests
// are still computed from the current CR, so an edit made meanwhile is
// applied. With no proxy yet, or one matching neither render, it is Standard:
// a smaller request than Autopilot wants delays the broker's CPU, where a
// larger one than a Standard node can fit leaves it Pending.
func (r *PlatformAgentReconciler) liveCredentialProxyAutopilot(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (autopilot bool, recorded bool, err error) {
	live := &appsv1.Deployment{}
	if err := r.Get(ctx, client.ObjectKey{Name: credentialBrokerName(agent), Namespace: agent.Namespace}, live); err != nil {
		if errors.IsNotFound(err) {
			return false, false, nil
		}
		return false, false, fmt.Errorf("failed to read the credential proxy Deployment: %w", err)
	}
	switch live.Annotations[credentialProxyClusterTypeAnnotation] {
	case credentialProxyClusterTypeAutopilot:
		return true, true, nil
	case credentialProxyClusterTypeStandard:
		return false, true, nil
	}
	for _, c := range live.Spec.Template.Spec.Containers {
		if c.Name != credentialProxyContainerName {
			continue
		}
		want := renderedCredentialProxyResourcesAt(agent.Spec.Deployment, true, renderedSizingTier(agent)).Requests
		for _, name := range []corev1.ResourceName{corev1.ResourceCPU, corev1.ResourceMemory} {
			have, ok := c.Resources.Requests[name]
			wantQ := want[name]
			if !ok || have.Cmp(wantQ) != 0 {
				return false, false, nil
			}
		}
		return true, false, nil
	}
	return false, false, nil
}

type pluginFailure struct {
	reason  string
	message string
}

// evaluatePluginReadiness decides a plugin's Ready condition. failure is the
// detected failure (image pull or staging container exit), nil otherwise.
func evaluatePluginReadiness(
	agent *agentv1alpha1.PlatformAgent,
	plugin *agentv1alpha1.AgentPlugin,
	imageVolumeSupported bool,
	duplicate bool,
	failure *pluginFailure,
) (phase string, condition metav1.Condition) {
	degraded := func(reason, message string) (string, metav1.Condition) {
		return "Degraded", metav1.Condition{
			Type: "Ready", Status: metav1.ConditionFalse, Reason: reason, Message: message,
		}
	}

	switch {
	case !isValidPluginName(plugin.Name):
		return degraded("InvalidPluginName", fmt.Sprintf(
			"Plugin name '%s' must start with a lowercase letter and contain only lowercase letters and digits (max 56 characters).",
			plugin.Name))
	case duplicate:
		return degraded("DuplicatePluginName", fmt.Sprintf(
			"Plugin name '%s' collides with built-in or already registered plugin.", plugin.Name))
	case failure != nil:
		if failure.reason == pluginFailureReasonImagePull {
			// The image volume is part of the agent's pod spec, so an unpullable plugin
			// image keeps the whole agent pod from starting. Reporting Ready here would
			// point whoever is debugging the outage away from its actual cause.
			return degraded(pluginFailureReasonImagePull, fmt.Sprintf(
				"Plugin image '%s' could not be pulled, which is blocking agent %s from starting: %s",
				plugin.Spec.Image, agent.Name, failure.message))
		}
		return degraded(failure.reason, fmt.Sprintf(
			"Plugin staging failed for agent %s: %s", agent.Name, failure.message))
	}

	message := fmt.Sprintf("Plugin successfully applied to agent %s.", agent.Name)
	if !imageVolumeSupported {
		message = fmt.Sprintf("Plugin successfully staged via init container for agent %s (ImageVolumeSource unsupported).", agent.Name)
	}
	if issues := append(pluginConfigIssues(plugin), pubsubRouteIssues(agent, plugin)...); len(issues) > 0 {
		message = fmt.Sprintf("%s %s", message, strings.Join(issues, " "))
	}
	return "Ready", metav1.Condition{
		Type: "Ready", Status: metav1.ConditionTrue, Reason: "Applied", Message: message,
	}
}

func (r *PlatformAgentReconciler) updatePluginStatuses(ctx context.Context, agent *agentv1alpha1.PlatformAgent, plugins []*agentv1alpha1.AgentPlugin, imageVolumeSupported bool) {
	now := metav1.Now()
	seenNames := make(map[string]bool)
	pluginFailures, err := r.detectPluginFailures(ctx, agent, plugins)
	if err != nil {
		// Every status below is derived from that read: with no failures to
		// find, a plugin stuck in ImagePullBackOff is written Ready/Applied,
		// and the patch re-enqueues the agent through the AgentPlugin watch so
		// the next pass undoes it. Leave the statuses standing for this pass
		// instead; the requeue brings the scan back.
		logf.FromContext(ctx).Error(err, "could not read the gateway's pods, so no AgentPlugin status is written this pass")
		return
	}

	for _, plugin := range plugins {
		original := plugin.DeepCopy()
		patch := client.MergeFrom(original)
		if !slices.Contains(plugin.Status.TargetAgents, agent.Name) {
			plugin.Status.TargetAgents = append(plugin.Status.TargetAgents, agent.Name)
		}
		plugin.Status.ObservedGeneration = plugin.Generation

		normName := normalizePluginName(plugin.Name)
		duplicate := IsBuiltInPlugin(plugin.Name) || seenNames[normName]
		seenNames[normName] = true

		var failure *pluginFailure
		if f, exists := pluginFailures[plugin.Name]; exists {
			failure = &f
		}
		phase, condition := evaluatePluginReadiness(agent, plugin, imageVolumeSupported, duplicate, failure)
		condition.LastTransitionTime = now
		plugin.Status.Phase = phase
		meta.SetStatusCondition(&plugin.Status.Conditions, condition)

		// Only write when something other than the timestamp actually moved. Stamping
		// LastUpdated on every pass would make each reconcile issue a PATCH, and each
		// PATCH re-enqueue the agent through the AgentPlugin watch. Logging is gated on
		// the same check: a standing misconfiguration is already reported in status, so
		// repeating it every reconcile is noise, not signal.
		if pluginStatusEqual(&original.Status, &plugin.Status) {
			continue
		}
		plugin.Status.LastUpdated = &now
		logPluginCondition(plugin, condition)

		if err := r.Status().Patch(ctx, plugin, patch); err != nil {
			logf.Log.WithName("platformagent-controller").Error(err, "Failed to update AgentPlugin status", "plugin", plugin.Name)
		}
	}
}

// logPluginCondition emits one log line per genuine status transition.
func logPluginCondition(plugin *agentv1alpha1.AgentPlugin, condition metav1.Condition) {
	log := logf.Log.WithName("platformagent-controller")
	if condition.Status == metav1.ConditionTrue {
		// Surfaced as an error so operators notice keys silently dropped from config.yaml.
		for _, issue := range pluginConfigIssues(plugin) {
			log.Error(fmt.Errorf("%s", issue), "ignoring plugin config key outside allowed subtrees",
				"plugin", plugin.Name)
		}
		log.Info("AgentPlugin ready", "plugin", plugin.Name, "message", condition.Message)
		return
	}
	log.Error(fmt.Errorf("%s", condition.Message), "AgentPlugin degraded",
		"plugin", plugin.Name, "reason", condition.Reason)
}

// detectPluginFailures maps plugin name to its detected failure when the agent pod
// cannot pull the plugin image or when staging the plugin via init container fails.
//
// The error is the pod read's, and it is returned rather than folded into an
// empty map because the two mean opposite things to the caller: no failures is
// "every plugin is applied", which is a claim, and a read that did not happen
// supports no claim at all. The read goes to the API server (podReader), so it
// can fail for a reason outside this install.
func (r *PlatformAgentReconciler) detectPluginFailures(ctx context.Context, agent *agentv1alpha1.PlatformAgent, plugins []*agentv1alpha1.AgentPlugin) (map[string]pluginFailure, error) {
	failures := map[string]pluginFailure{}
	if len(plugins) == 0 {
		return failures, nil
	}

	podList := &corev1.PodList{}
	if err := r.podReader().List(ctx, podList, client.InNamespace(agent.Namespace),
		client.MatchingLabels{"app": agent.Name + "-gateway"}); err != nil {
		return failures, fmt.Errorf("listing the gateway's pods for the plugin scan: %w", err)
	}

	for _, pod := range podList.Items {
		if !pod.DeletionTimestamp.IsZero() {
			continue
		}
		// 1. Check init container statuses for staging failures or image pull
		// issues: only those of the staging containers the operator rendered
		// in this pod. A CR init container under a staging name is not the
		// plugin's, and its failure is not the plugin's either (#9120).
		staging := map[string]bool{}
		stager := ""
		for _, c := range pod.Spec.InitContainers {
			if isOperatorStagerContainer(c) {
				stager = c.Image
			}
			for _, plugin := range plugins {
				if isOperatorStagingContainer(c, plugin) {
					staging[c.Name] = true
				}
			}
		}
		// The stager runs ahead of every staging container, so while it fails
		// none of them starts and each plugin staged here waits on it: each is
		// reported with the stager's failure, not left looking healthy (#9327).
		if stager != "" {
			if f, failed := stagerFailure(pod.Status.InitContainerStatuses, stager); failed {
				for _, plugin := range plugins {
					if staging[buildPluginStagingContainerName(plugin.Name)] {
						failures[plugin.Name] = f
					}
				}
			}
		}
		for _, cs := range pod.Status.InitContainerStatuses {
			for _, plugin := range plugins {
				if cs.Name != buildPluginStagingContainerName(plugin.Name) || !staging[cs.Name] {
					continue
				}
				if w := cs.State.Waiting; w != nil {
					if w.Reason == "ImagePullBackOff" || w.Reason == "ErrImagePull" {
						failures[plugin.Name] = pluginFailure{
							reason:  pluginFailureReasonImagePull,
							message: w.Message,
						}
					} else if w.Reason != reasonContainerCreating && w.Reason != reasonPodInitializing {
						msg := w.Message
						if cs.LastTerminationState.Terminated != nil && cs.LastTerminationState.Terminated.ExitCode != 0 {
							term := cs.LastTerminationState.Terminated
							msg = formatStagingFailureMessage(term.ExitCode, term.Message, plugin.Spec.Image, stagesWithShell(pod.Spec, cs.Name))
						} else if stagesWithShell(pod.Spec, cs.Name) && isMissingShellFailure(0, w.Message) {
							msg = fmt.Sprintf("staging init container failed (%s): plugin image '%s' may be outdated or missing /bin/sh (init container staging requires a minimal shell such as busybox:musl or alpine)", w.Reason, plugin.Spec.Image) + stagerFallbackNote()
						} else if msg == "" {
							msg = fmt.Sprintf("staging init container failed: %s", w.Reason)
						}
						failures[plugin.Name] = pluginFailure{
							reason:  pluginFailureReasonStaging,
							message: msg,
						}
					}
				} else if t := cs.State.Terminated; t != nil && t.ExitCode != 0 {
					failures[plugin.Name] = pluginFailure{
						reason:  pluginFailureReasonStaging,
						message: formatStagingFailureMessage(t.ExitCode, t.Message, plugin.Spec.Image, stagesWithShell(pod.Spec, cs.Name)),
					}
				}
			}
		}

		// 2. Check main container waiting on image volumes (ImageVolumeSource)
		for _, cs := range pod.Status.ContainerStatuses {
			w := cs.State.Waiting
			if w == nil || (w.Reason != "ImagePullBackOff" && w.Reason != "ErrImagePull") {
				continue
			}
			for _, plugin := range plugins {
				if imageReferencedIn(w.Message, plugin.Spec.Image) {
					failures[plugin.Name] = pluginFailure{
						reason:  pluginFailureReasonImagePull,
						message: w.Message,
					}
				}
			}
		}
	}
	return failures, nil
}

// stagerFailure is the plugins' failure when the stager's init container
// status shows it cannot run: its image (the operator's own) not pulled, or
// the install exiting non-zero. A stager still being created or started is
// not a failure.
func stagerFailure(statuses []corev1.ContainerStatus, image string) (pluginFailure, bool) {
	for _, cs := range statuses {
		if cs.Name != profilepod.StagerName {
			continue
		}
		prefix := fmt.Sprintf("the staging copier init container %s (operator image %s) did not run, so no plugin was staged", profilepod.StagerName, image)
		if w := cs.State.Waiting; w != nil {
			if w.Reason == "ImagePullBackOff" || w.Reason == "ErrImagePull" {
				return pluginFailure{reason: pluginFailureReasonImagePull, message: fmt.Sprintf("%s: %s", prefix, w.Message)}, true
			}
			if w.Reason == reasonContainerCreating || w.Reason == reasonPodInitializing {
				return pluginFailure{}, false
			}
			msg := w.Reason
			if t := cs.LastTerminationState.Terminated; t != nil && t.ExitCode != 0 {
				msg = fmt.Sprintf("exited with code %d", t.ExitCode)
				if t.Message != "" {
					msg += fmt.Sprintf(" (%s)", t.Message)
				}
			} else if w.Message != "" {
				msg = fmt.Sprintf("%s: %s", w.Reason, w.Message)
			}
			return pluginFailure{reason: pluginFailureReasonStaging, message: fmt.Sprintf("%s: %s", prefix, msg)}, true
		}
		if t := cs.State.Terminated; t != nil && t.ExitCode != 0 {
			msg := fmt.Sprintf("exited with code %d", t.ExitCode)
			if t.Message != "" {
				msg += fmt.Sprintf(" (%s)", t.Message)
			}
			return pluginFailure{reason: pluginFailureReasonStaging, message: fmt.Sprintf("%s: %s", prefix, msg)}, true
		}
	}
	return pluginFailure{}, false
}

func isPluginStagingContainer(name string) bool {
	return strings.HasPrefix(name, pluginStagingContainerPrefix)
}

// stagesWithShell is whether the pod's init container of that name runs the
// /bin/sh staging script, the only shape a missing shell can fail. The
// copier shape runs the operator-supplied static copier instead (#9327).
func stagesWithShell(spec corev1.PodSpec, name string) bool {
	for _, c := range spec.InitContainers {
		if c.Name == name {
			return len(c.Command) > 0 && (c.Command[0] == "/bin/sh" || c.Command[0] == "sh")
		}
	}
	return false
}

func isMissingShellFailure(exitCode int32, msg string) bool {
	if exitCode == exitCodeCommandNotFound {
		return true
	}
	for _, marker := range missingShellMessageMarkers {
		if strings.Contains(msg, marker) {
			return true
		}
	}
	return false
}

// formatStagingFailureMessage constructs an informative error message when a staging init container fails.
// If the container exited with code 127 or the failure indicates a missing shell, it clarifies that
// the plugin image may be outdated or missing /bin/sh (required on clusters using init container staging).
// The missing-shell explanation is given only when the container ran the
// shell script: on the copier shape (#9327) an ENOENT from the copier says
// nothing about a shell, and blaming one would send the user the wrong way.
func formatStagingFailureMessage(exitCode int32, termMsg string, pluginImage string, ranShell bool) string {
	baseMsg := fmt.Sprintf("staging init container exited with code %d", exitCode)
	if termMsg != "" {
		baseMsg = fmt.Sprintf("%s (%s)", baseMsg, termMsg)
	}
	if ranShell && isMissingShellFailure(exitCode, termMsg) {
		return fmt.Sprintf("%s: plugin image '%s' may be outdated or missing /bin/sh (init container staging requires a minimal shell such as busybox:musl or alpine)", baseMsg, pluginImage) + stagerFallbackNote()
	}
	return baseMsg
}

// detectPluginImageFailures maps plugin name to the kubelet's message when the agent's
// pod cannot pull that plugin's image. A read that failed yields no entries, which is
// why nothing in the reconcile path uses this: updatePluginStatuses needs to tell that
// case from an install with no failures, and does.
func (r *PlatformAgentReconciler) detectPluginImageFailures(ctx context.Context, agent *agentv1alpha1.PlatformAgent, plugins []*agentv1alpha1.AgentPlugin) map[string]string {
	all, _ := r.detectPluginFailures(ctx, agent, plugins)
	images := map[string]string{}
	for name, f := range all {
		if f.reason == pluginFailureReasonImagePull {
			images[name] = f.message
		}
	}
	return images
}

// isImageRefChar reports whether b could be part of an image reference, and so whether a
// match ending or starting next to it is really a match of some longer reference.
func isImageRefChar(b byte) bool {
	switch {
	case b >= 'a' && b <= 'z', b >= 'A' && b <= 'Z', b >= '0' && b <= '9':
		return true
	case b == '.' || b == '-' || b == '_' || b == '/' || b == ':' || b == '@':
		return true
	}
	return false
}

// imageReferencedIn reports whether message names exactly this image.
//
// A plain substring test is wrong here: "repo/x:v1" occurs inside "repo/x:v10", so a
// failure on one tag would be blamed on a sibling plugin using another. Requiring a
// non-reference character on both sides — kubelet quotes the reference — keeps the match
// to whole references without depending on one exact message format.
func imageReferencedIn(message, image string) bool {
	if image == "" {
		return false
	}
	for offset := 0; offset <= len(message)-len(image); {
		idx := strings.Index(message[offset:], image)
		if idx < 0 {
			return false
		}
		start := offset + idx
		end := start + len(image)
		startOK := start == 0 || !isImageRefChar(message[start-1])
		endOK := end == len(message) || !isImageRefChar(message[end])
		if startOK && endOK {
			return true
		}
		offset = start + 1
	}
	return false
}

// markOrphanedPlugins reports plugins whose agentRef names a PlatformAgent that does not
// exist. Nothing else reconciles them — the resolver only ever sees plugins that match an
// existing agent — so without this a typo in agentRef leaves the plugin permanently
// statusless, with no indication that it will never be applied.
func (r *PlatformAgentReconciler) markOrphanedPlugins(ctx context.Context, namespace, agentName string) {
	var list agentv1alpha1.AgentPluginList
	if err := r.List(ctx, &list, client.InNamespace(namespace)); err != nil {
		if !isCRDNotInstalledError(err) {
			logf.Log.WithName("platformagent-controller").Error(err,
				"Failed to list AgentPlugins while checking for orphans", "namespace", namespace)
		}
		return
	}

	now := metav1.Now()
	for i := range list.Items {
		plugin := &list.Items[i]
		if plugin.Spec.AgentRef != agentName {
			continue
		}

		original := plugin.DeepCopy()
		patch := client.MergeFrom(original)
		plugin.Status.ObservedGeneration = plugin.Generation
		plugin.Status.TargetAgents = nil
		plugin.Status.Phase = degradedPhase
		condition := metav1.Condition{
			Type:               "Ready",
			Status:             metav1.ConditionFalse,
			Reason:             "AgentNotFound",
			Message:            fmt.Sprintf("No PlatformAgent named '%s' exists in namespace '%s'; this plugin is not applied to any agent.", agentName, namespace),
			LastTransitionTime: now,
		}
		meta.SetStatusCondition(&plugin.Status.Conditions, condition)

		if pluginStatusEqual(&original.Status, &plugin.Status) {
			continue
		}
		plugin.Status.LastUpdated = &now
		logPluginCondition(plugin, condition)

		if err := r.Status().Patch(ctx, plugin, patch); err != nil {
			logf.Log.WithName("platformagent-controller").Error(err,
				"Failed to update orphaned AgentPlugin status", "plugin", plugin.Name)
		}
	}
}

// pluginStatusEqual compares two AgentPlugin statuses while ignoring LastUpdated and
// condition timestamps, so that a re-reconcile that reaches the same conclusion is not
// mistaken for a change.
func pluginStatusEqual(a, b *agentv1alpha1.AgentPluginStatus) bool {
	if a.Phase != b.Phase ||
		a.ObservedGeneration != b.ObservedGeneration ||
		!slices.Equal(a.TargetAgents, b.TargetAgents) ||
		len(a.Conditions) != len(b.Conditions) {
		return false
	}
	for i := range a.Conditions {
		ac, bc := a.Conditions[i], b.Conditions[i]
		if ac.Type != bc.Type || ac.Status != bc.Status ||
			ac.Reason != bc.Reason || ac.Message != bc.Message ||
			ac.ObservedGeneration != bc.ObservedGeneration {
			return false
		}
	}
	return true
}

// agentProfileWatchPlan decides, once at setup, whether the PlatformAgent
// controller watches AgentProfiles and whether the identity map may list them.
// A role that cannot read them makes them unreadable whether or not the CRD is
// installed yet: the denial is RBAC's answer alone, and a CRD applied after
// boot would otherwise send the render's cached List into an informer that
// never syncs, blocking the reconcile worker. With the role able to read
// them, the kind is watched when the CRD is installed.
func agentProfileWatchPlan(mapErr error, denied []string) (watch, unreadable bool) {
	if len(denied) > 0 {
		return false, true
	}
	return mapErr == nil, false
}

// apiServerEgressTargets is the Kubernetes API server's addresses for an
// egress rule: the configured IP, the default/kubernetes Service VIP, its
// Endpoints, and the API server CIDR annotation and override, in that order.
// withCustom also takes the custom egress CIDR annotation, between the
// annotation and the override, which is the agent's own policy's list; the
// scope publisher's policy asks for the API server alone.
func (r *PlatformAgentReconciler) apiServerEgressTargets(ctx context.Context, agent *agentv1alpha1.PlatformAgent, withCustom bool) []string {
	var apiTargets []string
	if r.APIServerIP != "" {
		apiTargets = append(apiTargets, r.APIServerIP)
	}

	var k8sSvc corev1.Service
	if err := r.Get(ctx, types.NamespacedName{Namespace: "default", Name: "kubernetes"}, &k8sSvc); err == nil {
		if ip := strings.TrimSpace(k8sSvc.Spec.ClusterIP); ip != "" && ip != "None" && net.ParseIP(ip) != nil {
			apiTargets = append(apiTargets, ip)
		}
	} else if !errors.IsNotFound(err) {
		logf.FromContext(ctx).Info("Failed to discover default/kubernetes Service ClusterIP", "error", err)
	}

	// Use APIReader (live non-cached reader) for default/kubernetes Endpoints to avoid
	// starting an unconstrained cluster-wide Endpoints informer / watch cache.
	endpointsReader := client.Reader(r.Client)
	if r.APIReader != nil {
		endpointsReader = r.APIReader
	}

	var k8sEndpoints corev1.Endpoints
	if err := endpointsReader.Get(ctx, types.NamespacedName{Namespace: "default", Name: "kubernetes"}, &k8sEndpoints); err == nil {
		for _, subset := range k8sEndpoints.Subsets {
			for _, addr := range subset.Addresses {
				if addr.IP != "" {
					apiTargets = append(apiTargets, addr.IP)
				}
			}
		}
	} else if !errors.IsNotFound(err) {
		logf.FromContext(ctx).Info("Failed to discover default/kubernetes Endpoints", "error", err)
	}

	parseCIDRTarget := func(annotationName, raw string) {
		raw = strings.TrimSpace(raw)
		if raw == "" {
			return
		}
		// normalizeCIDRTarget, not a local parse: it takes the address family from
		// the address rather than the mask width, so an IPv4-mapped IPv6 block is
		// measured against the IPv4 floor it will actually print as.
		// ::ffff:a00:0/104 used to clear the /48 IPv6 floor here and land in the
		// list as 10.0.0.0/8; it is now rejected, while ::ffff:a00:0/108 still
		// passes because /108 is the IPv4 /12 that is exactly the floor.
		ipNet, ok := normalizeCIDRTarget(raw, true)
		if !ok {
			logf.FromContext(ctx).Info("Ignoring CIDR in annotation: unparseable, or broader than the /12 (IPv4) or /48 (IPv6) floor", "annotation", annotationName, "cidr", raw)
			return
		}
		apiTargets = append(apiTargets, ipNet.String())
	}

	appendCIDRs := func(sourceName, rawList string) {
		if rawList == "" {
			return
		}
		cidrs := strings.Split(rawList, ",")
		if len(cidrs) > maxCIDRsPerAnnotation {
			logf.FromContext(ctx).Info("Truncating CIDR list to max allowed CIDRs", "source", sourceName, "max", maxCIDRsPerAnnotation, "total", len(cidrs))
			cidrs = cidrs[:maxCIDRsPerAnnotation]
		}
		for _, cidr := range cidrs {
			parseCIDRTarget(sourceName, cidr)
		}
	}

	if agent.Annotations != nil {
		appendCIDRs(AnnotationAPIServerCIDR, agent.Annotations[AnnotationAPIServerCIDR])
		if withCustom {
			appendCIDRs(AnnotationCustomEgressCIDRs, agent.Annotations[AnnotationCustomEgressCIDRs])
		}
	}
	appendCIDRs("KUBERNETES_API_SERVER_CIDR", r.APIServerCIDROverride)
	return apiTargets
}

// pluginRecheckRequeue is when a pass that rechecks plugin status comes back:
// within 30 seconds, sooner for the TASKS wait's threshold pass or the bus
// version walk's next gate read (a2aBusWalkPoll), whichever is due first.
func pluginRecheckRequeue(tasksWait, busWalk time.Duration) time.Duration {
	return minPositive(minPositive(tasksWait, 30*time.Second), busWalk)
}

// requeueNoLaterThan is after, brought forward to d when d is set and sooner.
func requeueNoLaterThan(after, d time.Duration) time.Duration {
	if d > 0 && (after == 0 || after > d) {
		return d
	}
	return after
}
