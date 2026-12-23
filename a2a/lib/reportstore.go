package lib

import (
	"crypto/sha256"
	"encoding/hex"
	"strings"
	"time"
)

// A pushed report at rest: one row per (chat_id, thread_id) in the gateway's
// session-state bucket, under ReportKeyPrefix, so a reply under the report
// still finds it after the process that posted it is gone. The gateway is
// the only reader and writer of these rows, as of every value in that
// bucket. An executor (the session worker, and the hermes-bridge once its
// session-kv lookup retires) gets a report only as the pushedReport part
// the gateway attaches to a turn (PushedReportPart), never by reading the
// bucket, so no executor needs a grant on KV_session-state. Gateways older than the rows read only "sessions.>" and exact
// keys there, so they never see one.
//
// The address mirrors the hermes-bridge's session-kv incident row
// (a2a/hermes-bridge/incident.go, incidentAddresses): the same
// (chat_id, thread_id) a home-channel thread's report is stored under there
// is the one it is stored under here, so a report written by either is
// found by the same lookup order.
const (
	// ReportKeyPrefix leads every report row's key. One token, beside
	// "sessions.", "tasks." and "refused.", so a filtered listing of any of
	// those never returns a report row, and "report.>" lists them all.
	ReportKeyPrefix = "report."
	// ReportKeysFilter lists every report row.
	ReportKeysFilter = ReportKeyPrefix + ">"
	// ReportReplyTaskSep joins a console conversation's key and the task a
	// report is on, as the thread id of the row kept for it: the bridge's
	// incidentReplyTaskSep (kanban_event_routing.CONSOLE_THREAD_TASK_SEP).
	ReportReplyTaskSep = "#"
)

// The sources a report row names. A writer replaces only a row its own
// source wrote, so two writers sharing an address can't overwrite each
// other's reports. Further sources are added beside these.
const (
	// ReportSourceRelay is the gateway's relay of the reports the notify
	// route posted (a2a/gateway/reports.go).
	ReportSourceRelay = "relay"
)

// ReportRecord is one report row's value.
type ReportRecord struct {
	// Text is the report as it was posted, cut to PushedReportTextCap.
	Text string `json:"text"`
	// Source is the writer that stored the row (ReportSource*).
	Source string `json:"source"`
	// PostedAt is when the report was posted; it encodes as RFC 3339, with
	// the fraction of a second when there is one.
	PostedAt time.Time `json:"posted_at"`
	// Conversation is the gateway conversation key the report was posted
	// into.
	Conversation string `json:"conversation"`
	// Root is the task the report was on, the root of its chain; "" when
	// the report named none.
	Root string `json:"root"`
	// ChatID and ThreadID are the row's address (ReportAddress), stored so
	// a read can check the row it got is the one it asked for.
	ChatID   string `json:"chat_id"`
	ThreadID string `json:"thread_id"`
	// MessageID is the id of the message the report was posted as, as the
	// chat backend's post returned it; "" when the report was kept with
	// none, and on a row written before the field existed. The gateway
	// reads it for one question alone: whether a click on a choice marked
	// chatmsg.Choice.NewestOnly was made on the post of the thread's newest
	// report. The report a turn carries is never chosen by it.
	MessageID string `json:"message_id,omitempty"`
	// IncidentSource is the incident source of the run that posted the
	// report (PushedReport.IncidentSource): IncidentSourceAlert for the
	// post of an alert route's run; "" for each other report, and on a row
	// written before the field existed. It is not Source, which names the
	// writer of this row. The gateway reads it back so that a report read
	// from the bucket is relayed with the mark that it was kept with.
	IncidentSource string `json:"incident_source,omitempty"`
	// CardSource is the source the card relay named for a kanban card's
	// report (PushedReport.CardSource), one of CardReportSources; "" for
	// each other report, and on a row written before the field. A field of
	// its own for the reason PushedReport.CardSource is: a gateway from
	// before it ignores it, and relays the row's report with no source.
	CardSource string `json:"card_source,omitempty"`
	// Epoch is the gateway term that wrote the row, which fences a deposed
	// gateway's write as a session record's epoch does. Zero when the
	// writer runs unelected.
	Epoch uint64 `json:"epoch,omitempty"`
	// ApplyReport is the thread's apply report: the first report kept at
	// this address whose source (ReportSource) is on IncidentApplySources,
	// carried from row to row as later reports replace the rest (WithApply).
	// It is the report an `apply` in the thread acts on; nil when no such
	// report was kept. Only a thread address (ReportThreadAddress) takes
	// one: a console row (key, key#root) never does.
	//
	// A gateway from before the field ignores it and drops it, with
	// ApplyRecord, ApplyV and ApplyClosed, when it rewrites the row. So a
	// stored row that parses but lacks ApplyV was last written by such a
	// gateway: either it dropped the thread's apply report and record, or
	// the thread's first report predates the field. WithApply reads that
	// row as closed for apply (ApplyClosed) and carries that forward, so no
	// later report in the thread is marked and no apply is recorded there
	// while the row lives. A thread with no row is new, and is marked as
	// usual.
	ApplyReport *ApplyReport `json:"apply_report,omitempty"`
	// ApplyRecord is the `apply` recorded against ApplyReport; nil when
	// none was. It goes with ApplyReport: it lives exactly as long as that
	// mark (LiveApply), and a row with no live apply report holds none.
	ApplyRecord *ApplyRecord `json:"apply_record,omitempty"`
	// ApplyV is ReportApplyVersion on every row a gateway with the apply
	// fields writes; 0 on a row a gateway from before them wrote.
	ApplyV int `json:"apply_v,omitempty"`
	// ApplyClosed marks a thread closed for apply: its row was found
	// without ApplyV (see ApplyReport), or did not parse. A closed row holds
	// no apply report and takes none, and the mark is carried from row to
	// row.
	ApplyClosed bool `json:"apply_closed,omitempty"`
	// NoReport marks a row kept for the thread's apply state alone (Slim):
	// the store's bounds dropped its report and its apply report's text. It
	// has no report to relay, as no row has, and is read as none.
	NoReport bool `json:"no_report,omitempty"`
}

// ReportSource is the incident source of the run that posted r's report:
// IncidentSource, else CardSource, as PushedReport.Source reads a part.
// It is not Source, which names the writer of the row.
func (r *ReportRecord) ReportSource() string {
	if r.IncidentSource != "" {
		return r.IncidentSource
	}
	return r.CardSource
}

// ApplyReport is a thread's apply report (ReportRecord.ApplyReport): the
// fields of the report row it was kept as, less the row's address and
// writer, which the row it rides on carries. Text is "" as stored when the
// apply report is the row's own report (it names the row's MessageID and
// PostedAt, and the texts match): it is read from the row then
// (ReportRecord.LiveApply), so the row holds one copy. It is "" too on a
// row kept for its apply state alone (ReportRecord.NoReport).
type ApplyReport struct {
	Text           string    `json:"text,omitempty"`
	PostedAt       time.Time `json:"posted_at"`
	Conversation   string    `json:"conversation"`
	Root           string    `json:"root"`
	MessageID      string    `json:"message_id,omitempty"`
	IncidentSource string    `json:"incident_source,omitempty"`
	CardSource     string    `json:"card_source,omitempty"`
}

// Source is a's incident source: IncidentSource, else CardSource.
func (a *ApplyReport) Source() string {
	if a.IncidentSource != "" {
		return a.IncidentSource
	}
	return a.CardSource
}

// ApplyRecord is an `apply` recorded in a thread against its apply report
// (ReportRecord.ApplyRecord), at the thread's row address.
type ApplyRecord struct {
	// Option is the option the apply chose ("A"); "" when it named none.
	Option string `json:"option,omitempty"`
	// At is when the apply was recorded; never zero. It does not bound the
	// record's life, which is its apply report's (LiveApply).
	At time.Time `json:"at"`
	// ReportMessageID and ReportPostedAt name the apply report the apply
	// was made against (its MessageID and PostedAt). The record is taken
	// only while they are the thread's live apply report's.
	ReportMessageID string    `json:"report_message_id,omitempty"`
	ReportPostedAt  time.Time `json:"report_posted_at"`
	// SessionTaskID is the session-route task the apply opened.
	SessionTaskID string `json:"session_task_id,omitempty"`
	// CorrelationID ties the apply to the turn and the fix it started.
	CorrelationID string `json:"correlation_id,omitempty"`
}

// ReportApplyVersion is the ApplyV every row write by a gateway with the
// apply fields carries (ReportRecord.ApplyV).
const ReportApplyVersion = 1

// applyReportOf is r's report as a thread's apply report.
func applyReportOf(r *ReportRecord) *ApplyReport {
	return &ApplyReport{
		Text: r.Text, PostedAt: r.PostedAt, Conversation: r.Conversation, Root: r.Root,
		MessageID: r.MessageID, IncidentSource: r.IncidentSource, CardSource: r.CardSource,
	}
}

// namesOwnReport reports whether a names r's own report (its MessageID and
// PostedAt) and r still holds that report's text.
func (r *ReportRecord) namesOwnReport(a *ApplyReport) bool {
	return !r.NoReport && a.MessageID == r.MessageID && a.PostedAt.Equal(r.PostedAt)
}

// Names reports whether rec was made against a: it names a's MessageID
// and PostedAt.
func (a *ApplyReport) Names(rec *ApplyRecord) bool {
	return a != nil && rec != nil && a.MessageID == rec.ReportMessageID && a.PostedAt.Equal(rec.ReportPostedAt)
}

// threadRow reports whether r is stored at its conversation's thread
// address (ReportThreadAddress), the only rows that take an apply report.
func (r *ReportRecord) threadRow() bool {
	addr, ok := ReportThreadAddress(r.Conversation)
	return ok && addr.ChatID == r.ChatID && addr.ThreadID == r.ThreadID
}

// LiveApply is r's apply report and apply record as of a read whose
// retention horizon is horizon: nil for each when the apply report was
// posted before horizon, when there is none, or when the row is closed for
// apply or lacks ApplyV. The record lives exactly as long as its apply
// report: its own At plays no part. The apply report is a copy, with the
// row's text when it is stored without its own (ApplyReport.Text).
func (r *ReportRecord) LiveApply(horizon time.Time) (*ApplyReport, *ApplyRecord) {
	if r == nil || r.ApplyV == 0 || r.ApplyClosed || r.ApplyReport == nil || r.ApplyReport.PostedAt.Before(horizon) {
		return nil, nil
	}
	report := *r.ApplyReport
	if report.Text == "" && r.namesOwnReport(&report) {
		report.Text = r.Text
	}
	return &report, r.ApplyRecord
}

// HoldsApplyState reports whether r is at its conversation's thread
// address and carries apply state a later write there reads as of horizon:
// it is closed for apply, or holds a live apply report (LiveApply).
func (r *ReportRecord) HoldsApplyState(horizon time.Time) bool {
	if r == nil || r.ApplyV == 0 || !r.threadRow() {
		return false
	}
	if r.ApplyClosed {
		return true
	}
	report, _ := r.LiveApply(horizon)
	return report != nil
}

// Slim is r kept for its apply state alone (NoReport): its address, writer,
// conversation, root, posting time and term, ApplyV and ApplyClosed, its
// apply report less the text, and its apply record. The report's text, its
// message id and its sources are dropped, so the row is small and has no
// report to relay, and it expires by its PostedAt as before.
func (r ReportRecord) Slim() ReportRecord {
	out := ReportRecord{
		Source: r.Source, PostedAt: r.PostedAt, Conversation: r.Conversation, Root: r.Root,
		ChatID: r.ChatID, ThreadID: r.ThreadID, Epoch: r.Epoch,
		ApplyV: r.ApplyV, ApplyClosed: r.ApplyClosed, NoReport: true,
	}
	if r.ApplyReport != nil {
		mark := *r.ApplyReport
		mark.Text = ""
		out.ApplyReport = &mark
	}
	if r.ApplyRecord != nil {
		applied := *r.ApplyRecord
		out.ApplyRecord = &applied
	}
	return out
}

// KeepLiveApply drops r's apply report and apply record unless they are
// live as of horizon (LiveApply), so a reader sees no expired apply state.
func (r *ReportRecord) KeepLiveApply(horizon time.Time) {
	if r == nil {
		return
	}
	r.ApplyReport, r.ApplyRecord = r.LiveApply(horizon)
}

// WithApply is r, about to replace stored at its address, stamped with
// ReportApplyVersion and carrying the thread's apply state. stored is nil
// when there is no row (or it names another address): a new thread. A row
// that does not parse is passed as one closed for apply (the gateway's
// PutReport). Then, first write wins, as session-kv keeps a thread's
// first report (POST /v1/incidents without replace):
//   - stored lacks ApplyV, or is ApplyClosed: r is closed for apply, with
//     no apply report or record (see ReportRecord.ApplyReport);
//   - stored's apply report is live as of horizon: r carries it and its
//     record;
//   - else r's own report, when r is at a thread address and its source is
//     on IncidentApplySources, with no record; else none.
//
// The apply report of r's own report is stored without its text, which r
// carries (ApplyReport.Text). r's own apply fields and NoReport are
// ignored, and r is not changed.
func (r ReportRecord) WithApply(stored *ReportRecord, horizon time.Time) ReportRecord {
	r.ApplyReport, r.ApplyRecord, r.ApplyClosed, r.NoReport = nil, nil, false, false
	r.ApplyV = ReportApplyVersion
	if stored != nil && (stored.ApplyV == 0 || stored.ApplyClosed) {
		r.ApplyClosed = true
		return r
	}
	if report, rec := stored.LiveApply(horizon); report != nil {
		r.ApplyReport = report
		if rec != nil {
			applied := *rec
			r.ApplyRecord = &applied
		}
	} else if r.threadRow() && IncidentApplySource(r.ReportSource()) {
		r.ApplyReport = applyReportOf(&r)
	}
	if r.ApplyReport != nil && r.namesOwnReport(r.ApplyReport) && r.ApplyReport.Text == r.Text {
		r.ApplyReport.Text = ""
	}
	return r
}

// ReportAddress is one (chat_id, thread_id) a report may be stored under.
type ReportAddress struct {
	ChatID, ThreadID string
}

// Valid reports whether a may be stored or read: neither part carries a
// NUL (ReportKey).
func (a ReportAddress) Valid() bool {
	return !strings.ContainsRune(a.ChatID, 0) && !strings.ContainsRune(a.ThreadID, 0)
}

// Key is the row key the address is stored under (ReportKey).
func (a ReportAddress) Key() string {
	return ReportKey(a.ChatID, a.ThreadID)
}

// ReportKey is the session-state key of the report row stored under
// (chatID, threadID): ReportKeyPrefix and the hex SHA-256 of the two joined
// by a NUL, which neither may carry (ReportAddress.Valid; the registry
// refuses an address with one). A KV key allows only [-/_=.a-zA-Z0-9]
// with no empty token, and a conversation key carries ':' and may carry
// '.', so the address is hashed rather than spelled.
func ReportKey(chatID, threadID string) string {
	sum := sha256.Sum256([]byte(chatID + "\x00" + threadID))
	return ReportKeyPrefix + hex.EncodeToString(sum[:])
}

// ReportAddresses are the rows a reply in conversationKey may be under, in
// lookup order. With hermesSessionID set it is the bridge's
// incidentAddresses exactly: (hermesSessionID, key#replyTo) when the reply
// names a task, the thread the key names (ReportThreadAddress), then
// (hermesSessionID, key). With none, as on the gateway, which has no Hermes
// session, it is (key, key#replyTo) when the reply names a task, then the
// thread.
//
// A key that names a whole conversation rather than a thread
// (WholeConversationKey) takes none, as in the bridge: every message under
// it shares the key, so a row stored there would ride every later question.
func ReportAddresses(conversationKey, hermesSessionID, replyTo string) []ReportAddress {
	key := strings.TrimSpace(conversationKey)
	if key == "" || WholeConversationKey(key) {
		return nil
	}
	chat := hermesSessionID
	if chat == "" {
		chat = key
	}
	var out []ReportAddress
	if replyTo != "" {
		out = append(out, ReportAddress{ChatID: chat, ThreadID: key + ReportReplyTaskSep + replyTo})
	}
	if thread, ok := ReportThreadAddress(key); ok {
		out = append(out, thread)
	}
	if hermesSessionID != "" {
		out = append(out, ReportAddress{ChatID: hermesSessionID, ThreadID: key})
	}
	return out
}

// ReportThreadAddress is the stored address of a home-channel thread's
// report, when key names one: the bridge's incidentThread. A Slack
// home-channel thread slack:<channel>/<ts> is (channel, ts); a Google Chat
// thread gchat:spaces/<s>/threads/<t>, or gchat:dm/spaces/<s>/threads/<t> in
// a DM home, is (spaces/<s>, the thread name) either way; a Teams channel
// thread is (its conversation id, the same id). A thread in a Slack DM has
// none: no home-channel post is stored for one.
func ReportThreadAddress(key string) (ReportAddress, bool) {
	key = strings.TrimSpace(key)
	if !ThreadKeyedConversation(key) {
		return ReportAddress{}, false
	}
	switch {
	case strings.HasPrefix(key, SlackDMKeyPrefix):
		return ReportAddress{}, false
	case strings.HasPrefix(key, reportSlackPrefix):
		channel, ts, ok := strings.Cut(key[len(reportSlackPrefix):], "/")
		if !ok || channel == "" || ts == "" {
			return ReportAddress{}, false
		}
		return ReportAddress{ChatID: channel, ThreadID: ts}, true
	case strings.HasPrefix(key, reportGchatPrefix):
		thread := strings.TrimPrefix(strings.TrimPrefix(key, GchatDMKeyPrefix), reportGchatPrefix)
		space, _, ok := strings.Cut(thread, GchatThreadsSep)
		if !ok || space == "" {
			return ReportAddress{}, false
		}
		return ReportAddress{ChatID: space, ThreadID: thread}, true
	case strings.HasPrefix(key, TeamsKeyPrefix):
		thread := key[len(TeamsKeyPrefix):]
		if !strings.Contains(strings.ToLower(thread), TeamsThreadToken) {
			return ReportAddress{}, false
		}
		return ReportAddress{ChatID: thread, ThreadID: thread}, true
	}
	return ReportAddress{}, false
}

// The chat backends' key prefixes ReportThreadAddress splits, as the
// bridge spells them (incidentSlackPrefix, incidentGchatPrefix).
const (
	reportSlackPrefix = "slack:"
	reportGchatPrefix = "gchat:"
)
