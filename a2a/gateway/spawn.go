package gateway

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"path"
	"strconv"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/utils/ptr"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// RouteSession is the DefaultAddressee sentinel that switches a conversation
// from a fixed addressee (the Hermes bridge's "platform") to a session pod
// of its own. Flipping to it — plus A2A_SPAWN_SESSIONS=true — is the W4
// switch; a setting, not surgery (retarget 8/26).
const RouteSession = "session"

// sessionPodNdots is the resolver's ndots on a session pod. Kubernetes'
// default is 5, so the 4-dot broker and kube-api proxy URLs
// (<svc>.<ns>.svc.cluster.local) would go through all six search domains
// first: up to 14 A/AAAA queries per lookup (#5590). With 3 they are asked
// as written first, and the 2-dot NATS_URL host keeps the search list order
// (musl libc does not fall back to it for a name with ndots or more dots).
// The operator sets the same value on the pods it renders that dial the
// broker (brokerCallerPodNdots in k8s-operator/internal/controller/pod_dns.go
// lists them), and a test in each module reads the other's constant, so the
// two cannot drift apart.
const sessionPodNdots = "3"

// resolverNdotsOption is the resolv.conf option sessionPodNdots sets.
const resolverNdotsOption = "ndots"

const (
	// sweepInterval paces the orphan sweep; sweepPassTimeout bounds one
	// pass, so a hung stream or API call cannot make passes pile up.
	sweepInterval    = time.Minute
	sweepPassTimeout = time.Minute
	// podDeadlineGrace is what the pod-level activeDeadlineSeconds adds
	// above the adapter's task deadline. The adapter's contract is that its
	// deadline sits BELOW the pod's, so the failure is the adapter's to
	// report — the pod deadline only fires for a wedged adapter, handing it
	// to Sweep instead of letting it run indefinitely. It bounds the process,
	// not the credential: a bus connection the adapter already opened outlives
	// the pod by up to the callout's grant TTL, for the reason set out on
	// busTokenExpirationSeconds below.
	// The grace covers what the adapter's clock does not: the image pull
	// before the process starts (activeDeadlineSeconds runs from pod start)
	// plus the adapter's own shutdown-and-publish window at its deadline.
	podDeadlineGrace = 10 * time.Minute
	// ownerResolveTimeout bounds the boot-time GET for the owner
	// Deployment, so a hung API server fails boot fast into the crashloop
	// backoff instead of hanging it.
	ownerResolveTimeout = 30 * time.Second
	// primerCap bounds the rehydration-primer annotation, well under the
	// object annotation budget.
	primerCap = 8192
	// busTokenExpirationSeconds is how long the kubelet mints the session's
	// bus token for before rotating it. One hour is the API server's own
	// floor — ask for less and it is silently rounded up — and the kubelet
	// refreshes at 80% of it, so a session outliving its token is a case the
	// client's re-read on reconnect already handles.
	//
	// The lifetime is not the revocation story, and neither the lifetime nor
	// the pod binding revokes an established connection. Two clocks, and it
	// matters which one a claim is about:
	//
	//   - A NEW connection. The pod binding governs this one. Once the pod
	//     object is gone the API server stops authenticating the token, so a
	//     stolen token buys nothing; measured at about ten seconds behind the
	//     delete, the TokenReview success cache rather than the hour below.
	//   - An ALREADY-OPEN connection. Nothing above touches it. The callout
	//     is consulted once, at CONNECT, and the grants it issued live in a
	//     signed user JWT the server holds for that connection; the server
	//     closes it when that JWT expires and at no other time. That is the
	//     callout's grant TTL — an hour less jitter, not this token's hour —
	//     and authcallout's TestANarrowedMapDoesNotReachAnEstablishedConnection
	//     pins the behaviour.
	//
	// So a harness that opens a second bus connection before its task ends
	// keeps that connection's grants for up to the grant TTL after the pod is
	// reaped. What bounds the damage is that those grants are this session's
	// own subjects and nothing else, which is the change #1270 asked for; what
	// does NOT bound it is the pod lifecycle. Shortening the exposure means
	// shortening the callout's grant TTL, and that is the knob to reach for.
	busTokenExpirationSeconds = 3600

	// workerRunAsUser is the arbitrary non-root UID session pods run as.
	workerRunAsUser = 1000
	// Worker requests: the harness spike's per-session footprint, and what
	// the session cap's sizing math multiplies. These are the defaults: the
	// operator renders A2A_SESSION_{CPU,MEMORY}_{REQUEST,LIMIT} from
	// spec.harness.tuning.sessionResources (#2371), and they must equal its
	// DefaultSession* constants (TestSessionResourceDefaultsMatchTheOperators). The limits exist because a
	// namespace ResourceQuota that requires them refuses a pod without
	// them at admission, and a session pod refused there is a delegation
	// that never starts; they are the sandbox's (2 CPU, 2Gi), which is
	// what a headless harness turn has been observed to fit in. On an
	// Autopilot cluster without Pod bursting the limit is rewritten to the
	// request, so the request stays a ceiling a turn can live under.
	workerCPURequest    = "150m"
	workerMemoryRequest = "320Mi"
	workerCPULimit      = "2"
	workerMemoryLimit   = "2Gi"
	// The scratch emptyDir is the harness's working directory (the worker
	// adapter's defaultWorkdir), so files the model writes land there, as
	// do the delegate socket and, with SessionClusterView, HERMES_HOME's
	// kubeconfig files. No clone lands here: the image carries git, for a
	// profile persona's version-control skill, but a session pod's broker
	// role reaches no /v1/vcs/ route, so it has nothing to clone from; and
	// the agent SDK keeps its transcripts under $HOME, in the writable layer.
	// Sessions measured on dev lanes over seven days (2026-10-22, 30-40
	// minutes each) left it at 4 KiB. 1Gi is the floor for a workspace an
	// agent writes into, and Autopilot's default ephemeral-storage request
	// per container, so it bounds a Standard node at the figure Autopilot
	// already enforces there. The request is the volume plus 64Mi for the
	// container's own logs and writable layer (2.2 MiB measured), and the
	// limit equals it: a namespace ResourceQuota on
	// requests.ephemeral-storage refuses a pod without a request, and a
	// LimitRange defaulting a smaller limit would refuse a request with no
	// limit of its own.
	workerScratchSizeLimit        = "1Gi"
	workerEphemeralStorageRequest = "1088Mi"
	// sessionNameHexWidth suffixes minted session names — wide enough that
	// two conversations can't plausibly collide onto one addressee.
	// supervisorCorrHexWidth suffixes the fallback correlation id a
	// supervisor terminal mints when the orphan carried none.
	sessionNameHexWidth    = 4
	supervisorCorrHexWidth = 6

	// The temporary cluster view (Config.SessionClusterView). The token is
	// for the credential broker's session audience and nothing else - the
	// API server refuses a token minted for another audience, which is why
	// projecting it does not undo AutomountServiceAccountToken: false. 0444
	// because the kubelet writes it as root and the worker reads it as uid
	// 1000 (the shell sandbox's buildShellSandboxCredentialProxyTokenVolume
	// argues the same). Spelled identically in credential_proxy.py and the
	// operator's platformagent_broker_split.go.
	credentialProxySessionAudience        = "kubeagents-credential-proxy-session"          // #nosec G101 -- audience name
	credentialProxyTokenVolume            = "credential-proxy-token"                       // #nosec G101 -- volume name
	credentialProxyTokenMountPath         = "/var/run/secrets/kubeagents/credential-proxy" // #nosec G101 -- mount path
	credentialProxyTokenFile              = "token"
	credentialProxyTokenMode              = 0444
	credentialProxyTokenExpirationSeconds = 3600
	// sessionHermesHome is where the shim files the kubeconfig artefacts
	// get-credentials returns ($HERMES_HOME/.kubeconfigs); the pod's
	// scratch emptyDir, the one writable place.
	sessionHermesHome = "/scratch"

	kubeProxyCAVolume    = "kube-proxy-ca"
	kubeProxyCAMountPath = "/var/run/secrets/kubeagents/kube-proxy-ca"
	kubeProxyCAFile      = "ca.crt"

	labelPartOf = "app.kubernetes.io/part-of"
	partOfValue = "a2a-next"
	labelRole   = "app.kubernetes.io/component"
	sessionRole = "a2a-session"
	annoTask    = "a2a.kubeagents.dev/task-id"
	annoContext = "a2a.kubeagents.dev/context-id"
	annoCorr    = "a2a.kubeagents.dev/correlation-id"
	annoAddr    = "a2a.kubeagents.dev/addressee"
	annoConvo   = "a2a.kubeagents.dev/session-key"
	annoPrimer  = "a2a.kubeagents.dev/rehydration-primer"
	// annoReuse marks a pod spawned to serve every turn of its
	// conversation (lib.EnvSessionReuse). The gateway hands a second task
	// only to a pod carrying it, read off the pod itself, so a pod an older
	// gateway spawned, whose adapter exits after one task, is never sent one.
	annoReuse  = "a2a.kubeagents.dev/session-reuse"
	reuseValue = "true"
	// annoBusTransport stamps a pod with the bus transport it was spawned
	// with: a digest of the NATS URL and the CA file it was told to trust
	// (busTransport). Reuse needs a pod that can still reach the bus, and a
	// pod spawned before the bus moved to TLS keeps its nats:// URL and no
	// CA, and retries forever without ever reconnecting, while still reading
	// as running. So a pod is reused only when its stamp matches the
	// gateway's, and a pod with no stamp at all is from before there was one.
	// The CA's bytes are not in it: the pod mounts the bundle ConfigMap as a
	// directory and reads it on every handshake, so a CA change reaches a
	// running pod within the kubelet's sync, and abandoning every reusable
	// pod for it would cost more than it saves.
	annoBusTransport = "a2a.kubeagents.dev/bus-transport"
	// annoSessionHarness stamps a pod with the harness its worker runs
	// (sessionHarness). A reused pod keeps the harness it started with, so
	// after the session harness changes, an upgrade from Claude Code to
	// core-agent among them, a pod is reused only when its stamp matches
	// the gateway's. A pod with no stamp is from before there was one, when
	// every session pod ran claude-code.
	annoSessionHarness = "a2a.kubeagents.dev/session-harness"
	// busTransportLength is how much of the digest the stamp carries.
	busTransportLength = 16
	// natsCAVolume is the session pod's mount of the gateway's CA bundle.
	natsCAVolume = "nats-ca"
	// envTaskID is the worker env naming the task a pod is started for.
	envTaskID = "TASK_ID"
	// workerContainer is the session pod's one container, the adapter's.
	workerContainer = "worker"
	// delegateToolOn is lib.EnvDelegateTool's value for a pod whose adapter
	// decides the tool per task (delegateToolEnv).
	delegateToolOn = "on"

	// annoWarm marks a pod the warm pool started (warm_pool.go): no task,
	// no conversation, waiting for a conversation's first turn to be
	// addressed to its name. The gateway can't patch it off once claimed, so
	// a claimed warm pod keeps it, and the claim index in the session-state
	// bucket says which conversation it now serves (Registry.ClaimWarmPod).
	annoWarm  = "a2a.kubeagents.dev/warm"
	warmValue = "true"
	// workerAdapterPath is the worker image's adapter binary
	// (a2a/Dockerfile.worker), which the warm pod's readiness probe runs as
	// `worker-adapter warm-ready`. An image that keeps it elsewhere never
	// reports ready, so its warm pods are never claimed and every
	// conversation spawns cold, as without a pool.
	workerAdapterPath = "/usr/local/bin/worker-adapter"
	// warmReadinessPeriodSeconds paces the warm pod's readiness probe. It
	// only decides how soon after start a new warm pod can be claimed; the
	// probe passes for the pod's whole life once its watcher is live, so a
	// longer period costs nothing but that.
	warmReadinessPeriodSeconds = 15
	// annoWarmShape stamps a warm pod with a digest of the spec it was
	// created with (warmShape): the worker image, the scope and capability
	// switch, the resources, the deadlines and the bus transport. A pod whose
	// stamp is not this gateway's current one was made under an earlier
	// config, so it is never claimed and the pool replaces it.
	annoWarmShape = "a2a.kubeagents.dev/warm-shape"
	// warmShapeName is the placeholder name warmShape builds the spec under,
	// so the digest is of the config and not of any one pod's name.
	warmShapeName = "warm-shape"
	// warmShapeLength is how much of the digest the stamp carries.
	warmShapeLength = 16
	// warmReadinessTimeoutMargin is what the probe's timeout adds above the
	// probe command's own wait for the status endpoint
	// (lib.SessionWarmReadyWaitSeconds), so the command answers before the
	// kubelet gives up on it.
	warmReadinessTimeoutMargin = 5

	// primerVolume, primerMountPath and primerFileName place the primer
	// annotation in the worker container as a file.
	primerVolume    = "rehydration-primer"
	primerMountPath = "/etc/a2a-primer"
	primerFileName  = "primer"

	// The per-turn credential file (#5624), on a session pod with the
	// cluster view: a memory-backed emptyDir the worker writes a turn's sessionTurnCredential token to, for that turn
	// only, named to it in CREDENTIAL_PROXY_SESSION_TOKEN_FILE. The same path
	// and size as a profile worker's task token (the operator's
	// agentprofile_pool.go), so the broker client reads it the same way.
	turnCredentialVolume    = "task-token"
	turnCredentialMountPath = "/var/run/kube-agents/task-token" // #nosec G101 -- mount path, not a credential
	turnCredentialFile      = "token"
	turnCredentialSizeLimit = "1Mi"
	envTurnCredentialFile   = "CREDENTIAL_PROXY_SESSION_TOKEN_FILE" // #nosec G101 -- an env var name, not a credential

	// envClusterViewTrue, envCredentialProxyURL, and envKubeProxyURL are the
	// pod-spec signals podHasClusterView inspects on a live session pod.
	envClusterViewTrue    = "true"
	envCredentialProxyURL = "CREDENTIAL_PROXY_URL" // #nosec G101 -- an env var name, not a credential
	envKubeProxyURL       = "KUBE_PROXY_URL"
)

// sessionNameAnimals seeds minted session names. W5 owns the canonical
// animal list (stolen from the demo); this short one keeps the dark path
// honest until integration.
var sessionNameAnimals = []string{"otter", "badger", "heron", "lynx", "marten", "puffin", "stoat", "vole"}

// spawner is the session-pod half of the lifecycle, dark behind
// SpawnSessions. What it creates is a pod holding a projected bus token: the
// credential a session authenticates with is minted by the API server against
// this pod object, so the pod IS the identity and Delete below is the closest
// thing to revocation the fabric has (bounded by the callout's grant TTL for
// a connection already open - see busTokenExpirationSeconds).
type spawner interface {
	// Spawn creates the session pod for a task and returns the pod name.
	// originSeq is the TASKS sequence of the submission the pod is being
	// spawned to execute; 0 means the caller could not determine one.
	// clusterView enables mounting the temporary read-only cluster view on this
	// pod when Config.SessionClusterView is also enabled; false withholds all
	// broker/kube-proxy credentials and env regardless of Config.SessionClusterView.
	Spawn(ctx context.Context, rec *SessionRecord, taskID, primer string, originSeq uint64, clusterView bool) (string, error)
	// Delete removes a pod (reap).
	Delete(ctx context.Context, podName string) error
	// TerminalOrphans lists pods in a terminal phase, with the task identity
	// their annotations carry (sweep's scan).
	TerminalOrphans(ctx context.Context) ([]orphanPod, error)
	// Reusable reports whether a pod can take its conversation's next task:
	// spawned for reuse, running, not being deleted, its worker not exited,
	// with room left in its lifetime for a whole task, and matching
	// wantClusterView (a pod carrying cluster-view credentials is never reused
	// for a turn that is not allowed them, and vice versa). A pod that is gone
	// is not reusable and not an error.
	Reusable(ctx context.Context, podName string, wantClusterView bool) (bool, error)
	// SessionPods lists the session pods that are live and not being
	// deleted, with the conversation each belongs to: the session cap's
	// count, and its eviction's candidates.
	SessionPods(ctx context.Context) ([]sessionPod, error)
	// SpawnWarm creates a warm session pod named name (warm_pool.go): the
	// session pod Spawn builds, through the same create, with no task and
	// no conversation on it.
	SpawnWarm(ctx context.Context, name string) error
	// WarmPods lists the pods carrying the warm mark, claimed or not, in
	// any phase until they are deleted.
	WarmPods(ctx context.Context) ([]warmPod, error)
	// PodStarted is the pod's status.startTime, when the kubelet took it
	// (before the image pull), which is where activeDeadlineSeconds counts
	// from. Zero for a pod not yet started or gone; neither is an error.
	PodStarted(ctx context.Context, podName string) (time.Time, error)
	// SessionPodUID is the UID of the live session pod named podName, which
	// a session turn credential binds (sessionTurnCredential). A pod that is
	// gone, being deleted, or not a session pod is an error, as is a failed
	// read: the caller then mints nothing.
	SessionPodUID(ctx context.Context, podName string) (string, error)
}

// sessionPod is one live session pod as the cap eviction and the untracked
// sweep see it.
type sessionPod struct {
	PodName    string
	SessionKey string
	// Reuse is the pod's own reuse annotation: it serves every turn, and so
	// never exits on its own.
	Reuse bool
	// Warm is the pod's warm mark (annoWarm). Its SessionKey is empty on the
	// pod; the gateway reads the claim index for it (Gateway.sessionPods).
	Warm bool
}

type orphanPod struct {
	PodName       string
	SessionKey    string
	Addressee     string
	TaskID        string
	ContextID     string
	CorrelationID string
	// Warm is the pod's warm mark, as on sessionPod.
	Warm bool
}

// warmPod is one pod with the warm mark as the pool sees it.
type warmPod struct {
	Name    string
	Created time.Time
	// Ready is a pod a conversation can be handed: running, not being
	// deleted, its worker running and past its readiness probe (its task
	// watcher is live), and on this gateway's bus transport.
	Ready bool
	// Gone is a pod in a terminal phase or being deleted.
	Gone bool
	// Current is a pod made under this gateway's config (annoWarmShape).
	Current bool
}

// mintSessionName gives an incarnation its bus session name,
// <profile>-<animal> per the house ruling, minted FRESH per incarnation —
// reaping and respawning changes the pod and the bus session name;
// contextId is what persists (gateway design).
func mintSessionName(profile string) string {
	return fmt.Sprintf("%s-%s-%s", profile,
		sessionNameAnimals[int(time.Now().UnixNano())%len(sessionNameAnimals)], randHex(sessionNameHexWidth))
}

// originSeqValue renders the submission's stream sequence for the pod env.
// Zero is not a legal JetStream sequence, so it means the publish told us
// nothing; the sentinel says so out loud rather than leaving the variable off
// and making the worker guess whether its spawner was simply older.
func originSeqValue(seq uint64) string {
	if seq == 0 {
		return lib.OriginSeqUnknown
	}
	return strconv.FormatUint(seq, 10)
}

func activeCorrelation(rec *SessionRecord) string {
	if rec.ActiveTask != nil {
		return rec.ActiveTask.CorrelationID
	}
	return ""
}

// podSpawner is the client-go implementation.
type podSpawner struct {
	cfg    *Config
	client kubernetes.Interface
	log    *slog.Logger
	// owner is the ownerReference every spawned pod carries — the gateway's
	// own Deployment, resolved once at construction. Nil when no owner is
	// configured (playground).
	owner *metav1.OwnerReference
}

func newPodSpawner(cfg *Config, log *slog.Logger) (*podSpawner, error) {
	rc, err := InClusterRESTConfig()
	if err != nil {
		return nil, err
	}
	cs, err := kubernetes.NewForConfig(rc)
	if err != nil {
		return nil, err
	}
	s := &podSpawner{cfg: cfg, client: cs, log: log}
	rctx, cancel := context.WithTimeout(context.Background(), ownerResolveTimeout)
	defer cancel()
	if err := s.resolveOwner(rctx); err != nil {
		// Refuse to boot rather than quietly spawn unowned pods: an owner
		// was configured, so the orphaned-session window is supposed to be
		// closed, and a GET that fails here is a misconfig (name, RBAC) the
		// operator render owns.
		return nil, fmt.Errorf("resolving owner deployment %q: %w", cfg.OwnerDeployment, err)
	}
	return s, nil
}

// resolveOwner fetches the configured Deployment's UID and builds the
// ownerReference spawned pods carry. An ownerReference is name+UID, and the
// UID exists only server-side, so this is a read the gateway's Role grants
// on exactly this one Deployment (resourceNames).
func (s *podSpawner) resolveOwner(ctx context.Context) error {
	if s.cfg.OwnerDeployment == "" {
		return nil
	}
	dep, err := s.client.AppsV1().Deployments(s.cfg.Namespace).Get(ctx, s.cfg.OwnerDeployment, metav1.GetOptions{})
	if err != nil {
		return err
	}
	s.owner = &metav1.OwnerReference{
		APIVersion: "apps/v1",
		Kind:       "Deployment",
		Name:       dep.Name,
		UID:        dep.UID,
		// Controller marks this as the pod's managing owner for tooling
		// ("Controlled By"); no other controller claims session pods, and
		// the Deployment controller only manages ReplicaSets, so nothing
		// competes. BlockOwnerDeletion stays unset: GC does not need it and
		// setting it would require finalizer permissions on the owner.
		Controller: ptr.To(true),
	}
	return nil
}

// Spawn creates the session pod: the demo's reference worker shape — no
// ambient k8s credentials, scratch on emptyDir, the configured requests —
// running the headless harness behind the worker adapter (W4's image).
// Model auth, as shipped (spec-chatops-gateway.md, amended 8/31): the
// worker talks to the install's own LiteLLM, in-namespace, with no per-pod
// credential at all — no Workload Identity. Direct Vertex via WI stays the
// target, and arming it is a policy change as well as an IAM one (the
// session egress fence encodes the shipped path).
//
// Its BUS credential is per session, and that is the change gke-labs#1270
// asked for. The pod runs as a no-RBAC ServiceAccount shared by every
// session and gets a projected token bound to itself; the callout reads the
// pod name the API server attests and mints grants for that session's
// subjects and no others. Two sessions running side by side hold different
// credentials, and neither holds a credential that speaks for the whole task
// plane -- the static `worker` user that did is retired, and what replaced it
// on the agent side is two narrower principals, neither of them reachable
// from a session pod.
func (s *podSpawner) Spawn(ctx context.Context, rec *SessionRecord, taskID, primer string, originSeq uint64, clusterView bool) (string, error) {
	created, err := s.client.CoreV1().Pods(s.cfg.Namespace).Create(ctx, s.sessionPodSpec(rec, taskID, primer, originSeq, false, clusterView), metav1.CreateOptions{})
	if err != nil {
		// AlreadyExists included: session names are minted per incarnation,
		// so a name collision means the mint raced a terminating predecessor
		// — surface it rather than adopt a pod that is about to vanish.
		return "", err
	}
	return created.Name, nil
}

// SpawnWarm creates a warm pod: Spawn's pod for a session-routed, reused
// session named name, through the same create (so the gateway pod admission
// policy holds it to the same shape), with these differences and no others:
//   - no task, context, correlation, conversation or primer annotation, and
//     no TASK_ID or origin sequence: it has no task yet;
//   - the warm mark (annoWarm), and lib.EnvSessionWarm with the idle bound
//     (warmRecycleAge) after which its adapter exits unclaimed;
//   - a readiness probe that passes once its task watcher is live;
//   - an activeDeadlineSeconds of warmPodLifetime: the recycle age plus the
//     lifetime a fresh reused pod gets, so a pod claimed at the end of its
//     warm window still has a fresh pod's whole life ahead of it.
//
// The bus identity is the name, exactly as for a fresh spawn: the projected
// token is bound to this pod, the callout grants this name's subjects, and a
// task reaches it only with a capability whose delegate is this name.
func (s *podSpawner) SpawnWarm(ctx context.Context, name string) error {
	rec := &SessionRecord{BusSession: name, Addressee: name, Profile: sessionProfile, SessionRouted: true}
	pod := s.sessionPodSpec(rec, "", "", 0, true, s.cfg.SessionClusterView)
	pod.Annotations[annoWarmShape] = s.warmShape()
	_, err := s.client.CoreV1().Pods(s.cfg.Namespace).Create(ctx, pod, metav1.CreateOptions{})
	return err
}

// warmShape is the digest annoWarmShape carries: the warm pod spec this
// gateway would create now, under a placeholder name.
func (s *podSpawner) warmShape() string {
	rec := &SessionRecord{BusSession: warmShapeName, Addressee: warmShapeName, Profile: sessionProfile, SessionRouted: true}
	spec, err := json.Marshal(s.sessionPodSpec(rec, "", "", 0, true, s.cfg.SessionClusterView).Spec)
	if err != nil {
		// A PodSpec always marshals; an empty stamp matches no pod, so the
		// failure is a pool that spawns cold rather than one that claims a
		// pod of unknown shape.
		return ""
	}
	sum := sha256.Sum256(spec)
	return hex.EncodeToString(sum[:])[:warmShapeLength]
}

// warmPodLifetime is a warm pod's activeDeadlineSeconds: its unclaimed
// window plus the life a reused pod spawned fresh at the claim would get.
func warmPodLifetime(cfg *Config) time.Duration {
	return warmRecycleAge + podLifetime(cfg, true)
}

// sessionPodSpec is the session pod Spawn and SpawnWarm create; warm builds
// the warm shape SpawnWarm describes, and clusterView arms the temporary
// cluster view when Config.SessionClusterView is also enabled.
func (s *podSpawner) sessionPodSpec(rec *SessionRecord, taskID, primer string, originSeq uint64, warm, clusterView bool) *corev1.Pod {
	name := rec.BusSession
	// The gateway Deployment owns its sessions: when it goes — the CR's
	// deletion, or any other — Kubernetes GC reaps the pods it
	// spawned, closing the orphaned-session window without an operator
	// exception to the IsControlledBy refusal. Empty on playground installs
	// that never configured an owner.
	var owners []metav1.OwnerReference
	if s.owner != nil {
		owners = []metav1.OwnerReference{*s.owner}
	}
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:            name,
			Namespace:       s.cfg.Namespace,
			OwnerReferences: owners,
			Labels: map[string]string{
				labelPartOf: partOfValue,
				labelRole:   sessionRole,
			},
			Annotations: map[string]string{
				annoTask:    taskID,
				annoContext: rec.ContextID,
				annoCorr:    activeCorrelation(rec),
				annoAddr:    rec.Addressee,
				annoConvo:   rec.Key,
				// The rehydration primer, mounted for the worker as a file
				// (primerVolume); bounded well under the object annotation
				// budget.
				annoPrimer:         truncateRunes(primer, primerCap),
				annoBusTransport:   s.busTransport(),
				annoSessionHarness: s.sessionHarness(),
			},
		},
		Spec: corev1.PodSpec{
			ImagePullSecrets: sessionImagePullRefs(s.cfg.ImagePullRefs),
			RestartPolicy:    corev1.RestartPolicyNever,
			// ndots:3, so the broker and kube-api proxy URLs (4 dots) are
			// asked as written first: 2 DNS queries, not up to 14 (#5590).
			DNSConfig: &corev1.PodDNSConfig{
				Options: []corev1.PodDNSConfigOption{{Name: resolverNdotsOption, Value: ptr.To(sessionPodNdots)}},
			},
			// The session ServiceAccount, which holds no RBAC at all: it
			// exists so the kubelet can mint the bus token below against an
			// identity the callout's map is keyed on.
			ServiceAccountName: s.cfg.SessionServiceAccount,
			// Still false, and now more load-bearing than before. Automount
			// would add a SECOND token to the pod — default-audience, not
			// pod-bound, and usable against the API server. The projected
			// volume(s) below are the only credentials a session gets: the
			// bus token always, and under the cluster view, the credential
			// broker's session-audience token too — both audience-bound,
			// neither usable against the API server.
			AutomountServiceAccountToken: ptr.To(false),
			// The adapter's deadline sits below this by construction (its
			// contract, and podDeadlineGrace's comment): a healthy adapter
			// always publishes the terminal and exits first, so this fires
			// only for a wedged adapter — the one end Session lifecycle
			// used to name as unowned. A reused pod serves many tasks, so
			// its bound is the session's maximum lifetime instead
			// (podLifetime), with the reap scan's overdue check bounding
			// each task inside it.
			ActiveDeadlineSeconds: ptr.To(int64(podLifetime(s.cfg, s.cfg.reusePod(rec)) / time.Second)),
			SecurityContext: &corev1.PodSecurityContext{
				RunAsNonRoot:   ptr.To(true),
				RunAsUser:      ptr.To(int64(workerRunAsUser)),
				SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
			},
			Containers: []corev1.Container{{
				Name:  workerContainer,
				Image: s.cfg.WorkerImage,
				Env: []corev1.EnvVar{
					// The worker env contract (launch-card constants):
					// TASK_ID/PROFILE/NATS_URL. PROFILE names the
					// AgentProfile — the addressee is the bus session name,
					// which is not a profile. No bus credential rides here any
					// more: it is the projected token mounted below, which is
					// the whole of gke-labs#1270.
					{Name: envTaskID, Value: taskID},
					{Name: "PROFILE", Value: rec.Profile},
					{Name: "NATS_URL", Value: s.cfg.NATSURL},
					{Name: "A2A_SESSION", Value: rec.BusSession},
					{Name: lib.EnvPrimerFile, Value: primerMountPath + "/" + primerFileName},
					{Name: lib.EnvDelegateTool, Value: s.delegateToolEnv(rec, taskID)},
					// The pod's own name, from the kubelet rather than from
					// us. It equals A2A_SESSION by construction above, and
					// the adapter checks that rather than trusting either:
					// the callout derives this session's grants from the pod
					// name the API server attested, so a client that pinned
					// its inbox to the other name would hang on every reply.
					{Name: lib.EnvPodName, ValueFrom: &corev1.EnvVarSource{
						FieldRef: &corev1.ObjectFieldSelector{FieldPath: "metadata.name"},
					}},
					// The adapter's half of the deadline contract, rendered
					// from the same config the pod deadline above is sized
					// from — one number, two enforcement layers, no drift.
					{Name: "A2A_TASK_DEADLINE_SECONDS", Value: strconv.Itoa(int(s.cfg.TaskDeadline / time.Second))},
					// Which message on this task's `…in` subject is the
					// submission. Always set, including when we do not know:
					// the worker has to tell "spawned by something that never
					// says" from "spawned by something that says it could not
					// tell". Both of those fall back to scanning the subject,
					// so the distinction does not change what the worker does
					// - it changes what it can say about it. The sentinel is
					// a spawner admitting a gap; absence is a spawner too old
					// to have one, and only the second is unremarkable
					// (lib.EnvOriginSeq).
					{Name: lib.EnvOriginSeq, Value: originSeqValue(originSeq)},
					// The capability contract's two halves, rendered the same
					// way and for the same reason.
					//
					// Scope, because the gateway MINTS under its resolved
					// AuthorityScope and the executor CHECKS against its own:
					// they are compared, not merely both present, so a session
					// pod left to default would derive `namespace/-` — the
					// scope that contains nothing — and refuse every task with
					// a message that reads like a capability bug rather than a
					// missing variable. It cannot derive the real one either:
					// no POD_NAMESPACE rides here, deliberately, because the
					// value that has to match is the gateway's resolved
					// setting and not whatever namespace the pod landed in.
					//
					// Required, because a mixed-version install needs both
					// halves relaxed together. One switch on the gateway
					// Deployment arms or relaxes the executor too, so there is
					// no state where the gateway mints nothing and the
					// executor insists on a capability.
					{Name: "A2A_AUTHORITY_SCOPE", Value: string(s.cfg.AuthorityScope)},
					{Name: "A2A_CAPABILITY_REQUIRED", Value: strconv.FormatBool(!s.cfg.CapabilityOptional)},
				},
				Resources: s.workerResources(),
				VolumeMounts: []corev1.VolumeMount{
					{Name: "scratch", MountPath: "/scratch"},
					{Name: "bus-token", MountPath: path.Dir(lib.BusTokenPath), ReadOnly: true},
					{Name: primerVolume, MountPath: primerMountPath, ReadOnly: true},
				},
				SecurityContext: &corev1.SecurityContext{
					AllowPrivilegeEscalation: ptr.To(false),
					Capabilities:             &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}},
					SeccompProfile:           &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
				},
			}},
			Volumes: []corev1.Volume{
				{
					Name:         "scratch",
					VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{SizeLimit: ptr.To(resource.MustParse(workerScratchSizeLimit))}},
				},
				// The transcript primer, read by the worker before its
				// first turn (lib.EnvPrimerFile). The annotation is the
				// pod's own, so the file is written once at start and the
				// kubelet needs no API access to produce it.
				{
					Name: primerVolume,
					VolumeSource: corev1.VolumeSource{DownwardAPI: &corev1.DownwardAPIVolumeSource{
						Items: []corev1.DownwardAPIVolumeFile{{
							Path:     primerFileName,
							FieldRef: &corev1.ObjectFieldSelector{FieldPath: "metadata.annotations['" + annoPrimer + "']"},
						}},
					}},
				},
				// The bus credential, as a pod-bound token rather than a
				// shared password.
				//
				// Being a file is NOT what fixes gke-labs#1270, and reading
				// it that way would be a false sense of safety: the harness
				// runs at the same UID in the same pod, so it can read this
				// file as easily as it could read /proc/1/environ. What
				// changes is what the credential is worth. It is
				// audience-bound, so it is not a cluster credential; it is
				// bound by the kubelet to this pod, so the callout can tell
				// this session from the one beside it on the same account;
				// and the grants minted from it cover this session's own
				// subjects and nothing else. A harness that reads it holds
				// exactly the authority it already had by being the session.
				// The shared `worker` password it replaces spoke for the
				// whole task plane.
				{
					Name: "bus-token",
					VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{
						Sources: []corev1.VolumeProjection{{
							ServiceAccountToken: &corev1.ServiceAccountTokenProjection{
								Audience:          lib.BusTokenAudience,
								ExpirationSeconds: ptr.To(int64(busTokenExpirationSeconds)),
								Path:              path.Base(lib.BusTokenPath),
							},
						}},
					}},
				},
			},
		},
	}
	if s.cfg.SessionRuntimeClass != "" {
		pod.Spec.RuntimeClassName = ptr.To(s.cfg.SessionRuntimeClass)
	}
	// The bus's CA, from the ConfigMap the gateway mounts it from, at the
	// same path, so the worker's lib.TLSOptions trusts what the gateway does.
	// The URL above is tls:// on a rendered install, and without the CA the
	// worker cannot verify the bus and connects to nothing.
	if s.cfg.NATSCAFile != "" && s.cfg.NATSCAConfigMap != "" {
		c := &pod.Spec.Containers[0]
		c.Env = append(c.Env, corev1.EnvVar{Name: lib.EnvNATSCAFile, Value: s.cfg.NATSCAFile})
		c.VolumeMounts = append(c.VolumeMounts, corev1.VolumeMount{Name: natsCAVolume, MountPath: path.Dir(s.cfg.NATSCAFile), ReadOnly: true})
		pod.Spec.Volumes = append(pod.Spec.Volumes, corev1.Volume{
			Name: natsCAVolume,
			VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
				LocalObjectReference: corev1.LocalObjectReference{Name: s.cfg.NATSCAConfigMap},
				Items:                []corev1.KeyToPath{{Key: path.Base(s.cfg.NATSCAFile), Path: path.Base(s.cfg.NATSCAFile)}},
			}},
		})
	}
	if s.cfg.reusePod(rec) {
		pod.Annotations[annoReuse] = reuseValue
		c := &pod.Spec.Containers[0]
		c.Env = append(c.Env, corev1.EnvVar{Name: lib.EnvSessionReuse, Value: reuseValue})
	}
	// The harness, and the isolation waiver rendered empty on every session
	// pod: pod env overrides the image's ENV, so a worker image can't set
	// the waiver. The harness is added only when the install names one;
	// unset is the worker's default, core-agent. core-agent needs no waiver;
	// it stays empty so an image can't waive Antigravity's.
	{
		c := &pod.Spec.Containers[0]
		// Checked again here for a Config built without FromEnv.
		if h := s.cfg.SessionHarness; h != "" && sessionHarnesses[h] {
			c.Env = append(c.Env, corev1.EnvVar{Name: lib.EnvHarness, Value: h})
		}
		c.Env = append(c.Env, corev1.EnvVar{Name: envHarnessUnisolated, Value: ""})
	}
	if s.cfg.SessionClusterView && clusterView {
		c := &pod.Spec.Containers[0]
		c.Env = append(c.Env,
			corev1.EnvVar{Name: "CREDENTIAL_PROXY_URL", Value: s.cfg.CredentialProxyURL},
			corev1.EnvVar{Name: "CREDENTIAL_PROXY_TOKEN_FILE", Value: credentialProxyTokenMountPath + "/" + credentialProxyTokenFile},
			corev1.EnvVar{Name: "HERMES_HOME", Value: sessionHermesHome},
			corev1.EnvVar{Name: lib.EnvClusterView, Value: "true"},
		)
		if s.cfg.CredentialProxyExecURL != "" {
			c.Env = append(c.Env, corev1.EnvVar{Name: "CREDENTIAL_PROXY_EXEC_URL", Value: s.cfg.CredentialProxyExecURL})
		}
		if s.cfg.UniverseDomain != "" {
			c.Env = append(c.Env, corev1.EnvVar{Name: envGoogleCloudUniverseDomain, Value: s.cfg.UniverseDomain})
		}
		c.VolumeMounts = append(c.VolumeMounts, corev1.VolumeMount{Name: credentialProxyTokenVolume, MountPath: credentialProxyTokenMountPath, ReadOnly: true})
		// Where the worker writes a turn's credential for the broker when
		// the turn's submission carries one (#5624), on tmpfs so it never
		// reaches the node's disk. The worker names the file to that turn's
		// harness only; a turn without one sees no such variable and no
		// file. Only with the view: without it the pod has no broker.
		c.Env = append(c.Env, corev1.EnvVar{Name: envTurnCredentialFile, Value: turnCredentialMountPath + "/" + turnCredentialFile})
		c.VolumeMounts = append(c.VolumeMounts, corev1.VolumeMount{Name: turnCredentialVolume, MountPath: turnCredentialMountPath})
		pod.Spec.Volumes = append(pod.Spec.Volumes, corev1.Volume{
			Name: turnCredentialVolume,
			VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{
				Medium: corev1.StorageMediumMemory, SizeLimit: ptr.To(resource.MustParse(turnCredentialSizeLimit)),
			}},
		})
		pod.Spec.Volumes = append(pod.Spec.Volumes, corev1.Volume{
			Name: credentialProxyTokenVolume,
			VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{
				DefaultMode: ptr.To(int32(credentialProxyTokenMode)),
				Sources: []corev1.VolumeProjection{{ServiceAccountToken: &corev1.ServiceAccountTokenProjection{
					Audience:          credentialProxySessionAudience,
					ExpirationSeconds: ptr.To(int64(credentialProxyTokenExpirationSeconds)),
					Path:              credentialProxyTokenFile,
				}}},
			}},
		})
		if s.cfg.KubeProxyURL != "" {
			c.Env = append(c.Env, corev1.EnvVar{Name: "KUBE_PROXY_URL", Value: s.cfg.KubeProxyURL})
			if s.cfg.KubeProxyHostContext != "" {
				c.Env = append(c.Env, corev1.EnvVar{Name: "KUBE_PROXY_HOST_CONTEXT", Value: s.cfg.KubeProxyHostContext})
			}
			if s.cfg.KubeProxyMode != "" {
				c.Env = append(c.Env, corev1.EnvVar{Name: "KUBE_PROXY_MODE", Value: s.cfg.KubeProxyMode})
			}
			// The kubectl admission's tier (a2a/Dockerfile.worker runs the
			// admission only when KUBE_PROXY_URL is set), always named: the
			// wrapper skips the admission for every command only on a tier it
			// is told, and the admission reads unset as the default tier
			// anyway. Checked again here for a Config built without FromEnv.
			tier := kubectlCostTier(s.cfg.KubectlCostTier)
			if tier == "" {
				tier = defaultKubectlCostTier
			}
			c.Env = append(c.Env, corev1.EnvVar{Name: envKubectlCostTier, Value: tier})
			// The container's own memory limit, for the admission to charge
			// against (#8100). Under gVisor the guard can't read it from the
			// cgroup (its v1 limit is the sandbox's whole memory), and without
			// it the admission held every read to a fail-closed figure below
			// the pod's real limit. The Downward API gives the figure the pod
			// actually runs with, an override or an Autopilot rewrite included.
			c.Env = append(c.Env, corev1.EnvVar{Name: envSandboxMemoryLimitBytes, ValueFrom: &corev1.EnvVarSource{
				ResourceFieldRef: &corev1.ResourceFieldSelector{ContainerName: c.Name, Resource: string(corev1.ResourceLimitsMemory)},
			}})
		}
		if s.cfg.KubeProxyCAConfigMap != "" {
			c.Env = append(c.Env, corev1.EnvVar{Name: "KUBE_PROXY_CA_FILE", Value: kubeProxyCAMountPath + "/" + kubeProxyCAFile})
			c.VolumeMounts = append(c.VolumeMounts, corev1.VolumeMount{Name: kubeProxyCAVolume, MountPath: kubeProxyCAMountPath, ReadOnly: true})
			pod.Spec.Volumes = append(pod.Spec.Volumes, corev1.Volume{
				Name: kubeProxyCAVolume,
				VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
					LocalObjectReference: corev1.LocalObjectReference{Name: s.cfg.KubeProxyCAConfigMap},
					Items:                []corev1.KeyToPath{{Key: kubeProxyCAFile, Path: kubeProxyCAFile}},
				}},
			})
		}
	}
	// Every variable the container takes from a Secret is named to the
	// worker, which withholds it from the processes a turn's tools start.
	pod.Spec.Containers[0].Env = withToolWithheldList(pod.Spec.Containers[0].Env)
	if warm {
		makeWarm(pod, s.cfg)
	}
	return pod
}

// makeWarm turns Spawn's pod into the warm shape (SpawnWarm).
func makeWarm(pod *corev1.Pod, cfg *Config) {
	for _, k := range []string{annoTask, annoContext, annoCorr, annoConvo, annoPrimer} {
		delete(pod.Annotations, k)
	}
	pod.Annotations[annoWarm] = warmValue
	pod.Spec.ActiveDeadlineSeconds = ptr.To(int64(warmPodLifetime(cfg) / time.Second))
	c := &pod.Spec.Containers[0]
	env := c.Env[:0]
	for _, e := range c.Env {
		if e.Name != envTaskID && e.Name != lib.EnvOriginSeq {
			env = append(env, e)
		}
	}
	c.Env = append(env,
		corev1.EnvVar{Name: lib.EnvSessionWarm, Value: warmValue},
		corev1.EnvVar{Name: lib.EnvSessionWarmIdleSeconds, Value: strconv.Itoa(int(warmRecycleAge / time.Second))},
	)
	c.ReadinessProbe = &corev1.Probe{
		ProbeHandler: corev1.ProbeHandler{Exec: &corev1.ExecAction{
			Command: []string{workerAdapterPath, lib.SessionWarmReadyCommand},
		}},
		PeriodSeconds:  warmReadinessPeriodSeconds,
		TimeoutSeconds: lib.SessionWarmReadyWaitSeconds + warmReadinessTimeoutMargin,
	}
}

func sessionImagePullRefs(names []string) []corev1.LocalObjectReference {
	if len(names) == 0 {
		return nil
	}
	refs := make([]corev1.LocalObjectReference, 0, len(names))
	for _, name := range names {
		refs = append(refs, corev1.LocalObjectReference{Name: name})
	}
	return refs
}

func (s *podSpawner) Delete(ctx context.Context, podName string) error {
	err := s.client.CoreV1().Pods(s.cfg.Namespace).Delete(ctx, podName, metav1.DeleteOptions{})
	if apierrors.IsNotFound(err) {
		return nil
	}
	return err
}

// reusePod reports whether a pod spawned for rec serves every turn of its
// conversation: reuse is on and the conversation is on the session route.
// A one-shot Delegate from a fixed-route conversation is not: the next plain
// ask goes back to the fixed addressee, nothing would ever route to the pod
// again, and a pod that did not exit after its task would idle until the
// reap.
func (c *Config) reusePod(rec *SessionRecord) bool {
	return c.SessionReuse && rec.SessionRouted
}

// podLifetime is a session pod's activeDeadlineSeconds: the task deadline
// plus its grace for a pod that serves one task, and the session's maximum
// lifetime for one that serves its conversation (never less than a task's
// own bound, whatever the config says).
func podLifetime(cfg *Config, reuse bool) time.Duration {
	one := cfg.TaskDeadline + podDeadlineGrace
	if !reuse {
		return one
	}
	lifetime := cfg.SessionMaxLifetime
	if lifetime <= 0 {
		lifetime = defaultSessionMaxLifetime
	}
	return max(lifetime, cfg.TaskDeadline+2*podDeadlineGrace)
}

// delegateToolEnv is the pod's delegate tool setting. A one-task pod gets
// the setting for the task it is started for (delegateToolFor). A reused pod
// runs human turns and wakes alike, so it gets the tool, and its adapter
// turns it off for each wake the gateway didn't let delegate again, from the
// submission's own authority block (workeradapter.delegateOffForTask): the
// wake's `via`, without `delegate: true`.
func (s *podSpawner) delegateToolEnv(rec *SessionRecord, taskID string) string {
	if s.cfg.reusePod(rec) {
		return delegateToolOn
	}
	return delegateToolFor(rec, taskID)
}

func (s *podSpawner) PodStarted(ctx context.Context, podName string) (time.Time, error) {
	p, err := s.client.CoreV1().Pods(s.cfg.Namespace).Get(ctx, podName, metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		return time.Time{}, nil
	}
	if err != nil {
		return time.Time{}, err
	}
	if p.Status.StartTime == nil {
		return time.Time{}, nil
	}
	return p.Status.StartTime.Time, nil
}

// SessionPodUID is the UID of a running session pod, for the session turn
// credential the gateway binds to it (sessionTurnCredential).
func (s *podSpawner) SessionPodUID(ctx context.Context, podName string) (string, error) {
	p, err := s.client.CoreV1().Pods(s.cfg.Namespace).Get(ctx, podName, metav1.GetOptions{})
	if err != nil {
		return "", err
	}
	return sessionPodUID(p)
}

// errSessionPodNotYet marks a session pod that may yet run: Pending, or not
// given its UID. A pod asking for its turn's credential can be ahead of the
// kubelet's status write.
var errSessionPodNotYet = errors.New("the session pod is not running yet")

// errSessionPodGone marks a pod that will never be a running session pod:
// not one, being deleted, or finished.
var errSessionPodGone = errors.New("the pod is not a live session pod")

// sessionPodUID is SessionPodUID's judgement on a pod already read: the UID
// of a session pod (the role label spawn.go stamps) that is running and not
// being deleted, else an error.
func sessionPodUID(p *corev1.Pod) (string, error) {
	switch {
	case p.Labels[labelRole] != sessionRole:
		return "", fmt.Errorf("pod %s is not a session pod: %w", p.Name, errSessionPodGone)
	case p.DeletionTimestamp != nil:
		return "", fmt.Errorf("pod %s is being deleted: %w", p.Name, errSessionPodGone)
	case p.Status.Phase == corev1.PodPending || p.Status.Phase == "":
		return "", fmt.Errorf("pod %s is not running yet (%q): %w", p.Name, p.Status.Phase, errSessionPodNotYet)
	case p.Status.Phase != corev1.PodRunning:
		return "", fmt.Errorf("pod %s is not running (%s): %w", p.Name, p.Status.Phase, errSessionPodGone)
	case p.UID == "":
		return "", fmt.Errorf("pod %s has no UID: %w", p.Name, errSessionPodNotYet)
	}
	return string(p.UID), nil
}

// Reusable reads the pod itself rather than the session record: only the API
// knows whether the worker has exited or the kubelet is about to end it.
// Running only, not Pending: a pod that has not started yet has no task
// behind it to have proved it can, and the heal that released its first task
// may have done so because it never will.
func (s *podSpawner) Reusable(ctx context.Context, podName string, wantClusterView bool) (bool, error) {
	p, err := s.client.CoreV1().Pods(s.cfg.Namespace).Get(ctx, podName, metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return podReusable(p, s.busTransport(), s.cfg.SessionRuntimeClass, s.sessionHarness(), s.cfg.TaskDeadline, wantClusterView, time.Now()), nil
}

// sessionHarness is the harness this gateway's session pods run, the stamp
// annoSessionHarness carries: the install's named one when the gateway
// spawns for it, else the worker's default, core-agent.
func (s *podSpawner) sessionHarness() string {
	if h := s.cfg.SessionHarness; h != "" && sessionHarnesses[h] {
		return h
	}
	return string(persona.CoreAgent)
}

// podHarness is the harness a session pod's stamp names (annoSessionHarness).
// A pod with no stamp is from before there was one, when every session pod
// ran claude-code.
func podHarness(p *corev1.Pod) string {
	if h := p.Annotations[annoSessionHarness]; h != "" {
		return h
	}
	return string(persona.ClaudeCode)
}

// busTransport is the stamp annoBusTransport carries: a digest of the NATS
// URL and the CA file path the spawner hands a pod, which is what changes when
// the bus moves to TLS. The exec tier's address joins it when the spawner
// hands a pod one: a pod spawned with another address, or none, would keep
// sending commands where the tier no longer is, or past it. A spawner that
// hands none keeps the stamp its pods already carry.
func (s *podSpawner) busTransport() string {
	stamped := s.cfg.NATSURL + "\n" + s.cfg.NATSCAFile
	if s.cfg.SessionClusterView && s.cfg.CredentialProxyExecURL != "" {
		stamped += "\n" + s.cfg.CredentialProxyExecURL
	}
	sum := sha256.Sum256([]byte(stamped))
	return hex.EncodeToString(sum[:])[:busTransportLength]
}

// podHasClusterView reports whether p carries the temporary session cluster
// view: A2A_CLUSTER_VIEW=true, broker/kube-proxy URL env vars, or a projected
// token for credentialProxySessionAudience. Inspecting the pod spec itself
// catches pods spawned by older gateways as well as current ones.
func podHasClusterView(p *corev1.Pod) bool {
	for _, c := range p.Spec.Containers {
		for _, e := range c.Env {
			if (e.Name == lib.EnvClusterView && e.Value == envClusterViewTrue) ||
				e.Name == envCredentialProxyURL || e.Name == envKubeProxyURL {
				return true
			}
		}
	}
	for _, v := range p.Spec.Volumes {
		if v.Projected == nil {
			continue
		}
		for _, src := range v.Projected.Sources {
			if src.ServiceAccountToken != nil && src.ServiceAccountToken.Audience == credentialProxySessionAudience {
				return true
			}
		}
	}
	return false
}

// podReusable is Reusable's judgement on a pod already read. The runtimeClass
// check ensures an existing pod spawned on another runtime (for example an
// unsandboxed pre-upgrade pod after gVisor is enabled) is never reused. The
// cluster-view check ensures a pod carrying broker/kube-proxy credentials is
// never reused for a turn that is not permitted them (and vice versa). The
// lifetime check keeps a task off a pod the kubelet will end before the task's
// own bound: the pod's age plus the task deadline and twice its grace (the
// overdue check's point and a margin past it) has to fit in what is left.
func podReusable(p *corev1.Pod, transport, runtimeClass, harness string, taskDeadline time.Duration, wantClusterView bool, now time.Time) bool {
	if p.Annotations[annoReuse] != reuseValue || p.DeletionTimestamp != nil || p.Status.Phase != corev1.PodRunning {
		return false
	}
	if p.Annotations[annoBusTransport] != transport {
		return false
	}
	if ptr.Deref(p.Spec.RuntimeClassName, "") != runtimeClass {
		return false
	}
	if podHarness(p) != harness {
		return false
	}
	if podHasClusterView(p) != wantClusterView {
		return false
	}
	running := false
	for _, cs := range p.Status.ContainerStatuses {
		if cs.Name == workerContainer {
			running = cs.State.Running != nil
		}
	}
	if !running {
		return false
	}
	if p.Spec.ActiveDeadlineSeconds != nil && p.Status.StartTime != nil {
		end := p.Status.StartTime.Add(time.Duration(*p.Spec.ActiveDeadlineSeconds) * time.Second)
		if now.Add(taskDeadline + 2*podDeadlineGrace).After(end) {
			return false
		}
	}
	return true
}

// SessionPods reads the k8s API rather than the gateway's own registry: the
// API is authoritative, survives a gateway restart, and sees orphans the
// registry has forgotten. Terminal pods are sweep's inventory, not load, so
// they're not listed, which matches what a `pods` ResourceQuota counts, the
// layer that backstops the cap.
//
// A pod being deleted isn't listed either, though the quota still counts it
// until it's gone: its slot is already freeing, and the cap's eviction
// can't choose it, so counting it would evict some other conversation's
// live pod for a slot nobody needs. The overlap while it terminates is the
// one a successful eviction already leaves, which the quota headroom absorbs.
func (s *podSpawner) SessionPods(ctx context.Context) ([]sessionPod, error) {
	pods, err := s.client.CoreV1().Pods(s.cfg.Namespace).List(ctx, metav1.ListOptions{
		LabelSelector: fmt.Sprintf("%s=%s,%s=%s", labelPartOf, partOfValue, labelRole, sessionRole),
	})
	if err != nil {
		return nil, err
	}
	var out []sessionPod
	for _, p := range pods.Items {
		if p.Status.Phase == corev1.PodSucceeded || p.Status.Phase == corev1.PodFailed || p.DeletionTimestamp != nil {
			continue
		}
		out = append(out, sessionPod{PodName: p.Name, SessionKey: p.Annotations[annoConvo], Reuse: p.Annotations[annoReuse] == reuseValue,
			Warm: p.Annotations[annoWarm] == warmValue})
	}
	return out, nil
}

func (s *podSpawner) TerminalOrphans(ctx context.Context) ([]orphanPod, error) {
	pods, err := s.client.CoreV1().Pods(s.cfg.Namespace).List(ctx, metav1.ListOptions{
		LabelSelector: fmt.Sprintf("%s=%s,%s=%s", labelPartOf, partOfValue, labelRole, sessionRole),
	})
	if err != nil {
		return nil, err
	}
	var out []orphanPod
	for _, p := range pods.Items {
		if p.Status.Phase != corev1.PodSucceeded && p.Status.Phase != corev1.PodFailed {
			continue
		}
		out = append(out, orphanPod{
			PodName:       p.Name,
			SessionKey:    p.Annotations[annoConvo],
			Addressee:     p.Annotations[annoAddr],
			TaskID:        p.Annotations[annoTask],
			ContextID:     p.Annotations[annoContext],
			CorrelationID: p.Annotations[annoCorr],
			Warm:          p.Annotations[annoWarm] == warmValue,
		})
	}
	return out, nil
}

func (s *podSpawner) WarmPods(ctx context.Context) ([]warmPod, error) {
	pods, err := s.client.CoreV1().Pods(s.cfg.Namespace).List(ctx, metav1.ListOptions{
		LabelSelector: fmt.Sprintf("%s=%s,%s=%s", labelPartOf, partOfValue, labelRole, sessionRole),
	})
	if err != nil {
		return nil, err
	}
	now := time.Now()
	shape := s.warmShape()
	var out []warmPod
	for i := range pods.Items {
		p := &pods.Items[i]
		if p.Annotations[annoWarm] != warmValue {
			continue
		}
		out = append(out, warmPod{
			Name:    p.Name,
			Created: p.CreationTimestamp.Time,
			Ready:   podReusable(p, s.busTransport(), s.cfg.SessionRuntimeClass, s.sessionHarness(), s.cfg.TaskDeadline, s.cfg.SessionClusterView, now) && podReady(p),
			Gone:    p.Status.Phase == corev1.PodSucceeded || p.Status.Phase == corev1.PodFailed || p.DeletionTimestamp != nil,
			// The harness stamp is metadata, not spec, so warmShape doesn't
			// see it: a warm pod running another harness is not current, and
			// the pool replaces it rather than holding a slot it can't use.
			Current: shape != "" && p.Annotations[annoWarmShape] == shape && podHarness(p) == s.sessionHarness(),
		})
	}
	return out, nil
}

// podReady reports the pod's Ready condition: for a warm pod, its readiness
// probe has seen the task watcher live.
func podReady(p *corev1.Pod) bool {
	for _, c := range p.Status.Conditions {
		if c.Type == corev1.PodReady {
			return c.Status == corev1.ConditionTrue
		}
	}
	return false
}

// refuseAtSessionCap is the usability half of the session-pod bound, checked
// before any route mutation that will need a fresh pod. At the cap the pods
// idle longest make room (evictIdleSessions): one, or over the cap the idle
// surplus too, and each conversation is told. With too few idle pods to get
// under the cap, a chat, console or inject turn waits in line for a slot
// with a queued notice (session_cap_queue.go); past the line's bounds, or
// from an A2A door, it is refused with a reply naming the count left - never
// dropped. replacing marks a turn that retires its previous incarnation in
// the same breath: the doomed pod is usually still live at count time, so
// it hands its slot to its successor rather than double-counting - and if
// it already went terminal or is already being deleted (SessionPods lists
// neither), the extra slot is a transient overshoot the quota headroom
// absorbs.
//
// The count-then-create race: conversations run on distinct queue workers,
// so every turn in flight inside the count-to-create window used to pass this
// check together. A burst of 10 on top of 9 live pods left 19 against a cap
// of 10 (#6033, measured for #2371), well past the quota's few pods of
// margin. So the check is serialized (capCheck), and a slot granted here counts
// as live until ensureSessionPod's spawn returns (capHolds), or for at most
// sessionCapHoldTTL. Only the leader replica takes turns, so one process's
// check is enough. The namespace ResourceQuota stays the hard bound against a
// gateway that has stopped honoring its own cap.
func (g *Gateway) refuseAtSessionCap(ctx context.Context, rec *SessionRecord, replacing bool) bool {
	// SessionRouted persists in the KV record; the spawner is a setting. A
	// W4 rollback leaves session-routed records this check still reaches -
	// with nothing to cap, let the turn degrade the way it always did
	// (publish toward an addressee nothing owns) rather than panic.
	if g.spawner == nil {
		return false
	}
	// One check at a time (#6033): concurrent conversations at the cap each
	// counted the same live pods and all passed, leaving the gateway well
	// over its cap. The count includes slots granted but not yet created.
	// The wait for the check honours ctx, so a turn that waited out its
	// budget is told so rather than failing later, and the chat posts the
	// check makes (eviction notices, the refusal) go out after it ends, so a
	// slow chat backend doesn't hold up every other conversation.
	//
	// At the cap with nothing to evict, a turn that may park (parksAtCap:
	// chat, console, inject) waits in line rather than being refused
	// (session_cap_queue.go): parked, it returns true
	// as a refusal does, its queued notice posted after the check. A fresh
	// arrival queues behind a line that is not empty, before any eviction,
	// so a slot that frees goes to the oldest waiter, whose retry comes
	// back through here as own. The other refusals are not parked; a
	// waiter's retry that meets one stays in line until its wait bound.
	var notices []capNotice
	var after []func()
	defer func() {
		for _, n := range notices {
			g.post(n.key, n.text)
		}
		for _, f := range after {
			f()
		}
	}()
	parked, parkable := parkableTurn(ctx)
	if !g.acquireCapCheck(ctx) {
		// A waiter is answered by capKeepOrGiveUp either way: kept, or
		// out of the line with its own give-up post.
		if own, _ := g.capDecision(rec.Key, false); own != nil {
			if g.capKeepOrGiveUp(own, &after) {
				markConsoleTurnParked(ctx)
			}
			return true
		}
		notices = append(notices, capNotice{rec.Key, "⚠️ not started: other conversations were starting session workers and this one waited too long — try again in a moment"})
		return true
	}
	defer g.releaseCapCheck()
	own, behind := g.capDecision(rec.Key, parkable)
	// The held slots before the pods: a slot is released only after its
	// pod exists, so a slot missing from this snapshot means its pod is in
	// the list read after it. The other order could miss a pod created and
	// released between the two reads; this one can only count a pod twice
	// for a moment, which errs on the safe side. One list serves the count,
	// the replaced pods and the eviction candidates.
	holds := g.capHoldSnapshot(rec.Key, time.Now())
	pods, err := g.sessionPods(ctx)
	if err != nil {
		// Proceeding blind would make the cap advisory exactly when the API
		// is misbehaving; say so instead of dropping the turn silently.
		g.log.Error("session cap: live count failed", "conversation", rec.Key, "err", err)
		if own != nil {
			if g.capKeepOrGiveUp(own, &after) {
				markConsoleTurnParked(ctx)
			}
			return true
		}
		notices = append(notices, capNotice{rec.Key, "⚠️ not started: can't count the running session workers right now — try again in a moment"})
		return true
	}
	live := liveSessionCount(pods, holds)
	limit := g.cfg.MaxSessions
	replaces := ""
	if replacing {
		limit++
		replaces = rec.PodName
	}
	// A turn replacing its own pod frees one as it takes one, so it need
	// not wait behind the line.
	if live < limit && (!behind || replacing) {
		g.holdCapSlot(rec.Key, replaces)
		if own != nil {
			after = append(after, g.capAdmit(own))
		}
		return false
	}
	// Full, but a pod at the cap may only be holding a conversation nobody
	// is in right now. Evicting the longest-idle ones makes room for one
	// that is; each conversation is told, and resumes cold with the primer.
	// Over the cap (after the cap is lowered, say), the idle surplus goes
	// too, so the count comes back to the cap rather than staying over it
	// one-for-one. A pod already being deleted is not listed
	// (SessionPods), so its freeing slot never costs another conversation
	// its pod.
	evicted := 0
	if !behind {
		evicted = g.evictIdleSessions(ctx, rec, pods, live-limit+1, func(key, text string) {
			notices = append(notices, capNotice{key, text})
		})
	}
	if !behind && live-evicted < limit {
		g.holdCapSlot(rec.Key, replaces)
		if own != nil {
			after = append(after, g.capAdmit(own))
		}
		return false
	}
	live -= evicted
	switch {
	case own != nil:
		// Kept, or out of the line with its own give-up post.
		if g.capKeepOrGiveUp(own, &after) {
			markConsoleTurnParked(ctx)
		}
		return true
	case parkable && g.capPark(rec.Key, parked, &after):
		markConsoleTurnParked(ctx)
		// An option click that waits in the line goes on as a turn once a
		// slot frees, so the adapter hears it now. Each refusal of this
		// check leaves the word to the turn's end, which says that the
		// click does not go on (handleInbound).
		optionClickVerdictFrom(ctx).settle(true)
		return true
	}
	g.log.Warn("session cap: delegation refused", "conversation", rec.Key, "live", live, "cap", g.cfg.MaxSessions)
	notices = append(notices, capNotice{rec.Key, sessionCapRefusal(live, g.cfg.MaxSessions)})
	return true
}

// liveSessionCount is the count the cap is checked against: the session pods
// listed, plus each granted slot whose pod isn't created yet, unless it
// replaces a pod still listed.
func liveSessionCount(pods []sessionPod, holds []capHold) int {
	running := make(map[string]bool, len(pods))
	for _, p := range pods {
		running[p.PodName] = true
	}
	live := len(pods)
	for _, h := range holds {
		if h.replaces == "" || !running[h.replaces] {
			live++
		}
	}
	return live
}

// sessionCapRefusal is the cap's refusal, naming live against the cap.
func sessionCapRefusal(live, limit int) string {
	workers := fmt.Sprintf("%d session workers are", live)
	if live == 1 {
		workers = "1 session worker is"
	}
	return fmt.Sprintf(
		"🚦 not started: %s already running (cap %d). Wait for one to finish or `stop` one you started; an operator can raise the cap (A2A_MAX_SESSIONS / spec.harness.tuning.maxSessions).",
		workers, limit)
}

// sessionCapHoldTTL is how long a slot refuseAtSessionCap granted counts
// against the cap before its pod exists. The slot is released as soon as the
// spawn returns, and again when the conversation's locked turn ends whatever
// happened in between (releaseCapHold); this bounds only what neither
// reaches, a panic.
const sessionCapHoldTTL = 2 * time.Minute

// capNotice is a chat post the cap check makes, sent after the check ends.
type capNotice struct{ key, text string }

// capHold is a slot granted to a conversation whose pod isn't created yet:
// when it was granted, and the pod it replaces, if the turn retires one.
type capHold struct {
	at       time.Time
	replaces string
}

// acquireCapCheck takes the one cap check at a time, or reports false when
// ctx ends first.
func (g *Gateway) acquireCapCheck(ctx context.Context) bool {
	g.initCap()
	select {
	case g.capCheck <- struct{}{}:
		return true
	case <-ctx.Done():
		return false
	}
}

func (g *Gateway) releaseCapCheck() { <-g.capCheck }

// capHoldSnapshot is the unexpired slots granted to conversations other
// than key (key's own is replaced by this check), pruning the expired. A
// replacing turn's slot isn't counted while the pod it replaces is still
// running: that pod is already in the count, and the slot is its
// successor's.
func (g *Gateway) capHoldSnapshot(key string, now time.Time) []capHold {
	g.capMu.Lock()
	defer g.capMu.Unlock()
	var out []capHold
	for k, h := range g.capHolds {
		switch {
		case now.Sub(h.at) > sessionCapHoldTTL:
			delete(g.capHolds, k)
		case k != key:
			out = append(out, h)
		}
	}
	return out
}

// holdCapSlot records key's granted slot.
func (g *Gateway) holdCapSlot(key, replaces string) {
	g.capMu.Lock()
	defer g.capMu.Unlock()
	if g.capHolds == nil {
		g.capHolds = map[string]capHold{}
	}
	g.capHolds[key] = capHold{at: time.Now(), replaces: replaces}
}

// releaseCapHold ends key's granted slot, if it has one. A slot whose spawn
// failed is free again, so the session-cap line is nudged.
func (g *Gateway) releaseCapHold(key string) {
	g.capMu.Lock()
	_, held := g.capHolds[key]
	delete(g.capHolds, key)
	g.capMu.Unlock()
	if held {
		g.kickCapQueue()
	}
}

// workerResources is the session pod's requests and limits: CPU and memory
// as the gateway was configured (Config.SessionResources, #2371), ephemeral
// storage fixed.
func (s *podSpawner) workerResources() corev1.ResourceRequirements {
	r := s.cfg.sessionResources()
	r.Requests[corev1.ResourceEphemeralStorage] = resource.MustParse(workerEphemeralStorageRequest)
	r.Limits[corev1.ResourceEphemeralStorage] = resource.MustParse(workerEphemeralStorageRequest)
	return r
}

// ensureSessionPod spawns (or rehydrates) the session's incarnation for a
// new task. Only called on session-addressed routes. turnClusterView is the
// pre-publish cluster-view decision for this turn; once buildRehydrationPrimer
// adds earlier turns' authors to SessionAuthors, ensureSessionPod re-checks
// clusterViewAllowed and can only narrow (never widen) the cluster view.
func (g *Gateway) ensureSessionPod(ctx context.Context, rec *SessionRecord, taskID string, originSeq uint64, turnClusterView bool) {
	// The cap's slot for this turn ends here whichever way it goes: a pod
	// created is listed by SessionPods (a direct list), one that failed
	// never will be.
	defer g.releaseCapHold(rec.Key)
	if rec.PodName != "" {
		return
	}
	primer, authors, unknown, since := g.buildRehydrationPrimer(ctx, rec, taskID)
	// The pod reads the earlier turns, so their people count for a
	// delegation from it, as the delegating turn's own do.
	rec.seedSessionAuthors(authors, unknown, since)
	sessionAuthors, sessionUnknown, _ := rec.sessionAuthorsOf()
	clusterView := turnClusterView && g.clusterViewAllowed(sessionAuthors, sessionUnknown)
	if pod := rec.warmClaim; pod != "" && pod == rec.BusSession {
		// A warm pod this turn claimed (claimOrMint) is already running and
		// takes the task off its own subjects; it only needs recording. The
		// claim is made only for a conversation with no earlier turn, so
		// there is no primer for it to have missed, and claimWarm only hands
		// out a cluster-view warm pod when clusterView is allowed.
		rec.warmClaim = ""
		if primer != "" {
			g.log.Warn("a claimed warm pod has no primer, and this turn built one", "session", rec.Key, "pod", pod, lib.LogKeyTask, taskID, correlationAttr(rec.correlationFor(taskID)))
		}
		rec.PodName = pod
		rec.PodReuse = true
		rec.PodClaimedAt = time.Now()
		rec.stampPodClusterView(g.cfg.SessionClusterView)
		g.log.Info("handed the conversation a warm session pod", "session", rec.Key, "pod", pod, lib.LogKeyTask, taskID, correlationAttr(rec.correlationFor(taskID)))
		return
	}
	podName, err := g.spawner.Spawn(ctx, rec, taskID, primer, originSeq, clusterView)
	if err != nil {
		g.log.Error("session pod spawn failed", "session", rec.Key, lib.LogKeyTask, taskID, correlationAttr(rec.correlationFor(taskID)), "err", err)
		// The task is already on the stream and no pod will ever run it.
		// Left alone it is invisible to Sweep (which watches pods) and
		// non-terminal for the whole retention window while the
		// conversation steers into it — so the supervisor rule applies
		// here exactly as at deletion: publish the terminal and let the
		// relay render it onto the rolling line, the same way it renders
		// Sweep's. `failed`, not `canceled`: nothing was stopped, the
		// executor never existed.
		if perr := g.publishSupervisorTerminal(ctx, rec.Addressee, taskID, rec.ContextID, activeCorrelation(rec),
			lib.StateFailed, "session pod could not be created; declared failed by its supervisor"); perr != nil {
			// The residue: the task publish just succeeded, so failing
			// here means the bus dropped between the two publishes. The
			// task stays non-terminal until the user's stop detaches it
			// and retirement completes the cancel.
			g.log.Error("spawn-failure supervisor terminal failed; task left non-terminal", lib.LogKeyTask, taskID, correlationAttr(rec.correlationFor(taskID)), "err", perr)
			g.post(rec.Key, "⚠️ the session worker could not be started and the task could not be closed — `stop` it, then try again")
		}
		return
	}
	rec.PodName = podName
	rec.PodReuse = g.cfg.reusePod(rec)
	rec.PodClaimedAt = time.Time{}
	rec.stampPodClusterView(clusterView)
	g.log.Info("spawned session pod", "session", rec.Key, "pod", podName, lib.LogKeyTask, taskID, correlationAttr(rec.correlationFor(taskID)), "reuse", rec.PodReuse, "clusterView", clusterView)
}

// sweepLoop is the gateway's half of the orphaned-task answer: it is the
// supervisor for sessions it spawned. A pod in a terminal phase whose task
// never emitted a final event gets a terminal event published by the
// gateway, then the pod is deleted. The state follows the supervisor rule:
// `failed` for an executor that died mid-work, `canceled` where the task
// had detached — a worker that exits or wedges after a `stop` reaches here
// routinely, and an unconditional `failed` would report broken for every
// task a user stopped. The synthesized event goes on the task's
// `…supervisor` subject, which only the gateway's grant reaches, so replay
// distinguishes "the worker said failed" from "the supervisor declared it
// dead" by where the bytes are rather than by what from says. (The
// dispatcher's janitor is the other half, for profile-addressed tasks —
// stage 3, and it inherits the token.)
func (g *Gateway) sweepLoop(ctx context.Context) {
	ticker := time.NewTicker(sweepInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			g.sweepOnce(ctx)
		}
	}
}

// isTaskNotFound reports whether a TasksGet failure means "no events yet"
// (the library's TaskNotFound A2AError) rather than the stream failing to
// answer. The supervisor paths may only proceed on the former.
func isTaskNotFound(err error) bool {
	var aerr *lib.A2AError
	return errors.As(err, &aerr) && aerr.Code == lib.CodeTaskNotFound
}

func (g *Gateway) sweepOnce(ctx context.Context) {
	ctx, cancel := context.WithTimeout(ctx, sweepPassTimeout)
	defer cancel()
	// The untracked pass, the warm claim drop and, with no pool, the warm
	// pod sweep run whatever the orphan list does: each lists for itself,
	// and an API blip there must not hold up the others. Deferred calls run
	// last first, so the pool-off sweep, which reads TASKS once per warm pod,
	// runs after the other two and can't spend the pass's time before them.
	defer g.sweepWarmPoolOff(ctx)
	defer g.sweepUntracked(ctx)
	defer g.sweepWarmClaims(ctx)
	orphans, err := g.spawner.TerminalOrphans(ctx)
	if err == nil {
		orphans, err = g.claimedOrphans(ctx, orphans)
	}
	if err != nil {
		g.log.Error("sweep: pod list failed", "err", err)
		return
	}
	for _, o := range orphans {
		if o.Warm && o.SessionKey == "" {
			// An unclaimed warm pod that exited at its idle bound, or died
			// before anything was sent to it: no task, no conversation.
			g.log.Info("sweep: deleting an unclaimed warm pod that ended", "pod", o.PodName)
			_ = g.spawner.Delete(ctx, o.PodName)
			continue
		}
		claimedWarm := o.Warm && o.SessionKey != ""
		if (o.TaskID == "" && !claimedWarm) || o.Addressee == "" {
			g.log.Warn("sweep: terminal pod without task annotations; deleting", "pod", o.PodName)
			_ = g.spawner.Delete(ctx, o.PodName)
			g.releaseIncarnation(ctx, o)
			continue
		}
		// The record says which task the pod was on when it died, and
		// whether a stop is on the stream for it (the history carries that
		// mark durably; ActiveTask may long since have moved on). A record
		// we cannot read right now is a reason to wait a cycle, not to
		// guess.
		var rec *SessionRecord
		if o.SessionKey != "" {
			rec, err = g.reg.Get(ctx, o.SessionKey)
			if err != nil {
				g.log.Error("sweep: record read failed; retrying next cycle", "session", o.SessionKey, "err", err)
				continue
			}
		}
		settled := true
		for _, t := range sweepTasks(o, rec) {
			if !g.sweepTask(ctx, o, rec, t) {
				settled = false
			}
		}
		if !settled {
			continue // keep the pod as evidence until every terminal lands
		}
		_ = g.spawner.Delete(ctx, o.PodName)
		g.releaseIncarnation(ctx, o)
		if claimedWarm {
			if err := g.reg.DropWarmClaim(ctx, o.PodName); err != nil {
				g.log.Warn("sweep: warm claim not dropped; the pool's pass drops it", "pod", o.PodName, "err", err)
			}
		}
	}
}

// sweepUntracked deletes live reused pods that their conversation no longer
// names. A retirement whose delete failed clears the record's PodName anyway
// (retireIncarnation), and before reuse the pod it left exited after its task
// and reached the terminal phase the sweep above watches. A reused pod waits
// for its next task instead, so nothing would route to it, reap it or sweep
// it, and it would hold its credential and a cap slot until its lifetime
// ends. The check runs under the conversation's lock, only tried, the way the
// cap eviction does it (evictSession): every spawn and record write for that
// conversation holds the lock, so a pod its record does not name there is
// untracked rather than one whose spawn is still being written down.
func (g *Gateway) sweepUntracked(ctx context.Context) {
	pods, err := g.sessionPods(ctx)
	if err != nil {
		g.log.Error("sweep: live pod list failed", "err", err)
		return
	}
	for _, p := range pods {
		if !p.Reuse || p.SessionKey == "" {
			continue
		}
		g.deleteIfUntracked(ctx, p)
	}
}

// deleteIfUntracked deletes one pod if its conversation's record, read under
// that conversation's lock, names it neither as its pod nor as the session of
// a task still running. It reports whether it did.
//
// The session counts as well as the pod because the two reach the store
// separately: startTaskWith writes the record with the new session and its
// task before ensureSessionPod spawns, and PodName lands only in the turn's
// final write. A record whose final write failed names the session, with the
// task running on that pod, and no PodName; deleting there would kill the
// task with no terminal. It counts only while a task is active: once that
// task has ended, a record with no PodName can never route to the pod again
// (reuseLivePod requires PodName), the reap cannot find it, and sparing it
// here would leave it holding its credential and a cap slot until its
// lifetime ends.
func (g *Gateway) deleteIfUntracked(ctx context.Context, p sessionPod) bool {
	l := g.lockSession(p.SessionKey)
	if !l.TryLock() {
		return false
	}
	defer l.Unlock()
	rec, err := g.reg.Get(ctx, p.SessionKey)
	if err != nil || (rec != nil && (rec.PodName == p.PodName || (rec.BusSession == p.PodName && rec.ActiveTask != nil))) {
		return false
	}
	if err := g.spawner.Delete(ctx, p.PodName); err != nil {
		g.log.Error("untracked session pod delete failed", "pod", p.PodName, "err", err)
		return false
	}
	g.log.Info("deleted an untracked session pod", "conversation", p.SessionKey, "pod", p.PodName)
	g.kickCapQueue()
	return true
}

// sweptTask is one task a dead pod may owe a terminal for.
type sweptTask struct {
	ID, ContextID, CorrelationID string
}

// sweepTasks lists the tasks a dead pod may have left without a terminal: the
// one its annotation names, which is the task it was spawned for, and the
// task its conversation's record holds as active when that task ran on this
// pod. The second is the one that matters for a reused pod, which serves many
// tasks under an annotation naming only its first: a pod that dies on turn N
// has to close turn N. The pod's annotations cannot be updated to follow it
// (the gateway holds no patch on pods), and they do not need to be: every
// earlier turn reached its terminal before the next one was routed here.
func sweepTasks(o orphanPod, rec *SessionRecord) []sweptTask {
	var tasks []sweptTask
	// A claimed warm pod carries no task annotation (claimedOrphans): the
	// active task below is the one it may owe.
	if o.TaskID != "" {
		tasks = append(tasks, sweptTask{ID: o.TaskID, ContextID: o.ContextID, CorrelationID: o.CorrelationID})
	}
	if rec == nil || rec.ActiveTask == nil || rec.ActiveTask.TaskID == o.TaskID ||
		rec.AddresseeFor(rec.ActiveTask.TaskID) != o.Addressee {
		return tasks
	}
	return append(tasks, sweptTask{ID: rec.ActiveTask.TaskID, ContextID: rec.ContextID, CorrelationID: rec.ActiveTask.CorrelationID})
}

// sweepTask closes one task a dead pod left without a terminal, and reports
// whether the task is settled: final on the stream already, or closed now.
// The supervisor writes what happened: `canceled` if a cancel for this task
// is on the stream, `failed` otherwise.
func (g *Gateway) sweepTask(ctx context.Context, o orphanPod, rec *SessionRecord, t sweptTask) bool {
	task, err := g.client.TasksGet(ctx, o.Addressee, t.ID)
	if err == nil && task.Final {
		return true // clean exit; nothing owed
	}
	if err != nil && !isTaskNotFound(err) {
		// TaskNotFound says "no events", which is the orphan shape.
		// Anything else is the stream not answering — and a terminal we
		// cannot rule out is a reason to wait a cycle, not to author what
		// could be the second final (assertion 10).
		g.log.Error("sweep: replay failed; retrying next cycle", lib.LogKeyTask, t.ID, correlationAttr(t.CorrelationID), "err", err)
		return false
	}
	state := lib.StateFailed
	note := "session pod exited without a terminal event; declared failed by its supervisor"
	if rec != nil && rec.TaskCanceled(t.ID) {
		state = lib.StateCanceled
		note = "the requester's stop, completed by the supervisor: the worker exited without publishing its terminal"
	}
	if err := g.publishSupervisorTerminal(ctx, o.Addressee, t.ID, t.ContextID, t.CorrelationID, state, note); err != nil {
		g.log.Error("sweep: supervisor terminal publish failed", lib.LogKeyTask, t.ID, correlationAttr(t.CorrelationID), "err", err)
		return false
	}
	g.log.Warn("sweep: closed orphaned task", lib.LogKeyTask, t.ID, correlationAttr(t.CorrelationID), "state", state, "pod", o.PodName)
	return true
}

// closeDetachedBeforeDelete is the one rule for every pod the gateway
// deletes itself (Session lifecycle states it once; reap, Sweep, Delegate,
// and the pre-flip retirement all reach it): a pod running a DETACHED task
// gets that task's terminal event published before the delete — deleting
// first would strand the task non-terminal for the whole retention window,
// since the adapter's deadline dies with the process and a deleted pod
// never reaches the phase Sweep watches. The state is `canceled`, not
// `failed`: detached means a stop already published a cancel, so the
// gateway is finishing the cancel the requester asked for (assertion 13's
// enumeration). Returns false when the terminal could not be published; the
// caller must keep the pod.
func (g *Gateway) closeDetachedBeforeDelete(ctx context.Context, rec *SessionRecord) bool {
	active := rec.ActiveTask
	if active == nil || !active.Detached {
		return true // idle pod, or a healed task: nothing owed
	}
	// The task ran under the addressee its own subjects carried — after a
	// Delegate re-home rec.Addressee is already the successor's.
	addressee := rec.AddresseeFor(active.TaskID)
	if addressee != rec.BusSession {
		// Not this pod's task: a child the session delegated to platform
		// runs on platform's executor, and retiring the pod that asked for
		// it ends nothing. A supervisor terminal here would be a claim about
		// another executor's task.
		return true
	}
	// Sweep's guard, for the same reason: Detached means the terminal has
	// not been RELAYED, not that it does not exist. A worker that confirmed
	// the cancel before the relay clears the flag — relay lag, a restart
	// with the delete already done — already put the one final on the
	// stream, and a second would be the protocol error assertion 10 makes
	// every consumer surface.
	task, err := g.client.TasksGet(ctx, addressee, active.TaskID)
	if err == nil && task.Final {
		return true
	}
	if err != nil && !isTaskNotFound(err) {
		// Same rule as Sweep: a replay failure means an existing final
		// could not be ruled out, and guessing would author the duplicate
		// the guard above exists to prevent. Keep the pod.
		g.log.Error("pre-delete replay failed; keeping the pod", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "err", err)
		return false
	}
	err = g.publishSupervisorTerminal(ctx, addressee, active.TaskID, rec.ContextID, active.CorrelationID,
		lib.StateCanceled, "the requester's stop, completed by the supervisor at pod retirement")
	if err != nil {
		g.log.Error("supervisor terminal before delete failed", lib.LogKeyTask, active.TaskID, correlationAttr(active.CorrelationID), "err", err)
		return false
	}
	return true
}

// releaseIncarnation clears the session record's pod binding after sweep
// removes a dead pod — otherwise ensureSessionPod sees a PodName forever
// and an active conversation (which keeps resetting the idle clock, so reap
// never fires) has no executor and no way to get one.
func (g *Gateway) releaseIncarnation(ctx context.Context, o orphanPod) {
	if o.SessionKey == "" {
		return
	}
	l := g.lockSession(o.SessionKey)
	l.Lock()
	defer l.Unlock()
	rec, err := g.reg.Get(ctx, o.SessionKey)
	if err != nil || rec == nil || rec.PodName != o.PodName {
		return
	}
	rec.PodName = ""
	if err := g.reg.Put(ctx, rec); err != nil {
		g.log.Error("sweep: record release failed", "session", o.SessionKey, "err", err)
	}
}

// publishSupervisorTerminal writes a task's terminal event on behalf of the
// gateway as supervisor — `failed` for an executor that died mid-work,
// `canceled` where the supervisor is finishing a cancel already on the
// stream (the callers own that choice). On the task's `…supervisor` subject,
// never its `…events`: the executor's subject has one writer, and a
// supervisor terminal there is exactly the shape a hostile executor would
// forge.
func (g *Gateway) publishSupervisorTerminal(ctx context.Context, addressee, taskID, contextID, correlationID string, state lib.TaskState, note string) error {
	if correlationID == "" {
		// The record should always carry it; a missing one still gets a
		// terminal event, honestly labeled.
		correlationID = "corr-supervisor-" + randHex(supervisorCorrHexWidth)
	}
	payload, err := json.Marshal(lib.StatusUpdate{
		TaskID:    taskID,
		ContextID: contextID,
		Status: lib.TaskStatus{
			State: state,
			Message: &lib.Message{
				Role:      "agent",
				MessageID: "msg-" + randHex(messageIDHexWidth),
				Parts:     []lib.Part{{Kind: "text", Text: note}},
			},
		},
		Final: true,
	})
	if err != nil {
		return err
	}
	env, err := lib.NewStatusUpdateEnvelope(gatewayParty, taskID, contextID, correlationID, payload)
	if err != nil {
		return err
	}
	return g.client.Publish(ctx, lib.TaskSupervisorSubject(addressee, taskID), env, lib.WithResend())
}

// delegateToolFor is the session's delegate tool setting for the task a pod
// is started for: on for a human turn, and on a wake only when the gateway
// let it delegate again (TaskRef.WakeDelegate, from wakeMayDelegate; #6861).
// A wake at the depth bound, or with a card report still to come, runs
// without it: given the tool, a wake that reads an interim answer ("still
// checking, the results will post here") asks again, each ask wakes another
// pod, and the chain ends at the bound with nothing answered (#2819). A
// message the person sends while the wake runs is a steer into the wake, so
// it is answered under the wake's setting; one sent after the wake ends is a
// new human turn and has the tool.
func delegateToolFor(rec *SessionRecord, taskID string) string {
	for _, ref := range rec.Tasks {
		if ref.ID == taskID && ref.Role == taskRoleWake && !ref.WakeDelegate {
			return "off"
		}
	}
	return "on"
}

// withToolWithheldList is env with lib.EnvToolWithheld naming every entry
// sourced from a Secret (secretKeyRef), for the worker to withhold from its
// tools; env as it was when there is none.
func withToolWithheldList(env []corev1.EnvVar) []corev1.EnvVar {
	var names []string
	for _, e := range env {
		if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil {
			names = append(names, e.Name)
		}
	}
	if len(names) == 0 {
		return env
	}
	return append(env, corev1.EnvVar{Name: lib.EnvToolWithheld, Value: strings.Join(names, ",")})
}

// envHarnessUnisolated is the worker adapter's waiver for running a harness
// without its isolation; the spawner renders it empty on every session pod.
const envHarnessUnisolated = "A2A_HARNESS_UNISOLATED"
