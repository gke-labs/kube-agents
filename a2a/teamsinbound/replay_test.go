package teamsinbound

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// Recorded-session replay. The unit tests in socket_test.go run against a
// fake this repository also wrote, so they catch only what its authors
// thought of. A session recorded from Microsoft's own SDK against the real
// service, replayed here, checks the client against what the service
// actually sends.
//
// A recording is one JSON file. testdata/sessions holds recordings from the
// real service, and holds none yet. testdata/sessions-synthetic holds
// sessions written by hand, which exercise this harness and prove nothing
// about Microsoft's protocol.
//
//	{
//	  "source": "microsoft-sdk",        // or "synthetic"
//	  "description": "what was recorded, when, with which SDK version",
//	  "replaceBeforeSeconds": 60,       // how long before expiry to replace; default 60
//	  "brokerEvents": 1,                // activities the broker must have been handed by the end
//	  "connections": [                  // one entry per socket, in the order they were opened
//	    {
//	      "expiresIn": 600,             // the ticket's lifetime; default 600
//	      "expectReplaces": "",         // the connection id the ticket request must name
//	      "negotiate": { ... },         // the negotiate answer, verbatim; omitted for the fake's own
//	      "steps": [
//	        {"expect": {...}},          // the next record the receiver must send (pings aside)
//	        {"send": [{...}, {...}]},   // records the service sent in one frame
//	        {"sendText": "..."},        // a frame the service sent, verbatim, separators included
//	        {"awaitClose": true},       // the receiver closes the socket
//	        {"close": true}             // the service closes the socket
//	      ]
//	    }
//	  ]
//	}
//
// Before a recording is committed its ids and tokens are removed, and three
// placeholders are put where the test's own values go: "{{APP_ID}}" for the
// bot's app id (the envelope's botKey), "{{TENANT_ID}}" for the tenant id,
// and "{{FETCH_TASK_BODY}}", quotes included, for the dialog body. "send",
// "sendText" and "negotiate" are what the service sent, unedited apart from
// those. "expect" is what this receiver must send, which for a reply frame
// is this design's and not the SDK's own reply.
const (
	recordedSessionsDir  = "testdata/sessions"
	syntheticSessionsDir = "testdata/sessions-synthetic"
	sourceSynthetic      = "synthetic"
)

type recordedSession struct {
	Source               string               `json:"source"`
	Description          string               `json:"description"`
	ReplaceBeforeSeconds float64              `json:"replaceBeforeSeconds"`
	BrokerEvents         int                  `json:"brokerEvents"`
	Connections          []recordedConnection `json:"connections"`
}

type recordedConnection struct {
	ExpiresIn      float64         `json:"expiresIn"`
	ExpectReplaces *string         `json:"expectReplaces"`
	Negotiate      json.RawMessage `json:"negotiate"`
	Steps          []recordedStep  `json:"steps"`
}

type recordedStep struct {
	Expect     json.RawMessage   `json:"expect"`
	Send       []json.RawMessage `json:"send"`
	SendText   *string           `json:"sendText"`
	AwaitClose bool              `json:"awaitClose"`
	Close      bool              `json:"close"`
}

func loadSession(t *testing.T, path string) recordedSession {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	text := strings.NewReplacer(
		`"{{FETCH_TASK_BODY}}"`, fetchTaskBody,
		"{{APP_ID}}", testAppID,
		"{{TENANT_ID}}", testTenantID,
	).Replace(string(raw))
	var s recordedSession
	dec := json.NewDecoder(strings.NewReader(text))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&s); err != nil {
		t.Fatalf("%s: %v", path, err)
	}
	if len(s.Connections) == 0 {
		t.Fatalf("%s: a session needs at least one connection", path)
	}
	return s
}

// replaySession plays one recording at a receiver in socket mode and fails
// on the first step the receiver does not follow.
func replaySession(t *testing.T, path string) {
	s := loadSession(t, path)
	r := newSocketRig(t)
	if s.ReplaceBeforeSeconds > 0 {
		r.srv.socket.timing.replaceBefore = time.Duration(s.ReplaceBeforeSeconds * float64(time.Second))
	}
	r.srv.socket.timing.retireLinger = 10 * time.Millisecond
	r.br.expiresIn = func(n int) float64 {
		if n <= len(s.Connections) && s.Connections[n-1].ExpiresIn > 0 {
			return s.Connections[n-1].ExpiresIn
		}
		return 600
	}
	r.ms.negotiate = func(_ *http.Request, n int) (int, string) {
		if n > len(s.Connections) || len(s.Connections[n-1].Negotiate) == 0 {
			return 0, ""
		}
		var answer struct {
			ConnectionID    string `json:"connectionId"`
			ConnectionToken string `json:"connectionToken"`
		}
		_ = json.Unmarshal(s.Connections[n-1].Negotiate, &answer)
		token := answer.ConnectionToken
		if token == "" {
			token = answer.ConnectionID
		}
		r.ms.mu.Lock()
		r.ms.connTokens[token] = answer.ConnectionID
		r.ms.mu.Unlock()
		return http.StatusOK, string(s.Connections[n-1].Negotiate)
	}
	var (
		mu     sync.Mutex
		opened int
		played sync.WaitGroup
	)
	played.Add(len(s.Connections))
	r.ms.session = func(fs *fakeSocket) {
		mu.Lock()
		n := opened
		opened++
		mu.Unlock()
		if n >= len(s.Connections) {
			// Past the recording's end: a plain socket, so the receiver has
			// somewhere to reconnect to while the test finishes.
			if _, ok := fs.take(); ok {
				fs.send(map[string]any{})
				fs.ready()
			}
			return
		}
		defer played.Done()
		for i, step := range s.Connections[n].Steps {
			switch {
			case step.Expect != nil:
				got, ok := fs.take()
				if !ok || !jsonEqual(got, string(step.Expect)) {
					t.Errorf("connection %d step %d: the receiver sent %s, the session expects %s", n+1, i+1, got, step.Expect)
					return
				}
			case step.Send != nil:
				records := make([]any, len(step.Send))
				for j, rec := range step.Send {
					records[j] = rec
				}
				fs.send(records...)
			case step.SendText != nil:
				fs.sendText(*step.SendText)
			case step.AwaitClose:
				select {
				case <-fs.gone:
				case <-time.After(testWait):
					t.Errorf("connection %d step %d: the receiver did not close the socket", n+1, i+1)
					return
				}
			case step.Close:
				fs.drop()
			default:
				t.Errorf("connection %d step %d: an empty step", n+1, i+1)
				return
			}
		}
	}
	r.start()
	done := make(chan struct{})
	go func() { played.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(2 * testWait):
		t.Fatalf("the session was not played to its end; %d of %d sockets were opened\nlog:\n%s", opened, len(s.Connections), r.logs.String())
	}
	for n, conn := range s.Connections {
		if conn.ExpectReplaces == nil {
			continue
		}
		if ask := r.br.ask(n); ask.Replaces != *conn.ExpectReplaces {
			t.Errorf("connection %d: the ticket request named replaces %q, the session expects %q", n+1, ask.Replaces, *conn.ExpectReplaces)
		}
	}
	if got := r.br.eventCount(); got != s.BrokerEvents {
		t.Errorf("the broker was handed %d activities, the session expects %d", got, s.BrokerEvents)
	}
}

func sessionFiles(t *testing.T, dir string) []string {
	t.Helper()
	files, err := filepath.Glob(filepath.Join(dir, "*.json"))
	if err != nil {
		t.Fatal(err)
	}
	return files
}

// TestRecordedSessionsReplay replays every session recorded from Microsoft's
// service. None is committed yet: until one is, this test skips, and the
// client stands on the fake alone.
func TestRecordedSessionsReplay(t *testing.T) {
	files := sessionFiles(t, recordedSessionsDir)
	if len(files) == 0 {
		t.Skip("no session recorded from Microsoft's service is in " + recordedSessionsDir + " yet; the SignalR client is tested against this repository's own fake only")
	}
	for _, path := range files {
		t.Run(filepath.Base(path), func(t *testing.T) {
			if s := loadSession(t, path); s.Source == sourceSynthetic {
				t.Fatalf("%s is marked synthetic; hand-written sessions belong in %s", path, syntheticSessionsDir)
			}
			replaySession(t, path)
		})
	}
}

// TestTheReplayHarnessPlaysAHandWrittenSession runs the harness on sessions
// written by hand, so the harness itself is known to work when a real
// recording arrives.
func TestTheReplayHarnessPlaysAHandWrittenSession(t *testing.T) {
	files := sessionFiles(t, syntheticSessionsDir)
	if len(files) == 0 {
		t.Fatal("no hand-written session in " + syntheticSessionsDir)
	}
	for _, path := range files {
		t.Run(filepath.Base(path), func(t *testing.T) {
			if s := loadSession(t, path); s.Source != sourceSynthetic {
				t.Fatalf("%s must be marked synthetic", path)
			}
			replaySession(t, path)
		})
	}
}
