package controller

import (
	"context"
	"encoding/json"
	"os"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// #8095: the raise principal holds exactly the two subjects the raise
// sends, STREAM.INFO.TASKS and STREAM.UPDATE.TASKS, and its own inbox.
func TestTheTasksRaisePrincipalHoldsExactlyItsTwoSubjects(t *testing.T) {
	agent := authMapTestAgent()
	id := tasksRaiseIdentity(agent, agent.Namespace)
	if want := []string{"$JS.API.STREAM.INFO.TASKS", "$JS.API.STREAM.UPDATE.TASKS"}; !reflect.DeepEqual(id.publish, want) {
		t.Errorf("tasks-raise publishes %q, want exactly %q", id.publish, want)
	}
	if want := []string{"_INBOX.tasks-raise.>"}; !reflect.DeepEqual(id.subscribe, want) {
		t.Errorf("tasks-raise subscribes %q, want exactly %q", id.subscribe, want)
	}
	if len(id.denyPublish)+len(id.denySubscribe) != 0 || id.narrowing != "" {
		t.Errorf("tasks-raise carries deny lists or a narrowing: %+v", id)
	}
	if id.account != a2aAccountControl || id.auth != a2aAuthCallout {
		t.Errorf("tasks-raise is in account %q by %v, want TRUSTED through the callout", id.account, id.auth)
	}
	if want := "system:serviceaccount:kubeagents-system:agent-a2a-tasks-raise"; id.serviceAccount != want {
		t.Errorf("tasks-raise is keyed on %q, want %q", id.serviceAccount, want)
	}

	doc, err := renderA2AAuthMapRaising(agent, nil, nil, nil, true)
	if err != nil {
		t.Fatal(err)
	}
	var entry *a2aAuthMapIdentity
	for i := range doc.Identities {
		if doc.Identities[i].User == a2aTasksRaiseUser {
			if entry != nil {
				t.Fatal("the map carries tasks-raise twice")
			}
			entry = &doc.Identities[i]
		}
	}
	if entry == nil {
		t.Fatal("a map rendered for the raise carries no tasks-raise entry")
	}
	if !reflect.DeepEqual(entry.Grants, a2aAuthMapGrants{Publish: id.publish, Subscribe: id.subscribe}) {
		t.Errorf("the map's tasks-raise grants are %+v, want the identity's", entry.Grants)
	}
}

// #8095: the raise principal is in the map only for a pass that wants the
// raise, and never under a bus migration's freeze. With it or without it,
// every other entry is the same, so provision's grants don't move: they are
// checked against the committed golden the callout's contract test reads.
func TestTheTasksRaiseLeavesEveryOtherPrincipalAsItWas(t *testing.T) {
	agent := authMapTestAgent()
	without, err := renderA2AAuthMapRaising(agent, nil, nil, nil, false)
	if err != nil {
		t.Fatal(err)
	}
	with, err := renderA2AAuthMapRaising(agent, nil, nil, nil, true)
	if err != nil {
		t.Fatal(err)
	}
	for _, id := range without.Identities {
		if id.User == a2aTasksRaiseUser {
			t.Fatal("a map rendered without the raise carries tasks-raise")
		}
	}
	if len(with.Identities) != len(without.Identities)+1 || !reflect.DeepEqual(with.Identities[:len(without.Identities)], without.Identities) {
		t.Errorf("the raise changed entries other than its own:\nwithout: %+v\nwith:    %+v", without.Identities, with.Identities)
	}
	if with.Version == without.Version {
		t.Error("the map's version doesn't move with the raise's entry; BusCredentialsReady could not tell the two apart")
	}

	// The provision principal's subjects, against the golden.
	raw, err := os.ReadFile(calloutFixturePath)
	if err != nil {
		t.Fatal(err)
	}
	var golden a2aAuthMapDocument
	if err := json.Unmarshal(raw, &golden); err != nil {
		t.Fatal(err)
	}
	find := func(doc a2aAuthMapDocument, user string) *a2aAuthMapIdentity {
		for i := range doc.Identities {
			if doc.Identities[i].User == user {
				return &doc.Identities[i]
			}
		}
		return nil
	}
	want := find(golden, "provision")
	if want == nil {
		t.Fatal("the golden map has no provision entry")
	}
	for name, doc := range map[string]a2aAuthMapDocument{"without the raise": without, "with the raise": with} {
		got := find(doc, "provision")
		if got == nil || !reflect.DeepEqual(*got, *want) {
			t.Errorf("%s, provision renders %+v, want the golden's %+v", name, got, want)
		}
		for _, subj := range got.Grants.Publish {
			if strings.Contains(subj, "STREAM.UPDATE") || strings.Contains(subj, "STREAM.DELETE") || strings.Contains(subj, "STREAM.PURGE") {
				t.Errorf("%s, provision holds %s", name, subj)
			}
		}
	}

	frozen := authMapTestAgent()
	frozen.Status.BusMigration = &agentv1alpha1.BusMigrationStatus{Leg: string(busMigrationGrow), RunID: "3-1", Phase: string(busMigrationFreezing)}
	if !busMigrationFreezeActive(frozen) {
		t.Fatal("the fixture's run is not in its freeze")
	}
	doc, err := renderA2AAuthMapRaising(frozen, nil, nil, nil, true)
	if err != nil {
		t.Fatal(err)
	}
	if find(doc, a2aTasksRaiseUser) != nil {
		t.Error("a frozen bus's map carries tasks-raise")
	}
}

// tasksRaiseJobFixture is tasksRaiseFixture on the session route, every
// server on version, TASKS at width.
func tasksRaiseJobFixture(t *testing.T, version string, width int) (*PlatformAgentReconciler, *agentv1alpha1.PlatformAgent, *int) {
	t.Helper()
	r, agent := tasksRaiseFixture(t, map[string]string{"0": version, "1": version, "2": version})
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{DefaultRoute: ptr.To(agentv1alpha1.DefaultRouteSession)}}
	reads := new(int)
	r.busStreamState = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
		*reads++
		return map[string]a2aBusStream{a2aTasksStream: {MaxConsumers: width}}, nil
	}
	return r, agent, reads
}

// #8095: the raise is wanted only on a narrow TASKS with the gate open, and
// at the width this PlatformAgent renders.
func TestTheTasksRaiseIsWantedOnlyWhileTheGateIsOpen(t *testing.T) {
	ctx := context.Background()
	probe := a2aTestAgentWithBusReplicas(3)
	probe.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{DefaultRoute: ptr.To(agentv1alpha1.DefaultRouteSession)}}
	rendered := a2aTasksMaxConsumers(probe)

	r, agent, _ := tasksRaiseJobFixture(t, "2.12.1", rendered-1)
	if want, why := r.tasksRaiseWanted(ctx, agent); want != rendered {
		t.Errorf("narrow TASKS, every server on 2.12: want %d (%s), want the rendered %d", want, why, rendered)
	}

	r, agent, _ = tasksRaiseJobFixture(t, "2.10.29", rendered-1)
	if want, why := r.tasksRaiseWanted(ctx, agent); want != 0 || !strings.Contains(why, "below nats-server 2.12") {
		t.Errorf("narrow TASKS on 2.10: want %d (%s), want 0 and the version named", want, why)
	}
	// The closed verdict is reused: the servers moving to 2.12 inside the
	// reuse window are seen on the next read, not this one.
	v := map[string]a2aBusVarz{}
	for i := range 3 {
		v[a2aNATSName(agent)+"-"+strconv.Itoa(i)] = a2aBusVarz{Start: t0, Loaded: t0, Version: "2.12.1"}
	}
	r.busVarz = varzOf(v)
	if want, _ := r.tasksRaiseWanted(ctx, agent); want != 0 {
		t.Errorf("within the reuse window the closed verdict should hold, got want %d", want)
	}
	r.tasksRaiseVerdicts.Delete(client.ObjectKeyFromObject(agent))
	if want, why := r.tasksRaiseWanted(ctx, agent); want != rendered {
		t.Errorf("past the reuse window on 2.12: want %d (%s), want %d", want, why, rendered)
	}

	for _, width := range []int{rendered, rendered + 10, -1} {
		r, agent, _ = tasksRaiseJobFixture(t, "2.12.1", width)
		if want, _ := r.tasksRaiseWanted(ctx, agent); want != 0 {
			t.Errorf("TASKS at %d: want %d, want 0", width, want)
		}
	}

	// The platform route reads nothing off the bus unless the provision Job
	// was refused for the width.
	r, agent, reads := tasksRaiseJobFixture(t, "2.12.1", rendered-1)
	agent.Spec.Harness = nil
	if want, _ := r.tasksRaiseWanted(ctx, agent); want != 0 || *reads != 0 {
		t.Errorf("platform route: want %d after %d bus reads, want 0 and none", want, *reads)
	}

	// A bus migration under way holds it.
	r, agent, _ = tasksRaiseJobFixture(t, "2.12.1", rendered-1)
	agent.Status.BusMigration = &agentv1alpha1.BusMigrationStatus{Phase: string(busMigrationFreezing)}
	if want, _ := r.tasksRaiseWanted(ctx, agent); want != 0 {
		t.Errorf("a migration in its freeze: want %d, want 0", want)
	}

	// A failed run for the width holds it until its TTL removes the Job.
	r, agent, _ = tasksRaiseJobFixture(t, "2.12.1", rendered-1)
	failed := ownedTasksRaiseJob(t, r, agent, rendered)
	failed.Status.Conditions = []batchv1.JobCondition{{Type: batchv1.JobFailed, Status: corev1.ConditionTrue}}
	if err := r.Status().Update(ctx, failed); err != nil {
		t.Fatal(err)
	}
	if want, why := r.tasksRaiseWanted(ctx, agent); want != 0 || !strings.Contains(why, "failed") {
		t.Errorf("a failed run: want %d (%s), want 0 and the failure named", want, why)
	}
}

// ownedTasksRaiseJob creates the raise Job for width want, owned by agent.
func ownedTasksRaiseJob(t *testing.T, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent, want int) *batchv1.Job {
	t.Helper()
	job := buildA2ATasksRaiseJob(agent, want)
	job.Labels[labelInstance] = instanceLabel(agent.Namespace, agent.Name)
	job.OwnerReferences = []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: agent.Name, UID: agent.UID, Controller: ptr.To(true)}}
	if err := r.Create(context.Background(), job); err != nil {
		t.Fatal(err)
	}
	return job
}

// #8095: the Job and its ServiceAccount are absent while the raise isn't
// wanted (a pass with the gate closed); with it wanted the ServiceAccount
// comes first, and the Job only once every callout serves the map with the
// principal.
func TestTheTasksRaiseJobIsAbsentWhenTheGateIsClosed(t *testing.T) {
	ctx := context.Background()
	r, agent, _ := tasksRaiseJobFixture(t, "2.10.29", 10)
	want, why := r.tasksRaiseWanted(ctx, agent)
	if want != 0 || !strings.Contains(why, "below nats-server 2.12") {
		t.Fatalf("on 2.10: want %d (%s), want 0 and the version named", want, why)
	}
	// What an earlier pass, with the gate open, left: the ServiceAccount, a
	// running Job, and a failed one for another width.
	sa := buildA2ATasksRaiseServiceAccount(agent)
	sa.OwnerReferences = []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: agent.Name, UID: agent.UID, Controller: ptr.To(true)}}
	if err := r.Create(ctx, sa); err != nil {
		t.Fatal(err)
	}
	running := ownedTasksRaiseJob(t, r, agent, 200)
	failed := ownedTasksRaiseJob(t, r, agent, 150)
	failed.Status.Conditions = []batchv1.JobCondition{{Type: batchv1.JobFailed, Status: corev1.ConditionTrue}}
	if err := r.Status().Update(ctx, failed); err != nil {
		t.Fatal(err)
	}

	// The kept failed Job brings the pass back for the retry; the
	// controller doesn't watch Jobs.
	if requeue := r.reconcileA2ATasksRaise(ctx, agent, want, true); requeue != a2aTasksRaiseHeldRecheck {
		t.Errorf("a pass with the raise not wanted and a failed run kept asks for a requeue in %s, want %s", requeue, a2aTasksRaiseHeldRecheck)
	}
	if err := r.Get(ctx, client.ObjectKeyFromObject(running), &batchv1.Job{}); !apierrors.IsNotFound(err) {
		t.Errorf("the running raise Job is still there with the gate closed: %v", err)
	}
	if err := r.Get(ctx, client.ObjectKeyFromObject(sa), &corev1.ServiceAccount{}); !apierrors.IsNotFound(err) {
		t.Errorf("the raise ServiceAccount is still there with the gate closed: %v", err)
	}
	if err := r.Get(ctx, client.ObjectKeyFromObject(failed), &batchv1.Job{}); err != nil {
		t.Errorf("the failed raise Job, kept for its log until its TTL, is gone: %v", err)
	}

	// Wanted, but the callouts don't serve the map with the principal yet:
	// the ServiceAccount, no Job.
	if requeue := r.reconcileA2ATasksRaise(ctx, agent, 200, false); requeue != a2aTasksRaiseRecheck {
		t.Errorf("a pending raise requeues in %s, want %s", requeue, a2aTasksRaiseRecheck)
	}
	if err := r.Get(ctx, client.ObjectKeyFromObject(sa), &corev1.ServiceAccount{}); err != nil {
		t.Errorf("the raise ServiceAccount is missing for a wanted raise: %v", err)
	}
	var jobs batchv1.JobList
	if err := r.List(ctx, &jobs, client.InNamespace(agent.Namespace), client.MatchingLabels{a2aComponentLabel: a2aTasksRaiseComponent}); err != nil {
		t.Fatal(err)
	}
	if names := jobNames(jobs); !reflect.DeepEqual(names, []string{failed.Name}) {
		t.Errorf("before the callouts serve the principal the raise Jobs are %v, want only the failed one", names)
	}

	// Served: the Job, as the identity's ServiceAccount, at the width.
	r.reconcileA2ATasksRaise(ctx, agent, 200, true)
	job := &batchv1.Job{}
	if err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aTasksRaiseJobName(agent, 200)}, job); err != nil {
		t.Fatalf("the raise Job is missing once the callouts serve the principal: %v", err)
	}
	spec := job.Spec.Template.Spec
	if spec.ServiceAccountName != a2aTasksRaiseServiceAccountName(agent) || ptr.Deref(spec.AutomountServiceAccountToken, true) {
		t.Errorf("the Job runs as %q with automount %v, want the raise ServiceAccount and no API token", spec.ServiceAccountName, spec.AutomountServiceAccountToken)
	}
	if ptr.Deref(job.Spec.BackoffLimit, -1) != 0 || job.Spec.TTLSecondsAfterFinished == nil || job.Spec.ActiveDeadlineSeconds == nil {
		t.Errorf("the Job's backoff %v, TTL %v, deadline %v; want 0, set, set", job.Spec.BackoffLimit, job.Spec.TTLSecondsAfterFinished, job.Spec.ActiveDeadlineSeconds)
	}
	cmd := strings.Join(spec.Containers[0].Command, " ")
	for _, part := range []string{"tasks-raise", "--user tasks-raise", "--stream TASKS", "--max-consumers 200"} {
		if !strings.Contains(cmd, part) {
			t.Errorf("the Job's command %q lacks %q", cmd, part)
		}
	}
	if !metav1.IsControlledBy(job, agent) {
		t.Error("the raise Job is not controlled by the agent")
	}

	// A new width: the old width's running Job is deleted in the
	// foreground, and the new one waits until it is gone, so two raise pods
	// never run at once.
	list := func() []string {
		t.Helper()
		if err := r.List(ctx, &jobs, client.InNamespace(agent.Namespace), client.MatchingLabels{a2aComponentLabel: a2aTasksRaiseComponent}); err != nil {
			t.Fatal(err)
		}
		return jobNames(jobs)
	}
	// A finalizer stands in for the pod the foreground delete waits on.
	job.Finalizers = []string{"test/pod-still-running"}
	if err := r.Update(ctx, job); err != nil {
		t.Fatal(err)
	}
	r.reconcileA2ATasksRaise(ctx, agent, 260, true)
	old := &batchv1.Job{}
	if err := r.Get(ctx, client.ObjectKeyFromObject(job), old); err != nil || old.DeletionTimestamp == nil {
		t.Fatalf("the old width's Job after the width moved: %v, deleting %v; want it being deleted", err, old.DeletionTimestamp)
	}
	if names, want := list(), []string{failed.Name}; !reflect.DeepEqual(names, want) {
		t.Errorf("while the old width's Job drains the raise Jobs are %v, want %v", names, want)
	}
	// The pod is gone and the delete finishes.
	old.Finalizers = nil
	if err := r.Update(ctx, old); err != nil && !apierrors.IsNotFound(err) {
		t.Fatal(err)
	}
	r.reconcileA2ATasksRaise(ctx, agent, 260, true)
	if names, want := list(), []string{failed.Name, a2aTasksRaiseJobName(agent, 260)}; !reflect.DeepEqual(names, want) {
		t.Errorf("once the old width's Job is gone the raise Jobs are %v, want %v", names, want)
	}
}

func jobNames(jobs batchv1.JobList) []string {
	var names []string
	for _, j := range jobs.Items {
		if j.DeletionTimestamp == nil {
			names = append(names, j.Name)
		}
	}
	slices.Sort(names)
	return names
}

// The bus fence admits the raise Job's pod: some ingress peer selects the
// pod template's labels. Without it the Job's dial times out.
func TestTheBusFenceAdmitsTheTasksRaisePod(t *testing.T) {
	agent := a2aTestAgent()
	pod := labels.Set(buildA2ATasksRaiseJob(agent, 200).Spec.Template.Labels)
	for _, rule := range buildA2ANATSNetworkPolicy(agent).Spec.Ingress {
		for _, peer := range rule.From {
			if peer.PodSelector == nil || peer.NamespaceSelector != nil {
				continue
			}
			sel, err := metav1.LabelSelectorAsSelector(peer.PodSelector)
			if err != nil {
				t.Fatal(err)
			}
			if sel.Matches(pod) && len(peer.PodSelector.MatchLabels) > 0 {
				return
			}
		}
	}
	t.Errorf("no peer of the bus's NetworkPolicy selects the raise pod's labels %v", pod)
}

// #8095: a completed raise re-runs a provision Job that was refused only for
// TASKS's width, so BusProvisioned doesn't wait out that Job's TTL; any other
// failed provision Job is left.
func TestACompletedTasksRaiseRerunsTheProvisionJobRefusedForWidth(t *testing.T) {
	ctx := context.Background()
	for _, tc := range []struct {
		name   string
		reason string
		gone   bool
	}{
		{"refused for the width", batchv1.JobReasonPodFailurePolicy, true},
		{"failed another way", batchv1.JobReasonBackoffLimitExceeded, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r, agent, _ := tasksRaiseJobFixture(t, "2.12.1", 10)
			provision := buildA2AProvisionJob(agent)
			provision.Labels[labelInstance] = instanceLabel(agent.Namespace, agent.Name)
			provision.OwnerReferences = []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: agent.Name, UID: agent.UID, Controller: ptr.To(true)}}
			if err := r.Create(ctx, provision); err != nil {
				t.Fatal(err)
			}
			provision.Status.Conditions = []batchv1.JobCondition{{Type: batchv1.JobFailed, Status: corev1.ConditionTrue, Reason: tc.reason}}
			if err := r.Status().Update(ctx, provision); err != nil {
				t.Fatal(err)
			}
			raise := ownedTasksRaiseJob(t, r, agent, 200)
			raise.Status.Conditions = []batchv1.JobCondition{{Type: batchv1.JobComplete, Status: corev1.ConditionTrue}}
			if err := r.Status().Update(ctx, raise); err != nil {
				t.Fatal(err)
			}
			r.reconcileA2ATasksRaise(ctx, agent, 200, true)
			err := r.Get(ctx, client.ObjectKeyFromObject(provision), &batchv1.Job{})
			if gone := apierrors.IsNotFound(err); gone != tc.gone {
				t.Errorf("the provision Job gone: %v (%v), want %v", gone, err, tc.gone)
			}
		})
	}
}

// #8095 review: the principal never stands in the map with nothing using it.
// A Job this agent doesn't control under the width's name holds the raise at
// once; a raise wanted for a2aTasksRaiseStartLimit with no Job of the
// agent's (the callouts never all serving it, a create refused every pass)
// is held for the Job TTL, and the pass comes back for the retry.
func TestTheTasksRaiseIsHeldWhenItCannotStart(t *testing.T) {
	ctx := context.Background()
	probe := a2aTestAgentWithBusReplicas(3)
	probe.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{DefaultRoute: ptr.To(agentv1alpha1.DefaultRouteSession)}}
	rendered := a2aTasksMaxConsumers(probe)

	r, agent, _ := tasksRaiseJobFixture(t, "2.12.1", rendered-1)
	foreign := buildA2ATasksRaiseJob(agent, rendered)
	if err := r.Create(ctx, foreign); err != nil {
		t.Fatal(err)
	}
	if want, why := r.tasksRaiseWanted(ctx, agent); want != 0 || !strings.Contains(why, "does not control") {
		t.Errorf("a foreign Job under the name: want %d (%s), want 0 and the Job named", want, why)
	}

	r, agent, _ = tasksRaiseJobFixture(t, "2.12.1", rendered-1)
	key := client.ObjectKeyFromObject(agent)
	if want, _ := r.tasksRaiseWanted(ctx, agent); want != rendered {
		t.Fatalf("first pass: want %d, want %d", want, rendered)
	}
	// Still no Job, past the limit.
	r.tasksRaisePending.Store(key, a2aTasksRaisePending{want: rendered, since: time.Now().Add(-a2aTasksRaiseStartLimit - time.Second)})
	want, why := r.tasksRaiseWanted(ctx, agent)
	if want != 0 || !strings.Contains(why, "did not start") {
		t.Fatalf("past the start limit: want %d (%s), want 0 and the hold named", want, why)
	}
	if want, _ := r.tasksRaiseWanted(ctx, agent); want != 0 {
		t.Errorf("during the hold: want %d, want 0", want)
	}
	sa := buildA2ATasksRaiseServiceAccount(agent)
	sa.OwnerReferences = []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: agent.Name, UID: agent.UID, Controller: ptr.To(true)}}
	if err := r.Create(ctx, sa); err != nil {
		t.Fatal(err)
	}
	if requeue := r.reconcileA2ATasksRaise(ctx, agent, 0, true); requeue != a2aTasksRaiseHeldRecheck {
		t.Errorf("a held raise requeues in %s, want %s", requeue, a2aTasksRaiseHeldRecheck)
	}
	if err := r.Get(ctx, client.ObjectKeyFromObject(sa), &corev1.ServiceAccount{}); !apierrors.IsNotFound(err) {
		t.Errorf("the raise ServiceAccount stays during the hold: %v", err)
	}
	// The hold ends.
	r.tasksRaiseHeld.Store(key, time.Now().Add(-time.Second))
	if want, _ := r.tasksRaiseWanted(ctx, agent); want != rendered {
		t.Errorf("after the hold: want %d, want %d", want, rendered)
	}
	// A Job of the agent's for the width clears the clock: a run that is
	// going is not a start that timed out.
	ownedTasksRaiseJob(t, r, agent, rendered)
	r.tasksRaisePending.Store(key, a2aTasksRaisePending{want: rendered, since: time.Now().Add(-time.Hour)})
	if want, _ := r.tasksRaiseWanted(ctx, agent); want != rendered {
		t.Errorf("with the agent's Job running: want %d, want %d", want, rendered)
	}
	if _, pending := r.tasksRaisePending.Load(key); pending {
		t.Error("the start clock still runs with the agent's Job there")
	}
}

// #8095: a completed raise ends the grant. The pass that sees the Job
// complete drops the width reading; the next one reads TASKS wide, so the
// principal leaves the map, and the Job and its ServiceAccount go.
func TestACompletedTasksRaiseClearsItselfAway(t *testing.T) {
	ctx := context.Background()
	probe := a2aTestAgentWithBusReplicas(3)
	probe.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{DefaultRoute: ptr.To(agentv1alpha1.DefaultRouteSession)}}
	rendered := a2aTasksMaxConsumers(probe)

	r, agent, reads := tasksRaiseJobFixture(t, "2.12.1", rendered-1)
	width := rendered - 1
	r.busStreamState = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
		*reads++
		return map[string]a2aBusStream{a2aTasksStream: {MaxConsumers: width}}, nil
	}
	want, _ := r.tasksRaiseWanted(ctx, agent)
	if want != rendered {
		t.Fatalf("narrow: want %d, want %d", want, rendered)
	}
	r.reconcileA2ATasksRaise(ctx, agent, want, false) // the ServiceAccount
	job := ownedTasksRaiseJob(t, r, agent, rendered)
	job.Status.Conditions = []batchv1.JobCondition{{Type: batchv1.JobComplete, Status: corev1.ConditionTrue}}
	if err := r.Status().Update(ctx, job); err != nil {
		t.Fatal(err)
	}
	width = rendered // what the Job did
	r.reconcileA2ATasksRaise(ctx, agent, want, true)
	if want, why := r.tasksRaiseWanted(ctx, agent); want != 0 || why != "TASKS is wide enough" {
		t.Fatalf("after the raise: want %d (%s), want 0, wide; the width reading was not dropped", want, why)
	}
	if requeue := r.reconcileA2ATasksRaise(ctx, agent, 0, true); requeue != 0 {
		t.Errorf("a finished raise asks for a requeue in %s", requeue)
	}
	if err := r.Get(ctx, client.ObjectKeyFromObject(job), &batchv1.Job{}); !apierrors.IsNotFound(err) {
		t.Errorf("the completed raise Job is still there: %v", err)
	}
	if err := r.Get(ctx, client.ObjectKeyFromObject(buildA2ATasksRaiseServiceAccount(agent)), &corev1.ServiceAccount{}); !apierrors.IsNotFound(err) {
		t.Errorf("the raise ServiceAccount is still there: %v", err)
	}
}
