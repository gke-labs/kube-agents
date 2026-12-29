package controller

import (
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io/fs"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// statefulSetClaimNames expands each claim template of sts to the claims its
// Pods get, <template>-<StatefulSet>-<ordinal>.
func statefulSetClaimNames(sts *appsv1.StatefulSet) []string {
	replicas := 1
	if sts.Spec.Replicas != nil {
		replicas = int(*sts.Spec.Replicas)
	}
	var names []string
	for _, t := range sts.Spec.VolumeClaimTemplates {
		for n := 0; n < replicas; n++ {
			names = append(names, fmt.Sprintf("%s-%s-%d", t.Name, sts.Name, n))
		}
	}
	return names
}

// Every claim the operator creates for a component other than the agent Pod
// is a managed claim, and the agent Pod's own claims are not: rendered from
// the builders, for a short and a long agent name, a one- and a three-server
// bus, and a bus migration run whose staging claim name is hashed.
func TestEveryManagedClaimIsMatched(t *testing.T) {
	// "ops-bus-stage-a" is a name whose own data claim the staging pattern
	// matches, so the agent's own claims are exempt by name, not by luck.
	for _, name := range []string{"agent", strings.Repeat("a", 50), "ops-bus-stage-a"} {
		agent := a2aTestAgent()
		agent.Name = name

		for _, own := range []string{buildPVC(agent).Name, buildSystemPVC(agent).Name} {
			if agentv1alpha1.ManagedClaimName(agent.Name, own) {
				t.Errorf("%s: the agent's own claim %q is a managed claim", name, own)
			}
		}

		var managed []string
		managed = append(managed, statefulSetClaimNames(buildShellSandboxStatefulSet(agent, "keys", credentialProxySandboxURL(agent), ""))...)
		for _, replicas := range []int{1, 3} {
			bus := agent.DeepCopy()
			bus.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{BusReplicas: ptr.To(replicas)}}
			managed = append(managed, statefulSetClaimNames(buildA2ANATSStatefulSet(bus, "h"))...)
		}
		for _, run := range []string{"1-1", strings.Repeat("r", 40)} {
			managed = append(managed, buildBusStagePVC(agent, &agentv1alpha1.BusMigrationStatus{RunID: run}).Name)
		}
		managed = append(managed, buildReportSeedClone(agent, &corev1.PersistentVolumeClaim{ObjectMeta: metav1.ObjectMeta{Name: shellSandboxDataClaimName(agent)}}, resource.MustParse("1Gi"), "n").Name)
		if len(managed) < 7 {
			t.Fatalf("%s: only %d managed claims rendered: %v", name, len(managed), managed)
		}
		for _, claim := range managed {
			if !agentv1alpha1.ManagedClaimName(agent.Name, claim) {
				t.Errorf("%s: the operator manages %q for another component, and it is not a managed claim", name, claim)
			}
		}
	}
}

func claimVolume(name, claim string) corev1.Volume {
	return corev1.Volume{Name: name, VolumeSource: corev1.VolumeSource{PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: claim}}}
}

// managedClaimTestAgent names a managed claim from each source (a volume on
// each list and a storage), each mounted by the CR, beside the agent's own
// data claim, a claim of its own, and a plain storage.
func managedClaimTestAgent() *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		ExtraVolumes: []corev1.Volume{
			claimVolume("own-data", agent.Name+"-data"),
			claimVolume("sandbox", "data-"+agent.Name+"-shell-0"),
			claimVolume("mine", "my-claim"),
		},
		SidecarVolumes: []corev1.Volume{claimVolume("bus", "data-"+agent.Name+"-a2a-nats-1")},
		Storages: []agentv1alpha1.StorageSpec{
			{Name: "cache", MountPath: "/s/cache"},
			{Name: "data-hindsight-postgresql-0", MountPath: "/s/hs"},
		},
		ExtraVolumeMounts: []corev1.VolumeMount{
			{Name: "sandbox", MountPath: "/cr/sandbox"},
			{Name: "own-data", MountPath: "/cr/own"},
			{Name: "mine", MountPath: "/cr/mine"},
		},
		InitContainers: []corev1.Container{{Name: "cr-init", Image: "busybox", VolumeMounts: []corev1.VolumeMount{{Name: "data-hindsight-postgresql-0-vol", MountPath: "/cr/hs"}}}},
		Sidecars:       []corev1.Container{{Name: "cr-side", Image: "busybox", VolumeMounts: []corev1.VolumeMount{{Name: "bus", MountPath: "/cr/bus"}, {Name: "mine", MountPath: "/cr/mine"}}}},
	}
	return agent
}

// The render leaves each managed-claim source out with every mount of its
// volume, creates no claim for such a storage, and keeps the rest whole.
func TestTheRenderDropsVolumeSourcesNamingAManagedClaim(t *testing.T) {
	agent := managedClaimTestAgent()
	pod := renderGatewayPod(agent)

	claims := map[string]bool{}
	names := map[string]bool{}
	for _, v := range pod.Volumes {
		names[v.Name] = true
		if v.PersistentVolumeClaim != nil {
			claims[v.PersistentVolumeClaim.ClaimName] = true
		}
	}
	for _, c := range []string{"data-" + agent.Name + "-shell-0", "data-" + agent.Name + "-a2a-nats-1", "data-hindsight-postgresql-0"} {
		if claims[c] {
			t.Errorf("the Pod still mounts the managed claim %q", c)
		}
	}
	for _, c := range []string{agent.Name + "-data", "my-claim", "cache"} {
		if !claims[c] {
			t.Errorf("the Pod lost the allowed claim %q", c)
		}
	}
	for _, n := range []string{"sandbox", "bus", "data-hindsight-postgresql-0-vol"} {
		if names[n] {
			t.Errorf("the Pod renders the dropped volume %q", n)
		}
	}

	agentContainer := gatewayTestContainer(pod.Containers, a2aAgentContainerName)
	if agentContainer == nil {
		t.Fatal("the platform-agent container is not in the pod")
	}
	paths := map[string]string{}
	for _, m := range agentContainer.VolumeMounts {
		paths[m.MountPath] = m.Name
	}
	if _, ok := paths["/cr/sandbox"]; ok {
		t.Error("platform-agent keeps the CR mount of the sandbox claim's volume")
	}
	if _, ok := paths["/s/hs"]; ok {
		t.Error("platform-agent keeps the dropped storage's mount")
	}
	if paths["/cr/own"] != "own-data" || paths["/cr/mine"] != "mine" || paths["/s/cache"] != "cache-vol" {
		t.Errorf("platform-agent lost an allowed mount: %v", paths)
	}
	side := gatewayTestContainer(pod.Containers, "cr-side")
	if side == nil {
		side = gatewayTestContainer(pod.InitContainers, "cr-side")
	}
	if side == nil {
		t.Fatal("the CR sidecar is not in the pod")
	}
	var sideMounts []string
	for _, m := range side.VolumeMounts {
		sideMounts = append(sideMounts, m.Name)
	}
	if slices.Contains(sideMounts, "bus") || !slices.Contains(sideMounts, "mine") {
		t.Errorf("the CR sidecar mounts %v, want mine and not bus", sideMounts)
	}
	if init := gatewayTestContainer(pod.InitContainers, "cr-init"); init == nil || len(init.VolumeMounts) != 0 {
		t.Errorf("the CR init container keeps a mount of the dropped storage's volume: %+v", init)
	}

	pvcs, err := buildCustomPVCs(agent)
	if err != nil {
		t.Fatal(err)
	}
	var created []string
	for _, p := range pvcs {
		created = append(created, p.Name)
	}
	if !slices.Equal(created, []string{"cache"}) {
		t.Errorf("claims created = %v, want [cache]", created)
	}
	// The StatefulSet path, unreachable while supportedGatewayReplicas is 1,
	// reads the same kept list.
	for i := range agent.Spec.Deployment.Storages {
		agent.Spec.Deployment.Storages[i].AccessModes = []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce}
	}
	var templates []string
	for _, c := range buildRWOVolumeClaimTemplates(agent) {
		templates = append(templates, c.Name)
	}
	if !slices.Equal(templates, []string{"cache-vol"}) {
		t.Errorf("claim templates = %v, want [cache-vol]", templates)
	}
}

// VolumesDropped names each dropped source and mount, under
// ManagedClaimEntryDropped, below the CA-bundle reason and above the
// operator-volume one.
func TestVolumesDroppedNamesTheManagedClaimEntries(t *testing.T) {
	agent := managedClaimTestAgent()
	want := []string{
		`spec.deployment.extraVolumes[1] "sandbox" (claim "data-test-agent-shell-0")`,
		`spec.deployment.sidecarVolumes[0] "bus" (claim "data-test-agent-a2a-nats-1")`,
		`spec.deployment.storages[1] "data-hindsight-postgresql-0" (claim "data-hindsight-postgresql-0")`,
		`spec.deployment.extraVolumeMounts[0] "sandbox"`,
		`spec.deployment.initContainers[0].volumeMounts[0] "data-hindsight-postgresql-0-vol"`,
		`spec.deployment.sidecars[0].volumeMounts[0] "bus"`,
	}
	if got := managedClaimDroppedEntries(agent); !slices.Equal(got, want) {
		t.Errorf("entries =\n  %s\nwant\n  %s", strings.Join(got, "\n  "), strings.Join(want, "\n  "))
	}
	if r := volumesDroppedReason(agent, noPluginVolumes); r != managedClaimDroppedReason {
		t.Errorf("reason = %q, want %q", r, managedClaimDroppedReason)
	}
	msg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, noPluginVolumes)
	for _, e := range want {
		if !strings.Contains(msg, e) {
			t.Errorf("message does not name %s: %q", e, msg)
		}
	}

	agent.Spec.Deployment.ExtraVolumes = append(agent.Spec.Deployment.ExtraVolumes, corev1.Volume{Name: tmpScratchVolumeName})
	if r := volumesDroppedReason(agent, noPluginVolumes); r != managedClaimDroppedReason {
		t.Errorf("with an operator-volume entry too, reason = %q, want %q", r, managedClaimDroppedReason)
	}
	agent.Spec.Deployment.ExtraVolumes = append(agent.Spec.Deployment.ExtraVolumes, corev1.Volume{Name: agentv1alpha1.A2ANATSCAVolumeName})
	if r := volumesDroppedReason(agent, noPluginVolumes); r != caBundleDroppedReason {
		t.Errorf("with a CA-bundle entry too, reason = %q, want %q", r, caBundleDroppedReason)
	}

	clean := a2aTestAgent()
	clean.Spec.Deployment = &agentv1alpha1.DeploymentSpec{ExtraVolumes: []corev1.Volume{claimVolume("own", clean.Name+"-data"), claimVolume("meta", "system-metadata")}}
	if msg := hostPathDroppedMessage(clean, rolloutNotKnownIncomplete, noPluginVolumes); msg != "" {
		t.Errorf("the agent's own claims give the message %q", msg)
	}
}

// managedClaimBuilders are the functions in the module that construct a
// claim, each a claim of the agent Pod's own or one TestEveryManagedClaimIsMatched
// renders. A function constructing a new one fails
// TestEveryClaimBuilderIsCoveredByTheManagedClaimTest until it is added to
// that test, and to the patterns if it belongs to another component.
var managedClaimBuilders = map[string]string{
	"buildPVC":                        "the agent's own data claim",
	"buildSystemPVC":                  "the agent's own system-metadata claim",
	"buildCustomPVCInstance":          "a storage's claim, named by the CR",
	"buildRWOVolumeClaimTemplates":    "a storage's claim template, named by the CR",
	"buildShellSandboxStatefulSetFor": "managed: rendered above",
	"buildA2ANATSStatefulSet":         "managed: rendered above",
	"buildBusStagePVC":                "managed: rendered above",
	"buildReportSeedClone":            "managed: rendered above",
	"buildStatefulSet":                "the gateway's claim templates, from buildRWOVolumeClaimTemplates",
	"cleanupBusMigration":             "names the staging claim to delete it; buildBusStagePVC creates it",
}

// Every function in the module's non-test sources that constructs a
// PersistentVolumeClaim (a composite literal with fields) or sets a
// StatefulSet's VolumeClaimTemplates is one managedClaimBuilders lists.
func TestEveryClaimBuilderIsCoveredByTheManagedClaimTest(t *testing.T) {
	root := filepath.Join("..", "..")
	found := map[string]bool{}
	err := filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			if name := d.Name(); path != root && (name == "vendor" || name == "testdata" || strings.HasPrefix(name, ".")) {
				return filepath.SkipDir
			}
			return nil
		}
		if !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
			return nil
		}
		file, err := parser.ParseFile(token.NewFileSet(), path, nil, 0)
		if err != nil {
			return err
		}
		for _, decl := range file.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if !ok || fn.Body == nil {
				continue
			}
			ast.Inspect(fn.Body, func(n ast.Node) bool {
				switch x := n.(type) {
				case *ast.CompositeLit:
					if sel, ok := x.Type.(*ast.SelectorExpr); ok && sel.Sel.Name == "PersistentVolumeClaim" && len(x.Elts) > 0 {
						found[fn.Name.Name] = true
					}
				case *ast.KeyValueExpr:
					if id, ok := x.Key.(*ast.Ident); ok && id.Name == "VolumeClaimTemplates" {
						found[fn.Name.Name] = true
					}
				}
				return true
			})
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	for name := range found {
		if _, ok := managedClaimBuilders[name]; !ok {
			t.Errorf("%s constructs a claim that TestEveryManagedClaimIsMatched does not render: add it there, and to the patterns in api/v1alpha1/managed_claims.go if it belongs to another component", name)
		}
	}
	for name := range managedClaimBuilders {
		if !found[name] {
			t.Errorf("%s is listed as a claim builder and constructs none; update managedClaimBuilders", name)
		}
	}
}

// One kept-storage list serves both drops: a storage naming a managed claim
// and one StorageDropped names are both left out of every builder, a storage
// both are reported under both, and ManagedClaimEntryDropped ranks above
// StorageEntryDropped.
func TestTheRenderedStoragesDropForEitherReason(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Storages: []agentv1alpha1.StorageSpec{
		{Name: "cache", MountPath: "/s/cache"},
		{Name: "data-other-shell-0", MountPath: "/s/managed"},
		{Name: "my.cache", MountPath: "/s/invalid"},
		{Name: "x-bus-stage-Both", MountPath: "/s/both"},
	}}
	pod := renderGatewayPod(agent)
	var vols []string
	for _, v := range pod.Volumes {
		if strings.HasSuffix(v.Name, storageVolumeNameSuffix) && v.Name != platformAgentDataVolumeName && v.PersistentVolumeClaim != nil && v.PersistentVolumeClaim.ClaimName != agent.Name+"-data" && v.PersistentVolumeClaim.ClaimName != agentv1alpha1.SystemMetadataClaimName {
			vols = append(vols, v.Name)
		}
	}
	if want := []string{"cache-vol"}; !slices.Equal(vols, want) {
		t.Errorf("storage volumes = %v, want %v", vols, want)
	}
	agentContainer := gatewayTestContainer(pod.Containers, a2aAgentContainerName)
	if agentContainer == nil {
		t.Fatal("the platform-agent container is not in the pod")
	}
	for _, m := range agentContainer.VolumeMounts {
		if strings.HasPrefix(m.MountPath, "/s/") && m.MountPath != "/s/cache" {
			t.Errorf("platform-agent still mounts a dropped storage at %s", m.MountPath)
		}
	}
	pvcs, err := buildCustomPVCs(agent)
	if err != nil {
		t.Fatal(err)
	}
	var claims []string
	for _, p := range pvcs {
		claims = append(claims, p.Name)
	}
	if want := []string{"cache"}; !slices.Equal(claims, want) {
		t.Errorf("claims = %v, want %v", claims, want)
	}

	if r := volumesDroppedReason(agent, noPluginVolumes); r != managedClaimDroppedReason {
		t.Errorf("reason = %q, want %q", r, managedClaimDroppedReason)
	}
	msg := hostPathDroppedMessage(agent, rolloutNotKnownIncomplete, noPluginVolumes)
	for _, e := range []string{
		`spec.deployment.storages[1] "data-other-shell-0" (claim "data-other-shell-0")`,
		`spec.deployment.storages[3] "x-bus-stage-Both" (claim "x-bus-stage-Both")`,
		`spec.deployment.storages[2] "my.cache" (volume "my.cache-vol" is not a valid volume name)`,
		`spec.deployment.storages[3] "x-bus-stage-Both" (volume "x-bus-stage-Both-vol" is not a valid volume name)`,
	} {
		if !strings.Contains(msg, e) {
			t.Errorf("message does not name %s: %q", e, msg)
		}
	}

	agent.Spec.Deployment.Storages = []agentv1alpha1.StorageSpec{{Name: "my.cache", MountPath: "/s/invalid"}}
	if r := volumesDroppedReason(agent, noPluginVolumes); r != storageDroppedReason {
		t.Errorf("with only a refused storage, reason = %q, want %q", r, storageDroppedReason)
	}
}
