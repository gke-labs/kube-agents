package dispatch

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// Any permit has its end published, a later one included.
func TestCarriesAnyPermit(t *testing.T) {
	t.Parallel()
	for _, c := range []struct {
		permits []taskcred.Permit
		want    bool
	}{
		{nil, false},
		{[]taskcred.Permit{}, false},
		{[]taskcred.Permit{taskcred.PermitVCSProposalCreate}, true},
		{[]taskcred.Permit{taskcred.PermitVCSUnattendedWrite}, true},
		{[]taskcred.Permit{taskcred.Permit("vcs:a-later-permit")}, true},
	} {
		if got := carriesAnyPermit(c.permits); got != c.want {
			t.Errorf("carriesAnyPermit(%v) = %v", c.permits, got)
		}
		h := &holding{}
		h.noteProxyCredential(taskcred.Claims{ID: "j", Expires: time.Now().Add(time.Hour), Permits: c.permits})
		if (h.proxyEnd != nil) != c.want {
			t.Errorf("permits %v: end %+v", c.permits, h.proxyEnd)
		}
	}
}

// A re-mint for the next pod replaces the end: one with no permit leaves
// none from the credential before it.
func TestAReMintReplacesTheCredentialEnd(t *testing.T) {
	t.Parallel()
	h := &holding{}
	h.noteProxyCredential(taskcred.Claims{ID: "first", Expires: time.Now().Add(time.Hour), Permits: []taskcred.Permit{taskcred.PermitVCSProposalCreate}})
	if h.proxyEnd == nil || h.proxyEnd.jti != "first" {
		t.Fatalf("end %+v", h.proxyEnd)
	}
	h.noteProxyCredential(taskcred.Claims{ID: "second", Expires: time.Now().Add(time.Hour)})
	if h.proxyEnd != nil || h.proxyJTI != "second" {
		t.Fatalf("after a re-mint with no permit: end %+v, jti %q", h.proxyEnd, h.proxyJTI)
	}
}

// On the way out the heartbeat loop tries the kept ends once more, though no
// tick is due.
func TestKeptEndsAreTriedOnceMoreOnTheWayOut(t *testing.T) {
	t.Parallel()
	var mu sync.Mutex
	fail, tries := true, 0
	var sent []string
	d := &Dispatcher{log: slog.New(slog.NewTextHandler(io.Discard, nil)), now: time.Now, taskEndHeartbeatEvery: time.Hour}
	d.publishTaskEnd = func(jti string, _ time.Time) error {
		mu.Lock()
		defer mu.Unlock()
		tries++
		if fail {
			return errors.New("not connected to the bus")
		}
		sent = append(sent, jti)
		return nil
	}
	d.publishTaskEndHeartbeat = func(string, uint64, time.Time) error { return nil }
	d.taskEnds.add(taskCredentialEnd{jti: "kept", exp: time.Now().Add(time.Hour)})
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); d.taskEndHeartbeatLoop(ctx) }()
	waitFor(t, 5*time.Second, "the first try", func() bool {
		mu.Lock()
		defer mu.Unlock()
		return tries > 0
	})
	mu.Lock()
	fail = false
	mu.Unlock()
	cancel()
	<-done
	mu.Lock()
	defer mu.Unlock()
	if len(sent) != 1 || sent[0] != "kept" {
		t.Fatalf("sent %v, want the kept end on the way out", sent)
	}
}
