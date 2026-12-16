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

// external_mcp_servers.go — the external MCP servers that are on
// (spec.integration.mcpServers).
//
// The broker's code names each server: its host, path, tools and credential
// mode. The declaration gives the two things the code cannot hold: which
// servers are on, with the site of each, and the credential. Both reach the
// stateful broker's pod and no other, as a forge's do (vcs_forges.go): the
// list rides in the broker's policy ConfigMap, and each credential is one key
// of a Secret mounted only there. The exec tier gets neither. It keeps the
// hash of the whole policy ConfigMap, so a change of the list rolls it, as a
// change of the forge configuration does.
//
// An install with no item renders none of it.

import (
	"encoding/json"
	"path"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// externalMCPServersKey is the policy ConfigMap key, and the basename the
	// broker reads it under.
	externalMCPServersKey = "external-mcp-servers.json"
	// externalMCPServersMountPath is the value of externalMCPServersEnv.
	externalMCPServersMountPath = "/etc/credential-proxy/" + externalMCPServersKey
	externalMCPServersEnv       = "EXTERNAL_MCP_SERVERS_CONFIG"
	// externalMCPCredentialsDir holds one directory for each server that is
	// on, named for the server, with the credential in it.
	externalMCPCredentialsDir = "/var/run/kube-agents/external-mcp-credentials" // #nosec G101 -- Mount path, not a credential
	// externalMCPCredentialFileName is the file the one Secret key is
	// projected to, whatever the key's name is.
	externalMCPCredentialFileName = "credential" // #nosec G101 -- File name, not a credential
	// externalMCPCredentialFileMode is owner-read: readable through the pod's
	// fsGroup, as the forge tokens are.
	externalMCPCredentialFileMode = int32(0o400)
	// externalMCPPolicyVolume is the broker's policy ConfigMap volume, which
	// carries the document as one key.
	externalMCPPolicyVolume = "credential-proxy-policy"
)

// brokerExternalMCPServer is one server in the document the broker reads. The
// JSON names are the broker's.
type brokerExternalMCPServer struct {
	Name           string `json:"name"`
	Site           string `json:"site"`
	CredentialFile string `json:"credentialFile"`
}

// brokerExternalMCPServers is the list the declaration hands the broker, or
// nil. An item the closed lists refuse is left out
// (ValidExternalMCPServers), so the broker gets no site the code does not
// name. So is an item whose credentialsRef names a Secret with a name form of
// the operator's Secrets or a forge credential Secret
// (IsExternalMCPReservedSecretName, ExternalMCPCredentialsRefNamesForgeSecret),
// or a key of the shared credentials Secret that the chart or the operator
// uses (IsSharedCredentialsSecretKey), so this list mounts no key of such a
// Secret and no such key.
func brokerExternalMCPServers(agent *agentv1alpha1.PlatformAgent) []brokerExternalMCPServer {
	var servers []brokerExternalMCPServer
	for _, server := range agent.Spec.Integration.ValidExternalMCPServers() {
		servers = append(servers, brokerExternalMCPServer{
			Name:           server.Name,
			Site:           server.Site,
			CredentialFile: path.Join(externalMCPCredentialsDir, server.Name, externalMCPCredentialFileName),
		})
	}
	return servers
}

// externalMCPServersJSON renders the document, or "" when no server is on. No
// error return, for the reason scopedSAPoolJSON gives: the document is
// strings, which json.Marshal cannot fail on.
func externalMCPServersJSON(agent *agentv1alpha1.PlatformAgent) string {
	servers := brokerExternalMCPServers(agent)
	if servers == nil {
		return ""
	}
	document, _ := json.Marshal(struct {
		Servers []brokerExternalMCPServer `json:"servers"`
	}{Servers: servers})
	return string(document)
}

// buildExternalMCPServersEnv points the broker at the document. Unset when no
// server is on, which the broker reads as "none".
func buildExternalMCPServersEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if externalMCPServersJSON(agent) == "" {
		return nil
	}
	return []corev1.EnvVar{{Name: externalMCPServersEnv, Value: externalMCPServersMountPath}}
}

// buildExternalMCPServersVolumeMounts mounts the document and each server's
// credential. The document is a SubPath mount of the policy ConfigMap, as the
// forge configuration is. A credential is a directory mount, not a SubPath:
// kubelet refreshes a Secret volume in place, and a SubPath mount never sees
// an update, so a rotated credential needs no restart.
func buildExternalMCPServersVolumeMounts(agent *agentv1alpha1.PlatformAgent) []corev1.VolumeMount {
	servers := brokerExternalMCPServers(agent)
	if servers == nil {
		return nil
	}
	mounts := []corev1.VolumeMount{{
		Name: externalMCPPolicyVolume, MountPath: externalMCPServersMountPath, SubPath: externalMCPServersKey, ReadOnly: true,
	}}
	for _, server := range servers {
		mounts = append(mounts, corev1.VolumeMount{
			Name:      agentv1alpha1.ExternalMCPCredentialVolumePrefix + server.Name,
			MountPath: path.Join(externalMCPCredentialsDir, server.Name),
			ReadOnly:  true,
		})
	}
	return mounts
}

// buildExternalMCPServersVolumes projects each server's credential out of its
// Secret: only the named key, so nothing else an administrator keeps in the
// Secret reaches the pod. Optional, for the reason a forge token is: a Secret
// that is not there must not keep the broker from starting. The broker reads
// the file on each call and answers a missing file as "no credential", and
// kubelet writes the file once the Secret exists. The operator does not read
// the Secret, so it needs no RBAC on it.
func buildExternalMCPServersVolumes(agent *agentv1alpha1.PlatformAgent) []corev1.Volume {
	var volumes []corev1.Volume
	for _, server := range agent.Spec.Integration.ValidExternalMCPServers() {
		volumes = append(volumes, corev1.Volume{
			Name: agentv1alpha1.ExternalMCPCredentialVolumePrefix + server.Name,
			VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{
				SecretName: server.CredentialsRef.Name,
				Items: []corev1.KeyToPath{{
					Key:  server.CredentialsRef.Key,
					Path: externalMCPCredentialFileName,
				}},
				DefaultMode: ptr.To(externalMCPCredentialFileMode),
				Optional:    ptr.To(true),
			}},
		})
	}
	return volumes
}
