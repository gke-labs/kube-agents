// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestParseFlagsDefaults(t *testing.T) {
	cfg, err := parseFlags([]string{"--base-url", "https://127.0.0.1:8443/clusters/kwok", "--path", "/api/v1/pods?limit=500", "--path", "/api/v1/nodes?limit=500"}, io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	if want := []string{"/api/v1/pods?limit=500", "/api/v1/nodes?limit=500"}; !reflect.DeepEqual(cfg.paths, want) {
		t.Errorf("paths = %v, want %v", cfg.paths, want)
	}
	if cfg.workers != 16 || cfg.duration != 30*time.Second || cfg.maxRequests != 0 || cfg.maxRetries != 10 ||
		cfg.retryAfterCap != 5*time.Second || !cfg.acceptGzip || cfg.distinctQuery != "" || cfg.tokenFile != "" || cfg.caFile != "" {
		t.Errorf("defaults differ from the design: %+v", cfg)
	}
}

func TestParseFlagsRejects(t *testing.T) {
	base := []string{"--base-url", "https://127.0.0.1:8443/clusters/kwok", "--path", "/api/v1/pods"}
	with := func(extra ...string) []string { return append(extra, base...) }
	cases := []struct {
		name    string
		args    []string
		wantErr string
	}{
		{"no base URL", []string{"--path", "/api/v1/pods"}, "--base-url is required"},
		{"no path", []string{"--base-url", "https://127.0.0.1:8443"}, "at least one --path"},
		{"zero workers", with("--workers", "0"), "--workers"},
		{"zero duration", with("--duration", "0s"), "--duration"},
		{"negative retries", with("--max-retries", "-1"), "--max-retries"},
		{"negative request limit", with("--max-requests", "-1"), "--max-requests"},
		{"zero Retry-After cap", with("--retry-after-cap", "0s"), "--retry-after-cap"},
		{"base URL without a scheme", []string{"--base-url", "//127.0.0.1:8443", "--path", "/x"}, "http or https"},
		{"base URL with a query", []string{"--base-url", "https://127.0.0.1:8443/?a=b", "--path", "/x"}, "query"},
		{"base URL with a bare question mark", []string{"--base-url", "https://127.0.0.1:8443/clusters/kwok?", "--path", "/x"}, "must not carry a query or a fragment"},
		{"base URL with a fragment", []string{"--base-url", "https://127.0.0.1:8443/clusters/kwok#top", "--path", "/x"}, "must not carry a query or a fragment"},
		{"base URL with a bare hash", []string{"--base-url", "https://127.0.0.1:8443/clusters/kwok#", "--path", "/x"}, "must not carry a query or a fragment"},
		{"path with a fragment", []string{"--base-url", "https://127.0.0.1:8443", "--path", "/api/v1/pods?limit=500#frag"}, "must not carry a fragment"},
		{"path with a bare hash", []string{"--base-url", "https://127.0.0.1:8443", "--path", "/api/v1/pods#"}, "must not carry a fragment"},
		{"relative path", []string{"--base-url", "https://127.0.0.1:8443", "--path", "api/v1/pods"}, "must start with /"},
		{"distinct query with a fragment", with("--distinct-query", "worker=#"), "--distinct-query"},
		{"distinct query with a bare hash", with("--distinct-query", "#"), "--distinct-query"},
		{"stray argument", append(with(), "extra"), "unexpected argument"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			_, err := parseFlags(c.args, io.Discard)
			if err == nil || !strings.Contains(err.Error(), c.wantErr) {
				t.Fatalf("err = %v, want %q", err, c.wantErr)
			}
		})
	}
}

// A run in which every request was refused still prints its JSON, and exits
// non-zero because not one request completed.
func TestExecutePrintsTheResultOfARunThatCompletedNothing(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		refuse(w, "1", proxyRefusalBody)
	}))
	t.Cleanup(srv.Close)
	cfg := testConfig(srv.URL, &waitRecorder{})
	cfg.maxRequests = 2
	cfg.maxRetries = 1

	var stdout, stderr bytes.Buffer
	if code := execute(context.Background(), cfg, &stdout, &stderr); code != exitFailure {
		t.Errorf("exit code = %d, want %d", code, exitFailure)
	}
	if got := strings.Count(strings.TrimSpace(stdout.String()), "\n"); got != 0 {
		t.Errorf("stdout holds %d line breaks inside the object, want one line:\n%s", got, stdout.String())
	}
	var decoded map[string]any
	if err := json.Unmarshal(stdout.Bytes(), &decoded); err != nil {
		t.Fatalf("stdout is not one JSON object: %v\n%s", err, stdout.String())
	}
	for _, key := range []string{
		"workers", "duration_seconds", "wall_seconds", "attempts", "requests_completed", "by_status_class", "refusals",
		"upstream_429", "exhausted_after_retries", "errors", "error_samples", "cut_off", "bytes_read", "bytes_incomplete",
		"requests_per_second_2xx", "latency_2xx_ms", "latency_including_retries_ms",
	} {
		if _, ok := decoded[key]; !ok {
			t.Errorf("the result lacks %q", key)
		}
	}
	if len(decoded) != 17 {
		t.Errorf("the result holds %d keys, want the 17 the README lists", len(decoded))
	}
	if got := decoded["exhausted_after_retries"]; got != float64(2) {
		t.Errorf("exhausted_after_retries = %v, want 2", got)
	}
	if got, ok := decoded["error_samples"].([]any); !ok || len(got) != 0 {
		t.Errorf("error_samples = %v, want an empty list, not null", decoded["error_samples"])
	}
	if !strings.Contains(stderr.String(), "no request completed with a 2xx") {
		t.Errorf("stderr = %q, want the reason for the exit code", stderr.String())
	}
}

func TestExecuteExitsZeroWhenARequestCompleted(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = io.WriteString(w, "{}")
	}))
	t.Cleanup(srv.Close)
	cfg := testConfig(srv.URL, &waitRecorder{})
	cfg.maxRequests = 1

	var stdout, stderr bytes.Buffer
	if code := execute(context.Background(), cfg, &stdout, &stderr); code != 0 {
		t.Errorf("exit code = %d, want 0; stderr: %s", code, stderr.String())
	}
}

// Requests that all completed, none with a 2xx, are a run that served no
// read: the JSON is printed and the exit code is not zero.
func TestExecuteExitsNonZeroWhenNothingCompletedWithA2xx(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusUnauthorized)
	}))
	t.Cleanup(srv.Close)
	cfg := testConfig(srv.URL, &waitRecorder{})
	cfg.maxRequests = 3

	var stdout, stderr bytes.Buffer
	if code := execute(context.Background(), cfg, &stdout, &stderr); code != exitFailure {
		t.Errorf("exit code = %d, want %d", code, exitFailure)
	}
	var decoded result
	if err := json.Unmarshal(stdout.Bytes(), &decoded); err != nil {
		t.Fatalf("stdout is not the result: %v", err)
	}
	if decoded.RequestsCompleted != 3 || decoded.ByStatusClass.Class4xx != 3 {
		t.Errorf("completed %d (%+v), want three 4xx", decoded.RequestsCompleted, decoded.ByStatusClass)
	}
}

// The token file is read before anything is dialled, so the URL here is
// never contacted.
func TestExecuteFailsWithoutAResultWhenTheRunCannotStart(t *testing.T) {
	cfg := testConfig("http://kwok-load.invalid", &waitRecorder{})
	cfg.tokenFile = filepath.Join(t.TempDir(), "absent")
	var stdout, stderr bytes.Buffer
	if code := execute(context.Background(), cfg, &stdout, &stderr); code != exitFailure {
		t.Errorf("exit code = %d, want %d", code, exitFailure)
	}
	if stdout.Len() != 0 || !strings.Contains(stderr.String(), "token file") {
		t.Errorf("stdout = %q, stderr = %q; want no result and the token file named", stdout.String(), stderr.String())
	}
}
