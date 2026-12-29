package main

import (
	"errors"
	"slices"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime/schema"
)

// The manager container's spec image and the imageID its status reports,
// which the stager is pinned to (controller.StagerImageRef).
func TestOwnContainerImageReadsTheManagersSpecAndStatus(t *testing.T) {
	pod := &corev1.Pod{
		Spec: corev1.PodSpec{Containers: []corev1.Container{
			{Name: "kube-rbac-proxy", Image: "proxy:v1"},
			{Name: managerContainerName, Image: "op:v1"},
		}},
		Status: corev1.PodStatus{ContainerStatuses: []corev1.ContainerStatus{
			{Name: "kube-rbac-proxy", ImageID: "proxy@sha256:aaa"},
			{Name: managerContainerName, ImageID: "op@sha256:bbb"},
		}},
	}
	if image, id := ownContainerImage(pod); image != "op:v1" || id != "op@sha256:bbb" {
		t.Errorf("got %q, %q; want the manager's op:v1, op@sha256:bbb", image, id)
	}
	// The same with the manager first, so neither the first nor the last
	// entry passes without the name check.
	slices.Reverse(pod.Spec.Containers)
	slices.Reverse(pod.Status.ContainerStatuses)
	if image, id := ownContainerImage(pod); image != "op:v1" || id != "op@sha256:bbb" {
		t.Errorf("manager listed first: got %q, %q; want op:v1, op@sha256:bbb", image, id)
	}
	pod.Status.ContainerStatuses = nil
	if image, id := ownContainerImage(pod); image != "op:v1" || id != "" {
		t.Errorf("before the pull: got %q, %q; want op:v1 and no imageID", image, id)
	}
}

const testDigest = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

// A first read can race the kubelet's imageID report: the wait reads again
// until the digest is there, so a restart doesn't fall back to the shell
// scripts by chance (#9327).
func TestTheOwnDigestIsWaitedForWhenTheFirstReadRacesTheKubelet(t *testing.T) {
	reads := 0
	read := func() (string, string, error) {
		reads++
		if reads < 3 {
			return "registry.example/op:v1", "", nil
		}
		return "registry.example/op:v1", "docker-pullable://registry.example/op@" + testDigest, nil
	}
	img, id, err := waitForOwnDigest(read, time.Second, time.Millisecond)
	if err != nil || img != "registry.example/op:v1" || id == "" || reads != 3 {
		t.Fatalf("image=%q imageID=%q after %d reads, want the digest on the third", img, id, reads)
	}
}

func TestTheOwnDigestWaitGivesUpAfterItsBound(t *testing.T) {
	reads := 0
	read := func() (string, string, error) { reads++; return "registry.example/op:v1", "", nil }
	start := time.Now()
	img, id, err := waitForOwnDigest(read, 50*time.Millisecond, 5*time.Millisecond)
	if err != nil || img != "registry.example/op:v1" || id != "" {
		t.Fatalf("image=%q imageID=%q, want the image and no digest", img, id)
	}
	if reads < 2 || time.Since(start) < 50*time.Millisecond {
		t.Fatalf("gave up after %d reads in %s, want it to keep reading for the bound", reads, time.Since(start))
	}
}

func TestAPinnedOrImagelessOwnPodIsNotWaitedFor(t *testing.T) {
	for name, read := range map[string]func() (string, string, error){
		"pinned by digest": func() (string, string, error) { return "registry.example/op@" + testDigest, "", nil },
		"no image":         func() (string, string, error) { return "", "", nil },
	} {
		reads := 0
		counted := func() (string, string, error) { reads++; return read() }
		waitForOwnDigest(counted, time.Hour, time.Millisecond)
		if reads != 1 {
			t.Errorf("%s: %d reads, want one", name, reads)
		}
	}
}

// A pod read that fails is read again within the bound: one failed GET at
// start must not fix the staging shape for the operator's life (#9370 review).
func TestAFailedOwnPodReadIsRetried(t *testing.T) {
	reads := 0
	read := func() (string, string, error) {
		reads++
		if reads < 3 {
			return "", "", errors.New("etcdserver: request timed out")
		}
		return "registry.example/op:v1", "docker-pullable://registry.example/op@" + testDigest, nil
	}
	img, id, err := waitForOwnDigest(read, time.Second, time.Millisecond)
	if err != nil || img != "registry.example/op:v1" || id == "" || reads != 3 {
		t.Fatalf("image=%q imageID=%q err=%v after %d reads, want the digest on the third", img, id, err, reads)
	}
}

// A read still failing when the bound runs out is the error the caller exits
// on, so the kubelet restarts the operator rather than it running for its
// whole life on the shell staging scripts.
func TestAnOwnPodReadFailingForTheWholeBoundIsAnError(t *testing.T) {
	reads := 0
	failure := errors.New("connection refused")
	read := func() (string, string, error) { reads++; return "", "", failure }
	start := time.Now()
	img, id, err := waitForOwnDigest(read, 50*time.Millisecond, 5*time.Millisecond)
	if !errors.Is(err, failure) || img != "" || id != "" {
		t.Fatalf("image=%q imageID=%q err=%v, want the read's error", img, id, err)
	}
	if reads < 2 || time.Since(start) < 50*time.Millisecond {
		t.Fatalf("gave up after %d reads in %s, want it to keep reading for the bound", reads, time.Since(start))
	}
}

// Forbidden (RBAC without get on pods) and NotFound (HOSTNAME isn't the pod's
// name) won't clear on a restart, so they are neither retried nor an error:
// exiting on them would crash-loop the operator. It runs degraded instead,
// with the shell staging scripts and run claims refused, as it did before
// the startup wait.
func TestAnOwnPodReadThatCannotSucceedIsNotRetriedOrFatal(t *testing.T) {
	pods := schema.GroupResource{Resource: "pods"}
	for name, failure := range map[string]error{
		"forbidden": apierrors.NewForbidden(pods, "op-0", errors.New("no get on pods")),
		"not found": apierrors.NewNotFound(pods, "op-0"),
	} {
		reads := 0
		read := func() (string, string, error) { reads++; return "", "", failure }
		img, id, err := waitForOwnDigest(read, time.Hour, time.Millisecond)
		if err != nil || img != "" || id != "" || reads != 1 {
			t.Errorf("%s: image=%q imageID=%q err=%v after %d reads, want one read and no image, no error", name, img, id, err, reads)
		}
	}
}
