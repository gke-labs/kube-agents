package dispatch

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/sessionrevoke"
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

// permitHeld: only a permit task with a signing key waits, until the hold
// has passed since the first heartbeat, and always before it.
func TestPermitHeld(t *testing.T) {
	t.Parallel()
	now := time.Unix(1_800_000_000, 0)
	d := &Dispatcher{}
	if d.permitHeld(true, now) {
		t.Fatal("held with no signing key")
	}
	d.mint = func(taskcred.Claims, taskcred.UnattendedMode) (string, error) { return "", nil }
	if d.permitHeld(false, now) {
		t.Fatal("a task with no permit was held")
	}
	if !d.permitHeld(true, now) {
		t.Fatal("not held before the first heartbeat")
	}
	d.firstBeat.Store(now.UnixNano())
	d.lastBeat = now.Add(permitHoldAfterFirstBeat)
	if !d.permitHeld(true, now.Add(permitHoldAfterFirstBeat-time.Millisecond)) {
		t.Fatal("not held inside the hold")
	}
	if d.permitHeld(true, now.Add(permitHoldAfterFirstBeat)) {
		t.Fatal("held at the end of the hold")
	}
	if permitHoldAfterFirstBeat < taskcred.Skew+5*time.Second {
		t.Fatalf("the hold %s is shorter than the skew %s and a 5s margin", permitHoldAfterFirstBeat, taskcred.Skew)
	}
}

// After a start, a permit task waits out the default hold from the first
// heartbeat before it is confirmed; a task with no permit is not held. The
// anchor is moved back once the first heartbeat lands, so the hold ends two
// seconds later rather than after the full skew and margin.
func TestAPermitTaskWaitsOutTheStartHold(t *testing.T) {
	t.Parallel()
	const left = 2 * time.Second
	b := newBus(t, "tse-0", "job-task-1")
	b.ensure("tse", 2, 0, "read")
	pool := b.worker("tse", "read", "tse-0", answerAccept, time.Second)
	job := b.worker("tse", "read", "job-task-1", answerAccept, time.Second)
	ti := readPermitInstall(2, "tse-0")
	ti.pool.SetUID("tse", "read", "tse-0", "uid-0")
	ti.pool.Set("tse", "read", "tse-0", "job-task-1")
	ti.pool.SetUID("tse", "read", "job-task-1", "uid-1")
	kp, pub := signingKey(t)
	b.submitChange("tse", "read", lib.SubmitKindTop, "task-1", clusterParams)
	b.submitWith("tse", "read", lib.SubmitKindTop, "task-2", "cap-ok", clusterParams)
	start := time.Now()
	d, _, _ := b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) {
		d.UseJobs(newFakeJobs(0))
		d.permitHold = 0
	})
	waitFor(t, 5*time.Second, "the first heartbeat", func() bool { return d.firstBeat.Load() != 0 })
	anchor := time.Now().Add(left - permitHoldAfterFirstBeat)
	d.firstBeat.Store(anchor.UnixNano())
	waitFor(t, 10*time.Second, "the plain task confirmed", func() bool { return len(confirmsOf(pool)) > 0 })
	if took := time.Since(start); took > left {
		t.Errorf("the task with no permit took %s, past the hold", took)
	}
	waitFor(t, 15*time.Second, "the permit task confirmed", func() bool { return len(confirmsOf(job)) > 0 })
	proxy := verifyAs(t, confirmsOf(job)[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	if !carriesAnyPermit(proxy.Permits) {
		t.Fatal("the permit task's credential carries no permit")
	}
	// iat is whole seconds: it is at least the skew and the full margin past
	// the anchor, rounded down.
	if want := anchor.Add(taskcred.Skew + 5*time.Second).Truncate(time.Second); proxy.IssuedAt.Before(want) {
		t.Errorf("minted at %s, before the skew and margin ended at %s", proxy.IssuedAt, want)
	}
	for _, id := range []string{"task-1", "task-2"} {
		if ts := b.waitTerminal(id, 10*time.Second); ts.state != lib.StateCompleted {
			t.Errorf("%s terminal %+v", id, ts)
		}
	}
}

// End to end across a restart, with the revocation process on the same bus
// and the real hold: a permit task queued while no dispatcher runs is
// confirmed by the next one only after the hold, and its credential passes
// the task check, whose mark the new term's first heartbeat set. A
// credential issued at that heartbeat would not.
func TestAPermitCredentialAfterARestartPassesTheTaskCheck(t *testing.T) {
	t.Parallel()
	b := newBus(t, "job-task-1")
	b.ensure("tse", 2, 0, "read")
	sock := filepath.Join(t.TempDir(), "r.sock")
	rctx, rcancel := context.WithCancel(context.Background())
	rdone := make(chan error, 1)
	go func() {
		rdone <- sessionrevoke.Run(rctx, sessionrevoke.Config{
			URL: b.url, Socket: sock, MaxLifetime: time.Hour, SkipSession: true,
			NATSOptions: []nats.Option{nats.UserInfo(adminUser, adminPass)},
			Log:         quietLog(),
		})
	}()
	t.Cleanup(func() { rcancel(); <-rdone })
	cl := &http.Client{Timeout: 2 * time.Second, Transport: &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			var dl net.Dialer
			return dl.DialContext(ctx, "unix", sock)
		},
	}}
	check := func(jti string, iat int64) int {
		resp, err := cl.Get(fmt.Sprintf("http://unix/check?kind=task&jti=%s&iat=%d", jti, iat))
		if err != nil {
			return 0
		}
		resp.Body.Close()
		return resp.StatusCode
	}

	job := b.worker("tse", "read", "job-task-1", answerAccept, 20*time.Second)
	ti := readPermitInstall(2)
	ti.pool.Set("tse", "read", "job-task-1")
	ti.pool.SetUID("tse", "read", "job-task-1", "uid-1")
	kp, pub := signingKey(t)

	// The first term: heartbeats only.
	_, _, stop1 := b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) {
		d.UseJobs(newFakeJobs(0))
		d.taskEndTerm = 1
		d.taskEndHeartbeatEvery = 200 * time.Millisecond
	})
	waitUntilOK := func(what string, cond func() bool) { waitFor(t, 20*time.Second, what, cond) }
	waitUntilOK("the first term heard", func() bool { return check("probe", time.Now().Add(taskcred.Skew).Unix()+1) == http.StatusOK })
	stop1()

	// Queued while no dispatcher runs.
	b.submitChange("tse", "read", lib.SubmitKindTop, "task-1", clusterParams)
	time.Sleep(500 * time.Millisecond)

	// The next term, with the real hold.
	d2, _, _ := b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) {
		d.UseJobs(newFakeJobs(0))
		d.taskEndTerm = 2
		d.taskEndHeartbeatEvery = 200 * time.Millisecond
		d.permitHold = 0
	})
	waitFor(t, permitHoldAfterFirstBeat+20*time.Second, "the permit task confirmed", func() bool { return len(confirmsOf(job)) > 0 })
	first := time.Unix(0, d2.firstBeat.Load())
	proxy := verifyAs(t, confirmsOf(job)[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	if want := first.Add(taskcred.Skew + 5*time.Second).Truncate(time.Second); proxy.IssuedAt.Before(want) {
		t.Fatalf("minted at %s, under the skew and margin after the first heartbeat at %s", proxy.IssuedAt, first)
	}
	// The broker's mark is at or after the first heartbeat, so an iat a
	// second under the skew past it is refused whatever the delivery took.
	if code := check(proxy.ID, first.Add(taskcred.Skew-time.Second).Unix()); code != http.StatusForbidden {
		t.Fatalf("the task check of an iat under the skew past the first heartbeat: %d", code)
	}
	if code := check(proxy.ID, proxy.IssuedAt.Unix()); code != http.StatusOK {
		t.Fatalf("the task check of the held credential: %d", code)
	}
	if code := check(proxy.ID, first.Unix()); code != http.StatusForbidden {
		t.Fatalf("the task check of a credential issued at the first heartbeat: %d", code)
	}
	if ts := b.waitTerminal("task-1", 30*time.Second); ts.state != lib.StateCompleted {
		t.Errorf("terminal %+v", ts)
	}
}
