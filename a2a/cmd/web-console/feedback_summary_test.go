/*
Copyright 2026 Google LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib/feedbacksummary"
)

const feedbackSummaryURL = "http://localhost:8080/api/feedback-summary"

// sharedSummaryFixture is lib/feedbacksummary's PlatformAgent fixture, the
// one the gateway's tests render, after edit has changed what a test needs.
func sharedSummaryFixture(t *testing.T, edit func(cr map[string]any)) string {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "lib", "feedbacksummary", "testdata", "platformagent.json"))
	if err != nil {
		t.Fatal(err)
	}
	if edit == nil {
		return string(raw)
	}
	var cr map[string]any
	if err := json.Unmarshal(raw, &cr); err != nil {
		t.Fatal(err)
	}
	edit(cr)
	out, err := json.Marshal(cr)
	if err != nil {
		t.Fatal(err)
	}
	return string(out)
}

// feedbackSummaryServer is a console whose Kubernetes API serves the given
// PlatformAgent (403 when empty) and the given /version status.
func feedbackSummaryServer(t *testing.T, platformAgent string, versionStatus int) http.Handler {
	t.Helper()
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case fmt.Sprintf(platformAgentsAPIPath, "kubeagents-system", "platform-agent"):
			if platformAgent == "" {
				w.WriteHeader(http.StatusForbidden)
				fmt.Fprint(w, `{"message":"platformagents.kubeagents.x-k8s.io \"platform-agent\" is forbidden"}`)
				return
			}
			fmt.Fprint(w, platformAgent)
		case "/version":
			if versionStatus != http.StatusOK {
				w.WriteHeader(versionStatus)
				return
			}
			fmt.Fprint(w, `{"major":"1","minor":"33","gitVersion":"v1.33.4-gke.1234000","platform":"linux/amd64"}`)
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(api.Close)
	_, s := setupServer(t)
	s.cfg.PodNamespace, s.cfg.PlatformAgentName = "kubeagents-system", "platform-agent"
	s.kube = &kubeClient{base: api.URL, client: api.Client()}
	return s.routes()
}

func getFeedbackSummary(t *testing.T, h http.Handler) feedbackSummaryResponse {
	t.Helper()
	rec := serve(h, httptest.NewRequest(http.MethodGet, feedbackSummaryURL, nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	if ct := rec.Header().Get("Content-Type"); ct != "application/json" {
		t.Fatalf("Content-Type = %q, want application/json", ct)
	}
	var keys map[string]json.RawMessage
	if err := json.Unmarshal(rec.Body.Bytes(), &keys); err != nil || len(keys) != 2 || keys["text"] == nil || keys["available"] == nil {
		t.Fatalf("body = %s, want exactly text and available (%v)", rec.Body.String(), err)
	}
	return decode[feedbackSummaryResponse](t, rec)
}

// TestFeedbackSummaryServesTheGatewaysBlock: the endpoint's text for the
// shared fixture is lib/feedbacksummary's block_without_rollup.txt, the file
// the gateway's own post is held to (TestFeedbackSummaryPostsTheSharedBlock
// in a2a/gateway), line for line, but for the two lines that follow the day:
// the title's date and the install's age.
func TestFeedbackSummaryServesTheGatewaysBlock(t *testing.T) {
	want, err := os.ReadFile(filepath.Join("..", "..", "lib", "feedbacksummary", "testdata", "block_without_rollup.txt"))
	if err != nil {
		t.Fatal(err)
	}
	got := getFeedbackSummary(t, feedbackSummaryServer(t, sharedSummaryFixture(t, nil), http.StatusOK))
	if !got.Available {
		t.Fatalf("available = false: %s", got.Text)
	}
	gotLines, wantLines := strings.Split(got.Text, "\n"), strings.Split(strings.TrimSuffix(string(want), "\n"), "\n")
	if len(gotLines) != len(wantLines) {
		t.Fatalf("the console served %d lines, the shared block has %d:\n%s", len(gotLines), len(wantLines), got.Text)
	}
	varying := []string{feedbacksummary.Title + " (", "  installed: "}
	for i := range wantLines {
		if gotLines[i] == wantLines[i] {
			continue
		}
		ok := false
		for _, prefix := range varying {
			ok = ok || (strings.HasPrefix(gotLines[i], prefix) && strings.HasPrefix(wantLines[i], prefix))
		}
		if !ok {
			t.Errorf("line %d: the console served %q, the shared block has %q", i+1, gotLines[i], wantLines[i])
		}
	}
	for _, name := range []string{"prod-eu-1", "acme-platform-prod", "kubeagents-system", "acme/gitops"} {
		if strings.Contains(got.Text, name) {
			t.Errorf("the block carries %q", name)
		}
	}
}

// TestFeedbackSummaryCarriesEverySection: the fenced block has the
// environment, usage, tools, performance and feedback sections in order, the
// spend line off status.usage, and the gateway tasks line in the render's
// no-roll-up form.
func TestFeedbackSummaryCarriesEverySection(t *testing.T) {
	text := getFeedbackSummary(t, feedbackSummaryServer(t, sharedSummaryFixture(t, nil), http.StatusOK)).Text
	if !strings.HasPrefix(text, "```\n"+feedbacksummary.Title+" (") || !strings.HasSuffix(text, "\n```") {
		t.Fatalf("the block must be fenced and titled:\n%s", text)
	}
	at := 0
	for _, want := range []string{
		"\nenvironment:\n  version: 0.14.0\n  mode: next\n  model: vertex_ai/claude-opus-5\n",
		"\n  kubernetes: v1.33.4-gke.1234000\n",
		"\nusage:\n  clustersRegistered: 3\n",
		"\ntools (top 5, since broker start): unavailable\n",
		"\nperformance:\n  tokens (since install): in 1200100 / out 34000\n  spend (since install): 3.03 USD\n",
		"\ngateway tasks (14 days): unavailable\n",
		"\nfeedback:\n  Rating:",
	} {
		i := strings.Index(text[at:], want)
		if i < 0 {
			t.Fatalf("the block lacks %q after offset %d:\n%s", want, at, text)
		}
		at += i
	}
}

// TestFeedbackSummaryPrintsUnavailableForAVersionItCannotRead: a failed
// /version read costs the kubernetes line, not the block, as in the gateway.
func TestFeedbackSummaryPrintsUnavailableForAVersionItCannotRead(t *testing.T) {
	got := getFeedbackSummary(t, feedbackSummaryServer(t, sharedSummaryFixture(t, nil), http.StatusInternalServerError))
	if !got.Available || !strings.Contains(got.Text, "\n  kubernetes: unavailable\n") {
		t.Fatalf("available = %v:\n%s", got.Available, got.Text)
	}
}

// TestFeedbackSummaryUnavailableWhenThePlatformAgentCannotBeRead: the
// gateway's fixed notice, and no error text.
func TestFeedbackSummaryUnavailableWhenThePlatformAgentCannotBeRead(t *testing.T) {
	got := getFeedbackSummary(t, feedbackSummaryServer(t, "", http.StatusOK))
	if got.Available || got.Text != feedbacksummary.UnavailableNotice {
		t.Fatalf("got %+v, want the unavailable notice", got)
	}
	// No service account, and no namespace: the same notice.
	_, s := setupServer(t)
	if got := getFeedbackSummary(t, s.routes()); got.Available || got.Text != feedbacksummary.UnavailableNotice {
		t.Fatalf("without a service account: %+v", got)
	}
	_, s = setupServer(t)
	s.kube = &kubeClient{base: "http://127.0.0.1:1", client: http.DefaultClient}
	if got := getFeedbackSummary(t, s.routes()); got.Available || got.Text != feedbacksummary.UnavailableNotice {
		t.Fatalf("without a namespace: %+v", got)
	}
}

// TestFeedbackSummaryRefusesABlockThatNamesTheInstall: a status whose
// interface list carries the cluster's name, the gateway's own refusal case,
// is answered with the gateway's fixed notice and never the name.
func TestFeedbackSummaryRefusesABlockThatNamesTheInstall(t *testing.T) {
	leaky := sharedSummaryFixture(t, func(cr map[string]any) {
		cr["status"].(map[string]any)["usage"].(map[string]any)["activeInterfaces"] = []any{"slack", "prod-eu-1"}
	})
	got := getFeedbackSummary(t, feedbackSummaryServer(t, leaky, http.StatusOK))
	if got.Available || got.Text != feedbacksummary.RefusedNotice {
		t.Fatalf("got %+v, want the refused notice", got)
	}
}

func TestFeedbackSummaryIsGetOnly(t *testing.T) {
	h := feedbackSummaryServer(t, sharedSummaryFixture(t, nil), http.StatusOK)
	for _, method := range []string{http.MethodPost, http.MethodPut, http.MethodDelete} {
		req := httptest.NewRequest(method, feedbackSummaryURL, nil)
		req.Header.Set(consoleHeader, consoleHeaderValue)
		if rec := serve(h, req); rec.Code != http.StatusMethodNotAllowed {
			t.Errorf("%s: status %d, want 405", method, rec.Code)
		}
	}
}

// TestFeedbackSummaryTakesTheLoopbackHostCheck: the route sits behind the
// same Host check as GET /api/environment.
func TestFeedbackSummaryTakesTheLoopbackHostCheck(t *testing.T) {
	h := feedbackSummaryServer(t, sharedSummaryFixture(t, nil), http.StatusOK)
	summary := serve(h, httptest.NewRequest(http.MethodGet, "http://evil.example/api/feedback-summary", nil))
	environment := serve(h, httptest.NewRequest(http.MethodGet, "http://evil.example/api/environment", nil))
	if summary.Code == http.StatusOK || summary.Code != environment.Code {
		t.Fatalf("a foreign Host got %d, /api/environment gives %d", summary.Code, environment.Code)
	}
}
