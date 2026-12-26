// Package profilepod renders the parts of an AgentProfile pod that come from
// the profile's persona and tools images. It is the mount contract between the
// persona format (#3656) and the dispatcher that runs profile pods (#3655):
//
//   - persona.image is mounted read-only at PersonaMountPath;
//   - each spec.tools entry is mounted read-only at ToolsMountRoot/<name>, and
//     its bin/ directory joins the end of PATH, in list order.
//
// An image's payload lives under PayloadDir (/files) inside the image, in both
// mount modes, so one image works on every cluster: with image volumes the
// mount selects that directory with a subPath, and when staged only that
// directory is copied. The rest of the image (a /bin/sh the staging fallback
// needs, say) never reaches the mount, so it can't land on PATH.
//
// The package holds no controller state. Callers pass the profile and whether
// the cluster can mount image volumes, and put the result into whichever pod
// template they render (a warm-pool Deployment or a per-task Job).
package profilepod

import (
	"fmt"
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

	// ToolsMountRoot is the parent of every tools image's mount.
	ToolsMountRoot = "/opt/tools"

	// PayloadDir is the directory inside a persona or tools image whose
	// content is mounted. A tools image's binaries go in PayloadDir/bin.
	PayloadDir = "files"

	personaVolumeName = "persona"
	toolVolumePrefix  = "tool-"
	stagePrefix       = "stage-"
)

// The stager (#9327): the static copier the staging containers run in place of
// /bin/sh, so a staged image needs no shell. It ships in the operator's image
// at StagerSource. A first init container, run from that image, installs it
// into the StagerName emptyDir, and each staging container mounts that
// read-only at StagerMountPath and runs StagerBinary. The gateway pod's
// AgentPlugin staging uses the same container, volume and paths.
const (
	// StagerName names both the installing init container and its volume. It
	// can't be a staging container's name, which starts with stage-.
	StagerName = "kube-agents-stager"
	// StagerSource is the copier's path in the operator image.
	StagerSource = "/stage"
	// StagerMountPath is where the staging containers mount the stager's
	// volume: under /opt, which the AgentPlugin mode never copies from, and
	// beside no persona or tools mount.
	StagerMountPath = "/opt/kube-agents-stager"
	// StagerBinary is the installed copier, as the staging containers run it.
	StagerBinary = StagerMountPath + "/stage"
	// StagerSizeLimit bounds the stager's volume. The copier is a static
	// binary of about 2 MiB; the rest is headroom for a larger build.
	StagerSizeLimit = "16Mi"
)

// StagerVolume is the emptyDir the stager installs the copier into.
func StagerVolume() corev1.Volume {
	return corev1.Volume{
		Name:         StagerName,
		VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{SizeLimit: ptr.To(resource.MustParse(StagerSizeLimit))}},
	}
}

// StagerMount is a staging container's read-only mount of the copier.
func StagerMount() corev1.VolumeMount {
	return corev1.VolumeMount{Name: StagerName, MountPath: StagerMountPath, ReadOnly: true}
}

// StagerInitContainer installs the copier from image, the operator's own
// image by digest, so the copier is always the running operator's. It takes
// the securityContext and resources of the staging containers it runs ahead
// of; its ephemeral storage is the volume's limit plus logsAllowance.
func StagerInitContainer(image string, securityContext *corev1.SecurityContext, resources corev1.ResourceRequirements, logsAllowance string) corev1.Container {
	resources = *resources.DeepCopy()
	ephemeral := resource.MustParse(StagerSizeLimit)
	ephemeral.Add(resource.MustParse(logsAllowance))
	if resources.Requests == nil {
		resources.Requests = corev1.ResourceList{}
	}
	if resources.Limits == nil {
		resources.Limits = corev1.ResourceList{}
	}
	resources.Requests[corev1.ResourceEphemeralStorage] = ephemeral
	resources.Limits[corev1.ResourceEphemeralStorage] = ephemeral.DeepCopy()
	return corev1.Container{
		Name:            StagerName,
		Image:           image,
		ImagePullPolicy: corev1.PullIfNotPresent,
		Command:         []string{StagerSource, "install", StagerBinary},
		Resources:       resources,
		SecurityContext: securityContext.DeepCopy(),
		VolumeMounts:    []corev1.VolumeMount{{Name: StagerName, MountPath: StagerMountPath}},
	}
}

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
	// PathSuffix is the tools' bin directories joined with ':', in list order,
	// for the caller to put behind the container's PATH. Empty when the
	// profile has no tools.
	PathSuffix string

	stagerImage string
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
// container that copies PayloadDir into it, the way AgentPlugin images are
// staged. With stagerImage (the operator's own image by digest) the copy is
// the stager's copier, so the image needs no shell; without it (the operator
// could not read its own image) it is a /bin/sh script, and the image must
// ship a shell.
func RenderPersonaAndTools(profile *agentv1alpha1.AgentProfile, imageVolumesSupported bool, stagerImage string) Rendered {
	r := Rendered{stagerImage: stagerImage}
	r.add(personaVolumeName, profile.Spec.Persona.Image, nil, PersonaMountPath, personaStagingSizeLimit, imageVolumesSupported)

	bins := make([]string, 0, len(profile.Spec.Tools))
	for _, tool := range profile.Spec.Tools {
		mountPath := ToolMountPath(tool.Name)
		r.add(toolVolumePrefix+tool.Name, tool.Image, tool.ImagePullPolicy, mountPath, toolStagingSizeLimit, imageVolumesSupported)
		bins = append(bins, path.Join(mountPath, "bin"))
	}
	r.PathSuffix = strings.Join(bins, ":")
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
		if r.stagerImage != "" && len(r.InitContainers) == 0 {
			r.Volumes = append(r.Volumes, StagerVolume())
			r.InitContainers = append(r.InitContainers, StagerInitContainer(r.stagerImage, stagingSecurityContext(), stagingResources, stagingLogsAllowance))
		}
		r.InitContainers = append(r.InitContainers, stagingContainer(volume, image, pullPolicy, mountPath, sizeLimit, r.stagerImage != ""))
	}
	mount := corev1.VolumeMount{Name: volume, MountPath: mountPath, ReadOnly: true}
	if imageVolumesSupported {
		mount.SubPath = PayloadDir
	}
	r.Mounts = append(r.Mounts, mount)
}

// stagingContainer copies an image's PayloadDir into its emptyDir, entry by
// entry. It never copies the directory itself onto the mount: cp -a would then
// re-apply /files's mode and times to the kubelet-owned mount root, which GNU
// cp treats as an error when the container is not root. It fails
// when the image has no PayloadDir or the copy is empty, so a mis-built image
// stops the pod instead of starting a harness with an empty mount. It copies
// nothing else from the image: unlike AgentPlugin's staging there is no
// top-level fallback, which would also have copied the mount into itself for
// /persona.
//
// With useStager it runs the stager's copier in payload mode, which does the
// same, instead of the script.
func stagingContainer(volume, image string, pullPolicy corev1.PullPolicy, mountPath, sizeLimit string, useStager bool) corev1.Container {
	resources := *stagingResources.DeepCopy()
	ephemeral := resource.MustParse(sizeLimit)
	ephemeral.Add(resource.MustParse(stagingLogsAllowance))
	resources.Requests[corev1.ResourceEphemeralStorage] = ephemeral
	resources.Limits[corev1.ResourceEphemeralStorage] = ephemeral.DeepCopy()
	script := fmt.Sprintf(`set -e
src=/%s
dst=%q
[ -d "$src" ] || { echo "image has no $src directory; a persona or tools image keeps its payload there" >&2; exit 1; }
for item in "$src"/* "$src"/.[!.]* "$src"/..?*; do
  [ -e "$item" ] || [ -L "$item" ] || continue
  cp -a "$item" "$dst"/
done
[ -n "$(ls -A "$dst")" ] || { echo "$src is empty" >&2; exit 1; }`, PayloadDir, mountPath)
	command := []string{"/bin/sh", "-c", script}
	mounts := []corev1.VolumeMount{{Name: volume, MountPath: mountPath}}
	if useStager {
		command = []string{StagerBinary, "payload", "/" + PayloadDir, mountPath}
		mounts = append(mounts, StagerMount())
	}
	return corev1.Container{
		Name:            stagePrefix + volume,
		Image:           image,
		ImagePullPolicy: pullPolicy,
		Command:         command,
		Resources:       resources,
		SecurityContext: stagingSecurityContext(),
		VolumeMounts:    mounts,
	}
}

// stagingSecurityContext is the staging containers' securityContext, the
// stager's too.
func stagingSecurityContext() *corev1.SecurityContext {
	return &corev1.SecurityContext{
		AllowPrivilegeEscalation: ptr.To(false),
		ReadOnlyRootFilesystem:   ptr.To(true),
		Capabilities:             &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}},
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
