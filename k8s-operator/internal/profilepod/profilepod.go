// Package profilepod renders the parts of an AgentProfile pod that come from
// the profile's persona and tools images. It is the mount contract between the
// persona format (#3656) and the dispatcher that runs profile pods (#3655):
//
//   - persona.image is mounted read-only at PersonaMountPath;
//   - each spec.tools entry is mounted read-only at ToolsMountRoot/<name>, and
//     its bin/ directory joins PATH, in list order.
//
// An image's payload lives under PayloadDir (/files) inside the image, in both
// mount modes, so one image works on every cluster: with image volumes the
// mount selects that directory with a subPath, and when staged only that
// directory is copied. The rest of the image (/stage-files, say) never
// reaches the mount, so it can't land on PATH.
//
// The package holds no controller state. Callers pass the profile and whether
// the cluster can mount image volumes, and put the result into whichever pod
// template they render (a warm-pool Deployment or a per-task Job).
package profilepod

import (
	"path"
	"strings"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// PersonaMountPath is where the persona image is mounted. The worker's
	// persona adapter reads it from here.
	PersonaMountPath = "/persona"
	stageFilesBin    = "/stage-files"

	// ToolsMountRoot is the parent of every tools image's mount.
	ToolsMountRoot = "/opt/tools"

	// PayloadDir is the directory inside a persona or tools image whose
	// content is mounted. A tools image's binaries go in PayloadDir/bin.
	PayloadDir = "files"

	personaVolumeName = "persona"
	toolVolumePrefix  = "tool-"
	stagePrefix       = "stage-"
)

// The staged emptyDirs' sizeLimits. A staging container writes its volume once,
// before the harness starts, and the mount is read-only after, so an image whose
// payload is over the limit fails at the pod's first start, never mid-task. A
// persona's payload is skills and a persona file: sixteen times the largest such
// tree in the repository (agents/platform, 20 MiB), rounded up. No tools image
// ships yet to measure, so each takes the persona's 512Mi too: a tool is a
// binary or a small tree, and 512Mi keeps a pool pod's whole ephemeral request
// inside Autopilot's 10Gi per pod with up to ten tools (agentprofile_pool.go's
// profileWorkerAutopilotToolLimit). Each tools image has its own volume. stagingLogsAllowance is what
// a staging container requests as ephemeral storage on top of its volume, for
// its own logs (its root filesystem is read-only), with the limit equal: a
// LimitRange defaulting a smaller limit would refuse a request with none.
const (
	personaStagingSizeLimit = "512Mi"
	toolStagingSizeLimit    = "512Mi"
	stagingLogsAllowance    = "64Mi"
)

// stagingResources are the staging init containers' fixed requests and limits.
// A staging run is one streaming cp, so it needs little. Setting them matters
// anyway: a namespace quota on requests.cpu or requests.memory rejects a pod
// with any container that lacks them, and on GKE Autopilot an unset request is
// billed at the default.
var stagingResources = corev1.ResourceRequirements{
	Requests: corev1.ResourceList{
		corev1.ResourceCPU:    resource.MustParse("50m"),
		corev1.ResourceMemory: resource.MustParse("64Mi"),
	},
	Limits: corev1.ResourceList{
		corev1.ResourceCPU:    resource.MustParse("500m"),
		corev1.ResourceMemory: resource.MustParse("128Mi"),
	},
}

// Rendered is what a pod template needs from the profile's persona and tools.
type Rendered struct {
	// Volumes go on the pod.
	Volumes []corev1.Volume
	// Mounts go on the harness container. Every one is read-only.
	Mounts []corev1.VolumeMount
	// InitContainers stage the images into their volumes where image volumes
	// are not available. Empty when they are.
	InitContainers []corev1.Container
	// PathPrefix is the tools' bin directories joined with ':', in list order,
	// for the caller to put in front of the container's PATH. Empty when the
	// profile has no tools.
	PathPrefix string
}

// ToolMountPath is where the named tools image is mounted.
func ToolMountPath(name string) string {
	return path.Join(ToolsMountRoot, name)
}

// RenderPersonaAndTools renders the persona and tools mounts for a profile.
//
// With imageVolumesSupported, each image is an image volume, which the kubelet
// mounts read-only, with PayloadDir as the mount's subPath. Without it (GKE
// Autopilot, or Kubernetes below 1.35) each image gets an emptyDir and an init
// container that runs /stage-files to copy PayloadDir into it; such an image
// must then ship /stage-files.
func RenderPersonaAndTools(profile *agentv1alpha1.AgentProfile, imageVolumesSupported bool) Rendered {
	var r Rendered
	r.add(personaVolumeName, profile.Spec.Persona.Image, nil, PersonaMountPath, personaStagingSizeLimit, imageVolumesSupported)

	bins := make([]string, 0, len(profile.Spec.Tools))
	for _, tool := range profile.Spec.Tools {
		mountPath := ToolMountPath(tool.Name)
		r.add(toolVolumePrefix+tool.Name, tool.Image, tool.ImagePullPolicy, mountPath, toolStagingSizeLimit, imageVolumesSupported)
		bins = append(bins, path.Join(mountPath, "bin"))
	}
	r.PathPrefix = strings.Join(bins, ":")
	return r
}

func (r *Rendered) add(volume, image string, policy *corev1.PullPolicy, mountPath, sizeLimit string, imageVolumesSupported bool) {
	pullPolicy := corev1.PullIfNotPresent
	if policy != nil {
		pullPolicy = *policy
	}
	if imageVolumesSupported {
		r.Volumes = append(r.Volumes, corev1.Volume{
			Name: volume,
			VolumeSource: corev1.VolumeSource{
				Image: &corev1.ImageVolumeSource{Reference: image, PullPolicy: pullPolicy},
			},
		})
	} else {
		r.Volumes = append(r.Volumes, corev1.Volume{
			Name:         volume,
			VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{SizeLimit: ptr.To(resource.MustParse(sizeLimit))}},
		})
		r.InitContainers = append(r.InitContainers, stagingContainer(volume, image, pullPolicy, mountPath, sizeLimit))
	}
	mount := corev1.VolumeMount{Name: volume, MountPath: mountPath, ReadOnly: true}
	if imageVolumesSupported {
		mount.SubPath = PayloadDir
	}
	r.Mounts = append(r.Mounts, mount)
}

// stagingContainer copies an image's PayloadDir into its emptyDir via the
// static /stage-files binary (so distroless persona and tools images need no
// /bin/sh or cp). It never re-applies /files's mode onto the kubelet-owned
// mount root, and fails when the image has no PayloadDir or the copy is empty.
func stagingContainer(volume, image string, pullPolicy corev1.PullPolicy, mountPath, sizeLimit string) corev1.Container {
	resources := *stagingResources.DeepCopy()
	ephemeral := resource.MustParse(sizeLimit)
	ephemeral.Add(resource.MustParse(stagingLogsAllowance))
	resources.Requests[corev1.ResourceEphemeralStorage] = ephemeral
	resources.Limits[corev1.ResourceEphemeralStorage] = ephemeral.DeepCopy()
	return corev1.Container{
		Name:            stagePrefix + volume,
		Image:           image,
		ImagePullPolicy: pullPolicy,
		Command:         []string{stageFilesBin, "/" + PayloadDir, mountPath},
		Resources:       resources,
		SecurityContext: &corev1.SecurityContext{
			AllowPrivilegeEscalation: ptr.To(false),
			ReadOnlyRootFilesystem:   ptr.To(true),
			Capabilities:             &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}},
		},
		VolumeMounts: []corev1.VolumeMount{{Name: volume, MountPath: mountPath}},
	}
}

// HelperResources are the fixed requests and limits for a short-lived init
// container beside the staging ones (the persona render, say), with the logs
// allowance as its ephemeral storage, for the same quota and billing reasons.
func HelperResources() corev1.ResourceRequirements {
	resources := *stagingResources.DeepCopy()
	resources.Requests[corev1.ResourceEphemeralStorage] = resource.MustParse(stagingLogsAllowance)
	resources.Limits[corev1.ResourceEphemeralStorage] = resource.MustParse(stagingLogsAllowance)
	return resources
}

// PersonaMount is the harness container's persona mount in r, for another
// container that reads the persona the same way (the same subPath when the
// image is mounted as a volume).
func (r Rendered) PersonaMount() (corev1.VolumeMount, bool) {
	for _, m := range r.Mounts {
		if m.Name == personaVolumeName {
			return m, true
		}
	}
	return corev1.VolumeMount{}, false
}
