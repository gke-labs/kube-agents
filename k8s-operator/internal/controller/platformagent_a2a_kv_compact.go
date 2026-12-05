package controller

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"os"
	"strings"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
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
// purges the delete markers session-state accumulates, as its own bus
// principal. Why the bucket needs it, and what the principal may do, is
// kvCompactIdentity's.
const (
	// a2aKVCompactComponent is the a2aComponentLabel value the compact Jobs,
	// their pods and their ServiceAccount carry, and the selector the
	// reconcile lists the Jobs by. Not "provision": the provision Job's sweep
	// (deleteA2AProvisionJobs) and readers list by that value, and a compact
	// Job they found would read as a provision run.
	a2aKVCompactComponent = "kv-compact"
	// a2aKVCompactContainerName is the Job pod's one container.
	a2aKVCompactContainerName = "kv-compact"
	// a2aKVCompactServiceAccountSuffix names the principal's ServiceAccount.
	a2aKVCompactServiceAccountSuffix = "-a2a-kv-compact"
	// a2aKVCompactJobNameInfix sits between the agent's name and the hour.
	a2aKVCompactJobNameInfix = "-a2a-kv-compact-"
	// a2aKVCompactHourLayout is the hour a Job is for, in UTC, which is what
	// makes its name one per hour: the reconcile creates the current hour's
	// name if it is absent, and AlreadyExists is the run already made.
	a2aKVCompactHourLayout = "2006010215"
	// a2aKVCompactNameHashLength is the digest of the agent's full name that
	// replaces the cut end of a name too long to fit, so two agents whose
	// names share the kept prefix don't share a Job name.
	a2aKVCompactNameHashLength = 8
	// a2aKVCompactBackoffLimit: no retry. The next hour's run is the retry,
	// and a Job that cannot succeed (a bus whose identity map does not yet
	// carry the principal) fails once an hour rather than in a loop.
	a2aKVCompactBackoffLimit = 0
	// a2aKVCompactDeadlineSeconds bounds a run. Two things make a run long:
	// a refused request, which the compact sees as a reply that never comes
	// and waits on (a missing consumer-create grant hangs the watch
	// outright), and a bucket with markers in the millions, where the
	// compact purges one marker per request after listing them all. The deadline ends the
	// first; the second keeps every purge it made before the deadline, so
	// the next hour's run starts from fewer.
	a2aKVCompactDeadlineSeconds = 300
	// a2aKVCompactTTLSeconds removes a finished Job, its pod and the pod's
	// mounted bus token. At least an hour, so a Job finished inside its hour
	// is still there when the reconcile next asks for that hour's name and is
	// not run twice.
	a2aKVCompactTTLSeconds = 3600
	// a2aKVCompactActiveRecheck is how soon the reconcile looks again while
	// an earlier hour's run is still going, or after a pass that could not
	// list or create.
	a2aKVCompactActiveRecheck = time.Minute
	// a2aKVCompactHourSlack puts the requeue just past the hour, so the pass
	// it schedules renders the next hour's name and not this one's.
	a2aKVCompactHourSlack = 5 * time.Second
	// The compact's memory, apart from the provision Job's. The compact holds
	// every listed marker's key, sequence and time before it purges any,
	// about 100 bytes of heap each: a full 256 MiB bucket is about 2.1
	// million markers, measured at about 200 MiB live and 340 MiB of heap at
	// its peak while the list grows. That is under the provision Job's 256Mi
	// limit only in its live set, so the compact has its own limit, with
	// room left for the client's buffers. The request stays modest: most runs
	// find a few hundred markers.
	a2aKVCompactMemoryRequest = "128Mi"
	a2aKVCompactMemoryLimit   = "768Mi"
	// a2aKVCompactGoMemLimit is the compact container's GOMEMLIMIT. The
	// compact (internal/kvcompact) holds every listed marker in memory
	// before its first purge, so with the default GOGC the heap would grow
	// to about twice the live set before a collection and be killed under
	// the limit well short of a full bucket; a soft limit below the
	// container's makes the runtime collect first.
	a2aKVCompactGoMemLimit = "640MiB"
	// a2aKVCompactOperatorRepository is the operator image's repository
	// name, for the image used when OPERATOR_IMAGE is unset.
	a2aKVCompactOperatorRepository = "k8s-operator"
	// a2aKVCompactRunAsUser is the uid the compact runs as: the distroless
	// static image's nonroot user, which the operator image is built on.
	a2aKVCompactRunAsUser int64 = 65532
)

// a2aKVCompactClock is the reconcile's clock for the compact's hour, a
// variable so a test can stand the reconcile at a known instant.
var a2aKVCompactClock = time.Now

// a2aKVCompactServiceAccountName is the compact principal's ServiceAccount.
func a2aKVCompactServiceAccountName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + a2aKVCompactServiceAccountSuffix
}

// buildA2AKVCompactServiceAccount is the compact Job's identity. Like the
// provisioner's it holds no RBAC: the token exists so the auth callout has
// something to resolve, not so the Job can talk to the API server.
func buildA2AKVCompactServiceAccount(agent *agentv1alpha1.PlatformAgent) *corev1.ServiceAccount {
	return &corev1.ServiceAccount{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ServiceAccount"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aKVCompactServiceAccountName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, a2aKVCompactComponent),
		},
	}
}

// a2aKVCompactResources is the provision Job's resources with the compact's
// own memory.
func a2aKVCompactResources() corev1.ResourceRequirements {
	resources := a2aProvisionResources()
	resources.Requests[corev1.ResourceMemory] = resource.MustParse(a2aKVCompactMemoryRequest)
	resources.Limits[corev1.ResourceMemory] = resource.MustParse(a2aKVCompactMemoryLimit)
	return resources
}

// a2aKVCompactCommand runs the operator binary's kv-compact (cmd/main.go,
// internal/kvcompact) as the kv-compact principal over TLS, at the default
// threshold, which keeps a marker younger than thirty minutes, so a key
// deleted a moment ago still reads as deleted to a watcher that has not
// caught up. Each marker is purged up to its own sequence, so a key the
// gateway writes again while the compact runs keeps its new value.
func a2aKVCompactCommand(agent *agentv1alpha1.PlatformAgent) []string {
	return []string{busMigrationBinary, "kv-compact",
		"--server", a2aNATSTLSScheme + a2aNATSAddress(agent),
		"--ca-file", a2aNATSCAFile(),
		"--user", a2aKVCompactUser,
		"--token-file", a2aBusTokenPath + "/" + a2aBusTokenFile,
		"--bucket", a2aSessionStateBucket,
	}
}

// a2aKVCompactImage is the image the compact runs: the operator's own
// (OPERATOR_IMAGE), else the published operator image at this build's
// release tag, derived as the bus components' images are (a2aReleaseImage).
// Either way its binary is this operator's version.
func a2aKVCompactImage() string {
	if img := os.Getenv(operatorImageEnvVar); img != "" {
		return img
	}
	return deriveImageFromOperator(defaultPlatformAgentImage(), a2aKVCompactOperatorRepository)
}

// a2aKVCompactPodSpec is the compact's pod: its own ServiceAccount holding no
// RBAC, with the API token not mounted; the projected bus token and the bus
// CA as its only volumes; non-root on a read-only root.
func a2aKVCompactPodSpec(agent *agentv1alpha1.PlatformAgent) corev1.PodSpec {
	return corev1.PodSpec{
		ImagePullSecrets:             resolveImagePullSecrets(agent.Spec.Deployment),
		RestartPolicy:                corev1.RestartPolicyNever,
		ServiceAccountName:           a2aKVCompactServiceAccountName(agent),
		AutomountServiceAccountToken: ptr.To(false),
		SecurityContext: &corev1.PodSecurityContext{
			SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
			RunAsNonRoot:   ptr.To(true),
			RunAsUser:      ptr.To(a2aKVCompactRunAsUser),
		},
		Volumes: []corev1.Volume{a2aBusTokenVolumeSource(), a2aNATSCABundleVolume(agent)},
		Containers: []corev1.Container{{
			Name:            a2aKVCompactContainerName,
			Image:           a2aKVCompactImage(),
			Command:         a2aKVCompactCommand(agent),
			SecurityContext: hardenedSecurityContext(),
			Resources:       a2aKVCompactResources(),
			Env:             []corev1.EnvVar{{Name: "GOMEMLIMIT", Value: a2aKVCompactGoMemLimit}},
			VolumeMounts:    []corev1.VolumeMount{a2aBusTokenVolumeMount(), a2aNATSCABundleMount()},
		}},
	}
}

// a2aKVCompactJobName is the hour's Job name, fitted to a DNS-1123 label (the
// Job controller copies the name into a pod label). A name too long to fit
// keeps what fits and ends in a digest of the whole name, so it stays one
// name per agent per hour.
func a2aKVCompactJobName(agent *agentv1alpha1.PlatformAgent, now time.Time) string {
	return a2aFitJobName(agent.Name, a2aKVCompactJobNameInfix+now.UTC().Format(a2aKVCompactHourLayout))
}

// a2aFitJobName is name+suffix fitted to a DNS-1123 label: a name too long to
// fit keeps what fits and ends in a digest of the whole name, so two agents
// whose names share the kept prefix don't share a Job name.
func a2aFitJobName(name, suffix string) string {
	prefix := name
	if limit := validation.DNS1123LabelMaxLength - len(suffix); len(prefix) > limit {
		sum := sha256.Sum256([]byte(name))
		digest := hex.EncodeToString(sum[:])[:a2aKVCompactNameHashLength]
		prefix = strings.TrimRight(prefix[:limit-len(digest)-1], "-") + "-" + digest
	}
	return prefix + suffix
}

// buildA2ASessionStateCompactJob is the hour's compact run: the operator
// binary's kv-compact (a2aKVCompactPodSpec) as the kv-compact principal, with
// no retry, a bounded deadline, and a TTL that takes it away an hour after it
// finishes. The caller sets the
// controller reference.
func buildA2ASessionStateCompactJob(agent *agentv1alpha1.PlatformAgent, now time.Time) *batchv1.Job {
	return &batchv1.Job{
		TypeMeta: metav1.TypeMeta{APIVersion: "batch/v1", Kind: "Job"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aKVCompactJobName(agent, now),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, a2aKVCompactComponent),
		},
		Spec: batchv1.JobSpec{
			BackoffLimit:            ptr.To(int32(a2aKVCompactBackoffLimit)),
			ActiveDeadlineSeconds:   ptr.To(int64(a2aKVCompactDeadlineSeconds)),
			TTLSecondsAfterFinished: ptr.To(int32(a2aKVCompactTTLSeconds)),
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: a2aLabels(agent, a2aKVCompactComponent)},
				Spec:       a2aKVCompactPodSpec(agent),
			},
		},
	}
}

// a2aKVCompactWanted reports whether this pass may start the compact: the
// current provision Job completed (provisioned), so the bucket exists, and no
// bus migration holds provisioning, since a migration takes the streams
// apart underneath.
func a2aKVCompactWanted(agent *agentv1alpha1.PlatformAgent, provisioned bool) bool {
	return provisioned && !busMigrationHoldsProvision(agent)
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
// Only Jobs this agent controls count. A Job under this hour's name that it
// does not control is logged and left; no Job is made for that hour.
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
		if !metav1.IsControlledBy(job, agent) {
			continue
		}
		if job.Name == want.Name {
			present = true
		}
		if job.DeletionTimestamp != nil {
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
	err := r.Create(ctx, want)
	switch {
	case err == nil:
	case apierrors.IsAlreadyExists(err):
		// Not in the list above, so not this agent's: a Job under this
		// hour's name that something else made, or this agent's own that a
		// stale list missed. Either way nothing is created; a foreign one is
		// said once (the record keeps only the agent's latest), and the next
		// hour's name is tried at the hour.
		existing := &batchv1.Job{}
		if gerr := r.a2aReader().Get(ctx, client.ObjectKeyFromObject(want), existing); gerr == nil && !metav1.IsControlledBy(existing, agent) {
			if last, seen := r.a2aKVCompactForeignLogged.Swap(agentKey, existing.UID); seen && last == existing.UID {
				return nextHour
			}
			log.Info("a Job under this hour's session-state compact name exists and this agent does not control it; skipping this hour's run", "job", want.Name)
		}
	default:
		log.Error(err, "could not create the session-state compact Job; trying again next pass", "job", want.Name)
		return a2aKVCompactActiveRecheck
	}
	return nextHour
}
