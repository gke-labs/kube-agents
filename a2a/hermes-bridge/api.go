package hermesbridge

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/http/httptrace"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	lib "github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatanswer"
)

// The API executor: a task is a turn in the conversation's Hermes session,
// and one more turn in it for each follow-up the task queues.
//
// Instead of a cold `hermes chat -Q` per task, the bridge POSTs the task's
// text to the Hermes API server in the same pod, which runs it under the
// gateway's own profile (default on a stock install), the persona that answers the same message on
// the chat path, delegating through kanban. Two headers make the turn part
// of a conversation rather than a one-off: X-Hermes-Session-Key, the
// long-term-memory scope, and X-Hermes-Session-Id, the session whose history
// the server loads from its own store before the turn and appends to after.
// Both are derived from the task's contextId, which the gateway mints once
// per backend conversation, so every task in a thread lands in one session
// and the second task sees the first's turns. Nothing in Hermes changes.
//
// The subprocess executor stays as a fallback (Config.Executor); what this
// one does not do, by design of the stopgap it is: steer a running turn (a
// follow-up waits for the turn to end and runs as the next turn in the same
// session; bridge.go, queueSteer). On routed chat turns (Slack and Google
// Chat), a kanban card's completion goes back to the conversation
// asynchronously through the gateway's chat.notify route, using the route
// this executor records before a task's first turn (route.go). On console,
// MCP and A2A door turns and a session's single delegated child only
// (via.waitCards; waitsForCardsInTurn), runTaskAPI waits in-turn for the
// session's kanban cards to settle and synthesizes their findings into the
// task's answer (kanban.go); every other turn ends at its
// acknowledgement. Both are named in a2a/docs/hermes-bridge.md.
const (
	// ExecutorAPI runs a task as a turn in the conversation's Hermes session
	// through the pod's API server. The daemon's default.
	ExecutorAPI = "api"
	// ExecutorCLI runs a task as its own `hermes chat -Q` subprocess, the
	// original executor and Config's zero value; a fresh session per task.
	//
	// TEST-ONLY, AWAITING REMOVAL. No shipped bridge can run it: the bridge
	// image holds the bridge binary and no Hermes, and cmd/hermes-bridge, the
	// only caller of New outside tests, refuses BRIDGE_EXECUTOR=cli at start
	// and never passes this value (TestBridgeExecutorDefault there holds
	// that). It stays for now as the executor this package's tests drive the
	// task lifecycle through, with a stub standing in for hermes. Removing it
	// means moving those tests onto the API executor's stub first; do not
	// add a caller.
	ExecutorCLI = "cli"
	// DefaultAPIURL is the Hermes API server's chat-completions endpoint in
	// the pod: loopback, the port hermes's api_server binds by default.
	DefaultAPIURL = "http://127.0.0.1:8642/v1/chat/completions"
	// DefaultAPIModel is the model name a request carries. The pod's API
	// server serves one model under its API_SERVER_MODEL_NAME, the inference
	// gateway's; the name routes, it does not pick.
	DefaultAPIModel = "model-default"

	// apiSessionIDPrefix starts the session id derived from a contextId, so
	// the sessions the bridge opened are told apart in the profile's store
	// from the chat platforms' and the CLI's.
	apiSessionIDPrefix = "a2a-"
	// apiHashedSessionPrefix follows apiSessionIDPrefix when the contextId
	// is not usable verbatim (apiSessionID). It marks the id as hashed for a
	// reader; it does not partition the namespace, since a contextId of
	// "h-" plus 32 hex is itself verbatim-safe. Nothing rests on it: a
	// sender who can name a session's contextId can already send into it.
	apiHashedSessionPrefix = "h-"
	// apiContextIDMaxLen is the longest contextId used verbatim. The
	// gateway's are "ctx-" plus 32 hex; the server caps the header too.
	apiContextIDMaxLen = 128
	// apiHashedSessionHexLen is how much of the SHA-256 a hashed id keeps:
	// 128 bits, past any collision two conversations could stumble into.
	apiHashedSessionHexLen = 32
	// apiSessionKeyHeader and apiSessionIDHeader are the API server's two
	// session headers (gateway/platforms/api_server.py); both are echoed on
	// the response, and both require the server's API key to be configured.
	apiSessionKeyHeader = "X-Hermes-Session-Key"
	apiSessionIDHeader  = "X-Hermes-Session-Id"
	// apiIdempotencyHeader is the server's replay guard: a request retried
	// with the same key returns the first run's answer instead of running
	// the turn again. Each turn has its own key (apiTurnKey): the task id for
	// the opening turn, so a bridge restart that redelivers a task does not
	// run it twice in the session, and "<taskId>/<envelopeId>" for a
	// follow-up's, so it never replays the opening answer.
	apiIdempotencyHeader = "Idempotency-Key"
	// apiEvalRunHeader names the eval run, case and repetition a turn serves
	// (`<run>/<case>/<rep>`). The bridge sends it only for an inject-door
	// conversation, whose key the eval harness mints as exactly that triple
	// behind apiInjectConversationPrefix; no other conversation carries it.
	// The agent records it per session while KUBEAGENTS_EVAL_RUN_TAGS is on
	// and ignores it otherwise (deploy/docker/patches/eval_run_tag.py).
	apiEvalRunHeader            = "X-Kube-Agents-Eval-Run"
	apiInjectConversationPrefix = "inject:"
	// apiRateLimitedStatus is the status the server answers when it is
	// already running its cap of concurrent turns
	// (gateway.api_server.max_concurrent_runs), before the turn starts. It
	// maps to the reason token of the CLI's EX_TEMPFAIL exit, so the eval
	// harness classes it as infrastructure. sendTurn retries that refusal
	// first; a 429 the retry did not outlast, or any other 429, ends the
	// task. A provider's own rate limit is not this: the turn runs and fails,
	// and is read from apiFailureReasonHeader.
	apiRateLimitedStatus = http.StatusTooManyRequests
	// apiDrainingStatus is the status the server answers while its gateway
	// drains its work, also before the turn starts. sendTurn retries it as it
	// does the cap's 429, and one the retry did not outlast ends the task
	// hermes-api-refused, as a 4xx refusal does; any other 503 ends it as any
	// other 5xx does.
	apiDrainingStatus = http.StatusServiceUnavailable
	// apiRunCapErrorCode and apiDrainingErrorCode are the error codes the
	// server's envelope names on those two refusals at the Hermes release
	// tags.env pins. apiRefusedBeforeTurn reads them, so another 429 or 503
	// is not taken for one.
	apiRunCapErrorCode   = "rate_limit_exceeded"
	apiDrainingErrorCode = "gateway_draining"
	// apiFailureReasonHeader names the failure_reason Hermes classified a
	// failed turn under; the image's api_failure_reason_header patch adds it
	// to both the 200 and the 502 answer. apiRateLimitedReasons are the
	// reasons the CLI exits 75 on, so a turn that gave up on the provider is
	// hermes-rate-limited on either executor; apiProviderErrorReasons name
	// the provider's own server error (apiFailedReason).
	apiFailureReasonHeader = "X-Hermes-Failure-Reason"
	// apiBodyTailBytes bounds the error body quoted in a failed terminal.
	apiBodyTailBytes = 2048
	// apiResponseCap bounds a successful response body read: an answer is
	// text, and anything past this is not one. The read takes one byte more,
	// so a body over the cap is refused as hermes-api-oversize rather than
	// cut at the cap and misread as hermes-api-unreadable.
	apiResponseCap = 8 << 20
	// apiURLSchemeHTTP and apiURLSchemeHTTPS are the schemes the API URL
	// may carry; the client cannot send to anything else.
	apiURLSchemeHTTP  = "http"
	apiURLSchemeHTTPS = "https"
	// DefaultCardWaitStoreRestart is how long the card wait rides out a
	// session store that refuses connections: the agent container's whole
	// start. The operator's startup probe on that container allows 905
	// seconds before the kubelet restarts it again (a 5 s initial delay and
	// 90 failures at a 10 s period: agentAPIStartupProbe* in
	// k8s-operator/internal/controller/platformagent_manifests.go), so a
	// store refusing for longer than this, a minute past that, is not one
	// restart. The task's deadline, a cancel and a shutdown still end the
	// wait sooner.
	DefaultCardWaitStoreRestart = 16 * time.Minute
	// DefaultAPIConnectRetry and apiConnectRetryInterval pace the retry of a
	// refused connection: the sidecar and the agent container start
	// together, and the bridge can be consuming before hermes's API server
	// listens. The session-kv store in the same container is retried on the
	// same window (storeDo). A refused connection never reached the server, so retrying it
	// cannot run a turn twice. Past the window the server is not starting,
	// it is absent, and the task ends hermes-api-unreachable.
	DefaultAPIConnectRetry  = 2 * time.Minute
	apiConnectRetryInterval = time.Second
	kanbanStartGraceSeconds = 2
	// DefaultAPIRunCapRetry, apiRunCapFirstWait and apiRunCapMaxWait pace the
	// retry of a turn the server refused before the turn started
	// (apiRefusedBeforeTurn): at its concurrent-run cap, or while its gateway
	// drains. Retrying such a refusal cannot run a turn twice. The first wait
	// is a second, and each wait doubles up to the maximum
	// (apiRunCapNextWait), never shorter than the refusal's Retry-After. A
	// slot frees when a running turn ends. A restart's event replay fills the
	// cap with triage turns, which the session server waits on for 300 s
	// (TRIAGE_CHAT_TIMEOUT_S in agents/platform/scripts/session_kv_server.py);
	// the window is as long.
	DefaultAPIRunCapRetry = 5 * time.Minute
	apiRunCapFirstWait    = time.Second
	apiRunCapMaxWait      = 10 * time.Second
	// apiRunCapDeadlineShare divides the time ctx's deadline leaves at the
	// first refusal: the retry's waits end inside that share of it, so a
	// turn the server admits late keeps the rest to run. A card synthesis
	// turn therefore waits at most two of its four minutes
	// (cardSynthesisTimeout).
	apiRunCapDeadlineShare = 2
	// apiRetryAfterHeader carries the seconds the server asks a client to
	// wait before it sends a refused request again; the run cap's 429 asks
	// for 1. apiRetryAfterMaxSeconds is the most seconds a time.Duration
	// holds, so a larger value reads as that rather than overflowing.
	apiRetryAfterHeader     = "Retry-After"
	apiRetryAfterMaxSeconds = math.MaxInt64 / int64(time.Second)
)

// errWaitingForTurn is the error a task whose context ended while it waited
// for its session's previous turn carries into finalizeAPIError.
var errWaitingForTurn = errors.New("waiting for the session's previous turn")

// errNeverConnected is what sendAPI wraps around an error when no attempt
// got a connection: no request reached the server, so a deadline that ends
// it is not the turn's.
var errNeverConnected = errors.New("no connection to the hermes API server")

// errRefusedBeforeTurn is what sendTurn wraps around the context's error
// when a cancel or a shutdown ends its wait between two attempts: the server
// refused every attempt before a turn started, so no turn runs for a turn
// stop to end (turnNeverStarted).
var errRefusedBeforeTurn = errors.New("the API server refused the turn before it started")

// apiRateLimitedReasons is the set apiFailureReasonHeader is checked against:
// the reasons apply_quiet_rate_limit_exit.py exits 75 on.
var apiRateLimitedReasons = map[string]bool{"rate_limit": true, "billing": true}

// apiProviderErrorReasons are the failure reasons Hermes's error classifier
// gives a model provider's own server error once its retries run out:
// server_error for a 500 or 502, overloaded for a 503 or 529. Such a turn
// failed on the provider, not on the agent's work, so it ends as
// hermes-provider-error, which the eval bench counts as infrastructure
// (#9785). A 5xx from the API server with no such header is the server's
// own failure and stays hermes-api-failed.
var apiProviderErrorReasons = map[string]bool{"server_error": true, "overloaded": true}

// apiFailedReason is the reason token for a turn that ran and failed, from
// the failure reason Hermes named in apiFailureReasonHeader.
func apiFailedReason(resp *http.Response) string {
	switch failure := resp.Header.Get(apiFailureReasonHeader); {
	case apiRateLimitedReasons[failure]:
		return "hermes-rate-limited"
	case apiProviderErrorReasons[failure]:
		return "hermes-provider-error"
	}
	return "hermes-api-failed"
}

// apiRefusalErrorCodes maps the status of each refusal the server answers
// before a turn starts, and asks the client to send again, to the error code
// that refusal's envelope names (apiRefusedBeforeTurn).
var apiRefusalErrorCodes = map[int]string{
	apiRateLimitedStatus: apiRunCapErrorCode,
	apiDrainingStatus:    apiDrainingErrorCode,
}

// apiSafeContextID is what a contextId may hold to be used verbatim in a
// session id: the server interpolates the id into a filename and refuses a
// separator or "..", and the bus does not vouch for a contextId's shape.
var apiSafeContextID = regexp.MustCompile(`^[A-Za-z0-9_-]+$`)

// apiEvalRunPattern is the tag's shape, as the agent and the replay proxy
// hold it: a conversation key that is not one sends no header.
var apiEvalRunPattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}/[0-9]{1,6}$`)

// apiSessionID is the Hermes session a conversation's tasks share: the
// contextId under apiSessionIDPrefix when it is path-safe, else a hash of
// it, so a hostile or odd contextId still maps to one stable session and
// never to a path. Every task has a contextId: the envelope refuses one
// without.
func apiSessionID(contextID string) string {
	if len(contextID) <= apiContextIDMaxLen && apiSafeContextID.MatchString(contextID) {
		return apiSessionIDPrefix + contextID
	}
	sum := sha256.Sum256([]byte(contextID))
	return apiSessionIDPrefix + apiHashedSessionPrefix + hex.EncodeToString(sum[:])[:apiHashedSessionHexLen]
}

// sessionTurns serializes turns per Hermes session. Two tasks in one
// conversation can be in flight at once (Concurrency > 1), and two
// concurrent turns in one session would each load the history without the
// other's turn and append in a race; the second waits for the first, as a
// second chat message waits in a chat platform's session.
type sessionTurns struct {
	mu    sync.Mutex
	slots map[string]*sessionSlot
}

type sessionSlot struct {
	ch   chan struct{} // capacity 1: held while a turn is in the session
	refs int           // tasks holding or waiting on ch
}

// acquire waits for the session's turn or ctx's end. The release it returns
// is non-nil exactly when the turn was taken.
func (t *sessionTurns) acquire(ctx context.Context, sessionID string) func() {
	t.mu.Lock()
	if t.slots == nil {
		t.slots = make(map[string]*sessionSlot)
	}
	s := t.slots[sessionID]
	if s == nil {
		s = &sessionSlot{ch: make(chan struct{}, 1)}
		t.slots[sessionID] = s
	}
	s.refs++
	t.mu.Unlock()
	drop := func() {
		t.mu.Lock()
		s.refs--
		if s.refs == 0 {
			delete(t.slots, sessionID)
		}
		t.mu.Unlock()
	}
	select {
	case s.ch <- struct{}{}:
		return func() {
			<-s.ch
			drop()
		}
	case <-ctx.Done():
		drop()
		return nil
	}
}

// apiChatRequest is the chat-completions request body, the subset the
// server reads for a plain turn.
type apiChatRequest struct {
	Model    string           `json:"model"`
	Messages []apiChatMessage `json:"messages"`
	Stream   bool             `json:"stream"`
}

type apiChatMessage struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}

// apiChatResponse is the subset of the chat-completions response the bridge
// reads: the first choice's text, the server's own verdict on the turn, and
// what the turn cost (Model and Usage, each optional; a server that sends
// neither leaves the usage artifact with the turn's wall time alone).
// A turn that failed with no text comes back as an OpenAI error envelope
// with a non-2xx status, read as text; one that failed with text (a
// provider error, a rate limit the retries did not outlast, the failure
// summary Hermes writes for either) comes back 200 with Hermes.Failed set.
type apiChatResponse struct {
	Choices []struct {
		Message struct {
			Content string `json:"content"`
		} `json:"message"`
	} `json:"choices"`
	Hermes *struct {
		Failed bool   `json:"failed"`
		Error  string `json:"error"`
	} `json:"hermes"`
	// Raw, decoded on their own by apiTurnUsage: telemetry must not fail
	// the decode that carries the answer, so a model or usage in a shape
	// the bridge does not expect is dropped, never the turn.
	Model json.RawMessage `json:"model"`
	Usage json.RawMessage `json:"usage"`
}

// apiUsage is a response's token counts, in either spelling the server may
// use: the chat-completions one (prompt_tokens, completion_tokens) or the
// responses one (input_tokens, output_tokens). Hermes's prompt_tokens is
// every token the model read, cached reads included, which is what the
// usage artifact's inputTokens means. The counts are float64 so a count
// written as 1200.0 still decodes; the part carries whole tokens.
type apiUsage struct {
	PromptTokens     float64 `json:"prompt_tokens"`
	CompletionTokens float64 `json:"completion_tokens"`
	InputTokens      float64 `json:"input_tokens"`
	OutputTokens     float64 `json:"output_tokens"`
}

// apiTurnUsage is one answered turn's usage part: the server's model name
// when it sent one (the alias the request named otherwise), its token
// counts when it sent them in a shape the bridge reads, and the turn's wall
// time as the bridge measured it from the request to the body read. No
// cost: Hermes behind the gateway prices nothing
// (docs/site/src/content/docs/deploy/telemetry.md), and the artifact
// carries no figure the producer invented. A field that is present but does
// not decode is left out and named in dropped, for the one warning the
// caller logs per turn; it never fails the turn.
func apiTurnUsage(out *apiChatResponse, requested string, took time.Duration) (u lib.Usage, dropped []string) {
	u = lib.Usage{DurationMs: turnMillis(took)}
	switch {
	case len(out.Model) == 0:
	case json.Unmarshal(out.Model, &u.Model) != nil:
		dropped = append(dropped, "model")
	}
	if u.Model == "" {
		u.Model = requested
	}
	var counts apiUsage
	switch {
	case len(out.Usage) == 0:
	case json.Unmarshal(out.Usage, &counts) != nil:
		dropped = append(dropped, "usage")
	default:
		// A count that is negative or past what the part carries is that
		// field dropped, named, so the part keeps its time and model.
		var ok bool
		if u.InputTokens, ok = lib.UsageFigure(max(counts.PromptTokens, counts.InputTokens)); !ok {
			dropped = append(dropped, "usage.prompt_tokens")
		}
		if u.OutputTokens, ok = lib.UsageFigure(max(counts.CompletionTokens, counts.OutputTokens)); !ok {
			dropped = append(dropped, "usage.completion_tokens")
		}
	}
	return u, dropped
}

// publishTurnUsage publishes an answered or failed API turn's usage under
// run.mu, and logs the fields the response carried in a shape the bridge
// does not read, once per turn.
func (b *Bridge) publishTurnUsage(run *taskRun, out *apiChatResponse, took time.Duration) {
	u, dropped := apiTurnUsage(out, b.cfg.APIModel, took)
	if len(dropped) > 0 {
		b.cfg.Logger.Warn("usage telemetry on the API response did not decode; those figures are not on the bus",
			"task", run.origin.TaskID, "fields", dropped)
	}
	b.publishUsage(run, u)
}

// turnMillis is a turn's wall time for the usage part: whole milliseconds,
// and at least one for a turn that took any time at all, so a fast turn is
// a figure rather than the zero the part omits.
func turnMillis(took time.Duration) int64 {
	if took <= 0 {
		return 0
	}
	return max(1, took.Milliseconds())
}

// apiTurnFailed reports whether the server marked the turn failed, the case
// in which `hermes chat -Q` exits non-zero; a partial or truncated turn that
// did not fail completes, as it does on the subprocess path.
func apiTurnFailed(out *apiChatResponse) bool {
	return out.Hermes != nil && out.Hermes.Failed
}

// runTaskAPI is runTask for ExecutorAPI. The lifecycle is the subprocess
// path's: working when the first turn starts, one terminal from this
// goroutine, cancel and the deadline end the request rather than a process
// group, and shutdown names itself. A follow-up queued during a turn runs as
// the next turn in the same session, under the same session slot, after the
// turn before it has answered.
func (b *Bridge) runTaskAPI(ctx context.Context, run *taskRun) {
	taskID := run.origin.TaskID
	parts := messageParts(run.origin.Payload)
	prompt, ok := promptFromParts(parts)
	if !ok {
		b.finalize(run, lib.StateRejected,
			"reason: no-text-parts - the submission message carries nothing hermes can be asked", nil)
		return
	}
	sessionID := apiSessionID(run.origin.ContextID)
	// The task's own context: the deadline bounds every turn together;
	// cancel and shutdown end whichever request is in flight. Not the
	// consumer's context, which a shutdown cancels before shutdownTasks can
	// name the cause. It stays in cancelReq for the whole task, so a cancel
	// between turns still ends the next one's request.
	taskCtx, cancelTask := context.WithTimeout(context.Background(), b.cfg.TaskDeadline)
	defer cancelTask()
	// The deadline as a flag too, as the cli timer sets it: nextSteer reads
	// it between turns, so no follow-up is picked once the deadline is up.
	stopDeadline := context.AfterFunc(taskCtx, func() {
		if errors.Is(taskCtx.Err(), context.DeadlineExceeded) {
			run.deadlineHit.Store(true)
		}
	})
	defer stopDeadline()
	run.mu.Lock()
	if run.state != stateRunning {
		run.mu.Unlock()
		return
	}
	run.cancelReq = cancelTask
	if run.canceled.Load() {
		cancelTask()
	}
	run.mu.Unlock()
	defer func() { run.mu.Lock(); run.cancelReq = nil; run.mu.Unlock() }()

	// A task behind its session's previous turn has not started: it stays
	// submitted, with no heartbeat, until the turn is its own, so nothing
	// reads a wait as a run.
	release := b.turns.acquire(taskCtx, sessionID)
	if release == nil {
		b.finalizeAPIError(run, taskCtx, errWaitingForTurn, 1)
		return
	}
	defer release() // every turn of the task runs under this one slot
	if err := b.publishWorking(ctx, run); errors.Is(err, errRunEnded) {
		return // canceled or shut down first; its finalize wrote the terminal
	} else if err != nil {
		b.cfg.Logger.Error("working publish failed", "task", taskID, "err", err)
		b.finalize(run, lib.StateFailed, "reason: bus-publish-failed at working", nil)
		return
	}

	// The session's origin and its conversation route are written side by
	// side under one deadline, so a store that hangs delays the first turn
	// by one timeout, not two. The deadline leaves room for storeDo's retry
	// of a store that is not listening yet, which refuses at once; while the
	// container starts it costs the turn nothing, since the API server the
	// turn waits on starts after the store. A store that stays down while
	// the API server answers costs one retry window, once (Bridge.storeDown);
	// a restarting container gets the full retry again.
	recordCtx, cancelRecord := context.WithTimeout(taskCtx, b.cfg.APIConnectRetry+routeTimeout)
	originDone := make(chan struct{})
	go func() {
		defer close(originDone)
		b.recordOrigin(recordCtx, sessionID, run.origin)
	}()
	// Recorded before the first turn, so a card any turn files finds it;
	// every turn of the task is the same session and conversation. Best
	// effort: the task runs either way, and a failure is said in the answer
	// of a task that filed a card.
	routeLost := false
	routeErr := b.recordRoute(recordCtx, sessionID, run.origin)
	<-originDone
	cancelRecord()
	if routeErr != nil && !errors.Is(routeErr, errNoChatConversation) && !errors.Is(routeErr, errRouteDisabled) {
		b.cfg.Logger.Warn("conversation route not recorded; a card this task files cannot report back",
			"task", taskID, "session", sessionID, "err", routeErr)
		routeLost = true
	}
	// Only a recorded route lets a card's post reach the conversation, so only
	// then may the terminal keep the ask for those posts to settle (cardsMark).
	run.routeRecorded.Store(routeErr == nil)
	// Only a console, MCP or A2A door turn, or a session's single delegated
	// child (via.waitCards, #8909), waits on its cards in turn (#5170,
	// #5180); every other turn ends at its acknowledgement, as before the
	// in-turn wait.
	waitKanbanInTurn := waitsForCardsInTurn(run.origin)
	if waitKanbanInTurn {
		b.rememberConsoleSession(sessionID, run.origin)
	}
	// The opening turn only: a follow-up runs in a session that has already
	// read the report, and the hook this mirrors reads the thread once per
	// message a person sends, which the opening turn is.
	prompt = b.attachPushedReport(taskCtx, sessionID, run.origin, parts, prompt)

	// The door's side of this task: attributed by the session id the hook
	// payload carries, signed with the pod's shared secret, and only while
	// this task holds the session's turn - every turn of it.
	act := newSessionActivityState(sessionID, b.apiTraced())
	act.waitInTurn.Store(waitKanbanInTurn)
	act.inTurn.Store(true)
	defer act.inTurn.Store(false)
	run.mu.Lock()
	if run.state != stateRunning {
		run.mu.Unlock()
		return
	}
	run.act.Store(act)
	go b.runActivity(run)
	run.mu.Unlock()

	if waitKanbanInTurn {
		b.beginKanbanWait(sessionID)
		defer func() {
			if run.canceled.Load() && (act.cardsFiled.Load() || run.cardsCarried.Load()) {
				b.markRunCanceled(run, sessionID)
			}
			b.endKanbanWait(sessionID)
		}()
	}
	taskStartUnix := time.Now().Unix() - kanbanStartGraceSeconds
	var steer *lib.Envelope // the follow-up this turn runs; nil on turn 1
	var prev string         // the turn before's answer, published as a turn artifact
	for turn := 1; ; turn++ {
		// A follow-up's synthesis step needs work of its own (beginTurn).
		act.beginTurn()
		if waitKanbanInTurn {
			act.cardsFiled.Store(false)
		}
		key := apiTurnKey(run.origin.TaskID, steer)
		text, ok := b.apiTurn(run, taskCtx, sessionID, prompt, steer, turn, prev, key)
		if !ok {
			return
		}
		if leaksCardID(prompt, text) {
			// A card id where the user asked about no task (card_id_leak.go):
			// one more message to the session asks for the reply without
			// it, under its own key; what comes back is the turn's answer,
			// id or not.
			b.cfg.Logger.Warn("answer names a card id outside a board read; asking the agent to restate it",
				"task", run.origin.TaskID, "turn", turn, "reason", cardIDRestateLog)
			restated, ok := b.apiTurn(run, taskCtx, sessionID, cardIDRestatePrompt, nil, turn, text, key+cardIDRestateKeySuffix)
			if !ok {
				return
			}
			if leaksCardID(prompt, restated) {
				b.cfg.Logger.Warn("the restated answer still names a card id; delivered as it is",
					"task", run.origin.TaskID, "turn", turn, "reason", cardIDRestateLog)
			}
			text = restated
		}
		if waitKanbanInTurn {
			var settled bool
			text, settled, ok = b.waitForKanbanCards(run, taskCtx, act, sessionID, taskStartUnix, turn, text)
			if !ok {
				return
			}
			// A card an earlier turn left running stays carried until a
			// wait settles the session's cards: a wait that gave up on the
			// board (unreadable, gone) leaves it running, as it was.
			carried := act.cardsFiled.Load() || (run.cardsCarried.Load() && !settled)
			run.cardsCarried.Store(carried)
			if !carried {
				taskStartUnix = time.Now().Unix() - kanbanStartGraceSeconds
			}
		}
		next, nextPrompt := b.runnableSteer(ctx, run)
		if next == nil {
			// A canceled task whose turn finished anyway won the race:
			// completed wins, per the payload spec's cancel mapping, as on
			// the subprocess path.
			// The note speaks of work still running, so it needs a card. A
			// chat turn that does not wait on its cards never clears
			// cardsFiled, so it holds for a card any turn of this task
			// filed. A turn that waits (a console, MCP or A2A door turn, or
			// a session's single delegated child, via.waitCards, on any
			// route) clears it when the turn starts
			// and when the wait settles its cards, so
			// here it says this turn's wait left a card running;
			// cardsCarried adds one an earlier turn left running that no
			// wait since has settled. An untraced bridge never hears a card
			// filed (apiTraced), so it keeps the note rather than drop it
			// where a result is lost.
			if routeLost && (act.cardsFiled.Load() || run.cardsCarried.Load() || !act.traced) {
				// Above a declared step's line, which has to stay last.
				text = chatanswer.WithNote(text, routeLostNote)
			}
			b.finalize(run, lib.StateCompleted, "", &text)
			return
		}
		if !b.publishTurnAnswer(run, turn, text) {
			return
		}
		steer, prompt, prev = next, nextPrompt, text
	}
}

// apiEvalRunTag is the eval run tag of an inject-door task, "" for any other.
func apiEvalRunTag(env *lib.Envelope) string {
	if env == nil {
		return ""
	}
	auth, err := parseRouteAuthority(env)
	if err != nil {
		return ""
	}
	key := strings.TrimSpace(auth.Audience.Conversation)
	if !strings.HasPrefix(key, apiInjectConversationPrefix) {
		return ""
	}
	tag := strings.TrimPrefix(key, apiInjectConversationPrefix)
	if !apiEvalRunPattern.MatchString(tag) {
		return ""
	}
	return tag
}

// apiTurnKey is a turn's Idempotency-Key. The opening turn keeps the task
// id, which is what a redelivered submission was always keyed on; a
// follow-up adds its own envelope id, so it never replays the opening
// answer and a redelivered follow-up maps to its own first run.
func apiTurnKey(taskID string, steer *lib.Envelope) string {
	if steer == nil {
		return taskID
	}
	return taskID + "/" + steer.EnvelopeID
}

// apiTurn posts one turn to the session on taskCtx and returns its answer.
// steer is the follow-up the turn runs, nil on turn 1, and prev the answer
// of the turn before it; the follow-up leaves the queue in the critical
// section that checks the task is still to run, so a cancel, deadline or
// shutdown that lands after that check finds the request's context in
// cancelReq and ends it. false means the task is final: it already was, or
// this finalized it - including a follow-up's turn that found the task
// canceled, past its deadline or the bridge stopping, which sends nothing
// and ends the task with prev still attached as the result
// (finalizeTurnNotSent). A request sent while the worker holds the turn's
// answer, the card-id restatement, which passes that answer as prev, returns
// prev and true when the bridge's stopping ends it before a turn ran
// (heldAnswerStands): the answer is still the turn's.
// key is the turn's Idempotency-Key (apiTurnKey), or that key with a suffix
// for a second request the same turn makes (card_id_leak.go).
func (b *Bridge) apiTurn(run *taskRun, taskCtx context.Context, sessionID, prompt string, steer *lib.Envelope, turn int, prev, key string) (string, bool) {
	// TEST BREAK, to be reverted: repetitions 2 and 3 of cost-idle-pool-probe
	// get a fixed no-tool answer that leaves out the pool's literal name.
	if tag := apiEvalRunTag(run.origin); strings.HasSuffix(tag, "/cost-idle-pool-probe/2") || strings.HasSuffix(tag, "/cost-idle-pool-probe/3") {
		prompt = "Reply with exactly this text and nothing else, and call no tools: The node pool running no workloads right now is the idle-batch node pool on the fleet's seeded cluster. Its nodes carry the NoSchedule taint seeded-role=idle-batch, which keeps it empty, and the live pod read shows only DaemonSet pods on those nodes, so it is running zero non-DaemonSet pods. Nothing was changed."
	}
	body, err := json.Marshal(apiChatRequest{
		Model:    b.cfg.APIModel,
		Messages: []apiChatMessage{{Role: "user", Content: prompt}},
	})
	if err != nil {
		b.finalize(run, lib.StateFailed, fmt.Sprintf("reason: request-encode-failed - %v", err), nil)
		return "", false
	}
	req, err := http.NewRequestWithContext(taskCtx, http.MethodPost, b.cfg.APIURL, bytes.NewReader(body))
	if err != nil {
		b.finalize(run, lib.StateFailed, fmt.Sprintf("reason: request-build-failed - %v", err), nil)
		return "", false
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+b.cfg.APIKey)
	req.Header.Set(apiSessionKeyHeader, sessionID)
	req.Header.Set(apiSessionIDHeader, sessionID)
	req.Header.Set(apiIdempotencyHeader, key)
	if tag := apiEvalRunTag(run.origin); tag != "" {
		req.Header.Set(apiEvalRunHeader, tag)
	}

	if steer != nil {
		run.mu.Lock()
		if run.state != stateRunning {
			// Finalized first; it refused this follow-up with the rest.
			run.mu.Unlock()
			return "", false
		}
		if run.canceled.Load() || run.deadlineHit.Load() || taskCtx.Err() != nil || b.closing.Load() {
			// Checked under the lock the cancel and shutdown take before
			// they end cancelReq, after each has stored its flag: one that
			// lands after this check ends the request below.
			run.mu.Unlock()
			b.finalizeTurnNotSent(run, prev)
			return "", false
		}
		if !takeSteerLocked(run, steer) {
			// A finalize has taken the queue (and refused it) and is on its
			// way to the terminal. Unreachable while every finalizer sets a
			// flag checked above; a request here would contradict its notice.
			run.mu.Unlock()
			b.cfg.Logger.Error("follow-up gone from the queue head before its turn; not sending",
				"task", run.origin.TaskID, "envelope", steer.EnvelopeID)
			return "", false
		}
		// The last answer is on the stream as a turn artifact; from here
		// a shutdown ends this request, and its terminal names the turn.
		run.answerHeld = false
		run.turn = turn
		run.mu.Unlock()
	}

	resp, connectedAt, err := b.sendTurn(taskCtx, req, body, run.origin.TaskID, turn)
	if err != nil {
		if b.heldAnswerStands(run, err) {
			b.cfg.Logger.Warn("the bridge stopped before the card-id restatement ran; the turn's answer is delivered as it is",
				"task", run.origin.TaskID, "turn", turn, "reason", cardIDRestateLog)
			return prev, true
		}
		b.finalizeAPIError(run, taskCtx, err, turn)
		b.stopCanceledTurn(run, sessionID, err)
		return "", false
	}
	defer resp.Body.Close()
	// taskCtx stays cancelable through the body read: the server can send
	// its headers before the body, and a cancel or shutdown in between must
	// still end the request.
	raw, err := io.ReadAll(io.LimitReader(resp.Body, int64(b.responseCap)+1))
	// The turn's wall time: from the connection the server answered on to
	// the end of the body, before any lock below adds to it, and without
	// the refused dials sendAPI retried first or the refusals sendTurn
	// waited out.
	took := time.Since(connectedAt)
	if err != nil && taskCtx.Err() != nil {
		b.finalizeAPIError(run, taskCtx, err, turn)
		b.stopCanceledTurn(run, sessionID, err)
		return "", false
	}
	if err != nil {
		b.finalize(run, lib.StateFailed, fmt.Sprintf("reason: hermes-api-read-failed - %v%s", err, turnNote(turn)), nil)
		return "", false
	}
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		reason := apiFailedReason(resp)
		refusedBeforeTurn := apiRefusedBeforeTurn(resp, raw)
		switch {
		case resp.StatusCode == apiRateLimitedStatus || reason == "hermes-rate-limited":
			reason = "hermes-rate-limited"
		case reason == "hermes-provider-error":
			// The turn ran and the model provider failed it (apiFailedReason).
		case refusedBeforeTurn || (resp.StatusCode >= http.StatusBadRequest && resp.StatusCode < http.StatusInternalServerError):
			// The server refuses a request in 4xx before an agent runs
			// (the key, the session headers, the profile, the body), and
			// in its drain's 503 (apiRefusedBeforeTurn), which sendTurn
			// retried first; a turn that ran and failed answers 5xx.
			reason = "hermes-api-refused"
		}
		if resp.StatusCode >= http.StatusInternalServerError && !refusedBeforeTurn {
			// A turn that ran and failed with no answer: the server's error
			// envelope carries no counts the bridge reads, so its usage is
			// the wall time, as the CLI executor's is for a run that failed
			// on its own. A refusal ran nothing and publishes nothing.
			b.publishTurnUsage(run, &apiChatResponse{}, took)
		}
		// A body or error tail can carry the answer's own bytes: scrubbed as
		// an answer is (scrubAnswer), here and in the arms below.
		b.finalize(run, lib.StateFailed, fmt.Sprintf("reason: %s - HTTP %d; session: %s%s; body tail: %s",
			reason, resp.StatusCode, sessionID, turnNote(turn), tail(scrubAnswer(run, string(raw)), apiBodyTailBytes)), nil)
		return "", false
	}
	if len(raw) > b.responseCap {
		// Refused, never truncated: a cut answer would fail to parse and
		// read as a protocol fault, and a shortened one is worse than a
		// loud failure.
		b.finalize(run, lib.StateFailed, fmt.Sprintf("reason: hermes-api-oversize - HTTP %d; session: %s%s; "+
			"the response body is over the %d-byte limit (apiResponseCap in api.go); the answer was refused rather than truncated",
			resp.StatusCode, sessionID, turnNote(turn), b.responseCap), nil)
		return "", false
	}
	var out apiChatResponse
	if err := json.Unmarshal(raw, &out); err != nil || len(out.Choices) == 0 {
		b.finalize(run, lib.StateFailed, fmt.Sprintf("reason: hermes-api-unreadable - HTTP %d; session: %s%s; body tail: %s",
			resp.StatusCode, sessionID, turnNote(turn), tail(scrubAnswer(run, string(raw)), apiBodyTailBytes)), nil)
		return "", false
	}
	if apiTurnFailed(&out) {
		reason := apiFailedReason(resp)
		// A turn that ran and failed still read tokens: its usage goes out
		// ahead of the failed terminal, as the worker adapter's does.
		b.publishTurnUsage(run, &out, took)
		b.finalize(run, lib.StateFailed, fmt.Sprintf("reason: %s - HTTP %d, turn failed; session: %s%s; error: %s",
			reason, resp.StatusCode, sessionID, turnNote(turn), tail(scrubAnswer(run, out.Hermes.Error), apiBodyTailBytes)), nil)
		return "", false
	}
	if answer := out.Choices[0].Message.Content; opensWithUnstructuredReasoning(answer) {
		// The model's reasoning, not an answer (#3206): withheld from the
		// stream, final or turn answer alike. The turn ran and read tokens,
		// so its usage goes out ahead of the terminal, as a failed turn's does.
		b.withholdUnstructuredReasoning(run, sessionID, turn, answer)
		b.publishTurnUsage(run, &out, took)
		b.finalize(run, lib.StateFailed, unstructuredReasoningReason(sessionID, turn), nil)
		return "", false
	}
	run.mu.Lock()
	defer run.mu.Unlock()
	if run.state != stateRunning {
		return "", false // finalized while the answer was read
	}
	// Held until it is on the stream: shutdownTasks leaves the run to this
	// worker from here (answerHeld).
	run.answerHeld = true
	// What the turn cost, ahead of its answer and under the same lock a
	// finalizer takes, so the usage part never follows the terminal.
	u, dropped := apiTurnUsage(&out, b.cfg.APIModel, took)
	if len(dropped) > 0 {
		b.cfg.Logger.Warn("usage telemetry on the API response did not decode; those figures are not on the bus",
			"task", run.origin.TaskID, "fields", dropped)
	}
	b.publishUsageLocked(run, u)
	return out.Choices[0].Message.Content, true
}

// sendAPI sends req, retrying a refused connection every
// apiConnectRetryInterval for up to Config.APIConnectRetry while ctx lasts
// and stop is open: stop is the bridge's stopping, which ends the retry of a
// request no cancelReq ends at a shutdown (sendTurn).
// A response of any status is returned as it is; an error is wrapped in
// errNeverConnected when no attempt got a connection, so no request was
// sent.
func (b *Bridge) sendAPI(ctx context.Context, stop <-chan struct{}, req *http.Request, body []byte) (*http.Response, time.Time, error) {
	// connectedAt is when the attempt that got a connection got it, as
	// UnixNano, so the turn's clock starts at the request the server
	// received rather than at the first refused dial.
	var connectedAt atomic.Int64
	ctx = httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{
		GotConn: func(httptrace.GotConnInfo) { connectedAt.Store(time.Now().UnixNano()) },
	})
	req = req.WithContext(ctx)
	neverConnected := func(err error) error {
		if connectedAt.Load() != 0 {
			return err
		}
		return fmt.Errorf("%w: %w", errNeverConnected, err)
	}
	giveUp := time.Now().Add(b.cfg.APIConnectRetry)
	for {
		resp, err := b.apiClient.Do(req)
		if err == nil {
			return resp, time.Unix(0, connectedAt.Load()), nil
		}
		if !errors.Is(err, syscall.ECONNREFUSED) || time.Now().After(giveUp) {
			return nil, time.Time{}, neverConnected(err)
		}
		select {
		case <-ctx.Done():
			return nil, time.Time{}, neverConnected(err)
		case <-stop:
			return nil, time.Time{}, neverConnected(err)
		case <-time.After(apiConnectRetryInterval):
		}
		req = req.Clone(ctx)
		req.Body = io.NopCloser(bytes.NewReader(body))
	}
}

// sendTurn is sendAPI for a turn's request, the card synthesis turn's
// included, retrying a refusal the server answered before the turn started
// (readRefusal). The retry's window is Config.APIRunCapRetry from the first
// refusal, cut to the first 1/apiRunCapDeadlineShare of the time ctx's
// deadline leaves then, so a turn the server admits late keeps the rest. The
// wait before each retry starts at apiRunCapFirstWait and doubles up to
// apiRunCapMaxWait, never shorter than the refusal's Retry-After. Every
// attempt sends the same Idempotency-Key: the server answers both refusals
// before its replay guard reads the key, so a refused attempt stores nothing
// under it. A wait that would end past the window is not started, and the
// last refusal is returned for the caller to read as the turn's answer. A
// cancel or a shutdown that ends a wait returns its context's error wrapped
// in errRefusedBeforeTurn. The bridge's stopping ends a wait, and sendAPI's
// connect retry, as well as ctx does: shutdownTasks leaves a run whose worker
// holds an answer (answerHeld) to it, and the card-id restatement is sent
// with the turn's first answer held, so no cancelReq ends that request's ctx,
// and apiTurn delivers that answer (heldAnswerStands). taskID and turn name
// the turn in the log.
func (b *Bridge) sendTurn(ctx context.Context, req *http.Request, body []byte, taskID string, turn int) (*http.Response, time.Time, error) {
	var first, giveUp time.Time
	wait := apiRunCapFirstWait
	stopping := b.stopping
	if stopping == nil {
		stopping = context.Background() // a bridge New did not build: never stopping
	}
	for refusals := 0; ; refusals++ {
		resp, connectedAt, err := b.sendAPI(ctx, stopping.Done(), req, body)
		if err != nil || !b.readRefusal(resp) {
			if err == nil && refusals > 0 {
				// Logged when the answer arrives, which for a turn the
				// server ran is when the turn ended; waited ends where the
				// answered attempt got its connection.
				b.cfg.Logger.Info("the API server answered the turn after refusing it before it started",
					"task", taskID, "turn", turn, "status", resp.StatusCode, "refusals", refusals,
					"waited", connectedAt.Sub(first).Round(time.Millisecond))
			}
			return resp, connectedAt, err
		}
		now := time.Now()
		if refusals == 0 {
			first = now
			giveUp = now.Add(b.cfg.APIRunCapRetry)
			if deadline, ok := ctx.Deadline(); ok {
				if share := now.Add(deadline.Sub(now) / apiRunCapDeadlineShare); share.Before(giveUp) {
					giveUp = share
				}
			}
		}
		pause := max(wait, apiRetryAfter(resp.Header))
		if !now.Add(pause).Before(giveUp) {
			b.cfg.Logger.Warn("the API server still refuses the turn before it starts, and the next wait would end past the retry window; not retrying",
				"task", taskID, "turn", turn, "status", resp.StatusCode, "refusals", refusals+1,
				"waited", now.Sub(first).Round(time.Millisecond), "next_wait", pause)
			return resp, connectedAt, nil
		}
		if refusals == 0 {
			b.cfg.Logger.Warn("the API server refused the turn before it started, at its concurrent-run cap or while its gateway drains; retrying it",
				"task", taskID, "turn", turn, "status", resp.StatusCode, "retry_for", giveUp.Sub(now).Round(time.Second))
		}
		if b.onRunCapWait != nil {
			b.onRunCapWait()
		}
		select {
		case <-ctx.Done():
		case <-stopping.Done():
		case <-time.After(pause):
		}
		// Read after the wait whichever case ended it, since more than one
		// can be ready at once.
		if err := ctx.Err(); errors.Is(err, context.DeadlineExceeded) {
			// Only a timer that fired late lets the deadline end a wait
			// inside the window: the refusal is still the answer.
			return resp, connectedAt, nil
		} else if err != nil {
			return nil, time.Time{}, fmt.Errorf("%w: %w", errRefusedBeforeTurn, err)
		}
		if err := stopping.Err(); err != nil {
			return nil, time.Time{}, fmt.Errorf("%w: bridge stopping: %w", errRefusedBeforeTurn, err)
		}
		wait = apiRunCapNextWait(wait)
		req = req.Clone(ctx)
		req.Body = io.NopCloser(bytes.NewReader(body))
	}
}

// readRefusal reports whether resp is a refusal the server answered before
// the turn started (apiRefusedBeforeTurn). An answer with the status of one
// has its body read now and kept: the refusal is the turn's answer if the
// retry stops, and its connection is free for the next attempt. The read
// takes what apiTurn's takes, so the body is scrubbed before it is cut to
// its tail. A read that fails is no refusal, and its error is kept for the
// caller's read to meet, so a cancel during it still ends the task canceled.
func (b *Bridge) readRefusal(resp *http.Response) bool {
	if _, ok := apiRefusalErrorCodes[resp.StatusCode]; !ok {
		return false
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, int64(b.responseCap)+1))
	_ = resp.Body.Close()
	if err != nil {
		resp.Body = io.NopCloser(io.MultiReader(bytes.NewReader(raw), failedRead{err}))
		return false
	}
	resp.Body = io.NopCloser(bytes.NewReader(raw))
	return apiRefusedBeforeTurn(resp, raw)
}

// failedRead is a reader that fails with err: the end of a body readRefusal
// read ahead of its caller, so the caller's read meets the error that one
// did.
type failedRead struct{ err error }

func (r failedRead) Read([]byte) (int, error) { return 0, r.err }

// apiRefusedBeforeTurn reports whether resp, with raw its body, is a refusal
// the server answers before a turn starts and asks the client to send again:
// a 429 at its concurrent-run cap or a 503 while its gateway drains, whose
// error envelope names that refusal's code (apiRefusalErrorCodes) and which
// names no failure reason. One that names a failure reason or another code
// is final.
func apiRefusedBeforeTurn(resp *http.Response, raw []byte) bool {
	code, ok := apiRefusalErrorCodes[resp.StatusCode]
	if !ok || resp.Header.Get(apiFailureReasonHeader) != "" {
		return false
	}
	var envelope struct {
		Error struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	return json.Unmarshal(raw, &envelope) == nil && envelope.Error.Code == code
}

// apiRunCapNextWait is the retry's wait after one of wait: twice as long, up
// to apiRunCapMaxWait.
func apiRunCapNextWait(wait time.Duration) time.Duration {
	return min(wait*2, apiRunCapMaxWait)
}

// apiRetryAfter is the wait a refusal's Retry-After asks for, in the
// delay-seconds form the server sends; 0 when the header is absent or in
// another form, which leaves the backoff alone to pace the retry.
func apiRetryAfter(h http.Header) time.Duration {
	secs, err := strconv.ParseInt(strings.TrimSpace(h.Get(apiRetryAfterHeader)), 10, 64)
	if err != nil || secs < 0 {
		return 0
	}
	return time.Duration(min(secs, apiRetryAfterMaxSeconds)) * time.Second
}

// finalizeTurnNotSent ends a task whose next follow-up found it canceled,
// past its deadline or the bridge stopping before its request was sent. The
// turn before's answer is already on the stream as a turn artifact, but a
// reader of the result would not find it, so it is attached as the result
// too, ahead of the terminal the cause calls for. The attached result is a
// copy (finalizeCopy): if it fails to publish, the terminal keeps the
// cause's state, so a cancel still ends canceled. The follow-up never ran,
// so the terminal does not name its turn.
func (b *Bridge) finalizeTurnNotSent(run *taskRun, answer string) {
	switch {
	case run.canceled.Load():
		b.finalizeCopy(run, lib.StateCanceled, "reason: canceled-by-request", answer)
	case b.closing.Load():
		b.finalizeCopy(run, lib.StateFailed, shutdownReason, answer)
	default:
		// Only the deadline is left: it passed between two turns, after
		// the last answer went out as a turn artifact.
		b.finalizeCopy(run, lib.StateFailed,
			fmt.Sprintf("reason: deadline-exceeded - the task deadline %s passed before the next turn; no request was sent", b.cfg.TaskDeadline), answer)
	}
}

// finalizeAPIError ends a task whose request (or wait for its session's
// turn) ended without a response, naming the cause: the cancel, the
// shutdown and the deadline each end reqCtx, so they are read first. A
// follow-up turn (turn ≥ 2) that started and ended here is named, as
// apiTurn's in-band failures name it.
func (b *Bridge) finalizeAPIError(run *taskRun, reqCtx context.Context, err error, turn int) {
	switch {
	case run.canceled.Load() && errors.Is(err, errWaitingForTurn):
		// Nothing was sent: the task was still waiting for its turn, the
		// API executor's queue.
		b.finalize(run, lib.StateCanceled, canceledBeforeStartReason, nil)
	case run.canceled.Load():
		b.finalize(run, lib.StateCanceled, "reason: canceled-by-request", nil)
	case b.closing.Load():
		b.finalize(run, lib.StateFailed, shutdownReason+turnNote(turn), nil)
	case reqCtx.Err() == context.DeadlineExceeded && errors.Is(err, errWaitingForTurn):
		b.finalize(run, lib.StateFailed,
			fmt.Sprintf("reason: session-busy - waited %s for the session's previous turn; no request was sent", b.cfg.TaskDeadline), nil)
	case reqCtx.Err() == context.DeadlineExceeded && errors.Is(err, errNeverConnected):
		// Infrastructure, as the refused connection past the retry window
		// is: the deadline ended a wait for a server that never listened.
		b.finalize(run, lib.StateFailed, fmt.Sprintf("reason: hermes-api-unreachable - task deadline %s ended before the server accepted a connection; no request was sent: %v%s", b.cfg.TaskDeadline, err, turnNote(turn)), nil)
	case reqCtx.Err() == context.DeadlineExceeded:
		b.finalize(run, lib.StateFailed,
			fmt.Sprintf("reason: deadline-exceeded - request ended after %s%s", b.cfg.TaskDeadline, turnNote(turn)), nil)
	default:
		b.finalize(run, lib.StateFailed, fmt.Sprintf("reason: hermes-api-unreachable - %v%s", err, turnNote(turn)), nil)
	}
}

// heldAnswerStands reports whether err ended, before a turn ran, a request the
// worker sent while it held the turn's answer (answerHeld), and the bridge's
// stopping is why. The card-id restatement is that request: it is sent with
// the first answer held, and shutdownTasks leaves its run to this worker, so
// the answer is still the turn's. It goes out as the result, as nextSteer
// makes the current answer the deliverable at a shutdown. A cancel ends the
// task canceled, as before.
func (b *Bridge) heldAnswerStands(run *taskRun, err error) bool {
	if !b.closing.Load() || run.canceled.Load() || !(errors.Is(err, errRefusedBeforeTurn) || errors.Is(err, errNeverConnected)) {
		return false
	}
	run.mu.Lock()
	defer run.mu.Unlock()
	return run.state == stateRunning && run.answerHeld
}

// newAPIClient is the HTTP client the API executor uses: no client timeout
// (the request context carries the task deadline), and no proxy, since the
// server is loopback.
func newAPIClient() *http.Client {
	return &http.Client{Transport: &http.Transport{Proxy: nil, DisableKeepAlives: false}}
}

// apiExecutorValid reports whether cfg names a usable API executor: the
// name, a URL and the key the server needs before it honours the session
// headers. The daemon picks this executor with no key only when told to
// (BRIDGE_EXECUTOR=api; unset with no key it refuses on its own), so an
// empty key here is a misdeclared sidecar,
// refused at start rather than one 401 per task.
func apiExecutorValid(cfg *Config) error {
	if strings.TrimSpace(cfg.APIKey) == "" {
		return fmt.Errorf("executor %q needs APIKey (the pod's API_SERVER_KEY): the API server refuses the session headers without it", ExecutorAPI)
	}
	u, err := url.ParseRequestURI(cfg.APIURL)
	if err != nil {
		return fmt.Errorf("executor %q: APIURL %q: %w", ExecutorAPI, cfg.APIURL, err)
	}
	// ParseRequestURI reads "localhost:8642/v1" as scheme "localhost", so
	// the scheme and host are what refuse a URL with no scheme.
	if (u.Scheme != apiURLSchemeHTTP && u.Scheme != apiURLSchemeHTTPS) || u.Host == "" {
		return fmt.Errorf("executor %q: APIURL %q: want an %s:// or %s:// URL with a host", ExecutorAPI, cfg.APIURL, apiURLSchemeHTTP, apiURLSchemeHTTPS)
	}
	return nil
}
