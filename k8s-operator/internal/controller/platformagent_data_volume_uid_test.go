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
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"sort"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// #1244 and #1144: a credential-proxy sidecar under a second uid in the agent
// pod could not traverse a 0700 profile home under /opt/data/profiles that the
// agent had created, so a proxied kubectl returned "kubeconfig is unreadable".
// #913 removed both halves — the credential runtime is a pod of its own and no
// longer opens the file — and this is what stops the split coming back
// unnoticed: every container the operator itself puts on a pod mounting the
// agent's data claim runs as one uid, so the mode a home is created with never
// decides whether another process can read it.
//
// "the operator itself" is the limit, and it is a real one. A container the CR
// supplies under spec.deployment.sidecars or spec.deployment.initContainers is
// appended to the gateway pod with its securityContext untouched
// (buildPodTemplateSpec), and the data volume is pod-scoped. One that names no
// runAsUser inherits the pod default and is covered; one that sets its own
// mounts the claim under a second uid and reproduces #1244 on that install.
// Nothing in the operator refuses it, no fixture here renders it, and this file
// does not claim otherwise — refusing that field would be a behaviour change,
// and what #1244 settled on was a test rather than a change of behaviour.

const (
	// The claim buildPVC lays down and buildDefaultVolumes mounts.
	agentDataClaimSuffix = "-data"
	// The workload the walk must reach, or it proves nothing: the gateway is
	// the pod that mounts the claim today.
	gatewayWorkloadSuffix = "-gateway"
	// The walk itself, named for the source-level assertion below that every
	// pod-bearing builder in the package appears inside it.
	dataVolumeWalkFunc = "renderEveryWorkloadPod"
)

// renderedPodTemplate is one pod template with the builder and workload it came
// from, so a failure names something a reader can go and look at.
type renderedPodTemplate struct {
	builder  string
	workload string
	spec     corev1.PodSpec
}

// renderEveryWorkloadPod renders every pod-bearing workload the operator builds
// for one CR. TestTheWalkCallsEveryPodBearingBuilder is what keeps that "every"
// true as builders are added.
//
// The builders are called directly rather than through the reconciler's gates,
// so a workload an install would not create today — the shell sandbox is
// experimental — is still walked. What
// is being asserted is what the builder would render if the gate opened. Both
// gateway shapes are rendered for the same reason: useStatefulSet picks one of
// them per CR, and the one it did not pick is still a pod this operator build
// can create.
func renderEveryWorkloadPod(agent *agentv1alpha1.PlatformAgent) []renderedPodTemplate {
	opts := renderOptions{imageVolumeSupported: true}
	gatewayDeployment := buildDeployment(agent, "c", "f", "s", "p", nil, opts)
	credentialProxy := buildCredentialProxyDeployment(agent, "p")
	// The plugin-aware render the reconciler calls; the wrapper above is
	// the same Deployment with no plugins. Both are pod-bearing builders,
	// so both pods reach the assertion.
	credentialProxyWithPlugins := buildCredentialProxyDeploymentForPlugins(agent, "p", nil, allBrokerCallersOwned, credentialProxyProfileConfig{}, false)
	credentialProxyExecTier := buildCredentialProxyExecTierDeployment(agent, credentialProxy)
	kubeProxy := buildKubeProxyDeployment(agent, "", true, "t")
	// With the task credential gate an install with AgentProfiles renders,
	// through the wrapper that takes a profile configuration and the render
	// the reconciler calls with the gate's environment. All three are
	// pod-bearing builders, so all three pods reach the assertion.
	kubeProxyGated := buildKubeProxyDeploymentForProfiles(agent, "", true, "t", profileBrokerConfig())
	kubeProxyWithGateEnv := buildKubeProxyDeploymentWithGateEnv(agent, "", true, "t", kubeProxyProfileEnv(profileBrokerConfig()))
	a2aGateway := buildA2AGatewayDeployment(agent)
	a2aCallout := buildA2ACalloutDeployment(agent, "", 1)
	a2aVerifier := buildA2AVerifierDeployment(agent)
	a2aDispatcher := buildA2ADispatcherDeployment(agent)
	poolProfile := testAgentProfile(agent.Namespace, "auditor")
	profilePool := buildProfilePool(agent, &poolProfile, agentv1alpha1.AgentProfileTierRead, "agentprofile-auditor-read", false)
	a2aMCP := buildA2AMCPDeployment(agent)
	a2aCurator := buildA2ACuratorDeployment(agent)
	// The Teams inbound receiver renders only with Teams, its inbound switch
	// and a tenant on the CR; the walk hands it a copy of agent with those set.
	teamsInbound := buildA2ATeamsInboundDeployment(withTeamsInboundOn(agent))
	gatewayStatefulSet := buildStatefulSet(agent, "c", "f", "s", "p", nil, opts)
	sandbox := buildShellSandboxStatefulSet(agent, agent.Name+"-sandbox-keys", "http://credential-proxy:8080", "s")
	sandboxAutopilot := buildShellSandboxStatefulSetFor(agent, agent.Name+"-sandbox-keys", "http://credential-proxy:8080", "s", true)
	nats := buildA2ANATSStatefulSet(agent, "c")
	provision := buildA2AProvisionJob(agent)
	provisionThird := a2aProvisionJobForm(agent, true, a2aCapBucketMinAge)
	kvCompact := buildA2ASessionStateCompactJob(agent, time.Time{})
	capRaise := buildCapRaiseJob(agent, capRaiseAttempt{RunID: "20261210-120000", TargetSeconds: 604800})
	// The bus migration's pin and unpin Jobs share one builder, its
	// snapshot, restore and rollback pods another, and its hashing pod a
	// third; none mounts the agent's claim.
	busRun := &agentv1alpha1.BusMigrationStatus{RunID: "1-1", Deadline: metav1.NewTime(time.Now().Add(time.Hour))}
	busPin := buildBusMigrationJob(agent, busRun, "pin", time.Now())
	busRestore := buildBusStreamPod(agent, busRun, "restore", time.Now())
	busHash := buildBusHashPod(agent, busRun)
	scopePublisher := buildScopePublisherJob(agent, time.Time{}, scopeMemberHash(agent))
	// The report seed hash pod mounts the shell sandbox's claim, not the
	// agent's.
	sandboxPod := &corev1.Pod{Spec: corev1.PodSpec{NodeName: "n"}}
	reportSeedHash := buildReportSeedHashPod(agent, sandboxPod, "img@sha256:"+strings.Repeat("0", 64), shellSandboxDataClaimName(agent), "abcdefgh")

	pods := []renderedPodTemplate{
		{"buildDeployment", gatewayDeployment.Name, gatewayDeployment.Spec.Template.Spec},
		{"buildCredentialProxyDeployment", credentialProxy.Name, credentialProxy.Spec.Template.Spec},
		{"buildCredentialProxyDeploymentForPlugins", credentialProxyWithPlugins.Name, credentialProxyWithPlugins.Spec.Template.Spec},
		{"buildCredentialProxyExecTierDeployment", credentialProxyExecTier.Name, credentialProxyExecTier.Spec.Template.Spec},
		{"buildKubeProxyDeployment", kubeProxy.Name, kubeProxy.Spec.Template.Spec},
		{"buildKubeProxyDeploymentForProfiles", kubeProxyGated.Name, kubeProxyGated.Spec.Template.Spec},
		{"buildKubeProxyDeploymentWithGateEnv", kubeProxyWithGateEnv.Name, kubeProxyWithGateEnv.Spec.Template.Spec},
		{"buildA2AGatewayDeployment", a2aGateway.Name, a2aGateway.Spec.Template.Spec},
		{"buildA2ACalloutDeployment", a2aCallout.Name, a2aCallout.Spec.Template.Spec},
		{"buildA2AVerifierDeployment", a2aVerifier.Name, a2aVerifier.Spec.Template.Spec},
		{"buildA2ADispatcherDeployment", a2aDispatcher.Name, a2aDispatcher.Spec.Template.Spec},
		{"buildProfilePool", profilePool.Name, profilePool.Spec.Template.Spec},
		{"buildA2AMCPDeployment", a2aMCP.Name, a2aMCP.Spec.Template.Spec},
		{"buildA2ACuratorDeployment", a2aCurator.Name, a2aCurator.Spec.Template.Spec},
		{"buildA2ATeamsInboundDeployment", teamsInbound.Name, teamsInbound.Spec.Template.Spec},
		{"buildA2AProvisionJob", provision.Name, provision.Spec.Template.Spec},
		{"a2aProvisionJobForm", provisionThird.Name, provisionThird.Spec.Template.Spec},
		{"buildA2ASessionStateCompactJob", kvCompact.Name, kvCompact.Spec.Template.Spec},
		{"buildCapRaiseJob", capRaise.Name, capRaise.Spec.Template.Spec},
		{"buildBusMigrationJob", busPin.Name, busPin.Spec.Template.Spec},
		{"buildBusStreamPod", busRestore.Name, busRestore.Spec},
		{"buildBusHashPod", busHash.Name, busHash.Spec},
		{"buildScopePublisherJob", scopePublisher.Name, scopePublisher.Spec.Template.Spec},
		{"buildReportSeedHashPod", reportSeedHash.Name, reportSeedHash.Spec},
	}
	for builder, statefulSet := range map[string]*appsv1.StatefulSet{
		"buildStatefulSet":                gatewayStatefulSet,
		"buildShellSandboxStatefulSet":    sandbox,
		"buildShellSandboxStatefulSetFor": sandboxAutopilot,
		"buildA2ANATSStatefulSet":         nats,
	} {
		pods = append(pods, renderedPodTemplate{builder, statefulSet.Name, statefulSet.Spec.Template.Spec})
	}
	sort.Slice(pods, func(i, j int) bool { return pods[i].builder < pods[j].builder })
	return pods
}

// volumesBackedByClaim names the pod's volumes that resolve to claimName.
//
// A claim reference is the only volume source looked at, because it is the only
// one the agent's data volume uses: buildDefaultVolumes names the claim buildPVC
// created. The sandbox and NATS StatefulSets reach their own storage the other
// way, through a volumeClaimTemplate, and the claim the StatefulSet controller
// derives from one is `<template>-<statefulset>-<ordinal>` — never a claim the
// operator named itself.
func volumesBackedByClaim(spec corev1.PodSpec, claimName string) map[string]bool {
	names := map[string]bool{}
	for _, volume := range spec.Volumes {
		if volume.PersistentVolumeClaim != nil && volume.PersistentVolumeClaim.ClaimName == claimName {
			names[volume.Name] = true
		}
	}
	return names
}

// effectiveRunAsUser is the uid the kubelet gives a container: its own override
// where it has one, the pod default otherwise. nil means neither says, which
// leaves the image to decide and is a failure wherever this is asserted on.
func effectiveRunAsUser(spec corev1.PodSpec, container corev1.Container) *int64 {
	if container.SecurityContext != nil && container.SecurityContext.RunAsUser != nil {
		return container.SecurityContext.RunAsUser
	}
	if spec.SecurityContext != nil {
		return spec.SecurityContext.RunAsUser
	}
	return nil
}

func dataVolumeTestAgent() *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}
}

// dataVolumeEveryComponentAgent turns on what the default CR leaves off: mode
// next for the A2A pods, the shell sandbox, and a third claim on the gateway
// pod for the walk to tell apart from the agent's own.
//
// Two storages, because only one of them reaches the pod. Replicas above 1
// beside RWO storage is what makes useStatefulSet true, and
// buildCustomStorageVolumes then skips every RWO storage: the StatefulSet
// reaches it through a volumeClaimTemplate, which is not a claim volume source
// and so is invisible to volumesBackedByClaim. That skip is keyed on the CR
// rather than on the calling builder, so it applies to the one pod template
// both gateway builders share. `shared` is ReadWriteMany, is not skipped, and
// is what actually puts a second claim name in front of the filter.
func dataVolumeEveryComponentAgent() *agentv1alpha1.PlatformAgent {
	agent := dataVolumeTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		Experimental: &agentv1alpha1.ExperimentalSpec{
			ShellSandbox: &agentv1alpha1.ShellSandboxSpec{Enabled: ptr.To(true)},
		},
	}
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Availability: &agentv1alpha1.AvailabilitySpec{Replicas: ptr.To(int32(2))},
		Storages: []agentv1alpha1.StorageSpec{
			{
				Name:        "scratch",
				AccessModes: []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
				StorageSize: "5Gi",
				MountPath:   "/scratch",
			},
			{
				Name:        "shared",
				AccessModes: []corev1.PersistentVolumeAccessMode{corev1.ReadWriteMany},
				StorageSize: "5Gi",
				MountPath:   "/shared",
			},
		},
	}
	return agent
}

// TestEveryPodMountingTheAgentDataClaimRunsAsOneUID walks the rendered
// workloads and holds the agent's data volume to a single uid.
//
// Driven by the volume rather than by one pod template, which is what reaches
// the pods that must *not* mount it: the A2A pods at uid 1000, the credential
// runtime in its own pod, and the shell sandbox, which sets no uid at all
// because sshd forks as root and drops to its own unprivileged user in-process.
// Any of them acquiring the claim fails here — the sandbox through the
// no-runAsUser branch below, the others on the uid.
func TestEveryPodMountingTheAgentDataClaimRunsAsOneUID(t *testing.T) {
	shapes := []struct {
		name  string
		agent *agentv1alpha1.PlatformAgent
		// The claims other than the agent's own that the gateway pod must
		// carry, asserted rather than assumed. What this walk does beyond
		// reading a pod's security context is discriminate — reject a volume
		// backed by some other claim, and every container that mounts only
		// such a volume — and a fixture that quietly stops rendering a second
		// claim leaves that discrimination unexercised with nothing saying so.
		otherClaims []string
	}{
		{"default", dataVolumeTestAgent(), []string{"system-metadata"}},
		{"every component", dataVolumeEveryComponentAgent(), []string{"system-metadata", "shared"}},
	}

	for _, shape := range shapes {
		t.Run(shape.name, func(t *testing.T) {
			claim := shape.agent.Name + agentDataClaimSuffix
			gatewayReached := false
			mountingContainers := 0
			gatewayOtherClaims := map[string]bool{}
			rejectedMounts := 0

			for _, pod := range renderEveryWorkloadPod(shape.agent) {
				volumes := volumesBackedByClaim(pod.spec, claim)
				if len(volumes) == 0 {
					continue
				}
				isGateway := pod.workload == shape.agent.Name+gatewayWorkloadSuffix
				if isGateway {
					gatewayReached = true
				}

				otherVolumes := map[string]bool{}
				for _, volume := range pod.spec.Volumes {
					pvc := volume.PersistentVolumeClaim
					if pvc == nil || pvc.ClaimName == claim {
						continue
					}
					otherVolumes[volume.Name] = true
					if isGateway {
						gatewayOtherClaims[pvc.ClaimName] = true
					}
				}

				// The fsGroup is what makes the claim's contents reachable to
				// the group at all; without it the volume arrives owned by
				// whichever uid wrote it and root's group.
				podSC := pod.spec.SecurityContext
				if podSC == nil || podSC.FSGroup == nil || *podSC.FSGroup != agentFSGroup {
					t.Errorf("%s (%s) mounts %s but does not carry fsGroup %d: %#v", pod.workload, pod.builder, claim, agentFSGroup, podSC)
				}

				// Init containers included: a native sidecar lives in
				// InitContainers, so a walk of Containers alone never sees one.
				all := append(append([]corev1.Container{}, pod.spec.InitContainers...), pod.spec.Containers...)
				for _, container := range all {
					mountsClaim := false
					for _, mount := range container.VolumeMounts {
						if volumes[mount.Name] {
							mountsClaim = true
							break
						}
					}
					for _, mount := range container.VolumeMounts {
						if otherVolumes[mount.Name] {
							rejectedMounts++
							break
						}
					}
					if !mountsClaim {
						continue
					}
					mountingContainers++

					user := effectiveRunAsUser(pod.spec, container)
					if user == nil {
						t.Errorf("container %s in %s (%s) mounts %s with no runAsUser at either level, so the image picks the uid",
							container.Name, pod.workload, pod.builder, claim)
						continue
					}
					if *user != sandboxUID {
						t.Errorf("container %s in %s (%s) mounts %s as uid %d; a second uid on this claim is #1244, which needs %d",
							container.Name, pod.workload, pod.builder, claim, *user, sandboxUID)
					}
				}
			}

			if !gatewayReached {
				t.Errorf("the walk never found the gateway pod mounting %s; either the claim was renamed or this assertion no longer reaches the pod it is about", claim)
			}
			if mountingContainers == 0 {
				t.Errorf("no container mounted %s, so this walk asserted nothing", claim)
			}
			for _, other := range shape.otherClaims {
				if !gatewayOtherClaims[other] {
					t.Errorf("the gateway pod carries no volume backed by the %s claim, so the walk was never handed a second claim to reject; it saw %v", other, gatewayOtherClaims)
				}
			}
			if rejectedMounts == 0 {
				t.Errorf("no container mounted a claim other than %s, so nothing here told the agent's claim apart from another one", claim)
			}
		})
	}
}

// podBearingKinds are the workload kinds whose spec carries a pod template. A
// builder returning one of these renders containers, and containers are what
// the walk above is about.
var podBearingKinds = map[string]bool{
	"Pod":         true,
	"Deployment":  true,
	"StatefulSet": true,
	"DaemonSet":   true,
	"ReplicaSet":  true,
	"Job":         true,
	"CronJob":     true,
}

// TestTheWalkCallsEveryPodBearingBuilder ties renderEveryWorkloadPod's list to
// the package, so the walk cannot narrow silently.
//
// Without it the list is seven names somebody typed: a builder added later
// renders a pod nothing here reaches, and a new workload mounting the agent's
// claim under its image's own uid ships green. This reads the package source
// instead and requires every function returning a pod-bearing kind to be called
// inside the walk. It sees this directory only — no pod template is built
// anywhere else in k8s-operator/ today, and one built outside it would need
// this assertion widened along with the walk.
func TestTheWalkCallsEveryPodBearingBuilder(t *testing.T) {
	builders := buildersReturning(t, podBearingKinds)
	if len(builders) == 0 {
		t.Fatal("no pod-bearing builder found in this package, so this assertion passed vacuously")
	}
	called := identifiersMentionedIn(t, dataVolumeWalkFunc)

	names := make([]string, 0, len(builders))
	for builder := range builders {
		names = append(names, builder)
	}
	sort.Strings(names)
	for _, builder := range names {
		if !called[builder] {
			t.Errorf("%s renders a %s, and %s does not call it — its pod never reaches the uid assertion",
				builder, builders[builder], dataVolumeWalkFunc)
		}
	}
}

// builderResultKind names which of kinds a function returns a pointer to, or ""
// for a function that returns none. Every result is considered, so a builder
// that returns an error alongside its object still counts.
func builderResultKind(fn *ast.FuncDecl, kinds map[string]bool) string {
	if fn.Type.Results == nil {
		return ""
	}
	for _, result := range fn.Type.Results.List {
		star, ok := result.Type.(*ast.StarExpr)
		if !ok {
			continue
		}
		selector, ok := star.X.(*ast.SelectorExpr)
		if !ok {
			continue
		}
		if kinds[selector.Sel.Name] {
			return selector.Sel.Name
		}
	}
	return ""
}

// buildersReturning reads this package's non-test source and maps every
// top-level function returning a pointer to one of kinds to the kind it
// returns. It is how a test asserts over the builders that exist rather than
// over the builders somebody remembered to list: a builder added later shows up
// here without anyone editing the test.
//
// This directory only. A builder outside it would need the caller widened.
func buildersReturning(t *testing.T, kinds map[string]bool) map[string]string {
	t.Helper()

	entries, err := os.ReadDir(".")
	if err != nil {
		t.Fatalf("reading the package directory: %v", err)
	}

	fset := token.NewFileSet()
	builders := map[string]string{}
	for _, entry := range entries {
		name := entry.Name()
		if entry.IsDir() || !strings.HasSuffix(name, ".go") || strings.HasSuffix(name, "_test.go") {
			continue
		}
		file, err := parser.ParseFile(fset, name, nil, 0)
		if err != nil {
			t.Fatalf("parsing %s: %v", name, err)
		}
		for _, decl := range file.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if !ok || fn.Recv != nil {
				continue
			}
			if kind := builderResultKind(fn, kinds); kind != "" {
				builders[fn.Name.Name] = kind
			}
		}
	}
	return builders
}

// identifiersMentionedIn returns every bare identifier appearing in a call
// position inside the named test-file function. Paired with buildersReturning
// it answers "does this test reach that builder?" without the test having to
// name the builders it reaches twice.
func identifiersMentionedIn(t *testing.T, funcName string) map[string]bool {
	t.Helper()

	entries, err := os.ReadDir(".")
	if err != nil {
		t.Fatalf("reading the package directory: %v", err)
	}

	fset := token.NewFileSet()
	var target *ast.FuncDecl
	for _, entry := range entries {
		name := entry.Name()
		if entry.IsDir() || !strings.HasSuffix(name, "_test.go") {
			continue
		}
		file, err := parser.ParseFile(fset, name, nil, 0)
		if err != nil {
			t.Fatalf("parsing %s: %v", name, err)
		}
		for _, decl := range file.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if ok && fn.Recv == nil && fn.Name.Name == funcName {
				target = fn
			}
		}
	}
	if target == nil {
		t.Fatalf("%s not found in this package's tests; the assertion has nothing to check", funcName)
	}

	called := map[string]bool{}
	ast.Inspect(target, func(node ast.Node) bool {
		if call, ok := node.(*ast.CallExpr); ok {
			if ident, ok := call.Fun.(*ast.Ident); ok {
				called[ident.Name] = true
			}
		}
		return true
	})
	return called
}
