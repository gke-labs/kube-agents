package controller

import (
	"context"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/profilepod"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/stagecopy"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/stagecopy/stagecopytest"
)

const testDigest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

func TestTheStagerIsPinnedToTheRunningDigest(t *testing.T) {
	for name, tc := range map[string]struct{ spec, imageID, want string }{
		"tag, containerd imageID":     {"us-docker.pkg.dev/p/r/k8s-operator:v0.56.0", "us-docker.pkg.dev/p/r/k8s-operator@" + testDigest, "us-docker.pkg.dev/p/r/k8s-operator@" + testDigest},
		"tag, docker-pullable prefix": {"ghcr.io/x/op:v1", "docker-pullable://ghcr.io/x/op@" + testDigest, "ghcr.io/x/op@" + testDigest},
		"registry port":               {"localhost:5000/op:dev", "localhost:5000/op@" + testDigest, "localhost:5000/op@" + testDigest},
		"no tag":                      {"registry.example/op", "registry.example/op@" + testDigest, "registry.example/op@" + testDigest},
		"spec pinned by digest":       {"mirror.example/op@" + testDigest, "", "mirror.example/op@" + testDigest},
		"spec tag and digest":         {"registry.example/op:v1@" + testDigest, "", "registry.example/op:v1@" + testDigest},
		"no imageID yet":              {"registry.example/op:v1", "", ""},
		"imageID without a digest":    {"registry.example/op:v1", "sha256:abc", ""},
		"no spec image":               {"", "registry.example/op@" + testDigest, ""},
	} {
		if got := StagerImageRef(tc.spec, tc.imageID); got != tc.want {
			t.Errorf("%s: StagerImageRef(%q, %q) = %q, want %q", name, tc.spec, tc.imageID, got, tc.want)
		}
	}
}

func stagedPlugins(agent *agentv1alpha1.PlatformAgent) []*agentv1alpha1.AgentPlugin {
	return []*agentv1alpha1.AgentPlugin{pluginVolumeTestPlugin("alpha", agent.Name), pluginVolumeTestPlugin("beta", agent.Name)}
}

func TestWithTheStagerEachPluginIsStagedByTheCopier(t *testing.T) {
	agent := a2aTestAgent()
	plugins := stagedPlugins(agent)
	spec := buildPodTemplateSpec(agent, "h", "h", "h", "h", plugins, renderOptions{stagerImage: testStagerImage}).Spec

	names := podContainerNames(spec)
	stagerAt := slices.Index(names, profilepod.StagerName)
	if stagerAt < 0 {
		t.Fatalf("no stager in %v", names)
	}
	stager := spec.InitContainers[stagerAt]
	if stager.Image != testStagerImage || !isOperatorStagerContainer(stager) {
		t.Errorf("stager %+v, want the operator's image and the install command", stager)
	}
	for _, p := range plugins {
		at := slices.Index(names, buildPluginStagingContainerName(p.Name))
		if at < stagerAt {
			t.Fatalf("staging container for %s at %d, want after the stager at %d", p.Name, at, stagerAt)
		}
		c := spec.InitContainers[at]
		if !isOperatorStagingContainer(c, p) || c.Command[0] != profilepod.StagerBinary {
			t.Errorf("%s staging command %q, want the copier", p.Name, c.Command)
		}
		mount := c.VolumeMounts[0].MountPath
		if want := []string{profilepod.StagerBinary, pluginStagerMode, mount}; !slices.Equal(c.Command, want) {
			t.Errorf("%s command %q, want %q", p.Name, c.Command, want)
		}
		if !slices.ContainsFunc(c.VolumeMounts, func(m corev1.VolumeMount) bool {
			return m.Name == profilepod.StagerName && m.ReadOnly && m.MountPath == profilepod.StagerMountPath
		}) {
			t.Errorf("%s mounts %+v, want the stager read-only", p.Name, c.VolumeMounts)
		}
		if c.SecurityContext.String() != stager.SecurityContext.String() {
			t.Errorf("%s securityContext differs from the stager's", p.Name)
		}
	}
	if !slices.ContainsFunc(spec.Volumes, func(v corev1.Volume) bool { return v.Name == profilepod.StagerName && v.EmptyDir != nil }) {
		t.Error("no stager emptyDir in the pod's volumes")
	}
	for _, c := range spec.Containers {
		for _, m := range c.VolumeMounts {
			if m.Name == profilepod.StagerName {
				t.Errorf("container %s mounts the stager's volume", c.Name)
			}
		}
	}
}

// The fallback: an operator that couldn't read its own digest renders the
// pod it rendered before the stager, and image volumes need no staging at all.
func TestWithoutTheStagerTheShellScriptStages(t *testing.T) {
	agent := a2aTestAgent()
	plugins := stagedPlugins(agent)
	for name, opts := range map[string]renderOptions{
		"no stager image": {},
		"image volumes":   {imageVolumeSupported: true, stagerImage: testStagerImage},
	} {
		spec := buildPodTemplateSpec(agent, "h", "h", "h", "h", plugins, opts).Spec
		if slices.Contains(podContainerNames(spec), profilepod.StagerName) {
			t.Errorf("%s: a stager is rendered", name)
		}
		if slices.ContainsFunc(spec.Volumes, func(v corev1.Volume) bool { return v.Name == profilepod.StagerName }) {
			t.Errorf("%s: a stager volume is rendered", name)
		}
		for _, c := range spec.InitContainers {
			if strings.HasPrefix(c.Name, pluginStagingContainerPrefix) && c.Command[0] != "/bin/sh" {
				t.Errorf("%s: %s runs %q, want the shell script", name, c.Name, c.Command)
			}
		}
	}
	if spec := buildPodTemplateSpec(agent, "h", "h", "h", "h", nil, renderOptions{stagerImage: testStagerImage}).Spec; slices.Contains(podContainerNames(spec), profilepod.StagerName) {
		t.Error("a stager is rendered with no plugin to stage")
	}
}

// rebasedPluginScript is pluginStageScript with the image root moved from /
// to root, so it runs against a fixture: every other byte is the script the
// operator renders.
func rebasedPluginScript(t *testing.T, root, mountPath string) string {
	return stagecopytest.Rebase(t, pluginStageScript(mountPath),
		"if [ -d /files ]; then cp -a /files/. ", "if [ -d "+root+"/files ]; then cp -a "+root+"/files/. ",
		"for item in /*;", "for item in "+root+"/*;",
		`case "$item" in`, `case "${item#`+root+`}" in`,
	)
}

// The copier's plugin mode stages what the shell script does, run against
// the same image tree, on both of the script's branches.
func TestThePluginCopierStagesWhatTheScriptDoes(t *testing.T) {
	common := []stagecopytest.Entry{
		{Path: "etc/passwd", Body: "system"},
		{Path: "usr/bin/env", Body: "system"},
		{Path: "lib64/ld.so", Body: "system"},
		{Path: ".dockerenv", Body: "hidden at the root"},
	}
	for name, fixture := range map[string][]stagecopytest.Entry{
		"with /files": append([]stagecopytest.Entry{
			{Path: "files/plugin.yaml", Body: "name: x"},
			{Path: "files/.hidden", Body: "kept under /files", Mode: 0o600},
			{Path: "files/skills/a/SKILL.md", Body: "a"},
			{Path: "files/bin", Dir: true, Mode: 0o750},
			{Path: "files/bin/run", Body: "#!x", Mode: 0o755},
			{Path: "files/link", Link: "plugin.yaml"},
			{Path: "plugin.yaml", Body: "outside /files: not staged"},
		}, common...),
		// The script's [ -d ] follows a /files symlink, and so must the
		// copier: staged are the link target's entries, not the root's.
		"with /files a link to a directory": append([]stagecopytest.Entry{
			{Path: "real/plugin.yaml", Body: "name: x"},
			{Path: "real/skills/a/SKILL.md", Body: "a"},
			{Path: "files", Link: "real"},
			{Path: "plugin.yaml", Body: "outside /files: not staged"},
		}, common...),
		"without /files": append([]stagecopytest.Entry{
			{Path: "plugin.yaml", Body: "name: x"},
			{Path: "skills/a/SKILL.md", Body: "a"},
			{Path: "skills/a/ro", Body: "read only", Mode: 0o444},
			{Path: "tools", Dir: true, Mode: 0o750},
			{Path: "tools/run", Body: "#!x", Mode: 0o755},
			{Path: "link", Link: "plugin.yaml"},
			{Path: "dangling", Link: "nowhere"},
		}, common...),
	} {
		t.Run(name, func(t *testing.T) {
			byScript, byCopier := t.TempDir(), t.TempDir()
			for _, root := range []string{byScript, byCopier} {
				stagecopytest.Build(t, root, fixture)
			}
			mount := "home/hermes/plugins/x"
			stagecopytest.RunScript(t, rebasedPluginScript(t, byScript, filepath.Join(byScript, mount)), false)
			if err := stagecopy.Plugin(byCopier, filepath.Join(byCopier, mount)); err != nil {
				t.Fatal(err)
			}
			got, want := stagecopytest.Snapshot(t, filepath.Join(byCopier, mount)), stagecopytest.Snapshot(t, filepath.Join(byScript, mount))
			if len(want) == 0 || !slices.Equal(got, want) {
				t.Fatalf("copier staged\n%q\nscript staged\n%q", got, want)
			}
		})
	}
}

func TestThePluginCopierFailsWhereTheScriptDoes(t *testing.T) {
	root := t.TempDir()
	stagecopytest.Build(t, root, []stagecopytest.Entry{{Path: "etc/passwd", Body: "x"}, {Path: ".hidden", Body: "x"}})
	stagecopytest.RunScript(t, rebasedPluginScript(t, root, filepath.Join(root, "opt/p")), true)
	if err := stagecopy.Plugin(root, filepath.Join(root, "opt/q")); err == nil {
		t.Fatal("the copier succeeded where the script fails")
	}
	if _, err := os.Stat(filepath.Join(root, "opt/q")); err != nil {
		t.Fatalf("the copier didn't create its mount first, as the script's mkdir -p does: %v", err)
	}
}

func stagerPod(t *testing.T, agent *agentv1alpha1.PlatformAgent, plugin *agentv1alpha1.AgentPlugin, stager corev1.ContainerStatus) *corev1.Pod {
	t.Helper()
	pod := gatewayPodWaiting(agent, platformAgentContainerName, reasonPodInitializing)
	pod.Spec.InitContainers = []corev1.Container{
		profilepod.StagerInitContainer(testStagerImage, hardenedSecurityContext(), pluginStagingResources(), emptyDirLogsAllowance),
		buildPluginStagingInitContainer("/opt/data", plugin, true),
	}
	pod.Status.InitContainerStatuses = []corev1.ContainerStatus{
		stager,
		{Name: buildPluginStagingContainerName(plugin.Name), State: corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: reasonPodInitializing}}},
	}
	return pod
}

// A stager that can't run holds every staging container behind it, so each
// plugin it would have staged is reported with the stager's failure: the pod
// is not left stuck with every plugin looking healthy.
func TestAFailedStagerIsReportedOnEachPluginItHolds(t *testing.T) {
	agent := podReadAgent()
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "demo", Namespace: agent.Namespace},
		Spec:       agentv1alpha1.AgentPluginSpec{Image: "example.com/demo:v1"},
	}
	for name, tc := range map[string]struct {
		state      corev1.ContainerStatus
		wantReason string
		wantIn     string
	}{
		"image not pulled": {corev1.ContainerStatus{Name: profilepod.StagerName, State: corev1.ContainerState{
			Waiting: &corev1.ContainerStateWaiting{Reason: "ImagePullBackOff", Message: "back-off pulling"}}}, pluginFailureReasonImagePull, "back-off pulling"},
		"install failed": {corev1.ContainerStatus{Name: profilepod.StagerName, State: corev1.ContainerState{
			Terminated: &corev1.ContainerStateTerminated{ExitCode: 1, Message: "stage: no space left on device"}}}, pluginFailureReasonStaging, "no space left on device"},
		"crash looping": {corev1.ContainerStatus{Name: profilepod.StagerName,
			State:                corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: "CrashLoopBackOff"}},
			LastTerminationState: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{ExitCode: 1, Message: "stage: boom"}}}, pluginFailureReasonStaging, "exited with code 1 (stage: boom)"},
		"still starting": {corev1.ContainerStatus{Name: profilepod.StagerName, State: corev1.ContainerState{
			Waiting: &corev1.ContainerStateWaiting{Reason: reasonContainerCreating}}}, "", ""},
	} {
		r, _ := podReadRig(t, agent, stagerPod(t, agent, plugin, tc.state))
		failures, err := r.detectPluginFailures(context.Background(), agent, []*agentv1alpha1.AgentPlugin{plugin})
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		f, got := failures[plugin.Name]
		if got != (tc.wantReason != "") {
			t.Fatalf("%s: failure reported = %v, want %v", name, got, tc.wantReason != "")
		}
		if !got {
			continue
		}
		if f.reason != tc.wantReason || !strings.Contains(f.message, tc.wantIn) || !strings.Contains(f.message, profilepod.StagerName) || !strings.Contains(f.message, testStagerImage) {
			t.Errorf("%s: failure %+v, want reason %s naming the stager, its image and %q", name, f, tc.wantReason, tc.wantIn)
		}
	}
}

// Staging failures are read from both shapes, whichever the operator renders
// now: detection reads the pod's own init containers, never the operator's
// stager setting, so a pod the previous operator rendered with the shell
// script (the upgrade) and one rendered with the copier (read after a restart
// that lost the digest, or a rollback) are both reported.
func TestAStagingFailureIsReadFromEitherShape(t *testing.T) {
	agent := podReadAgent()
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "demo", Namespace: agent.Namespace},
		Spec:       agentv1alpha1.AgentPluginSpec{Image: "example.com/demo:v1"},
	}
	failing := corev1.ContainerStatus{
		Name:  buildPluginStagingContainerName(plugin.Name),
		State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{ExitCode: 1}},
	}
	for name, container := range map[string]corev1.Container{
		"shell shape":  buildPluginStagingInitContainer("/opt/data", plugin, false),
		"copier shape": buildPluginStagingInitContainer("/opt/data", plugin, true),
	} {
		pod := gatewayPodWaiting(agent, platformAgentContainerName, reasonPodInitializing)
		pod.Spec.InitContainers = []corev1.Container{container}
		pod.Status.InitContainerStatuses = []corev1.ContainerStatus{failing}
		r, _ := podReadRig(t, agent, pod)
		failures, err := r.detectPluginFailures(context.Background(), agent, []*agentv1alpha1.AgentPlugin{plugin})
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if f, ok := failures[plugin.Name]; !ok || f.reason != pluginFailureReasonStaging {
			t.Errorf("%s: failure %+v (reported %v), want StagingFailed", name, f, ok)
		}
	}
}

// A CR init container under the stager's name, or shaped like it on another
// volume, is not the operator's stager.
func TestOnlyTheOperatorsStagerCountsAsTheStager(t *testing.T) {
	own := profilepod.StagerInitContainer(testStagerImage, hardenedSecurityContext(), pluginStagingResources(), emptyDirLogsAllowance)
	if !isOperatorStagerContainer(own) {
		t.Fatal("the operator's own stager is not recognised")
	}
	other := own.DeepCopy()
	other.VolumeMounts = []corev1.VolumeMount{{Name: "cr-scratch", MountPath: profilepod.StagerMountPath}}
	for name, c := range map[string]corev1.Container{
		"CR's, under the name":        {Name: profilepod.StagerName, Image: "cr/x", Command: []string{"/bin/true"}},
		"its command, another volume": *other,
	} {
		if isOperatorStagerContainer(c) {
			t.Errorf("%s: recognised as the operator's stager", name)
		}
	}
}

// A copier-shape staging failure is not blamed on a missing shell: the
// container never ran one, and an ENOENT from the copier names a path in the
// image, not /bin/sh (#9327).
func TestACopierStagingFailureDoesNotBlameAShell(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"}}
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-gateway-xyz", Namespace: "test-ns", Labels: map[string]string{"app": "test-agent-gateway"}},
		Spec: corev1.PodSpec{InitContainers: []corev1.Container{{
			Name:    "stage-custom-plugin",
			Command: []string{profilepod.StagerBinary, pluginStagerMode, "/home/hermes/plugins/custom"},
		}}},
		Status: corev1.PodStatus{
			InitContainerStatuses: []corev1.ContainerStatus{{
				Name: "stage-custom-plugin",
				State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{
					ExitCode: 1, Reason: "Error", Message: "open /files/x: no such file or directory",
				}},
			}},
			Conditions: []corev1.PodCondition{{Type: corev1.PodScheduled, Status: corev1.ConditionTrue}},
		},
	}
	r := &PlatformAgentReconciler{Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, pod).Build(), Scheme: scheme}
	phase, _, message := r.getDeploymentStatusDetails(context.Background(), agent, true)
	if phase != "Degraded" || !strings.Contains(message, "open /files/x") {
		t.Fatalf("phase=%q message=%q, want Degraded with the copier's error", phase, message)
	}
	if strings.Contains(message, "/bin/sh") {
		t.Errorf("message %q blames a missing shell on the copier shape", message)
	}
	if got := formatStagingFailureMessage(127, "exec: no such file or directory", "img", false); strings.Contains(got, "/bin/sh") {
		t.Errorf("formatStagingFailureMessage without a shell: %q", got)
	}
	if got := formatStagingFailureMessage(127, "exec /bin/sh: no such file or directory", "img", true); !strings.Contains(got, "missing /bin/sh") {
		t.Errorf("formatStagingFailureMessage with a shell: %q", got)
	}
}

// The copier shape is the operator's only when it copies into that plugin's
// own mount: a container under the staging name whose copier writes
// elsewhere is not recognised as the operator's (#9327).
func TestACopierStagingContainerIsRecognisedOnlyOnItsPluginsMount(t *testing.T) {
	p := pluginVolumeTestPlugin("alpha", "agent")
	mount := corev1.VolumeMount{Name: buildPluginVolumeName(p.Name), MountPath: "/home/hermes/plugins/alpha"}
	c := corev1.Container{
		Name:         buildPluginStagingContainerName(p.Name),
		Command:      []string{profilepod.StagerBinary, pluginStagerMode, mount.MountPath},
		VolumeMounts: []corev1.VolumeMount{mount},
	}
	if !isOperatorStagingContainer(c, p) {
		t.Fatalf("the operator's copier shape %q was not recognised", c.Command)
	}
	c.Command = []string{profilepod.StagerBinary, pluginStagerMode, "/home/hermes/elsewhere"}
	if isOperatorStagingContainer(c, p) {
		t.Errorf("a copier writing to %q, not the plugin's mount, was recognised", c.Command[2])
	}
}

// A "missing /bin/sh" staging failure on an operator with no stager says why
// it ran the shell script: it couldn't read its own pod or digest at startup.
// After the shell-less images, that is the failure a trimmed-RBAC install
// sees, and the message points at the operator rather than the image. With
// the stager in use the shell path isn't rendered, so the note is absent.
func TestAMissingShellFailureNamesTheOperatorsFallbackWhenItHasNoStager(t *testing.T) {
	SetStagerImage("")
	t.Cleanup(func() { SetStagerImage("") })
	shell := formatStagingFailureMessage(127, "exec /bin/sh: no such file or directory", "img", true)
	if !strings.Contains(shell, "missing /bin/sh") || !strings.Contains(shell, "may get its own pod") {
		t.Errorf("without the stager: %q, want the shell diagnosis and the operator's fallback", shell)
	}
	SetStagerImage(testStagerImage)
	if got := formatStagingFailureMessage(127, "exec /bin/sh: no such file or directory", "img", true); strings.Contains(got, "may get its own pod") {
		t.Errorf("with the stager: %q, want no fallback note", got)
	}
	if got := formatStagingFailureMessage(1, "copy failed", "img", false); strings.Contains(got, "may get its own pod") {
		t.Errorf("a copier failure: %q, want no fallback note", got)
	}
}
