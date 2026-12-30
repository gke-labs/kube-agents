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
	"maps"
	"reflect"
	"slices"
	"strings"
	"testing"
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
	seedTestClass      = "standard-rwo"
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
		Spec: corev1.PersistentVolumeClaimSpec{
			AccessModes:      modes,
			StorageClassName: ptr.To(seedTestClass),
			VolumeMode:       ptr.To(corev1.PersistentVolumeFilesystem),
			Resources:        corev1.VolumeResourceRequirements{Requests: corev1.ResourceList{corev1.ResourceStorage: resource.MustParse("50Gi")}},
		},
		Status: corev1.PersistentVolumeClaimStatus{
			Phase:    corev1.ClaimBound,
			Capacity: corev1.ResourceList{corev1.ResourceStorage: resource.MustParse("50Gi")},
		},
	}
}

func seedStorageClass() *storagev1.StorageClass {
	return &storagev1.StorageClass{
		ObjectMeta:    metav1.ObjectMeta{Name: seedTestClass},
		Provisioner:   "pd.csi.storage.gke.io",
		ReclaimPolicy: ptr.To(corev1.PersistentVolumeReclaimDelete),
	}
}

// seedTestZone is the sandbox node's zone.
const seedTestZone = "us-central1-a"

// seedNode is the sandbox's node, in seedTestZone. It also carries the CSI
// driver's own zone key, which a pod's node affinity must never take.
func seedNode() *corev1.Node {
	return &corev1.Node{ObjectMeta: metav1.ObjectMeta{Name: seedTestNode, Labels: map[string]string{
		corev1.LabelTopologyZone: seedTestZone,
		"topology.gke.io/zone":   seedTestZone,
	}}}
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
		WithObjects(append([]client.Object{agent, seedSandboxStatefulSet(), seedStorageClass(), seedNode()}, objs...)...).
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

func (f *seedFixture) clone() *corev1.PersistentVolumeClaim {
	pvc := &corev1.PersistentVolumeClaim{}
	err := f.cl.Get(context.Background(), types.NamespacedName{Namespace: "ns", Name: "pa-report-seed-clone"}, pvc)
	if apierrors.IsNotFound(err) {
		return nil
	} else if err != nil {
		f.t.Fatal(err)
	}
	return pvc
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
	// A pod that ran had its clone bound.
	if c := f.clone(); c != nil && c.Status.Phase == "" {
		c.Status.Phase = corev1.ClaimBound
		if err := f.cl.Status().Update(context.Background(), c); err != nil {
			f.t.Fatal(err)
		}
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
	if f.hashPod() != nil || f.hashPolicy() != nil || f.clone() != nil {
		f.t.Fatal("the hash pod, its policy or the clone was left behind")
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
	if f.hashPod() != nil || f.hashPolicy() != nil || f.clone() != nil {
		t.Error("the hash pod, its policy or the clone is still there after the mint")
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
	for _, value := range []string{"upgrade-retrospective", "upgrade-retrospective@short", "upgrade-retrospective@UPPERCASE1", "upgrade-retrospective@" + seedTestNonce + "@x", "@" + seedTestNonce,
		// The stream is held to the store's id grammar, which bounds it: an
		// unbounded one would be quoted into a condition message over the
		// CRD's limit, and every status write on the CR would fail.
		strings.Repeat("a", 40000) + "@" + seedTestNonce, strings.Repeat("a", 64) + "@" + seedTestNonce,
		"Upgrade-retrospective@" + seedTestNonce, "upgrade-retrospective-@" + seedTestNonce, "-upgrade@" + seedTestNonce, "upgrade retrospective@" + seedTestNonce} {
		f := newSeedFixture(t, seedAgent(value), seedClaim(corev1.ReadWriteOnce), seedSandboxPod())
		f.pass()
		f.wantRefused(reportSeedReasonRequestInvalid)
		if f.agent.Status.ReportSeedHandledNonce != "" {
			t.Errorf("%q: a nonce was recorded", value)
		}
		if c := f.condition(); c != nil && len(c.Message) > 1024 {
			t.Errorf("%d-byte value: the refusal message is %d bytes", len(value), len(c.Message))
		}
	}
}

// The longest stream id the grammar admits is a well-formed request for
// another stream: refused as not mintable, its nonce recorded, its stream
// quoted in a message the CRD's limit holds.
func TestReportSeedGrantRefusesTheLongestOtherStream(t *testing.T) {
	stream := strings.Repeat("a", 63)
	f := newSeedFixture(t, seedAgent(stream+"@"+seedTestNonce), seedClaim(corev1.ReadWriteOnce), seedSandboxPod())
	f.pass()
	f.wantRefused(reportSeedReasonStreamNotMintable)
	if f.agent.Status.ReportSeedHandledNonce != seedTestNonce {
		t.Error("the refused request's nonce was not recorded")
	}
	if c := f.condition(); c == nil || !strings.Contains(c.Message, stream) || len(c.Message) > 1024 {
		t.Errorf("condition = %+v, want a short message naming the stream", c)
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

// A ReadWriteOncePod claim is no obstacle: the clone is a disk of its own.
func TestReportSeedGrantClonesAReadWriteOncePodClaim(t *testing.T) {
	f := newSeedFixture(t, seedAgent("upgrade-retrospective@"+seedTestNonce), seedClaim(corev1.ReadWriteOncePod), seedSandboxPod())
	f.pass()
	if f.clone() == nil || f.hashPod() == nil {
		t.Fatal("no clone or hash pod for a ReadWriteOncePod claim")
	}
}

// A claim that cannot be cloned, or whose clone would outlive the request, is
// refused before anything is created.
func TestReportSeedGrantRefusesAClaimItCannotClone(t *testing.T) {
	for name, tc := range map[string]struct {
		claim func(*corev1.PersistentVolumeClaim)
		class func(*storagev1.StorageClass) bool // false: delete the class
	}{
		"not bound":      {claim: func(c *corev1.PersistentVolumeClaim) { c.Status.Phase = corev1.ClaimPending }},
		"no class":       {claim: func(c *corev1.PersistentVolumeClaim) { c.Spec.StorageClassName = nil }},
		"empty class":    {claim: func(c *corev1.PersistentVolumeClaim) { c.Spec.StorageClassName = ptr.To("") }},
		"class gone":     {class: func(*storagev1.StorageClass) bool { return false }},
		"in-tree":        {class: func(sc *storagev1.StorageClass) bool { sc.Provisioner = "kubernetes.io/gce-pd"; return true }},
		"no provisioner": {class: func(sc *storagev1.StorageClass) bool { sc.Provisioner = ""; return true }},
		"retain": {class: func(sc *storagev1.StorageClass) bool {
			sc.ReclaimPolicy = ptr.To(corev1.PersistentVolumeReclaimRetain)
			return true
		}},
		"no size": {claim: func(c *corev1.PersistentVolumeClaim) {
			c.Status.Capacity = nil
			c.Spec.Resources.Requests = nil
		}},
	} {
		t.Run(name, func(t *testing.T) {
			claim := seedClaim(corev1.ReadWriteOnce)
			if tc.claim != nil {
				tc.claim(claim)
			}
			f := newSeedFixture(t, seedRequest(), claim, seedSandboxPod())
			if tc.class != nil {
				sc := &storagev1.StorageClass{}
				if err := f.cl.Get(context.Background(), types.NamespacedName{Name: seedTestClass}, sc); err != nil {
					t.Fatal(err)
				}
				if tc.class(sc) {
					if err := f.cl.Update(context.Background(), sc); err != nil {
						t.Fatal(err)
					}
				} else if err := f.cl.Delete(context.Background(), sc); err != nil {
					t.Fatal(err)
				}
			}
			f.pass()
			f.wantRefused(reportSeedReasonClaimNotClonable)
			if f.agent.Status.ReportSeedHandledNonce != seedTestNonce {
				t.Error("the nonce was not recorded")
			}
		})
	}
}

// The clone: the data claim as its source, the source's class, mode and size,
// ReadWriteOnce, controlled by the PlatformAgent and labelled for the sweep.
// The hash pod mounts it, read-only, and is pinned to no node.
func TestReportSeedGrantClonesTheClaim(t *testing.T) {
	f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
	f.pass()
	c := f.clone()
	if c == nil {
		t.Fatal("no clone")
	}
	if !metav1.IsControlledBy(c, f.agent) {
		t.Error("the clone is not controlled by the PlatformAgent")
	}
	if c.Labels[reportSeedCloneLabel] != "pa" {
		t.Errorf("labels = %v", c.Labels)
	}
	if ds := c.Spec.DataSource; ds == nil || ds.Kind != "PersistentVolumeClaim" || ds.Name != "data-pa-shell-0" || ds.APIGroup != nil {
		t.Errorf("dataSource = %+v", c.Spec.DataSource)
	}
	if ptr.Deref(c.Spec.StorageClassName, "") != seedTestClass || ptr.Deref(c.Spec.VolumeMode, "") != corev1.PersistentVolumeFilesystem {
		t.Errorf("class %v mode %v", c.Spec.StorageClassName, c.Spec.VolumeMode)
	}
	if !slices.Equal(c.Spec.AccessModes, []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce}) {
		t.Errorf("accessModes = %v", c.Spec.AccessModes)
	}
	if got := c.Spec.Resources.Requests[corev1.ResourceStorage]; got.Cmp(resource.MustParse("50Gi")) != 0 {
		t.Errorf("size = %s", got.String())
	}
	pod := f.hashPod()
	if pod.Spec.NodeName != "" || len(pod.Spec.NodeSelector) != 0 {
		t.Errorf("the hash pod is pinned: node %q selector %v", pod.Spec.NodeName, pod.Spec.NodeSelector)
	}
	if !equality.Semantic.DeepEqual(pod.Spec.Affinity, reportSeedZoneAffinity(seedTestZone)) {
		t.Errorf("affinity = %+v, want the sandbox node's zone alone", pod.Spec.Affinity)
	}
	if v := pod.Spec.Volumes; len(v) != 1 || v[0].PersistentVolumeClaim == nil || v[0].PersistentVolumeClaim.ClaimName != "pa-report-seed-clone" {
		t.Errorf("volumes = %+v, want the clone", v)
	}
	if m := pod.Spec.Containers[0].VolumeMounts; len(m) != 1 || !m[0].ReadOnly {
		t.Errorf("mounts = %+v, want one read-only mount", m)
	}
}

// The clone goes with every outcome, after the pod: a refusal, a failed hash,
// a request withdrawn, and a foreign grant Secret.
func TestReportSeedGrantDeletesTheCloneAfterThePod(t *testing.T) {
	var deleted []string
	recordDeletes := interceptor.Funcs{Delete: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
		switch obj.(type) {
		case *corev1.Pod:
			deleted = append(deleted, "pod")
		case *corev1.PersistentVolumeClaim:
			deleted = append(deleted, "pvc:"+obj.GetName())
		}
		return c.Delete(ctx, obj, opts...)
	}}
	t.Run("failed hash", func(t *testing.T) {
		deleted = nil
		f := newSeedFixtureWith(t, recordDeletes, seedRequest(), seedValidHashObjects()...)
		f.pass()
		f.finishHash(corev1.PodFailed, 1, "")
		f.pass()
		f.wantRefused(reportSeedReasonHashFailed)
		if !slices.Equal(deleted, []string{"pod", "pvc:pa-report-seed-clone"}) {
			t.Errorf("deletes = %v, want the pod, then the clone", deleted)
		}
	})
	t.Run("request withdrawn", func(t *testing.T) {
		deleted = nil
		f := newSeedFixtureWith(t, recordDeletes, seedRequest(), seedValidHashObjects()...)
		f.pass()
		delete(f.agent.Annotations, reportSeedRequestAnnotation)
		if err := f.cl.Update(context.Background(), f.agent); err != nil {
			t.Fatal(err)
		}
		f.pass()
		if f.clone() != nil || f.hashPod() != nil {
			t.Error("the clone or pod outlived the withdrawn request")
		}
		if !slices.Equal(deleted, []string{"pod", "pvc:pa-report-seed-clone"}) {
			t.Errorf("deletes = %v, want the pod, then the clone", deleted)
		}
	})
	t.Run("foreign grant secret", func(t *testing.T) {
		deleted = nil
		f := newSeedFixtureWith(t, recordDeletes, seedRequest(), seedValidHashObjects()...)
		f.pass()
		if err := f.cl.Create(context.Background(), &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "pa-report-seed-grant", Namespace: "ns"}}); err != nil {
			t.Fatal(err)
		}
		f.pass()
		if f.clone() != nil {
			t.Error("the clone outlived the ObjectNotOwned pass")
		}
		if !slices.Equal(deleted, []string{"pod", "pvc:pa-report-seed-clone"}) {
			t.Errorf("deletes = %v, want the pod, then the clone", deleted)
		}
	})
	t.Run("restart", func(t *testing.T) {
		deleted = nil
		f := newSeedFixtureWith(t, recordDeletes, seedRequest(), seedValidHashObjects()...)
		f.pass()
		f.finishHash(corev1.PodSucceeded, 0, seedTestValidLine)
		f.r = &PlatformAgentReconciler{Client: f.cl, Scheme: f.r.Scheme, nowFn: f.r.nowFn}
		f.pass()
		f.wantRefused(reportSeedReasonHashFailed)
		if !slices.Equal(deleted, []string{"pod", "pvc:pa-report-seed-clone"}) {
			t.Errorf("deletes = %v, want the pod, then the clone", deleted)
		}
	})
}

// A clone made in the operator's clone's place, even owned and pointing at
// the data claim, is not the one the pod was meant to read: no grant.
func TestReportSeedGrantRefusesAReplacedClone(t *testing.T) {
	f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
	f.pass()
	c := f.clone()
	if err := f.cl.Delete(context.Background(), c); err != nil {
		t.Fatal(err)
	}
	c.ResourceVersion = ""
	c.UID = "replacement-uid"
	if err := f.cl.Create(context.Background(), c); err != nil {
		t.Fatal(err)
	}
	f.finishHash(corev1.PodSucceeded, 0, seedTestValidLine)
	f.pass()
	f.wantNoGrantRecorded(reportSeedReasonObjectNotOwned)
	if f.clone() != nil {
		t.Error("the replacement clone was left behind")
	}
}

// A clone of this PlatformAgent's already at the name when a request starts
// is deleted, not mounted, and the request starts over with a new one. One
// it does not control is refused and left alone.
func TestReportSeedGrantNeverMountsAClonePresentAtStart(t *testing.T) {
	leftover := func(owned bool) *corev1.PersistentVolumeClaim {
		c := &corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{
			Name: "pa-report-seed-clone", Namespace: "ns", UID: "old-clone",
			Labels: map[string]string{reportSeedCloneLabel: "pa"},
		}}
		if owned {
			c.OwnerReferences = []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: "pa", UID: "pa-uid", Controller: ptr.To(true)}}
		}
		return c
	}
	t.Run("owned", func(t *testing.T) {
		f := newSeedFixture(t, seedRequest(), append(seedValidHashObjects(), leftover(true))...)
		f.pass()
		if f.hashPod() != nil {
			t.Fatal("a hash pod was created over a clone the operator has no record of")
		}
		if f.clone() != nil {
			t.Fatal("the leftover clone was not deleted")
		}
		f.pass()
		if c := f.clone(); c == nil || c.UID == "old-clone" || f.hashPod() == nil {
			t.Fatal("the request did not start over with a new clone")
		}
	})
	t.Run("foreign", func(t *testing.T) {
		f := newSeedFixture(t, seedRequest(), append(seedValidHashObjects(), leftover(false))...)
		f.pass()
		f.wantNoGrantRecorded(reportSeedReasonObjectNotOwned)
		if c := f.clone(); c == nil || c.UID != "old-clone" {
			t.Error("a clone the PlatformAgent does not control was deleted")
		}
	})
}

// The sweep deletes every clone labelled for and controlled by this
// PlatformAgent, whatever its name, never one it does not control, and never
// the data claim itself even if it carries the label.
func TestReportSeedCloneSweep(t *testing.T) {
	owner := []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: "pa", UID: "pa-uid", Controller: ptr.To(true)}}
	fromClaim := corev1.PersistentVolumeClaimSpec{DataSource: &corev1.TypedLocalObjectReference{Kind: "PersistentVolumeClaim", Name: "data-pa-shell-0"}}
	stale := &corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{Name: "pa-old-clone-name", Namespace: "ns", Labels: map[string]string{reportSeedCloneLabel: "pa"}, OwnerReferences: owner}, Spec: fromClaim}
	// Labelled and owned, but not a clone of the data claim: not the
	// operator's to delete.
	notAClone := &corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{Name: "pa-labelled-not-clone", Namespace: "ns", Labels: map[string]string{reportSeedCloneLabel: "pa"}, OwnerReferences: owner}}
	foreign := &corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{Name: "someone-elses", Namespace: "ns", Labels: map[string]string{reportSeedCloneLabel: "pa"}}}
	claim := seedClaim(corev1.ReadWriteOnce)
	claim.Labels = map[string]string{reportSeedCloneLabel: "pa"}
	claim.OwnerReferences = owner
	f := newSeedFixture(t, seedAgent(""), stale, notAClone, foreign, claim)
	f.pass()
	get := func(name string) bool {
		err := f.cl.Get(context.Background(), types.NamespacedName{Namespace: "ns", Name: name}, &corev1.PersistentVolumeClaim{})
		return err == nil
	}
	if get("pa-old-clone-name") {
		t.Error("a stale clone was not swept")
	}
	if !get("someone-elses") {
		t.Error("a clone the PlatformAgent does not control was deleted")
	}
	if !get("pa-labelled-not-clone") {
		t.Error("a labelled claim that is not a clone of the data claim was deleted")
	}
	if !get("data-pa-shell-0") {
		t.Fatal("the data claim was deleted")
	}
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

// Every hardening field of the hash pod, no node pin, its image by digest,
// its exact argv, and its one read-only subPath mount of the clone.
func TestReportSeedHashPodSpec(t *testing.T) {
	sandbox := seedSandboxPod()
	sandbox.Spec.NodeSelector = map[string]string{"sandbox.gke.io/runtime": "gvisor"}
	f := newSeedFixture(t, seedAgent("upgrade-retrospective@"+seedTestNonce), seedClaim(corev1.ReadWriteOnce), sandbox)
	f.pass()
	pod := f.hashPod()
	if pod == nil {
		t.Fatal("no hash pod")
	}
	if !maps.Equal(pod.Spec.NodeSelector, sandbox.Spec.NodeSelector) {
		t.Errorf("nodeSelector = %v, want the sandbox's", pod.Spec.NodeSelector)
	}
	if !metav1.IsControlledBy(pod, f.agent) {
		t.Error("the hash pod is not controlled by the PlatformAgent")
	}
	if len(pod.Labels) != 1 || pod.Labels[reportSeedHashLabel] != "pa" {
		t.Errorf("labels = %v, want only the dedicated label", pod.Labels)
	}
	spec := pod.Spec
	if spec.NodeName != "" {
		t.Errorf("nodeName = %q, want none (the scheduler places the pod)", spec.NodeName)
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
	// The clone, attached writable for its journal replay; the mount above
	// is the read-only one.
	if len(spec.Volumes) != 1 || spec.Volumes[0].PersistentVolumeClaim == nil ||
		spec.Volumes[0].PersistentVolumeClaim.ClaimName != "pa-report-seed-clone" || spec.Volumes[0].PersistentVolumeClaim.ReadOnly {
		t.Errorf("volumes = %+v, want the clone", spec.Volumes)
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

// A pod put in place of the operator's after the clone was made is left
// alone, and the clone is deleted with the refusal.
func TestReportSeedGrantDeletesTheCloneWhenThePodIsReplaced(t *testing.T) {
	f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
	f.pass()
	if f.clone() == nil {
		t.Fatal("no clone")
	}
	if err := f.cl.Delete(context.Background(), f.hashPod()); err != nil {
		t.Fatal(err)
	}
	foreign := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{
		Name: "pa-report-seed-hash", Namespace: "ns",
		Annotations: map[string]string{reportSeedNonceAnnotation: seedTestNonce},
	}}
	if err := f.cl.Create(context.Background(), foreign); err != nil {
		t.Fatal(err)
	}
	f.pass()
	if c := f.condition(); c == nil || c.Reason != reportSeedReasonObjectNotOwned {
		t.Fatalf("condition = %+v", c)
	}
	if f.clone() != nil {
		t.Error("the clone outlived the refusal")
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
		"volume ro flip": func(s *corev1.PodSpec) {
			s.Volumes[0].PersistentVolumeClaim.ReadOnly = !s.Volumes[0].PersistentVolumeClaim.ReadOnly
		},
		"extra volume": func(s *corev1.PodSpec) { s.Volumes = append(s.Volumes, corev1.Volume{Name: "y"}) },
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
	if f.hashPod() != nil || f.hashPolicy() != nil || f.clone() != nil {
		t.Error("the stuck pod, its policy or the clone was left behind")
	}
}

// A create the API server refuses ends the request instead of retrying it:
// for the hash pod, the clone made for it is deleted, so a refusal that
// repeats (a quota, an admission policy) cannot clone the claim every pass.
func TestReportSeedGrantEndsARequestWhoseCreateIsRefused(t *testing.T) {
	refuse := func(kind string) interceptor.Funcs {
		return interceptor.Funcs{Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
			switch obj.(type) {
			case *corev1.Pod:
				if kind == "pod" {
					return apierrors.NewForbidden(corev1.Resource("pods"), obj.GetName(), fmt.Errorf("admission refused"))
				}
			case *corev1.PersistentVolumeClaim:
				if kind == "pvc" {
					return apierrors.NewForbidden(corev1.Resource("persistentvolumeclaims"), obj.GetName(), fmt.Errorf("exceeded quota"))
				}
			}
			return nil
		}}
	}
	for _, kind := range []string{"pod", "pvc"} {
		t.Run(kind, func(t *testing.T) {
			f := newSeedFixtureWith(t, refuse(kind), seedRequest(), seedValidHashObjects()...)
			f.pass()
			f.wantNoGrantRecorded(reportSeedReasonHashFailed)
			if c := f.condition(); !strings.Contains(c.Message, "Forbidden") {
				t.Errorf("message = %q, want the API reason", c.Message)
			}
			if f.clone() != nil || f.hashPod() != nil || f.hashPolicy() != nil {
				t.Error("the clone, pod or policy was left behind")
			}
			// One pass handled it: the next does nothing.
			f.pass()
			if f.clone() != nil {
				t.Error("the handled request cloned the claim again")
			}
		})
	}
}

// An earlier clone still deleting holds the request, with a condition that
// says why, for at most the pending limit; then the request is refused.
func TestReportSeedGrantBoundsTheWaitForAnEarlierClone(t *testing.T) {
	deleting := &corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{
		Name: "pa-report-seed-clone", Namespace: "ns", UID: "old-clone",
		Labels:            map[string]string{reportSeedCloneLabel: "pa"},
		OwnerReferences:   []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: "pa", UID: "pa-uid", Controller: ptr.To(true)}},
		Finalizers:        []string{"kubernetes.io/pvc-protection"},
		DeletionTimestamp: &metav1.Time{Time: seedTestNow},
	}}
	f := newSeedFixture(t, seedRequest(), append(seedValidHashObjects(), deleting)...)
	if d := f.pass(); d != reportSeedPollInterval {
		t.Fatalf("requeue = %s, want the poll interval", d)
	}
	if c := f.condition(); c == nil || c.Status != metav1.ConditionUnknown || c.Reason != reportSeedReasonHashing || !strings.Contains(c.Message, "removing a clone") {
		t.Fatalf("condition = %+v, want Hashing naming the earlier clone", c)
	}
	if f.hashPod() != nil {
		t.Fatal("a hash pod was created while the earlier clone remains")
	}
	f.r.nowFn = func() time.Time { return seedTestNow.Add(reportSeedHashPendingLimit + time.Second) }
	f.pass()
	f.wantNoGrantRecorded(reportSeedReasonHashFailed)
	if f.hashPod() != nil {
		t.Error("a hash pod was created")
	}
}

// The clone vanishing between the AlreadyExists and the read is retried on
// the poll interval, not on a zero requeue.
func TestReportSeedGrantPollsWhenTheCloneVanishes(t *testing.T) {
	f := newSeedFixtureWith(t, interceptor.Funcs{Create: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.CreateOption) error {
		if _, ok := obj.(*corev1.PersistentVolumeClaim); ok {
			return apierrors.NewAlreadyExists(corev1.Resource("persistentvolumeclaims"), obj.GetName())
		}
		return nil
	}}, seedRequest(), seedValidHashObjects()...)
	if d := f.pass(); d != reportSeedPollInterval {
		t.Fatalf("requeue = %s, want the poll interval", d)
	}
	if f.hashPod() != nil {
		t.Error("a hash pod was created with no clone")
	}
}

// The hash pod is held to the sandbox node's zone by the well-known label
// alone. A source volume's affinity, whose keys a CSI driver writes and
// Autopilot refuses in a pod (topology.gke.io/zone), is never copied. A node
// with no zone label gets no affinity; a sandbox on no node, or on a node
// that is gone, is refused before any clone is made.
func TestReportSeedGrantPlacesThePodInTheSandboxZone(t *testing.T) {
	withPV := func() []client.Object {
		var out []client.Object
		for _, o := range seedValidHashObjects() {
			if c, ok := o.(*corev1.PersistentVolumeClaim); ok {
				c.Spec.VolumeName = "pvc-source"
			}
			out = append(out, o)
		}
		return append(out, &corev1.PersistentVolume{
			ObjectMeta: metav1.ObjectMeta{Name: "pvc-source"},
			Spec: corev1.PersistentVolumeSpec{NodeAffinity: &corev1.VolumeNodeAffinity{Required: &corev1.NodeSelector{
				NodeSelectorTerms: []corev1.NodeSelectorTerm{{MatchExpressions: []corev1.NodeSelectorRequirement{{
					Key: "topology.gke.io/zone", Operator: corev1.NodeSelectorOpIn, Values: []string{seedTestZone},
				}}}},
			}}},
		})
	}
	t.Run("zone from the node, never the volume", func(t *testing.T) {
		f := newSeedFixture(t, seedRequest(), withPV()...)
		f.pass()
		pod := f.hashPod()
		if pod == nil {
			t.Fatal("no hash pod")
		}
		if !equality.Semantic.DeepEqual(pod.Spec.Affinity, reportSeedZoneAffinity(seedTestZone)) {
			t.Errorf("affinity = %+v, want only %s in %s", pod.Spec.Affinity, corev1.LabelTopologyZone, seedTestZone)
		}
	})
	t.Run("no zone label", func(t *testing.T) {
		f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
		n := seedNode()
		n.Labels = nil
		if err := f.cl.Update(context.Background(), n); err != nil {
			t.Fatal(err)
		}
		f.pass()
		pod := f.hashPod()
		if pod == nil || pod.Spec.Affinity != nil {
			t.Fatalf("want a hash pod with no affinity, got %+v", pod)
		}
		// Unplaced, it may sit Pending where the clone can't be made: the
		// pending limit still ends the request, and the clone goes with it.
		f.r.nowFn = func() time.Time { return pod.CreationTimestamp.Add(reportSeedHashPendingLimit + time.Second) }
		f.pass()
		f.wantNoGrantRecorded(reportSeedReasonHashFailed)
		if f.clone() != nil || f.hashPod() != nil || f.hashPolicy() != nil {
			t.Error("the clone, pod or policy outlived the pending limit")
		}
	})
	t.Run("node gone", func(t *testing.T) {
		f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
		if err := f.cl.Delete(context.Background(), seedNode()); err != nil {
			t.Fatal(err)
		}
		f.pass()
		f.wantNoGrantRecorded(reportSeedReasonSandboxNotRunning)
		if f.clone() != nil {
			t.Error("a clone was made for a sandbox on a node that is gone")
		}
	})
	t.Run("no node", func(t *testing.T) {
		var objs []client.Object
		for _, o := range seedValidHashObjects() {
			if p, ok := o.(*corev1.Pod); ok && p.Name == "pa-shell-0" {
				p.Spec.NodeName = ""
			}
			objs = append(objs, o)
		}
		f := newSeedFixture(t, seedRequest(), objs...)
		f.pass()
		f.wantNoGrantRecorded(reportSeedReasonSandboxNotRunning)
		// Refused by the running-replica check, before any node read: an API
		// server answers a Get with an empty name with an error, not NotFound.
		if c := f.condition(); !strings.Contains(c.Message, "is not a running replica") {
			t.Errorf("message = %q, want the no-node refusal", c.Message)
		}
		if f.clone() != nil {
			t.Error("a clone was made for a sandbox on no node")
		}
	})
}

// autopilotNodeKeys are node label keys GKE Autopilot admits in a pod's node
// selector and node affinity (its autogke-node-affinity-selector-limitation
// constraint), as far as the operator uses them. A key outside it is refused
// at admission on Autopilot, so the hash pod must not carry one.
var autopilotNodeKeys = map[string]bool{
	corev1.LabelTopologyZone:   true,
	corev1.LabelTopologyRegion: true,
	corev1.LabelOSStable:       true,
	corev1.LabelArchStable:     true,
	"sandbox.gke.io/runtime":   true,
}

// Every node selector and affinity key on the hash pod, with the sandbox as
// the operator renders it, is one Autopilot admits.
func TestReportSeedHashPodNodeKeysAreAdmittedOnAutopilot(t *testing.T) {
	agent := seedAgent("")
	rendered := buildShellSandboxStatefulSet(agent, "keys", credentialProxySandboxURL(agent), "")
	sandbox := seedSandboxPod()
	sandbox.Spec.NodeSelector = rendered.Spec.Template.Spec.NodeSelector
	// The source volume carries the CSI driver's zone key, as PD CSI writes it.
	claim := seedClaim(corev1.ReadWriteOnce)
	claim.Spec.VolumeName = "pvc-source"
	pv := &corev1.PersistentVolume{
		ObjectMeta: metav1.ObjectMeta{Name: "pvc-source"},
		Spec: corev1.PersistentVolumeSpec{NodeAffinity: &corev1.VolumeNodeAffinity{Required: &corev1.NodeSelector{
			NodeSelectorTerms: []corev1.NodeSelectorTerm{{MatchExpressions: []corev1.NodeSelectorRequirement{{
				Key: "topology.gke.io/zone", Operator: corev1.NodeSelectorOpIn, Values: []string{seedTestZone},
			}}}},
		}}},
	}
	f := newSeedFixture(t, seedRequest(), claim, pv, sandbox)
	f.pass()
	pod := f.hashPod()
	if pod == nil {
		t.Fatal("no hash pod")
	}
	var keys []string
	for k := range pod.Spec.NodeSelector {
		keys = append(keys, k)
	}
	if a := pod.Spec.Affinity; a != nil && a.NodeAffinity != nil {
		if a.NodeAffinity.PreferredDuringSchedulingIgnoredDuringExecution != nil {
			t.Error("the hash pod sets a preferred node affinity")
		}
		if req := a.NodeAffinity.RequiredDuringSchedulingIgnoredDuringExecution; req != nil {
			for _, term := range req.NodeSelectorTerms {
				for _, e := range term.MatchExpressions {
					keys = append(keys, e.Key)
				}
				if len(term.MatchFields) != 0 {
					t.Error("the hash pod's affinity matches node fields")
				}
			}
		}
	}
	if len(keys) == 0 {
		t.Fatal("the hash pod has no node keys to check: the fixture lost the zone")
	}
	for _, k := range keys {
		if !autopilotNodeKeys[k] {
			t.Errorf("the hash pod selects nodes by %q, which Autopilot refuses", k)
		}
	}
}

// A grant needs the clone the pod read to be bound.
func TestReportSeedGrantNeedsABoundClone(t *testing.T) {
	f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
	f.pass()
	f.finishHash(corev1.PodSucceeded, 0, seedTestValidLine)
	c := f.clone()
	c.Status.Phase = corev1.ClaimPending
	if err := f.cl.Status().Update(context.Background(), c); err != nil {
		t.Fatal(err)
	}
	f.pass()
	if f.grant() != nil {
		t.Fatal("a grant was minted from an unbound clone")
	}
}

// withdraw removes the request annotation, as a person taking a request back.
func (f *seedFixture) withdraw() {
	f.t.Helper()
	f.reload()
	delete(f.agent.Annotations, reportSeedRequestAnnotation)
	if err := f.cl.Update(context.Background(), f.agent); err != nil {
		f.t.Fatal(err)
	}
}

// The hash record goes with the pod and clone it vouched for: a later
// request withdrawn before it has a record of its own is not told it was
// the earlier one.
func TestReportSeedGrantForgetsTheHashRecord(t *testing.T) {
	f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
	f.pass()
	f.finishHash(corev1.PodSucceeded, 0, seedTestValidLine)
	f.pass()
	if c := f.condition(); c == nil || c.Reason != reportSeedReasonGranted {
		t.Fatalf("condition = %+v, want Granted", c)
	}
	if _, ok := f.r.reportSeedHashPods.Load(f.agent.UID); ok {
		t.Fatal("the hash record outlived the request it was for")
	}
	// A clone left at the name holds the next request at "removing a clone"
	// before it creates anything of its own.
	leftover := &corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{
		Name: "pa-report-seed-clone", Namespace: "ns",
		Labels:          map[string]string{reportSeedCloneLabel: "pa"},
		OwnerReferences: []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: "pa", UID: "pa-uid", Controller: ptr.To(true)}},
	}}
	if err := f.cl.Create(context.Background(), leftover); err != nil {
		t.Fatal(err)
	}
	const next = "next5678wxyz"
	f.reload()
	f.agent.Annotations = map[string]string{reportSeedRequestAnnotation: "upgrade-retrospective@" + next}
	if err := f.cl.Update(context.Background(), f.agent); err != nil {
		t.Fatal(err)
	}
	f.pass()
	if c := f.condition(); c == nil || c.Reason != reportSeedReasonHashing || !strings.Contains(c.Message, next) {
		t.Fatalf("condition = %+v, want Hashing for the next request", c)
	}
	f.withdraw()
	f.pass()
	c := f.condition()
	if c == nil || c.Reason != reportSeedReasonRequestWithdrawn || strings.Contains(c.Message, seedTestNonce) {
		t.Fatalf("condition = %+v, want RequestWithdrawn not naming the earlier request", c)
	}
}

// Deleting the PlatformAgent forgets its hash record and pruned nonce.
func TestHandleDeletionForgetsTheReportSeedRecords(t *testing.T) {
	scheme := setupScheme()
	agent := a2aTestAgent()
	agent.Finalizers = []string{platformAgentFinalizer}
	now := metav1.Now()
	agent.DeletionTimestamp = &now
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent.DeepCopy()).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	current := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name}, current); err != nil {
		t.Fatal(err)
	}
	r.reportSeedHashPods.Store(current.UID, reportSeedHashRecord{nonce: seedTestNonce})
	r.reportSeedHandledPruned.Store(current.UID, seedTestNonce)
	if _, err := r.handleDeletion(ctx, current); err != nil {
		t.Fatal(err)
	}
	if _, ok := r.reportSeedHashPods.Load(current.UID); ok {
		t.Error("the hash record outlived the PlatformAgent")
	}
	if _, ok := r.reportSeedHandledPruned.Load(current.UID); ok {
		t.Error("the pruned nonce outlived the PlatformAgent")
	}
}

// A request withdrawn while it is hashed ends RequestWithdrawn, not a
// condition that says it is still being hashed; its nonce is not recorded,
// the clone and pod go, and a later request is handled as any other.
func TestReportSeedGrantSaysARequestWasWithdrawn(t *testing.T) {
	t.Run("mid-hash", func(t *testing.T) {
		f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
		f.pass()
		if c := f.condition(); c == nil || c.Reason != reportSeedReasonHashing {
			t.Fatalf("condition = %+v, want Hashing", c)
		}
		f.withdraw()
		f.pass()
		c := f.condition()
		if c == nil || c.Status != metav1.ConditionFalse || c.Reason != reportSeedReasonRequestWithdrawn || !strings.Contains(c.Message, seedTestNonce) {
			t.Fatalf("condition = %+v, want False/RequestWithdrawn naming the request", c)
		}
		if f.agent.Status.ReportSeedHandledNonce != "" {
			t.Errorf("handled nonce = %q, want none recorded", f.agent.Status.ReportSeedHandledNonce)
		}
		if f.clone() != nil || f.hashPod() != nil || f.hashPolicy() != nil || f.grant() != nil {
			t.Error("the clone, pod, policy or a grant outlived the withdrawal")
		}
		// The same nonce asked again is a new request, handled as any other.
		f.reload()
		f.agent.Annotations = map[string]string{reportSeedRequestAnnotation: "upgrade-retrospective@" + seedTestNonce}
		if err := f.cl.Update(context.Background(), f.agent); err != nil {
			t.Fatal(err)
		}
		f.pass()
		if c := f.condition(); c == nil || c.Reason != reportSeedReasonHashing || f.clone() == nil || f.hashPod() == nil {
			t.Fatalf("the next request was not handled: condition %+v", c)
		}
		f.finishHash(corev1.PodSucceeded, 0, seedTestValidLine)
		f.pass()
		if c := f.condition(); c == nil || c.Reason != reportSeedReasonGranted || f.grant() == nil {
			t.Fatalf("the next request was not granted: condition %+v", c)
		}
	})
	t.Run("after a restart", func(t *testing.T) {
		f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
		f.pass()
		f.r = &PlatformAgentReconciler{Client: f.cl, Scheme: f.r.Scheme, nowFn: f.r.nowFn}
		f.withdraw()
		f.pass()
		if c := f.condition(); c == nil || c.Status != metav1.ConditionFalse || c.Reason != reportSeedReasonRequestWithdrawn {
			t.Fatalf("condition = %+v, want False/RequestWithdrawn", c)
		}
		if f.clone() != nil || f.hashPod() != nil {
			t.Error("the clone or pod outlived the withdrawal")
		}
	})
	t.Run("a finished request keeps its outcome", func(t *testing.T) {
		f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
		f.pass()
		f.finishHash(corev1.PodSucceeded, 0, seedTestValidLine)
		f.pass()
		f.withdraw()
		f.pass()
		if c := f.condition(); c == nil || c.Reason != reportSeedReasonGranted {
			t.Fatalf("condition = %+v, want Granted kept", c)
		}
	})
	t.Run("a malformed request keeps its refusal", func(t *testing.T) {
		f := newSeedFixture(t, seedRequest(), seedValidHashObjects()...)
		f.pass()
		f.reload()
		f.agent.Annotations = map[string]string{reportSeedRequestAnnotation: "not a request"}
		if err := f.cl.Update(context.Background(), f.agent); err != nil {
			t.Fatal(err)
		}
		f.pass()
		if c := f.condition(); c == nil || c.Reason != reportSeedReasonRequestInvalid {
			t.Fatalf("condition = %+v, want RequestInvalid", c)
		}
		if f.clone() != nil || f.hashPod() != nil {
			t.Error("the clone or pod outlived the malformed request")
		}
	})
}
