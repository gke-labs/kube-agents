package main

import (
	"context"
	"errors"
	"net/http"
	"strings"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The console's own threads read through the A2A gateway's console read
// route (#9347) when the console door is on: a thread's messages and
// transcript come from the gateway's record of the conversation, not the
// agent API door's session.

const (
	// doorExpiredText stands in for a turn whose task has aged out of TASKS.
	doorExpiredText = "This turn has expired: conversations older than 72 hours are no longer kept."
	// doorAskGoneText stands in for a question the gateway no longer keeps
	// (its ask TTL), on a turn that hasn't expired.
	doorAskGoneText = "(The question is no longer kept.)"
	// doorNeedsLoginDetail is what a read without a login token gets: the
	// route refuses an empty token, and a conversation opened without one
	// is listed to nobody.
	doorNeedsLoginDetail = "Conversation history needs the ingress login; turns still work."
)

// doorConversation is the gateway's conversation key for a console session
// id: web-console-<32 hex> is console:<32 hex>, the conversation the door
// sends the session's turns on.
func doorConversation(sid string) string {
	return "console:" + strings.TrimPrefix(sid, sessionIDPrefix)
}

// doorTurnMessages turns the route's transcript into the page's messages:
// each turn is its ask (id 2i+1) and its answer (id 2i+2), oldest first, so
// ids are stable across polls and grow as turns are added. A turn still
// running has its ask and no answer yet, and nothing after it is read, so
// a later poll picks the answer up under its id. latest is the highest id
// read.
func doorTurnMessages(entries []lib.ConsoleTranscriptEntry, after int64) (msgs []sessionMessage, latest int64) {
	msgs = []sessionMessage{}
	latest = after
	add := func(m sessionMessage) {
		if m.ID > latest {
			latest = m.ID
		}
		if m.ID > after {
			msgs = append(msgs, m)
		}
	}
	for i, e := range entries {
		askID, answerID := int64(2*i+1), int64(2*i+2)
		ts := float64(e.Asked.UnixNano()) / 1e9
		ask := e.Ask
		switch {
		case e.Expired:
			ask = doorExpiredText
		case ask == "":
			ask = doorAskGoneText
		}
		add(sessionMessage{ID: askID, Role: "user", Content: ask, Timestamp: &ts})
		if e.Expired {
			add(sessionMessage{ID: answerID, Role: "assistant", Content: doorExpiredText, Timestamp: &ts})
			continue
		}
		answer, done := doorAnswerText(e)
		if !done {
			break
		}
		add(sessionMessage{ID: answerID, Role: "assistant", Content: answer, Timestamp: &ts})
	}
	return msgs, latest
}

// doorAnswerText is a turn's answer as the page shows it, and whether the
// turn has ended.
func doorAnswerText(e lib.ConsoleTranscriptEntry) (string, bool) {
	switch lib.TaskState(e.State) {
	case lib.StateCompleted:
		return e.Answer, true
	case lib.StateFailed, lib.StateRejected:
		if e.Answer != "" {
			return e.Answer, true
		}
		return "⚠️ This turn failed.", true
	case lib.StateCanceled:
		if e.Answer != "" {
			return e.Answer, true
		}
		return "This turn was stopped.", true
	}
	return "", false
}

// doorTranscript reads a console session's transcript through the route.
// ok is false when it has written the error.
func (s *server) doorTranscript(w http.ResponseWriter, r *http.Request, sid string) ([]lib.ConsoleTranscriptEntry, bool) {
	token := s.loginToken(r)
	if token == "" {
		writeError(w, http.StatusForbidden, "history_needs_login", doorNeedsLoginDetail)
		return nil, false
	}
	answer, err := s.door.read(r.Context(), lib.ConsoleReadTranscript, lib.ConsoleReadAsk{Token: token, Conversation: doorConversation(sid)}, 0)
	if err != nil {
		writeDoorReadError(w, err)
		return nil, false
	}
	return answer.Transcript, true
}

// doorSessionMessages is handleSessionMessages for a console session with
// the door on.
func (s *server) doorSessionMessages(w http.ResponseWriter, r *http.Request, sid string, after int64) {
	entries, ok := s.doorTranscript(w, r, sid)
	if !ok {
		return
	}
	msgs, latest := doorTurnMessages(entries, after)
	writeJSON(w, http.StatusOK, sessionMessagesResponse{SessionID: sid, LatestID: latest, Messages: msgs})
}

// doorSessionTranscript is handleTranscript for a console session with the
// door on.
func (s *server) doorSessionTranscript(w http.ResponseWriter, r *http.Request, sid string) {
	entries, ok := s.doorTranscript(w, r, sid)
	if !ok {
		return
	}
	msgs, latest := doorTurnMessages(entries, 0)
	title := ""
	for _, e := range entries {
		if e.Ask != "" && !e.Expired {
			title = clip(e.Ask, statusLineRunes)
			break
		}
	}
	writeJSON(w, http.StatusOK, transcriptResponse{SessionID: sid, Title: title, Kind: kindConsole, LatestID: latest, Messages: msgs})
}

// writeDoorReadError maps a failed read to the page's error: a refused or
// unchecked login, a conversation that isn't the asker's, a gateway that
// can't read its records or doesn't answer, and a bus that is down.
func writeDoorReadError(w http.ResponseWriter, err error) {
	var refused *consoleReadRefusal
	switch {
	case errors.As(err, &refused):
		switch refused.Code {
		case lib.ConsoleReadRefused:
			writeError(w, http.StatusUnauthorized, "login_refused", "Your login could not be checked; reload the page to sign in again.")
		case lib.ConsoleReadNotFound:
			writeError(w, http.StatusNotFound, "session_not_found", "This conversation isn't one of yours, or it has expired.")
		case lib.ConsoleReadMalformed:
			writeError(w, http.StatusInternalServerError, "read_malformed", "The console sent a read the gateway couldn't take.")
		default: // unchecked, unavailable
			writeError(w, http.StatusServiceUnavailable, "gateway_unavailable", "The A2A gateway can't read conversations right now; try again in a moment.")
		}
	case errors.Is(err, errConsoleDoorDown):
		writeError(w, http.StatusServiceUnavailable, "bus_not_connected", err.Error())
	case errors.Is(err, errConsoleReadSilent):
		writeError(w, http.StatusGatewayTimeout, "gateway_not_answering", err.Error())
	case errors.Is(err, context.Canceled), errors.Is(err, context.DeadlineExceeded):
		writeError(w, http.StatusGatewayTimeout, "gateway_not_answering", err.Error())
	default:
		writeError(w, http.StatusBadGateway, "read_failed", err.Error())
	}
}
