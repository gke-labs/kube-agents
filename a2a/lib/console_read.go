package lib

import (
	"encoding/json"
	"errors"
	"io"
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

	// ConsoleReadMaxBytes bounds an ask: a login token and a conversation key.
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
)

// ConsoleReadOps are the asks the route answers.
var ConsoleReadOps = []string{ConsoleReadConversations, ConsoleReadConversation, ConsoleReadTranscript, ConsoleReadScheduled, ConsoleReadAlerts, ConsoleReadPing, ConsoleReadScope}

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
	// There is no next-page cursor yet; the console's paging (#9347) adds
	// one.
	More bool `json:"more,omitempty"`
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
