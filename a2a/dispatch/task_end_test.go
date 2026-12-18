package dispatch

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// taskEndsHeard is what a test hears on lib.TaskCredentialEndSubject.
type taskEndsHeard struct {
	mu    sync.Mutex
	ends  []lib.TaskCredentialEnd
	beats []lib.TaskCredentialEndHeartbeat
	bad   []string
}

func (b *bus) listenTaskEnds() *taskEndsHeard {
	b.t.Helper()
	h := &taskEndsHeard{}
	sub, err := b.admin.Subscribe(lib.TaskCredentialEndSubject, func(m *nats.Msg) {
		rec, err := lib.ParseTaskCredentialEndRecord(m.Data)
		h.mu.Lock()
		defer h.mu.Unlock()
		switch {
		case err != nil:
			h.bad = append(h.bad, string(m.Data))
		case rec.End != nil:
			h.ends = append(h.ends, *rec.End)
		default:
			h.beats = append(h.beats, *rec.Heartbeat)
		}
	})
	if err != nil {
		b.t.Fatal(err)
	}
	b.t.Cleanup(func() { _ = sub.Unsubscribe() })
	if err := b.admin.Flush(); err != nil {
		b.t.Fatal(err)
	}
	return h
}

func (h *taskEndsHeard) endList() []lib.TaskCredentialEnd {
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([]lib.TaskCredentialEnd(nil), h.ends...)
}

func (h *taskEndsHeard) beatList() []lib.TaskCredentialEndHeartbeat {
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([]lib.TaskCredentialEndHeartbeat(nil), h.beats...)
}

// deleteFails is fakeJobs whose Delete records the delete and fails.
type deleteFails struct{ *fakeJobs }

func (f deleteFails) Delete(ctx context.Context, profile, tier, kind, taskID string) error {
	_ = f.fakeJobs.Delete(ctx, profile, tier, kind, taskID)
	return errors.New("the API server is unavailable")
}

// permitTaskEnd runs one permit-carrying task on its own Job to its end
// with jobs as the runner, and returns the proxy credential its pod was
// confirmed with and what was heard on the task end subject.
func permitTaskEnd(t *testing.T, jobs JobRunner) (taskcred.Claims, *taskEndsHeard) {
	t.Helper()
	b := newBus(t, "job-task-1")
	b.ensure("tse", 2, 0, "read")
	heard := b.listenTaskEnds()
	job := b.worker("tse", "read", "job-task-1", answerAccept, time.Second)
	ti := readPermitInstall(2)
	ti.pool.Set("tse", "read", "job-task-1")
	ti.pool.SetUID("tse", "read", "job-task-1", "uid-1")
	kp, pub := signingKey(t)
	b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) { d.UseJobs(jobs) })
	b.submitChange("tse", "read", lib.SubmitKindTop, "task-1", clusterParams)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	confirms := confirmsOf(job)
	if len(confirms) != 1 {
		t.Fatalf("%d confirms, want one", len(confirms))
	}
	proxy := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	if !carriesAnyPermit(proxy.Permits) {
		t.Fatalf("the proxy credential carries no write permit: %v", proxy.Permits)
	}
	waitFor(t, 5*time.Second, "the task credential end", func() bool { return len(heard.endList()) > 0 })
	return proxy, heard
}

// A permit-carrying task's end publishes its proxy credential's end, once,
// as the Job is ended.
func TestAPermitTasksEndPublishesItsCredentialEnd(t *testing.T) {
	t.Parallel()
	jobs := newFakeJobs(0)
	proxy, heard := permitTaskEnd(t, jobs)
	waitFor(t, 5*time.Second, "the Job deleted", func() bool { return jobs.deleted("task-1") })
	time.Sleep(200 * time.Millisecond)
	ends := heard.endList()
	if len(ends) != 1 || ends[0].JTI != proxy.ID || ends[0].Exp != proxy.Expires.Unix() {
		t.Fatalf("ends %+v, want one for %s expiring %d", ends, proxy.ID, proxy.Expires.Unix())
	}
	if len(heard.bad) != 0 {
		t.Fatalf("malformed records %q", heard.bad)
	}
}

// A delete that fails still has the end published.
func TestAFailedJobDeleteStillPublishesTheCredentialEnd(t *testing.T) {
	t.Parallel()
	jobs := newFakeJobs(0)
	proxy, heard := permitTaskEnd(t, deleteFails{jobs})
	if ends := heard.endList(); len(ends) != 1 || ends[0].JTI != proxy.ID {
		t.Fatalf("ends %+v, want one for %s", ends, proxy.ID)
	}
	waitFor(t, 5*time.Second, "the delete tried", func() bool { return jobs.deleted("task-1") })
}

// A task with a proxy credential but no permit publishes no end.
func TestATaskWithoutAPermitPublishesNoCredentialEnd(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	heard := b.listenTaskEnds()
	w := b.worker("tse", "read", "tse-0", answerAccept, 500*time.Millisecond)
	ti := readPermitInstall(2, "tse-0")
	ti.pool.SetUID("tse", "read", "tse-0", "uid-0")
	kp, pub := signingKey(t)
	d, _, _ := b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) {
		d.UseJobs(newFakeJobs(0))
		d.taskEndHeartbeatEvery = 50 * time.Millisecond
	})
	b.submitWith("tse", "read", lib.SubmitKindTop, "task-1", "cap-ok", clusterParams)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	confirms := confirmsOf(w)
	if len(confirms) != 1 || confirms[0].ProxyToken == "" {
		t.Fatalf("confirms %+v, want one with a proxy credential", confirms)
	}
	if p := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy).Permits; len(p) != 0 {
		t.Fatalf("permits %v", p)
	}
	// The heartbeat goes on meanwhile: the subject is live, and nothing
	// but heartbeats is on it.
	n := len(heard.beatList())
	waitFor(t, 5*time.Second, "later heartbeats", func() bool { return len(heard.beatList()) > n+2 })
	if ends := heard.endList(); len(ends) != 0 {
		t.Fatalf("ends %+v for a task with no permit", ends)
	}
	if d.taskEnds.len() != 0 {
		t.Fatal("an end is pending")
	}
}

// A dispatcher stopping while a permit-carrying task runs leaves the task
// and its Job for the next one, and publishes its credential's end.
func TestAStoppingDispatcherPublishesTheCredentialEndOfATaskItLeaves(t *testing.T) {
	t.Parallel()
	b := newBus(t, "job-task-1")
	b.ensure("tse", 2, 0, "read")
	heard := b.listenTaskEnds()
	w := b.worker("tse", "read", "job-task-1", answerAccept, time.Minute)
	// The task outlives the test: the worker stops with it.
	t.Cleanup(w.kill)
	ti := readPermitInstall(2)
	ti.pool.Set("tse", "read", "job-task-1")
	ti.pool.SetUID("tse", "read", "job-task-1", "uid-1")
	jobs := newFakeJobs(0)
	kp, pub := signingKey(t)
	_, _, stop := b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) { d.UseJobs(jobs) })
	b.submitChange("tse", "read", lib.SubmitKindTop, "task-1", clusterParams)
	waitFor(t, 10*time.Second, "task-1 started", func() bool { return w.startedTask("task-1") })
	if ends := heard.endList(); len(ends) != 0 {
		t.Fatalf("ends %+v while the task runs", ends)
	}
	stop()
	if jobs.deleted("task-1") {
		t.Fatal("stopping deleted the running task's Job")
	}
	proxy := verifyAs(t, confirmsOf(w)[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	waitFor(t, 5*time.Second, "the task credential end", func() bool { return len(heard.endList()) > 0 })
	if ends := heard.endList(); len(ends) != 1 || ends[0].JTI != proxy.ID || ends[0].Exp != proxy.Expires.Unix() {
		t.Fatalf("ends %+v, want one for %s", ends, proxy.ID)
	}
}

// The heartbeat names the pod and the process start, in Unix nanoseconds.
// A second process is another term; a dispatcher with no signing key mints
// no credential and sends no heartbeat.
func TestTheTaskEndHeartbeatNamesThePodAndTheProcess(t *testing.T) {
	t.Parallel()
	b := newBus(t)
	heard := b.listenTaskEnds()
	kp, _ := signingKey(t)
	cfg := testConfig()
	cfg.TaskSigningKey = kp
	cfg.PodName = "platform-agent-a2a-dispatcher-7d9f-abcde"
	_, stop := b.runPrepared(b.connect("dispatcher"), cfg, oneProfile("tse", 1), &fakeVerifier{}, func(d *Dispatcher) {
		d.taskEndHeartbeatEvery = 50 * time.Millisecond
	})
	waitFor(t, 5*time.Second, "three heartbeats", func() bool { return len(heard.beatList()) >= 3 })
	stop()
	want := uint64(processStart.UnixNano())
	for _, hb := range heard.beatList() {
		if hb.Source != cfg.PodName || hb.Term != want {
			t.Fatalf("heartbeat %+v, want source %s and term %d", hb, cfg.PodName, want)
		}
		if d := time.Since(time.Unix(hb.At, 0)); d < -time.Second || d > 10*time.Second {
			t.Fatalf("heartbeat at %d is not now", hb.At)
		}
	}

	// The next process: the same pod name, another start.
	n := len(heard.beatList())
	b.runPrepared(b.connect("dispatcher"), cfg, oneProfile("tse", 1), &fakeVerifier{}, func(d *Dispatcher) {
		d.taskEndHeartbeatEvery = 50 * time.Millisecond
		d.taskEndTerm = want + 1
	})
	waitFor(t, 5*time.Second, "the next term's heartbeat", func() bool { return len(heard.beatList()) > n })
	if hb := heard.beatList()[n]; hb.Term != want+1 || hb.Source != cfg.PodName {
		t.Fatalf("heartbeat %+v after the restart", hb)
	}
}

func TestNoSigningKeyNoTaskEndHeartbeat(t *testing.T) {
	t.Parallel()
	b := newBus(t)
	heard := b.listenTaskEnds()
	b.runPrepared(b.connect("dispatcher"), testConfig(), oneProfile("tse", 1), &fakeVerifier{}, func(d *Dispatcher) {
		d.taskEndHeartbeatEvery = 50 * time.Millisecond
	})
	time.Sleep(500 * time.Millisecond)
	if n := len(heard.beatList()); n != 0 {
		t.Fatalf("%d heartbeats with no signing key", n)
	}
}

// The source falls back to the host name with no pod name configured.
func TestTheTaskEndHeartbeatSourceFallsBackToTheHostName(t *testing.T) {
	t.Parallel()
	d := &Dispatcher{}
	if got := d.taskEndHeartbeatSource(); got == "" {
		t.Fatal("no source")
	}
	d.cfg.PodName = "dispatcher-pod"
	if got := d.taskEndHeartbeatSource(); got != "dispatcher-pod" {
		t.Fatalf("source %q", got)
	}
}

// Only a credential with a write permit has an end to publish, once; one
// past its expiry and the skew has none. An end whose publish fails is
// kept, the heartbeat is withheld while it is, and the next tick publishes
// it before the heartbeat.
func TestTaskCredentialEndPublishAndRetry(t *testing.T) {
	t.Parallel()
	now := time.Unix(1_800_000_000, 0)
	var mu sync.Mutex
	var sent []string
	fail, failBeat := true, true
	d := &Dispatcher{log: slog.New(slog.NewTextHandler(io.Discard, nil)), now: func() time.Time { return now }}
	d.publishTaskEnd = func(jti string, _ time.Time) error {
		mu.Lock()
		defer mu.Unlock()
		if fail {
			return errors.New("not connected to the bus")
		}
		sent = append(sent, "end:"+jti)
		return nil
	}
	d.publishTaskEndHeartbeat = func(string, uint64, time.Time) error {
		mu.Lock()
		defer mu.Unlock()
		if failBeat {
			return errors.New("not connected to the bus")
		}
		sent = append(sent, "heartbeat")
		return nil
	}
	log := d.log

	for _, c := range []struct {
		permits []taskcred.Permit
		want    bool
	}{
		{nil, false},
		{[]taskcred.Permit{taskcred.PermitVCSProposalCreate}, true},
		{[]taskcred.Permit{taskcred.PermitVCSUnattendedWrite}, true},
	} {
		h := &holding{}
		h.noteProxyCredential(taskcred.Claims{ID: "j", Expires: now.Add(time.Hour), Permits: c.permits})
		if (h.proxyEnd != nil) != c.want || h.proxyJTI != "j" {
			t.Errorf("permits %v: end %+v, jti %q", c.permits, h.proxyEnd, h.proxyJTI)
		}
	}

	expired := &holding{}
	expired.noteProxyCredential(taskcred.Claims{ID: "old", Expires: now.Add(-taskcred.Skew - time.Second), Permits: []taskcred.Permit{taskcred.PermitVCSProposalCreate}})
	d.publishTaskCredentialEnd(log, expired)
	if d.taskEnds.len() != 0 {
		t.Fatal("an expired credential's end was kept")
	}

	h := &holding{}
	h.noteProxyCredential(taskcred.Claims{ID: "live", Expires: now.Add(time.Hour), Permits: []taskcred.Permit{taskcred.PermitVCSProposalCreate}})
	d.publishTaskCredentialEnd(log, h)
	if d.taskEnds.len() != 1 || h.proxyEnd != nil {
		t.Fatalf("kept %d, holding end %+v", d.taskEnds.len(), h.proxyEnd)
	}
	d.publishTaskCredentialEnd(log, h) // once per holding
	if d.taskEnds.len() != 1 {
		t.Fatalf("kept %d after a second call", d.taskEnds.len())
	}

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	d.taskEndHeartbeatEvery = 20 * time.Millisecond
	go func() { defer close(done); d.taskEndHeartbeatLoop(ctx) }()
	time.Sleep(100 * time.Millisecond)
	mu.Lock()
	if len(sent) != 0 {
		t.Fatalf("sent %v while failing", sent)
	}
	// The bus takes heartbeats again but not the end: still no heartbeat.
	failBeat = false
	mu.Unlock()
	time.Sleep(100 * time.Millisecond)
	mu.Lock()
	if len(sent) != 0 {
		t.Fatalf("sent %v while an end is pending", sent)
	}
	fail = false
	mu.Unlock()
	waitFor(t, 5*time.Second, "the end and a heartbeat", func() bool {
		mu.Lock()
		defer mu.Unlock()
		return len(sent) >= 2
	})
	cancel()
	<-done
	mu.Lock()
	defer mu.Unlock()
	if sent[0] != "end:live" || sent[1] != "heartbeat" {
		t.Fatalf("sent %v, want the end before the heartbeat", sent)
	}
	for _, s := range sent[1:] {
		if s != "heartbeat" {
			t.Fatalf("sent %v: the end went twice", sent)
		}
	}
}
