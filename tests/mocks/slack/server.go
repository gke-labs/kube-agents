package main

import (
	"cmp"
	_ "embed"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gorilla/websocket"
)

const (
	defaultListenAddr       = ":8080"
	defaultWorkspaceID      = "TDOGFOOD"
	defaultWorkspaceName    = "kube-agents-dev"
	defaultWorkspaceURL     = "https://mock.slack.test/"
	botUserID               = "UBOT001"
	botID                   = "BBOT001"
	botUsername             = "kube-agents"
	botDisplayName          = "kube-agents"
	botEmail                = "bot@example.com"
	appID                   = "AEMU001"
	seedUserJustinID        = "UJUSTIN"
	seedUserAliceID         = "UALICE"
	seedUserBobID           = "UBOB"
	seedDMJustinID          = "D01JUSTIN"
	seedDMAliceID           = "D01ALICE0"
	seedDMBobID             = "D01BOB000"
	seedChannelOpsID        = "C01OPS001"
	seedChannelIncidentsID  = "C01INC001"
	channelTypeIM           = "im"
	channelTypePublic       = "channel"
	listTypePublicChannel   = "public_channel"
	listTypePrivateChannel  = "private_channel"
	listTypeIM              = "im"
	channelIDPrefix         = "C01"
	dmIDPrefix              = "D01"
	userIDPrefix            = "U01"
	userBearerPrefix        = "xoxp-"
	rotatingUserPrefix      = "xoxe.xoxp-"
	bearerHeaderPrefix      = "Bearer "
	minGeneratedIDLen       = 9
	defaultHistoryLimit     = 200
	wsReadLimitBytes        = 1 << 20
	httpBodyLimitBytes      = 1 << 20
	wsPingInterval          = 25 * time.Second
	wsWriteTimeout          = 10 * time.Second
	sseKeepaliveInterval    = 20 * time.Second
	sseBufferSize           = 16
	helloApproxConnSecs     = 3600
	tsSubsecondMod          = 1000000
	logTruncateLimit        = 120
	mentionPlaceholder      = "\x00BOTMENTION\x00"
	mentionAliasBot         = "@kube-agents"
	mentionAliasKage        = "@kage"
	mockVerificationMarker  = "mock-slack-verification"
	actionTypeButton        = "button"
	actionTypeFeedback      = "feedback_buttons"
	subtypeThreadBroadcast  = "thread_broadcast"
	statusClosed            = "closed"
	httpSchemeHTTPS         = "https"
	wsSchemePlain           = "ws"
	wsSchemeSecure          = "wss"
	headerAuthorization     = "Authorization"
	headerContentType       = "Content-Type"
	headerCacheControl      = "Cache-Control"
	headerConnection        = "Connection"
	headerForwardedProto    = "X-Forwarded-Proto"
	mimeJSON                = "application/json; charset=utf-8"
	mimeHTML                = "text/html; charset=utf-8"
	mimeEventStream         = "text/event-stream"
	mimeJSONPrefix          = "application/json"
	cacheNoCache            = "no-cache"
	connKeepAlive           = "keep-alive"
	routeRoot               = "/"
	routeHealthz            = "/healthz"
	routeSocket             = "/socket"
	routeSlackAPIPrefix     = "/api/"
	methodAuthTest          = "auth.test"
	methodConnectionsOpen   = "apps.connections.open"
	methodChatPostMessage   = "chat.postMessage"
	methodChatUpdate        = "chat.update"
	methodChatPostEphemeral = "chat.postEphemeral"
	methodConvCreate        = "conversations.create"
	methodConvHistory       = "conversations.history"
	methodConvInfo          = "conversations.info"
	methodConvList          = "conversations.list"
	methodConvMembers       = "conversations.members"
	methodConvOpen          = "conversations.open"
	methodConvReplies       = "conversations.replies"
	methodConvSetTopic      = "conversations.setTopic"
	methodUsersInfo         = "users.info"
	methodUsersList         = "users.list"
	methodReactionsAdd      = "reactions.add"
	methodReactionsRemove   = "reactions.remove"
	methodSessionsSetStatus = "agents.sessions.setStatus"
	methodSessionsRename    = "agents.sessions.rename"
	methodMockStatus        = "mock.status"
	methodMockEvents        = "mock.events"
	methodMockBlockAction   = "mock.blockAction"
	methodMockStopSession   = "mock.stopSession"
	methodMockCreateUser    = "mock.createUser"
	errChannelNotFound      = "channel_not_found"
	errMessageNotFound      = "message_not_found"
	errThreadNotFound       = "thread_not_found"
	errInvalidArguments     = "invalid_arguments"
	emptyJSONArray          = "[]"
	emptyJSONNull           = "null"
)

// slackWireEscaper mirrors Slack Events API entity encoding for user messages.
var slackWireEscaper = strings.NewReplacer("&", "&amp;", "<", "&lt;", ">", "&gt;")

//go:embed index.html
var indexHTML []byte

// User represents a mock Slack workspace member or bot.
type User struct {
	ID          string
	Name        string
	DisplayName string
	Email       string
	IsBot       bool
}

// Channel represents a mock Slack public channel or DM conversation.
type Channel struct {
	ID      string
	Name    string
	Topic   string
	Type    string
	Owner   string
	Members []string
}

// Reaction represents an emoji reaction on a message.
type Reaction struct {
	Name  string   `json:"name"`
	Users []string `json:"users"`
	Count int      `json:"count"`
}

// EditedInfo mirrors Slack's message.edited object.
type EditedInfo struct {
	User string `json:"user"`
	TS   string `json:"ts"`
}

// Message represents one stored Slack message.
type Message struct {
	TS          string
	ThreadTS    string
	Channel     string
	User        string
	BotID       string
	Text        string
	Blocks      json.RawMessage
	Attachments json.RawMessage
	Reactions   []Reaction
	Edited      *EditedInfo
	Broadcast   bool
	EphemeralTo string
	CreatedAt   time.Time
}

type wsClient struct {
	conn *websocket.Conn
	mu   sync.Mutex
}

func (c *wsClient) sendJSON(v any) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.conn.SetWriteDeadline(time.Now().Add(wsWriteTimeout)); err != nil {
		return err
	}
	return c.conn.WriteJSON(v)
}

func (c *wsClient) sendPing() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.conn.SetWriteDeadline(time.Now().Add(wsWriteTimeout)); err != nil {
		return err
	}
	return c.conn.WriteMessage(websocket.PingMessage, nil)
}

// Server serves the mock Slack Web API, Socket Mode WebSocket, and browser UI.
type Server struct {
	workspaceName string
	log           *slog.Logger
	store         *sqliteStore

	mu           sync.RWMutex
	users        map[string]User
	userOrder    []string
	channels     map[string]Channel
	channelOrder []string
	messages     map[string][]Message
	threadStatus map[string]string
	threadTitles map[string]string
	sockets      map[*wsClient]struct{}
	sseClients   map[chan int64]struct{}
	tsSeq        atomic.Int64
	envSeq       atomic.Int64
	stateSeq     atomic.Int64
	upgrader     websocket.Upgrader
}

// NewServer creates an in-memory mock Slack server seeded with demo users and channels.
func NewServer(workspaceName string, logger *slog.Logger) *Server {
	srv, err := NewServerWithDB(workspaceName, "", logger)
	if err != nil {
		// In-memory initialization does not open external storage and cannot fail.
		panic(err)
	}
	return srv
}

// NewServerWithDB creates a mock Slack server backed by SQLite when dbPath is non-empty.
func NewServerWithDB(workspaceName, dbPath string, logger *slog.Logger) (*Server, error) {
	if workspaceName == "" {
		workspaceName = defaultWorkspaceName
	}
	if logger == nil {
		logger = slog.Default()
	}
	var store *sqliteStore
	if dbPath != "" {
		var err error
		store, err = openSQLiteStore(dbPath)
		if err != nil {
			return nil, err
		}
	}
	s := &Server{
		workspaceName: workspaceName,
		log:           logger,
		store:         store,
		users:         map[string]User{},
		channels:      map[string]Channel{},
		messages:      map[string][]Message{},
		threadStatus:  map[string]string{},
		threadTitles:  map[string]string{},
		sockets:       map[*wsClient]struct{}{},
		sseClients:    map[chan int64]struct{}{},
		upgrader: websocket.Upgrader{
			CheckOrigin: func(*http.Request) bool { return true },
		},
	}

	if store != nil {
		loaded, err := store.loadAll()
		if err != nil {
			_ = store.close()
			return nil, err
		}
		if len(loaded.users) > 0 {
			for _, u := range loaded.users {
				s.users[u.ID] = u
				s.userOrder = append(s.userOrder, u.ID)
			}
			for _, c := range loaded.channels {
				s.channels[c.ID] = c
				s.channelOrder = append(s.channelOrder, c.ID)
				s.messages[c.ID] = []Message{}
			}
			for _, m := range loaded.messages {
				s.messages[m.Channel] = append(s.messages[m.Channel], m)
			}
			s.threadStatus = loaded.threadStatus
			s.threadTitles = loaded.threadTitles
			s.tsSeq.Store(int64(len(loaded.messages)))
			return s, nil
		}
	}

	seedUsers := []User{
		{ID: seedUserJustinID, Name: "justin", DisplayName: "Justin", Email: "justin@example.com"},
		{ID: seedUserAliceID, Name: "alice", DisplayName: "Alice", Email: "alice@example.com"},
		{ID: seedUserBobID, Name: "bob", DisplayName: "Bob", Email: "bob@example.com"},
		{ID: botUserID, Name: botUsername, DisplayName: botDisplayName, Email: botEmail, IsBot: true},
	}
	for _, u := range seedUsers {
		s.users[u.ID] = u
		s.userOrder = append(s.userOrder, u.ID)
		if err := s.store.upsertUser(len(s.userOrder), u); err != nil {
			_ = s.store.close()
			return nil, err
		}
	}

	allMembers := []string{seedUserJustinID, seedUserAliceID, seedUserBobID, botUserID}
	seedChannels := []Channel{
		{
			ID:      seedChannelOpsID,
			Name:    "ops",
			Topic:   "Home channel for alerts, drift reports, and @kube-agents asks",
			Type:    channelTypePublic,
			Members: slices.Clone(allMembers),
		},
		{
			ID:      seedChannelIncidentsID,
			Name:    "incidents",
			Topic:   "Active incident coordination and triage threads",
			Type:    channelTypePublic,
			Members: slices.Clone(allMembers),
		},
		{
			ID:      seedDMJustinID,
			Name:    botDisplayName,
			Topic:   "Direct messages with kube-agents",
			Type:    channelTypeIM,
			Owner:   seedUserJustinID,
			Members: []string{seedUserJustinID, botUserID},
		},
		{
			ID:      seedDMAliceID,
			Name:    botDisplayName,
			Topic:   "Direct messages with kube-agents",
			Type:    channelTypeIM,
			Owner:   seedUserAliceID,
			Members: []string{seedUserAliceID, botUserID},
		},
		{
			ID:      seedDMBobID,
			Name:    botDisplayName,
			Topic:   "Direct messages with kube-agents",
			Type:    channelTypeIM,
			Owner:   seedUserBobID,
			Members: []string{seedUserBobID, botUserID},
		},
	}
	for _, c := range seedChannels {
		s.channels[c.ID] = c
		s.channelOrder = append(s.channelOrder, c.ID)
		s.messages[c.ID] = []Message{}
		if err := s.store.upsertChannel(len(s.channelOrder), c); err != nil {
			_ = s.store.close()
			return nil, err
		}
	}
	// Seed 1:1 DMs between every pair of humans so each user sees DMs with
	// every teammate as well as kube-agents.
	humanIDs := []string{seedUserJustinID, seedUserAliceID, seedUserBobID}
	for i := range humanIDs {
		for j := i + 1; j < len(humanIDs); j++ {
			s.ensureDMChannelLocked(humanIDs[i], humanIDs[j])
		}
	}
	return s, nil
}

// Close releases any underlying persistence resources.
func (s *Server) Close() error {
	return s.store.close()
}

// Handler returns the HTTP handler wiring the Slack API, Socket Mode, and UI.
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc(routeRoot, s.handleIndex)
	mux.HandleFunc(routeHealthz, s.handleHealthz)
	mux.HandleFunc(routeSocket, s.handleSocket)
	mux.HandleFunc(routeSlackAPIPrefix, s.handleSlackAPI)
	return mux
}

func (s *Server) handleIndex(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != routeRoot {
		http.NotFound(w, r)
		return
	}
	w.Header().Set(headerContentType, mimeHTML)
	_, _ = w.Write(indexHTML)
}

func (s *Server) handleHealthz(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, map[string]any{"ok": true})
}

func (s *Server) nextTS() string {
	seq := s.tsSeq.Add(1)
	return fmt.Sprintf("%d.%06d", time.Now().Unix(), seq%tsSubsecondMod)
}

func (s *Server) nextEnvelopeID() string {
	return fmt.Sprintf("mock-env-%d-%d", time.Now().UnixNano(), s.envSeq.Add(1))
}

func (s *Server) notifyChanged() {
	seq := s.stateSeq.Add(1)
	s.mu.RLock()
	clients := make([]chan int64, 0, len(s.sseClients))
	for ch := range s.sseClients {
		clients = append(clients, ch)
	}
	s.mu.RUnlock()
	for _, ch := range clients {
		select {
		case ch <- seq:
		default:
		}
	}
}

func (s *Server) sendToGateway(envelope map[string]any) int {
	s.mu.RLock()
	targets := make([]*wsClient, 0, len(s.sockets))
	for c := range s.sockets {
		targets = append(targets, c)
	}
	s.mu.RUnlock()
	delivered := 0
	for _, c := range targets {
		if err := c.sendJSON(envelope); err != nil {
			s.log.Warn("socket mode write failed", "err", err)
			continue
		}
		delivered++
	}
	return delivered
}

func writeJSON(w http.ResponseWriter, v any) {
	w.Header().Set(headerContentType, mimeJSON)
	if err := json.NewEncoder(w).Encode(v); err != nil {
		slog.Default().Warn("json response write failed", "err", err)
	}
}

func parseSlackParams(r *http.Request) map[string]string {
	params := map[string]string{}
	for k, vals := range r.URL.Query() {
		if len(vals) > 0 {
			params[k] = vals[0]
		}
	}
	ct := r.Header.Get(headerContentType)
	body, err := io.ReadAll(io.LimitReader(r.Body, httpBodyLimitBytes))
	if err != nil || len(body) == 0 {
		return params
	}
	if strings.HasPrefix(ct, mimeJSONPrefix) || (len(body) > 0 && body[0] == '{') {
		var raw map[string]json.RawMessage
		if json.Unmarshal(body, &raw) == nil {
			for k, v := range raw {
				var str string
				if json.Unmarshal(v, &str) == nil {
					params[k] = str
				} else {
					params[k] = string(v)
				}
			}
			return params
		}
	}
	if vals, err := url.ParseQuery(string(body)); err == nil {
		for k, v := range vals {
			if len(v) > 0 {
				params[k] = v[0]
			}
		}
	}
	return params
}

// resolveCaller determines whether an API request is made with a Slack user
// credential (xoxp-<userID> or xoxe.xoxp-<userID>) or as the bot (xoxb-*).
func (s *Server) resolveCaller(r *http.Request, params map[string]string) (actorID string, isHuman bool) {
	raw := strings.TrimSpace(r.Header.Get(headerAuthorization))
	if cut, ok := strings.CutPrefix(raw, bearerHeaderPrefix); ok {
		raw = strings.TrimSpace(cut)
	} else if q := strings.TrimSpace(params["token"]); q != "" {
		raw = q
	}
	var suffix string
	switch {
	case strings.HasPrefix(raw, rotatingUserPrefix):
		suffix = strings.TrimPrefix(raw, rotatingUserPrefix)
	case strings.HasPrefix(raw, userBearerPrefix):
		suffix = strings.TrimPrefix(raw, userBearerPrefix)
	default:
		return botUserID, false
	}

	s.mu.RLock()
	defer s.mu.RUnlock()
	if suffix != "" {
		if u, ok := s.users[suffix]; ok && !u.IsBot {
			return u.ID, true
		}
		upper := strings.ToUpper(suffix)
		if u, ok := s.users[upper]; ok && !u.IsBot {
			return u.ID, true
		}
		lower := strings.ToLower(suffix)
		for _, id := range s.userOrder {
			u := s.users[id]
			if !u.IsBot && (u.Name == lower || strings.HasPrefix(upper, u.ID+"-")) {
				return u.ID, true
			}
		}
	}
	return seedUserJustinID, true
}

func (s *Server) handleSlackAPI(w http.ResponseWriter, r *http.Request) {
	method := strings.TrimPrefix(r.URL.Path, routeSlackAPIPrefix)
	if method == methodMockEvents {
		s.handleMockEvents(w, r)
		return
	}
	params := parseSlackParams(r)
	actorID, isHuman := s.resolveCaller(r, params)

	switch method {
	case methodAuthTest:
		s.handleAuthTest(w, actorID, isHuman)
	case methodConnectionsOpen:
		s.handleConnectionsOpen(w, r)
	case methodChatPostMessage:
		s.handleChatPostMessage(w, params, actorID, isHuman, false)
	case methodChatPostEphemeral:
		s.handleChatPostMessage(w, params, actorID, isHuman, true)
	case methodChatUpdate:
		s.handleChatUpdate(w, params, actorID)
	case methodConvCreate:
		s.handleConversationsCreate(w, params)
	case methodConvHistory:
		s.handleConversationsHistory(w, params)
	case methodConvReplies:
		s.handleConversationsReplies(w, params)
	case methodConvSetTopic:
		s.handleConversationsSetTopic(w, params)
	case methodConvOpen:
		s.handleConversationsOpen(w, params, actorID)
	case methodConvMembers:
		s.handleConversationsMembers(w, params)
	case methodConvInfo:
		s.handleConversationsInfo(w, params, actorID)
	case methodConvList:
		s.handleConversationsList(w, params, actorID)
	case methodUsersInfo:
		s.handleUsersInfo(w, params)
	case methodUsersList:
		s.handleUsersList(w)
	case methodReactionsAdd:
		s.updateReaction(params["channel"], params["timestamp"], params["name"], actorID, true)
		writeJSON(w, map[string]any{"ok": true})
	case methodReactionsRemove:
		s.updateReaction(params["channel"], params["timestamp"], params["name"], actorID, false)
		writeJSON(w, map[string]any{"ok": true})
	case methodSessionsSetStatus:
		s.handleSessionSetStatus(w, params)
	case methodSessionsRename:
		s.handleSessionRename(w, params)
	case methodMockStatus:
		s.handleMockStatus(w)
	case methodMockBlockAction:
		s.handleMockBlockAction(w, params, actorID)
	case methodMockStopSession:
		s.handleMockStopSession(w, params, actorID)
	case methodMockCreateUser:
		s.handleMockCreateUser(w, params)
	default:
		s.log.Info("slack api passthrough", "method", method)
		writeJSON(w, map[string]any{"ok": true})
	}
}

func (s *Server) handleAuthTest(w http.ResponseWriter, actorID string, isHuman bool) {
	s.mu.RLock()
	u, ok := s.users[actorID]
	s.mu.RUnlock()
	if !ok {
		u = User{ID: botUserID, Name: botUsername, IsBot: true}
	}
	resp := map[string]any{
		"ok":      true,
		"url":     defaultWorkspaceURL,
		"team":    s.workspaceName,
		"user":    u.Name,
		"team_id": defaultWorkspaceID,
		"user_id": u.ID,
	}
	if !isHuman {
		resp["bot_id"] = botID
	}
	writeJSON(w, resp)
}

func (s *Server) handleConnectionsOpen(w http.ResponseWriter, r *http.Request) {
	scheme := wsSchemePlain
	if r.TLS != nil || r.Header.Get(headerForwardedProto) == httpSchemeHTTPS {
		scheme = wsSchemeSecure
	}
	wsURL := fmt.Sprintf("%s://%s%s", scheme, r.Host, routeSocket)
	s.log.Info("apps.connections.open", "wsURL", wsURL)
	writeJSON(w, map[string]any{
		"ok":  true,
		"url": wsURL,
	})
}

func (s *Server) handleChatPostMessage(w http.ResponseWriter, params map[string]string, actorID string, isHuman, ephemeral bool) {
	channel := params["channel"]
	if channel == "" {
		writeJSON(w, map[string]any{"ok": false, "error": errChannelNotFound})
		return
	}
	text := params["text"]
	if isHuman {
		botMention := "<@" + botUserID + ">"
		text = strings.ReplaceAll(text, mentionAliasBot, botMention)
		text = strings.ReplaceAll(text, mentionAliasKage, botMention)
	}

	ts := s.nextTS()
	threadTS := params["thread_ts"]
	broadcast := params["reply_broadcast"] == "true" && threadTS != ""
	msg := Message{
		TS:        ts,
		ThreadTS:  threadTS,
		Channel:   channel,
		User:      actorID,
		Text:      text,
		Broadcast: broadcast,
		CreatedAt: time.Now().UTC(),
	}
	if !isHuman {
		msg.BotID = botID
	}
	if ephemeral {
		msg.EphemeralTo = params["user"]
	}
	if b := strings.TrimSpace(params["blocks"]); b != "" && b != emptyJSONArray && b != emptyJSONNull {
		msg.Blocks = json.RawMessage(b)
	}
	if a := strings.TrimSpace(params["attachments"]); a != "" && a != emptyJSONArray && a != emptyJSONNull {
		msg.Attachments = json.RawMessage(a)
	}

	s.mu.Lock()
	ch, ok := s.channels[channel]
	if !ok {
		if isHuman {
			s.mu.Unlock()
			writeJSON(w, map[string]any{"ok": false, "error": errChannelNotFound})
			return
		}
		ch = Channel{
			ID:      channel,
			Name:    channel,
			Type:    channelTypePublic,
			Members: []string{seedUserJustinID, botUserID},
		}
		s.channels[channel] = ch
		s.channelOrder = append(s.channelOrder, channel)
		if err := s.store.upsertChannel(len(s.channelOrder), ch); err != nil {
			s.log.Error("persist channel", "channel", channel, "err", err)
		}
	}
	parentUser := ""
	if threadTS != "" {
		for _, m := range s.messages[channel] {
			if m.TS == threadTS {
				parentUser = m.User
				break
			}
		}
	}
	s.messages[channel] = append(s.messages[channel], msg)
	if err := s.store.insertMessage(msg); err != nil {
		s.log.Error("persist message", "channel", channel, "ts", ts, "err", err)
	}
	s.mu.Unlock()
	s.notifyChanged()

	delivered := 0
	if isHuman && !ephemeral && slices.Contains(ch.Members, botUserID) {
		eventText := slackWireEscapePreservingMentions(text)
		eventObj := map[string]any{
			"type":         "message",
			"channel":      ch.ID,
			"channel_type": ch.Type,
			"user":         actorID,
			"team":         defaultWorkspaceID,
			"user_team":    defaultWorkspaceID,
			"text":         eventText,
			"ts":           ts,
			"event_ts":     ts,
		}
		if threadTS != "" {
			eventObj["thread_ts"] = threadTS
			if parentUser != "" {
				eventObj["parent_user_id"] = parentUser
			}
			if broadcast {
				eventObj["subtype"] = subtypeThreadBroadcast
			}
		}
		envelope := map[string]any{
			"envelope_id":              s.nextEnvelopeID(),
			"type":                     "events_api",
			"accepts_response_payload": false,
			"payload": map[string]any{
				"token":      mockVerificationMarker,
				"team_id":    defaultWorkspaceID,
				"api_app_id": appID,
				"type":       "event_callback",
				"event_id":   fmt.Sprintf("Ev%d", time.Now().UnixNano()),
				"event_time": time.Now().Unix(),
				"event":      eventObj,
			},
		}
		delivered = s.sendToGateway(envelope)
	}

	s.log.Info("chat.postMessage", "channel", channel, "user", actorID, "thread_ts", threadTS, "ts", ts, "delivered", delivered, "text", truncate(text, logTruncateLimit))
	writeJSON(w, map[string]any{
		"ok":         true,
		"channel":    channel,
		"ts":         ts,
		"message_ts": ts,
		"delivered":  delivered,
		"message":    slackMessageJSON(msg, nil),
	})
}

func (s *Server) handleChatUpdate(w http.ResponseWriter, params map[string]string, actorID string) {
	channel := params["channel"]
	ts := params["ts"]
	s.mu.Lock()
	found := false
	list := s.messages[channel]
	for i := range list {
		if list[i].TS == ts {
			if text, ok := params["text"]; ok {
				list[i].Text = text
			}
			if b, ok := params["blocks"]; ok {
				trimmed := strings.TrimSpace(b)
				if trimmed == "" || trimmed == emptyJSONArray || trimmed == emptyJSONNull {
					list[i].Blocks = nil
				} else {
					list[i].Blocks = json.RawMessage(trimmed)
				}
			}
			if a, ok := params["attachments"]; ok {
				trimmed := strings.TrimSpace(a)
				if trimmed == "" || trimmed == emptyJSONArray || trimmed == emptyJSONNull {
					list[i].Attachments = nil
				} else {
					list[i].Attachments = json.RawMessage(trimmed)
				}
			}
			list[i].Edited = &EditedInfo{User: actorID, TS: s.nextTS()}
			if err := s.store.updateMessage(list[i]); err != nil {
				s.log.Error("persist message update", "channel", channel, "ts", ts, "err", err)
			}
			found = true
			break
		}
	}
	s.mu.Unlock()
	if !found {
		writeJSON(w, map[string]any{"ok": false, "error": errMessageNotFound})
		return
	}
	s.notifyChanged()
	s.log.Info("chat.update", "channel", channel, "ts", ts, "text", truncate(params["text"], logTruncateLimit))
	writeJSON(w, map[string]any{
		"ok":      true,
		"channel": channel,
		"ts":      ts,
		"text":    params["text"],
	})
}

func (s *Server) handleConversationsCreate(w http.ResponseWriter, params map[string]string) {
	name := strings.TrimPrefix(strings.ToLower(strings.TrimSpace(params["name"])), "#")
	if name == "" {
		writeJSON(w, map[string]any{"ok": false, "error": errInvalidArguments})
		return
	}
	id := buildSlackID(channelIDPrefix, name)
	s.mu.Lock()
	ch, exists := s.channels[id]
	if !exists {
		ch = Channel{
			ID:      id,
			Name:    name,
			Topic:   strings.TrimSpace(params["topic"]),
			Type:    channelTypePublic,
			Members: slices.Clone(s.userOrder),
		}
		s.channels[id] = ch
		s.channelOrder = append(s.channelOrder, id)
		s.messages[id] = []Message{}
		if err := s.store.upsertChannel(len(s.channelOrder), ch); err != nil {
			s.log.Error("persist channel", "channel", id, "err", err)
		}
	}
	s.mu.Unlock()
	s.notifyChanged()
	writeJSON(w, map[string]any{
		"ok":      true,
		"channel": slackChannelJSON(ch, ""),
	})
}

func (s *Server) handleConversationsSetTopic(w http.ResponseWriter, params map[string]string) {
	channel := params["channel"]
	topic := strings.TrimSpace(params["topic"])
	s.mu.Lock()
	ch, ok := s.channels[channel]
	if !ok {
		s.mu.Unlock()
		writeJSON(w, map[string]any{"ok": false, "error": errChannelNotFound})
		return
	}
	ch.Topic = topic
	s.channels[channel] = ch
	if err := s.store.upsertChannel(len(s.channelOrder), ch); err != nil {
		s.log.Error("persist channel topic", "channel", channel, "err", err)
	}
	s.mu.Unlock()
	s.notifyChanged()
	writeJSON(w, map[string]any{"ok": true, "topic": topic})
}

func (s *Server) handleConversationsHistory(w http.ResponseWriter, params map[string]string) {
	channel := params["channel"]
	oldest := strings.TrimSpace(params["oldest"])
	latest := strings.TrimSpace(params["latest"])
	limit := parsePositiveLimit(params["limit"], defaultHistoryLimit)

	s.mu.RLock()
	if _, ok := s.channels[channel]; !ok {
		s.mu.RUnlock()
		writeJSON(w, map[string]any{"ok": false, "error": errChannelNotFound})
		return
	}
	all := slices.Clone(s.messages[channel])
	s.mu.RUnlock()

	slices.SortStableFunc(all, compareMessagesByDate)

	repliesByRoot := map[string][]Message{}
	for _, m := range all {
		if m.ThreadTS != "" && m.ThreadTS != m.TS {
			repliesByRoot[m.ThreadTS] = append(repliesByRoot[m.ThreadTS], m)
		}
	}

	var top []Message
	for _, m := range all {
		if m.ThreadTS != "" && m.ThreadTS != m.TS && !m.Broadcast {
			continue
		}
		if oldest != "" && compareTS(m.TS, oldest) < 0 {
			continue
		}
		if latest != "" && compareTS(m.TS, latest) > 0 {
			continue
		}
		top = append(top, m)
	}

	// Slack's conversations.history returns messages newest-first.
	slices.Reverse(top)
	if len(top) > limit {
		top = top[:limit]
	}

	out := make([]map[string]any, 0, len(top))
	for _, m := range top {
		var replies []Message
		if m.ThreadTS == "" || m.ThreadTS == m.TS {
			replies = repliesByRoot[m.TS]
		}
		out = append(out, slackMessageJSON(m, replies))
	}

	writeJSON(w, map[string]any{
		"ok":                true,
		"messages":          out,
		"has_more":          false,
		"response_metadata": map[string]any{"next_cursor": ""},
	})
}

func (s *Server) handleConversationsReplies(w http.ResponseWriter, params map[string]string) {
	channel := params["channel"]
	rootTS := strings.TrimSpace(params["ts"])
	oldest := strings.TrimSpace(params["oldest"])
	limit := parsePositiveLimit(params["limit"], defaultHistoryLimit)

	s.mu.RLock()
	if _, ok := s.channels[channel]; !ok {
		s.mu.RUnlock()
		writeJSON(w, map[string]any{"ok": false, "error": errChannelNotFound})
		return
	}
	all := slices.Clone(s.messages[channel])
	s.mu.RUnlock()

	slices.SortStableFunc(all, compareMessagesByDate)

	var (
		root    *Message
		replies []Message
	)
	for i := range all {
		m := all[i]
		if m.TS == rootTS {
			cp := m
			root = &cp
			continue
		}
		if m.ThreadTS == rootTS {
			replies = append(replies, m)
		}
	}
	if root == nil {
		writeJSON(w, map[string]any{"ok": false, "error": errThreadNotFound})
		return
	}

	// Slack's conversations.replies returns the root first, then replies in chronological order.
	out := make([]map[string]any, 0, 1+len(replies))
	out = append(out, slackMessageJSON(*root, replies))
	for _, r := range replies {
		if oldest != "" && compareTS(r.TS, oldest) < 0 {
			continue
		}
		out = append(out, slackMessageJSON(r, nil))
		if len(out) >= limit {
			break
		}
	}

	writeJSON(w, map[string]any{
		"ok":                true,
		"messages":          out,
		"has_more":          false,
		"response_metadata": map[string]any{"next_cursor": ""},
	})
}

func (s *Server) handleConversationsOpen(w http.ResponseWriter, params map[string]string, actorID string) {
	usersParam := strings.TrimSpace(params["users"])
	targetUser := strings.Split(usersParam, ",")[0]
	if targetUser == "" {
		targetUser = seedUserJustinID
	}
	s.mu.Lock()
	ch := s.ensureDMChannelLocked(actorID, targetUser)
	s.mu.Unlock()
	s.notifyChanged()
	writeJSON(w, map[string]any{
		"ok": true,
		"channel": map[string]any{
			"id":    ch.ID,
			"is_im": true,
			"user":  targetUser,
		},
	})
}

func (s *Server) handleConversationsMembers(w http.ResponseWriter, params map[string]string) {
	channel := params["channel"]
	s.mu.RLock()
	ch, ok := s.channels[channel]
	members := slices.Clone(s.userOrder)
	if ok && len(ch.Members) > 0 {
		members = slices.Clone(ch.Members)
	}
	s.mu.RUnlock()
	writeJSON(w, map[string]any{
		"ok":                true,
		"members":           members,
		"response_metadata": map[string]any{"next_cursor": ""},
	})
}

func (s *Server) handleConversationsInfo(w http.ResponseWriter, params map[string]string, actorID string) {
	channel := params["channel"]
	s.mu.RLock()
	ch, ok := s.channels[channel]
	s.mu.RUnlock()
	if !ok {
		writeJSON(w, map[string]any{"ok": false, "error": errChannelNotFound})
		return
	}
	writeJSON(w, map[string]any{
		"ok":      true,
		"channel": slackChannelJSON(ch, actorID),
	})
}

func (s *Server) handleConversationsList(w http.ResponseWriter, params map[string]string, actorID string) {
	typesParam := strings.TrimSpace(params["types"])
	wantPublic := true
	wantIM := false
	if typesParam != "" {
		wantPublic = false
		for _, part := range strings.Split(typesParam, ",") {
			switch strings.TrimSpace(part) {
			case listTypePublicChannel, listTypePrivateChannel:
				wantPublic = true
			case listTypeIM:
				wantIM = true
			}
		}
	}

	s.mu.RLock()
	list := make([]map[string]any, 0, len(s.channelOrder))
	for _, id := range s.channelOrder {
		ch := s.channels[id]
		if ch.Type == channelTypeIM {
			if !wantIM || !slices.Contains(ch.Members, actorID) {
				continue
			}
		} else if !wantPublic {
			continue
		}
		list = append(list, slackChannelJSON(ch, actorID))
	}
	s.mu.RUnlock()
	writeJSON(w, map[string]any{
		"ok":                true,
		"channels":          list,
		"response_metadata": map[string]any{"next_cursor": ""},
	})
}

func (s *Server) handleUsersInfo(w http.ResponseWriter, params map[string]string) {
	uid := params["user"]
	s.mu.RLock()
	u, ok := s.users[uid]
	s.mu.RUnlock()
	if !ok {
		u = User{
			ID:          uid,
			Name:        strings.ToLower(uid),
			DisplayName: uid,
			Email:       strings.ToLower(uid) + "@example.com",
		}
	}
	writeJSON(w, map[string]any{
		"ok":   true,
		"user": slackUserJSON(u),
	})
}

func (s *Server) handleUsersList(w http.ResponseWriter) {
	s.mu.RLock()
	members := make([]map[string]any, 0, len(s.userOrder))
	for _, id := range s.userOrder {
		members = append(members, slackUserJSON(s.users[id]))
	}
	s.mu.RUnlock()
	writeJSON(w, map[string]any{
		"ok":                true,
		"members":           members,
		"response_metadata": map[string]any{"next_cursor": ""},
	})
}

func (s *Server) handleSessionSetStatus(w http.ResponseWriter, params map[string]string) {
	chID := params["channel_id"]
	thTS := params["thread_ts"]
	status := params["status"]
	if chID != "" && thTS != "" {
		s.mu.Lock()
		if status == statusClosed || status == "" {
			delete(s.threadStatus, chID+"/"+thTS)
			if err := s.store.setThreadStatus(chID+"/"+thTS, ""); err != nil {
				s.log.Error("persist thread status", "channel", chID, "thread_ts", thTS, "err", err)
			}
		} else {
			s.threadStatus[chID+"/"+thTS] = status
			if err := s.store.setThreadStatus(chID+"/"+thTS, status); err != nil {
				s.log.Error("persist thread status", "channel", chID, "thread_ts", thTS, "err", err)
			}
		}
		s.mu.Unlock()
		s.notifyChanged()
	}
	writeJSON(w, map[string]any{"ok": true})
}

func (s *Server) handleSessionRename(w http.ResponseWriter, params map[string]string) {
	chID := params["channel_id"]
	thTS := params["thread_ts"]
	title := params["title"]
	if chID != "" && thTS != "" && title != "" {
		s.mu.Lock()
		s.threadTitles[chID+"/"+thTS] = title
		if err := s.store.setThreadTitle(chID+"/"+thTS, title); err != nil {
			s.log.Error("persist thread title", "channel", chID, "thread_ts", thTS, "err", err)
		}
		s.mu.Unlock()
		s.notifyChanged()
	}
	writeJSON(w, map[string]any{"ok": true})
}

func (s *Server) handleMockStatus(w http.ResponseWriter) {
	s.mu.RLock()
	statuses := make(map[string]string, len(s.threadStatus))
	for k, v := range s.threadStatus {
		statuses[k] = v
	}
	titles := make(map[string]string, len(s.threadTitles))
	for k, v := range s.threadTitles {
		titles[k] = v
	}
	conns := len(s.sockets)
	s.mu.RUnlock()
	writeJSON(w, map[string]any{
		"ok":                true,
		"workspace_name":    s.workspaceName,
		"workspace_id":      defaultWorkspaceID,
		"bot_user_id":       botUserID,
		"home_channel_id":   seedChannelOpsID,
		"gateway_connected": conns > 0,
		"gateway_conns":     conns,
		"thread_status":     statuses,
		"thread_titles":     titles,
		"seq":               s.stateSeq.Load(),
	})
}

func (s *Server) handleMockEvents(w http.ResponseWriter, r *http.Request) {
	flusher, ok := w.(http.Flusher)
	if !ok {
		http.Error(w, "streaming unsupported", http.StatusInternalServerError)
		return
	}
	w.Header().Set(headerContentType, mimeEventStream)
	w.Header().Set(headerCacheControl, cacheNoCache)
	w.Header().Set(headerConnection, connKeepAlive)

	ch := make(chan int64, sseBufferSize)
	s.mu.Lock()
	s.sseClients[ch] = struct{}{}
	curSeq := s.stateSeq.Load()
	s.mu.Unlock()

	defer func() {
		s.mu.Lock()
		delete(s.sseClients, ch)
		s.mu.Unlock()
	}()

	if _, err := fmt.Fprintf(w, "data: {\"seq\":%d}\n\n", curSeq); err != nil {
		return
	}
	flusher.Flush()

	keepalive := time.NewTicker(sseKeepaliveInterval)
	defer keepalive.Stop()

	for {
		select {
		case <-r.Context().Done():
			return
		case seq := <-ch:
			if _, err := fmt.Fprintf(w, "data: {\"seq\":%d}\n\n", seq); err != nil {
				return
			}
			flusher.Flush()
		case <-keepalive.C:
			if _, err := fmt.Fprint(w, ": keepalive\n\n"); err != nil {
				return
			}
			flusher.Flush()
		}
	}
}

func (s *Server) handleMockBlockAction(w http.ResponseWriter, params map[string]string, actorID string) {
	channel := params["channel"]
	messageTS := params["message_ts"]
	threadTS := params["thread_ts"]
	actionType := params["action_type"]
	if actionType == "" {
		actionType = actionTypeButton
	}
	actionID := params["action_id"]
	blockID := params["block_id"]
	value := params["value"]
	text := params["text"]

	s.mu.RLock()
	u := s.users[actorID]
	ch := s.channels[channel]
	var origMsg Message
	for _, m := range s.messages[channel] {
		if m.TS == messageTS {
			origMsg = m
			break
		}
	}
	s.mu.RUnlock()

	msgPayload := map[string]any{
		"type": "message",
		"ts":   messageTS,
		"text": origMsg.Text,
		"user": origMsg.User,
	}
	if threadTS != "" {
		msgPayload["thread_ts"] = threadTS
	} else if origMsg.ThreadTS != "" {
		msgPayload["thread_ts"] = origMsg.ThreadTS
	}
	if len(origMsg.Blocks) > 0 {
		msgPayload["blocks"] = origMsg.Blocks
	}
	if len(origMsg.Attachments) > 0 {
		msgPayload["attachments"] = origMsg.Attachments
	}

	actionPayload := map[string]any{
		"type":      actionType,
		"action_id": actionID,
		"block_id":  blockID,
		"value":     value,
		"action_ts": s.nextTS(),
	}
	if actionType == actionTypeFeedback {
		actionPayload["text_value"] = text
	} else {
		actionPayload["text"] = map[string]any{
			"type": "plain_text",
			"text": text,
		}
	}

	envelope := map[string]any{
		"envelope_id":              s.nextEnvelopeID(),
		"type":                     "interactive",
		"accepts_response_payload": false,
		"payload": map[string]any{
			"type":       "block_actions",
			"trigger_id": fmt.Sprintf("mock-trig-%d", time.Now().UnixNano()),
			"team": map[string]any{
				"id":     defaultWorkspaceID,
				"domain": s.workspaceName,
			},
			"user": map[string]any{
				"id":       u.ID,
				"username": u.Name,
				"name":     u.DisplayName,
				"team_id":  defaultWorkspaceID,
			},
			"channel": map[string]any{
				"id":   ch.ID,
				"name": ch.Name,
			},
			"container": map[string]any{
				"type":       "message",
				"message_ts": messageTS,
				"channel_id": ch.ID,
			},
			"message": msgPayload,
			"actions": []map[string]any{actionPayload},
		},
	}

	delivered := s.sendToGateway(envelope)
	writeJSON(w, map[string]any{"ok": true, "delivered": delivered})
}

func (s *Server) handleMockStopSession(w http.ResponseWriter, params map[string]string, actorID string) {
	channel := params["channel"]
	threadTS := params["thread_ts"]
	envelope := map[string]any{
		"envelope_id":              s.nextEnvelopeID(),
		"type":                     "events_api",
		"accepts_response_payload": false,
		"payload": map[string]any{
			"team_id":  defaultWorkspaceID,
			"type":     "event_callback",
			"event_id": fmt.Sprintf("EvStop%d", time.Now().UnixNano()),
			"event": map[string]any{
				"type":       "agent_session_stopped",
				"channel_id": channel,
				"thread_ts":  threadTS,
				"user_id":    actorID,
				"event_ts":   s.nextTS(),
			},
		},
	}
	delivered := s.sendToGateway(envelope)
	writeJSON(w, map[string]any{"ok": true, "delivered": delivered})
}

func (s *Server) handleMockCreateUser(w http.ResponseWriter, params map[string]string) {
	display := strings.TrimSpace(params["display_name"])
	if display == "" {
		writeJSON(w, map[string]any{"ok": false, "error": errInvalidArguments})
		return
	}
	handle := strings.ToLower(strings.ReplaceAll(display, " ", ""))
	uid := buildSlackID(userIDPrefix, handle)
	s.mu.Lock()
	u, exists := s.users[uid]
	if !exists {
		u = User{
			ID:          uid,
			Name:        handle,
			DisplayName: display,
			Email:       handle + "@example.com",
		}
		s.users[uid] = u
		s.userOrder = append(s.userOrder, uid)
		if err := s.store.upsertUser(len(s.userOrder), u); err != nil {
			s.log.Error("persist user", "user", uid, "err", err)
		}
		for cid, ch := range s.channels {
			if ch.Type == channelTypePublic && !slices.Contains(ch.Members, uid) {
				ch.Members = append(ch.Members, uid)
				s.channels[cid] = ch
				if err := s.store.upsertChannel(len(s.channelOrder), ch); err != nil {
					s.log.Error("persist channel members", "channel", cid, "err", err)
				}
			}
		}
		for _, otherID := range s.userOrder {
			if otherID != uid {
				s.ensureDMChannelLocked(uid, otherID)
			}
		}
	}
	dmCh := s.ensureDMChannelLocked(uid, botUserID)
	s.mu.Unlock()
	s.notifyChanged()
	writeJSON(w, map[string]any{
		"ok":         true,
		"user":       slackUserJSON(u),
		"dm_channel": slackChannelJSON(dmCh, uid),
	})
}

func (s *Server) ensureDMChannelLocked(u1, u2 string) Channel {
	for _, id := range s.channelOrder {
		ch := s.channels[id]
		if ch.Type == channelTypeIM && slices.Contains(ch.Members, u1) && slices.Contains(ch.Members, u2) {
			return ch
		}
	}
	pair := []string{u1, u2}
	slices.Sort(pair)
	dmID := buildSlackID(dmIDPrefix, pair[0]+pair[1])
	peerName := u2
	if peer, ok := s.users[u2]; ok {
		peerName = peer.DisplayName
	}
	ch := Channel{
		ID:      dmID,
		Name:    peerName,
		Topic:   "Direct messages",
		Type:    channelTypeIM,
		Members: []string{u1, u2},
	}
	s.channels[dmID] = ch
	s.channelOrder = append(s.channelOrder, dmID)
	s.messages[dmID] = []Message{}
	if err := s.store.upsertChannel(len(s.channelOrder), ch); err != nil {
		s.log.Error("persist dm channel", "channel", dmID, "err", err)
	}
	return ch
}

func (s *Server) updateReaction(channel, ts, name, user string, add bool) {
	if channel == "" || ts == "" || name == "" {
		return
	}
	s.mu.Lock()
	list := s.messages[channel]
	for i := range list {
		if list[i].TS != ts {
			continue
		}
		found := -1
		for j, r := range list[i].Reactions {
			if r.Name == name {
				found = j
				break
			}
		}
		if add {
			if found == -1 {
				list[i].Reactions = append(list[i].Reactions, Reaction{Name: name, Users: []string{user}, Count: 1})
			} else if !slices.Contains(list[i].Reactions[found].Users, user) {
				list[i].Reactions[found].Users = append(list[i].Reactions[found].Users, user)
				list[i].Reactions[found].Count = len(list[i].Reactions[found].Users)
			}
		} else if found != -1 {
			kept := slices.DeleteFunc(slices.Clone(list[i].Reactions[found].Users), func(u string) bool {
				return u == user
			})
			if len(kept) == 0 {
				list[i].Reactions = slices.Delete(list[i].Reactions, found, found+1)
			} else {
				list[i].Reactions[found].Users = kept
				list[i].Reactions[found].Count = len(kept)
			}
		}
		if err := s.store.updateMessage(list[i]); err != nil {
			s.log.Error("persist reaction update", "channel", channel, "ts", ts, "err", err)
		}
		break
	}
	s.mu.Unlock()
	s.notifyChanged()
}

func (s *Server) handleSocket(w http.ResponseWriter, r *http.Request) {
	conn, err := s.upgrader.Upgrade(w, r, nil)
	if err != nil {
		s.log.Warn("websocket upgrade failed", "err", err)
		return
	}
	conn.SetReadLimit(wsReadLimitBytes)
	client := &wsClient{conn: conn}

	s.mu.Lock()
	s.sockets[client] = struct{}{}
	connCount := len(s.sockets)
	s.mu.Unlock()
	s.log.Info("gateway connected on /socket", "active", connCount)
	s.notifyChanged()

	defer func() {
		s.mu.Lock()
		delete(s.sockets, client)
		remaining := len(s.sockets)
		s.mu.Unlock()
		_ = conn.Close()
		s.log.Info("gateway disconnected from /socket", "active", remaining)
		s.notifyChanged()
	}()

	hello := map[string]any{
		"type":            "hello",
		"num_connections": connCount,
		"debug_info": map[string]any{
			"host":                        "mock-slack",
			"approximate_connection_time": helloApproxConnSecs,
		},
		"connection_info": map[string]any{
			"app_id": appID,
		},
	}
	if err := client.sendJSON(hello); err != nil {
		s.log.Warn("hello send failed", "err", err)
		return
	}

	stopPing := make(chan struct{})
	defer close(stopPing)
	go func() {
		ticker := time.NewTicker(wsPingInterval)
		defer ticker.Stop()
		for {
			select {
			case <-stopPing:
				return
			case <-ticker.C:
				if err := client.sendPing(); err != nil {
					return
				}
			}
		}
	}()

	for {
		_, data, err := conn.ReadMessage()
		if err != nil {
			return
		}
		s.log.Debug("gateway ws recv", "frame", truncate(string(data), logTruncateLimit))
	}
}

func slackUserJSON(u User) map[string]any {
	return map[string]any{
		"id":        u.ID,
		"team_id":   defaultWorkspaceID,
		"name":      u.Name,
		"real_name": u.DisplayName,
		"is_bot":    u.IsBot,
		"profile": map[string]any{
			"display_name": u.DisplayName,
			"real_name":    u.DisplayName,
			"email":        u.Email,
		},
	}
}

func slackChannelJSON(ch Channel, viewerID string) map[string]any {
	obj := map[string]any{
		"id":          ch.ID,
		"name":        ch.Name,
		"is_im":       ch.Type == channelTypeIM,
		"is_channel":  ch.Type == channelTypePublic,
		"is_member":   true,
		"num_members": len(ch.Members),
		"topic": map[string]any{
			"value": ch.Topic,
		},
	}
	if ch.Type == channelTypeIM {
		peer := ch.Owner
		for _, m := range ch.Members {
			if m != viewerID {
				peer = m
				break
			}
		}
		if peer != "" {
			obj["user"] = peer
		}
	}
	return obj
}

func slackMessageJSON(m Message, replies []Message) map[string]any {
	obj := map[string]any{
		"type": "message",
		"ts":   m.TS,
		"user": m.User,
		"text": m.Text,
	}
	if m.BotID != "" {
		obj["bot_id"] = m.BotID
	}
	if m.ThreadTS != "" {
		obj["thread_ts"] = m.ThreadTS
	}
	if m.Broadcast {
		obj["subtype"] = subtypeThreadBroadcast
	}
	if m.EphemeralTo != "" {
		obj["ephemeral_to"] = m.EphemeralTo
	}
	if len(m.Blocks) > 0 {
		obj["blocks"] = m.Blocks
	}
	if len(m.Attachments) > 0 {
		obj["attachments"] = m.Attachments
	}
	if len(m.Reactions) > 0 {
		obj["reactions"] = m.Reactions
	}
	if m.Edited != nil {
		obj["edited"] = m.Edited
	}
	if len(replies) > 0 {
		var replyUsers []string
		for _, r := range replies {
			if !slices.Contains(replyUsers, r.User) {
				replyUsers = append(replyUsers, r.User)
			}
		}
		obj["thread_ts"] = m.TS
		obj["reply_count"] = len(replies)
		obj["reply_users_count"] = len(replyUsers)
		obj["reply_users"] = replyUsers
		obj["latest_reply"] = replies[len(replies)-1].TS
	}
	return obj
}

func compareMessagesByDate(a, b Message) int {
	if c := compareTS(a.TS, b.TS); c != 0 {
		return c
	}
	return a.CreatedAt.Compare(b.CreatedAt)
}

func compareTS(a, b string) int {
	fa, errA := strconv.ParseFloat(a, 64)
	fb, errB := strconv.ParseFloat(b, 64)
	if errA == nil && errB == nil {
		return cmp.Compare(fa, fb)
	}
	return cmp.Compare(a, b)
}

func parsePositiveLimit(raw string, def int) int {
	if raw == "" {
		return def
	}
	n, err := strconv.Atoi(raw)
	if err != nil || n <= 0 {
		return def
	}
	return n
}

// buildSlackID formats an alphanumeric Slack-valid ID (e.g. C01OPS000) with no
// underscores so gateway channel-ID validation accepts it.
func buildSlackID(prefix, name string) string {
	var b strings.Builder
	b.WriteString(prefix)
	for _, r := range strings.ToUpper(name) {
		if (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') {
			b.WriteRune(r)
		}
	}
	id := b.String()
	if len(id) < minGeneratedIDLen {
		id += strings.Repeat("0", minGeneratedIDLen-len(id))
	}
	return id
}

// slackWireEscapePreservingMentions escapes &, <, > like Slack's Events API,
// while leaving <@UBOT001> bot mentions intact.
func slackWireEscapePreservingMentions(text string) string {
	mention := "<@" + botUserID + ">"
	escaped := strings.ReplaceAll(text, mention, mentionPlaceholder)
	escaped = slackWireEscaper.Replace(escaped)
	return strings.ReplaceAll(escaped, mentionPlaceholder, mention)
}

func truncate(s string, maxLen int) string {
	if len(s) <= maxLen {
		return s
	}
	return s[:maxLen] + "..."
}
