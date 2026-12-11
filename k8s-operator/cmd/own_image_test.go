package main

import (
	"errors"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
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
	img, id := waitForOwnDigest(read, time.Second, time.Millisecond)
	if img != "registry.example/op:v1" || id == "" || reads != 3 {
		t.Fatalf("image=%q imageID=%q after %d reads, want the digest on the third", img, id, reads)
	}
}

func TestTheOwnDigestWaitGivesUpAfterItsBound(t *testing.T) {
	reads := 0
	read := func() (string, string, error) { reads++; return "registry.example/op:v1", "", nil }
	start := time.Now()
	img, id := waitForOwnDigest(read, 50*time.Millisecond, 5*time.Millisecond)
	if img != "registry.example/op:v1" || id != "" {
		t.Fatalf("image=%q imageID=%q, want the image and no digest", img, id)
	}
	if reads < 2 || time.Since(start) < 50*time.Millisecond {
		t.Fatalf("gave up after %d reads in %s, want it to keep reading for the bound", reads, time.Since(start))
	}
}

func TestAPinnedOrUnreadOwnImageIsNotWaitedFor(t *testing.T) {
	for name, read := range map[string]func() (string, string, error){
		"pinned by digest": func() (string, string, error) { return "registry.example/op@" + testDigest, "", nil },
		"no image":         func() (string, string, error) { return "", "", nil },
		"read failed":      func() (string, string, error) { return "", "", errors.New("forbidden") },
	} {
		reads := 0
		counted := func() (string, string, error) { reads++; return read() }
		waitForOwnDigest(counted, time.Hour, time.Millisecond)
		if reads != 1 {
			t.Errorf("%s: %d reads, want one", name, reads)
		}
	}
}
