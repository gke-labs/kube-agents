package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/inerttext"
)

// The turn tools: send a turn as a console user, and read or stop its task.
const (
	ToolSendMessage = "send_message"
	ToolTaskControl = "task_control"
	ToolPollEvents  = "poll_events"

	actionGet  = "get"
	actionStop = "stop"
	// stopText is the console door's cancel: a turn whose whole text is a
	// stop word cancels the conversation's running task (chattext.IsStop).
	stopText = "stop"

	defaultWaitSeconds = 60
	maxWaitSeconds     = 300
	// minAnswerWait is the least a sent turn's answer is waited on, however
	// much of the wait went on the conversation's running turn.
	minAnswerWait = 2 * time.Second

	// maxAnswerBytes caps the answer shown in one result; the full answer
	// stays on the task.
	maxAnswerBytes = 64 * 1024

	// maxPollSeconds bounds poll_events' wait for a new frame.
	maxPollSeconds = 60

	// statusPending is the status a streamed turn reports when it settled
	// before its delegated chain answered (TurnOutcome.ChainPending): not
	// a task state, since the root itself ended.
	statusPending = "pending"

	metaConversationIDKey    = "conversation_id"
	metaConversationIDSuffix = "/conversation_id"
)

// MaxTurnWait is the longest a turn tool holds a request: the wait for the
// lock and the gateway's submission, plus the longest answer wait a caller
// may ask for. The noticeSettle window after the submission is spent inside
// it: noticeGrace is slack on that path. Every turn call is held to it,
// whatever the client allows.
const MaxTurnWait = submissionWait + noticeGrace + maxWaitSeconds*time.Second

// TurnBus is what the turn tools need from the bus.
type TurnBus interface {
	SendTurn(ctx context.Context, convs *Conversations, token, text string, to TurnAddress, wait time.Duration) (TurnResult, *turnWatch, error)
	WaitForTurn(ctx context.Context, w *turnWatch, root TaskRef, wait time.Duration) (TurnOutcome, error)
	WaitForTurnStep(ctx context.Context, convs *Conversations, w *turnWatch, root TaskRef, wait time.Duration) (TurnStepOutcome, error)
	SendStop(ctx context.Context, convs *Conversations, token string) (TurnResult, error)
	ReadTask(ctx context.Context, ref TaskRef) (*lib.Task, error)
	WaitForTask(ctx context.Context, ref TaskRef, wait time.Duration) (*lib.Task, error)
	ResolveAddressee(ctx context.Context, taskID string) (string, error)
}

type sendMessageArgs struct {
	Text              string `json:"text"`
	Conversation      string `json:"conversation"`
	ConversationToken string `json:"conversation_token"`
	WaitSeconds       int    `json:"wait_seconds"`
	StreamSteps       *bool  `json:"stream_steps,omitempty"`
	// ReplyTo is the tool's spelling of TurnAddress.ReplyTo; it shadows the
	// embedded field's frame spelling (replyTo) on the way in.
	ReplyTo string `json:"reply_to"`
	TurnAddress
}

// TurnAddress names the AgentProfile a turn is for and its task parameters
// (gateway.ConsoleInFrame's addressee and parameters). The zero value is a
// turn for the conversation's route, as every turn was before.
type TurnAddress struct {
	Addressee  string            `json:"addressee,omitempty"`
	Parameters map[string]string `json:"parameters,omitempty"`
	// ReplyTo names the task a notify frame reported on, when the turn
	// answers that report (gateway.ConsoleInFrame's replyTo); the gateway
	// carries it to the agent, which starts the turn with the report in
	// front of it. The tool argument is reply_to (sendMessageArgs).
	ReplyTo string `json:"replyTo,omitempty"`
}

// check refuses what the gateway would drop without a word or could never
// take: an addressee that is not one subject token (the console door drops
// that frame and answers nothing), and parameters with no profile to take
// them. Whether the profile exists, runs at the console's tier and may reach
// the target is the gateway's to say, and its refusal is the turn's answer.
func (a TurnAddress) check() error {
	if a.Addressee != "" && !lib.ValidSubjectToken(a.Addressee) {
		return fmt.Errorf("addressee %q is not an AgentProfile name: one token, no spaces, dots or wildcards", a.Addressee)
	}
	if a.Addressee == "" && len(a.Parameters) > 0 {
		return errors.New("parameters are an AgentProfile's task parameters; name the profile in addressee")
	}
	return nil
}

func shouldStreamSteps(ctx context.Context, explicit *bool) bool {
	if explicit != nil {
		return *explicit
	}
	meta := CallMetaFromContext(ctx)
	for k, v := range meta {
		if k == metaConversationIDKey || strings.HasSuffix(k, metaConversationIDSuffix) {
			if s, ok := v.(string); ok && strings.TrimSpace(s) != "" {
				return true
			}
		}
	}
	return false
}

// SendMessageTool sends one turn to the install's agents and waits a while
// for its answer.
func SendMessageTool(bus TurnBus, convs *Conversations) Tool {
	return Tool{
		Definition: ToolDefinition{
			Name: ToolSendMessage,
			Description: "Send a message to this kube-agents install, as a console user, and wait for the answer. " +
				"A turn still running when the wait ends returns its task; read it later with task_control. " +
				"Once the turn's tasks end, the reports of any card it filed are gathered too, until the wait ends or " +
				"no new report has come for a while; a card's report can take minutes, so for card work pass a longer " +
				"wait_seconds, or read later reports with poll_events. " +
				"A message on a conversation whose turn is still running waits for that turn to end first, within the same wait. " +
				"To send the turn straight to an AgentProfile rather than the conversation's agent, name it in addressee " +
				"(for example cluster) and pass its task parameters in parameters (for cluster: project, location and cluster); " +
				"read_topics with action cards lists the agent cards on DIRECTORY, by profile. " +
				"The gateway refuses an unknown profile, a tier the profile doesn't run at, or a target outside the install's scope, " +
				"and its notice is the answer. An addressed turn still running when the wait ends returns its task as <profile>/<task-id>; " +
				"read it with task_control under that reference, which always resolves; a bare id resolves only while this server still holds the task. " +
				"A pending status means the turn delegated and the delegated chain has not answered yet; poll_events returns its answer as the chain result for that root.",
			InputSchema: map[string]any{
				"type":     "object",
				"required": []string{"text"},
				"properties": map[string]any{
					"text":               map[string]any{"type": "string", "description": "The message."},
					"conversation":       map[string]any{"type": "string", "description": "A name for the conversation; turns with the same name continue it. Default: " + DefaultConversation + "."},
					"conversation_token": map[string]any{"type": "string", "description": "Continue a conversation by the token a previous answer reported, instead of by name."},
					"wait_seconds":       map[string]any{"type": "integer", "description": fmt.Sprintf("How long to wait for the answer, %d at most. Default %d.", maxWaitSeconds, defaultWaitSeconds)},
					"stream_steps":       map[string]any{"type": "boolean", "description": "When true, return a custom step envelope after the next step so the caller can stream progress step-by-step with task_control get."},
					"reply_to":           map[string]any{"type": "string", "description": "When this message answers a card's report, the task the report said it was on (`on task <id>` in its heading); the agent then reads that report before answering. Omit for a message that answers no report."},
					"addressee": map[string]any{"type": "string", "description": "The AgentProfile to send the turn to, by name (for example cluster), as a new task for it. " +
						"Default: the conversation's agent. " +
						"Refused on a stop word, a bare /feedback or /feedback summary, and on any /session text, a message after it included: an addressed turn is a new task for the profile, not a session."},
					"parameters": map[string]any{
						"type":                 "object",
						"additionalProperties": map[string]any{"type": "string"},
						"description":          "The addressed profile's task parameters, as string values (for cluster: project, location and cluster). Only with addressee.",
					},
				},
			},
		},
		Call: func(ctx context.Context, raw json.RawMessage) (string, error) {
			ctx, cancel := context.WithTimeout(ctx, MaxTurnWait)
			defer cancel()
			var a sendMessageArgs
			if err := json.Unmarshal(orEmptyObject(raw), &a); err != nil {
				return "", fmt.Errorf("arguments: %w", err)
			}
			if err := a.TurnAddress.check(); err != nil {
				return "", err
			}
			if a.ReplyTo != "" && !lib.ValidSubjectToken(a.ReplyTo) {
				return "", fmt.Errorf("reply_to %q is not a task id: pass the id a report's heading gave as `on task`", a.ReplyTo)
			}
			to := a.TurnAddress
			to.ReplyTo = a.ReplyTo
			if shouldStreamSteps(ctx, a.StreamSteps) {
				return sendAndStreamStep(ctx, bus, convs, a.Conversation, a.ConversationToken, a.Text, to, waitFor(a.WaitSeconds))
			}
			return sendAndWait(ctx, bus, convs, a.Conversation, a.ConversationToken, a.Text, to, waitFor(a.WaitSeconds))
		},
	}
}

func sendAndStreamStep(ctx context.Context, bus TurnBus, convs *Conversations, alias, token, text string, to TurnAddress, wait time.Duration) (string, error) {
	token, byToken, err := convs.ResolveCall(alias, token)
	if err != nil {
		return "", err
	}
	start := time.Now()
	res, w, err := bus.SendTurn(ctx, convs, token, text, to, wait)
	if err != nil {
		return "", err
	}
	if res.Task == nil {
		var sb strings.Builder
		writeConversation(&sb, alias, token, byToken)
		writeNotices(&sb, res.Notices)
		if len(res.Notices) == 0 {
			sb.WriteString("The gateway answered with no task and no notice.\n")
		}
		return sb.String(), nil
	}
	convs.initTaskStepState(*res.Task, token, alias, byToken, res.Notices, w)
	stepOut, err := bus.WaitForTurnStep(ctx, convs, w, *res.Task, max(wait-time.Since(start), minAnswerWait))
	if err != nil {
		if tooLargeToRead(err) {
			convs.closeTaskStepState(*res.Task)
		}
		var sb strings.Builder
		writeConversation(&sb, alias, token, byToken)
		writeNotices(&sb, res.Notices)
		fmt.Fprintf(&sb, "Task `%s` carries the turn, but reading it failed: %v\n", res.Task, err)
		return sb.String(), nil
	}
	title, md, resText := FormatTurnCustomToolEnvelope(stepOut)
	return MarshalCustomToolResult(title, md, resText), nil
}

// sendAndWait sends text as one turn of the conversation named by alias or
// token, addressed as to says, and renders what came of it: the gateway's
// notices, and the turn's task as it stands after wait.
func sendAndWait(ctx context.Context, bus TurnBus, convs *Conversations, alias, token, text string, to TurnAddress, wait time.Duration) (string, error) {
	token, byToken, err := convs.ResolveCall(alias, token)
	if err != nil {
		return "", err
	}
	// The wait covers any wait for the conversation's running turn too, so
	// a second message waits rather than being steered into it.
	start := time.Now()
	res, w, err := bus.SendTurn(ctx, convs, token, text, to, wait)
	if err != nil {
		return "", err
	}
	var sb strings.Builder
	writeConversation(&sb, alias, token, byToken)
	writeNotices(&sb, res.Notices)
	if res.Task == nil {
		if len(res.Notices) == 0 {
			sb.WriteString("The gateway answered with no task and no notice.\n")
		}
		return sb.String(), nil
	}
	out, err := bus.WaitForTurn(ctx, w, *res.Task, max(wait-time.Since(start), minAnswerWait))
	if err != nil {
		fmt.Fprintf(&sb, "Task `%s` carries the turn, but reading it failed: %v\n", res.Task, err)
		return sb.String(), nil
	}
	convs.setRunning(token, out.Unfinished())
	writeOutcome(&sb, out)
	writeReports(&sb, out, token)
	return sb.String(), nil
}

// writeReports renders the cards' reports on a turn, in the order they
// arrived, and why gathering them stopped. A report is an agent's text, so
// it is shown inert: a card's post must not read as this server's words.
func writeReports(sb *strings.Builder, out TurnOutcome, token string) {
	if out.ReportsEnd == reportsNotGathered {
		return
	}
	renderedAnswer := strings.TrimSpace(turnRenderedAnswerText(out))
	uniqueReports := out.Reports
	if renderedAnswer != "" && len(out.Reports) > 0 {
		filtered := make([]EventFrame, 0, len(out.Reports))
		for _, f := range out.Reports {
			if strings.TrimSpace(f.Text) == renderedAnswer {
				continue
			}
			filtered = append(filtered, f)
		}
		uniqueReports = filtered
	}
	if len(uniqueReports) > 0 {
		fmt.Fprintf(sb, "\nCard reports on this turn (%d), in the order they arrived:\n", len(uniqueReports))
		for _, f := range uniqueReports {
			sb.WriteString("\n")
			writeEventHead(sb, "Report from a card", f)
			sb.WriteString(inertBlock(f.Text))
		}
	}
	later := fmt.Sprintf("later reports can be read with poll_events (conversation_token `%s`, since %d)", token, out.ReportCursor)
	switch out.ReportsEnd {
	case reportsRunning:
		fmt.Fprintf(sb, "\nThe turn's tasks were still running when the wait ended, so the card reports shown are only those that "+
			"had arrived by then (%d); %s.\n", len(uniqueReports), later)
	case reportsNoCards:
		fmt.Fprintf(sb, "\nThe turn's tasks ended, and the gateway's result for task %s said no cards were left pending, "+
			"so gathering stopped at once; %s.\n", inerttext.Cell(out.Root.TaskID), later)
	case reportsChainUnanswered:
		fmt.Fprintf(sb, "\nThe delegated chain (root %s) has not answered yet: its answer will arrive on poll_events as the chain result "+
			"for root %s (conversation_token `%s`, since %d); poll it there, where later card reports arrive too.\n",
			inerttext.Cell(out.Root.TaskID), inerttext.Cell(out.Root.TaskID), token, out.ReportCursor)
	case reportsNoCardSignal:
		fmt.Fprintf(sb, "\nThe turn's tasks ended with no handoff or card subtask seen on them, and no result from the gateway "+
			"had been heard yet, so gathering stopped at once; %s.\n", later)
	case reportsQuiet:
		switch {
		case len(out.Reports) == 0:
			fmt.Fprintf(sb, "\n%s No card report came within %s of the end; a card's report can take minutes: %s.\n",
				cardsLine(out), reportQuiet, later)
		case len(uniqueReports) == 0:
			fmt.Fprintf(sb, "\n%s The card report repeated the answer above; stopped gathering after %s with no new report; %s.\n",
				cardsLine(out), reportQuiet, later)
		default:
			fmt.Fprintf(sb, "\n%s Stopped gathering after %s with no new report; %s.\n", cardsLine(out), reportQuiet, later)
		}
	case reportsWaitOver:
		fmt.Fprintf(sb, "\n%s The wait ended while reports were still being gathered, so the reports shown are those that "+
			"had arrived by then; %s, or wait longer with a larger wait_seconds.\n", cardsLine(out), later)
	}
	if out.ReportsDropped {
		fmt.Fprintf(sb, "\nThis server's buffer for the conversation dropped frames posted since this turn was sent "+
			"(it keeps at most %d frames or %d KiB a conversation, and %d MiB in all, dropping the oldest), "+
			"so a report on this turn may be among them and is lost.\n",
			maxEventsPerConversation, maxEventBytesPerConversation>>10, maxEventBytesTotal>>20)
	}
}

func turnRenderedAnswerText(out TurnOutcome) string {
	if out.ChainResult != nil {
		return out.ChainResult.Text
	}
	if out.ChainPending {
		return ""
	}
	if len(out.Followed) > 0 && out.AnswerFrom != nil && *out.AnswerFrom != out.Root && out.Answer != nil {
		return taskResultText(out.Answer)
	}
	return taskResultText(out.Task)
}

// cardsLine says the turn's tasks ended, and what the gateway's result said
// about cards, which is why gathering went on.
func cardsLine(out TurnOutcome) string {
	if out.Cards == cardsPending {
		return "The turn's tasks ended, and the gateway's result said work was handed to cards."
	}
	return "The turn's tasks ended; no result from the gateway said whether work was handed to cards, so gathering waited for a quiet period."
}

// writeEventHead is a buffered frame's heading line: label, then its message
// id, the task it reports on, and its state, each an inert cell.
func writeEventHead(sb *strings.Builder, label string, f EventFrame) {
	fmt.Fprintf(sb, "%s (message %s", label, inerttext.Cell(f.MessageID))
	if f.ReplyTo != "" {
		fmt.Fprintf(sb, ", on task %s", inerttext.Cell(f.ReplyTo))
	}
	if f.TaskID != "" {
		task := f.TaskID
		if f.Addressee != "" {
			task = f.Addressee + taskRefSep + task
		}
		fmt.Fprintf(sb, ", task %s", inerttext.Cell(task))
	}
	if f.State != "" {
		fmt.Fprintf(sb, ", %s", inerttext.Cell(f.State))
	}
	if f.Edited {
		sb.WriteString(", updated")
	}
	sb.WriteString("):\n\n")
}

type pollEventsArgs struct {
	Conversation      string `json:"conversation"`
	ConversationToken string `json:"conversation_token"`
	Since             uint64 `json:"since"`
	WaitSeconds       int    `json:"wait_seconds"`
}

// PollEventsTool reads the cards' reports a conversation was posted since a
// cursor, from what this server heard.
func PollEventsTool(events *Events, convs *Conversations) Tool {
	return Tool{
		Definition: ToolDefinition{
			Name: ToolPollEvents,
			Description: "Read the cards' reports a conversation was posted outside a turn's answer, as this server heard " +
				"them, newer than a cursor. It returns delegated chains' results too, each labelled as the chain result for its root task id. " +
				"An update to a report comes back under a new cursor. A name must be one this " +
				"server knows; a token is listened to from the first call that names it. Live only: posts made before this " +
				"server first heard of the conversation, or before it restarted, are not kept.",
			InputSchema: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"conversation":       map[string]any{"type": "string", "description": "The conversation's name. Default: " + DefaultConversation + "."},
					"conversation_token": map[string]any{"type": "string", "description": "The conversation, by token, instead of by name."},
					"since":              map[string]any{"type": "integer", "description": "Return frames newer than this cursor, as an earlier answer reported it. Default 0: everything kept."},
					"wait_seconds":       map[string]any{"type": "integer", "description": fmt.Sprintf("When nothing is newer, wait up to this long for a frame, %d at most. Default 0.", maxPollSeconds)},
				},
			},
		},
		Call: func(ctx context.Context, raw json.RawMessage) (string, error) {
			var a pollEventsArgs
			if err := json.Unmarshal(orEmptyObject(raw), &a); err != nil {
				return "", fmt.Errorf("arguments: %w", err)
			}
			if a.WaitSeconds < 0 || a.WaitSeconds > maxPollSeconds {
				return "", fmt.Errorf("wait_seconds is %d; it takes 0 to %d", a.WaitSeconds, maxPollSeconds)
			}
			// Looked up, not resolved: a reader names a conversation that
			// exists, and a mistyped name must not mint a new one. Watched
			// here so that the answer can say whether the server had been
			// listening before this call.
			token, named, err := convs.lookup(a.Conversation, a.ConversationToken)
			if err != nil {
				return "", err
			}
			heard, err := events.Watch(token, named)
			if err != nil {
				return "", fmt.Errorf("listen to the conversation's posts: %w", err)
			}
			// A poll that waits holds the conversation's listener for the
			// wait, so a delete or an eviction meanwhile does not drop it.
			if a.WaitSeconds > 0 {
				unpin, err := events.Pin(token)
				if err != nil {
					return "", fmt.Errorf("listen to the conversation's posts: %w", err)
				}
				defer unpin()
			}
			var sb strings.Builder
			// Named by token exactly when no name in the table holds it.
			writeConversation(&sb, a.Conversation, token, !named)
			since := a.Since
			if cur := events.Cursor(); since > cur {
				fmt.Fprintf(&sb, "since %d is past this conversation's cursor %d (this server may have restarted); reading from 0.\n\n", since, cur)
				since = 0
			}
			page := events.Since(ctx, token, since, time.Duration(a.WaitSeconds)*time.Second)
			writeEventPage(&sb, page, heard, since)
			return sb.String(), nil
		},
	}
}

// writeEventPage renders poll_events' frames in cursor order, each frame's
// text inert, and the cursor to read on from.
func writeEventPage(sb *strings.Builder, page EventPage, heard bool, since uint64) {
	if !heard && len(page.Frames) == 0 {
		sb.WriteString("This server had not heard this conversation before; it listens from now on. No events have been heard yet, " +
			"and anything posted before now is lost.\n\n")
	} else if len(page.Frames) == 0 {
		sb.WriteString("No new events.\n\n")
	}
	for _, f := range page.Frames {
		fmt.Fprintf(sb, "Cursor %d. ", f.Cursor)
		if f.Kind == frameKindResult {
			writeEventHead(sb, "Chain result for root "+inerttext.Cell(f.TaskID), f)
		} else {
			writeEventHead(sb, "Report from a card", f)
		}
		sb.WriteString(inertBlock(f.Text))
		sb.WriteString("\n")
	}
	if page.Dropped > 0 {
		fmt.Fprintf(sb, "%d events of this conversation were dropped: this server keeps %d events or %d bytes per conversation, "+
			"and %d bytes across all of them, dropping the oldest.\n", page.Dropped,
			maxEventsPerConversation, maxEventBytesPerConversation, maxEventBytesTotal)
		if page.DroppedNewest > since {
			fmt.Fprintf(sb, "Some of the dropped events were newer than since %d: what is shown is not everything posted since then.\n", since)
		}
	}
	if page.ResultsDropped > 0 {
		fmt.Fprintf(sb, "%d chain results of this conversation were dropped: this server keeps the newest %d per conversation, "+
			"each for %s.\n", page.ResultsDropped, maxResultsPerConversation, resultRetention)
		if page.ResultsDroppedNewest > since {
			fmt.Fprintf(sb, "Some of the dropped chain results were newer than since %d.\n", since)
		}
	}
	if page.Rejected > 0 {
		fmt.Fprintf(sb, "%d malformed frames were ignored.\n", page.Rejected)
	}
	fmt.Fprintf(sb, "Cursor: %d (pass it as since to read only what comes next).\n", page.Cursor)
}

type taskControlArgs struct {
	Action             string `json:"action"`
	Task               string `json:"task"`
	TaskID             string `json:"task_id,omitempty"`
	Conversation       string `json:"conversation"`
	ConversationToken  string `json:"conversation_token"`
	WaitSeconds        int    `json:"wait_seconds"`
	WaitTimeoutSeconds int    `json:"wait_timeout_seconds,omitempty"`
	StreamSteps        *bool  `json:"stream_steps,omitempty"`
}

// TaskControlTool reads a task, or stops a conversation's running task.
func TaskControlTool(bus TurnBus, convs *Conversations) Tool {
	return Tool{
		Definition: ToolDefinition{
			Name: ToolTaskControl,
			Description: "Read a task's state and answer (action get, optionally waiting for it to finish), " +
				"or stop the running task of a conversation (action stop).",
			InputSchema: map[string]any{
				"type":     "object",
				"required": []string{"action"},
				"properties": map[string]any{
					"action":               map[string]any{"type": "string", "enum": []string{actionGet, actionStop}},
					"task":                 map[string]any{"type": "string", "description": "The task to read (get): <addressee>/<task-id> as send_message reports it, or a task id alone."},
					"task_id":              map[string]any{"type": "string", "description": "Alias for task: <addressee>/<task-id> or a task id alone."},
					"conversation":         map[string]any{"type": "string", "description": "The conversation whose task to stop (stop). Default: " + DefaultConversation + "."},
					"conversation_token":   map[string]any{"type": "string", "description": "The conversation, by token (stop)."},
					"wait_seconds":         map[string]any{"type": "integer", "description": fmt.Sprintf("For get: wait up to this long for the task to finish, %d at most. Default 0.", maxWaitSeconds)},
					"wait_timeout_seconds": map[string]any{"type": "integer", "description": fmt.Sprintf("Alias for wait_seconds (%d at most).", maxWaitSeconds)},
					"stream_steps":         map[string]any{"type": "boolean", "description": "When true, return a custom step envelope for the next step of the task."},
				},
			},
		},
		Call: func(ctx context.Context, raw json.RawMessage) (string, error) {
			ctx, cancel := context.WithTimeout(ctx, MaxTurnWait)
			defer cancel()
			var a taskControlArgs
			if err := json.Unmarshal(orEmptyObject(raw), &a); err != nil {
				return "", fmt.Errorf("arguments: %w", err)
			}
			waitSecs := a.WaitSeconds
			if waitSecs == 0 && a.WaitTimeoutSeconds > 0 {
				waitSecs = a.WaitTimeoutSeconds
			}
			switch a.Action {
			case actionGet:
				taskArg := a.Task
				if taskArg == "" {
					taskArg = a.TaskID
				}
				ref, err := resolveTaskWithConvs(ctx, bus, convs, taskArg)
				if err != nil {
					return "", err
				}
				if shouldStreamSteps(ctx, a.StreamSteps) {
					stepOut, err := bus.WaitForTurnStep(ctx, convs, nil, ref, waitFor(waitSecs))
					if err != nil {
						// A task with nothing on its stream has no step to
						// stream; its waiting line answers instead, as for a
						// plain get.
						if waiting, ok := waitingAnswer(convs, ref, err); ok {
							return waiting, nil
						}
						return "", err
					}
					title, md, resText := FormatTurnCustomToolEnvelope(stepOut)
					return MarshalCustomToolResult(title, md, resText), nil
				}
				var task *lib.Task
				if waitSecs > 0 {
					task, err = bus.WaitForTask(ctx, ref, waitFor(waitSecs))
				} else {
					task, err = bus.ReadTask(ctx, ref)
				}
				if err != nil {
					// A task with nothing on its stream yet is the one the
					// gateway's waiting line is about (#9081): answer with
					// that line (waitingAnswer) rather than the bare
					// not-found.
					if waiting, ok := waitingAnswer(convs, ref, err); ok {
						return waiting, nil
					}
					return "", err
				}
				// A finished task that delegated nothing is its own
				// whole answer, now returned: its result frame is no
				// news to poll_events. A delegating root's text is not
				// its chain's answer, so its result stays owed.
				if task != nil && task.Final && !delegated(task) && convs != nil {
					convs.events.MarkAnswered(ref.TaskID)
				}
				var sb strings.Builder
				writeTask(&sb, ref, task)
				// A task still waiting shows what the gateway's status
				// line says about it (#9081), which no event carries.
				if convs != nil && (task == nil || !task.Final) {
					if line, _, _ := convs.events.taskStatusAnywhere(ref.TaskID); line != "" && waitingLine(line) {
						sb.WriteString("\n" + quoteLines(line) + "\n")
					}
				}
				return sb.String(), nil
			case actionStop:
				token, byToken, err := convs.ResolveCall(a.Conversation, a.ConversationToken)
				if err != nil {
					return "", err
				}
				res, err := bus.SendStop(ctx, convs, token)
				if err != nil {
					return "", err
				}
				// Only a stop that went out closes the streamed state; it
				// cancels an in-flight poll rather than wait for it, and keeps
				// the steps already shown so the closing poll does not repeat
				// them.
				convs.stopTaskStepState(token)
				var sb strings.Builder
				writeConversation(&sb, a.Conversation, token, byToken)
				sb.WriteString("Sent stop.\n")
				writeNotices(&sb, res.Notices)
				return sb.String(), nil
			default:
				return "", fmt.Errorf("unknown action %q; use %s or %s", a.Action, actionGet, actionStop)
			}
		},
	}
}

func resolveTaskWithConvs(ctx context.Context, bus TurnBus, convs *Conversations, task string) (TaskRef, error) {
	if task != "" && !strings.Contains(task, taskRefSep) {
		if ref, ok := convs.knownTaskRef(task); ok {
			return ref, nil
		}
	}
	return resolveTask(ctx, bus, task)
}

// resolveTask reads a task reference, resolving a bare id's addressee from its
// submission.
func resolveTask(ctx context.Context, bus TurnBus, task string) (TaskRef, error) {
	if task == "" {
		return TaskRef{}, errors.New("get needs a task")
	}
	if strings.Contains(task, taskRefSep) {
		return ParseTaskRef(task, "")
	}
	if !lib.ValidSubjectToken(task) {
		return TaskRef{}, fmt.Errorf("%q is not a task id", task)
	}
	addressee, err := bus.ResolveAddressee(ctx, task)
	if err != nil {
		return TaskRef{}, err
	}
	return ParseTaskRef(task, addressee)
}

func orEmptyObject(raw json.RawMessage) json.RawMessage {
	if len(raw) == 0 || string(raw) == "null" {
		return json.RawMessage("{}")
	}
	return raw
}

func waitFor(seconds int) time.Duration {
	switch {
	case seconds <= 0:
		seconds = defaultWaitSeconds
	case seconds > maxWaitSeconds:
		seconds = maxWaitSeconds
	}
	return time.Duration(seconds) * time.Second
}

// writeConversation names the conversation a call used. A call that named a
// token used that conversation whatever alias came with it, so it is named
// by the token alone; otherwise the alias is the caller's, so it is shown as
// an inert cell.
func writeConversation(sb *strings.Builder, alias, token string, byToken bool) {
	if byToken {
		fmt.Fprintf(sb, "Conversation by token `%s`.\n\n", token)
		return
	}
	if alias == "" {
		alias = DefaultConversation
	}
	fmt.Fprintf(sb, "Conversation %s (token `%s`).\n\n", inerttext.Cell(alias), token)
}

// writeNotices quotes each notice whole, line breaks and all: for a settled
// turn the notice is the answer, and there is no task to read it from later.
func writeNotices(sb *strings.Builder, notices []string) {
	if len(notices) == 0 {
		return
	}
	sb.WriteString("Gateway notices:\n\n")
	for _, n := range notices {
		n = cutText(n, "\n…(notice shortened)")
		sb.WriteString("> " + strings.ReplaceAll(n, "\n", "\n> ") + "\n\n")
	}
}

// waitingAnswer is a get's answer for a task with nothing on its stream yet
// (err is ErrTaskNotFound) whose status line says it waits (#9081): the task
// as queued and still running, then the gateway's line, quoted. The first
// line keeps the "Task `<ref>`: **<state>** (still running" shape a running
// task's get has, which the workstation bridge reads to keep the task's
// owner, so a later stop by task id still reaches it. ok is false when err is
// another error or no waiting line is known, and the caller returns err as
// before.
func waitingAnswer(convs *Conversations, ref TaskRef, err error) (string, bool) {
	if !errors.Is(err, ErrTaskNotFound) || convs == nil {
		return "", false
	}
	line, _, _ := convs.events.taskStatusAnywhere(ref.TaskID)
	if line == "" || !waitingLine(line) {
		return "", false
	}
	header := waitingTaskHeader
	if strings.HasPrefix(line, "⚠️") {
		header = notStartedTaskHeader
	}
	return fmt.Sprintf(header, ref) + quoteLines(line) + "\n", true
}

// waitingTaskHeader opens waitingAnswer for a task still waiting (a "⏳"
// line), and notStartedTaskHeader for one whose line the gateway closed or
// warned on (a "⚠️" line: it didn't start in the first-event grace, and the
// line says what to do instead of reading it again). Both keep the
// bridge's running-task shape, since the task is still on the bus and a stop
// by its id should still reach it. %s is the task's reference.
const (
	waitingTaskHeader    = "Task `%s`: **queued** (still running: it hasn't started yet; read it again with task_control get)\n\n"
	notStartedTaskHeader = "Task `%s`: **not started** (still running on the bus, but it didn't start in time; the gateway's line below says what to do)\n\n"
)

// quoteLines quotes every line of text with "> ", as a step quotes a gateway
// notice (writeNotices), so text the gateway shows can't read as the tool's
// own output. A trailing newline is dropped first, so no empty quote ends it.
func quoteLines(text string) string {
	text = strings.TrimRight(text, "\n")
	return "> " + strings.ReplaceAll(text, "\n", "\n> ")
}

// writeTask renders a task's state and, once it has one, its answer. The
// answer is the agents' own markdown, shown as written: it is what the
// caller asked for. Progress shows while the task runs.
func writeTask(sb *strings.Builder, ref TaskRef, t *lib.Task) {
	if t == nil {
		fmt.Fprintf(sb, "Task `%s`: no events yet.\n", ref)
		return
	}
	fmt.Fprintf(sb, "Task `%s`: **%s**", ref, t.State)
	if !t.Final {
		sb.WriteString(" (still running; read it again with task_control get)")
	}
	sb.WriteString("\n\n")
	if answer := artifactText(t, lib.ArtifactResult); answer != "" {
		sb.WriteString(capText(answer))
		sb.WriteString("\n")
	} else if t.Final && t.FinalMessage != nil {
		if msg := partsText(t.FinalMessage.Parts); msg != "" {
			sb.WriteString(capText(msg))
			sb.WriteString("\n")
		}
	} else if p := artifactText(t, lib.ArtifactProgress); p != "" && !t.Final {
		fmt.Fprintf(sb, "Progress: %s\n", inerttext.Cell(lastLine(p)))
	}
}

// writeOutcome renders a turn: its task, the tasks delegated from it, and the
// answer from whichever of them holds it.
func writeOutcome(sb *strings.Builder, out TurnOutcome) {
	if r := out.ChainResult; r != nil {
		// The chain answered as the turn settled: its result frame is
		// the answer, the root's own text only the delegation step. The
		// frame's state is a subject token or unset (parseEventFrame).
		state := r.State
		if state == "" {
			state = string(lib.StateCompleted)
		}
		fmt.Fprintf(sb, "Task `%s`: **%s**; the answer is the delegated chain's result.\n\n", out.Root, state)
		sb.WriteString(capText(r.Text))
		sb.WriteString("\n")
		writeFollowed(sb, out.Followed)
		return
	}
	if out.ChainPending {
		// The root's own text ("delegated to <profile>") is the step that
		// handed the work on, not the answer: shown as such, on one line.
		fmt.Fprintf(sb, "Task `%s`: **%s**; it delegated, and the delegated chain has not answered yet.\n", out.Root, statusPending)
		if step := taskResultText(out.Task); step != "" {
			fmt.Fprintf(sb, "\nThe root's delegation step, not the answer: %s\n", inerttext.Cell(step))
		}
		writeFollowed(sb, out.Followed)
		return
	}
	if len(out.Followed) == 0 || out.AnswerFrom == nil || *out.AnswerFrom == out.Root {
		writeTask(sb, out.Root, out.Task)
		if out.Unfollowed {
			sb.WriteString("\nThis is a re-read of a finished turn: its delegated tasks were not followed live, so their answers " +
				"are not shown here; read them with task_control get on each child task.\n")
		}
		writeFollowed(sb, out.Followed)
		return
	}
	state := "no events yet"
	if out.Task != nil {
		state = string(out.Task.State)
	}
	fmt.Fprintf(sb, "Task `%s`: **%s**; the answer came from a delegated task.\n\n", out.Root, state)
	writeTask(sb, *out.AnswerFrom, out.Answer)
	writeFollowed(sb, out.Followed)
}

func writeFollowed(sb *strings.Builder, followed []FollowedTask) {
	if len(followed) == 0 {
		return
	}
	sb.WriteString("\nDelegated tasks:\n")
	for _, f := range followed {
		switch {
		case f.Err != nil:
			fmt.Fprintf(sb, "- `%s`: not read (%s)\n", f.Ref, inerttext.Cell(f.Err.Error()))
		case f.Task == nil:
			fmt.Fprintf(sb, "- `%s`: no events yet\n", f.Ref)
		default:
			fmt.Fprintf(sb, "- `%s`: %s\n", f.Ref, f.Task.State)
		}
	}
}

func artifactText(t *lib.Task, name string) string {
	a := t.Artifact(name)
	if a == nil {
		return ""
	}
	return partsText(a.Parts)
}

func partsText(parts []lib.Part) string {
	var sb strings.Builder
	for _, p := range parts {
		if p.Text != "" {
			sb.WriteString(p.Text)
		}
	}
	return strings.TrimSpace(sb.String())
}

func lastLine(s string) string {
	s = strings.TrimSpace(s)
	if i := strings.LastIndex(s, "\n"); i >= 0 {
		return s[i+1:]
	}
	return s
}

func capText(s string) string {
	return cutText(s, "\n\n…(answer shortened; the full answer is on the task)")
}

// cutText cuts s to maxAnswerBytes on a rune boundary, marking the cut with
// suffix.
func cutText(s, suffix string) string {
	if len(s) <= maxAnswerBytes {
		return s
	}
	cut := maxAnswerBytes
	for cut > 0 && !utf8.RuneStart(s[cut]) {
		cut--
	}
	return s[:cut] + suffix
}
