package hermesbridge

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"maps"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

type routeStore struct {
	mu      sync.Mutex
	srv     *httptest.Server
	status  int
	puts    []routePut
	origins []originPut
	// originStatus answers origin writes; zero is 200.
	originStatus int
}

// originPut is one origin record write the store took, kept apart from the
// route writes so a test of either counts its own.
type originPut struct {
	path, auth string
	body       sessionOrigin
}

type routePut struct {
	path, auth string
	body       conversationRoute
}

func newRouteStore(t *testing.T, status int) *routeStore {
	t.Helper()
	s := &routeStore{status: status}
	s.srv = httptest.NewServer(s.handler())
	t.Cleanup(s.srv.Close)
	return s
}

// handler answers as the session-kv store does for the writes and reads the
// bridge makes, counting route and origin writes.
func (s *routeStore) handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if answeredNoBoard(w, r) {
			return
		}
		if r.Method == http.MethodGet {
			// The pushed-report lookup (incident.go) reads the same store;
			// this one holds no report and counts route writes alone.
			w.WriteHeader(http.StatusNotFound)
			return
		}
		raw, _ := io.ReadAll(r.Body)
		if strings.HasSuffix(r.URL.Path, "/origin") {
			var origin sessionOrigin
			_ = json.Unmarshal(raw, &origin)
			s.mu.Lock()
			s.origins = append(s.origins, originPut{path: r.Method + " " + r.URL.Path, auth: r.Header.Get("Authorization"), body: origin})
			status := s.originStatus
			s.mu.Unlock()
			if status == 0 {
				status = http.StatusOK
			}
			w.WriteHeader(status)
			return
		}
		var body conversationRoute
		_ = json.Unmarshal(raw, &body)
		s.mu.Lock()
		s.puts = append(s.puts, routePut{path: r.Method + " " + r.URL.Path, auth: r.Header.Get("Authorization"), body: body})
		status := s.status
		s.mu.Unlock()
		w.WriteHeader(status)
		_, _ = io.WriteString(w, `{"detail":"refused"}`)
	})
}

func (s *routeStore) setStatus(status int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.status = status
}

func (s *routeStore) seen() []routePut {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]routePut(nil), s.puts...)
}

func (s *routeStore) seenOrigins() []originPut {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]originPut(nil), s.origins...)
}

// submitFrom is submitIn with the gateway's audience: the conversation the
// task came from, as the gateway's authority block names it.
func submitFrom(t *testing.T, c *lib.Client, taskID, contextID, conversation, prompt string) *lib.Envelope {
	t.Helper()
	return submitFromVia(t, c, taskID, contextID, conversation, prompt, nil)
}

// submitFromVia is submitFrom with a via on the authority, as the gateway
// writes on a child it minted on a delegation (nil for none).
func submitFromVia(t *testing.T, c *lib.Client, taskID, contextID, conversation, prompt string, via map[string]any) *lib.Envelope {
	t.Helper()
	var auth map[string]any
	if err := json.Unmarshal(authorityFor(t, mintFor(t, c, taskID, "platform")), &auth); err != nil {
		t.Fatal(err)
	}
	auth["audience"] = map[string]any{"conversation": conversation, "kind": "dm"}
	if via != nil {
		auth["via"] = via
	}
	raw, err := json.Marshal(auth)
	if err != nil {
		t.Fatal(err)
	}
	env, err := lib.NewMessageEnvelope(gatewayParty, taskID, contextID, "corr-"+taskID,
		messagePayload(t, taskID, contextID, prompt), lib.WithTo(lib.Party{Session: "platform"}), lib.WithAuthority(raw))
	if err != nil {
		t.Fatalf("submission envelope: %v", err)
	}
	if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", taskID), env); err != nil {
		t.Fatalf("submission publish: %v", err)
	}
	return env
}

// Before the turn, the bridge records the conversation its session answers:
// the platform, the gateway's conversation key, the context id and the ask's kind, under the
// Hermes session id, so a card the turn files can report back there.
func TestAPI_TheTurnRecordsItsConversationRoute(t *testing.T) {
	_, url := startServer(t)
	store := newRouteStore(t, http.StatusOK)
	stub := newAPIStub(t, func(w http.ResponseWriter, _ *http.Request, c apiCall) {
		if len(store.seen()) == 0 {
			t.Error("the turn reached the API server before the route was recorded")
		}
		writeCompletion(w, c.sessionID, "filed a card")
	})
	startAPIBridge(t, url, stub, func(c *Config) { c.RouteURL, c.RouteKey = store.srv.URL, "kv-key" })
	c := gatewayClient(t, url)

	submitFrom(t, c, "task-r", "ctx-route", "slack:dm/D123", "how many nodes")
	task := waitTerminal(t, c, "task-r")
	if task.State != lib.StateCompleted {
		t.Fatalf("state = %s, want completed", task.State)
	}
	if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; got != "filed a card" {
		t.Fatalf("answer = %q, want it untouched when the route was recorded", got)
	}
	puts := store.seen()
	want := routePut{path: "PUT /v1/sessions/a2a-ctx-route/route", auth: "Bearer kv-key",
		body: conversationRoute{Platform: "slack", Conversation: "slack:dm/D123", ContextID: "ctx-route", Ask: askQuestion, ChatType: "dm"}}
	if len(puts) != 1 || puts[0] != want {
		t.Fatalf("route PUTs = %+v, want %+v", puts, want)
	}
}

// The gateway's requester principal (hmac:<32-hex>) and audience kind ("dm" or
// "group") ride the route PUT so the memory provider can isolate personal
// memory per user and disable personal memory in group conversations.
func TestAPI_TheTurnRecordsRequesterPrincipalAndAudienceKind(t *testing.T) {
	_, url := startServer(t)
	store := newRouteStore(t, http.StatusOK)
	stub := newAPIStub(t, func(w http.ResponseWriter, _ *http.Request, c apiCall) {
		writeCompletion(w, c.sessionID, "done")
	})
	startAPIBridge(t, url, stub, func(c *Config) { c.RouteURL, c.RouteKey = store.srv.URL, "kv-key" })
	c := gatewayClient(t, url)

	var auth map[string]any
	if err := json.Unmarshal(authorityFor(t, mintFor(t, c, "task-id-dm", "platform")), &auth); err != nil {
		t.Fatal(err)
	}
	auth["audience"] = map[string]any{"conversation": "gchat:spaces/DM1", "kind": "dm"}
	auth["requester"] = map[string]any{"principal": "hmac:0123456789abcdef0123456789abcdef"}
	raw, err := json.Marshal(auth)
	if err != nil {
		t.Fatal(err)
	}
	env, err := lib.NewMessageEnvelope(gatewayParty, "task-id-dm", "ctx-id-dm", "corr-task-id-dm",
		messagePayload(t, "task-id-dm", "ctx-id-dm", "remember my cluster"), lib.WithTo(lib.Party{Session: "platform"}), lib.WithAuthority(raw))
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", "task-id-dm"), env); err != nil {
		t.Fatal(err)
	}
	task := waitTerminal(t, c, "task-id-dm")
	if task.State != lib.StateCompleted {
		t.Fatalf("state = %s, want completed", task.State)
	}
	puts := store.seen()
	want := routePut{
		path: "PUT /v1/sessions/a2a-ctx-id-dm/route",
		auth: "Bearer kv-key",
		body: conversationRoute{
			Platform:     "google_chat",
			Conversation: "gchat:spaces/DM1",
			ContextID:    "ctx-id-dm",
			Ask:          askQuestion,
			UserID:       "hmac:0123456789abcdef0123456789abcdef",
			ChatType:     "dm",
		},
	}
	if len(puts) != 1 || puts[0] != want {
		t.Fatalf("route PUTs = %+v, want %+v", puts, want)
	}
}

// A Google-authenticated A2A door conversation (backend: "a2a-google",
// verifiedBy: "a2a-google-token") that carries a verified requester principal
// records an identity-only route (Platform: "") for memory isolation without
// marking a chat notify route as recorded or adding a route-lost note if the
// PUT fails.
func TestAPI_GoogleA2AConversationWithRequesterRecordsIdentityOnly(t *testing.T) {
	_, url := startServer(t)
	store := newRouteStore(t, http.StatusOK)
	stub := newAPIStub(t, nil)
	startAPIBridge(t, url, stub, func(c *Config) { c.RouteURL, c.RouteKey = store.srv.URL, "kv-key" })
	c := gatewayClient(t, url)

	var auth map[string]any
	if err := json.Unmarshal(authorityFor(t, mintFor(t, c, "task-a2a-google-id", "platform")), &auth); err != nil {
		t.Fatal(err)
	}
	auth["audience"] = map[string]any{"conversation": "a2a:ctx-google-id", "kind": "dm"}
	auth["requester"] = map[string]any{
		"principal":  "hmac:fedcba9876543210fedcba9876543210",
		"backend":    "a2a-google",
		"verifiedBy": "a2a-google-token",
	}
	raw, err := json.Marshal(auth)
	if err != nil {
		t.Fatal(err)
	}
	env, err := lib.NewMessageEnvelope(gatewayParty, "task-a2a-google-id", "ctx-google-id", "corr-google-id",
		messagePayload(t, "task-a2a-google-id", "ctx-google-id", "hello"), lib.WithTo(lib.Party{Session: "platform"}), lib.WithAuthority(raw))
	if err != nil {
		t.Fatal(err)
	}
	if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", "task-a2a-google-id"), env); err != nil {
		t.Fatal(err)
	}
	task := waitTerminal(t, c, "task-a2a-google-id")
	if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; strings.Contains(got, routeLostNote) {
		t.Fatalf("answer = %q carries the route-lost note for a Google A2A door", got)
	}
	puts := store.seen()
	want := routePut{
		path: "PUT /v1/sessions/a2a-ctx-google-id/route",
		auth: "Bearer kv-key",
		body: conversationRoute{
			Conversation: "a2a:ctx-google-id",
			ContextID:    "ctx-google-id",
			UserID:       "hmac:fedcba9876543210fedcba9876543210",
			ChatType:     "dm",
		},
	}
	if len(puts) != 1 || puts[0] != want {
		t.Fatalf("route PUTs = %+v, want %+v", puts, want)
	}
}

// Shared-credential doors (console with nats-grant, inject with inject-bearer,
// and static-token A2A with a2a-bearer) do not record a user identity route,
// so the memory provider treats the a2a-* session as an interactive
// unattributable DM rather than pooling or allowing self-asserted access to
// personal memory.
func TestAPI_SharedCredentialDoorsDoNotRecordUserRoute(t *testing.T) {
	cases := []struct {
		name         string
		taskID       string
		ctxID        string
		conversation string
		backend      string
		verifiedBy   string
	}{
		{
			name:         "console",
			taskID:       "task-console",
			ctxID:        "ctx-console",
			conversation: "console:tok-1",
			backend:      "console",
			verifiedBy:   "nats-grant",
		},
		{
			name:         "inject",
			taskID:       "task-inject",
			ctxID:        "ctx-inject",
			conversation: "inject:eval/run-id",
			backend:      "inject",
			verifiedBy:   "inject-bearer",
		},
		{
			name:         "a2a-bearer",
			taskID:       "task-a2a-bearer",
			ctxID:        "ctx-a2a-bearer",
			conversation: "a2a:ctx-a2a-bearer",
			backend:      "a2a",
			verifiedBy:   "a2a-bearer",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			_, url := startServer(t)
			store := newRouteStore(t, http.StatusOK)
			stub := newAPIStub(t, nil)
			startAPIBridge(t, url, stub, func(c *Config) { c.RouteURL, c.RouteKey = store.srv.URL, "kv-key" })
			c := gatewayClient(t, url)

			var auth map[string]any
			if err := json.Unmarshal(authorityFor(t, mintFor(t, c, tc.taskID, "platform")), &auth); err != nil {
				t.Fatal(err)
			}
			auth["audience"] = map[string]any{"conversation": tc.conversation, "kind": "dm"}
			auth["requester"] = map[string]any{
				"principal":  "hmac:fedcba9876543210fedcba9876543210",
				"backend":    tc.backend,
				"verifiedBy": tc.verifiedBy,
			}
			raw, err := json.Marshal(auth)
			if err != nil {
				t.Fatal(err)
			}
			env, err := lib.NewMessageEnvelope(gatewayParty, tc.taskID, tc.ctxID, "corr-"+tc.taskID,
				messagePayload(t, tc.taskID, tc.ctxID, "hello"), lib.WithTo(lib.Party{Session: "platform"}), lib.WithAuthority(raw))
			if err != nil {
				t.Fatal(err)
			}
			if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", tc.taskID), env); err != nil {
				t.Fatal(err)
			}
			task := waitTerminal(t, c, tc.taskID)
			if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; strings.Contains(got, routeLostNote) {
				t.Fatalf("answer = %q carries the route-lost note for %s door", got, tc.name)
			}
			puts := store.seen()
			if tc.backend == "console" {
				// The console door posts back, so it records a route, but
				// never the shared credential's principal.
				if len(puts) != 1 || puts[0].body.Platform != "console" || puts[0].body.UserID != "" {
					t.Fatalf("route PUTs = %+v, want one console route with no user_id", puts)
				}
				return
			}
			if len(puts) != 0 {
				t.Fatalf("route PUTs = %+v, want none", puts)
			}
		})
	}
}

// cardFilingStub is an API server that, on each turn whose number is in
// files (1-based), marks a card filed as a kanban_create delivery does
// (activity.go) before it answers. A turn waits on hold when hold names it.
func cardFilingStub(t *testing.T, b **Bridge, hold map[int]<-chan struct{}, files ...int) *apiStub {
	t.Helper()
	var turns atomic.Int32
	return newAPIStub(t, func(w http.ResponseWriter, _ *http.Request, c apiCall) {
		turn := int(turns.Add(1))
		if ch := hold[turn]; ch != nil {
			<-ch
		}
		if slices.Contains(files, turn) {
			taskID, _, _ := strings.Cut(c.idempotency, "/")
			(*b).mu.Lock()
			run := (*b).tasks[taskID]
			(*b).mu.Unlock()
			run.act.Load().cardsFiled.Store(true)
		}
		writeCompletion(w, c.sessionID, "answer to "+c.prompt)
	})
}

// startLostRouteBridge is an API bridge whose route store refuses every PUT
// and whose activity door hears the hook (apiTraced), so a card the stub
// marks filed is one the bridge knows of.
func startLostRouteBridge(t *testing.T, url string, b **Bridge, hold map[int]<-chan struct{}, files ...int) *apiStub {
	t.Helper()
	return startCardRouteBridge(t, url, b, http.StatusInternalServerError, hold, files...)
}

// startCardRouteBridge is startLostRouteBridge with a route store that
// answers every PUT with storeStatus.
func startCardRouteBridge(t *testing.T, url string, b **Bridge, storeStatus int, hold map[int]<-chan struct{}, files ...int) *apiStub {
	t.Helper()
	store := newRouteStore(t, storeStatus)
	stub := cardFilingStub(t, b, hold, files...)
	*b = startAPIBridge(t, url, stub, func(c *Config) {
		c.RouteURL, c.RouteKey = store.srv.URL, "kv-key"
		c.ActivityListen = "127.0.0.1:0"
		c.ActivitySecret = "pod-wide-activity-key"
	})
	return stub
}

// A route the store refuses is said in the answer of a task that filed a
// card: a turn that ends "completed" and then nothing, while the card's
// answer goes nowhere, is the failure this exists to end.
func TestAPI_ARouteThatCannotBeRecordedIsSaidInTheAnswer(t *testing.T) {
	_, url := startServer(t)
	var b *Bridge
	startLostRouteBridge(t, url, &b, nil, 1)
	c := gatewayClient(t, url)

	submitFrom(t, c, "task-lost", "ctx-lost", "gchat:spaces/A/threads/B", "how many pods")
	task := waitTerminal(t, c, "task-lost")
	if task.State != lib.StateCompleted {
		t.Fatalf("state = %s, want completed: the turn runs without its route", task.State)
	}
	if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; !strings.HasSuffix(got, routeLostNote) {
		t.Fatalf("answer = %q, want it to end with the route-lost note", got)
	}
}

// A lost route costs a task that filed no card nothing, so its answer (a
// greeting) carries no note about work it never started (#7441).
func TestAPI_ALostRouteIsNotSaidWhenNoCardWasFiled(t *testing.T) {
	_, url := startServer(t)
	var b *Bridge
	startLostRouteBridge(t, url, &b, nil)
	c := gatewayClient(t, url)

	submitFrom(t, c, "task-hello", "ctx-hello", "gchat:spaces/A/threads/C", "hello")
	task := waitTerminal(t, c, "task-hello")
	if task.State != lib.StateCompleted {
		t.Fatalf("state = %s, want completed", task.State)
	}
	if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; got != "answer to hello" {
		t.Fatalf("answer = %q, want %q with no route-lost note: no card was filed", got, "answer to hello")
	}
}

// A chat task whose card was filed on an earlier turn still has that card
// running when a follow-up turn that files none ends it, so the final answer
// carries the note.
func TestAPI_ALostRouteIsSaidWhenAnEarlierTurnFiledTheCard(t *testing.T) {
	_, url := startServer(t)
	var b *Bridge
	release := make(chan struct{})
	stub := startLostRouteBridge(t, url, &b, map[int]<-chan struct{}{1: release}, 1)
	c := gatewayClient(t, url)

	origin := submitFrom(t, c, "task-earlier", "ctx-earlier", "gchat:spaces/A/threads/D", "check the fleet")
	waitFor(t, 10*time.Second, "turn 1 in flight", func() bool { return len(stub.seen()) == 1 })
	sendSteer(t, c, origin, "thanks")
	waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 1 })
	close(release)
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCompleted || len(stub.seen()) != 2 {
		t.Fatalf("state %s, %d requests; want completed after two turns", task.State, len(stub.seen()))
	}
	if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; got != "answer to thanks"+routeLostNote {
		t.Fatalf("answer = %q, want the follow-up's answer and the route-lost note", got)
	}
}

// A bridge whose activity door cannot hear the hook never learns that a card
// was filed, so it keeps the note on every answer of a task whose route was
// lost rather than drop it where a card's result is lost.
func TestAPI_AnUntracedBridgeKeepsTheRouteLostNote(t *testing.T) {
	_, url := startServer(t)
	store := newRouteStore(t, http.StatusInternalServerError)
	stub := newAPIStub(t, nil)
	startAPIBridge(t, url, stub, func(c *Config) { c.RouteURL, c.RouteKey = store.srv.URL, "kv-key" })
	c := gatewayClient(t, url)

	submitFrom(t, c, "task-untraced", "ctx-untraced", "gchat:spaces/A/threads/E", "hello")
	task := waitTerminal(t, c, "task-untraced")
	if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; !strings.HasSuffix(got, routeLostNote) {
		t.Fatalf("answer = %q, want the route-lost note: an untraced bridge cannot tell whether a card was filed", got)
	}
}

// A console turn waits on its cards: the note follows its answer only when
// the wait left a card running (here, a board the wait could not read), not
// when the turn filed none or its card settled and was answered in turn.
func TestAPI_AConsoleTurnSaysALostRouteOnlyForACardLeftRunning(t *testing.T) {
	for _, tc := range []struct {
		name     string
		files    []int
		board    func(poll int) ([]kanbanCardRow, error)
		wantNote bool
	}{
		{"no card", nil, func(int) ([]kanbanCardRow, error) { return nil, errKanbanNoBoard }, false},
		{"card settled in turn", []int{1}, func(int) ([]kanbanCardRow, error) {
			return []kanbanCardRow{{ID: "t_settled", Title: "count pods", Status: "done", Result: "3 pods"}}, nil
		}, false},
		{"card left running", []int{1}, func(int) ([]kanbanCardRow, error) { return nil, errKanbanNoBoard }, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fastCardPolls(t)
			readCardsWith(t, tc.board)
			_, url := startServer(t)
			var b *Bridge
			startLostRouteBridge(t, url, &b, nil, tc.files...)
			c := gatewayClient(t, url)

			submitFrom(t, c, "task-console-lost", "ctx-console-lost", "console:tab-lost", "how many pods")
			task := waitTerminal(t, c, "task-console-lost")
			if task.State != lib.StateCompleted {
				t.Fatalf("state = %s, want completed", task.State)
			}
			got := task.Artifact(lib.ArtifactResult).Parts[0].Text
			if strings.Contains(got, routeLostNote) != tc.wantNote {
				t.Fatalf("answer = %q, want route-lost note %v", got, tc.wantNote)
			}
		})
	}
}

// A console card carried from turn 1 is still running when the follow-up
// turn's wait ends without settling it (here, the board is gone), so the
// final answer carries the note though that turn filed no card itself.
func TestAPI_AConsoleTurnSaysALostRouteForACardCarriedFromAnEarlierTurn(t *testing.T) {
	fastCardPolls(t)
	_, url := startServer(t)
	var b *Bridge
	release := make(chan struct{})
	stub := startLostRouteBridge(t, url, &b, map[int]<-chan struct{}{1: release}, 1)
	readCardsWith(t, func(int) ([]kanbanCardRow, error) {
		if len(stub.seen()) >= 2 {
			return nil, errKanbanNoBoard
		}
		return []kanbanCardRow{{ID: "t_carried", Title: "count pods", Status: "running"}}, nil
	})
	c := gatewayClient(t, url)

	origin := submitFrom(t, c, "task-console-carried", "ctx-console-carried", "console:tab-carried", "check the fleet")
	waitFor(t, 10*time.Second, "turn 1 in flight", func() bool { return len(stub.seen()) == 1 })
	sendSteer(t, c, origin, "thanks")
	waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 1 })
	close(release)
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCompleted || len(stub.seen()) != 2 {
		t.Fatalf("state %s, %d requests; want completed after two turns", task.State, len(stub.seen()))
	}
	if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; !strings.HasSuffix(got, routeLostNote) {
		t.Fatalf("answer = %q, want the route-lost note: turn 1's card is still running", got)
	}
}

// A console card carried from turn 1 across a turn whose board read fails is
// still running when turn 3 ends the task: that failed read settled nothing,
// so the final answer carries the note (#8782).
func TestAPI_AConsoleTurnSaysALostRouteForACardCarriedAcrossAFailedRead(t *testing.T) {
	fastCardPolls(t)
	_, url := startServer(t)
	var b *Bridge
	release := make(chan struct{})
	stub := startLostRouteBridge(t, url, &b, map[int]<-chan struct{}{1: release}, 1)
	readCardsWith(t, func(int) ([]kanbanCardRow, error) {
		switch len(stub.seen()) {
		case 1:
			return []kanbanCardRow{{ID: "t_carried", Title: "count pods", Status: "running"}}, nil
		case 2:
			return nil, errors.New("board unreadable")
		default:
			return nil, errKanbanNoBoard
		}
	})
	c := gatewayClient(t, url)

	origin := submitFrom(t, c, "task-console-failed-read", "ctx-console-failed-read", "console:tab-failed-read", "check the fleet")
	waitFor(t, 10*time.Second, "turn 1 in flight", func() bool { return len(stub.seen()) == 1 })
	sendSteer(t, c, origin, "any news?")
	sendSteer(t, c, origin, "thanks")
	waitFor(t, 10*time.Second, "both queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 2 })
	close(release)
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCompleted || len(stub.seen()) != 3 {
		t.Fatalf("state %s, %d requests; want completed after three turns", task.State, len(stub.seen()))
	}
	if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; !strings.HasSuffix(got, routeLostNote) {
		t.Fatalf("answer = %q, want the route-lost note: turn 1's card is still running", got)
	}
}

// A console card carried from turn 1 that the final turn's wait sees settle
// and answers in turn is no longer running, so the answer carries no note.
func TestAPI_AConsoleTurnDropsTheNoteForACarriedCardItsWaitSettles(t *testing.T) {
	fastCardPolls(t)
	_, url := startServer(t)
	var b *Bridge
	release := make(chan struct{})
	stub := startLostRouteBridge(t, url, &b, map[int]<-chan struct{}{1: release}, 1)
	readCardsWith(t, func(int) ([]kanbanCardRow, error) {
		if len(stub.seen()) >= 2 {
			return []kanbanCardRow{{ID: "t_carried", Title: "count pods", Status: "done", Result: "3 pods"}}, nil
		}
		return []kanbanCardRow{{ID: "t_carried", Title: "count pods", Status: "running"}}, nil
	})
	c := gatewayClient(t, url)

	origin := submitFrom(t, c, "task-console-settled", "ctx-console-settled", "console:tab-settled", "check the fleet")
	waitFor(t, 10*time.Second, "turn 1 in flight", func() bool { return len(stub.seen()) == 1 })
	sendSteer(t, c, origin, "thanks")
	waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 1 })
	close(release)
	task := waitTerminal(t, c, origin.TaskID)
	if task.State != lib.StateCompleted || len(stub.seen()) != 2 {
		t.Fatalf("state %s, %d requests; want completed after two turns", task.State, len(stub.seen()))
	}
	if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; strings.Contains(got, routeLostNote) {
		t.Fatalf("answer = %q, want no route-lost note: the carried card settled in this turn", got)
	}
}

// On a recorded route, a console task whose final wait gives up on the board
// while turn 1's card is carried still hands off: that card is running and
// will report into the conversation, though the turn's start cleared
// cardsFiled (#8913). A carried card the final wait settles hands off nothing.
func TestAPI_AConsoleTaskHandsOffACardCarriedPastItsLastWait(t *testing.T) {
	running := []kanbanCardRow{{ID: "t_carried", Title: "count pods", Status: "running"}}
	for _, tc := range []struct {
		name  string
		final func() ([]kanbanCardRow, error)
		want  bool
	}{
		{"board gone", func() ([]kanbanCardRow, error) { return nil, errKanbanNoBoard }, true},
		{"board unreadable", func() ([]kanbanCardRow, error) { return nil, errors.New("board unreadable") }, true},
		{"carried card settled", func() ([]kanbanCardRow, error) {
			return []kanbanCardRow{{ID: "t_carried", Title: "count pods", Status: "done", Result: "3 pods"}}, nil
		}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fastCardPolls(t)
			_, url := startServer(t)
			var b *Bridge
			release := make(chan struct{})
			stub := startCardRouteBridge(t, url, &b, http.StatusOK, map[int]<-chan struct{}{1: release}, 1)
			readCardsWith(t, func(int) ([]kanbanCardRow, error) {
				if len(stub.seen()) >= 2 {
					return tc.final()
				}
				return running, nil
			})
			c := gatewayClient(t, url)

			origin := submitFrom(t, c, "task-console-handoff", "ctx-console-handoff", "console:tab-handoff", "check the fleet")
			waitFor(t, 10*time.Second, "turn 1 in flight", func() bool { return len(stub.seen()) == 1 })
			sendSteer(t, c, origin, "thanks")
			waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 1 })
			close(release)
			task := waitTerminal(t, c, origin.TaskID)
			if task.State != lib.StateCompleted || len(stub.seen()) != 2 {
				t.Fatalf("state %s, %d requests; want completed after two turns", task.State, len(stub.seen()))
			}
			art := task.Artifact(lib.ArtifactHandoff)
			got := art != nil && len(art.Parts) == 1 && art.Parts[0].Text == lib.HandoffCards
			if got != tc.want {
				t.Fatalf("handoff artifact = %+v, want present=%v", art, tc.want)
			}
		})
	}
}

// A delegated child on a Slack route waits on its cards in turn (#8909), so
// its turns clear cardsFiled as a console turn's do. When its final wait
// gives up on the board while turn 1's card is carried, the terminal keeps
// the ask marked, as the hand-off says a card is still running: the card's
// post settles it. A carried card the final wait settles marks nothing.
func TestAPI_ADelegatedSlackChildMarksACardCarriedPastItsLastWait(t *testing.T) {
	t.Setenv(slackUXEnv, "1")
	running := []kanbanCardRow{{ID: "t_carried", Title: "count pods", Status: "running"}}
	via := map[string]any{"taskId": "task-parent", "session": "session-abc", "waitCards": true}
	const prompt = "check the fleet"
	for _, tc := range []struct {
		name  string
		final func() ([]kanbanCardRow, error)
		want  bool
	}{
		{"board gone", func() ([]kanbanCardRow, error) { return nil, errKanbanNoBoard }, true},
		{"board unreadable", func() ([]kanbanCardRow, error) { return nil, errors.New("board unreadable") }, true},
		{"carried card settled", func() ([]kanbanCardRow, error) {
			return []kanbanCardRow{{ID: "t_carried", Title: "count pods", Status: "done", Result: "3 pods"}}, nil
		}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fastCardPolls(t)
			_, url := startServer(t)
			var b *Bridge
			release := make(chan struct{})
			stub := startCardRouteBridge(t, url, &b, http.StatusOK, map[int]<-chan struct{}{1: release}, 1)
			readCardsWith(t, func(int) ([]kanbanCardRow, error) {
				if len(stub.seen()) >= 2 {
					return tc.final()
				}
				return running, nil
			})
			c := gatewayClient(t, url)

			origin := submitFromVia(t, c, "task-child-mark", "ctx-child-mark", "slack:C1/1.2", prompt, via)
			waitFor(t, 10*time.Second, "turn 1 in flight", func() bool { return len(stub.seen()) == 1 })
			sendSteer(t, c, origin, "thanks")
			waitFor(t, 10*time.Second, "queued", func() bool { return len(steerNotices(t, url, origin.TaskID)) == 1 })
			close(release)
			task := waitTerminal(t, c, origin.TaskID)
			if task.State != lib.StateCompleted || len(stub.seen()) != 2 {
				t.Fatalf("state %s, %d requests; want completed after two turns", task.State, len(stub.seen()))
			}
			art := task.Artifact(lib.ArtifactHandoff)
			if handedOff := art != nil && len(art.Parts) == 1 && art.Parts[0].Text == lib.HandoffCards; handedOff != tc.want {
				t.Fatalf("handoff artifact = %+v, want present=%v", art, tc.want)
			}
			terminal := chatData(t, terminalParts(t, url, origin.TaskID))
			want := map[string]any{"ask": askKind(prompt)}
			switch {
			case !tc.want && terminal != nil:
				t.Errorf("terminal chat = %v, want none: the carried card settled", terminal)
			case tc.want:
				if mark, _ := terminal["mark"].(map[string]any); len(terminal) != 2 || !maps.Equal(mark, want) {
					t.Errorf("terminal chat = %v, want only mark %v: the carried card is still running", terminal, want)
				}
			}
		})
	}
}

// The card wait reports settled only when a board read found no card left
// running; a wait that gave up on the board, or on a filed card it never
// saw, leaves the session's cards as they were.
func TestCardWaitSaysSettledOnlyWhenABoardReadFindsNoneRunning(t *testing.T) {
	for _, tc := range []struct {
		name        string
		filed       bool
		board       func(poll int) ([]kanbanCardRow, error)
		wantSettled bool
	}{
		{"no board", true, func(int) ([]kanbanCardRow, error) { return nil, errKanbanNoBoard }, false},
		{"board unreadable", true, func(int) ([]kanbanCardRow, error) { return nil, errors.New("board unreadable") }, false},
		{"filed card never on the board", true, func(int) ([]kanbanCardRow, error) { return nil, nil }, false},
		{"no card filed or running", false, func(int) ([]kanbanCardRow, error) { return nil, nil }, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fastCardPolls(t)
			readCardsWith(t, tc.board)
			w := runCardWait(t, cardsBridge("http://unused.invalid"), context.Background(), tc.filed)
			if !w.ok || w.settled != tc.wantSettled {
				t.Fatalf("wait = (ok %v, settled %v), want ok and settled %v", w.ok, w.settled, tc.wantSettled)
			}
		})
	}
}

// The route-lost note is user text: it names none of the bridge's internals
// (.agents/rules/chat_ux.md, "No plumbing in user text") and says what to do.
func TestRouteLostNoteIsPlainUserText(t *testing.T) {
	note := strings.ToLower(routeLostNote)
	for _, word := range []string{"card", "route", "record", "task", "session", "kanban", "board"} {
		if strings.Contains(note, word) {
			t.Errorf("routeLostNote = %q, carries the internal name %q", routeLostNote, word)
		}
	}
	if !strings.Contains(note, "ask me about it") {
		t.Errorf("routeLostNote = %q, want it to say what would work instead", routeLostNote)
	}
}

// A later task of the same session whose PUT fails, when an earlier task
// recorded the same route, loses nothing: the store still holds that route,
// so the answer carries no route-lost note.
func TestAPI_AFailedPUTOfAnAlreadyRecordedRouteIsNotALoss(t *testing.T) {
	_, url := startServer(t)
	store := newRouteStore(t, http.StatusOK)
	stub := newAPIStub(t, nil)
	startAPIBridge(t, url, stub, func(c *Config) { c.RouteURL, c.RouteKey = store.srv.URL, "kv-key" })
	c := gatewayClient(t, url)

	submitFrom(t, c, "task-first", "ctx-same", "slack:dm/D123", "how many nodes")
	if task := waitTerminal(t, c, "task-first"); task.State != lib.StateCompleted {
		t.Fatalf("first task state = %s, want completed", task.State)
	}
	store.setStatus(http.StatusInternalServerError)
	submitFrom(t, c, "task-second", "ctx-same", "slack:dm/D123", "and pods")
	task := waitTerminal(t, c, "task-second")
	if task.State != lib.StateCompleted {
		t.Fatalf("second task state = %s, want completed", task.State)
	}
	if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; strings.Contains(got, routeLostNote) {
		t.Fatalf("answer = %q, want no route-lost note: the earlier record of the same route stands", got)
	}
	if puts := store.seen(); len(puts) != 2 {
		t.Fatalf("route PUTs = %d, want 2: the second task still tries", len(puts))
	}
}

func discardLogger() *slog.Logger { return slog.New(slog.NewTextHandler(io.Discard, nil)) }

// routeEnvelope is a submission whose gateway authority names conversation.
func routeEnvelope(t *testing.T, contextID, conversation string) *lib.Envelope {
	t.Helper()
	raw, err := json.Marshal(map[string]any{"audience": map[string]any{"conversation": conversation}})
	if err != nil {
		t.Fatal(err)
	}
	return &lib.Envelope{ContextID: contextID, Authority: raw}
}

// A remembered record older than routeMemoryTTL is not trusted: session-kv
// may have pruned it, so a failed PUT then is reported as a lost route.
func TestRecordRoute_AStaleMemoryIsNotTrusted(t *testing.T) {
	store := newRouteStore(t, http.StatusOK)
	b := &Bridge{cfg: Config{RouteURL: store.srv.URL, RouteKey: "kv-key", Logger: discardLogger()}, routeClient: http.DefaultClient}
	env := routeEnvelope(t, "ctx-old", "slack:dm/D9")
	now := time.Unix(1_000_000, 0)
	routeNow = func() time.Time { return now }
	t.Cleanup(func() { routeNow = time.Now })

	if err := b.recordRoute(testCtx(t), "a2a-ctx-old", env); err != nil {
		t.Fatalf("first record: %v", err)
	}
	store.setStatus(http.StatusInternalServerError)
	now = now.Add(routeMemoryTTL - time.Minute)
	if err := b.recordRoute(testCtx(t), "a2a-ctx-old", env); err != nil {
		t.Fatalf("a failed PUT inside the TTL = %v, want nil: the earlier record stands", err)
	}
	now = now.Add(2 * time.Minute)
	if err := b.recordRoute(testCtx(t), "a2a-ctx-old", env); err == nil {
		t.Fatal("a failed PUT past the TTL = nil, want the error: the store may have pruned the record")
	}
}

// A conversation the notify route does not serve (the inject door, the A2A
// door) records nothing and says nothing.
func TestAPI_NoRouteIsRecordedForAConversationWithoutOne(t *testing.T) {
	_, url := startServer(t)
	store := newRouteStore(t, http.StatusOK)
	stub := newAPIStub(t, nil)
	startAPIBridge(t, url, stub, func(c *Config) { c.RouteURL, c.RouteKey = store.srv.URL, "kv-key" })
	c := gatewayClient(t, url)

	submitFrom(t, c, "task-inject", "ctx-inject", "inject:eval/run-1", "hello")
	task := waitTerminal(t, c, "task-inject")
	if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; strings.Contains(got, routeLostNote) {
		t.Fatalf("answer = %q carries the route-lost note for a door with no route", got)
	}
	if puts := store.seen(); len(puts) != 0 {
		t.Fatalf("route PUTs = %+v, want none", puts)
	}
}

// A console conversation's route carries the turn's task, which a card the
// turn files snapshots so its report names the turn; a chat conversation's
// does not, so its route stays the same from turn to turn and repeat PUTs
// are skipped.
func TestRouteFor_OnlyAConsoleRouteCarriesItsTask(t *testing.T) {
	for _, tc := range []struct {
		conversation, platform, task string
	}{
		{"console:tab-1", lib.NotifyPlatformConsole, "task-7"},
		{"gchat:spaces/A/threads/B", lib.NotifyPlatformGchat, ""},
	} {
		env := &lib.Envelope{TaskID: "task-7", ContextID: "ctx-1",
			Authority: json.RawMessage(`{"audience":{"conversation":"` + tc.conversation + `"}}`)}
		got, err := routeFor(env)
		if err != nil {
			t.Fatalf("%s: %v", tc.conversation, err)
		}
		want := conversationRoute{Platform: tc.platform, Conversation: tc.conversation, ContextID: "ctx-1", TaskID: tc.task}
		if got != want {
			t.Errorf("%s: route = %+v, want %+v", tc.conversation, got, want)
		}
	}
}

// A console route's task is what its card's report names: when the PUT for
// a later turn fails, the earlier turn's record would make that turn's card
// report under the wrong task, so the route is lost (the answer says so)
// rather than standing. The same turn again still stands.
func TestRecordRoute_AConsoleRouteForAnotherTurnIsNotTheSame(t *testing.T) {
	store := newRouteStore(t, http.StatusOK)
	b := &Bridge{cfg: Config{RouteURL: store.srv.URL, RouteKey: "kv-key", Logger: discardLogger()}, routeClient: http.DefaultClient}
	turn1 := routeEnvelope(t, "ctx-c", "console:tab-1")
	turn1.TaskID = "task-1"
	if err := b.recordRoute(testCtx(t), "a2a-ctx-c", turn1); err != nil {
		t.Fatalf("first record: %v", err)
	}
	store.setStatus(http.StatusInternalServerError)
	if err := b.recordRoute(testCtx(t), "a2a-ctx-c", turn1); err != nil {
		t.Fatalf("a failed PUT for the same turn = %v, want nil: the earlier record stands", err)
	}
	turn2 := routeEnvelope(t, "ctx-c", "console:tab-1")
	turn2.TaskID = "task-2"
	if err := b.recordRoute(testCtx(t), "a2a-ctx-c", turn2); err == nil {
		t.Fatal("a failed PUT for another turn = nil, want the error: its card would report under task-1")
	}
}

// Before the first turn, the bridge records the session's origin from the
// door the task came through: a chat door is "chat" with its chat metrics
// label as its platform, the console is "console", and the A2A and inject doors are "api".
func TestRecordOriginBeforeTheFirstTurnPerBackend(t *testing.T) {
	cases := []struct {
		name, backend, conversation, origin, platform string
		// originStatus is the store's answer to the origin write; zero is 200.
		originStatus int
	}{
		{"gchat", "gchat", "gchat:spaces/S1", "chat", "googlechat", 0},
		{"slack", "slack", "slack:dm/D1", "chat", "slack", 0},
		{"discord", "discord", "discord:C1", "chat", "discord", 0},
		{"teams", "teams", "teams:19:abc@thread.tacv2;messageid=1", "chat", "teams", 0},
		{"console", "console", "console:tok-1", "console", "", 0},
		{"a2a", "a2a", "a2a:ctx", "api", "", 0},
		{"a2a-google", "a2a-google", "a2a-google:ctx", "api", "", 0},
		{"inject", "inject", "inject:eval/run", "api", "", 0},
		// A store that fails the write: the turn still runs, and the failure is a Warn.
		{"store-500", "slack", "slack:dm/D2", "chat", "slack", http.StatusInternalServerError},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			_, url := startServer(t)
			store := newRouteStore(t, http.StatusOK)
			store.originStatus = tc.originStatus
			logs := &lockedBuffer{}
			stub := newAPIStub(t, func(w http.ResponseWriter, _ *http.Request, c apiCall) {
				if len(store.seenOrigins()) == 0 {
					t.Error("the turn reached the API server before the origin was recorded")
				}
				writeCompletion(w, c.sessionID, "done")
			})
			startAPIBridge(t, url, stub, func(c *Config) {
				c.RouteURL, c.RouteKey = store.srv.URL, "kv-key"
				c.Logger = slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelWarn}))
			})
			c := gatewayClient(t, url)

			taskID, ctxID := "task-origin", "ctx-origin"
			var auth map[string]any
			if err := json.Unmarshal(authorityFor(t, mintFor(t, c, taskID, "platform")), &auth); err != nil {
				t.Fatal(err)
			}
			auth["audience"] = map[string]any{"conversation": tc.conversation, "kind": "dm"}
			auth["requester"] = map[string]any{"principal": "hmac:0123456789abcdef0123456789abcdef", "backend": tc.backend}
			raw, err := json.Marshal(auth)
			if err != nil {
				t.Fatal(err)
			}
			env, err := lib.NewMessageEnvelope(gatewayParty, taskID, ctxID, "corr-"+taskID,
				messagePayload(t, taskID, ctxID, "hello"), lib.WithTo(lib.Party{Session: "platform"}), lib.WithAuthority(raw))
			if err != nil {
				t.Fatal(err)
			}
			if err := c.Publish(testCtx(t), lib.TaskInSubject("platform", taskID), env); err != nil {
				t.Fatal(err)
			}
			if task := waitTerminal(t, c, taskID); task.State != lib.StateCompleted {
				t.Fatalf("state = %s, want completed", task.State)
			}
			want := originPut{path: "PUT /v1/sessions/a2a-ctx-origin/origin", auth: "Bearer kv-key",
				body: sessionOrigin{Origin: tc.origin, Platform: tc.platform}}
			if got := store.seenOrigins(); len(got) != 1 || got[0] != want {
				t.Fatalf("origin PUTs = %+v, want %+v", got, want)
			}
			warned := strings.Contains(logs.String(), "level=WARN msg=\"session origin not recorded\"")
			if wantWarn := tc.originStatus != 0; warned != wantWarn {
				t.Fatalf("origin Warn logged = %v, want %v; logs:\n%s", warned, wantWarn, logs.String())
			}
		})
	}
}

// A 409 is the store's existing record (a resumed session), not a failure.
func TestPutOrigin_A409IsTheExistingRecord(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusConflict)
	}))
	t.Cleanup(srv.Close)
	b := &Bridge{cfg: Config{RouteURL: srv.URL, RouteKey: "kv-key", Logger: discardLogger()}, routeClient: http.DefaultClient}
	if err := b.putOrigin(testCtx(t), "a2a-ctx", "chat", "slack"); !errors.Is(err, errOriginExists) {
		t.Fatalf("putOrigin on 409 = %v, want errOriginExists", err)
	}
}

// Only a console, MCP or A2A door turn waits on its cards in turn. Every other origin
// ends at its acknowledgement, whether or not its route was recorded: the
// in-turn wait on those lanes dropped the agent's own report of a card's
// result from the answer (#5170).
func TestOnlyAConsoleOrA2ADoorTurnWaitsForItsCardsInTurn(t *testing.T) {
	for _, tc := range []struct {
		conversation string
		want         bool
	}{
		{"console:tab-1", true},
		{"a2a:caller-1:ctx-9", true},
		{"a2a::google:caller-2:ctx-9", true},
		{"inject:eval-1", false},
		{"gchat:spaces/A/threads/B", false},
		{"slack:C0HOME/1712.0001", false},
		{"", false},
	} {
		env := routeEnvelope(t, "ctx-w", tc.conversation)
		if got := waitsForCardsInTurn(env); got != tc.want {
			t.Errorf("waitsForCardsInTurn(%q) = %v, want %v", tc.conversation, got, tc.want)
		}
	}
	if waitsForCardsInTurn(nil) {
		t.Error("waitsForCardsInTurn(nil) = true, want false")
	}
}

// A session's single child, which the gateway marks waitCards, waits for its
// cards in turn on every route (#8909): its answer is the delegating
// session's wake. A batch's child carries no waitCards and does not, nor
// does a via missing either name, which the gateway never writes.
func TestADelegatedChildWaitsForItsCardsInTurn(t *testing.T) {
	for _, tc := range []struct {
		name         string
		conversation string
		via          map[string]any
		want         bool
	}{
		{"a session's child on slack", "slack:C0HOME/1712.0001", map[string]any{"taskId": "task-p", "session": "session-abc", "waitCards": true}, true},
		{"a session's child on inject", "inject:eval-1", map[string]any{"taskId": "task-p", "session": "session-abc", "waitCards": true}, true},
		{"a batch's child, or an older gateway's: no waitCards", "slack:C0HOME/1712.0001", map[string]any{"taskId": "task-p", "session": "session-abc"}, false},
		{"a via with no task", "slack:C0HOME/1712.0001", map[string]any{"session": "session-abc", "waitCards": true}, false},
		{"a via with no session", "slack:C0HOME/1712.0001", map[string]any{"taskId": "task-p", "waitCards": true}, false},
		{"a via of blanks", "slack:C0HOME/1712.0001", map[string]any{"taskId": " ", "session": " ", "waitCards": true}, false},
		{"no via, a chat turn", "slack:C0HOME/1712.0001", nil, false},
	} {
		block := map[string]any{"audience": map[string]any{"conversation": tc.conversation}}
		if tc.via != nil {
			block["via"] = tc.via
		}
		raw, err := json.Marshal(block)
		if err != nil {
			t.Fatal(err)
		}
		env := &lib.Envelope{ContextID: "ctx-d", Authority: raw}
		if got := waitsForCardsInTurn(env); got != tc.want {
			t.Errorf("%s: waitsForCardsInTurn = %v, want %v", tc.name, got, tc.want)
		}
	}
	// An authority that doesn't parse names no via.
	if isDelegatedChild(&lib.Envelope{Authority: json.RawMessage(`{"via":`)}) {
		t.Error("a malformed authority read as a delegated child")
	}
}

// The eval run tag rides only an inject-door conversation, whose key the eval
// harness mints as <run>/<case>/<rep>; every other conversation, and a key
// that is not that shape, sends no header.
func TestAPIEvalRunTag_OnlyAnInjectConversationCarriesOne(t *testing.T) {
	for _, tc := range []struct {
		authority string
		want      string
	}{
		{`{"audience":{"conversation":"inject:devops-bench-0123456789ab/some-case/2"}}`, "devops-bench-0123456789ab/some-case/2"},
		{`{"audience":{"conversation":"slack:T1/C1/171.1"}}`, ""},
		{`{"audience":{"conversation":"console:devops-bench-0123456789ab/some-case/2"}}`, ""},
		{`{"audience":{"conversation":"inject:not a tag"}}`, ""},
		{`{"audience":{"conversation":"inject:a/b/c"}}`, ""},
		{`{"audience":{"conversation":"inject:a/b/1\r\nX-Other: 1"}}`, ""},
		{``, ""},
		{`not json`, ""},
	} {
		env := &lib.Envelope{Authority: json.RawMessage(tc.authority)}
		if got := apiEvalRunTag(env); got != tc.want {
			t.Errorf("apiEvalRunTag(%s) = %q, want %q", tc.authority, got, tc.want)
		}
	}
	if got := apiEvalRunTag(nil); got != "" {
		t.Errorf("apiEvalRunTag(nil) = %q, want none", got)
	}
}

// An inject door conversation's route is recorded only on a bridge armed for
// it (Config.InjectRoute, from A2A_NOTIFY_CONVERSATIONS naming the inject
// platform, which the operator renders only under its eval flag): with the
// inject platform, the turn's task, and no requester principal (the door's
// credential is shared). Unarmed, nothing is recorded, as before.
func TestAPI_AnInjectRouteIsRecordedOnlyWhenArmed(t *testing.T) {
	for _, armed := range []bool{false, true} {
		t.Run(fmt.Sprintf("armed=%v", armed), func(t *testing.T) {
			_, url := startServer(t)
			store := newRouteStore(t, http.StatusOK)
			stub := newAPIStub(t, nil)
			startAPIBridge(t, url, stub, func(c *Config) {
				c.RouteURL, c.RouteKey = store.srv.URL, "kv-key"
				c.InjectRoute = armed
			})
			c := gatewayClient(t, url)
			submitFrom(t, c, "task-inject", "ctx-inject", "inject:eval/run-1", "hello")
			task := waitTerminal(t, c, "task-inject")
			if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; strings.Contains(got, routeLostNote) {
				t.Fatalf("answer = %q carries the route-lost note", got)
			}
			var routes []conversationRoute
			for _, p := range store.seen() {
				if p.body.Platform != "" {
					routes = append(routes, p.body)
				}
			}
			if !armed {
				if len(routes) != 0 {
					t.Fatalf("unarmed bridge recorded %+v, want no inject route", routes)
				}
				return
			}
			want := conversationRoute{Platform: lib.NotifyPlatformInject, Conversation: "inject:eval/run-1",
				ContextID: "ctx-inject", TaskID: "task-inject", ChatType: "dm"}
			if len(routes) != 1 {
				t.Fatalf("routes = %+v, want one inject route", routes)
			}
			got := routes[0]
			got.Ask = ""
			if got != want {
				t.Fatalf("route = %+v, want %+v", got, want)
			}
		})
	}
}

func TestRouteForWith_InjectOnlyWhenAsked(t *testing.T) {
	env := &lib.Envelope{TaskID: "task-7", ContextID: "ctx-1",
		Authority: json.RawMessage(`{"audience":{"conversation":"inject:eval-1"},"requester":{"principal":"hmac:0123456789abcdef0123456789abcdef","backend":"inject"}}`)}
	if _, err := routeFor(env); !errors.Is(err, errNoChatConversation) {
		t.Fatalf("routeFor(inject) err = %v, want errNoChatConversation", err)
	}
	if _, err := routeForWith(env, false); !errors.Is(err, errNoChatConversation) {
		t.Fatalf("routeForWith(inject, false) err = %v, want errNoChatConversation", err)
	}
	got, err := routeForWith(env, true)
	want := conversationRoute{Platform: lib.NotifyPlatformInject, Conversation: "inject:eval-1", ContextID: "ctx-1", TaskID: "task-7"}
	if err != nil || got != want {
		t.Fatalf("routeForWith(inject, true) = %+v, %v; want %+v", got, err, want)
	}
	// Armed, the other doors are what they were.
	for _, conv := range []string{"a2a:ctx-1", "inject:"} {
		e := &lib.Envelope{TaskID: "t", ContextID: "c", Authority: json.RawMessage(`{"audience":{"conversation":"` + conv + `"}}`)}
		if _, err := routeForWith(e, true); !errors.Is(err, errNoChatConversation) {
			t.Errorf("routeForWith(%q, true) err = %v, want errNoChatConversation", conv, err)
		}
	}
}

func TestInjectRouteFromEnv(t *testing.T) {
	for value, want := range map[string]bool{
		"": false, "google_chat,slack": false, "injected": false, "console": false,
		"inject": true, "google_chat, inject": true,
	} {
		t.Setenv(NotifyConversationsEnv, value)
		if got := InjectRouteFromEnv(); got != want {
			t.Errorf("%s=%q: InjectRouteFromEnv() = %v, want %v", NotifyConversationsEnv, value, got, want)
		}
	}
}
