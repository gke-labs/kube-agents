package controller

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"path"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The profile identity map, in a Secret of the operator's own that both
// proxies mount, rather than in their environment (#8155). The broker
// (credential_proxy.py, ProfileIdentities) and kube-proxy (taskgate,
// FileIdentities) read it from credentialProxyProfileIdentitiesFileEnvVar and
// re-read it when it changes, so a binding reaches them without a roll. The
// operator confirms each replica's loaded map from its report
// (proxy_profile_confirm.go). Only a proxy in rollout fallback, one it can't
// confirm that way, renders the map's hash as
// credentialProxyProfileIdentitiesSHA256EnvVar beside the file's path, so its
// pod template changes exactly when the map does.
const (
	credentialProxyProfileIdentitiesFileEnvVar   = "CREDENTIAL_PROXY_PROFILE_IDENTITIES_FILE"   // #nosec G101 -- Environment variable name, not a credential
	credentialProxyProfileIdentitiesSHA256EnvVar = "CREDENTIAL_PROXY_PROFILE_IDENTITIES_SHA256" // #nosec G101 -- Environment variable name, not a credential

	profileIdentitiesSecretSuffix = "-profile-identities"
	profileIdentitiesKey          = "identities.json"
	profileIdentitiesVolumeName   = "profile-identities"
	profileIdentitiesDir          = "/var/run/secrets/kubeagents/profile-identities"
)

func profileIdentitiesSecretName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + profileIdentitiesSecretSuffix
}

func profileIdentitiesFilePath() string {
	return path.Join(profileIdentitiesDir, profileIdentitiesKey)
}

// profileIdentitiesSHA256 is the hex SHA-256 of the map as the Secret holds
// it: the generation each proxy reports once it has loaded that map.
func profileIdentitiesSHA256(c credentialProxyProfileConfig) string {
	sum := sha256.Sum256([]byte(c.identitiesJSON()))
	return hex.EncodeToString(sum[:])
}

// profileIdentitiesVolume is the Secret's volume, mounted on both proxies
// whether or not a profile is bound, so a first binding changes their
// environment and not their volumes. Optional: a proxy whose pod starts before
// the Secret exists loads no map, admits no worker and picks the file up when
// it appears. mode is each Deployment's own Secret file mode.
func profileIdentitiesVolume(agent *agentv1alpha1.PlatformAgent, mode int32) corev1.Volume {
	return corev1.Volume{
		Name: profileIdentitiesVolumeName,
		VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{
			SecretName:  profileIdentitiesSecretName(agent),
			Items:       []corev1.KeyToPath{{Key: profileIdentitiesKey, Path: profileIdentitiesKey}},
			Optional:    ptr.To(true),
			DefaultMode: ptr.To(mode),
		}},
	}
}

// profileIdentitiesMount mounts the whole volume, never with subPath: a
// subPath mount is not updated when the Secret is.
func profileIdentitiesMount() corev1.VolumeMount {
	return corev1.VolumeMount{Name: profileIdentitiesVolumeName, MountPath: profileIdentitiesDir, ReadOnly: true}
}

// ensureProfileIdentitiesSecret writes c's identity map to the Secret, every
// pass the profile configuration was read: "{}" when no profile is bound.
// Reserved like the variables were: a Secret by that name that the
// PlatformAgent does not control is an error, and an edit to its data is
// overwritten on the next pass. Secrets are not watched, so that pass can be
// as late as the resync. Until then a replica loads the edited map, unless its
// proxy is in rollout fallback: that template names the map's hash, and a
// replica refuses a map with another hash that adds or changes a worker. An
// edit grants nothing new to its author: whoever can write this Secret can
// write the task-signing seed beside it (ensureA2ATaskSigningKeySecret), which
// already signs a task for any profile. A deleted Secret leaves a proxy that
// starts in the meantime with no workers. Written before either proxy is
// applied, so a template that names a new map's hash never runs ahead of the
// file. Returns the proxies in rollout fallback (profileIdentitiesRollout),
// which this pass renders the hash for.
func (r *PlatformAgentReconciler) ensureProfileIdentitiesSecret(ctx context.Context, agent *agentv1alpha1.PlatformAgent, c credentialProxyProfileConfig) (map[string]bool, error) {
	name := profileIdentitiesSecretName(agent)
	data := map[string][]byte{profileIdentitiesKey: []byte(c.identitiesJSON())}
	existing := &corev1.Secret{}
	err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: name}, existing)
	if apierrors.IsNotFound(err) {
		secret := &corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: commonLabels(agent)},
			Type:       corev1.SecretTypeOpaque,
			Data:       data,
		}
		if err := ctrl.SetControllerReference(agent, secret, r.Scheme); err != nil {
			return nil, err
		}
		return nil, r.Create(ctx, secret, client.FieldOwner(fieldOwner))
	}
	if err != nil {
		return nil, fmt.Errorf("failed to get the profile identity Secret %s/%s: %w", agent.Namespace, name, err)
	}
	if !metav1.IsControlledBy(existing, agent) {
		return nil, fmt.Errorf("profile identity Secret %s/%s already exists and is not owned by PlatformAgent %s", agent.Namespace, name, agent.Name)
	}
	rollout := profileIdentitiesRollout(existing)
	if len(existing.Data) == 1 && string(existing.Data[profileIdentitiesKey]) == string(data[profileIdentitiesKey]) {
		return rollout, nil
	}
	existing.Data = data
	pruneProfileIdentitiesRecord(existing, c)
	return rollout, r.Update(ctx, existing, client.FieldOwner(fieldOwner))
}
