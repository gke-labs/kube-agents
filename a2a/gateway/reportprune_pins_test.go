package gateway

import (
	"context"
	"fmt"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Pins for two parts of the stored-report prune that the pass's own tests
// do not decide on their own (#8904): deleteReport's early return on a
// moved revision above term 0, and listReportKeys stopping its lister by a
// cancel and a drain. The drain pin matches the bucket's own lister, which a
// send to a full channel blocks outside any select. The cancel pin is for a
// lister whose Stop does not reach its goroutine: the bucket's lister also
// ends on Stop (it unsubscribes, closing the updates its goroutine selects
// on), so against it the cancel is a second way out, not the only one.

// deleteRecordingKV is a session-state bucket that counts the deletes a
// caller sends, so a test can tell a delete the code chose not to send from
// one the server refused.
type deleteRecordingKV struct {
	jetstream.KeyValue
	deletes atomic.Int32
}

func (k *deleteRecordingKV) Delete(ctx context.Context, key string, opts ...jetstream.KVDeleteOpt) error {
	k.deletes.Add(1)
	return k.KeyValue.Delete(ctx, key, opts...)
}

// Purge counts too: it is a delete by another name, and the bucket's own
// Purge reaches Delete on the unwrapped type, which the count above would miss.
func (k *deleteRecordingKV) Purge(ctx context.Context, key string, opts ...jetstream.KVDeleteOpt) error {
	k.deletes.Add(1)
	return k.KeyValue.Purge(ctx, key, opts...)
}

// Above term 0, a row whose revision moved since the pass read it is left
// without a delete being sent: the early return decides, not the server's
// LastRevision refusal, which would give the same count.
func TestAboveTermZeroAMovedRowIsNotSentADelete(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	kv := reportKV(t, r)
	reg := NewRegistry(r.client)
	if _, err := reg.BeginTerm(ctx); err != nil {
		t.Fatal(err)
	}
	now := time.Date(2026, 11, 23, 9, 0, 0, 0, time.UTC)
	key := seedReportRow(t, kv, lib.ReportRecord{Text: "read", Source: lib.ReportSourceRelay, PostedAt: now, ChatID: "D", ThreadID: "1"})
	entry, err := kv.Get(ctx, key)
	if err != nil {
		t.Fatal(err)
	}
	read := entry.Revision()
	seedReportRow(t, kv, lib.ReportRecord{Text: "moved", Source: lib.ReportSourceRelay, PostedAt: now, ChatID: "D", ThreadID: "1"})

	recording := &deleteRecordingKV{KeyValue: kv}
	deleted, err := reg.deleteReport(ctx, recording, key, read)
	if err != nil || deleted {
		t.Fatalf("deleteReport = %v %v, want false: the row moved after the read", deleted, err)
	}
	if n := recording.deletes.Load(); n != 0 {
		t.Fatalf("%d delete(s) sent for a row whose revision moved, want none: the fenced read already saw it move", n)
	}
	if rec, ok := readReportRow(t, kv, key); !ok || rec.Text != "moved" {
		t.Fatalf("row = %+v %v, want the rewrite kept", rec, ok)
	}
}

// fakeLister is a key lister whose goroutine sends on a buffered channel,
// as the bucket's does.
type fakeLister struct {
	keys chan string
	done chan struct{}
}

func (l *fakeLister) Keys() <-chan string { return l.keys }

// Stop does nothing, so the cancel and the drain are tested on their own.
func (l *fakeLister) Stop() error { return nil }

// listerKV hands listReportKeys or listSessionKeys a fakeLister started by
// start, with the context the listing passed it.
type listerKV struct {
	jetstream.KeyValue
	start func(ctx context.Context) *fakeLister
	got   *fakeLister
}

func (k *listerKV) ListKeysFiltered(ctx context.Context, filters ...string) (jetstream.KeyLister, error) {
	k.got = k.start(ctx)
	return k.got, nil
}

// listerBuffer is the fake lister's channel capacity: any size short of what
// is left to send once listReportKeys stops reading.
const listerBuffer = 16

// The drain: a lister blocked on a send to a full channel, which watches no
// context, is freed only by reading the channel until it closes. A cancel
// alone would leave it blocked for the life of the process.
func TestStoppingTheListerDrainsAChannelItIsBlockedOn(t *testing.T) {
	t.Parallel()
	kv := &listerKV{start: func(ctx context.Context) *fakeLister {
		l := &fakeLister{keys: make(chan string, listerBuffer), done: make(chan struct{})}
		go func() {
			defer close(l.done)
			defer close(l.keys)
			for i := 0; i < reportPruneListMax+listerBuffer+50; i++ {
				l.keys <- fmt.Sprintf("report.k%d", i)
			}
		}()
		return l
	}}
	keys, err := listReportKeys(context.Background(), kv)
	if err != nil || len(keys) != reportPruneListMax {
		t.Fatalf("listReportKeys = %d keys %v, want %d", len(keys), err, reportPruneListMax)
	}
	select {
	case <-kv.got.done:
	case <-time.After(5 * time.Second):
		t.Fatal("the lister is still blocked on a send after listReportKeys returned: the channel was not drained")
	}
}

// The cancel: a lister that sends until its context ends, and whose Stop
// does not reach it, never closes its channel unless that context is
// cancelled, so draining it alone would read forever.
func TestStoppingTheListerCancelsALiveSource(t *testing.T) {
	t.Parallel()
	// Ends the producer when the test does, so a failing run does not leave
	// it spinning against listReportKeys' drain for the rest of the binary.
	quit := make(chan struct{})
	t.Cleanup(func() { close(quit) })
	kv := &listerKV{start: func(ctx context.Context) *fakeLister {
		l := &fakeLister{keys: make(chan string, listerBuffer), done: make(chan struct{})}
		go func() {
			defer close(l.done)
			defer close(l.keys)
			for i := 0; ; i++ {
				select {
				case <-ctx.Done():
					return
				case <-quit:
					return
				case l.keys <- fmt.Sprintf("report.k%d", i):
				}
			}
		}()
		return l
	}}
	returned := make(chan error, 1)
	go func() {
		keys, err := listReportKeys(context.Background(), kv)
		if err == nil && len(keys) != reportPruneListMax {
			err = fmt.Errorf("got %d keys, want %d", len(keys), reportPruneListMax)
		}
		returned <- err
	}()
	select {
	case err := <-returned:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("listReportKeys did not return: the lister's context was not cancelled, so the drain never ended")
	}
	select {
	case <-kv.got.done:
	case <-time.After(5 * time.Second):
		t.Fatal("the lister goroutine did not end")
	}
}
