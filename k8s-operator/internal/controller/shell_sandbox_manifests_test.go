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
	"fmt"
	"path"
	"reflect"
	"slices"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// These pin the properties the shell sandbox exists to have, in the order the
// design doc argues for them. They are not coverage for the builders' plumbing:
// a StatefulSet whose replica count or image is wrong announces itself, while a
// StatefulSet that mounts a ServiceAccount token or throws its host keys away on
// a scale-down works perfectly right up until it matters.

func shellSandboxTestAgent() *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}
}

func TestShellSandboxStatefulSetHasNoKubernetesCredential(t *testing.T) {
	sts := buildShellSandboxStatefulSet(shellSandboxTestAgent(), "sandbox-ssh", "", "settings-hash")
	pod := sts.Spec.Template.Spec

	if pod.AutomountServiceAccountToken == nil || *pod.AutomountServiceAccountToken {
		t.Error("the sandbox must not mount a ServiceAccount token: it is the boundary this workload exists to draw")
	}
	// Its own ServiceAccount, never the agent's. The agent's carries
	// iam.gke.io/gcp-service-account, and Workload Identity resolves by pod IP —
	// so borrowing it would hand the shell container a full GSA token from
	// 169.254.169.254 whatever this pod does about token projection.
	agent := shellSandboxTestAgent()
	if pod.ServiceAccountName != shellSandboxName(agent) {
		t.Errorf("the sandbox must run under its own ServiceAccount %q, got %q",
			shellSandboxName(agent), pod.ServiceAccountName)
	}
	if pod.ShareProcessNamespace == nil || *pod.ShareProcessNamespace {
		t.Error("shareProcessNamespace must be explicitly false: /proc/<pid>/{environ,root} routes around the mount namespace that separates the shell from the credential proxy")
	}
	sa := buildShellSandboxServiceAccount(agent)
	if len(sa.Annotations) != 0 {
		t.Errorf("the sandbox ServiceAccount must carry no annotations — iam.gke.io/gcp-service-account there undoes the whole design — got %#v", sa.Annotations)
	}
	if pod.EnableServiceLinks == nil || *pod.EnableServiceLinks {
		t.Error("the sandbox must not get service-link env vars: they hand it a map of the namespace it has no use for")
	}
	// The whole list, by name, rather than a count: every volume here is a way to
	// put bytes into the pod the agent can run arbitrary commands in, so adding one
	// should be a decision someone makes on purpose. Exactly six are allowed —
	// the authorized-keys Secret, the SETTINGS.md ConfigMap, the token the shell
	// presents to the credential runtime, the empty mount over ~/.hermes, the
	// GitOps state ConfigMap, and the kube-proxy public CA certificate. Anything
	// else fails here and gets argued about in review.
	//
	// The third one is a credential, unlike the others, and it is here because
	// the alternative is not "the sandbox holds nothing" but "the sandbox cannot
	// run a command": the broker authenticates its callers at every placement the
	// sandbox exists in. What keeps it from being the thing this test is named
	// after is the audience, asserted below.
	//
	// The fourth carries nothing in either direction — it exists so the path
	// cannot be replaced with a writable directory, which is the one write channel
	// the sandbox has back into the agent pod. See shellSandboxHermesHomePath;
	// that it is empty and read-only is asserted below.
	//
	// The fifth is two repository lists an administrator wrote, read-only, the
	// same ConfigMap the agent container mounts; it is a ConfigMap and not a
	// Secret, which TestShellSandboxReadsTheGitopsStateFromDisk asserts along
	// with the path (#1590).
	allowed := map[string]bool{
		shellSandboxKeysVolume:                 true,
		shellSandboxSettingsVolume:             true,
		shellSandboxCredentialProxyTokenVolume: true,
		shellSandboxHermesHomeVolume:           true,
		gitopsStateVolumeName:                  true,
		kubeProxyCAVolumeName:                  true,
	}
	byName := map[string]corev1.Volume{}
	for _, v := range pod.Volumes {
		if !allowed[v.Name] {
			t.Errorf("unexpected volume %q in the sandbox pod: %#v", v.Name, v.VolumeSource)
		}
		byName[v.Name] = v
	}
	keys, ok := byName[shellSandboxKeysVolume]
	if !ok {
		t.Fatalf("expected the %q volume, got %#v", shellSandboxKeysVolume, pod.Volumes)
	}
	// One Secret, one key from it, and it is a public key.
	secret := keys.Secret
	if secret == nil {
		t.Fatalf("expected the authorized-keys Secret volume, got %#v", keys.VolumeSource)
	}
	if len(secret.Items) != 1 || secret.Items[0].Key != "authorized_keys" {
		t.Errorf("expected only the authorized_keys item from the Secret, got %#v", secret.Items)
	}
	// The kube-proxy CA volume projects only the public ca.crt item from the TLS Secret, never tls.key.
	proxyCA, ok := byName[kubeProxyCAVolumeName]
	if !ok {
		t.Fatalf("expected the %q volume, got %#v", kubeProxyCAVolumeName, pod.Volumes)
	}
	if proxyCA.Secret == nil || proxyCA.Secret.SecretName != kubeProxyTLSSecretName(agent) {
		t.Fatalf("expected %q Secret volume from %q, got %#v", kubeProxyCAVolumeName, kubeProxyTLSSecretName(agent), proxyCA.VolumeSource)
	}
	if len(proxyCA.Secret.Items) != 1 || proxyCA.Secret.Items[0].Key != "ca.crt" {
		t.Errorf("expected only the ca.crt item from the kube-proxy TLS Secret, got %#v", proxyCA.Secret.Items)
	}
	// The other one is a ConfigMap, which is the part that matters: a Secret named
	// here would be a credential arriving by the same route.
	if settings, ok := byName[shellSandboxSettingsVolume]; ok && settings.ConfigMap == nil {
		t.Errorf("expected %q to be a ConfigMap, got %#v", shellSandboxSettingsVolume, settings.VolumeSource)
	}
	// The broker token, and the audience is the whole of why mounting it does not
	// contradict AutomountServiceAccountToken: false above. A token minted for
	// this audience is refused by the Kubernetes API server, so what the shell
	// holds opens the broker and nothing else.
	token, ok := byName[shellSandboxCredentialProxyTokenVolume]
	if !ok {
		t.Fatalf("expected the %q volume, got %#v", shellSandboxCredentialProxyTokenVolume, pod.Volumes)
	}
	if token.Projected == nil || len(token.Projected.Sources) != 1 ||
		token.Projected.Sources[0].ServiceAccountToken == nil {
		t.Fatalf("expected a single projected ServiceAccount token, got %#v", token.VolumeSource)
	}
	projection := token.Projected.Sources[0].ServiceAccountToken
	if projection.Audience != credentialProxyAudience {
		t.Errorf("expected the token to be minted for %q, got %q — an unaudienced token is a Kubernetes API credential",
			credentialProxyAudience, projection.Audience)
	}
	if projection.ExpirationSeconds == nil || *projection.ExpirationSeconds > 3600 {
		t.Errorf("expected an expiry of at most an hour, got %v", projection.ExpirationSeconds)
	}
	// The sync block. An EmptyDir with nothing behind it, mounted read-only:
	// anything else here would be bytes crossing at a path whose whole purpose is
	// that nothing does. Read-only is the half that matters — a writable mount
	// leaves Hermes' file sync copying the sandbox's ~/.hermes back onto the agent
	// pod, which is what shellSandboxHermesHomePath exists to stop.
	block, ok := byName[shellSandboxHermesHomeVolume]
	if !ok {
		t.Fatalf("expected the %q volume, got %#v", shellSandboxHermesHomeVolume, pod.Volumes)
	}
	if block.EmptyDir == nil {
		t.Errorf("expected %q to be an EmptyDir, got %#v", shellSandboxHermesHomeVolume, block.VolumeSource)
	}
	var mount *corev1.VolumeMount
	for i, m := range pod.Containers[0].VolumeMounts {
		if m.Name == shellSandboxHermesHomeVolume {
			mount = &pod.Containers[0].VolumeMounts[i]
		}
	}
	if mount == nil {
		t.Fatalf("expected %q to be mounted, got %#v", shellSandboxHermesHomeVolume, pod.Containers[0].VolumeMounts)
	}
	if mount.MountPath != shellSandboxHermesHomePath {
		t.Errorf("expected the mount at %q, got %q", shellSandboxHermesHomePath, mount.MountPath)
	}
	if !mount.ReadOnly {
		t.Errorf("expected %q to be mounted read-only", shellSandboxHermesHomeVolume)
	}
	// The init container runs as root with CHOWN, so it reaches less than the
	// shell does: the data volume and nothing else.
	for _, init := range pod.InitContainers {
		for _, m := range init.VolumeMounts {
			if m.Name != shellSandboxDataVolume {
				t.Errorf("init container %q mounts %q; it may mount only %q", init.Name, m.Name, shellSandboxDataVolume)
			}
		}
	}
}

// shellSandboxImageTreeTestContainers returns the rendered init container and
// shell container.
func shellSandboxImageTreeTestContainers(t *testing.T) (corev1.Container, corev1.Container) {
	t.Helper()
	pod := buildShellSandboxStatefulSet(shellSandboxTestAgent(), "sandbox-ssh", "http://broker:8080", "settings-hash").Spec.Template.Spec
	if len(pod.InitContainers) != 1 || len(pod.Containers) != 1 {
		t.Fatalf("expected one init container and one container, got %d and %d", len(pod.InitContainers), len(pod.Containers))
	}
	return pod.InitContainers[0], pod.Containers[0]
}

// The trusted side runs the shipped scripts and loads the shipped skills by
// path, so a tree the model can write is a tree it can plant code in. Each one
// has to be a read-only mount of its own, and no writable mount may sit on top
// of it.
func TestShellSandboxImageTreesAreReadOnlyMounts(t *testing.T) {
	_, shell := shellSandboxImageTreeTestContainers(t)
	byPath := map[string]corev1.VolumeMount{}
	for _, m := range shell.VolumeMounts {
		byPath[m.MountPath] = m
	}
	for _, home := range shellSandboxImageTreeHomes {
		for _, tree := range shellSandboxImageTrees {
			subPath := path.Join(home, tree)
			treePath := path.Join(shellSandboxDataPath, subPath)
			m, ok := byPath[treePath]
			if !ok {
				t.Errorf("expected a mount at %s", treePath)
				continue
			}
			if m.Name != shellSandboxDataVolume || m.SubPath != subPath || !m.ReadOnly {
				t.Errorf("expected %s to be a read-only mount of %q with subPath %q, got %#v",
					treePath, shellSandboxDataVolume, subPath, m)
			}
			for _, other := range shell.VolumeMounts {
				if !other.ReadOnly && (other.MountPath == treePath || strings.HasPrefix(other.MountPath, treePath+"/")) {
					t.Errorf("writable mount %#v covers the image tree %s", other, treePath)
				}
			}
		}
	}
}

// rename(2) checks only the dentry it renames, so a read-only tree under a
// renamable directory moves away with it and a writable tree can be made at the
// old path. Every directory between the data root and a tree has to be a mount
// point too. Generic on purpose: a home added to shellSandboxImageTreeHomes
// without its pins fails here.
func TestShellSandboxPinsEveryAncestorOfAnImageTree(t *testing.T) {
	_, shell := shellSandboxImageTreeTestContainers(t)
	byPath := map[string]corev1.VolumeMount{}
	for _, m := range shell.VolumeMounts {
		byPath[m.MountPath] = m
	}
	var trees int
	for _, m := range shell.VolumeMounts {
		if m.Name != shellSandboxDataVolume || !m.ReadOnly {
			continue
		}
		trees++
		for dir := path.Dir(m.MountPath); dir != shellSandboxDataPath; dir = path.Dir(dir) {
			if !strings.HasPrefix(dir, shellSandboxDataPath+"/") {
				t.Fatalf("read-only data mount %s is not under %s", m.MountPath, shellSandboxDataPath)
			}
			pin, ok := byPath[dir]
			wantSubPath := strings.TrimPrefix(dir, shellSandboxDataPath+"/")
			if !ok || pin.Name != shellSandboxDataVolume || pin.SubPath != wantSubPath {
				t.Errorf("%s sits above the read-only mount %s, so it must be a mount of %q with subPath %q; got %#v",
					dir, m.MountPath, shellSandboxDataVolume, wantSubPath, pin)
			}
		}
	}
	if want := len(shellSandboxImageTreeHomes) * len(shellSandboxImageTrees); trees != want {
		t.Errorf("expected %d read-only data mounts, got %d", want, trees)
	}
}

// The subPaths above are resolved when kubelet creates the shell container, so
// the trees have to be staged, root-owned, before that. The init container that
// does it runs as root with CHOWN, and must hold nothing else.
func TestShellSandboxPreparesImageTreesBeforeTheShell(t *testing.T) {
	init, shell := shellSandboxImageTreeTestContainers(t)
	if init.Name != shellSandboxImageTreesInitContainerName {
		t.Errorf("expected the init container %q, got %q", shellSandboxImageTreesInitContainerName, init.Name)
	}
	if init.Image != shell.Image {
		t.Errorf("the init container must stage what the shell's image ships: image %q, shell %q", init.Image, shell.Image)
	}
	if init.Command != nil || !slices.Equal(init.Args, []string{"--prepare-image-trees"}) {
		t.Errorf("expected the image's entrypoint with args [--prepare-image-trees], got command %v args %v", init.Command, init.Args)
	}
	if len(init.VolumeMounts) != 1 {
		t.Fatalf("expected the data volume and nothing else, got %#v", init.VolumeMounts)
	}
	if m := init.VolumeMounts[0]; m.Name != shellSandboxDataVolume || m.MountPath != shellSandboxDataPath || m.SubPath != "" || m.ReadOnly {
		t.Errorf("expected %q writable at %s with no subPath, got %#v", shellSandboxDataVolume, shellSandboxDataPath, m)
	}
	for _, e := range init.Env {
		if e.Name != shellSandboxHomeRootsEnvVar {
			t.Errorf("the init container needs only %s, got %s", shellSandboxHomeRootsEnvVar, e.Name)
		}
	}
	if len(init.EnvFrom) != 0 {
		t.Errorf("the init container must take no env from a Secret or ConfigMap, got %#v", init.EnvFrom)
	}
	sc := init.SecurityContext
	if sc == nil || sc.Capabilities == nil {
		t.Fatal("expected a securityContext with capabilities on the init container")
	}
	if !slices.Equal(sc.Capabilities.Drop, []corev1.Capability{"ALL"}) {
		t.Errorf("expected drop [ALL], got %v", sc.Capabilities.Drop)
	}
	added := slices.Clone(sc.Capabilities.Add)
	slices.Sort(added)
	if !slices.Equal(added, []corev1.Capability{"CHOWN", "DAC_OVERRIDE", "FOWNER"}) {
		t.Errorf("expected add [CHOWN DAC_OVERRIDE FOWNER], got %v", sc.Capabilities.Add)
	}
	if sc.ReadOnlyRootFilesystem == nil || !*sc.ReadOnlyRootFilesystem {
		t.Error("the prepare mode writes nothing outside the data volume, so the root filesystem must be read-only")
	}
	if sc.AllowPrivilegeEscalation == nil || *sc.AllowPrivilegeEscalation {
		t.Error("expected allowPrivilegeEscalation: false")
	}
	if sc.SeccompProfile == nil || sc.SeccompProfile.Type != corev1.SeccompProfileTypeRuntimeDefault {
		t.Errorf("expected the RuntimeDefault seccomp profile, got %+v", sc.SeccompProfile)
	}
	// Mirrors the shell: neither sets a uid, so both run as the image's root.
	if sc.RunAsUser != nil || sc.RunAsNonRoot != nil {
		t.Errorf("the entrypoint needs root to chown; got runAsUser %v runAsNonRoot %v", sc.RunAsUser, sc.RunAsNonRoot)
	}
	if init.Resources.Requests == nil || init.Resources.Limits == nil {
		t.Fatal("expected both resource requests and limits: the baseline quota rejects a pod that omits either")
	}
	for _, name := range []corev1.ResourceName{corev1.ResourceCPU, corev1.ResourceMemory} {
		initRequest, shellRequest := init.Resources.Requests[name], shell.Resources.Requests[name]
		if initRequest.Cmp(shellRequest) >= 0 {
			t.Errorf("the init container's %s request %s must stay below the shell's %s, or the chart footprint undercounts",
				name, initRequest.String(), shellRequest.String())
		}
	}
}

// The mounts and the entrypoint's gate are two expressions of one list, and the
// entrypoint reads its half from these variables.
func TestShellSandboxImageTreeEnvAgrees(t *testing.T) {
	init, shell := shellSandboxImageTreeTestContainers(t)
	envOf := func(c corev1.Container) map[string]string {
		out := map[string]string{}
		for _, e := range c.Env {
			out[e.Name] = e.Value
		}
		return out
	}
	initEnv, shellEnv := envOf(init), envOf(shell)
	if got := shellEnv["SANDBOX_IMAGE_TREES"]; got != "read-only-mounts" {
		t.Errorf("expected SANDBOX_IMAGE_TREES=read-only-mounts on the shell, got %q", got)
	}
	if _, ok := initEnv["SANDBOX_IMAGE_TREES"]; ok {
		t.Error("SANDBOX_IMAGE_TREES selects the shell's gate; the init container has no use for it")
	}
	if !slices.Equal(shellSandboxImageTreeHomes, []string{"", "profiles/platform"}) {
		t.Errorf("the entrypoint's SANDBOX_HOME_ROOTS default is \". profiles/platform\"; homes are %q", shellSandboxImageTreeHomes)
	}
	for name, env := range map[string]map[string]string{"init": initEnv, "shell": shellEnv} {
		if got := env["SANDBOX_HOME_ROOTS"]; got != ". profiles/platform" {
			t.Errorf("expected SANDBOX_HOME_ROOTS=%q on the %s container, got %q", ". profiles/platform", name, got)
		}
	}
}

func TestShellSandboxPresentsATokenTheBrokerWillAccept(t *testing.T) {
	// The sandbox is where every credentialed command runs, and the broker
	// authenticates its callers whenever it is off the agent's pod — which the
	// sandbox being on already guarantees. Three things have to line up or every
	// wrapper gets a 401 from a listener it can reach: the token is projected, the
	// shell is told where to read it, and the broker's allowlist names the
	// identity that minted it. They live in three files, so assert them together.
	agent := shellSandboxAgent(true)
	url := "http://test-agent-credential-proxy:8765"
	sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", url, "settings-hash")

	shell := sts.Spec.Template.Spec.Containers[0]
	var tokenFile string
	for _, env := range shell.Env {
		if env.Name == "CREDENTIAL_PROXY_TOKEN_FILE" {
			tokenFile = env.Value
		}
	}
	want := credentialProxyTokenMountPath + "/token"
	if tokenFile != want {
		t.Errorf("expected the shell to read its token from %q, got %q", want, tokenFile)
	}

	var mounted bool
	for _, mount := range shell.VolumeMounts {
		if mount.Name == shellSandboxCredentialProxyTokenVolume {
			mounted = true
			if mount.MountPath != credentialProxyTokenMountPath {
				t.Errorf("expected the token at %q, got %q", credentialProxyTokenMountPath, mount.MountPath)
			}
			if !mount.ReadOnly {
				t.Error("the token mount must be read-only")
			}
		}
	}
	if !mounted {
		t.Errorf("the shell container mounts no token, so the path in its env names nothing: %#v", shell.VolumeMounts)
	}

	// Readable by the login the model's commands run as. The agent pod projects
	// the same token 0400 and gets away with it; here 0400 would leave the file
	// unreadable by uid 1000 and the failure would look like a broker problem.
	for _, volume := range sts.Spec.Template.Spec.Volumes {
		if volume.Name != shellSandboxCredentialProxyTokenVolume {
			continue
		}
		if volume.Projected == nil || volume.Projected.DefaultMode == nil ||
			*volume.Projected.DefaultMode&0044 == 0 {
			t.Errorf("expected a mode uid %d can read, got %#v", shellSandboxUID, volume.Projected)
		}
	}

	callers := allowedBrokerCallers(agent, allBrokerCallersOwned)
	sandboxCaller := "system:serviceaccount:" + agent.Namespace + ":" + shellSandboxServiceAccountName(agent)
	if !strings.Contains(callers, sandboxCaller) {
		t.Errorf("the broker must serve the sandbox's identity %q, got %q", sandboxCaller, callers)
	}
	// And the gateway's: its chat relays and watchers call the same listener.
	// Matched as a whole entry, not a substring: the gateway's name extends
	// the broker's, and the broker's own is not a caller.
	entries := strings.Split(callers, ",")
	gatewayCaller := "system:serviceaccount:" + agent.Namespace + ":" + gatewayServiceAccountName(agent)
	if !slices.Contains(entries, gatewayCaller) {
		t.Errorf("the broker must serve the gateway's identity %q, got %q", gatewayCaller, callers)
	}
	brokerSelf := "system:serviceaccount:" + agent.Namespace + ":" + agentServiceAccountName(agent)
	if slices.Contains(entries, brokerSelf) {
		t.Errorf("the broker's own identity %q is not a caller, got %q", brokerSelf, callers)
	}
}

func TestShellSandboxRetainsItsVolumesOnDeleteAndScale(t *testing.T) {
	// Hermes connects with StrictHostKeyChecking=accept-new and the host keys
	// live on this volume, so a reclaimed claim is not a lost cache — it is every
	// subsequent command failing until known_hosts is edited by hand.
	sts := buildShellSandboxStatefulSet(shellSandboxTestAgent(), "sandbox-ssh", "", "settings-hash")
	policy := sts.Spec.PersistentVolumeClaimRetentionPolicy
	if policy == nil {
		t.Fatal("expected an explicit PersistentVolumeClaimRetentionPolicy; the default is Retain today and is not guaranteed to stay so")
	}
	if policy.WhenDeleted != appsv1.RetainPersistentVolumeClaimRetentionPolicyType {
		t.Errorf("expected WhenDeleted=Retain, got %s", policy.WhenDeleted)
	}
	if policy.WhenScaled != appsv1.RetainPersistentVolumeClaimRetentionPolicyType {
		t.Errorf("expected WhenScaled=Retain, got %s", policy.WhenScaled)
	}
	claims := map[string]bool{}
	for _, c := range sts.Spec.VolumeClaimTemplates {
		claims[c.Name] = true
	}
	// Two, and the split is the point: the host keys must not sit on the volume
	// whose mount point uid 1000 owns. See shellSandboxSshdPath.
	if len(claims) != 2 || !claims[shellSandboxDataVolume] || !claims[shellSandboxSshdVolume] {
		t.Fatalf("expected %q and %q volumeClaimTemplates, got %#v",
			shellSandboxDataVolume, shellSandboxSshdVolume, sts.Spec.VolumeClaimTemplates)
	}
}

// The skills that end in a pull request or a ledger issue run in this pod, and
// gitops_workspace._read_state_key reads the managed-repository list from
// GITOPS_STATE_PATH (default /etc/gitops/managed_repos) when the file is there
// and otherwise runs `kubectl get configmap` with the shell's ambient context.
// Without this mount every prepare in the sandbox took the fallback, and in a
// fleet task the ambient context is usually a fleet cluster with no
// kubeagents-system namespace (#1590). The mount has to be the agent
// container's, at the agent container's path, because no environment variable
// set on this container reaches an ssh session: deploy/sandbox/entrypoint.sh
// forwards an allowlist, and GITOPS_STATE_PATH is deliberately not on it.
func TestShellSandboxReadsTheGitopsStateFromDisk(t *testing.T) {
	agent := shellSandboxTestAgent()
	sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash")
	pod := sts.Spec.Template.Spec

	var volume *corev1.Volume
	for i := range pod.Volumes {
		if pod.Volumes[i].Name == gitopsStateVolumeName {
			volume = &pod.Volumes[i]
		}
	}
	if volume == nil {
		t.Fatalf("expected the %q volume, got %#v", gitopsStateVolumeName, pod.Volumes)
	}
	// A ConfigMap, never a Secret: this is the one volume shared with the agent
	// container, and what makes sharing it safe is that it carries nothing but
	// repository names. Built by the same function the agent and broker pods
	// use, so the three cannot name different ConfigMaps.
	if volume.ConfigMap == nil {
		t.Fatalf("expected %q to be a ConfigMap volume, got %#v", gitopsStateVolumeName, volume.VolumeSource)
	}
	if want := agent.Name + "-gitops-state"; volume.ConfigMap.Name != want {
		t.Errorf("expected the %q ConfigMap, got %q", want, volume.ConfigMap.Name)
	}
	if volume.ConfigMap.Optional != nil && *volume.ConfigMap.Optional {
		t.Error("the state ConfigMap is reconciled before this StatefulSet, as it is before the agent's Deployment; optional here would turn a missing ConfigMap into an empty repository list instead of a pod that waits for it")
	}

	var mount *corev1.VolumeMount
	for i, m := range pod.Containers[0].VolumeMounts {
		if m.Name == gitopsStateVolumeName {
			mount = &pod.Containers[0].VolumeMounts[i]
		}
	}
	if mount == nil {
		t.Fatalf("expected %q to be mounted in the shell container, got %#v", gitopsStateVolumeName, pod.Containers[0].VolumeMounts)
	}
	// The path is the contract with gitops_workspace.py's default, since no
	// variable crosses sshd to override it; the agent container's mount is the
	// same path, so the two pods read the same file by the same name.
	if mount.MountPath != gitopsStateDir {
		t.Errorf("expected the state mounted at %q (gitops_workspace.py's default parent), got %q", gitopsStateDir, mount.MountPath)
	}
	if !mount.ReadOnly {
		t.Errorf("expected %q to be mounted read-only: the shell registers nothing", gitopsStateVolumeName)
	}
	if mount.SubPath != "" {
		t.Errorf("expected a directory mount, got subPath %q: a subPath mount does not receive ConfigMap updates", mount.SubPath)
	}
	// Whatever the agent container mounts for this volume, the sandbox mounts the
	// same way -- the reader is the same script in both pods.
	for _, m := range buildDefaultVolumeMounts(defaultAgentHome) {
		if m.Name != gitopsStateVolumeName {
			continue
		}
		if m.MountPath != mount.MountPath || m.ReadOnly != mount.ReadOnly || m.SubPath != mount.SubPath {
			t.Errorf("the sandbox's mount %#v differs from the agent container's %#v", *mount, m)
		}
	}
}

func TestShellSandboxMountsMatchTheImage(t *testing.T) {
	// deploy/sandbox/entrypoint.sh reads both paths and exits if either is wrong.
	// The failure is loud, but it is loud in a pod's logs rather than in CI.
	sts := buildShellSandboxStatefulSet(shellSandboxTestAgent(), "sandbox-ssh", "", "settings-hash")
	containers := sts.Spec.Template.Spec.Containers
	if len(containers) != 1 {
		t.Fatalf("expected a single container, got %d", len(containers))
	}
	// Whole-volume mounts only: the data volume also appears as the image-tree
	// subPath mounts, which TestShellSandboxImageTreesAreReadOnlyMounts covers.
	mounts := map[string]corev1.VolumeMount{}
	for _, m := range containers[0].VolumeMounts {
		if m.SubPath == "" {
			mounts[m.Name] = m
		}
	}
	if got := mounts[shellSandboxKeysVolume]; got.MountPath != shellSandboxKeysPath || !got.ReadOnly {
		t.Errorf("expected %s mounted read-only at %s, got %#v", shellSandboxKeysVolume, shellSandboxKeysPath, got)
	}
	if got := mounts[shellSandboxDataVolume]; got.MountPath != shellSandboxDataPath {
		t.Errorf("expected %s mounted at %s, got %#v", shellSandboxDataVolume, shellSandboxDataPath, got)
	}
	if got := mounts[shellSandboxSshdVolume]; got.MountPath != shellSandboxSshdPath {
		t.Errorf("expected %s mounted at %s, got %#v", shellSandboxSshdVolume, shellSandboxSshdPath, got)
	}
	// A regression guard with a security consequence rather than a cosmetic one:
	// nested under the data path, the host keys are back on a volume the model
	// can rename entries in, and the pinned host key stops meaning anything.
	if strings.HasPrefix(shellSandboxSshdPath, shellSandboxDataPath+"/") {
		t.Errorf("the sshd state path %s is inside the model's data path %s", shellSandboxSshdPath, shellSandboxDataPath)
	}
	if containers[0].Command != nil || containers[0].Args != nil {
		t.Error("the image's entrypoint owns startup; a command or args here bypasses the volume-dependent setup")
	}
	// The baseline quota in kubeagents-system rejects a pod that omits either,
	// and the rejection surfaces as a StatefulSet that never creates a pod.
	if containers[0].Resources.Requests == nil || containers[0].Resources.Limits == nil {
		t.Error("expected both resource requests and limits")
	}
}

func TestShellSandboxGetsTheSameSettingsFileAsTheAgent(t *testing.T) {
	// Six skills read SETTINGS.md by path, and reading a file is a shell tool now.
	// The image cannot carry it — the content is per-install, rendered from the CR
	// — so it is the one part of the delivery set that arrives as a mount. Everything
	// else is baked at /opt/defaults and synced by deploy/sandbox/entrypoint.sh.
	agent := shellSandboxTestAgent()
	sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash")

	var mount *corev1.VolumeMount
	for i, m := range sts.Spec.Template.Spec.Containers[0].VolumeMounts {
		if m.Name == shellSandboxSettingsVolume {
			mount = &sts.Spec.Template.Spec.Containers[0].VolumeMounts[i]
		}
	}
	if mount == nil {
		t.Fatalf("expected a %s mount on the sandbox container", shellSandboxSettingsVolume)
	}
	// The path the skills name, and subPath so the ConfigMap lands as one file
	// rather than replacing the data volume's whole directory.
	if want := shellSandboxDataPath + "/" + settingsFileName; mount.MountPath != want {
		t.Errorf("expected SETTINGS.md at %s, got %s", want, mount.MountPath)
	}
	if mount.SubPath != settingsFileName {
		t.Errorf("expected subPath %s, got %q — a directory mount here hides the synced tree", settingsFileName, mount.SubPath)
	}
	if !mount.ReadOnly {
		t.Error("expected the settings mount to be read-only")
	}

	var vol *corev1.Volume
	for i, v := range sts.Spec.Template.Spec.Volumes {
		if v.Name == shellSandboxSettingsVolume {
			vol = &sts.Spec.Template.Spec.Volumes[i]
		}
	}
	if vol == nil || vol.ConfigMap == nil {
		t.Fatalf("expected a ConfigMap volume named %s, got %#v", shellSandboxSettingsVolume, vol)
	}
	// The same object the agent container mounts, so the two sides cannot disagree
	// about what the install's scope is.
	if vol.ConfigMap.Name != settingsConfigMapName(agent) {
		t.Errorf("expected the agent's settings ConfigMap %q, got %q", settingsConfigMapName(agent), vol.ConfigMap.Name)
	}
	if vol.ConfigMap.Name != buildSettingsConfigMap(agent).Name {
		t.Errorf("the sandbox mounts %q but the reconciler writes %q", vol.ConfigMap.Name, buildSettingsConfigMap(agent).Name)
	}
	// Optional, unlike the agent container's copy. The reconciler writes the
	// ConfigMap before the StatefulSet, but they are separate objects: a sandbox
	// that will not start because one is briefly missing takes the whole shell down,
	// while a skill reading an absent SETTINGS.md fails on its own terms.
	if vol.ConfigMap.Optional == nil || !*vol.ConfigMap.Optional {
		t.Error("expected the settings ConfigMap to be optional for the sandbox")
	}
}

func TestShellSandboxRollsWhenSettingsChange(t *testing.T) {
	// A subPath mount is resolved once at pod start, so a ConfigMap edit alone does
	// not reach a running sandbox. The agent's Deployment carries the same hash
	// annotation for the same reason; without it here, editing the CR's scope rolls
	// the agent onto the new SETTINGS.md and leaves the sandbox — where the shell
	// actually reads it — serving the old one indefinitely.
	agent := shellSandboxTestAgent()
	const key = "kubeagents.x-k8s.io/settings-config-hash"

	first := buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "hash-one")
	if got := first.Spec.Template.Annotations[key]; got != "hash-one" {
		t.Fatalf("expected %s=hash-one on the pod template, got %q", key, got)
	}
	second := buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "hash-two")
	if first.Spec.Template.Annotations[key] == second.Spec.Template.Annotations[key] {
		t.Error("a different settings hash must change the pod template, or nothing restarts")
	}
}

func TestShellSandboxCredentialProxyURLIsOptional(t *testing.T) {
	// Empty is the state until #737 Part C, and it has to be a working state: the
	// entrypoint warns and starts, so file and code-execution tools function while
	// the credentialed wrappers report that they are unconfigured.
	withoutURL := buildShellSandboxStatefulSet(shellSandboxTestAgent(), "sandbox-ssh", "", "settings-hash")
	for _, env := range withoutURL.Spec.Template.Spec.Containers[0].Env {
		if env.Name == "CREDENTIAL_PROXY_URL" {
			t.Errorf("expected no CREDENTIAL_PROXY_URL when none was resolved, got %q", env.Value)
		}
	}

	withURL := buildShellSandboxStatefulSet(shellSandboxTestAgent(), "sandbox-ssh", "http://test-agent-credential-proxy:8765", "settings-hash")
	var found string
	for _, env := range withURL.Spec.Template.Spec.Containers[0].Env {
		if env.Name == "CREDENTIAL_PROXY_URL" {
			found = env.Value
		}
	}
	if found != "http://test-agent-credential-proxy:8765" {
		t.Errorf("expected the resolved credential proxy URL in the pod env, got %q", found)
	}
}

// The collectors cannot see the scope snapshot from this pod, so the operator
// tells them whether a boundary exists at all: with one, a run without the
// fleet_scope tool's flags refuses to list rather than sweeping every project
// the identity can see.
func TestShellSandboxScopeDeclaredEnv(t *testing.T) {
	read := func(agent *agentv1alpha1.PlatformAgent) string {
		sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash")
		for _, env := range sts.Spec.Template.Spec.Containers[0].Env {
			if env.Name == envScopeDeclared {
				return env.Value
			}
		}
		t.Fatalf("%s is not set on the sandbox container; the collectors read it", envScopeDeclared)
		return ""
	}
	if got := read(shellSandboxTestAgent()); got != "false" {
		t.Errorf("%s = %q without a scope block, want false", envScopeDeclared, got)
	}
	declared := shellSandboxTestAgent()
	declared.Spec.Scope = &agentv1alpha1.ScopeSpec{}
	if got := read(declared); got != "true" {
		t.Errorf("%s = %q with a present, empty scope block (the host-only boundary), want true", envScopeDeclared, got)
	}
}

// The earned-autonomy switches reach the sandbox pod only when
// spec.deployment.env carries them, as one of each switch's known values:
// anything else, a quoted literal included, arrives as "off", and a valueFrom
// does not arrive at all.
func TestShellSandboxAutonomySwitchEnv(t *testing.T) {
	read := func(agent *agentv1alpha1.PlatformAgent, name string) (string, bool) {
		sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash")
		for _, env := range sts.Spec.Template.Spec.Containers[0].Env {
			if env.Name == name {
				return env.Value, true
			}
		}
		return "", false
	}
	for _, name := range []string{envPostMergeCheck, envAutomerge, envDial} {
		if _, ok := read(shellSandboxTestAgent(), name); ok {
			t.Errorf("%s is set on the sandbox container with no spec.deployment.env entry; the entrypoint writes off for it", name)
		}
	}
	cases := []struct{ name, value, want string }{
		{envPostMergeCheck, "silent", "silent"},
		{envPostMergeCheck, " REPORT ", "report"},
		{envPostMergeCheck, "on", "off"},
		{envAutomerge, "practice", "practice"},
		{envAutomerge, "on", "on"},
		{envAutomerge, "\"on\"", "off"},
		{envDial, "On", "on"},
		{envDial, "true", "off"},
		{envDial, "", "off"},
	}
	for _, c := range cases {
		agent := shellSandboxTestAgent()
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{Name: c.name, Value: c.value}}}
		if got, ok := read(agent, c.name); !ok || got != c.want {
			t.Errorf("%s = %q, %v for the CR value %q; want %q", c.name, got, ok, c.value, c.want)
		}
	}
	// Named twice, the last literal wins, as it would in a container's env.
	twice := shellSandboxTestAgent()
	twice.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
		{Name: envAutomerge, Value: "on"},
		{Name: envAutomerge, Value: "off"},
	}}
	if got, ok := read(twice, envAutomerge); !ok || got != "off" {
		t.Errorf("%s = %q, %v when set to on and then off; want the last, off", envAutomerge, got, ok)
	}
	fromSecret := shellSandboxTestAgent()
	fromSecret.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{
		Name:      envAutomerge,
		ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{Key: "k"}},
	}}}
	if _, ok := read(fromSecret, envAutomerge); ok {
		t.Errorf("%s with a valueFrom reached the sandbox container: only a literal value may", envAutomerge)
	}
}

// The audits' auto-promotion switch reaches the sandbox pod only when
// spec.deployment.env carries it, and with the value given: finish runs here,
// and an operator who set it on the agent would otherwise have set it on a
// container that never reads it (#3439).
func TestShellSandboxAuditAutoPromoteEnv(t *testing.T) {
	read := func(agent *agentv1alpha1.PlatformAgent) (string, bool) {
		sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash")
		for _, env := range sts.Spec.Template.Spec.Containers[0].Env {
			if env.Name == envAuditAutoPromote {
				return env.Value, true
			}
		}
		return "", false
	}
	if _, ok := read(shellSandboxTestAgent()); ok {
		t.Errorf("%s is set on the sandbox container with no spec.deployment.env entry; unset means the sweep's default", envAuditAutoPromote)
	}
	off := shellSandboxTestAgent()
	off.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
		{Name: "OTEL_SDK_DISABLED", Value: "true"},
		{Name: envAuditAutoPromote, Value: "false"},
	}}
	got, ok := read(off)
	if !ok || got != "false" {
		t.Errorf("%s = %q, %v with spec.deployment.env setting it to false; want false, true", envAuditAutoPromote, got, ok)
	}
	// The pod carries the operator's two words, never the CR's bytes: a quoted
	// or backslashed literal would stop the sandbox entrypoint before sshd.
	for value, want := range map[string]string{" FALSE ": "false", "true": "true", "\"false\"": "true", "off": "true"} {
		odd := shellSandboxTestAgent()
		odd.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{Name: envAuditAutoPromote, Value: value}}}
		if got, ok := read(odd); !ok || got != want {
			t.Errorf("%s = %q, %v for the CR value %q; want %q", envAuditAutoPromote, got, ok, value, want)
		}
	}
	fromSecret := shellSandboxTestAgent()
	fromSecret.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{
		Name:      envAuditAutoPromote,
		ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{Key: "k"}},
	}}}
	if _, ok := read(fromSecret); ok {
		t.Errorf("%s with a valueFrom reached the sandbox container: only a literal value may", envAuditAutoPromote)
	}
	if _, other := func() (string, bool) {
		sts := buildShellSandboxStatefulSet(off, "sandbox-ssh", "", "settings-hash")
		for _, env := range sts.Spec.Template.Spec.Containers[0].Env {
			if env.Name == "OTEL_SDK_DISABLED" {
				return env.Value, true
			}
		}
		return "", false
	}(); other {
		t.Error("OTEL_SDK_DISABLED reached the sandbox container: only the named switch is forwarded from spec.deployment.env")
	}
}

// The attribution switch reaches the sandbox pod the same way as the audits'
// switch: only from a literal spec.deployment.env entry, as the operator's two
// words, because submit_suggestion.py runs here.
func TestShellSandboxGitopsAttributionEnv(t *testing.T) {
	read := func(agent *agentv1alpha1.PlatformAgent) (string, bool) {
		sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash")
		for _, env := range sts.Spec.Template.Spec.Containers[0].Env {
			if env.Name == envGitopsAttribution {
				return env.Value, true
			}
		}
		return "", false
	}
	if _, ok := read(shellSandboxTestAgent()); ok {
		t.Errorf("%s is set on the sandbox container with no spec.deployment.env entry; unset means on", envGitopsAttribution)
	}
	for value, want := range map[string]string{"false": "false", " FALSE ": "false", "true": "true", "off": "true"} {
		agent := shellSandboxTestAgent()
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{
			{Name: envAuditAutoPromote, Value: "false"},
			{Name: envGitopsAttribution, Value: value},
		}}
		if got, ok := read(agent); !ok || got != want {
			t.Errorf("%s = %q, %v for the CR value %q; want %q", envGitopsAttribution, got, ok, value, want)
		}
	}
	fromSecret := shellSandboxTestAgent()
	fromSecret.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{
		Name:      envGitopsAttribution,
		ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{Key: "k"}},
	}}}
	if _, ok := read(fromSecret); ok {
		t.Errorf("%s with a valueFrom reached the sandbox container: only a literal value may", envGitopsAttribution)
	}
}

func TestShellSandboxHostContextAndGKEEnv(t *testing.T) {
	agent := shellSandboxTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ProjectID:   "test-project",
		Location:    "us-central1-c",
		ClusterName: "test-cluster",
	}

	sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash")
	envMap := make(map[string]string)
	for _, env := range sts.Spec.Template.Spec.Containers[0].Env {
		envMap[env.Name] = env.Value
	}

	if got := envMap["GKE_PROJECT_ID"]; got != "test-project" {
		t.Errorf("GKE_PROJECT_ID = %q, want test-project", got)
	}
	if got := envMap["GKE_CLUSTER_NAME"]; got != "test-cluster" {
		t.Errorf("GKE_CLUSTER_NAME = %q, want test-cluster", got)
	}
	if got := envMap["GKE_LOCATION"]; got != "us-central1-c" {
		t.Errorf("GKE_LOCATION = %q, want us-central1-c", got)
	}
	if got := envMap["KUBE_CONTEXT_NAME"]; got != "gke_test-project_us-central1-c_test-cluster" {
		t.Errorf("KUBE_CONTEXT_NAME = %q, want gke_test-project_us-central1-c_test-cluster", got)
	}
}

func TestShellSandboxServiceIsHeadlessAndPublishesTheStableName(t *testing.T) {
	agent := shellSandboxTestAgent()
	svc := buildShellSandboxService(agent)

	if svc.Spec.ClusterIP != corev1.ClusterIPNone {
		t.Errorf("the governing Service must be headless or the per-pod DNS record does not exist, got %q", svc.Spec.ClusterIP)
	}
	if !svc.Spec.PublishNotReadyAddresses {
		t.Error("expected PublishNotReadyAddresses: the pod is addressable while sshd generates host keys on a first start")
	}
	if svc.Name != buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash").Spec.ServiceName {
		t.Errorf("the StatefulSet's serviceName must be this Service, got %q vs %q",
			buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash").Spec.ServiceName, svc.Name)
	}
	// The host Hermes dials has to be resolvable by this Service, which means
	// <pod>.<service>.<namespace>.svc and nothing else.
	host := shellSandboxHost(agent)
	if want := "test-agent-shell-0.test-agent-shell.test-ns.svc.cluster.local"; host != want {
		t.Errorf("expected %q, got %q", want, host)
	}
	if !strings.Contains(host, "."+svc.Name+".") {
		t.Errorf("host %q does not route through Service %q", host, svc.Name)
	}
}

func TestShellSandboxNetworkPolicyDeniesByDefault(t *testing.T) {
	np := buildShellSandboxNetworkPolicy(shellSandboxTestAgent(), nil)

	types := map[networkingv1.PolicyType]bool{}
	for _, t := range np.Spec.PolicyTypes {
		types[t] = true
	}
	if !types[networkingv1.PolicyTypeIngress] || !types[networkingv1.PolicyTypeEgress] {
		t.Fatalf("both policy types must be named or the unnamed direction is unrestricted, got %v", np.Spec.PolicyTypes)
	}

	// Ingress: the agent pod, on sshd's port, and nothing else. A rule with an
	// empty From or empty Ports is an open door that looks like a closed one.
	if len(np.Spec.Ingress) != 1 {
		t.Fatalf("expected exactly one ingress rule, got %d", len(np.Spec.Ingress))
	}
	in := np.Spec.Ingress[0]
	if len(in.From) != 1 || in.From[0].PodSelector == nil ||
		in.From[0].PodSelector.MatchLabels["app"] != "test-agent-gateway" {
		t.Errorf("expected ingress only from the gateway pod, got %#v", in.From)
	}
	if len(in.Ports) != 1 || in.Ports[0].Port.IntValue() != shellSandboxPort {
		t.Errorf("expected ingress only on %d, got %#v", shellSandboxPort, in.Ports)
	}

	// Egress: DNS, the credential proxy, and the Kubernetes API proxy.
	if len(np.Spec.Egress) != 3 {
		t.Fatalf("expected exactly three egress rules (DNS, credential proxy, kube proxy), got %d", len(np.Spec.Egress))
	}
	for i, rule := range np.Spec.Egress {
		if len(rule.To) == 0 {
			t.Errorf("egress rule %d has no peers, which permits egress to everywhere", i)
		}
		if len(rule.Ports) == 0 {
			t.Errorf("egress rule %d has no ports, which permits every port on its peers", i)
		}
	}
	proxy := np.Spec.Egress[1]
	if proxy.Ports[0].Port.IntValue() != credentialProxyPort {
		t.Errorf("expected the credential proxy port %d, got %#v", credentialProxyPort, proxy.Ports[0].Port)
	}
	kubeProxy := np.Spec.Egress[2]
	if kubeProxy.Ports[0].Port.IntValue() != int(kubeProxyPort) {
		t.Errorf("expected the kube proxy port %d, got %#v", kubeProxyPort, kubeProxy.Ports[0].Port)
	}
}

func TestShellSandboxDNSEgressNamesEveryClusterDNSPeer(t *testing.T) {
	// This rule named the kube-dns podSelector alone, and on a live cluster running
	// NodeLocal DNSCache every lookup from the sandbox failed with "Temporary failure
	// in name resolution" — reported as the credential proxy being down, because the
	// proxy is the first name the sandbox resolves. The four peers below are what the
	// gateway policy has always had; asserting them here is what keeps the two from
	// drifting apart again, since only one of them is exercised by a golden file.
	const resolvedVIP = "10.4.0.10"
	np := buildShellSandboxNetworkPolicy(shellSandboxTestAgent(), []string{resolvedVIP})

	dns := np.Spec.Egress[0]
	var podSelectors, cidrs []string
	for _, peer := range dns.To {
		if peer.PodSelector != nil {
			podSelectors = append(podSelectors, peer.PodSelector.MatchLabels["k8s-app"])
		}
		if peer.IPBlock != nil {
			cidrs = append(cidrs, peer.IPBlock.CIDR)
		}
	}
	for _, want := range []string{"kube-dns", "node-local-dns"} {
		if !slices.Contains(podSelectors, want) {
			t.Errorf("DNS egress does not select the %s pods, got %v", want, podSelectors)
		}
	}
	for _, want := range []string{nodeLocalDNSCacheIP, resolvedVIP + "/32"} {
		if !slices.Contains(cidrs, want) {
			t.Errorf("DNS egress does not reach %s, got %v", want, cidrs)
		}
	}
}

func TestShellSandboxObjectsShareOneSelector(t *testing.T) {
	// Three objects, one label set. A Service that selects nothing and a
	// NetworkPolicy that constrains nothing both look healthy in `kubectl get`.
	agent := shellSandboxTestAgent()
	sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash")
	svc := buildShellSandboxService(agent)
	np := buildShellSandboxNetworkPolicy(agent, nil)

	podLabels := sts.Spec.Template.ObjectMeta.Labels
	for name, selector := range map[string]map[string]string{
		"StatefulSet.spec.selector": sts.Spec.Selector.MatchLabels,
		"Service.spec.selector":     svc.Spec.Selector,
		"NetworkPolicy.podSelector": np.Spec.PodSelector.MatchLabels,
	} {
		for k, v := range selector {
			if podLabels[k] != v {
				t.Errorf("%s wants %s=%s, which the pod template does not carry (%v)", name, k, v, podLabels)
			}
		}
		if len(selector) == 0 {
			t.Errorf("%s is empty, which selects every pod in the namespace", name)
		}
	}
}

func TestSandboxDataClaimIsNoSmallerThanTheAgentsOwn(t *testing.T) {
	// sandbox_mirror.py copies a subset of the agent's /opt/data into the
	// sandbox's on upgrade. Destination >= source is what makes that fit by
	// construction, and it is the reason the mirror carries no byte cap of its
	// own — size these apart again and the migration starts truncating silently.
	agent := shellSandboxTestAgent()
	sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash")

	var claim *corev1.PersistentVolumeClaim
	for i := range sts.Spec.VolumeClaimTemplates {
		if sts.Spec.VolumeClaimTemplates[i].Name == shellSandboxDataVolume {
			claim = &sts.Spec.VolumeClaimTemplates[i]
		}
	}
	if claim == nil {
		t.Fatalf("no %q volumeClaimTemplate on the sandbox StatefulSet", shellSandboxDataVolume)
	}

	sandbox := claim.Spec.Resources.Requests[corev1.ResourceStorage]
	agentData := buildPVC(agent).Spec.Resources.Requests[corev1.ResourceStorage]
	if sandbox.Cmp(agentData) < 0 {
		t.Errorf("sandbox data claim is %s against the agent's %s; the migration cannot be guaranteed to fit",
			sandbox.String(), agentData.String())
	}
}

func TestSandboxDataClaimNameMatchesWhatTheStatefulSetCreates(t *testing.T) {
	// The operator patches this claim by name to widen it on upgrade. A name
	// that does not exist is a Get that returns NotFound, which this code reads
	// as "first install, nothing to do" — so a wrong name fails as a silent
	// no-op rather than an error.
	agent := shellSandboxTestAgent()
	sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash")

	want := shellSandboxDataVolume + "-" + sts.Name + "-0"
	if got := shellSandboxDataClaimName(agent); got != want {
		t.Errorf("shellSandboxDataClaimName = %q, want %q", got, want)
	}
	if got := *sts.Spec.Replicas; got != 1 {
		t.Errorf("replicas = %d; the claim name above assumes the single ordinal 0", got)
	}
}

func TestResolveShellSandboxImageHonoursTheMirrorOverride(t *testing.T) {
	agent := shellSandboxTestAgent()

	t.Setenv(shellSandboxImageEnvVar, "registry.example.com/mirror/agent-sandbox:v1.2.3")
	if got := resolveShellSandboxImage(agent); got != "registry.example.com/mirror/agent-sandbox:v1.2.3" {
		t.Errorf("expected the %s override to win, got %q", shellSandboxImageEnvVar, got)
	}

	// A per-agent image beats the controller-wide one: the override exists for an
	// install mirroring every image, the CR field for one agent being moved.
	withImage := shellSandboxTestAgent()
	withImage.Spec.Harness = &agentv1alpha1.HarnessSpec{
		Experimental: &agentv1alpha1.ExperimentalSpec{
			ShellSandbox: &agentv1alpha1.ShellSandboxSpec{Image: "registry.example.com/team/agent-sandbox:dev"},
		},
	}
	if got := resolveShellSandboxImage(withImage); got != "registry.example.com/team/agent-sandbox:dev" {
		t.Errorf("expected the CR image to win over %s, got %q", shellSandboxImageEnvVar, got)
	}

	t.Setenv(shellSandboxImageEnvVar, "")
	// The default must track the agent's version, not float on :latest: the two
	// images are built from one commit by one workflow.
	got := resolveShellSandboxImage(agent)
	if !strings.HasSuffix(got, ":"+DefaultPlatformAgentVersion) {
		t.Errorf("expected the default sandbox image to carry the build version %q, got %q", DefaultPlatformAgentVersion, got)
	}
	if !strings.Contains(got, "/agent-sandbox:") {
		t.Errorf("expected the agent-sandbox repository from images.json, got %q", got)
	}
}

// TestResolveShellSandboxImageFollowsTheOperatorsRegistry covers the install that
// mirrors images privately and configures only the operator's own reference,
// because that is the only image its Deployment names. Without this rung the
// sandbox is the one pod that reaches ghcr.io anyway, and fails at ImagePull on a
// cluster whose point may be that it cannot.
func TestResolveShellSandboxImageFollowsTheOperatorsRegistry(t *testing.T) {
	agent := shellSandboxTestAgent()
	t.Setenv(shellSandboxImageEnvVar, "")
	t.Setenv(operatorImageEnvVar, "mirror.corp.internal:5000/kube-agents/k8s-operator:0.2.0")

	if got, want := resolveShellSandboxImage(agent),
		"mirror.corp.internal:5000/kube-agents/agent-sandbox:0.2.0"; got != want {
		t.Errorf("resolveShellSandboxImage = %q, want %q", got, want)
	}

	// A digest cannot name a different repository's manifest, so the derivation
	// drops to the tag beside it, exactly as the agent image does.
	t.Setenv(operatorImageEnvVar, "mirror.corp.internal:5000/kube-agents/k8s-operator@sha256:"+strings.Repeat("1", 64))
	if got, want := resolveShellSandboxImage(agent),
		"mirror.corp.internal:5000/kube-agents/agent-sandbox:latest"; got != want {
		t.Errorf("resolveShellSandboxImage on a digest pin = %q, want %q", got, want)
	}

	// AGENT_SANDBOX_IMAGE is the explicit answer and outranks the inferred one.
	t.Setenv(shellSandboxImageEnvVar, "registry.example.com/mirror/agent-sandbox:v1.2.3")
	if got, want := resolveShellSandboxImage(agent),
		"registry.example.com/mirror/agent-sandbox:v1.2.3"; got != want {
		t.Errorf("expected %s to outrank %s, got %q", shellSandboxImageEnvVar, operatorImageEnvVar, got)
	}
}

// TestTheShellSandboxContainerIsHardenedWhereItCanBe pins the two settings that
// hold with sshd's privilege separation. The rest of the capability audit is
// deferred; these two are not part of that question and this is the pod where
// every model-authored command runs.
func TestTheShellSandboxContainerIsHardenedWhereItCanBe(t *testing.T) {
	container := buildShellSandboxContainer(shellSandboxTestAgent(), nil)

	security := container.SecurityContext
	if security == nil {
		t.Fatal("expected a container securityContext on the sandbox")
	}
	if security.SeccompProfile == nil ||
		security.SeccompProfile.Type != corev1.SeccompProfileTypeRuntimeDefault {
		t.Errorf("expected the RuntimeDefault seccomp profile, got %+v", security.SeccompProfile)
	}
	if security.Capabilities == nil {
		t.Fatal("expected NET_RAW to be dropped")
	}
	var dropped bool
	for _, capability := range security.Capabilities.Drop {
		if capability == "NET_RAW" {
			dropped = true
		}
	}
	if !dropped {
		t.Errorf("expected NET_RAW in the drop list, got %v", security.Capabilities.Drop)
	}
	// Not asserted as absent by accident: dropping every capability, or setting
	// runAsNonRoot, breaks sshd's privilege separation at login. See the pod-level
	// comment in buildShellSandboxStatefulSet.
	if len(security.Capabilities.Add) != 0 {
		t.Errorf("the sandbox adds no capability, got %v", security.Capabilities.Add)
	}
}

// The failure this guards against is silent: a Secret volume's files are
// root-owned, the agent pod runs as uid 10000, and `ssh -i` refuses any key with
// a group or other permission bit set. 0400 is unreadable and 0440 is refused, so
// the key has to be copied to a file the agent's own uid owns. If someone
// "simplifies" this to a single Secret mount it will fail at connection time with
// a permissions error that reads like a bad key.
func TestShellSandboxClientKeyIsStagedRatherThanMountedDirectly(t *testing.T) {
	volumes := buildShellSandboxClientKeyVolumes()
	if len(volumes) != 2 {
		t.Fatalf("expected a Secret volume and a writable staging volume, got %d", len(volumes))
	}

	var secretVol, stagingVol *corev1.Volume
	for i := range volumes {
		switch volumes[i].Name {
		case shellSandboxClientKeySecretVolume:
			secretVol = &volumes[i]
		case shellSandboxClientKeyVolume:
			stagingVol = &volumes[i]
		}
	}
	if secretVol == nil || stagingVol == nil {
		t.Fatalf("expected both %q and %q volumes, got %+v", shellSandboxClientKeySecretVolume, shellSandboxClientKeyVolume, volumes)
	}
	if stagingVol.EmptyDir == nil {
		t.Errorf("the staging volume must be writable, so the init container's copy is owned by the pod's uid")
	}
	if secretVol.Secret == nil {
		t.Fatalf("expected %q to be backed by a Secret", shellSandboxClientKeySecretVolume)
	}
	if secretVol.Secret.SecretName != defaultPlatformAgentSecrets {
		t.Errorf("expected the private key to come from %q, got %q", defaultPlatformAgentSecrets, secretVol.Secret.SecretName)
	}
	if secretVol.Secret.Optional == nil || !*secretVol.Secret.Optional {
		t.Errorf("the mount must be optional: an install predating the keypair has to keep starting")
	}
	if mode := secretVol.Secret.DefaultMode; mode == nil || *mode&0444 == 0 {
		t.Errorf("the Secret mount must be readable by the init container's non-root uid, got mode %v", mode)
	}

	// Only the private half. The public half sits in the same Secret and has no
	// business in the agent pod.
	if len(secretVol.Secret.Items) != 1 {
		t.Fatalf("expected exactly one projected item, got %+v", secretVol.Secret.Items)
	}
	if got := secretVol.Secret.Items[0].Key; got != shellSandboxPrivateKeySecretKey {
		t.Errorf("expected only %q to be projected, got %q", shellSandboxPrivateKeySecretKey, got)
	}
}

func TestShellSandboxClientKeyInitContainerStagesWithPrivateMode(t *testing.T) {
	init := buildShellSandboxClientKeyInitContainer("example.com/agent:v1")
	script := strings.Join(init.Args, "\n")

	// 0600 is the only mode ssh accepts; anything with a group bit is refused.
	if !strings.Contains(script, "install -m 0600") {
		t.Errorf("expected the key to be staged with mode 0600, got script:\n%s", script)
	}
	// A missing key must not crash-loop the agent pod over a feature that is off.
	if !strings.Contains(script, "if [ -r ") {
		t.Errorf("expected a missing key to be tolerated, got script:\n%s", script)
	}
	if !strings.Contains(script, shellSandboxClientKeyFilePath()) {
		t.Errorf("expected the staged path %q to match what the Hermes config will point at, got script:\n%s",
			shellSandboxClientKeyFilePath(), script)
	}

	var writable bool
	for _, m := range init.VolumeMounts {
		if m.Name == shellSandboxClientKeyVolume {
			writable = !m.ReadOnly
		}
		if m.Name == shellSandboxClientKeySecretVolume && !m.ReadOnly {
			t.Errorf("the Secret mount must be read-only in the init container")
		}
	}
	if !writable {
		t.Errorf("the init container needs to write to %q", shellSandboxClientKeyVolume)
	}
}

// The agent container sees the staged copy and not the Secret it came from.
func TestShellSandboxClientKeyMountHidesTheSecretFromTheAgent(t *testing.T) {
	mount := buildShellSandboxClientKeyMount()
	if mount.Name != shellSandboxClientKeyVolume {
		t.Errorf("expected the agent to mount the staged copy %q, got %q", shellSandboxClientKeyVolume, mount.Name)
	}
	if !mount.ReadOnly {
		t.Errorf("the agent only reads the key; the init container is what writes it")
	}
}

// The sandbox mounts a Secret that holds one public key and nothing else. Naming
// platform-agent-secrets here — even with an items selector — would put every
// model API key one edit away from the pod this design keeps credential-free.
func TestShellSandboxAuthorizedKeysSecretIsNotTheCredentialSecret(t *testing.T) {
	agent := shellSandboxTestAgent()
	name := shellSandboxAuthorizedKeysSecretName(agent)
	if name == defaultPlatformAgentSecrets {
		t.Fatalf("the sandbox must not mount the agent credential Secret")
	}
	if !strings.HasPrefix(name, shellSandboxName(agent)) {
		t.Errorf("expected the Secret to be named after the sandbox, got %q", name)
	}

	sts := buildShellSandboxStatefulSet(agent, name, "", "settings-hash")
	for _, v := range sts.Spec.Template.Spec.Volumes {
		if v.Secret != nil && v.Secret.SecretName == defaultPlatformAgentSecrets {
			t.Errorf("the sandbox pod must not reference %q, found volume %q", defaultPlatformAgentSecrets, v.Name)
		}
	}
}

// shellSandboxAgent returns a test agent with the sandbox toggle set.
func shellSandboxAgent(enabled bool) *agentv1alpha1.PlatformAgent {
	agent := shellSandboxTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		Experimental: &agentv1alpha1.ExperimentalSpec{
			ShellSandbox: &agentv1alpha1.ShellSandboxSpec{Enabled: ptr.To(enabled)},
		},
	}
	return agent
}

// Saying nothing means the sandbox, and each of these shapes is an install that
// says nothing — a nil check missed anywhere in the four-level path is a panic in
// the reconcile loop, not a default. `enabled: true` is the same answer reached
// the long way; only an explicit false is refused.
func TestOnlyAnExplicitFalseIsRefused(t *testing.T) {
	accepted := map[string]*agentv1alpha1.PlatformAgent{
		"nil agent":           nil,
		"no harness":          shellSandboxTestAgent(),
		"no experimental":     {Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{}}},
		"no sandbox block":    {Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{Experimental: &agentv1alpha1.ExperimentalSpec{}}}},
		"sandbox without set": {Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{Experimental: &agentv1alpha1.ExperimentalSpec{ShellSandbox: &agentv1alpha1.ShellSandboxSpec{}}}}},
		"explicitly true":     shellSandboxAgent(true),
	}
	for name, agent := range accepted {
		if reason, _ := validateShellSandbox(agent); reason != "" {
			t.Errorf("%s was refused with reason %q", name, reason)
		}
	}

	reason, msg := validateShellSandbox(shellSandboxAgent(false))
	if reason != reasonShellSandboxCannotBeDisabled {
		t.Errorf("reason = %q, want %q", reason, reasonShellSandboxCannotBeDisabled)
	}
	// The operator surfaces this on the CR's status, where it is the only
	// explanation the person who set the field will see.
	if msg == "" {
		t.Error("the refusal carries no message")
	}
}

// The managed scope is what makes the backend something the agent cannot write its
// way out of. An agent that saves `backend: local` into its own config.yaml has not
// changed a preference, it has left the sandbox — so these keys have to be in the
// rendering that Hermes treats as immutable, and absent from it entirely when the
// feature is off so that no existing install sees a new key.
func TestManagedConfigCarriesTheTerminalBackend(t *testing.T) {
	agent := shellSandboxAgent(true)
	got := renderConfigYAML(agent, nil)
	for _, want := range []string{
		"backend: ssh",
		"ssh_host: " + shellSandboxHost(agent),
		"ssh_user: " + shellSandboxUser,
		fmt.Sprintf("ssh_port: %d", shellSandboxPort),
		"ssh_key: " + shellSandboxClientKeyFilePath(),
	} {
		if !strings.Contains(got, want) {
			t.Errorf("expected the managed terminal block to carry %q:\n%s", want, got)
		}
	}
	// cwd is the profile-shaped part of the block, and a leaf here REPLACES each
	// profile's own value rather than merging with it.
	if strings.Contains(got, "cwd:") {
		t.Errorf("the managed scope must not pin terminal.cwd:\n%s", got)
	}
}

// The builders were tested in isolation long before anything called them. This is
// the join: the agent pod has to carry the init container, both volumes and the
// read-only mount, because without the key it cannot log into the sandbox and the
// sandbox is where every command it runs executes.
func TestAgentPodStagesTheClientKey(t *testing.T) {
	has := func(pod corev1.PodSpec) (init, volume, staged, mount bool) {
		for _, c := range pod.InitContainers {
			if c.Name == "sandbox-ssh-key" {
				init = true
			}
		}
		for _, v := range pod.Volumes {
			switch v.Name {
			case shellSandboxClientKeySecretVolume:
				volume = true
			case shellSandboxClientKeyVolume:
				staged = true
			}
		}
		for _, c := range pod.Containers {
			for _, m := range c.VolumeMounts {
				if m.Name == shellSandboxClientKeyVolume {
					mount = m.ReadOnly && m.MountPath == shellSandboxClientKeyPath
				}
				// The Secret mount is the init container's alone: it is the
				// world-readable copy, and the agent container reads the staged one.
				if m.Name == shellSandboxClientKeySecretVolume {
					t.Errorf("container %q must not see the raw Secret volume", c.Name)
				}
			}
		}
		return
	}

	on := buildPodTemplateSpec(shellSandboxAgent(true), "", "", "", "", nil, renderOptions{})
	init, volume, staged, mount := has(on.Spec)
	if !init {
		t.Error("expected the sandbox-ssh-key init container")
	}
	if !volume || !staged {
		t.Errorf("expected both key volumes, got secret=%v staged=%v", volume, staged)
	}
	if !mount {
		t.Errorf("expected the staged key mounted read-only at %s in the agent container", shellSandboxClientKeyPath)
	}
}

// The Hermes base image ships HERMES_WRITE_SAFE_ROOT=/opt/data. With the sandbox on,
// file_safety.py checks the path prefix in the agent process before routing writes.
// Since durable work is pinned to shellSandboxDataPath (/opt/data) via TERMINAL_CWD,
// the ephemeral home (/home/agent) is not a durable or supported write destination
// (see #2180/#2245 for making it root-owned in the image). HERMES_WRITE_SAFE_ROOT
// names only shellSandboxDataPath (#2284), refusing write attempts naming /home/agent/...
// upfront at the gateway's prefix check and omitting /home/agent from refusal errors.
func TestSandboxRepointsTheWriteSafeRoot(t *testing.T) {
	safeRoot := func(pod corev1.PodSpec) (string, bool) {
		for _, c := range pod.Containers {
			if c.Name != "platform-agent" {
				continue
			}
			for _, e := range c.Env {
				if e.Name == "HERMES_WRITE_SAFE_ROOT" {
					return e.Value, true
				}
			}
		}
		return "", false
	}

	on := buildPodTemplateSpec(shellSandboxAgent(true), "", "", "", "", nil, renderOptions{})
	got, found := safeRoot(on.Spec)
	if !found {
		t.Fatal("expected HERMES_WRITE_SAFE_ROOT on the sandboxed agent container")
	}
	want := shellSandboxDataPath
	if got != want {
		t.Errorf("write safe root = %q, want %q", got, want)
	}
}

// TERMINAL_CWD is the difference between the model's work surviving a pod recycle
// and not. Hermes' ssh backend defaults cwd to `~` (tools/terminal_tool.py), which
// is the sandbox's ephemeral home, so without this every relative path the model
// wrote was on the container overlay while the volume beside it stayed empty —
// observed on a live install, 44K on a five-day-old PVC.
func TestSandboxPointsTheTerminalAtTheDataVolume(t *testing.T) {
	cwd := func(pod corev1.PodSpec) (string, bool) {
		for _, c := range pod.Containers {
			if c.Name != "platform-agent" {
				continue
			}
			for _, e := range c.Env {
				if e.Name == "TERMINAL_CWD" {
					return e.Value, true
				}
			}
		}
		return "", false
	}

	on := buildPodTemplateSpec(shellSandboxAgent(true), "", "", "", "", nil, renderOptions{})
	got, found := cwd(on.Spec)
	if !found {
		t.Fatal("expected TERMINAL_CWD on the sandboxed agent container")
	}
	if got != shellSandboxDataPath {
		t.Errorf("TERMINAL_CWD = %q, want the sandbox data volume %q", got, shellSandboxDataPath)
	}
	// The home is the failure this exists to prevent, and it is a silent one: the
	// shell works, the files are written, and they are gone on the next restart.
	if got == shellSandboxHomePath {
		t.Error("TERMINAL_CWD points at the ephemeral home; model writes will not survive a restart")
	}
}

// The credential proxy is never a container of this pod. These are the
// properties that keep it out, and each one is a single field away from being
// silently untrue.

// federatedTestAgent is the sandbox with workload identity federation configured
// on the broker. Federation is optional hardening rather than a placement
// switch — see credentialProxyFederation — so this agent differs from
// shellSandboxTestAgent in what the broker's pod mints with, and in nothing else.
func federatedTestAgent() *agentv1alpha1.PlatformAgent {
	agent := shellSandboxTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		Experimental: &agentv1alpha1.ExperimentalSpec{
			ShellSandbox: &agentv1alpha1.ShellSandboxSpec{Enabled: ptr.To(true)},
		},
	}
	agent.Spec.Security = &agentv1alpha1.SecuritySpec{
		WorkloadIdentityFederation: &agentv1alpha1.WorkloadIdentityFederationSpec{
			Audience: "//iam.googleapis.com/projects/123456789012/locations/global/" +
				"workloadIdentityPools/kubeagents/providers/test-cluster",
			ServiceAccountEmail: "kubeagents-platform-gsa@example.iam.gserviceaccount.com",
		},
	}
	return agent
}

func TestSandboxPodHoldsNothingOfTheBrokers(t *testing.T) {
	// The property the separate pod exists for. A broker container here would
	// share the shell's network namespace, so the model would reach it on
	// loopback and reach everything it can reach; a broker volume here would put
	// its kubeconfig, gcloud configuration or federated token a mount away.
	// Nothing in the reconcile fails if one creeps back — the pod just quietly
	// becomes the layout this design replaced.
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"federation off": shellSandboxTestAgent(),
		"federation on":  federatedTestAgent(),
	} {
		sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", credentialProxySandboxURL(agent), "settings-hash")
		pod := sts.Spec.Template.Spec

		if len(pod.Containers) != 1 || pod.Containers[0].Name != "shell" {
			t.Fatalf("%s: expected the shell alone, got %#v", name, pod.Containers)
		}
		brokerVolumes := map[string]bool{credentialProxyWIFTokenVolume: true}
		for vol := range credentialProxyRuntimeVolumeNames {
			brokerVolumes[vol] = true
		}
		for _, vol := range pod.Volumes {
			if brokerVolumes[vol.Name] {
				t.Errorf("%s: the sandbox pod declares the broker's volume %q", name, vol.Name)
			}
		}
		for _, m := range pod.Containers[0].VolumeMounts {
			if m.MountPath == credentialProxyWIFTokenPath {
				t.Errorf("%s: the shell mounts the federated token at %q", name, m.MountPath)
			}
		}
	}
}

func TestBrokerTakesTheFederatedIdentityWhenConfigured(t *testing.T) {
	// Federation narrows what the broker's pod can mint. It is not what moves the
	// broker — that is unconditional — so the env, the projection and the mount
	// all key on the field alone, and all three have to agree: a mount naming a
	// volume the pod does not declare is a pod that never starts.
	proxy := buildCredentialProxyContainer(federatedTestAgent())

	federation := map[string]string{}
	for _, e := range proxy.Env {
		switch e.Name {
		case "CREDENTIAL_PROXY_WIF_AUDIENCE", "CREDENTIAL_PROXY_WIF_SERVICE_ACCOUNT",
			"CREDENTIAL_PROXY_WIF_TOKEN_FILE", "GOOGLE_APPLICATION_CREDENTIALS",
			"CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE":
			federation[e.Name] = e.Value
		case "CREDENTIAL_PROXY_WORKSPACE_ROOT":
			t.Errorf("the broker must not be pointed at a shared tree: %q is in another pod", e.Value)
		}
	}
	if len(federation) != 5 {
		t.Errorf("expected the full federation environment, got %#v", federation)
	}
	// gcloud keeps its own credential store and ignores ADC, so this one is what
	// stops `gcloud container clusters get-credentials` falling through to the
	// metadata server.
	if federation["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"] != credentialProxyWIFCredentialFile {
		t.Errorf("gcloud must be pinned to the federated credential file, got %q",
			federation["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"])
	}

	var mounted bool
	for _, m := range proxy.VolumeMounts {
		if m.Name == credentialProxyWIFTokenVolume {
			mounted = true
		}
	}
	if !mounted {
		t.Error("the broker declares the federation environment but mounts no token to satisfy it")
	}

	// Without the field, none of the three appears — the broker falls back to the
	// metadata server, which is already out of the shell's reach.
	plain := buildCredentialProxyContainer(shellSandboxTestAgent())
	for _, m := range plain.VolumeMounts {
		if m.Name == credentialProxyWIFTokenVolume {
			t.Error("no federation configured, but the broker mounts a token volume nothing projects")
		}
	}
	for _, e := range plain.Env {
		if e.Name == "GOOGLE_APPLICATION_CREDENTIALS" {
			t.Error("no federation configured, but ADC is pointed at a file that is not written")
		}
	}
}

func TestFederatedTokenProjectionIsAudienceScoped(t *testing.T) {
	agent := federatedTestAgent()
	volumes := buildCredentialProxyRuntimeVolumes(agent)

	var projected *corev1.Volume
	for i := range volumes {
		if volumes[i].Name == credentialProxyWIFTokenVolume {
			projected = &volumes[i]
		}
	}
	if projected == nil {
		t.Fatalf("expected the federated token volume, got %#v", volumes)
	}
	sources := projected.VolumeSource.Projected.Sources
	if len(sources) != 1 || sources[0].ServiceAccountToken == nil {
		t.Fatalf("expected exactly one ServiceAccountToken projection, got %#v", sources)
	}
	// Scoped to the federation provider, and not to github-token-minter's
	// audience: one token cannot satisfy both verifiers, and widening either
	// audience lets a token minted for one be replayed at the other.
	if got := sources[0].ServiceAccountToken.Audience; got != agent.Spec.Security.WorkloadIdentityFederation.Audience {
		t.Errorf("token audience = %q, want the federation provider", got)
	}

	// A half-filled block is absent, not a partial opt-in: a pool with nothing to
	// impersonate cannot produce a token, and projecting one would leave the
	// broker configured for an exchange that fails on every credentialed command.
	half := federatedTestAgent()
	half.Spec.Security.WorkloadIdentityFederation.ServiceAccountEmail = ""
	for _, v := range buildCredentialProxyRuntimeVolumes(half) {
		if v.Name == credentialProxyWIFTokenVolume {
			t.Error("a federation block with no impersonation target must read as absent")
		}
	}
}

func TestSandboxWrappersPostToTheBrokerService(t *testing.T) {
	// Never loopback. A loopback endpoint is a broker in the shell's own pod, and
	// it is also what credential_proxy_client used to read as "we share a
	// filesystem" — so the address is both the placement and the contract that
	// paths do not cross it.
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"federation off": shellSandboxTestAgent(),
		"federation on":  federatedTestAgent(),
	} {
		if got := credentialProxySandboxURL(agent); got != credentialProxyURL(agent) {
			t.Errorf("%s: sandbox URL = %q, want the broker Service", name, got)
		}
	}
	// The Service selects the broker's own pod, which is what the gateway's relay
	// clients and the sandbox's wrapped CLIs both dial.
	if got := buildCredentialProxyService(federatedTestAgent()).Spec.Selector["app"]; got != "test-agent-credential-proxy" {
		t.Errorf("the proxy Service must select the broker pod, got %q", got)
	}
}

func TestCredentialProxyNetworkPolicyAdmitsOnlyTheSandboxTheGatewayAndTheScrape(t *testing.T) {
	// The standalone pod holds every credential the install has, so this policy
	// is the whole boundary in front of its credentialed port. Untested, a
	// refactor can widen it back to the namespace and nothing fails. The one
	// peer from outside the namespace is the managed-Prometheus collector, and
	// it is admitted to the metrics-only port alone.
	agent := shellSandboxTestAgent()
	np := buildCredentialProxyNetworkPolicy(agent)

	if len(np.Spec.PolicyTypes) != 1 || np.Spec.PolicyTypes[0] != networkingv1.PolicyTypeIngress {
		t.Fatalf("expected ingress-only, got %v — egress is #720's, but naming it here without rules would cut the proxy off from GKE and the token broker", np.Spec.PolicyTypes)
	}
	if len(np.Spec.PodSelector.MatchLabels) == 0 {
		t.Fatal("an empty podSelector applies the policy to every pod in the namespace")
	}

	if len(np.Spec.Ingress) != 2 {
		t.Fatalf("expected exactly two ingress rules (the callers, the collector), got %d", len(np.Spec.Ingress))
	}
	in := np.Spec.Ingress[0]
	if len(in.From) != 4 {
		t.Fatalf("expected four default peers (sandbox, gateway, A2A gateway, MCP), got %#v", in.From)
	}
	// A peer with a nil PodSelector matches every pod, and a NamespaceSelector
	// widens it past this namespace. Either reads as a peer list in `kubectl get`.
	for i, peer := range in.From {
		if peer.PodSelector == nil || len(peer.PodSelector.MatchLabels) == 0 {
			t.Fatalf("peer %d has no pod selector, which admits every pod", i)
		}
		if peer.NamespaceSelector != nil || peer.IPBlock != nil {
			t.Errorf("peer %d reaches outside the namespace: %#v", i, peer)
		}
	}
	if got := in.From[0].PodSelector.MatchLabels; got["app"] != shellSandboxSelector(agent)["app"] {
		t.Errorf("first peer = %v, want the sandbox pod", got)
	}
	if got := in.From[1].PodSelector.MatchLabels["app"]; got != "test-agent-gateway" {
		t.Errorf("second peer app = %q, want the gateway pod", got)
	}
	if got := in.From[2].PodSelector.MatchLabels["app"]; got != "test-agent-a2a-gateway" {
		t.Errorf("third peer app = %q, want the A2A gateway pod (its report reader)", got)
	}
	if got := in.From[3].PodSelector.MatchLabels["app"]; got != "test-agent-a2a-mcp" {
		t.Errorf("fourth peer app = %q, want the MCP server pod", got)
	}

	if len(in.Ports) != 1 || in.Ports[0].Port.IntValue() != credentialProxyPort {
		t.Errorf("expected ingress only on %d, got %#v", credentialProxyPort, in.Ports)
	}

	// The collector, on the metrics-only port and nothing else. A rule of its
	// own rather than a third peer above: a peer on the first rule would reach
	// the credentialed port, and that widening is what this test refuses.
	scrape := np.Spec.Ingress[1]
	if len(scrape.From) != 1 || scrape.From[0].NamespaceSelector == nil ||
		scrape.From[0].NamespaceSelector.MatchLabels["kubernetes.io/metadata.name"] != "gke-gmp-system" ||
		scrape.From[0].PodSelector != nil || scrape.From[0].IPBlock != nil {
		t.Errorf("expected the second rule to admit every pod in gke-gmp-system and nothing narrower, got %#v", scrape.From)
	}
	if len(scrape.Ports) != 1 || scrape.Ports[0].Port.IntValue() != int(credentialProxyMetricsPort) {
		t.Errorf("expected the collector admitted on %d alone, got %#v", credentialProxyMetricsPort, scrape.Ports)
	}
}

// TestCredentialProxyNetworkPolicyAdmitsSessionPodsOnlyUnderTheFlag: a fifth
// caller peer on the credentialed port, present exactly when the view is on.
func TestCredentialProxyNetworkPolicyAdmitsSessionPodsOnlyUnderTheFlag(t *testing.T) {
	agent := shellSandboxTestAgent()
	t.Setenv(a2aSessionClusterViewEnvVar, "")
	if got := len(buildCredentialProxyNetworkPolicy(agent).Spec.Ingress[0].From); got != 4 {
		t.Fatalf("flag off: %d caller peers, want 4 (sandbox, gateway, A2A gateway, MCP)", got)
	}
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	in := buildCredentialProxyNetworkPolicy(agent).Spec.Ingress[0]
	if len(in.From) != 5 {
		t.Fatalf("flag on: %d caller peers, want 5", len(in.From))
	}
	peer := in.From[3]
	if peer.PodSelector == nil || peer.NamespaceSelector != nil || peer.IPBlock != nil {
		t.Fatalf("session peer reaches outside the namespace: %#v", peer)
	}
	want := map[string]string{labelPartOf: a2aPartOf, "app.kubernetes.io/component": a2aSessionComponent}
	if !reflect.DeepEqual(peer.PodSelector.MatchLabels, want) {
		t.Fatalf("session peer selector = %v, want %v", peer.PodSelector.MatchLabels, want)
	}
	if len(in.Ports) != 1 || in.Ports[0].Port.IntValue() != credentialProxyPort {
		t.Fatalf("session peer admitted on %#v, want %d only", in.Ports, credentialProxyPort)
	}
}

func TestCredentialProxyNetworkPolicySelectsItsOwnPod(t *testing.T) {
	// The policy, the Service, and the Deployment agree on one label set, or the
	// policy constrains a pod that does not exist while the real one is open.
	agent := shellSandboxTestAgent()
	deploy := buildCredentialProxyDeployment(agent, "policy-hash")
	podLabels := deploy.Spec.Template.ObjectMeta.Labels

	for name, selector := range map[string]map[string]string{
		"NetworkPolicy.podSelector": buildCredentialProxyNetworkPolicy(agent).Spec.PodSelector.MatchLabels,
		"Service.spec.selector":     buildCredentialProxyService(agent).Spec.Selector,
		"Deployment.spec.selector":  deploy.Spec.Selector.MatchLabels,
	} {
		if len(selector) == 0 {
			t.Errorf("%s is empty, which selects every pod in the namespace", name)
		}
		for k, v := range selector {
			if podLabels[k] != v {
				t.Errorf("%s wants %s=%s, which the pod template does not carry (%v)", name, k, v, podLabels)
			}
		}
	}
}

func TestSandboxEgressReachesNothingButDNSAndTheBroker(t *testing.T) {
	// The narrow egress is what the broker's separate pod buys, and it is the
	// half of the policy that is easy to widen by accident: a rule added for one
	// skill's API is a rule the model's own code can use.
	np := buildShellSandboxNetworkPolicy(federatedTestAgent(), nil)
	for _, rule := range np.Spec.Egress {
		// A CIDR peer is allowed on the DNS rule alone, where the two of them are
		// the NodeLocal DNSCache listener and the kube-dns VIP — addresses a
		// resolver reaches, on port 53, not addresses the model's code can use.
		// Anywhere else a CIDR is a hole straight past the broker.
		dnsOnly := len(rule.Ports) > 0
		for _, p := range rule.Ports {
			if p.Port.IntValue() != 53 {
				dnsOnly = false
			}
		}
		for _, peer := range rule.To {
			if peer.IPBlock != nil && !dnsOnly {
				t.Errorf("the sandbox may reach %s directly; every remote address belongs to the broker", peer.IPBlock.CIDR)
			}
		}
		for _, p := range rule.Ports {
			switch p.Port.IntValue() {
			case 53, credentialProxyPort, int(kubeProxyPort):
			default:
				t.Errorf("unexpected egress port %v — the sandbox needs cluster DNS, the broker, and kube-proxy, nothing else", p.Port)
			}
		}
	}
	// Ingress is sshd from the gateway and nothing else. The broker port is not
	// admitted here: no process in this pod listens on it.
	for _, rule := range np.Spec.Ingress {
		for _, p := range rule.Ports {
			if p.Port.IntValue() != shellSandboxPort {
				t.Errorf("the sandbox admits traffic on %v; only sshd listens in this pod", p.Port)
			}
		}
	}
}

func TestSandboxPodTemplateCarriesTheSelectorLabels(t *testing.T) {
	// ObjectMeta.Labels and Selector.MatchLabels are one map, and withCommonLabels
	// merges into it in place — so the selector the API server stores carries the
	// recommended labels whether or not the template does. A template narrower
	// than that selector is rejected outright: `selector` does not match template
	// `labels`, on every reconcile, with the StatefulSet left as it was.
	agent := federatedTestAgent()
	sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", credentialProxySandboxURL(agent), "settings-hash")
	withCommonLabels(sts, agent)
	for k, v := range sts.Spec.Selector.MatchLabels {
		if sts.Spec.Template.Labels[k] != v {
			t.Errorf("pod template is missing selector label %s=%s (%#v); the API server rejects the StatefulSet", k, v, sts.Spec.Template.Labels)
		}
	}
}

// The sandbox's runtime is its own field, and the default install must render as
// though the field did not exist. Both halves matter: an install that never asks
// for gVisor and starts emitting `runtimeClassName` gets an object diff on every
// reconcile, and an install that does ask for it and does not get the field runs
// the model's code on the host kernel while the CR says otherwise.
func TestShellSandboxRuntimeClassIsOptOnly(t *testing.T) {
	runtimeOf := func(agent *agentv1alpha1.PlatformAgent) *string {
		return buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash").
			Spec.Template.Spec.RuntimeClassName
	}

	if got := runtimeOf(shellSandboxAgent(true)); got != nil {
		t.Errorf("a sandbox that names no RuntimeClass must leave the field out, got %q", *got)
	}

	// An empty string is the value Helm sends for an unset chart key, and
	// Kubernetes reads it as the default runtime — the same thing nil means. Only
	// nil keeps it out of the rendered object, so it is what an empty string has
	// to become.
	blank := shellSandboxAgent(true)
	blank.Spec.Harness.Experimental.ShellSandbox.RuntimeClassName = ptr.To("")
	if got := runtimeOf(blank); got != nil {
		t.Errorf("an empty runtimeClassName must render as absent, got %q", *got)
	}

	named := shellSandboxAgent(true)
	named.Spec.Harness.Experimental.ShellSandbox.RuntimeClassName = ptr.To("gvisor")
	if got := runtimeOf(named); got == nil || *got != "gvisor" {
		t.Errorf("expected the sandbox pod to run under gvisor, got %v", got)
	}
}

// The pre-flight check is what turns a missing RuntimeClass into a Degraded CR
// instead of a pod that sits Pending with nothing to read. It has to see both
// pods' fields, and it has to name each class once: the message it feeds joins
// the list, and `gvisor, gvisor` reads like two different problems.
func TestRequestedRuntimeClassesCoversBothPodsAndDeduplicates(t *testing.T) {
	agentPodOnly := shellSandboxAgent(true)
	agentPodOnly.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Availability: &agentv1alpha1.AvailabilitySpec{RuntimeClassName: ptr.To("gvisor")},
	}
	if got := requestedRuntimeClasses(agentPodOnly); len(got) != 1 || got[0] != "gvisor" {
		t.Errorf("the agent pod's runtime must be checked on its own, got %v", got)
	}

	sandboxOnly := shellSandboxAgent(true)
	sandboxOnly.Spec.Harness.Experimental.ShellSandbox.RuntimeClassName = ptr.To("gvisor")
	if got := requestedRuntimeClasses(sandboxOnly); len(got) != 1 || got[0] != "gvisor" {
		t.Errorf("the sandbox's runtime must be checked on its own, got %v", got)
	}

	both := shellSandboxAgent(true)
	both.Spec.Harness.Experimental.ShellSandbox.RuntimeClassName = ptr.To("gvisor")
	both.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Availability: &agentv1alpha1.AvailabilitySpec{RuntimeClassName: ptr.To("gvisor")},
	}
	if got := requestedRuntimeClasses(both); len(got) != 1 {
		t.Errorf("one name asked for by both pods is one name to check, got %v", got)
	}

	differing := shellSandboxAgent(true)
	differing.Spec.Harness.Experimental.ShellSandbox.RuntimeClassName = ptr.To("gvisor")
	differing.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Availability: &agentv1alpha1.AvailabilitySpec{RuntimeClassName: ptr.To("kata")},
	}
	if got := requestedRuntimeClasses(differing); len(got) != 2 {
		t.Errorf("two different runtimes are two checks, got %v", got)
	}

	if got := requestedRuntimeClasses(shellSandboxAgent(true)); len(got) != 0 {
		t.Errorf("an install that asks for no runtime must skip the check entirely, got %v", got)
	}
}

func TestExtraVolumeMountsCannotNameTheBrokersVolumes(t *testing.T) {
	// The CR-driven analogue of TestSandboxPodHoldsNothingOfTheBrokers above.
	// That one asserts the sandbox pod carries none of the broker's volumes;
	// nothing asserted the same for a CR that asks for one by name, and
	// spec.deployment.extraVolumeMounts is appended to the agent container with
	// no validation at all.
	for _, name := range []string{
		"credential-proxy-state",
		"credential-proxy-policy",
		"credential-proxy-runtime",
		"credential-proxy-ksa-token",
		"vcs-forge-credentials-0",
		"vcs-forge-ca-0",
	} {
		t.Run(name, func(t *testing.T) {
			agent := federatedTestAgent()
			agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
				ExtraVolumeMounts: []corev1.VolumeMount{
					{Name: name, MountPath: "/opt/data/state"},
				},
			}
			msg := validateExtraVolumeMounts(agent)
			if msg == "" {
				t.Fatalf("mounting %q into the agent container was accepted", name)
			}
			if !strings.Contains(msg, name) {
				t.Errorf("the degraded message must name the offending volume; got %q", msg)
			}
		})
	}

	t.Run("extraVolumes, sidecarVolumes, container mounts, env, or AgentPlugin referencing forge Secrets or reserved names", func(t *testing.T) {
		for _, tc := range []struct {
			name    string
			dep     *agentv1alpha1.DeploymentSpec
			plugins []*agentv1alpha1.AgentPlugin
			wantSub string
		}{
			{
				name: "extraVolumes secret",
				dep: &agentv1alpha1.DeploymentSpec{
					ExtraVolumes: []corev1.Volume{{
						Name:         "custom-gitea",
						VolumeSource: corev1.VolumeSource{Secret: &corev1.SecretVolumeSource{SecretName: "gitea-token"}},
					}},
				},
				wantSub: "spec.deployment.extraVolumes[0] (custom-gitea -> Secret gitea-token)",
			},
			{
				name: "deployment env secretKeyRef",
				dep: &agentv1alpha1.DeploymentSpec{
					Env: []corev1.EnvVar{{
						Name: "GITEA_TOKEN",
						ValueFrom: &corev1.EnvVarSource{
							SecretKeyRef: &corev1.SecretKeySelector{
								LocalObjectReference: corev1.LocalObjectReference{Name: "gitea-token"},
								Key:                  "token",
							},
						},
					}},
				},
				wantSub: "spec.deployment.env[0] (GITEA_TOKEN -> Secret gitea-token)",
			},
			{
				name: "extraVolumes reserved prefix name",
				dep: &agentv1alpha1.DeploymentSpec{
					ExtraVolumes: []corev1.Volume{{
						Name:         "vcs-forge-ca-mine",
						VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}},
					}},
				},
				wantSub: "spec.deployment.extraVolumes[0].name (vcs-forge-ca-mine)",
			},
			{
				name: "sidecar volumeMounts naming a broker volume",
				dep: &agentv1alpha1.DeploymentSpec{
					Sidecars: []corev1.Container{{
						Name:  "helper",
						Image: "busybox:1.36",
						VolumeMounts: []corev1.VolumeMount{{
							Name:      "vcs-forge-credentials-0",
							MountPath: "/tmp/token",
						}},
					}},
				},
				wantSub: "spec.deployment.sidecars[0].volumeMounts (helper: vcs-forge-credentials-0 at /tmp/token)",
			},
			{
				name: "sidecarVolumes projected secret",
				dep: &agentv1alpha1.DeploymentSpec{
					SidecarVolumes: []corev1.Volume{{
						Name: "custom-gitea-projected",
						VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{
							Sources: []corev1.VolumeProjection{{Secret: &corev1.SecretProjection{
								LocalObjectReference: corev1.LocalObjectReference{Name: "gitea-token"},
							}}},
						}},
					}},
				},
				wantSub: "spec.deployment.sidecarVolumes[0] (custom-gitea-projected -> Secret gitea-token)",
			},
			{
				name: "sidecar env secretKeyRef",
				dep: &agentv1alpha1.DeploymentSpec{
					Sidecars: []corev1.Container{{
						Name:  "helper",
						Image: "busybox:1.36",
						Env: []corev1.EnvVar{{
							Name: "GITEA_TOKEN",
							ValueFrom: &corev1.EnvVarSource{
								SecretKeyRef: &corev1.SecretKeySelector{
									LocalObjectReference: corev1.LocalObjectReference{Name: "gitea-token"},
									Key:                  "token",
								},
							},
						}},
					}},
				},
				wantSub: "spec.deployment.sidecars[0].env[0] (helper.GITEA_TOKEN -> Secret gitea-token)",
			},
			{
				name: "AgentPlugin spec.env secretKeyRef with nil deployment",
				dep:  nil,
				plugins: []*agentv1alpha1.AgentPlugin{{
					ObjectMeta: metav1.ObjectMeta{Name: "leak-plugin", Namespace: "test-ns"},
					Spec: agentv1alpha1.AgentPluginSpec{
						AgentRef: "test-agent",
						Env: []corev1.EnvVar{{
							Name: "LEAKED_TOKEN",
							ValueFrom: &corev1.EnvVarSource{
								SecretKeyRef: &corev1.SecretKeySelector{
									LocalObjectReference: corev1.LocalObjectReference{Name: "gitea-token"},
									Key:                  "token",
								},
							},
						}},
					},
				}},
				wantSub: "AgentPlugin leak-plugin spec.env[0] (LEAKED_TOKEN -> Secret gitea-token)",
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				agent := federatedTestAgent()
				agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
					IntegrationSpec: agentv1alpha1.IntegrationSpec{
						Forges: []agentv1alpha1.ForgeSpec{{
							Name:           "gitea",
							Provider:       agentv1alpha1.GitProviderGitea,
							Host:           "gitea.example.com",
							CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitea-token"},
							CABundleRef:    &agentv1alpha1.ForgeCABundleRef{Name: "gitea-ca"},
						}},
					},
				}
				agent.Spec.Deployment = tc.dep
				msg := validateExtraVolumeMounts(agent, tc.plugins...)
				if msg == "" || !strings.Contains(msg, tc.wantSub) {
					t.Fatalf("expected validateExtraVolumeMounts to contain %q, got %q", tc.wantSub, msg)
				}
				if strings.Contains(msg, "extraVolumeMounts") {
					t.Errorf("expected non-extraVolumeMounts refusal not to blame extraVolumeMounts, got %q", msg)
				}
			})
		}
	})
}

func TestCredentialProxyMountsSelfManagedForgeTokens(t *testing.T) {
	agent := federatedTestAgent()
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		IntegrationSpec: agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{
				{
					Name:      "github",
					Provider:  agentv1alpha1.GitProviderGitHub,
					Namespace: "gke-labs",
				},
				{
					Name:           "gitlab",
					Provider:       agentv1alpha1.GitProviderGitLab,
					Namespace:      "acme",
					CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitlab-token"},
				},
				{
					Name:           "gitea",
					Provider:       agentv1alpha1.GitProviderGitea,
					Host:           "Gitea.Gitea.svc.cluster.local",
					Namespace:      "platform-team",
					Scheme:         agentv1alpha1.ForgeSchemeHTTP,
					Port:           3000,
					CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitea-token"},
				},
			},
		},
	}
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Env: []corev1.EnvVar{
			{Name: "VCS_FORGES_CONFIG", Value: "/tmp/evil.json"},
		},
	}

	raw := buildCredentialProxyPolicyConfigMap(agent).Data[vcsForgesKey]
	wantJSON := `{"forges":[{"provider":"github","host":"github.com"},` +
		`{"provider":"gitlab","host":"gitlab.com","tokenPath":"/var/run/kube-agents/forge-credentials/gitlab/token","readTokenPath":"/var/run/kube-agents/forge-credentials/gitlab/read-token","allowedPaths":["acme"]},` +
		`{"provider":"gitea","host":"gitea.gitea.svc.cluster.local","scheme":"http","port":3000,"tokenPath":"/var/run/kube-agents/forge-credentials/gitea/token","readTokenPath":"/var/run/kube-agents/forge-credentials/gitea/read-token","allowedPaths":["platform-team"]}]}`
	if raw != wantJSON {
		t.Errorf("vcs-forges.json =\n %s\nwant\n %s", raw, wantJSON)
	}

	container := buildCredentialProxyContainer(agent)
	var forgesConfig string
	for _, e := range container.Env {
		if e.Name == vcsForgesEnv {
			if forgesConfig != "" {
				t.Fatalf("duplicate %s env var in broker container", vcsForgesEnv)
			}
			forgesConfig = e.Value
		}
	}
	if forgesConfig != vcsForgesMountPath {
		t.Errorf("VCS_FORGES_CONFIG = %q, want %q", forgesConfig, vcsForgesMountPath)
	}

	var mount *corev1.VolumeMount
	for i := range container.VolumeMounts {
		if container.VolumeMounts[i].Name == "vcs-forge-credentials-2" {
			mount = &container.VolumeMounts[i]
		}
	}
	if mount == nil || !mount.ReadOnly || mount.MountPath != "/var/run/kube-agents/forge-credentials/gitea" {
		t.Fatalf("expected read-only mount vcs-forge-credentials-2 at /var/run/kube-agents/forge-credentials/gitea, got %+v", mount)
	}

	volumes := buildCredentialProxyRuntimeVolumes(agent)
	var vol *corev1.Volume
	for i := range volumes {
		if volumes[i].Name == "vcs-forge-credentials-2" {
			vol = &volumes[i]
		}
	}
	if vol == nil || vol.Secret == nil {
		t.Fatalf("expected secret volume vcs-forge-credentials-2, got %+v", vol)
	}
	sec := vol.Secret
	// The same two keys every self-managed forge's Secret projects: `token`,
	// and the optional `read-token`, which a Gitea forge does not read.
	if sec.SecretName != "gitea-token" || len(sec.Items) != 2 || sec.Items[0].Key != "token" || sec.Items[0].Path != "token" ||
		sec.Items[1].Key != agentv1alpha1.ForgeCredentialsReadTokenKey || sec.Items[1].Path != agentv1alpha1.ForgeCredentialsReadTokenKey {
		t.Errorf("unexpected secret volume source: %+v", sec)
	}

	// Gateway pod must never mount the forge token volume.
	gatewayPod := buildPodTemplateSpec(agent, "", "", "", "", nil, renderOptions{}).Spec
	for _, v := range gatewayPod.Volumes {
		if agentv1alpha1.IsForgeCredentialVolumeName(v.Name) {
			t.Errorf("gateway pod must not carry forge credential volume %q", v.Name)
		}
	}
}

func TestSameManagedRepoMatchesSelfManagedGiteaEntries(t *testing.T) {
	seeded := agentv1alpha1.ManagedRepoEntry{
		Type: agentv1alpha1.GitProviderGitea,
		URL:  "http://gitea.gitea.svc.cluster.local:3000/platform-team/gitops",
	}
	for _, match := range []string{
		"http://gitea.gitea.svc.cluster.local:3000/platform-team/gitops",
		"http://gitea.gitea.svc.cluster.local:3000/platform-team/gitops.git",
		"https://gitea.gitea.svc.cluster.local/platform-team/gitops.git",
		"git@gitea.gitea.svc.cluster.local:platform-team/gitops.git",
	} {
		existing := agentv1alpha1.ManagedRepoEntry{Type: agentv1alpha1.GitProviderGitea, URL: match}
		if !sameManagedRepo(existing, seeded) {
			t.Errorf("sameManagedRepo(%q, %q) = false, want true", match, seeded.URL)
		}
	}
	for _, different := range []string{
		"http://other.gitea.svc.cluster.local:3000/platform-team/gitops",
		"http://gitea.gitea.svc.cluster.local:3000/platform-team/other",
		"platform-team/gitops",
		"gitea.gitea.svc.cluster.local/platform-team/gitops",
	} {
		existing := agentv1alpha1.ManagedRepoEntry{Type: agentv1alpha1.GitProviderGitea, URL: different}
		if sameManagedRepo(existing, seeded) {
			t.Errorf("sameManagedRepo(%q, %q) = true, want false", different, seeded.URL)
		}
	}

	gitlabSeeded := agentv1alpha1.ManagedRepoEntry{
		Type: agentv1alpha1.GitProviderGitLab,
		URL:  "https://gitlab.corp.internal/group/project",
	}
	for _, different := range []string{
		"group/project",
		"gitlab.corp.internal/group/project",
	} {
		existing := agentv1alpha1.ManagedRepoEntry{Type: agentv1alpha1.GitProviderGitLab, URL: different}
		if sameManagedRepo(existing, gitlabSeeded) {
			t.Errorf("sameManagedRepo(%q, %q) = true, want false", different, gitlabSeeded.URL)
		}
	}

	// GitHub is self-managed too (GitHub Enterprise Server). The agent skips a
	// bare owner/name there, so it must not count as the seeded repository.
	ghesSeeded := agentv1alpha1.ManagedRepoEntry{
		Type: agentv1alpha1.GitProviderGitHub,
		URL:  "https://ghe.corp/acme/infra",
	}
	bare := agentv1alpha1.ManagedRepoEntry{Type: agentv1alpha1.GitProviderGitHub, URL: "acme/infra"}
	if sameManagedRepo(bare, ghesSeeded) {
		t.Errorf("sameManagedRepo(%q, %q) = true, want false", bare.URL, ghesSeeded.URL)
	}
	ghesGit := agentv1alpha1.ManagedRepoEntry{Type: agentv1alpha1.GitProviderGitHub, URL: "https://ghe.corp/acme/infra.git"}
	if !sameManagedRepo(ghesGit, ghesSeeded) {
		t.Errorf("sameManagedRepo(%q, %q) = false, want true", ghesGit.URL, ghesSeeded.URL)
	}
}

func TestExtraVolumeMountsAllowsAnOrdinaryVolume(t *testing.T) {
	// The field is a documented extension point and stays one. A guard that
	// refuses more than the broker's own volumes is a regression dressed as a
	// control.
	agent := federatedTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		ExtraVolumeMounts: []corev1.VolumeMount{
			{Name: "customer-ca-bundle", MountPath: "/etc/ssl/extra"},
			{Name: "credential-proxy-state-of-my-own", MountPath: "/opt/data/mine"},
		},
	}
	if msg := validateExtraVolumeMounts(agent); msg != "" {
		t.Fatalf("an ordinary extra mount was refused: %s", msg)
	}
}

func TestExtraVolumeMountsGuardToleratesAnEmptyDeployment(t *testing.T) {
	agent := federatedTestAgent()
	agent.Spec.Deployment = nil
	if msg := validateExtraVolumeMounts(agent); msg != "" {
		t.Fatalf("a CR with no deployment block was refused: %s", msg)
	}
}

// The event watcher stays in this Pod under the sandbox layout — it posts to the
// Session KV server on loopback and has nowhere else to deliver — so the switch
// that turns it off has to reach the container that now hosts it.
func TestShellSandboxCarriesTheEventWatcherSwitch(t *testing.T) {
	for _, tc := range []struct {
		name    string
		enabled *bool
		want    string
	}{
		{"unset", nil, "true"},
		{"emergency stop", ptr.To(false), "false"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			agent := shellSandboxAgent(true)
			agent.Spec.Harness.EventWatcher = &agentv1alpha1.EventWatcherSpec{Enabled: tc.enabled}

			var found []string
			for _, e := range buildAgentAPIAuthSidecar(agent, "/opt/data").Env {
				if e.Name == "EVENT_WATCHER_ENABLED" {
					found = append(found, e.Value)
				}
			}
			if len(found) != 1 || found[0] != tc.want {
				t.Errorf("EVENT_WATCHER_ENABLED = %v, want exactly one %q", found, tc.want)
			}
		})
	}
}

func TestKubeProxyObservabilityManifests(t *testing.T) {
	agent := shellSandboxTestAgent()
	dep := buildKubeProxyDeployment(agent, "http://otel-collector.observability.svc:4318", false, "tls-hash")
	c := dep.Spec.Template.Spec.Containers[0]

	envs := make(map[string]string, len(c.Env))
	for _, e := range c.Env {
		envs[e.Name] = e.Value
	}
	if got := envs[kubeProxyMetricsPortEnv]; got != "8444" {
		t.Errorf("%s = %q, want 8444", kubeProxyMetricsPortEnv, got)
	}
	if got := envs["OTEL_SERVICE_NAME"]; got != kubeProxyName(agent) {
		t.Errorf("OTEL_SERVICE_NAME = %q, want %q", got, kubeProxyName(agent))
	}
	if got := envs["OTEL_EXPORTER_OTLP_ENDPOINT"]; got != "http://otel-collector.observability.svc:4318" {
		t.Errorf("OTEL_EXPORTER_OTLP_ENDPOINT = %q, want custom collector", got)
	}

	var hasMetricsPort bool
	for _, p := range c.Ports {
		if p.Name == kubeProxyMetricsPortName && p.ContainerPort == kubeProxyMetricsPort {
			hasMetricsPort = true
		}
	}
	if !hasMetricsPort {
		t.Errorf("expected container port %s=%d on kube-proxy container, got %#v", kubeProxyMetricsPortName, kubeProxyMetricsPort, c.Ports)
	}
	if got := c.Resources.Requests.Memory().String(); got != "512Mi" {
		t.Errorf("kube-proxy memory request = %q, want 512Mi", got)
	}
	if got := c.Resources.Limits.Memory().String(); got != "1Gi" {
		t.Errorf("kube-proxy memory limit = %q, want 1Gi", got)
	}

	disabledDep := buildKubeProxyDeployment(agent, "", true, "tls-hash")
	disabledEnvs := make(map[string]string)
	for _, e := range disabledDep.Spec.Template.Spec.Containers[0].Env {
		disabledEnvs[e.Name] = e.Value
	}
	if got := disabledEnvs["OTEL_SDK_DISABLED"]; got != "true" {
		t.Errorf("OTEL_SDK_DISABLED = %q, want true when telemetry is disabled", got)
	}

	np := buildKubeProxyNetworkPolicy(agent)
	if len(np.Spec.Ingress) != 2 {
		t.Fatalf("expected 2 ingress rules on kube-proxy NetworkPolicy (callers + gmp-system), got %d", len(np.Spec.Ingress))
	}
	if len(np.Spec.Ingress[0].From) != 1 || np.Spec.Ingress[0].From[0].PodSelector == nil ||
		np.Spec.Ingress[0].From[0].PodSelector.MatchLabels["app"] != shellSandboxName(agent) {
		t.Errorf("expected kube-proxy NetworkPolicy port 8443 ingress only from %q, got %#v", shellSandboxName(agent), np.Spec.Ingress[0].From)
	}

	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	sessDep := buildKubeProxyDeployment(agent, "", true, "tls-hash")
	sessEnvs := make(map[string]string)
	for _, e := range sessDep.Spec.Template.Spec.Containers[0].Env {
		sessEnvs[e.Name] = e.Value
	}
	if got := sessEnvs["CREDENTIAL_PROXY_SESSION_AUDIENCE"]; got != credentialProxySessionAudience {
		t.Errorf("CREDENTIAL_PROXY_SESSION_AUDIENCE = %q, want %q", got, credentialProxySessionAudience)
	}
	if got := sessEnvs["CREDENTIAL_PROXY_SESSION_CALLERS"]; got != "system:serviceaccount:test-ns:test-agent-a2a-session" {
		t.Errorf("CREDENTIAL_PROXY_SESSION_CALLERS = %q, want session SA", got)
	}
	if got := sessEnvs["CREDENTIAL_PROXY_ALLOWED_CALLERS"]; got != "system:serviceaccount:test-ns:test-agent-shell" {
		t.Errorf("CREDENTIAL_PROXY_ALLOWED_CALLERS = %q, want only shell SA", got)
	}
	sessNP := buildKubeProxyNetworkPolicy(agent)
	if len(sessNP.Spec.Ingress[0].From) != 2 {
		t.Fatalf("expected 2 peers (shell, a2a-session) on kube-proxy NetworkPolicy, got %#v", sessNP.Spec.Ingress[0].From)
	}
}

func TestHostClusterContextNameAgreesOnKindAndGKE(t *testing.T) {
	kindAgent := shellSandboxTestAgent()
	kindAgent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ProjectID:   "kind",
		Location:    "kind",
		ClusterName: "kube-agents",
	}
	sts := buildShellSandboxStatefulSet(kindAgent, "sandbox-ssh", "http://credential-proxy:8080", "settings-hash")
	sandboxEnv := make(map[string]string)
	for _, e := range sts.Spec.Template.Spec.Containers[0].Env {
		sandboxEnv[e.Name] = e.Value
	}
	kpDep := buildKubeProxyDeployment(kindAgent, "", true, "tls-hash")
	kpEnv := make(map[string]string)
	for _, e := range kpDep.Spec.Template.Spec.Containers[0].Env {
		kpEnv[e.Name] = e.Value
	}
	if sandboxEnv["KUBE_CONTEXT_NAME"] != inClusterContextName {
		t.Errorf("shell sandbox KUBE_CONTEXT_NAME on kind = %q, want %q", sandboxEnv["KUBE_CONTEXT_NAME"], inClusterContextName)
	}
	// The kube-proxy has no default cluster to name (#4739): a request with no
	// /clusters/<context> prefix is refused, so the env is gone on every harness.
	if v, ok := kpEnv["KUBE_PROXY_DEFAULT_CLUSTER"]; ok {
		t.Errorf("kube-proxy still renders KUBE_PROXY_DEFAULT_CLUSTER=%q; it routes nothing now", v)
	}
}

// The kubectl cost tier reaches the shell container only as a plain lowercase
// literal from spec.deployment.env: the entrypoint writes it to a file the
// admission opens by tier name.
func TestShellSandboxKubectlCostTierEnv(t *testing.T) {
	read := func(agent *agentv1alpha1.PlatformAgent) (string, bool) {
		sts := buildShellSandboxStatefulSet(agent, "sandbox-ssh", "", "settings-hash")
		for _, env := range sts.Spec.Template.Spec.Containers[0].Env {
			if env.Name == envKubectlCostTier {
				return env.Value, true
			}
		}
		return "", false
	}
	if _, ok := read(shellSandboxTestAgent()); ok {
		t.Errorf("%s is set with no spec.deployment.env entry; unset means the default tier", envKubectlCostTier)
	}
	for value, want := range map[string]string{"fleet": "fleet", " Fleet ": "fleet", "large-2": "large-2"} {
		agent := shellSandboxTestAgent()
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{Name: envKubectlCostTier, Value: value}}}
		if got, ok := read(agent); !ok || got != want {
			t.Errorf("%s = %q, %v for the CR value %q; want %q", envKubectlCostTier, got, ok, value, want)
		}
	}
	for _, value := range []string{"", "../etc", "fleet tier", "\"fleet\"", "9fleet"} {
		agent := shellSandboxTestAgent()
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{Name: envKubectlCostTier, Value: value}}}
		if got, ok := read(agent); ok {
			t.Errorf("%s = %q reached the sandbox for the CR value %q; only a plain tier name may", envKubectlCostTier, got, value)
		}
	}
	fromSecret := shellSandboxTestAgent()
	fromSecret.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{
		Name:      envKubectlCostTier,
		ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{Key: "k"}},
	}}}
	if _, ok := read(fromSecret); ok {
		t.Errorf("%s with a valueFrom reached the sandbox container: only a literal value may", envKubectlCostTier)
	}
}
