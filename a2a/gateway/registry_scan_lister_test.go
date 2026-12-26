package gateway

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"
)

// sessionListerKeys is more keys than the bucket's lister buffers (256), as
// in #8810, and more than the fake's listerBuffer.
const sessionListerKeys = 256 + 50

// A scan whose context ends mid-listing stops reading, and the lister, which
// checks the context before a send but not during it, is still blocked on a
// full channel. The
// listing drains it, so its goroutine ends instead of staying blocked for the
// life of the process (#8810).
func TestAScanStoppedMidListingDrainsTheLister(t *testing.T) {
	t.Parallel()
	ctx, cancelScan := context.WithCancel(context.Background())
	defer cancelScan()
	kv := &listerKV{start: func(context.Context) *fakeLister {
		l := &fakeLister{keys: make(chan string, listerBuffer), done: make(chan struct{})}
		go func() {
			defer close(l.done)
			defer close(l.keys)
			for i := 0; i < sessionListerKeys; i++ {
				if i == listerBuffer/2 {
					cancelScan() // the scan's context ends mid-listing
				}
				l.keys <- fmt.Sprintf("sessions.s%03d", i)
			}
		}()
		return l
	}}
	keys, err := listSessionKeys(ctx, kv)
	if !errors.Is(err, context.Canceled) || keys != nil {
		t.Fatalf("listSessionKeys = %d keys, %v; want none and the context's error", len(keys), err)
	}
	select {
	case <-kv.got.done:
	case <-time.After(5 * time.Second):
		t.Fatal("the lister is still blocked on a send after the scan stopped: the channel was not drained")
	}
}

// A listing that runs to the end returns every key, in the order the lister
// sent them: ScanSessions sorts them itself.
func TestAFullSessionListingReturnsEveryKey(t *testing.T) {
	t.Parallel()
	kv := &listerKV{start: func(context.Context) *fakeLister {
		l := &fakeLister{keys: make(chan string, listerBuffer), done: make(chan struct{})}
		go func() {
			defer close(l.done)
			defer close(l.keys)
			for i := 0; i < sessionListerKeys; i++ {
				l.keys <- fmt.Sprintf("sessions.s%03d", i)
			}
		}()
		return l
	}}
	keys, err := listSessionKeys(context.Background(), kv)
	if err != nil || len(keys) != sessionListerKeys {
		t.Fatalf("listSessionKeys = %d keys, %v; want %d", len(keys), err, sessionListerKeys)
	}
	if keys[0] != "sessions.s000" || keys[len(keys)-1] != fmt.Sprintf("sessions.s%03d", sessionListerKeys-1) {
		t.Fatalf("keys run %q..%q, want every key the lister sent", keys[0], keys[len(keys)-1])
	}
	select {
	case <-kv.got.done:
	case <-time.After(5 * time.Second):
		t.Fatal("the lister did not finish")
	}
}

// feedbackListerKV is listerKV for the feedback export: it lists every key
// through ListKeys, and refuses every read.
type feedbackListerKV struct{ *listerKV }

func (k feedbackListerKV) ListKeys(ctx context.Context, _ ...jetstream.WatchOpt) (jetstream.KeyLister, error) {
	k.got = k.start(ctx)
	return k.got, nil
}

var errFeedbackReadRefused = errors.New("read refused")

func (k feedbackListerKV) Get(context.Context, string) (jetstream.KeyValueEntry, error) {
	return nil, errFeedbackReadRefused
}

// A feedback export whose first rating can't be read returns the error with
// no key lister left blocked: every key is read, and the channel drained,
// before any rating is (#8810).
func TestAFeedbackExportThatFailsARatingLeavesNoListerBlocked(t *testing.T) {
	t.Parallel()
	kv := feedbackListerKV{&listerKV{start: func(context.Context) *fakeLister {
		l := &fakeLister{keys: make(chan string, listerBuffer), done: make(chan struct{})}
		go func() {
			defer close(l.done)
			defer close(l.keys)
			for i := 0; i < sessionListerKeys; i++ {
				l.keys <- fmt.Sprintf("feedback.r%03d", i)
			}
		}()
		return l
	}}}
	var out bytes.Buffer
	n, err := exportFeedback(context.Background(), kv, 0, time.Now(), &out, io.Discard)
	if n != 0 || err == nil || !strings.Contains(err.Error(), errFeedbackReadRefused.Error()) {
		t.Fatalf("exportFeedback = %d, %v; want 0 and the read's error", n, err)
	}
	select {
	case <-kv.got.done:
	case <-time.After(5 * time.Second):
		t.Fatal("the lister is still blocked on a send after the export returned: the channel was not drained")
	}
}
