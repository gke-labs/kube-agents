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
	"fmt"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	seedTestNonce      = "abcd1234efgh"
	seedTestStateHex   = "1111111111111111111111111111111111111111111111111111111111111111"
	seedTestReportHex  = "2222222222222222222222222222222222222222222222222222222222222222"
	seedTestImageHex   = "3333333333333333333333333333333333333333333333333333333333333333"
	seedTestValidLine  = "state-seed=" + seedTestStateHex + " report-seed=" + seedTestReportHex + " ledger=120@1700000000 guards=64@1700000001 report=0@0"
	seedTestNode       = "node-a"
	seedTestSandboxImg = "reg.example/proj/agent-sandbox:v1.2.3"
)

var seedTestNow = time.Unix(1_800_000_000, 0)

type seedFixture struct {
	t     *testing.T
	r     *PlatformAgentReconciler
	cl    client.Client
	agent *agentv1alpha1.PlatformAgent
}

func seedAgent(request string) *agentv1alpha1.PlatformAgent {
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "pa", Namespace: "ns", UID: "pa-uid"}}
	if request != "" {
		agent.Annotations = map[string]string{reportSeedRequestAnnotation: request}
	}
	return agent
}

func seedClaim(modes ...corev1.PersistentVolumeAccessMode) *corev1.PersistentVolumeClaim {
	return &corev1.PersistentVolumeClaim{
		ObjectMeta: metav1.ObjectMeta{Name: "data-pa-shell-0", Namespace: "ns"},
		Spec:       corev1.PersistentVolumeClaimSpec{AccessModes: modes},
	}
}

func seedSandboxPod() *corev1.Pod {
	return &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name: "pa-shell-0", Namespace: "ns",
			OwnerReferences: []metav1.OwnerReference{{APIVersion: "apps/v1", Kind: "StatefulSet", Name: "pa-shell", UID: "sts-uid", Controller: ptr.To(true)}},
		},
		Spec: corev1.PodSpec{
			NodeName:   seedTestNode,
			Containers: []corev1.Container{{Name: shellSandboxContainerName, Image: seedTestSandboxImg}},
			Volumes: []corev1.Volume{{Name: "data", VolumeSource: corev1.VolumeSource{
				PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: "data-pa-shell-0"},
			}}},
		},
		Status: corev1.PodStatus{
			Phase: corev1.PodRunning,
			ContainerStatuses: []corev1.ContainerStatus{{
				Name:    shellSandboxContainerName,
				ImageID: "reg.example/proj/agent-sandbox@sha256:" + seedTestImageHex,
				State:   corev1.ContainerState{Running: &corev1.ContainerStateRunning{}},
			}},
		},
	}
}

func seedSandboxStatefulSet() *appsv1.StatefulSet {
	return &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{
			Name: "pa-shell", Namespace: "ns", UID: "sts-uid",
			OwnerReferences: []metav1.OwnerReference{{
				APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: "pa", UID: "pa-uid", Controller: ptr.To(true),
			}},
		},
		Spec: appsv1.StatefulSetSpec{Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{
			Containers: []corev1.Container{{Name: shellSandboxContainerName, Image: seedTestSandboxImg}},
		}}},
	}
}

// seedUIDs gives each created object a UID, as the API server does and the
// fake client does not, so the tests can tell a pod the operator created from
// one made in its place.
func seedUIDs(next interceptor.Funcs) interceptor.Funcs {
	n := 0
	inner := next.Create
	next.Create = func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
		// A test's own Create runs first; one that refused the object, or
		// created it (it has a resourceVersion), is the whole answer.
		if inner != nil {
			if err := inner(ctx, c, obj, opts...); err != nil || obj.GetResourceVersion() != "" {
				return err
			}
		}
		if obj.GetUID() == "" {
			n++
			obj.SetUID(types.UID(fmt.Sprintf("created-%d", n)))
		}
		return c.Create(ctx, obj, opts...)
	}
	return next
}

func newSeedFixture(t *testing.T, agent *agentv1alpha1.PlatformAgent, objs ...client.Object) *seedFixture {
	return newSeedFixtureWith(t, interceptor.Funcs{}, agent, objs...)
}

func newSeedFixtureWith(t *testing.T, funcs interceptor.Funcs, agent *agentv1alpha1.PlatformAgent, objs ...client.Object) *seedFixture {
	t.Helper()
	scheme := setupScheme()
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(append([]client.Object{agent, seedSandboxStatefulSet()}, objs...)...).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(seedUIDs(funcs)).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	r.nowFn = func() time.Time { return seedTestNow }
	f := &seedFixture{t: t, r: r, cl: cl}
	f.reload()
	return f
}

func (f *seedFixture) reload() {
	f.t.Helper()
	agent := &agentv1alpha1.PlatformAgent{}
	if err := f.cl.Get(context.Background(), types.NamespacedName{Namespace: "ns", Name: "pa"}, agent); err != nil {
		f.t.Fatal(err)
	}
	f.agent = agent
}

func (f *seedFixture) pass() time.Duration {
	f.t.Helper()
	f.reload()
	d, err := f.r.reconcileReportSeedGrant(context.Background(), f.agent)
	if err != nil {
		f.t.Fatalf("reconcileReportSeedGrant: %v", err)
	}
	f.reload()
	return d
}

func (f *seedFixture) hashPod() *corev1.Pod {
	pod := &corev1.Pod{}
	err := f.cl.Get(context.Background(), types.NamespacedName{Namespace: "ns", Name: "pa-report-seed-hash"}, pod)
	if apierrors.IsNotFound(err) {
		return nil
	} else if err != nil {
		f.t.Fatal(err)
	}
	return pod
}

func (f *seedFixture) hashPolicy() *networkingv1.NetworkPolicy {
	np := &networkingv1.NetworkPolicy{}
	err := f.cl.Get(context.Background(), types.NamespacedName{Namespace: "ns", Name: "pa-report-seed-hash"}, np)
	if apierrors.IsNotFound(err) {
		return nil
	} else if err != nil {
		f.t.Fatal(err)
	}
	return np
}

func (f *seedFixture) grant() *corev1.Secret {
	s := &corev1.Secret{}
	err := f.cl.Get(context.Background(), types.NamespacedName{Namespace: "ns", Name: "pa-report-seed-grant"}, s)
	if apierrors.IsNotFound(err) {
		return nil
	} else if err != nil {
		f.t.Fatal(err)
	}
	return s
}

func (f *seedFixture) condition() *metav1.Condition {
	return meta.FindStatusCondition(f.agent.Status.Conditions, reportSeedGrantedConditionType)
}

// finishHash marks the hash pod as exited with code and message.
func (f *seedFixture) finishHash(phase corev1.PodPhase, code int32, msg string) {
	f.t.Helper()
	pod := f.hashPod()
	if pod == nil {
		f.t.Fatal("no hash pod to finish")
	}
	pod.Status.Phase = phase
	pod.Status.ContainerStatuses = []corev1.ContainerStatus{{
		Name: reportSeedHashContainer,
		State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{
			ExitCode: code, Message: msg, FinishedAt: metav1.Time{Time: seedTestNow},
		}},
	}}
	pod.Status.StartTime = &metav1.Time{Time: seedTestNow}
	if err := f.cl.Status().Update(context.Background(), pod); err != nil {
		f.t.Fatal(err)
	}
}

func (f *seedFixture) wantRefused(reason string) {
	f.t.Helper()
	cond := f.condition()
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != reason {
		f.t.Fatalf("condition = %+v, want False/%s", cond, reason)
	}
	if f.grant() != nil {
		f.t.Fatal("a grant Secret was written")
	}
	if f.hashPod() != nil || f.hashPolicy() != nil {
		f.t.Fatal("the hash pod or its policy was left behind")
	}
}

// Trigger, pod, valid message, then the Secret with the exact JSON, the
// condition with the digests, the nonce recorded and the pod and policy gone.
func TestReportSeedGrantMintsFromAValidHash(t *testing.T) {
	f := newSeedFixture(t, seedAgent("upgrade-retrospective@"+seedTestNonce), seedClaim(corev1.ReadWriteOnce), seedSandboxPod())
	if d := f.pass(); d != reportSeedPollInterval {
		t.Errorf("requeue = %s, want %s while hashing", d, reportSeedPollInterval)
	}
	if f.hashPod() == nil || f.hashPolicy() == nil {
		t.Fatal("the first pass did not create the hash pod and its policy")
	}
	if c := f.condition(); c == nil || c.Status != metav1.ConditionUnknown || c.Reason != reportSeedReasonHashing {
		t.Fatalf("condition = %+v, want Unknown/Hashing", c)
	}
	if f.agent.Status.ReportSeedHandledNonce != "" {
		t.Fatal("the nonce was recorded before the hash finished")
	}
	f.finishHash(corev1.PodSucceeded, 0, seedTestValidLine+"\n")
	if d := f.pass(); d != reportSeedGrantTTL {
		t.Errorf("requeue = %s, want %s (the grant's expiry)", d, reportSeedGrantTTL)
	}
	s := f.grant()
	if s == nil {
		t.Fatal("no grant Secret")
	}
	if !metav1.IsControlledBy(s, f.agent) {
		t.Error("the grant Secret is not controlled by the PlatformAgent")
	}
	want := `{"stream":"upgrade-retrospective","nonce":"` + seedTestNonce + `","not_after":1800003600,"records":{"state-seed":"` + seedTestStateHex + `","report-seed":"` + seedTestReportHex + `"}}`
	if got := string(s.Data["upgrade-retrospective"]); got != want || len(s.Data) != 1 {
		t.Errorf("grant = %q (keys %d), want %q", got, len(s.Data), want)
	}
	c := f.condition()
	if c == nil || c.Status != metav1.ConditionTrue || c.Reason != reportSeedReasonGranted {
		t.Fatalf("condition = %+v, want True/Granted", c)
	}
	for _, part := range []string{seedTestStateHex, seedTestReportHex, "ledger=120@1700000000", "guards=64@1700000001", "report=0@0"} {
		if !strings.Contains(c.Message, part) {
			t.Errorf("condition message %q lacks %q", c.Message, part)
		}
	}
	if f.agent.Status.ReportSeedHandledNonce != seedTestNonce {
		t.Errorf("handled nonce = %q", f.agent.Status.ReportSeedHandledNonce)
	}
	if f.hashPod() != nil || f.hashPolicy() != nil {
		t.Error("the hash pod or its policy is still there after the mint")
	}
}

// A request whose nonce is the handled one starts nothing.
func TestReportSeedGrantIgnoresARepeatedNonce(t *testing.T) {
	agent := seedAgent("upgrade-retrospective@" + seedTestNonce)
	agent.Status.ReportSeedHandledNonce = seedTestNonce
	f := newSeedFixture(t, agent, seedClaim(corev1.ReadWriteOnce), seedSandboxPod())
	f.pass()
	if f.hashPod() != nil || f.hashPolicy() != nil || f.grant() != nil {
		t.Fatal("a repeated nonce started a hash or wrote a grant")
	}
	if f.condition() != nil {
		t.Errorf("a repeated nonce set the condition: %+v", f.condition())
	}
}

func TestReportSeedGrantRefusesAnotherStream(t *testing.T) {
	f := newSeedFixture(t, seedAgent("fleet-health@"+seedTestNonce), seedClaim(corev1.ReadWriteOnce), seedSandboxPod())
	f.pass()
	f.wantRefused(reportSeedReasonStreamNotMintable)
	if f.agent.Status.ReportSeedHandledNonce != seedTestNonce {
		t.Error("the refused request's nonce was not recorded")
	}
}

func TestReportSeedGrantRefusesAMalformedRequest(t *testing.T) {
	for _, value := range []string{"upgrade-retrospective", "upgrade-retrospective@short", "upgrade-retrospective@UPPERCASE1", "upgrade-retrospective@" + seedTestNonce + "@x", "@" + seedTestNonce} {
		f := newSeedFixture(t, seedAgent(value), seedClaim(corev1.ReadWriteOnce), seedSandboxPod())
		f.pass()
		f.wantRefused(reportSeedReasonRequestInvalid)
		if f.agent.Status.ReportSeedHandledNonce != "" {
			t.Errorf("%q: a nonce was recorded", value)
		}
	}
}

// A message that is not exactly one digest line, or a non-zero exit, writes no
// grant, and the raw message never reaches status.
func TestReportSeedGrantRefusesABadHashOutput(t *testing.T) {
	long := strings.Repeat("9", 30)
	for name, tc := range map[string]struct {
		code   int32
		phase  corev1.PodPhase
		msg    string
		reason string
	}{
		"empty":            {0, corev1.PodSucceeded, "", reportSeedReasonHashOutputInvalid},
		"leading text":     {0, corev1.PodSucceeded, "note " + seedTestValidLine, reportSeedReasonHashOutputInvalid},
		"trailing text":    {0, corev1.PodSucceeded, seedTestValidLine + " extra", reportSeedReasonHashOutputInvalid},
		"second line":      {0, corev1.PodSucceeded, seedTestValidLine + "\nsecret-marker", reportSeedReasonHashOutputInvalid},
		"two newlines":     {0, corev1.PodSucceeded, seedTestValidLine + "\n\n", reportSeedReasonHashOutputInvalid},
		"carriage return":  {0, corev1.PodSucceeded, seedTestValidLine + "\r", reportSeedReasonHashOutputInvalid},
		"uppercase digest": {0, corev1.PodSucceeded, strings.Replace(seedTestValidLine, seedTestStateHex, strings.ToUpper(strings.Repeat("a", 64)), 1), reportSeedReasonHashOutputInvalid},
		"short digest":     {0, corev1.PodSucceeded, strings.Replace(seedTestValidLine, seedTestStateHex, seedTestStateHex[:63], 1), reportSeedReasonHashOutputInvalid},
		"overflow":         {0, corev1.PodSucceeded, strings.Replace(seedTestValidLine, "ledger=120", "ledger="+long, 1), reportSeedReasonHashOutputInvalid},
		"negative":         {0, corev1.PodSucceeded, strings.Replace(seedTestValidLine, "ledger=120", "ledger=-120", 1), reportSeedReasonHashOutputInvalid},
		"non-zero exit":    {1, corev1.PodFailed, seedTestValidLine, reportSeedReasonHashFailed},
		"zero but failed":  {0, corev1.PodFailed, seedTestValidLine, reportSeedReasonHashFailed},
		"succeeded code 2": {2, corev1.PodSucceeded, seedTestValidLine, reportSeedReasonHashFailed},
	} {
		t.Run(name, func(t *testing.T) {
			f := newSeedFixture(t, seedAgent("upgrade-retrospective@"+seedTestNonce), seedClaim(corev1.ReadWriteOnce), seedSandboxPod())
			f.pass()
			f.finishHash(tc.phase, tc.code, tc.msg)
			f.pass()
			f.wantRefused(tc.reason)
			if strings.Contains(f.condition().Message, "secret-marker") || strings.Contains(f.condition().Message, "note ") {
				t.Error("the raw termination message reached status")
			}
			if f.agent.Status.ReportSeedHandledNonce != seedTestNonce {
				t.Error("the nonce was not recorded")
			}
		})
	}
}

func TestReportSeedGrantRefusesReadWriteOncePod(t *testing.T) {
	f := newSeedFixture(t, seedAgent("upgrade-retrospective@"+seedTestNonce), seedClaim(corev1.ReadWriteOncePod), seedSandboxPod())
	f.pass()
	f.wantRefused(reportSeedReasonClaimReadWriteOnce)
}

func TestReportSeedGrantRefusesWithNoRunningSandbox(t *testing.T) {
	pending := seedSandboxPod()
	pending.Status.Phase = corev1.PodPending
	foreign := seedSandboxPod()
	foreign.OwnerReferences = nil
	noDigest := seedSandboxPod()
	noDigest.Status.ContainerStatuses[0].ImageID = "reg.example/proj/agent-sandbox:v1.2.3"
	for name, tc := range map[string]struct {
		pod    *corev1.Pod
		reason string
	}{
		"absent":      {nil, reportSeedReasonSandboxNotRunning},
		"pending":     {pending, reportSeedReasonSandboxNotRunning},
		"not the sts": {foreign, reportSeedReasonSandboxNotRunning},
		"no digest":   {noDigest, reportSeedReasonImageNotPinned},
	} {
		t.Run(name, func(t *testing.T) {
			objs := []client.Object{seedClaim(corev1.ReadWriteOnce)}
			if tc.pod != nil {
				objs = append(objs, tc.pod)
			}
			f := newSeedFixture(t, seedAgent("upgrade-retrospective@"+seedTestNonce), objs...)
			f.pass()
			f.wantRefused(tc.reason)
		})
	}
}

// Every hardening field of the hash pod, its pin to the sandbox's node, its
// image by digest, its exact argv, and its one read-only subPath mount.
func TestReportSeedHashPodSpec(t *testing.T) {
	f := newSeedFixture(t, seedAgent("upgrade-retrospective@"+seedTestNonce), seedClaim(corev1.ReadWriteOnce), seedSandboxPod())
	f.pass()
	pod := f.hashPod()
	if pod == nil {
		t.Fatal("no hash pod")
	}
	if !metav1.IsControlledBy(pod, f.agent) {
		t.Error("the hash pod is not controlled by the PlatformAgent")
	}
	if len(pod.Labels) != 1 || pod.Labels[reportSeedHashLabel] != "pa" {
		t.Errorf("labels = %v, want only the dedicated label", pod.Labels)
	}
	spec := pod.Spec
	if spec.NodeName != seedTestNode {
		t.Errorf("nodeName = %q", spec.NodeName)
	}
	if spec.AutomountServiceAccountToken == nil || *spec.AutomountServiceAccountToken {
		t.Error("automountServiceAccountToken is not false")
	}
	if spec.RestartPolicy != corev1.RestartPolicyNever {
		t.Errorf("restartPolicy = %q", spec.RestartPolicy)
	}
	if spec.ActiveDeadlineSeconds == nil || *spec.ActiveDeadlineSeconds != 120 {
		t.Errorf("activeDeadlineSeconds = %v", spec.ActiveDeadlineSeconds)
	}
	psc := spec.SecurityContext
	if psc == nil || psc.RunAsNonRoot == nil || !*psc.RunAsNonRoot || psc.RunAsUser == nil || *psc.RunAsUser != 1000 ||
		psc.RunAsGroup == nil || *psc.RunAsGroup != 1000 || psc.SeccompProfile == nil || psc.SeccompProfile.Type != corev1.SeccompProfileTypeRuntimeDefault {
		t.Errorf("pod securityContext = %+v", psc)
	}
	if len(spec.Containers) != 1 || len(spec.InitContainers) != 0 {
		t.Fatalf("containers = %d, init = %d", len(spec.Containers), len(spec.InitContainers))
	}
	c := spec.Containers[0]
	sc := c.SecurityContext
	switch {
	case sc == nil:
		t.Fatal("no container securityContext")
	case sc.RunAsNonRoot == nil || !*sc.RunAsNonRoot:
		t.Error("runAsNonRoot")
	case sc.RunAsUser == nil || *sc.RunAsUser != 1000 || sc.RunAsGroup == nil || *sc.RunAsGroup != 1000:
		t.Error("runAsUser/runAsGroup")
	case sc.ReadOnlyRootFilesystem == nil || !*sc.ReadOnlyRootFilesystem:
		t.Error("readOnlyRootFilesystem")
	case sc.AllowPrivilegeEscalation == nil || *sc.AllowPrivilegeEscalation:
		t.Error("allowPrivilegeEscalation")
	case sc.Capabilities == nil || !slices.Equal(sc.Capabilities.Drop, []corev1.Capability{"ALL"}) || len(sc.Capabilities.Add) != 0:
		t.Error("capabilities")
	case sc.SeccompProfile == nil || sc.SeccompProfile.Type != corev1.SeccompProfileTypeRuntimeDefault:
		t.Error("seccomp")
	}
	for _, res := range []corev1.ResourceList{c.Resources.Requests, c.Resources.Limits} {
		if res.Cpu().IsZero() || res.Memory().IsZero() {
			t.Errorf("resources = %+v, want CPU and memory requests and limits", c.Resources)
		}
	}
	if c.Resources.Limits.Memory().Value() > 512<<20 || c.Resources.Limits.Cpu().MilliValue() > 1000 {
		t.Errorf("limits %v are not small", c.Resources.Limits)
	}
	if c.TerminationMessagePolicy != corev1.TerminationMessageReadFile || c.TerminationMessagePath != "/dev/termination-log" {
		t.Errorf("termination message = %q at %q", c.TerminationMessagePolicy, c.TerminationMessagePath)
	}
	if want := "reg.example/proj/agent-sandbox@sha256:" + seedTestImageHex; c.Image != want {
		t.Errorf("image = %q, want %q", c.Image, want)
	}
	wantArgv := []string{"/usr/bin/python3", "-E", "-s", "/opt/defaults/skills/fleet-audit/scripts/upgrade_retrospective.py", "--export-digests", "/dev/termination-log"}
	if !slices.Equal(c.Command, wantArgv) || len(c.Args) != 0 {
		t.Errorf("command = %q args = %q, want %q", c.Command, c.Args, wantArgv)
	}
	for _, arg := range append(slices.Clone(c.Command), c.Args...) {
		if strings.HasPrefix(arg, "/opt/data") {
			t.Errorf("argv runs a path under /opt/data: %q", arg)
		}
	}
	if len(c.Env) != 0 || len(c.EnvFrom) != 0 {
		t.Errorf("env = %v", c.Env)
	}
	wantMount := corev1.VolumeMount{Name: reportSeedHashVolume, MountPath: "/opt/data/upgrade-retrospective", SubPath: "upgrade-retrospective", ReadOnly: true}
	if len(c.VolumeMounts) != 1 || !reflect.DeepEqual(c.VolumeMounts[0], wantMount) {
		t.Errorf("mounts = %+v, want only %+v", c.VolumeMounts, wantMount)
	}
	if len(spec.Volumes) != 1 || spec.Volumes[0].PersistentVolumeClaim == nil ||
		spec.Volumes[0].PersistentVolumeClaim.ClaimName != "data-pa-shell-0" || !spec.Volumes[0].PersistentVolumeClaim.ReadOnly {
		t.Errorf("volumes = %+v, want the sandbox data claim read-only", spec.Volumes)
	}
}

func TestReportSeedPinnedImage(t *testing.T) {
	for _, tc := range []struct{ template, id, want string }{
		{"reg.example/a/sandbox:v1", "reg.example/a/sandbox@sha256:" + seedTestImageHex, "reg.example/a/sandbox@sha256:" + seedTestImageHex},
		{"reg.example:5000/a/sandbox", "docker-pullable://reg.example:5000/a/sandbox@sha256:" + seedTestImageHex, "reg.example:5000/a/sandbox@sha256:" + seedTestImageHex},
		{"reg.example/a/sandbox@sha256:" + strings.Repeat("4", 64), "reg.example/a/sandbox@sha256:" + seedTestImageHex, "reg.example/a/sandbox@sha256:" + seedTestImageHex},
		// A bare digest names no repository to check.
		{"reg.example/a/sandbox:v1", "sha256:" + seedTestImageHex, ""},
		// The running image is from another repository than the template's.
		{"reg.example/a/sandbox:v1", "other.example/a/sandbox@sha256:" + seedTestImageHex, ""},
		{"reg.example/a/sandbox:v1", "reg.example/a/sandbox-x@sha256:" + seedTestImageHex, ""},
		{"reg.example/a/sandbox:v1", "reg.example/a/sandbox:v1", ""},
		{"reg.example/a/sandbox:v1", "", ""},
		{"", "reg.example/a/sandbox@sha256:" + seedTestImageHex, ""},
	} {
		sts := seedSandboxStatefulSet()
		sts.Spec.Template.Spec.Containers[0].Image = tc.template
		pod := seedSandboxPod()
		pod.Spec.Containers[0].Image = "attacker.example/x:latest"
		pod.Status.ContainerStatuses[0].ImageID = tc.id
		got, ok := reportSeedPinnedImage(sts, pod)
		if got != tc.want || ok != (tc.want != "") {
			t.Errorf("(%q, %q) = %q %v, want %q", tc.template, tc.id, got, ok, tc.want)
		}
	}
}

// The policy selects the hash pod by its dedicated label alone, denies both
// directions with no rule, and goes with the pod.
func TestReportSeedHashNetworkPolicyDeniesAllAndIsRemoved(t *testing.T) {
	f := newSeedFixture(t, seedAgent("upgrade-retrospective@"+seedTestNonce), seedClaim(corev1.ReadWriteOnce), seedSandboxPod())
	f.pass()
	np := f.hashPolicy()
	if np == nil {
		t.Fatal("no policy")
	}
	if !metav1.IsControlledBy(np, f.agent) {
		t.Error("the policy is not controlled by the PlatformAgent")
	}
	sel := np.Spec.PodSelector
	if len(sel.MatchExpressions) != 0 || len(sel.MatchLabels) != 1 || sel.MatchLabels[reportSeedHashLabel] != "pa" {
		t.Errorf("podSelector = %+v", sel)
	}
	if !slices.Equal(np.Spec.PolicyTypes, []networkingv1.PolicyType{networkingv1.PolicyTypeIngress, networkingv1.PolicyTypeEgress}) {
		t.Errorf("policyTypes = %v", np.Spec.PolicyTypes)
	}
	if len(np.Spec.Ingress) != 0 || len(np.Spec.Egress) != 0 {
		t.Errorf("rules: ingress %v egress %v", np.Spec.Ingress, np.Spec.Egress)
	}
	f.finishHash(corev1.PodFailed, 1, "")
	f.pass()
	if f.hashPolicy() != nil || f.hashPod() != nil {
		t.Error("the policy or pod outlived the hash")
	}
}

// A pod at the hash pod's name that the PlatformAgent does not control is
// neither read nor removed.
func TestReportSeedGrantLeavesAForeignHashPod(t *testing.T) {
	foreign := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{
		Name: "pa-report-seed-hash", Namespace: "ns",
		Annotations: map[string]string{reportSeedNonceAnnotation: seedTestNonce},
	}, Status: corev1.PodStatus{Phase: corev1.PodSucceeded, ContainerStatuses: []corev1.ContainerStatus{{
		Name: reportSeedHashContainer, State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{Message: seedTestValidLine}},
	}}}}
	f := newSeedFixture(t, seedAgent("upgrade-retrospective@"+seedTestNonce), seedClaim(corev1.ReadWriteOnce), seedSandboxPod(), foreign)
	f.pass()
	if c := f.condition(); c == nil || c.Reason != reportSeedReasonObjectNotOwned {
		t.Fatalf("condition = %+v", c)
	}
	if f.grant() != nil {
		t.Error("a foreign pod's message minted a grant")
	}
	if f.hashPod() == nil {
		t.Error("the foreign pod was deleted")
	}
}

// After not_after the key goes: the whole Secret when it was the only key,
// the key alone otherwise.
func TestReportSeedGrantExpires(t *testing.T) {
	f := newSeedFixture(t, seedAgent("upgrade-retrospective@"+seedTestNonce), seedClaim(corev1.ReadWriteOnce), seedSandboxPod())
	f.pass()
	f.finishHash(corev1.PodSucceeded, 0, seedTestValidLine)
	f.pass()
	if f.grant() == nil {
		t.Fatal("no grant minted")
	}
	f.r.nowFn = func() time.Time { return seedTestNow.Add(reportSeedGrantTTL - time.Second) }
	if d := f.pass(); d != time.Second || f.grant() == nil {
		t.Fatalf("before not_after: requeue %s, grant present %v", d, f.grant() != nil)
	}
	f.r.nowFn = func() time.Time { return seedTestNow.Add(reportSeedGrantTTL) }
	f.pass()
	if f.grant() != nil {
		t.Error("the grant Secret outlived not_after")
	}
	if c := f.condition(); c == nil || c.Reason != reportSeedReasonGrantExpired || c.Status != metav1.ConditionFalse {
		t.Errorf("condition = %+v, want False/GrantExpired", c)
	}
	if f.hashPod() != nil {
		t.Error("expiry with the nonce handled started a hash")
	}

	// A Secret with another key keeps it.
	other := seedAgent("")
	g := newSeedFixture(t, other)
	secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "pa-report-seed-grant", Namespace: "ns"}, Data: map[string][]byte{
		"upgrade-retrospective": []byte(`{"stream":"upgrade-retrospective","nonce":"` + seedTestNonce + `","not_after":1700000000,"records":{}}`),
		"other":                 []byte("x"),
	}}
	if err := controllerRefForTest(g, secret); err != nil {
		t.Fatal(err)
	}
	g.pass()
	s := g.grant()
	if s == nil {
		t.Fatal("the Secret with another key was deleted")
	}
	if _, ok := s.Data["upgrade-retrospective"]; ok || string(s.Data["other"]) != "x" {
		t.Errorf("data after expiry = %v", s.Data)
	}
}

func controllerRefForTest(f *seedFixture, obj client.Object) error {
	obj.SetOwnerReferences([]metav1.OwnerReference{{
		APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: f.agent.Name, UID: f.agent.UID,
		Controller: ptr.To(true), BlockOwnerDeletion: ptr.To(true),
	}})
	return f.cl.Create(context.Background(), obj)
}

// The grant reaches agent-api-auth alone: an optional Secret volume mounted
// read-only as a directory at the fixed path, with no environment variable
// naming it.
func TestReportSeedGrantMountIsOnAgentAPIAuthOnly(t *testing.T) {
	agent := seedAgent("")
	tmpl := buildDeployment(agent, "", "", "", "", nil, renderOptions{}).Spec.Template.Spec
	var vol *corev1.Volume
	for i := range tmpl.Volumes {
		if tmpl.Volumes[i].Name == reportSeedGrantVolume {
			if vol != nil {
				t.Fatal("two grant volumes")
			}
			vol = &tmpl.Volumes[i]
		}
	}
	if vol == nil || vol.Secret == nil {
		t.Fatalf("grant volume = %+v", vol)
	}
	if vol.Secret.SecretName != "pa-report-seed-grant" || vol.Secret.Optional == nil || !*vol.Secret.Optional || len(vol.Secret.Items) != 0 {
		t.Errorf("grant volume source = %+v, want the optional Secret pa-report-seed-grant with every key", vol.Secret)
	}
	found := false
	for _, c := range slices.Concat(tmpl.InitContainers, tmpl.Containers) {
		for _, e := range c.Env {
			if e.Name == "AUDIT_REPORT_SEED_GRANT_DIR" {
				t.Errorf("container %s carries AUDIT_REPORT_SEED_GRANT_DIR", c.Name)
			}
		}
		for _, m := range c.VolumeMounts {
			if m.Name != reportSeedGrantVolume && m.MountPath != reportSeedGrantMountPath {
				continue
			}
			if c.Name != agentAPIAuthContainerName {
				t.Errorf("container %s mounts the grant", c.Name)
				continue
			}
			found = true
			want := corev1.VolumeMount{Name: reportSeedGrantVolume, MountPath: "/var/run/secrets/kubeagents/report-seed-grant", ReadOnly: true}
			if !reflect.DeepEqual(m, want) {
				t.Errorf("agent-api-auth grant mount = %+v, want %+v", m, want)
			}
		}
	}
	if !found {
		t.Error("agent-api-auth does not mount the grant")
	}
	if !GatewayVolumeNameReserved(agent, reportSeedGrantVolume) {
		t.Error("the grant volume's name is not reserved")
	}
}

// The listener reads the grant from its fixed path only, so the operator's
// render of agent-api-auth carries no variable naming the directory.
func TestReportSeedGrantDirIsNotAnEnvironmentVariable(t *testing.T) {
	sidecar := buildAgentAPIAuthSidecar(seedAgent(""), "/opt/data")
	if _, ok := storeEnvValue(sidecar.Env, "AUDIT_REPORT_SEED_GRANT_DIR"); ok {
		t.Error("agent-api-auth carries AUDIT_REPORT_SEED_GRANT_DIR")
	}
}

func TestParseReportSeedDigestsAcceptsTheContract(t *testing.T) {
	d, ok := parseReportSeedDigests(seedTestValidLine)
	if !ok {
		t.Fatal("valid line refused")
	}
	if d.String() != seedTestValidLine {
		t.Errorf("render = %q", d.String())
	}
	if _, ok := parseReportSeedDigests(seedTestValidLine + "\n"); !ok {
		t.Error("one trailing newline refused")
	}
}

// A served CRD that predates status.reportSeedHandledNonce drops it; the
// request is still handled once, not on every pass.
func TestReportSeedGrantHandlesOnceWhenTheStatusFieldIsPruned(t *testing.T) {
	scheme := setupScheme()
	agent := seedAgent("fleet-health@" + seedTestNonce)
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, seedClaim(corev1.ReadWriteOnce), seedSandboxPod()).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(interceptor.Funcs{
			SubResourcePatch: func(ctx context.Context, c client.Client, sub string, obj client.Object, patch client.Patch, opts ...client.SubResourcePatchOption) error {
				if err := c.SubResource(sub).Patch(ctx, obj, patch, opts...); err != nil {
					return err
				}
				pa, ok := obj.(*agentv1alpha1.PlatformAgent)
				if !ok || pa.Status.ReportSeedHandledNonce == "" {
					return nil
				}
				pa.Status.ReportSeedHandledNonce = ""
				return c.Status().Update(ctx, pa)
			},
		}).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	r.nowFn = func() time.Time { return seedTestNow }
	f := &seedFixture{t: t, r: r, cl: cl}
	f.pass()
	f.wantRefused(reportSeedReasonStreamNotMintable)
	if f.agent.Status.ReportSeedHandledNonce != "" {
		t.Fatal("the interceptor did not prune the field")
	}
	before := f.agent.ResourceVersion
	f.pass()
	if f.agent.ResourceVersion != before {
		t.Error("a second pass wrote status again for a handled request")
	}
}

func seedRequest() *agentv1alpha1.PlatformAgent {
	return seedAgent("upgrade-retrospective@" + seedTestNonce)
}

func seedValidHashObjects() []client.Object {
	return []client.Object{seedClaim(corev1.ReadWriteOnce), seedSandboxPod()}
}

// wantNoGrantRecorded holds that the request was refused with reason, its
// nonce recorded, and no grant written.
func (f *seedFixture) wantNoGrantRecorded(reason string) {
	f.t.Helper()
	if c := f.condition(); c == nil || c.Status != metav1.ConditionFalse || c.Reason != reason {
		f.t.Fatalf("condition = %+v, want False/%s", c, reason)
	}
	if f.grant() != nil {
		f.t.Fatal("a grant Secret was written")
	}
	if f.agent.Status.ReportSeedHandledNonce != seedTestNonce {
		f.t.Errorf("handled nonce = %q, want %q", f.agent.Status.ReportSeedHandledNonce, seedTestNonce)
	}
}

// A pod made in the hash pod's place with a controller reference to the
// PlatformAgent and the request's nonce, which are both readable, is not one
// this operator created: its message is never minted.
func TestReportSeedGrantRefusesAForgedOwnedHashPod(t *testing.T) {
	forged := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name: "pa-report-seed-hash", Namespace: "ns", UID: "forged-uid",
			Annotations: map[string]string{reportSeedNonceAnnotation: seedTestNonce},
			OwnerReferences: []metav1.OwnerReference{{
				APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: "pa", UID: "pa-uid", Controller: ptr.To(true),
			}},
		},
		Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: reportSeedHashContainer, Image: "x"}}},
		Status: corev1.PodStatus{Phase: corev1.PodSucceeded, ContainerStatuses: []corev1.ContainerStatus{{
			Name: reportSeedHashContainer, State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{
				Message: seedTestValidLine, FinishedAt: metav1.Time{Time: seedTestNow},
			}},
		}}},
	}
	f := newSeedFixture(t, seedRequest(), append(seedValidHashObjects(), forged)...)
	f.pass()
	f.wantNoGrantRecorded(reportSeedReasonHashFailed)
}

// A pod created under the name between the read and the create is not the
// operator's: the create's AlreadyExists is a refusal, not a pod to wait on.
func TestReportSeedGrantRefusesWhenTheCreateFindsAPod(t *testing.T) {
	f := newSeedFixtureWith(t, interceptor.Funcs{
		Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
			if _, ok := obj.(*corev1.Pod); ok {
				return apierrors.NewAlreadyExists(corev1.Resource("pods"), obj.GetName())
			}
			return c.Create(ctx, obj, opts...)
		},
	}, seedRequest(), seedValidHashObjects()...)
	f.pass()
	f.wantNoGrantRecorded(reportSeedReasonObjectNotOwned)
}

// The pod this operator created, replaced under the same name by another
// with the same nonce and owner, is refused on its UID.
func TestReportSeedGrantRefusesAReplacedHashPod(t *testing.T) {
	f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
	f.pass()
	pod := f.hashPod()
	if err := f.cl.Delete(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
	pod.ResourceVersion = ""
	pod.UID = "replacement-uid"
	if err := f.cl.Create(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
	f.finishHash(corev1.PodSucceeded, 0, seedTestValidLine)
	f.pass()
	f.wantNoGrantRecorded(reportSeedReasonObjectNotOwned)
}

// A record lost to an operator restart is a failed hash, not trust.
func TestReportSeedGrantRefusesAHashPodItHasNoRecordOf(t *testing.T) {
	f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
	f.pass()
	f.finishHash(corev1.PodSucceeded, 0, seedTestValidLine)
	f.r = &PlatformAgentReconciler{Client: f.cl, Scheme: f.r.Scheme, nowFn: f.r.nowFn}
	f.pass()
	f.wantNoGrantRecorded(reportSeedReasonHashFailed)
}

// The pod the operator created, with its spec changed after the create, is
// refused before its message is read.
func TestReportSeedGrantRefusesAHashPodWhoseSpecChanged(t *testing.T) {
	for name, mutate := range map[string]func(*corev1.PodSpec){
		"image":            func(s *corev1.PodSpec) { s.Containers[0].Image = "reg.example/other@sha256:" + seedTestImageHex },
		"command":          func(s *corev1.PodSpec) { s.Containers[0].Command = []string{"/bin/sh", "-c", "echo"} },
		"args":             func(s *corev1.PodSpec) { s.Containers[0].Args = []string{"--x"} },
		"second container": func(s *corev1.PodSpec) { s.Containers = append(s.Containers, corev1.Container{Name: "x", Image: "x"}) },
		"init container":   func(s *corev1.PodSpec) { s.InitContainers = []corev1.Container{{Name: "x", Image: "x"}} },
		"ephemeral": func(s *corev1.PodSpec) {
			s.EphemeralContainers = []corev1.EphemeralContainer{{EphemeralContainerCommon: corev1.EphemeralContainerCommon{Name: "x", Image: "x"}}}
		},
		"mount writable": func(s *corev1.PodSpec) { s.Containers[0].VolumeMounts[0].ReadOnly = false },
		"mount subPath":  func(s *corev1.PodSpec) { s.Containers[0].VolumeMounts[0].SubPath = "" },
		"volume":         func(s *corev1.PodSpec) { s.Volumes[0].PersistentVolumeClaim.ClaimName = "other" },
		"volume rw":      func(s *corev1.PodSpec) { s.Volumes[0].PersistentVolumeClaim.ReadOnly = false },
		"extra volume":   func(s *corev1.PodSpec) { s.Volumes = append(s.Volumes, corev1.Volume{Name: "y"}) },
		"node":           func(s *corev1.PodSpec) { s.NodeName = "node-b" },
	} {
		t.Run(name, func(t *testing.T) {
			f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
			f.pass()
			pod := f.hashPod()
			mutate(&pod.Spec)
			if err := f.cl.Update(context.Background(), pod); err != nil {
				t.Fatal(err)
			}
			f.finishHash(corev1.PodSucceeded, 0, seedTestValidLine)
			f.pass()
			f.wantNoGrantRecorded(reportSeedReasonObjectNotOwned)
		})
	}
}

// The sandbox pod counts only as the operator's StatefulSet's replica, by
// UID, and the image is the repository that StatefulSet's template names.
func TestReportSeedGrantChecksTheSandboxStatefulSet(t *testing.T) {
	wrongOwnerUID := seedSandboxPod()
	wrongOwnerUID.OwnerReferences[0].UID = "other-sts-uid"
	otherRepo := seedSandboxPod()
	otherRepo.Status.ContainerStatuses[0].ImageID = "attacker.example/sandbox@sha256:" + seedTestImageHex
	otherRepoInSpec := seedSandboxPod()
	otherRepoInSpec.Spec.Containers[0].Image = "attacker.example/sandbox:v1"
	otherRepoInSpec.Status.ContainerStatuses[0].ImageID = "attacker.example/sandbox@sha256:" + seedTestImageHex
	bareDigest := seedSandboxPod()
	bareDigest.Status.ContainerStatuses[0].ImageID = "sha256:" + seedTestImageHex
	for name, tc := range map[string]struct {
		pod    *corev1.Pod
		sts    func(*appsv1.StatefulSet) bool // false deletes it
		reason string
	}{
		"owner UID":            {wrongOwnerUID, nil, reportSeedReasonSandboxNotRunning},
		"status repo":          {otherRepo, nil, reportSeedReasonImageNotPinned},
		"pod and status repo":  {otherRepoInSpec, nil, reportSeedReasonImageNotPinned},
		"bare digest":          {bareDigest, nil, reportSeedReasonImageNotPinned},
		"statefulset missing":  {seedSandboxPod(), func(*appsv1.StatefulSet) bool { return false }, reportSeedReasonSandboxNotRunning},
		"statefulset unowned":  {seedSandboxPod(), func(s *appsv1.StatefulSet) bool { s.OwnerReferences = nil; return true }, reportSeedReasonObjectNotOwned},
		"statefulset UID only": {seedSandboxPod(), func(s *appsv1.StatefulSet) bool { s.UID = "new-sts-uid"; return true }, reportSeedReasonSandboxNotRunning},
	} {
		t.Run(name, func(t *testing.T) {
			f := newSeedFixture(t, seedRequest(), seedClaim(corev1.ReadWriteOnce), tc.pod)
			if tc.sts != nil {
				sts := &appsv1.StatefulSet{}
				if err := f.cl.Get(context.Background(), types.NamespacedName{Namespace: "ns", Name: "pa-shell"}, sts); err != nil {
					t.Fatal(err)
				}
				if err := f.cl.Delete(context.Background(), sts); err != nil {
					t.Fatal(err)
				}
				if tc.sts(sts) {
					sts.ResourceVersion = ""
					if err := f.cl.Create(context.Background(), sts); err != nil {
						t.Fatal(err)
					}
				}
			}
			f.pass()
			f.wantRefused(tc.reason)
		})
	}
}

// A Secret at the grant's name that the PlatformAgent does not control is
// said on the condition on every pass, and no request is handled meanwhile.
func TestReportSeedGrantReportsAnUnownedGrantSecret(t *testing.T) {
	foreign := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "pa-report-seed-grant", Namespace: "ns"},
		Data: map[string][]byte{"upgrade-retrospective": []byte(`{"not_after":99999999999}`)}}
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{"no request": seedAgent(""), "request": seedRequest()} {
		t.Run(name, func(t *testing.T) {
			f := newSeedFixture(t, agent, append(seedValidHashObjects(), foreign.DeepCopy())...)
			f.pass()
			if c := f.condition(); c == nil || c.Status != metav1.ConditionFalse || c.Reason != reportSeedReasonObjectNotOwned {
				t.Fatalf("condition = %+v, want False/ObjectNotOwned", c)
			}
			if f.hashPod() != nil || f.agent.Status.ReportSeedHandledNonce != "" {
				t.Error("a request was handled while the grant Secret is not the operator's")
			}
			if s := f.grant(); s == nil || string(s.Data["upgrade-retrospective"]) != `{"not_after":99999999999}` {
				t.Error("the unowned Secret was changed")
			}
		})
	}
}

// writeReportSeedGrant refuses, and leaves alone, a Secret it does not control.
func TestWriteReportSeedGrantRefusesAnUnownedSecret(t *testing.T) {
	foreign := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "pa-report-seed-grant", Namespace: "ns"}, Data: map[string][]byte{"k": []byte("v")}}
	f := newSeedFixture(t, seedAgent(""), foreign)
	refused, err := f.r.writeReportSeedGrant(context.Background(), f.agent, []byte("{}"))
	if err != nil || refused == "" {
		t.Fatalf("refused %q err %v, want a refusal", refused, err)
	}
	if s := f.grant(); len(s.Data) != 1 || string(s.Data["k"]) != "v" {
		t.Errorf("the unowned Secret was written: %v", s.Data)
	}
}

// not_after is the hash's finish time plus an hour, so a grant written again
// after its status write failed keeps the same expiry.
func TestReportSeedGrantRemintKeepsNotAfter(t *testing.T) {
	failures := 2
	f := newSeedFixtureWith(t, interceptor.Funcs{
		SubResourcePatch: func(ctx context.Context, c client.Client, sub string, obj client.Object, patch client.Patch, opts ...client.SubResourcePatchOption) error {
			if pa, ok := obj.(*agentv1alpha1.PlatformAgent); ok && failures > 0 {
				if c := meta.FindStatusCondition(pa.Status.Conditions, reportSeedGrantedConditionType); c != nil && c.Reason == reportSeedReasonGranted {
					failures--
					return apierrors.NewConflict(agentv1alpha1.GroupVersion.WithResource("platformagents").GroupResource(), pa.Name, nil)
				}
			}
			return c.SubResource(sub).Patch(ctx, obj, patch, opts...)
		},
	}, seedRequest(), seedValidHashObjects()...)
	f.pass()
	f.finishHash(corev1.PodSucceeded, 0, seedTestValidLine)
	want := `"not_after":1800003600`
	for i, later := range []time.Duration{0, 10 * time.Minute, 20 * time.Minute} {
		f.r.nowFn = func() time.Time { return seedTestNow.Add(later) }
		f.reload()
		_, err := f.r.reconcileReportSeedGrant(context.Background(), f.agent)
		if (err != nil) != (i < 2) {
			t.Fatalf("pass %d: err = %v", i, err)
		}
		f.reload()
		s := f.grant()
		if s == nil || !strings.Contains(string(s.Data["upgrade-retrospective"]), want) {
			t.Fatalf("pass %d: grant %v lacks %s", i, s, want)
		}
	}
	if c := f.condition(); c == nil || c.Reason != reportSeedReasonGranted {
		t.Errorf("condition = %+v", c)
	}
}

// A finish time that is missing, or more than an hour old, mints nothing.
func TestReportSeedGrantNeedsARecentFinishTime(t *testing.T) {
	for name, finished := range map[string]time.Time{"zero": {}, "stale": seedTestNow.Add(-reportSeedGrantTTL)} {
		t.Run(name, func(t *testing.T) {
			f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
			f.pass()
			f.finishHash(corev1.PodSucceeded, 0, seedTestValidLine)
			pod := f.hashPod()
			pod.Status.ContainerStatuses[0].State.Terminated.FinishedAt = metav1.Time{Time: finished}
			if err := f.cl.Status().Update(context.Background(), pod); err != nil {
				t.Fatal(err)
			}
			f.pass()
			f.wantNoGrantRecorded(reportSeedReasonHashFailed)
		})
	}
}

// A hash pod that never starts is waited on, then failed after the limit.
func TestReportSeedGrantFailsAPodStuckPending(t *testing.T) {
	f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
	f.pass()
	created := f.hashPod().CreationTimestamp.Time
	f.r.nowFn = func() time.Time { return created.Add(time.Minute) }
	if d := f.pass(); d != reportSeedPollInterval || f.hashPod() == nil {
		t.Fatalf("a minute in: requeue %s, pod present %v", d, f.hashPod() != nil)
	}
	if c := f.condition(); c == nil || c.Reason != reportSeedReasonHashing {
		t.Fatalf("condition = %+v, want Hashing", c)
	}
	f.r.nowFn = func() time.Time { return created.Add(reportSeedHashPendingLimit + time.Second) }
	f.pass()
	f.wantNoGrantRecorded(reportSeedReasonHashFailed)
	if f.hashPod() != nil || f.hashPolicy() != nil {
		t.Error("the stuck pod or its policy was left behind")
	}
}
