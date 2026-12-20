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

func TestIsHindsightNotFound(t *testing.T) {
	t.Parallel()

	notFound := &HindsightStatusError{
		Method:     http.MethodGet,
		Path:       hindsightConfigPath,
		StatusCode: http.StatusNotFound,
		Body:       "bank not found",
	}
	if got, want := notFound.Error(), "hindsight GET /config returned 404: bank not found"; got != want {
		t.Errorf("Error() = %q, want %q", got, want)
	}

	tests := []struct {
		name string
		err  error
		want bool
	}{
		{"direct 404", notFound, true},
		{"wrapped 404", fmt.Errorf("lookup failed: %w", notFound), true},
		{"500 status", &HindsightStatusError{Method: http.MethodGet, Path: hindsightConfigPath, StatusCode: http.StatusInternalServerError, Body: "boom"}, false},
		{"401 status", &HindsightStatusError{Method: http.MethodGet, Path: hindsightConfigPath, StatusCode: http.StatusUnauthorized, Body: "denied"}, false},
		{"403 status", &HindsightStatusError{Method: http.MethodGet, Path: hindsightConfigPath, StatusCode: http.StatusForbidden, Body: "forbidden"}, false},
		{"plain error", errors.New("404 not found"), false},
		{"nil error", nil, false},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := IsHindsightNotFound(tc.err); got != tc.want {
				t.Errorf("IsHindsightNotFound(%v) = %v, want %v", tc.err, got, tc.want)
			}
		})
	}
}

func TestEnsureBankConfigIdempotentSkip(t *testing.T) {
	t.Parallel()

	wantStrategies := map[string]any{
		"personal":   map[string]any{"retain_mission": "personal mission"},
		"shared":     map[string]any{"retain_mission": "shared mission"},
		"checkpoint": map[string]any{"retain_extraction_mode": "chunks", "labels": []any{"a", "b"}},
	}

	var mu sync.Mutex
	var methods []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		methods = append(methods, r.Method+" "+r.URL.Path)
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodGet && r.URL.Path == "/v1/default/banks/"+testUserBank+hindsightConfigPath {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"bank_id": testUserBank,
				"config": map[string]any{
					hindsightFieldRetainStrategies:      wantStrategies,
					hindsightFieldRetainDefaultStrategy: "personal",
				},
			})
			return
		}
		http.Error(w, "unexpected request: "+r.Method+" "+r.URL.Path, http.StatusInternalServerError)
	}))
	t.Cleanup(srv.Close)

	client := NewHindsightClient(srv.URL, DefaultBankID)
	if err := client.EnsureBankConfig(context.Background(), testUserBank, "mission", wantStrategies, "personal"); err != nil {
		t.Fatalf("EnsureBankConfig = %v, want nil", err)
	}

	mu.Lock()
	gotMethods := append([]string(nil), methods...)
	mu.Unlock()
	wantMethods := []string{http.MethodGet + " /v1/default/banks/" + testUserBank + hindsightConfigPath}
	if !reflect.DeepEqual(gotMethods, wantMethods) {
		t.Fatalf("requests = %v, want only %v (0 PUT/PATCH)", gotMethods, wantMethods)
	}
}

func TestEnsureBankConfigReturnsNon404ErrorsWithoutProvisioning(t *testing.T) {
	t.Parallel()

	strategies := map[string]any{
		"personal": map[string]any{"retain_mission": "m"},
	}

	cases := []struct {
		name    string
		handler func(w http.ResponseWriter, r *http.Request)
		cancel  bool
	}{
		{
			name: "http 500",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				http.Error(w, "upstream failure", http.StatusInternalServerError)
			},
		},
		{
			name: "http 401",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				http.Error(w, "unauthorized", http.StatusUnauthorized)
			},
		},
		{
			name: "http 403",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				http.Error(w, "forbidden", http.StatusForbidden)
			},
		},
		{
			name: "malformed json",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte("{not-json"))
			},
		},
		{
			name: "context canceled",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
			},
			cancel: true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var mu sync.Mutex
			var mutations int
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodPut || r.Method == http.MethodPatch {
					mu.Lock()
					mutations++
					mu.Unlock()
				}
				tc.handler(w, r)
			}))
			t.Cleanup(srv.Close)

			ctx := context.Background()
			if tc.cancel {
				var cancel context.CancelFunc
				ctx, cancel = context.WithCancel(ctx)
				cancel()
			}

			client := NewHindsightClient(srv.URL, DefaultBankID)
			err := client.EnsureBankConfig(ctx, testUserBank, "mission", strategies, "personal")
			if err == nil {
				t.Fatal("EnsureBankConfig = nil, want non-nil error")
			}
			if IsHindsightNotFound(err) {
				t.Fatalf("IsHindsightNotFound(%v) = true, want false", err)
			}
			mu.Lock()
			gotMutations := mutations
			mu.Unlock()
			if gotMutations != 0 {
				t.Fatalf("issued %d PUT/PATCH calls after non-404 GET /config error, want 0", gotMutations)
			}
		})
	}
}

func TestEnsureBankConfigProvisionsOn404AndPatchesIncompleteConfig(t *testing.T) {
	t.Parallel()

	strategies := map[string]any{
		"personal":   map[string]any{"retain_mission": "p"},
		"checkpoint": map[string]any{"retain_extraction_mode": "chunks"},
	}

	t.Run("blank bank id refused without http calls", func(t *testing.T) {
		rec, client := startRecordingHindsight(t)
		if err := client.EnsureBankConfig(context.Background(), "   ", "mission", strategies, "personal"); err == nil {
			t.Fatal("blank bank ID allowed")
		}
		if rec.count() != 0 {
			t.Fatalf("made %d requests, want 0", rec.count())
		}
	})

	t.Run("provisions on 404", func(t *testing.T) {
		var mu sync.Mutex
		var methods []string
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			mu.Lock()
			methods = append(methods, r.Method+" "+r.URL.Path)
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			if r.Method == http.MethodGet {
				http.Error(w, "bank not found", http.StatusNotFound)
				return
			}
			_, _ = w.Write([]byte(`{}`))
		}))
		t.Cleanup(srv.Close)

		client := NewHindsightClient(srv.URL, DefaultBankID)
		if err := client.EnsureBankConfig(context.Background(), testUserBank, "mission", strategies, "personal"); err != nil {
			t.Fatalf("EnsureBankConfig = %v, want nil", err)
		}
		mu.Lock()
		got := append([]string(nil), methods...)
		mu.Unlock()
		base := "/v1/default/banks/" + testUserBank
		want := []string{
			http.MethodGet + " " + base + hindsightConfigPath,
			http.MethodPut + " " + base,
			http.MethodPatch + " " + base + hindsightConfigPath,
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("requests = %v, want %v", got, want)
		}
	})

	t.Run("patches mismatched default or missing strategy", func(t *testing.T) {
		var mu sync.Mutex
		var methods []string
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			mu.Lock()
			methods = append(methods, r.Method+" "+r.URL.Path)
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			if r.Method == http.MethodGet {
				_ = json.NewEncoder(w).Encode(map[string]any{
					"bank_id": testUserBank,
					"config": map[string]any{
						hindsightFieldRetainStrategies: map[string]any{
							"personal": map[string]any{"retain_mission": "p"},
						},
						hindsightFieldRetainDefaultStrategy: "personal",
					},
				})
				return
			}
			_, _ = w.Write([]byte(`{}`))
		}))
		t.Cleanup(srv.Close)

		client := NewHindsightClient(srv.URL, DefaultBankID)
		if err := client.EnsureBankConfig(context.Background(), testUserBank, "mission", strategies, "personal"); err != nil {
			t.Fatalf("EnsureBankConfig = %v, want nil", err)
		}
		mu.Lock()
		got := append([]string(nil), methods...)
		mu.Unlock()
		base := "/v1/default/banks/" + testUserBank
		want := []string{
			http.MethodGet + " " + base + hindsightConfigPath,
			http.MethodPut + " " + base,
			http.MethodPatch + " " + base + hindsightConfigPath,
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("requests = %v, want %v", got, want)
		}
	})
}

func TestHindsightStrategyMatchesHandlesSlicesAndNestedMaps(t *testing.T) {
	t.Parallel()

	want := map[string]any{
		"retain_extraction_mode": "chunks",
		"tags":                   []any{"a", "b"},
		"nested":                 map[string]any{"k": "v"},
	}
	gotMatch := map[string]any{
		"retain_extraction_mode": "chunks",
		"tags":                   []any{"a", "b"},
		"nested":                 map[string]any{"k": "v", "extra": true},
		"extra_top":              123,
	}
	gotSliceMismatch := map[string]any{
		"retain_extraction_mode": "chunks",
		"tags":                   []any{"a", "c"},
		"nested":                 map[string]any{"k": "v"},
	}
	if !hindsightStrategyMatches(gotMatch, want) {
		t.Error("expected superset map with matching slice to match")
	}
	if hindsightStrategyMatches(gotSliceMismatch, want) {
		t.Error("expected mismatched slice value not to match")
	}
	if hindsightStrategyMatches("not-a-map", want) {
		t.Error("expected non-map got value not to match map want")
	}
}
