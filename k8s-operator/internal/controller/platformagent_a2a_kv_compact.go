package controller

import (
	"context"
	"strings"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The session-state compact: an hourly Job, created by the reconcile, that
// purges the delete markers session-state accumulates. Why the bucket needs
// it, and why as provision, is a2aSessionStateCompactGrants'.
const (
	// a2aKVCompactComponent is the a2aComponentLabel value the compact Jobs
	// carry, and the selector the reconcile lists them by. Not "provision":
	// the provision Job's sweep (deleteA2AProvisionJobs) and readers list by
	// that value, and a compact Job they found would read as a provision run.
	a2aKVCompactComponent = "kv-compact"
	// a2aKVCompactJobNameInfix sits between the agent's name and the hour.
	a2aKVCompactJobNameInfix = "-a2a-kv-compact-"
	// a2aKVCompactHourLayout is the hour a Job is for, in UTC, which is what
	// makes its name one per hour: the reconcile creates the current hour's
	// name if it is absent, and AlreadyExists is the run already made.
	a2aKVCompactHourLayout = "2006010215"
	// a2aKVCompactBackoffLimit: no retry. The next hour's run is the retry,
	// and a Job that cannot succeed (an older bus or identity map without
	// the purge grant) fails once an hour rather than in a loop.
	a2aKVCompactBackoffLimit = 0
	// a2aKVCompactDeadlineSeconds bounds a run. A refused grant does not fail
	// the CLI, it stalls it (a refused consumer create or flow-control reply
	// is a missing reply), so the deadline is what ends that run.
	a2aKVCompactDeadlineSeconds = 300
	// a2aKVCompactTTLSeconds removes a finished Job, its pod and the pod's
	// mounted bus token. At least an hour, so a Job finished inside its hour
	// is still there when the reconcile next asks for that hour's name and is
	// not run twice.
	a2aKVCompactTTLSeconds = 3600
	// a2aKVCompactActiveRecheck is how soon the reconcile looks again while
	// an earlier hour's run is still going.
	a2aKVCompactActiveRecheck = time.Minute
	// a2aKVCompactHourSlack puts the requeue just past the hour, so the pass
	// it schedules renders the next hour's name and not this one's.
	a2aKVCompactHourSlack = 5 * time.Second
)

// a2aKVCompactScript runs the compact as the provision principal: the
// library's default threshold, which keeps a marker younger than thirty
// minutes, so a key deleted a moment ago still reads as deleted to a watcher
// that has not caught up.
func a2aKVCompactScript(agent *agentv1alpha1.PlatformAgent) string {
	return `set -eu
BUS_TOKEN="$(cat ` + a2aBusTokenPath + `/` + a2aBusTokenFile + `)"
exec ` + a2aProvisionNATSCommand(agent) + ` kv compact ` + a2aSessionStateBucket + ` -f
`
}

// a2aKVCompactJobName is the hour's Job name, the agent's name cut to fit
// a DNS-1123 label (the Job controller copies the name into a pod label).
func a2aKVCompactJobName(agent *agentv1alpha1.PlatformAgent, now time.Time) string {
	suffix := a2aKVCompactJobNameInfix + now.UTC().Format(a2aKVCompactHourLayout)
	prefix := agent.Name
	if limit := validation.DNS1123LabelMaxLength - len(suffix); len(prefix) > limit {
		prefix = strings.TrimRight(prefix[:limit], "-")
	}
	return prefix + suffix
}

// buildA2ASessionStateCompactJob is the hour's compact run: the provision
// Job's pod (a2aProvisionPodSpec) running `nats kv compact session-state -f`,
// no retry, a bounded deadline, and a TTL that takes it away an hour after it
// finishes. The caller sets the controller reference.
func buildA2ASessionStateCompactJob(agent *agentv1alpha1.PlatformAgent, now time.Time) *batchv1.Job {
	labels := a2aLabels(agent, a2aKVCompactComponent)
	return &batchv1.Job{
		TypeMeta: metav1.TypeMeta{APIVersion: "batch/v1", Kind: "Job"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aKVCompactJobName(agent, now),
			Namespace: agent.Namespace,
			Labels:    labels,
		},
		Spec: batchv1.JobSpec{
			BackoffLimit:            ptr.To(int32(a2aKVCompactBackoffLimit)),
			ActiveDeadlineSeconds:   ptr.To(int64(a2aKVCompactDeadlineSeconds)),
			TTLSecondsAfterFinished: ptr.To(int32(a2aKVCompactTTLSeconds)),
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: a2aLabels(agent, a2aKVCompactComponent)},
				Spec:       a2aProvisionPodSpec(agent, a2aKVCompactScript(agent)),
			},
		},
	}
}

// a2aJobFinished reports whether job has a true Complete or Failed
// condition, and which.
func a2aJobFinished(job *batchv1.Job) (finished, failed bool) {
	for _, cond := range job.Status.Conditions {
		if cond.Status != corev1.ConditionTrue {
			continue
		}
		switch cond.Type {
		case batchv1.JobComplete:
			return true, false
		case batchv1.JobFailed:
			return true, true
		}
	}
	return false, false
}

// reconcileA2ASessionStateCompact creates the current hour's compact Job and
// returns how soon the reconcile has to come back for the next one. The
// caller runs it only on a provisioned bus (the current provision Job
// complete) with no bus migration holding provisioning.
//
// Best effort, and it never returns an error: the compact is housekeeping,
// and a pass that cannot list or create a Job logs it and tries again on the
// next pass rather than failing a reconcile or moving a condition. A failed
// run is logged once and does not stop the next hour's; one still running
// from an earlier hour holds the next back, so two never run at once.
func (r *PlatformAgentReconciler) reconcileA2ASessionStateCompact(ctx context.Context, agent *agentv1alpha1.PlatformAgent, now time.Time) time.Duration {
	log := logf.FromContext(ctx)
	nextHour := now.UTC().Truncate(time.Hour).Add(time.Hour).Sub(now) + a2aKVCompactHourSlack

	var jobs batchv1.JobList
	if err := r.a2aReader().List(ctx, &jobs, client.InNamespace(agent.Namespace), client.MatchingLabels{
		a2aComponentLabel: a2aKVCompactComponent,
		labelInstance:     instanceLabel(agent.Namespace, agent.Name),
	}); err != nil {
		log.Error(err, "could not list the session-state compact Jobs; trying again next pass")
		return a2aKVCompactActiveRecheck
	}
	want := buildA2ASessionStateCompactJob(agent, now)
	agentKey := client.ObjectKeyFromObject(agent)
	present, active := false, ""
	listed := make(map[types.UID]bool, len(jobs.Items))
	for i := range jobs.Items {
		job := &jobs.Items[i]
		if job.Name == want.Name {
			present = true
		}
		if !metav1.IsControlledBy(job, agent) || job.DeletionTimestamp != nil {
			continue
		}
		listed[job.UID] = true
		switch finished, failed := a2aJobFinished(job); {
		case failed:
			if _, seen := r.a2aKVCompactFailureLogged.LoadOrStore(job.UID, agentKey); !seen {
				log.Info("the session-state compact Job failed; its pod log says why, and the next hour's run goes ahead as normal", "job", job.Name)
			}
		case !finished && job.Name != want.Name:
			active = job.Name
		}
	}
	// Forget the failures of this agent's Jobs the TTL has removed, so the
	// record is as long as the list and not the install's history.
	r.a2aKVCompactFailureLogged.Range(func(uid, owner any) bool {
		if owner == agentKey && !listed[uid.(types.UID)] {
			r.a2aKVCompactFailureLogged.Delete(uid)
		}
		return true
	})
	if present {
		return nextHour
	}
	if active != "" {
		log.Info("an earlier session-state compact Job is still running; this hour's waits for it", "job", active, "next", want.Name)
		return a2aKVCompactActiveRecheck
	}
	if err := ctrl.SetControllerReference(agent, want, r.Scheme); err != nil {
		log.Error(err, "could not own the session-state compact Job", "job", want.Name)
		return nextHour
	}
	withCommonLabels(want, agent)
	if err := r.Create(ctx, want); err != nil && !apierrors.IsAlreadyExists(err) {
		log.Error(err, "could not create the session-state compact Job; trying again next pass", "job", want.Name)
		return a2aKVCompactActiveRecheck
	}
	return nextHour
}
