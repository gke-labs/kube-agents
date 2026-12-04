package controller

import (
	"context"
	"strconv"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The TASKS raise (#8095): a one-shot Job, as its own bus principal, that
// widens a narrow TASKS stream's max_consumers in place, rendered only while
// the raise gate is open (tasksRaiseGate: every bus server on nats-server
// 2.12 or later, the bus at rest, no bus migration in flight). Below 2.12 the
// server refuses the update and nothing here renders; a narrow stream keeps
// the session cap fitted (sessionCapRemedy) or the provision Job's refusal.
//
// What a pass does:
//   - tasksRaiseWanted decides, before the identity map is rendered, whether
//     the raise is wanted: TASKS reads narrower than this PlatformAgent
//     renders (a2aTasksMaxConsumers) and the gate is open. Only then does the
//     map carry the principal (renderA2AAuthMapRaising).
//   - reconcileA2ATasksRaise then applies the principal's ServiceAccount and
//     creates the Job, once every Ready callout serves the map that carries
//     the principal, so the Job never dials a bus that doesn't know it yet.
//   - A pass that finds the raise not wanted deletes the Job and the
//     ServiceAccount. The map rendered in the same pass already left the
//     principal out.
//
// The Job runs the operator binary's tasks-raise (internal/tasksraise),
// which reads TASKS's config, sends it back with only max_consumers
// changed, reads it again, and fails unless max_consumers is the target and
// nothing else moved.
const (
	// a2aTasksRaiseComponent is the a2aComponentLabel value the raise Job,
	// its pod and its ServiceAccount carry. Not "provision", for
	// a2aKVCompactComponent's reason.
	a2aTasksRaiseComponent = "tasks-raise"
	// a2aTasksRaiseContainerName is the Job pod's one container.
	a2aTasksRaiseContainerName = "tasks-raise"
	// a2aTasksRaiseServiceAccountSuffix names the principal's ServiceAccount.
	a2aTasksRaiseServiceAccountSuffix = "-a2a-tasks-raise"
	// a2aTasksRaiseJobNameInfix sits between the agent's name and the target
	// width, which makes the Job's name one per target: a maxSessions change
	// while a raise is pending is a new Job, and the old one is deleted.
	a2aTasksRaiseJobNameInfix = "-a2a-tasks-raise-"
	// a2aTasksRaiseBackoffLimit: no retry within the Job. A run that fails
	// stays failed, with its pod log, until its TTL removes it; the pass
	// after that, if the raise is still wanted, creates the Job again. So a
	// raise that can't succeed is tried once an hour, not in a loop.
	a2aTasksRaiseBackoffLimit = 0
	// a2aTasksRaiseDeadlineSeconds bounds a run: three requests, each
	// bounded at ten seconds by the subcommand, plus the dial.
	a2aTasksRaiseDeadlineSeconds = 120
	// a2aTasksRaiseTTLSeconds removes a finished Job, its pod and the pod's
	// mounted bus token, and paces the retry of a failed one.
	a2aTasksRaiseTTLSeconds = 3600
	// a2aTasksRaiseRecheck is how soon the reconcile looks again while the
	// raise is wanted and not done: the callouts not yet serving the map
	// with the principal, or the Job running.
	a2aTasksRaiseRecheck = 30 * time.Second
	// a2aTasksRaiseClosedReuse is how long a closed gate's verdict is
	// reused while TASKS stays narrow, so an install on an older bus does
	// not read every server's /varz on every pass. The bus stream poller's
	// period, as the width reading's (sessionCapReadingTTL).
	a2aTasksRaiseClosedReuse = busStreamsPollInterval
	// a2aTasksRaiseStartLimit bounds how long the principal may be in the
	// map with no Job of this agent's for the width: the callouts never all
	// serving the map, a Job create refused each pass, or a Job this agent
	// doesn't control under the name. Past it the raise is held as a failed
	// run is, for a2aTasksRaiseTTLSeconds, so the grant never stands with
	// nothing using it.
	a2aTasksRaiseStartLimit = 10 * time.Minute
	// a2aTasksRaiseHeldRecheck is how soon a pass comes back while the raise
	// is held (a failed run kept for its log, or a start that timed out), so
	// the retry doesn't wait for an unrelated requeue: the controller doesn't
	// watch Jobs.
	a2aTasksRaiseHeldRecheck = 5 * time.Minute
)

// a2aTasksRaiseServiceAccountName is the raise principal's ServiceAccount.
func a2aTasksRaiseServiceAccountName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + a2aTasksRaiseServiceAccountSuffix
}

// buildA2ATasksRaiseServiceAccount is the raise Job's identity. Like the
// compact's it holds no RBAC: the token exists so the auth callout has
// something to resolve, not so the Job can talk to the API server.
func buildA2ATasksRaiseServiceAccount(agent *agentv1alpha1.PlatformAgent) *corev1.ServiceAccount {
	return &corev1.ServiceAccount{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ServiceAccount"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aTasksRaiseServiceAccountName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, a2aTasksRaiseComponent),
		},
	}
}

// a2aTasksRaiseCommand runs the operator binary's tasks-raise (cmd/main.go,
// internal/tasksraise) as the tasks-raise principal over TLS, raising TASKS
// to want.
func a2aTasksRaiseCommand(agent *agentv1alpha1.PlatformAgent, want int) []string {
	return []string{busMigrationBinary, "tasks-raise",
		"--server", a2aNATSTLSScheme + a2aNATSAddress(agent),
		"--ca-file", a2aNATSCAFile(),
		"--user", a2aTasksRaiseUser,
		"--token-file", a2aBusTokenPath + "/" + a2aBusTokenFile,
		"--stream", a2aTasksStream,
		"--max-consumers", strconv.Itoa(want),
	}
}

// a2aTasksRaisePodSpec is the raise's pod: the compact's shape
// (a2aKVCompactPodSpec) with its own ServiceAccount and command, and the
// provision Job's resources, since it holds one stream config at a time.
func a2aTasksRaisePodSpec(agent *agentv1alpha1.PlatformAgent, want int) corev1.PodSpec {
	return corev1.PodSpec{
		ImagePullSecrets:             resolveImagePullSecrets(agent.Spec.Deployment),
		RestartPolicy:                corev1.RestartPolicyNever,
		ServiceAccountName:           a2aTasksRaiseServiceAccountName(agent),
		AutomountServiceAccountToken: ptr.To(false),
		SecurityContext: &corev1.PodSecurityContext{
			SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
			RunAsNonRoot:   ptr.To(true),
			RunAsUser:      ptr.To(a2aKVCompactRunAsUser),
		},
		Volumes: []corev1.Volume{a2aBusTokenVolumeSource(), a2aNATSCABundleVolume(agent)},
		Containers: []corev1.Container{{
			Name:            a2aTasksRaiseContainerName,
			Image:           a2aKVCompactImage(),
			Command:         a2aTasksRaiseCommand(agent, want),
			SecurityContext: hardenedSecurityContext(),
			Resources:       a2aProvisionResources(),
			VolumeMounts:    []corev1.VolumeMount{a2aBusTokenVolumeMount(), a2aNATSCABundleMount()},
		}},
	}
}

// a2aTasksRaiseJobName is the raise Job's name for a target width, fitted to
// a DNS-1123 label as the compact's is (a2aFitJobName).
func a2aTasksRaiseJobName(agent *agentv1alpha1.PlatformAgent, want int) string {
	return a2aFitJobName(agent.Name, a2aTasksRaiseJobNameInfix+strconv.Itoa(want))
}

// buildA2ATasksRaiseJob is the raise run for a target width: no retry, a
// bounded deadline, and a TTL. The caller sets the controller reference.
func buildA2ATasksRaiseJob(agent *agentv1alpha1.PlatformAgent, want int) *batchv1.Job {
	return &batchv1.Job{
		TypeMeta: metav1.TypeMeta{APIVersion: "batch/v1", Kind: "Job"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aTasksRaiseJobName(agent, want),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, a2aTasksRaiseComponent),
		},
		Spec: batchv1.JobSpec{
			BackoffLimit:            ptr.To(int32(a2aTasksRaiseBackoffLimit)),
			ActiveDeadlineSeconds:   ptr.To(int64(a2aTasksRaiseDeadlineSeconds)),
			TTLSecondsAfterFinished: ptr.To(int32(a2aTasksRaiseTTLSeconds)),
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: a2aLabels(agent, a2aTasksRaiseComponent)},
				Spec:       a2aTasksRaisePodSpec(agent, want),
			},
		},
	}
}

// a2aTasksRaiseVerdictReading is a closed gate's verdict, kept for reuse
// (tasksRaiseVerdicts).
type a2aTasksRaiseVerdictReading struct {
	why string
	at  time.Time
}

// a2aTasksRaisePending is when the raise for a width was first wanted with no
// Job of this agent's for it (tasksRaisePending).
type a2aTasksRaisePending struct {
	want  int
	since time.Time
}

// a2aTasksRaiseJobState is what tasksRaiseWanted found under the width's Job
// name.
type a2aTasksRaiseJobState int

const (
	a2aTasksRaiseNoJob a2aTasksRaiseJobState = iota
	a2aTasksRaiseOurJob
	a2aTasksRaiseOurFailedJob
	a2aTasksRaiseForeignJob
)

// tasksRaiseWanted reports the width the raise would set TASKS to, or 0 when
// the raise is not wanted, and why not. It is wanted when:
//   - no bus migration holds provisioning (a run owns TASKS until it ends);
//   - the install has a reason to read the width: the session route, whose
//     cap is fitted to it, or a provision Job refused only for the width
//     (busProvisionRefusedOnlyForWidth), which is how a narrow TASKS shows
//     on the platform route;
//   - TASKS reads narrower than this PlatformAgent renders
//     (a2aTasksMaxConsumers), and not unlimited;
//   - the raise gate is open (tasksRaiseGate).
//
// Any read that fails is a "not wanted": the principal stays out of the map.
func (r *PlatformAgentReconciler) tasksRaiseWanted(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (int, string) {
	key := client.ObjectKeyFromObject(agent)
	if busMigrationHoldsProvision(agent) || busMigrationFreezeActive(agent) {
		return 0, "a bus migration holds the bus"
	}
	if a2aSpecDefaultRoute(agent) != agentv1alpha1.DefaultRouteSession && !r.busProvisionRefusedOnlyForWidth(ctx, agent) {
		r.tasksRaiseVerdicts.Delete(key)
		return 0, "TASKS is not known to be narrow"
	}
	width, present, known := r.a2aTasksLiveWidth(ctx, agent, true)
	want := a2aTasksMaxConsumers(agent)
	switch {
	case !known:
		return 0, "TASKS's width could not be read"
	case !present:
		return 0, "the bus has no TASKS stream"
	case width < 0 || width >= want:
		r.tasksRaiseVerdicts.Delete(key)
		return 0, "TASKS is wide enough"
	}
	if v, ok := r.tasksRaiseVerdicts.Load(key); ok {
		if reading := v.(a2aTasksRaiseVerdictReading); time.Since(reading.at) < a2aTasksRaiseClosedReuse {
			return 0, reading.why
		}
	}
	open, why, err := r.tasksRaiseGate(ctx, agent)
	if err != nil {
		return 0, "the raise gate could not be read (" + err.Error() + ")"
	}
	if !open {
		r.tasksRaiseVerdicts.Store(key, a2aTasksRaiseVerdictReading{why: why, at: time.Now()})
		return 0, why
	}
	r.tasksRaiseVerdicts.Delete(key)
	return r.tasksRaiseNotHeld(ctx, agent, want)
}

// tasksRaiseNotHeld is tasksRaiseWanted's last step, on a narrow TASKS with
// the gate open: want, unless something holds the raise. Three things do,
// each leaving the principal out of the map and its ServiceAccount gone:
//   - a failed run for this width, kept for its pod log until its TTL;
//   - a Job under the width's name that this agent doesn't control, which no
//     run of this agent's can replace;
//   - a raise wanted for a2aTasksRaiseStartLimit with no Job of this
//     agent's for the width (the callouts never all serving the map, or the
//     create refused every pass), held for the Job TTL.
func (r *PlatformAgentReconciler) tasksRaiseNotHeld(ctx context.Context, agent *agentv1alpha1.PlatformAgent, want int) (int, string) {
	key := client.ObjectKeyFromObject(agent)
	if v, ok := r.tasksRaiseHeld.Load(key); ok {
		if until := v.(time.Time); time.Now().Before(until) {
			return 0, "the last raise did not start within " + a2aTasksRaiseStartLimit.String() + "; it is tried again at " + until.UTC().Format(time.RFC3339)
		}
		r.tasksRaiseHeld.Delete(key)
	}
	name := a2aTasksRaiseJobName(agent, want)
	state, err := r.a2aTasksRaiseJobAt(ctx, agent, name)
	if err != nil {
		return 0, "the TASKS raise Job could not be read (" + err.Error() + ")"
	}
	switch state {
	case a2aTasksRaiseOurFailedJob:
		r.tasksRaisePending.Delete(key)
		r.logTasksRaiseOnce(ctx, agent, "failed/"+name, "the TASKS raise Job failed; its pod log says why, and the raise is tried again once its TTL removes it", "job", name)
		return 0, "the last raise (Job " + name + ") failed; it is tried again once the Job's TTL removes it"
	case a2aTasksRaiseForeignJob:
		r.tasksRaisePending.Delete(key)
		r.logTasksRaiseOnce(ctx, agent, "foreign/"+name, "a Job under the TASKS raise's name exists and this agent does not control it; not raising TASKS while it is there", "job", name)
		return 0, "a Job this PlatformAgent does not control holds the raise's name " + name
	case a2aTasksRaiseOurJob:
		r.tasksRaisePending.Delete(key)
		return want, ""
	}
	now := time.Now()
	if v, ok := r.tasksRaisePending.Load(key); ok {
		if p := v.(a2aTasksRaisePending); p.want == want {
			if now.Sub(p.since) > a2aTasksRaiseStartLimit {
				r.tasksRaisePending.Delete(key)
				r.tasksRaiseHeld.Store(key, now.Add(a2aTasksRaiseTTLSeconds*time.Second))
				r.logTasksRaiseOnce(ctx, agent, "unstarted/"+name, "the TASKS raise Job did not start within the limit (the callouts not all serving its principal, or its create refused); dropping the principal and trying again in an hour", "job", name)
				return 0, "the last raise did not start within " + a2aTasksRaiseStartLimit.String()
			}
			return want, ""
		}
	}
	r.tasksRaisePending.Store(key, a2aTasksRaisePending{want: want, since: now})
	return want, ""
}

// a2aTasksRaiseJobAt reads the Job under name and says whose it is and, for
// this agent's, whether it failed. A Job being deleted is no Job.
func (r *PlatformAgentReconciler) a2aTasksRaiseJobAt(ctx context.Context, agent *agentv1alpha1.PlatformAgent, name string) (a2aTasksRaiseJobState, error) {
	job := &batchv1.Job{}
	if err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: name}, job); err != nil {
		return a2aTasksRaiseNoJob, client.IgnoreNotFound(err)
	}
	if !metav1.IsControlledBy(job, agent) {
		return a2aTasksRaiseForeignJob, nil
	}
	if job.DeletionTimestamp != nil {
		return a2aTasksRaiseNoJob, nil
	}
	if _, failed := a2aJobFinished(job); failed {
		return a2aTasksRaiseOurFailedJob, nil
	}
	return a2aTasksRaiseOurJob, nil
}

// reconcileA2ATasksRaise runs the raise for a pass that found it wanted (want
// above 0), or clears it away for one that did not, and returns how soon the
// reconcile has to come back. served is whether every Ready callout serves
// the identity map this pass rendered, which carries the principal when want
// is above 0.
//
// Best effort, as the compact is: a pass that cannot apply, list, create or
// delete logs it and tries again on the next pass rather than failing a
// reconcile.
func (r *PlatformAgentReconciler) reconcileA2ATasksRaise(ctx context.Context, agent *agentv1alpha1.PlatformAgent, want int, served bool) time.Duration {
	log := logf.FromContext(ctx)
	key := client.ObjectKeyFromObject(agent)
	var jobs batchv1.JobList
	if err := r.a2aReader().List(ctx, &jobs, client.InNamespace(agent.Namespace), client.MatchingLabels{
		a2aComponentLabel: a2aTasksRaiseComponent,
		labelInstance:     instanceLabel(agent.Namespace, agent.Name),
	}); err != nil {
		log.Error(err, "could not list the TASKS raise Jobs; trying again next pass")
		return a2aTasksRaiseRecheck
	}
	current := ""
	if want > 0 {
		current = a2aTasksRaiseJobName(agent, want)
	}
	var present *batchv1.Job
	// draining is another width's run still going or still being deleted. A
	// new width's Job waits for it: two raise pods at once could finish in
	// either order, and the narrower update landing last would undo the
	// wider one after its read-back passed.
	draining, keptFailed := false, false
	for i := range jobs.Items {
		job := &jobs.Items[i]
		if !metav1.IsControlledBy(job, agent) {
			continue
		}
		if job.Name == current && job.DeletionTimestamp == nil {
			present = job
			continue
		}
		finished, failed := a2aJobFinished(job)
		if failed && job.DeletionTimestamp == nil {
			// A failed run stays for its pod log until its TTL; it holds
			// no grant (tasksRaiseWanted leaves the principal out while
			// it is there).
			keptFailed = true
			continue
		}
		if !finished {
			draining = true
		}
		if job.DeletionTimestamp != nil {
			continue
		}
		// Another width's Job, or any Job once the raise is not wanted.
		// Foreground, so the Job object stays until its pod is gone and
		// the wait above sees it.
		if err := r.Delete(ctx, job, client.PropagationPolicy(metav1.DeletePropagationForeground)); client.IgnoreNotFound(err) != nil {
			log.Error(err, "could not delete a TASKS raise Job; trying again next pass", "job", job.Name)
		}
	}
	if want == 0 {
		if err := r.deleteA2AObjectIfOwned(ctx, agent, buildA2ATasksRaiseServiceAccount(agent), r.Client, nil); err != nil {
			log.Error(err, "could not delete the TASKS raise ServiceAccount; trying again next pass")
		}
		if _, held := r.tasksRaiseHeld.Load(key); held || keptFailed {
			return a2aTasksRaiseHeldRecheck
		}
		return 0
	}
	if present != nil {
		if finished, _ := a2aJobFinished(present); finished {
			// Complete (tasksRaiseWanted holds a failed one): TASKS is
			// wider now, but the width reading is reused for a poll; drop
			// it so the next pass reads the new width, the session cap
			// follows at once, and the raise stops being wanted.
			r.sessionCapReadings.Delete(key)
			r.rerunA2AProvisionRefusedForWidth(ctx, agent)
		}
		return a2aTasksRaiseRecheck
	}
	sa := buildA2ATasksRaiseServiceAccount(agent)
	if err := ctrl.SetControllerReference(agent, sa, r.Scheme); err != nil {
		log.Error(err, "could not own the TASKS raise ServiceAccount")
		return a2aTasksRaiseRecheck
	}
	if err := r.applyManaged(ctx, agent, sa); err != nil {
		log.Error(err, "could not apply the TASKS raise ServiceAccount; trying again next pass")
		return a2aTasksRaiseRecheck
	}
	if !served || draining {
		// The principal is in the map this pass rendered, but not every
		// callout serves it yet, so a Job now would fail to authenticate;
		// or another width's run hasn't ended.
		return a2aTasksRaiseRecheck
	}
	job := buildA2ATasksRaiseJob(agent, want)
	if err := ctrl.SetControllerReference(agent, job, r.Scheme); err != nil {
		log.Error(err, "could not own the TASKS raise Job", "job", job.Name)
		return a2aTasksRaiseRecheck
	}
	withCommonLabels(job, agent)
	switch err := r.Create(ctx, job); {
	case err == nil:
		log.Info("TASKS is narrower than this PlatformAgent renders and every bus server runs nats-server 2.12 or later; raising it in place", "job", job.Name, "maxConsumers", want)
	case !apierrors.IsAlreadyExists(err):
		log.Error(err, "could not create the TASKS raise Job; trying again next pass", "job", job.Name)
	}
	return a2aTasksRaiseRecheck
}

// rerunA2AProvisionRefusedForWidth deletes the current provision Job when it
// failed only for TASKS's width (busProvisionRefusedOnlyForWidth), once the
// raise has completed: that Job would otherwise stay failed until its TTL,
// and BusProvisioned with it. The reconcile creates the Job again on the
// next pass, and that run finds TASKS wide.
func (r *PlatformAgentReconciler) rerunA2AProvisionRefusedForWidth(ctx context.Context, agent *agentv1alpha1.PlatformAgent) {
	if !r.busProvisionRefusedOnlyForWidth(ctx, agent) {
		return
	}
	job := &batchv1.Job{}
	if err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: buildA2AProvisionJob(agent).Name}, job); err != nil {
		return
	}
	if !metav1.IsControlledBy(job, agent) || job.DeletionTimestamp != nil {
		return
	}
	if err := r.Delete(ctx, job, client.PropagationPolicy(metav1.DeletePropagationBackground)); client.IgnoreNotFound(err) != nil {
		logf.FromContext(ctx).Error(err, "could not delete the provision Job refused for TASKS's width after the raise; its TTL re-runs it", "job", job.Name)
		return
	}
	logf.FromContext(ctx).Info("TASKS was raised in place; re-running the provision Job that refused its width", "job", job.Name)
}

// logTasksRaiseOnce logs msg once per agent and state.
func (r *PlatformAgentReconciler) logTasksRaiseOnce(ctx context.Context, agent *agentv1alpha1.PlatformAgent, state, msg string, kv ...any) {
	key := client.ObjectKeyFromObject(agent)
	if last, ok := r.tasksRaiseLogged.Swap(key, state); ok && last == state {
		return
	}
	logf.FromContext(ctx).Info(msg, kv...)
}
