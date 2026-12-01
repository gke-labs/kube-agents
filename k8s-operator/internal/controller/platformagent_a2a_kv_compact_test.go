package controller

import (
	"context"
	"reflect"
	"strings"
	"testing"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// kvCompactTestHour is a fixed instant inside an hour, so the hour's name
// and the requeue to the next one are known.
var kvCompactTestHour = time.Date(2026, 12, 1, 14, 20, 0, 0, time.UTC)

func TestBuildA2ASessionStateCompactJob(t *testing.T) {
	agent := a2aTestAgent()
	job := buildA2ASessionStateCompactJob(agent, kvCompactTestHour)

	if want := "test-agent-a2a-kv-compact-2026120114"; job.Name != want {
		t.Errorf("name %q, want %q", job.Name, want)
	}
	if other := buildA2ASessionStateCompactJob(agent, kvCompactTestHour.Add(39*time.Minute)); other.Name != job.Name {
		t.Errorf("a later instant in the same hour names %q, the hour's Job is %q", other.Name, job.Name)
	}
	if next := buildA2ASessionStateCompactJob(agent, kvCompactTestHour.Add(time.Hour)); next.Name == job.Name {
		t.Errorf("the next hour reuses the name %q", next.Name)
	}
	// A different zone, same instant: the hour is UTC's.
	if local := buildA2ASessionStateCompactJob(agent, kvCompactTestHour.In(time.FixedZone("x", -5*3600))); local.Name != job.Name {
		t.Errorf("the same instant in another zone names %q", local.Name)
	}

	if got := job.Labels[a2aComponentLabel]; got != a2aKVCompactComponent {
		t.Errorf("component label %q, want %q", got, a2aKVCompactComponent)
	}
	if got := job.Spec.Template.Labels[a2aComponentLabel]; got != a2aKVCompactComponent {
		t.Errorf("pod component label %q, want %q (the bus's NetworkPolicy admits it by this)", got, a2aKVCompactComponent)
	}
	if job.Spec.BackoffLimit == nil || *job.Spec.BackoffLimit > 1 {
		t.Errorf("backoffLimit %v, want 0 or 1", job.Spec.BackoffLimit)
	}
	if d := job.Spec.ActiveDeadlineSeconds; d == nil || *d <= 0 || *d > 600 {
		t.Errorf("activeDeadlineSeconds %v, want a bounded deadline", d)
	}
	if ttl := job.Spec.TTLSecondsAfterFinished; ttl == nil || *ttl < 3600 {
		t.Errorf("ttlSecondsAfterFinished %v, want at least an hour, so the hour's run is not repeated", ttl)
	}

	pod := job.Spec.Template.Spec
	provision := buildA2AProvisionJob(agent).Spec.Template.Spec
	if pod.RestartPolicy != corev1.RestartPolicyNever {
		t.Errorf("restartPolicy %q", pod.RestartPolicy)
	}
	if pod.ServiceAccountName != a2aProvisionServiceAccountName(agent) {
		t.Errorf("serviceAccountName %q, want the provision identity's %q", pod.ServiceAccountName, a2aProvisionServiceAccountName(agent))
	}
	if pod.AutomountServiceAccountToken == nil || *pod.AutomountServiceAccountToken {
		t.Error("the API token is automounted; the pod's only credential is the projected bus token")
	}
	if len(pod.Containers) != 1 {
		t.Fatalf("%d containers", len(pod.Containers))
	}
	c := pod.Containers[0]
	if c.Image != a2aProvisionImage() {
		t.Errorf("image %q, want %q", c.Image, a2aProvisionImage())
	}
	script := strings.Join(c.Command, " ")
	for _, want := range []string{
		"kv compact session-state -f",
		"--inbox-prefix=_INBOX.provision",
		"--user ${BUS_USER} --password ${BUS_TOKEN}",
		"--tlsca " + a2aNATSCAFile(),
		a2aBusTokenPath + "/" + a2aBusTokenFile,
	} {
		if !strings.Contains(script, want) {
			t.Errorf("command lacks %q:\n%s", want, script)
		}
	}
	// The provision Job's pod in everything but the command and the
	// replica count the script reads.
	pc := provision.Containers[0]
	if !reflect.DeepEqual(pod.Volumes, provision.Volumes) || !reflect.DeepEqual(c.VolumeMounts, pc.VolumeMounts) ||
		!reflect.DeepEqual(c.Resources, pc.Resources) || !reflect.DeepEqual(c.SecurityContext, pc.SecurityContext) ||
		!reflect.DeepEqual(pod.SecurityContext, provision.SecurityContext) {
		t.Error("the compact pod's volumes, mounts, resources or security contexts differ from the provision Job's")
	}
	var busUser string
	for _, e := range c.Env {
		if e.Name == "BUS_USER" {
			busUser = e.Value
		}
	}
	if want := a2aServiceAccountName(agent.Namespace, a2aProvisionServiceAccountName(agent)); busUser != want {
		t.Errorf("BUS_USER %q, want %q", busUser, want)
	}
}

func TestA2AKVCompactJobNameFitsALabel(t *testing.T) {
	agent := a2aTestAgent()
	agent.Name = strings.Repeat("a", 60) + "-b"
	name := a2aKVCompactJobName(agent, kvCompactTestHour)
	if errs := validation.IsDNS1123Label(name); len(errs) != 0 {
		t.Errorf("%q: %v", name, errs)
	}
	if !strings.HasSuffix(name, a2aKVCompactJobNameInfix+"2026120114") {
		t.Errorf("%q lost its hour", name)
	}
}

// kvCompactRig is a fake client holding the agent, and a reconciler on it.
func kvCompactRig(t *testing.T, objs ...client.Object) (*PlatformAgentReconciler, client.Client) {
	t.Helper()
	agent := a2aTestAgent()
	agent.UID = types.UID("agent-uid")
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(append([]client.Object{agent}, objs...)...).
		WithStatusSubresource(&batchv1.Job{}).Build()
	return &PlatformAgentReconciler{Client: cl, Scheme: scheme}, cl
}

func kvCompactJobs(t *testing.T, cl client.Client) []batchv1.Job {
	t.Helper()
	var jobs batchv1.JobList
	if err := cl.List(context.Background(), &jobs, client.MatchingLabels{a2aComponentLabel: a2aKVCompactComponent}); err != nil {
		t.Fatal(err)
	}
	return jobs.Items
}

// kvCompactSeed is an earlier hour's Job, owned by the agent, with status.
func kvCompactSeed(t *testing.T, at time.Time, status batchv1.JobStatus) *batchv1.Job {
	t.Helper()
	agent := a2aTestAgent()
	agent.UID = types.UID("agent-uid")
	job := buildA2ASessionStateCompactJob(agent, at)
	if err := ctrl.SetControllerReference(agent, job, setupScheme()); err != nil {
		t.Fatal(err)
	}
	withCommonLabels(job, agent)
	job.UID = types.UID("job-" + job.Name)
	job.Status = status
	return job
}

func kvCompactAgent(t *testing.T, cl client.Client) *agentv1alpha1.PlatformAgent {
	t.Helper()
	agent := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(a2aTestAgent()), agent); err != nil {
		t.Fatal(err)
	}
	return agent
}

func TestTheCompactRunsOncePerHour(t *testing.T) {
	r, cl := kvCompactRig(t)
	ctx := context.Background()
	agent := kvCompactAgent(t, cl)

	wantRequeue := 40*time.Minute + a2aKVCompactHourSlack
	for i := 0; i < 3; i++ {
		if got := r.reconcileA2ASessionStateCompact(ctx, agent, kvCompactTestHour.Add(time.Duration(i)*time.Minute)); got != wantRequeue-time.Duration(i)*time.Minute {
			t.Errorf("pass %d requeues in %v, want %v", i, got, wantRequeue-time.Duration(i)*time.Minute)
		}
	}
	jobs := kvCompactJobs(t, cl)
	if len(jobs) != 1 {
		t.Fatalf("%d compact Jobs after three passes in one hour, want 1", len(jobs))
	}
	if !metav1.IsControlledBy(&jobs[0], agent) {
		t.Errorf("the compact Job is not controlled by the agent: %+v", jobs[0].OwnerReferences)
	}
	if jobs[0].Name != a2aKVCompactJobName(agent, kvCompactTestHour) {
		t.Errorf("created %q", jobs[0].Name)
	}

	// The hour's run finishes; the same hour creates nothing more, the next
	// creates its own.
	jobs[0].Status = batchv1.JobStatus{Conditions: []batchv1.JobCondition{{Type: batchv1.JobComplete, Status: corev1.ConditionTrue}}}
	if err := cl.Status().Update(ctx, &jobs[0]); err != nil {
		t.Fatal(err)
	}
	r.reconcileA2ASessionStateCompact(ctx, agent, kvCompactTestHour.Add(30*time.Minute))
	if n := len(kvCompactJobs(t, cl)); n != 1 {
		t.Fatalf("%d compact Jobs after the hour's run finished, want 1", n)
	}
	r.reconcileA2ASessionStateCompact(ctx, agent, kvCompactTestHour.Add(time.Hour))
	if n := len(kvCompactJobs(t, cl)); n != 2 {
		t.Fatalf("%d compact Jobs in the next hour, want 2", n)
	}
}

// One at a time: an earlier hour's run still going holds this hour's back,
// and the reconcile looks again soon rather than at the next hour.
func TestTheCompactWaitsForAnEarlierRunStillGoing(t *testing.T) {
	running := kvCompactSeed(t, kvCompactTestHour.Add(-time.Hour), batchv1.JobStatus{Active: 1})
	r, cl := kvCompactRig(t, running)
	agent := kvCompactAgent(t, cl)
	if got := r.reconcileA2ASessionStateCompact(context.Background(), agent, kvCompactTestHour); got != a2aKVCompactActiveRecheck {
		t.Errorf("requeue %v, want %v while an earlier run is going", got, a2aKVCompactActiveRecheck)
	}
	if jobs := kvCompactJobs(t, cl); len(jobs) != 1 || jobs[0].Name != running.Name {
		t.Errorf("compact Jobs %v, want only the running %s", jobs, running.Name)
	}
}

// A failed run is logged and the next hour's goes ahead; nothing errors.
func TestAFailedCompactDoesNotStopTheNextHour(t *testing.T) {
	failed := kvCompactSeed(t, kvCompactTestHour.Add(-time.Hour), batchv1.JobStatus{
		Failed:     1,
		Conditions: []batchv1.JobCondition{{Type: batchv1.JobFailed, Status: corev1.ConditionTrue, Reason: batchv1.JobReasonDeadlineExceeded}},
	})
	r, cl := kvCompactRig(t, failed)
	agent := kvCompactAgent(t, cl)
	if got, want := r.reconcileA2ASessionStateCompact(context.Background(), agent, kvCompactTestHour), 40*time.Minute+a2aKVCompactHourSlack; got != want {
		t.Errorf("requeue %v, want %v", got, want)
	}
	if n := len(kvCompactJobs(t, cl)); n != 2 {
		t.Errorf("%d compact Jobs, want the failed one and this hour's", n)
	}
	if _, logged := r.a2aKVCompactFailureLogged.Load(failed.UID); !logged {
		t.Error("the failed run was not recorded as logged")
	}
}

// Through Reconcile: nothing before the provision Job succeeds, one Job
// after, the same one on the next pass, and the result requeues before the
// next hour.
func TestTheReconcileCreatesTheCompactOnlyOnAProvisionedBus(t *testing.T) {
	agent := a2aTestAgent()
	r, cl, req := a2aGateTestReconciler(t, agent)
	ctx := context.Background()
	for i := 0; i < 2; i++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d: %v", i+1, err)
		}
	}
	letTheGatewayThrough(t, ctx, cl, r, req, agent)
	if jobs := kvCompactJobs(t, cl); len(jobs) != 0 {
		t.Fatalf("%d compact Jobs before the provision Job succeeded, want none", len(jobs))
	}
	completeTheProvisionJob(t, ctx, cl, agent)
	var res ctrl.Result
	for i := 0; i < 2; i++ {
		var err error
		if res, err = r.Reconcile(ctx, req); err != nil {
			t.Fatal(err)
		}
	}
	jobs := kvCompactJobs(t, cl)
	if len(jobs) != 1 {
		t.Fatalf("%d compact Jobs on a provisioned bus after two passes, want 1", len(jobs))
	}
	if !strings.HasPrefix(jobs[0].Name, agent.Name+a2aKVCompactJobNameInfix) {
		t.Errorf("compact Job %q", jobs[0].Name)
	}
	if res.RequeueAfter <= 0 || res.RequeueAfter > time.Hour+a2aKVCompactHourSlack {
		t.Errorf("RequeueAfter %v, want a requeue no later than the next hour", res.RequeueAfter)
	}
}
