package usermemory

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/internal/bustest"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

func testKV(t *testing.T) jetstream.KeyValue {
	t.Helper()
	srv := bustest.Start(t, bustest.Options{Name: "usermemory-test", StoreDir: t.TempDir()})
	nc, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatalf("nats.Connect: %v", err)
	}
	t.Cleanup(nc.Close)
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("jetstream.New: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	kv, err := js.CreateKeyValue(ctx, jetstream.KeyValueConfig{
		Bucket:       lib.UserMemoryBucket,
		History:      1,
		Storage:      jetstream.FileStorage,
		MaxBytes:     lib.UserMemoryMaxBucketBytes,
		MaxValueSize: lib.UserMemoryMaxValueBytes,
	})
	if err != nil {
		t.Fatalf("CreateKeyValue(%s): %v", lib.UserMemoryBucket, err)
	}
	return kv
}

func attributedScope(identity string) Scope {
	return Scope{State: StateAttributed, UserTag: UserTag(identity)}
}

func TestKVStoreRememberRecallAndListRoundTrip(t *testing.T) {
	kv := testKV(t)
	now := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
	clock := func() time.Time { return now }

	store1 := NewKVStore(kv, WithClock(clock))
	alice := attributedScope("hmac:0123456789abcdef0123456789abcdef")
	ctx := context.Background()

	n1, err := store1.Remember(ctx, alice, NoteScopePersonal, "  My scratch cluster is dev-alice-01.  ")
	if err != nil {
		t.Fatalf("Remember n1: %v", err)
	}
	if n1.ID == "" || n1.Scope != NoteScopePersonal || n1.Text != "My scratch cluster is dev-alice-01." {
		t.Fatalf("unexpected n1: %+v", n1)
	}
	if !n1.CreatedAt.Equal(now) || !n1.UpdatedAt.Equal(now) {
		t.Fatalf("unexpected timestamps on n1: %+v", n1)
	}

	// Empty target defaults to personal scope.
	now = now.Add(time.Minute)
	n2, err := store1.Remember(ctx, alice, "", "Prefer concise bullet replies.")
	if err != nil {
		t.Fatalf("Remember n2: %v", err)
	}
	if n2.Scope != NoteScopePersonal || n2.ID == n1.ID {
		t.Fatalf("unexpected n2: %+v", n2)
	}

	// Re-remembering identical text is idempotent with a deterministic ID and
	// preserves CreatedAt while updating UpdatedAt.
	now = now.Add(time.Minute)
	n1Again, err := store1.Remember(ctx, alice, NoteScopePersonal, "My scratch cluster is dev-alice-01.")
	if err != nil {
		t.Fatalf("Remember n1Again: %v", err)
	}
	if n1Again.ID != n1.ID {
		t.Fatalf("deterministic ID changed: got %q, want %q", n1Again.ID, n1.ID)
	}
	if !n1Again.CreatedAt.Equal(n1.CreatedAt) || !n1Again.UpdatedAt.Equal(now) {
		t.Fatalf("timestamps on upsert = (%v, %v), want created=%v updated=%v",
			n1Again.CreatedAt, n1Again.UpdatedAt, n1.CreatedAt, now)
	}

	// Store a shared note too.
	sharedNote, err := store1.Remember(ctx, alice, NoteScopeShared, "Payments owns prod-eu.")
	if err != nil {
		t.Fatalf("Remember shared: %v", err)
	}
	if sharedNote.Scope != NoteScopeShared {
		t.Fatalf("sharedNote scope = %q, want %q", sharedNote.Scope, NoteScopeShared)
	}

	// A separate Store instance reading the same KV bucket sees every note.
	store2 := NewKVStore(kv)
	listed, err := store2.List(ctx, alice)
	if err != nil {
		t.Fatalf("List: %v", err)
	}
	if len(listed) != 2 {
		t.Fatalf("List returned %d notes, want 2: %+v", len(listed), listed)
	}

	res, err := store2.Recall(ctx, alice, "")
	if err != nil {
		t.Fatalf("Recall: %v", err)
	}
	if res.State != StateAttributed || len(res.Notes) != 3 {
		t.Fatalf("Recall = %+v, want StateAttributed with 3 notes", res)
	}

	// Query prioritizes matching notes first while preserving all bounded notes.
	qRes, err := store2.Recall(ctx, alice, "prod-eu")
	if err != nil {
		t.Fatalf("Recall with query: %v", err)
	}
	if len(qRes.Notes) != 3 || qRes.Notes[0].ID != sharedNote.ID {
		t.Fatalf("Recall query prioritization = %+v, want sharedNote first", qRes.Notes)
	}

	// Verify KV keys on the wire contain no colons and stay under u.<id> and shared.
	keys, err := kv.Keys(ctx)
	if err != nil {
		t.Fatalf("kv.Keys: %v", err)
	}
	slices.Sort(keys)
	wantKeys := []string{sharedKey, userKeyPrefix + SanitizeUserID("hmac:0123456789abcdef0123456789abcdef")}
	slices.Sort(wantKeys)
	if !slices.Equal(keys, wantKeys) {
		t.Fatalf("KV keys = %v, want %v", keys, wantKeys)
	}
	for _, k := range keys {
		if strings.Contains(k, ":") {
			t.Fatalf("KV key %q contains a colon", k)
		}
	}
}

func TestKVStoreStrictCrossUserIsolation(t *testing.T) {
	kv := testKV(t)
	store := NewKVStore(kv)
	ctx := context.Background()

	alice := attributedScope("alice.smith@corp.example")
	// Visually similar identity whose readable sanitized prefix collides with
	// alice.smith@corp.example before the SHA-256 digest suffix.
	aliceDash := attributedScope("alice-smith@corp.example")
	bob := attributedScope("hmac:ffffffffffffffffffffffffffffffff")

	if _, err := store.Remember(ctx, alice, NoteScopePersonal, "Alice private cluster preference: dev-alice"); err != nil {
		t.Fatalf("Remember alice: %v", err)
	}
	if _, err := store.Remember(ctx, aliceDash, NoteScopePersonal, "Alice-dash private cluster: dev-dash"); err != nil {
		t.Fatalf("Remember aliceDash: %v", err)
	}
	if _, err := store.Remember(ctx, bob, NoteScopePersonal, "Bob private cluster: dev-bob"); err != nil {
		t.Fatalf("Remember bob: %v", err)
	}
	if _, err := store.Remember(ctx, alice, NoteScopeShared, "Shared fact: prod freeze on Fridays."); err != nil {
		t.Fatalf("Remember shared: %v", err)
	}

	for _, tc := range []struct {
		name     string
		scope    Scope
		wantText string
		forbid   []string
	}{
		{"alice", alice, "dev-alice", []string{"dev-dash", "dev-bob"}},
		{"alice-dash", aliceDash, "dev-dash", []string{"dev-alice", "dev-bob"}},
		{"bob", bob, "dev-bob", []string{"dev-alice", "dev-dash"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			list, err := store.List(ctx, tc.scope)
			if err != nil {
				t.Fatalf("List: %v", err)
			}
			if len(list) != 1 || !strings.Contains(list[0].Text, tc.wantText) {
				t.Fatalf("List = %+v, want only note containing %q", list, tc.wantText)
			}
			rec, err := store.Recall(ctx, tc.scope, "")
			if err != nil {
				t.Fatalf("Recall: %v", err)
			}
			if len(rec.Notes) != 2 {
				t.Fatalf("Recall returned %d notes, want 2 (1 personal + 1 shared): %+v", len(rec.Notes), rec.Notes)
			}
			for _, n := range rec.Notes {
				for _, bad := range tc.forbid {
					if strings.Contains(n.Text, bad) {
						t.Fatalf("cross-user leak for %s: saw %q", tc.name, n.Text)
					}
				}
			}
		})
	}

	// Bob forgetting cannot touch Alice's notes.
	removed, err := store.Forget(ctx, bob, "dev-alice")
	if err != nil || removed != 0 {
		t.Fatalf("bob Forget('dev-alice') = (%d, %v), want (0, nil)", removed, err)
	}
	if err := store.ForgetAll(ctx, bob); err != nil {
		t.Fatalf("bob ForgetAll: %v", err)
	}
	aliceList, err := store.List(ctx, alice)
	if err != nil || len(aliceList) != 1 {
		t.Fatalf("alice List after bob ForgetAll = (%+v, %v), want 1 note intact", aliceList, err)
	}
}

func TestKVStoreFailClosedOnNonPersonalAndMalformedScopes(t *testing.T) {
	kv := testKV(t)
	store := NewKVStore(kv)
	ctx := context.Background()

	alice := attributedScope("hmac:0123456789abcdef0123456789abcdef")
	if _, err := store.Remember(ctx, alice, NoteScopePersonal, "Alice private note"); err != nil {
		t.Fatalf("Remember personal: %v", err)
	}
	if _, err := store.Remember(ctx, alice, NoteScopeShared, "Team shared note"); err != nil {
		t.Fatalf("Remember shared: %v", err)
	}

	// Shared-space, unattributable, and unattended scopes refuse every personal
	// operation and Recall returns ONLY shared notes, even if UserTag was
	// erroneously populated on the Scope struct.
	sharedOnlyScopes := []struct {
		name  string
		scope Scope
	}{
		{"shared space", Scope{State: StateSharedSpace, Reason: ReasonGroup}},
		{"shared space with stale tag", Scope{State: StateSharedSpace, Reason: ReasonGroup, UserTag: alice.UserTag}},
		{"unattributable no identity", Scope{State: StateUnattributable, Reason: ReasonNoIdentity}},
		{"unattributable shared credential with stale tag", Scope{State: StateUnattributable, Reason: ReasonSharedCredential, UserTag: alice.UserTag}},
		{"unattended", Scope{State: StateUnattended, Reason: ReasonNoPerson}},
	}
	for _, tc := range sharedOnlyScopes {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := store.Remember(ctx, tc.scope, NoteScopePersonal, "should fail"); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("Remember personal = %v, want ErrPersonalUnavailable", err)
			}
			if _, err := store.Remember(ctx, tc.scope, "", "should fail"); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("Remember default personal = %v, want ErrPersonalUnavailable", err)
			}
			if _, err := store.Forget(ctx, tc.scope, "Alice"); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("Forget = %v, want ErrPersonalUnavailable", err)
			}
			if err := store.ForgetAll(ctx, tc.scope); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("ForgetAll = %v, want ErrPersonalUnavailable", err)
			}
			if _, err := store.List(ctx, tc.scope); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("List = %v, want ErrPersonalUnavailable", err)
			}
			res, err := store.Recall(ctx, tc.scope, "")
			if err != nil {
				t.Fatalf("Recall: %v", err)
			}
			if res.State != tc.scope.State {
				t.Fatalf("Recall state = %q, want %q", res.State, tc.scope.State)
			}
			if len(res.Notes) != 1 || res.Notes[0].Scope != NoteScopeShared || res.Notes[0].Text != "Team shared note" {
				t.Fatalf("Recall returned %+v, want only the shared note", res.Notes)
			}
		})
	}

	// Shared writes are permitted in shared-space/unattributable/unattended states.
	if _, err := store.Remember(ctx, Scope{State: StateSharedSpace, Reason: ReasonGroup}, NoteScopeShared, "Group shared fact"); err != nil {
		t.Fatalf("Remember shared in StateSharedSpace: %v", err)
	}

	// Wakes, profile children, and unknown states read NOTHING and write NOTHING.
	noMemoryScopes := []struct {
		name  string
		scope Scope
	}{
		{"wake", Scope{State: StateWake, Reason: ReasonNoPerson}},
		{"profile child", Scope{State: StateProfileChild, Reason: ReasonNoPerson}},
		{"empty zero scope", Scope{}},
		{"unknown state", Scope{State: State("custom"), UserTag: alice.UserTag}},
	}
	for _, tc := range noMemoryScopes {
		t.Run(tc.name, func(t *testing.T) {
			res, err := store.Recall(ctx, tc.scope, "")
			if err != nil || len(res.Notes) != 0 {
				t.Fatalf("Recall = (%+v, %v), want empty with nil error", res, err)
			}
			if _, err := store.Remember(ctx, tc.scope, NoteScopePersonal, "no"); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("Remember personal = %v, want ErrPersonalUnavailable", err)
			}
			if _, err := store.Remember(ctx, tc.scope, NoteScopeShared, "no"); !errors.Is(err, ErrSharedUnavailable) {
				t.Fatalf("Remember shared = %v, want ErrSharedUnavailable", err)
			}
			if _, err := store.Forget(ctx, tc.scope, "x"); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("Forget = %v, want ErrPersonalUnavailable", err)
			}
			if err := store.ForgetAll(ctx, tc.scope); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("ForgetAll = %v, want ErrPersonalUnavailable", err)
			}
			if _, err := store.List(ctx, tc.scope); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("List = %v, want ErrPersonalUnavailable", err)
			}
		})
	}

	// Malformed StateAttributed scopes (empty, blank, default, non-prefixed,
	// colon/dot/wildcard injection, oversized) fail closed on every method.
	malformedAttributed := []struct {
		name string
		tag  string
	}{
		{"empty tag", ""},
		{"blank tag", "   "},
		{"prefix only", "user:"},
		{"missing user prefix", "alice_0123456789ab"},
		{"raw default", "user:default"},
		{"sanitized default", UserTag("default")},
		{"dot injection", "user:alice.bob"},
		{"colon injection", "user:alice:bob"},
		{"wildcard star", "user:*"},
		{"wildcard gt", "user:>"},
		{"slash injection", "user:../shared"},
		{"spaces in tag", " user:alice_0123456789ab "},
		{"oversized id", "user:" + strings.Repeat("a", maxPersonalKeyIDLen+1)},
	}
	for _, tc := range malformedAttributed {
		t.Run("malformed/"+tc.name, func(t *testing.T) {
			s := Scope{State: StateAttributed, UserTag: tc.tag}
			if _, err := store.Recall(ctx, s, ""); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("Recall = %v, want ErrPersonalUnavailable", err)
			}
			if _, err := store.Remember(ctx, s, NoteScopePersonal, "x"); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("Remember personal = %v, want ErrPersonalUnavailable", err)
			}
			if _, err := store.Remember(ctx, s, NoteScopeShared, "x"); !errors.Is(err, ErrSharedUnavailable) {
				t.Fatalf("Remember shared = %v, want ErrSharedUnavailable", err)
			}
			if _, err := store.Forget(ctx, s, "x"); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("Forget = %v, want ErrPersonalUnavailable", err)
			}
			if err := store.ForgetAll(ctx, s); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("ForgetAll = %v, want ErrPersonalUnavailable", err)
			}
			if _, err := store.List(ctx, s); !errors.Is(err, ErrPersonalUnavailable) {
				t.Fatalf("List = %v, want ErrPersonalUnavailable", err)
			}
		})
	}
}

func TestKVStoreForgetAndForgetAll(t *testing.T) {
	kv := testKV(t)
	store := NewKVStore(kv)
	ctx := context.Background()
	alice := attributedScope("alice@corp.example")

	// ForgetAll on an empty user is a clean no-op and writes no tombstone.
	if err := store.ForgetAll(ctx, alice); err != nil {
		t.Fatalf("ForgetAll empty: %v", err)
	}
	if _, err := kv.Get(ctx, userKeyPrefix+SanitizeUserID("alice@corp.example")); !errors.Is(err, jetstream.ErrKeyNotFound) {
		t.Fatalf("expected ErrKeyNotFound after empty ForgetAll, got %v", err)
	}
	status, err := kv.Status(ctx)
	if err != nil {
		t.Fatalf("kv.Status: %v", err)
	}
	if status.Values() != 0 {
		t.Fatalf("kv.Status().Values() = %d after empty ForgetAll, want 0 (tombstone written)", status.Values())
	}

	// Blank query is refused so it never matches every note.
	if _, err := store.Forget(ctx, alice, "   "); !errors.Is(err, ErrEmptyQuery) {
		t.Fatalf("Forget blank = %v, want ErrEmptyQuery", err)
	}

	n1, err := store.Remember(ctx, alice, NoteScopePersonal, "Cluster prod-us is primary.")
	if err != nil {
		t.Fatal(err)
	}
	n2, err := store.Remember(ctx, alice, NoteScopePersonal, "Prefer YAML diff output.")
	if err != nil {
		t.Fatal(err)
	}
	n3, err := store.Remember(ctx, alice, NoteScopePersonal, "Cluster dev-us is for testing.")
	if err != nil {
		t.Fatal(err)
	}

	// Exact ID match removes only that note.
	removed, err := store.Forget(ctx, alice, n2.ID)
	if err != nil || removed != 1 {
		t.Fatalf("Forget by ID = (%d, %v), want (1, nil)", removed, err)
	}
	list, err := store.List(ctx, alice)
	if err != nil || len(list) != 2 {
		t.Fatalf("List after ID forget = (%+v, %v), want 2 notes", list, err)
	}

	// Non-matching query removes nothing.
	removed, err = store.Forget(ctx, alice, "nonexistent")
	if err != nil || removed != 0 {
		t.Fatalf("Forget non-match = (%d, %v), want (0, nil)", removed, err)
	}

	// Case-insensitive substring match removes all matching notes (and purges
	// the key when zero notes remain).
	removed, err = store.Forget(ctx, alice, "CLUSTER")
	if err != nil || removed != 2 {
		t.Fatalf("Forget substring = (%d, %v), want (2, nil)", removed, err)
	}
	if list, err := store.List(ctx, alice); err != nil || len(list) != 0 {
		t.Fatalf("List after removing last note = (%+v, %v), want empty", list, err)
	}
	if _, err := kv.Get(ctx, userKeyPrefix+SanitizeUserID("alice@corp.example")); !errors.Is(err, jetstream.ErrKeyNotFound) {
		t.Fatalf("expected KV entry purged after last note removed, got err=%v", err)
	}

	// Remembering again after Purge succeeds cleanly.
	n4, err := store.Remember(ctx, alice, NoteScopePersonal, "Re-created after purge.")
	if err != nil || n4.ID == n1.ID || n4.ID == n3.ID {
		t.Fatalf("Remember after purge = (%+v, %v)", n4, err)
	}

	// ForgetAll purges the entry completely and allows future Remember calls.
	if err := store.ForgetAll(ctx, alice); err != nil {
		t.Fatalf("ForgetAll: %v", err)
	}
	if _, err := kv.Get(ctx, userKeyPrefix+SanitizeUserID("alice@corp.example")); !errors.Is(err, jetstream.ErrKeyNotFound) {
		t.Fatalf("expected KV entry gone after ForgetAll, got %v", err)
	}
	if _, err := store.Remember(ctx, alice, NoteScopePersonal, "Fresh start."); err != nil {
		t.Fatalf("Remember after ForgetAll: %v", err)
	}
	if list, err := store.List(ctx, alice); err != nil || len(list) != 1 || list[0].Text != "Fresh start." {
		t.Fatalf("List after ForgetAll+Remember = (%+v, %v)", list, err)
	}
}

func TestKVStoreBoundsAndValidation(t *testing.T) {
	kv := testKV(t)
	ctx := context.Background()
	alice := attributedScope("bounds@corp.example")

	t.Run("nil receiver, zero value, and nil bucket fail closed", func(t *testing.T) {
		for _, tc := range []struct {
			name  string
			store *KVStore
		}{
			{"nil receiver", (*KVStore)(nil)},
			{"zero value", &KVStore{}},
			{"NewKVStore(nil)", NewKVStore(nil)},
		} {
			t.Run(tc.name, func(t *testing.T) {
				if _, err := tc.store.Remember(ctx, alice, NoteScopePersonal, "hi"); !errors.Is(err, ErrNilBucket) {
					t.Fatalf("Remember = %v, want ErrNilBucket", err)
				}
				if _, err := tc.store.Recall(ctx, alice, ""); !errors.Is(err, ErrNilBucket) {
					t.Fatalf("Recall = %v, want ErrNilBucket", err)
				}
				if _, err := tc.store.Forget(ctx, alice, "hi"); !errors.Is(err, ErrNilBucket) {
					t.Fatalf("Forget = %v, want ErrNilBucket", err)
				}
				if err := tc.store.ForgetAll(ctx, alice); !errors.Is(err, ErrNilBucket) {
					t.Fatalf("ForgetAll = %v, want ErrNilBucket", err)
				}
				if _, err := tc.store.List(ctx, alice); !errors.Is(err, ErrNilBucket) {
					t.Fatalf("List = %v, want ErrNilBucket", err)
				}
			})
		}
	})

	t.Run("empty text and invalid scope", func(t *testing.T) {
		store := NewKVStore(kv)
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, "   \n\t "); !errors.Is(err, ErrEmptyNote) {
			t.Fatalf("Remember blank = %v, want ErrEmptyNote", err)
		}
		if _, err := store.Remember(ctx, alice, NoteScope("global"), "hi"); !errors.Is(err, ErrInvalidScope) {
			t.Fatalf("Remember invalid scope = %v, want ErrInvalidScope", err)
		}
	})

	t.Run("note byte limit", func(t *testing.T) {
		store := NewKVStore(kv, WithMaxNoteBytes(20))
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, strings.Repeat("x", 21)); !errors.Is(err, ErrNoteTooLarge) {
			t.Fatalf("Remember oversized note = %v, want ErrNoteTooLarge", err)
		}
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, strings.Repeat("x", 20)); err != nil {
			t.Fatalf("Remember exact-limit note = %v", err)
		}
	})

	t.Run("note count limit", func(t *testing.T) {
		u := attributedScope("count-limit@corp.example")
		store := NewKVStore(kv, WithMaxNotes(3))
		for i := range 3 {
			if _, err := store.Remember(ctx, u, NoteScopePersonal, fmt.Sprintf("note %d", i)); err != nil {
				t.Fatalf("Remember %d: %v", i, err)
			}
		}
		// Updating an existing note at capacity still succeeds.
		if _, err := store.Remember(ctx, u, NoteScopePersonal, "note 1"); err != nil {
			t.Fatalf("upsert existing at limit failed: %v", err)
		}
		// Adding a 4th distinct note is refused.
		if _, err := store.Remember(ctx, u, NoteScopePersonal, "note 3"); !errors.Is(err, ErrNoteLimitReached) {
			t.Fatalf("4th note = %v, want ErrNoteLimitReached", err)
		}
	})

	t.Run("record byte limit", func(t *testing.T) {
		u := attributedScope("record-limit@corp.example")
		store := NewKVStore(kv, WithMaxNotes(50), WithMaxNoteBytes(300), WithMaxRecordBytes(400))
		if _, err := store.Remember(ctx, u, NoteScopePersonal, strings.Repeat("a", 150)); err != nil {
			t.Fatalf("first note failed: %v", err)
		}
		if _, err := store.Remember(ctx, u, NoteScopePersonal, strings.Repeat("b", 200)); !errors.Is(err, ErrRecordTooLarge) {
			t.Fatalf("oversized record = %v, want ErrRecordTooLarge", err)
		}
		// Existing note stays intact.
		list, err := store.List(ctx, u)
		if err != nil || len(list) != 1 {
			t.Fatalf("List after refused write = (%+v, %v), want 1 intact note", list, err)
		}
	})
}

func TestKVStoreConcurrentWritesDoNotClobberNotes(t *testing.T) {
	kv := testKV(t)
	store := NewKVStore(kv)
	ctx := context.Background()
	alice := attributedScope("concurrent@corp.example")

	const writers = 12
	start := make(chan struct{})
	errs := make(chan error, writers)
	var wg sync.WaitGroup
	for i := range writers {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			<-start
			_, err := store.Remember(ctx, alice, NoteScopePersonal, fmt.Sprintf("concurrent note %02d", idx))
			if err != nil {
				errs <- err
			}
		}(i)
	}
	close(start)
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatalf("concurrent Remember failed: %v", err)
	}

	list, err := store.List(ctx, alice)
	if err != nil {
		t.Fatalf("List: %v", err)
	}
	if len(list) != writers {
		t.Fatalf("got %d notes after %d concurrent writers, want %d (clobbered!)", len(list), writers, writers)
	}
	seen := map[string]bool{}
	for _, n := range list {
		seen[n.Text] = true
	}
	for i := range writers {
		want := fmt.Sprintf("concurrent note %02d", i)
		if !seen[want] {
			t.Errorf("missing %q after concurrent writes", want)
		}
	}
}

type beforePurgeKV struct {
	jetstream.KeyValue
	mu     sync.Mutex
	fired  bool
	onHook func()
}

func (w *beforePurgeKV) Purge(ctx context.Context, key string, opts ...jetstream.KVDeleteOpt) error {
	w.mu.Lock()
	run := !w.fired && w.onHook != nil
	w.fired = true
	w.mu.Unlock()
	if run {
		w.onHook()
	}
	return w.KeyValue.Purge(ctx, key, opts...)
}

type alwaysConflictKV struct {
	jetstream.KeyValue
	attempts int
}

func (w *alwaysConflictKV) Create(context.Context, string, []byte, ...jetstream.KVCreateOpt) (uint64, error) {
	w.attempts++
	return 0, jetstream.ErrKeyExists
}

func (w *alwaysConflictKV) Update(context.Context, string, []byte, uint64) (uint64, error) {
	w.attempts++
	return 0, jetstream.ErrKeyRevisionMismatch
}

func (w *alwaysConflictKV) Purge(context.Context, string, ...jetstream.KVDeleteOpt) error {
	w.attempts++
	return jetstream.ErrKeyRevisionMismatch
}

func TestKVStoreForgetLastNoteCASConflictRetriesAndPreservesConcurrentRemember(t *testing.T) {
	kv := testKV(t)
	ctx := context.Background()
	alice := attributedScope("cas-forget@corp.example")

	baseStore := NewKVStore(kv)
	first, err := baseStore.Remember(ctx, alice, NoteScopePersonal, "old note to forget")
	if err != nil {
		t.Fatalf("Remember first: %v", err)
	}

	var concurrentErr error
	wrapped := &beforePurgeKV{
		KeyValue: kv,
		onHook: func() {
			_, concurrentErr = baseStore.Remember(ctx, alice, NoteScopePersonal, "concurrently remembered note")
		},
	}
	racedStore := NewKVStore(wrapped)

	// Forget initially sees only first and tries kv.Purge(..., LastRevision(rev)).
	// The hook inserts a second note before Purge executes, so NATS returns
	// ErrKeyRevisionMismatch; Forget retries, removes only first, and keeps the
	// concurrently added note.
	removed, err := racedStore.Forget(ctx, alice, first.ID)
	if concurrentErr != nil {
		t.Fatalf("concurrent Remember failed: %v", concurrentErr)
	}
	if err != nil || removed != 1 {
		t.Fatalf("Forget under Purge CAS conflict = (%d, %v), want (1, nil)", removed, err)
	}
	list, err := baseStore.List(ctx, alice)
	if err != nil {
		t.Fatalf("List: %v", err)
	}
	if len(list) != 1 || list[0].Text != "concurrently remembered note" {
		t.Fatalf("List after CAS retry = %+v, want only concurrently remembered note", list)
	}
}

func TestKVStoreConcurrentRememberAndForget(t *testing.T) {
	kv := testKV(t)
	store := NewKVStore(kv)
	ctx := context.Background()
	alice := attributedScope("concurrent-mix@corp.example")

	const n = 8
	for i := range n {
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, fmt.Sprintf("drop-me-%02d", i)); err != nil {
			t.Fatalf("seed Remember %d: %v", i, err)
		}
	}

	start := make(chan struct{})
	errs := make(chan error, n*2)
	var wg sync.WaitGroup
	for i := range n {
		wg.Add(2)
		go func(idx int) {
			defer wg.Done()
			<-start
			if _, err := store.Remember(ctx, alice, NoteScopePersonal, fmt.Sprintf("keep-me-%02d", idx)); err != nil {
				errs <- err
			}
		}(i)
		go func(idx int) {
			defer wg.Done()
			<-start
			if _, err := store.Forget(ctx, alice, fmt.Sprintf("drop-me-%02d", idx)); err != nil {
				errs <- err
			}
		}(i)
	}
	close(start)
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatalf("concurrent Remember/Forget failed: %v", err)
	}

	list, err := store.List(ctx, alice)
	if err != nil {
		t.Fatalf("List: %v", err)
	}
	if len(list) != n {
		t.Fatalf("List has %d notes, want %d: %+v", len(list), n, list)
	}
	for _, note := range list {
		if !strings.HasPrefix(note.Text, "keep-me-") {
			t.Errorf("unexpected surviving note: %+v", note)
		}
	}
}

func TestKVStoreContendedExhaustsRetries(t *testing.T) {
	kv := testKV(t)
	ctx := context.Background()
	alice := attributedScope("contended@corp.example")

	t.Run("Remember returns ErrContended", func(t *testing.T) {
		ckv := &alwaysConflictKV{KeyValue: kv}
		store := NewKVStore(ckv)
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, "always conflicts"); !errors.Is(err, ErrContended) {
			t.Fatalf("Remember = %v, want ErrContended", err)
		}
		if ckv.attempts != maxCASAttempts {
			t.Fatalf("attempts = %d, want %d", ckv.attempts, maxCASAttempts)
		}
	})

	t.Run("Forget returns ErrContended", func(t *testing.T) {
		baseStore := NewKVStore(kv)
		if _, err := baseStore.Remember(ctx, alice, NoteScopePersonal, "seeded note"); err != nil {
			t.Fatalf("seed Remember: %v", err)
		}
		ckv := &alwaysConflictKV{KeyValue: kv}
		store := NewKVStore(ckv)
		if _, err := store.Forget(ctx, alice, "seeded"); !errors.Is(err, ErrContended) {
			t.Fatalf("Forget = %v, want ErrContended", err)
		}
		if ckv.attempts != maxCASAttempts {
			t.Fatalf("attempts = %d, want %d", ckv.attempts, maxCASAttempts)
		}
	})
}

func TestKVStoreFromOpener(t *testing.T) {
	kv := testKV(t)
	ctx := context.Background()
	alice := attributedScope("opener@corp.example")

	t.Run("opens fresh handle per operation", func(t *testing.T) {
		calls := 0
		store := NewKVStoreFromOpener(func(context.Context) (jetstream.KeyValue, error) {
			calls++
			return kv, nil
		})
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, "via opener"); err != nil {
			t.Fatalf("Remember: %v", err)
		}
		list, err := store.List(ctx, alice)
		if err != nil || len(list) != 1 || list[0].Text != "via opener" {
			t.Fatalf("List = (%+v, %v), want 1 note", list, err)
		}
		if calls != 2 {
			t.Fatalf("opener calls = %d, want 2", calls)
		}
	})

	t.Run("propagates opener error", func(t *testing.T) {
		wantErr := errors.New("bucket unreachable")
		store := NewKVStoreFromOpener(func(context.Context) (jetstream.KeyValue, error) {
			return nil, wantErr
		})
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, "hi"); !errors.Is(err, wantErr) {
			t.Fatalf("Remember = %v, want %v", err, wantErr)
		}
		if _, err := store.Recall(ctx, alice, ""); !errors.Is(err, wantErr) {
			t.Fatalf("Recall = %v, want %v", err, wantErr)
		}
		if _, err := store.Forget(ctx, alice, "hi"); !errors.Is(err, wantErr) {
			t.Fatalf("Forget = %v, want %v", err, wantErr)
		}
		if err := store.ForgetAll(ctx, alice); !errors.Is(err, wantErr) {
			t.Fatalf("ForgetAll = %v, want %v", err, wantErr)
		}
		if _, err := store.List(ctx, alice); !errors.Is(err, wantErr) {
			t.Fatalf("List = %v, want %v", err, wantErr)
		}
	})

	t.Run("opener returning nil handle fails closed with ErrNilBucket", func(t *testing.T) {
		store := NewKVStoreFromOpener(func(context.Context) (jetstream.KeyValue, error) {
			return nil, nil
		})
		if _, err := store.Remember(ctx, alice, NoteScopePersonal, "hi"); !errors.Is(err, ErrNilBucket) {
			t.Fatalf("Remember = %v, want ErrNilBucket", err)
		}
	})
}

func TestLibUserMemoryConstantParity(t *testing.T) {
	t.Parallel()
	if lib.UserMemoryMaxEntryBytes != DefaultMaxNoteBytes {
		t.Errorf("lib.UserMemoryMaxEntryBytes = %d, want DefaultMaxNoteBytes (%d)", lib.UserMemoryMaxEntryBytes, DefaultMaxNoteBytes)
	}
	if lib.UserMemoryAnswerMaxEntries != DefaultMaxNotesPerUser {
		t.Errorf("lib.UserMemoryAnswerMaxEntries = %d, want DefaultMaxNotesPerUser (%d)", lib.UserMemoryAnswerMaxEntries, DefaultMaxNotesPerUser)
	}
	if lib.UserMemoryAnswerMaxTotalBytes != DefaultMaxUserRecordBytes {
		t.Errorf("lib.UserMemoryAnswerMaxTotalBytes = %d, want DefaultMaxUserRecordBytes (%d)", lib.UserMemoryAnswerMaxTotalBytes, DefaultMaxUserRecordBytes)
	}
	if lib.UserMemoryStateAttributed != string(StateAttributed) {
		t.Errorf("lib.UserMemoryStateAttributed = %q, want %q", lib.UserMemoryStateAttributed, StateAttributed)
	}
	if lib.UserMemoryStateSharedSpace != string(StateSharedSpace) {
		t.Errorf("lib.UserMemoryStateSharedSpace = %q, want %q", lib.UserMemoryStateSharedSpace, StateSharedSpace)
	}
	if lib.UserMemoryStateUnattributable != string(StateUnattributable) {
		t.Errorf("lib.UserMemoryStateUnattributable = %q, want %q", lib.UserMemoryStateUnattributable, StateUnattributable)
	}
	if lib.UserMemoryStateUnattended != string(StateUnattended) {
		t.Errorf("lib.UserMemoryStateUnattended = %q, want %q", lib.UserMemoryStateUnattended, StateUnattended)
	}
	if lib.UserMemoryScopePersonal != string(NoteScopePersonal) {
		t.Errorf("lib.UserMemoryScopePersonal = %q, want %q", lib.UserMemoryScopePersonal, NoteScopePersonal)
	}
	if lib.UserMemoryScopeShared != string(NoteScopeShared) {
		t.Errorf("lib.UserMemoryScopeShared = %q, want %q", lib.UserMemoryScopeShared, NoteScopeShared)
	}
}
