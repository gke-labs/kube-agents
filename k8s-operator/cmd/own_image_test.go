package main

import (
	"testing"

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
