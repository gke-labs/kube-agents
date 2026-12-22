package dispatch

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"strings"
	"sync"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes"
	"k8s.io/utils/ptr"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// jobTTL is how long a finished Job stays for its logs before the TTL
// controller removes it, if the dispatcher hasn't deleted it first.
const jobTTL = 300

// jobNameLabel is the label the Job controller puts on its pods.
const jobNameLabel = "batch.kubernetes.io/job-name"

// Annotations on a dispatcher Job, for whoever reads it: the task it runs.
const (
	jobProfileAnnotation = "kubeagents.x-k8s.io/dispatch-profile"
	jobTierAnnotation    = "kubeagents.x-k8s.io/dispatch-tier"
	jobTaskAnnotation    = "kubeagents.x-k8s.io/dispatch-task"
	jobKindAnnotation    = "kubeagents.x-k8s.io/dispatch-kind"
)

// KubeJobs is the binary's JobRunner: one Job per unattended task in the
// profile namespace, from the profile's Job template. The template is the
// profile's own DispatchJobTemplate, at the rendering the config's
// JobTemplateRef names, read when the Job is launched. It is used exactly as the operator rendered it, since the
// Job admission policy admits only that; the Job gets a name, the config's
// jobLabels, and the shape the policy requires (backoffLimit 0, one pod, a
// deadline, a TTL). The pod the task is offered to is the Job's own, by
// name, so the confirm's credentials bind to that pod, never to the Job.
type KubeJobs struct {
	kube   kubernetes.Interface
	config func() lib.DispatchConfig
	// getTemplate reads a DispatchJobTemplate's JSON; getJobTemplate by
	// default, a stand-in in tests.
	getTemplate func(ctx context.Context, namespace, name string) ([]byte, error)
	// launched is each Job this process made or found and checked at Launch,
	// by name: the ServiceAccount its template runs as, which Pod holds the
	// Job's pod to, and the Job's UID. Pod refuses a Job Launch didn't check.
	mu       sync.Mutex
	launched map[string]launchedJob
	// replaced counts, by name, the finished Jobs Launch deleted in a row to
	// make way for a new one (replaceFinished); Delete clears it, and a
	// restart starts it again.
	replaced map[string]int
	// abandoned is, by name, the UID of a Job whose pod was told to drop its
	// task and whose delete then failed (DeleteHeld): Launch deletes that
	// Job again rather than adopt it, whatever its pod's phase.
	abandoned map[string]types.UID
}

// launchedJob is what Launch checked of a Job: the ServiceAccount its
// template runs as, and its UID.
type launchedJob struct {
	sa  string
	uid types.UID
}

// NewKubeJobs returns a JobRunner reading the current config from config.
func NewKubeJobs(kube kubernetes.Interface, config func() lib.DispatchConfig) *KubeJobs {
	k := &KubeJobs{kube: kube, config: config, launched: map[string]launchedJob{}, replaced: map[string]int{},
		abandoned: map[string]types.UID{}}
	k.getTemplate = k.getJobTemplate
	return k
}

// The DispatchJobTemplate's API group path and resource. The CRD's Go type
// lives in the operator's module, so it is read as JSON.
const (
	dispatchJobTemplateGroupPath = "/apis/kubeagents.x-k8s.io/v1alpha1"
	dispatchJobTemplateResource  = "dispatchjobtemplates"
)

// ErrJobTemplateNotCurrent marks a Launch whose profile's DispatchJobTemplate
// is missing or holds a rendering other than the one the config names: an
// operator pass may be under way. The task stays queued.
var ErrJobTemplateNotCurrent = errors.New("the profile's DispatchJobTemplate is not the rendering the dispatch config names")

func (k *KubeJobs) getJobTemplate(ctx context.Context, namespace, name string) ([]byte, error) {
	return k.kube.Discovery().RESTClient().Get().AbsPath(dispatchJobTemplateGroupPath).
		Namespace(namespace).Resource(dispatchJobTemplateResource).Name(name).DoRaw(ctx)
}

// unattendedModeTier is the tier whose template is prof's own param
// (lib.DispatchJobTemplateName): its unattended-mode tier, a Tier resource's
// when the config names one, else the built-in.
func unattendedModeTier(prof *lib.DispatchProfile) string {
	if prof.UnattendedTier != "" {
		return prof.UnattendedTier
	}
	return DefaultUnattendedTier
}

// jobTemplateName is the param that holds prof's template at tier, derived
// from (profile, tier), never read from the config, so a config can't point
// a task at another profile's or another tier's template: the profile's own
// param for its unattended-mode tier (and for any tier, under a reference
// that isn't per tier, which covers that one tier alone), else the tier's
// (#5646).
func jobTemplateName(prof *lib.DispatchProfile, tier string) string {
	if !prof.JobTemplatesPerTier() || tier == unattendedModeTier(prof) {
		return lib.DispatchJobTemplateName(prof.Name)
	}
	return lib.DispatchJobTierTemplateName(prof.Name, tier)
}

// jobTemplate is prof's pod template at tier: from the DispatchJobTemplate
// its reference names, only while that object carries the reference's hash.
func (k *KubeJobs) jobTemplate(ctx context.Context, namespace string, prof *lib.DispatchProfile, tier string) (json.RawMessage, error) {
	ref := prof.JobTemplateRef
	if ref == nil {
		return nil, fmt.Errorf("profile %s has no Job template", prof.Name)
	}
	name := jobTemplateName(prof, tier)
	raw, err := k.getTemplate(ctx, namespace, name)
	if apierrors.IsNotFound(err) {
		return nil, fmt.Errorf("%w: profile %s's %s is not there", ErrJobTemplateNotCurrent, prof.Name, name)
	}
	if err != nil {
		return nil, fmt.Errorf("read profile %s's Job template %s: %w", prof.Name, name, err)
	}
	var obj struct {
		Metadata struct {
			Annotations map[string]string `json:"annotations"`
		} `json:"metadata"`
		Spec struct {
			Template json.RawMessage `json:"template"`
		} `json:"spec"`
	}
	if err := json.Unmarshal(raw, &obj); err != nil {
		return nil, fmt.Errorf("profile %s's Job template %s: %w", prof.Name, name, err)
	}
	if got := obj.Metadata.Annotations[lib.DispatchJobTemplateHashAnnotation]; got != ref.Hash {
		return nil, fmt.Errorf("%w: profile %s's %s holds rendering %q, the config names %q", ErrJobTemplateNotCurrent, prof.Name, name, got, ref.Hash)
	}
	// Checked here, per profile, rather than in the config's Validate: a
	// bad param holds its own profile's tasks, not every profile's config.
	if !lib.PodTemplateWithContainers(obj.Spec.Template) {
		return nil, fmt.Errorf("%w: profile %s's %s holds no pod template with containers", ErrJobTemplateNotCurrent, prof.Name, name)
	}
	return obj.Spec.Template, nil
}

// JobName is the task's Job name: a hash of its whole key, kind included, so
// it is the same after a restart, fits a label value, carries nothing a
// caller chose, and no two held tasks share one (#5646). The key is hashed as
// a JSON array, so no two keys encode alike whatever their fields hold.
func JobName(profile, tier, kind, taskID string) string {
	raw, _ := json.Marshal([]string{profile, tier, kind, taskID})
	sum := sha256.Sum256(raw)
	return "dispatch-" + hex.EncodeToString(sum[:10])
}

// validJobKey says every part of a task's key is a subject token, the only
// keys a Job is made, found or deleted for. The lib client refuses to publish
// a submission whose profile, tier or task id isn't one (Client.PublishSeq), and
// only the gateway may publish submissions, but ParseSubmitSubject, which the
// dispatcher keys a task by, checks only the kind, so the key is checked here
// again before it names a Job.
func validJobKey(profile, tier, kind, taskID string) error {
	for _, part := range []string{profile, tier, kind, taskID} {
		if !lib.ValidSubjectToken(part) {
			return fmt.Errorf("the task key %q/%q/%q/%q has a part that is not a subject token, so it names no Job", profile, tier, kind, taskID)
		}
	}
	return nil
}

// ErrJobNotOurs marks a Job under a task's name that isn't the one this
// dispatcher would have made for it: no dispatcher marker, annotations naming
// another task, or a pod template running as another ServiceAccount. It is
// never offered the task; the task stays queued.
var ErrJobNotOurs = errors.New("the Job under the task's name is not the dispatcher's Job for that task")

// ourJob says whether job is the dispatcher's Job for the task, with a pod
// template running as sa.
func ourJob(job *batchv1.Job, profile, tier, kind, taskID, sa string) error {
	a := job.Annotations
	switch {
	case job.Labels[lib.DispatchJobLabel] != "true":
		return fmt.Errorf("%w: %s has no %s label", ErrJobNotOurs, job.Name, lib.DispatchJobLabel)
	case a[jobProfileAnnotation] != profile || a[jobTierAnnotation] != tier || a[jobKindAnnotation] != kind || a[jobTaskAnnotation] != taskID:
		return fmt.Errorf("%w: %s is annotated for %q/%q/%q/%q", ErrJobNotOurs, job.Name,
			a[jobProfileAnnotation], a[jobTierAnnotation], a[jobKindAnnotation], a[jobTaskAnnotation])
	case sa == "":
		return fmt.Errorf("%w: %s wasn't launched or checked by this dispatcher", ErrJobNotOurs, job.Name)
	case job.Spec.Template.Spec.ServiceAccountName != sa:
		return fmt.Errorf("%w: %s runs as %q, its template as %q", ErrJobNotOurs, job.Name, job.Spec.Template.Spec.ServiceAccountName, sa)
	}
	return nil
}

func (k *KubeJobs) remember(name, sa string, uid types.UID) {
	k.mu.Lock()
	defer k.mu.Unlock()
	k.launched[name] = launchedJob{sa: sa, uid: uid}
}

func (k *KubeJobs) launchedAs(name string) (string, bool) {
	k.mu.Lock()
	defer k.mu.Unlock()
	j, ok := k.launched[name]
	return j.sa, ok
}

func (k *KubeJobs) forget(name string) {
	k.mu.Lock()
	defer k.mu.Unlock()
	delete(k.launched, name)
}

// ErrJobTerminating marks a Launch that found the task's Job still being
// deleted: not adopted, and no failure. The task stays queued until the Job
// is gone.
var ErrJobTerminating = errors.New("the task's Job is still being deleted")

// ErrJobRefusedByPolicy marks a Launch the dispatcher Job admission policy
// refused: the Job, built from the operator's template, didn't match the
// policy's copy of it.
var ErrJobRefusedByPolicy = errors.New("the dispatcher Job admission policy refused the Job")

// jobPolicyName is the dispatcher Job admission policy's name, as its
// refusals name it.
const jobPolicyName = "kube-agents-a2a-dispatcher-job"

func (k *KubeJobs) Launch(ctx context.Context, profile, tier, kind, taskID string) (time.Time, error) {
	if err := validJobKey(profile, tier, kind, taskID); err != nil {
		return time.Time{}, err
	}
	cfg := k.config()
	var prof *lib.DispatchProfile
	for i := range cfg.Profiles {
		if cfg.Profiles[i].Name == profile {
			prof = &cfg.Profiles[i]
		}
	}
	if prof == nil || !prof.HasJobTemplate(tier) {
		return time.Time{}, fmt.Errorf("profile %s has no Job template for tier %s in the dispatch config", profile, tier)
	}
	tmpl, err := k.jobTemplate(ctx, cfg.ProfileNamespace, prof, tier)
	if err != nil {
		return time.Time{}, err
	}
	job, err := buildJob(cfg, prof, tmpl, tier, kind, taskID)
	if err != nil {
		return time.Time{}, err
	}
	made, err := k.kube.BatchV1().Jobs(cfg.ProfileNamespace).Create(ctx, job, metav1.CreateOptions{})
	switch {
	case err == nil:
		k.clearAbandoned(job.Name, "")
		k.remember(job.Name, job.Spec.Template.Spec.ServiceAccountName, made.UID)
		return made.CreationTimestamp.Time, nil
	case apierrors.IsAlreadyExists(err):
		found, err := k.kube.BatchV1().Jobs(cfg.ProfileNamespace).Get(ctx, job.Name, metav1.GetOptions{})
		if err != nil {
			return time.Time{}, fmt.Errorf("read the task's existing Job: %w", err)
		}
		// A Job being deleted (its pod ended and the dispatcher deleted it, as
		// runJob does for a pod told to drop a held permit task) is never
		// adopted: Pod would read it as failed and the task would fail
		// no-worker. Until it is gone the submission stays queued, and a
		// later pass creates the task a new one.
		if found.DeletionTimestamp != nil {
			return time.Time{}, fmt.Errorf("%w: %s", ErrJobTerminating, job.Name)
		}
		if deleted, err := k.deleteAbandoned(ctx, found); deleted {
			return time.Time{}, err
		}
		// Found by name only: adopted only if it is the Job this task's
		// would be, so no permit is minted for a pod someone else shaped.
		if err := ourJob(found, profile, tier, kind, taskID, job.Spec.Template.Spec.ServiceAccountName); err != nil {
			return time.Time{}, err
		}
		if replaced, err := k.replaceFinished(ctx, found); err != nil || replaced {
			return time.Time{}, err
		}
		k.remember(job.Name, job.Spec.Template.Spec.ServiceAccountName, found.UID)
		return found.CreationTimestamp.Time, nil
	case apierrors.IsForbidden(err) && strings.Contains(err.Error(), jobPolicyName):
		return time.Time{}, fmt.Errorf("%w: %v", ErrJobRefusedByPolicy, err)
	}
	return time.Time{}, err
}

// abandonedUID is the UID DeleteHeld kept for the Job named name, if any.
func (k *KubeJobs) abandonedUID(name string) types.UID {
	k.mu.Lock()
	defer k.mu.Unlock()
	return k.abandoned[name]
}

// clearAbandoned forgets the abandoned Job named name: any, or only the one
// with uid.
func (k *KubeJobs) clearAbandoned(name string, uid types.UID) {
	k.mu.Lock()
	defer k.mu.Unlock()
	if uid == "" || k.abandoned[name] == uid {
		delete(k.abandoned, name)
	}
}

// deleteAbandoned deletes found, the task's Job, when it is the one
// DeleteHeld failed to delete, whatever its pod's phase, and reports that as
// ErrJobTerminating: the submission stays queued, and a later Launch creates
// a new Job. That Job's pod was told to drop the task and is exiting;
// adopted while it exits, its pod would be read as failed once it succeeds,
// and the task would fail no-worker for the dispatcher's own withdrawal.
// The delete is preconditioned on that UID; once that Job is gone (or a
// found Job is another one), the record is cleared.
func (k *KubeJobs) deleteAbandoned(ctx context.Context, found *batchv1.Job) (bool, error) {
	uid := k.abandonedUID(found.Name)
	if uid == "" {
		return false, nil
	}
	if found.UID != uid {
		k.clearAbandoned(found.Name, uid)
		return false, nil
	}
	k.forget(found.Name)
	err := k.kube.BatchV1().Jobs(found.Namespace).Delete(ctx, found.Name, metav1.DeleteOptions{
		PropagationPolicy: ptr.To(metav1.DeletePropagationBackground),
		Preconditions:     &metav1.Preconditions{UID: ptr.To(uid)},
	})
	if err != nil && !apierrors.IsNotFound(err) && !apierrors.IsConflict(err) {
		return true, fmt.Errorf("%w: %s was abandoned by a held mint, and its delete failed again: %v", ErrJobTerminating, found.Name, err)
	}
	k.clearAbandoned(found.Name, uid)
	return true, fmt.Errorf("%w: %s was abandoned by a held mint, and was deleted", ErrJobTerminating, found.Name)
}

// maxFinishedJobReplacements is how many finished Jobs in a row Launch
// replaces for one task (replaceFinished) before it adopts the next as it
// did before: a pod that keeps ending cleanly with no task then fails the
// task no-worker rather than churning Jobs until the submission's queue
// timeout. The count is cleared by any Delete of the task's Job (each held
// mint deletes it) and by a restart, so it bounds a run of replacements
// with neither between, not the replacements over the task's life.
const maxFinishedJobReplacements = 3

// replaceFinished deletes found, the task's Job, when it finished cleanly
// (the Job complete, or its pod succeeded), and reports a replacement as
// ErrJobTerminating: the submission stays queued, and a later Launch creates
// a new Job. Launch runs only for a task with no lease record (handle reads
// it first, and a recorded task is adopted, never launched), so a Job found
// here never ran a confirmed task: a worker that ends with no error and no
// task dropped an offer it was never confirmed on, as a Job's pod does when
// the dispatcher withdraws one (a permit held at its mint, a stop) and, for
// that one, couldn't then delete the Job (runJob). Read as failed (Pod),
// that Job would fail the task no-worker for the dispatcher's own
// withdrawal. A Job that failed is no such case (its pod crashed, or was
// evicted): it is left to Pod, and the task fails no-worker, counted by the
// breaker, as before. Past maxFinishedJobReplacements in a row for one task
// (no Delete or restart between) a finished Job is adopted too.
func (k *KubeJobs) replaceFinished(ctx context.Context, found *batchv1.Job) (bool, error) {
	finished, err := k.finishedCleanly(ctx, found)
	if err != nil || !finished {
		return false, err
	}
	k.mu.Lock()
	if k.replaced[found.Name] >= maxFinishedJobReplacements {
		k.mu.Unlock()
		return false, nil
	}
	k.replaced[found.Name]++
	k.mu.Unlock()
	k.forget(found.Name)
	// Preconditioned on the UID read, so a Job made since under the name
	// is never the one deleted.
	err = k.kube.BatchV1().Jobs(found.Namespace).Delete(ctx, found.Name, metav1.DeleteOptions{
		PropagationPolicy: ptr.To(metav1.DeletePropagationBackground),
		Preconditions:     &metav1.Preconditions{UID: ptr.To(found.UID)},
	})
	if err != nil && !apierrors.IsNotFound(err) {
		return true, fmt.Errorf("%w: %s finished with no task confirmed, and its delete failed: %v", ErrJobTerminating, found.Name, err)
	}
	return true, fmt.Errorf("%w: %s finished with no task confirmed, and was deleted", ErrJobTerminating, found.Name)
}

// finishedCleanly is whether job completed, or its own pod succeeded (the
// Job controller may not have marked the Job yet).
func (k *KubeJobs) finishedCleanly(ctx context.Context, job *batchv1.Job) (bool, error) {
	for _, c := range job.Status.Conditions {
		if (c.Type == batchv1.JobComplete || c.Type == batchv1.JobSuccessCriteriaMet) && c.Status == corev1.ConditionTrue {
			return true, nil
		}
	}
	pods, err := k.kube.CoreV1().Pods(job.Namespace).List(ctx, metav1.ListOptions{LabelSelector: jobNameLabel + "=" + job.Name})
	if err != nil {
		return false, fmt.Errorf("list the task's existing Job's pods: %w", err)
	}
	for i := range pods.Items {
		if p := &pods.Items[i]; metav1.IsControlledBy(p, job) && p.Status.Phase == corev1.PodSucceeded {
			return true, nil
		}
	}
	return false, nil
}

// buildJob is the task's Job from cfg and prof's template. The template is
// not touched. It must be the (profile, tier)'s own, by the worker labels the
// operator renders on it: a template for another tier runs as that tier's
// ServiceAccount, which the admission policy would admit (#5646).
func buildJob(cfg lib.DispatchConfig, prof *lib.DispatchProfile, template json.RawMessage, tier, kind, taskID string) (*batchv1.Job, error) {
	profile := prof.Name
	var tmpl corev1.PodTemplateSpec
	if err := json.Unmarshal(template, &tmpl); err != nil {
		return nil, fmt.Errorf("profile %s's Job template: %w", profile, err)
	}
	if got := tmpl.Labels[lib.ProfileTierLabel]; got != tier || tmpl.Labels[lib.ProfileNameLabel] != profile {
		return nil, fmt.Errorf("%w: profile %s's Job template for tier %s is labelled profile %q, tier %q",
			ErrJobTemplateNotCurrent, profile, tier, tmpl.Labels[lib.ProfileNameLabel], got)
	}
	labels := maps.Clone(cfg.JobLabels)
	if labels == nil {
		labels = map[string]string{}
	}
	labels[lib.DispatchJobLabel] = "true"
	// A backstop past the dispatcher's own deadline, which it enforces from
	// the task's start: the pod's start and the stop grace on top.
	deadline := int64(max(prof.ActiveDeadlineSeconds, 1)) + int64(jobStart(cfg).Seconds()) + int64(stopGrace(cfg).Seconds())
	return &batchv1.Job{
		ObjectMeta: metav1.ObjectMeta{
			Name:      JobName(profile, tier, kind, taskID),
			Namespace: cfg.ProfileNamespace,
			Labels:    labels,
			Annotations: map[string]string{
				jobProfileAnnotation: profile,
				jobTierAnnotation:    tier,
				jobKindAnnotation:    kind,
				jobTaskAnnotation:    taskID,
			},
		},
		Spec: batchv1.JobSpec{
			BackoffLimit:            ptr.To(int32(0)),
			ActiveDeadlineSeconds:   ptr.To(deadline),
			TTLSecondsAfterFinished: ptr.To(int32(jobTTL)),
			Template:                tmpl,
		},
	}, nil
}

func (k *KubeJobs) Pod(ctx context.Context, profile, tier, kind, taskID string) (string, bool, error) {
	if err := validJobKey(profile, tier, kind, taskID); err != nil {
		return "", false, err
	}
	ns, name := k.config().ProfileNamespace, JobName(profile, tier, kind, taskID)
	job, err := k.kube.BatchV1().Jobs(ns).Get(ctx, name, metav1.GetOptions{})
	switch {
	case apierrors.IsNotFound(err):
		return "", true, nil
	case err != nil:
		return "", false, err
	case job.DeletionTimestamp != nil:
		return "", true, nil
	}
	// Read again by name: the Job may have been replaced since Launch
	// checked it. A Job Launch never checked has no expected ServiceAccount
	// (""), which ourJob refuses.
	sa, _ := k.launchedAs(name)
	if err := ourJob(job, profile, tier, kind, taskID, sa); err != nil {
		return "", false, err
	}
	for _, c := range job.Status.Conditions {
		// Failed, or already finished: a Job's one pod ran without this
		// dispatcher's confirm (an abandoned offer it exited on), so it will
		// never take the task.
		switch c.Type {
		case batchv1.JobFailed, batchv1.JobFailureTarget, batchv1.JobComplete, batchv1.JobSuccessCriteriaMet:
			if c.Status == corev1.ConditionTrue {
				return "", true, nil
			}
		}
	}
	pods, err := k.kube.CoreV1().Pods(ns).List(ctx, metav1.ListOptions{LabelSelector: jobNameLabel + "=" + name})
	if err != nil {
		return "", false, err
	}
	for i := range pods.Items {
		p := &pods.Items[i]
		if !metav1.IsControlledBy(p, job) {
			continue
		}
		if p.Status.Phase == corev1.PodFailed || p.Status.Phase == corev1.PodSucceeded {
			return "", true, nil
		}
		if p.Spec.ServiceAccountName != sa {
			return "", false, fmt.Errorf("%w: pod %s runs as %q, its template as %q", ErrJobNotOurs, p.Name, p.Spec.ServiceAccountName, sa)
		}
		if p.DeletionTimestamp == nil && podReady(p) && lib.ValidSubjectToken(p.Name) {
			return p.Name, false, nil
		}
	}
	return "", false, nil
}

func (k *KubeJobs) Delete(ctx context.Context, profile, tier, kind, taskID string) error {
	if err := validJobKey(profile, tier, kind, taskID); err != nil {
		return err
	}
	name := JobName(profile, tier, kind, taskID)
	jobs := k.kube.BatchV1().Jobs(k.config().ProfileNamespace)
	k.forget(name)
	k.mu.Lock()
	delete(k.replaced, name)
	k.mu.Unlock()
	err := jobs.Delete(ctx, name,
		metav1.DeleteOptions{PropagationPolicy: ptr.To(metav1.DeletePropagationBackground)})
	if err != nil && !apierrors.IsNotFound(err) {
		return err
	}
	k.clearAbandoned(name, "")
	return nil
}

// DeleteHeld deletes the Job of a task held at its mint after its pod
// accepted (the dispatcher's deleteHeldJob), as Delete does. That pod was
// told to drop the task and is exiting, so its Job must never be adopted
// again: when the delete fails, the Job's UID is kept, and the next Launch
// for the task deletes that Job again whatever its pod's phase
// (deleteAbandoned) and requeues the task.
func (k *KubeJobs) DeleteHeld(ctx context.Context, profile, tier, kind, taskID string) error {
	if err := validJobKey(profile, tier, kind, taskID); err != nil {
		return err
	}
	name := JobName(profile, tier, kind, taskID)
	k.mu.Lock()
	uid := k.launched[name].uid
	k.mu.Unlock()
	err := k.Delete(ctx, profile, tier, kind, taskID)
	if err != nil && uid != "" {
		k.mu.Lock()
		k.abandoned[name] = uid
		k.mu.Unlock()
	}
	return err
}
