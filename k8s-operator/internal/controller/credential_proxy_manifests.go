package controller

import (
	"fmt"
	"math/big"
	"slices"
	"strconv"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	policyv1 "k8s.io/api/policy/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The credential proxy: the pod that holds every credential the agent is not
// allowed to see.
//
// It is a Deployment of its own, always. No setting places it in the agent's
// gateway Pod or in the shell sandbox's StatefulSet, because the pod is the
// smallest unit that has an IP and an IP is what GKE resolves Workload Identity
// by. A credential runtime sharing a pod with model-authored code lets that code
// curl 169.254.169.254 and mint the runtime's own GSA token — every credential
// the proxy holds, with the policy layer bypassed entirely. Neither gVisor nor
// NetworkPolicy nor automountServiceAccountToken:false closes that: gVisor's
// boundary is the host kernel rather than the network, runtimeClassName and
// NetworkPolicy are both pod-scoped, and Workload Identity does not read the
// projected token file.
//
// Callers reach it over a ClusterIP on credentialProxyPort and are authenticated
// by TokenReview against CREDENTIAL_PROXY_ALLOWED_CALLERS, which names the
// ServiceAccounts it will serve. buildCredentialProxyNetworkPolicy narrows who
// can open the connection at all, wherever the CNI enforces one.
//
// The boundary costs the proxy a shared working tree. A separate pod cannot
// mount the sandbox's ReadWriteOnce claim, so `git` here operates on the proxy's
// own state volume rather than on the shell's checkout, and a wrapped command
// that names a host path has to pass the content rather than the filename. The
// version-control abstraction is what settles this rather than working around
// it: local git stays in the sandbox against a remoteless checkout, and only the
// remote operations cross to this pod.
//
// spec.security.workloadIdentityFederation is optional hardening on top. It
// moves this pod's cloud identity off the metadata server and onto a projected
// token file the provider's attribute conditions bound. Without it this pod
// takes its Google identity from the Workload Identity annotation on its
// ServiceAccount (agentServiceAccountName), which the gateway Pod no longer
// shares. It narrows what this
// pod may mint; it does not decide where the pod runs.
//
// The split is by role rather than by copy: the same image runs here and in the
// gateway Pod's agent-api-auth container, with CREDENTIAL_PROXY_ROLE selecting
// which of its three services start. See deploy/shared/start-services.sh, and
// the design in docs/designs/agent-shell-sandboxing.md.

// credentialProxyContainerName is the broker container, the one that opens the
// credentialed and the metrics-only listeners; the usage counters poller reads
// the metrics port off this container and no other, and the Downward API
// reference that hands the broker its memory limit names it too.
const credentialProxyContainerName = "envoy-credential-proxy" // #nosec G101 -- Container name, not a credential.

const (
	credentialProxyMaxSurge       = int32(1)
	credentialProxyMaxUnavailable = int32(0)

	credentialProxyReadinessInitialDelaySeconds = int32(5)
	credentialProxyReadinessPeriodSeconds       = int32(10)
	credentialProxyReadinessTimeoutSeconds      = int32(5)
	credentialProxyReadinessFailureThreshold    = int32(3)
)

// credentialProxyClusterTypeAnnotation records, on the proxy Deployment's own
// metadata, the cluster type its requests were rendered for, so a reconcile
// whose Autopilot check fails can keep it (liveCredentialProxyAutopilot). It
// is on the Deployment and not the pod template, so writing it restarts
// nothing. The operator owns it: its apply puts back a hand edit once
// discovery answers, but while discovery fails a hand edit is read as the
// cluster type and can restart the proxy at the other type's requests.
const (
	credentialProxyClusterTypeAnnotation = "kubeagents.x-k8s.io/credential-proxy-cluster-type" // #nosec G101 -- Annotation key, not a credential.
	credentialProxyClusterTypeAutopilot  = "autopilot"
	credentialProxyClusterTypeStandard   = "standard"
)

// credentialProxyPDBMaxUnavailable is the budget's one field, on one replica.
//
// What it does: nothing to any drain. With one pod, desiredHealthy is 1 - 1 =
// 0, so the eviction of a Ready proxy is always allowed, and there is never a
// second pod for a refusal to protect. What it buys is the declaration: this
// pod may be evicted, and leaves by its SIGTERM path
// (install_shutdown_handler in agents/platform/scripts/credential_proxy.py).
// The chart writes the same budget for its single-replica Hindsight
// workloads (charts/kube-agents/templates/pdb.yaml) for the same reason, and
// the obtainability audit never flags maxUnavailable 1 and lets it stand at a
// floor of one (agents/platform/governance/obtainability_audit_sop.md §3.4).
//
// The shapes that would protect something were rejected because each one
// holds a node: minAvailable 1 or maxUnavailable 0 on one replica sets
// disruptionsAllowed to 0 for good, so no node holding the proxy could drain,
// upgrade or scale down without a human deleting the budget, which the same
// audit reports as its critical blocking-pdb finding (§3.4). Two replicas,
// which would let a budget mean something, are the design question
// docs/designs/credential-proxy-single-pod.md records; the budget follows
// the Deployment's scale if that reopens.
const credentialProxyPDBMaxUnavailable = 1

// credentialProxyTerminationGraceSeconds is how long the kubelet waits between
// SIGTERM and SIGKILL for the broker pod. Kubernetes defaults it to 30s, which
// is shorter than the broker's drain: on SIGTERM it refuses new requests and
// gives those in flight up to 30s to finish (SHUTDOWN_DRAIN_SECONDS in
// agents/platform/scripts/credential_proxy.py), ends the commands still
// running and waits up to 5s for their answers, then hands its Chat receipts
// back; the entrypoint waits up to 40s for that (BROKER_RUNTIME_DRAIN_SECONDS
// in deploy/shared/start-services.sh) so the entries in flight end with it. On
// operator-coordinated cutovers, /control/drain drains gracefully first while active-standby RollingUpdate keeps serving; on
// abrupt SIGTERM it falls back to the 30s drain above. An idle broker exits after
// its 3s settle window (SHUTDOWN_SETTLE_SECONDS), as before, so this lengthens
// nothing when there is no work in flight.
const credentialProxyTerminationGraceSeconds int64 = 45

const (
	// Where the federated token and the ADC config derived from it live. Both
	// are inside the proxy container's mount namespace and nowhere else — that
	// containment is the control, so a mount added to the shell container at
	// either path silently undoes this whole design.
	credentialProxyWIFTokenVolume = "credential-proxy-wif-token"      // #nosec G101 -- Volume name, not a credential
	credentialProxyWIFTokenPath   = "/var/run/secrets/kubeagents/wif" // #nosec G101 -- Mount path, not a credential
	credentialProxyWIFTokenFile   = credentialProxyWIFTokenPath + "/token"

	// On credential-proxy-runtime, which is a memory-backed emptyDir: the file
	// names the token path and the impersonation target and is regenerated at
	// every container start, so nothing is gained by letting it reach a disk.
	credentialProxyWIFCredentialFile = "/var/run/credential-proxy/wif-credentials.json" // #nosec G101 -- File path, not a credential

	// What the broker container requests.
	//
	// CPU is sized for a cold pod. After an eviction the replacement passes
	// its readiness probe five seconds in, and the first mints then arrive
	// while the Minty client is still warming up, bounded by
	// MINTY_REQUEST_TIMEOUT_SECONDS in agents/platform/scripts/github_token_refresh.py
	// (gcloud, bounded by GCLOUD_TIMEOUT_SECONDS there, was on this path when
	// the numbers below were taken; it is now the fallback behind the metadata
	// server). Observed on Autopilot,
	// the composition's default, where a pod without bursting has its CPU
	// limit clamped to its request: at 100m the request was the ceiling, the
	// calls timed out for minutes after a start and one throttled pod kept
	// timing out for over an hour. 500m lets a mint finish inside its timeout
	// while the pod warms.
	//
	// Load sets the ceiling: the broker runs every kubectl and gcloud command
	// the agent sends, and the harness load measurement (#4106) found the old
	// 1-CPU limit full from about six clusters, with commands waiting up to
	// the 60 s admission bound at 16, where the broker used about 2.5 cores
	// once it was allowed to. So the limit is 2 CPU, the exec replica's figure
	// (docs/designs/credential-broker-exec-tier.md §3.3, §9 step 0), on every
	// cluster type. How the broker gets there differs by cluster type:
	//   - On Standard the request is scheduling weight and the broker bursts
	//     to its limit when the node has the cores. The small row's request
	//     stays at 500m because a larger one has to fit on one node before
	//     a surge pod or initial replica can schedule; on a small node pool
	//     a 2-CPU request would leave a surged or recreated broker Pending. The
	//     medium and fleet rows (sizing_profile.go) raise the request to 1
	//     and 4 CPU on both cluster types, so on Standard they need a node
	//     that fits it, under an explicit profile and under auto alike; the
	//     quota gate before a step up does not read node capacity (and under
	//     auto an unschedulable surge pod rolls back cleanly after 2m).
	//   - On GKE Autopilot without bursting the limit is clamped to the
	//     request, so only the request buys CPU, and the broker requests 2 CPU
	//     there (credentialProxyAutopilotCPURequest). The operator learns the
	//     cluster type from discovery (isGKEAutopilot), and from the running
	//     proxy while discovery cannot say (liveCredentialProxyAutopilot).
	//
	// Memory. Nothing here holds cluster state. What the container holds is
	// Envoy (53 to 66Mi resident on a live install), the broker process (104Mi
	// measured), the broker's bounded share of each in-flight request's
	// output (about six times CREDENTIAL_PROXY_MAX_OUTPUT_BYTES, 48Mi against
	// the 8 MiB cap), and the child processes: about 102Mi per request for a
	// gcloud listing or a kubectl with its auth plugin, measured on a
	// 143-cluster install. The broker budgets the children itself: it reads
	// this container's limit through credentialProxyMemoryLimitEnv, reserves
	// credentialProxyRequestReserveBytes per admitted request, and admits a
	// request only when the reservations plus the output allowance of the
	// slots in use fit the limit less credentialProxyResidentReserveBytes --
	// ten at once at the 2Gi below, held to eight by the slot cap
	// (credentialProxyMaxConcurrentCommands), which is the upper bound. 2Gi rather than the earlier 1Gi (four at once)
	// because the default kanban cap is six workers, and each can have a
	// brokered command in flight. The sizing test in
	// platformagent_manifests_test.go and ValidateCredentialProxyResources
	// hold the limit to at least two. An install raises the limit through
	// spec.deployment.credentialProxy.resources (resolveCredentialProxyResources
	// merges it over these defaults per key), which raises the admitted count;
	// the caps stay here. Concurrency is bought vertically, not with
	// replicas: the broker is one pod by design
	// (docs/designs/credential-proxy-single-pod.md).
	//
	// What the per-request figure does not cover is cluster size. 102Mi is a
	// listing of a small cluster; kubectl builds the whole list before it
	// prints, and the image's kubectl held 432Mi listing 4,000 pods as JSON
	// and 1.3Gi as YAML (#2025). The budget cannot see that growth, so on a
	// fleet with thousands of objects per cluster the limit has to hold the
	// largest listing the fleet produces for every command that may run at
	// once, plus the fixed resident reserve (192Mi): eight 500Mi listings
	// need about 4.1Gi, not the 2Gi below. The broker measures this itself
	// (kubeagents_credential_proxy_child_peak_rss_bytes and its memory
	// high-water log lines), and that is what a large fleet's override is
	// sized from (#4315).
	//
	// Autopilot enforces a CPU:memory ratio between 1:1 and 1:6.5 GiB per vCPU
	// and raises the smaller request to meet it, so each pair is declared
	// inside the band, and the manifest the operator writes is the pod the
	// cluster admits: the chart's quota preflight sums these lines (the
	// Autopilot pair when the cluster serves auto.gke.io's AllowlistedWorkload),
	// and a namespace quota sized to a smaller figure would pass the preflight
	// and then refuse the pod for the memory the admission added. 500m/1Gi is 2 GiB per vCPU;
	// 2 CPU/2Gi is 1 GiB per vCPU, the floor of the band.
	//
	// Autopilot clamps memory as it clamps CPU: without bursting it sets the
	// container's limits equal to its requests, so there the broker's limit
	// is the Autopilot memory request, and the budget it derives from the
	// limit is sized by it. At 2Gi that is the same budget as Standard's 2Gi
	// limit, ten at once held to eight by the slot cap
	// (TestCredentialProxyBudgetArithmeticAtTheDefaults). The Standard 1Gi
	// request stays above the budget's 544Mi floor
	// (credentialProxyMinimumMemoryLimitBytes) for a cluster discovery could
	// not classify and no running proxy shows as Autopilot, which the operator
	// renders as Standard (liveCredentialProxyAutopilot).
	//
	// A CR that sets a cpu or memory limit without the same request, below
	// the default request, gets that request lowered to its limit
	// (resolveCredentialProxyResources), so it never crosses its request. On
	// Autopilot a lowered memory request also lowers the default CPU request
	// to keep the pair at 1 GiB per vCPU or more, so the band does not raise
	// the memory back over the limit the CR set.
	credentialProxyCPURequest             = "500m"
	credentialProxyMemoryRequest          = "1Gi"
	credentialProxyAutopilotCPURequest    = "2"
	credentialProxyAutopilotMemoryRequest = "2Gi"
	// The band arithmetic above: resource.Quantity reports CPU in millicores,
	// and Autopilot without bursting rounds a CPU request up to a multiple of
	// 250m, so a band-held request is rounded down to one.
	credentialProxyMilliPerCore          int64 = 1000
	credentialProxyAutopilotCPUStepMilli int64 = 250
	// The limits. CPU is the ceiling a mint or a listing may burst to on
	// Standard; memory is what the comment above sizes; ephemeral storage
	// bounds the vcs scratch trees (the broker's own clones of a repository
	// under its state emptyDir) together with /tmp, so a runaway clone fills
	// the container's allowance rather than the node's disk. A CR override
	// that sets only limits.memory keeps all three of the others.
	//
	// The kubelet counts the pod's disk-backed emptyDirs, its writable layer
	// and its logs together against the sum of its containers' ephemeral-storage
	// limits, and this pod has one container, so this limit has to hold the
	// state volume (credentialProxyStateSizeLimit) and /tmp
	// (credentialProxyTmpSizeLimit) at their caps with room left for the layer
	// and the logs: 5Gi + 2Gi + 1Gi. At the earlier 2Gi the kubelet evicted the
	// pod as soon as state, /tmp and logs together crossed 2Gi, three times in
	// ten days on a hyperscale fleet, while the 5Gi cap on the state volume was
	// out of reach (#4314). TestCredentialProxyEphemeralStorageLimitCoversItsEmptyDirs
	// holds the limit above the two caps together.
	//
	// The rows set no ephemeral-storage request and the pod requests 8Gi too:
	// the chart's footprint file and its quota preflight sum it at that figure
	// against requests.ephemeral-storage, and a namespace quota sized to the
	// earlier 2Gi is short by 6Gi. Autopilot sets a pod's ephemeral-storage
	// limit equal to its request whether or not bursting is on, so a request
	// below this limit puts the limit back under the caps there, and the
	// install's default cluster type is where the eviction returns. The render
	// therefore writes the request, equal to the limit
	// (withEphemeralStorageRequest), and does not leave it to admission: on a
	// Deployment admitted when the limit was 2Gi, Autopilot wrote a 2Gi request
	// into the template, no field manager owns it so no apply of the
	// operator's removes it, and Autopilot lowers the 8Gi limit to it. 8Gi
	// stays inside the 10Gi Autopilot admits per pod.
	credentialProxyCPULimit              = "2"
	credentialProxyMemoryLimit           = "2Gi"
	credentialProxyEphemeralStorageLimit = "8Gi"
	// credentialProxyEphemeralStorageHeadroom is the part of the limit above
	// the two emptyDir caps, for the writable layer and the container's logs.
	// The sizing test holds the limit to the caps plus this.
	credentialProxyEphemeralStorageHeadroom = "1Gi"
	// The emptyDir sizeLimits of the broker's /tmp and of its state volume. The
	// state volume holds the commands' HOME (gcloud's config, kubectl's caches),
	// their kubeconfigs, their workspace and TMPDIR, and the vcs scratch trees.
	// It holds no gcloud log files: the broker turns gcloud's file logging off
	// for every command it runs (GCLOUD_FILE_LOGGING_OFF_ENV in
	// credential_proxy.py). With it on, gcloud keeps a log file for each
	// command for 30 days; the exec tier measured about 386KiB a command
	// (#4536), and nothing bounded those files here. The kubelet evicts the
	// pod when either
	// fills, whatever the container's ephemeral-storage limit, and the default
	// render keeps these figures, each under the container's limit so that a
	// runaway in one volume cannot take the other's share. A CR override that
	// raises the limit past credentialProxyEphemeralStorageLimit gives the
	// whole excess to the state volume (credentialProxyEmptyDirSizeLimit),
	// which is what a larger limit is raised for; /tmp keeps its cap, so the
	// two caps and the headroom still add up to the limit at any override.
	credentialProxyTmpSizeLimit    = "2Gi"
	credentialProxyStateSizeLimit  = "5Gi"
	credentialProxyTmpVolumeName   = "credential-proxy-tmp"   // #nosec G101 -- Volume name, not a credential
	credentialProxyStateVolumeName = "credential-proxy-state" // #nosec G101 -- Volume name, not a credential
	// credentialProxyMemoryLimitEnv carries the container's own memory limit
	// in bytes to the broker, which derives its child memory budget from it
	// (credential_proxy.py, child_memory_limit_bytes). A resourceFieldRef the
	// broker reads once at start, so a limit changed by whatever recreates the
	// pod (spec.deployment.credentialProxy.resources, a VPA eviction) is the
	// one it budgets against; an in-place resize is not seen until the next
	// start. In the base env list and so reserved in mergeCredentialProxyEnv,
	// because a CR that could set it would detach the budget from the limit.
	credentialProxyMemoryLimitEnv = "CREDENTIAL_PROXY_MEMORY_LIMIT_BYTES" // #nosec G101 -- Env var name, not a credential
	// credentialProxyStateLimitEnv and credentialProxyTmpLimitEnv carry each
	// scratch emptyDir's rendered sizeLimit, in bytes, to the broker's resource
	// watermark gate (credential_proxy.py, ENV_STATE_LIMIT_BYTES and
	// ENV_TMP_LIMIT_BYTES; tests/test_credential_proxy_sizing_parity.py holds
	// the names equal). statvfs on an emptyDir reports the node's filesystem,
	// not the cap the kubelet evicts the pod on, so the gate sums each volume's
	// tree against the figure given here. Plain values rather than a Downward
	// API field, which has no selector for a volume's sizeLimit; the state
	// figure follows a raised ephemeral-storage override the way the volume
	// does (credentialProxyEmptyDirSizeLimit), /tmp keeps its cap, and an
	// override lowered under the two caps together splits the limit between
	// them (credentialProxyEvictionBytes). The exec tier rewrites both to its
	// own fixed caps (credentialProxyExecTierStateSizeLimit). In the
	// base env list and so reserved in mergeCredentialProxyEnv, because a CR
	// that could set either would detach the gate from the eviction threshold.
	credentialProxyStateLimitEnv = "CREDENTIAL_PROXY_STATE_LIMIT_BYTES" // #nosec G101 -- Env var name, not a credential
	credentialProxyTmpLimitEnv   = "CREDENTIAL_PROXY_TMP_LIMIT_BYTES"   // #nosec G101 -- Env var name, not a credential
	// The child memory budget's terms, in bytes, as the broker declares them
	// (credential_proxy.py: BROKER_RESIDENT_RESERVE_BYTES,
	// REQUEST_CHILD_MEMORY_RESERVE_BYTES, OUTPUT_COPIES_PER_COMMAND). The sizing test reads them, and
	// tests/test_credential_proxy_sizing_parity.py holds them, and
	// credentialProxyMinimumAdmittedRequests below, equal to the broker's;
	// they are declared here rather than in the test so that
	// ValidateCredentialProxyResources reads the same copy. The design
	// (docs/designs/credential-proxy-child-memory-budget.md §2.2) is why each
	// is the size it is. Change the Python side in the same commit.
	credentialProxyResidentReserveBytes   int64 = 192 << 20
	credentialProxyRequestReserveBytes    int64 = 128 << 20
	credentialProxyOutputCopiesPerCommand int64 = 6
	// credentialProxyMinimumAdmittedRequests is the floor the sizing test
	// and ValidateCredentialProxyResources hold the limit to: fewer than two and a
	// listing phase cannot parallelise at all. The broker's counterpart is
	// BUDGET_MINIMUM_ADMITTED_REQUESTS in credential_proxy.py.
	credentialProxyMinimumAdmittedRequests int64 = 2
	// credentialProxyMemoryFloorBytesAtDefaultCap is
	// credentialProxyMinimumMemoryLimitBytes at credentialProxyOutputCapBytes,
	// 544 MiB, declared as a literal so that the copies elsewhere can be
	// compared with it as text. TestCredentialProxyBudgetArithmeticAtTheDefaults
	// holds it to the function, and tests/test_credential_proxy_sizing_parity.py
	// holds it equal to the broker's CHILD_MEMORY_BUDGET_FLOOR_BYTES_AT_DEFAULT_CAP
	// and the chart's kube-agents.credentialProxyMemoryFloorBytes.
	credentialProxyMemoryFloorBytesAtDefaultCap int64 = 570425344
)

// credentialProxyOutputCapBytes is credentialProxyMaxOutputBytes as a count.
// The constant is a string because it is rendered into the container's env;
// the budget arithmetic below needs the number. resource.MustParse at package
// scope fails the binary at init on a malformed literal, which the sizing test
// reaches before any install does.
var credentialProxyOutputCapBytes = ptr.To(resource.MustParse(credentialProxyMaxOutputBytes)).Value()

// credentialProxyRequestCostBytes is what one admitted request costs the
// broker's child memory budget: its child reserve plus the output the broker
// itself may hold for it.
func credentialProxyRequestCostBytes(outputCapBytes int64) int64 {
	return credentialProxyRequestReserveBytes + credentialProxyOutputCopiesPerCommand*outputCapBytes
}

// credentialProxyAdmittedRequests is how many requests the broker admits at
// once under a memory limit, the number its startup line prints.
func credentialProxyAdmittedRequests(limitBytes, outputCapBytes int64) int64 {
	budget := limitBytes - credentialProxyResidentReserveBytes
	if budget <= 0 {
		return 0
	}
	return budget / credentialProxyRequestCostBytes(outputCapBytes)
}

// credentialProxyMinimumMemoryLimitBytes is the smallest limit that admits
// credentialProxyMinimumAdmittedRequests at once.
func credentialProxyMinimumMemoryLimitBytes(outputCapBytes int64) int64 {
	return credentialProxyResidentReserveBytes +
		credentialProxyMinimumAdmittedRequests*credentialProxyRequestCostBytes(outputCapBytes)
}

// withEphemeralStorageRequest is resources with an ephemeral-storage request
// equal to its ephemeral-storage limit where it has the limit and no request
// (credentialProxyEphemeralStorageLimit says why the render states it). A
// request the CR set stands.
func withEphemeralStorageRequest(resources corev1.ResourceRequirements) corev1.ResourceRequirements {
	limit, limited := resources.Limits[corev1.ResourceEphemeralStorage]
	if _, requested := resources.Requests[corev1.ResourceEphemeralStorage]; !limited || requested {
		return resources
	}
	if resources.Requests == nil {
		resources.Requests = corev1.ResourceList{}
	}
	resources.Requests[corev1.ResourceEphemeralStorage] = limit.DeepCopy()
	return resources
}

// resolveCredentialProxyResources merges the CR's override over the tier's
// row (credentialProxyTierResources; the small row is the defaults).
//
// Per key rather than wholesale, which is the opposite of what
// spec.deployment.resources does for the agent container, and on purpose: the
// one setting an install reaches for is the memory limit (#2324), and a
// wholesale replacement would make "raise the limit to 2Gi" silently drop the
// CPU request Autopilot sizes the pod by and the ephemeral-storage limit that
// bounds the vcs scratch. Each key the override carries wins; each it
// omits keeps the operator's value. Claims, the fourth map on
// ResourceRequirements, are not carried: the proxy pod names no ResourceClaim.
func resolveCredentialProxyResources(deployment *agentv1alpha1.DeploymentSpec, tier sizingTier) corev1.ResourceRequirements {
	return resolveCredentialProxyResourcesFor(deployment, false, tier)
}

// resolveCredentialProxyResourcesFor is resolveCredentialProxyResources for
// the cluster type discovery reported: the tier's Autopilot requests when
// autopilot is true, and on Autopilot a CPU request held inside the CPU:memory
// band the CR's memory sets (see credentialProxyAutopilotCPURequest). The
// tier is the row the override merges over, renderedSizingTier at a render
// and at admission alike.
func resolveCredentialProxyResourcesFor(deployment *agentv1alpha1.DeploymentSpec, autopilot bool, tier sizingTier) corev1.ResourceRequirements {
	resolved := credentialProxyTierResources(tier, autopilot)
	if deployment == nil || deployment.CredentialProxy == nil || deployment.CredentialProxy.Resources == nil {
		return resolved
	}
	override := deployment.CredentialProxy.Resources
	for name, quantity := range override.Requests {
		resolved.Requests[name] = quantity.DeepCopy()
	}
	for name, quantity := range override.Limits {
		resolved.Limits[name] = quantity.DeepCopy()
	}
	// A limit set without its request, below the default request, takes the
	// request down with it rather than crossing it: the Autopilot defaults are
	// 2 CPU and 2Gi (#4106), above what a limit valid beside the Standard ones
	// may be (limits.memory 1536Mi alone, say). An explicit request above its
	// limit is still refused.
	for _, name := range []corev1.ResourceName{corev1.ResourceCPU, corev1.ResourceMemory} {
		limit, setLimit := override.Limits[name]
		if _, setRequest := override.Requests[name]; !setLimit || setRequest {
			continue
		}
		if request := resolved.Requests[name]; limit.Sign() > 0 && limit.Cmp(request) < 0 {
			resolved.Requests[name] = limit.DeepCopy()
		}
	}
	// On Autopilot, a CPU request the CR did not set stays at or under one CPU
	// per GiB of the memory request, the band's floor: below it Autopilot
	// raises the memory request, and without bursting the memory limit with
	// it, past the figure the CR set. The value is rounded down to a multiple
	// of 250m (250m at least), because Autopilot rounds a request up to one,
	// and a request rounded up would cross the floor again.
	if autopilot {
		clampAutopilotCPURequestToMemory(&resolved, override)
	}
	return resolved
}

// clampAutopilotOverrideRequests adjusts an Autopilot tier's default requests
// when the CR's override sets a lower cpu/memory limit without its matching
// request, and keeps an unset CPU request inside Autopilot's 1 GiB/vCPU band
// floor (rounded down to a multiple of 250m, 250m minimum).
func clampAutopilotOverrideRequests(resolved *corev1.ResourceRequirements, override *corev1.ResourceRequirements) {
	for _, name := range []corev1.ResourceName{corev1.ResourceCPU, corev1.ResourceMemory} {
		limit, setLimit := override.Limits[name]
		if _, setRequest := override.Requests[name]; !setLimit || setRequest {
			continue
		}
		if request := resolved.Requests[name]; limit.Sign() > 0 && limit.Cmp(request) < 0 {
			resolved.Requests[name] = limit.DeepCopy()
		}
	}
	clampAutopilotCPURequestToMemory(resolved, override)
}

func clampAutopilotCPURequestToMemory(resolved *corev1.ResourceRequirements, override *corev1.ResourceRequirements) {
	if _, setCPURequest := override.Requests[corev1.ResourceCPU]; setCPURequest {
		return
	}
	memory := resolved.Requests[corev1.ResourceMemory]
	cpu := resolved.Requests[corev1.ResourceCPU]
	// floor(bytes × 1000 / the band floor), split so the product cannot overflow.
	bytes := memory.Value()
	bandMilli := bytes/autopilotMinMemoryBytesPerVCPU*credentialProxyMilliPerCore + bytes%autopilotMinMemoryBytesPerVCPU*credentialProxyMilliPerCore/autopilotMinMemoryBytesPerVCPU
	bandMilli = max(bandMilli/credentialProxyAutopilotCPUStepMilli*credentialProxyAutopilotCPUStepMilli, credentialProxyAutopilotCPUStepMilli)
	if cpu.MilliValue() > bandMilli {
		resolved.Requests[corev1.ResourceCPU] = *resource.NewMilliQuantity(bandMilli, resource.DecimalSI)
	}
}

// credentialProxyFederation returns the federation config when it is complete.
//
// Both fields or neither: a pool with no service account to impersonate, or an
// impersonation target with no pool to reach it through, cannot produce a token.
// Treating a half-filled block as absent means the broker falls back to the
// metadata server, which works from a pod the model cannot enter — rather than
// half-configuring an exchange and failing every credentialed command.
//
// Optional, not a precondition. The broker always has a pod to itself, so the
// metadata identity it holds is already out of the shell's network namespace;
// federation narrows what that pod can mint, it does not decide where it runs.
func credentialProxyFederation(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.WorkloadIdentityFederationSpec {
	if agent == nil || agent.Spec.Security == nil {
		return nil
	}
	wif := agent.Spec.Security.WorkloadIdentityFederation
	if wif == nil || wif.Audience == "" || wif.ServiceAccountEmail == "" {
		return nil
	}
	return wif
}

// credentialProxyName is the Deployment, Service and pod-selector name.
func credentialProxyName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-credential-proxy"
}

// credentialProxySelector reproduces the labels the pre-#368 standalone proxy
// carried, component label included. A Deployment's spec.selector is
// immutable, so an install old enough to still have that Deployment — one
// that has not reconciled since #368's cleanup removed it — would otherwise
// fail the apply and wedge the whole reconcile rather than adopting the
// object. The chart's PodMonitoring for the broker selects on both labels as
// well (tests/test_chart_platform_agent_monitoring.py holds it to them), so a
// change here is a change there.
func credentialProxySelector(agent *agentv1alpha1.PlatformAgent) map[string]string {
	return map[string]string{
		"app":                           credentialProxyName(agent),
		"kubeagents.x-k8s.io/component": "credential-proxy",
	}
}

// credentialProxyURL is the routable address: what the gateway's Google Chat and
// Slack relay clients dial, from a pod that is never the proxy's own. Fully
// qualified so it resolves the same from a pod with a different search path.
func credentialProxyURL(agent *agentv1alpha1.PlatformAgent) string {
	return fmt.Sprintf("http://%s.%s.svc.cluster.local:%d",
		credentialProxyName(agent), agent.Namespace, credentialProxyPort)
}

// credentialProxySandboxURL is what the sandbox's wrapped CLIs post to.
//
// The same Service address the gateway uses, because the broker is never in the
// sandbox's pod: a broker sharing the shell's network namespace is reachable by
// the model on loopback, and so is anything that namespace can reach, which is
// the property the separate pod exists to deny.
//
// One consequence to keep in view. The two pods share no filesystem, so a path
// is not a value that can cross this boundary — a `cwd`, a `kubeconfig` or a
// `--body-file` argument names something the broker cannot open. Content moves
// as content, over the workspace API, or it does not move.
func credentialProxySandboxURL(agent *agentv1alpha1.PlatformAgent) string {
	return credentialProxyURL(agent)
}

func buildCredentialProxyService(agent *agentv1alpha1.PlatformAgent) *corev1.Service {
	svc := &corev1.Service{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "Service"},
		ObjectMeta: metav1.ObjectMeta{Name: credentialProxyName(agent), Namespace: agent.Namespace},
		Spec: corev1.ServiceSpec{
			Selector: credentialProxySelector(agent),
			Ports: []corev1.ServicePort{{
				Name:       "cred-proxy",
				Port:       credentialProxyPort,
				TargetPort: intstr.FromString("cred-proxy"),
			}},
		},
	}
	withCommonLabels(svc, agent)
	return svc
}

// buildCredentialProxyDeployment is buildCredentialProxyDeploymentForPlugins
// with no plugins.
func buildCredentialProxyDeployment(agent *agentv1alpha1.PlatformAgent, policyHash string) *appsv1.Deployment {
	return buildCredentialProxyDeploymentForPlugins(agent, policyHash, nil, allBrokerCallersOwned, credentialProxyProfileConfig{}, false)
}

// buildCredentialProxyDeploymentForPlugins renders the standalone proxy pod.
//
// Default and fixed profiles (small, medium, fleet) keep Recreate so the
// single-replica broker keeps its existing rollout and self-recovery behaviour.
// Under sizingProfile: auto with an in-cluster operator, it renders
// RollingUpdate (maxSurge=1, maxUnavailable=0) with operator-coordinated
// active-standby handoff (credential_proxy_control.go): the replacement pod
// warms in standby (503 /healthz) while the old pod stays active; once warm,
// the operator drains the old pod, transfers ProfileTaskWrites and the Lease,
// and activates the new pod so single-pod stateful routes (Google Chat acks,
// Slack Socket Mode, ProfileTaskWrites, scope MemberWindow) never split
// across two active brokers.
//
// One active replica, by design (see docs/designs/credential-proxy-single-pod.md
// and docs/designs/proactive-utilization-sizing.md); only the exec route scales
// horizontally when configured. What one pod costs on an unexpected eviction and
// how it exits on SIGTERM is buildCredentialProxyPDB's and the proxy's handler's.
//
// The AgentPlugins resolved for the agent reach the container's environment
// (buildCredentialProxyEnvForPlugins); buildCredentialProxyDeployment is this
// with none. So does the profile role's configuration (credential_proxy_profiles.go):
// the AgentProfile identities and the task-signing public key.
//
// autopilot is the cluster type discovery reported (isGKEAutopilot) or, while
// discovery cannot say, the one the running proxy was rendered for
// (liveCredentialProxyAutopilot). It picks the container's default requests
// (resolveCredentialProxyResourcesFor) and the value of
// credentialProxyClusterTypeAnnotation.
func buildCredentialProxyDeploymentForPlugins(agent *agentv1alpha1.PlatformAgent, policyHash string, agentPlugins []*agentv1alpha1.AgentPlugin, owned brokerCallerOwnership, profiles credentialProxyProfileConfig, autopilot bool) *appsv1.Deployment {
	// Rendered once here, for the env and the mount below.
	pinnedBasesDocument := pinnedBasesDocumentFor(agent, profiles)
	profiles.PinnedBases = &pinnedBasesDocument
	saName := agent.Name
	if agent.Spec.Security != nil && agent.Spec.Security.ServiceAccountName != "" {
		saName = agent.Spec.Security.ServiceAccountName
	}
	podLabels := commonLabels(agent)
	for k, v := range credentialProxySelector(agent) {
		podLabels[k] = v
	}
	// What github-token-minter's NetworkPolicy admits on 8080. It follows the
	// credential runtime rather than staying on the gateway: the runtime is what
	// calls TOKEN_BROKER_URL, and the gateway pod no longer has a reason to.
	podLabels["kubeagents.x-k8s.io/has-credential-proxy"] = "true"

	var affinity *corev1.Affinity
	var nodeSelector map[string]string
	var tolerations []corev1.Toleration
	if agent.Spec.Deployment != nil && agent.Spec.Deployment.Availability != nil {
		affinity = agent.Spec.Deployment.Availability.Affinity
		nodeSelector = agent.Spec.Deployment.Availability.NodeSelector
		tolerations = agent.Spec.Deployment.Availability.Tolerations
	}

	clusterType := credentialProxyClusterTypeStandard
	if autopilot {
		clusterType = credentialProxyClusterTypeAutopilot
	}
	strategy := appsv1.DeploymentStrategy{
		Type: appsv1.RecreateDeploymentStrategyType,
	}
	if credentialProxyActiveStandby(agent) {
		strategy = appsv1.DeploymentStrategy{
			Type: appsv1.RollingUpdateDeploymentStrategyType,
			RollingUpdate: &appsv1.RollingUpdateDeployment{
				MaxSurge:       ptr.To(intstr.FromInt32(credentialProxyMaxSurge)),
				MaxUnavailable: ptr.To(intstr.FromInt32(credentialProxyMaxUnavailable)),
			},
		}
	}
	dep := &appsv1.Deployment{
		TypeMeta: metav1.TypeMeta{APIVersion: "apps/v1", Kind: "Deployment"},
		ObjectMeta: metav1.ObjectMeta{
			Name:        credentialProxyName(agent),
			Namespace:   agent.Namespace,
			Annotations: map[string]string{credentialProxyClusterTypeAnnotation: clusterType},
		},
		Spec: appsv1.DeploymentSpec{
			// One active pod at a time: the broker keeps a process-local record of
			// which profile task made which branch and proposal (ProfileTaskWrites in
			// agents/platform/scripts/credential_proxy.py, #6400). Default and fixed
			// profiles roll with Recreate (TestTheStatefulBrokerIsOnePodAndARolloutNeverOverlaps);
			// sizingProfile: auto in-cluster uses RollingUpdate (maxSurge=1, maxUnavailable=0)
			// keeping the surge pod on 503 standby until the outgoing pod drains
			// (in_flight=0) and transfers ProfileTaskWrites across /control/drain ->
			// /control/activate, while off-cluster and legacy upgrade hops use Recreate.
			Replicas: ptr.To(int32(1)),
			Strategy: strategy,
			Selector: &metav1.LabelSelector{MatchLabels: credentialProxySelector(agent)},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{
					Labels:      podLabels,
					Annotations: map[string]string{"kubeagents.x-k8s.io/proxy-policy-hash": policyHash},
				},
				Spec: corev1.PodSpec{
					ServiceAccountName:           saName,
					AutomountServiceAccountToken: ptr.To(false),
					// ndots:2, see publicAPICallerPodNdots. The exec tier
					// copies this pod spec.
					DNSConfig: publicAPICallerPodDNSConfig(),
					// See credentialProxyTerminationGraceSeconds: covers the
					// broker's drain on SIGTERM.
					TerminationGracePeriodSeconds: ptr.To(credentialProxyTerminationGraceSeconds),
					// The same UID and group the agent image ships: the
					// credential-proxy image declares both under the same names. What
					// used to separate this process from the sandbox's was a
					// second UID inside one Pod; the Pod boundary does it now.
					SecurityContext: &corev1.PodSecurityContext{
						FSGroup:        ptr.To(agentFSGroup),
						RunAsUser:      ptr.To(sandboxUID),
						RunAsNonRoot:   ptr.To(true),
						SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
					},
					// The same pull identity as the gateway pod. This used to come
					// for free: the credential runtime was a sidecar in that pod,
					// so it pulled under the pod's secrets. A pod of its own has
					// to be told, and an install pulling from an authenticated
					// registry has no other way to say it — both
					// spec.deployment.imagePullSecrets and the operator-wide
					// IMAGE_PULL_SECRETS resolve here.
					ImagePullSecrets: resolveImagePullSecrets(agent.Spec.Deployment),
					Affinity:         affinity,
					NodeSelector:     nodeSelector,
					Tolerations:      tolerations,
					InitContainers:   outboundCABrokerInitContainers(agent),
					Containers:       []corev1.Container{buildCredentialProxyContainerForPlugins(agent, agentPlugins, owned, profiles, autopilot)},
					Volumes:          buildCredentialProxyRuntimeVolumes(agent),
				},
			},
		},
	}
	if credentialProxySessionRevocationsEnabled(agent, profiles) {
		withCredentialProxySessionRevocations(agent, &dep.Spec.Template.Spec)
	}
	// The pinned bases' file, and its digest: the broker reads the file
	// once, at start, so a changed list has to change the pod template.
	withPinnedBasesFile(agent, pinnedBasesDocument, &dep.Spec.Template)
	withCommonLabels(dep, agent)
	dep.Labels["app"] = credentialProxyName(agent)
	stampCredentialProxyTemplateHash(&dep.Spec.Template)
	return dep
}

// buildCredentialProxyPDB renders the proxy's PodDisruptionBudget:
// maxUnavailable credentialProxyPDBMaxUnavailable (the argument is on the
// constant), AlwaysAllow so a proxy that is Running and NotReady, during its
// own cold start or a broken image, can still be evicted, and the
// Deployment's own name and selector, so the budget cannot outlive the
// Deployment's labels or select another workload's pods.
func buildCredentialProxyPDB(agent *agentv1alpha1.PlatformAgent) *policyv1.PodDisruptionBudget {
	pdb := &policyv1.PodDisruptionBudget{
		TypeMeta:   metav1.TypeMeta{APIVersion: "policy/v1", Kind: "PodDisruptionBudget"},
		ObjectMeta: metav1.ObjectMeta{Name: credentialProxyName(agent), Namespace: agent.Namespace},
		Spec: policyv1.PodDisruptionBudgetSpec{
			MaxUnavailable:             ptr.To(intstr.FromInt32(credentialProxyPDBMaxUnavailable)),
			Selector:                   &metav1.LabelSelector{MatchLabels: credentialProxySelector(agent)},
			UnhealthyPodEvictionPolicy: ptr.To(policyv1.AlwaysAllow),
		},
	}
	withCommonLabels(pdb, agent)
	return pdb
}

// buildCredentialProxyContainer is buildCredentialProxyContainerForPlugins with
// no plugins.
func buildCredentialProxyContainer(agent *agentv1alpha1.PlatformAgent) corev1.Container {
	return buildCredentialProxyContainerForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{}, false)
}

// credentialProxyImagePullPolicy is the broker container's pull policy, which
// an init container from the same image shares.
func credentialProxyImagePullPolicy(agent *agentv1alpha1.PlatformAgent) corev1.PullPolicy {
	if agent.Spec.Deployment != nil && agent.Spec.Deployment.ImagePullPolicy != nil {
		return *agent.Spec.Deployment.ImagePullPolicy
	}
	return corev1.PullAlways
}

// buildCredentialProxyContainerForPlugins is the credential half of the old sidecar: Envoy
// and the credential runtime, with the chat relays the runtime hosts. The event
// watcher and the agent API authenticator stay in the gateway pod, because both
// talk to processes on that pod's loopback — see buildAgentAPIAuthSidecar.
//
// One variant, because the broker has one placement: a Deployment of its own.
// It shares no pod with the agent, which holds the credentials it mints from,
// and no pod with the sandbox, which runs model-authored code.
func buildCredentialProxyContainerForPlugins(agent *agentv1alpha1.PlatformAgent, agentPlugins []*agentv1alpha1.AgentPlugin, owned brokerCallerOwnership, profiles credentialProxyProfileConfig, autopilot bool) corev1.Container {
	pullPolicy := credentialProxyImagePullPolicy(agent)
	// The role, the listen address and the caller authentication come from
	// buildCredentialProxyEnv. 0.0.0.0 because both callers arrive over the
	// Service — the sandbox's wrapped CLIs and the gateway's chat relays, which
	// are hosted in this same process, and one listener serves both.
	envVars := buildCredentialProxyEnvForPlugins(agent, agentPlugins, owned, profiles)
	// Where the audit-report store listens and the token for it. Appended
	// after the merge with spec.deployment.env, which reserves both names, as
	// the federation pair below is.
	envVars = append(envVars, auditReportStoreBrokerEnv(agent)...)
	// The project planner's name (spec.projectPlanner.profile), reserved too.
	envVars = append(envVars, projectPlannerEnv(agent, credentialProxyPlannerProfileEnv)...)
	if credentialProxyActiveStandby(agent) {
		envVars = append(envVars, credentialProxyControlEnv(agent)...)
	} else if tierIdentitySetting(agent) != "" {
		// The control credential alone, without standby: the operator reads
		// the broker's tier-identity results behind it.
		envVars = append(envVars, corev1.EnvVar{Name: credentialProxyControlFileEnv, Value: credentialProxyControlFilePath()})
	}
	envVars = append(envVars, tierIdentityScopeEnv(agent)...)
	volumeMounts := buildCredentialProxyVolumeMounts(agent)
	securityContext := &corev1.SecurityContext{
		AllowPrivilegeEscalation: ptr.To(false), ReadOnlyRootFilesystem: ptr.To(true), Capabilities: &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}},
	}
	// Federation is optional hardening on this pod rather than a precondition
	// for it. Set, the broker's Google clients read a projected token instead of
	// 169.254.169.254; unset, they use the metadata server, which is already out
	// of the shell's reach because the shell is in another pod. The mount is
	// gated on the same nil check as the volume in
	// buildCredentialProxyFederationVolume: a mount naming a volume that is not
	// there does not start.
	if credentialProxyFederation(agent) != nil {
		envVars = append(envVars, buildCredentialProxyFederationEnv(agent)...)
		volumeMounts = append(volumeMounts,
			corev1.VolumeMount{Name: credentialProxyWIFTokenVolume, MountPath: credentialProxyWIFTokenPath, ReadOnly: true},
		)
	}
	// CREDENTIAL_PROXY_WORKSPACE_ROOT is deliberately not set. It would name the
	// sandbox's data volume, which a separate pod cannot mount — that claim is
	// ReadWriteOnce. Unset, credential_proxy.py falls back to
	// <state-dir>/workspace inside this pod's own emptyDir, which is where a
	// `git clone` through the proxy lands and where nothing else can read it.
	return corev1.Container{
		Name:            credentialProxyContainerName,
		Image:           resolveCredentialProxyImage(agent.Spec.Deployment),
		ImagePullPolicy: pullPolicy,
		Command:         []string{"/usr/local/bin/start-services"},
		Env:             envVars,
		Ports: []corev1.ContainerPort{
			{Name: "cred-proxy", ContainerPort: credentialProxyPort},
			// Port 8766 serves /metrics for PodMonitoring and operator-only
			// bearer-authenticated /control/* endpoints for active-standby cutover
			// (see credentialProxyMetricsPort).
			{Name: credentialProxyMetricsPortName, ContainerPort: credentialProxyMetricsPort},
			// Envoy's health listener, for the readinessProbe alone (see
			// credentialProxyHealthPort).
			{Name: credentialProxyHealthPortName, ContainerPort: credentialProxyHealthPort},
		},
		// On the health listener, not the credentialed one, so that the
		// fleet's open watches cannot fill the breaker the probe goes
		// through (credentialProxyHealthPort). No livenessProbe: the start
		// script supervises both processes and restarts the runtime in
		// place, and a probe-driven restart would drop every open watch and
		// the broker's workspace state.
		ReadinessProbe: &corev1.Probe{
			ProbeHandler: corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{
				Path: "/healthz", Port: intstr.FromString(credentialProxyHealthPortName),
			}},
			InitialDelaySeconds: credentialProxyReadinessInitialDelaySeconds,
			PeriodSeconds:       credentialProxyReadinessPeriodSeconds,
			TimeoutSeconds:      credentialProxyReadinessTimeoutSeconds,
			FailureThreshold:    credentialProxyReadinessFailureThreshold,
		},
		// Sized where the constants are declared: CPU for the warm-up after an
		// eviction, memory for Envoy, the broker's bounded share and the child
		// processes the broker budgets against this limit. Lower than the
		// sidecar's limit, which is sized for the event watcher's memos and
		// initial lists; nothing here holds cluster state.
		// spec.deployment.credentialProxy.resources overrides any key of it,
		// and spec.deployment.sizingProfile picks the row it merges over.
		Resources:       withEphemeralStorageRequest(resolveCredentialProxyResourcesFor(agent.Spec.Deployment, autopilot, renderedSizingTier(agent))),
		VolumeMounts:    volumeMounts,
		SecurityContext: securityContext,
	}
}

// buildCredentialProxyVolumeMounts is what the broker container mounts.
//
// Every entry holds something the shell must never read — the proxy's
// kubeconfig, its gcloud config directory, its projected tokens. None of them
// is mounted anywhere but this pod, and the sandbox is a different pod, so a
// mount here is not reachable from the shell at all.
//
// Two of them exist only because buildCredentialProxyEnv names the paths.
// GITOPS_STATE_PATH points into gitopsStateDir and
// CREDENTIAL_PROXY_SCOPED_SA_POOL_FILE into scopedSAPoolMountPath; without the
// mounts the broker reads a variable naming a file that is not there, which is
// a runtime failure in the GitOps and scoped-identity paths rather than a
// startup one. Keep the two lists in step.
func buildCredentialProxyVolumeMounts(agent *agentv1alpha1.PlatformAgent) []corev1.VolumeMount {
	mounts := []corev1.VolumeMount{
		{Name: "credential-proxy-policy", MountPath: "/etc/credential-proxy/policy.json", SubPath: "policy.json", ReadOnly: true},
		{Name: "credential-proxy-tmp", MountPath: "/tmp"},
		{Name: "credential-proxy-state", MountPath: "/var/lib/credential-proxy"},
		{Name: "credential-proxy-runtime", MountPath: "/var/run/credential-proxy"},
		// Named for the watcher it was introduced for, but what it holds is
		// $KUBECONFIG — the file CREDENTIAL_PROXY_BOOTSTRAP_COMMAND writes with
		// `gcloud container clusters get-credentials`. The watcher moved; the
		// kubeconfig did not.
		{Name: "event-watcher-kubeconfig", MountPath: "/var/run/event-watcher"},
		{Name: brokerMinterVolume, MountPath: "/var/run/secrets/kubeagents/serviceaccount", ReadOnly: true},
		// The default-audience token and the cluster CA, which is what the
		// TokenReview call needs — a broker off the agent's Pod authenticates
		// its callers, and it authenticates itself to the API server with this.
		// A different token from the one above: that one is audience-bound to
		// the broker and is what the proxy *presents*, and an audience-bound
		// token is not accepted as a client credential by the API server.
		// AutomountServiceAccountToken is false on both Pods, so nothing
		// projects this bundle unless it is asked for.
		{Name: "event-watcher-ksa-token", MountPath: kubeAPIAccessMountPath, ReadOnly: true},
		{Name: gitopsStateVolumeName, MountPath: gitopsStateDir, ReadOnly: true},
	}
	// Conditional because it is a SubPath mount: naming a key the ConfigMap does
	// not carry leaves the container unable to start, so the mount and the key
	// have to appear and disappear together.
	if scopedSAPoolEnabled(agent) {
		mounts = append(mounts, corev1.VolumeMount{
			Name:      "credential-proxy-policy",
			MountPath: scopedSAPoolMountPath,
			SubPath:   scopedSAPoolKey,
			ReadOnly:  true,
		})
	}
	// The scope declaration in every mode: spec.scope.exclude.clusters is
	// refused at the broker for every caller (scope_exclude.py).
	mounts = append(mounts, scopeConfigMount(brokerScopeDir))
	// spec.hold, refused the same way from its own ConfigMap
	// (buildHoldConfigMap), which a hold edit changes without a roll.
	mounts = append(mounts, holdMount())
	// The profile identity map (profile_identities_secret.go), mounted with
	// or without a profile caller.
	mounts = append(mounts, profileIdentitiesMount())
	// The tier permissions file (tierPermissionsMount), mounted whether or
	// not a tier sets permissions: the volume is optional.
	mounts = append(mounts, tierPermissionsMount())
	// The token for the audit-report store and nothing else
	// (auditReportStoreBrokerVolumes); AUDIT_REPORT_STORE_TOKEN_FILE names it.
	mounts = append(mounts, auditReportStoreBrokerMounts(agent)...)
	if credentialProxyControlMounted(agent) {
		mounts = append(mounts, credentialProxyControlMountSpec())
	}
	mounts = append(mounts, tierIdentityScopeMounts(agent)...)
	_, tiersMount, _ := a2aTiersVolumeAndMount(agent)
	mounts = append(mounts, tiersMount)
	mounts = append(mounts, outboundCABrokerMounts(agent)...)
	mounts = append(mounts, buildVCSForgesVolumeMounts(agent)...)
	mounts = append(mounts, buildBillingExportVolumeMounts(agent)...)
	return append(mounts, buildExternalMCPServersVolumeMounts(agent)...)
}

// buildCredentialProxyFederationEnv points the proxy's Google clients at a token
// file instead of 169.254.169.254.
//
// Three variables do the work. CREDENTIAL_PROXY_WIF_* are read by
// scripts/wif_credentials.py, which start-services.sh runs before anything else
// and which writes the external_account document. The other two are what make
// that document authoritative: GOOGLE_APPLICATION_CREDENTIALS for the client
// libraries and gke-gcloud-auth-plugin, CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE
// for gcloud itself, which keeps its own credential store and would otherwise
// ignore ADC and fall through to the metadata server. Both names are already on
// credential_proxy.py's forwarding allowlist, so they reach the executed command
// as well as the bootstrap.
func buildCredentialProxyFederationEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	wif := credentialProxyFederation(agent)
	if wif == nil {
		return nil
	}
	return []corev1.EnvVar{
		{Name: "CREDENTIAL_PROXY_WIF_AUDIENCE", Value: wif.Audience},
		{Name: "CREDENTIAL_PROXY_WIF_SERVICE_ACCOUNT", Value: wif.ServiceAccountEmail},
		{Name: "CREDENTIAL_PROXY_WIF_TOKEN_FILE", Value: credentialProxyWIFTokenFile},
		{Name: "CREDENTIAL_PROXY_WIF_CREDENTIAL_FILE", Value: credentialProxyWIFCredentialFile},
		{Name: "GOOGLE_APPLICATION_CREDENTIALS", Value: credentialProxyWIFCredentialFile},
		{Name: "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE", Value: credentialProxyWIFCredentialFile},
	}
}

// buildCredentialProxyFederationVolume is the projected token STS validates.
//
// A second projection rather than a re-audienced credential-proxy-ksa-token: that
// one is presented to github-token-minter, which checks for its own audience, and
// STS checks for the provider's. One token cannot satisfy both, and widening
// either audience to cover the other would let a token minted for one verifier be
// replayed at the other.
//
// Gated on the field alone, and matched by the mount in
// buildCredentialProxyContainer. Federation is hardening the operator applies
// wherever it is configured: it narrows what this pod can mint to what the
// provider's attribute conditions allow, which is worth having whether or not
// the metadata identity would also have worked.
func buildCredentialProxyFederationVolume(agent *agentv1alpha1.PlatformAgent) []corev1.Volume {
	wif := credentialProxyFederation(agent)
	if wif == nil {
		return nil
	}
	return []corev1.Volume{{
		Name: credentialProxyWIFTokenVolume,
		VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{
			DefaultMode: ptr.To(int32(0400)),
			Sources: []corev1.VolumeProjection{{ServiceAccountToken: &corev1.ServiceAccountTokenProjection{
				Audience: wif.Audience,
				// The floor kubelet accepts. Short because the exchange is
				// re-run on demand by the auth library from the file, so a
				// rotation costs nothing, and because this token is the one
				// thing in the pod that is worth stealing.
				ExpirationSeconds: ptr.To(int64(3600)),
				Path:              "token",
			}}},
		}},
	}}
}

// buildCredentialProxyNetworkPolicy narrows who may reach the endpoint down to
// the callers that have a reason to: the sandbox, whose wrapped CLIs are the
// proxy's purpose; the gateway, which pulls chat events from the relay hosted
// here; when the next stack takes Google Chat, the A2A gateway, which pulls the
// same relay's A2A routes; and, under the session pods' cluster view, the session pods.
// TokenReview already rejects a caller this pod does not serve; this is the
// layer that keeps such a caller from opening the connection.
//
// A second rule admits the managed-Prometheus collector, from its own
// namespace and to the metrics-only port alone: the runtime serves its counters
// on credentialProxyMetricsPort rather than behind Envoy so that the collector
// never has a route to the credentialed listener, and that is the port this
// rule opens.
//
// Ingress only. Egress is left open because this pod is the one that talks to
// the world — GKE control planes, the Google Chat and Slack APIs, the token
// broker. buildAgentEgressNetworkPolicy enumerates the agent Pod's egress and
// deliberately leaves this one alone.
//
// The session-pod peer admitted under the session pods' cluster view is the bare
// part-of/component pair, because the spawner stamps no instance label. The
// fence admits session pods by label; the broker authenticates each caller
// with TokenReview against CREDENTIAL_PROXY_ALLOWED_CALLERS and the
// session-callers binding, which is the gate.
//
// Inert on a cluster whose CNI does not implement NetworkPolicy. It is a control
// where it is enforced and a statement of intent where it is not.
func buildCredentialProxyNetworkPolicy(agent *agentv1alpha1.PlatformAgent) *networkingv1.NetworkPolicy {
	tcp := corev1.ProtocolTCP
	callers := []networkingv1.NetworkPolicyPeer{
		{PodSelector: &metav1.LabelSelector{MatchLabels: shellSandboxSelector(agent)}},
		{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{"app": agent.Name + "-gateway"}}},
	}
	// The A2A gateway pod, on every install: its report reader calls the
	// store routes, and its Google Chat and Teams adapters, where the gateway
	// serves them, their relays. The same condition as allowedBrokerCallers.
	callers = append(callers, networkingv1.NetworkPolicyPeer{
		PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{"app": a2aGatewayName(agent)}},
	})
	if a2aSessionClusterViewEnabled(agent) {
		// The session pods, under the session pods' cluster view: the same selector
		// the session fence and the bus fence name, on the credentialed port
		// only. TokenReview, the session audience and the session-callers
		// binding keep this peer to the session role; this is the layer
		// that lets it connect.
		callers = append(callers, networkingv1.NetworkPolicyPeer{PodSelector: &metav1.LabelSelector{MatchLabels: a2aSessionPodSelector()}})
	}
	// The MCP server's pod, by default unless switched off, on the same
	// condition as its place on allowedBrokerCallers (a2aMCPBrokerPeers).
	callers = append(callers, a2aMCPBrokerPeers(agent)...)
	// The scope publisher's pods, while the broker confers the scope role,
	// beside their place on allowedBrokerCallers (scopeBrokerPeers).
	callers = append(callers, scopeBrokerPeers(agent)...)
	callers = append(callers, a2aCuratorBrokerPeers(agent)...)
	callers = append(callers, teamsInboundBrokerPeers(agent)...)
	if credentialProxyActiveStandby(agent) {
		// Allow standby surge pods to probe GET /healthz over the Service IP.
		callers = append(callers, networkingv1.NetworkPolicyPeer{
			PodSelector: &metav1.LabelSelector{MatchLabels: credentialProxySelector(agent)},
		})
	}
	np := &networkingv1.NetworkPolicy{
		TypeMeta:   metav1.TypeMeta{APIVersion: "networking.k8s.io/v1", Kind: "NetworkPolicy"},
		ObjectMeta: metav1.ObjectMeta{Name: credentialProxyName(agent), Namespace: agent.Namespace},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{MatchLabels: credentialProxySelector(agent)},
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
	withCommonLabels(np, agent)
	return np
}

// buildCredentialProxyRuntimeVolumes and buildAgentAPIAuthVolumes split
// buildCredentialProxyVolumes between the two pods the sidecar became. Both
// filter the same source list rather than restating it, so a volume added there
// has to be assigned to a side here and cannot be silently dropped from both.
var (
	// The watcher's default-audience token and the agent's data volume went with
	// the watcher; everything else is the credential runtime's.
	agentAPIAuthVolumeNames = map[string]bool{
		"credential-proxy-tmp":     true,
		"event-watcher-kubeconfig": true,
		"event-watcher-ksa-token":  true,
	}
	// Volumes the agent container must never mount, whatever the CR says.
	// `credential-proxy-state` is the sharp one: it holds $HOME/.gitconfig, the
	// regenerated kubeconfigs the agent is specifically not supposed to hold,
	// and the vcs scratch trees. Three separate controls in credential_proxy.py
	// rest on the agent not seeing that directory, and each of their comments
	// says the protection is deployment geometry rather than a check — this is
	// the check. The CR is authored by an operator rather than by the agent, so
	// this is a configuration hazard and not an escape; it is guarded because
	// nothing else would notice.
	agentForbiddenVolumeNames = map[string]bool{
		"credential-proxy-state":     true,
		"credential-proxy-policy":    true,
		"credential-proxy-runtime":   true,
		"credential-proxy-ksa-token": true,
		credentialProxyControlVolume: true,
	}
	credentialProxyRuntimeVolumeNames = map[string]bool{
		"credential-proxy-policy":    true,
		"credential-proxy-tmp":       true,
		"credential-proxy-state":     true,
		"credential-proxy-runtime":   true,
		"event-watcher-kubeconfig":   true,
		"credential-proxy-ksa-token": true,
		// On both sides, and deliberately: it is a projection rather than a
		// shared object, so each Pod gets its own. The watcher authenticates to
		// the API server with it in the agent Pod, and the broker makes its
		// TokenReview call with it here.
		"event-watcher-ksa-token": true,
	}
)

// buildCredentialProxyRuntimeVolumes is the credential runtime's own set: the
// broker Deployment's volume list. The 0400 mode the projections carry is
// readable because that pod sets an fsGroup, which is what makes kubelet apply
// group ownership to a projected file.
//
// The state emptyDir is widened here, not in buildCredentialProxyVolumes,
// because the gateway pod shares the /tmp volume's definition and sizes it from
// its own agentAPIAuth override, not the broker's; the broker's /tmp keeps its
// cap at any override. buildAgentAPIAuthVolumes applies the sidecar's override
// to the gateway pod's copy.
func buildCredentialProxyRuntimeVolumes(agent *agentv1alpha1.PlatformAgent) []corev1.Volume {
	volumes := filterVolumes(buildCredentialProxyVolumes(agent), credentialProxyRuntimeVolumeNames)
	ephemeralLimit := resolveCredentialProxyResources(agent.Spec.Deployment, renderedSizingTier(agent)).Limits[corev1.ResourceEphemeralStorage]
	for i := range volumes {
		if volumes[i].Name == credentialProxyStateVolumeName {
			volumes[i].EmptyDir.SizeLimit = credentialProxyEmptyDirSizeLimit(credentialProxyStateSizeLimit, credentialProxyEphemeralStorageLimit, ephemeralLimit)
		}
	}
	volumes = append(volumes, buildGitopsStateVolume(agent))
	// The scope declaration, in every mode (CREDENTIAL_PROXY_SCOPE_FILE): the
	// broker refuses an excluded cluster for every caller from it, and under
	// mode next the scope role reads it to bound its arguments.
	volumes = append(volumes, scopeConfigVolume(agent), holdVolume(agent), profileIdentitiesVolume(agent, credentialProxyControlFileMode), tierPermissionsVolumeSource(agent))
	volumes = append(volumes, buildVCSForgesVolumes(agent)...)
	volumes = append(volumes, buildExternalMCPServersVolumes(agent)...)
	// The CA bundle of a proxy that re-signs HTTPS (spec.proxy.caBundleRef).
	volumes = append(volumes, outboundCABrokerVolumes(agent)...)
	// The token the broker presents to the audit-report store.
	volumes = append(volumes, auditReportStoreBrokerVolumes(agent)...)
	if credentialProxyControlMounted(agent) {
		volumes = append(volumes, credentialProxyControlVolumeSpec(agent))
	}
	volumes = append(volumes, tierIdentityScopeVolumes(agent)...)
	// The install's tier table (#6091): the operator's rendered, non-secret
	// tiers ConfigMap, mounted read-only.
	tiersVolume, _, _ := a2aTiersVolumeAndMount(agent)
	volumes = append(volumes, tiersVolume)
	return append(volumes, buildCredentialProxyFederationVolume(agent)...)
}

// credentialProxyVolumeLimitEnv renders the two variables that tell the broker
// the figure the kubelet evicts each scratch emptyDir on, in bytes: the
// volume's sizeLimit, from the same arithmetic buildCredentialProxyRuntimeVolumes
// sizes it with, or its share of the container's merged ephemeral-storage
// limit when an override puts that under the two sizeLimits together. The
// kubelet sums the volumes into that one limit (the pod has one container),
// so under such an override the pod goes at the limit, not at either
// sizeLimit, and a gate measuring each volume against its sizeLimit, or each
// against the whole limit, would read two half-full volumes about to evict
// the pod as normal.
func credentialProxyVolumeLimitEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	ephemeralLimit := resolveCredentialProxyResources(agent.Spec.Deployment, renderedSizingTier(agent)).Limits[corev1.ResourceEphemeralStorage]
	state := credentialProxyEmptyDirSizeLimit(credentialProxyStateSizeLimit, credentialProxyEphemeralStorageLimit, ephemeralLimit)
	tmp := resource.MustParse(credentialProxyTmpSizeLimit)
	stateBytes, tmpBytes := credentialProxyEvictionBytes(*state, tmp, ephemeralLimit)
	return []corev1.EnvVar{
		{Name: credentialProxyStateLimitEnv, Value: strconv.FormatInt(stateBytes, 10)},
		{Name: credentialProxyTmpLimitEnv, Value: strconv.FormatInt(tmpBytes, 10)},
	}
}

// credentialProxyEvictionBytes is the figure the kubelet evicts each scratch
// volume on, state then /tmp: each volume's sizeLimit while the container's
// ephemeral-storage limit holds both together, else the limit split between
// them in the sizeLimits' proportion, so the two figures sum to the one
// threshold the kubelet acts on and neither can read normal while the pair
// is about to cross it. The writable layer and the logs get no share under
// such an override: the watermarks are percentages under these figures, and
// the headroom that remains is the part of the limit the watermarks leave.
// An unset limit (a zero quantity) bounds nothing, so the sizeLimits stand.
func credentialProxyEvictionBytes(stateSize, tmpSize, ephemeralLimit resource.Quantity) (int64, int64) {
	together := stateSize.DeepCopy()
	together.Add(tmpSize)
	if ephemeralLimit.IsZero() || ephemeralLimit.Cmp(together) >= 0 {
		return stateSize.Value(), tmpSize.Value()
	}
	// big.Int: a limit times a sizeLimit, both in bytes, overflows int64.
	stateShare := new(big.Int).Mul(big.NewInt(ephemeralLimit.Value()), big.NewInt(stateSize.Value()))
	stateBytes := stateShare.Div(stateShare, big.NewInt(together.Value())).Int64()
	return stateBytes, ephemeralLimit.Value() - stateBytes
}

// credentialProxyEmptyDirSizeLimit is a volume's default sizeLimit plus
// whatever a CR override has raised the container's merged ephemeral-storage
// limit above the container's default limit. The comparison is with the
// container's default and not the volume's, because the broker's default
// limit is above both of its volumes' caps on purpose (the kubelet sums the
// volumes against it), and comparing with the volume would widen it to the
// limit on every default render. Adding the excess rather than taking the
// limit keeps the other volume's cap and the layer-and-log headroom intact
// under the raised limit; for a volume whose cap equals the default limit,
// the gateway sidecar's /tmp, the two readings coincide.
func credentialProxyEmptyDirSizeLimit(defaultSize, defaultLimit string, ephemeralLimit resource.Quantity) *resource.Quantity {
	size := resource.MustParse(defaultSize)
	if excess := ephemeralLimit.DeepCopy(); excess.Cmp(resource.MustParse(defaultLimit)) > 0 {
		excess.Sub(resource.MustParse(defaultLimit))
		size.Add(excess)
	}
	return &size
}

// buildAgentAPIAuthVolumes is the gateway pod's remaining share, and the
// watcher's alert-exclude rules (buildEventWatcherAlertExcludeConfigMap). The
// data volume the watcher reads is not here: the gateway pod already declares it.
//
// The /tmp emptyDir is widened to the sidecar's own merged ephemeral-storage
// limit, as buildCredentialProxyRuntimeVolumes widens the broker's state: the sidecar
// is the gateway pod's container and the kubelet evicts the pod when the volume
// passes its sizeLimit, whatever the container's ephemeral-storage limit. The
// override read here is agentAPIAuth's, not the broker's, so the gateway pod
// sizes its /tmp from the knob written for it. A refused override is stripped to
// nil before this builder (gatewayAgent), so it widens nothing, and a nil
// override keeps the 2Gi default byte-identical.
func buildAgentAPIAuthVolumes(agent *agentv1alpha1.PlatformAgent) []corev1.Volume {
	volumes := filterVolumes(buildCredentialProxyVolumes(agent), agentAPIAuthVolumeNames)
	ephemeralLimit := resolveAgentAPIAuthResources(agent.Spec.Deployment, renderedSizingTier(agent)).Limits[corev1.ResourceEphemeralStorage]
	for i := range volumes {
		if volumes[i].Name == credentialProxyTmpVolumeName {
			volumes[i].EmptyDir.SizeLimit = credentialProxyEmptyDirSizeLimit(credentialProxyTmpSizeLimit, agentAPIAuthEphemeralStorageLimit, ephemeralLimit)
		}
	}
	return append(volumes,
		corev1.Volume{Name: eventWatcherAlertExcludeVolume, VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
			LocalObjectReference: corev1.LocalObjectReference{Name: agent.Name + eventWatcherAlertExcludeSuffix},
		}}},
		eventWatcherHoldVolume(agent),
		// The audit-report store's seed grant, optional (report_seed_grant.go).
		buildReportSeedGrantSecretVolume(agent),
	)
}

func filterVolumes(volumes []corev1.Volume, keep map[string]bool) []corev1.Volume {
	var out []corev1.Volume
	for _, vol := range volumes {
		if keep[vol.Name] {
			out = append(out, vol)
		}
	}
	return out
}

// validateExtraVolumeMounts refuses a CR that would mount a broker-owned volume
// into the agent container, returning the message for a degraded condition or
// "" when the CR is acceptable.
//
// It reports rather than silently dropping the mount. A dropped mount is a CR
// whose author believes it took effect, and the failure this guards against is
// one nobody looks for: the manifest applies cleanly and the agent quietly gains
// read access to the credentials the proxy exists to keep from it.
func validateExtraVolumeMounts(agent *agentv1alpha1.PlatformAgent, agentPlugins ...*agentv1alpha1.AgentPlugin) string {
	var extraMounts []string
	var containerMounts []string
	var reservedVolumes []string
	var forgeVolumeSources []string
	var forgeEnvRefs []string
	var brokerSecrets []string
	if agent.Spec.Integration != nil {
		brokerSecrets = agent.Spec.Integration.BrokerCredentialSecretNames()
	}

	if agent.Spec.Deployment != nil {
		for _, mount := range agent.Spec.Deployment.ExtraVolumeMounts {
			if agentForbiddenVolumeNames[mount.Name] || agentv1alpha1.IsForgeCredentialVolumeName(mount.Name) {
				extraMounts = append(extraMounts, fmt.Sprintf("%s (at %s)", mount.Name, mount.MountPath))
			}
		}
		for i, c := range agent.Spec.Deployment.InitContainers {
			for _, mount := range c.VolumeMounts {
				if agentForbiddenVolumeNames[mount.Name] || agentv1alpha1.IsForgeCredentialVolumeName(mount.Name) {
					containerMounts = append(containerMounts, fmt.Sprintf("spec.deployment.initContainers[%d].volumeMounts (%s: %s at %s)", i, c.Name, mount.Name, mount.MountPath))
				}
			}
		}
		for i, c := range agent.Spec.Deployment.Sidecars {
			for _, mount := range c.VolumeMounts {
				if agentForbiddenVolumeNames[mount.Name] || agentv1alpha1.IsForgeCredentialVolumeName(mount.Name) {
					containerMounts = append(containerMounts, fmt.Sprintf("spec.deployment.sidecars[%d].volumeMounts (%s: %s at %s)", i, c.Name, mount.Name, mount.MountPath))
				}
			}
		}

		for _, volList := range []struct {
			field   string
			volumes []corev1.Volume
		}{
			{"spec.deployment.extraVolumes", agent.Spec.Deployment.ExtraVolumes},
			{"spec.deployment.sidecarVolumes", agent.Spec.Deployment.SidecarVolumes},
		} {
			for i, vol := range volList.volumes {
				if agentForbiddenVolumeNames[vol.Name] || agentv1alpha1.IsForgeCredentialVolumeName(vol.Name) {
					reservedVolumes = append(reservedVolumes, fmt.Sprintf("%s[%d].name (%s)", volList.field, i, vol.Name))
					continue
				}
				if agent.Spec.Integration != nil {
					for _, route := range agent.Spec.Integration.BrokerCredentialRoutes(vol) {
						forgeVolumeSources = append(forgeVolumeSources, fmt.Sprintf("%s[%d] (%s -> Secret %s)", volList.field, i, vol.Name, route.Secret))
					}
				}
			}
		}

		for i, e := range agent.Spec.Deployment.Env {
			if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil && slices.Contains(brokerSecrets, e.ValueFrom.SecretKeyRef.Name) {
				forgeEnvRefs = append(forgeEnvRefs, fmt.Sprintf("spec.deployment.env[%d] (%s -> Secret %s)", i, e.Name, e.ValueFrom.SecretKeyRef.Name))
			}
		}
		for _, cList := range []struct {
			field      string
			containers []corev1.Container
		}{
			{"spec.deployment.initContainers", agent.Spec.Deployment.InitContainers},
			{"spec.deployment.sidecars", agent.Spec.Deployment.Sidecars},
		} {
			for ci, c := range cList.containers {
				for ei, e := range c.Env {
					if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil && slices.Contains(brokerSecrets, e.ValueFrom.SecretKeyRef.Name) {
						forgeEnvRefs = append(forgeEnvRefs, fmt.Sprintf("%s[%d].env[%d] (%s.%s -> Secret %s)", cList.field, ci, ei, c.Name, e.Name, e.ValueFrom.SecretKeyRef.Name))
					}
				}
				for efi, ef := range c.EnvFrom {
					if ef.SecretRef != nil && slices.Contains(brokerSecrets, ef.SecretRef.Name) {
						forgeEnvRefs = append(forgeEnvRefs, fmt.Sprintf("%s[%d].envFrom[%d] (%s -> Secret %s)", cList.field, ci, efi, c.Name, ef.SecretRef.Name))
					}
				}
			}
		}
	}

	var pluginOperatorSecretRefs []string
	for _, plugin := range agentPlugins {
		if plugin == nil {
			continue
		}
		for ei, e := range plugin.Spec.Env {
			if e.ValueFrom == nil || e.ValueFrom.SecretKeyRef == nil {
				continue
			}
			secretName := e.ValueFrom.SecretKeyRef.Name
			if slices.Contains(brokerSecrets, secretName) {
				forgeEnvRefs = append(forgeEnvRefs, fmt.Sprintf("AgentPlugin %s spec.env[%d] (%s -> Secret %s)", plugin.Name, ei, e.Name, secretName))
			} else if isAgentPluginReservedSecretName(agent, secretName) {
				pluginOperatorSecretRefs = append(pluginOperatorSecretRefs, fmt.Sprintf("AgentPlugin %s spec.env[%d] (%s -> Secret %s)", plugin.Name, ei, e.Name, secretName))
			}
		}
	}
	var messages []string
	if len(extraMounts) > 0 {
		messages = append(messages, fmt.Sprintf(
			"spec.deployment.extraVolumeMounts names volumes owned by the credential proxy: %s. "+
				"Those hold the broker's home directory, its generated kubeconfigs, its git "+
				"workspaces, and its forge credentials or CA bundles, and mounting them into the agent container "+
				"defeats the credential isolation the proxy provides. Remove them, or use a volume of your own.",
			strings.Join(extraMounts, ", "),
		))
	}
	if len(containerMounts) > 0 {
		messages = append(messages, fmt.Sprintf(
			"User-authored container volumeMounts name volumes owned by the credential proxy: %s. "+
				"Those volumes belong to the credential proxy alone and may not be mounted into initContainers or sidecars. "+
				"Remove those volumeMounts, or use a volume of your own.",
			strings.Join(containerMounts, ", "),
		))
	}
	if len(reservedVolumes) > 0 {
		messages = append(messages, fmt.Sprintf(
			"Volume declarations use names reserved by the operator for the credential proxy: %s. "+
				"Choose a different volume name.",
			strings.Join(reservedVolumes, ", "),
		))
	}
	if len(forgeVolumeSources) > 0 {
		messages = append(messages, fmt.Sprintf(
			"Volume declarations reference credential Secrets owned by the credential proxy: %s. "+
				"The credentialsRef Secret of a forge or of an external MCP server is for the credential proxy alone. "+
				"Remove those volume declarations from spec.deployment.",
			strings.Join(forgeVolumeSources, ", "),
		))
	}
	if len(forgeEnvRefs) > 0 {
		messages = append(messages, fmt.Sprintf(
			"Environment variable declarations reference credential Secrets owned by the credential proxy: %s. "+
				"The credentialsRef Secret of a forge or of an external MCP server is for the credential proxy alone. "+
				"Remove those Secret references from spec.deployment or the offending AgentPlugin.",
			strings.Join(forgeEnvRefs, ", "),
		))
	}
	if len(pluginOperatorSecretRefs) > 0 {
		messages = append(messages, fmt.Sprintf(
			"AgentPlugin environment variable declarations reference Secrets reserved by the operator: %s. "+
				"AgentPlugins may only reference their own Secrets, not operator-managed or platform-agent Secrets. "+
				"Remove those Secret references from the offending AgentPlugin.",
			strings.Join(pluginOperatorSecretRefs, ", "),
		))
	}
	return strings.Join(messages, " ")
}
