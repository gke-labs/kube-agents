package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"os"
	"slices"
	"sort"
	"strings"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nuid"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// notifyDefaultTimeout bounds the wait for the gateway's answer. The gateway
// answers once the first post has landed, which is one relay call (the
// gateway bounds each at 45s) plus any notify queued ahead of this one.
const notifyDefaultTimeout = 60 * time.Second

// notifyExitOutcomeUnknown is the exit status for "no answer in time": the
// post may still land, so a caller must not send it again. The agent-side
// callers read it (agents/platform/scripts/chat_notify.py,
// NOTIFY_OUTCOME_UNKNOWN); every other failure exits 1.
const notifyExitOutcomeUnknown = 3

// notifyPollInterval is how often the wait for an answer checks for a refusal.
const notifyPollInterval = 250 * time.Millisecond

// notifyPermissionsViolation is how the server spells a refused publish or
// subscribe in the error the client records (nats.go's PERMISSIONS_ERR).
const notifyPermissionsViolation = "permissions violation"

// errNotifyRefusedByBus marks a request the server refused for want of a grant.
var errNotifyRefusedByBus = errors.New("refused by the bus")

// errNotifyOutcomeUnknown marks the failure main reports with
// notifyExitOutcomeUnknown.
var errNotifyOutcomeUnknown = errors.New("outcome unknown")

// notifyExitRouteUnavailable is the exit status for "the route is not there
// right now": nothing subscribes on the subject (the gateway is restarting,
// or its route is not armed), the bus cannot be reached, or the gateway
// refused with retry (it is stopping, or couldn't read the conversation's
// record in time). Nothing was posted, and unlike a plain refusal it says
// nothing about the destination, so a caller that counts failures against a
// chat can wait instead (the kanban notifier's stand-in does). Every other
// failure exits 1.
const notifyExitRouteUnavailable = 4

// errNotifyRouteUnavailable marks the failure main reports with
// notifyExitRouteUnavailable.
var errNotifyRouteUnavailable = errors.New("route unavailable")

// notifyExitKept is the exit status for a home post the gateway refused for
// want of a home channel and kept for the digest it posts once one is set
// (NotifyReply.Kept). Nothing was posted now, and nothing is lost: a sender
// that re-sends on failure treats the post as handled.
const notifyExitKept = 5

// errNotifyKept marks the failure main reports with notifyExitKept.
var errNotifyKept = errors.New("kept for the digest")

// notifyUpdateMax bounds an --update key. The gateway keeps at most 16 per
// conversation or home thread (spec-a2a-payloads, "Card work after the task ends"); the
// senders pick short ones (plan-<card>-<serial>, question-<card>-<serial>,
// alert-<event session>).
const notifyUpdateMax = 128

const notifyUsage = `usage: a2a notify --platform <platform> [--thread <thread> | --conversation <key> --context <id>] [--blocks-file <path> | --chat-file <path>] [--update <key>] [--answer-to <key>] [--reply-to <task>] [--report [--source <name>]] [--timeout <d>] [--] [text]

Post text to the install's chat home channel through the A2A gateway: a new
thread, or a reply on --thread, which must be a thread of the home channel.
With --conversation and --context, post into that conversation instead (the
gateway's conversation key, and the context id its tasks carry): the gateway
posts only into a live conversation whose session record has that context.
--chat-file names a kube-agents.chat/v1 object to lay the post out with, the
text being its fallback; --update names the message: a later notify with the
same key, in the same conversation or home thread, edits that message instead of posting.
--answer-to, with --conversation, names the plan whose ask the post answers,
by its update key: the gateway draws the rating controls on it.
--reply-to names the gateway task whose turn filed the work the post reports
on; the console passes it on so its client can join the post to that turn.
--report, with --conversation, marks the post as a card's report, the one the
gateway keeps for a reply under it and the one a console client offers a reply under.
--source, with --report, names the incident source the sender stored the
card's report under (the kanban notifier's card relay sends kanban-triage). The
gateway keeps the report with it and relays it on the reply under the report
only when it is one the gateway lists; it keeps any other value as no source,
and posts as it would with none. A gateway from before the flag drops it and
keeps the report with no source.
Reads the text from stdin when it is omitted, or "-" with no "--" before it.
Prints the gateway's answer as JSON (message_id, the field hermes send --json
prints, thread_id, and chat_id on a home post). Exits 1 when nothing was posted, 3 when the gateway
did not answer in time (the post may still land), 4 when the route is not
there right now (nothing answering, the bus unreachable, or a refusal the
gateway marks retry; nothing posted), and 5 when the gateway refused a home
post for want of a home channel and kept it for the digest it posts once one
is set (nothing posted now).
`

func runNotify(args []string) error {
	fs := flag.NewFlagSet("notify", flag.ContinueOnError)
	fs.Usage = func() { fmt.Fprint(os.Stderr, notifyUsage) }
	platform := fs.String("platform", "", "chat platform: "+strings.Join(notifyPlatforms(), ", "))
	thread := fs.String("thread", "", "thread to reply on (default: a new thread in the home channel)")
	conversation := fs.String("conversation", "", "the gateway conversation to post into, instead of the home channel")
	contextID := fs.String("context", "", "the conversation's context id (with --conversation)")
	timeout := fs.Duration("timeout", notifyDefaultTimeout, "how long to wait for the gateway's answer")
	blocksFile := fs.String("blocks-file", "", "a JSON array of Slack Block Kit blocks to post as one message, with the text as its fallback (Slack only)")
	chatFile := fs.String("chat-file", "", "a kube-agents.chat/v1 JSON object to lay the post out with, the text as its fallback")
	update := fs.String("update", "", "a key naming the message: a later notify with the same key edits it in place")
	answerTo := fs.String("answer-to", "", "the update key of the plan whose ask this post answers (with --conversation): rating controls go on it")
	replyTo := fs.String("reply-to", "", "the gateway task whose turn filed the work this reports on (with --conversation)")
	report := fs.Bool("report", false, "mark the post as a card's report, kept by the gateway for a reply under it (with --conversation)")
	source := fs.String("source", "", "the incident source the card's report was stored under (with --report)")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *blocksFile != "" && *chatFile != "" {
		return errors.New("notify: --blocks-file or --chat-file, not both")
	}
	if len(*update) > notifyUpdateMax || strings.TrimSpace(*update) != *update {
		return fmt.Errorf("notify: --update must be at most %d characters with no surrounding space", notifyUpdateMax)
	}
	subject, ok := lib.NotifySubjects[*platform]
	if !ok {
		return fmt.Errorf("notify: --platform must be one of %s", strings.Join(notifyPlatforms(), ", "))
	}
	if (*conversation == "") != (*contextID == "") {
		return errors.New("notify: --conversation and --context go together")
	}
	if *conversation != "" && *thread != "" {
		return errors.New("notify: --thread or --conversation, not both")
	}
	if *answerTo != "" && *conversation == "" {
		return errors.New("notify: --answer-to goes with --conversation")
	}
	if len(*answerTo) > notifyUpdateMax || strings.TrimSpace(*answerTo) != *answerTo {
		return fmt.Errorf("notify: --answer-to must be at most %d characters with no surrounding space", notifyUpdateMax)
	}
	if *replyTo != "" && (*conversation == "" || !lib.ValidSubjectToken(*replyTo)) {
		return errors.New("notify: --reply-to takes a task id, with --conversation")
	}
	if *report && *conversation == "" {
		return errors.New("notify: --report goes with --conversation")
	}
	if *source != "" && !*report {
		return errors.New("notify: --source goes with --report")
	}
	// flag drops the "--" it stops at, so whether one was given is read from
	// the raw arguments: after it, a lone "-" is text, not "read stdin".
	text, err := notifyText(fs.Args(), slices.Contains(args, "--"), os.Stdin)
	if err != nil {
		return err
	}
	req := lib.NotifyRequest{Text: text, Thread: *thread, WaitMillis: timeout.Milliseconds(),
		Conversation: *conversation, ContextID: *contextID}
	if *blocksFile != "" {
		raw, err := os.ReadFile(*blocksFile)
		if err != nil {
			return fmt.Errorf("notify: --blocks-file: %w", err)
		}
		if !json.Valid(raw) {
			return fmt.Errorf("notify: --blocks-file %s is not JSON", *blocksFile)
		}
		req.Blocks = raw
	}
	if *chatFile != "" {
		raw, err := os.ReadFile(*chatFile)
		if err != nil {
			return fmt.Errorf("notify: --chat-file: %w", err)
		}
		var obj map[string]json.RawMessage
		if err := json.Unmarshal(raw, &obj); err != nil || obj == nil {
			return fmt.Errorf("notify: --chat-file %s is not a JSON object", *chatFile)
		}
		req.Chat = raw
	}
	req.Update = *update
	req.AnswerTo = *answerTo
	req.ReplyTo = *replyTo
	req.Report = *report
	req.Source = *source
	body, err := json.Marshal(req)
	if err != nil {
		return err
	}

	ctx, cancel := cliContext()
	defer cancel()
	client, err := connect(ctx, "notify")
	if err != nil && busUnreachable(err) {
		return fmt.Errorf("notify: cannot reach the bus: %v: %w", err, errNotifyRouteUnavailable)
	}
	if err != nil {
		// A refused login or a missing setting will not fix itself by
		// waiting: a refusal, not "the route is not there right now".
		return fmt.Errorf("notify: %w", err)
	}
	defer client.Close()
	nc := client.Conn()

	// The answer comes back on chat.notify.reply.agent.<id>, the one reply
	// namespace the gateway may publish to, rather than on this client's
	// _INBOX: the agent reads its JetStream replies there, and the grant
	// keeps the gateway out of it.
	reply := lib.NotifyReplyPrefix + nuid.Next()
	in, err := nc.SubscribeSync(reply)
	if err != nil {
		return fmt.Errorf("notify: subscribe %s: %w", reply, err)
	}
	defer func() { _ = in.Unsubscribe() }()
	// A refused subscribe is reported only asynchronously, and the publish
	// after it would still reach the gateway, which would post into a reply
	// namespace this client cannot hear. Flush first, so a refusal here is
	// known before anything is sent and "nothing was posted" stays true.
	if err := nc.Flush(); err != nil {
		return fmt.Errorf("notify: flush: %w", err)
	}
	if busRefused(nc) {
		return fmt.Errorf("notify: the bus refused the reply subscription, so nothing was sent: %v", nc.LastError())
	}
	if err := nc.PublishRequest(subject, reply, body); err != nil {
		return fmt.Errorf("notify: publish: %w", err)
	}
	if err := nc.Flush(); err != nil {
		return fmt.Errorf("notify: flush: %w", err)
	}
	msg, err := awaitAnswer(nc, in, *timeout)
	if errors.Is(err, errNotifyRefusedByBus) {
		return fmt.Errorf("notify: the bus refused it, so nothing was posted: %v", nc.LastError())
	}
	if errors.Is(err, nats.ErrTimeout) {
		return fmt.Errorf("notify: no answer from the gateway on %s within %s; the post may still land: %w",
			subject, *timeout, errNotifyOutcomeUnknown)
	}
	if errors.Is(err, nats.ErrNoResponders) {
		// Nothing subscribes on the subject, so the gateway's route is not
		// armed (another backend, a malformed home channel, or the gateway
		// down). Nothing was posted.
		return fmt.Errorf("notify: nothing is answering on %s; the gateway's notify route is not armed: %w",
			subject, errNotifyRouteUnavailable)
	}
	if err != nil {
		return fmt.Errorf("notify: no answer from the gateway on %s: %w", subject, err)
	}
	var answer lib.NotifyReply
	if err := json.Unmarshal(msg.Data, &answer); err != nil {
		return fmt.Errorf("notify: unreadable answer: %w", err)
	}
	fmt.Println(string(msg.Data))
	if answer.Kept {
		return fmt.Errorf("notify: the gateway posted nothing: %s: %w", answer.Error, errNotifyKept)
	}
	if answer.Error != "" && answer.MessageID == "" && answer.Retry {
		// Nothing was posted and the same request may land later: the same
		// exit as no route, which a sender waits out.
		return fmt.Errorf("notify: the gateway posted nothing, for now: %s: %w", answer.Error, errNotifyRouteUnavailable)
	}
	if answer.Error != "" && answer.MessageID == "" {
		return fmt.Errorf("notify: the gateway posted nothing: %s", answer.Error)
	}
	if answer.Error != "" {
		fmt.Fprintf(os.Stderr, "a2a: notify: posted partly: %s\n", answer.Error)
	}
	return nil
}

// awaitAnswer waits for the gateway's answer in short slices, checking between
// them whether the server refused the request. A publish or subscribe the
// principal is not granted is dropped by the server and reported only to the
// connection's async error, never as an error from PublishRequest or
// SubscribeSync, so without this a refusal would wait out the whole timeout
// and read as "may have posted" (exit 3), which the alert path records as sent.
func awaitAnswer(nc *nats.Conn, in *nats.Subscription, timeout time.Duration) (*nats.Msg, error) {
	deadline := time.Now().Add(timeout)
	for {
		if busRefused(nc) {
			return nil, errNotifyRefusedByBus
		}
		wait := time.Until(deadline)
		if wait <= 0 {
			return nil, nats.ErrTimeout
		}
		msg, err := in.NextMsg(min(wait, notifyPollInterval))
		if errors.Is(err, nats.ErrTimeout) {
			continue
		}
		return msg, err
	}
}

// busRefused reports whether the server has refused something this connection
// sent: a permissions violation, which reaches only the async error.
func busRefused(nc *nats.Conn) bool {
	last := nc.LastError()
	return errors.Is(last, nats.ErrPermissionViolation) ||
		(last != nil && strings.Contains(strings.ToLower(last.Error()), notifyPermissionsViolation))
}

// busUnreachable reports whether a connect failure is the bus not being
// reachable (no server answering, a refused or timed-out dial) as opposed to
// the bus refusing this client or the client being misconfigured.
func busUnreachable(err error) bool {
	if errors.Is(err, nats.ErrAuthorization) || errors.Is(err, nats.ErrAuthExpired) ||
		errors.Is(err, nats.ErrAuthRevoked) || errors.Is(err, nats.ErrPermissionViolation) {
		return false
	}
	var opErr *net.OpError
	return errors.Is(err, nats.ErrNoServers) || errors.Is(err, nats.ErrTimeout) ||
		errors.Is(err, context.DeadlineExceeded) || errors.As(err, &opErr)
}

// notifyText is the positional text, or stdin when it is absent, or "-" with
// no "--" before it.
func notifyText(args []string, terminated bool, stdin io.Reader) (string, error) {
	switch {
	case len(args) > 1:
		return "", errors.New("notify: one text argument (quote it), or none to read stdin")
	case len(args) == 1 && (terminated || args[0] != "-"):
		return args[0], nil
	}
	data, err := io.ReadAll(stdin)
	if err != nil {
		return "", fmt.Errorf("notify: reading stdin: %w", err)
	}
	return string(data), nil
}

func notifyPlatforms() []string {
	names := make([]string, 0, len(lib.NotifySubjects))
	for name := range lib.NotifySubjects {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}
