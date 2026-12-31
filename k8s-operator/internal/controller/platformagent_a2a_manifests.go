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

// The A2A stack the operator renders on every install: the NATS/JetStream
// component, its stream/KV/topic provisioning, and the A2A gateway Deployment.
//
// The deployment spec (docs/designs/spec-nats-deployment.md) is the law for
// streams, retention, and the account layout; subjects come from the payload
// spec (docs/designs/spec-a2a-payloads.md).
//
// PLAYGROUND POSTURE (stage 1): no audit exporter, no breaker, gateway sweep as
// the only janitor. Each has a decided design in the specs; none gates letting
// people play. The bus came off that list: it runs as a three-server
// JetStream cluster with R3 streams by default (a2aNATSReplicas).
//
// Authentication came off that list. The auth callout is armed, and the
// identities that have a ServiceAccount and a client that presents it — the
// session pods above all — authenticate through it. The static users that
// remain are enumerated in a2aPostureComment below, which travels onto the
// cluster in the rendered config; keep the two in step.

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	goerrors "errors"
	"fmt"
	"math"
	"net"
	"os"
	"reflect"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	policyv1 "k8s.io/api/policy/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// a2aNATSDeletionRecheck is how long a CR's deletion waits after
	// marking its bus StatefulSet for deletion before it reaps the claims
	// (deleteA2ANATSStatefulSetFirst).
	a2aNATSDeletionRecheck = 5 * time.Second

	// a2aPartOf marks every object of the next stack, so
	// `kubectl get -l app.kubernetes.io/part-of=a2a-next` is the whole venue.
	a2aPartOf = "a2a-next"

	// a2aComponentLabel distinguishes the pieces for targeted cleanup — the
	// provision Job's name carries a content hash, so deletion goes by label.
	a2aComponentLabel = "kubeagents.x-k8s.io/a2a-component"

	// a2aProvisionComponent is the a2aComponentLabel value the provision Job
	// carries, and the selector both sweeps of it (deleteA2AProvisionJobs)
	// list by. The builder's a2aLabels call spells the same value; the two
	// are pinned together by TestReconcileA2ADeletesSupersededProvisionJobs.
	a2aProvisionComponent = "provision"

	// The merge patch applyA2AGatewayDeployment sends when the apply of the
	// gateway's Recreate strategy is refused over the rollingUpdate block the
	// API server defaulted onto a gateway applied before the strategy was set.
	// Both keys in one patch: nulling the block alone leaves the type at
	// RollingUpdate, and the server defaults the block straight back.
	a2aGatewayRecreateStrategyPatch = `{"spec":{"strategy":{"type":"Recreate","rollingUpdate":null}}}`

	// The LiteLLM ports the session fence grants, for the reason
	// buildAgentEgressNetworkPolicy's LiteLLM rule states in full: a Pod
	// selector matches after the ClusterIP translation, so the container port
	// is the one that must be named. 8080 is what this repository's chart and
	// integration config render; 80 covers an endpoint listening on the
	// Service port directly and 4000 is LiteLLM's upstream default.
	a2aLiteLLMServicePort   = int32(80)
	a2aLiteLLMUpstreamPort  = int32(4000)
	a2aLiteLLMContainerPort = int32(8080)

	// a2aDNSPort is name resolution, granted on both protocols.
	a2aDNSPort = int32(53)

	// The streams the bridge's, the agent's and the gateway's JetStream API
	// grants name,
	// spelled as the provision script creates them. A KV bucket is a stream
	// called KV_<bucket>, so the bucket name and the prefix are held apart.
	a2aTasksStream         = "TASKS"
	a2aTopicsStateStream   = "TOPICS-STATE"
	a2aTopicsJournalStream = "TOPICS-JOURNAL"
	a2aRuntimeStateBucket  = "runtime-state"
	a2aSessionStateBucket  = "session-state"
	a2aFeedbackBucket      = "feedback"
	a2aPeopleBucket        = "people"
	// a2aScheduledReportsBucket is lib.ScheduledReportsBucket: a schedule
	// trigger's finished runs, written by the gateway alone.
	a2aScheduledReportsBucket = "SCHEDULED_REPORTS"
	// a2aScheduleThreadsBucket is lib.ScheduleThreadsBucket: each
	// schedule's home-channel thread for a UTC day, the gateway's alone.
	a2aScheduleThreadsBucket = "SCHEDULE_THREADS"
	// a2aNotifyThreadsBucket is lib.NotifyThreadsBucket: the home-channel
	// threads the gateway opened with a keyed notify post, its alone.
	a2aNotifyThreadsBucket = "NOTIFY_THREADS"
	// a2aScheduleProposalsBucket is lib.ScheduleProposalsBucket: a schedule
	// change awaiting the confirm of the person who asked, the gateway's
	// alone.
	a2aScheduleProposalsBucket = "SCHEDULE_PROPOSALS"
	// a2aEventReportsBucket is lib.EventReportsBucket: an event trigger's
	// finished runs, written by the gateway alone.
	a2aEventReportsBucket = "EVENT_REPORTS"
	// a2aScheduledRunStepsBucket is lib.ScheduledRunStepsBucket: a schedule
	// trigger's finished runs' steps, kept as long as their reports, written
	// by the gateway alone.
	a2aScheduledRunStepsBucket = "SCHEDULED_RUN_STEPS"
	// a2aEventRunStepsBucket is lib.EventRunStepsBucket: an event trigger's
	// finished runs' steps, kept as long as their reports, written by the
	// gateway alone.
	a2aEventRunStepsBucket = "EVENT_RUN_STEPS"
	// a2aUserMemoryBucket is lib.UserMemoryBucket: per-user and shared
	// conversational memory notes for the gateway's file-mode memory store,
	// read and written by the gateway alone.
	a2aUserMemoryBucket         = "user-memory"
	a2aUserMemoryMaxBucketBytes = 64 * 1024 * 1024
	a2aUserMemoryMaxValueBytes  = 64 * 1024
	a2aKVStreamPrefix           = "KV_"

	// a2aMemoryModeEnvVar names the gateway's conversational memory mode,
	// derived from spec.harness.memory.provider (resolveA2AMemoryMode).
	a2aMemoryModeEnvVar    = "A2A_MEMORY_MODE"
	a2aMemoryModeOff       = "off"
	a2aMemoryModeHindsight = "hindsight"
	a2aMemoryModeFile      = "file"

	// a2aProfileSubmitStream holds the profiles' submissions, every subject
	// under a2aProfileSubmitPrefix (lib.ProfileSubmitStream and
	// lib.SubmitSubjectPrefix). Its consumers are the operator's alone.
	a2aProfileSubmitStream = "PROFILE_SUBMITS"
	a2aProfileSubmitPrefix = "a2a.submit."
	// a2aProfileSubmitMaxAge is PROFILE_SUBMITS' max age. The dispatch
	// config carries it too (SubmitRetentionSeconds), so the dispatcher
	// keeps finished tasks' tombstones at least as long as a re-created
	// durable could replay them.
	a2aProfileSubmitMaxAge = 72 * time.Hour

	// a2aDispatchStopStream holds the gateway's stop records, one per task
	// on a2aDispatchStopPrefix<profile>.<task> (contract addendum 9;
	// lib.DispatchStopStream and lib.DispatchStopSubject name them). The
	// gateway is its only writer and the dispatcher its only reader.
	a2aDispatchStopStream = "DISPATCH_STOPS"
	a2aDispatchStopPrefix = "a2a.stop."

	// a2aNATSConfGrantLine renders one allow-list entry at the depth
	// renderA2APermission puts them: the subject-list indent, two more for
	// the bracketed list inside the direction's block, the quoted subject, a
	// trailing comma.
	//
	// Derived rather than spelled, because it was spelled once and the depth
	// moved under it. Adding deny lists wrapped every allow list in a block
	// of its own and pushed the entries two spaces right; the literal still
	// compiled, still looked like a grant line, and simply stopped matching
	// the render -- which took out the one control that proves the worker's
	// enumerated grants are narrower than the `$JS.API.>` they replaced.
	a2aNATSConfGrantLine = a2aSubjectListIndent + "    " + "%q,"

	// a2aProvisionWritablePath is the one writable path the provision
	// container has: the emptyDir mount, the nats CLI's HOME and
	// XDG_CONFIG_HOME, and its working directory. Four references that have to
	// agree, so they read from one name rather than four string literals.
	a2aProvisionWritablePath = "/tmp"

	// Two of the three third-party pins; the bus reloader's is in
	// platformagent_a2a_nats_reload.go. images.json carries these (as `nats`
	// and `nats-box`), and hack/check-image-inventory.sh holds these constants
	// to it on the normalised reference, so a bump starts there. The short
	// Docker Hub spelling stays: it is the string the operator renders, and
	// qualifying it to docker.io/library/... would change the pod template
	// on every running next install, rolling the NATS pod and minting a new
	// provision Job for the same image. Pinned by exact version and the
	// digest of its multi-arch OCI index, like the reloader and the exporter:
	// a floating tag would let two installs a day apart run different servers.
	// A bump changes this string, images.json and the docs table together,
	// and rolls every running bus once.
	a2aNATSImageEnvVar      = "A2A_NATS_IMAGE"
	defaultA2ANATSImage     = "nats:2.14.11-alpine@sha256:072b45f71237871f0e79137aadfcf3bec7b43dec8419f8aa3318f54f9b78c055"
	a2aProvisionImageEnvVar = "A2A_PROVISION_IMAGE"
	// nats-box carries the nats CLI the provisioning script drives.
	defaultA2AProvisionImage = "natsio/nats-box:0.20.2@sha256:5162fca0f56ebe6f78e612e1ded143ce978e088393476033020e6251358dba6f"
	// prometheus-nats-exporter, the metrics sidecar in the NATS pod
	// (a2aNATSExporterContainer); images.json carries it as
	// prometheus-nats-exporter. Pinned by digest as well as tag, the OCI
	// index, so the same reference serves amd64 and arm64 nodes.
	a2aNATSExporterImageEnvVar = "A2A_NATS_EXPORTER_IMAGE"
	// a2aNATSExporterOmittedReason is the Warning event's reason when the
	// NATS pod renders without the metrics sidecar (a2aNATSExporterOmitted).
	a2aNATSExporterOmittedReason = "A2ABusMetricsExporterOmitted"
	defaultA2ANATSExporterImage  = "natsio/prometheus-nats-exporter:0.20.3@sha256:4b8ddc1c86fec360b5cd3d5e1fbc6fb52bdafd5805bba3901cc52926538af255"

	// Requests and limits on the next-stack pods. A namespace whose
	// ResourceQuota requires limits refuses a pod that omits them at
	// admission, per container, and the refusal surfaces as a stack that
	// never schedules while nothing in the render looks wrong (the sandbox's
	// own resources block says the same). On a GKE Autopilot cluster a pod
	// with no requests is also sized at the platform's per-pod default (0.5
	// vCPU and 2GiB on the general-purpose class, observed on the dev
	// install), which is more than any of these uses; and on an Autopilot
	// cluster without Pod bursting the limit is rewritten to equal the
	// request, so every request below is also a ceiling the pod can live
	// under, which is why NATS asks for more than it uses idle.
	//
	// Sized from what the pods use on a dev install (NATS about 10Mi and a
	// few millicores idle with the four streams provisioned; the gateway and
	// the callout under 20Mi; the provisioning Job a short nats CLI run) with
	// headroom for an eval run's traffic, not from a load measurement. NATS
	// gets the most: JetStream keeps stream indexes in memory and the TASKS
	// stream is capped at 8GiB on disk (a2aTasksMaxBytes). Named constants so the next
	// measurement changes one line.
	a2aNATSCPURequest = "250m"
	// The one-server bus's init step (a2aNATSStaleMetaContainer): a shell,
	// one du and one rm. Requests equal limits, under the server's own, so
	// it never raises the pod's effective request.
	a2aNATSStaleMetaCPU    = "50m"
	a2aNATSStaleMetaMemory = "64Mi"
	a2aNATSMemoryRequest   = "512Mi"
	a2aNATSCPULimit        = "1"
	a2aNATSMemoryLimit     = "1Gi"

	// The exporter sidecar holds one scrape's worth of /varz and /jsz JSON
	// at a time, and -jsz=all brings every consumer with it, so its memory
	// and CPU grow with the bus's consumers (about two per AgentProfile).
	// Measured with a synthetic /jsz: 20Mi on a dev bus with five consumers,
	// 31Mi at 500, 90Mi and 0.7 CPU-seconds a scrape at 2,000, 121Mi and 4
	// CPU-seconds at 5,000. The limits are sized for 2,000, the stated
	// ceiling (about 1,000 clusters' profiles); past it the exporter nears
	// its memory limit, and an OOM kill takes the container and so the pod's
	// readiness. On an Autopilot cluster without Pod bursting the limits are
	// rewritten to the requests, 50m and 96Mi; the loop derives GOMEMLIMIT
	// from the real limit, and measured there the exporter peaked at 70Mi
	// with 2,000 consumers (a scrape about 12s) and 78Mi with 3,000, where a
	// scrape at 50m outlasts the 30s interval. So the ceiling holds there
	// too, bound by CPU rather than memory.
	// The CPU request is the stack's floor, 50m, rather than what the
	// exporter uses idle, so a namespace LimitRange that admits the bus's
	// other containers admits this one: a refused sidecar would keep its
	// server out of the bus.
	a2aNATSExporterCPURequest    = "50m"
	a2aNATSExporterMemoryRequest = "96Mi"
	a2aNATSExporterCPULimit      = "500m"
	a2aNATSExporterMemoryLimit   = "192Mi"
	// The Go runtime's soft limit, below the container's so the exporter
	// collects garbage before the kernel kills the container (which the
	// supervisor loop cannot survive). The loop replaces it with 80% of the
	// limit it reads from its cgroup (a2aNATSExporterSupervisor); this is
	// the value where it can't read one, 80% of the rendered limit (192Mi
	// gives 153.6MiB, rounded down to a whole MiB). GOMEMLIMIT takes a byte
	// count with an IEC suffix.
	a2aNATSExporterGoMemLimit = "153MiB"

	a2aGatewayCPURequest    = "50m"
	a2aGatewayMemoryRequest = "64Mi"
	a2aGatewayCPULimit      = "500m"
	a2aGatewayMemoryLimit   = "512Mi"

	a2aProvisionCPURequest    = "50m"
	a2aProvisionMemoryRequest = "64Mi"
	a2aProvisionCPULimit      = "200m"
	a2aProvisionMemoryLimit   = "256Mi"

	// The callout already carried requests and a memory limit; the CPU
	// limit is what a limits.cpu quota was still missing, and a refused
	// callout is a provision Job the operator never creates (the gate on
	// its creation in reconcileA2A) and a CR that reads Provisioning for it.
	a2aCalloutCPULimit = "500m"

	// The verifier is the same shape of request-reply service as the
	// callout and is sized to match it. Its limits matter for the same
	// reason the callout's do, one step further along: a namespace whose
	// ResourceQuota sets limits.cpu refuses a pod that omits it at
	// admission, and a verifier that never comes up means every executor
	// refuses every submission -- terminally, since the executors do not
	// retry a refusal.
	a2aVerifierCPURequest    = "50m"
	a2aVerifierMemoryRequest = "64Mi"
	a2aVerifierCPULimit      = "500m"
	a2aVerifierMemoryLimit   = "256Mi"

	a2aGatewayImageEnvVar = "A2A_GATEWAY_IMAGE"
	// The first-party next-stack images the operator renders — this one, the
	// worker below, the auth callout (platformagent_a2a_callout.go), the
	// capability verifier (platformagent_a2a_verifier.go) and the tools image
	// the MCP server and curator run (platformagent_a2a_mcp.go) — are release
	// surface: .github/workflows/docker-publish-ghcr.yml builds them beside
	// the other first-party images, images.json carries them (as a2a-gateway,
	// a2a-worker, a2a-authcallout, a2a-verifier and a2a-tools), and
	// hack/check-image-inventory.sh holds these names to the inventory's
	// entries (the name, and the repository as that name under the agent
	// image's registry). Bare names, like shellSandboxRepositoryName: the
	// registry is never this constant's to say. They resolve through
	// a2aReleaseImage: the env override, else this name under the registry
	// and tag of OPERATOR_IMAGE, else of the agent image the operator
	// resolves for itself (whose fallback is the published registry). So a
	// chart install at X.Y.Z pulls these at X.Y.Z, and an install that
	// mirrored the operator has mirrored these too.
	a2aGatewayImageName = "a2a-gateway"

	// The session-pod image, on the same terms as the gateway above. The
	// gateway binary carries a default of its own for the same image
	// (defaultWorkerRepository in gateway/config.go, the published repository
	// at :latest), which is what a gateway run outside the operator falls
	// back to; the operator renders the env unconditionally so that the
	// override exists wherever the operator is what installed the gateway. Arming spawning
	// without it would mean an install that flips next pulls an image no
	// operator input can redirect.
	a2aWorkerImageEnvVar = "A2A_WORKER_IMAGE"
	// a2aSessionHarnessEnvVar carries spec.harness.sessionWorker.type to
	// the gateway (a2a/gateway/config.go reads it).
	a2aSessionHarnessEnvVar = "A2A_SESSION_HARNESS"
	// a2aSessionRuntimeClassEnvVar carries
	// spec.harness.experimental.shellSandbox.runtimeClassName to the gateway
	// so spawned A2A session pods run under the same kernel sandbox as
	// <agent>-shell and AgentProfile workers (a2a/gateway/config.go reads it).
	a2aSessionRuntimeClassEnvVar = "A2A_SESSION_RUNTIME_CLASS"
	// sessionHarnessCondition is False (reason sessionHarnessReasonNotSupported)
	// while spec.harness.sessionWorker.type names a harness this operator
	// doesn't render, and absent otherwise.
	sessionHarnessCondition          = "SessionHarness"
	sessionHarnessReasonNotSupported = "SessionHarnessNotSupported"
	a2aImagePullRefsEnvVar           = "A2A_IMAGE_PULL_REFS"
	a2aImagePullRefsSep              = ","

	// a2aInjectBackendEnvVar arms the gateway's inject backend, and it is
	// read from the CONTROLLER's environment rather than from the CR.
	//
	// Why an operator env var and not a CRD field, which is how `spec.mode`
	// reaches the operator: this is not a posture a cluster's owner chooses,
	// it is a property of the install being an eval install. The door maps a
	// principal out of a request body behind a bearer token
	// (a2a/gateway/inject.go), so a CRD field would put "render the door
	// that asserts a body-supplied principal" in the API a user edits, and
	// the operator would be obliged to honour it. The image overrides above
	// are the right precedent: operator-scoped, set by whoever deploys the
	// operator, invisible to the CR.
	//
	// Nothing sets it by default. A developer sets it by hand on the operator
	// Deployment; hack/ci-deploy.sh sets it through the chart's
	// operator.extraEnv, where the A2A image overrides already go -- so
	// `AGENT_TRANSPORT=inject` on an install deployed another way finds no
	// Service to reach.
	//
	// It is read the same way a2aStrictEventsWriter is: anything but an
	// explicit "true" is off, so a typo leaves the door shut.
	a2aInjectBackendEnvVar = "A2A_INJECT_BACKEND"

	// a2aNATSDebugEnvVar turns on nats-server's debug logging on the bus, for
	// CI only (#5708): hack/ci-deploy.sh sets it through operator.extraEnv, so
	// a failing run's server logs carry the meta group's raft votes, terms and
	// peer updates. It is never a CR field or a chart value, so an install
	// can't turn it on by accident (only operator.extraEnv reaches it). Debug, never trace: trace logs protocol
	// frames, payloads and CONNECT included, and CI logs are public. Debug
	// names connections and the public keys they authenticated with, nothing
	// secret. Anything but an explicit "true" is off. It reaches the operator
	// only through the chart's operator.extraEnv, which takes any variable, so
	// turning it on is a deliberate act.
	a2aNATSDebugEnvVar = "A2A_NATS_DEBUG"

	// a2aSessionClusterViewEnvVar arms the session pods' temporary read-only
	// cluster view: session pods route kubectl through <agent>-kube-proxy
	// (read-only-dry-run with Secret redaction) and reach the credential
	// broker's `session` role for read-only gcloud. A demo aid until
	// declarative profiles (spec-subagent-profiles) carry a session's
	// identity and tools; the flag and everything it renders go when they
	// do. Since 2026-11-20 the view is on by default for the session route
	// (#6538), and the flag is an operator-level override: "true" turns it
	// on on any route, "false" turns it off on the session route
	// (a2aSessionClusterViewEnabled). Unset, it follows the route, so a
	// platform-route install still gets no view.
	a2aSessionClusterViewEnvVar = "A2A_SESSION_CLUSTER_VIEW"
	// The platform agent's trusted-human allowlists, handed to the gateway
	// so a session's request to delegate to the platform agent is checked
	// against the same lists the agent's own adapters enforce. Spelled the
	// same in a2a/gateway/allowlist.go; the conformance suite pins it.
	a2aTargetAllowedUsersGchatEnvVar = "A2A_TARGET_ALLOWED_USERS_GCHAT"
	a2aTargetAllowedUsersSlackEnvVar = "A2A_TARGET_ALLOWED_USERS_SLACK"
	a2aTargetAllowedUsersTeamsEnvVar = "A2A_TARGET_ALLOWED_USERS_TEAMS"

	// a2aTierMembershipEnvVar carries spec.tiers.membership to the gateway
	// as backend:user=tier, comma-separated, plaintext like the allowlists:
	// the gateway HMACs the ids. Spelled the same in a2a/gateway/
	// tier_membership.go (EnvTierMembership).
	a2aTierMembershipEnvVar = "A2A_TIER_MEMBERSHIP"

	// a2aInjectListenEnvVar is what the operator renders onto the gateway to
	// select the backend; a2aInjectListenHost and a2aInjectPort are the
	// address it listens on. The host is the pod's loopback, not every
	// interface: the door's only caller is the eval runner's `kubectl
	// port-forward`, which the kubelet serves from inside the pod's network
	// namespace, so loopback reaches it and nothing on the pod network does
	// -- another pod dialling the inject Service gets connection refused,
	// whatever the NetworkPolicy says. That is the same posture as the
	// dashboard (dashboardPort in platformagent_manifests.go), and it is
	// what withholds the listener from the cluster; buildA2AGatewayNetworkPolicy
	// stays as a second control over the same edge.
	//
	// Untyped on purpose, like a2aNATSClientPort: the container port wants
	// an int32, the fence wants an intstr, and the listen address wants a
	// string.
	a2aInjectListenEnvVar = "A2A_INJECT_LISTEN"
	a2aInjectListenHost   = "127.0.0.1"
	a2aInjectPort         = 8099

	// a2aInjectConfirmEnvVar lets the door take intent "confirm", which
	// submits a turn with a change requested (a2a/gateway inject.go). The
	// door's caller is the eval harness, a program, so that is automation
	// by design and rides on the same operator flag as the door; a gateway
	// with the door armed by hand and without this refuses the intent.
	a2aInjectConfirmEnvVar = "A2A_INJECT_CONFIRM"

	// The one identity the inject door admits, and the principal it stands
	// for. The gateway resolves an injected author through a principal map
	// like any other non-gchat backend, so the eval runner needs an entry in
	// one -- and the map the gateway mounts by default is a hand-made
	// ConfigMap for a Discord install, which an eval project does not have.
	//
	// The key carries the door's prefix and the value is an eval identity,
	// and neither is decoration: the gateway looks up "inject:<author>" in
	// this map alone and refuses any value outside the eval namespace
	// (resolveInjectPrincipal in a2a/gateway/gchat.go). Between them, a door
	// that takes its author from a request body cannot assert a principal a
	// real backend's sender could hold -- the property the Discord test
	// backend's mapping table has (spec-chatops-gateway.md, "The test
	// backend"), which a body-supplied author would otherwise lose.
	a2aInjectAuthor          = "devops-bench"
	a2aInjectPrincipalPrefix = "inject:"
	a2aInjectPrincipal       = "eval:devops-bench"

	// a2aInjectPrincipalMapDir is where that map is mounted and
	// a2aInjectPrincipalMapKey the file in it; a2aInjectPrincipalMapPath is
	// the two joined, which is what the gateway reads.
	//
	// A file of "id principal" lines rather than the directory-of-one-file-
	// per-id shape the chat map uses, because the key carries a colon and a
	// colon is not a legal ConfigMap key.
	//
	// A path of its own rather than the gateway's default, and a SEPARATE
	// env (A2A_INJECT_PRINCIPAL_MAP) rather than a repointing of
	// A2A_PRINCIPAL_MAP: the door can now be armed beside a real backend,
	// and repointing the one variable would have taken that backend's
	// identities away with it.
	a2aInjectPrincipalMapDir  = "/etc/a2a/inject-principal-map"
	a2aInjectPrincipalMapKey  = "principals"
	a2aInjectPrincipalMapPath = a2aInjectPrincipalMapDir + "/" + a2aInjectPrincipalMapKey
	a2aInjectPrincipalMapEnv  = "A2A_INJECT_PRINCIPAL_MAP"

	// The door's bearer token: the Secret key it lives under, the env the
	// gateway reads it from, and how many random bytes it carries.
	//
	// The token is the door's access control, not a second layer over the
	// NetworkPolicy. The fence governs pod-network traffic and the eval
	// runner reaches the Service through `kubectl port-forward`, which
	// enters from the node and is exempt -- so without this, everyone
	// holding pods/portforward in the namespace could drive the platform
	// persona with the install's cluster and GitHub credentials. 32 bytes
	// because it is machine-generated and machine-read; nothing types it.
	a2aInjectTokenKey      = "token"            // #nosec G101 -- Secret key name, not a credential
	a2aInjectTokenEnvVar   = "A2A_INJECT_TOKEN" // #nosec G101 -- Environment variable name, not a credential
	a2aInjectTokenNumBytes = 32

	// a2aAgentDoorEnvVar arms the gateway's A2A door -- the ingress for an
	// agent caller that speaks the A2A protocol (a2a/gateway/a2adoor.go) --
	// and it is read from the CONTROLLER's environment for every reason
	// a2aInjectBackendEnvVar is: the door resolves a caller-named identity
	// through a door-scoped map into the eval namespace, and whether an
	// install carries such a door is a property of who deployed the
	// operator, not a field a cluster's owner edits. Anything but an
	// explicit "true" is off. When the door grows identity classes a
	// customer install can carry (token verification against an audience),
	// the switch that renders THAT is a different decision from this one.
	a2aAgentDoorEnvVar = "A2A_AGENT_DOOR"

	// The door's listen address: the pod's loopback on its own port, beside
	// the inject door's, so the two can be armed together. Reached the way
	// the inject door is, by `kubectl port-forward` to the ClusterIP below;
	// a real ingress is a later change and a decision of its own.
	a2aDoorListenEnvVar = "A2A_DOOR_LISTEN"
	a2aDoorListenHost   = "127.0.0.1"
	a2aDoorPort         = 8098

	// The console door on its own: with it set, a gateway that has no chat
	// backend and no other door starts on the console door alone rather
	// than refusing "no chat backend" (a2a/gateway/config.go, ConsoleDoor).
	// Rendered on every next gateway, backend or not: beside a backend it
	// changes nothing, and a backend taken away (the discord-bot Secret
	// deleted, its key removed, Chat or Slack disabled) leaves a
	// console-only gateway rather than a crash loop. So every next install
	// runs a gateway, and the MCP server always has one behind it.
	a2aConsoleDoorEnvVar = "A2A_CONSOLE_DOOR"

	// The one caller the door admits and the principal it stands for. The
	// key carries the door's prefix and the value is an eval identity, and
	// the gateway refuses anything else (resolveA2APrincipal in
	// a2a/gateway/gchat.go), which is what keeps a door that takes its
	// caller from a request unable to assert a principal a real backend's
	// sender could hold. The name is what an MCP bridge or a curl demo
	// presents in the caller header.
	a2aDoorCaller          = "external-agent"
	a2aDoorPrincipalPrefix = "a2a:"
	a2aDoorPrincipal       = "eval:external-agent"

	// The door's own map, mounted at its own path and named to the gateway
	// by its own env: never the chat map, never the inject map.
	a2aDoorPrincipalMapDir  = "/etc/a2a/a2a-door-principal-map"
	a2aDoorPrincipalMapKey  = "principals"
	a2aDoorPrincipalMapPath = a2aDoorPrincipalMapDir + "/" + a2aDoorPrincipalMapKey
	a2aDoorPrincipalMapEnv  = "A2A_DOOR_PRINCIPAL_MAP"

	// The door's bearer token, minted like the inject door's and for the
	// same reason: it is the access control, not a layer over the fence.
	a2aDoorTokenKey    = "token"          // #nosec G101 -- Secret key name, not a credential
	a2aDoorTokenEnvVar = "A2A_DOOR_TOKEN" // #nosec G101 -- Environment variable name, not a credential

	// a2aStrictEventsWriterEnvVar is read from the CONTROLLER's environment
	// and rendered onto the gateway, the same override shape as the worker
	// image above. It exists so that tightening the `…events` writer-class
	// agreement check from advisory to refusal is an operator action rather
	// than a code change: the check must stay advisory for one TASKS
	// retention window after an install takes the supervisor subject split,
	// because until then the stream still holds supervisor terminals written
	// on `…events` before it, and refusing those folds every recent task
	// non-terminal. A flip that needed a new image would not get made.
	a2aStrictEventsWriterEnvVar = "A2A_STRICT_EVENTS_WRITER"
	a2aWorkerImageName          = "a2a-worker"

	// a2aCardStopEnvVar is a third controller-read override, rendered onto
	// the gateway under the same name: whether a chat `stop` also stops the
	// kanban cards the conversation filed (gke-labs#3263). Off unless the
	// operator carries an explicit "true", so the rollout is opt-in per
	// install: the control it sends needs a hermes-bridge sidecar and an
	// agent image that answer it, and the operator cannot tell which images
	// an install runs. An older bridge rejects the control and the gateway
	// answers that it couldn't confirm the cards stopped, so an early flip
	// is a hedged reply rather than broken; the default stays off until the
	// images that answer it ship together. a2aCardStopTimeoutEnvVar is the gateway's wait for the
	// control, rendered at the gateway's default (a2aCardStopTimeout).
	a2aCardStopEnvVar        = "A2A_CARD_STOP"
	a2aCardStopTimeoutEnvVar = "A2A_CARD_STOP_TIMEOUT"
	// a2aDelegationRoundsMaxEnvVar is a controller-read setting rendered onto
	// the gateway under the same name: how many delegate requests one
	// profile task may make (the gateway's delegation.rounds rule, #6789).
	// The chart sets it from operator.delegation.roundsMax. Rendered
	// explicitly at 1, the only value supported for now (lifting it is a
	// later change): the operator refuses any other value, logging why at
	// startup (ValidateA2ADelegationRoundsMax) and rendering 1, and the
	// gateway clamps one over 1 the same way.
	a2aDelegationRoundsMaxEnvVar = "A2A_DELEGATION_ROUNDS_MAX"
	// a2aDelegationRoundsSupported is the one value a2aDelegationRoundsMax
	// renders for now.
	a2aDelegationRoundsSupported = 1
	// a2aCardStopTimeout is the gateway's default wait for a card-stop
	// control, rendered explicitly: above the bridge's worst case for one
	// (about 60 s: its 5 s capability check, 20 s turn wait and 35 s POST;
	// a2a/hermes-bridge/cardstop.go).
	a2aCardStopTimeout = "75s"

	// a2aCapabilityRequiredEnvVar is the other controller-read override, and
	// it defaults the other way round. The capability check is armed unless
	// an operator explicitly disarms it, because the posture it protects —
	// an executor refusing a verb its capability does not permit — is the
	// point of the mechanism, not a tightening of one.
	//
	// It exists for exactly one situation: a mixed-version install, where a
	// gateway that mints is in front of executors that predate the check, or
	// the reverse. Both halves read this same variable, so the two cannot
	// drift — but they reach it by two different routes, and the claim was
	// only half true until both were rendered. The gateway passes its own
	// resolved setting down to the session pods it spawns, which covers the
	// `delegate:` route. The default route's executor is the bridge sidecar,
	// which reads its own container's environment, so the operator renders
	// this onto every CR-authored sidecar too (a2aExecutorSidecarEnv). Without
	// that second render an install that relaxed the gateway got a bridge
	// still refusing every capability-less submission: the half-armed state
	// the single switch exists to make unreachable.
	a2aCapabilityRequiredEnvVar = "A2A_CAPABILITY_REQUIRED"

	// a2aDefaultAddresseeEnvVar carries spec.harness.tuning.defaultRoute,
	// resolved by resolveA2ADefaultRoute, onto the gateway (which routes a
	// plain conversation's first message by it) and onto the platform agent
	// container, which the hermes-bridge sidecar copies, so all three read
	// the one value.
	a2aDefaultAddresseeEnvVar = "A2A_DEFAULT_ADDRESSEE"

	// a2aConfigHashPlaceholder is the stand-in a2aConfigRolloutHash puts where
	// each password goes when it re-renders nats.conf for hashing. It carries
	// the key name so moving a credential from one user to another is still a
	// changed render, and it is the reason the digest in the pod template is
	// not a digest of the credentials.
	a2aConfigHashPlaceholder = "{{a2a-credential:%s}}"

	// a2aConfigHashRotationSeparator joins that render to the creds Secret's
	// resourceVersion, which is what makes an in-place credential rotation
	// roll the bus. A NUL byte cannot appear in the render, so no config text
	// can forge the boundary and pass itself off as a resourceVersion.
	a2aConfigHashRotationSeparator = "\x00resourceVersion="

	// a2aConfigHashLength is how much of the hex digest rides the pod-template
	// annotation. The annotation is a change detector, not an identifier.
	a2aConfigHashLength = 16

	// a2aNATSClientPort is the bus's client port: what the server listens on,
	// what the Service and the container port publish, what the ingress fence
	// allows, what the session-pod fence grants, and what every client URL
	// below dials. One name because those have to agree — a port changed in
	// all but one of them is a bus nothing can reach, and each is in a
	// different shape (a config line, an int32, an intstr, a URL) so a grep
	// does not reliably find them all. A fence and a listener that disagree
	// about a port fail as a timeout rather than as a refusal, which is the
	// slowest way to find this out.
	//
	// Untyped on purpose: strconv.Itoa below wants an int and the container
	// port wants an int32.
	a2aNATSClientPort = 4222

	// The monitor listener, named for the same reason: it is written in the
	// config, the container port and the Service, and the ingress fence
	// argues about all three by number.
	a2aNATSMonitorPort = 8222

	// The cluster route listener: server to server only, on a multi-server
	// bus (a2aNATSReplicas above 1). Written in the config's cluster block,
	// the container port, the routes Service and the bus fence's peer rule.
	a2aNATSRoutePort = 6222

	// The creds Secret's keys. Each is written in at least three places — this
	// list, the nats.conf template, and whatever workload consumes it through
	// a secretKeyRef — and a key that disagrees between them renders
	// `password: ""` or mounts nothing, so they are named rather than spelled
	// out at each site.
	a2aGatewayPasswordKey    = "gateway-password"     // #nosec G101 -- Secret key name, not a credential
	a2aBridgePasswordKey     = "bridge-password"      // #nosec G101 -- Secret key name, not a credential
	a2aSeedPasswordKey       = "seed-password"        // #nosec G101 -- Secret key name, not a credential
	a2aWebPasswordKey        = "web-password"         // #nosec G101 -- Secret key name, not a credential
	a2aConsolePasswordKey    = "console-password"     // #nosec G101 -- Secret key name, not a credential
	a2aConsoleMCPPasswordKey = "console-mcp-password" // #nosec G101 -- Secret key name, not a credential
	a2aSysPasswordKey        = "sys-password"         // #nosec G101 -- Secret key name, not a credential
	a2aCalloutPasswordKey    = "callout-password"     // #nosec G101 -- Secret key name, not a credential
	// a2aBridgeActivityKey signs the gateway's tool-call deliveries to the
	// bridge's activity door when the bridge runs tasks through the pod's API
	// server (a2a/hermes-bridge/api.go): the agent container's hermes signs
	// with it, the bridge sidecar verifies with it. Not a bus password; it
	// lives here because this Secret is minted once, repaired when a key is
	// missing, and already read by the bridge.
	a2aBridgeActivityKey = "bridge-activity-key"

	// The pod-wide hooks.outbound entry the managed config carries for the
	// bridge's activity door, each value the bridge's own
	// (a2a/hermes-bridge/activity.go): the entry name, which a CLI child's
	// scope drops in favour of its per-task entry; the env var hermes reads
	// the signing key from; the door's loopback URL (DefaultActivityListen
	// plus ActivityPath); and the delivery timeout.
	a2aActivityHookName       = "a2a-bridge-activity"
	a2aActivitySecretEnvVar   = "A2A_ACTIVITY_SECRET" // #nosec G101 -- Environment variable name, not a credential
	a2aActivityHookURL        = "http://" + a2aActivityDoorListen + "/hermes/tool-events"
	a2aActivityHookTimeoutSec = 10

	// The bridge sidecar's env keys and values the hook's gate reads
	// (a2aBridgeDoorDeclared), each the bridge's own
	// (a2a/cmd/hermes-bridge/main.go): the executor key and its API value,
	// the key whose presence picks that executor when the executor key is
	// unset, and the door's listen key with its default address. An empty
	// value reads as unset there, so it is the default here.
	a2aBridgeExecutorEnvVar       = "BRIDGE_EXECUTOR"
	a2aBridgeExecutorAPI          = "api"
	a2aBridgeAPIServerKeyEnvVar   = "API_SERVER_KEY"
	a2aBridgeActivityListenEnvVar = "BRIDGE_ACTIVITY_LISTEN"
	a2aActivityDoorListen         = "127.0.0.1:8651"

	// a2aProvisionJobNameInfix sits between the agent's name and the digest in
	// the provision Job's name; a2aProvisionJobNameHashLength is how much of
	// the hex digest follows it. Eight characters is a change detector, the
	// same role the annotation above plays, and it is what
	// a2aPasswordDigestNeedles in the tests assumes when it checks that no
	// credential digest reaches a rendered name.
	a2aProvisionJobNameInfix      = "-a2a-provision-"
	a2aProvisionJobNameHashLength = 8

	// a2aDiscordBotSecretName is the hand-made Secret carrying the Discord bot
	// token, the backend the gateway falls back to when the CR arms neither
	// Chat nor Slack (buildA2AGatewayDeployment).
	a2aDiscordBotSecretName = "discord-bot"
	a2aDiscordBotTokenKey   = "token" // #nosec G101 -- Secret key name, not a credential

	// The Slack backend the operator renders under mode: next when
	// spec.integration.slack is enabled (a2aSlackArmed): the pair is read
	// through the CR's botTokenSecretRef and appTokenSecretRef, which the
	// CRD requires once Slack is enabled. The env names are the gateway's;
	// docs/README.md says this file must agree with a2a/gateway/config.go.
	a2aSlackBotTokenEnvVar = "SLACK_BOT_TOKEN" // #nosec G101 -- Environment variable name, not a credential
	a2aSlackAppTokenEnvVar = "SLACK_APP_TOKEN" // #nosec G101 -- Environment variable name, not a credential
	// The Slack allowlist the gateway gates a sender on before the map,
	// carried the way Chat's is (a2aGchatAllowedUsersEnvVar).
	a2aSlackAllowedUsersEnvVar  = "A2A_SLACK_ALLOWED_USERS"
	a2aSlackAllowAllUsersEnvVar = "A2A_SLACK_ALLOW_ALL_USERS"
	// a2aSlackTestUsersEnvVar names the end-to-end test users whose
	// app-attributed posts the gateway reads as theirs. The operator reads it
	// from its own environment (as a2aInjectBackendEnvVar) and renders it onto
	// the gateway under the same name; a2a/gateway/config.go's
	// EnvSlackTestUsers.
	a2aSlackTestUsersEnvVar = "A2A_SLACK_TEST_USERS"
	// The principal map the gateway resolves Discord and Slack senders
	// through: one path (A2A_PRINCIPAL_MAP, the gateway's default spelled
	// out), one volume, and one source in it, the armed backend's table
	// (a2aPrincipalMapVolumeSource): the admin-owned a2a-slack-principal-map
	// Secret of spec-chatops-gateway.md, "The Slack adapter", when Slack is
	// armed, and otherwise the hand-made principal-map ConfigMap that is
	// Discord's test table. Optional either way, which is the gateway's own
	// rule for a missing map: it runs, Discord senders drop at verification,
	// and listed Slack senders are attributed by member id.
	a2aPrincipalMapEnvVar          = "A2A_PRINCIPAL_MAP"
	a2aPrincipalMapDir             = "/etc/a2a/principal-map"
	a2aPrincipalMapVolume          = "principal-map"
	a2aPrincipalMapConfigMapName   = "principal-map"
	a2aSlackPrincipalMapSecretName = "a2a-slack-principal-map" // #nosec G101 -- Secret name, not a credential

	// The Google Chat backend the operator renders under mode: next when
	// spec.integration.googleChat is enabled (a2aChatArmed). Names are the
	// gateway's (a2a/gateway/config.go, FromEnv) and the broker's
	// (credential_proxy.py, build_authenticator and serve); docs/README.md
	// says this file must agree with the gateway's.
	a2aGchatRelayURLEnvVar      = "A2A_GCHAT_RELAY_URL"
	a2aGchatAllowedUsersEnvVar  = "A2A_GCHAT_ALLOWED_USERS"
	a2aGchatAllowAllUsersEnvVar = "A2A_GCHAT_ALLOW_ALL_USERS"
	// The Microsoft Teams backend the operator renders under mode: next when
	// spec.integration.teams is enabled and the gateway is its backend
	// (a2aTeamsArmed). Names are the
	// gateway's (a2a/gateway/config.go, FromEnv); the relay is the broker's
	// Teams queue and passthrough (credential_proxy.py, TeamsRelay), which
	// the Hermes consumer reads as TEAMS_RELAY_URL when Teams stays on Hermes.
	// a2aTeamsBackendEnvVar is the operator's own word on the gateway's
	// Teams backend (a2aTeamsArmed) for a PlatformAgent that names none in
	// spec.integration.teams.backend: "false" on the controller-manager
	// Deployment keeps such an agent's Teams on the Hermes consumer; unset,
	// or any other value, the gateway serves it. The field on the CR wins
	// either way.
	a2aTeamsBackendEnvVar = "A2A_TEAMS_BACKEND"
	// The two values of spec.integration.teams.backend.
	teamsBackendGateway = "gateway"
	teamsBackendHermes  = "hermes"
	// a2aNotifyPlatformTeams is Teams' name in A2A_NOTIFY_PLATFORM and
	// A2A_NOTIFY_CONVERSATIONS, as Hermes spells it (`hermes send --to teams`).
	a2aNotifyPlatformTeams = "teams"

	a2aTeamsRelayURLEnvVar      = "A2A_TEAMS_RELAY_URL"
	a2aTeamsAllowedUsersEnvVar  = "A2A_TEAMS_ALLOWED_USERS"
	a2aTeamsAllowAllUsersEnvVar = "A2A_TEAMS_ALLOW_ALL_USERS"
	a2aTeamsHomeChannelEnvVar   = "A2A_TEAMS_HOME_CHANNEL"
	a2aTeamsTenantIDEnvVar      = "A2A_TEAMS_TENANT_ID"
	a2aTeamsAdaptiveCardsEnvVar = "A2A_TEAMS_ADAPTIVE_CARDS"
	// a2aTeamsAnswerFeedbackEnvVar turns answer feedback off on a gateway
	// that holds the Teams backend: "false" is carried to the gateway under
	// this name (a2a/gateway's envTeamsAnswerFeedback) when
	// spec.integration.teams.answerFeedback is false or the
	// controller-manager Deployment carries the variable as "false", the
	// install-wide switch from before the field; anything else renders
	// nothing.
	a2aTeamsAnswerFeedbackEnvVar = "A2A_TEAMS_ANSWER_FEEDBACK"
	// a2aTeamsMessageMarksEnvVar turns the marks on a person's message off
	// on a gateway that holds the Teams backend: "false" on the
	// controller-manager Deployment is carried to the gateway under the
	// same name (a2a/gateway's envTeamsMessageMarks), and anything else
	// renders nothing, which leaves the marks on. An operator switch: the
	// marks have no field on the CR.
	a2aTeamsMessageMarksEnvVar = "A2A_TEAMS_MESSAGE_MARKS"
	// The gateway's rule for a Teams home conversation id
	// (a2a/gateway/teams.go, teamsIsHomeConversationID): one of the two shapes
	// Teams issues, "19:…" (a channel, group or meeting chat) or "a:…" (a
	// personal chat), with something after the prefix, no whitespace of any
	// script inside, and none of the characters the broker's activity path
	// refuses (a decoded channel link carries "/General?groupId=…"); a Chat
	// space name, a Slack channel id or a URL is none of these.
	a2aTeamsHomeGroupPrefix    = "19:"
	a2aTeamsHomePersonalPrefix = "a:"
	a2aTeamsHomeRefused        = "/?#%\\"
	// A thread's own id carries this; a home must be a channel, group or
	// personal chat, since every message in a thread shares one key.
	a2aTeamsHomeThreadToken = ";messageid="
	a2aTeamsTokenPathEnvVar = "A2A_TEAMS_TOKEN_PATH" // #nosec G101 -- an environment variable name, not a credential
	// The home space the gateway's chat.notify route posts to
	// (a2a/gateway/config.go, notify.go), from googleChat.homeChannel.
	a2aGchatHomeChannelEnvVar = "A2A_GCHAT_HOME_CHANNEL"
	// The agent container's half of the same route: which platform names,
	// comma-separated, the agent-side callers route through `a2a notify` instead of
	// `hermes send` (agents/platform/scripts/chat_notify.py).
	a2aNotifyPlatformEnvVar = "A2A_NOTIFY_PLATFORM"
	a2aNotifyPlatformGchat  = "google_chat"
	a2aNotifyPlatformSlack  = "slack"
	// a2aNotifyPlatformInject is the inject door's (lib.NotifyPlatformInject),
	// named in A2A_NOTIFY_CONVERSATIONS under the eval flag alone.
	a2aNotifyPlatformInject = "inject"
	// The agent reads A2A_NOTIFY_PLATFORM and A2A_NOTIFY_CONVERSATIONS as
	// comma-separated lists of the platform names above.
	a2aNotifyPlatformSeparator = ","
	// The Slack home channel the same route posts to on a Slack-armed
	// gateway, from slack.homeChannel.
	a2aSlackHomeChannelEnvVar = "A2A_SLACK_HOME_CHANNEL"
	// slack.answerFeedback=false, carried to the gateway (a2a/gateway's
	// envSlackAnswerFeedback): no rating buttons, nothing kept.
	a2aSlackAnswerFeedbackEnvVar = "A2A_SLACK_ANSWER_FEEDBACK"
	// googleChat.answerFeedback=false, carried to the gateway (a2a/gateway's
	// envGchatAnswerFeedback): no rating buttons, nothing kept.
	a2aGchatAnswerFeedbackEnvVar = "A2A_GOOGLE_CHAT_ANSWER_FEEDBACK"
	// telemetry.peopleSeen=false, carried to the gateway (a2a/gateway's
	// envPeopleSeen): no per-person key, the people bucket purged at start.
	a2aPeopleSeenEnvVar = "A2A_PEOPLE_SEEN"
	// The shortest Slack channel id a2aSlackHomeChannel takes: the prefix
	// letter and at least two characters after it, as the gateway checks.
	a2aSlackMinChannelIDLen = 3
	// The kanban notifier's half (deploy/docker/patches/kanban_chat_notify.py,
	// and kanban_event_routing.py, which addresses a card to the conversation):
	// the platform whose gateway conversations a card reports back to, and
	// onboarding's first report too (agents/chat/scripts/bootstrap_delivery.py). Its own
	// variable because the route serves conversations with no home channel,
	// while A2A_NOTIFY_PLATFORM sends every proactive post to the home channel
	// and so needs one. The cron relay (agents/platform/scripts/chat_notify.py,
	// routed_platforms) reads it too, as a comma-separated list: the home-post
	// fallback when no armed route has a home channel.
	a2aNotifyConversationsEnvVar = "A2A_NOTIFY_CONVERSATIONS"
	// The prefix of a Chat space resource name.
	a2aGchatSpacePrefix      = "spaces/"
	a2aChatDisplayModeEnvVar = "A2A_CHAT_DISPLAY_MODE"
	// The CR field's own default. The gateway's unset resolves to "debug"
	// so Discord installs render as they always have; the operator is what
	// makes the CR and the env agree, so unset on the CR renders this.
	a2aChatDisplayModeDefault = "default"
	// The relay token: the env naming its path, the directory it is mounted
	// in, the projected file, and the two joined, which is the gateway's
	// defaultGchatTokenPath and is rendered explicitly so a reader of the
	// live Deployment sees it. One hour, like every broker token.
	a2aGchatTokenPathEnvVar = "A2A_GCHAT_TOKEN_PATH"            // #nosec G101 -- Environment variable name, not a credential
	a2aGchatTokenDir        = "/var/run/secrets/a2a-chat-relay" // #nosec G101 -- Mount path, not a credential
	a2aGchatTokenKey        = "token"                           // #nosec G101 -- Projected file name, not a credential
	a2aGchatTokenPath       = a2aGchatTokenDir + "/" + a2aGchatTokenKey
	a2aGchatTokenVolume     = "a2a-chat-relay-token" // #nosec G101 -- Volume name, not a credential
	a2aGchatTokenTTLSeconds = 3600
	// The broker's side of the same backend.
	a2aGoogleChatSubscriptionEnvVar      = "A2A_GOOGLE_CHAT_SUBSCRIPTION_NAME"
	credentialProxyA2AChatAudienceEnvVar = "CREDENTIAL_PROXY_A2A_CHAT_AUDIENCE" // #nosec G101 -- Environment variable name, not a credential
	// credentialProxyA2AChatCallersEnvVar binds the a2a-chat role to the A2A
	// gateway's ServiceAccount in the broker (#6090), rendered beside the
	// audience above and only with it.
	credentialProxyA2AChatCallersEnvVar = "CREDENTIAL_PROXY_A2A_CHAT_CALLERS" // #nosec G101 -- Environment variable name, not a credential
	// The broker admits the a2a-chat role on its Teams routes only while
	// this reads "true": the gateway's teams backend is the queue's consumer.
	credentialProxyTeamsA2ACallerEnvVar = "CREDENTIAL_PROXY_TEAMS_A2A_CALLER" // #nosec G101 -- Environment variable name, not a credential

	// The A2AGateway condition. Older operators published it while a next
	// install's gateway ran nothing for want of a chat backend: withheld
	// (#1660, option 1), or an existing Deployment at zero replicas (#2481),
	// with reason NoChatBackend. This operator never does that -- the gateway
	// starts on the console door alone (a2aConsoleDoorEnvVar) -- so the
	// condition now exists only for the way back: an install upgraded from a
	// darkening operator has a gateway at zero replicas and that condition,
	// the ordinary apply scales it to one, and the condition stays, as
	// WaitingForReplica, until a replica is ready, then clears.
	a2aGatewayConditionType = "A2AGateway"
	// Written by older operators only, and read here only so
	// a2aGatewayConditionStands recognises the legacy condition and carries
	// an upgraded install through the way back.
	a2aGatewayLegacyDarkReason = "NoChatBackend"
	// Its own reason and message on the way back, because the legacy
	// remedy is wrong by then -- the gateway runs whether or not a backend
	// is configured -- and a replica that never comes up (an unpullable
	// image, a bad token) would otherwise leave the CR asking for a backend
	// indefinitely. What is wrong with the replica is the Ready condition's
	// to say, from the pod scan.
	a2aGatewayWakingReason  = "WaitingForReplica"
	a2aGatewayWakingMessage = "the A2A gateway, which an earlier operator ran at zero replicas for want of a chat backend, " +
		"is back at one replica (on the console door alone if no chat backend is configured) with none ready yet; " +
		"the Ready condition says what it is waiting on"

	// The condition that records the bus having been provisioned once: written
	// the first pass that sees the provisioning Job complete, whichever phase
	// that pass ends on, kept through the Job's later lives (the 24h TTL
	// removes a finished Job and create-if-absent runs it again; a digest
	// change runs a new one). It is what lets Ready stop counting the Job after the
	// first completion. Only this code writes it, so a Ready inherited from an
	// operator that never counted the Job cannot seed it: that operator is the
	// one #1701 describes, and its Ready is exactly the claim not to trust.
	busProvisionedConditionType = "BusProvisioned"
	busProvisionedReason        = "ProvisionJobComplete"

	// The provision script's closing block reads the live TASKS stream back
	// and reports what a create-only run could not apply. Its stderr NOTE is
	// for whoever reads the pod log; the same finding also goes out as one
	// line of JSON on the container's termination message, at the kubelet's
	// default path, which reportA2AProvisionFindings reads back off the
	// Job's succeeded pod and records as an Event on the PlatformAgent. That
	// is how the finding outlives the 24h TTL that takes the log. The JSON is
	// an object keyed by finding; an empty object is the script saying it
	// looked and found nothing, which is not the same as no message at all.
	// The script gets the keys from these constants, so the two ends cannot
	// drift.
	a2aProvisionTerminationLogPath       = "/dev/termination-log"
	a2aProvisionReportTasksSubjectCapKey = "tasks_subject_cap"
	a2aProvisionReportLiveKey            = "live"
	a2aProvisionReportWantKey            = "want"
	// The second finding the closing block reports: an existing TOPICS-STATE
	// stream whose subject list predates the topology-skew topic. The report
	// carries only a marker (`missing: 1`); the subject the Event names is
	// this binary's a2aTopologySkewSubject, on the same rule as the TASKS
	// remedy -- a report that could steer the remedy could steer it to any
	// subject.
	a2aProvisionReportTopicsStateSubjectKey = "topics_state_subject"
	// a2aProvisionReportSubmitMaxAgeKey is PROFILE_SUBMITS' live max age, in
	// seconds under a2aProvisionReportLiveKey (0 for none), written when it
	// is longer than this render's a2aProfileSubmitMaxAge: a stream an older
	// operator created, which provisioning never edits (#4948).
	a2aProvisionReportSubmitMaxAgeKey = "submit_max_age"
	// The byte-cap findings (#4476): a stream above this render's cap, under
	// a2aProvisionReportLiveKey (its max_bytes, -1 for none), HeldKey (the
	// bytes it held when read, the re-read when a lower was attempted),
	// WantKey (the render's cap), and SafeKey (1 when it held under half the
	// new cap, so lowering it evicts nothing; 0 otherwise).
	a2aProvisionReportTasksMaxBytesKey         = "tasks_max_bytes"
	a2aProvisionReportTopicsJournalMaxBytesKey = "topics_journal_max_bytes"
	a2aProvisionReportHeldKey                  = "held"
	a2aProvisionReportSafeKey                  = "safe"
	a2aProvisionReportMissingKey               = "missing"
	a2aUpgradeReadinessSubject                 = "a2a.topics.agent.platform.upgrade-readiness"
	a2aTopologySkewSubject                     = "a2a.topics.agent.platform.topology-skew"
	a2aSharedBlueprintSubject                  = "a2a.topics.shared.blueprint"
	a2aSharedProbeSubject                      = "a2a.topics.shared.probe"
	// a2aProvisionContainerName is the Job pod's one container, named because
	// the report reader looks its termination state up by name.
	a2aProvisionContainerName = "provision"
	// a2aProvisionReportAnnotation is stamped on the provision Job once its
	// report has been read, so the Event fires once per Job run and not on
	// every pass that sees the same completed Job; the value says what was
	// done with the report. The Job is the right holder: its TTL removes it
	// and create-if-absent runs the script again under the same name, and
	// that fresh run gets a fresh stamp, so an unfixed gap is reported once
	// per run rather than once per install.
	a2aProvisionReportAnnotation        = "kubeagents.x-k8s.io/a2a-provision-report"
	a2aProvisionReportOutcomeReported   = "reported"
	a2aProvisionReportOutcomeClean      = "clean"
	a2aProvisionReportOutcomeUnreadable = "unreadable"
	// a2aProvisionReportGrace bounds how long a Complete Job whose succeeded
	// pod a read did not find is treated as "not visible yet" rather than
	// "the pod is gone" (a2aProvisionPodVanished). Both reads are live — the
	// Job through a2aReader, the pods through podReader — so the informer lag
	// this grace was first written for no longer applies; what is left is the
	// pod deleted in the gap between the two reads. A minute is far past that
	// and far short of the Job's 24h TTL, which is how long an unbounded wait
	// would re-list and re-log for.
	a2aProvisionReportGrace = time.Minute
	// reasonTasksSubjectCapMissing is the Warning Event's reason when the live
	// TASKS stream carries no per-subject cap; tasksSubjectCapEventMessage is
	// its message: the Job that found it, the live and rendered caps, and the
	// one edit that closes it with what the edit costs. The rendered cap is
	// this binary's a2aTasksMaxMsgsPerSubject, not a number read off the
	// pod: a report that could steer the remedy could steer it to 0, which
	// to nats is no limit at all. Format arguments: Job name, live cap,
	// rendered cap, rendered cap. tasksSubjectCapRenderedDiffers is appended
	// when the pod's report named some other rendered cap, so the difference
	// is said rather than trusted or hidden; format argument: the pod's
	// number.
	reasonTasksSubjectCapMissing = "TasksSubjectCapMissing"
	tasksSubjectCapEventMessage  = "provision Job %s found the TASKS stream with max_msgs_per_subject=%d (no per-subject limit); " +
		"this render creates it at %d and provisioning does not change this limit on an existing stream, so one task's events can still evict another session's history. " +
		"Applying the limit evicts oldest-first on every subject already over it: nats stream edit TASKS --max-msgs-per-subject=%d"
	tasksSubjectCapRenderedDiffers = " (the Job's own script named %d as the rendered cap; the numbers above are this render's)"
	// reasonTopicsStateSubjectMissing is the Warning Event's reason when the
	// live TOPICS-STATE stream, created by an earlier render, does not carry
	// the topology-skew subject; topicsStateSubjectEventMessage is its
	// message. Format arguments: Job name, subject, subject. The current
	// subject list is not quoted from the pod: the operator reads it with
	// `nats stream info TOPICS-STATE` and appends to it, and the Event says so.
	reasonTopicsStateSubjectMissing = "TopicsStateSubjectMissing"
	// The byte-cap finding's Event (#4476): a Warning naming the stream, its
	// live max_bytes, this render's cap and what it held, and the exact edit
	// to apply, which names this binary's cap, never the pod's want, on the
	// same rule as the TASKS per-subject remedy. Provisioning does not edit
	// an existing stream. The safe wording is for a stream holding under half
	// the new cap, where the lower evicts nothing. Format arguments, both
	// forms: Job name, stream, live, this render's cap, held, then the edit's
	// stream and its cap as the nats CLI takes it (a2aNATSCLIBytes).
	reasonStreamCapAboveRender = "A2ABusStreamCapAboveRender"
	streamCapSafeMessage       = "provision Job %s found stream %s at max_bytes %s, above this render's %d bytes; it holds %d bytes, under half the new cap, " +
		"so lowering it evicts nothing. Provisioning does not edit an existing stream; to apply it: nats stream edit %s --max-bytes=%s"
	streamCapUnsafeMessage = "provision Job %s found stream %s at max_bytes %s, above this render's %d bytes; it holds %d bytes, half the new cap or more, " +
		"and a lower that close to what a stream holds can evict. Provisioning does not edit an existing stream; once it holds less: nats stream edit %s --max-bytes=%s"
	topicsStateSubjectEventMessage = "provision Job %s found the TOPICS-STATE stream without subject %s; " +
		"this render creates the stream with it and provisioning does not change an existing stream's subjects, so nothing can publish to that topic " +
		"until an operator appends it to the stream's current subject list (read it with nats stream info TOPICS-STATE): " +
		"nats stream edit TOPICS-STATE --subjects=\"<current subjects>,%s\""
	reasonTopicsStateSubjectsAppended       = "TopicsStateSubjectsAppended"
	topicsStateSubjectsAppendedEventMessage = "provision Job %s found the TOPICS-STATE stream without subject(s) %s; " +
		"the operator appended the missing subject(s) to TOPICS-STATE without changing retention, limits, existing subjects or RePublish"
	topicsStateAppendFailedLogMsg = "could not append the missing TOPICS-STATE subjects; recording the finding Event"
	topicsStateSubjectsJoinSep    = ", "

	// The condition that reports the verifier, and the reason it is a
	// condition rather than a Ready row.
	//
	// The verifier is deliberately not counted toward Ready: it is a
	// request-path workload, and a rollout of it should not flip a serving
	// install to Provisioning. But every executor turns a capability Check
	// that gets no answer into a terminal rejected, so an install whose
	// verifier never comes up refuses every submission -- and with the
	// verifier out of Ready and out of the pod scan, it did that behind a
	// green CR with nothing anywhere in status to read. (The scan could not
	// have caught it either: updateStatusReady returns Ready before it runs,
	// so a fault in a workload nothing else waits on never reached it.)
	//
	// So: not a Ready row, which would change when an install goes ready, but
	// a condition of its own, which changes nothing and still says the thing
	// an operator needs to see. Absent when the verifier is ready or the
	// stack is not rendered, on the EventWatcher pattern the A2AGateway
	// condition above uses.
	a2aVerifierConditionType   = "A2AVerifier"
	a2aVerifierNotReadyReason  = "VerifierNotReady"
	a2aVerifierNotReadyMessage = "the capability verifier has no ready replica; " +
		"submissions are refused terminally while this holds (the CR stays Ready: " +
		"the verifier is on the request path, not the readiness path)"

	// a2aPostureComment travels on every rendered config and script so the
	// posture cannot be mistaken for the product when read on the cluster.
	a2aPostureComment = `# PLAYGROUND POSTURE (stage 1): no audit exporter, no breaker, gateway sweep as
# the only janitor. Each has a decided design in the specs
# (spec-nats-deployment.md); none gates letting people play. The bus itself is
# past that stage: a three-server JetStream cluster with R3 streams by default
# (spec.harness.tuning.busReplicas: 1 runs one server with R1 streams).
#
# Authentication is NOT on that list any more. The auth callout is armed: a
# client presents a projected Kubernetes ServiceAccount token, the callout
# validates it against the cluster with a TokenReview, and answers with the
# permission set the operator mapped that identity to. Session pods go through
# it, and a session's grants are derived from the pod the API server attested
# rather than read from a map, so two sessions on one account cannot reach each
# other.
#
# The users that remain static below are of two kinds, and each says which it
# is where it is defined. Some have nothing to present: a browser, an operator
# at a port-forward, the callout itself, which cannot authenticate through
# itself. The rest have a ServiceAccount and could move tomorrow, but no client
# that sends a token yet - moving the identity before the program that uses it
# would refuse the workload at connect.`

	// The TASKS consumer budget, derived from maxSessions rather than fixed.
	//
	// Every session pod creates a2aSessionConsumersPerSession named consumers on
	// TASKS, so a stream whose max_consumers does not scale with the session cap
	// is a configuration the install cannot honour: above roughly twenty
	// concurrent sessions a legitimate session's consumer create is refused, and
	// it surfaces to the user as a task failure rather than as the capacity error
	// it is. The cap and the stream now come off the same number.
	//
	// The floor is why a default install sees no change. max_consumers was 64
	// before this derived it, and 64 is also what stops the `web` user - which
	// holds $JS.API.CONSUMER.CREATE.TASKS.> and no DELETE, because durability is
	// a request-body field no subject list can see - from growing the file store
	// with an unreapable durable per page load. Deriving downward would quietly
	// tighten that on every existing install for a reason that has nothing to do
	// with web, so the derivation only ever widens: max(64, budget).
	//
	// Widening has a cost and it is the same one, stated plainly: an install that
	// configures 10000 sessions also raises web's ceiling to ~30000. That is the
	// install's own choice of concurrency made explicit. The ceiling still
	// exists, and it still converts to a refused create rather than to silent
	// disk growth.

	// a2aSessionConsumersPerSession mirrors lib.SessionConsumerRoles in the
	// a2a module - origin, in, events - which worker-adapter creates on
	// TASKS per session. The two modules cannot import each other;
	// TestSessionConsumerCountMatchesTheA2AModule reads that slice and
	// fails if this number stops matching it.
	a2aSessionConsumersPerSession = 3

	// The reserve, term by term. a2aTasksReservedConsumers is the part of
	// the budget that is nobody's session pod: what sits on TASKS however
	// many sessions run. Each row is a named constant and the total is a
	// literal; TestReservedConsumersIsTheSumOfItsTerms holds the two
	// together, so the table is the number and the number is the table.
	//
	//	| slots | term                                                              |
	//	| ----: | ----------------------------------------------------------------- |
	//	|     2 | a2aTasksStandingDurables: the gateway's `gateway-relay` and the    |
	//	|       | Hermes bridge's `bridge-<profile>`                                |
	//	|     1 | a2aTasksAuditDurableHeadroom: the audit durable the               |
	//	|       | accountability rail binds                                         |
	//	|     3 | a2aTasksIncarnationOverlap: one session's named consumers a       |
	//	|       | second time, while the gateway retires an incarnation and mints   |
	//	|       | its replacement and the old three have not yet reached their 5s   |
	//	|       | inactive threshold                                                |
	//	|    10 | a2aTasksWebReaders: the web rail's concurrent readers             |
	//	|    16 | a2aTasksReplayConsumers: tasks/get replay ephemerals, derived     |
	//	|       | below                                                             |
	//	|    32 | a2aTasksReservedConsumers                                         |
	//
	// The replay term, and the mechanism it is sized from. lib.TasksGet
	// opens an ordered consumer on TASKS and its cleanup stops the local
	// subscription only; the consumer waits out the inactive threshold
	// TasksGet sets on it, lib.EphemeralConsumerInactiveThreshold (five
	// seconds; it was nats.go's five-minute ordered default until
	// gke-labs#1741). So a replay holds a slot for its own duration plus
	// five seconds, and the slots held at any instant are the replays BEGUN
	// in the last five seconds, not the replays in flight. What bounds that
	// is how many replays each caller can begin in five seconds. The callers
	// on main, with the structure that bounds each:
	//
	// The gateway, one replica. Every path but the sweep and the probe runs
	// under the conversation's session lock (a2a/gateway sessionLocks), so
	// one conversation has at most one of them running at a time:
	//
	//   - healActiveTask, once per inbound turn on a conversation with a
	//     running task, and answerStatusByReplay, once more when that turn is
	//     a status question: two replays back to back, per turn.
	//   - relayTerminal's fallback, once per terminal whose render state a
	//     restart lost, and closeDetachedBeforeDelete, once per retired pod
	//     holding a detached task: each at most once per task.
	//   - probeConversation, once per inject-door read carrying ?probe=1
	//     and once more after a wait that blocked, paced by the caller; it
	//     takes no lock.
	//   - sweepOnce, one per terminal orphan pod per pass, once a minute, in
	//     one goroutine, sequentially.
	//   - buildRehydrationPrimer, one per task in the conversation's history
	//     (capped at the gateway's taskHistoryCap), sequentially, per spawn.
	//
	// The Hermes bridge, one per install. Its durable delivers to one handler
	// at a time -- nats.go v1.53.1 jetstream/pull.go calls Consume's handler
	// from the subscription's own callback -- so these never overlap each
	// other:
	//
	//   - handleMessage, once per submission for a task it is not running,
	//     which is every new task; cancelOrphan, once per cancel for a task
	//     it is not running whose newest event is not already final (a
	//     final one is answered by direct get, no consumer).
	//   - sweepTask and synthesizeTerminal at start, before it consumes, one
	//     to four per in-flight key the prior incarnation left, sequentially.
	//
	// Two kinds of caller fall out of that list. A TRIGGER-PACED caller
	// replays once per external event -- a turn, a terminal, a submission,
	// a cancel, a pod delete, a read -- and its five-second count is the
	// event rate. A LOOP-PACED caller replays back to back with nothing in
	// between, and its five-second count is min(loop length, 5s / replay
	// latency): the rehydration primer, the two start-and-minute sweeps, and
	// the bridge's handler under a burst of submissions. Nothing the operator
	// sets bounds a loop-paced caller; at the 0.1s a replay takes against an
	// embedded server that is ~50 slots per loop, fewer on a slower bus. This
	// term does not size for them, and the cost of that is stated rather
	// than hidden: a replay refused at the cap fails soft on every path but
	// two -- the primer skips the task, the sweeps retry next pass or fail
	// the bridge's start (which restarts it) -- and the two that do not are
	// both in the bridge's handler, which acks when it returns:
	// handleMessage logs "events lookup failed after retries; dropping
	// submission", which loses the task, and cancelOrphan logs "cancel
	// events lookup failed after retries", which drops the cancel and leaves
	// the orphan non-terminal for the retention window. The cancel's retries
	// (six seconds, past the inactive threshold) make a brief refusal a late
	// cancel rather than a lost one; a new submission's lookup opens no
	// consumer and gets one quick retry; a burst wide enough to hold the cap
	// past them is that handler's hazard, and pacing it is a bridge change,
	// not a number here.
	//
	// What this term holds is the trigger-paced callers, each counted at
	// what can be in flight at once from the structure above, times
	// a2aTasksReplayTailFactor for the tail: the next replay from the same
	// source lands while the last one's five seconds are still running, so
	// a source holds two slots, not one. A source that fires more than twice
	// in five seconds is a burst, covered above.
	//
	//	| slots | source                                                            |
	//	| ----: | ----------------------------------------------------------------- |
	//	|     1 | a2aTasksReplayBridgeDispatch: the bridge's serialized handler     |
	//	|     1 | a2aTasksReplayGatewaySweep: the sweep's one goroutine             |
	//	|     4 | a2aTasksReplayAsks: an asker's two replays (a2aTasksReplayAsk)   |
	//	|       | on each conversation whose task is running -- a chat turn's      |
	//	|       | heal and status answer, or an inject-door read's probe before    |
	//	|       | and after its wait -- and in the shape this operator renders     |
	//	|       | the running conversations are the bridge's workers:              |
	//	|       | a2aBridgeDefaultConcurrency of them unless the CR declares a     |
	//	|       | bridge sidecar with its own BRIDGE_CONCURRENCY (below)           |
	//	|     2 | a2aTasksReplayBridgeLookAhead: the pre-spawn look-ahead, at      |
	//	|       | most one lib.TaskInReplay per spawn from each of the bridge's     |
	//	|       | a2aBridgeDefaultConcurrency workers, concurrently                 |
	//	|     8 | in flight                                                         |
	//	|   x 2 | a2aTasksReplayTailFactor                                          |
	//	|    16 | a2aTasksReplayConsumers                                           |
	//
	// The look-ahead row is the bridge's second replay per task:
	// lib.TaskInReplay, at most once per spawn, from each of the bridge's
	// a2aBridgeDefaultConcurrency workers, concurrently -- a trigger-paced
	// source like the others, 2 in flight and 4 after the tail factor. At
	// most, because the worker answers from the in subject's newest message
	// by direct get first and replays only when that message is neither the
	// submission nor a cancel, and the replay that remains is paced by the
	// bridge itself (replaySlots in a2a/hermes-bridge/bridge.go: at most
	// Concurrency fallback replays in hand at once, each slot held until
	// its ephemeral's threshold has run after the replay returned), so the
	// bridge holds the look-ahead to Concurrency live consumers and this
	// row, with the tail factor, is a bound with margin whatever shape a
	// backlog has, not a rate it usually stays under. The
	// row was out of this table while the call was still gke-labs#2010's
	// proposal, because sizing for a caller no render could reach took the
	// provision gate's first refused maxSessions on an existing 64-wide
	// TASKS from 13 down to 11 for nothing, and it came back with the call.
	// TestBridgeLookAheadIsInTheA2AModule reads the bridge's sources and
	// fails on the day the call leaves them, naming the arithmetic that has
	// to move back with it. The row is one slot per worker
	// (a2aTasksReplayLookAhead), so like the asks row it is written twice:
	// a2aTasksReplayBridgeLookAhead at the default in the sum below, and
	// a2aTasksReplayLookAhead per worker inside a2aTasksReplayConsumersFor,
	// the spelling the budget reads for a CR.
	// TestReservedConsumersIsTheSumOfItsTerms holds the two equal at the
	// default.
	//
	// The asks row is the one that rests on the shape of the install rather
	// than on a lock, so the shape is stated. A conversation has one asker:
	// a chat backend's, whose turn runs under the session lock and replays
	// twice back to back, or the inject door's, whose read takes no lock and
	// replays before and after its wait -- one asker, two replays, either
	// way. The operator renders the gateway's A2A_DEFAULT_ADDRESSEE from
	// spec.harness.tuning.defaultRoute (resolveA2ADefaultRoute); where it
	// resolves to "platform" (the default, or a fallback) a plain
	// conversation's task is a bridge run and a session pod is spawned only
	// for a Delegate or a session-routed record; the conversations being
	// asked about while their task runs are therefore the bridge's
	// Concurrency runs. A conversation with a queued bridge task, or with a
	// session pod, can be asked about too; that is a person or a harness at
	// one conversation, once per ask, and the tail factor is the allowance
	// for it. On that route it is not a per-session term, because
	// maxSessions counts pods and a conversation's task is not one; put in
	// the multiplier it would size the reserve by the wrong number.
	//
	// On an install whose defaultRoute is `session` (the RouteSession
	// sentinel in a2a/gateway; gke-labs#2033 is the open design change that
	// plans the default's flip), every conversation's task IS a pod, so the
	// conversations being asked about are the session pods, up to
	// maxSessions of them. There the asks are counted per session,
	// a2aTasksReplaySessionAsks (an asker's a2aTasksReplayAsk with its
	// tail), in the multiplier beside a2aSessionConsumersPerSession
	// (a2aTasksConsumersPerSession). The bridge's asks row stays in the
	// reserve as it is: `platform` is still reachable by handle, so the
	// bridge's workers can still be running conversations, and keeping the
	// row only widens. The provision script's per-session arithmetic (the
	// maxSessions that fits, one session's need) reads the same
	// per-session figure, so the refusal and the budget agree on either
	// route.
	//
	// Two more things the three bridge rows rest on, both settable on the
	// CR. BRIDGE_CONCURRENCY is read. The sidecar is declared in
	// spec.deployment.sidecars, so its env is the CR's, and an install that
	// raises it (docs/designs/eval-next-transport.md commits the eval install
	// to at least its task parallelism) has that many running conversations
	// to be asked about, and that many workers looking ahead: the asks row
	// is a2aTasksReplayAsk per worker, the look-ahead row
	// a2aTasksReplayLookAhead per worker, and
	// a2aBridgeConcurrency reads the worker count off the CR the way the
	// bridge reads it off its environment. The rule, and what it cannot see:
	//
	//   - A sidecar is a bridge declaring its workers when its env sets
	//     BRIDGE_CONCURRENCY. Nothing else identifies the bridge container:
	//     the operator copies sidecars verbatim and names none of them
	//     (a2a/docs/hermes-bridge.md), and the env key is the bridge's own
	//     contract (a2a/cmd/hermes-bridge/main.go), so it is the one thing a
	//     bridge that changed its count must have written. A container that
	//     is not a bridge and sets it is over-counted, which widens.
	//   - The value is read the way envInt and Config.defaults read it once
	//     the kubelet has handed it over: a $(NAME) reference in the literal
	//     is expanded against the entries declared before it in the same
	//     container, in declaration order, as the kubelet expands it before
	//     the process starts (a2aBridgeConcurrencyValue), and then an
	//     integer above zero is the count, up to a2aBridgeConcurrencyMax,
	//     past which it is the cap and the refusal says so; an empty,
	//     non-integer or non-positive value is a2aBridgeDefaultConcurrency,
	//     because that is what the bridge runs with, and so is a literal too
	//     wide for an int, which envInt cannot parse either. A valueFrom
	//     cannot be read at render
	//     time -- the Secret or ConfigMap it names is read in the pod, not
	//     here -- and counts as the default too, as does a reference to
	//     one, stated in a NOTE the provision script prints on every run,
	//     refused or not, and in the refusal's status message, so an
	//     operator who set it that way knows the budget did not see it. No
	//     condition is raised for it: the number is a floor the bridge may
	//     exceed, not a refusal, and the provision script's log is where
	//     the reserve is already explained.
	//   - More than one sidecar setting it is summed, and the sum is capped
	//     at a2aBridgeConcurrencyMax the way one literal is: each bridge
	//     brings its own workers. A bridge that leaves it unset, or takes it
	//     through envFrom, which this render does not read, cannot be told
	//     from a fluent-bit container, so it is not counted -- the script's
	//     NOTE names a sidecar with envFrom and no entry in env, since the
	//     key may be arriving that way (a2aBridgeEnvFromUnread) -- and a CR where no
	//     sidecar sets it gets the default, which is exactly one bridge at
	//     the bridge's own default -- the shape this render assumed before
	//     it read anything. Within one container the last entry of that
	//     name wins, as it does in the pod.
	//
	// And one agent replica: replicas share the bridge's durable and each
	// brings its own workers, so a second replica doubles the dispatch row.
	// spec.deployment.replicas is not read here.
	//
	// Where the floor hides all this, at the bridge's own default of 2
	// workers, where the reserve is 32. On the platform route the budget is
	// maxSessions*3 + the reserve, and a stream is created at max(64,
	// budget), so maxSessions=10 (budget 62) still renders 64. The first
	// maxSessions whose budget clears the floor is 11 (65); it was 13 when
	// the reserve was 28 and 17 when it was 16. Above it the stream is 16
	// wider than it would have been, and so is the web user's
	// unreapable-durable ceiling, which is the trade the block above already
	// states. On the session route a session counts
	// a2aTasksConsumersPerSessionOnSessionRoute (7), so at 32 the floor is
	// cleared from maxSessions=5 (67). A default render runs the operator's
	// rendered bridge at 10 workers, a reserve of 80, which is above the
	// floor from one session on either route: 110 at the default
	// maxSessions on platform, 150 on session.
	//
	// A declared bridge concurrency moves the reserve by
	// a2aTasksReplayTailFactor*(a2aTasksReplayAsk+a2aTasksReplayLookAhead),
	// 6 per worker -- the asks and the look-ahead, each with its tail: 44
	// at 4, 56 at 6, and either clears the floor at the default maxSessions
	// (74, 86). The gate at the end of the provision
	// script compares the budget to the live stream, so an install that
	// provisioned TASKS at 64 and then declared the sidecar is refused the
	// way a raised maxSessions is, with the same two ways out and a third
	// the refusal and the status message offer only then: declare the
	// sidecar with fewer workers, which re-renders the Job the way a
	// maxSessions edit does. A literal above a2aBridgeConcurrencyMax (below)
	// counts as the cap, and both surfaces say so. A bridge the operator
	// renders (platformagent_a2a_bridge.go) is counted from the first render,
	// so its arrival does not take this path; raising the operator's
	// A2A_BRIDGE_CONCURRENCY on a live install still can, as can a sidecar
	// declared after the bus is up.
	a2aTasksStandingDurables     = 2
	a2aTasksAuditDurableHeadroom = 1
	a2aTasksIncarnationOverlap   = a2aSessionConsumersPerSession
	a2aTasksWebReaders           = 10

	// a2aBridgeDefaultConcurrency mirrors defaultConcurrency in
	// a2a/cmd/hermes-bridge/main.go, the number of hermes subprocesses -- and
	// so of running conversations -- one bridge has when BRIDGE_CONCURRENCY
	// is unset or unreadable, and what a2aBridgeConcurrency answers for a
	// declared bridge sidecar that sets no BRIDGE_CONCURRENCY.
	// The two modules cannot import each other;
	// TestBridgeConcurrencyMatchesTheA2AModule reads that constant and fails
	// if this one stops matching it.
	a2aBridgeDefaultConcurrency = 2
	// a2aBridgeDurablePrecreatedEnvVar tells the bridge to bind the intake
	// durable the provision Job created rather than create it (#4173); its
	// grant denies it the create on that name.
	a2aBridgeDurablePrecreatedEnvVar = "BRIDGE_DURABLE_PRECREATED"
	// a2aGatewayRelayPrecreatedEnvVar does the same for the gateway's event
	// relay.
	a2aGatewayRelayPrecreatedEnvVar = "A2A_GATEWAY_RELAY_PRECREATED"
	// a2aBridgeConcurrencyEnvVar is the env key the bridge reads its worker
	// count from (a2a/cmd/hermes-bridge/main.go), and so the key
	// a2aBridgeConcurrency looks for on spec.deployment.sidecars.
	a2aBridgeConcurrencyEnvVar = "BRIDGE_CONCURRENCY"
	// a2aBridgeConcurrencyMax is the most bridge workers the budget sizes for,
	// whatever the CR's literal says. The bridge itself has no ceiling: envInt
	// takes any integer strconv.Atoi returns and Config.defaults rewrites only
	// a count below one, so BRIDGE_CONCURRENCY="9223372036854775807" is what
	// the bridge would be told to run. Multiplied into the asks row, that
	// literal wraps the replay term negative, the reserve falls below the
	// default install's and the gate passes a stream that is short; a merely
	// large one renders a --max-consumers in the billions. The other input to
	// this arithmetic is bounded at the API (spec.harness.tuning.maxSessions,
	// Maximum=10000 in api/v1alpha1/common_types.go, kept there for the same
	// wrap); a sidecar's env is not, because the operator copies sidecars
	// verbatim, so the bound is here. The number is taskQueueCapacity in
	// a2a/hermes-bridge/bridge.go, the queue behind the workers, and the
	// ceiling hack/ci-deploy.sh already puts on the EVAL_TASK_PARALLELISM it
	// writes into this env (1..1024): a bridge with more workers than its
	// queue holds accepted tasks is a typo, not a sizing. At both ceilings
	// the budget is 10000*3 + 20 + 6*1024 = 36164, nowhere near a wrap. A
	// literal past the cap counts as the cap, not as the default -- the
	// default would silently under-budget a large install, the cap sizes it
	// for every worker its queue can feed -- and the sum over sidecars is
	// capped the same way; the provision script's refusal and the status
	// message say when the count was capped.
	// TestBridgeConcurrencyMaxMatchesTheBridgeQueue reads the bridge's
	// constant and fails if this one stops matching it.
	a2aBridgeConcurrencyMax = 1024

	a2aTasksReplayBridgeDispatch = 1
	a2aTasksReplayGatewaySweep   = 1
	// a2aTasksReplayAsk is the replays one ask makes back to back: a chat
	// turn's healActiveTask then answerStatusByReplay, or an inject-door
	// read's probeConversation before and after its wait.
	a2aTasksReplayAsk  = 2
	a2aTasksReplayAsks = a2aTasksReplayAsk * a2aBridgeDefaultConcurrency
	// a2aTasksReplaySessionAsks is the asks term one session pod adds on
	// the session route: its conversation's asker, a2aTasksReplayAsk
	// replays, held a2aTasksReplayTailFactor times like every
	// trigger-paced source in the table (a2aTasksConsumersPerSession).
	a2aTasksReplaySessionAsks = a2aTasksReplayTailFactor * a2aTasksReplayAsk
	// a2aTasksConsumersPerSessionOnSessionRoute is one session's share of
	// TASKS on the session route: the named consumers it creates and the
	// asks on its conversation. The session cap's fit to a live stream
	// always divides by it (a2aSessionsFit, resolveA2ASessionCap), whatever
	// route the install resolved to, so a fallback to platform, which counts
	// fewer per session, cannot feed back into the fit that caused it.
	a2aTasksConsumersPerSessionOnSessionRoute = a2aSessionConsumersPerSession + a2aTasksReplaySessionAsks
	// a2aTasksConsumersPerWarmSession is one unclaimed warm session pod's
	// share of TASKS: its task watcher's origin consumer and nothing else,
	// since no conversation asks after it until it is claimed, and a
	// claimed one is a session counted above.
	a2aTasksConsumersPerWarmSession = 1
	// a2aWarmSessionsEnvVar carries the warm pool's size to the gateway
	// (Config.WarmSessions in a2a/gateway).
	a2aWarmSessionsEnvVar = "A2A_WARM_SESSIONS"
	// a2aSessionsFitUnbounded is a2aSessionsFit's answer for a stream with no
	// consumer limit (max_consumers -1): more sessions than maxSessions'
	// Maximum allows, so the effective cap is maxSessions. The provision
	// script writes the same number for the same stream.
	a2aSessionsFitUnbounded = math.MaxInt32
	// a2aTasksReplayLookAhead is the pre-spawn look-ahead replays one bridge
	// worker holds: lib.TaskInReplay at most once per dequeue, and at most
	// Concurrency of them in hand across the bridge at once, which the bridge
	// paces. a2aTasksReplayBridgeLookAhead is that at the bridge's default,
	// the look-ahead row above; a2aTasksReplayConsumersFor carries it per
	// worker.
	a2aTasksReplayLookAhead       = 1
	a2aTasksReplayBridgeLookAhead = a2aTasksReplayLookAhead * a2aBridgeDefaultConcurrency
	// a2aTasksReplayTailFactor is the slots one trigger-paced source holds:
	// the replay running and the one before it, still inside its five-second
	// inactive threshold.
	a2aTasksReplayTailFactor = 2
	a2aTasksReplayConsumers  = a2aTasksReplayTailFactor *
		(a2aTasksReplayBridgeDispatch + a2aTasksReplayGatewaySweep + a2aTasksReplayAsks +
			a2aTasksReplayBridgeLookAhead)

	a2aTasksReservedConsumers = 32

	// a2aTasksMaxConsumersFloor is what TASKS shipped with. Never render
	// below it.
	a2aTasksMaxConsumersFloor = 64

	// a2aTasksMaxMsgsPerSubject bounds one task's own history so a runaway
	// on one task cannot evict every other session's. The provision
	// script's TASKS block argues the number, what it bounds, and what it
	// deliberately does not.
	a2aTasksMaxMsgsPerSubject = 4096

	// The byte caps of the two largest streams (#4476). NATS reserves every
	// stream's and bucket's max_bytes against max_file_store when the stream
	// is created, so the caps together are the room the store has left;
	// TestProvisionedJetStreamCapsFitTheStore holds their sum under it. TASKS
	// was 20 GiB and TOPICS-JOURNAL 5 GiB, which with the rest reserved
	// 28.875 of the 32 GiB store; at 8 and 1 the reservation was 12.875. The
	// buckets added since, the run-steps pair's 1.25 GiB and user-memory's
	// 64 MiB among them, bring it to 14.618 GiB. 8 GiB
	// on TASKS is not yet from a busy install's measured use; it can be raised
	// once #4477 measures one. An existing stream above its cap keeps it;
	// the provision Job reports it with the edit (a2aProvisionCapLowerBlock).
	a2aTasksMaxBytes         int64 = 8 << 30
	a2aTopicsJournalMaxBytes int64 = 1 << 30

	// reasonA2ACredsSecretUnowned parks the CR Degraded on an
	// a2aCredsSecretUnownedError.
	reasonA2ACredsSecretUnowned = "A2ACredsSecretUnowned" // #nosec G101 -- Condition reason, not a credential
	// a2aCredsSecretUnownedRequeue is how soon a pass parked on it looks
	// again. Deleting a Secret the PlatformAgent does not control raises no
	// event it watches, so the timer is what picks up the remedy.
	a2aCredsSecretUnownedRequeue = 30 * time.Second
	// a2aCredsSecretUnownedMessageFormat is that condition's text: namespace,
	// name.
	a2aCredsSecretUnownedMessageFormat = "refusing to adopt unowned Secret %s/%s as the A2A bus credentials: it is not controlled by this PlatformAgent, " +
		"so its passwords are of unknown origin. The agent workload and its bus are not reconciled until it is gone; " +
		"delete it and the operator creates a fresh one (a controller reference is not a remedy: it would adopt those passwords as they are)"
)

// The nats CLI reads a stream's --max-bytes at 32 bits: the digits must fit,
// bare or before a unit (B, or K, M, G, T with an optional B or iB, each a
// power of 1024). It refuses 8589934592 ("invalid bytes specification") and
// takes 8388608K. That holds from natscli v0.3.0, where stream_command.go
// first calls ParseStringAsBytes(..., 32); v0.2.4 has no bit size. natscli
// v0.1.5 takes both spellings and sends the same max_bytes. a2aNATSCLIBytes
// writes K, M and G only, which both take.
const (
	a2aNATSCLIByteUnits       = "KMG"
	a2aNATSCLIByteUnit  int64 = 1 << 10
)

// a2aGatewayMetricsPort is the A2A gateway's metrics-only listener
// (a2a/gateway/metrics.go), the gateway's copy of credentialProxyMetricsPort:
// its own port, so the managed-Prometheus collector is admitted to a listener
// that serves counters and a readiness line (a2aGatewayReadyzPath) and nothing
// else, and the doors keep their loopback
// listeners. One constant for the container port, the value of
// A2A_METRICS_PORT the gateway binds, and the collector's ingress rule in
// buildA2AGatewayNetworkPolicy; the chart's PodMonitoring scrapes it by
// number, held to this one by tests/test_chart_platform_agent_monitoring.py.
const (
	a2aGatewayMetricsPort     int32 = 9096
	a2aGatewayMetricsPortName       = "a2a-metrics"
	// a2aGatewayContainerName is the gateway container, the one that serves
	// the metrics port; the usage poller names it to find the port.
	a2aGatewayContainerName     = "gateway"
	a2aGatewayMetricsPortEnvVar = "A2A_METRICS_PORT"
	// a2aGatewayReadyzPath is the gateway's readiness path on the same
	// listener (gateway.ReadyzPath): 503 until its event relay has bound,
	// which waits for the provision Job's TASKS stream.
	a2aGatewayReadyzPath = "/readyz"
)

// a2aNATSMetricsPort is the NATS exporter sidecar's listener
// (a2aNATSExporterContainer), where it serves the bus's JetStream stream and
// storage series in Prometheus format. Its own port, so the managed-Prometheus
// collector is admitted to the exporter and not to the server: the exporter
// reads the monitor port over the pod's loopback, and the monitor port's one
// pod-network peer is the operator's own pod (buildA2ANATSNetworkPolicy). One
// constant for the container port, the exporter's
// -port flag, and the collector's ingress rule in buildA2ANATSNetworkPolicy;
// the chart's PodMonitoring scrapes it by number, held to this one by
// tests/test_chart_platform_agent_monitoring.py. 7777 is the exporter's own
// default.
const (
	a2aNATSMetricsPort           int32 = 7777
	a2aNATSMetricsPortName             = "nats-metrics"
	a2aNATSExporterContainerName       = "nats-exporter"
	// a2aNATSExporterMonitorHost is where the exporter reaches the server's
	// monitor listener: the pod's own loopback, which NetworkPolicy does
	// not govern, so the fence needs no rule for it.
	a2aNATSExporterMonitorHost = "127.0.0.1"
	// a2aNATSExporterUID is nobody. The exporter image sets no USER, so
	// without one the container would run as root; it reads nothing from
	// disk and writes nothing, so any non-root UID serves.
	a2aNATSExporterUID int64 = 65534
)

// a2aGatewayProgressDeadlineSeconds is the gateway Deployment's progress
// deadline. With the readiness probe, a gateway waiting for TASKS holds its
// rollout at zero available replicas, and past the deadline the Deployment
// reads ProgressDeadlineExceeded and `kubectl rollout status` returns an error
// however long it was asked to wait. Kubernetes' 600s default is shorter than
// a slow provision Job (a three-server bus forming, the Job's backoff). 1800s
// matches the Hermes gateway's gatewayProgressDeadlineSeconds and clears
// upgrade.sh's 1500s deploy gate. The deadline stops nothing: the gateway
// keeps waiting and binds when TASKS appears, and the CR reads Provisioning
// throughout.
const a2aGatewayProgressDeadlineSeconds int32 = 1800

// a2aGatewayProxyEnvNames is the set of HTTP/HTTPS proxy environment variable
// names forwarded as literals from spec.deployment.env onto the A2A gateway
// container, where spec.proxy sets no proxy, so outbound chat adapters (such
// as Slack Socket Mode and Web API) inherit corporate proxy settings.
var a2aGatewayProxyEnvNames = map[string]bool{
	"HTTP_PROXY":  true,
	"HTTPS_PROXY": true,
	"NO_PROXY":    true,
	"http_proxy":  true,
	"https_proxy": true,
	"no_proxy":    true,
}

// a2aNATSCLIBytes spells a byte count for the nats CLI's --max-bytes, on a
// create line or in an edit an operator is told to run: the bare count where
// it fits 32 bits, else the count in the smallest unit that makes it fit. A
// count no unit divides stays bare, which the CLI refuses;
// TestTheProvisionScriptSpellsByteCapsTheCLITakes holds the script and the
// Event to spellings it takes.
func a2aNATSCLIBytes(n int64) string {
	unit := ""
	for _, next := range a2aNATSCLIByteUnits {
		if n <= math.MaxInt32 || n%a2aNATSCLIByteUnit != 0 {
			break
		}
		n /= a2aNATSCLIByteUnit
		unit = string(next)
	}
	return strconv.FormatInt(n, 10) + unit
}

func a2aNATSImage() string {
	if override := os.Getenv(a2aNATSImageEnvVar); override != "" {
		return override
	}
	return defaultA2ANATSImage
}

func a2aNATSExporterImage() string {
	if override := os.Getenv(a2aNATSExporterImageEnvVar); override != "" {
		return override
	}
	return defaultA2ANATSExporterImage
}

// a2aNATSExporterOmitted reports whether the NATS pod renders without the
// metrics sidecar: when A2A_NATS_IMAGE is overridden and
// A2A_NATS_EXPORTER_IMAGE is not. The chart sets both from its a2aBus.images
// values; a kustomize install that mirrors the bus's images may have set the
// first before the sidecar existed, and the default exporter reference would
// not pull there. The sidecar is a plain container, so a pod
// whose sidecar cannot start never goes Ready and its server leaves the bus;
// metrics never cost a bus server. The reconcile says so in a Warning event
// (a2aNATSExporterOmittedReason).
func a2aNATSExporterOmitted() bool {
	return os.Getenv(a2aNATSImageEnvVar) != "" && os.Getenv(a2aNATSExporterImageEnvVar) == ""
}

// a2aNATSExporterResources adds an ephemeral-storage request and equal limit,
// for the container's own log (the supervisor loop's lines and the
// exporter's), to its CPU and memory, as a2aNATSReloaderResources does. It
// writes nothing else: its root filesystem is read-only and it mounts nothing.
func a2aNATSExporterResources() corev1.ResourceRequirements {
	resources := a2aResources(a2aNATSExporterCPURequest, a2aNATSExporterMemoryRequest, a2aNATSExporterCPULimit, a2aNATSExporterMemoryLimit)
	resources.Requests[corev1.ResourceEphemeralStorage] = resource.MustParse(emptyDirLogsAllowance)
	resources.Limits[corev1.ResourceEphemeralStorage] = resource.MustParse(emptyDirLogsAllowance)
	return resources
}

// a2aNATSContainers is the NATS pod's containers: the server, the config
// reloader (buildA2ANATSReloaderContainer), and the metrics sidecar unless
// a2aNATSExporterOmitted.
func a2aNATSContainers(server corev1.Container) []corev1.Container {
	containers := []corev1.Container{server, buildA2ANATSReloaderContainer()}
	if a2aNATSExporterOmitted() {
		return containers
	}
	return append(containers, a2aNATSExporterContainer())
}

func a2aProvisionImage() string {
	if override := os.Getenv(a2aProvisionImageEnvVar); override != "" {
		return override
	}
	return defaultA2AProvisionImage
}

func a2aGatewayImage() string {
	return a2aReleaseImage(a2aGatewayImageEnvVar, a2aGatewayImageName)
}

func a2aWorkerImage() string {
	return a2aReleaseImage(a2aWorkerImageEnvVar, a2aWorkerImageName)
}

// a2aReleaseImage resolves one of the first-party next-stack images: the env
// override if set; else the image name swapped into OPERATOR_IMAGE when it
// carries a tag (a digest-only operator reference falls through),
// the rung resolveShellSandboxImage uses and for the same reason - the
// gateway, the callout, the worker and the console consume what the operator
// renders (the identity map, the env, the spawn spec, the console's bus
// login), so their version contract is with
// the operator, and OPERATOR_IMAGE is set once per install by whoever
// installed it: the chart sets it, and main.go discovers it from the pod
// spec only when PLATFORM_AGENT_IMAGE is unset too, so a kustomize install
// that sets the agent image and not the operator's skips this rung (the
// sample manifest names both for that reason); else
// the same swap on the agent image the operator resolves for itself
// (defaultPlatformAgentImage: PLATFORM_AGENT_IMAGE, which the chart pins to
// the release or the mirror, else the published default at the fallback
// tag). One workflow builds all of these from one commit, so either tag names
// the matching build of each, and a mirror that carries the operator or the
// agent image carries these under the same prefix. Never a CR's
// spec.deployment.image: a custom agent image is that agent's choice, and the
// bus components are not. The four env vars stay the override for an
// install that pins one apart.
func a2aReleaseImage(envVar, name string) string {
	if override := os.Getenv(envVar); override != "" {
		return override
	}
	if opImg := os.Getenv(operatorImageEnvVar); opImg != "" && imageRefHasTag(opImg) {
		return deriveImageFromOperator(opImg, name)
	}
	return deriveImageFromOperator(defaultPlatformAgentImage(), name)
}

// imageRefHasTag reports whether a reference names a tag: a digest-only
// operator reference cannot name these images' version, so the rung falls
// through to the agent image rather than to :latest.
func imageRefHasTag(ref string) bool {
	last := ref
	if i := strings.LastIndex(last, "/"); i >= 0 {
		last = last[i+1:]
	}
	if i := strings.Index(last, "@"); i >= 0 {
		last = last[:i]
	}
	return strings.Contains(last, ":")
}

// a2aStrictEventsWriter renders "false" for anything but an explicit "true",
// so a typo relaxes rather than tightens - the safe direction here, because
// the tight setting is the one that can refuse legitimate history.
func a2aStrictEventsWriter() string {
	if os.Getenv(a2aStrictEventsWriterEnvVar) == "true" {
		return "true"
	}
	return "false"
}

// a2aCardStop renders "false" for anything but an explicit "true", as
// a2aStrictEventsWriter does: a typo leaves the card stop off, the reply a
// stop has always had.
func a2aCardStop() string {
	if os.Getenv(a2aCardStopEnvVar) == "true" {
		return "true"
	}
	return "false"
}

// a2aDelegationRoundsMax renders the gateway's A2A_DELEGATION_ROUNDS_MAX: the
// operator's own setting when it is the supported value, and that value
// otherwise. Unset, malformed and over the supported value all render 1;
// ValidateA2ADelegationRoundsMax says why at startup.
func a2aDelegationRoundsMax() string {
	return strconv.Itoa(a2aDelegationRoundsSupported)
}

// ValidateA2ADelegationRoundsMax refuses an A2A_DELEGATION_ROUNDS_MAX on the
// operator other than unset or 1, naming the variable and the reason. The
// operator logs it at startup and renders 1 (a2aDelegationRoundsMax), rather
// than stopping every install's reconcile over a setting the gateway would
// clamp anyway.
func ValidateA2ADelegationRoundsMax() error {
	v := strings.TrimSpace(os.Getenv(a2aDelegationRoundsMaxEnvVar))
	if v == "" {
		return nil
	}
	n, err := strconv.Atoi(v)
	if err != nil || n < 1 {
		return fmt.Errorf("%s %q refused: need an integer, and only %d is supported; rendering %d onto the gateway",
			a2aDelegationRoundsMaxEnvVar, v, a2aDelegationRoundsSupported, a2aDelegationRoundsSupported)
	}
	if n > a2aDelegationRoundsSupported {
		return fmt.Errorf("%s %q refused: rounds above %d are not supported yet; rendering %d onto the gateway",
			a2aDelegationRoundsMaxEnvVar, v, a2aDelegationRoundsSupported, a2aDelegationRoundsSupported)
	}
	return nil
}

// renderA2ANATSDebug is the bus's debug line, present only while the
// operator's environment asks for it (a2aNATSDebugEnvVar).
func renderA2ANATSDebug() string {
	if os.Getenv(a2aNATSDebugEnvVar) != "true" {
		return ""
	}
	return `# CI only (A2A_NATS_DEBUG on the operator): raft votes, terms and peer
# updates in the log, for #5708. Debug, never trace.
debug: true
`
}

// a2aInjectBackendEnabled reports whether the operator was deployed with the
// eval flag. Anything but an explicit "true" is off, for the reason
// a2aStrictEventsWriter gives: a typo must relax rather than tighten, and
// here "relaxed" is the shut door.
func a2aInjectBackendEnabled() bool {
	return os.Getenv(a2aInjectBackendEnvVar) == "true"
}

// a2aInjectNotifyGrants is the inject door's chat.notify subject, exactly,
// when the operator was deployed with the eval flag (A2A_INJECT_BACKEND), and
// nothing otherwise: the agent's publish grant and the gateway's subscribe
// grant both append it beside the console's, so the subject is reachable on
// an eval install and on no other. One subject, no wildcard. Here rather
// than in the identities file because tests/conformance resolves an appended
// grant helper out of this file.
func a2aInjectNotifyGrants() []string {
	if !a2aInjectBackendEnabled() {
		return nil
	}
	return []string{
		a2aNotifySubjectInject,
	}
}

// a2aInjectNotifyExportLines is APP's export of the inject door's notify
// subject to TRUSTED, where the gateway reads it, and
// a2aInjectNotifyImportLines is TRUSTED's import of it: the console's pair,
// under the eval flag alone, "" otherwise.
func a2aInjectNotifyExportLines() string {
	var b strings.Builder
	for _, subject := range a2aInjectNotifyGrants() {
		fmt.Fprintf(&b, "      { stream: %q, accounts: [ TRUSTED ] }\n", subject)
	}
	return b.String()
}

func a2aInjectNotifyImportLines() string {
	var b strings.Builder
	for _, subject := range a2aInjectNotifyGrants() {
		fmt.Fprintf(&b, "      { stream: { account: APP, subject: %q } }\n", subject)
	}
	return b.String()
}

// a2aMemoryProjectExportLines is APP's export of the project memory query to
// TRUSTED as a service, and a2aMemoryProjectImportLines is TRUSTED's import
// of it, both under A2A_CURATOR alone (no curator, nobody answers), ""
// otherwise. A service, not a stream: the requester's reply subject is
// minted per request by the server in APP (a2aServiceReplySubjects), so
// nothing in APP holds a grant on a TRUSTED subject. It is APP's only service
// export, which is what keeps every _R_ reply in APP the project query's.
// Inert until a TRUSTED user may publish the subject: the gateway's grant
// renders only when a planner is named too (gatewayAsksProjectMemory).
func a2aMemoryProjectExportLines() string {
	if !a2aCuratorEnabled() {
		return ""
	}
	return fmt.Sprintf("      { service: %q, accounts: [ TRUSTED ] }\n", a2aMemoryProjectSubject)
}

func a2aMemoryProjectImportLines() string {
	if !a2aCuratorEnabled() {
		return ""
	}
	return fmt.Sprintf("      { service: { account: APP, subject: %q } }\n", a2aMemoryProjectSubject)
}

// The triage-watchers principal's cross-account plumbing
// (platformagent_triage_watchers.go), with
// spec.harness.tuning.triage.watcherSubmit on, and "" with it off, so an
// install without it renders nats.conf byte for byte as before. The cap verifier's pair is the precedent, and these follow it
// exactly: a request APP publishes is APP's stream export to TRUSTED,
// imported by TRUSTED, where the gateway subscribes (a2a.cap.verify.*); the
// answer the gateway publishes in TRUSTED is TRUSTED's stream export to
// APP, imported by APP (a2a.cap.reply.>). Streams, not services: the
// submission names its reply subject in the trigger reply namespace and the
// watcher subscribes there before it publishes, so the reply is a plain
// publish in TRUSTED, which a stream export carries back; a service import
// would mint an _R_ reply the gateway would drop (ValidTriggerReplySubject).
// Each subject by name, no wildcard: no other source's submit or answers
// crosses.
//
// triageWatchersAppExportLines is APP's export of the submit subjects to
// TRUSTED, and triageWatchersTrustedImportLines TRUSTED's import of them.
func triageWatchersAppExportLines(agent *agentv1alpha1.PlatformAgent) string {
	if !triageWatcherSubmitEnabled(agent) {
		return ""
	}
	var b strings.Builder
	for _, subject := range triageWatchersSubmitSubjects() {
		fmt.Fprintf(&b, "      { stream: %q, accounts: [ TRUSTED ] }\n", subject)
	}
	return b.String()
}

func triageWatchersTrustedImportLines(agent *agentv1alpha1.PlatformAgent) string {
	if !triageWatcherSubmitEnabled(agent) {
		return ""
	}
	var b strings.Builder
	for _, subject := range triageWatchersSubmitSubjects() {
		fmt.Fprintf(&b, "      { stream: { account: APP, subject: %q } }\n", subject)
	}
	return b.String()
}

// triageWatchersTrustedExportLines is TRUSTED's export of the reply
// namespaces to APP, and triageWatchersAppImportLines APP's import of them.
func triageWatchersTrustedExportLines(agent *agentv1alpha1.PlatformAgent) string {
	if !triageWatcherSubmitEnabled(agent) {
		return ""
	}
	var b strings.Builder
	for _, subject := range triageWatchersReplySubjects() {
		fmt.Fprintf(&b, "      { stream: %q, accounts: [ APP ] }\n", subject)
	}
	return b.String()
}

func triageWatchersAppImportLines(agent *agentv1alpha1.PlatformAgent) string {
	if !triageWatcherSubmitEnabled(agent) {
		return ""
	}
	var b strings.Builder
	for _, subject := range triageWatchersReplySubjects() {
		fmt.Fprintf(&b, "      { stream: { account: TRUSTED, subject: %q } }\n", subject)
	}
	return b.String()
}

// a2aTargetAllowlistEnv renders the CR's Chat, Slack and, where the gateway
// serves Teams, Teams allowlists for the gateway. An absent list, or
// the allow-all spelling allowAllUsers accepts (for Teams, the CRD's explicit
// allowAllUsers switch), renders nothing: the gateway reads no var as "all authenticated users",
// which is what the CR field promises. Any other list renders, even one that
// is blank after trimming: the gateway reads a set-but-empty var as a list
// with no members, so a list of blanks admits nobody, the rule #2207 set for
// the Chat ingress list, rather than widening to everyone.
func a2aTargetAllowlistEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	integ := agent.Spec.Integration
	if integ == nil {
		return nil
	}
	join := func(ids []string, lower bool) string {
		var out []string
		for _, id := range ids {
			if id = strings.TrimSpace(id); id == "" {
				continue
			}
			if lower {
				id = strings.ToLower(id)
			}
			out = append(out, id)
		}
		return strings.Join(out, ",")
	}
	var env []corev1.EnvVar
	if integ.GoogleChat != nil && !allowAllUsers(integ.GoogleChat.AllowedUsers) {
		env = append(env, corev1.EnvVar{Name: a2aTargetAllowedUsersGchatEnvVar, Value: join(integ.GoogleChat.AllowedUsers, true)})
	}
	if integ.Slack != nil && !allowAllUsers(integ.Slack.AllowedUsers) {
		env = append(env, corev1.EnvVar{Name: a2aTargetAllowedUsersSlackEnvVar, Value: join(integ.Slack.AllowedUsers, false)})
	}
	// Teams: the same list the ingress gate reads (lowercased, as the
	// gateway compares it), unless the CR's explicit allow-all switch is on;
	// an empty list with the switch off renders empty and admits nobody.
	if a2aTeamsArmed(agent) && !(integ.Teams.AllowAllUsers != nil && *integ.Teams.AllowAllUsers) {
		env = append(env, corev1.EnvVar{Name: a2aTargetAllowedUsersTeamsEnvVar, Value: join(integ.Teams.AllowedUsers, true)})
	}
	return env
}

// a2aTierMembershipEnv renders spec.tiers.membership for the gateway
// (#3659), and nothing when it's empty, so an install without it renders as
// before. The schema keeps commas, equals signs and spaces out of a user, so
// the list joins as it is. A person listed twice (two cases of one Google
// Chat email, which the schema's keys tell apart and the webhook refuses, but
// a cluster without the webhook admits) keeps the first entry: the gateway
// refuses a repeat at boot, and one bad entry mustn't stop it.
func a2aTierMembershipEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if agent.Spec.Tiers == nil || len(agent.Spec.Tiers.Membership) == 0 {
		return nil
	}
	entries := make([]string, 0, len(agent.Spec.Tiers.Membership))
	seen := map[string]bool{}
	// The gateway has a console login check only when the operator renders
	// one: a setting a2aConsoleIdentityEnv refuses (bad jwks, a port other
	// than 443, a cluster-local host) is no check, so console entries are
	// left out then too.
	consoleEnv, _ := a2aConsoleIdentityEnv(agent)
	consoleLoginChecked := consoleEnv != nil
	for _, m := range agent.Spec.Tiers.Membership {
		key := tierMemberKey(m)
		if seen[key] {
			continue
		}
		seen[key] = true
		// A console person is the login token's subject, which the gateway
		// keys under its login check's issuer (#9346). With no check, no
		// console turn is verified as anyone, so the entry is left out.
		if m.Backend == consoleMemberBackend && (!consoleLoginChecked || !consoleMemberUsable(m.User)) {
			continue
		}
		entries = append(entries, m.Backend+":"+m.User+"="+m.Tier)
	}
	if len(entries) == 0 {
		return nil
	}
	return []corev1.EnvVar{{Name: a2aTierMembershipEnvVar, Value: strings.Join(entries, ",")}}
}

// a2aAgentDoorEnabled reports whether the operator was deployed with the A2A
// door flag, read the same way and failing shut the same way.
func a2aAgentDoorEnabled() bool {
	return os.Getenv(a2aAgentDoorEnvVar) == "true"
}

// a2aGchatNotifyArmed reports whether the gateway arms its chat.notify route
// for this install's Google Chat: Chat consumed by the next stack, and a home
// channel that is either unset (the route then serves conversation requests,
// a kanban card's report back to the conversation it came from) or a Chat
// space name (home posts too). A malformed one leaves the route unarmed
// (a2a/gateway/notify.go, NewGchatNotifier).
func a2aGchatNotifyArmed(agent *agentv1alpha1.PlatformAgent) bool {
	if !a2aChatArmed(agent) {
		return false
	}
	return strings.TrimSpace(agent.Spec.Integration.GoogleChat.HomeChannel) == "" || a2aGchatHomeSpace(agent) != ""
}

// a2aGchatHomeSpace is googleChat.homeChannel trimmed, when it is a Chat space
// name ("spaces/<id>", nothing nested), and "" otherwise: the home channel the
// gateway's chat.notify route posts proactive messages to.
func a2aGchatHomeSpace(agent *agentv1alpha1.PlatformAgent) string {
	if !googleChatEnabled(agent) {
		return ""
	}
	return gchatSpaceName(agent.Spec.Integration.GoogleChat.HomeChannel)
}

// gchatSpaceName is s trimmed when it is a Chat space name ("spaces/<id>",
// nothing nested), and "" otherwise. The same rule reads the CR field and a
// space the gateway learned (platformagent_home_channel_record.go).
func gchatSpaceName(s string) string {
	home := strings.TrimSpace(s)
	id, ok := strings.CutPrefix(home, a2aGchatSpacePrefix)
	if !ok || id == "" || strings.Contains(id, "/") {
		return ""
	}
	return home
}

// a2aSlackNotifyArmed is whether the gateway arms Slack's chat.notify route:
// whenever it holds Slack, unless slack.homeChannel is set but is not a
// channel id, which the gateway refuses at start. With no home channel the
// route serves conversation requests only.
func a2aSlackNotifyArmed(agent *agentv1alpha1.PlatformAgent) bool {
	if !a2aSlackArmed(agent) {
		return false
	}
	return strings.TrimSpace(agent.Spec.Integration.Slack.HomeChannel) == "" || a2aSlackHomeChannel(agent) != ""
}

// a2aNotifyPlatforms is every platform whose chat.notify route the gateway
// arms, Chat first: the platforms a kanban card's report and onboarding's
// first report can go back to (A2A_NOTIFY_CONVERSATIONS).
func a2aNotifyPlatforms(agent *agentv1alpha1.PlatformAgent) []string {
	var platforms []string
	if a2aGchatNotifyArmed(agent) {
		platforms = append(platforms, a2aNotifyPlatformGchat)
	}
	if a2aSlackNotifyArmed(agent) {
		platforms = append(platforms, a2aNotifyPlatformSlack)
	}
	if a2aTeamsNotifyArmed(agent) {
		platforms = append(platforms, a2aNotifyPlatformTeams)
	}
	// The inject door's route (chat.notify.inject), last and only on an eval
	// install: the gateway serves it only with the door armed, and the
	// operator grants it only under the same flag (a2aInjectNotifyGrants).
	// Naming it here is what arms the agent side: the kanban notifier's
	// conversation stand-in and Hermes's inject platform, and the bridge's
	// recording of an inject conversation's route (the bridge inherits this
	// variable). Conversations only: the agent's home-post fallback leaves
	// it out (chat_notify.CONVERSATION_ONLY_PLATFORMS).
	if a2aInjectBackendEnabled() {
		platforms = append(platforms, a2aNotifyPlatformInject)
	}
	return platforms
}

// a2aNotifyHomePlatforms is every armed platform whose home channel the CR
// sets, Chat first (A2A_NOTIFY_PLATFORM), and empty when none is. It reads
// CR fields only, so a learned channel rolls no pod: the agent adds Slack or
// Chat from its projected file, and sends home posts to every armed route when no
// platform has a home (agents/platform/scripts/chat_notify.py,
// routed_platforms).
func a2aNotifyHomePlatforms(agent *agentv1alpha1.PlatformAgent) []string {
	var platforms []string
	if a2aGchatHasHome(agent) {
		platforms = append(platforms, a2aNotifyPlatformGchat)
	}
	if a2aSlackNotifyArmed(agent) && a2aSlackHomeChannel(agent) != "" {
		platforms = append(platforms, a2aNotifyPlatformSlack)
	}
	if a2aTeamsHasHome(agent) {
		platforms = append(platforms, a2aNotifyPlatformTeams)
	}
	return platforms
}

// a2aGchatHasHome is whether Chat's chat.notify route is armed with a home
// channel to post to.
func a2aGchatHasHome(agent *agentv1alpha1.PlatformAgent) bool {
	return a2aGchatNotifyArmed(agent) && a2aGchatHomeSpace(agent) != ""
}

// a2aGchatHasEffectiveHome is a2aSlackHasHome for Chat: armed with a home
// space from the CR or the admitted record. Only the status reads it.
func a2aGchatHasEffectiveHome(agent *agentv1alpha1.PlatformAgent, rec homeChannelRecord) bool {
	return a2aGchatNotifyArmed(agent) && a2aGchatHomeEffective(agent, rec) != ""
}

// a2aSlackHasHome is whether Slack's chat.notify route is armed with a home
// channel to post to, from the CR or the admitted record. Only the status
// reads it; the pod template never reads the record (a2aNotifyHomePlatforms).
func a2aSlackHasHome(agent *agentv1alpha1.PlatformAgent, rec homeChannelRecord) bool {
	return a2aSlackNotifyArmed(agent) && a2aSlackHomeEffective(agent, rec) != ""
}

// a2aTeamsNotifyArmed is whether the gateway arms Teams' chat.notify route:
// whenever it holds Teams, unless teams.homeChannel is set but is not a
// conversation id, which the gateway refuses at start (NewTeamsNotifier),
// dropping the whole route. The agent is then not told to report to it.
func a2aTeamsNotifyArmed(agent *agentv1alpha1.PlatformAgent) bool {
	if !a2aTeamsArmed(agent) {
		return false
	}
	return strings.TrimSpace(agent.Spec.Integration.Teams.HomeChannel) == "" || a2aTeamsHomeConversation(agent) != ""
}

// a2aTeamsHomeConversation is teams.homeChannel trimmed, when it is a Teams
// conversation id by the gateway's rule (one token, no whitespace inside, in
// one of the two shapes Teams issues), and "" otherwise.
func a2aTeamsHomeConversation(agent *agentv1alpha1.PlatformAgent) string {
	if agent.Spec.Integration == nil || agent.Spec.Integration.Teams == nil {
		return ""
	}
	return teamsConversationID(agent.Spec.Integration.Teams.HomeChannel)
}

// teamsConversationID is s trimmed when it is a Teams conversation id by the
// gateway's rule for a home channel (one token, no whitespace inside, in one
// of the two shapes Teams issues, no thread suffix), and "" otherwise. The
// same rule reads teams.homeChannel and a schedule's Teams destination.
func teamsConversationID(s string) string {
	home := strings.TrimSpace(s)
	if home == "" || strings.ContainsAny(home, a2aTeamsHomeRefused) || strings.Contains(strings.ToLower(home), a2aTeamsHomeThreadToken) || strings.IndexFunc(home, unicode.IsSpace) >= 0 {
		return ""
	}
	for _, prefix := range []string{a2aTeamsHomeGroupPrefix, a2aTeamsHomePersonalPrefix} {
		if body, ok := strings.CutPrefix(home, prefix); ok && body != "" {
			return home
		}
	}
	return ""
}

// a2aTeamsHasHome is whether Teams' chat.notify route is armed with a home
// conversation to post to.
func a2aTeamsHasHome(agent *agentv1alpha1.PlatformAgent) bool {
	return a2aTeamsNotifyArmed(agent) && a2aTeamsHomeConversation(agent) != ""
}

// a2aSlackHomeChannel is slack.homeChannel trimmed, when it is a public
// ("C...") or private ("G...") channel id, and "" otherwise: the same test
// the gateway arms its Slack chat.notify route on (a2a/gateway/notify.go,
// NewSlackNotifier), so the agent is told to route proactive posts there
// exactly when something will answer them.
func a2aSlackHomeChannel(agent *agentv1alpha1.PlatformAgent) string {
	if !slackEnabled(agent) {
		return ""
	}
	return slackChannelID(agent.Spec.Integration.Slack.HomeChannel)
}

// slackChannelID is s trimmed when it is a public ("C...") or private
// ("G...") Slack channel id, and "" otherwise. The same rule reads the CR
// field, and a gateway that learns a channel will read it too
// (platformagent_home_channel_record.go).
func slackChannelID(s string) string {
	home := strings.TrimSpace(s)
	if len(home) < a2aSlackMinChannelIDLen || (home[0] != 'C' && home[0] != 'G') {
		return ""
	}
	for _, r := range home[1:] {
		if (r < 'A' || r > 'Z') && (r < '0' || r > '9') {
			return ""
		}
	}
	return home
}

// a2aChatArmed reports whether this install's Google Chat is consumed by the
// A2A stack: spec.integration.googleChat is enabled. That is the whole of
// the arming condition, on purpose (spec-chatops-gateway.md): Chat goes to
// the A2A gateway and the legacy Hermes consumer is not rendered, on the one
// subscription the install already has; a topic fans out to every
// subscription, and two consumers on one subscription split its deliveries,
// so exactly one consumer holds it, and this predicate is the one place that
// would be decided.
func a2aChatArmed(agent *agentv1alpha1.PlatformAgent) bool {
	return googleChatEnabled(agent)
}

// a2aSlackArmed reports whether this install's Slack is consumed by the A2A
// stack: the gateway's Slack backend, on the token pair the CR's
// spec.integration.slack refs name. It is a2aChatArmed's rule for the same
// reason: a Slack app's events are spread across every Socket Mode
// connection it has open, so two consumers on one app split its messages.
// The gateway is the one consumer: it runs every armed chat backend in one
// process (a2a/gateway/config.go, FromEnv), so with both enabled the one
// gateway pod carries Slack beside Chat, and nothing renders the Hermes
// slack platform or a broker Slack relay (the Hermes Slack path went with
// spec.mode today).
//
// The CR alone decides, by decision (2026-10-06): the token Secret is not
// read, so a multi-workspace bot token (the broker's comma-separated list,
// which the gateway cannot use) is armed anyway. The gateway serves one
// Slack workspace; the installer refuses the apply when it can see such a
// token, and the spec's Slack section and the Slack app page say so.
func a2aSlackArmed(agent *agentv1alpha1.PlatformAgent) bool {
	return slackEnabled(agent)
}

// teamsEnabled is the enabled test for Teams, in one place.
func teamsEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	if agent == nil || agent.Spec.Integration == nil {
		return false
	}
	teams := agent.Spec.Integration.Teams
	return teams != nil && teams.Enabled != nil && *teams.Enabled
}

// a2aTeamsArmed reports whether this install's Teams is consumed by the A2A
// stack: the gateway's teams backend, on the broker's Teams relay. The CR
// decides when it names a backend (spec.integration.teams.backend); a CR
// that names none gets the gateway, unless the operator runs with
// A2A_TEAMS_BACKEND=false, which keeps it on the Hermes consumer. One
// consumer per install either way: the broker's queue is one, and two
// pullers would split its activities, so the Hermes env (TEAMS_RELAY_URL)
// renders only while this is false (teamsOnHermes).
func a2aTeamsArmed(agent *agentv1alpha1.PlatformAgent) bool {
	if !teamsEnabled(agent) {
		return false
	}
	switch agent.Spec.Integration.Teams.Backend {
	case teamsBackendGateway:
		return true
	case teamsBackendHermes:
		return false
	}
	return os.Getenv(a2aTeamsBackendEnvVar) != strconv.FormatBool(false)
}

// teamsAnswerFeedbackOff reports whether answer feedback is turned off for
// the gateway's Teams backend: by the CR's answerFeedback, or by the
// operator's install-wide switch from before the field.
func teamsAnswerFeedbackOff(teams *agentv1alpha1.TeamsSpec) bool {
	if teams != nil && teams.AnswerFeedback != nil && !*teams.AnswerFeedback {
		return true
	}
	return os.Getenv(a2aTeamsAnswerFeedbackEnvVar) == strconv.FormatBool(false)
}

// teamsOnHermes reports a Teams integration served by the Hermes consumer:
// enabled, and not armed on the A2A gateway.
func teamsOnHermes(agent *agentv1alpha1.PlatformAgent) bool {
	return teamsEnabled(agent) && !a2aTeamsArmed(agent)
}

// peopleReadingEnabled reports whether the usage poller reads the A2A
// gateway's people reading for the install: only while no chat platform it
// enables is served through Hermes, since the gateway counts only the
// people who write through it, and a count beside a Hermes-served platform
// would say nobody wrote while that platform's users were writing. Google
// Chat and Slack are always on the A2A gateway, so only a Teams on Hermes
// counts.
func peopleReadingEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	return !teamsOnHermes(agent)
}

// a2aChatRelayToken is the projected ServiceAccount token the gateway
// presents to the broker's chat relays (the a2a-chat audience), mounted for
// the Google Chat backend, the Teams backend, or both: one volume, one path.
func a2aChatRelayToken() ([]corev1.VolumeMount, []corev1.Volume) {
	mounts := []corev1.VolumeMount{{Name: a2aGchatTokenVolume, MountPath: a2aGchatTokenDir, ReadOnly: true}}
	volumes := []corev1.Volume{{
		Name: a2aGchatTokenVolume,
		VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{
			DefaultMode: ptr.To(int32(0400)),
			Sources: []corev1.VolumeProjection{{ServiceAccountToken: &corev1.ServiceAccountTokenProjection{
				Audience:          credentialProxyA2AChatAudience,
				ExpirationSeconds: ptr.To(int64(a2aGchatTokenTTLSeconds)),
				Path:              a2aGchatTokenKey,
			}}},
		}},
	}}
	return mounts, volumes
}

// slackEnabled is the enabled test the Slack render sites make, in one place.
// The status interfaces list still spells it inline, as it does Chat's.
func slackEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	if agent == nil || agent.Spec.Integration == nil {
		return false
	}
	slack := agent.Spec.Integration.Slack
	return slack != nil && slack.Enabled != nil && *slack.Enabled
}

// googleChatEnabled is the enabled test the Chat render sites make, in one
// place; the status interfaces list (resolveActiveInterfaces in
// manifest_helpers.go) still spells it inline, since it is about the install
// having Chat at all rather than about which consumer renders.
func googleChatEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	if agent == nil || agent.Spec.Integration == nil {
		return false
	}
	gchat := agent.Spec.Integration.GoogleChat
	return gchat != nil && gchat.Enabled != nil && *gchat.Enabled
}

// a2aAllowlist reads a CR allowed-users list (Chat's or Slack's) the way the
// gateway's FromEnv reads the env it becomes, with the gateway's own grammar: the
// entries joined on commas and split again, each piece trimmed, the empty
// ones dropped - so the list the gateway sees is the one it would have
// parsed, and an entry carrying a comma is the two entries it would read.
// The allow-all decision is NOT made on the result: it is the legacy rule on
// the raw list (allowAllUsers), so a degenerate list restricts to nobody in
// both modes instead of widening to everyone in one of them.
func a2aAllowlist(users []string) []string {
	var out []string
	for _, u := range strings.Split(strings.Join(users, ","), ",") {
		if u = strings.TrimSpace(u); u != "" {
			out = append(out, u)
		}
	}
	return out
}

// a2aChatDisplayMode maps the CR's googleChat.mode onto A2A_CHAT_DISPLAY_MODE:
// the field's value when set, its own default when not. Not the gateway's
// default, which is debug; see a2aChatDisplayModeDefault.
func a2aChatDisplayMode(mode string) string {
	if mode == "" {
		return a2aChatDisplayModeDefault
	}
	return strings.ToLower(mode)
}

// a2aSessionClusterViewEnabled reports whether this install's session pods
// get the temporary cluster view (#6538, #6987). Since 2026-11-20 the view is
// on by default for the session route: with the operator's
// A2A_SESSION_CLUSTER_VIEW unset (or empty), it is on exactly when the resolved route is
// session (resolveA2ADefaultRoute, so its fallbacks to platform turn it off
// too). The flag overrides it until the view is replaced by the profile path
// (#6483): "true" turns it on whatever the route, as before, and "false"
// turns it off on the session route too. Any other value is off, so a typo
// never widens the fence.
func a2aSessionClusterViewEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	switch os.Getenv(a2aSessionClusterViewEnvVar) {
	case "true":
		return true
	case "":
		return resolveA2ADefaultRoute(agent) == agentv1alpha1.DefaultRouteSession
	default:
		return false
	}
}

// a2aCapabilityRequired renders "false" only for an explicit "false", so a
// typo arms rather than disarms — the safe direction here, and the opposite of
// a2aStrictEventsWriter's, because here the tight setting is the intended one
// and the loose setting is the temporary concession. The two binaries that
// read the rendered value spell the same test (`== "false"`).
func a2aCapabilityRequired() string {
	if os.Getenv(a2aCapabilityRequiredEnvVar) == "false" {
		return "false"
	}
	return "true"
}

// a2aNATSName and a2aCredsSecretName are spelled in the API package, because
// the validating webhook recognises the credentials Secret by name and must
// agree with the render on what that name is.
func a2aNATSName(agent *agentv1alpha1.PlatformAgent) string {
	return agentv1alpha1.A2ANATSName(agent.Name)
}
func a2aGatewayName(agent *agentv1alpha1.PlatformAgent) string { return agent.Name + "-a2a-gateway" }
func a2aCalloutName(agent *agentv1alpha1.PlatformAgent) string {
	return agentv1alpha1.A2ACalloutName(agent.Name)
}

// a2aNATSConfigSecretName is the Secret holding the rendered nats.conf.
func a2aNATSConfigSecretName(agent *agentv1alpha1.PlatformAgent) string {
	return agentv1alpha1.A2ANATSConfigSecretName(agent.Name)
}

// a2aInjectName is the Service, ConfigMap, Secret and NetworkPolicy the
// inject door renders. One name for all four: they exist together, go
// together, and naming them apart would only make the teardown list harder to
// read.
func a2aInjectName(agent *agentv1alpha1.PlatformAgent) string {
	return agentv1alpha1.A2AInjectName(agent.Name)
}

// a2aDoorName is the same four for the A2A door. Its own name, not the inject
// door's, so each door's objects come and go with its own flag.
func a2aDoorName(agent *agentv1alpha1.PlatformAgent) string {
	return agentv1alpha1.A2ADoorName(agent.Name)
}

// a2aGatewayNetpolName is the gateway's own fence, the one no door flag
// decides: it comes and goes with the gateway Deployment
// (buildA2AGatewayFencePolicy).
func a2aGatewayNetpolName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-gateway-netpol"
}

// a2aVerifierName is the capability verifier's Deployment, ServiceAccount and
// pod-selector name, all one string like the callout's. The verifier is the
// only principal on the bus that may read the `cap` bucket, so the name is
// also what the identity map keys its grants on (verifierIdentity) — a rename
// that reaches one and not the other leaves a Deployment whose connections are
// refused, which is the loud direction.
func a2aVerifierName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-verifier"
}

func a2aVerifierNetpolName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-verifier-netpol"
}

// a2aCredsSecretName is the Secret holding the static users' passwords.
func a2aCredsSecretName(agent *agentv1alpha1.PlatformAgent) string {
	return agentv1alpha1.A2ACredsSecretName(agent.Name)
}

// a2aNATSAddress is the bus's in-cluster host:port. a2aNATSClientURL is the
// same thing as a client URL; both exist because the nats CLI takes the first
// and the Go client takes the second. The URL is tls://: the bus requires TLS
// of every client, and the host is the Service name its certificate carries.
func a2aNATSAddress(agent *agentv1alpha1.PlatformAgent) string {
	return fmt.Sprintf("%s.%s.svc:%d", a2aNATSName(agent), agent.Namespace, a2aNATSClientPort)
}

func a2aNATSClientURL(agent *agentv1alpha1.PlatformAgent) string {
	return a2aNATSTLSScheme + a2aNATSAddress(agent)
}

// The provision Job's pods run as their own ServiceAccount so the auth callout
// has an identity to resolve them by. It holds no RBAC — the token exists to
// authenticate to NATS, not to talk to the API server.
func a2aProvisionServiceAccountName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-provision"
}

// Spawned session pods run as their own ServiceAccount so the callout has an
// identity to resolve them by, and so the projected token they carry is bound
// to their own pod. It holds no RBAC at all, and that is the security property:
// the token's whole purpose is to be presented to NATS, and a session pod that
// could reach the API server with it would have gained something no session
// needs. One ServiceAccount is shared by every session — the pod claim is what
// separates them, not the account. See sessionIdentity.
func a2aSessionServiceAccountName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-session"
}

// a2aLabels returns the common labels with part-of overridden to a2a-next and
// the component named. withCommonLabels leaves pre-set keys alone, so these
// survive applyManaged.
func a2aLabels(agent *agentv1alpha1.PlatformAgent, component string) map[string]string {
	labels := commonLabels(agent)
	labels[labelPartOf] = a2aPartOf
	labels[a2aComponentLabel] = component
	return labels
}

// randomA2APassword returns a 32-hex-char credential. Playground: the value
// only ever lives in the two Secrets this file renders and is never a
// substitute for the auth callout.
func randomA2APassword() (string, error) {
	buf := make([]byte, 16)
	if _, err := rand.Read(buf); err != nil {
		return "", fmt.Errorf("generating NATS credential: %w", err)
	}
	return hex.EncodeToString(buf), nil
}

// a2aCredsKeys is every key the creds Secret must carry; an absent or empty
// key would render `password: ""` into nats.conf — a user anyone can log in
// as — so ensureA2ACredsSecret repairs the shape rather than trusting it.
// The gateway, agent and provision principals are absent on purpose: under the
// auth callout they hold no shared secret at all, which is the point. The
// gateway and seed keys survive so an install that predates the callout keeps a
// valid Secret shape through the upgrade, and so the hand-applied seed tooling
// still has a credential.
var a2aCredsKeys = []string{
	a2aGatewayPasswordKey, a2aBridgePasswordKey, a2aSeedPasswordKey,
	a2aWebPasswordKey, a2aConsolePasswordKey, a2aConsoleMCPPasswordKey, a2aSysPasswordKey, a2aCalloutPasswordKey,
	a2aBridgeActivityKey,
}

// a2aActivityHookEvents are the hook events the door reads: the tool calls
// for the activity trace, and each model request for the plan steps it
// stands for.
var a2aActivityHookEvents = []string{"pre_tool_call", "post_tool_call", "post_api_request"}

// a2aWildcardListenHosts are the listen hosts that bind every interface, the
// hook's loopback address included: the empty host (":8651") and the IPv4
// and IPv6 unspecified addresses.
var a2aWildcardListenHosts = map[string]bool{"": true, "0.0.0.0": true, "::": true}

// a2aProvisionedStreams is every JetStream stream the provision Job creates, and
// the exact set seed's $JS.API grant is scoped to. KV buckets are streams named
// KV_<bucket>, so they belong in the same list.
//
// The seed grant in nats.conf renders from this slice. The provision script
// does not: each stream's create line carries its own subjects, retention and
// caps, so the script names the streams itself, in a2aProvisionScript. The two
// are a pair — a grant that does not name a stream makes that create time out
// on a refused API request, and a script that creates a stream the grant does
// not name is the same bug from the other side — and what holds them together
// is TestSeedGrantsAndProvisionScriptNameTheSameStreams, which reads the
// script's `stream add` / `kv add` lines and checks both directions against
// this list. Add a stream to one side and that test says so.
//
// Since the callout armed, the rendered Job authenticates as `provision` rather
// than as seed, and provisionIdentity enumerates the same objects for itself
// rather than from this slice. So the refusal the pair describes is provision's
// to hit now; seed keeps the scoped grant because the hand-applied seed tooling
// still connects with it. The same test holds that third spelling to this list.
var a2aProvisionedStreams = []string{
	"TASKS", "DIRECTORY", "TOPICS-STATE", "TOPICS-JOURNAL",
	"KV_runtime-state", "KV_session-state", "KV_cap", "KV_feedback", "KV_people",
	"KV_PROFILE_LEASES", "PROFILE_SUBMITS", "DISPATCH_STOPS", "KV_SCHEDULED_REPORTS",
	"KV_SCHEDULE_THREADS", "KV_NOTIFY_THREADS", "KV_SCHEDULE_PROPOSALS",
	"KV_EVENT_REPORTS", "KV_SCHEDULED_RUN_STEPS", "KV_EVENT_RUN_STEPS",
	"KV_user-memory",
}

// a2aSeedJetStreamGrants is seed's publish allow-list for the JetStream API,
// replacing the `$JS.API.>` wildcard this user shipped with.
//
// seed was the identity the provision Job ran under, and it is still the one the
// hand-applied seed tooling connects with — the rendered Job has moved to the
// callout-authenticated `provision` principal — so this is defence in depth
// rather than a boundary. It is worth having anyway, because the seed password
// lives in the creds Secret for the life of the CR, so the blast radius of a
// leak is not bounded by anything else.
//
// What the wildcard granted that provisioning never uses, and this list now
// refuses: STREAM.RESTORE (arbitrary messages with arbitrary stored subjects),
// STREAM.MSG.DELETE and PURGE (selective editing of the audit substrate),
// CONSUMER.CREATE (deliver-subject redirection, the server-originated write onto
// a subject nobody granted), and STREAM.DELETE.
//
// UPDATE is absent deliberately, and it is the interesting one. The script
// guards every create with an info check (`stream info X || stream add X`), so
// it never updates an existing stream — which means seed cannot set RePublish on
// one either. RePublish is a stream-config field settable at CREATE and UPDATE,
// and CREATE on an existing stream either returns that stream unchanged (when
// the config it carries is identical) or fails with JSStreamNameExistErr (when
// it differs). A RePublish edit is a differing config, so it takes the second
// branch. The one write route that survives a name-scoped allow-list in general
// is therefore closed here by the script's own idempotence. If a
// future script ever needs UPDATE, that reopens RePublish and the grant should
// say so out loud rather than quietly gaining a verb.
func a2aSeedJetStreamGrants() []string {
	// Account-level JetStream discovery. `stream add` asks for it
	// (IsStreamMaxBytesRequired -> JetStreamAccountInfo) and so does the
	// legacy CreateKeyValue path, which is what `kv add` runs.
	//
	// STREAM.NAMES is the one that is easy to miss and expensive to omit.
	// natscli's selectStream falls through to mgr.StreamNames(nil) when
	// LoadStream fails, which is exactly the first-run case the CREATE grants
	// exist for: every `stream info X || stream add X` guard on a fresh store
	// asks for it. A refused request is not an error the client sees -- nats.go
	// only records it and fires the async callback -- so the CLI waits out its
	// 5s timeout instead. Four streams, four timeouts, and four Publish
	// Violations in the same log the install is verified from. It is a
	// read-only listing of names the seed already knows, so granting it costs
	// nothing the CREATE and INFO grants above do not already concede.
	grants := []string{"$JS.API.INFO", "$JS.API.STREAM.NAMES"}
	for _, s := range a2aProvisionedStreams {
		grants = append(grants,
			`$JS.API.STREAM.CREATE.`+s,
			`$JS.API.STREAM.INFO.`+s,
		)
	}
	return grants
}

// a2aBridgeJetStreamGrants is the bridge's publish allow-list for the
// JetStream API. It is the task-plane half of the list `worker` held: that
// user's `$JS.API.>` wildcard was enumerated by gke-labs/kube-agents#1316, and
// A5 split the enumeration between the two workloads that were sharing it (the
// topic-stream half is a2aAgentJetStreamGrants below).
//
// The wildcard covered STREAM.PURGE, STREAM.UPDATE, STREAM.DELETE and
// STREAM.MSG.DELETE on every stream, DIRECTORY included. One PURGE empties the
// directory for every profile and nothing repopulates it; DELETE leaves only a
// re-run of the provision Job to bring the stream back.
//
// The list is what the bridge emits, read out of nats.go and then measured
// against a real server running this render
// (TestBridgeJetStreamGrantOnARealServer). Per stream:
//
//   - TASKS: STREAM.INFO (js.Stream in lib.TasksGet, lib.TaskInReplay,
//     lib.LastEnvelope and the sweep), CONSUMER.CREATE (the replay's ordered
//     consumer; nats.go puts the filter subject in the API subject, so the
//     grant ends in `>`), CONSUMER.INFO on its own intake durable (the bind:
//     the provision Job creates that durable, #4173),
//     CONSUMER.MSG.NEXT (every pull), and DIRECT.GET (GetLastMsgForSubject:
//     the replay horizon, the sweep's CAS baseline, the worker's look-ahead
//     reading the in subject's newest message, and the orphan cancel reading
//     the newest event). Acks are $JS.ACK.TASKS.>, granted beside this list.
//   - KV_runtime-state, the in-flight registry: STREAM.INFO
//     (js.KeyValue binds a bucket by reading its stream), and CONSUMER.CREATE
//     with CONSUMER.DELETE (kv.Keys is a push ordered consumer that nats.go
//     creates and then deletes on Unsubscribe, and the sweep runs it at every
//     bridge start). Put and Delete are publishes on $KV.runtime-state.>,
//     granted beside this list. No DIRECT.GET: nothing on the path calls
//     kv.Get -- the bridge puts, deletes and lists, and the worker adapter
//     touches no bucket at all -- and when a caller appears the grant is
//     DIRECT.GET.KV_runtime-state.>, with the server test as the place its
//     absence shows.
//
// Reads go through DIRECT.GET and not STREAM.MSG.GET because every stream the
// provision script creates has allow_direct set: the script says
// --allow-direct on each `stream add` (natscli's default too, stated so the
// grant does not rest on one), a KV bucket always has it, and the live store
// shows it on all seven. nats.go picks the route from the stream's own config,
// so the fallback is never emitted and is not granted.
//
// What the wildcard granted that nothing on the bridge path uses, and this
// list now refuses: every verb on DIRECTORY (no STREAM.INFO, no consumer, no
// DIRECT.GET -- the gateway keeps subscribe on the cards, which is the read
// discovery needs), every verb on KV_session-state and KV_cap, PURGE / UPDATE /
// DELETE / MSG.DELETE / RESTORE / SNAPSHOT on every stream, STREAM.CREATE,
// enumeration (STREAM.NAMES, STREAM.LIST, CONSUMER.NAMES, CONSUMER.LIST),
// account INFO (jetstream.New never asks for it), and CONSUMER.INFO beyond its
// intake's bind (nothing else on the path binds to a consumer by name, and on nats.go v1.53.1
// no consumer re-verifies itself with it after a reconnect either --
// TestBridgeConsumersSurviveABusRestart holds that across a server restart).
//
// CONSUMER.DELETE on TASKS is withheld, and it is the one subject nats.go
// does emit here without a grant. The only emitter is the ordered consumer's
// reset path, which fires DeleteConsumer for the consumer it is replacing in
// a goroutine and ignores the result; the ephemeral it could not delete is
// reaped by the inactive threshold lib.TasksGet and lib.TaskInReplay set on it,
// lib.EphemeralConsumerInactiveThreshold (five seconds -- nats.go's own
// ordered default is five MINUTES, which is what the replay carried before
// gke-labs/kube-agents#1741). TasksGet does not delete its own replay
// consumer, and that is a decision rather than an omission: under this grant
// the delete is a refused publish on a subject with no reply, so the bridge
// would pay an Error-level permissions violation on every task it dispatches
// -- the line an operator is taught to read as a missing grant -- to reclaim
// the last five seconds of one consumer slot.
//
// Withholding it raises the price of reaching another principal's durable and
// does not close the route, which is the correction to what this comment said
// first. CONSUMER.CREATE is create-OR-UPDATE by name -- the request's `action`
// field is empty for both, and the server has no ownership concept for a
// consumer name -- so within a stream the bridge may create consumers on,
// every consumer on that stream is the bridge's to reconfigure, except the
// two durables the provision Job makes, whose names are denied to it (#4173).
// Measured against this render, on a per-task durable another principal
// made: one permitted CONSUMER.CREATE carrying the durable's own config with
// filter_subject changed retunes it, with no permissions violation logged
// anywhere; the same subject carrying inactive_threshold has the server reap
// the durable, ack floor and all, while CONSUMER.DELETE is refused in the same
// run. That is the residue the web block below already records for web. It is not new -- $JS.API.>
// permitted all of it -- and no narrower grant exists: nats.go's ordered
// consumers take server-generated names, so the last token has to be `>`, and
// NATS wildcards match whole tokens, so a per-prefix grant matches a consumer
// literally named that. What closes it is the auth callout giving each
// principal its own user. DELETE stays out as the one destructive verb here
// that nothing on the bridge path needs: its one emitter ignores the result
// and the threshold gets there anyway, so the grant's absence costs a log
// line on a reset and up to five seconds of a consumer slot, not a behaviour.
//
// One route this list narrows but cannot close, because it lives in a request
// body: a push consumer's deliver_subject. CONSUMER.CREATE on TASKS (or on the
// KV bucket) lets the bridge ask the server to deliver that stream's messages
// onto any subject, and a stream whose subjects cover the deliver subject
// stores them -- under their ORIGINAL subjects, so this is not forgery (a
// topic or card read by subject never sees them) but it is a persisted write
// into a stream the bridge has no publish grant for, and with discard=old an
// eviction lever against it. The server delivers only once a subscription
// exists whose subject is EXACTLY the deliver subject: a push consumer
// registers through Sublist.registerNotification, which takes interest only
// from a match whose `sub.subject` is byte-equal to the deliver subject, and
// says so in its own doc comment ("this interest needs to be exact and ...
// wildcards will not trigger the notifications"). Identical in 2.10.29 and
// 2.14.5, and it is what bounds the residue: a principal watching the whole
// plane is not enough, and neither is a stream's own wildcard ingest.
// Measured on both versions, that splits the streams in two. TOPICS-STATE and
// TOPICS-JOURNAL have literal subjects, so their own ingest subscription IS
// the exact match and the write lands with no help (three TASKS messages
// arrived in TOPICS-STATE under a2a.tasks.* subjects). DIRECTORY, TASKS and
// the buckets have wildcard subjects, so a client has to hold a subscription
// on the deliver subject itself -- for the directory, another principal
// subscribed to one card subject. The gateway's `a2a.agents.>` and web's
// `a2a.>` subscribe grants permit that but do not supply it: a subscription
// on either wildcard leaves DIRECTORY empty, measured. Nothing in the tree
// opens a literal card subscription today. The wildcard this replaces had the
// same route with every stream as a source; what closes it is the bridge not
// holding CONSUMER.CREATE at all, which is a pre-created consumer per task
// (the stage-3 dispatcher), not a grant. The server test measures all four
// cases.
func a2aBridgeJetStreamGrants() []string {
	kvRuntimeState := a2aKVStreamPrefix + a2aRuntimeStateBucket
	return []string{
		"$JS.API.STREAM.INFO." + a2aTasksStream,
		"$JS.API.CONSUMER.CREATE." + a2aTasksStream + ".>",
		// Its intake durable, which the provision Job creates (#4173):
		// binding reads it back to check it was made as the bridge expects.
		"$JS.API.CONSUMER.INFO." + a2aTasksStream + ".bridge-" + a2aBridgeAddressee,
		"$JS.API.CONSUMER.MSG.NEXT." + a2aTasksStream + ".*",
		"$JS.API.DIRECT.GET." + a2aTasksStream + ".>",
		"$JS.API.STREAM.INFO." + kvRuntimeState,
		"$JS.API.CONSUMER.CREATE." + kvRuntimeState + ".>",
		"$JS.API.CONSUMER.DELETE." + kvRuntimeState + ".*",
	}
}

// a2aAgentJetStreamGrants is the platform agent container's publish allow-list
// for the JetStream API: the topic-stream half of what `worker` held.
//
// Reads only, on the two topic streams and nothing else. `a2a topics read` and
// `a2a topics list` are js.Stream, Stream.Info and GetLastMsgForSubject on
// TOPICS-STATE and TOPICS-JOURNAL (lib.ReadTopicLatest, lib.TopicRegistry), and
// the three writes are ordinary publishes on the exact topic subjects, granted
// beside this list rather than in it.
//
// No CONSUMER verb of any kind, which is the difference that matters between
// this list and the bridge's above. The deliver_subject residue the bridge
// comment ends on is a consequence of holding CONSUMER.CREATE; an identity
// without it cannot ask the server to deliver a stream anywhere. The platform
// agent container is the widest-reach workload in the namespace and it runs
// model output, so it is the one principal that should hold no route into the
// task plane at all -- not a narrow one.
func a2aAgentJetStreamGrants() []string {
	return []string{
		"$JS.API.STREAM.INFO." + a2aTopicsStateStream,
		"$JS.API.DIRECT.GET." + a2aTopicsStateStream + ".>",
		"$JS.API.STREAM.INFO." + a2aTopicsJournalStream,
		"$JS.API.DIRECT.GET." + a2aTopicsJournalStream + ".>",
	}
}

// a2aGatewayJetStreamGrants is the gateway's publish allow-list for the
// JetStream API, replacing the `$JS.API.>` wildcard this user shipped with
// (gke-labs/kube-agents#1666). It is the third and last of these: seed came
// off the wildcard in #1306 and worker in #1393, and with this one no
// rendered principal holds it.
//
// The gateway is the task requester, the chat-session supervisor and the
// session registry's owner. The wildcard covered STREAM.DELETE on every
// stream in the account, which #1666 measured live: one call as this user
// destroyed TASKS, taking every task's event history and its five live
// consumers with it, and the provision Job then recreated the stream empty on
// the next reconcile -- so the loss reads as healthy from the operator's side.
// It also made the ack scoping beside it moot. That grant is scoped to TASKS
// precisely so this user cannot +TERM another principal's in-flight delivery,
// and `$JS.API.CONSUMER.DELETE.TASKS.*` sat inside the wildcard the whole
// time.
//
// The list is what the gateway's own binaries emit, read out of nats.go
// v1.53.1 and then measured against a real server running this render
// (TestGatewayJetStreamGrantOnARealServer). Per stream:
//
//   - TASKS: STREAM.INFO (js.Stream, in lib.TasksGet), CONSUMER.INFO on
//     `gateway-relay` only (the relay's bind: the provision Job creates that
//     durable, #4173), CONSUMER.CREATE (the replay's ordered consumer),
//     CONSUMER.MSG.NEXT (every pull on both), and DIRECT.GET
//     (GetLastMsgForSubject: tasks/get's replay horizon). Acks are
//     $JS.ACK.TASKS.>, granted beside this list.
//
//     CONSUMER.CREATE ends in `>` rather than naming a consumer because the
//     replay's ordered consumers take server-generated names
//     (jetstream.go, OrderedConsumer, which seeds namePrefix from nuid.Next),
//     so no literal exists to name. The relay's own name is denied to this
//     principal (a2aTasksFixedDurableDenyPublish), so the wildcard doesn't
//     reach it.
//
//   - KV_session-state, the session registry: STREAM.INFO (js.KeyValue binds
//     a bucket by reading its stream), DIRECT.GET (kv.Get, which every
//     registry read goes through -- Get, SessionForTask, and the reap scan's
//     per-key read), and CONSUMER.CREATE with CONSUMER.DELETE
//     (kv.ListKeysFiltered is a push ordered consumer that nats.go creates
//     and then deletes on Unsubscribe, and the reap loop runs it on a timer).
//     Create, Put and Delete are publishes on $KV.session-state.>, granted
//     beside this list.
//
//   - KV_feedback, the kept 👍 and 👎 ratings (a2a/gateway/feedback.go): the same
//     four verbs for the same calls -- STREAM.INFO to bind it and read its
//     max age at start, DIRECT.GET for a rating's note and the export's
//     reads, and the watcher's CONSUMER.CREATE and CONSUMER.DELETE for the
//     export's key list. Put and Delete are publishes on $KV.feedback.>.
//
//   - KV_people, one hashed key per chat person (a2a/gateway/people.go): the
//     same four verbs -- STREAM.INFO to bind it and read its max age at
//     start, DIRECT.GET held to match feedback's grant set (the desk reads
//     through its watch, not by key), and the watcher's CONSUMER.CREATE and
//     CONSUMER.DELETE for the desk's watch and the purge's key list. Put and
//     Delete are publishes on $KV.people.>.
//
//   - KV_SCHEDULED_REPORTS, a schedule trigger's finished runs
//     (a2a/gateway/scheduled_reports.go): STREAM.INFO to bind it and
//     DIRECT.GET for the run's record, read back before each write so a
//     redelivered terminal never posts twice; and the watcher's
//     CONSUMER.CREATE and CONSUMER.DELETE for the console's #scheduled read
//     (a2a/gateway/console_reports.go), which lists the keys by their
//     headers. Create and Update are publishes on $KV.SCHEDULED_REPORTS.>.
//
//   - KV_SCHEDULE_THREADS, each schedule's home-channel thread for a UTC
//     day (a2a/gateway/schedule_threads.go): the same two verbs, STREAM.INFO
//     to bind it and DIRECT.GET for the day's entry. Its claim's create,
//     the thread's update and a failed claim's delete are publishes on
//     $KV.SCHEDULE_THREADS.>.
//
//   - KV_NOTIFY_THREADS, the home-channel threads the gateway opened with a
//     keyed notify post (a2a/gateway/notify_threads.go): the same two verbs,
//     STREAM.INFO to bind it and DIRECT.GET for a thread's entry. The
//     record's put is a publish on $KV.NOTIFY_THREADS.>.
//
//   - KV_SCHEDULE_PROPOSALS, a schedule change awaiting the confirm of the
//     person who asked: the same two verbs, STREAM.INFO to bind it and
//     DIRECT.GET for one entry. Its writes are publishes on
//     $KV.SCHEDULE_PROPOSALS.>. No consumer verb: an entry is read by its
//     key, and the bucket's max age clears old ones.
//
//   - KV_EVENT_REPORTS, an event trigger's finished runs
//     (a2a/gateway/event_reports.go): the same two verbs, STREAM.INFO to
//     bind it and DIRECT.GET for the read-back of a create that met an
//     existing key and the console's page, and the watcher's
//     CONSUMER.CREATE and CONSUMER.DELETE for the console's #alerts read.
//     Its creates are publishes on $KV.EVENT_REPORTS.>.
//
//   - KV_SCHEDULED_RUN_STEPS and KV_EVENT_RUN_STEPS, the steps of a
//     schedule's and an event trigger's finished runs, under the same key
//     as the run's report and kept as long: the same two verbs, STREAM.INFO
//     to bind each and DIRECT.GET for one run's record. Their puts are
//     publishes on $KV.SCHEDULED_RUN_STEPS.> and $KV.EVENT_RUN_STEPS.>. No
//     consumer verb: a record is read by its key, never listed.
//
//   - KV_user-memory, per-user and shared conversational memory notes
//     (a2a/usermemory): STREAM.INFO to bind it and DIRECT.GET to read one
//     user's or the shared key. Its creates, updates and purges are
//     publishes on $KV.user-memory.>. No consumer verb: every read addresses
//     a known key directly.
//
// Reads go through DIRECT.GET and not STREAM.MSG.GET because every stream the
// provision script creates has allow_direct set: the script says
// --allow-direct on each `stream add`, and a KV bucket always has it. nats.go
// picks the route from the stream's own config (jetstream/stream.go, getMsg),
// so the fallback is never emitted and is not granted.
//
// What the wildcard granted that nothing on the gateway path uses, and this
// list now refuses: STREAM.DELETE, PURGE, UPDATE, MSG.DELETE, RESTORE and
// SNAPSHOT on every stream, #1666's TASKS deletion included; every verb on
// DIRECTORY (the gateway keeps SUBSCRIBE on the cards, which is the read
// discovery needs), on KV_runtime-state and on KV_cap; every verb on the two
// topic streams, which nothing in a2a/gateway touches; STREAM.CREATE;
// enumeration (STREAM.NAMES, STREAM.LIST, CONSUMER.NAMES, CONSUMER.LIST); and
// account INFO, which jetstream.New never asks for.
//
// CONSUMER.INFO is withheld beyond the relay's bind, and it is worth stating
// because it costs something. Nothing else on the gateway path binds a
// consumer by name -- the replay is an ordered consumer -- and on
// nats.go v1.53.1 neither re-verifies itself with Info() after a reconnect
// either: the Consume status loop re-issues a pull on CONNECTED, and the
// ordered consumer's reset is a CONSUMER.CREATE. TestGatewayConsumersSurviveABusRestart
// holds that across a server restart rather than resting on the reading. What
// it costs is that the gateway can no longer read back the state of a
// consumer it owns, which is a diagnostic it never used and the `web` user
// still holds.
//
// CONSUMER.DELETE on TASKS is withheld too, and it is the one subject nats.go
// emits here without a grant. The only emitter is the ordered consumer's
// reset path, which fires DeleteConsumer in a goroutine and ignores the
// result (jetstream/ordered.go, reset). What it buys is removing this user's
// route to another principal's durable by name -- a session pod's three
// consumers included -- and it is not free. Two costs, both on the reset path
// and neither on the steady state:
//
//   - The refused request reaches nats.go's async error handler, which in
//     a2a/lib's client logs at Error level (a2a/lib/client.go, the
//     ErrorHandler option). So a bus bounce or a heartbeat gap while N
//     tasks/get replays are in flight writes N "permissions violation for
//     publish to $JS.API.CONSUMER.DELETE.TASKS.<name>" lines into the
//     gateway's own log, for a refusal that is by design. Measured in
//     TestGatewayConsumersSurviveABusRestart, which asserts that this is the
//     only violation the restart produces.
//   - The pre-reset ephemeral is not removed immediately; it waits out the
//     inactive threshold lib.TasksGet sets on it,
//     lib.EphemeralConsumerInactiveThreshold (five seconds; nats.go's own
//     ordered-consumer default is five minutes, which is what the replay
//     carried before gke-labs/kube-agents#1741), holding a TASKS consumer
//     slot against max_consumers. Stopping an ordered iterator never deleted
//     its consumer under the wildcard either, so the per-replay ephemeral is
//     pre-existing -- what this adds is that the RESET path's old consumer
//     lingers too. Measured on the rendered config: a reconnect that leaves
//     the server running holds two slots per replay in flight, the old
//     consumer and its replacement, until the threshold expires; a bus
//     bounce leaves only the replacement, because these consumers are memory
//     storage with one replica and the restarting server drops them. Those
//     slots are the gateway's and never a session's, which is why TASKS'
//     max_consumers counts tasks/get replays beside the session cap:
//     a2aTasksReplayConsumers, in the reserve, derives the number from the
//     callers. A budget that counted sessions alone ran out under replay
//     load and refused a legitimate session's consumer create, which read
//     as an undersized stream.
//
// Neither is worth the grant, but the cost is stated rather than described as
// free, which is what this comment said first.
//
// Two routes this list narrows but cannot close, both recorded here because
// they survive any per-stream scoping of a principal that may create
// consumers at all. CONSUMER.CREATE is create-OR-UPDATE by name and the
// server has no ownership concept for a consumer name, so within TASKS every
// consumer is this user's to reconfigure or to have reaped through an
// inactive_threshold it sets -- measured for `bridge` in
// a2aBridgeJetStreamGrants, identical here. And a push consumer's
// deliver_subject is a body field no subject grant can see. Neither is new;
// $JS.API.> permitted both, with every stream as a source rather than one.
// What closes them is per-task consumers created by the dispatcher, not a
// grant. The gateway is also the principal these residues matter least for:
// it is the requester and the supervisor, so it already writes the task plane
// by grant.
func a2aGatewayJetStreamGrants() []string {
	kvSessionState := a2aKVStreamPrefix + a2aSessionStateBucket
	kvFeedback := a2aKVStreamPrefix + a2aFeedbackBucket
	kvPeople := a2aKVStreamPrefix + a2aPeopleBucket
	kvScheduledReports := a2aKVStreamPrefix + a2aScheduledReportsBucket
	kvScheduleThreads := a2aKVStreamPrefix + a2aScheduleThreadsBucket
	kvNotifyThreads := a2aKVStreamPrefix + a2aNotifyThreadsBucket
	kvScheduleProposals := a2aKVStreamPrefix + a2aScheduleProposalsBucket
	kvEventReports := a2aKVStreamPrefix + a2aEventReportsBucket
	kvScheduledRunSteps := a2aKVStreamPrefix + a2aScheduledRunStepsBucket
	kvEventRunSteps := a2aKVStreamPrefix + a2aEventRunStepsBucket
	kvUserMemory := a2aKVStreamPrefix + a2aUserMemoryBucket
	return []string{
		"$JS.API.STREAM.INFO." + a2aTasksStream,
		"$JS.API.CONSUMER.CREATE." + a2aTasksStream + ".>",
		// Its relay durable, which the provision Job creates (#4173):
		// binding reads it back to check it was made as the relay expects.
		"$JS.API.CONSUMER.INFO." + a2aTasksStream + "." + a2aGatewayRelayDurable,
		"$JS.API.CONSUMER.MSG.NEXT." + a2aTasksStream + ".*",
		"$JS.API.DIRECT.GET." + a2aTasksStream + ".>",
		"$JS.API.STREAM.INFO." + kvSessionState,
		"$JS.API.DIRECT.GET." + kvSessionState + ".>",
		"$JS.API.CONSUMER.CREATE." + kvSessionState + ".>",
		"$JS.API.CONSUMER.DELETE." + kvSessionState + ".*",
		"$JS.API.STREAM.INFO." + kvFeedback,
		"$JS.API.DIRECT.GET." + kvFeedback + ".>",
		"$JS.API.CONSUMER.CREATE." + kvFeedback + ".>",
		"$JS.API.CONSUMER.DELETE." + kvFeedback + ".*",
		"$JS.API.STREAM.INFO." + kvPeople,
		"$JS.API.DIRECT.GET." + kvPeople + ".>",
		"$JS.API.CONSUMER.CREATE." + kvPeople + ".>",
		"$JS.API.CONSUMER.DELETE." + kvPeople + ".*",
		"$JS.API.STREAM.INFO." + kvScheduledReports,
		"$JS.API.DIRECT.GET." + kvScheduledReports + ".>",
		"$JS.API.CONSUMER.CREATE." + kvScheduledReports + ".>",
		"$JS.API.CONSUMER.DELETE." + kvScheduledReports + ".*",
		"$JS.API.STREAM.INFO." + kvScheduleThreads,
		"$JS.API.DIRECT.GET." + kvScheduleThreads + ".>",
		"$JS.API.STREAM.INFO." + kvNotifyThreads,
		"$JS.API.DIRECT.GET." + kvNotifyThreads + ".>",
		"$JS.API.STREAM.INFO." + kvScheduleProposals,
		"$JS.API.DIRECT.GET." + kvScheduleProposals + ".>",
		"$JS.API.STREAM.INFO." + kvEventReports,
		"$JS.API.DIRECT.GET." + kvEventReports + ".>",
		"$JS.API.CONSUMER.CREATE." + kvEventReports + ".>",
		"$JS.API.CONSUMER.DELETE." + kvEventReports + ".*",
		"$JS.API.STREAM.INFO." + kvScheduledRunSteps,
		"$JS.API.DIRECT.GET." + kvScheduledRunSteps + ".>",
		"$JS.API.STREAM.INFO." + kvEventRunSteps,
		"$JS.API.DIRECT.GET." + kvEventRunSteps + ".>",
		"$JS.API.STREAM.INFO." + kvUserMemory,
		"$JS.API.DIRECT.GET." + kvUserMemory + ".>",
	}
}

// a2aNATSConfGrantLines renders grants as nats.conf allow-list entries at the
// depth of a user's publish or subscribe list, one per line, for splicing
// into the template below.
func a2aNATSConfGrantLines(grants []string) string {
	lines := make([]string, 0, len(grants))
	for _, g := range grants {
		lines = append(lines, fmt.Sprintf(a2aNATSConfGrantLine, g))
	}
	return strings.Join(lines, "\n")
}

// a2aCredsValueRe is the exact shape randomA2APassword emits. It is a
// security check, not tidiness: buildA2ANATSConfigSecret interpolates these
// values into nats.conf inside double quotes, so a value carrying a quote and
// a newline is a config injection — a new user, a widened grant — that the
// operator would then faithfully re-render on every reconcile, converting a
// one-time Secret write into durable bus authority. A key that does not match
// is treated exactly like a missing key and re-rolled; hand-seeding the creds
// Secret is not a supported flow (see ensureA2ACredsSecret).
var a2aCredsValueRe = regexp.MustCompile(`^[0-9a-f]{32}$`)

// a2aReader returns the reader for A2A bookkeeping objects. Straight from the
// API server on purpose: the cached client's first Get against a kind starts
// a cluster-wide informer for it, and this path runs on every reconcile of
// every agent. Caching every Secret and Job in the cluster to serve that is the
// same trade APIReader already refuses for collector discovery.
func (r *PlatformAgentReconciler) a2aReader() client.Reader {
	if r.APIReader != nil {
		return r.APIReader
	}
	return r.Client
}

// a2aCredsSecretUnownedError is a Secret at the bus credentials' name that this
// PlatformAgent does not control. It is neither adopted nor repaired, so the
// pass stops here and Reconcile parks Degraded with reasonA2ACredsSecretUnowned
// and this message. It names the Secret and the remedy and nothing from the
// Secret's data.
type a2aCredsSecretUnownedError struct {
	name types.NamespacedName
}

func (e *a2aCredsSecretUnownedError) Error() string {
	return fmt.Sprintf(a2aCredsSecretUnownedMessageFormat, e.name.Namespace, e.name.Name)
}

// ensureA2ACredsSecret creates the per-user credential Secret once and then
// leaves it alone: regenerating on reconcile would invalidate every connected
// client every few seconds. The one thing it
// changes on an existing Secret is a missing or empty key, which it fills.
// An existing Secret at the name that this PlatformAgent doesn't control is
// refused with an a2aCredsSecretUnownedError rather than adopted or repaired.
func (r *PlatformAgentReconciler) ensureA2ACredsSecret(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*corev1.Secret, error) {
	name := types.NamespacedName{Name: a2aCredsSecretName(agent), Namespace: agent.Namespace}
	existing := &corev1.Secret{}
	err := r.a2aReader().Get(ctx, name, existing)
	if err == nil {
		// Only a Secret this PlatformAgent controls is read or repaired, as
		// for the callout keys and the door's token: one created by anything
		// else is neither trusted for its passwords nor overwritten.
		if !metav1.IsControlledBy(existing, agent) {
			return nil, &a2aCredsSecretUnownedError{name: name}
		}
		repaired := false
		if existing.Data == nil {
			existing.Data = map[string][]byte{}
		}
		for _, key := range a2aCredsKeys {
			if a2aCredsValueRe.Match(existing.Data[key]) {
				continue
			}
			pw, err := randomA2APassword()
			if err != nil {
				return nil, err
			}
			existing.Data[key] = []byte(pw)
			repaired = true
		}
		if repaired {
			if err := r.Update(ctx, existing); err != nil {
				return nil, err
			}
		}
		return existing, nil
	}
	if !errors.IsNotFound(err) {
		return nil, err
	}

	data := map[string][]byte{}
	for _, key := range a2aCredsKeys {
		pw, err := randomA2APassword()
		if err != nil {
			return nil, err
		}
		data[key] = []byte(pw)
	}
	secret := &corev1.Secret{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "Secret"},
		ObjectMeta: metav1.ObjectMeta{Name: name.Name, Namespace: name.Namespace, Labels: a2aLabels(agent, "nats-creds")},
		Data:       data,
	}
	if err := ctrl.SetControllerReference(agent, secret, r.Scheme); err != nil {
		return nil, err
	}
	if err := r.Create(ctx, secret); err != nil {
		return nil, err
	}
	return secret, nil
}

// renderA2ANATSConf renders nats.conf, taking every password from pw.
//
// The property being preserved, verbatim from the deployment spec: the bus
// decides who may say what before a message is read. Deny-by-default — a
// permissions block with allow lists denies everything else — with per-user
// _INBOX prefixes so the reply path cannot leak what the subject grants
// withheld. Seed's JetStream API grant is scoped to the streams it provisions,
// the bridge's and the agent's to the streams each one uses, and the gateway's
// to TASKS and its own session registry, all by name and by verb
// (a2aSeedJetStreamGrants, a2aBridgeJetStreamGrants, a2aAgentJetStreamGrants,
// a2aGatewayJetStreamGrants), and provision has moved
// to the callout and holds the enumerated subjects too (its identity entry
// spells them). No rendered principal holds a bare $JS.API.> any more: the
// gateway was the last, and the narrowing #1666 asked for took it. What
// per-stream enumeration still
// cannot express is inside a granted stream -- a consumer's name, its
// durability and its deliver subject are request-body fields -- and those
// residues are recorded on the grant functions and in the deployment spec.
//
// This comment is only true of the identity table below it: read that, not this.
//
// pw is a parameter rather than a closure over the creds Secret because two
// callers walk this template: buildA2ANATSConfigSecret with the real lookup,
// and a2aConfigRolloutHash with one that returns placeholders. One template
// and two lookups is what lets the rollout digest cover every non-secret byte
// without covering a credential — a password interpolated here by any route
// other than pw is back in the digest.
//
// TestA2AConfigRolloutHashOmitsCredentialsAndTracksRotation is the guard for
// that: it hashes two creds Secrets that differ only in their password bytes
// and requires the digests to be equal, so any route by which a credential
// re-enters the hashed input reds it.
// TestA2ARenderedObjectsCarryNoPasswordDigest is the wider but shallower one —
// it catches a digest of a password, or of the real conf, reaching a rendered
// name, label or annotation, and it cannot see a credential folded into the
// hashed bytes as a third string.
//
// keys carries the callout's two PUBLIC keys, which is why they travel with
// pw's placeholders rather than being one of them: an issuer public key is not
// a credential, and the rollout digest has to cover it. If it did not, rotating
// the callout keypair would update the config Secret without rolling the
// StatefulSet, leaving the server trusting an issuer nothing signs with any
// more — every answer the callout gives refused, on a bus that looks healthy.
// a2aCrossAccountConsumerCreateStreams are the streams a principal in APP
// or CONSOLE may create consumers on, which is all the TRUSTED account
// exports the consumer-create API for (#4173): the streams its users'
// consumer-create grants name, and TASKS for the per-task consumers the
// callout grants sessions and profile workers (a2a/authcallout session.go).
// Read from the grants, so a grant and the export can't drift apart.
func a2aCrossAccountConsumerCreateStreams(agent *agentv1alpha1.PlatformAgent) []string {
	set := map[string]bool{a2aTasksStream: true}
	for _, id := range a2aIdentities(agent) {
		if id.account != a2aAccountApp && id.account != a2aAccountConsole {
			continue
		}
		for _, grant := range id.publish {
			if rest, ok := strings.CutPrefix(grant, "$JS.API.CONSUMER.CREATE."); ok {
				set[strings.SplitN(rest, ".", 2)[0]] = true
			}
		}
	}
	streams := make([]string, 0, len(set))
	for stream := range set {
		streams = append(streams, stream)
	}
	sort.Strings(streams)
	return streams
}

// a2aConsumerCreateExportLines is TRUSTED's consumer-create export, one
// entry per stream in a2aCrossAccountConsumerCreateStreams.
func a2aConsumerCreateExportLines(agent *agentv1alpha1.PlatformAgent) string {
	var b strings.Builder
	for _, stream := range a2aCrossAccountConsumerCreateStreams(agent) {
		fmt.Fprintf(&b, "      { service: \"$JS.API.CONSUMER.CREATE.%s.>\", accounts: [ APP, CONSOLE ] }\n", stream)
	}
	return b.String()
}

// a2aConsumerCreateImportLines is the matching import for APP and CONSOLE.
func a2aConsumerCreateImportLines(agent *agentv1alpha1.PlatformAgent) string {
	var b strings.Builder
	for _, stream := range a2aCrossAccountConsumerCreateStreams(agent) {
		fmt.Fprintf(&b, "      { service: { account: TRUSTED, subject: \"$JS.API.CONSUMER.CREATE.%s.>\" } }\n", stream)
	}
	return b.String()
}

func renderA2ANATSConf(agent *agentv1alpha1.PlatformAgent, pw func(key string) string, keys *a2aCalloutKeys, profiles []string) string {
	return a2aPostureComment + `

# One name per server, from the pod (a JetStream cluster refuses two servers
# with the same name, and the pod name is the one stable across restarts).
server_name: $POD_NAME
port: ` + strconv.Itoa(a2aNATSClientPort) + `
http: ` + strconv.Itoa(a2aNATSMonitorPort) + `
# For the reloader in the same pod, which signals this PID when the mounted
# config changes.
pid_file: "` + a2aNATSPIDFile + `"
` + renderA2ANATSDebug() + renderA2ANATSLameDuck(agent) + renderA2ANATSCluster(agent) + `

# TLS on the client listener, required of every connection: the server
# advertises tls_required, so a client that dials nats:// is told to upgrade
# and one that cannot verify this certificate is refused. The serving pair is
# the operator-minted one in the ` + agentv1alpha1.A2ANATSTLSSecretName(agent.Name) + ` Secret,
# mounted as a directory (platformagent_a2a_tls.go). The monitoring port above
# stays plain HTTP: it carries health and stats, not payloads or tokens.
tls {
  cert_file: "` + a2aNATSTLSMountDir + `/` + a2aNATSTLSCertKey + `"
  key_file: "` + a2aNATSTLSMountDir + `/` + a2aNATSTLSKeyKey + `"
}

# A ServiceAccount token travels inside the client's CONNECT frame, and the
# default max_control_line of 4096 bounds that whole frame - measured, the
# usable room for the token itself is around 3920 bytes once the rest of the
# CONNECT JSON is accounted for. A plain projected token fits with room to
# spare; one bound to several audiences, from a client with a long name, does
# not. The failure is not graceful: the server closes the connection with
# "Maximum Control Line Exceeded" before authentication happens at all, so it
# reads as the bus refusing a workload rather than as a size limit.
max_control_line: 65536

jetstream {
  store_dir: ` + a2aNATSStoreDir + `
  # Under the 40Gi PV. Every stream's and bucket's max_bytes is reserved
  # against this at create; TestProvisionedJetStreamCapsFitTheStore holds
  # their sum under it, with room for the next one.
  max_file_store: 34359738368
}
accounts {
  # AUTH: the auth callout service and nothing else.
  #
  # A dedicated account, and that is a boundary rather than tidiness. The
  # server publishes each authorization request into THIS account and takes
  # the first answer that comes back on the reply inbox — and it does not
  # check that the answer's outer envelope was signed by the configured
  # issuer (measured; the inner user JWT's signature IS checked). So anything
  # able to publish into this account's $SYS._INBOX.> and win the race can
  # answer an authorization request. It could not forge a grant without the
  # issuer seed, but it could refuse one. Nothing else belongs in here.
  AUTH {
    users [
      {
        # The callout cannot authenticate through itself, so it is exempt via
        # auth_users below and carries a password. This permission pair is
        # the entire surface it needs: read the requests, answer them.
        user: ` + a2aCalloutConfIdentity.user + `
        password: "` + pw(a2aCalloutConfIdentity.credsKey) + `"
        permissions {
          subscribe { allow = [ "$SYS.REQ.USER.AUTH" ] }
          publish { allow = [ "$SYS._INBOX.>" ] }
        }
      }
    ]
  }
  # TRUSTED: control-plane writers (gateway, provision, verifier, operator,
  # seed, dispatcher) and the JetStream file store. Separating the control
  # plane's account from APP and CONSOLE scopes cross-account traffic to the
  # explicit stream and service exports declared below.
  TRUSTED {
    jetstream: enabled
    # MSG.NEXT answers one pull with a batch, so its export streams
    # responses; the default single response would cut every batch to one.
    exports [
      { service: "$JS.API.INFO", accounts: [ APP, CONSOLE ] }
      { service: "$JS.API.STREAM.INFO.*", accounts: [ APP, CONSOLE ] }
` + a2aConsumerCreateExportLines(agent) + `      { service: "$JS.API.CONSUMER.INFO.>", accounts: [ APP, CONSOLE ] }
      { service: "$JS.API.CONSUMER.MSG.NEXT.>", accounts: [ APP, CONSOLE ], response_type: stream }
      { service: "$JS.API.CONSUMER.DELETE.>", accounts: [ APP ] }
      { service: "$JS.API.DIRECT.GET.>", accounts: [ APP, CONSOLE ] }
      { service: "$JS.ACK.TASKS.>", accounts: [ APP ] }
      { service: "$JS.FC.>", accounts: [ APP ] }
      { service: "a2a.tasks.*.*.events", accounts: [ APP ] }
      { service: "a2a.topics.>", accounts: [ APP ] }
      { service: "$KV.runtime-state.>", accounts: [ APP ] }
      { stream: "a2a.tasks.>", accounts: [ APP, CONSOLE ] }
      { stream: "a2a.agents.>", accounts: [ APP, CONSOLE ] }
      { stream: "a2a.topics.>", accounts: [ APP, CONSOLE ] }
      { stream: "$KV.runtime-state.>", accounts: [ APP ] }
      { stream: "a2a.dispatch.*.*.*", accounts: [ APP ] }
      { stream: "a2a.cap.reply.>", accounts: [ APP ] }
      { stream: "credential.session.turnreply.>", accounts: [ APP ] }
      { stream: "tools.session.reply.>", accounts: [ APP ] }
      { stream: "chat.notify.reply.agent.>", accounts: [ APP ] }
      { stream: "chat.board", accounts: [ APP ] }
      { stream: "chat.incident", accounts: [ APP ] }
      { stream: "_INBOX.bridge.>", accounts: [ APP ] }
      { stream: "_INBOX.web.>", accounts: [ APP ] }
      { stream: "chat.console.*.out", accounts: [ CONSOLE ] }
      { stream: "_INBOX.console.>", accounts: [ CONSOLE ] }
      { stream: "_INBOX.console-mcp.>", accounts: [ CONSOLE ] }
      { stream: "a2a.console.reply.>", accounts: [ CONSOLE ] }
` + triageWatchersTrustedExportLines(agent) + `    ]
    imports [
      { stream: { account: CONSOLE, subject: "chat.console.*.in" } }
      { stream: { account: CONSOLE, subject: "chat.console.*.confirm" } }
      { stream: { account: CONSOLE, subject: "a2a.console.read.>" } }
      { stream: { account: APP, subject: "a2a.dispatch.*.*.*.accept" } }
      { stream: { account: APP, subject: "a2a.dispatch.*.*.*.lease" } }
      { stream: { account: APP, subject: "a2a.cap.verify.*" } }
      { stream: { account: APP, subject: "credential.session.turn.*" } }
      { stream: { account: APP, subject: "tools.session.ask.*" } }
      { stream: { account: APP, subject: "chat.notify.gchat" } }
      { stream: { account: APP, subject: "chat.notify.slack" } }
      { stream: { account: APP, subject: "chat.notify.teams" } }
      { stream: { account: APP, subject: "chat.notify.console" } }
` + a2aInjectNotifyImportLines() + a2aMemoryProjectImportLines() + `      { stream: { account: APP, subject: "chat.board.reply.gateway.>" } }
      { stream: { account: APP, subject: "chat.incident.reply.gateway.>" } }
` + triageWatchersTrustedImportLines(agent) + `    ]
    users [
` + renderA2AStaticUsers(agent, pw, a2aAccountControl, profiles) + `    ]
  }
  # CONSOLE: the web console and MCP server, isolated from both TRUSTED and
  # APP so that neither can reach chat.console.*.in or chat.console.*.confirm.
  CONSOLE {
    exports [
      { stream: "chat.console.*.in", accounts: [ TRUSTED ] }
      { stream: "chat.console.*.confirm", accounts: [ TRUSTED ] }
      { stream: "a2a.console.read.>", accounts: [ TRUSTED ] }
    ]
    imports [
      { service: { account: TRUSTED, subject: "$JS.API.INFO" } }
      { service: { account: TRUSTED, subject: "$JS.API.STREAM.INFO.*" } }
` + a2aConsumerCreateImportLines(agent) + `      { service: { account: TRUSTED, subject: "$JS.API.CONSUMER.INFO.>" } }
      { service: { account: TRUSTED, subject: "$JS.API.CONSUMER.MSG.NEXT.>" } }
      { service: { account: TRUSTED, subject: "$JS.API.DIRECT.GET.>" } }
      { stream: { account: TRUSTED, subject: "a2a.tasks.>" } }
      { stream: { account: TRUSTED, subject: "a2a.agents.>" } }
      { stream: { account: TRUSTED, subject: "a2a.topics.>" } }
      { stream: { account: TRUSTED, subject: "chat.console.*.out" } }
      { stream: { account: TRUSTED, subject: "_INBOX.console.>" } }
      { stream: { account: TRUSTED, subject: "_INBOX.console-mcp.>" } }
      { stream: { account: TRUSTED, subject: "a2a.console.reply.>" } }
    ]
    users [
` + renderA2AStaticUsers(agent, pw, a2aAccountConsole, profiles) + `    ]
  }
  # APP: runtime executors and readers (session, agent, bridge, web, profile-*).
  APP {
    exports [
      { stream: "a2a.dispatch.*.*.*.accept", accounts: [ TRUSTED ] }
      { stream: "a2a.dispatch.*.*.*.lease", accounts: [ TRUSTED ] }
      { stream: "a2a.cap.verify.*", accounts: [ TRUSTED ] }
      { stream: "credential.session.turn.*", accounts: [ TRUSTED ] }
      { stream: "tools.session.ask.*", accounts: [ TRUSTED ] }
      { stream: "chat.notify.gchat", accounts: [ TRUSTED ] }
      { stream: "chat.notify.slack", accounts: [ TRUSTED ] }
      { stream: "chat.notify.teams", accounts: [ TRUSTED ] }
      { stream: "chat.notify.console", accounts: [ TRUSTED ] }
` + a2aInjectNotifyExportLines() + a2aMemoryProjectExportLines() + `      { stream: "chat.board.reply.gateway.>", accounts: [ TRUSTED ] }
      { stream: "chat.incident.reply.gateway.>", accounts: [ TRUSTED ] }
` + triageWatchersAppExportLines(agent) + `    ]
    imports [
      { service: { account: TRUSTED, subject: "$JS.API.INFO" } }
      { service: { account: TRUSTED, subject: "$JS.API.STREAM.INFO.*" } }
` + a2aConsumerCreateImportLines(agent) + `      { service: { account: TRUSTED, subject: "$JS.API.CONSUMER.INFO.>" } }
      { service: { account: TRUSTED, subject: "$JS.API.CONSUMER.MSG.NEXT.>" } }
      { service: { account: TRUSTED, subject: "$JS.API.CONSUMER.DELETE.>" } }
      { service: { account: TRUSTED, subject: "$JS.API.DIRECT.GET.>" } }
      { service: { account: TRUSTED, subject: "$JS.ACK.TASKS.>" } }
      { service: { account: TRUSTED, subject: "$JS.FC.>" } }
      { service: { account: TRUSTED, subject: "a2a.tasks.*.*.events" } }
      { service: { account: TRUSTED, subject: "a2a.topics.>" } }
      { service: { account: TRUSTED, subject: "$KV.runtime-state.>" } }
      { stream: { account: TRUSTED, subject: "a2a.tasks.>" } }
      { stream: { account: TRUSTED, subject: "a2a.agents.>" } }
      { stream: { account: TRUSTED, subject: "a2a.topics.>" } }
      { stream: { account: TRUSTED, subject: "$KV.runtime-state.>" } }
      { stream: { account: TRUSTED, subject: "a2a.dispatch.*.*.*" } }
      { stream: { account: TRUSTED, subject: "a2a.cap.reply.>" } }
      { stream: { account: TRUSTED, subject: "credential.session.turnreply.>" } }
      { stream: { account: TRUSTED, subject: "tools.session.reply.>" } }
      { stream: { account: TRUSTED, subject: "chat.notify.reply.agent.>" } }
      { stream: { account: TRUSTED, subject: "chat.board" } }
      { stream: { account: TRUSTED, subject: "chat.incident" } }
      { stream: { account: TRUSTED, subject: "_INBOX.bridge.>" } }
      { stream: { account: TRUSTED, subject: "_INBOX.web.>" } }
` + triageWatchersAppImportLines(agent) + `    ]
    users [
` + renderA2AStaticUsers(agent, pw, a2aAccountApp, profiles) + `    ]
  }
  # $SYS: human operators and monitoring only; no agent authenticates here.
  SYS {
    users [
` + renderA2AStaticUsers(agent, pw, a2aAccountSys, profiles) + `    ]
  }
}
system_account: ` + a2aAccountSys + `

# The auth callout: who a connection is, decided against the cluster that
# issued its identity rather than against a password this file rendered.
#
# What changes for a client: it presents a projected ServiceAccount token
# instead of a password, the callout validates that token with a TokenReview
# against the local API server, and the grants it gets back are the ones the
# operator rendered for that ServiceAccount. What does NOT change is where
# enforcement happens — the permission set still arrives before the connection
# is usable, and the server still refuses on it without consulting any
# application code.
authorization {
  # Two seconds, and this is a ceiling rather than a preference.
  #
  # The server starts a first-ping timer on a connection that has not yet
  # authenticated, at roughly two seconds. If the callout has not answered by
  # then the client receives a PING where the Go client library requires a
  # PONG, and it aborts the connect reporting "expected 'PONG', got 'PING'" —
  # which names nothing about authorization and sends whoever is debugging it
  # to the network layer. Measured: at timeout 2 the failure is a clean
  # Authorization Violation at a predictable deadline; at 3 or above it is
  # that message instead. A merely SLOW callout hits it too, so the real
  # budget for a TokenReview round trip is under two seconds whatever this
  # number says.
  timeout: 2

  auth_callout {
    # Public halves only. The seeds live in the callout's own Secret, read by
    # the callout Deployment and nothing else. The issuer signs the user JWTs
    # that carry the permissions this server enforces, so its holder can mint a
    # user with any grants at all — including publish on $KV.cap.root.> and read
    # on $KV.cap.>, which is the whole capability store. See the callout-keys
    # Secret for the custody note.
    issuer: ` + keys.IssuerPublic + `
    account: AUTH

    # The request carries the client's raw ServiceAccount token, so it is
    # encrypted in flight to the callout. Note the server does not require the
    # RESPONSE to be encrypted even with this set, so response confidentiality
    # is the callout's own discipline rather than something enforced here.
    xkey: ` + keys.XKeyPublic + `

    # Exempt from the callout: authenticated from this file, by username.
    #
    # This is a bypass and not a fallback — a listed user with a wrong
    # password is refused statically and never reaches the callout at all.
    # The list is the callout itself, which cannot authenticate through
    # itself, plus every identity marked STATIC above. The session entry is
    # absent exactly because it is not one: a session pod presents a
    # pod-bound ServiceAccount token and the callout scopes it to its own
    # task. Do not read this list as the session path.
    #
    # A name is here for one of three reasons, and each identity's own comment
    # above says which. It can hold no projected token at all — the browser's
    # two credentials, web and console, the $SYS login held by a person, the
    # seed tooling that is applied rather than run. Or it is a sidecar, which
    # a ServiceAccount token cannot name apart from the container beside it —
    # the bridge, whose own comment above says what a callout entry there
    # would merge. Or it could move and has not: gateway, which is the
    # remaining migration. The first two reasons are permanent; only the
    # third is a migration.
    auth_users: [ ` + renderA2AAuthUsers(agent) + ` ]
  }
}
`
}

// renderA2ANATSCluster is the cluster block of a multi-server bus, empty for a
// single server.
//
// Routes: one URL, the headless routes Service, which resolves to every
// server's pod IP. A server dials it, reaches a peer, and learns the rest of
// the cluster from that peer's gossip, so the list does not change with the
// replica count.
//
// Authentication is mutual TLS, verified both ways. Each server presents the
// serving certificate as a client (it carries ClientAuth for this) and
// requires its peer's, checked against the bus CA. nats-server enforces that
// on every route as soon as the cluster has a tls block, whatever verify says
// (it sets RequireAndVerifyClientCert for clusters, opts.go); verify: true
// states it. So the tls block is the lock, and a test pins it. The serving
// certificate is the only one the bus CA signs with ClientAuth, and only the
// NATS pods mount it, so holding the serving key is what joining the cluster
// takes; the bus fence also admits 6222 from the bus's own pods and nothing
// else. The auth callout governs clients, not routes, and no route password
// is rendered: it would add a credential that a holder of the serving key
// does not need. The peers each server learns by gossip arrive as IPs, which
// no certificate here names; nats-server dials those with the TLS name saved
// from the explicit route's hostname (saveRouteTLSName in its route.go), which
// is why the routes Service's name is one of the certificate's SANs.
func renderA2ANATSCluster(agent *agentv1alpha1.PlatformAgent) string {
	if a2aNATSReplicas(agent) <= 1 {
		return ""
	}
	// <service>.<namespace>.svc, not the fully qualified name: a cluster with
	// a DNS domain other than cluster.local resolves this through the pod's
	// search path, and the serving certificate names it either way.
	routeHost := a2aNATSRoutesName(agent) + "." + agent.Namespace + ".svc"
	return `
cluster {
  name: ` + a2aNATSName(agent) + `
  port: ` + strconv.Itoa(a2aNATSRoutePort) + `
  # One route per peer, not nats-server's default pool of three. Each pooled
  # connection carries a share of the accounts' interest, and a restarted
  # server can come back with some of its pool to a peer missing (measured on
  # 2.10.29: two of four connections, and the APP account's interest on a
  # missing one), so a client on that server gets "no responders" for every
  # stream led by the peer until the next restart. A single route per peer
  # carries every account; this bus's traffic needs no more.
  pool_size: -1
  routes: [
    "nats-route://` + routeHost + `:` + strconv.Itoa(a2aNATSRoutePort) + `"
  ]
  tls {
    cert_file: "` + a2aNATSTLSMountDir + `/` + a2aNATSTLSCertKey + `"
    key_file: "` + a2aNATSTLSMountDir + `/` + a2aNATSTLSKeyKey + `"
    ca_file: "` + a2aNATSTLSMountDir + `/` + a2aNATSTLSCAKey + `"
    verify: true
  }
}
`
}

// a2aNATSRoutesName is the headless Service the cluster routes dial.
func a2aNATSRoutesName(agent *agentv1alpha1.PlatformAgent) string {
	return a2aNATSName(agent) + "-routes"
}

// buildA2ANATSConfigSecret renders nats.conf with the real credentials from
// the creds Secret. This Secret's Data is the one place the passwords are
// meant to appear; a2aConfigRolloutHash covers the rest of the render.
func buildA2ANATSConfigSecret(agent *agentv1alpha1.PlatformAgent, creds *corev1.Secret, keys *a2aCalloutKeys, profiles []string) *corev1.Secret {
	conf := renderA2ANATSConf(agent, func(key string) string { return string(creds.Data[key]) }, keys, profiles)

	secret := &corev1.Secret{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Secret"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aNATSConfigSecretName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "nats-config"),
		},
		Data: map[string][]byte{a2aNATSConfKey: []byte(conf)},
	}
	// The profiles this config carries, for the single server's loaded set
	// (a2aServerLoadedProfiles).
	secret.Annotations = map[string]string{a2aConfigProfilesAnnotation: encodeA2AConfigProfiles(profiles)}
	return secret
}

// a2aConfigRolloutHash is the digest that rides the StatefulSet pod template
// so a changed bus config reaches a running server: the config Secret updates
// in place, but the nats container only reads it at boot.
//
// It is deliberately NOT a digest of the rendered nats.conf. That file carries
// all five NATS passwords, so hashing it put a truncated digest of the
// credentials in an annotation anyone who can get the StatefulSet can read —
// harmless against 32 random hex characters, an offline target the day a
// password is hand-set, and CodeQL alert 27 (go/weak-sensitive-data-hashing).
//
// Instead it covers the conf rendered with a placeholder in each password's
// place, plus the creds Secret's resourceVersion. Both halves are load-bearing:
// the placeholder render tracks every non-secret byte, so a config change still
// rolls the bus, and the resourceVersion tracks a credential rotation, which
// ensureA2ACredsSecret performs as an Update on the existing Secret — the UID
// would not move, which is why this is the resourceVersion.
//
// Two things that costs, both accepted rather than overlooked:
//
// The hash is no longer content-addressed. resourceVersion moves on ANY
// accepted write to the creds Secret, so labelling it by hand, a policy
// controller stamping the namespace, or a restore that renumbers the namespace
// rolls the single-replica bus once with nothing the server reads having
// changed — clients reconnect, and JetStream state lives on the PV. An unkeyed
// digest of the password bytes would ignore metadata churn but is the alert
// this function exists to close, so the spurious roll is the price of not
// hashing the credential. secretEnvHash (platformagent_secret_hash.go) has
// since shown a third way — an HMAC over the values keyed by the Secret's UID,
// which ignores metadata churn without an unkeyed digest — and moving this
// function onto it is a separate change: it alters when the bus rolls under
// mode: next and needs its own live test.
//
// And the rotation it notices rolls the bus, not the bus's clients. This hash
// rides the NATS pod template alone; the gateway Deployment takes its password
// through valueFrom.secretKeyRef, which a running pod does not re-read. The
// gateway is covered separately: its pod template carries the secret-env digest
// (stampSecretEnvHash in reconcileA2A), which moves when its password's value
// does, within secretEnvReprobeInterval. The provision Job holds no password: it
// authenticates with its projected bus token (a2aBusTokenVolumeSource).
//
// The serving certificate's fingerprint is the third input, for the same
// reason as the conf: nats-server reads its certificate at boot, so a renewed
// one that the kubelet has already written into the mounted directory is not
// served until the pod restarts. A renewal rolls the bus once a year; the
// bus pod's reloader would also apply it in place, but the hash still rolls.
//
// The gateway's per-profile deny is left out (renderA2ANATSConf with no
// profiles) on every server count: the config Secret carries it, each
// server's reloader applies it, and planA2ABusReload confirms it server by
// server, so a profile change restarts no server and rolls no cluster.
func a2aConfigRolloutHash(agent *agentv1alpha1.PlatformAgent, creds *corev1.Secret, keys *a2aCalloutKeys, servingFingerprint string) string {
	redacted := renderA2ANATSConf(agent, func(key string) string {
		return fmt.Sprintf(a2aConfigHashPlaceholder, key)
	}, keys, nil)
	sum := sha256.Sum256([]byte(redacted + a2aConfigHashRotationSeparator + creds.ResourceVersion +
		a2aConfigHashRotationSeparator + servingFingerprint))
	return hex.EncodeToString(sum[:])[:a2aConfigHashLength]
}

// buildA2ANATSStatefulSet renders the bus. confHash comes from
// a2aConfigRolloutHash and rides the pod template — the agent Deployment's
// config-hash mechanism — so a changed render rolls the server instead of
// silently diverging from it.
// a2aConfigHashAnnotation carries the bus's config hash on its pod template.
const a2aConfigHashAnnotation = "kubeagents.x-k8s.io/a2a-config-hash"

// a2aNATSDataClaim is the StatefulSet's volumeClaimTemplate name. The claims the
// controller stamps out are "<this>-<sts>-<ordinal>" (a2aNATSDataClaimName),
// which handleDeletion reaps by name -- so a rename here that is not matched
// there turns the reap into a silent no-op and leaks the PVs on every CR
// deletion. One spelling, both sites.

const a2aNATSDataClaim = "data"

// a2aNATSServerContainer is the bus pod's server container, the one the
// version guard reads and sets the image of.
const a2aNATSServerContainer = "nats"

// a2aNATSStoreDir is where the bus's claim is mounted and JetStream keeps its
// store (nats.conf's store_dir).
const a2aNATSStoreDir = "/data"

// a2aNATSStaleMetaContainer is the init container a one-server bus starts
// with. A server that ran in a three-server cluster keeps the cluster's
// metadata (the meta group and its raft groups) under
// <store_dir>/jetstream/<system_account>/_js_, and goes on keeping it while
// it runs alone. Clustered again later, it brings that metadata back and with
// it streams that no longer exist, which then outvote the ones a restore has
// just put back. Reproduced on nats-server 2.10, 2.12, 2.14 and 2.15. A
// server running alone never reads that directory, so removing it is safe,
// and the step removes exactly that directory and nothing else:
//
//   - rendered only on a one-server bus (a three-server one needs it);
//   - only on ordinal 0, the expected pod name compared exactly;
//   - the path is built from the store_dir and system_account nats.conf
//     renders, with globbing off (set -f), and a symbolic link anywhere on it is refused
//     (nats-server never writes one there), failing the pod rather than
//     following it;
//   - it logs the path and size it removes;
//   - it mounts only the claim, carries no credential and makes no network
//     call, and runs as the server does with a read-only root.
const a2aNATSStaleMetaContainer = "stale-cluster-meta"

// a2aNATSStaleMetaScript is the step's script. Its arguments are the store
// directory, the system account and the one pod name it acts on.
const a2aNATSStaleMetaScript = `set -euf
store="$1"
account="$2"
only="$3"
target="$store/jetstream/$account/_js_"
if [ "${POD_NAME:-}" != "$only" ]; then
  echo "stale-cluster-meta: ${POD_NAME:-this pod} is not $only; leaving $target alone"
  exit 0
fi
for p in "$store" "$store/jetstream" "$store/jetstream/$account" "$target"; do
  if [ -L "$p" ]; then
    echo "stale-cluster-meta: $p is a symbolic link, which nats-server never writes; refusing to touch the store" >&2
    exit 1
  fi
done
if [ ! -e "$target" ]; then
  echo "stale-cluster-meta: $target is absent; nothing to remove"
  exit 0
fi
if [ ! -d "$target" ]; then
  echo "stale-cluster-meta: $target is not a directory; refusing to touch the store" >&2
  exit 1
fi
size="$(du -sk "$target" | cut -f1)"
echo "stale-cluster-meta: removing $target (${size} KiB), the cluster metadata this server kept from a three-server bus"
rm -rf -- "$target"
echo "stale-cluster-meta: removed $target"
`

// a2aNATSInitContainers is the bus pods' init step: the stale-metadata
// removal on a one-server bus, nothing on a three-server one.
func a2aNATSInitContainers(statefulSet string, replicas int) []corev1.Container {
	if replicas != 1 {
		return nil
	}
	return []corev1.Container{buildA2ANATSStaleMetaContainer(statefulSet)}
}

// buildA2ANATSStaleMetaContainer renders the step for the StatefulSet's
// ordinal-0 pod.
func buildA2ANATSStaleMetaContainer(statefulSet string) corev1.Container {
	return corev1.Container{
		Name:    a2aNATSStaleMetaContainer,
		Image:   a2aNATSImage(),
		Command: []string{"sh", "-c", a2aNATSStaleMetaScript, a2aNATSStaleMetaContainer, a2aNATSStoreDir, a2aAccountSys, statefulSet + "-0"},
		Env: []corev1.EnvVar{{
			Name:      "POD_NAME",
			ValueFrom: &corev1.EnvVarSource{FieldRef: &corev1.ObjectFieldSelector{FieldPath: "metadata.name"}},
		}},
		VolumeMounts:    []corev1.VolumeMount{{Name: a2aNATSDataClaim, MountPath: a2aNATSStoreDir}},
		SecurityContext: hardenedSecurityContext(),
		Resources:       a2aResources(a2aNATSStaleMetaCPU, a2aNATSStaleMetaMemory, a2aNATSStaleMetaCPU, a2aNATSStaleMetaMemory),
	}
}

const (
	// a2aNATSStartupScript migrates an existing single-node (R1) JetStream store
	// directory from /data/jetstream/APP to /data/jetstream/TRUSTED on upgrade
	// before starting nats-server, preserving streams and KV buckets across the
	// account split. On a single-node server, stream and consumer metadata live
	// under <store>/jetstream/<account>/streams/ with no SYS/_js_/ Raft metadata
	// group, so moving the account directory relocates the store cleanly.
	// When both directories exist (a rollback that skipped moving the store
	// back), it starts on TRUSTED, leaves APP in place and says so. A
	// three-server bus never has an APP directory: the account split ships
	// before the bus can run three servers, so every cluster's store starts
	// on TRUSTED and the move is a no-op there.
	a2aNATSStartupScript = "if [ -d /data/jetstream/APP ] && [ ! -e /data/jetstream/TRUSTED ]; then mv /data/jetstream/APP /data/jetstream/TRUSTED; " +
		"elif [ -d /data/jetstream/APP ]; then echo 'both /data/jetstream/APP and /data/jetstream/TRUSTED exist: starting on TRUSTED, APP left in place' >&2; fi && " +
		"exec nats-server -c /etc/nats/nats.conf"
)

// a2aNATSMaxReplicas is the most servers the bus can run (the busReplicas
// enum's top value), and so the ordinals handleDeletion reaps claims for.
const a2aNATSMaxReplicas = 3

// deleteA2ANATSStatefulSetFirst marks the bus StatefulSet this agent
// controls for deletion, in the foreground so its pods go with it, and
// reports whether the claim reap has to wait a pass: claims reaped while the
// StatefulSet still creates pods would be recreated with them
// (handleDeletion). Once the StatefulSet carries a deletion timestamp its
// controller creates no pod, and so no claim, and each claim's protection
// finalizer holds it until its pod exits; so the reap waits for the mark,
// not for the pods, and a pod stuck terminating on a lost node holds
// nothing. Read uncached, so a StatefulSet created moments before the CR's
// deletion isn't missed. A StatefulSet of that name the agent doesn't
// control isn't its to delete, and doesn't hold the reap.
func (r *PlatformAgentReconciler) deleteA2ANATSStatefulSetFirst(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	sts := &appsv1.StatefulSet{}
	if err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aNATSName(agent)}, sts); err != nil {
		return false, client.IgnoreNotFound(err)
	}
	if !metav1.IsControlledBy(sts, agent) || !sts.DeletionTimestamp.IsZero() {
		return false, nil
	}
	if err := r.Delete(ctx, sts, client.PropagationPolicy(metav1.DeletePropagationForeground)); client.IgnoreNotFound(err) != nil {
		return false, fmt.Errorf("deleting the A2A bus StatefulSet before its claims: %w", err)
	}
	return true, nil
}

// a2aNATSDataClaimName is the claim the StatefulSet controller creates for
// the server at ordinal.
func a2aNATSDataClaimName(agent *agentv1alpha1.PlatformAgent, ordinal int) string {
	return a2aNATSDataClaim + "-" + a2aNATSName(agent) + "-" + strconv.Itoa(ordinal)
}

// a2aProvisionResources adds the provision container's ephemeral-storage
// request and equal limit, for the tmp emptyDir it writes
// (a2aProvisionTmpSizeLimit), to its CPU and memory.
func a2aProvisionResources() corev1.ResourceRequirements {
	resources := a2aResources(a2aProvisionCPURequest, a2aProvisionMemoryRequest, a2aProvisionCPULimit, a2aProvisionMemoryLimit)
	resources.Requests[corev1.ResourceEphemeralStorage] = resource.MustParse(a2aProvisionEphemeralRequest)
	resources.Limits[corev1.ResourceEphemeralStorage] = resource.MustParse(a2aProvisionEphemeralRequest)
	return resources
}

// a2aResources builds the requests-and-limits block from the constants above.
func a2aResources(cpuRequest, memoryRequest, cpuLimit, memoryLimit string) corev1.ResourceRequirements {
	return corev1.ResourceRequirements{
		Requests: corev1.ResourceList{
			corev1.ResourceCPU:    resource.MustParse(cpuRequest),
			corev1.ResourceMemory: resource.MustParse(memoryRequest),
		},
		Limits: corev1.ResourceList{
			corev1.ResourceCPU:    resource.MustParse(cpuLimit),
			corev1.ResourceMemory: resource.MustParse(memoryLimit),
		},
	}
}

func buildA2ANATSStatefulSet(agent *agentv1alpha1.PlatformAgent, confHash string) *appsv1.StatefulSet {
	name := a2aNATSName(agent)
	replicas := a2aNATSReplicas(agent)
	labels := a2aLabels(agent, "nats")
	selector := map[string]string{"app": name}
	podLabels := map[string]string{"app": name}
	for k, v := range labels {
		podLabels[k] = v
	}

	sts := &appsv1.StatefulSet{
		TypeMeta:   metav1.TypeMeta{APIVersion: "apps/v1", Kind: "StatefulSet"},
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: labels},
		Spec: appsv1.StatefulSetSpec{
			// ServiceName stays the client Service, which is ClusterIP and so
			// gives the pods no per-pod DNS names. The cluster routes do not
			// need them: they dial the headless routes Service
			// (buildA2ANATSRoutesService) and learn their peers from it. The
			// field is immutable, so moving it to a headless Service would
			// mean deleting and recreating every existing install's
			// StatefulSet; routing through a second Service avoids that.
			ServiceName: name,
			Replicas:    ptr.To(int32(replicas)), // #nosec G115 -- a2aNATSReplicas returns 1 or 3
			// A rolled server is Ready once JetStream is enabled on it (the
			// readiness probe below), before its stream replicas have caught
			// up. Holding the next roll for this long is an allowance for
			// that, not a guarantee: a stream that takes longer to catch up
			// has its writes stall while a second of its replicas restarts,
			// until it does. Raft quorum keeps it from losing data either way.
			MinReadySeconds: a2aNATSMinReadySeconds(replicas),
			Selector:        &metav1.LabelSelector{MatchLabels: selector},
			// Claims are kept on a scale-down and on StatefulSet deletion: a
			// maintenance scale to 0 and back
			// finds the bus where it left it, and handleDeletion reaps them
			// with the CR. Only a conversion, which the gate keeps closed in
			// this release, would want a scale-down to delete them (a later
			// return to three servers would otherwise find the old cluster's
			// state); #4225 changes WhenScaled when it opens that path.
			PersistentVolumeClaimRetentionPolicy: &appsv1.StatefulSetPersistentVolumeClaimRetentionPolicy{
				WhenScaled:  appsv1.RetainPersistentVolumeClaimRetentionPolicyType,
				WhenDeleted: appsv1.RetainPersistentVolumeClaimRetentionPolicyType,
			},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{
					Labels:      podLabels,
					Annotations: map[string]string{a2aConfigHashAnnotation: confHash},
				},
				Spec: corev1.PodSpec{
					ImagePullSecrets:             resolveImagePullSecrets(agent.Spec.Deployment),
					AutomountServiceAccountToken: ptr.To(false),
					// The reloader signals nats-server by PID.
					ShareProcessNamespace: ptr.To(true),
					SecurityContext: &corev1.PodSecurityContext{
						RunAsNonRoot:   ptr.To(true),
						RunAsUser:      ptr.To(int64(1000)),
						FSGroup:        ptr.To(int64(1000)),
						SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
					},
					// Lame duck has to finish inside this, with room for the
					// preStop signal to land first; a single server keeps the
					// default (a2aNATSTerminationGrace).
					TerminationGracePeriodSeconds: a2aNATSTerminationGrace(replicas),
					TopologySpreadConstraints:     a2aNATSTopologySpread(selector, replicas),
					InitContainers:                a2aNATSInitContainers(name, replicas),
					Containers: a2aNATSContainers(corev1.Container{
						Name:    a2aNATSServerContainer,
						Image:   a2aNATSImage(),
						Command: []string{"/bin/sh", "-c", a2aNATSStartupScript},
						// server_name in nats.conf is $POD_NAME: every server
						// in a JetStream cluster needs its own, and the pod
						// name is the one that is stable across restarts.
						Env: []corev1.EnvVar{{
							Name:      "POD_NAME",
							ValueFrom: &corev1.EnvVarSource{FieldRef: &corev1.ObjectFieldSelector{FieldPath: "metadata.name"}},
						}},
						Ports: a2aNATSContainerPorts(replicas),
						// Lame duck on the way out, on a cluster only
						// (a2aNATSLifecycle).
						Lifecycle: a2aNATSLifecycle(replicas),
						VolumeMounts: []corev1.VolumeMount{
							{Name: "config", MountPath: a2aNATSConfMountDir, ReadOnly: true},
							{Name: a2aNATSTLSVolume, MountPath: a2aNATSTLSMountDir, ReadOnly: true},
							{Name: a2aNATSDataClaim, MountPath: a2aNATSStoreDir},
							{Name: a2aNATSPIDVolume, MountPath: a2aNATSPIDMountDir},
						},
						SecurityContext: hardenedSecurityContext(),
						Resources:       a2aResources(a2aNATSCPURequest, a2aNATSMemoryRequest, a2aNATSCPULimit, a2aNATSMemoryLimit),
						ReadinessProbe: &corev1.Probe{
							ProbeHandler: corev1.ProbeHandler{
								HTTPGet: &corev1.HTTPGetAction{Path: a2aNATSReadinessPath(replicas), Port: intstr.FromString("monitor")},
							},
						},
					}),
					Volumes: []corev1.Volume{{
						Name:         a2aNATSPIDVolume,
						VolumeSource: a2aNATSPIDVolumeSource(),
					}, {
						Name: "config",
						VolumeSource: corev1.VolumeSource{
							Secret: &corev1.SecretVolumeSource{SecretName: a2aNATSConfigSecretName(agent)},
						},
					}, {
						Name: a2aNATSTLSVolume,
						VolumeSource: corev1.VolumeSource{
							Secret: &corev1.SecretVolumeSource{SecretName: agentv1alpha1.A2ANATSTLSSecretName(agent.Name)},
						},
					}},
				},
			},
			VolumeClaimTemplates: []corev1.PersistentVolumeClaim{{
				// The labels ride to the PVC the StatefulSet controller
				// stamps out, which is what lets handleDeletion verify the
				// claim is this render's before deleting it — a template PVC
				// carries no owner reference, so the instance label is the
				// only ownership signal it has.
				ObjectMeta: metav1.ObjectMeta{Name: a2aNATSDataClaim, Labels: a2aLabels(agent, "nats")},
				Spec: corev1.PersistentVolumeClaimSpec{
					AccessModes: []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
					Resources: corev1.VolumeResourceRequirements{
						Requests: corev1.ResourceList{corev1.ResourceStorage: resource.MustParse("40Gi")},
					},
				},
			}},
		},
	}
	if busMigrationFreezeConfigured(agent) {
		// The restart into the bus migration's write freeze, which the
		// Freezing phase waits for by this annotation.
		sts.Spec.Template.Annotations[a2aBusFreezeAnnotation] = agent.Status.BusMigration.RunID
	}
	return sts
}

func buildA2ANATSService(agent *agentv1alpha1.PlatformAgent) *corev1.Service {
	name := a2aNATSName(agent)
	return &corev1.Service{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "Service"},
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: a2aLabels(agent, "nats")},
		Spec: corev1.ServiceSpec{
			Selector: map[string]string{"app": name},
			Ports: []corev1.ServicePort{
				{Name: "client", Port: a2aNATSClientPort},
				{Name: "monitor", Port: a2aNATSMonitorPort},
			},
		},
	}
}

// buildA2ANATSRoutesService is the headless Service the cluster routes dial
// (renderA2ANATSCluster): no ClusterIP, so its name resolves to every
// server's pod IP rather than to one virtual IP that would balance a route
// onto whichever server it liked, including the one dialling.
//
// PublishNotReadyAddresses, because a server reports ready only once it
// serves, and on a new cluster it cannot serve JetStream until it has met
// its peers: publishing only ready addresses would keep the first server
// from finding the second. Port 6222 only; clients use the client Service.
func buildA2ANATSRoutesService(agent *agentv1alpha1.PlatformAgent) *corev1.Service {
	return &corev1.Service{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "Service"},
		ObjectMeta: metav1.ObjectMeta{Name: a2aNATSRoutesName(agent), Namespace: agent.Namespace, Labels: a2aLabels(agent, "nats")},
		Spec: corev1.ServiceSpec{
			ClusterIP:                corev1.ClusterIPNone,
			PublishNotReadyAddresses: true,
			Selector:                 map[string]string{"app": a2aNATSName(agent)},
			Ports:                    []corev1.ServicePort{{Name: "cluster", Port: a2aNATSRoutePort}},
		},
	}
}

// buildA2ANATSPDB keeps an eviction from taking more than one server of a
// multi-server bus at a time: with two of three left, the cluster keeps its
// JetStream quorum and every R3 stream keeps a leader.
//
// maxUnavailable 1, not 0. A budget that allows no eviction holds every node
// drain and upgrade, and every install would trip the obtainability audit's
// own blocking-pdb finding (obtainability_audit_sop.md §3.4); #3274 has the
// argument. UnhealthyPodEvictionPolicy AlwaysAllow for the callout's reason
// (buildA2ACalloutPDB): a server that is Running and not Ready is not
// serving, and holding a drain to protect it protects nothing.
//
// Not rendered for a single server, where it could only allow the one
// eviction or block every drain.
func buildA2ANATSPDB(agent *agentv1alpha1.PlatformAgent) *policyv1.PodDisruptionBudget {
	return &policyv1.PodDisruptionBudget{
		TypeMeta:   metav1.TypeMeta{APIVersion: "policy/v1", Kind: "PodDisruptionBudget"},
		ObjectMeta: metav1.ObjectMeta{Name: a2aNATSName(agent), Namespace: agent.Namespace, Labels: a2aLabels(agent, "nats")},
		Spec: policyv1.PodDisruptionBudgetSpec{
			MaxUnavailable:             ptr.To(intstr.FromInt32(1)),
			Selector:                   &metav1.LabelSelector{MatchLabels: map[string]string{"app": a2aNATSName(agent)}},
			UnhealthyPodEvictionPolicy: ptr.To(policyv1.AlwaysAllow),
		},
	}
}

// a2aSessionComponent is the label value the gateway's spawner stamps on every
// session pod it creates, paired with part-of: a2aPartOf under the STANDARD
// app.kubernetes.io/component key (the spawner is a client of the cluster, not
// the operator, so it uses the standard key; operator-rendered pieces carry
// a2aComponentLabel). Everything that selects session pods must agree on this
// pair: the bus fence's session peer, the session fence's own podSelector,
// the broker fence's session peer under the session pods' cluster view, and the
// gateway's session cap and sweeper, which count and list pods by it. The
// operator's selectors all come from a2aSessionPodSelector so they cannot
// drift apart.
const a2aSessionComponent = "a2a-session"

// a2aSessionPodSelector is the one spelling of "a session pod" the operator's
// NetworkPolicies select on. A fresh map per call: callers hand it to a
// LabelSelector that the API machinery may mutate.
func a2aSessionPodSelector() map[string]string {
	return map[string]string{
		labelPartOf:                   a2aPartOf,
		"app.kubernetes.io/component": a2aSessionComponent,
	}
}

func a2aNATSNetpolName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-nats-netpol"
}

func a2aSessionNetpolName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-session-netpol"
}

// buildA2ASessionNetworkPolicy fences the pods the gateway spawns. Nothing
// selected them before this policy, so a session pod's egress was open while
// the agent pod it works for was fenced by buildAgentEgressNetworkPolicy —
// the delegation path was the way around the agent's own allowlist.
//
// Deny-by-default with three destinations, which is the whole of a worker's
// job description (plus a fourth, the credential broker on its one port, only
// under the session pods' cluster view; see the rule at the end):
//
//	DNS       — name resolution for the two peers below, same peer set the
//	            agent's egress policy uses so the two cannot drift on what DNS
//	            means.
//	NATS 4222 — the bus, by pod label rather than CIDR: a pod IP does not
//	            survive a restart and a policy pinned to one stops matching
//	            silently.
//	LiteLLM   — the model path. Ports 80/4000/8080 for the reason
//	            buildAgentEgressNetworkPolicy's LiteLLM rule states: a Pod
//	            selector matches after the ClusterIP translation, so the port
//	            that must be granted is the container's.
//
// There is no API-server rule, no 443 and no metadata rule beyond DNS, and the
// reason changed with per-session credentials without the policy changing.
//
// A session pod now DOES carry a ServiceAccount and a Kubernetes token — the
// projected bus token, audience-bound to the bus and bound by the kubelet to
// this pod. What it does not carry is a route to the API server, and this
// policy is what withholds it. The kubelet delivers the token through the
// volume, so the credential arrives without the pod ever dialling anything;
// AutomountServiceAccountToken stays false in spawn.go so no second,
// default-audience token rides along; and the session ServiceAccount holds no
// RBAC and no Workload Identity annotation, so the token would buy nothing
// even if a route existed. Three independent reasons, which is deliberate:
// this is the pod that executes model output.
//
// A worker that needs the internet is a design change, not a policy widening:
// the broker and kube-proxy rules below are the only admitted widenings,
// flag-gated, and they reach pods that authenticate the caller rather than the
// internet.
//
// PolicyTypes carries Ingress with no rules on purpose: nothing dials a
// session pod, so a listener in a worker is an accident and an accident should
// be unreachable. kubectl exec and logs ride the kubelet API rather than the
// pod network, so debugging is unaffected.
func buildA2ASessionNetworkPolicy(agent *agentv1alpha1.PlatformAgent, dnsClusterIPs []string) *networkingv1.NetworkPolicy {
	// clusterDNSPeers is the one definition of "DNS" this package has — the
	// gateway policy and the shell sandbox's policy already share it, and
	// sharing it here is what keeps a correction from landing on two of the
	// three. Its own comment argues each peer; the part that matters for a
	// session pod is that port 53 to the Cloud DNS resolver address reaches
	// no credential, because the token API is on :80 pre-NAT and :988
	// post-NAT and the only rule below naming 80 is LiteLLM's, whose peer is
	// a Pod selector that no link-local address matches.
	dnsPeers := clusterDNSPeers(dnsClusterIPs)

	egress := []networkingv1.NetworkPolicyEgressRule{
		{
			Ports: []networkingv1.NetworkPolicyPort{udpPort(a2aDNSPort), tcpPort(a2aDNSPort)},
			To:    dnsPeers,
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
			Ports: []networkingv1.NetworkPolicyPort{
				tcpPort(a2aLiteLLMServicePort),
				tcpPort(a2aLiteLLMUpstreamPort),
				tcpPort(a2aLiteLLMContainerPort),
			},
			To: []networkingv1.NetworkPolicyPeer{
				namespacedPodPeer(agent.Namespace, map[string]string{"app": "litellm"}),
			},
		},
	}
	if a2aSessionClusterViewEnabled(agent) {
		// The credential broker (and its exec tier while it renders) for gcloud,
		// plus kube-proxy for kubectl, under the session pods' cluster view. Both
		// authenticate the session pod's projected token.
		to := []networkingv1.NetworkPolicyPeer{namespacedPodPeer(agent.Namespace, credentialProxySelector(agent))}
		if credentialProxyExecTierEnabled(agent) {
			to = append(to, namespacedPodPeer(agent.Namespace, credentialProxyExecTierSelector(agent)))
		}
		egress = append(egress,
			networkingv1.NetworkPolicyEgressRule{
				Ports: []networkingv1.NetworkPolicyPort{tcpPort(credentialProxyPort)},
				To:    to,
			},
			networkingv1.NetworkPolicyEgressRule{
				Ports: []networkingv1.NetworkPolicyPort{tcpPort(kubeProxyPort)},
				To:    []networkingv1.NetworkPolicyPeer{namespacedPodPeer(agent.Namespace, kubeProxySelector(agent))},
			},
		)
	}

	return &networkingv1.NetworkPolicy{
		TypeMeta: metav1.TypeMeta{APIVersion: "networking.k8s.io/v1", Kind: "NetworkPolicy"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aSessionNetpolName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "session-netpol"),
		},
		Spec: networkingv1.NetworkPolicySpec{
			// No instance label, unlike the rest of what the operator
			// renders, because the spawner stamps none — the selector can
			// only name what the pods carry. The webhook admits one
			// PlatformAgent per cluster, so two agents' session pods never
			// share a namespace; were that rule ever relaxed, each agent's
			// fence would select the other's pods too, and what would then
			// separate them is the bus grants at auth and, under the session
			// pods' cluster view, the broker's CREDENTIAL_PROXY_ALLOWED_CALLERS
			// and session-callers binding — not this selector.
			PodSelector: metav1.LabelSelector{
				MatchLabels: a2aSessionPodSelector(),
			},
			PolicyTypes: []networkingv1.PolicyType{
				networkingv1.PolicyTypeIngress,
				networkingv1.PolicyTypeEgress,
			},
			Egress: egress,
		},
	}
}

// buildA2ANATSNetworkPolicy governs ingress to the NATS pod. Without it every
// pod in the cluster reaches 4222/8222 while the deny-by-default bus
// grants do the real refusing; with it the network layer agrees with the
// grants: 4222 from exactly the enumerated bus clients (and every pod in the
// AgentProfile namespace, once that namespace's own fence is in place), the
// exporter sidecar's a2aNATSMetricsPort from the
// managed-Prometheus collector's namespace and the operator's own pod (the
// bus-stream check), nothing else.
//
// 8222 (monitor) gets one peer, the operator's own pod, which reads it for
// more than reloads:
//   - /varz by pod IP, for config_load_time to confirm a config reload
//     (planA2ABusReload) and for each server's running version
//     (readA2ABusRunningVersions);
//   - /jsz by pod IP, for the meta-group checks (checkA2ABusMeta before the
//     provision Job, pollBusMeta after it) and the version walk's gate
//     (readA2ABusWalkGate);
//   - /jsz?streams=true by pod IP, for each server's stream replicas
//     (repairBusMeta, readA2ABusWalkGate);
//   - /jsz?streams=true&config=true by the Service name, for the bus
//     migration, a reshape and the session cap (a2aBusStreamState).
//
// The deployment spec covers the port in its "Transport encryption" section.
// It's the same peer 4222 admits, and nothing else on the pod network reaches
// the port. The kubelet's readiness probe enters from the node, which
// NetworkPolicy does not govern (Dataplane V2 exempts host-local traffic),
// and the exporter sidecar (a2aNATSExporterContainer) reads it over the
// pod's loopback. A scrape reaches the exporter's port instead, which serves
// the derived series and nothing of the monitor's own endpoints. With no
// operator peer (a2aOperatorNATSPeers) there is no 8222 rule, and none of
// those reads can reach the port; for a reload, that means the operator
// restarts the bus pod instead of confirming it.

func buildA2ANATSNetworkPolicy(agent *agentv1alpha1.PlatformAgent) *networkingv1.NetworkPolicy {
	tcp := corev1.ProtocolTCP

	policy := &networkingv1.NetworkPolicy{
		TypeMeta: metav1.TypeMeta{APIVersion: "networking.k8s.io/v1", Kind: "NetworkPolicy"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aNATSNetpolName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "nats-netpol"),
		},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{
				MatchLabels: map[string]string{"app": a2aNATSName(agent)},
			},
			PolicyTypes: []networkingv1.PolicyType{networkingv1.PolicyTypeIngress},
			Ingress: []networkingv1.NetworkPolicyIngressRule{{
				Ports: []networkingv1.NetworkPolicyPort{
					{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(a2aNATSClientPort))},
				},
				From: append([]networkingv1.NetworkPolicyPeer{
					// The auth callout, FIRST, and the ordering is the
					// point rather than tidiness.
					//
					// The callout is itself a bus client: it subscribes
					// to $SYS.REQ.USER.AUTH from its own AUTH account -
					// the subject name is not the system account - and
					// answers every connection attempt. So it sits
					// ON the connection path, and a fence that does not
					// name it refuses the one peer every new connection
					// depends on. Nothing looks broken when that
					// happens — established connections are already
					// authorized and keep working, so the bus stays up,
					// serves traffic, and silently accepts no new
					// client until something tries to connect and hangs.
					// That is why this peer and the callout itself have
					// to land in one change: arming the callout against
					// a fence that predates it takes the fabric dark to
					// new work.
					//
					// The same rule is owed to the peers that arm later.
					// The audit exporter and the janitor each add one
					// when they exist; the metrics scrape needs none, as
					// it reads the monitor port over loopback. The NATS
					// servers' own route peer, on 6222, is a separate rule
					// (a2aNATSRouteIngress): a multi-server bus's servers
					// dial each other, and a fence without it means the
					// cluster never forms.
					{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
						"app": a2aCalloutName(agent),
					}}},
					// The agent pod — a bridge sidecar declared on
					// spec.deployment.sidecars rides this selector too.
					{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
						"app": agent.Name + "-gateway",
					}}},
					// The A2A gateway.
					{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
						"app": a2aGatewayName(agent),
					}}},
					// The capability verifier. It is a bus client like
					// any other, and a fence that does not name it refuses
					// the one peer every task's authorization depends on —
					// which surfaces as every submission being rejected, not
					// as a network error, because the executor fails closed.
					{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
						"app": a2aVerifierName(agent),
					}}},
					// The dispatcher, rendered only when the operator has its
					// image; a peer that selects no pod admits nothing, so it
					// is here either way.
					{PodSelector: &metav1.LabelSelector{MatchLabels: a2aDispatcherPodSelector(agent)}},
					// Session pods, by the spawner's labels (see
					// a2aSessionComponent above).
					{PodSelector: &metav1.LabelSelector{MatchLabels: a2aSessionPodSelector()}},
					// The credential broker, whose revocation process
					// subscribes to session turn ends when it verifies
					// session credentials
					// (credential_proxy_session_revocations.go). Here
					// either way: reaching the port grants nothing without
					// the token its grant is keyed on.
					{PodSelector: &metav1.LabelSelector{MatchLabels: credentialProxySelector(agent)}},
					// The provision Job's pods.
					{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
						labelPartOf:       a2aPartOf,
						a2aComponentLabel: "provision",
					}}},
					// The session-state compact Job's pods, the
					// kv-compact principal on an hourly schedule
					// (platformagent_a2a_kv_compact.go).
					{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
						labelPartOf:       a2aPartOf,
						a2aComponentLabel: a2aKVCompactComponent,
					}}},
					// The bus migration's Jobs and pods
					// (platformagent_a2a_bus_migration.go). Reaching the port
					// grants nothing: each authenticates as its run's
					// identity, and the hashing pod holds no credential.
					{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
						labelPartOf:       a2aPartOf,
						a2aComponentLabel: busMigrationComponent,
					}}},
					// The cap bucket's age raise Job
					// (platformagent_a2a_cap_raise.go), which authenticates
					// as its run's identity.
					{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
						labelPartOf:       a2aPartOf,
						a2aComponentLabel: capRaiseComponent,
					}}},
					// Seed tooling: hand-applied, not a render, but a
					// legitimate bus client whose re-run must refuse at auth
					// if anything, not hang at the dial.
					{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
						labelPartOf:       a2aPartOf,
						a2aComponentLabel: "seed",
					}}},
					// Profile pods: every pod in the profile namespace,
					// whose own fence keeps them to the bus, LiteLLM and
					// DNS (agentprofile_namespace.go).
					profileNamespacePeer(agent),
					// The MCP server and OKF curator, under their flags.
				}, append(append(a2aOperatorNATSPeers(), a2aMCPNATSPeers(agent)...), a2aCuratorNATSPeers(agent)...)...),
			}, {
				// The exporter sidecar's port from the managed-Prometheus
				// collector's namespace, the shape of the A2A gateway's
				// metrics rule (buildA2AGatewayNetworkPolicy), and from the
				// operator's own pod (below).
				// The exporter reads 8222 over loopback, so this rule is
				// what the scrape needs, and the collector gets nothing on
				// 8222, whose one peer is the operator's
				// (buildA2ANATSNetworkPolicy lists what it reads there).
				// The operator's own pod is the other peer here: the
				// bus-stream check reads the stream list on this port
				// (BusStreamPoller).
				Ports: []networkingv1.NetworkPolicyPort{tcpPort(a2aNATSMetricsPort)},
				From: append([]networkingv1.NetworkPolicyPeer{{
					NamespaceSelector: &metav1.LabelSelector{
						MatchLabels: map[string]string{labelMetadataName: gmpNamespace},
					},
				}}, a2aOperatorNATSPeers()...),
			}},
		},
	}
	if operator := a2aOperatorNATSPeers(); len(operator) > 0 {
		policy.Spec.Ingress = append(policy.Spec.Ingress, networkingv1.NetworkPolicyIngressRule{
			Ports: []networkingv1.NetworkPolicyPort{
				{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(a2aNATSMonitorPort))},
			},
			From: operator,
		})
	}
	policy.Spec.Ingress = append(policy.Spec.Ingress, a2aNATSRouteIngress(agent)...)
	if peer, ok := webConsoleBusPeer(agent); ok {
		policy.Spec.Ingress = append(policy.Spec.Ingress, networkingv1.NetworkPolicyIngressRule{
			Ports: []networkingv1.NetworkPolicyPort{
				{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(a2aNATSClientPort))},
			},
			From: []networkingv1.NetworkPolicyPeer{peer},
		})
	}
	return policy
}

// webConsoleBusPeer is the chart's web console pod as a bus NetworkPolicy
// peer (#9346): its name label and its release's instance label, in the
// agent's namespace (a peer with no namespace selector stays in the
// policy's). Only while spec.integration.console.webConsoleBus is set, which
// the chart sets while a web console feature that uses the bus is on; it is
// the first network path from the web console to the bus, and its own rule
// on the client port alone, so an install without it renders the policy as
// before. What the pod may do there is its bus identity's grants
// (webConsoleBusIdentity).
func webConsoleBusPeer(agent *agentv1alpha1.PlatformAgent) (networkingv1.NetworkPolicyPeer, bool) {
	in := agent.Spec.Integration
	if in == nil || in.Console == nil || in.Console.WebConsoleBus == nil || in.Console.WebConsoleBus.Instance == "" {
		return networkingv1.NetworkPolicyPeer{}, false
	}
	return networkingv1.NetworkPolicyPeer{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
		labelName:     webConsolePodName,
		labelInstance: in.Console.WebConsoleBus.Instance,
	}}}, true
}

// a2aNATSRouteIngress admits the cluster routes: 6222 from the bus's own
// servers and nothing else. Without it the servers cannot dial each other and
// the cluster never forms; with a wider peer, anything that reached 6222 would
// only need a certificate the bus CA signed (renderA2ANATSCluster).
//
// Rendered whatever the server count. A fence that followed the count would
// drop this rule on any pass that read a count other than the one running (a
// refused spec edit that also sets busReplicas renders the fence without
// converting the bus), cutting a running cluster's routes and its quorum. On a
// single server nothing listens on 6222, so the rule admits nothing there.
func a2aNATSRouteIngress(agent *agentv1alpha1.PlatformAgent) []networkingv1.NetworkPolicyIngressRule {
	tcp := corev1.ProtocolTCP
	return []networkingv1.NetworkPolicyIngressRule{{
		Ports: []networkingv1.NetworkPolicyPort{{Protocol: &tcp, Port: ptr.To(intstr.FromInt32(a2aNATSRoutePort))}},
		From: []networkingv1.NetworkPolicyPeer{{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
			"app": a2aNATSName(agent),
		}}}},
	}}
}

// a2aOperatorNATSPeers admits the operator's own pod, which publishes
// AgentProfile cards. It runs in the operator's namespace rather than the
// agent's, so the peer pairs a namespace selector with the bus-client label the
// manager's pod template carries; the callout, not this fence, is what decides
// whether a pod there is the operator. No peer when the manager does not know
// its own namespace, or holds one that is not a label value: it renders no bus
// identity then either.
func a2aOperatorNATSPeers() []networkingv1.NetworkPolicyPeer {
	ns, _, ok := operatorBusPrincipal()
	if !ok {
		return nil
	}
	return []networkingv1.NetworkPolicyPeer{{
		NamespaceSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
			corev1.LabelMetadataName: ns,
		}},
		PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
			a2aOperatorBusClientLabel: a2aOperatorBusClientLabelValue,
		}},
	}}
}

// a2aProvisionScript is the provisioning payload: the six streams, six KV
// buckets, and four starter topics from the deployment spec, created
// idempotently with the nats CLI. Topics are provisioned-only (payload spec):
// which topics exist is exactly the subject lists rendered here.
func a2aProvisionScript(agent *agentv1alpha1.PlatformAgent) string {
	return a2aProvisionScriptForm(agent, false)
}

// a2aProvisionScriptForm is a2aProvisionScript with the relay durable's third
// filter, a profile task's six-token supervisor subject, when profileForm is
// set (#5301, a2aProfileSupervisorFormFor).
func a2aProvisionScriptForm(agent *agentv1alpha1.PlatformAgent, profileForm bool) string {
	relayFilters := `--filter='` + a2aGatewayEventsFilter + `' --filter='` + a2aGatewaySupervisorFilter + `'`
	relayCheck := ""
	if profileForm {
		relayFilters += ` --filter='` + a2aGatewayProfileSupervisorFilter + `'`
		// fixed_durable leaves a durable that won't take new settings as it
		// is, with a WARN and exit 0. For the third filter that isn't enough:
		// the operator switches the dispatcher to the six-token subject when
		// this Job succeeds, so the run fails, and the Job retries, unless the
		// relay durable reads the filter back (#5301).
		relayCheck = `
if ! $NATS consumer info TASKS ` + a2aGatewayRelayDurable + ` --json 2>/dev/null | grep -qF '"` + a2aGatewayProfileSupervisorFilter + `"'; then
  echo "TASKS ` + a2aGatewayRelayDurable + ` does not filter ` + a2aGatewayProfileSupervisorFilter + ` after this run; the dispatcher stays on the five-token supervisor subject until it does" >&2
  exit 1
fi`
	}
	server := a2aNATSAddress(agent)
	// The reserve the refusal quotes is this CR's, not the default table's:
	// a CR that declares a bridge at 6 is told the 44 it was sized for, and
	// a CR that declares more workers than the bridge's default is told the
	// need has two inputs and offered the lever on the second one; the
	// refusal's worker-count lines are rendered here, per CR, because the
	// count is a render-time fact the script cannot recompute.
	reserveN := a2aTasksReserve(agent)
	reserve := strconv.Itoa(reserveN)
	perSessionN := a2aTasksConsumersPerSession(agent)
	oneSession := strconv.Itoa(perSessionN + reserveN)
	// The sessions the check counts are the effective cap
	// (a2aTasksConsumerBudget), so the arithmetic and the words quote it.
	maxSessionsN := resolveA2AEffectiveSessions(agent)
	sessionsIs, sessionsEq := a2aSessionCapWords(agent)
	sessionsAt := strings.Replace(sessionsIs, " is ", " at ", 1)
	perSession := strconv.Itoa(perSessionN)
	// Where the spec asks for the session route, fits is computed before the
	// check, in the shape the operator's own fit shares
	// (a2aProvisionSessionsFitBlock). On the platform route the script stays
	// as it was, fits computed inside the refusal, so its Job is unchanged.
	liveConsumersRead := a2aProvisionLiveConsumersRead
	fitsInRefusal := `  fits=$(( (live_consumers - ` + reserve + `) / ` + perSession + ` ))
`
	if a2aSpecDefaultRoute(agent) == agentv1alpha1.DefaultRouteSession {
		liveConsumersRead, fitsInRefusal = a2aProvisionSessionsFitBlock(reserveN, perSessionN,
			a2aFitWarmSessions(resolveA2ADefaultRoute(agent), agent), resolveA2AMaxSessions(agent)), ""
	}
	// What a session's share is, said as the refusal says it: the named
	// consumers it creates, and on the session route the replays of its
	// conversation's task too.
	perSessionWhat := `creates ` + perSession + ` consumers on TASKS`
	if perSessionN != a2aSessionConsumersPerSession {
		perSessionWhat = `needs ` + perSession + ` consumers on TASKS (` + strconv.Itoa(a2aSessionConsumersPerSession) +
			` it creates, ` + strconv.Itoa(a2aTasksReplaySessionAsks) + ` for replays of its task on the session route)`
	}
	bridgeWorkersN, bridgeWorkersCapped, bridgeWorkersDefaulted := a2aBridgeWorkers(agent)
	bridgeWorkers := strconv.Itoa(bridgeWorkersN)
	bridgeWorkersNoun := "workers"
	if bridgeWorkersN == 1 {
		bridgeWorkersNoun = "worker"
	}
	bridgeDefault := strconv.Itoa(a2aBridgeDefaultConcurrency)
	renderedDefault := strconv.Itoa(a2aRenderedBridgeDefaultConcurrency)
	bridgeMax := strconv.Itoa(a2aBridgeConcurrencyMax)
	// The reserve without its per-worker term and the term itself, so the
	// script can compute the worker count that fits beside this CR's
	// maxSessions from the live stream the way it computes the maxSessions
	// that fits: reserve(w) = fixedReserve + perWorker*w, where a worker is
	// its asks and its look-ahead, each with a tail.
	fixedReserve := strconv.Itoa(a2aTasksReservedConsumersFor(0))
	perWorker := strconv.Itoa(a2aTasksReplayTailFactor * (a2aTasksReplayAsk + a2aTasksReplayLookAhead))
	// The warm pods the budget counts beside the sessions (resolveA2AWarmSessions).
	warmN := resolveA2AWarmSessions(agent) * a2aTasksConsumersPerWarmSession
	warmNote := ""
	if warmN > 0 {
		warmNote = `  echo "  plus ` + strconv.Itoa(warmN) + ` for the warm session pods (spec.harness.tuning.warmSessions; 0 turns them off)," >&2
  echo "  which use only consumers the session cap leaves spare: this stream funds ${warm_fits} at the cap it fits," >&2
`
	}
	oneWorker := strconv.Itoa(maxSessionsN*perSessionN + warmN + a2aTasksReservedConsumersFor(1))
	oneAndOne := strconv.Itoa(perSessionN + a2aTasksReservedConsumersFor(1))
	bridgeAboveDefault := bridgeWorkersN > a2aBridgeDefaultConcurrency

	// The parenthetical under the reserve: where the worker count came from,
	// and that it was capped when it was.
	bridgeNote := `  echo "  (the replay share of that reserve is sized for ` + bridgeWorkers + ` bridge ` + bridgeWorkersNoun + `: each spec.deployment.sidecars entry" >&2
  echo "  that sets ` + a2aBridgeConcurrencyEnvVar + ` counts its literal - a \$(NAME) reference to an earlier literal in the same entry is expanded" >&2
  echo "  as the kubelet expands it - or ` + bridgeDefault + ` for a value this render cannot read, a valueFrom or a reference to one; ` + bridgeDefault + ` when none sets it)." >&2
`
	if a2aBridgeRendered(agent) {
		bridgeNote = `  echo "  (the replay share of that reserve is sized for ` + bridgeWorkers + ` bridge ` + bridgeWorkersNoun + `: the operator renders the bridge, at the" >&2
  echo "  ` + a2aBridgeConcurrencyOperatorEnvVar + ` in its own environment, or ` + renderedDefault + ` when that is unset, ` + bridgeDefault + ` when it is not a count)." >&2
`
	}
	if bridgeWorkersCapped {
		bridgeNote = `  echo "  (the replay share of that reserve is sized for ` + bridgeWorkers + ` bridge workers, the most this render sizes for: this CR" >&2
  echo "  declares more than that across the spec.deployment.sidecars entries that set ` + a2aBridgeConcurrencyEnvVar + `, and ` + bridgeMax + ` is" >&2
  echo "  the queue behind the bridge's workers, so a count past it is a typo, not a sizing - correct the literal)." >&2
`
		if a2aBridgeRendered(agent) {
			bridgeNote = `  echo "  (the replay share of that reserve is sized for ` + bridgeWorkers + ` bridge workers, the most this render sizes for: the" >&2
  echo "  operator's ` + a2aBridgeConcurrencyOperatorEnvVar + ` asks for more, and ` + bridgeMax + ` is the queue behind the bridge's workers," >&2
  echo "  so a count past it is a typo, not a sizing - correct the setting)." >&2
`
		}
	}
	// What the budget could not read, said on every run and not only in the
	// refusal. An entry that took the default in place of a count the render
	// could not read, or a sidecar whose envFrom may be delivering the key
	// where the render does not look, leaves the budget sized for a count
	// the bridge may exceed; a stream that passes the gate on that count is
	// short for the real one with nothing to say so, which is the
	// under-sizing gke-labs#2043 names. The numbers do not move on either.
	// Same shape as the max_msgs_per_subject drift report: a NOTE printed
	// before the gate, exiting nothing. The status message states the
	// per-entry rule on refusal (a2aProvisionRefusalStatus); this is the
	// surface a successful run has.
	readNote := ""
	if bridgeWorkersDefaulted && a2aBridgeRendered(agent) {
		readNote += `# The operator's ` + a2aBridgeConcurrencyOperatorEnvVar + ` is not a count this render could read.
echo "NOTE: the operator's ` + a2aBridgeConcurrencyOperatorEnvVar + ` is not a count this render could read, so the rendered bridge" >&2
echo "  counted as the bridge's default of ` + bridgeDefault + `. The bridge falls back the same way, so the budget and the bridge" >&2
echo "  agree; set the operator's ` + a2aBridgeConcurrencyOperatorEnvVar + ` to a count to size both." >&2
`
	} else if bridgeWorkersDefaulted {
		readNote += `# An entry set ` + a2aBridgeConcurrencyEnvVar + ` to something this render could not read as a count.
echo "NOTE: a spec.deployment.sidecars entry sets ` + a2aBridgeConcurrencyEnvVar + ` to a value this render could not read as a count -" >&2
echo "  a valueFrom, a \$(NAME) reference to one or to a name no earlier literal in the same entry set, or a value" >&2
echo "  that is not a count - and it counted as the bridge's default of ` + bridgeDefault + `. The bridge runs whatever the value resolves" >&2
echo "  to in the pod, so the ` + bridgeWorkers + ` bridge ` + bridgeWorkersNoun + ` this budget is sized for may be fewer than it runs, and TASKS may be" >&2
echo "  short for the real count with no refusal to say so. To have the budget read the count, set a literal," >&2
echo "  or a \$(NAME) reference to an earlier literal in the same entry." >&2
`
	}
	if a2aBridgeEnvFromUnread(agent) {
		readNote += `# A sidecar carries envFrom and sets no ` + a2aBridgeConcurrencyEnvVar + ` in env; the key may be arriving unread.
echo "NOTE: a spec.deployment.sidecars entry carries envFrom and sets no ` + a2aBridgeConcurrencyEnvVar + ` in env. A ` + a2aBridgeConcurrencyEnvVar + `" >&2
echo "  delivered through envFrom is not read: this render cannot see the keys a ConfigMap or Secret carries, so" >&2
echo "  the entry counted as no bridge and added nothing to the ` + bridgeWorkers + ` bridge ` + bridgeWorkersNoun + ` this budget is sized for. If the key" >&2
echo "  arrives that way, TASKS may be short for the real count with no refusal to say so. To have the budget" >&2
echo "  read it, set it in env as a literal, which the kubelet lets override envFrom." >&2
`
	}
	// The third lever, only where the CR declared more workers than the
	// default: at or below the default there is no worker count to lower --
	// one worker has nothing beneath it -- and the refusal reads as it did,
	// with the reserve line above naming the count either way. Which worker
	// count fits is computed from the live stream in the script, like
	// ${fits}.
	workersFit := ""
	thirdLever := ""
	oneSessionAt := ""
	// At the default, a maxSessions that cannot fit leaves the delete; above
	// it, the third lever below says what is left.
	thatLeaves := `    echo "  That leaves deleting the TASKS stream and provisioning again." >&2
`
	finishesOnItsOwn := `  if [ "${fits}" -ge 1 ]; then
    echo "The two ways out do not finish the same way. Lowering spec.harness.tuning.maxSessions" >&2
    echo "  finishes on its own: this Job's name carries a digest of the rendered spec, the" >&2
    echo "  consumer count is part of that render, so the edit produces a new Job that runs by" >&2
    echo "  itself. Nothing below applies to it - there is nothing else to delete or restart." >&2
  fi
`
	if bridgeAboveDefault {
		workersFit = `  workers_fit=$(( (live_consumers - ` + strconv.Itoa(maxSessionsN*perSessionN+warmN) + ` - ` + fixedReserve + `) / ` + perWorker + ` ))
`
		oneSessionAt = ` at ` + bridgeWorkers + ` bridge workers`
		thatLeaves = ""
		workerLever := `declare the bridge sidecar with at most ${workers_fit}" >&2
    echo "  workers - ` + a2aBridgeConcurrencyEnvVar + ` on its spec.deployment.sidecars entry; unset, the bridge runs ` + bridgeDefault + ` - which is" >&2`
		if a2aBridgeRendered(agent) {
			workerLever = `set the operator's ` + a2aBridgeConcurrencyOperatorEnvVar + ` to at most ${workers_fit}" >&2
    echo "  - the operator renders the bridge; unset, it runs ` + renderedDefault + ` - which is" >&2`
		}
		thirdLever = `  if [ "${workers_fit}" -ge 1 ]; then
    echo "Or keep ` + sessionsAt + ` and ` + workerLever + `
    echo "  the most this stream has room for beside those sessions: the reserve is ` + fixedReserve + ` plus ` + perWorker + ` a worker." >&2
  else
    echo "Fewer bridge workers alone will not fit it beside ` + sessionsEq + `: one worker" >&2
    echo "  still needs ` + oneWorker + `, more than this stream holds. One session beside one worker needs ` + oneAndOne + `;" >&2
    echo "  below that, only deleting the TASKS stream and provisioning again fits." >&2
  fi
`
		finishesOnItsOwn = `  if [ "${fits}" -ge 1 ] || [ "${workers_fit}" -ge 1 ]; then
    echo "The ways out do not finish the same way. Lowering spec.harness.tuning.maxSessions, or the" >&2
    echo "  bridge's worker count, finishes on its own: this Job's name carries a digest of the rendered" >&2
    echo "  spec, the consumer count is part of that render, so either edit produces a new Job that" >&2
    echo "  runs by itself. Nothing below applies to them - there is nothing else to delete or restart." >&2
  fi
`
	}
	return a2aPostureComment + `
set -euo pipefail
# This Job authenticates to the bus with its own projected ServiceAccount
# token, which the auth callout resolves against the cluster. It holds no
# password: there is no "provision" entry in nats.conf at all.
#
# The token goes in the PASSWORD field rather than a --token flag. NOT for
# secrecy: --password puts it on argv exactly as --token would, so it is in
# /proc/<pid>/cmdline for the life of each call either way, and the pod is the
# boundary that matters. The reason is that the username half then carries the
# ServiceAccount this Job claims to be - a claim the callout does not trust and
# does not need to, since it validates the token and derives the identity from
# the TokenReview. It travels because it costs nothing and makes a connection
# legible in a server-side log. The callout accepts the token in either field.
BUS_TOKEN="$(cat ` + a2aBusTokenPath + `/` + a2aBusTokenFile + `)"

# --inbox-prefix: every stream/kv call here is a $JS.API request whose reply
# lands on an inbox, and this principal may only subscribe under
# _INBOX.provision.> — the CLI's default _INBOX.<nuid> would be refused and
# every call would time out.
NATS="nats --server ` + a2aNATSTLSScheme + server + ` --tlsca ` + a2aNATSCAFile() + ` --user ${BUS_USER} --password ${BUS_TOKEN} --inbox-prefix=_INBOX.provision"

# max_consumers caps each stream. Consumer durability is a request-body
# field, so no permission list can hold web to ephemeral ones (see the web user
# in nats.conf); the cap is what stops an unreapable durable per page-load from
# growing the file store without bound. The failure it converts to is loud — a
# refused create — rather than silent disk growth. Note the trade: a client that
# burns the cap can also deny a legitimate consumer, which is the right way
# round for a playground and the wrong one for production, where the callout
# mints per-identity users and this becomes a per-user limit instead.
#
# Three streams keep the flat 64. TASKS does not: it is the one stream session
# pods create consumers on, three apiece, so its cap is derived from this CR's
# maxSessions (a2aTasksMaxConsumers) and a stream that cannot hold the
# configured concurrency is a refusal below rather than a task failure at load.

# Retention rule (deployment spec): acknowledgement must not delete — all
# message streams are limits-based with an age window; replay is a read.
# Every stream carries a hard max_bytes with discard old so a flood degrades
# replay oldest-first instead of filling the PV and stalling JetStream.
#
# --allow-direct is stated on every stream even though it is the CLI's
# default: the bus grants are written for the direct-get
# route (nats.go picks DIRECT.GET or STREAM.MSG.GET from the stream's own
# config), so the bit the grant rests on is set here, not inherited.

# TASKS: a2a.tasks.>, 72h dev window, 8GiB cap (a2aTasksMaxBytes).
#
# max_msgs_per_subject bounds ONE SUBJECT, which on this stream is one class of
# one task: a2a.tasks.{addressee}.{taskId}.{in,events,supervisor}. Read what it
# does and does not buy, because the two are easy to swap.
#
# It buys: a runaway executor - a loop, a harness streaming forever - can no
# longer push the whole cap through the stream on one task and, with discard=old, evict
# every other session's history on the way. The runaway now pays for its own
# runaway and nobody else's.
#
# It does NOT buy containment of a session that means it. A session's publish
# grant is a2a.tasks.<pod>.*.events (authcallout/session.go, sessionGrants: the
# task id is not in the attested claim, so the grant cannot name one), so a
# session can mint unbounded distinct subjects by inventing task ids. A
# per-subject cap is not a per-publisher budget, and JetStream has no per-
# publisher budget to reach for. Closing that means putting the task id in the
# claim, which is a change to the callout's narrowing and not to a stream flag.
#
# 4096, sized against the publisher that means it rather than the well-behaved
# one: the render sets no max_payload, so NATS' 1MiB default is the per-message
# ceiling and 4096 messages is a ~4GiB worst case on one subject, half the
# stream. The worker adapter's own result chunks are resultChunkSize (256 KiB),
# so a task built out of those reaches nearer 1GiB at the same count - but that
# is a property of one publisher and not a bound the bus enforces. A chat-driven
# task emits single digits to low hundreds of events; reaching 4096 is already a
# loop or a gigabyte of streamed artifact text.
#
# What happens at the limit, because discard=old evicts the OLDEST message on
# the subject first: the oldest event on a task's ...events subject is its
# 'submitted' status-update, which assertion 9 requires and which FoldTask
# folds into StatusHistory[0]. A truncated task therefore replays without its
# head. That is only acceptable because the fold now SAYS so - lib.Task's
# SubmittedMissing is the assertion-9 observation, the sibling of
# PostFinalDropped for assertion 10 - so the eviction is a degradation a reader
# can see rather than a short history it cannot distinguish from a real one.
#
# The same eviction on the ...in class is quieter and worse, and this flag
# does not ship without the check that answers it. That subject's oldest
# message is the task's originating kind:message, which the worker re-reads on
# every start. Steers are kind:message too and nothing on the envelope marks
# the submission, so a scan past the cap returns the oldest surviving steer and
# the worker executes that as the request - with no SubmittedMissing to show
# for it, because nothing folds ...in. No stream flag closes that: per-subject
# discard:new would refuse the steer instead of the submission, which breaks
# steering, and there is no 'keep the head' policy. It is closed on the client
# side instead. The gateway publishes the submission before it spawns the pod,
# so the ack names the sequence; it passes that to the pod as A2A_ORIGIN_SEQ
# and the adapter opens its origin consumer there and refuses to run if the
# message it gets back is a different sequence. See a2a/worker-adapter
# fetchOriginAtSeq and docs/designs/spec-nats-deployment.md.
$NATS stream info TASKS >/dev/null 2>&1 || $NATS stream add TASKS --allow-direct \
  --subjects='a2a.tasks.>' --storage=file --retention=limits \
  --max-age=72h --max-bytes=` + a2aNATSCLIBytes(a2aTasksMaxBytes) + ` --discard=old --replicas="${STREAM_REPLICAS}" \
  --max-msgs-per-subject=` + strconv.Itoa(a2aTasksMaxMsgsPerSubject) + ` \
  --max-consumers=` + strconv.Itoa(a2aTasksMaxConsumers(agent)) + ` --defaults

# The TASKS durables whose name and filter are fixed (#4173): the gateway's
# event relay and the bridge's intake. Made here, so their readers bind to them
# and create nothing, and every principal that may create consumers on TASKS is
# denied these names (a2aTasksFixedDurableDenyPublish). Pull, explicit ack,
# every message from the start: what the readers ask for. A consumer add on a
# durable that exists updates it to these settings, so one an older gateway or
# bridge made (one filter, the server's max-pending) converges here.
#
# When the add fails, what matters is whether the durable exists. A missing one
# leaves its reader waiting for it, so the run fails and the Job retries
# (a timeout, TASKS at max_consumers, a grant gone wrong): a run reported
# complete would never be retried. One that exists but won't take these
# settings is left as it is: its reader refuses to bind it and names the
# difference, which is louder than anything this could report.
fixed_durable() { # name reader [consumer add flags...]
  name=$1
  reader=$2
  shift 2
  $NATS consumer add TASKS "${name}" "$@" >/dev/null && return 0
  if ! $NATS consumer info TASKS "${name}" >/dev/null 2>&1; then
    echo "could not create TASKS ${name}, and it does not exist: the ${reader} waits for it, so this run fails and the Job retries" >&2
    exit 1
  fi
  echo "WARN: TASKS ${name} exists but could not be brought to this render's settings; the ${reader} refuses to bind it and names the difference" >&2
}
fixed_durable ` + a2aGatewayRelayDurable + ` gateway --pull \
  ` + relayFilters + ` \
  --ack=explicit --deliver=all --replay=instant --max-deliver=-1 \
  --max-pending=` + strconv.Itoa(a2aGatewayRelayMaxAckPending) + ` --defaults` + relayCheck + `
fixed_durable ` + a2aBridgeDurable() + ` bridge --pull \
  --filter='` + a2aBridgeIntakeFilter() + `' \
  --ack=explicit --deliver=all --replay=instant --max-deliver=-1 --defaults

# DIRECTORY: last-value — the tombstone replaces the card. 1GiB cap.
$NATS stream info DIRECTORY >/dev/null 2>&1 || $NATS stream add DIRECTORY --allow-direct \
  --subjects='a2a.agents.>' --storage=file --retention=limits \
  --max-msgs-per-subject=1 --max-bytes=1073741824 --discard=old --replicas="${STREAM_REPLICAS}" --max-consumers=64 --defaults

# TOPICS-STATE: current answer plus short history, no age limit. 1GiB cap.
# State-class topics (provisioned registry): upgrade-readiness, topology-skew, blueprint, probe.
#
# The probe subject is the one here with NO writer, deliberately, and it is the
# single exception to the rule that a topic's subject list and its writer's
# grant travel together. It exists so that an authorization probe has a real
# provisioned subject to be refused ON: a refusal against an unprovisioned
# subject proves only that the subject does not exist, while a refusal here
# proves the grant. The web rail ships that probe as a button, so it is pressed
# in front of an audience rather than living in a test file.
#
# It was aimed at the blueprint topic first. That works right up until the
# grant is wrong, at which point the probe writes junk into a state-class
# topic the fleet actually reads - and "it cannot happen while the grants
# hold" is the assumption the web user already broke once. A writerless
# subject makes the failure mode land nowhere.
$NATS stream info TOPICS-STATE >/dev/null 2>&1 || $NATS stream add TOPICS-STATE --allow-direct \
  --subjects='a2a.topics.agent.platform.upgrade-readiness,a2a.topics.agent.platform.topology-skew,a2a.topics.shared.blueprint,a2a.topics.shared.probe' \
  --storage=file --retention=limits \
  --max-msgs-per-subject=8 --max-bytes=1073741824 --discard=old --replicas="${STREAM_REPLICAS}" --max-consumers=64 --defaults

# TOPICS-JOURNAL: append-only, ages out at 30d. 1GiB cap (a2aTopicsJournalMaxBytes).
# Journal-class topics: annotations.
$NATS stream info TOPICS-JOURNAL >/dev/null 2>&1 || $NATS stream add TOPICS-JOURNAL --allow-direct \
  --subjects='a2a.topics.shared.annotations' --storage=file --retention=limits \
  --max-age=720h --max-bytes=` + a2aNATSCLIBytes(a2aTopicsJournalMaxBytes) + ` --discard=old --replicas="${STREAM_REPLICAS}" --max-consumers=64 --defaults

# Heartbeats (agents.hb.>) are core NATS, outside JetStream — no stream.

# KV buckets: runtime-state (who is alive), session-state (the gateway's
# registry; its user is the only writer), cap (the capability entries of
# docs/architecture/09-capability-envelope.md; the gateway writes one per
# task at ingress and only the verifier may read them). Capped at 256MiB
# each: the streams' max_bytes discipline applies to KV too, or unbounded
# bucket growth eats the file store's headroom and stalls every JetStream
# write.
#
# Nothing deletes from the cap bucket, so without an age it fills — at a
# ~180-byte entry that is order 1.5M tasks. KV is discard=new, so a full
# bucket REFUSES the write rather than evicting: the gateway cannot mint,
# and a gateway that cannot mint refuses the turn. So its entries age out
# after ${` + a2aCapBucketMaxAgeEnv + `} seconds, the operator's bound on the longest
# any of them can still be resolved (a2aCapBucketAge, #8910): at least 7
# days, longer when a profile's queue timeout needs it. An entry that
# expired under a running task would refuse that task mid-flight, which is
# why the age is that bound and never less.
$NATS kv info runtime-state >/dev/null 2>&1 || $NATS kv add runtime-state --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=268435456
$NATS kv info session-state >/dev/null 2>&1 || $NATS kv add session-state --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=268435456
case "${` + a2aCapBucketMaxAgeEnv + `:-}" in
  ''|0*|*[!0-9]*) echo "` + a2aCapBucketMaxAgeEnv + `=\"${` + a2aCapBucketMaxAgeEnv + `:-}\" is not a whole number of seconds; refusing to provision the cap bucket" >&2; exit 1 ;;
esac
if [ "${#` + a2aCapBucketMaxAgeEnv + `}" -gt 9 ] || [ "${` + a2aCapBucketMaxAgeEnv + `}" -lt ` + strconv.Itoa(int(a2aCapBucketMinAge/time.Second)) + ` ]; then
  echo "` + a2aCapBucketMaxAgeEnv + `=${` + a2aCapBucketMaxAgeEnv + `} is outside ` + strconv.Itoa(int(a2aCapBucketMinAge/time.Second)) + `s to 999999999s; refusing to provision the cap bucket" >&2
  exit 1
fi
$NATS kv info cap           >/dev/null 2>&1 || $NATS kv add cap --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=268435456 --ttl="${` + a2aCapBucketMaxAgeEnv + `}s"
# This Job leaves an existing cap bucket's age as it is: this principal cannot
# edit a stream (no STREAM.UPDATE; see the provision identity). The operator
# raises an existing bucket's age to the bound with a one-shot Job.
#
# The limits that make the bucket what it is are held on every run: the deny
# on deletes, discard=new, its one subject, one value per key, and a byte
# limit not below this render's (or none). A bucket that lost one fails the
# run, and every retry, so the Job ends Failed once its backoff is spent
# (A2AProvisionFailed). Not exit 2: a Job failed by its podFailurePolicy is
# what the bus reshape reads as the TASKS width refusal
# (busProvisionRefusedOnlyForWidth), whatever the code. natscli's JSON
# (0.1.5 and 0.5.1 alike) escapes the subject's ">" as \u003e, so both
# spellings count.
cap_info="$($NATS stream info KV_` + a2aCapBucket + ` --json | tr -d ' \t\r\n')"
cap_info_cfg="$(printf '%s' "${cap_info}" | sed -e 's/,"created":.*//' -e 's/"metadata":{[^}]*}//')"
cap_info_age="$(printf '%s' "${cap_info_cfg}" | grep -o '"max_age":[0-9]\{1,\}' | head -n1 | cut -d: -f2 || true)"
if [ -z "${cap_info_age}" ] || [ "${cap_info_cfg#\{\"config\":}" = "${cap_info_cfg}" ]; then
  echo "could not read the config off the KV_` + a2aCapBucket + ` stream; refusing to report this install as provisioned" >&2
  exit 1
fi
cap_bad=""
case "${cap_info_cfg}" in *'"deny_delete":true'*) ;; *) cap_bad="${cap_bad} deny_delete" ;; esac
case "${cap_info_cfg}" in *'"discard":"new"'*) ;; *) cap_bad="${cap_bad} discard" ;; esac
case "${cap_info_cfg}" in *'"subjects":["$KV.` + a2aCapBucket + `.>"]'*|*'"subjects":["$KV.` + a2aCapBucket + `.\u003e"]'*) ;; *) cap_bad="${cap_bad} subjects" ;; esac
case "${cap_info_cfg}" in *'"max_msgs_per_subject":1,'*|*'"max_msgs_per_subject":1}'*) ;; *) cap_bad="${cap_bad} max_msgs_per_subject" ;; esac
cap_bytes="$(printf '%s' "${cap_info_cfg}" | grep -o '"max_bytes":-\{0,1\}[0-9]\{1,\}' | head -n1 | cut -d: -f2 || true)"
if [ -z "${cap_bytes}" ] || { [ "${cap_bytes}" != "-1" ] && [ "${cap_bytes}" -lt 268435456 ]; }; then
  cap_bad="${cap_bad} max_bytes"
fi
if [ -n "${cap_bad}" ]; then
  echo "the KV_` + a2aCapBucket + ` stream no longer holds the limits this render gives it:${cap_bad}; refusing to report this install as provisioned" >&2
  echo "  config: ${cap_info_cfg}" >&2
  echo "  Put them back with nats stream edit KV_` + a2aCapBucket + `, or delete the bucket and let this Job recreate it, which drops every entry." >&2
  exit 1
fi

# feedback: the 👍 and 👎 ratings chat users gave the gateway's answers, each with
# the exchange it rated (a2a/gateway/feedback.go). User content, so the max
# age is the retention: NATS drops a rating 30 days after it was given, and
# the gateway refuses to keep ratings in a bucket without one. Only the
# gateway's user reads or writes its records (provision and seed can list its keys). 64MiB holds about three thousand ratings
# at their caps (ask, answer and note, about 22KB) and more at a typical
# size; past it the write is refused, and the rating is counted but not kept.
$NATS kv info feedback      >/dev/null 2>&1 || $NATS kv add feedback --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=67108864 --ttl=720h

# people: one hashed key and a last-put time per chat person the gateway has
# seen (a2a/gateway/people.go). The max age is the retention: NATS deletes a
# person 30 days after their last turn, and the gateway counts nobody in a
# bucket without one. Only the gateway's user reads or writes its records
# (provision and seed can list its keys). 32MiB holds about a hundred thousand
# entries; past it the put is refused, and the count under-counts.
$NATS kv info people        >/dev/null 2>&1 || $NATS kv add people --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=33554432 --ttl=720h
# PROFILE_LEASES: each profile task's liveness lease, written only by the
# dispatcher (lib.ProfileLeaseBucket; contract on #3655). No TTL: the
# dispatcher reads expiry from each record, so a restarted one can still read
# every lease it has to re-adopt or fail.
$NATS kv info PROFILE_LEASES >/dev/null 2>&1 || $NATS kv add PROFILE_LEASES --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=67108864

# SCHEDULED_REPORTS: one record per finished run of a schedule trigger, the
# report and whether and where it was posted (a2a/gateway/scheduled_reports.go;
# docs/designs/scheduling-on-profiles.md section 4). Written only by the
# gateway, before any post, so a run is on record whether it posts or not.
# History 1: each record moves through its statuses in place, and only the
# last is read. It is the durable record later readers enumerate, so the max
# age is long, 90 days, rather than none: KV is discard=new, and a bucket with
# no age would fill and refuse every later run's record, which posts nothing.
# The gateway cuts a report at 24KiB, and a value is capped at 256KiB, room
# for that report's JSON escaping at its worst; a full-size record is about
# 25KB, so 256MiB holds about ten thousand, over a hundred runs a day for the
# 90 days.
$NATS kv info SCHEDULED_REPORTS >/dev/null 2>&1 || $NATS kv add SCHEDULED_REPORTS --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=268435456 --max-value-size=262144 --ttl=2160h

# SCHEDULE_THREADS: the home-channel thread each schedule posts into for one
# UTC day, keyed <jobKey>.<YYYY-MM-DD> (a2a/gateway/schedule_threads.go;
# docs/designs/scheduling-on-profiles.md section 4, item 3). Written and read
# only by the gateway, so a failover keeps posting into the day's thread.
# History 1; a 48h max age keeps a day's entry past its day and then drops
# it. An entry is a few hundred bytes: 8MiB holds tens of thousands, and a
# value is capped at 4KiB.
$NATS kv info SCHEDULE_THREADS >/dev/null 2>&1 || $NATS kv add SCHEDULE_THREADS --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=8388608 --max-value-size=4096 --ttl=48h

# NOTIFY_THREADS: the home-channel threads the gateway opened with a keyed
# chat.notify post (an alert's), keyed <platform>.<hash of chat and thread>
# (a2a/gateway/notify_threads.go). Written and read only by the gateway: a
# thread delivery must name a thread on it. History 1; a 7-day max age
# outlives an alert's triage and its replies. An entry is a few hundred
# bytes: 8MiB holds tens of thousands, and a value is capped at 1KiB.
$NATS kv info NOTIFY_THREADS >/dev/null 2>&1 || $NATS kv add NOTIFY_THREADS --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=8388608 --max-value-size=1024 --ttl=168h
# SCHEDULE_PROPOSALS: a schedule change awaiting the confirm of the person
# who asked for it, written and read only by the gateway, so a failover keeps
# a pending confirm. History 1; the 1h max age clears an entry after that. An
# entry holds the whole proposed schedule: a value is capped at 64KiB, and
# 8MiB holds over a hundred at that cap.
$NATS kv info SCHEDULE_PROPOSALS >/dev/null 2>&1 || $NATS kv add SCHEDULE_PROPOSALS --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=8388608 --max-value-size=65536 --ttl=1h

# EVENT_REPORTS: one record per finished run of an event trigger (every
# trigger source but schedule), the same record SCHEDULED_REPORTS holds
# (a2a/gateway/event_reports.go). Written only by the gateway. Its own bucket
# because both are discard=new: a burst of event runs fills this one and
# refuses its later records, never a schedule's, whose record goes before
# its post. History 1; a 14-day max age, a value capped at 256KiB like
# SCHEDULED_REPORTS' for a cut report's JSON escaping, and 64MiB, about
# 2,500 full-size records.
$NATS kv info EVENT_REPORTS >/dev/null 2>&1 || $NATS kv add EVENT_REPORTS --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=67108864 --max-value-size=262144 --ttl=336h

# SCHEDULED_RUN_STEPS: one record per finished run of a schedule trigger, the
# run's steps (progress and tool titles, never thinking) and its result, under
# the same <jobKey>.<taskId> key as its SCHEDULED_REPORTS record, so the
# console can show a run after TASKS has aged its events out. Written only by
# the gateway. Its own bucket so the steps never eat the reports' byte budget
# and an older gateway, which re-puts a report it reads back, never drops
# them. History 1; the 90-day max age matches SCHEDULED_REPORTS', and a
# change to one needs the same change to the other. A value is capped at
# 256KiB, the record's own bound; 1GiB holds about ten thousand records at
# an assumed 100KB each, not yet measured on a live install.
$NATS kv info SCHEDULED_RUN_STEPS >/dev/null 2>&1 || $NATS kv add SCHEDULED_RUN_STEPS --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=1073741824 --max-value-size=262144 --ttl=2160h

# EVENT_RUN_STEPS: the same record for an event trigger's finished runs,
# under the same key as its EVENT_REPORTS record. Written only by the
# gateway. Its own bucket for the reason EVENT_REPORTS has one: both are
# discard=new, so a burst of event runs fills this one and never refuses a
# schedule's steps. History 1; the 14-day max age matches EVENT_REPORTS',
# a value capped at 256KiB, and 256MiB, about 2,500 records at 100KB.
$NATS kv info EVENT_RUN_STEPS >/dev/null 2>&1 || $NATS kv add EVENT_RUN_STEPS --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=268435456 --max-value-size=262144 --ttl=336h

# user-memory: per-user and shared conversational memory notes for the
# gateway's file-mode memory store (a2a/usermemory). Read and written only
# by the gateway; session pods and profile workers hold no grant on it.
# History 1; no TTL (memory persists until a user forgets it). A value is
# capped at 64KiB (one user's note record, or the shared record), and 64MiB
# holds over a thousand full-size records.
$NATS kv info ` + a2aUserMemoryBucket + ` >/dev/null 2>&1 || $NATS kv add ` + a2aUserMemoryBucket + ` --history=1 --replicas="${STREAM_REPLICAS}" --storage=file --max-bucket-size=` + strconv.Itoa(a2aUserMemoryMaxBucketBytes) + ` --max-value-size=` + strconv.Itoa(a2aUserMemoryMaxValueBytes) + `

# PROFILE_SUBMITS: new tasks for AgentProfiles, one subject per task
# (a2a.submit.<profile>.<tier>.<kind>.<task>), published by the gateway and
# held by the dispatcher on the operator's durables (contract on #3655). It is
# its own stream so that the operator is the only principal with a consumer
# verb on it: on TASKS, anything that can create consumers could pull a
# profile's queue or rewrite its durable. Follow-ups and events stay on TASKS.
# max-consumers is the durables' allowance, two per allowed tier for 16
# profiles; nothing else makes a consumer here.
$NATS stream info PROFILE_SUBMITS >/dev/null 2>&1 || $NATS stream add PROFILE_SUBMITS --allow-direct \
  --subjects='a2a.submit.>' --storage=file --retention=limits \
  --max-age=` + strconv.Itoa(int(a2aProfileSubmitMaxAge.Hours())) + `h --max-bytes=1073741824 --discard=old --replicas="${STREAM_REPLICAS}" \
  --max-msgs-per-subject=1 --dupe-window=2m \
  --max-consumers=` + strconv.Itoa(a2aProfileDurablesAllowed) + ` --defaults

# DISPATCH_STOPS: the gateway's stop records for AgentProfile tasks, one per
# task (a2a.stop.<profile>.<task>), read by the dispatcher by subject (contract
# addendum 9). It is outside a2a.dispatch. on purpose: the dispatcher publishes
# there, and a stop must have one writer, the gateway (granted with #4127). A
# record outlives any task (24h against the 6h deadline cap). Nothing makes a
# consumer here; --max-consumers=1 is the tightest cap JetStream has, since 0
# means unlimited.
$NATS stream info DISPATCH_STOPS >/dev/null 2>&1 || $NATS stream add DISPATCH_STOPS --allow-direct \
  --subjects='a2a.stop.>' --storage=file --retention=limits \
  --max-age=24h --max-bytes=67108864 --discard=old --replicas="${STREAM_REPLICAS}" \
  --max-msgs-per-subject=1 --max-consumers=1 --defaults

# TASKS older than this render: the limits the create above could not apply.
#
# Provisioning is create-only convergence - the info-then-add guards never
# edit an existing stream, which buildA2AProvisionJob says in terms - so an
# install whose TASKS predates a limit keeps the stream it was created with
# and gains nothing from a re-run. Both limits this render puts on TASKS are
# in exactly that position on every install that already has the stream, and
# the two gaps are not the same kind:
#
#   max_consumers short is a capacity shortfall with a load-time failure
#   attached. A legitimate session's consumer create is refused, surfaced as
#   a task failure, with nothing in it pointing at the stream. Worth
#   refusing over here, where the number that caused it is in hand.
#
#   max_msgs_per_subject absent is a missing bound, not a broken one: the
#   install behaves exactly as it did before this render carried the flag.
#   Applying it would be a TIGHTENING, and a tightening evicts: a
#   stream edit that lowers max_msgs_per_subject drops every message over
#   the new limit on every subject the moment it lands. Truncating a running
#   install's task history as an automatic side effect of an operator
#   upgrade is not a decision this script takes on an operator's behalf. It
#   reports, names the edit and what the edit costs, and moves on.
#
# This runs LAST, after every other stream and bucket, so the refusal below
# leaves a fully provisioned bus short one limit rather than a bus missing
# DIRECTORY, the topic streams and the KV buckets. The refusal is reached on
# an operator upgrade alone, with no CR edit involved - an install already
# running maxSessions above what its stream holds has been under-provisioned
# the whole time, and this is the first thing that says so.
#
# Parsed with grep rather than jq: nats-box is the image, and grep is in
# busybox for certain. An unparseable answer FAILS - a check that silently
# skips when its extractor stops matching is not a check.
tasks_json="$($NATS stream info TASKS --json | tr -d ' \t\r\n')"

live_subject_cap="$(printf '%s' "${tasks_json}" \
  | grep -o '"max_msgs_per_subject":-\{0,1\}[0-9]\{1,\}' | head -n1 | cut -d: -f2 || true)"
if [ -z "${live_subject_cap}" ]; then
  echo "could not read max_msgs_per_subject off the TASKS stream; refusing to report this install as provisioned" >&2
  exit 1
fi
#
# Unbounded and merely different are not the same report. An unbounded stream
# is the gap: nothing stops one task evicting another session's history, which
# is the whole reason the render carries the flag. A stream carrying some other
# finite cap is bounded already, and telling the operator who chose it that
# their stream "predates the limit" is telling them something false about their
# own install.
#
# report is the same finding for the operator, as one line of JSON written
# to the container's termination message below: the pod log goes with the
# Job's TTL, and the reconcile reads this off the pod and records it as an
# Event on the PlatformAgent (reportA2AProvisionFindings). An empty object
# says the checks ran and found nothing. Each check appends its own finding;
# the object is closed once every check has run.
report_findings=''
if [ "${live_subject_cap}" = "-1" ] || [ "${live_subject_cap}" = "0" ]; then
  report_findings="\"` + a2aProvisionReportTasksSubjectCapKey + `\":{\"` + a2aProvisionReportLiveKey + `\":${live_subject_cap},\"` + a2aProvisionReportWantKey + `\":` + strconv.Itoa(a2aTasksMaxMsgsPerSubject) + `}"
  echo "NOTE: TASKS carries max_msgs_per_subject=${live_subject_cap} - no per-subject limit; this render creates it at ` + strconv.Itoa(a2aTasksMaxMsgsPerSubject) + `." >&2
  echo "  The stream predates the limit and provisioning does not change it on an existing stream, so until" >&2
  echo "  an operator applies it one task's events can still evict another session's history." >&2
  echo "  Applying it evicts, on every subject already over the limit, oldest first - and a task's" >&2
  echo "  oldest event is its 'submitted' one, so those tasks replay opening mid-history. Readers" >&2
  echo "  report that rather than hiding it. With that understood:" >&2
  echo "    nats stream edit TASKS --max-msgs-per-subject=` + strconv.Itoa(a2aTasksMaxMsgsPerSubject) + `" >&2
elif [ "${live_subject_cap}" != "` + strconv.Itoa(a2aTasksMaxMsgsPerSubject) + `" ]; then
  echo "NOTE: TASKS carries max_msgs_per_subject=${live_subject_cap}; this render creates it at ` + strconv.Itoa(a2aTasksMaxMsgsPerSubject) + `." >&2
  echo "  Bounded either way, so no task can evict another session's history - this is drift between" >&2
  echo "  the stream and the render, not the unbounded gap. Provisioning does not change this limit on an existing" >&2
  echo "  stream and does not assume the difference is unintended. To align it anyway, knowing that" >&2
  echo "  lowering it evicts every subject already over the new value, oldest event first:" >&2
  echo "    nats stream edit TASKS --max-msgs-per-subject=` + strconv.Itoa(a2aTasksMaxMsgsPerSubject) + `" >&2
fi
# TOPICS-STATE older than this render: check that the topology-skew subject is
# in its subject list. Provisioning is create-only convergence, so an existing
# stream keeps the subject list it was created with, and a publisher of the
# new topic gets "no stream matches subject" until an operator appends it.
# Same stance as the TASKS extractor above: an answer with no readable
# subject list FAILS rather than passing as "nothing to report" (a mirror or
# sourced stream has an empty list and is not a shape this render creates).
# The finding goes to stderr for the pod log and into the report for the
# Event, like the cap gap; the subject list is quoted on stderr only, where
# an operator can copy it, and not in the report, which never steers an Event.
topics_state_json="$($NATS stream info TOPICS-STATE --json | tr -d ' \t\r\n')"
topics_state_subjects="$(printf '%s' "${topics_state_json}" \
  | grep -o '"subjects":\[[^]]*\]' | head -n1 | sed 's/^"subjects":\[//;s/\]$//;s/"//g' || true)"
if [ -z "${topics_state_subjects}" ]; then
  echo "could not read subjects off the TOPICS-STATE stream; refusing to report this install as provisioned" >&2
  exit 1
fi
if ! printf '%s' "${topics_state_json}" | grep -Eq '"a2a\.topics\.(>|agent\.(>|platform\.(>|\*|topology-skew)))"'; then
  report_findings="${report_findings}${report_findings:+,}\"` + a2aProvisionReportTopicsStateSubjectKey + `\":{\"` + a2aProvisionReportMissingKey + `\":1}"
  echo "NOTE: TOPICS-STATE does not carry subject ` + a2aTopologySkewSubject + `." >&2
  echo "  Provisioning does not change an existing stream's subjects; to append the subject to its current subjects:" >&2
  echo "    nats stream edit TOPICS-STATE --subjects=\"${topics_state_subjects},` + a2aTopologySkewSubject + `\"" >&2
fi
#
# PROFILE_SUBMITS older than this render: read its live max age back. The
# dispatcher keeps a finished task's tombstone for the max age the operator
# renders, and a submission still on the stream past its tombstone would be
# run again; provisioning never changes its max age (lowering a max age evicts
# queued submissions), so a stream an older operator created longer than this
# render's ` + strconv.Itoa(int(a2aProfileSubmitMaxAge/time.Second)) + `s is reported, and the operator
# renders the longer one (#4948). 0 is no age limit. Same stance as the
# extractors above: an answer with no readable max_age FAILS.
submits_json="$($NATS stream info PROFILE_SUBMITS --json | tr -d ' \t\r\n')"
live_submit_max_age_ns="$(printf '%s' "${submits_json}" \
  | grep -o '"max_age":[0-9]\{1,\}' | head -n1 | cut -d: -f2 || true)"
if [ -z "${live_submit_max_age_ns}" ]; then
  echo "could not read max_age off the PROFILE_SUBMITS stream; refusing to report this install as provisioned" >&2
  exit 1
fi
live_submit_max_age=$((live_submit_max_age_ns / 1000000000))
if [ "${live_submit_max_age_ns}" = "0" ] || [ "${live_submit_max_age}" -gt ` + strconv.Itoa(int(a2aProfileSubmitMaxAge/time.Second)) + ` ]; then
  report_findings="${report_findings}${report_findings:+,}\"` + a2aProvisionReportSubmitMaxAgeKey + `\":{\"` + a2aProvisionReportLiveKey + `\":${live_submit_max_age}}"
  echo "NOTE: PROFILE_SUBMITS keeps submissions for ${live_submit_max_age}s (0 is no limit); this render creates it at ` + strconv.Itoa(int(a2aProfileSubmitMaxAge/time.Second)) + `s." >&2
  echo "  The dispatcher is told the longer one, so a finished task's tombstone outlives its submission." >&2
fi
# TASKS and TOPICS-JOURNAL above this render's byte caps (#4476). An existing
# stream keeps the cap it was created with: this principal cannot edit a
# stream (no STREAM.UPDATE; see the provision identity), so the gap is
# reported with the edit that closes it and whether applying it now is safe.
# max_bytes with discard=old evicts only what is over it, so a lower is safe
# while the stream holds under half the new cap, which leaves room for writes
# between the read and the edit. A stream at or under the cap is left alone,
# whoever sized it. An unreadable answer FAILS, like the extractors above.
cap_check() { # stream want
  cap_stream=$1
  cap_want=$2
  cap_over=0
  cap_json="$($NATS stream info "${cap_stream}" --json | tr -d ' \t\r\n')"
  cap_live="$(printf '%s' "${cap_json}" | grep -o '"max_bytes":-\{0,1\}[0-9]\{1,\}' | head -n1 | cut -d: -f2 || true)"
  cap_held="$(printf '%s' "${cap_json}" | grep -o '"bytes":[0-9]\{1,\}' | head -n1 | cut -d: -f2 || true)"
  if [ -z "${cap_live}" ] || [ -z "${cap_held}" ]; then
    echo "could not read max_bytes and bytes off the ${cap_stream} stream; refusing to report this install as provisioned" >&2
    exit 1
  fi
  if [ "${cap_live}" = "-1" ] || [ "${cap_live}" -gt "${cap_want}" ]; then
    cap_over=1
  fi
}
` + a2aProvisionCapLowerBlock(a2aTasksStream, a2aProvisionReportTasksMaxBytesKey, a2aTasksMaxBytes) +
		a2aProvisionCapLowerBlock(a2aTopicsJournalStream, a2aProvisionReportTopicsJournalMaxBytesKey, a2aTopicsJournalMaxBytes) + `report="{${report_findings}}"
# Written only where the kubelet has mounted the file: outside a pod there is
# nothing to write to, and a copy of a report is not a reason to fail a fully
# provisioned bus. Nor is a write that fails (a full or faulting disk under
# the kubelet's file): under set -e that would exit 1 on a bus this script
# just finished provisioning, and exit 1 matches no podFailurePolicy rule, so
# the Job would burn its backoff into BackoffLimitExceeded. A pod that has no
# file, or whose write failed, leaves no message, and the reconcile logs that
# rather than reading it as clean.
if [ -w "` + a2aProvisionTerminationLogPath + `" ]; then
  printf '%s' "${report}" > "` + a2aProvisionTerminationLogPath + `" \
    || echo "WARNING: could not write the provision report to the termination log; the log above is this run's only record" >&2
fi

` + readNote + `required_consumers=` + strconv.Itoa(a2aTasksConsumerBudget(agent)) + `
` + liveConsumersRead + `if [ "${live_consumers}" != "-1" ] && [ "${live_consumers}" -lt "${required_consumers}" ]; then
  echo "TASKS holds max_consumers=${live_consumers} but this PlatformAgent needs ${required_consumers}:" >&2
  echo "  ` + sessionsIs + `, each session ` + perSessionWhat + `," >&2
` + warmNote + `  echo "  plus ` + reserve + ` reserved for the standing durables, the web rail and tasks/get replays." >&2
` + bridgeNote + `  echo "Provisioning does not change this limit on an existing stream. A nats-server before 2.12" >&2
  echo "  refuses any max_consumers change on a stream that exists:" >&2
  echo "  \"stream configuration update can not change MaxConsumers\"" >&2
  echo "On a bus whose servers all run 2.12 or later the change is accepted, but provisioning" >&2
  echo "  does not make it yet." >&2
` + fitsInRefusal + workersFit + `  if [ "${fits}" -ge 1 ]; then
    echo "So either lower spec.harness.tuning.maxSessions to at most ${fits} - the most a" >&2
    echo "  stream holding ${live_consumers} consumers has room for, with ` + reserve + ` of them reserved and" >&2
    echo "  the rest going ` + perSession + ` to a session - or delete the TASKS stream and provision again." >&2
  else
    echo "Lowering spec.harness.tuning.maxSessions will not fit it either: the field's" >&2
    echo "  minimum is 1, and one session still needs ` + oneSession + oneSessionAt + `, more than this stream holds." >&2
` + thatLeaves + `  fi
` + thirdLever + `  echo "This script creates every stream it does not find, and it does that before these" >&2
  echo "  checks, so the next run recreates TASKS at ` + strconv.Itoa(a2aTasksMaxConsumers(agent)) + `. Deleting the stream discards the" >&2
  echo "  tasks it is holding - the 72h task history the design treats as the audit" >&2
  echo "  substrate - which is why provisioning will not do it on an operator's behalf." >&2
` + finishesOnItsOwn + `  echo "Deleting TASKS does not finish on its own. It takes three steps, in this order:" >&2
  echo "  1. delete the stream." >&2
  echo "  2. get provisioning to run again - that is what recreates it, and nothing re-reads" >&2
  echo "     the bus until this Job runs. Delete the Job to re-run it now, or leave it and the" >&2
  echo "     24h TTL will." >&2
  echo "  3. once TASKS is back, the operator restarts the clients holding a durable consumer" >&2
  echo "     on it, if it saw the stream missing on three five-minute polls in a row. After a" >&2
  echo "     quicker fix (deleted and recreated inside 15 minutes), restart them yourself:" >&2
  echo "       kubectl rollout restart deployment/` + a2aGatewayName(agent) + ` -n ` + agent.Namespace + `" >&2
  echo "     and, where a Hermes bridge sidecar runs, the agent workload ` + agent.Name + `-gateway" >&2
  echo "     (a Deployment or a StatefulSet, depending on the spec) with it." >&2
  echo "     Deleting a stream deletes every consumer on it, and neither client re-creates" >&2
  echo "     one: the consume underneath them carries no error handler, so a deleted consumer" >&2
  echo "     ends the subscription with nothing logged. Without a restart the gateway goes on" >&2
  echo "     accepting delegations and spawning session pods while relaying no events, the" >&2
  echo "     bridge dispatches nothing, and the CR reads Ready over both. Session pods" >&2
  echo "     recover by themselves, which hides it rather than helping." >&2
  echo "     The gateway, restarted early, waits for TASKS and its durable and binds once this" >&2
  echo "     Job has made them. The bridge can restart in a loop until TASKS is back, so restart" >&2
  echo "     its workload after the stream is back." >&2
  # Exit 2, and the convention it establishes: 2 means "this will fail the
  # same way next time", anything else is worth retrying. The Job's
  # podFailurePolicy matches on 2 and fails the Job from the first pod
  # (buildA2AProvisionJob), so a refusal nothing about a re-run can change
  # does not spend the backoffLimit before it is heard. This refusal is in
  # that class: the budget's two inputs, maxSessions and the bridge's worker
  # count, and the stream's max_consumers are all fixed until an operator
  # lowers maxSessions, declares the bridge sidecar with fewer workers where
  # it declared more than the default, or recreates the stream, and
  # provisioning does none of those. Note that
  # set -euo pipefail exits with the failing command's own status, which is
  # usually not 2, so an unexpected failure stays on the retry budget. The
  # bus reshape treats a Job failed on this exit as provisioned for a
  # reshape, which fixes exactly this (busProvisionRefusedOnlyForWidth), and
  # checks the bus holds every stream besides, since a shell error can exit
  # 2 too. TestTheProvisionScriptExitsTwoOnlyAtTheConsumerGate keeps this the
  # script's only explicit exit 2.
  exit 2
fi

echo "a2a provisioning complete"
`
}

// a2aProvisionSessionsFitBlock is the provision script's read of TASKS'
// max_consumers off tasks_json and its sessions-fit arithmetic: fits is how
// many sessions the live stream has room for beside reserve at perSession
// each, a2aSessionsFit in shell, with a2aSessionsFitUnbounded for a stream
// with no limit. The closing check's refusal quotes it.
// TestTheProvisionScriptFitsWhatTheOperatorFits runs this block under bash
// against the Go function, so the operator's fitted cap and the number the
// refusal tells an operator to lower maxSessions to cannot drift apart.
func a2aProvisionSessionsFitBlock(reserve, perSession, warm, maxSessions int) string {
	r, p := strconv.Itoa(reserve), strconv.Itoa(perSession)
	warmFit := ""
	if warm > 0 {
		// a2aWarmSessionsFit at the cap the operator fits from ${fits}:
		// the consumers it leaves spare, held to the warm pods asked for and
		// to the cap less one.
		warmFit = `cap_fit="${fits}"
if [ "${cap_fit}" -gt ` + strconv.Itoa(maxSessions) + ` ]; then
  cap_fit=` + strconv.Itoa(maxSessions) + `
fi
if [ "${cap_fit}" -lt 0 ]; then
  cap_fit=0
fi
warm_fits=` + strconv.Itoa(warm) + `
if [ "$((cap_fit - 1))" -lt "${warm_fits}" ]; then
  warm_fits=$((cap_fit - 1))
fi
if [ "${live_consumers}" != "-1" ] && [ "$(( (live_consumers - ` + r + ` - cap_fit * ` + p + `) / ` + strconv.Itoa(a2aTasksConsumersPerWarmSession) + ` ))" -lt "${warm_fits}" ]; then
  warm_fits=$(( (live_consumers - ` + r + ` - cap_fit * ` + p + `) / ` + strconv.Itoa(a2aTasksConsumersPerWarmSession) + ` ))
fi
if [ "${warm_fits}" -lt 0 ]; then
  warm_fits=0
fi
`
	}
	return a2aProvisionLiveConsumersRead + `if [ "${live_consumers}" = "-1" ]; then
  fits=` + strconv.Itoa(a2aSessionsFitUnbounded) + `
else
  fits=$(( (live_consumers - ` + r + `) / ` + p + ` ))
fi
` + warmFit
}

// a2aFitWarmSessions is the warm pod count the fit funds from spare
// consumers (a2aWarmSessionsFit): the requested count on the session route,
// where a warm pool runs, and none on the platform route.
func a2aFitWarmSessions(route string, agent *agentv1alpha1.PlatformAgent) int {
	if route != agentv1alpha1.DefaultRouteSession {
		return 0
	}
	return resolveA2AWarmSessionsRequested(agent)
}

// a2aProvisionLiveConsumersRead is the provision script's read of TASKS'
// max_consumers off tasks_json, refusing when it finds none.
const a2aProvisionLiveConsumersRead = `live_consumers="$(printf '%s' "${tasks_json}" \
  | grep -o '"max_consumers":-\{0,1\}[0-9]\{1,\}' | head -n1 | cut -d: -f2 || true)"
if [ -z "${live_consumers}" ]; then
  echo "could not read max_consumers off the TASKS stream; refusing to report this install as provisioned" >&2
  exit 1
fi
`

// a2aProvisionCapLowerBlock is the provision script's report for one
// stream's byte cap, after cap_check has read it (#4476). Provisioning does
// not edit an existing stream: the provision principal holds no
// STREAM.UPDATE, since UPDATE can tighten any limit and evict, which is the
// PURGE that principal refuses itself (spec-nats-deployment.md). So a stream
// above this render's cap is reported, and the report says whether lowering
// it now is safe: under half the new cap held, the lower evicts nothing.
func a2aProvisionCapLowerBlock(stream, key string, want int64) string {
	w := strconv.FormatInt(want, 10)
	return `cap_check ` + stream + ` ` + w + `
if [ "${cap_over}" = "1" ]; then
  cap_safe=0
  if [ "${cap_held}" -lt $((` + w + ` / 2)) ]; then
    cap_safe=1
    echo "NOTE: ` + stream + ` carries max_bytes=${cap_live}, above this render's ` + w + `. It holds ${cap_held} bytes, under half" >&2
    echo "  the new cap, so lowering it now evicts nothing. Provisioning does not edit an existing stream:" >&2
  else
    echo "NOTE: ` + stream + ` carries max_bytes=${cap_live}, above this render's ` + w + `. It holds ${cap_held} bytes, half the" >&2
    echo "  new cap or more, and a lower that close to what it holds could evict. Once it holds less:" >&2
  fi
  echo "    nats stream edit ` + stream + ` --max-bytes=` + a2aNATSCLIBytes(want) + `" >&2
  report_findings="${report_findings}${report_findings:+,}\"` + key + `\":{\"` + a2aProvisionReportLiveKey + `\":${cap_live},\"` +
		a2aProvisionReportHeldKey + `\":${cap_held},\"` + a2aProvisionReportWantKey + `\":` + w + `,\"` + a2aProvisionReportSafeKey + `\":${cap_safe}}"
fi
`
}

// buildA2AProvisionJob runs the provisioning script against the rendered NATS.
// The name carries a digest of the rendered spec (a2aProvisionJobName) so a
// changed render is a new Job — Jobs are immutable — and completed runs clean
// themselves up via TTL. The TTL has a known cost, chosen not overlooked: once
// it removes the Job, the next reconcile's create-if-absent re-runs the
// (idempotent) script under the same name, so a standing next install
// re-proves its provisioning roughly daily. Re-proving is not all it does.
// The TTL removes a FAILED Job on the same clock, and the closing block's
// max_consumers refusal is deterministic and now fails the Job from its
// first pod (the podFailurePolicy below), so the daily re-create is the only
// thing that ever re-checks that refusal — against a stream an operator has
// since recreated, or a maxSessions -- or a declared bridge worker count --
// that has come down to fit the stream that is there. That churn is one short-lived pod a day; the alternative —
// a Job kept forever as the done-marker — trades it for permanent clutter, a
// stale-looking object in every kubectl listing, and a refusal that never
// looks again.
//
// The digest covers everything this function renders into the spec: the
// script, the image, the uid and security contexts, env, volumes, mounts,
// backoffLimit, the restart and pod failure policies, and the TTL. What becomes of the generation the render has
// moved past depends on how far that generation got, and one case is why the
// rename on its own is not enough. A completed one leaves by TTL; one whose
// pod ran and failed runs out its backoffLimit and then leaves by TTL; one
// whose pod never ran — an unpullable image, an unschedulable pod, an
// admission refusal — has no terminal condition for the TTL to start from
// and would sit in Pending until the agent is deleted,
// holding one slot in the namespace pod quota the whole time. That last case
// is the image override scenario this digest exists for, and it is why
// reconcileA2A sweeps superseded generations by label, keeping only the
// current render's name (deleteA2AProvisionJobs), after ensuring the Job this
// function builds rather than before it — so a reconcile leaves N+1 of them
// for a moment, never zero. Two things hold alongside that sweep: the status
// scan in reconcileA2A reads the current name only, so a Failed condition on
// a generation the sweep is about to remove never reaches the phase.
//
// What the digest does not cover is what is on the bus. Creation is
// create-only convergence: the script's `info || add` lines make re-runs
// clean but do NOT edit a stream that already exists, so a retention or
// subject change in a later payload reaches fresh installs only. A byte cap
// above the render's is reported with the edit and whether applying it is
// safe (a2aProvisionCapLowerBlock, #4476). Migrating an
// existing install is a manual `nats stream edit` — stage 1 accepts that and
// says it here rather than implying the digest-rename re-provisions.
//
// This is the five-token form. reconcileA2A creates a2aProvisionJobForm with
// the third filter a2aProfileSupervisorFormAndHold gives, so code that looks
// up the current Job by name derives the form the same way (#8956).
func buildA2AProvisionJob(agent *agentv1alpha1.PlatformAgent) *batchv1.Job {
	return a2aProvisionJobForm(agent, false, a2aCapBucketMinAge)
}

// a2aProvisionJobForm is buildA2AProvisionJob with the relay durable's
// third filter when profileForm is set (#5301), and capAge the cap bucket's
// age (a2aCapBucketAge, #8910). The script and its env are part of the Job's
// digested name, so the filter's arrival or a new age is a new Job and a
// fresh run, and the durable add updates the existing durable to three
// filters.
func a2aProvisionJobForm(agent *agentv1alpha1.PlatformAgent, profileForm bool, capAge time.Duration) *batchv1.Job {
	script := a2aProvisionScriptForm(agent, profileForm)

	job := &batchv1.Job{
		TypeMeta:   metav1.TypeMeta{APIVersion: "batch/v1", Kind: "Job"},
		ObjectMeta: metav1.ObjectMeta{Namespace: agent.Namespace, Labels: a2aLabels(agent, "provision")},
		Spec: batchv1.JobSpec{
			BackoffLimit:            ptr.To(int32(20)),
			TTLSecondsAfterFinished: ptr.To(int32(86400)),
			// Exit 2 is the script saying "this will fail the same way next
			// time" (its closing block), and this is what makes the Job
			// believe it. The refusal it can reach there — a TASKS stream
			// whose max_consumers is below this CR's budget — depends on two
			// numbers neither the script nor a retry can move, so the
			// backoffLimit below would spend twenty pods and roughly ninety
			// minutes on it, during which the CR still reads Ready while the
			// bus is known too short for the concurrency it advertises. This
			// fails the Job on the first pod instead, so the phase says so
			// immediately.
			//
			// The backoffLimit stays 20 and still means what it meant: any
			// other status — NATS unreachable, a dial timeout, whatever
			// `set -euo pipefail` hands back from an unexpected command
			// failure — matches no rule here and is retried.
			//
			// The TTL is deliberately left on this path: once it removes the
			// Failed Job, create-if-absent builds the identical Job again,
			// which is how an install whose TASKS an operator has since
			// deleted provisions itself without anyone touching the CR.
			//
			// restartPolicy has to be Never for the API server to accept a
			// podFailurePolicy at all ("This field cannot be used in
			// combination with restartPolicy=OnFailure"), which changes what
			// a retry looks like: each one is a fresh pod rather than a
			// container restart inside the same one, so a transient failure
			// leaves its pod behind, logs and all, until the Job is cleaned
			// up.
			PodFailurePolicy: &batchv1.PodFailurePolicy{
				Rules: []batchv1.PodFailurePolicyRule{{
					Action: batchv1.PodFailurePolicyActionFailJob,
					OnExitCodes: &batchv1.PodFailurePolicyOnExitCodesRequirement{
						Operator: batchv1.PodFailurePolicyOnExitCodesOpIn,
						Values:   []int32{2},
					},
				}},
			},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: a2aLabels(agent, "provision")},
				Spec: corev1.PodSpec{
					ImagePullSecrets: resolveImagePullSecrets(agent.Spec.Deployment),
					RestartPolicy:    corev1.RestartPolicyNever,
					// Its own ServiceAccount, holding no RBAC at all: the
					// token exists to authenticate to the bus, not to talk to
					// the API server. Automount stays off and the bus token is
					// an explicit projected volume, so the only credential in
					// this pod is the audience-bound one it actually needs.
					ServiceAccountName:           a2aProvisionServiceAccountName(agent),
					AutomountServiceAccountToken: ptr.To(false),
					SecurityContext: &corev1.PodSecurityContext{
						SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
						RunAsNonRoot:   ptr.To(true),
						RunAsUser:      ptr.To(int64(1000)),
					},
					// The nats CLI wants a writable HOME for its context
					// directory even when every call passes --server, so the
					// hardened read-only root needs somewhere to point it.
					Volumes: []corev1.Volume{a2aBusTokenVolumeSource(), a2aNATSCABundleVolume(agent), {
						Name:         "tmp",
						VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{SizeLimit: ptr.To(resource.MustParse(a2aProvisionTmpSizeLimit))}},
					}},
					Containers: []corev1.Container{{
						Name:            a2aProvisionContainerName,
						Image:           a2aProvisionImage(),
						Command:         []string{"sh", "-c", script},
						SecurityContext: hardenedSecurityContext(),
						Resources:       a2aProvisionResources(),
						// nats-box ships WORKDIR /root and declares no USER,
						// so it expects to run as root (measured with
						// `crane config` on 0.20.2). The pod above runs it as
						// 1000, which cannot so much as stat a 0700 root-owned
						// directory: the Job died on "stat .: permission
						// denied" after printing its provisioning JSON, and a
						// fresh next install came up with a healthy bus and no
						// streams at all (#1259).
						//
						// An image's WORKDIR is chosen for the user that image
						// expects, so a render overriding the user owns the
						// working directory too. See hardenedSecurityContext().
						// This container wants a writable one rather than
						// merely a traversable one, because it is also the nats
						// CLI's HOME.
						WorkingDir: a2aProvisionWritablePath,
						Env: []corev1.EnvVar{{
							Name: "HOME", Value: a2aProvisionWritablePath,
						}, {
							Name: "XDG_CONFIG_HOME", Value: a2aProvisionWritablePath,
						}, {
							// The ServiceAccount this Job claims to be.
							// Unverified by construction: the callout
							// derives the real identity from the TokenReview
							// and never reads this. It is here so the
							// connection is legible in a server-side log,
							// not as any part of the decision.
							Name:  "BUS_USER",
							Value: a2aServiceAccountName(agent.Namespace, a2aProvisionServiceAccountName(agent)),
						}, {
							// Every stream and bucket the script creates takes
							// this, never a literal: one copy per server, up to
							// three (a2aStreamReplicas).
							Name:  a2aStreamReplicasEnv,
							Value: strconv.Itoa(a2aStreamReplicas(agent)),
						}, {
							// The cap bucket's age in seconds
							// (a2aCapBucketAge): what the script creates
							// the bucket with. An env var rather than script text, so a
							// change of bound is a new Job name and a run,
							// and a profile change that leaves it at the
							// floor is neither.
							Name:  a2aCapBucketMaxAgeEnv,
							Value: strconv.FormatInt(int64(capAge/time.Second), 10),
						}},
						VolumeMounts: []corev1.VolumeMount{
							{Name: "tmp", MountPath: a2aProvisionWritablePath},
							a2aBusTokenVolumeMount(),
							a2aNATSCABundleMount(),
						},
					}},
				},
			},
		},
	}
	job.Name = a2aProvisionJobName(agent, job.Spec)
	return job
}

// a2aProvisionJobName derives the provision Job's name from a digest of its
// rendered spec. The name is the only lever the operator has on this object:
// a Job's pod template is immutable and reconcileA2A creates the Job only when
// nothing exists under that name, so a rendered change reaches an existing
// install only by producing a new name. Until #1347 the digest covered the
// script alone, and a change to anything else in the pod spec — the image,
// the uid, a securityContext field, env, a mount, WorkingDir — rendered a Job
// with the name already on the cluster and silently never took effect; the
// #1259 WorkingDir fix sat undelivered on a live install until someone deleted
// the Job by hand. The digest is over the whole JobSpec rather than the
// template alone because backoffLimit and the TTL are exactly as unreachable
// under create-only convergence.
//
// json.Marshal is the serializer because it is deterministic for these
// types: struct fields in declaration order, map keys sorted (the template's
// labels are the only map), and nothing in the render is time- or
// randomness-derived — the one Secret reference is by name and key, not by
// value. Determinism is the property that matters most here: a digest that
// moved between two renders of the same agent would create a Job on every
// reconcile, which TestA2AProvisionJobNameIsDeterministic pins. No error
// return, for the reason scopedSAPoolJSON gives: every field is an API type
// the server itself round-trips through JSON, a builder has nowhere to put an
// error, and a Marshal failure would show up as every render digesting the
// same bytes, which TestA2AProvisionJobNameTracksThePodSpec catches.
func a2aProvisionJobName(agent *agentv1alpha1.PlatformAgent, spec batchv1.JobSpec) string {
	rendered, _ := json.Marshal(spec)
	sum := sha256.Sum256(rendered)
	return agent.Name + a2aProvisionJobNameInfix + hex.EncodeToString(sum[:])[:a2aProvisionJobNameHashLength]
}

// reportA2AProvisionFindings turns what the provision script found about the
// live bus into an Event on the PlatformAgent, once per Job run. The script
// leaves its findings as one line of JSON on its container's termination
// message (the closing block of a2aProvisionScript); this reads it off the
// Job's succeeded pod on the first pass that sees the Job complete, records
// an Event for each finding it knows, and stamps the Job so no later pass
// over the same completed Job repeats it. A Job the TTL removes and
// create-if-absent runs again is a new run with no stamp, which is how an
// unfixed gap is reported roughly daily rather than once and never again.
//
// An Event and not a condition, on the line drawn at the Recorder field: the
// gap is a fact about the live stream that a Job discovered, not a state this
// reconcile converges on or could re-derive without running the Job.
//
// Best effort throughout, because nothing here changes what the render did
// or what the phase says. A report the operator cannot deliver is logged; the
// Job is left unstamped where a retry can still deliver it (a pod not visible
// yet, for a2aProvisionReportGrace after the completion) and stamped where it
// cannot (a message the script did not write, a pod that is gone, a finding
// the reader cannot trust). The pods come through podReader and the Job came
// through a2aReader, so both the report and the stamp are read live: this
// runs once per Job, and an informer over every Pod in the cluster is not
// what it costs.
func (r *PlatformAgentReconciler) reportA2AProvisionFindings(ctx context.Context, agent *agentv1alpha1.PlatformAgent, job *batchv1.Job) {
	if job.Annotations[a2aProvisionReportAnnotation] != "" {
		return
	}
	log := logf.FromContext(ctx).WithValues("job", job.Name)
	// By the Job's UID as well as its name, the selector the Job controller
	// itself uses: a Job deleted by hand and re-created under the same
	// digested name can share the namespace with the previous Job's pods
	// until the garbage collector reaches them, and a report read off one
	// of those would be the previous run's.
	pods := &corev1.PodList{}
	if err := r.podReader().List(ctx, pods, client.InNamespace(job.Namespace), client.MatchingLabels{
		batchv1.JobNameLabel:       job.Name,
		batchv1.ControllerUidLabel: string(job.UID),
	}); err != nil {
		log.Error(err, "could not list the A2A provision Job's pods; its report waits for the next pass")
		return
	}
	message, found := a2aProvisionTerminationMessage(pods.Items)
	if !found && !a2aProvisionPodVanished(job, time.Now()) {
		log.Info("the A2A provision Job is complete but none of its pods reads succeeded yet; its report waits for the next pass")
		return
	}
	outcome := a2aProvisionReportOutcomeClean
	if !found {
		// The pod that completed the Job is gone (the pod garbage collector
		// after a node scale-down, a cleanup of Succeeded pods, a hand
		// delete) and its message with it. Stamped, so the Job is not
		// re-listed on every pass for the rest of its TTL; the TTL's re-run
		// reports the gap again while it stands.
		log.Info("the A2A provision Job's succeeded pod is gone, and its termination message with it; nothing from this Job run reaches the PlatformAgent's Events")
		outcome = a2aProvisionReportOutcomeUnreadable
	} else if findings, err := parseA2AProvisionReport(message); err != nil {
		log.Error(err, "the A2A provision pod's termination message is not a report; nothing from this Job run reaches the PlatformAgent's Events")
		outcome = a2aProvisionReportOutcomeUnreadable
	} else {
		if findings.tasksSubjectCap != nil {
			r.recordEvent(agent, corev1.EventTypeWarning, reasonTasksSubjectCapMissing, findings.tasksSubjectCap.eventMessage(job.Name))
			outcome = a2aProvisionReportOutcomeReported
		}
		if findings.topicsStateSubjectMissing {
			if added, checked, err := r.appendTopicsStateSubjects(ctx, agent); err == nil && checked {
				if len(added) > 0 {
					r.recordEvent(agent, corev1.EventTypeNormal, reasonTopicsStateSubjectsAppended,
						fmt.Sprintf(topicsStateSubjectsAppendedEventMessage, job.Name, strings.Join(added, topicsStateSubjectsJoinSep)))
					outcome = a2aProvisionReportOutcomeReported
				}
			} else {
				if err != nil {
					log.Error(err, topicsStateAppendFailedLogMsg)
				}
				r.recordEvent(agent, corev1.EventTypeWarning, reasonTopicsStateSubjectMissing,
					fmt.Sprintf(topicsStateSubjectEventMessage, job.Name, a2aTopologySkewSubject, a2aTopologySkewSubject))
				outcome = a2aProvisionReportOutcomeReported
			}
		}
		for _, f := range []*streamCapFinding{findings.tasksMaxBytes, findings.topicsJournalMaxBytes} {
			if f == nil {
				continue
			}
			eventType, reason, message := f.event(job.Name)
			r.recordEvent(agent, eventType, reason, message)
			outcome = a2aProvisionReportOutcomeReported
		}
		r.recordProfileSubmitMaxAge(ctx, agent, findings.submitMaxAge)
	}
	patch := client.MergeFrom(job.DeepCopy())
	if job.Annotations == nil {
		job.Annotations = map[string]string{}
	}
	job.Annotations[a2aProvisionReportAnnotation] = outcome
	if err := r.Patch(ctx, job, patch); err != nil {
		log.Error(err, "could not stamp the A2A provision Job as reported; the next pass reports it again")
	}
}

// recordProfileSubmitMaxAge keeps what a readable report said about
// PROFILE_SUBMITS' live max age on the PlatformAgent's status, for
// desiredDispatchConfig: the value when the stream is longer than this
// render's, absent when it isn't. Only a readable report changes it; one the
// operator could not read leaves the last value. Best effort, like the rest
// of the report: a failed write is logged, and the Job's next run reports it
// again.
func (r *PlatformAgentReconciler) recordProfileSubmitMaxAge(ctx context.Context, agent *agentv1alpha1.PlatformAgent, live *int64) {
	have := agent.Status.ProfileSubmitMaxAgeSeconds
	if (have == nil && live == nil) || (have != nil && live != nil && *have == *live) {
		return
	}
	// The patch goes through a copy: its answer, the stored status, would
	// otherwise replace this pass's in-memory status, everything resolved
	// and not yet written (the bus's count, a migration's progress). Only
	// the field and the version the write made are carried back, and only
	// from a write against the version this pass read: carried from a write
	// over a status someone changed since (a poller), the version would let
	// the pass's final full write go over that change instead of conflicting.
	patch := client.MergeFromWithOptions(agent.DeepCopy(), client.MergeFromWithOptimisticLock{})
	written := agent.DeepCopy()
	written.Status.ProfileSubmitMaxAgeSeconds = live
	if err := r.Status().Patch(ctx, written, patch); err != nil {
		logf.FromContext(ctx).Error(err, "could not record PROFILE_SUBMITS' live max age; the provision Job's next run reports it again")
		return
	}
	agent.Status.ProfileSubmitMaxAgeSeconds = written.Status.ProfileSubmitMaxAgeSeconds
	agent.ResourceVersion = written.ResourceVersion
}

// a2aProvisionReport is the shape of the script's termination message: an
// object keyed by finding, each finding an object of integer fields. The
// script writes {} when it found nothing.
type a2aProvisionReport map[string]map[string]int64

// tasksSubjectCapFinding is the one finding the reader knows, read out of
// the report and checked. live is the cap the script read off the stream:
// 0 or -1, the two spellings of no limit and the only values the script
// writes under this key. want is the cap the pod's own script was rendered
// with; it is carried for the Event to remark on when it differs, and is
// not what the Event tells the operator to apply (eventMessage).
type tasksSubjectCapFinding struct {
	live    int64
	want    int64
	hasWant bool
}

// eventMessage is the Event's text for this finding. The remedy names this
// binary's a2aTasksMaxMsgsPerSubject, never the pod's want: a report that
// could steer the remedy could steer it to 0, which to nats is no limit.
func (f *tasksSubjectCapFinding) eventMessage(jobName string) string {
	message := fmt.Sprintf(tasksSubjectCapEventMessage, jobName, f.live, a2aTasksMaxMsgsPerSubject, a2aTasksMaxMsgsPerSubject)
	if f.hasWant && f.want != int64(a2aTasksMaxMsgsPerSubject) {
		message += fmt.Sprintf(tasksSubjectCapRenderedDiffers, f.want)
	}
	return message
}

// a2aProvisionFindings is what parseA2AProvisionReport read out of one
// report: each finding the reader knows, absent when the script did not
// write it. All nil/false is the clean report, {}.
type a2aProvisionFindings struct {
	tasksSubjectCap           *tasksSubjectCapFinding
	topicsStateSubjectMissing bool
	// submitMaxAge is PROFILE_SUBMITS' live max age in seconds when the
	// script found it longer than this render's (0: no age limit), else nil.
	submitMaxAge *int64
	// tasksMaxBytes and topicsJournalMaxBytes are the byte-cap findings,
	// present when the stream was above the pod's cap (#4476).
	tasksMaxBytes         *streamCapFinding
	topicsJournalMaxBytes *streamCapFinding
}

// streamCapFinding is one stream's byte-cap finding. live is the max_bytes
// the script read (-1 for none), held the bytes it held, want the render's
// cap the pod's script compared against, safe whether it held under half of
// it. render is this binary's cap for the stream, which the remedy names.
type streamCapFinding struct {
	stream string
	live   int64
	held   int64
	want   int64
	safe   bool
	render int64
}

// event is the finding's Warning Event, with the edit naming this render's
// cap.
func (f *streamCapFinding) event(jobName string) (string, string, string) {
	live := strconv.FormatInt(f.live, 10)
	if f.live == -1 {
		live = "no limit"
	}
	format := streamCapUnsafeMessage
	if f.safe {
		format = streamCapSafeMessage
	}
	return corev1.EventTypeWarning, reasonStreamCapAboveRender, fmt.Sprintf(format, jobName, f.stream, live, f.render, f.held, f.stream, a2aNATSCLIBytes(f.render))
}

// parseStreamCapFinding reads one byte-cap finding: every field present, a
// live max_bytes that is none (-1) or positive, bytes held not negative, a
// positive want, and safe 0 or 1. Anything else is not a report the script
// writes.
func parseStreamCapFinding(message, key, stream string, render int64, fields map[string]int64) (*streamCapFinding, error) {
	live, okLive := fields[a2aProvisionReportLiveKey]
	held, okHeld := fields[a2aProvisionReportHeldKey]
	want, okWant := fields[a2aProvisionReportWantKey]
	safe, okSafe := fields[a2aProvisionReportSafeKey]
	if !okLive || !okHeld || !okWant || !okSafe || (live != -1 && live <= 0) || held < 0 || want <= 0 || (safe != 0 && safe != 1) {
		return nil, fmt.Errorf("the provision pod's termination message %q carries a %s finding the script does not write", message, key)
	}
	return &streamCapFinding{stream: stream, live: live, held: held, want: want, safe: safe == 1, render: render}, nil
}

// parseA2AProvisionReport reads the termination message and returns the
// findings in it, none when the report is clean, and an error when the
// message is not a report the reader can act on. An empty message is an
// error rather than an empty report: the script writes {} when it found
// nothing, so nothing at all means the script never got to write, and the
// caller should say so rather than call the install clean. A per-subject-cap
// finding with no live cap, or a live cap other than the two the script
// writes under this key (0 and -1, the two spellings of no limit; anything
// positive is a bound, not the gap, and any other negative is nothing nats
// reports), is an error too, with the message quoted: the reader does not
// fill in a field the pod left out, because the field it would fill in
// steers the remedy, and it does not quote a number the script has no way
// to have written. The TOPICS-STATE finding is a marker and nothing else
// (`missing: 1`); any other value under its key is not a report the script
// writes. A bare JSON null is an error and not a clean report: it decodes to
// no object at all, and the script's clean report is {}.
func parseA2AProvisionReport(message string) (a2aProvisionFindings, error) {
	var findings a2aProvisionFindings
	if strings.TrimSpace(message) == "" {
		return findings, fmt.Errorf("empty termination message; the provision script wrote no report")
	}
	report := a2aProvisionReport{}
	if err := json.Unmarshal([]byte(message), &report); err != nil {
		return findings, fmt.Errorf("parsing the provision pod's termination message %q: %w", message, err)
	}
	if report == nil {
		// json.Unmarshal reads a bare null into a nil map, which a key
		// lookup cannot tell from {} on its own.
		return findings, fmt.Errorf("the provision pod's termination message is JSON null, not a report the script writes")
	}
	if fields, present := report[a2aProvisionReportTasksSubjectCapKey]; present {
		live, ok := fields[a2aProvisionReportLiveKey]
		if !ok {
			return findings, fmt.Errorf("the provision pod's termination message %q carries a %s finding with no %q field; not a report the script writes", message, a2aProvisionReportTasksSubjectCapKey, a2aProvisionReportLiveKey)
		}
		if live != 0 && live != -1 {
			return findings, fmt.Errorf("the provision pod's termination message %q carries a %s finding with %s=%d, not the gap the key names (0 or -1); not a report the script writes", message, a2aProvisionReportTasksSubjectCapKey, a2aProvisionReportLiveKey, live)
		}
		want, hasWant := fields[a2aProvisionReportWantKey]
		findings.tasksSubjectCap = &tasksSubjectCapFinding{live: live, want: want, hasWant: hasWant}
	}
	if fields, present := report[a2aProvisionReportTopicsStateSubjectKey]; present {
		if missing, ok := fields[a2aProvisionReportMissingKey]; !ok || missing != 1 {
			return findings, fmt.Errorf("the provision pod's termination message %q carries a %s finding without %s=1; not a report the script writes", message, a2aProvisionReportTopicsStateSubjectKey, a2aProvisionReportMissingKey)
		}
		findings.topicsStateSubjectMissing = true
	}
	if fields, present := report[a2aProvisionReportSubmitMaxAgeKey]; present {
		live, ok := fields[a2aProvisionReportLiveKey]
		if !ok || live < 0 || (live != 0 && live <= int64(a2aProfileSubmitMaxAge/time.Second)) {
			return findings, fmt.Errorf("the provision pod's termination message %q carries a %s finding without a %s longer than %ds or 0; not a report the script writes", message, a2aProvisionReportSubmitMaxAgeKey, a2aProvisionReportLiveKey, int64(a2aProfileSubmitMaxAge/time.Second))
		}
		findings.submitMaxAge = &live
	}
	if fields, present := report[a2aProvisionReportTasksMaxBytesKey]; present {
		f, err := parseStreamCapFinding(message, a2aProvisionReportTasksMaxBytesKey, a2aTasksStream, a2aTasksMaxBytes, fields)
		if err != nil {
			return findings, err
		}
		findings.tasksMaxBytes = f
	}
	if fields, present := report[a2aProvisionReportTopicsJournalMaxBytesKey]; present {
		f, err := parseStreamCapFinding(message, a2aProvisionReportTopicsJournalMaxBytesKey, a2aTopicsJournalStream, a2aTopicsJournalMaxBytes, fields)
		if err != nil {
			return findings, err
		}
		findings.topicsJournalMaxBytes = f
	}
	return findings, nil
}

// a2aProvisionPodVanished says whether a Complete Job whose succeeded
// provision pod the read did not return has lost that pod rather than not
// shown it yet.
// Gone means the Job controller counted the success (Succeeded is its count,
// written in the same status as Complete) and the completion is older than
// a2aProvisionReportGrace: past that, a pod a live read still does not return
// is one the pod garbage collector, a Succeeded-pod cleanup or a hand delete
// has taken. A counted success with no completion time is not a
// shape the Job controller writes; with nothing to bound the wait on it is
// read as gone rather than polled for the rest of the Job's TTL.
func a2aProvisionPodVanished(job *batchv1.Job, now time.Time) bool {
	if job.Status.Succeeded == 0 {
		return false
	}
	if job.Status.CompletionTime == nil {
		return true
	}
	return now.Sub(job.Status.CompletionTime.Time) >= a2aProvisionReportGrace
}

// a2aProvisionTerminationMessage finds the message the script left on the pod
// that completed the Job: the one whose provision container terminated with
// exit 0. A Job's earlier pods (a retry after NATS was not yet answering) are
// not the run that completed it, and are skipped.
func a2aProvisionTerminationMessage(pods []corev1.Pod) (string, bool) {
	for i := range pods {
		for _, cs := range pods[i].Status.ContainerStatuses {
			if cs.Name != a2aProvisionContainerName || cs.State.Terminated == nil || cs.State.Terminated.ExitCode != 0 {
				continue
			}
			return cs.State.Terminated.Message, true
		}
	}
	return "", false
}

// defaultA2AMaxSessions is spec.harness.tuning.maxSessions when unset; the
// CRD field's comment carries the sizing rationale. Keep it in step with the
// gateway's own default (a2a/gateway/config.go, arriving with the gateway
// PR) - the operator renders the value explicitly onto A2A_MAX_SESSIONS, so
// the gateway's own constant only governs runs outside the operator (the
// playground path).
const defaultA2AMaxSessions = 10

// The namespace pod quota adds headroom above the gateway's cap, because the
// quota is namespace-wide: that is the only shape a hostile pod-creator cannot
// dodge (ResourceQuota scopes select on fields the creator writes), so it must
// leave room for everything else that legitimately runs here. The headroom is
// derived rather than a constant (#3848): a fixed 16, sized for "roughly ten
// standing pods plus surge", stopped covering the release once the callouts,
// verifiers and console arrived and an install could add Hindsight and the
// GitHub minter, and the gateway's tenth session was refused by admission.
// a2aQuotaHeadroom is the sum of three parts:
//
//   - a2aStandingPods: what this operator keeps running for the agent;
//   - the chart's pods (its standing workloads in kube-agents.chartWorkloads:
//     the operator, LiteLLM and its replay proxy, Hindsight, the GitHub minter
//     and the web console, plus the surge pods each one's rollout can add,
//     since a chart bump rolls several in one upgrade), which only the chart
//     knows: it stamps them on the PlatformAgent as a2aChartPodsAnnotation,
//     and renders them in the a2aChartPodsConfigMapName ConfigMap, which the
//     operator reads in its own namespace for a CR without the annotation
//     (a2aQuotaAgent);
//   - a2aQuotaTransientMargin for what this operator starts beside the
//     standing pods, and the gateway's overshoot.
const (
	// a2aChartPodsAnnotation carries the chart's pod count, standing pods
	// plus their surges (charts/kube-agents/templates/platform-agent-cr.yaml,
	// from kube-agents.chartQuotaPods).
	a2aChartPodsAnnotation = "kubeagents.x-k8s.io/a2a-quota-chart-pods"
	// a2aChartPodsConfigMapName is the ConfigMap the chart renders in its
	// release namespace with the same count, under a2aChartPodsConfigMapKey
	// (charts/kube-agents/templates/a2a-quota-chart-pods.yaml). The operator
	// reads it when the CR carries no annotation: a PlatformAgent written by
	// hand in a release with platformAgent.enabled=false (#4883).
	a2aChartPodsConfigMapName = "a2a-quota-chart-pods"
	a2aChartPodsConfigMapKey  = "pods"
	// a2aDefaultChartPods stands in when neither that annotation, the chart's
	// ConfigMap nor the chart's workloads give a usable count (a PlatformAgent
	// in a namespace with no chart release, or an unreadable value): the
	// chart's default release, the operator and two LiteLLM replicas, and a
	// surge pod for each of the two Deployments. It errs high for a CR in a
	// namespace with no chart pods, which only loosens the bound. A
	// hand-written CR beside a chart release that runs the operator
	// (platformAgent.enabled=false) gets the release's count from the
	// ConfigMap in the operator's namespace (#4883); one in any other
	// namespace, from the chart's workloads there (#5006).
	// tests/test_quota_preflight.py ties it to a default chart render.
	a2aDefaultChartPods = 5
	// a2aMaxChartPods bounds what the annotation may claim. The quota is the
	// enforcement half of the session bound, and anyone who can annotate the
	// CR could otherwise lift it as far as an int64 goes (or wrap it); the
	// chart's own count is a handful of pods, so a figure past this is not one
	// it wrote, and the default stands in for it.
	a2aMaxChartPods = 64
	// a2aChartPodsDiscardedReason is the Warning event a CR gets when the
	// operator does not use a chart-pods count it finds, from the annotation, the
	// ConfigMap or the chart's workloads, once per spec generation and reason
	// (a2aQuotaAgent): the
	// quota then counts a2aDefaultChartPods, which can sit below what the
	// namespace runs.
	a2aChartPodsDiscardedReason = "A2AQuotaChartPodsDiscarded"
	// a2aQuotaTransientMargin is room for pods this operator starts beside the
	// standing ones, at their worst moment, a helm upgrade: two rollout surge
	// pods (the callouts and verifiers roll together on the new operator's
	// reconcile, each surge-first; the chart's own surges are in its count),
	// one provisioning Job pod (at install, on any spec change and about daily
	// after its TTL), the session-state compact's Job pod (hourly, never two
	// at once, and able to overlap a provisioning run that starts while it
	// is going), the scope publisher's Job pods, and three for the
	// gateway's transient overshoot at the cap: a replacing turn's slot while
	// its old pod is still going, and a gateway older than #6033, whose
	// count-then-create race could pass a burst together (a2a/gateway/spawn.go,
	// refuseAtSessionCap).
	a2aQuotaTransientMargin = 2 + 1 + a2aKVCompactJobPods + a2aScopePublisherJobPods + 3
	// a2aKVCompactJobPods is the session-state compact's Job pods at once:
	// one (reconcileA2ASessionStateCompact never starts a run while another
	// is going, and a run never retries).
	a2aKVCompactJobPods = 1
	// a2aScopePublisherJobPods is the scope publisher's Job pods at once: one,
	// started every scopePublishInterval and never while another is active
	// (decideScopePublish). The margin counts it in next mode, the only mode
	// this quota renders in, whether or not a scope gives the Job anything to
	// resolve. The chart's quota preflight counts the same pod only when one
	// does (files/transient-pods.yaml), so this may not count fewer:
	// TestTheChartCountsTheScopePublishersJobPod.
	a2aScopePublisherJobPods = 1
)

// a2aQuotaHeadroom is what the namespace pod quota adds above the gateway's
// cap for agent.
func a2aQuotaHeadroom(agent *agentv1alpha1.PlatformAgent) int64 {
	return a2aStandingPods(agent) + a2aChartPods(agent) + a2aQuotaTransientMargin
}

// a2aChartPodsWarning is what a2aChartPodsWarned last reported for a CR: the
// spec generation and the Warning itself.
type a2aChartPodsWarning struct {
	generation int64
	value      string // the Warning's message: its source and the value, truncated
}

// a2aChartPodsCount reads the CR's chart-pods annotation once (#4893): the
// chart's pods in agent's namespace, surges included, that the session quota
// counts, and why the annotation was discarded, "" when it was used or is
// absent. An absent one is a CR written without the chart, which the default
// is for (or one the chart's ConfigMap stands in for: a2aQuotaAgent). A
// present one the operator discards is a figure the chart did not write (the
// chart refuses to render one past the cap) or one it cannot read, and the
// default may then sit below what the namespace runs, so the reason is
// reported rather than silent.
func a2aChartPodsCount(agent *agentv1alpha1.PlatformAgent) (int64, string) {
	raw, present := agent.GetAnnotations()[a2aChartPodsAnnotation]
	return a2aParseChartPods(raw, present, "annotation "+a2aChartPodsAnnotation)
}

// a2aParseChartPods is the one parse of a chart-pods count, wherever it was
// read: the count, and why it was discarded, naming source.
func a2aParseChartPods(raw string, present bool, source string) (int64, string) {
	if !present {
		return a2aDefaultChartPods, ""
	}
	v, err := strconv.ParseInt(strings.TrimSpace(raw), 10, 64)
	switch {
	case err != nil:
		return a2aDefaultChartPods, fmt.Sprintf("%s=%.64q is not a number; the session quota counts the default of %d chart pods instead", source, raw, a2aDefaultChartPods)
	case v < 0 || v > a2aMaxChartPods:
		return a2aDefaultChartPods, fmt.Sprintf("%s=%.64q is outside 0-%d; the session quota counts the default of %d chart pods instead, which can be fewer than the namespace runs", source, raw, a2aMaxChartPods, a2aDefaultChartPods)
	}
	return v, ""
}

// a2aQuotaAgent is the agent the session quota is sized for: agent itself
// when it carries the chart-pods annotation, or when no chart ConfigMap can
// be used; otherwise a copy carrying the ConfigMap's count as the annotation,
// so every sizing function reads one figure (#4883). The second result is
// why a count was not used, "" when it was, naming its source.
//
// The operator reads the chart's ConfigMap from its own namespace only
// (r.OperatorNamespace, from POD_NAMESPACE through the downward API): the
// release that runs the operator and its chart pods there, with a
// PlatformAgent written by hand beside them. It is read uncached
// (a2aReader), like the rest of this path's bookkeeping. In any other
// namespace the operator counts the chart's workloads there instead
// (a2aChartWorkloadPods, #5006), and a chart ConfigMap there is not read.
// Either count goes through the annotation's parse, cap and Warning.
func (r *PlatformAgentReconciler) a2aQuotaAgent(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*agentv1alpha1.PlatformAgent, string, error) {
	if _, ok := agent.GetAnnotations()[a2aChartPodsAnnotation]; ok {
		_, why := a2aChartPodsCount(agent)
		return agent, why, nil
	}
	key := types.NamespacedName{Namespace: agent.Namespace, Name: a2aChartPodsConfigMapName}
	cm := &corev1.ConfigMap{}
	if r.OperatorNamespace == "" || agent.Namespace != r.OperatorNamespace {
		// Outside the operator's namespace the count comes from the chart's
		// workloads there. No lookup here can fail the reconcile: a failed
		// List counts the default and says why.
		pods, found, err := r.a2aChartWorkloadPods(ctx, agent.Namespace)
		source := fmt.Sprintf("the chart's Deployments and StatefulSets in namespace %s (the PlatformAgent carries no %s annotation)", agent.Namespace, a2aChartPodsAnnotation)
		if err != nil {
			return agent, fmt.Sprintf("%s could not be listed (%v); the session quota counts the default of %d chart pods instead", source, err, a2aDefaultChartPods), nil
		}
		if found {
			raw := strconv.FormatInt(pods, 10)
			_, why := a2aParseChartPods(raw, true, source)
			return a2aWithChartPods(agent, raw), why, nil
		}
		// With no chart workloads here, a chart ConfigMap is the one sign of a
		// release whose count the quota cannot use: say so.
		if err := r.a2aReader().Get(ctx, key, cm); err != nil {
			return agent, "", nil
		}
		if r.OperatorNamespace == "" {
			return agent, fmt.Sprintf("ConfigMap %s in namespace %s is not read: the operator's own namespace is unknown (%s is unset or not a namespace name), so the session quota counts the default of %d chart pods; set the %s annotation on the PlatformAgent instead", a2aChartPodsConfigMapName, agent.Namespace, OperatorNamespaceEnv, a2aDefaultChartPods, a2aChartPodsAnnotation), nil
		}
		return agent, fmt.Sprintf("ConfigMap %s in namespace %s is not read: the operator reads the chart's pod count only from its own namespace (%s), so the session quota counts the default of %d chart pods; set the %s annotation on the PlatformAgent instead", a2aChartPodsConfigMapName, agent.Namespace, r.OperatorNamespace, a2aDefaultChartPods, a2aChartPodsAnnotation), nil
	}
	err := r.a2aReader().Get(ctx, key, cm)
	if errors.IsNotFound(err) {
		return agent, "", nil
	}
	if err != nil {
		return nil, "", fmt.Errorf("failed to read the chart's pod count from ConfigMap %s: %w", a2aChartPodsConfigMapName, err)
	}
	source := fmt.Sprintf("ConfigMap %s key %s (the PlatformAgent carries no %s annotation)", a2aChartPodsConfigMapName, a2aChartPodsConfigMapKey, a2aChartPodsAnnotation)
	raw, present := cm.Data[a2aChartPodsConfigMapKey]
	if !present {
		// The chart always writes the key, so a ConfigMap of this name without
		// it is not the chart's: say so rather than count the default silently.
		return agent, fmt.Sprintf("%s is missing; the session quota counts the default of %d chart pods instead", source, a2aDefaultChartPods), nil
	}
	_, why := a2aParseChartPods(raw, present, source)
	return a2aWithChartPods(agent, raw), why, nil
}

// a2aWithChartPods is a copy of agent carrying raw as the chart-pods
// annotation, so every sizing function reads one figure. The CR itself is
// never changed.
func a2aWithChartPods(agent *agentv1alpha1.PlatformAgent, raw string) *agentv1alpha1.PlatformAgent {
	sized := agent.DeepCopy()
	annotations := sized.GetAnnotations()
	if annotations == nil {
		annotations = map[string]string{}
	}
	annotations[a2aChartPodsAnnotation] = raw
	sized.SetAnnotations(annotations)
	return sized
}

// a2aChartWorkloadSelector picks the chart's own Deployments and
// StatefulSets: every one carries both labels through kube-agents.labels.
// This operator's workloads carry its field owner as managed-by, so they are
// not counted here; they are in a2aStandingPods.
var a2aChartWorkloadSelector = client.MatchingLabels{
	labelManagedBy: managedByHelm,
	labelPartOf:    partOfKubeAgents,
}

// a2aChartWorkloadPods counts the chart's pods in namespace from its
// workloads there (#5006), for a PlatformAgent outside the operator's
// namespace with no chart-pods annotation. found is false when the namespace
// holds no chart workloads. It reads the manager's cache, which holds both
// kinds already (the controller owns them), so it adds no API call.
func (r *PlatformAgentReconciler) a2aChartWorkloadPods(ctx context.Context, namespace string) (pods int64, found bool, err error) {
	var deployments appsv1.DeploymentList
	if err := r.List(ctx, &deployments, client.InNamespace(namespace), a2aChartWorkloadSelector); err != nil {
		return 0, false, err
	}
	var statefulSets appsv1.StatefulSetList
	if err := r.List(ctx, &statefulSets, client.InNamespace(namespace), a2aChartWorkloadSelector); err != nil {
		return 0, false, err
	}
	return a2aChartWorkloadsCount(deployments.Items, statefulSets.Items), len(deployments.Items)+len(statefulSets.Items) > 0, nil
}

// a2aChartWorkloadsCount is the chart's pod count from its workloads, as
// kube-agents.chartQuotaPods computes it from values: each workload's
// replicas, and each Deployment's rollout surge pods. tests/test_quota_preflight.py
// holds the two equal over rendered charts.
func a2aChartWorkloadsCount(deployments []appsv1.Deployment, statefulSets []appsv1.StatefulSet) int64 {
	var n int64
	for i := range deployments {
		n = a2aSatAdd(n, int64(ptr.Deref(deployments[i].Spec.Replicas, 1)))
		n = a2aSatAdd(n, a2aDeploymentSurgePods(&deployments[i]))
	}
	for i := range statefulSets {
		n = a2aSatAdd(n, int64(ptr.Deref(statefulSets[i].Spec.Replicas, 1)))
	}
	return n
}

// a2aDeploymentSurgePods is how many pods a rollout of d can add: its
// maxSurge against its replicas, a percentage rounded up (Kubernetes' 25%
// when unset), never past the replicas (so none at zero replicas), and none
// for Recreate (#4876).
func a2aDeploymentSurgePods(d *appsv1.Deployment) int64 {
	replicas := int(ptr.Deref(d.Spec.Replicas, 1))
	if d.Spec.Strategy.Type == appsv1.RecreateDeploymentStrategyType {
		return 0
	}
	surge := intstr.FromString("25%")
	if ru := d.Spec.Strategy.RollingUpdate; ru != nil && ru.MaxSurge != nil {
		surge = *ru.MaxSurge
	}
	v, err := intstr.GetScaledValueFromIntOrPercent(&surge, replicas, true)
	if err != nil || v < 0 || v > replicas {
		v = replicas
	}
	return int64(v)
}

// a2aSatAdd adds two non-negative counts, stopping at math.MaxInt64.
func a2aSatAdd(a, b int64) int64 {
	if a > math.MaxInt64-b {
		return math.MaxInt64
	}
	return a + b
}

// a2aChartPods is the count a2aChartPodsCount reads.
func a2aChartPods(agent *agentv1alpha1.PlatformAgent) int64 {
	n, _ := a2aChartPodsCount(agent)
	return n
}

// a2aStandingPods is every pod the operator keeps running for agent in next
// mode, summed from the builders that render them, so a resized workload is
// counted at its new size. A new standing workload has to be added here:
// TestA2AStandingPodsMatchTheNextModeGolden fails until an unconditional one
// is, and a conditional one needs a row in
// TestA2AStandingPodsCountTheConditionalWorkloads.
func a2aStandingPods(agent *agentv1alpha1.PlatformAgent) int64 {
	agentReplicas, _ := resolveDeploymentReplicasAndStrategy(agent.Spec.Deployment)
	n := int64(agentReplicas)
	for _, dep := range []*appsv1.Deployment{
		buildCredentialProxyDeployment(agent, ""),
		buildKubeProxyDeployment(agent, "", false, ""),
		buildA2ACalloutDeployment(agent, "", 1), // the shard count changes nothing about the replicas
		buildA2AVerifierDeployment(agent),
		buildA2AGatewayDeployment(agent),
	} {
		n += int64(ptr.Deref(dep.Spec.Replicas, 1))
	}
	for _, sts := range []*appsv1.StatefulSet{
		buildShellSandboxStatefulSet(agent, "", "", ""),
		buildA2ANATSStatefulSet(agent, ""),
	} {
		n += int64(ptr.Deref(sts.Spec.Replicas, 1))
	}
	// The workloads rendered on a condition, which the settled golden (the
	// example CR, no operator flags) cannot show when off or behind a flag;
	// TestA2AStandingPodsCountTheConditionalWorkloads names each. The credential
	// proxy's exec tier is a CR field (spec.deployment.credentialProxy.exec.replicas,
	// unset as 0); the workloads behind an opt-in operator flag come from
	// a2aFlaggedPods, which the chart's quota preflight mirrors.
	n += int64(credentialProxyExecTierReplicas(agent))
	// The Teams inbound receiver, a CR field like the exec tier.
	if teamsInboundEnabled(agent) {
		n += int64(ptr.Deref(buildA2ATeamsInboundDeployment(agent).Spec.Replicas, 1))
	}
	// The profile dispatcher and the MCP server, each on unless its flag is
	// "false" (operator.profileDispatcher.enabled and operator.mcpServer.enabled
	// in the chart).
	if a2aDispatcherEnabled() {
		n += int64(ptr.Deref(buildA2ADispatcherDeployment(agent).Spec.Replicas, 1))
	}
	if a2aMCPDoorEnabled() {
		n += int64(ptr.Deref(buildA2AMCPDeployment(agent).Spec.Replicas, 1))
	}
	n += a2aFlaggedStandingPods(agent)
	// The gateway's standbys and its rollout's surge pod, under the election
	// (the builder above renders the one replica it runs before then).
	n += a2aGatewayStandbyPods(agent)
	return n
}

// sessionQuantity is one of the session pod's resolved requests (request
// true) or limits, as the gateway's env carries it, at the install's kubectl
// cost tier (a fleet-tier install's memory limit defaults higher, #6988).
func sessionQuantity(agent *agentv1alpha1.PlatformAgent, request bool, name corev1.ResourceName) string {
	var override *corev1.ResourceRequirements
	if limits := agentTuning(agent); limits != nil {
		override = limits.SessionResources
	}
	tier, ok := kubectlCostTier(agent)
	if !ok {
		tier = ""
	}
	resolved := agentv1alpha1.ResolveSessionResourcesForTier(override, tier)
	set := resolved.Limits
	if request {
		set = resolved.Requests
	}
	q := set[name]
	return q.String()
}

// a2aSpecDefaultRoute is the route spec.harness.tuning.defaultRoute asks
// for: DefaultRouteSession when it says `session`, DefaultRoutePlatform when
// it is unset or says `platform`, so an install that sets nothing routes as
// it did before the field existed. Only the CRD's two values are routes:
// anything else that reaches here (a CR written past the schema) is
// DefaultRoutePlatform rather than an addressee no executor owns. Everything
// the session route adds (the session cap's fit to TASKS, its condition and
// the provision Job's wait for it) runs only where this says session.
func a2aSpecDefaultRoute(agent *agentv1alpha1.PlatformAgent) string {
	if limits := agentTuning(agent); limits != nil && limits.DefaultRoute != nil && *limits.DefaultRoute == agentv1alpha1.DefaultRouteSession {
		return agentv1alpha1.DefaultRouteSession
	}
	return agentv1alpha1.DefaultRoutePlatform
}

// resolveA2ADefaultRoute is the route the operator renders: the spec's
// (a2aSpecDefaultRoute), with two exceptions on the session route, both
// read off status.effectiveSessionCap, which resolveA2ASessionCap writes
// from the TASKS stream's live width before anything is rendered.
//
// A cap below 1 is DefaultRoutePlatform: TASKS has no room for one session's
// consumers, so a session route would spawn pods that cannot consume.
//
// A cap still waiting on its first reading (a2aSessionCapWaiting: a pass on
// a provisioned bus that could not read its width and has no earlier
// reading) keeps `session` where the field says so and `platform` where it
// is unset. An unset field resolves to platform today, so that second case
// waits on a later change making session the default; until then the wait
// is an opted-in install's, whose route stays session at maxSessions while
// resolveA2ASessionCap holds the provision Job, and the pass that reads the
// width fits the cap. A bus never provisioned does not wait: its TASKS will
// be created at maxSessions' width. With no cap and no wait, which the
// reconcile never renders on the session route (resolveA2ASessionCap sets
// one or the other first), the route is the spec's at maxSessions.
//
// The gateway's A2A_DEFAULT_ADDRESSEE and the platform agent container's
// (which the hermes-bridge sidecar copies) all come from here, so the two
// cannot disagree.
func resolveA2ADefaultRoute(agent *agentv1alpha1.PlatformAgent) string {
	// The session pods' cluster view (A2A_SESSION_CLUSTER_VIEW) doesn't
	// change the route: an explicit `session` routes to session with the
	// view on or off. The view is on only where that flag is `true`
	// (a2aSessionClusterViewEnabled); nothing sets it from defaultRoute, and
	// making it the session route's default is a later step of
	// gke-labs/kube-agents#6538.
	// A CRD that prunes status.effectiveSessionCap can't keep the cap the
	// session route renders from, so that install stays on platform.
	if a2aSpecDefaultRoute(agent) != agentv1alpha1.DefaultRouteSession ||
		a2aSessionCapPrunedHeld(agent) {
		return agentv1alpha1.DefaultRoutePlatform
	}
	stored := agent.Status.EffectiveSessionCap
	if stored == nil {
		if limits := agentTuning(agent); a2aSessionCapWaiting(agent) && (limits == nil || limits.DefaultRoute == nil) {
			return agentv1alpha1.DefaultRoutePlatform
		}
		return agentv1alpha1.DefaultRouteSession
	}
	if *stored < 1 {
		return agentv1alpha1.DefaultRoutePlatform
	}
	return agentv1alpha1.DefaultRouteSession
}

// resolveA2AEffectiveSessions is the session cap the operator renders: the
// gateway's A2A_MAX_SESSIONS, the session ResourceQuota and the provision
// Job's consumer check (a2aTasksConsumerBudget). On the session route it is
// status.effectiveSessionCap, held to maxSessions in case the field was
// lowered since the cap was read; on the platform route, or before a cap
// has been read, it is maxSessions. The width a new TASKS stream is created
// at does not read it (a2aTasksMaxConsumers), so a fitted cap never narrows
// the stream the next one is created as.
func resolveA2AEffectiveSessions(agent *agentv1alpha1.PlatformAgent) int {
	configured := resolveA2AMaxSessions(agent)
	if resolveA2ADefaultRoute(agent) != agentv1alpha1.DefaultRouteSession || agent.Status.EffectiveSessionCap == nil {
		return configured
	}
	return min(configured, *agent.Status.EffectiveSessionCap)
}

// resolveA2AWarmSessionsRequested is spec.harness.tuning.warmSessions, or
// DefaultWarmSessions when it is absent: the warm pods asked for, before the
// cap and the route bound them (resolveA2AWarmSessions).
func resolveA2AWarmSessionsRequested(agent *agentv1alpha1.PlatformAgent) int {
	if limits := agentTuning(agent); limits != nil && limits.WarmSessions != nil {
		return max(*limits.WarmSessions, 0)
	}
	return agentv1alpha1.DefaultWarmSessions
}

// a2aWarmSessionsAt is how many warm pods a session cap of sessions keeps
// when warm are asked for: never the cap's last slot, so at most the cap less
// one, and none below a cap of two. The gateway sizes its pool by the same
// rule against the cap it is rendered (warmPoolSize in a2a/gateway), and
// further by the conversations live at the time.
func a2aWarmSessionsAt(warm, sessions int) int {
	return max(0, min(warm, sessions-1))
}

// resolveA2AWarmSessions is the warm pod count the operator renders: the
// gateway's A2A_WARM_SESSIONS, a consumer each in the TASKS budget
// (a2aTasksConsumerBudget) and a pod each in the session quota. On the
// session route it is status.effectiveWarmSessions (the spare consumers the
// fit found, a2aWarmSessionsFit), held to the requested count and the
// effective cap in case either was lowered since. With none stored it is
// what a new stream is created with room for (a2aWarmSessionsAt at the
// effective cap) only on a bus never provisioned (a2aBusExisted), whose
// TASKS the provision Job will create at that width; on a bus that exists
// and whose width hasn't been read it is 0, since that stream may fund
// none. On the platform route no conversation is a session by default, so
// it is 0.
func resolveA2AWarmSessions(agent *agentv1alpha1.PlatformAgent) int {
	if resolveA2ADefaultRoute(agent) != agentv1alpha1.DefaultRouteSession {
		return 0
	}
	at := a2aWarmSessionsAt(resolveA2AWarmSessionsRequested(agent), resolveA2AEffectiveSessions(agent))
	if stored := agent.Status.EffectiveWarmSessions; stored != nil {
		return max(0, min(*stored, at))
	}
	if a2aBusExisted(agent) {
		return 0
	}
	return at
}

// a2aWarmSessionsEnv is the gateway's A2A_WARM_SESSIONS: the warm pool's
// size (resolveA2AWarmSessions), the number the TASKS budget and the session
// quota count. Rendered only where the install resolves to the session route,
// as the provision script's session-route fit is: on the platform route,
// where the warm pool is inert, the variable is absent and the gateway's own
// default is no pool, so a platform install's gateway is what it was before
// the field.
func a2aWarmSessionsEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if resolveA2ADefaultRoute(agent) != agentv1alpha1.DefaultRouteSession {
		return nil
	}
	return []corev1.EnvVar{{Name: a2aWarmSessionsEnvVar, Value: strconv.Itoa(resolveA2AWarmSessions(agent))}}
}

// a2aDefaultAddresseeEnv is the A2A_DEFAULT_ADDRESSEE entry both containers
// carry.
func a2aDefaultAddresseeEnv(agent *agentv1alpha1.PlatformAgent) corev1.EnvVar {
	return corev1.EnvVar{Name: a2aDefaultAddresseeEnvVar, Value: resolveA2ADefaultRoute(agent)}
}

func resolveA2AMaxSessions(agent *agentv1alpha1.PlatformAgent) int {
	if limits := agentTuning(agent); limits != nil && limits.MaxSessions != nil {
		return *limits.MaxSessions
	}
	return defaultA2AMaxSessions
}

// a2aNATSReplicas is the bus's server count: status.busReplicas, which
// resolveA2ABusReplicas sets at the start of every pass to the count the pass
// renders (the running bus's, which only a migration's phases change),
// otherwise spec.harness.tuning.busReplicas (a bus not
// yet resolved), otherwise DefaultBusReplicas. Only 1 and 3 are counts: the
// CRD admits nothing else, and anything else that reaches here (a CR written
// past the schema) falls through rather than rendering a two-server cluster,
// which has no JetStream quorum to lose a server from.
func a2aNATSReplicas(agent *agentv1alpha1.PlatformAgent) int {
	if r := int(agent.Status.BusReplicas); r == 1 || r == 3 {
		return r
	}
	if limits := agentTuning(agent); limits != nil && limits.BusReplicas != nil {
		if r := *limits.BusReplicas; r == 1 || r == 3 {
			return r
		}
	}
	return agentv1alpha1.DefaultBusReplicas
}

// resolveA2ABusReplicas sets status.busReplicas to the server count this pass
// renders, before anything renders. An existing bus keeps what it has until
// a migration converts it (startBusMigration; the field's doc): the count
// last resolved, or with no record the
// shape the StatefulSet's template was rendered for. The live replica count
// is never read: a StatefulSet scaled by hand, to any count, is a hand scale
// the next apply reverts, not a new bus shape, so a scale between 1 and 3
// cannot convert the bus outside a migration. Failing a StatefulSet, the record
// again while the bus left data claims behind (a StatefulSet deleted by hand
// keeps its claims, and the next one must come back at the bus's count, or it
// would convert them), and with no record the count the claims imply. The
// field decides only for a bus that does not exist yet, and three when it is
// unset.
//
// A field that asks an existing bus for the other count starts a migration
// (platformagent_a2a_bus_migration.go), which keeps the bus's data: the bus
// keeps its count until the migration's phases convert it, and while one
// runs it decides the count.
func (r *PlatformAgentReconciler) resolveA2ABusReplicas(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	_, err := r.resolveA2ABusReplicasHeld(ctx, agent)
	return err
}

// resolveA2ABusReplicasHeld is resolveA2ABusReplicas, and returns the
// A2ABusMigrationHeld message when a one-to-three change waits for the bus
// servers' NATS version (a2aBusGrowRefusalForStart), "" otherwise.
func (r *PlatformAgentReconciler) resolveA2ABusReplicasHeld(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (held string, err error) {
	running := 0
	recorded := int(agent.Status.BusReplicas)
	sts := &appsv1.StatefulSet{}
	// liveSTS is the bus StatefulSet when one was read, for the servers'
	// version read before a one-to-three run starts.
	var liveSTS *appsv1.StatefulSet
	switch err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aNATSName(agent)}, sts); {
	case err == nil && (recorded == 1 || recorded == 3):
		liveSTS = sts
		// A StatefulSet scaled by hand still holds the bus last resolved:
		// its count is the record, not its live replicas (a scale from 1 to
		// 3 or back would otherwise read as the bus's shape) and not the
		// claims, which a single server scaled to 2 leaves looking like a
		// cluster short one.
		running = recorded
	case err == nil:
		// The same, with no record (an older CRD pruned it, or a first status
		// write failed): the shape the StatefulSet was rendered with, never
		// the claims. Only a cluster's template carries the route port.
		liveSTS = sts
		running = a2aNATSRenderedReplicas(sts)
	case errors.IsNotFound(err):
		for ordinal := a2aNATSMaxReplicas - 1; ordinal >= 0 && running == 0; ordinal-- {
			pvc := &corev1.PersistentVolumeClaim{}
			switch err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aNATSDataClaimName(agent, ordinal)}, pvc); {
			case err == nil:
				if pvc.Labels[labelInstance] == instanceLabel(agent.Namespace, agent.Name) {
					running = ordinal + 1
				}
			case !errors.IsNotFound(err):
				return held, err
			}
		}
		switch {
		case running != 0 && (recorded == 1 || recorded == 3):
			// Claims left behind, and the count last resolved: the record,
			// as with a StatefulSet. The claims alone can't tell a bus's
			// shape: under WhenScaled Retain a single server scaled by hand
			// to 3 keeps claims 1 and 2 after the scale is reverted, and a
			// cluster whose StatefulSet went before server 1 had its claim
			// (OrderedReady creates them in turn) leaves one claim, like a
			// single server. With no claims there is no bus to keep, and
			// the field decides below.
			running = recorded
		case running == 2:
			// No record: claims for ordinals 0 and 1 and not 2 are a
			// three-server bus that lost one, not a two-server bus, which
			// never existed. A bus with no record reads its claims.
			running = 3
		}
	default:
		return held, err
	}
	if running != 1 && running != 3 {
		running = 0
	}

	want := running
	if limits := agentTuning(agent); limits != nil && limits.BusReplicas != nil && (*limits.BusReplicas == 1 || *limits.BusReplicas == 3) {
		want = *limits.BusReplicas
	}
	if want == 0 {
		want = agentv1alpha1.DefaultBusReplicas
	}
	if busMigrationActOnFailed(agent, metav1.Now()) {
		if err := r.cleanupBusMigration(ctx, agent, agent.Status.BusMigration); err != nil {
			return held, err
		}
		// A one-to-three run given up may have cleared streams it never put
		// back, on a count that never changed, so the provisioned-once
		// record and the provision Job that earned it still stand. Both go:
		// the Job runs again now and recreates what is missing, empty, and
		// Ready and the rendered bridge wait for it.
		if busMigrationLeg(agent.Status.BusMigration.Leg) != busMigrationShrink {
			meta.RemoveStatusCondition(&agent.Status.Conditions, busProvisionedConditionType)
			if err := r.deleteA2AProvisionJobs(ctx, agent, ""); err != nil {
				return held, err
			}
		}
	}
	run := agent.Status.BusMigration
	if running != 0 && want != running && !busProvisioned(agent) && run == nil {
		// A bus never provisioned, with no run behind it, holds nothing a
		// migration would keep, and a run on it would find no streams: the
		// count is taken as asked, and the first provision Job builds the
		// bus at it. On a cluster that can't schedule three servers this is
		// how the count comes down.
		running = want
	} else if running != 0 && want != running && !busProvisioned(agent) && busMigrationTerminal(busMigrationPhase(run.Phase)) {
		// The last run changed the count, and the provision Job after it
		// has not completed yet: the next run waits for it, so it starts on
		// a bus whose streams are there.
		logf.FromContext(ctx).Info("a busReplicas change waits for the A2A bus's provisioning after the last migration",
			"want", want, "running", running)
	} else if running != 0 && want != running && r.a2aBusWalking(agent) {
		// The bus is stepping its NATS server version (#8031): a migration
		// restores at the running version and rolls the bus itself, so it
		// starts once the walk has reached the operator's version.
		r.noteBusMigrationWaitsForWalk(agent, want, running)
	} else if msg, key := r.a2aBusRollInFlightForStart(ctx, agent, running, want); msg != "" {
		// Nor over servers still rolling: the record reaches the operator's
		// version before the roll to it finishes (#8986).
		r.noteBusMigrationWaitsForRoll(agent, want, running, msg, key)
	} else if running != 0 && want != running {
		// A change between the counts starts a migration; the bus keeps the
		// count it runs until the migration's phases convert it. Not
		// without the operator's own image, which runs the migration's
		// work: a run without it would freeze writes and do nothing until
		// its deadline.
		if busMigrationImage() == "" {
			if run := agent.Status.BusMigration; run == nil || busMigrationTerminal(busMigrationPhase(run.Phase)) {
				r.recordEvent(agent, corev1.EventTypeWarning, reasonA2ABusMigrationUnavailable,
					fmt.Sprintf("spec.harness.tuning.busReplicas asks for %d NATS servers and the bus runs %d, but this operator was deployed without OPERATOR_IMAGE, which runs the migration; the bus keeps %d", want, running, running))
			}
		} else if run == nil && r.busMigrationStatusPruned(agent) {
			// The served CRD drops status.busMigration, so a run started here
			// would be gone by the next pass, which would start another and
			// roll the callout again, every pass.
			r.recordEvent(agent, corev1.EventTypeWarning, reasonA2ABusMigrationUnavailable,
				fmt.Sprintf("spec.harness.tuning.busReplicas asks for %d NATS servers and the bus runs %d, but the served PlatformAgent CRD drops status.busMigration, so no migration starts and the bus keeps %d; apply this release's CRD, then restart the operator", want, running, running))
		} else if want > running && busMigrationWouldStart(agent, want) {
			// One server to three restores every stream from a snapshot
			// under the caps this operator renders, behind a write freeze.
			// It waits while a server may be below a2aBusGrowFloor, where
			// the run's raise after its restore can crash it: read from the
			// servers themselves, since a pinned image, or a version record
			// not yet seeded (the guard runs later in the pass) or
			// unreadable, holds nothing above. A stream already over its cap
			// would fail the restore with the bus frozen, so the run is
			// refused before anything freezes.
			if refusal := r.a2aBusGrowRefusalForStart(ctx, agent, running, want, liveSTS); refusal != "" {
				held = r.noteBusMigrationWaitsForServerVersion(ctx, agent, want, running, refusal)
			} else if refusal := r.busMigrationStreamsOverCap(ctx, agent); refusal != "" {
				r.recordEvent(agent, corev1.EventTypeWarning, reasonA2ABusMigrationStreamsOverCap,
					fmt.Sprintf("spec.harness.tuning.busReplicas asks for %d NATS servers and the bus runs %d, but no migration starts: %s; the bus keeps %d", want, running, refusal, running))
			} else if err := r.startBusMigrationPersisted(ctx, agent, running, want); err != nil {
				return held, err
			}
		} else if err := r.startBusMigrationPersisted(ctx, agent, running, want); err != nil {
			return held, err
		}
	}
	if run := agent.Status.BusMigration; run != nil && !busMigrationTerminal(busMigrationPhase(run.Phase)) && !busMigrationLegKnown(busMigrationLeg(run.Leg)) {
		// A run of a leg this operator does not run is held: the bus keeps
		// the count it runs, and nothing advances.
		r.holdUnknownBusMigrationLeg(agent)
		if running == 0 {
			running = int(agent.Status.BusReplicas)
		}
		agent.Status.BusReplicas = int32(running) // #nosec G115 -- 1 or 3, or what the last pass recorded
		return held, nil
	}
	if running != 0 && want == running {
		// A person's request to recreate TASKS at the width the CR renders
		// (the bus-reshape annotation): it starts only on a settled bus
		// whose TASKS is narrower than that (busReshapeRefusal).
		if err := r.maybeStartBusReshape(ctx, agent, running); err != nil {
			return held, err
		}
	}
	if run := agent.Status.BusMigration; run != nil && !busMigrationTerminal(busMigrationPhase(run.Phase)) {
		// A migration under way decides the count, whatever the field and
		// the StatefulSet read mid-way.
		n, err := r.advanceBusMigration(ctx, agent, time.Now())
		if err != nil {
			return held, err
		}
		if busMigrationLeg(run.Leg) == busMigrationReshape {
			// A reshape runs at the count the bus runs and never changes it.
			n = running
			if n == 0 {
				n = busReshapeServers(agent)
			}
			if busMigrationTerminal(busMigrationPhase(run.Phase)) {
				// The provision Job that refused the narrow TASKS has the
				// same digested name for the same render, so nothing would
				// run it again and Ready would stay down on its failure.
				// Deleted, the next pass runs a fresh one against the
				// widened (or, if the run was undone, unchanged) TASKS.
				if err := r.deleteA2AProvisionJobs(ctx, agent, ""); err != nil {
					return held, err
				}
			}
		}
		agent.Status.BusReplicas = int32(n) // #nosec G115 -- 1 or 3
		return held, nil
	}
	// No migration under way: a new bus takes the field (or three), and an
	// existing one keeps what it runs, including one whose last migration
	// ended without converting it.
	if running == 0 {
		running = want
	}
	agent.Status.BusReplicas = int32(running) // #nosec G115 -- 1 or 3
	return held, nil
}

// a2aBusMigrationStartAnnotation, set on the PlatformAgent to the last run's
// ID, starts another run toward the same count after one ended without
// converting the bus.
const a2aBusMigrationStartAnnotation = "kubeagents.x-k8s.io/bus-migration-start"

// busMigrationTarget is the server count a run set out to reach.
func busMigrationTarget(run *agentv1alpha1.BusMigrationStatus) int {
	if busMigrationLeg(run.Leg) == busMigrationGrow {
		return 3
	}
	return 1
}

// reasonA2ABusMigrationUnavailable is the Warning when a busReplicas change
// cannot start a migration because the operator has no image of its own.
const reasonA2ABusMigrationUnavailable = "A2ABusMigrationUnavailable"

// busMigrationRunDeadline bounds a migration run: a phase still unfinished
// then counts as failed, and the run's bus credentials stop working.
const busMigrationRunDeadline = 2 * time.Hour

// startBusMigration starts a migration from running to want servers, unless
// busMigrationWouldStart says no: one is under way, a Failed run waits for a
// person, or the last one ended without converting and neither a new count
// nor the bus-migration-start annotation naming it asks for another.
func startBusMigration(agent *agentv1alpha1.PlatformAgent, running, want int, now metav1.Time) {
	if !busMigrationWouldStart(agent, want) {
		return
	}
	leg, first := busMigrationGrow, busMigrationFreezing
	if want < running {
		leg, first = busMigrationShrink, busMigrationPinning
	}
	agent.Status.BusMigration = &agentv1alpha1.BusMigrationStatus{
		Leg:                string(leg),
		RunID:              fmt.Sprintf("%d-%d", agent.Generation, now.Unix()),
		Phase:              string(first),
		StartedAt:          now,
		Deadline:           metav1.NewTime(now.Add(busMigrationRunDeadline)),
		ObservedGeneration: agent.Generation,
	}
}

// startBusMigrationPersisted starts a run (startBusMigration) and writes its
// record to the API server before the pass goes on, so nothing renders with
// a run ID that isn't persisted (#6298). The rest of the pass renders the
// run's work from its ID straight away: the callout's freeze template and
// identity map, the bus's pins. A record kept only in memory until the
// pass's final status write was lost whenever that write conflicted, and the
// next pass, finding no run, started another with a new ID and rolled the
// callout again, every pass, the callout never becoming ready.
//
// The write is a status patch of the record alone, against the
// resourceVersion this pass read, so it fails on any change since the read.
// A failed write takes the run back out of the pass and returns the error: a
// conflict requeues the pass, which re-reads, and finds the run if the write
// did land after all, or starts it again. Nothing was rendered with the
// discarded ID, and an ID is minted only while no run is persisted. An echo
// without the record is the served CRD pruning it: the run is taken back,
// and noteBusMigrationEcho records the prune, so the next pass refuses to
// start one, with its Warning Event.
func (r *PlatformAgentReconciler) startBusMigrationPersisted(ctx context.Context, agent *agentv1alpha1.PlatformAgent, running, want int) error {
	return r.persistBusMigrationStart(ctx, agent, func() { startBusMigration(agent, running, want, metav1.Now()) })
}

// persistBusMigrationStart runs start, which may record a new run in
// agent's status, and writes that record before the pass goes on, as
// startBusMigrationPersisted says.
func (r *PlatformAgentReconciler) persistBusMigrationStart(ctx context.Context, agent *agentv1alpha1.PlatformAgent, start func()) error {
	before := agent.Status.BusMigration
	start()
	if agent.Status.BusMigration == before {
		return nil // nothing started
	}
	base := agent.DeepCopy()
	base.Status.BusMigration = before
	written := agent.DeepCopy()
	if err := r.Status().Patch(ctx, written, client.MergeFromWithOptions(base, client.MergeFromWithOptimisticLock{})); err != nil {
		agent.Status.BusMigration = before
		return err
	}
	// The pass's final status write goes against the version this write
	// made; the rest of the in-memory status, changed this pass and not yet
	// written, stays as it is.
	agent.ResourceVersion = written.ResourceVersion
	r.noteBusMigrationEcho(written, true)
	if written.Status.BusMigration == nil {
		agent.Status.BusMigration = before
	}
	return nil
}

// busMigrationWouldStart reports whether startBusMigration would start a run
// toward want: none is under way, and the last one isn't a Failed run
// waiting for a person, or one that ended at this same target with no
// request to try it again.
func busMigrationWouldStart(agent *agentv1alpha1.PlatformAgent, want int) bool {
	run := agent.Status.BusMigration
	if run == nil {
		return true
	}
	if !busMigrationTerminal(busMigrationPhase(run.Phase)) {
		return false
	}
	if busMigrationPhase(run.Phase) == busMigrationFailed && !run.GivenUp {
		// A Failed run waits for a person to retry or give it up.
		return false
	}
	// The last run ended without converting the bus (or converted it and
	// the count was asked back). A new one starts only when the field asks
	// for a count other than the last run's target, or a person asks for
	// another try at the same one by naming the last run: an edit to
	// anything else, or a GitOps sync, starts nothing. A run of a leg this
	// operator does not run has no target it can read, so any count it is
	// asked for starts one: reading it as a shrink would ignore a request
	// for one server, without a word.
	if leg := busMigrationLeg(run.Leg); !busMigrationLegKnown(leg) || leg == busMigrationReshape {
		// A reshape doesn't change the count, so it has no target that
		// another count could be compared with.
		return true
	}
	return want != busMigrationTarget(run) || agent.Annotations[a2aBusMigrationStartAnnotation] == run.RunID
}

// a2aNATSRenderedReplicas is the server count a NATS StatefulSet's template
// was rendered for: three when its server container has the route port
// (a2aNATSContainerPorts), one otherwise.
func a2aNATSRenderedReplicas(sts *appsv1.StatefulSet) int {
	for _, c := range sts.Spec.Template.Spec.Containers {
		for _, port := range c.Ports {
			if port.Name == "cluster" {
				return a2aNATSMaxReplicas
			}
		}
	}
	return 1
}

// retiredConversionRefusedAbsent reports whether the CR carries no
// A2ABusConversionRefused condition, which only an earlier operator wrote.
func retiredConversionRefusedAbsent(agent *agentv1alpha1.PlatformAgent) bool {
	return meta.FindStatusCondition(agent.Status.Conditions, a2aBusConversionRefusedConditionType) == nil
}

// a2aStreamReplicas is the replica count every JetStream stream and bucket
// is created with: one per server, up to JetStream's useful maximum of 3.
// The provision script reads it as STREAM_REPLICAS, so a stream added there
// writes --replicas="${STREAM_REPLICAS}" and never a literal (a test walks
// a2aProvisionedStreams to hold that).
func a2aStreamReplicas(agent *agentv1alpha1.PlatformAgent) int {
	return min(a2aNATSMaxReplicas, a2aNATSReplicas(agent))
}

// a2aStreamReplicasEnv carries a2aStreamReplicas into the provision script.
const a2aStreamReplicasEnv = "STREAM_REPLICAS"

// a2aCapBucketMaxAgeEnv carries the cap bucket's age, in seconds, to the
// provision Job (a2aCapBucketAge).
const a2aCapBucketMaxAgeEnv = "CAP_BUCKET_MAX_AGE_SECONDS"

const (
	// a2aNATSLameDuckSeconds is lame_duck_duration: how long a stopping
	// server spreads its clients' reconnects over. a2aNATSTerminationGrace
	// leaves room above it for the grace period nats-server waits before
	// it starts, and for the final flush.
	a2aNATSLameDuckSeconds         = 30
	a2aNATSTerminationGraceSeconds = 60
)

// renderA2ANATSLameDuck is the nats.conf line for lame duck on a cluster: how
// long a stopping server spreads its clients' reconnects over the other
// servers. The preStop hook signals the pid the config reloader also reads
// (a2aNATSPIDFile, rendered for every bus). A single server renders none
// (a2aNATSLifecycle).
func renderA2ANATSLameDuck(agent *agentv1alpha1.PlatformAgent) string {
	if a2aNATSReplicas(agent) <= 1 {
		return ""
	}
	return `
# How long a stopping server spreads its clients' reconnects over. The
# preStop hook signals the pid in pid_file above.
lame_duck_duration: "` + strconv.Itoa(a2aNATSLameDuckSeconds) + `s"
`
}

// a2aNATSLifecycle is the server's preStop lame-duck signal on a cluster: the
// server stops accepting connections and moves its clients to the other
// servers over lame_duck_duration, rather than dropping them all when the
// kubelet's TERM arrives. A single server has nowhere to move them, and lame
// duck there only delays its exit (nats-server ignores TERM while in lame
// duck, and the StatefulSet cannot start the same-named replacement until the
// pod is gone), so it gets none.
func a2aNATSLifecycle(replicas int) *corev1.Lifecycle {
	if replicas <= 1 {
		return nil
	}
	return &corev1.Lifecycle{
		PreStop: &corev1.LifecycleHandler{
			Exec: &corev1.ExecAction{Command: []string{"nats-server", "--signal", "ldm=" + a2aNATSPIDFile}},
		},
	}
}

// a2aNATSExporterContainer is the metrics sidecar in every NATS pod, on a
// one-server bus and on each server of a cluster: prometheus-nats-exporter
// reading its own server's monitor listener over the pod's loopback and
// serving what it reads on a2aNATSMetricsPort for the managed-Prometheus
// collector.
//
// -varz carries the server's JetStream storage (used, reserved, and the
// configured maximum). -jsz=all asks the server for /jsz with consumers and
// stream config, which is the one jsz filter that exports each stream's
// max_bytes beside its bytes; the narrower "streams" filter leaves config
// out. The exporter labels its series with the URL it reads, the same on
// every server; the collector's own pod label tells the servers apart.
//
// The exporter runs under a2aNATSExporterSupervisor rather than as the
// container's own process. The pod is Ready only while every container is,
// so an exporter that exited would take its server out of the client Service
// and count against the bus's disruption budget; the loop keeps the
// container running and restarts the exporter instead. A native sidecar does
// not help: measured on GKE 1.35, one that crashes or fails its probe makes
// the pod NotReady the same way, and one whose image will not pull keeps the
// server from starting at all. What the loop cannot cover is an OOM kill,
// which takes the whole container: GOMEMLIMIT sits below the memory limit so
// the exporter collects garbage before it gets there.
//
// No preStop, unlike the server: the loop kills the exporter and exits on
// SIGTERM, which the kubelet sends it at the start of the pod's grace period
// while the server's lame duck runs (a2aNATSLifecycle). The bus is unscraped
// for that window, which costs one or two missing samples per roll.
func a2aNATSExporterContainer() corev1.Container {
	monitorURL := "http://" + net.JoinHostPort(a2aNATSExporterMonitorHost, strconv.Itoa(a2aNATSMonitorPort))
	return corev1.Container{
		Name:    a2aNATSExporterContainerName,
		Image:   a2aNATSExporterImage(),
		Command: []string{"/bin/sh", "-c", a2aNATSExporterSupervisor, a2aNATSExporterBinary},
		Env:     []corev1.EnvVar{{Name: "GOMEMLIMIT", Value: a2aNATSExporterGoMemLimit}},
		Args: []string{
			"-port=" + strconv.Itoa(int(a2aNATSMetricsPort)),
			"-varz",
			"-jsz=all",
			monitorURL,
		},
		Ports: []corev1.ContainerPort{{
			Name: a2aNATSMetricsPortName, ContainerPort: a2aNATSMetricsPort,
		}},
		SecurityContext: &corev1.SecurityContext{
			RunAsNonRoot:             ptr.To(true),
			RunAsUser:                ptr.To(a2aNATSExporterUID),
			RunAsGroup:               ptr.To(a2aNATSExporterUID),
			AllowPrivilegeEscalation: ptr.To(false),
			ReadOnlyRootFilesystem:   ptr.To(true),
			Capabilities:             &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}},
			SeccompProfile:           &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
		},
		Resources: a2aNATSExporterResources(),
	}
}

// a2aNATSExporterBinary is the exporter's path in its image, which runs it
// from /entrypoint.sh as exec "/${GO_APP}".
const a2aNATSExporterBinary = "/prometheus-nats-exporter"

// a2aNATSExporterSupervisor runs the exporter with the container's args and
// restarts it whenever it exits, logging the exit code, after a pause that
// doubles from 1s to 30s and starts again at 1s once a run has lasted a
// minute, so a crashing exporter cannot spin. The shell is the container's
// main process, the one the kubelet's TERM reaches. The pod shares one
// process namespace for the config reloader, so the shell isn't PID 1 (the
// pause process is), and the trap is what ends the run cleanly: it kills the
// exporter (or the pause) and exits at once on TERM or INT, so a pod delete
// or a NATS drain is not held for the grace period, and no exporter is left
// running past its shell. The image is alpine, so sh,
// sleep, date and cat are busybox's.
//
// Before the first run it sets GOMEMLIMIT to 80% of the container's actual
// memory limit, read from its cgroup. The rendered value assumes the
// rendered limit, but an Autopilot cluster without Pod bursting rewrites the
// limit to the request, and a GOMEMLIMIT above the real limit never makes
// the runtime collect early. A limit that reads "max" (none) or can't be read
// (a cgroup v1 node) keeps the rendered value.
const a2aNATSExporterSupervisor = `trap 'kill -TERM "$pid" 2>/dev/null; exit 0' TERM INT
max=$(cat /sys/fs/cgroup/memory.max 2>/dev/null)
case "$max" in
  '' | *[!0-9]*) ;;
  *) GOMEMLIMIT=$((max / 5 * 4)) && export GOMEMLIMIT ;;
esac
echo "prometheus-nats-exporter GOMEMLIMIT=$GOMEMLIMIT" >&2
delay=1
while :; do
  started=$(date +%s)
  "$0" "$@" &
  pid=$!
  wait "$pid"
  rc=$?
  if [ $(($(date +%s) - started)) -ge 60 ]; then delay=1; fi
  echo "prometheus-nats-exporter exited with code $rc; restarting in ${delay}s" >&2
  sleep "$delay" &
  pid=$!
  wait "$pid"
  delay=$((delay * 2))
  if [ "$delay" -gt 30 ]; then delay=30; fi
done`

// a2aNATSTerminationGrace is the pod's grace period: room for lame duck on a
// cluster, the Kubernetes default on a single server, which runs none.
func a2aNATSTerminationGrace(replicas int) *int64 {
	if replicas <= 1 {
		return nil
	}
	return ptr.To(int64(a2aNATSTerminationGraceSeconds))
}

// a2aNATSMinReadySeconds holds a multi-server bus's rollout between servers
// (the comment on MinReadySeconds in buildA2ANATSStatefulSet). A single
// server has no peer to wait for.
func a2aNATSMinReadySeconds(replicas int) int32 {
	if replicas > 1 {
		return a2aNATSClusterMinReadySeconds
	}
	return 0
}

// a2aNATSClusterMinReadySeconds is the pause between a multi-server bus's
// rolled servers (a2aNATSMinReadySeconds).
const a2aNATSClusterMinReadySeconds = 20

// a2aNATSReadinessPath is the server's health endpoint as the readiness probe
// reads it. A single server keeps the full /healthz, which includes JetStream.
// A cluster member reports ready once JetStream is enabled on it
// (js-enabled-only), which is the one level of the check that does not wait
// for a JetStream meta leader. A fresh cluster cannot elect one until a second
// server is up, and the StatefulSet's OrderedReady policy does not start the
// second until the first is Ready, so any check that waits for the leader
// deadlocks the bus before it forms. js-server-only is not enough: in
// nats-server 2.10 it skips the stream and consumer checks but still requires
// the meta leader (monitor.go, healthz), measured live as a 503 on a lone
// second server.
func a2aNATSReadinessPath(replicas int) string {
	if replicas > 1 {
		return "/healthz?js-enabled-only=true"
	}
	return "/healthz"
}

// a2aNATSContainerPorts lists the server's listeners; the route port only on
// a multi-server bus, which is the only one with a cluster block to serve it.
func a2aNATSContainerPorts(replicas int) []corev1.ContainerPort {
	ports := []corev1.ContainerPort{
		{Name: "client", ContainerPort: a2aNATSClientPort},
		{Name: "monitor", ContainerPort: a2aNATSMonitorPort},
	}
	if replicas > 1 {
		ports = append(ports, corev1.ContainerPort{Name: "cluster", ContainerPort: a2aNATSRoutePort})
	}
	return ports
}

// a2aNATSTopologySpread keeps a multi-server bus's servers on separate nodes,
// so one node drain, upgrade or repair takes one server and the cluster keeps
// its JetStream quorum (two of three).
//
// Hostname, DoNotSchedule, minDomains 3: with fewer than three nodes the
// third server waits Pending rather than doubling up, and on Autopilot or an
// autoscaled pool that wait is what brings up the third node. Two servers on
// one node would look healthy and lose quorum to that node's first drain. A
// Standard cluster that cannot grow to three nodes should run busReplicas 1
// instead (the field's doc says so). Zone is ScheduleAnyway: spreading
// across zones is better, but a single-zone cluster is common and a zone
// spread must not block it.
func a2aNATSTopologySpread(selector map[string]string, replicas int) []corev1.TopologySpreadConstraint {
	if replicas <= 1 {
		return nil
	}
	return []corev1.TopologySpreadConstraint{{
		MaxSkew:           1,
		MinDomains:        ptr.To(int32(replicas)), // #nosec G115 -- a2aNATSReplicas returns 1 or 3
		TopologyKey:       corev1.LabelHostname,
		WhenUnsatisfiable: corev1.DoNotSchedule,
		LabelSelector:     &metav1.LabelSelector{MatchLabels: selector},
	}, {
		MaxSkew:           1,
		TopologyKey:       corev1.LabelTopologyZone,
		WhenUnsatisfiable: corev1.ScheduleAnyway,
		LabelSelector:     &metav1.LabelSelector{MatchLabels: selector},
	}}
}

// a2aBridgeConcurrency is the number of bridge workers this CR declares: the
// sum of BRIDGE_CONCURRENCY over every sidecar whose env sets it, each read
// the way the bridge reads it, capped at a2aBridgeConcurrencyMax, and
// a2aBridgeDefaultConcurrency when none does. The comment above
// a2aTasksReservedConsumers states the rule and what it cannot see (a
// valueFrom or a reference to one, a bridge that leaves the key unset or
// takes it through envFrom, replicas).
func a2aBridgeConcurrency(agent *agentv1alpha1.PlatformAgent) int {
	n, _, _ := a2aBridgeWorkers(agent)
	return n
}

// a2aBridgeDoorDeclared reports whether the CR declares a bridge sidecar
// that runs the API executor with its activity door where the pod-wide hook
// posts: a sidecar whose env sets BRIDGE_CONCURRENCY (the rule
// a2aBridgeWorkers uses), whose executor resolves to api the way the
// bridge's bridgeExecutor resolves it, and whose BRIDGE_ACTIVITY_LISTEN
// receives 127.0.0.1:8651. A declared sidecar that names another executor or
// carries no key is not an api bridge: the current bridge refuses to start
// that way, and one pinned to an image from before it did runs the cli
// executor, which gives each task its own hook and drops the pod-wide one's
// deliveries. A door closed ("off") or on another port would take a
// failed POST per tool call. The activity hook (a2aActivityHook) is rendered
// only for a sidecar this can read: a BRIDGE_EXECUTOR or
// BRIDGE_ACTIVITY_LISTEN supplied through valueFrom, or an executor key left
// unset with API_SERVER_KEY taken through envFrom, gets no hook, and its
// API tasks report that they carry no trace.
func a2aBridgeDoorDeclared(agent *agentv1alpha1.PlatformAgent) bool {
	for _, c := range a2aBridgeSidecarsInPod(agent) {
		if _, set := a2aBridgeConcurrencyValue(c); !set {
			continue
		}
		if !a2aBridgeRunsAPIExecutor(c) {
			continue
		}
		listen, _, opaque := a2aContainerEnvLookup(c, a2aBridgeActivityListenEnvVar)
		if opaque || !a2aActivityListenReachesHook(listen) {
			continue
		}
		return true
	}
	return false
}

// a2aBridgeRunsAPIExecutor is bridgeExecutor read from c's env: a non-empty
// BRIDGE_EXECUTOR decides, and unset or empty it is api exactly when
// API_SERVER_KEY is present and not blank (without it the bridge does not
// start). A key supplied through valueFrom
// counts as present, since a secretKeyRef to a missing key fails the pod
// rather than starting it keyless; an executor supplied through valueFrom
// cannot be read here and is not api.
func a2aBridgeRunsAPIExecutor(c corev1.Container) bool {
	executor, _, opaque := a2aContainerEnvLookup(c, a2aBridgeExecutorEnvVar)
	if opaque {
		return false
	}
	if executor != "" {
		return executor == a2aBridgeExecutorAPI
	}
	key, _, keyOpaque := a2aContainerEnvLookup(c, a2aBridgeAPIServerKeyEnvVar)
	return keyOpaque || strings.TrimSpace(key) != ""
}

// a2aActivityListenReachesHook reports whether a bridge door bound to listen
// receives the hook's POST to a2aActivityDoorListen: empty is the bridge's
// default, which is that address; otherwise the port must match and the host
// must be the hook's own or a wildcard that includes it. "off" and anything
// that is not host:port do not.
func a2aActivityListenReachesHook(listen string) bool {
	if listen == "" {
		return true
	}
	host, port, err := net.SplitHostPort(listen)
	if err != nil {
		return false
	}
	hookHost, hookPort, _ := net.SplitHostPort(a2aActivityDoorListen)
	if port != hookPort {
		return false
	}
	return host == hookHost || a2aWildcardListenHosts[host]
}

// a2aActivityHookWanted is the gate for both halves of the pod-wide activity
// hook: the managed config's entry and the agent container's signing key.
func a2aActivityHookWanted(agent *agentv1alpha1.PlatformAgent) bool {
	return a2aBridgeDoorDeclared(agent)
}

// managedHookOutbound is one hooks.outbound entry in hermes's config.
type managedHookOutbound struct {
	Name      string   `json:"name"`
	URL       string   `json:"url"`
	Events    []string `json:"events"`
	SecretEnv string   `json:"secret_env"`
	Timeout   int      `json:"timeout"`
}

// managedHooks is the config's hooks mapping, the outbound list only.
type managedHooks struct {
	Outbound []managedHookOutbound `json:"outbound"`
}

// a2aActivityHook is the pod-wide entry: every tool call the pod's hermes
// makes is delivered to the bridge's door, signed with the creds Secret's
// a2aBridgeActivityKey, and the door keeps the ones whose session is a
// bridge task's turn. nil when a2aActivityHookWanted is false.
func a2aActivityHook(agent *agentv1alpha1.PlatformAgent) *managedHooks {
	if !a2aActivityHookWanted(agent) {
		return nil
	}
	return &managedHooks{Outbound: []managedHookOutbound{{
		Name:      a2aActivityHookName,
		URL:       a2aActivityHookURL,
		Events:    a2aActivityHookEvents,
		SecretEnv: a2aActivitySecretEnvVar,
		Timeout:   a2aActivityHookTimeoutSec,
	}}}
}

// a2aActivitySecretEnv is the agent container's signing key for the
// activity hook, from the creds Secret. Optional, so a pod rendered before
// the Secret gains the key starts without it (and delivers nothing the door
// accepts) rather than failing CreateContainerConfig.
func a2aActivitySecretEnv(agent *agentv1alpha1.PlatformAgent) corev1.EnvVar {
	return corev1.EnvVar{Name: a2aActivitySecretEnvVar, ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
		LocalObjectReference: corev1.LocalObjectReference{Name: a2aCredsSecretName(agent)},
		Key:                  a2aBridgeActivityKey,
		Optional:             ptr.To(true),
	}}}
}

// a2aBridgeWorkers is a2aBridgeConcurrency and two facts about how the count
// was read, for the two refusal surfaces to say: capped when a literal above
// a2aBridgeConcurrencyMax, or a sum over sidecars above it, counted as the
// cap; defaulted when an entry that sets the key was not one this render
// could read as a count -- a valueFrom, a reference to one, a value the
// bridge would not take -- and counted as a2aBridgeDefaultConcurrency in its
// place, so the count is not what the CR literally declares. Neither flag is
// set when no sidecar sets the key: the default is then the count, not a
// stand-in for one.
func a2aBridgeWorkers(agent *agentv1alpha1.PlatformAgent) (count int, capped, defaulted bool) {
	total, declared := 0, false
	for _, c := range a2aBridgeSidecars(agent) {
		value, set := a2aBridgeConcurrencyValue(c)
		if !set {
			continue
		}
		declared = true
		n, over, fell := a2aBridgeConcurrencyOf(value)
		total += n
		capped = capped || over
		defaulted = defaulted || fell
	}
	if !declared {
		return a2aBridgeDefaultConcurrency, false, false
	}
	if total > a2aBridgeConcurrencyMax {
		return a2aBridgeConcurrencyMax, true, defaulted
	}
	return total, capped, defaulted
}

// a2aBridgeEnvFromUnread is whether a sidecar could be taking
// BRIDGE_CONCURRENCY through envFrom, where this render does not look: it
// carries envFrom and its env sets no entry of that name. The kubelet lets an
// env entry override an envFrom key of the same name, so a sidecar that sets
// one in env, literal or valueFrom, is read from env and is not this shape;
// one that sets none is counted as no bridge by a2aBridgeWorkers, the count
// the render can stand behind, and the provision script's NOTE says the key
// may be arriving unread. Nothing the budget computes moves on it.
func a2aBridgeEnvFromUnread(agent *agentv1alpha1.PlatformAgent) bool {
	if agent == nil || agent.Spec.Deployment == nil {
		return false
	}
	for _, c := range keptCRSidecars(agent) {
		if len(c.EnvFrom) == 0 {
			continue
		}
		if _, set := a2aBridgeConcurrencyValue(c); !set {
			return true
		}
	}
	return false
}

// a2aBridgeConcurrencyValue is the string the bridge's envInt reads for
// BRIDGE_CONCURRENCY in this container, as far as a render can know it, and
// whether the container sets the key at all. The kubelet does not hand a
// container its env[].value verbatim: before the process starts it expands
// each entry's $(NAME) references against the entries declared before it in
// the same container, in declaration order, so a later entry sees an earlier
// one's expanded value (corev1.EnvVar.Value's contract, applied by
// makeEnvironmentVariables in the kubelet). A sidecar declared as
// EVAL_PARALLELISM=6, BRIDGE_CONCURRENCY=$(EVAL_PARALLELISM) runs six
// workers; a render that read the literal counted two, budgeted for two and
// passed the gate on a stream sized for two, with no refusal to say so. So
// the walk here is the kubelet's: every literal entry is expanded against
// what came before it and remembered under its name; a valueFrom entry is
// remembered as unknowable, since its value is read in the pod, so a
// reference to it -- or to a name an earlier literal set and a later
// valueFrom shadowed -- is left as written, fails Atoi and takes the default;
// the last entry of the name is the one that counts, as in the pod. What the
// kubelet can see and this cannot -- an envFrom key, a service variable -- is
// likewise left as written and takes the default. Nothing else this render
// emits changes: the expansion is computed to read this one value, and the
// sidecar is still copied verbatim.
func a2aBridgeConcurrencyValue(c corev1.Container) (value string, set bool) {
	return a2aContainerEnvValue(c, a2aBridgeConcurrencyEnvVar)
}

// a2aContainerEnvValue is name's value in c as a2aBridgeConcurrencyValue
// describes the walk: expanded the kubelet's way, "" with set true when a
// valueFrom entry is the last of the name.
func a2aContainerEnvValue(c corev1.Container, name string) (value string, set bool) {
	value, set, _ = a2aContainerEnvLookup(c, name)
	return value, set
}

// a2aContainerEnvLookup is a2aContainerEnvValue that also says whether the
// last entry of the name is a valueFrom, whose value is read in the pod and
// not here.
func a2aContainerEnvLookup(c corev1.Container, name string) (value string, set, opaque bool) {
	known := map[string]string{}
	for _, e := range c.Env {
		if e.ValueFrom != nil {
			delete(known, e.Name)
			if e.Name == name {
				value, set, opaque = "", true, true
			}
			continue
		}
		v := expandEnvReferences(e.Value, known)
		known[e.Name] = v
		if e.Name == name {
			value, set, opaque = v, true, false
		}
	}
	return value, set, opaque
}

// expandEnvReferences follows the kubelet's expansion.Expand
// (k8s.io/kubernetes/third_party/forked/golang/expansion, which this module
// does not depend on) with its MappingFuncFor over known: $(NAME) becomes
// known[NAME] when the name is there and is left as written when it is not,
// $$ becomes $, and a $ followed by anything else -- including an unclosed
// $( -- is the literal characters. Nothing is chased after substitution:
// a value known holds was itself expanded when its entry was walked, which
// is how a reference through a reference resolves in declaration order.
func expandEnvReferences(input string, known map[string]string) string {
	var out strings.Builder
	for i := 0; i < len(input); i++ {
		if input[i] != '$' || i+1 >= len(input) {
			out.WriteByte(input[i])
			continue
		}
		switch input[i+1] {
		case '$':
			out.WriteByte('$')
			i++
		case '(':
			end := strings.IndexByte(input[i+2:], ')')
			if end < 0 {
				out.WriteString("$(")
				i++
				continue
			}
			name := input[i+2 : i+2+end]
			if v, ok := known[name]; ok {
				out.WriteString(v)
			} else {
				out.WriteString("$(" + name + ")")
			}
			i += 2 + end
		default:
			out.WriteByte('$')
		}
	}
	return out.String()
}

// a2aBridgeConcurrencyOf is envInt (a2a/cmd/hermes-bridge/main.go) and
// Config.defaults (a2a/hermes-bridge/bridge.go) applied to the value
// a2aBridgeConcurrencyValue read off one sidecar -- the literal with its
// $(NAME) references expanded as the kubelet expands them, so a reference to
// an earlier literal counts what the bridge runs with -- then the cap the
// bridge does not have: strconv.Atoi on the string, the default on an empty
// or unparsable one -- which includes a literal too wide for an int, the one
// shape past the cap envInt itself refuses, and a reference this render could
// not resolve, left as written: one the kubelet cannot resolve either, or one
// to a valueFrom, whose value is read in the pod -- the default again below
// one, and a2aBridgeConcurrencyMax above it, reported as capped. A valueFrom
// itself has no literal to parse and arrives here empty, so it takes the
// default too. Every path to the default reports defaulted, so the status
// message can say the count is a read and not the CR's declaration.
func a2aBridgeConcurrencyOf(value string) (count int, capped, defaulted bool) {
	n, err := strconv.Atoi(value)
	if err != nil || n <= 0 {
		return a2aBridgeDefaultConcurrency, false, true
	}
	if n > a2aBridgeConcurrencyMax {
		return a2aBridgeConcurrencyMax, true, false
	}
	return n, false, false
}

// a2aTasksReplayConsumersFor is a2aTasksReplayConsumers as a function of the
// bridge's worker count: the asks row is a2aTasksReplayAsk per worker, the
// look-ahead row a2aTasksReplayLookAhead per worker, and the other two rows
// do not move. Each per-worker term sits beside its constant twin in the
// a2aTasksReplayConsumers sum -- a2aTasksReplayAsks and
// a2aTasksReplayBridgeLookAhead, both at a2aBridgeDefaultConcurrency -- and
// TestReservedConsumersIsTheSumOfItsTerms holds the two spellings equal
// there.
func a2aTasksReplayConsumersFor(bridgeConcurrency int) int {
	return a2aTasksReplayTailFactor *
		(a2aTasksReplayBridgeDispatch + a2aTasksReplayGatewaySweep +
			a2aTasksReplayAsk*bridgeConcurrency + a2aTasksReplayLookAhead*bridgeConcurrency)
}

// a2aTasksReservedConsumersFor is the reserve's table evaluated at a bridge
// worker count; at a2aBridgeDefaultConcurrency it is the literal
// a2aTasksReservedConsumers, which TestReservedConsumersIsTheSumOfItsTerms
// holds.
func a2aTasksReservedConsumersFor(bridgeConcurrency int) int {
	return a2aTasksStandingDurables + a2aTasksAuditDurableHeadroom + a2aTasksIncarnationOverlap +
		a2aTasksWebReaders + a2aTasksReplayConsumersFor(bridgeConcurrency)
}

// a2aTasksReserve is the reserve this CR carries: the table at the bridge
// concurrency the CR declares.
func a2aTasksReserve(agent *agentv1alpha1.PlatformAgent) int {
	return a2aTasksReservedConsumersFor(a2aBridgeConcurrency(agent))
}

// a2aTasksConsumerBudget is what this CR's configuration needs TASKS to hold.
// It is the number the provision script checks a live stream against, which is
// deliberately the budget and not the rendered max_consumers: an existing
// stream sized at the floor holds a default install fine, and failing it for
// being below a floor it was never going to be below is a false alarm.
//
// The sessions it counts are the effective cap (resolveA2AEffectiveSessions),
// so an install whose cap was fitted to a narrower stream passes the check
// rather than refusing on a stream it already fits.
func a2aTasksConsumerBudget(agent *agentv1alpha1.PlatformAgent) int {
	return resolveA2AEffectiveSessions(agent)*a2aTasksConsumersPerSession(agent) +
		resolveA2AWarmSessions(agent)*a2aTasksConsumersPerWarmSession + a2aTasksReserve(agent)
}

// a2aTasksConsumersPerSession is the multiplier the session cap takes in the
// budget: the a2aSessionConsumersPerSession named consumers every session
// pod creates and, when the default route is the session route, the asks on
// its conversation (a2aTasksReplaySessionAsks), which on that route are a
// session's rather than a bridge worker's. On the platform route the asks
// stay in the reserve's bridge row and the multiplier is the named
// consumers alone, as it always was.
func a2aTasksConsumersPerSession(agent *agentv1alpha1.PlatformAgent) int {
	return a2aTasksConsumersPerSessionOn(resolveA2ADefaultRoute(agent))
}

// a2aTasksConsumersPerSessionOn is a2aTasksConsumersPerSession for a named
// route.
func a2aTasksConsumersPerSessionOn(route string) int {
	if route == agentv1alpha1.DefaultRouteSession {
		return a2aTasksConsumersPerSessionOnSessionRoute
	}
	return a2aSessionConsumersPerSession
}

// a2aSessionCapWords names the session count the provision check budgets
// for, as "<x> is N" and "<x>=N": spec.harness.tuning.maxSessions while the
// effective cap is the configured one, and the fitted cap with the field
// beside it while it is lower, so a refusal's number and its words agree.
func a2aSessionCapWords(agent *agentv1alpha1.PlatformAgent) (is, eq string) {
	configured, effective := resolveA2AMaxSessions(agent), resolveA2AEffectiveSessions(agent)
	if effective == configured {
		return fmt.Sprintf("spec.harness.tuning.maxSessions is %d", configured), fmt.Sprintf("spec.harness.tuning.maxSessions=%d", configured)
	}
	return fmt.Sprintf("the session cap is %d (status.effectiveSessionCap, maxSessions %d fitted to TASKS)", effective, configured),
		fmt.Sprintf("the session cap of %d (status.effectiveSessionCap, maxSessions %d fitted to TASKS)", effective, configured)
}

// a2aSessionsFit is how many sessions a TASKS stream of liveMaxConsumers has
// room for beside reserve, at perSession consumers each: (live - reserve) /
// perSession, in integer division, which truncates toward zero in Go as in
// the provision script's shell arithmetic, so the two agree on every width
// (TestTheProvisionScriptFitsWhatTheOperatorFits). A negative answer is a
// stream narrower than its reserve. live == -1 is a stream with no consumer
// limit, and the answer is a2aSessionsFitUnbounded. Warm session pods do not
// enter it: they are funded from what the cap leaves (a2aWarmSessionsFit),
// so they never cost a session.
func a2aSessionsFit(liveMaxConsumers, reserve, perSession int) int {
	if liveMaxConsumers == -1 {
		return a2aSessionsFitUnbounded
	}
	return (liveMaxConsumers - reserve) / perSession
}

// a2aWarmSessionsFit is how many warm session pods a TASKS stream of
// liveMaxConsumers funds beside reserve and sessions sessions at perSession
// each, when warm are asked for: the consumers left spare, at
// a2aTasksConsumersPerWarmSession each, never more than asked and never the
// cap's last slot (a2aWarmSessionsAt), floored at 0. So a warm pod never
// pushes an install past its live width, and a width with nothing spare runs
// without one. The provision script computes the same (warm_fits in
// a2aProvisionSessionsFitBlock; TestTheProvisionScriptFitsWhatTheOperatorFits
// holds them equal). A stream with no consumer limit funds every warm pod
// asked for.
func a2aWarmSessionsFit(liveMaxConsumers, reserve, perSession, sessions, warm int) int {
	at := a2aWarmSessionsAt(warm, sessions)
	if liveMaxConsumers == -1 {
		return at
	}
	spare := (liveMaxConsumers - reserve - sessions*perSession) / a2aTasksConsumersPerWarmSession
	return max(0, min(at, spare))
}

// a2aProfileDurablesAllowed is PROFILE_SUBMITS's max_consumers: one durable
// per (profile, tier, kind), so 16 profiles with both tiers. Profiles are not
// bounded by the CRD, so this is an allowance, not a count: a profile past it
// gets no durables (the create is refused at the stream's cap) and its
// CardPublished condition says why. A sizing knob replaces it when the budget
// work lands.
const a2aProfileDurablesAllowed = 16 * 2 * 2

// a2aTasksMaxConsumers is what a fresh TASKS stream is created with: the
// budget at the configured maxSessions on the route the spec asks for,
// never at the fitted cap or a fallback route (resolveA2AEffectiveSessions),
// so a stream recreated on a fitted install comes back wide enough for
// maxSessions rather than as narrow as the one it replaced.
func a2aTasksMaxConsumers(agent *agentv1alpha1.PlatformAgent) int {
	configured := resolveA2AMaxSessions(agent)
	route := a2aSpecDefaultRoute(agent)
	warm := 0
	if route == agentv1alpha1.DefaultRouteSession {
		warm = a2aWarmSessionsAt(resolveA2AWarmSessionsRequested(agent), configured)
	}
	budget := configured*a2aTasksConsumersPerSessionOn(route) + warm*a2aTasksConsumersPerWarmSession + a2aTasksReserve(agent)
	if budget > a2aTasksMaxConsumersFloor {
		return budget
	}
	return a2aTasksMaxConsumersFloor
}

// a2aProvisionRefusalStatus is what the status message adds for a provision
// Job the podFailurePolicy failed: the exit-2 refusal, which is the script's
// closing consumer gate, and the ways out of it. The need has two inputs now
// that the budget reads the bridge sidecar's BRIDGE_CONCURRENCY, so a CR
// that declares more workers than the bridge's default is told both numbers
// and offered the lever on the second one -- fewer workers, which re-renders
// the Job the way a maxSessions edit does -- and told when the count was
// capped. The count is attributed to the CR only when it is the CR's: where
// an entry took the default because this render could not read it as a count
// (a valueFrom, a reference to one, a value the bridge would not take), the
// CR declares something other than the number, so the message says the count
// is what the render read and states the per-entry rule the script's
// parenthetical states, in one clause. The attribution goes out whenever the
// declared count moved the reserve, below the default as well as above it:
// one worker is a reserve of 26, not 32, and a message that named
// maxSessions alone over that number would be quoting an input it did not
// name. The read clause goes out whenever an entry took the default, the
// count it summed to included: a CR whose only entry is a valueFrom resolves
// to the default and is told that the count is what the render read, since
// the sidecar may be running more than the budget was sized for, and the
// reserve is stated once, as the default's, rather than against itself. The
// lever goes out only above the default, since one worker has no lower
// count beneath it, and the message says so in the clause instead. At the
// default the CR declared -- a literal 2, or no entry -- there is no worker
// sentence, and the message reads as it did, with the two ways out. The
// third number the remedy wants, what the live stream holds, is on the bus
// and in the pod log.
func a2aProvisionRefusalStatus(agent *agentv1alpha1.PlatformAgent) string {
	_, sessionsEq := a2aSessionCapWords(agent)
	workers, capped, defaulted := a2aBridgeWorkers(agent)
	need := fmt.Sprintf("%s needs (%d)", sessionsEq, a2aTasksConsumerBudget(agent))
	ways := "the two ways out are to lower maxSessions until the budget fits the stream, or to delete the TASKS stream"
	fits := "the maxSessions that fits"
	finish := "The two do not finish the same way. Lowering maxSessions finishes by itself: the CR edit re-renders this Job, so a new one appears and runs, and nothing has to be deleted."
	if workers != a2aBridgeDefaultConcurrency || defaulted {
		source := fmt.Sprintf("the CR declares (%s on spec.deployment.sidecars)", a2aBridgeConcurrencyEnvVar)
		countIs := "The CR declares"
		if a2aBridgeRendered(agent) {
			source = fmt.Sprintf("the operator's rendered bridge runs (%s in the operator's environment)", a2aBridgeConcurrencyOperatorEnvVar)
			if os.Getenv(a2aBridgeConcurrencyOperatorEnvVar) == "" {
				source = fmt.Sprintf("the operator's rendered bridge runs (its default of %d, with no %s in the operator's environment)", a2aRenderedBridgeDefaultConcurrency, a2aBridgeConcurrencyOperatorEnvVar)
			}
			countIs = "The operator setting asks for"
		}
		if defaulted {
			source = fmt.Sprintf("the render reads from spec.deployment.sidecars (%s; an entry it cannot read as a count, a valueFrom or a reference to one among them, counts as the bridge's default of %d)", a2aBridgeConcurrencyEnvVar, a2aBridgeDefaultConcurrency)
			if a2aBridgeRendered(agent) {
				source = fmt.Sprintf("the operator's rendered bridge runs (%s in the operator's environment, which this render could not read as a count, so the bridge's default of %d)", a2aBridgeConcurrencyOperatorEnvVar, a2aBridgeDefaultConcurrency)
			}
			countIs = "That count is"
		}
		noun, noLower := "workers", ""
		if workers == 1 {
			noun, noLower = "worker", ", with no lower count left to declare"
		}
		reserve := fmt.Sprintf("the reserve is %d at %d %s and %d at the bridge's default of %d%s", a2aTasksReserve(agent), workers, noun, a2aTasksReservedConsumers, a2aBridgeDefaultConcurrency, noLower)
		if workers == a2aBridgeDefaultConcurrency {
			reserve = fmt.Sprintf("the reserve is %d at %d %s, the bridge's default", a2aTasksReserve(agent), workers, noun)
		}
		if a2aBridgeRendered(agent) && !defaulted {
			reserve = fmt.Sprintf("the reserve is %d at %d %s and %d at %d", a2aTasksReserve(agent), workers, noun, a2aTasksReservedConsumers, a2aBridgeDefaultConcurrency)
		}
		need = fmt.Sprintf("%s and the %d bridge %s %s need together (%d; %s)",
			sessionsEq, workers, noun, source, a2aTasksConsumerBudget(agent), reserve)
		if capped {
			need += fmt.Sprintf(". %s more than %d; the budget sizes for at most that many, the queue behind the bridge's workers, and a count past it is a typo to correct", countIs, a2aBridgeConcurrencyMax)
		}
	}
	// On the session route a session's share carries its conversation's
	// replays too (a2aTasksConsumersPerSession), so the need says so: the
	// route is the input that raised it, and setting it back to platform is
	// the edit that lowers it.
	if per := a2aTasksConsumersPerSession(agent); per != a2aSessionConsumersPerSession {
		need += fmt.Sprintf(", each session counted at %d (%d consumers and %d for replays of its task, because spec.harness.tuning.defaultRoute is %s; %s counts %d)",
			per, a2aSessionConsumersPerSession, a2aTasksReplaySessionAsks, agentv1alpha1.DefaultRouteSession, agentv1alpha1.DefaultRoutePlatform, a2aSessionConsumersPerSession)
	}
	if workers > a2aBridgeDefaultConcurrency {
		ways = fmt.Sprintf("the ways out are to lower maxSessions until the budget fits the stream, to declare the bridge sidecar with fewer workers (a lower %s, or none for the bridge's default of %d) until it does, or to delete the TASKS stream", a2aBridgeConcurrencyEnvVar, a2aBridgeDefaultConcurrency)
		fits = "the maxSessions, or the worker count, that fits"
		finish = "The three do not finish the same way. Lowering maxSessions or the bridge's worker count finishes by itself: either CR edit re-renders this Job, so a new one appears and runs, and nothing has to be deleted."
		if a2aBridgeRendered(agent) {
			ways = fmt.Sprintf("the ways out are to lower maxSessions until the budget fits the stream, to set the operator's %s to fewer workers (unset, the rendered bridge runs %d) until it does, or to delete the TASKS stream", a2aBridgeConcurrencyOperatorEnvVar, a2aRenderedBridgeDefaultConcurrency)
			finish = "The three do not finish the same way. Lowering maxSessions, or the operator's bridge setting, finishes by itself: either re-renders this Job, so a new one appears and runs, and nothing has to be deleted."
		}
	}
	return fmt.Sprintf(
		" That reason means the script exited 2, the refusal a re-run reaches again: a TASKS stream holding fewer consumers than %s. max_consumers cannot be widened in place — nats-server refuses that edit on a stream that exists — so %s and let provisioning recreate it at %d, which discards the task history it is holding. The pod log has what the stream actually holds, and therefore %s. %s Deleting the stream does not — nothing re-reads the bus until the Job runs again. Delete the Job to re-run it now, or leave it and the 24h TTL will; then, once TASKS is back, the operator restarts the clients that held a durable consumer on it, provided it saw the stream missing on three five-minute polls in a row; after a quicker fix (inside 15 minutes), restart them yourself: kubectl rollout restart deployment/%s -n %s, and the agent workload %s-gateway with it where a Hermes bridge sidecar runs. Deleting a stream deletes its consumers and neither client re-creates one, so without a restart there is a gateway accepting delegations and spawning session pods while relaying no events, and a CR reading Ready over it. A gateway restarted before the stream is back waits for it and for its durable, which provisioning creates with the stream, and binds once both exist; a bridge restarted early can restart in a loop until the stream is back, so restart its workload after the stream is back.",
		need, ways, a2aTasksMaxConsumers(agent), fits, finish,
		a2aGatewayName(agent), agent.Namespace, agent.Name)
}

func a2aSessionQuotaName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-session-quota"
}

// buildA2ASessionQuota is the enforcement half of the session-pod bound; the
// gateway's A2A_MAX_SESSIONS cap is the usability half. The distinction is
// the point: the gateway counts and refuses so users get an honest chat
// reply, but the thing being bounded is the gateway itself - a compromised
// or buggy gateway ignores its own cap and cannot ignore this quota, whose
// admission check the API server runs and whose object the gateway's Role
// cannot touch. Sized above the cap so the gateway hits its own limit first
// and nobody legitimate ever sees the admission failure.
//
// `pods` (not count/pods) is deliberate: it counts non-terminal pods only,
// matching the gateway's session count (SessionPods), so a finished worker
// awaiting sweep does not hold a slot. It is also the only key - a
// compute-resource key (requests.*) would force resource requests onto
// every pod in the namespace, which is not this bound's mandate.
func buildA2ASessionQuota(agent *agentv1alpha1.PlatformAgent) *corev1.ResourceQuota {
	// The warm pods count here like any pod, so the headroom above the cap
	// stays what it was with the pool running.
	limit := int64(resolveA2AEffectiveSessions(agent)) + int64(resolveA2AWarmSessions(agent)) + a2aQuotaHeadroom(agent)
	return &corev1.ResourceQuota{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ResourceQuota"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aSessionQuotaName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "session-quota"),
		},
		Spec: corev1.ResourceQuotaSpec{
			Hard: corev1.ResourceList{
				corev1.ResourcePods: *resource.NewQuantity(limit, resource.DecimalSI),
			},
		},
	}
}

func buildA2AGatewayServiceAccount(agent *agentv1alpha1.PlatformAgent) *corev1.ServiceAccount {
	return &corev1.ServiceAccount{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "ServiceAccount"},
		ObjectMeta: metav1.ObjectMeta{Name: a2aGatewayName(agent), Namespace: agent.Namespace, Labels: a2aLabels(agent, "gateway")},
	}
}

// buildA2AGatewayRole carries exactly what the gateway's boot, its session
// spawning, its "/feedback summary" answer and its migrated-run gate need,
// and nothing else. Each
// rule arrives with its consumer: the owner read shipped with the Deployment
// that reads it, the pod verbs ship here with the worker image and the
// A2A_SPAWN_SESSIONS that make the gateway use them, and the PlatformAgent
// read with the gateway code that renders the summary from it. A grant with
// nothing calling it would be a standing grant nobody can point at a caller
// for.
//
// Namespaced: pods, its own Deployment and its own PlatformAgent, the last two
// pinned by name. The gateway creates and reaps one pod per delegated task in
// its own namespace; it reads no Secret, no ConfigMap but the one home-channel record it
// may patch and, under mode next, the resolved scope, and no other namespace.
//
// What it does NOT bound, stated because the next reader will otherwise take
// this rule for a ceiling: `create` on pods is a privilege-escalation
// primitive wherever admission does not constrain the PodSpec. A gateway that
// is compromised or prompt-steered into building its own PodSpec could name
// any ServiceAccount in the namespace — including the platform agent's, whose
// Workload Identity binding then resolves for that pod — mount any Secret in
// it, and stamp labels no NetworkPolicy selects. spawn.go declining to do any
// of that is what the gateway CHOOSES, not what this grant PERMITS. The
// ValidatingAdmissionPolicy kube-agents-a2a-gateway-pod
// (config/admission/a2a-gateway-pod-policy.yaml) holds this subject's pod
// creates to the session pod spawn.go builds: the session ServiceAccount, no
// automount, the session token audiences, no Secret volume and no Secret read
// but the session's own inference key (ANTHROPIC_API_KEY from key api-key of
// <name>-inference-key-a2a-session), the session labels. The
// chart installs it only under admissionPolicy.enabled on Kubernetes >= 1.30
// and sets A2A_GATEWAY_POD_POLICY on the operator where it does; elsewhere
// this grant is as wide as written.
func buildA2AGatewayRole(agent *agentv1alpha1.PlatformAgent) *rbacv1.Role {
	role := &rbacv1.Role{
		TypeMeta:   metav1.TypeMeta{APIVersion: "rbac.authorization.k8s.io/v1", Kind: "Role"},
		ObjectMeta: metav1.ObjectMeta{Name: a2aGatewayName(agent), Namespace: agent.Namespace, Labels: a2aLabels(agent, "gateway")},
		Rules: []rbacv1.PolicyRule{
			// Session pods: create one per delegated task, watch it to
			// completion, delete it on cancel or sweep. No `patch` and no
			// `update` — the gateway never edits a running session pod, and
			// pods/exec is absent, so this is not a route into a worker.
			{
				APIGroups: []string{""},
				Resources: []string{"pods"},
				Verbs:     []string{"create", "get", "list", "watch", "delete"},
			},
			// One read, on one named object: the gateway resolves its own
			// Deployment's UID at boot to build the ownerReference its
			// spawned pods carry (an ownerReference is name+UID, and the UID
			// exists only server-side). resourceNames pins the grant to
			// exactly that Deployment — this is not a deployments read.
			{
				APIGroups:     []string{"apps"},
				Resources:     []string{"deployments"},
				ResourceNames: []string{a2aGatewayName(agent)},
				Verbs:         []string{"get"},
			},
			// One more read, on one named object: "/feedback summary" prints
			// the PlatformAgent's status.usage counters, mode, tag and age
			// (a2a/gateway/feedback_summary.go). The migrated-run gate (#9880)
			// reads the ProvenancePolicy condition through the same grant.
			// resourceNames pins it to this agent's resource; the gateway
			// cannot list or write any.
			{
				APIGroups:     []string{agentv1alpha1.GroupVersion.Group},
				Resources:     []string{"platformagents"},
				ResourceNames: []string{agent.Name},
				Verbs:         []string{"get"},
			},
			// The home-channel record, one named ConfigMap: the gateway's
			// learn (a2a/gateway/home_channel.go) reads and patches it,
			// and the operator reads it into the projected file both pods
			// mount and the HomeChannelUnset condition
			// (platformagent_home_channel_record.go).
			{
				APIGroups:     []string{""},
				Resources:     []string{"configmaps"},
				ResourceNames: []string{a2aHomeChannelRecordName(agent)},
				Verbs:         []string{"get", "patch"},
			},
		},
	}
	// The election's Lease, one named object, with the election on: the
	// gateway reads and renews it (a2a/gateway/election.go). No create,
	// which RBAC can't scope to a name, so the operator creates it
	// (ensureA2AGatewayLease); no delete and no list.
	if a2aGatewayElectionEnabled() {
		role.Rules = append(role.Rules, rbacv1.PolicyRule{
			APIGroups:     []string{"coordination.k8s.io"},
			Resources:     []string{"leases"},
			ResourceNames: []string{a2aGatewayLeaseName(agent)},
			Verbs:         []string{"get", "update"},
		})
	}
	// AgentSchedules in its own namespace, read only: the trigger ingress
	// holds a schedule's submission to the AgentSchedule it names (its
	// origin, profile, script and parameters) from a watch of them
	// (a2a/gateway/schedule_check.go), so a run is one its schedule
	// describes. Rendered with the
	// reconciler that submits them (AgentSchedulesEnabled), so the grant
	// never outlives its caller. A Role, so no other namespace's schedules.
	//
	// Update and delete for the schedule tool's writer (cron epic #4685,
	// piece 4; a2a/gateway/schedule_writer.go and schedule_confirm.go),
	// which acts as this account on a person's own schedules: an update the
	// person confirmed, pause and resume (spec.suspend), and delete. Never
	// the status. Create is granted beside it only while the creator policy
	// is in place with this namespace's runners list
	// (withA2AGatewayScheduleCreate). The creator admission policy
	// (kube-agents-agentschedule-creator) lets this account, while the
	// namespace's ScheduleRunners lists it, stamp a creator on create and
	// change a creator's schedule's spec only with the creator unchanged
	// (#9233). Rendered while the gateway mints run claims and the broker
	// can relay a call (scheduleWriterRendered).
	if AgentSchedulesEnabled() {
		role.Rules = append(role.Rules, rbacv1.PolicyRule{
			APIGroups: []string{agentv1alpha1.GroupVersion.Group},
			Resources: []string{"agentschedules"},
			Verbs:     []string{"get", "list", "watch"},
		})
		if scheduleWriterRendered(agent) {
			role.Rules = append(role.Rules, rbacv1.PolicyRule{
				APIGroups: []string{agentv1alpha1.GroupVersion.Group},
				Resources: []string{"agentschedules"},
				Verbs:     []string{"update", "delete"},
			})
		}
	}
	// The resolved scope and its cluster listings under mode next, two
	// named ConfigMaps, read only: the scope publisher writes both, the
	// first for the gateway's admission check (A2A_RESOLVED_SCOPE_CONFIGMAP),
	// the second for its scopeClusters page (A2A_SCOPE_CLUSTERS_CONFIGMAP,
	// #9662). Rendered with the ConfigMaps, so the grant never outlives the
	// objects it names.
	if scopePublisherRendered(agent) {
		role.Rules = append(role.Rules, rbacv1.PolicyRule{
			APIGroups:     []string{""},
			Resources:     []string{"configmaps"},
			ResourceNames: []string{scopeResolvedConfigMapName(agent), scopeClustersConfigMapName(agent)},
			Verbs:         []string{"get"},
		})
	}
	return role
}

func buildA2AGatewayRoleBinding(agent *agentv1alpha1.PlatformAgent) *rbacv1.RoleBinding {
	name := a2aGatewayName(agent)
	return &rbacv1.RoleBinding{
		TypeMeta:   metav1.TypeMeta{APIVersion: "rbac.authorization.k8s.io/v1", Kind: "RoleBinding"},
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: a2aLabels(agent, "gateway")},
		RoleRef:    rbacv1.RoleRef{APIGroup: "rbac.authorization.k8s.io", Kind: "Role", Name: name},
		Subjects:   []rbacv1.Subject{{Kind: "ServiceAccount", Name: name, Namespace: agent.Namespace}},
	}
}

// buildA2AInjectService is how the eval runner names the inject backend:
// a ClusterIP, which is what `kubectl port-forward svc/...` resolves to a
// pod and a port. It routes nothing: the door binds the pod's loopback
// (a2aInjectListenHost), so a connection to the ClusterIP from another pod
// is refused, the same way the agent's dashboard Service is published for
// port-forward name resolution over a loopback listener.
//
// ClusterIP and not a LoadBalancer or a NodePort. The access control is the
// bearer token the door demands on every request (a2a/gateway/inject.go,
// rendered from the Secret this file mints); the loopback bind and the fence
// below are the secondary layer, narrowing who can even present one. The
// eval runner's port-forward enters through the kubelet inside the pod's
// network namespace -- neither pod-network traffic (so neither the bind nor
// the fence governs it) nor routable from off-cluster (so it needs an
// authenticated Kubernetes API session first). Without the token, that API
// session would be the whole authentication, and the population holding
// pods/portforward here is wider than the population holding the agent's
// key the door stands in for.
func buildA2AInjectService(agent *agentv1alpha1.PlatformAgent) *corev1.Service {
	return &corev1.Service{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Service"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aInjectName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "inject"),
		},
		Spec: corev1.ServiceSpec{
			Type:     corev1.ServiceTypeClusterIP,
			Selector: map[string]string{"app": a2aGatewayName(agent)},
			Ports: []corev1.ServicePort{{
				Name:       "inject",
				Port:       a2aInjectPort,
				TargetPort: intstr.FromInt32(a2aInjectPort),
			}},
		},
	}
}

// buildA2AInjectPrincipalMap is the one-entry map that admits the eval
// runner. See a2aInjectAuthor for why the operator renders its own rather
// than reusing the hand-made `principal-map` ConfigMap, and why the key is
// prefixed and the value an eval identity.
//
// One file of "id principal" lines, which is the other shape LoadPrincipalMap
// reads. The directory shape the chat map uses cannot express this map: its
// keys carry a colon, and a ConfigMap key may not.
func buildA2AInjectPrincipalMap(agent *agentv1alpha1.PlatformAgent) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aInjectName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "inject"),
		},
		Data: map[string]string{
			a2aInjectPrincipalMapKey: fmt.Sprintf("%s%s %s\n",
				a2aInjectPrincipalPrefix, a2aInjectAuthor, a2aInjectPrincipal),
		},
	}
}

// ensureA2AInjectTokenSecret mints the door's bearer token once and then
// leaves it alone, the same shape as ensureA2ACredsSecret and for the same
// reason: regenerating on reconcile would break every caller holding the
// value, and here that means failing an eval run mid-flight with a 401 that
// reads like a broken gateway.
//
// It does NOT survive a flip away from the door, unlike the creds Secret:
// that one is inert data a re-enabled `next` must not re-roll, while this one
// is a live credential for a door that is supposed to be gone. Its teardown
// entry and the flag-off removal are what take it.
func (r *PlatformAgentReconciler) ensureA2AInjectTokenSecret(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	name := types.NamespacedName{Name: a2aInjectName(agent), Namespace: agent.Namespace}
	existing := &corev1.Secret{}
	err := r.a2aReader().Get(ctx, name, existing)
	if err == nil {
		if !metav1.IsControlledBy(existing, agent) {
			// Not ours, not adopted. The token is the door's only access
			// control, so a Secret somebody else wrote under the rendered name
			// would hand the door to whoever wrote it. Refused here, before
			// the Service and the gateway's env reference the name.
			return fmt.Errorf("refusing to adopt unowned Secret %s/%s as the A2A inject door's token; delete it, or give it a controller reference to this PlatformAgent", name.Namespace, name.Name)
		}
		if len(existing.Data[a2aInjectTokenKey]) > 0 {
			return nil
		}
		// An empty key would render an empty env, which the gateway refuses
		// at boot -- so repair rather than leave the door unable to arm.
		token, err := randomA2AInjectToken()
		if err != nil {
			return err
		}
		if existing.Data == nil {
			existing.Data = map[string][]byte{}
		}
		existing.Data[a2aInjectTokenKey] = []byte(token)
		return r.Update(ctx, existing)
	}
	if !errors.IsNotFound(err) {
		return err
	}
	token, err := randomA2AInjectToken()
	if err != nil {
		return err
	}
	secret := &corev1.Secret{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Secret"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      name.Name,
			Namespace: name.Namespace,
			Labels:    a2aLabels(agent, "inject"),
		},
		Data: map[string][]byte{a2aInjectTokenKey: []byte(token)},
	}
	if err := ctrl.SetControllerReference(agent, secret, r.Scheme); err != nil {
		return err
	}
	return r.Create(ctx, secret)
}

// randomA2AInjectToken returns the door's bearer token:
// a2aInjectTokenNumBytes of crypto/rand, hex-encoded.
func randomA2AInjectToken() (string, error) {
	buf := make([]byte, a2aInjectTokenNumBytes)
	if _, err := rand.Read(buf); err != nil {
		return "", fmt.Errorf("generating the inject door's bearer token: %w", err)
	}
	return hex.EncodeToString(buf), nil
}

// buildA2ADoorService names the A2A door for a port-forward, the way
// buildA2AInjectService names the inject door: a ClusterIP that routes
// nothing, because the door binds the pod's loopback.
func buildA2ADoorService(agent *agentv1alpha1.PlatformAgent) *corev1.Service {
	return &corev1.Service{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Service"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aDoorName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "door"),
		},
		Spec: corev1.ServiceSpec{
			Type:     corev1.ServiceTypeClusterIP,
			Selector: map[string]string{"app": a2aGatewayName(agent)},
			Ports: []corev1.ServicePort{{
				Name:       "a2a",
				Port:       a2aDoorPort,
				TargetPort: intstr.FromInt32(a2aDoorPort),
			}},
		},
	}
}

// buildA2ADoorPrincipalMap is the one-entry map that admits the door's one
// caller, prefixed and eval-only for the reason buildA2AInjectPrincipalMap
// gives.
func buildA2ADoorPrincipalMap(agent *agentv1alpha1.PlatformAgent) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aDoorName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "door"),
		},
		Data: map[string]string{
			a2aDoorPrincipalMapKey: fmt.Sprintf("%s%s %s\n",
				a2aDoorPrincipalPrefix, a2aDoorCaller, a2aDoorPrincipal),
		},
	}
}

// ensureA2ADoorTokenSecret mints the A2A door's bearer token once and keeps
// it, exactly as ensureA2AInjectTokenSecret does, under the door's own name.
func (r *PlatformAgentReconciler) ensureA2ADoorTokenSecret(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	name := types.NamespacedName{Name: a2aDoorName(agent), Namespace: agent.Namespace}
	existing := &corev1.Secret{}
	err := r.a2aReader().Get(ctx, name, existing)
	if err == nil {
		if !metav1.IsControlledBy(existing, agent) {
			return fmt.Errorf("refusing to adopt unowned Secret %s/%s as the A2A door's token; delete it, or give it a controller reference to this PlatformAgent", name.Namespace, name.Name)
		}
		if len(existing.Data[a2aDoorTokenKey]) > 0 {
			return nil
		}
		token, err := randomA2AInjectToken()
		if err != nil {
			return err
		}
		if existing.Data == nil {
			existing.Data = map[string][]byte{}
		}
		existing.Data[a2aDoorTokenKey] = []byte(token)
		return r.Update(ctx, existing)
	}
	if !errors.IsNotFound(err) {
		return err
	}
	token, err := randomA2AInjectToken()
	if err != nil {
		return err
	}
	secret := &corev1.Secret{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Secret"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      name.Name,
			Namespace: name.Namespace,
			Labels:    a2aLabels(agent, "door"),
		},
		Data: map[string][]byte{a2aDoorTokenKey: []byte(token)},
	}
	if err := ctrl.SetControllerReference(agent, secret, r.Scheme); err != nil {
		return err
	}
	return r.Create(ctx, secret)
}

// buildA2AGatewayFencePolicy is the gateway's own fence: the pod selector and
// the one collector rule of buildA2AGatewayNetworkPolicy, under the gateway's
// name rather than a door's, so it renders wherever the gateway Deployment
// does and no door flag decides it. Why it exists at all is on
// buildA2AGatewayNetworkPolicy.
func buildA2AGatewayFencePolicy(agent *agentv1alpha1.PlatformAgent) *networkingv1.NetworkPolicy {
	np := buildA2AGatewayNetworkPolicy(agent)
	np.Name = a2aGatewayNetpolName(agent)
	np.Labels = a2aLabels(agent, "gateway-netpol")
	return np
}

// buildA2ADoorNetworkPolicy is the A2A door's copy of the gateway fence: the
// same pod selector and the same one collector rule, under the door's own
// name so it comes and goes with the door's flag and never with the inject
// door's. Two identical policies on one pod admit exactly what one does.
func buildA2ADoorNetworkPolicy(agent *agentv1alpha1.PlatformAgent) *networkingv1.NetworkPolicy {
	np := buildA2AGatewayNetworkPolicy(agent)
	np.Name = a2aDoorName(agent)
	np.Labels = a2aLabels(agent, "door-netpol")
	return np
}

// a2aFenceWithOperatorPeer is a gateway fence as the reconciler applies it:
// the collector's rule from the builder, and the operator's pods admitted on
// the metrics port alone, the way credentialProxyNetworkPolicyWithOperatorPeer
// admits them on the broker's, so the usage poller can read the gateway's
// chat counter. Every fence on the gateway pod gets the same second rule, so
// each reads as the complete statement of what reaches the pod. The builders
// stay collector-only; the conformance fixture is rendered through this.
func a2aFenceWithOperatorPeer(np *networkingv1.NetworkPolicy, operatorNamespace string) *networkingv1.NetworkPolicy {
	if rule, ok := operatorMetricsIngressRule(operatorNamespace, a2aGatewayMetricsPort); ok {
		np.Spec.Ingress = append(np.Spec.Ingress, rule)
	}
	return np
}

func a2aGatewayFencePolicyWithOperatorPeer(agent *agentv1alpha1.PlatformAgent, operatorNamespace string) *networkingv1.NetworkPolicy {
	return a2aFenceWithOperatorPeer(buildA2AGatewayFencePolicy(agent), operatorNamespace)
}

func a2aDoorNetworkPolicyWithOperatorPeer(agent *agentv1alpha1.PlatformAgent, operatorNamespace string) *networkingv1.NetworkPolicy {
	return a2aFenceWithOperatorPeer(buildA2ADoorNetworkPolicy(agent), operatorNamespace)
}

func a2aInjectNetworkPolicyWithOperatorPeer(agent *agentv1alpha1.PlatformAgent, operatorNamespace string) *networkingv1.NetworkPolicy {
	return a2aFenceWithOperatorPeer(buildA2AGatewayNetworkPolicy(agent), operatorNamespace)
}

// buildA2AGatewayNetworkPolicy fences ingress to the gateway pod while the
// inject backend is armed.
//
// PolicyTypes carries Ingress with one rule from this builder (the applied
// copy gains the operator's, a2aFenceWithOperatorPeer), and every pod but the
// ones they name is denied. That is the intent rather than an omission: the chat
// backends dial out and listen for nothing, so until this door existed no
// pod had any business reaching the gateway at all, and the inject port must
// not become the one that does. The one rule is the credential broker's
// second rule, copied (buildCredentialProxyNetworkPolicy): the
// managed-Prometheus collector, from its own namespace, to the metrics-only
// port alone (a2aGatewayMetricsPort). The doors' ports admit nobody.
//
// This fence is a second control over an edge the bind address already
// closes, not the first. The door listens on the pod's loopback
// (a2aInjectListenHost), so a pod dialling the inject port is refused before
// any policy is consulted; the fence is belt-and-braces for the day the bind
// address changes, and it is what a reader of the rendered objects sees. It
// does not govern the door's own caller: the eval runner reaches the Service
// through `kubectl port-forward`, which the kubelet serves from inside the
// pod's network namespace and is exempt from NetworkPolicy under Dataplane
// V2 (the same path the NATS monitor port relies on;
// buildA2ANATSNetworkPolicy says so at length). What answers that caller is
// the bearer token (ensureA2AInjectTokenSecret).
//
// This one renders only with the backend, under the door's name, and the
// gateway also carries a copy under its own name that renders on every next
// install whatever the doors say (buildA2AGatewayFencePolicy). That copy used
// to not exist: rendering a policy on every next install was a change to
// installs that did not ask for one, and with no door the gateway listened on
// nothing outside its loopback, so there was nothing to fence. The metrics
// listener ended that. It binds every interface on every next gateway, so
// without a policy selecting the pod the counters were reachable from the
// whole pod network on an install with neither door armed. Brian's call on
// #2473 (2026-10-06) was to always render the gateway's own fence rather than
// leave that open. The door fences stay as they are, identical in what they
// admit; two identical policies on one pod admit exactly what one does, and
// each door's objects still come and go with its own flag. When an in-cluster
// caller legitimately needs the gateway, it becomes a rule on every copy, the
// way a2aFenceWithOperatorPeer admits the operator's poller on the metrics
// port.
func buildA2AGatewayNetworkPolicy(agent *agentv1alpha1.PlatformAgent) *networkingv1.NetworkPolicy {
	return &networkingv1.NetworkPolicy{
		TypeMeta: metav1.TypeMeta{APIVersion: "networking.k8s.io/v1", Kind: "NetworkPolicy"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aInjectName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "inject-netpol"),
		},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{
				MatchLabels: map[string]string{"app": a2aGatewayName(agent)},
			},
			PolicyTypes: []networkingv1.PolicyType{networkingv1.PolicyTypeIngress},
			Ingress: []networkingv1.NetworkPolicyIngressRule{{
				From: []networkingv1.NetworkPolicyPeer{{
					NamespaceSelector: &metav1.LabelSelector{
						MatchLabels: map[string]string{labelMetadataName: gmpNamespace},
					},
				}},
				Ports: []networkingv1.NetworkPolicyPort{tcpPort(a2aGatewayMetricsPort)},
			}},
		},
	}
}

// a2aPrincipalMapVolumeSource is the gateway's one principal-map volume, at
// the one path the gateway reads its map from (A2A_PRINCIPAL_MAP), and it is
// the armed backend's table and nothing else. The gateway loads that
// directory as one flat map and resolves a sender against every key in it,
// with no record of which source a key came from, so whatever else is
// mounted there can admit a sender too.
//
// A Slack-armed gateway reads the a2a-slack-principal-map Secret alone. The
// hand-made principal-map ConfigMap is not projected beside it, because a
// Slack-shaped key written into that ConfigMap would resolve a Slack sender:
// a configmaps write would grant a principal, which is the impersonation
// primitive spec-chatops-gateway.md, "The mapping table", keeps the table out
// of a ConfigMap to avoid. The Secret is referenced, never rendered: it is the
// install admin's to write, through the install path, and no product
// ServiceAccount holds a verb on it. No DefaultMode: the pod runs as uid 1000,
// and a 0400 file of this Secret is readable only through the pod's fsGroup,
// which the session-signing seed's mount sets (sessionsigningkey.go).
//
// A gateway that also carries Chat reads the same Secret: the Chat backend
// reads no principal map.
//
// Every other gateway keeps the volume it had before Slack could arm one: the
// principal-map ConfigMap, Discord's test table, which never maps a real
// principal. The eval door's map is its own ConfigMap at its own path and is
// not this volume. Optional either way, for the gateway's own reason: an
// install without its table runs. Without Discord's table every Discord
// sender drops at verification, visibly; without Slack's, every listed Slack
// sender is attributed by member id, because the table is an override.
func a2aPrincipalMapVolumeSource(agent *agentv1alpha1.PlatformAgent) corev1.Volume {
	if a2aSlackArmed(agent) {
		return corev1.Volume{
			Name: a2aPrincipalMapVolume,
			VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{
				SecretName: a2aSlackPrincipalMapSecretName,
				Optional:   ptr.To(true),
			}},
		}
	}
	return corev1.Volume{
		Name: a2aPrincipalMapVolume,
		VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
			LocalObjectReference: corev1.LocalObjectReference{Name: a2aPrincipalMapConfigMapName},
			Optional:             ptr.To(true),
		}},
	}
}

// a2aRequiredSecretRef is the gateway's copy of a token ref from the CR,
// required whatever the CR's own copy says. The gateway refuses half a
// Slack pair at boot (a2a/gateway/config.go, FromEnv), so an optional ref
// whose key is missing would start a pod that exits and restarts; a
// required one holds the pod at container creation, with the missing
// Secret or key named in its events. A nil ref (a CR the CRD's CEL rule
// would refuse today) falls back to the default the legacy broker reads,
// so the two paths read the same Secret.
func a2aRequiredSecretRef(ref *corev1.SecretKeySelector, defaultKey string) *corev1.SecretKeySelector {
	out := defaultSecretRef(ref, defaultPlatformAgentSecrets, defaultKey).DeepCopy()
	out.Optional = nil
	return out
}

// a2aGatewayProxyEnv returns the gateway's proxy variables: spec.proxy's
// (proxyEnv) where a proxy is set there, else the literal HTTP/HTTPS proxy
// entries from spec.deployment.env in declaration order. ValueFrom entries and
// all non-proxy variables are ignored so the gateway container receives
// corporate proxy settings without inheriting unrelated agent configuration or
// Secret refs.
func a2aGatewayProxyEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	// spec.proxy, where set, is the whole answer: it carries its own NO_PROXY,
	// and a literal entry of spec.deployment.env beside it would be a second
	// value for the same name.
	if env := proxyEnv(agent); env != nil {
		return env
	}
	if agent == nil || agent.Spec.Deployment == nil {
		return nil
	}
	var out []corev1.EnvVar
	seen := make(map[string]int)
	for _, entry := range agent.Spec.Deployment.Env {
		if !a2aGatewayProxyEnvNames[entry.Name] || entry.ValueFrom != nil {
			continue
		}
		ev := corev1.EnvVar{Name: entry.Name, Value: entry.Value}
		if idx, dup := seen[entry.Name]; dup {
			out[idx] = ev
			continue
		}
		seen[entry.Name] = len(out)
		out = append(out, ev)
	}
	return out
}

// resolveA2AMemoryMode maps the PlatformAgent's resolved memory provider to
// the gateway's A2A_MEMORY_MODE value: "off" when memory is disabled
// (spec.harness.memory.provider: "none", which resolveMemoryProvider
// translates to ""), "hindsight" when Hindsight-backed, and "file" otherwise
// (including the default "multiuser_memory").
func resolveA2AMemoryMode(agent *agentv1alpha1.PlatformAgent) string {
	provider := resolveMemoryProvider(agent)
	switch {
	case provider == "":
		return a2aMemoryModeOff
	case memoryProviderIsHindsightBacked(provider):
		return a2aMemoryModeHindsight
	default:
		return a2aMemoryModeFile
	}
}

// buildA2AGatewayDeployment renders the A2A gateway (the chatops gateway of
// docs/designs/spec-chatops-gateway.md). Which chat backends it starts are
// the install's: the Google Chat env and relay token when a2aChatArmed, the
// Slack token pair from the CR's refs when a2aSlackArmed, both together when
// both are armed, the optional discord-bot Secret reference when neither is,
// and the inject door under its own flag beside any of them. The console door
// is always armed (a2aConsoleDoorEnvVar), so a gateway with none of those
// configured starts on the console door alone: every install renders it
// at one replica.
func buildA2AGatewayDeployment(agent *agentv1alpha1.PlatformAgent) *appsv1.Deployment {
	name := a2aGatewayName(agent)
	leaseEnv := a2aGatewayLeaseEnv(agent)
	labels := a2aLabels(agent, "gateway")
	selector := map[string]string{"app": name}
	podLabels := map[string]string{"app": name}
	for k, v := range labels {
		podLabels[k] = v
	}

	// The inject backend's additions, applied below so the flag appears in
	// one place rather than three branches inside the pod spec. Off, every
	// slice is empty and the render is byte-for-byte what it was.
	var injectEnv []corev1.EnvVar
	var injectPorts []corev1.ContainerPort
	var injectMounts []corev1.VolumeMount
	var injectVolumes []corev1.Volume
	if a2aInjectBackendEnabled() {
		injectEnv = []corev1.EnvVar{
			{Name: a2aInjectListenEnvVar, Value: fmt.Sprintf("%s:%d", a2aInjectListenHost, a2aInjectPort)},
			// The door's own map, beside the chat one rather than over it:
			// the door may be armed next to a real backend, and repointing
			// A2A_PRINCIPAL_MAP would take that backend's identities away.
			{Name: a2aInjectPrincipalMapEnv, Value: a2aInjectPrincipalMapPath},
			{Name: a2aInjectConfirmEnvVar, Value: "true"},
			// The bearer token every request to the door must carry. The
			// gateway refuses to arm the door without it, so a Secret that
			// has not been created yet crash-loops the pod rather than
			// opening an unauthenticated door -- which is why the reference
			// is NOT optional, unlike the Discord token's.
			{Name: a2aInjectTokenEnvVar, ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: a2aInjectName(agent)},
				Key:                  a2aInjectTokenKey,
			}}},
		}
		injectPorts = []corev1.ContainerPort{{Name: "inject", ContainerPort: a2aInjectPort}}
		injectMounts = []corev1.VolumeMount{{
			Name: "inject-principal-map", MountPath: a2aInjectPrincipalMapDir, ReadOnly: true,
		}}
		injectVolumes = []corev1.Volume{{
			Name: "inject-principal-map",
			VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
				LocalObjectReference: corev1.LocalObjectReference{Name: a2aInjectName(agent)},
			}},
		}}
	}
	// The A2A door's additions, the same shape under its own flag. The two
	// doors are independent: either, both or neither.
	if a2aAgentDoorEnabled() {
		injectEnv = append(injectEnv,
			corev1.EnvVar{Name: a2aDoorListenEnvVar, Value: fmt.Sprintf("%s:%d", a2aDoorListenHost, a2aDoorPort)},
			corev1.EnvVar{Name: a2aDoorPrincipalMapEnv, Value: a2aDoorPrincipalMapPath},
			corev1.EnvVar{Name: a2aDoorTokenEnvVar, ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: a2aDoorName(agent)},
				Key:                  a2aDoorTokenKey,
			}}},
		)
		injectPorts = append(injectPorts, corev1.ContainerPort{Name: "a2a", ContainerPort: a2aDoorPort})
		injectMounts = append(injectMounts, corev1.VolumeMount{
			Name: "a2a-door-principal-map", MountPath: a2aDoorPrincipalMapDir, ReadOnly: true,
		})
		injectVolumes = append(injectVolumes, corev1.Volume{
			Name: "a2a-door-principal-map",
			VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
				LocalObjectReference: corev1.LocalObjectReference{Name: a2aDoorName(agent)},
			}},
		})
	}

	var clusterViewEnv []corev1.EnvVar
	if a2aSessionClusterViewEnabled(agent) {
		// The spawner's half of the cluster view: told, and told where the
		// broker and kube-proxy are. Both or neither - the gateway refuses the
		// first without the broker URL (a2a/gateway/config.go).
		clusterViewEnv = []corev1.EnvVar{
			{Name: "A2A_SESSION_CLUSTER_VIEW", Value: "true"},
			{Name: "A2A_CREDENTIAL_PROXY_URL", Value: credentialProxyBaseURL(agent)},
			{Name: "A2A_KUBE_PROXY_URL", Value: kubeProxyURL(agent)},
			{Name: "A2A_KUBE_PROXY_CA_CONFIGMAP", Value: kubeProxyCABundleName(agent)},
			{Name: "A2A_KUBE_PROXY_HOST_CONTEXT", Value: hostClusterContextName(agent)},
			{Name: "A2A_KUBE_PROXY_MODE", Value: kubeProxyMode},
		}
		// The kubectl admission's tier, normalised as for the shell sandbox;
		// the spawner sets it on each session pod beside KUBE_PROXY_URL.
		if tier, ok := kubectlCostTier(agent); ok {
			clusterViewEnv = append(clusterViewEnv, corev1.EnvVar{Name: a2aKubectlCostTierEnv, Value: tier})
		}
		// The exec tier's address, while it renders, for the session pods'
		// commands; the spawner passes it on as CREDENTIAL_PROXY_EXEC_URL.
		if credentialProxyExecTierEnabled(agent) {
			clusterViewEnv = append(clusterViewEnv, corev1.EnvVar{Name: a2aCredentialProxyExecURLEnv, Value: credentialProxyExecTierURL(agent)})
		}
		if universe := effectiveUniverseDomain(agent); isCustomUniverseDomain(universe) {
			clusterViewEnv = append(clusterViewEnv, corev1.EnvVar{Name: agentv1alpha1.GoogleCloudUniverseDomainEnv, Value: universe})
		}
	}

	// The chat backends. The Discord reference is the default for a gateway
	// the CR arms no chat backend on: when the CR names Chat or Slack, a
	// discord-bot Secret left in the namespace does not start a third
	// backend the CR never asked for. Chat (a2aChatArmed) renders the env the
	// gateway's FromEnv reads for the gchat adapter and the projected token
	// the adapter presents to the broker's relay, in slices that stay empty
	// when it is not armed, so every other render is byte-identical to what
	// it was.
	var backendEnv []corev1.EnvVar
	if !a2aSlackArmed(agent) && !a2aChatArmed(agent) && !a2aTeamsArmed(agent) {
		backendEnv = []corev1.EnvVar{
			// Created by hand at install time (the bot token is operator
			// input, never repo content); the reference is optional so the
			// pod schedules before it.
			{Name: "DISCORD_TOKEN", ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
				LocalObjectReference: corev1.LocalObjectReference{Name: a2aDiscordBotSecretName},
				Key:                  a2aDiscordBotTokenKey,
				Optional:             ptr.To(true),
			}}},
		}
	}
	// The Slack backend, beside Chat's when both are armed. The pair is read
	// through the CR's own refs, the ones the legacy broker reads, which is
	// why the legacy consumer is off whenever this is on.
	if a2aSlackArmed(agent) {
		slack := agent.Spec.Integration.Slack
		backendEnv = []corev1.EnvVar{
			{Name: a2aSlackBotTokenEnvVar, ValueFrom: &corev1.EnvVarSource{SecretKeyRef: a2aRequiredSecretRef(slack.BotTokenSecretRef, a2aSlackBotTokenEnvVar)}},
			{Name: a2aSlackAppTokenEnvVar, ValueFrom: &corev1.EnvVarSource{SecretKeyRef: a2aRequiredSecretRef(slack.AppTokenSecretRef, a2aSlackAppTokenEnvVar)}},
			// The allowed-users gate, carried on Chat's terms (see the Chat
			// pair below): normalized the way the gateway reads it, the
			// allow-all flag the legacy rule on the RAW list. This is the
			// gateway's only Slack admission gate (beside refusing another
			// workspace's member): the principal map overrides attribution,
			// so a mapped member the CR does not allow is refused.
			{Name: a2aSlackAllowedUsersEnvVar, Value: strings.Join(a2aAllowlist(slack.AllowedUsers), ",")},
			{Name: a2aSlackAllowAllUsersEnvVar, Value: strconv.FormatBool(allowAllUsers(slack.AllowedUsers))},
		}
		// Proactive posts land here (the chat.notify route), as on Chat.
		// Unset leaves home posts unarmed; a card's conversation posts are
		// served either way.
		if home := strings.TrimSpace(slack.HomeChannel); home != "" {
			backendEnv = append(backendEnv, corev1.EnvVar{Name: a2aSlackHomeChannelEnvVar, Value: home})
		}
		// Answer feedback is on unless the install turns it off; only the
		// off is rendered, so an install that never set the field keeps the
		// gateway's env, and its pod, as they were.
		if slack.AnswerFeedback != nil && !*slack.AnswerFeedback {
			backendEnv = append(backendEnv, corev1.EnvVar{Name: a2aSlackAnswerFeedbackEnvVar, Value: strconv.FormatBool(false)})
		}
		// End-to-end test users, from the operator's own environment and
		// never from the CR, so only an operator deployed for CI or eval
		// renders it; unset, the gateway's env and pod are as they were.
		if users := strings.TrimSpace(os.Getenv(a2aSlackTestUsersEnvVar)); users != "" {
			backendEnv = append(backendEnv, corev1.EnvVar{Name: a2aSlackTestUsersEnvVar, Value: users})
		}
		// The learned-home contract (platformagent_home_channel_record.go):
		// whether the gateway may learn a home channel from the first
		// admitted mention, the record it writes, its own image for the
		// record's writer key, and the switch that arms the learn. The
		// operator reads the record into the projected file both pods mount
		// and the HomeChannelUnset condition. The gateway's home env above
		// stays the CR's: a learned value reaches the gateway through the
		// file, not a re-render.
		backendEnv = append(backendEnv,
			corev1.EnvVar{Name: a2aSlackHomePolicyEnvVar, Value: slackHomeChannelPolicy(agent)},
			corev1.EnvVar{Name: a2aHomeChannelRecordEnvVar, Value: a2aHomeChannelRecordName(agent)},
			corev1.EnvVar{Name: a2aGatewaySelfImageEnvVar, Value: a2aGatewayImage()},
			corev1.EnvVar{Name: a2aHomeChannelLearnEnvVar, Value: a2aHomeChannelLearnEnvValue},
		)
	}
	var chatEnv []corev1.EnvVar
	var chatMounts []corev1.VolumeMount
	// The home-channel projection, read by the notify routes and the learners
	// (a2a/gateway/home_channel.go), whenever Slack or Chat is armed: each
	// reads its own file in the one directory.
	var homeVolumes []corev1.Volume
	var homeMounts []corev1.VolumeMount
	if a2aHomeChannelProjected(agent) {
		homeVolumes = []corev1.Volume{homeChannelProjectionVolume(agent)}
		homeMounts = []corev1.VolumeMount{homeChannelProjectionMount(a2aGatewayChatHomeDir)}
	}
	// The schedule destinations table, with any chat backend
	// (platformagent_schedule_destinations.go).
	if scheduleDestinationsMounted(agent) {
		homeVolumes = append(homeVolumes, scheduleDestinationsVolume(agent))
		homeMounts = append(homeMounts, scheduleDestinationsMount(a2aGatewayScheduleDestinationsDir))
	}
	var chatVolumes []corev1.Volume
	if a2aChatArmed(agent) {
		gchat := agent.Spec.Integration.GoogleChat
		allowed := a2aAllowlist(gchat.AllowedUsers)
		chatEnv = []corev1.EnvVar{
			// The relay is the broker; the gateway pod holds no cloud credential.
			{Name: a2aGchatRelayURLEnvVar, Value: credentialProxyBaseURL(agent)},
			// The allowed-users gate, carried as environment because
			// environment is what the agent cannot rewrite, from the same
			// CR list the legacy pin uses. The list is normalized the way
			// the gateway reads it (a2aAllowlist); the allow-all flag
			// is the legacy consumer's rule on the RAW list (allowAllUsers:
			// absent, or a single empty string), so one CR means one thing
			// in both modes. A degenerate list - whitespace or commas only -
			// is therefore a restriction to nobody here, and the gateway
			// says so at boot (an empty allowlist with allow-all off is the
			// one shape it warns about), rather than becoming allow-all.
			{Name: a2aGchatAllowedUsersEnvVar, Value: strings.Join(allowed, ",")},
			{Name: a2aGchatAllowAllUsersEnvVar, Value: strconv.FormatBool(allowAllUsers(gchat.AllowedUsers))},
			{Name: a2aChatDisplayModeEnvVar, Value: a2aChatDisplayMode(gchat.Mode)},
			// Rendered explicitly at the gateway's default, like
			// A2A_MAX_SESSIONS: the path and the mount below are one fact.
			{Name: a2aGchatTokenPathEnvVar, Value: a2aGchatTokenPath},
		}
		// Proactive posts land here (the chat.notify route). Unset leaves
		// the route serving a kanban card's report back to its conversation
		// only: proactive posts have nowhere to go.
		if home := strings.TrimSpace(gchat.HomeChannel); home != "" {
			chatEnv = append(chatEnv, corev1.EnvVar{Name: a2aGchatHomeChannelEnvVar, Value: home})
		}
		// The learned-home contract for Chat, as for Slack above: Chat's own
		// policy, and the record, image and switch when the Slack block has
		// not rendered them already.
		chatEnv = append(chatEnv, corev1.EnvVar{Name: a2aGchatHomePolicyEnvVar, Value: gchatHomeChannelPolicy(agent)})
		if !a2aSlackArmed(agent) {
			chatEnv = append(chatEnv,
				corev1.EnvVar{Name: a2aHomeChannelRecordEnvVar, Value: a2aHomeChannelRecordName(agent)},
				corev1.EnvVar{Name: a2aGatewaySelfImageEnvVar, Value: a2aGatewayImage()},
				corev1.EnvVar{Name: a2aHomeChannelLearnEnvVar, Value: a2aHomeChannelLearnEnvValue},
			)
		}
		// Answer feedback is on unless the install turns it off; only the
		// off is rendered, as on Slack, so the pod is unchanged by default.
		if gchat.AnswerFeedback != nil && !*gchat.AnswerFeedback {
			chatEnv = append(chatEnv, corev1.EnvVar{Name: a2aGchatAnswerFeedbackEnvVar, Value: strconv.FormatBool(false)})
		}
		chatMounts, chatVolumes = a2aChatRelayToken()
	}
	// The Teams backend, beside Chat's or alone: the same relay token, the
	// Teams relay URL, the CR's allowlist on Chat's terms (a2aAllowlist) and
	// its allow-all switch as the CRD defines it (an empty list with the
	// switch off admits nobody). The tenant and home channel render only when set; the
	// card switch only when off, so a default CR renders nothing extra.
	if a2aTeamsArmed(agent) {
		teams := agent.Spec.Integration.Teams
		chatEnv = append(chatEnv,
			corev1.EnvVar{Name: a2aTeamsRelayURLEnvVar, Value: credentialProxyBaseURL(agent)},
			// The same projected token as Chat's, named so the path and the
			// mount are one fact here rather than two defaults agreeing.
			corev1.EnvVar{Name: a2aTeamsTokenPathEnvVar, Value: a2aGchatTokenPath},
			corev1.EnvVar{Name: a2aTeamsAllowedUsersEnvVar, Value: strings.Join(a2aAllowlist(teams.AllowedUsers), ",")},
			// The explicit switch, as the Hermes render reads it: an empty
			// list with the switch off (the default) admits nobody, which is
			// the CRD's documented meaning, unlike Chat's raw-list rule.
			corev1.EnvVar{Name: a2aTeamsAllowAllUsersEnvVar, Value: strconv.FormatBool(teams.AllowAllUsers != nil && *teams.AllowAllUsers)},
		)
		if teams.TenantId != "" {
			chatEnv = append(chatEnv, corev1.EnvVar{Name: a2aTeamsTenantIDEnvVar, Value: teams.TenantId})
		}
		if home := strings.TrimSpace(teams.HomeChannel); home != "" {
			chatEnv = append(chatEnv, corev1.EnvVar{Name: a2aTeamsHomeChannelEnvVar, Value: home})
		}
		if teams.AdaptiveCards != nil && !*teams.AdaptiveCards {
			chatEnv = append(chatEnv, corev1.EnvVar{Name: a2aTeamsAdaptiveCardsEnvVar, Value: strconv.FormatBool(false)})
		}
		// Answer feedback is on unless the CR or the operator's switch turns
		// it off; only the off is rendered, as on Chat and Slack.
		if teamsAnswerFeedbackOff(teams) {
			chatEnv = append(chatEnv, corev1.EnvVar{Name: a2aTeamsAnswerFeedbackEnvVar, Value: strconv.FormatBool(false)})
		}
		// The marks on a person's message are on unless the operator's
		// switch turns them off; only the off is rendered.
		if os.Getenv(a2aTeamsMessageMarksEnvVar) == strconv.FormatBool(false) {
			chatEnv = append(chatEnv, corev1.EnvVar{Name: a2aTeamsMessageMarksEnvVar, Value: strconv.FormatBool(false)})
		}
		if len(chatVolumes) == 0 {
			chatMounts, chatVolumes = a2aChatRelayToken()
		}
	}

	// The container env, in the order it has always had: the bus, the
	// Discord reference or the Slack backend, the gateway's own settings,
	// then the Chat backend's and the inject door's additions.
	env := []corev1.EnvVar{
		{Name: "NATS_URL", Value: a2aNATSClientURL(agent)},
		a2aNATSCAFileEnvVar(),
		// The bundle's ConfigMap as well as its file: the gateway mounts the
		// same ConfigMap into each session pod it spawns.
		{Name: a2aNATSCAConfigMapEnv, Value: a2aNATSCABundleName(agent)},
		{Name: "NATS_USER", Value: "gateway"},
		{Name: "NATS_PASSWORD", ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
			LocalObjectReference: corev1.LocalObjectReference{Name: a2aCredsSecretName(agent)},
			Key:                  a2aGatewayPasswordKey,
		}}},
	}
	env = append(env, backendEnv...)
	// The people record is on unless the install turns it off, whatever
	// backend is armed; only the off is rendered, so an install that never
	// set the field keeps the gateway's env, and its pod, as they were.
	if agent.Spec.Telemetry != nil && agent.Spec.Telemetry.PeopleSeen != nil && !*agent.Spec.Telemetry.PeopleSeen {
		env = append(env, corev1.EnvVar{Name: a2aPeopleSeenEnvVar, Value: strconv.FormatBool(false)})
	}
	env = append(env, a2aWarmSessionsEnv(agent)...)
	// The console's login token check and the read route it gates (#9208).
	// A setting that can't be rendered renders nothing, which fails closed;
	// the reconcile says why in a Warning event
	// (reasonConsoleIdentityNotRendered).
	if consoleEnv, _ := a2aConsoleIdentityEnv(agent); consoleEnv != nil {
		env = append(env, consoleEnv...)
	}
	// The gateway's conversational memory mode, derived from
	// spec.harness.memory.provider (resolveA2AMemoryMode): "off" when memory
	// is disabled ("none"), "hindsight" when Hindsight-backed, and "file"
	// otherwise (the default "multiuser_memory"). Rendered explicitly at
	// every value so the gateway Deployment states which store is armed.
	env = append(env, corev1.EnvVar{Name: a2aMemoryModeEnvVar, Value: resolveA2AMemoryMode(agent)})
	// The Hindsight endpoint, only on an install whose memory provider is
	// Hindsight-backed (memoryProviderIsHindsightBacked, the chart's own test
	// for deploying Hindsight): the gateway recalls and retains per-user
	// memory for the session route there (#6538), so session pods need no
	// path to Hindsight. hindsight-api's NetworkPolicy already admits the
	// gateway, and the gateway's egress policy admits hindsight-api under the
	// same gate (buildA2AGatewayEgressPolicy). Gated, unlike the platform
	// pod's copy, because the gateway reads the variable's presence as "this
	// install chose Hindsight memory", and an install without it keeps the
	// gateway's env, and its pod, as they were. The chart decides whether to
	// deploy Hindsight from its own values (kube-agents.hindsightEnabled); a
	// CR that names the provider while the chart deploys none leaves the
	// gateway a URL with nothing behind it, which its recall reports as
	// unreachable, the platform pod's behaviour on the same install.
	if memoryProviderIsHindsightBacked(resolveMemoryProvider(agent)) {
		env = append(env, corev1.EnvVar{Name: hindsightAPIURLEnv, Value: hindsightAPIURL(agent)})
	}
	env = append(env, []corev1.EnvVar{
		// Always on (see a2aConsoleDoorEnvVar): the gateway starts
		// on the console door when the install configures no chat
		// backend, and the flag is inert beside one.
		{Name: a2aConsoleDoorEnvVar, Value: "true"},
		// Rendered explicitly even when the CR is silent:
		// the number a `kubectl describe` reader sees is
		// the same one the session quota was sized above,
		// so the two halves cannot drift apart silently.
		{Name: "A2A_MAX_SESSIONS", Value: strconv.Itoa(resolveA2AEffectiveSessions(agent))},
		// The session pod's requests and limits (#2371), always all four,
		// resolved per key over the defaults (ResolveSessionResources), so
		// the rendered Deployment states what the gateway will request.
		{Name: "A2A_SESSION_CPU_REQUEST", Value: sessionQuantity(agent, true, corev1.ResourceCPU)},
		{Name: "A2A_SESSION_MEMORY_REQUEST", Value: sessionQuantity(agent, true, corev1.ResourceMemory)},
		{Name: "A2A_SESSION_CPU_LIMIT", Value: sessionQuantity(agent, false, corev1.ResourceCPU)},
		{Name: "A2A_SESSION_MEMORY_LIMIT", Value: sessionQuantity(agent, false, corev1.ResourceMemory)},
		// The relay binds the durable the provision Job created (#4173).
		{Name: a2aGatewayRelayPrecreatedEnvVar, Value: "true"},
		// The busy notice's threshold, rendered explicitly
		// for the same reason: the number a reader of the
		// live Deployment sees is the bridge worker count it
		// was derived from (a2aBusyNoticeAt).
		{Name: a2aBusyNoticeAtEnvVar, Value: a2aBusyNoticeAt(agent)},
		// The metrics-only listener's port (see
		// a2aGatewayMetricsPort): the container port below
		// and the collector's ingress rule name the same one.
		{Name: a2aGatewayMetricsPortEnvVar, Value: strconv.Itoa(int(a2aGatewayMetricsPort))},
		// Arms the spawner. The gateway shipped its
		// session-spawn path dark behind this flag; the
		// worker image it spawns and the Role that lets
		// it are in this same change, so the flag flips
		// where all three become true together.
		{Name: "A2A_SPAWN_SESSIONS", Value: "true"},
		// Where a plain conversation's first message goes:
		// spec.harness.tuning.defaultRoute, `platform` when
		// unset (resolveA2ADefaultRoute, which on the session
		// route also reads the fitted session cap). Rendered
		// explicitly at every value, like A2A_MAX_SESSIONS
		// above. The session route needs the spawner the line
		// above arms.
		a2aDefaultAddresseeEnv(agent),
		// The image those sessions run. Rendered even
		// when it matches the gateway's own default, so
		// the operator-side override reaches it.
		{Name: "A2A_WORKER_IMAGE", Value: a2aWorkerImage()},
		// Rendered explicitly at its default, like
		// A2A_MAX_SESSIONS above: a reader of the live
		// Deployment can see which posture the events
		// writer-class check is in without knowing the
		// gateway binary's default, and the flip after
		// the retention window is an edit to a value
		// that is already there.
		{Name: a2aStrictEventsWriterEnvVar, Value: a2aStrictEventsWriter()},
		// Armed, and rendered explicitly at that
		// default for the same reason as the line above:
		// the mixed-version concession is an edit to a
		// value that is already visible in the live
		// Deployment, not a variable an operator has to
		// know exists. The gateway passes its own
		// resolved setting down to every session pod it
		// spawns; a2aExecutorSidecarEnv renders the same
		// value onto the bridge sidecar, which reads its
		// own environment rather than the gateway's. Both
		// routes, one switch.
		{Name: a2aCapabilityRequiredEnvVar, Value: a2aCapabilityRequired()},
		// The card stop, rendered explicitly at its
		// default (off) like the two lines above, so
		// turning it on for an install is an edit to a
		// value already in the live Deployment, through
		// the operator's own environment; and its wait,
		// at the gateway's default, so a reader sees the
		// bound beside the switch.
		{Name: a2aCardStopEnvVar, Value: a2aCardStop()},
		{Name: a2aCardStopTimeoutEnvVar, Value: a2aCardStopTimeout},
		// The delegation rounds a profile task may use,
		// rendered explicitly at the one value supported
		// (a2aDelegationRoundsMax), so a reader of the live
		// Deployment sees the bound, and lifting it is an
		// edit to a value already there.
		{Name: a2aDelegationRoundsMaxEnvVar, Value: a2aDelegationRoundsMax()},
		// The namespace from the downward API, not a baked
		// default: the boot-time owner resolution below
		// reads the gateway's own Deployment in THIS
		// namespace.
		{Name: "POD_NAMESPACE", ValueFrom: &corev1.EnvVarSource{FieldRef: &corev1.ObjectFieldSelector{
			FieldPath: "metadata.namespace",
		}}},
		// The attribution salt is SESSION_KV_SALT, the
		// same Secret key the platform agent hashes
		// session metadata with — one human, one
		// pseudonym, on the bus and in session metadata,
		// or the cross-surface audit join silently yields
		// nothing. Same resolver as the agent render,
		// same optional posture: a pod without it
		// degrades to the gateway's derived fallback, the
		// recorded deviation.
		{Name: "SESSION_KV_SALT", ValueFrom: &corev1.EnvVarSource{SecretKeyRef: sessionKVSaltSecretRef(agent)}},
		// The gateway's own Deployment: spawned session
		// pods carry an ownerReference to it, so
		// Kubernetes GC reaps sessions when anything
		// deletes the gateway. The
		// Role above grants the one get this needs.
		{Name: "A2A_OWNER_DEPLOYMENT", Value: name},
		// The identity spawned sessions run as. Rendered
		// rather than baked for the same reason as the
		// creds Secret above: the gateway's default spells
		// it for a CR named platform-agent, and on a
		// renamed CR every session pod would fail to
		// schedule against a ServiceAccount that does not
		// exist. The callout's map is keyed on this exact
		// name, so the render and the spawner must agree
		// or every session is refused at connect.
		{Name: "A2A_SESSION_SERVICE_ACCOUNT", Value: a2aSessionServiceAccountName(agent)},
		// The install's rendered spec.scope, which a profile
		// task's target is checked against
		// (a2aGatewayScopeVolume). Rendered at the gateway's
		// default, so a reader of the live Deployment sees where
		// the file comes from.
		{Name: a2aGatewayScopeFileEnv, Value: scopeDir + "/" + scopeFileName},
		// The install's own project, which the target check
		// admits whatever spec.scope lists, as the reconcile
		// does. Empty on an install with no harness block.
		{Name: a2aGatewayManagementProjectEnv, Value: a2aManagementProject(agent)},
		// Rendered explicitly at the gateway's default, like
		// A2A_GCHAT_TOKEN_PATH: the path and the projected
		// volume below are one fact, and a reader of the live
		// Deployment sees where the Discord and Slack identity
		// tables come from.
		{Name: a2aPrincipalMapEnvVar, Value: a2aPrincipalMapDir},
	}...)
	env = append(env, chatEnv...)
	env = append(env, injectEnv...)
	// The per-tier identity switch, only while it is active
	// (platformagent_tier_identity.go).
	env = append(env, tierIdentityEnv(agent)...)
	env = append(env, clusterViewEnv...)
	env = append(env, a2aTargetAllowlistEnv(agent)...)
	env = append(env, a2aTierMembershipEnv(agent)...)
	if scopePublisherRendered(agent) {
		env = append(env, corev1.EnvVar{Name: a2aResolvedScopeConfigMapEnvVar, Value: scopeResolvedConfigMapName(agent)},
			corev1.EnvVar{Name: a2aScopeClustersConfigMapEnvVar, Value: scopeClustersConfigMapName(agent)})
	}
	// The schedule check (a2a/gateway/schedule_check.go), with the
	// AgentSchedules read its Role carries under the same switch: the trigger
	// ingress holds a schedule's submission to the AgentSchedule it names.
	if AgentSchedulesEnabled() {
		env = append(env, corev1.EnvVar{Name: a2aScheduleCheckEnvVar, Value: "true"})
	}
	// The session worker's harness (spec.harness.sessionWorker.type), only
	// when set: an install that leaves it out renders the gateway it had,
	// so an operator upgrade doesn't roll the gateway for it. The gateway
	// reads unset as core-agent, the worker image's harness.
	if t := a2aSessionHarness(agent); t != "" {
		env = append(env, corev1.EnvVar{Name: a2aSessionHarnessEnvVar, Value: t})
	}
	// The run claims' mint (spec.harness.tuning.runClaims), only while the
	// field is on and runClaimsDecide allows it: absent otherwise, so an
	// install that leaves it off renders the gateway it had.
	if runClaimsDecide(agent).on {
		env = append(env, corev1.EnvVar{Name: a2aMintRunClaimsEnvVar, Value: "true"})
	}
	// The watchers' event kinds and thread sources
	// (spec.harness.tuning.triage.watcherSubmit), only while the field is
	// on: absent otherwise, so an install that leaves it off renders the
	// gateway it had.
	env = append(env, triageWatchersGatewayEnv(agent)...)
	// The session pod's RuntimeClass (spec.harness.experimental.shellSandbox.runtimeClassName),
	// only when set: an install that leaves it out renders the gateway it had,
	// so an operator upgrade doesn't roll the gateway when no runtime class is
	// configured. Matches <agent>-shell and AgentProfile worker pods.
	if rc := shellSandboxRuntimeClassName(agent); rc != nil {
		env = append(env, corev1.EnvVar{Name: a2aSessionRuntimeClassEnvVar, Value: *rc})
	}
	// The election (a2a/gateway/election.go): the Lease the gateway
	// campaigns for and its identity there, with the election on.
	env = append(env, leaseEnv...)
	env = append(env, a2aSessionIdleEnv(agent)...)
	// The report reader's token and the broker's address, on every install
	// (a2a_report_reader.go).
	reportVolumes, reportMounts, reportEnv := a2aReportsGatewayAccess(agent)
	env = append(env, reportEnv...)
	// The profile supervisor gate, once the install has latched (#5301): the
	// cutoff and the profile names file's path, absent until then, so an
	// unlatched gateway's template is unchanged.
	env = append(env, a2aProfileSupervisorCutoffEnv(agent)...)
	env = append(env, a2aGatewayProxyEnv(agent)...)
	// The proxy's CA bundle (spec.proxy.caBundleRef), beside the public roots.
	env = append(env, outboundCAGoEnv(agent)...)
	pullRefs := resolveImagePullSecrets(agent.Spec.Deployment)
	if len(pullRefs) > 0 {
		refNames := make([]string, 0, len(pullRefs))
		for _, ref := range pullRefs {
			refNames = append(refNames, ref.Name)
		}
		env = append(env, corev1.EnvVar{
			Name:  a2aImagePullRefsEnvVar,
			Value: strings.Join(refNames, a2aImagePullRefsSep),
		})
	}

	dep := &appsv1.Deployment{
		TypeMeta:   metav1.TypeMeta{APIVersion: "apps/v1", Kind: "Deployment"},
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: labels},
		Spec: appsv1.DeploymentSpec{
			// One replica and Recreate until the operator knows the image
			// runs the election (scaleOutA2AGateway): an unelected gateway
			// beside another would split the relay durable's deliveries, so
			// two must never overlap. Recreate stops the old one before the
			// new one starts. Elected replicas take turns on the Lease, and
			// scaleOutA2AGateway rolls them with a surge pod instead.
			Replicas:                ptr.To(int32(1)),
			Strategy:                appsv1.DeploymentStrategy{Type: appsv1.RecreateDeploymentStrategyType},
			ProgressDeadlineSeconds: ptr.To(a2aGatewayProgressDeadlineSeconds),
			Selector:                &metav1.LabelSelector{MatchLabels: selector},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: podLabels},
				Spec: corev1.PodSpec{
					ImagePullSecrets: pullRefs,
					// ndots:3, see brokerCallerPodDNSConfig.
					DNSConfig: brokerCallerPodDNSConfig(),
					// The gateway runs as its own ServiceAccount with the
					// narrow Role above - the token this automounts is
					// exactly that grant, nothing ambient.
					ServiceAccountName:           a2aGatewayName(agent),
					AutomountServiceAccountToken: ptr.To(true),
					// Over zones, so a zone outage leaves a standby.
					TopologySpreadConstraints: a2aGatewayTopologySpread(agent),
					SecurityContext: &corev1.PodSecurityContext{
						RunAsNonRoot:   ptr.To(true),
						RunAsUser:      ptr.To(int64(a2aGatewayUID)),
						SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
					},
					Containers: []corev1.Container{{
						Name:  a2aGatewayContainerName,
						Image: a2aGatewayImage(),
						// Same rule as the provision container, caught by the
						// same pass: the image is distroless nonroot, which
						// ships WORKDIR /home/nonroot owned 0700 by 65532, and
						// the pod above runs it as 1000. Latent rather than
						// broken because the gateway binary never stats ".",
						// which is luck rather than a guard. "/" is 0755 on
						// that image and the gateway needs no writable cwd --
						// it wants a directory it can traverse, not one it can
						// write.
						WorkingDir: "/",
						Resources:  a2aResources(a2aGatewayCPURequest, a2aGatewayMemoryRequest, a2aGatewayCPULimit, a2aGatewayMemoryLimit),
						Env:        env,
						// The doors' ports, then the metrics-only
						// listener's, for the chart's PodMonitoring.
						Ports: append(injectPorts, corev1.ContainerPort{
							Name: a2aGatewayMetricsPortName, ContainerPort: a2aGatewayMetricsPort,
						}),
						// The replica holding the Lease is not ready until its
						// event relay binds: the adapters and doors start only
						// after it, and it waits for TASKS rather than exiting. A
						// standby is ready once connected with the Lease read
						// (gateway.ElectedReadiness), so a rolling update's surge
						// pod reads Ready before an old pod stops. At one replica,
						// Recreate stops the old pod first and the probe shows
						// that gap, with the reason in its failure message.
						ReadinessProbe: &corev1.Probe{
							ProbeHandler: corev1.ProbeHandler{
								HTTPGet: &corev1.HTTPGetAction{Path: a2aGatewayReadyzPath, Port: intstr.FromString(a2aGatewayMetricsPortName)},
							},
							PeriodSeconds: 5,
						},
						VolumeMounts: append(append([]corev1.VolumeMount{{
							Name: a2aPrincipalMapVolume, MountPath: a2aPrincipalMapDir, ReadOnly: true,
						}, a2aNATSCABundleMount(), a2aGatewayScopeMount()}, append(chatMounts, homeMounts...)...), append(append(injectMounts, reportMounts...), outboundCAMounts(agent)...)...),
						SecurityContext: hardenedSecurityContext(),
					}},
					Volumes: append(append([]corev1.Volume{a2aPrincipalMapVolumeSource(agent), a2aNATSCABundleVolume(agent), a2aGatewayScopeVolume(agent)}, append(chatVolumes, homeVolumes...)...), append(append(injectVolumes, reportVolumes...), outboundCAVolumes(agent)...)...),
				},
			},
		},
	}
	withA2ATiersFile(agent, &dep.Spec.Template.Spec, a2aGatewayContainerName)
	withA2AProfileNamesFile(agent, &dep.Spec.Template.Spec, a2aGatewayContainerName)
	// The project memory recall's inputs (project_planner.go), only while it runs.
	withGatewayProjectRecall(agent, &dep.Spec.Template.Spec, a2aGatewayContainerName)
	// The session-signing seed (platformagent_a2a_sessionsigningkey.go),
	// mounted for the gateway alone, which signs session turn credentials
	// with it behind A2A_MINT_RUN_CLAIMS (a2a/gateway/session_credential.go).
	withA2ASessionSigningSeed(agent, &dep.Spec.Template.Spec, a2aGatewayContainerName)
	// The capability-signing seed (platformagent_a2a_capsigningkey.go),
	// mounted for the gateway alone, which signs the capability entries it
	// mints with it.
	withA2ACapSigningSeed(agent, &dep.Spec.Template.Spec, a2aGatewayContainerName)
	return dep
}

// a2aProvisionState reports where the provision Job stands, because nothing
// watches Jobs (a Job watch would mean a cluster-wide informer every install
// pays for; see a2aReader). Pending drives a requeue so completion — or the
// TTL removing a finished Job — is noticed without an unrelated event; failed
// drives a Degraded status so a dead bus is visible in `kubectl describe`
// rather than sitting behind a Ready phase.
type a2aProvisionState struct {
	done    bool
	failed  bool
	message string

	// profileSupervisorFormLatch is whether the ProfileSupervisorForm latch
	// is wanted (#5301): the dispatcher writes the six-token form. Written
	// by the status writers, as BusProvisioned is, so a settled pass saves it.
	profileSupervisorFormLatch bool
	// profileSupervisorFormHeldBy names a reader holding the install on the
	// five-token form because it runs an image other than this operator's
	// render; the condition says so (ReaderNotOnReleaseImage).
	profileSupervisorFormHeldBy string

	// busMeta is the JetStream meta group check's finding on a pass that
	// made it (checkA2ABusMeta), for the A2ABusMetaGroup condition.
	busMeta a2aBusMetaState

	// homeRecord is the home-channel record the reconcile read once
	// (platformagent_home_channel_record.go), carried to the projection and
	// the status writers so the file and the HomeChannelUnset condition
	// follow one read; the zero value is no record.
	homeRecord homeChannelRecord

	// AuthMapVersion is the identity-map version this reconcile rendered.
	// BusCredentialsReady is the callout confirming it is serving this
	// value, so it has to travel out of the render to the status write.
	AuthMapVersion string

	// dispatcherJobMode is what the dispatcher step made of Job mode
	// (reconcileA2ADispatcherWithJobMode), nil when it made nothing of it,
	// for the DispatcherJobMode condition written on the way out.
	dispatcherJobMode *metav1.Condition
	// dispatcherCeiling is the DispatcherCeiling verdict, written on
	// the way out (syncDispatcherCeiling).
	dispatcherCeiling *metav1.Condition

	// gatewayHeld reports that the gateway Deployment was withheld this
	// pass because BusCredentialsReady is not yet true. It exists to make
	// the reconcile poll: the callout Deployment is owned, so its readiness
	// change does trigger a pass, but the condition this gate reads is
	// written on the way OUT of the previous one, and nothing else is
	// guaranteed to wake the reconcile that finally sees it.
	gatewayHeld bool
	// gatewayWaking reports that a gateway an older operator ran at zero
	// replicas (it darkened gateways with no chat backend, writing the
	// A2AGateway condition with reason NoChatBackend) is back at one
	// replica, and the informer does not yet count it ready. The status
	// writers keep the A2AGateway condition, as WaitingForReplica, while it
	// holds, and it shares the reconcile's requeue with gatewayHeld. It is
	// the upgrade path only: this operator never darkens a gateway.
	gatewayWaking bool
	// calloutStalled is the callout Deployment's name while the Deployment
	// controller reports its rollout past the progress deadline
	// (a2aCalloutRolloutStalled), "" otherwise. The bus does not wait on
	// such a rollout, and the status writers carry it as
	// a2aCalloutStalledConditionType so the wedged rollout is visible.
	calloutStalled string
	// busImageHeld is the A2ABusImageHeld message while the bus version guard
	// renders the recorded image instead of the operator's own
	// (guardA2ABusImage), "" otherwise.
	busImageHeld string
	// busGrowHeld is the A2ABusMigrationHeld message while a busReplicas
	// change from one server to three waits for every bus server to report a
	// NATS version a2aBusGrowFloor or later (a2aBusGrowRefusalForStart), ""
	// otherwise.
	busGrowHeld string
	// busVersion is the A2ABusServerVersion condition the version walk calls
	// for, and busWalkRequeue how soon it reads its gate again (#8031).
	busVersion     a2aBusVersionState
	busWalkRequeue time.Duration
	// keyRotation is the capability-signing key's rotation, for
	// A2AKeyRotating and the requeue: its message is empty when none is in
	// flight.
	keyRotation a2aKeyRotationState
	// provisionRetrying is the A2AProvisionRetrying message while the
	// current provision Job has failed pods and has neither completed nor
	// given up, "" otherwise. The Job retries up to its backoffLimit before
	// JobFailed (and A2AProvisionFailed) appears, which can take over an
	// hour; this makes the retries visible meanwhile without touching
	// BusProvisioned, Ready or the phase (#7100).
	provisionRetrying string
	// calloutMap is what the callout pods' /status said about the identity
	// map this pass rendered (A2AIdentityMapApplied, #4487); nil on a pass
	// that did not get as far as rendering one.
	calloutMap *calloutMapState
	// busHeld reports that a running bus was left on its current config
	// this pass because a callout replica is not yet on the current spec
	// (a2aBusWaitsForCallout). It shares the reconcile's requeue with
	// gatewayHeld.
	busHeld bool
	// jobName is the provisioning Job this pass rendered, by its digest
	// name. The status writer names it when it is what Ready waits on,
	// and carrying it saves re-rendering the JobSpec to hash it again.
	jobName string
	// jobHeld reports that the provision Job's creation was withheld this
	// pass because no auth callout replica is ready yet (the gate at the
	// create site). It shares the requeue with !done, which it implies.
	jobHeld bool
	// mcpNotRendered is the reason the MCP server was removed rather than
	// rendered this pass with its door on: a2aMCPIdentityUnownedReason for
	// a ServiceAccount under the MCP pod's name that is not this
	// PlatformAgent's (reconcileA2AMCPBrokerIdentity),
	// a2aMCPTokenUnownedReason for its token Secret (ensureA2AMCPToken), ""
	// otherwise. The status writers carry it as a2aMCPIdentityConditionType.
	mcpNotRendered string
	// busReplicasPersisted is status.busReplicas as the CR carried it before
	// this pass resolved it (resolveA2ABusReplicas sets the in-memory copy).
	// The status writers skip a pass whose status is unchanged, and they
	// compare against the in-memory copy, so this is what tells them the
	// resolved count still has to be written.
	busReplicasPersisted int32
	// scopeCondition is the ScopeResolved condition reconcileScopePublisher
	// read off the resolved-scope ConfigMap, nil for a scope with nothing to
	// resolve; the status writers carry it. scopeRequeue is when the
	// reconcile has to look again: the next publisher run, or the moment
	// the document goes stale, whichever is first; zero for no deadline.
	scopeCondition *metav1.Condition
	// scopeClustersCondition is the ScopeClustersListed condition
	// (scopeClustersListedCondition), nil without an ok document.
	scopeClustersCondition *metav1.Condition
	scopeRequeue           time.Duration
	// tierPermissions is the TierPermissionsRendered condition applyA2ATiers
	// decided; the status writers carry it (tierPermissionsConditionCurrent,
	// setTierPermissionsCondition). Undecided when Tiers couldn't be read.
	tierPermissions tierPermissionsOutcome
	// builtinSchedulesCondition is the BuiltinSchedules condition
	// reconcileBuiltinSchedules computed, nil when there's nothing to say;
	// builtinSchedulesRequeue is how soon the renderer wants to look again
	// (a replaced schedule's deletion in flight, a write that raced), zero
	// for no need.
	builtinSchedulesCondition *metav1.Condition
	builtinSchedulesRequeue   time.Duration
	// fleetAuditNotGatedCondition is the FleetAuditNotGated condition
	// (fleetAuditNotGatedCondition), nil for none.
	fleetAuditNotGatedCondition *metav1.Condition
	// onboarding is the status.onboarding the pass writes
	// (onboardingStatusFor), nil to leave it as it is.
	onboarding *agentv1alpha1.PlatformAgentOnboardingStatus
	// leaseRequeue is how long until a held-back recreate of the gateway's
	// Lease is due (ensureA2AGatewayLease); zero when none is held.
	leaseRequeue time.Duration
	// kvCompactRequeue is when the next session-state compact Job is due
	// (reconcileA2ASessionStateCompact): just past the hour, or sooner while
	// an earlier run holds this one back. Zero when the bus isn't
	// provisioned.
	kvCompactRequeue time.Duration
	// busPodRequeue is how long until a bus pod stuck on an old revision is
	// due for replacement (replaceStuckA2ANATSPod); zero when none waits.
	busPodRequeue time.Duration
	// busReloadRequeue is when to check again on a bus config reload still
	// pending (planA2ABusReload). Zero when none is.
	busReloadRequeue time.Duration
	// drainEndRequeue is when the earliest tier drain ends (#3659, #5850):
	// the tier's teardown is that pass's, and nothing watched moves when a
	// drain's end passes, so the pass has to be asked for. An ended drain
	// (end-tier-drain) is minutes away, not hours.
	drainEndRequeue time.Duration
	// profileHoldRequeue is when to check again on a newly bound profile
	// held until every bus server has loaded its config
	// (a2aDispatchableProfiles). Zero when none is held.
	profileHoldRequeue time.Duration
	// gatewayElected is the image the pod holding the gateway's Lease runs,
	// as this pass read it, or nil when it couldn't tell
	// (observeA2AGatewayElection). The status writers carry it as the
	// GatewayElected condition (gatewayElectedImage).
	gatewayElected *string
	// busMigrationPersisted is status.busMigration as the CR carried it
	// before this pass advanced it, and busMigrationCaptured says the pass
	// took it. A phase can change the run's status without changing the
	// A2ABusMigrating condition or the count (freezeConfirmed is one), so
	// the writers compare this too, or the change is never written.
	busMigrationPersisted *agentv1alpha1.BusMigrationStatus
	busMigrationCaptured  bool
}

// busMigrationStatusCurrent reports the run's status unchanged by this pass.
func busMigrationStatusCurrent(agent *agentv1alpha1.PlatformAgent, a2a a2aProvisionState) bool {
	return !a2a.busMigrationCaptured || reflect.DeepEqual(agent.Status.BusMigration, a2a.busMigrationPersisted)
}

// wantsRequeue reports whether a pass should come back at a2aPendingRequeue
// rather than wait for an event: the stack is still converging, the gateway
// or the bus is held, or the callouts haven't settled on the map (a map
// taken changes nothing the operator watches).
func (s a2aProvisionState) wantsRequeue() bool {
	return !s.done || s.gatewayHeld || s.gatewayWaking || s.busHeld || s.calloutMap.unsettled()
}

// a2aSessionDNSClusterIPs is the resolved cluster DNS VIP list for the session
// fence's DNS rule. Ungated through the shared helper: spec.networkPolicy
// .enabled withholds the agent's own gateway policy and nothing else, so a
// profile that returned early on that flag would pin this rule to the
// fallback VIP and discard a documented override on a policy that is still
// enforcing. Nor does the flag switch the fence off — it is a knob about the
// agent pod's policy, and reading it as permission to unfence the workers
// would make delegation the way around the agent's own allowlist, which is
// the hole this fence closes.
func (r *PlatformAgentReconciler) a2aSessionDNSClusterIPs(ctx context.Context, agent *agentv1alpha1.PlatformAgent) []string {
	return r.ungatedDNSClusterIPs(ctx, agent)
}

// reconcileA2ANetworkFencesNow is reconcileA2ANetworkFences on a reading it
// takes itself, for a caller outside reconcileA2AStack's pass (the refusal
// path): that pass reads once and so must not use this.
func (r *PlatformAgentReconciler) reconcileA2ANetworkFencesNow(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (gatewayFenced, profileFenced, dispatcherFenced bool, err error) {
	return r.reconcileA2ANetworkFences(ctx, agent, r.readProfileNamespace(ctx, agent))
}

// reconcileA2ANetworkFences applies the NetworkPolicies that fence the next
// stack: the bus's ingress policy, the session pods' egress one, and the
// capability verifier's, plus the gateway's own fence while the gateway
// Deployment exists, the profile dispatcher's while its Deployment exists,
// and each door's fence while its flag is set.
//
// Separate from the rest of reconcileA2A because a NetworkPolicy is not
// rendering, it is a guardrail, and #1247 settled what that distinction costs:
// a policy that stops being reconciled is one an operator can delete
// permanently, and nothing selecting a Pod does not leave it restricted, it
// leaves NetworkPolicy permitting all egress. Every refusal path in Reconcile
// returns before reconcileA2A is reached, so the fences needed the same rescue
// reconcileAgentNetworkGuardrails already gives <name>-gateway-netpol and
// <name>-sandbox-metadata-deny — which is the caller that reaches this on a
// refusal.
//
// The session fence is the one that makes this worth the split. A session pod
// runs worker code the model steers, and buildA2ASessionNetworkPolicy is the
// whole of what confines it: deny-all ingress, and an egress allowlist of DNS,
// the bus, and LiteLLM. Delete it while the CR sits Degraded over an unrelated
// bad CIDR and the confinement is gone from pods that are still running, with
// the status naming the CIDR and saying nothing about the fence.
//
// gatewayFenced reports whether this pass applied the gateway's own fence.
// reconcileA2A reads it so that fence is written once per pass (see the
// gateway section there); the refusal path has no use for it.
//
// It works on a reading of the profile namespace the caller took:
// reconcileA2AStack's, the one its identity map and dispatcher take too, so
// profileFenced never says ready on a pass whose profile list was dropped as
// absent (#9533). Callers outside that pass use reconcileA2ANetworkFencesNow.
// dispatcherFenced reports the same of the profile dispatcher's fence
// (buildA2ADispatcherNetworkPolicy), which reconcileA2A hands to the
// dispatcher's render so that fence too is written once per pass.
func (r *PlatformAgentReconciler) reconcileA2ANetworkFences(ctx context.Context, agent *agentv1alpha1.PlatformAgent, ns profileNamespaceReading) (gatewayFenced, profileFenced, dispatcherFenced bool, err error) {
	dnsClusterIPs := r.a2aSessionDNSClusterIPs(ctx, agent)
	// The profile namespace's fence goes first, and the bus admits that
	// namespace only once the fence is in place (agentprofile_namespace.go).
	// A failure confined to the profile namespace (a terminating namespace,
	// a policy there refusing the write) must not cost the agent namespace
	// its fences: the peer is withheld and the rest are applied before the
	// error is returned.
	profileFenced, profileErr := r.reconcileProfileFenceRead(ctx, agent, dnsClusterIPs, ns)
	if profileErr != nil {
		profileFenced = false
	}
	nats := buildA2ANATSNetworkPolicy(agent)
	if !profileFenced {
		withoutProfilePeer(nats, agent)
	}
	fences := []*networkingv1.NetworkPolicy{
		nats,
		buildA2ASessionNetworkPolicy(agent, dnsClusterIPs),
		buildA2AVerifierNetworkPolicy(agent, dnsClusterIPs),
	}
	// The gateway fence rides here with the others, for the reason this
	// function exists: it is what withholds a task-submission endpoint from
	// the pod network, so that the door's token is presented only from the
	// node path its caller uses, and a refused CR must
	// not be a window in which deleting it sticks. Its removal when the flag
	// goes off is removeA2AInjectBackend's (removeA2AAgentDoor's for the
	// A2A door's fence below), not this function's -- a fence left standing
	// over a Service that is gone denies nothing and costs nothing, so the
	// ordering hazard runs the safe way.
	if a2aInjectBackendEnabled() {
		fences = append(fences, a2aInjectNetworkPolicyWithOperatorPeer(agent, r.OperatorNamespace))
	}
	if a2aAgentDoorEnabled() {
		fences = append(fences, a2aDoorNetworkPolicyWithOperatorPeer(agent, r.OperatorNamespace))
	}
	if a2aMCPDoorEnabled() {
		fences = append(fences, buildA2AMCPNetworkPolicy(agent))
	}
	if a2aCuratorEnabled() {
		fences = append(fences, buildA2ACuratorNetworkPolicy(agent, dnsClusterIPs))
	}
	if teamsInboundEnabled(agent) {
		fences = append(fences, buildTeamsInboundNetworkPolicy(agent, dnsClusterIPs))
	}
	// The gateway's own fence, keyed on the gateway rather than a flag: the
	// metrics listener binds every interface whenever the pod runs. Here for
	// the refusal-path rescue, so it is applied over a gateway that exists.
	// On the first render the Deployment is absent here, and reconcileA2A
	// writes the fence itself just ahead of the Deployment it fences; it
	// does so only when this pass reports it did not, so a running install
	// applies it once per pass, not twice. Not applied when the Deployment
	// is absent, so a gateway held for the callout does not get a fence over
	// nothing. Read from the cache: Deployment is an Owns() kind. A stale hit
	// renders a fence that the held path removes, or that fences the gateway
	// the render path then creates; a stale miss skips it for one pass on the
	// refusal path only (on the render path reconcileA2A picks it up).
	// Only a gateway this agent controls: another agent's Deployment can have
	// this name (an agent named "<this>-a2a" renders "<this>-a2a-gateway" as
	// its own agent Deployment), and fencing it would confine that agent's
	// pods with this one's gateway policy.
	gatewayDep := &appsv1.Deployment{}
	switch err := r.Get(ctx, types.NamespacedName{Name: a2aGatewayName(agent), Namespace: agent.Namespace}, gatewayDep); {
	case err == nil && metav1.IsControlledBy(gatewayDep, agent):
		fences = append(fences,
			a2aGatewayFencePolicyWithOperatorPeer(agent, r.OperatorNamespace),
			// Its egress policy goes with it, on the same terms (#6553).
			r.a2aGatewayEgressPolicy(ctx, agent, dnsClusterIPs),
		)
		gatewayFenced = true
	case err != nil && !errors.IsNotFound(err):
		return false, false, false, err
	}
	// The dispatcher's fence, on the gateway's terms: its metrics listener
	// binds every interface whenever the pod runs, so a refused CR must not
	// be a window in which deleting the fence sticks. Keyed on the
	// dispatcher's Deployment, read from the cache (an Owns() kind); on the
	// first render it is absent here and reconcileA2ADispatcherHolding writes
	// the fence ahead of the Deployment, only when this pass did not. Only a
	// dispatcher this agent controls, as for the gateway: fencing a Deployment
	// of this name another agent controls would confine its pods with this
	// one's dispatcher policy.
	dispatcherDep := &appsv1.Deployment{}
	switch err := r.Get(ctx, types.NamespacedName{Name: a2aDispatcherName(agent), Namespace: agent.Namespace}, dispatcherDep); {
	case err == nil && metav1.IsControlledBy(dispatcherDep, agent):
		fences = append(fences, buildA2ADispatcherNetworkPolicy(agent))
		dispatcherFenced = true
	case err != nil && !errors.IsNotFound(err):
		return false, false, false, err
	}
	for _, np := range fences {
		if err := ctrl.SetControllerReference(agent, np, r.Scheme); err != nil {
			return false, false, false, err
		}
		if err := r.applyManaged(ctx, agent, np); err != nil {
			return false, false, false, fmt.Errorf("failed to apply A2A NetworkPolicy %s: %w", np.Name, err)
		}
	}
	if profileErr != nil {
		return gatewayFenced, false, dispatcherFenced, &profileNamespaceError{err: profileErr}
	}
	return gatewayFenced, profileFenced, dispatcherFenced, nil
}

// reconcileA2A renders the A2A stack.
//
// A failure confined to the profile namespace (its fence or its quota
// refused, say by an admission policy scoped there) is logged and doesn't
// stop the stack, the status writes or the requeue terms: the namespace is
// optional (agentprofile_namespace.go, profileNamespaceFailure).
// homeRec is the home-channel record the reconcile read this pass: the
// projection written with the gateway's identity carries it, and it travels
// on the state to every status writer after the render.
func (r *PlatformAgentReconciler) reconcileA2A(ctx context.Context, agent *agentv1alpha1.PlatformAgent, homeRec homeChannelRecord) (a2aProvisionState, error) {
	var profileErr error
	state, err := r.reconcileA2AStack(ctx, agent, &profileErr, homeRec)
	if profileErr != nil {
		r.profileNamespaceFailure(ctx, agent, "render", profileErr)
	}
	return state, err
}

func (r *PlatformAgentReconciler) reconcileA2AStack(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profileErr *error, homeRec homeChannelRecord) (a2aProvisionState, error) {
	state := a2aProvisionState{homeRecord: homeRec}
	// The profile namespace, read once for the whole pass: the identity map,
	// the fences and the dispatcher all take this answer. Read again later,
	// a namespace turning ready mid-pass would open the pool gate on a pass
	// that had already dropped its profiles, and the pool step would delete
	// every warm pool (gke-labs/kube-agents#9533).
	profileNS := r.readProfileNamespace(ctx, agent)
	// Present, any hold window recorded on the dispatch config is over, here
	// rather than at the dispatcher step so a pass that stops before it still
	// ends it: a stale start would make a later absence's window short or
	// nothing. A failed clear is retried by the next present pass.
	if profileNS.err == nil && profileNS.ready {
		if err := r.clearProfileNamespaceAbsentSince(ctx, agent); err != nil {
			logf.FromContext(ctx).Error(err, "ending the dispatch config's absent-namespace hold window")
		}
	}

	// First: everything below renders from the server count, and a count
	// read before this would be last pass's, or the default.
	state.busReplicasPersisted = agent.Status.BusReplicas
	state.busMigrationPersisted, state.busMigrationCaptured = agent.Status.BusMigration.DeepCopy(), true
	busGrowHeld, err := r.resolveA2ABusReplicasHeld(ctx, agent)
	if err != nil {
		return state, fmt.Errorf("resolving the A2A bus's server count: %w", err)
	}
	state.busGrowHeld = busGrowHeld
	r.noteA2ABusSingleServer(ctx, agent)
	// A count change (a migration's phase moving the bus between one server
	// and three) leaves streams that are not there until the migration puts
	// them back, so the provisioned-once record no longer describes the
	// bus. Dropping it makes the provision Job count toward Ready again until
	// the one after the migration, held until it ends, completes.
	if state.busReplicasPersisted != 0 && state.busReplicasPersisted != agent.Status.BusReplicas {
		meta.RemoveStatusCondition(&agent.Status.Conditions, busProvisionedConditionType)
	}

	creds, err := r.ensureA2ACredsSecret(ctx, agent)
	if err != nil {
		return state, fmt.Errorf("failed to ensure A2A NATS creds: %w", err)
	}

	// Before the config, because the config carries the public halves. A
	// nats.conf rendered without them would name an issuer nothing holds and
	// refuse every callout-authenticated connection.
	calloutKeys, err := r.ensureA2ACalloutKeysSecret(ctx, agent)
	if err != nil {
		return state, fmt.Errorf("failed to ensure A2A callout keys: %w", err)
	}

	// Before the callout, which is rendered with its public half. The seed
	// is the dispatcher's, and nothing mounts it until a dispatcher does.
	taskSigningKey, err := r.ensureA2ATaskSigningKeySecret(ctx, agent)
	if err != nil {
		return state, fmt.Errorf("failed to ensure the A2A task-signing key: %w", err)
	}
	// Before the gateway, which mounts its seed and can't start without it.
	if _, err := r.ensureA2ASessionSigningKeySecret(ctx, agent); err != nil {
		return state, fmt.Errorf("failed to ensure the A2A session-signing key: %w", err)
	}
	// Before the gateway, which mounts its seed, and the verifier, which is
	// rendered with its public half, or both halves while a rotation
	// overlaps two keys (platformagent_a2a_keyrotation.go).
	capSigning, err := r.reconcileA2AKeyRotation(ctx, agent, a2aCapSigningRotation)
	if err != nil {
		return state, fmt.Errorf("failed to ensure the A2A capability-signing key: %w", err)
	}
	state.keyRotation = capSigning

	// Before the config and every client: the server mounts the serving pair
	// and each client mounts the bundle, and a pod started against a Secret
	// or ConfigMap that does not exist yet waits in ContainerCreating.
	natsTLS, err := r.ensureA2ANATSTLS(ctx, agent)
	if err != nil {
		return state, fmt.Errorf("failed to ensure A2A NATS TLS: %w", err)
	}

	// The identity map before the server that will be authorizing against
	// it: the callout refuses connections until it is serving a map, so
	// rendering the map first shortens the window in which a restarting bus
	// has a callout with nothing to say.
	var profiles []agentv1alpha1.AgentProfile
	if !r.agentProfilesUnreadable {
		var err error
		if profiles, err = boundAgentProfiles(ctx, r.Client, agent, r.tiersUnreadable); err != nil {
			return state, fmt.Errorf("failed to list AgentProfiles: %w", err)
		}
	}
	// Every bound profile, as a2aCapBucketAgeFor reads them, so the
	// provision Job built below has the name the supervisor form looks for.
	capAge, _ := a2aCapBucketAge(agent, profiles)
	// A profile's identities are ServiceAccounts in the profile namespace,
	// so without that namespace (marked as the chart's) there are none to
	// render: whoever made a namespace of that name must not get them. A
	// failed read returns, as a failed list does above, and leaves the
	// applied map as it is. Dropping the entries instead would revoke every
	// profile's identity on an API-server blip, and the map lives in the
	// agent's namespace, so the profile-namespace rule (skip and carry on)
	// doesn't apply to it.
	// A pass that drops bound profiles this way keeps the dispatch config
	// listing the admitted ones it listed live (dispatchHold): their absence
	// is the namespace's, not theirs. The identity map, the bus config and
	// the dispatcher's grant still drop them; the grant keeps their
	// supervisor subjects through draining, read against the empty list
	// below, which names every profile the applied config lists, so it
	// covers what the held config lists.
	var dispatchHold dispatchConfigHold
	if len(profiles) > 0 {
		if profileNS.err != nil {
			return state, fmt.Errorf("failed to read the profile namespace for the identity map: %w", profileNS.err)
		}
		if !profileNS.ready {
			dispatchHold.absent = true
			resolved := resolveAgentProfileIdentities(agent, profiles)
			for _, p := range profiles {
				if resolved[p.Name].refused == nil {
					dispatchHold.bound = append(dispatchHold.bound, p)
				}
			}
			profiles = nil
		}
	}
	// The profiles the dispatcher may take: a newly bound one waits until
	// every bus server has loaded its config entry, the gateway's deny on its
	// supervisor subjects (platformagent_a2a_profile_hold.go). The bus config
	// below carries every bound profile; the dispatcher's grant here and its
	// dispatch config carry only these. While any waits, the pass looks again
	// at the reload's recheck.
	dispatchable, held, err := r.a2aDispatchableProfiles(ctx, agent, profiles)
	if err != nil {
		return state, err
	}
	state.drainEndRequeue = earliestDrainEnd(profiles, time.Now())
	// The profiles still draining (#5074), read once from the applied
	// dispatch config for both renders: the identity map keeps their
	// .supervisor grant exactly as long as the dispatch config lists them.
	// Against the dispatchable set, not every bound profile: a draining
	// profile bound again before the bus has loaded it is held, so it keeps
	// draining until it is dispatchable.
	draining, err := r.dispatchDraining(ctx, agent, dispatchable)
	if err != nil {
		return state, err
	}
	if len(held) > 0 {
		state.profileHoldRequeue = a2aBusReloadRecheck
		// With the dispatcher off, only the card waits.
		what := "holding newly bound AgentProfiles out of the dispatcher until every A2A bus server has loaded their config"
		if !a2aDispatcherEnabled() {
			what = "holding newly bound AgentProfiles' cards until every A2A bus server has loaded their config"
		}
		logf.FromContext(ctx).Info(what, "profiles", held)
	}
	// The install's tiers, which the verifier, the gateway and the callout
	// mount (optional, so ordering against their Deployments doesn't
	// matter), before the identity map that may name one of them: an early
	// return between the two then never leaves a map naming a tier whose
	// file was not written.
	tierPermissions, err := r.applyA2ATiers(ctx, agent, profiles)
	if err != nil {
		return state, err
	}
	state.tierPermissions = tierPermissions
	// The profile names the gateway and the MCP server take profile-ness
	// from once latched (#5301): the same names as the bus's per-profile
	// deny below, from the same call. Optional on both pods, so ordering
	// against their Deployments doesn't matter.
	gateProfiles, _, gateErr := dispatcherGrantNamesErr(agent, profiles, draining)
	if err := r.applyA2AProfileNames(ctx, agent, gateProfiles, gateErr); err != nil {
		return state, err
	}
	// The cap bucket's raise principal, while its run is open
	// (platformagent_a2a_cap_raise.go), from the run record the operator
	// writes, not from the PlatformAgent.
	capRaise := r.capRaiseIdentities(ctx, agent, a2aKVCompactClock())
	authMaps, authMapVersion, err := buildA2AAuthMapConfigMapsHeld(agent, profiles, dispatchable, draining, capRaise)
	if err != nil {
		return state, fmt.Errorf("failed to render the A2A identity map: %w", err)
	}
	// Every shard, in index order, then the shards the previous render had
	// and this one does not. The callout serves a new version only once it
	// holds every shard of it, so a pass that dies between two applies
	// leaves the callout on the previous version, not on half of this one.
	for _, authMap := range authMaps {
		if err := ctrl.SetControllerReference(agent, authMap, r.Scheme); err != nil {
			return state, err
		}
		if err := r.applyManaged(ctx, agent, authMap); err != nil {
			return state, fmt.Errorf("failed to apply the A2A identity map shard %s: %w", authMap.Name, err)
		}
	}
	if err := r.pruneA2AAuthMapShards(ctx, agent, len(authMaps)); err != nil {
		return state, fmt.Errorf("failed to prune stale A2A identity map shards: %w", err)
	}
	state.AuthMapVersion = authMapVersion
	// Whether the callouts took that map, or refused it and serve the one
	// they had. An unreadable answer hides a refusal, so turning unreadable
	// is a Warning, once per transition.
	mapState := r.readCalloutMapState(ctx, agent, authMapVersion)
	if prev := meta.FindStatusCondition(agent.Status.Conditions, a2aIdentityMapAppliedConditionType); mapState.reason == a2aIdentityMapStatusUnreadable &&
		(prev == nil || prev.Reason != a2aIdentityMapStatusUnreadable) {
		r.recordEvent(agent, corev1.EventTypeWarning, a2aIdentityMapStatusUnreadable, mapState.message)
	}
	state.calloutMap = &mapState

	// The auth callout, before the bus's config and before anything that
	// dials the bus. nats.conf names it as the authority for every
	// non-exempt connection, so a bus standing up without it accepts only
	// the static users and refuses everything else — and refuses it as an
	// Authorization Violation, which reads exactly like a credential
	// problem. Ahead of the config for the hold below.
	calloutGeneration, err := r.reconcileA2ACallout(ctx, agent, taskSigningKey.Public, len(authMaps))
	if err != nil {
		return state, err
	}

	// A running bus moves to a new config only once no callout pod of an
	// older spec can answer (a2aBusWaitsForCallout). Every client
	// reconnects when the bus restarts, and the callout that answers a
	// reconnect decides the account it lands in, so a replica still on the
	// previous identity map would place it by that map until it next
	// reconnects. The config Secret is held with the StatefulSet, so a bus
	// pod restarted for any other reason meanwhile comes back on the config
	// it was running. A bus that is down, its pod not Ready for
	// a2aNATSStuckPodGrace and no callout replica Ready, does not wait.
	if stalled := (&appsv1.Deployment{}); r.Get(ctx, types.NamespacedName{Name: a2aCalloutName(agent), Namespace: agent.Namespace}, stalled) == nil &&
		a2aCalloutRolloutStalled(stalled, calloutGeneration) {
		state.calloutStalled = stalled.Name
	}
	// The profiles the dispatcher writes .supervisor for, for the gateway's
	// deny on those subjects (gatewayProfileSupervisorDeny): the admitted
	// ones and the ones still draining, the same names as the dispatcher's
	// grant. A profile the controller refuses gets neither. The list is in
	// the config and not the pod template's hash, so a profile admitted,
	// removed or done draining reaches every bus server by a reload
	// (planA2ABusReload) rather than a restart or a roll.
	profileNames, _ := dispatcherGrantNames(agent, profiles, draining)
	// The version guard: the bus never runs an older server than it has,
	// and a newer one is recorded before the roll that starts it.
	confHash := a2aConfigRolloutHash(agent, creds, calloutKeys, natsTLS.ServingFingerprint)
	guard, err := r.guardA2ABusVersion(ctx, agent, confHash)
	if err != nil {
		return state, err
	}
	state.busImageHeld = guard.message
	state.busVersion, state.busWalkRequeue = guard.version, guard.requeue
	state.busWalkRequeue = a2aBusGrowHeldRequeue(state.busGrowHeld, state.busWalkRequeue)
	sts := buildA2ANATSStatefulSet(agent, confHash)
	setA2ABusServerImage(sts, guard.image)
	busHeld, err := r.a2aBusWaitsForCallout(ctx, agent, sts, calloutGeneration)
	if err != nil {
		return state, err
	}
	if busHeld {
		state.busHeld = true
		logf.FromContext(ctx).Info("holding the A2A bus on its current config until no auth callout pod of an older spec is left",
			"statefulset", sts.Name, "callout", a2aCalloutName(agent))
	} else {
		config := buildA2ANATSConfigSecret(agent, creds, calloutKeys, profileNames)
		reload, err := r.planA2ABusReload(ctx, agent, config, sts, time.Now())
		if err != nil {
			return state, err
		}
		if err := r.actOnA2ABusReload(ctx, agent, reload); err != nil {
			return state, err
		}
		if err := r.stampA2ABusPreviousProfiles(ctx, agent, config, sts); err != nil {
			return state, err
		}
		if err := ctrl.SetControllerReference(agent, config, r.Scheme); err != nil {
			return state, err
		}
		if err := r.applyManaged(ctx, agent, config); err != nil {
			return state, fmt.Errorf("failed to apply A2A NATS config: %w", err)
		}
		if a2aNATSExporterOmitted() {
			r.recordEvent(agent, corev1.EventTypeWarning, a2aNATSExporterOmittedReason,
				"the A2A bus runs without its metrics exporter: "+a2aNATSImageEnvVar+" is set and "+a2aNATSExporterImageEnvVar+" is not; set it to the mirrored prometheus-nats-exporter image")
		}
		state.busReloadRequeue = reload.requeue
		// The version guard holds the StatefulSet when it would start an
		// older server and none runs to keep (guardA2ABusVersion).
		if guard.image != "" {
			if err := ctrl.SetControllerReference(agent, sts, r.Scheme); err != nil {
				return state, err
			}
			if err := r.applyManaged(ctx, agent, sts); err != nil {
				return state, fmt.Errorf("failed to apply A2A NATS StatefulSet: %w", err)
			}
			// A pod that never became Ready on an earlier template blocks the
			// rolling update this apply starts (replaceStuckA2ANATSPod).
			if state.busPodRequeue, err = r.replaceStuckA2ANATSPod(ctx, agent, sts, time.Now()); err != nil {
				return state, err
			}
		}
	}
	// The apply's response: the generation the provision Job's bus gate
	// requires the StatefulSet's status to have observed.
	natsGeneration := sts.Generation

	svc := buildA2ANATSService(agent)
	if err := ctrl.SetControllerReference(agent, svc, r.Scheme); err != nil {
		return state, err
	}
	if err := r.applyManaged(ctx, agent, svc); err != nil {
		return state, fmt.Errorf("failed to apply A2A NATS Service: %w", err)
	}

	if err := r.reconcileA2ANATSClusterObjects(ctx, agent); err != nil {
		return state, err
	}

	// The capability verifier. It binds the `cap` bucket at boot, and when it
	// cannot — the bucket does not exist until the provision Job below has
	// run — it waits in-process rather than exiting, so on a fresh install it
	// comes up NotReady and starts answering when the Job lands. It does not
	// crash-loop through that wait: the kubelet's restart backoff reaches five
	// minutes and does not know the dependency arrived, so the restart would
	// outlast the wait it was reacting to. a2a/cmd/verifier's bindStore
	// carries the reasoning. Applied before the Job rather than after it because
	// ordering inside one reconcile buys nothing here: the Job takes seconds
	// to schedule and complete either way.
	if err := r.reconcileA2AVerifier(ctx, agent, capSigning.list); err != nil {
		return state, err
	}

	// The A2A fences ride reconcileA2ANetworkFences so they appear and
	// disappear with the stack they fence — including the skew freeze, where a
	// frozen, running bus keeps its ingress policy and the workers on it keep
	// their egress one.
	gatewayFenced, profileFenced, dispatcherFenced, err := r.reconcileA2ANetworkFences(ctx, agent, profileNS)
	var pnErr *profileNamespaceError
	if goerrors.As(err, &pnErr) {
		*profileErr = pnErr.err
		err = nil
	}
	if err != nil {
		return state, err
	}

	// The retired A2A console (#8701): an older release's server, Service
	// and fence, removed where this PlatformAgent controls them.
	if err := r.removeRetiredA2AConsole(ctx, agent); err != nil {
		return state, err
	}
	if err := r.reconcileTeamsInbound(ctx, agent); err != nil {
		return state, err
	}
	// The MCP server, the other console client, under its flag and for the
	// same reasons: after the fences, ahead of the gateway's hold. Its
	// broker identity first, so the ServiceAccount exists before the pod
	// that names it.
	mcpIdentityOwned, err := r.reconcileA2AMCPBrokerIdentity(ctx, agent)
	if err != nil {
		return state, err
	}
	if mcpIdentityOwned {
		reason, err := r.reconcileA2AMCP(ctx, agent, state.busHeld)
		if err != nil {
			return state, err
		}
		state.mcpNotRendered = reason
	} else {
		// Not rendered over an identity that is not ours; a server rendered
		// on an earlier pass goes too, so no MCP pod runs as that account.
		// The fence stays, for the reason reconcileA2AMCP gives.
		if err := r.removeA2AMCPServer(ctx, agent); err != nil {
			return state, err
		}
		state.mcpNotRendered = a2aMCPIdentityUnownedReason
	}

	// The OKF memory curator, under A2A_CURATOR, after the fences and ahead of
	// the gateway hold.
	if err := r.reconcileA2ACurator(ctx, agent, state.busHeld); err != nil {
		return state, err
	}

	// The scope publisher: its static objects, its Job on schedule, and the
	// condition read off what the last Job wrote. Ahead of the gateway's
	// hold, as the MCP server is: a held gateway does not stop resolving
	// the scope.
	scopeOutcome, err := r.reconcileScopePublisher(ctx, agent, time.Now())
	if err != nil {
		return state, err
	}
	state.scopeCondition = scopeOutcome.condition
	state.scopeClustersCondition = scopeOutcome.clustersCondition
	state.scopeRequeue = scopeOutcome.requeue

	// The built-in AgentSchedules (platformagent_builtin_schedules.go).
	builtinCondition, builtinRequeue, err := r.reconcileBuiltinSchedules(ctx, agent)
	if err != nil {
		return state, err
	}
	state.builtinSchedulesCondition = builtinCondition
	state.builtinSchedulesRequeue = builtinRequeue
	state.fleetAuditNotGatedCondition = r.fleetAuditNotGatedCondition(ctx, agent)
	onboarding, err := r.onboardingStatus(ctx, agent)
	if err != nil {
		return state, err
	}
	state.onboarding = onboarding

	// The session-pod quota, the enforcement half of the bound whose
	// usability half is the gateway's own cap (see buildA2ASessionQuota for
	// why both exist and why the quota sits above the cap).
	quotaAgent, why, err := r.a2aQuotaAgent(ctx, agent)
	if err != nil {
		return state, err
	}
	quota := buildA2ASessionQuota(quotaAgent)
	if why != "" {
		key := client.ObjectKeyFromObject(agent)
		// An annotation or ConfigMap edit does not bump the generation, so what
		// was reported is part of the key: a second bad value, or the same one
		// from another source, warns too.
		seen := a2aChartPodsWarning{generation: agent.Generation, value: why}
		if warned, ok := r.a2aChartPodsWarned.Load(key); !ok || warned.(a2aChartPodsWarning) != seen {
			r.recordEvent(agent, corev1.EventTypeWarning, a2aChartPodsDiscardedReason, why)
			r.a2aChartPodsWarned.Store(key, seen)
		}
	} else {
		// A usable count re-arms the Warning, so a bad value that returns
		// after it warns again.
		r.a2aChartPodsWarned.Delete(client.ObjectKeyFromObject(agent))
	}
	if err := ctrl.SetControllerReference(agent, quota, r.Scheme); err != nil {
		return state, err
	}
	if err := r.applyManaged(ctx, agent, quota); err != nil {
		return state, fmt.Errorf("failed to apply A2A session ResourceQuota: %w", err)
	}

	// The profile namespace's quota. The chart creates the namespace; until
	// it exists this renders nothing. Its fence is reconcileA2ANetworkFences'.
	if err := r.reconcileProfileQuota(ctx, agent, profiles, profileFenced); err != nil {
		*profileErr = goerrors.Join(*profileErr, err)
	}
	// The broker's pod read there, so it can hold a profile worker's request
	// to the worker's own pod; the same rule as the quota's.
	if err := r.reconcileCredentialBrokerProfilePodRead(ctx, agent, profileFenced); err != nil {
		*profileErr = goerrors.Join(*profileErr, err)
	}

	// The dispatcher (platformagent_a2a_dispatcher.go), when this operator
	// has an image for it. Its pod-read Role lives in the profile namespace,
	// and a failure there follows the same rule as the quota's.
	// Past the size one identity-map shard can carry, the dispatcher's entry
	// is left out of the map, so it is torn down as though switched off, and
	// the condition says why (a2aDispatcherCeiling, gke-labs/kube-agents#5381).
	// The step itself tears the dispatcher down past the ceiling. Both take
	// the profiles every bus server has loaded (dispatchable, above), as the
	// identity map's entry does, so the three agree on the ceiling.
	state.dispatcherCeiling = dispatcherCeilingRemoved
	if a2aDispatcherEnabled() {
		ceiling, _, cerr := a2aDispatcherCeiling(agent, dispatchable, draining)
		if cerr != nil {
			return state, cerr
		}
		state.dispatcherCeiling = &ceiling
	}
	// How far the move to the six-token profile supervisor subject has got
	// (#5301, platformagent_a2a_supervisor_form.go): the relay's third
	// filter in the provision Job, and the dispatcher's switch after it.
	profileSupervisorFilter, profileSupervisorForm, profileSupervisorHeldBy, err := r.a2aProfileSupervisorFormAndHold(ctx, agent)
	if err != nil {
		return state, err
	}
	state.profileSupervisorFormLatch = profileSupervisorForm != ""
	state.profileSupervisorFormHeldBy = profileSupervisorHeldBy
	jobMode, dispatcherProfileErr, err := r.reconcileA2ADispatcherHolding(ctx, agent, dispatchable, profileFenced, dispatchHold, draining, profileSupervisorForm, dispatcherFenced)
	state.dispatcherJobMode = jobMode
	if err != nil {
		return state, err
	} else if dispatcherProfileErr != nil {
		*profileErr = goerrors.Join(*profileErr, dispatcherProfileErr)
	}

	// Jobs are immutable, so the provision Job is create-if-absent under its
	// spec-digested name; a changed render — script or pod spec — is a new
	// name and a fresh run. The superseded generation is swept below rather
	// than left to its TTL, for the reason the sweep's own comment gives.
	job := a2aProvisionJobForm(agent, profileSupervisorFilter, capAge)
	state.jobName = job.Name
	if err := ctrl.SetControllerReference(agent, job, r.Scheme); err != nil {
		return state, err
	}
	withCommonLabels(job, agent)
	existing := &batchv1.Job{}
	if err := r.a2aReader().Get(ctx, client.ObjectKeyFromObject(job), existing); err != nil {
		if !errors.IsNotFound(err) {
			return state, err
		}
		// Ordered after the callout, at creation (#1702). The callout is
		// the Job's authentication path: the provision principal has no
		// static password, so every connection it makes is decided by a
		// callout replica serving the identity map, and a Job that starts
		// first fails on "authentication error" and spends its backoff on
		// the ordering -- measured at nine attempts and nineteen minutes
		// with no streams for that whole window. The question is weaker
		// than the gateway gate's: any ready callout replica will do
		// (a2aCalloutServesAnyReplica), where the gateway wants one on the
		// current template. The gateway is minted against the map version
		// this pass rendered; the Job only needs its principal
		// authenticated, and every replica serves the current map because
		// the store watches the ConfigMap (a2a/authcallout/store.go,
		// WatchConfigMap). Holding the Job on the stricter rule would hold
		// it through every callout roll and for good on a wedged one,
		// while replicas that authenticate it are serving. Creation only:
		// a Job that exists has its status read whatever the callout is
		// doing now, because its pods are the Job controller's to retry.
		// No live re-read is needed here, unlike the gateway gate: the Get
		// above went through a2aReader, so a stale NotFound cannot
		// re-create a Job that exists. A held Job is a pass with
		// done=false, which is already the requeue.
		// A held bus is still on its previous config, which a Job of
		// this one's would provision against; it waits with the bus, as it
		// waits for a bus still rolling out.
		calloutHold, err := r.a2aProvisionJobWaitsForCallout(ctx, agent)
		if err != nil {
			return state, err
		}
		busHold, err := r.a2aProvisionJobWaitsForBus(ctx, agent, natsGeneration)
		if err != nil {
			return state, err
		}
		// The JetStream meta group (#5708): with every other hold clear, a
		// multi-server bus's provisioning waits until each server agrees on
		// one meta leader that lists the rest as current, and a server left
		// outside is restarted once (platformagent_a2a_nats_meta.go).
		metaHold := false
		// A pass that doesn't look clears the condition: on one server it
		// doesn't apply, and while another hold applies (a roll, the
		// restart itself) a server's absence isn't the meta group's, so the
		// restart's clock starts again once the bus is back.
		state.busMeta = a2aBusMetaState{checked: true}
		// Nor during a bus migration, which holds the Job itself: mid-way
		// the bus is unprovisioned with no streams, which the restart's
		// guards would read as a fresh bus, and a restart there is the
		// migration's to make, not this check's.
		migrationHold := busMigrationHoldsProvision(agent)
		if !calloutHold && !busHold && !state.busHeld && !migrationHold && a2aNATSReplicas(agent) > 1 {
			live := &appsv1.StatefulSet{}
			if err := r.a2aReader().Get(ctx, types.NamespacedName{Name: a2aNATSName(agent), Namespace: agent.Namespace}, live); err != nil {
				if !errors.IsNotFound(err) {
					return state, err
				}
			} else {
				metaHold, state.busMeta, err = r.checkA2ABusMeta(ctx, agent, live, a2aNATSReplicas(agent), time.Now())
				if err != nil {
					return state, fmt.Errorf("checking the A2A bus's JetStream meta group: %w", err)
				}
			}
		}
		// The session cap (resolveA2ASessionCap): a Job rendered before
		// the bus's TASKS width has been read once would check the stream
		// against maxSessions, and refuse an install whose cap the reading
		// would fit. It waits for the reading.
		capHold := a2aSessionCapWaiting(agent)
		if hold := calloutHold || busHold || state.busHeld || migrationHold || metaHold || capHold; hold {
			state.jobHeld = true
			logf.FromContext(ctx).Info("holding the A2A provision Job until one auth callout replica is ready, the bus is on its current config and rolled out, no bus migration is under way, its meta group is formed, and its TASKS width has been read",
				"job", job.Name, "callout", a2aCalloutName(agent), "waitingOnCallout", calloutHold, "waitingOnBus", busHold, "busHeld", state.busHeld, "waitingOnMigration", migrationHold, "waitingOnMetaGroup", metaHold, "waitingOnSessionCap", capHold)
		} else if err := r.Create(ctx, job); err != nil {
			return state, fmt.Errorf("failed to create A2A provision Job: %w", err)
		}
	} else if existing.DeletionTimestamp != nil {
		// Being deleted, as a given-up migration's re-provisioning deletes
		// it: what it did is not taken as done, and the pass after it is
		// gone creates the Job again.
		state.jobHeld = true
	} else {
		// With the Job created, the condition no longer says anything about
		// provisioning, whatever it says: the Job is created only past the
		// check (or on an unknown verdict), and a pass that created it but
		// failed later never wrote the clear.
		state.busMeta = a2aBusMetaState{checked: true}
		for _, cond := range existing.Status.Conditions {
			if cond.Status != corev1.ConditionTrue {
				continue
			}
			switch cond.Type {
			case batchv1.JobComplete:
				state.done = true
				r.reportA2AProvisionFindings(ctx, agent, existing)
			case batchv1.JobFailed:
				state.failed = true
				// This is the only place a provision refusal reaches
				// `kubectl describe`, so the first half has to be true
				// of every refusal rather than of the one that came
				// first. "The bus has no streams" and "deleting the
				// Job retries" were both true while the script could
				// only fail on the way to creating something. They are
				// not true of the closing block, which runs after
				// every stream and bucket and refuses an install that
				// is fully provisioned and one limit short: there the
				// bus is complete, and a re-run reaches the same
				// refusal.
				//
				// The remedy is the second half, and it is conditional
				// because the reason distinguishes the two causes. The
				// podFailurePolicy matches the script's exit 2 and
				// nothing else — the closing block's refusal, the one
				// a re-run cannot clear — and the Job controller
				// stamps a Job it fails that way with reason
				// PodFailurePolicy; a transient failure that spends
				// the backoffLimit instead arrives as
				// BackoffLimitExceeded. Naming the consumer remedy on
				// that one would tell an operator whose NATS is simply
				// down to lower their concurrency or delete a stream,
				// so it goes out only on the refusal it fixes; the pod
				// log still says what happened either way.
				//
				// No way out it names is a stream edit. Before 2.12,
				// max_consumers is the one limit nats-server will not
				// change on a stream that exists (an update carrying a
				// different MaxConsumers comes back "stream
				// configuration update can not change MaxConsumers");
				// a bus whose servers all run 2.12 or later takes the
				// change (the controller package's
				// TestAMaxConsumersChangeOnAnExistingStreamFollowsTheServerVersion
				// pins both, single-server and R3; on a mixed bus a
				// 2.11 replica keeps the old width), but provisioning
				// does not make it yet (#9620), and an edit by hand
				// needs bus credentials most installs don't hand out.
				// What is left is
				// lowering maxSessions until the budget fits the
				// stream — or, where the CR declares a bridge sidecar
				// with more workers than the bridge's default, its
				// worker count, which the message offers only then —
				// or deleting TASKS and letting the script
				// recreate it — the create-only guards create every
				// stream they do not find, ahead of these checks — at
				// the cost of the task history the stream is holding.
				//
				// They do not finish the same way, and the message
				// says so rather than making one claim about all of
				// them. Lowering maxSessions, or the worker count,
				// edits the CR, which re-renders
				// the provision script, which moves the digest the Job
				// name carries (a2aProvisionJobName) — a new Job, and
				// it runs by itself. Deleting TASKS changes nothing
				// the operator reads, so that half needs the Job
				// re-run, and then a restart of the two long-lived
				// clients that held a durable consumer on the stream:
				// deleting a stream deletes its consumers, and neither
				// the gateway's relay nor the Hermes bridge sidecar
				// re-creates one. Both subscribe through
				// lib.Client.SubscribeDurable, whose Consume call
				// passes no jetstream.ConsumeErrHandler, so nats.go
				// treats the deleted consumer as terminal, stops the
				// subscription and returns nothing to log — the same
				// failure the worker adapter grew a supervisor for.
				// An operator who recreates the stream and stops there
				// has a gateway still accepting delegations and
				// spawning session pods while relaying no events, a
				// bridge dispatching nothing, and a CR reading Ready.
				// The order is in the message because restarting
				// before the stream is back just fails the subscribe.
				//
				// Of the three numbers that remedy wants, only two are
				// in this process. The need is the budget, which is
				// what the script's gate compares a live stream
				// against; the recreate width is what a fresh render
				// creates, which floors at the cap TASKS shipped with,
				// so a default install needs 62 and recreates at 64.
				// The third — what the live stream actually holds — is
				// on the bus, and it is the one the maxSessions that
				// fits is derived from, so that half of the remedy
				// points at the pod log, which read it.
				state.message = fmt.Sprintf(
					"A2A provision Job %s failed (%s: %s); its pod log names what it refused. Every stream and bucket is created before the checks that can refuse an already-provisioned bus, so this does not mean the bus is empty, and deleting the Job re-runs the same script — which helps only where the cause has since gone away.",
					existing.Name, cond.Reason, cond.Message)
				if cond.Reason == batchv1.JobReasonPodFailurePolicy {
					state.message += a2aProvisionRefusalStatus(agent)
				}
			}
		}
		// Neither finished nor about to be, with failed pods: the Job is
		// retrying. The status writers carry it, and record its Warning
		// event once the write lands, so a pass that errors first doesn't
		// repeat it.
		if !state.done && !state.failed && !a2aProvisionJobFinishing(existing) && existing.Status.Failed > 0 {
			state.provisionRetrying = a2aProvisionRetryingMessage(existing.Name, existing.Namespace, existing.Status.Failed)
		}
	}

	// Superseded generations go now, not by TTL. A Job whose name the render
	// has moved past leaves on its own only if it reached a terminal
	// condition: a completed one by TTL, one whose pod ran and failed by
	// backoffLimit and then TTL. One whose pod never ran — an unpullable
	// image, an unschedulable pod, an admission refusal — has no condition
	// for the TTL to start from and would sit in Pending until agent
	// deletion, holding one slot of the namespace pod quota the
	// whole time (#1389). An unpullable image is the likely way to get there
	// once the name tracks the pod spec (#1347), and a bad script is the way
	// today. The sweep runs after the current Job is ensured above, or held
	// (see below): on an ordinary pass a reconcile leaves N+1 provision Jobs
	// for a moment, never zero. The status scan above read the current name only, so a Failed
	// on a generation deleted here never reached the phase.
	// The sweep runs whether or not the current Job was held. A superseded
	// Job with a Pending pod holds a slot of the namespace pod quota, and
	// on a quota at its edge that slot is the one the callout's surge pod
	// needs to become ready -- so a sweep that waited for the hold to lift
	// would wait on itself. A held pass therefore can leave zero provision
	// Jobs for the length of the hold; the next pass after the callout
	// serves creates the current one.
	if err := r.deleteA2AProvisionJobs(ctx, agent, job.Name); err != nil {
		return state, fmt.Errorf("failed to delete superseded A2A provision Jobs: %w", err)
	}

	// The hourly session-state compact (platformagent_a2a_kv_compact.go),
	// only on a provisioned bus: the bucket exists, and no bus migration is
	// taking the streams apart underneath. A completed provision Job says
	// nothing about the identity map: its name digests its own spec, not the
	// map, so on an upgrade the Job that completed may be the previous
	// operator's, and the first compact can run before the callouts serve a
	// map with the kv-compact principal. That run fails to authenticate,
	// once, and the next hour's goes ahead. Best effort: it returns no error.
	if a2aKVCompactWanted(agent, state.done) {
		state.kvCompactRequeue = r.reconcileA2ASessionStateCompact(ctx, agent, a2aKVCompactClock())
	}
	// The cap bucket's age raise (platformagent_a2a_cap_raise.go): drives a
	// run the bus poll opened, and removes what a closed one left. Gated as
	// the compact is. Best effort: it returns no error.
	if d := r.reconcileA2ACapRaise(ctx, agent, a2aKVCompactClock(), a2aKVCompactWanted(agent, state.done)); d > 0 && (state.kvCompactRequeue <= 0 || d < state.kvCompactRequeue) {
		state.kvCompactRequeue = d
	}

	// The creator policy's uid, once for the pass: the Role's create and
	// the gateway's copy of the uid rest on the same reading. A read that
	// fails other than absent or forbidden fails the pass, so a blip never
	// drops the uid and rolls the gateway.
	creatorPolicyUID, err := r.agentScheduleCreatorPolicyUID(ctx, agent)
	if err != nil {
		return state, err
	}
	// Identity before workload: the gateway pod must not start before the
	// ServiceAccount its pod spec names exists.
	// The home-channel record and its projection ride with them: the Role
	// above names the record, and the teardown list, which every rendered
	// pass must cover, lists both whatever chat backend the stack holds
	// (platformagent_home_channel_record.go). The projection carries this
	// pass's read of the record, so the file and the condition agree.
	for _, obj := range []client.Object{
		buildA2AGatewayServiceAccount(agent),
		withA2AGatewayScheduleCreate(agent, buildA2AGatewayRole(agent), creatorPolicyUID),
		buildA2AGatewayRoleBinding(agent),
		buildHomeChannelRecord(agent),
		buildHomeChannelProjection(agent, state.homeRecord),
		// The schedule destinations table, which no Role names
		// (platformagent_schedule_destinations.go).
		buildScheduleDestinations(agent, r.shippedBuiltinRows(agent)),
	} {
		if err := ctrl.SetControllerReference(agent, obj, r.Scheme); err != nil {
			return state, err
		}
		if err := r.applyManaged(ctx, agent, obj); err != nil {
			return state, fmt.Errorf("failed to apply A2A gateway %T: %w", obj, err)
		}
	}
	// The election's Lease, before the Deployment whose pods campaign for
	// it, beside the Role that grants them it. Only with the election on;
	// off, a Lease left from when it was on is the teardown's, and the
	// gateway ignores it.
	if a2aGatewayElectionEnabled() {
		leaseWait, err := r.ensureA2AGatewayLease(ctx, agent)
		if err != nil {
			return state, err
		}
		state.leaseRequeue = leaseWait
		state.gatewayElected = r.observeA2AGatewayElection(ctx, agent)
	}

	// The inject backend's principal map, BEFORE the Deployment that mounts
	// it: the ConfigMap volume is not optional, so a gateway pod scheduled
	// ahead of it would sit unable to start.
	if err := r.applyA2AInjectBackend(ctx, agent); err != nil {
		return state, err
	}
	if err := r.applyA2AAgentDoor(ctx, agent); err != nil {
		return state, err
	}

	// The gateway is what dispatches: it spawns the session pods, and a
	// session pod's bus credential is minted by the auth callout. So this is
	// where the deployment spec's ordering - "the operator sets
	// BusCredentialsReady only after the callout reports serving, and nothing
	// dispatches before that condition is true", as its rule sentence read
	// until the 9/17 amendment restated it as one serving replica - either
	// holds or is a sentence. Until this gate, it was a sentence: the operator
	// wrote the condition and nothing in the repository read it. This reads
	// the same Deployment the condition is written from.
	//
	// Creation only, and the distinction is the whole design. A callout that
	// goes unready under a running install must not take the gateway with it:
	// that would turn an ordering guarantee into a liveness coupling, and
	// every in-flight session hangs off the gateway Deployment's UID. So an
	// existing gateway is reconciled normally no matter what the condition
	// says, and only the FIRST creation waits.
	//
	// It used to read the published condition, so that the gate and the
	// signal an operator watches could not disagree. They now can, on
	// purpose, because they answer different questions. BusCredentialsReady
	// asks "is the callout as a whole serving map V": every replica ready and
	// on the current template, which is the right claim for the operator
	// reading it and stays as strict as it is. The gate asks "can a new
	// gateway safely connect right now", and the callout's replicas form a
	// NATS queue group (a2a/authcallout/service.go, AuthQueueGroup), so ONE
	// replica serving the current map already answers every authorization
	// request a session pod will make. Importing the all-replicas rule here
	// held a first gateway indefinitely on a callout whose second pod could
	// not schedule -- a namespace quota with no headroom, node pressure, an
	// image pull failing on one node -- on a bus that would have authenticated
	// every one of its sessions.
	//
	// What makes the disagreement safe is the direction it can take.
	// a2aCalloutCanServeANewGateway is a lower bound on the replicas that are
	// both ready and on the current template, so it never reads true while
	// the condition's False is describing a callout with no current-template
	// pod serving; when the two differ, the condition is the stricter one,
	// and a gateway let through has a serving replica to mint against. The
	// gate reads the Deployment itself rather than the condition because
	// syncBusCredentialsReady is deferred to the way out of Reconcile, so the
	// condition is one pass old both ways; the predicate is as current as the
	// informer, and once the informer's copy is known to be the one this pass
	// applied (calloutGeneration, below) its only error direction is a false
	// negative that gatewayHeld's requeue clears.
	dep := buildA2AGatewayDeployment(agent)
	withA2AGatewayTaskSigningKeys(agent, dep, taskSigningKey.Public)
	withA2AGatewayCreatorPolicyUID(agent, dep, creatorPolicyUID)
	withA2ASpanExportEnv(&dep.Spec.Template.Spec, a2aGatewayContainerName, a2aSpanExportEnv(agent, a2aGatewaySpanServiceSuffix, r.resolveA2ASpanCollector(ctx, agent)))
	if err := ctrl.SetControllerReference(agent, dep, r.Scheme); err != nil {
		return state, err
	}
	// A console login token setting the gateway can't use renders nothing
	// (a2aConsoleIdentityEnv), which fails closed; say why on the CR.
	if _, why := a2aConsoleIdentityEnv(agent); why != "" {
		r.recordEvent(agent, corev1.EventTypeWarning, reasonConsoleIdentityNotRendered, why)
	}
	// The gateway runs on every next install. With no chat backend it
	// starts on the console door alone (a2aConsoleDoorEnvVar), so there is
	// no backend question to ask here and nothing to withhold.
	//
	// The way back for an install an older operator darkened: those
	// operators applied the gateway at zero replicas (#2481) when no backend
	// was configured, and wrote the A2AGateway condition (NoChatBackend).
	// The ordinary apply below renders one replica on the same object, and
	// until that replica is ready the CR keeps the condition (as
	// WaitingForReplica) rather than clearing it over a pod that is not
	// serving yet. The ready count is the informer's, and the Ready writer
	// re-reads it before keeping the condition. A stale hit on the ready
	// count costs at most one pass, and the requeue comes back. A stale
	// miss would cost the condition for good (the writer would remove it,
	// and nothing re-arms the way back), so while the legacy condition
	// stands a miss is confirmed through a2aReader: one GET, only on the
	// passes of an upgraded install whose cache misses its gateway.
	liveGateway := &appsv1.Deployment{}
	getErr := r.Get(ctx, client.ObjectKeyFromObject(dep), liveGateway)
	if getErr != nil && !errors.IsNotFound(getErr) {
		return state, getErr
	}
	if errors.IsNotFound(getErr) && a2aGatewayConditionStands(agent) {
		getErr = r.a2aReader().Get(ctx, client.ObjectKeyFromObject(dep), liveGateway)
		if getErr != nil && !errors.IsNotFound(getErr) {
			return state, getErr
		}
	}
	gatewayExists := getErr == nil
	// More than one replica only once a gateway that runs the election on
	// this image has taken the Lease (scaleOutA2AGateway,
	// a2aGatewayScaleOutAllowed).
	elected := gatewayElectedImage(agent, state.gatewayElected)
	if !a2aGatewayScaleOutAllowed(state.gatewayElected, elected, liveGateway, gatewayExists) {
		elected = ""
	}
	scaleOutA2AGateway(dep, agent, elected)
	if elected == "" && a2aGatewayElectionEnabled() && a2aGatewayReplicas(agent) > 1 {
		// Nothing wakes the pass that sees the election: Lease updates are
		// filtered out and pods aren't watched.
		state.leaseRequeue = minPositive(state.leaseRequeue, a2aGatewayElectionRecheck)
	}
	if gatewayExists && liveGateway.Status.ReadyReplicas < 1 && a2aGatewayConditionStands(agent) {
		state.gatewayWaking = true
	}
	if hold, err := r.a2aGatewayWaitsForCallout(ctx, agent, dep, calloutGeneration); err != nil {
		return state, err
	} else if hold {
		state.gatewayHeld = true
		logf.FromContext(ctx).Info("holding the A2A gateway until one auth callout replica serves on the current spec",
			"deployment", dep.Name, "callout", a2aCalloutName(agent))
		// The flag-off removal below is ordered after the gateway apply so
		// the fence outlives the listener. Held, there is no gateway pod
		// at all (the hold is creation-only), so nothing is listening and
		// the removal is safe to run now; skipping it would leave a flag
		// that went off during the hold with the door's objects rendered
		// until the callout serves. The gateway's own fence goes too: it
		// fences a pod the API server no longer holds (see
		// removeA2AGatewayFence for the reap window that leaves).
		if err := r.removeA2AGatewayFence(ctx, agent); err != nil {
			return state, err
		}
		if err := r.removeA2AInjectBackend(ctx, agent); err != nil {
			return state, err
		}
		if err := r.removeA2AAgentDoor(ctx, agent); err != nil {
			return state, err
		}
		return state, nil
	}
	// The gateway's own fence, ahead of the Deployment so the metrics
	// listener never binds on a pod no policy selects. Every next gateway
	// gets it, door or no door (#2473, 2026-10-06); see
	// buildA2AGatewayNetworkPolicy for why.
	//
	// Applied here only when the fences pass above did not apply it. That
	// pass writes it whenever its cached read finds the Deployment, which it
	// must, for the refusal path that never reaches this section; writing it
	// again here would be a second identical SSA request on every pass of a
	// running install. Keyed on what the fences pass reports, not on a
	// second read of the Deployment, so the two reads cannot disagree into a
	// pass that applies the Deployment and no fence: either that pass wrote
	// it or this one does, and both run before the Deployment apply below.
	if !gatewayFenced {
		fence := a2aGatewayFencePolicyWithOperatorPeer(agent, r.OperatorNamespace)
		if err := ctrl.SetControllerReference(agent, fence, r.Scheme); err != nil {
			return state, err
		}
		if err := r.applyManaged(ctx, agent, fence); err != nil {
			return state, fmt.Errorf("failed to apply A2A NetworkPolicy %s: %w", fence.Name, err)
		}
		if err := r.applyA2AGatewayEgress(ctx, agent, r.a2aSessionDNSClusterIPs(ctx, agent)); err != nil {
			return state, err
		}
	}
	// The secret-env digest, on the same terms as the agent gateway and the
	// broker (platformagent_secret_hash.go). On a Slack-armed install this pod,
	// not the broker, reads the Slack pair, so without it a rotated token would
	// reach no pod at all; the stamp covers every Secret ref the render carries
	// (the bus password, the salt, the Discord or Slack tokens, a door's token)
	// rather than special-casing Slack. After the callout gate's return, so a
	// held gateway pays no Secret read; once one exists this is one Get per
	// referenced Secret per pass, the cost the other two stamped pods already
	// carry.
	// A switch to Recreate that also changes the replica count goes in two
	// writes, the count first (a2aGatewayRecreateStepFor, #9399). Both
	// steps return before the Deployment apply and everything after it; the
	// next pass runs them.
	switch a2aGatewayRecreateStepFor(liveGateway, gatewayExists, dep) {
	case a2aGatewayScaleFirst:
		replicas := ptr.Deref(dep.Spec.Replicas, 1)
		// A merge patch of spec.replicas alone: an apply that omitted the
		// strategy and template would drop the operator's ownership of them.
		// The next full apply forces ownership of the count back.
		scale := client.RawPatch(types.MergePatchType, fmt.Appendf(nil, `{"spec":{"replicas":%d}}`, replicas))
		if err := r.Patch(ctx, liveGateway, scale, client.FieldOwner(fieldOwner)); err != nil {
			return state, fmt.Errorf("failed to scale the A2A gateway Deployment before switching it to Recreate: %w", err)
		}
		logf.FromContext(ctx).Info("scaled the A2A gateway Deployment ahead of its switch to Recreate; the switch waits for the Deployment controller to observe it",
			"deployment", dep.Name, "replicas", replicas)
		state.leaseRequeue = minPositive(state.leaseRequeue, a2aGatewayScaleSettleRecheck)
		return state, nil
	case a2aGatewayWaitForScale:
		r.noteA2AGatewayScaleHold(ctx, agent, liveGateway, time.Now())
		state.leaseRequeue = minPositive(state.leaseRequeue, a2aGatewayScaleSettleRecheck)
		return state, nil
	}
	r.gatewayScaleHeld.Delete(client.ObjectKeyFromObject(agent))
	if err := r.stampSecretEnvHash(ctx, agent, dep, &dep.Spec.Template); err != nil {
		return state, err
	}
	if err := r.applyA2AGatewayDeployment(ctx, agent, dep); err != nil {
		return state, fmt.Errorf("failed to apply A2A gateway Deployment: %w", err)
	}
	// Its budget, after the Deployment it selects, so a drain takes one
	// replica at a time; only while more than one is rendered and Ready. At
	// one replica a budget protects nothing, and one applied while the
	// standby hasn't come up (or can't: no room, a failed pull) would pin
	// the one pod that runs. The ready count is the one read above, so the
	// budget lands a pass after the standby is Ready.
	scaledOut := ptr.Deref(dep.Spec.Replicas, 1) > 1 && gatewayExists && liveGateway.Status.ReadyReplicas > 1
	if err := r.reconcileA2AGatewayPDB(ctx, agent, scaledOut); err != nil {
		return state, err
	}

	// And the removal AFTER it, the other half of the same ordering
	// argument. The re-render above is what stops the gateway listening on
	// the door. Before #2473 this order was what kept the previous pod
	// fenced, and only through the apply, not the rollout. Now the gateway's
	// own fence (buildA2AGatewayFencePolicy) selects the same pod and is
	// written ahead of the Deployment on every pass that reaches here, by
	// the fences pass or by the render above, and it admits nobody to a
	// door's port; so dropping a door's fence never leaves the previous pod
	// unselected. The order stays because a door's fence is still that
	// door's own object, and costs nothing.
	if err := r.removeA2AInjectBackend(ctx, agent); err != nil {
		return state, err
	}
	if err := r.removeA2AAgentDoor(ctx, agent); err != nil {
		return state, err
	}

	return state, nil
}

// removeA2AGatewayFence takes the gateway's own fence, and its egress policy
// (#6553), away on a pass that holds the gateway for the callout. That happens only while the Deployment
// is absent (on a live NotFound), so the order the doors' removal needs
// (after the apply) does not arise. Absent is not the same as no pod
// listening: a Deployment deleted by hand leaves its ReplicaSet and pod to
// the garbage collector, and the pod then runs out its termination grace, so
// for those seconds the old pod can serve its counters on 9096 with nothing
// selecting it. Counters only, and
// the same async-reap gap a2aBusTeardown's session-fence comment names;
// closing it would mean holding the removal until no gateway pod remains.
// One cached read: NetworkPolicy is an Owns() kind. A policy under the name
// that this PlatformAgent does not own is skipped, as the doors' removals
// skip theirs (removeA2AInjectBackend): this runs on every held pass, and
// the render that follows the hold applies the fence over it.
func (r *PlatformAgentReconciler) removeA2AGatewayFence(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	for _, name := range []string{a2aGatewayNetpolName(agent), a2aGatewayEgressName(agent)} {
		np := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace}}
		if err := r.deleteA2AObjectIfOwned(ctx, agent, np, r.Client, nil); err != nil {
			return fmt.Errorf("failed to remove the A2A gateway's NetworkPolicy %s: %w", name, err)
		}
	}
	return nil
}

// applyA2AInjectBackend renders the inject backend's own objects, and does
// nothing at all when the flag is not set -- removal is removeA2AInjectBackend
// below, which the caller runs at a different point in the reconcile.
//
// The fence is not here: reconcileA2ANetworkFences applies it, earlier in this
// reconcile and also on the refusal path, for the reason that function exists.
func (r *PlatformAgentReconciler) applyA2AInjectBackend(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	if !a2aInjectBackendEnabled() {
		return nil
	}
	// The token first, and ensured rather than applied: the gateway refuses
	// to arm the door without it, and the env reference is not optional, so
	// a pod scheduled ahead of this Secret would not start. Ensured because
	// re-rolling it on every reconcile would 401 a caller mid-run.
	if err := r.ensureA2AInjectTokenSecret(ctx, agent); err != nil {
		return fmt.Errorf("failed to ensure the A2A inject door's token Secret: %w", err)
	}
	for _, obj := range []client.Object{
		buildA2AInjectPrincipalMap(agent),
		buildA2AInjectService(agent),
	} {
		if err := ctrl.SetControllerReference(agent, obj, r.Scheme); err != nil {
			return err
		}
		if err := r.applyManaged(ctx, agent, obj); err != nil {
			return fmt.Errorf("failed to apply the A2A inject backend's %T: %w", obj, err)
		}
	}
	return nil
}

// removeA2AInjectBackend takes the inject backend away when the flag is not
// set, and is a no-op when it is.
//
// Easy to leave out and expensive to leave out. Unsetting the operator's flag
// re-renders the gateway without the listener, so the Service would go on
// pointing at a closed port -- harmless -- but the ConfigMap would go on
// naming a principal nothing checks, the fence would go on fencing a door
// that is gone, and the Secret would leave a live bearer
// token for a door that is gone. The first three are residue on an install
// that is supposed to look like it never had an eval door; the last is more
// than residue.
//
// Called AFTER the gateway Deployment is applied -- see the call site for
// why the order stays now that the gateway's own fence covers the pod. Four reads on each reconcile of a
// next install is the standing cost. Three are cached: Service, ConfigMap
// and NetworkPolicy are Owns() kinds (see SetupWithManager), so their
// informers exist. The Secret is NOT read through the cache, and this is
// load-bearing rather than tidy: the manager does not watch Secrets, and a
// cached Get of an unwatched kind starts a cluster-wide Secret informer that
// holds every Secret in the cluster in operator memory and blocks in
// WaitForCacheSync wherever list/watch on secrets is trimmed -- with one
// reconcile worker that stops every PlatformAgent in the cluster (the same
// trap documented on the gateway's own credential reads below). So the Secret
// goes through
// a2aReader, the same uncached client the other A2A Secrets use, and the
// entry list carries the reader beside each object so the choice is made
// once, next to the object it is made for.
//
// This runs on every reconcile while the flag is off, so an object
// under the door's name, in any of its four kinds, that this PlatformAgent
// does not own (a copy made by hand, or the previous CR's while the garbage
// collector runs after a delete and re-create) is skipped and logged, not
// refused: refusing stopped the rest of the reconcile and the status write
// behind it until a person deleted it (#3871). The flag's own path still
// refuses to adopt one (ensureA2AInjectTokenSecret).
func (r *PlatformAgentReconciler) removeA2AInjectBackend(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	if a2aInjectBackendEnabled() {
		return nil
	}
	for _, entry := range r.a2aInjectObjects(agent) {
		if err := r.deleteA2AObjectIfOwned(ctx, agent, entry.obj, entry.reader, nil); err != nil {
			return fmt.Errorf("failed to remove the A2A inject backend's %T: %w", entry.obj, err)
		}
	}
	return nil
}

// a2aInjectObjects names the four objects the inject door renders, each with
// the client that may read it, for the flag-off path above. The teardown
// list names the same four with the same readers; the two are kept beside
// each other by the removal test rather than by sharing a literal, because
// the teardown's order is load-bearing across the whole A2A stack and this
// list's is only within the door. The Secret is last, so a partial failure
// leaves the token behind rather than leaving a door open with no token for
// its callers; and it is the one read through a2aReader, for the reason the
// caller's comment gives.
func (r *PlatformAgentReconciler) a2aInjectObjects(agent *agentv1alpha1.PlatformAgent) []a2aTeardownEntry {
	name := a2aInjectName(agent)
	meta := metav1.ObjectMeta{Name: name, Namespace: agent.Namespace}
	return []a2aTeardownEntry{
		{&corev1.Service{ObjectMeta: meta}, r.Client},
		{&corev1.ConfigMap{ObjectMeta: meta}, r.Client},
		{&networkingv1.NetworkPolicy{ObjectMeta: meta}, r.Client},
		{&corev1.Secret{ObjectMeta: meta}, r.a2aReader()},
	}
}

// applyA2AAgentDoor renders the A2A door's own objects under its flag, in the
// inject door's order and for its reasons: the token ensured first, then the
// map and the Service. The fence is reconcileA2ANetworkFences's.
func (r *PlatformAgentReconciler) applyA2AAgentDoor(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	if !a2aAgentDoorEnabled() {
		return nil
	}
	if err := r.ensureA2ADoorTokenSecret(ctx, agent); err != nil {
		return fmt.Errorf("failed to ensure the A2A door's token Secret: %w", err)
	}
	for _, obj := range []client.Object{
		buildA2ADoorPrincipalMap(agent),
		buildA2ADoorService(agent),
	} {
		if err := ctrl.SetControllerReference(agent, obj, r.Scheme); err != nil {
			return err
		}
		if err := r.applyManaged(ctx, agent, obj); err != nil {
			return fmt.Errorf("failed to apply the A2A door's %T: %w", obj, err)
		}
	}
	return nil
}

// removeA2AAgentDoor takes the A2A door away when its flag is not set. See
// removeA2AInjectBackend for why the removal exists, why the Secret is read
// uncached, and why an unowned object is skipped (the flag's own refusal is
// ensureA2ADoorTokenSecret's).
func (r *PlatformAgentReconciler) removeA2AAgentDoor(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	if a2aAgentDoorEnabled() {
		return nil
	}
	for _, entry := range r.a2aDoorObjects(agent) {
		if err := r.deleteA2AObjectIfOwned(ctx, agent, entry.obj, entry.reader, nil); err != nil {
			return fmt.Errorf("failed to remove the A2A door's %T: %w", entry.obj, err)
		}
	}
	return nil
}

// a2aDoorObjects names the A2A door's four objects, in the inject door's
// order: the Secret last and through a2aReader.
func (r *PlatformAgentReconciler) a2aDoorObjects(agent *agentv1alpha1.PlatformAgent) []a2aTeardownEntry {
	name := a2aDoorName(agent)
	meta := metav1.ObjectMeta{Name: name, Namespace: agent.Namespace}
	return []a2aTeardownEntry{
		{&corev1.Service{ObjectMeta: meta}, r.Client},
		{&corev1.ConfigMap{ObjectMeta: meta}, r.Client},
		{&networkingv1.NetworkPolicy{ObjectMeta: meta}, r.Client},
		{&corev1.Secret{ObjectMeta: meta}, r.a2aReader()},
	}
}

// a2aCalloutCanServeANewGateway reports whether at least one replica of the
// auth callout Deployment is both ready and on the current pod template, which
// is what a gateway created now needs: one such replica answers every
// authorization request through the queue group, against the map this render
// produced.
//
// Deployment status does not count that intersection directly. ReadyReplicas
// and UpdatedReplicas are independent, so "ReadyReplicas >= 1" cannot tell one
// ready replica on the current template from two ready replicas on the previous
// one -- and under MaxUnavailable 0 a roll wedged on a pod too old to parse the
// rendered identity map sits at exactly Ready=2, Updated=1, Replicas=3, which
// is the failure the map's schema annotation exists to catch. What status does
// give is an inclusion-exclusion bound: every counted pod is in the ready set,
// the updated set, or neither, so ready + updated - total is a lower bound on
// |ready AND updated|. Testing that against one can never read true when no
// current-template pod is serving. It admits the second replica Pending
// (1 + 2 - 2 = 1) and rejects the wedged roll (2 + 1 - 3 = 0).
//
// The arithmetic holds for the object it is given; appliedGeneration says
// whether that object is the right one. The caller reads dep from the informer
// after applying the callout in the same pass, and the informer learns of the
// apply by watch event, so the copy can still be the object BEFORE the write.
// On a pass that changed the callout's pod template -- a bump of
// a2aIdentityMapSchema, a new callout image, an operator upgrade -- that copy
// carries the previous Generation with ObservedGeneration equal to it and every
// replica ready and updated on the template the apply just replaced, so the
// counts read serving and the ObservedGeneration guard cannot tell: both
// numbers come from the same stale object. Requiring dep.Generation to have
// reached the Generation the apply's response reported closes that, and a
// caller with no apply in hand passes 0.
//
// The error directions are then both false negatives, each costing the held
// pass and the requeue that gatewayHeld already pays: a terminated pod still
// counted in Status.Replicas -- a reap window, where one ready updated replica
// beside a dying one reads 1 + 1 - 2 = 0 -- and an informer that has not yet
// delivered this pass's apply, which the watch event for that apply clears.
// ObservedGeneration is required for the reason setBusCredentialsReady gives:
// until the Deployment controller has seen the current spec, every count
// describes the spec before it.
func a2aCalloutCanServeANewGateway(dep *appsv1.Deployment, appliedGeneration int64) bool {
	if dep.Generation < appliedGeneration {
		return false
	}
	if dep.Status.ObservedGeneration < dep.Generation {
		return false
	}
	return dep.Status.ReadyReplicas+dep.Status.UpdatedReplicas-dep.Status.Replicas >= 1
}

// a2aCalloutServesAnyReplica is the provision Job's question of the callout:
// is any replica ready, on whatever template. Weaker than
// a2aCalloutCanServeANewGateway on purpose (see the Job's create site), and
// one is enough for the same reason: the replicas form a queue group. The
// only false direction is an informer copy that still counts a replica the
// kubelet has since taken down, which costs the Job one attempt against a
// callout that is briefly gone -- the state every Job was created into before
// the gate existed.
func a2aCalloutServesAnyReplica(dep *appsv1.Deployment) bool {
	return dep.Status.ReadyReplicas >= 1
}

// a2aProvisionJobWaitsForCallout reports whether the provision Job's creation
// must wait this pass: no callout Deployment in the informer yet, or one with
// no ready replica. The caller has already established, through a2aReader,
// that no Job exists under the current name.
func (r *PlatformAgentReconciler) a2aProvisionJobWaitsForCallout(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	callout := &appsv1.Deployment{}
	err := r.Get(ctx, types.NamespacedName{Name: a2aCalloutName(agent), Namespace: agent.Namespace}, callout)
	if client.IgnoreNotFound(err) != nil {
		return false, err
	}
	if err != nil {
		return true, nil
	}
	return !a2aCalloutServesAnyReplica(callout), nil
}

// a2aProvisionJobWaitsForBus reports whether the provision Job's creation must
// wait for the NATS StatefulSet to finish rolling out: every replica on the
// current revision and Ready, on a status that has observed the generation
// this pass applied (natsGeneration).
//
// Provisioning creates the streams and buckets on the bus as it is when the
// Job runs, and converting the bus between one server and a cluster deletes
// every stream when the last server restarts into the new shape
// (spec-nats-deployment.md). A conversion changes STREAM_REPLICAS and so the
// Job's digested name, which would start the new Job at once, against a bus
// still half in the old shape: it would find the old streams, create nothing,
// complete, and leave the bus with no streams once the roll finished, until
// the Job's TTL. Waiting for the roll is what makes the Job run on the bus it
// provisions. Creation only, like the callout gate: a Job that exists is the
// Job controller's to retry.
func (r *PlatformAgentReconciler) a2aProvisionJobWaitsForBus(ctx context.Context, agent *agentv1alpha1.PlatformAgent, natsGeneration int64) (bool, error) {
	sts := &appsv1.StatefulSet{}
	if err := r.Get(ctx, types.NamespacedName{Name: a2aNATSName(agent), Namespace: agent.Namespace}, sts); err != nil {
		if errors.IsNotFound(err) {
			return true, nil
		}
		return false, err
	}
	return !a2aNATSRolledOut(sts, natsGeneration), nil
}

// a2aNATSServingReplicas is the NATS StatefulSet's ready count as the status
// writer counts it toward Ready: its Ready replicas once a quorum of them is
// Ready, and 0 below that. A JetStream cluster serves with a majority of its
// servers and not with fewer, so one of three Ready (the others Pending or
// crash-looping) is a bus that cannot elect a leader, and must not read as
// ready because one pod is. Two of three, as during a rolling update, serves.
func a2aNATSServingReplicas(sts *appsv1.StatefulSet) int32 {
	want := int32(1)
	if sts.Spec.Replicas != nil {
		want = *sts.Spec.Replicas
	}
	if sts.Status.ReadyReplicas < want/2+1 {
		return 0
	}
	return sts.Status.ReadyReplicas
}

// a2aNATSShortNote is a sentence for the Ready message when the bus serves on
// fewer servers than it is configured for, naming each server that is not
// Ready and why; "" when every server is Ready or the StatefulSet cannot be
// read. The StatefulSet comes from the informer; the pods are listed only when
// a server is short.
func (r *PlatformAgentReconciler) a2aNATSShortNote(ctx context.Context, agent *agentv1alpha1.PlatformAgent) string {
	want, ready, isShort := r.a2aNATSShort(ctx, agent)
	if !isShort {
		return ""
	}
	note := fmt.Sprintf("The A2A bus is serving on %d of %d NATS servers", ready, want)
	pods := &corev1.PodList{}
	if err := r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels{"app": a2aNATSName(agent)}); err != nil {
		return note
	}
	var short []string
	for i := range pods.Items {
		// A pod on its way out is the one being replaced; its successor
		// carries the reason.
		if pods.Items[i].DeletionTimestamp != nil {
			continue
		}
		if why := a2aNATSPodNotReadyReason(&pods.Items[i]); why != "" {
			short = append(short, pods.Items[i].Name+": "+why)
		}
	}
	slices.Sort(short)
	if len(short) > 0 {
		note += " (" + strings.Join(short, "; ") + ")"
	}
	return note
}

// a2aNATSPodNotReadyReason is why a NATS pod is not Ready, "" when it is: the
// scheduler's message for a pod it cannot place, else a container's waiting
// reason, else "not Ready".
func a2aNATSPodNotReadyReason(pod *corev1.Pod) string {
	for _, c := range pod.Status.Conditions {
		if c.Type == corev1.PodReady && c.Status == corev1.ConditionTrue {
			return ""
		}
	}
	for _, c := range pod.Status.Conditions {
		if c.Type == corev1.PodScheduled && c.Status == corev1.ConditionFalse && c.Message != "" {
			return strings.TrimSuffix(strings.TrimSpace(c.Message), ".")
		}
	}
	for _, cs := range pod.Status.ContainerStatuses {
		if cs.State.Waiting != nil && cs.State.Waiting.Reason != "" {
			return cs.State.Waiting.Reason
		}
	}
	return "not Ready"
}

// a2aNATSRolledOut reads a StatefulSet's status as rolled out at generation.
func a2aNATSRolledOut(sts *appsv1.StatefulSet, generation int64) bool {
	want := int32(1)
	if sts.Spec.Replicas != nil {
		want = *sts.Spec.Replicas
	}
	st := sts.Status
	return st.ObservedGeneration >= generation &&
		st.Replicas == want && st.ReadyReplicas == want && st.UpdatedReplicas == want &&
		(st.UpdateRevision == "" || st.CurrentRevision == st.UpdateRevision)
}

// a2aCalloutSpecObserved reports whether the copy is at least the Generation
// this pass applied and the Deployment controller has observed it, so its
// newest ReplicaSet is the current spec's. Readiness never starts a hold on
// the bus: a current replica that is not ready places nobody, and a hold
// on it would have no bound (a pod that turns NotReady in place after a
// rollout never trips the progress deadline, and a callout cannot be ready
// while the bus it connects to is down). What places a connection by the
// previous map is a pod of an older ReplicaSet, which a2aCalloutHasOlderPods
// counts.
func a2aCalloutSpecObserved(dep *appsv1.Deployment, appliedGeneration int64) bool {
	return dep.Generation >= appliedGeneration && dep.Status.ObservedGeneration >= dep.Generation
}

// a2aCalloutHasOlderPods reports whether any pod of the callout, terminating
// ones included, is not on the Deployment's current ReplicaSet. A terminating
// pod keeps its subscription until it exits, so it can still answer an
// authorization request from the previous identity map. Read live through
// a2aReader: neither kind is cached, and the question is only asked on a pass
// that would move the bus to a new config.
func (r *PlatformAgentReconciler) a2aCalloutHasOlderPods(ctx context.Context, dep *appsv1.Deployment) (bool, error) {
	selector, err := metav1.LabelSelectorAsSelector(dep.Spec.Selector)
	if err != nil {
		return false, err
	}
	inNamespace := []client.ListOption{client.InNamespace(dep.Namespace), client.MatchingLabelsSelector{Selector: selector}}
	sets := &appsv1.ReplicaSetList{}
	if err := r.a2aReader().List(ctx, sets, inNamespace...); err != nil {
		return false, err
	}
	// The current ReplicaSet is the newest one: a2aCalloutSpecObserved
	// has already required the Deployment controller to have observed the
	// current spec, and it stamps each new ReplicaSet with the next revision.
	var current *appsv1.ReplicaSet
	owned := map[types.UID]bool{}
	newest := int64(0)
	for i := range sets.Items {
		rs := &sets.Items[i]
		if !metav1.IsControlledBy(rs, dep) {
			continue
		}
		owned[rs.UID] = true
		revision, err := strconv.ParseInt(rs.Annotations[a2aDeploymentRevisionAnnotation], 10, 64)
		if err == nil && revision > newest {
			current, newest = rs, revision
		}
	}
	if current == nil {
		return true, nil
	}
	pods := &corev1.PodList{}
	if err := r.a2aReader().List(ctx, pods, inNamespace...); err != nil {
		return false, err
	}
	now := a2aBusGateNow()
	for i := range pods.Items {
		pod := &pods.Items[i]
		// Only the callout's own pods count: one an older ReplicaSet of
		// this Deployment controls. A pod that merely carries the labels
		// cannot hold the bus.
		ref := metav1.GetControllerOf(pod)
		if ref == nil || !owned[ref.UID] || ref.UID == current.UID {
			continue
		}
		// A finished pod answers nothing. A terminating one answers until
		// the kubelet kills it, which is its deletion timestamp; past that
		// (with a little slack for the kill) it is not counted, so a pod
		// stuck on a finalizer cannot hold the bus.
		if pod.Status.Phase == corev1.PodSucceeded || pod.Status.Phase == corev1.PodFailed {
			continue
		}
		if pod.DeletionTimestamp != nil && now.After(pod.DeletionTimestamp.Add(a2aTerminatingCalloutSlack)) {
			continue
		}
		return true, nil
	}
	return false, nil
}

// a2aTerminatingCalloutSlack is how long past its deletion timestamp a
// terminating callout pod is still taken to be answering.
const a2aTerminatingCalloutSlack = 10 * time.Second

// a2aBusGateNow is the clock a2aCalloutHasOlderPods and a2aBusWaitsForCallout
// read; tests set it.
var a2aBusGateNow = time.Now

// a2aCalloutRolloutStalled reports whether the Deployment controller has given
// up on the callout's current rollout (Progressing False,
// ProgressDeadlineExceeded). The bus does not wait on a rollout that has
// stopped: its config can carry a credential repair or a key change, and those
// should not wait on a callout that will not finish. The condition counts only
// once the controller has observed the spec this pass applied, so a stall left
// from an earlier rollout does not release the wait on this one.
func a2aCalloutRolloutStalled(dep *appsv1.Deployment, appliedGeneration int64) bool {
	if dep.Generation < appliedGeneration || dep.Status.ObservedGeneration < dep.Generation {
		return false
	}
	for _, c := range dep.Status.Conditions {
		if c.Type == appsv1.DeploymentProgressing && c.Status == corev1.ConditionFalse && c.Reason == a2aProgressDeadlineExceeded {
			return true
		}
	}
	return false
}

// a2aProgressDeadlineExceeded is the Deployment controller's reason on a
// rollout that passed its progressDeadlineSeconds.
const a2aProgressDeadlineExceeded = "ProgressDeadlineExceeded"

const (
	// a2aCalloutStalledConditionType is present, True, while the callout's
	// rollout is past its progress deadline, and absent otherwise.
	a2aCalloutStalledConditionType = "A2ACalloutRolloutStalled"
	a2aCalloutStalledReason        = "ProgressDeadlineExceeded"
)

func a2aCalloutStalledMessage(callout string) string {
	return fmt.Sprintf("the auth callout Deployment %s passed its progress deadline; the bus does not wait for it, so a bus config change applies before every callout replica is on the current identity map", callout)
}

func a2aCalloutStalledEventMessage(callout string) string {
	return fmt.Sprintf("the bus moved to its new config without waiting for the auth callout Deployment %s, whose rollout passed its progress deadline; connections may be placed by the previous identity map until it finishes", callout)
}

// a2aCalloutStalledConditionCurrent and setA2ACalloutStalledCondition carry
// a2aCalloutStalledConditionType on the same pattern as the MCP server's:
// present while a2aProvisionState.calloutStalled names the Deployment, and
// written by both status writers.
func a2aCalloutStalledConditionCurrent(agent *agentv1alpha1.PlatformAgent, callout string) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, a2aCalloutStalledConditionType)
	if callout == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == a2aCalloutStalledReason && existing.Message == a2aCalloutStalledMessage(callout)
}

func setA2ACalloutStalledCondition(agent *agentv1alpha1.PlatformAgent, callout string, now metav1.Time) {
	if callout == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, a2aCalloutStalledConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               a2aCalloutStalledConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             a2aCalloutStalledReason,
		Message:            a2aCalloutStalledMessage(callout),
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

const (
	// a2aProvisionRetryingConditionType is present, True, while the current
	// provision Job has failed pods and is still retrying, and absent
	// otherwise. Informational: it changes neither BusProvisioned, Ready nor
	// the phase, so a retry that clears by itself (NATS briefly unreachable)
	// does not flip a Ready install or fail `helm upgrade --wait`, which
	// waits on this CR's status.
	a2aProvisionRetryingConditionType = "A2AProvisionRetrying"
	a2aProvisionRetryingReason        = "ProvisionJobPodsFailing"
)

// a2aProvisionJobFinishing reports the Job controller's interim verdicts
// (FailureTarget, SuccessCriteriaMet), set while its pods terminate and
// before Failed or Complete: such a Job is no longer retrying.
func a2aProvisionJobFinishing(job *batchv1.Job) bool {
	for _, cond := range job.Status.Conditions {
		if cond.Status == corev1.ConditionTrue && (cond.Type == batchv1.JobFailureTarget || cond.Type == batchv1.JobSuccessCriteriaMet) {
			return true
		}
	}
	return false
}

func a2aProvisionRetryingMessage(job, namespace string, failed int32) string {
	return fmt.Sprintf("A2A provision Job %s has %d failed pod(s) and is retrying; `kubectl logs -n %s job/%s` shows why. If it stops retrying it is reported as A2AProvisionFailed",
		job, failed, namespace, job)
}

// a2aProvisionRetryingConditionCurrent and setA2AProvisionRetryingCondition
// carry a2aProvisionRetryingConditionType on the A2ACalloutRolloutStalled
// pattern: present while a2aProvisionState.provisionRetrying holds a
// message, and written by both status writers.
func a2aProvisionRetryingConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, a2aProvisionRetryingConditionType)
	if msg == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == a2aProvisionRetryingReason && existing.Message == msg
}

// setA2AProvisionRetryingCondition reports whether it set a message the CR
// did not already carry: the failed-pod count rose, or a Job began retrying.
// The caller records the Warning event after its status write succeeds.
func setA2AProvisionRetryingCondition(agent *agentv1alpha1.PlatformAgent, msg string, now metav1.Time) bool {
	if msg == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, a2aProvisionRetryingConditionType)
		return false
	}
	if a2aProvisionRetryingConditionCurrent(agent, msg) {
		return false
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               a2aProvisionRetryingConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             a2aProvisionRetryingReason,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
	return true
}

// a2aBusHoldSkippedReason is the Warning event's reason when the bus moves to
// a new config without waiting for the auth callout, because the bus pod has
// not been Ready for a2aNATSStuckPodGrace and no callout replica is Ready.
const a2aBusHoldSkippedReason = "A2ABusHoldSkipped"

func a2aBusHoldSkippedEventMessage(bus, callout string, down time.Duration) string {
	return fmt.Sprintf("the bus moved to its new config without waiting for the auth callout Deployment %s, because the bus pod %s%s has not been Ready for %s; connections may be placed by the previous identity map until the callout's rollout finishes",
		callout, bus, a2aNATSPodOrdinalSuffix, down.Truncate(time.Second))
}

// a2aDeploymentRevisionAnnotation is the Deployment controller's revision
// stamp on each ReplicaSet it creates.
const a2aDeploymentRevisionAnnotation = "deployment.kubernetes.io/revision"

// a2aBusWaitsForCallout reports whether the bus must stay on its current
// config this pass. Only a running bus whose config would change waits: a
// fresh install has no bus to hold, and one whose config is unchanged has
// nothing to apply that matters here. It waits until the Deployment
// controller has observed the callout's current spec and no pod of an older
// ReplicaSet can still answer. While it waits,
// a principal that reconnects is placed by the current identity map, which
// may name an account the running config does not have yet; that refusal
// lasts until the bus moves, and is the direction this gate prefers to a
// connection placed by the previous map that would stay there until it next
// reconnects. A rollout the Deployment controller has given up on
// (a2aCalloutRolloutStalled) does not hold it, so the wait is bounded by the
// callout's progress deadline.
//
// A bus whose pod has not been Ready for a2aNATSStuckPodGrace, while no
// callout replica is Ready, does not wait either. A callout replica is Ready
// only while attached to the bus and holding a map, so with none Ready the
// bus admits no new connection and the rollout cannot finish: the hold would
// last the whole progress deadline. A Ready callout replica keeps the hold,
// as a bus pod can fail its probe and still serve. The same holds for a
// callout spec not yet observed. The cost is the window the stall release also opens: once the bus is back on
// the new config, a callout pod of an older spec can answer a reconnect, and
// place it by the identity map that pod holds, until the callout's rollout
// finishes. A callout pod watches the current map, so that is the previous
// map only on a pod that refused the current one.
func (r *PlatformAgentReconciler) a2aBusWaitsForCallout(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, calloutGeneration int64) (bool, error) {
	live := &appsv1.StatefulSet{}
	err := r.Get(ctx, client.ObjectKeyFromObject(sts), live)
	if errors.IsNotFound(err) {
		// Confirmed live, as the gateway gate does: a stale NotFound would
		// apply the new config under a callout still rolling.
		err = r.a2aReader().Get(ctx, client.ObjectKeyFromObject(sts), live)
		if errors.IsNotFound(err) {
			return false, nil
		}
	}
	if err != nil {
		return false, err
	}
	if live.Spec.Template.Annotations[a2aConfigHashAnnotation] == sts.Spec.Template.Annotations[a2aConfigHashAnnotation] {
		return false, nil
	}
	callout := &appsv1.Deployment{}
	if err := r.Get(ctx, types.NamespacedName{Name: a2aCalloutName(agent), Namespace: agent.Namespace}, callout); err != nil {
		if errors.IsNotFound(err) {
			return true, nil
		}
		return false, err
	}
	if a2aCalloutRolloutStalled(callout, calloutGeneration) {
		logf.FromContext(ctx).Info("not holding the A2A bus for the auth callout: its rollout passed its progress deadline",
			"callout", callout.Name)
		r.recordEvent(agent, corev1.EventTypeWarning, a2aCalloutStalledReason, a2aCalloutStalledEventMessage(callout.Name))
		return false, nil
	}
	if a2aCalloutSpecObserved(callout, calloutGeneration) {
		if older, err := r.a2aCalloutHasOlderPods(ctx, callout); err != nil || !older {
			return false, err
		}
	}
	// A callout replica that is Ready is attached to the bus, so the bus
	// still serves and the hold stands.
	if callout.Status.ReadyReplicas > 0 {
		return true, nil
	}
	down, err := r.a2aNATSPodDownFor(ctx, live, a2aBusGateNow())
	if err != nil {
		return false, err
	}
	if down == 0 {
		return true, nil
	}
	logf.FromContext(ctx).Info("not holding the A2A bus for the auth callout: the bus pod is not Ready and no callout replica is",
		"statefulset", live.Name, "notReadyFor", down.Truncate(time.Second))
	r.recordEvent(agent, corev1.EventTypeWarning, a2aBusHoldSkippedReason, a2aBusHoldSkippedEventMessage(live.Name, a2aCalloutName(agent), down))
	return false, nil
}

// a2aGatewayWaitsForCallout reports whether the gateway Deployment must be
// withheld this pass. See the call site for why the gate is creation-only and
// why it computes its own answer rather than reading BusCredentialsReady.
// calloutGeneration is the callout Deployment's Generation as this pass's
// apply of it returned.
//
// The callout is read from the informer, as syncBusCredentialsReady reads it,
// not live: the steady state of every next install passes through here on
// every pass, and a lower bound that lags the cache by a moment can only hold
// the gateway one pass longer than the truth would -- with one exception,
// which is why the apply's Generation comes along. A cached copy that predates
// this pass's apply is not merely late, it describes the callout on the
// template the apply replaced, and on that copy the counts can read serving
// while no replica is on the current one. The predicate refuses a copy whose
// Generation is below the applied one; in the steady state the two are equal
// and the check costs nothing, and on the pass that changed the template it
// holds the gateway until the informer has delivered the write, which the
// watch event for that write triggers a pass for.
func (r *PlatformAgentReconciler) a2aGatewayWaitsForCallout(ctx context.Context, agent *agentv1alpha1.PlatformAgent, dep *appsv1.Deployment, calloutGeneration int64) (bool, error) {
	callout := &appsv1.Deployment{}
	err := r.Get(ctx, types.NamespacedName{Name: a2aCalloutName(agent), Namespace: agent.Namespace}, callout)
	if err == nil && a2aCalloutCanServeANewGateway(callout, calloutGeneration) {
		return false, nil
	}
	if client.IgnoreNotFound(err) != nil {
		return false, err
	}
	// A callout the cache does not hold yet, one it holds as of before this
	// pass's apply, or one short of a serving replica, holds the gate the
	// same way; all three are "not serving".
	//
	// Already there: reconcile it. A gateway that exists was let through by
	// an earlier pass, and withholding its updates now would freeze its image
	// and env at whatever a callout outage happened to interrupt.
	//
	// Live through a2aReader, not the Deployment informer, even though
	// Deployment is an Owns() kind whose cache is already running and this
	// same Deployment takes r.Client in a2aNamespacedTeardown for exactly
	// that reason. The teardown is reading to delete; this is reading to
	// decide whether the gate holds, and the two directions of cache
	// staleness are not symmetric. A stale NotFound costs one more held pass
	// and a requeue. A stale hit — an informer that has not yet seen it gone —
	// answers "already there" and lets the Deployment be re-created while no
	// callout replica is serving, which is the single thing this gate exists
	// to prevent. The cost is one API call, and only while the callout is
	// short of serving: the check above returns first in the steady state.
	err = r.a2aReader().Get(ctx, client.ObjectKeyFromObject(dep), &appsv1.Deployment{})
	if err == nil {
		return false, nil
	}
	if !errors.IsNotFound(err) {
		return false, err
	}
	return true, nil
}

// applyA2AGatewayDeployment applies the gateway Deployment and, when the API
// server refuses the apply as Invalid, clears the strategy in place and applies
// again.
//
// A gateway Deployment applied before the builder set Recreate named no
// strategy, so the server defaulted a rollingUpdate block onto the live object.
// No field manager owns that block, so a server-side apply of `type: Recreate`
// leaves it in place and is refused with "spec.strategy.rollingUpdate:
// Forbidden: may not be specified when strategy type is 'Recreate'" -- on every
// reconcile, since ForceOwnership only settles conflicts between managers and
// this block has none. The apply would fail forever and take the rest of the
// reconcile with it.
//
// A merge patch, not the delete-and-recreate the credential broker uses for
// its immutable selector (applyCredentialProxyDeployment). Every session pod
// the gateway spawns carries an ownerReference to this Deployment, by UID
// (A2A_OWNER_DEPLOYMENT; a2a/gateway/spawn.go resolveOwner), so deleting the
// object would hand every in-flight session to the garbage collector along
// with the gateway pod. The patch keeps the object and its UID, and a strategy
// change alone touches no pod template, so nothing rolls: the gateway pod and
// its sessions run on. The same move clearForeignPDBBudgetField makes for a
// field on the PodDisruptionBudget that another manager left behind.
//
// Invalid is checked once, not by parsing the message: the strategy is the one
// field this render changed on a live gateway, and a refusal the patch does not
// cure comes back from the second apply as the error it is.
func (r *PlatformAgentReconciler) applyA2AGatewayDeployment(ctx context.Context, agent *agentv1alpha1.PlatformAgent, dep *appsv1.Deployment) error {
	err := r.applyManaged(ctx, agent, dep)
	if !errors.IsInvalid(err) {
		return err
	}

	logf.FromContext(ctx).Info("the A2A gateway Deployment carries a rollingUpdate block no manager owns; clearing it in place",
		"deployment", dep.Name, "reason", err.Error())

	live := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: dep.Name, Namespace: dep.Namespace}}
	patch := client.RawPatch(types.MergePatchType, []byte(a2aGatewayRecreateStrategyPatch))
	if patchErr := r.Patch(ctx, live, patch); patchErr != nil {
		return fmt.Errorf("failed to clear the strategy of the A2A gateway Deployment %s/%s: %w", dep.Namespace, dep.Name, patchErr)
	}
	return r.applyManaged(ctx, agent, dep)
}

// a2aTeardownEntry is one namespaced object a door's flag-off path removes,
// with the reader that can see it: the Owns() kinds come from the cache, the
// rest go through a2aReader so no cluster-wide informer starts for a kind
// nothing watches.
type a2aTeardownEntry struct {
	obj    client.Object
	reader client.Reader
}

// pruneA2AAuthMapShards deletes what the identity map's render no longer
// produces: the unsharded object a release before sharding rendered, and every
// shard at or past this pass's count.
func (r *PlatformAgentReconciler) pruneA2AAuthMapShards(ctx context.Context, agent *agentv1alpha1.PlatformAgent, shards int) error {
	return r.deleteA2AAuthMapObjects(ctx, agent, a2aAuthMapShardNames(agent, shards))
}

// deleteA2AAuthMapObjects deletes every identity-map ConfigMap this CR owns
// except the names in keep. Found by label rather than by walking the names
// up from the count: every identity-map object, legacy or shard, carries
// a2aLabels(agent, a2aAuthMapComponent), and a walk that stopped at the first
// absent name would stop for good at the gap one failed delete leaves,
// stranding every shard above it. One uncached List through a2aReader, for
// the reason every ConfigMap read here is uncached; an object under one of
// these labels that this CR does not own is left to its owner.
func (r *PlatformAgentReconciler) deleteA2AAuthMapObjects(ctx context.Context, agent *agentv1alpha1.PlatformAgent, keep []string) error {
	var cms corev1.ConfigMapList
	if err := r.a2aReader().List(ctx, &cms, client.InNamespace(agent.Namespace), client.MatchingLabels(a2aLabels(agent, a2aAuthMapComponent))); err != nil {
		return err
	}
	for i := range cms.Items {
		cm := &cms.Items[i]
		if slices.Contains(keep, cm.Name) {
			continue
		}
		if !metav1.IsControlledBy(cm, agent) {
			logf.FromContext(ctx).V(1).Info("skipping unowned A2A object under a reserved name",
				"kind", fmt.Sprintf("%T", cm), "namespace", cm.Namespace, "name", cm.Name)
			continue
		}
		if err := client.IgnoreNotFound(r.Delete(ctx, cm)); err != nil {
			return err
		}
	}
	return nil
}

// deleteA2AProvisionJobs deletes this agent's provision Jobs, found by label
// because their names carry a content hash, except the one named keep:
// reconcileA2A passes the current render's name so superseded generations go
// (an empty keep would delete every generation; CR deletion leaves them to
// the owner reference).
//
// The List is uncached (a2aReader) for the reason that function gives, and
// on the reconcile path it is a standing cost paid once per reconcile of a
// next install — the same shape as the Job Get that precedes it. Sweeping
// only on the pass that created a new generation would be cheaper and would
// miss two cases: an install whose superseded Jobs predate this sweep, which
// never sees a create again under the current name, and a pass whose create
// succeeded and whose sweep then failed.
//
// Background propagation: the
// pod is what holds the quota slot, and Background hands it to the garbage
// collector the moment the Job is gone rather than pinning the Job under a
// foregroundDeletion finalizer until the pod has left — which would put the
// same Job back in this List on the next pass. A Job already carrying a
// deletionTimestamp is skipped for that reason too. The IsControlledBy guard:
// a Job somebody labelled to look like ours, but which this agent does not
// own, is not ours to delete.
func (r *PlatformAgentReconciler) deleteA2AProvisionJobs(ctx context.Context, agent *agentv1alpha1.PlatformAgent, keep string) error {
	var jobs batchv1.JobList
	if err := r.a2aReader().List(ctx, &jobs, client.InNamespace(agent.Namespace), client.MatchingLabels{
		a2aComponentLabel: a2aProvisionComponent,
		labelInstance:     instanceLabel(agent.Namespace, agent.Name),
	}); err != nil {
		return err
	}
	for i := range jobs.Items {
		job := &jobs.Items[i]
		if job.Name == keep || job.DeletionTimestamp != nil || !metav1.IsControlledBy(job, agent) {
			continue
		}
		if err := client.IgnoreNotFound(r.Delete(ctx, job, client.PropagationPolicy(metav1.DeletePropagationBackground))); err != nil {
			return err
		}
	}
	return nil
}

// deleteA2ACalloutClusterRoleBinding reaps the callout's cluster-scoped grant.
//
// Called from deletion of the CR (handleDeletion). Nothing else reclaims it —
// a cluster-scoped object cannot carry an owner reference to a namespaced CR
// — so missing it leaves a standing TokenReview grant behind forever.
func (r *PlatformAgentReconciler) deleteA2ACalloutClusterRoleBinding(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	crb := &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{Name: a2aCalloutClusterRoleBindingName(agent)}}
	if err := r.a2aReader().Get(ctx, client.ObjectKeyFromObject(crb), crb); err != nil {
		return client.IgnoreNotFound(err)
	}
	// Ownership by label, since the refusal the named objects get cannot
	// apply: there is no owner reference to check.
	// An unowned or squatted binding is not residue of this CR and is left
	// to its owner; refusing to delete it must not wedge teardown or retry
	// forever (the same skip-and-continue discipline deleteA2AProvisionJobs
	// uses for unowned Jobs).
	if crb.Labels[labelInstance] != instanceLabel(agent.Namespace, agent.Name) {
		logf.FromContext(ctx).Info("skipping unowned A2A callout ClusterRoleBinding",
			"binding", crb.Name,
			"instance", crb.Labels[labelInstance],
			"expectedInstance", instanceLabel(agent.Namespace, agent.Name),
		)
		return nil
	}
	return client.IgnoreNotFound(r.Delete(ctx, crb))
}

// reconcileA2ANATSClusterObjects applies the routes Service and the disruption
// budget, which belong to a multi-server bus. On a single server they are
// deleted rather than left, so lowering busReplicas does not leave a budget
// that blocks the last server's drain or a Service that points routes at
// nothing.
func (r *PlatformAgentReconciler) reconcileA2ANATSClusterObjects(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	for _, obj := range []client.Object{buildA2ANATSRoutesService(agent), buildA2ANATSPDB(agent)} {
		if a2aNATSReplicas(agent) > 1 {
			if err := ctrl.SetControllerReference(agent, obj, r.Scheme); err != nil {
				return err
			}
			// A minAvailable another manager set on the live budget would
			// merge with the rendered maxUnavailable and the apply would be
			// refused, failing everything after this step in reconcileA2A
			// on every pass; the clear is the callout's and verifier's, for
			// the same reason.
			if pdb, isPDB := obj.(*policyv1.PodDisruptionBudget); isPDB {
				if err := r.clearForeignPDBBudgetField(ctx, pdb); err != nil {
					return err
				}
			}
			if err := r.applyManaged(ctx, agent, obj); err != nil {
				return fmt.Errorf("failed to apply A2A NATS %T: %w", obj, err)
			}
			// Owned objects only (#3871), as the teardown list removes these
			// same two: a budget or Service an admin made under one of these
			// names is skipped and logged, not deleted, and does not fail the
			// pass.
		} else if err := r.deleteA2AObjectIfOwned(ctx, agent, obj, r.Client, nil); err != nil {
			return fmt.Errorf("failed to delete A2A NATS %T for a single-server bus: %w", obj, err)
		}
	}
	return nil
}

// a2aNATSShort reports a bus StatefulSet with fewer Ready servers than its
// count.
func (r *PlatformAgentReconciler) a2aNATSShort(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (want, ready int32, short bool) {
	sts := &appsv1.StatefulSet{}
	if err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aNATSName(agent)}, sts); err != nil || sts.Spec.Replicas == nil {
		return 0, 0, false
	}
	want, ready = *sts.Spec.Replicas, sts.Status.ReadyReplicas
	return want, ready, ready < want
}

// a2aBusNeedsRecheck is whether a pass that reached the end of Reconcile
// on a next install must come round again in 30 seconds: anything
// a2aProvisionState.wantsRequeue asks for (provisioning still running, the
// gateway held or waking, the bus held, the callouts' map unsettled), or a bus
// server short of the count. Pods are not watched, so a short server's reason
// changing (Unschedulable to ImagePullBackOff, or back to Ready) wakes
// nothing, and the Ready message's note (a2aNATSShortNote) would stand stale
// until the 15-minute re-probe.
func (r *PlatformAgentReconciler) a2aBusNeedsRecheck(ctx context.Context, agent *agentv1alpha1.PlatformAgent, state a2aProvisionState) bool {
	if state.wantsRequeue() {
		return true
	}
	_, _, short := r.a2aNATSShort(ctx, agent)
	return short
}

// a2aGatewayScopeFileEnv names the gateway's scope file (A2A_SCOPE_FILE in
// a2a/gateway/config.go).
const a2aGatewayScopeFileEnv = "A2A_SCOPE_FILE"

// a2aGatewayManagementProjectEnv names the gateway's management project
// (A2A_MANAGEMENT_PROJECT in a2a/gateway/config.go).
const a2aGatewayManagementProjectEnv = "A2A_MANAGEMENT_PROJECT"

// a2aManagementProject is spec.harness.projectId, the project the agent
// container gets as GKE_PROJECT_ID and the reconcile treats as always in
// scope.
func a2aManagementProject(agent *agentv1alpha1.PlatformAgent) string {
	if agent.Spec.Harness == nil {
		return ""
	}
	return agent.Spec.Harness.ProjectID
}

// a2aGatewayScopeVolumeName projects the install's rendered spec.scope into
// the gateway pod.
const a2aGatewayScopeVolumeName = "a2a-gateway-scope"

// a2aGatewayScopeVolume is the agent's scope.json, from the config ConfigMap
// the platform agent mounts it from (scopeConfigKey), so the gateway checks a
// profile task's target against the declaration the agent reads. Optional,
// like the agent's: a ConfigMap from an operator predating the key mounts an
// empty directory, and the gateway then refuses every profile target rather
// than holding the pod in ContainerCreating.
func a2aGatewayScopeVolume(agent *agentv1alpha1.PlatformAgent) corev1.Volume {
	return corev1.Volume{
		Name: a2aGatewayScopeVolumeName,
		VolumeSource: corev1.VolumeSource{
			ConfigMap: &corev1.ConfigMapVolumeSource{
				LocalObjectReference: corev1.LocalObjectReference{Name: agent.Name + "-config"},
				Items:                []corev1.KeyToPath{{Key: scopeConfigKey, Path: scopeFileName}},
				Optional:             ptr.To(true),
				DefaultMode:          ptr.To(int32(0444)),
			},
		},
	}
}

// a2aGatewayScopeMount is a directory mount, so a CR edit reaches the file
// without a restart; the gateway reads it per routed task.
func a2aGatewayScopeMount() corev1.VolumeMount {
	return corev1.VolumeMount{Name: a2aGatewayScopeVolumeName, MountPath: scopeDir, ReadOnly: true}
}

// a2aSessionIdleEnv renders spec.harness.tuning's session idle times onto the
// gateway (#2371), each only when set, so an install that sets neither keeps
// the gateway's defaults (30m, and 5m for a single-turn DM) and its rendered
// Deployment unchanged. An older gateway ignores A2A_DM_IDLE_TTL.
func a2aSessionIdleEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if agent.Spec.Harness == nil || agent.Spec.Harness.Tuning == nil {
		return nil
	}
	t := agent.Spec.Harness.Tuning
	var env []corev1.EnvVar
	if t.SessionIdleMinutes != nil {
		env = append(env, corev1.EnvVar{Name: "A2A_IDLE_TTL", Value: fmt.Sprintf("%dm", *t.SessionIdleMinutes)})
	}
	if t.DMSessionIdleMinutes != nil {
		env = append(env, corev1.EnvVar{Name: "A2A_DM_IDLE_TTL", Value: fmt.Sprintf("%dm", *t.DMSessionIdleMinutes)})
	}
	return env
}

// a2aSessionHarnessSpec is spec.harness.sessionWorker.type as written, ""
// when unset.
func a2aSessionHarnessSpec(agent *agentv1alpha1.PlatformAgent) string {
	if agent.Spec.Harness == nil || agent.Spec.Harness.SessionWorker == nil {
		return ""
	}
	return agent.Spec.Harness.SessionWorker.Type
}

// a2aSessionHarnessSupported is whether the operator renders a session
// harness: core-agent, the harness the worker image carries. claude-code is
// no longer in the image.
func a2aSessionHarnessSupported(t string) bool {
	return t == agentv1alpha1.AgentProfileHarnessCoreAgent
}

// a2aSessionHarness is the session harness the gateway is given: the
// spec's value when this operator supports it, else "". An unsupported
// value (a CRD that admitted more than this operator knows) is not
// rendered, so the shared gateway keeps serving and session pods run the
// default harness; syncSessionHarness says so on the SessionHarness
// condition and in a Warning event. A refused AgentProfile only loses its
// own pool, so it is refused instead (HarnessNotSupported).
func a2aSessionHarness(agent *agentv1alpha1.PlatformAgent) string {
	if t := a2aSessionHarnessSpec(agent); a2aSessionHarnessSupported(t) {
		return t
	}
	return ""
}

// syncSessionHarness writes the SessionHarness condition: False with
// reason SessionHarnessNotSupported, and a Warning event once it is first
// stored, while the spec names a session harness this operator doesn't
// render; removed once the value is supported or unset.
func (r *PlatformAgentReconciler) syncSessionHarness(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	t := a2aSessionHarnessSpec(agent)
	if t == "" || a2aSessionHarnessSupported(t) {
		if meta.RemoveStatusCondition(&agent.Status.Conditions, sessionHarnessCondition) {
			return r.Status().Update(ctx, agent)
		}
		return nil
	}
	msg := fmt.Sprintf("spec.harness.sessionWorker.type %q is not a harness this operator renders (supported: %s); session pods run the default harness, %s", t, agentv1alpha1.AgentProfileHarnessCoreAgent, agentv1alpha1.AgentProfileHarnessCoreAgent)
	prior := meta.FindStatusCondition(agent.Status.Conditions, sessionHarnessCondition)
	first := prior == nil || prior.Reason != sessionHarnessReasonNotSupported || prior.Message != msg
	if !meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type: sessionHarnessCondition, Status: metav1.ConditionFalse, Reason: sessionHarnessReasonNotSupported,
		Message: msg, ObservedGeneration: agent.Generation,
	}) {
		return nil
	}
	// The event only once the condition is stored: a write that conflicts
	// leaves the condition unstored, so the next pass would read it as
	// first and warn again.
	if err := r.Status().Update(ctx, agent); err != nil {
		return err
	}
	if first {
		r.recordEvent(agent, "Warning", sessionHarnessReasonNotSupported, msg)
	}
	return nil
}

// scheduleWriterRendered says the schedule tool's writer can serve a call:
// the gateway mints run claims (runClaimsDecide), and the broker runs the
// revocation process that relays the tool's calls, which it does under the
// session pods' cluster view (credentialProxySessionRevocationsEnabled; the
// session-signing key is ensured and rendered whenever that view is on). The
// gateway's AgentSchedule writes and its task-signing key follow this, so
// neither is granted where no broker can relay a call. With AgentSchedules
// off (AgentSchedulesEnabled) the gateway answers every call not_available,
// so nothing is rendered for it either (#10950).
func scheduleWriterRendered(agent *agentv1alpha1.PlatformAgent) bool {
	return scheduleToolServed(agent) && a2aSessionClusterViewEnabled(agent)
}

// scheduleToolServed is whether the gateway serves the schedule tool's calls:
// AgentSchedules on and run claims minted. The broker offers the tool under
// it (credentialProxySessionRevocationsEnv), so the model isn't offered a
// tool that can only refuse.
func scheduleToolServed(agent *agentv1alpha1.PlatformAgent) bool {
	return AgentSchedulesEnabled() && runClaimsDecide(agent).on
}

// a2aGatewayCreatorPolicyUIDEnvVar is the gateway's copy of the AgentSchedule
// creator admission policy's uid (a2a/gateway/config.go, EnvCreatorPolicyUID).
const a2aGatewayCreatorPolicyUIDEnvVar = "A2A_AGENTSCHEDULE_CREATOR_POLICY_UID"

// agentScheduleCreatorPolicyUID is the live creator admission policy's uid,
// for the schedule tool's writer to stamp as a creator's provenance, or ""
// when the writer isn't rendered, or the policy isn't in place as shipped
// with this namespace's ScheduleRunners list naming the A2A gateway
// (creatorPolicyInPlace, and the param shape: creatorPolicyTakesRunners).
// Absent and forbidden read as not in place; any other read error is
// returned, for a requeue. With "", the gateway refuses create and update,
// as it does with no confirm: a stamp under no live uid would read
// NeedsAdoption. The operator reads the policy by name already, so the
// gateway is handed the uid rather than a grant on the cluster-scoped
// policy. A reinstall that recreates the policy changes the uid, and with
// it the gateway's template, so the gateway rolls onto the new one.
func (r *PlatformAgentReconciler) agentScheduleCreatorPolicyUID(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (string, error) {
	if !AgentSchedulesEnabled() || !scheduleWriterRendered(agent) {
		return "", nil
	}
	reader := r.a2aReader()
	uid, why, err := creatorPolicyInPlace(ctx, agentScheduleCreatorPolicySignalled(), reader, r.creatorPolicyOperator, agent.Namespace)
	if err != nil {
		return "", err
	}
	if uid == "" {
		logf.FromContext(ctx).V(1).Info("the schedule writer gets no creator policy uid", "why", why)
		return "", nil
	}
	var policy admissionregistrationv1.ValidatingAdmissionPolicy
	if err := reader.Get(ctx, types.NamespacedName{Name: agentScheduleCreatorPolicyName}, &policy); err != nil {
		if _, _, err := creatorPolicyReadFailure("ValidatingAdmissionPolicy", err); err != nil {
			return "", err
		}
		return "", nil
	}
	// The paramless shape is in place too, but it lets no gateway stamp a
	// creator, so a create under it would be refused at admission.
	if policy.UID != uid || !creatorPolicyTakesRunners(&policy) {
		return "", nil
	}
	return string(uid), nil
}

// creatorPolicyOperator is the operator's own username, for the creator
// policy check: OperatorUsername when set (tests), otherwise operatorUsername,
// asked of the API server once and kept.
func (r *PlatformAgentReconciler) creatorPolicyOperator(ctx context.Context) (string, error) {
	if r.OperatorUsername != nil {
		return r.OperatorUsername(ctx)
	}
	return r.operatorUsername(ctx)
}

// withA2AGatewayScheduleCreate adds create on AgentSchedules to role, the
// gateway's, only while the writer is rendered and the creator policy's uid
// is known (agentScheduleCreatorPolicyUID): the grant and the stamp it
// makes come and go together.
func withA2AGatewayScheduleCreate(agent *agentv1alpha1.PlatformAgent, role *rbacv1.Role, creatorPolicyUID string) *rbacv1.Role {
	if creatorPolicyUID == "" || !AgentSchedulesEnabled() || !scheduleWriterRendered(agent) {
		return role
	}
	role.Rules = append(role.Rules, rbacv1.PolicyRule{
		APIGroups: []string{agentv1alpha1.GroupVersion.Group},
		Resources: []string{"agentschedules"},
		Verbs:     []string{"create"},
	})
	return role
}

// withA2AGatewayCreatorPolicyUID renders uid on the gateway, while the
// schedule writer is rendered and the uid is known.
func withA2AGatewayCreatorPolicyUID(agent *agentv1alpha1.PlatformAgent, dep *appsv1.Deployment, uid string) {
	if uid == "" || !scheduleWriterRendered(agent) {
		return
	}
	for i := range dep.Spec.Template.Spec.Containers {
		c := &dep.Spec.Template.Spec.Containers[i]
		if c.Name != a2aGatewayContainerName {
			continue
		}
		c.Env = append(c.Env, corev1.EnvVar{Name: a2aGatewayCreatorPolicyUIDEnvVar, Value: uid})
	}
}

// withA2AGatewayTaskSigningKeys hands the gateway the task-signing public key
// (A2A_TASK_SIGNING_PUBLIC_KEYS, the callout's variable) while the schedule
// writer is rendered (scheduleWriterRendered: AgentSchedules on, run claims
// minted and the session cluster view on): the schedule tool's writer verifies a dispatcher's
// claims-only credential with it (a2a/gateway/schedule_writer.go). The public
// half only, as the callout and the broker get it. Off, or with no key, the
// gateway gets nothing, renders the Deployment it had, and verifies session
// turn credentials alone.
func withA2AGatewayTaskSigningKeys(agent *agentv1alpha1.PlatformAgent, dep *appsv1.Deployment, public string) {
	if public == "" || !scheduleWriterRendered(agent) {
		return
	}
	for i := range dep.Spec.Template.Spec.Containers {
		c := &dep.Spec.Template.Spec.Containers[i]
		if c.Name != a2aGatewayContainerName {
			continue
		}
		c.Env = append(c.Env, corev1.EnvVar{Name: a2aCalloutTaskSigningKeysEnvVar, Value: public})
	}
}
