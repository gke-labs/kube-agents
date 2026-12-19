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
// the report channels the person may read, or an install-wide metadata list
// of chat conversations, and the gateway answers in a2a.console.reply.>, for
// the person the forwarded login token names. The web console's bus principal is the only
// publisher on the asks and holds no other read of the bus; every principal
// that reads a2a.> is denied the asks, since each carries a login token.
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
	// ConsoleReadChats lists the install's chat conversations (#10221):
	// every Slack, Google Chat, Discord and Teams conversation the gateway
	// holds a record for, whoever's, as metadata alone, to anyone whose
	// login the gateway checks. None of its rows can be opened.
	ConsoleReadChats = "chats"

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
var ConsoleReadOps = []string{ConsoleReadConversations, ConsoleReadConversation, ConsoleReadTranscript, ConsoleReadScheduled, ConsoleReadAlerts, ConsoleReadChats}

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
	// Limit bounds the conversations and chats ops; zero or more than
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
// payload fields is set.
type ConsoleReadAnswer struct {
	Code          ConsoleReadCode          `json:"code,omitempty"`
	Message       string                   `json:"message,omitempty"`
	Conversations []ConsoleConversation    `json:"conversations,omitempty"`
	Conversation  *ConsoleConversation     `json:"conversation,omitempty"`
	Transcript    []ConsoleTranscriptEntry `json:"transcript,omitempty"`
	Reports       []ConsoleReport          `json:"reports,omitempty"`
	Chats         []ConsoleChat            `json:"chats,omitempty"`
	// More says a report or chats page stopped with records left unread: at
	// its limit, or, for reports, at the gateway's scan bound, so older ones
	// may exist.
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

// ConsoleChat is one row of the chats op's list. ID is opaque, derived
// under the install's salt, so it names no channel, thread, space or person
// and can't be turned back into a key; no op takes it. A channel
// conversation's row has a stable ID, its exact LastActivity, and a Title
// only for an open channel or space. Direct conversations (DMs and group
// DMs) are listed by default as one row per backend: Kind dm, an ID fixed
// per backend, Count of them, and the latest one's LastActivity to the hour,
// both frozen for the UTC hour: the first read of the hour computes them and
// the gateway stores them in its session-state bucket, and every read until
// the hour turns, on any replica, serves the stored values, whatever happens
// to the records. A backend whose stored values can't be read or written has
// no row that hour's read, rather than an unfrozen one.
// A record without activity times (written before them, or rewritten by an
// older gateway) counts but gives no time, so the row's LastActivity is the
// zero time (0001-01-01T00:00:00Z) when no counted record has activity
// before the hour.
// Where the gateway lists them one by one instead, a row's ID changes daily
// and its LastActivity is cut to the UTC day, and it has no Title.
type ConsoleChat struct {
	ID string `json:"id"`
	// Backend is slack, gchat, discord or teams.
	Backend string `json:"backend"`
	// Kind is dm or group.
	Kind         string    `json:"kind,omitempty"`
	Title        string    `json:"title,omitempty"`
	LastActivity time.Time `json:"lastActivity"`
	// Count is how many direct conversations a backend's aggregate row
	// stands for; zero on every other row.
	Count int `json:"count,omitempty"`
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
