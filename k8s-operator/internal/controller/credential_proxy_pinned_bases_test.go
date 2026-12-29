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
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"slices"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The pinned bases reach the broker as a mounted file. These tests name the
// rendered objects by their literal names, paths and variables, which are the
// contract with the broker image (credential_proxy.py) and with an upgrade.

const (
	testPinnedBasesConfigMap = "test-agent-credential-proxy-pinned-bases"
	testPinnedBasesKey       = "pinned-bases.json"
	testPinnedBasesPath      = "/etc/credential-proxy/pinned-bases.json"
	testPinnedBasesFileEnv   = "CREDENTIAL_PROXY_PINNED_BASES_FILE"
	testPinnedBasesEnv       = "CREDENTIAL_PROXY_PINNED_BASES"
	testPinnedBasesHash      = "kubeagents.x-k8s.io/pinned-bases-hash"
	testPinnedBasesDigestEnv = "CREDENTIAL_PROXY_PINNED_BASES_SHA256"
	// One document and the SHA-256 of its bytes, with no newline after them.
	// ServeArmsTheReadOnlyGateTest in
	// agents/platform/scripts/test_credential_proxy.py holds the same two
	// literals (GOLDEN_DOCUMENT, GOLDEN_SHA256) and hands them to the broker:
	// the operator's digest and the broker's are of the same bytes while both
	// tests pass on them.
	testPinnedBasesGoldenDocument = `[{"repository":"https://github.com/gke-labs/infra","branch":"release"}]`
	testPinnedBasesGoldenSHA256   = "9bc93da33a99682211b7f521c5f3131fac8003a8b4974fadb5ab549d60dffe76"
	testConfigMapLimit            = 1 << 20
	// What Linux allows one environment variable, name included.
	testEnvVarLimit = 128 << 10
)

// manyPinnedRepositories is count managed repositories on a GitLab forge with
// a stored token, each pinned to branch, under a namespace of namespaceLen
// characters.
func manyPinnedRepositories(count, namespaceLen int, branch string) agentv1alpha1.IntegrationSpec {
	namespace := strings.Repeat("g", namespaceLen)
	integration := agentv1alpha1.IntegrationSpec{
		Forges: []agentv1alpha1.ForgeSpec{{
			Name: "vcs", Provider: "gitlab", Host: "gitlab.example.com", Namespace: namespace,
			CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gitlab-token"},
		}},
	}
	for i := 0; i < count; i++ {
		integration.Repositories = append(integration.Repositories, agentv1alpha1.RepositorySpec{
			Forge: "vcs", Repository: fmt.Sprintf("repository-%05d", i), Role: agentv1alpha1.RepositoryRoleManaged, BaseBranch: branch,
		})
	}
	return integration
}

func brokerContainerOf(t *testing.T, dep *appsv1.Deployment) corev1.Container {
	t.Helper()
	container := brokerContainerNamed(dep.Spec.Template.Spec.Containers, credentialProxyContainerName)
	if container == nil {
		t.Fatalf("no %s container in %s", credentialProxyContainerName, dep.Name)
	}
	return *container
}

// assertPinnedBasesFileMounted checks the three things that have to appear
// together: the variable naming the file, the read-only mount at that path,
// and the ConfigMap volume behind it.
func assertPinnedBasesFileMounted(t *testing.T, dep *appsv1.Deployment) {
	t.Helper()
	container := brokerContainerOf(t, dep)
	if value, count := envValueCount(container.Env, testPinnedBasesFileEnv); count != 1 || value != testPinnedBasesPath {
		t.Errorf("%s: %s = %q (x%d), want exactly one %q", dep.Name, testPinnedBasesFileEnv, value, count, testPinnedBasesPath)
	}
	// The digest the broker holds the file to is the pod template's hash.
	if value, count := envValueCount(container.Env, testPinnedBasesDigestEnv); count != 1 || value == "" || value != dep.Spec.Template.Annotations[testPinnedBasesHash] {
		t.Errorf("%s: %s = %q (x%d), want exactly one, equal to annotation %s = %q", dep.Name, testPinnedBasesDigestEnv, value, count, testPinnedBasesHash, dep.Spec.Template.Annotations[testPinnedBasesHash])
	}
	var mount *corev1.VolumeMount
	for i := range container.VolumeMounts {
		if container.VolumeMounts[i].MountPath == testPinnedBasesPath {
			mount = &container.VolumeMounts[i]
		}
	}
	if mount == nil {
		t.Fatalf("%s: nothing is mounted at %s", dep.Name, testPinnedBasesPath)
	}
	if !mount.ReadOnly || mount.SubPath != testPinnedBasesKey {
		t.Errorf("%s: the mount is readOnly=%v subPath=%q, want read-only at key %q", dep.Name, mount.ReadOnly, mount.SubPath, testPinnedBasesKey)
	}
	for _, volume := range dep.Spec.Template.Spec.Volumes {
		if volume.Name != mount.Name {
			continue
		}
		source := volume.ConfigMap
		if source == nil || source.Name != testPinnedBasesConfigMap {
			t.Errorf("%s: volume %s is %+v, want ConfigMap %s", dep.Name, volume.Name, volume.VolumeSource, testPinnedBasesConfigMap)
		} else if source.Optional != nil && *source.Optional {
			t.Errorf("%s: volume %s is optional, so the broker would start without the file", dep.Name, volume.Name)
		}
		return
	}
	t.Errorf("%s: mount %s has no volume", dep.Name, mount.Name)
}

func assertNoPinnedBasesFile(t *testing.T, dep *appsv1.Deployment) {
	t.Helper()
	container := brokerContainerOf(t, dep)
	for _, name := range []string{testPinnedBasesFileEnv, testPinnedBasesDigestEnv, testPinnedBasesEnv} {
		if value, count := envValueCount(container.Env, name); count != 0 {
			t.Errorf("%s = %q (x%d), want it absent with no base pinned", name, value, count)
		}
	}
	for _, mount := range container.VolumeMounts {
		if mount.MountPath == testPinnedBasesPath {
			t.Errorf("%s is mounted with no base pinned", testPinnedBasesPath)
		}
	}
	for _, volume := range dep.Spec.Template.Spec.Volumes {
		if volume.ConfigMap != nil && volume.ConfigMap.Name == testPinnedBasesConfigMap {
			t.Errorf("volume %s projects %s with no base pinned", volume.Name, testPinnedBasesConfigMap)
		}
	}
	if hash, ok := dep.Spec.Template.Annotations[testPinnedBasesHash]; ok {
		t.Errorf("annotation %s = %q with no base pinned", testPinnedBasesHash, hash)
	}
}

func reconcilePinnedBases(t *testing.T, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent) error {
	t.Helper()
	_, err := r.Reconcile(context.Background(), ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}})
	return err
}

func getPinnedBasesConfigMap(t *testing.T, cl client.Client) *corev1.ConfigMap {
	t.Helper()
	cm := &corev1.ConfigMap{}
	if err := cl.Get(context.Background(), types.NamespacedName{Name: testPinnedBasesConfigMap, Namespace: "test-ns"}, cm); err != nil {
		t.Fatalf("getting ConfigMap %s: %v", testPinnedBasesConfigMap, err)
	}
	return cm
}

func assertNoPinnedBasesConfigMap(t *testing.T, cl client.Client) {
	t.Helper()
	err := cl.Get(context.Background(), types.NamespacedName{Name: testPinnedBasesConfigMap, Namespace: "test-ns"}, &corev1.ConfigMap{})
	if !apierrors.IsNotFound(err) {
		t.Errorf("ConfigMap %s exists with no base pinned (err %v)", testPinnedBasesConfigMap, err)
	}
}

func getBrokerDeployment(t *testing.T, cl client.Client) *appsv1.Deployment {
	t.Helper()
	dep := &appsv1.Deployment{}
	if err := cl.Get(context.Background(), types.NamespacedName{Name: "test-agent-credential-proxy", Namespace: "test-ns"}, dep); err != nil {
		t.Fatalf("getting the broker Deployment: %v", err)
	}
	return dep
}

func setRepositories(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent, integration agentv1alpha1.IntegrationSpec) {
	t.Helper()
	current := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(agent), current); err != nil {
		t.Fatalf("getting the agent: %v", err)
	}
	current.Spec.Integration.IntegrationSpec = integration
	if err := cl.Update(context.Background(), current); err != nil {
		t.Fatalf("updating the agent: %v", err)
	}
}

func TestThePinnedBasesAreAConfigMapTheBrokerMounts(t *testing.T) {
	agent := baseBranchAgent(gitopsIntegration("release"))
	r, cl := newSplitReconciler(t, agent)
	if err := reconcilePinnedBases(t, r, agent); err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
	want := `[{"repository":"https://github.com/gke-labs/infra","branch":"release"}]`

	cm := getPinnedBasesConfigMap(t, cl)
	if got := cm.Data[testPinnedBasesKey]; got != want || len(cm.Data) != 1 {
		t.Errorf("ConfigMap data = %v, want only %s = %s", cm.Data, testPinnedBasesKey, want)
	}
	// Owned by the PlatformAgent, so it is removed with it.
	owner := metav1.GetControllerOf(cm)
	if owner == nil || owner.Kind != "PlatformAgent" || owner.UID != agent.UID {
		t.Errorf("ConfigMap controller owner = %+v, want the PlatformAgent %s", owner, agent.UID)
	}

	dep := getBrokerDeployment(t, cl)
	assertPinnedBasesFileMounted(t, dep)
	sum := sha256.Sum256([]byte(want))
	if got := dep.Spec.Template.Annotations[testPinnedBasesHash]; got != hex.EncodeToString(sum[:]) {
		t.Errorf("annotation %s = %q, want the SHA-256 of the document", testPinnedBasesHash, got)
	}
	// A short list is still in the variable, for a broker image that reads
	// only the variable.
	if value, count := envValueCount(brokerContainerOf(t, dep).Env, testPinnedBasesEnv); count != 1 || value != want {
		t.Errorf("%s = %q (x%d), want exactly one %q", testPinnedBasesEnv, value, count, want)
	}
}

func TestWithNoBasePinnedTheBrokerMountsNoFile(t *testing.T) {
	agent := baseBranchAgent(gitopsIntegration(""))
	r, cl := newSplitReconciler(t, agent)
	if err := reconcilePinnedBases(t, r, agent); err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
	assertNoPinnedBasesConfigMap(t, cl)
	assertNoPinnedBasesFile(t, getBrokerDeployment(t, cl))

	// A base set and then removed leaves no list behind.
	setRepositories(t, cl, agent, gitopsIntegration("release"))
	if err := reconcilePinnedBases(t, r, agent); err != nil {
		t.Fatalf("Reconcile with a base: %v", err)
	}
	if got := getPinnedBasesConfigMap(t, cl).Data[testPinnedBasesKey]; !strings.Contains(got, `"branch":"release"`) {
		t.Fatalf("%s = %q, want the pin", testPinnedBasesKey, got)
	}
	setRepositories(t, cl, agent, gitopsIntegration(""))
	if err := reconcilePinnedBases(t, r, agent); err != nil {
		t.Fatalf("Reconcile without the base: %v", err)
	}
	assertNoPinnedBasesConfigMap(t, cl)
	assertNoPinnedBasesFile(t, getBrokerDeployment(t, cl))
}

// A ConfigMap under the name that the PlatformAgent does not own is left
// alone when no base is pinned.
func TestAPinnedBasesConfigMapTheAgentDoesNotOwnIsNotDeleted(t *testing.T) {
	agent := baseBranchAgent(gitopsIntegration(""))
	foreign := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: testPinnedBasesConfigMap, Namespace: agent.Namespace},
		Data:       map[string]string{"someone": "else"},
	}
	r, cl := newSplitReconciler(t, agent, foreign)
	if err := reconcilePinnedBases(t, r, agent); err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
	if got := getPinnedBasesConfigMap(t, cl).Data["someone"]; got != "else" {
		t.Errorf("the unowned ConfigMap was changed: %v", got)
	}
}

// TestTwoThousandPinnedBasesLeaveTheBrokerEnvironmentSmall is the failure
// this file exists for: as one variable, 2,000 bases are past what Linux
// allows a variable, and the broker's container does not start.
func TestTwoThousandPinnedBasesLeaveTheBrokerEnvironmentSmall(t *testing.T) {
	agent := baseBranchAgent(manyPinnedRepositories(2000, 20, "release"))
	dep := buildCredentialProxyDeployment(agent, "policy")

	container := brokerContainerOf(t, dep)
	total := 0
	for _, env := range container.Env {
		size := len(env.Name) + len(env.Value) + 2
		total += size
		if size > testEnvVarLimit/32 {
			t.Errorf("%s is %d bytes; no variable of the broker may grow with the repository list", env.Name, size)
		}
	}
	if total > testEnvVarLimit/2 {
		t.Errorf("the broker's environment is %d bytes with 2,000 pinned bases", total)
	}
	// What the variable holds instead must stop a broker image that reads
	// only the variable, which refuses any value that is not JSON; absent or
	// empty, that image would start with no base pinned.
	value, count := envValueCount(container.Env, testPinnedBasesEnv)
	if count != 1 || strings.TrimSpace(value) == "" || json.Valid([]byte(value)) {
		t.Errorf("%s is %d bytes (x%d), want exactly one value that is not JSON", testPinnedBasesEnv, len(value), count)
	}
	// And the list itself is in the file.
	assertPinnedBasesFileMounted(t, dep)
}

// TestAChangedBaseInALongListRollsTheBroker: past the size the variable
// carries, nothing in the environment changes with a base, and a mounted
// ConfigMap changes without the pod template changing. The broker reads the
// file once, at start, so the template has to change another way.
func TestAChangedBaseInALongListRollsTheBroker(t *testing.T) {
	before := manyPinnedRepositories(1000, 20, "release")
	after := manyPinnedRepositories(1000, 20, "release")
	after.Repositories[567].BaseBranch = "main"

	depBefore := buildCredentialProxyDeployment(baseBranchAgent(before), "policy")
	depAfter := buildCredentialProxyDeployment(baseBranchAgent(after), "policy")
	// The digest of the document is in the environment and changes with it;
	// it is 64 characters whatever the list holds. Nothing else may change.
	withoutDigest := func(env []corev1.EnvVar) []corev1.EnvVar {
		var kept []corev1.EnvVar
		for _, e := range env {
			if e.Name != testPinnedBasesDigestEnv {
				kept = append(kept, e)
			}
		}
		return kept
	}
	envBefore, envAfter := brokerContainerOf(t, depBefore).Env, brokerContainerOf(t, depAfter).Env
	if !equality.Semantic.DeepEqual(withoutDigest(envBefore), withoutDigest(envAfter)) {
		t.Fatalf("the broker's environment changed with one base of 1,000, so it still carries the list")
	}
	if len(withoutDigest(envBefore)) != len(envBefore)-1 {
		t.Fatalf("%s is in the broker's environment %d times, want once", testPinnedBasesDigestEnv, len(envBefore)-len(withoutDigest(envBefore)))
	}
	hashBefore := depBefore.Spec.Template.Annotations[testPinnedBasesHash]
	hashAfter := depAfter.Spec.Template.Annotations[testPinnedBasesHash]
	if hashBefore == "" || hashBefore == hashAfter {
		t.Errorf("annotation %s is %q before and %q after a base changed; the broker would keep the old list", testPinnedBasesHash, hashBefore, hashAfter)
	}
	if equality.Semantic.DeepEqual(depBefore.Spec.Template, depAfter.Spec.Template) {
		t.Errorf("a changed base left the broker's pod template unchanged")
	}
	// The same list renders the same template: no roll without a change.
	again := buildCredentialProxyDeployment(baseBranchAgent(manyPinnedRepositories(1000, 20, "release")), "policy")
	if !equality.Semantic.DeepEqual(depBefore.Spec.Template, again.Spec.Template) {
		t.Errorf("the same list rendered two pod templates")
	}
}

// longestNamedPinnedRepositories is count pinned repositories with the
// longest names the operator accepts: a 256-character URL and a
// 200-character branch, 486 bytes an entry.
func longestNamedPinnedRepositories(count int) agentv1alpha1.IntegrationSpec {
	return manyPinnedRepositories(count, 212, strings.Repeat("b", 200))
}

// TestPinnedBasesPastTheConfigMapLimitAreRefused: 2,200 repositories of the
// longest names are past 1 MiB. The operator writes neither a cut list nor a
// broker that would start on one. The step fails, and what runs stays.
func TestPinnedBasesPastTheConfigMapLimitAreRefused(t *testing.T) {
	agent := baseBranchAgent(manyPinnedRepositories(3, 20, "release"))
	r, cl := newSplitReconciler(t, agent)
	ctx := context.Background()
	if _, err := r.reconcileCredentialProxy(ctx, agent, brokerTestPolicyHash, nil, allBrokerCallersOwned, credentialProxyProfileRead{}); err != nil {
		t.Fatalf("reconcileCredentialProxy: %v", err)
	}
	documentBefore := getPinnedBasesConfigMap(t, cl).Data[testPinnedBasesKey]
	templateBefore := getBrokerDeployment(t, cl).Spec.Template

	recorder := record.NewFakeRecorder(4)
	r.Recorder = recorder
	agent.Spec.Integration.IntegrationSpec = longestNamedPinnedRepositories(2200)
	_, err := r.reconcileCredentialProxy(ctx, agent, brokerTestPolicyHash, nil, allBrokerCallersOwned, credentialProxyProfileRead{})
	if err == nil {
		t.Fatalf("reconcileCredentialProxy accepted pinned bases past the ConfigMap limit")
	}
	select {
	case event := <-recorder.Events:
		if !strings.HasPrefix(event, "Warning PinnedBasesOverLimit ") || !strings.Contains(event, "2200 repositories") {
			t.Errorf("the refusal's event is %q, want a Warning PinnedBasesOverLimit that counts the repositories", event)
		}
	default:
		t.Errorf("the refusal recorded no event")
	}
	for _, want := range []string{"2200 repositories", testPinnedBasesConfigMap, "1048576", "baseBranch"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("the refusal %q does not name %q", err, want)
		}
	}
	if got := getPinnedBasesConfigMap(t, cl).Data[testPinnedBasesKey]; got != documentBefore {
		t.Errorf("the refused pass rewrote the ConfigMap (%d bytes)", len(got))
	}
	if !equality.Semantic.DeepEqual(getBrokerDeployment(t, cl).Spec.Template, templateBefore) {
		t.Errorf("the refused pass changed the broker's pod template")
	}
}

// TestPinnedBasesPastTheLimitOnAFirstPassWriteNothing: the refusal comes before
// the broker's control Secret too, the first thing the step writes.
func TestPinnedBasesPastTheLimitOnAFirstPassWriteNothing(t *testing.T) {
	agent := baseBranchAgent(longestNamedPinnedRepositories(2200))
	agent.Spec.Security = &agentv1alpha1.SecuritySpec{TierIdentity: "Enabled"}
	r, cl := newSplitReconciler(t, agent)
	// A control client makes the operator one that can reach the broker,
	// which is when it writes the control Secret.
	r.BrokerControlClient = &http.Client{}
	ctx := context.Background()
	if _, err := r.reconcileCredentialProxy(ctx, agent, brokerTestPolicyHash, nil, allBrokerCallersOwned, credentialProxyProfileRead{}); err == nil {
		t.Fatalf("reconcileCredentialProxy accepted pinned bases past the ConfigMap limit")
	}
	control := types.NamespacedName{Name: "test-agent-credential-proxy-control", Namespace: agent.Namespace}
	if err := cl.Get(ctx, control, &corev1.Secret{}); !apierrors.IsNotFound(err) {
		t.Errorf("the refused pass wrote the control Secret (Get: %v)", err)
	}
	// The same agent with a list that fits does get the Secret, so the
	// assertion above reads a pass that would have written it.
	agent.Spec.Integration.IntegrationSpec = manyPinnedRepositories(3, 20, "release")
	if _, err := r.reconcileCredentialProxy(ctx, agent, brokerTestPolicyHash, nil, allBrokerCallersOwned, credentialProxyProfileRead{}); err != nil {
		t.Fatalf("reconcileCredentialProxy: %v", err)
	}
	if err := cl.Get(ctx, control, &corev1.Secret{}); err != nil {
		t.Fatalf("a pass that is not refused wrote no control Secret: %v", err)
	}
}

// mountsPinnedBases reports whether a pod template projects the ConfigMap.
func mountsPinnedBases(template corev1.PodTemplateSpec) bool {
	return slices.ContainsFunc(template.Spec.Volumes, func(volume corev1.Volume) bool {
		return volume.ConfigMap != nil && volume.ConfigMap.Name == testPinnedBasesConfigMap
	})
}

// TestThePinnedBasesConfigMapOutlivesEveryMountOfIt: the volume is not
// optional, so the ConfigMap is written before either Deployment that mounts
// it (the broker's, and the exec tier's copy of it), and goes only after both
// stopped mounting it. Deleted between the two, a failed step in between
// would leave the exec tier's pods unable to start.
func TestThePinnedBasesConfigMapOutlivesEveryMountOfIt(t *testing.T) {
	agent := baseBranchAgent(gitopsIntegration("release"))
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		CredentialProxy: &agentv1alpha1.CredentialProxySpec{Exec: &agentv1alpha1.CredentialProxyExecSpec{Replicas: ptr.To(int32(2))}},
	}
	deployments := []string{"test-agent-credential-proxy", credentialProxyExecTierName(agent)}
	const configMapWrite, configMapDelete = "write ConfigMap", "delete ConfigMap"
	var order, mountedAtDelete []string
	funcs := ssaApplyInterceptor()
	apply := funcs.Patch
	funcs.Patch = func(ctx context.Context, cl client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
		switch obj.(type) {
		case *corev1.ConfigMap:
			if obj.GetName() == testPinnedBasesConfigMap {
				order = append(order, configMapWrite)
			}
		case *appsv1.Deployment:
			order = append(order, obj.GetName())
		}
		return apply(ctx, cl, obj, patch, opts...)
	}
	funcs.Delete = func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
		if _, isConfigMap := obj.(*corev1.ConfigMap); isConfigMap && obj.GetName() == testPinnedBasesConfigMap {
			order = append(order, configMapDelete)
			for _, name := range deployments {
				dep := &appsv1.Deployment{}
				if err := cl.Get(ctx, types.NamespacedName{Name: name, Namespace: agent.Namespace}, dep); err != nil {
					t.Errorf("Get Deployment %s: %v", name, err)
				} else if mountsPinnedBases(dep.Spec.Template) {
					mountedAtDelete = append(mountedAtDelete, name)
				}
			}
		}
		return cl.Delete(ctx, obj, opts...)
	}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(funcs).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()

	if _, err := r.reconcileCredentialProxy(ctx, agent, brokerTestPolicyHash, nil, allBrokerCallersOwned, credentialProxyProfileRead{}); err != nil {
		t.Fatalf("reconcileCredentialProxy: %v", err)
	}
	written := slices.Index(order, configMapWrite)
	if written < 0 {
		t.Fatalf("the pass wrote no pinned-bases ConfigMap: %v", order)
	}
	for _, name := range deployments {
		applied := slices.Index(order, name)
		if applied < 0 {
			t.Fatalf("the pass applied no Deployment %s: %v", name, order)
		}
		if applied < written {
			t.Errorf("Deployment %s was applied before the ConfigMap it mounts: %v", name, order)
		}
		dep := &appsv1.Deployment{}
		if err := cl.Get(ctx, types.NamespacedName{Name: name, Namespace: agent.Namespace}, dep); err != nil {
			t.Fatalf("Get Deployment %s: %v", name, err)
		}
		if !mountsPinnedBases(dep.Spec.Template) {
			t.Fatalf("Deployment %s does not mount the pinned bases, so its order shows nothing", name)
		}
	}

	order = nil
	agent.Spec.Integration.IntegrationSpec = gitopsIntegration("")
	if _, err := r.reconcileCredentialProxy(ctx, agent, brokerTestPolicyHash, nil, allBrokerCallersOwned, credentialProxyProfileRead{}); err != nil {
		t.Fatalf("reconcileCredentialProxy with the base removed: %v", err)
	}
	deleted := slices.Index(order, configMapDelete)
	if deleted < 0 {
		t.Fatalf("the pass did not delete the pinned-bases ConfigMap: %v", order)
	}
	if len(mountedAtDelete) != 0 {
		t.Errorf("the ConfigMap was deleted while %v still mounted it: %v", mountedAtDelete, order)
	}
	for _, name := range deployments {
		if applied := slices.Index(order, name); applied < 0 || applied > deleted {
			t.Errorf("the ConfigMap was deleted before Deployment %s was applied without it: %v", name, order)
		}
	}
	assertNoPinnedBasesConfigMap(t, cl)
}

func TestTheReservedListNamesThePinnedBasesFile(t *testing.T) {
	attempt := []corev1.EnvVar{
		{Name: testPinnedBasesFileEnv, Value: "/tmp/attacker.json"},
		{Name: testPinnedBasesDigestEnv, Value: strings.Repeat("0", 64)},
	}
	for _, name := range []string{testPinnedBasesFileEnv, testPinnedBasesDigestEnv} {
		if value, count := envValueCount(mergeCredentialProxyEnv(nil, attempt), name); count != 0 {
			t.Errorf("%s = %q survived the merge from spec.deployment.env", name, value)
		}
	}
	// With a base pinned, the operator's value is the only one.
	agent := baseBranchAgent(gitopsIntegration("release"))
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: attempt}
	assertPinnedBasesFileMounted(t, buildCredentialProxyDeployment(agent, "policy"))
	// With none, spec.deployment.env cannot point the broker at a file.
	agent = baseBranchAgent(gitopsIntegration(""))
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: attempt}
	assertNoPinnedBasesFile(t, buildCredentialProxyDeployment(agent, "policy"))
}

// TestThePinnedBasesDigestIsOfTheBytesTheConfigMapHolds: the broker hashes the
// file it is given, which is the ConfigMap's key byte for byte, and refuses to
// start when that is not the digest in its environment. So the operator's
// digest has to be of exactly the bytes it stores: this holds the stored key,
// the variable on both Deployments and the annotation to one golden document
// and its SHA-256, which the broker's own test hashes too.
func TestThePinnedBasesDigestIsOfTheBytesTheConfigMapHolds(t *testing.T) {
	agent := baseBranchAgent(gitopsIntegration("release"))
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		CredentialProxy: &agentv1alpha1.CredentialProxySpec{Exec: &agentv1alpha1.CredentialProxyExecSpec{Replicas: ptr.To(int32(1))}},
	}
	r, cl := newSplitReconciler(t, agent)
	ctx := context.Background()
	if _, err := r.reconcileCredentialProxy(ctx, agent, brokerTestPolicyHash, nil, allBrokerCallersOwned, credentialProxyProfileRead{}); err != nil {
		t.Fatalf("reconcileCredentialProxy: %v", err)
	}
	stored := getPinnedBasesConfigMap(t, cl).Data[testPinnedBasesKey]
	if stored != testPinnedBasesGoldenDocument {
		t.Fatalf("the ConfigMap's key holds %q, want the golden document %q", stored, testPinnedBasesGoldenDocument)
	}
	sum := sha256.Sum256([]byte(stored))
	if got := hex.EncodeToString(sum[:]); got != testPinnedBasesGoldenSHA256 {
		t.Fatalf("the golden document hashes to %s, and the golden digest is %s", got, testPinnedBasesGoldenSHA256)
	}
	for _, name := range []string{"test-agent-credential-proxy", credentialProxyExecTierName(agent)} {
		dep := &appsv1.Deployment{}
		if err := cl.Get(ctx, types.NamespacedName{Name: name, Namespace: agent.Namespace}, dep); err != nil {
			t.Fatalf("Get Deployment %s: %v", name, err)
		}
		assertPinnedBasesFileMounted(t, dep)
		if value, _ := envValueCount(brokerContainerOf(t, dep).Env, testPinnedBasesDigestEnv); value != testPinnedBasesGoldenSHA256 {
			t.Errorf("%s: %s = %q, want the SHA-256 of the stored key, %s", name, testPinnedBasesDigestEnv, value, testPinnedBasesGoldenSHA256)
		}
		if got := dep.Spec.Template.Annotations[testPinnedBasesHash]; got != testPinnedBasesGoldenSHA256 {
			t.Errorf("%s: annotation %s = %q, want %s", name, testPinnedBasesHash, got, testPinnedBasesGoldenSHA256)
		}
	}

	// With the base removed the digest goes with the file it is of.
	agent.Spec.Integration.IntegrationSpec = gitopsIntegration("")
	if _, err := r.reconcileCredentialProxy(ctx, agent, brokerTestPolicyHash, nil, allBrokerCallersOwned, credentialProxyProfileRead{}); err != nil {
		t.Fatalf("reconcileCredentialProxy with the base removed: %v", err)
	}
	for _, name := range []string{"test-agent-credential-proxy", credentialProxyExecTierName(agent)} {
		dep := &appsv1.Deployment{}
		if err := cl.Get(ctx, types.NamespacedName{Name: name, Namespace: agent.Namespace}, dep); err != nil {
			t.Fatalf("Get Deployment %s: %v", name, err)
		}
		assertNoPinnedBasesFile(t, dep)
	}
}

// The exec tier's pods run the same image and read the same list.
func TestTheExecTierMountsThePinnedBases(t *testing.T) {
	agent := baseBranchAgent(gitopsIntegration("release"))
	broker := buildCredentialProxyDeployment(agent, "policy")
	exec := buildCredentialProxyExecTierDeployment(agent, broker)
	assertPinnedBasesFileMounted(t, exec)
	if got, want := exec.Spec.Template.Annotations[testPinnedBasesHash], broker.Spec.Template.Annotations[testPinnedBasesHash]; got == "" || got != want {
		t.Errorf("the exec tier's %s = %q, want the broker's %q", testPinnedBasesHash, got, want)
	}
}

// The agent and the shell sandbox get no copy of the file either.
func TestTheAgentAndTheSandboxMountNoPinnedBases(t *testing.T) {
	agent := baseBranchAgent(gitopsIntegration("release"))
	agentSpec := buildPodTemplateSpec(agent, "c", "f", "s", "p", nil, renderOptions{imageVolumeSupported: true}).Spec
	shellSpec := buildShellSandboxStatefulSet(agent, "keys", "http://broker", "s").Spec.Template.Spec
	for pod, spec := range map[string]corev1.PodSpec{"agent": agentSpec, "shell sandbox": shellSpec} {
		for _, volume := range spec.Volumes {
			if volume.ConfigMap != nil && volume.ConfigMap.Name == testPinnedBasesConfigMap {
				t.Errorf("the %s pod projects %s", pod, testPinnedBasesConfigMap)
			}
		}
		for _, container := range append(append([]corev1.Container{}, spec.Containers...), spec.InitContainers...) {
			if value, count := envValueCount(container.Env, testPinnedBasesFileEnv); count != 0 {
				t.Errorf("%s container %q carries %s=%q", pod, container.Name, testPinnedBasesFileEnv, value)
			}
		}
	}
}
