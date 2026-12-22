package dispatch

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes/fake"
	k8stesting "k8s.io/client-go/testing"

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

// A Launch that finds the task's Job being deleted doesn't adopt it (Pod
// would read it as failed, and the task would fail no-worker): it says the
// Job is terminating, and the submission stays queued.
func TestAKubeJobBeingDeletedIsNotAdopted(t *testing.T) {
	t.Parallel()
	cfg := kubeJobsConfig(t)
	existing, err := buildJob(cfg, &cfg.Profiles[0], kubeJobsTemplateRaw(t), "unattended", lib.SubmitKindTop, "task-1")
	if err != nil {
		t.Fatal(err)
	}
	gone := metav1.Now()
	existing.DeletionTimestamp = &gone
	kube := fake.NewClientset(existing)
	k := newKubeJobsWithParam(t, kube, &cfg)
	if _, err := k.Launch(context.Background(), "inv", "unattended", lib.SubmitKindTop, "task-1"); !errors.Is(err, ErrJobTerminating) {
		t.Fatalf("Launch err %v, want ErrJobTerminating", err)
	}
	if _, ok := k.launchedAs(existing.Name); ok {
		t.Error("the Job being deleted was adopted")
	}
}

// lingeringKubeJobs is KubeJobs on a fake clientset, with what the cluster
// does around it: a Launch's Job gets a UID and a Ready pod of its own, and a
// Delete marks the Job deleted at once (its pod goes) but removes it only
// linger later, as the API server does while the Job's pods terminate.
type lingeringKubeJobs struct {
	*KubeJobs
	t       *testing.T
	kube    *fake.Clientset
	ns, pod string
	linger  time.Duration
	// failDeletes is how many Deletes fail, after the pod has ended (it
	// succeeded, as a Job's pod told to drop its task does) and the Job is
	// marked complete.
	failDeletes int

	mu          sync.Mutex
	uids        int
	terminating int
	launchUIDs  []types.UID
}

func (l *lingeringKubeJobs) Launch(ctx context.Context, profile, tier, kind, taskID string) (time.Time, error) {
	created, err := l.KubeJobs.Launch(ctx, profile, tier, kind, taskID)
	l.mu.Lock()
	defer l.mu.Unlock()
	if errors.Is(err, ErrJobTerminating) {
		l.terminating++
	}
	if err != nil {
		return created, err
	}
	jobs := l.kube.BatchV1().Jobs(l.ns)
	job, err := jobs.Get(ctx, JobName(profile, tier, kind, taskID), metav1.GetOptions{})
	if err != nil {
		return time.Time{}, err
	}
	if job.UID == "" {
		l.uids++
		job.UID = types.UID(fmt.Sprintf("job-uid-%d", l.uids))
		if job, err = jobs.Update(ctx, job, metav1.UpdateOptions{}); err != nil {
			return time.Time{}, err
		}
	}
	l.launchUIDs = append(l.launchUIDs, job.UID)
	pods := l.kube.CoreV1().Pods(l.ns)
	old, err := pods.Get(ctx, l.pod, metav1.GetOptions{})
	if err == nil && !metav1.IsControlledBy(old, job) {
		// The pod of a Job deleted since (nothing collects it here).
		if err := pods.Delete(ctx, l.pod, metav1.DeleteOptions{}); err != nil {
			return time.Time{}, err
		}
		err = apierrors.NewNotFound(corev1.Resource("pods"), l.pod)
	}
	if apierrors.IsNotFound(err) {
		p := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{Name: l.pod, Namespace: l.ns, Labels: map[string]string{jobNameLabel: job.Name},
				OwnerReferences: []metav1.OwnerReference{*metav1.NewControllerRef(job, batchv1.SchemeGroupVersion.WithKind("Job"))}},
			Spec: corev1.PodSpec{ServiceAccountName: job.Spec.Template.Spec.ServiceAccountName},
			Status: corev1.PodStatus{Phase: corev1.PodRunning,
				Conditions: []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}},
		}
		if _, err := pods.Create(ctx, p, metav1.CreateOptions{}); err != nil {
			return time.Time{}, err
		}
	}
	return created, nil
}

func (l *lingeringKubeJobs) Delete(ctx context.Context, profile, tier, kind, taskID string) error {
	name := JobName(profile, tier, kind, taskID)
	jobs := l.kube.BatchV1().Jobs(l.ns)
	job, err := jobs.Get(ctx, name, metav1.GetOptions{})
	if apierrors.IsNotFound(err) {
		return nil
	}
	if err != nil {
		return err
	}
	if job.DeletionTimestamp != nil {
		return nil
	}
	l.mu.Lock()
	fail := l.failDeletes > 0
	if fail {
		l.failDeletes--
	}
	l.mu.Unlock()
	if fail {
		pod, err := l.kube.CoreV1().Pods(l.ns).Get(ctx, l.pod, metav1.GetOptions{})
		if err != nil {
			return err
		}
		pod.Status.Phase = corev1.PodSucceeded
		pod.Status.Conditions = nil
		if _, err := l.kube.CoreV1().Pods(l.ns).Update(ctx, pod, metav1.UpdateOptions{}); err != nil {
			return err
		}
		job.Status.Conditions = append(job.Status.Conditions, batchv1.JobCondition{Type: batchv1.JobComplete, Status: corev1.ConditionTrue})
		if _, err := jobs.Update(ctx, job, metav1.UpdateOptions{}); err != nil {
			return err
		}
		return errors.New("the API server is unavailable")
	}
	now := metav1.Now()
	job.DeletionTimestamp = &now
	if _, err := jobs.Update(ctx, job, metav1.UpdateOptions{}); err != nil {
		return err
	}
	l.KubeJobs.forget(name)
	_ = l.kube.CoreV1().Pods(l.ns).Delete(ctx, l.pod, metav1.DeleteOptions{})
	time.AfterFunc(l.linger, func() {
		_ = jobs.Delete(context.Background(), name, metav1.DeleteOptions{})
	})
	return nil
}

// DeleteHeld is the stand-in's Delete: the Jobs these tests delete linger,
// and a failed delete leaves a finished Job (replaceFinished's case).
func (l *lingeringKubeJobs) DeleteHeld(ctx context.Context, profile, tier, kind, taskID string) error {
	return l.Delete(ctx, profile, tier, kind, taskID)
}

func (l *lingeringKubeJobs) terminatingLaunches() int {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.terminating
}

func (l *lingeringKubeJobs) uidsLaunched() []types.UID {
	l.mu.Lock()
	defer l.mu.Unlock()
	return slices.Clone(l.launchUIDs)
}

// The hold catches the mint after the accept, so the Job's pod is told to
// drop the task and its Job is deleted; the next pass, once the hold is
// over, runs while that Job is still being deleted. It is not adopted (and
// read as failed): the task is requeued, not failed, and completes on a new
// Job once the old one is gone.
func TestAPassWhileTheHeldTasksJobIsBeingDeletedIsRequeued(t *testing.T) {
	t.Parallel()
	b := newBus(t, "job-task-1")
	b.ensure("tse", 2, 0, "read")
	job := b.worker("tse", "read", "job-task-1", answerAccept, time.Second)
	job.acceptDelay = 400 * time.Millisecond
	ti := readPermitInstall(2)
	ti.pool.Set("tse", "read", "job-task-1")
	ti.pool.SetUID("tse", "read", "job-task-1", "uid-1")
	cfg := ti.src.Config()
	tmpl := kubeJobsTemplate()
	tmpl.Labels[lib.ProfileNameLabel], tmpl.Labels[lib.ProfileTierLabel] = "tse", "read"
	tmpl.Spec.ServiceAccountName = "agentprofile-tse-read"
	raw, err := json.Marshal(tmpl)
	if err != nil {
		t.Fatal(err)
	}
	kube := fake.NewClientset()
	k := NewKubeJobs(kube, ti.src.Config)
	k.getTemplate = func(context.Context, string, string) ([]byte, error) {
		return []byte(`{"metadata":{"annotations":{"` + lib.DispatchJobTemplateHashAnnotation + `":"` + cfg.Profiles[0].JobTemplateRef.Hash + `"}},"spec":{"template":` + string(raw) + `}}`), nil
	}
	// The old Job outlasts the hold by a few passes.
	jobs := &lingeringKubeJobs{KubeJobs: k, t: t, kube: kube, ns: cfg.ProfileNamespace, pod: "job-task-1", linger: mintHoldTest + 2*time.Second}
	var out syncBuffer
	kp, pub := signingKey(t)
	d, _, _ := b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) {
		d.UseJobs(jobs)
		d.permitHold = mintHoldTest
		d.log = slog.New(slog.NewTextHandler(&out, nil))
	})
	waitFor(t, 5*time.Second, "the first heartbeat", func() bool { return d.firstBeat.Load() != 0 })
	d.firstBeat.Store(time.Now().Add(-time.Minute).UnixNano())

	b.submitChange("tse", "read", lib.SubmitKindTop, "task-1", clusterParams)
	waitFor(t, 5*time.Second, "the offer sent", func() bool { return len(offersOf(job)) > 0 })
	anchor := time.Now()
	d.firstBeat.Store(anchor.UnixNano())
	waitFor(t, 5*time.Second, "the accepted offer abandoned", func() bool { return len(abandonsOf(job)) > 0 })
	if got := abandonsOf(job)[0].Reason; got != abandonPermitHeld {
		t.Fatalf("abandon reason %q, want %q", got, abandonPermitHeld)
	}

	waitFor(t, mintHoldTest+15*time.Second, "the permit task confirmed", func() bool { return len(confirmsOf(job)) > 0 })
	if jobs.terminatingLaunches() == 0 {
		t.Error("no pass ran while the old Job was being deleted; the test proves nothing")
	}
	uids := jobs.uidsLaunched()
	if len(uids) < 2 || uids[0] == uids[len(uids)-1] {
		t.Errorf("Job UIDs launched %v, want the task confirmed on a new Job", uids)
	}
	proxy := verifyAs(t, confirmsOf(job)[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	if want := anchor.Add(mintHoldTest).Truncate(time.Second); proxy.IssuedAt.Before(want) {
		t.Errorf("minted at %s, inside the hold that ended at %s", proxy.IssuedAt, want)
	}
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Errorf("terminal %+v", ts)
	}
	if logs := out.String(); !strings.Contains(logs, ErrJobTerminating.Error()) {
		t.Errorf("the pass on the old Job was not requeued as terminating: %s", logs)
	}
}

// newLingeringKubeJobs is lingeringKubeJobs for ti's permit profile tse at
// the read tier, its Job's pod job-task-1.
func newLingeringKubeJobs(t *testing.T, ti *testInstall, linger time.Duration) *lingeringKubeJobs {
	t.Helper()
	cfg := ti.src.Config()
	tmpl := kubeJobsTemplate()
	tmpl.Labels[lib.ProfileNameLabel], tmpl.Labels[lib.ProfileTierLabel] = "tse", "read"
	tmpl.Spec.ServiceAccountName = "agentprofile-tse-read"
	raw, err := json.Marshal(tmpl)
	if err != nil {
		t.Fatal(err)
	}
	kube := fake.NewClientset()
	k := NewKubeJobs(kube, ti.src.Config)
	k.getTemplate = func(context.Context, string, string) ([]byte, error) {
		return []byte(`{"metadata":{"annotations":{"` + lib.DispatchJobTemplateHashAnnotation + `":"` + cfg.Profiles[0].JobTemplateRef.Hash + `"}},"spec":{"template":` + string(raw) + `}}`), nil
	}
	return &lingeringKubeJobs{KubeJobs: k, t: t, kube: kube, ns: cfg.ProfileNamespace, pod: "job-task-1", linger: linger}
}

// The hold catches the mint after the accept, the pod ends on the abandon,
// and the Job's delete fails. The next pass finds the Job finished: it is
// replaced, not adopted and read as failed, so the task is requeued, not
// failed, and completes on a new Job.
func TestAHeldTasksJobWhoseDeleteFailedIsReplaced(t *testing.T) {
	t.Parallel()
	b := newBus(t, "job-task-1")
	b.ensure("tse", 2, 0, "read")
	job := b.worker("tse", "read", "job-task-1", answerAccept, time.Second)
	job.acceptDelay = 400 * time.Millisecond
	ti := readPermitInstall(2)
	ti.pool.Set("tse", "read", "job-task-1")
	ti.pool.SetUID("tse", "read", "job-task-1", "uid-1")
	jobs := newLingeringKubeJobs(t, ti, 0)
	jobs.failDeletes = 1
	var out syncBuffer
	kp, pub := signingKey(t)
	d, _, _ := b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) {
		d.UseJobs(jobs)
		d.permitHold = mintHoldTest
		d.log = slog.New(slog.NewTextHandler(&out, nil))
	})
	waitFor(t, 5*time.Second, "the first heartbeat", func() bool { return d.firstBeat.Load() != 0 })
	d.firstBeat.Store(time.Now().Add(-time.Minute).UnixNano())

	b.submitChange("tse", "read", lib.SubmitKindTop, "task-1", clusterParams)
	waitFor(t, 5*time.Second, "the offer sent", func() bool { return len(offersOf(job)) > 0 })
	anchor := time.Now()
	d.firstBeat.Store(anchor.UnixNano())
	waitFor(t, 5*time.Second, "the accepted offer abandoned", func() bool { return len(abandonsOf(job)) > 0 })
	waitFor(t, 5*time.Second, "the failed delete logged", func() bool {
		return strings.Contains(out.String(), "the next Launch replaces it")
	})

	waitFor(t, mintHoldTest+15*time.Second, "the permit task confirmed", func() bool { return len(confirmsOf(job)) > 0 })
	if logs := out.String(); !strings.Contains(logs, "finished with no task confirmed") {
		t.Errorf("the finished Job was not replaced: %s", logs)
	}
	uids := jobs.uidsLaunched()
	if len(uids) < 2 || uids[0] == uids[len(uids)-1] {
		t.Errorf("Job UIDs launched %v, want the task confirmed on a new Job", uids)
	}
	proxy := verifyAs(t, confirmsOf(job)[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
	if want := anchor.Add(mintHoldTest).Truncate(time.Second); proxy.IssuedAt.Before(want) {
		t.Errorf("minted at %s, inside the hold that ended at %s", proxy.IssuedAt, want)
	}
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Errorf("terminal %+v", ts)
	}
}

// exitingKubeJobs is lingeringKubeJobs with KubeJobs' own deletes, of which
// the first fails, and the held mint's Job left with its pod still exiting:
// running and no longer Ready, or terminating. Its pod succeeds the first
// time Pod reads it after that, as an exiting pod does while a pass polls
// it.
type exitingKubeJobs struct {
	*lingeringKubeJobs
	terminating bool

	mu        sync.Mutex
	abandoned types.UID
	succeeded bool
}

func (e *exitingKubeJobs) Delete(ctx context.Context, profile, tier, kind, taskID string) error {
	return e.KubeJobs.Delete(ctx, profile, tier, kind, taskID)
}

func (e *exitingKubeJobs) DeleteHeld(ctx context.Context, profile, tier, kind, taskID string) error {
	err := e.KubeJobs.DeleteHeld(ctx, profile, tier, kind, taskID)
	if err == nil {
		return nil
	}
	pods := e.kube.CoreV1().Pods(e.ns)
	pod, perr := pods.Get(ctx, e.pod, metav1.GetOptions{})
	if perr != nil {
		e.t.Errorf("read the held Job's pod: %v", perr)
		return err
	}
	pod.Status.Conditions = nil
	if e.terminating {
		now := metav1.Now()
		pod.DeletionTimestamp = &now
	}
	if _, perr := pods.Update(ctx, pod, metav1.UpdateOptions{}); perr != nil {
		e.t.Errorf("mark the held Job's pod exiting: %v", perr)
	}
	e.mu.Lock()
	e.abandoned = pod.OwnerReferences[0].UID
	e.mu.Unlock()
	return err
}

func (e *exitingKubeJobs) Pod(ctx context.Context, profile, tier, kind, taskID string) (string, bool, error) {
	e.mu.Lock()
	abandoned, done := e.abandoned, e.succeeded
	e.mu.Unlock()
	pods := e.kube.CoreV1().Pods(e.ns)
	if pod, err := pods.Get(ctx, e.pod, metav1.GetOptions{}); abandoned != "" && !done && err == nil &&
		len(pod.OwnerReferences) > 0 && pod.OwnerReferences[0].UID == abandoned {
		pod.Status.Phase = corev1.PodSucceeded
		if _, err := pods.Update(ctx, pod, metav1.UpdateOptions{}); err != nil {
			return "", false, err
		}
		e.mu.Lock()
		e.succeeded = true
		e.mu.Unlock()
	}
	return e.KubeJobs.Pod(ctx, profile, tier, kind, taskID)
}

// The hold catches the mint after the accept, and the Job's delete fails
// while its pod is still exiting (running, or terminating), not yet
// succeeded. The next pass doesn't adopt that Job, whose pod would then be
// read as succeeded and fail the task no-worker: it deletes the Job again
// and requeues the task, which completes on a new Job.
func TestAHeldTasksJobWhoseDeleteFailedWhileItsPodExitsIsRequeued(t *testing.T) {
	t.Parallel()
	for _, terminating := range []bool{false, true} {
		t.Run(fmt.Sprintf("terminating=%v", terminating), func(t *testing.T) {
			t.Parallel()
			b := newBus(t, "job-task-1")
			b.ensure("tse", 2, 0, "read")
			job := b.worker("tse", "read", "job-task-1", answerAccept, time.Second)
			job.acceptDelay = 400 * time.Millisecond
			ti := readPermitInstall(2)
			ti.pool.Set("tse", "read", "job-task-1")
			ti.pool.SetUID("tse", "read", "job-task-1", "uid-1")
			jobs := &exitingKubeJobs{lingeringKubeJobs: newLingeringKubeJobs(t, ti, 0), terminating: terminating}
			// The API server gives each Job a UID; the first delete fails.
			var made, deletes int
			var rmu sync.Mutex
			jobs.kube.PrependReactor("create", "jobs", func(a k8stesting.Action) (bool, runtime.Object, error) {
				rmu.Lock()
				defer rmu.Unlock()
				made++
				a.(k8stesting.CreateAction).GetObject().(*batchv1.Job).UID = types.UID(fmt.Sprintf("api-uid-%d", made))
				return false, nil, nil
			})
			jobs.kube.PrependReactor("delete", "jobs", func(k8stesting.Action) (bool, runtime.Object, error) {
				rmu.Lock()
				defer rmu.Unlock()
				if deletes++; deletes == 1 {
					return true, nil, errors.New("the API server is unavailable")
				}
				return false, nil, nil
			})
			var out syncBuffer
			kp, pub := signingKey(t)
			d, _, _ := b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) {
				d.UseJobs(jobs)
				d.permitHold = mintHoldTest
				d.log = slog.New(slog.NewTextHandler(&out, nil))
			})
			waitFor(t, 5*time.Second, "the first heartbeat", func() bool { return d.firstBeat.Load() != 0 })
			d.firstBeat.Store(time.Now().Add(-time.Minute).UnixNano())

			b.submitChange("tse", "read", lib.SubmitKindTop, "task-1", clusterParams)
			waitFor(t, 5*time.Second, "the offer sent", func() bool { return len(offersOf(job)) > 0 })
			anchor := time.Now()
			d.firstBeat.Store(anchor.UnixNano())
			waitFor(t, 5*time.Second, "the accepted offer abandoned", func() bool { return len(abandonsOf(job)) > 0 })
			waitFor(t, 5*time.Second, "the failed delete logged", func() bool {
				return strings.Contains(out.String(), "delete the held task's Job")
			})

			ts := b.waitTerminal("task-1", mintHoldTest+20*time.Second)
			if ts.state != lib.StateCompleted {
				t.Fatalf("terminal %+v, want the task requeued and completed, never failed", ts)
			}
			if logs := out.String(); !strings.Contains(logs, "abandoned by a held mint, and was deleted") {
				t.Errorf("the abandoned Job was not deleted at the next Launch: %s", logs)
			}
			uids := jobs.uidsLaunched()
			if len(uids) < 2 || uids[0] == uids[len(uids)-1] {
				t.Errorf("Job UIDs launched %v, want the task confirmed on a new Job", uids)
			}
			proxy := verifyAs(t, confirmsOf(job)[0].ProxyToken, pub, taskcred.AudienceCredentialProxy)
			if want := anchor.Add(mintHoldTest).Truncate(time.Second); proxy.IssuedAt.Before(want) {
				t.Errorf("minted at %s, inside the hold that ended at %s", proxy.IssuedAt, want)
			}
		})
	}
}

// ctxJobs records the context each Delete ran under.
type ctxJobs struct {
	fakeJobs
	deleteErr      error
	deleteDeadline bool
}

func (c *ctxJobs) Delete(ctx context.Context, profile, tier, kind, taskID string) error {
	c.mu.Lock()
	c.deleteErr = ctx.Err()
	_, c.deleteDeadline = ctx.Deadline()
	c.mu.Unlock()
	return c.fakeJobs.Delete(ctx, profile, tier, kind, taskID)
}

// The held task's Job is deleted though the dispatcher is stopping (its
// context cancelled), with a bound.
func TestAHeldTasksJobIsDeletedWhileStopping(t *testing.T) {
	t.Parallel()
	jobs := &ctxJobs{fakeJobs: *newFakeJobs(0)}
	d := &Dispatcher{jobs: jobs}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	d.deleteHeldJob(ctx, quietLog(), &holding{profile: "tse", tier: "read", kind: lib.SubmitKindTop, taskID: "task-1"})
	jobs.mu.Lock()
	defer jobs.mu.Unlock()
	if !slices.Contains(jobs.deletes, "task-1") || jobs.deleteErr != nil || !jobs.deleteDeadline {
		t.Fatalf("deletes %v under ctx err %v, deadline %v: want the delete on a live, bounded context", jobs.deletes, jobs.deleteErr, jobs.deleteDeadline)
	}
}

// A task's finished Job (complete, or its pod succeeded) is replaced at
// Launch, a bounded number of times; a failed one is adopted as before, so
// Pod reads it failed and the task fails no-worker.
func TestLaunchReplacesACleanlyFinishedJobOnly(t *testing.T) {
	t.Parallel()
	cfg := kubeJobsConfig(t)
	ctx := context.Background()
	name := JobName("inv", "unattended", lib.SubmitKindTop, "task-1")
	jobWith := func(conds ...batchv1.JobCondition) *batchv1.Job {
		j, err := buildJob(cfg, &cfg.Profiles[0], kubeJobsTemplateRaw(t), "unattended", lib.SubmitKindTop, "task-1")
		if err != nil {
			t.Fatal(err)
		}
		j.UID = "uid-old"
		j.Status.Conditions = conds
		return j
	}
	succeededPod := func(j *batchv1.Job) *corev1.Pod {
		return &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "p", Namespace: j.Namespace, Labels: map[string]string{jobNameLabel: j.Name},
			OwnerReferences: []metav1.OwnerReference{*metav1.NewControllerRef(j, batchv1.SchemeGroupVersion.WithKind("Job"))}},
			Status: corev1.PodStatus{Phase: corev1.PodSucceeded}}
	}
	complete := batchv1.JobCondition{Type: batchv1.JobComplete, Status: corev1.ConditionTrue}
	failed := batchv1.JobCondition{Type: batchv1.JobFailed, Status: corev1.ConditionTrue}
	for _, c := range []struct {
		name    string
		objs    func() []runtime.Object
		replace bool
	}{
		{"complete", func() []runtime.Object { return []runtime.Object{jobWith(complete)} }, true},
		{"its pod succeeded", func() []runtime.Object { j := jobWith(); return []runtime.Object{j, succeededPod(j)} }, true},
		{"failed", func() []runtime.Object { return []runtime.Object{jobWith(failed)} }, false},
		{"running", func() []runtime.Object { return []runtime.Object{jobWith()} }, false},
	} {
		kube := fake.NewClientset(c.objs()...)
		k := newKubeJobsWithParam(t, kube, &cfg)
		_, err := k.Launch(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1")
		_, getErr := kube.BatchV1().Jobs(cfg.ProfileNamespace).Get(ctx, name, metav1.GetOptions{})
		if c.replace {
			if !errors.Is(err, ErrJobTerminating) || !apierrors.IsNotFound(getErr) {
				t.Errorf("%s: Launch err %v, Job read err %v: want it deleted and the task requeued", c.name, err, getErr)
			}
			continue
		}
		if err != nil || getErr != nil {
			t.Errorf("%s: Launch err %v, Job read err %v: want it adopted", c.name, err, getErr)
		}
	}

	// Bounded: past the cap, a finished Job is adopted, and Pod reads it as
	// failed.
	kube := fake.NewClientset()
	k := newKubeJobsWithParam(t, kube, &cfg)
	for i := 0; i <= maxFinishedJobReplacements; i++ {
		if _, err := kube.BatchV1().Jobs(cfg.ProfileNamespace).Create(ctx, jobWith(complete), metav1.CreateOptions{}); err != nil {
			t.Fatal(err)
		}
		_, err := k.Launch(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1")
		if i < maxFinishedJobReplacements && !errors.Is(err, ErrJobTerminating) {
			t.Fatalf("replacement %d: %v", i, err)
		}
		if i == maxFinishedJobReplacements {
			if err != nil {
				t.Fatalf("past the cap: %v, want the Job adopted", err)
			}
			if _, failed, err := k.Pod(ctx, "inv", "unattended", lib.SubmitKindTop, "task-1"); err != nil || !failed {
				t.Fatalf("past the cap Pod failed=%v err %v", failed, err)
			}
		}
	}
}
