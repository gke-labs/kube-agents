package gateway

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// laggingKV is the session-state bucket as a replica that has not applied
// the latest write answers it: before each write it keeps the key's entry
// as it stood (nil for none), and while lag is above zero a read is
// answered with that copy, one read per unit of lag.
type laggingKV struct {
	jetstream.KeyValue
	mu   sync.Mutex
	prev map[string]jetstream.KeyValueEntry
	lag  int
}

func (k *laggingKV) keep(ctx context.Context, key string) {
	entry, err := k.KeyValue.Get(ctx, key)
	if err != nil {
		entry = nil
	}
	k.mu.Lock()
	defer k.mu.Unlock()
	if k.prev == nil {
		k.prev = map[string]jetstream.KeyValueEntry{}
	}
	k.prev[key] = entry
}

func (k *laggingKV) Put(ctx context.Context, key string, value []byte) (uint64, error) {
	k.keep(ctx, key)
	return k.KeyValue.Put(ctx, key, value)
}

func (k *laggingKV) Update(ctx context.Context, key string, value []byte, rev uint64) (uint64, error) {
	k.keep(ctx, key)
	return k.KeyValue.Update(ctx, key, value, rev)
}

func (k *laggingKV) Create(ctx context.Context, key string, value []byte, opts ...jetstream.KVCreateOpt) (uint64, error) {
	k.keep(ctx, key)
	return k.KeyValue.Create(ctx, key, value, opts...)
}

func (k *laggingKV) Get(ctx context.Context, key string) (jetstream.KeyValueEntry, error) {
	k.mu.Lock()
	if k.lag > 0 {
		if entry, ok := k.prev[key]; ok {
			k.lag--
			k.mu.Unlock()
			if entry == nil {
				return nil, jetstream.ErrKeyNotFound
			}
			return entry, nil
		}
	}
	k.mu.Unlock()
	return k.KeyValue.Get(ctx, key)
}

func (k *laggingKV) lagFor(n int) {
	k.mu.Lock()
	defer k.mu.Unlock()
	k.lag = n
}

// laggingRegistry is a registry on the rig's bus whose bucket reads can lag
// its writes.
func laggingRegistry(t *testing.T, r *rig) (*Registry, *laggingKV) {
	t.Helper()
	reg := NewRegistry(r.client)
	lag := &laggingKV{}
	reg.wrapKV = func(kv jetstream.KeyValue) jetstream.KeyValue {
		lag.KeyValue = kv
		return lag
	}
	return reg, lag
}

// A read after this gateway's own write never returns the record as it was
// before the write, though the replica answering is behind: the read waits
// for the revision this process wrote.
func TestARecordReadAfterAWriteIsNeverOlderThanTheWrite(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg, lag := laggingRegistry(t, r)
	const key = "discord:g/fresh"
	if err := reg.Put(ctx, &SessionRecord{Key: key, Addressee: "first"}); err != nil {
		t.Fatal(err)
	}
	rec, err := reg.Get(ctx, key)
	if err != nil || rec == nil {
		t.Fatalf("Get = %+v %v", rec, err)
	}
	rec.Addressee = "second"
	if err := reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	lag.lagFor(2)
	got, err := reg.Get(ctx, key)
	if err != nil || got == nil || got.Addressee != "second" {
		t.Fatalf("Get after the write = %+v %v, want the record as written", got, err)
	}

	// A record this process created reads as present, not as the absence a
	// lagging replica still answers with.
	const fresh = "discord:g/created"
	if err := reg.Put(ctx, &SessionRecord{Key: fresh, Addressee: "new"}); err != nil {
		t.Fatal(err)
	}
	lag.lagFor(2)
	if got, err := reg.Get(ctx, fresh); err != nil || got == nil || got.Addressee != "new" {
		t.Fatalf("Get of a created record = %+v %v, want it", got, err)
	}
}

// A read that stays behind the revision this process wrote fails rather
// than return the older record: a caller writes from what it read.
func TestARecordReadThatStaysBehindFails(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg, lag := laggingRegistry(t, r)
	const key = "discord:g/behind"
	if err := reg.Put(ctx, &SessionRecord{Key: key, Addressee: "first"}); err != nil {
		t.Fatal(err)
	}
	rec, _ := reg.Get(ctx, key)
	rec.Addressee = "second"
	if err := reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	lag.lagFor(1 << 20)
	if got, err := reg.Get(ctx, key); !errors.Is(err, ErrRecordBehind) {
		t.Fatalf("Get = %+v %v, want ErrRecordBehind", got, err)
	}
}

// A record written from a copy read before another write is refused, not
// written over the newer one, at term 0 and above it; the newer write stays.
func TestAWriteFromAStaleCopyIsRefused(t *testing.T) {
	t.Parallel()
	for _, termed := range []bool{false, true} {
		name := "term0"
		if termed {
			name = "termed"
		}
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r := startRig(t)
			ctx := context.Background()
			reg := NewRegistry(r.client)
			if termed {
				if _, err := reg.BeginTerm(ctx); err != nil {
					t.Fatal(err)
				}
			}
			const key = "discord:g/cas"
			if err := reg.Put(ctx, &SessionRecord{Key: key, Addressee: "start"}); err != nil {
				t.Fatal(err)
			}
			a, _ := reg.Get(ctx, key)
			b, _ := reg.Get(ctx, key)
			a.Addressee = "a's"
			if err := reg.Put(ctx, a); err != nil {
				t.Fatalf("the first write: %v", err)
			}
			b.ContextID = "b's"
			if err := reg.Put(ctx, b); !errors.Is(err, ErrRecordChanged) {
				t.Fatalf("a write from the stale copy = %v, want ErrRecordChanged", err)
			}
			got, _ := reg.Get(ctx, key)
			if got.Addressee != "a's" || got.ContextID == "b's" {
				t.Fatalf("stored = %+v, want the first write kept and the stale one refused", got)
			}
			// The refused writer retries from a fresh read: both writes stand.
			got.ContextID = "b's"
			if err := reg.Put(ctx, got); err != nil {
				t.Fatalf("the retry from a fresh read: %v", err)
			}
			if both, _ := reg.Get(ctx, key); both.Addressee != "a's" || both.ContextID != "b's" {
				t.Fatalf("after the retry = %+v, want both writes", both)
			}
			a, _ = reg.Get(ctx, key)
			// One copy written twice in a row, with no read between, is not
			// stale to itself: a write moves the copy to its new revision.
			a.ContextID = "a's first"
			if err := reg.Put(ctx, a); err != nil {
				t.Fatalf("a write of a fresh copy: %v", err)
			}
			a.ContextID = "a's again"
			if err := reg.Put(ctx, a); err != nil {
				t.Fatalf("a second write of the same copy: %v", err)
			}
		})
	}
}

// Above term 0, a stale copy whose record a newer term has written is
// refused as fenced, the stronger refusal, not as merely changed.
func TestAStaleCopyANewerTermWroteIsFenced(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	old, cur := NewRegistry(r.client), NewRegistry(r.client)
	if _, err := old.BeginTerm(ctx); err != nil {
		t.Fatal(err)
	}
	const key = "discord:g/fence"
	if err := old.Put(ctx, &SessionRecord{Key: key, Addressee: "old"}); err != nil {
		t.Fatal(err)
	}
	stale, _ := old.Get(ctx, key)
	if _, err := cur.BeginTerm(ctx); err != nil {
		t.Fatal(err)
	}
	newer, _ := cur.Get(ctx, key)
	newer.Addressee = "new leader's"
	if err := cur.Put(ctx, newer); err != nil {
		t.Fatal(err)
	}
	stale.ContextID = "deposed"
	if err := old.Put(ctx, stale); !errors.Is(err, ErrFenced) {
		t.Fatalf("a deposed write from a stale copy = %v, want ErrFenced", err)
	}
}

// withRetry gives up at once on a stale copy: writing it again can only be
// refused again.
func TestWithRetryStopsAtAStaleCopy(t *testing.T) {
	calls := 0
	err := withRetry(context.Background(), 5, func() error {
		calls++
		return ErrRecordChanged
	})
	if !errors.Is(err, ErrRecordChanged) || calls != 1 {
		t.Fatalf("withRetry = %v after %d calls, want ErrRecordChanged after 1", err, calls)
	}
}

// A relay batch whose record write is refused as stale stores nothing over
// the newer record and says so; its posts are out, so it is not rendered
// again.
func TestARelayBatchRefusedAsStaleKeepsTheNewerRecord(t *testing.T) {
	t.Parallel()
	logs := &syncBuffer{}
	r := startRigWithLogger(t, nil, slog.New(slog.NewJSONHandler(logs, nil)))
	const thread = "slack:C21/2100.1"
	rec := seedFixedRouteTask(t, r, thread, time.Minute)
	if err := r.g.reg.IndexTask(context.Background(), rec.ActiveTask.TaskID, thread); err != nil {
		t.Fatal(err)
	}
	var refused atomic.Bool
	// Runs on the gateway's goroutine, so it touches nothing of t.
	r.g.reg.beforePut = func(w *SessionRecord) error {
		if w.Key == thread && refused.CompareAndSwap(false, true) {
			return fmt.Errorf("session %s: %w", w.Key, ErrRecordChanged)
		}
		return nil
	}
	if err := seededExec(t, r, rec).PublishStatus(context.Background(), lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the stale write's line", func() bool {
		return strings.Contains(logs.String(), "relay: record changed since the batch read it")
	})
	got, _ := r.g.reg.Get(context.Background(), thread)
	if got == nil || got.ActiveTask == nil || got.ActiveTask.TaskID != rec.ActiveTask.TaskID {
		t.Fatalf("stored = %+v, want the record as it was: the refused batch wrote over it", got)
	}
	if strings.Contains(logs.String(), `"msg":"relay: session record write failed"`) {
		t.Fatal("the stale write was logged as a generic write failure")
	}
}

// A newer term's write landing between a stale copy's fence check and its
// write is reported as fenced, not as merely changed: the conflict is
// checked against the term again.
func TestAStaleCopyWhoseRaceANewerTermWonIsFenced(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	old, cur := NewRegistry(r.client), NewRegistry(r.client)
	if _, err := old.BeginTerm(ctx); err != nil {
		t.Fatal(err)
	}
	const key = "discord:g/race"
	if err := old.Put(ctx, &SessionRecord{Key: key, Addressee: "old"}); err != nil {
		t.Fatal(err)
	}
	stale, _ := old.Get(ctx, key)
	once := false
	old.afterCheck = func() {
		if once {
			return
		}
		once = true
		if _, err := cur.BeginTerm(ctx); err != nil {
			t.Error(err)
		}
		newer, _ := cur.Get(ctx, key)
		newer.Addressee = "new leader's"
		if err := cur.Put(ctx, newer); err != nil {
			t.Errorf("the new leader's write: %v", err)
		}
	}
	stale.ContextID = "deposed"
	if err := old.Put(ctx, stale); !errors.Is(err, ErrFenced) {
		t.Fatalf("a stale write that lost to a newer term = %v, want ErrFenced", err)
	}
}

// After this process deletes a record, a read finds none at once: it waits
// for no revision, and a copy of the deleted record can't be written back.
func TestARecordReadAfterItsDeleteFindsNone(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := NewRegistry(r.client)
	const key = "discord:g/deleted"
	if err := reg.Put(ctx, &SessionRecord{Key: key, Addressee: "a"}); err != nil {
		t.Fatal(err)
	}
	copyBefore, _ := reg.Get(ctx, key)
	if err := reg.DeleteSession(ctx, key); err != nil {
		t.Fatal(err)
	}
	if got, err := reg.Get(ctx, key); err != nil || got != nil {
		t.Fatalf("Get after the delete = %+v %v, want none", got, err)
	}
	if err := reg.Put(ctx, copyBefore); !errors.Is(err, ErrRecordChanged) {
		t.Fatalf("writing back a copy of the deleted record = %v, want ErrRecordChanged", err)
	}
}

// A record a scan read carries its revision: written after a newer write,
// it is refused, as a copy Get read is.
func TestAScannedCopyIsWrittenOnlyOverItsRevision(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := NewRegistry(r.client)
	const key = "discord:g/scanned"
	if err := reg.Put(ctx, &SessionRecord{Key: key, Addressee: "a"}); err != nil {
		t.Fatal(err)
	}
	var scanned *SessionRecord
	if _, _, err := reg.ScanSessions(ctx, "", func(rec *SessionRecord) (bool, error) {
		if rec.Key == key {
			scanned = rec
		}
		return true, nil
	}); err != nil || scanned == nil {
		t.Fatalf("scan = %+v %v", scanned, err)
	}
	newer, _ := reg.Get(ctx, key)
	newer.Addressee = "newer"
	if err := reg.Put(ctx, newer); err != nil {
		t.Fatal(err)
	}
	scanned.ContextID = "from the scan"
	if err := reg.Put(ctx, scanned); !errors.Is(err, ErrRecordChanged) {
		t.Fatalf("writing the scanned copy over a newer write = %v, want ErrRecordChanged", err)
	}
}

// timeoutKV stores the next write and then reports it failed, as a write
// whose reply timed out after the server applied it.
type timeoutKV struct {
	jetstream.KeyValue
	failNext atomic.Bool
}

var errReplyTimeout = errors.New("nats: timeout")

func (k *timeoutKV) Update(ctx context.Context, key string, value []byte, rev uint64) (uint64, error) {
	n, err := k.KeyValue.Update(ctx, key, value, rev)
	if err == nil && k.failNext.CompareAndSwap(true, false) {
		return 0, errReplyTimeout
	}
	return n, err
}

// A write that landed though its reply was lost is not refused as stale when
// it is tried again: the stored record is this write, so the copy takes its
// revision and goes on, and its next write lands too.
func TestAWriteThatLandedBeforeItsReplyWasLostIsNotStale(t *testing.T) {
	t.Parallel()
	for _, termed := range []bool{false, true} {
		name := "term0"
		if termed {
			name = "termed"
		}
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r := startRig(t)
			ctx := context.Background()
			reg := NewRegistry(r.client)
			tk := &timeoutKV{}
			reg.wrapKV = func(kv jetstream.KeyValue) jetstream.KeyValue {
				tk.KeyValue = kv
				return tk
			}
			if termed {
				if _, err := reg.BeginTerm(ctx); err != nil {
					t.Fatal(err)
				}
			}
			const key = "discord:g/lost-reply"
			if err := reg.Put(ctx, &SessionRecord{Key: key, Addressee: "start"}); err != nil {
				t.Fatal(err)
			}
			rec, _ := reg.Get(ctx, key)
			rec.Addressee = "landed"
			tk.failNext.Store(true)
			err := withRetry(ctx, kvRetryAttempts, func() error { return reg.Put(ctx, rec) })
			if err != nil {
				t.Fatalf("the write tried again after its lost reply = %v, want it taken as written", err)
			}
			rec.ContextID = "next"
			if err := reg.Put(ctx, rec); err != nil {
				t.Fatalf("the copy's next write: %v", err)
			}
			if got, _ := reg.Get(ctx, key); got.Addressee != "landed" || got.ContextID != "next" {
				t.Fatalf("stored = %+v, want both writes", got)
			}
		})
	}
}

// A record that stays absent past the wait, though this process wrote it,
// was deleted some other way (by hand): the read fails once, and the next
// read waits for nothing and finds none.
func TestARecordDeletedBehindTheRegistrysBackReadsAsNoneAfterOneFailure(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	reg := NewRegistry(r.client)
	const key = "discord:g/hand-deleted"
	if err := reg.Put(ctx, &SessionRecord{Key: key, Addressee: "a"}); err != nil {
		t.Fatal(err)
	}
	if err := reportKV(t, r).Delete(ctx, kvKey(key)); err != nil {
		t.Fatal(err)
	}
	if _, err := reg.Get(ctx, key); !errors.Is(err, ErrRecordBehind) {
		t.Fatalf("the first read = %v, want ErrRecordBehind", err)
	}
	if got, err := reg.Get(ctx, key); err != nil || got != nil {
		t.Fatalf("the next read = %+v %v, want none", got, err)
	}
}

// A deposed gateway's copy read at a newer term's revision is refused as
// fenced, though its fence check read a lagging replica that still shows its
// own term: the check covers the epoch at the revision written over, which
// is the copy's own.
func TestACopyOfANewerTermsRecordIsFencedThoughTheCheckReadsBehind(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	old, lag := laggingRegistry(t, r)
	cur := NewRegistry(r.client)
	if _, err := old.BeginTerm(ctx); err != nil {
		t.Fatal(err)
	}
	const key = "discord:g/deposed-copy"
	if err := old.Put(ctx, &SessionRecord{Key: key, Addressee: "old"}); err != nil {
		t.Fatal(err)
	}
	kv := reportKV(t, r)
	recBefore, err := kv.Get(ctx, kvKey(key))
	if err != nil {
		t.Fatal(err)
	}
	termBefore, err := kv.Get(ctx, termKey)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := cur.BeginTerm(ctx); err != nil {
		t.Fatal(err)
	}
	newer, _ := cur.Get(ctx, key)
	newer.Addressee = "new leader's"
	if err := cur.Put(ctx, newer); err != nil {
		t.Fatal(err)
	}
	copyOfNewer, err := old.Get(ctx, key)
	if err != nil || copyOfNewer.Addressee != "new leader's" {
		t.Fatalf("the deposed gateway's read = %+v %v", copyOfNewer, err)
	}
	// Its fence reads now answer from before the new term.
	lag.mu.Lock()
	lag.prev = map[string]jetstream.KeyValueEntry{kvKey(key): recBefore, termKey: termBefore}
	lag.lag = 1 << 20
	lag.mu.Unlock()
	copyOfNewer.ContextID = "deposed"
	if err := old.Put(ctx, copyOfNewer); !errors.Is(err, ErrFenced) {
		t.Fatalf("a deposed write over a newer term's revision = %v, want ErrFenced", err)
	}
	lag.lagFor(0)
	if got, _ := cur.Get(ctx, key); got.ContextID == "deposed" {
		t.Fatalf("stored = %+v: the deposed write landed", got)
	}
}
