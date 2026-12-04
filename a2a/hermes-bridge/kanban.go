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
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	lib "github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
	"github.com/gke-labs/kube-agents/a2a/lib/stepmsg"
)

const (
	kanbanPollInterval  = time.Second
	kanbanMaxEmptyPolls = 3
	// kanbanMaxQueryFailures bounds how many polls in a row may fail to read
	// kanban.db before the turn stops waiting on its cards and ends with its
	// own text: a board that can't be read (no python3 or sqlite3, a schema
	// change, a corrupt file) must not hold every turn to its deadline.
	kanbanMaxQueryFailures      = 30
	kanbanOutOfTurnWindowSecs   = 7200
	kanbanTrackedRetentionSecs  = 2 * kanbanOutOfTurnWindowSecs
	hermesVenvPythonPath        = "/opt/hermes/.venv/bin/python3"
	defaultPythonBin            = "python3"
	maxTrackedKanbanEntries     = 2048
	cardAnswerSubstantiveChars  = 600
	cardSynthesisInputCap       = 120 << 10
	cardSynthesisTimeout        = 4 * time.Minute
	cardSynthesisTruncationNote = "\n\n[... further card results truncated for synthesis ...]"
	emptyCardOutputPlaceholder  = "(no output recorded)"
	silentSentinel              = "[SILENT]"
	defaultKanbanDBPath         = "/opt/data/kanban.db"
	hermesKanbanDBEnv           = "HERMES_KANBAN_DB"
	hermesHomeEnv               = "HERMES_HOME"
	platformAgentHomeEnv        = "PLATFORM_AGENT_HOME"
	kanbanDBFilename            = "kanban.db"
	kanbanQueryTimeout          = 5 * time.Second
	cardStepTitleCap            = 160
	maxSubtaskIDBytes           = 128
	maxSubtaskStatusBytes       = 64
	kanbanBlockedDeliveryPrefix = "blocked:"
	kanbanStatusBlocked         = "blocked"
	defaultResultChunkSize      = 256 << 10

	kanbanDBPyScript = `
import json, sqlite3, sys

mode, db_path, session_id = sys.argv[1], sys.argv[2], sys.argv[3]
settled = ("done", "archived", "completed", "blocked", "failed", "gave_up", "canceled", "cancelled")
settled_sql = ",".join(repr(s) for s in settled)

since_ts = float(sys.argv[4])
tracked = [x for x in (sys.argv[5].split(",") if len(sys.argv) > 5 and sys.argv[5] else []) if x]
conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
conn.row_factory = sqlite3.Row
cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
sess_col = "creator_session_id" if "creator_session_id" in cols else "session_id"
err_col = "last_failure_error" if "last_failure_error" in cols else "''"
assignee_col = "assignee" if "assignee" in cols else "''"
select_sql = f"SELECT id, title, status, COALESCE({assignee_col}, '') AS assignee, COALESCE({sess_col}, '') AS session_id, COALESCE(result, '') AS result, COALESCE({err_col}, '') AS err FROM tasks"
# A session's poll reads the cards its task filed (created or updated since
# the task began) or tracks, never an older card merely because it is
# unsettled: one that never settles would hold every later turn on the
# session to its deadline.
if session_id == "*":
    conds, params = [f"created_at >= ? OR LOWER(COALESCE(status, '')) NOT IN ({settled_sql})"], [since_ts]
else:
    conds, params = ["created_at >= ?"], [since_ts]
if "updated_at" in cols:
    conds.append("COALESCE(updated_at, 0) >= ?")
    params.append(since_ts)
if session_id == "*":
    rows = conn.execute(f"{select_sql} WHERE {sess_col} LIKE 'a2a-%' AND ({' OR '.join(conds)}) ORDER BY created_at ASC, id ASC", params).fetchall()
else:
    if tracked:
        conds.append(f"id IN ({','.join('?' for _ in tracked)})")
        params.extend(tracked)
    rows = conn.execute(f"{select_sql} WHERE {sess_col} = ? AND ({' OR '.join(conds)}) ORDER BY created_at ASC, id ASC", [session_id] + params).fetchall()

run_cols = set()
try:
    run_cols = {c[1] for c in conn.execute("PRAGMA table_info(task_runs)")}
except Exception:
    pass
ws_col = "session_id" if "session_id" in run_cols else ("worker_session_id" if "worker_session_id" in run_cols else "''")
verd_col = "verdict" if "verdict" in run_cols else "''"
meta_col = "metadata" if "metadata" in run_cols else "''"

out = []
for r in rows:
    item = dict(r)
    if run_cols:
        try:
            rr = conn.execute(
                f"SELECT COALESCE(summary, '') AS summary, COALESCE(error, '') AS error, COALESCE({ws_col}, '') AS worker_session_id, COALESCE({verd_col}, '') AS verdict, COALESCE({meta_col}, '') AS metadata "
                "FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1", (r["id"],)
            ).fetchone()
            if rr:
                item["result"] = item["result"] or rr["summary"]
                item["err"] = item["err"] or rr["error"]
                if rr["worker_session_id"]:
                    item["worker_session_id"] = rr["worker_session_id"]
                if rr["verdict"]:
                    item["verdict"] = rr["verdict"]
                if rr["metadata"]:
                    meta = json.loads(rr["metadata"])
                    if isinstance(meta, dict):
                        if not item.get("worker_session_id") and meta.get("worker_session_id"):
                            item["worker_session_id"] = str(meta["worker_session_id"])
                        if not item.get("verdict"):
                            for vk in ("health_status", "verdict", "status"):
                                if meta.get(vk):
                                    item["verdict"] = str(meta[vk])
                                    break
        except Exception:
            pass
    try:
        ev = conn.execute("SELECT id, kind, COALESCE(payload, '') AS payload FROM task_events WHERE task_id = ? AND kind IN ('blocked', 'unblocked', 'gave_up') ORDER BY id DESC LIMIT 1", (r["id"],)).fetchone()
        if ev:
            ev_kind = (ev["kind"] or "").strip().lower()
            eff_status = (item.get("status") or "").strip().lower()
            if ev_kind == "gave_up" and eff_status == "blocked":
                item["status"] = "gave_up"
                eff_status = "gave_up"
            if ev_kind in ("blocked", "gave_up") and eff_status in ("blocked", "gave_up"):
                if ev["payload"]:
                    item["block_payload"] = ev["payload"]
                if ev["id"] is not None:
                    item["block_event_id"] = int(ev["id"])
    except Exception:
        pass
    out.append(item)
print(json.dumps(out))
`
)

var (
	kanbanNow = time.Now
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

func (b *Bridge) resolveKanbanDBPath() string {
	return resolveKanbanDBPath()
}

func resolveKanbanDBPath() string {
	for _, envKey := range []string{hermesKanbanDBEnv, hermesHomeEnv, platformAgentHomeEnv} {
		if v := strings.TrimSpace(os.Getenv(envKey)); v != "" {
			p := v
			if envKey != hermesKanbanDBEnv {
				p = filepath.Join(v, kanbanDBFilename)
			}
			if info, err := os.Stat(p); err == nil && !info.IsDir() { // #nosec G703 -- the agent's own home from HERMES_KANBAN_DB, HERMES_HOME or PLATFORM_AGENT_HOME, set by the operator
				return p
			}
		}
	}
	if info, err := os.Stat(defaultKanbanDBPath); err == nil && !info.IsDir() {
		return defaultKanbanDBPath
	}
	return ""
}

func resolvePythonBin() string {
	if info, err := os.Stat(hermesVenvPythonPath); err == nil && !info.IsDir() {
		return hermesVenvPythonPath
	}
	return defaultPythonBin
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
	title := shortCardClusterOrTitle(titleText(c.Title, runSeen(act)))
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

func querySessionKanbanCards(ctx context.Context, pythonBin, dbPath, sessionID string, sinceUnix int64, trackedIDs []string) ([]kanbanCardRow, error) {
	qCtx, cancel := context.WithTimeout(ctx, kanbanQueryTimeout)
	defer cancel()
	cmd := exec.CommandContext(qCtx, pythonBin, "-c", kanbanDBPyScript, "poll", dbPath, sessionID, strconv.FormatInt(sinceUnix, 10), strings.Join(trackedIDs, ",")) // #nosec G204 -- pythonBin is the resolved interpreter and the rest is argv, not a shell line
	out, err := cmd.Output()
	if err != nil {
		// The script's traceback names the cause (a corrupt file, a schema
		// change, no sqlite3 module); the exit status alone does not.
		var exitErr *exec.ExitError
		if errors.As(err, &exitErr) && len(exitErr.Stderr) > 0 {
			return nil, fmt.Errorf("%w: %s", err, tail(strings.TrimSpace(string(exitErr.Stderr)), apiBodyTailBytes))
		}
		return nil, err
	}
	var rows []kanbanCardRow
	if err := json.Unmarshal(out, &rows); err != nil {
		return nil, err
	}
	return rows, nil
}

func (b *Bridge) waitForKanbanCards(run *taskRun, taskCtx context.Context, act *activityState, sessionID string, turnStartUnix int64, turn int, ackText string) (string, bool) {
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

	dbPath := b.resolveKanbanDBPath()
	if dbPath == "" {
		return ackText, true
	}
	pythonBin := resolvePythonBin()

	run.mu.Lock()
	if run.state != stateRunning {
		run.mu.Unlock()
		return "", false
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
	ticker := time.NewTicker(kanbanPollInterval)
	defer ticker.Stop()

poll:
	for {
		if act != nil && act.cardsFiled.Load() {
			turnFiledCards = true
		}
		cards, err := querySessionKanbanCards(taskCtx, pythonBin, dbPath, sessionID, turnStartUnix, trackedIDs)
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
								return "", false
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
								return "", false
							}
						}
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
			return "", false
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
			return "", false
		case <-ticker.C:
		}
	}

	run.mu.Lock()
	defer run.mu.Unlock()
	if run.state != stateRunning {
		return "", false
	}
	run.answerHeld = true
	return ackText, true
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
	joined := strings.Join(parts, "\n\n")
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
	if !b.closing.Load() && !errors.Is(err, errNeverConnected) {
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

	resp, connectedAt, err := b.sendAPI(ctx, req, body)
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
