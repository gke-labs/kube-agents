package gateway

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// discordChunk leaves headroom under Discord's 2000-char message cap.
const discordChunk = 1900

// lineDoneMark ends a completed task's live message on a backend that
// answers on the line (LineAnswerer, doneTerminalLine): the glyph alone,
// where the terminal edit elsewhere reads "✅ completed".
const lineDoneMark = "✅"

// progressCap bounds the progress text embedded in rolling lines and status
// answers, so one artifact can't blow a chat edit past the backend cap.
const progressCap = 300

// The terminal log line carries the executor's reason token and never the
// detail after it. Executors write the terminal message as
// `reason: <token>[ - detail]` (docs/designs/eval-next-transport.md), and the
// detail is free text from the executor or the bus: the bridge puts the tails
// of the Hermes subprocess's stdout and stderr there, which can hold anything
// the model or a tool printed. The token follows the eval harness's rule
// (bench/kube_agents_bench/inject_transport.py, parse_reason): strip the
// prefix, read the first word. It is stricter than the harness: nothing is
// trimmed first, and any whitespace ends the word, not only a space, so a
// newline can never ride into the token. A token longer than
// reasonTokenCap, or with a byte outside [A-Za-z0-9._-], is logged as
// reasonTokenMalformed, which no executor token can equal because its
// parentheses are outside that set. No prefix logs an empty reason, the
// harness's "no token".
const (
	reasonPrefix         = "reason: "
	reasonTokenCap       = 64 // the longest executor token today is 34 bytes
	reasonTokenMalformed = "(malformed)"
	// reasonDetailSeparator is what the executors put between the token
	// and the detail.
	reasonDetailSeparator = " - "
	// reasonSessionMarker opens the session id an executor appends to a
	// reason's detail for the operator; the user's reading stops before it.
	reasonSessionMarker = "; session: "
)

// The notices a conversation reads when a task ends other than completed.
// The user-facing text carries the executor's detail in plain words and
// never the `reason:` prefix or the token (.agents/rules/chat_ux.md, "No
// plumbing in user text" and "A failure is one plain line"). A reason in the
// executors' shape is rendered as `<prefix> — <detail>`; one that is plain
// text already (a supervisor's note) is rendered as `<prefix>: <text>`, as
// it always was; an empty one is the bare line.
const (
	noticeFailed          = "❌ failed"
	noticeFailedBare      = "❌ the task failed"
	noticeCanceled        = "🛑 canceled"
	noticeRejected        = "🚫 the executor rejected the task"
	noticeDetailSeparator = " — "
	noticePlainSeparator  = ": "
)

// reasonSentences is the person's reading of each failure token the
// executors, the dispatcher and the gateway write whose detail is written
// for an operator (an HTTP status, a session id, a body or stderr tail, a
// Go error, a pod or profile name): one plain line per token, shown in the
// detail's place. "Ask again" is said only where the fault is transient;
// a fault that repeats is for the operator. A token in neither this map
// nor reasonDetailShown reads as the bare notice, so a token added later
// leaks nothing until someone writes its line.
var reasonSentences = map[string]string{
	// The agent did not get to run the request.
	"bridge-shutdown":                    "the agent was restarted while it worked on this; ask again",
	"bridge-queue-overflow":              "the agent had too many requests waiting; ask again in a moment",
	"bus-publish-failed":                 "the agent could not send its update over the message bus",
	"bus-subscribe-failed":               "the agent could not listen on the message bus",
	"spawn-failed":                       "the agent could not be started",
	"bridge-died-without-terminal-event": "the agent stopped without reporting a result; ask again",
	"worker-evicted":                     "the agent's worker was restarted before it finished; ask again",
	"internal-panic":                     "the agent hit an internal error and sent no answer; check what it already did before you ask again, and if it fails the same way, tell whoever manages this agent",
	"session-busy":                       "the agent was still busy with an earlier request when time ran out; ask again",
	"hermes-rate-limited":                "the agent's server or the model provider is rate-limiting requests; ask again in a few minutes",
	"hermes-api-unreachable":             "the agent's server did not answer; ask again",
	"hermes-api-refused":                 "the agent's server refused the request before it ran",
	"request-encode-failed":              "the request could not be prepared for the agent",
	"request-build-failed":               "the request could not be prepared for the agent",
	"harness-config-failed":              "the agent's worker could not be configured",
	"harness-settings-failed":            "the agent's worker could not be configured",
	"delegate-socket-failed":             "the agent's worker could not open its delegation channel",
	"no-worker":                          "no worker on this install can run this request",
	"tier-not-allowed":                   "this agent is not allowed to run requests of this kind",
	"tier-withdrawn":                     "this kind of request is being withdrawn from this agent; requests already running finish, but no new ones start",
	"tier-ended":                         "an administrator stopped this agent running this kind of request, which ended this one; ask again if you still need it",
	// A confirmed change runs only in a one-pod Job of its own (#4458); the
	// detail names the profile and tier, which are for an operator.
	"change-needs-job": "this change has to run in a job of its own, which this agent can't start for this kind of request, so nothing was changed",
	// The dispatcher's re-check of a profile task's child (#5686). The
	// gateway refuses the same at mint, so these reach the room only from a
	// child an older gateway sent, or one that broke a rule anyway.
	"parent-unchecked":     "this delegated request wasn't checked against the task that asked for it, so it didn't run; ask again",
	"parent-cycle":         "this agent is already working on the request that asked for this, so it didn't run",
	"outside-parent-scope": "this request reaches outside the cluster the task that asked for it covers, so it didn't run",
	"lease-expired":        "the worker that took this request stopped responding; ask again",
	// A profile task the dispatcher settled with no terminal on the bus
	// (#5301): its result could not be recorded, so whether the work ran is
	// unknown here. Nothing delivers this reason today (the refused publish is
	// the channel that would have): the requester sees no end until a stop,
	// and the dispatcher's ALERT dispatcher_terminal_unpublished log line is
	// the operator's signal (#6884).
	"terminal-unpublished": "this request's result could not be delivered, so check whether the work was done before you ask again",
	// A script-run task's worker (#5622): refused before the script ran,
	// the script failed, or it ran past its bound.
	"script-refused": "the worker refused to run this scheduled script, and its log says why",
	"script-failed":  "the scheduled script ended with an error",
	"script-timeout": "the scheduled script ran past its time limit and was stopped",
	// A script-run task naming a script its profile doesn't list (#5622).
	"script-not-allowed": "this agent isn't set up to run the script this schedule asked for, so it didn't run; whoever manages this agent can allow the script, or change the schedule",
	// A model turn sent to a profile that runs scripts alone (#5622).
	"scripts-only": "this agent runs scheduled scripts only, so it didn't take this request; ask another agent",
	// The agent ran and produced no answer.
	"hermes-exited-nonzero":         "the agent stopped with an error before it answered",
	"stream-ended-without-result":   "the agent stopped before it produced an answer",
	"deadline-exceeded":             "the task ran out of time before it finished; ask again with a smaller task",
	"hermes-api-failed":             "the agent's server reported an error during the turn",
	"hermes-api-unreadable":         "the agent's server sent an answer that could not be read",
	"hermes-api-read-failed":        "the agent's answer broke off before it arrived; ask again",
	"hermes-api-oversize":           "the agent's answer was too large to relay; ask for a shorter answer",
	"hermes-cli-oversize":           "the agent's output was too large to relay; ask for a shorter answer",
	"hermes-unstructured-reasoning": "the agent's reply was its thinking, not an answer; whatever it did this turn already happened, so check that before you ask again",
	"card-stop-unavailable":         "the agent could not reach its board to stop the cards",
	"card-stop-unsupported":         "this agent runs no cards, so there was nothing to stop",
	// The worker adapter passes the harness's own result subtype through as the token.
	"error_max_turns":        "the agent used up its turns before it answered; ask again with a smaller task",
	"error_during_execution": "the agent hit an error while it worked and produced no answer",
	// The Antigravity CLI's own two (#6709): a tool call it could not get
	// approval for was skipped, and its --print-timeout cut the turn short.
	"permission-denied": "the agent needed a tool it isn't allowed to use here, so it stopped without finishing",
	"print-timeout":     "the agent ran out of time before it answered; ask again with a smaller task",
	// A delegation the gateway could not carry through.
	"delegation-refused": "the agent could not hand this to another agent",
	"wake-not-started":   "the agent could not pick the delegated work back up",
	// The refusals both executors publish before a task runs.
	"no-text-parts": "the request carried no text",
}

// reasonDetailShown names the tokens whose detail is written for the
// person: the verifier's rule (capability.Reason), the dispatcher's
// admission wording, a delegation's own why, a write refusal's verb. That detail is shown, cut
// before any session id (reasonSessionMarker).
var reasonDetailShown = map[string]bool{
	"capability-refused":     true,
	"verifier-refused":       true,
	"parameters-invalid":     true,
	"queue-timeout":          true,
	"delegation-not-started": true,
	// A task stopped at its first write refusal (worker-adapter
	// writeRefusedReason): the refused verb, and that the change was not made.
	"write-refused": true,
}

// KV access rides withRetry with these shapes: enough to ride out a
// connection rebuild window without inventing a second resilience layer,
// and a short requeue pause where a whole batch has to come back.
const (
	kvRetryAttempts = 3
	kvRetryPause    = 200 * time.Millisecond
	requeueDelay    = 2 * time.Second
	// profileNamesHoldDelay is how long a five-token supervisor event the
	// relay refused while the profile names were not loaded waits before it
	// comes back: the names file is re-read every 30 seconds.
	profileNamesHoldDelay = 30 * time.Second
	// profileNamesHoldLimit is how many times the relay gives such an event
	// back before it stops waiting for the names: the relay durable has no
	// MaxDeliver, so with a cutoff set and no names file at all the event
	// would come back every profileNamesHoldDelay for good. Twenty is ten
	// minutes, many re-reads of a file that is rendered or not.
	profileNamesHoldLimit = 20
)

// relayMaxAckPending caps the events the relay holds unrendered on its
// durable. Each is held until its conversation's worker renders it, so a
// conversation whose door is slow holds its backlog, and at the cap the
// server stops delivering to every conversation. The server default (1000)
// is a few minutes of one busy conversation's progress events; this is
// headroom for one stalled room without lifting the bound.
const relayMaxAckPending = 8192

// relayStopDrainTimeout bounds how long a stopping gateway waits for the
// batches already rendering before it gives the rest back. The gateway pod
// gets the kubelet's default 30s grace period, and the give-back has to run
// inside it, or every held event waits out AckWait on the next gateway. A
// batch that overruns this is given back and may post twice.
const relayStopDrainTimeout = 15 * time.Second

// relayState is the in-memory render state for one task's rolling line. It
// is cache: a gateway restart loses it, and the terminal path falls back to
// a stream replay to recover the result — the stream is the record.
type relayState struct {
	// holdNoticeShown is the dispatcher's hold notice already shown for
	// the task (#4362), so a repeat (the dispatcher restarting, or holding
	// the task again later) isn't shown again.
	holdNoticeShown bool
	state           lib.TaskState
	progress        string
	result          []lib.Part
	// lastLine is the rolling line as last rendered, so a display mode that
	// drops the narration does not burn a backend edit per progress artifact
	// re-rendering an unchanged line.
	lastLine string
	// busyShown is set when the gateway's busy notice is on the line
	// (showBusy). The line then stays on it through the executor's own
	// submitted event, which would otherwise re-render it as "⏳ submitted"
	// and move it back; the first state past submitted replaces it. Cache
	// like the rest: a restart forgets it, and a submitted-state event after
	// the restart (a steer refusal on a still-queued task) re-renders the
	// line as submitted. Cosmetic, and the next state replaces it anyway.
	busyShown bool
	// notices wait for the task's terminal and post after its deliverable:
	// a delegation refusal posts there, in place of the turn's bare
	// "delegated to platform" (refusedHandOff).
	notices []string
	// refusedLine is the hand-off line of the request the held refusal
	// answers, as the worker writes it (lib.DelegateRequest.HandOffLine): the
	// turn's result is held back only when it is exactly this.
	refusedLine string
	// lagSeen is when this gateway first saw the task final on the stream
	// with its delegate request unrelayed, for a terminal the replay could
	// not time (relayLagStart). Zero otherwise.
	lagSeen time.Time
	// sawDelegate is set once this gateway has run the task's delegate
	// request (applyArtifact, or relayTerminal from the fold). A terminal
	// with it unset reads the fold for a request this process never saw
	// (relayTerminal).
	sawDelegate bool
	// handoff is set once the task published lib.ArtifactHandoff: it handed
	// work to kanban cards that report into the conversation themselves
	// (#3258).
	handoff bool
	// cardsReported is set once the task published lib.ArtifactHandoff with
	// lib.HandoffCardsReported: a delegated child whose answer is its
	// settled cards' reports alone, which the kanban notifier posts into the
	// conversation too, so the relay does not post that answer (#10338).
	cardsReported bool
	// local is set when this gateway started the task (startTaskWith), so
	// every event of it reached this process's relay: an event acked and
	// lost before its batch takes a crash, and a restart starts the task's
	// relay state afresh without it.
	local bool
	// steersSent counts the follow-ups steerTask published to a fixed-route
	// task, under g.mu, for the relay to weigh against the executor's steer
	// notices at the terminal.
	steersSent int
	// The executor's word on those follow-ups: answered, the envelope
	// ids it sent a steer notice for; queued, those it queued and has not
	// refused since; ended, those it refused task-ended. turnsStarted counts the turn answers posted. The
	// executor publishes one just before the next queued follow-up's turn
	// starts, so it counts that turn as started even if a cancel, deadline
	// or shutdown stops it in between. Such a follow-up is then refused
	// task-ended, so it moves from queued to ended and is still counted. A
	// bridge that crashes refuses nothing, so a follow-up whose turn had
	// started when it died counts as run, though its answer never came; the
	// ones still waiting behind it count as not run. At the terminal
	// (postSteerShortfall), steersSent - answered never reached a live run,
	// and ended plus queued - turnsStarted never ran. Cache like the rest: a
	// gateway restart forgets them and the follow-ups sent, so that terminal
	// posts no never-answered line and counts only the notices after it.
	answered     map[string]bool
	queued       map[string]bool
	ended        map[string]bool
	turnsStarted int
	// turn is the turn answer being assembled; turnPending, that it has
	// parts not yet posted.
	turn        []lib.Part
	turnPending bool
	// turnAnswers are the turn answers flushTurn posted, in order, for a
	// child's wake: the first answers the delegated request, not the result.
	turnAnswers []string
	// resultChunks and turnChunks are the result and the assembling turn
	// answer as the artifact-updates that carried them, for the chat
	// message only their last chunk may carry (relay_chat.go).
	resultChunks []lib.ArtifactUpdate
	turnChunks   []lib.ArtifactUpdate
	// lineChat is the chat message the newest progress artifact carried,
	// the live message's whole state, nil when it carried none; lineLaidOut
	// is set while the live message shows a layout (renderLine).
	lineChat    *chatmsg.Message
	lineLaidOut bool
	// lineTextOnly is set once the adapter answered a laid-out line with
	// ErrTextOnly: its edits are text from then on, and a change to the
	// progress chat message alone costs no backend edit.
	lineTextOnly bool
	// lineRefused is the lineKey of the layout the backend last refused for
	// this line (an API refusal, or one too large for it), so the same
	// layout is not re-sent on every later artifact.
	lineRefused string
}

// relayFor is the task's render state, created on first use.
func (g *Gateway) relayFor(taskID string) *relayState {
	g.mu.Lock()
	defer g.mu.Unlock()
	rs, ok := g.relays[taskID]
	if !ok {
		rs = &relayState{}
		g.relays[taskID] = rs
	}
	return rs
}

// relayItem is one queued event with the subject it arrived on. The relay's
// durable spans a task's `…events` and `…supervisor` subjects, and the
// subject is the only thing that says whose word a terminal is: the
// executor's off the first, the supervisor's -- this gateway's, about an
// executor that died or never ran -- off the second. The envelope does not
// carry it, so it rides beside the envelope to the terminal.
//
// d is the event's delivery on the relay durable, settled once the event has
// been rendered or deliberately dropped, so an event this gateway queued but
// never rendered goes back to the stream for the next one. nil for an item
// that didn't come off the durable.
type relayItem struct {
	env     *lib.Envelope
	subject string
	d       lib.DeferredDelivery
}

// settle acks the item's delivery: it was rendered, or it is not one this
// gateway will ever render. A failed ack is tried again every requeueDelay
// until it lands or the gateway stops. The delivery stays held meanwhile, so
// it isn't redelivered while its heartbeat renews it; released, it would come
// back after AckWait every time, and render again if the record write failed
// too. A connection gone longer than AckWait fails the heartbeat with the ack,
// and then the server redelivers it all the same. A stop gives it back with
// the rest, and the sequence guard (SessionRecord.relayed) keeps a rendered
// one from posting twice when its record write landed.
func (g *Gateway) settle(item relayItem) {
	if item.d == nil {
		return
	}
	if err := item.d.Ack(); err != nil {
		if g.runCtx.Err() != nil {
			g.log.Warn("relay: ack failed; left for the stop's give-back", lib.LogKeyTask, item.env.TaskID, "err", err)
			return
		}
		g.log.Warn("relay: ack failed; trying again", lib.LogKeyTask, item.env.TaskID, "err", err)
		go g.retryAck(item)
	}
}

// retryAck tries a failed ack again every requeueDelay until it lands or the
// gateway stops.
func (g *Gateway) retryAck(item relayItem) {
	for {
		select {
		case <-g.runCtx.Done():
			return
		case <-time.After(requeueDelay):
		}
		if err := item.d.Ack(); err == nil {
			return
		}
	}
}

// giveBackLater returns the item's delivery to the stream after
// requeueDelay, for a try that may succeed then; an item that didn't come
// off the durable is requeued in memory instead.
func (g *Gateway) giveBackLater(item relayItem) {
	g.giveBackAfter(item, requeueDelay)
}

// giveBackAfter is giveBackLater after delay.
func (g *Gateway) giveBackAfter(item relayItem, delay time.Duration) {
	if item.d == nil {
		sessionKey := g.sessionForTask(g.runCtx, item.env.TaskID)
		go func() {
			select {
			case <-g.runCtx.Done():
			case <-time.After(delay):
				if sessionKey != "" {
					g.events.enqueue(sessionKey, item)
				}
			}
		}()
		return
	}
	if g.runCtx.Err() != nil {
		// Stopping: the subscription's stop gives it back in stream order.
		return
	}
	if err := item.d.Nak(delay); err != nil {
		g.log.Warn("relay: give-back failed", lib.LogKeyTask, item.env.TaskID, "err", err)
	}
}

// firstDeliveryLevel is Error for an item's first delivery and Debug for a
// redelivery: a KV outage gives every held event back every requeueDelay,
// and one Error line per event says so without one per retry.
func firstDeliveryLevel(item relayItem) slog.Level {
	if item.d == nil || item.d.NumDelivered() <= 1 {
		return slog.LevelError
	}
	return slog.LevelDebug
}

// namesHolds counts, per message, the times the relay held a five-token
// supervisor event because the profile names were not loaded
// (profileNamesHoldLimit). The delivery's own count (NumDelivered) is not
// that: it also counts a give-back after a failed KV write, a stop's or a
// rollout's give-back, and an AckWait that lapsed, none of which is a wait
// for the names, and each of which would eat into the hold budget. The
// count is kept here instead, keyed by the message's stream sequence, and
// bumped only on a names hold. It is bounded at namesHoldsMax entries,
// the oldest forgotten first; an event held at once is one the durable has
// not acked, so relayMaxAckPending of them is every one that can be held.
// A gateway restart forgets the counts, and a held event's budget starts
// again, which only waits longer for names that may load.
type namesHolds struct {
	mu    sync.Mutex
	count map[any]int
	order []any
}

// namesHoldsMax bounds namesHolds.
const namesHoldsMax = relayMaxAckPending

// namesHoldKey is the item's key in namesHolds: its stream sequence, or for
// an item that didn't come off the durable, its envelope (the in-memory
// requeue hands the same one back). A delivery with no sequence (no
// metadata from the server) has no stable key and reads as nil.
func (item relayItem) namesHoldKey() any {
	if item.d == nil {
		return item.env
	}
	if seq := item.d.Sequence(); seq != 0 {
		return seq
	}
	return nil
}

// held is how many times the item has been held for the names so far.
func (h *namesHolds) held(item relayItem) int {
	key := item.namesHoldKey()
	if key == nil {
		// No key to count under: fall back to the delivery count, which
		// at worst stops holding early.
		if item.d.NumDelivered() <= 1 {
			return 0
		}
		// Only ever compared with profileNamesHoldLimit, so clamp to it.
		n := min(item.d.NumDelivered()-1, uint64(profileNamesHoldLimit))
		return int(n) // #nosec G115 -- clamped to profileNamesHoldLimit just above
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.count[key]
}

// hold counts one more names hold for the item.
func (h *namesHolds) hold(item relayItem) {
	key := item.namesHoldKey()
	if key == nil {
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.count == nil {
		h.count = map[any]int{}
	}
	if _, ok := h.count[key]; !ok {
		for len(h.order) >= namesHoldsMax {
			delete(h.count, h.order[0])
			h.order = h.order[1:]
		}
		h.order = append(h.order, key)
	}
	h.count[key]++
}

// forget drops the item's count, once it is settled or rendered.
func (h *namesHolds) forget(item relayItem) {
	key := item.namesHoldKey()
	if key == nil {
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if _, ok := h.count[key]; !ok {
		return
	}
	delete(h.count, key)
	for i, k := range h.order {
		if k == key {
			h.order = append(h.order[:i], h.order[i+1:]...)
			break
		}
	}
}

// storedAt is when the stream stored the item's message, zero when it has no
// delivery or the server sent no metadata.
func (item relayItem) storedAt() time.Time {
	if item.d == nil {
		return time.Time{}
	}
	return item.d.Received()
}

// sequence is the item's stream sequence, 0 when it has none.
func (item relayItem) sequence() uint64 {
	if item.d == nil {
		return 0
	}
	return item.d.Sequence()
}

// terminalSourceOf attributes a terminal by the subject it arrived on, the
// rule the heal (healActiveTask) and the read route (probeConversation)
// apply to the fold's terminal subject, so one supervisor terminal is the
// supervisor's on every path it can reach the adapter by. The envelope has
// already been held to its subject at delivery (CheckSubjectAgreement), so
// the class token is the whole decision.
func terminalSourceOf(subject string) TerminalSource {
	if _, _, class, ok := lib.ParseTaskSubject(subject); ok && class == lib.TaskClassSupervisor {
		return TerminalFromSupervisor
	}
	return TerminalFromExecutor
}

// relayDelivery routes one event off the relay durable to its conversation's
// queue; its delivery stays held until the item is settled. Runs on the
// durable consumer's dispatch goroutine, so it must not block: the actual
// rendering — session lock, KV, chat REST calls — happens on the per-session
// worker, where one slow conversation stalls only itself.
func (g *Gateway) relayDelivery(ctx context.Context, d lib.DeferredDelivery) {
	g.relayItemIn(ctx, relayItem{env: d.Envelope(), subject: d.Subject(), d: d})
}

func (g *Gateway) relayItemIn(ctx context.Context, item relayItem) {
	env := item.env
	if env.Kind != lib.KindStatusUpdate && env.Kind != lib.KindArtifactUpdate {
		g.settle(item)
		return
	}
	if ctx.Err() != nil && item.d != nil {
		// Stopping: leave the delivery unsettled, so the subscription's stop
		// gives it back in stream order with the rest.
		return
	}
	sessionKey, err := g.lookupTaskSession(ctx, env.TaskID)
	if err != nil && ctx.Err() != nil && item.d != nil {
		// The lookup failed because the stop began during it.
		return
	}
	if err != nil {
		// A failed lookup isn't "not ours": give it back for a later try
		// rather than ack away an event this gateway may own.
		g.log.Log(ctx, firstDeliveryLevel(item), "task index lookup failed", lib.LogKeyTask, env.TaskID, "err", err)
		g.giveBackLater(item)
		return
	}
	if sessionKey == "" {
		// Not a task this gateway submitted (another requester's traffic on
		// the shared events wildcard, or a post-terminal straggler whose
		// index was already retired); not ours to render.
		g.settle(item)
		return
	}
	g.events.enqueue(sessionKey, item)
}

// eventFromTasksAddressee reports whether an event arrived on a subject of
// the addressee the gateway published its task to (taskAddressee): the
// delivery-time check holds the envelope to its subject's task id, and only
// this ties the subject to the task's executor.
func eventFromTasksAddressee(rec *SessionRecord, item relayItem) bool {
	addressee, taskID, _, ok := lib.ParseTaskSubject(item.subject)
	return ok && taskID == item.env.TaskID && addressee == taskAddressee(rec, item.env.TaskID)
}

// taskAddressee is the addressee a task was published to: the card stop's own
// for the conversation's card-stop control, which isn't on the task history
// and keeps its addressee when the conversation moves on, and otherwise
// rec.AddresseeFor.
func taskAddressee(rec *SessionRecord, taskID string) string {
	if rec.CardStop != nil && rec.CardStop.TaskID == taskID {
		return rec.CardStop.Addressee
	}
	return rec.AddresseeFor(taskID)
}

// relayBatch renders a session's queued events in order. Rolling-line edits
// are coalesced: only the last event of the batch renders the line, so a
// backlog of progress artifacts becomes one edit instead of a rate-limited
// stampede. Posts (results, failures, input asks) always render.
func (g *Gateway) relayBatch(sessionKey string, batch []relayItem) {
	l := g.lockSession(sessionKey)
	l.Lock()
	defer l.Unlock()
	// A wake that took a cap slot ends it here, as a turn does (#6033).
	defer g.releaseCapHold(sessionKey)

	// A stopping gateway renders nothing new: its run context is done, so
	// every read would fail, and the batch's deliveries are left for the
	// stop's in-order give-back.
	if g.runCtx.Err() != nil || !g.relayInFlight.enter() {
		g.dropStoppedBatch(sessionKey, batch)
		return
	}
	defer g.relayInFlight.leave()
	// Past that check the batch renders to the end, and Run waits for it
	// before it gives the relay's deliveries back: a stop cancelling the
	// render midway would leave posts out and the record unwritten, and the
	// next gateway would post them again.
	ctx, cancel := context.WithTimeout(context.WithoutCancel(g.runCtx), turnTimeout)
	defer cancel()

	var rec *SessionRecord
	err := withRetry(ctx, kvRetryAttempts, func() error {
		var e error
		rec, e = g.reg.Get(ctx, sessionKey)
		return e
	})
	if err != nil {
		// The gateway may have begun stopping during the read: leave the
		// batch to the stop's in-order give-back.
		if g.runCtx.Err() != nil {
			g.dropStoppedBatch(sessionKey, batch)
			return
		}
		// A transient KV failure on a terminal event must not lose the
		// result: each event goes back to the stream for a later try.
		// Redelivered, the batch renders in stream order again. A delayed
		// nak keeps the event in the durable's pending count until it is
		// redelivered, so an outage long enough to fill relayMaxAckPending
		// still stalls new events; it no longer loses any.
		g.log.Log(ctx, firstDeliveryLevel(batch[0]), "relay: session record unavailable; giving the batch back", "session", sessionKey, "err", err)
		for _, item := range batch {
			g.giveBackLater(item)
		}
		return
	}
	if rec == nil {
		// The session record was deleted/retired past SessionTTL; the conversation
		// no longer exists. Drop the batch and retire the task routing state so
		// subsequent stragglers are discarded immediately rather than looping.
		g.log.Warn("relay: session record retired; dropping batch", "session", sessionKey)
		for _, item := range batch {
			taskID := item.env.TaskID
			g.mu.Lock()
			delete(g.relays, taskID)
			delete(g.taskSessions, taskID)
			g.mu.Unlock()
			if err := g.reg.DropTask(ctx, taskID); err != nil {
				g.log.Warn("relay: task index cleanup failed", lib.LogKeyTask, taskID, "err", err)
			}
			g.settle(item)
		}
		return
	}

	// An event a gateway already rendered comes again only if its ack never
	// landed: the gateway died or stopped between its record write and its
	// ack, or a connection outage outlasted AckWait while the ack was being
	// retried. Its sequence is on the record then, and it is acked without
	// rendering twice.
	// In stream order: a stop's give-back keeps that order only for a relay
	// already bound when it falls due, so a relay that binds later can get
	// the oldest given-back event behind later ones, and redelivery can
	// interleave with new events. The stream sequence is the order they were
	// written in, and sorting by it restores that order only among the
	// events in one batch. Items without one (not off the durable) keep the
	// order they were queued in.
	if !slices.ContainsFunc(batch, func(it relayItem) bool { return it.sequence() == 0 }) {
		slices.SortStableFunc(batch, func(a, b relayItem) int { return cmp.Compare(a.sequence(), b.sequence()) })
	}
	fresh := batch[:0:0]
	var dupes []relayItem
	inBatch := map[uint64]bool{}
	for _, item := range batch {
		seq := item.sequence()
		if rec.relayed(item.env.TaskID, seq) {
			g.settle(item)
			continue
		}
		if !eventFromTasksAddressee(rec, item) {
			// Another addressee's subject, carrying this task's id: an
			// executor writes only on its own subjects, so the event isn't
			// the task's. Dropped, never rendered and never a wake.
			addressee, _, _, _ := lib.ParseTaskSubject(item.subject)
			g.log.Warn("relay: event dropped; it came on another addressee's subject",
				"session", sessionKey, lib.LogKeyTask, item.env.TaskID, correlationAttr(rec.correlationFor(item.env.TaskID)), "subjectAddressee", addressee, "taskAddressee", taskAddressee(rec, item.env.TaskID))
			g.settle(item)
			continue
		}
		if !g.client.AcceptSupervisorEventUncounted(item.subject, item.storedAt()) {
			// A five-token supervisor message on a profile's addressee,
			// stored after the install's cutoff or at a time the server's
			// metadata didn't give (#5301): the dispatcher writes a profile
			// task's terminal on the six-token form by then, so this one
			// is not the task's. Profile-ness is the operator's profile
			// names, never this record. Never rendered and never a wake;
			// the client counts it.
			//
			// Settled only once the names are loaded. Before then every
			// addressee reads as a profile (lib.ProfileNames.Has), so the
			// refusal may be a session task's terminal the names would
			// take; an ack would lose it for good. It is given back to
			// the stream instead, and read again once the names are in.
			//
			// Held at most profileNamesHoldLimit times: past that the names
			// are not coming (no names file is configured, or it is never
			// rendered), and the event is settled with an Error, as a refusal.
			// The drop is counted once, when the event is settled, not on
			// each hold.
			//
			// A known ordering effect: a held event the names then take
			// renders when it comes back, up to profileNamesHoldDelay later,
			// so it can render after events of the same task the relay
			// delivered meanwhile. Only a session task's five-token
			// terminal is held this way, and only while the names are
			// unloaded; the sequence guard still keeps it from rendering
			// twice.
			if !g.client.ProfileNamesLoaded() {
				if holds := g.namesHolds.held(item); holds < profileNamesHoldLimit {
					g.log.Log(g.runCtx, firstDeliveryLevel(item), "relay: five-token supervisor event held; the profile names are not loaded, so every task reads as a profile's",
						"session", sessionKey, lib.LogKeyTask, item.env.TaskID, correlationAttr(rec.correlationFor(item.env.TaskID)), "subject", item.subject,
						"storedAt", item.storedAt(), "cutoff", g.client.ProfileSupervisorCutoff(), "holds", holds)
					g.namesHolds.hold(item)
					g.giveBackAfter(item, profileNamesHoldDelay)
					continue
				}
				g.namesHolds.forget(item)
				g.client.CountProfileSupervisorDrop()
				g.log.Error("relay: five-token supervisor event dropped; the profile names never loaded while it was held",
					"session", sessionKey, lib.LogKeyTask, item.env.TaskID, correlationAttr(rec.correlationFor(item.env.TaskID)), "subject", item.subject,
					"storedAt", item.storedAt(), "cutoff", g.client.ProfileSupervisorCutoff(), "holds", profileNamesHoldLimit)
				g.settle(item)
				continue
			}
			g.namesHolds.forget(item)
			g.client.CountProfileSupervisorDrop()
			g.log.Warn("relay: five-token supervisor event on a profile task, stored after the cutoff, dropped",
				"session", sessionKey, lib.LogKeyTask, item.env.TaskID, correlationAttr(rec.correlationFor(item.env.TaskID)), "subject", item.subject,
				"storedAt", item.storedAt(), "cutoff", g.client.ProfileSupervisorCutoff())
			g.settle(item)
			continue
		}
		if lib.IsFiveTokenSupervisorSubject(item.subject) {
			// Taken: whatever holds it had waiting for the names are done.
			g.namesHolds.forget(item)
		}
		// A redelivery can share a batch with its original (a hold that
		// outlived AckWait). It renders once, and is settled with its
		// original after the record write: acked now, it would take the
		// original's pending entry with it, and an abandoned batch or a
		// crash before the render would lose the event.
		if seq != 0 && inBatch[seq] {
			dupes = append(dupes, item)
			continue
		}
		if seq != 0 {
			inBatch[seq] = true
		}
		fresh = append(fresh, item)
	}
	// Terminals handed back for another try (relayTerminal's redeliver):
	// not marked relayed, and given back rather than acked once the record
	// is written.
	var retry []relayItem
	rendered := fresh[:0:0]
	for i, item := range fresh {
		if g.relayInFlight.abandoned() {
			// The stop's wait ran out on this batch: its deliveries have been
			// given back and the adapters closed, so nothing past here would
			// post. Writing the record or acking would mark unsent events
			// rendered; leaving both, the next gateway renders the batch
			// again, which may repeat what this one already posted.
			g.log.Warn("relay: stop drain timed out; batch left for the next gateway", "session", sessionKey, "rendered", i, "events", len(fresh))
			return
		}
		if g.applyEvent(ctx, rec, item, i == len(fresh)-1) {
			retry = append(retry, item)
			continue
		}
		rec.markRelayed(item.env.TaskID, item.sequence())
		rendered = append(rendered, item)
	}
	if g.relayInFlight.abandoned() {
		g.log.Warn("relay: stop drain timed out; batch left for the next gateway", "session", sessionKey, "rendered", len(fresh), "events", len(fresh))
		return
	}

	if err := withRetry(ctx, kvRetryAttempts, func() error { return g.reg.Put(ctx, rec) }); err != nil {
		if errors.Is(err, ErrFenced) {
			// A newer gateway term owns the record: this gateway has been
			// deposed. Acked, the events would reach neither gateway's
			// record; given back, the new leader renders them, which can
			// repeat what this one posted (the design's overlap residue).
			g.log.Warn("relay: record write fenced by a newer term; batch given back", "session", rec.Key, "err", err)
			for _, item := range fresh {
				g.giveBackLater(item)
			}
			for _, item := range dupes {
				g.giveBackLater(item)
			}
			return
		}
		if errors.Is(err, ErrRecordChanged) {
			// The record changed after this batch read it (#8831): another
			// writer, or a copy older than this process's last write. The
			// newer record stands; this batch's changes to it are not
			// stored. The batch can't render again on the newer record: its
			// posts are out, and a terminal has retired its task's route.
			g.log.Error("relay: record changed since the batch read it; the newer record kept, this batch's changes to it not stored", "session", rec.Key, "err", err)
		} else {
			g.log.Error("relay: session record write failed", "session", rec.Key, "err", err)
		}
	}
	// Rendered, so acked whatever the write did: the posts are out, and a
	// redelivery would make them again.
	for _, item := range rendered {
		g.settle(item)
	}
	for _, item := range dupes {
		if slices.ContainsFunc(retry, func(r relayItem) bool { return r.sequence() == item.sequence() }) {
			// Its original goes back for another try: acked, this copy
			// would take the message's pending entry with it.
			g.giveBackAfter(item, g.scheduledRetry)
			continue
		}
		g.settle(item)
	}
	for _, item := range retry {
		g.giveBackAfter(item, g.scheduledRetry)
	}
}

// applyEvent folds one event into the render state. render gates only the
// rolling-line edit; posts always happen. It reports true for a terminal the
// relay should hand back for another try (relayTerminal).
func (g *Gateway) applyEvent(ctx context.Context, rec *SessionRecord, item relayItem, render bool) (redeliver bool) {
	env := item.env
	if g.sessionForTask(ctx, env.TaskID) != rec.Key {
		return false
	}
	rs := g.relayFor(env.TaskID)
	// The card-stop control is not a turn and renders as none (cardstop.go).
	if rec.CardStop != nil && rec.CardStop.TaskID == env.TaskID {
		g.applyCardStopEvent(ctx, rec, rs, item)
		return false
	}
	if slices.Contains(rec.RetiredCardStops, env.TaskID) {
		// The record keeps a retired control's id alone, so no correlation id.
		g.retireTaskRoute(ctx, env.TaskID, "")
		return false
	}
	// A task the gateway canceled writes nothing more to the room.
	if ref, ok := rec.TaskRefFor(env.TaskID); ok && ref.Canceled {
		g.applyCanceledEvent(ctx, rec, rs, item)
		return false
	}

	switch env.Kind {
	case lib.KindStatusUpdate:
		var s lib.StatusUpdate
		if err := json.Unmarshal(env.Payload, &s); err != nil {
			g.log.Error("relay: malformed status-update", lib.LogKeyTask, env.TaskID, correlationAttr(rec.correlationFor(env.TaskID)), "err", err)
			return false
		}
		// Only a delivery off the durable can go back with a count the
		// server keeps; an item requeued in memory has none, so its try is
		// final, as the heal's is.
		var try terminalTry
		if item.d != nil {
			try = terminalTry{redeliverable: true, delivery: item.d.NumDelivered()}
		}
		return g.applyStatus(ctx, rec, rs, env.TaskID, s, terminalSourceOf(item.subject), render, try)
	case lib.KindArtifactUpdate:
		var a lib.ArtifactUpdate
		if err := json.Unmarshal(env.Payload, &a); err != nil {
			g.log.Error("relay: malformed artifact-update", lib.LogKeyTask, env.TaskID, correlationAttr(rec.correlationFor(env.TaskID)), "err", err)
			return false
		}
		g.applyArtifact(ctx, rec, rs, item.subject, env.TaskID, a, render)
	}
	return false
}

// What a canceled task's dropped write was, as the drop's log line names it
// (dropCanceledWrite).
const (
	droppedStatusNote   = "status note"
	droppedQuestion     = "question"
	droppedSteerNotice  = "steer notice"
	droppedRollingLine  = "rolling line"
	droppedProgress     = "progress"
	droppedTurnAnswer   = "turn answer"
	droppedNotice       = "notice"
	droppedResult       = "result"
	droppedTerminal     = "terminal notice"
	droppedSteerSummary = "steer shortfall"
	droppedGatewayNote  = "deferred notice"
)

// applyCanceledEvent is applyEvent for a task the gateway canceled (a stop,
// a withdrawn batch, a fan-out child that asked): nothing it writes reaches
// the room, so the stop's own notice is the only output
// (spec-chatops-gateway.md, "Stop"). A status note, a question, a steer
// notice, a progress line, a turn's answer and a notice are each dropped and
// logged (dropCanceledWrite); its terminal still ends it (relayTerminal,
// which closes its line and posts nothing, except one "🛑 canceled" for a
// task with no line to close: Lineless); and what the
// gateway keeps as state rather than renders (the result, a handoff, a
// delegate request, which the stopped-turn guard ignores) is applied as
// for any task.
func (g *Gateway) applyCanceledEvent(ctx context.Context, rec *SessionRecord, rs *relayState, item relayItem) {
	env := item.env
	switch env.Kind {
	case lib.KindStatusUpdate:
		var s lib.StatusUpdate
		if err := json.Unmarshal(env.Payload, &s); err != nil {
			g.log.Error("relay: malformed status-update", lib.LogKeyTask, env.TaskID, correlationAttr(rec.correlationFor(env.TaskID)), "err", err)
			return
		}
		rs.state = s.Status.State
		if s.Final {
			// A canceled task's terminal gets its one try: there is
			// nothing of its end to deliver again.
			g.relayTerminal(ctx, rec, rs, env.TaskID, s, terminalSourceOf(item.subject), terminalTry{})
			return
		}
		what := droppedRollingLine
		switch {
		case s.Status.State == lib.StateInputRequired:
			what = droppedQuestion
		case s.Status.Message == nil:
		case isSteerNotice(s.Status.Message.Parts):
			what = droppedSteerNotice
		case joinTextParts(s.Status.Message.Parts) != "":
			what = droppedStatusNote
		}
		g.dropCanceledWrite(rec, env.TaskID, what)
	case lib.KindArtifactUpdate:
		var a lib.ArtifactUpdate
		if err := json.Unmarshal(env.Payload, &a); err != nil {
			g.log.Error("relay: malformed artifact-update", lib.LogKeyTask, env.TaskID, correlationAttr(rec.correlationFor(env.TaskID)), "err", err)
			return
		}
		switch a.Artifact.Name {
		case lib.ArtifactProgress:
			g.dropCanceledWrite(rec, env.TaskID, droppedProgress)
		case lib.ArtifactTurn:
			g.dropCanceledWrite(rec, env.TaskID, droppedTurnAnswer)
		case lib.ArtifactNotice:
			g.dropCanceledWrite(rec, env.TaskID, droppedNotice)
		default:
			g.applyArtifact(ctx, rec, rs, item.subject, env.TaskID, a, false)
		}
	}
}

// dropCanceledNotices is the end of a canceled task for the lines that
// would follow its deliverable: the gateway's deferred notices for it and
// the steer shortfall, each dropped and logged rather than posted.
func (g *Gateway) dropCanceledNotices(rec *SessionRecord, rs *relayState, taskID string) {
	g.mu.Lock()
	notices := len(rs.notices)
	rs.notices = nil
	// The same test postSteerShortfall posts on: a missed steer counts only
	// for an addressee seen to speak steer notices.
	speaks := g.steerNoticesFrom[rec.AddresseeFor(taskID)]
	shortfall := (speaks && rs.steersSent > len(rs.answered)) || len(rs.ended)+max(0, len(rs.queued)-rs.turnsStarted) > 0
	g.mu.Unlock()
	if notices > 0 {
		g.logCanceledDrop(rec, taskID, droppedGatewayNote)
	}
	if shortfall {
		g.logCanceledDrop(rec, taskID, droppedSteerSummary)
	}
}

// logCanceledDrop is the log line for a canceled task's dropped write. At
// its terminal it is the whole of the drop: the terminal's own edit closes
// the line.
func (g *Gateway) logCanceledDrop(rec *SessionRecord, taskID, what string) {
	g.log.Info("relay: dropped a canceled task's write", lib.LogKeyTask, taskID, correlationAttr(rec.correlationFor(taskID)), "conversation", rec.Key, "what", what)
}

// isSteerNotice reports a status message that is a steer notice.
func isSteerNotice(parts []lib.Part) bool {
	_, ok := lib.SteerNoticeOf(parts)
	return ok
}

// dropCanceledWrite logs a canceled task's write the room won't get. The
// first drop for the task holding the conversation closes its line, so a
// typed stop's line doesn't keep its Stop control while the task runs on:
// edited to "cancel sent" with the control gone, and left so
// (ActiveTask.LineClosed) until the terminal's edit.
func (g *Gateway) dropCanceledWrite(rec *SessionRecord, taskID, what string) {
	g.logCanceledDrop(rec, taskID, what)
	if a := rec.ActiveTask; a != nil && a.TaskID == taskID && a.StatusMsgID != "" && !a.LineClosed {
		if g.editLine(rec.Key, a.StatusMsgID, withLineNote(cancelSentNotice, a.LineNote), "") {
			a.LineClosed = true
		}
	}
}

func (g *Gateway) applyStatus(ctx context.Context, rec *SessionRecord, rs *relayState, taskID string, s lib.StatusUpdate, source TerminalSource, render bool, try terminalTry) (redeliver bool) {
	// A non-final status on the supervisor subject is the dispatcher's hold
	// notice, the only one the subject's agreement lets through
	// (lib.IsDispatcherHoldNotice, #4362). It says the task is queued, so it
	// moves neither the task's state nor its line.
	if !s.Final && source == TerminalFromSupervisor {
		g.applyHoldNotice(rec, rs, taskID, s)
		return false
	}
	rs.state = s.Status.State
	switch {
	case s.Final:
		return g.relayTerminal(ctx, rec, rs, taskID, s, source, try)
	case s.Status.State == lib.StateInputRequired:
		ask := ""
		var question chatmsg.Reading
		if s.Status.Message != nil {
			ask = joinTextParts(s.Status.Message.Parts)
			question = g.readChat(rec, taskID, chatmsg.Question, s.Status.Message.Parts)
		}
		if ask == "" {
			ask = "the task needs input to continue"
		}
		// A child of a batch of two or more ends on its question, which
		// goes back to the session with the batch's results, rather than
		// pausing the conversation (batchChildAsks). Anything else asks the
		// room.
		if ref, ok := rec.TaskRefFor(taskID); ok && rec.fanOutChild(ref) {
			g.batchChildAsks(ctx, rec, ref, ask)
			return
		}
		g.postMessage(rec.Key, OutMessage{Text: "❓ " + ask, Chat: layoutOf(question)})
		g.markFrom(rec, taskID, question)
		g.updateRollingLine(rec, taskID, rs)
	default:
		// A steer notice is the executor's word on one follow-up and is
		// rendered by what it says (applySteerNotice), not as its text part.
		// Any other non-final status message is worth the room seeing.
		if s.Status.Message != nil {
			if n, ok := lib.SteerNoticeOf(s.Status.Message.Parts); ok {
				g.applySteerNotice(rec, rs, taskID, n)
			} else if w, ok := lib.ChildWaitOf(s.Status.Message.Parts); ok && w.Closed {
				// The task stopped waiting on that round: a child of it that
				// ends later is one it drops, so its answer posts to the room
				// (profileParentWaitsOn). The status has no text to post.
				rec.markWaitClosed(taskID, roundOf(w.Round))
				g.log.Info("profile task closed its wait on its delegated tasks", lib.LogKeyTask, taskID, correlationAttr(rec.correlationFor(taskID)), "round", roundOf(w.Round))
			} else if ok {
				// A task waiting open on its delegated tasks is not posted
				// (#7904): the wait shows on the status line of the task it
				// waits on, the child's, which holds the conversation and reads
				// "(delegated to <profile>)" while it runs. A post saying
				// "waiting" would read as stale once the answer lands. Nothing
				// is put on the waiting task's own line either: it is not drawn
				// while the child holds the conversation, and it would come
				// back stale after the hand-over.
			} else if note := joinTextParts(s.Status.Message.Parts); note != "" {
				g.post(rec.Key, "ℹ️ "+note)
			}
		}
		if render {
			g.updateRollingLine(rec, taskID, rs)
		}
	}
	return false
}

// applyHoldNotice puts the dispatcher's hold notice, in its own words, on
// the task's status line, as showBusy puts the gateway's busy notice there:
// an edit of the line while it is still submitted, which
// relayState.busyShown then keeps the relay's own submitted render from
// replacing, and a post only for a turn with no line to edit. The task's
// start replaces it as it replaces the placeholder. It is shown once per
// task for this gateway process: a dispatcher that restarts mid-hold, or
// holds the task again later, may send it again, and the room has already
// been told. The mark is in memory,
// so a repeat after a gateway restart is shown once more. One that trails
// the task's start is stale and isn't shown. A door conversation doesn't get
// it, for the reasons busyNoticeBackend gives: its caller reads a line edit
// as the task working and every post as output. Nor does a child of a batch,
// or a task that isn't the turn's own, whose line the room isn't watching.
func (g *Gateway) applyHoldNotice(rec *SessionRecord, rs *relayState, taskID string, s lib.StatusUpdate) {
	if rs.holdNoticeShown || !lineStillSubmitted(rs) || isDoorSession(rec.Key) || s.Status.Message == nil {
		return
	}
	if ref, ok := rec.TaskRefFor(taskID); ok && rec.fanOutChild(ref) {
		return
	}
	active := rec.ActiveTask
	if active == nil || active.TaskID != taskID || active.LineClosed {
		return
	}
	note := joinTextParts(s.Status.Message.Parts)
	if note == "" {
		return
	}
	rs.holdNoticeShown = true
	line := withLineNote("⏳ "+note, active.LineNote)
	if active.StatusMsgID == "" {
		g.post(rec.Key, line)
		return
	}
	stop := taskID
	if active.Detached {
		stop = ""
	}
	if g.editLine(rec.Key, active.StatusMsgID, line, stop) {
		rs.lastLine = line
		rs.busyShown = true
		// Recorded as a waiting line, as the waiting notice records one, so
		// at FirstEventGrace the line is closed in place (closeWaitingLine,
		// direct turn or delegated child alike) rather than left on ⏳ with
		// the never-started notice posted beside it. The relay saves rec
		// after the batch, so the mark outlives this process.
		if active.WaitingNoticeAt.IsZero() {
			active.WaitingNoticeAt = time.Now().UTC()
		}
	}
}

func (g *Gateway) applyArtifact(ctx context.Context, rec *SessionRecord, rs *relayState, subject, taskID string, a lib.ArtifactUpdate, render bool) {
	switch a.Artifact.Name {
	case lib.ArtifactProgress:
		// The rolling progress line: one edited chat message as progress
		// artifacts arrive — no model calls, zero marginal cost.
		if text := lastTextPart(a.Artifact.Parts); text != "" {
			rs.progress = truncateRunes(text, progressCap)
		}
		// A chat message here is the live message's whole state, so one
		// without it returns the line to text.
		progress := g.readChat(rec, taskID, chatmsg.Progress, a.Artifact.Parts)
		rs.lineChat = layoutOf(progress)
		if rs.lineChat != nil && rs.lineRefused != "" && lineKey("", rs) == rs.lineRefused {
			// The backend refused this very layout already.
			rs.lineChat = nil
		}
		// The mark is state whatever the batch renders.
		g.markFrom(rec, taskID, progress)
		if render {
			g.updateRollingLine(rec, taskID, rs)
		}
	case lib.ArtifactResult:
		if a.Append {
			rs.result = append(rs.result, a.Artifact.Parts...)
		} else {
			rs.result = append([]lib.Part(nil), a.Artifact.Parts...)
		}
		rs.resultChunks = appendChunk(rs.resultChunks, a)
	case lib.ArtifactTurn:
		// An earlier turn's answer: posted as it completes, never the
		// deliverable, which stays the result. A non-append chunk starts
		// the next turn's answer, so one whose last chunk never came is
		// posted then.
		if !a.Append {
			g.flushTurn(rec, rs, taskID)
		}
		rs.turn = append(rs.turn, a.Artifact.Parts...)
		rs.turnChunks = append(rs.turnChunks, a)
		rs.turnPending = true
		if a.LastChunk {
			g.flushTurn(rec, rs, taskID)
		}
	case lib.ArtifactNotice:
		// A message the task posts on its own, once, beside its live
		// message and its answer: to every backend, the console included,
		// since it is not the deliverable the console reads off TASKS.
		notice := g.readChat(rec, taskID, chatmsg.Notice, a.Artifact.Parts)
		g.postMessage(rec.Key, OutMessage{Text: notice.Fallback, Chat: layoutOf(notice)})
		g.markFrom(rec, taskID, notice)
	case lib.ArtifactHandoff:
		// The task handed its work to kanban cards (#3258); read with the
		// terminal's mark by a delegated child's wake, never rendered.
		rs.handoff = rs.handoff || lastTextPart(a.Artifact.Parts) == lib.HandoffCards
		rs.cardsReported = rs.cardsReported || lastTextPart(a.Artifact.Parts) == lib.HandoffCardsReported
	case lib.ArtifactDelegate:
		// A request to the gateway, never rendered to chat.
		rs.sawDelegate = true
		g.handleDelegateRequest(ctx, rec, subject, taskID, a.Artifact.Parts)
	case lib.ArtifactThinking, lib.ArtifactActivity:
		// Debug/audit views only; never rendered to chat.
	}
}

// completedNonTextResult stands in for a completed task's result that has no
// text, in the room and in a wake.
const completedNonTextResult = "(completed with a non-text result; see the stream)"

// terminalNotice is the line a conversation is told when a task ends other
// than completed, with the executor's reason in plain words when it gave
// one (reasonInPlainWords): the relay's notice, and the text of a console
// conversation's terminal frame.
func terminalNotice(state lib.TaskState, reason string) string {
	text, shaped := reasonInPlainWords(reason)
	switch state {
	case lib.StateFailed:
		return noticeWithReason(noticeFailed, noticeFailedBare, text, shaped)
	case lib.StateCanceled:
		// A cancel is bare: the requester asked for it. One an
		// administrator caused says so (canceledReasonShown).
		if canceledReasonShown[reasonToken(reason)] {
			return noticeWithReason(noticeCanceled, noticeCanceled, text, shaped)
		}
		return noticeCanceled
	case lib.StateRejected:
		return noticeWithReason(noticeRejected, noticeRejected, text, shaped)
	}
	return string(state)
}

// canceledReasonShown lists the tokens a canceled terminal names in its
// notice: cancels the requester didn't ask for. Every other cancel reads as
// the bare noticeCanceled.
var canceledReasonShown = map[string]bool{
	"tier-ended": true, // dispatch.ReasonTierEnded (#5850)
}

// canceledTerminalTokens are the canceled terminals' own tokens, which the
// chat notice leaves bare (canceledReasonShown names the ones it explains)
// but a scheduled run's record still carries.
var canceledTerminalTokens = map[string]bool{
	"canceled-by-request":     true,
	"canceled-before-start":   true,
	"canceled-while-orphaned": true,
	// A run the operator or a parent stopped (dispatch.ReasonStopped, and
	// the gateway's own stop in stoptree.go).
	"stopped": true,
}

// noticeWithReason joins a notice's prefix to the reason's text: bare when
// there is none, after a dash when it came out of the executors' shape, and
// after a colon when it was plain text already.
func noticeWithReason(prefix, bare, text string, shaped bool) string {
	switch {
	case text == "":
		return bare
	case shaped:
		return prefix + noticeDetailSeparator + text
	}
	return prefix + noticePlainSeparator + text
}

// reasonInPlainWords is the user's reading of a terminal reason, and whether
// the reason was in the executors' `reason: <token>[ - detail]` shape. In
// that shape a token in reasonSentences reads as its sentence whatever
// detail follows it; a token in reasonDetailShown reads as its detail, cut
// before the session id an executor appends (reasonSessionMarker); any
// other token reads as nothing, so the notice is the bare line and a token
// nobody has written a line for leaks no plumbing. A reason outside the
// shape is plain text already and is returned as it is.
func reasonInPlainWords(reason string) (string, bool) {
	rest, ok := strings.CutPrefix(reason, reasonPrefix)
	if !ok {
		return reason, false
	}
	token := reasonToken(reason)
	if sentence, known := reasonSentences[token]; known {
		return sentence, true
	}
	if !reasonDetailShown[token] {
		return "", true
	}
	if _, detail, found := strings.Cut(rest, reasonDetailSeparator); found {
		detail, _, _ = strings.Cut(detail, reasonSessionMarker)
		if detail = strings.TrimSpace(detail); detail != "" {
			return detail, true
		}
	}
	return "", true
}

// relayTerminal posts the deliverable (or the failure), releases the
// session's serialization, and retires the task's index — the stream is
// the durable record; the index only exists to route live events. source is
// whose word the terminal is, read off the subject it arrived on.
//
// On a schedule trigger's conversation, a top-level task's end is recorded
// in SCHEDULED_REPORTS and delivered per the conversation's Delivery
// (deliverScheduledReport). It reports true when that delivery wants another
// try: the terminal then ends right there, its route and the record's active
// task left as they were, and the relay hands its delivery back (try says
// whether it can), so the redelivered terminal runs this again.
func (g *Gateway) relayTerminal(ctx context.Context, rec *SessionRecord, rs *relayState, taskID string, s lib.StatusUpdate, source TerminalSource, try terminalTry) (redeliver bool) {
	ref, _ := rec.TaskRefFor(taskID)
	// A profile task's own terminal, the executor's or the supervisor's,
	// ends its wait: its live children, a batch or a single child holding
	// the conversation, are cancelled now. Nothing else here triggers it.
	if !ref.Canceled {
		g.cancelOrphanedChildren(ctx, rec, taskID)
	}
	// A task the gateway canceled posts nothing at its end: no turn answer,
	// result, notice or steer shortfall (applyCanceledEvent). Its line is
	// still closed below, once, and its end logged and observed. A task with
	// no line to close (Lineless) posts its one "🛑 canceled" instead.
	muted := ref.Canceled
	// endState is how the task's end reads to the room's line, its marks and
	// its observers: a canceled task ends canceled whatever its executor
	// said, so its line keeps reading stopped and no program is handed an
	// answer the room was not (logTaskTerminal keeps the executor's state).
	endState := s.Status.State
	if muted {
		endState = lib.StateCanceled
	}
	// Toward its observers and its mark, a turn whose request minted no child
	// keeps the hand-off rule (handOffEnd): it ends failed with the reason on
	// its entry, the turn having been stopped, and delivers nothing. Read
	// once settleHandOff below has written what the stream shows.
	observedEnd := func() lib.TaskState {
		if _, _, handOff := rec.handOffEnd(taskID, s.Status.State); handOff {
			return s.Status.State
		}
		return endState
	}
	// A turn answer still assembling posts before the deliverable it led to.
	if muted && rs.turnPending {
		rs.turn, rs.turnChunks, rs.turnPending = nil, nil, false
		g.logCanceledDrop(rec, taskID, droppedTurnAnswer)
	}
	g.flushTurn(rec, rs, taskID)
	result := joinTextParts(rs.result)
	// The console never posts the deliverable as a notice (see the
	// StateCompleted arm), but its terminal frame carries it (observeEnded,
	// consoleFrame), so a result the render state lost is read back from the
	// stream whatever the conversation, except for a console task whose
	// terminal the heal already observed: it gets no second frame, so the
	// replay would buy nothing.
	needResult := result == "" && s.Status.State == lib.StateCompleted &&
		!(isConsoleConversation(rec.Key) && ref.TerminalObserved)
	// A child's turn answers feed its wake too, however it ended. The render
	// state holds them when this process relayed every event (local);
	// otherwise a restart may have lost some, and the stream has them all. A
	// child its requester stopped wakes nothing, so it needs none.
	turns := rs.turnAnswers
	// A fan-out child takes no steers (refuseFanOutSteer), so it has no
	// turns to read.
	needTurns := ref.Role == taskRoleChild && !ref.Canceled && !rs.local && !rec.fanOutChild(ref)
	turnsUnread := false
	// A session turn that ends completed may have asked to delegate in an
	// event this process never ran: the artifact's delivery was acked and
	// lost to a crash before its batch, and only the terminal was
	// redelivered. Only a task this process did not start (local) can
	// have lost an event that way. The record is the witness that a request was handled (a
	// child linked, or a refusal marked, each written when it is made), so
	// with neither on record and the request never seen here, the fold is
	// read for it and the request runs first, every check applying, before
	// the turn ends - otherwise the hand-off line would end the chain.
	needDelegate := s.Status.State == lib.StateCompleted && !rs.local && !rs.sawDelegate && rec.mayHaveUnhandledDelegate(taskID)
	evidence := delegateAbsent
	// The result as the replay folded it, when the render state had none:
	// its chat message is read from there (resultChat).
	var replayedResult []lib.Part
	if needResult || needTurns || needDelegate {
		// Render state is cache; if a restart lost it, the stream still has
		// everything. Replay against the addressee the task's own subjects
		// carried - after a Delegate re-home, rec.Addressee is not it.
		addressee := rec.AddresseeFor(taskID)
		if task, err := g.replayForTerminal(ctx, addressee, taskID); err == nil {
			if art := task.Artifact(lib.ArtifactResult); art != nil && needResult {
				result = joinTextParts(art.Parts)
				replayedResult = art.Parts
			}
			if needTurns {
				turns = turnAnswers(task)
			}
			if task.Artifact(lib.ArtifactDelegate) != nil {
				evidence = delegateSeen
			}
			// A handoff acked and lost to a restart before the terminal
			// was processed is still on the stream (#3258).
			if foldHandedOff(task) {
				rs.handoff = true
			}
			if foldCardsReported(task) {
				rs.cardsReported = true
			}
			if needDelegate {
				g.runFoldedDelegate(ctx, rec, rs, taskID, addressee, task)
			}
		} else {
			g.log.Error("relay: terminal replay fallback failed", lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID), "err", err)
			// The request this process never saw cannot be read: whether
			// the turn asked to delegate is unknown, so its own result is
			// not trusted as a deliverable (settleHandOff).
			if needDelegate {
				evidence = delegateUnknown
			}
			// The render state holds only the turns relayed since the
			// restart, and the wake reads them by position: the first would
			// pass for the answer to the delegated request. A wake that says
			// the answers are missing beats one that misattributes them.
			if needTurns {
				turns, turnsUnread = nil, true
			}
		}
	}
	if rs.sawDelegate {
		evidence = delegateSeen
	}
	// The hand-off line is never a deliverable: a session turn whose
	// request minted no child ends failed toward the observers, with the
	// reason on its entry (handOffEnd, read by observeDelivered and
	// observeEnded below and by the read route).
	g.settleHandOff(rec, taskID, evidence)

	// A schedule trigger's run, an event trigger's thread delivery, or an
	// alert route's chat delivery,
	// recorded before anything else of its end: nothing else is posted to
	// the trigger's conversation (unpostableTrigger). A run the gateway
	// canceled (a stop) delivers no report, as a canceled task posts nothing
	// anywhere; its stop is its record.
	if deliversRunReport(rec, ref) && ref.Role != taskRoleChild && !muted {
		if g.deliverScheduledReport(ctx, rec, ref, taskID, s, result, try) {
			return true
		}
	}
	// An event trigger's run is also kept in EVENT_REPORTS, best effort: the
	// record is for readers, nothing waits on it, and a failed write is
	// logged and never redelivered (recordEventReport).
	if recordsEventRun(rec, ref, muted) {
		g.recordEventReport(ctx, rec, ref, taskID, s, result)
	}
	// A run with a report record keeps its steps as long (#10231): written
	// off this path, best effort, once the report is settled. A delivery
	// handed back for another try returned above. A redelivered terminal
	// whose report was already settled gets here too: the write is a
	// create, so it stops on the record an earlier pass wrote, or writes
	// the one an earlier pass failed to.
	if keepsRunSteps(rec, ref, muted) {
		g.recordRunSteps(rec, ref, taskID, s, result)
	}

	// The terminal's chat message is its mark alone, with no fallback; a
	// terminal without one takes the default (applyTerminalMark), drawn below
	// after the answer, so the ask's reaction comes off once the answer is
	// posted. Read here because it also says whether the turn left cards
	// running (cardsPending), whose report, not this result, answers the ask.
	var terminal chatmsg.Reading
	if s.Status.Message != nil {
		terminal = g.readChat(rec, taskID, chatmsg.Terminal, s.Status.Message.Parts)
	}
	// A task that handed the ask to cards, a delegated child's included,
	// leaves the answer to a card's report for the whole chain.
	toCards := cardsPending(s.Status.State, terminal) || handedOff(s.Status.State, rs.handoff)
	if s.Status.State == lib.StateCompleted {
		// Which sign of cards, if any, a completed turn carried: the
		// executor's hand-off artifact, a terminal mark that leaves them
		// running, both or neither. A turn that filed a card but reads as
		// neither is answered as if it had answered itself (#8908).
		g.log.Info("completed turn's hand-off read", lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID), "conversation", rec.Key,
			"handoffArtifact", rs.handoff, "cardsMark", cardsPending(s.Status.State, terminal), "toCards", toCards)
	}
	if toCards {
		rec.markCardsAnswer(taskID)
		// A HandOffObserver (the inject door) is told at the chain's end
		// (observeTaskTerminal) for either sign of cards; a console chain
		// is marked below, for the hand-off artifact alone, as before.
		if !isConsoleConversation(rec.Key) && g.observesHandOffs(rec.Key) {
			root, _ := rec.observedAs(taskID)
			rec.markCardsPending(root)
		}
	}

	// doneLine is the task's live message on a backend that answers on the
	// line (LineAnswerer): a hand-off acknowledgement is edited onto it
	// (answerOnLine), which sets lineAnswered so the terminal edit below
	// leaves it be, and any other completed task ends it as lineDoneMark.
	doneLine := g.answerLineFor(rec, taskID)
	lineAnswered := false
	// A session turn's line on a backend that shows task status itself
	// (fixedStatusLine) ends on the end's glyph alone (lineEndText): the
	// notice of an end that isn't an answer posts on its own, so it
	// notifies, and the line doesn't repeat it above it.
	fixedLine := g.fixedStatusLine(rec, taskID)
	if fixedLine {
		rs.lineChat = nil
	}
	// A completed child's answer held back for its waiting profile parent,
	// posted below after all if the parent isn't sent it.
	var heldForParent *OutMessage
	var heldChat chatmsg.Reading
	switch s.Status.State {
	case lib.StateCompleted:
		var answerChat chatmsg.Reading
		if result != "" && !isConsoleConversation(rec.Key) {
			answerChat = g.resultChat(rec, taskID, rs, replayedResult)
		}
		// A top-level task's reply that offers a change leaves the offer on
		// the record and posts without its marker line (takeOffer), to the
		// room and to a program alike.
		// The offer this reply made, if any, has its Confirm control
		// posted under the reply once the reply itself is posted
		// (postOfferControl).
		offerBefore := rec.Offer
		if result != "" && !muted {
			result = g.takeOffer(rec, ref, taskID, result)
		}
		offered := rec.Offer != nil && rec.Offer != offerBefore
		answerPosted := false
		// Whole, to the adapter whose caller is a program, before the chunked
		// posts below (DeliverableObserver). A non-text result hands over
		// nothing: the notice that replaces it is not the deliverable.
		if result != "" && !muted {
			g.observeDelivered(rec, taskID, result)
		}
		// A chat message needs its text fallback, so a non-text result
		// posts the notice alone.
		answer := OutMessage{Text: result}
		if result == "" {
			answer.Text = completedNonTextResult
		} else if !isConsoleConversation(rec.Key) {
			answer.Chat = layoutOf(answerChat)
			// The chain's final answer, and only that, can be rated: not a
			// turn that handed the ask to cards, whose result is the hand-off
			// acknowledgement (the card's report is rated instead,
			// Notifier.postConversation).
			if !toCards {
				answer.Feedback = g.feedbackTarget(rec, taskID)
				answer.AnswerTo = rec.answerTarget(taskID)
			}
		}
		result = answer.Text
		// The console renders answers straight off TASKS, so posting the
		// deliverable here as a notice would show it twice; its terminal
		// frame carries it instead (consoleFrame), which the page skips
		// (console.go and spec-chatops-gateway.md, "The console adapter").
		// The other terminal arms below are notices, not answers, and go to
		// every backend. Chat backends have no TASKS view, so for them this
		// post IS the answer.
		if muted {
			g.logCanceledDrop(rec, taskID, droppedResult)
			answerChat = chatmsg.Reading{}
		} else if forParent := g.profileParentWaitsOn(ctx, rec, ref); forParent {
			// A profile parent waiting open on this child answers with its
			// result (deliverChildResult hands it over below), so the room
			// gets that answer once, from the parent, and not the child's
			// as well (#7904; spec-profiles-dispatch.md, "Results and
			// stop": a child's terminal goes to its parent task). A parent
			// that already ended or was stopped reads nothing, so the
			// child's answer posts as any task's does, and so does one the
			// hand-over below fails to send.
			g.log.Info("child result left to its waiting profile parent", lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID), "parent", ref.ParentTaskID)
			heldForParent, heldChat = &answer, answerChat
			answerChat = chatmsg.Reading{}
		} else if cardsReportedPost(rec, ref, rs) {
			// A delegated child that waited on its cards answered with
			// their reports alone, and the kanban notifier posts those
			// reports into this conversation itself, in either order with
			// this terminal: posted here as well, the answer showed twice
			// (#10338). The wake below still reads it.
			g.log.Info("child result not posted: its cards' reports post to the conversation", lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID))
			answerChat = chatmsg.Reading{}
		} else if !isConsoleConversation(rec.Key) {
			if ref.TerminalObserved && result == completedNonTextResult {
				// The heal already posted the status card; skip completedNonTextResult.
			} else if rec.handOffOnly(taskID, result) {
				// A turn that minted a child ended on its hand-off line
				// ("delegated to platform"). The child's status line already
				// says where the ask went, and the answer follows from the
				// child or the wake; posted, the line led the room's reply
				// ahead of an answer whose opening the person had fixed
				// (#8908).
				g.log.Info("hand-off line not posted: the turn delegated", lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID))
			} else if rec.refusedHandOff(taskID) && g.heldRefusalLine(rs, result) {
				// The gateway refused the turn's request, so nothing was
				// delegated: the refusal's notice, posted below
				// (flushNotices), is the turn's one post, without a
				// "delegated to platform" above it that says otherwise.
				g.log.Info("hand-off line not posted: the delegation was refused", lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID))
			} else if doneLine != "" && (toCards || (rs.turnsStarted == 0 && rs.steersSent == 0 && g.answersWholeOnLine(rec.Key, answer))) && result != completedNonTextResult {
				// The task's live message becomes the acknowledgement, or
				// the whole answer where the backend takes one that fits
				// (WholeLineAnswerer, answersWholeOnLine) and nothing has
				// been posted under the line since: once a turn answer or
				// a queued follow-up sits below it, an edit would put the
				// last answer above what it answers, so it posts instead;
				// and takes no terminal edit below (LineAnswerer); an
				// edit that does not land posts it instead. An answer
				// posts, so it notifies: a Chat edit raises none, and
				// the acknowledgement is followed by the plan and the
				// report, which do. The stand-in for a non-text result is
				// a notice, not an answer, and posts.
				lineAnswered = g.answerOnLine(rec.Key, doneLine, answer, taskID, ref.CorrelationID)
				answerPosted = true
			} else {
				g.postMessage(rec.Key, answer)
				answerPosted = true
			}
		}
		if offered && answerPosted {
			g.postOfferControl(rec)
		}
		g.markFrom(rec, taskID, answerChat)
	case lib.StateFailed, lib.StateCanceled:
		if s.Status.State == lib.StateCanceled {
			// The card-stop result of a cancel that stopped the turn's
			// cards, to the adapter whose caller is a program, before the
			// terminal (CardStopObserver); nothing else of a canceled
			// result is handed over.
			g.observeCardStop(rec, taskID, rs.result)
		}
		reason := ""
		if s.Status.Message != nil {
			reason = joinTextParts(s.Status.Message.Parts)
		}
		// A Stop button answers for itself: Slack's with one reply
		// (slack_stop.go), Google Chat's on the line, as does a stop typed
		// on Google Chat with a line (chat_stop_press.go).
		switch {
		case muted && ref.Lineless && !ref.QuietCancel:
			// A canceled task started with no line at all (a backend that
			// shows task status itself gives a delegated child none) would
			// otherwise end unseen after the stop's "cancel sent": its one
			// "🛑 canceled" is the only end the room can read. Every other
			// late write of it stays dropped.
			g.post(rec.Key, terminalNotice(lib.StateCanceled, ""))
		case muted:
			g.logCanceledDrop(rec, taskID, droppedTerminal)
		case s.Status.State != lib.StateCanceled || !ref.QuietCancel:
			g.post(rec.Key, terminalNotice(s.Status.State, reason))
		}
	case lib.StateRejected:
		// Same shape as failed above, and for the same reason. Both
		// executors put the cause in the terminal message -- a capability
		// refusal names the rule the verifier returned, and an unreachable
		// verifier says so -- and a bare "rejected" sends the user looking
		// at their own prompt for a fault that is in the install. Before
		// the capability check only an empty submission reached rejected,
		// where there was nothing useful to add; now an outage does.
		reason := ""
		if s.Status.Message != nil {
			reason = joinTextParts(s.Status.Message.Parts)
		}
		if muted {
			g.logCanceledDrop(rec, taskID, droppedTerminal)
		} else {
			g.post(rec.Key, terminalNotice(s.Status.State, reason))
		}
	}
	if muted {
		g.dropCanceledNotices(rec, rs, taskID)
	} else {
		g.postSteerShortfall(rec, rs, taskID)
		g.flushNotices(rec.Key, rs)
	}
	if muted {
		// An executor's own mark is a write like any other.
		terminal = chatmsg.Reading{}
	}
	g.terminalMark(rec, taskID, observedEnd(), terminal)

	if active := rec.ActiveTask; active != nil && active.TaskID == taskID {
		if active.StatusMsgID != "" && !lineAnswered {
			// The same display gate as the rolling line: under default the
			// terminal edit carries the state and never the narration.
			progress := g.lineProgress(rec, taskID, rs)
			// On a backend that shows task status itself, the only lines are
			// a delegated profile child's (childKeepsLine) and a session
			// turn's (sessionTurnKeepsLine): done, each closes to the bare
			// mark, as a line that took its answer does, rather than leaving
			// a "completed" header above the answer for good.
			onLine := doneLine != "" || g.showsTaskStatus(rec.Key)
			line := withLineNote(lineEndText(endState, progress, onLine, fixedLine && !muted), active.LineNote)
			g.renderLine(rec.Key, active.StatusMsgID, line, rs, "")
		}
		unmarkOnSupervisorTerminal(rec, taskID, source)
		if !active.Detached && rec.fanOutPending(taskID) && !rec.profileTask(taskID) {
			// A turn whose batch is still running keeps the conversation
			// until the last child ends (wakeBatch releases it): a stop
			// reaches it, a steer is refused and a status lists the
			// children. Its line is closed above. A profile parent's
			// terminal is its real end, not a hand-off: it waited open for
			// its children and stopped waiting, so it lets go here as any
			// task does, and its children are cancelled (cancelOrphanedChildren).
			active.StatusMsgID = ""
		} else {
			g.releaseEndedTask(ctx, rec, active)
		}
		// An executor's end of a live task is activity. The Slack adapter's
		// session-thread rule (hasSession, through LastTaskActivity) counts
		// from here, not from the ask that started the task; the reap does
		// not, it counts from the last user message (idleSince): a long task's thread must not go quiet the
		// instant its answer posts, and the user's follow-up right after the
		// result is the most ordinary message a session carries. The
		// executor's confirmation of a stop is an answer too: a detached
		// task's terminal from the executor counts. The supervisor's does
		// not: that is the reap's own word about a session it has just
		// judged idle, and stamping it would re-open the window the reap
		// closed.
		if source == TerminalFromExecutor {
			now := time.Now().UTC()
			rec.LastActivity = now
			rec.LastTaskActivity = now
		}
	} else if parent, ok := rec.TaskRefFor(taskID); ok && parent.StatusMsgID != "" {
		// A session turn that delegated ends after its child took the
		// active task - while the child runs, or after the child's own
		// terminal and the wake it started, since nothing orders the two
		// tasks' events. Its line closes as any turn's does, from the entry
		// that kept it. Its answer ("delegated to platform") is task
		// activity for the session-thread rule all the same; LastActivity
		// stays the active task's business.
		if !lineAnswered {
			progress := g.lineProgress(rec, taskID, rs)
			// The bare mark on a backend that shows task status itself, as
			// for the active task above: a session turn's line there
			// (sessionTurnKeepsLine) ends here once its child holds the
			// conversation.
			onLine := doneLine != "" || g.showsTaskStatus(rec.Key)
			line := withLineNote(lineEndText(endState, progress, onLine, fixedLine && !muted), parent.LineNote)
			g.renderLine(rec.Key, parent.StatusMsgID, line, rs, "")
		}
		setParentLine(rec, taskID, "")
		if source == TerminalFromExecutor {
			rec.LastTaskActivity = time.Now().UTC()
		}
	}
	// Retire the routing state. A post-final straggler then finds no route
	// and is dropped rather than re-rendered (assertion 10 lives in the lib
	// and the fold; the gateway's job is only to never replay the result at
	// the room).
	g.retireTaskRoute(ctx, taskID, ref.CorrelationID)
	rec.setStopPending(taskID, false)
	rec.setCancelUnsent(taskID, false)
	// Last, after the deliverable is posted and the rolling line edited, so
	// an observer that treats this as "the task is over" has already been
	// handed everything the conversation received for it. See TaskObserver.
	//
	// With whose word it is. A supervisor terminal reaches this same path
	// (the relay's durable covers both `…events` and `…supervisor`), and that
	// one is the gateway's word about an executor that died or never ran,
	// not an answer; only the subject distinguishes the two, so the subject
	// rides with the envelope from the durable to here (relayItem) and is
	// attributed the way the heal and the read route attribute the fold's
	// terminal. A program grading off the door takes the executor's terminal
	// and classifies the supervisor's as the install's, and it must read the
	// same answer whichever of the three paths delivered the terminal first.
	//
	// The reason is the terminal's status message, verbatim: the bridge and
	// the worker adapter write `reason: <token>[ - detail]` there, and a
	// program classifying a failed terminal reads the token. Passed through
	// rather than parsed here, because the tokens are the executors'
	// definitions and a program grading off the door keys on them; only the
	// notice the conversation read (terminalNotice) puts the reason in plain
	// words.
	reason := ""
	if s.Status.Message != nil {
		reason = joinTextParts(s.Status.Message.Parts)
	}
	// Logged by the task's own id, against the addressee it was published
	// to (ingress logged that one, not rec.Addressee): every task, a turn
	// that delegated and a child included, though the observers below hear
	// only of the chain's end.
	g.logTaskTerminal(rec, rec.AddresseeFor(taskID), taskID, s.Status.State, source, reason)

	// Under the chain's root, and only for the task whose end is the
	// chain's (observedAs): a turn that delegated and a child end quietly,
	// and the root's one terminal comes from the wake or, when none runs,
	// from observeChildEnd below.
	if !ref.TerminalObserved {
		// A console client is told the turn handed work to cards, so it
		// waits for their reports (notify frames) only when there are some.
		// Any task in the chain may file them (a delegated child usually
		// does), so the mark goes on the chain's root whichever task this
		// is, and the chain's end (the wake, or the child's own end when no
		// wake runs) takes it in consoleFrame.
		if isConsoleConversation(rec.Key) && handedOff(s.Status.State, rs.handoff) {
			root, _ := rec.observedAs(taskID)
			rec.markCardsPending(root)
		}
		g.observeEnded(rec, taskID, observedEnd(), source, reason)
	}

	// A fan-out child's end is kept until its last sibling's, which wakes
	// the session once with all of them (batchChildEnded).
	if ref, ok := rec.TaskRefFor(taskID); ok && rec.fanOutChild(ref) {
		text := reason
		if s.Status.State == lib.StateCompleted {
			text = result
		}
		g.batchChildEnded(ctx, rec, ref, BatchEnd{State: s.Status.State, Text: text, Source: source, Cards: toCards}, reason)
		return
	}
	// A delegated child's end wakes the session that asked, or reaches a
	// parent addressed to an AgentProfile, which waits open, on its .in.
	if ref, ok := rec.TaskRefFor(taskID); ok && ref.Role == taskRoleChild {
		handled, sent := g.handChildResult(ctx, rec, ref, s.Status.State, result, reason)
		if heldForParent != nil && !sent {
			// The answer was held back for a parent that didn't get it (it
			// stopped reading, or the publish failed), so the room is shown
			// it, as before #7904, instead of nobody.
			g.log.Info("child result posted: its waiting profile parent was not sent it", lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID), "parent", ref.ParentTaskID)
			if !isConsoleConversation(rec.Key) {
				g.postMessage(rec.Key, *heldForParent)
			}
			g.markFrom(rec, taskID, heldChat)
		}
		if handled {
			return false
		}
		// Only the wake's copy carries the stand-in: the room and the
		// observers have the result and the reason as they are.
		wakeResult, wakeReason := result, reason
		if turnsUnread {
			wakeResult, wakeReason = withTurnsUnread(result), withTurnsUnread(reason)
		}
		if woken, why := g.wakeSession(ctx, rec, ref, s.Status.State, turns, wakeResult, wakeReason, true, toCards); !woken {
			g.observeChildEnd(rec, ref, s.Status.State, source, reason, why)
		}
	}
	return false
}

// applySteerNotice reads the executor's word on one follow-up. Queued posts
// nothing: steerTask already acknowledged it. Refused posts why, except
// task-ended, which the terminal reports in one line with any lost ones. A
// no-resume refusal (the bridge's cli executor, which cannot continue a
// session; follow-ups run on the api executor only) posts at once like the
// rest, so the room hears it while the task runs. It also records
// that the task's addressee speaks steer notices (postSteerShortfall says
// why), and whether its newest one said it refuses follow-ups
// (steersRefusedBy, for routeTurn's status matcher).
func (g *Gateway) applySteerNotice(rec *SessionRecord, rs *relayState, taskID string, n lib.SteerNotice) {
	if rs.answered == nil {
		rs.answered, rs.queued, rs.ended = make(map[string]bool), make(map[string]bool), make(map[string]bool)
	}
	addressee := rec.AddresseeFor(taskID)
	g.mu.Lock()
	g.steerNoticesFrom[addressee] = true
	switch {
	case n.Reason == lib.SteerReasonNoResume:
		g.steersRefusedBy[addressee] = true
	case n.Steer == lib.SteerQueued:
		delete(g.steersRefusedBy, addressee)
	}
	g.mu.Unlock()
	rs.answered[n.EnvelopeID] = true
	switch {
	case n.Steer == lib.SteerQueued:
		rs.queued[n.EnvelopeID] = true
	case n.Reason == lib.SteerReasonTaskEnded:
		delete(rs.queued, n.EnvelopeID)
		rs.ended[n.EnvelopeID] = true
	default:
		delete(rs.queued, n.EnvelopeID)
		g.post(rec.Key, steerNotTakenNotice(n.Reason))
	}
}

// steerReasonQuoteMax bounds, in bytes cut on a rune boundary
// (truncateRunes), a refusal token this gateway does not know when the room
// is shown it.
const steerReasonQuoteMax = 64

// steerNotTakenNotice words a refusal for the room. A token this gateway
// does not know is quoted, bounded, rather than dropped; an empty one says
// no reason was given rather than quoting nothing.
func steerNotTakenNotice(reason string) string {
	why, ok := steerRefusalWhy[reason]
	switch {
	case ok:
	case strings.TrimSpace(reason) == "":
		why = "the executor gave no reason"
	default:
		why = "the executor said " + truncateRunes(reason, steerReasonQuoteMax)
	}
	return fmt.Sprintf(noticeSteerNotTaken, why)
}

// flushTurn posts the assembled turn answer, once. Console conversations
// get no post: the page reads turn answers off TASKS, and a console client's
// terminal frame carries only the task's end (consoleFrame).
func (g *Gateway) flushTurn(rec *SessionRecord, rs *relayState, taskID string) {
	if !rs.turnPending {
		return
	}
	text := joinTextParts(rs.turn)
	chunks := rs.turnChunks
	rs.turn, rs.turnChunks, rs.turnPending = nil, nil, false
	rs.turnsStarted++
	rs.turnAnswers = append(rs.turnAnswers, text)
	if text != "" && !isConsoleConversation(rec.Key) {
		turn := g.readChatArtifact(rec, taskID, chatmsg.Turn, chunks)
		g.postMessage(rec.Key, OutMessage{Text: text, Chat: layoutOf(turn)})
		g.markFrom(rec, taskID, turn)
	}
}

// refusesFollowUps reports whether addressee's newest steer notice was a
// no-resume refusal (steersRefusedBy).
func (g *Gateway) refusesFollowUps(addressee string) bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.steersRefusedBy[addressee]
}

// postSteerShortfall tells the room, after the deliverable, about follow-ups
// it was told would be taken and were not: ones the executor never answered
// (they reached the stream after its terminal), queued ones whose turn never
// started (refused task-ended, or lost with the executor). Each line
// carries its count.
//
// The never-answered line needs an executor that answers at all. A bridge
// that predates steer notices (a sidecar image older than the gateway, which
// the CR pins separately) answers none, and every follow-up would read as
// missed. So the line posts only once this gateway has heard a steer notice
// from the task's addressee, on this task or another since it started.
//
// The not-run count is best-effort across a gateway restart. turnsStarted
// counts every turn answer relayed since the restart, including turns run
// for follow-ups queued before it, whose queued notices this process never
// saw; such a turn cancels out a follow-up queued after the restart that
// never ran (a bridge crash), so the count reads low, never high. Nothing on
// the stream ties a turn to the follow-up it ran, so the relay cannot tell
// the two apart.
func (g *Gateway) postSteerShortfall(rec *SessionRecord, rs *relayState, taskID string) {
	g.mu.Lock()
	sent := rs.steersSent
	speaks := g.steerNoticesFrom[rec.AddresseeFor(taskID)]
	g.mu.Unlock()
	if missed := sent - len(rs.answered); missed > 0 && speaks {
		g.post(rec.Key, fmt.Sprintf(noticeSteerMissed, missed))
	}
	if unrun := len(rs.ended) + max(0, len(rs.queued)-rs.turnsStarted); unrun > 0 {
		g.post(rec.Key, fmt.Sprintf(noticeSteersUnrun, unrun))
	}
}

// replayForTerminal is relayTerminal's read of the task's stream.
func (g *Gateway) replayForTerminal(ctx context.Context, addressee, taskID string) (*lib.Task, error) {
	if g.terminalReplayHook != nil {
		if err := g.terminalReplayHook(taskID); err != nil {
			return nil, err
		}
	}
	return g.client.TasksGet(ctx, addressee, taskID)
}

// replayForTerminalAt is replayForTerminal plus the subject the terminal
// came on and when the stream stored it (lib.Client.TasksGetTerminal), zero
// when the task is not final.
func (g *Gateway) replayForTerminalAt(ctx context.Context, addressee, taskID string) (*lib.Task, string, time.Time, error) {
	if g.terminalReplayHook != nil {
		if err := g.terminalReplayHook(taskID); err != nil {
			return nil, "", time.Time{}, err
		}
	}
	return g.client.TasksGetTerminal(ctx, addressee, taskID)
}

// runReasonToken is the token a scheduled run's record carries for a
// terminal message (lib.TriggerStatusReply.Reason): reasonToken's, when it is
// one the gateway knows, in reasonSentences, reasonDetailShown,
// canceledReasonShown or canceledTerminalTokens. Those tables are the one
// vocabulary: a token an executor adds is added to one of them in the same
// change. Anything else, malformed included, is empty, and no detail is ever
// returned.
func runReasonToken(message string) string {
	token := reasonToken(message)
	if token == "" || token == reasonTokenMalformed {
		return ""
	}
	if _, ok := reasonSentences[token]; ok {
		return token
	}
	if reasonDetailShown[token] || canceledReasonShown[token] || canceledTerminalTokens[token] {
		return token
	}
	return ""
}

// runReasonTokens lists every token runReasonToken can return, for the
// cross-module test that the operator's shape pattern accepts each one.
func runReasonTokens() []string {
	seen := map[string]bool{}
	for t := range reasonSentences {
		seen[t] = true
	}
	for _, m := range []map[string]bool{reasonDetailShown, canceledReasonShown, canceledTerminalTokens} {
		for t, ok := range m {
			if ok {
				seen[t] = true
			}
		}
	}
	out := make([]string, 0, len(seen))
	for t := range seen {
		out = append(out, t)
	}
	slices.Sort(out)
	return out
}

// reasonToken is the token of an executor's `reason: <token>[ - detail]`
// terminal message, safe to log: bounded, one line, no detail. See
// reasonPrefix for the rule and why the detail stays out.
func reasonToken(reason string) string {
	rest, ok := strings.CutPrefix(reason, reasonPrefix)
	if !ok {
		return ""
	}
	if end := strings.IndexFunc(rest, unicode.IsSpace); end >= 0 {
		rest = rest[:end]
	}
	if rest == "" || len(rest) > reasonTokenCap {
		return reasonTokenMalformed
	}
	for i := 0; i < len(rest); i++ {
		if !isReasonTokenByte(rest[i]) {
			return reasonTokenMalformed
		}
	}
	return rest
}

func isReasonTokenByte(c byte) bool {
	switch {
	case c >= 'a' && c <= 'z', c >= 'A' && c <= 'Z', c >= '0' && c <= '9':
		return true
	case c == '-', c == '_', c == '.':
		return true
	}
	return false
}

// updateRollingLine edits the task's single status message in place. Under
// the "default" display mode the line carries the state but never the
// turn-by-turn narration — the existing Chat integration's default-vs-debug
// split, honoured here rather than reinvented.
func (g *Gateway) updateRollingLine(rec *SessionRecord, taskID string, rs *relayState) {
	active := rec.ActiveTask
	if active == nil || active.TaskID != taskID || active.StatusMsgID == "" || active.LineClosed {
		return
	}
	if rs.busyShown && lineStillSubmitted(rs) {
		return
	}
	progress := g.lineProgress(rec, taskID, rs)
	if g.fixedStatusLine(rec, taskID) {
		// Text alone, as the state alone: a progress chat message would
		// lay the session's own words out on the line.
		rs.lineChat = nil
	}
	line := withLineNote(statusLine(rs.state, progress), active.LineNote)
	// The progress chat message is laid out under every display mode: it is
	// the executor's statement of where the work is (a plan), not narration.
	shown := lineKey(line, rs)
	if shown == rs.lastLine {
		return
	}
	// Recorded only once the edit landed: under default mode every later
	// artifact renders this same line, so a failed edit recorded as sent
	// would never be retried and the line would sit at the previous state
	// until the terminal.
	// A detached task (a typed stop, its terminal pending) keeps its line
	// moving, with no Stop control: the stop is sent. One whose stop closed
	// the line (LineClosed) returned above and keeps it.
	stop := taskID
	if active.Detached {
		stop = ""
	}
	if g.renderLine(rec.Key, active.StatusMsgID, line, rs, stop) {
		rs.lastLine = lineKey(line, rs) // after the render, which may have found the backend text-only
	}
}

// fixedStatusLine reports whether taskID's line is a session turn's on a
// backend that shows task status itself, as recorded when the task started
// (TaskRef.SessionLine, from sessionTurnKeepsLine). Such a line shows the
// turn's state and never its progress,
// whatever the display mode: the session's progress is its model's prose,
// which on that backend would otherwise be the thread's one live text, and
// re-edit the line on every batch.
func (g *Gateway) fixedStatusLine(rec *SessionRecord, taskID string) bool {
	ref, ok := rec.TaskRefFor(taskID)
	return ok && ref.SessionLine
}

// lineProgress is the progress taskID's line shows: none under the default
// display mode or on a fixed line (fixedStatusLine), the newest otherwise.
func (g *Gateway) lineProgress(rec *SessionRecord, taskID string, rs *relayState) string {
	if g.cfg.DisplayMode == displayModeDefault || g.fixedStatusLine(rec, taskID) {
		return ""
	}
	return rs.progress
}

// editLine edits one status message and reports whether the edit landed.
// stop names the task when its line is still a running task's, which keeps
// the Stop control a backend draws on it (OutMessage.Stop); the terminal
// edit passes none and takes it off.
func (g *Gateway) editLine(conversation, messageID, line, stop string) bool {
	if err := g.adapter.EditMessage(conversation, messageID, OutMessage{Text: truncateRunes(line, pieceSizeOf(g.adapter, conversation)), Stop: stop}); err != nil {
		g.log.Warn("rolling line edit failed", "conversation", conversation, taskAttr(stop), "err", err)
		return false
	}
	return true
}

// withLineNote suffixes a rolling line with the task's note, if it has one.
func withLineNote(line, note string) string {
	if note == "" {
		return line
	}
	return line + " " + note
}

func statusLine(state lib.TaskState, progress string) string {
	icon := map[lib.TaskState]string{
		lib.StateSubmitted:     "⏳",
		lib.StateWorking:       "⚙️",
		lib.StateInputRequired: "❓",
	}[state]
	if icon == "" {
		icon = "⏳"
	}
	label := string(state)
	if label == "" {
		label = "submitted"
	}
	line := fmt.Sprintf("%s **%s**", icon, label)
	if progress != "" {
		line += " — " + progress
	}
	return line
}

// doneTerminalLine is terminalLine, or on a backend that answers on the
// line (onLine) the bare lineDoneMark for a completed task: its answer has
// posted, and the line ends as the ask's reaction comes off on Slack,
// rather than reading as a verdict under the question.
func doneTerminalLine(state lib.TaskState, progress string, onLine bool) string {
	if onLine && state == lib.StateCompleted {
		return lineDoneMark
	}
	return terminalLine(state, progress)
}

// lineEndText is the line a task's terminal edit writes: doneTerminalLine,
// or on a fixed line (a session turn's on a backend that shows task status
// itself, ended other than by its requester's stop) the end's glyph alone,
// since every end there but an answer posts its notice beside it.
func lineEndText(state lib.TaskState, progress string, onLine, glyphOnly bool) string {
	if glyphOnly {
		return terminalGlyph(state)
	}
	return doneTerminalLine(state, progress, onLine)
}

// terminalGlyph is the mark that opens a task's terminal line.
func terminalGlyph(state lib.TaskState) string {
	return map[lib.TaskState]string{
		lib.StateCompleted: "✅",
		lib.StateFailed:    "❌",
		lib.StateCanceled:  "🛑",
		lib.StateRejected:  "🚫",
	}[state]
}

func terminalLine(state lib.TaskState, progress string) string {
	line := fmt.Sprintf("%s **%s**", terminalGlyph(state), state)
	// No tail on completed: the result is posted as its own message right
	// before this edit on every backend that posts one at all (the console
	// does not - it reads answers off TASKS), and the worker adapter's
	// progress deviation (no
	// explicit progress tool — assistant text becomes `progress`, the final
	// text becomes `result`) makes the last narration routinely BE the
	// result on a single-turn task, so keeping it rendered the answer
	// twice. The other terminals post no result, so their last narration
	// is genuine context ("🛑 canceled — was checking node pressure").
	if progress != "" && state != lib.StateCompleted {
		line += " — " + progress
	}
	return line
}

// post writes to the conversation, chunked under the backend cap, logging
// rather than failing the relay — chat delivery is best-effort; the stream
// is the record.
func (g *Gateway) post(conversation, text string) {
	if strings.TrimSpace(text) == "" || g.unpostableTrigger(conversation) {
		return
	}
	for i, chunk := range chatChunks(text, pieceSizeOf(g.adapter, conversation)) {
		if _, err := g.postChunk(conversation, chunk, i > 0); err != nil {
			g.log.Error("post failed", "conversation", conversation, "err", err)
			return
		}
	}
}

// postChunk posts one chunk of a message: as a continuation of the post
// before it when continues is set and the backend records that
// (ContinuationPoster), otherwise as a post.
func (g *Gateway) postChunk(conversation, chunk string, continues bool) (string, error) {
	if cp, ok := g.adapter.(ContinuationPoster); ok && continues {
		return cp.PostContinuation(conversation, chunk)
	}
	return g.adapter.Post(conversation, chunk)
}

// sessionForTask resolves a task to its conversation: the in-memory cache
// first, the KV task index after a restart.
func (g *Gateway) sessionForTask(ctx context.Context, taskID string) string {
	key, err := g.lookupTaskSession(ctx, taskID)
	if err != nil {
		g.log.Error("task index lookup failed", lib.LogKeyTask, taskID, "err", err)
		return ""
	}
	return key
}

// lookupTaskSession is sessionForTask with the KV error returned, for a
// caller that must not read a failed lookup as "no route" (liveChild).
func (g *Gateway) lookupTaskSession(ctx context.Context, taskID string) (string, error) {
	g.mu.Lock()
	key := g.taskSessions[taskID]
	g.mu.Unlock()
	if key != "" {
		return key, nil
	}
	key, err := g.reg.SessionForTask(ctx, taskID)
	if err != nil {
		return "", err
	}
	if key != "" {
		g.mu.Lock()
		g.taskSessions[taskID] = key
		g.mu.Unlock()
	}
	return key, nil
}

// retireTaskRoute drops a task's routing state, the render cache and the
// in-memory and KV task index, once the task has ended for the gateway. A
// straggler for it then finds no route and is dropped.
func (g *Gateway) retireTaskRoute(ctx context.Context, taskID, correlationID string) {
	g.mu.Lock()
	delete(g.relays, taskID)
	delete(g.taskSessions, taskID)
	g.mu.Unlock()
	if err := g.reg.DropTask(ctx, taskID); err != nil {
		g.log.Warn("relay: task index cleanup failed", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
	}
}

// withRetry runs f up to n times with a linear backoff based on kvRetryPause
// between failed attempts. A refusal another try can't change (ErrFenced,
// ErrRecordChanged) returns at once, and a canceled ctx stops retries
// without waiting out the backoff.
func withRetry(ctx context.Context, n int, f func() error) error {
	return withRetryWith(ctx, n, kvRetryPause, retrySleep, f)
}

func withRetryWith(ctx context.Context, n int, pause time.Duration, sleep func(context.Context, time.Duration) error, f func() error) error {
	var err error
	for i := 0; i < n; i++ {
		if err = ctx.Err(); err != nil {
			return err
		}
		if err = f(); err == nil || errors.Is(err, ErrFenced) || errors.Is(err, ErrRecordChanged) {
			return err
		}
		if i+1 >= n {
			return err
		}
		cerr := ctx.Err()
		if cerr == nil {
			cerr = sleep(ctx, time.Duration(i+1)*pause)
		}
		if cerr != nil {
			if errors.Is(err, cerr) {
				return err
			}
			return cerr
		}
	}
	return err
}

func retrySleep(ctx context.Context, d time.Duration) error {
	if d <= 0 {
		return ctx.Err()
	}
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return nil
	}
}

// dropStoppedBatch records a batch a stopping gateway won't render: the one
// line that says which conversation lost how many events.
func (g *Gateway) dropStoppedBatch(sessionKey string, batch []relayItem) {
	g.log.Warn("relay: gateway stopping; batch not rendered", "session", sessionKey, "events", len(batch))
}

// inFlight counts the relay batches past their stop check, so a stop can wait
// for them. Once draining starts, no batch enters.
type inFlight struct {
	mu       sync.Mutex
	n        int
	stopping bool
	// timedOut is set when drain gave up waiting: a batch still rendering
	// then records and acks nothing (relayBatch).
	timedOut bool
	idle     chan struct{}
}

// abandoned reports whether the stop's wait ran out on the batches still
// rendering.
func (f *inFlight) abandoned() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.timedOut
}

func (f *inFlight) enter() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.stopping {
		return false
	}
	f.n++
	return true
}

func (f *inFlight) leave() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.n--
	if f.n == 0 && f.idle != nil {
		close(f.idle)
		f.idle = nil
	}
}

// drain stops new batches from entering and waits up to timeout for the ones
// rendering to finish.
func (f *inFlight) drain(timeout time.Duration) {
	f.mu.Lock()
	f.stopping = true
	if f.n == 0 {
		f.mu.Unlock()
		return
	}
	idle := make(chan struct{})
	f.idle = idle
	f.mu.Unlock()
	select {
	case <-idle:
	case <-time.After(timeout):
		f.mu.Lock()
		f.timedOut = f.n > 0
		f.mu.Unlock()
	}
}
