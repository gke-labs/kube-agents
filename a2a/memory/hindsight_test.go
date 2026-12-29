package memory

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sync"
	"testing"
)

func startConfigTestServer(t *testing.T, onGet func(w http.ResponseWriter, r *http.Request)) (*HindsightClient, func() []string) {
	t.Helper()
	var mu sync.Mutex
	var calls []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		calls = append(calls, r.Method+" "+r.URL.Path)
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodGet {
			onGet(w, r)
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	t.Cleanup(srv.Close)
	return NewHindsightClient(srv.URL, DefaultBankID), func() []string {
		mu.Lock()
		defer mu.Unlock()
		return append([]string(nil), calls...)
	}
}

func TestIsHindsightNotFound(t *testing.T) {
	t.Parallel()
	notFound := &HindsightStatusError{Method: http.MethodGet, Path: hindsightConfigPath, StatusCode: http.StatusNotFound, Body: "bank not found"}
	if got, want := notFound.Error(), "hindsight GET /config returned 404: bank not found"; got != want {
		t.Errorf("Error() = %q, want %q", got, want)
	}
	for _, tc := range []struct {
		name string
		err  error
		want bool
	}{
		{"direct 404", notFound, true},
		{"wrapped 404", fmt.Errorf("lookup: %w", notFound), true},
		{"500", &HindsightStatusError{Method: http.MethodGet, Path: hindsightConfigPath, StatusCode: http.StatusInternalServerError, Body: "boom"}, false},
		{"401", &HindsightStatusError{Method: http.MethodGet, Path: hindsightConfigPath, StatusCode: http.StatusUnauthorized, Body: "denied"}, false},
		{"plain", errors.New("404 not found"), false},
		{"nil", nil, false},
	} {
		if got := IsHindsightNotFound(tc.err); got != tc.want {
			t.Errorf("%s: IsHindsightNotFound = %v, want %v", tc.name, got, tc.want)
		}
	}
}

func TestEnsureBankConfig(t *testing.T) {
	t.Parallel()
	base := "/v1/default/banks/" + testUserBank
	strategies := map[string]any{
		"personal":   map[string]any{"retain_mission": "p"},
		"checkpoint": map[string]any{"retain_extraction_mode": "chunks", "labels": []any{"a", "b"}},
	}
	provisionSeq := []string{
		http.MethodGet + " " + base + hindsightConfigPath,
		http.MethodPut + " " + base,
		http.MethodPatch + " " + base + hindsightConfigPath,
	}

	t.Run("blank bank id refused without http calls", func(t *testing.T) {
		rec, client := startRecordingHindsight(t)
		if err := client.EnsureBankConfig(context.Background(), "   ", "mission", strategies, "personal"); err == nil || rec.count() != 0 {
			t.Fatalf("blank bank ID: err=%v requests=%d", err, rec.count())
		}
	})

	t.Run("idempotent skip when config matches", func(t *testing.T) {
		client, calls := startConfigTestServer(t, func(w http.ResponseWriter, _ *http.Request) {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"bank_id": testUserBank,
				"config": map[string]any{
					hindsightFieldRetainStrategies:      strategies,
					hindsightFieldRetainDefaultStrategy: "personal",
				},
			})
		})
		if err := client.EnsureBankConfig(context.Background(), testUserBank, "mission", strategies, "personal"); err != nil {
			t.Fatalf("EnsureBankConfig = %v", err)
		}
		want := []string{http.MethodGet + " " + base + hindsightConfigPath}
		if got := calls(); !reflect.DeepEqual(got, want) {
			t.Fatalf("calls = %v, want %v", got, want)
		}
	})

	t.Run("provisions on 404", func(t *testing.T) {
		client, calls := startConfigTestServer(t, func(w http.ResponseWriter, _ *http.Request) {
			http.Error(w, "bank not found", http.StatusNotFound)
		})
		if err := client.EnsureBankConfig(context.Background(), testUserBank, "mission", strategies, "personal"); err != nil {
			t.Fatalf("EnsureBankConfig = %v", err)
		}
		if got := calls(); !reflect.DeepEqual(got, provisionSeq) {
			t.Fatalf("calls = %v, want %v", got, provisionSeq)
		}
	})

	t.Run("patches incomplete config", func(t *testing.T) {
		client, calls := startConfigTestServer(t, func(w http.ResponseWriter, _ *http.Request) {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"bank_id": testUserBank,
				"config": map[string]any{
					hindsightFieldRetainStrategies:      map[string]any{"personal": map[string]any{"retain_mission": "p"}},
					hindsightFieldRetainDefaultStrategy: "personal",
				},
			})
		})
		if err := client.EnsureBankConfig(context.Background(), testUserBank, "mission", strategies, "personal"); err != nil {
			t.Fatalf("EnsureBankConfig = %v", err)
		}
		if got := calls(); !reflect.DeepEqual(got, provisionSeq) {
			t.Fatalf("calls = %v, want %v", got, provisionSeq)
		}
	})

	t.Run("non-404 errors fail without provisioning", func(t *testing.T) {
		for _, tc := range []struct {
			name   string
			onGet  func(w http.ResponseWriter, _ *http.Request)
			cancel bool
		}{
			{"500", func(w http.ResponseWriter, _ *http.Request) { http.Error(w, "boom", http.StatusInternalServerError) }, false},
			{"401", func(w http.ResponseWriter, _ *http.Request) { http.Error(w, "unauth", http.StatusUnauthorized) }, false},
			{"403", func(w http.ResponseWriter, _ *http.Request) { http.Error(w, "forbid", http.StatusForbidden) }, false},
			{"bad json", func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte("{bad")) }, false},
			{"canceled", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) }, true},
		} {
			t.Run(tc.name, func(t *testing.T) {
				client, calls := startConfigTestServer(t, tc.onGet)
				ctx := context.Background()
				if tc.cancel {
					var cancel context.CancelFunc
					ctx, cancel = context.WithCancel(ctx)
					cancel()
				}
				err := client.EnsureBankConfig(ctx, testUserBank, "mission", strategies, "personal")
				if err == nil || IsHindsightNotFound(err) {
					t.Fatalf("EnsureBankConfig = %v, want non-404 error", err)
				}
				for _, c := range calls() {
					if c != http.MethodGet+" "+base+hindsightConfigPath {
						t.Fatalf("unexpected mutation call: %s", c)
					}
				}
			})
		}
	})
}

func TestHindsightStrategyMatches(t *testing.T) {
	t.Parallel()
	want := map[string]any{"mode": "chunks", "tags": []any{"a", "b"}, "nested": map[string]any{"k": "v"}}
	if !hindsightStrategyMatches(map[string]any{"mode": "chunks", "tags": []any{"a", "b"}, "nested": map[string]any{"k": "v", "extra": true}, "extra": 1}, want) {
		t.Error("expected superset map with matching slice to match")
	}
	if hindsightStrategyMatches(map[string]any{"mode": "chunks", "tags": []any{"a", "c"}, "nested": map[string]any{"k": "v"}}, want) {
		t.Error("expected mismatched slice not to match")
	}
	if hindsightStrategyMatches("not-a-map", want) {
		t.Error("expected non-map not to match")
	}
}
