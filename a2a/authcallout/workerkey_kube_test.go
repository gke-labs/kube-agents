package authcallout

import (
	"context"
	"errors"
	"testing"
	"time"

	coordinationv1 "k8s.io/api/coordination/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes/fake"
	k8stesting "k8s.io/client-go/testing"
)

// The worker key check's Kubernetes client: what it reads of a pod, and the
// Lease it keeps a pod's key in.

const kubeWorkerKey = "UAH42UG6PV552P5SWLWTBP3H3S5BHAVCO2IEKEXUANJXR75J63RQ5WM6"

var leaseResource = schema.GroupResource{Group: "coordination.k8s.io", Resource: "leases"}

func workerPodObject(edit func(*corev1.Pod)) *corev1.Pod {
	started := metav1.NewTime(workerKeyT0.Add(time.Minute))
	p := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Name: auditorPod1, Namespace: workerKeyNamespace, UID: types.UID(auditorPod1UID)},
		Status: corev1.PodStatus{
			PodIPs: []corev1.PodIP{{IP: workerPodIP}, {IP: "fd00::17"}},
			ContainerStatuses: []corev1.ContainerStatus{{
				Name:  profileWorkerContainerName,
				State: corev1.ContainerState{Running: &corev1.ContainerStateRunning{StartedAt: started}},
			}},
		},
	}
	if edit != nil {
		edit(p)
	}
	return p
}

func TestKubeWorkerKeyClient_ReadsThePod(t *testing.T) {
	client, _ := NewKubeWorkerKeyClient(fake.NewSimpleClientset(workerPodObject(nil)))
	pod, err := client.Pod(context.Background(), workerKeyNamespace, auditorPod1)
	if err != nil {
		t.Fatalf("Pod: %v", err)
	}
	if pod.UID != auditorPod1UID || pod.Name != auditorPod1 || len(pod.IPs) != 2 || pod.IPs[0] != workerPodIP {
		t.Fatalf("pod read as %+v", pod)
	}
	if !pod.WorkerRunning || !pod.WorkerStartedAt.Equal(workerKeyT0.Add(time.Minute)) {
		t.Fatalf("worker container read as running=%v startedAt=%v", pod.WorkerRunning, pod.WorkerStartedAt)
	}
	if !podHasAddress(pod, "fd00:0:0:0:0:0:0:17") {
		t.Fatalf("an address written another way is not the pod's")
	}
	if _, err := client.Pod(context.Background(), workerKeyNamespace, "no-such-pod"); err == nil {
		t.Fatalf("a pod that is not there was read")
	}
}

// Only the worker container counts, and only while it runs.
func TestKubeWorkerKeyClient_OnlyARunningWorkerContainerCounts(t *testing.T) {
	for name, edit := range map[string]func(*corev1.Pod){
		"the worker container waits": func(p *corev1.Pod) {
			p.Status.ContainerStatuses[0].State = corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: "CrashLoopBackOff"}}
		},
		"the worker container ended": func(p *corev1.Pod) {
			p.Status.ContainerStatuses[0].State = corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{ExitCode: 0}}
		},
		"another container runs": func(p *corev1.Pod) {
			p.Status.ContainerStatuses[0].Name = "persona-render"
		},
		"no container status yet": func(p *corev1.Pod) {
			p.Status.ContainerStatuses = nil
		},
	} {
		t.Run(name, func(t *testing.T) {
			client, _ := NewKubeWorkerKeyClient(fake.NewSimpleClientset(workerPodObject(edit)))
			pod, err := client.Pod(context.Background(), workerKeyNamespace, auditorPod1)
			if err != nil {
				t.Fatalf("Pod: %v", err)
			}
			if pod.WorkerRunning {
				t.Fatalf("the pod is read as having a running worker container")
			}
		})
	}
}

// The record is a Lease named for the pod's UID, owned by the pod, with the
// key and the write time; it reads back as written.
func TestKubeWorkerKeyClient_TheRecordIsALeaseThePodOwns(t *testing.T) {
	cs := fake.NewSimpleClientset()
	client, _ := NewKubeWorkerKeyClient(cs)
	ctx := context.Background()
	pod := WorkerPod{Name: auditorPod1, UID: auditorPod1UID}
	at := workerKeyT0.Add(2 * time.Minute)

	if _, found, err := client.Record(ctx, workerKeyNamespace, auditorPod1UID); err != nil || found {
		t.Fatalf("Record before a write: found=%v err=%v", found, err)
	}
	if err := client.CreateRecord(ctx, workerKeyNamespace, pod, WorkerKeyRecord{PublicKey: kubeWorkerKey, WrittenAt: at}); err != nil {
		t.Fatalf("CreateRecord: %v", err)
	}

	lease, err := cs.CoordinationV1().Leases(workerKeyNamespace).Get(ctx, "a2a-worker-key-"+auditorPod1UID, metav1.GetOptions{})
	if err != nil {
		t.Fatalf("the Lease is not there: %v", err)
	}
	if len(lease.OwnerReferences) != 1 {
		t.Fatalf("owner references: %+v", lease.OwnerReferences)
	}
	owner := lease.OwnerReferences[0]
	if owner.Kind != "Pod" || owner.APIVersion != "v1" || owner.Name != auditorPod1 || string(owner.UID) != auditorPod1UID {
		t.Fatalf("the Lease's owner is %+v, want the pod", owner)
	}
	if lease.Labels[workerKeyRecordLabel] != workerKeyRecordLabelValue {
		t.Fatalf("labels: %v", lease.Labels)
	}
	if lease.Spec.HolderIdentity == nil || *lease.Spec.HolderIdentity != kubeWorkerKey {
		t.Fatalf("holderIdentity: %v", lease.Spec.HolderIdentity)
	}

	rec, found, err := client.Record(ctx, workerKeyNamespace, auditorPod1UID)
	if err != nil || !found {
		t.Fatalf("Record: found=%v err=%v", found, err)
	}
	if rec.PublicKey != kubeWorkerKey || !rec.WrittenAt.Equal(at) {
		t.Fatalf("the record read back as %+v", rec)
	}

	// A second create is told apart from any other failure.
	err = client.CreateRecord(ctx, workerKeyNamespace, pod, WorkerKeyRecord{PublicKey: kubeWorkerKey, WrittenAt: at})
	if !errors.Is(err, ErrWorkerKeyRecordExists) {
		t.Fatalf("a second create returned %v, want ErrWorkerKeyRecordExists", err)
	}

	// Another pod's record is another Lease.
	if _, found, _ := client.Record(ctx, workerKeyNamespace, "uid-p2"); found {
		t.Fatalf("another pod reads this pod's record")
	}
}

func TestKubeWorkerKeyClient_AnUpdateNamesTheVersionItRead(t *testing.T) {
	cs := fake.NewSimpleClientset()
	client, _ := NewKubeWorkerKeyClient(cs)
	ctx := context.Background()
	pod := WorkerPod{Name: auditorPod1, UID: auditorPod1UID}
	at := workerKeyT0.Add(2 * time.Minute)
	if err := client.CreateRecord(ctx, workerKeyNamespace, pod, WorkerKeyRecord{PublicKey: kubeWorkerKey, WrittenAt: at}); err != nil {
		t.Fatalf("CreateRecord: %v", err)
	}

	if err := client.UpdateRecord(ctx, workerKeyNamespace, pod, WorkerKeyRecord{PublicKey: kubeWorkerKey, WrittenAt: at}); err == nil {
		t.Fatalf("an update with no version was sent")
	}

	var sent *coordinationv1.Lease
	cs.PrependReactor("update", "leases", func(a k8stesting.Action) (bool, runtime.Object, error) {
		sent = a.(k8stesting.UpdateAction).GetObject().(*coordinationv1.Lease)
		return false, nil, nil
	})
	later := at.Add(time.Hour)
	if err := client.UpdateRecord(ctx, workerKeyNamespace, pod, WorkerKeyRecord{PublicKey: kubeWorkerKey, WrittenAt: later, ResourceVersion: "41"}); err != nil {
		t.Fatalf("UpdateRecord: %v", err)
	}
	if sent == nil || sent.ResourceVersion != "41" {
		t.Fatalf("the update carried version %q, want the one the record was read at", sent.GetResourceVersion())
	}
	rec, _, _ := client.Record(ctx, workerKeyNamespace, auditorPod1UID)
	if !rec.WrittenAt.Equal(later) {
		t.Fatalf("the record's write time is %v, want %v", rec.WrittenAt, later)
	}

	// The API server's conflict, and a record that went away, both mean the
	// record changed after it was read.
	for name, apiErr := range map[string]error{
		"a conflict":  apierrors.NewConflict(leaseResource, "x", errors.New("the object has been modified")),
		"a not found": apierrors.NewNotFound(leaseResource, "x"),
	} {
		cs := fake.NewSimpleClientset()
		cs.PrependReactor("update", "leases", func(k8stesting.Action) (bool, runtime.Object, error) { return true, nil, apiErr })
		client, _ := NewKubeWorkerKeyClient(cs)
		err := client.UpdateRecord(ctx, workerKeyNamespace, pod, WorkerKeyRecord{PublicKey: kubeWorkerKey, WrittenAt: at, ResourceVersion: "41"})
		if !errors.Is(err, ErrWorkerKeyRecordChanged) {
			t.Errorf("%s returned %v, want ErrWorkerKeyRecordChanged", name, err)
		}
	}
}

// A Lease under a record's name that names no key or no time refuses: it is
// not "no record".
func TestKubeWorkerKeyClient_AnIncompleteRecordRefuses(t *testing.T) {
	key := kubeWorkerKey
	written := metav1.NewMicroTime(workerKeyT0)
	for name, spec := range map[string]coordinationv1.LeaseSpec{
		"no key":  {RenewTime: &written},
		"no time": {HolderIdentity: &key},
		"neither": {},
	} {
		cs := fake.NewSimpleClientset(&coordinationv1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: workerKeyRecordName(auditorPod1UID), Namespace: workerKeyNamespace},
			Spec:       spec,
		})
		client, _ := NewKubeWorkerKeyClient(cs)
		if _, found, err := client.Record(context.Background(), workerKeyNamespace, auditorPod1UID); err == nil || found {
			t.Errorf("%s: found=%v err=%v, want an error", name, found, err)
		}
	}
}
