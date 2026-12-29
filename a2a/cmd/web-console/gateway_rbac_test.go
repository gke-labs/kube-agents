package main

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestRequireAdminOnGateway(t *testing.T) {
	newTestServer := func(admins map[string]bool, withIdentity bool) *server {
		s := newServer(config{
			GatewayHosts:         map[string]bool{"console.example.com": true},
			GatewayAdminSubjects: admins,
		})
		if withIdentity {
			s.identity = &tokenVerifier{}
		}
		return s
	}

	okHandler := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	})

	t.Run("loopback bypasses gateway admin check", func(t *testing.T) {
		s := newTestServer(nil, false)
		req := httptest.NewRequest(http.MethodPost, "http://localhost:8080/api/repositories", strings.NewReader("{}"))
		req.Host = "localhost:8080"
		rec := httptest.NewRecorder()
		s.requireAdminOnGateway(okHandler).ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("loopback status = %d, want 200", rec.Code)
		}
	})

	t.Run("gateway refuses when no adminSubjects configured", func(t *testing.T) {
		s := newTestServer(nil, true)
		req := httptest.NewRequest(http.MethodPost, "https://console.example.com/api/repositories", strings.NewReader("{}"))
		req.Host = "console.example.com"
		req = req.WithContext(withRequestSubject(req.Context(), "alice@example.com"))
		rec := httptest.NewRecorder()
		s.requireAdminOnGateway(okHandler).ServeHTTP(rec, req)
		if rec.Code != http.StatusForbidden {
			t.Fatalf("status = %d, want 403", rec.Code)
		}
	})

	t.Run("gateway refuses non-admin subject", func(t *testing.T) {
		s := newTestServer(map[string]bool{"admin@example.com": true}, true)
		req := httptest.NewRequest(http.MethodPost, "https://console.example.com/api/models", strings.NewReader("{}"))
		req.Host = "console.example.com"
		req = req.WithContext(withRequestSubject(req.Context(), "viewer@example.com"))
		rec := httptest.NewRecorder()
		s.requireAdminOnGateway(okHandler).ServeHTTP(rec, req)
		if rec.Code != http.StatusForbidden {
			t.Fatalf("status = %d, want 403", rec.Code)
		}
	})

	t.Run("gateway refuses when identity verifier is unset", func(t *testing.T) {
		s := newTestServer(map[string]bool{"admin@example.com": true}, false)
		req := httptest.NewRequest(http.MethodPost, "https://console.example.com/api/patches", strings.NewReader("{}"))
		req.Host = "console.example.com"
		req = req.WithContext(withRequestSubject(req.Context(), "admin@example.com"))
		rec := httptest.NewRecorder()
		s.requireAdminOnGateway(okHandler).ServeHTTP(rec, req)
		if rec.Code != http.StatusForbidden {
			t.Fatalf("status = %d, want 403", rec.Code)
		}
	})

	t.Run("gateway allows configured admin subject", func(t *testing.T) {
		s := newTestServer(map[string]bool{"admin@example.com": true}, true)
		req := httptest.NewRequest(http.MethodPost, "https://console.example.com/api/repositories", strings.NewReader("{}"))
		req.Host = "console.example.com"
		req = req.WithContext(withRequestSubject(req.Context(), "admin@example.com"))
		rec := httptest.NewRecorder()
		s.requireAdminOnGateway(okHandler).ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200", rec.Code)
		}
	})
}

func TestParseIdentityTokenRejectsNegativeMaxLifetime(t *testing.T) {
	raw := `{"header":"Authorization","issuer":"https://login.example.com","audiences":["console"],"jwksUri":"https://login.example.com/jwks.json","maxLifetimeSeconds":-5}`
	if _, err := parseIdentityToken(raw); err == nil {
		t.Fatal("expected error for negative maxLifetimeSeconds, got nil")
	}
}

func TestGatewayTurnsDoesNotFallThroughToHermes(t *testing.T) {
	s := newServer(config{})
	s.door = &consoleDoor{}

	t.Run("handleChat blocks agent session fallthrough", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodPost, "http://localhost:8080/api/chat", strings.NewReader(`{"session_id":"k8s-evt-abc","message":"hi"}`))
		req.Header.Set("Content-Type", contentTypeJSON)
		rec := httptest.NewRecorder()
		s.handleChat(rec, req)
		if rec.Code != http.StatusForbidden {
			t.Fatalf("handleChat status = %d, want 403 (body=%s)", rec.Code, rec.Body.String())
		}
	})

	t.Run("handleChatStream blocks agent session fallthrough", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodPost, "http://localhost:8080/api/chat/stream", strings.NewReader(`{"session_id":"cron-abc","message":"hi"}`))
		req.Header.Set("Content-Type", contentTypeJSON)
		rec := httptest.NewRecorder()
		s.handleChatStream(rec, req)
		if rec.Code != http.StatusForbidden {
			t.Fatalf("handleChatStream status = %d, want 403 (body=%s)", rec.Code, rec.Body.String())
		}
	})

	t.Run("handleTranscript blocks non-console session fallthrough", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/sessions/k8s-evt-abc/transcript", nil)
		req.SetPathValue("id", "k8s-evt-abc")
		rec := httptest.NewRecorder()
		s.handleTranscript(rec, req)
		if rec.Code != http.StatusForbidden {
			t.Fatalf("handleTranscript status = %d, want 403 (body=%s)", rec.Code, rec.Body.String())
		}
	})
}

func TestParseGatewayAdminSubjectsKeepsEachSubjectWhole(t *testing.T) {
	const dn = "CN=alice,OU=platform,O=example"
	admins, err := parseGatewayAdminSubjects(`["` + dn + `","bob@example.com"]`)
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	if !admins[dn] || !admins["bob@example.com"] || len(admins) != 2 {
		t.Fatalf("admins = %v, want the two subjects as written", admins)
	}
	for _, fragment := range []string{"CN=alice", "OU=platform", "O=example"} {
		if admins[fragment] {
			t.Fatalf("fragment %q of a comma-holding subject was admitted", fragment)
		}
	}
}

func TestParseGatewayAdminSubjectsRefusesWhatItCannotRead(t *testing.T) {
	if admins, err := parseGatewayAdminSubjects(""); err != nil || admins != nil {
		t.Fatalf("unset: admins = %v, err = %v; want none and no error", admins, err)
	}
	for _, raw := range []string{"alice,bob", `["alice",""]`, `{"alice":true}`} {
		if _, err := parseGatewayAdminSubjects(raw); err == nil {
			t.Fatalf("parse(%q) succeeded; want a refusal", raw)
		}
	}
}
