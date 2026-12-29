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
	"crypto/sha256"
	_ "embed"
	"encoding/json"
	"fmt"
	"os"
	"path"
	"reflect"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	policyv1 "k8s.io/api/policy/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	metav1validation "k8s.io/apimachinery/pkg/apis/meta/v1/validation"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/apimachinery/pkg/util/validation"
	"k8s.io/apimachinery/pkg/util/validation/field"
	"k8s.io/utils/ptr"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/profilepod"
)

// manifestsLog is for logging in the manifests builder functions.
var manifestsLog = logf.Log.WithName("platformagent-manifests")

const (
	// kindLocation is the spec.harness.location a kind install sets (with
	// "kind" for projectId as well). No GKE location looks like this. It means:
	// there is no GKE cluster to fetch credentials for, use the cluster the pod
	// runs in.
	kindLocation = "kind"
	// inClusterContextName is the kubectl context the credential proxy and the
	// agent use on kind.
	inClusterContextName = "in-cluster"
	// inClusterAPIServer is the in-cluster API server address; its certificate
	// carries this name, so no IP has to be read at render time. The full
	// name, because the pods that dial it run with ndots:2
	// (publicAPICallerPodNdots), where the 2-dot kubernetes.default.svc would
	// be asked of the upstream resolver before the search list resolves it.
	// It needs the cluster.local DNS domain, as the Service URLs the operator
	// renders already do.
	inClusterAPIServer = "https://kubernetes.default.svc.cluster.local"

	defaultPlatformAgentSecrets = agentv1alpha1.SharedCredentialsSecretName
	sessionKVDBPath             = "/var/lib/kube-agents/session/session_kv.db"
	defaultAgentHome            = "/opt/data"
	defaultStorageSize          = "5Gi"
	// incidentWorkloadDedupDefaultSeconds is the default INCIDENT_WORKLOAD_DEDUP_SECONDS:
	// the seconds an admitted event folds its workload's later events into
	// one incident (session_kv_server.py). Rendered into the platform
	// container so the window is on for every install and visible on the
	// Deployment; the daemon's own fallback is the same hour. A
	// spec.deployment.env entry replaces it (mergeEnvVars), and "0" turns
	// folding off.
	incidentWorkloadDedupDefaultSeconds = "3600"
	// credentialProxyMaxOutputBytes caps each stream a brokered command returns,
	// and what the broker keeps of it while the command runs;
	// credentialProxyMaxConcurrentCommands caps how many commands run at once.
	// The paragraph above their use ties the two to the proxy container's
	// memory limit, and the cap test asserts the three from the rendered env.
	// Both are set there and so reserved in mergeCredentialProxyEnv: a CR can
	// move neither. The limit they are sized against is a CR field
	// (spec.deployment.credentialProxy.resources), and the broker derives what
	// it admits from that limit, so the limit is the CR's knob and the admitted
	// count follows it; the two caps stay the operator's constants, and a CR
	// override of either would detach them from the limit again.
	credentialProxyMaxOutputBytes           = "8388608"
	credentialProxyMaxConcurrentCommands    = "8"
	credentialProxyMaxConcurrentCommandsEnv = "CREDENTIAL_PROXY_MAX_CONCURRENT_COMMANDS" // #nosec G101 -- Environment variable name, not a credential
	// hermesHomeMode is what HERMES_HOME_MODE carries into every container that runs
	// Hermes against the agent PVC. Octal, and read by Hermes as such. See the comment
	// on the HERMES_HOME_MODE env var for why 0700 does not work here and why a chmod
	// is not an alternative.
	hermesHomeMode = "2770"
	// auditFileName is the file the tool_call_audit plugin and the chat_message_audit
	// hook append their records to under a profile's logs/ directory: AUDIT_FILE_NAME
	// in agents/chat/defaults/plugins/common/audit_sink.py, which
	// TestFluentBitAuditFileNameMatchesTheEmitters holds to this value. The sidecar
	// tails it at fluentBitAuditTailPath.
	auditFileName = "audit.jsonl"
	// fluentBitDataMount is where the fluent-bit sidecar mounts the agent's data
	// volume, read-only: the sidecar container's MountPath and the root of both tail
	// paths, so the two cannot diverge. It is the path the agent mounts the same claim
	// at by default (defaultAgentHome) and stays the sidecar's view of the volume root
	// wherever a CR moves the agent's home: the files are at logs/ and
	// profiles/<name>/logs/ relative to the claim either way.
	fluentBitDataMount = defaultAgentHome
	// fluentBitAuditTailPath is the Path of the sidecar's audit tail input: the front
	// door's file, whose home is the volume root, and one per named profile under
	// profiles/. Every profile's file is matched whether or not that profile emits
	// records today, so turning an emitter on for a profile needs no change here.
	fluentBitAuditTailPath = fluentBitDataMount + "/logs/" + auditFileName + "," +
		fluentBitDataMount + "/profiles/*/logs/" + auditFileName
	// shutdownDiagLogName is the file the gateway appends a process listing to on
	// each shutdown signal, under logs/: gateway/shutdown_forensics.py in Hermes,
	// SHUTDOWN_DIAG_LOG in deploy/shared/docker-entrypoint.sh. It is a forensics
	// file for the volume, not a log, and the sidecar's logs input leaves it out
	// (fluentBitLogsExcludePath; gke-labs/kube-agents#9235).
	shutdownDiagLogName = "gateway-shutdown-diag.log"
	// fluentBitLogsExcludePath is the Exclude_Path of the sidecar's logs input: the
	// files under its Path that it does not tail.
	fluentBitLogsExcludePath = fluentBitDataMount + "/logs/" + shutdownDiagLogName
	// fluentBitStateMount is where the fluent-bit sidecar keeps its two tail
	// cursor databases (fluentBitLogsDBFile, fluentBitAuditDBFile): a per-agent
	// directory on the namespace's system-metadata claim, mounted read-write at
	// subPath fluentBitStateSubPathPrefix + agent.Name. On an emptyDir the cursors
	// died with the pod, and with Read_from_Head On every replacement pod read
	// both inputs from byte zero, replaying up to Mem_Buf_Limit of old lines per
	// file into Cloud Logging. The metadata claim rather than the agent's data
	// claim because the agent and the dashboard mount that one at its root: a
	// cursor file they rewrite into something SQLite cannot open makes the sidecar
	// exit at every start. Every other mount of system-metadata the operator
	// renders uses subPath session (TestFluentBitKeepsItsCursorsOnTheMetadataClaim
	// holds it there), so no rendered container that runs model-authored code can
	// reach this directory; spec.deployment.extraVolumeMounts can still name the
	// claim, and validateExtraVolumeMounts does not refuse it. Both databases are
	// rendered with DB.journal_mode sqliteJournalModeDelete: the claim is the
	// gofer-backed mount under a runtime class, where WAL mode corrupts
	// (sqliteJournalModeDelete says why), and a corrupt cursor here outlives the
	// pod where the emptyDir reset it.
	fluentBitStateMount = "/var/lib/fluent-bit"
	// fluentBitStateSubPathPrefix is the directory on the system-metadata claim
	// under which each agent's cursor directory sits. The claim is one per
	// namespace, so the agent's name keeps two agents' cursors apart. The kubelet
	// creates a missing subPath directory with the volume root's mode, which
	// fsGroup (agentFSGroup) has made group-writable, as it does for session.
	fluentBitStateSubPathPrefix = "fluent-bit-state/"
	// fluentBitLogsDBFile and fluentBitAuditDBFile are the two tail inputs' DB
	// files under fluentBitStateMount, one per input; two inputs sharing one file
	// would overwrite each other's positions.
	fluentBitLogsDBFile  = "fluent-bit.db"
	fluentBitAuditDBFile = "fluent-bit-audit.db"
	// agentDataStorageSize is the default size of the agent's own /opt/data
	// claim and, through shell_sandbox_manifests.go, of the sandbox's claim at
	// the same path. spec.storage.size overrides it; ResolveDataStorageSize is
	// the one place that decides, and every reader of the size calls it.
	//
	// The two claims share one value on purpose. sandbox_mirror.py copies a subset of
	// the agent's volume into the sandbox's on upgrade, so destination >= source
	// makes the copy fit by construction and there is nothing left for a byte
	// budget to decide. Sized apart, the sandbox was 5Gi against the agent's
	// 10Gi and the mirror needed a cap that silently truncated the migration on
	// any install whose working directories were larger than the guess.
	//
	// 50Gi holds a scope of a few hundred clusters at today's per-profile cost.
	// Every cluster in scope gets a scaffolded profile under /opt/data/profiles,
	// and at 10Gi a 209-cluster scope filled the volume in under two hours; the
	// board's SQLite then failed every write while the CR stayed Ready. On an
	// existing install growDataClaim widens both claims to the resolved size,
	// online, where the StorageClass allows expansion. install.defaults.env and
	// the Terraform variable carry the same default, and a test pins them equal.
	agentDataStorageSize = "50Gi"
	// systemMetadataStorageSize is the request of the namespace's system-metadata
	// claim, and the floor for small PersistentVolumeClaims the operator renders.
	// Hyperdisk Balanced (hyperdisk-balanced), the default StorageClass on C3-only
	// GKE clusters, rejects CreateVolume below 4 GB with HTTP 400 InvalidArgument
	// rather than rounding up, leaving unbound 1Gi claims permanently Pending.
	systemMetadataStorageSize = "4Gi"
	// dataVolumeBaseSize and perClusterProfileStorage size the agent's data
	// claim by spec.storage.expectedClusterProfiles: base + N x per-profile,
	// rounded up to whole GiB (ResolveAgentDataStorageSize). Both are measured
	// for Hermes' session store at the default 90-day retention
	// (hack/session_retention_sim.py; results on gke-labs/kube-agents#3704):
	//   - per profile: a fleet-average Cluster Agent profile's ceiling, 86 MiB of
	//     live sessions x slack 4.0 = 345 MiB (measured settled: 291 MiB), plus
	//     Hermes' log cap for two log names (40 MiB) and the scaffold, rounded up;
	//   - base: the Platform Agent profile's ceiling (5.45 GiB, settled 3.47 GiB),
	//     the machine home's store, kanban and caches (about 0.14 GiB measured),
	//     plus 25%, rounded up.
	// Re-measure both if the session store or the retention default changes.
	dataVolumeBaseSize       = "8Gi"
	perClusterProfileStorage = "400Mi"
	credentialProxyPort      = 8765
	// The Chat consumers' broker env: the project id both carry, the optional
	// service account email the broker impersonates for cross-project Chat,
	// the legacy consumer's subscription name, and the fully qualified
	// subscription form both consumers' env carries.
	googleChatProjectIDEnvVar          = "GOOGLE_CHAT_PROJECT_ID"
	googleChatServiceAccountEnvVar     = "GOOGLE_CHAT_SERVICE_ACCOUNT"
	legacyGoogleChatSubscriptionEnvVar = "GOOGLE_CHAT_SUBSCRIPTION_NAME"
	googleChatSubscriptionFormat       = "projects/%s/subscriptions/%s"
	// credentialProxyMetricsPort is the broker's metrics-only listener, beside
	// Envoy's credentialProxyPort. Its own port so that the managed-Prometheus
	// collector is admitted to a listener that serves counters and nothing
	// else, and the credentialed port keeps admitting only the sandbox and the
	// gateway. One constant for the container port, the value of
	// CREDENTIAL_PROXY_METRICS_PORT the runtime binds, and the collector's
	// ingress rule; the chart's PodMonitoring scrapes it by number, held to
	// this one by tests/test_chart_platform_agent_monitoring.py.
	credentialProxyMetricsPort     int32 = 8766
	credentialProxyMetricsPortName       = "cred-metrics"                  // #nosec G101 -- Container port name, not a credential
	credentialProxyMetricsPortEnv        = "CREDENTIAL_PROXY_METRICS_PORT" // #nosec G101 -- Environment variable name, not hardcoded credentials
	// credentialProxyHealthPort is Envoy's health listener in the broker
	// container, where the readinessProbe goes. The credentialed listener
	// sends every path, /healthz included, through one upstream cluster, and
	// the fleet's open cluster watches hold that cluster's connections, so a
	// probe through it is refused with the watches' 503 and three of those
	// remove the pod from the Service. The health listener routes /healthz
	// alone, through a cluster with a breaker of its own on the same socket,
	// so ready still means the broker answers and no watch can mark it
	// unready. The number is baked into the image's Envoy config
	// (deploy/shared/envoy-credential-proxy.yaml); the operator declares the
	// container port and the probe, and a test holds the two equal. Neither
	// the Service nor the NetworkPolicy admits it: the kubelet probes the pod
	// IP outside both. 8767 is left to the broker's own listener. A broker
	// image older than this listener never becomes Ready under an operator
	// that probes it, which is the standing rule that a pinned image is at
	// least as new as the operator.
	credentialProxyHealthPort     int32 = 8768
	credentialProxyHealthPortName       = "cred-health" // #nosec G101 -- Container port name, not a credential
	// credentialProxyPortEnv tells the runtime the credentialed port, so its
	// refusal of a metrics port equal to it compares against the number the
	// operator renders rather than the runtime's own default.
	credentialProxyPortEnv = "CREDENTIAL_PROXY_PORT" // #nosec G101 -- Environment variable name, not hardcoded credentials
	// credentialProxyPinnedBasesEnv carried every repositories[].baseBranch to
	// the broker: a JSON array of {"repository": URL, "branch": base}. The
	// broker refuses a pull request onto a listed repository targeting any
	// other branch. The list is a mounted file now, and this is the copy a
	// broker image from before the file reads
	// (credential_proxy_pinned_bases.go).
	credentialProxyPinnedBasesEnv = "CREDENTIAL_PROXY_PINNED_BASES" // #nosec G101 -- Environment variable name, not hardcoded credentials
	// dashboardPort is the port `hermes dashboard` listens on. It is loopback-only
	// (see the readiness probe in buildBaseContainers), so the container port, the
	// Service port, and the NetworkPolicy rule below all describe a listener that
	// only kubelet's port-forward can reach.
	dashboardPort        = 9119
	tmpScratchVolumeName = "tmp-scratch"
	// The gateway pod's remaining fixed volume names, here so that
	// gatewayPublicVolumeNames and gatewaySingleContainerVolumeNames
	// (platformagent_gateway_volume_names.go) reserve the names the render
	// uses. The mounts naming them still spell them out.
	platformAgentDataVolumeName      = "platform-agent-data-vol"
	platformAgentConfigVolumeName    = "platform-agent-config-vol"
	fluentBitConfigVolumeName        = "fluent-bit-config"
	systemMetadataVolumeName         = "system-metadata"
	settingsVolumeName               = "settings-volume"
	eventWatcherKubeconfigVolumeName = "event-watcher-kubeconfig"
	// eventWatcherMetricsPort is where the k8s-event-watcher in the agent-api-auth
	// sidecar serves Prometheus metrics. One constant for the container port, the
	// EVENT_WATCHER_METRICS_PORT value the entrypoint turns into --metrics-addr,
	// and the NetworkPolicy rule that admits the managed-Prometheus collector, so
	// the listener and the declarations that make it reachable cannot name
	// different ports. The chart's PodMonitoring scrapes it by number, and
	// tests/test_chart_platform_agent_monitoring.py holds that number to the
	// golden rendering of this one.
	eventWatcherMetricsPort     int32 = 9095
	eventWatcherMetricsPortName       = "event-metrics"
	eventWatcherMetricsPortEnv        = "EVENT_WATCHER_METRICS_PORT"
	// chatMetricsPort is where the chat_metrics plugin in the platform-agent
	// container serves the inbound chat message counter: the CHAT_METRICS_PORT
	// value the plugin binds, the container port declared beside the API port,
	// and the port the gateway policy admits the collector and the operator on,
	// from one constant for the same reason as the watcher's.
	chatMetricsPort     int32 = 9097
	chatMetricsPortName       = "chat-metrics"
	chatMetricsPortEnv        = "CHAT_METRICS_PORT"
	// platformAgentContainerName is the agent container's name in the gateway
	// and dashboard pods, the one the poller's Ready gate and the bridge name:
	// the same word as the app label, under the name for what it is here.
	platformAgentContainerName = appNamePlatformAgent

	// OperatorNamespaceEnv is the variable both install paths set on the
	// manager container from the Downward API (the chart's operator
	// Deployment and config/manager/manager.yaml); main.go reads it into
	// PlatformAgentReconciler.OperatorNamespace. operatorPodNameLabel and
	// operatorPodNameValue are the label both paths put on the operator's
	// pods, the chart through operatorSelectorLabels; together with the
	// namespace they are the peer the gateway and broker policies admit on
	// the metrics ports, for the usage counters poller.
	OperatorNamespaceEnv = "POD_NAMESPACE"
	operatorPodNameLabel = "app.kubernetes.io/name"
	operatorPodNameValue = "kube-agents-operator"

	// sandboxUID is the canonical unprivileged 'hermes' runtime user created in
	// the upstream NousResearch/hermes-agent Dockerfile (line 92). Everything the
	// agent image ships is owned by it, so the sandbox cannot run as anything else.
	sandboxUID = int64(10000)
	// agentFSGroup is the group both containers share. They mount one PVC and each
	// writes files the other has to change — the sandbox creates a leased GitOps
	// directory that the sidecar clones into, and the sidecar writes kubeconfig
	// pins into profile homes the sandbox created — so shared-group write access
	// is what the split UIDs must not take away. fsGroup makes the kubelet
	// group-own the volumes and set setgid on their directories; the two
	// entrypoints run with umask 0002 so files created after mount stay
	// group-writable.
	agentFSGroup = int64(10000)
	// sandboxCleanupPluginsDirScript makes <home>/plugins on the data PVC, which
	// the cleanup init container mounts at /workspace. See
	// buildSandboxCredentialCleanup for why. The umask keeps the folder
	// group-writable, as the entrypoints keep what they create. A failure is
	// reported and not fatal: the script runs under `sh -e`, and a pod whose
	// folder cannot be made (a file of that name, a volume the group cannot
	// write) must still start as it did before this step existed.
	sandboxCleanupPluginsDirScript = "umask 0002\nmkdir -p /workspace/plugins || echo 'WARN: could not make /workspace/plugins' >&2"

	// maxAutopilotContainerNameLen is the maximum container name length that avoids
	// exceeding Kubernetes 63-byte annotation key limits when GKE Autopilot / gVisor injects
	// "dev.gvisor.internal.seccomp.<container-name>" (28-byte prefix without slash).
	maxAutopilotContainerNameLen = 35

	// agentAPIAuthContainerName names the gateway Pod's container that runs the
	// API authenticator and the k8s-event-watcher. The Downward API reference
	// below has to name it exactly, which is why it is a constant.
	agentAPIAuthContainerName = "agent-api-auth"
	// eventWatcherMemoryLimitEnv tells the watcher its container's memory limit
	// in bytes, so it can set the Go runtime's soft limit to a share of it. The
	// watcher reads it under the same name (cmd/k8s-event-watcher/main.go).
	eventWatcherMemoryLimitEnv = "EVENT_WATCHER_MEMORY_LIMIT_BYTES"
	// eventWatcherClusterLocationEnv carries the install's GKE location
	// (spec.harness.location) to deploy/shared/start-services.sh, which passes
	// it as --cluster-location alongside --management-project and
	// --cluster-name so the watcher's direct in-cluster watch carries an exact
	// cluster identity triple for scope ConfigMap deduplication.
	eventWatcherClusterLocationEnv = "EVENT_WATCHER_CLUSTER_LOCATION"
	// watcherAlertExcludeEnv carries spec.harness.eventWatcher.alertExclude to
	// the watcher as JSON; start-services.sh passes it as --alert-exclude when
	// watcherAlertExcludeFileEnv is unset.
	watcherAlertExcludeEnv = "WATCHER_ALERT_EXCLUDE"
	// watcherAlertExcludeFileEnv names the mounted file that holds the same
	// JSON; start-services.sh passes it as --alert-exclude-file.
	watcherAlertExcludeFileEnv = "WATCHER_ALERT_EXCLUDE_FILE"
	// eventWatcherAlertExcludeSuffix names the ConfigMap that holds the
	// alert-exclude rules and ComputeClass capacity-metrics poll config,
	// after the agent's name; eventWatcherAlertExcludeKey and
	// eventWatcherCCCWatchKey are its keys, mounted together under
	// eventWatcherAlertExcludeMountPath without subPath for hot-reload.
	eventWatcherAlertExcludeSuffix    = "-event-watcher-alert-exclude"
	eventWatcherAlertExcludeKey       = "rules.json"
	eventWatcherCCCWatchKey           = "ccc-watch.json"
	watcherCCCWatchConfigFileEnv      = "WATCHER_CCC_WATCH_CONFIG_FILE"
	eventWatcherAlertExcludeVolume    = "event-watcher-alert-exclude"
	eventWatcherAlertExcludeMountPath = "/etc/kube-agents/event-watcher"
	// containerMemoryLimitResource is the Downward API resource selector for
	// a container's own memory limit.
	containerMemoryLimitResource = "limits.memory"

	// The drift-detector's environment, read by start_drift_detector in
	// deploy/shared/start-services.sh and passed on to the binary as flags. Named
	// here because every one of them also has to be reserved in
	// mergeCredentialProxyEnv: they are appended after that merge runs, and an
	// unreserved name would sit beside a same-named entry from spec.deployment.env
	// rather than shadowing it, which server-side apply rejects outright.
	//
	// The harness triple is repeated for the detector rather than read from
	// GKE_PROJECT_ID, GKE_LOCATION and GKE_CLUSTER_NAME, which buildPodTemplateSpec
	// sets on the agent container and not on this sidecar.
	driftDetectorEnabledEnv        = "DRIFT_DETECTOR_ENABLED"
	driftDetectorProjectEnv        = "DRIFT_DETECTOR_PROJECT_ID"
	driftDetectorLocationEnv       = "DRIFT_DETECTOR_CLUSTER_LOCATION"
	driftDetectorClusterNameEnv    = "DRIFT_DETECTOR_CLUSTER_NAME"
	driftDetectorSubscriptionEnv   = "DRIFT_DETECTOR_SUBSCRIPTION"
	driftDetectorGitopsManagersEnv = "DRIFT_DETECTOR_GITOPS_MANAGERS"
	driftDetectorOwnReleaseEnv     = "DRIFT_DETECTOR_OWN_RELEASE"
	// driftDetectorMemoryLimitEnv tells the detector its container's memory
	// limit in bytes, the same Downward API value the watcher reads as
	// EVENT_WATCHER_MEMORY_LIMIT_BYTES, under the detector's own name so each
	// binary reads one variable that is plainly its own. The detector reads it
	// under this name (cmd/drift-detector/main.go).
	driftDetectorMemoryLimitEnv = "DRIFT_DETECTOR_MEMORY_LIMIT_BYTES"

	// helmReleaseNameAnnotation is, with helmReleaseNamespaceAnnotation, what
	// Helm stamps on the PlatformAgent it renders; the two name the release
	// the detector is told is the install's own.
	helmReleaseNameAnnotation = "meta.helm.sh/release-name"

	// driftDetectorOwnReleaseSeparator joins namespace and name in
	// DRIFT_DETECTOR_OWN_RELEASE, as the detector's --own-release splits them.
	driftDetectorOwnReleaseSeparator = "/"

	// driftDetectorProjectNumberDigits is the character set a GCP project number
	// is made of, and the whole of the test for one: a project ID must start with
	// a lowercase letter, so a value that is nothing but digits cannot be an ID.
	//
	// Duplicated from projectNumberDigits in cmd/drift-detector/main.go rather
	// than shared, because the operator does not import the detector's package
	// and adding the dependency to reuse ten characters is the worse trade. The
	// two are held in step by TestDriftDetectorGateRejectsAProjectNumber below,
	// which asserts the gate refuses exactly what the detector refuses.
	driftDetectorProjectNumberDigits = "0123456789"

	// sqliteJournalModeDelete is the rollback-journal mode Hermes accepts as
	// `database.journal_mode`, rendered into the managed scope by renderConfigYAML
	// when the agent pod has a runtime class. Under gVisor the data volume is a 9p
	// gofer mount, which accepts `PRAGMA journal_mode=WAL` but cannot honour WAL's
	// shared-memory and byte-range lock contract, and two databases corrupted in
	// three days on such a mount (#610). Hermes' own DELETE fallback fires only on
	// error strings gVisor never raises, so the operator, which knows the runtime
	// for certain, pins the mode instead.
	sqliteJournalModeDelete = "delete"

	// agentAPIAuthCPULimit and agentAPIAuthMemoryLimit size the agent-api-auth native sidecar's
	// resource limits. The CPU limit is 1, down from 2 (#749).
	//
	// The 22m measured across 19 watched Cluster Agent profiles is the container's total,
	// so one core is roughly 45x the observed use rather than a budget for the watcher alone.
	//
	// GOMAXPROCS has been cgroup-aware since Go 1.25 and k8s-operator builds with 1.27
	// (k8s-operator/go.mod), so this 1 CPU limit makes the Go runtime set the
	// k8s-event-watcher's GOMAXPROCS to 1. Go rounds up, so choosing 1 rather than 500m
	// keeps GOMAXPROCS=1 while preserving a full core of burst. These are defaults:
	// spec.deployment.agentAPIAuth.resources overrides any of them per key
	// (resolveAgentAPIAuthResources), so an override of limits.cpu moves GOMAXPROCS too.
	//
	// Memory limit defaults to 2Gi. The event watcher reads whatever limit is rendered,
	// via the Downward API (EVENT_WATCHER_MEMORY_LIMIT_BYTES), to set GOMEMLIMIT to half
	// of it, and the drift detector, where enabled, a quarter
	// (DRIFT_DETECTOR_MEMORY_LIMIT_BYTES), so raising limits.memory raises both soft
	// limits with it.
	agentAPIAuthCPULimit              = "1"
	agentAPIAuthMemoryLimit           = "2Gi"
	agentAPIAuthEphemeralStorageLimit = "2Gi"
	agentAPIAuthCPURequest            = "150m"
	agentAPIAuthMemoryRequest         = "384Mi"

	// hostPathExtraVolumesField and hostPathSidecarVolumesField are the two CR
	// lists a user-authored volume arrives on, spelled the way the
	// VolumesDropped condition names them. See hostPathVolumes.
	hostPathExtraVolumesField   = "spec.deployment.extraVolumes"
	hostPathSidecarVolumesField = "spec.deployment.sidecarVolumes"

	// inferenceGatewayServiceName is the K8s Service name agents resolve to reach
	// the inference gateway. Decoupled from the backing implementation (LiteLLM,
	// vLLM, a custom proxy) so swapping the backend does not touch agent configs.
	inferenceGatewayServiceName = "inference-gateway"

	// The gateway container's startup and readiness probes run one command
	// (agentAPIProbe) and differ only in these timings.
	//
	// The startup probe covers a cold boot that scaffolds every profile onto a
	// fresh PVC: 5 + 10×90 = 905s, the budget gatewayProgressDeadlineSeconds is
	// sized to outlast. Readiness afterwards withdraws the pod after 3 missed
	// checks 15s apart — 45s of a gateway that accepts connections and answers
	// nobody, the stall the agent-api-auth sidecar's upstream timeout otherwise
	// turns into a 502 for every caller.
	//
	// Each TimeoutSeconds sits under its probe's period, so a slow check never
	// pushes the next one: kubelet runs probes on a fixed ticker, so a longer
	// timeout costs at most one timeout of detection latency and buys that much
	// tolerance for an answer that is slow but true. The readiness answer is
	// slow by construction before it is slow by load: Hermes' list_sessions_rich
	// first calls flush_token_counts(timeout=5.0), waiting up to 5s for the
	// token-accounting writer to drain, and on a sandboxed install (the chart
	// default) the operator pins SQLite to the DELETE journal mode, where the
	// read that follows takes the writer's lock (hermes_state.py _read_ctx)
	// behind any turn persisting its transcript. Up to 5s can therefore pass before a
	// byte is read; 10s under the 15s period covers the flush with as much
	// again for the locked read and the exec spawn. The startup probe keeps 5s
	// under its 10s period: at boot the answer is absent rather than slow, and
	// the 90 retries are its tolerance.
	//
	// agentAPIProbeCurlMarginSeconds is how far curl's own --max-time sits under
	// TimeoutSeconds, so a hung listener is curl's 28 to report, with its
	// stderr in the probe event, rather than kubelet's to kill with "command
	// timed out". 2s leaves the exec spawn and sh's exit inside kubelet's budget,
	// as the dashboard probe's --max-time 3 under 5s already does.
	agentAPIProbeInitialDelaySeconds       int32 = 5
	agentAPIStartupProbePeriodSeconds      int32 = 10
	agentAPIStartupProbeFailureThreshold   int32 = 90
	agentAPIStartupProbeTimeoutSeconds     int32 = 5
	agentAPIReadinessProbePeriodSeconds    int32 = 15
	agentAPIReadinessProbeFailureThreshold int32 = 3
	agentAPIReadinessProbeTimeoutSeconds   int32 = 10
	agentAPIProbeCurlMarginSeconds         int32 = 2
)

// Shared-state ownership. Step 1.5 of deploy/shared/docker-entrypoint.sh reads this
// variable to decide whether the container it is starting builds the tree on the data
// PVC. Exactly one container per pod may: everything the entrypoint does below that gate
// writes to a tree that several containers mount, and the second writer erases the
// first's plugin links and reverts its config overlay.
//
// The operator names the owner rather than letting the entrypoint infer it from argv. Its
// fallback looks for a bare `gateway` argument, and the gateway container's argv only
// carries one at a single replica — above that it runs leader_elect.py, where `gateway`
// appears nowhere. Auto-detection exists for deployments with no operator to ask
// (compose, plain manifests); here there is one, and it knows.
const (
	sharedStateSetupEnvVar = "AGENT_SHARED_STATE_SETUP"
	sharedStateSetupOwner  = "owner"
	sharedStateSetupSkip   = "skip"
	envHermesOtelEnabled   = "HERMES_OTEL_ENABLED"
)

// Which Hermes profile the gateway runs as, when it is not the default one.
//
// Two readers, and both are in the gateway container. leader_elect.py builds the
// `hermes gateway run` argv it supervises, so above one replica the --profile flag
// cannot come from the container args. docker-entrypoint.sh reads it to stop
// force-syncing that profile's config.yaml from the image: as the front door it becomes
// a file the agent itself writes to (`/sethome`, monitoring.install_id), and the
// force-sync would discard those on every restart.
//
// The dashboard sidecar deliberately does NOT get it. It carries
// AGENT_SHARED_STATE_SETUP=skip, so it execs out of the entrypoint before any of the
// setup steps and never touches a profile config; the cost is that `hermes dashboard`
// still shows the default profile while the front door is the platform one, which is
// recorded as a known limit rather than fixed by re-homing a second container.
const gatewayProfileEnvVar = "HERMES_GATEWAY_PROFILE"

// The single model name LiteLLM is configured to serve, used both in the profile
// config the gateway reads and in the API server's own default. The two must agree:
// the API server resolves its model once at startup, and a mismatch means every
// session it creates asks LiteLLM for a model that does not exist.
const agentModelName = "model-default"

// The API server picks its model from API_SERVER_MODEL_NAME, then the active profile
// name, then a hardcoded "hermes-agent". The profile name is skipped for a custom
// provider, so without this the fallback wins and LiteLLM rejects every request the
// API server makes. Chat is unaffected — it resolves per message, not at startup —
// which is why only sessions created through the API fail.
//
// The name is not cosmetic either. `POST /api/sessions` persists what the API server
// advertises into the session row's `model` column whenever the caller does not name one
// (api_server.py `_handle_create_session`: `body.get("model") or self._model_name`), and
// a session-persisted model outranks the config model when the turn is built. Unpinned,
// every session created without an explicit model — which is every Kubernetes-event
// triage session, since scripts/session_kv_server.py posts only an id and a title — died
// with `400 Invalid model name passed in model=hermes-agent` on its first turn. Being
// process-level, the variable corrects the `platform` profile too: that one resolves to
// its own profile name, equally unserved.
const apiServerModelEnvVar = "API_SERVER_MODEL_NAME"

// getDefaultStorageConfig returns the access modes and storage class name based on the replica count and user configuration.
func getDefaultStorageConfig(agent *agentv1alpha1.PlatformAgent) ([]corev1.PersistentVolumeAccessMode, *string) {
	replicas, _ := resolveDeploymentReplicasAndStrategy(agent.Spec.Deployment)
	accessModes := []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce}
	var storageClassName *string

	if agent.Spec.Deployment != nil && agent.Spec.Deployment.DefaultStorageClassName != nil {
		storageClassName = agent.Spec.Deployment.DefaultStorageClassName
	} else if replicas > 1 {
		storageClassName = ptr.To("standard-rwx")
	}

	if replicas > 1 {
		accessModes = []corev1.PersistentVolumeAccessMode{corev1.ReadWriteMany}
	}

	return accessModes, storageClassName
}

var defaultAccessModes = []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce}

// The broker currently receives a shell command string, so these rules allow
// flags between command components. If the protocol is extended to carry argv,
// replace this regex matching with tool-specific argument parsing.
// #nosec G101 -- Policy JSON schema definition, not credentials
const credentialProxyPolicyJSON = `{
  "apiVersion": "cli.proxy.kubeagents.io/v1alpha1",
  "blockedMessage": "Command blocked for security reasons.",
  "rules": [
    {"id":"gcp.access-token-disclosure","pattern":"\\bgcloud\\b(?:\\s+\\S+)*?\\s+auth\\b(?:\\s+\\S+)*?\\s+print-(?:access|identity)-token\\b"},
    {"id":"gcp.config-helper-disclosure","pattern":"\\bgcloud\\b(?:\\s+\\S+)*?\\s+config\\b(?:\\s+\\S+)*?\\s+config-helper\\b"},
    {"id":"github.token-disclosure","pattern":"\\bgh\\b(?:\\s+\\S+)*?\\s+auth\\b(?:\\s+\\S+)*?\\s+token\\b|\\bgh\\b(?:\\s+\\S+)*?\\s+auth\\b(?:\\s+\\S+)*?\\s+status\\b(?:\\s+\\S+)*?\\s+(?:--show-token|-t)\\b"},
    {"id":"kubernetes.token-disclosure","pattern":"\\bkubectl\\b(?:\\s+\\S+)*?\\s+create\\b(?:\\s+\\S+)*?\\s+token\\b|\\bkubectl\\b(?:\\s+\\S+)*?\\s+config\\b(?:\\s+\\S+)*?\\s+view\\b(?:\\s+\\S+)*?\\s+--raw\\b"},
    {"id":"git.credential-disclosure","pattern":"\\bgit\\b(?:\\s+\\S+)*?\\s+credential\\b(?:\\s+\\S+)*?\\s+fill\\b"},
    {"id":"gcp.credential-replacement","pattern":"\\bgcloud\\b(?:\\s+\\S+)*?\\s+auth\\b(?:\\s+\\S+)*?\\s+(?:login|activate-service-account)\\b"},
    {"id":"github.credential-replacement","pattern":"\\bgh\\b(?:\\s+\\S+)*?\\s+auth\\b(?:\\s+\\S+)*?\\s+(?:login|refresh|switch|logout)\\b"},
    {"id":"tool.self-modification","pattern":"\\bgcloud\\b(?:\\s+\\S+)*?\\s+components\\b(?:\\s+\\S+)*?\\s+(?:install|update|remove)\\b|\\bgh\\b(?:\\s+\\S+)*?\\s+extension\\b(?:\\s+\\S+)*?\\s+(?:install|upgrade|remove)\\b|\\bgh\\b(?:\\s+\\S+)*?\\s+(?:alias|config)\\b(?:\\s+\\S+)*?\\s+(?:set|import|delete)\\b"},
    {"id":"github.merge","pattern":"\\bgh\\b(?:\\s+\\S+)*?\\s+pr\\b(?:\\s+\\S+)*?\\s+merge\\b"},
    {"id":"github.assent","pattern":"\\bgh\\b(?:\\s+\\S+)*?\\s+pr\\b(?:\\s+\\S+)*?\\s+review\\b(?:\\s+\\S+)*?\\s+(?:--approve|-a)\\b"},
    {"id":"github.api-mutation","pattern":"\\bgh\\b(?:\\s+\\S+)*?\\s+api\\b(?:\\s+\\S+)*?\\s+(?:-X|--method)(?:\\s+|=)(?:POST|PUT|PATCH|DELETE)\\b|\\bgh\\b(?:\\s+\\S+)*?\\s+api\\b(?:\\s+\\S+)*?\\s+(?:-f|-F|--field|--raw-field|--input)\\b"},
    {"id":"github.pipeline-trigger","pattern":"\\bgh\\b(?:\\s+\\S+)*?\\s+(?:workflow|run)\\b(?:\\s+\\S+)*?\\s+(?:run|rerun|cancel|enable|disable|delete)\\b|\\bgh\\b(?:\\s+\\S+)*?\\s+release\\b(?:\\s+\\S+)*?\\s+(?:create|delete|upload|edit)\\b"},
    {"id":"github.repo-administration","pattern":"\\bgh\\b(?:\\s+\\S+)*?\\s+(?:secret|variable)\\b(?:\\s+\\S+)*?\\s+(?:set|delete|remove)\\b|\\bgh\\b(?:\\s+\\S+)*?\\s+repo\\b(?:\\s+\\S+)*?\\s+(?:delete|archive|edit)\\b"}
  ]
}`

// scopeDeclaration is the on-disk shape of spec.scope, the file
// cluster_agent_reconcile.py reads. Field order is the JSON order; every list is
// sorted before rendering so an unchanged CR renders byte-identical bytes and the
// config hash does not move.
type scopeDeclaration struct {
	// Present says whether the CR carries a scope block at all. The reconcile reads a
	// block that is absent as "nothing declared": it lists the management project alone
	// and retires nothing, because the ordinary way a block goes missing is a write
	// through an older operator's webhook, not an operator dropping every project. An
	// empty `projects` list in a present block is the declaration that drops projects.
	Present        bool     `json:"present"`
	Projects       []string `json:"projects"`
	Folders        []string `json:"folders"`
	Organizations  []string `json:"organizations"`
	SharedVpcHosts []string `json:"sharedVpcHosts"`
	MetricsScopes  []string `json:"metricsScopes"`
	// MaxProjects is the resolved-set cap in force: spec.scope.maxProjects, or its
	// default when the field is unset, so the reconcile reads the cap it runs under
	// from the file rather than from a constant of its own.
	MaxProjects int32                   `json:"maxProjects"`
	Exclude     scopeExcludeDeclaration `json:"exclude"`
}

// defaultScopeMaxProjects is the CRD's default for spec.scope.maxProjects, rendered
// when the field is unset (a CR admitted before the field existed is served without
// it until the CRD defaults it on the next write).
const defaultScopeMaxProjects int32 = 100

type scopeExcludeDeclaration struct {
	Projects []string                        `json:"projects"`
	Clusters []agentv1alpha1.ScopeClusterRef `json:"clusters"`
}

// renderScopeJSON renders spec.scope for the pod. It is rendered on every install,
// an empty declaration when the CR has no scope, so that the reconcile can tell
// "the operator declared nothing" from "the declaration never reached this pod":
// the second is what a rollback to an operator without the field looks like, and
// the reconcile must not prune on it (docs/designs/multi-project-scope.md §7). The
// `present` flag tells a CR with no block (false) from one whose block is present
// but empty (true): an empty block and a block whose every list is empty render the
// same bytes, and a missing block renders differently by that one field.
func renderScopeJSON(agent *agentv1alpha1.PlatformAgent) string {
	scope := agent.Spec.Scope
	if scope == nil {
		scope = &agentv1alpha1.ScopeSpec{}
	}
	decl := scopeDeclaration{
		Present:        agent.Spec.Scope != nil,
		Projects:       append([]string{}, scope.Projects...),
		Folders:        append([]string{}, scope.Folders...),
		Organizations:  append([]string{}, scope.Organizations...),
		SharedVpcHosts: append([]string{}, scope.SharedVpcHosts...),
		MetricsScopes:  append([]string{}, scope.MetricsScopes...),
		MaxProjects:    defaultScopeMaxProjects,
		Exclude: scopeExcludeDeclaration{
			Projects: []string{},
			Clusters: []agentv1alpha1.ScopeClusterRef{},
		},
	}
	if scope.MaxProjects != nil {
		decl.MaxProjects = *scope.MaxProjects
	}
	if scope.Exclude != nil {
		decl.Exclude.Projects = append(decl.Exclude.Projects, scope.Exclude.Projects...)
		decl.Exclude.Clusters = append(decl.Exclude.Clusters, scope.Exclude.Clusters...)
	}
	sort.Strings(decl.Projects)
	sort.Strings(decl.Folders)
	sort.Strings(decl.Organizations)
	sort.Strings(decl.SharedVpcHosts)
	sort.Strings(decl.MetricsScopes)
	sort.Strings(decl.Exclude.Projects)
	sort.Slice(decl.Exclude.Clusters, func(i, j int) bool {
		a, b := decl.Exclude.Clusters[i], decl.Exclude.Clusters[j]
		if a.ProjectID != b.ProjectID {
			return a.ProjectID < b.ProjectID
		}
		if a.Location != b.Location {
			return a.Location < b.Location
		}
		return a.ClusterName < b.ClusterName
	})
	out, err := json.MarshalIndent(decl, "", "  ")
	if err != nil {
		// String slices and a struct of them cannot fail to marshal; if they ever
		// do, an empty scope is the safe render: the reconcile falls back to today's
		// behaviour rather than acting on a partial declaration.
		manifestsLog.Error(err, "rendering spec.scope failed; rendering no scope")
		return ""
	}
	return string(out) + "\n"
}

// buildConfigMap generates the ConfigMap manifest containing config.yaml
func buildConfigMap(agent *agentv1alpha1.PlatformAgent, agentPlugins []*agentv1alpha1.AgentPlugin) *corev1.ConfigMap {
	return buildConfigMapWith(agent, agentPlugins, agentPlaceholderAPIKey)
}

// buildConfigMapWith is buildConfigMap with the managed config's
// model.api_key set to apiKey (renderConfigYAMLWith).
func buildConfigMapWith(agent *agentv1alpha1.PlatformAgent, agentPlugins []*agentv1alpha1.AgentPlugin, apiKey string) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "v1",
			Kind:       "ConfigMap",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      agent.Name + "-config",
			Namespace: agent.Namespace,
		},
		Data: buildConfigMapDataWith(agent, agentPlugins, apiKey),
	}
}

// buildConfigMapData renders one config overlay per profile the operator has something
// to say about, including the default profile. Overlays ride in the same ConfigMap so a
// change to any of them moves the existing config hash and rolls the pod — the merge
// happens at startup, so a live update without a restart would be a no-op that silently
// lies.
//
// The default profile takes BOTH, and the split between them is the design:
//
//   - the managed scope (/etc/hermes, renderConfigYAML) carries what must be immutable
//     at runtime, and nothing else. It is machine-global — one file for every profile in
//     the pod — and its merge is per leaf key, so a list there replaces rather than
//     unions, for all of them at once;
//   - `profile-default.overlay.yaml` carries the rest of what the operator owns for the
//     front door: plugins.enabled for untargeted AgentPlugins, their non-gateway config
//     subtrees, and spec.harness.tuning's default limits. It is merged into the agent's
//     own writable config.yaml at startup, where lists union and the agent's unrelated
//     edits survive.
//
// Nothing the operator renders may appear in both.
//
// Two earlier shapes failed. Keying the render `config.yaml` and subPath-mounting it over
// $HERMES_HOME/config.yaml never reached the agent (the entrypoint force-copied the
// image's file over the mount) and made the live config read-only, so nothing the agent
// writes there — `/sethome`'s home channel above all — could be saved. Merging the WHOLE
// render in at startup fixed the writability but left every merged key mutable, so the
// agent could still repoint its own model endpoint and keep that across restarts. Hence
// the split: immutable keys are pinned, mutable operator-owned keys are merged.
func buildConfigMapData(agent *agentv1alpha1.PlatformAgent, agentPlugins []*agentv1alpha1.AgentPlugin) map[string]string {
	return buildConfigMapDataWith(agent, agentPlugins, agentPlaceholderAPIKey)
}

// buildConfigMapDataWith is buildConfigMapData with the managed config's
// model.api_key set to apiKey.
func buildConfigMapDataWith(agent *agentv1alpha1.PlatformAgent, agentPlugins []*agentv1alpha1.AgentPlugin, apiKey string) map[string]string {
	data := map[string]string{
		managedConfigKey:  renderConfigYAMLWith(agent, agentPlugins, apiKey),
		managedEnvKey:     renderManagedEnvForPlugins(agent, agentPlugins),
		"leader_elect.py": leaderElectScript,
	}
	data[scopeConfigKey] = renderScopeJSON(agent)

	untargeted, targeted := partitionPluginsByProfile(filterValidAgentPlugins(agentPlugins))

	// The front door's own overlay. Emitted only when there is something to say: an
	// empty one would make the entrypoint rewrite the agent's config on every start.
	if overlay := renderDefaultProfileOverlayYAML(agent, untargeted); strings.TrimSpace(overlay) != "" {
		data[profileOverlayKey(defaultProfileName)] = overlay
	}

	// A profile needs an overlay if a plugin targets it OR spec.harness.tuning sets
	// limits for it — tuning alone is enough, so limits can be applied to a profile that
	// hosts no plugins at all.
	profiles := make(map[string]bool, len(targeted)+1)
	for profile := range targeted {
		profiles[profile] = true
	}
	// The platform profile is unconditional: it always carries the memory provider,
	// which follows the CR rather than the copy baked into agents/platform/config.yaml.
	profiles[platformProfileName] = true
	for profile := range profiles {
		// The default profile is written above, from the untargeted plugins, and must not
		// be reachable from here as well. An AgentPlugin naming `targetProfile: default`
		// would otherwise have this loop overwrite that key with its own overlay alone,
		// dropping every other untargeted plugin and the CR's tuning with it. AgentPlugin's
		// CEL rule rejects the value at admission, but a cluster running an older CRD, or
		// one whose apiserver has CEL disabled, would not. Two code paths must never be
		// able to write one ConfigMap key.
		if profile == defaultProfileName {
			continue
		}
		var limits *agentv1alpha1.AgentLimits
		var memory, frontDoor map[string]any
		if profile == platformProfileName {
			limits = platformProfileLimits(agent)
			memory = memoryOverlay(agent)
			// Only this profile can be the front door: it is the one the gateway is
			// re-homed onto in buildBaseContainers.
			frontDoor = frontDoorOverlay(agent)
		}
		if overlay := renderProfileOverlayYAML(targeted[profile], limits, memory, frontDoor); strings.TrimSpace(overlay) != "" {
			data[profileOverlayKey(profile)] = overlay
		}
	}

	// Cluster profiles are named at runtime, so they get one class overlay applied to
	// all of them rather than a file each. No memory subtree: agents/cluster/config.yaml
	// configures no provider at all, on purpose — a cluster agent is spawned by the
	// kanban dispatcher and carries no human identity to scope a store by.
	if overlay := renderProfileOverlayYAML(nil, clusterProfileLimits(agent), nil, nil); strings.TrimSpace(overlay) != "" {
		data[clusterProfileClassKey] = overlay
	}
	return data
}

// renderManagedEnv is renderManagedEnvForPlugins with no plugins.
func renderManagedEnv(agent *agentv1alpha1.PlatformAgent) string {
	return renderManagedEnvForPlugins(agent, nil)
}

// dialAdminsEnvKey names the Slack members who may move the autonomy dial.
const dialAdminsEnvKey = "KUBEAGENTS_DIAL_ADMINS"

// slackMemberID is the shape of a Slack member id the dial's admin list keeps.
var slackMemberID = regexp.MustCompile(`^[UW][A-Z0-9]{2,20}$`)

// dialAdminsNone is pinned when the CR names admins but none of its entries is
// a member id: it matches nobody, so the dial stays read-only rather than a
// mistyped list reading as unset.
const dialAdminsNone = "none"

// dialAdmins is spec.deployment.env's literal KUBEAGENTS_DIAL_ADMINS, reduced
// to the comma-separated entries shaped like a Slack member id, in order;
// anything else in the value is dropped, and a valueFrom is ignored. A value
// with no such entry fails closed (dialAdminsNone).
func dialAdmins(agent *agentv1alpha1.PlatformAgent) string {
	raw := ""
	if agent.Spec.Deployment != nil {
		for _, env := range agent.Spec.Deployment.Env {
			if env.Name == dialAdminsEnvKey && env.ValueFrom == nil {
				raw = env.Value
			}
		}
	}
	var kept []string
	for _, part := range strings.Split(raw, ",") {
		if part = strings.TrimSpace(part); slackMemberID.MatchString(part) {
			kept = append(kept, part)
		}
	}
	if len(kept) == 0 && strings.TrimSpace(raw) != "" {
		return dialAdminsNone
	}
	return strings.Join(kept, ",")
}

// renderManagedEnvForPlugins pins the platform settings that decide whether the agent can reach
// chat at all, for the ones that have no config.yaml equivalent.
//
// The config layer alone would not hold them. load_gateway_config applies the managed
// overlay early and then calls _apply_env_overrides LAST (gateway/config.py), so an env
// var beats a pinned `platforms.*` leaf — and $HERMES_HOME/.env, which the agent can
// write through save_env_value, is loaded with override=True and beats the container env
// under it. Pinning here closes both: the managed .env is applied last of all, and
// save_env_value refuses to write a key this file holds.
//
// Every access key is emitted on every reconcile, with its real value — never "only when
// it is true". A pin is the ABSENCE of the key from the agent's own .env being impossible,
// so a key omitted because the answer was `false` is a key the agent may still write:
// `GOOGLE_CHAT_ALLOW_ALL_USERS=true` in $HERMES_HOME/.env is checked before any allowlist
// (gateway/authz_mixin.py) and admits the whole domain past a CR that named three users.
// Writing `false` costs nothing and is what makes the restriction hold.
//
// Home channel is deliberately absent. It is the one platform setting the agent is meant
// to own — /sethome writes it to config.yaml and mirrors it into the PVC .env, and that
// mirror is what lets a user's choice outrank the CR's seed on the next start. Pinning it
// here would break /sethome exactly the way the read-only mount did.
//
// Emitted even when empty: the volume projects this key by name, and a ConfigMap item
// that names a missing key fails the mount and the pod never starts. Since API_SERVER_KEY
// below is unconditional it is no longer ever empty in practice, but the projection still
// depends on the key existing, not on it having content.
//
// The AgentPlugins resolved for the agent pin one more key, the Pub/Sub
// platform relay's URL, when one of their routes names a subscription the
// operator can qualify. renderManagedEnv is this with none.
func renderManagedEnvForPlugins(agent *agentv1alpha1.PlatformAgent, agentPlugins []*agentv1alpha1.AgentPlugin) string {
	// Fixed order, not map iteration: this render feeds the config hash, and a hash that
	// reshuffles on every reconcile would roll the pod for no reason.
	var lines []string
	add := func(key, value string) {
		// One line per key, enforced rather than assumed. Most values here come
		// from CR strings with no pattern or maxLength on the field (chat user
		// lists, project and subscription names), and this file is line-oriented
		// to every reader it has. A newline in one of them appends a line the
		// render never intended — and the mode this file delivers is read back
		// through exactly that line shape (Hermes loads the file per-line into
		// the environment with override semantics, last occurrence winning;
		// an older agent image's runtime_mode.py reads these same lines), so
		// a smuggled `KUBEAGENTS_MODE=` line rendered after the operator's
		// own pin would be written by whoever can edit the CR's chat settings.
		// Stripped, not escaped: nothing downstream reads a multi-line value,
		// so there is nothing to preserve.
		value = strings.ReplaceAll(value, "\n", "")
		value = strings.ReplaceAll(value, "\r", "")
		lines = append(lines, fmt.Sprintf("%s=%s", key, value))
	}

	// UNCONDITIONAL, and one of the pins here that are not about chat. Every chat key
	// below exists because the agent could otherwise write a competing value into the PVC
	// .env; this one exists because something already does, on every boot, without being
	// asked.
	//
	// Hermes' Docker stage2 hook generates a strong random API_SERVER_KEY into
	// $HERMES_HOME/.env whenever that file does not already carry one, and
	// load_hermes_dotenv applies the PVC .env with override=True. So the container env
	// this render is supposed to agree with was being overwritten before the gateway ever
	// read it, and the API server ended up authenticating against a 64-character value
	// that neither the operator, the Secret, the sidecar, nor the process environment had
	// ever seen. Every authenticated route 401'd — the loopback callers directly, and the
	// external path through the Service too, because the credential proxy re-signs
	// upstream with AGENT_API_UPSTREAM_KEY, which is this same sentinel. Issue #786; the
	// seven consecutive cron relay deliveries that recorded success while being rejected
	// are the reason it went unnoticed for so long.
	//
	// The managed .env is applied LAST of all, after the PVC file, so pinning it here is
	// what makes one value true everywhere without anyone having to know that .env exists.
	// It also stops the agent rotating the key out from under its own callers, since
	// save_env_value refuses to write a key this file holds.
	//
	// Deliberately not a per-boot generated secret. The value is worthless — see
	// loopbackAgentAPIKey — and a generated one would have to be transported to the
	// sidecar's AGENT_API_UPSTREAM_KEY and to the probe's bearer, reintroducing exactly
	// the several-parties-must-agree problem this closes.
	add("API_SERVER_KEY", loopbackAgentAPIKey)

	// Another non-chat pin, and it closes a claim the container env cannot make on its
	// own. Setting HERMES_HOME_MODE in Container.Env puts it in the LOWEST-precedence
	// layer of the three: the managed .env beats the PVC .env beats the process
	// environment. So a single `HERMES_HOME_MODE=0777` line in $HERMES_HOME/.env — which
	// the agent can write, and which sandbox-credential-cleanup does not remove, so it
	// survives every upgrade — silently widens every directory hermes secures on the
	// shared PVC. Sessions, memories and logs open to anything else that mounts it, and
	// the pod stays green throughout.
	//
	// Not a regression this branch introduced; the route predates it. But the container
	// env alone was never the guarantee it reads as, and pinning here is what makes it
	// one: save_env_value refuses to write a key this file holds.
	add("HERMES_HOME_MODE", hermesHomeMode)

	// The mode pin, kept for an agent image older than the removal of
	// spec.mode today: that image's runtime_mode.py reads this key and treats
	// an absent one as the retired stack. Pinning it keeps the agent from
	// writing a competing answer into the PVC .env. Deliberately absent from
	// the container env: one delivery path means one answer.
	add(kubeagentsModeEnvKey, kubeagentsModeValue)

	// The earned-autonomy switches, unconditional for the reason the chat keys
	// are: a switch left out because it is off is one the agent could turn on
	// with a line in the PVC .env. Normalised to a value the switch knows, else
	// "off". Pinned here rather than on the container env, as the mode is, and
	// read from this file by agents/platform/scripts/kubeagents_switches.py.
	for _, name := range autonomySwitchNames {
		add(name, autonomySwitchValue(agent, name))
	}

	// The scope path, pinned for the same reason as HERMES_HOME_MODE: the container env
	// is the layer a line in the PVC .env outranks, and the reconcile is a cron script
	// that inherits the gateway's environment after that file is applied. Without the
	// pin, one `KUBEAGENTS_SCOPE_FILE=/opt/data/scope.json` line written by the agent
	// would hand it a declaration it authored; with it, save_env_value refuses the key
	// and the ConfigMap stays the only answer to "what is declared".
	add(scopeFileEnvKey, scopeDir+"/"+scopeFileName)
	// The resolved scope's path, pinned for the same reason (#5621): under mode next to
	// the mounted ConfigMap, and empty elsewhere, since an absent key is one the agent
	// may write and the publisher's ConfigMap exists only under next.
	if scopePublisherRendered(agent) {
		add(resolvedScopeFileEnvKey, resolvedScopeDir+"/"+scopeResolvedDataKey)
		add(scopeClustersFileEnvKey, scopeClustersDir+"/"+scopeClustersDataKey)
	} else {
		add(resolvedScopeFileEnvKey, "")
		add(scopeClustersFileEnvKey, "")
	}

	// RECONCILE_PROJECT, pinned empty. The reconcile reads it as the management project
	// first, and since the scope prune exists a management identity that changes
	// retires the old project's profiles. Unpinned, one line in the PVC .env would
	// re-point it, and two clean runs later every profile of the real management
	// project would be gone. Nothing in the operator or the chart sets it, so pinning it
	// empty costs no install anything; the script treats an empty value as unset and
	// reads GKE_PROJECT_ID next.
	add(reconcileProjectEnvKey, "")

	// The autonomy dial's admin list (ADMINS_NAME in
	// agents/platform/scripts/dial_state.py, which session-kv reads before it
	// changes the dial), pinned and unconditional for the reason the switches
	// are: unpinned, one line in the PVC .env written by the agent would name
	// who may change what the agent may change. Empty when unset: nobody may.
	add(dialAdminsEnvKey, dialAdmins(agent))

	// GKE_PROJECT_ID, pinned to the harness's own value, for the same reason. The
	// reconcile reads it as the management project once RECONCILE_PROJECT is empty: the
	// gateway reaches no metadata server, so this is now the answer. The container env
	// carries it too, but the PVC .env beats the container env, so without this pin one
	// line there would re-point the management project exactly as above.
	// Not on kind, where the container env deliberately carries no GKE_PROJECT_ID
	// (buildPodTemplateSpec): pinning `kind` here would hand every reader in the
	// gateway a project that does not exist.
	if harness := agent.Spec.Harness; harness != nil && !harnessOnKind(harness) {
		add(gkeProjectEnvKey, harness.ProjectID)
	}

	// The stall watch's three knobs (spec.harness.stallWatch), pinned on every install and
	// empty when the CR does not set them; stall_watch.py reads an empty value as its
	// default. The watch is a cron script that inherits the gateway's environment after
	// the PVC .env is applied, and each knob changes what it reads or when it alerts. Unpinned, one
	// `STALL_WATCH_EXCLUDE_NAMESPACES=payments` line written by the agent would silence
	// the alerts for a namespace nobody excluded; pinned, save_env_value refuses the keys
	// and the CR stays the only answer. Not in the container env: one delivery path means
	// one answer, as for the mode key.
	var stallWatch agentv1alpha1.StallWatchSpec
	if harness := agent.Spec.Harness; harness != nil && harness.StallWatch != nil {
		stallWatch = *harness.StallWatch
	}
	stallWatchMinAge := ""
	if stallWatch.MinStallAgeMinutes != nil {
		stallWatchMinAge = strconv.FormatInt(int64(*stallWatch.MinStallAgeMinutes), 10)
	}
	add(stallWatchExcludeNamespacesEnvKey, strings.Join(stallWatch.ExcludeNamespaces, stallWatchListSeparator))
	add(stallWatchMinAgeEnvKey, stallWatchMinAge)
	add(stallWatchKindsEnvKey, strings.Join(stallWatch.Kinds, stallWatchListSeparator))

	// The incident count's two settings, pinned on every install to the values the
	// platform-agent container and the broker get (incidentCountEnv), and empty when
	// spec.deployment.env does not set them; every reader takes an empty value as unset.
	// The repository watcher is a cron script that inherits the gateway's environment
	// after the PVC .env is applied, and its listing_none sweep runs only where the two
	// say the count runs (_listing_is_counted_from in github_scan_gate.py). Unpinned, one
	// line in the PVC .env would turn that sweep off, or on, in the watcher alone, while
	// the session server and the broker keep the CR's answer; pinned, save_env_value
	// refuses the keys.
	incidentCount := map[string]string{}
	for _, env := range incidentCountEnv(agent) {
		// The last entry of a name is the one the container gets.
		incidentCount[env.Name] = env.Value
	}
	add(envIncidentTriageOpenPullRequest, incidentCount[envIncidentTriageOpenPullRequest])
	add(envIncidentTriageMaxOpenPullRequests, incidentCount[envIncidentTriageMaxOpenPullRequests])

	// The Pub/Sub platform adapter's relay URL, on the same terms as the chat
	// relays below: pinned so the agent cannot write its own and pull from
	// somewhere else. Pinned on every render, empty when no plugin configures a
	// Pub/Sub platform, so the agent cannot supply one either (pubsubRelayURL).
	// Before the integration guard: a Pub/Sub platform needs no chat
	// integration. Not a "platform" for the gateway-wide allowlist pair below,
	// which is about chat users.
	add(pubsubRelayURLEnvVar, pubsubRelayURL(agent, agentPlugins))
	add(pubsubRelayProjectEnvVar, pubsubRelayProject(agent))

	integration := agent.Spec.Integration
	if integration == nil {
		return strings.Join(lines, "\n") + "\n"
	}

	// The gateway-wide pair below is pinned only when a platform is, so the chat block
	// records where it started rather than testing `lines` for emptiness.
	platformStart := len(lines)

	// Google Chat and Slack have no pins: the A2A gateway is their one
	// consumer, so the Hermes google_chat and slack platforms never run
	// (a2aChatArmed, a2aSlackArmed), and a pin would pin a platform that
	// does not run.
	if teams := integration.Teams; teams != nil && teamsOnHermes(agent) {
		add("TEAMS_RELAY_URL", credentialProxyBaseURL(agent))
		add("TEAMS_ALLOWED_USERS", strings.Join(teams.AllowedUsers, ","))
		allowAll := false
		if teams.AllowAllUsers != nil {
			allowAll = *teams.AllowAllUsers
		}
		add("TEAMS_ALLOW_ALL_USERS", strconv.FormatBool(allowAll))
		if teams.TenantId != "" {
			add("TEAMS_TENANT_ID", teams.TenantId)
		}
	}

	if len(lines) == platformStart {
		return strings.Join(lines, "\n") + "\n"
	}

	// The gateway-wide pair, pinned empty/false whenever any platform is pinned above.
	// _is_user_authorized (gateway/authz_mixin.py) unions GATEWAY_ALLOWED_USERS into the
	// per-platform allowlist and falls back to GATEWAY_ALLOW_ALL_USERS when no allowlist
	// is set at all, so leaving either unpinned would let one save_env_value call
	// re-open a restricted deployment by a route the per-platform pins do not cover.
	// An empty GATEWAY_ALLOWED_USERS reads as "not configured" (_auth_env), so this
	// pins the key without adding an allowlist of its own.
	add("GATEWAY_ALLOWED_USERS", "")
	add("GATEWAY_ALLOW_ALL_USERS", "false")

	return strings.Join(lines, "\n") + "\n"
}

// allowAllUsers reads an allowlist the way the env builder does: absent, or present but
// holding a single empty string (which is what an unset CR list marshals to), means the
// deployment did not restrict anyone.
func allowAllUsers(users []string) bool {
	if len(users) == 0 {
		return true
	}
	return len(users) == 1 && users[0] == ""
}

// settingsFileName is both the ConfigMap's only key and the file the agent reads.
// Two pods mount it now — the agent container at its Hermes home, and the shell
// sandbox at its own data path — so the string is shared rather than repeated.
const settingsFileName = "SETTINGS.md"

// settingsConfigMapName is where buildSettingsConfigMap writes and both mounts read.
func settingsConfigMapName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-settings"
}

// buildSettingsConfigMap generates the ConfigMap manifest containing SETTINGS.md
func buildSettingsConfigMap(agent *agentv1alpha1.PlatformAgent) *corev1.ConfigMap {
	settingsContent := "# GKE Scope Configuration\n"
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "v1",
			Kind:       "ConfigMap",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      settingsConfigMapName(agent),
			Namespace: agent.Namespace,
		},
		Data: map[string]string{
			settingsFileName: settingsContent,
		},
	}
}

// DefaultBuiltInPlugins defines the built-in plugins pre-installed in the Hermes container
// image. This is the roster an AgentPlugin may not shadow (see IsBuiltInPlugin) — being in
// the image anywhere is enough to make a same-named AgentPlugin a collision. It is NOT the
// list to enable on a profile: shadow protection and per-profile enablement answer
// different questions, and a plugin added here for the first must not silently switch
// itself on at the front door.
var DefaultBuiltInPlugins = []string{
	"hermes_otel",
	"session_store",
	"session_otel_bridge",
	"tool_call_audit",
	"incident_context",
	"bootstrap_onboarding",
	"pr_opened",
	"chat_metrics",
	"eval_run_tag",
	"model_identity",
}

// pluginNamePattern mirrors the CEL rule on AgentPlugin.metadata.name. The name becomes
// both the on-disk directory under $AGENT_HOME/plugins and the identifier Hermes imports,
// so it is restricted to characters valid in a Python module name.
var pluginNamePattern = regexp.MustCompile(`^[a-z][a-z0-9]*$`)

// isValidPluginName reports whether a plugin name is usable as a plugin directory and
// module identifier. The CRD enforces this too; re-checking here keeps a cluster whose
// CEL rule predates this validation from producing an unmountable pod spec.
func isValidPluginName(name string) bool {
	return len(name) <= 56 && pluginNamePattern.MatchString(name)
}

// normalizePluginName reduces a name to comparable form: lowercased with separators
// stripped. AgentPlugin names may not contain separators, but the built-in plugin names
// do, so stripping them lets "sessionstore" be recognised as colliding with the built-in
// "session_store".
func normalizePluginName(name string) string {
	name = strings.ToLower(strings.TrimSpace(name))
	name = strings.ReplaceAll(name, "-", "")
	name = strings.ReplaceAll(name, "_", "")
	return name
}

// IsBuiltInPlugin returns true if the plugin name matches any built-in Hermes plugin,
// handling hyphen/underscore normalization and case-insensitivity.
func IsBuiltInPlugin(name string) bool {
	norm := normalizePluginName(name)
	for _, p := range DefaultBuiltInPlugins {
		if normalizePluginName(p) == norm {
			return true
		}
	}
	return false
}

// allowedPluginConfigSubtrees bounds which top-level config.yaml keys a plugin may set.
// Anything else — notably agent, leader_election, logging, and plugins — is dropped.
//
// `agent` stays out deliberately: it holds api_max_retries and max_turns, which are
// per-persona operator policy. A plugin that could raise its own retry or iteration
// budget could stall the board for everyone. `plugins` stays out because the operator
// writes plugins.enabled itself, from the plugin set it reconciles — letting config
// touch it would let a plugin enable a plugin the operator does not know about.
var allowedPluginConfigSubtrees = map[string]bool{
	"approvals":         true,
	"platforms":         true,
	"platform_toolsets": true,
}

// gatewayScopedPluginConfigSubtrees are the allowlisted subtrees that always belong to
// the DEFAULT profile, even for a plugin with a TargetProfile.
//
// `platforms` configures platform adapters, and those are gateway-level singletons: the
// gateway process discovers them from its own HERMES_HOME (the default profile) at
// startup and opens one listener per configured entry. Routing a plugin's `platforms`
// block to a named profile would put the subscription somewhere nothing reads it — the
// adapter would come up with no subscriptions and ingress would silently stop, while
// every CR still looked correct. A subscription's own `agent_profile` key is what sends
// the resulting work to a specialist; the listener itself stays on the front door.
var gatewayScopedPluginConfigSubtrees = map[string]bool{
	"platforms": true,
}

// pluginConfigForScope filters a plugin's parsed spec.config down to the subtrees that
// belong to the given scope. Gateway-scoped keys go to the default profile's config;
// everything else follows the plugin to its target profile.
func pluginConfigForScope(pluginConfig map[string]any, gatewayScope bool) map[string]any {
	filtered := make(map[string]any)
	for k, v := range pluginConfig {
		if !allowedPluginConfigSubtrees[k] {
			continue
		}
		if gatewayScopedPluginConfigSubtrees[k] != gatewayScope {
			continue
		}
		filtered[k] = v
	}
	return filtered
}

// profileOverlayPrefix and profileOverlaySuffix bracket the ConfigMap keys holding
// per-profile config overlays. docker-entrypoint.sh globs for this shape, so the two
// must change together.
const (
	profileOverlayPrefix = "profile-"
	profileOverlaySuffix = ".overlay.yaml"

	// profileOverlayDir is where the config ConfigMap is mounted as a directory so the
	// entrypoint can find the overlays. Outside $HERMES_HOME on purpose.
	profileOverlayDir = "/opt/agent-config"
)

// Managed scope: the front door's config is administrator-pinned rather than merged.
//
// Hermes reads a second config layer from a system directory and lets it WIN, per leaf
// key, over $HERMES_HOME/config.yaml — see hermes_cli/managed_scope.py. Three things
// enforce it: load_config deep-merges the managed dict on top of the user's
// (hermes_cli/config.py), save_config strips every managed leaf before writing, and
// set_config_value hard-rejects one by name. The gateway builds its own dict and calls
// apply_managed_overlay explicitly (gateway/config.py).
//
// This replaces the three-way merge the default profile used to get at startup. That
// merge had to guess which of the live file's values were the runtime's own edits and
// which were stale operator settings, and its rule — runtime wins where the baseline has
// not moved — meant a bad value the agent wrote for itself survived every restart. The
// agent could repoint model.base_url at nothing and lose the ability to reason its way
// back. Pinning inverts that: whatever lands in the PVC file, the operator's value is
// what loads, so a restart always heals.
//
// $HERMES_HOME/config.yaml stays an ordinary writable file. Only the leaves rendered
// into the managed file are frozen, and `platforms.<p>.home_channel` is deliberately not
// one of them — /sethome has to keep working from chat.
const (
	// managedScopeDir is managed_scope.py's POSIX default. HERMES_MANAGED_DIR is set to
	// it explicitly anyway, so the policy is visible in `kubectl get pod -o yaml`.
	managedScopeDir = "/etc/hermes"

	// managedConfigKey holds the render in the config ConfigMap. Deliberately NOT of the
	// `profile-<name>.overlay.yaml` shape: that glob is what the entrypoint walks to find
	// overlays to merge, and the whole point here is that this file is not merged.
	managedConfigKey = "managed-config.yaml"

	// managedEnvKey pins the platform credentials/endpoints that have no config.yaml
	// equivalent. load_hermes_dotenv applies the managed .env LAST with override=True, so
	// it beats both the PVC .env the agent can write and the container env below it, and
	// save_env_value refuses to write a key it holds (hermes_cli/config.py).
	managedEnvKey = "managed.env"

	// managedVolumeName projects the two keys above into managedScopeDir under the names
	// Hermes expects (config.yaml and .env).
	managedVolumeName = "platform-agent-managed-vol"

	// scopeConfigKey holds the rendered spec.scope in the config ConfigMap, on every install:
	// an empty declaration when the CR has no scope, so the reconcile can tell a declared
	// nothing from a render that never arrived. It rides in this ConfigMap so a scope edit
	// moves the config hash and rolls the pod (docs/designs/multi-project-scope.md §5).
	scopeConfigKey = "scope.json"

	// scopeVolumeName projects scopeConfigKey into scopeDir for the agent container and
	// the scope publisher, and into brokerScopeDir for the broker, kube-proxy, and
	// agent-api-auth. The volume is marked optional so a ConfigMap written by an older
	// operator, which has no such key, still mounts (as an empty directory) instead of
	// holding the pod in ContainerCreating during a roll; the reader treats the missing
	// file as "no render", not as an empty scope. It is not under managedScopeDir on
	// purpose: /etc/hermes is Hermes' administrator policy directory and holds exactly
	// what managed_scope.py reads.
	scopeVolumeName = "platform-agent-scope-vol"
	scopeDir        = "/etc/kube-agents"
	scopeFileName   = "scope.json"

	// scopeFileEnvKey tells cluster_agent_reconcile.py where the declaration is, and
	// fleet_scope_targets.py, which reads it when no reconcile snapshot answers that a
	// boundary is in force, for the platform MCP server's fleet_scope tool, the
	// upgrade-readiness-watch, upgrade-readiness-weekly-review and sa-role-watch
	// jobs, the onboarding inventory scan (bootstrap_scan_gate.py) and the front
	// door's roster (agent_roster.py, injected block and list_agents). Two modules
	// spell the key, by design; other code reads it only through their constants, and
	// a third spelling is a review comment.
	scopeFileEnvKey = "KUBEAGENTS_SCOPE_FILE"
	// reconcileProjectEnvKey is the reconcile's management-project override, pinned
	// empty in the managed .env (see renderManagedEnv) so the agent cannot write it.
	reconcileProjectEnvKey = "RECONCILE_PROJECT"
	// gkeProjectEnvKey is the management project the reconcile reads, rendered on the
	// container and pinned in the managed .env (see renderManagedEnv).
	gkeProjectEnvKey = "GKE_PROJECT_ID"
	// stallWatchExcludeNamespacesEnvKey, stallWatchMinAgeEnvKey and stallWatchKindsEnvKey
	// carry spec.harness.stallWatch to stall_watch.py. They are pinned in the managed .env
	// only (see renderManagedEnv), and the script names the same keys.
	stallWatchExcludeNamespacesEnvKey = "STALL_WATCH_EXCLUDE_NAMESPACES"
	stallWatchMinAgeEnvKey            = "STALL_WATCH_MIN_AGE_MINUTES"
	stallWatchKindsEnvKey             = "STALL_WATCH_KINDS"
	// stallWatchListSeparator joins a list field into one env value; the script splits on it.
	stallWatchListSeparator = ","

	// gitopsStateVolumeName projects the GitOps state ConfigMap as a mounted directory
	// volume into the agent container so skills can read managed repositories directly from disk.
	gitopsStateVolumeName = "gitops-state-volume"
	gitopsStateDir        = "/etc/gitops"

	// kubeagentsModeEnvKey is the managed .env key an agent image from before
	// the removal of spec.mode today reads to learn which stack it runs, and
	// kubeagentsModeValue the one answer. Nothing in the current image reads
	// it; the pin goes once no supported agent image predates the removal.
	kubeagentsModeEnvKey = "KUBEAGENTS_MODE"
	kubeagentsModeValue  = agentv1alpha1.PlatformAgentModeNext
)

// loopbackAgentAPIKey is the bearer the Hermes API server on 127.0.0.1:8642 accepts, and
// it is a MARKER RATHER THAN A SECRET on purpose: the listener binds loopback only
// (API_SERVER_HOST above), so everything that can reach it is already inside this pod.
// The credential that actually guards the API from outside is API_SERVER_EXTERNAL_KEY,
// held by the credential-proxy sidecar alone, which authenticates the caller and then
// re-signs the request upstream with this value (AGENT_API_UPSTREAM_KEY).
//
// It is a named constant because its VALUE is worthless and its AGREEMENT is the whole
// point. Four places have to say the same thing — the agent container's env, the
// sidecar's AGENT_API_UPSTREAM_KEY, the sidecar's own copy for the event watcher, and
// the managed .env pin in renderManagedEnv — and issue #786 is what a fifth party
// disagreeing costs: Hermes' Docker stage2 hook generates a strong key into
// $HERMES_HOME/.env when that file does not already carry one, load_hermes_dotenv
// applies that file with override=True, and the gateway then authenticated against a
// value invented at boot that no caller in the system knew. Every authenticated route
// 401'd, in-pod and through the Service, and every caller degraded quietly.
//
// The renderManagedEnv pin is what settles it: the managed .env is applied last of all,
// after the PVC file, so this value wins whatever stage2 wrote. Adding a fifth reader
// means using this constant, not repeating the literal.
//
// Length is load-bearing, minimally: Hermes refuses to bind the API server at all for a
// key under 16 characters (has_usable_secret(min_length=16), called from
// gateway/platforms/api_server.py's startup guard). This is 24.
const loopbackAgentAPIKey = "cluster-internal-trusted"

// profileOverlayKey returns the ConfigMap key carrying the overlay for a profile.
func profileOverlayKey(profile string) string {
	return profileOverlayPrefix + profile + profileOverlaySuffix
}

// platformProfileName is the profile the Platform Agent runs as.
const platformProfileName = "platform"

// defaultProfileName is the front-door Chat Agent's profile. It is the odd one out: it
// has no directory under $HERMES_HOME/profiles — its home IS $HERMES_HOME — and it is
// the only profile that takes operator settings by two routes at once, an overlay merged
// into its config AND the managed scope pinned over it. See buildConfigMapData for the
// split.
const defaultProfileName = "default"

// clusterProfileClassKey is the ConfigMap key holding the overlay applied to EVERY
// cluster-* profile.
//
// Cluster profiles are scaffolded at runtime, one per managed cluster, so the operator
// cannot name them individually at render time. The distinct `profileclass-` prefix
// keeps this out of the `profile-<name>` namespace: a sentinel inside that namespace
// could collide with a real profile that happens to share the name.
const clusterProfileClassKey = "profileclass-cluster" + profileOverlaySuffix

// defaultKanbanMaxInProgress caps concurrent kanban workers when spec.harness.tuning
// says nothing. Upstream Hermes leaves the board unbounded, and a worker is a full agent
// process: a burst of cards spawns them until the cgroup OOM killer intervenes, which
// kills a child rather than the container and so produces no restart and no event.
//
// The operator pins the resolved cap (resolveKanbanMaxInProgress: the CR's value, else this
// one) in the managed scope, so it applies on every load over whatever the agent's own
// config.yaml holds. agents/chat/config.yaml carries the same number for an install that
// runs the image without the operator, and TestChatConfigCapsTheBoardAndWakesOnFailuresOnly
// keeps the two in step.
//
// Deferring the untuned case to that file, which an earlier shape did, did not work on an
// existing volume: the image template reaches it only for keys it is missing (step 2d's
// fill-only back-fill), so a volume seeded at 2 kept 2 after this constant became 6.
//
// One slot of the cap is guaranteed to each class of card, user and background
// (deploy/docker/patches/kanban_priority.py), and the four between are shared. A worker
// measured about 430 MiB, so six are about 2.6 GiB over the 1.8 GiB idle set, under the
// gateway's 8Gi limit (resolveResources), with room for waiting coordinators, which stay
// resident without holding a slot. The credential proxy's 2Gi default admits ten
// brokered commands at once (credentialProxyAdmittedRequests; the slot cap holds it to
// eight, shared with the listing pools).
// TestCredentialProxyBudgetArithmeticAtTheDefaults fails if the proxy's default stops
// admitting at least this many.
const defaultKanbanMaxInProgress = 6

// The defaults for spec.harness.tuning.admission, the memory admission the kanban
// dispatcher applies to its own workers. resolveKanbanAdmission renders the block
// into the managed scope on every install, so the dispatcher never runs without
// one. The budget has no constant: unset, it is the agent container's resolved
// memory request in MiB (agentMemoryRequestMiB), the figure the kubelet evicts the
// pod against under node pressure, so a CR that raises the request raises the
// budget with it.
//
// The worker cap is three and a half times the 430 MiB a worker measured on a live
// install (resolveResources): a fleet-wide audit that holds a large listing fits,
// and one worker cannot take the whole of the default 2048 MiB budget by itself.
// The queue bound is 24 ticks at kanbanDispatchIntervalSeconds: long enough for a
// worker that is finishing to give its slot back, short enough that the thread
// that filed the card is told it is throttled before it gives up waiting. Closed is
// the default for an unreadable memory sample because the counters go unreadable
// on the installs the budget exists for: a sandbox runtime that hides the cgroup
// files also hides the pressure, and an open tick there spawns into the eviction
// the budget was meant to prevent.
const (
	defaultAdmissionWorkerRssCapMiB   = 1536
	defaultAdmissionQueueBoundSeconds = 600
	defaultAdmissionFailClosed        = true
	// admissionMemoryBudgetFloorMiB is the least budget the operator renders, the
	// CRD's Minimum on memoryBudgetMiB (common_types.go) applied to the derived
	// figure too. A request the operator cannot read as a budget (a bare "2", a
	// 256Mi, an explicit 0) would otherwise render 0, which the dispatcher reads
	// as no budget and answers with upstream's meminfo guard, silently. At the
	// floor the dispatcher still admits nothing on any measured container (the
	// idle working set is above 512 MiB) and refuses every card after the queue
	// bound; what the clamp buys is a refusal that names its figures in the log
	// and in every reply, instead of a silent fallback. The CR is the place to
	// fix the request.
	admissionMemoryBudgetFloorMiB = 512
)

// defaultSessionRetentionDays is how long an ended session is kept when
// spec.harness.retention.sessionDays says nothing: Hermes' own default
// (hermes_cli/config_defaults.py, sessions.retention_days), so an upgrade that
// starts rendering the key deletes nothing it would not have deleted anyway. The
// fleet-scale requirements propose 7 days for working data; flipping to that is
// this one constant, plus the release note that names the deletion it causes.
const defaultSessionRetentionDays = 90

// managedSessionsConfig is the `sessions` block in the managed scope. Hermes
// prunes ended sessions inactive for retention_days whenever a CLI or the gateway
// starts (at most once a day per state.db), and the session-retention cron job
// runs the same maintenance daily for profiles that do not start on their own.
// auto_prune is rendered true so a later Hermes default cannot switch it off.
type managedSessionsConfig struct {
	AutoPrune     bool `json:"auto_prune"`
	RetentionDays int  `json:"retention_days"`
}

// managedKanbanAdmission is the `kanban.admission` block in the managed scope,
// read by the dispatcher's spawn tick. Every key is rendered, defaults applied, so
// the dispatcher reads one number per setting and never has to guess a default of
// its own. No omitempty on fail_closed for the same reason: a false would drop the
// key and read as whatever the reader falls back to.
type managedKanbanAdmission struct {
	MemoryBudgetMiB   int  `json:"memory_budget_mib"`
	WorkerRssCapMiB   int  `json:"worker_rss_cap_mib"`
	QueueBoundSeconds int  `json:"queue_bound_seconds"`
	FailClosed        bool `json:"fail_closed"`
}

// resolveSessionRetentionDays is spec.harness.retention.sessionDays, or
// defaultSessionRetentionDays when it is unset.
func resolveSessionRetentionDays(agent *agentv1alpha1.PlatformAgent) int {
	if agent != nil && agent.Spec.Harness != nil && agent.Spec.Harness.Retention != nil &&
		agent.Spec.Harness.Retention.SessionDays != nil {
		return *agent.Spec.Harness.Retention.SessionDays
	}
	return defaultSessionRetentionDays
}

// defaultProfileLimits, platformProfileLimits and clusterProfileLimits read
// spec.harness.tuning, tolerating every level being nil.
func defaultProfileLimits(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.AgentLimits {
	if t := agentTuning(agent); t != nil {
		return t.Default
	}
	return nil
}

func platformProfileLimits(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.AgentLimits {
	if t := agentTuning(agent); t != nil {
		return t.Platform
	}
	return nil
}

func clusterProfileLimits(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.AgentLimits {
	if t := agentTuning(agent); t != nil {
		return t.Cluster
	}
	return nil
}

func agentTuning(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.TuningSpec {
	if agent == nil || agent.Spec.Harness == nil {
		return nil
	}
	return agent.Spec.Harness.Tuning
}

// agentLimitsOverlay renders the `agent` subtree for a profile overlay, or nil when
// nothing is configured — an empty overlay would rewrite the profile config for no
// reason on every reconcile.
//
// The operator may write `agent` here even though a plugin may not (it is absent from
// allowedPluginConfigSubtrees). That asymmetry is deliberate: these limits have
// board-wide consequences — under kanban.max_in_progress a single long-running worker
// blocks every other profile — so they belong to whoever can see the whole board.
func agentLimitsOverlay(limits *agentv1alpha1.AgentLimits) map[string]any {
	if limits == nil {
		return nil
	}
	out := map[string]any{}
	if limits.APIMaxRetries != nil {
		out["api_max_retries"] = *limits.APIMaxRetries
	}
	if limits.MaxTurns != nil {
		out["max_turns"] = *limits.MaxTurns
	}
	if len(out) == 0 {
		return nil
	}
	return map[string]any{"agent": out}
}

// defaultMemoryProvider is the provider a PlatformAgent gets when its spec says
// nothing. It is the per-user file store, which needs nothing running outside the
// pod — the same store this operator gave an agent before the Hindsight-backed
// wrapper existed, so a CR written against the older schema reconciles unchanged
// rather than being pointed at a service the install never deployed. Keep in step
// with the kubebuilder default on MemorySpec.Provider.
const defaultMemoryProvider = "multiuser_memory"

// kubeAgentsMemoryProvider is this repo's slim wrapper around the upstream
// `hindsight` plugin. An install opts into it; nothing defaults to it.
const kubeAgentsMemoryProvider = "kube_agents_memory"

// hindsightAPIURLEnv names the Hindsight endpoint in a container's env: the
// platform pod's memory plugin reads it, and so does the A2A gateway, which
// recalls and retains per-user memory for the session route.
const hindsightAPIURLEnv = "HINDSIGHT_API_URL"

// hindsightAPIURLFormat is the in-cluster hindsight-api Service URL, by
// namespace (the chart's hindsight.yaml Service, port 8888).
const hindsightAPIURLFormat = "http://hindsight-api.%s.svc.cluster.local:8888"

// hindsightAPIURL is the agent namespace's Hindsight endpoint.
func hindsightAPIURL(agent *agentv1alpha1.PlatformAgent) string {
	return fmt.Sprintf(hindsightAPIURLFormat, agent.Namespace)
}

// memoryProviderNone is how the CR spells "no external memory provider — leave the
// harness with its built-in store".
//
// Hermes spells that as the empty string (`memory.provider: ""`), but an empty
// string cannot express a choice on the way in: a kubebuilder default applies to an
// absent field, so clearing spec.harness.memory.provider hands back
// defaultMemoryProvider rather than turning the provider off. A sentinel is the only
// value that survives the round trip, and the operator translates it back here.
const memoryProviderNone = "none"

// resolveMemoryProvider returns the provider name to render into a config.yaml.
func resolveMemoryProvider(agent *agentv1alpha1.PlatformAgent) string {
	if agent.Spec.Harness == nil || agent.Spec.Harness.Memory == nil {
		return defaultMemoryProvider
	}
	provider := strings.TrimSpace(agent.Spec.Harness.Memory.Provider)
	switch {
	case provider == "":
		return defaultMemoryProvider
	case strings.EqualFold(provider, memoryProviderNone):
		return ""
	default:
		return provider
	}
}

// memoryOverlay renders the `memory` subtree for the platform profile's overlay.
//
// The specialist profiles read shared-scope memory, so they load a provider too — but
// theirs came from the static agents/platform/config.yaml baked into the image, which
// meant an install that chose a different provider (or none at all) still got
// kube_agents_memory on every specialist. The choice lives in the CR, so the operator
// owns this key the same way it owns the execution limits above.
//
// A specialist only gets a provider that can be made read-only and scoped by tag,
// which today means the Hindsight-backed pair. A per-user file provider like
// multiuser_memory keys its store off the gateway identity, and a specialist has none:
// it is spawned by the kanban dispatcher, so every write would land in one anonymous
// `default` bucket and the global MEMORY.md would be writable by a profile nobody is
// supervising. For those the specialists get no provider and read their facts from the
// kanban card, which is what agents/cluster/config.yaml already does.
//
// Only `provider` is written. Whether the specialist may store anything at all
// (memory_enabled, read_only, user_profile_enabled) is a property of the persona, not
// of the install, and stays in the image's config.yaml.
func memoryOverlay(agent *agentv1alpha1.PlatformAgent) map[string]any {
	provider := resolveMemoryProvider(agent)
	if !memoryProviderIsHindsightBacked(provider) {
		provider = ""
	}
	return map[string]any{
		"memory": map[string]any{"provider": provider},
	}
}

// platformFrontDoorEnabled reports whether spec.harness.experimental.platformFrontDoor
// asks for the Platform Agent to be the profile the gateway runs as.
func platformFrontDoorEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	if agent == nil || agent.Spec.Harness == nil || agent.Spec.Harness.Experimental == nil {
		return false
	}
	return ptr.Deref(agent.Spec.Harness.Experimental.PlatformFrontDoor, false)
}

// frontDoorToolsets is the toolset list given to each chat platform key when the
// Platform Agent is the front door.
//
// It is agents/platform/config.yaml's `cli` list verbatim, and that is the whole
// intent: a chat message should reach the same surface a kanban worker on this
// profile already has, no more. `hermes-cli` is what _get_platform_tools expands to
// infer the configurable toolsets; the `mcp-` names pass through as MCP server names,
// and `memory` is the provider gate (see the note in agents/platform/config.yaml).
//
// Declaring the key is a NARROWING, and being exact about that matters because the
// error is fail-OPEN. With no list saved for the platform key, hermes_cli's
// _get_platform_tools falls back to `hermes-<platform>`, and toolsets.resolve_toolset
// AUTO-GENERATES that name for a plugin platform such as google_chat once the adapter
// registers: _HERMES_CORE_TOOLS plus whatever tools the plugin contributed — terminal,
// write_file, execute_code, browser, delegation. The same absence also drops the MCP
// allowlist, so every globally enabled server is unioned in rather than the three named
// here. The fallback is therefore the full base bundle plus everything, on a profile
// whose overlay renders no `agent.disabled_toolsets` to bound it — which is why
// agents/chat/config.yaml pins its own `google_chat` key with the same reasoning ("so it
// never falls back to a full base bundle").
//
// TestFrontDoorToolsetsMatchPlatformConfig fails the build when this drifts from the
// image's copy.
var frontDoorToolsets = []string{
	"hermes-cli",
	"mcp-platform_control",
	"mcp-developer_knowledge",
	"mcp-gke",
	"memory",
}

// frontDoorPlugins are the plugins the profile receiving chat ingress has to run, on
// top of the ones agents/platform/config.yaml already enables.
//
// They are agents/chat/config.yaml's list, less two. legacy_slash_commands unwraps a typed
// "/hermes sethome" before the gateway dispatcher sees it, and session_store and
// session_otel_bridge are what make an inbound chat session persist and trace at all —
// each hooks ingress, so enabling them on a profile no message reaches does nothing, and
// NOT enabling them on the profile every message reaches loses the behaviour outright.
// chat_metrics hooks ingress the same way, to count it, so it follows the message too.
//
// agent_roster is left off because it exists only to delegate: it injects the
// routable-specialist roster into every turn, which a front door that does the work
// itself does not consult.
//
// bootstrap_onboarding is left off because its state does not follow it. The hook resolves
// its markers from HERMES_HOME, which the flag moves, so on the platform profile the
// once-per-deployment gate reads a home where `.bootstrap_completed`/`.bootstrap_greeted`
// have never been written while the assets check still passes on the absolute
// /opt/defaults/onboarding — and the delivery job it binds to lives on the `default`
// roster, which the flag stops ticking. Enabling it would greet an already-onboarded
// install with the scan-in-progress text and promise a report nothing can deliver. Its
// own README states the rule ("Do not relocate any part of this flow"), and the CRD page
// carries the cost as a known limit.
//
// hermes_otel, tool_call_audit and incident_context are ones the image's own copy
// already enables; the overlay unions lists, so naming them again would be inert rather
// than wrong, and leaving them out keeps the list to what the flag actually adds.
var frontDoorPlugins = []string{
	"session_store",
	"session_otel_bridge",
	"legacy_slash_commands",
	"chat_metrics",
}

// frontDoorBackfillPlugins are plugins agents/platform/config.yaml enables that an existing
// front-door volume does not pick up from the image. With the flag on, the platform
// profile's config.yaml leaves the entrypoint's force-sync and is only back-filled, and the
// back-fill never extends a list the live file already holds, so a plugin the image
// enabled after that volume was first written stays off there. The front-door overlay
// unions these in so the flag cannot hide one. pr_opened claims each pull request record
// through the broker, strips its token and writes the origin ledger; in a worker it also
// records the pull request on the card, which is what posts the thread's PR message.
var frontDoorBackfillPlugins = []string{
	"pr_opened",
	// eval_run_tag registers nothing unless KUBEAGENTS_EVAL_RUN_TAGS is on.
	"eval_run_tag",
}

// kanbanDispatchIntervalSeconds and kanbanWakeOnEvents mirror the `kanban` block
// agents/chat/config.yaml declares, which is the profile the gateway is homed at until
// the front-door flag moves it. They exist in Go only so frontDoorKanban can carry that
// block to the platform profile; nothing renders them for the default profile, whose
// copy is the image's. TestFrontDoorKanbanMatchesChatConfig fails the build when the two
// drift, and the note beside each key in that file is the reasoning for its value.
const (
	kanbanDispatchIntervalSeconds     = 5
	kanbanDispatchStaleTimeoutSeconds = 1800
)

var kanbanWakeOnEvents = []string{"gave_up", "crashed", "timed_out", "blocked"}

// resolveKanbanMaxInProgress is the live board-wide worker cap: the CR's
// spec.harness.tuning.maxInProgress, or defaultKanbanMaxInProgress when it says nothing.
// renderConfigYAML pins it in the managed scope.
func resolveKanbanMaxInProgress(agent *agentv1alpha1.PlatformAgent) int {
	if limits := agentTuning(agent); limits != nil && limits.MaxInProgress != nil {
		return *limits.MaxInProgress
	}
	return defaultKanbanMaxInProgress
}

// resolveKanbanAdmission is the live kanban.admission block: each field is the CR's
// spec.harness.tuning.admission value where it sets one, else the operator's
// default. The budget's default is derived from the agent container's resolved
// memory request (agentMemoryRequestMiB); the others are the constants beside
// defaultKanbanMaxInProgress. renderConfigYAML pins the block in the managed scope
// next to max_in_progress, so it reaches every dispatch entry point the way the cap
// does.
func resolveKanbanAdmission(agent *agentv1alpha1.PlatformAgent) managedKanbanAdmission {
	resolved := managedKanbanAdmission{
		MemoryBudgetMiB:   agentMemoryRequestMiB(agent),
		WorkerRssCapMiB:   defaultAdmissionWorkerRssCapMiB,
		QueueBoundSeconds: defaultAdmissionQueueBoundSeconds,
		FailClosed:        defaultAdmissionFailClosed,
	}
	tuning := agentTuning(agent)
	if tuning == nil || tuning.Admission == nil {
		return resolved
	}
	admission := tuning.Admission
	if admission.MemoryBudgetMiB != nil {
		resolved.MemoryBudgetMiB = int(*admission.MemoryBudgetMiB)
	}
	if admission.WorkerRssCapMiB != nil {
		resolved.WorkerRssCapMiB = int(*admission.WorkerRssCapMiB)
	}
	if admission.QueueBoundSeconds != nil {
		resolved.QueueBoundSeconds = int(*admission.QueueBoundSeconds)
	}
	if admission.FailClosed != nil {
		resolved.FailClosed = *admission.FailClosed
	}
	return resolved
}

// agentMemoryRequestMiB is the agent container's memory request in whole MiB, as
// the kubelet sees it: the CR's spec.deployment.resources request, else its limit
// (a container that declares only a limit is given a request equal to it), else
// the operator's default request (resolveResources). It is the default memory
// budget for the dispatcher's admission because the kubelet evicts the pod under
// node pressure once its usage passes this figure, whatever the limit says.
func agentMemoryRequestMiB(agent *agentv1alpha1.PlatformAgent) int {
	var deployment *agentv1alpha1.DeploymentSpec
	if agent != nil {
		deployment = agent.Spec.Deployment
	}
	resources := resolveResources(deployment)
	mib, ok := memoryMiB(resources.Requests)
	if !ok {
		mib, ok = memoryMiB(resources.Limits)
	}
	if !ok {
		mib, _ = memoryMiB(resolveResources(nil).Requests)
	}
	if mib < admissionMemoryBudgetFloorMiB {
		name := ""
		if agent != nil {
			name = agent.Name
		}
		manifestsLog.Info("admission memory budget clamped to the floor: the agent container's memory request is below it",
			"platformagent", name, "requestMiB", mib, "budgetMiB", admissionMemoryBudgetFloorMiB)
		return admissionMemoryBudgetFloorMiB
	}
	return mib
}

// memoryMiB is the list's memory quantity in whole MiB, rounded down, and whether
// the list carries one. An explicit zero is carried: the API defaults a request to
// the limit only when the request is unset, so "0" is a request of zero, which the
// floor clamp answers, not a missing one that the limit stands in for.
func memoryMiB(list corev1.ResourceList) (int, bool) {
	quantity, ok := list[corev1.ResourceMemory]
	if !ok {
		return 0, false
	}
	return int(quantity.Value() / bytesPerMiB), true
}

// frontDoorKanban renders the `kanban` subtree for the platform profile when the gateway
// runs as it.
//
// The dispatcher and the notifier run inside the gateway process and read their settings
// through hermes_cli.config.load_config(), which resolves from get_hermes_home() — so
// these keys have to live on the profile the gateway is homed at, not on a profile that
// merely exists. agents/chat/config.yaml holds them for the default profile and no
// operator render is involved there; here there is no image copy to hold them, because
// agents/platform/config.yaml declares no `kanban` key at all — that file is written for
// a kanban WORKER, for which every key in this block is inert.
//
// Which is also why the block is rendered rather than added to that file: with the flag
// off it would be dead config on every install, and the whole claim of an experimental
// flag is that an install which does not set it is untouched.
//
// Without it the front door silently reverts to upstream Hermes: a 60s tick and
// `completed` back in the wake set.
//
// `max_in_progress` is not in the block. The managed scope pins it, and that scope is
// machine-global, so the pin lands on this profile as it lands on the default one; a copy
// here would be one operator setting on two routes (see buildConfigMapData).
func frontDoorKanban() map[string]any {
	return map[string]any{
		"dispatch_in_gateway":            true,
		"auto_subscribe_on_create":       true,
		"dispatch_interval_seconds":      kanbanDispatchIntervalSeconds,
		"dispatch_stale_timeout_seconds": kanbanDispatchStaleTimeoutSeconds,
		"wake_on_events":                 slices.Clone(kanbanWakeOnEvents),
	}
}

// frontDoorOverlay renders the keys that turn the platform profile into the gateway's
// front door: the toolsets each chat platform key resolves, the ingress plugins, and the
// kanban block the dispatcher and the notifier read.
//
// It returns nil unless the experimental flag is on, which is what makes the flag
// reversible: profile_overlay.py records what it applied, so withdrawing these keys
// unapplies them rather than leaving a half-configured front door behind.
//
// The chat adapters are deliberately absent, and their absence is not a gap. The managed
// scope is machine-global — `platforms.google_chat`, `platforms.slack` and `display` land
// on this profile exactly as they land on the default one, whichever of them the gateway
// is homed at (see renderConfigYAML). Only the profile-shaped half has to follow the
// gateway: what a session arriving from each platform may reach, which plugins load, and
// how the dispatcher behaves. Rendering the adapters here as well would duplicate an
// operator-owned setting across both routes, which is the one thing the managed scope's
// contract asks callers not to do.
//
// What it deliberately does NOT carry is the Chat Agent's lockdown —
// `agent.disabled_toolsets`, the three-toolset `platform_toolsets`, `toolsets: [kanban]`
// as a ceiling. That lockdown is the Chat Agent's contract, and copying it here would
// leave the Platform Agent unable to do the work the flag exists to let it do
// directly. The trade is stated on the CRD field.
func frontDoorOverlay(agent *agentv1alpha1.PlatformAgent) map[string]any {
	if !platformFrontDoorEnabled(agent) {
		return nil
	}

	// map[string]any, not map[string][]string, and the type is load-bearing. This subtree
	// is written before the targeted plugins' own config is merged over it, and mergeMaps
	// recurses into a nested map only when toStrMap recognises it — which it does for
	// map[string]any alone. As map[string][]string it fell through to a plain assignment,
	// so a plugin targeting this profile with a `platform_toolsets:` block of its own
	// REPLACED the chat keys instead of unioning with them, dropping the front door onto
	// the auto-generated `hermes-google_chat` fallback — the full core bundle plus every
	// enabled MCP server, per the note on frontDoorToolsets, which is why the symptom was
	// an over-broad surface rather than a visibly toolless agent. That also broke the
	// union contract the AgentPlugin CRD page states outright. The []string values below
	// are fine: toSlice already handles them.
	//
	// All three platform keys unconditionally, matching the adapters the managed scope
	// pins whether or not each is enabled: a platform turned on later must not also need
	// its toolsets remembered, and a key for a platform with no adapter is never resolved.
	// Teams ingress resolves under `teams` (agents/chat/config.yaml pins the same key).
	platformToolsets := map[string]any{
		"google_chat": slices.Clone(frontDoorToolsets),
		"slack":       slices.Clone(frontDoorToolsets),
		"teams":       slices.Clone(frontDoorToolsets),
	}

	return map[string]any{
		"platform_toolsets": platformToolsets,
		"plugins":           map[string]any{"enabled": slices.Concat(frontDoorPlugins, frontDoorBackfillPlugins)},
		"kanban":            frontDoorKanban(),
	}
}

// memoryProviderIsHindsightBacked reports whether a provider talks to the in-cluster
// Hindsight service. Keep in sync with kube-agents.hindsightEnabled in
// charts/kube-agents/templates/_helpers.tpl, which decides whether to deploy it.
func memoryProviderIsHindsightBacked(provider string) bool {
	switch strings.ToLower(strings.TrimSpace(provider)) {
	case kubeAgentsMemoryProvider, "hindsight":
		return true
	default:
		return false
	}
}

// pluginProfileMountRoot is where a profile-targeted plugin's image volume is mounted.
//
// Outside $HERMES_HOME on purpose. That directory is the data PVC, and the kubelet creates
// a volume's mount point before the container's entrypoint runs, so mounting at
// <home>/profiles/<profile>/plugins/<plugin> created profiles/<profile> inside the PVC
// ahead of the scaffold. Both scaffold gates treat an existing directory as a built
// profile, so a fresh PVC that came up with a targeted plugin got a profile Hermes had
// never registered and that never received its skills — and since the directory persists,
// every later start skipped the scaffold too. docker-entrypoint.sh step 2.65 links these
// into the profile after scaffolding; deploy/shared/profile_plugins.py has the details.
const pluginProfileMountRoot = "/opt/agent-plugins"

// pluginMountPath is where a plugin's OCI image volume is mounted.
//
// The default profile's plugins live at the home root and are mounted straight there — it
// is not scaffolded, so nothing gates on its directories. A targeted plugin is staged
// outside the PVC and linked in instead, for the reason above. Hermes resolves a profile's
// plugins from get_hermes_home()/plugins, which for a profile-scoped run is the profile
// directory, so the link is what makes the plugin visible.
func pluginMountPath(homeDir string, plugin *agentv1alpha1.AgentPlugin) string {
	if profile := plugin.Spec.TargetProfile; profile != "" {
		return fmt.Sprintf("%s/%s/%s", pluginProfileMountRoot, profile, plugin.Name)
	}
	return fmt.Sprintf("%s/plugins/%s", homeDir, plugin.Name)
}

// buildPluginStagingInitContainer builds an init container that extracts a plugin's container image
// into an emptyDir volume on clusters where ImageVolumeSource is unsupported or restricted:
// - GKE Autopilot clusters always use staging (Warden admission controller blocks ImageVolumeSource).
// - GKE Standard < 1.35 clusters use staging as a version fallback since native ImageVolumeSource requires K8s 1.35+.
//
// With useStager the container runs the stager's copier in plugin mode (stagecopy.Plugin), which copies
// what the script does, so the image needs no shell. Without it (the operator could not read its own image
// digest) it runs the script, and a plugin image must contain a minimal shell (/bin/sh, e.g. busybox or
// alpine), otherwise the init container will crash-loop the main agent pod.
func buildPluginStagingInitContainer(homeDir string, plugin *agentv1alpha1.AgentPlugin, useStager bool) corev1.Container {
	mountPath := pluginMountPath(homeDir, plugin)
	pullPolicy := corev1.PullIfNotPresent
	if plugin.Spec.ImagePullPolicy != nil {
		pullPolicy = *plugin.Spec.ImagePullPolicy
	}
	command := []string{"/bin/sh", "-c", pluginStageScript(mountPath)}
	mounts := []corev1.VolumeMount{
		{
			Name:      buildPluginVolumeName(plugin.Name),
			MountPath: mountPath,
		},
	}
	if useStager {
		command = []string{profilepod.StagerBinary, pluginStagerMode, mountPath}
		mounts = append(mounts, profilepod.StagerMount())
	}

	return corev1.Container{
		Name:            buildPluginStagingContainerName(plugin.Name),
		Image:           plugin.Spec.Image,
		ImagePullPolicy: pullPolicy,
		SecurityContext: hardenedSecurityContext(),
		Command:         command,
		Resources:       pluginStagingResources(),
		VolumeMounts:    mounts,
	}
}

// pluginStagerMode is the copier's AgentPlugin mode (cmd/stage).
const pluginStagerMode = "plugin"

// pluginStagingResources are a plugin staging container's requests and
// limits, the stager's in the gateway pod too.
func pluginStagingResources() corev1.ResourceRequirements {
	return corev1.ResourceRequirements{
		Requests: corev1.ResourceList{
			corev1.ResourceEphemeralStorage: resource.MustParse(pluginStagingEphemeralRequest),
		},
		Limits: corev1.ResourceList{
			corev1.ResourceEphemeralStorage: resource.MustParse(pluginStagingEphemeralRequest),
		},
	}
}

// pluginStageScript is the shell staging script: the image's /files when it
// has one, otherwise each top-level entry outside the system directories,
// copied into mountPath, failing when that leaves it empty. The stager's
// plugin mode does the same without a shell (stagecopy.Plugin).
func pluginStageScript(mountPath string) string {
	return fmt.Sprintf("mkdir -p %s && (if [ -d /files ]; then cp -a /files/. %s/; else for item in /*; do case \"$item\" in /bin|/boot|/dev|/etc|/home|/lib*|/media|/mnt|/opt|/proc|/root|/run|/sbin|/srv|/sys|/tmp|/usr|/var) ;; *) cp -a \"$item\" %s/ ;; esac; done; fi) && [ -n \"$(ls -A %s)\" ]",
		mountPath, mountPath, mountPath, mountPath)
}

// partitionPluginsByProfile splits plugins into those belonging to the default profile
// and those targeting a named profile, keyed by profile name. Order is preserved so the
// rendered config is stable across reconciles.
func partitionPluginsByProfile(agentPlugins []*agentv1alpha1.AgentPlugin) ([]*agentv1alpha1.AgentPlugin, map[string][]*agentv1alpha1.AgentPlugin) {
	var defaultProfile []*agentv1alpha1.AgentPlugin
	targeted := make(map[string][]*agentv1alpha1.AgentPlugin)
	for _, p := range agentPlugins {
		if profile := p.Spec.TargetProfile; profile != "" {
			targeted[profile] = append(targeted[profile], p)
			continue
		}
		defaultProfile = append(defaultProfile, p)
	}
	return defaultProfile, targeted
}

// renderProfileOverlayYAML builds the overlay merged into a named profile's config.yaml
// at pod startup.
//
// It carries only what the operator owns for that profile: the plugins.enabled entries
// and the allowlisted subtrees of each plugin's spec.config. It is deliberately NOT the
// whole config — that file is built at image build time by merging
// deploy/shared/defaults/config.yaml with the profile's own overlay, content the operator
// does not have. Rendering it in full would fork the source of truth; a cluster profile
// additionally carries a runtime `cluster_identity` stamp that overwriting would strip.
func renderProfileOverlayYAML(plugins []*agentv1alpha1.AgentPlugin, limits *agentv1alpha1.AgentLimits, memory, frontDoor map[string]any) string {
	overlay := map[string]any{}

	// Operator-owned execution limits from spec.harness.tuning. Written before the
	// plugin contributions so a plugin cannot displace them; the allowlist already
	// drops `agent` from plugin config, and this ordering makes that belt-and-braces.
	if agentOverlay := agentLimitsOverlay(limits); agentOverlay != nil {
		overlay = mergeMaps(overlay, agentOverlay)
	}

	// Operator-owned memory settings, for the same reason and with the same ordering.
	if memory != nil {
		overlay = mergeMaps(overlay, memory)
	}

	// The front-door keys, when this profile is the one the gateway runs as. Written
	// before the plugin contributions for the same reason, and mergeMaps unions the
	// `plugins.enabled` list below rather than replacing it.
	if frontDoor != nil {
		overlay = mergeMaps(overlay, frontDoor)
	}

	enabled := make([]string, 0, len(plugins))
	for _, p := range plugins {
		if !slices.Contains(enabled, p.Name) {
			enabled = append(enabled, p.Name)
		}
	}
	if len(enabled) > 0 {
		// Merged, not assigned: the front-door overlay above may already have written
		// `plugins.enabled`, and an assignment here would drop the ingress plugins the
		// moment a plugin happens to target this profile.
		overlay = mergeMaps(overlay, map[string]any{"plugins": map[string]any{"enabled": enabled}})
	}

	for _, p := range plugins {
		if strings.TrimSpace(p.Spec.Config) == "" {
			continue
		}
		var pluginConfig map[string]any
		if err := yaml.Unmarshal([]byte(p.Spec.Config), &pluginConfig); err != nil {
			// Same contract as the default-profile path: malformed config is skipped
			// silently here and surfaced once via pluginConfigIssues/status.
			continue
		}
		// Gateway-scoped subtrees (`platforms`) are deliberately excluded: platform
		// adapters are gateway singletons read from the default profile, so a
		// subscription placed here would be configured where nothing listens.
		overlay = mergeMaps(overlay, pluginConfigForScope(pluginConfig, false))
	}

	// Nothing to say: return empty rather than "{}", which would otherwise be written
	// as a ConfigMap key and make the entrypoint rewrite a profile config for no reason
	// on every start.
	if len(overlay) == 0 {
		return ""
	}

	data, err := yaml.Marshal(overlay)
	if err != nil {
		return ""
	}
	return string(data)
}

// renderDefaultProfileOverlayYAML builds the front door's overlay: everything the
// operator owns for the `default` profile that must NOT be pinned in the managed scope.
//
// Two things end up here rather than in renderConfigYAML.
//
// plugins.enabled, because the managed scope is machine-global and its merge replaces a
// list rather than unioning it — pinning the front door's plugin list there would import
// it into the platform specialist and every cluster profile as well, and would wipe each
// of their own lists on the way. Merged here it unions with the list agents/chat/config.yaml
// already declares, which is the only way an AgentPlugin with no targetProfile ever loads:
// a mounted plugin is inert until it is named, since Hermes calls register(ctx) only for
// enabled plugins. `targetProfile: default` is rejected at admission, so this route is the
// only one an untargeted plugin has.
//
// spec.harness.tuning.default, for the same machine-global reason: one profile's turn
// budget must not become every profile's.
//
// spec.harness.tuning.maxInProgress is NOT here. It is board-wide, so renderConfigYAML pins
// it in the managed scope. It used to ride this overlay, only when the CR set it, and that
// left the live cap to the agent's own config.yaml: an unset CR fell back to whatever the
// volume was first seeded with, and a removed override left its value behind.
func renderDefaultProfileOverlayYAML(agent *agentv1alpha1.PlatformAgent, plugins []*agentv1alpha1.AgentPlugin) string {
	return renderProfileOverlayYAML(plugins, defaultProfileLimits(agent), nil, nil)
}

// pluginConfigIssues reports problems with a plugin's spec.config: YAML that does not
// parse, or keys dropped for falling outside the allowlist. It mirrors the filtering in
// renderConfigYAML so the same findings can be surfaced on status and logged once,
// instead of being logged from the render path on every reconcile.
func pluginConfigIssues(plugin *agentv1alpha1.AgentPlugin) []string {
	if plugin == nil || strings.TrimSpace(plugin.Spec.Config) == "" {
		return nil
	}

	var parsed map[string]any
	if err := yaml.Unmarshal([]byte(plugin.Spec.Config), &parsed); err != nil {
		return []string{fmt.Sprintf("spec.config is not valid YAML and was ignored: %v.", err)}
	}

	var rejected []string
	for k := range parsed {
		if !allowedPluginConfigSubtrees[k] {
			rejected = append(rejected, k)
		}
	}
	if len(rejected) == 0 {
		return nil
	}
	slices.Sort(rejected)
	return []string{fmt.Sprintf(
		"Ignored config key(s) outside the allowed subtrees [approvals, platforms, platform_toolsets]: %s.",
		strings.Join(rejected, ", "))}
}

// filterValidAgentPlugins drops plugins that must not reach the pod spec or config.yaml.
// It is deliberately silent: it runs twice per reconcile (config render and pod template),
// and the reasons it rejects a plugin are reported on that plugin's status by
// updatePluginStatuses, which logs only when the status actually changes.
func filterValidAgentPlugins(agentPlugins []*agentv1alpha1.AgentPlugin) []*agentv1alpha1.AgentPlugin {
	seen := make(map[string]bool)
	var valid []*agentv1alpha1.AgentPlugin
	for _, p := range agentPlugins {
		if p == nil {
			continue
		}
		if !isValidPluginName(p.Name) {
			continue
		}
		normName := normalizePluginName(p.Name)
		if IsBuiltInPlugin(p.Name) || seen[normName] {
			continue
		}
		seen[normName] = true
		valid = append(valid, p)
	}
	return valid
}

// gitopsRefusalWithholdsManaged reports whether a refused gitops repository is
// keeping accepted managed ones out of managed_repos, as the seed below does.
func gitopsRefusalWithholdsManaged(resolved *agentv1alpha1.ResolvedIntegration) bool {
	return resolved != nil && resolved.GitOps() != nil &&
		len(resolved.Accepted(agentv1alpha1.RepositoryRoleGitOps)) == 0 &&
		len(resolved.Accepted(agentv1alpha1.RepositoryRoleManaged)) > 0
}

// buildGitopsStateConfigMap generates the ConfigMap manifest containing runtime state (e.g. repos)
func buildGitopsStateConfigMap(agent *agentv1alpha1.PlatformAgent) *corev1.ConfigMap {
	data := map[string]string{}

	// Seed the declared repositories from the CR spec: the GitOps repository and
	// the managed ones into managed_repos, GitOps first, the context ones
	// into context_repos, and the project ones into project_repos. Each entry's `type` is its forge's provider, which is
	// how the discriminator reaches the agent — written down rather than
	// inferred from the URL's text. Only entries Problems accepts are seeded:
	// with the webhook off, nothing else stops a refused one reaching the
	// agent and the minter. The token refresh mints for the first
	// managed_repos entry when no repository is named, so while a declared
	// gitops repository is refused no managed one is seeded either: it would
	// take that place.
	if agent.Spec.Integration != nil {
		resolved, err := agent.Spec.Integration.ResolveGit()
		if err != nil {
			manifestsLog.Info("Skipping initial configmap seed due to conflicting git integration", "error", err)
		} else {
			seedEntries := func(repos []*agentv1alpha1.ResolvedRepository) []agentv1alpha1.ManagedRepoEntry {
				var entries []agentv1alpha1.ManagedRepoEntry
				for _, repo := range repos {
					entry, err := repo.ManagedRepoEntry()
					if err != nil {
						// By field, not value: a clone URL can carry a token.
						manifestsLog.Info("Skipping initial configmap seed of an unparseable or invalid repository",
							"index", repo.Index, "forge", repo.ForgeName, "role", repo.Role)
						continue
					}
					entries = append(entries, entry)
				}
				return entries
			}
			managed := seedEntries(resolved.Accepted(agentv1alpha1.RepositoryRoleGitOps))
			if len(managed) == 0 && resolved.GitOps() != nil {
				if gitopsRefusalWithholdsManaged(resolved) {
					manifestsLog.Info("Skipping initial configmap seed of the managed repositories: the gitops repository is refused")
				}
			} else {
				managed = append(managed, seedEntries(resolved.Accepted(agentv1alpha1.RepositoryRoleManaged))...)
			}
			if host := resolved.GitHubHost(); host != agentv1alpha1.DefaultGitHubHost {
				data[gitopsStateGitHubHostKey] = host
			}
			if repo, ok := declaredGitOpsRepo(agent); ok && repo != "" {
				data[gitopsStateGitOpsRepoKey] = repo
			}
			for key, entries := range map[string][]agentv1alpha1.ManagedRepoEntry{
				gitopsStateManagedReposKey: managed,
				gitopsStateContextReposKey: seedEntries(resolved.Accepted(agentv1alpha1.RepositoryRoleContext)),
				gitopsStateProjectReposKey: seedEntries(resolved.Accepted(agentv1alpha1.RepositoryRoleProject)),
			} {
				if len(entries) == 0 {
					continue
				}
				if jsonBytes, err := json.Marshal(entries); err == nil {
					data[key] = string(jsonBytes)
				}
			}
		}
	}
	if forges, ok := declaredServedForges(agent); ok {
		data[gitopsStateServedForgesKey] = forges
	}

	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "v1",
			Kind:       "ConfigMap",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      agent.Name + "-gitops-state",
			Namespace: agent.Namespace,
		},
		Data: data,
	}
}

// seededGitOpsEntry is the managed_repos entry the CR's GitOps repository
// seeds, or nil when it declares none or declares an invalid one.
func seededGitOpsEntry(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.ManagedRepoEntry {
	if agent.Spec.Integration == nil {
		return nil
	}
	resolved, err := agent.Spec.Integration.ResolveGit()
	if err != nil {
		return nil
	}
	for _, repo := range resolved.Accepted(agentv1alpha1.RepositoryRoleGitOps) {
		if entry, err := repo.ManagedRepoEntry(); err == nil {
			return &entry
		}
	}
	return nil
}

// renderConfigYAML builds the MANAGED config the pod runs under.
//
// Unlike every other profile rendering, this one is not an overlay merged into the PVC.
// It is emitted as the `managed-config.yaml` ConfigMap key, mounted read-only at
// /etc/hermes/config.yaml, and Hermes overlays it leaf-by-leaf on top of whichever
// config it has just loaded — see the managedScopeDir block for the full contract and
// the three enforcement points. Two earlier arrangements failed:
//
//   - subPath-mounting this rendering over $HERMES_HOME/config.yaml. A subPath is a
//     read-only mount POINT, so the agent could save nothing to its own config at all
//     (`/sethome` returned EACCES); and the entrypoint force-copied the image's config
//     over the mount anyway, so none of these keys reached a running pod.
//   - merging it into the PVC file at startup. That fixed the writability but left every
//     merged key mutable: an agent that repointed model.base_url at nothing kept that
//     across restarts, because the merge treated the runtime's edit as the newer one.
//
// THE MANAGED SCOPE IS MACHINE-GLOBAL — it is NOT the default profile's overlay.
// get_managed_dir() takes no profile argument (managed_scope.py), so every leaf below
// lands on the platform specialist and on each scaffolded cluster agent exactly as it
// lands on the front door. And a leaf REPLACES the profile's own value rather than
// merging into it — a list is a leaf too, so `platform_toolsets.cli` rendered here
// rewrote every specialist's toolset list to the front door's two-tool delegation
// surface, and `agent.disabled_toolsets` took the specialists' terminal away. Nothing
// profile-shaped may be rendered here for that reason: toolsets, disabled toolsets, the
// dispatcher's tick and wake set, terminal cwd, mcp servers, the plugin roster and the
// memory provider are each profile's own, and stay in that profile's config.yaml in the
// image.
//
// WHAT BELONGS HERE is the intersection of two tests: identical for every profile in
// the pod, AND beyond the agent's own repair once broken. That is the model endpoint —
// an agent that repoints base_url at nothing cannot be told to put it back, because
// being told requires the endpoint — and the chat platform wiring that carries the
// human's only channel to it. `approvals.cron_mode` rides along as a third: it is
// uniform by design, and Hermes' own default is `deny`. `kanban.max_in_progress` is a
// fourth, for the reason given where it is set. Everything else is recoverable the way it
// was broken, by a human telling the agent to fix its own config, and so stays writable.
//
// Keys this function says nothing about stay the image's, and stay writable: that is
// what keeps `/sethome`, the monitoring install id and saved slash-command preferences
// working. `platforms.<x>.home_channel` is deliberately among them — `/sethome` writes
// it, and a leaf rendered here would overwrite the human's choice at every load.
//
// The operator's other settings for the front door are not lost, they take the other
// route: renderDefaultProfileOverlayYAML emits profile-default.overlay.yaml, which the
// entrypoint merges into the agent's own config.yaml with lists UNIONED. Anything
// operator-owned that must remain mutable — plugins.enabled above all — belongs there
// and must not be duplicated here.
// managedTerminalConfig is the `terminal` block rendered into the managed scope
// when the shell sandbox is on. The key names are Hermes' own: hermes_cli/config.py
// maps each one onto the TERMINAL_* environment variable tools/terminal_tool.py
// reads, and tools/environments/ssh.py turns them into an ssh command line.
//
// Seven of these keys are Hermes'. `cwd` is absent on purpose — it is per-profile,
// and a value here would replace each profile's own (see the note on
// renderConfigYAML). `ssh_persistent` is absent because Hermes has no env var for
// it, so rendering it would look like a setting and be one only for in-process
// callers.
//
// `lifetime_seconds` is the reaper's idle timeout, and it is here to keep the
// reaper from firing at all. Hermes gives every task its own SSHEnvironment but
// derives the ssh ControlPath from sha256(user@host:port) — all three fixed by
// this block — so every concurrent task multiplexes over ONE master connection.
// Teardown is per environment and not per connection: cleanup() ran
// `ssh -O exit` on that shared path, which dropped the master and killed every
// session riding it. A sibling task lost its in-flight command with exit 255
// and an empty stderr. At the 300s default the reaper reached that state whenever
// one session's environment idled while another's worked. Nothing is reclaimed by
// reaping here — the far side is a StatefulSet pod
// that stays up either way — so the timeout bought nothing and cost the race.
// The agent image now patches cleanup() so it no longer closes the shared
// master at all (deploy/docker/patches/apply_ssh_shared_master.py, #2174): a
// worker process exiting normally was the frequent caller, and the reaper's
// cleanup() no longer reaches the master either. The value stays because
// reaping reclaims nothing here.
//
// `timeout` is the terminal tool's per-call limit for a command run without a
// `timeout=` argument. Hermes' code default is 180s, but the image's first boot
// seeds $HERMES_HOME/.env from Hermes' .env.example, which sets
// TERMINAL_TIMEOUT=60, and .env beats the code default. So without this key every
// install ran at 60s: a polling `sleep 60` with no `timeout=` raced it, and the
// scripts that budget against 180s (cluster_preflight.sh) were cut short. A
// seeded .env is never reseeded, so only a key that outranks it reaches an
// existing install;
// deploy/shared/terminal_env_pin.py copies it into each profile's .env.
//
// `workspace_root` is the eighth and is NOT Hermes'. Hermes ignores it; the reader
// is agents/platform/scripts/sandbox_exec.py, which already parses this block for
// ssh_host and needs one more fact about the far side — the directory a proxied
// command must run in, which is shellSandboxDataPath, the sandbox's data volume.
// It is published rather than hardcoded in the script because it describes
// the sandbox, and the script runs in the agent pod: the two filesystems agree
// only because deploy/sandbox/Dockerfile creates /opt/data to match, and a script
// that reads its own HERMES_HOME to name a path in another container is relying on
// that coincidence rather than on the operator that set both.
type managedTerminalConfig struct {
	Backend         string `json:"backend"`
	SSHHost         string `json:"ssh_host"`
	SSHUser         string `json:"ssh_user"`
	SSHPort         int    `json:"ssh_port"`
	SSHKey          string `json:"ssh_key"`
	LifetimeSeconds int    `json:"lifetime_seconds"`
	TimeoutSeconds  int    `json:"timeout"`
	WorkspaceRoot   string `json:"workspace_root"`
}

// shellSandboxTerminalTimeoutSeconds is what the operator publishes as
// terminal.timeout — see the note above. Hermes' own code default
// (`_parse_env_var("TERMINAL_TIMEOUT", "180")` in tools/terminal_tool.py), which
// cluster_preflight.sh mirrors as TERMINAL_TOOL_TIMEOUT_SECONDS.
const shellSandboxTerminalTimeoutSeconds = 180

// shellSandboxEnvLifetimeSeconds is what the operator publishes as
// terminal.lifetime_seconds — see the note above. 30 days, not "off": Hermes
// takes an int and has no sentinel for never, and a number this size means the
// only environments the reaper can still collect are ones whose process has
// outlived a month of rollouts, which nothing here does.
const shellSandboxEnvLifetimeSeconds = 2592000

// managedDatabaseConfig is the `database` block rendered into the managed scope
// when the agent pod runs under a runtime class. The key is Hermes' own:
// hermes_state.resolve_journal_mode reads `database.journal_mode` and
// apply_wal_with_fallback — shared by every profile's state.db and by kanban.db —
// creates a fresh database in that mode.
type managedDatabaseConfig struct {
	JournalMode string `json:"journal_mode"`
}

// managedSecurityConfig is the `security` block rendered into the managed scope.
// Every required dependency ships in the sealed image, so Hermes' runtime
// package downloads (`tools/lazy_deps.py` into /opt/data/lazy-packages) are
// pinned off unconditionally without exposing a Hermes-specific CRD knob.
type managedSecurityConfig struct {
	AllowLazyInstalls bool `json:"allow_lazy_installs"`
}

func renderConfigYAML(agent *agentv1alpha1.PlatformAgent, agentPlugins []*agentv1alpha1.AgentPlugin) string {
	return renderConfigYAMLWith(agent, agentPlugins, agentPlaceholderAPIKey)
}

// renderConfigYAMLWith is renderConfigYAML with model.api_key set to apiKey:
// the placeholder, or agentInferenceKeyConfigRef once the agent sends its
// inference gateway key (reconcileConfigMap).
func renderConfigYAMLWith(agent *agentv1alpha1.PlatformAgent, agentPlugins []*agentv1alpha1.AgentPlugin, apiKey string) string {
	agentPlugins = filterValidAgentPlugins(agentPlugins)

	cfg := struct {
		Model struct {
			Default  string `json:"default"`
			Provider string `json:"provider"`
			Model    string `json:"model,omitempty"`
			BaseURL  string `json:"base_url,omitempty"`
			APIKey   string `json:"api_key,omitempty"`
			// The wire protocol, rendered explicitly only so that it is PINNED:
			// a key absent from this file is a key the managed scope does not
			// hold, and `/model <x> --global` persists api_mode alongside the
			// endpoint (hermes_cli/cli.py). Leaving it unpinned let a model
			// switch write a Responses-API mode next to an immutable
			// chat-completions base_url and keep it across restarts.
			//
			// No omitempty: an empty value here would drop the key and take the
			// pin with it.
			APIMode string `json:"api_mode"`
		} `json:"model"`
		Approvals struct {
			CronMode string `json:"cron_mode,omitempty"`
		} `json:"approvals,omitempty"`
		Platforms struct {
			GoogleChat struct {
				Enabled bool `json:"enabled"`
				// Overrides the adapter's default "Hermes is thinking…" marker
				// card text with our product name.
				TypingStatusText string `json:"typing_status_text,omitempty"`
			} `json:"google_chat"`
			Slack struct {
				Enabled bool `json:"enabled"`
				// Adapter presentation knobs, passed through to the Slack plugin
				// untouched. Carries `rich_blocks` — see the note where it is set.
				Extra map[string]any `json:"extra,omitempty"`
			} `json:"slack"`
			Teams struct {
				Enabled          bool           `json:"enabled"`
				TypingStatusText string         `json:"typing_status_text,omitempty"`
				Extra            map[string]any `json:"extra,omitempty"`
			} `json:"teams"`
		} `json:"platforms"`
		// Chat verbosity, keyed by platform. Read by the gateway's chat adapters
		// and inert on a profile that receives no chat ingress, so it meets the
		// uniformity test the way the platform wiring above does.
		Display struct {
			Platforms map[string]map[string]any `json:"platforms,omitempty"`
		} `json:"display,omitempty"`
		// Where the agent's shell runs. Rendered only when the shell sandbox is on,
		// and rendered HERE rather than in a profile's config for the two reasons
		// this function's note gives. It is uniform: one sandbox per pod, and every
		// profile in the pod reaches it at the same address with the same key —
		// `terminal.cwd`, which is the profile-shaped part, is deliberately not
		// among these keys. And it is beyond the agent's own repair in the strongest
		// sense in the file: an agent that writes `backend: local` into its own
		// config.yaml has not broken a setting, it has left the sandbox, and no
		// human telling it to put the value back would be reason to trust the value.
		// The managed scope is what makes that write have no effect.
		Terminal *managedTerminalConfig `json:"terminal,omitempty"`
		// The SQLite journal mode, rendered only when the agent pod has a runtime
		// class (see sqliteJournalModeDelete). It meets both of this function's
		// tests. Uniform: the runtime class is a property of the pod, so every
		// profile's state.db and the shared kanban.db sit on the same 9p mount and
		// need the same answer. Beyond the agent's repair: the failure is a
		// corrupted database, which the agent discovers only after its sessions
		// are already unreadable, and a profile-level key would let one profile
		// opt back into the mode that corrupts the file every other profile shares
		// the volume with.
		Database *managedDatabaseConfig `json:"database,omitempty"`
		// Hooks carries the bridge activity door's pod-wide entry with an
		// api-executor bridge in the pod, rendered or declared
		// (a2aActivityHook); absent otherwise.
		Hooks *managedHooks `json:"hooks,omitempty"`
		// The board-wide kanban worker cap and the dispatcher's memory admission.
		// Always rendered; see where they are set.
		Kanban struct {
			MaxInProgress int                    `json:"max_in_progress"`
			Admission     managedKanbanAdmission `json:"admission"`
		} `json:"kanban"`
		// Session retention, read by Hermes' own state.db auto-maintenance in every
		// profile (cli.py and gateway/run.py: sessions.auto_prune / retention_days).
		// Always rendered, and rendered here because it meets both of this function's
		// tests. Uniform: one retention policy for the install's working data, the
		// same for every profile. Beyond the agent's repair: a profile that lengthened
		// its own retention would keep conversation history past the period the
		// install promises to delete it after.
		Sessions managedSessionsConfig `json:"sessions"`
		// Security pins Hermes' `security.allow_lazy_installs` to false unconditionally.
		// Every required dependency ships in the sealed image, so no profile needs
		// runtime PyPI downloads into /opt/data/lazy-packages and no Hermes-specific
		// CRD knob is exposed. No omitempty so `false` is always rendered and pinned.
		Security managedSecurityConfig `json:"security"`
	}{}

	// Model. The endpoint every profile in the pod reasons through, and the setting
	// whose loss is not self-repairable — see the note on this function.
	cfg.Model.Provider = "custom"
	cfg.Model.Default = agentModelName
	cfg.Model.Model = agentModelName
	cfg.Model.BaseURL = fmt.Sprintf("http://%s.%s.svc.cluster.local/v1", inferenceGatewayServiceName, agent.Namespace)
	cfg.Model.APIKey = apiKey
	// What `provider: custom` against a non-OpenAI base_url already resolves to
	// (_resolve_plain_custom_api_mode in hermes_cli/runtime_provider.py), so this
	// changes no behaviour — it only makes the value one the agent cannot rewrite.
	cfg.Model.APIMode = "chat_completions"

	// Cron approvals. Uniform across the pod by design — the shared image default
	// (deploy/shared/defaults/config.yaml) sets it and no persona has a reason to
	// differ — but rendered here rather than left to the image because Hermes'
	// default is `deny` (hermes_cli/config.py) and the cluster-agent template does
	// not declare the key. Leaving it out would silently deny every cron-initiated
	// approval on a scaffolded cluster profile.
	cfg.Approvals.CronMode = "approve"

	// Terminal. The ssh backend, always: the agent container has no shell tools
	// of its own, so a `local` terminal here would run the model's commands in
	// the pod holding the credentials — which is the arrangement this design
	// exists to end.
	cfg.Terminal = &managedTerminalConfig{
		Backend:         "ssh",
		SSHHost:         shellSandboxHost(agent),
		SSHUser:         shellSandboxUser,
		SSHPort:         shellSandboxPort,
		SSHKey:          shellSandboxClientKeyFilePath(),
		LifetimeSeconds: shellSandboxEnvLifetimeSeconds,
		TimeoutSeconds:  shellSandboxTerminalTimeoutSeconds,
		WorkspaceRoot:   shellSandboxDataPath,
	}

	// Database. The journal mode follows the pod's runtime class, not an env knob
	// or a filesystem probe: the operator sets the runtime class and so knows
	// whether the volume is a gofer mount, where a statfs check would be a guess
	// that also changed behaviour for every FUSE and NFS install. Hermes never
	// downgrades a database whose header already reads WAL, so the entrypoint's
	// step 1.7 (deploy/shared/sqlite_journal_migrate.py) converts existing files
	// once before anything opens them; this leaf is what keeps them that way and
	// creates new ones in DELETE.
	if agent.Spec.Deployment != nil && agent.Spec.Deployment.Availability != nil &&
		agent.Spec.Deployment.Availability.RuntimeClassName != nil &&
		*agent.Spec.Deployment.Availability.RuntimeClassName != "" {
		cfg.Database = &managedDatabaseConfig{JournalMode: sqliteJournalModeDelete}
	}

	cfg.Hooks = a2aActivityHook(agent)

	// The kanban worker cap: the CR's spec.harness.tuning.maxInProgress, else
	// defaultKanbanMaxInProgress. It meets the uniformity test because it is not a
	// profile's setting at all. The board is shared by every profile in the pod
	// (kanban.db), and every dispatch entry point reads the cap from whichever profile it
	// runs as: the gateway's dispatcher from the profile it is homed at, `hermes kanban
	// dispatch` from the caller's. A pin gives them all the same number, where a profile
	// key gave each its own or, on a profile that declared none, Hermes' memory-derived
	// default. It is the operator's to own rather than the agent's because the failure it
	// prevents, a burst of workers taken by the OOM killer, raises no restart and no
	// event, so the agent cannot see what it would be repairing.
	//
	// It is pinned rather than merged into the profile's config because a merged value
	// is only as good as the file it lands in: the image template reaches an existing
	// volume only for keys it is missing, so a volume seeded at 2 kept 2 when the default
	// became 6. A pin is applied over the persisted config on every load, whatever that
	// file's history.
	cfg.Kanban.MaxInProgress = resolveKanbanMaxInProgress(agent)
	// The dispatcher's memory admission, beside the cap and pinned for the same
	// reasons: the board is shared, every dispatch entry point reads its settings
	// from whichever profile it runs as, and the failure it prevents (a pod evicted
	// for passing its memory request under node pressure, workers and all) is one
	// the agent cannot see coming. The budget follows the agent container's memory
	// request, so a CR that raises the request raises the budget on the same
	// reconcile.
	cfg.Kanban.Admission = resolveKanbanAdmission(agent)
	cfg.Sessions = managedSessionsConfig{AutoPrune: true, RetentionDays: resolveSessionRetentionDays(agent)}
	// Security. Pin runtime package downloads off across every profile: every
	// required dependency ships in the sealed image, and pinning this directly
	// avoids exposing a Hermes-specific CRD knob.
	cfg.Security = managedSecurityConfig{AllowLazyInstalls: false}

	cfg.Display.Platforms = map[string]map[string]any{}

	// Render outbound Slack messages as Block Kit rather than one flat mrkdwn
	// string. SlackAdapter.format_message already rewrites the inline markdown an
	// agent emits (`**bold**` → `*bold*`, `[label](url)` → `<url|label>`), so prose
	// has always arrived readable; what it cannot rewrite is structure, because flat
	// mrkdwn has none. A pipe table ships as literal `|---|` rows, `---` stays three
	// hyphens, a heading flattens into bold, and a nested list loses its indentation
	// — and a fleet report handed to the kanban notifier is exactly that shape. With
	// this on, block_kit.render_blocks emits real header/divider/table/rich_text
	// blocks instead. It degrades safely: a `text` fallback always ships alongside,
	// and the renderer declines (falling back to the flat string) for anything past
	// Slack's 50-block cap or its table limits.
	//
	// Set unconditionally, unlike Google Chat's typing text below. It is inert while
	// Slack is off, and rendering it regardless means the setting cannot be missed by
	// whichever path ends up turning Slack on. Kept in sync with the same block in
	// agents/chat/config.yaml, which carries the full note.
	cfg.Platforms.Slack.Extra = map[string]any{"rich_blocks": true}
	cfg.Platforms.Teams.Extra = map[string]any{"adaptive_cards": true}

	if agent.Spec.Integration != nil {
		if gchat := agent.Spec.Integration.GoogleChat; gchat != nil {
			// The Hermes google_chat platform stays off: the A2A gateway is
			// the one Chat consumer, and this platform would pull the same
			// subscription beside it (a2aChatArmed).
			cfg.Platforms.GoogleChat.Enabled = false
			cfg.Display.Platforms["google_chat"] = resolveGoogleChatDisplayConfig(gchat.Mode)
		}
		if slack := agent.Spec.Integration.Slack; slack != nil && slack.Enabled != nil {
			// The Hermes slack platform stays off too: the A2A gateway is the
			// one Slack consumer, and this platform would open a second Socket
			// Mode connection on the same app beside it (a2aSlackArmed).
			cfg.Platforms.Slack.Enabled = false
		}
		if teams := agent.Spec.Integration.Teams; teams != nil && teams.Enabled != nil {
			// Off whenever the A2A gateway's teams backend is the consumer
			// (a2aTeamsArmed): an enabled platform with no TEAMS_RELAY_URL
			// would start and find nothing to pull.
			cfg.Platforms.Teams.Enabled = teamsOnHermes(agent)
			if cfg.Platforms.Teams.Enabled {
				cfg.Platforms.Teams.TypingStatusText = "Kage is thinking…"
				if teams.AdaptiveCards != nil {
					cfg.Platforms.Teams.Extra["adaptive_cards"] = *teams.AdaptiveCards
				}
			}
		}
	}

	data, err := yaml.Marshal(cfg)
	if err != nil {
		return ""
	}

	mergedYAML := string(data)

	hasConfigOverrides := false
	for _, plugin := range agentPlugins {
		if strings.TrimSpace(plugin.Spec.Config) != "" {
			hasConfigOverrides = true
			break
		}
	}
	if !hasConfigOverrides {
		return mergedYAML
	}

	var base map[string]any
	if err := yaml.Unmarshal([]byte(mergedYAML), &base); err == nil {
		// Only the GATEWAY-SCOPED subtrees of a plugin's config land here, whoever
		// owns the plugin — `platforms`, the wiring for an ingress the pod runs
		// exactly one of. The rest (`approvals`, `platform_toolsets`) is
		// profile-shaped: merging it into a machine-global file would push one
		// plugin's toolsets onto every profile in the pod, which is the failure this
		// function's note describes. A plugin that names a targetProfile still gets
		// those subtrees, via that profile's overlay (buildProfileOverlay).
		//
		// A plugin that names NO targetProfile is handled the same way, in two
		// halves: its gateway-scoped subtrees merge here, and its name and its
		// profile-shaped subtrees go to profile-default.overlay.yaml
		// (renderDefaultProfileOverlayYAML), which the entrypoint merges into the
		// front door's own config.yaml. Enabling it here instead would replace every
		// other profile's plugins.enabled with the front door's.
		//
		// Rejections are not logged here: this runs on every reconcile.
		// pluginConfigIssues reports the same findings, and updatePluginStatuses logs
		// them once per change.
		for _, plugin := range agentPlugins {
			if strings.TrimSpace(plugin.Spec.Config) == "" {
				continue
			}
			var pluginConfig map[string]any
			if err := yaml.Unmarshal([]byte(plugin.Spec.Config), &pluginConfig); err != nil {
				continue
			}
			base = mergeMaps(base, pluginConfigForScope(pluginConfig, true))
		}

		if mergedData, err := yaml.Marshal(base); err == nil {
			return string(mergedData)
		}
	}

	return mergedYAML
}

// resolveGoogleChatDisplayConfig resolves verbosity settings for Google Chat based on mode ("default" or "debug").
func resolveGoogleChatDisplayConfig(mode string) map[string]any {
	resolvedMode := "default"
	if mode != "" {
		resolvedMode = strings.ToLower(mode)
	}

	toolProgress := "off"
	memoryNotifications := "off"
	interimMessages := false

	if resolvedMode == "debug" {
		toolProgress = "all"
		memoryNotifications = "verbose"
		interimMessages = true
	}

	return map[string]any{
		"tool_progress":              toolProgress,
		"memory_notifications":       memoryNotifications,
		"interim_assistant_messages": interimMessages,
		"long_running_notifications": true,
		"busy_ack_detail":            interimMessages,
	}
}

// buildPVC generates the PVC manifest for agent data persistence
func buildPVC(agent *agentv1alpha1.PlatformAgent) *corev1.PersistentVolumeClaim {
	accessModes, storageClassName := getDefaultStorageConfig(agent)
	return &corev1.PersistentVolumeClaim{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "v1",
			Kind:       "PersistentVolumeClaim",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      agent.Name + "-data",
			Namespace: agent.Namespace,
		},
		Spec: corev1.PersistentVolumeClaimSpec{
			AccessModes:      accessModes,
			StorageClassName: storageClassName,
			Resources: corev1.VolumeResourceRequirements{
				Requests: corev1.ResourceList{
					corev1.ResourceStorage: ResolveAgentDataStorageSize(agent),
				},
			},
		},
	}
}

// ResolveDataStorageSize is the size of the sandbox's data claim, and the floor
// of the agent's (ResolveAgentDataStorageSize): spec.storage.size when it is
// set and above zero, and agentDataStorageSize otherwise. The admission webhook refuses a value of zero
// or less, but the chart ships the webhook off; the fallback keeps such a CR on
// the default rather than on a claim the API server refuses to create.
func ResolveDataStorageSize(agent *agentv1alpha1.PlatformAgent) resource.Quantity {
	if storage := agent.Spec.Storage; storage != nil && storage.Size != nil && storage.Size.Sign() > 0 {
		return storage.Size.DeepCopy()
	}
	return resource.MustParse(agentDataStorageSize)
}

// ResolveAgentDataStorageSize is the size of the agent's own data claim:
// ResolveDataStorageSize, raised to dataVolumeBaseSize + N x
// perClusterProfileStorage (rounded up to whole GiB) when
// spec.storage.expectedClusterProfiles sets N. It never comes out lower than
// ResolveDataStorageSize, so the field can only grow the claim.
func ResolveAgentDataStorageSize(agent *agentv1alpha1.PlatformAgent) resource.Quantity {
	size := ResolveDataStorageSize(agent)
	storage := agent.Spec.Storage
	if storage == nil || storage.ExpectedClusterProfiles == nil || *storage.ExpectedClusterProfiles < 1 {
		return size
	}
	base := resource.MustParse(dataVolumeBaseSize)
	perProfile := resource.MustParse(perClusterProfileStorage)
	need := base.Value() + int64(*storage.ExpectedClusterProfiles)*perProfile.Value()
	const gib = int64(1) << 30
	formula := resource.NewQuantity((need+gib-1)/gib*gib, resource.BinarySI)
	if formula.Cmp(size) > 0 {
		return *formula
	}
	return size
}

func buildSystemPVC(agent *agentv1alpha1.PlatformAgent) *corev1.PersistentVolumeClaim {
	accessModes, storageClassName := getDefaultStorageConfig(agent)
	return &corev1.PersistentVolumeClaim{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "v1",
			Kind:       "PersistentVolumeClaim",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      "system-metadata",
			Namespace: agent.Namespace,
		},
		Spec: corev1.PersistentVolumeClaimSpec{
			AccessModes:      accessModes,
			StorageClassName: storageClassName,
			Resources: corev1.VolumeResourceRequirements{
				Requests: corev1.ResourceList{
					corev1.ResourceStorage: resource.MustParse(systemMetadataStorageSize),
				},
			},
		},
	}
}

// isRWOStorage checks if a storage configuration specifies ReadWriteOnce access or an RWO StorageClass
func isRWOStorage(storage agentv1alpha1.StorageSpec) bool {
	accessModes := storage.AccessModes
	for _, mode := range accessModes {
		if mode == corev1.ReadWriteOnce {
			return true
		}
	}
	if storage.StorageClassName != nil {
		sc := strings.ToLower(*storage.StorageClassName)
		if strings.Contains(sc, "rwo") {
			return true
		}
	}
	return false
}

// hasCustomRWOStorage returns true if any custom storage spec uses ReadWriteOnce access mode or an RWO StorageClass
func hasCustomRWOStorage(agent *agentv1alpha1.PlatformAgent) bool {
	if agent.Spec.Deployment == nil {
		return false
	}
	for _, storage := range renderedStorages(agent) {
		if isRWOStorage(storage) {
			return true
		}
	}
	return false
}

// useStatefulSet returns true if the platform agent workload should be managed as a StatefulSet
func useStatefulSet(agent *agentv1alpha1.PlatformAgent) bool {
	if agent.Spec.Deployment == nil {
		return false
	}
	replicas, _ := resolveDeploymentReplicasAndStrategy(agent.Spec.Deployment)
	return replicas > 1 && hasCustomRWOStorage(agent)
}

// buildCustomPVCInstance constructs a single PersistentVolumeClaim manifest
func buildCustomPVCInstance(name, namespace string, accessModes []corev1.PersistentVolumeAccessMode, scName *string, parsedSize resource.Quantity) *corev1.PersistentVolumeClaim {
	return &corev1.PersistentVolumeClaim{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "v1",
			Kind:       "PersistentVolumeClaim",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: namespace,
		},
		Spec: corev1.PersistentVolumeClaimSpec{
			AccessModes:      accessModes,
			StorageClassName: scName,
			Resources: corev1.VolumeResourceRequirements{
				Requests: corev1.ResourceList{
					corev1.ResourceStorage: parsedSize,
				},
			},
		},
	}
}

// buildRWOVolumeClaimTemplates generates VolumeClaimTemplates for RWO custom storage specs in a StatefulSet
func buildRWOVolumeClaimTemplates(agent *agentv1alpha1.PlatformAgent) []corev1.PersistentVolumeClaim {
	var vcts []corev1.PersistentVolumeClaim
	for _, storage := range renderedStorages(agent) {
		if isRWOStorage(storage) {
			accessModes := storage.AccessModes
			if len(accessModes) == 0 {
				accessModes = defaultAccessModes
			}
			storageSize := storage.StorageSize
			if storageSize == "" {
				storageSize = "5Gi"
			}
			parsedSize, err := resource.ParseQuantity(storageSize)
			if err != nil {
				parsedSize = resource.MustParse("5Gi")
			}
			vcts = append(vcts, corev1.PersistentVolumeClaim{
				ObjectMeta: metav1.ObjectMeta{
					Name: StorageVolumeName(storage.Name),
				},
				Spec: corev1.PersistentVolumeClaimSpec{
					AccessModes:      accessModes,
					StorageClassName: storage.StorageClassName,
					Resources: corev1.VolumeResourceRequirements{
						Requests: corev1.ResourceList{
							corev1.ResourceStorage: parsedSize,
						},
					},
				},
			})
		}
	}
	return vcts
}

// buildCustomPVCs generates PVC manifests for custom storage definitions specified in DeploymentSpec.Storages
func buildCustomPVCs(agent *agentv1alpha1.PlatformAgent) ([]*corev1.PersistentVolumeClaim, error) {
	useSts := useStatefulSet(agent)
	var pvcList []*corev1.PersistentVolumeClaim
	// A storage the render leaves out gets no claim either: its volume is not
	// rendered. That covers a storage naming a claim the operator or the chart
	// manages for another component (platformagent_managed_claims.go), and one
	// StorageDropped names, where a name that is no valid volume name may be no
	// valid claim name (a '.' is, an upper-case letter is not). An empty name is
	// one of those ("-vol" starts with '-'), so it is dropped and reported
	// under VolumesDropped rather than failing the reconcile here.
	for _, storage := range renderedStorages(agent) {
		if useSts && isRWOStorage(storage) {
			continue // Handled by VolumeClaimTemplates in StatefulSet
		}
		scName := storage.StorageClassName
		accessModes := storage.AccessModes
		if len(accessModes) == 0 {
			accessModes = defaultAccessModes
		}
		storageSize := storage.StorageSize
		if storageSize == "" {
			storageSize = defaultStorageSize
		}
		parsedSize, err := resource.ParseQuantity(storageSize)
		if err != nil {
			parsedSize = resource.MustParse(defaultStorageSize)
		}
		pvcList = append(pvcList, buildCustomPVCInstance(storage.Name, agent.Namespace, accessModes, scName, parsedSize))
	}
	return pvcList, nil
}

// buildCustomStorageVolumeMounts generates VolumeMounts for custom storage specs
func buildCustomStorageVolumeMounts(storages []agentv1alpha1.StorageSpec) []corev1.VolumeMount {
	var mounts []corev1.VolumeMount
	for _, storage := range storages {
		if storage.MountPath != "" {
			mounts = append(mounts, corev1.VolumeMount{
				Name:      StorageVolumeName(storage.Name),
				MountPath: storage.MountPath,
				SubPath:   storage.SubPath,
				ReadOnly:  storage.ReadOnly,
			})
		}
	}
	return mounts
}

// buildCustomStorageVolumes generates Pod Volumes for custom storage specs,
// without the storages podStorages leaves out.
func buildCustomStorageVolumes(agent *agentv1alpha1.PlatformAgent, pv pluginVolumes) []corev1.Volume {
	useSts := useStatefulSet(agent)
	var vols []corev1.Volume
	for _, storage := range podStorages(agent, pv) {
		if useSts && isRWOStorage(storage) {
			continue // Handled by VolumeClaimTemplates in StatefulSet
		}
		claimName := storage.Name
		vols = append(vols, corev1.Volume{
			Name: StorageVolumeName(storage.Name),
			VolumeSource: corev1.VolumeSource{
				PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{
					ClaimName: claimName,
					ReadOnly:  storage.ReadOnly,
				},
			},
		})
	}
	return vols
}

// renderOptions carries cluster-resolved facts the manifest builders cannot work out for
// themselves: they take no client and must stay pure so the golden tests can render them
// without an API server. The controller resolves each field once per reconcile and passes
// the answers down.
//
// A struct rather than more positional parameters — the builders already take four
// same-typed hash strings, and an endpoint string added to that list could be transposed
// with one of them and still compile.
type renderOptions struct {
	// imageVolumeSupported reports whether the cluster can mount plugin image volumes.
	imageVolumeSupported bool
	// stagerImage is the operator's own image by digest, which the stager
	// installs the staging copier from (stagerImageRef). Empty: staging runs
	// the shell script, as before the stager.
	stagerImage string
	// otlpEndpoint is the resolved OpenTelemetry collector base URL. Empty means the GKE
	// managed collector, so the zero value is the historical behaviour.
	otlpEndpoint string
	// otlpDisabled reports that discovery established this cluster has no collector and
	// nothing configured one (otlpSourceNone). The agent is then wired with
	// OTEL_SDK_DISABLED=true and no endpoint. A separate field rather than an empty
	// otlpEndpoint because empty already means the managed collector, and the two
	// outcomes need opposite manifests.
	otlpDisabled bool
	// heldGitHubOrg is the GITHUB_ORG the live gateway carries, set only while
	// the declaration cannot name the organisation (see heldGitHubOrg).
	heldGitHubOrg string
	// enabledProfiles is the sorted list of resolved, non-terminating optional
	// built-in Hermes specialist AgentProfile names (such as "tse") bound to this
	// PlatformAgent in `mode: next`. Empty when no optional profiles are bound,
	// so the zero value renders byte-identical manifests.
	enabledProfiles []string
	// inferenceKeys is the classes whose callers this pass gives their
	// inference gateway key (inference_key_callers.go). The zero value gives
	// none, so it renders the agent as an install without keys.
	inferenceKeys inferenceKeyCallers
	// autopilot reports whether the host cluster is GKE Autopilot, used to
	// select Autopilot-sized requests on medium/fleet tiers for agent-api-auth.
	autopilot bool
}

const enabledProfilesEnvVar = "KUBE_AGENTS_ENABLED_PROFILES"

// agentSlackHomeChannelEnvVar is the agent's own idea of the Slack home
// channel, the name today's Hermes platform reads.
const agentSlackHomeChannelEnvVar = "SLACK_HOME_CHANNEL"

// lastWinsEnv drops every entry a later entry of the same name supersedes, keeping the
// surviving one where it already sits. Order is otherwise untouched, so on the ordinary
// render -- no plugin naming an operator-owned variable -- the result is the input.
func lastWinsEnv(env []corev1.EnvVar) []corev1.EnvVar {
	lastIndex := make(map[string]int, len(env))
	for i, e := range env {
		lastIndex[e.Name] = i
	}
	out := make([]corev1.EnvVar, 0, len(lastIndex))
	for i, e := range env {
		if lastIndex[e.Name] == i {
			out = append(out, e)
		}
	}
	return out
}

// droppedHostPathVolume is one user-authored volume the render left out of the
// Pod because its source is a hostPath: the CR list it sits on, its index
// there, its name, and the host path it asked for, which is what the
// VolumesDropped condition has to say for the author to find the entry.
type droppedHostPathVolume struct {
	field string
	index int
	name  string
	path  string
}

// hostPathVolumes lists the entries on spec.deployment.extraVolumes and
// spec.deployment.sidecarVolumes whose source is a hostPath, in spec order.
//
// The admission webhook refuses these with a field error that tells the author
// why, and on an install where it runs this returns nothing. It does not run on
// a Helm install at the chart's defaults (operator.webhooks.enabled is false),
// and when the chart does register it, failurePolicy: Ignore admits the CR
// with validation skipped for as long as the webhook Pod is unreachable. The
// controller used to copy both lists into the Pod verbatim, so on either
// install a hostPath reached the agent Pod, which is the widest-reach workload
// in the namespace and where model output executes (#1671).
//
// This is the layer that holds when admission did not run. The render leaves
// the volume out of the Pod, and every volumeMount naming it out of the
// containers the CR authored, because a mount naming a volume the Pod does not
// declare is a Deployment the API server rejects, which wedges every reconcile
// with nothing in status to say why. The drop is reported rather than parked
// on: a pass that rendered writes the VolumesDropped condition while the spec
// carries a hostPath and removes it once the entry is gone, so the agent keeps
// running and the CR says what it is running without. Both status writers do
// that, not only updateStatusReady, because three of the refusals that park the
// CR on Degraded sit below the render and would otherwise drop the condition
// off a CR whose template really is missing these volumes. The refusals above
// the render neither write it nor clear it: that pass rendered nothing, so it
// knows nothing about the template the workload is carrying, and the condition
// the last rendering pass left is still the better answer (see
// hostPathDroppedConditionType).
func hostPathVolumes(agent *agentv1alpha1.PlatformAgent) []droppedHostPathVolume {
	if agent.Spec.Deployment == nil {
		return nil
	}
	var dropped []droppedHostPathVolume
	collect := func(field string, volumes []corev1.Volume) {
		for i, vol := range volumes {
			if vol.HostPath == nil {
				continue
			}
			dropped = append(dropped, droppedHostPathVolume{field: field, index: i, name: vol.Name, path: vol.HostPath.Path})
		}
	}
	collect(hostPathExtraVolumesField, agent.Spec.Deployment.ExtraVolumes)
	collect(hostPathSidecarVolumesField, agent.Spec.Deployment.SidecarVolumes)
	return dropped
}

// hostPathVolumeNames is the set of volume names hostPathVolumes would drop,
// which is what the mount filters key on. Empty when nothing is dropped, and
// every filter below returns its input unchanged in that case, so a CR with no
// hostPath renders the same bytes it always did.
func hostPathVolumeNames(agent *agentv1alpha1.PlatformAgent) map[string]bool {
	dropped := hostPathVolumes(agent)
	if len(dropped) == 0 {
		return nil
	}
	names := make(map[string]bool, len(dropped))
	for _, d := range dropped {
		names[d.name] = true
	}
	return names
}

// stripMatching returns s without the elements drop reports true for, and
// returns s itself when drop matches none of them.
//
// One helper rather than a filter loop per reservation. buildPodTemplateSpec
// now applies two of them to the same four user-authored lists -- the hostPath
// source strip below and the bus-token name strip from gke-labs#1653 -- and
// gke-labs#1667 adds a third; written out longhand they were the same fourteen
// lines with the predicate swapped, and the interesting part of each is the
// predicate and the comment above it.
//
// Not slices.DeleteFunc, which compacts in place. Every caller here is
// filtering a list that came off the manager's cached copy of the CR, so
// rewriting the backing array would edit the informer's object underneath
// every other reader of it. Returning the input unchanged when there is
// nothing to drop is what keeps a clean CR rendering the same bytes it always
// did, and keeps the cost of a reservation nobody tripped at one scan.
func stripMatching[E any](s []E, drop func(E) bool) []E {
	if !slices.ContainsFunc(s, drop) {
		return s
	}
	keep := make([]E, 0, len(s))
	for _, e := range s {
		if drop(e) {
			continue
		}
		keep = append(keep, e)
	}
	return keep
}

// stripContainerMountsMatching applies stripMatching to the volumeMounts of
// every container in the list. A container whose mounts change is copied
// rather than edited in place, for stripMatching's reason -- these containers
// are the CR's own, off the cache -- and the input slice is returned as-is
// when no container is affected.
func stripContainerMountsMatching(containers []corev1.Container, drop func(corev1.VolumeMount) bool) []corev1.Container {
	var out []corev1.Container
	for i, c := range containers {
		kept := stripMatching(c.VolumeMounts, drop)
		if len(kept) == len(c.VolumeMounts) {
			if out != nil {
				out = append(out, c)
			}
			continue
		}
		if out == nil {
			out = make([]corev1.Container, 0, len(containers))
			out = append(out, containers[:i]...)
		}
		c.VolumeMounts = kept
		out = append(out, c)
	}
	if out == nil {
		return containers
	}
	return out
}

// stripHostPathVolumes returns volumes without the entries whose source is a
// hostPath. This is the source-type predicate: unlike the bus-token strip next
// to it, it matches on what the volume is and not on what it is called, so a
// CR cannot dodge it by renaming the entry.
func stripHostPathVolumes(volumes []corev1.Volume) []corev1.Volume {
	return stripMatching(volumes, func(v corev1.Volume) bool { return v.HostPath != nil })
}

// stripVolumeMountsNamed returns mounts without the entries naming a volume in
// dropped. Name-matched rather than source-matched because a mount names a
// volume and carries no source of its own; dropped comes from
// hostPathVolumeNames, which resolved the sources.
func stripVolumeMountsNamed(mounts []corev1.VolumeMount, dropped map[string]bool) []corev1.VolumeMount {
	return stripMatching(mounts, func(m corev1.VolumeMount) bool { return dropped[m.Name] })
}

// stripContainerMountsNamed is stripVolumeMountsNamed over a list of
// containers. An empty dropped set needs no guard here: no mount matches, so
// stripContainerMountsMatching hands back the CR's own container slice, which
// is what a clean CR rendering unchanged depends on. An earlier version of
// this carried a len check and a comment crediting it with that, which the
// callee does anyway.
func stripContainerMountsNamed(containers []corev1.Container, dropped map[string]bool) []corev1.Container {
	return stripContainerMountsMatching(containers, func(m corev1.VolumeMount) bool { return dropped[m.Name] })
}

// buildPodTemplateSpec generates the shared PodTemplateSpec for Deployment and StatefulSet
func buildPodTemplateSpec(agent *agentv1alpha1.PlatformAgent, configHash, fluentBitHash, settingsConfigHash, policyHash string, agentPlugins []*agentv1alpha1.AgentPlugin, opts renderOptions) corev1.PodTemplateSpec {
	agentPlugins = filterValidAgentPlugins(agentPlugins)
	replicas, _ := resolveDeploymentReplicasAndStrategy(agent.Spec.Deployment)

	// The gateway's own ServiceAccount, not the broker's: see
	// gatewayServiceAccountName.
	saName := gatewayServiceAccountName(agent)

	image := resolveAgentImage(agent.Spec.Deployment, defaultPlatformAgentImage())
	pullPolicy := corev1.PullAlways
	if agent.Spec.Deployment != nil && agent.Spec.Deployment.ImagePullPolicy != nil {
		pullPolicy = *agent.Spec.Deployment.ImagePullPolicy
	}

	var initContainers []corev1.Container
	var sidecars []corev1.Container
	var sidecarVolumes []corev1.Volume
	var extraVolumes []corev1.Volume
	var podAnnotations map[string]string
	// A hostPath entry on either volume list stays out of the Pod, and so does
	// every mount naming it on the containers the CR authored. Computed once
	// here and handed to buildBaseContainers below, which applies the same
	// filter to the agent container's extraVolumeMounts. Empty on a CR with no
	// spec.deployment, which is the same answer the scan would give. See
	// hostPathVolumes for why the webhook's refusal is not enough on its own,
	// and why the mounts have to go with the volume.
	//
	// A volume under an attached plugin's volume name goes the same way, with
	// every mount naming it: the plugin keeps its volume, and a mount left
	// behind would land on the plugin's (#9034, platformagent_plugin_volume_names.go).
	// So does a volume source naming a claim the operator or the chart manages
	// for another component, with every mount naming its volume
	// (platformagent_managed_claims.go), a volume sourcing an inference key
	// Secret, with every mount naming it (platformagent_container_security.go),
	// and the volume of a storage left out
	// for an invalid name (storageDroppedVolumeNames): the CR's mounts of it
	// go, since no volume of that name is rendered.
	droppedVolumes := hostPathVolumeNames(agent)
	attachedPluginVols := attachedPluginVolumes(agentPlugins)
	pluginCollisions := pluginVolumeCollisions(agent, attachedPluginVols)
	managed := managedClaimVolumeNames(agent)
	invalidStorages := storageDroppedVolumeNames(agent)
	inferenceKeyVolumes := inferenceKeyVolumeNames(agent)
	if len(pluginCollisions) > 0 || len(managed) > 0 || len(invalidStorages) > 0 || len(inferenceKeyVolumes) > 0 {
		merged := make(map[string]bool, len(droppedVolumes)+len(pluginCollisions)+len(managed)+len(invalidStorages)+len(inferenceKeyVolumes))
		for _, set := range []map[string]bool{droppedVolumes, managed, pluginCollisions, invalidStorages, inferenceKeyVolumes} {
			for name := range set {
				merged[name] = true
			}
		}
		droppedVolumes = merged
	}
	dropUserVolume := func(v corev1.Volume) bool {
		return pluginCollisions[v.Name] || managedClaimVolume(agent, v) || inferenceKeyVolumeDropped(agent, v)
	}
	if agent.Spec.Deployment != nil {
		// A CR container under one of the operator's container names is two
		// containers of one name, which the API server refuses: the operator's
		// keeps the name, and the CR's is left out before anything else reads
		// it (#9120, platformagent_operator_container_names.go). So is one
		// whose securityContext the operator refuses
		// (platformagent_container_security.go).
		staging := attachedPluginStaging(agentPlugins, opts.imageVolumeSupported, opts.stagerImage)
		initContainers = stripContainerMountsNamed(keptCRContainers(agent, agent.Spec.Deployment.InitContainers, false, staging), droppedVolumes)
		sidecars = stripContainerMountsNamed(keptCRContainers(agent, agent.Spec.Deployment.Sidecars, true, staging), droppedVolumes)
		sidecarVolumes = stripMatching(stripHostPathVolumes(agent.Spec.Deployment.SidecarVolumes), dropUserVolume)
		extraVolumes = stripMatching(stripHostPathVolumes(agent.Spec.Deployment.ExtraVolumes), dropUserVolume)
		podAnnotations = agent.Spec.Deployment.PodAnnotations
	}
	// The watchers' broker token belongs to agent-api-auth alone, in either
	// mode. Take any user volume that would deliver it -- the reserved name, or
	// a projection for the watcher audience under another -- out of the CR's
	// volume lists, and every mount naming one out of the CR's containers,
	// before the operator's own containers and volumes join the slices. See
	// watcherTokenSourceNames; buildBaseContainers does the same for
	// extraVolumeMounts.
	if agent.Spec.Deployment != nil {
		watcherSources := watcherTokenSourceNames(agent)
		initContainers = stripContainerMountsNamed(initContainers, watcherSources)
		sidecars = stripContainerMountsNamed(sidecars, watcherSources)
		dropWatcherSource := func(v corev1.Volume) bool { return watcherSources[v.Name] }
		sidecarVolumes = stripMatching(sidecarVolumes, dropWatcherSource)
		extraVolumes = stripMatching(extraVolumes, dropWatcherSource)
	}
	// The four slices above are still the CR's own, filtered for hostPath and
	// the watcher token and nothing else: no operator-owned container or
	// volume has joined them yet, which is what the strip below depends on. Under `next` the pod carries a
	// projected bus token that belongs to the platform-agent container alone.
	// Take the mount away from anything else that names it, before the
	// operator's own containers join the slices -- see
	// a2aStripBusTokenMounts for what a sidecar holding it would be.
	//
	// Two halves. The name half takes the reserved volume name. The source
	// half takes any user volume that would deliver the same credential under
	// another name -- a serviceAccountToken projection for the bus audience,
	// or a Secret with the name of one that the operator writes for its own
	// workloads (the bus credentials, the inference gateway's caller keys) --
	// and every
	// mount naming it, because a mount
	// with no volume is a Deployment the API server refuses. Neither half is a
	// boundary against a hostile sidecar: KSA tokens are pod-scoped and the
	// callout cannot tell which container presented one. Both are a guard
	// against a misconfiguration by the CR's author, and are worth having on
	// those terms -- see a2aBusCredentialVolumeNames.
	initContainers = a2aStripBusTokenMounts(initContainers)
	sidecars = a2aStripBusTokenMounts(sidecars)
	sidecarVolumes = a2aStripBusTokenVolume(sidecarVolumes)
	extraVolumes = a2aStripBusTokenVolume(extraVolumes)
	// The bus CA bundle's name, which the pod always carries (#3698); see
	// a2aStripCABundleVolume for why mounts naming it stay.
	sidecarVolumes = a2aStripCABundleVolume(sidecarVolumes)
	extraVolumes = a2aStripCABundleVolume(extraVolumes)

	droppedSources := a2aBusCredentialVolumeNames(agent)
	initContainers = stripContainerMountsNamed(initContainers, droppedSources)
	sidecars = stripContainerMountsNamed(sidecars, droppedSources)
	sidecarVolumes = a2aStripBusCredentialSources(sidecarVolumes)
	extraVolumes = a2aStripBusCredentialSources(extraVolumes)

	// The rest of the pod's operator volume names, and the mounts of its
	// credential volumes the CR's containers may not hold (#8853): a CR volume
	// under one of those names is two volumes of one name, which the API
	// server refuses, and the declared bridge alone keeps the two volumes the
	// rendered bridge inherits from the agent container. See
	// platformagent_gateway_volume_names.go.
	sidecarVolumes = stripGatewayReservedVolumes(agent, sidecarVolumes)
	extraVolumes = stripGatewayReservedVolumes(agent, extraVolumes)
	initContainers = gatewayStripCredentialMounts(initContainers, false)
	sidecars = gatewayStripCredentialMounts(sidecars, true)

	// Last, after every strip: the executor environment the pod cannot
	// resolve for itself. Ordering is not incidental -- the strips above
	// remove what a sidecar must not hold, and this adds what one that
	// executes tasks cannot run without. See a2aExecutorSidecarEnv.
	sidecars = a2aExecutorSidecarEnv(sidecars)

	homeDir := "/opt/data"
	if agent.Spec.Harness != nil && agent.Spec.Harness.Hermes != nil && agent.Spec.Harness.Hermes.AgentHome != "" {
		homeDir = agent.Spec.Harness.Hermes.AgentHome
	}
	// The data PVC survives upgrades. Remove credential files written by older,
	// credentialed deployments before the agent sandbox can mount the PVC. With
	// a plugin mounted under the home, the same container also makes
	// <home>/plugins first: see buildSandboxCredentialCleanup.
	initContainers = append([]corev1.Container{buildSandboxCredentialCleanup(image, pullPolicy, mountsPluginUnderHome(agentPlugins))}, initContainers...)

	// When ImageVolumeSource is unavailable (GKE Autopilot where Warden blocks image volumes,
	// or GKE Standard < 1.35 clusters without native image volume support), stage plugin files
	// via an init container copying into an emptyDir volume.
	// With the stager's image known, the stager installs the static copier
	// first and each staging container runs it, so a plugin image needs no
	// shell (#9327); otherwise each runs the shell script.
	if !opts.imageVolumeSupported && len(agentPlugins) > 0 {
		stager := opts.stagerImage
		if stager != "" {
			initContainers = append(initContainers, profilepod.StagerInitContainer(stager, hardenedSecurityContext(), pluginStagingResources(), emptyDirLogsAllowance))
		}
		for _, plugin := range agentPlugins {
			initContainers = append(initContainers, buildPluginStagingInitContainer(homeDir, plugin, stager != ""))
		}
	}

	// The shell sandbox's half of the SSH keypair, staged into an emptyDir the
	// agent container can read — see buildShellSandboxClientKeyVolumes for why the
	// Secret cannot be handed to `ssh -i` directly.
	initContainers = append(initContainers, buildShellSandboxClientKeyInitContainer(image))
	shellSandboxVolumes := buildShellSandboxClientKeyVolumes()

	pluginsDebugVal := "0"
	if agent.Spec.Harness != nil && agent.Spec.Harness.Hermes != nil && agent.Spec.Harness.Hermes.PluginsDebug != nil {
		if *agent.Spec.Harness.Hermes.PluginsDebug {
			pluginsDebugVal = "1"
		}
	}

	envVars := []corev1.EnvVar{
		{
			Name:  "PLATFORM_AGENT_HOME",
			Value: homeDir,
		},
		{
			Name:  "HOME",
			Value: strings.TrimSuffix(homeDir, "/") + "/home",
		},
		{
			Name:  "PLATFORM_AGENT_PLUGINS_DEBUG",
			Value: pluginsDebugVal,
		},
		{
			Name:  "API_SERVER_ENABLED",
			Value: "true",
		},
		{
			Name:  "API_SERVER_HOST",
			Value: "127.0.0.1",
		},
		{
			// The sidecar authenticates external callers and replaces their bearer
			// key with this non-secret loopback sentinel. Setting it here is NOT
			// sufficient on its own — the PVC .env beats the container env inside
			// Hermes — which is why renderManagedEnv pins the same value; see
			// loopbackAgentAPIKey.
			Name:  "API_SERVER_KEY",
			Value: loopbackAgentAPIKey,
		},
		// API_SERVER_MODEL_NAME belongs here by topic but is appended after the
		// env merge instead — see buildBaseContainers, and apiServerModelEnvVar
		// for why an override of it must not win.
		{
			Name:  "SESSION_KV_DB_PATH",
			Value: sessionKVDBPath,
		},
		{
			Name:  "GITOPS_STATE_CONFIGMAP",
			Value: agent.Name + "-gitops-state",
		},
		{
			Name:  "GITOPS_STATE_PATH",
			Value: path.Join(gitopsStateDir, "managed_repos"),
		},
		{
			Name:  "INCIDENT_WORKLOAD_DEDUP_SECONDS",
			Value: incidentWorkloadDedupDefaultSeconds,
		},
	}

	// Two of the three exceptions to "no credentials in the sandbox", and the
	// two that are pod-scoped — useless outside this pod's loopback interface:
	//
	//   SESSION_KV_API_KEY  authenticates callers of the Session KV server on
	//                       127.0.0.1:8699. This container both serves it and
	//                       calls it (platform_mcp_server, incident_context,
	//                       and the gateway's kanban notifier).
	//   SESSION_KV_SALT     the HMAC salt for pseudonymising chat identities.
	//                       It has to be here because the hashing happens here,
	//                       at the point the identity is first seen.
	//
	// Neither grants access to any cloud API, any repository, or anything
	// outside the pod, which is the property the isolation boundary protects.
	//
	// There is no third any more. NATS_PASSWORD used to be appended further
	// down under mode: next, and it was the one that did not have that
	// property: it authenticated to the A2A bus over the cluster network. A5
	// moved this container onto a projected token, so the bus credential is no
	// longer an environment variable at all -- it is the file at
	// a2aBusTokenPath, and the reasons it is not in reach of a plugin are the
	// mount, not this list. Do not reason about what this Pod holds from this
	// block alone.
	// See docs/credential-isolation-design.md.
	envVars = append(envVars,
		corev1.EnvVar{
			Name:      "SESSION_KV_API_KEY",
			ValueFrom: &corev1.EnvVarSource{SecretKeyRef: sessionKVApiKeySecretRef(agent)},
		},
		corev1.EnvVar{
			Name:      "SESSION_KV_SALT",
			ValueFrom: &corev1.EnvVarSource{SecretKeyRef: sessionKVSaltSecretRef(agent)},
		},
	)

	envVars = append(envVars, otelTelemetryEnvVars("platform", agent.Name, agent.Namespace, opts.otlpEndpoint, opts.otlpDisabled)...)
	if agent.Spec.Deployment != nil {
		envVars = mergeEnvVars(envVars, safeSandboxEnvOverrides(agent.Spec.Deployment.Env))
	}

	if agent.Spec.Deployment != nil && len(agent.Spec.Deployment.BrowserArgs) > 0 {
		envVars = append(envVars, corev1.EnvVar{
			Name:  "AGENT_BROWSER_ARGS",
			Value: strings.Join(agent.Spec.Deployment.BrowserArgs, " "),
		})
	}

	if agent.Spec.Harness != nil && harnessOnKind(agent.Spec.Harness) {
		// The context the credential proxy's bootstrap writes on kind.
		envVars = append(envVars, corev1.EnvVar{
			Name:  "KUBE_CONTEXT_NAME",
			Value: inClusterContextName,
		})
		envVars = append(envVars, corev1.EnvVar{
			Name:  "KUBE_DEFAULT_NAMESPACE",
			Value: agent.Namespace,
		})
	} else if agent.Spec.Harness != nil {
		if agent.Spec.Harness.ProjectID != "" {
			envVars = append(envVars, corev1.EnvVar{
				Name:  "GKE_PROJECT_ID",
				Value: agent.Spec.Harness.ProjectID,
			})
		}
		if agent.Spec.Harness.ClusterName != "" {
			envVars = append(envVars, corev1.EnvVar{
				Name:  "GKE_CLUSTER_NAME",
				Value: agent.Spec.Harness.ClusterName,
			})
		}
		if agent.Spec.Harness.Location != "" {
			envVars = append(envVars, corev1.EnvVar{
				Name:  "GKE_LOCATION",
				Value: agent.Spec.Harness.Location,
			})
		}
		if agent.Spec.Harness.ProjectID != "" {
			envVars = append(envVars, corev1.EnvVar{
				Name:  "GCP_PROJECT_ID",
				Value: agent.Spec.Harness.ProjectID,
			})
		}
		if agent.Spec.Harness.ProjectID != "" && agent.Spec.Harness.Location != "" && agent.Spec.Harness.ClusterName != "" {
			envVars = append(envVars, corev1.EnvVar{
				Name: "KUBE_CONTEXT_NAME",
				Value: fmt.Sprintf(
					"gke_%s_%s_%s",
					agent.Spec.Harness.ProjectID,
					agent.Spec.Harness.Location,
					agent.Spec.Harness.ClusterName,
				),
			})
		}
		envVars = append(envVars, corev1.EnvVar{
			Name:  "KUBE_DEFAULT_NAMESPACE",
			Value: agent.Namespace,
		})
	}

	if integration := agent.Spec.Integration; integration != nil {
		// No Google Chat or Slack relay env: the A2A gateway carries both
		// (a2aChatArmed, a2aSlackArmed). The Slack home channel the agent's
		// readers want renders with the notify lists (agentSlackHomeChannelEnvVar).
		// GITHUB_ORG still names GitHub because that is what the agent reads it
		// as; docs/designs/version-control-support.md §2 renames the vocabulary,
		// and doing it here would rename a variable the pod's scripts still spell
		// the old way. Until then it names the primary GitHub forge's namespace,
		// and is unset when no GitHub forge is declared. While the declaration
		// cannot name it, the pod keeps the one it has, as the minter does.
		org := ""
		if resolved, err := integration.ResolveGit(); err == nil {
			org = resolved.PrimaryNamespace(agentv1alpha1.GitProviderGitHub)
		}
		if org == "" {
			org = opts.heldGitHubOrg
		}
		if org != "" {
			envVars = append(envVars, corev1.EnvVar{
				Name:  "GITHUB_ORG",
				Value: org,
			})
		}
		if teams := integration.Teams; teams != nil && teamsOnHermes(agent) {
			allowAll := false
			if teams.AllowAllUsers != nil {
				allowAll = *teams.AllowAllUsers
			}
			envVars = append(envVars, []corev1.EnvVar{
				{
					Name:  "TEAMS_RELAY_URL",
					Value: credentialProxyBaseURL(agent),
				},
				{
					Name:  "TEAMS_ALLOWED_USERS",
					Value: strings.Join(teams.AllowedUsers, ","),
				},
				{
					Name:  "TEAMS_ALLOW_ALL_USERS",
					Value: strconv.FormatBool(allowAll),
				},
			}...)
			if teams.TenantId != "" {
				envVars = append(envVars, corev1.EnvVar{
					Name:  "TEAMS_TENANT_ID",
					Value: teams.TenantId,
				})
			}
			if teams.HomeChannel != "" {
				envVars = append(envVars, corev1.EnvVar{
					Name:  "TEAMS_HOME_CHANNEL",
					Value: teams.HomeChannel,
				})
			}
			if teams.HomeChannelName != "" {
				envVars = append(envVars, corev1.EnvVar{
					Name:  "TEAMS_HOME_CHANNEL_NAME",
					Value: teams.HomeChannelName,
				})
			}
		}
	}

	if replicas > 1 {
		envVars = append(envVars,
			corev1.EnvVar{
				Name:  "ENABLE_LEADER_ELECTION",
				Value: "true",
			},
			corev1.EnvVar{
				Name:  "LEADER_ELECTION_LEASE_NAME",
				Value: agent.Name + "-leader",
			},
			corev1.EnvVar{
				Name:  "LEADER_ELECTION_NAMESPACE",
				Value: agent.Namespace,
			},
		)
	}

	if len(agentPlugins) > 0 {
		extEnvs := extractAgentPluginEnvVars(agentPlugins)
		// The bus names are reserved while the A2A surface is up, because the
		// operator appends them AFTER this merge (below) and an appended name
		// does not shadow a same-named plugin entry — it sits beside it, and
		// server-side apply refuses a duplicate key in `env`, which would wedge
		// every reconcile of this CR (the EVENT_WATCHER_ENABLED comment in
		// buildCredentialProxyContainer records the same rule).
		//
		// NATS_USER and NATS_PASSWORD are not appended any more — A5 moved this
		// container onto a projected token — so the duplicate-key argument does
		// not reach them and a different one does: the `a2a` CLI falls back to
		// user/password when no bus token is readable, so a plugin that set
		// them would be choosing the identity this container connects as. The
		// CR's own spec.deployment.env never reaches this container to begin
		// with — safeSandboxEnvOverrides copies a fixed allowlist and no bus
		// name is on it — and their SensitiveEnvVars entries are what turn an
		// attempt into a webhook rejection rather than a silent no-op. This
		// drop is the same refusal one layer further out, at the env source
		// with no allowlist in front of it and no webhook looking at it.
		//
		// A2A_BUS_TOKEN_FILE is dropped for the stronger version of that: the
		// operator never renders it, the client prefers it over the projected
		// path with no fallback, and a plugin that set it would choose which
		// file this container presents as its bearer token.
		//
		// A2A_CURATOR_ENABLED (a2aCuratorAgentEnvVar) is the operator's signal
		// that the curator is rendered, and the agent's curator grants with it.
		// A plugin that set it would turn the scan gate's curator calls on where
		// the bus refuses them (#9190). It is not in SensitiveEnvVars: it grants
		// nothing, and a CR entry never reaches this container.
		kept := extEnvs[:0]
		for _, e := range extEnvs {
			if e.Name == "NATS_URL" || e.Name == a2aNATSCAFileEnv || e.Name == a2aNATSTLSServerNameEnv || e.Name == a2aBusUserEnv ||
				e.Name == a2aBusTokenFileEnv || e.Name == a2aCuratorAgentEnvVar ||
				e.Name == "NATS_USER" || e.Name == "NATS_PASSWORD" {
				continue
			}
			kept = append(kept, e)
		}
		extEnvs = kept
		// A2A_NOTIFY_PLATFORM, A2A_NOTIFY_CONVERSATIONS, and
		// KUBE_AGENTS_ENABLED_PROFILES are dropped too: a plugin's notify
		// value would reroute Google Chat posts, and a plugin's
		// KUBE_AGENTS_ENABLED_PROFILES would scaffold or archive optional
		// specialist profiles outside the operator's AgentProfile
		// reconciliation. The operator renders them after this merge.
		// The incident count's two settings are dropped as well
		// (isIncidentCountEnv): the broker reads them too and gets no plugin
		// env, so a plugin's value would have the session server and the
		// broker disagree on whether the count runs. Only spec.deployment.env
		// sets them, merged above.
		// Drop any plugin env entry that references a forge credentialsRef
		// Secret, matching the reconcile-time refusal in
		// validateExtraVolumeMounts so buildPodTemplateSpec never renders a
		// forge Secret into the platform-agent container even when called
		// directly in unit tests.
		var brokerSecrets []string
		if agent.Spec.Integration != nil {
			brokerSecrets = agent.Spec.Integration.BrokerCredentialSecretNames()
		}
		kept = extEnvs[:0]
		for _, e := range extEnvs {
			if e.Name == a2aNotifyPlatformEnvVar || e.Name == a2aNotifyConversationsEnvVar || e.Name == enabledProfilesEnvVar ||
				e.Name == agentv1alpha1.GoogleCloudUniverseDomainEnv || e.Name == agentv1alpha1.CloudSDKUniverseDomainEnv ||
				e.Name == agentv1alpha1.KubeProxyUniverseDomainEnv || strings.HasPrefix(e.Name, agentv1alpha1.CloudSDKEndpointOverridesEnvPrefix) ||
				isIncidentCountEnv(e.Name) {
				continue
			}
			if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil && slices.Contains(brokerSecrets, e.ValueFrom.SecretKeyRef.Name) {
				continue
			}
			kept = append(kept, e)
		}
		extEnvs = kept
		if len(extEnvs) > 0 {
			envVars = mergeEnvVars(envVars, extEnvs)
		}
	}

	// APPENDED AFTER THE PLUGIN MERGE, for the same reason as CREDENTIAL_PROXY_URL below
	// and AGENT_SHARED_STATE_SETUP in buildBaseContainers: extractAgentPluginEnvVars copies
	// an AgentPlugin's spec.env verbatim with no allowlist, and mergeEnvVars replaces a
	// same-named default in place. This variable is the switch for the whole pin layer, so
	// it is the last one that may sit on the overridable side. A plugin naming it could
	// repoint the managed scope at the writable PVC, and every pin would evaporate at once
	// — model.base_url no longer overruled at load, save_config stripping nothing, and the
	// managed .env (applied with override=True) becoming an agent-writable file, so a
	// GOOGLE_CHAT_ALLOW_ALL_USERS=true written there would beat the CR's allowlist. The
	// scope fails open by design, so none of that shows up as an unhealthy pod.
	//
	// managed_scope.py defaults to this same path. Set explicitly so the policy is visible
	// in the pod spec, and so moving it later is a one-line change.
	envVars = append(envVars, corev1.EnvVar{
		Name:  "HERMES_MANAGED_DIR",
		Value: managedScopeDir,
	})
	// Always set, scope or not: the file is always rendered, and a fixed path keeps "what
	// is declared" a question about the ConfigMap alone. Also pinned in the managed .env
	// (renderManagedEnv), which is the layer that makes the container env's answer stick.
	envVars = append(envVars, corev1.EnvVar{
		Name:  scopeFileEnvKey,
		Value: scopeDir + "/" + scopeFileName,
	})
	// The resolved scope's path, as the managed .env pins it (empty outside next).
	resolvedScopeFile := ""
	if scopePublisherRendered(agent) {
		resolvedScopeFile = resolvedScopeDir + "/" + scopeResolvedDataKey
	}
	envVars = append(envVars, corev1.EnvVar{Name: resolvedScopeFileEnvKey, Value: resolvedScopeFile})
	scopeClustersFile := ""
	if scopePublisherRendered(agent) {
		scopeClustersFile = scopeClustersDir + "/" + scopeClustersDataKey
	}
	envVars = append(envVars, corev1.EnvVar{Name: scopeClustersFileEnvKey, Value: scopeClustersFile})
	// The managed .env pins RECONCILE_PROJECT empty (renderManagedEnv says why), and the
	// two renders must agree, so the container env carries the same empty value.
	envVars = append(envVars, corev1.EnvVar{Name: reconcileProjectEnvKey, Value: ""})
	// The other half of the umask note at the top of this file. That umask governs what
	// the entrypoints create; this governs what Hermes then re-tightens. Hermes chmods
	// HERMES_HOME and ten named subdirectories to 0700 on every process start, and a cron
	// or kanban worker runs with HERMES_HOME pointed at profiles/platform — so 0700 locks
	// every other uid on this volume out of the profile. The case that found it was the
	// credential proxy, which ran in this Pod as uid 10001 and got EACCES filing a
	// kubeconfig under the profile; #913 moved the proxy to a Pod of its own, so every
	// container the operator itself renders onto this volume is one uid now. Two readers
	// remain. The dashboard container runs Hermes against the same directories, and a
	// container the CR supplies under spec.deployment.sidecars with a runAsUser of its own
	// mounts the claim under a second uid with nothing to refuse it
	// (platformagent_data_volume_uid_test.go). Group access is what keeps either from
	// being a lockout: every container on the volume is in gid 10000, and no uid on it
	// reaches `other`. Setgid so children keep inheriting the group the way the umask
	// already assumes.
	//
	// A chmod cannot substitute for this. `ensure_hermes_home` re-applies the mode before
	// the worker does any work, so a directory widened by hand is 0700 again by the time
	// the first process runs.
	//
	// Appended after the plugin merge like HERMES_MANAGED_DIR above it: an arbitrary value
	// here would widen every directory Hermes secures on the PVC, so it is not a plugin's
	// to set.
	envVars = append(envVars, corev1.EnvVar{
		Name:  "HERMES_HOME_MODE",
		Value: hermesHomeMode,
	})
	// The Hermes base image sets HERMES_WRITE_SAFE_ROOT=/opt/data, which matches
	// the sandbox data volume path (shellSandboxDataPath). agent/file_safety.py
	// checks the path prefix in the agent process before the write is routed
	// anywhere. The ephemeral sandbox home (/home/agent) is root-owned in the
	// container image (deploy/sandbox/Dockerfile, #2245) and is not a durable write
	// destination, so it is omitted here (#2284): write attempts naming
	// /home/agent/... fail fast with "outside HERMES_WRITE_SAFE_ROOT" at the
	// gateway's prefix check rather than failing on directory mode in the sandbox.
	// (Writes to `~` expand in the agent process against HOME under the data volume
	// — by default /opt/data/home — and are admitted under /opt/data).
	// The value is written out rather than left to the image default so the policy is
	// visible in the pod spec. It gives up no isolation: with backend: ssh the file
	// tools cannot reach the agent's own filesystem to begin with.
	//
	// TERMINAL_CWD is what stops the agent working in a directory that does not
	// survive a restart. Hermes' ssh backend defaults cwd to `~`
	// (tools/terminal_tool.py), which is the ephemeral home, so every relative path
	// the model wrote was lost on the next pod recycle while the volume beside it
	// stayed empty. Set as an environment variable rather than as `terminal.cwd` in
	// the managed scope: the config bridge treats an explicit config key as an
	// override of the environment (hermes_cli/config.py), so this is a pod-wide
	// default a profile can still narrow to its own directory, which is what #11 is
	// for. A managed-scope value could not be narrowed by anything.
	envVars = append(envVars, corev1.EnvVar{
		Name:  "HERMES_WRITE_SAFE_ROOT",
		Value: shellSandboxDataPath,
	})
	envVars = append(envVars, corev1.EnvVar{
		Name:  "TERMINAL_CWD",
		Value: shellSandboxDataPath,
	})
	// CREDENTIAL_PROXY_URL is emitted EMPTY here, and /opt/credential-proxy/bin is
	// off PATH. Both existed to serve the credential-proxy shims, and #737 took
	// the last of them out of the agent image: this container has no kubectl,
	// gcloud, gh or git in any form, and the code that used to invoke one goes
	// through sandbox_exec.py to the shell sandbox instead. Neither has a reader
	// here any more, and buildShellSandboxStatefulSet sets the URL on the sandbox.
	//
	// Empty rather than absent, and unconditionally, for the reason
	// HERMES_GATEWAY_PROFILE is: last-wins only settles a duplicate, so a name the
	// operator never emits leaves an AgentPlugin's spec.env as the only writer —
	// and extractAgentPluginEnvVars copies that verbatim, with no allowlist. A
	// shim reinstated in this container is meant to need deliberate wiring; a
	// plugin able to supply the URL is that wiring, arriving from a field further
	// down the same CR.
	//
	// This is tidiness, not containment. TEAMS_RELAY_URL above names the broker
	// when Teams is on, and anything in this container that can form an HTTP
	// request can reach it anyway — what stops that being free is the token
	// below, which the broker now checks on every call.
	envVars = append(envVars, corev1.EnvVar{
		Name:  "CREDENTIAL_PROXY_URL",
		Value: "",
	})
	envVars = append(envVars, corev1.EnvVar{
		Name:  "CREDENTIAL_PROXY_TOKEN_FILE",
		Value: credentialProxyTokenMountPath + "/token",
	})
	// The kube-api proxy's URL, under a name nothing in this container acts on,
	// so no shim or kubectl behaviour here changes. The scripts here that hop
	// into the shell sandbox for a get-credentials (stall_watch,
	// platform_mcp_server) read it to know the sandbox's shim writes a kube-proxy
	// kubeconfig, which the sandbox always does (buildShellSandboxStatefulSet sets
	// KUBE_PROXY_URL there), and so skip choosing endpoint flags that would not
	// reach it (gke_endpoint.KUBE_PROXY_ENVS). When the shim cannot answer and the
	// broker runs the fetch, the broker decides the endpoint for a fetch that
	// names none (credential_proxy's _decision_for_callers_fetch).
	envVars = append(envVars, corev1.EnvVar{Name: kubeProxyInUseURLEnv, Value: kubeProxyURL(agent)})
	// Unconditional and in both modes, unlike the chat relay URLs: the remote
	// MCP servers are in every profile that runs here, and mcp-remote presents
	// the token above to reach them. A plugin cannot redirect it; the operator
	// always emits the name.
	envVars = append(envVars, corev1.EnvVar{
		Name:  mcpRelayURLEnvVar,
		Value: mcpRelayURL(agent),
	})
	// The Pub/Sub platform adapter's relay, whatever the chat integration:
	// the broker's URL exactly when the broker is told the subscription set
	// (buildCredentialProxyEnvForPlugins), so the two cannot disagree, and
	// empty otherwise. Unconditional and after the plugin merge for the reason
	// the MCP relay URL above is: a name the operator never emits leaves an
	// AgentPlugin's spec.env as the only writer, and this one names where the
	// adapter presents the token above. Pinned in the managed .env too
	// (renderManagedEnvForPlugins).
	envVars = append(envVars, corev1.EnvVar{
		Name:  pubsubRelayURLEnvVar,
		Value: pubsubRelayURL(agent, agentPlugins),
	})
	// The project the adapter qualifies a short route name with: the one the
	// operator composed the broker's set with, so the two cannot disagree.
	// GCP_PROJECT_ID above is on the overridable side of the plugin merge; a
	// plugin that set it would have the adapter ask for a subscription the
	// broker refuses, and the route would deliver nothing. Pinned in the
	// managed .env too.
	envVars = append(envVars, corev1.EnvVar{
		Name:  pubsubRelayProjectEnvVar,
		Value: pubsubRelayProject(agent),
	})
	// The A2A bus, under `next` only: the address, and the name this container
	// authenticates as. There is no password here since A5. The credential is
	// the projected ServiceAccount token mounted below, the callout resolves it
	// against the cluster, and the grants it gets back are agentIdentity's —
	// the blackboard and nothing else. What this replaced was NATS_USER=worker
	// and a worker-password SecretKeyRef: a static credential, shared with the
	// bridge sidecar, carrying publish on every addressee's task events.
	//
	// A2A_BUS_USER is not decoration and not a second copy of a secret. A
	// callout principal's grants carry its own inbox prefix (_INBOX.agent.>),
	// and a client that does not pin a matching prefix authenticates fine and
	// then hangs on every JetStream reply — the failure shape W6 found twice.
	// The operator renders the name and the client reads it back, so the two
	// cannot drift; the provision Job does the same thing with a literal in its
	// script.
	//
	// APPENDED AFTER THE PLUGIN MERGE, and the reason survives the move off a
	// password. A plugin that could set NATS_URL would point this container's
	// bus client at an address of its choosing, and egress rule 7 permits 443
	// to the internet whenever FQDN policy is off. A bearer token in a CONNECT
	// frame to an attacker's server is the same exfiltration the password was;
	// it is audience-bound, so it does not authenticate anywhere else, but it
	// still names this ServiceAccount to whoever catches it. So the names stay
	// dropped from plugin env above while the surface is up. The CR's own
	// spec.deployment.env is a different layer: safeSandboxEnvOverrides is an
	// allowlist and no bus name is on it, so a CR entry cannot reach this
	// container at all — the SensitiveEnvVars membership is what turns the
	// attempt into a webhook rejection instead of a silent no-op.
	//
	// Nothing here is Optional, which is the one thing the token makes
	// simpler (the bus CA bundle volume further down is, and says why): a
	// SecretKeyRef used to need Optional so an install whose bus had not
	// rendered would not roll the pod into CreateContainerConfigError against a
	// Secret that had never existed. A projected token volume has no such
	// failure — the kubelet mints it from the pod's own ServiceAccount, which
	// exists on every lineage — so the freeze the helper promises costs two
	// inert env vars and a mount.
	envVars = append(envVars,
		// The same URL every other client is handed: tls://, on the
		// Service name the bus certificate carries.
		corev1.EnvVar{
			Name:  "NATS_URL",
			Value: a2aNATSClientURL(agent),
		},
		a2aNATSCAFileEnvVar(),
		corev1.EnvVar{
			Name:  a2aBusUserEnv,
			Value: a2aAgentBusUser,
		},
	)
	// Present only when the curator is rendered, as the agent identity's curator grants are.
	envVars = append(envVars, a2aCuratorAgentEnv()...)
	if len(opts.enabledProfiles) > 0 {
		envVars = append(envVars, corev1.EnvVar{
			Name:  enabledProfilesEnvVar,
			Value: strings.Join(opts.enabledProfiles, ","),
		})
	}
	if universe := effectiveUniverseDomain(agent); isCustomUniverseDomain(universe) {
		envVars = append(envVars, corev1.EnvVar{
			Name:  agentv1alpha1.GoogleCloudUniverseDomainEnv,
			Value: universe,
		})
	}
	// The Hermes Google Chat and Slack platforms are off: the gateway holds
	// them (a2aChatArmed, a2aSlackArmed), so the agent-side callers that
	// used to `hermes send` a proactive post route it to the gateway's
	// chat.notify instead; the bus identity above is what sends it.
	// A2A_NOTIFY_CONVERSATIONS names every armed route, Chat first: a kanban
	// card's report back to the conversation it was filed in, and
	// onboarding's first report, need no home. A2A_NOTIFY_PLATFORM names the
	// armed routes whose home channel the CR sets, and is absent when none
	// is. The agent adds Slack or Chat when its projected file below names a
	// channel the gateway learned, and sends home posts to every armed route when no
	// platform has a home; the gateway keeps a home-less platform's posts for
	// the digest it posts once a channel is set (a2a/gateway/notify_refused.go).
	// The alert picks the first of those: a configured home before a learned
	// one, Chat before Slack within each. Both lists read CR
	// fields only, so a learn rolls no pod.
	notify := strings.Join(a2aNotifyHomePlatforms(agent), a2aNotifyPlatformSeparator)
	conversations := strings.Join(a2aNotifyPlatforms(agent), a2aNotifyPlatformSeparator)
	if notify != "" {
		envVars = append(envVars, corev1.EnvVar{Name: a2aNotifyPlatformEnvVar, Value: notify})
	}
	// The agent's own idea of the Slack home channel: the audit relay gates
	// its report card on knowing a channel and records it on the incident's
	// routing row. Only the CR's channel travels as env; a channel the
	// gateway learned reaches the agent through the projection file mounted
	// below (platformagent_home_channel_record.go), which the agent's readers
	// take after a non-empty env, so a learn replaces no pod. It renders
	// between the two lists, where it always has, so an upgrade that leaves
	// the values alone rolls no pod.
	if a2aSlackNotifyArmed(agent) {
		if home := a2aSlackHomeChannel(agent); home != "" {
			envVars = append(envVars, corev1.EnvVar{Name: agentSlackHomeChannelEnvVar, Value: home})
		}
	}
	if conversations != "" {
		envVars = append(envVars, corev1.EnvVar{Name: a2aNotifyConversationsEnvVar, Value: conversations})
	}
	if a2aActivityHookWanted(agent) {
		envVars = append(envVars, a2aActivitySecretEnv(agent))
	}
	envVars = append(envVars, corev1.EnvVar{
		Name:  "PATH",
		Value: "/opt/hermes/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
	})
	envVars = append(envVars, corev1.EnvVar{
		Name:  "PYTHONPATH",
		Value: "/opt/defaults/scripts",
	})
	// The memory provider's endpoint, derived from the namespace the same way the
	// model endpoint is (cfg.Model.BaseURL above) — the two are the same class of
	// value and had drifted into two mechanisms, one namespace-aware and one a
	// baked literal. The image-owned hindsight/config.json deliberately carries no
	// `api_url` so this wins: the plugin reads the file first and the environment
	// only as a fallback, so a value left in the file would silently outrank this.
	// Set unconditionally rather than gated on the provider — the variable is inert
	// unless a Hindsight-backed provider loads, and gating it would make the
	// endpoint depend on a field the CR may override to something unrelated.
	// Kanban workers are subprocesses of this container, so their platform profile
	// inherits it and needs no second copy.
	envVars = append(envVars, corev1.EnvVar{
		Name:  hindsightAPIURLEnv,
		Value: hindsightAPIURL(agent),
	})

	// The effective memory provider, for the entrypoint rather than for Hermes —
	// Hermes reads it from the rendered config.yaml. The entrypoint needs it before
	// that file is in play, to decide whether to run the one-way import that moves a
	// file-based MEMORY.md into the provider and unlinks the original. Gating that on
	// the presence of hindsight/config.json (an image-owned file, always present) meant
	// it ran for everyone, including installs that had deliberately not chosen a
	// Hindsight-backed provider. Empty here means the CR asked for no provider, which
	// is a real answer and distinct from the variable being absent.
	envVars = append(envVars, corev1.EnvVar{
		Name:  "MEMORY_PROVIDER",
		Value: resolveMemoryProvider(agent),
	})
	// The agent class's inference gateway key, once the gateway serves it: the
	// managed config's model.api_key expands it (renderConfigYAMLWith), and the
	// pod's other in-process callers read it by this name. After the plugin
	// merge, so a plugin's entry of the same name gives way (lastWinsEnv in
	// buildBaseContainers). The platform-agent container alone: the shell
	// sandbox stays keyless.
	if env, ok := opts.inferenceKeys.envVar(inferenceKeyClassAgent, agentInferenceKeyEnv); ok {
		envVars = append(envVars, env)
	}

	var runtimeClassName *string
	if agent.Spec.Deployment != nil && agent.Spec.Deployment.Availability != nil {
		runtimeClassName = agent.Spec.Deployment.Availability.RuntimeClassName
	}

	containers := buildBaseContainers(agent, image, envVars, agentPlugins, opts.imageVolumeSupported, droppedVolumes)

	// The API authenticator is a NATIVE SIDECAR -- an init container carrying
	// restartPolicy: Always -- and not an ordinary container.
	//
	// It owns port 8643, which the Service targets, and it shares a network
	// namespace with the agent container. As an ordinary container the two started
	// in parallel and raced for the bind, and a pod where the listener lost left
	// the Service routing to nothing. Reproduced on a live cluster on 10 August,
	// when the credential runtime still ran in this container and the agent could
	// take the port deliberately by binding 0.0.0.0:8643 out of its own shell.
	// That deliberate version is gone with the shell -- code the agent runs
	// executes in the sandbox pod now -- but the startup race between two
	// containers of this pod is not, and the ordering below is what settles it.
	//
	// Note what the kubelet actually waits for: the sidecar having STARTED, plus
	// its startupProbe if it declares one. This container declares only a
	// readinessProbe, which gates pod readiness and gates nothing about app
	// container startup -- so the guarantee is ordering of process creation, not
	// "the listener has bound 8643". That is a much smaller window than two
	// containers racing from the same instant, and it is not zero. Give this
	// container a startupProbe on 8643 if the remaining window ever matters.
	//
	// This is also the ordering the pod needs for its own sake: every call into
	// the Hermes API arrives through this listener, so an agent that starts first
	// is an agent nothing can reach.
	//
	// Requires Kubernetes 1.29+. SidecarContainers is beta and on by default there;
	// it went GA in 1.33 and was alpha (off) in 1.28. 1.29 is the floor because that
	// is where restartPolicy on an init container starts being honoured without a
	// feature gate.
	//
	// On 1.28 the install fails fast rather than degrading: dropDisabledFields
	// strips restartPolicy, which leaves an ordinary init container still
	// declaring the readinessProbe buildAgentAPIAuthSidecar sets, and
	// validateInitContainers does not permit probes without restartPolicy:
	// Always. So the API server rejects the pod template and the operator's
	// apply fails -- nothing is created, nothing hangs, and there is no window
	// where the listener is running without sidecar semantics.
	// charts/kube-agents/Chart.yaml pins the same floor, so Helm refuses the
	// install before it gets that far.
	//
	// None of that applies once the credential runtime leaves this Pod, which
	// two independent switches can do. There is then no shared network namespace
	// and so no bind to race for, and what stays behind is the front door for the
	// agent's own API, which cannot follow the runtime across the Pod boundary.
	//
	// buildAgentAPIAuthSidecar stays because it hosts the k8s-event-watcher as
	// well as the front door, and the watcher posts to the Session KV server on
	// this Pod's loopback with nowhere else to deliver.
	initContainers = append(initContainers, asNativeSidecar(buildAgentAPIAuthSidecarFor(agent, homeDir, opts.autopilot)))
	// The agent reaches the runtime over the network now, so it has to present a
	// token to be served.
	mountIntoContainer(containers, "platform-agent", corev1.VolumeMount{
		Name: agentCredentialProxyTokenVolume, MountPath: credentialProxyTokenMountPath, ReadOnly: true,
	})
	// The bus credential, under `next` only. Into the agent container alone and
	// never into a sidecar: the pod's ServiceAccount is what the callout
	// resolves, so a sidecar holding this token would be a second workload
	// wearing the agent's identity, and the split A5 made would be undone by a
	// volumeMount. The bridge sidecar authenticates with its own password for
	// exactly that reason — see bridgeIdentity.
	mountIntoContainer(containers, "platform-agent", a2aBusTokenVolumeMount())
	// The bus CA, which, unlike the token, the bridge sidecar inherits
	// from this container: trusting the bus is not an identity.
	mountIntoContainer(containers, "platform-agent", a2aNATSCABundleMount())
	// The bridge, rendered from the finished agent container (every mount
	// above included, the bus token then dropped) when the CR declares none
	// of its own, from the first render (a2aBridgeInPod). It takes the executor environment every task-executing
	// sidecar gets, like a declared bridge does. See platformagent_a2a_bridge.go.
	if a2aBridgeInPod(agent) {
		for _, c := range containers {
			if c.Name == a2aAgentContainerName {
				sidecars = append(sidecars, a2aExecutorSidecarEnv([]corev1.Container{buildA2ABridgeContainer(agent, c)})...)
				break
			}
		}
	}

	defaultAnnotations := map[string]string{
		"kubeagents.x-k8s.io/config-hash":            configHash,
		"kubeagents.x-k8s.io/fluent-bit-config-hash": fluentBitHash,
		"kubeagents.x-k8s.io/settings-config-hash":   settingsConfigHash,
		"kubeagents.x-k8s.io/proxy-policy-hash":      policyHash,
	}

	if len(sidecars) > 0 {
		containers = append(containers, sidecars...)
	}

	volumes := buildDefaultVolumes(agent)
	for _, plugin := range agentPlugins {
		if opts.imageVolumeSupported {
			pullPolicy := corev1.PullIfNotPresent
			if plugin.Spec.ImagePullPolicy != nil {
				pullPolicy = *plugin.Spec.ImagePullPolicy
			}
			volumes = append(volumes, corev1.Volume{
				Name: buildPluginVolumeName(plugin.Name),
				VolumeSource: corev1.VolumeSource{
					Image: &corev1.ImageVolumeSource{
						Reference:  plugin.Spec.Image,
						PullPolicy: pullPolicy,
					},
				},
			})
		} else {
			// On clusters without ImageVolumeSource support (GKE Autopilot or GKE Standard < 1.35),
			// back the plugin mount with an emptyDir populated by the stage-<plugin> init container.
			volumes = append(volumes, corev1.Volume{
				Name: buildPluginVolumeName(plugin.Name),
				VolumeSource: corev1.VolumeSource{
					EmptyDir: &corev1.EmptyDirVolumeSource{SizeLimit: ptr.To(resource.MustParse(pluginStagingSizeLimit))},
				},
			})
		}
	}
	if !opts.imageVolumeSupported && len(agentPlugins) > 0 && opts.stagerImage != "" {
		volumes = append(volumes, profilepod.StagerVolume())
	}
	volumes = append(volumes, buildCustomStorageVolumes(agent, attachedPluginVols)...)
	// The credential runtime's volumes go with it into its own Pod. The
	// event-watcher pair stays, because buildAgentAPIAuthSidecar still hosts the
	// watcher here, and so does the token the agent presents across the network.
	volumes = append(volumes, buildAgentAPIAuthVolumes(agent)...)
	volumes = append(volumes, buildAgentCredentialProxyTokenVolume())
	volumes = append(volumes, buildWatcherTokenVolume())
	if triageWatcherSubmitEnabled(agent) {
		// The watchers' bus token, for agent-api-auth alone
		// (platformagent_triage_watchers.go).
		volumes = append(volumes, buildTriageWatchersBusTokenVolume())
	}
	if a2aHomeChannelProjected(agent) {
		// The home-channel projection (platformagent_home_channel_record.go):
		// Optional and out of the pod-template hashes, so its content rolls
		// no pod; the agent's readers follow the file within a kubelet sync.
		volumes = append(volumes, homeChannelProjectionVolume(agent))
	}
	if scheduleDestinationsMounted(agent) {
		// The schedule destinations table, for the bridge sidecar alone
		// (platformagent_schedule_destinations.go). In the pod whether the
		// operator renders the bridge or the CR declares its own, as the
		// home-channel projection is, so a declared bridge can mount it by name.
		volumes = append(volumes, scheduleDestinationsVolume(agent))
	}
	volumes = append(volumes, a2aBusTokenVolumeSource())
	// Optional here and only here: on a first pass the bus, and so the
	// bundle, may not have rendered yet, and a required ConfigMap volume
	// would hold the agent pod in ContainerCreating for a bus it cannot use
	// anyway.
	ca := a2aNATSCABundleVolume(agent)
	ca.ConfigMap.Optional = ptr.To(true)
	volumes = append(volumes, ca)
	if len(sidecarVolumes) > 0 {
		volumes = append(volumes, sidecarVolumes...)
	}
	if len(extraVolumes) > 0 {
		volumes = append(volumes, extraVolumes...)
	}
	volumes = append(volumes, shellSandboxVolumes...)

	var affinity *corev1.Affinity
	var nodeSelector map[string]string
	var tolerations []corev1.Toleration

	if agent.Spec.Deployment != nil && agent.Spec.Deployment.Availability != nil {
		affinity = agent.Spec.Deployment.Availability.Affinity
		nodeSelector = agent.Spec.Deployment.Availability.NodeSelector
		tolerations = agent.Spec.Deployment.Availability.Tolerations
	}

	// The recommended labels are set here as well as on the workload, so the
	// pods themselves are selectable. "app" stays out of commonLabels because
	// the Deployment and StatefulSet selectors match on it and selectors are
	// immutable once created.
	podLabels := commonLabels(agent)
	podLabels["app"] = agent.Name + "-gateway"
	// At one replica the pod is the gateway: no election runs and nothing
	// would stamp the leader label, so the template carries it, and the one
	// pod reads as the leader to everything that selects on the label (the
	// chart's PodMonitoring for the chat listener, the usage poller). Above
	// one replica the label is leader_elect.py's to stamp and clear, so the
	// template leaves it off.
	if replicas <= 1 {
		podLabels[gatewayLeaderLabel] = gatewayLeaderLabelValue
	}
	// No kubeagents.x-k8s.io/has-credential-proxy label. That is what
	// github-token-minter's NetworkPolicy admits on 8080, and this Pod has no
	// caller for the minter: the credential runtime is in a Pod of its own and
	// carries the label there, and nothing left here can form the call.

	return corev1.PodTemplateSpec{
		ObjectMeta: metav1.ObjectMeta{
			Labels:      podLabels,
			Annotations: mergeAnnotations(defaultAnnotations, podAnnotations),
		},
		Spec: corev1.PodSpec{
			// ndots:3, see brokerCallerPodDNSConfig: the relay clients here
			// dial the broker by its 4-dot Service name.
			DNSConfig: brokerCallerPodDNSConfig(),
			// No ShareProcessNamespace, and under mode: next the field is
			// load-bearing rather than a default. The agent container holds
			// the A2A bus credential — since A5 not as NATS_PASSWORD in its
			// env but as the projected token file at a2aBusTokenPath — and a
			// Pod that shares its process namespace hands every container's
			// /proc/<pid> to every other container in it,
			// spec.deployment.sidecars entries among them. That reaches the
			// file as well as the environment: /proc/<pid>/environ for an env
			// var, /proc/<pid>/root for anything the process has mounted, and
			// every container in this Pod runs as the same UID (see
			// RunAsUser below), so the DAC check that would otherwise stop it
			// passes. Moving the credential out of `env` narrowed which CR
			// fields can reach it; it did not weaken this. The weaker reason
			// also applies:
			// the next container added here should not inherit a shared
			// namespace by default. Do not set this field on the strength of
			// that weaker reason alone.
			// See docs/security-requirements.md.
			RuntimeClassName: runtimeClassName,
			InitContainers:   initContainers,
			// Pod-scoped, so it covers the agent, both operator-injected sidecars,
			// anything in spec.deployment.sidecars/initContainers, and the OCI image
			// volumes AgentPlugins mount. nil when nothing is configured, which is
			// what keeps a default install's pod template byte-identical.
			ImagePullSecrets:             resolveImagePullSecrets(agent.Spec.Deployment),
			ServiceAccountName:           saName,
			AutomountServiceAccountToken: ptr.To(false),
			// See gatewayTerminationGracePeriodSeconds: covers the gateway's
			// own cron drain and cleanup reserve before the kubelet SIGKILLs.
			TerminationGracePeriodSeconds: ptr.To(gatewayTerminationGracePeriodSeconds),
			SecurityContext: &corev1.PodSecurityContext{
				FSGroup: ptr.To(agentFSGroup),
				// Every container in this Pod runs as the agent image's user.
				RunAsUser:      ptr.To(sandboxUID),
				RunAsGroup:     ptr.To(agentFSGroup),
				RunAsNonRoot:   ptr.To(true),
				SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
			},
			Affinity:     affinity,
			NodeSelector: nodeSelector,
			Tolerations:  tolerations,
			Containers:   containers,
			Volumes:      volumes,
		},
	}
}

// gatewayProgressDeadlineSeconds is the ceiling over every rollout wait on the
// gateway Deployment, and it has to outlast both of the budgets under it:
//
//	startupProbe budget  <  rollout gate  <  progressDeadlineSeconds
//
// Past the deadline the Deployment reports ProgressDeadlineExceeded and any
// caller's wait returns early however long it asked for, so a gate raised above
// this number buys nothing. Kubernetes defaults it to 600s, which is *below*
// the 905s cold boot the startup probe already sanctions (the agentAPIStartupProbe*
// constants at the top of this file) — the kubelet is
// told to tolerate a boot the Deployment gives up on. 1800s clears the 1500s
// deploy gate in upgrade.sh. hindsight-api
// carries an explicit 900 for the same reason; see tests/test_hindsight_probes.py.
const gatewayProgressDeadlineSeconds int32 = 1800

// gatewayTerminationGracePeriodSeconds is how long the kubelet waits between
// SIGTERM and SIGKILL for a gateway pod. Kubernetes defaults it to 30s, which
// is shorter than the gateway's own stop path: on SIGTERM, stop() waits up to
// agent.cron_drain_timeout (30s by default) for an in-flight cron run, then
// keeps a 10s cleanup reserve to interrupt agents, kill tool subprocesses,
// mark jobs and disconnect adapters. Hermes sizes its own systemd unit for the
// same path at a 60s TimeoutStopSec floor (gateway/restart.py:
// SYSTEMD_TIMEOUT_STOP_SEC_FLOOR). Under 30s a SIGTERM that arrives while a
// cron job runs is followed by SIGKILL during cleanup, and the job stays at
// last_status=running instead of being recorded as interrupted.
//
// The cost on an idle gateway is nothing: the pod exits as soon as stop()
// returns (0.18s on 2026-10-17, ka-webconsole-pr2321), so a Recreate rollout
// is not lengthened. The grace period only extends shutdown when there is
// work to drain.
const gatewayTerminationGracePeriodSeconds int64 = 60

// buildDeployment generates the Deployment manifest for the agent payload
func buildDeployment(agent *agentv1alpha1.PlatformAgent, configHash, fluentBitHash, settingsConfigHash, policyHash string, agentPlugins []*agentv1alpha1.AgentPlugin, opts renderOptions) *appsv1.Deployment {
	replicas, strategy := resolveDeploymentReplicasAndStrategy(agent.Spec.Deployment)
	podTemplate := buildPodTemplateSpec(agent, configHash, fluentBitHash, settingsConfigHash, policyHash, agentPlugins, opts)
	progressDeadline := gatewayProgressDeadlineSeconds

	// Mirrors the pod template's labels.
	workloadLabels := map[string]string{"app": agent.Name + "-gateway"}

	return &appsv1.Deployment{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "apps/v1",
			Kind:       "Deployment",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      agent.Name + "-gateway",
			Namespace: agent.Namespace,
			Labels:    workloadLabels,
		},
		Spec: appsv1.DeploymentSpec{
			Replicas:                &replicas,
			Strategy:                strategy,
			ProgressDeadlineSeconds: &progressDeadline,
			Selector: &metav1.LabelSelector{
				MatchLabels: map[string]string{
					"app": agent.Name + "-gateway",
				},
			},
			Template: podTemplate,
		},
	}
}

// buildStatefulSet generates the StatefulSet manifest for PlatformAgent when RWO custom storage is used with multiple replicas
func buildStatefulSet(agent *agentv1alpha1.PlatformAgent, configHash, fluentBitHash, settingsConfigHash, policyHash string, agentPlugins []*agentv1alpha1.AgentPlugin, opts renderOptions) *appsv1.StatefulSet {
	replicas, _ := resolveDeploymentReplicasAndStrategy(agent.Spec.Deployment)
	podTemplate := buildPodTemplateSpec(agent, configHash, fluentBitHash, settingsConfigHash, policyHash, agentPlugins, opts)
	vcts := buildRWOVolumeClaimTemplates(agent)

	return &appsv1.StatefulSet{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "apps/v1",
			Kind:       "StatefulSet",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      agent.Name + "-gateway",
			Namespace: agent.Namespace,
			Labels: map[string]string{
				"app": agent.Name + "-gateway",
			},
		},
		Spec: appsv1.StatefulSetSpec{
			Replicas:    &replicas,
			ServiceName: agent.Name,
			Selector: &metav1.LabelSelector{
				MatchLabels: map[string]string{
					"app": agent.Name + "-gateway",
				},
			},
			Template:             podTemplate,
			VolumeClaimTemplates: vcts,
		},
	}
}

// buildDefaultVolumeMounts generates default volume mounts for PlatformAgent
func buildDefaultVolumeMounts(homeDir string) []corev1.VolumeMount {
	return []corev1.VolumeMount{
		{
			Name:      "platform-agent-data-vol",
			MountPath: homeDir,
		},
		{
			Name:      "platform-agent-config-vol",
			MountPath: fmt.Sprintf("%s/leader_elect.py", homeDir),
			SubPath:   "leader_elect.py",
		},
		// config.yaml is deliberately NOT mounted here. A subPath mount is a read-only
		// mount POINT, and this is the one file the running agent writes to — `/sethome`
		// persisting a home channel, the monitoring policy minting an install id, saved
		// slash-command preferences. Mounting it made every one of those fail with
		// EACCES. The operator's rendering reaches the agent as the managed scope below
		// instead, which wins at load without the file ever being written.
		{
			// Directory mount, never subPath: a subPath does not receive kubelet
			// ConfigMap updates, and managed_scope.py caches on (mtime, size) — so as a
			// directory a CR edit re-pins live, without a restart.
			Name:      managedVolumeName,
			MountPath: managedScopeDir,
			ReadOnly:  true,
		},
		{
			// The scope declaration, read by cluster_agent_reconcile.py through
			// scopeFileEnvKey. A directory mount for the same reason as the managed scope:
			// a CR edit reaches the file without a restart, and the pod rolls anyway
			// because the key lives in the hashed ConfigMap.
			Name:      scopeVolumeName,
			MountPath: scopeDir,
			ReadOnly:  true,
		},
		{
			// Whole-ConfigMap directory mount so docker-entrypoint.sh can glob the
			// per-profile overlays without the operator having to enumerate them as
			// individual subPath mounts. Read-only and outside $HERMES_HOME so it
			// cannot shadow anything the agent writes.
			Name:      "platform-agent-config-vol",
			MountPath: profileOverlayDir,
			ReadOnly:  true,
		},
		{
			Name:      "settings-volume",
			MountPath: path.Join(homeDir, settingsFileName),
			SubPath:   settingsFileName,
			ReadOnly:  true,
		},
		{
			Name:      "system-metadata",
			MountPath: path.Dir(sessionKVDBPath),
			SubPath:   "session",
		},
		{
			// Directory mount, never subPath: a subPath does not receive kubelet
			// ConfigMap updates. As a mounted directory, updates to managed repos
			// in the ConfigMap are automatically synced live by the kubelet without
			// restarting the agent pod.
			Name:      gitopsStateVolumeName,
			MountPath: gitopsStateDir,
			ReadOnly:  true,
		},
		{
			// The one writable path outside the PVC, and the reason
			// readOnlyRootFilesystem is survivable here: docker-entrypoint.sh runs
			// four hermes invocations with HOME=/tmp before the agent starts, and
			// the image is otherwise root-owned against a runtime UID of 10000.
			Name:      tmpScratchVolumeName,
			MountPath: "/tmp",
		},
	}
}

// dropTmpScratchIfClaimed removes the operator's /tmp mount when the CR already mounts
// something there via storages or extraVolumeMounts.
//
// Those are appended to the defaults without deduplication, and the API server rejects a
// Pod spec with two mounts on one mountPath. So without this the /tmp mount added above
// would not merely be redundant on such a CR, it would make the Deployment unappliable and
// stop reconciliation dead — on an upgrade, for a field the user set before /tmp was a
// path the operator had any opinion about. Mounting scratch space at /tmp is exactly what
// someone would have done while the root filesystem was still writable and there was no
// other writable path outside the PVC, which is what makes this worth handling rather than
// rejecting.
//
// The user's mount wins, deliberately: it is the one that predates this, and overriding it
// would be a silent behaviour change on upgrade. If they mounted something read-only there
// the agent will fail to start — but it would have failed the same way before this change,
// since the entrypoint has always needed a writable /tmp.
//
// Narrow on purpose: it detects the collision by cleaned mountPath but removes the default
// by volume name, and only ever for /tmp. The general form — drop every default whose
// cleaned path a user mount claims — is the same amount of code and would cover the next
// default the operator adds. It would also silently drop the data PVC mount if a CR set
// homeDir to a path the defaults use, turning a Deployment the API server rejects outright
// into an agent that comes up with no persistent home. A rejected Deployment is the better
// failure of the two, so the generalisation waits for a second path that actually needs it.
func dropTmpScratchIfClaimed(defaults, userMounts []corev1.VolumeMount) []corev1.VolumeMount {
	claimed := false
	for _, m := range userMounts {
		if path.Clean(m.MountPath) == "/tmp" {
			claimed = true
			break
		}
	}
	if !claimed {
		return defaults
	}
	kept := make([]corev1.VolumeMount, 0, len(defaults))
	for _, m := range defaults {
		if m.Name != tmpScratchVolumeName {
			kept = append(kept, m)
		}
	}
	return kept
}

// hardenedSecurityContext is the container hardening every container the operator builds
// carries: no privilege escalation, no capabilities, and a root filesystem the process
// cannot write to.
//
// One helper rather than a literal per container, because the alternative has already
// failed. The same three fields were written out five times, and three of the five had
// silently drifted to two of them — the read-only root was on the credential sidecar and
// the cleanup init container and on neither agent container nor the log shipper, which is
// the gap this function was introduced to close (RUNTIME-007). Nothing failed while that
// was true. A container added from here on gets the block by construction, and
// TestEveryContainerHasAHardenedSecurityContext fails if one is built without it.
//
// Anything a container needs on top — a different user, a writable path — belongs on that
// container, not here. This is the floor, not the whole context.
//
// The working directory is one of those, and it is the one that has bitten us. An image's
// WORKDIR is chosen for the user that image expects, so a render that overrides the user
// owns the working directory too. #1259: the A2A provision container runs natsio/nats-box
// as UID 1000, the image ships WORKDIR /root with no USER because it expects to be root,
// and every provisioning run died on "stat .: permission denied" — a healthy bus with no
// streams and nothing in the render to blame, because the render was right and the kubelet
// was the one refusing. Check the image's WORKDIR against the UID the pod imposes, and set
// WorkingDir explicitly when they disagree.
func hardenedSecurityContext() *corev1.SecurityContext {
	return &corev1.SecurityContext{
		AllowPrivilegeEscalation: ptr.To(false),
		ReadOnlyRootFilesystem:   ptr.To(true),
		Capabilities:             &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}},
	}
}

// mountsPluginUnderHome reports whether a plugin is mounted inside the data PVC:
// a default-profile plugin, at <home>/plugins/<name> (pluginMountPath).
func mountsPluginUnderHome(agentPlugins []*agentv1alpha1.AgentPlugin) bool {
	for _, plugin := range agentPlugins {
		if plugin.Spec.TargetProfile == "" {
			return true
		}
	}
	return false
}

// buildSandboxCredentialCleanup builds the first init container of the agent pod.
//
// makePluginsDir also has it make <home>/plugins. With a plugin mounted at
// <home>/plugins/<name>, the container runtime makes the mount point and each
// missing parent as root when it creates the agent container. On a new data
// volume that left <home>/plugins root-owned with no group write, so the
// entrypoint could not copy the image's plugins into it, and the agent ran
// without them until a later pod's fsGroup pass repaired the folder. Made
// here first, as the agent's user, the folder is the agent's, and the runtime
// makes only the mount point.
func buildSandboxCredentialCleanup(image string, pullPolicy corev1.PullPolicy, makePluginsDir bool) corev1.Container {
	script := `rm -rf -- \
  /workspace/home/.config/gcloud \
  /workspace/home/.config/gh \
  /workspace/home/.aws/credentials \
  /workspace/home/.aws/cli/cache \
  /workspace/home/.aws/sso/cache \
  /workspace/home/.azure \
  /workspace/home/.docker/config.json \
  /workspace/home/.git-credentials \
  /workspace/home/.hermes/.env \
  /workspace/home/.kube/config \
  /workspace/home/.netrc \
  /workspace/home/.npmrc \
  /workspace/home/.pypirc`
	if makePluginsDir {
		script += "\n" + sandboxCleanupPluginsDirScript
	}
	return corev1.Container{
		Name:            sandboxCredentialCleanupContainerName,
		Image:           image,
		ImagePullPolicy: pullPolicy,
		Command:         []string{"sh", "-ec"},
		Args:            []string{script},
		VolumeMounts:    []corev1.VolumeMount{{Name: "platform-agent-data-vol", MountPath: "/workspace"}},
		SecurityContext: hardenedSecurityContext(),
		Resources: corev1.ResourceRequirements{
			Limits: corev1.ResourceList{
				corev1.ResourceCPU:    resource.MustParse("200m"),
				corev1.ResourceMemory: resource.MustParse("256Mi"),
			},
			Requests: corev1.ResourceList{
				corev1.ResourceCPU:    resource.MustParse("100m"),
				corev1.ResourceMemory: resource.MustParse("128Mi"),
			},
		},
	}
}

// scopedSAPoolKey is the ConfigMap key, and the basename the broker mounts it
// under. It rides in the credential-proxy policy ConfigMap rather than one of
// its own, for a reason worth keeping: that ConfigMap is already hashed into
// the Pod template annotation, so a change to the mapping rolls the broker.
// The broker reads this file once at startup and refuses to serve if it is
// unusable, so a mapping change that did not restart it would take effect at
// the next unrelated restart — which is the kind of delay nobody debugs.
const scopedSAPoolKey = "scoped-sa-pool.json"

const scopedSAPoolMountPath = "/etc/credential-proxy/" + scopedSAPoolKey

// scopedSAPoolVersion is the pool-file format the broker's `parse_pool`
// accepts. Version 2 keys each member on the bare project id; version 1
// carried a cluster tuple, and the broker refuses it by name rather than
// matching nothing, so a stale operator against a new broker is a startup
// error that says "version 2" instead of a refusal on every request.
const scopedSAPoolVersion = 2

// scopedSAPoolJSON renders the mapping the broker consumes, or "" when the
// pool is not armed.
//
// Keyed on `enabled`, not on the list: a non-empty list with the pool off
// renders nothing, so a file nothing reads is never written, and an armed
// pool with an empty list (which admission refuses, but a CR applied before
// the rule or with validation off still reaches here) renders the empty
// document rather than nothing. The three things that have to agree — flag,
// ConfigMap key, SubPath mount — then agree on every shape, and the failure
// an empty armed pool produces is the broker's own "empty pool" refusal,
// which names the cause, rather than a SubPath on a missing key, which
// does not.
//
// Sorted by projectId. The CR is a list and Kubernetes preserves its order,
// so an operator reordering two entries would otherwise rewrite the ConfigMap,
// change its hash and roll the broker for no change in meaning. Byte order is
// what `sort(keys(...))` in the Terraform composition and `sorted()` in the
// broker produce, so all three renderings of the list agree.
//
// No error return, because there is no failure to report: the document is a
// struct of strings and ints, which json.Marshal cannot fail on. An error
// return here would have to be either swallowed or propagated through a builder
// that has nowhere to put it, and a swallowed one would leave the broker armed
// by its environment variable with no mapping file to read.
func scopedSAPoolJSON(agent *agentv1alpha1.PlatformAgent) string {
	if !scopedSAPoolEnabled(agent) {
		return ""
	}
	type entry struct {
		ProjectID           string `json:"projectId"`
		ServiceAccountEmail string `json:"serviceAccountEmail"`
	}
	members := agent.Spec.Security.ScopedServiceAccountPool.ServiceAccounts
	entries := make([]entry, 0, len(members))
	for _, account := range members {
		entries = append(entries, entry{
			ProjectID:           account.ProjectID,
			ServiceAccountEmail: account.ServiceAccountEmail,
		})
	}
	sort.Slice(entries, func(i, j int) bool {
		return entries[i].ProjectID < entries[j].ProjectID
	})
	document, _ := json.Marshal(struct {
		Version         int     `json:"version"`
		ServiceAccounts []entry `json:"serviceAccounts"`
	}{Version: scopedSAPoolVersion, ServiceAccounts: entries})
	return string(document)
}

// scopedSAPoolEnabled is the arming rule: the explicit switch, and only the
// switch. The list arms nothing on its own (see ScopedServiceAccountPool on
// the CRD for why), and declaring a project in spec.scope arms nothing either.
func scopedSAPoolEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	return agent.Spec.Security != nil &&
		agent.Spec.Security.ScopedServiceAccountPool != nil &&
		agent.Spec.Security.ScopedServiceAccountPool.Enabled
}

func buildCredentialProxyPolicyConfigMap(agent *agentv1alpha1.PlatformAgent) *corev1.ConfigMap {
	data := map[string]string{"policy.json": credentialProxyPolicyJSON}
	if pool := scopedSAPoolJSON(agent); pool != "" {
		data[scopedSAPoolKey] = pool
	}
	if forges := vcsForgesJSON(agent); forges != "" {
		data[vcsForgesKey] = forges
	}
	if billing := billingExportJSON(agent); billing != "" {
		data[billingExportKey] = billing
	}
	if servers := externalMCPServersJSON(agent); servers != "" {
		data[externalMCPServersKey] = servers
	}
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      agent.Name + "-credential-proxy-policy",
			Namespace: agent.Namespace,
		},
		Data: data,
	}
}

// resolveHarnessClusterName names the cluster the agent itself runs on.
func resolveHarnessClusterName(agent *agentv1alpha1.PlatformAgent) string {
	if agent.Spec.Harness != nil && agent.Spec.Harness.ClusterName != "" {
		return agent.Spec.Harness.ClusterName
	}
	return "platform-agent-host"
}

// eventWatcherEnabled reports whether the credential sidecar should start the
// k8s-event-watcher. Absent means started: the watcher is how a fleet notices its
// own incidents, so an install that never mentions the field must keep watching,
// and only an explicit false turns it off. The CRD's own default=true covers the
// case where the object is written without its `enabled` key; this covers the case
// where the object is not written at all, which is every install today.
func eventWatcherEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	if harness := agent.Spec.Harness; harness != nil && harness.EventWatcher != nil && harness.EventWatcher.Enabled != nil {
		return *harness.EventWatcher.Enabled
	}
	return true
}

// driftDetectorEnabled reports whether the credential sidecar should start the
// drift-detector. Absent means not started — the mirror image of
// eventWatcherEnabled above, because drift detection reads a Pub/Sub subscription
// that only exists where the drift-pubsub Terraform module was applied.
//
// The harness triple is part of the condition rather than a validation reported
// elsewhere. The detector requires --project; --cluster-name requires
// --cluster-location; and, where its in-cluster probe can reach the metadata server
// (not inside the gateway, where the probe times out and the triple is taken on
// trust), it checks that name against the cluster its credentials actually reach,
// exiting on a mismatch. An install that asks for the detector
// without naming its cluster would therefore get a restart loop for as long as the
// pod lives, so the operator reports it as off and leaves the pod quiet.
//
// Populated is not sufficient for projectId, which is why isProjectNumber is here
// and not only a non-empty check. The detector refuses an all-digits --project
// outright (looksLikeProjectNumber in cmd/drift-detector/main.go), because the
// join matches it against each audit record's project_id, which is always the ID;
// start-services.sh always passes --in-cluster, which is what keys that refusal,
// so it is always reachable. Nothing else reading the triple
// minds a number -- the gcloud bootstrap in buildCredentialProxyEnv takes one, and
// so do GKE_PROJECT_ID and KUBE_CONTEXT_NAME -- so an install can carry a numeric
// projectId, be healthy in every other respect, and get the restart loop the
// paragraph above says this gate prevents. The check belongs here rather than as a
// CRD pattern on HarnessSpec.ProjectID: that field predates the detector and is
// shared by those other consumers, so constraining it would reject configurations
// that work today for everything except this one sidecar.
//
// The zone-versus-region mismatch is the other half of this class and is not
// covered, deliberately: deciding whether a location is the one the cluster
// actually reports needs a GKE API call per reconcile. This half needs no call.
func driftDetectorEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	harness := agent.Spec.Harness
	if harness == nil || harness.DriftDetector == nil || harness.DriftDetector.Enabled == nil {
		return false
	}
	if !*harness.DriftDetector.Enabled {
		return false
	}
	if isProjectNumber(harness.ProjectID) {
		return false
	}
	return harness.ProjectID != "" && harness.Location != "" && harness.ClusterName != ""
}

// driftDetectorRequested reports whether the CR sets driftDetector.enabled: true,
// whether or not the operator can honour it.
func driftDetectorRequested(agent *agentv1alpha1.PlatformAgent) bool {
	harness := agent.Spec.Harness
	return harness != nil && harness.DriftDetector != nil && harness.DriftDetector.Enabled != nil && *harness.DriftDetector.Enabled
}

// driftDetectorNotHonoured says why a driftDetector.enabled: true is turned off
// by the gate above, naming the fields to fix, or "" when it is honoured or was
// not asked for. It restates driftDetectorEnabled's rule rather than replacing
// it, because tests/test_install_script.py holds install.sh's copy of that
// function to its text; TestADriftDetectorTheOperatorTurnsOffIsAnEventOnTheCR
// holds the two Go functions to the same answer on every refusal. The reconciler writes it as a Warning Event
// (recordDriftDetectorNotHonoured, #1933): without it the field is silently
// ignored, because start-services.sh's disabled branch is quiet on purpose.
func driftDetectorNotHonoured(agent *agentv1alpha1.PlatformAgent) string {
	if !driftDetectorRequested(agent) {
		return ""
	}
	harness := agent.Spec.Harness
	var problems, missing []string
	if harness.ProjectID == "" {
		missing = append(missing, "spec.harness.projectId")
	}
	if harness.Location == "" {
		missing = append(missing, "spec.harness.location")
	}
	if harness.ClusterName == "" {
		missing = append(missing, "spec.harness.clusterName")
	}
	// Every problem in one message, so fixing the first does not uncover a second.
	if len(missing) > 0 {
		problems = append(problems, fmt.Sprintf("%s must be set (the detector checks the cluster it is named "+
			"against the one its credentials reach and exits on a mismatch)", strings.Join(missing, ", ")))
	}
	if isProjectNumber(harness.ProjectID) {
		problems = append(problems, fmt.Sprintf("spec.harness.projectId %q is a project number and must be the "+
			"project ID (audit records carry the ID, so a number matches none of them)", harness.ProjectID))
	}
	if len(problems) == 0 {
		return ""
	}
	return "spec.harness.driftDetector.enabled is true but the drift detector is not started: " +
		strings.Join(problems, "; ") + "."
}

// isProjectNumber reports whether a project was given as a project number rather
// than a project ID. Mirrors looksLikeProjectNumber in cmd/drift-detector/main.go.
func isProjectNumber(project string) bool {
	return project != "" && strings.TrimLeft(project, driftDetectorProjectNumberDigits) == ""
}

// driftDetectorSubscription and driftDetectorGitopsManagers read their fields
// without a nil check at every call site. Both are empty by default and the
// detector treats empty as "use my own default" and "claim no reconciliation"
// respectively, so an absent block and an unset field mean the same thing.
func driftDetectorSubscription(agent *agentv1alpha1.PlatformAgent) string {
	if harness := agent.Spec.Harness; harness != nil && harness.DriftDetector != nil {
		return harness.DriftDetector.Subscription
	}
	return ""
}

func driftDetectorGitopsManagers(agent *agentv1alpha1.PlatformAgent) string {
	if harness := agent.Spec.Harness; harness != nil && harness.DriftDetector != nil {
		return harness.DriftDetector.GitopsManagers
	}
	return ""
}

// driftDetectorOwnRelease names the Helm release that rendered this
// PlatformAgent, as <namespace>/<name>, or "" when the CR does not carry both
// of Helm's annotations (a kustomize or hand install) or either is not a name.
// The detector refuses to start on a malformed value, so one is never passed.
func driftDetectorOwnRelease(agent *agentv1alpha1.PlatformAgent) string {
	namespace := agent.Annotations[helmReleaseNamespaceAnnotation]
	name := agent.Annotations[helmReleaseNameAnnotation]
	if len(validation.IsDNS1123Label(namespace)) > 0 || len(validation.IsDNS1123Subdomain(name)) > 0 {
		return ""
	}
	return namespace + driftDetectorOwnReleaseSeparator + name
}

// driftDetectorHarness returns the project, location and cluster name the detector
// is given, empty when the harness does not name them.
//
// Deliberately not resolveHarnessClusterName, whose "platform-agent-host" fallback
// exists so the watcher always has a label to put on a payload. The detector does
// not label with this value, it verifies against it: handed a made-up name it would
// find the credentials reach a differently-named cluster and stop. An empty string
// is the honest answer, and driftDetectorEnabled has already refused to start the
// detector by the time one can occur.
func driftDetectorHarness(agent *agentv1alpha1.PlatformAgent) (project, location, clusterName string) {
	if harness := agent.Spec.Harness; harness != nil {
		return harness.ProjectID, harness.Location, harness.ClusterName
	}
	return "", "", ""
}

// asNativeSidecar converts a container into a Kubernetes native sidecar: an init
// container that never exits and that the kubelet keeps running for the life of
// the pod.
//
// The distinction that matters here is ordering. App containers do not start
// until every native sidecar has started, which is what lets a listener claim
// its ports before the containers that share the namespace exist to contest
// them. See buildPodTemplateSpec for what "has started" does and does not
// guarantee.
//
// A native sidecar also needs a restart policy of its own. Without it the
// kubelet treats the container as an ordinary init container and waits for it to
// exit, which a long-running listener never does. For this container the failure
// arrives earlier than that: it declares a readinessProbe, which an init
// container may not have unless it is restartable, so the API server rejects the
// pod template rather than admitting one that would stall.
func asNativeSidecar(c corev1.Container) corev1.Container {
	c.RestartPolicy = ptr.To(corev1.ContainerRestartPolicyAlways)
	return c
}

// resolveAgentAPIAuthResources merges the CR's spec.deployment.agentAPIAuth
// override over the tier's row (agentAPIAuthTierResourcesFor; the small row is
// the operator's defaults), one key at a time, so a CR that sets only
// limits.memory keeps every other figure of the row. A nil override on the
// small row returns the defaults unchanged, which the goldens and the chart's
// quota preflight carry. ValidateAgentAPIAuthResources reads the same merged
// result.
func resolveAgentAPIAuthResources(deployment *agentv1alpha1.DeploymentSpec, tier sizingTier) corev1.ResourceRequirements {
	return resolveAgentAPIAuthResourcesFor(deployment, false, tier)
}

func resolveAgentAPIAuthResourcesFor(deployment *agentv1alpha1.DeploymentSpec, autopilot bool, tier sizingTier) corev1.ResourceRequirements {
	resolved := agentAPIAuthTierResourcesFor(tier, autopilot)
	if deployment == nil || deployment.AgentAPIAuth == nil || deployment.AgentAPIAuth.Resources == nil {
		return resolved
	}
	override := deployment.AgentAPIAuth.Resources
	for name, quantity := range override.Requests {
		resolved.Requests[name] = quantity.DeepCopy()
	}
	for name, quantity := range override.Limits {
		resolved.Limits[name] = quantity.DeepCopy()
	}
	if autopilot {
		clampAutopilotOverrideRequests(&resolved, override)
	}
	return resolved
}

// eventWatcherScopeMounts mounts the three scope ConfigMaps read-only as
// directories (no subPath, so the kubelet updates them in place) into
// agent-api-auth for k8s-event-watcher's scope ConfigMap cluster discovery. All
// three volumes are already declared on the gateway Pod by buildDefaultVolumes
// with Optional: true, so cold boot before the scope publisher writes its
// ConfigMaps never blocks Pod startup.
//
// scopeVolumeName mounts at brokerScopeDir (/etc/kube-agents/scope) rather than
// scopeDir (/etc/kube-agents): agent-api-auth already mounts
// eventWatcherAlertExcludeVolume at /etc/kube-agents/event-watcher, and the
// container runtime cannot create a mount point inside a read-only ConfigMap
// volume (the same reason the broker and kube-proxy use brokerScopeDir).
func eventWatcherScopeMounts(agent *agentv1alpha1.PlatformAgent) []corev1.VolumeMount {
	if !scopePublisherRendered(agent) {
		return nil
	}
	return []corev1.VolumeMount{
		scopeConfigMount(brokerScopeDir),
		{Name: resolvedScopeVolumeName, MountPath: resolvedScopeDir, ReadOnly: true},
		{Name: scopeClustersVolumeName, MountPath: scopeClustersDir, ReadOnly: true},
	}
}

// eventWatcherScopeEnv returns the five opt-in environment variables that
// deploy/shared/start-services.sh translates into k8s-event-watcher's scope
// ConfigMap discovery and direct-cluster identity flags.
//
// The three file paths are always emitted together (never partially, which
// start-services.sh warns on and ignores) whenever scopePublisherRendered
// mounts their volumes. KUBEAGENTS_MANAGEMENT_PROJECT and
// EVENT_WATCHER_CLUSTER_LOCATION come from spec.harness when the install is not
// on kind (where location is the sentinel "kind" and projectId is not a GCP
// project). EVENT_WATCHER_CLUSTER_LOCATION is emitted only when projectId,
// location, and clusterName are all explicitly set: when clusterName is empty,
// EVENT_WATCHER_CLUSTER_NAME falls back to "platform-agent-host", and pairing a
// real location with that fallback name would fabricate a direct cluster triple
// that never matches scope-clusters.json.gz.
//
// All five names are reserved in mergeCredentialProxyEnv so spec.deployment.env
// can neither duplicate them (which server-side apply rejects) nor spoof them
// when conditional fields are omitted.
func eventWatcherScopeEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	var env []corev1.EnvVar
	if scopePublisherRendered(agent) {
		env = append(env,
			corev1.EnvVar{Name: scopeFileEnvKey, Value: path.Join(brokerScopeDir, scopeFileName)},
			corev1.EnvVar{Name: resolvedScopeFileEnvKey, Value: path.Join(resolvedScopeDir, scopeResolvedDataKey)},
			corev1.EnvVar{Name: scopeClustersFileEnvKey, Value: path.Join(scopeClustersDir, scopeClustersDataKey)},
		)
	}
	if harness := agent.Spec.Harness; harness != nil && !harnessOnKind(harness) {
		if harness.ProjectID != "" {
			env = append(env, corev1.EnvVar{Name: scopePublisherManagementProjectEnvVar, Value: harness.ProjectID})
			if harness.Location != "" && harness.ClusterName != "" {
				env = append(env, corev1.EnvVar{Name: eventWatcherClusterLocationEnv, Value: harness.Location})
			}
		}
	}
	return env
}

// buildAgentAPIAuthSidecar returns what is left in the gateway pod after the
// credential runtime moved out: the authenticated front door for the Hermes API,
// the k8s-event-watcher, and the drift-detector where an install has enabled it.
//
// None could follow the credential proxy into its own pod, and for the same
// reason. The API authenticator forwards to 127.0.0.1:8642, which is the Hermes
// gateway in this pod; the watcher and the detector post to the Session KV server
// on 127.0.0.1:8699, which the agent container starts. All are loopback peers of
// the agent, not of the credentials.
//
// What that leaves behind is a container with no credential path in it. It runs
// the same image, with CREDENTIAL_PROXY_ROLE=api-proxy telling
// deploy/shared/start-services.sh to start neither Envoy nor the executor, and
// its environment is built here rather than by buildCredentialProxyEnv so that
// the token-broker URL and the gcloud bootstrap stay out of the gateway pod
// entirely. The agent container cannot
// reach a credentialed endpoint on this pod's loopback because there is no
// longer one to reach — which is the property the sandbox split is for.
//
// The only shape there is. The credential runtime always runs in its own pod —
// see credential_proxy_manifests.go — so this is what the gateway Pod carries
// on every install.
func buildAgentAPIAuthSidecar(agent *agentv1alpha1.PlatformAgent, homeDir string) corev1.Container {
	return buildAgentAPIAuthSidecarFor(agent, homeDir, false)
}

func buildAgentAPIAuthSidecarFor(agent *agentv1alpha1.PlatformAgent, homeDir string, autopilot bool) corev1.Container {
	image := resolveCredentialProxyImage(agent.Spec.Deployment)
	pullPolicy := corev1.PullAlways
	if agent.Spec.Deployment != nil && agent.Spec.Deployment.ImagePullPolicy != nil {
		pullPolicy = *agent.Spec.Deployment.ImagePullPolicy
	}
	envVars := buildAgentAPIAuthEnv(agent)
	envVars = append(envVars, corev1.EnvVar{Name: "CREDENTIAL_PROXY_WORKSPACE_ROOT", Value: homeDir})
	// The event watcher's direct cluster name. Set unconditionally from the
	// same resolver the rest of the operator uses, rather than letting the
	// entrypoint fall back to GKE_CLUSTER_NAME: that variable is only set when
	// projectID, location and clusterName are all present, so a CR naming its
	// cluster but omitting the project would silently label every payload and
	// metric with the default name instead of the one the user chose. The scope
	// ConfigMap paths and optional management-project / cluster-location vars
	// follow below (eventWatcherScopeEnv); the watcher's remaining flags
	// describe loopback plumbing inside this container and live in the
	// entrypoint.
	envVars = append(envVars, corev1.EnvVar{Name: "EVENT_WATCHER_CLUSTER_NAME", Value: resolveHarnessClusterName(agent)})
	// The container's own memory limit, in bytes, for the watcher to derive its
	// Go soft memory limit from. Read through the Downward API rather than
	// copied from the Resources block below so the two cannot drift: a limit
	// changed in one place is the limit the watcher sees. Divisor 1 makes the
	// value a plain byte count. Reserved in mergeCredentialProxyEnv like the
	// other two watcher variables appended here.
	envVars = append(envVars, corev1.EnvVar{
		Name: eventWatcherMemoryLimitEnv,
		ValueFrom: &corev1.EnvVarSource{ResourceFieldRef: &corev1.ResourceFieldSelector{
			ContainerName: agentAPIAuthContainerName,
			Resource:      containerMemoryLimitResource,
			Divisor:       resource.MustParse("1"),
		}},
	})
	// The emergency stop from spec.harness.eventWatcher.enabled. Written on every
	// reconcile rather than only when off, so the Deployment answers "is the
	// watcher meant to be running?" without reading the CR — the pod stays Ready
	// either way, so there is otherwise nothing to tell a deliberately silent
	// install from a broken one. Appended after mergeCredentialProxyEnv like the
	// cluster name above, so the name is reserved in that function's explicit
	// list instead: an unreserved name appended here would not shadow a
	// same-named entry in spec.deployment.env, it would sit beside it, and
	// server-side apply refuses a duplicate key in `env`.
	envVars = append(envVars, corev1.EnvVar{Name: "EVENT_WATCHER_ENABLED", Value: strconv.FormatBool(eventWatcherEnabled(agent))})
	// The port the watcher serves Prometheus metrics on, which the entrypoint
	// passes as --metrics-addr. From the constant that also declares the
	// container port below and the collector's ingress rule in
	// buildNetworkPolicy, so the listener, the declaration and the policy cannot
	// name three different ports. Appended after mergeCredentialProxyEnv and
	// reserved there like the three watcher variables above — and for one more
	// reason: a CR that moved the listener would leave the container port and
	// the policy pointing at a port nothing answers on.
	envVars = append(envVars, corev1.EnvVar{Name: eventWatcherMetricsPortEnv, Value: strconv.Itoa(int(eventWatcherMetricsPort))})
	// Scope ConfigMap discovery paths and direct-cluster identity for
	// k8s-event-watcher (eventWatcherScopeEnv). Appended after
	// mergeCredentialProxyEnv and reserved there like the four watcher
	// variables above, so spec.deployment.env can neither duplicate them nor
	// spoof them when conditional fields are omitted.
	envVars = append(envVars, eventWatcherScopeEnv(agent)...)
	// The drift-detector's switch, the second peer process in this container.
	// Written on every reconcile rather than only when on, for the reason the
	// watcher's block above gives: the pod stays Ready either way, so the Deployment
	// is the only place a reader can tell a deliberately quiet install from a broken
	// one.
	driftEnabled := driftDetectorEnabled(agent)
	envVars = append(envVars, corev1.EnvVar{Name: driftDetectorEnabledEnv, Value: strconv.FormatBool(driftEnabled)})
	// Its settings, only when it is on. Every install that has not applied the
	// drift-pubsub module is off, so writing these unconditionally would put the
	// harness triple a second time on a container that does not read it — the same
	// three values, under different names, on every credential proxy in the fleet,
	// for a process that is not running. All eight names are reserved in
	// mergeCredentialProxyEnv whether or not this branch writes them, so the CR
	// cannot supply the ones this skips.
	//
	// The triple is repeated at all because buildPodTemplateSpec sets GKE_PROJECT_ID,
	// GKE_LOCATION and GKE_CLUSTER_NAME on the agent container and not on this
	// sidecar.
	if driftEnabled {
		driftProject, driftLocation, driftClusterName := driftDetectorHarness(agent)
		envVars = append(envVars,
			corev1.EnvVar{Name: driftDetectorProjectEnv, Value: driftProject},
			corev1.EnvVar{Name: driftDetectorLocationEnv, Value: driftLocation},
			corev1.EnvVar{Name: driftDetectorClusterNameEnv, Value: driftClusterName},
			corev1.EnvVar{Name: driftDetectorSubscriptionEnv, Value: driftDetectorSubscription(agent)},
			corev1.EnvVar{Name: driftDetectorGitopsManagersEnv, Value: driftDetectorGitopsManagers(agent)},
			corev1.EnvVar{Name: driftDetectorOwnReleaseEnv, Value: driftDetectorOwnRelease(agent)},
			// The container's memory limit, for the detector's Go soft limit
			// (#1934). Through the Downward API for the reason the watcher's
			// copy above gives: a limits.memory override moves both.
			corev1.EnvVar{
				Name: driftDetectorMemoryLimitEnv,
				ValueFrom: &corev1.EnvVarSource{ResourceFieldRef: &corev1.ResourceFieldSelector{
					ContainerName: agentAPIAuthContainerName,
					Resource:      containerMemoryLimitResource,
					Divisor:       resource.MustParse("1"),
				}},
			},
		)
	}
	envVars = append(envVars, corev1.EnvVar{Name: "CREDENTIAL_PROXY_ROLE", Value: "api-proxy"})
	// The watchers' own trigger principal, only with
	// spec.harness.tuning.triage.watcherSubmit on: the switch, the bus, its
	// CA and the path of the token below. Appended after
	// mergeCredentialProxyEnv like the watcher variables above, and every
	// name is reserved there or in SensitiveEnvVars, so a CR entry can't sit
	// beside one.
	envVars = append(envVars, triageWatchersAgentAPIAuthEnv(agent)...)
	// The plain hardened context, with no UID of its own. The credential runtime
	// used to sit in this Pod under a second uid, so that the shell could not
	// read its memory or its files; neither is here any more — the shell is in
	// the sandbox and the runtime is in the broker's own pod. What is left holds
	// no cloud credential, and it writes the watcher's dedup snapshots to the
	// shared PVC as the agent's own user.
	securityContext := hardenedSecurityContext()
	return corev1.Container{
		Name:            agentAPIAuthContainerName,
		Image:           image,
		ImagePullPolicy: pullPolicy,
		// Starts the image's peer services for this pod: the API authenticator,
		// the k8s-event-watcher, the drift-detector where it is enabled, and the
		// audit-report store listener (on the pod IP, port 8700, behind the
		// gateway policy and its own token check). See
		// deploy/shared/start-services.sh.
		Command: []string{"/usr/local/bin/start-services"},
		Env:     envVars,
		Ports: append([]corev1.ContainerPort{
			{Name: "proxy-api", ContainerPort: 8643},
			// The watcher's /metrics, for the chart's PodMonitoring (see eventWatcherMetricsPort).
			{Name: eventWatcherMetricsPortName, ContainerPort: eventWatcherMetricsPort},
			// And the audit-report store listener's, which the Service
			// <agent>-report-store targets by name.
		}, auditReportStoreSidecarPorts(agent)...),
		// TCP, not the HTTP probe the credential proxy uses. Every path on this
		// listener requires the bearer key, so an unauthenticated GET is a 401
		// whether the pod is healthy or not, and there is no /healthz to ask
		// instead — that endpoint belongs to the credential runtime, which no
		// longer runs here.
		ReadinessProbe: &corev1.Probe{
			ProbeHandler: corev1.ProbeHandler{TCPSocket: &corev1.TCPSocketAction{
				Port: intstr.FromString("proxy-api"),
			}},
			InitialDelaySeconds: 5,
			PeriodSeconds:       15,
			TimeoutSeconds:      3,
			FailureThreshold:    3,
		},
		// The defaults are the agentAPIAuth* constants at the top of this file;
		// spec.deployment.agentAPIAuth.resources overrides any key of them
		// (resolveAgentAPIAuthResources). The memory request covers the watcher's
		// dedup and scale-up memos and the initial list it holds only until
		// delivered (watcher.go, Run). The event watcher reads the memory limit
		// through EVENT_WATCHER_MEMORY_LIMIT_BYTES below and sets GOMEMLIMIT to
		// half of it, so a raised limit raises the soft limit with no other change.
		Resources: resolveAgentAPIAuthResourcesFor(agent.Spec.Deployment, autopilot, renderedSizingTier(agent)),
		// Scope ConfigMap mounts follow the alert-exclude and hold mounts
		// (read-only directories, no subPath, backed by optional volumes
		// declared in buildDefaultVolumes). The watchers' bus token and the
		// bus CA come last, and only with spec.harness.tuning.triage.watcherSubmit
		// on: the token here and in no other container of this Pod, since it is
		// what the callout maps to triage-watchers (triageWatchersAgentAPIAuthMounts).
		VolumeMounts: append(append([]corev1.VolumeMount{
			// No policy mount: the executor it configures is not built in this
			// role, and a policy file here would only be misleading.
			{Name: "credential-proxy-tmp", MountPath: "/tmp"},
			{Name: "event-watcher-kubeconfig", MountPath: "/var/run/event-watcher"},
			// Default audience. This is the token rest.InClusterConfig reads, so it
			// is what lets the watcher cover the management cluster, which never
			// gets a Cluster Agent profile.
			{Name: "event-watcher-ksa-token", MountPath: "/var/run/secrets/kubernetes.io/serviceaccount", ReadOnly: true},
			// The watcher's --profiles-dir and its dedup snapshots, both under
			// CREDENTIAL_PROXY_WORKSPACE_ROOT above.
			{Name: "platform-agent-data-vol", MountPath: homeDir},
			// The watchers' broker token. Here and in no other container of this
			// Pod: the watcher role is what reaches the fleet through the broker.
			{Name: watcherTokenVolume, MountPath: watcherTokenMountPath, ReadOnly: true},
			// The alert-exclude rules and ccc-watch.json config. No subPath:
			// a subPath mount never sees a change to the ConfigMap.
			{Name: eventWatcherAlertExcludeVolume, MountPath: eventWatcherAlertExcludeMountPath, ReadOnly: true},
			// Operator hold file (<agent>-hold/hold.json), mounted read-only
			// without subPath so holds take effect without rolling the pod.
			eventWatcherHoldMount(),
		}, eventWatcherScopeMounts(agent)...), triageWatchersAgentAPIAuthMounts(agent)...),
		SecurityContext: securityContext,
	}
}

// buildAgentAPIAuthEnv is the credential-free subset of buildCredentialProxyEnv:
// what the API authenticator and the event watcher need, and nothing that would
// put a credential back into the gateway pod. spec.deployment.env is merged the
// same way, so the WATCHER_* tunables still reach the watcher.
func buildAgentAPIAuthEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	apiServerSecretRef := defaultSecretRef(nil, defaultPlatformAgentSecrets, "API_SERVER_KEY")
	if harness := agent.Spec.Harness; harness != nil && harness.Hermes != nil && harness.Hermes.ApiServerSecretRef != nil {
		apiServerSecretRef = harness.Hermes.ApiServerSecretRef
	}
	envVars := []corev1.EnvVar{
		{Name: "PLATFORM_AGENT_HOME", Value: "/tmp/credential-proxy"},
		{Name: "HOME", Value: "/tmp/credential-proxy/home"},
		// $KUBECONFIG for anything in this container that shells out. The watcher
		// itself runs --in-cluster and does not read it.
		{Name: "KUBECONFIG", Value: "/var/run/event-watcher/watcher.config"},
		{Name: "AGENT_API_PROXY_PORT", Value: "8643"},
		{Name: "AGENT_API_UPSTREAM_KEY", Value: loopbackAgentAPIKey},
		{Name: "API_SERVER_KEY", Value: loopbackAgentAPIKey},
		// The key external callers present to the Service's api port. The
		// authenticator compares against it and swaps in the loopback sentinel
		// above before forwarding, so the gateway's own key never leaves this pod.
		{Name: "API_SERVER_EXTERNAL_KEY", ValueFrom: &corev1.EnvVarSource{SecretKeyRef: apiServerSecretRef}},
		// The watcher authenticates to the Session KV server with this; see
		// start-services.sh --token-env.
		{Name: "SESSION_KV_API_KEY", ValueFrom: &corev1.EnvVarSource{SecretKeyRef: sessionKVApiKeySecretRef(agent)}},
		// The watchers make their Google calls through the broker with this.
		{Name: watcherBrokerURLEnvVar, Value: credentialProxyBaseURL(agent)},
		{Name: watcherBrokerTokenFileEnvVar, Value: watcherTokenMountPath + "/token"},
	}
	if universe := effectiveUniverseDomain(agent); isCustomUniverseDomain(universe) {
		envVars = append(envVars, corev1.EnvVar{
			Name:  agentv1alpha1.GoogleCloudUniverseDomainEnv,
			Value: universe,
		})
	}
	// The rules reach the watcher as a file from a ConfigMap, which the
	// watcher reads again every minute, so a change to the list applies
	// without rolling the pod (buildEventWatcherAlertExcludeConfigMap). The
	// env takes the same key for an image whose entrypoint predates the file.
	// Both are written whether or not the list is set, so setting the first
	// rule or removing the last one changes no pod template either. Managed,
	// so reserved by the merge below, except when the list is empty and
	// spec.deployment.env sets WATCHER_ALERT_EXCLUDE: that entry, which the
	// watcher read before this field existed, then applies as it did.
	if eventWatcherAlertExclude(agent) != "" || !deploymentEnvSets(agent, watcherAlertExcludeEnv) {
		envVars = append(envVars,
			corev1.EnvVar{Name: watcherAlertExcludeEnv, ValueFrom: &corev1.EnvVarSource{ConfigMapKeyRef: &corev1.ConfigMapKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: agent.Name + eventWatcherAlertExcludeSuffix},
				Key:                  eventWatcherAlertExcludeKey,
			}}},
			corev1.EnvVar{Name: watcherAlertExcludeFileEnv, Value: eventWatcherAlertExcludeMountPath + "/" + eventWatcherAlertExcludeKey},
		)
	}
	// ComputeClass capacity-metrics config file (hot-reloaded from the same
	// non-subPath ConfigMap mount as rules.json) and operator hold file
	// (hot-reloaded from <agent>-hold). Written unconditionally so changing
	// capacityMetricsEnabled or spec.hold never rolls the gateway pod, and
	// reserved in mergeCredentialProxyEnv below.
	envVars = append(envVars,
		corev1.EnvVar{Name: watcherCCCWatchConfigFileEnv, Value: eventWatcherAlertExcludeMountPath + "/" + eventWatcherCCCWatchKey},
		corev1.EnvVar{Name: watcherHoldFileEnvVar, Value: holdFilePath()},
	)
	// The audit-report store listener's switch and subject
	// (audit_report_store.go). This container runs it: the PVC and the pod's
	// API-audience token, which the listener reads the JWKS with, are here.
	envVars = append(envVars, auditReportStoreSidecarEnv(agent)...)
	if agent.Spec.Deployment != nil {
		// The helper route switches are the broker's alone: this container
		// serves no helper route, so it never gets them.
		envVars = mergeCredentialProxyEnv(envVars, withoutHelperRoutes(agent.Spec.Deployment.Env))
	}
	return envVars
}

// deploymentEnvSets reports whether spec.deployment.env has an entry named name.
func deploymentEnvSets(agent *agentv1alpha1.PlatformAgent, name string) bool {
	if agent.Spec.Deployment == nil {
		return false
	}
	for _, env := range agent.Spec.Deployment.Env {
		if env.Name == name {
			return true
		}
	}
	return false
}

// buildEventWatcherAlertExcludeConfigMap holds the alert-exclude rules and
// ComputeClass capacity-metrics config (ccc-watch.json) for the
// agent-api-auth container. It is mounted without subPath and is in no
// pod-template hash, so the kubelet updates both files in place, usually
// within a minute, and the watcher puts changes in force without a restart.
func buildEventWatcherAlertExcludeConfigMap(agent *agentv1alpha1.PlatformAgent) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      agent.Name + eventWatcherAlertExcludeSuffix,
			Namespace: agent.Namespace,
		},
		Data: map[string]string{
			eventWatcherAlertExcludeKey: eventWatcherAlertExclude(agent),
			eventWatcherCCCWatchKey:     eventWatcherCCCWatchJSON(agent),
		},
	}
}

// eventWatcherCapacityMetricsEnabled reports whether ComputeClass
// unable_to_provision metric polling is enabled. Defaults to false when
// omitted or nil (fail closed).
func eventWatcherCapacityMetricsEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	if harness := agent.Spec.Harness; harness != nil && harness.EventWatcher != nil && harness.EventWatcher.CapacityMetricsEnabled != nil {
		return *harness.EventWatcher.CapacityMetricsEnabled
	}
	return false
}

type eventWatcherCCCWatchConfig struct {
	CapacityMetricsEnabled bool `json:"capacityMetricsEnabled"`
}

// eventWatcherCCCWatchJSON renders ccc-watch.json for the event watcher.
func eventWatcherCCCWatchJSON(agent *agentv1alpha1.PlatformAgent) string {
	out, err := json.Marshal(eventWatcherCCCWatchConfig{
		CapacityMetricsEnabled: eventWatcherCapacityMetricsEnabled(agent),
	})
	if err != nil {
		manifestsLog.Error(err, "rendering ccc-watch.json failed; rendering disabled config")
		return `{"capacityMetricsEnabled":false}` + "\n"
	}
	return string(out) + "\n"
}

// eventWatcherAlertExclude renders spec.harness.eventWatcher.alertExclude as
// the JSON list the watcher's --alert-exclude reads, or "" when it is empty.
// The CRD's JSON keys are the watcher's, so the list is passed as it is.
func eventWatcherAlertExclude(agent *agentv1alpha1.PlatformAgent) string {
	harness := agent.Spec.Harness
	if harness == nil || harness.EventWatcher == nil || len(harness.EventWatcher.AlertExclude) == 0 {
		return ""
	}
	// A list of plain strings and one pointer to a struct of strings cannot
	// fail to marshal.
	rules, _ := json.Marshal(harness.EventWatcher.AlertExclude)
	return string(rules)
}

// sessionKVApiKeySecretRef resolves the Secret key holding the bearer token for
// the pod-local Session KV server. Both containers that touch that server take
// the value from here, so they cannot disagree about which key is in force.
func sessionKVApiKeySecretRef(agent *agentv1alpha1.PlatformAgent) *corev1.SecretKeySelector {
	if harness := agent.Spec.Harness; harness != nil && harness.Hermes != nil && harness.Hermes.SessionKVApiKeySecretRef != nil {
		return harness.Hermes.SessionKVApiKeySecretRef
	}
	return defaultSecretRef(nil, defaultPlatformAgentSecrets, "SESSION_KV_API_KEY")
}

// sessionKVSaltSecretRef resolves the Secret key holding the identity-hashing
// salt. Optional by construction: a pod that starts without it degrades to a
// per-pod random salt and says so, rather than refusing to serve chat.
func sessionKVSaltSecretRef(agent *agentv1alpha1.PlatformAgent) *corev1.SecretKeySelector {
	if harness := agent.Spec.Harness; harness != nil && harness.Hermes != nil && harness.Hermes.SessionKVSaltSecretRef != nil {
		return harness.Hermes.SessionKVSaltSecretRef
	}
	return defaultSecretRef(nil, defaultPlatformAgentSecrets, "SESSION_KV_SALT")
}

// harnessOnKind reports whether the harness describes a kind install rather
// than a GKE cluster; see kindLocation.
func harnessOnKind(harness *agentv1alpha1.HarnessSpec) bool {
	return harness != nil && harness.Location == kindLocation
}

// buildCredentialProxyEnv is buildCredentialProxyEnvForPlugins with no plugins:
// every variable but the platform Pub/Sub relay's subscription set.
func buildCredentialProxyEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	return buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{})
}

// buildCredentialProxyEnvForPlugins renders the broker's environment for an
// agent and the AgentPlugins resolved for it. The plugins contribute one
// variable: the subscriptions the Pub/Sub platform relay may reach. profiles
// is the profile role's configuration (credentialProxyProfileEnv); its zero
// value renders no profile role.
func buildCredentialProxyEnvForPlugins(agent *agentv1alpha1.PlatformAgent, agentPlugins []*agentv1alpha1.AgentPlugin, owned brokerCallerOwnership, profiles credentialProxyProfileConfig) []corev1.EnvVar {
	envVars := []corev1.EnvVar{
		{Name: "PLATFORM_AGENT_HOME", Value: "/tmp/credential-proxy"},
		{Name: "HOME", Value: "/tmp/credential-proxy/home"},
		{Name: "CREDENTIAL_PROXY_POLICY", Value: "/etc/credential-proxy/policy.json"},
		// 8 MiB, twice the proxy's own default. Every command an agent runs
		// arrives here -- its `kubectl` in the sandbox is a shim that posts an
		// argv vector to this pod -- so this cap, not the API server, is what
		// bounds a cluster dump. On 2026-08-30 the fleet-audit workload dump
		// for kube-agents-host measured 3,866,719 bytes against the 4 MiB
		// default: 92% of it, roughly twelve more workloads from the edge.
		// Crossing it truncates the JSON mid-string, which fails the
		// collectors' parse gate and drops that whole cluster out of
		// compliance-audit and ai-security-audit as a coverage gap.
		//
		// The cap bounds the read as well as the response: credential_proxy.py
		// reads a command's output as it streams and drops everything past
		// the cap, and bounds the decoded text to the same size, so what a
		// command prints beyond it costs the broker nothing and output that is
		// not UTF-8 (every byte a three-byte replacement character) cannot
		// cost more than text. (It used to hold the whole output until the
		// command exited and truncate afterwards, which is what took the
		// container past its limit under concurrent triage sessions.) What the
		// broker does hold, per in-flight request and transiently, is about
		// six times the cap: the two capped stream buffers, their decoded
		// text, and the JSON body and its encoding -- measured at 48 MiB per
		// request against this 8 MiB cap for text, 37 MiB for bytes that are
		// not UTF-8.
		//
		// Which is what ties this figure to the proxy container's own memory
		// limit (buildCredentialProxyContainer) rather than to anything about
		// the fleet. Concurrency is bounded inside the broker at the slot cap
		// set just below and, within it, by the child memory budget the
		// broker derives from the limit it reads through
		// credentialProxyMemoryLimitEnv: each admitted request is charged six
		// times this cap for the broker's own copies plus a fixed reserve for
		// its child process (credential_proxy_manifests.go has the terms).
		// Raising this cap lowers how many requests the same limit admits,
		// which is why it is set here and so reserved rather than left to
		// spec.deployment.env. The limit itself is a CR field,
		// spec.deployment.credentialProxy.resources, and the admitted count
		// follows it; a CR that could also raise a cap would detach the cap
		// from what holds it. The cap test asserts the arithmetic from the
		// rendered env, so believe it over this paragraph if they ever
		// disagree.
		{Name: "CREDENTIAL_PROXY_MAX_OUTPUT_BYTES", Value: credentialProxyMaxOutputBytes},
		// The most brokered commands that run at once: default/fixed profiles
		// stay pinned at 8, while sizingProfile=auto steps 8 small, 12 medium,
		// 16 fleet; the child memory budget further caps admission if a custom
		// override lowers memory. Setting it here pins it as the operator's
		// value rather than an overridable spec.deployment.env key.
		{Name: credentialProxyMaxConcurrentCommandsEnv, Value: credentialProxySlotCapForAgent(agent, renderedSizingTier(agent))},
		// The container's own memory limit, for the broker's child memory
		// budget. See credentialProxyMemoryLimitEnv for why it is a
		// resourceFieldRef and why it is reserved.
		{Name: credentialProxyMemoryLimitEnv, ValueFrom: &corev1.EnvVarSource{ResourceFieldRef: &corev1.ResourceFieldSelector{
			ContainerName: credentialProxyContainerName,
			Resource:      containerMemoryLimitResource,
			Divisor:       resource.MustParse("1"),
		}}},
		{Name: "CREDENTIAL_PROXY_STATE_DIR", Value: "/var/lib/credential-proxy"},
		{Name: "CREDENTIAL_PROXY_UNIX_SOCKET", Value: "/var/run/credential-proxy/backend.sock"},
		// The credentialed port, the same constant the container port and the
		// policy are rendered from: the runtime refuses a metrics port equal to
		// it before binding, so its idea of that port has to be the operator's.
		// Envoy's listener carries the same number in its config, held to this
		// constant by the runtime's OperatorContractTest.
		{Name: credentialProxyPortEnv, Value: strconv.Itoa(credentialProxyPort)},
		// The metrics-only listener's port (see credentialProxyMetricsPort). In
		// the managed set, so a spec.deployment.env entry cannot move the
		// listener off the port the container declares and the policy admits.
		{Name: credentialProxyMetricsPortEnv, Value: strconv.Itoa(int(credentialProxyMetricsPort))},
		{Name: "KUBECONFIG", Value: "/var/run/event-watcher/watcher.config"},
		{Name: "KSA_TOKEN_FILE", Value: "/var/run/secrets/kubeagents/serviceaccount/token"},
		{Name: "TOKEN_BROKER_URL", Value: fmt.Sprintf("http://github-token-minter.%s.svc.cluster.local:8080/token", agent.Namespace)},
		// Read by the k8s-event-watcher this container hosts, via --token-env.
		// A non-secret loopback sentinel, not a credential; the real secret is
		// API_SERVER_EXTERNAL_KEY below. Declared here rather than appended by
		// the caller so mergeCredentialProxyEnv sees it in the managed set and
		// reserves the name — appending after that call would leave it
		// protected only by its presence in SensitiveEnvVars, which is
		// incidental and would not hold for a name not on that list.
		{Name: "GITOPS_STATE_CONFIGMAP", Value: agent.Name + "-gitops-state"},
		{Name: "GITOPS_STATE_PATH", Value: path.Join(gitopsStateDir, "managed_repos")},
		{Name: "API_SERVER_KEY", Value: loopbackAgentAPIKey},
	}
	// The scratch volumes' caps, for the broker's resource watermark gate. See
	// credentialProxyStateLimitEnv for why they are values and why reserved;
	// in the managed set, so the merge below reserves both names.
	envVars = append(envVars, credentialProxyVolumeLimitEnv(agent)...)
	// The kubectl cost tier, for the broker's kubectl cost gate: a brokered
	// cluster-wide read reserves its profiled peak from this column of the
	// cost table, beside the output cap above in the child memory budget's
	// terms. Normalised as the shell sandbox's copy is (kubectlCostTier),
	// and reserved in mergeCredentialProxyEnv, so a value the normalisation
	// refuses never reaches the broker raw.
	if tier, ok := kubectlCostTier(agent); ok {
		envVars = append(envVars, corev1.EnvVar{Name: envKubectlCostTier, Value: tier})
	}
	// Set in both directions, deliberately. The broker's own default is off, so
	// the "0" changes nothing on its own — what it buys is that the credential
	// mode an install is in can be read off the Deployment rather than inferred
	// from an absent variable. Same reason the mapping is a ConfigMap rather
	// than something the broker derives.
	if scopedSAPoolEnabled(agent) {
		envVars = append(envVars,
			corev1.EnvVar{Name: "CREDENTIAL_PROXY_SCOPED_SA_POOL", Value: "1"},
			corev1.EnvVar{Name: "CREDENTIAL_PROXY_SCOPED_SA_POOL_FILE", Value: scopedSAPoolMountPath},
		)
	} else {
		envVars = append(envVars, corev1.EnvVar{Name: "CREDENTIAL_PROXY_SCOPED_SA_POOL", Value: "0"})
	}
	// Declared here, in the managed set, so mergeCredentialProxyEnv reserves
	// the name: a CR env entry must not point the broker at a configuration
	// the operator did not render.
	envVars = append(envVars, buildVCSForgesEnv(agent)...)
	// The organization the GitHub token minter is bound to, which the policy
	// sync reads too (minterPrimaryOrg): the broker names a repository's owner
	// to the minter as bound (gitops_workspace.registered_github_names).
	// Reserved for the same reason. While the declaration can't name it, the
	// broker keeps the one it has, as the gateway and the policy sync do.
	if org := brokerGitHubOrg(agent, profiles.HeldGitHubOrg); org != "" {
		envVars = append(envVars, corev1.EnvVar{Name: "GITHUB_ORG", Value: org})
	}
	// Reserved for the same reason: a CR env entry must not point the broker
	// at a billing setting the operator did not render.
	envVars = append(envVars, buildBillingExportEnv(agent)...)
	envVars = append(envVars, buildExternalMCPServersEnv(agent)...)
	// What the broker's own Pod changes about its configuration. The agent-API
	// front door is gone — it stayed in the agent Pod, so none of its three
	// variables are set here — Envoy listens on the Pod IP rather than loopback,
	// and the loopback that used to be the access control is replaced by a
	// verified caller.
	//
	// The authentication is not optional: credential_proxy.py refuses to serve a
	// listener reachable from outside its Pod with CREDENTIAL_PROXY_AUTH_MODE
	// unset, so a broker rendered without these would crash-loop at boot rather
	// than serve credentials to whoever reached the port.
	envVars = append(envVars,
		corev1.EnvVar{Name: "CREDENTIAL_PROXY_ROLE", Value: "broker"},
		corev1.EnvVar{Name: "CREDENTIAL_PROXY_ENVOY_ADDRESS", Value: "0.0.0.0"},
		corev1.EnvVar{Name: "CREDENTIAL_PROXY_AUTH_MODE", Value: "serviceaccount"},
		corev1.EnvVar{Name: "CREDENTIAL_PROXY_AUDIENCE", Value: credentialProxyAudience},
		// The gateway's audience, distinct from the shell's. A serviceaccount
		// broker refuses to start without it: one audience would confer no
		// caller role.
		corev1.EnvVar{Name: "CREDENTIAL_PROXY_CHAT_AUDIENCE", Value: credentialProxyChatAudience},
		// No profile worker: the broker takes the profile audience's callers
		// from the identity map's keys alone (a caller table per audience),
		// so a binding changes the map and not this list.
		corev1.EnvVar{Name: "CREDENTIAL_PROXY_ALLOWED_CALLERS", Value: allowedBrokerCallers(agent, owned)},
		// The watchers' audience, in both modes: agent-api-auth always runs
		// them.
		corev1.EnvVar{Name: "CREDENTIAL_PROXY_WATCHER_AUDIENCE", Value: credentialProxyWatcherAudience},
	)
	if driftDetectorEnabled(agent) {
		envVars = append(envVars, corev1.EnvVar{Name: watcherSubscriptionEnvVar, Value: watcherPubsubSubscription(agent)})
	}
	if a2aSessionClusterViewEnabled(agent) {
		// The session pods' audience. Rendered only under the session pods'
		// cluster view (the session route's default, or the operator's flag),
		// so a broker on an install without it has no session role to confer
		// and a stray session token is "another audience", 401.
		envVars = append(envVars,
			corev1.EnvVar{Name: "CREDENTIAL_PROXY_SESSION_AUDIENCE", Value: credentialProxySessionAudience},
			// And the ServiceAccount bound to it, both ways: the session
			// pods may present only the session audience, and nobody else
			// may present it.
			corev1.EnvVar{Name: "CREDENTIAL_PROXY_SESSION_CALLERS", Value: a2aSessionBrokerCaller(agent)},
		)
		// And the session-signing public key the session role's credential
		// is verified against (platformagent_a2a_sessionsigningkey.go).
		envVars = append(envVars, credentialProxySessionSigningEnv(profiles.SessionSigningPublic)...)
		// And the revocation process that refuses a session credential once
		// its turn has ended (credential_proxy_session_revocations.go).
		if credentialProxySessionRevocationsEnabled(agent, profiles) {
			envVars = append(envVars, credentialProxySessionRevocationsEnv(agent)...)
		}
		// The session gate holds a session credential to the same lifetime
		// ceiling as a task credential. The profile env carries it when there
		// are profile callers; without them, render it here, once.
		if profiles.SessionSigningPublic != "" && !(profiles.enabled() && profiles.MaxLifetime.Name != "") {
			envVars = append(envVars, a2aTaskCredentialMaxLifetimeEnv(agent))
		}
	}
	// The MCP server's audience, under its flag on a mode-next install only
	// (a2aMCPBrokerEnabled), so an install without it confers no mcp role.
	envVars = append(envVars, a2aMCPBrokerEnv(agent, owned.mcp)...)
	envVars = append(envVars, scopeBrokerEnv(agent, owned.scope)...)
	// The tier permissions file: a profile task whose tier has its own
	// permissions runs no kubectl through the broker (tier_permissions.py,
	// #9367). A missing file narrows no tier.
	envVars = append(envVars, corev1.EnvVar{Name: brokerTierPermissionsFileEnv, Value: tierPermissionsFilePath()})
	// The A2A gateway's report-reader audience and its binding, on every
	// install (a2a_report_reader.go).
	envVars = append(envVars, a2aReportsBrokerEnv(agent)...)
	envVars = append(envVars, a2aCuratorBrokerEnv(agent)...)
	// The profile workers' audience, identity map and the task-signing public
	// key, with a profile caller only (credential_proxy_profiles.go).
	envVars = append(envVars, credentialProxyProfileEnv(profiles)...)
	envVars = append(envVars,
		corev1.EnvVar{Name: "CREDENTIAL_PROXY_KUBE_CA_FILE", Value: kubeAPIAccessMountPath + "/ca.crt"},
		corev1.EnvVar{Name: "CREDENTIAL_PROXY_KUBE_TOKEN_FILE", Value: kubeAPIAccessMountPath + "/token"},
	)
	if universe := effectiveUniverseDomain(agent); isCustomUniverseDomain(universe) {
		envVars = append(envVars, corev1.EnvVar{
			Name:  agentv1alpha1.GoogleCloudUniverseDomainEnv,
			Value: universe,
		})
	}
	if harness := agent.Spec.Harness; harnessOnKind(harness) {
		// kind: the proxy serves the cluster it runs in. Write its kubeconfig from the pod's service account mount --
		// `tokenFile` rather than `--token`, since the kubelet rotates the
		// projected token. Paths are literal because the bootstrap shell only
		// receives GKE_* and KUBE_* variables (credential_proxy.py, bootstrap).
		envVars = append(envVars,
			corev1.EnvVar{Name: "KUBE_CONTEXT_NAME", Value: inClusterContextName}, corev1.EnvVar{Name: "KUBE_DEFAULT_NAMESPACE", Value: agent.Namespace},
			corev1.EnvVar{Name: "CREDENTIAL_PROXY_BOOTSTRAP_COMMAND", Value: fmt.Sprintf(`kubectl config set-cluster "$KUBE_CONTEXT_NAME" --server=%q --certificate-authority=%q >/dev/null &&
kubectl config set "users.${KUBE_CONTEXT_NAME}.tokenFile" %q >/dev/null &&
kubectl config set-context "$KUBE_CONTEXT_NAME" --cluster="$KUBE_CONTEXT_NAME" --user="$KUBE_CONTEXT_NAME" --namespace="$KUBE_DEFAULT_NAMESPACE" >/dev/null &&
kubectl config use-context "$KUBE_CONTEXT_NAME" >/dev/null`, inClusterAPIServer, kubeAPIAccessMountPath+"/ca.crt", kubeAPIAccessMountPath+"/token")},
		)
	} else if harness != nil && harness.ProjectID != "" && harness.Location != "" && harness.ClusterName != "" {
		envVars = append(envVars,
			corev1.EnvVar{Name: "GKE_PROJECT_ID", Value: harness.ProjectID}, corev1.EnvVar{Name: "GKE_CLUSTER_NAME", Value: harness.ClusterName}, corev1.EnvVar{Name: "GKE_LOCATION", Value: harness.Location},
			corev1.EnvVar{Name: "KUBE_CONTEXT_NAME", Value: fmt.Sprintf("gke_%s_%s_%s", harness.ProjectID, harness.Location, harness.ClusterName)}, corev1.EnvVar{Name: "KUBE_DEFAULT_NAMESPACE", Value: agent.Namespace},
			// The GKE_DNS_FLAG step decides whether the harness cluster has to be
			// reached over its DNS endpoint rather than its IP one. The reconciler
			// cannot answer that when it renders the manifest — the answer is a
			// property of the cluster, read at bootstrap time — so the describe is
			// inlined here. agents/platform/scripts/gke_endpoint.py and
			// scripts/installer/gke_dns_endpoint.sh implement the same predicate;
			// keep all three in step.
			//
			// Deciding on the configuration rather than trying --dns-endpoint and
			// falling back is deliberate: for a caller Google recognises as internal,
			// gcloud downgrades the allowExternalTraffic rejection to a warning and
			// still writes a kubeconfig naming the DNS endpoint, which then 403s on
			// every request. A failed probe would look like success.
			//
			// The assignment is safe inside the && chain even when the cluster cannot
			// be described: awk ends the pipeline, and it exits 0 on empty input, so
			// an unreadable cluster yields an empty flag and the get-credentials that
			// shipped before this existed. $GKE_DNS_FLAG is unquoted so that empty
			// contributes no argument at all.
			corev1.EnvVar{Name: "CREDENTIAL_PROXY_BOOTSTRAP_COMMAND", Value: `gcloud config set project "$GKE_PROJECT_ID" >/dev/null &&
GKE_DNS_FLAG="$(gcloud container clusters describe "$GKE_CLUSTER_NAME" --location "$GKE_LOCATION" --project "$GKE_PROJECT_ID" --format='value(controlPlaneEndpointsConfig.dnsEndpointConfig.endpoint,controlPlaneEndpointsConfig.dnsEndpointConfig.allowExternalTraffic)' 2>/dev/null | awk -F'\t' '$1 != "" && $2 == "True" { print "--dns-endpoint" }')" &&
gcloud container clusters get-credentials "$GKE_CLUSTER_NAME" --location "$GKE_LOCATION" --project "$GKE_PROJECT_ID" $GKE_DNS_FLAG &&
kubectl config use-context "$KUBE_CONTEXT_NAME" >/dev/null &&
kubectl config set-context "$KUBE_CONTEXT_NAME" --namespace="$KUBE_DEFAULT_NAMESPACE" >/dev/null`},
		)
	}
	if integration := agent.Spec.Integration; integration != nil {
		if gchat := integration.GoogleChat; googleChatEnabled(agent) {
			subscription := fmt.Sprintf(googleChatSubscriptionFormat, gchat.ProjectID, gchat.SubscriptionName)
			envVars = append(envVars, corev1.EnvVar{Name: googleChatProjectIDEnvVar, Value: gchat.ProjectID})
			if sa := strings.TrimSpace(gchat.ServiceAccountEmail); sa != "" {
				envVars = append(envVars, corev1.EnvVar{Name: googleChatServiceAccountEnvVar, Value: sa})
			}
			if a2aChatArmed(agent) {
				// The next stack takes Chat: the install's one subscription
				// goes to the A2A relay instance and the legacy instance is
				// not built, so one consumer pulls it. The audience is what
				// the broker confers the a2a-chat role by; the legacy chat
				// caller's audience must not reach the A2A event routes.
				// The callers bind that role to the A2A gateway's
				// ServiceAccount, the one pod that projects the audience,
				// so no other caller holding it gets the role. Rendered
				// only here, so turning Chat off drops both together.
				envVars = append(envVars,
					corev1.EnvVar{Name: a2aGoogleChatSubscriptionEnvVar, Value: subscription},
					corev1.EnvVar{Name: credentialProxyA2AChatAudienceEnvVar, Value: credentialProxyA2AChatAudience},
					corev1.EnvVar{Name: credentialProxyA2AChatCallersEnvVar, Value: a2aGatewayBrokerCaller(agent)},
				)
			} else {
				envVars = append(envVars, corev1.EnvVar{Name: legacyGoogleChatSubscriptionEnvVar, Value: subscription})
			}
		}
		// No Slack token pair: the A2A gateway opens the app's one Socket
		// Mode connection on the CR's refs, and Slack spreads an app's events
		// across every connection it has open, so the broker's own relay
		// (credential_proxy.py, serve: SlackRelay) is never armed; see
		// a2aSlackArmed.
		// The a2a-chat audience and its binding when the Teams backend is the
		// gateway's only relay caller: the Chat block above renders both
		// beside the subscription, and a Teams-only install has no such
		// block. The callers go with the audience here as there: with the
		// binding the broker confers the a2a-chat role on the gateway's
		// ServiceAccount alone (#6276); without it any allowed caller that
		// presents the audience would get the role, which is the reach the
		// binding exists to close, and the exec tier reads the same value.
		if a2aTeamsArmed(agent) && !a2aChatArmed(agent) {
			envVars = append(envVars,
				corev1.EnvVar{Name: credentialProxyA2AChatAudienceEnvVar, Value: credentialProxyA2AChatAudience},
				corev1.EnvVar{Name: credentialProxyA2AChatCallersEnvVar, Value: a2aGatewayBrokerCaller(agent)},
			)
		}
		// The broker opens its Teams routes to the a2a-chat role only on this
		// word, so a Chat-armed gateway on an install whose Teams stays on
		// Hermes cannot reach that queue (credential_proxy.py,
		// _teams_route_roles).
		if a2aTeamsArmed(agent) {
			envVars = append(envVars, corev1.EnvVar{Name: credentialProxyTeamsA2ACallerEnvVar, Value: strconv.FormatBool(true)})
		}
		if teams := integration.Teams; teams != nil && teams.Enabled != nil && *teams.Enabled {
			envVars = append(envVars,
				corev1.EnvVar{Name: "TEAMS_APP_ID", ValueFrom: &corev1.EnvVarSource{SecretKeyRef: defaultSecretRef(teams.AppIdSecretRef, defaultPlatformAgentSecrets, "TEAMS_APP_ID")}},
				corev1.EnvVar{Name: "TEAMS_APP_PASSWORD", ValueFrom: &corev1.EnvVarSource{SecretKeyRef: defaultSecretRef(teams.AppPasswordSecretRef, defaultPlatformAgentSecrets, "TEAMS_APP_PASSWORD")}},
			)
			if teams.TenantId != "" {
				envVars = append(envVars, corev1.EnvVar{Name: "TEAMS_TENANT_ID", Value: teams.TenantId})
			}
			// The inbound receiver's audience and caller binding, while it runs
			// (platformagent_teams_inbound.go): the one caller of the Teams
			// intake that is not a chat consumer.
			envVars = append(envVars, teamsInboundBrokerEnv(agent)...)
		}
	}
	// Rendered here, in the broker's managed env and nowhere else: the broker
	// is what enforces the base, and the agent and the shell sandbox get no
	// copy they could be mistaken for the authority over.
	envVars = append(envVars, credentialProxyBaseEnv(pinnedBasesDocumentFor(agent, profiles))...)
	// The install's tier table (#6091), for the report-credential rule to key
	// on a tier's mode rather than its name. Declared in the managed set, so
	// mergeCredentialProxyEnv reserves the name: a CR must not point the
	// broker at a tier table the operator did not render.
	_, _, tiersEnv := a2aTiersVolumeAndMount(agent)
	envVars = append(envVars, tiersEnv)
	// The table of streams (credential_proxy_findings_write_streams.go): the
	// queue verbs of each live built-in row, rendered from the operator's own
	// table and nothing of the CR. Declared in the managed set and reserved
	// by name in mergeCredentialProxyEnv, so no spec.deployment.env entry can
	// give a stream a queue write.
	envVars = append(envVars, corev1.EnvVar{Name: credentialProxyFindingsWriteStreamsEnv, Value: findingsWriteStreamsTable(builtinSchedules(agent))})
	// The Pub/Sub platform relay's subscription set, from the AgentPlugin
	// configs (platformagent_pubsub_relay.go). Absent when no plugin configures
	// a Pub/Sub platform, and the broker refuses every relayed Pub/Sub call.
	envVars = append(envVars, platformPubsubEnv(pluginPubsubSubscriptions(agent, agentPlugins))...)
	// The outbound proxy (spec.proxy). With one set, no literal proxy entry
	// of spec.deployment.env passes, whichever of the six names it has: a
	// literal HTTP_PROXY beside spec.proxy's HTTPS pair would be a second
	// proxy, with spec.proxy's NO_PROXY applied to it.
	envVars = append(envVars, proxyEnv(agent)...)
	// The proxy's CA bundle (spec.proxy.caBundleRef): the one file that holds
	// the public roots and the bundle, which an init container writes.
	envVars = append(envVars, outboundCABrokerEnv(agent)...)
	// The incident count's two settings, the entries the platform-agent
	// container gets (incidentCountEnv). In the managed set, and reserved by
	// name in mergeCredentialProxyEnv, so the merge below adds no second copy.
	envVars = append(envVars, incidentCountEnv(agent)...)
	if agent.Spec.Deployment != nil {
		custom := agent.Spec.Deployment.Env
		if proxyConfigured(agent) {
			custom = withoutProxyEnv(custom)
		}
		// The helper route switches, only while the admission policy that
		// pins the helpers profile is in force (platformagent_profile_pins.go):
		// never where the chart's pin document says that policy doesn't
		// ship, since the chart sets the switches only where it does.
		if !profiles.HelpersPin.inForce() {
			custom = withoutHelperRoutes(custom)
		}
		envVars = mergeCredentialProxyEnv(envVars, custom)
	}
	// The per-tier identity switch, only while it is active
	// (platformagent_tier_identity.go).
	envVars = append(envVars, tierIdentityEnv(agent)...)
	return envVars
}

// brokerGitHubOrg is the broker's GITHUB_ORG: the organization the minter
// policy sync reads (minterPrimaryOrg), or, while the sync skips, the value
// the live broker holds.
func brokerGitHubOrg(agent *agentv1alpha1.PlatformAgent, held string) string {
	org, skip := minterPrimaryOrg(agent)
	if skip != "" {
		return held
	}
	return org
}

func mergeCredentialProxyEnv(managed, custom []corev1.EnvVar) []corev1.EnvVar {
	reserved := map[string]struct{}{
		"PATH": {}, "PYTHONPATH": {}, "ENV": {}, "BASH_ENV": {},
		"LD_PRELOAD": {}, "LD_LIBRARY_PATH": {},
		"KUBERNETES_SERVICE_HOST": {}, "KUBERNETES_SERVICE_PORT": {},
	}
	for _, env := range managed {
		reserved[env.Name] = struct{}{}
	}
	for name := range agentv1alpha1.SensitiveEnvVars {
		reserved[name] = struct{}{}
	}
	for _, name := range []string{
		// The authentication settings are reserved for the same reason the
		// bootstrap command is: a plugin that could set CREDENTIAL_PROXY_AUTH_MODE
		// could turn the caller check off, and one that could set
		// CREDENTIAL_PROXY_ALLOWED_CALLERS could add itself to it.
		"CREDENTIAL_PROXY_ALLOWED_CALLERS",
		"CREDENTIAL_PROXY_AUDIENCE",
		"CREDENTIAL_PROXY_AUTH_MODE",
		// And one that could set CREDENTIAL_PROXY_CHAT_AUDIENCE to the shell's
		// audience would collapse the two roles into one, which the broker
		// refuses to start on.
		"CREDENTIAL_PROXY_CHAT_AUDIENCE",
		// The A2A gateway's audience and subscription are reserved for the
		// same reason: one that could set the
		// audience would decide who holds the a2a-chat role, and one that
		// could set the subscription would arm a second Chat consumer on
		// whatever the broker's credential can pull.
		"CREDENTIAL_PROXY_A2A_CHAT_AUDIENCE",
		// And its callers: one that could set them would choose who holds
		// the a2a-chat role. Rendered only while a relay is armed, so reserved
		// by name.
		credentialProxyA2AChatCallersEnvVar,
		// The per-tier identity switch: one that could set it would turn tier
		// identity on before TierIdentityReady, or off once it is active.
		// Rendered only while active, so reserved by name.
		tierIdentityEnvVar,
		// The probe's cluster list and the control credential's path: one
		// that could set them would point the probe, or the bearer check,
		// at a file of its choosing. Rendered only while the switch is set,
		// so reserved by name.
		tierIdentityScopeFileEnvVar,
		credentialProxyControlFileEnv,
		// The Teams inbound receiver's audience and callers: one that could
		// set them would choose who may post onto the Teams queue.
		credentialProxyTeamsInboundAudienceEnvVar,
		credentialProxyTeamsInboundCallersEnvVar,
		// The report reader's audience, callers and the gateway's pair
		// (a2a_report_reader.go, a2aReportsEnvNames).
		credentialProxyA2AReportsAudienceEnvVar,
		credentialProxyA2AReportsCallersEnvVar,
		a2aReportStoreURLEnvVar,
		a2aReportStoreTokenFileEnvVar,
		// One that could set the Teams caller word would open the broker's
		// Teams routes to the a2a-chat role on an install whose Teams stays
		// on Hermes, which is the reach the word exists to close.
		credentialProxyTeamsA2ACallerEnvVar,
		// The organization the token minter is bound to: one that could set
		// it would choose the owner the broker names to the minter. Rendered
		// only with a GitHub integration, so reserved by name.
		"GITHUB_ORG",
		// And one that could set CREDENTIAL_PROXY_SESSION_AUDIENCE to the
		// shell's audience would hand the session the shell's role.
		"CREDENTIAL_PROXY_SESSION_AUDIENCE",
		// One that could set the session callers could unbind the session
		// ServiceAccount from its audience, or bind another to it.
		"CREDENTIAL_PROXY_SESSION_CALLERS",
		// One that could set the MCP audience would decide who holds the mcp
		// role. The MCP pod's own pair is not merged with spec.deployment.env
		// at all; reserved here as well so no broker-side container can be
		// handed a name the MCP client reads.
		credentialProxyMCPAudienceEnvVar,
		// And one that could set the MCP callers could unbind the MCP
		// ServiceAccount from its audience, or bind another to it.
		credentialProxyMCPCallersEnvVar,
		// The scope role's four: one that could set the audience or the
		// callers would decide who holds the scope role, one that could
		// set the file would choose the declaration that bounds its
		// arguments, and one that could set the management project would
		// add a project its `clusters list` takes.
		credentialProxyScopeAudienceEnvVar,
		credentialProxyScopeCallersEnvVar,
		credentialProxyScopeFileEnvVar,
		credentialProxyScopeManagementProjectEnvVar,
		// One that could set the hold file would lift an operator's hold;
		// one that could set the watcher's ccc-watch config file would bypass
		// spec.harness.eventWatcher.capacityMetricsEnabled.
		credentialProxyHoldFileEnvVar,
		watcherHoldFileEnvVar,
		watcherCCCWatchConfigFileEnv,
		credentialProxyCuratorAudienceEnvVar,
		credentialProxyCuratorCallersEnvVar,
		a2aMCPBrokerURLEnvVar,
		a2aMCPBrokerTokenFileEnvVar,
		// The profile role's variables, by name because each is rendered
		// only with a profile caller. One that could set the audience or the
		// identity map (or the file it is read from, which also turns the
		// environment's map off) would decide who holds the profile role and
		// as which (profile, tier); one that could set the signing keys would
		// choose whose task credentials the broker trusts, and so which
		// cluster a profile task's calls are confined to; one that could set
		// the lifetime would choose how long a credential lives. The map's
		// hash, rendered on a broker in rollout fallback, rolls it on a
		// binding and pins the file, and is reserved with it.
		credentialProxyProfileAudienceEnvVar,
		credentialProxyProfileIdentitiesEnvVar,
		credentialProxyProfileIdentitiesFileEnvVar,
		credentialProxyProfileIdentitiesSHA256EnvVar,
		credentialProxyTaskSigningKeysEnvVar,
		credentialProxyTaskCredentialMaxLifetimeEnvVar,
		// The dispatcher's seed path, which no broker-side container
		// reads; reserved so a CR can't hand one a seed file of its choosing.
		a2aTaskSigningSeedFileEnvVar,
		// The session role's two: one that could set the public keys would
		// choose whose session credentials the broker trusts, and the
		// gateway's seed path is reserved for the dispatcher's seed path's
		// reason.
		credentialProxySessionSigningKeysEnvVar,
		a2aSessionSigningSeedFileEnvVar,
		// One that could set the revocation switch would start the
		// revocation process on a broker the operator did not arm for it.
		credentialProxySessionRevocationsEnvVar,
		// The schedule tool's switch on the broker: one that could set it
		// would offer the tool where no run claims are minted.
		a2aMintRunClaimsEnvVar,
		// The revocation process's bus client reads these too: one that
		// could set the TLS server name would point its certificate check at
		// a name the bus does not carry, and one that could set the token
		// file would choose the bearer token it presents (the plugin env
		// drops both for the same reason). NATS_URL and NATS_CA_FILE are
		// already reserved through SensitiveEnvVars.
		a2aNATSTLSServerNameEnv,
		a2aBusTokenFileEnv,
		// One that could set the watcher audience would decide who holds the
		// watcher role; one that could set the subscription would point the
		// watcher relay at any subscription the broker's credential can pull;
		// and the two on agent-api-auth would point the watchers' token at a
		// listener of their own.
		"CREDENTIAL_PROXY_WATCHER_AUDIENCE",
		watcherSubscriptionEnvVar,
		watcherBrokerURLEnvVar,
		watcherBrokerTokenFileEnvVar,
		// The watchers' submit switch, rendered on agent-api-auth only with
		// spec.harness.tuning.triage.watcherSubmit on: one that could set it
		// would arm the submit path the field leaves off.
		triageSubmitEnvVar,
		// The platform Pub/Sub relay's set, by name: it is rendered only
		// when a plugin configures a Pub/Sub platform, so the managed-names
		// loop does not protect it on an install without one, and a CR
		// that set it would open the relay to whatever the broker's
		// credential can pull.
		platformPubsubSubscriptionsEnvVar,
		googleChatProjectIDEnvVar,
		googleChatServiceAccountEnvVar,
		"A2A_GOOGLE_CHAT_SUBSCRIPTION_NAME",
		// And the legacy subscription name by name, not only as a managed
		// name: under next with Chat the render no longer sets it, and a
		// CR that could would arm a second relay instance beside the A2A
		// one, or, naming the same subscription, refuse the broker's start.
		legacyGoogleChatSubscriptionEnvVar,
		"CREDENTIAL_PROXY_BOOTSTRAP_COMMAND",
		// The forge configuration is reserved whether or not the operator
		// renders one. It names which forges the broker builds and where
		// their tokens are, so a CR that could set it could hand the broker a
		// forge no declaration admitted -- or, on a GitHub-only install where
		// the operator sets nothing, point it at a file that is not there and
		// keep it from starting.
		vcsForgesEnv,
		// The same for the billing setting: set by the operator alone, so a CR
		// entry cannot turn billing queries on against tables of its choosing.
		billingExportEnv,
		// The listen address is reserved for the placements as well as for the
		// authentication: it is appended after this merge in every container
		// the sidecar split into, and an operator who set it to 127.0.0.1
		// through spec.deployment.env would take the credential proxy off the
		// network and break every wrapped CLI in the sandbox.
		"CREDENTIAL_PROXY_ENVOY_ADDRESS",
		"CREDENTIAL_PROXY_KUBE_CA_FILE",
		"CREDENTIAL_PROXY_KUBE_TOKEN_FILE",
		// The read-only kill switch. Unreserved, a one-line
		// `CREDENTIAL_PROXY_ENFORCE_READ_ONLY: "false"` under
		// spec.deployment.env turns off every refusal the policy makes --
		// for all commands, all agents and all clusters in the Pod, with no
		// expiry and nothing in the CR that reads like a security change.
		// A control that its own subject can switch off is not a control.
		//
		// Listed here as well as in SensitiveEnvVars, which this loop already
		// folds in above, because the two do different jobs: the webhook's
		// rejection is the explanation and this drop is the enforcement. The
		// chart defaults failurePolicy to Ignore, so a webhook that cannot be
		// reached admits the CR with validation skipped, and this line is
		// what still holds when that happens.
		"CREDENTIAL_PROXY_ENFORCE_READ_ONLY",
		"CREDENTIAL_PROXY_MAX_OUTPUT_BYTES",
		// In `managed` only when spec.deployment.env names a tier the
		// normalisation keeps (kubectlCostTier); reserved by name so a
		// valueFrom or an unnormalised literal never reaches the broker.
		envKubectlCostTier,
		// The incident count's two settings. In `managed` only when
		// spec.deployment.env gives a literal (incidentCountEnv); reserved by
		// name so a valueFrom never reaches the broker, which must not keep
		// a listing for a count the agent container never runs.
		envIncidentTriageOpenPullRequest,
		envIncidentTriageMaxOpenPullRequests,
		"CREDENTIAL_PROXY_MAX_REQUEST_BYTES",
		"CREDENTIAL_PROXY_POLICY",
		// Both port variables are in the broker's `managed` (buildCredentialProxyEnv)
		// and so reserved there by the loop above; listed for buildAgentAPIAuthEnv,
		// whose managed set carries neither, and whose credential_proxy.py parses
		// CREDENTIAL_PROXY_PORT as an integer before the api-proxy role returns.
		credentialProxyPortEnv,
		credentialProxyMetricsPortEnv,
		"CREDENTIAL_PROXY_ROLE",
		// Same argument as the authentication settings above, one layer over.
		// A plugin that could set CREDENTIAL_PROXY_SCOPED_SA_POOL would switch
		// the broker back onto the agent's own project-wide identity, and one
		// that could set the FILE variable would point it at a mapping of its
		// own choosing — naming, for instance, an account it would rather be.
		//
		// The flag is in `managed` on every render, so the loop above already
		// reserves it and this line is belt and braces. The FILE variable is
		// only in `managed` when a pool is configured, so on an install with no
		// pool this line is the only thing reserving it.
		"CREDENTIAL_PROXY_SCOPED_SA_POOL",
		"CREDENTIAL_PROXY_SCOPED_SA_POOL_FILE",
		// The repositories the pull-request bases pin. A plugin that could set
		// it would pin a repository to a branch of its own choosing, or, by
		// replacing the operator's value, lift a pin. It is only in `managed`
		// when a repository sets baseBranch, so on an install without one this
		// line is the only thing reserving it.
		credentialProxyPinnedBasesEnv,
		// The file the broker reads them from: one that could set it would
		// point the broker at a list of its own.
		credentialProxyPinnedBasesFileEnv,
		// The digest the broker holds that file to: one that could set it
		// would make the broker refuse the operator's list, or accept
		// another.
		credentialProxyPinnedBasesDigestEnv,
		// The table of streams: one that could set it would give a stream a
		// write to the findings queue that no built-in row declares. In the
		// broker's managed set on every render; listed by name for
		// agent-api-auth, whose managed set does not carry it, so a
		// spec.deployment.env entry never reaches that container either.
		credentialProxyFindingsWriteStreamsEnv,
		"CREDENTIAL_PROXY_STATE_DIR",
		"CREDENTIAL_PROXY_TIMEOUT_SECONDS",
		"CREDENTIAL_PROXY_UNIX_SOCKET",
		"CREDENTIAL_PROXY_WORKSPACE_ROOT",
		// These seventeen are appended by buildAgentAPIAuthSidecar after this merge
		// runs, so none is in `managed` above and none reserves its own name.
		// Without them here a same-named entry in spec.deployment.env is kept
		// and the operator's is appended alongside it — two entries with one
		// name. That is not last-wins: `containers[].env` is a listType=map,
		// and server-side apply rejects the whole Deployment rather than
		// resolving the duplicate, so the agent stops reconciling entirely.
		"EVENT_WATCHER_CLUSTER_NAME",
		"EVENT_WATCHER_ENABLED",
		eventWatcherMemoryLimitEnv,
		eventWatcherMetricsPortEnv,
		scopeFileEnvKey,
		resolvedScopeFileEnvKey,
		scopeClustersFileEnvKey,
		scopePublisherManagementProjectEnvVar,
		eventWatcherClusterLocationEnv,
		driftDetectorEnabledEnv,
		driftDetectorProjectEnv,
		driftDetectorLocationEnv,
		driftDetectorClusterNameEnv,
		driftDetectorSubscriptionEnv,
		driftDetectorGitopsManagersEnv,
		driftDetectorOwnReleaseEnv,
		driftDetectorMemoryLimitEnv,
		// Not every DRIFT_DETECTOR_* name belongs on this list, and the eight
		// above are not here for being drift variables. They are here because
		// buildAgentAPIAuthSidecar appends each one after this merge, so an
		// unreserved name would duplicate and stall the apply, as the note
		// above says. DRIFT_DETECTOR_LOG_DROPPED is read by
		// deploy/shared/start-services.sh and written by nothing, so it is
		// absent on purpose: adding it for symmetry with its siblings is the
		// one edit that stops an operator setting it through
		// spec.deployment.env from reaching the detector at all, and nothing
		// in the render would fail to say so.
		"KSA_TOKEN_FILE",
		"TOKEN_BROKER_URL",
		// Rendered only when spec.proxy.trustCABundleForCloudAPIRelay is true;
		// reserved by name so spec.deployment.env cannot opt the Cloud API
		// relay into trusting a non-public CA bundle.
		agentv1alpha1.CredentialProxyCloudAPIRelayCABundleEnv,
		agentv1alpha1.GoogleCloudUniverseDomainEnv,
		agentv1alpha1.CloudSDKUniverseDomainEnv,
		agentv1alpha1.KubeProxyUniverseDomainEnv,
	} {
		reserved[name] = struct{}{}
	}
	// The audit-report store's names (auditReportStoreEnvNames) and broker
	// active-standby control env vars.
	for _, name := range auditReportStoreEnvNames {
		reserved[name] = struct{}{}
	}
	// The findings listener's names (findingsListenerEnvNames).
	for _, name := range findingsListenerEnvNames {
		reserved[name] = struct{}{}
	}
	reserved[credentialProxyPlannerProfileEnv] = struct{}{}
	reserved[credentialProxyStandbyEnv] = struct{}{}
	reserved[credentialProxyControlFileEnv] = struct{}{}
	reserved[credentialProxyPeerHealthURLEnv] = struct{}{}

	result := append([]corev1.EnvVar{}, managed...)
	for _, env := range custom {
		if _, found := reserved[env.Name]; !found && !agentv1alpha1.IsSensitiveEnvVar(env.Name) {
			result = append(result, env)
		}
	}
	// No dedup pass over `custom` here, deliberately. The reserved set above
	// closes managed-vs-custom: every `managed` name is in it. Custom-vs-custom
	// is closed a layer earlier -- `custom` is `spec.deployment.env` and
	// nothing else, and DeploymentSpec.Env carries +listType=map
	// +listMapKey=name, so the API server refuses a CR that repeats a name
	// before the operator ever sees it. Adding `lastWinsEnv` here would read as
	// though that were in doubt.
	return result
}

// safeSandboxEnvOverrides preserves non-secret telemetry customization without
// copying arbitrary deployment environment variables into the agent sandbox.
func safeSandboxEnvOverrides(custom []corev1.EnvVar) []corev1.EnvVar {
	// An allowlist, not a denylist: this env reaches the agent sandbox, so a
	// variable earns a place here only if an arbitrary value for it cannot
	// redirect state, grant access, or run code the image does not already
	// ship. Telemetry destinations qualify, and so do the alert ceilings —
	// they bound how many notifications the session server posts in a day
	// and nothing else. A path, a credential or an image reference would not.
	//
	// EOD_EXCLUDE_NAMESPACES is the end-of-day recap's only tunable. It
	// narrows what its listing prints and reaches nothing the notifier does: no
	// event stops being forwarded, no alert stops being posted, and a ceiling
	// drop or a failed delivery in an excluded namespace is still counted and
	// still withholds the recap's all-clear — `eod_report_generator.py` flags
	// an excluded row rather than skipping it, so the loop keeps tallying it.
	// That is the property this allowlist entry rests on: no value of
	// EOD_EXCLUDE_NAMESPACES can tune the recap into hiding a withheld alert
	// or a refused post.
	//
	// It buys less than that in one respect, and the difference is worth
	// stating rather than rounding off. What an exclusion does reach is the
	// informational tally, which is the point of it, and the exclusion count
	// is deliberately not a veto term — so a day whose only informational
	// churn sat in an excluded namespace still grades green, over a window the
	// recap did not fully read. The scope caveat rides a qualifier line in the
	// report body instead. The bound is that the overclaim is confined to
	// informational churn; the two alert tallies above are what an operator
	// setting this variable cannot touch.
	//
	// Any value parses: `excluded_namespaces` comma-splits the string and
	// matches the parts literally, so an arbitrary one names namespaces that do
	// not exist and excludes nothing. There is no validation to fail.
	//
	// FEEDBACK_PROMPT_ENABLED and FEEDBACK_PROMPT_DELAY are the feedback
	// prompt's two per-install settings (`feedback_prompt.py`, a `no_agent`
	// cron script). The first turns one fixed chat message off, the second
	// moves when it is sent; neither names a path, a URL, a credential or an
	// image, and a value that does not parse fails the run (exit 1, the reason
	// on stderr, reported in chat like any other script failure) before the
	// script arms or prints, so an arbitrary value reaches nothing but that
	// one message and its own failure report.
	//
	// KAGE_SLACK_UX switches between code paths already in the image, all of
	// them about Slack. It is compared against `FLAG_ON_VALUES` in
	// `slack_presenter.py`; unset is on, the image default, and any other value
	// is off, so passing it through is how an install opts out. It names
	// no path, URL, credential or image, and no value of it adds a destination
	// or a credential. Its writes go only to Slack, in the channels and threads
	// the gateway already serves, among them a reaction on an ask, a click's
	// rewrite of the clicked message (or, when Slack refuses it, the same
	// answered line posted in the thread), and an incident alert's edit into
	// its options, apart from one: the title of an event alert's thread,
	// recorded on that alert's own routing row in the local Session KV
	// database. Each effect it switches, one per change that ships it:
	//
	//   - Clicks: a click on a choice runs as the clicker's turn under the
	//     adapter's own authorization, and the clicked message is rewritten to
	//     name who chose what.
	//   - Incident alerts: a crashloop alert posts to Slack as a one-line
	//     headline, and the event watcher records a title for the alert's
	//     thread on its routing row, which the thread status reads; an
	//     incident alert's triage options post as an edit of the alert, with a
	//     button per option and the report folded; the Session KV database is
	//     otherwise read, read-only, to tell an alert's thread from any other
	//     and to read that title; and before an option click counts, the alert's
	//     thread is read once (conversations.replies, the existing token and
	//     scopes) to see whether someone the agent answers typed apply since
	//     the options appeared, which drops the click.
	//   - Pull requests and questions: an opened pull request and a question a
	//     card waits on post in the thread as messages of their own, with
	//     buttons; the wake for a question already posted carries a note
	//     telling the Planning Agent not to ask it again, nor to reply after
	//     carrying the answer to the card, the one effect that reaches a
	//     model; once the card resumes, the question's thread is read once
	//     (conversations.replies, the existing token and scopes) for the first
	//     reply a person typed, and the names it shows are looked up with
	//     users.info, cached per user, so the settled question shows who answered.
	//   - Reactions: which reaction goes on an ask and when it settles.
	//   - Reports: a fleet-audit cron report and the first inventory report
	//     post as Block Kit, laid out again as a headline and the top findings
	//     (the audit's rest counted and left to its ledger, the inventory's
	//     behind a "See all" button), through the A2A gateway's
	//     notify route to the channel or thread the report was already
	//     bound for; the audit's counts come from its ledger issue, read
	//     through the forge broker.
	//   - Thread status: less of a delegated card's delivery posts in the
	//     thread, the thread's cards show as one plan message, and Slack shows
	//     a session status and title on the thread.
	//   - Harness messages: the harness's own Slack messages (the
	//     scheduled-report wrapper, the heartbeat's tool trace, the
	//     back-online notices, and the steer and provider-auth failure
	//     replies) are reworded or left out.
	//   - Finished answers: a completed card's answer posts as its first
	//     sentence in bold with the rest in a collapsed "why" fold and a
	//     closing question below it, in the same thread, with the same text.
	allowed := map[string]struct{}{
		"ALERT_DAILY_LIMIT_CRITICAL": {},
		// Not a severity, unlike its three neighbours: the drift detector's
		// records display as Warning and bill a bucket of their own, so
		// `alert_quota` is keyed on "GitOpsDrift" and this is the variable that
		// tunes it (DRIFT_QUOTA_KEY in session_kv_server.py). It earns the same
		// place here for the same reason the others do — it bounds a count of
		// chat messages and reaches nothing else.
		"ALERT_DAILY_LIMIT_DRIFT":   {},
		"ALERT_DAILY_LIMIT_INFO":    {},
		"ALERT_DAILY_LIMIT_WARNING": {},
		// Deliberately no DRIFT_DETECTOR_LOG_DROPPED here, though
		// deploy/shared/start-services.sh reads it. This list governs the agent
		// sandbox container; the detector runs in the credential-proxy sidecar
		// (deploy/docker/Dockerfile), which takes spec.deployment.env through
		// mergeCredentialProxyEnv instead — a denylist, so an unreserved name
		// passes through without being named anywhere. An entry here would copy
		// the variable into a container that never reads it.
		"EOD_EXCLUDE_NAMESPACES":      {},
		"FEEDBACK_PROMPT_DELAY":       {},
		"FEEDBACK_PROMPT_ENABLED":     {},
		"KAGE_SLACK_UX":               {},
		envHermesOtelEnabled:          {},
		"OTEL_EXPORTER_OTLP_ENDPOINT": {},
		"OTEL_EXPORTER_OTLP_PROTOCOL": {},
		"OTEL_RESOURCE_ATTRIBUTES":    {},
		"OTEL_SDK_DISABLED":           {},
		"OTEL_SERVICE_NAME":           {},

		// The findings queue's pacing limits (`findings_queue.pacing_limits`,
		// read by the `no_agent` scripts `findings_nudge.py` and
		// `bootstrap_handoff.py`, which passes them to the first inventory
		// report's selection): how many findings are added to chat, and from
		// which UTC hour. Each is parsed as a whole number, and a value that
		// does not parse, is negative, or is not an hour falls back to its
		// default, so an arbitrary value bounds a count of chat messages and
		// reaches nothing else. Kept apart from the block above so gofmt does not realign it.
		"FINDINGS_DAILY_CRITICALS":        {},
		"FINDINGS_FIRST_REPORT_CRITICALS": {},
		"FINDINGS_NONCRITICAL_AFTER_HOUR": {},
		"FINDINGS_NONCRITICAL_MAX":        {},

		// The daily `leeway-watch` sweep's alert thresholds (`leeway_watch.py`,
		// a `no_agent` cron script): the lowest severity it reports, the
		// lowest drift and fullest-zone share a topology finding needs, how far
		// past its pigeonhole floor an unknown-cause skew must be, and how many
		// days pass before an open finding is posted again. Each is a severity
		// word or a number checked against a range, and a value that does not
		// parse or is out of range means its default, so an arbitrary value
		// only filters which findings the sweep posts and keeps in its report
		// (and the `topology-skew` topic that carries the report), and how
		// often it re-posts them, at most once per daily run. That is the
		// point of setting them, and it reaches nothing else: no value names a
		// cluster, a path or a credential. LEEWAY_WATCH_CLUSTERS and
		// LEEWAY_WATCH_PROJECTS, which choose what the sweep reads, and
		// LEEWAY_WATCH_HOME, a path, are deliberately not here.
		"LEEWAY_WATCH_MIN_DRIFT":             {},
		"LEEWAY_WATCH_MIN_EXCESS_OVER_FLOOR": {},
		"LEEWAY_WATCH_MIN_MAX_DOMAIN_SHARE":  {},
		"LEEWAY_WATCH_MIN_SEVERITY":          {},
		"LEEWAY_WATCH_REFRESH_DAYS":          {},

		// Seconds a workload's admitted event folds its later events into
		// one incident (INCIDENT_WORKLOAD_DEDUP_SECONDS in
		// session_kv_server.py). The container carries the default
		// (incidentWorkloadDedupDefaultSeconds); an entry here replaces it,
		// and "0" turns folding off. Parsed as a whole number and capped at a
		// day, and a value that does not parse means the default, so it
		// bounds a count of chat messages and triage turns and reaches
		// nothing else.
		"INCIDENT_WORKLOAD_DEDUP_SECONDS": {},

		// "true" has an event triage also file a card that opens the
		// report's recommended fix as a GitOps pull request, without waiting
		// for a human `apply` (INCIDENT_TRIAGE_OPEN_PULL_REQUEST in
		// session_kv_server.py). Any other value, unset included, is off. It
		// changes which cards the front door files and nothing else: the pull
		// request still goes through submit-suggestion and a human merges it.
		"INCIDENT_TRIAGE_OPEN_PULL_REQUEST": {},

		// The most triage pull requests open or being opened at once while
		// the switch above is on (INCIDENT_TRIAGE_MAX_OPEN_PULL_REQUESTS in
		// session_kv_server.py). Parsed as a whole number, and a value that
		// does not parse, is negative or is 0 means no limit, so it bounds a
		// count of pull requests and reaches nothing else.
		"INCIDENT_TRIAGE_MAX_OPEN_PULL_REQUESTS": {},

		// How many Cluster Agent profiles one reconcile run scaffolds before it
		// leaves the rest for the next run (MAX_CREATES_PER_RUN_ENV in
		// cluster_agent_reconcile.py). Parsed as a whole number; anything but a
		// positive integer reads as the default, so an arbitrary value bounds
		// how many profiles a run creates and reaches nothing else.
		"BOOTSTRAP_MAX_CREATES_PER_TICK": {},

		// The group size above which the front door's injected roster counts
		// a shared-role group (the Cluster Agents) by project and location
		// instead of naming each (agents/chat/scripts/agent_roster.py,
		// summary_threshold; default 20). Parsed as a whole number of zero
		// or more, and any other value means the default, so it changes how
		// many names one block of prompt text carries and reaches nothing
		// else: the names it withholds come back through the same module's
		// list_agents filter, and no value adds an agent, a path or a
		// destination.
		"KUBEAGENTS_ROSTER_SUMMARY_THRESHOLD": {},

		// The idle policy's two thresholds, in days
		// (agents/chat/scripts/cron_idle_policy.py): after this many days
		// without a chat message the dispatcher holds the Platform Agent's
		// model-run cron jobs to once a window, and after the second it holds
		// them until a message arrives. Each is parsed as a whole number; `0`
		// turns its stage off and anything else means the default. A value
		// changes only how often jobs already on the roster run, by moving
		// their next_run_at in the profile's own store, and adds no job, path,
		// destination or credential.
		"CRON_IDLE_HIBERNATE_DAYS": {},
		"CRON_IDLE_THROTTLE_DAYS":  {},

		// The catch-up policy's step, in minutes
		// (agents/chat/scripts/cron_catch_up_policy.py): after a pause the
		// dispatcher skips a model-run cron job's catch-up when it is a whole
		// period late and releases the rest this far apart. Parsed as a whole
		// number; `0` turns the policy off and anything else means the
		// default. Like the two above it changes only when jobs already on
		// the roster run, by moving their next_run_at in the profile's own
		// store, and adds no job, path, destination or credential.
		"CRON_CATCH_UP_STAGGER_MINUTES": {},

		// The eval run tag switch (deploy/docker/patches/eval_run_tag.py),
		// which the chart renders from platformAgent.deployment.evalRunTags
		// and only the eval deploy turns on. `1` (or true/yes/on) makes the
		// API server record an incoming X-Kube-Agents-Eval-Run per session,
		// stamps it on the cards that session files, and adds it to the
		// headers of the agent's model requests, which the replay proxy logs
		// and strips; any other value is off. It adds no path, destination,
		// credential or code, and changes nothing the model reads.
		"KUBEAGENTS_EVAL_RUN_TAGS": {},

		// The post-merge check's per-step cap on the records one run reads
		// from the forge and the clusters (READS_PER_TICK_ENV in
		// post_merge_check.py; default 20). Parsed as a whole number from 1
		// to 25, and anything else means the default, so it bounds how much
		// one run reads and adds no job, path, destination or credential.
		"POST_MERGE_READS_PER_TICK": {},

		// Whether the pull request comment sweep reads the broker's kept
		// listing of the install's open proposals before it asks a repository
		// (PR_LISTING_ENV in github_scan_gate.py). "on" and "off", and the
		// other spellings in PR_LISTING_ON_VALUES and PR_LISTING_OFF_VALUES
		// there, decide it; unset, and any other value, leaves the choice to
		// the count of managed repositories. Either way the sweep reads the same
		// repositories with the same credential, so it changes how many
		// forge calls a run makes and adds no job, path, destination or
		// credential.
		"PR_AGENT_SHARED_LISTING": {},
	}
	// KAGE_SLACK_UX also gates Slack's agent-view manifest text
	// (`apply_slack_agent_view.py`), under the same
	// bound: fixed strings in the image, chosen by the flag and nothing else.
	var result []corev1.EnvVar
	for _, env := range custom {
		// Only literal values are copied. A ValueFrom source can reference a
		// Secret even when its environment variable name is allowlisted.
		if _, ok := allowed[env.Name]; ok && env.ValueFrom == nil {
			result = append(result, env)
		}
	}
	return result
}

// isHermesOtelForced checks whether spec.deployment.env explicitly force-enables the hermes_otel plugin.
func isHermesOtelForced(agent *agentv1alpha1.PlatformAgent) bool {
	if agent == nil || agent.Spec.Deployment == nil {
		return false
	}
	for _, env := range agent.Spec.Deployment.Env {
		if env.Name == envHermesOtelEnabled && strings.EqualFold(strings.TrimSpace(env.Value), "true") {
			return true
		}
	}
	return false
}

// buildEventWatcherKubeconfigVolume is the kubeconfig the broker writes for the
// event-watcher. It belongs to the event-watcher container, so when the broker
// moves to its own Pod this stays here as well as going there.
func buildEventWatcherKubeconfigVolume() corev1.Volume {
	return corev1.Volume{Name: eventWatcherKubeconfigVolumeName, VolumeSource: corev1.VolumeSource{
		EmptyDir: &corev1.EmptyDirVolumeSource{Medium: corev1.StorageMediumMemory, SizeLimit: ptr.To(resource.MustParse("1Mi"))},
	}}
}

// buildEventWatcherTokenVolume is a default-audience ServiceAccount token with
// the cluster CA and namespace beside it — the conventional in-cluster client
// bundle. The event-watcher authenticates to the API server with it, and when
// the broker is split it makes the broker's TokenReview call with it too.
func buildEventWatcherTokenVolume() corev1.Volume {
	return corev1.Volume{Name: "event-watcher-ksa-token", VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{
		DefaultMode: ptr.To(int32(0400)),
		Sources: []corev1.VolumeProjection{
			{ServiceAccountToken: &corev1.ServiceAccountTokenProjection{ExpirationSeconds: ptr.To(int64(3600)), Path: "token"}},
			{ConfigMap: &corev1.ConfigMapProjection{
				LocalObjectReference: corev1.LocalObjectReference{Name: "kube-root-ca.crt"},
				Items:                []corev1.KeyToPath{{Key: "ca.crt", Path: "ca.crt"}},
			}},
			{DownwardAPI: &corev1.DownwardAPIProjection{Items: []corev1.DownwardAPIVolumeFile{{
				Path: "namespace", FieldRef: &corev1.ObjectFieldSelector{APIVersion: "v1", FieldPath: "metadata.namespace"},
			}}}},
		},
	}}}
}

func buildCredentialProxyVolumes(agent *agentv1alpha1.PlatformAgent) []corev1.Volume {
	return []corev1.Volume{
		{Name: "credential-proxy-policy", VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{LocalObjectReference: corev1.LocalObjectReference{Name: agent.Name + "-credential-proxy-policy"}}}},
		{Name: credentialProxyTmpVolumeName, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{SizeLimit: ptr.To(resource.MustParse(credentialProxyTmpSizeLimit))}}},
		{Name: credentialProxyStateVolumeName, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{SizeLimit: ptr.To(resource.MustParse(credentialProxyStateSizeLimit))}}},
		{Name: "credential-proxy-runtime", VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{Medium: corev1.StorageMediumMemory, SizeLimit: ptr.To(resource.MustParse("16Mi"))}}},
		buildEventWatcherKubeconfigVolume(),
		{Name: brokerMinterVolume, VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{
			DefaultMode: ptr.To(int32(0400)),
			Sources: []corev1.VolumeProjection{{ServiceAccountToken: &corev1.ServiceAccountTokenProjection{
				Audience: credentialProxyAudience, ExpirationSeconds: ptr.To(int64(3600)), Path: "token",
			}}},
		}}},
		buildEventWatcherTokenVolume(),
	}
}

func buildGitopsStateVolume(agent *agentv1alpha1.PlatformAgent) corev1.Volume {
	return corev1.Volume{
		Name: gitopsStateVolumeName,
		VolumeSource: corev1.VolumeSource{
			ConfigMap: &corev1.ConfigMapVolumeSource{
				LocalObjectReference: corev1.LocalObjectReference{
					Name: agent.Name + "-gitops-state",
				},
				DefaultMode: ptr.To(int32(0644)),
			},
		},
	}
}

// mountIntoContainer adds a mount to the named container, by name rather than
// by index: the container list is assembled from several builders and the
// indices move.
func mountIntoContainer(containers []corev1.Container, name string, mount corev1.VolumeMount) {
	for index := range containers {
		if containers[index].Name == name {
			containers[index].VolumeMounts = append(containers[index].VolumeMounts, mount)
			return
		}
	}
}

// resolveCredentialProxyImage returns the credential-proxy sidecar image. An
// explicit CREDENTIAL_PROXY_IMAGE env var wins; otherwise the image is derived
// from the resolved agent image — same registry and tag as the image the agent
// container actually runs, with the name platform-agent → credential-proxy —
// so agent and sidecar can never end up on different versions.
func resolveCredentialProxyImage(deployment *agentv1alpha1.DeploymentSpec) string {
	if override := os.Getenv(credentialProxyImageEnvVar); override != "" {
		return override
	}
	image := resolveAgentImage(deployment, defaultPlatformAgentImage())
	lastSlash := strings.LastIndex(image, "/")
	prefix, name := "", image
	if lastSlash >= 0 {
		prefix, name = image[:lastSlash+1], image[lastSlash+1:]
	}
	suffix := ""
	if digest := strings.Index(name, "@"); digest >= 0 {
		// The agent image's digest cannot name the proxy image; fall back to
		// the tag field or latest.
		name = name[:digest]
		sidecarTag := "latest"
		if deployment != nil && deployment.Tag != nil && *deployment.Tag != "" {
			suffix = ":" + *deployment.Tag
			sidecarTag = *deployment.Tag
		}
		manifestsLog.Info("digest-pinned agent image cannot pin the credential-proxy sidecar; using a mutable tag instead",
			"agentImage", image, "sidecarTag", sidecarTag)
	} else if tag := strings.LastIndex(name, ":"); tag >= 0 {
		suffix, name = name[tag:], name[:tag]
	}
	if name == "platform-agent" {
		name = "credential-proxy"
	} else {
		name += "-credential-proxy"
	}
	if suffix == "" {
		// The sidecar tag must follow the agent image, which on this path is
		// untagged or digest-pinned without a tag field — i.e. effectively
		// "latest", not the default platform-agent version.
		suffix = ":latest"
	}
	return prefix + name + suffix
}

// agentAPIProbe returns a probe that asks the Hermes API on loopback for one
// session. Callers supply the period, failure threshold and timeout, which is
// the only difference between the gateway's startup and readiness probes: the
// startup one has to cover a cold boot that scaffolds every profile onto a
// fresh PVC, while readiness afterwards should withdraw the pod quickly. The
// values, and why each is what it is, are the agentAPI*Probe* constants at the
// top of this file.
//
// /api/sessions is the endpoint the agent's own callers use — see the pubsub
// adapter and admin_console — and the Authorization: Bearer form is theirs too.
// It stays the probe's target although Hermes also serves an unauthenticated,
// constant GET /health: that route proves the listener and nothing else, while
// this one proves the bearer key the entrypoint handed the container matches
// the one the API server loaded (a disagreement holds the pod out of Ready
// instead of 401ing every in-pod caller quietly; docker-entrypoint.sh checks
// the same agreement before exec and names this probe in its warning) and
// that the session store the callers write to answers. Every timing is
// explicit, per the gke-reliability skill's
// rule 3; kubelet's 1-second default timeout is far too tight for a container
// this busy at boot. curl's --max-time sits agentAPIProbeCurlMarginSeconds
// under TimeoutSeconds, so a listener that accepts and then hangs is curl's
// exit 28 rather than kubelet's exec kill.
//
// The exit-7 branch is what makes this probe safe above one replica. At
// replicas > 1 the container runs leader_elect.py, and a pod that does not hold
// the lease never starts `hermes gateway run` at all — nothing binds 8642, so a
// plain curl probe would fail every attempt and kubelet would kill a standby
// that is doing exactly its job. curl exits 7 for "could not connect", which is
// precisely that state, so it counts as healthy while leader election is on.
// It is deliberately not tolerated on a single-replica agent, where nothing
// listening means the gateway is down.
//
// Tolerating 7 does not hide a dead leader: leader_elect.py exits with the
// gateway's own status when the process it started dies, so the container
// restarts rather than lingering unreachable. And it is a connection refusal
// only — a gateway that answers with 5xx exits 22, and a hung one 28, both of
// which still fail. Detecting the standby by looking for the process instead
// would not work: `hermes` is a shim that execs `s6-suid hermes $REAL "$@"`, so
// the string "hermes gateway run" never appears in any command line to match.
func agentAPIProbe(periodSeconds, failureThreshold, timeoutSeconds int32) *corev1.Probe {
	return &corev1.Probe{
		ProbeHandler: corev1.ProbeHandler{
			Exec: &corev1.ExecAction{
				Command: []string{
					"sh", "-c",
					fmt.Sprintf(`curl --fail --silent --show-error --max-time %d -o /dev/null `, timeoutSeconds-agentAPIProbeCurlMarginSeconds) +
						`-H "Authorization: Bearer $API_SERVER_KEY" ` +
						`http://127.0.0.1:8642/api/sessions?limit=1; rc=$?; ` +
						`[ "$rc" -eq 0 ] && exit 0; ` +
						`[ "$rc" -eq 7 ] && [ "$ENABLE_LEADER_ELECTION" = "true" ] && exit 0; ` +
						`exit "$rc"`,
				},
			},
		},
		InitialDelaySeconds: agentAPIProbeInitialDelaySeconds,
		PeriodSeconds:       periodSeconds,
		TimeoutSeconds:      timeoutSeconds,
		FailureThreshold:    failureThreshold,
	}
}

// buildBaseContainers generates the base containers for PlatformAgent.
// droppedVolumes is the set of hostPath, managed-claim and plugin-colliding
// volume names the render is leaving out of the Pod, from the caller, which
// needs it for the CR's own containers anyway; see hostPathVolumeNames,
// managedClaimVolumeNames and pluginVolumeCollisions.
func buildBaseContainers(agent *agentv1alpha1.PlatformAgent, image string, envVars []corev1.EnvVar, agentPlugins []*agentv1alpha1.AgentPlugin, isImageVolumeSupported bool, droppedVolumes map[string]bool) []corev1.Container {
	homeDir := defaultAgentHome
	if agent.Spec.Harness != nil && agent.Spec.Harness.Hermes != nil && agent.Spec.Harness.Hermes.AgentHome != "" {
		homeDir = agent.Spec.Harness.Hermes.AgentHome
	}

	pullPolicy := corev1.PullAlways
	var extraVolumeMounts []corev1.VolumeMount
	var storages []agentv1alpha1.StorageSpec
	if agent.Spec.Deployment != nil {
		if agent.Spec.Deployment.ImagePullPolicy != nil {
			pullPolicy = *agent.Spec.Deployment.ImagePullPolicy
		}
		// Filtered before dropTmpScratchIfClaimed reads the list, so a hostPath
		// mount at /tmp that the render is about to drop does not also take
		// the tmp-scratch emptyDir with it.
		extraVolumeMounts = stripVolumeMountsNamed(agent.Spec.Deployment.ExtraVolumeMounts, droppedVolumes)
		// Without the storages the render leaves out (podStorages), whose
		// volume is not rendered either.
		storages = podStorages(agent, attachedPluginVolumes(agentPlugins))
	}
	// The fifth user-authored mount surface, and the one the A5 reservation
	// missed. buildPodTemplateSpec strips the bus token out of sidecars,
	// initContainers, sidecarVolumes and extraVolumes; this list is read here
	// instead of there, and it is appended verbatim BOTH to the platform-agent
	// container below and to platform-agent-dashboard further down. A CR that
	// names the projected bus token here therefore puts the agent's own bus
	// identity into a second container -- see a2aStripBusTokenVolumeMounts.
	// The source half of the same reservation takes the mounts of any user
	// volume buildPodTemplateSpec dropped for what it projects or which
	// Secret it names; see a2aBusCredentialVolumeNames.
	// The watchers' broker token, on this fifth surface; see
	// watcherTokenSourceNames. In either mode.
	extraVolumeMounts = stripVolumeMountsNamed(extraVolumeMounts, watcherTokenSourceNames(agent))
	extraVolumeMounts = a2aStripBusTokenVolumeMounts(extraVolumeMounts)
	extraVolumeMounts = a2aStripCABundleMountPath(extraVolumeMounts)
	extraVolumeMounts = stripVolumeMountsNamed(extraVolumeMounts, a2aBusCredentialVolumeNames(agent))
	extraVolumeMounts = gatewayStripCredentialVolumeMounts(extraVolumeMounts)

	resources := resolveResources(agent.Spec.Deployment)

	var userVolumeMounts []corev1.VolumeMount
	if len(storages) > 0 {
		// A storage mounted at the bus CA bundle's path collides with the
		// operator's mount of it in this container (#3698); the claim and its
		// volume stay, only the mount goes.
		userVolumeMounts = append(userVolumeMounts, a2aStripCABundleMountPath(buildCustomStorageVolumeMounts(storages))...)
	}
	if len(extraVolumeMounts) > 0 {
		userVolumeMounts = append(userVolumeMounts, extraVolumeMounts...)
	}
	volumeMounts := append(dropTmpScratchIfClaimed(buildDefaultVolumeMounts(homeDir), userVolumeMounts), userVolumeMounts...)
	if scopePublisherRendered(agent) {
		volumeMounts = append(volumeMounts, corev1.VolumeMount{Name: resolvedScopeVolumeName, MountPath: resolvedScopeDir, ReadOnly: true},
			corev1.VolumeMount{Name: scopeClustersVolumeName, MountPath: scopeClustersDir, ReadOnly: true})
	}
	// The staged SSH key, read-only. Only the emptyDir the init container wrote —
	// the container that opens the connection has no reason to see the Secret mount
	// the init container read from.
	volumeMounts = append(volumeMounts, buildShellSandboxClientKeyMount())
	volumeMounts = append(volumeMounts, hermesCronMounts(agent)...)
	if a2aHomeChannelProjected(agent) {
		volumeMounts = append(volumeMounts, homeChannelProjectionMount(agentChatHomeDir))
	}

	// Args, never Command. Command replaces the image ENTRYPOINT
	// (/usr/local/bin/agent-entrypoint), and that script is what makes $HERMES_HOME
	// usable: it seeds the PVC from /opt/defaults, force-syncs scripts/, scaffolds the
	// platform profile, links the targeted plugin volumes, merges the operator's config
	// overlays and starts the Session KV server on 8699 that the event-watcher is pointed
	// at. Setting Command skipped all of it, so a leader-elected gateway came up against
	// an unpopulated home — no scripts/router_server.py for the router MCP server the
	// rendered config.yaml names, no platform profile, no KV server. Leaving Command
	// unset makes leader_elect.py the entrypoint's `exec "$@"` target instead: the setup
	// runs first, then the wrapper starts `hermes gateway run` on top of a built tree.
	var args []string

	replicas, _ := resolveDeploymentReplicasAndStrategy(agent.Spec.Deployment)
	switch {
	case replicas > 1:
		// The wrapper starts the gateway itself, so the profile reaches it through
		// gatewayProfileEnvVar rather than through this argv.
		args = []string{"/opt/hermes/.venv/bin/python3", fmt.Sprintf("%s/leader_elect.py", homeDir)}
	case platformFrontDoorEnabled(agent):
		// Overrides the image's CMD, which is a bare `hermes gateway run`. The flag is
		// global and pre-parsed: hermes_cli/main.py strips -p/--profile out of argv
		// before any import and re-points HERMES_HOME at the profile's home, so the
		// gateway comes up as the Platform Agent. `hermes gateway run --profile` would
		// not work — the subcommand has no such flag — and the position therefore
		// matters.
		args = []string{"hermes", "--profile", platformProfileName, "gateway", "run"}
	}

	for _, plugin := range agentPlugins {
		volumeMounts = append(volumeMounts, corev1.VolumeMount{
			Name:      buildPluginVolumeName(plugin.Name),
			MountPath: pluginMountPath(homeDir, plugin),
		})
	}

	// APPENDED LAST, and that position is the guard, not a style choice. It is not routed
	// through mergeEnvVars because this is the operator's own declaration rather than a
	// default a user may replace, and one caller can in fact try: `spec.deployment.env`
	// cannot reach this container (safeSandboxEnvOverrides copies a fixed allowlist and
	// drops the rest), but extractAgentPluginEnvVars copies an AgentPlugin's spec.env
	// verbatim into envVars with no allowlist at all. A plugin naming this variable would
	// otherwise turn the shared-state setup off for the whole agent, and the symptom —
	// plugins mounted but never enabled — would look like the plugin was broken rather
	// than the cause. Appending after the merge leaves the operator's entry last, and
	// lastWinsEnv below keeps the last of each name. Same mechanism, same reason, as
	// CREDENTIAL_PROXY_URL in buildPodTemplateSpec; both are pinned by tests, because a
	// reordering here is silent. What happens without that collapse is not the kubelet
	// picking a winner -- see the comment on lastWinsEnv below, which owns that.
	gatewayEnvVars := append(append([]corev1.EnvVar{}, envVars...), corev1.EnvVar{
		Name:  sharedStateSetupEnvVar,
		Value: sharedStateSetupOwner,
	}, corev1.EnvVar{
		// Appended after the merge for the same reason as the variable above: it has
		// to agree with the model in the generated profile config, and an override
		// that disagrees breaks every API-created session rather than failing visibly.
		Name:  apiServerModelEnvVar,
		Value: agentModelName,
	})

	// Appended last for the same reason as the two above: an AgentPlugin's spec.env
	// reaches envVars verbatim, and a plugin that named this variable would re-home the
	// gateway — or, worse, un-home it while the overlay still configures the platform
	// profile as the front door, leaving chat on the default profile while the toolsets,
	// ingress plugins and kanban settings meant for it sit on a profile receiving none.
	//
	// Which is why it is appended UNCONDITIONALLY, empty when the flag is off, rather
	// than only when there is a profile to name. Last-wins only settles a duplicate; a
	// name the operator never emits is not a duplicate, so a plugin declaring
	// HERMES_GATEWAY_PROFILE=platform on a flag-off install would be the only writer and
	// would re-home the gateway to a profile whose overlay carries no ingress keys at
	// all. Both readers treat empty as off — leader_elect.py falls back to the default
	// profile, and the entrypoint's platform_is_front_door tests for `platform`
	// exactly — so the off value is a real answer rather than a placeholder.
	frontDoorProfile := ""
	if platformFrontDoorEnabled(agent) {
		frontDoorProfile = platformProfileName
	}
	// On the gateway container, which owns the shared-state setup: that is where the
	// entrypoint merges the Platform Agent's cron roster and applies this. The hermes-bridge
	// sidecar copies this container's env and so carries it too, unread; the dashboard
	// sidecar, which runs the entrypoint without the setup, does not.
	gatewayEnvVars = append(gatewayEnvVars, builtinSchedulesEnv(agent))
	gatewayEnvVars = append(gatewayEnvVars, corev1.EnvVar{
		Name:  gatewayProfileEnvVar,
		Value: frontDoorProfile,
	})
	// The port the chat_metrics plugin binds, appended after the merge like the
	// watcher's metrics port on the sidecar and for the same reason: the
	// container port above and the policy rule name this one, and a CR that
	// moved the listener would leave both pointing at a port nothing answers on.
	gatewayEnvVars = append(gatewayEnvVars, corev1.EnvVar{
		Name:  chatMetricsPortEnv,
		Value: strconv.Itoa(int(chatMetricsPort)),
	})
	// The A2A gateway's default route, the same entry the gateway Deployment
	// carries (a2aDefaultAddresseeEnv, one resolver for both), so the agent
	// can tell whether a plain conversation reaches it or a session pod. The
	// hermes-bridge sidecar copies this container's env
	// (buildA2ABridgeContainer), so the bridge's runs carry it too. Nothing
	// in the pod reads it yet: the reader is coming with the platform agent
	// side of the sessions-by-default work (gke-labs#3658, part 4c: its
	// prompts, skills and session-kv scripts), and rendering it now means the
	// value is already in the pod the day that lands. Unconditional because
	// the A2A stack is: spec.mode is ignored and every install runs the
	// gateway. Appended after the merge like the entries
	// above, so an AgentPlugin's env cannot tell the agent a route the
	// gateway does not take.
	gatewayEnvVars = append(gatewayEnvVars, a2aDefaultAddresseeEnv(agent))

	// Every "appended after the merge" comment above rests on the kubelet collapsing a
	// repeated env name last-wins. The pod never reaches a kubelet. `Container.Env`
	// carries `patchMergeKey=name` and the controller applies server-side, so the API
	// server refuses the object before it exists:
	//
	//   .spec.template.spec.containers[name="platform-agent"].env:
	//   duplicate entries for key [name="HERMES_HOME_MODE"]
	//
	// So a plugin naming one of those variables did not lose the argument -- it stalled
	// the gateway's reconciliation outright, leaving the running pod on whatever it last
	// had and nothing in the Deployment to show why. Collapse here, once, at the only
	// point every append has already run, rather than at each of them; last-wins is the
	// semantics they were all written for, so this changes no rendered value.
	// The agent image's Hermes cron off-switch, only while Off is in effect
	// (platformagent_hermes_cron.go).
	gatewayEnvVars = append(gatewayEnvVars, hermesCronEnv(agent)...)
	gatewayEnvVars = lastWinsEnv(gatewayEnvVars)

	containers := []corev1.Container{
		{
			Name:            platformAgentContainerName,
			Image:           image,
			ImagePullPolicy: pullPolicy,
			Args:            args,
			Ports: []corev1.ContainerPort{
				{
					Name:          "api",
					ContainerPort: 8642,
				},
				// The chat_metrics plugin's /metrics, for the chart's PodMonitoring
				// and the usage poller (see chatMetricsPort).
				{
					Name:          chatMetricsPortName,
					ContainerPort: chatMetricsPort,
				},
			},
			Env:          gatewayEnvVars,
			Resources:    resources,
			VolumeMounts: volumeMounts,
			// Without these the Service publishes this pod the moment the container
			// process starts, minutes before the Hermes API binds :8642 — the
			// entrypoint scaffolds every profile onto the PVC before it execs the
			// gateway. Callers that resolve the Service in that window get
			// connection-refused from a pod Kubernetes calls Ready.
			//
			// exec, not httpGet: API_SERVER_HOST is 127.0.0.1 (the sidecar's Envoy on
			// :8643 is what the Service targets), and kubelet dials the pod IP, so an
			// httpGet or tcpSocket probe would never reach a loopback listener. This
			// is the same shape as the credential proxy's own probe below.
			//
			// The bearer key is the non-secret loopback sentinel already in this
			// container's env, and API_SERVER_ENABLED is unconditionally true above,
			// so the probe is valid in every configuration.
			StartupProbe:    agentAPIProbe(agentAPIStartupProbePeriodSeconds, agentAPIStartupProbeFailureThreshold, agentAPIStartupProbeTimeoutSeconds),
			ReadinessProbe:  agentAPIProbe(agentAPIReadinessProbePeriodSeconds, agentAPIReadinessProbeFailureThreshold, agentAPIReadinessProbeTimeoutSeconds),
			SecurityContext: hardenedSecurityContext(),
		},
	}

	if isDashboardEnabled(agent) {
		dashboardEnvVars := []corev1.EnvVar{
			{
				Name:  "PLATFORM_AGENT_HOME",
				Value: homeDir,
			},
			{
				// Same value as the gateway's, and it has to be: this container loads the
				// same PVC config.yaml, so it must have the same operator pins overlaid on
				// top of it. Without this the dashboard would read the agent's own writes
				// unpinned — including a model endpoint or a front-door allowlist the
				// agent had changed for itself.
				Name:  "HERMES_MANAGED_DIR",
				Value: managedScopeDir,
			},
			{
				// Same value as the gateway's for a second reason: this container runs
				// Hermes against the same directories, so a different mode here would mean
				// the two containers took turns re-chmod'ing the PVC out from under each
				// other on every start.
				Name:  "HERMES_HOME_MODE",
				Value: hermesHomeMode,
			},
			{
				Name:  "HOME",
				Value: strings.TrimSuffix(homeDir, "/") + "/home",
			},
			{
				Name:  "SESSION_KV_DB_PATH",
				Value: sessionKVDBPath,
			},
			{
				// This container runs the same image, and so the same entrypoint, against
				// the same data PVC as the gateway — but without the plugin image volumes
				// or the overlay ConfigMap, which are mounted into the gateway container
				// only. The setup code therefore sees a different world here, and running
				// it undoes the gateway's pass: its prune_stale_links() reads the
				// gateway's fresh plugin link as dangling because the target path does not
				// exist in this container and removes it, and the overlay merge finds no
				// source directory and reverts what was already applied. The symptom lands
				// far away, as a kanban worker exiting with "Unknown skill(s)".
				Name:  sharedStateSetupEnvVar,
				Value: sharedStateSetupSkip,
			},
			// The skip above keeps this container out of the shared tree; this flag
			// answers the entrypoint's OTHER ownership question — which container of
			// the pod owns the per-pod singletons a lock cannot serialise. That is
			// the session KV server's fixed port (one process may hold :8699) and
			// the OTel service-name stamp, which this container would otherwise
			// blank because it has no OTEL_SERVICE_NAME of its own. It is `sidecar`
			// here and unset on the agent container, so an image running anywhere
			// else — plain docker, the kustomize bases, a cluster profile — is the
			// primary by default.
			{
				Name:  "PLATFORM_AGENT_ROLE",
				Value: "sidecar",
			},
		}

		dashboardVolumeMounts := []corev1.VolumeMount{
			{
				Name:      "platform-agent-data-vol",
				MountPath: homeDir,
			},
			{
				// The gateway's arrangement exactly: the PVC's own config.yaml, with the
				// managed scope overlaid at load. That equality is the point. This
				// container used to subPath-mount the operator's render over
				// $HERMES_HOME/config.yaml instead, to guarantee SOME config existed on a
				// fresh volume before the gateway's setup pass seeded one — but a mount
				// cannot be conditional. It shadowed the PVC copy on every volume, so the
				// dashboard read a config the gateway never read, and narrowing
				// renderConfigYAML to the pinned subtrees silently narrowed this
				// container's entire config to them: no plugins.enabled, no kanban, no
				// toolsets, and no agent.disabled_toolsets — the denylist that
				// agents/chat/config.yaml calls the authoritative guarantee that the
				// front door has no runtime tools of its own.
				//
				// The presence guarantee moved to where it can be conditional: the
				// non-owner branch at step 1.5 of deploy/shared/docker-entrypoint.sh waits
				// (bounded) for $TARGET_DIR/config.yaml before exec'ing. Anything added to
				// the render from here on reaches both containers or neither.
				Name:      managedVolumeName,
				MountPath: managedScopeDir,
				ReadOnly:  true,
			},
			{
				Name:      "system-metadata",
				MountPath: path.Dir(sessionKVDBPath),
				SubPath:   "session",
			},
			{
				// Same emptyDir the gateway gets. Sharing it is not a new channel:
				// these two containers already run the same image against the same
				// data PVC, so they are one trust domain either way.
				Name:      tmpScratchVolumeName,
				MountPath: "/tmp",
			},
		}

		// What keeps this container out of the shared tree is AGENT_SHARED_STATE_SETUP
		// above, not these Args. The entrypoint's argv fallback would also exclude
		// `hermes dashboard`, but only by accident of the word `gateway` being absent —
		// which is how the leader-election gateway used to be excluded too.
		containers = append(containers, corev1.Container{
			Name:            dashboardContainerName,
			Image:           image,
			ImagePullPolicy: pullPolicy,
			Args:            []string{"hermes", "dashboard"},
			Ports: []corev1.ContainerPort{
				{
					Name:          "dashboard",
					ContainerPort: dashboardPort,
				},
			},
			Env: dashboardEnvVars,
			// Limits remain 1 CPU / 2Gi pending live working-set measurement (#1635):
			// lowering limits.memory without measurement risks OOMKilling the container,
			// and Pod readiness is the AND of every container, so an OOM-looping dashboard
			// withdraws the agent API on :8642 and drives the CR to Ready=False.
			Resources: corev1.ResourceRequirements{
				Requests: corev1.ResourceList{
					corev1.ResourceCPU:    resource.MustParse("256m"),
					corev1.ResourceMemory: resource.MustParse("512Mi"),
				},
				Limits: corev1.ResourceList{
					corev1.ResourceCPU:    resource.MustParse("1"),
					corev1.ResourceMemory: resource.MustParse("2Gi"),
				},
			},
			// Through the same guard as the gateway's list above. extraVolumeMounts
			// reaches both containers, so a CR claiming /tmp collides here too.
			VolumeMounts: append(dropTmpScratchIfClaimed(dashboardVolumeMounts, extraVolumeMounts), extraVolumeMounts...),
			// What this buys is not what a probe on a serving container buys. The
			// Service's :9119 endpoint is unreachable over the pod network either
			// way (see dashboardPort), so nothing is being kept out of rotation.
			// Pod readiness is the AND of every container, so this reports a
			// broken dashboard through the pod's own Ready condition — and, the
			// other side of the same coin, a dashboard that hangs or OOM-loops
			// now withdraws the agent API on :8642 with it. That coupling is the
			// price of reporting it at all; the alternative is no probe here,
			// which leaves a dead dashboard silent.
			//
			// exec on loopback, not tcpSocket. `hermes dashboard` takes no --host
			// argument here and the CLI's default is 127.0.0.1, so a tcpSocket probe
			// — which kubelet dials against the pod IP — was refused on every
			// attempt and this container never went Ready. That held the whole pod
			// NotReady, drove the CR to Ready=False, and failed the install's
			// rollout gate on any install that did not pin dashboardEnabled=false
			// (#822). The comment this replaces asserted the opposite binding.
			// Same shape, and the same reason, as agentAPIProbe above.
			//
			// Binding all interfaces instead is not the smaller fix, and not just
			// because no auth provider is configured: the dashboard's auth gate
			// keys on the bind host, so 0.0.0.0 switches authentication on and the
			// server then exits at startup rather than serve unauthenticated. The
			// loopback bind is what keeps it usable. scripts/hermes-dashboard-
			// tunnel.py is canonical on that and on how a human reaches it.
			//
			// No --fail and no health path: `hermes dashboard` exposes no health
			// endpoint we have verified, and demanding a 2xx from a guessed one
			// would 404 and hold the pod unready for the wrong reason. Without
			// --fail curl exits 0 on any HTTP status, so serving the SPA at / is
			// enough and so would be a 401. Plain http:// is right — that tunnel
			// script relays cleartext HTTP off this port.
			//
			// So the exit code passes straight through: 0 means it answered, 7
			// means connection refused — the exact state that made this container
			// never go Ready — and 28 means it accepted and then hung. --max-time
			// sits under TimeoutSeconds so 28 is curl's to report rather than
			// kubelet's to kill.
			ReadinessProbe: &corev1.Probe{
				ProbeHandler: corev1.ProbeHandler{
					Exec: &corev1.ExecAction{
						Command: []string{
							"sh", "-c",
							fmt.Sprintf("curl --silent --show-error --max-time 3 -o /dev/null http://127.0.0.1:%d/", dashboardPort),
						},
					},
				},
				InitialDelaySeconds: 5,
				PeriodSeconds:       15,
				TimeoutSeconds:      5,
				FailureThreshold:    3,
			},
			SecurityContext: hardenedSecurityContext(),
		})
	}

	containers = append(containers, corev1.Container{
		Name:  fluentBitContainerName,
		Image: fluentBitImage(),
		Args: []string{
			"-c",
			"/fluent-bit/etc/fluent-bit.conf",
		},
		Resources: corev1.ResourceRequirements{
			Requests: corev1.ResourceList{
				corev1.ResourceCPU:              resource.MustParse("100m"),
				corev1.ResourceEphemeralStorage: resource.MustParse("1Gi"),
				corev1.ResourceMemory:           resource.MustParse("128Mi"),
			},
			Limits: corev1.ResourceList{
				corev1.ResourceCPU:              resource.MustParse("500m"),
				corev1.ResourceEphemeralStorage: resource.MustParse("1Gi"),
				corev1.ResourceMemory:           resource.MustParse("256Mi"),
			},
		},
		VolumeMounts: []corev1.VolumeMount{
			{
				Name:      "platform-agent-data-vol",
				MountPath: fluentBitDataMount,
				ReadOnly:  true,
			},
			{
				Name:      "fluent-bit-config",
				MountPath: "/fluent-bit/etc/fluent-bit.conf",
				SubPath:   "fluent-bit.conf",
				ReadOnly:  true,
			},
			{
				Name:      "fluent-bit-config",
				MountPath: "/fluent-bit/etc/parsers.conf",
				SubPath:   "parsers.conf",
				ReadOnly:  true,
			},
			{
				Name:      "system-metadata",
				MountPath: fluentBitStateMount,
				SubPath:   fluentBitStateSubPathPrefix + agent.Name,
			},
		},
		// Read-only root and no /tmp, the only container here with neither. The config
		// above buffers in memory (Mem_Buf_Limit, no storage.path) and outputs to
		// stdout, so it writes nothing to the root filesystem. Its one writable path
		// is the cursor directory on the system-metadata claim (fluentBitStateMount),
		// which no other container the operator renders mounts: the agent and the
		// dashboard reach that claim only through subPath session, and only a CR's
		// spec.deployment.extraVolumeMounts could hand them its root. Handing it the
		// agent's tmp-scratch would only give an LLM-driven container a path into the
		// log shipper.
		SecurityContext: hardenedSecurityContext(),
	})

	// The k8s-event-watcher is not a container of its own. It runs inside
	// agent-api-auth, beside the Session KV server it posts to; see
	// buildAgentAPIAuthSidecar.

	return containers
}

// buildDefaultVolumes generates the default volumes for PlatformAgent
func buildDefaultVolumes(agent *agentv1alpha1.PlatformAgent) []corev1.Volume {
	vols := []corev1.Volume{
		{
			Name: platformAgentDataVolumeName,
			VolumeSource: corev1.VolumeSource{
				PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{
					ClaimName: agent.Name + "-data",
				},
			},
		},
		{
			Name: platformAgentConfigVolumeName,
			VolumeSource: corev1.VolumeSource{
				ConfigMap: &corev1.ConfigMapVolumeSource{
					LocalObjectReference: corev1.LocalObjectReference{
						Name: agent.Name + "-config",
					},
					DefaultMode: ptr.To(int32(0755)),
				},
			},
		},
		{
			// The same ConfigMap again, projected under the two names Hermes looks for in
			// a managed scope. Item-projected rather than a whole-directory mount so
			// /etc/hermes holds exactly config.yaml and .env — managed_scope.py reads
			// only those, and the profile overlays and leader_elect.py alongside them in
			// this ConfigMap have no business in an administrator policy directory.
			//
			// 0444: managed scope's v1 enforcement is filesystem permissions only —
			// hermes_cli/managed_scope.py says so in its module docstring, and the design
			// note it cites lives in the Hermes tree, not this one. The mount is already
			// ReadOnly; the mode makes the intent legible from the manifest.
			Name: managedVolumeName,
			VolumeSource: corev1.VolumeSource{
				ConfigMap: &corev1.ConfigMapVolumeSource{
					LocalObjectReference: corev1.LocalObjectReference{
						Name: agent.Name + "-config",
					},
					Items: []corev1.KeyToPath{
						{Key: managedConfigKey, Path: "config.yaml"},
						{Key: managedEnvKey, Path: ".env"},
					},
					DefaultMode: ptr.To(int32(0444)),
				},
			},
		},
		{
			// The scope declaration (scopeConfigKey), optional so that a ConfigMap
			// written by an operator predating the key mounts an empty directory instead
			// of holding the pod in ContainerCreating during a roll.
			Name: scopeVolumeName,
			VolumeSource: corev1.VolumeSource{
				ConfigMap: &corev1.ConfigMapVolumeSource{
					LocalObjectReference: corev1.LocalObjectReference{
						Name: agent.Name + "-config",
					},
					Items: []corev1.KeyToPath{
						{Key: scopeConfigKey, Path: scopeFileName},
					},
					Optional:    ptr.To(true),
					DefaultMode: ptr.To(int32(0444)),
				},
			},
		},
		{
			Name: fluentBitConfigVolumeName,
			VolumeSource: corev1.VolumeSource{
				ConfigMap: &corev1.ConfigMapVolumeSource{
					LocalObjectReference: corev1.LocalObjectReference{
						Name: agent.Name + "-fluent-bit-config",
					},
					DefaultMode: ptr.To(int32(420)),
				},
			},
		},
		{
			Name: systemMetadataVolumeName,
			VolumeSource: corev1.VolumeSource{
				PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{
					ClaimName: "system-metadata",
				},
			},
		},
		{
			Name: settingsVolumeName,
			VolumeSource: corev1.VolumeSource{
				ConfigMap: &corev1.ConfigMapVolumeSource{
					LocalObjectReference: corev1.LocalObjectReference{
						Name: settingsConfigMapName(agent),
					},
					DefaultMode: ptr.To(int32(0644)),
				},
			},
		},
		buildGitopsStateVolume(agent),
		{
			// Bounded, like every other scratch emptyDir here. Without a
			// sizeLimit a runaway write fills the node's ephemeral storage and the
			// kubelet evicts whoever it decides is the worst offender, which need
			// not be this pod. With one, the eviction is this pod, for a stated
			// reason, at a predictable threshold. Note that it is an eviction
			// either way: enforcing the limit as an in-container ENOSPC needs the
			// alpha LocalStorageCapacityIsolationFSQuotaMonitoring gate, which GKE
			// does not enable. 2Gi matches credential-proxy-tmp, the closest
			// analogue.
			//
			// Declared unconditionally, while dropTmpScratchIfClaimed can remove the
			// mount from both containers -- so a CR that claims /tmp itself leaves
			// this volume in the pod with nothing mounting it. That is legal and
			// inert: the kubelet creates an empty directory and no container sees it.
			// Making the declaration conditional would mean deciding it here from
			// state that lives in the mount builders, which buys a tidier pod spec
			// for a coupling that is easier to get wrong than this is to explain.
			Name: tmpScratchVolumeName,
			VolumeSource: corev1.VolumeSource{
				EmptyDir: &corev1.EmptyDirVolumeSource{
					SizeLimit: ptr.To(resource.MustParse("2Gi")),
				},
			},
		},
	}
	// The scope publisher's resolved scope, under mode next only (#5621): optional,
	// since the publisher writes the ConfigMap after the agent starts.
	if scopePublisherRendered(agent) {
		vols = append(vols, corev1.Volume{
			Name: resolvedScopeVolumeName,
			VolumeSource: corev1.VolumeSource{
				ConfigMap: &corev1.ConfigMapVolumeSource{
					LocalObjectReference: corev1.LocalObjectReference{Name: scopeResolvedConfigMapName(agent)},
					Items:                []corev1.KeyToPath{{Key: scopeResolvedDataKey, Path: scopeResolvedDataKey}},
					Optional:             ptr.To(true),
					DefaultMode:          ptr.To(int32(0444)),
				},
			},
		}, corev1.Volume{
			// The cluster listings' ConfigMap (#9662), optional too: a pod
			// never waits for it, before the publisher's first write or under
			// an operator that never applies it.
			Name: scopeClustersVolumeName,
			VolumeSource: corev1.VolumeSource{
				ConfigMap: &corev1.ConfigMapVolumeSource{
					LocalObjectReference: corev1.LocalObjectReference{Name: scopeClustersConfigMapName(agent)},
					Items:                []corev1.KeyToPath{{Key: scopeClustersDataKey, Path: scopeClustersDataKey}},
					Optional:             ptr.To(true),
					DefaultMode:          ptr.To(int32(0444)),
				},
			},
		})
	}
	// The Hermes cron yield list, only while Off is in effect.
	vols = append(vols, hermesCronVolumes(agent)...)
	return vols
}

// agentAllowsSecretsRead returns true only when spec.security.disallowSecretsRead
// is set to false; unset matches the new-install default of no `secrets` rule.
func agentAllowsSecretsRead(agent *agentv1alpha1.PlatformAgent) bool {
	if agent != nil && agent.Spec.Security != nil && agent.Spec.Security.DisallowSecretsRead != nil {
		return !*agent.Spec.Security.DisallowSecretsRead
	}
	return false
}

// buildMinimalPlatformRole generates the minimal read-only audit ClusterRole manifest
func buildMinimalPlatformRole(agent *agentv1alpha1.PlatformAgent) *rbacv1.ClusterRole {
	return buildMinimalPlatformRoleWithSecrets(agent, agentAllowsSecretsRead(agent))
}

func buildMinimalPlatformRoleWithSecrets(agent *agentv1alpha1.PlatformAgent, allowSecretsRead bool) *rbacv1.ClusterRole {
	coreResources := []string{
		"nodes", "namespaces", "pods", "pods/log", "services", "endpoints",
		"events", "persistentvolumes", "persistentvolumeclaims", "resourcequotas",
		"limitranges", "configmaps", "serviceaccounts",
	}
	if allowSecretsRead {
		coreResources = append(coreResources, "secrets")
	}
	return &rbacv1.ClusterRole{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "rbac.authorization.k8s.io/v1",
			Kind:       "ClusterRole",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name: fmt.Sprintf("kubeagents:minimal:%s:%s", agent.Namespace, agent.Name),
		},
		Rules: []rbacv1.PolicyRule{
			{
				APIGroups: []string{""},
				Resources: coreResources,
				Verbs:     []string{"get", "list", "watch"},
			},
			{
				APIGroups: []string{"metrics.k8s.io"},
				Resources: []string{"nodes", "pods"},
				Verbs:     []string{"get", "list"},
			},
			{
				APIGroups: []string{"apps"},
				Resources: []string{"deployments", "statefulsets", "daemonsets", "replicasets"},
				Verbs:     []string{"get", "list", "watch"},
			},
			{
				APIGroups: []string{"batch"},
				Resources: []string{"jobs", "cronjobs"},
				Verbs:     []string{"get", "list", "watch"},
			},
			{
				APIGroups: []string{"networking.k8s.io"},
				Resources: []string{"networkpolicies", "ingresses"},
				Verbs:     []string{"get", "list", "watch"},
			},
			{
				APIGroups: []string{"autoscaling"},
				Resources: []string{"horizontalpodautoscalers"},
				Verbs:     []string{"get", "list", "watch"},
			},
			{
				APIGroups: []string{"policy"},
				Resources: []string{"poddisruptionbudgets"},
				Verbs:     []string{"get", "list", "watch"},
			},
			{
				APIGroups: []string{"apiextensions.k8s.io"},
				Resources: []string{"customresourcedefinitions"},
				Verbs:     []string{"get", "list", "watch"},
			},
			// The GitOps reconcilers' sync objects: which repository and directory
			// syncs a cluster is often recorded only here, applied once by hand or
			// by an installer. The gitops-helm-chart skill reads it to decide how to
			// declare a chart; this grant merges after that skill, so the reader is in
			// the tree before the read is. Only the kinds that name a sync's source and
			// destination; HelmReleases, ApplicationSets, AppProjects and
			// HelmRepositories are not needed for that and stay out, as do Argo
			// CD's cluster and repository Secrets. An Application can still carry
			// inline Helm values and a Kustomization substitutions, which this
			// grant makes readable: the same exposure as the ConfigMap read above,
			// accepted for now. Inert where the CRDs are absent.
			{
				APIGroups: []string{"argoproj.io"},
				Resources: []string{"applications"},
				Verbs:     []string{"get", "list", "watch"},
			},
			{
				APIGroups: []string{"kustomize.toolkit.fluxcd.io"},
				Resources: []string{"kustomizations"},
				Verbs:     []string{"get", "list", "watch"},
			},
			{
				APIGroups: []string{"source.toolkit.fluxcd.io"},
				Resources: []string{"gitrepositories", "ocirepositories"},
				Verbs:     []string{"get", "list", "watch"},
			},
			{
				APIGroups: []string{"configsync.gke.io"},
				Resources: []string{"rootsyncs", "reposyncs"},
				Verbs:     []string{"get", "list", "watch"},
			},
		},
	}
}

// buildPlatformLocalRole generates a namespace-scoped Role manifest for managing PlatformAgent CRs
func buildPlatformLocalRole(agent *agentv1alpha1.PlatformAgent) *rbacv1.Role {
	return &rbacv1.Role{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "rbac.authorization.k8s.io/v1",
			Kind:       "Role",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      fmt.Sprintf("kubeagents:local:%s:%s", agent.Namespace, agent.Name),
			Namespace: agent.Namespace,
		},
		Rules: []rbacv1.PolicyRule{
			{
				APIGroups: []string{"kubeagents.x-k8s.io"},
				Resources: []string{"platformagents", "platformagents/status"},
				Verbs:     []string{"get", "list", "watch"},
			},
		},
	}
}

// buildClusterRoleBinding generates a ClusterRoleBinding manifest
func buildClusterRoleBinding(agent *agentv1alpha1.PlatformAgent, bindingName, roleName string) *rbacv1.ClusterRoleBinding {
	saName := agentServiceAccountName(agent)

	return &rbacv1.ClusterRoleBinding{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "rbac.authorization.k8s.io/v1",
			Kind:       "ClusterRoleBinding",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name: bindingName,
			Labels: map[string]string{
				"kubeagents.x-k8s.io/agent-name":      agent.Name,
				"kubeagents.x-k8s.io/agent-namespace": agent.Namespace,
			},
		},
		Subjects: []rbacv1.Subject{
			{
				Kind:      "ServiceAccount",
				Name:      saName,
				Namespace: agent.Namespace,
			},
		},
		RoleRef: rbacv1.RoleRef{
			APIGroup: "rbac.authorization.k8s.io",
			Kind:     "ClusterRole",
			Name:     roleName,
		},
	}
}

// buildRoleBinding generates a RoleBinding manifest
func buildRoleBinding(agent *agentv1alpha1.PlatformAgent, bindingName, roleName string) *rbacv1.RoleBinding {
	saName := agent.Name
	if agent.Spec.Security != nil && agent.Spec.Security.ServiceAccountName != "" {
		saName = agent.Spec.Security.ServiceAccountName
	}

	return &rbacv1.RoleBinding{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "rbac.authorization.k8s.io/v1",
			Kind:       "RoleBinding",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      bindingName,
			Namespace: agent.Namespace,
			Labels: map[string]string{
				"kubeagents.x-k8s.io/agent-name":      agent.Name,
				"kubeagents.x-k8s.io/agent-namespace": agent.Namespace,
			},
		},
		Subjects: []rbacv1.Subject{
			{
				Kind:      "ServiceAccount",
				Name:      saName,
				Namespace: agent.Namespace,
			},
		},
		RoleRef: rbacv1.RoleRef{
			APIGroup: "rbac.authorization.k8s.io",
			Kind:     "Role",
			Name:     roleName,
		},
	}
}

// Helper to calculate the SHA256 hash of ConfigMap Data for rolling restarts.
func getConfigMapHash(configMap *corev1.ConfigMap) (string, error) {
	if configMap == nil {
		return "", nil
	}
	dataBytes, err := json.Marshal(configMap.Data)
	if err != nil {
		return "", err
	}
	hash := sha256.Sum256(dataBytes)
	return fmt.Sprintf("%x", hash), nil
}

// buildFluentBitConfigMap generates the ConfigMap manifest containing fluent-bit.conf.
//
// Two tail inputs. agent.logs is Hermes' own log files under the front door's
// logs/, read as text: gchat_event lifts the chat user and session out of the
// gateway's lines, and a line it does not match passes through untouched under
// `log`. agent.audit is the audit trail: the file the tool_call_audit plugin and
// the chat_message_audit hook append to, one JSON object per line
// (agents/chat/defaults/plugins/common/audit_sink.py), tailed with the audit_json
// parser on the input itself. Each line arrives as the record's own fields —
// event_type, tool, status, ... in the shape common/audit_schema.py gives it —
// and Cloud Logging carries them as jsonPayload keys a SIEM filters on without a
// regex. Path_Key names the file, and so the profile, a record came from.
//
// The trail used to be lifted out of agent.log with a regex over Hermes' line
// prefix (timestamp, level, session tag, logger name). That prefix was Hermes'
// to change — a bump that changed it would have left every record as text,
// silently — and a logger writing untrusted text could have planted a line
// shaped like a record. Tailing a file of the emitters' own, as JSON, removes
// both for the trail: no audit record is lifted from a Hermes line, so a prefix
// bump cannot silently drop one and logged text cannot forge one. gchat_event
// still reads the gateway's lines, but only to enrich the agent.logs stream —
// it matches agent.logs, never agent.audit, and builds no record. What remains
// is a write to the file itself, which any process under the agent's uid with a
// path to the profile's logs/ can make; that is the volume's boundary, not this
// configuration's.
//
// The audit input matches every profile's file (fluentBitAuditTailPath), not
// only the profiles that emit today. The agent.logs input is unchanged and still
// reads the front door's logs/ alone.
func buildFluentBitConfigMap(agent *agentv1alpha1.PlatformAgent) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "v1",
			Kind:       "ConfigMap",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      agent.Name + "-fluent-bit-config",
			Namespace: agent.Namespace,
		},
		Data: map[string]string{
			"fluent-bit.conf": `[SERVICE]
    Flush         1
    Daemon        Off
    Log_Level     info
    Parsers_File  parsers.conf

[INPUT]
    Name              tail
    Tag               agent.logs
    Path              ` + fluentBitDataMount + `/logs/*.log
    Exclude_Path      ` + fluentBitLogsExcludePath + `
    DB                ` + fluentBitStateMount + `/` + fluentBitLogsDBFile + `
    DB.locking        true
    DB.journal_mode   ` + sqliteJournalModeDelete + `
    Refresh_Interval  5
    Rotate_Wait       30
    Mem_Buf_Limit     20MB
    Skip_Long_Lines   On
    Read_from_Head    On
    Path_Key          file_path

[INPUT]
    Name              tail
    Tag               agent.audit
    Path              ` + fluentBitAuditTailPath + `
    Parser            audit_json
    DB                ` + fluentBitStateMount + `/` + fluentBitAuditDBFile + `
    DB.locking        true
    DB.journal_mode   ` + sqliteJournalModeDelete + `
    Refresh_Interval  5
    Rotate_Wait       30
    Mem_Buf_Limit     20MB
    Skip_Long_Lines   On
    Read_from_Head    On
    Path_Key          file_path

[FILTER]
    Name          parser
    Match         agent.logs
    Key_Name      log
    Parser        gchat_event
    Reserve_Data  On
    Preserve_Key  On

[FILTER]
    Name              record_modifier
    Match             agent.*
    Record            app agent
    Record            log_source agent-file

[OUTPUT]
    Name              stdout
    Match             agent.*
    Format            json_lines
`,
			"parsers.conf": `[PARSER]
    Name    gchat_event
    Format  regex
    Regex   User=(?<gchat_user>[^,\s]+),\s*Session=(?<gchat_session>[^,\s]+)

[PARSER]
    Name    audit_json
    Format  json
`,
		},
	}
}

// buildPlatformService generates the Service manifest for PlatformAgent
func buildPlatformService(agent *agentv1alpha1.PlatformAgent) *corev1.Service {
	selector := map[string]string{
		"app": agent.Name + "-gateway",
	}

	replicas, _ := resolveDeploymentReplicasAndStrategy(agent.Spec.Deployment)
	if replicas > 1 {
		selector["kubeagents.io/is-leader"] = "true"
	}
	dashboardEnabled := isDashboardEnabled(agent)

	ports := []corev1.ServicePort{
		{
			Name:       "api",
			Port:       8642,
			TargetPort: intstr.FromInt32(8643),
		},
	}

	if dashboardEnabled {
		// Connecting to this port from another pod gets connection refused: the
		// dashboard listens on loopback only (see dashboardPort). It is published
		// anyway because `kubectl port-forward svc/<agent> 9119:9119` needs the
		// Service to name the port, and port-forward is how the dashboard is
		// reached.
		ports = append(ports, corev1.ServicePort{
			Name:       "dashboard",
			Port:       dashboardPort,
			TargetPort: intstr.FromString("dashboard"),
		})
	}

	return &corev1.Service{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "v1",
			Kind:       "Service",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      agent.Name,
			Namespace: agent.Namespace,
		},
		Spec: corev1.ServiceSpec{
			Selector: selector,
			Ports:    ports,
		},
	}
}

// buildPlatformPDB generates the PodDisruptionBudget manifest for PlatformAgent.
//
// maxUnavailable: 1 at every replica count, which is the shape the Workload
// Reliability Audit this project ships requires:
// agents/platform/governance/obtainability_audit_sop.md §3.3 — "Always
// maxUnavailable, never minAvailable ... maxUnavailable: 1 is structurally safe
// at any replica count >= 2."
//
// The reason it is unconditional rather than derived from the replica count is
// that a budget keyed to replicas is only safe while the replica count holds.
// minAvailable: 1 against one replica leaves zero allowed disruptions, so
// `kubectl drain` never completes and node-pool upgrades, auto-repair, and
// autoscaler scale-down all stall until a human deletes this object — the
// critical `blocking-pdb` finding of §3.4. Deriving the field from the resolved
// count avoids that on the way up but not on the way down: a scaled-out agent
// carrying minAvailable: 1 that is later scaled back to one produces exactly
// that deadlock, and nothing reconciles the budget at the moment someone runs
// `kubectl scale`.
//
// The selector is the Deployment's, NOT the Service's. Above, a multi-replica
// Service narrows to kubeagents.io/is-leader so only the leader serves; a PDB
// carrying that label would budget the single leader pod rather than the
// Deployment's pods.
func buildPlatformPDB(agent *agentv1alpha1.PlatformAgent) *policyv1.PodDisruptionBudget {
	return &policyv1.PodDisruptionBudget{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "policy/v1",
			Kind:       "PodDisruptionBudget",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      agent.Name,
			Namespace: agent.Namespace,
		},
		Spec: policyv1.PodDisruptionBudgetSpec{
			MaxUnavailable: ptr.To(intstr.FromInt32(1)),
			Selector: &metav1.LabelSelector{
				MatchLabels: map[string]string{
					"app": agent.Name + "-gateway",
				},
			},
		},
	}
}

// buildPlatformLeaderRole generates the Role manifest for leader election leases in the agent namespace
func buildPlatformLeaderRole(agent *agentv1alpha1.PlatformAgent) *rbacv1.Role {
	replicas, _ := resolveDeploymentReplicasAndStrategy(agent.Spec.Deployment)
	return &rbacv1.Role{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "rbac.authorization.k8s.io/v1",
			Kind:       "Role",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      fmt.Sprintf("kubeagents:leader:%s:%s", agent.Namespace, agent.Name),
			Namespace: agent.Namespace,
		},
		Rules: leaderRoleRules(replicas),
	}
}

// leaderRoleRules is the leader Role's rule set for a gateway rendered at
// replicas. Split from buildPlatformLeaderRole so the multi-replica rule set
// stays testable while supportedGatewayReplicas keeps every render at one
// (TestLeaderRolePodsRuleVerbsAboveOneReplica).
func leaderRoleRules(replicas int32) []rbacv1.PolicyRule {
	rules := []rbacv1.PolicyRule{
		{
			APIGroups: []string{"coordination.k8s.io"},
			Resources: []string{"leases"},
			Verbs:     []string{"get", "list", "watch", "create", "update", "patch", "delete"},
		},
	}

	// pods get/patch has exactly one caller: leader_elect.py's update_pod_label,
	// which stamps kubeagents.io/is-leader on its OWN pod so the Service selector
	// routes to the active leader.
	//
	// That wrapper only runs above one replica. At one replica the operator puts
	// the gateway command straight into the container's args and leader_elect.py
	// never executes -- so on a single-replica install, which is the default, the
	// grant sat on the agent's ServiceAccount with nothing to use it. It is not
	// idle capability: the API server accepts a container-image patch, so a holder
	// could swap the code inside any pod in the namespace, and once session pods
	// carry a pod-bound identity the bus authenticates, that means inheriting an
	// attested identity rather than just restarting something.
	//
	// The condition is the same expression that arms the wrapper's env in
	// buildPodTemplateSpec, deliberately: a grant and its consumer keyed on two
	// separately-maintained conditions is exactly the drift this pairing prevents,
	// and TestLeaderRolePodsRuleTracksLeaderElectionArming asserts they agree.
	//
	// Residual, above one replica: this is still namespace-wide. RBAC cannot say
	// "only your own pod", so narrowing further needs admission -- a
	// ValidatingAdmissionPolicy holding the agent's ServiceAccount to the
	// is-leader label on pods of its own Deployment. Nothing today does that:
	// the two policies in config/admission/agent-rbac-policy.yaml govern the
	// content of a Role and the subject of a RoleBinding, not the objects a
	// bound identity may then reach.
	if replicas > 1 {
		rules = append(rules, rbacv1.PolicyRule{
			APIGroups: []string{""},
			Resources: []string{"pods"},
			Verbs:     []string{"get", "patch"},
		})
	}
	return rules
}

// buildLeaderRoleBinding binds the leader Role to the gateway's own
// ServiceAccount alone. Leader election runs in the gateway (leader_elect.py);
// nothing in the credential broker's Pod touches a Lease or patches a pod, so
// the broker, which used to share this subject, holds none of it.
func buildLeaderRoleBinding(agent *agentv1alpha1.PlatformAgent, bindingName, roleName string) *rbacv1.RoleBinding {
	return &rbacv1.RoleBinding{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "rbac.authorization.k8s.io/v1",
			Kind:       "RoleBinding",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      bindingName,
			Namespace: agent.Namespace,
		},
		Subjects: []rbacv1.Subject{gatewaySubject(agent)},
		RoleRef: rbacv1.RoleRef{
			APIGroup: "rbac.authorization.k8s.io",
			Kind:     "Role",
			Name:     roleName,
		},
	}
}

func isFQDNNetworkPolicyEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	if agent != nil && agent.Annotations != nil {
		if val, ok := agent.Annotations[AnnotationEnableFQDNNetworkPolicy]; ok {
			return val == "true"
		}
	}
	return false
}

// buildFQDNNetworkPolicy generates the companion FQDNNetworkPolicy (networking.gke.io/v1alpha1)
// for GKE Dataplane V2 clusters when enable-fqdn-network-policy annotation is set.
//
// It selects the gateway pod only. The credential broker, which is the pod that
// actually calls the forge, is not covered by it; how the broker's egress should
// be narrowed is an open question in docs/designs/version-control-support.md.
func buildFQDNNetworkPolicy(agent *agentv1alpha1.PlatformAgent) *unstructured.Unstructured {
	universe := effectiveUniverseDomain(agent)
	patterns := []string{
		// Google APIs & GCP Services (Vertex AI, GKE, Cloud Logging/Monitoring, Workload Identity)
		universe,
		"*." + universe,
	}
	if isCustomUniverseDomain(universe) {
		// In a custom universe_domain, Artifact Registry (<region>-docker.pkg.<universe>
		// or, when universe starts with "apis-", <region>-docker.pkg-<suffix>) and GKE
		// DNS control-plane endpoints (<cluster>.<region>.gke.<universe> or
		// <cluster>.<region>.gke-<suffix>) sit outside commercial pkg.dev / gke.goog.
		patterns = append(patterns, "*.*."+universe, "*.*.*."+universe)
		if gkeSuffix, ok := strings.CutPrefix(universe, apisUniverseDomainPrefix); ok && gkeSuffix != "" {
			patterns = append(patterns,
				gkeSingleWildcardHostPrefix+gkeSuffix,
				gkeDoubleWildcardHostPrefix+gkeSuffix,
				pkgBareHostPrefix+gkeSuffix,
				pkgSingleWildcardHostPrefix+gkeSuffix,
			)
		}
	} else {
		patterns = append(patterns,
			"accounts.google.com",
			"*.gstatic.com",
			// GKE DNS-based control plane endpoints. get-credentials prefers these
			// over the IP endpoint wherever a cluster publishes one that accepts
			// external traffic, so the kubeconfig names a Google frontend rather
			// than an address in apiCIDRs. Without this the pod authenticates
			// against the control plane it can no longer reach: rule 6 covers the
			// IP endpoints only, and FQDN mode is exactly when the blanket
			// 0.0.0.0/0:443 rule is withheld.
			//
			// A pattern wildcard spans one label and no dots, so the two-label
			// form is what actually matches an endpoint: the hostname is
			// <cluster-hash>-<project-number>.<region>.gke.goog. Every other
			// wildcard in this list needs exactly one label, so nothing here
			// exercises the deeper shape — see TestFQDNPatternList_MatchesRealHostnames.
			"*.gke.goog",
			"*.*.gke.goog",
			// Container & Artifact Registries (Plugin OCI images)
			"gcr.io",
			"*.gcr.io",
			"pkg.dev",
			"*.pkg.dev",
		)
	}
	// GitOps & Source Control: derived from the forge declaration, so a forge
	// at a customer-chosen hostname is reachable without a literal here. Kept
	// in its old position in the list, so an upgrade re-renders a GitHub
	// install's policy byte for byte.
	var integration *agentv1alpha1.IntegrationSpec
	if agent != nil && agent.Spec.Integration != nil {
		integration = &agent.Spec.Integration.IntegrationSpec
	}
	patterns = append(patterns, agentv1alpha1.ForgeEgressPatterns(integration)...)
	patterns = append(patterns,
		// Chat Integrations
		"slack.com",
		"*.slack.com",
		"*.slack-edge.com",
		"*.slack-msgs.com",
		"login.microsoftonline.com",
		"*.login.microsoftonline.com",
		"botframework.com",
		"*.botframework.com",
	)

	matches := make([]interface{}, 0, len(patterns))
	for _, p := range patterns {
		matches = append(matches, map[string]interface{}{
			"pattern": p,
		})
	}

	return &unstructured.Unstructured{
		Object: map[string]interface{}{
			"apiVersion": "networking.gke.io/v1alpha1",
			"kind":       "FQDNNetworkPolicy",
			"metadata": map[string]interface{}{
				"name":      agent.Name + "-fqdn-netpol",
				"namespace": agent.Namespace,
				"labels": map[string]interface{}{
					"app": agent.Name + "-gateway",
				},
			},
			"spec": map[string]interface{}{
				"podSelector": map[string]interface{}{
					"matchLabels": map[string]interface{}{
						"app": agent.Name + "-gateway",
					},
				},
				"egress": []interface{}{
					map[string]interface{}{
						"matches": matches,
						"ports": []interface{}{
							map[string]interface{}{
								"protocol": "TCP",
								"port":     int64(443),
							},
						},
					},
				},
			},
		},
	}
}

func isDashboardEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	if agent != nil && agent.Spec.Harness != nil && agent.Spec.Harness.Hermes != nil && agent.Spec.Harness.Hermes.DashboardEnabled != nil {
		return *agent.Spec.Harness.Hermes.DashboardEnabled
	}
	return true
}

// otlpCollectorNamespace extracts the target namespace from an OTLP endpoint URL.
func otlpCollectorNamespace(endpoint string) string {
	if endpoint == "" {
		return managedOTelCollectorNamespace
	}
	host := strings.TrimPrefix(endpoint, "https://")
	host = strings.TrimPrefix(host, "http://")
	host = strings.SplitN(host, "/", 2)[0]
	host = strings.SplitN(host, ":", 2)[0]
	parts := strings.Split(host, ".")
	if len(parts) == 2 || (len(parts) >= 3 && parts[2] == "svc") {
		return parts[1]
	}
	return ""
}

// formatCIDRPeers normalises a mix of bare IPs and CIDRs into sorted, deduplicated
// NetworkPolicyPeers. A bare IP becomes a single-host /32 or /128. Anything unparseable
// is dropped.
//
// enforceMinPrefix rejects CIDRs broader than /12 (IPv4) or /48 (IPv6), which stops a
// caller-supplied range from being weaponised into an unrestricted egress bypass. Pass
// false only where the input cannot come from outside the operator.
//
// normalizeCIDRTarget does the per-entry work, shared with toEgressRules -- including
// the address-family rule that keeps an IPv4-mapped IPv6 block from clearing the IPv6
// floor and then printing as 0.0.0.0/0.
func formatCIDRPeers(raw []string, enforceMinPrefix bool) []networkingv1.NetworkPolicyPeer {
	seen := make(map[string]bool, len(raw))
	var cidrs []string
	add := func(cidr string) {
		if !seen[cidr] {
			seen[cidr] = true
			cidrs = append(cidrs, cidr)
		}
	}

	for _, entry := range raw {
		if ipNet, ok := normalizeCIDRTarget(entry, enforceMinPrefix); ok {
			add(ipNet.String())
		}
	}

	sort.Strings(cidrs)
	peers := make([]networkingv1.NetworkPolicyPeer, 0, len(cidrs))
	for _, cidr := range cidrs {
		peers = append(peers, networkingv1.NetworkPolicyPeer{
			IPBlock: &networkingv1.IPBlock{CIDR: cidr},
		})
	}
	return peers
}

// peersNotAlreadyPresent returns the candidates whose ipBlock CIDR no peer in
// present already names. It exists because formatCIDRPeers dedupes only within
// a single call, so two calls contributing to one rule's peer list can each
// emit the same CIDR. Peers carrying no ipBlock are always kept: a selector
// peer is not comparable to a CIDR and is never the duplicate being removed.
func peersNotAlreadyPresent(present, candidates []networkingv1.NetworkPolicyPeer) []networkingv1.NetworkPolicyPeer {
	seen := make(map[string]bool, len(present))
	for _, peer := range present {
		if peer.IPBlock != nil {
			seen[peer.IPBlock.CIDR] = true
		}
	}
	kept := make([]networkingv1.NetworkPolicyPeer, 0, len(candidates))
	for _, candidate := range candidates {
		if candidate.IPBlock != nil && seen[candidate.IPBlock.CIDR] {
			continue
		}
		kept = append(kept, candidate)
	}
	return kept
}

// buildNetworkPolicy generates the restrictive NetworkPolicy manifest for PlatformAgent:
// the gateway policy, the one policy an install places on the agent Pod. No static
// copy of it ships anywhere in the repository.
//
// otlpDisabled carries the same meaning as renderOptions.otlpDisabled: discovery found no
// collector, so there is no export to allow and the collector egress rule is left out.
// clusterDNSPeers is every peer a pod's DNS egress rule has to name on GKE, and
// the one definition both this file's gateway policy and the shell sandbox's own
// policy use. Naming it once is not tidiness: the sandbox policy shipped with
// only the kube-dns podSelector, and on a cluster running NodeLocal DNSCache
// every lookup from the sandbox failed with "Temporary failure in name
// resolution" — which reads as the credential broker being down rather than as a
// policy drop, because the broker is the first thing the sandbox resolves.
//
// The peers cover every way a lookup leaves the pod: the kube-dns Pods
// themselves, the node-local-dns Pods, the link-local address NodeLocal DNSCache
// listens on, the metadata address that answers DNS under Cloud DNS for GKE, and
// the kube-dns Service VIP for a dataplane that evaluates policy before the
// ClusterIP is translated.
func clusterDNSPeers(dnsIPs []string) []networkingv1.NetworkPolicyPeer {
	peers := []networkingv1.NetworkPolicyPeer{
		{
			NamespaceSelector: &metav1.LabelSelector{
				MatchLabels: map[string]string{
					"kubernetes.io/metadata.name": "kube-system",
				},
			},
			PodSelector: &metav1.LabelSelector{
				MatchLabels: map[string]string{
					"k8s-app": "kube-dns",
				},
			},
		},
		{
			NamespaceSelector: &metav1.LabelSelector{
				MatchLabels: map[string]string{
					"kubernetes.io/metadata.name": "kube-system",
				},
			},
			PodSelector: &metav1.LabelSelector{
				MatchLabels: map[string]string{
					"k8s-app": "node-local-dns",
				},
			},
		},
		{
			IPBlock: &networkingv1.IPBlock{
				CIDR: nodeLocalDNSCacheIP,
			},
		},
	}

	// Cloud DNS for GKE. There the cluster does not resolve through kube-dns at
	// all: the node answers DNS on the metadata address, and a Pod's resolv.conf
	// names 169.254.169.254. So none of the peers above is the resolver, and
	// without this one the Pod has no name resolution — which is a total outage,
	// because every destination in the rules built from these peers is reached by
	// name. For the sandbox that reads as the credential broker being down, since
	// the broker is the first name it resolves.
	//
	// Unconditional rather than detected. Cloud DNS is detectable in principle —
	// kubelet's --cluster-dns carries this address there, so the operator's own
	// resolv.conf names it — but the discovery this policy already does is
	// resolveNetpolProfile reading the kube-system/kube-dns Service ClusterIP,
	// and under Cloud DNS that Service still exists and still answers nothing.
	// That discovery succeeds and is wrong, which is the failure being avoided:
	// a detector that guesses wrong costs the install its name resolution, while
	// granting the peer always costs one port-53 rule on clusters not using it.
	//
	// On a kube-dns cluster the Pod's resolver is the kube-dns ClusterIP, so the
	// peer carries no traffic — but it is not inert. On GCE this address answers
	// DNS on 53 unless Workload Identity's gke-metadata-server or metadata
	// concealment intercepts it, so on a cluster running neither, the rule does
	// reach the node's GCE resolver. That is a resolver and not a credential
	// path: the token API is HTTP on 80 pre-NAT and 988 post-NAT, and every
	// caller of this helper puts these peers behind port 53 alone. The sandbox
	// policy is the one that matters there — it grants no other rule naming a
	// metadata address, so port 53 is the whole of its reach.
	//
	// Through metadataResolverCIDR, the name the egress-allowlist builder grants
	// it under, so a grep for that constant finds both places the resolver is
	// permitted. The grant is IPv4-only on purpose: fd20:ce::254 is documented as
	// a metadata endpoint rather than as a resolver, and no static copy in
	// charts/ names it in a DNS rule, so it stays out until a
	// dual-stack Cloud DNS cluster is observed naming it in a Pod's resolv.conf.
	peers = append(peers, formatCIDRPeers([]string{metadataResolverCIDR}, true)...)

	// Through formatCIDRPeers rather than another spelling of /32-or-/128 in this
	// file: it shares normalizeCIDRTarget with toEgressRules, and it sorts and
	// dedupes. enforceMinPrefix is false because these are bare IPs resolved by the
	// operator, which always widen to a single host; the resolver peer above passes
	// true, and a bare address clears the floor either way. The default is the
	// fallback for nothing surviving, not for each entry that does not parse -- two
	// bad entries used to emit the default twice.
	dnsIPPeers := formatCIDRPeers(dnsIPs, false)
	if len(dnsIPPeers) == 0 {
		dnsIPPeers = formatCIDRPeers([]string{defaultDNSClusterIP}, false)
	}
	// formatCIDRPeers dedupes within one call, not across the two above, and on a
	// Cloud DNS cluster the two overlap: 169.254.169.254 is what kubelet's
	// --cluster-dns carries there, so an operator setting
	// spec.networkPolicy.dnsClusterIPs to the value their nodes actually use names
	// the address the resolver peer already grants. Without this filter that
	// renders the same ipBlock twice — legal, and no wider, but a policy sold as
	// auditable should not make a reader wonder which of the two is doing the work.
	return append(peers, peersNotAlreadyPresent(peers, dnsIPPeers)...)
}

// operatorMetricsIngressRule admits the operator's pods, in operatorNamespace,
// on port: the usage counters poller's scrape of a metrics listener. The same
// shape as the collector's rule beside it, narrowed to a pod selector so that
// the listener reaches the collector and the operator, both readers of
// counters, and nothing else in either namespace. False when the namespace is
// unknown, off the cluster, where nothing could reach a pod IP in any case, and
// when it is not a DNS-1123 label: the value becomes kubernetes.io/metadata.name,
// which the API server only ever sets to a namespace's own (DNS-1123) name, so a
// value carrying anything else matches no namespace -- and one the selector
// cannot even carry would have the API server reject the whole policy.
func operatorMetricsIngressRule(operatorNamespace string, port int32) (networkingv1.NetworkPolicyIngressRule, bool) {
	if operatorNamespace == "" {
		return networkingv1.NetworkPolicyIngressRule{}, false
	}
	if errs := validation.IsDNS1123Label(operatorNamespace); len(errs) > 0 {
		manifestsLog.Info("the operator's namespace is not a valid namespace name (DNS-1123 label); the agent policy will not admit the operator on the metrics port", "value", operatorNamespace)
		return networkingv1.NetworkPolicyIngressRule{}, false
	}
	return networkingv1.NetworkPolicyIngressRule{
		From: []networkingv1.NetworkPolicyPeer{{
			NamespaceSelector: &metav1.LabelSelector{MatchLabels: map[string]string{labelMetadataName: operatorNamespace}},
			PodSelector:       &metav1.LabelSelector{MatchLabels: map[string]string{operatorPodNameLabel: operatorPodNameValue}},
		}},
		Ports: []networkingv1.NetworkPolicyPort{tcpPort(port)},
	}, true
}

// credentialProxyNetworkPolicyWithOperatorPeer is the broker's policy as
// buildCredentialProxyNetworkPolicy renders it, plus the operator-peer rule on
// the metrics port for the poller that reads the broker's counters into
// status.usage (usage_counters_poller.go). The rule is appended here rather
// than in the builder so the builder keeps its one argument, which its tests
// and other callers use.
func credentialProxyNetworkPolicyWithOperatorPeer(agent *agentv1alpha1.PlatformAgent, operatorNamespace string) *networkingv1.NetworkPolicy {
	np := buildCredentialProxyNetworkPolicy(agent)
	if rule, ok := operatorMetricsIngressRule(operatorNamespace, credentialProxyMetricsPort); ok {
		np.Spec.Ingress = append(np.Spec.Ingress, rule)
	}
	return np
}

// agentAPIPort is the agent-api-auth listener the agent's Service targets
// (proxy-api): the door in front of the harness's API, which itself binds
// loopback only and so takes no pod-network traffic.
const agentAPIPort = 8643

// webConsolePodName is the app.kubernetes.io/name label the chart's web
// console pods carry (charts/kube-agents/templates/web-console.yaml): the one
// pod in the namespace that calls the agent API on the pod network.
const webConsolePodName = "web-console"

// agentAPIIngressRule admits the agent API door, port agentAPIPort, from the
// pods that call it on the pod network and from no other (#4235): the web
// console's, and the pods each spec.networkPolicy.agentAPIClients entry
// names, in the agent's namespace. Every other caller reaches the door over
// loopback, kubectl port-forward or kubectl exec, which the policy never
// sees, and the kubelet's probe of it is node-to-pod traffic, which a
// NetworkPolicy does not refuse. A peer only lets a connection through: the
// door still checks the agent API key.
func agentAPIIngressRule(agent *agentv1alpha1.PlatformAgent) networkingv1.NetworkPolicyIngressRule {
	tcp := corev1.ProtocolTCP
	peers := []networkingv1.NetworkPolicyPeer{{
		PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{"app.kubernetes.io/name": webConsolePodName}},
	}}
	if np := agent.Spec.NetworkPolicy; np != nil {
		for i, c := range np.AgentAPIClients {
			if len(c.PodLabels) == 0 {
				continue
			}
			// A label the API server refuses would fail the whole policy's
			// apply, leaving the previous (possibly every-pod) policy in
			// place and stopping the reconcile there. Drop the entry instead,
			// and say so.
			if errs := metav1validation.ValidateLabels(c.PodLabels, field.NewPath("spec", "networkPolicy", "agentAPIClients").Index(i).Child("podLabels")); len(errs) > 0 {
				manifestsLog.Info("dropping an agentAPIClients entry the API server would refuse", "agent", agent.Name, "namespace", agent.Namespace, "error", errs.ToAggregate().Error())
				continue
			}
			labels := make(map[string]string, len(c.PodLabels))
			for k, v := range c.PodLabels {
				labels[k] = v
			}
			peers = append(peers, networkingv1.NetworkPolicyPeer{PodSelector: &metav1.LabelSelector{MatchLabels: labels}})
		}
	}
	return networkingv1.NetworkPolicyIngressRule{
		From: peers,
		Ports: []networkingv1.NetworkPolicyPort{{
			Protocol: &tcp,
			Port:     ptr.To(intstr.FromInt32(agentAPIPort)),
		}},
	}
}

func buildNetworkPolicy(agent *agentv1alpha1.PlatformAgent, apiCIDRs []string, profile netpolProfile, fqdnEnabled bool, otlpEndpoint string, otlpDisabled bool) *networkingv1.NetworkPolicy {
	udp := corev1.ProtocolUDP
	tcp := corev1.ProtocolTCP

	dnsIPs := profile.DNSClusterIPs
	if len(dnsIPs) == 0 {
		dnsIPs = []string{defaultDNSClusterIP}
	}

	apiPeers := formatCIDRPeers(apiCIDRs, true)
	if len(apiPeers) == 0 {
		apiPeers = formatCIDRPeers([]string{"10.96.0.1"}, true)
	}

	ingressRules := []networkingv1.NetworkPolicyIngressRule{agentAPIIngressRule(agent)}

	// The audit-report store listener on agent-api-auth: the broker's pods
	// alone, to its port (auditReportStoreIngressRule). Here rather than in a
	// policy of its own, so a rollback to an operator that renders this policy
	// without it drops it, and spec.networkPolicy.enabled false takes it with
	// the policy.
	ingressRules = append(ingressRules, auditReportStoreIngressRule(agent))

	// The managed-Prometheus collector, scraping the event watcher's metrics
	// port on the agent-api-auth sidecar. A rule of its own rather than a port
	// on the first: that rule admits every pod in the agent's namespace, and the
	// collector lives in gke-gmp-system, which a bare podSelector never reaches.
	// The same shape as the LiteLLM policy's scrape rule
	// (buildLiteLLMNetworkPolicy), for the same collector. Unconditional, like
	// the container port it pairs with: the chart's PodMonitoring is what an
	// install switches off, and a policy that admitted nothing on the port
	// would make this rule the reason a scrape fails rather than that switch.
	ingressRules = append(ingressRules, networkingv1.NetworkPolicyIngressRule{
		From: []networkingv1.NetworkPolicyPeer{
			{
				NamespaceSelector: &metav1.LabelSelector{
					MatchLabels: map[string]string{labelMetadataName: gmpNamespace},
				},
			},
		},
		Ports: []networkingv1.NetworkPolicyPort{tcpPort(eventWatcherMetricsPort)},
	})
	// The operator's own pods on the same port, for the poller that reads the
	// watcher's counters into status.usage (usage_counters_poller.go).
	if rule, ok := operatorMetricsIngressRule(profile.OperatorNamespace, eventWatcherMetricsPort); ok {
		ingressRules = append(ingressRules, rule)
	}
	// The chat_metrics plugin's listener on the platform-agent container, for
	// the same two readers: the collector, and the operator's poller that reads
	// the inbound chat counter into status.usage.
	ingressRules = append(ingressRules, networkingv1.NetworkPolicyIngressRule{
		From: []networkingv1.NetworkPolicyPeer{
			{
				NamespaceSelector: &metav1.LabelSelector{
					MatchLabels: map[string]string{labelMetadataName: gmpNamespace},
				},
			},
		},
		Ports: []networkingv1.NetworkPolicyPort{tcpPort(chatMetricsPort)},
	})
	if rule, ok := operatorMetricsIngressRule(profile.OperatorNamespace, chatMetricsPort); ok {
		ingressRules = append(ingressRules, rule)
	}

	if isDashboardEnabled(agent) {
		// Kept in step with the Service port rather than because pod-network
		// traffic reaches the dashboard — it does not, the listener is loopback
		// (see dashboardPort). Removing the rule would make the policy the reason
		// a future non-loopback bind fails, which is not the failure to leave
		// behind. Last, so the rules before it keep their places.
		ingressRules = append(ingressRules, networkingv1.NetworkPolicyIngressRule{
			From: []networkingv1.NetworkPolicyPeer{{PodSelector: &metav1.LabelSelector{}}},
			Ports: []networkingv1.NetworkPolicyPort{{
				Protocol: &tcp,
				Port:     ptr.To(intstr.FromInt32(dashboardPort)),
			}},
		})
	}

	dnsPeers := clusterDNSPeers(dnsIPs)

	egressRules := []networkingv1.NetworkPolicyEgressRule{
		// 1. Cluster DNS
		{
			Ports: []networkingv1.NetworkPolicyPort{
				{Protocol: &udp, Port: ptr.To(intstr.FromInt32(53))},
				{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(53))},
			},
			To: dnsPeers,
		},
		// No metadata-server rule. The gateway pod holds no Google identity (its
		// ServiceAccount carries no Workload Identity annotation; the broker's does),
		// and everything in it that called Google -- the remote MCP servers, the
		// event watcher and the drift detector -- goes through the broker. The two
		// rules that used to sit here admitted the link-local token fetch (port 80
		// pre-NAT, the WI daemon port post-NAT); without them a token request from
		// any container in the pod is dropped, which is what the conformance suite's
		// metadata assertion checks.
	}

	egressRules = append(egressRules,
		// 4. LiteLLM Gateway in the agent namespace (Service port 80, container port 4000, and standalone-replay port 8080)
		networkingv1.NetworkPolicyEgressRule{
			Ports: []networkingv1.NetworkPolicyPort{
				{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(80))},
				{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(4000))},
				{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(8080))},
			},
			To: []networkingv1.NetworkPolicyPeer{
				{
					PodSelector: &metav1.LabelSelector{
						MatchLabels: map[string]string{
							"app": "litellm",
						},
					},
				},
				{
					PodSelector: &metav1.LabelSelector{
						MatchLabels: map[string]string{
							"app": "standalone-replay",
						},
					},
				},
			},
		},
		// 5. vLLM Gemma Server in the agent namespace (Service port 80 and container port 8000)
		networkingv1.NetworkPolicyEgressRule{
			Ports: []networkingv1.NetworkPolicyPort{
				{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(80))},
				{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(8000))},
			},
			To: []networkingv1.NetworkPolicyPeer{
				{
					PodSelector: &metav1.LabelSelector{
						MatchLabels: map[string]string{
							"app": "gemma-server",
						},
					},
				},
			},
		},
		// 6. Kubernetes API Server (Control Plane Endpoints and ClusterIP VIP)
		networkingv1.NetworkPolicyEgressRule{
			Ports: []networkingv1.NetworkPolicyPort{
				{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(443))},
				{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(6443))},
				{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(8443))},
			},
			To: apiPeers,
		},
	)

	// 7. External HTTPS (Google APIs, GitHub, etc.)
	// Note: When FQDNNetworkPolicy is enabled on Dataplane V2, this open IPBlock is omitted
	// so domain-level filtering is strictly enforced by FQDNNetworkPolicy.
	if !fqdnEnabled {
		egressRules = append(egressRules, publicHTTPSEgressRule())
	}

	// 8. GKE Managed OpenTelemetry Collector (Trace Export). Skipped when the agent is
	// exporting nothing: there is no endpoint to reach, so the rule would grant egress
	// for traffic that is never sent. Usually the collector's namespace does not exist
	// either, though not always — a collector Service exposing only gRPC 4317 is rejected
	// by otlpHTTPEndpointForService and also resolves to None, and there the namespace is
	// real. The rule is dropped in both cases, because neither one exports.
	//
	// Exception: when HERMES_OTEL_ENABLED=true is set in spec.deployment.env (#933),
	// the plugin force-exports traces to the baked collector fallback even if the
	// SDK metric exporter was disabled by otlpSourceNone, so egress must be admitted.
	hermesForced := isHermesOtelForced(agent)
	if ns := otlpCollectorNamespace(otlpEndpoint); ns != "" && (!otlpDisabled || hermesForced) {
		egressRules = append(egressRules, networkingv1.NetworkPolicyEgressRule{
			Ports: []networkingv1.NetworkPolicyPort{
				{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(4317))},
				{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(4318))},
			},
			To: []networkingv1.NetworkPolicyPeer{
				{
					NamespaceSelector: &metav1.LabelSelector{
						MatchLabels: map[string]string{
							"kubernetes.io/metadata.name": ns,
						},
					},
				},
			},
		})
	}

	// 9. GitHub Token Minter (Minty)
	egressRules = append(egressRules, networkingv1.NetworkPolicyEgressRule{
		Ports: []networkingv1.NetworkPolicyPort{
			{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(8080))},
		},
		To: []networkingv1.NetworkPolicyPeer{
			{
				PodSelector: &metav1.LabelSelector{
					MatchLabels: map[string]string{
						"app": "github-token-minter",
					},
				},
			},
		},
	})

	// 10. Hindsight memory API in the agent namespace (Service and container port 8888).
	//     Unconditional, like rules 4, 5 and 9: the selector matches nothing on an
	//     install without --memory=hindsight. Without it every memory_retain and
	//     memory_recall from the gateway times out. A cluster that does not enforce
	//     NetworkPolicy at all connects anyway, which is why the missing rule went
	//     unnoticed: the install it breaks is the one that enforces the policy.
	egressRules = append(egressRules, networkingv1.NetworkPolicyEgressRule{
		Ports: []networkingv1.NetworkPolicyPort{
			{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(8888))},
		},
		To: []networkingv1.NetworkPolicyPeer{
			{
				PodSelector: &metav1.LabelSelector{
					MatchLabels: map[string]string{
						"app.kubernetes.io/name":      "hindsight",
						"app.kubernetes.io/component": "api",
					},
				},
			},
		},
	})

	// 11. The shell sandbox's sshd. Everything the model runs executes there, so
	//     without this rule the agent has no shell at all: buildShellSandboxNetworkPolicy
	//     opens the matching ingress, and a one-sided pair still drops the packet.
	//     A live install on a Dataplane V2 cluster is what surfaced it — the ssh
	//     dial timed out while both policies read as though they permitted it.
	//     Unconditional, like rules 9 and 10: the sandbox is not optional, and a
	//     cluster that does not enforce NetworkPolicy connects either way, which is
	//     exactly the install that would hide the omission again.
	egressRules = append(egressRules, networkingv1.NetworkPolicyEgressRule{
		Ports: []networkingv1.NetworkPolicyPort{
			{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(shellSandboxPort))},
		},
		To: []networkingv1.NetworkPolicyPeer{
			{
				PodSelector: &metav1.LabelSelector{
					MatchLabels: shellSandboxSelector(agent),
				},
			},
		},
	})

	// 12. The credential broker. The gateway holds no credential and calls nothing
	//     on the broker's credential surface, but the chat relay moved into that
	//     pod with it, so TEAMS_RELAY_URL addresses this Service — see
	//     credentialProxyBaseURL. Without the rule the
	//     gateway's pull against /v1/chat/events is dropped and the agent stops
	//     receiving chat, while every pod stays Running and the CR reads Ready.
	//     buildCredentialProxyNetworkPolicy already admits the gateway on this
	//     port; this is the other half, and rule 11's comment is there because
	//     the same pair was written one-sided once already.
	egressRules = append(egressRules, networkingv1.NetworkPolicyEgressRule{
		Ports: []networkingv1.NetworkPolicyPort{
			{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(credentialProxyPort))},
		},
		To: []networkingv1.NetworkPolicyPeer{
			{
				PodSelector: &metav1.LabelSelector{
					MatchLabels: credentialProxySelector(agent),
				},
			},
		},
	})

	// 13. The A2A bus, under `next` only. The NATS pods by label rather than
	//     CIDR: the pod IP does not survive a restart, and a policy pinned to
	//     an address silently stops matching. Egress here is deny-by-default,
	//     and a missing rule does not refuse the dial — it hangs it to the
	//     timeout, the least diagnosable shape this failure has.
	egressRules = append(egressRules, networkingv1.NetworkPolicyEgressRule{
		Ports: []networkingv1.NetworkPolicyPort{
			{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(4222))},
		},
		To: []networkingv1.NetworkPolicyPeer{
			{
				PodSelector: &metav1.LabelSelector{
					MatchLabels: map[string]string{
						labelPartOf:       a2aPartOf,
						a2aComponentLabel: "nats",
					},
				},
			},
		},
	})

	// Additional Egress rules from spec. Last, so a spec-supplied rule reads as an
	// addition to the operator's own set rather than being interleaved with it.
	if len(profile.AdditionalEgress) > 0 {
		egressRules = append(egressRules, profile.AdditionalEgress...)
	}

	return &networkingv1.NetworkPolicy{
		TypeMeta: metav1.TypeMeta{
			APIVersion: "networking.k8s.io/v1",
			Kind:       "NetworkPolicy",
		},
		ObjectMeta: metav1.ObjectMeta{
			Name:      agent.Name + "-gateway-netpol",
			Namespace: agent.Namespace,
			Labels: map[string]string{
				"app": agent.Name + "-gateway",
			},
		},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{
				MatchLabels: map[string]string{
					"app": agent.Name + "-gateway",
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

func extractAgentPluginEnvVars(agentPlugins []*agentv1alpha1.AgentPlugin) []corev1.EnvVar {
	var envs []corev1.EnvVar
	for _, plugin := range agentPlugins {
		envs = append(envs, plugin.Spec.Env...)
	}
	return envs
}

func mergeMaps(base, extra map[string]any) map[string]any {
	for k, v := range extra {
		if baseVal, ok := base[k]; ok {
			baseMap := toStrMap(baseVal)
			extraMap := toStrMap(v)
			if baseMap != nil && extraMap != nil {
				base[k] = mergeMaps(baseMap, extraMap)
				continue
			}

			baseSlice, okBase := toSlice(baseVal)
			extraSlice, okExtra := toSlice(v)
			if okBase && okExtra {
				for _, item := range extraSlice {
					if !containsValue(baseSlice, item) {
						baseSlice = append(baseSlice, item)
					}
				}
				base[k] = baseSlice
				continue
			}
		}
		base[k] = v
	}
	return base
}

// containsValue reports whether list already holds an element deep-equal to item.
//
// Not slices.Contains: that compares with ==, which panics when two elements share an
// uncomparable dynamic type. A plugin listing YAML mappings under an allowlisted key —
// perfectly ordinary config — would otherwise panic the reconcile and, since the panic is
// recovered and retried, wedge that PlatformAgent permanently.
func containsValue(list []any, item any) bool {
	for _, existing := range list {
		if reflect.DeepEqual(existing, item) {
			return true
		}
	}
	return false
}

func toStrMap(v any) map[string]any {
	if m, ok := v.(map[string]any); ok {
		return m
	}
	if m, ok := v.(map[any]any); ok {
		res := make(map[string]any)
		for k, val := range m {
			if strK, okStr := k.(string); okStr {
				res[strK] = val
			}
		}
		return res
	}
	return nil
}

func toSlice(v any) ([]any, bool) {
	if s, ok := v.([]any); ok {
		return s, true
	}
	if s, ok := v.([]string); ok {
		res := make([]any, len(s))
		for i, val := range s {
			res[i] = val
		}
		return res, true
	}
	return nil, false
}

//go:embed leader_elect.py
var leaderElectScript string

func buildPluginVolumeName(pluginName string) string {
	name := "plugin-" + pluginName
	if len(name) > 63 {
		hash := fmt.Sprintf("%x", sha256.Sum256([]byte(pluginName)))[:8]
		name = name[:54] + "-" + hash
	}
	return name
}

// buildPluginStagingContainerName generates the container name for the plugin staging initContainer.
// GKE Autopilot / gVisor injects the annotation "dev.gvisor.internal.seccomp.<container-name>" (28 bytes)
// into pod metadata without a slash prefix. The Kubernetes annotation name length limit is 63 bytes,
// so any container name longer than 35 bytes causes admission rejection.
func buildPluginStagingContainerName(pluginName string) string {
	name := pluginStagingContainerPrefix + pluginName
	if len(name) > maxAutopilotContainerNameLen {
		hash := fmt.Sprintf("%x", sha256.Sum256([]byte(pluginName)))[:8]
		name = name[:maxAutopilotContainerNameLen-9] + "-" + hash
	}
	return name
}
