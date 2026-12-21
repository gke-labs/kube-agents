package main

import (
	"context"
	"errors"
	"log"
	"net/http"
	"sort"
	"strings"
	"time"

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
	// doorNoAnswerText stands in for a turn, not the last, that recorded no
	// answer (it stopped without ending, or its end wasn't read).
	doorNoAnswerText = "(No answer was recorded for this turn.)"
)

// doorConversation is the gateway's conversation key for a console session
// id: web-console-<32 hex> is console:<32 hex>, the conversation the door
// sends the session's turns on.
func doorConversation(sid string) string {
	return "console:" + strings.TrimPrefix(sid, sessionIDPrefix)
}

// doorTurnMessages turns the route's transcript into the page's messages,
// oldest first: each turn is its ask and its answer, under ids drawn from
// the turn's asked time (milliseconds, times four, plus one for the ask and
// two for the answer). The gateway trims a conversation's oldest turns, so
// ids drawn from a turn's position would shift and land below the page's
// mark; ids from the asked time hold, and a later turn's are higher. The
// last turn, while it runs, has its ask and no answer yet, and a later poll
// picks the answer up under its id. A turn before it that never recorded
// an answer reads as such. latest is the highest id read.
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
		base := e.Asked.UnixMilli() * 4
		askID, answerID := base+1, base+2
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
			if i == len(entries)-1 {
				// Still running: its answer comes on a later poll.
				break
			}
			answer = doorNoAnswerText
		}
		add(sessionMessage{ID: answerID, Role: "assistant", Content: answer, Timestamp: &ts})
	}
	return msgs, latest
}

// doorAnswerText is a turn's answer as the page shows it, and whether the
// turn has one: any recorded answer counts (a turn that asked for input
// has one too), and a failed or stopped turn without one says so.
func doorAnswerText(e lib.ConsoleTranscriptEntry) (string, bool) {
	if e.Answer != "" {
		return e.Answer, true
	}
	switch lib.TaskState(e.State) {
	case lib.StateCompleted:
		return "", true
	case lib.StateFailed, lib.StateRejected:
		return "⚠️ This turn failed.", true
	case lib.StateCanceled:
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

// doorReport is a report post's report, which the page shows in the post's
// pane in place of a transcript (the agent API door's session the run had
// is not the gateway's; #10222 tracks a transcript source).
type doorReport struct {
	// JobKey is the report record's jobKey verbatim (the post's title is the
	// trigger's name when it has one), so a read keyed by the record, such as
	// #10222's run op, can name it.
	JobKey    string `json:"jobKey"`
	Text      string `json:"text"`
	Truncated bool   `json:"truncated,omitempty"`
	State     string `json:"state,omitempty"`
	Status    string `json:"status,omitempty"`
	Origin    string `json:"origin,omitempty"`
}

// doorReportPost is a channel post for one report: titled by its trigger or
// job, its latest line the report's first, and the report itself attached.
// Its id is the report's taskId, which the page keys posts by, so pages
// fetched later merge with it without duplicates (#10223).
func doorReportPost(rep lib.ConsoleReport, kind string) recentSession {
	title := rep.TriggerName
	if title == "" {
		title = rep.JobKey
	}
	at := float64(rep.FinishedAt.UnixNano()) / 1e9
	one := 1
	latest, _, _ := strings.Cut(strings.TrimSpace(rep.Text), "\n")
	return recentSession{
		ID: rep.TaskID, Title: title, Kind: kind,
		StartedAt: &at, LastActive: &at, MessageCount: &one,
		Summary: &sessionSummary{Subject: title, Latest: clip(latest, statusLineRunes)},
		Report:  &doorReport{JobKey: rep.JobKey, Text: rep.Text, Truncated: rep.Truncated, State: rep.State, Status: rep.Status, Origin: rep.Origin},
	}
}

// doorChannelPosts is handleChannelPosts with the door on: the channel's
// reports the asker may read, from the route's scheduled or alerts op,
// newest first. more says older reports aren't shown (the route pages
// without a cursor; #10223).
func (s *server) doorChannelPosts(w http.ResponseWriter, r *http.Request, name, kind string) {
	token := s.loginToken(r)
	if token == "" {
		writeError(w, http.StatusForbidden, "history_needs_login", doorNeedsLoginDetail)
		return
	}
	answer, err := s.door.read(r.Context(), name, lib.ConsoleReadAsk{Token: token}, 0)
	if err != nil {
		writeDoorReadError(w, err)
		return
	}
	posts := make([]recentSession, 0, len(answer.Reports))
	for _, rep := range answer.Reports {
		posts = append(posts, doorReportPost(rep, kind))
	}
	writeJSON(w, http.StatusOK, map[string]any{"channel": name, "posts": posts, "more": answer.More})
}

// doorChatsReadTimeout bounds the chats read the recent list makes beside
// its conversations read. It is shorter than a turn's reads: a gateway
// older than the op drops the ask, and the rail's console conversations
// wait on it. A var so tests can shorten it.
var doorChatsReadTimeout = 3 * time.Second

// doorChatRow is one row of the route's chats op as a recent-list row the
// page reads (#10221): kind chat, the op's opaque id, the backend as its
// source, its last activity (none for a zero time), and the chat kind and
// direct-conversation count the page builds its label from. A channel row
// carries the op's title, which is empty while channel titles are off;
// the page names an untitled row by its platform and kind. No route opens
// a chat row: the id is the op's, which no read takes.
func doorChatRow(c lib.ConsoleChat) recentSession {
	row := recentSession{ID: c.ID, Title: c.Title, Source: c.Backend, Kind: kindChat, ChatKind: c.Kind, ChatCount: c.Count}
	if !c.LastActivity.IsZero() {
		at := float64(c.LastActivity.UnixNano()) / 1e9
		row.LastActive = &at
	}
	return row
}

// doorChats reads the install's chat conversations from the route's chats
// op as recent-list rows, at most lib.ConsoleReadListMax of them (the op
// pages without a cursor; more says some weren't listed). A failed read,
// a refusal included, is logged and lists no chat rows: the rail still
// shows the asker's console conversations.
func (s *server) doorChats(ctx context.Context, token string) (rows []recentSession, more bool) {
	answer, err := s.door.read(ctx, lib.ConsoleReadChats, lib.ConsoleReadAsk{Token: token, Limit: lib.ConsoleReadListMax}, doorChatsReadTimeout)
	if err != nil {
		log.Printf(logPrefix+"recent list: chat conversations not listed: %v", err)
		return nil, false
	}
	rows = make([]recentSession, 0, len(answer.Chats))
	for _, c := range answer.Chats {
		if c.ID == "" {
			continue
		}
		rows = append(rows, doorChatRow(c))
	}
	return rows, answer.More
}

// doorRecentSessions is handleRecentSessions with the door on: the asker's
// own console conversations from the route's conversations op (at most
// lib.ConsoleReadListMax), as this console's session ids, and the
// install's chat conversations from its chats op (doorChats), newest
// first. Conversations of another console client, whose keys aren't 32
// hex, are left out. The page names a thread from its own record or its
// first ask, and lists chat rows apart, as rows that don't open.
func (s *server) doorRecentSessions(w http.ResponseWriter, r *http.Request) {
	token := s.loginToken(r)
	if token == "" {
		writeError(w, http.StatusForbidden, "history_needs_login", doorNeedsLoginDetail)
		return
	}
	var chats []recentSession
	var chatsMore bool
	done := make(chan struct{})
	go func() {
		defer close(done)
		chats, chatsMore = s.doorChats(r.Context(), token)
	}()
	answer, err := s.door.read(r.Context(), lib.ConsoleReadConversations, lib.ConsoleReadAsk{Token: token}, 0)
	<-done
	if err != nil {
		writeDoorReadError(w, err)
		return
	}
	sessions := make([]recentSession, 0, len(answer.Conversations)+len(chats))
	for _, c := range answer.Conversations {
		sid := sessionIDPrefix + strings.TrimPrefix(c.Key, "console:")
		if !strings.HasPrefix(c.Key, "console:") || !sessionIDPattern.MatchString(sid) {
			continue
		}
		at := float64(c.LastActivity.UnixNano()) / 1e9
		turns := c.Turns
		sessions = append(sessions, recentSession{ID: sid, Kind: kindConsole, Console: true, LastActive: &at, MessageCount: &turns})
	}
	sessions = append(sessions, chats...)
	// Newest first; a row without a time (a direct-conversation row whose
	// records carry none) goes last.
	sort.SliceStable(sessions, func(i, j int) bool {
		a, b := sessions[i].LastActive, sessions[j].LastActive
		if a == nil || b == nil {
			return a != nil && b == nil
		}
		return *a > *b
	})
	out := map[string]any{"sessions": sessions}
	if chatsMore {
		out["chats_more"] = true
	}
	writeJSON(w, http.StatusOK, out)
}
