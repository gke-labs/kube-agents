// worker-adapter is the session-pod entry point: the thin shim between the
// bus and the harness (spec-subagent-profiles.md, "The adapter"). One task
// per process, and its terminal state is the exit code, unless the spawner
// sets A2A_SESSION_REUSE=true: then the process serves every turn of its
// session's conversation until SIGTERM, and the exit code is the last task's
// (0 when the SIGTERM found it idle).
//
// Env contract, matching what the gateway's spawner sets: TASK_ID, PROFILE,
// NATS_URL are the spec trio; A2A_SESSION carries the session addressee for
// gateway-spawned pods.
//
// Bus auth has two shapes. A2A_POD_NAME present means the pod carries a
// projected ServiceAccount token and the adapter authenticates with it, as a
// principal the callout mints for this pod alone. Absent, it falls back to
// NATS_USER/NATS_PASSWORD, the static credential. No spawner sets that pair
// for a worker any more; it is the by-hand path against a bus with no callout.
// The spawner sets A2A_POD_NAME and the token volume together, which is what
// makes the switch a property of the pod rather than a flag someone can
// half-set.
//
// Exit codes: 0 completed (or nothing to do), 1 failed, 2 rejected,
// 3 canceled, 143 evicted (SIGTERM).
//
// A2A_PROFILE_WORKER=true is the AgentProfile worker instead (#3655): a pool
// or Job pod that takes its tasks from the dispatcher (workeradapter.
// RunProfileWorker). It needs no TASK_ID, and A2A_PROFILE_TIER names its
// pool. It answers /readyz on lib.ProfileWorkerStatusPort once it's
// listening. It exits 0 when it stops (at SIGTERM, after one task with
// PROFILE_WORKER_ONE_SHOT, or after each task that reached its start with
// A2A_PROFILE_RESTART_AFTER_TASK=true, where the kubelet then starts the
// container again), and 1 if it can't start.
// A2A_PERSONA_INTEGRITY=required refuses a persona without a build-time
// content manifest; any other non-empty value exits 1.
package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
	workeradapter "github.com/gke-labs/kube-agents/a2a/worker-adapter"
)

const (
	// defaultTaskDeadlineSeconds is the worker half of a contract whose other
	// half is the gateway's defaultTaskDeadline (a2a/gateway/config.go). The
	// two must agree, and its comment points here by env var name -- so the
	// value it points at has to be findable by name rather than as a bare
	// literal mid-function.
	defaultTaskDeadlineSeconds = 1800
	// defaultKillGraceSeconds is how long a SIGTERMed harness has to flush
	// before the adapter stops waiting for it.
	defaultKillGraceSeconds = 10

	// defaultWorkdir is the pod's scratch emptyDir. A local run falls back to
	// the current directory, which is why this is a default and not a require.
	defaultWorkdir = "/scratch"
	// writeRefusalSubdir holds a session pod's per-turn write-refusal record
	// under the workdir (sessionWriteRefusalDir).
	writeRefusalSubdir = ".kube-agents"

	// defaultModel is the profile-neutral alias LiteLLM routes; naming the
	// concrete model belongs in the install, not here.
	defaultModel = "model-default"
	// defaultMaxTurns bounds one task's agent loop when A2A_MAX_TURNS is
	// unset: a string, as the variable is, parsed by coreAgentMaxTurns.
	defaultMaxTurns = "20"
	// defaultAllowedTools is a session's tool surface, in the allowlist's
	// names (sessionToolPolicy maps them to core-agent's grant), deliberately
	// narrow: no Bash, no in-place edits, nothing that reaches the network.
	// It has to agree with the session pod's egress fence (DNS, the bus and
	// LiteLLM): a denied egress under NetworkPolicy is a black hole, so a
	// networked tool would burn its connect timeout against the deadline
	// rather than fail. Under A2A_CLUSTER_VIEW the fence has one more peer,
	// the credential broker, and the view's kubectl and gcloud reach it.
	defaultAllowedTools = "Read,Write,Glob,Grep,TodoWrite"

	// The cluster view's signal is lib.EnvClusterView, shared with the
	// spawner that sets it. Only then is Bash allowed (confined to the two
	// shims), and only with clusterViewPrompt appended: the fence is the
	// broker's read-only gate, and the prompt tells the model what the fence
	// is so a refusal is reported rather than retried.
	clusterViewAllowedTools = defaultAllowedTools + ",Bash(kubectl:*),Bash(gcloud:*)"
	defaultDisallowedTools  = "Bash,Edit,NotebookEdit"
	clusterViewDisallowed   = "Edit,NotebookEdit"
	clusterViewPrompt       = "You have read-only `kubectl` and `gcloud` on PATH. They run through a credential broker " +
		"that permits read verbs only: inspect and report, never change anything. Bash may run only kubectl and gcloud " +
		"commands, one per call, with no pipes or other programs; read the output yourself. A refused command prints " +
		"`policy rule: <rule>` on stderr; report the refusal instead of retrying or working around it."

	// noClusterPrompt is appended when a session pod has no cluster view. A
	// turn that can't reach the cluster used to search the pod's filesystem
	// and environment for credentials or tools, narrating each step, before
	// answering; there is nothing there to find. Not for an AgentProfile's
	// pod (lib.EnvProfileExecutor), which reaches clusters its own way.
	noClusterPrompt = "You have no access to any cluster or the fleet on this turn, and this pod's files and environment hold no cluster credentials or tools, so don't search them for any. When an ask needs a cluster, delegate it if you can; otherwise say plainly that you can't reach it from here."

	// delegateToolID is the delegate tool's MCP-qualified name in the
	// allowlist's vocabulary: "mcp__" + server name + "__" + tool name
	// (worker-adapter/mcp.go names both halves). sessionToolPolicy drops it
	// from an A2A_ALLOWED_TOOLS override: the delegate server and its grant
	// come with the turn (Config.DelegateMCP), not the allowlist.
	delegateToolID = "mcp__" + workeradapter.DelegateMCPServer + "__" + workeradapter.DelegateToolName
	// delegatePrompt tells the model the tool exists and when to reach for
	// it; the tool's own schema (mcp.go) covers how to call it. Only session
	// pods carry it (an AgentProfile pool sets A2A_DELEGATE_TOOL=off for a
	// profile that does not delegate, and profileModeConfig gives a profile
	// that delegates the tool with no prompt). Its
	// last two sentences are for a session with the cluster view: its own
	// reads pull it toward reading first, and an ask that also needs a change
	// then splits into read delegations whose change never reaches platform
	// (#6859). Handing the whole ask over in one turn is the shorter path
	// whether or not a later turn could delegate again. platform is offered
	// only to users its allowlist admits (gateway/delegatetargets.go), and an
	// agent the person named comes first; a proposal-only ask stays in the
	// reply (#2610).
	delegatePrompt = "You can hand a task to another agent with the `delegate` tool. Its addressee field lists the agents you may use this turn: usually `platform`, the platform agent, which can read and act on the fleet, and any agent profile this conversation can reach. If it says no agent is available, don't call it. " +
		"When the person asks for one of those agents by name, delegate to it under that name. " +
		"The gateway checks that the user may reach that agent before anything runs. Calling `delegate` ends your turn; the agent's result arrives as your next turn, so say what you are delegating and why in one line first. " +
		"Delegate when the ask needs the fleet, a cluster or privileges you do not have; answer yourself when you can. " +
		"When the person wants a change made, applied or opened as a pull request, and `platform` is listed, hand the whole ask to `platform` in the turn it arrives, with the reads it depends on, unless they named another agent: one handoff is the shorter path, and `platform` makes those reads itself. " +
		"A fix you are only asked to propose is not a change: write it in your reply."
	// userMemoryPrompt tells a session pod's model about the conversational
	// memory MCP tools, added only on turns where the gateway advertised
	// lib.UserMemoryEnabledPart (Config.UserMemoryInstructions).
	userMemoryPrompt = "You have conversational memory tools (`memory_remember`, `memory_list_memories`, `memory_forget`, `memory_forget_all`) to save and manage brief personal preferences or facts across conversations. " +
		"When a person explicitly asks you to remember a preference or personal fact, call `memory_remember` and confirm briefly only after it succeeds; never save operational runbooks or team procedures to conversational memory (those belong with `platform`). " +
		"Personal notes can be saved, viewed, and forgotten (`memory_remember`, `memory_list_memories`, `memory_forget`, `memory_forget_all`); shared team notes are read-only (viewable with `memory_list_memories` only, never written or removed here). " +
		"If personal memory is unavailable in a shared conversation, say plainly that nothing was saved and that personal preferences can be saved in a direct message; if it is unavailable because speaker identity cannot be verified or the session is unattended, say plainly that personal memory is unavailable here and nothing was saved (do not suggest a direct message). " +
		"Never quote internal note IDs, memory tool names, scope parameter names, or `<untrusted_user_memory>` tags in replies. " +
		"Before calling `memory_forget_all`, state back what will be deleted and wait for an explicit confirmation from the person who asked."
)

// warmReadyPoll paces warmReady's asks of the status endpoint, and bounds
// each one.
const warmReadyPoll = 250 * time.Millisecond

// envTaskID names the task that a session pod is started for (the env
// contract above).
const envTaskID = "TASK_ID"

// warmStatusHost is the loopback address the warm status endpoint binds.
const warmStatusHost = "127.0.0.1"

func main() {
	os.Exit(run())
}

// serveMCP is `worker-adapter mcp`: the delegate MCP server over in and out,
// at the socket the adapter named and with the delegate targets it wrote into
// this process's env for the turn.
func serveMCP(ctx context.Context, in io.Reader, out io.Writer, log *slog.Logger) error {
	return workeradapter.ServeDelegateMCPWith(ctx, in, out, workeradapter.DelegateSocketPath(),
		workeradapter.DelegateTargetsFromEnv(log), workeradapter.ScopeClustersFromEnv(log), log)
}

// serveUserMemoryMCP is `worker-adapter memory-mcp`: the conversational memory
// MCP server over in and out, talking to the adapter on the turn's Unix socket.
func serveUserMemoryMCP(ctx context.Context, in io.Reader, out io.Writer, log *slog.Logger) error {
	return workeradapter.ServeUserMemoryMCP(ctx, in, out, workeradapter.UserMemorySocketPath(),
		workeradapter.UserMemoryStateFromEnv(), log)
}

func run() int {
	log := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	slog.SetDefault(log)

	// The subcommands are not task runs, so they are dispatched before
	// configFromEnv rather than folded into it: mcp-relay and mcp are stdio
	// MCP servers the harness launches as subprocesses of itself, with none of
	// the task env below, and render-persona runs in an init container.
	//
	// `worker-adapter mcp-relay <url>` is what a profile persona's broker
	// servers are rendered as (worker-adapter/mcprelay.go): it carries
	// messages to the broker's relay with the pod's credentials.
	if len(os.Args) > 1 && os.Args[1] == workeradapter.MCPRelayCommand {
		if len(os.Args) != 3 {
			fmt.Fprintln(os.Stderr, "usage: worker-adapter mcp-relay <broker relay URL>")
			return 2
		}
		if err := workeradapter.ServeMCPRelay(context.Background(), os.Args[2], os.Stdin, os.Stdout, log); err != nil && !errors.Is(err, io.EOF) {
			fmt.Fprintln(os.Stderr, "mcp-relay:", err)
			return 1
		}
		return 0
	}
	// `worker-adapter warm-ready` is a warm session pod's readiness probe:
	// exit 0 once the adapter's loopback status endpoint answers, which it
	// does from when its task watcher's consumer exists (workeradapter.runWarm).
	// `worker-adapter trajectory <task id>` prints a task's tool-call
	// capture from this pod's loopback port (workeradapter.FetchTrajectory):
	// what the evals read with kubectl exec.
	if len(os.Args) > 1 && os.Args[1] == workeradapter.TrajectoryCommand {
		if len(os.Args) != 3 {
			fmt.Fprintf(os.Stderr, "usage: worker-adapter %s <task id>\n", workeradapter.TrajectoryCommand)
			return 2
		}
		if err := workeradapter.FetchTrajectory(context.Background(), workeradapter.TrajectoryAddr, os.Args[2], os.Stdout); err != nil {
			fmt.Fprintln(os.Stderr, err)
			return 1
		}
		return 0
	}
	if len(os.Args) > 1 && os.Args[1] == lib.SessionWarmReadyCommand {
		return warmReady(warmStatusURL(), lib.SessionWarmReadyWaitSeconds*time.Second)
	}
	// `worker-adapter mcp` forwards the session's one delegate tool call to
	// this adapter process over a unix socket (worker-adapter/mcp.go).
	if len(os.Args) > 1 && os.Args[1] == workeradapter.DelegateMCPCommand {
		if err := serveMCP(context.Background(), os.Stdin, os.Stdout, log); err != nil && !errors.Is(err, io.EOF) {
			fmt.Fprintln(os.Stderr, "mcp:", err)
			return 1
		}
		return 0
	}
	// `worker-adapter memory-mcp` forwards the session's conversational memory
	// tool calls (remember, forget, forget_all, list_memories) to this adapter
	// over a per-turn unix socket (worker-adapter/usermemory_mcp.go).
	if len(os.Args) > 1 && os.Args[1] == workeradapter.UserMemoryMCPCommand {
		if err := serveUserMemoryMCP(context.Background(), os.Stdin, os.Stdout, log); err != nil && !errors.Is(err, io.EOF) {
			fmt.Fprintln(os.Stderr, workeradapter.UserMemoryMCPCommand+":", err)
			return 1
		}
		return 0
	}

	// `worker-adapter render-persona` renders the profile's persona into a
	// directory and seals it, from an init container that runs as a user the
	// harness doesn't, before the worker starts (worker-adapter/render_persona.go).
	if len(os.Args) > 1 && os.Args[1] == workeradapter.RenderPersonaCommand {
		return renderPersonaMain(os.Args[2:], os.Getenv)
	}

	// The lines that main writes before Run in a pod that starts with a
	// task are the work of that task, so they carry its id.
	startLog := startLogger(log, os.Getenv(envTaskID))
	cfg, ok := configFromEnv(log)
	if !ok {
		return 1
	}

	// The harness works out of the pod's scratch emptyDir; falling back to
	// the current directory keeps the workdir working for a run by hand. The
	// delegate tool's socket defaults under /scratch too and has no such
	// fallback: a run by hand sets A2A_DELEGATE_SOCKET to a writable path or
	// A2A_DELEGATE_TOOL=off.
	workdir := os.Getenv("A2A_WORKDIR")
	if workdir == "" {
		workdir = defaultWorkdir
	}
	if err := os.Chdir(workdir); err != nil {
		startLog.Warn("workdir unavailable; staying put", "workdir", workdir, "err", err)
	}
	cfg.WriteRefusalDir = sessionWriteRefusalDir(cfg.Session, workdir)
	cfg.TurnCredentialFile = sessionTurnCredentialFile(cfg.Session, os.Getenv)
	cfg.ActiveSkillFile = sessionActiveSkillFile(cfg.TurnCredentialFile)

	// SIGTERM is the eviction path: context cancellation tells the adapter
	// to flush, publish terminal failed reason worker-evicted, and exit 143 -
	// except on a turn that has already delegated, which completes with its
	// one-line result and exits 0 (workeradapter.Run).
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()

	// A core-agent worker's model calls go through the adapter's loopback
	// proxy, started once and closed when the worker exits
	// (startHarnessGateway). A proxy that can't start refuses the worker:
	// the harness never runs pointed at anything else.
	gatewayProxy, err := applyHarnessGateway(&cfg, os.Getenv,
		withProxyLogger(gatewayProxyStarterFromEnv(os.Getenv, startLog), log), startLog)
	if err != nil {
		startLog.Error("worker refused", "err", err)
		return 1
	}
	if gatewayProxy != nil {
		defer func() { _ = gatewayProxy.Close() }()
	}

	if os.Getenv(lib.EnvProfileWorker) == "true" {
		oneShot := os.Getenv(lib.EnvProfileWorkerOneShot)
		// The harness configFromEnv selected: its driver names it.
		harness := cfg.Driver.Harness()
		cfg = profileModeConfig(cfg)
		// A dispatched task's delegated results, also as files the
		// collectors read (#8359), on the scratch mount the worker empties
		// after every task.
		cfg.DelegationResultDir = envOrDefault(workeradapter.EnvDelegationResultDir, workeradapter.DefaultDelegationResultDir)
		// The collector commands whose record a child returns verbatim: the
		// image's allowlist, beside the collector scripts. One that is there
		// but fails its check stops the worker, like a persona that fails
		// its: a missing one is none.
		verbatim, err := workeradapter.LoadImageVerbatimResults(envOrDefault(workeradapter.EnvVerbatimResultsFile, workeradapter.DefaultVerbatimResultsFile))
		if err != nil {
			log.Error("profile worker failed", "err", err)
			return 1
		}
		cfg.VerbatimResults = verbatim
		requireIntegrity, err := workeradapter.ParsePersonaIntegrity(os.Getenv(lib.EnvPersonaIntegrity))
		if err != nil {
			log.Error("profile worker failed", "err", err)
			return 1
		}
		pw := workeradapter.ProfileWorkerConfig{
			Tier:       os.Getenv(lib.EnvProfileTier),
			OneShot:    oneShot == "1" || oneShot == "true",
			ReadyAddr:  fmt.Sprintf(":%d", lib.ProfileWorkerStatusPort),
			PersonaDir: lib.ProfilePersonaDir,
			// The rendered persona the harness reads, which the persona's
			// text names to the model: a failed read's path is logged
			// under it (toollog.go).
			HarnessPersonaDir: harnessPersonaDir(harness),
			// Whether the persona must carry a build-time content manifest.
			RequirePersonaIntegrity: requireIntegrity,
			Harness:                 harness,
			Workdir:                 workdir,
			// The broker's task-token file (#3889's proxy confinement).
			TaskTokenFile: os.Getenv("CREDENTIAL_PROXY_TASK_TOKEN_FILE"),
			// The persona's MCP servers through the broker's relay (#5495).
			Relay: workeradapter.ProfileRelay(selfPath(), os.Getenv),
			// The broker MCP servers that are off for this profile.
			MCPServersOff: mcpServersOff(os.Getenv(lib.EnvProfileMCPServersOff)),
			// The emptyDirs reset after each task.
			ResetPaths: resetPaths(os.Getenv(lib.EnvProfileResetPaths)),
			// The warm pool of a profile with the mark: the worker ends
			// after each task that reached its start, and the kubelet starts
			// the container again.
			RestartAfterTask: workeradapter.ProfileRestartAfterTask(os.Getenv),
			// What a script-run task's credential is verified against
			// (#5622): rendered into Job templates only.
			TaskSigningKeys: os.Getenv("A2A_TASK_SIGNING_PUBLIC_KEYS"),
			// The pod's kube-proxy, when the operator names one: kubectl then
			// goes through the worker's loopback rather than the broker.
			KubeProxy: workeradapter.KubeProxyLoopbackConfig{
				Upstream:     os.Getenv(workeradapter.EnvKubeProxyURL),
				CAFile:       os.Getenv(workeradapter.EnvKubeProxyCAFile),
				PodTokenFile: os.Getenv(workeradapter.EnvCredentialProxyTokenFile),
			},
		}
		if err := workeradapter.RunProfileWorker(ctx, cfg, pw); err != nil {
			log.Error("profile worker failed", "err", err)
			return 1
		}
		return 0
	}

	// The session's shipped persona and skills, checked against their
	// build-time manifest before the harness first runs.
	if dir := harnessConfigDir(); dir != "" {
		if err := checkSessionPersona(activeHarness, dir, startLog); err != nil {
			startLog.Error("session worker failed", "err", err)
			return 1
		}
	}

	// The session's tool-call capture for the evals, on loopback only. A
	// port that can't be bound costs the capture, never the session. The
	// port stays open until Run returns, not just until a signal arrives, so
	// the calls of a turn being stopped can still be read while it winds
	// down. Not dumpable, so the agent's processes (same uid) can't reach
	// the capture through this process's /proc entries.
	if err := workeradapter.HideFromSameUID(); err != nil {
		startLog.Warn("trajectory capture: couldn't mark the adapter not dumpable", "err", err)
	}
	trajCtx, trajStop := context.WithCancel(context.Background())
	defer trajStop()
	traj := workeradapter.NewTrajectoryStore()
	if _, err := workeradapter.ServeTrajectory(trajCtx, traj, workeradapter.TrajectoryAddr, log); err != nil {
		startLog.Warn("trajectory capture: the read port couldn't be bound; the session runs without it", "addr", workeradapter.TrajectoryAddr, "err", err)
	} else {
		cfg.Trajectory = traj
	}

	res, err := workeradapter.Run(ctx, cfg)
	if err != nil {
		log.Error("adapter run failed", lib.LogKeyTask, cfg.TaskID, "state", string(res.State), "err", err)
	}
	switch {
	case res.Evicted:
		return 143
	case res.State == lib.StateCompleted:
		return 0
	case res.State == lib.StateRejected:
		return 2
	case res.State == lib.StateCanceled:
		return 3
	case res.State == "" && err == nil:
		// Task was already terminal on the stream; nothing to do is success.
		return 0
	default:
		return 1
	}
}

// resetPaths splits lib.EnvProfileResetPaths, dropping empty entries and any
// that isn't absolute: a relative path would empty whatever directory the
// worker happened to start in.
func resetPaths(v string) []string {
	var out []string
	for _, p := range strings.Split(v, ":") {
		if p != "" && filepath.IsAbs(p) && filepath.Clean(p) != "/" {
			out = append(out, filepath.Clean(p))
		}
	}
	return out
}

// mcpServersOff splits lib.EnvProfileMCPServersOff, dropping empty entries.
func mcpServersOff(v string) []string {
	var out []string
	for _, name := range strings.Split(v, ",") {
		if name = strings.TrimSpace(name); name != "" {
			out = append(out, name)
		}
	}
	return out
}

// profileModeConfig is cfg for a profile worker. The persona supplies the
// tool flags, so the base argv carries none. Only a profile that delegates
// (profileDelegates) gets the delegate tool; for any other no delegate socket
// is bound, since its harness is never told of one.
func profileModeConfig(cfg workeradapter.Config) workeradapter.Config {
	cfg.HarnessCommand = profileHarnessCommand()
	cfg.HarnessCommandNoDelegate = nil
	// The persona is a profile worker's instruction layer; the session
	// lines are not its own.
	cfg.Driver = workeradapter.WithInstructions(cfg.Driver, nil)
	if !profileDelegates() {
		cfg.DelegateSocket = ""
	}
	// A core-agent harness takes its MCP servers in each turn's envelope, so
	// a delegating profile's delegate tool comes from the same per-turn
	// server a session's does (sessionDelegateMCP): the adapter adds it, with
	// the turn's socket, targets and grant, on a turn the task lets delegate
	// (delegateOffForTask), as for a session. sessionDelegateMCP returns nil
	// for any other harness, which gets no delegate tool. The session's
	// delegate prompt is worded for a conversation, so a profile turn gets
	// none: the tool's own description carries it.
	cfg.DelegateMCP, cfg.DelegateInstructions = nil, nil
	if cfg.DelegateSocket != "" {
		cfg.DelegateMCP = sessionDelegateMCP(cfg.Driver, cfg.DelegateSocket)
	}
	// Profile workers never receive conversational user-memory tools.
	cfg.UserMemorySocket = ""
	cfg.UserMemoryMCP, cfg.UserMemoryInstructions = nil, nil
	// The profile worker writes its own task token and active-skill file.
	cfg.TurnCredentialFile = ""
	cfg.ActiveSkillFile = ""
	return cfg
}

// profileDelegates reports a profile worker whose AgentProfile sets
// spec.delegates: the operator renders lib.EnvProfileDelegates "true" for it
// and leaves the tool's own switch on. Both must hold, so an operator that
// predates the variable, which turns the tool off on every profile pod,
// gets no tool.
func profileDelegates() bool {
	return os.Getenv(lib.EnvProfileDelegates) == "true" && delegateToolEnabled()
}

// startLogger is the logger of the lines that main writes before Run. A pod
// that the gateway starts for one task has that task's id from its start,
// so those lines carry it (docs/designs/profile-pod-telemetry.md, "The task
// keys"). A profile worker and a warm session pod start with no task and
// get log itself. main has no envelope, so the logger has no correlationId.
// The pod's logger keeps no task key: each task's logger is made from it
// (workeradapter's tasklog.go), and would carry the key two times.
func startLogger(log *slog.Logger, taskID string) *slog.Logger {
	if taskID == "" {
		return log
	}
	return log.With(lib.LogKeyTask, taskID)
}

// configFromEnv is the whole environment contract in one place, split out of
// run so a test can reach it: run's next move is to chdir and dial, so every
// assertion about what the environment maps to had to be made against a
// Config the test built itself, which is an assertion about the test. The
// capability switch is the one that matters — see CapabilityOptional below.
// The bool is false when the required trio is missing or A2A_AUTHORITY_SCOPE
// is malformed, which run reports as exit 1.
func configFromEnv(log *slog.Logger) (workeradapter.Config, bool) {
	taskID := os.Getenv(envTaskID)
	// start is the logger of this function's own lines (startLogger). The
	// Config gets log, the pod's logger, with no task key.
	start := startLogger(log, taskID)
	profile := os.Getenv("PROFILE")
	natsURL := os.Getenv("NATS_URL")
	// A profile worker learns each task from the dispatcher's offer, and a
	// warm session pod from the first task addressed to it, so neither
	// starts with a TASK_ID.
	profileWorker := os.Getenv(lib.EnvProfileWorker) == "true"
	warm := os.Getenv(lib.EnvSessionWarm) == "true"
	if (taskID == "" && !profileWorker && !warm) || profile == "" || natsURL == "" {
		start.Error("TASK_ID, PROFILE, and NATS_URL are required (spec-subagent-profiles.md env contract); a profile worker or a warm session pod needs no TASK_ID")
		return workeradapter.Config{}, false
	}
	warmStatusAddr := ""
	if warm {
		warmStatusAddr = warmStatusHostPort()
	}

	// The scope arrives resolved and already validated -- the gateway's
	// spawner writes it from a ceiling FromEnv ran Entry.Validate over --
	// so this refuses a shape that should not reach a rendered pod at all.
	// It is here because the bridge's sibling of this variable IS hand
	// typed, and one binary validating a security input while its twin
	// takes it raw is how the two executors drift. Empty is not checked:
	// unset is a legitimate state that the executor's own scope handling
	// governs, and what it falls back to is checked just below.
	scope := capability.Scope(os.Getenv("A2A_AUTHORITY_SCOPE"))
	if scope != "" {
		if err := scope.Validate(); err != nil {
			start.Error("A2A_AUTHORITY_SCOPE is not a well-formed scope; it is kind/name pairs, e.g. namespace/kubeagents-system",
				"scope", string(scope), "err", err)
			return workeradapter.Config{}, false
		}
	}

	// The fallback rung, checked whether or not the scope above is set,
	// because POD_NAMESPACE is read for more than the ceiling. An earlier
	// version of the comment above waived this on the grounds that
	// "NamespaceScope never produces a malformed pair"; that was false.
	// NamespaceScope is "namespace/" + ns with no check on ns, so with the
	// scope unset -- a hand-run harness, a Deployment the operator did not
	// render -- a POD_NAMESPACE carrying a separator gives adapter.go the
	// three-segment scope that refuses every submission, or worse the
	// four-segment one that quietly means something else. Same rule, same
	// function, as the bridge and the gateway: see
	// capability.ValidateNamespace.
	namespace := os.Getenv("POD_NAMESPACE")
	if err := capability.ValidateNamespace(namespace); err != nil {
		start.Error("POD_NAMESPACE is not a namespace name", "namespace", namespace, "err", err)
		return workeradapter.Config{}, false
	}

	harness, driver, builder, err := selectHarness(os.Getenv)
	if err != nil {
		// A refused tool grant is not a harness problem: the harness and
		// its selection are fine, the grant is what stops the worker. It
		// gets its own message so a reader, or an alert on the message,
		// sees the real cause rather than finding it only in err (#7376).
		msg := "the worker's harness is not one it can run"
		var grantErr *toolGrantError
		if errors.As(err, &grantErr) {
			msg = "the worker's tool grant is refused"
		}
		start.Error(msg,
			lib.EnvHarness, os.Getenv(lib.EnvHarness), lib.EnvProfileHarness, os.Getenv(lib.EnvProfileHarness), "err", err)
		return workeradapter.Config{}, false
	}
	// core-agent reads a session pod's system-prompt lines from each turn's
	// envelope, not its argv. The delegate line isn't here: the adapter adds
	// it per turn (Config.DelegateInstructions) only on a turn that gets the
	// delegate server, since a model told of a tool it doesn't have calls it.
	// A profile worker drops these (profileModeConfig).
	driver = workeradapter.WithInstructions(driver, sessionPrompts(os.Getenv))
	// Chosen before anything below builds an argv or env from it.
	activeHarness = builder
	start.Info("harness selected", "harness", string(harness))
	// Every harness runs its tools as the adapter's user, so the adapter is
	// made non-dumpable before any turn: those processes then can't read its
	// environment or memory, open its /proc fds (the harness's pipes, where a
	// forged event line could be written), or attach to it. A harness
	// process is unaffected: exec makes it dumpable again. Where it fails,
	// the harness is refused: every harness the worker runs depends on it.
	if err := protectAdapter(); err != nil {
		start.Error("the adapter could not be made non-dumpable; refusing the harness", "harness", string(harness), "err", err)
		return workeradapter.Config{}, false
	}

	originSeq, originSeqStated := originSeq(start)
	// delegateSocket feeds Config.DelegateSocket (commented in adapter.go):
	// it answers only the tool's own switch and knows nothing of
	// A2A_HARNESS_CMD, so with that override set the listener can start
	// while the harness it drives is never told the tool exists.
	delegateSocket := ""
	if delegateToolEnabled() {
		delegateSocket = workeradapter.DelegateSocketPath()
	}
	profileExecutor := os.Getenv(lib.EnvProfileExecutor) == "true"
	userMemorySocket := ""
	if !profileWorker && !profileExecutor {
		userMemorySocket = workeradapter.UserMemorySocketPath()
	}
	return workeradapter.Config{
		NATSURL:      natsURL,
		NATSUser:     os.Getenv("NATS_USER"),
		NATSPassword: os.Getenv("NATS_PASSWORD"),
		BusTokenFile: busTokenFile(),
		PodName:      os.Getenv(lib.EnvPodName),
		TaskID:       taskID,
		Profile:      profile,
		Session:      os.Getenv("A2A_SESSION"),
		Primer:       readPrimer(start),
		// Literal "true" only, like EnvClusterView.
		ProfileExecutor: profileExecutor,
		Namespace:       namespace,
		Scope:           scope,
		DelegateSocket:  delegateSocket,
		// A harness that takes its MCP servers in the stdin envelope
		// (core-agent) gets the delegate server, its grant and its
		// instruction there, per turn, rather than in argv.
		DelegateMCP:            sessionDelegateMCP(driver, delegateSocket),
		DelegateInstructions:   sessionDelegateInstructions(driver, delegateSocket),
		UserMemorySocket:       userMemorySocket,
		UserMemoryMCP:          sessionUserMemoryMCP(driver, userMemorySocket),
		UserMemoryInstructions: sessionUserMemoryInstructions(driver, userMemorySocket),
		// Unset means required: a submission with no capability is
		// refused. "false" is the mixed-version window only — a gateway
		// that predates the mint. It does not switch enforcement off; a
		// capability that is present is always checked. The comparison
		// itself is in capability.OptionalFromEnv, under a table test,
		// because writing it out here is how `!= "true"` gets in.
		CapabilityOptional: capability.OptionalFromEnv(),
		OriginSeq:          originSeq,
		OriginSeqStated:    originSeqStated,
		Driver:             driver,
		HarnessCommand:     harnessCommand(),
		HarnessEnv:         harnessEnv(),
		// Removed before each turn of a reused pod; see the field's comment.
		HarnessUserSettings: harnessUserSettings(),
		TaskDeadline:        envDuration("A2A_TASK_DEADLINE_SECONDS", defaultTaskDeadlineSeconds),
		KillGrace:           envDuration("A2A_KILL_GRACE_SECONDS", defaultKillGraceSeconds),
		Logger:              log,

		// The same argv with the delegate tool off, for a task that runs
		// without it whatever the pod was started with (a wake in a reused
		// pod; workeradapter's delegateOffForTask).
		HarnessCommandNoDelegate: harnessCommandWithoutDelegate(),
		// Literal "true" only, like EnvClusterView; a profile pod never
		// serves a second task, and validate refuses the pair.
		SessionReuse: os.Getenv(lib.EnvSessionReuse) == "true",
		// Literal "true" only, like EnvSessionReuse; validate refuses it
		// without reuse or beside a TASK_ID.
		Warm:           warm,
		WarmIdle:       envDurationOrZero(lib.EnvSessionWarmIdleSeconds),
		WarmStatusAddr: warmStatusAddr,
	}, true
}

// warmStatusHostPort is where a warm pod's adapter serves its status: the
// loopback interface only.
func warmStatusHostPort() string {
	return net.JoinHostPort(warmStatusHost, strconv.Itoa(lib.SessionWarmStatusPort))
}

func warmStatusURL() string {
	return "http://" + warmStatusHostPort() + lib.SessionWarmReadyPath
}

// warmReady is the warm pod's readiness probe: 0 once url answers 200,
// waiting up to wait for it (lib.SessionWarmReadyWaitSeconds says why), 1 if
// it never does.
func warmReady(url string, wait time.Duration) int {
	client := &http.Client{Timeout: warmReadyPoll}
	deadline := time.Now().Add(wait)
	for {
		if resp, err := client.Get(url); err == nil {
			_ = resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return 0
			}
		}
		if !time.Now().Before(deadline) {
			return 1
		}
		time.Sleep(warmReadyPoll)
	}
}

// envDurationOrZero reads a positive whole number of seconds from key, or
// zero when it is unset or not one.
func envDurationOrZero(key string) time.Duration {
	v := os.Getenv(key)
	if v == "" {
		return 0
	}
	n, err := strconv.Atoi(v)
	if err != nil || n <= 0 {
		fmt.Fprintf(os.Stderr, "ignoring bad %s=%q\n", key, v)
		return 0
	}
	return time.Duration(n) * time.Second
}

// sessionWriteRefusalDir is where a session pod with the cluster view keeps
// each turn's write-refusal record (Config.WriteRefusalDir): under the workdir,
// the pod's scratch emptyDir, which the harness's own kubectl wrapper can
// append to. Any other pod gets none: a profile pod's worker makes its own
// file, and a session pod with no cluster view runs no kubectl.
func sessionWriteRefusalDir(session, workdir string) string {
	if session == "" || os.Getenv(lib.EnvClusterView) != "true" {
		return ""
	}
	return filepath.Join(workdir, writeRefusalSubdir)
}

// sessionTurnCredentialFile is where a session pod writes each turn's
// credential (Config.TurnCredentialFile): CREDENTIAL_PROXY_SESSION_TOKEN_FILE
// as the gateway renders it, on the pod's tmpfs. A profile pod gets none, and
// neither does a path that isn't absolute.
func sessionTurnCredentialFile(session string, getenv func(string) string) string {
	if session == "" || getenv(lib.EnvProfileWorker) == "true" {
		return ""
	}
	p := strings.TrimSpace(getenv(workeradapter.EnvCredentialProxySessionToken))
	if p == "" || !filepath.IsAbs(p) || filepath.Clean(p) != p {
		return ""
	}
	return p
}

// sessionActiveSkillFile places a session pod's active-skill file beside
// TurnCredentialFile (on the pod's tmpfs task-token mount, off /scratch to
// avoid workspace clutter; tool children share the pod UID and inherit
// CREDENTIAL_PROXY_ACTIVE_SKILL_FILE, so spoofing is possible and harmless
// because attribution is metrics-only). Empty when the pod has no
// TurnCredentialFile (no cluster view or profile worker).
func sessionActiveSkillFile(turnCredentialFile string) string {
	return workeradapter.ActiveSkillPathForTokenFile(turnCredentialFile)
}

// sessionToolLists is a session pod's tool allowlist and denylist, whether
// it has the cluster view, and whether that view's Bash is allowed. The view
// is only on when Bash is actually allowed: an override that leaves it out
// keeps Bash disallowed and gets no prompt telling the model to use it.
func sessionToolLists(getenv func(string) string) (allowed, disallowed string, clusterView, bashView bool) {
	allowed = getenv("A2A_ALLOWED_TOOLS")
	disallowed = defaultDisallowedTools
	clusterView = getenv(lib.EnvClusterView) == "true"
	if allowed == "" {
		allowed = defaultAllowedTools
		if clusterView {
			allowed = clusterViewAllowedTools
		}
	}
	bashView = clusterView && allowsBash(allowed)
	if bashView {
		disallowed = clusterViewDisallowed
	}
	return allowed, disallowed, clusterView, bashView
}

// sessionPrompts is a session pod's system-prompt lines for its cluster
// access, before the delegate line, which goes only with the delegate tool.
// The no-cluster line keys on the view, not on Bash: a view pod whose
// override leaves Bash out still holds the broker's URL, token file and
// shims, so telling it they aren't there would be false. It gets neither.
func sessionPrompts(getenv func(string) string) []string {
	_, _, clusterView, bashView := sessionToolLists(getenv)
	switch {
	case bashView:
		return []string{clusterViewPrompt}
	case !clusterView && getenv(lib.EnvProfileExecutor) != "true":
		return []string{noClusterPrompt}
	}
	return nil
}

// harnessCommand builds the harness argv: the binary, the model and the
// turn budget. A session's tools, MCP servers and system-prompt lines aren't
// argv: core-agent takes them in each turn's stdin envelope (the session
// grant, Config.DelegateMCP and the instructions; harness_coreagent_policy.go
// and the driver), so a session pod and a profile worker build the same
// argv. A2A_HARNESS_CMD overrides the whole argv (tests, stubs);
// A2A_HARNESS_EXTRA_ARGS appends without replacing.
func harnessCommand() []string {
	if cmd := os.Getenv("A2A_HARNESS_CMD"); cmd != "" {
		return strings.Fields(cmd)
	}
	path := os.Getenv("A2A_HARNESS_PATH")
	if path == "" {
		path = activeHarness.defaultPath()
	}
	model := os.Getenv("A2A_MODEL")
	if model == "" {
		model = defaultModel
	}
	// The turn budget isn't argv: core-agent takes it in each turn's
	// envelope (coreAgentMaxTurns, selectHarness).
	return activeHarness.command(harnessSpec{
		path:       path,
		model:      model,
		extra:      strings.Fields(os.Getenv("A2A_HARNESS_EXTRA_ARGS")),
		turnBudget: harnessTurnBudget(),
	})
}

// profileHarnessCommand is a profile worker's base argv, harnessCommand's:
// the persona's rendering supplies the tools, MCP servers and instructions
// for each task (worker-adapter/profile.go), in the envelope.
func profileHarnessCommand() []string {
	return harnessCommand()
}

// harnessTurnBudget is harnessSpec.turnBudget from the same variables
// Config.TaskDeadline and Config.KillGrace read. A profile worker's task
// deadline comes from its offer and can be shorter; the adapter's own
// deadline still bounds that task, and only the harness's clean ending is
// lost.
func harnessTurnBudget() time.Duration {
	return envDuration("A2A_TASK_DEADLINE_SECONDS", defaultTaskDeadlineSeconds) -
		envDuration("A2A_KILL_GRACE_SECONDS", defaultKillGraceSeconds)
}

// delegateToolEnabled is the delegate tool's single switch: everything that
// advertises or starts it (the Config wiring in configFromEnv and the socket
// listener it feeds) reads this and nothing else, so A2A_DELEGATE_TOOL=off is
// one decision rather than several that could drift apart.
func delegateToolEnabled() bool {
	return os.Getenv(lib.EnvDelegateTool) != "off"
}

// harnessCommandWithoutDelegate is the argv for a turn without the delegate
// tool (a wake), Config.HarnessCommandNoDelegate. The delegate server travels
// in the envelope, not the argv, so it is harnessCommand's; the field stays
// for the adapter's wake path until the driver work that reads it is
// simplified (#7795).
func harnessCommandWithoutDelegate() []string {
	return harnessCommand()
}

// harnessUserSettings is the settings file the harness reads for its user
// source, removed before each turn of a reused pod, or "" when there is none
// to find.
func harnessUserSettings() string {
	return activeHarness.userSettings(os.Getenv)
}

// checkSessionPersona checks the persona in dir against b's scope.
func checkSessionPersona(b harnessBuilder, dir string, log *slog.Logger) error {
	return workeradapter.CheckSessionHome(dir, b.personaCovers, log)
}

// harnessConfigDir is the directory holding the active harness's shipped
// persona (core-agent's persona directory, by role), or "" when it isn't
// known.
func harnessConfigDir() string {
	return activeHarness.configDir(os.Getenv)
}

// allowsBash reports whether a harness --allowedTools value names Bash, bare
// or as a pattern such as Bash(kubectl:*). The harness takes the list comma-
// or space-separated.
func allowsBash(allowed string) bool {
	for _, tool := range strings.FieldsFunc(allowed, func(r rune) bool { return r == ',' || r == ' ' }) {
		if tool == "Bash" || strings.HasPrefix(tool, "Bash(") {
			return true
		}
	}
	return false
}

// busTokenFile is where the adapter reads its bus credential, or "" for the
// static-credential path.
//
// Keyed on A2A_POD_NAME rather than on the file existing, because the two
// arrive together from the same pod spec and a missing file with the env set
// is a mount that failed — which should refuse at connect naming the path,
// not fall back to a credential this pod was deliberately not given.
func busTokenFile() string {
	if os.Getenv(lib.EnvPodName) == "" {
		return ""
	}
	if p := os.Getenv(lib.EnvBusTokenFile); p != "" {
		return p
	}
	return lib.BusTokenPath
}

// busCredentialEnv names the pod env the harness must not inherit. The
// adapter is the only thing in this pod with any business talking to the bus,
// and the harness is a model-directed subprocess with Read in its tool
// surface, so anything left in its environment is a prompt injection away
// from the bus.
//
// This list is no longer the defence it was, and it is worth being exact
// about why. It never worked: the adapter is PID 1 and the harness is its
// child at the same UID, so /proc/1/environ hands the harness the adapter's
// environment whatever this list says (gke-labs#1270). What closed that hole
// is the credential changing shape — a projected token, bound to this pod,
// good only for this session's own subjects. The list stays as tidiness, and
// as defence in depth on the by-hand static-credential path above.
//
// NATS_PASSWORD and NATS_USER stay listed even though the spawner no longer
// sets them. A name is removed from a list like this when it can never appear
// again, not when the current renderer stopped emitting it.
var busCredentialEnv = []string{"NATS_PASSWORD", "NATS_USER", "NATS_URL"}

// harnessEnv is the subprocess environment: the pod env minus the bus
// credential, as the active harness takes it (harnessBuilder.env).
// core-agent's withholds every model route; its model calls go through the
// adapter's loopback gateway proxy (startHarnessGateway).
func harnessEnv() []string {
	withheld := make(map[string]bool, len(busCredentialEnv))
	for _, key := range busCredentialEnv {
		withheld[key] = true
	}
	var env []string
	for _, kv := range os.Environ() {
		if i := strings.Index(kv, "="); i > 0 && withheld[kv[:i]] {
			continue
		}
		env = append(env, kv)
	}
	return activeHarness.env(env)
}

// originSeq reads the submission's stream sequence from the pod env, and
// reports separately whether the spawner said anything at all.
//
// Unparseable is treated as the sentinel rather than as a boot failure: the
// worst it costs is the scan the older spawners already get, whereas refusing
// to start would turn a typo in one env var into a dead session.
func originSeq(log *slog.Logger) (uint64, bool) {
	raw := os.Getenv(lib.EnvOriginSeq)
	if raw == "" {
		return 0, false
	}
	if raw == lib.OriginSeqUnknown {
		return 0, true
	}
	seq, err := strconv.ParseUint(raw, 10, 64)
	if err != nil || seq == 0 {
		log.Warn("ignoring unusable origin sequence", lib.EnvOriginSeq, raw)
		return 0, true
	}
	return seq, true
}

func envDuration(key string, defSeconds int) time.Duration {
	if v := os.Getenv(key); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n > 0 {
			return time.Duration(n) * time.Second
		}
		fmt.Fprintf(os.Stderr, "ignoring bad %s=%q\n", key, v)
	}
	return time.Duration(defSeconds) * time.Second
}

// readPrimer reads the conversation so far from the file the spawner mounts
// (lib.EnvPrimerFile). Unset or missing is a first turn, not an error: a pod
// from a spawner older than the mount, or one started by hand. A read error
// is logged and the turn runs without it, since a turn with no context
// beats no turn.
func readPrimer(log *slog.Logger) string {
	path := os.Getenv(lib.EnvPrimerFile)
	if path == "" {
		return ""
	}
	b, err := os.ReadFile(path) // #nosec G304 G703 -- the spawner's own mount path (lib.EnvPrimerFile)
	if err != nil {
		if !os.IsNotExist(err) {
			log.Warn("could not read the transcript primer; this turn runs without the conversation so far", "path", path, "error", err)
		}
		return ""
	}
	return string(b)
}

// envOrDefaultFrom is getenv(key), or def when that is empty.
func envOrDefaultFrom(getenv func(string) string, key, def string) string {
	if v := getenv(key); v != "" {
		return v
	}
	return def
}

// envOrDefault is the variable's value, or def when it's unset.
func envOrDefault(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

// selfPath is this binary's path, for the harness to launch it again as an
// MCP server (`mcp`, `mcp-relay`): the image's install path when the running
// executable can't be found.
func selfPath() string {
	self, err := os.Executable()
	if err != nil || self == "" {
		return "/usr/local/bin/worker-adapter"
	}
	return self
}

// protectAdapter is workeradapter.ProtectProcess, swapped in tests.
var protectAdapter = workeradapter.ProtectProcess

// selectHarness picks the pod's harness: lib.EnvHarness, else on a profile
// worker lib.EnvProfileHarness (its older name), else core-agent, the
// harness the worker image carries. It returns the harness's stream driver
// and argv builder. claude-code, the prototype harness removed from the
// image, is refused, as is a value the worker doesn't know: a typo would
// otherwise run the wrong harness without a word.
func selectHarness(getenv func(string) string) (persona.Harness, workeradapter.Driver, harnessBuilder, error) {
	h := persona.Harness(getenv(lib.EnvHarness))
	if h == "" && getenv(lib.EnvProfileWorker) == "true" {
		h = persona.Harness(getenv(lib.EnvProfileHarness))
	}
	if h == "" {
		h = persona.CoreAgent
	}
	driver, err := workeradapter.DriverFor(h)
	if err != nil {
		return "", nil, nil, err
	}
	// Antigravity runs without the per-task HOME locking and workspace scrub
	// it needs, so only a pod that says it accepts that may select
	// it: a test, or a deliberate dev run. Nothing in the operator or chart
	// sets it to allow. Where the operator renders A2A_HARNESS, it renders
	// this one empty beside it, so the worker image's own ENV can't set it
	// there: on a profile worker whose profile names spec.harness.type
	// (#6832), and on session pods. Elsewhere only the pod
	// spec or the image's ENV can set it; a profile with no type gets
	// neither variable, by design, since its image is already trusted code.
	// core-agent needs no waiver: it runs one turn per process, behind the
	// turn-boundary check, with the adapter non-dumpable and its tool
	// children's environment allowlisted.
	if driver.Harness() == persona.Antigravity && getenv(lib.EnvHarnessUnisolated) != lib.HarnessUnisolatedAllow {
		return "", nil, nil, fmt.Errorf("harness %q is experimental and runs without its isolation; set %s=%s to run it anyway",
			driver.Harness(), lib.EnvHarnessUnisolated, lib.HarnessUnisolatedAllow)
	}
	builder, err := builderFor(driver.Harness())
	if err != nil {
		return "", nil, nil, err
	}
	// core-agent's tool grant travels in every turn's envelope, so the
	// driver carries it. A session pod's is its allowlist; one that doesn't
	// map or render stops the worker here rather than running with every
	// tool refused. A profile worker's comes from its persona, not the
	// session allowlist, so it starts with an empty grant (every tool
	// refused) until the persona's is set.
	if driver.Harness() == persona.CoreAgent {
		var p coreagentwire.Policy
		if getenv(lib.EnvProfileWorker) != "true" {
			var err error
			if p, err = coreAgentSessionGrant(getenv, envOrDefaultFrom(getenv, "A2A_WORKDIR", defaultWorkdir)); err != nil {
				return "", nil, nil, &toolGrantError{harness: driver.Harness(), err: err}
			}
		}
		maxTurns, err := coreAgentMaxTurns(getenv)
		if err != nil {
			return "", nil, nil, err
		}
		driver = workeradapter.WithMaxTurns(workeradapter.NewCoreAgentDriver(p, nil), maxTurns)
	}
	// A harness with no default path in the image needs one named, unless a
	// test replaces the whole argv. Refused here, at startup, rather than at
	// the first task's exec.
	if builder.defaultPath() == "" && getenv("A2A_HARNESS_PATH") == "" && getenv("A2A_HARNESS_CMD") == "" {
		return "", nil, nil, fmt.Errorf("harness %q has no default path in this image; set A2A_HARNESS_PATH", driver.Harness())
	}
	return driver.Harness(), driver, builder, nil
}

// toolGrantError is selectHarness refusing a harness's tool grant, as
// distinct from refusing the harness: configFromEnv logs it under its own
// message.
type toolGrantError struct {
	harness persona.Harness
	err     error
}

func (e *toolGrantError) Error() string {
	return fmt.Sprintf("the tool grant for harness %q: %v", e.harness, e.err)
}

func (e *toolGrantError) Unwrap() error { return e.err }

// builderFor is the argv and env builder for a harness that has a driver. A
// harness with a driver but no builder is an error, never another harness's
// argv and env under its driver.
func builderFor(h persona.Harness) (harnessBuilder, error) {
	switch h {
	case persona.Antigravity:
		return agyBuilder{}, nil
	case persona.CoreAgent:
		return coreAgentBuilder{}, nil
	}
	return nil, fmt.Errorf("harness %q has no argv builder", h)
}

// delegateMCPSubcommand is the subcommand this binary serves the delegate MCP
// server under (main's dispatch, and sessionDelegateMCP's server).
const delegateMCPSubcommand = "mcp"

// sessionDelegateMCP is a session pod's delegate server for a harness that
// takes its MCP servers in the stdin envelope (core-agent): this binary's
// delegate subcommand at the pod's socket, under the reserved name, with the
// one delegate tool. The adapter adds it to a turn that may delegate, with
// that turn's socket, targets, grant and instruction. Nil for any other
// harness, or with the tool off.
func sessionDelegateMCP(driver workeradapter.Driver, socket string) *persona.MCPServer {
	if driver == nil || driver.Harness() != persona.CoreAgent || socket == "" {
		return nil
	}
	return &persona.MCPServer{
		Name: persona.ReservedServer, Command: selfPath(), Args: []string{delegateMCPSubcommand},
		Env: map[string]string{workeradapter.EnvDelegateSocket: socket}, Tools: []string{workeradapter.DelegateToolName},
	}
}

// sessionDelegateInstructions is the line that tells a core-agent session's
// model of the delegate tool, added on exactly the turns that get
// sessionDelegateMCP. Nil wherever that is nil.
func sessionDelegateInstructions(driver workeradapter.Driver, socket string) []string {
	if sessionDelegateMCP(driver, socket) == nil {
		return nil
	}
	return []string{delegatePrompt}
}

// sessionUserMemoryMCP is a session pod's conversational memory server for a
// core-agent harness. The adapter attaches it per turn only when the gateway
// submission carries lib.UserMemoryEnabledPart.
func sessionUserMemoryMCP(driver workeradapter.Driver, socket string) *persona.MCPServer {
	if driver == nil || driver.Harness() != persona.CoreAgent || socket == "" {
		return nil
	}
	return &persona.MCPServer{
		Name:    workeradapter.UserMemoryMCPServer,
		Command: selfPath(),
		Args:    []string{workeradapter.UserMemoryMCPCommand},
		Env:     map[string]string{workeradapter.EnvUserMemorySocket: socket},
		Tools:   workeradapter.UserMemoryTools(),
	}
}

// sessionUserMemoryInstructions is the system-prompt line for conversational
// memory tools, added on exactly the turns that attach sessionUserMemoryMCP.
func sessionUserMemoryInstructions(driver workeradapter.Driver, socket string) []string {
	if sessionUserMemoryMCP(driver, socket) == nil {
		return nil
	}
	return []string{userMemoryPrompt}
}
