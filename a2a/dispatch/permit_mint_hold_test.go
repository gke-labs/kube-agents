package dispatch

import (
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// mintHoldTest is the hold the mint-hold tests run with: long enough that
// a Job's start (or an accept's delay) falls inside it, short enough to wait
// out.
const mintHoldTest = 3 * time.Second

// startMintHoldDispatcher runs a keyed dispatcher with jobs and the test
// hold, its log in out, and returns it once its first heartbeat is
// confirmed, with the hold's anchor moved back so that a permit task passes
// admission at once.
func startMintHoldDispatcher(t *testing.T, b *bus, ti *testInstall, jobs *fakeJobs, out *syncBuffer) (*Dispatcher, string) {
	t.Helper()
	kp, pub := signingKey(t)
	d, _, _ := b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) {
		d.UseJobs(jobs)
		d.permitHold = mintHoldTest
		d.log = slog.New(slog.NewTextHandler(out, nil))
	})
	waitFor(t, 5*time.Second, "the first heartbeat", func() bool { return d.firstBeat.Load() != 0 })
	d.firstBeat.Store(time.Now().Add(-time.Minute).UnixNano())
	if d.permitHeld(true, time.Now()) {
		t.Fatal("held with the anchor moved back")
	}
	return d, pub
}

// A heartbeat silence that opens after admission is held at the offer, not
// let through to the mint: the hold is clear when handle admits the task and
// launches its Job, and a resumed beat re-anchors it while the Job starts.
// The Job's pod is never offered the task while the hold lasts, the task is
// requeued as held (not failed, not a hand-off failure), and its Job stays:
// a later pass offers the same Job's pod the task and mints its permit once
// the hold is over.
func TestAPermitHoldThatOpensWhileTheJobStartsKeepsTheJob(t *testing.T) {
	t.Parallel()
	b := newBus(t, "job-task-1")
	b.ensure("tse", 2, 0, "read")
	job := b.worker("tse", "read", "job-task-1", answerAccept, time.Second)
	ti := readPermitInstall(2)
	ti.pool.Set("tse", "read", "job-task-1")
	ti.pool.SetUID("tse", "read", "job-task-1", "uid-1")
	jobs := newFakeJobs(time.Second)
	var out syncBuffer
	d, pub := startMintHoldDispatcher(t, b, ti, jobs, &out)

	b.submitChange("tse", "read", lib.SubmitKindTop, "task-1", clusterParams)
	waitFor(t, 5*time.Second, "the task admitted and its Job launched", func() bool { return jobs.launchesOf("task-1") > 0 })
	// The heartbeat resumed after a silence: the hold is anchored again.
	anchor := time.Now()
	d.firstBeat.Store(anchor.UnixNano())

	waitFor(t, 5*time.Second, "the task held after admission", func() bool {
		return strings.Contains(out.String(), "held after admission")
	})
	if got := d.Health().PermitHeld[lib.ProfileDurableName("tse", "read", lib.SubmitKindTop)]; got != 1 {
		t.Errorf("health counts %d permit-held submissions, want 1", got)
	}
	waitFor(t, mintHoldTest+10*time.Second, "the permit task confirmed", func() bool { return len(confirmsOf(job)) > 0 })
	if jobs.deleted("task-1") {
		t.Error("the task's Job was deleted while it was held")
	}
	if n := len(offersOf(job)); n != 1 {
		t.Errorf("the Job's pod was offered the task %d times, want once, after the hold", n)
	}
	if n := len(abandonsOf(job)); n != 0 {
		t.Errorf("the Job's pod heard %d abandons", n)
	}
	if jobs.launchesOf("task-1") < 2 {
		t.Errorf("%d passes through the task's Job, want the held one and a later one", jobs.launchesOf("task-1"))
	}
	proxy := verifyAs(t, confirmsOf(job)[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	if !carriesAnyPermit(proxy.Permits) {
		t.Fatal("the credential carries no permit")
	}
	if want := anchor.Add(mintHoldTest).Truncate(time.Second); proxy.IssuedAt.Before(want) {
		t.Errorf("minted at %s, inside the hold that ended at %s", proxy.IssuedAt, want)
	}
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Errorf("terminal %+v", ts)
	}
	logs := out.String()
	if !strings.Contains(logs, "level=WARN msg=\"permit-carrying credential held after admission") || !strings.Contains(logs, "reason="+waitPermitHold) {
		t.Errorf("the held offer was not logged at Warn with its reason: %s", logs)
	}
	if strings.Contains(logs, "hand-off failed") || strings.Contains(logs, "no worker took") {
		t.Errorf("the hold was treated as a hand-off failure: %s", logs)
	}
}

// A silence that opens after the offer went out is held at the mint itself:
// the Job's pod accepts while the hold is on, nothing is minted, the pod is
// told to drop the task (never confirmed), and the task is requeued as held,
// not failed. A Job's pod ends on that abandon, so its Job goes and the next
// pass, once the hold is over, offers the task again and mints its permit.
func TestAPermitHoldThatOpensBeforeTheAcceptHoldsTheMint(t *testing.T) {
	t.Parallel()
	b := newBus(t, "job-task-1")
	b.ensure("tse", 2, 0, "read")
	job := b.worker("tse", "read", "job-task-1", answerAccept, time.Second)
	job.acceptDelay = 400 * time.Millisecond
	ti := readPermitInstall(2)
	ti.pool.Set("tse", "read", "job-task-1")
	ti.pool.SetUID("tse", "read", "job-task-1", "uid-1")
	jobs := newFakeJobs(0)
	var out syncBuffer
	d, pub := startMintHoldDispatcher(t, b, ti, jobs, &out)

	b.submitChange("tse", "read", lib.SubmitKindTop, "task-1", clusterParams)
	waitFor(t, 5*time.Second, "the offer sent", func() bool { return len(offersOf(job)) > 0 })
	anchor := time.Now()
	d.firstBeat.Store(anchor.UnixNano())

	waitFor(t, 5*time.Second, "the accepted offer abandoned", func() bool { return len(abandonsOf(job)) > 0 })
	if got := abandonsOf(job)[0].Reason; got != abandonPermitHeld {
		t.Errorf("abandon reason %q, want %q", got, abandonPermitHeld)
	}
	if n := len(confirmsOf(job)); n != 0 {
		t.Fatalf("%d confirms inside the hold", n)
	}
	waitFor(t, 5*time.Second, "the ended pod's Job deleted", func() bool { return jobs.deleted("task-1") })
	waitFor(t, mintHoldTest+10*time.Second, "the permit task confirmed", func() bool { return len(confirmsOf(job)) > 0 })
	if n := len(confirmsOf(job)); n != 1 {
		t.Errorf("%d confirms, want one", n)
	}
	if n := len(offersOf(job)); n != 2 {
		t.Errorf("%d offers, want the held one and the one after the hold", n)
	}
	proxy := verifyAs(t, confirmsOf(job)[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	if !carriesAnyPermit(proxy.Permits) {
		t.Fatal("the credential carries no permit")
	}
	if want := anchor.Add(mintHoldTest).Truncate(time.Second); proxy.IssuedAt.Before(want) {
		t.Errorf("minted at %s, inside the hold that ended at %s", proxy.IssuedAt, want)
	}
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Errorf("terminal %+v", ts)
	}
	logs := out.String()
	if !strings.Contains(logs, "level=WARN msg=\"permit-carrying credential held after admission") || !strings.Contains(logs, "told to drop the task") {
		t.Errorf("the held mint was not logged at Warn: %s", logs)
	}
	if strings.Contains(logs, "task credentials not minted") || strings.Contains(logs, "hand-off failed") {
		t.Errorf("the held mint was treated as a mint or hand-off failure: %s", logs)
	}
	d.mu.Lock()
	_, noted := d.permitHeldTasks["task-1"]
	d.mu.Unlock()
	if !noted {
		t.Error("the held task is not among the permit-held tasks the Warn names")
	}
}

// At the mint only a credential that carries a permit is held: a change on
// a pool pod (minted no permit), a cluster task with no change, and a script
// child on a Job are minted while the hold is on.
func TestOnlyAPermitCredentialIsHeldAtTheMint(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	ti := oneProfile("tse", 2, "tse-0")
	ti.pool.SetUID("tse", "read", "tse-0", "uid-0")
	kp, _ := signingKey(t)
	d, _, _ := b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) { d.permitHold = time.Hour })
	waitFor(t, 5*time.Second, "the first heartbeat", func() bool { return d.firstBeat.Load() != 0 })
	cluster := &taskcred.Target{Project: "proj-1", Location: "us-central1", Cluster: "prod-1"}
	for _, c := range []struct {
		name              string
		change, onJob     bool
		childScript, kind string
		held              bool
	}{
		{"a change on a Job", true, true, "", lib.SubmitKindTop, true},
		{"a change on a pool pod", true, false, "", lib.SubmitKindTop, false},
		{"no change on a Job", false, true, "", lib.SubmitKindTop, false},
		{"a script child on a Job", false, true, "stall-watch", lib.SubmitKindChild, false},
	} {
		h := &holding{profile: "tse", tier: "read", kind: c.kind, taskID: "task-1", cluster: cluster,
			changeRequested: c.change, onJob: c.onJob, childScript: c.childScript}
		_, proxy, err := d.taskCredentials(quietLog(), h, "tse-0", "uid-0", time.Now().Add(time.Hour))
		switch {
		case c.held && !errors.Is(err, errPermitHeld):
			t.Errorf("%s: err %v, want held", c.name, err)
		case c.held && proxy != "":
			t.Errorf("%s: held, yet a proxy token was minted", c.name)
		case !c.held && err != nil:
			t.Errorf("%s: %v", c.name, err)
		case !c.held && proxy == "":
			t.Errorf("%s: no proxy token", c.name)
		}
	}
}
