package lib

// Session consumer naming — the contract between a session worker and the
// grants the auth callout mints for it.
//
// Under per-session credentials a worker's JetStream reach is enumerated per
// consumer, and a consumer name is a single subject token: the grant
// $JS.API.CONSUMER.MSG.NEXT.TASKS.<name> can pin an exact name and nothing
// looser, because a wildcard there lets the holder pull from — or delete — any
// consumer on the stream whose name it can guess, the gateway's own durable
// included. So the worker names every consumer it creates from its own session
// name plus one of the roles below, and the callout grants exactly those. A
// worker that invents a fourth consumer is refused at CREATE, which is the
// right place to find out.
//
// nats.go's ordered consumers cannot be used here for the same reason: they
// are named <prefix>_<serial> by the library, so they cannot be granted
// exactly.

// EnvOriginSeq carries the TASKS stream sequence of the submission a session
// pod was spawned to execute, from the spawner's own PubAck.
//
// It exists because the worker cannot derive it. TASKS carries
// max_msgs_per_subject with discard=old, and the head that evicts on a task's
// `…in` subject is the originating kind:message; every steer that follows is
// kind:message too and nothing on the envelope tells them apart. A worker
// scanning that subject from the beginning therefore hands back the oldest
// surviving steer and executes it as the request. The signals that would let
// it notice — STREAM.INFO's first sequence, a get-by-subject — are both
// withheld from a session's grants on purpose (authcallout/session.go), and
// neither is subject-scoped, so widening them to close this would trade a
// wrong prompt for a session that can read the whole task plane. The spawner
// already knows the answer; this is it telling the worker.
//
// Unset means "nobody told me", which is the by-hand and dispatcher-spawned
// shapes and any pod from a spawner older than this variable. Those fall back
// to the scan. OriginSeqUnknown is the explicit form a current spawner sets
// when its own publish returned no usable sequence, so the worker can tell a
// spawner that could not answer from one that was never asked.
const (
	EnvOriginSeq     = "A2A_ORIGIN_SEQ"
	OriginSeqUnknown = "unknown"
	// EnvClusterView is the spawner telling the worker that this pod has
	// the credential broker's read-only kubectl/gcloud wrappers on PATH
	// (the session pods' cluster view, which the operator turns on for the
	// session route or under its A2A_SESSION_CLUSTER_VIEW flag, renders onto
	// the gateway, and the gateway translates here per pod). Literal "true" is on. One
	// constant for both ends, like EnvOriginSeq above: a spelling that
	// drifted would leave a pod with the token and the shims but no Bash,
	// and nothing would say so.
	EnvClusterView = "A2A_CLUSTER_VIEW"
	// EnvProfileExecutor marks a pod the dispatcher spawned for an
	// AgentProfile (the A2A profile resource, not a Hermes profile
	// directory). Literal "true" is on. Such a pod has no A2A_SESSION: it
	// publishes as its profile and names its consumers for its pod and its
	// task (TaskConsumerStem), which is what the callout's profile narrowing
	// grants on a task connection. The worker refuses an
	// empty A2A_SESSION under a bus token unless this says otherwise, so a
	// session pod whose spawner dropped its session name still fails at
	// startup rather than publishing as its profile.
	EnvProfileExecutor = "A2A_PROFILE_EXECUTOR"
	// EnvProfileWorker runs the adapter as a profile worker, which takes its
	// tasks from the dispatcher (worker-adapter/profile.go), not one task
	// named at start. Literal "true" is on, and it needs
	// EnvProfileExecutor and EnvProfileTier too. The operator renders it on
	// every pool and Job pod.
	EnvProfileWorker = "A2A_PROFILE_WORKER"
	// EnvProfileTier is the tier a profile worker's pool serves, which with
	// the profile and the pod names its dispatch subject.
	EnvProfileTier = "A2A_PROFILE_TIER"
	// EnvProfileTierMode is the mode of EnvProfileTier, as the operator's
	// tier catalog has it, rendered into a profile's Job template beside the
	// tier (#9887): ProfileTierModeUnattended or another mode. A Job's pod
	// is held to its template whole by the dispatcher-Job admission policy,
	// so the worker reads it as the operator wrote it.
	EnvProfileTierMode = "A2A_PROFILE_TIER_MODE"
	// ProfileTierModeUnattended is EnvProfileTierMode's value for a tier in
	// unattended mode: the Tier CRD's mode of that name.
	ProfileTierModeUnattended = "unattended"
	// EnvProfileWorkerOneShot ends a profile worker after its first task: a
	// Job's pod. Literal "1" or "true" is on.
	EnvProfileWorkerOneShot = "PROFILE_WORKER_ONE_SHOT"
	// EnvHarness names the harness a worker runs, session pod or profile
	// worker alike (persona.ClaudeCode, persona.Antigravity or
	// persona.CoreAgent): its driver, its argv and env, and a profile
	// worker's persona adapter. Unset is core-agent; claude-code, removed
	// from the image, and a value the worker doesn't know refuse to start.
	// Antigravity is experimental and internal only, off unless its gates
	// are set: it also needs EnvHarnessUnisolated and A2A_HARNESS_PATH
	// (cmd/worker-adapter's selectHarness).
	EnvHarness = "A2A_HARNESS"
	// EnvProfileHarness is EnvHarness's older name, read only by a profile
	// worker and only when EnvHarness is unset. It once picked the persona
	// adapter alone.
	EnvProfileHarness = "PROFILE_HARNESS"
	// EnvHarnessUnisolated must be HarnessUnisolatedAllow for a worker to
	// select persona.Antigravity, which runs without the isolation checks
	// core-agent runs behind. core-agent needs no waiver.
	// Nothing in the operator or chart sets it to allow; the operator
	// renders it empty beside A2A_HARNESS on a profile that names
	// spec.harness.type.
	EnvHarnessUnisolated   = "A2A_HARNESS_UNISOLATED"
	HarnessUnisolatedAllow = "allow"

	// EnvToolWithheld lists, comma-separated, the worker container's
	// variables sourced from a Secret (an env entry's secretKeyRef). The
	// worker withholds each one from the processes a turn's tools start. It
	// names variables, not values. The operator renders the same name for
	// profile workers (k8s-operator's envToolWithheld).
	EnvToolWithheld = "A2A_TOOL_WITHHELD_ENV"
	// EnvPersonaIntegrity sets whether a profile worker requires its persona
	// to carry a build-time content manifest (persona.IntegrityManifestFile).
	// PersonaIntegrityRequired refuses a persona without one; unset loads it
	// unchecked and logs that. A manifest that is present is checked either
	// way, and any other value stops the worker.
	EnvPersonaIntegrity = "A2A_PERSONA_INTEGRITY"
	// PersonaIntegrityRequired is EnvPersonaIntegrity's one value.
	PersonaIntegrityRequired = "required"
	// EnvPrimerFile names the file the spawner mounts the conversation's
	// transcript primer at (the pod's rehydration-primer annotation, through
	// the downward API). A pod spawned cold for a conversation that already
	// has turns (after a reap, or when the gateway could not reuse the live
	// pod) picks up the conversation it is continuing from it. Unset, or an
	// empty file, is a conversation with nothing before this turn.
	EnvPrimerFile = "A2A_PRIMER_FILE"
	// EnvDelegateTool turns the session's delegate tool off when it is
	// "off". The spawner sets it off on a one-task pod started for a wake
	// the gateway didn't let delegate again (#6861): at the depth bound, or
	// with a card report still to come, a wake that delegates again on an
	// interim answer ("still running, results will post here") loops until
	// the depth bound refuses, with nothing answered. A wake the gateway let
	// delegate is started with it on. A reused pod runs wakes and human turns
	// alike, so it is started with the tool on, and its adapter turns the
	// tool off for each wake whose authority block's via lacks the grant.
	EnvDelegateTool = "A2A_DELEGATE_TOOL"
	// EnvProfileDelegates is "true" on a profile worker whose AgentProfile
	// sets spec.delegates: its tasks get the delegate tool, and a task that
	// delegates stays open for its children's results. The operator renders
	// it only for such a profile, and leaves EnvDelegateTool unset there;
	// every other profile pod keeps EnvDelegateTool "off". Literal "true" is
	// on, and the worker needs both (the tool's switch not "off") before it
	// offers the tool.
	EnvProfileDelegates = "A2A_PROFILE_DELEGATES"
	// EnvProfileScriptsOnly is "true" on a profile worker whose AgentProfile
	// sets spec.scriptsOnly, and empty on every other profile worker: the
	// operator renders it on every worker pod, after every entry built from
	// the profile's own fields, so neither an image's ENV nor the profile
	// sets it.
	// Only the literal "true" is on. With EnvProfileDelegates, it is the
	// worker's own gate on a script run's delegate socket
	// (ScriptDelegateRequest): a profile whose pods may run model turns never
	// opens one.
	EnvProfileScriptsOnly = "A2A_PROFILE_SCRIPTS_ONLY"
	// EnvSessionReuse is "true" on a session pod that serves every turn of
	// its conversation rather than one task: after the task named by
	// TASK_ID it takes each new task from its own `…in` subjects. The
	// gateway routes a second task only to a pod it spawned with this set,
	// so a pod from an older spawner, which exits after one task, is never
	// sent one.
	EnvSessionReuse = "A2A_SESSION_REUSE"
	// EnvSessionWarm is "true" on a warm session pod: one the gateway's pool
	// starts before any conversation needs it, with no TASK_ID and no
	// conversation of its own. Its adapter opens its task watcher on its own
	// `…in` subjects and waits there; the gateway makes it a conversation's
	// session by addressing that conversation's first task to the pod's name.
	// It needs EnvSessionReuse too: a warm pod serves its conversation the
	// way a reused pod does.
	EnvSessionWarm = "A2A_SESSION_WARM"
	// EnvSessionWarmIdleSeconds is how long a warm pod waits for its first
	// task before it exits with nothing to publish. It is what bounds an
	// unclaimed warm pod under a gateway that does not know about warm pods
	// (a rollback): such a gateway's sweep deletes the exited pod, and the
	// slot it held is free again.
	EnvSessionWarmIdleSeconds = "A2A_SESSION_WARM_IDLE_SECONDS"
	// SessionWarmStatusPort is the loopback port a warm pod's adapter
	// answers SessionWarmReadyPath on, from the moment its task watcher's
	// consumer exists until the process ends. The gateway hands a warm pod a
	// conversation only once it is Ready, so the first task never waits on a
	// consumer that is not there yet. It is the adapter's own state, not a
	// file: once claimed the pod runs a model-directed harness that can write
	// wherever the adapter can, and a claimed pod's probe must never start
	// failing because a turn removed something. Bound to 127.0.0.1 only, so
	// nothing outside the pod reaches it.
	SessionWarmStatusPort = 8090
	// SessionWarmReadyPath is the path the warm status endpoint answers.
	SessionWarmReadyPath = "/readyz"
	// SessionWarmReadyCommand is the worker-adapter subcommand the warm
	// pod's readiness probe runs: exit 0 once the status endpoint answers.
	SessionWarmReadyCommand = "warm-ready"
	// SessionWarmReadyWaitSeconds is how long SessionWarmReadyCommand waits
	// for the endpoint before it fails. A probe that failed while the adapter
	// was still dialling the bus would record a Warning Unhealthy Event for
	// every warm pod the pool starts, about every half hour on an idle
	// install, and the cluster's event watcher counts Unhealthy toward an
	// incident; waiting out the start keeps a routine recycle quiet, and a
	// watcher still not live after this is a probe failure worth its Event.
	SessionWarmReadyWaitSeconds = 20
)

const (
	// SessionConsumerOrigin fetches the submission that spawned the worker
	// from its own …in subject.
	SessionConsumerOrigin = "origin"
	// SessionConsumerIn is the live consumer on the same subject, positioned
	// after the submission: steers, follow-ups, cancel.
	SessionConsumerIn = "in"
	// SessionConsumerEvents reads the worker's own …events subject — the
	// respawn check asks it whether the task already reached a terminal
	// state.
	SessionConsumerEvents = "events"
)

// SessionConsumerRoles is every role above, in one place, so the callout's
// grant enumeration and the worker's usage cannot disagree about the set.
var SessionConsumerRoles = []string{SessionConsumerOrigin, SessionConsumerIn, SessionConsumerEvents}

// SessionConsumerName is the consumer name for one session and role. The
// session name is a dot-free DNS-1123 label (it is a subject token already —
// the addressee), so the result is a legal consumer name and a single subject
// token.
func SessionConsumerName(session, role string) string {
	return session + "-" + role
}

// ProfileWorkerStatusPort is the pod-local port a profile worker answers
// /readyz and /healthz on. The operator's readiness probe names it, so the
// two ends share this number.
const ProfileWorkerStatusPort = 8080

// ProfilePersonaDir is where a profile pod mounts its persona, read-only
// (#3662). The operator's profilepod.PersonaMountPath is the same path.
const ProfilePersonaDir = "/persona"

// EnvProfileConfigRoot and ProfileConfigRoot name the emptyDir the operator
// still mounts on a profile worker for a per-task harness config directory.
// The worker writes none now (core-agent reads its sealed persona), so it
// reads neither; they go when the operator stops mounting it (#7795).
const (
	EnvProfileConfigRoot = "A2A_PROFILE_CONFIG_ROOT"
	ProfileConfigRoot    = "/var/run/kube-agents/harness-config"
)

// EnvProfileResetPaths lists, colon-separated, the writable directories a
// profile worker empties after every task, so one task's files never reach
// the next on a warm pod. The operator renders it from the pod's writable
// mounts; the worker empties only what it names.
const EnvProfileResetPaths = "A2A_PROFILE_RESET_PATHS"

// EnvProfileMCPServersOff lists, comma-separated, the broker MCP servers
// that are off for this profile. The operator renders it; the profile worker
// takes the tools entries of a persona server with such a broker out of the
// persona before it renders it, so the turn's envelope has no entry for the
// server and no bridge starts for it.
const EnvProfileMCPServersOff = "A2A_PROFILE_MCP_SERVERS_OFF"
