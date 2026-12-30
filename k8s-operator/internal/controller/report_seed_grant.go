/*
Copyright 2026.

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

// The audit-report store's seed grant.
//
// The store listener (agents/platform/scripts/audit_report_store.py, in the
// gateway pod's agent-api-auth container) accepts a seed write for a stream
// only while a grant for it is present. This file mints that grant.
//
// A person asks for one by setting the PlatformAgent annotation
// kubeagents.x-k8s.io/report-seed-request to "<stream>@<nonce>". The only
// stream that can be granted is upgrade-retrospective. For a new nonce the
// operator:
//
//  1. reads the shell sandbox's data claim, its StorageClass and its running
//     pod, and refuses when the claim cannot be cloned (not Bound, no class,
//     an in-tree provisioner, or a class that retains volumes, which would
//     leave the copy behind) or the pod is not running. It never scales or
//     touches the sandbox;
//  2. creates a CSI clone of the claim (<agent>-report-seed-clone), a
//     deny-all NetworkPolicy, and a one-shot pod scheduled like any other
//     pod (no node pin: a pin to the sandbox's node bypasses the scheduler,
//     and the kubelet refuses the pod outright on a full node), running the
//     image of the sandbox StatefulSet's template pinned to the digest the
//     sandbox pod runs. The pod mounts only the clone's
//     upgrade-retrospective directory, read-only, and runs
//     upgrade_retrospective.py --export-digests from the image, which writes
//     one line of digests to its termination message;
//  3. reads the pod's output only if it is the pod this process created for
//     the request (the UID its create returned) with the spec it built,
//     checks that line against reportSeedDigestPattern and, when it matches,
//     writes the grant Secret <agent>-report-seed-grant, records the nonce in
//     status.reportSeedHandledNonce, sets the ReportSeedGranted condition with
//     the digests, and deletes the pod, the policy and the clone.
//
// Every outcome records the nonce, refusals included, so a request is handled
// once; asking again takes a new nonce. The annotation is left in place: the
// recorded nonce is what makes a repeat a no-op, and leaving it avoids a
// second writer on the PlatformAgent's metadata.
//
// The grant expires reportSeedGrantTTL after the hash pod finished, so
// writing it again gives the same expiry: the operator
// removes the key at not_after, and the Secret with it when that was the only
// key. The gateway mounts the Secret as an optional directory volume at
// reportSeedGrantMountPath in agent-api-auth only, so a new grant or its
// removal reaches the listener without a restart.
//
// The clone is a full copy of the agent's sandbox data, so it exists only
// while a request is hashed: every outcome deletes it (after the pod, which
// pvc-protection waits for), as does every pass with no active request, and
// garbage collection deletes it with the PlatformAgent. A clone this process
// has no record of is deleted, never mounted.
//
// No RBAC is added: the operator's namespaced Role already creates and
// deletes pods, PersistentVolumeClaims, Secrets and NetworkPolicies, and its
// ClusterRole reads StorageClasses.

import (
	"context"
	"encoding/json"
	goerrors "errors"
	"fmt"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	storagev1 "k8s.io/api/storage/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// reportSeedRequestAnnotation is the request: "<stream>@<nonce>".
	reportSeedRequestAnnotation = "kubeagents.x-k8s.io/report-seed-request"
	// reportSeedStream is the only stream a grant can be minted for.
	reportSeedStream = "upgrade-retrospective"

	reportSeedHashSuffix  = "-report-seed-hash"
	reportSeedCloneSuffix = agentv1alpha1.ReportSeedCloneSuffix
	// reportSeedGrantTTL is how long a grant is valid after it is minted.
	reportSeedGrantTTL = time.Hour

	// reportSeedGrantVolume and reportSeedGrantMountPath are the grant
	// Secret's volume on the gateway pod and its mount in agent-api-auth.
	// The listener reads the fixed path; no environment variable names it.
	reportSeedGrantVolume    = "report-seed-grant"
	reportSeedGrantMountPath = "/var/run/secrets/kubeagents/report-seed-grant"

	// reportSeedHashLabel selects the hash pod, and only it, for its
	// NetworkPolicy. Its value is the PlatformAgent's name.
	reportSeedHashLabel = "kubeagents.x-k8s.io/report-seed-hash"
	// reportSeedCloneLabel marks the clone of the sandbox's data claim, for
	// the sweep. Its value is the PlatformAgent's name.
	reportSeedCloneLabel = "kubeagents.x-k8s.io/report-seed-clone"
	// reportSeedNonceAnnotation records on the hash pod the nonce it runs for.
	reportSeedNonceAnnotation = "kubeagents.x-k8s.io/report-seed-nonce"
	reportSeedHashContainer   = "report-seed-hash"
	// reportSeedHashPython and reportSeedHashScript are in the sandbox image
	// (deploy/sandbox/Dockerfile copies agents/platform/skills/ to
	// /opt/defaults/skills/), outside every volume.
	reportSeedHashPython = "/usr/bin/python3"
	reportSeedHashScript = "/opt/defaults/skills/fleet-audit/scripts/upgrade_retrospective.py"
	// reportSeedHashSubPath is the one directory of the sandbox's data claim
	// the hash pod mounts, at reportSeedHashMountPath.
	reportSeedHashSubPath   = "upgrade-retrospective"
	reportSeedHashMountPath = "/opt/data/upgrade-retrospective"
	reportSeedHashVolume    = "sandbox-data"
	// reportSeedHashUID is the sandbox's agent user, which owns the files.
	reportSeedHashUID = int64(1000)
	// reportSeedHashDeadlineSeconds bounds the hash pod once it starts;
	// reportSeedHashPendingLimit bounds a pod that never starts, which covers
	// the clone being provisioned and bound (WaitForFirstConsumer binds it
	// when the pod is scheduled) and a node being added for the pod.
	reportSeedHashDeadlineSeconds = int64(120)
	reportSeedHashPendingLimit    = 10 * time.Minute
	// reportSeedPollInterval is how often a pass looks at a running hash
	// pod: pods are not watched.
	reportSeedPollInterval = 5 * time.Second

	reportSeedGrantedConditionType = "ReportSeedGranted"

	reportSeedReasonGranted             = "Granted"
	reportSeedReasonHashing             = "Hashing"
	reportSeedReasonRequestInvalid      = "RequestInvalid"
	reportSeedReasonStreamNotMintable   = "StreamNotMintable"
	reportSeedReasonClaimMissing        = "SandboxClaimMissing"
	reportSeedReasonClaimNotClonable    = "SandboxClaimNotClonable"
	reportSeedReasonSandboxNotRunning   = "SandboxPodNotRunning"
	reportSeedReasonImageNotPinned      = "SandboxImageDigestUnknown"
	reportSeedReasonObjectNotOwned      = "ObjectNotOwned"
	reportSeedReasonHashFailed          = "HashFailed"
	reportSeedReasonHashOutputInvalid   = "HashOutputInvalid"
	reportSeedReasonGrantExpired        = "GrantExpired"
	reportSeedReasonRequestWithdrawn    = "RequestWithdrawn"
	reportSeedNonceMaxLen               = 32
	reportSeedDigestHexLen              = 64
	reportSeedTerminationMessageMaxSize = 4096
)

// reportSeedGrantedConditionReasons are the ReportSeedGranted condition's
// reasons, for its docs row.
var reportSeedGrantedConditionReasons = []string{
	reportSeedReasonGranted,
	reportSeedReasonHashing,
	reportSeedReasonRequestInvalid,
	reportSeedReasonStreamNotMintable,
	reportSeedReasonClaimMissing,
	reportSeedReasonClaimNotClonable,
	reportSeedReasonSandboxNotRunning,
	reportSeedReasonImageNotPinned,
	reportSeedReasonObjectNotOwned,
	reportSeedReasonHashFailed,
	reportSeedReasonHashOutputInvalid,
	reportSeedReasonGrantExpired,
	reportSeedReasonRequestWithdrawn,
}

var (
	reportSeedNoncePattern = regexp.MustCompile(`^[a-z0-9]{8,32}$`)
	// reportSeedStreamPattern is the report store's stream id grammar. It
	// also bounds the stream's length, which a refusal message quotes.
	reportSeedStreamPattern = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$`)
	reportSeedDigestPattern = regexp.MustCompile(`^state-seed=([0-9a-f]{64}) report-seed=([0-9a-f]{64}) ledger=(\d+)@(\d+) guards=(\d+)@(\d+) report=(\d+)@(\d+)$`)
	reportSeedImageDigest   = regexp.MustCompile(`@(sha256:[0-9a-f]{64})$`)
)

func reportSeedGrantName(agent *agentv1alpha1.PlatformAgent) string {
	return agentv1alpha1.ReportSeedGrantSecretName(agent.Name)
}

func reportSeedHashName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + reportSeedHashSuffix
}

func reportSeedCloneName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + reportSeedCloneSuffix
}

// reportSeedRequest is a parsed request annotation.
type reportSeedRequest struct {
	stream string
	nonce  string
}

// parseReportSeedRequest splits the annotation's value. ok is false when the
// value is not "<stream>@<nonce>" with a well-formed stream id and nonce.
// Which stream it names is checked by the caller, so that a well-formed
// request for another stream can be refused and recorded.
func parseReportSeedRequest(value string) (reportSeedRequest, bool) {
	stream, nonce, found := strings.Cut(value, "@")
	if !found || !reportSeedStreamPattern.MatchString(stream) || strings.Contains(nonce, "@") || !reportSeedNoncePattern.MatchString(nonce) {
		return reportSeedRequest{}, false
	}
	return reportSeedRequest{stream: stream, nonce: nonce}, true
}

// reportSeedSizeMtime is one file's size and modification time.
type reportSeedSizeMtime struct {
	size  uint64
	mtime uint64
}

func (s reportSeedSizeMtime) String() string {
	return strconv.FormatUint(s.size, 10) + "@" + strconv.FormatUint(s.mtime, 10)
}

// reportSeedDigests is a validated hash pod output.
type reportSeedDigests struct {
	stateSeed  string
	reportSeed string
	ledger     reportSeedSizeMtime
	guards     reportSeedSizeMtime
	report     reportSeedSizeMtime
}

// String renders the digests from the parsed fields, in the hash pod's own
// format. It is what the condition carries; the raw message never is.
func (d reportSeedDigests) String() string {
	return fmt.Sprintf("state-seed=%s report-seed=%s ledger=%s guards=%s report=%s",
		d.stateSeed, d.reportSeed, d.ledger, d.guards, d.report)
}

// parseReportSeedDigests validates a termination message: one line matching
// reportSeedDigestPattern, with at most one trailing newline, and every
// number fitting in 64 bits. ok is false for anything else.
func parseReportSeedDigests(msg string) (reportSeedDigests, bool) {
	msg = strings.TrimSuffix(msg, "\n")
	if len(msg) > reportSeedTerminationMessageMaxSize || strings.ContainsAny(msg, "\r\n") {
		return reportSeedDigests{}, false
	}
	m := reportSeedDigestPattern.FindStringSubmatch(msg)
	if m == nil {
		return reportSeedDigests{}, false
	}
	nums := make([]uint64, 0, 6)
	for _, s := range m[3:] {
		n, err := strconv.ParseUint(s, 10, 64)
		if err != nil {
			return reportSeedDigests{}, false
		}
		nums = append(nums, n)
	}
	return reportSeedDigests{
		stateSeed:  m[1],
		reportSeed: m[2],
		ledger:     reportSeedSizeMtime{nums[0], nums[1]},
		guards:     reportSeedSizeMtime{nums[2], nums[3]},
		report:     reportSeedSizeMtime{nums[4], nums[5]},
	}, true
}

// reportSeedGrant is the grant Secret's value, in the field order the
// listener documents.
type reportSeedGrant struct {
	Stream   string                 `json:"stream"`
	Nonce    string                 `json:"nonce"`
	NotAfter int64                  `json:"not_after"`
	Records  reportSeedGrantRecords `json:"records"`
}

type reportSeedGrantRecords struct {
	StateSeed  string `json:"state-seed"`
	ReportSeed string `json:"report-seed"`
}

// reportSeedImageRepository is image without its tag or digest.
func reportSeedImageRepository(image string) string {
	if at := strings.Index(image, "@"); at >= 0 {
		image = image[:at]
	}
	if colon := strings.LastIndex(image, ":"); colon > strings.LastIndex(image, "/") {
		image = image[:colon]
	}
	return image
}

// reportSeedPinnedImage is the sandbox container's image by digest: the
// repository of the image the operator rendered into the StatefulSet's pod
// template, at the digest the kubelet reports the pod running. The status
// must name that same repository with the digest (repository@sha256:...);
// ok is false for anything else, a bare digest included.
func reportSeedPinnedImage(sts *appsv1.StatefulSet, pod *corev1.Pod) (string, bool) {
	var templateImage string
	for _, c := range sts.Spec.Template.Spec.Containers {
		if c.Name == shellSandboxContainerName {
			templateImage = c.Image
		}
	}
	repo := reportSeedImageRepository(templateImage)
	if repo == "" {
		return "", false
	}
	var imageID string
	for _, cs := range pod.Status.ContainerStatuses {
		if cs.Name == shellSandboxContainerName && cs.State.Running != nil {
			imageID = cs.ImageID
		}
	}
	imageID = strings.TrimPrefix(imageID, "docker-pullable://")
	m := reportSeedImageDigest.FindStringSubmatch(imageID)
	if m == nil || strings.TrimSuffix(imageID, "@"+m[1]) != repo {
		return "", false
	}
	return repo + "@" + m[1], true
}

// buildReportSeedHashNetworkPolicy denies all ingress and egress to the hash
// pod, selected by its dedicated label alone.
func buildReportSeedHashNetworkPolicy(agent *agentv1alpha1.PlatformAgent) *networkingv1.NetworkPolicy {
	np := &networkingv1.NetworkPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: reportSeedHashName(agent), Namespace: agent.Namespace},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{MatchLabels: map[string]string{reportSeedHashLabel: agent.Name}},
			PolicyTypes: []networkingv1.PolicyType{networkingv1.PolicyTypeIngress, networkingv1.PolicyTypeEgress},
		},
	}
	withCommonLabels(np, agent)
	return np
}

// reportSeedZoneAffinity holds a pod to one zone by the well-known zone label,
// which every Kubernetes node carries in a zonal cluster and Autopilot admits
// in node affinity.
func reportSeedZoneAffinity(zone string) *corev1.Affinity {
	return &corev1.Affinity{NodeAffinity: &corev1.NodeAffinity{
		RequiredDuringSchedulingIgnoredDuringExecution: &corev1.NodeSelector{NodeSelectorTerms: []corev1.NodeSelectorTerm{{
			MatchExpressions: []corev1.NodeSelectorRequirement{{Key: corev1.LabelTopologyZone, Operator: corev1.NodeSelectorOpIn, Values: []string{zone}}},
		}}},
	}}
}

// buildReportSeedClone is the CSI clone of the sandbox's data claim: the
// source's class, volume mode and size, ReadWriteOnce.
func buildReportSeedClone(agent *agentv1alpha1.PlatformAgent, source *corev1.PersistentVolumeClaim, size resource.Quantity, nonce string) *corev1.PersistentVolumeClaim {
	pvc := &corev1.PersistentVolumeClaim{
		ObjectMeta: metav1.ObjectMeta{
			Name:        reportSeedCloneName(agent),
			Namespace:   agent.Namespace,
			Annotations: map[string]string{reportSeedNonceAnnotation: nonce},
		},
		Spec: corev1.PersistentVolumeClaimSpec{
			AccessModes:      []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
			StorageClassName: source.Spec.StorageClassName,
			VolumeMode:       source.Spec.VolumeMode,
			Resources:        corev1.VolumeResourceRequirements{Requests: corev1.ResourceList{corev1.ResourceStorage: size}},
			DataSource:       &corev1.TypedLocalObjectReference{Kind: "PersistentVolumeClaim", Name: source.Name},
		},
	}
	withCommonLabels(pvc, agent)
	pvc.Labels[reportSeedCloneLabel] = agent.Name
	return pvc
}

// buildReportSeedHashPod is the one-shot pod that digests the export files on
// the clone of the sandbox's data claim. It carries the dedicated label only,
// so no other policy the operator renders selects it. It is not pinned to a
// node: it takes the sandbox node's zone (startReportSeedHash) and the
// sandbox's node selector, tolerations and runtime class, and the scheduler
// picks the node.
func buildReportSeedHashPod(agent *agentv1alpha1.PlatformAgent, sandbox *corev1.Pod, image, clone, nonce string) *corev1.Pod {
	return &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:        reportSeedHashName(agent),
			Namespace:   agent.Namespace,
			Labels:      map[string]string{reportSeedHashLabel: agent.Name},
			Annotations: map[string]string{reportSeedNonceAnnotation: nonce},
		},
		Spec: corev1.PodSpec{
			RuntimeClassName:             sandbox.Spec.RuntimeClassName,
			NodeSelector:                 sandbox.Spec.NodeSelector,
			Tolerations:                  sandbox.Spec.Tolerations,
			ImagePullSecrets:             resolveImagePullSecrets(agent.Spec.Deployment),
			AutomountServiceAccountToken: ptr.To(false),
			EnableServiceLinks:           ptr.To(false),
			RestartPolicy:                corev1.RestartPolicyNever,
			ActiveDeadlineSeconds:        ptr.To(reportSeedHashDeadlineSeconds),
			SecurityContext: &corev1.PodSecurityContext{
				RunAsNonRoot:   ptr.To(true),
				RunAsUser:      ptr.To(reportSeedHashUID),
				RunAsGroup:     ptr.To(reportSeedHashUID),
				SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
			},
			// The clone is attached writable so the node can replay its ext4
			// journal (a clone of a mounted disk is crash-consistent); the
			// container's one mount of it is read-only.
			Volumes: []corev1.Volume{{Name: reportSeedHashVolume, VolumeSource: corev1.VolumeSource{
				PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: clone},
			}}},
			Containers: []corev1.Container{{
				Name:            reportSeedHashContainer,
				Image:           image,
				ImagePullPolicy: corev1.PullIfNotPresent,
				Command:         []string{reportSeedHashPython, "-E", "-s", reportSeedHashScript, "--export-digests", corev1.TerminationMessagePathDefault},
				VolumeMounts: []corev1.VolumeMount{{
					Name:      reportSeedHashVolume,
					MountPath: reportSeedHashMountPath,
					SubPath:   reportSeedHashSubPath,
					ReadOnly:  true,
				}},
				SecurityContext: &corev1.SecurityContext{
					RunAsNonRoot:             ptr.To(true),
					RunAsUser:                ptr.To(reportSeedHashUID),
					RunAsGroup:               ptr.To(reportSeedHashUID),
					ReadOnlyRootFilesystem:   ptr.To(true),
					AllowPrivilegeEscalation: ptr.To(false),
					Privileged:               ptr.To(false),
					Capabilities:             &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}},
					SeccompProfile:           &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
				},
				Resources: corev1.ResourceRequirements{
					Requests: corev1.ResourceList{
						corev1.ResourceCPU:    resource.MustParse("50m"),
						corev1.ResourceMemory: resource.MustParse("64Mi"),
					},
					Limits: corev1.ResourceList{
						corev1.ResourceCPU:    resource.MustParse("500m"),
						corev1.ResourceMemory: resource.MustParse("256Mi"),
					},
				},
				TerminationMessagePath:   corev1.TerminationMessagePathDefault,
				TerminationMessagePolicy: corev1.TerminationMessageReadFile,
			}},
		},
	}
}

// buildReportSeedGrantSecretVolume is the gateway pod's grant volume:
// optional, so the pod starts while no grant exists.
func buildReportSeedGrantSecretVolume(agent *agentv1alpha1.PlatformAgent) corev1.Volume {
	return corev1.Volume{Name: reportSeedGrantVolume, VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{
		SecretName: reportSeedGrantName(agent),
		Optional:   ptr.To(true),
	}}}
}

// reportSeedGrantMount is agent-api-auth's mount of it: read-only, and a
// directory rather than a subPath, so a change reaches the listener without
// a restart.
func reportSeedGrantMount() corev1.VolumeMount {
	return corev1.VolumeMount{Name: reportSeedGrantVolume, MountPath: reportSeedGrantMountPath, ReadOnly: true}
}

func (r *PlatformAgentReconciler) reportSeedNow() time.Time {
	if r.nowFn != nil {
		return r.nowFn()
	}
	return time.Now()
}

// reconcileReportSeedGrant expires a lapsed grant and handles a pending
// request. It returns when the next pass should look again, 0 for no need.
func (r *PlatformAgentReconciler) reconcileReportSeedGrant(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (time.Duration, error) {
	now := r.reportSeedNow()
	expiry, err := r.expireReportSeedGrant(ctx, agent, now)
	if goerrors.Is(err, errReportSeedGrantForeign) {
		// Said on every pass, request or not; no request is handled, or its
		// nonce recorded, until the Secret is removed. Pods are not watched,
		// so look again on the poll.
		if err := r.cleanupReportSeedHash(ctx, agent); err != nil {
			return 0, err
		}
		return reportSeedPollInterval * 6, r.setReportSeedCondition(ctx, agent, metav1.Condition{
			Type:    reportSeedGrantedConditionType,
			Status:  metav1.ConditionFalse,
			Reason:  reportSeedReasonObjectNotOwned,
			Message: fmt.Sprintf("Secret %s exists and is not controlled by this PlatformAgent; the operator writes no grant and handles no request until it is removed", reportSeedGrantName(agent)),
		}, "")
	}
	if err != nil {
		return 0, err
	}
	requeue := expiry

	req, active, refusal := r.pendingReportSeedRequest(agent)
	if refusal != nil {
		// A malformed request has no nonce to record; the condition says why
		// until the annotation changes.
		if err := r.setReportSeedCondition(ctx, agent, *refusal, ""); err != nil {
			return 0, err
		}
	}
	if !active {
		withdrawn := ""
		if value, ok := r.reportSeedHashPods.Load(agent.UID); ok {
			withdrawn = value.(reportSeedHashRecord).nonce
		}
		if err := r.cleanupReportSeedHash(ctx, agent); err != nil {
			return 0, err
		}
		// A request removed while it was hashed would otherwise leave the
		// condition saying it is being hashed. Its nonce is not recorded as
		// handled: no grant was issued for it.
		if c := meta.FindStatusCondition(agent.Status.Conditions, reportSeedGrantedConditionType); c != nil &&
			c.Status == metav1.ConditionUnknown && c.Reason == reportSeedReasonHashing {
			msg := "the request being hashed was withdrawn before its hash finished; no grant was issued for it"
			if withdrawn != "" {
				msg = fmt.Sprintf("request %s was withdrawn before its hash finished; no grant was issued for it", withdrawn)
			}
			if err := r.setReportSeedCondition(ctx, agent, metav1.Condition{
				Type:    reportSeedGrantedConditionType,
				Status:  metav1.ConditionFalse,
				Reason:  reportSeedReasonRequestWithdrawn,
				Message: msg,
			}, ""); err != nil {
				return 0, err
			}
		}
		return requeue, nil
	}
	if req.stream != reportSeedStream {
		return requeue, r.finishReportSeed(ctx, agent, req.nonce, metav1.ConditionFalse, reportSeedReasonStreamNotMintable,
			fmt.Sprintf("request %s names stream %q; the only stream a grant can be issued for is %s", req.nonce, req.stream, reportSeedStream))
	}
	poll, err := r.advanceReportSeedHash(ctx, agent, req, now)
	if err != nil {
		return 0, err
	}
	if poll == 0 {
		// The request is finished; a grant it minted lapses at not_after.
		if requeue, err = r.expireReportSeedGrant(ctx, agent, now); err != nil && !goerrors.Is(err, errReportSeedGrantForeign) {
			return 0, err
		}
	}
	return minPositiveDuration(requeue, poll), nil
}

func minPositiveDuration(a, b time.Duration) time.Duration {
	switch {
	case a <= 0:
		return b
	case b <= 0:
		return a
	}
	return min(a, b)
}

// pendingReportSeedRequest reads the annotation. active is true for a
// well-formed request whose nonce is not the handled one. refusal is set for
// a malformed request whose refusal the condition does not already carry.
func (r *PlatformAgentReconciler) pendingReportSeedRequest(agent *agentv1alpha1.PlatformAgent) (req reportSeedRequest, active bool, refusal *metav1.Condition) {
	value, ok := agent.Annotations[reportSeedRequestAnnotation]
	if !ok {
		return reportSeedRequest{}, false, nil
	}
	req, ok = parseReportSeedRequest(value)
	if !ok {
		cond := metav1.Condition{
			Type:    reportSeedGrantedConditionType,
			Status:  metav1.ConditionFalse,
			Reason:  reportSeedReasonRequestInvalid,
			Message: "the " + reportSeedRequestAnnotation + " annotation is not <stream>@<nonce> with a stream id of up to 63 lowercase letters, digits and inner hyphens and a nonce of 8 to 32 lowercase letters and digits",
		}
		if existing := meta.FindStatusCondition(agent.Status.Conditions, reportSeedGrantedConditionType); existing != nil &&
			existing.Status == cond.Status && existing.Reason == cond.Reason && existing.Message == cond.Message {
			return reportSeedRequest{}, false, nil
		}
		return reportSeedRequest{}, false, &cond
	}
	if req.nonce == agent.Status.ReportSeedHandledNonce {
		return reportSeedRequest{}, false, nil
	}
	if pruned, ok := r.reportSeedHandledPruned.Load(agent.UID); ok && pruned == req.nonce {
		return reportSeedRequest{}, false, nil
	}
	return req, true, nil
}

// advanceReportSeedHash moves a request on by one step: start the hash pod,
// wait for it, or read its result.
func (r *PlatformAgentReconciler) advanceReportSeedHash(ctx context.Context, agent *agentv1alpha1.PlatformAgent, req reportSeedRequest, now time.Time) (time.Duration, error) {
	pod := &corev1.Pod{}
	err := r.podReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: reportSeedHashName(agent)}, pod)
	switch {
	case apierrors.IsNotFound(err):
		return r.startReportSeedHash(ctx, agent, req)
	case err != nil:
		return 0, err
	}
	if !metav1.IsControlledBy(pod, agent) {
		return 0, r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionFalse, reportSeedReasonObjectNotOwned,
			fmt.Sprintf("pod %s exists and is not controlled by this PlatformAgent; it was not used. Remove it and request again with a new nonce", pod.Name))
	}
	if pod.Annotations[reportSeedNonceAnnotation] != req.nonce {
		// A pod left from an earlier request: remove it and start over.
		if err := r.cleanupReportSeedHash(ctx, agent); err != nil {
			return 0, err
		}
		return reportSeedPollInterval, nil
	}
	// Only the pod this process created for this nonce is read: the record
	// of that create, its UID, and its spec. A record lost to a restart is
	// a failed hash, not a reason to trust the pod.
	value, ok := r.reportSeedHashPods.Load(agent.UID)
	record, _ := value.(reportSeedHashRecord)
	switch {
	case !ok || record.nonce != req.nonce:
		return 0, r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionFalse, reportSeedReasonHashFailed,
			fmt.Sprintf("the operator has no record of creating pod %s for request %s; it was not used and no grant was issued", pod.Name, req.nonce))
	case pod.UID != record.uid:
		return 0, r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionFalse, reportSeedReasonObjectNotOwned,
			fmt.Sprintf("pod %s is not the pod the operator created for request %s; it was not used and no grant was issued", pod.Name, req.nonce))
	case !reportSeedHashPodMatches(pod, record.want):
		return 0, r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionFalse, reportSeedReasonObjectNotOwned,
			fmt.Sprintf("pod %s does not have the spec the operator created for request %s; it was not used and no grant was issued", pod.Name, req.nonce))
	}
	switch pod.Status.Phase {
	case corev1.PodSucceeded:
		// The files the pod read were on the clone this process created: a
		// claim made in its place before the pod bound would be someone
		// else's data.
		clone := &corev1.PersistentVolumeClaim{}
		err := r.podReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: reportSeedCloneName(agent)}, clone)
		if err != nil && !apierrors.IsNotFound(err) {
			return 0, err
		}
		if err != nil || clone.UID != record.cloneUID || !metav1.IsControlledBy(clone, agent) || clone.Status.Phase != corev1.ClaimBound ||
			clone.Spec.DataSource == nil || clone.Spec.DataSource.Name != shellSandboxDataClaimName(agent) {
			return 0, r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionFalse, reportSeedReasonObjectNotOwned,
				fmt.Sprintf("the claim the hash pod for request %s read is not the clone the operator created; no grant was issued", req.nonce))
		}
		return 0, r.mintReportSeedGrant(ctx, agent, req, pod, now)
	case corev1.PodFailed:
		reason := pod.Status.Reason
		if reason == "" {
			reason = "the container exited non-zero"
		}
		return 0, r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionFalse, reportSeedReasonHashFailed,
			fmt.Sprintf("the hash pod for request %s failed (%s); no grant was issued", req.nonce, reason))
	}
	if pod.Status.StartTime == nil && now.Sub(pod.CreationTimestamp.Time) > reportSeedHashPendingLimit {
		return 0, r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionFalse, reportSeedReasonHashFailed,
			fmt.Sprintf("the hash pod for request %s did not start within %s; no grant was issued", req.nonce, reportSeedHashPendingLimit))
	}
	return reportSeedPollInterval, r.setReportSeedCondition(ctx, agent, metav1.Condition{
		Type:    reportSeedGrantedConditionType,
		Status:  metav1.ConditionUnknown,
		Reason:  reportSeedReasonHashing,
		Message: fmt.Sprintf("hashing the export files for request %s", req.nonce),
	}, "")
}

// startReportSeedHash checks the sandbox and creates the policy, then the pod.
func (r *PlatformAgentReconciler) startReportSeedHash(ctx context.Context, agent *agentv1alpha1.PlatformAgent, req reportSeedRequest) (time.Duration, error) {
	refuse := func(reason, msg string) (time.Duration, error) {
		return 0, r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionFalse, reason,
			fmt.Sprintf("request %s: %s; no grant was issued", req.nonce, msg))
	}
	claimName := shellSandboxDataClaimName(agent)
	claim := &corev1.PersistentVolumeClaim{}
	switch err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: claimName}, claim); {
	case apierrors.IsNotFound(err):
		return refuse(reportSeedReasonClaimMissing, fmt.Sprintf("the shell sandbox's data claim %s does not exist", claimName))
	case err != nil:
		return 0, err
	}
	size, why, err := r.reportSeedClonable(ctx, claim)
	if err != nil {
		return 0, err
	}
	if why != "" {
		return refuse(reportSeedReasonClaimNotClonable, fmt.Sprintf("the shell sandbox's data claim %s %s", claimName, why))
	}
	sandbox := &corev1.Pod{}
	sandboxName := shellSandboxName(agent) + "-0"
	switch err := r.podReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: sandboxName}, sandbox); {
	case apierrors.IsNotFound(err):
		return refuse(reportSeedReasonSandboxNotRunning, fmt.Sprintf("the shell sandbox pod %s does not exist", sandboxName))
	case err != nil:
		return 0, err
	}
	sts := &appsv1.StatefulSet{}
	switch err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: shellSandboxName(agent)}, sts); {
	case apierrors.IsNotFound(err):
		return refuse(reportSeedReasonSandboxNotRunning, fmt.Sprintf("the shell sandbox StatefulSet %s does not exist", shellSandboxName(agent)))
	case err != nil:
		return 0, err
	}
	if !metav1.IsControlledBy(sts, agent) {
		return refuse(reportSeedReasonObjectNotOwned, fmt.Sprintf("StatefulSet %s is not controlled by this PlatformAgent", sts.Name))
	}
	if !reportSeedSandboxRunning(sandbox, sts, claimName) {
		return refuse(reportSeedReasonSandboxNotRunning, fmt.Sprintf("the shell sandbox pod %s is not a running replica of StatefulSet %s with the data claim mounted", sandboxName, sts.Name))
	}
	image, ok := reportSeedPinnedImage(sts, sandbox)
	if !ok {
		return refuse(reportSeedReasonImageNotPinned, fmt.Sprintf("the shell sandbox pod %s reports no image digest of %s's repository for its %s container", sandboxName, sts.Name, shellSandboxContainerName))
	}
	// The data claim's disk is attached to the sandbox's node, so a zonal
	// disk, and the clone made from it, are in that node's zone. The hash pod
	// is held to the zone by the well-known label, not by copying the volume's
	// affinity: a CSI driver writes its own topology keys there, which
	// Autopilot refuses in a pod's node affinity.
	// reportSeedSandboxRunning has refused a pod on no node.
	node := &corev1.Node{}
	switch err := r.podReader().Get(ctx, client.ObjectKey{Name: sandbox.Spec.NodeName}, node); {
	case apierrors.IsNotFound(err):
		return refuse(reportSeedReasonSandboxNotRunning, fmt.Sprintf("the shell sandbox pod %s is on node %s, which does not exist", sandboxName, sandbox.Spec.NodeName))
	case err != nil:
		return 0, err
	}
	zone := node.Labels[corev1.LabelTopologyZone]

	np := buildReportSeedHashNetworkPolicy(agent)
	if err := ctrl.SetControllerReference(agent, np, r.Scheme); err != nil {
		return 0, err
	}
	if err := r.Create(ctx, np); apierrors.IsAlreadyExists(err) {
		existing := &networkingv1.NetworkPolicy{}
		if err := r.Get(ctx, client.ObjectKeyFromObject(np), existing); err != nil {
			return 0, err
		}
		if !metav1.IsControlledBy(existing, agent) {
			return refuse(reportSeedReasonObjectNotOwned, fmt.Sprintf("NetworkPolicy %s exists and is not controlled by this PlatformAgent", np.Name))
		}
		existing.Spec = np.Spec
		if err := r.Update(ctx, existing); err != nil {
			return 0, err
		}
	} else if err != nil {
		return 0, err
	}

	// The clone. One left from an earlier request, or a pass this process
	// has no record of, is deleted and the request starts again on the next
	// pass: a clone is never mounted on trust.
	clone := buildReportSeedClone(agent, claim, size, req.nonce)
	if clone.Name == claimName {
		return refuse(reportSeedReasonClaimNotClonable, fmt.Sprintf("the clone's name %s is the claim's own", clone.Name))
	}
	if err := ctrl.SetControllerReference(agent, clone, r.Scheme); err != nil {
		return 0, err
	}
	switch err := r.Create(ctx, clone); {
	case apierrors.IsAlreadyExists(err):
		existing := &corev1.PersistentVolumeClaim{}
		if err := r.podReader().Get(ctx, client.ObjectKeyFromObject(clone), existing); err != nil {
			if apierrors.IsNotFound(err) {
				return reportSeedPollInterval, nil
			}
			return 0, err
		}
		if !metav1.IsControlledBy(existing, agent) {
			return refuse(reportSeedReasonObjectNotOwned, fmt.Sprintf("PersistentVolumeClaim %s exists and is not controlled by this PlatformAgent", clone.Name))
		}
		if existing.DeletionTimestamp == nil {
			if err := r.Delete(ctx, existing); err != nil && !apierrors.IsNotFound(err) {
				return 0, err
			}
		} else if r.reportSeedNow().Sub(existing.DeletionTimestamp.Time) > reportSeedHashPendingLimit {
			// Something holds it: a pod that mounts it, or a finalizer.
			return refuse(reportSeedReasonHashFailed, fmt.Sprintf("an earlier clone %s has been deleting for more than %s; something still holds it", clone.Name, reportSeedHashPendingLimit))
		}
		return reportSeedPollInterval, r.setReportSeedCondition(ctx, agent, metav1.Condition{
			Type:    reportSeedGrantedConditionType,
			Status:  metav1.ConditionUnknown,
			Reason:  reportSeedReasonHashing,
			Message: fmt.Sprintf("request %s: removing a clone left from an earlier request before cloning again", req.nonce),
		}, "")
	case err != nil:
		// A refusal that would repeat on every pass (a storage quota, an
		// admission policy) ends the request rather than retrying it.
		return refuse(reportSeedReasonHashFailed, fmt.Sprintf("the clone %s could not be created (%s)", clone.Name, apierrors.ReasonForError(err)))
	}
	r.reportSeedHashPods.Store(agent.UID, reportSeedHashRecord{nonce: req.nonce, cloneUID: clone.UID})

	// A zonal clone is provisioned where its source disk is, and with a
	// WaitForFirstConsumer class the scheduler picks the node first: the pod
	// is held to the sandbox node's zone so it lands where the clone can be
	// made. A node with no zone label is in no zone to keep to.
	pod := buildReportSeedHashPod(agent, sandbox, image, clone.Name, req.nonce)
	if zone != "" {
		pod.Spec.Affinity = reportSeedZoneAffinity(zone)
	}
	if err := ctrl.SetControllerReference(agent, pod, r.Scheme); err != nil {
		return 0, err
	}
	want := pod.DeepCopy()
	switch err := r.Create(ctx, pod); {
	case apierrors.IsAlreadyExists(err):
		// Something else made a pod under this name since the read above:
		// it is not this request's pod.
		return refuse(reportSeedReasonObjectNotOwned, fmt.Sprintf("pod %s was created by something other than the operator", pod.Name))
	case err != nil:
		// Retrying would clone the claim again on every pass; the request
		// ends here, and the clone goes with it.
		return refuse(reportSeedReasonHashFailed, fmt.Sprintf("the hash pod %s could not be created (%s)", pod.Name, apierrors.ReasonForError(err)))
	}
	r.reportSeedHashPods.Store(agent.UID, reportSeedHashRecord{nonce: req.nonce, uid: pod.UID, cloneUID: clone.UID, want: want})
	return reportSeedPollInterval, r.setReportSeedCondition(ctx, agent, metav1.Condition{
		Type:    reportSeedGrantedConditionType,
		Status:  metav1.ConditionUnknown,
		Reason:  reportSeedReasonHashing,
		Message: fmt.Sprintf("hashing the export files for request %s", req.nonce),
	}, "")
}

// reportSeedClonable returns the size a clone of claim needs, or, in why, the
// reason it cannot be cloned for a request: not Bound, no class, a class
// that is gone, an in-tree provisioner (only a CSI driver clones), or a
// class that retains volumes (deleting the clone would leave its copy of the
// data behind). The class is read around the cache, as dataClaimCannotExpand
// does: the role grants get on storageclasses and nothing more.
func (r *PlatformAgentReconciler) reportSeedClonable(ctx context.Context, claim *corev1.PersistentVolumeClaim) (resource.Quantity, string, error) {
	if claim.Status.Phase != corev1.ClaimBound {
		return resource.Quantity{}, "is not Bound", nil
	}
	className := ptr.Deref(claim.Spec.StorageClassName, "")
	if className == "" {
		return resource.Quantity{}, "names no StorageClass, so it cannot be cloned", nil
	}
	reader := client.Reader(r.Client)
	if r.APIReader != nil {
		reader = r.APIReader
	}
	class := &storagev1.StorageClass{}
	switch err := reader.Get(ctx, client.ObjectKey{Name: className}, class); {
	case apierrors.IsNotFound(err):
		return resource.Quantity{}, fmt.Sprintf("names StorageClass %s, which does not exist", className), nil
	case err != nil:
		return resource.Quantity{}, "", err
	}
	if class.Provisioner == "" || strings.HasPrefix(class.Provisioner, "kubernetes.io/") {
		return resource.Quantity{}, fmt.Sprintf("is provisioned by %q, which cannot clone a volume (a CSI driver can)", class.Provisioner), nil
	}
	if class.ReclaimPolicy != nil && *class.ReclaimPolicy != corev1.PersistentVolumeReclaimDelete {
		return resource.Quantity{}, fmt.Sprintf("uses StorageClass %s, which retains volumes, so a clone would outlive the request", className), nil
	}
	size := claim.Status.Capacity[corev1.ResourceStorage]
	if size.IsZero() {
		size = claim.Spec.Resources.Requests[corev1.ResourceStorage]
	}
	if size.IsZero() {
		return resource.Quantity{}, "reports no size", nil
	}
	return size, "", nil
}

// reportSeedSandboxRunning reports whether pod is sts's running replica (its
// controller reference names sts by UID), scheduled to a node, with the data
// claim as a volume.
func reportSeedSandboxRunning(pod *corev1.Pod, sts *appsv1.StatefulSet, claimName string) bool {
	if pod.Status.Phase != corev1.PodRunning || pod.Spec.NodeName == "" || pod.DeletionTimestamp != nil {
		return false
	}
	owner := metav1.GetControllerOf(pod)
	if owner == nil || owner.Kind != "StatefulSet" || owner.Name != sts.Name || owner.UID == "" || owner.UID != sts.UID {
		return false
	}
	for _, v := range pod.Spec.Volumes {
		if v.PersistentVolumeClaim != nil && v.PersistentVolumeClaim.ClaimName == claimName {
			return true
		}
	}
	return false
}

// mintReportSeedGrant validates the hash pod's output and writes the grant.
func (r *PlatformAgentReconciler) mintReportSeedGrant(ctx context.Context, agent *agentv1alpha1.PlatformAgent, req reportSeedRequest, pod *corev1.Pod, now time.Time) error {
	msg, exitedZero, finishedAt := "", false, time.Time{}
	for _, cs := range pod.Status.ContainerStatuses {
		if cs.Name == reportSeedHashContainer && cs.State.Terminated != nil {
			msg, exitedZero = cs.State.Terminated.Message, cs.State.Terminated.ExitCode == 0
			finishedAt = cs.State.Terminated.FinishedAt.Time
		}
	}
	if !exitedZero {
		return r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionFalse, reportSeedReasonHashFailed,
			fmt.Sprintf("the hash pod for request %s did not exit zero; no grant was issued", req.nonce))
	}
	digests, ok := parseReportSeedDigests(msg)
	if !ok {
		return r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionFalse, reportSeedReasonHashOutputInvalid,
			fmt.Sprintf("the hash pod for request %s wrote a termination message that is not one digest line; no grant was issued", req.nonce))
	}
	// From when the hash finished, not from this pass, so writing the grant
	// again (a failed status write, a restart) gives the same not_after.
	if finishedAt.IsZero() {
		return r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionFalse, reportSeedReasonHashFailed,
			fmt.Sprintf("the hash pod for request %s reports no finish time; no grant was issued", req.nonce))
	}
	notAfter := finishedAt.Add(reportSeedGrantTTL).Unix()
	if notAfter <= now.Unix() {
		return r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionFalse, reportSeedReasonHashFailed,
			fmt.Sprintf("the hash pod for request %s finished more than %s ago; no grant was issued", req.nonce, reportSeedGrantTTL))
	}
	value, err := json.Marshal(reportSeedGrant{
		Stream:   reportSeedStream,
		Nonce:    req.nonce,
		NotAfter: notAfter,
		Records:  reportSeedGrantRecords{StateSeed: digests.stateSeed, ReportSeed: digests.reportSeed},
	})
	if err != nil {
		return err
	}
	if refused, err := r.writeReportSeedGrant(ctx, agent, value); err != nil {
		return err
	} else if refused != "" {
		return r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionFalse, reportSeedReasonObjectNotOwned, refused)
	}
	return r.finishReportSeedAndClean(ctx, agent, req.nonce, metav1.ConditionTrue, reportSeedReasonGranted,
		fmt.Sprintf("grant for request %s valid until %s: %s", req.nonce, time.Unix(notAfter, 0).UTC().Format(time.RFC3339), digests))
}

// writeReportSeedGrant creates or replaces the grant Secret. refused is set
// when a Secret at that name is not this PlatformAgent's.
func (r *PlatformAgentReconciler) writeReportSeedGrant(ctx context.Context, agent *agentv1alpha1.PlatformAgent, value []byte) (refused string, err error) {
	name := reportSeedGrantName(agent)
	existing := &corev1.Secret{}
	err = r.a2aReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: name}, existing)
	switch {
	case apierrors.IsNotFound(err):
		secret := &corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace},
			Type:       corev1.SecretTypeOpaque,
			Data:       map[string][]byte{reportSeedStream: value},
		}
		withCommonLabels(secret, agent)
		if err := ctrl.SetControllerReference(agent, secret, r.Scheme); err != nil {
			return "", err
		}
		return "", r.Create(ctx, secret)
	case err != nil:
		return "", err
	}
	if !metav1.IsControlledBy(existing, agent) {
		return fmt.Sprintf("Secret %s exists and is not controlled by this PlatformAgent; no grant was written", name), nil
	}
	if existing.Data == nil {
		existing.Data = map[string][]byte{}
	}
	existing.Data[reportSeedStream] = value
	return "", r.Update(ctx, existing)
}

// errReportSeedGrantForeign is a Secret at the grant's name that this
// PlatformAgent does not control.
var errReportSeedGrantForeign = goerrors.New("the report seed grant Secret is not controlled by this PlatformAgent")

// expireReportSeedGrant removes a lapsed grant key, and the Secret when that
// was its only key. It returns the time until the live grant lapses, and
// errReportSeedGrantForeign for a Secret this PlatformAgent does not control.
func (r *PlatformAgentReconciler) expireReportSeedGrant(ctx context.Context, agent *agentv1alpha1.PlatformAgent, now time.Time) (time.Duration, error) {
	secret := &corev1.Secret{}
	err := r.a2aReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: reportSeedGrantName(agent)}, secret)
	switch {
	case apierrors.IsNotFound(err):
		return 0, nil
	case err != nil:
		return 0, err
	}
	if !metav1.IsControlledBy(secret, agent) {
		return 0, errReportSeedGrantForeign
	}
	raw, ok := secret.Data[reportSeedStream]
	if !ok {
		return 0, nil
	}
	var grant reportSeedGrant
	if err := json.Unmarshal(raw, &grant); err == nil && grant.NotAfter > now.Unix() {
		return time.Unix(grant.NotAfter, 0).Sub(now), nil
	}
	if len(secret.Data) == 1 {
		if err := r.Delete(ctx, secret); err != nil && !apierrors.IsNotFound(err) {
			return 0, err
		}
	} else {
		delete(secret.Data, reportSeedStream)
		if err := r.Update(ctx, secret); err != nil {
			return 0, err
		}
	}
	if existing := meta.FindStatusCondition(agent.Status.Conditions, reportSeedGrantedConditionType); existing != nil && existing.Reason == reportSeedReasonGranted {
		return 0, r.setReportSeedCondition(ctx, agent, metav1.Condition{
			Type:    reportSeedGrantedConditionType,
			Status:  metav1.ConditionFalse,
			Reason:  reportSeedReasonGrantExpired,
			Message: fmt.Sprintf("the grant for request %s expired and was removed", grant.Nonce),
		}, "")
	}
	return 0, nil
}

// finishReportSeedAndClean records the outcome, then removes the hash pod
// and its policy.
func (r *PlatformAgentReconciler) finishReportSeedAndClean(ctx context.Context, agent *agentv1alpha1.PlatformAgent, nonce string, status metav1.ConditionStatus, reason, msg string) error {
	if err := r.finishReportSeed(ctx, agent, nonce, status, reason, msg); err != nil {
		return err
	}
	return r.cleanupReportSeedHash(ctx, agent)
}

// finishReportSeed records nonce as handled and sets the condition.
func (r *PlatformAgentReconciler) finishReportSeed(ctx context.Context, agent *agentv1alpha1.PlatformAgent, nonce string, status metav1.ConditionStatus, reason, msg string) error {
	return r.setReportSeedCondition(ctx, agent, metav1.Condition{
		Type:    reportSeedGrantedConditionType,
		Status:  status,
		Reason:  reason,
		Message: msg,
	}, nonce)
}

// setReportSeedCondition writes the condition, and the handled nonce when
// handled is set, with an optimistic-locked status patch. It writes nothing
// when both already read so.
func (r *PlatformAgentReconciler) setReportSeedCondition(ctx context.Context, agent *agentv1alpha1.PlatformAgent, cond metav1.Condition, handled string) error {
	existing := meta.FindStatusCondition(agent.Status.Conditions, reportSeedGrantedConditionType)
	same := existing != nil && existing.Status == cond.Status && existing.Reason == cond.Reason && existing.Message == cond.Message
	if same && (handled == "" || agent.Status.ReportSeedHandledNonce == handled) {
		return nil
	}
	base := agent.DeepCopy()
	cond.ObservedGeneration = agent.Generation
	meta.SetStatusCondition(&agent.Status.Conditions, cond)
	if handled != "" {
		agent.Status.ReportSeedHandledNonce = handled
	}
	if err := r.Status().Patch(ctx, agent, client.MergeFromWithOptions(base, client.MergeFromWithOptimisticLock{})); err != nil {
		// Leave nothing unwritten behind for the pass's later status writers.
		agent.Status = base.Status
		return fmt.Errorf("patching the %s condition: %w", reportSeedGrantedConditionType, err)
	}
	if handled != "" && agent.Status.ReportSeedHandledNonce != handled {
		// The served CRD predates the field and dropped it. Remember the
		// nonce in this process, so the request is not handled again on
		// every pass; a restart handles it once more.
		r.reportSeedHandledPruned.Store(agent.UID, handled)
		logf.FromContext(ctx).Info("the served PlatformAgent CRD dropped status.reportSeedHandledNonce; apply the chart's CRDs",
			"platformagent", client.ObjectKeyFromObject(agent).String())
	}
	return nil
}

// cleanupReportSeedHash deletes the hash pod, its policy and the clone when
// this PlatformAgent controls them, then forgets the hash record.
func (r *PlatformAgentReconciler) cleanupReportSeedHash(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	key := types.NamespacedName{Namespace: agent.Namespace, Name: reportSeedHashName(agent)}
	pod := &corev1.Pod{}
	switch err := r.podReader().Get(ctx, key, pod); {
	case err == nil:
		if metav1.IsControlledBy(pod, agent) {
			if err := r.Delete(ctx, pod); err != nil && !apierrors.IsNotFound(err) {
				return err
			}
		}
	case !apierrors.IsNotFound(err):
		return err
	}
	np := &networkingv1.NetworkPolicy{}
	switch err := r.Get(ctx, key, np); {
	case err == nil:
		if metav1.IsControlledBy(np, agent) {
			if err := r.Delete(ctx, np); err != nil && !apierrors.IsNotFound(err) {
				return err
			}
		}
	case !apierrors.IsNotFound(err):
		return err
	}
	// The clone last: pvc-protection holds its deletion until the pod above
	// is gone. Every clone labelled for this PlatformAgent and controlled by
	// it, and cloned from the data claim, goes, so a name an older operator
	// used is swept too; one it does not control, or that is not a clone of
	// the data claim, is left alone. The data claim itself is never deleted.
	clones := &corev1.PersistentVolumeClaimList{}
	if err := r.List(ctx, clones, client.InNamespace(agent.Namespace), client.MatchingLabels{reportSeedCloneLabel: agent.Name}); err != nil {
		return err
	}
	for i := range clones.Items {
		c := &clones.Items[i]
		if c.Name == shellSandboxDataClaimName(agent) || !metav1.IsControlledBy(c, agent) || c.DeletionTimestamp != nil ||
			c.Spec.DataSource == nil || c.Spec.DataSource.Kind != "PersistentVolumeClaim" || c.Spec.DataSource.Name != shellSandboxDataClaimName(agent) {
			continue
		}
		if err := r.Delete(ctx, c); err != nil && !apierrors.IsNotFound(err) {
			return err
		}
	}
	// With the pod and clone gone the record has nothing left to vouch for;
	// kept, it would name an earlier request to a later one.
	r.reportSeedHashPods.Delete(agent.UID)
	return nil
}

// reconcileReportSeedGrantStep is the Reconcile hook: a failure here is
// logged and retried, and never stops the rest of the pass.
func (r *PlatformAgentReconciler) reconcileReportSeedGrantStep(ctx context.Context, agent *agentv1alpha1.PlatformAgent) time.Duration {
	d, err := r.reconcileReportSeedGrant(ctx, agent)
	if err != nil {
		logf.FromContext(ctx).Error(err, "report seed grant step failed; retrying", "platformagent", client.ObjectKeyFromObject(agent).String())
		return 30 * time.Second
	}
	return d
}

// reportSeedHashRecord is this process's record of the hash pod it created
// for a request: the nonce, the UID the create returned, and the pod as built.
type reportSeedHashRecord struct {
	nonce    string
	uid      types.UID
	cloneUID types.UID
	want     *corev1.Pod
}

// reportSeedHashPodMatches reports whether pod still has the spec the
// operator built (want) on every field the result depends on: one container
// and no other, its image, command and arguments, its one mount, the one
// claim volume (the clone). The node is the scheduler's choice, not the
// operator's, so it is not compared.
func reportSeedHashPodMatches(pod, want *corev1.Pod) bool {
	if want == nil || len(pod.Spec.Containers) != 1 || len(pod.Spec.InitContainers) != 0 || len(pod.Spec.EphemeralContainers) != 0 {
		return false
	}
	got, exp := pod.Spec.Containers[0], want.Spec.Containers[0]
	return got.Name == exp.Name &&
		got.Image == exp.Image &&
		slices.Equal(got.Command, exp.Command) &&
		slices.Equal(got.Args, exp.Args) &&
		equality.Semantic.DeepEqual(got.VolumeMounts, exp.VolumeMounts) &&
		equality.Semantic.DeepEqual(pod.Spec.Volumes, want.Spec.Volumes)
}
