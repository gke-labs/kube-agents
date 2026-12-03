package controller

import (
	"context"
	"fmt"
	"reflect"
	"strings"
	"testing"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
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

// kvCompactTestOperatorImage is OPERATOR_IMAGE in the compact's tests.
const kvCompactTestOperatorImage = "example.test/kube-agents/k8s-operator:v9"

func TestBuildA2ASessionStateCompactJob(t *testing.T) {
	t.Setenv(operatorImageEnvVar, kvCompactTestOperatorImage)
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
	if pod.ServiceAccountName != a2aKVCompactServiceAccountName(agent) || pod.ServiceAccountName == provision.ServiceAccountName {
		t.Errorf("serviceAccountName %q, want the kv-compact identity's %q", pod.ServiceAccountName, a2aKVCompactServiceAccountName(agent))
	}
	if id := kvCompactIdentity(agent, agent.Namespace); id.serviceAccount != a2aServiceAccountName(agent.Namespace, pod.ServiceAccountName) || id.user != a2aKVCompactUser {
		t.Errorf("the Job runs as %s; the kv-compact principal is keyed on %s", pod.ServiceAccountName, id.serviceAccount)
	}
	if pod.AutomountServiceAccountToken == nil || *pod.AutomountServiceAccountToken {
		t.Error("the API token is automounted; the pod's only credential is the projected bus token")
	}
	if len(pod.Containers) != 1 || len(pod.InitContainers) != 0 {
		t.Fatalf("%d containers, %d init containers; want the compact alone", len(pod.Containers), len(pod.InitContainers))
	}
	c := pod.Containers[0]
	// The operator's own image and binary (cmd/main.go's kv-compact), so
	// the compact is the Go code the real-server tests drive.
	if c.Image != kvCompactTestOperatorImage {
		t.Errorf("image %q, want the operator's %q", c.Image, kvCompactTestOperatorImage)
	}
	wantCmd := []string{busMigrationBinary, "kv-compact",
		"--server", a2aNATSTLSScheme + a2aNATSAddress(agent),
		"--ca-file", a2aNATSCAFile(),
		"--user", a2aKVCompactUser,
		"--token-file", a2aBusTokenPath + "/" + a2aBusTokenFile,
		"--bucket", a2aSessionStateBucket,
	}
	if !reflect.DeepEqual(c.Command, wantCmd) || len(c.Args) != 0 {
		t.Errorf("command %q args %q, want %q", c.Command, c.Args, wantCmd)
	}
	// The pod's posture: its own ServiceAccount (above) with no API token,
	// no RBAC, the bus token and CA as its only volumes, non-root on a
	// read-only root.
	wantVolumes := []corev1.Volume{a2aBusTokenVolumeSource(), a2aNATSCABundleVolume(agent)}
	if !reflect.DeepEqual(pod.Volumes, wantVolumes) {
		t.Errorf("volumes %+v, want the bus token and the CA bundle alone", pod.Volumes)
	}
	wantMounts := []corev1.VolumeMount{a2aBusTokenVolumeMount(), a2aNATSCABundleMount()}
	if !reflect.DeepEqual(c.VolumeMounts, wantMounts) {
		t.Errorf("mounts %+v, want the bus token and the CA bundle alone", c.VolumeMounts)
	}
	for _, m := range c.VolumeMounts {
		if !m.ReadOnly {
			t.Errorf("mount %s is writable", m.Name)
		}
	}
	if !reflect.DeepEqual(c.SecurityContext, hardenedSecurityContext()) || c.SecurityContext.ReadOnlyRootFilesystem == nil || !*c.SecurityContext.ReadOnlyRootFilesystem {
		t.Errorf("container securityContext %+v, want the hardened one with a read-only root", c.SecurityContext)
	}
	if psc := pod.SecurityContext; psc == nil || psc.RunAsNonRoot == nil || !*psc.RunAsNonRoot || psc.SeccompProfile == nil || psc.SeccompProfile.Type != corev1.SeccompProfileTypeRuntimeDefault {
		t.Errorf("pod securityContext %+v, want non-root under RuntimeDefault seccomp", pod.SecurityContext)
	}
	if !reflect.DeepEqual(pod.ImagePullSecrets, resolveImagePullSecrets(agent.Spec.Deployment)) {
		t.Errorf("imagePullSecrets %v, want the install's", pod.ImagePullSecrets)
	}
	// A soft heap limit under the container's, so the runtime collects
	// before a large bucket's marker list gets the pod killed. No other env:
	// the compact takes everything else as flags.
	if len(c.Env) != 1 || c.Env[0].Name != "GOMEMLIMIT" || c.Env[0].ValueFrom != nil {
		t.Fatalf("env %+v, want GOMEMLIMIT alone", c.Env)
	}
	if soft, hard := resource.MustParse(strings.TrimSuffix(c.Env[0].Value, "B")), c.Resources.Limits[corev1.ResourceMemory]; soft.Cmp(hard) >= 0 {
		t.Errorf("GOMEMLIMIT %s is not below the memory limit %s", c.Env[0].Value, hard.String())
	}
	// Memory for a full bucket's markers (a2aKVCompactMemoryLimit); CPU
	// and the provision Job's own memory as they were.
	pc := provision.Containers[0]
	if got := c.Resources.Limits[corev1.ResourceMemory]; got.Cmp(resource.MustParse("768Mi")) != 0 {
		t.Errorf("memory limit %s, want 768Mi", got.String())
	}
	if got := pc.Resources.Limits[corev1.ResourceMemory]; got.Cmp(resource.MustParse(a2aProvisionMemoryLimit)) != 0 {
		t.Errorf("the provision Job's memory limit moved to %s", got.String())
	}
	if c.Resources.Limits[corev1.ResourceCPU] != pc.Resources.Limits[corev1.ResourceCPU] {
		t.Error("the compact's CPU limit differs from the provision Job's")
	}
}

// A long name fits a label, keeps its hour, and two agents whose names share
// everything that fits still get different Jobs.
func TestA2AKVCompactJobNameFitsALabel(t *testing.T) {
	agent := a2aTestAgent()
	agent.Name = strings.Repeat("a", 60) + "-b"
	other := a2aTestAgent()
	other.Name = strings.Repeat("a", 60) + "-c"
	name := a2aKVCompactJobName(agent, kvCompactTestHour)
	for _, n := range []string{name, a2aKVCompactJobName(other, kvCompactTestHour)} {
		if errs := validation.IsDNS1123Label(n); len(errs) != 0 {
			t.Errorf("%q: %v", n, errs)
		}
		if !strings.HasSuffix(n, a2aKVCompactJobNameInfix+"2026120114") {
			t.Errorf("%q lost its hour", n)
		}
	}
	if name == a2aKVCompactJobName(other, kvCompactTestHour) {
		t.Errorf("two agents sharing a long prefix share the Job name %q", name)
	}
	if name != a2aKVCompactJobName(agent, kvCompactTestHour.Add(30*time.Minute)) {
		t.Error("a long name is not one per hour")
	}
	// A name that fits is left as it is.
	if got := a2aKVCompactJobName(a2aTestAgent(), kvCompactTestHour); got != "test-agent-a2a-kv-compact-2026120114" {
		t.Errorf("short name %q", got)
	}
}

// Two agents in one namespace whose names share every character the Job
// name keeps each get their own Job.
func TestTwoAgentsSharingALongPrefixEachCompact(t *testing.T) {
	scheme := setupScheme()
	a, b := a2aTestAgent(), a2aTestAgent()
	a.Name, a.UID = strings.Repeat("x", 50)+"-one", types.UID("uid-a")
	b.Name, b.UID = strings.Repeat("x", 50)+"-two", types.UID("uid-b")
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(a, b).WithStatusSubresource(&batchv1.Job{}).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	for _, agent := range []*agentv1alpha1.PlatformAgent{a, b} {
		r.reconcileA2ASessionStateCompact(context.Background(), agent, kvCompactTestHour)
	}
	jobs := kvCompactJobs(t, cl)
	if len(jobs) != 2 {
		t.Fatalf("%d compact Jobs for two agents, want 2", len(jobs))
	}
	for _, agent := range []*agentv1alpha1.PlatformAgent{a, b} {
		job := &batchv1.Job{}
		if err := cl.Get(context.Background(), types.NamespacedName{Namespace: agent.Namespace, Name: a2aKVCompactJobName(agent, kvCompactTestHour)}, job); err != nil || !metav1.IsControlledBy(job, agent) {
			t.Errorf("%s has no Job of its own this hour: %v", agent.Name, err)
		}
	}
}

// A Job under this hour's name that the agent doesn't control is not taken
// for its run: nothing is created over it, nothing errors, and the reconcile
// comes back at the next hour rather than spinning.
func TestAForeignJobUnderTheHoursNameIsLeftAlone(t *testing.T) {
	foreign := buildA2ASessionStateCompactJob(a2aTestAgent(), kvCompactTestHour)
	foreign.OwnerReferences = nil
	r, cl := kvCompactRig(t, foreign)
	agent := kvCompactAgent(t, cl)
	if got, want := r.reconcileA2ASessionStateCompact(context.Background(), agent, kvCompactTestHour), 40*time.Minute+a2aKVCompactHourSlack; got != want {
		t.Errorf("requeue %v, want %v", got, want)
	}
	jobs := kvCompactJobs(t, cl)
	if len(jobs) != 1 || metav1.IsControlledBy(&jobs[0], agent) {
		t.Errorf("compact Jobs %+v, want the foreign one alone", jobs)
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
// after, the same one on the next pass, and the result requeues for the
// compact's next hour. The clock stands ten seconds before an hour, so the
// compact's requeue (fifteen seconds) is below every other requeue the pass
// can take, and the result is decisive about it.
func TestTheReconcileCreatesTheCompactOnlyOnAProvisionedBus(t *testing.T) {
	t.Setenv(operatorImageEnvVar, kvCompactTestOperatorImage)
	standAt := time.Date(2026, 12, 1, 14, 59, 50, 0, time.UTC)
	restore := a2aKVCompactClock
	a2aKVCompactClock = func() time.Time { return standAt }
	t.Cleanup(func() { a2aKVCompactClock = restore })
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
	if want := a2aKVCompactJobName(agent, standAt); jobs[0].Name != want {
		t.Errorf("compact Job %q, want %q", jobs[0].Name, want)
	}
	if want := 10*time.Second + a2aKVCompactHourSlack; res.RequeueAfter != want {
		t.Errorf("RequeueAfter %v, want %v, the compact's next hour", res.RequeueAfter, want)
	}
}

// A bus migration holding provisioning holds the compact too: the streams
// are being taken apart underneath it. Asked of the hook's gate, with the
// same agent before, during and after a run.
func TestABusMigrationHoldSuppressesTheCompact(t *testing.T) {
	t.Setenv(operatorImageEnvVar, kvCompactTestOperatorImage)
	agent := a2aTestAgent()
	if !a2aKVCompactWanted(agent, true) {
		t.Fatal("a provisioned bus with no migration does not compact")
	}
	if a2aKVCompactWanted(agent, false) {
		t.Error("an unprovisioned bus compacts")
	}
	agent.Status.BusMigration = &agentv1alpha1.BusMigrationStatus{
		Leg: string(busMigrationGrow), RunID: "1-1", Phase: string(busMigrationSnapshot),
		Deadline: metav1.NewTime(kvCompactTestHour.Add(time.Hour)),
	}
	if !busMigrationHoldsProvision(agent) {
		t.Fatal("precondition: the run does not hold provisioning")
	}
	if a2aKVCompactWanted(agent, true) {
		t.Error("the compact runs during a bus migration that holds provisioning")
	}
	agent.Status.BusMigration.Phase = string(busMigrationDone)
	if busMigrationHoldsProvision(agent) {
		t.Fatal("a Done migration still holds provisioning, so this test's after-case no longer tests the release; pick the phase that does")
	}
	if !a2aKVCompactWanted(agent, true) {
		t.Error("the compact stays held after the migration finished")
	}
}

// The foreign-Job record holds one entry per agent, the latest foreign Job,
// so foreign Jobs over many hours don't grow it; a repeat isn't logged again.
func TestTheForeignJobRecordStaysOneEntryPerAgent(t *testing.T) {
	var foreigns []client.Object
	for h := 0; h < 3; h++ {
		f := buildA2ASessionStateCompactJob(a2aTestAgent(), kvCompactTestHour.Add(time.Duration(h)*time.Hour))
		f.OwnerReferences = nil
		f.UID = types.UID(fmt.Sprintf("foreign-%d", h))
		foreigns = append(foreigns, f)
	}
	r, cl := kvCompactRig(t, foreigns...)
	agent := kvCompactAgent(t, cl)
	for h := 0; h < 3; h++ {
		r.reconcileA2ASessionStateCompact(context.Background(), agent, kvCompactTestHour.Add(time.Duration(h)*time.Hour))
		r.reconcileA2ASessionStateCompact(context.Background(), agent, kvCompactTestHour.Add(time.Duration(h)*time.Hour+time.Minute))
	}
	n := 0
	r.a2aKVCompactForeignLogged.Range(func(_, _ any) bool { n++; return true })
	if n != 1 {
		t.Errorf("the foreign-Job record holds %d entries after three hours of foreign Jobs, want 1", n)
	}
	if got, ok := r.a2aKVCompactForeignLogged.Load(client.ObjectKeyFromObject(agent)); !ok || got != types.UID("foreign-2") {
		t.Errorf("the agent's foreign-Job entry is %v, want the latest hour's", got)
	}
}

// Deleting the agent forgets both compact records for it, and only for it.
func TestForgettingAnAgentClearsItsCompactRecords(t *testing.T) {
	r := &PlatformAgentReconciler{}
	agent := a2aTestAgent()
	other := a2aTestAgent()
	other.Name = "other"
	key, otherKey := client.ObjectKeyFromObject(agent), client.ObjectKeyFromObject(other)
	r.a2aKVCompactFailureLogged.Store(types.UID("mine"), key)
	r.a2aKVCompactFailureLogged.Store(types.UID("theirs"), otherKey)
	r.a2aKVCompactForeignLogged.Store(key, types.UID("f1"))
	r.a2aKVCompactForeignLogged.Store(otherKey, types.UID("f2"))

	r.forgetUsageStatus(agent)

	if _, ok := r.a2aKVCompactFailureLogged.Load(types.UID("mine")); ok {
		t.Error("the deleted agent's failed-Job record survived")
	}
	if _, ok := r.a2aKVCompactForeignLogged.Load(key); ok {
		t.Error("the deleted agent's foreign-Job record survived")
	}
	if _, ok := r.a2aKVCompactFailureLogged.Load(types.UID("theirs")); !ok {
		t.Error("another agent's failed-Job record was cleared")
	}
	if _, ok := r.a2aKVCompactForeignLogged.Load(otherKey); !ok {
		t.Error("another agent's foreign-Job record was cleared")
	}
}

// Without OPERATOR_IMAGE the compact runs the published operator image at
// the build's own release tag, derived as the bus components' images are
// (a2aReleaseImage), so the Job is made and its binary is this operator's
// version.
func TestTheCompactImageFallsBackToTheReleasedOperator(t *testing.T) {
	agent := a2aTestAgent()
	t.Setenv(operatorImageEnvVar, "")
	t.Setenv(platformAgentImageEnvVar, "")
	want := deriveImageFromOperator(defaultPlatformAgentImage(), a2aKVCompactOperatorRepository)
	if !strings.Contains(want, "/k8s-operator:") {
		t.Fatalf("the derived image %q is not the operator's repository", want)
	}
	if got := buildA2ASessionStateCompactJob(agent, kvCompactTestHour).Spec.Template.Spec.Containers[0].Image; got != want {
		t.Errorf("image %q with no OPERATOR_IMAGE, want %q", got, want)
	}
	if !a2aKVCompactWanted(agent, true) {
		t.Error("the compact is not wanted on a provisioned bus with no OPERATOR_IMAGE")
	}
	t.Setenv(operatorImageEnvVar, kvCompactTestOperatorImage)
	if got := buildA2ASessionStateCompactJob(agent, kvCompactTestHour).Spec.Template.Spec.Containers[0].Image; got != kvCompactTestOperatorImage {
		t.Errorf("image %q, want OPERATOR_IMAGE %q", got, kvCompactTestOperatorImage)
	}
}
