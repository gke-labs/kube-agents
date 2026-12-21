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

// credential_proxy_pinned_bases.go — the pinned bases
// (spec.integration.repositories[].baseBranch) as a file in the broker's pod.
//
// The list used to reach the broker only as one environment variable, and
// Linux starts no process with a variable over 128 KiB: at about 93 bytes a
// repository the broker's pod stopped starting near 1,400 pinned
// repositories. The list is now a ConfigMap of its own, mounted read-only
// into the broker's pod, with CREDENTIAL_PROXY_PINNED_BASES_FILE naming the
// file. It is not a key of the policy ConfigMap, so the list has a whole
// ConfigMap's size to itself and a change of it stays out of the policy hash
// the gateway and kube-proxy pods carry.
//
// The broker reads the file once, at start, and a mounted ConfigMap changes
// without the pod template changing. The document's digest is therefore an
// annotation on the pod template, so a changed list rolls the broker, as a
// changed variable did.

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"sort"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// credentialProxyPinnedBasesFileEnv names the mounted document. A broker
	// that is given it reads the file and nothing else.
	credentialProxyPinnedBasesFileEnv = "CREDENTIAL_PROXY_PINNED_BASES_FILE" // #nosec G101 -- Environment variable name, not hardcoded credentials
	// credentialProxyPinnedBasesDigestEnv carries pinnedBasesDigest of the
	// document, the value of pinnedBasesHashAnnotation. A broker that is given
	// it refuses to start on a file whose bytes hash to anything else: a pod
	// can be handed the file as it was before the last change, and its
	// template already names the new list, so nothing would restart it.
	credentialProxyPinnedBasesDigestEnv = "CREDENTIAL_PROXY_PINNED_BASES_SHA256" // #nosec G101 -- Environment variable name, not hardcoded credentials
	// pinnedBasesConfigMapSuffix follows the agent's name.
	pinnedBasesConfigMapSuffix = "-credential-proxy-pinned-bases"
	// pinnedBasesKey is the ConfigMap key, and the basename the broker reads
	// it under.
	pinnedBasesKey = "pinned-bases.json"
	// pinnedBasesMountPath is the value of credentialProxyPinnedBasesFileEnv.
	pinnedBasesMountPath  = "/etc/credential-proxy/" + pinnedBasesKey
	pinnedBasesVolumeName = "credential-proxy-pinned-bases"
	// pinnedBasesHashAnnotation carries the document's SHA-256 on the
	// broker's pod template.
	pinnedBasesHashAnnotation = "kubeagents.x-k8s.io/pinned-bases-hash"
	// pinnedBasesEnvMaxBytes is the largest document still rendered into
	// CREDENTIAL_PROXY_PINNED_BASES as well: half of the 128 KiB Linux allows
	// one variable. The copy is for a broker image from before the file,
	// which reads the variable alone.
	pinnedBasesEnvMaxBytes = 64 << 10
	// pinnedBasesEnvMoved is the variable's value for a longer document. It
	// is not JSON, so a broker image from before the file refuses to start
	// on it, where an absent variable would start it with no base pinned.
	pinnedBasesEnvMoved = "moved to CREDENTIAL_PROXY_PINNED_BASES_FILE: the list is too long for a variable, and a broker image that reads only this variable cannot enforce it"
	// reasonPinnedBasesOverLimit is the Warning event of a document a
	// ConfigMap cannot hold.
	reasonPinnedBasesOverLimit = "PinnedBasesOverLimit"
	pinnedBasesOverLimitMsgFmt = "the pinned bases of %d repositories (spec.integration.repositories[].baseBranch) are %d bytes as ConfigMap %s, past the API server's limit of %d; the credential proxy is not reconciled and keeps the bases it has until baseBranch is removed from repositories"
	// reasonPinnedBasesConfigMapTakenOver is the Warning event of a
	// ConfigMap under the reserved name that this PlatformAgent did not
	// control and the apply made its own (applyPinnedBasesConfigMap). The
	// operator knows only that it was not the controller: it did not create
	// the object, or the owner reference it set was removed.
	reasonPinnedBasesConfigMapTakenOver = "PinnedBasesConfigMapTakenOver"
	pinnedBasesTakenOverMsgFmt          = "took over ConfigMap %s, which this PlatformAgent did not control (the operator did not create it, or its owner reference was removed): the name is reserved for the pinned base branches, its %s key is overwritten with the operator's list, the PlatformAgent is now its owner, and it is deleted when the last baseBranch is removed"
	pinnedBasesTakenOverLogMsg          = "took over a ConfigMap this PlatformAgent did not control, under the name reserved for the pinned base branches"
)

// pinnedBase is one entry of the pinned-bases document.
type pinnedBase struct {
	Repository string `json:"repository"`
	Branch     string `json:"branch"`
}

// pinnedBases names each gitops or managed repository that sets baseBranch by
// its URL, host included, sorted by it so the document only changes when a
// base does. Only an accepted repository counts, as for the gitops-state
// seed: with the webhook off, a refused one would otherwise name a repository
// the agent was never given.
func pinnedBases(agent *agentv1alpha1.PlatformAgent) []pinnedBase {
	if agent.Spec.Integration == nil {
		return nil
	}
	resolved, err := agent.Spec.Integration.ResolveGit()
	if err != nil || resolved == nil {
		return nil
	}
	var pins []pinnedBase
	for _, role := range []string{agentv1alpha1.RepositoryRoleGitOps, agentv1alpha1.RepositoryRoleManaged} {
		for _, repo := range resolved.Accepted(role) {
			if repo.BaseBranch == "" {
				continue
			}
			ref, err := repo.Resolve()
			if err != nil {
				continue
			}
			pins = append(pins, pinnedBase{Repository: ref.URL(), Branch: repo.BaseBranch})
		}
	}
	sort.Slice(pins, func(i, j int) bool { return pins[i].Repository < pins[j].Repository })
	return pins
}

// pinnedBasesJSON is the document, a JSON array of {"repository": URL,
// "branch": base}, or "" when no repository sets a base. The file and the
// variable carry the same bytes.
func pinnedBasesJSON(agent *agentv1alpha1.PlatformAgent) string {
	pins := pinnedBases(agent)
	if len(pins) == 0 {
		return ""
	}
	// A slice of string pairs, which json.Marshal cannot fail on.
	document, _ := json.Marshal(pins)
	return string(document)
}

func pinnedBasesConfigMapName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + pinnedBasesConfigMapSuffix
}

// buildPinnedBasesConfigMap holds document under pinnedBasesKey. It exists
// only while a base is pinned (reconcileCredentialProxy removes it after
// the last one goes), so a list never outlives its bases.
func buildPinnedBasesConfigMap(agent *agentv1alpha1.PlatformAgent, document string) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      pinnedBasesConfigMapName(agent),
			Namespace: agent.Namespace,
		},
		Data: map[string]string{pinnedBasesKey: document},
	}
}

// applyPinnedBasesConfigMap applies the pinned-bases ConfigMap as
// applyManaged does, and says so when the apply took over a ConfigMap already
// under the reserved name that this PlatformAgent did not control: one the
// operator did not create, or one whose owner reference was removed. The
// name is the operator's, so the apply is not withheld. One Warning event on
// the PlatformAgent and one log line record it, after the apply succeeded and
// only when the object the server returned is controlled by this
// PlatformAgent, so neither claims a takeover that did not happen: the API
// server refuses the apply when the object has another controller owner, and
// that refusal is returned as it was before. From the next pass the object
// is controlled, so a takeover is recorded once.
//
// The look before the apply is through the reconciler's cached client. A
// read that misses an object that exists, or fails, loses the record and
// nothing else: the apply runs either way. A pass that starts before the
// cache has the takeover's write reads the object as it was and records the
// same takeover a second time.
func (r *PlatformAgentReconciler) applyPinnedBasesConfigMap(ctx context.Context, agent *agentv1alpha1.PlatformAgent, obj client.Object) error {
	existing := &corev1.ConfigMap{}
	foreign := false
	if err := r.Get(ctx, client.ObjectKeyFromObject(obj), existing); err == nil {
		foreign = !metav1.IsControlledBy(existing, agent)
	}
	if err := r.applyManaged(ctx, agent, obj); err != nil {
		return err
	}
	if !foreign || !metav1.IsControlledBy(obj, agent) {
		return nil
	}
	name := obj.GetNamespace() + "/" + obj.GetName()
	logf.FromContext(ctx).Info(pinnedBasesTakenOverLogMsg,
		"configMap", name, "key", pinnedBasesKey, "owner", agent.Namespace+"/"+agent.Name,
		"keyOverwritten", true, "deletedWithLastBase", true)
	r.recordEvent(agent, corev1.EventTypeWarning, reasonPinnedBasesConfigMapTakenOver,
		fmt.Sprintf(pinnedBasesTakenOverMsgFmt, name, pinnedBasesKey))
	return nil
}

// pinnedBasesOverLimit is the refusal of a document the ConfigMap cannot
// hold, or "". The API server counts a ConfigMap's keys and values against
// corev1.MaxSecretSize.
func pinnedBasesOverLimit(agent *agentv1alpha1.PlatformAgent, document string) string {
	size := len(pinnedBasesKey) + len(document)
	if size <= corev1.MaxSecretSize {
		return ""
	}
	return fmt.Sprintf(pinnedBasesOverLimitMsgFmt, len(pinnedBases(agent)), size, pinnedBasesConfigMapName(agent), corev1.MaxSecretSize)
}

// pinnedBasesDocumentFor is the pass's one rendering of the document: the one
// profiles carries (reconcileCredentialProxy and the Deployment's builder set
// it), or a fresh one. Listing the accepted repositories is what costs, so the
// broker's env, its mount and its ConfigMap share one rendering.
func pinnedBasesDocumentFor(agent *agentv1alpha1.PlatformAgent, profiles credentialProxyProfileConfig) string {
	if profiles.PinnedBases != nil {
		return *profiles.PinnedBases
	}
	return pinnedBasesJSON(agent)
}

// pinnedBasesDigest is the SHA-256, in lowercase hex, of the document's bytes
// as buildPinnedBasesConfigMap stores them and the broker's pod reads them:
// the string itself, with no newline after it. The pod template's annotation
// and the broker's CREDENTIAL_PROXY_PINNED_BASES_SHA256 are this one value.
func pinnedBasesDigest(document string) string {
	sum := sha256.Sum256([]byte(document))
	return hex.EncodeToString(sum[:])
}

// credentialProxyBaseEnv points the broker at the mounted document and names
// its digest, and is nothing when no repository sets a base, which the broker
// reads as "none". The digest is of the file, which is the whole document
// whatever CREDENTIAL_PROXY_PINNED_BASES holds beside it; a broker that reads
// the file is the one that checks it.
//
// CREDENTIAL_PROXY_PINNED_BASES stays beside it for one release, for a broker
// image from before the file: the document itself up to
// pinnedBasesEnvMaxBytes, and pinnedBasesEnvMoved past that.
func credentialProxyBaseEnv(document string) []corev1.EnvVar {
	if document == "" {
		return nil
	}
	digest := pinnedBasesDigest(document)
	if len(document) > pinnedBasesEnvMaxBytes {
		document = pinnedBasesEnvMoved
	}
	return []corev1.EnvVar{
		{Name: credentialProxyPinnedBasesFileEnv, Value: pinnedBasesMountPath},
		{Name: credentialProxyPinnedBasesDigestEnv, Value: digest},
		{Name: credentialProxyPinnedBasesEnv, Value: document},
	}
}

// withPinnedBasesFile gives the broker's pod template the file
// credentialProxyBaseEnv names, only while a base is pinned, as that variable
// is rendered: the ConfigMap volume, its read-only mount in the broker's
// container, and the document's SHA-256 as pinnedBasesHashAnnotation.
//
// A SubPath mount, so the file the broker started on is the file it keeps.
// The volume is not optional: a pod whose ConfigMap or key is missing does
// not start, where an optional one would start the broker on no file.
func withPinnedBasesFile(agent *agentv1alpha1.PlatformAgent, document string, template *corev1.PodTemplateSpec) {
	if document == "" {
		return
	}
	if template.Annotations == nil {
		template.Annotations = map[string]string{}
	}
	template.Annotations[pinnedBasesHashAnnotation] = pinnedBasesDigest(document)
	template.Spec.Volumes = append(template.Spec.Volumes, corev1.Volume{
		Name: pinnedBasesVolumeName,
		VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
			LocalObjectReference: corev1.LocalObjectReference{Name: pinnedBasesConfigMapName(agent)},
			Items:                []corev1.KeyToPath{{Key: pinnedBasesKey, Path: pinnedBasesKey}},
		}},
	})
	for i := range template.Spec.Containers {
		if template.Spec.Containers[i].Name != credentialProxyContainerName {
			continue
		}
		template.Spec.Containers[i].VolumeMounts = append(template.Spec.Containers[i].VolumeMounts, corev1.VolumeMount{
			Name: pinnedBasesVolumeName, MountPath: pinnedBasesMountPath, SubPath: pinnedBasesKey, ReadOnly: true,
		})
	}
}
