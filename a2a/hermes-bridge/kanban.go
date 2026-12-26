package hermesbridge

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"syscall"
	"time"

	lib "github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
	"github.com/gke-labs/kube-agents/a2a/lib/stepmsg"
)

const (
	kanbanPollInterval  = time.Second
	kanbanMaxEmptyPolls = 3
	// kanbanMaxQueryFailures bounds how many polls in a row may fail to read
	// the board before the turn stops waiting on its cards and ends with its
	// own text: a board that can't be read (a schema change, a corrupt file,
	// a session store that answers with an error) must not hold every turn
	// to its deadline.
	kanbanMaxQueryFailures      = 30
	kanbanOutOfTurnWindowSecs   = 7200
	kanbanTrackedRetentionSecs  = 2 * kanbanOutOfTurnWindowSecs
	maxTrackedKanbanEntries     = 2048
	cardAnswerSubstantiveChars  = 600
	cardSynthesisInputCap       = 120 << 10
	cardSynthesisTimeout        = 4 * time.Minute
	cardSynthesisTruncationNote = "\n\n[... further card results truncated for synthesis ...]"
	emptyCardOutputPlaceholder  = "(no output recorded)"
	silentSentinel              = "[SILENT]"
	kanbanQueryTimeout          = 5 * time.Second
	cardStepTitleCap            = 160
	maxSubtaskIDBytes           = 128
	maxSubtaskStatusBytes       = 64
	kanbanBlockedDeliveryPrefix = "blocked:"
	kanbanStatusBlocked         = "blocked"
	defaultResultChunkSize      = 256 << 10

	// The two statuses of a card that completed (kanbanCompletedPosted).
	kanbanStatusDone      = "done"
	kanbanStatusCompleted = "completed"
	// cardReportSeparator joins several cards' reports into one answer
	// (synthesizeCardAnswer, answerIsTheReports).
	cardReportSeparator = "\n\n"

	// kanbanCardsPath is the session-kv endpoint the card wait polls
	// (agents/platform/scripts/kanban_session_cards.py). The bridge used to
	// run that query itself, as a Python script against kanban.db on the
	// shared volume; the agent container, which owns the board, reads it now,
	// so the bridge image carries no interpreter and opens no database.
	kanbanCardsPath = "/v1/kanban/session-cards"
	// kanbanCardsMaxBytes bounds one answer read. Cards carry their whole
	// reports, so the bound is far above any board's and only stops a
	// response that never ends.
	kanbanCardsMaxBytes = 64 << 20
)

var (
	// errKanbanNoBoard is a poll's answer when there is no board to wait on:
	// the agent has not created kanban.db yet, or the bridge has no session
	// store to ask. A wait that starts on it ends at once with the turn's
	// own text.
	errKanbanNoBoard = errors.New("no kanban board to read")
	// errKanbanNoStore is errKanbanNoBoard for a bridge with no session
	// store to ask (no URL, or no bearer): the board may well exist, and
	// the bridge cannot read it. Logged once, since no turn says so.
	errKanbanNoStore = fmt.Errorf("%w: the bridge has no session-kv URL or key", errKanbanNoBoard)
	// errKanbanReadUnsupported is a poll's answer from an agent container
	// that predates kanbanCardsPath: a bridge rolled ahead of the agent
	// image. No later poll can do better, so the wait ends without counting
	// kanbanMaxQueryFailures out.
	errKanbanReadUnsupported = errors.New("the agent container's session store does not serve " + kanbanCardsPath)

	// kanbanCardsReader reads one poll. A variable so a test reads a fixture
	// board through the shipped query without a session-kv server.
	kanbanCardsReader = (*Bridge).readSessionKanbanCards
	// kanbanPollEvery is how often the card wait polls. A variable so a test
	// of the wait's failure accounting runs its polls in milliseconds.
	kanbanPollEvery = kanbanPollInterval
	kanbanNow       = time.Now
)

type kanbanTracker struct {
	mu                  sync.Mutex
	activeWaits         map[string]int
	deliveredIDs        map[string]int64
	deliveredOrder      []string
	canceledSessions    map[string]int64
	canceledOrder       []string
	consoleSessions     map[string]consoleSessionMeta
	consoleSessionOrder []string
}

type kanbanCardRow struct {
	ID              string `json:"id"`
	Title           string `json:"title"`
	Status          string `json:"status"`
	Assignee        string `json:"assignee"`
	SessionID       string `json:"session_id"`
	WorkerSessionID string `json:"worker_session_id"`
	Verdict         string `json:"verdict"`
	Result          string `json:"result"`
	Err             string `json:"err"`
	BlockPayload    string `json:"block_payload"`
	BlockEventID    int64  `json:"block_event_id,omitempty"`
}

// kanbanCardsRequest and kanbanCardsAnswer are kanbanCardsPath's bodies.
type kanbanCardsRequest struct {
	SessionID string   `json:"session_id"`
	Since     int64    `json:"since"`
	Tracked   []string `json:"tracked,omitempty"`
}

type kanbanCardsAnswer struct {
	// Board is false while the agent has no kanban.db yet.
	Board bool            `json:"board"`
	Cards []kanbanCardRow `json:"cards"`
}

type consoleSessionMeta struct {
	ContextID string
	Authority json.RawMessage
}

func pruneKanbanTimestampMap(m map[string]int64, order *[]string, cutoff int64) {
	for k, ts := range m {
		if ts < cutoff {
			delete(m, k)
		}
	}
	if len(*order) > 0 {
		kept := (*order)[:0]
		seen := make(map[string]bool, len(*order))
		for _, k := range *order {
			if _, ok := m[k]; ok && !seen[k] {
				kept = append(kept, k)
				seen[k] = true
			}
		}
		*order = kept
	}
	for len(m) > maxTrackedKanbanEntries {
		if len(*order) > 0 {
			oldest := (*order)[0]
			*order = (*order)[1:]
			delete(m, oldest)
			continue
		}
		var oldestKey string
		var oldestTS int64
		first := true
		for k, ts := range m {
			if first || ts < oldestTS || (ts == oldestTS && k < oldestKey) {
				oldestKey, oldestTS, first = k, ts, false
			}
		}
		if !first {
			delete(m, oldestKey)
		} else {
			break
		}
	}
}

func pruneKanbanBoundedMap[V any](m map[string]V, order *[]string) {
	if len(*order) > 0 {
		kept := (*order)[:0]
		seen := make(map[string]bool, len(*order))
		for _, k := range *order {
			if _, ok := m[k]; ok && !seen[k] {
				kept = append(kept, k)
				seen[k] = true
			}
		}
		*order = kept
	}
	for len(m) > maxTrackedKanbanEntries {
		if len(*order) > 0 {
			oldest := (*order)[0]
			*order = (*order)[1:]
			delete(m, oldest)
			continue
		}
		var oldestKey string
		first := true
		for k := range m {
			if first || k < oldestKey {
				oldestKey, first = k, false
			}
		}
		if !first {
			delete(m, oldestKey)
		} else {
			break
		}
	}
}

func (k *kanbanTracker) ensureMapsLocked() {
	if k.activeWaits == nil {
		k.activeWaits = make(map[string]int)
	}
	if k.deliveredIDs == nil {
		k.deliveredIDs = make(map[string]int64)
	}
	if k.canceledSessions == nil {
		k.canceledSessions = make(map[string]int64)
	}
	if k.consoleSessions == nil {
		k.consoleSessions = make(map[string]consoleSessionMeta)
	}
	cutoff := kanbanNow().Unix() - kanbanTrackedRetentionSecs
	pruneKanbanTimestampMap(k.deliveredIDs, &k.deliveredOrder, cutoff)
	pruneKanbanTimestampMap(k.canceledSessions, &k.canceledOrder, cutoff)
	pruneKanbanBoundedMap(k.consoleSessions, &k.consoleSessionOrder)
}

// cardStep is the step record one settled card stands for: the card's id,
// title, status and verdict, and none of its report. The report is text the
// card's worker wrote, which can repeat a value it read, and the step goes to
// TASKS; the bridge's own synthesis reads the report from kanban.db instead.
// A findings preview returns with a live channel that persists nothing
// (#4975).
func cardStep(c kanbanCardRow, settled, total int, parentTaskID string, act *activityState) stepmsg.Step {
	// The title is model-written too (the coordinator names the card when it
	// files it), so it passes the scrubber as a net, like an argument value.
	title := titleText(c.Title, runSeen(act))
	shortTitle := shortCardClusterOrTitle(title)
	if shortTitle == "" {
		shortTitle = c.ID
	}
	return stepmsg.Step{
		Kind:  stepmsg.KindSubtask,
		Title: capBytes(fmt.Sprintf("Specialist check %s: %s.", cardSettledWord(c.Status), shortTitle), maxStepTitleBytes),
		Subtask: &stepmsg.Subtask{
			ID:           capBytes(c.ID, maxSubtaskIDBytes),
			Title:        capBytes(capRunes(title, cardStepTitleCap), maxStepTitleBytes),
			Status:       capBytes(strings.ToLower(strings.TrimSpace(c.Status)), maxSubtaskStatusBytes),
			Verdict:      capBytes(inferKanbanCardVerdict(c), maxSubtaskStatusBytes),
			Settled:      settled,
			Total:        total,
			ParentTaskID: capBytes(parentTaskID, maxSubtaskIDBytes),
		},
	}
}

// markSessionCanceled records the session as canceled and stops its cards in
// the background, with no run to dedupe on.
func (b *Bridge) markSessionCanceled(sessionID string) {
	b.markRunCanceled(nil, sessionID)
}

// markRunCanceled records the session as canceled and, unless this run's
// card stop was already sent (run.cardStopSent), asks session-kv to stop the
// session's cards in the background. The dedupe is per run, not per session:
// a later turn on the same conversation, canceled before it reached its card
// wait, still stops the cards it filed (#5528).
func (b *Bridge) markRunCanceled(run *taskRun, sessionID string) {
	if sessionID == "" {
		return
	}
	b.kanban.mu.Lock()
	b.kanban.ensureMapsLocked()
	if _, seen := b.kanban.canceledSessions[sessionID]; !seen {
		b.kanban.canceledOrder = append(b.kanban.canceledOrder, sessionID)
	}
	b.kanban.canceledSessions[sessionID] = kanbanNow().Unix()
	pruneKanbanTimestampMap(b.kanban.canceledSessions, &b.kanban.canceledOrder, kanbanNow().Unix()-kanbanTrackedRetentionSecs)
	b.kanban.mu.Unlock()

	if run != nil && !run.cardStopSent.CompareAndSwap(false, true) {
		return
	}
	go b.abortCanceledSessionKanbanCards(sessionID)
}

func (b *Bridge) abortCanceledSessionKanbanCards(sessionID string) {
	_, _ = b.stopSessionCards(sessionID)
}

// Why a cancel's card stop has no answer, as the canceled terminal says it.
const (
	cardStopNoRoute       = "no route to session-kv"
	cardStopShuttingDown  = "the bridge is shutting down"
	cardStopUnreachable   = "session-kv could not be reached"
	cardStopTimedOutFmt   = "session-kv did not answer in %s"
	cardStopRefusedFmt    = "session-kv refused it (HTTP %d)"
	cardStopUnreadableWhy = "session-kv's answer was unreadable"
)

// stopSessionCards asks session-kv to stop the session's cards and returns
// its answer, or, with no answer, why: the canceled terminal of a turn that
// held for its cards says one or the other (finalizeWaitCanceled). Every
// outcome is also logged.
func (b *Bridge) stopSessionCards(sessionID string) (*cardStopResponse, string) {
	if sessionID == "" || b.cfg.RouteURL == "" {
		return nil, cardStopNoRoute
	}
	if b.closing.Load() {
		return nil, cardStopShuttingDown
	}
	logger := b.cfg.Logger
	if logger == nil {
		logger = slog.Default()
	}
	route := b.recordedRoute(sessionID)
	contextID := strings.TrimSpace(route.ContextID)
	// Only a chat route's conversation is the key the gateway's card-stop
	// control sends (postCardStop, through routeFor). An identity-only route
	// (Platform empty: a Google-token A2A door's, kept for memory isolation)
	// carries an a2a: key the control never sends, so it falls back to
	// routeForWith below, as the control does, and the two stops share
	// session-kv's single flight.
	var conversation string
	if route.Platform != "" {
		conversation = strings.TrimSpace(route.Conversation)
	}

	b.kanban.mu.Lock()
	meta := b.kanban.consoleSessions[sessionID]
	b.kanban.mu.Unlock()

	if contextID == "" {
		contextID = strings.TrimSpace(meta.ContextID)
	}
	if contextID == "" {
		contextID = strings.TrimPrefix(sessionID, apiSessionIDPrefix)
	}
	if conversation == "" && len(meta.Authority) > 0 {
		if r, err := routeForWith(&lib.Envelope{ContextID: contextID, Authority: meta.Authority}, b.cfg.InjectRoute); err == nil {
			conversation = r.Conversation
		}
	}

	raw, err := json.Marshal(cardStopRequest{
		ContextID:    contextID,
		Conversation: conversation,
	})
	if err != nil {
		return nil, cardStopUnreadableWhy
	}
	parent := b.stopping
	if parent == nil {
		parent = context.Background()
	}
	timeout := b.cfg.CardStopTimeout
	if timeout <= 0 {
		timeout = DefaultCardStopTimeout
	}
	ctx, cancel := context.WithTimeout(parent, timeout)
	defer cancel()

	target := strings.TrimRight(b.cfg.RouteURL, "/") + fmt.Sprintf(cardStopPathFormat, url.PathEscape(sessionID))
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, target, bytes.NewReader(raw))
	if err != nil {
		return nil, cardStopUnreachable
	}
	req.Header.Set("Content-Type", "application/json")
	if key := strings.TrimSpace(b.cfg.RouteKey); key != "" {
		req.Header.Set("Authorization", "Bearer "+key)
	}
	client := b.routeClient
	if client == nil {
		client = http.DefaultClient
	}
	resp, err := client.Do(req)
	if err != nil {
		switch {
		case b.closing.Load(): // a shutdown ends the request; that is not a failure to report
			return nil, cardStopShuttingDown
		case ctx.Err() == context.DeadlineExceeded:
			logger.Warn("cancel's card stop: session-kv did not answer in time", "session", sessionID, "timeout", timeout)
			return nil, fmt.Sprintf(cardStopTimedOutFmt, timeout)
		}
		logger.Warn("cancel's card stop did not reach session-kv", "session", sessionID, "err", err)
		return nil, cardStopUnreachable
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, cardStopResponseCap+1))
	if err != nil {
		logger.Warn("cancel's card stop: reading session-kv's answer failed", "session", sessionID, "err", err)
		if b.closing.Load() {
			return nil, cardStopShuttingDown
		}
		return nil, cardStopUnreadableWhy
	}
	if resp.StatusCode != http.StatusOK {
		logger.Warn("cancel's card stop refused by session-kv", "session", sessionID,
			"status", resp.StatusCode, "body", strings.TrimSpace(tail(string(data), routeErrorTailBytes)))
		return nil, fmt.Sprintf(cardStopRefusedFmt, resp.StatusCode)
	}
	var answer cardStopResponse
	if len(data) > cardStopResponseCap || json.Unmarshal(data, &answer) != nil {
		logger.Warn("cancel's card stop: session-kv's answer is unreadable", "session", sessionID, "bytes", len(data))
		return nil, cardStopUnreadableWhy
	}
	// A card a worker may still start for (unresolved) or an archive still
	// running (pending) is logged here, and, for a turn that held for its
	// cards, also said in the canceled terminal.
	b.logCardStopAnswer("cancel's cards stopped", "", sessionID, &answer)
	return &answer, ""
}

// finalizeWaitCanceled ends a run whose cancel landed during the in-turn
// card wait. When the run filed cards and its card stop wasn't sent yet, it
// asks session-kv synchronously and writes the canceled terminal with the
// answer: "canceled; stopped N cards…" and the CardStop part the card-stop
// control's answer carries, or why there is no answer. A2A terminals are
// final, so the result has to ride the terminal itself (#5528). The hold is
// bounded by CardStopTimeout and ends at once on shutdown. Anything else
// (no cancel, no cards, a stop already sent) ends as finalizeAPIError does.
func (b *Bridge) finalizeWaitCanceled(run *taskRun, taskCtx context.Context, err error, turn int, sessionID string, filedCards bool) {
	if !run.canceled.Load() || !filedCards || !run.cardStopSent.CompareAndSwap(false, true) {
		b.finalizeAPIError(run, taskCtx, err, turn)
		return
	}
	answer, why := b.stopSessionCards(sessionID)
	text, data := canceledCardStopResult(answer, why, run.act.Load())
	b.finalizeData(run, lib.StateCanceled, "reason: canceled-by-request", text, data)
}

// canceledCardStopResult is the canceled terminal's result for a turn that
// held for its cards: the card-stop text and CardStop part when session-kv
// answered, else a text saying the stop was not confirmed and why.
func canceledCardStopResult(answer *cardStopResponse, why string, act *activityState) (string, []byte) {
	if answer == nil {
		return "canceled; the card stop was not confirmed (" + why + ")", nil
	}
	text := "canceled; " + cardStopText(answer)
	part, err := lib.CardStopPart(lib.CardStop{CardStopResult: cardStopResult(answer, act)})
	if err != nil {
		return text, nil
	}
	return text, part.Data
}

func (b *Bridge) rememberConsoleSession(sessionID string, origin *lib.Envelope) {
	if sessionID == "" || origin == nil {
		return
	}
	b.kanban.mu.Lock()
	defer b.kanban.mu.Unlock()
	b.kanban.ensureMapsLocked()
	if _, exists := b.kanban.consoleSessions[sessionID]; !exists {
		b.kanban.consoleSessionOrder = append(b.kanban.consoleSessionOrder, sessionID)
	}
	b.kanban.consoleSessions[sessionID] = consoleSessionMeta{
		ContextID: origin.ContextID,
		Authority: append(json.RawMessage(nil), origin.Authority...),
	}
	pruneKanbanBoundedMap(b.kanban.consoleSessions, &b.kanban.consoleSessionOrder)
}

func (b *Bridge) beginKanbanWait(sessionID string) {
	b.kanban.mu.Lock()
	defer b.kanban.mu.Unlock()
	b.kanban.ensureMapsLocked()
	if b.kanban.activeWaits[sessionID] == 0 {
		delete(b.kanban.canceledSessions, sessionID)
	}
	b.kanban.activeWaits[sessionID]++
}

func (b *Bridge) endKanbanWait(sessionID string) {
	b.kanban.mu.Lock()
	defer b.kanban.mu.Unlock()
	if b.kanban.activeWaits[sessionID] > 0 {
		b.kanban.activeWaits[sessionID]--
		if b.kanban.activeWaits[sessionID] == 0 {
			delete(b.kanban.activeWaits, sessionID)
		}
	}
}

func (b *Bridge) isSessionCanceled(sessionID string) bool {
	b.kanban.mu.Lock()
	defer b.kanban.mu.Unlock()
	b.kanban.ensureMapsLocked()
	_, canceled := b.kanban.canceledSessions[sessionID]
	return canceled
}

func (b *Bridge) hasActiveKanbanWait(sessionID string) bool {
	b.kanban.mu.Lock()
	defer b.kanban.mu.Unlock()
	return b.kanban.activeWaits[sessionID] > 0
}

func (b *Bridge) markKanbanCardDeliveredForStatus(cardID, status string, blockEventID ...int64) {
	key := kanbanDeliveryKey(cardID, status, blockEventID...)
	if key == "" {
		return
	}
	b.kanban.mu.Lock()
	defer b.kanban.mu.Unlock()
	b.kanban.ensureMapsLocked()
	now := kanbanNow().Unix()
	if _, exists := b.kanban.deliveredIDs[key]; !exists {
		b.kanban.deliveredOrder = append(b.kanban.deliveredOrder, key)
	}
	b.kanban.deliveredIDs[key] = now
	pruneKanbanTimestampMap(b.kanban.deliveredIDs, &b.kanban.deliveredOrder, now-kanbanTrackedRetentionSecs)
}

func (b *Bridge) clearBlockedKanbanCardDelivery(cardID string) {
	if cardID == "" {
		return
	}
	key := kanbanBlockedDeliveryPrefix + cardID
	b.kanban.mu.Lock()
	defer b.kanban.mu.Unlock()
	b.kanban.ensureMapsLocked()
	delete(b.kanban.deliveredIDs, key)
}

func (b *Bridge) isKanbanCardDeliveredForStatus(cardID, status string, blockEventID ...int64) bool {
	if cardID == "" {
		return false
	}
	key := kanbanDeliveryKey(cardID, status, blockEventID...)
	b.kanban.mu.Lock()
	defer b.kanban.mu.Unlock()
	b.kanban.ensureMapsLocked()
	if _, terminalDelivered := b.kanban.deliveredIDs[cardID]; terminalDelivered {
		return true
	}
	_, delivered := b.kanban.deliveredIDs[key]
	return delivered
}

func hasQueuedSteer(run *taskRun) bool {
	run.mu.Lock()
	defer run.mu.Unlock()
	return run.state == stateRunning && len(run.steers) > 0
}

func isKanbanStatusBlocked(status string) bool {
	return strings.EqualFold(strings.TrimSpace(status), kanbanStatusBlocked)
}

func isKanbanStatusTerminal(status string) bool {
	switch strings.ToLower(strings.TrimSpace(status)) {
	case "done", "archived", "completed", "failed", "gave_up", "canceled", "cancelled":
		return true
	default:
		return false
	}
}

func isKanbanStatusSettled(status string) bool {
	return isKanbanStatusBlocked(status) || isKanbanStatusTerminal(status)
}

func kanbanDeliveryKey(cardID, status string, blockEventID ...int64) string {
	if cardID == "" {
		return ""
	}
	if isKanbanStatusBlocked(status) {
		if len(blockEventID) > 0 && blockEventID[0] > 0 {
			return fmt.Sprintf("%s%s:%d", kanbanBlockedDeliveryPrefix, cardID, blockEventID[0])
		}
		return kanbanBlockedDeliveryPrefix + cardID
	}
	return cardID
}

// knownKanbanVerdicts are the verdict words a subtask step may carry. The
// card's verdict comes from task_runs.metadata, a dict the worker's model
// writes when it completes the card, so it is free text: anything outside
// this set is replaced by the card's status (kanban's own column), since the
// step goes to TASKS.
var knownKanbanVerdicts = map[string]bool{
	"pass": true, "passed": true, "ok": true, "success": true, "succeeded": true, "healthy": true,
	"fail": true, "failed": true, "failure": true, "unhealthy": true, "degraded": true, "critical": true,
	"warn": true, "warning": true, "error": true, "unknown": true, "inconclusive": true,
	"blocked": true, "done": true, "completed": true, "skipped": true, "canceled": true, "cancelled": true,
}

func inferKanbanCardVerdict(c kanbanCardRow) string {
	if v := strings.ToLower(strings.TrimSpace(c.Verdict)); knownKanbanVerdicts[v] {
		return v
	}
	if st := strings.ToLower(strings.TrimSpace(c.Status)); st != "" {
		return st
	}
	return "completed"
}

// cardAnswerText is what of a settled card may stand in a task's answer when
// no synthesis turn rewrites it (one card, or a failed synthesis): a blocked
// card's question, which the user has to answer; a completed card's report,
// which is the answer the user asked for; and for any other end, a line
// naming the card and how it ended. Its error text is the debugging switch's
// to add (BRIDGE_DEBUG_ERROR_TEXT), as for a tool call's.
func cardAnswerText(c kanbanCardRow, act *activityState) string {
	st := strings.ToLower(strings.TrimSpace(c.Status))
	switch {
	case isKanbanStatusBlocked(st):
		if q := blockedCardQuestion(c); q != "" {
			return q
		}
	case kanbanStatusSucceeded(st):
		if res := strings.TrimSpace(c.Result); res != "" {
			return res
		}
	case debugErrorTextOn():
		// As on an activity entry: the error's first line (else the run's),
		// scrubbed and capped.
		text := strings.TrimSpace(c.Err)
		if text == "" {
			text = strings.TrimSpace(formatKanbanCardOutput(c))
		}
		if out := oneLinePreview(answerscrub.ScrubInline(text), debugErrorTextCap); out != "" {
			return out
		}
	}
	title := shortCardClusterOrTitle(titleTextScrubbed(c.Title, runSeen(act)))
	if title == "" {
		return fmt.Sprintf("Kanban card `%s` finished with status `%s`.", c.ID, st)
	}
	return fmt.Sprintf("Kanban card `%s` (%s) finished with status `%s`.", c.ID, title, st)
}

// blockedCardQuestion is what a blocked card asks the user, from its block
// payload's question, reason, message or summary (not its error), or "".
func blockedCardQuestion(c kanbanCardRow) string {
	bp := strings.TrimSpace(c.BlockPayload)
	if bp == "" {
		return ""
	}
	var parsed map[string]any
	if json.Unmarshal([]byte(bp), &parsed) != nil {
		return bp // a plain-text payload is the question itself
	}
	for _, k := range []string{"question", "reason", "message", "summary"} {
		if v, ok := parsed[k].(string); ok && strings.TrimSpace(v) != "" {
			return strings.TrimSpace(v)
		}
	}
	return ""
}

// kanbanStatusSucceeded reports whether a card's status is a successful end.
// cardSettledWord is the one word a settled card's step title gives its end,
// so a blocked or failed card is not announced as a completed check.
func cardSettledWord(status string) string {
	switch st := strings.ToLower(strings.TrimSpace(status)); {
	case kanbanStatusSucceeded(st):
		return "completed"
	case isKanbanStatusBlocked(st):
		return "blocked"
	case st == "canceled" || st == "cancelled":
		return "canceled"
	case st == "failed" || st == "gave_up":
		return "failed"
	default:
		return "settled"
	}
}

func kanbanStatusSucceeded(status string) bool {
	switch strings.ToLower(strings.TrimSpace(status)) {
	case "done", "completed", "archived":
		return true
	}
	return false
}

func formatKanbanCardOutput(c kanbanCardRow) string {
	if isKanbanStatusBlocked(c.Status) {
		if bp := strings.TrimSpace(c.BlockPayload); bp != "" {
			var parsed map[string]any
			if json.Unmarshal([]byte(bp), &parsed) == nil {
				for _, k := range []string{"question", "reason", "message", "summary", "error"} {
					if v, ok := parsed[k].(string); ok && strings.TrimSpace(v) != "" {
						return strings.TrimSpace(v)
					}
				}
			}
			return bp
		}
	}
	if res := strings.TrimSpace(c.Result); res != "" {
		return res
	}
	if !isKanbanStatusBlocked(c.Status) {
		if errText := strings.TrimSpace(c.Err); errText != "" {
			return errText
		}
	}
	if bp := strings.TrimSpace(c.BlockPayload); bp != "" {
		var parsed map[string]any
		if json.Unmarshal([]byte(bp), &parsed) == nil {
			for _, k := range []string{"question", "reason", "message", "summary", "error"} {
				if v, ok := parsed[k].(string); ok && strings.TrimSpace(v) != "" {
					return strings.TrimSpace(v)
				}
			}
			if errText := strings.TrimSpace(c.Err); errText != "" {
				return errText
			}
		}
	}
	return strings.TrimSpace(c.Err)
}

// readSessionKanbanCards is one poll of the card wait: the cards sessionID
// filed or touched since sinceUnix, and the tracked ones whatever their age,
// asked of the session-kv server in the agent container under the bearer the
// bridge's other session-kv calls carry. One attempt, bounded by
// kanbanQueryTimeout: the wait polls again a second later, and a retry here
// would hold the wait's own checks (a queued follow-up, a shutdown) behind it.
func (b *Bridge) readSessionKanbanCards(ctx context.Context, sessionID string, sinceUnix int64, trackedIDs []string) ([]kanbanCardRow, error) {
	if b.cfg.RouteURL == "" || strings.TrimSpace(b.cfg.RouteKey) == "" {
		// The read of kanban.db this replaced needed no key, so a sidecar
		// declared without one waited on its cards and now does not. No
		// turn fails for it, so say it once, at a level that is read.
		b.kanbanNoStoreLogged.Do(func() {
			b.cfg.Logger.Error("the card wait is off: the bridge has no session-kv URL or key to read the kanban board with, so a console, MCP or A2A-door turn ends with its own text without waiting on the cards it filed. Set "+RouteKeyEnv+" on the bridge to the agent container's, and leave BRIDGE_ROUTE_URL at the session-kv listener",
				"key_env", RouteKeyEnv, "url", b.cfg.RouteURL, "default_url", DefaultRouteURL)
		})
		return nil, errKanbanNoStore
	}
	body, err := json.Marshal(kanbanCardsRequest{SessionID: sessionID, Since: sinceUnix, Tracked: trackedIDs})
	if err != nil {
		return nil, err
	}
	qCtx, cancel := context.WithTimeout(ctx, kanbanQueryTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(qCtx, http.MethodPost, strings.TrimRight(b.cfg.RouteURL, "/")+kanbanCardsPath, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+b.cfg.RouteKey)
	resp, err := b.routeClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if b.storeDown.Swap(false) {
		b.cfg.Logger.Info("the session store is answering again")
	}
	switch {
	case resp.StatusCode == http.StatusNotFound || resp.StatusCode == http.StatusMethodNotAllowed:
		return nil, errKanbanReadUnsupported
	case resp.StatusCode < 200 || resp.StatusCode > 299:
		// The server's detail names the cause (a corrupt file, a schema
		// change); the status alone does not.
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, apiBodyTailBytes))
		return nil, fmt.Errorf("HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, kanbanCardsMaxBytes+1))
	if err != nil {
		return nil, err
	}
	if len(raw) > kanbanCardsMaxBytes {
		return nil, fmt.Errorf("the session's cards are over %d bytes", kanbanCardsMaxBytes)
	}
	var answer kanbanCardsAnswer
	if err := json.Unmarshal(raw, &answer); err != nil {
		return nil, err
	}
	if !answer.Board {
		return nil, errKanbanNoBoard
	}
	return answer.Cards, nil
}

// refusedPoll is what the card wait does with a poll the session store
// refused (refusedStorePoll).
type refusedPoll int

const (
	// refusedEndsWait: nothing to wait for, or no way to know; the turn ends
	// with its own text now.
	refusedEndsWait refusedPoll = iota
	// refusedTolerated: the agent container is restarting; the poll is not
	// a failed read and the wait goes on.
	refusedTolerated
	// refusedCounted: a failed read like any other, against
	// kanbanMaxQueryFailures.
	refusedCounted
)

// refusedStorePoll decides a poll the session store refused, by the two
// facts that tell the cases apart.
//
// Whether the turn filed cards (filed). A turn that filed none has nothing
// on the board to wait for, and the read of kanban.db this poll replaced
// would have found none and returned at once: it ends now, whatever the
// store's state, rather than hold a finished answer on a store that cannot
// tell it so.
//
// Whether the API server refuses too, storeDo's test for the same question
// (apiServerRefusing). Both refusing is the agent container restarting: the
// store is coming back, and the cards' workers with it, so the refusals are
// tolerated for Config.CardWaitStoreRestart from the first in a row (since),
// and counted after it. The store refusing alone is its process gone while
// the container runs on: nothing restarts it, so no window is given. It is
// marked down on the bridge (storeDown, which storeDo reads and sets too),
// logged once at that change and not per turn, and the refusals are counted:
// a turn that filed cards gets kanbanMaxQueryFailures polls, half a minute,
// for the store to answer again, then ends with its own text and its cards
// still marked pending.
func (b *Bridge) refusedStorePoll(since *time.Time, filed bool) refusedPoll {
	restarting := b.apiServerRefusing()
	if restarting {
		// As storeDo: a store marked down whose container is now restarting
		// is coming back, not dead.
		b.storeDown.Store(false)
	} else if !b.storeDown.Swap(true) {
		b.cfg.Logger.Warn("the session store refuses connections while the agent's API server answers: its process is gone and the container is not restarting. Card waits end early and other session-store requests try once, until it answers again")
	}
	if !filed {
		return refusedEndsWait
	}
	if restarting && b.storeRestartTolerated(since) {
		return refusedTolerated
	}
	return refusedCounted
}

// storeRestartTolerated reports whether a refused poll is still inside the
// window a restarting agent container is given (Config.CardWaitStoreRestart,
// from the first refusal in a row, which it records in since), logging the
// first. Past the window the refusals count against kanbanMaxQueryFailures
// like any other failed poll, and the turn then ends with its own text.
func (b *Bridge) storeRestartTolerated(since *time.Time) bool {
	if since.IsZero() {
		*since = time.Now()
		b.cfg.Logger.Info("the session store refuses connections and so does the agent's API server: the agent container is restarting. Still waiting on the turn's cards",
			"window", b.cfg.CardWaitStoreRestart)
	}
	return time.Since(*since) < b.cfg.CardWaitStoreRestart
}

// waitForKanbanCards holds a console, MCP or A2A door turn's answer, or a
// session's single delegated child's (#8909), while the
// session's cards run, and returns the answer to send. settled says a board
// read found none of the session's cards left running: every card the wait
// saw settled, or there was none to see. A wait that ended any other way (no
// board, an unreadable or refusing store, a queued follow-up, a shutdown, the
// deadline) leaves settled false, whatever cardsFiled reads. false for ok
// means the task is final.
func (b *Bridge) waitForKanbanCards(run *taskRun, taskCtx context.Context, act *activityState, sessionID string, turnStartUnix int64, turn int, ackText string) (text string, settled bool, ok bool) {
	if run != nil {
		run.cardsAnswered.Store(false)
	}
	var trackedIDs []string
	turnFiledCards := act != nil && act.cardsFiled.Load()
	b.beginKanbanWait(sessionID)
	filedCards := func() bool {
		return turnFiledCards || (act != nil && act.cardsFiled.Load()) || len(trackedIDs) > 0
	}
	// A cancel that ends the wait holds the terminal for the card stop's
	// answer (finalizeWaitCanceled); the defer below then finds the run's
	// stop already sent.
	endCanceled := func(err error) {
		b.finalizeWaitCanceled(run, taskCtx, err, turn, sessionID, filedCards())
	}
	defer func() {
		if run != nil && run.canceled.Load() && filedCards() {
			b.markRunCanceled(run, sessionID)
		}
		b.endKanbanWait(sessionID)
	}()

	// The first poll, made before the wait holds anything: with no board to
	// read there are no cards, and the turn ends with its own text.
	cards, err := kanbanCardsReader(b, taskCtx, sessionID, turnStartUnix, trackedIDs)
	if errors.Is(err, errKanbanNoBoard) {
		return ackText, false, true
	}

	run.mu.Lock()
	if run.state != stateRunning {
		run.mu.Unlock()
		return "", false, false
	}
	// The turn's answer is finished and stays held while its cards run, so a
	// shutdown leaves the run to this worker (shutdownTasks), which sees
	// closing at its next poll and ends the task with that answer.
	run.mu.Unlock()

	// waitEnded decides a wait whose taskCtx ended: a cancel ends it as
	// finalizeAPIError does (completed, with the answer, when no card was
	// filed), and the deadline keeps the finished answer rather than failing
	// a turn whose own work is done.
	waitEnded := func() (keepAnswer bool) {
		if run.canceled.Load() && !b.closing.Load() && !run.deadlineHit.Load() {
			return !turnFiledCards && (act == nil || !act.cardsFiled.Load()) && len(trackedIDs) == 0
		}
		if run.canceled.Load() {
			return false
		}
		b.cfg.Logger.Warn("the task's deadline or a shutdown ended the wait on its cards; the turn ends with its own answer", "task", run.origin.TaskID)
		return true
	}

	if act != nil {
		act.inTurn.Store(false)
		act.waitingCard.Store(true)
		defer func() {
			act.waitingCard.Store(false)
			act.inTurn.Store(true)
		}()
	}

	trackedSet := make(map[string]bool)
	sawUnsettled := false
	emptyPolls := 0
	queryFailures := 0
	// refusedSince is when the session store began refusing connections, zero
	// while it answers.
	var refusedSince time.Time
	firstPoll := true
	ticker := time.NewTicker(kanbanPollEvery)
	defer ticker.Stop()

poll:
	for {
		if act != nil && act.cardsFiled.Load() {
			turnFiledCards = true
		}
		if !firstPoll {
			cards, err = kanbanCardsReader(b, taskCtx, sessionID, turnStartUnix, trackedIDs)
		}
		firstPoll = false
		// A poll the store refused, while the task is still wanted, is
		// decided once here (refusedStorePoll) and acted on below.
		refused := errors.Is(err, syscall.ECONNREFUSED) && taskCtx.Err() == nil
		var onRefused refusedPoll
		if refused {
			onRefused = b.refusedStorePoll(&refusedSince, filedCards())
		} else {
			refusedSince = time.Time{}
		}
		if err == nil {
			queryFailures = 0
			var relevant []kanbanCardRow
			for _, c := range cards {
				if !isKanbanStatusBlocked(c.Status) {
					b.clearBlockedKanbanCardDelivery(c.ID)
				}
				if isKanbanStatusSettled(c.Status) && !trackedSet[c.ID] && b.isKanbanCardDeliveredForStatus(c.ID, c.Status, c.BlockEventID) {
					continue
				}
				if !trackedSet[c.ID] {
					trackedSet[c.ID] = true
					trackedIDs = append(trackedIDs, c.ID)
				}
				relevant = append(relevant, c)
			}
			if len(relevant) == 0 {
				if act == nil || !act.cardsFiled.Load() {
					settled = true
					break
				}
				emptyPolls++
				if emptyPolls >= kanbanMaxEmptyPolls {
					break
				}
			} else {
				settledCount := 0
				for _, c := range relevant {
					if act != nil {
						act.SyncKanbanCard(c.ID, c.Title, c.WorkerSessionID)
					}
					if isKanbanStatusSettled(c.Status) {
						settledCount++
					}
				}
				totalCount := len(relevant)
				if settledCount < totalCount {
					sawUnsettled = true
				}
				for _, c := range relevant {
					if !isKanbanStatusSettled(c.Status) || (act != nil && !act.markCardSettledReported(kanbanDeliveryKey(c.ID, c.Status, c.BlockEventID))) {
						continue
					}
					st := cardStep(c, settledCount, totalCount, "", act)
					progText := fmt.Sprintf("Kanban specialist checks: %d/%d settled (%d running) — latest: %s (%s)",
						settledCount, totalCount, totalCount-settledCount, st.Subtask.Title, st.Subtask.Verdict)
					func() {
						run.mu.Lock()
						defer run.mu.Unlock()
						if act != nil {
							b.publishSteps(run, act, []stepmsg.Step{st})
							if run.state == stateRunning && act.heartbeatUnderBudget() {
								b.publishProgress(run, progText)
							}
						}
					}()
				}

				if settledCount == totalCount {
					settled = true
					var parts []string
					for _, c := range relevant {
						b.markKanbanCardDeliveredForStatus(c.ID, c.Status, c.BlockEventID)
						if out := cardAnswerText(c, act); out != "" {
							parts = append(parts, out)
						}
					}
					if len(parts) > 0 {
						synthAck := ""
						if turnFiledCards && !sawUnsettled {
							synthAck = ackText
						}
						func() {
							run.mu.Lock()
							defer run.mu.Unlock()
							// Only a synthesis that runs is announced: one card, or
							// an answer of the turn's own, stands in as it is.
							if act != nil && cardSynthesisRuns(run, turn, synthAck, relevant) {
								b.publishSteps(run, act, []stepmsg.Step{{
									Kind:    stepmsg.KindSynthesis,
									Title:   fmt.Sprintf("Synthesizing findings across %d specialist card(s).", len(relevant)),
									Thought: "Combining specialist reports into unified fleet response.",
								}})
							}
						}()
						if !turnFiledCards {
							cardReport := b.synthesizeCardAnswer(run, taskCtx, sessionID, turn, "", relevant, parts)
							if act != nil {
								act.cardsFiled.Store(false)
							}
							// A deadline or a shutdown during the synthesis keeps
							// the answers in hand (the joined reports when the
							// synthesis did not finish); a cancel ends canceled.
							if taskCtx.Err() != nil && run.canceled.Load() {
								endCanceled(taskCtx.Err())
								return "", false, false
							}
							if trimmedAck := strings.TrimSpace(ackText); trimmedAck != "" && !isSilentAnswer(trimmedAck) {
								if trimmedReport := strings.TrimSpace(cardReport); trimmedReport != "" {
									ackText = trimmedAck + "\n\n" + trimmedReport
								} else {
									ackText = trimmedAck
								}
							} else {
								ackText = cardReport
							}
						} else {
							ackText = b.synthesizeCardAnswer(run, taskCtx, sessionID, turn, synthAck, relevant, parts)
							if act != nil {
								act.cardsFiled.Store(false)
							}
							if taskCtx.Err() != nil && run.canceled.Load() {
								endCanceled(taskCtx.Err())
								return "", false, false
							}
						}
						run.cardsAnswered.Store(answerIsTheReports(ackText, parts) && cardsReportPosted(relevant))
					} else if act != nil {
						act.cardsFiled.Store(false)
					}
					break
				}
			}
		} else if taskCtx.Err() != nil {
			if waitEnded() {
				break
			}
			endCanceled(taskCtx.Err())
			return "", false, false
		} else if errors.Is(err, errKanbanNoBoard) {
			// No board, learned on a later poll because the first one failed:
			// the same answer as on the first, and as ordinary. Nothing to
			// wait on, nothing to log.
			break
		} else if errors.Is(err, errKanbanReadUnsupported) {
			b.cfg.Logger.Error("the agent container is older than this bridge and cannot answer the card wait; the turn ends without waiting on its cards. Upgrade the agent image to the bridge's release",
				"task", run.origin.TaskID, "err", err)
			break
		} else if refused && onRefused == refusedEndsWait {
			break
		} else if refused && onRefused == refusedTolerated {
			// The agent container is restarting, and the session store with
			// it. The cards' workers restart with that container, so the
			// wait goes on, for as long as that container is allowed to take
			// to start (Config.CardWaitStoreRestart): the read of kanban.db
			// this replaced went on through a restart of any length.
		} else {
			queryFailures++
			if queryFailures == 1 {
				b.cfg.Logger.Warn("can't read the kanban board; still waiting on the turn's cards", "task", run.origin.TaskID, "err", err)
			}
			if queryFailures >= kanbanMaxQueryFailures {
				b.cfg.Logger.Error("the kanban board stayed unreadable; the turn ends without waiting on its cards",
					"task", run.origin.TaskID, "failures", queryFailures, "err", err)
				break
			}
		}

		if hasQueuedSteer(run) {
			if sawUnsettled && act != nil {
				act.cardsFiled.Store(true)
			}
			break
		}

		if b.closing.Load() && !run.canceled.Load() {
			b.cfg.Logger.Warn("shutdown ended the wait on the turn's cards; the turn ends with its own answer", "task", run.origin.TaskID)
			break
		}

		select {
		case <-taskCtx.Done():
			if waitEnded() {
				break poll
			}
			endCanceled(taskCtx.Err())
			return "", false, false
		case <-ticker.C:
		}
	}

	run.mu.Lock()
	defer run.mu.Unlock()
	if run.state != stateRunning {
		return "", false, false
	}
	run.answerHeld = true
	return ackText, settled, true
}

// answerIsTheReports reports whether a card wait's answer is literally its
// cards' reports, joined as synthesizeCardAnswer joins them: one card's, or
// several cards' when the synthesis turn failed or was silent. Any other
// answer is text the cards' posts into the conversation do not carry: a
// synthesis, the turn's own text standing in for its cards or kept before
// them, or a join the synthesis cap truncated.
func answerIsTheReports(answer string, parts []string) bool {
	return strings.TrimSpace(answer) == strings.TrimSpace(strings.Join(parts, cardReportSeparator))
}

// cardsReportPosted reports whether the kanban notifier posts every one of
// these settled cards' reports into the conversation: each card completed
// (done or completed) with a result, whose completed event the notifier
// always posts. Any other end is not posted, or not reliably: archived and
// canceled raise no posted event, and a blocked, crashed, timed-out or
// given-up card's line can be held for its creator's wake, whose reply on a
// conversation route reaches no thread. An archived card is left out though
// it reads as succeeded: archiving raises no posted event of its own.
func cardsReportPosted(cards []kanbanCardRow) bool {
	if len(cards) == 0 {
		return false
	}
	for _, c := range cards {
		if !kanbanCompletedPosted(c.Status) || strings.TrimSpace(c.Result) == "" {
			return false
		}
	}
	return true
}

// kanbanCompletedPosted reports whether status is a completed card's, the
// end the notifier posts as its report.
func kanbanCompletedPosted(status string) bool {
	switch strings.ToLower(strings.TrimSpace(status)) {
	case kanbanStatusDone, kanbanStatusCompleted:
		return true
	}
	return false
}

// cardSynthesisRuns reports whether synthesizeCardAnswer will run a
// synthesis turn for these cards, rather than answer with the turn's own
// answer or a single card's.
func cardSynthesisRuns(run *taskRun, turn int, ackText string, cards []kanbanCardRow) bool {
	return len(cards) > 1 && !answersWithAck(run, turn, ackText)
}

// answersWithAck reports whether a substantive answer of the turn's own
// stands in for its cards.
func answersWithAck(run *taskRun, turn int, ackText string) bool {
	trimmedAck := strings.TrimSpace(ackText)
	return !cardsCarriedOver(run, turn, trimmedAck) && len(trimmedAck) >= cardAnswerSubstantiveChars && !isSilentAnswer(ackText)
}

func cardsCarriedOver(run *taskRun, turn int, trimmedAck string) bool {
	return turn > 1 && trimmedAck != "" && !isSilentAnswer(trimmedAck) &&
		(run == nil || run.act.Load() == nil || !run.act.Load().cardsFiled.Load())
}

func (b *Bridge) synthesizeCardAnswer(run *taskRun, taskCtx context.Context, sessionID string, turn int, ackText string, cards []kanbanCardRow, parts []string) string {
	joined := strings.Join(parts, cardReportSeparator)
	trimmedAck := strings.TrimSpace(ackText)
	carriedOver := cardsCarriedOver(run, turn, trimmedAck)

	if answersWithAck(run, turn, ackText) {
		return ackText
	}
	if len(cards) == 1 {
		if carriedOver && joined != "" {
			return trimmedAck + "\n\n" + joined
		}
		return joined
	}
	if len(joined) > cardSynthesisInputCap {
		joined = capBytes(joined, cardSynthesisInputCap) + cardSynthesisTruncationNote
	}
	var sb strings.Builder
	fmt.Fprintf(&sb, "All %d specialist card(s) you filed for this request have now completed. Their results are below. ", len(cards))
	sb.WriteString("IMPORTANT: this conversation has no chat thread, so the gateway has NOT posted these results anywhere; ")
	sb.WriteString("the user has seen nothing yet and your reply is the only answer they will get. [SILENT] is therefore not an ")
	sb.WriteString("acceptable reply here. ")
	sb.WriteString("Write the final answer to the user's original request as a synthesis: lead with the overall verdict, ")
	sb.WriteString("then a compact per-item table (one row per card/cluster) with status and the one key fact, then only the ")
	sb.WriteString("findings that need action with concrete next steps. Do not paste the raw reports; keep it under about ")
	sb.WriteString("400 words unless the user explicitly asked for full detail. Do not run more tools or file more cards.\n\n")
	for i, c := range cards {
		if sb.Len() >= cardSynthesisInputCap {
			break
		}
		title := strings.TrimSpace(c.Title)
		if title == "" {
			title = c.ID
		}
		cardOut := strings.TrimSpace(formatKanbanCardOutput(c))
		if cardOut == "" {
			cardOut = emptyCardOutputPlaceholder
		}
		fmt.Fprintf(&sb, "### Card %d: %s (%s)\n%s\n\n", i+1, title, strings.TrimSpace(c.Status), cardOut)
	}
	prompt := sb.String()
	if len(prompt) > cardSynthesisInputCap {
		budget := cardSynthesisInputCap - len(cardSynthesisTruncationNote)
		if budget < 0 {
			budget = cardSynthesisInputCap
		}
		prompt = capBytes(prompt, budget) + cardSynthesisTruncationNote
	}
	synth, ok := b.apiSynthesisTurn(run, taskCtx, sessionID, prompt, turn)
	if !ok || isSilentAnswer(synth) {
		if carriedOver && joined != "" {
			return trimmedAck + "\n\n" + joined
		}
		return joined
	}
	if carriedOver {
		return trimmedAck + "\n\n" + strings.TrimSpace(synth)
	}
	return synth
}

func isSilentAnswer(text string) bool {
	t := strings.TrimSpace(text)
	return t == "" || strings.EqualFold(t, silentSentinel) || strings.EqualFold(strings.Trim(t, "`*_ "), silentSentinel)
}

func (b *Bridge) stopInterruptedSynthesisTurn(run *taskRun, sessionID string, err error) {
	if b.cfg.Logger == nil {
		b.cfg.Logger = slog.Default()
	}
	if run != nil && run.origin != nil && run.canceled.Load() {
		b.stopCanceledTurn(run, sessionID, err)
		return
	}
	if !b.closing.Load() && !turnNeverStarted(err) {
		_, _ = b.postTurnStop(sessionID)
	}
}

func (b *Bridge) apiSynthesisTurn(run *taskRun, taskCtx context.Context, sessionID, prompt string, turn int) (string, bool) {
	if b.cfg.Logger == nil {
		b.cfg.Logger = slog.Default()
	}
	var taskID string
	if run != nil && run.origin != nil {
		taskID = run.origin.TaskID
	}
	body, err := json.Marshal(apiChatRequest{
		Model:    b.cfg.APIModel,
		Messages: []apiChatMessage{{Role: "user", Content: prompt}},
	})
	if err != nil {
		return "", false
	}
	ctx, cancel := context.WithTimeout(taskCtx, cardSynthesisTimeout)
	defer cancel()
	// A shutdown leaves this run to its worker (its answer is held), so the
	// synthesis ends on closing rather than holding Run for its timeout.
	go func() {
		t := time.NewTicker(kanbanPollInterval / 4)
		defer t.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-t.C:
				if b.closing.Load() {
					cancel()
					return
				}
			}
		}
	}()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, b.cfg.APIURL, bytes.NewReader(body))
	if err != nil {
		return "", false
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+b.cfg.APIKey)
	req.Header.Set(apiSessionKeyHeader, sessionID)
	req.Header.Set(apiSessionIDHeader, sessionID)
	req.Header.Set(apiIdempotencyHeader, fmt.Sprintf("%s/synth-%d", taskID, turn))
	req.Header.Set(apiRelayHeader, apiRelayValue)

	// A refusal before the turn starts is retried in the first half of the
	// time ctx leaves (apiRunCapDeadlineShare), so a turn the server admits
	// late keeps the other half; a refusal that outlasts it is answered with
	// the raw card results below.
	resp, connectedAt, err := b.sendTurn(ctx, req, body, taskID, turn)
	if err != nil {
		if taskCtx.Err() != nil || ctx.Err() != nil {
			b.stopInterruptedSynthesisTurn(run, sessionID, err)
		}
		b.cfg.Logger.Warn("card synthesis turn failed; delivering raw card results", "task", taskID, "err", err)
		return "", false
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, apiResponseCap+1))
	took := time.Since(connectedAt)
	if err != nil && (taskCtx.Err() != nil || ctx.Err() != nil) {
		b.stopInterruptedSynthesisTurn(run, sessionID, err)
		b.cfg.Logger.Warn("card synthesis turn interrupted; delivering raw card results", "task", taskID, "err", err)
		return "", false
	}
	if err != nil || resp.StatusCode < 200 || resp.StatusCode > 299 || len(raw) > apiResponseCap {
		b.cfg.Logger.Warn("card synthesis turn refused; delivering raw card results",
			"task", taskID, "status", resp.StatusCode, "err", err)
		return "", false
	}
	var out apiChatResponse
	if json.Unmarshal(raw, &out) != nil || len(out.Choices) == 0 || apiTurnFailed(&out) {
		return "", false
	}
	content := out.Choices[0].Message.Content
	if opensWithUnstructuredReasoning(content) {
		b.cfg.Logger.Warn("card synthesis response opened with unstructured reasoning; delivering raw card results",
			"task", taskID)
		return "", false
	}
	if run == nil {
		return content, true
	}
	run.mu.Lock()
	defer run.mu.Unlock()
	if run.state != stateRunning {
		return "", false
	}
	u, dropped := apiTurnUsage(&out, b.cfg.APIModel, took)
	if len(dropped) > 0 {
		b.cfg.Logger.Warn("usage telemetry on the card synthesis response did not decode; those figures are not on the bus",
			"task", taskID, "fields", dropped)
	}
	if b.c != nil {
		b.publishUsageLocked(run, u)
	}
	return content, true
}
