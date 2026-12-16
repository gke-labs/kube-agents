package gateway

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
)

func TestParseSlackAPIURL(t *testing.T) {
	for _, tc := range []struct {
		name    string
		raw     string
		want    string
		wantErr bool
	}{
		{name: "empty", raw: "", want: ""},
		{name: "blank", raw: "   ", want: ""},
		{name: "adds trailing slash", raw: "http://mock-slack:8080/api", want: "http://mock-slack:8080/api/"},
		{name: "keeps trailing slash", raw: "https://mock.example/api/", want: "https://mock.example/api/"},
		{name: "root path gets slash", raw: "http://127.0.0.1:8081", want: "http://127.0.0.1:8081/"},
		{name: "rejects bad scheme", raw: "ws://mock-slack:8080/api/", wantErr: true},
		{name: "rejects missing host", raw: "http:///api/", wantErr: true},
		{name: "rejects userinfo", raw: "http://user:pass@mock-slack:8080/api/", wantErr: true},
		{name: "rejects query", raw: "http://mock-slack:8080/api/?x=1", wantErr: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := parseSlackAPIURL(tc.raw)
			if tc.wantErr {
				if err == nil {
					t.Fatalf("parseSlackAPIURL(%q) = %q, want error", tc.raw, got)
				}
				return
			}
			if err != nil {
				t.Fatalf("parseSlackAPIURL(%q): unexpected error: %v", tc.raw, err)
			}
			if got != tc.want {
				t.Fatalf("parseSlackAPIURL(%q) = %q, want %q", tc.raw, got, tc.want)
			}
		})
	}
}

func TestNewSlackAdapterWithAPIURLRoutesWebAndSessionsAPI(t *testing.T) {
	var (
		mu    sync.Mutex
		paths []string
	)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		paths = append(paths, r.URL.Path)
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/auth.test":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"ok":      true,
				"user":    "kube-agents",
				"user_id": "UBOT001",
				"team_id": "TDOGFOOD",
			})
		case "/api/agents.sessions.setStatus":
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": true})
		default:
			t.Errorf("unexpected Slack API path: %s", r.URL.Path)
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	adapter, err := NewSlackAdapterWithAPIURL("xoxb-test", "xapp-test", srv.URL+"/api", log)
	if err != nil {
		t.Fatalf("NewSlackAdapterWithAPIURL: %v", err)
	}

	auth, err := adapter.api.AuthTestContext(context.Background())
	if err != nil {
		t.Fatalf("AuthTestContext: %v", err)
	}
	if auth.UserID != "UBOT001" || auth.TeamID != "TDOGFOOD" {
		t.Fatalf("unexpected auth response: %+v", auth)
	}

	if err := adapter.sessionsAPI.SetSessionStatus(context.Background(), "C01OPS001", "1700000000.000001", slackSessionProcessing); err != nil {
		t.Fatalf("sessionsAPI.SetSessionStatus: %v", err)
	}

	mu.Lock()
	defer mu.Unlock()
	if len(paths) != 2 || paths[0] != "/api/auth.test" || paths[1] != "/api/agents.sessions.setStatus" {
		t.Fatalf("unexpected API calls: %v", paths)
	}
}
