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
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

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
// Rotation overlaps the keys (platformagent_a2a_keyrotation.go): set the
// rotate annotation on the Secret to a new value, and the verifier lists the
// new key beside the old one before the gateway signs with it, and drops the
// old one once every entry it signed has aged out of the cap bucket
// (a2aCapSigningDrain). Nothing in flight is refused.
//
// Deleting the Secret is the immediate cut, for a key that may be
// compromised. The operator doesn't watch Secrets, so it generates a new key
// on its next pass, up to the resync interval later. The verifier's
// environment changes and it rolls; the gateway's mounted file follows the
// Secret. The seed volume is not optional, so a gateway pod scheduled in that
// window waits on the mount until the new Secret exists. Until both hold the
// new key, an entry signed with one key and checked against the other is
// refused, and so is every entry the old key signed once the verifier has
// rolled.
const (
	// a2aCapSigningSeedKey and a2aCapSigningPubKey are the Secret's data
	// keys: the seed (SC...), and its public half (C...) for a human reading
	// the Secret. Nothing renders from the public entry; the public half is
	// derived from the seed (readA2AClusterKey).
	a2aCapSigningSeedKey = "cap-signing-seed"
	a2aCapSigningPubKey  = "cap-signing-public"

	// a2aCapSigningPreviousPubKey and a2aCapSigningNextPubKey are the
	// public halves of the key a rotation is retiring and the one it has
	// staged (a2aKeyRotation.dataKey names them; these pin the names). The
	// verifier lists whichever is present beside the active key.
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

// a2aCapSigningRotation is the capability-signing key's rotation: the
// verifier reads what the gateway signs.
var a2aCapSigningRotation = a2aKeyRotation{
	key:     a2aCapSigningKeySecret,
	ensure:  (*PlatformAgentReconciler).ensureA2ACapSigningKeySecret,
	readers: []a2aKeyReader{{deployment: a2aVerifierName, container: a2aVerifierContainerName}},
	env:     a2aCapSigningKeysEnvVar,
	drain:   a2aCapSigningDrain,
}

// a2aCapSigningDrain: an entry lives in the cap bucket for the bucket's max
// age, so the previous key can go that long after the gateway stopped
// signing with it. The age is the larger of the operator's bound and the
// bucket's own max_age from the bus's stream report (/jsz), read only once
// the bound has passed: a bucket raised to the bound during the drain keeps
// its entries that long. A bucket with no max age, or whose age can't be
// read, holds the drain, since an entry in it may never age out.
func a2aCapSigningDrain(ctx context.Context, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent, from time.Time) (time.Time, string, error) {
	bound, _, err := r.a2aCapBucketAgeFor(ctx, agent)
	if err != nil {
		// No bound, no drain: hold, never drop on a failed read.
		logf.FromContext(ctx).Info("the cap bucket's age bound can't be read; holding the capability-signing key's drain", "err", err.Error())
		return time.Time{}, "the operator's bound for the cap bucket's age can't be read", nil
	}
	if r.clockNow().Before(from.Add(bound)) {
		return from.Add(bound), "", nil
	}
	streams, err := r.a2aBusStreamState(ctx, agent)
	if err != nil {
		return time.Time{}, "the cap bucket's max age can't be read from the bus's stream report", nil
	}
	bucket, listed := streams["KV_"+a2aCapBucket]
	if !listed {
		return time.Time{}, "the bus's stream report doesn't list the cap bucket", nil
	}
	if bucket.MaxAge <= 0 {
		return time.Time{}, "the cap bucket has no max age, so an entry the old key signed may never age out", nil
	}
	return from.Add(max(bound, bucket.MaxAge)), "", nil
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
