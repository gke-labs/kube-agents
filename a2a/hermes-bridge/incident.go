package hermesbridge

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A pushed report, attached to the reply under it. The relay
// (session_kv_server.relay_cron_report) stores every scheduled report it
// posts, and the kanban notifier (kanban_notifier.store_incident_report) a
// card's report that invites a reply, against the thread it landed in, in
// session-kv's `incidents` table, so a reply there is answered by an agent
// that has the report. Under
// spec.mode today that read is the Hermes gateway's incident_context hook
// (agents/platform/plugins/incident_context); under next a reply arrives on
// the A2A gateway and reaches Hermes through this executor, which never runs
// that hook. So before a task's first turn the bridge makes the same lookup,
// at the same server, and frames the report the same way. First, though,
// the report the A2A gateway relays on the submission (a pushedReport part,
// lib.PushedReportOf), which needs no store; the lookup serves a reply the
// relay did not.
const (
	// incidentSourceLogKey is the key of the attach log lines for the
	// incident source of the attached report: the source of the stored row,
	// or the one the gateway relayed (lib.PushedReport.IncidentSource). One
	// key, so a reader of the log finds the source on either path.
	incidentSourceLogKey = "source"
	// incidentPath is session-kv's lookup, by the chat and thread a report
	// was stored against.
	incidentPath = "/v1/incidents/by-thread"
	// incidentApplyPath records a human's `apply` in an incident's thread
	// for the recurrence hold (incident_context.APPLY_PATH, #4381).
	incidentApplyPath = "/v1/incidents/apply"
	// incidentTimeout bounds one lookup, as the hook's does; the store is
	// local and the turn waits on it.
	incidentTimeout = 2 * time.Second
	// incidentReplyOpen and incidentReplyClose fence the report, and
	// incidentReplyUser leads the user's words: lib's report frame, which
	// the a2a-worker uses too. incident_context._reply_text spells all three
	// the same way, and TestIncidentFrame_MatchesTheIncidentContextHook
	// reads that file to keep lib in step.
	incidentReplyOpen  = lib.ReportFrameOpen
	incidentReplyClose = lib.ReportFrameClose
	incidentReplyUser  = lib.ReportFrameUser
	// The thread shapes a chat conversation key carries. A Slack home-channel
	// thread is slack:<channel>/<ts>, stored as (channel, ts); a Google Chat
	// thread is gchat:spaces/<s>/threads/<t>, or gchat:dm/spaces/<s>/threads/<t>
	// when the home is a DM space, stored either way as (spaces/<s>, the
	// thread name). A Slack DM, a whole Google Chat DM or a bare space has no
	// stored report of this shape. The DM and thread shapes are lib's
	// (SlackDMKeyPrefix, GchatDMKeyPrefix, GchatThreadsSep). A Teams key is
	// the conversation id, and only a channel thread carries ";messageid="
	// (lib.TeamsThreadToken), so a key without it is shared by every message
	// in that conversation (lib.WholeConversationKey).
	incidentSlackPrefix = "slack:"
	incidentGchatPrefix = "gchat:"
	incidentTeamsPrefix = lib.TeamsKeyPrefix
	// incidentReplyTaskSep joins a console conversation's key and the task
	// of the turn that filed a card in the row the notifier stores for the
	// card's report (kanban_event_routing.CONSOLE_THREAD_TASK_SEP).
	incidentReplyTaskSep = "#"
)

// incidentTokens are the template tokens a stored report is stripped of
// before it is spliced ahead of the user's words (lib.ReportTokens), here so
// the hook test can compare them with incident_context._TOKENS.
var incidentTokens = func() []struct {
	pattern     *regexp.Regexp
	replacement string
} {
	var out []struct {
		pattern     *regexp.Regexp
		replacement string
	}
	for _, t := range lib.ReportTokens() {
		out = append(out, struct {
			pattern     *regexp.Regexp
			replacement string
		}{t.Pattern, t.Replacement})
	}
	return out
}()

// errNoIncident is a lookup that found no stored report: nothing is attached
// and nothing is wrong.
var errNoIncident = errors.New("no report stored for this thread")

// incidentAddress is one (chat_id, thread_id) a report may be stored under.
type incidentAddress struct {
	chatID, threadID string
}

// incidentAddresses are the rows a reply in conversation key, answered by
// Hermes session sessionID, may be a reply to, in lookup order:
// (sessionID, key#replyTo) when the reply names the task whose report it
// answers, the notifier's key for a card's report posted into a console
// conversation; the thread the key names, where the relay stores a
// scheduled report and the notifier the triage card's report under an
// alert; then (sessionID, key), the notifier's key for a card's report
// posted into a Slack, Google Chat or Teams conversation. A console reply naming
// no task does not reach the console row, whose key carries the task.
//
// A key that names a whole conversation rather than a thread takes none:
// a Google Chat space with no thread, a thread-less Slack DM, a Teams
// personal or group chat (any Teams key without a channel thread's
// ;messageid= suffix), and the thread-less Google Chat DM key, which is the legacy and openDirect shape
// (a Google Chat DM ask keys its own thread). Every later message
// under such a key shares it and the session, so a row stored under it
// would be spliced ahead of every question for the row's life, and the
// first card's report would answer a reply to the second's. The hook never
// had this, since it looks up the message's own thread.
func incidentAddresses(key, sessionID, replyTo string) []incidentAddress {
	key = strings.TrimSpace(key)
	if key == "" || lib.WholeConversationKey(key) {
		return nil
	}
	var out []incidentAddress
	if replyTo != "" && sessionID != "" {
		out = append(out, incidentAddress{chatID: sessionID, threadID: key + incidentReplyTaskSep + replyTo})
	}
	if thread, ok := incidentThread(key); ok {
		out = append(out, thread)
	}
	if sessionID != "" {
		out = append(out, incidentAddress{chatID: sessionID, threadID: key})
	}
	return out
}

// incidentThread is the stored address of a home-channel thread's post, when
// key names one.
func incidentThread(key string) (incidentAddress, bool) {
	if !lib.ThreadKeyedConversation(key) {
		return incidentAddress{}, false
	}
	switch {
	case strings.HasPrefix(key, lib.SlackDMKeyPrefix):
		// A thread in a Slack DM is one conversation per thread, but no
		// home-channel post was stored for it.
		return incidentAddress{}, false
	case strings.HasPrefix(key, incidentSlackPrefix):
		channel, ts, ok := strings.Cut(key[len(incidentSlackPrefix):], "/")
		if !ok || channel == "" || ts == "" {
			return incidentAddress{}, false
		}
		return incidentAddress{chatID: channel, threadID: ts}, true
	case strings.HasPrefix(key, incidentGchatPrefix):
		// A thread in a DM home is keyed gchat:dm/<thread name>; the relay
		// stores it by the thread name alone, as in any space.
		thread := strings.TrimPrefix(strings.TrimPrefix(key, lib.GchatDMKeyPrefix), incidentGchatPrefix)
		space, _, ok := strings.Cut(thread, lib.GchatThreadsSep)
		if !ok || space == "" {
			return incidentAddress{}, false
		}
		return incidentAddress{chatID: space, threadID: thread}, true
	case strings.HasPrefix(key, incidentTeamsPrefix):
		// A Teams channel thread is its own conversation id; the relay
		// stores the row under (thread, thread), since _thread_chat_id has
		// no chat to split off a Teams id.
		thread := key[len(incidentTeamsPrefix):]
		if !strings.Contains(strings.ToLower(thread), lib.TeamsThreadToken) {
			return incidentAddress{}, false
		}
		return incidentAddress{chatID: thread, threadID: thread}, true
	}
	return incidentAddress{}, false
}

// attachPushedReport returns prompt with the report the reply is under
// ahead of it, framed as untrusted data: the report the gateway relayed on
// the submission (a pushedReport part, kept from the notify post it made
// into the conversation), else the first one stored in session-kv at the
// conversation's addresses (incidentAddresses, in order). The prompt is
// unchanged when the submission carries no report and the bridge has no
// route store, the conversation names no thread, no report is stored, or
// the lookup fails. A failed lookup is logged and the turn goes on without
// the report, as the hook's does: a reply the agent has to find its way
// back from beats one it never answers (when that lookup was the relayed
// `a2a-triage` read below, the relayed report is still attached as before).
//
// An `apply` (lib.IsIncidentApply) acts only on a report that offers a fix
// (lib.IncidentOffersFix):
//   - A relayed report other than lib.IncidentSourceTriage is acted on only
//     when its own incident source and text offer a fix; under any other the
//     apply is refused, with no read of the store. The relay's source is the one the gateway kept with
//     the post (lib.PushedReport.Source): a kanban card's report carries the
//     card relay's source, so an apply under it is acted on. Under a relayed
//     lib.IncidentSourceTriage report the reply is judged against the stored
//     triage row at the home thread (the first report kept) first, and an
//     apply acts on that row when it offers a fix, refused when it doesn't
//     or when there is no such row: the store keeps a thread's first triage
//     report and the gateway relays each one. So a colon or label apply
//     naming the first report's option is not framed as ordinary chat under
//     a newer relayed report.
//   - Under a stored report, when the first row found offers no fix, the
//     apply acts on the first row at the remaining addresses that does.
//
// A refused apply records nothing. It gets lib.IncidentApplyRefusedReply,
// or, when the stored row offers a fix and the apply either names an option
// of a relayed a2a-triage report that the stored row lacks, or names no
// option's title under a relay of another report than the stored one,
// lib.IncidentApplyNotStoredOptionReply.
// Any other reply gets the relayed report, or the first row found, as
// before.
func (b *Bridge) attachPushedReport(ctx context.Context, sessionID string, env *lib.Envelope, parts []lib.Part, prompt string) string {
	auth, err := parseRouteAuthority(env)
	if err != nil {
		return prompt
	}
	key := strings.TrimSpace(auth.Audience.Conversation)
	// The part is read only for a key that is looked up at all.
	replyTo := ""
	if key != "" && !lib.WholeConversationKey(key) {
		replyTo = b.incidentReplyTo(env, parts)
	}
	addrs := incidentAddresses(key, sessionID, replyTo)
	home, hasHome := incidentThread(key)
	offersFix := func(r storedIncident) bool {
		return lib.IsIncidentApply(prompt, r.report) && lib.IncidentOffersFix(r.source, r.report)
	}
	if report, ok := b.relayedReport(env, parts); ok {
		apply := lib.IsIncidentApply(prompt, report.Text)
		if report.Source() == lib.IncidentSourceTriage && (apply || lib.MayBeIncidentApply(prompt)) {
			// The gateway relays every triage report in the thread that
			// passes its gate, but the store keeps the first (first-wins),
			// so an apply acts on the stored row, never on relayed text
			// the store did not keep. Only a triage row at the home
			// thread, where the gateway keeps it (keepIncident), is that
			// row: another apply source's row in the thread, such as the
			// kanban notifier's card, is not the report relayed here.
			//
			// Whether the reply is an apply is judged against that row
			// first, then against the relayed text: a button or colon form
			// names an option only the stored report may have, when the
			// relayed one is a later report with other options. A reply of
			// that shape that is an apply under neither goes on as any
			// other reply under the relayed report.
			//
			// An apply under the relayed text that the stored row, offering
			// a fix, does not take as its apply names an option only a
			// later report has: it is refused with the stored row's options,
			// not as a report that offers no fix. So is one that names no
			// option's title under a relay of another report (otherReport).
			var incident storedIncident
			stored := false
			if hasHome {
				triage := func(r storedIncident) bool { return r.source == lib.IncidentSourceTriage }
				incident, _, stored = b.findIncident(ctx, env, sessionID, []incidentAddress{home}, triage)
			}
			found := stored && lib.IsIncidentApply(prompt, incident.report)
			// A relay of another report than the stored one may itself ask
			// for `apply Option B`. A reply that names no option's title
			// reads the same under both, so it is not taken as an apply of
			// the stored report the user may not be looking at.
			otherReport := stored && strings.TrimSpace(incident.report) != strings.TrimSpace(report.Text)
			switch {
			case found && !lib.IncidentOffersFix(incident.source, incident.report):
				return b.refuseIncidentApply(env, sessionID, key, incident.source, prompt)
			case found && otherReport && !lib.IncidentApplyNamesOption(prompt, incident.report):
				b.cfg.Logger.Info("apply not acted on: it names no option of the thread's stored triage report by its title",
					"task", env.TaskID, "session", sessionID, "conversation", key, incidentSourceLogKey, incident.source)
				return lib.IncidentApplyNotStoredOptionReply(prompt, incident.report)
			case found:
				b.cfg.Logger.Info("pushed report attached to the reply under it",
					"task", env.TaskID, "session", sessionID, "chat", home.chatID, "thread", home.threadID,
					"bytes", len(incident.report), incidentSourceLogKey, incident.source)
				b.recordIncidentApply(ctx, env, sessionID, key)
				return incidentReply(incident.report, prompt)
			case apply && stored && lib.IncidentOffersFix(incident.source, incident.report):
				b.cfg.Logger.Info("apply not acted on: it names no option of the thread's stored triage report",
					"task", env.TaskID, "session", sessionID, "conversation", key, incidentSourceLogKey, incident.source)
				return lib.IncidentApplyNotStoredOptionReply(prompt, incident.report)
			case apply:
				return b.refuseIncidentApply(env, sessionID, key, report.Source(), prompt)
			}
		}
		if !apply || lib.IncidentOffersFix(report.Source(), report.Text) {
			b.cfg.Logger.Info("pushed report attached from the gateway's relay",
				"task", env.TaskID, "session", sessionID, "conversation", key, "reportTask", report.TaskID, "bytes", len(report.Text),
				incidentSourceLogKey, report.Source())
			if apply {
				b.recordIncidentApply(ctx, env, sessionID, key)
			}
			return incidentReply(report.Text, prompt)
		}
		return b.refuseIncidentApply(env, sessionID, key, report.Source(), prompt)
	}
	first, addr, ok := b.findIncident(ctx, env, sessionID, addrs, func(storedIncident) bool { return true })
	if !ok {
		return prompt
	}
	if lib.MayBeIncidentApply(prompt) && !lib.IncidentOffersFix(first.source, first.report) {
		// Whether the reply is an apply depends on the report: a button or
		// colon form names an option only the card's report has. So look
		// for a row that offers a fix and takes this reply as its apply
		// before deciding from the first row alone.
		// The scan resumes after the first row's address: every address
		// before it held no row, and its own row offers no fix.
		if incident, at, found := b.findIncident(ctx, env, sessionID, addrsAfter(addrs, addr), offersFix); found {
			first, addr = incident, at
		} else if lib.IsIncidentApply(prompt, first.report) {
			return b.refuseIncidentApply(env, sessionID, key, first.source, prompt)
		}
	}
	b.cfg.Logger.Info("pushed report attached to the reply under it",
		"task", env.TaskID, "session", sessionID, "chat", addr.chatID, "thread", addr.threadID,
		"bytes", len(first.report), incidentSourceLogKey, first.source)
	if lib.IsIncidentApply(prompt, first.report) && hasHome && addr == home {
		b.recordIncidentApply(ctx, env, sessionID, key)
	}
	return incidentReply(first.report, prompt)
}

// refuseIncidentApply is the prompt of an `apply` under a report that
// offers nothing to apply: the user's words under
// lib.IncidentReportNothingToApply, nothing recorded.
func (b *Bridge) refuseIncidentApply(env *lib.Envelope, sessionID, key, source, prompt string) string {
	b.cfg.Logger.Info("apply not acted on: the report in its thread offers nothing to apply",
		"task", env.TaskID, "session", sessionID, "conversation", key, incidentSourceLogKey, source)
	return lib.IncidentApplyRefusedReply(prompt)
}

// addrsAfter is the addresses in addrs after addr, in order: empty when addr
// is the last or isn't in addrs.
func addrsAfter(addrs []incidentAddress, addr incidentAddress) []incidentAddress {
	for i, a := range addrs {
		if a == addr {
			return addrs[i+1:]
		}
	}
	return nil
}

// findIncident is the first report stored at addrs, in order, that accept
// takes, with its address, when the bridge has a route store. A failed
// lookup is logged and ends the search with none.
func (b *Bridge) findIncident(ctx context.Context, env *lib.Envelope, sessionID string, addrs []incidentAddress, accept func(storedIncident) bool) (storedIncident, incidentAddress, bool) {
	if b.cfg.RouteURL == "" || strings.TrimSpace(b.cfg.RouteKey) == "" {
		return storedIncident{}, incidentAddress{}, false
	}
	for _, addr := range addrs {
		incident, err := b.getIncident(ctx, addr)
		if errors.Is(err, errNoIncident) {
			continue
		}
		if err != nil {
			b.cfg.Logger.Warn("pushed report not attached; the turn runs without it",
				"task", env.TaskID, "session", sessionID, "chat", addr.chatID, "thread", addr.threadID, "err", err)
			return storedIncident{}, incidentAddress{}, false
		}
		if accept(incident) {
			return incident, addr, true
		}
	}
	return storedIncident{}, incidentAddress{}, false
}

// relayedReport is the report the gateway put on the submission, when it
// did. A part the gateway would not have written (lib.PushedReportOf) is
// logged and read as none, so the turn looks the report up instead.
func (b *Bridge) relayedReport(env *lib.Envelope, parts []lib.Part) (lib.PushedReport, bool) {
	r, found, err := lib.PushedReportOf(parts)
	if err != nil {
		b.cfg.Logger.Warn("pushedReport part ignored; the turn looks the report up instead", "task", env.TaskID, "err", err)
		return lib.PushedReport{}, false
	}
	return r, found
}

// incidentReplyTo is the task the submission's replyTo part names, or "":
// no part, or one the gateway would not have written (lib.ReplyToOf), which
// is logged and read as none, so the turn runs on the other addresses.
func (b *Bridge) incidentReplyTo(env *lib.Envelope, parts []lib.Part) string {
	r, found, err := lib.ReplyToOf(parts)
	if err != nil {
		b.cfg.Logger.Warn("replyTo part ignored; the turn looks for its report by conversation alone", "task", env.TaskID, "err", err)
		return ""
	}
	if !found {
		return ""
	}
	return r.TaskID
}

// recordIncidentApply records a human's `apply` of the report the reply is
// under, so the recurrence hold counts the fix card the turn files (#4381):
// the hook's _post(APPLY_PATH, ...), which this path never runs.
//
// Only at the home-channel thread key names (incidentThread): that is where
// the alert's incident row is, and the hold reads applies at the incident
// session's own thread, so a row at a session-keyed address would be read by
// nothing. The card is named by the address a card filed in this session
// carries on a Slack, Google Chat or Teams conversation, (session, key)
// (kanban_event_routing._conversation_route), since that, not the
// incident's thread, is the subscription the hold has to find. Best effort,
// as the hook's is: a failure is logged and the turn goes on.
func (b *Bridge) recordIncidentApply(ctx context.Context, env *lib.Envelope, sessionID, key string) {
	if b.cfg.RouteURL == "" || strings.TrimSpace(b.cfg.RouteKey) == "" {
		return
	}
	addr, ok := incidentThread(key)
	if !ok {
		return
	}
	err := b.postIncidentApply(ctx, addr, sessionID, key)
	switch {
	case errors.Is(err, errNoIncident):
		b.cfg.Logger.Info("apply not recorded: no incident in the reply's thread",
			"task", env.TaskID, "session", sessionID, "chat", addr.chatID, "thread", addr.threadID)
	case err != nil:
		b.cfg.Logger.Warn("apply not recorded; a recurrence while its fix is in review will be triaged again",
			"task", env.TaskID, "session", sessionID, "chat", addr.chatID, "thread", addr.threadID, "err", err)
	default:
		b.cfg.Logger.Info("apply recorded for the recurrence hold",
			"task", env.TaskID, "session", sessionID, "chat", addr.chatID, "thread", addr.threadID)
	}
}

// postIncidentApply records one apply at addr, or errNoIncident.
func (b *Bridge) postIncidentApply(ctx context.Context, addr incidentAddress, sessionID, key string) error {
	body, err := json.Marshal(map[string]string{
		"chat_id": addr.chatID, "thread_id": addr.threadID,
		"card_chat_id": sessionID, "card_thread_id": key,
	})
	if err != nil {
		return err
	}
	target := strings.TrimRight(b.cfg.RouteURL, "/") + incidentApplyPath
	resp, cancel, err := b.storeDo(ctx, incidentTimeout, func(ctx context.Context) (*http.Request, error) {
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, target, bytes.NewReader(body))
		if err != nil {
			return nil, err
		}
		req.Header.Set("Authorization", "Bearer "+b.cfg.RouteKey)
		req.Header.Set("Content-Type", "application/json")
		return req, nil
	})
	if err != nil {
		return err
	}
	defer cancel()
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound {
		return errNoIncident
	}
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, routeErrorTailBytes))
		return fmt.Errorf("HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	return nil
}

// storedIncident is a thread's stored report as getIncident reads it: the
// text, and the source of its row, session-kv's name for the writer
// (lib.IncidentSourceAlert for the post of an alert route's run). A store
// whose answer names no source reads as "".
type storedIncident struct {
	report string
	source string
}

// getIncident reads the report stored at addr with the source of its row,
// or errNoIncident.
func (b *Bridge) getIncident(ctx context.Context, addr incidentAddress) (storedIncident, error) {
	q := url.Values{"chat_id": {addr.chatID}, "thread_id": {addr.threadID}}
	target := strings.TrimRight(b.cfg.RouteURL, "/") + incidentPath + "?" + q.Encode()
	resp, cancel, err := b.storeDo(ctx, incidentTimeout, func(ctx context.Context) (*http.Request, error) {
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, target, nil)
		if err != nil {
			return nil, err
		}
		req.Header.Set("Authorization", "Bearer "+b.cfg.RouteKey)
		return req, nil
	})
	if err != nil {
		return storedIncident{}, err
	}
	defer cancel()
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound {
		return storedIncident{}, errNoIncident
	}
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, routeErrorTailBytes))
		return storedIncident{}, fmt.Errorf("HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	var body struct {
		Report string `json:"report"`
		Source string `json:"source"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&body); err != nil {
		return storedIncident{}, fmt.Errorf("decoding the report: %w", err)
	}
	if body.Report == "" {
		return storedIncident{}, errNoIncident
	}
	return storedIncident{report: body.Report, source: body.Source}, nil
}

// incidentReply is incident_context._reply_text (lib.FrameReport): the
// report, blunted, fenced and labelled untrusted, then the user's words,
// which have the last say.
func incidentReply(report, userText string) string {
	return lib.FrameReport(report, userText)
}

// neutralizeIncident blunts every token in incidentTokens, whatever case it
// arrived in (incident_context._neutralize, lib.NeutralizeReport).
func neutralizeIncident(text string) string {
	return lib.NeutralizeReport(text)
}
