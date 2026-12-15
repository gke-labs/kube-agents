/*
Copyright 2026 Google LLC.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"regexp"
	"strconv"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The cap bucket's age raise (#8958). The provision Job creates the `cap`
// bucket with the operator's bound on its age (a2aCapBucketAge) and edits no
// existing stream, so a bucket created before the bound existed has no age,
// and one created under a shorter bound keeps it. When the bus poll reads the
// bucket's max_age under the bound, the operator raises it with a one-shot
// Job, on the bus migration's identity lifecycle:
//
//   - the poll opens a run in the run record, a ConfigMap the operator writes
//     (capRaiseRecordName), at most once an hour and three times a day;
//   - while the run is open and inside its window, the identity map carries
//     the run's own principal (capRaiseIdentity): $JS.API.STREAM.INFO.KV_cap
//     and $JS.API.STREAM.UPDATE.KV_cap plus its own inbox, with notAfter at
//     the end of the window;
//   - the reconcile creates the run's ServiceAccount and Job, and once the Job
//     completes, fails or the window ends, closes the run and deletes both;
//     the next map render drops the entry.
//
// The Job (bus-migrate's cap-raise, internal/busmigrate capraise.go) changes
// only max_age, never lowers it, and reads it back. The next poll reads the
// new age off the bus.
const (
	// capRaiseComponent labels the run record, the run's ServiceAccount, Job
	// and pods, and admits the pods to the bus port
	// (buildA2ANATSNetworkPolicy).
	capRaiseComponent = "cap-raise"
	// capRaiseUserPrefix starts the run's bus principal, and so its inbox
	// prefix (_INBOX.cap-raise-<run>).
	capRaiseUserPrefix = "cap-raise-"
	// capRaiseWindow is a run's life from its start: the identity's notAfter
	// and the point a run still open is closed.
	capRaiseWindow = 15 * time.Minute
	// capRaiseJobDeadline is the Job's activeDeadlineSeconds: inside the
	// window, so the Job stops while its credential still works.
	capRaiseJobDeadline = 10 * time.Minute
	// capRaiseJobTTLSeconds takes a finished Job away on its own, for a run
	// the operator doesn't close (an older operator after a rollback).
	capRaiseJobTTLSeconds = 3600
	// capRaiseMinGap and capRaiseMaxPerDay bound how often a run opens.
	capRaiseMinGap    = time.Hour
	capRaiseMaxPerDay = 3
	// capRaiseRecheck is how soon the reconcile comes back while a run is
	// open: nothing watches the Job.
	capRaiseRecheck = 15 * time.Second
	// capRaiseRecordKey is the run record's one data key.
	capRaiseRecordKey = "record"
	// capRaiseRunIDLayout names a run by its start, to the second.
	capRaiseRunIDLayout = "20060102-150405"
	// capRaiseContainerName is the Job's container.
	capRaiseContainerName = "cap-raise"
)

// The run's outcome, once closed.
const (
	capRaiseOutcomeComplete = "complete"
	capRaiseOutcomeFailed   = "failed"
	capRaiseOutcomeExpired  = "expired"
	capRaiseOutcomeForeign  = "foreign"
	// capRaiseOutcomeHeld closes a run whose Job wasn't created before the
	// provision Job stopped being complete or a bus migration began.
	capRaiseOutcomeHeld = "held"
)

// capRaiseRunIDPattern is a run ID the operator writes.
var capRaiseRunIDPattern = regexp.MustCompile(`^[0-9]{8}-[0-9]{6}$`)

// capRaiseAttempt is one run.
type capRaiseAttempt struct {
	RunID string    `json:"runID"`
	At    time.Time `json:"at"`
	// TargetSeconds is the operator's bound when the run opened, which the
	// Job raises the age to.
	TargetSeconds int64 `json:"targetSeconds"`
	// Outcome is empty while the run is open.
	Outcome string `json:"outcome,omitempty"`
}

// capRaiseRecord is the run record: the agent it belongs to, and the runs
// of the last day, the latest last.
type capRaiseRecord struct {
	AgentUID types.UID         `json:"agentUID"`
	Attempts []capRaiseAttempt `json:"attempts"`
}

// capRaiseRecordName is the run record's ConfigMap.
func capRaiseRecordName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-cap-raise"
}

// open is the run still open, or nil.
func (rec capRaiseRecord) open() *capRaiseAttempt {
	if n := len(rec.Attempts); n > 0 && rec.Attempts[n-1].Outcome == "" {
		return &rec.Attempts[n-1]
	}
	return nil
}

// allows reports whether a run may open at now.
func (rec capRaiseRecord) allows(now time.Time) bool {
	inDay := 0
	for _, a := range rec.Attempts {
		if now.Sub(a.At) < capRaiseMinGap {
			return false
		}
		if now.Sub(a.At) < 24*time.Hour {
			inDay++
		}
	}
	return inDay < capRaiseMaxPerDay
}

// deadline is the end of a run's window.
func (a capRaiseAttempt) deadline() time.Time {
	return a.At.Add(capRaiseWindow)
}

// live reports whether a run's identity is served at now: open, a run ID the
// operator writes, started no later than now, and inside its window.
func (a *capRaiseAttempt) live(now time.Time) bool {
	return a != nil && a.Outcome == "" && capRaiseRunIDPattern.MatchString(a.RunID) &&
		!a.At.After(now) && now.Before(a.deadline())
}

// capRaisePrincipal is a run's bus principal.
func capRaisePrincipal(runID string) string {
	return capRaiseUserPrefix + runID
}

// capRaiseWorkloadName is a run's ServiceAccount and Job, fitted to a
// DNS-1123 label (the Job controller copies the name into a pod label): a
// name too long keeps the agent name's start and ends in a digest of the
// whole name.
func capRaiseWorkloadName(agent *agentv1alpha1.PlatformAgent, runID string) string {
	name := agent.Name + "-" + capRaiseUserPrefix + runID
	if len(name) <= maxLabelValueLength {
		return name
	}
	sum := sha256.Sum256([]byte(name))
	suffix := "-" + capRaiseComponent + "-" + hex.EncodeToString(sum[:])[:busMigrationNameHashLength]
	prefix := agent.Name[:min(len(agent.Name), max(maxLabelValueLength-len(suffix), 0))]
	return trimLabelEnd(prefix) + suffix
}

// trimLabelEnd drops the dashes and dots a cut name can end in.
func trimLabelEnd(s string) string {
	for len(s) > 0 && (s[len(s)-1] == '-' || s[len(s)-1] == '.') {
		s = s[:len(s)-1]
	}
	return s
}

// capRaiseIdentity is a run's bus principal: the bucket's info and update,
// its own inbox, and nothing else, until the end of the run's window.
func capRaiseIdentity(agent *agentv1alpha1.PlatformAgent, a capRaiseAttempt) a2aIdentity {
	user := capRaisePrincipal(a.RunID)
	return a2aIdentity{
		user:    user,
		account: a2aAccountControl,
		comment: "the cap bucket's one-shot age raise (#8958): reads and updates KV_cap's config, " +
			"for the length of its run.",
		auth:           a2aAuthCallout,
		serviceAccount: a2aServiceAccountName(agent.Namespace, capRaiseWorkloadName(agent, a.RunID)),
		publish: []string{
			"$JS.API.STREAM.INFO.KV_" + a2aCapBucket,
			"$JS.API.STREAM.UPDATE.KV_" + a2aCapBucket,
		},
		subscribe: []string{"_INBOX." + user + ".>"},
		notAfter:  ptr.To(a.deadline().UTC()),
	}
}

// readCapRaiseRecord reads the run record. ok is false, with an empty
// record, when there is none, or the ConfigMap under its name is not this
// agent's record: not controlled by the agent, not labelled as the record,
// unreadable, or for another agent's UID. cm is what was read, if anything.
func (r *PlatformAgentReconciler) readCapRaiseRecord(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (rec capRaiseRecord, cm *corev1.ConfigMap, ok bool, err error) {
	cm = &corev1.ConfigMap{}
	if err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: capRaiseRecordName(agent)}, cm); err != nil {
		if apierrors.IsNotFound(err) {
			return capRaiseRecord{}, nil, false, nil
		}
		return capRaiseRecord{}, nil, false, err
	}
	if !metav1.IsControlledBy(cm, agent) || cm.Labels[a2aComponentLabel] != capRaiseComponent ||
		cm.Labels[labelInstance] != instanceLabel(agent.Namespace, agent.Name) {
		return capRaiseRecord{}, cm, false, nil
	}
	if err := json.Unmarshal([]byte(cm.Data[capRaiseRecordKey]), &rec); err != nil || rec.AgentUID == "" || rec.AgentUID != agent.UID {
		return capRaiseRecord{}, cm, false, nil
	}
	return rec, cm, true, nil
}

// writeCapRaiseRecord stores rec, creating the ConfigMap when cm is nil and
// otherwise updating the one read, so a write that raced another fails.
func (r *PlatformAgentReconciler) writeCapRaiseRecord(ctx context.Context, agent *agentv1alpha1.PlatformAgent, cm *corev1.ConfigMap, rec capRaiseRecord) error {
	raw, err := json.Marshal(rec)
	if err != nil {
		return err
	}
	if cm == nil {
		cm = &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{
			Name:      capRaiseRecordName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, capRaiseComponent),
		}}
		if err := ctrl.SetControllerReference(agent, cm, r.Scheme); err != nil {
			return err
		}
		withCommonLabels(cm, agent)
		cm.Data = map[string]string{capRaiseRecordKey: string(raw)}
		return r.Create(ctx, cm)
	}
	cm = cm.DeepCopy()
	cm.Data = map[string]string{capRaiseRecordKey: string(raw)}
	return r.Update(ctx, cm)
}

// capRaiseIdentities is the identity map's entry for the open run, if it is
// live; none on any doubt. Only the run record, read from the API server,
// opens one: nothing on the PlatformAgent does.
func (r *PlatformAgentReconciler) capRaiseIdentities(ctx context.Context, agent *agentv1alpha1.PlatformAgent, now time.Time) []a2aIdentity {
	// A bus migration that holds the provision Job holds the raise too: its
	// run is closed (reconcileA2ACapRaise), and serves no principal meanwhile.
	if busMigrationHoldsProvision(agent) {
		return nil
	}
	rec, _, ok, err := r.readCapRaiseRecord(ctx, agent)
	if err != nil {
		logf.FromContext(ctx).Error(err, "could not read the cap bucket's raise record; the identity map carries no raise principal this pass")
		return nil
	}
	if a := rec.open(); ok && a.live(now) {
		return []a2aIdentity{capRaiseIdentity(agent, *a)}
	}
	return nil
}

// openCapRaise opens a run raising the bucket's age to target, unless one is
// open, the rate limit holds it, or the name is taken by something that isn't
// this agent's record. The bus poll calls it when the bucket's max_age is
// under the bound.
func (r *PlatformAgentReconciler) openCapRaise(ctx context.Context, agent *agentv1alpha1.PlatformAgent, target time.Duration, now time.Time) error {
	rec, cm, ok, err := r.readCapRaiseRecord(ctx, agent)
	if err != nil {
		return err
	}
	if cm != nil && !ok {
		logf.FromContext(ctx).Info("a ConfigMap under the cap bucket's raise record name is not this agent's record; no raise opens",
			"configmap", capRaiseRecordName(agent))
		return nil
	}
	if rec.open() != nil || !rec.allows(now) {
		return nil
	}
	kept := rec.Attempts[:0:0]
	for _, a := range rec.Attempts {
		if now.Sub(a.At) < 24*time.Hour {
			kept = append(kept, a)
		}
	}
	rec = capRaiseRecord{AgentUID: agent.UID, Attempts: append(kept, capRaiseAttempt{
		RunID:         now.UTC().Format(capRaiseRunIDLayout),
		At:            now.UTC().Truncate(time.Second),
		TargetSeconds: int64(target / time.Second),
	})}
	return r.writeCapRaiseRecord(ctx, agent, cm, rec)
}

// capRaiseImageEnvVar overrides the Job's image, read from the manager's own
// env as OPERATOR_IMAGE is. A dev and test override: the chart leaves it
// unset.
const capRaiseImageEnvVar = "A2A_CAP_RAISE_IMAGE"

// capRaiseImage is the image the Job runs: A2A_CAP_RAISE_IMAGE if set, else
// the operator's own, as for the session-state compact (a2aKVCompactImage),
// so its binary is this operator's version.
func capRaiseImage() string {
	if img := os.Getenv(capRaiseImageEnvVar); img != "" {
		return img
	}
	return a2aKVCompactImage()
}

// buildCapRaiseJob is a run's Job: the operator binary's cap-raise as the
// run's principal, over TLS verified against the bus CA, with no retry
// beyond its own, stopped inside the run's window.
func buildCapRaiseJob(agent *agentv1alpha1.PlatformAgent, a capRaiseAttempt) *batchv1.Job {
	name := capRaiseWorkloadName(agent, a.RunID)
	command := []string{busMigrationBinary, "cap-raise",
		"--server", a2aNATSTLSScheme + a2aNATSAddress(agent),
		"--ca-file", a2aNATSCAFile(),
		"--user", capRaisePrincipal(a.RunID),
		"--token-file", a2aBusTokenPath + "/" + a2aBusTokenFile,
		"--max-age-seconds", strconv.FormatInt(a.TargetSeconds, 10),
	}
	return &batchv1.Job{
		TypeMeta: metav1.TypeMeta{APIVersion: "batch/v1", Kind: "Job"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, capRaiseComponent),
		},
		Spec: batchv1.JobSpec{
			BackoffLimit:            ptr.To(int32(0)),
			ActiveDeadlineSeconds:   ptr.To(int64(capRaiseJobDeadline / time.Second)),
			TTLSecondsAfterFinished: ptr.To(int32(capRaiseJobTTLSeconds)),
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: a2aLabels(agent, capRaiseComponent)},
				Spec: corev1.PodSpec{
					ImagePullSecrets:             resolveImagePullSecrets(agent.Spec.Deployment),
					ServiceAccountName:           name,
					AutomountServiceAccountToken: ptr.To(false),
					RestartPolicy:                corev1.RestartPolicyNever,
					SecurityContext: &corev1.PodSecurityContext{
						SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
						RunAsNonRoot:   ptr.To(true),
						RunAsUser:      ptr.To(int64(65532)),
					},
					Volumes: []corev1.Volume{a2aBusTokenVolumeSource(), a2aNATSCABundleVolume(agent)},
					Containers: []corev1.Container{{
						Name:                     capRaiseContainerName,
						Image:                    capRaiseImage(),
						Command:                  command,
						SecurityContext:          hardenedSecurityContext(),
						Resources:                a2aProvisionResources(),
						VolumeMounts:             []corev1.VolumeMount{a2aBusTokenVolumeMount(), a2aNATSCABundleMount()},
						TerminationMessagePolicy: corev1.TerminationMessageReadFile,
					}},
				},
			},
		},
	}
}

// reconcileA2ACapRaise drives the open run, and returns how soon the
// reconcile has to come back (0 when no run is open). Best effort: an error
// is logged and the next pass tries again.
//
// It runs on every pass, so a run is always closed and its workloads
// removed. mayStart is whether this pass may create the run's Job: the
// provision Job is complete and no bus migration holds it. A run whose Job
// doesn't exist yet when mayStart is false closes as held; one whose Job
// exists is driven to its end.
//
// Every cap-raise ServiceAccount and Job this agent controls that is not the
// open run's is deleted, so one left by a run an older operator didn't close
// goes on the next pass.
func (r *PlatformAgentReconciler) reconcileA2ACapRaise(ctx context.Context, agent *agentv1alpha1.PlatformAgent, now time.Time, mayStart bool) time.Duration {
	log := logf.FromContext(ctx)
	rec, cm, ok, err := r.readCapRaiseRecord(ctx, agent)
	if err != nil {
		log.Error(err, "could not read the cap bucket's raise record; trying again next pass")
		return capRaiseRecheck
	}
	var open *capRaiseAttempt
	if ok {
		open = rec.open()
	}
	keep := ""
	if open != nil {
		keep = capRaiseWorkloadName(agent, open.RunID)
	}
	if err := r.pruneCapRaiseWorkloads(ctx, agent, keep); err != nil {
		log.Error(err, "could not remove a finished cap bucket raise's ServiceAccount or Job; trying again next pass")
	}
	if open == nil {
		return 0
	}
	closeRun := func(outcome string) time.Duration {
		open.Outcome = outcome
		if err := r.writeCapRaiseRecord(ctx, agent, cm, rec); err != nil {
			log.Error(err, "could not close the cap bucket's raise run; trying again next pass", "run", open.RunID)
			return capRaiseRecheck
		}
		if err := r.pruneCapRaiseWorkloads(ctx, agent, ""); err != nil {
			log.Error(err, "could not remove the cap bucket raise's ServiceAccount or Job; trying again next pass", "run", open.RunID)
			return capRaiseRecheck
		}
		log.Info("closed the cap bucket's age raise", "run", open.RunID, "outcome", outcome, "targetSeconds", open.TargetSeconds)
		return 0
	}
	if !open.live(now) {
		return closeRun(capRaiseOutcomeExpired)
	}
	name := keep
	if !mayStart {
		switch err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: name}, &batchv1.Job{}); {
		case apierrors.IsNotFound(err):
			return closeRun(capRaiseOutcomeHeld)
		case err != nil:
			log.Error(err, "could not read the cap bucket raise's Job; trying again next pass")
			return capRaiseRecheck
		}
	}
	sa := &corev1.ServiceAccount{}
	switch err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: name}, sa); {
	case err == nil && !metav1.IsControlledBy(sa, agent):
		log.Info("a ServiceAccount under the cap bucket raise's name is not this agent's; closing the run", "serviceaccount", name)
		return closeRun(capRaiseOutcomeForeign)
	case err != nil && !apierrors.IsNotFound(err):
		log.Error(err, "could not read the cap bucket raise's ServiceAccount; trying again next pass")
		return capRaiseRecheck
	}
	if err := ReconcileServiceAccount(ctx, r.Client, r.Scheme, agent, name, agent.Namespace, nil, a2aLabels(agent, capRaiseComponent), fieldOwner); err != nil {
		log.Error(err, "could not create the cap bucket raise's ServiceAccount; trying again next pass")
		return capRaiseRecheck
	}
	job := &batchv1.Job{}
	switch err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: name}, job); {
	case apierrors.IsNotFound(err):
		// A Job created this late would outlive its credential: the run
		// closes instead, and the next one starts with a whole window.
		if open.deadline().Sub(now) < capRaiseJobDeadline {
			return closeRun(capRaiseOutcomeExpired)
		}
		want := buildCapRaiseJob(agent, *open)
		if err := ctrl.SetControllerReference(agent, want, r.Scheme); err != nil {
			log.Error(err, "could not own the cap bucket raise's Job")
			return capRaiseRecheck
		}
		withCommonLabels(want, agent)
		if err := r.Create(ctx, want); err != nil && !apierrors.IsAlreadyExists(err) {
			log.Error(err, "could not create the cap bucket raise's Job; trying again next pass")
		}
		return capRaiseRecheck
	case err != nil:
		log.Error(err, "could not read the cap bucket raise's Job; trying again next pass")
		return capRaiseRecheck
	case !metav1.IsControlledBy(job, agent):
		log.Info("a Job under the cap bucket raise's name is not this agent's; closing the run", "job", name)
		return closeRun(capRaiseOutcomeForeign)
	}
	switch finished, failed := a2aJobFinished(job); {
	case failed:
		return closeRun(capRaiseOutcomeFailed)
	case finished:
		return closeRun(capRaiseOutcomeComplete)
	}
	return capRaiseRecheck
}

// pruneCapRaiseWorkloads deletes every cap-raise Job and ServiceAccount this
// agent controls except those named keep ("" deletes them all). A Job goes
// with its pods.
func (r *PlatformAgentReconciler) pruneCapRaiseWorkloads(ctx context.Context, agent *agentv1alpha1.PlatformAgent, keep string) error {
	selector := client.MatchingLabels{
		a2aComponentLabel: capRaiseComponent,
		labelInstance:     instanceLabel(agent.Namespace, agent.Name),
	}
	var jobs batchv1.JobList
	if err := r.a2aReader().List(ctx, &jobs, client.InNamespace(agent.Namespace), selector); err != nil {
		return err
	}
	for i := range jobs.Items {
		job := &jobs.Items[i]
		if job.Name == keep || !metav1.IsControlledBy(job, agent) || job.DeletionTimestamp != nil {
			continue
		}
		if err := r.Delete(ctx, job, client.PropagationPolicy(metav1.DeletePropagationBackground)); client.IgnoreNotFound(err) != nil {
			return err
		}
	}
	var sas corev1.ServiceAccountList
	if err := r.a2aReader().List(ctx, &sas, client.InNamespace(agent.Namespace), selector); err != nil {
		return err
	}
	for i := range sas.Items {
		sa := &sas.Items[i]
		if sa.Name == keep || !metav1.IsControlledBy(sa, agent) || sa.DeletionTimestamp != nil {
			continue
		}
		if err := r.Delete(ctx, sa); client.IgnoreNotFound(err) != nil {
			return err
		}
	}
	return nil
}
