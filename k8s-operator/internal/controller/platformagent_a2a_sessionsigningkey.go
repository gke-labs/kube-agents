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

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The session-signing key (#5624, Track 7). A keypair separate from the
// task-signing key, generated and kept the same way
// (ensureA2AClusterKeySecret), in a Secret of its own named in
// A2ACredentialSecretNames. The seed will sign one shape of credential: the
// claims-only credential-proxy credential for a person's own turn on a session
// pod, naming that pod, its UID, the requester and the turn, and expiring
// within the task credential lifetime ceiling (a2aTaskCredentialMaxLifetimeEnv).
// The credential broker trusts the public half for the session role alone,
// and only for that shape (credential_proxy.py, SessionTurnGate).
//
// The A2A gateway mounts the seed: a file, read-only, with its path in
// A2A_SESSION_SIGNING_SEED_FILE, and gets the lifetime ceiling beside it, so
// the credentials it mints (behind A2A_MINT_RUN_CLAIMS) never outlive what the
// broker accepts. The volume's mode is 0400, and with the pod's FSGroup set the
// kubelet adds group read, so the file is 0440. It reads the file afresh on
// every mint.
// The broker gets the public half as a plain value beside the session
// audience, so it renders only where the session role does.
//
// Rotation is by deleting the Secret. The operator doesn't watch Secrets, so
// it generates a new key on its next pass, up to the resync interval later;
// the broker's environment changes and the broker rolls, and the gateway's
// mounted file follows the Secret. The seed volume is not optional, so a
// gateway pod scheduled in that window waits on the mount until the new
// Secret exists. A session credential signed by the old key is refused once
// the broker has rolled; until then it is bounded by the task credential
// lifetime ceiling.
const (
	// a2aSessionSigningSeedKey and a2aSessionSigningPubKey are the Secret's
	// data keys: the seed (SC...), and its public half (C...) for a human
	// reading the Secret. Nothing renders from the public entry; the public
	// half is derived from the seed (readA2AClusterKey).
	a2aSessionSigningSeedKey = "session-signing-seed"
	a2aSessionSigningPubKey  = "session-signing-public"

	// a2aSessionSigningSeedFileEnvVar is the seed's path on the gateway.
	a2aSessionSigningSeedFileEnvVar = "A2A_SESSION_SIGNING_SEED_FILE"
	a2aSessionSigningSeedVolume     = "session-signing-seed"
	a2aSessionSigningSeedMountPath  = "/var/run/kube-agents/session-signing"
	a2aSessionSigningSeedFile       = "seed"

	// credentialProxySessionSigningKeysEnvVar is the broker's trusted
	// session-signing public keys (taskcred.SessionSigningKeysEnv,
	// task_credential.SESSION_SIGNING_KEYS_ENV).
	credentialProxySessionSigningKeysEnvVar = "A2A_SESSION_SIGNING_PUBLIC_KEYS" // #nosec G101 -- Environment variable name, not a credential

	// a2aGatewayUID is the gateway's user, and its FSGroup, so the seed's
	// group read reaches it.
	a2aGatewayUID = 1000
)

// a2aSessionSigningKeySecret is the session-signing key's Secret.
var a2aSessionSigningKeySecret = a2aClusterKeySecret{
	name:      a2aSessionSigningKeyName,
	seedKey:   a2aSessionSigningSeedKey,
	publicKey: a2aSessionSigningPubKey,
	component: "session-signing-key",
	what:      "session-signing key",
}

// a2aSessionSigningKeyName is the Secret holding the session-signing key.
func a2aSessionSigningKeyName(agent *agentv1alpha1.PlatformAgent) string {
	return agentv1alpha1.A2ASessionSigningKeySecretName(agent.Name)
}

// ensureA2ASessionSigningKeySecret creates the session-signing key once and
// then leaves it alone, as ensureA2ATaskSigningKeySecret does.
func (r *PlatformAgentReconciler) ensureA2ASessionSigningKeySecret(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*a2aClusterKey, error) {
	return r.ensureA2AClusterKeySecret(ctx, agent, a2aSessionSigningKeySecret)
}

// a2aSessionSigningSeedVolumeSource is the gateway's volume of the seed alone.
func a2aSessionSigningSeedVolumeSource(agent *agentv1alpha1.PlatformAgent) corev1.Volume {
	return corev1.Volume{
		Name: a2aSessionSigningSeedVolume,
		VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{
			SecretName:  a2aSessionSigningKeyName(agent),
			Items:       []corev1.KeyToPath{{Key: a2aSessionSigningSeedKey, Path: a2aSessionSigningSeedFile}},
			DefaultMode: ptr.To(int32(0o400)),
		}},
	}
}

// withA2ASessionSigningSeed mounts the seed into the gateway container,
// read-only, with its path and the credential lifetime ceiling in the
// environment, and sets the pod's FSGroup to the gateway's user so the file
// (0440 under the FSGroup) is readable to it.
func withA2ASessionSigningSeed(agent *agentv1alpha1.PlatformAgent, spec *corev1.PodSpec, container string) {
	spec.Volumes = append(spec.Volumes, a2aSessionSigningSeedVolumeSource(agent))
	if spec.SecurityContext == nil {
		spec.SecurityContext = &corev1.PodSecurityContext{}
	}
	spec.SecurityContext.FSGroup = ptr.To(int64(a2aGatewayUID))
	for i := range spec.Containers {
		c := &spec.Containers[i]
		if c.Name != container {
			continue
		}
		c.Env = append(c.Env, corev1.EnvVar{Name: a2aSessionSigningSeedFileEnvVar, Value: a2aSessionSigningSeedMountPath + "/" + a2aSessionSigningSeedFile},
			a2aTaskCredentialMaxLifetimeEnv(agent))
		c.VolumeMounts = append(c.VolumeMounts, corev1.VolumeMount{Name: a2aSessionSigningSeedVolume, MountPath: a2aSessionSigningSeedMountPath, ReadOnly: true})
	}
}

// credentialProxySessionSigningEnv is the broker's session-signing public key,
// a plain value: it is the public half, and a reference to its Secret would be
// a reference to the seed. Nothing without a key.
func credentialProxySessionSigningEnv(public string) []corev1.EnvVar {
	if public == "" {
		return nil
	}
	return []corev1.EnvVar{{Name: credentialProxySessionSigningKeysEnvVar, Value: public}}
}
