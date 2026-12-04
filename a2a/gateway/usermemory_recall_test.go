package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/memory"
	"github.com/gke-labs/kube-agents/a2a/usermemory"
)

// fakeHindsight is hindsight-api's recall endpoint: it records each recall
// and answers the standing query and the topical one from their own lists.
type fakeHindsight struct {
	srv *httptest.Server

	mu       sync.Mutex
	recalls  []hindsightRecallBody
	standing []memory.HindsightRecallResult
	topical  []memory.HindsightRecallResult
	delay    time.Duration
	status   int
}

type hindsightRecallBody struct {
	Path      string
	Query     string   `json:"query"`
	Tags      []string `json:"tags"`
	TagsMatch string   `json:"tags_match"`
	Budget    string   `json:"budget"`
	MaxTokens int      `json:"max_tokens"`
}

func newFakeHindsight(t *testing.T) *fakeHindsight {
	t.Helper()
	f := &fakeHindsight{}
	f.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		var body hindsightRecallBody
		_ = json.NewDecoder(req.Body).Decode(&body)
		body.Path = req.URL.Path
		f.mu.Lock()
		f.recalls = append(f.recalls, body)
		delay, status := f.delay, f.status
		res := f.topical
		if body.Query == userMemoryStandingQuery {
			res = f.standing
		}
		f.mu.Unlock()
		if delay > 0 {
			select {
			case <-time.After(delay):
			case <-req.Context().Done():
				return
			}
		}
		if status != 0 {
			w.WriteHeader(status)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"results": res})
	}))
	t.Cleanup(f.srv.Close)
	return f
}

func (f *fakeHindsight) calls() []hindsightRecallBody {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]hindsightRecallBody(nil), f.recalls...)
}

// memoryRig is a session-route rig with recall on against f.
func memoryRig(t *testing.T, f *fakeHindsight, timeout time.Duration, tweak func(*Config)) (*rig, *fakeSpawner) {
	t.Helper()
	return startRigWithSpawnerCap(t, RouteSession, 0, func(c *Config) {
		c.UserMemoryRecall = true
		c.HindsightAPIURL = f.srv.URL
		c.UserMemoryRecallTimeout = timeout
		if tweak != nil {
			tweak(c)
		}
	})
}

func sessionSubmission(t *testing.T, r *rig, spawn *fakeSpawner, n int) *lib.Envelope {
	t.Helper()
	waitFor(t, "spawn", func() bool { return len(spawn.calls()) >= n })
	return r.awaitTask(t, spawn.calls()[n-1].Session)
}

func userMemoryOf(t *testing.T, env *lib.Envelope) (lib.UserMemory, bool) {
	t.Helper()
	um, found, err := lib.UserMemoryOf(messageParts(t, env))
	if err != nil {
		t.Fatalf("userMemory part: %v", err)
	}
	return um, found
}

func submissionText(t *testing.T, env *lib.Envelope) string {
	t.Helper()
	var b strings.Builder
	for _, p := range messageParts(t, env) {
		if p.Kind == "text" {
			b.WriteString(p.Text)
		}
	}
	return b.String()
}

// A verified person in a DM gets their own notes and the team's, recalled
// under their personal tag and the shared one, on a data part beside the
// text: the notes never enter the user's text.
func TestADirectMessageCarriesThePersonsRecalledMemory(t *testing.T) {
	t.Parallel()
	f := newFakeHindsight(t)
	r, spawn := memoryRig(t, f, 2*time.Second, nil)
	tag := usermemory.UserTag(r.g.ps.Hash("test:bnaylor"))
	f.standing = []memory.HindsightRecallResult{{ID: "aaaaaaaaaaaa", Text: "Prefers terse answers.", Tags: []string{tag}, MentionedAt: "2026-11-30T10:00:00Z"}}
	f.topical = []memory.HindsightRecallResult{
		{ID: "bbbbbbbbbbbb", Text: "Prod runs in us-east4.", Tags: []string{usermemory.SharedTag}},
		{ID: "aaaaaaaaaaaa", Text: "Prefers terse answers.", Tags: []string{tag}},
	}
	r.adapter.inbox <- InboundMessage{Conversation: "discord:dm-1", Kind: "dm", AuthorID: "1001", MessageID: "m-1", Text: "how is prod?"}
	origin := sessionSubmission(t, r, spawn, 1)

	um, found := userMemoryOf(t, origin)
	if !found {
		t.Fatal("no userMemory part on an attributed turn")
	}
	if um.Status != lib.UserMemoryFound || um.Scope != lib.UserMemoryScopePersonal {
		t.Fatalf("part = %+v, want found / personal+shared", um)
	}
	want := []lib.UserMemoryItem{
		{ID: "aaaaaaaa", Scope: lib.UserMemoryItemYou, Saved: "2026-11-30", Standing: true, Text: "Prefers terse answers."},
		{ID: "bbbbbbbb", Scope: lib.UserMemoryItemTeam, Text: "Prod runs in us-east4."},
	}
	if !reflect.DeepEqual(um.Items, want) {
		t.Fatalf("items = %+v, want %+v (standing first, deduplicated)", um.Items, want)
	}
	if txt := submissionText(t, origin); strings.Contains(txt, "terse") || strings.Contains(txt, "us-east4") {
		t.Fatalf("recalled notes leaked into the text: %q", txt)
	}
	calls := f.calls()
	if len(calls) != 2 {
		t.Fatalf("recalls = %d, want standing and topical", len(calls))
	}
	for _, c := range calls {
		if !reflect.DeepEqual(c.Tags, []string{tag, usermemory.SharedTag}) || c.Path != "/v1/default/banks/"+userMemoryBank+"/memories/recall" {
			t.Fatalf("recall %+v: want the personal and shared tags on the conversational bank", c)
		}
		if c.TagsMatch != "any_strict" || c.Budget != "low" {
			t.Fatalf("recall %+v: want any_strict at budget low", c)
		}
	}
}

// A group space reads the team's notes only: no personal tag is ever sent,
// and a personal note the bank returns anyway is dropped.
func TestAGroupSpaceRecallsSharedMemoryOnly(t *testing.T) {
	t.Parallel()
	f := newFakeHindsight(t)
	r, spawn := memoryRig(t, f, 2*time.Second, nil)
	tag := usermemory.UserTag(r.g.ps.Hash("test:bnaylor"))
	f.topical = []memory.HindsightRecallResult{
		{ID: "p1", Text: "a personal note", Tags: []string{tag}},
		{ID: "s1", Text: "Prod runs in us-east4.", Tags: []string{usermemory.SharedTag}},
	}
	r.adapter.inbox <- InboundMessage{Conversation: "discord:g1/thread-mem", Kind: "group", AuthorID: "1001", MessageID: "m-1", Text: "how is prod?"}
	origin := sessionSubmission(t, r, spawn, 1)
	um, found := userMemoryOf(t, origin)
	if !found || um.Scope != lib.UserMemoryScopeShared {
		t.Fatalf("part = %+v found %v, want shared scope", um, found)
	}
	if len(um.Items) != 1 || um.Items[0].Text != "Prod runs in us-east4." {
		t.Fatalf("items = %+v, want the shared note alone", um.Items)
	}
	for _, c := range f.calls() {
		if !reflect.DeepEqual(c.Tags, []string{usermemory.SharedTag}) {
			t.Fatalf("a group recall sent tags %v", c.Tags)
		}
	}
}

// A recall past its deadline never holds the turn: the submission goes out
// at about the deadline, saying memory was unreachable.
func TestARecallPastItsDeadlineNeverHoldsTheTurn(t *testing.T) {
	t.Parallel()
	f := newFakeHindsight(t)
	f.delay = 10 * time.Second
	r, spawn := memoryRig(t, f, 300*time.Millisecond, nil)
	start := time.Now()
	r.adapter.inbox <- InboundMessage{Conversation: "discord:dm-slow", Kind: "dm", AuthorID: "1001", MessageID: "m-1", Text: "how is prod?"}
	origin := sessionSubmission(t, r, spawn, 1)
	if elapsed := time.Since(start); elapsed > 3*time.Second {
		t.Fatalf("the turn waited %s on a recall with a 300ms deadline", elapsed)
	}
	um, found := userMemoryOf(t, origin)
	if !found || um.Status != lib.UserMemoryUnreachable || len(um.Items) != 0 {
		t.Fatalf("part = %+v found %v, want unreachable with no items", um, found)
	}
}

// A recall that fails says unreachable, never "nothing matched".
func TestAFailedRecallSaysUnreachable(t *testing.T) {
	t.Parallel()
	f := newFakeHindsight(t)
	f.status = http.StatusInternalServerError
	r, spawn := memoryRig(t, f, 2*time.Second, nil)
	r.adapter.inbox <- InboundMessage{Conversation: "discord:dm-down", Kind: "dm", AuthorID: "1001", MessageID: "m-1", Text: "how is prod?"}
	um, found := userMemoryOf(t, sessionSubmission(t, r, spawn, 1))
	if !found || um.Status != lib.UserMemoryUnreachable {
		t.Fatalf("part = %+v found %v, want unreachable", um, found)
	}
}

// Nothing in the bank says no_match.
func TestAnEmptyRecallSaysNoMatch(t *testing.T) {
	t.Parallel()
	f := newFakeHindsight(t)
	r, spawn := memoryRig(t, f, 2*time.Second, nil)
	r.adapter.inbox <- InboundMessage{Conversation: "discord:dm-empty", Kind: "dm", AuthorID: "1001", MessageID: "m-1", Text: "how is prod?"}
	um, found := userMemoryOf(t, sessionSubmission(t, r, spawn, 1))
	if !found || um.Status != lib.UserMemoryNoMatch {
		t.Fatalf("part = %+v found %v, want no_match", um, found)
	}
}

// With the flag off, or on an install with no Hindsight, a turn carries no
// part and nothing calls Hindsight.
func TestRecallStaysOffWithoutTheFlagOrHindsight(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name  string
		tweak func(*Config)
	}{
		{"flag off", func(c *Config) { c.UserMemoryRecall = false }},
		{"no Hindsight URL", func(c *Config) { c.HindsightAPIURL = "" }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			f := newFakeHindsight(t)
			r, spawn := memoryRig(t, f, 2*time.Second, tc.tweak)
			r.adapter.inbox <- InboundMessage{Conversation: "discord:dm-off", Kind: "dm", AuthorID: "1001", MessageID: "m-1", Text: "how is prod?"}
			if _, found := userMemoryOf(t, sessionSubmission(t, r, spawn, 1)); found {
				t.Fatal("a userMemory part with recall off")
			}
			if n := len(f.calls()); n != 0 {
				t.Fatalf("%d recalls with recall off", n)
			}
		})
	}
}

// The standing profile goes once to a live incarnation: a turn on a pod
// that already has it runs the topical recall alone, and a turn on a pod
// that doesn't runs both and marks the pod as having it.
func TestTheStandingProfileGoesOncePerIncarnation(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name         string
		standingFor  string
		wantStanding int
	}{
		{"a pod that has it", "chat-heron-mem", 0},
		{"a pod that doesn't", "", 1},
		{"a pod after another incarnation had it", "chat-older", 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			f := newFakeHindsight(t)
			r, spawn := memoryRig(t, f, 2*time.Second, func(c *Config) { c.SessionReuse = true })
			ctx := context.Background()
			pod := "chat-heron-mem"
			rec := &SessionRecord{Key: "discord:dm-reuse", ContextID: "ctx-mem", Kind: "dm",
				Addressee: pod, BusSession: pod, PodName: pod, PodReuse: true, SessionRouted: true, Profile: "chat",
				MemoryStandingFor: tc.standingFor}
			if err := r.g.reg.Put(ctx, rec); err != nil {
				t.Fatal(err)
			}
			spawn.setReusable(pod)
			r.adapter.inbox <- InboundMessage{Conversation: rec.Key, Kind: "dm", AuthorID: "1001", MessageID: "m-1", Text: "how is prod?"}
			origin := r.awaitTask(t, pod)
			if n := len(spawn.calls()); n != 0 {
				t.Fatalf("the turn spawned %d pods; it should reuse %s", n, pod)
			}
			if _, found := userMemoryOf(t, origin); !found {
				t.Fatal("no userMemory part")
			}
			standing := 0
			for _, c := range f.calls() {
				if c.Query == userMemoryStandingQuery {
					standing++
				}
			}
			if standing != tc.wantStanding {
				t.Fatalf("standing recalls = %d, want %d", standing, tc.wantStanding)
			}
			waitFor(t, "the record marks the pod", func() bool {
				got, err := r.g.reg.Get(ctx, rec.Key)
				return err == nil && got.MemoryStandingFor == pod
			})
		})
	}
}

func TestBuildUserMemoryCutsWholeItemsAtTheCaps(t *testing.T) {
	scope := usermemory.Scope{State: usermemory.StateAttributed, UserTag: "user:x"}
	var res []memory.HindsightRecallResult
	for i := 0; i < 3; i++ {
		res = append(res, memory.HindsightRecallResult{ID: string(rune('a'+i)) + "-id", Text: strings.Repeat("x", lib.UserMemoryTextCap/2), Tags: []string{"user:x"}})
	}
	um, outcome := buildUserMemory(scope, nil, res, nil, false)
	if outcome != recallOutcomeFound || len(um.Items) != 2 {
		t.Fatalf("outcome %s, %d items; want two whole items under the text cap", outcome, len(um.Items))
	}
	if err := um.Validate(); err != nil {
		t.Fatal(err)
	}
}

func TestBuildUserMemoryOutcomes(t *testing.T) {
	scope := usermemory.Scope{State: usermemory.StateSharedSpace}
	shared := []memory.HindsightRecallResult{{ID: "s", Text: "t", Tags: []string{usermemory.SharedTag}}}
	for _, tc := range []struct {
		name     string
		topical  []memory.HindsightRecallResult
		errs     []error
		timedOut bool
		status   string
		outcome  string
	}{
		{"found", shared, nil, false, lib.UserMemoryFound, recallOutcomeFound},
		{"found despite one failed query", shared, []error{errors.New("boom")}, false, lib.UserMemoryFound, recallOutcomeFound},
		{"no match", nil, nil, false, lib.UserMemoryNoMatch, recallOutcomeNoMatch},
		{"an error", nil, []error{errors.New("boom")}, false, lib.UserMemoryUnreachable, recallOutcomeError},
		{"a deadline error", nil, []error{context.DeadlineExceeded}, false, lib.UserMemoryUnreachable, recallOutcomeTimeout},
		{"timed out", nil, nil, true, lib.UserMemoryUnreachable, recallOutcomeTimeout},
		{"an untagged note only", []memory.HindsightRecallResult{{ID: "u", Text: "t"}}, nil, false, lib.UserMemoryNoMatch, recallOutcomeNoMatch},
	} {
		t.Run(tc.name, func(t *testing.T) {
			um, outcome := buildUserMemory(scope, nil, tc.topical, tc.errs, tc.timedOut)
			if um.Status != tc.status || outcome != tc.outcome {
				t.Fatalf("status %s outcome %s, want %s %s", um.Status, outcome, tc.status, tc.outcome)
			}
			if err := um.Validate(); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestParseUserMemoryRecallTimeout(t *testing.T) {
	for _, tc := range []struct {
		raw     string
		want    time.Duration
		invalid bool
	}{
		{"", defaultUserMemoryRecallTimeout, false},
		{"1500ms", 1500 * time.Millisecond, false},
		{" 2s ", 2 * time.Second, false},
		{"soon", defaultUserMemoryRecallTimeout, true},
		{"0s", defaultUserMemoryRecallTimeout, true},
		{"-1s", defaultUserMemoryRecallTimeout, true},
		{"11s", defaultUserMemoryRecallTimeout, true},
	} {
		got, err := parseUserMemoryRecallTimeout(tc.raw)
		if got != tc.want || (err != nil) != tc.invalid {
			t.Errorf("%q = %s err %v, want %s invalid %v", tc.raw, got, err, tc.want, tc.invalid)
		}
	}
}

// errRecaller fails every recall with err.
type errRecaller struct{ err error }

func (e errRecaller) RecallScoped(context.Context, string, memory.RecallQuery) ([]memory.HindsightRecallResult, error) {
	return nil, e.err
}

// A failed recall's log line never carries the error's text: the Hindsight
// client folds the response body into its error, and that body can echo
// the person's message or a note.
func TestAFailedRecallLogsNoErrorText(t *testing.T) {
	logs := &lockedBuffer{}
	g := &Gateway{
		cfg:        &Config{UserMemoryRecallTimeout: time.Second},
		log:        slog.New(slog.NewTextHandler(logs, nil)),
		ps:         NewPseudonymizer([]byte("test-salt")),
		userMemory: errRecaller{errors.New("hindsight POST /memories/recall returned 500: canary-note-text")},
	}
	authority := Authority{
		Requester: AuthorityRequester{Principal: "hmac:0123456789abcdef0123456789abcdef", Backend: "discord", VerifiedBy: "discord-principal-map"},
		Audience:  AuthorityAudience{Conversation: "discord:dm-1", Kind: "dm"},
	}
	r := g.startUserMemoryRecall(context.Background(), &SessionRecord{}, authority, TaskRequester{Backend: "discord", Subject: "s"}, "canary-message-text")
	if r == nil {
		t.Fatal("no recall started for an attributed turn")
	}
	part, _, ok := g.joinUserMemoryRecall(r, "")
	if !ok {
		t.Fatal("no part")
	}
	um, _, err := lib.UserMemoryOf([]lib.Part{part})
	if err != nil || um.Status != lib.UserMemoryUnreachable {
		t.Fatalf("part = %+v err %v, want unreachable", um, err)
	}
	if out := logs.String(); !strings.Contains(out, "outcome=error") || strings.Contains(out, "canary") {
		t.Fatalf("log = %q: want the outcome and no error or message text", out)
	}
}
