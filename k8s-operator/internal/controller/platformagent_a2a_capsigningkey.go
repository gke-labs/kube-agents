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

import (
	"context"

	"github.com/nats-io/nkeys"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The capability-signing key (#9150). A keypair of its own, generated and
// kept the way the session-signing key is (ensureA2AClusterKeySecret), in a
// Secret named in A2ACredentialSecretNames. The gateway signs each
// capability entry it mints with the seed (a2a/capability/signing.go), and
// the verifier checks a signature against the public half when an entry
// carries one. An unsigned entry is still accepted.
//
// The gateway alone mounts the seed: a file, read-only, with its path in
// A2A_CAP_SIGNING_SEED_FILE, read afresh on every mint. The volume's mode is
// 0400; under the pod's FSGroup the kubelet adds group read, so the file is
// 0440. The verifier gets the public half as a plain value in
// A2A_CAP_SIGNING_PUBLIC_KEYS, with a second public key beside it while the
// Secret holds one (below).
//
// Rotation is by deleting the Secret. The operator doesn't watch Secrets, so
// it generates a new key on its next pass, up to the resync interval later.
// The verifier's environment changes and it rolls; the gateway's mounted
// file follows the Secret. The seed volume is not optional, so a gateway pod
// scheduled in that window waits on the mount until the new Secret exists.
// Until both hold the new key, an entry signed with one key and checked
// against the other is refused, and so is an entry the old key signed once
// the verifier has rolled.
//
// The verifier also lists the public key in the Secret's previous or next
// slot when it holds one (a2aCapSigningKeyList), so a rotation can overlap
// two keys. Nothing writes those slots yet: a later release adds the
// rotation that does, and an operator rolled back to this one from it still
// lists both keys. A Secret whose seed has to be repaired is replaced whole
// (ensureA2AClusterKeySecret), which clears both slots: as with deleting the
// Secret, the new key is then the only one listed.
const (
	// a2aCapSigningSeedKey and a2aCapSigningPubKey are the Secret's data
	// keys: the seed (SC...), and its public half (C...) for a human reading
	// the Secret. Nothing renders from the public entry; the public half is
	// derived from the seed (readA2AClusterKey).
	a2aCapSigningSeedKey = "cap-signing-seed"
	a2aCapSigningPubKey  = "cap-signing-public"

	// a2aCapSigningPreviousPubKey and a2aCapSigningNextPubKey are the
	// public halves of the key a rotation is retiring and the one it has
	// staged. The verifier lists whichever is present beside the active key.
	a2aCapSigningPreviousPubKey = "cap-signing-previous-public"
	a2aCapSigningNextPubKey     = "cap-signing-next-public"

	// a2aCapSigningSeedFileEnvVar is the seed's path on the gateway
	// (gateway.EnvCapSigningSeedFile).
	a2aCapSigningSeedFileEnvVar = "A2A_CAP_SIGNING_SEED_FILE"
	a2aCapSigningSeedVolume     = "cap-signing-seed"
	a2aCapSigningSeedMountPath  = "/var/run/kube-agents/cap-signing"
	a2aCapSigningSeedFile       = "seed"

	// a2aCapSigningKeysEnvVar is the verifier's list of public keys
	// (capability.EnvSigningPublicKeys).
	a2aCapSigningKeysEnvVar = "A2A_CAP_SIGNING_PUBLIC_KEYS" // #nosec G101 -- Environment variable name, not a credential
)

// a2aCapSigningKeySecret is the capability-signing key's Secret.
var a2aCapSigningKeySecret = a2aClusterKeySecret{
	name:      a2aCapSigningKeyName,
	seedKey:   a2aCapSigningSeedKey,
	publicKey: a2aCapSigningPubKey,
	component: "cap-signing-key",
	what:      "capability-signing key",
}

// a2aCapSigningKeyName is the Secret holding the capability-signing key.
func a2aCapSigningKeyName(agent *agentv1alpha1.PlatformAgent) string {
	return agentv1alpha1.A2ACapSigningKeySecretName(agent.Name)
}

// ensureA2ACapSigningKeySecret creates the capability-signing key once and
// then leaves it alone, as ensureA2ASessionSigningKeySecret does.
func (r *PlatformAgentReconciler) ensureA2ACapSigningKeySecret(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*a2aClusterKey, error) {
	return r.ensureA2AClusterKeySecret(ctx, agent, a2aCapSigningKeySecret)
}

// a2aCapSigningSeedVolumeSource is the gateway's volume of the seed alone.
func a2aCapSigningSeedVolumeSource(agent *agentv1alpha1.PlatformAgent) corev1.Volume {
	return corev1.Volume{
		Name: a2aCapSigningSeedVolume,
		VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{
			SecretName:  a2aCapSigningKeyName(agent),
			Items:       []corev1.KeyToPath{{Key: a2aCapSigningSeedKey, Path: a2aCapSigningSeedFile}},
			DefaultMode: ptr.To(int32(0o400)),
		}},
	}
}

// withA2ACapSigningSeed mounts the seed into the gateway container,
// read-only, with its path in the environment, and sets the pod's FSGroup to
// the gateway's user so the file (0440 under the FSGroup) is readable to it.
func withA2ACapSigningSeed(agent *agentv1alpha1.PlatformAgent, spec *corev1.PodSpec, container string) {
	spec.Volumes = append(spec.Volumes, a2aCapSigningSeedVolumeSource(agent))
	if spec.SecurityContext == nil {
		spec.SecurityContext = &corev1.PodSecurityContext{}
	}
	spec.SecurityContext.FSGroup = ptr.To(int64(a2aGatewayUID))
	for i := range spec.Containers {
		c := &spec.Containers[i]
		if c.Name != container {
			continue
		}
		c.Env = append(c.Env, corev1.EnvVar{Name: a2aCapSigningSeedFileEnvVar, Value: a2aCapSigningSeedMountPath + "/" + a2aCapSigningSeedFile})
		c.VolumeMounts = append(c.VolumeMounts, corev1.VolumeMount{Name: a2aCapSigningSeedVolume, MountPath: a2aCapSigningSeedMountPath, ReadOnly: true})
	}
}

// withA2ACapSigningPublicKeys gives the verifier container the public half,
// as a plain value: a reference to its Secret would be a reference to the
// seed. Nothing without a key.
func withA2ACapSigningPublicKeys(spec *corev1.PodSpec, container, public string) {
	if public == "" {
		return
	}
	for i := range spec.Containers {
		if spec.Containers[i].Name == container {
			spec.Containers[i].Env = append(spec.Containers[i].Env, corev1.EnvVar{Name: a2aCapSigningKeysEnvVar, Value: public})
		}
	}
}

// a2aCapSigningKeyList is the verifier's key list: the previous slot's
// public key, the active one, and the next slot's, each when the Secret
// holds a valid one, in that order, so the list is the same string while a
// key is staged and after it is promoted. At most two: with both slots
// filled, which nothing writes, the previous one is kept, since what it
// signed may still be read and the next key signs nothing yet.
func a2aCapSigningKeyList(secret *corev1.Secret, active string) string {
	previous := string(secret.Data[a2aCapSigningPreviousPubKey])
	next := string(secret.Data[a2aCapSigningNextPubKey])
	switch {
	case nkeys.IsValidPublicClusterKey(previous) && previous != active:
		return previous + "," + active
	case nkeys.IsValidPublicClusterKey(next) && next != active:
		return active + "," + next
	}
	return active
}

// a2aCapSigningVerifierKeys ensures the key and returns the verifier's list.
func (r *PlatformAgentReconciler) a2aCapSigningVerifierKeys(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (string, error) {
	active, err := r.ensureA2ACapSigningKeySecret(ctx, agent)
	if err != nil {
		return "", err
	}
	secret := &corev1.Secret{}
	if err := r.a2aReader().Get(ctx, types.NamespacedName{Name: a2aCapSigningKeyName(agent), Namespace: agent.Namespace}, secret); err != nil {
		return "", err
	}
	return a2aCapSigningKeyList(secret, active.Public), nil
}
