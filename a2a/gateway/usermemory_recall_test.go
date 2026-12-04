package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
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
	errBody  string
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
		delay, status, errBody := f.delay, f.status, f.errBody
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
			_, _ = io.WriteString(w, errBody)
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

// An install that has never retained has no bank yet, and Hindsight answers
// a recall on a missing bank 404 with the bank's name. That is "nothing
// saved", not an outage: the part says no_match and the metric counts it so.
// A 404 that doesn't name a missing bank (a wrong URL) stays unreachable.
func TestARecallBeforeTheBankExistsSaysNoMatch(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name, body string
		want       string
	}{
		{"missing bank", `{"detail":"Bank 'kube-agents-memory' not found"}`, lib.UserMemoryNoMatch},
		{"wrong path", `{"detail":"Not Found"}`, lib.UserMemoryUnreachable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			f := newFakeHindsight(t)
			f.status, f.errBody = http.StatusNotFound, tc.body
			r, spawn := memoryRig(t, f, 2*time.Second, nil)
			r.adapter.inbox <- InboundMessage{Conversation: "discord:dm-nobank", Kind: "dm", AuthorID: "1001", MessageID: "m-1", Text: "how is prod?"}
			um, found := userMemoryOf(t, sessionSubmission(t, r, spawn, 1))
			if !found || um.Status != tc.want {
				t.Fatalf("part = %+v found %v, want %s", um, found, tc.want)
			}
		})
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

// sessionSubmissions are the task submissions on addressee's subject, oldest
// first, once there are n of them.
func sessionSubmissions(t *testing.T, r *rig, addressee string, n int) []*lib.Envelope {
	t.Helper()
	var got []*lib.Envelope
	waitFor(t, "task submissions on "+addressee, func() bool {
		got = got[:0]
		for _, e := range inSubjectEnvelopes(t, r.url, addressee) {
			if e.Kind == lib.KindMessage {
				got = append(got, e)
			}
		}
		return len(got) >= n
	})
	return got
}

func standingRecalls(f *fakeHindsight) int {
	n := 0
	for _, c := range f.calls() {
		if c.Query == userMemoryStandingQuery {
			n++
		}
	}
	return n
}

// The standing profile goes to a live incarnation until a turn carrying it
// completes there: the worker keeps only completed turns in its history, so
// a turn that failed or was stopped leaves the next turn to send it again.
func TestTheStandingProfileStaysOnlyOnceATurnCarryingItCompletes(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		end          lib.TaskState
		wantStanding int // standing recalls over both turns
	}{
		{lib.StateCompleted, 1},
		{lib.StateFailed, 2},
		{lib.StateCanceled, 2},
	} {
		t.Run(string(tc.end), func(t *testing.T) {
			t.Parallel()
			f := newFakeHindsight(t)
			r, spawn := memoryRig(t, f, 2*time.Second, func(c *Config) { c.SessionReuse = true })
			ctx := context.Background()
			pod := "chat-heron-mem"
			rec := &SessionRecord{Key: "discord:dm-reuse", ContextID: "ctx-mem", Kind: "dm",
				Addressee: pod, BusSession: pod, PodName: pod, PodReuse: true, SessionRouted: true, Profile: "chat"}
			if err := r.g.reg.Put(ctx, rec); err != nil {
				t.Fatal(err)
			}
			spawn.setReusable(pod)

			r.adapter.inbox <- InboundMessage{Conversation: rec.Key, Kind: "dm", AuthorID: "1001", MessageID: "m-1", Text: "how is prod?"}
			first := sessionSubmissions(t, r, pod, 1)[0]
			if standingRecalls(f) != 1 {
				t.Fatalf("standing recalls = %d on a pod without the profile, want 1", standingRecalls(f))
			}
			var pending *MemoryStandingMark
			waitFor(t, "the turn is marked as carrying the profile", func() bool {
				got, err := r.g.reg.Get(ctx, rec.Key)
				if err == nil && got.MemoryStandingPending != nil {
					pending = got.MemoryStandingPending
				}
				return pending != nil
			})
			if pending.Task != first.TaskID || !strings.HasPrefix(pending.For, pod+"|") {
				t.Fatalf("pending mark = %+v, want task %s on %s", pending, first.TaskID, pod)
			}
			if got, _ := r.g.reg.Get(ctx, rec.Key); got.MemoryStandingFor != "" {
				t.Fatalf("the pod is marked as holding the profile before the turn ended: %q", got.MemoryStandingFor)
			}

			if err := r.execFor(t, first, pod).PublishStatus(ctx, tc.end, true); err != nil {
				t.Fatal(err)
			}
			waitFor(t, "the end settles the mark", func() bool {
				got, err := r.g.reg.Get(ctx, rec.Key)
				return err == nil && got.MemoryStandingPending == nil && got.ActiveTask == nil
			})
			got, _ := r.g.reg.Get(ctx, rec.Key)
			if want := map[bool]string{true: pending.For, false: ""}[tc.end == lib.StateCompleted]; got.MemoryStandingFor != want {
				t.Fatalf("after a %s end MemoryStandingFor = %q, want %q", tc.end, got.MemoryStandingFor, want)
			}

			r.adapter.inbox <- InboundMessage{Conversation: rec.Key, Kind: "dm", AuthorID: "1001", MessageID: "m-2", Text: "and staging?"}
			sessionSubmissions(t, r, pod, 2)
			if n := len(spawn.calls()); n != 0 {
				t.Fatalf("the turns spawned %d pods; they should reuse %s", n, pod)
			}
			if got := standingRecalls(f); got != tc.wantStanding {
				t.Fatalf("standing recalls = %d, want %d", got, tc.wantStanding)
			}
		})
	}
}

// fnRecaller answers each query from fn.
type fnRecaller func(memory.RecallQuery) ([]memory.HindsightRecallResult, error)

func (f fnRecaller) RecallScoped(_ context.Context, _ string, q memory.RecallQuery) ([]memory.HindsightRecallResult, error) {
	return f(q)
}

func dmAuthority() (Authority, TaskRequester) {
	return Authority{
			Requester: AuthorityRequester{Principal: "hmac:0123456789abcdef0123456789abcdef", Backend: "discord", VerifiedBy: "discord-principal-map"},
			Audience:  AuthorityAudience{Conversation: "discord:dm-1", Kind: "dm"},
		},
		TaskRequester{Backend: "discord", Subject: "s"}
}

// The mark names the scope as well as the incarnation: a pod that was sent
// a shared-only profile (an unattributed turn) still gets the person's own
// once a turn is attributed, and a pod holding it under this scope doesn't.
func TestTheStandingMarkIsPerScope(t *testing.T) {
	authority, requester := dmAuthority()
	personal := usermemory.Classify(userMemoryTurn(authority, requester))
	if !personal.Personal() {
		t.Fatalf("scope %+v: want an attributed DM", personal)
	}
	shared := usermemory.Scope{State: usermemory.StateUnattributable, Reason: usermemory.ReasonNoPerson}
	g := &Gateway{cfg: &Config{UserMemoryRecallTimeout: time.Second}, log: slog.New(slog.DiscardHandler),
		userMemory: fnRecaller(func(memory.RecallQuery) ([]memory.HindsightRecallResult, error) { return nil, nil })}
	for _, tc := range []struct {
		name        string
		standingFor string
		want        bool
	}{
		{"held under this scope", memoryStandingKey("p", personal), false},
		{"held under the shared scope", memoryStandingKey("p", shared), true},
		{"held by another incarnation", memoryStandingKey("q", personal), true},
		{"not held", "", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := g.startUserMemoryRecall(context.Background(), &SessionRecord{PodName: "p", BusSession: "p", MemoryStandingFor: tc.standingFor}, authority, requester, "q")
			if r.standingRan != tc.want {
				t.Fatalf("standing query ran = %v, want %v", r.standingRan, tc.want)
			}
			<-r.done
		})
	}
}

// A standing query that failed sends nothing to hold: the turn still goes
// with its topical notes, and isn't marked as carrying the profile.
func TestAFailedStandingQueryIsNotMarkedSent(t *testing.T) {
	authority, requester := dmAuthority()
	tag := usermemory.Classify(userMemoryTurn(authority, requester)).UserTag
	g := &Gateway{cfg: &Config{UserMemoryRecallTimeout: time.Second}, log: slog.New(slog.DiscardHandler),
		userMemory: fnRecaller(func(q memory.RecallQuery) ([]memory.HindsightRecallResult, error) {
			if q.Query == userMemoryStandingQuery {
				return nil, errors.New("boom")
			}
			return []memory.HindsightRecallResult{{ID: "t1", Text: "Prod is in us-east4.", Tags: []string{tag}}}, nil
		})}
	r := g.startUserMemoryRecall(context.Background(), &SessionRecord{}, authority, requester, "how is prod?")
	part, standingSent, ok := g.joinUserMemoryRecall(r)
	if !ok || standingSent {
		t.Fatalf("ok %v standingSent %v: want a part, not marked sent", ok, standingSent)
	}
	if um, _, _ := lib.UserMemoryOf([]lib.Part{part}); um.Status != lib.UserMemoryFound || len(um.Items) != 1 {
		t.Fatalf("part = %+v: want the topical note", um)
	}
}

// Only the end of the turn that carried the profile settles the mark.
func TestSettleMemoryStanding(t *testing.T) {
	for _, tc := range []struct {
		task          string
		state         lib.TaskState
		wantFor       string
		wantPendingOK bool
	}{
		{"t1", lib.StateCompleted, "p|attributed|user:x", false},
		{"t1", lib.StateFailed, "", false},
		{"t2", lib.StateCompleted, "", true},
	} {
		rec := &SessionRecord{MemoryStandingPending: &MemoryStandingMark{Task: "t1", For: "p|attributed|user:x"}}
		rec.settleMemoryStanding(tc.task, tc.state)
		if rec.MemoryStandingFor != tc.wantFor || (rec.MemoryStandingPending != nil) != tc.wantPendingOK {
			t.Errorf("%s %s: for %q pending %+v", tc.task, tc.state, rec.MemoryStandingFor, rec.MemoryStandingPending)
		}
	}
}

func TestBuildUserMemoryCutsWholeItemsAtTheCaps(t *testing.T) {
	scope := usermemory.Scope{State: usermemory.StateAttributed, UserTag: "user:x"}
	// One note over the per-item cap, left out whole; then notes just under
	// it until the part's text cap.
	res := []memory.HindsightRecallResult{{ID: "big-id", Text: strings.Repeat("y", lib.UserMemoryItemTextCap+1), Tags: []string{"user:x"}}}
	for i := 0; i < 12; i++ {
		res = append(res, memory.HindsightRecallResult{ID: fmt.Sprintf("n%02d-id", i), Text: strings.Repeat("x", lib.UserMemoryItemTextCap), Tags: []string{"user:x"}})
	}
	um, outcome := buildUserMemory(scope, nil, res, nil, false)
	if want := lib.UserMemoryTextCap / lib.UserMemoryItemTextCap; outcome != recallOutcomeFound || len(um.Items) != want {
		t.Fatalf("outcome %s, %d items; want %d whole items under the text cap", outcome, len(um.Items), want)
	}
	for _, it := range um.Items {
		if strings.Contains(it.Text, "y") {
			t.Fatal("a note over the item cap went in")
		}
	}
	if err := um.Validate(); err != nil {
		t.Fatal(err)
	}
}

// A Hindsight id a reader couldn't write as it is gives way to the note's
// position.
func TestUserMemoryItemIDsAreSafeToWrite(t *testing.T) {
	used := map[string]bool{}
	for _, tc := range []struct{ in, want string }{
		{"0f3a9c1e-77aa", "0f3a9c1e"},
		{"a b>c]d", "n2"},
		{"", "n3"},
		{"0f3a9c1e-other", "n4"},
	} {
		n := len(used)
		if got := userMemoryItemID(memory.HindsightRecallResult{ID: tc.in}, n, used); got != tc.want {
			t.Errorf("userMemoryItemID(%q) = %q, want %q", tc.in, got, tc.want)
		}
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
	part, _, ok := g.joinUserMemoryRecall(r)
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

// A turn refused after its recall started (here, at the session cap) never
// joins it: the recall is counted as abandoned, not lost from the metric.
func TestARecallForARefusedTurnIsCountedAbandoned(t *testing.T) {
	t.Parallel()
	f := newFakeHindsight(t)
	r, spawn := memoryRig(t, f, 2*time.Second, func(c *Config) { c.MaxSessions = 1 })
	// A session-routed conversation whose pod can't take the turn: the
	// recall starts, then the fresh incarnation it needs is refused.
	rec := &SessionRecord{Key: "discord:dm-capped", ContextID: "ctx-capped", Kind: "dm",
		Addressee: "chat-old-mem", BusSession: "chat-old-mem", PodName: "chat-old-mem", SessionRouted: true, Profile: "chat"}
	if err := r.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	spawn.setLive(2)
	r.adapter.inbox <- InboundMessage{Conversation: rec.Key, Kind: "dm", AuthorID: "1001", MessageID: "m-1", Text: "how is prod?"}
	waitFor(t, "the queued notice", postedContaining(r, sessionQueuedNext))
	// At least once: the parked turn is tried again while it waits, and
	// each try's recall is abandoned the same way.
	waitFor(t, "the abandoned recall is counted", func() bool {
		return counterValue(t, r.g.metrics.userMemoryRecalls.WithLabelValues(recallOutcomeAbandoned)) >= 1
	})
	if n := len(spawn.calls()); n != 0 {
		t.Fatalf("spawned %d pods at the cap", n)
	}
}

// A Config built in code with recall on and no timeout gets the default
// deadline, not one every recall misses.
func TestAZeroRecallTimeoutMeansTheDefault(t *testing.T) {
	authority, requester := dmAuthority()
	g := &Gateway{cfg: &Config{}, log: slog.New(slog.DiscardHandler),
		userMemory: fnRecaller(func(memory.RecallQuery) ([]memory.HindsightRecallResult, error) {
			return []memory.HindsightRecallResult{{ID: "t1", Text: "Prod is in us-east4.", Tags: []string{usermemory.SharedTag}}}, nil
		})}
	r := g.startUserMemoryRecall(context.Background(), &SessionRecord{}, authority, requester, "how is prod?")
	if r.timeout != defaultUserMemoryRecallTimeout {
		t.Fatalf("timeout = %v, want the default %v", r.timeout, defaultUserMemoryRecallTimeout)
	}
	part, _, _ := g.joinUserMemoryRecall(r)
	if um, _, _ := lib.UserMemoryOf([]lib.Part{part}); um.Status != lib.UserMemoryFound {
		t.Fatalf("status %q, want found", um.Status)
	}
}

// Each recall logs which tags it reads by kind, never a person's tag: the
// audit line a live run reads to show a group turn asks for the team's
// notes alone.
func TestARecallLogsItsTagKindsNeverTheTag(t *testing.T) {
	authority, requester := dmAuthority()
	group := authority
	group.Audience = AuthorityAudience{Conversation: "discord:g1/thread-1", Kind: "group"}
	for _, tc := range []struct {
		name      string
		authority Authority
		want      string
	}{
		{"a direct message", authority, "tags=\"[personal shared]\""},
		{"a group", group, "tags=[shared]"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs := &lockedBuffer{}
			g := &Gateway{cfg: &Config{UserMemoryRecallTimeout: time.Second}, log: slog.New(slog.NewTextHandler(logs, nil)),
				userMemory: fnRecaller(func(memory.RecallQuery) ([]memory.HindsightRecallResult, error) { return nil, nil })}
			r := g.startUserMemoryRecall(context.Background(), &SessionRecord{Key: tc.authority.Audience.Conversation}, tc.authority, requester, "q")
			g.joinUserMemoryRecall(r)
			out := logs.String()
			if !strings.Contains(out, "msg=\"user memory recall\"") || !strings.Contains(out, tc.want) {
				t.Fatalf("log = %q, want the recall line with %s", out, tc.want)
			}
			if strings.Contains(out, usermemory.UserTagPrefix) {
				t.Fatalf("log = %q carries a person's tag", out)
			}
		})
	}
}
