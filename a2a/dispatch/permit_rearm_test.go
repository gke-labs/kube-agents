package dispatch

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/sessionrevoke"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// The first confirmed heartbeat anchors the hold, a heartbeat inside the
// stale bound of the last one does not move it, and one after a longer
// silence anchors it again.
func TestAHeartbeatAfterASilenceReanchorsTheHold(t *testing.T) {
	t.Parallel()
	d := &Dispatcher{mint: func(taskcred.Claims, taskcred.UnattendedMode) (string, error) { return "", nil }}
	t0 := time.Unix(1_800_000_000, 0)
	d.noteBeat(t0, t0)
	if got := d.firstBeat.Load(); got != t0.UnixNano() {
		t.Fatalf("anchor %d, want the first beat", got)
	}
	t1 := t0.Add(permitHoldAfterFirstBeat)
	for at := t0.Add(lib.SessionTurnEndHeartbeatInterval); !at.After(t1); at = at.Add(lib.SessionTurnEndHeartbeatInterval) {
		d.noteBeat(at, at)
	}
	if d.firstBeat.Load() != t0.UnixNano() || d.permitHeld(true, t1) {
		t.Fatal("beats on time moved the anchor")
	}
	t2 := t1.Add(permitSilenceBound)
	d.noteBeat(t2, t2)
	if d.firstBeat.Load() != t0.UnixNano() {
		t.Fatal("a beat at the stale bound moved the anchor")
	}
	t3 := t2.Add(permitSilenceBound + time.Second)
	d.noteBeat(t3, t3)
	if d.firstBeat.Load() != t3.UnixNano() {
		t.Fatal("a beat after a silence did not anchor the hold again")
	}
	if !d.permitHeld(true, t3.Add(time.Second)) {
		t.Fatal("the hold does not run from the new anchor")
	}
	end := t3.Add(permitHoldAfterFirstBeat)
	beatUntil(d, t3, end)
	if d.permitHeld(true, end) {
		t.Fatal("held past the new anchor's hold with heartbeats on time")
	}
}

// beatUntil confirms a heartbeat every interval after from, up to and
// including to.
func beatUntil(d *Dispatcher, from, to time.Time) {
	for at := from.Add(lib.SessionTurnEndHeartbeatInterval); !at.After(to); at = at.Add(lib.SessionTurnEndHeartbeatInterval) {
		d.noteBeat(at, at)
	}
}

// A permit task is held during a heartbeat silence longer than the stale
// bound, before any heartbeat ends it: the revocation process would refuse
// a credential minted then for its life. A silence inside the bound holds
// nothing.
func TestAPermitTaskIsHeldWhileTheHeartbeatIsSilent(t *testing.T) {
	t.Parallel()
	d := &Dispatcher{mint: func(taskcred.Claims, taskcred.UnattendedMode) (string, error) { return "", nil }}
	t0 := time.Unix(1_800_000_000, 0)
	d.noteBeat(t0, t0)
	past := t0.Add(permitHoldAfterFirstBeat)
	beatUntil(d, t0, past)
	if d.firstBeat.Load() != t0.UnixNano() || d.permitHeld(true, past) {
		t.Fatal("held past the hold with heartbeats on time")
	}
	past = d.lastBeatSent()
	if d.permitHeld(true, past.Add(permitSilenceBound)) {
		t.Fatal("held at the stale bound")
	}
	if !d.permitHeld(true, past.Add(permitSilenceBound+time.Second)) {
		t.Fatal("not held during a silence past the stale bound")
	}
	if d.permitHeld(false, past.Add(time.Hour)) {
		t.Fatal("a task with no permit was held during a silence")
	}
	back := past.Add(lib.SessionTurnEndHeartbeatStale + time.Minute)
	d.noteBeat(back, back)
	if !d.permitHeld(true, back.Add(time.Second)) {
		t.Fatal("after the silence the hold does not run from the new anchor")
	}
	beatUntil(d, back, back.Add(permitHoldAfterFirstBeat))
	if d.permitHeld(true, back.Add(permitHoldAfterFirstBeat)) {
		t.Fatal("held past the new anchor's hold with heartbeats on time")
	}
}

// startTaskRevocations runs the revocation process's task half on b's bus
// and returns its task check.
func startTaskRevocations(t *testing.T, b *bus) func(jti string, iat int64) int {
	t.Helper()
	sock := filepath.Join(t.TempDir(), "r.sock")
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		done <- sessionrevoke.Run(ctx, sessionrevoke.Config{
			URL: b.url, Socket: sock, MaxLifetime: time.Hour, SkipSession: true,
			NATSOptions: []nats.Option{nats.UserInfo(adminUser, adminPass)},
			Log:         quietLog(),
		})
	}()
	t.Cleanup(func() { cancel(); <-done })
	cl := &http.Client{Timeout: 2 * time.Second, Transport: &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			var dl net.Dialer
			return dl.DialContext(ctx, "unix", sock)
		},
	}}
	return func(jti string, iat int64) int {
		resp, err := cl.Get(fmt.Sprintf("http://unix/check?kind=task&jti=%s&iat=%d", jti, iat))
		if err != nil {
			return 0
		}
		resp.Body.Close()
		return resp.StatusCode
	}
}

// End to end: the heartbeat stops for longer than the stale bound, then
// resumes. A permit task submitted right after is held from the resumed
// beat, and its credential passes the task check, whose mark the resumed
// beat moved.
func TestAPermitTaskAfterAHeartbeatSilenceIsHeldAndPasses(t *testing.T) {
	t.Parallel()
	b := newBus(t, "job-task-1")
	b.ensure("tse", 2, 0, "read")
	check := startTaskRevocations(t, b)
	job := b.worker("tse", "read", "job-task-1", answerAccept, 20*time.Second)
	ti := readPermitInstall(2)
	ti.pool.Set("tse", "read", "job-task-1")
	ti.pool.SetUID("tse", "read", "job-task-1", "uid-1")
	kp, pub := signingKey(t)
	var silent atomic.Bool
	d, _, _ := b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) {
		d.UseJobs(newFakeJobs(0))
		d.taskEndHeartbeatEvery = 200 * time.Millisecond
		d.permitHold = 0
		d.publishTaskEndHeartbeat = func(source string, term uint64, now time.Time) error {
			if silent.Load() {
				return errors.New("not connected to the bus")
			}
			return d.bus.PublishTaskCredentialEndHeartbeat(source, term, now)
		}
	})
	waitFor(t, 20*time.Second, "the task check passes", func() bool {
		return check("probe", time.Now().Add(taskcred.Skew).Unix()+1) == http.StatusOK
	})
	first := d.firstBeat.Load()

	silent.Store(true)
	time.Sleep(lib.SessionTurnEndHeartbeatStale + 2*time.Second)
	resumed := time.Now()
	silent.Store(false)
	// The hold re-anchors at a beat confirmed after the resumption. Under
	// load the loop can also stall past the silence bound before the
	// silence starts, which re-anchors it earlier too, so wait for an anchor
	// at or after the resumption rather than for any new one.
	waitFor(t, 5*time.Second, "the hold anchored again after the resumption", func() bool {
		return d.firstBeat.Load() > first && !time.Unix(0, d.firstBeat.Load()).Before(resumed)
	})
	anchor := time.Unix(0, d.firstBeat.Load())

	b.submitChange("tse", "read", lib.SubmitKindTop, "task-1", clusterParams)
	waitFor(t, permitHoldAfterFirstBeat+20*time.Second, "the permit task confirmed", func() bool { return len(confirmsOf(job)) > 0 })
	proxy := verifyAs(t, confirmsOf(job)[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	if want := anchor.Add(permitHoldAfterFirstBeat).Truncate(time.Second); proxy.IssuedAt.Before(want) {
		t.Fatalf("minted at %s, before the hold from the resumed beat ended at %s", proxy.IssuedAt, want)
	}
	if code := check(proxy.ID, proxy.IssuedAt.Unix()); code != http.StatusOK {
		t.Fatalf("the task check of the held credential: %d", code)
	}
	if code := check(proxy.ID, anchor.Add(taskcred.Skew-time.Second).Unix()); code != http.StatusForbidden {
		t.Fatalf("the task check of an iat under the skew past the resumed beat: %d", code)
	}
	if ts := b.waitTerminal("task-1", 30*time.Second); ts.state != lib.StateCompleted {
		t.Errorf("terminal %+v", ts)
	}
}

// With no heartbeat confirmed a minute after Run started, a held permit
// task is logged at Warn with the held task ids and the reason, at most
// once a minute; not before that minute, and not once a heartbeat is
// confirmed. The health line counts the held submissions.
func TestAPermitHoldWithNoHeartbeatIsLogged(t *testing.T) {
	t.Parallel()
	var out syncBuffer
	now := time.Unix(1_800_000_000, 0)
	d := &Dispatcher{log: slog.New(slog.NewTextHandler(&out, nil)), now: func() time.Time { return now },
		cfg: Config{RetryDelay: time.Minute}, waiting: map[holdKey]waiting{}, active: map[holdKey]*holding{},
		heldNoticed: map[holdKey]bool{}, lastAdmit: map[string]time.Time{}, breakers: newBreakers(), jobRefusals: map[holdKey]jobRefusal{}}
	d.started = now
	warns := func() int { return strings.Count(out.String(), "level=WARN") }

	d.notePermitHeld("task-1", now.Add(30*time.Second))
	if warns() != 0 {
		t.Fatalf("warned before a minute: %s", out.String())
	}
	d.notePermitHeld("task-1", now.Add(61*time.Second))
	d.notePermitHeld("task-2", now.Add(62*time.Second))
	if warns() != 1 {
		t.Fatalf("%d warns, want one: %s", warns(), out.String())
	}
	if s := out.String(); !strings.Contains(s, "waiting for the first confirmed task-end heartbeat since 2027-01-15T08:00:00Z") || !strings.Contains(s, "task-1") {
		t.Fatalf("the warning lacks the reason or the task: %s", s)
	}
	d.notePermitHeld("task-2", now.Add(122*time.Second))
	if warns() != 2 || !strings.Contains(out.String(), "tasks=\"[task-1 task-2]\"") {
		t.Fatalf("the second warning: %s", out.String())
	}
	d.firstBeat.Store(now.Add(3 * time.Minute).UnixNano())
	d.notePermitHeld("task-3", now.Add(5*time.Minute))
	if warns() != 2 {
		t.Fatalf("warned with a heartbeat confirmed: %s", out.String())
	}

	d.noteWaiting(holdKey{"tse", "read", lib.SubmitKindTop, "task-3"}, now, waitPermitHold)
	if got := d.Health().PermitHeld[lib.ProfileDurableName("tse", "read", lib.SubmitKindTop)]; got != 1 {
		t.Fatalf("health counts %d permit-held submissions, want 1", got)
	}
}

// A permit task offered just as a heartbeat ends a silence is held whichever
// way it interleaves with noteBeat: before it, the silence holds it; after,
// the new anchor does. Never the silence over with the old anchor.
func TestAPermitTaskIsHeldAsAHeartbeatEndsASilence(t *testing.T) {
	t.Parallel()
	t0 := time.Unix(1_800_000_000, 0)
	quiet := t0.Add(time.Hour)
	back := quiet.Add(lib.SessionTurnEndHeartbeatStale + time.Minute)
	for i := 0; i < 2000; i++ {
		d := &Dispatcher{mint: func(taskcred.Claims, taskcred.UnattendedMode) (string, error) { return "", nil }}
		d.firstBeat.Store(t0.UnixNano())
		d.lastBeat = quiet
		start := make(chan struct{})
		done := make(chan struct{})
		go func() {
			<-start
			d.noteBeat(back, back)
			close(done)
		}()
		close(start)
		for {
			if !d.permitHeld(true, back) {
				t.Fatalf("iteration %d: a permit task passed as the heartbeat ended the silence", i)
			}
			select {
			case <-done:
			default:
				continue
			}
			break
		}
	}
}
