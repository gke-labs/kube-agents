// Package hermesbridge is the stand-in executor for tasks addressed to the
// platform profile: it consumes a2a.tasks.{profile}.*.in, answers each task
// as a turn on the pod's Hermes API server (one session per contextId), and
// publishes the payload spec's lifecycle events with the answer as the result
// artifact. A follow-up message that arrives mid-task is queued and run as
// the next turn in the same session. The package still holds the original
// cli executor (one `hermes -p {profile} chat -Q --query=<prompt>` per task,
// which cannot continue a session and refuses a follow-up no-resume), but the
// daemon does not offer it: the bridge image carries no Hermes to run, and
// only this package's tests select it. That executor is test-only code
// awaiting removal (ExecutorCLI in api.go says what removal takes). It is
// scaffolding for the Hermes-first world - when the stage-3 dispatcher and
// the W4 worker adapter land, the bridge retires. Design:
// a2a/docs/hermes-bridge.md.
package hermesbridge

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"github.com/nats-io/nuid"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatanswer"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
	"github.com/gke-labs/kube-agents/a2a/lib/stepmsg"
	"github.com/gke-labs/kube-agents/a2a/lib/taskguard"
)

const (
	// taskQueueCapacity bounds the accepted-but-not-started queue; hitting
	// it on a playground bridge is a fault, not load.
	taskQueueCapacity = 1024
	// steerQueueCapacity bounds the follow-ups one task queues in total,
	// those whose turn has started or that left the queue refused included,
	// not just those waiting: a task runs at most this many follow-ups, so
	// at most this many turns past the opening one. The number is the
	// worker adapter's steer bound (16). The next one is refused queue-full
	// with a notice, never dropped silently.
	steerQueueCapacity = 16
	// seenRefusedCapacity bounds the refused follow-ups a run remembers for
	// redelivery (taskRun.seenRefused). A queued one is remembered for the
	// task's life, at most steerQueueCapacity of them: forgotten, its
	// redelivery could run a second turn. A refused one forgotten costs at
	// most a second refusal notice for a redelivery, and a redelivery
	// comes within the durable's ack wait, so the oldest go first.
	seenRefusedCapacity = 4 * steerQueueCapacity
	// stderrTailBytes and stdoutTailBytes are how much of each stream a
	// failed task's status message carries. stdout matters on failure too:
	// `hermes chat -Q` prints a failed turn's final_response (its own
	// "Error: …" summary when the retries gave up) on stdout and exits 1,
	// so a terminal that kept stderr alone threw the diagnosis away (#2036).
	// The cli executor keeps that tail in a writer of its own beside the
	// capped answer buffer, so it is the stream's end whether or not the
	// answer went past cliStdoutCap: the error is printed last, after any
	// dump the cap dropped.
	stderrTailBytes = 2048
	stdoutTailBytes = 2048
	// failureScrubWindowBytes is how much of each stream's end the cli
	// executor keeps for a failed run's terminal: the window is scrubbed
	// as an answer is (scrubAnswer) and only then cut to the tail sizes
	// above, as the api executor scrubs a body before its tail, so a
	// private key whose armour header is further from the end than the
	// tail, or a value or label the cut would split, is still read whole.
	// A secret a byte of which reaches the quoted tail is read whole when
	// it starts within the window: up to 62 KiB before the tail.
	failureScrubWindowBytes = 64 << 10
	// cliStdoutCap bounds what the cli executor keeps of a child's stdout,
	// which is the answer it publishes as the result artifact: the api
	// executor's apiResponseCap, so the two executors refuse the same size.
	// The buffer keeps the first cliStdoutCap bytes and counts the rest, so
	// a child that prints without end (a tool's dump echoed into the answer)
	// cannot grow the bridge's heap past it, and a run that wrote past it
	// ends hermes-cli-oversize rather than completing with a cut answer.
	cliStdoutCap = apiResponseCap
	// publishErrTailBytes bounds the publish error a bus-publish-failed
	// terminal quotes. The tail, because a wrapped error ends in its cause.
	publishErrTailBytes = 2048
	// rateLimitedExitCode is EX_TEMPFAIL, the code Hermes exits with when a
	// turn gave up on the provider's rate limit; the terminal names it so a
	// quota storm is not graded as the persona's failure.
	rateLimitedExitCode = 75
	// The task lookups behind handleMessage and cancelOrphan retry, because
	// the lib acks after the handler returns and exposes no nak, so a
	// transient read failure used to drop the delivery for good (#2043).
	// Two schedules, because the two reads meet different faults. A new
	// submission has no events, so its lookup is answered by the direct
	// horizon gets without opening a consumer and cannot meet the TASKS
	// consumer cap; what it can meet is a bus hiccup on those gets, worth one
	// quick retry and no more, since the durable's handler is serial and a
	// long wait here holds every other delivery behind a message that ends
	// as "ignoring" anyway. An orphan's cancel reads a task that has events,
	// which opens the consumer and can be refused at the cap; that refusal
	// clears when the consumers holding the cap are reaped, after the lib's
	// inactive threshold (lib.EphemeralConsumerInactiveThreshold, 5s), so
	// its waits (1s, 2s, 3s) outlast it.
	submissionLookupAttempts = 2
	submissionLookupBackoff  = 200 * time.Millisecond
	cancelLookupAttempts     = 4
	cancelLookupBackoff      = time.Second
	// finalizePublishTimeout bounds the result publish of one finalize (and
	// the hand-off artifact after it), and the turn and usage artifacts'
	// own publishes; it must outlast a NATS reconnect, not a task.
	finalizePublishTimeout = 20 * time.Second
	// terminalPublishTimeout bounds a terminal publish, a finalize's and the
	// panic path's. A finalize opens it as a window of its own, so a result
	// that used all of finalizePublishTimeout leaves the terminal its full
	// time; it too must outlast a NATS reconnect. A finalize on a stalled bus therefore holds the run for up
	// to the two together.
	terminalPublishTimeout = 20 * time.Second
	// registryClearTimeout bounds the KV delete after a terminal publish.
	registryClearTimeout = 10 * time.Second
	// lookAheadTimeout bounds the worker's pre-spawn read of the task's in
	// subject. A read that outlives it is a read failure, and a read failure
	// spawns: the bound keeps a slow bus from parking a worker slot, it never
	// drops the task.
	lookAheadTimeout = 10 * time.Second
	// steerNoticeTimeout bounds the steer notices of one call (a follow-up's
	// one notice, or the refusals of a closing queue). They publish outside
	// run.mu, so a stalled bus holds no lock a kill needs; what waits is
	// whatever orders itself behind them (noticeMu) and, because the
	// consumer runs one handler at a time, a cancel delivered behind the
	// stalled one. The bound keeps that wait finite.
	steerNoticeTimeout = 10 * time.Second

	shutdownReason            = "reason: bridge-shutdown - the bridge was terminated while this task was in flight"
	canceledBeforeStartReason = "reason: canceled-before-start"
)

// sessionIDLine is the last thing `hermes chat -Q` writes on stderr:
// "session_id: <id>". The id finds the transcript under the profile's session
// store, which is the evidence the status message cannot carry whole.
var sessionIDLine = regexp.MustCompile(`(?m)^session_id:[ \t]*(\S+)`)

// Config wires one bridge. Zero values get playground defaults in Run.
type Config struct {
	// NATSURL is the bus address.
	NATSURL string
	// Profile is the addressee token the bridge executes for ("platform").
	Profile string
	// Executor is how a task runs: ExecutorAPI posts it as a turn in the
	// conversation's Hermes session through the pod's API server;
	// ExecutorCLI spawns Command per task (api.go has the why). The zero
	// value is ExecutorCLI, so a bridge under test calls no server it did
	// not ask for; the daemon runs ExecutorAPI and refuses ExecutorCLI,
	// which is test-only code awaiting removal.
	Executor string
	// APIURL, APIKey and APIModel are the API executor's endpoint, bearer
	// token (the pod's API_SERVER_KEY, which the server needs before it
	// honours the session headers) and model name. URL and model default
	// to DefaultAPIURL and DefaultAPIModel; the key has no default.
	APIURL   string
	APIKey   string
	APIModel string
	// RouteURL and RouteKey are the session-kv server the API executor
	// records each turn's conversation route with, and its bearer
	// (route.go). An empty RouteURL records nothing: a bridge under test
	// calls no server it did not ask for. The daemon sets DefaultRouteURL.
	RouteURL string
	RouteKey string
	// The channels this install's chat backend serves, which an incident
	// write must name (report_incident.go): the Slack and Google Chat home
	// channels from the CR, and the files the Slack and Google Chat homes a
	// gateway learned are projected into. Empty serves none, and every
	// write is refused.
	IncidentSlackHome     string
	IncidentGchatHome     string
	IncidentSlackHomeFile string
	IncidentGchatHomeFile string
	// IncidentDestinationsFile is the schedule destinations table, whose
	// channels an incident write may also name
	// (report_incident_destinations.go). Empty reads no table. The daemon
	// sets DefaultIncidentDestinationsFile.
	IncidentDestinationsFile string
	// InjectRoute records an inject door conversation's route too
	// (route.go, InjectRouteFromEnv): set only on an eval install, where
	// the operator names the inject platform in A2A_NOTIFY_CONVERSATIONS.
	InjectRoute bool
	// CardWaitStoreRestart is how long the card wait tolerates a session
	// store that refuses connections before the refusals count as failed
	// polls (kanban.go, storeRestartTolerated); zero is
	// DefaultCardWaitStoreRestart. Its own figure, not APIConnectRetry:
	// that one bounds how long a task waits to start, this one how long a
	// finished turn keeps waiting on its cards through a restart.
	CardWaitStoreRestart time.Duration
	// CardStopTimeout bounds a card stop's request to session-kv
	// (cardstop.go); zero is DefaultCardStopTimeout. The wait for the
	// session's turn before it is bounded apart (cardStopTurnWait).
	CardStopTimeout time.Duration
	// APIConnectRetry is how long a refused connection is retried: to the
	// API server, before the task ends hermes-api-unreachable, and to the
	// session-kv store, before a route, origin or pushed-report request
	// fails (storeDo); zero is DefaultAPIConnectRetry.
	APIConnectRetry time.Duration
	// APIRunCapRetry is how long a turn the API server refused before the
	// turn started, at its concurrent-run cap or while its gateway drains, is
	// retried (sendTurn). The retry ends sooner at half the time the task's
	// deadline (or a card synthesis turn's own timeout) leaves, and on a
	// cancel or a shutdown. Zero is DefaultAPIRunCapRetry.
	APIRunCapRetry time.Duration
	// ActivitySecret signs the API executor's hook deliveries: the pod's
	// managed config carries one hooks.outbound entry for the whole
	// gateway with secret_env A2A_ACTIVITY_SECRET, and the door attributes
	// a delivery to a task by the session id in its payload. Empty leaves
	// the API executor's tasks without a trace (the CLI executor's children
	// carry their own per-task key either way).
	ActivitySecret string
	// Command is the CLI executor's invocation prefix; the task prompt is
	// appended as the final argument, or replaces a trailing -q as one
	// "--query=<prompt>" token (promptArgv). Default: ["hermes", "-p",
	// <profile>, "chat", "-Q", "-q"].
	Command []string
	// Concurrency caps simultaneous tasks, hermes subprocesses or API
	// requests (default 2, the platform profile's concurrency in the
	// profiles spec).
	Concurrency int
	// TaskDeadline is the task's wall-clock ceiling, spanning every
	// follow-up turn (default 7200s, matching the platform profile's
	// activeDeadlineSeconds). The cli executor counts it from the
	// subprocess's spawn; the API executor from when a worker takes the
	// task, before its wait for the session's previous turn.
	TaskDeadline time.Duration
	// KillGrace is SIGTERM-to-SIGKILL grace on cancel/deadline (default 10s).
	KillGrace time.Duration
	// KVBucket holds the in-flight registry the sweep reads (default
	// "runtime-state", the provisioned bucket).
	KVBucket string
	// DurablePrecreated binds the intake to the durable the provision Job
	// created rather than creating it (#4173): the operator sets
	// BRIDGE_DURABLE_PRECREATED=true beside a grant that denies this
	// principal the create on that name. Off, the bridge creates it as before.
	DurablePrecreated bool
	// BusWaitMax caps the backoff between attempts to reach the bus and the
	// runtime-state bucket in New (default DefaultBusWaitMax). A bus that is
	// not there yet (an install whose provisioning Job has not run) is waited
	// for rather than exited on, so the operator can render the bridge from
	// its first pass and the agent pod rolls once (#5962).
	BusWaitMax time.Duration
	// ResultChunkSize bounds one result artifact-update's text part so a
	// large answer never trips the client-side max-message-size gate
	// (default 256KiB).
	ResultChunkSize int
	// ActivityListen is the loopback address of the activity door, where
	// hermes's outbound webhooks deliver the persona's tool calls
	// (activity.go). Empty leaves the door closed: no listener, no key in
	// the child's environment, no activity artifact. The daemon defaults it
	// to DefaultActivityListen; the zero value here is "off" so a bridge
	// under test binds nothing it did not ask for.
	ActivityListen string
	// ManagedScopeDir is hermes's managed scope as this process sees it:
	// the directory whose config.yaml and .env each child's own scope is
	// copied from before the hook is added (activity.go). Empty means
	// nothing to copy and a hook-only scope; the daemon resolves it from
	// $HERMES_MANAGED_DIR, else /etc/hermes (cmd/hermes-bridge), so the
	// library reads no environment and a test's bridge copies nothing from
	// the machine it runs on.
	ManagedScopeDir string
	// ScratchDir holds the per-task managed scopes (default: hermes-bridge
	// under the temp dir). Each is removed when its child exits.
	ScratchDir string
	// ProgressInterval is the heartbeat cadence on the progress artifact.
	// Zero takes the default (60s), as every other field here does; a
	// negative value turns the heartbeat off. The daemon maps its
	// environment's 0 to that, since "0 seconds" can only mean off there.
	ProgressInterval time.Duration
	// Scope is the resource path this executor operates in, and it is what
	// the capability is checked against: not "may this capability do
	// anything" but "may it execute here". It has to be a scope the
	// gateway's ceiling contains, which for an unconfigured install is
	// `namespace/<the agent's namespace>`; the bridge shares that pod, so
	// the two agree by construction. Resolved by the caller, never
	// defaulted here — an executor that invented its own scope would be
	// answering the question it was asked to pose.
	Scope capability.Scope
	// CapabilityOptional governs exactly one thing: what a submission with
	// no capability at all means. Zero value — the safe one — refuses it.
	// Set, it executes and says so at WARN. That is the mixed-version
	// window: a gateway that predates the mint in front of an executor
	// that enforces it, and nothing else.
	//
	// It is NOT a switch for enforcement. A capability that is present is
	// always checked and its refusal is always honoured; there is no
	// configuration in which this bridge runs work a verifier refused.
	CapabilityOptional bool
	// NATSOptions carries credentials etc; applied to both connections.
	NATSOptions []nats.Option
	Logger      *slog.Logger
}

func (c *Config) defaults() {
	if c.Profile == "" {
		c.Profile = "platform"
	}
	if len(c.Command) == 0 {
		// -Q is hermes's programmatic mode: no banner, no spinner, no TUI
		// box around the answer - stdout is the response.
		c.Command = []string{"hermes", "-p", c.Profile, "chat", "-Q", "-q"}
	}
	if c.Executor == "" {
		c.Executor = ExecutorCLI
	}
	if c.APIURL == "" {
		c.APIURL = DefaultAPIURL
	}
	if c.CardStopTimeout <= 0 {
		c.CardStopTimeout = DefaultCardStopTimeout
	}
	if c.APIConnectRetry <= 0 {
		c.APIConnectRetry = DefaultAPIConnectRetry
	}
	if c.APIRunCapRetry <= 0 {
		c.APIRunCapRetry = DefaultAPIRunCapRetry
	}
	if c.CardWaitStoreRestart <= 0 {
		c.CardWaitStoreRestart = DefaultCardWaitStoreRestart
	}
	if c.BusWaitMax <= 0 {
		c.BusWaitMax = DefaultBusWaitMax
	}
	if c.APIModel == "" {
		c.APIModel = DefaultAPIModel
	}
	if c.Concurrency <= 0 {
		c.Concurrency = 2
	}
	if c.TaskDeadline <= 0 {
		c.TaskDeadline = 7200 * time.Second
	}
	if c.KillGrace <= 0 {
		c.KillGrace = 10 * time.Second
	}
	if c.KVBucket == "" {
		c.KVBucket = "runtime-state"
	}
	if c.ResultChunkSize <= 0 {
		c.ResultChunkSize = 256 * 1024
	}
	if c.ProgressInterval == 0 {
		c.ProgressInterval = DefaultProgressInterval
	}
	if c.ScratchDir == "" {
		c.ScratchDir = filepath.Join(os.TempDir(), "hermes-bridge")
	}
	if c.Logger == nil {
		c.Logger = slog.Default()
	}
}

// runState is a task's position in the bridge, guarded by taskRun.mu.
type runState int

const (
	statePending runState = iota // accepted, submitted published, queued
	stateRunning                 // subprocess spawned
	stateDone                    // terminal event published
)

type taskRun struct {
	origin *lib.Envelope
	exec   *lib.TaskExecution

	// noticeMu orders this run's status publishes that cannot ride under
	// mu: every steer notice, the working status, and finalize, which holds
	// it from its first look at the run to the terminal. A notice decided
	// under mu is published under noticeMu with mu released, so a stalled
	// bus never holds mu - a cancel's kill still runs - while finalize,
	// queued behind noticeMu, still writes its terminal after every notice.
	// Lock order: noticeMu, then mu; never the reverse.
	noticeMu sync.Mutex
	// mu guards state, proc, killTimers and killedAt - and is held across the
	// finalize's terminal publish: whoever holds it sees the true state.
	mu         sync.Mutex
	state      runState
	proc       *exec.Cmd
	killTimers []*time.Timer
	// killedAt is when killGroup first signalled the process group: the
	// deadline or a cancel. Under mu. Zero for a run that exited on its own
	// or was killed by shutdownTasks, whose own finalize wins before the
	// bounded reap ends, so there is no reason left to note it in.
	killedAt time.Time
	// cancelReq ends the API executor's request (api.go); nil outside one.
	// Under mu like proc, which it is the counterpart of.
	cancelReq context.CancelFunc
	// cancelCheck ends the capability check in flight for this run
	// (checkContext); nil outside one. Under mu. The check can wait out
	// capability.DefaultReachWindow for a verifier it cannot reach; a
	// cancel ends that wait rather than leaving a worker on it.
	cancelCheck context.CancelFunc

	// steers are the follow-ups waiting for the current turn to end, oldest
	// first. steersQueued counts every follow-up this run has queued, the
	// ones since taken off steers included, and is what steerQueueCapacity
	// bounds: the task's total, not what waits at one moment. seenSteers is
	// the follow-up envelopes this run has answered, so a redelivery is
	// answered once: every queued one, and the newest seenRefusedCapacity
	// refused ones, oldest first in seenRefused (rememberSteerLocked).
	// turnsClosed is set when the worker has chosen the current answer as
	// the deliverable (nothing queued to run) or finalize began: a
	// follow-up after the first is refused task-ending, never queued behind
	// a terminal. One after finalize began waits on noticeMu, finds the run
	// done and is dropped with a warning; the gateway's relay reports it as
	// missed. All three under mu.
	steers       []*lib.Envelope
	steersQueued int
	seenSteers   map[string]bool
	seenRefused  []string
	turnsClosed  bool
	// turn is the follow-up turn whose request is in flight or done, set
	// under mu as its follow-up leaves the queue (apiTurn); 0 until the
	// first follow-up's. shutdownTasks names it in its terminal, as
	// finalizeAPIError does.
	turn int
	// workingSent is set once the working status is on the stream
	// (publishWorking), under mu: a notice reads it for the task's current
	// state, so none can say submitted after working.
	workingSent bool
	// answerHeld is set, under mu, while the API executor's worker holds a
	// turn's finished answer that is not yet on the stream: from the
	// response until the next turn's request is sent, or the answer goes
	// out as the result. shutdownTasks leaves such a run to its worker,
	// which publishes the answer before any terminal (the capability check
	// and the turn artifact between two turns take time).
	answerHeld bool
	// terminalTried is set, under mu, once a terminal publish for this run
	// has been made, whether or not it went out (one that did not is the
	// sweep's). A recovered panic (panic.go) reads it to tell a finalize
	// that panicked after stateDone, with no terminal written, from one
	// that finished.
	terminalTried bool

	// panicked is set when a recovered panic touched this run (panic.go):
	// every later finalize ends it failed with taskguard.Reason and
	// publishes no answer, and no further turn artifact goes out.
	panicked atomic.Bool

	canceled    atomic.Bool
	deadlineHit atomic.Bool
	// cardStopSent is set by whichever path first asks session-kv to stop
	// this run's cards on a cancel: the in-turn wait's held terminal
	// (finalizeWaitCanceled) or a deferred markRunCanceled. One POST per
	// canceled run, and one on every canceled run that filed cards.
	cardStopSent atomic.Bool

	// act is the task's side of the activity door (activity.go): its
	// signing key, the calls seen, the heartbeat's lifecycle. Stored before
	// the subprocess starts, so no delivery can precede it, and atomic
	// because the door reads it with no lock held, after copying the runs
	// under b.mu, while the worker writes it under mu - the two locks never
	// nest, on purpose.
	act atomic.Pointer[activityState]

	// routeRecorded says this task's conversation route is in session-kv
	// (route.go), the one way a card it files reports back; set by the api
	// executor before its first turn, never by the cli one.
	routeRecorded atomic.Bool
	// cardsCarried says a card this task filed is still running as far as
	// its card waits know: the last wait left one running, or gave up on
	// the board with an earlier turn's card carried. Set by the api
	// executor after the wait of each turn that waits on its cards
	// (waitsForCardsInTurn: console, MCP, A2A door, a session's single
	// delegated child with via.waitCards on any route; runTaskAPI), where cardsFiled is cleared at every turn's
	// start, so it says nothing of an earlier turn's card; never by the cli
	// one or on any other chat turn, whose cardsFiled nothing clears.
	cardsCarried atomic.Bool
	// cardsAnswered says the last card wait (waitForKanbanCards) settled
	// the cards it saw, every one completed with a result
	// (cardsReportPosted), and answered with their reports alone, joined
	// (answerIsTheReports). Reset at the start of every wait.
	// publishHandoff reads it for a delegated child (HandoffCardsReported).
	cardsAnswered atomic.Bool
}

// Bridge is one running instance. Two connections by design: the lib client
// owns the task plane (consume, publish, resilience contract), and a raw
// jetstream handle owns what the lib doesn't speak yet - the KV in-flight
// registry and the sweep's CAS publish.
type Bridge struct {
	cfg  Config
	from lib.Party

	c  *lib.Client
	nc *nats.Conn
	js jetstream.JetStream
	kv jetstream.KeyValue

	mu    sync.Mutex
	tasks map[string]*taskRun
	queue chan *taskRun
	wg    sync.WaitGroup

	// turns serializes the API executor's turns per Hermes session (api.go).
	turns sessionTurns

	// closing marks shutdown, so a worker whose subprocess died to the
	// shutdown SIGKILL reports bridge-shutdown, not a bogus exit code.
	closing atomic.Bool

	// lookAhead is the worker's pre-spawn read for a trailing cancel,
	// cancelInStream by default; a field so a test can stall it or make it
	// fail without a bus that misbehaves on cue.
	lookAhead func(ctx context.Context, run *taskRun) (bool, error)

	// deliver is what the durable calls with each envelope on the in
	// subject, handle by default; a field so a test can hold one delivery
	// back and pin which path wrote a record.
	deliver func(ctx context.Context, env *lib.Envelope)

	// replaySlots paces the look-ahead's fallback replay: one slot per
	// worker, held from the replay's start until the ephemeral's inactive
	// threshold after it returns, so the slots in hand are the consumers the
	// look-ahead is holding, Concurrency at most plus whatever the server
	// has not yet reaped, whatever shape the backlog has. The operator's
	// TASKS reserve counts twice the default Concurrency, not the configured
	// one (a2aTasksReplayBridgeLookAhead and its tail factor), because it
	// leaves BRIDGE_CONCURRENCY unset.
	replaySlots chan struct{}

	// holdReplaySlot schedules release of a slot whose replay opened a
	// consumer: after the ephemeral's inactive threshold by default; a field
	// so a test can keep the release pending and count slots in hand without
	// racing the timer.
	holdReplaySlot func(release func())

	// publishTurn publishes a finished turn's answer as a turn artifact,
	// publishTextArtifact by default; a field so a test can fail it, or hold
	// it while a cancel lands, without a bus that misbehaves on cue.
	publishTurn func(ctx context.Context, run *taskRun, artifactID, text string) error
	// resultPublish publishes a task's result artifact, publishResult by
	// default; a field so a test can fail it. chat, when set, is the data
	// part the last chunk carries: the kube-agents.chat/v1 DataPart (chat.go)
	// for a turn, or the cardStop result part (cardstop.go) for a control.
	resultPublish func(ctx context.Context, run *taskRun, output string, chat []byte) error
	// resultWindow bounds a finalize's result publish, finalizePublishTimeout
	// by default; a field so a test can have the result spend all of it
	// without waiting the default out.
	resultWindow time.Duration
	// chatPart folds a completed task's answer into the chat message its
	// result carries, resultChatPart by default; a field so a test can see
	// when the fold returns against the publish window finalizeResult opens
	// after it, without an answer whose fold is slow enough to time.
	chatPart func(answer string) (lib.Part, bool)
	// observe reads one activity-door delivery into the task's trace under
	// run.mu, (*activityState).observe when nil; progressLine is the
	// heartbeat's line, (*activityState).progressLine when nil. Fields so a
	// test can make either panic with the lock held (panic.go).
	observe      func(a *activityState, d hookDelivery) (ActivityEntry, bool, []stepmsg.Step)
	progressLine func(a *activityState, now time.Time) string
	// collectResult reads a tool result into the task's seen set for the
	// answer's scrub, (*activityState).secrets.CollectToolResult when nil;
	// a field so a test can make it panic (panic.go).
	collectResult func(a *activityState, result json.RawMessage)
	// routeHook, when a test sets it, is called at each stage of the door's
	// routing ("in-flight", "session"), so a test can panic there.
	routeHook func(stage string)
	// onRunCapWait, when a test sets it, is called right before sendTurn
	// enters its retry wait after reading a refusal.
	onRunCapWait func()
	// usagePart builds a turn's usage part, lib.UsagePart when nil; a field
	// so a test can make a usage publish panic with run.mu held (panic.go).
	usagePart func(u lib.Usage) (lib.Part, error)
	// responseCap bounds the API executor's answer read, apiResponseCap by
	// default; a field so a test can put an answer exactly at the cap
	// without reading, folding and publishing 8 MiB under the race detector.
	responseCap int
	// stdoutCap bounds what the CLI executor keeps of a child's stdout,
	// cliStdoutCap by default; a field for the same reason as responseCap.
	stdoutCap int
	// afterDeadline arms the CLI executor's task deadline, time.AfterFunc by
	// default; a field so a test can hold the kill until the stub has done
	// what the test needs done before the deadline.
	afterDeadline func(d time.Duration, f func()) *time.Timer

	// apiClient is the API executor's HTTP client (api.go).
	apiClient *http.Client
	// routeClient records conversation routes (route.go).
	routeClient *http.Client
	// incidentSlots bounds the incident writes in flight
	// (report_incident.go), made when the route binds.
	incidentSlots chan struct{}
	// storeDown is set once a session-kv request has been refused for a
	// whole APIConnectRetry window while the API server answers (the store
	// is gone, the container is not), and cleared by the next request that
	// reaches the store. While it is set, storeDo tries once instead of
	// retrying, so a store that has died costs one window, not one per task,
	// unless the API server has started refusing too (a restarting container).
	storeDown atomic.Bool
	// kanbanNoStoreLogged logs once that the card wait has no session store
	// to read the board from (readSessionKanbanCards).
	kanbanNoStoreLogged sync.Once
	// routesMu guards routes, the route each session last recorded
	// (route.go), so a failed PUT that would have written the same route
	// is not reported as a lost one.
	routesMu sync.Mutex
	routes   map[string]rememberedRoute
	kanban   kanbanTracker
	// The activity door (activity.go); nil when Config.ActivityListen is "".
	activityLn   net.Listener
	activitySrv  *http.Server
	activityDone chan struct{} // closed by closeActivity, so serveActivity's shutdown waiter stops too
	activityOnce sync.Once
	// tasksGet is the task lookup lookupTask retries, in the shape of
	// lib.Client.TasksGetOpened; nil means the client's. Tests set it to
	// drive the retry without a bus fault.
	tasksGet func(ctx context.Context, addressee, taskID string) (*lib.Task, bool, error)
	// stopping ends when Run begins its shutdown, so a turn stop already in
	// flight (turnstop.go) does not hold the shutdown up; nil reads as never.
	stopping     context.Context
	stopStopping context.CancelFunc
}

// New connects and sweeps but does not consume yet; Run does.
func New(ctx context.Context, cfg Config) (*Bridge, error) {
	cfg.defaults()
	switch cfg.Executor {
	case ExecutorAPI:
		if err := apiExecutorValid(&cfg); err != nil {
			return nil, err
		}
	case ExecutorCLI:
	default:
		return nil, fmt.Errorf("unknown executor %q: %q or %q", cfg.Executor, ExecutorAPI, ExecutorCLI)
	}
	b := &Bridge{
		cfg: cfg,
		from: lib.Party{
			Session:   cfg.Profile + "-bridge",
			AgentType: "hermes-bridge",
			Profile:   cfg.Profile,
		},
		tasks:       make(map[string]*taskRun),
		queue:       make(chan *taskRun, taskQueueCapacity),
		replaySlots: make(chan struct{}, cfg.Concurrency),
		apiClient:   newAPIClient(),
		routeClient: newAPIClient(),
	}
	b.stopping, b.stopStopping = context.WithCancel(context.Background())
	b.lookAhead = b.cancelInStream
	b.holdReplaySlot = func(release func()) { time.AfterFunc(lib.EphemeralConsumerInactiveThreshold, release) }
	b.deliver = b.handle
	b.resultPublish = b.publishResult
	b.resultWindow = finalizePublishTimeout
	b.chatPart = resultChatPart
	b.responseCap = apiResponseCap
	b.stdoutCap = cliStdoutCap
	b.afterDeadline = time.AfterFunc
	b.publishTurn = func(ctx context.Context, run *taskRun, artifactID, text string) error {
		return b.publishTextArtifact(ctx, run, artifactID, lib.ArtifactTurn, text)
	}
	if err := b.waitForBus(ctx); err != nil {
		return nil, err
	}
	if err := b.listenActivity(); err != nil {
		b.close()
		return nil, err
	}
	return b, nil
}

func (b *Bridge) close() {
	b.c.Close()
	b.nc.Close()
	b.closeActivity()
}

// DefaultBusWaitMax is the longest wait between attempts to reach the bus.
const DefaultBusWaitMax = 30 * time.Second

// busWaitStart is the first wait between attempts; each failure doubles it
// up to Config.BusWaitMax.
const busWaitStart = time.Second

// busWaitWarnAfter is how long the bridge waits for the bus before it says so
// at Warn: past a fresh install's provisioning, which takes a few minutes.
const busWaitWarnAfter = 5 * time.Minute

// busRefused reports whether err is the bus refusing this bridge's
// credentials or grants, as opposed to the bus or its bucket not being there.
func busRefused(err error) bool {
	return errors.Is(err, nats.ErrAuthorization) || errors.Is(err, nats.ErrAuthExpired) ||
		errors.Is(err, nats.ErrAuthRevoked) || errors.Is(err, nats.ErrPermissionViolation) ||
		errors.Is(err, nats.ErrAccountAuthExpired)
}

// waitForBus connects to the bus and opens the runtime-state bucket,
// retrying with a capped backoff until both succeed or ctx ends. On a fresh
// install the bridge starts before the provisioning Job has created the
// bucket, or before the bus serves at all; exiting then would crash-loop the
// agent pod, which is why the operator used to withhold the bridge until
// the bus was provisioned and so rolled the pod a second time (#5962). Each
// failed attempt is logged with its cause. The pod is not held unready
// meanwhile: the agent's own API serves without the bus, and the
// PlatformAgent's BusProvisioned condition says the bus is not there yet.
func (b *Bridge) waitForBus(ctx context.Context) error {
	wait := min(busWaitStart, b.cfg.BusWaitMax)
	start := time.Now()
	for attempt := 1; ; attempt++ {
		err := b.connectBus(ctx)
		if err == nil {
			if attempt > 1 {
				b.cfg.Logger.Info("reached the bus", "attempts", attempt, "waited", time.Since(start).Round(time.Second))
			}
			return nil
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		switch {
		case busRefused(err):
			// A wrong password or a missing user or grant: the bus is up and
			// says no, which waiting alone won't fix. Said at Error, in the
			// words the troubleshooting guide keys on, every attempt.
			b.cfg.Logger.Error("the bus refused this bridge; waiting for its credentials or grants to be fixed",
				"attempt", attempt, "retryIn", wait, "err", err, "profile", b.cfg.Profile, "session", b.from.Session)
		case time.Since(start) >= busWaitWarnAfter:
			b.cfg.Logger.Warn("the bus is still not ready; waiting", "attempt", attempt, "waited", time.Since(start).Round(time.Second), "retryIn", wait, "err", err)
		default:
			b.cfg.Logger.Info("the bus is not ready yet; waiting", "attempt", attempt, "retryIn", wait, "err", err)
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(wait):
		}
		wait = min(wait*2, b.cfg.BusWaitMax)
	}
}

// connectBus is one attempt at the bus connection, the KV connection and the
// runtime-state bucket. On failure it closes whatever it opened, so the next
// attempt starts clean.
func (b *Bridge) connectBus(ctx context.Context) error {
	cfg := b.cfg
	var err error
	b.c, err = lib.Connect(ctx, cfg.NATSURL,
		lib.WithName(b.from.Session),
		lib.WithLogger(cfg.Logger),
		lib.WithNATSOptions(cfg.NATSOptions...))
	if err != nil {
		return err
	}
	// An async error handler, for the same reason the session executor has one
	// (worker-adapter/adapter.go) and one this connection made sharper.
	//
	// This is the connection the capability check rides: capability.NewClient
	// publishes on a2a.cap.verify.<profile> and subscribes to
	// a2a.cap.reply.<profile>.*. NATS refuses either asynchronously, and nats.go
	// delivers that -ERR only to the async handler -- with none installed it is
	// dropped on the floor. Check then times out on every ask for its reach
	// window, and the bridge publishes "the verifier could not be reached" as
	// the task's terminal
	// reason. So a bridge missing or mis-spelling one of its two verify grants
	// refuses every task while every log line and every terminal event blames
	// the verifier Deployment, which is the wrong team's pager and the wrong
	// hour of debugging.
	//
	// The handler does not change any of those outcomes. It makes the refusal
	// name itself at the moment it happens, which is the difference between "the
	// verifier is down" and "this bridge was never granted the subject".
	natsOpts := append([]nats.Option{
		nats.Name(b.from.Session + "-kv"), nats.MaxReconnects(-1),
		nats.ErrorHandler(func(_ *nats.Conn, sub *nats.Subscription, err error) {
			subject := ""
			if sub != nil {
				subject = sub.Subject
			}
			if errors.Is(err, nats.ErrPermissionViolation) || errors.Is(err, nats.ErrAuthorization) {
				cfg.Logger.Error("the bus refused this bridge", "err", err, "subject", subject,
					"profile", cfg.Profile, "session", b.from.Session)
				return
			}
			cfg.Logger.Warn("nats async error", "err", err, "subject", subject)
		}),
	}, cfg.NATSOptions...)
	b.nc, err = nats.Connect(cfg.NATSURL, append(natsOpts, lib.TLSOptions()...)...)
	if err != nil {
		b.c.Close()
		return fmt.Errorf("kv connection: %w", err)
	}
	b.js, err = jetstream.New(b.nc)
	if err != nil {
		b.c.Close()
		b.nc.Close()
		return fmt.Errorf("kv jetstream: %w", err)
	}
	b.kv, err = b.js.KeyValue(ctx, cfg.KVBucket)
	if err != nil {
		b.c.Close()
		b.nc.Close()
		return fmt.Errorf("kv bucket %s: %w", cfg.KVBucket, err)
	}
	return nil
}

// Run sweeps orphans from a prior incarnation, then consumes the profile's
// in subjects until ctx is canceled. On shutdown, in-flight tasks get
// terminal failed (reason: bridge-shutdown) - the eviction path the profiles
// spec requires of adapters, so a rollout stays distinguishable from a crash.
func (b *Bridge) Run(ctx context.Context) error {
	defer b.close()
	if err := b.sweep(ctx); err != nil {
		return fmt.Errorf("startup sweep: %w", err)
	}
	b.serveActivity(ctx)
	for i := 0; i < b.cfg.Concurrency; i++ {
		b.wg.Add(1)
		go b.worker(ctx)
	}
	sub, err := b.c.SubscribeDurable(ctx, lib.SubscribeConfig{
		Stream:  lib.TasksStream,
		Subject: fmt.Sprintf("a2a.tasks.%s.*.in", b.cfg.Profile),
		Durable: "bridge-" + b.cfg.Profile,
		Session: b.cfg.Profile,
		// The provision Job creates it on a deployed install; the bind then
		// waits for the operator rather than creating it.
		Precreated: b.cfg.DurablePrecreated,
	}, func(env *lib.Envelope) { b.deliver(ctx, env) })
	if err != nil {
		return fmt.Errorf("subscribe: %w", err)
	}
	b.cfg.Logger.Info("hermes bridge consuming", "profile", b.cfg.Profile, "executor", b.cfg.Executor)
	if board := b.serveBoard(); board != nil {
		defer board.Stop()
	}
	if incidents := b.serveIncidents(); incidents != nil {
		defer incidents.Stop()
	}
	if b.cfg.Executor == ExecutorAPI && b.activityLn != nil && b.cfg.ActivitySecret == "" {
		// The door is open but nothing can be attributed through it: the
		// pod's hook signs with a secret this bridge was not given.
		b.cfg.Logger.Warn("activity door open with no ActivitySecret: API tasks carry no tool trace",
			"env", ActivitySecretEnv)
	}
	if b.cfg.Executor == ExecutorAPI && b.activityLn != nil && !activityHookReaches(b.activityLn.Addr()) {
		// The pod's hook posts to one address, and the operator renders it
		// only for a door there; a door elsewhere hears nothing.
		b.cfg.Logger.Warn("activity door not where the pod-wide hook posts: API tasks carry no tool trace",
			"listen", b.activityLn.Addr().String(), "hook", DefaultActivityListen)
	}
	<-ctx.Done()
	// Under b.mu: accept starts a card-stop goroutine (b.wg.Add) only after
	// reading closing under the same lock, so none is added once Wait can run.
	b.mu.Lock()
	b.closing.Store(true)
	b.mu.Unlock()
	b.stopStopping()
	sub.Stop()
	// The queue is never closed: Stop does not join an in-flight handler
	// callback, and a handler mid-accept sending into a closed channel would
	// panic the whole shutdown. Workers exit on ctx instead; anything still
	// queued is finalized by shutdownTasks below.
	b.shutdownTasks()
	b.wg.Wait()
	return nil
}

// shutdownTasks kills running subprocesses and finalizes every task still
// open. A worker unblocked by the kill may finalize with the real outcome
// first - finalize is idempotent and whoever wins writes exactly once. A
// run whose worker holds a finished answer (answerHeld) is left to it.
func (b *Bridge) shutdownTasks() {
	b.mu.Lock()
	runs := make([]*taskRun, 0, len(b.tasks))
	for _, r := range b.tasks {
		runs = append(runs, r)
	}
	b.mu.Unlock()
	for _, r := range runs {
		r.mu.Lock()
		if r.state == stateRunning && r.answerHeld {
			// A finished answer is in the worker's hands; it sees closing
			// and ends the task itself, and Run waits for it: completed
			// with that answer or, once the answer is out as a turn
			// artifact, failed bridge-shutdown with a copy of it as the
			// result (finalizeTurnNotSent).
			r.mu.Unlock()
			continue
		}
		if r.state == stateRunning && r.proc != nil && r.proc.Process != nil {
			_ = syscall.Kill(-r.proc.Process.Pid, syscall.SIGKILL)
		}
		if r.state == stateRunning && r.cancelReq != nil {
			r.cancelReq()
		}
		// A follow-up turn's request ended here is named, as the worker's
		// finalizeAPIError would name it if it won the race.
		reason := shutdownReason + turnNote(r.turn)
		r.mu.Unlock()
		b.finalize(r, lib.StateFailed, reason, nil)
	}
}

// handle dispatches one envelope from the in subject. Anything it publishes
// happens before returning, ie before the consumer ack - a bridge death in
// here just redelivers.
func (b *Bridge) handle(ctx context.Context, env *lib.Envelope) {
	switch env.Kind {
	case lib.KindMessage:
		b.handleMessage(ctx, env)
	case lib.KindCancel:
		b.handleCancel(ctx, env)
	default:
		b.cfg.Logger.Warn("unexpected kind on in subject; ignoring",
			"kind", env.Kind, "task", env.TaskID)
	}
}

func (b *Bridge) handleMessage(ctx context.Context, env *lib.Envelope) {
	b.mu.Lock()
	run := b.tasks[env.TaskID]
	b.mu.Unlock()
	if run != nil {
		b.queueSteer(ctx, run, env)
		return
	}
	// Unknown task: the dispatcher rule. Empty events subject means new;
	// terminal means acked with a warning; non-final events with no local run
	// is an orphan a follow-up cannot revive.
	task, attempts, err := b.lookupTask(ctx, env.TaskID, submissionLookupAttempts, submissionLookupBackoff)
	switch {
	case isTaskNotFound(err):
		b.accept(ctx, env)
	case err != nil && ctx.Err() != nil:
		// The bridge is stopping and the lookup did not run its course. The
		// outcome is the same as the drop below (the lib acks after this
		// handler returns, on a connection Run closes only after the
		// handlers), so the submission is lost either way; its own line
		// keeps a reader counting cap incidents by the drop line from
		// counting restarts.
		b.cfg.Logger.Error("events lookup interrupted by shutdown; submission dropped (acked, no nak path)",
			"task", env.TaskID, "attempts", attempts, "err", err)
	case err != nil:
		// The lib acks after this handler returns, so the submission is
		// dropped, not redelivered - no terminal event will follow. Honest
		// gap: the lib exposes no nak path yet; lookupTask's retries are
		// what stands in for one.
		b.cfg.Logger.Error("events lookup failed after retries; dropping submission",
			"task", env.TaskID, "attempts", attempts, "err", err)
	case task.Final:
		b.cfg.Logger.Warn("message for a task with a terminal event; ignoring", "task", env.TaskID)
	default:
		b.cfg.Logger.Warn("message for an orphaned task this bridge is not running; ignoring",
			"task", env.TaskID, "state", task.State)
	}
}

// accept is the dispatcher half: register in-flight, publish submitted,
// queue for a worker, or, for a card-stop control, start its own goroutine
// (runCardStop). KV before submitted, deliberately - a crash between
// the two leaves a key the sweep deletes harmlessly, where the opposite
// order leaves a task the sweep cannot see.
func (b *Bridge) accept(ctx context.Context, env *lib.Envelope) {
	x, err := b.c.NewTaskExecution(env, b.from, b.cfg.Profile)
	if err != nil {
		b.cfg.Logger.Error("rejecting malformed submission", "task", env.TaskID, "err", err)
		return
	}
	// A card-stop control (cardstop.go) answers no follow-up: its turns are
	// closed from the start, so one is refused task-ending.
	control := cardStopRequested(env.Payload)
	run := &taskRun{origin: env, exec: x, turnsClosed: control}
	if err := b.markInFlight(ctx, env.TaskID); err != nil {
		b.cfg.Logger.Error("in-flight registry write failed; dropping submission",
			"task", env.TaskID, "err", err)
		return
	}
	if err := x.PublishStatus(ctx, lib.StateSubmitted, false); err != nil {
		b.cfg.Logger.Error("submitted publish failed; dropping submission",
			"task", env.TaskID, "err", err)
		b.clearInFlight(ctx, env.TaskID)
		return
	}
	b.mu.Lock()
	b.tasks[env.TaskID] = run
	b.mu.Unlock()

	b.cfg.Logger.Info("task accepted", "task", env.TaskID, "correlation", env.CorrelationID, "from", env.From.Session)
	if control {
		// A card stop runs no turn, so it takes no worker slot: one behind
		// Concurrency long turns would wait out the very work it stops.
		// The Add and the closing check share b.mu with Run's closing store,
		// so an Add either precedes Run's wg.Wait or does not happen. Once
		// closing is set, shutdownTasks may already have read the table, so
		// the control is ended here. A control accepted before it is in the
		// table for shutdownTasks, and its goroutine sees ctx end.
		b.mu.Lock()
		closing := b.closing.Load()
		if !closing {
			b.wg.Add(1)
		}
		b.mu.Unlock()
		if closing {
			b.finalize(run, lib.StateFailed, shutdownReason, nil)
			return
		}
		go b.runCardStop(ctx, run) // #nosec G118 -- runCardStop detaches its stop context on purpose; cancel and shutdown end it through cancelReq, the way they end a turn
		return
	}
	select {
	case b.queue <- run:
	default:
		// taskQueueCapacity queued tasks on a playground bridge is a fault,
		// not load.
		b.finalize(run, lib.StateFailed, "reason: bridge-queue-overflow", nil)
	}
}

func (b *Bridge) handleCancel(ctx context.Context, env *lib.Envelope) {
	b.mu.Lock()
	run := b.tasks[env.TaskID]
	b.mu.Unlock()
	if run == nil {
		b.cancelOrphan(ctx, env)
		return
	}
	run.canceled.Store(true)
	run.mu.Lock()
	pending := run.state == statePending
	if run.state == stateRunning && run.proc != nil && run.proc.Process != nil {
		b.killGroup(run, run.proc.Process.Pid)
	}
	if run.state == stateRunning && run.cancelReq != nil {
		run.cancelReq()
	}
	if run.cancelCheck != nil {
		run.cancelCheck()
	}
	run.mu.Unlock()
	if pending {
		// Not yet spawned: terminal now; the worker skips done runs.
		b.finalize(run, lib.StateCanceled, canceledBeforeStartReason, nil)
	}
	// For a running task the runner publishes terminal canceled on exit.
}

// cancelOrphan handles cancel for a task the bridge is not running: if its
// events show it non-final (a prior incarnation died mid-task and the sweep
// has no key for it), synthesize terminal canceled under CAS. Terminal or
// absent tasks get a warning and nothing else.
func (b *Bridge) cancelOrphan(ctx context.Context, env *lib.Envelope) {
	// The usual orphan cancel is the durable delivering, behind a
	// submission the look-ahead already refused, the very cancel it read:
	// the task is final, and its newest event says so with no consumer. The
	// fold below, and the ephemeral it costs, are for everything else.
	if b.lastEventIsFinal(ctx, env.TaskID) {
		b.cfg.Logger.Warn("cancel for a task with a terminal event; ignoring", "task", env.TaskID)
		return
	}
	task, attempts, err := b.lookupTask(ctx, env.TaskID, cancelLookupAttempts, cancelLookupBackoff)
	switch {
	case isTaskNotFound(err):
		b.cfg.Logger.Warn("cancel for a task with no events; ignoring", "task", env.TaskID)
	case err != nil && ctx.Err() != nil:
		b.cfg.Logger.Error("cancel events lookup interrupted by shutdown; cancel dropped",
			"task", env.TaskID, "attempts", attempts, "err", err)
	case err != nil:
		b.cfg.Logger.Error("cancel events lookup failed after retries", "task", env.TaskID, "attempts", attempts, "err", err)
	case task.Final:
		b.cfg.Logger.Warn("cancel for a task with a terminal event; ignoring", "task", env.TaskID)
	default:
		if err := b.synthesizeTerminal(ctx, env.TaskID, lib.StateCanceled,
			"reason: canceled-while-orphaned - no live executor held this task"); err != nil {
			b.cfg.Logger.Error("orphan cancel synthesis failed", "task", env.TaskID, "err", err)
		}
	}
}

// lastEventIsFinal reads the newest message on each of the task's replay
// subjects and reports whether one is a final status-update. A read that
// fails, or finds nothing final, answers false and leaves the question to
// the fold: this is a shortcut past the fold's consumer, not the decision.
func (b *Bridge) lastEventIsFinal(ctx context.Context, taskID string) bool {
	for _, subject := range lib.TaskReplaySubjects(b.cfg.Profile, taskID) {
		env, err := b.c.LastEnvelope(ctx, subject)
		if err != nil {
			b.cfg.Logger.Warn("newest event read failed; folding instead",
				"task", taskID, "subject", subject, "err", err)
			return false
		}
		if lib.IsFinalStatus(env) {
			return true
		}
	}
	return false
}

// queueSteer answers a follow-up to a task this bridge holds. Queued, it
// runs as a further turn in the task's Hermes session after the current
// one; refused, the requester is told why. Only the API executor queues:
// the cli executor cannot continue a session, so every follow-up to one of
// its tasks is refused no-resume here, at once. Either way one non-final
// notice carrying the task's CURRENT state - a follow-up must not change
// folded state by itself (assertion 12). The decision is made under mu; the notice
// goes out under noticeMu with mu released (publishSteerNotices), so it
// still lands ahead of the final event finalize writes behind noticeMu. A
// follow-up that reaches noticeMu after finalize gets no notice: the run is
// done, and the gateway's relay counts it as missed.
func (b *Bridge) queueSteer(ctx context.Context, run *taskRun, steer *lib.Envelope) {
	run.noticeMu.Lock()
	defer run.noticeMu.Unlock()
	run.mu.Lock()
	if run.state == stateDone {
		run.mu.Unlock()
		b.cfg.Logger.Warn("follow-up for a task with a terminal event; ignoring", "task", steer.TaskID)
		return
	}
	if steer.EnvelopeID == run.origin.EnvelopeID || run.seenSteers[steer.EnvelopeID] {
		run.mu.Unlock()
		return // the submission or a follow-up redelivered: already answered
	}
	n := lib.SteerNotice{Steer: lib.SteerRefused, EnvelopeID: steer.EnvelopeID}
	_, hasText := promptFromMessage(steer.Payload)
	switch {
	case b.cfg.Executor != ExecutorAPI:
		n.Reason = lib.SteerReasonNoResume
	case !hasText:
		n.Reason = lib.SteerReasonNoText
	case run.turnsClosed:
		n.Reason = lib.SteerReasonTaskEnding
	case run.steersQueued >= steerQueueCapacity:
		n.Reason = lib.SteerReasonQueueFull
	default:
		run.steers = append(run.steers, steer)
		run.steersQueued++
		n = lib.SteerNotice{Steer: lib.SteerQueued, EnvelopeID: steer.EnvelopeID}
	}
	rememberSteerLocked(run, steer.EnvelopeID, n.Steer == lib.SteerQueued)
	run.mu.Unlock()
	b.publishSteerNotices(ctx, run, []lib.SteerNotice{n})
}

// rememberSteerLocked records a follow-up envelope as answered, so its
// redelivery is answered once. A queued one is kept for the task's life
// (steerQueueCapacity bounds those); a refused one is kept among the newest
// seenRefusedCapacity, and the oldest is forgotten past that. Caller holds
// run.mu.
func rememberSteerLocked(run *taskRun, id string, queued bool) {
	if run.seenSteers == nil {
		run.seenSteers = make(map[string]bool)
	}
	run.seenSteers[id] = true
	if queued {
		return
	}
	run.seenRefused = append(run.seenRefused, id)
	if len(run.seenRefused) > seenRefusedCapacity {
		delete(run.seenSteers, run.seenRefused[0])
		run.seenRefused = run.seenRefused[1:]
	}
}

// refuseQueued closes the run's turns and refuses every follow-up still
// queued task-ended, oldest first. The caller holds run.noticeMu and NOT
// run.mu: the queue is taken under mu and the refusals publish without it.
// After it returns nothing more can be queued on the run (turnsClosed); a
// later follow-up is refused task-ending by queueSteer, unless the run is
// done by the time it gets noticeMu, when it is dropped.
func (b *Bridge) refuseQueued(ctx context.Context, run *taskRun) {
	run.mu.Lock()
	run.turnsClosed = true
	queued := run.steers
	run.steers = nil
	run.mu.Unlock()
	ns := make([]lib.SteerNotice, 0, len(queued))
	for _, s := range queued {
		ns = append(ns, lib.SteerNotice{Steer: lib.SteerRefused, EnvelopeID: s.EnvelopeID, Reason: lib.SteerReasonTaskEnded})
	}
	b.publishSteerNotices(ctx, run, ns)
}

// nextSteer is the follow-up to run next: the oldest queued one, left at the
// head of the queue until its turn starts (takeSteerLocked), so a finalize
// that comes first still finds it there and refuses it task-ended. With none
// to run - the queue is empty, or the task was canceled, hit its deadline or
// the bridge is stopping - it closes the queue and returns nil: the current
// answer is the deliverable, and whatever is still queued is refused
// task-ended by the caller's finalize. Closing and that finalize are two
// critical sections; a follow-up between them sees turnsClosed and is
// refused task-ending, still before the final event.
func (b *Bridge) nextSteer(run *taskRun) *lib.Envelope {
	run.mu.Lock()
	defer run.mu.Unlock()
	if run.state != stateRunning || run.canceled.Load() || run.deadlineHit.Load() || b.closing.Load() || len(run.steers) == 0 {
		run.turnsClosed = true
		return nil
	}
	return run.steers[0]
}

// takeSteerLocked removes steer from the head of the queue, where nextSteer
// left it, and reports whether it was there: false means finalize has taken
// the queue (and refused it). Caller holds run.mu. A follow-up leaves the
// queue only here - when its turn starts, or when it is refused at the head -
// so it is never out of the queue without its turn or its notice, and
// nothing ever has to go back to the head.
func takeSteerLocked(run *taskRun, steer *lib.Envelope) bool {
	if len(run.steers) == 0 || run.steers[0] != steer {
		return false
	}
	run.steers = run.steers[1:]
	return true
}

// runnableSteer finds the follow-up to run next: the capability it carries
// (the task's, minted at submission) must still pass the check, because it
// is a turn now, not a note: a revoked or expired capability stops it. A refused one
// is told so, taken off the queue and skipped. Runs on the worker, never on
// the durable's callback, for capabilityPermits's reason. nil means there is
// none to run and the caller's answer is the deliverable; anything still
// queued is refused task-ended by the caller's finalize.
//
// One call is one turn boundary, and it runs one check per distinct
// capability reference (boundaryVerdicts): the follow-ups of a task usually
// carry the same one, and the previous turn's answer waits unposted while
// they are checked, so a verifier that is away or hangs would otherwise cost
// one reach window (capability.DefaultReachWindow) per queued follow-up. The verdicts die with the call, so the
// follow-up that runs was still checked at the boundary just before its
// own turn.
func (b *Bridge) runnableSteer(ctx context.Context, run *taskRun) (*lib.Envelope, string) {
	verdicts := boundaryVerdicts{}
	for {
		steer := b.nextSteer(run)
		if steer == nil {
			return nil, ""
		}
		checkCtx, release := b.checkContext(ctx, run)
		reason := verdicts.refusal(checkCtx, b, steer)
		release()
		if reason == "" {
			if b.nextSteer(run) != steer {
				// Canceled, past the deadline or stopping during the
				// check: the answer in hand is the deliverable, and the
				// follow-up, still queued, is refused task-ended.
				return nil, ""
			}
			prompt, _ := promptFromMessage(steer.Payload) // text was checked when it was queued
			return steer, prompt
		}
		if ctx.Err() != nil || run.canceled.Load() {
			// Stopping or canceled, not refused (capabilityPermits says
			// why the two differ): left queued, for finalize to refuse
			// task-ended.
			return nil, ""
		}
		if !b.refuseSteerCapability(ctx, run, steer) {
			return nil, "" // finalized meanwhile; it refused this one with the rest
		}
	}
}

// refuseSteerCapability takes a follow-up its capability check refused off
// the queue and publishes its refusal notice, under noticeMu, released by
// defer. false means the run was finalized meanwhile, and that finalize
// refused it with the rest.
func (b *Bridge) refuseSteerCapability(ctx context.Context, run *taskRun, steer *lib.Envelope) bool {
	run.noticeMu.Lock()
	defer run.noticeMu.Unlock()
	run.mu.Lock()
	took := run.state == stateRunning && takeSteerLocked(run, steer)
	run.mu.Unlock()
	if took {
		b.publishSteerNotices(ctx, run, []lib.SteerNotice{
			{Steer: lib.SteerRefused, EnvelopeID: steer.EnvelopeID, Reason: lib.SteerReasonCapability}})
	}
	return took
}

// boundaryVerdicts is one turn boundary's capability verdicts, by the
// reference each follow-up carries (runnableSteer). An authority block that
// does not parse or carries no reference is not cached: its verdict needs
// no verifier.
type boundaryVerdicts map[capability.Ref]string

func (v boundaryVerdicts) refusal(ctx context.Context, b *Bridge, env *lib.Envelope) string {
	ref, present, err := capability.RefFromAuthority(env.Authority)
	if err != nil || !present {
		return b.capabilityRefusal(ctx, env)
	}
	if reason, ok := v[ref]; ok {
		return reason
	}
	reason := b.capabilityRefusal(ctx, env)
	v[ref] = reason
	return reason
}

// publishTurnAnswer ships a finished turn's answer as a turn artifact,
// because a follow-up is about to run after it. Under noticeMu with the run
// still running, so it lands before the final event finalize writes behind
// noticeMu. false means the task is final: it already was, or the publish
// failed and this finalized it with the answer as the result, so the answer
// is not lost with the turn artifact. Either way the follow-up is still at
// the head of the queue, and that finalize refused it task-ended. A run a
// recovered panic marked (taskRun.panicked) publishes no turn artifact:
// this finalizes it failed with taskguard.Reason and no result, and
// answers false.
func (b *Bridge) publishTurnAnswer(run *taskRun, turn int, text string) bool {
	running, err := b.publishTurnArtifact(run, turn, text)
	if run.panicked.Load() {
		// A recovered panic touched the run (the activity door's, say):
		// no answer of it goes out, and it ends failed here.
		b.finalize(run, lib.StateFailed, taskguard.Reason, nil)
		return false
	}
	if !running {
		return false
	}
	if err != nil {
		// The answer is still the task's: it goes out as the result, and
		// the follow-up that was to run after it is refused task-ended. A
		// result publish that fails too ends the task failed, as any does.
		b.cfg.Logger.Error("turn answer publish failed; delivering it as the result",
			"task", run.origin.TaskID, "turn", turn, "err", err)
		b.finalize(run, lib.StateCompleted, "", &text)
		return false
	}
	return true
}

// publishTurnArtifact is publishTurnAnswer's critical section: under
// noticeMu, released by defer, it publishes the scrubbed answer as a turn
// artifact if the run is still running and not marked panicked. running
// false means it published nothing. The mark is read again after the
// scrub, just before the publish, but the activity door sets it under
// run.mu, not noticeMu, so a mark that lands in the moment between that
// read and the publish still lets this turn's artifact out: scrubbed, as
// every turn artifact is; unscrubbed text never reaches it.
func (b *Bridge) publishTurnArtifact(run *taskRun, turn int, text string) (running bool, err error) {
	run.noticeMu.Lock()
	defer run.noticeMu.Unlock()
	run.mu.Lock()
	running = run.state == stateRunning
	run.mu.Unlock()
	if !running || run.panicked.Load() {
		return false, nil
	}
	visible := chatanswer.VisibleOr(scrubAnswer(run, text))
	if run.panicked.Load() {
		return false, nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), finalizePublishTimeout)
	defer cancel()
	return true, b.publishTurn(ctx, run, fmt.Sprintf("artifact-%s-turn-%d", run.origin.TaskID, turn), visible)
}

// turnNote names the turn in a failed terminal's reason after the first.
func turnNote(turn int) string {
	if turn <= 1 {
		return ""
	}
	return fmt.Sprintf("; turn: %d", turn)
}

// noticeStateLocked is the task's current state for a non-final notice:
// working once the working status is on the stream, submitted before it -
// while queued, or on the API executor while waiting for its session's
// turn. It reads workingSent, not anything set later (the activity state),
// so a notice just after working never folds the task back. Caller holds
// run.mu.
func (b *Bridge) noticeStateLocked(run *taskRun) lib.TaskState {
	if run.state == statePending || !run.workingSent {
		return lib.StateSubmitted
	}
	return lib.StateWorking
}

// steerNoticeText is the notice's text part, for a reader that does not
// know the data part (an older gateway posts it as "ℹ️ …"). Each says only
// what is true for its reason: a task that has ended does not "continue".
func steerNoticeText(n lib.SteerNotice) string {
	if n.Steer == lib.SteerQueued {
		return "follow-up queued: it runs as the next turn in this conversation when the current turn finishes"
	}
	prefix := "follow-up not taken (" + n.Reason + "): "
	switch n.Reason {
	case lib.SteerReasonQueueFull:
		return prefix + fmt.Sprintf("this task has already taken its %d follow-ups (run or waiting); it continues without this one. "+
			"Send it again after the answer.", steerQueueCapacity)
	case lib.SteerReasonNoText:
		return prefix + "the message has no text to ask; the task continues without it."
	case lib.SteerReasonTaskEnding:
		return prefix + "the task's answer was already chosen, so no further turn will run. Send it again after the answer."
	case lib.SteerReasonTaskEnded:
		return prefix + "the task ended before this follow-up's turn, so it never ran. Send it again as a new message."
	case lib.SteerReasonCapability:
		return prefix + "the task's capability check did not pass when its turn came (refused, or the verifier could not be reached), so it did not run."
	case lib.SteerReasonNoResume:
		return prefix + "this agent's executor can't continue a session, so a follow-up cannot run while the task does; " +
			"the task continues on its original message. Send it again after the answer."
	}
	return prefix + "it did not run."
}

// publishSteerNotices publishes each notice on a non-final status carrying
// the task's current state, read under mu just before each publish, on one
// context bounded by steerNoticeTimeout and detached from ctx's
// cancellation (a notice owed at shutdown still goes out, like finalize's).
// The caller holds run.noticeMu and NOT run.mu.
func (b *Bridge) publishSteerNotices(ctx context.Context, run *taskRun, ns []lib.SteerNotice) {
	if len(ns) == 0 {
		return
	}
	pctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), steerNoticeTimeout)
	defer cancel()
	for _, n := range ns {
		part, err := lib.SteerNoticePart(n)
		if err == nil {
			run.mu.Lock()
			state := b.noticeStateLocked(run)
			run.mu.Unlock()
			err = b.publishStatusParts(pctx, run, state, false,
				[]lib.Part{{Kind: "text", Text: steerNoticeText(n)}, part})
		}
		if err != nil {
			b.cfg.Logger.Error("steer notice publish failed", "task", run.origin.TaskID,
				"steer", n.Steer, "reason", n.Reason, "envelope", n.EnvelopeID, "err", err)
		}
	}
}

func (b *Bridge) worker(ctx context.Context) {
	defer b.wg.Done()
	for {
		var run *taskRun
		select {
		case <-ctx.Done():
			return
		case run = <-b.queue:
		}
		if !run.pending() {
			continue
		}
		// The authorization gate runs BEFORE the look-ahead, and the order
		// is deliberate. The look-ahead is not free and it is not private:
		// its fallback replay opens an ephemeral consumer and holds a
		// replaySlot for the inactive threshold, and replaySlots is bounded
		// at Concurrency and shared by every worker. Running it first would
		// let an unauthorized submission spend a bus consumer and park a
		// slot that authorized tasks queue behind -- work done on behalf of
		// a requester who was never entitled to any, which is the property
		// this branch exists to establish. The verifier round trip is a
		// request-reply on a subject with no shared bounded resource behind
		// it, so it is the cheaper of the two to spend on a task that turns
		// out to be refused.
		//
		// It also decides the record: an unauthorized submission terminates
		// `rejected` with the capability's reason rather than `canceled`,
		// which is the honest terminal and the one an audit can act on.
		if !b.capabilityPermits(ctx, run) {
			continue
		}
		// The look-ahead runs with the task still pending, so a cancel the
		// durable delivers meanwhile takes handleCancel's queued path as
		// before, and the re-check below sees its finalize.
		canceled, err := b.lookAhead(ctx, run)
		switch {
		case canceled:
			// The requester's word, read in full, outranks a shutdown that
			// lands the same instant: finalize publishes on its own context,
			// so the cancel is recorded even then.
			b.cfg.Logger.Info("cancel already on the stream; not spawning", "task", run.origin.TaskID)
			b.finalize(run, lib.StateCanceled, canceledBeforeStartReason, nil)
			continue
		case ctx.Err() != nil:
			// Shutdown reached the worker mid-read. Leave the run pending
			// for shutdownTasks, whose terminal names the real cause; a
			// spawn now would fail its working publish on the dead context
			// and report bus-publish-failed instead.
			return
		case err != nil:
			// A read failure spawns. The cancel, if there is one, still
			// arrives on the durable and kills the run - today's bound -
			// where a failure that dropped the task would leave it open
			// with no terminal event.
			b.cfg.Logger.Warn("cancel look-ahead failed; spawning anyway",
				"task", run.origin.TaskID, "err", err)
		}
		run.mu.Lock()
		if run.state != statePending {
			run.mu.Unlock()
			continue
		}
		run.state = stateRunning
		run.mu.Unlock()
		// One task's panic ends that task, failed closed, and the worker
		// goes on to the next (panic.go).
		b.guardTask("task", run, func() { b.runTask(ctx, run) })
	}
}

// pending reports whether the run is still queued: neither spawned nor
// finalized.
func (r *taskRun) pending() bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.state == statePending
}

// cancelInStream is the worker's look-ahead: has a cancel for this task
// already landed on its in subject, behind the submission the durable just
// delivered? The durable delivers serially and acks after the handler, so a
// cancel published before this bridge bound - the eval harness's abandonment
// of a submission nobody took, or any cancel inside the retention window - is
// dispatched only after accept returns, by which time an idle worker has the
// run. Reading the subject closes that gap. It is a read, not a consume: the
// durable still delivers the cancel to handle afterwards. By then finalize
// has normally removed the run from the table, so that cancel takes the
// orphan path, which finds the terminal and does nothing; one that lands
// before the removal finds a finalized run and does nothing either.
//
// The subject's newest message answers almost every bind with one direct
// get and no consumer: a cancel there is newer than the submission, and the
// submission there means nothing followed it. Only a subject whose newest
// message is something else, a follow-up behind a cancel say, is replayed in
// full, on the five-second ephemeral the replay costs. That keeps a bind
// that finds a backlog of abandoned submissions from turning each into a
// consumer slot at bus speed, which on a 64-consumer TASKS would have failed
// the look-ahead and spawned the stale prompts the read exists to refuse.
// The replay that remains is paced through replaySlots, so a backlog of the
// shape that needs it, a follow-up behind a cancel or a newest message the
// screen drops, is refused at Concurrency tasks per threshold window rather
// than at bus speed: the look-ahead's consumer cost has the ceiling the
// operator's reserve gives it, whatever the backlog looks like. The wait
// for a slot is bounded by the threshold itself and is not charged to
// either read's own bound, and it is not spent on a run the durable's
// cancel has already ended on handleCancel's queued path, which on a live
// bridge is where that cancel usually lands while the direct get is out.
//
// The negative answer rests on the submission's envelope id being on the
// subject once. The server dedups a re-publish of the same id inside the
// stream's duplicates window, and the durable drops one on delivery; a copy
// stored after that window would sit newest, hide a cancel between the two
// copies from the direct get, and give that task the record the bridge
// gave every cancelled task before the look-ahead: a spawn the durable's
// cancel kills inside the kill grace, canceled-by-request. That takes a
// writer with rights on the task's in subject re-sending an identical
// envelope minutes later, which no publisher in the tree does and which
// could as well submit a fresh task; it is named here rather than paid for
// with a replay on every spawn.
//
// Newer than the submission means after it in stream order. The submission
// is normally in the replay, since the durable delivered it moments ago;
// when it is not - the per-subject cap evicted it - everything left is
// newer, and a cancel among it counts. Nothing here filters on `to`: the
// replay already drops an envelope whose `to` disagrees with the subject's
// addressee, the same screen the durable applies before handle sees one.
func (b *Bridge) cancelInStream(ctx context.Context, run *taskRun) (bool, error) {
	getCtx, cancelGet := context.WithTimeout(ctx, lookAheadTimeout)
	last, err := b.c.LastEnvelope(getCtx, lib.TaskInSubject(b.cfg.Profile, run.origin.TaskID))
	cancelGet()
	if err != nil {
		return false, err
	}
	switch {
	case last != nil && last.Kind == lib.KindCancel:
		return true, nil
	case last != nil && last.EnvelopeID == run.origin.EnvelopeID:
		return false, nil
	}
	// A finalized run has nothing to look ahead for; the worker's re-check
	// reads the same state after this returns.
	if !run.pending() {
		return false, nil
	}
	release, err := b.takeReplaySlot(ctx)
	if err != nil {
		return false, err
	}
	if !run.pending() {
		release(false)
		return false, nil
	}
	replayCtx, cancelReplay := context.WithTimeout(ctx, lookAheadTimeout)
	defer cancelReplay()
	envs, opened, err := b.c.TaskInReplay(replayCtx, b.cfg.Profile, run.origin.TaskID)
	release(opened)
	if err != nil {
		return false, err
	}
	from := 0
	for i, env := range envs {
		if env.EnvelopeID == run.origin.EnvelopeID {
			from = i + 1
			break
		}
	}
	for _, env := range envs[from:] {
		if env.Kind == lib.KindCancel {
			return true, nil
		}
	}
	return false, nil
}

// takeReplaySlot admits one fallback replay, waiting when Concurrency of them
// are in hand. The caller invokes release when the replay has returned,
// saying whether it opened a consumer: if it did, the slot is held from that
// instant for the ephemeral's inactive threshold, which is the clock the
// server reaps the consumer on, so the slot and the consumer live the same
// span and the slots in hand are the consumers the look-ahead is holding;
// if it did not (the run was finalized during the wait, the subject was
// empty, the read failed before its consumer existed; a read that failed
// after creating it, a timeout mid-iteration say, reports it opened), the
// slot comes back at once,
// since holding it would delay the next replay for a consumer that never
// existed. Releasing at acquisition instead would have let a replay slower
// than the threshold hold a third consumer per worker. A canceled context is
// the only other way out of the wait.
func (b *Bridge) takeReplaySlot(ctx context.Context) (release func(opened bool), err error) {
	select {
	case b.replaySlots <- struct{}{}:
	case <-ctx.Done():
		return nil, ctx.Err()
	}
	return func(opened bool) {
		if !opened {
			<-b.replaySlots
			return
		}
		b.holdReplaySlot(func() { <-b.replaySlots })
	}, nil
}

// capabilityPermits is the authorization gate, and it runs HERE — on a
// worker, after the queue — rather than in accept, which is where the check
// first landed. Both placements are before `working` publishes, before hermes
// is invoked and before a model is called, so nothing about what is refused
// changes. What changes is who waits: accept runs on the bridge's one durable
// consumer callback, which is serial and which also carries the KindCancel
// envelopes for tasks that are already running. Check blocks for up to
// capability.DefaultReachWindow when nothing answers on the verify subject,
// so on the callback a verifier outage would make every cancel queue behind
// that much per pending submission —
// a user unable to stop a running hermes subprocess because of an outage in
// the thing that authorizes new ones. The session executor has always checked
// in its own process for the same reason (a2a/worker-adapter/adapter.go).
//
// The cost of the move: a submission now occupies a queue slot while it is
// being verified, so a verifier outage long enough to queue taskQueueCapacity
// of them ends in bridge-queue-overflow rather than capability-refused. At
// Concurrency workers and one DefaultReachWindow each that is thousands of
// submissions inside one outage on a single-profile bridge, which is the
// "fault, not load" the capacity already stands for.
//
// Returns false when it finalized the task; the caller must not run it.
func (b *Bridge) capabilityPermits(ctx context.Context, run *taskRun) bool {
	checkCtx, release := b.checkContext(ctx, run)
	reason := b.capabilityRefusal(checkCtx, run.origin)
	release()
	if reason == "" {
		return true
	}
	// A cancel that landed during the check ended it (checkContext), and
	// handleCancel writes that terminal: canceled-before-start, which is
	// what happened. Finalizing here would race it with a capability
	// reason for a task its requester stopped.
	if run.canceled.Load() {
		return false
	}
	// "The verifier could not be reached" and "we stopped asking" are
	// different facts, and Check cannot tell them apart: it turns any
	// error out of NextMsgWithContext, context.Canceled included, into
	// a refusal. So a submission whose check was in flight when the
	// bridge was terminated would land as terminal `rejected` -- which
	// no supervisor retries -- instead of the retryable shutdown every
	// other pending task gets. The verifier guards the mirror image of
	// this on its own side; see capability.DrainAndCancel.
	if ctx.Err() != nil {
		b.finalize(run, lib.StateFailed, shutdownReason, nil)
		return false
	}
	b.finalize(run, lib.StateRejected, reason, nil)
	return false
}

// checkContext is ctx for one capability check on run, ended early by a cancel
// of the run. The check rides out an unreachable verifier for up to
// capability.DefaultReachWindow. For a pending submission handleCancel writes
// the terminal at once either way, so what this buys there is the worker: it
// stops asking and takes the next task instead of holding its slot for the
// rest of the window. At a turn boundary the terminal itself waits on the
// worker, so there it is also the difference between a prompt cancel and one
// the window holds back. release must be called when the check returns.
//
// handleCancel sets canceled before it takes mu to look for cancelCheck, and
// this looks at canceled under mu, so a cancel either finds the check
// registered or the check finds the cancel: none falls between the two.
func (b *Bridge) checkContext(ctx context.Context, run *taskRun) (context.Context, func()) {
	checkCtx, cancel := context.WithCancel(ctx)
	run.mu.Lock()
	if run.canceled.Load() {
		cancel()
	} else {
		run.cancelCheck = cancel
	}
	run.mu.Unlock()
	return checkCtx, func() {
		run.mu.Lock()
		run.cancelCheck = nil
		run.mu.Unlock()
		cancel()
	}
}

func (b *Bridge) runTask(ctx context.Context, run *taskRun) {
	if b.cfg.Executor == ExecutorAPI {
		b.runTaskAPI(ctx, run)
		return
	}
	taskID := run.origin.TaskID
	prompt, ok := promptFromMessage(run.origin.Payload)
	if !ok {
		b.finalize(run, lib.StateRejected,
			"reason: no-text-parts - the submission message carries nothing the hermes CLI can be asked", nil)
		return
	}
	if err := b.publishWorking(ctx, run); errors.Is(err, errRunEnded) {
		return // canceled or shut down first; its finalize wrote the terminal
	} else if err != nil {
		b.cfg.Logger.Error("working publish failed", "task", taskID, "err", err)
		b.finalize(run, lib.StateFailed, "reason: bus-publish-failed at working", nil)
		return
	}

	argv := promptArgv(b.cfg.Command, prompt)
	cmd := exec.Command(argv[0], argv[1:]...) // #nosec G204 -- Command is the bridge's configured executor; argv goes to exec without a shell
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	// stdout is the answer, kept to the cap; stdoutTail is the last
	// failureScrubWindowBytes of the same stream for a failed run's
	// terminal, which the cap cannot cut (the writers' comments at the
	// constants).
	stdout := newBoundedBuffer(b.stdoutCap)
	stdoutTail := newTailBuffer(failureScrubWindowBytes)
	stderr := newTailBuffer(failureScrubWindowBytes)
	cmd.Stdout = io.MultiWriter(stdout, stdoutTail)
	cmd.Stderr = stderr
	// WaitDelay bounds the reap. Neither stream is an *os.File, so os/exec
	// copies each through a pipe and Wait joins the copies, which end at
	// EOF. A process hermes started outside its group survives the group
	// kill and can hold either pipe, and without a bound Wait, and the task,
	// would wait until that process exits, past the deadline, with no
	// terminal event. KillGrace is the bound, as in the worker adapter's
	// startHarness. After a clean exit Wait reports a bound that fired as
	// exec.ErrWaitDelay; after a failed one it returns the exit status alone.
	cmd.WaitDelay = b.cfg.KillGrace
	// The activity door's side of this task: a signing key in the child's
	// environment when the door is open, and the heartbeat either way.
	act := newActivityState(b.activityLn != nil)
	if b.activityLn != nil {
		scope, err := b.childManagedScope(taskID)
		if err != nil {
			b.finalize(run, lib.StateFailed, fmt.Sprintf("reason: spawn-failed - %v", err), nil)
			return
		}
		defer func() {
			// The scope holds the managed .env; a removal that fails leaves
			// it in the shared scratch dir until the next start's sweep.
			if err := os.RemoveAll(scope); err != nil {
				b.cfg.Logger.Warn("child scope not removed", "task", run.origin.TaskID, "scope", scope, "err", err)
			}
		}()
		cmd.Env = append(os.Environ(), act.childEnv(b.ActivityURL(), scope)...)
	}

	started, spawned, startErr := b.startChild(run, act, cmd)
	if startErr != nil {
		b.finalize(run, lib.StateFailed, fmt.Sprintf("reason: spawn-failed - %v", startErr), nil)
		return
	}
	if !spawned {
		// Shutdown or cancel finalized first.
		return
	}

	deadline := b.afterDeadline(b.cfg.TaskDeadline, func() {
		run.deadlineHit.Store(true)
		run.mu.Lock()
		if run.state == stateRunning && run.proc != nil && run.proc.Process != nil {
			b.killGroup(run, run.proc.Process.Pid)
		}
		run.mu.Unlock()
	})
	err := cmd.Wait()
	reaped := time.Now()
	deadline.Stop()
	note := stopKillTimers(run, reaped, cmd.WaitDelay)

	if errors.Is(err, exec.ErrWaitDelay) {
		// Hermes exited 0, and only the copy of output a process it started
		// still held was cut. Everything hermes wrote was in the pipe before
		// it exited, and the copy drained it during the bound, so the answer
		// is whole: completed, like the worker adapter's result arm, which
		// also ignores this error. The orphan is logged, not reported.
		b.cfg.Logger.Warn("a process hermes started held its output past the reap bound; the copy was cut",
			"task", taskID, "bound", cmd.WaitDelay)
		err = nil
	}

	switch {
	case err == nil:
		// A canceled task that finished anyway won the race: completed wins,
		// per the payload spec's cancel mapping, unless its answer is
		// withheld below, which ends it failed. The CLI reports no tokens,
		// so the turn's usage is its wall time alone.
		b.publishUsage(run, lib.Usage{DurationMs: turnMillis(reaped.Sub(started))})
		if dropped := stdout.Dropped(); dropped > 0 {
			// Refused, not truncated, as on the API executor: a cut answer
			// published as complete would read as the whole one.
			b.finalize(run, lib.StateFailed, cliOversizeReason(b.stdoutCap, hermesSessionID(stderr.String()), dropped), nil)
			return
		}
		out := stdout.String()
		if opensWithUnstructuredReasoning(out) {
			// The model's reasoning, not an answer (#3206): withheld, as on
			// the API executor, with the session hermes printed if any.
			session := hermesSessionID(stderr.String())
			b.withholdUnstructuredReasoning(run, session, 1, out)
			b.finalize(run, lib.StateFailed, unstructuredReasoningReason(session, 1), nil)
			return
		}
		b.finalize(run, lib.StateCompleted, "", &out)
	case run.deadlineHit.Load():
		b.finalize(run, lib.StateFailed,
			withDetail(fmt.Sprintf("reason: deadline-exceeded - killed after %s", b.cfg.TaskDeadline), note), nil)
	case run.canceled.Load():
		b.finalize(run, lib.StateCanceled, withDetail("reason: canceled-by-request", note), nil)
	case b.closing.Load():
		// Killed by shutdownTasks; name the real cause, not the exit code.
		// No reap note: shutdownTasks finalized this run right after its
		// kill, so this arm wins only when the reap was quick.
		b.finalize(run, lib.StateFailed, shutdownReason, nil)
	default:
		// A run that failed on its own still took its time; a killed one
		// (the arms above) has no turn to account for.
		b.publishUsage(run, lib.Usage{DurationMs: turnMillis(reaped.Sub(started))})
		// The tails can carry what the answer would (stdout is the answer
		// stream): each window scrubbed as an answer is (scrubAnswer),
		// then cut to its tail (failureReason).
		b.finalize(run, lib.StateFailed, failureReason(err, scrubAnswer(run, stdoutTail.String()), scrubAnswer(run, stderr.String()))+cliStdoutCutNote(b.stdoutCap, stdout.Dropped()), nil)
	}
}

// startChild starts the cli executor's child under run.mu, released by
// defer, with the task's activity state stored first. spawned false with a
// nil error means shutdown or cancel finalized the run first; an error is
// cmd.Start's, with no child and so no publisher to join and nothing to
// drain.
func (b *Bridge) startChild(run *taskRun, act *activityState, cmd *exec.Cmd) (started time.Time, spawned bool, err error) {
	run.mu.Lock()
	defer run.mu.Unlock()
	if run.state != stateRunning {
		return time.Time{}, false, nil
	}
	run.act.Store(act)
	started = time.Now()
	if err := cmd.Start(); err != nil {
		run.act.Store(nil)
		return started, false, err
	}
	run.proc = cmd
	go b.runActivity(run)
	// Cancel may have raced the spawn: its kill saw no process, so re-check
	// under the same lock its kill path takes.
	if run.canceled.Load() {
		b.killGroup(run, cmd.Process.Pid)
	}
	return started, true, nil
}

// stopKillTimers runs once the child's group is gone: under run.mu,
// released by defer, it stops any armed grace-period SIGKILLs before the
// pgid can be recycled onto an innocent process, and returns the reap note
// (reapCutNote).
func stopKillTimers(run *taskRun, reaped time.Time, bound time.Duration) string {
	run.mu.Lock()
	defer run.mu.Unlock()
	for _, t := range run.killTimers {
		t.Stop()
	}
	run.killTimers = nil
	return reapCutNote(run.killedAt, reaped, bound)
}

// publishUsage publishes one finished turn's usage (publishUsageLocked) if
// the run is still running, under run.mu, released by defer.
func (b *Bridge) publishUsage(run *taskRun, u lib.Usage) {
	run.mu.Lock()
	defer run.mu.Unlock()
	if run.state == stateRunning {
		b.publishUsageLocked(run, u)
	}
}

// cliStdoutCutNote is what a failed run's reason adds when the child's
// stdout went past the cap applied (b.stdoutCap) by dropped bytes, or "". The stdout tail
// the reason quotes comes from its own writer and is the stream's end
// either way, so the note says what the cap did cut: the answer the run
// would have published, had it exited clean, and how much of it.
func cliStdoutCutNote(capBytes int, dropped int64) string {
	if dropped <= 0 {
		return ""
	}
	return fmt.Sprintf("; stdout kept to the %d-byte cap (cliStdoutCap in bridge.go), %d bytes past it dropped; the stdout tail above is still the stream's end", capBytes, dropped)
}

// reapCutNote is the detail a killed run's reason adds when the reap after
// the kill ran the full bound, or "". withDetail attaches it. A failed exit hides whether WaitDelay
// fired (Wait returns the exit status and drops exec.ErrWaitDelay), so the
// time from the first kill to the reap stands in for it. It is a hint, not
// proof: a run that ignores SIGTERM until the SIGKILL a grace later is
// reaped about one bound after the kill with nothing held, which is why the
// note says "may". A run that exited non-zero on its own has no kill to
// time from and gets no note; its reap is still bounded.
func reapCutNote(killedAt, reaped time.Time, bound time.Duration) string {
	if killedAt.IsZero() || bound <= 0 || reaped.Sub(killedAt) < bound {
		return ""
	}
	return fmt.Sprintf("the reap after the kill ran the full %s, so a process hermes started may still hold its output", bound)
}

// withDetail appends detail to a reason in the executors' grammar,
// `reason: <token>[ - detail]`: after " - " when the reason is the bare
// token, after "; " when it already has a detail. Readers take the token as
// the word after the prefix, so the token must stay followed by a space.
func withDetail(reason, detail string) string {
	switch {
	case detail == "":
		return reason
	case strings.Contains(reason, " - "):
		return reason + "; " + detail
	default:
		return reason + " - " + detail
	}
}

// promptArgv is the cli executor's command: the configured command with the
// prompt as its final argument. A command ending in Hermes's -q gets the
// prompt as one "--query=<prompt>" token instead, so a prompt that starts
// with "-" stays the query: after a bare -q, argparse reads a dash-led token
// with no space in it ("--force") as an option and the child exits 2, and
// Hermes's own pre-parse scans match whole tokens ("--help", "--tui", "-p").
// Any other command gets the prompt appended as it is. Either way the prompt
// is argvText's, without NUL bytes.
func promptArgv(command []string, prompt string) []string {
	n := len(command)
	if n == 0 || command[n-1] != "-q" {
		return append(append([]string(nil), command...), argvText(prompt))
	}
	return append(append([]string(nil), command[:n-1]...), "--query="+argvText(prompt))
}

// argvText is the prompt as an argv string can carry it: without NUL bytes,
// which exec refuses in any argument (EINVAL), so a message holding one
// would fail the task as spawn-failed.
func argvText(prompt string) string {
	return strings.ReplaceAll(prompt, "\x00", "")
}

// failureReason is the terminal message for a subprocess that exited
// non-zero: the reason token, the exit error, the session id if hermes
// printed one, and a bounded tail of each stream (each cut here, after
// the caller scrubbed the window it passes). Exit 75 (EX_TEMPFAIL) is
// the rate-limit exit and gets its own token; everything else is
// hermes-exited-nonzero. Newlines are kept: the message is a text part, and
// the tails are read by a person.
func failureReason(err error, stdout, stderr string) string {
	token := "hermes-exited-nonzero"
	var exit *exec.ExitError
	if errors.As(err, &exit) && exit.ExitCode() == rateLimitedExitCode {
		token = "hermes-rate-limited"
	}
	var sb strings.Builder
	fmt.Fprintf(&sb, "reason: %s - %v", token, err)
	if session := hermesSessionID(stderr); session != "" {
		fmt.Fprintf(&sb, "; session: %s", session)
	}
	fmt.Fprintf(&sb, "; stdout tail: %s; stderr tail: %s", tail(stdout, stdoutTailBytes), tail(stderr, stderrTailBytes))
	return sb.String()
}

// cliOversizeReason is the terminal for a cli run whose stdout went past
// the cap applied (b.stdoutCap) by dropped bytes: the token, the session if hermes printed
// one, and the limit named, so a reader lands on the answer's size rather
// than on Hermes or the protocol.
func cliOversizeReason(capBytes int, session string, dropped int64) string {
	var sb strings.Builder
	fmt.Fprintf(&sb, "reason: hermes-cli-oversize - the child's stdout is over the %d-byte limit (cliStdoutCap in bridge.go) by %d bytes",
		capBytes, dropped)
	if session != "" {
		fmt.Fprintf(&sb, "; session: %s", session)
	}
	sb.WriteString("; the answer was refused rather than truncated")
	return sb.String()
}

// hermesSessionID is the session id `hermes chat -Q` printed on stderr, or
// "". The last match: the CLI prints its own line last, after anything a
// tool's nested run echoed; a label with nothing after it matches nothing, so
// no id is reported rather than the next line's first word.
func hermesSessionID(stderr string) string {
	all := sessionIDLine.FindAllStringSubmatch(stderr, -1)
	if len(all) == 0 {
		return ""
	}
	return all[len(all)-1][1]
}

// resultPublishFailedReason is the terminal message for a result artifact
// the bus refused: the token, then a bounded tail of the cause, so the
// reason a person reads says why (an envelope over the bus's maximum, a
// timeout) and not only that it failed.
func resultPublishFailedReason(err error) string {
	return "reason: bus-publish-failed at result - " + tail(err.Error(), publishErrTailBytes)
}

// tail is the last n bytes of s, cut on a rune boundary so the text part
// stays valid UTF-8.
func tail(s string, n int) string {
	if len(s) <= n {
		return s
	}
	cut := len(s) - n
	for cut < len(s) && !utf8.RuneStart(s[cut]) {
		cut++
	}
	return s[cut:]
}

// lookupTask is TasksGet with a bounded retry (the schedules are the
// constants above). A not-found answer is an answer and returns at once. An error
// from before the read opened its consumer (a creation refusal, which is
// what a consumer-cap refusal is) is retried with a growing backoff; an error
// from after it is not, because that consumer is now live for the inactive
// threshold and each retry would open another against the same cap, which
// is the multiplication the look-ahead's replay slots exist to prevent. The
// count is how many lookups were made, which is what the drop log reports: a
// context that ends the loop after one attempt (a shutdown mid-handler) is
// one, not the bound.
func (b *Bridge) lookupTask(ctx context.Context, taskID string, maxAttempts int, backoff time.Duration) (task *lib.Task, attempts int, err error) {
	get := b.tasksGet
	if get == nil {
		get = b.c.TasksGetOpened
	}
	for attempts = 1; attempts <= maxAttempts; attempts++ {
		var opened bool
		task, opened, err = get(ctx, b.cfg.Profile, taskID)
		if err == nil || isTaskNotFound(err) || ctx.Err() != nil {
			return task, attempts, err
		}
		if opened {
			b.cfg.Logger.Warn("task lookup failed after its consumer was created; not retried",
				"task", taskID, "attempt", attempts, "err", err)
			return task, attempts, err
		}
		if attempts < maxAttempts {
			b.cfg.Logger.Warn("task lookup failed; retrying",
				"task", taskID, "attempt", attempts, "of", maxAttempts, "err", err)
			select {
			case <-time.After(backoff * time.Duration(attempts)):
			case <-ctx.Done():
				return nil, attempts, ctx.Err()
			}
		}
	}
	return task, maxAttempts, err
}

// finalize is the single writer of a task's terminal event, idempotent: the
// first caller wins, later callers see stateDone and leave. A non-nil
// resultOutput publishes the result artifact ahead of the terminal event
// inside the same critical section, so a racing finalizer cannot slip its
// final in between. Publishes ride a fresh bounded context, never the
// caller's - the terminal event must go out even when the caller's context
// is already canceled, which is exactly what shutdown looks like. A result
// that fails to publish ends the task failed, because the result was the
// only copy of the deliverable; finalizeCopy is the exception.
func (b *Bridge) finalize(run *taskRun, state lib.TaskState, msg string, resultOutput *string) {
	b.finalizeResult(run, state, msg, resultOutput, nil, false)
}

// finalizeData is finalize for a result whose data part the caller made (a
// card stop's): data rides the last chunk beside the text, in place of the
// chat message finalize folds from the text.
func (b *Bridge) finalizeData(run *taskRun, state lib.TaskState, msg string, resultOutput string, data []byte) {
	b.finalizeResult(run, state, msg, &resultOutput, data, false)
}

// finalizeCopy is finalize for a result that is a copy of an answer already
// on the stream (a turn artifact): its publish is best-effort, and one that
// fails is logged and leaves state and msg as the cause set them, so a
// cancel still ends canceled (payload spec assertion 13).
func (b *Bridge) finalizeCopy(run *taskRun, state lib.TaskState, msg string, resultCopy string) {
	b.finalizeResult(run, state, msg, &resultCopy, nil, true)
}

// clearSeenSecrets empties and closes the task's seen-values set, and
// says at debug how many values the set refused because a pool was full of
// earlier results' entries: a count only, never a value.
func (b *Bridge) clearSeenSecrets(run *taskRun) {
	a := run.act.Load()
	if a == nil {
		return
	}
	if n := a.secrets.Clear(); n > 0 {
		b.cfg.Logger.Debug(fmt.Sprintf("seen-set refused %d values", n), "task", run.origin.TaskID, "refused", n)
	}
}

func (b *Bridge) finalizeResult(run *taskRun, state lib.TaskState, msg string, resultOutput *string, data []byte, copyOnly bool) {
	// The answer as it goes on TASKS, the chat message folded from it
	// included: scrubbed (scrubAnswer), before any lock, as the fold is.
	if resultOutput != nil {
		scrubbed := scrubAnswer(run, *resultOutput)
		resultOutput = &scrubbed
	}
	// noticeMu first and for the whole of it: no steer notice can be in
	// flight past this, and a second finalizer waits here, then leaves on
	// stateDone, as it always waited on mu.
	run.noticeMu.Lock()
	defer run.noticeMu.Unlock()
	run.mu.Lock()
	if run.state == stateDone {
		run.mu.Unlock()
		return
	}
	run.mu.Unlock()
	// What is still queued will never get its turn: each is refused
	// task-ended ahead of the terminal, published with mu released so a
	// stalled bus cannot hold a cancel's kill. turnsClosed keeps the queue
	// empty from here; nothing but finalize sets stateDone, and finalize is
	// serialized on noticeMu, so the state is still not done below.
	b.refuseQueued(context.Background(), run)
	state, err := b.finalizeLocked(run, state, msg, resultOutput, data, copyOnly)
	b.afterTerminal(run, state, err)
}

// afterTerminal is what follows a run's terminal publish, with run.mu
// released: the heartbeat joined, then, if the terminal went out, the run
// cleared from the KV registry and the task table. One that did not go out
// stays registered for the sweep.
func (b *Bridge) afterTerminal(run *taskRun, state lib.TaskState, err error) {
	b.waitActivity(run)
	if err != nil {
		// The task stays in the KV registry, so a restart's sweep writes the
		// terminal event this publish could not.
		b.cfg.Logger.Error("terminal publish failed; sweep will finalize",
			"task", run.origin.TaskID, "state", state, "err", err)
		return
	}
	cctx, ccancel := context.WithTimeout(context.Background(), registryClearTimeout)
	b.clearInFlight(cctx, run.origin.TaskID)
	ccancel()
	b.mu.Lock()
	delete(b.tasks, run.origin.TaskID)
	b.mu.Unlock()
	b.cfg.Logger.Info("task finished", "task", run.origin.TaskID, "state", state)
}

// finalizeLocked is finalizeResult's critical section under run.mu,
// released by defer: the activity drain, the result and the terminal. It
// returns the state the terminal carried (a result that failed to publish
// turns it failed) and the terminal publish's error.
func (b *Bridge) finalizeLocked(run *taskRun, state lib.TaskState, msg string, resultOutput *string, data []byte, copyOnly bool) (lib.TaskState, error) {
	run.mu.Lock()
	defer run.mu.Unlock()
	// The trace first, while the state still admits it: any call still
	// open, and the budget marker if calls were cut, go out ahead of the
	// result inside this critical section, so the activity artifact is
	// complete and nothing of it can follow the final event.
	b.drainActivity(run)
	run.state = stateDone
	if run.panicked.Load() {
		// Fail closed: a recovered panic touched this run, so whatever
		// answer the caller had is not published, and the terminal says
		// why. Read under mu, which the activity door holds when it marks
		// the run (observeDelivery).
		state, msg, resultOutput, data = lib.StateFailed, taskguard.Reason, nil, nil
	}
	// The answer folded for a chat renderer, on a completed task only: any
	// other state's result is a copy beside the terminal's reason. A
	// caller's own data part (finalizeData) takes its place. Folded before
	// the publish window opens: the fold is CPU only, and scanning an answer
	// at the read cap under load would otherwise spend the window the
	// result publish needs.
	var chat []byte
	if resultOutput != nil {
		chat = data
		if chat == nil && state == lib.StateCompleted {
			if part, ok := b.chatPart(*resultOutput); ok {
				chat = part.Data
			}
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), b.resultWindow)
	defer cancel()
	if resultOutput != nil {
		// The chat message is read from the scrubbed answer (resultOutput was
		// replaced with scrubAnswer's copy above); the text a person sees
		// carries no step line (chatanswer.VisibleText).
		if err := b.resultPublish(ctx, run, chatanswer.VisibleOr(*resultOutput), chat); err != nil && copyOnly {
			b.cfg.Logger.Error("result publish failed; the answer is on the stream as a turn, so the terminal keeps its state",
				"task", run.origin.TaskID, "state", state, "err", err)
		} else if err != nil {
			b.cfg.Logger.Error("result publish failed", "task", run.origin.TaskID, "err", err)
			state, msg = lib.StateFailed, resultPublishFailedReason(err)
		}
	}
	b.publishHandoff(ctx, run, state)
	cancel()
	// The terminal on a window of its own: a result that spent the one above
	// (an answer near the cap on a slow pod, a bus that stalled mid-result)
	// would otherwise hand the terminal an expired context, and the task
	// would have no terminal until a restart's sweep.
	tctx, tcancel := context.WithTimeout(context.Background(), terminalPublishTimeout)
	defer tcancel()
	err := b.publishTerminal(tctx, run, state, msg)
	run.terminalTried = true
	tcancel()
	// The task's answers are out: the values seen for their scrub go.
	b.clearSeenSecrets(run)
	return state, err
}

func (b *Bridge) publishTerminal(ctx context.Context, run *taskRun, state lib.TaskState, msg string) error {
	if msg == "" {
		if part, ok := cardsMark(run, state); ok {
			return b.publishStatusParts(ctx, run, state, true, []lib.Part{part})
		}
		return run.exec.PublishStatus(ctx, state, true)
	}
	return b.publishStatusMessage(ctx, run, state, true, msg)
}

// cardsMark is the terminal's mark-only chat message for a completed turn
// that filed kanban cards: the ask stays marked, so the terminal's no-mark
// default does not take it off at the acknowledgement, and the cards'
// notifies settle it (spec-a2a-payloads, "Card work after the task ends").
// The one carrier with no text fallback. Only where something settles it:
// the kanban notifier's Slack plan (deploy/docker/patches/slack_ux_status.py)
// carries the cards' mark, for a Slack conversation with KAGE_SLACK_UX on,
// which the bridge reads from the agent environment it inherits, and only
// when the task's route was recorded, without which no card post reaches the
// conversation. Anywhere else the terminal keeps the default and takes the
// ask off. It reads what publishHandoff reads: a session's single delegated
// child (via.waitCards) on a Slack route waits on its cards (waitsForCardsInTurn), so its turns clear
// cardsFiled, and a card an earlier turn left running is cardsCarried.
func cardsMark(run *taskRun, state lib.TaskState) (lib.Part, bool) {
	a := run.act.Load()
	if state != lib.StateCompleted || a == nil || !(a.cardsFiled.Load() || run.cardsCarried.Load()) || !run.routeRecorded.Load() ||
		!cardsSettleTheAsk(run.origin) {
		return lib.Part{}, false
	}
	part, err := chatmsg.MarkPart(chatmsg.Mark{Ask: run.askKind()})
	return part, err == nil
}

// publishHandoff publishes lib.ArtifactHandoff ahead of the terminal of a
// completed task any of whose turns filed kanban cards whose reports can
// reach the conversation (the route was recorded): the same task-wide fact
// cardsMark carries, so the wake's note reads the same on every route. A
// card an earlier turn left running counts (cardsCarried): a turn that
// waits on its cards clears cardsFiled when it starts, and a wait that gives
// up on the board leaves it cleared. cardsMark carries the same fact only
// where the cards also settle the ask (Slack with KAGE_SLACK_UX on), so a Google Chat conversation, or
// Slack with the flag off, would wake a delegating session with the
// acknowledgement and no word that a card is still running (#3258).
// Best-effort, like every artifact but the result, and on the result's
// window, not the terminal's, so a stalled bus can't spend the terminal's
// publish budget here.
//
// A session's delegated child (via.waitCards) whose last wait answered with
// its settled cards' reports alone (cardsAnswered) publishes
// lib.HandoffCardsReported instead, on the same recorded routes but the
// console's: the kanban
// notifier posts those reports into the conversation too, so the gateway
// leaves the child's answer to them and hands it to the wake alone (#10338).
func (b *Bridge) publishHandoff(ctx context.Context, run *taskRun, state lib.TaskState) {
	a := run.act.Load()
	if state != lib.StateCompleted {
		return
	}
	filed := a != nil && a.cardsFiled.Load()
	carried, routed := run.cardsCarried.Load(), run.routeRecorded.Load()
	publish := a != nil && (filed || carried) && routed
	// Not on the console, whose relay posts no deliverable to drop.
	reported := a != nil && !publish && routed && run.cardsAnswered.Load() && isDelegatedChild(run.origin) && !isConsoleOrigin(run.origin)
	// Once per completed task, booleans and ids only: which condition kept a
	// turn that filed a card from saying so, when the gateway reads it as an
	// answer (#8908).
	b.cfg.Logger.Info("completed task's hand-off decision", "task", run.origin.TaskID,
		"conversation", routeConversationOf(run.origin), "cardsFiled", filed, "cardsCarried", carried,
		"routeRecorded", routed, "published", publish, "cardsReported", reported)
	switch {
	case publish:
		b.publishArtifactPartsCtx(ctx, run, lib.ArtifactHandoff, lib.Part{Kind: "text", Text: lib.HandoffCards})
	case reported:
		b.publishArtifactPartsCtx(ctx, run, lib.ArtifactHandoff, lib.Part{Kind: "text", Text: lib.HandoffCardsReported})
	}
}

// publishUsageLocked publishes one finished turn's cost as a part on the
// usage artifact (payload spec "Reserved artifact names"). The caller holds
// run.mu with the run still running: a finalizer takes the same lock before
// its terminal, so the part is on the stream ahead of the final event, never
// after it. Best-effort, like every artifact but the result; a usage with no
// figure publishes nothing, so a reader sees absence rather than zeroes.
func (b *Bridge) publishUsageLocked(run *taskRun, u lib.Usage) {
	usagePart := b.usagePart
	if usagePart == nil {
		usagePart = lib.UsagePart
	}
	part, err := usagePart(u)
	if err != nil {
		if u != (lib.Usage{Model: u.Model}) {
			// A figure was there and the part was refused (a negative
			// one): say so, since the turn's time and counts are not on
			// the bus. A usage with no figure at all is the quiet case.
			b.cfg.Logger.Warn("usage part refused; the turn's figures are not on the bus",
				"task", run.origin.TaskID, "err", err)
		}
		return
	}
	if run.act.Load() == nil {
		// No activity state means no turn was started through runTask or
		// runTaskAPI (a turn driven by hand in a test); there is no
		// append tracker to publish under, so there is no artifact.
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), finalizePublishTimeout)
	defer cancel()
	b.publishArtifactPartsCtx(ctx, run, lib.ArtifactUsage, part)
}

// cardsSettleTheAsk reports whether the cards of origin's conversation carry
// the ask's settle: a Slack conversation, with KAGE_SLACK_UX on.
func cardsSettleTheAsk(origin *lib.Envelope) bool {
	route, err := routeFor(origin)
	return err == nil && route.Platform == lib.NotifyPlatformSlack && slackUXOn()
}

// askKind is the mark.ask token for the task's prompt (chat.go).
func (r *taskRun) askKind() string {
	prompt, _ := promptFromMessage(r.origin.Payload)
	return askKind(prompt)
}

// errRunEnded is publishWorking finding the run already finalized: there is
// nothing to report and nothing to finalize, the caller just returns.
var errRunEnded = errors.New("run finalized before its working status")

// publishWorking publishes the run's working status under noticeMu, so a
// steer notice that read the run as still submitted lands before it, never
// after: a late "submitted" would fold the task backwards. It publishes only
// if the run is still running when noticeMu is held, and answers errRunEnded
// otherwise. finalize drops mu while it refuses the queue, so a worker can
// take a pending run in that gap and get here; finalize sets stateDone only
// under noticeMu, so the check under it is final both ways - a finalize that
// began first has written its terminal, and one that begins later waits for
// this working.
func (b *Bridge) publishWorking(ctx context.Context, run *taskRun) error {
	run.noticeMu.Lock()
	defer run.noticeMu.Unlock()
	run.mu.Lock()
	running := run.state == stateRunning
	run.mu.Unlock()
	if !running {
		return errRunEnded
	}
	if err := run.exec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		return err
	}
	run.mu.Lock()
	run.workingSent = true
	run.mu.Unlock()
	return nil
}

// publishStatusMessage is PublishStatus with a status.message attached -
// the lib's TaskExecution doesn't carry one, and reasons ride there.
func (b *Bridge) publishStatusMessage(ctx context.Context, run *taskRun, state lib.TaskState, final bool, text string) error {
	return b.publishStatusParts(ctx, run, state, final, []lib.Part{{Kind: "text", Text: text}})
}

// publishStatusParts is publishStatusMessage with the message's parts given.
func (b *Bridge) publishStatusParts(ctx context.Context, run *taskRun, state lib.TaskState, final bool, parts []lib.Part) error {
	origin := run.origin
	payload, err := json.Marshal(lib.StatusUpdate{
		TaskID:    origin.TaskID,
		ContextID: origin.ContextID,
		Status: lib.TaskStatus{
			State: state,
			Message: &lib.Message{
				Role:      "agent",
				MessageID: "msg-" + nuid.Next(),
				Parts:     parts,
				TaskID:    origin.TaskID,
				ContextID: origin.ContextID,
			},
		},
		Final: final,
	})
	if err != nil {
		return err
	}
	env, err := lib.NewStatusUpdateEnvelope(b.from, origin.TaskID, origin.ContextID, origin.CorrelationID, payload)
	if err != nil {
		return err
	}
	return b.c.Publish(ctx, lib.TaskEventsSubject(b.cfg.Profile, origin.TaskID), env, lib.WithResend())
}

// publishResult ships stdout as the result artifact, with chat, when set, on
// its last chunk.
func (b *Bridge) publishResult(ctx context.Context, run *taskRun, output string, chat []byte) error {
	return b.publishChunks(ctx, run, "artifact-"+run.origin.TaskID+"-result", lib.ArtifactResult, output, chat)
}

// publishTextArtifact ships text as one artifact, chunked per A2A rules so
// one huge answer never trips the max-message-size gate.
func (b *Bridge) publishTextArtifact(ctx context.Context, run *taskRun, artifactID, name, text string) error {
	return b.publishChunks(ctx, run, artifactID, name, text, nil)
}

// publishChunks is publishTextArtifact with a chat message's DataPart beside
// the last chunk's text. A last chunk the bus refuses as too large with it
// goes out without it: the text is the deliverable (spec-a2a-payloads, "Chat
// messages", Size).
func (b *Bridge) publishChunks(ctx context.Context, run *taskRun, artifactID, name, text string, chat []byte) error {
	chunks := chunkString(text, b.cfg.ResultChunkSize)
	for i, chunk := range chunks {
		last := i == len(chunks)-1
		parts := []lib.Part{{Kind: "text", Text: chunk}}
		if last && len(chat) > 0 {
			parts = append(parts, lib.Part{Kind: "data", Data: chat})
		}
		err := b.publishChunk(ctx, run, artifactID, name, parts, i > 0, last)
		var refused *lib.A2AError
		if err != nil && len(parts) > 1 && errors.As(err, &refused) && refused.Code == lib.CodeInvalidParams {
			b.cfg.Logger.Warn("result too large with its chat message; published as text", "task", run.origin.TaskID, "err", err)
			err = b.publishChunk(ctx, run, artifactID, name, parts[:1], i > 0, last)
		}
		if err != nil {
			return err
		}
	}
	return nil
}

func (b *Bridge) publishChunk(ctx context.Context, run *taskRun, artifactID, name string, parts []lib.Part, appended, last bool) error {
	payload, err := json.Marshal(lib.ArtifactUpdate{
		TaskID:    run.origin.TaskID,
		ContextID: run.origin.ContextID,
		Artifact: lib.Artifact{
			ArtifactID: artifactID,
			Name:       name,
			Parts:      parts,
		},
		Append:    appended,
		LastChunk: last,
	})
	if err != nil {
		return err
	}
	env, err := lib.NewArtifactUpdateEnvelope(b.from, run.origin.TaskID, run.origin.ContextID, run.origin.CorrelationID, payload)
	if err != nil {
		return err
	}
	return b.c.Publish(ctx, lib.TaskEventsSubject(b.cfg.Profile, run.origin.TaskID), env, lib.WithResend())
}

// killGroup SIGTERMs the subprocess group and arms a SIGKILL for the grace
// period. Caller holds run.mu. The timer is remembered so the reaper stops
// it once the group is gone - an unstopped timer could SIGKILL a recycled
// pgid belonging to somebody else.
func (b *Bridge) killGroup(run *taskRun, pid int) {
	if run.killedAt.IsZero() {
		run.killedAt = time.Now()
	}
	_ = syscall.Kill(-pid, syscall.SIGTERM)
	t := time.AfterFunc(b.cfg.KillGrace, func() {
		_ = syscall.Kill(-pid, syscall.SIGKILL)
	})
	run.killTimers = append(run.killTimers, t)
}

// chunkString splits s into pieces of at most size bytes, never inside a
// UTF-8 rune - each chunk is JSON-marshaled independently, and a rune split
// across chunks would be corrupted to U+FFFD on both sides. An empty s is
// one empty chunk, because a completed task must still carry a result
// artifact (assertion 18).
func chunkString(s string, size int) []string {
	if len(s) <= size {
		return []string{s}
	}
	var out []string
	for len(s) > size {
		cut := size
		for cut > 0 && !utf8.RuneStart(s[cut]) {
			cut--
		}
		if cut == 0 {
			// No rune boundary inside the window (only possible for
			// size < utf8.UTFMax with a multi-byte rune first): take the
			// whole rune rather than loop forever.
			_, cut = utf8.DecodeRuneInString(s)
		}
		out = append(out, s[:cut])
		s = s[cut:]
	}
	return append(out, s)
}

// promptFromMessage joins the message's text parts, a submission's or a
// follow-up's. ok is false when there is nothing textual to ask: no text
// part holds anything but blankRune's runes.
func promptFromMessage(payload json.RawMessage) (string, bool) {
	return promptFromParts(messageParts(payload))
}

// messageParts are the payload's message parts, or nil when it is not a
// message.
func messageParts(payload json.RawMessage) []lib.Part {
	var m lib.Message
	if err := json.Unmarshal(payload, &m); err != nil {
		return nil
	}
	return m.Parts
}

// promptFromParts is promptFromMessage on parts already decoded.
func promptFromParts(parts []lib.Part) (string, bool) {
	var texts []string
	for _, p := range parts {
		if p.Kind == "text" && strings.TrimFunc(p.Text, blankRune) != "" {
			texts = append(texts, p.Text)
		}
	}
	if len(texts) == 0 {
		return "", false
	}
	return strings.Join(texts, "\n\n"), true
}

// blankRune reports a rune that asks nothing: Unicode white space, as Go's
// TrimSpace reads it; U+001C-U+001F, which Python's str.strip() also strips,
// so Hermes's API server refuses a turn of them alone ("No user message
// found", a 400 that would fail the task); and NUL, which the cli executor
// drops from its argv (argvText) and which leaves nothing to ask on either
// executor.
func blankRune(r rune) bool {
	return unicode.IsSpace(r) || r == 0 || (r >= 0x1c && r <= 0x1f)
}

func isTaskNotFound(err error) bool {
	var a2aErr *lib.A2AError
	return errors.As(err, &a2aErr) && a2aErr.Code == lib.CodeTaskNotFound
}

// boundedBuffer keeps the first cap bytes written to it and counts the rest.
// The cli executor's stdout goes through one, so a child's whole output is
// never held: past the cap the answer is refused (cliOversizeReason), and
// a failed run's terminal quotes the stream's tail from a tailBuffer fed
// beside it, not from what this one kept.
type boundedBuffer struct {
	mu      sync.Mutex
	buf     []byte
	cap     int
	dropped int64
}

func newBoundedBuffer(capacity int) *boundedBuffer {
	return &boundedBuffer{cap: capacity}
}

// Write keeps what fits under the cap and counts the rest. It never fails:
// a child's stdout pipe stays open and drained to EOF, so the run reaches
// its own terminal rather than an EPIPE from the kernel.
func (b *boundedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	room := min(b.cap-len(b.buf), len(p))
	if room > 0 {
		b.buf = append(b.buf, p[:room]...)
	}
	b.dropped += int64(len(p) - room)
	return len(p), nil
}

// Dropped is how many bytes arrived past the cap; zero for a stream that fit.
func (b *boundedBuffer) Dropped() int64 {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.dropped
}

// String is what was kept. When the cap cut the stream, a rune the cut
// split is dropped too, so the text it becomes is valid UTF-8; a stream that
// fit is returned whole.
func (b *boundedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	kept := b.buf
	if b.dropped > 0 {
		for i := len(kept) - 1; i >= 0 && i >= len(kept)-utf8.UTFMax; i-- {
			if utf8.RuneStart(kept[i]) {
				if !utf8.FullRune(kept[i:]) {
					kept = kept[:i]
				}
				break
			}
		}
	}
	return string(kept)
}

// tailBuffer keeps the last cap bytes written - the stderr and stdout
// evidence for the failed reason without holding a runaway stream.
type tailBuffer struct {
	mu  sync.Mutex
	buf []byte
	cap int
}

func newTailBuffer(capacity int) *tailBuffer {
	return &tailBuffer{cap: capacity}
}

func (t *tailBuffer) Write(p []byte) (int, error) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.buf = append(t.buf, p...)
	if len(t.buf) > t.cap {
		t.buf = t.buf[len(t.buf)-t.cap:]
	}
	return len(p), nil
}

// String is the kept tail, opened on a rune boundary so the text part it
// becomes is valid UTF-8 (the byte cut in Write can land mid-rune).
func (t *tailBuffer) String() string {
	t.mu.Lock()
	defer t.mu.Unlock()
	start := 0
	for start < len(t.buf) && !utf8.RuneStart(t.buf[start]) {
		start++
	}
	return string(t.buf[start:])
}
