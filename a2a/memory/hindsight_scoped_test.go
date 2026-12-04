package memory

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"reflect"
	"strings"
	"sync"
	"testing"
)

const testUserBank = "kube-agents-memory"

// recordingHindsight answers every request with an empty success and keeps
// what it was sent, so a test can read the exact requests a client made.
type recordingHindsight struct {
	mu   sync.Mutex
	reqs []recordedRequest
	// pages, when set, answers successive GET /documents with these items.
	pages [][]HindsightDocument
}

type recordedRequest struct {
	Method string
	Path   string
	Query  url.Values
	Body   map[string]any
}

func startRecordingHindsight(t *testing.T) (*recordingHindsight, *HindsightClient) {
	t.Helper()
	rec := &recordingHindsight{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		var body map[string]any
		if len(raw) > 0 {
			_ = json.Unmarshal(raw, &body)
		}
		rec.mu.Lock()
		rec.reqs = append(rec.reqs, recordedRequest{Method: r.Method, Path: r.URL.Path, Query: r.URL.Query(), Body: body})
		var page []HindsightDocument
		if r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/documents") && len(rec.pages) > 0 {
			page, rec.pages = rec.pages[0], rec.pages[1:]
		}
		rec.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		if page != nil {
			_ = json.NewEncoder(w).Encode(map[string]any{"items": page})
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	t.Cleanup(srv.Close)
	return rec, NewHindsightClient(srv.URL, DefaultBankID)
}

func (r *recordingHindsight) only(t *testing.T) recordedRequest {
	t.Helper()
	r.mu.Lock()
	defer r.mu.Unlock()
	if len(r.reqs) != 1 {
		t.Fatalf("got %d requests, want 1: %+v", len(r.reqs), r.reqs)
	}
	return r.reqs[0]
}

func (r *recordingHindsight) count() int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return len(r.reqs)
}

// A scoped recall goes to the bank it names with the query's own tags,
// types, budget and token cap, and a query with none of them takes the
// decision bank's defaults.
func TestRecallScopedSendsTheQueryItIsGiven(t *testing.T) {
	rec, h := startRecordingHindsight(t)
	tags := []string{"user:hmac-abc_123456789abc", SharedTag}
	if _, err := h.RecallScoped(context.Background(), testUserBank, RecallQuery{
		Query: "which clusters", Tags: tags, TagsMatch: "any_strict",
		Types: []string{"observation"}, Budget: "low", MaxTokens: 600,
	}); err != nil {
		t.Fatal(err)
	}
	got := rec.only(t)
	if got.Path != "/v1/default/banks/"+testUserBank+"/memories/recall" {
		t.Errorf("path = %s", got.Path)
	}
	want := map[string]any{
		"query": "which clusters", "budget": "low", "max_tokens": float64(600),
		"types": []any{"observation"}, "tags": []any{tags[0], tags[1]}, "tags_match": "any_strict",
	}
	if !reflect.DeepEqual(got.Body, want) {
		t.Errorf("body = %v\nwant   %v", got.Body, want)
	}
}

func TestRecallBankKeepsItsDefaults(t *testing.T) {
	rec, h := startRecordingHindsight(t)
	if _, err := h.RecallBank(context.Background(), "", "why", nil, ""); err != nil {
		t.Fatal(err)
	}
	got := rec.only(t).Body
	want := map[string]any{
		"query": "why", "budget": defaultRecallBudget, "max_tokens": float64(defaultRecallMaxTokens),
		"types": []any{"world", "experience"}, "tags": []any{SharedTag}, "tags_match": "all_strict",
	}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("body = %v\nwant   %v", got, want)
	}
}

// An unscoped recall, list or retain would read or write across every
// person's memory, so the client refuses it before any request.
func TestTheClientRefusesUnscopedCalls(t *testing.T) {
	rec, h := startRecordingHindsight(t)
	ctx := context.Background()
	if _, err := h.RecallScoped(ctx, testUserBank, RecallQuery{Query: "q"}); err == nil {
		t.Error("a recall with no tags was allowed")
	}
	if _, err := h.ListDocumentsTagged(ctx, testUserBank, nil); err == nil {
		t.Error("a list with no tags was allowed")
	}
	if err := h.RetainItems(ctx, testUserBank, []RetainItem{{Content: "x"}}, true); err == nil {
		t.Error("a retain with no tags was allowed")
	}
	if n := rec.count(); n != 0 {
		t.Errorf("%d requests reached the server", n)
	}
}

// A retain carries each item's scope, strategy and document id (with
// replace, so a rewrite doesn't duplicate), and only the fields set.
func TestRetainItemsSendsEachItemsScope(t *testing.T) {
	rec, h := startRecordingHindsight(t)
	userTag := "user:hmac-abc_123456789abc"
	err := h.RetainItems(context.Background(), testUserBank, []RetainItem{
		{
			Content: "prefers short answers", DocumentID: "task-1:auto:0", Tags: []string{userTag},
			ObservationScopes: [][]string{{userTag}}, Strategy: "personal",
		},
		{Content: "asked the cluster-prod agent", Tags: []string{userTag}, Strategy: "checkpoint", Context: "delegation"},
	}, true)
	if err != nil {
		t.Fatal(err)
	}
	got := rec.only(t)
	if got.Method != http.MethodPost || got.Path != "/v1/default/banks/"+testUserBank+"/memories" {
		t.Errorf("%s %s", got.Method, got.Path)
	}
	want := map[string]any{
		"async": true,
		"items": []any{
			map[string]any{
				"content": "prefers short answers", "document_id": "task-1:auto:0", "update_mode": "replace",
				"tags": []any{userTag}, "observation_scopes": []any{[]any{userTag}}, "strategy": "personal",
			},
			map[string]any{
				"content": "asked the cluster-prod agent", "tags": []any{userTag},
				"strategy": "checkpoint", "context": "delegation",
			},
		},
	}
	if !reflect.DeepEqual(got.Body, want) {
		t.Errorf("body = %v\nwant   %v", got.Body, want)
	}
}

func TestRetainItemsWithNothingSendsNothing(t *testing.T) {
	rec, h := startRecordingHindsight(t)
	if err := h.RetainItems(context.Background(), testUserBank, nil, false); err != nil {
		t.Fatal(err)
	}
	if n := rec.count(); n != 0 {
		t.Errorf("%d requests for an empty retain", n)
	}
}

// Listing by a person's tag pages through the bank it names, and the
// decision bank's ListDocuments still lists the shared tag.
func TestListDocumentsTaggedPagesThroughTheNamedBank(t *testing.T) {
	rec, h := startRecordingHindsight(t)
	full := make([]HindsightDocument, documentsPageSize)
	for i := range full {
		full[i] = HindsightDocument{ID: "d"}
	}
	rec.pages = [][]HindsightDocument{full, {{ID: "last"}}}
	docs, err := h.ListDocumentsTagged(context.Background(), testUserBank, []string{"user:a_1"})
	if err != nil {
		t.Fatal(err)
	}
	if len(docs) != documentsPageSize+1 {
		t.Fatalf("got %d documents, want %d", len(docs), documentsPageSize+1)
	}
	rec.mu.Lock()
	reqs := append([]recordedRequest(nil), rec.reqs...)
	rec.mu.Unlock()
	if len(reqs) != 2 {
		t.Fatalf("got %d requests, want 2", len(reqs))
	}
	for i, r := range reqs {
		if r.Path != "/v1/default/banks/"+testUserBank+"/documents" {
			t.Errorf("request %d path = %s", i, r.Path)
		}
		if !reflect.DeepEqual(r.Query["tags"], []string{"user:a_1"}) || r.Query.Get("tags_match") != "any_strict" {
			t.Errorf("request %d query = %v", i, r.Query)
		}
	}
	if reqs[1].Query.Get("offset") != "100" {
		t.Errorf("second page offset = %q", reqs[1].Query.Get("offset"))
	}

	rec2, h2 := startRecordingHindsight(t)
	if _, err := h2.ListDocuments(context.Background()); err != nil {
		t.Fatal(err)
	}
	got := rec2.only(t)
	if got.Path != "/v1/default/banks/"+DefaultBankID+"/documents" || !reflect.DeepEqual(got.Query["tags"], []string{SharedTag}) {
		t.Errorf("ListDocuments: %s %v", got.Path, got.Query)
	}
}

func TestDeleteDocumentInBankDeletesFromTheNamedBank(t *testing.T) {
	rec, h := startRecordingHindsight(t)
	if err := h.DeleteDocumentInBank(context.Background(), testUserBank, "task-1:auto:0"); err != nil {
		t.Fatal(err)
	}
	got := rec.only(t)
	if got.Method != http.MethodDelete || got.Path != "/v1/default/banks/"+testUserBank+"/documents/task-1:auto:0" {
		t.Errorf("%s %s", got.Method, got.Path)
	}
}

// A scoped call that names no bank would land in the client's own bank, the
// decision register; a blank tag is an unattributed turn's empty person tag.
// Both are refused before any request.
func TestTheScopedMethodsRefuseNoBankAndBlankTags(t *testing.T) {
	rec, h := startRecordingHindsight(t)
	ctx := context.Background()
	tag := []string{"user:a_1"}
	if _, err := h.RecallScoped(ctx, "", RecallQuery{Query: "q", Tags: tag}); err == nil {
		t.Error("a recall with no bank was allowed")
	}
	if _, err := h.RecallScoped(ctx, testUserBank, RecallQuery{Query: "q", Tags: []string{""}}); err == nil {
		t.Error("a recall with a blank tag was allowed")
	}
	if _, err := h.ListDocumentsTagged(ctx, "", tag); err == nil {
		t.Error("a list with no bank was allowed")
	}
	if _, err := h.ListDocumentsTagged(ctx, testUserBank, []string{"user:a_1", " "}); err == nil {
		t.Error("a list with a blank tag was allowed")
	}
	if err := h.RetainItems(ctx, "", []RetainItem{{Content: "x", Tags: tag}}, true); err == nil {
		t.Error("a retain with no bank was allowed")
	}
	if err := h.RetainItems(ctx, testUserBank, []RetainItem{{Content: "x", Tags: []string{""}}}, true); err == nil {
		t.Error("a retain with a blank tag was allowed")
	}
	if err := h.DeleteDocumentInBank(ctx, "", "doc"); err == nil {
		t.Error("a delete with no bank was allowed")
	}
	if err := h.DeleteDocumentInBank(ctx, testUserBank, ""); err == nil {
		t.Error("a delete with no document was allowed")
	}
	if n := rec.count(); n != 0 {
		t.Errorf("%d requests reached the server", n)
	}
}

// A scoped recall with no match mode matches any of its tags, the way the
// person-and-shared pair has to be read; RecallBank keeps all_strict.
func TestRecallScopedMatchesAnyTagByDefault(t *testing.T) {
	rec, h := startRecordingHindsight(t)
	if _, err := h.RecallScoped(context.Background(), testUserBank, RecallQuery{Query: "q", Tags: []string{"user:a_1", SharedTag}}); err != nil {
		t.Fatal(err)
	}
	if got := rec.only(t).Body["tags_match"]; got != tagsMatchAnyStrict {
		t.Errorf("tags_match = %v, want %s", got, tagsMatchAnyStrict)
	}
}

// Metadata and timestamp reach the item when set.
func TestRetainItemsCarriesMetadataAndTimestamp(t *testing.T) {
	rec, h := startRecordingHindsight(t)
	err := h.RetainItems(context.Background(), testUserBank, []RetainItem{{
		Content: "x", Tags: []string{"user:a_1"}, Metadata: map[string]string{"source": "gateway"}, Timestamp: "2026-12-03T00:00:00Z",
	}}, false)
	if err != nil {
		t.Fatal(err)
	}
	body := rec.only(t).Body
	item := body["items"].([]any)[0].(map[string]any)
	if !reflect.DeepEqual(item["metadata"], map[string]any{"source": "gateway"}) || item["timestamp"] != "2026-12-03T00:00:00Z" || body["async"] != false {
		t.Errorf("item = %v, async = %v", item, body["async"])
	}
}

// Hindsight answers a call on a bank that doesn't exist 404 with the bank's
// name in the detail; only that answer is ErrBankNotFound. A route 404 isn't.
func TestAMissingBankIsTold(t *testing.T) {
	for _, tc := range []struct {
		name, body string
		want       bool
	}{
		{"missing bank", `{"detail":"Bank '` + testUserBank + `' not found"}`, true},
		{"another bank named", `{"detail":"Bank 'other-bank' not found"}`, false},
		{"route", `{"detail":"Not Found"}`, false},
		{"not json", `not found`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusNotFound)
				_, _ = io.WriteString(w, tc.body)
			}))
			defer srv.Close()
			h := NewHindsightClient(srv.URL, "unused")
			_, err := h.RecallScoped(context.Background(), testUserBank, RecallQuery{Query: "q", Tags: []string{SharedTag}})
			if err == nil {
				t.Fatal("a 404 returned no error")
			}
			if got := errors.Is(err, ErrBankNotFound); got != tc.want {
				t.Errorf("errors.Is(ErrBankNotFound) = %v, want %v (err %v)", got, tc.want, err)
			}
		})
	}
}
