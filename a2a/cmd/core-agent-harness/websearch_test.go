package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"iter"
	"maps"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	adkmodel "google.golang.org/adk/v2/model"
	"google.golang.org/adk/v2/session"
	"google.golang.org/genai"

	"github.com/go-steer/core-models/llm"

	"github.com/go-steer/core-agent/v3/pkg/models"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

// vertexGemini3 is a route that offers search: Vertex AI with a Gemini 3
// model.
var vertexGemini3 = modelRoute{provider: "vertex_ai", model: "gemini-3.1-pro-preview"}

// sentRequest is one request the fake endpoint received.
type sentRequest struct {
	path, body string
}

// turnModelRequests sends req through the turn's model, built by turnModel
// for name, webSearch and route over the harness's real Gemini client, to a
// fake endpoint and returns what it received.
func turnModelRequests(t *testing.T, ctx context.Context, name string, webSearch bool, route modelRoute, req *adkmodel.LLMRequest) []sentRequest {
	t.Helper()
	var mu sync.Mutex
	var got []sentRequest
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		mu.Lock()
		got = append(got, sentRequest{path: r.URL.Path, body: string(b)})
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}]}`)
	}))
	defer srv.Close()
	t.Setenv("GOOGLE_GEMINI_BASE_URL", srv.URL)
	t.Setenv("GEMINI_API_KEY", "")
	m, err := turnModel(context.Background(), name, webSearch, route)
	if err != nil {
		t.Fatal(err)
	}
	for _, err := range m.GenerateContent(ctx, req, false) {
		if err != nil {
			t.Fatalf("generate: %v", err)
		}
	}
	mu.Lock()
	defer mu.Unlock()
	if len(got) == 0 {
		t.Fatal("no request reached the fake endpoint")
	}
	return slices.Clone(got)
}

// loopRequest is a request of the turn's loop: one function declaration.
func loopRequest(name string) *adkmodel.LLMRequest {
	return &adkmodel.LLMRequest{
		Model:    name,
		Contents: []*genai.Content{{Role: "user", Parts: []*genai.Part{{Text: "hi"}}}},
		Config:   &genai.GenerateContentConfig{Tools: []*genai.Tool{{FunctionDeclarations: []*genai.FunctionDeclaration{{Name: "read_file", Description: "read"}}}}},
	}
}

// toolKinds counts each kind of tool a request body carries.
func toolKinds(t *testing.T, body string) map[string]int {
	t.Helper()
	var parsed struct {
		Tools []map[string]json.RawMessage `json:"tools"`
	}
	if err := json.Unmarshal([]byte(body), &parsed); err != nil {
		t.Fatalf("request body %q: %v", body, err)
	}
	kinds := map[string]int{}
	for _, tl := range parsed.Tools {
		for k := range tl {
			kinds[k]++
		}
	}
	return kinds
}

// TestTheAliasSendsSearchOnlyWhenGrantedAndItsRouteOffersIt: under the
// install's model alias, the request carries Google Search exactly when the
// policy grants web search and the route behind the alias offers it (Vertex
// AI with a model core-models' name rule accepts). It goes out once, under
// the alias, without the server-side flag. A policy with no grant sends
// none on any route, and a route that is unknown, of another provider or of
// an older model leaves the request as it is without a route.
func TestTheAliasSendsSearchOnlyWhenGrantedAndItsRouteOffersIt(t *testing.T) {
	const alias = "model-default"
	for _, c := range []struct {
		name       string
		webSearch  bool
		route      modelRoute
		wantSearch bool
	}{
		{"granted, and the route offers search", true, vertexGemini3, true},
		{"no grant, and the route offers search", false, vertexGemini3, false},
		{"granted, and no route is known", true, modelRoute{}, false},
		{"granted, and only the provider is known", true, modelRoute{provider: "vertex_ai"}, false},
		{"granted, and only the model is known", true, modelRoute{model: "gemini-3.1-pro-preview"}, false},
		{"granted, on an older model", true, modelRoute{provider: "vertex_ai", model: "gemini-2.5-pro"}, false},
		{"granted, on the Developer API", true, modelRoute{provider: "gemini", model: "gemini-3.1-pro-preview"}, false},
		{"granted, on another provider's model", true, modelRoute{provider: "anthropic", model: "claude-opus-5"}, false},
		{"granted, on another model family on Vertex AI", true, modelRoute{provider: "vertex_ai", model: "claude-opus-5"}, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			for _, r := range turnModelRequests(t, context.Background(), alias, c.webSearch, c.route, loopRequest(alias)) {
				want := map[string]int{"functionDeclarations": 1}
				if c.wantSearch {
					want["googleSearch"] = 1
				}
				if kinds := toolKinds(t, r.body); !maps.Equal(kinds, want) {
					t.Errorf("request tool kinds %v, want %v: %s", kinds, want, r.body)
				}
				if !strings.Contains(r.path, "/models/"+alias+":") {
					t.Errorf("the request went to %q, want it under the alias %q", r.path, alias)
				}
				if strings.Contains(r.body, "includeServerSideToolInvocations") {
					t.Errorf("the request sets the server-side flag: %s", r.body)
				}
				for _, banned := range []string{"urlContext", "codeExecution", "googleSearchRetrieval", "enterpriseWebSearch"} {
					if strings.Contains(r.body, banned) {
						t.Errorf("request mentions %s", banned)
					}
				}
			}
		})
	}
}

// TestAModelNamedByItsRealNameKeepsTheLibrarysSearch: a profile that names a
// model core-models recognises gets core-models' own search, once, whatever
// route the adapter states: the harness adds none beside it.
func TestAModelNamedByItsRealNameKeepsTheLibrarysSearch(t *testing.T) {
	const name = "gemini-3-flash"
	for _, r := range turnModelRequests(t, context.Background(), name, true, vertexGemini3, loopRequest(name)) {
		if kinds, want := toolKinds(t, r.body), map[string]int{"functionDeclarations": 1, "googleSearch": 1}; !maps.Equal(kinds, want) {
			t.Errorf("request tool kinds %v, want %v: %s", kinds, want, r.body)
		}
	}
}

// TestASideCallUnderTheAliasCarriesNoSearch: with search on under the alias,
// a side call (the summarizer) still reaches the endpoint with no tools,
// and the model core-agent unwraps for a subtask adds none either.
func TestASideCallUnderTheAliasCarriesNoSearch(t *testing.T) {
	const alias = "model-default"
	req := &adkmodel.LLMRequest{
		Model:    alias,
		Contents: []*genai.Content{{Role: "user", Parts: []*genai.Part{{Text: "summarise this"}}}},
		Config:   &genai.GenerateContentConfig{SystemInstruction: genai.NewContentFromText("summarise", genai.RoleUser)},
	}
	for _, r := range turnModelRequests(t, models.AsSideCall(context.Background(), "summarizer"), alias, true, vertexGemini3, req) {
		if kinds := toolKinds(t, r.body); len(kinds) != 0 {
			t.Errorf("a side call's request carries tools %v: %s", kinds, r.body)
		}
	}
	for _, r := range turnModelRequests(t, models.WithoutBuiltins(context.Background()), alias, true, vertexGemini3, loopRequest(alias)) {
		if kinds, want := toolKinds(t, r.body), map[string]int{"functionDeclarations": 1}; !maps.Equal(kinds, want) {
			t.Errorf("a call marked to carry no built-ins has tool kinds %v, want %v: %s", kinds, want, r.body)
		}
	}
	m, err := turnModel(context.Background(), alias, true, vertexGemini3)
	if err != nil {
		t.Fatal(err)
	}
	wb, ok := m.(interface{ WithoutBuiltins() adkmodel.LLM })
	if !ok {
		t.Fatal("the model no longer offers core-agent's WithoutBuiltins unwrap, which a subtask uses")
	}
	if _, adds := wb.WithoutBuiltins().(aliasSearch); adds {
		t.Error("the unwrapped model still adds search")
	}
}

// TestTheSearchIsAddedToACopyOfTheRequest: the caller's request, which a
// retry below sends again, keeps its own tool list.
func TestTheSearchIsAddedToACopyOfTheRequest(t *testing.T) {
	const alias = "model-default"
	req := loopRequest(alias)
	turnModelRequests(t, context.Background(), alias, true, vertexGemini3, req)
	if n := len(req.Config.Tools); n != 1 {
		t.Errorf("the caller's request has %d tools after the call, want its own 1", n)
	}
}

// TestTheNameRuleIsTheModelLibrarys: geminiMajor accepts a model name
// exactly when core-models sends search beside function declarations for a
// model of that name, so the harness's copy of the rule cannot drift from
// the library's.
func TestTheNameRuleIsTheModelLibrarys(t *testing.T) {
	for _, name := range []string{
		"gemini-3-flash", "gemini-3.1-pro-preview", "gemini-3", "gemini-10-ultra", "GEMINI-3-PRO",
		"gemini-2.5-flash", "gemini-1.5-pro", "gemini-flash-latest", "gemini-", "gemini-03-pro",
		"model-default", "hermes-agent", "claude-opus-5", "xgemini-3-pro", "gemini3-pro",
	} {
		t.Run(name, func(t *testing.T) {
			library := false
			for _, b := range modelRequestBodies(t, name, true) {
				library = library || strings.Contains(b, `"googleSearch"`)
			}
			if copied := geminiMajor(name) >= geminiMixMajor; copied != library {
				t.Errorf("the harness's rule says %v for %q, and core-models sends search: %v", copied, name, library)
			}
		})
	}
}

// groundedModel answers every request with a text and with grounding
// metadata that names as many search queries as its field queries says, and
// records each request.
type groundedModel struct {
	queries int
	mu      sync.Mutex
	search  []bool
	system  []string
}

func (m *groundedModel) Name() string { return "model-default" }

func (m *groundedModel) GenerateContent(_ context.Context, req *llm.Request, _ bool) iter.Seq2[*llm.Response, error] {
	search, system := false, ""
	if req.Config != nil {
		for _, tl := range req.Config.Tools {
			search = search || (tl != nil && tl.GoogleSearch != nil)
		}
		if req.Config.SystemInstruction != nil {
			for _, p := range req.Config.SystemInstruction.Parts {
				system += p.Text
			}
		}
	}
	m.mu.Lock()
	m.search = append(m.search, search)
	m.system = append(m.system, system)
	m.mu.Unlock()
	queries := make([]string, m.queries)
	for i := range queries {
		queries[i] = "a query"
	}
	return func(yield func(*llm.Response, error) bool) {
		yield(&llm.Response{
			Content:           genai.NewContentFromText("reply", genai.RoleModel),
			GroundingMetadata: &genai.GroundingMetadata{WebSearchQueries: queries},
			TurnComplete:      true,
		}, nil)
	}
}

// TestATurnUnderTheAliasSearchesOnlyWithTheGrant runs whole turns under the
// alias with a route that offers search. With the persona's grant the model
// is offered Google Search, the turn's instructions carry the untrusted-data
// notice, and the result reports the searches the responses name. With no
// grant the model is offered no search and reads no notice. With the grant
// and no route the turn is as it was before: no search from the harness, no
// notice.
func TestATurnUnderTheAliasSearchesOnlyWithTheGrant(t *testing.T) {
	route := []string{"--model", "model-default", "--route-provider", "vertex_ai", "--route-model", "gemini-3.1-pro-preview"}
	for _, c := range []struct {
		name       string
		webSearch  bool
		flags      []string
		wantSearch bool
	}{
		{"the grant and the route", true, route, true},
		{"no grant", false, route, false},
		{"the grant and no route", true, []string{"--model", "model-default"}, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			m := &groundedModel{queries: 2}
			var built []bool
			prev := newModel
			newModel = func(_ context.Context, _ string, webSearch bool) (adkmodel.LLM, error) {
				built = append(built, webSearch)
				return models.Adapt(m), nil
			}
			t.Cleanup(func() { newModel = prev })
			evs := runTurnWith(t, t.TempDir(), coreagentwire.Envelope{Message: "hi", Policy: coreagentwire.Policy{WebSearch: c.webSearch}}, c.flags...)

			m.mu.Lock()
			defer m.mu.Unlock()
			if len(m.search) == 0 {
				t.Fatal("the model got no request")
			}
			for i, got := range m.search {
				if got != c.wantSearch {
					t.Errorf("request %d offers search: %v, want %v", i, got, c.wantSearch)
				}
				if has := strings.Contains(m.system[i], webSearchNotice); has != c.wantSearch {
					t.Errorf("request %d's system instruction carries the notice: %v, want %v", i, has, c.wantSearch)
				}
			}
			// The library's own search is on only where the harness adds none.
			if want := []bool{c.webSearch && !c.wantSearch}; !slices.Equal(built, want) {
				t.Errorf("the library model was built with search %v, want %v", built, want)
			}
			res := evs[len(evs)-1]
			if res.Type != coreagentwire.TypeResult || res.Usage == nil {
				t.Fatalf("the last line is no result with usage: %+v", res)
			}
			if got, want := res.Usage.WebSearches, int64(2*len(m.search)); got != want {
				t.Errorf("the result reports %d web searches, want %d (two queries on each of %d responses)", got, want, len(m.search))
			}
			for _, ev := range evs {
				if ev.Type == coreagentwire.TypeEvent && strings.Contains(string(ev.Event), "SECURITY NOTICE") {
					t.Errorf("the notice reached the history: %s", ev.Event)
				}
				// The grounding metadata holds the queries and each source's
				// address and title; the count is taken, and no event line
				// keeps it for the history.
				if ev.Type == coreagentwire.TypeEvent && (strings.Contains(string(ev.Event), "groundingMetadata") || strings.Contains(string(ev.Event), "a query")) {
					t.Errorf("an event line keeps the grounding metadata: %s", ev.Event)
				}
			}
		})
	}
}

// TestAStreamedResponsesSearchesCountOnce: a streamed response carries its
// grounding metadata on the last partial event and again on the whole one;
// the turn's count takes the whole event's alone, and sums over responses.
func TestAStreamedResponsesSearchesCountOnce(t *testing.T) {
	grounded := func(partial bool, queries ...string) *session.Event {
		e := ev(partial, &genai.Part{Text: "answer"})
		e.GroundingMetadata = &genai.GroundingMetadata{WebSearchQueries: queries}
		return e
	}
	var got []coreagentwire.Event
	m := newMapper(func(e coreagentwire.Event) { got = append(got, e) })
	m.observe(ev(true, &genai.Part{Text: "ans"}))
	m.observe(grounded(true, "one", "two", "three"))
	m.observe(grounded(false, "one", "two", "three"))
	m.observe(grounded(false, "four"))
	// Grounding metadata alone, with no content, still counts.
	m.observe(&session.Event{LLMResponse: adkmodel.LLMResponse{GroundingMetadata: &genai.GroundingMetadata{WebSearchQueries: []string{"five"}}}})
	m.observe(ev(false, &genai.Part{Text: "no search here"}))
	m.finish(nil)
	res := got[len(got)-1]
	if res.Type != coreagentwire.TypeResult || res.Usage == nil || res.Usage.WebSearches != 5 {
		t.Errorf("result usage %+v, want 5 web searches", res.Usage)
	}
}

// TestATurnUnderAGemini3NameReadsTheNoticeWithTheGrant: a profile that names
// a Gemini 3 or later model, for which core-models sends search beside
// function declarations, reads the same notice as a turn under the alias,
// with the grant only; a turn under an older Gemini name reads none.
func TestATurnUnderAGemini3NameReadsTheNoticeWithTheGrant(t *testing.T) {
	for _, c := range []struct {
		name, model string
		webSearch   bool
		wantNotice  bool
	}{
		{"a Gemini 3 name with the grant", "gemini-3-flash", true, true},
		{"a Gemini 3 name with no grant", "gemini-3-flash", false, false},
		{"an older name with the grant", "gemini-2.5-pro", true, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			m := &groundedModel{}
			var built []bool
			prev := newModel
			newModel = func(_ context.Context, _ string, webSearch bool) (adkmodel.LLM, error) {
				built = append(built, webSearch)
				return models.Adapt(m), nil
			}
			t.Cleanup(func() { newModel = prev })
			runTurnWith(t, t.TempDir(), coreagentwire.Envelope{Message: "hi", Policy: coreagentwire.Policy{WebSearch: c.webSearch}}, "--model", c.model)

			m.mu.Lock()
			defer m.mu.Unlock()
			if len(m.system) == 0 {
				t.Fatal("the model got no request")
			}
			for i, system := range m.system {
				if has := strings.Contains(system, webSearchNotice); has != c.wantNotice {
					t.Errorf("request %d's system instruction carries the notice: %v, want %v", i, has, c.wantNotice)
				}
			}
			// The search of a named model is the library's own, as before.
			if want := []bool{c.webSearch}; !slices.Equal(built, want) {
				t.Errorf("the library model was built with search %v, want %v", built, want)
			}
		})
	}
}

// gatewayRefusal is the body of a gateway whose provider refuses a request:
// one error object whose code is a text, with no status word.
const gatewayRefusal = `{"error":{"message":"the provider refused the request","type":null,"param":null,"code":"400"}}`

// carriesSearch reports whether a request body carries Google Search.
func carriesSearch(body string) bool { return strings.Contains(body, `"googleSearch"`) }

// refusingEndpoint starts a fake endpoint for the harness's Gemini client.
// It answers a request with status and gatewayRefusal when refuse says so,
// and every other request with a text, as a stream where the path asks for
// one. The function it returns gives the requests received so far.
func refusingEndpoint(t *testing.T, status int, refuse func(body string) bool) func() []sentRequest {
	t.Helper()
	const answer = `{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}]}`
	var mu sync.Mutex
	var got []sentRequest
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		mu.Lock()
		got = append(got, sentRequest{path: r.URL.Path, body: string(b)})
		mu.Unlock()
		switch {
		case refuse(string(b)):
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(status)
			_, _ = io.WriteString(w, gatewayRefusal)
		case strings.Contains(r.URL.Path, ":streamGenerateContent"):
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, "data: "+answer+"\n\n")
		default:
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, answer)
		}
	}))
	t.Cleanup(srv.Close)
	t.Setenv("GOOGLE_GEMINI_BASE_URL", srv.URL)
	t.Setenv("GEMINI_API_KEY", "")
	return func() []sentRequest {
		mu.Lock()
		defer mu.Unlock()
		return slices.Clone(got)
	}
}

// captureRefusalLog gives the harness's stderr lines of one test.
func captureRefusalLog(t *testing.T) *bytes.Buffer {
	t.Helper()
	var b bytes.Buffer
	prev := refusalLog
	refusalLog = &b
	t.Cleanup(func() { refusalLog = prev })
	return &b
}

// requestKinds is the tool kinds of each request, in the order received.
func requestKinds(t *testing.T, requests []sentRequest) []map[string]int {
	t.Helper()
	var kinds []map[string]int
	for _, r := range requests {
		kinds = append(kinds, toolKinds(t, r.body))
	}
	return kinds
}

func sameKinds(a, b []map[string]int) bool {
	return slices.EqualFunc(a, b, func(x, y map[string]int) bool { return maps.Equal(x, y) })
}

// TestARouteThatRefusesTheSearchGetsTheRequestAgainWithoutIt: when the route
// behind the alias answers a request that carries the search with a bad
// request status, through the harness's real client, the same call sends the
// caller's request again without the search and yields its answer, streamed
// or not. Every later call of the turn goes out without the search, and one
// line says so, once.
func TestARouteThatRefusesTheSearchGetsTheRequestAgainWithoutIt(t *testing.T) {
	const alias = "model-default"
	with, without := map[string]int{"functionDeclarations": 1, "googleSearch": 1}, map[string]int{"functionDeclarations": 1}
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream %v", stream), func(t *testing.T) {
			stderr := captureRefusalLog(t)
			requests := refusingEndpoint(t, http.StatusBadRequest, carriesSearch)
			m, err := turnModel(context.Background(), alias, true, vertexGemini3)
			if err != nil {
				t.Fatal(err)
			}
			for call := range 2 {
				text := ""
				for resp, err := range m.GenerateContent(context.Background(), loopRequest(alias), stream) {
					if err != nil {
						t.Fatalf("call %d: %v", call, err)
					}
					if resp != nil && resp.Content != nil {
						for _, p := range resp.Content.Parts {
							text += p.Text
						}
					}
				}
				if !strings.Contains(text, "ok") {
					t.Errorf("call %d yielded the text %q, want the answer to the request without search", call, text)
				}
			}
			if kinds, want := requestKinds(t, requests()), []map[string]int{with, without, without}; !sameKinds(kinds, want) {
				t.Errorf("the endpoint received tool kinds %v, want %v", kinds, want)
			}
			if n := strings.Count(stderr.String(), coreagentwire.WebSearchRefusedLogLine+"\n"); n != 1 {
				t.Errorf("stderr has the refused-search line %d times, want 1: %q", n, stderr.String())
			}
		})
	}
}

// TestARequestRefusedForAnotherCauseFailsAfterOneMoreSend: the status alone
// decides, so a request the route refuses with or without the search is sent
// once more, and the caller gets the second refusal. The next call sends one
// request.
func TestARequestRefusedForAnotherCauseFailsAfterOneMoreSend(t *testing.T) {
	const alias = "model-default"
	with, without := map[string]int{"functionDeclarations": 1, "googleSearch": 1}, map[string]int{"functionDeclarations": 1}
	stderr := captureRefusalLog(t)
	requests := refusingEndpoint(t, http.StatusBadRequest, func(string) bool { return true })
	m, err := turnModel(context.Background(), alias, true, vertexGemini3)
	if err != nil {
		t.Fatal(err)
	}
	for call := range 2 {
		var last error
		for _, err := range m.GenerateContent(context.Background(), loopRequest(alias), false) {
			last = err
		}
		if !refusedRequest(last) {
			t.Errorf("call %d ended with %v, want the route's refusal", call, last)
		}
	}
	if kinds, want := requestKinds(t, requests()), []map[string]int{with, without, without}; !sameKinds(kinds, want) {
		t.Errorf("the endpoint received tool kinds %v, want %v", kinds, want)
	}
	if n := strings.Count(stderr.String(), coreagentwire.WebSearchRefusedLogLine+"\n"); n != 1 {
		t.Errorf("stderr has the refused-search line %d times, want 1: %q", n, stderr.String())
	}
}

// TestAnotherStatusKeepsTheSearch: an error that is no bad request ends the
// call as it did before, with one request, and the next call carries the
// search again.
func TestAnotherStatusKeepsTheSearch(t *testing.T) {
	const alias = "model-default"
	with := map[string]int{"functionDeclarations": 1, "googleSearch": 1}
	stderr := captureRefusalLog(t)
	requests := refusingEndpoint(t, http.StatusForbidden, carriesSearch)
	m, err := turnModel(context.Background(), alias, true, vertexGemini3)
	if err != nil {
		t.Fatal(err)
	}
	for call := range 2 {
		var last error
		for _, err := range m.GenerateContent(context.Background(), loopRequest(alias), false) {
			last = err
		}
		var apiErr genai.APIError
		if !errors.As(last, &apiErr) || apiErr.Code != http.StatusForbidden {
			t.Errorf("call %d ended with %v, want the endpoint's 403", call, last)
		}
	}
	if kinds, want := requestKinds(t, requests()), []map[string]int{with, with}; !sameKinds(kinds, want) {
		t.Errorf("the endpoint received tool kinds %v, want %v", kinds, want)
	}
	if strings.Contains(stderr.String(), coreagentwire.WebSearchRefusedLogLine) {
		t.Errorf("stderr has the refused-search line: %q", stderr.String())
	}
}

// scriptedLLM answers each request from answer and records whether the
// request carried Google Search.
type scriptedLLM struct {
	mu     sync.Mutex
	search []bool
	answer func(search bool) iter.Seq2[*adkmodel.LLMResponse, error]
}

func (m *scriptedLLM) Name() string { return "model-default" }

func (m *scriptedLLM) Capabilities() adkmodel.Capabilities { return adkmodel.Capabilities{} }

func (m *scriptedLLM) GenerateContent(_ context.Context, req *adkmodel.LLMRequest, _ bool) iter.Seq2[*adkmodel.LLMResponse, error] {
	search := false
	if req.Config != nil {
		for _, tl := range req.Config.Tools {
			search = search || (tl != nil && tl.GoogleSearch != nil)
		}
	}
	m.mu.Lock()
	m.search = append(m.search, search)
	m.mu.Unlock()
	return m.answer(search)
}

// TestARefusalIsNotSentAgainAfterContentOrAfterTheTurnEnded: a bad request
// status that comes after the call yielded something, or after the turn's
// context ended, reaches the caller as it is: there is no second send, the
// search stays on, and no line is written.
func TestARefusalIsNotSentAgainAfterContentOrAfterTheTurnEnded(t *testing.T) {
	refusal := genai.APIError{Code: http.StatusBadRequest}
	for _, c := range []struct {
		name      string
		cancelled bool
		answer    func(search bool) iter.Seq2[*adkmodel.LLMResponse, error]
		wantResps int
	}{
		{"after content", false, func(bool) iter.Seq2[*adkmodel.LLMResponse, error] {
			return func(yield func(*adkmodel.LLMResponse, error) bool) {
				if yield(&adkmodel.LLMResponse{Content: genai.NewContentFromText("part", genai.RoleModel), Partial: true}, nil) {
					yield(nil, refusal)
				}
			}
		}, 1},
		{"after the turn's context ended", true, func(bool) iter.Seq2[*adkmodel.LLMResponse, error] {
			return func(yield func(*adkmodel.LLMResponse, error) bool) { yield(nil, refusal) }
		}, 0},
	} {
		t.Run(c.name, func(t *testing.T) {
			stderr := captureRefusalLog(t)
			inner := &scriptedLLM{answer: c.answer}
			m := aliasSearch{LLM: inner, refused: new(atomic.Bool)}
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			if c.cancelled {
				cancel()
			}
			resps := 0
			var last error
			for resp, err := range m.GenerateContent(ctx, loopRequest("model-default"), true) {
				if resp != nil {
					resps++
				}
				last = err
			}
			if !refusedRequest(last) || resps != c.wantResps {
				t.Errorf("the call yielded %d responses and ended with %v, want %d and the refusal", resps, last, c.wantResps)
			}
			inner.mu.Lock()
			defer inner.mu.Unlock()
			if want := []bool{true}; !slices.Equal(inner.search, want) {
				t.Errorf("the requests carried search %v, want %v: no second send", inner.search, want)
			}
			if m.refused.Load() {
				t.Error("the search is off for the rest of the turn, want it on")
			}
			if stderr.Len() != 0 {
				t.Errorf("stderr has %q, want nothing", stderr.String())
			}
		})
	}
}
