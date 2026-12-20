package usermemory

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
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
	ID        string
	Content   string
	Tags      []string
	Strategy  string
	Metadata  map[string]string
	Timestamp string
}

type fakeHindsightServer struct {
	mu                       sync.Mutex
	bankExists               bool
	bankMission              string
	retainDefault            string
	strategies               map[string]any
	docs                     map[string]fakeHindsightDoc
	httpRequests             int
	patchCount               int
	extraRecallHits          []memory.HindsightRecallResult
	failMemoriesNotFoundOnce bool
	blockGetConfig           chan struct{}
	getConfigStarted         chan struct{}
}

func newFakeHindsightServer(t *testing.T) (*fakeHindsightServer, *memory.HindsightClient) {
	t.Helper()
	f := &fakeHindsightServer{
		docs: map[string]fakeHindsightDoc{},
	}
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
		http.Error(w, "wrong bank: "+r.URL.Path, http.StatusNotFound)
		return
	}
	sub := strings.TrimPrefix(r.URL.Path, prefix)
	w.Header().Set("Content-Type", "application/json")

	switch {
	case r.Method == http.MethodPut && sub == "":
		var body struct {
			Mission string `json:"mission"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		f.bankExists = true
		f.bankMission = body.Mission
		_, _ = w.Write([]byte(`{}`))
		return

	case r.Method == http.MethodGet && sub == "/config":
		if f.blockGetConfig != nil {
			started := f.getConfigStarted
			unblock := f.blockGetConfig
			f.mu.Unlock()
			if started != nil {
				select {
				case started <- struct{}{}:
				default:
				}
			}
			select {
			case <-unblock:
			case <-r.Context().Done():
				f.mu.Lock()
				return
			}
			f.mu.Lock()
		}
		if !f.bankExists {
			http.Error(w, "bank not found", http.StatusNotFound)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"bank_id": DefaultHindsightBankID,
			"config": map[string]any{
				"retain_strategies":       f.strategies,
				"retain_default_strategy": f.retainDefault,
			},
		})
		return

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
		f.strategies = body.Updates.RetainStrategies
		f.retainDefault = body.Updates.RetainDefaultStrategy
		f.patchCount++
		_, _ = w.Write([]byte(`{}`))
		return

	case r.Method == http.MethodPost && sub == "/memories":
		if f.failMemoriesNotFoundOnce {
			f.failMemoriesNotFoundOnce = false
			f.bankExists = false
			http.Error(w, "bank not found", http.StatusNotFound)
			return
		}
		var body struct {
			Items []struct {
				Content    string            `json:"content"`
				DocumentID string            `json:"document_id"`
				Tags       []string          `json:"tags"`
				Strategy   string            `json:"strategy"`
				Metadata   map[string]string `json:"metadata"`
				Timestamp  string            `json:"timestamp"`
			} `json:"items"`
			Async bool `json:"async"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		f.bankExists = true
		for _, it := range body.Items {
			id := it.DocumentID
			if id == "" {
				id = fmt.Sprintf("auto-%d", len(f.docs)+1)
			}
			f.docs[id] = fakeHindsightDoc{
				ID:        id,
				Content:   it.Content,
				Tags:      slices.Clone(it.Tags),
				Strategy:  it.Strategy,
				Metadata:  it.Metadata,
				Timestamp: it.Timestamp,
			}
		}
		_, _ = w.Write([]byte(`{}`))
		return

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
					ID:               doc.ID,
					Tags:             slices.Clone(doc.Tags),
					TextLength:       len(doc.Content),
					DocumentMetadata: doc.Metadata,
				})
			}
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"items": items})
		return

	case r.Method == http.MethodDelete && strings.HasPrefix(sub, "/documents/"):
		rawID := strings.TrimPrefix(sub, "/documents/")
		docID, err := url.PathUnescape(rawID)
		if err != nil {
			docID = rawID
		}
		if _, ok := f.docs[docID]; !ok {
			http.Error(w, "document not found", http.StatusNotFound)
			return
		}
		delete(f.docs, docID)
		_, _ = w.Write([]byte(`{}`))
		return

	case r.Method == http.MethodPost && sub == "/memories/recall":
		if !f.bankExists {
			http.Error(w, "bank not found", http.StatusNotFound)
			return
		}
		var body struct {
			Query     string   `json:"query"`
			Tags      []string `json:"tags"`
			TagsMatch string   `json:"tags_match"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		if strings.TrimSpace(body.Query) == "" {
			http.Error(w, "query must not be empty", http.StatusUnprocessableEntity)
			return
		}
		var results []memory.HindsightRecallResult
		for _, doc := range f.docs {
			if !matchesAnyStrict(doc.Tags, body.Tags) {
				continue
			}
			results = append(results, memory.HindsightRecallResult{
				ID:          doc.ID,
				DocumentID:  doc.ID,
				Text:        doc.Content,
				Tags:        slices.Clone(doc.Tags),
				MentionedAt: doc.Timestamp,
			})
		}
		results = append(results, f.extraRecallHits...)
		// Sort matching query hits first so recall prioritization tests are deterministic.
		lowerQ := strings.ToLower(body.Query)
		slices.SortStableFunc(results, func(a, b memory.HindsightRecallResult) int {
			aHit := strings.Contains(strings.ToLower(a.Text), lowerQ)
			bHit := strings.Contains(strings.ToLower(b.Text), lowerQ)
			if aHit == bHit {
				return strings.Compare(a.DocumentID, b.DocumentID)
			}
			if aHit {
				return -1
			}
			return 1
		})
		_ = json.NewEncoder(w).Encode(map[string]any{"results": results})
		return
	}
	http.Error(w, "not found: "+r.Method+" "+sub, http.StatusNotFound)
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

// runStoreContractTests runs the shared behavioral, isolation, and fail-closed
// Store contract against any Store implementation (KVStore and HindsightStore).
func runStoreContractTests(t *testing.T, newStore func(t *testing.T, clock func() time.Time, maxNotes, maxNoteBytes int) Store) {
	t.Helper()

	t.Run("remember, recall, list, forget, forget_all, and shared scope", func(t *testing.T) {
		now := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
		store := newStore(t, func() time.Time { return now }, DefaultMaxNotesPerUser, DefaultMaxNoteBytes)
		ctx := context.Background()

		alice := attributedScope("eval:eval-user-a")
		bob := attributedScope("eval:eval-user-b")

		// Empty store recalls nothing cleanly.
		if res, err := store.Recall(ctx, alice, "primary cluster"); err != nil || len(res.Notes) != 0 {
			t.Fatalf("empty Recall = (%+v, %v), want empty", res, err)
		}

		// Remember personal notes for Alice and Bob with identical text — must not collide!
		nA1, err := store.Remember(ctx, alice, NoteScopePersonal, "  My primary cluster is alpha-north-9.  ")
		if err != nil {
			t.Fatalf("Remember alice 1: %v", err)
		}
		now = now.Add(time.Minute)
		nA2, err := store.Remember(ctx, alice, "", "Prefer concise tables.")
		if err != nil {
			t.Fatalf("Remember alice 2: %v", err)
		}
		now = now.Add(time.Minute)
		nB1, err := store.Remember(ctx, bob, NoteScopePersonal, "My primary cluster is beta-south-3.")
		if err != nil {
			t.Fatalf("Remember bob 1: %v", err)
		}
		nBSame, err := store.Remember(ctx, bob, NoteScopePersonal, "Prefer concise tables.")
		if err != nil {
			t.Fatalf("Remember bob identical text: %v", err)
		}

		// Idempotent upsert preserves CreatedAt and updates UpdatedAt.
		now = now.Add(time.Minute)
		nA1Again, err := store.Remember(ctx, alice, NoteScopePersonal, "My primary cluster is alpha-north-9.")
		if err != nil {
			t.Fatalf("Remember alice upsert: %v", err)
		}
		if nA1Again.ID != nA1.ID || !nA1Again.CreatedAt.Equal(nA1.CreatedAt) || !nA1Again.UpdatedAt.Equal(now) {
			t.Fatalf("upsert mismatch: got %+v, first %+v, now %v", nA1Again, nA1, now)
		}

		// Shared note visible to both Alice and Bob, and to group/unattributable turns.
		sharedNote, err := store.Remember(ctx, alice, NoteScopeShared, "Release freeze on Fridays.")
		if err != nil {
			t.Fatalf("Remember shared: %v", err)
		}
		if sharedNote.Scope != NoteScopeShared {
			t.Fatalf("shared scope = %q", sharedNote.Scope)
		}

		// Alice recalls Alice's notes + shared, NEVER Bob's.
		aliceRecall, err := store.Recall(ctx, alice, "alpha-north-9")
		if err != nil {
			t.Fatalf("Recall alice: %v", err)
		}
		if aliceRecall.State != StateAttributed || len(aliceRecall.Notes) != 3 {
			t.Fatalf("alice Recall = %+v, want 3 notes", aliceRecall)
		}
		for _, n := range aliceRecall.Notes {
			if strings.Contains(n.Text, "beta-south-3") {
				t.Fatalf("alice Recall leaked bob's note: %+v", n)
			}
		}

		// Bob recalls Bob's notes + shared, NEVER Alice's.
		bobRecall, err := store.Recall(ctx, bob, "beta-south-3")
		if err != nil {
			t.Fatalf("Recall bob: %v", err)
		}
		if bobRecall.State != StateAttributed || len(bobRecall.Notes) != 3 {
			t.Fatalf("bob Recall = %+v, want 3 notes", bobRecall)
		}
		for _, n := range bobRecall.Notes {
			if strings.Contains(n.Text, "alpha-north-9") {
				t.Fatalf("bob Recall leaked alice's note: %+v", n)
			}
		}

		// ListScoped supports both personal and shared.
		aliceList, err := store.ListScoped(ctx, alice, NoteScopePersonal)
		if err != nil || len(aliceList) != 2 {
			t.Fatalf("ListScoped personal = (%+v, %v), want 2", aliceList, err)
		}
		sharedList, err := store.ListScoped(ctx, Scope{State: StateSharedSpace, Reason: ReasonGroup}, NoteScopeShared)
		if err != nil || len(sharedList) != 1 || sharedList[0].Text != sharedNote.Text {
			t.Fatalf("ListScoped shared in group = (%+v, %v), want 1 shared note", sharedList, err)
		}

		// Bob forgetting identical text note does NOT delete Alice's copy.
		removed, err := store.ForgetScoped(ctx, bob, NoteScopePersonal, nBSame.ID)
		if err != nil || removed != 1 {
			t.Fatalf("bob Forget by ID = (%d, %v), want (1, nil)", removed, err)
		}
		aliceAfterBobForget, err := store.List(ctx, alice)
		if err != nil || len(aliceAfterBobForget) != 2 {
			t.Fatalf("alice lost notes after bob's forget: %+v, err=%v", aliceAfterBobForget, err)
		}

		// Bob ForgetAll clears only Bob's remaining personal note, leaving Alice and shared intact.
		if err := store.ForgetAll(ctx, bob); err != nil {
			t.Fatalf("bob ForgetAll: %v", err)
		}
		if bobList, err := store.List(ctx, bob); err != nil || len(bobList) != 0 {
			t.Fatalf("bob List after ForgetAll = (%+v, %v), want empty", bobList, err)
		}
		if aliceList, err := store.List(ctx, alice); err != nil || len(aliceList) != 2 {
			t.Fatalf("alice List after bob ForgetAll = (%+v, %v), want 2", aliceList, err)
		}
		if sharedList, err := store.ListScoped(ctx, alice, NoteScopeShared); err != nil || len(sharedList) != 1 {
			t.Fatalf("shared List after bob ForgetAll = (%+v, %v), want 1", sharedList, err)
		}

		// ForgetScoped on shared removes shared note by ID.
		removed, err = store.ForgetScoped(ctx, Scope{State: StateSharedSpace, Reason: ReasonGroup}, NoteScopeShared, sharedNote.ID)
		if err != nil || removed != 1 {
			t.Fatalf("ForgetScoped shared = (%d, %v), want (1, nil)", removed, err)
		}
		if sharedList, err := store.ListScoped(ctx, alice, NoteScopeShared); err != nil || len(sharedList) != 0 {
			t.Fatalf("shared List after shared Forget = (%+v, %v), want empty", sharedList, err)
		}

		// Forget by substring removes matching personal note.
		removed, err = store.Forget(ctx, alice, "ALPHA-NORTH-9")
		if err != nil || removed != 1 {
			t.Fatalf("alice Forget substring = (%d, %v), want (1, nil)", removed, err)
		}
		if aliceList, err := store.List(ctx, alice); err != nil || len(aliceList) != 1 || aliceList[0].ID != nA2.ID {
			t.Fatalf("alice List after substring forget = (%+v, %v), want only %s", aliceList, err, nA2.ID)
		}
		_ = nB1
	})

	t.Run("fail closed on non-personal, wake, child, and malformed scopes", func(t *testing.T) {
		store := newStore(t, func() time.Time { return time.Now().UTC() }, 2, 32)
		ctx := context.Background()
		alice := attributedScope("hmac:0123456789abcdef0123456789abcdef")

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
			if _, err := store.Remember(ctx, s, NoteScopePersonal, "nope"); !errors.Is(err, ErrPersonalUnavailable) {
				t.Errorf("%s Remember personal = %v, want ErrPersonalUnavailable", s.State, err)
			}
			if _, err := store.List(ctx, s); !errors.Is(err, ErrPersonalUnavailable) {
				t.Errorf("%s List personal = %v, want ErrPersonalUnavailable", s.State, err)
			}
			if _, err := store.Forget(ctx, s, "alice"); !errors.Is(err, ErrPersonalUnavailable) {
				t.Errorf("%s Forget personal = %v, want ErrPersonalUnavailable", s.State, err)
			}
			if err := store.ForgetAll(ctx, s); !errors.Is(err, ErrPersonalUnavailable) {
				t.Errorf("%s ForgetAll = %v, want ErrPersonalUnavailable", s.State, err)
			}
			res, err := store.Recall(ctx, s, "fact")
			if err != nil || len(res.Notes) != 1 || res.Notes[0].Scope != NoteScopeShared {
				t.Errorf("%s Recall = (%+v, %v), want only shared note", s.State, res, err)
			}
		}

		for _, s := range []Scope{
			{State: StateWake, Reason: ReasonNoPerson},
			{State: StateProfileChild, Reason: ReasonNoPerson},
			{},
		} {
			if res, err := store.Recall(ctx, s, "fact"); err != nil || len(res.Notes) != 0 {
				t.Errorf("%s Recall = (%+v, %v), want empty", s.State, res, err)
			}
			if _, err := store.Remember(ctx, s, NoteScopeShared, "nope"); !errors.Is(err, ErrSharedUnavailable) {
				t.Errorf("%s Remember shared = %v, want ErrSharedUnavailable", s.State, err)
			}
			if _, err := store.ListScoped(ctx, s, NoteScopeShared); !errors.Is(err, ErrSharedUnavailable) {
				t.Errorf("%s ListScoped shared = %v, want ErrSharedUnavailable", s.State, err)
			}
			if _, err := store.ForgetScoped(ctx, s, NoteScopeShared, "fact"); !errors.Is(err, ErrSharedUnavailable) {
				t.Errorf("%s ForgetScoped shared = %v, want ErrSharedUnavailable", s.State, err)
			}
		}

		// Bounds & validation checks.
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, "   "); !errors.Is(err, ErrEmptyNote) {
			t.Errorf("blank note = %v, want ErrEmptyNote", err)
		}
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, strings.Repeat("x", 33)); !errors.Is(err, ErrNoteTooLarge) {
			t.Errorf("oversized note = %v, want ErrNoteTooLarge", err)
		}
		if _, err := store.Remember(ctx, alice, NoteScope("global"), "x"); !errors.Is(err, ErrInvalidScope) {
			t.Errorf("invalid scope = %v, want ErrInvalidScope", err)
		}
		if _, err := store.Forget(ctx, alice, "  "); !errors.Is(err, ErrEmptyQuery) {
			t.Errorf("blank forget = %v, want ErrEmptyQuery", err)
		}
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, "second note"); err != nil {
			t.Fatal(err)
		}
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, "third note hits cap"); !errors.Is(err, ErrNoteLimitReached) {
			t.Errorf("over cap = %v, want ErrNoteLimitReached", err)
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
		return NewHindsightStore(client, WithHindsightClock(clock), WithHindsightMaxNotes(maxNotes), WithHindsightMaxNoteBytes(maxNoteBytes))
	})
}

func TestHindsightStoreProvisionsBankAndDropsForeignRecallHits(t *testing.T) {
	fake, client := newFakeHindsightServer(t)
	store := NewHindsightStore(client)
	ctx := context.Background()

	alice := attributedScope("eval:eval-user-a")
	bob := attributedScope("eval:eval-user-b")

	// Wake performs zero HTTP requests.
	if _, err := store.Recall(ctx, Scope{State: StateWake, Reason: ReasonNoPerson}, "q"); err != nil {
		t.Fatal(err)
	}
	if fake.httpRequests != 0 {
		t.Fatalf("wake made %d HTTP requests, want 0", fake.httpRequests)
	}

	// Remember lazily provisions the bank with personal, shared, and checkpoint strategies.
	if _, err := store.Remember(ctx, alice, NoteScopePersonal, "alice cluster is prod-obsidian-419"); err != nil {
		t.Fatalf("Remember: %v", err)
	}
	if !fake.bankExists || fake.retainDefault != hindsightStrategyPersonal {
		t.Fatalf("bank not provisioned cleanly: exists=%v default=%q", fake.bankExists, fake.retainDefault)
	}
	for _, strat := range []string{hindsightStrategyPersonal, hindsightStrategyShared, hindsightStrategyCheckpoint} {
		if _, ok := fake.strategies[strat]; !ok {
			t.Errorf("missing retain strategy %q in %+v", strat, fake.strategies)
		}
	}

	// Simulate a buggy server returning untagged and foreign-tagged hits on RecallScoped:
	// HindsightStore must fail closed and drop them!
	fake.mu.Lock()
	fake.extraRecallHits = []memory.HindsightRecallResult{
		{ID: "foreign", DocumentID: "um:u:bob:n-1", Text: "bob secret", Tags: []string{bob.UserTag}},
		{ID: "untagged", DocumentID: "raw-1", Text: "untagged leak", Tags: nil},
		{ID: "mixed", DocumentID: "mix-1", Text: "mixed leak", Tags: []string{alice.UserTag, bob.UserTag}},
	}
	fake.mu.Unlock()

	res, err := store.Recall(ctx, alice, "cluster")
	if err != nil {
		t.Fatalf("Recall: %v", err)
	}
	if len(res.Notes) != 1 || res.Notes[0].Text != "alice cluster is prod-obsidian-419" {
		t.Fatalf("Recall returned %+v, want only alice's note", res.Notes)
	}

	// Nil store/client fails closed with ErrNilHindsightClient.
	if _, err := NewHindsightStore(nil).List(ctx, alice); !errors.Is(err, ErrNilHindsightClient) {
		t.Fatalf("nil client List = %v, want ErrNilHindsightClient", err)
	}
}

func TestHindsightStoreRecoversBank404AndVerifiesChunksMode(t *testing.T) {
	fake, client := newFakeHindsightServer(t)
	store := NewHindsightStore(client)
	ctx := context.Background()
	alice := attributedScope("eval:eval-user-a")

	// Pre-populate bank with a checkpoint strategy that is missing retain_extraction_mode=chunks.
	fake.mu.Lock()
	fake.bankExists = true
	fake.retainDefault = hindsightStrategyPersonal
	fake.strategies = map[string]any{
		hindsightStrategyPersonal:   map[string]any{"retain_mission": "m"},
		hindsightStrategyShared:     map[string]any{"retain_mission": "m"},
		hindsightStrategyCheckpoint: map[string]any{},
	}
	fake.mu.Unlock()

	if _, err := store.Remember(ctx, alice, NoteScopePersonal, "first note"); err != nil {
		t.Fatalf("Remember with incomplete checkpoint strategy: %v", err)
	}
	fake.mu.Lock()
	patches := fake.patchCount
	cpMap, _ := fake.strategies[hindsightStrategyCheckpoint].(map[string]any)
	fake.mu.Unlock()
	if patches != 1 || cpMap["retain_extraction_mode"] != hindsightExtractionModeChunks {
		t.Fatalf("expected /config patch adding chunks mode: patches=%d checkpoint=%+v", patches, cpMap)
	}

	// Simulate bank deleted externally before ListDocumentsTagged (404).
	fake.mu.Lock()
	fake.bankExists = false
	fake.docs = map[string]fakeHindsightDoc{}
	fake.mu.Unlock()
	if _, err := store.Remember(ctx, alice, NoteScopePersonal, "after list 404"); err != nil {
		t.Fatalf("Remember after list 404: %v", err)
	}
	fake.mu.Lock()
	if !fake.bankExists || fake.patchCount != 2 {
		t.Fatalf("expected re-provisioning after list 404: exists=%v patches=%d", fake.bankExists, fake.patchCount)
	}
	// Simulate bank deleted between ListDocumentsTagged and RetainItems (404 on POST /memories).
	fake.failMemoriesNotFoundOnce = true
	fake.mu.Unlock()
	if _, err := store.Remember(ctx, alice, NoteScopePersonal, "after retain 404"); err != nil {
		t.Fatalf("Remember after retain 404: %v", err)
	}
	fake.mu.Lock()
	if !fake.bankExists || fake.patchCount != 3 {
		t.Fatalf("expected re-provisioning after retain 404: exists=%v patches=%d", fake.bankExists, fake.patchCount)
	}
	fake.mu.Unlock()
}

func TestHindsightStoreEnsureBankWaiterRespectsContextCancel(t *testing.T) {
	fake, client := newFakeHindsightServer(t)
	fake.blockGetConfig = make(chan struct{})
	fake.getConfigStarted = make(chan struct{}, 1)
	store := NewHindsightStore(client)
	alice := attributedScope("eval:eval-user-a")

	leaderDone := make(chan error, 1)
	go func() {
		_, err := store.Remember(context.Background(), alice, NoteScopePersonal, "leader note")
		leaderDone <- err
	}()
	select {
	case <-fake.getConfigStarted:
	case <-time.After(3 * time.Second):
		t.Fatal("leader did not reach GET /config")
	}

	waiterCtx, cancelWaiter := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancelWaiter()
	start := time.Now()
	_, err := store.Remember(waiterCtx, alice, NoteScopePersonal, "waiter note")
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("waiter error = %v, want DeadlineExceeded", err)
	}
	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Fatalf("waiter blocked past its context deadline: %v", elapsed)
	}

	close(fake.blockGetConfig)
	if err := <-leaderDone; err != nil {
		t.Fatalf("leader failed after unblock: %v", err)
	}
}

// Both the A2A gateway's HindsightStore and the Hermes kube_agents_memory
// provider provision and query the same kube-agents-memory bank. This test
// holds the Go constants to testdata/hindsight_bank_config.json while
// tests/memory/test_hindsight_bank_config_parity.py holds config_schema.py to
// the same file.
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
	if DefaultHindsightBankID != golden.BankID {
		t.Errorf("DefaultHindsightBankID = %q, want %q", DefaultHindsightBankID, golden.BankID)
	}
	if hindsightTagsMatchAnyStrict != golden.TagsMatch {
		t.Errorf("hindsightTagsMatchAnyStrict = %q, want %q", hindsightTagsMatchAnyStrict, golden.TagsMatch)
	}
	if hindsightStrategyPersonal != golden.Strategies.Personal {
		t.Errorf("hindsightStrategyPersonal = %q, want %q", hindsightStrategyPersonal, golden.Strategies.Personal)
	}
	if hindsightStrategyShared != golden.Strategies.Shared {
		t.Errorf("hindsightStrategyShared = %q, want %q", hindsightStrategyShared, golden.Strategies.Shared)
	}
	if hindsightStrategyCheckpoint != golden.Strategies.Checkpoint {
		t.Errorf("hindsightStrategyCheckpoint = %q, want %q", hindsightStrategyCheckpoint, golden.Strategies.Checkpoint)
	}
	if hindsightExtractionModeChunks != golden.ExtractionMode {
		t.Errorf("hindsightExtractionModeChunks = %q, want %q", hindsightExtractionModeChunks, golden.ExtractionMode)
	}
	if hindsightBankMission != golden.BankMission {
		t.Errorf("hindsightBankMission drifted from %s", goldenHindsightBankConfig)
	}
	if got := hindsightRetainStrategies(); !reflect.DeepEqual(got, golden.RetainStrategies) {
		t.Errorf("hindsightRetainStrategies() = %#v, want %#v", got, golden.RetainStrategies)
	}
}
