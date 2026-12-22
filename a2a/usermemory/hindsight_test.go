package usermemory

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/memory"
)

const goldenHindsightBankConfig = "testdata/hindsight_bank_config.json"

type fakeHindsightDoc struct {
	ID, Content, Timestamp string
	Tags                   []string
	Metadata               map[string]string
}

type fakeHindsightServer struct {
	mu                       sync.Mutex
	bankExists               bool
	retainDefault            string
	strategies               map[string]any
	docs                     map[string]fakeHindsightDoc
	httpRequests             int
	patchCount               int
	extraRecallHits          []memory.HindsightRecallResult
	failMemoriesNotFoundOnce bool
}

func newFakeHindsightServer(t *testing.T) (*fakeHindsightServer, *memory.HindsightClient) {
	t.Helper()
	f := &fakeHindsightServer{docs: map[string]fakeHindsightDoc{}}
	srv := httptest.NewServer(http.HandlerFunc(f.serveHTTP))
	t.Cleanup(srv.Close)
	return f, memory.NewHindsightClient(srv.URL, DefaultHindsightBankID)
}

func (f *fakeHindsightServer) serveHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.httpRequests++

	prefix := "/v1/default/banks/" + DefaultHindsightBankID
	if !strings.HasPrefix(r.URL.Path, prefix) {
		http.Error(w, "wrong bank", http.StatusNotFound)
		return
	}
	sub := strings.TrimPrefix(r.URL.Path, prefix)
	w.Header().Set("Content-Type", "application/json")

	switch {
	case r.Method == http.MethodPut && sub == "":
		f.bankExists = true
		_, _ = w.Write([]byte(`{}`))
	case r.Method == http.MethodGet && sub == "/config":
		if !f.bankExists {
			http.Error(w, "bank not found", http.StatusNotFound)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"bank_id": DefaultHindsightBankID,
			"config":  map[string]any{"retain_strategies": f.strategies, "retain_default_strategy": f.retainDefault},
		})
	case r.Method == http.MethodPatch && sub == "/config":
		if !f.bankExists {
			http.Error(w, "bank not found", http.StatusNotFound)
			return
		}
		var body struct {
			Updates struct {
				RetainStrategies      map[string]any `json:"retain_strategies"`
				RetainDefaultStrategy string         `json:"retain_default_strategy"`
			} `json:"updates"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		f.strategies, f.retainDefault = body.Updates.RetainStrategies, body.Updates.RetainDefaultStrategy
		f.patchCount++
		_, _ = w.Write([]byte(`{}`))
	case r.Method == http.MethodPost && sub == "/memories":
		if f.failMemoriesNotFoundOnce {
			f.failMemoriesNotFoundOnce, f.bankExists = false, false
			http.Error(w, "bank not found", http.StatusNotFound)
			return
		}
		var body struct {
			Items []struct {
				Content    string            `json:"content"`
				DocumentID string            `json:"document_id"`
				Tags       []string          `json:"tags"`
				Metadata   map[string]string `json:"metadata"`
				Timestamp  string            `json:"timestamp"`
			} `json:"items"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		f.bankExists = true
		for _, it := range body.Items {
			f.docs[it.DocumentID] = fakeHindsightDoc{
				ID: it.DocumentID, Content: it.Content, Tags: slices.Clone(it.Tags), Metadata: it.Metadata, Timestamp: it.Timestamp,
			}
		}
		_, _ = w.Write([]byte(`{}`))
	case r.Method == http.MethodGet && sub == "/documents":
		if !f.bankExists {
			http.Error(w, "bank not found", http.StatusNotFound)
			return
		}
		wantTags := r.URL.Query()["tags"]
		var items []memory.HindsightDocument
		for _, doc := range f.docs {
			if matchesAnyStrict(doc.Tags, wantTags) {
				items = append(items, memory.HindsightDocument{
					ID: doc.ID, Tags: slices.Clone(doc.Tags), TextLength: len(doc.Content), DocumentMetadata: doc.Metadata,
				})
			}
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"items": items})
	case r.Method == http.MethodDelete && strings.HasPrefix(sub, "/documents/"):
		docID, err := url.PathUnescape(strings.TrimPrefix(sub, "/documents/"))
		if err != nil {
			docID = strings.TrimPrefix(sub, "/documents/")
		}
		if _, ok := f.docs[docID]; !ok {
			http.Error(w, "document not found", http.StatusNotFound)
			return
		}
		delete(f.docs, docID)
		_, _ = w.Write([]byte(`{}`))
	case r.Method == http.MethodPost && sub == "/memories/recall":
		if !f.bankExists {
			http.Error(w, "bank not found", http.StatusNotFound)
			return
		}
		var body struct {
			Query string   `json:"query"`
			Tags  []string `json:"tags"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		var results []memory.HindsightRecallResult
		for _, doc := range f.docs {
			if matchesAnyStrict(doc.Tags, body.Tags) {
				results = append(results, memory.HindsightRecallResult{
					ID: doc.ID, DocumentID: doc.ID, Text: doc.Content, Tags: slices.Clone(doc.Tags), MentionedAt: doc.Timestamp,
				})
			}
		}
		results = append(results, f.extraRecallHits...)
		_ = json.NewEncoder(w).Encode(map[string]any{"results": results})
	default:
		http.Error(w, "not found", http.StatusNotFound)
	}
}

func matchesAnyStrict(docTags, wantTags []string) bool {
	if len(docTags) == 0 || len(wantTags) == 0 {
		return false
	}
	for _, w := range wantTags {
		if slices.Contains(docTags, w) {
			return true
		}
	}
	return false
}

func runStoreContractTests(t *testing.T, newStore func(t *testing.T, clock func() time.Time, maxNotes, maxNoteBytes int) Store) {
	t.Helper()
	ctx := context.Background()
	alice, bob := attributedScope("eval:eval-user-a"), attributedScope("eval:eval-user-b")
	group := Scope{State: StateSharedSpace, Reason: ReasonGroup}

	t.Run("crud, idempotency, isolation, and shared scope", func(t *testing.T) {
		now := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
		store := newStore(t, func() time.Time { return now }, DefaultMaxNotesPerUser, DefaultMaxNoteBytes)

		if res, err := store.Recall(ctx, alice, "cluster"); err != nil || len(res.Notes) != 0 {
			t.Fatalf("empty Recall = (%+v, %v), want empty", res, err)
		}
		nA1, err := store.Remember(ctx, alice, NoteScopePersonal, "  My primary cluster is alpha-north-9.  ")
		if err != nil {
			t.Fatal(err)
		}
		now = now.Add(time.Minute)
		nA2, err := store.Remember(ctx, alice, NoteScopePersonal, "Prefer concise tables.")
		if err != nil {
			t.Fatal(err)
		}
		now = now.Add(time.Minute)
		if _, err := store.Remember(ctx, bob, NoteScopePersonal, "My primary cluster is beta-south-3."); err != nil {
			t.Fatal(err)
		}
		nBSame, err := store.Remember(ctx, bob, NoteScopePersonal, "Prefer concise tables.")
		if err != nil {
			t.Fatal(err)
		}

		// Idempotent upsert preserves CreatedAt and updates UpdatedAt.
		now = now.Add(time.Minute)
		if again, err := store.Remember(ctx, alice, NoteScopePersonal, "My primary cluster is alpha-north-9."); err != nil || again.ID != nA1.ID || !again.CreatedAt.Equal(nA1.CreatedAt) || !again.UpdatedAt.Equal(now) {
			t.Fatalf("upsert = (%+v, %v), first=%+v now=%v", again, err, nA1, now)
		}
		sharedNote, err := store.Remember(ctx, alice, NoteScopeShared, "Release freeze on Fridays.")
		if err != nil || sharedNote.Scope != NoteScopeShared {
			t.Fatalf("Remember shared = (%+v, %v)", sharedNote, err)
		}

		// Recall (query + empty query) isolates Alice and Bob while sharing shared notes.
		for _, q := range []string{"alpha-north-9", "", "   "} {
			res, err := store.Recall(ctx, alice, q)
			if err != nil || res.State != StateAttributed || len(res.Notes) != 3 {
				t.Fatalf("alice Recall(%q) = (%+v, %v), want 3", q, res, err)
			}
			for _, n := range res.Notes {
				if strings.Contains(n.Text, "beta-south-3") {
					t.Fatalf("alice Recall(%q) leaked bob's note", q)
				}
			}
		}
		if res, err := store.Recall(ctx, group, ""); err != nil || len(res.Notes) != 1 || res.Notes[0].Scope != NoteScopeShared {
			t.Fatalf("group Recall('') = (%+v, %v), want shared", res, err)
		}

		// ListScoped + ForgetScoped + ForgetAll preserve cross-user and shared isolation.
		if got, err := store.ListScoped(ctx, alice, NoteScopePersonal); err != nil || len(got) != 2 {
			t.Fatalf("ListScoped(personal) = (%+v, %v), want 2", got, err)
		}
		if got, err := store.ListScoped(ctx, group, NoteScopeShared); err != nil || len(got) != 1 {
			t.Fatalf("ListScoped(shared) = (%+v, %v), want 1", got, err)
		}
		if n, err := store.ForgetScoped(ctx, bob, NoteScopePersonal, nBSame.ID); err != nil || n != 1 {
			t.Fatalf("bob ForgetScoped = (%d, %v), want 1", n, err)
		}
		if err := store.ForgetAll(ctx, bob); err != nil {
			t.Fatal(err)
		}
		if got, err := store.List(ctx, bob); err != nil || len(got) != 0 {
			t.Fatalf("bob List after ForgetAll = (%+v, %v)", got, err)
		}
		if got, err := store.List(ctx, alice); err != nil || len(got) != 2 {
			t.Fatalf("alice List after bob ForgetAll = (%+v, %v), want 2", got, err)
		}
		if n, err := store.ForgetScoped(ctx, group, NoteScopeShared, sharedNote.ID); err != nil || n != 1 {
			t.Fatalf("ForgetScoped shared = (%d, %v), want 1", n, err)
		}
		if n, err := store.Forget(ctx, alice, "ALPHA-NORTH-9"); err != nil || n != 1 {
			t.Fatalf("alice Forget substring = (%d, %v), want 1", n, err)
		}
		if got, err := store.List(ctx, alice); err != nil || len(got) != 1 || got[0].ID != nA2.ID {
			t.Fatalf("alice List = (%+v, %v), want [%s]", got, err, nA2.ID)
		}
	})

	t.Run("fail closed scopes and bounds", func(t *testing.T) {
		store := newStore(t, func() time.Time { return time.Now().UTC() }, 2, 32)
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, "alice private"); err != nil {
			t.Fatal(err)
		}
		if _, err := store.Remember(ctx, alice, NoteScopeShared, "shared fact"); err != nil {
			t.Fatal(err)
		}
		for _, s := range []Scope{
			{State: StateSharedSpace, Reason: ReasonGroup, UserTag: alice.UserTag},
			{State: StateUnattributable, Reason: ReasonSharedCredential, UserTag: alice.UserTag},
			{State: StateUnattended, Reason: ReasonNoPerson},
		} {
			if _, err := store.Remember(ctx, s, NoteScopePersonal, "x"); !errors.Is(err, ErrPersonalUnavailable) {
				t.Errorf("%s Remember personal = %v", s.State, err)
			}
			if _, err := store.List(ctx, s); !errors.Is(err, ErrPersonalUnavailable) {
				t.Errorf("%s List = %v", s.State, err)
			}
			if _, err := store.Forget(ctx, s, "x"); !errors.Is(err, ErrPersonalUnavailable) {
				t.Errorf("%s Forget = %v", s.State, err)
			}
			if err := store.ForgetAll(ctx, s); !errors.Is(err, ErrPersonalUnavailable) {
				t.Errorf("%s ForgetAll = %v", s.State, err)
			}
			if res, err := store.Recall(ctx, s, "fact"); err != nil || len(res.Notes) != 1 || res.Notes[0].Scope != NoteScopeShared {
				t.Errorf("%s Recall = (%+v, %v), want shared", s.State, res, err)
			}
		}
		for _, s := range []Scope{{State: StateWake, Reason: ReasonNoPerson}, {State: StateProfileChild, Reason: ReasonNoPerson}, {}} {
			if res, err := store.Recall(ctx, s, "fact"); err != nil || len(res.Notes) != 0 {
				t.Errorf("%s Recall = (%+v, %v), want empty", s.State, res, err)
			}
			if _, err := store.Remember(ctx, s, NoteScopeShared, "x"); !errors.Is(err, ErrSharedUnavailable) {
				t.Errorf("%s Remember shared = %v", s.State, err)
			}
			if _, err := store.ListScoped(ctx, s, NoteScopeShared); !errors.Is(err, ErrSharedUnavailable) {
				t.Errorf("%s ListScoped shared = %v", s.State, err)
			}
			if _, err := store.ForgetScoped(ctx, s, NoteScopeShared, "x"); !errors.Is(err, ErrSharedUnavailable) {
				t.Errorf("%s ForgetScoped shared = %v", s.State, err)
			}
		}
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, "   "); !errors.Is(err, ErrEmptyNote) {
			t.Errorf("blank note = %v", err)
		}
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, strings.Repeat("x", 33)); !errors.Is(err, ErrNoteTooLarge) {
			t.Errorf("oversized note = %v", err)
		}
		for _, badScope := range []NoteScope{"", NoteScope("global")} {
			if _, err := store.Remember(ctx, alice, badScope, "x"); !errors.Is(err, ErrInvalidScope) {
				t.Errorf("Remember(%q) = %v, want ErrInvalidScope", badScope, err)
			}
			if _, err := store.ListScoped(ctx, alice, badScope); !errors.Is(err, ErrInvalidScope) {
				t.Errorf("ListScoped(%q) = %v, want ErrInvalidScope", badScope, err)
			}
			if _, err := store.ForgetScoped(ctx, alice, badScope, "x"); !errors.Is(err, ErrInvalidScope) {
				t.Errorf("ForgetScoped(%q) = %v, want ErrInvalidScope", badScope, err)
			}
		}
		if _, err := store.Forget(ctx, alice, "  "); !errors.Is(err, ErrEmptyQuery) {
			t.Errorf("blank forget = %v", err)
		}
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, "second note"); err != nil {
			t.Fatal(err)
		}
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, "third hits cap"); !errors.Is(err, ErrNoteLimitReached) {
			t.Errorf("over cap = %v", err)
		}
	})
}

func TestStoreContract_KVStore(t *testing.T) {
	runStoreContractTests(t, func(t *testing.T, clock func() time.Time, maxNotes, maxNoteBytes int) Store {
		return NewKVStore(testKV(t), WithClock(clock), WithMaxNotes(maxNotes), WithMaxNoteBytes(maxNoteBytes))
	})
}

func TestStoreContract_HindsightStore(t *testing.T) {
	runStoreContractTests(t, func(t *testing.T, clock func() time.Time, maxNotes, maxNoteBytes int) Store {
		_, client := newFakeHindsightServer(t)
		s := NewHindsightStore(client)
		s.now, s.maxNotes, s.maxNoteBytes = clock, maxNotes, maxNoteBytes
		return s
	})
}

func TestHindsightStoreTagIsolationAnd404Recovery(t *testing.T) {
	fake, client := newFakeHindsightServer(t)
	store := NewHindsightStore(client)
	ctx := context.Background()
	alice, bob := attributedScope("eval:eval-user-a"), attributedScope("eval:eval-user-b")

	if _, err := store.Recall(ctx, Scope{State: StateWake, Reason: ReasonNoPerson}, "q"); err != nil || fake.httpRequests != 0 {
		t.Fatalf("wake Recall = %v, requests=%d, want 0", err, fake.httpRequests)
	}
	if _, err := NewHindsightStore(nil).List(ctx, alice); !errors.Is(err, ErrNilHindsightClient) {
		t.Fatalf("nil client List = %v, want ErrNilHindsightClient", err)
	}
	if _, err := store.Remember(ctx, alice, NoteScopePersonal, "alice cluster is prod-obsidian-419"); err != nil {
		t.Fatal(err)
	}
	if _, err := store.Remember(ctx, alice, NoteScopeShared, "shared cluster runbook"); err != nil {
		t.Fatal(err)
	}
	if !fake.bankExists || fake.retainDefault != hindsightStrategyPersonal || len(fake.strategies) != 3 {
		t.Fatalf("bank not provisioned: exists=%v default=%q strategies=%+v", fake.bankExists, fake.retainDefault, fake.strategies)
	}

	// Client-side tag filter drops foreign, untagged, and mixed hits.
	fake.mu.Lock()
	fake.extraRecallHits = []memory.HindsightRecallResult{
		{ID: "foreign", DocumentID: "um:u:bob:n-1", Text: "bob private", Tags: []string{bob.UserTag}},
		{ID: "untagged", DocumentID: "raw-1", Text: "untagged leak"},
		{ID: "mixed-users", DocumentID: "mix-1", Text: "mixed user", Tags: []string{alice.UserTag, bob.UserTag}},
		{ID: "mixed-scopes", DocumentID: "mix-2", Text: "mixed scope", Tags: []string{alice.UserTag, SharedTag}},
	}
	fake.mu.Unlock()
	if res, err := store.Recall(ctx, alice, "cluster"); err != nil || len(res.Notes) != 2 {
		t.Fatalf("alice Recall = (%+v, %v), want 2", res.Notes, err)
	}
	for _, s := range []Scope{{State: StateSharedSpace, Reason: ReasonGroup}, {State: StateUnattributable, Reason: ReasonSharedCredential}} {
		if got, err := store.Recall(ctx, s, "cluster"); err != nil || len(got.Notes) != 1 || got.Notes[0].Scope != NoteScopeShared {
			t.Fatalf("%s Recall = (%+v, %v), want shared", s.State, got.Notes, err)
		}
	}

	// External bank deletion (404 on ListDocumentsTagged and RetainItems) re-provisions cleanly.
	fake.mu.Lock()
	fake.bankExists = false
	fake.docs = map[string]fakeHindsightDoc{}
	fake.mu.Unlock()
	if res, err := store.Recall(ctx, alice, ""); err != nil || len(res.Notes) != 0 {
		t.Fatalf("Recall after bank delete = (%+v, %v), want empty", res, err)
	}
	if _, err := store.Remember(ctx, alice, NoteScopePersonal, "after list 404"); err != nil {
		t.Fatalf("Remember after list 404: %v", err)
	}
	fake.mu.Lock()
	fake.failMemoriesNotFoundOnce = true
	fake.mu.Unlock()
	if _, err := store.Remember(ctx, alice, NoteScopePersonal, "after retain 404"); err != nil {
		t.Fatalf("Remember after retain 404: %v", err)
	}
	if fake.patchCount != 3 {
		t.Fatalf("patchCount = %d, want 3 (initial + list 404 + retain 404)", fake.patchCount)
	}
}

func TestHindsightStoreEnsureBankRespectsConcurrentContextCancel(t *testing.T) {
	started := make(chan struct{}, 1)
	release := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/config") {
			select {
			case started <- struct{}{}:
			default:
			}
			select {
			case <-release:
			case <-r.Context().Done():
				return
			}
			http.Error(w, "bank not found", http.StatusNotFound)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{}`))
	}))
	t.Cleanup(srv.Close)

	store := NewHindsightStore(memory.NewHindsightClient(srv.URL, DefaultHindsightBankID))
	alice := attributedScope("eval:eval-user-a")

	firstDone := make(chan error, 1)
	go func() {
		_, err := store.Remember(context.Background(), alice, NoteScopePersonal, "first note")
		firstDone <- err
	}()
	select {
	case <-started:
	case <-time.After(3 * time.Second):
		t.Fatal("first Remember did not reach GET /config")
	}

	// Second concurrent caller must honor its own context deadline instead of
	// blocking on the first caller's in-flight EnsureBankConfig HTTP I/O.
	shortCtx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	start := time.Now()
	_, err := store.Remember(shortCtx, alice, NoteScopePersonal, "second note")
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("second Remember = %v, want context.DeadlineExceeded", err)
	}
	if elapsed := time.Since(start); elapsed > time.Second {
		t.Fatalf("second Remember blocked past its deadline: %v", elapsed)
	}

	close(release)
	if err := <-firstDone; err != nil {
		t.Fatalf("first Remember after release: %v", err)
	}
}

func TestHindsightBankConfigMatchesHermesProviderGolden(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile(goldenHindsightBankConfig)
	if err != nil {
		t.Fatal(err)
	}
	var golden struct {
		BankID     string `json:"bank_id"`
		TagsMatch  string `json:"tags_match"`
		Strategies struct {
			Personal   string `json:"personal"`
			Shared     string `json:"shared"`
			Checkpoint string `json:"checkpoint"`
		} `json:"strategies"`
		ExtractionMode   string         `json:"extraction_mode"`
		BankMission      string         `json:"bank_mission"`
		RetainStrategies map[string]any `json:"retain_strategies"`
	}
	if err := json.Unmarshal(raw, &golden); err != nil {
		t.Fatal(err)
	}
	if DefaultHindsightBankID != golden.BankID ||
		hindsightTagsMatchAnyStrict != golden.TagsMatch ||
		hindsightStrategyPersonal != golden.Strategies.Personal ||
		hindsightStrategyShared != golden.Strategies.Shared ||
		hindsightStrategyCheckpoint != golden.Strategies.Checkpoint ||
		hindsightExtractionModeChunks != golden.ExtractionMode ||
		hindsightBankMission != golden.BankMission ||
		!reflect.DeepEqual(hindsightRetainStrategies(), golden.RetainStrategies) {
		t.Fatalf("Go Hindsight bank config drifted from %s", goldenHindsightBankConfig)
	}
}
