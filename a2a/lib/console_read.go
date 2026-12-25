package lib

import (
	"encoding/json"
	"errors"
	"io"
	"strconv"
	"strings"
	"time"
)

// The console read route (#9208): the web console server asks the gateway for
// one person's conversations, a conversation's metadata or its transcript,
// and the gateway answers in a2a.console.reply.>, bounded by the person the
// forwarded login token names, plus the install's scope for any verified
// login and a ping that needs none (#9348). The web console's bus principal
// is the only publisher on the asks and holds no other read of the bus;
// every principal that reads a2a.> is denied the asks, since they carry
// login tokens.
const (
	// ConsoleReadPrefix starts every ask: a2a.console.read.<op>.
	ConsoleReadPrefix = "a2a.console.read."
	// ConsoleReadWildcard is what the gateway subscribes.
	ConsoleReadWildcard = ConsoleReadPrefix + "*"
	// ConsoleReadReplyPrefix is the only reply namespace an ask may name.
	// Only the gateway publishes there and only the web console server
	// reads it; no principal names another's inbox.
	ConsoleReadReplyPrefix = "a2a.console.reply."

	ConsoleReadConversations = "conversations"
	ConsoleReadConversation  = "conversation"
	ConsoleReadTranscript    = "transcript"
	// ConsoleReadScheduled and ConsoleReadAlerts list the reports of
	// unattended runs the asker may read (#9345): a schedule's runs, for the
	// #scheduled channel, and an event trigger's runs, for #alerts.
	ConsoleReadScheduled = "scheduled"
	ConsoleReadAlerts    = "alerts"
	// ConsoleReadPing asks only whether the route is up (#9348). It carries
	// no token and its answer is empty: no version, build or identity, so a
	// console with no login (a port-forward) can still show the gateway's
	// health. The gateway answers it inline, outside the in-flight bound.
	ConsoleReadPing = "ping"
	// ConsoleReadScope answers the install's scope (#9348): what it may
	// reach, as the gateway reads it. Any verified login may read it, the
	// read floor, which is what the agent API door showed signed-in people.
	ConsoleReadScope = "scope"
	// ConsoleScopeClustersMax bounds the clusters one scope answer lists;
	// past it ClustersTruncated is set. ConsoleScopeMaxBytes bounds the
	// encoded scope, under the bus's 1MiB message with room for the
	// answer around it: past it the gateway drops clusters, then projects,
	// from the end, and sets the matching Truncated flag.
	ConsoleScopeClustersMax = 2000
	ConsoleScopeMaxBytes    = 768 << 10
	// ConsoleReadRun answers one unattended run's steps (#10222): the run a
	// report page listed, named by its channel, job key and task id, read
	// back from TASKS under the same rule the page used for its report.
	ConsoleReadRun = "run"

	// ConsoleReadMaxBytes bounds an ask: a login token and either a
	// conversation key, a report cursor, or a run's channel, job key, task id
	// and page cursor.
	ConsoleReadMaxBytes = 32 << 10
	// ConsoleTurnReplyTokenLen is the length of a console turn's reply
	// token: 32 lowercase hex digits, 128 random bits the web console mints
	// per turn, so no other process can predict a turn's reply subject
	// (#9346).
	ConsoleTurnReplyTokenLen = 32

	// ConsoleReadListMax bounds one page of conversations.
	ConsoleReadListMax = 100
	// ConsoleReadReportMax bounds one page of reports, and
	// ConsoleReadReportTextMax each report's text in it, so a full page,
	// even at JSON escaping's worst, stays under the bus's 1MiB message.
	ConsoleReadReportMax     = 20
	ConsoleReadReportTextMax = 6 << 10

	// ConsoleReadRunStepMax bounds the steps in one page of a run, and
	// ConsoleReadRunStepTextMax each step's text; ConsoleReadRunPageBytes
	// bounds a page's step text in all, and on a kept run's first page the
	// result's text with it (the result's bytes come out of the steps'
	// share). JSON escaping can write a byte as six (\u003c), so 128KiB of
	// text is at most 768KiB encoded, and a full page of steps' other fields
	// stays well inside the bus's 1MiB message. A page always holds its
	// first step, which can't take a page over: a kept result (at most
	// 96KiB) leaves the steps at least 32KiB, and one step, its tool and
	// its text, is at most 8KiB.
	ConsoleReadRunStepMax     = 200
	ConsoleReadRunStepTextMax = 4 << 10
	ConsoleReadRunPageBytes   = 128 << 10
	// ConsoleRunCursorPrefix versions a run page's cursor: "s1." and the
	// index of the next step, for a run read from TASKS.
	// ConsoleRunKeptCursorPrefix is a run read from its kept record
	// (ConsoleRunRecord): its index counts the kept steps. A cursor of the
	// other kind than the answer's source restarts the run at its first
	// page. The console only echoes back a next it was given.
	ConsoleRunCursorPrefix     = "s1."
	ConsoleRunKeptCursorPrefix = "k1."
)

// ConsoleReadOps are the asks the route answers.
var ConsoleReadOps = []string{ConsoleReadConversations, ConsoleReadConversation, ConsoleReadTranscript, ConsoleReadScheduled, ConsoleReadAlerts, ConsoleReadPing, ConsoleReadScope, ConsoleReadRun}

// ParseConsoleReadSubject returns the op an ask's subject names.
func ParseConsoleReadSubject(subject string) (string, error) {
	op, ok := strings.CutPrefix(subject, ConsoleReadPrefix)
	if !ok || !oneToken(op) {
		return "", errors.New("not a console read subject")
	}
	for _, known := range ConsoleReadOps {
		if op == known {
			return op, nil
		}
	}
	return "", errors.New("not a console read op")
}

// ConsoleTurnReplySubject is the reply subject a console turn names:
// a2a.console.reply.<token>.
func ConsoleTurnReplySubject(token string) string { return ConsoleReadReplyPrefix + token }

// ValidConsoleTurnReplySubject reports whether subject is a console turn's
// reply subject: the console reply namespace, then exactly one token of
// ConsoleTurnReplyTokenLen lowercase hex digits. Nothing else is accepted: no
// wildcard, no further segment, no other length or prefix.
func ValidConsoleTurnReplySubject(subject string) bool {
	token, ok := strings.CutPrefix(subject, ConsoleReadReplyPrefix)
	if !ok || len(token) != ConsoleTurnReplyTokenLen {
		return false
	}
	for i := 0; i < len(token); i++ {
		c := token[i]
		if (c < '0' || c > '9') && (c < 'a' || c > 'f') {
			return false
		}
	}
	return true
}

// ValidConsoleReadReplySubject reports whether reply is in the console reply
// namespace, so an answer can't be steered to another listener.
func ValidConsoleReadReplySubject(reply string) bool {
	rest, ok := strings.CutPrefix(reply, ConsoleReadReplyPrefix)
	if !ok || rest == "" {
		return false
	}
	for _, token := range strings.Split(rest, ".") {
		if !oneToken(token) {
			return false
		}
	}
	return true
}

// ConsoleReadAsk is the body of an ask.
type ConsoleReadAsk struct {
	// Token is the ingress gateway's login token, as the web console read
	// it. Never logged.
	Token string `json:"token"`
	// Conversation names one conversation, console:<token>, for the
	// conversation and transcript ops.
	Conversation string `json:"conversation,omitempty"`
	// Limit bounds the conversations op; zero or more than
	// ConsoleReadListMax is ConsoleReadListMax. For the scheduled and
	// alerts ops the bound is ConsoleReadReportMax.
	Limit int `json:"limit,omitempty"`
	// Channel, JobKey and TaskID name one run for the run op: the report
	// channel it was listed in (scheduled or alerts) and the jobKey and
	// taskId its page entry carried. The asker never names where the run's
	// events are; the gateway reads that off the run's own report record.
	Channel string `json:"channel,omitempty"`
	JobKey  string `json:"jobKey,omitempty"`
	TaskID  string `json:"taskId,omitempty"`
	// Before asks for the page after an earlier one: the Next that page's
	// answer carried, echoed back unread (#10223). The scheduled and alerts
	// ops take a report cursor, and the run op a run's step cursor or its
	// kept-record cursor (ConsoleRunKeptCursorPrefix); each op reads only its
	// own, and any other op with it, or a value its op didn't write, is
	// malformed, never the first page. A console sends it only after
	// an answer that carried Next, so a gateway that predates it is never sent
	// one. A gateway rolled back between the two asks answers malformed, which
	// the console reads as "older reports can't be loaded now" and falls back
	// to the head.
	Before string `json:"before,omitempty"`
}

// ConsoleReadCode classifies a refusal, so the console can say what to do.
type ConsoleReadCode string

const (
	// ConsoleReadRefused: the token was refused, or the route is off.
	ConsoleReadRefused ConsoleReadCode = "refused"
	// ConsoleReadUnchecked: the token could not be checked (no key set).
	ConsoleReadUnchecked ConsoleReadCode = "unchecked"
	// ConsoleReadNotFound: no such conversation, or not the asker's. The
	// two are one answer, so the route says nothing of others'.
	ConsoleReadNotFound ConsoleReadCode = "not-found"
	// ConsoleReadMalformed: the ask did not decode or named nothing.
	ConsoleReadMalformed ConsoleReadCode = "malformed"
	// ConsoleReadUnavailable: the gateway could not read its records.
	ConsoleReadUnavailable ConsoleReadCode = "unavailable"
)

// ConsoleReadAnswer is the body of an answer. Exactly one of Code and the
// payload fields is set, except for a ping's answer, which sets neither.
type ConsoleReadAnswer struct {
	Code          ConsoleReadCode          `json:"code,omitempty"`
	Message       string                   `json:"message,omitempty"`
	Conversations []ConsoleConversation    `json:"conversations,omitempty"`
	Conversation  *ConsoleConversation     `json:"conversation,omitempty"`
	Transcript    []ConsoleTranscriptEntry `json:"transcript,omitempty"`
	Reports       []ConsoleReport          `json:"reports,omitempty"`
	Scope         *ConsoleScope            `json:"scope,omitempty"`
	// More says a report page stopped with records left unread: at its
	// limit, or at the gateway's scan bound, so older reports may exist.
	More bool `json:"more,omitempty"`
	// Next is the cursor for the page after this one, set exactly when More
	// is: the ask's Before for it (#10223). It's opaque to the console.
	//
	// Pages follow the order records were last written, newest first, not
	// the reports' finishedAt. A record rewritten while someone pages (its
	// post settling, a late terminal) moves to the head: a later page never
	// repeats it, and doesn't show it either. So a console asking for an
	// older page also reads the head again (an ask with no Before) and
	// merges the two by taskId, and nothing drops out of view. A page can be
	// empty with a Next, when the scan bound passed only records the asker
	// may not read.
	//
	// A cursor is a bucket-wide revision: one past records the asker may not
	// read shows that writes happened there, as More already does, and
	// roughly how many. It names no key, schedule or creator. A bucket
	// recreated since restarts its revisions, so an old cursor then reads
	// as the head, which the console's merge by taskId absorbs.
	//
	// For the run op, More says the run has steps past this page, and Next
	// is where they start: a step cursor, sent back as Before the same way.
	Next string `json:"next,omitempty"`
	// Run is the run op's answer.
	Run *ConsoleRun `json:"run,omitempty"`
}

// ConsoleRun is one unattended run's steps, oldest first, as its executor
// published them on TASKS: the model's progress prose, and each tool call by
// its tool and title. Never its thinking. The gateway takes nothing else from an
// activity entry: an executor that also publishes a call's input shape or a
// result or error preview (hermes-bridge does) has them left out. Expired
// says TASKS no longer holds the run (it keeps a task's events for a bounded
// time); the run's report, on its page entry, is what remains.
//
// Once TASKS has let a run go, the steps the gateway kept of it at its end
// (ConsoleRunRecord, #10231) are the answer when there is a record: Expired
// stays false, State is the record's, and Result and NotKept come from it.
// An answer read from TASKS never sets Result or NotKept.
type ConsoleRun struct {
	TaskID  string        `json:"taskId"`
	State   string        `json:"state,omitempty"`
	Steps   []ConsoleStep `json:"steps,omitempty"`
	Expired bool          `json:"expired,omitempty"`
	// Result is the task's result text as the gateway kept it beside the
	// steps (scrubbed, and cut with a note), on the first page of a kept
	// run only (an ask with no Before).
	Result string `json:"result,omitempty"`
	// NotKept says steps were dropped from the middle of a kept run, and
	// where: on the one page whose steps cover NotKept.At, or the run's last
	// page when the gap is after its last kept step.
	NotKept *ConsoleRunGap `json:"notKept,omitempty"`
	// Restarted says this page is the run's first again although the ask
	// named a later one: its cursor counted the other source's steps (TASKS
	// let the run go between two pages, or the other way round). The console
	// appends pages, so it redraws the run from this page instead.
	Restarted bool `json:"restarted,omitempty"`
}

// ConsoleRunGap is the run of steps a kept run dropped between its first and
// its last ones. At is the absolute index in the run's kept steps (not in
// the page) where the dropped ones would have begun, so they belong before
// the kept step at At, or after the last when At is the kept count. Count
// is how many were dropped.
type ConsoleRunGap struct {
	At    int `json:"at"`
	Count int `json:"count"`
}

// ConsoleRunRecordVersion is the ConsoleRunRecord shape this build writes.
const ConsoleRunRecordVersion = 1

// ConsoleRunRecord is one unattended run's steps as the gateway keeps them in
// ScheduledRunStepsBucket or EventRunStepsBucket (#10231), under the run's
// report key, so the console can show a run after TASKS has aged its events
// out. Steps are the run op's (ConsoleStep: progress prose, a tool call's
// tool and title; never thinking), scrubbed and cut alike. A long run keeps
// its first and last steps; Cut counts the ones dropped between them, and
// CutAt is the index in Steps where that dropped run would begin (the first
// part's length), set only when Cut is. Result is the task's result text,
// scrubbed by the same shape rules and cut with a note.
//
// The gateway is the record's only writer and the run op its only reader,
// which answers from it as a ConsoleRun; the console never decodes it.
type ConsoleRunRecord struct {
	V      int           `json:"v"`
	TaskID string        `json:"taskId"`
	State  string        `json:"state,omitempty"`
	Steps  []ConsoleStep `json:"steps,omitempty"`
	Cut    int           `json:"cut,omitempty"`
	// CutAt is omitted when 0 (omitempty), so a missing cutAt reads as 0:
	// Cut > 0 is the signal of a gap, never CutAt's presence, and a gap
	// before the first kept step has no cutAt in the stored JSON.
	CutAt  int    `json:"cutAt,omitempty"`
	Result string `json:"result,omitempty"`
}

// ConsoleStep kinds.
const (
	// ConsoleStepThinking is a kind the run op no longer sends (the model's
	// thinking is not shown); kept so a reader built against it still compiles.
	ConsoleStepThinking = "thinking"
	ConsoleStepProgress = "progress"
	ConsoleStepTool     = "tool"
)

// ConsoleStep is one step of a run. Tool is the tool's name for a tool
// step; Text is the prose or the tool call's title.
// Truncated says Text was cut at ConsoleReadRunStepTextMax.
type ConsoleStep struct {
	Kind      string    `json:"kind"`
	At        time.Time `json:"at,omitzero"`
	Tool      string    `json:"tool,omitempty"`
	Text      string    `json:"text,omitempty"`
	Truncated bool      `json:"truncated,omitempty"`
}

// ConsoleReport is one unattended run's report, newest first in a page. It
// never names who created the schedule or the tier it ran at.
type ConsoleReport struct {
	JobKey      string    `json:"jobKey"`
	TriggerName string    `json:"triggerName,omitempty"`
	TaskID      string    `json:"taskId"`
	FinishedAt  time.Time `json:"finishedAt"`
	State       string    `json:"state"`
	Silent      bool      `json:"silent,omitempty"`
	// Origin is builtin or user.
	Origin string `json:"origin,omitempty"`
	// Status is where the report went: the record's delivery status.
	Status string `json:"status,omitempty"`
	Text   string `json:"text"`
	// Truncated says Text was cut at ConsoleReadReportTextMax.
	Truncated bool `json:"truncated,omitempty"`
}

// ConsoleConversation is one conversation's metadata.
type ConsoleConversation struct {
	Key          string    `json:"key"`
	LastActivity time.Time `json:"lastActivity"`
	Turns        int       `json:"turns"`
}

// ConsoleTranscriptEntry is one turn: what was asked and what came back.
// A turn whose task has aged out of TASKS carries Expired and no text.
type ConsoleTranscriptEntry struct {
	TaskID  string    `json:"taskId"`
	Asked   time.Time `json:"asked"`
	Ask     string    `json:"ask,omitempty"`
	Answer  string    `json:"answer,omitempty"`
	State   string    `json:"state,omitempty"`
	Expired bool      `json:"expired,omitempty"`
}

// consoleReportCursorPrefix starts a report cursor: its encoding's version,
// then the KV revision of the last record the page read.
const consoleReportCursorPrefix = "r1."

// FormatConsoleReportCursor is the cursor for the page after the record at
// revision.
func FormatConsoleReportCursor(revision uint64) string {
	return consoleReportCursorPrefix + strconv.FormatUint(revision, 10)
}

// ParseConsoleReportCursor is the revision a cursor names. Anything but the
// prefix and a decimal revision above zero, with no sign or leading zero, is
// an error.
func ParseConsoleReportCursor(cursor string) (uint64, error) {
	digits, ok := strings.CutPrefix(cursor, consoleReportCursorPrefix)
	if !ok || digits == "" || digits[0] == '0' || len(digits) > 20 {
		return 0, errors.New("before is not a report cursor")
	}
	for i := 0; i < len(digits); i++ {
		if digits[i] < '0' || digits[i] > '9' {
			return 0, errors.New("before is not a report cursor")
		}
	}
	revision, err := strconv.ParseUint(digits, 10, 64)
	if err != nil {
		return 0, errors.New("before is not a report cursor")
	}
	return revision, nil
}

// DecodeConsoleReadAsk decodes an ask strictly.
func DecodeConsoleReadAsk(data []byte) (ConsoleReadAsk, error) {
	var ask ConsoleReadAsk
	if len(data) > ConsoleReadMaxBytes {
		return ask, errors.New("the ask is larger than a console read takes")
	}
	dec := json.NewDecoder(strings.NewReader(string(data)))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&ask); err != nil {
		return ConsoleReadAsk{}, errors.New("the ask does not decode")
	}
	// One object and nothing after it.
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return ConsoleReadAsk{}, errors.New("the ask has bytes after its object")
	}
	return ask, nil
}

// ConsoleScope is the install's scope as the gateway reads it: the operator's
// declaration (scope.json) and the scope publisher's resolved document
// (#9348). Every field after Clusters is optional and additive, so either side
// can learn a new one first; a reader decodes it leniently.
type ConsoleScope struct {
	// Present: the install declares a scope.
	Present bool `json:"present"`
	// ResolvedAt is the resolved document's stamp, empty with none.
	ResolvedAt string `json:"resolvedAt,omitempty"`
	// MaxProjects is the declared cap on the resolved set.
	MaxProjects int `json:"maxProjects,omitempty"`
	// Resolver is "asset-inventory" when folders or organizations are
	// declared, else "explicit": the reconcile's own word for it.
	Resolver string                `json:"resolver,omitempty"`
	Projects []ConsoleScopeProject `json:"projects"`
	Clusters []ScopeCluster        `json:"clusters"`
	// ClustersTruncated: Clusters stopped short of every listed cluster,
	// at ConsoleScopeClustersMax or the byte bound, or the publisher left
	// some projects' listings out for size. ProjectsTruncated: Projects,
	// Containers or Unmanaged stopped short at the byte bound (retiring
	// projects dropped for it are counted in RetiringOmitted).
	ClustersTruncated bool `json:"clustersTruncated,omitempty"`
	ProjectsTruncated bool `json:"projectsTruncated,omitempty"`

	// The scope publisher's display fields (#10228), absent until it
	// publishes them.
	Boundary   *bool                   `json:"boundary,omitempty"`
	Containers []ConsoleScopeContainer `json:"containers,omitempty"`
	Retiring   []ConsoleScopeRetiring  `json:"retiring,omitempty"`
	// RetiringOmitted counts retiring projects the publisher left out for
	// size; Retiring then lists none.
	RetiringOmitted int                     `json:"retiringOmitted,omitempty"`
	Unmanaged       []ConsoleScopeUnmanaged `json:"unmanaged,omitempty"`
}

// ConsoleScopeProject is one project in scope.
type ConsoleScopeProject struct {
	ID string `json:"id"`
	// Via says why it is in scope: "management", "explicit", or the
	// containers and selectors that hold it.
	Via []string `json:"via"`
	// Outcome is the resolver's read of it, "ok" or why not; empty when
	// nothing has read it.
	Outcome string `json:"outcome,omitempty"`
	// Clusters counts its listed clusters; absent when no listing has read
	// it.
	Clusters *int `json:"clusters,omitempty"`
}

// ConsoleScopeContainer is one declared folder, organization or selector,
// with the resolver's outcome and how many member projects it gave (#10228).
type ConsoleScopeContainer struct {
	ID       string `json:"id"`
	Outcome  string `json:"outcome,omitempty"`
	Projects int    `json:"projects"`
}

// ConsoleScopeRetiring is a project that left the scope and is pruned on the
// next clean run (#10228).
type ConsoleScopeRetiring struct {
	ID          string   `json:"id"`
	Via         []string `json:"via,omitempty"`
	AbsentSince string   `json:"absentSince,omitempty"`
}

// ConsoleScopeUnmanaged is a cluster the install holds a profile for but may
// not act on, and why (#10228). Project repeats Cluster.Project for the
// page's project column. Reason is a short code: excluded, retiring,
// cluster-excluded or not-in-scope.
type ConsoleScopeUnmanaged struct {
	Project string       `json:"project"`
	Cluster ScopeCluster `json:"cluster"`
	Reason  string       `json:"reason"`
}
