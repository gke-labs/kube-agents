package profilepod

import (
	"os"
	"path/filepath"
	"slices"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	"k8s.io/apimachinery/pkg/api/resource"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/stagecopy"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/stagecopy/stagecopytest"
)

const stagerImage = "registry.example/k8s-operator@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

func TestWithTheStagerTheCopyNeedsNoShell(t *testing.T) {
	r := RenderPersonaAndTools(profile(agentv1alpha1.AgentProfileTool{Name: "jq", Image: "registry.example/jq:1"}), false, stagerImage)

	if len(r.InitContainers) != 3 {
		t.Fatalf("want the stager then one staging container per image, got %d", len(r.InitContainers))
	}
	stager := r.InitContainers[0]
	if stager.Name != StagerName || stager.Image != stagerImage {
		t.Fatalf("first init container %q from %q, want %q from the operator's image", stager.Name, stager.Image, StagerName)
	}
	if want := []string{StagerSource, "install", StagerBinary}; !slices.Equal(stager.Command, want) {
		t.Errorf("stager command %q, want %q", stager.Command, want)
	}
	if len(stager.VolumeMounts) != 1 || !equality.Semantic.DeepEqual(stager.VolumeMounts[0], corev1.VolumeMount{Name: StagerName, MountPath: StagerMountPath}) {
		t.Errorf("stager mounts %+v, want its volume writable at %s", stager.VolumeMounts, StagerMountPath)
	}
	var volume *corev1.Volume
	for i := range r.Volumes {
		if r.Volumes[i].Name == StagerName {
			volume = &r.Volumes[i]
		}
	}
	if volume == nil || volume.EmptyDir == nil || volume.EmptyDir.SizeLimit.Cmp(resource.MustParse(StagerSizeLimit)) != 0 {
		t.Fatalf("stager volume %+v, want an emptyDir of %s", volume, StagerSizeLimit)
	}
	for _, m := range r.Mounts {
		if m.Name == StagerName {
			t.Errorf("the harness mounts the stager's volume: %+v", m)
		}
	}
	for _, c := range r.InitContainers[1:] {
		mount := c.VolumeMounts[0].MountPath
		if want := []string{StagerBinary, "payload", "/files", mount}; !slices.Equal(c.Command, want) {
			t.Errorf("%s command %q, want %q", c.Name, c.Command, want)
		}
		if !slices.ContainsFunc(c.VolumeMounts, func(m corev1.VolumeMount) bool { return equality.Semantic.DeepEqual(m, StagerMount()) }) || !StagerMount().ReadOnly {
			t.Errorf("%s mounts %+v, want the stager read-only", c.Name, c.VolumeMounts)
		}
		if !equality.Semantic.DeepEqual(c.SecurityContext, stager.SecurityContext) {
			t.Errorf("%s securityContext %+v differs from the stager's %+v", c.Name, c.SecurityContext, stager.SecurityContext)
		}
		for _, name := range []corev1.ResourceName{corev1.ResourceCPU, corev1.ResourceMemory} {
			if c.Resources.Requests[name] != stager.Resources.Requests[name] || c.Resources.Limits[name] != stager.Resources.Limits[name] {
				t.Errorf("%s %s resources differ from the stager's", c.Name, name)
			}
		}
	}
	want := resource.MustParse(StagerSizeLimit)
	want.Add(resource.MustParse(stagingLogsAllowance))
	if got := stager.Resources.Requests[corev1.ResourceEphemeralStorage]; got.Cmp(want) != 0 {
		t.Errorf("stager ephemeral-storage request %s, want %s", got.String(), want.String())
	}
}

func TestWithImageVolumesThereIsNoStager(t *testing.T) {
	r := RenderPersonaAndTools(profile(), true, stagerImage)
	if len(r.InitContainers) != 0 {
		t.Fatalf("image volumes stage nothing, got %d init containers", len(r.InitContainers))
	}
	for _, v := range r.Volumes {
		if v.Name == StagerName {
			t.Fatal("image volumes need no stager volume")
		}
	}
}

// The copier's payload mode stages what the script does, run against the
// same tree: the script is the one stagingContainer renders, its source
// rebased from /files to the fixture's.
func TestThePayloadCopierStagesWhatTheScriptDoes(t *testing.T) {
	for name, fixture := range map[string][]stagecopytest.Entry{
		"a directory": {
			{Path: "files/persona.md", Body: "# persona"},
			{Path: "files/.hidden", Body: "dotfile", Mode: 0o600},
			{Path: "files/..odd", Body: "the script's ..?* glob"},
			{Path: "files/skills/a/SKILL.md", Body: "a"},
			{Path: "files/bin", Dir: true, Mode: 0o750},
			{Path: "files/bin/tool", Body: "#!x", Mode: 0o755},
			{Path: "files/bin/ro", Body: "read only", Mode: 0o444},
			{Path: "files/link", Link: "persona.md"},
			{Path: "files/dangling", Link: "nowhere"},
			{Path: "etc/passwd", Body: "outside the payload"},
		},
		// The script's [ -d ] follows a symlinked payload directory, and
		// so must the copier: staged are the target's entries.
		"a link to a directory": {
			{Path: "real/persona.md", Body: "# persona"},
			{Path: "real/skills/a/SKILL.md", Body: "a"},
			{Path: "files", Link: "real"},
			{Path: "etc/passwd", Body: "outside the payload"},
		},
	} {
		t.Run(name, func(t *testing.T) {
			root := t.TempDir()
			stagecopytest.Build(t, root, fixture)

			byScript := filepath.Join(t.TempDir(), "mnt")
			byCopier := filepath.Join(t.TempDir(), "mnt")
			for _, d := range []string{byScript, byCopier} {
				if err := os.MkdirAll(d, 0o755); err != nil {
					t.Fatal(err)
				}
			}
			script := stagingContainer("persona", "img", corev1.PullIfNotPresent, byScript, personaStagingSizeLimit, false).Command[2]
			stagecopytest.RunScript(t, stagecopytest.Rebase(t, script, "src=/files", "src="+filepath.Join(root, "files")), false)
			if err := stagecopy.Payload(filepath.Join(root, "files"), byCopier); err != nil {
				t.Fatal(err)
			}
			got, want := stagecopytest.Snapshot(t, byCopier), stagecopytest.Snapshot(t, byScript)
			if len(want) == 0 || !slices.Equal(got, want) {
				t.Fatalf("copier staged\n%q\nscript staged\n%q", got, want)
			}
		})
	}
}

func TestThePayloadCopierFailsWhereTheScriptDoes(t *testing.T) {
	for name, fixture := range map[string][]stagecopytest.Entry{
		"no payload directory": {{Path: "etc/passwd", Body: "x"}},
		"empty payload":        {{Path: "files", Dir: true}},
	} {
		t.Run(name, func(t *testing.T) {
			root := t.TempDir()
			stagecopytest.Build(t, root, fixture)
			dst := t.TempDir()
			script := stagingContainer("persona", "img", corev1.PullIfNotPresent, dst, personaStagingSizeLimit, false).Command[2]
			stagecopytest.RunScript(t, stagecopytest.Rebase(t, script, "src=/files", "src="+filepath.Join(root, "files")), true)
			if err := stagecopy.Payload(filepath.Join(root, "files"), t.TempDir()); err == nil {
				t.Fatal("the copier succeeded where the script fails")
			}
		})
	}
}
