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
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"
	utilyaml "k8s.io/apimachinery/pkg/util/yaml"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The chart's helpers profile admission policy, rendered under three sets of
// values. tests/test_chart_helpers_script_paths_policy.py holds each file equal
// to `helm template` of charts/kube-agents/templates/helpers-script-paths-admission-policy.yaml
// and rewrites them when asked; the chart template is the source.
var helpersScriptPathsPolicyFiles = []string{
	filepath.Join("testdata", "helpers-script-paths-policy-default.yaml"),
	filepath.Join("testdata", "helpers-script-paths-policy-registry.yaml"),
	filepath.Join("testdata", "helpers-script-paths-policy-custom.yaml"),
}

// The chart's own rendered helpers profile, which the default policy must admit, and the
// "bus" case: the policy and the profile rendered from a chart copy that allows
// feedback-prompt and memory-dream on the bus (kube-agents.helpersScriptBusAllowed) and
// requires memory-dream (kube-agents.helpersScriptBus), since the chart's own lists start
// empty. tests/test_chart_helpers_script_paths_policy.py writes both.
var (
	helpersChartProfileFile = filepath.Join("testdata", "helpers-profile-default.yaml")
	helpersBusPolicyFile    = filepath.Join("testdata", "helpers-script-paths-policy-bus.yaml")
	helpersBusProfileFile   = filepath.Join("testdata", "helpers-profile-bus.yaml")
)

const (
	helpersScriptPathsNamespace = "kubeagents-system"
	// Parts of the policy's messages that no other refusal of the API server has.
	helpersScriptPathRefusal     = "must have its reserved path in the worker image"
	helpersScriptsOnlyRefusal    = "must keep spec.scriptsOnly true"
	helpersToolsRefusal          = "must have no spec.tools"
	helpersHarnessImageRefusal   = "harness image must be in the worker image repository"
	helpersPersonaImageRefusal   = "persona image must be in the persona image repository"
	helpersSaRoleWatchPath       = testSARoleWatchPath // the operator's own pin: the policy must admit it
	helpersUpgradeReadinessPath  = "/opt/kube-agents/scripts/helpers/upgrade_readiness_watch.py"
	helpersEodReportPath         = "/opt/kube-agents/scripts/helpers/eod_report_generator.py"
	helpersListingNonePath       = "/opt/kube-agents/scripts/helpers/listing_none_watch.py"
	helpersScriptPathsActivation = 30 * time.Second
	helpersScriptPathsPoll       = 250 * time.Millisecond
	helpersTestDigest            = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
)

// The bus pin's refusal, and the "bus" case's names.
const (
	// helpersBusRefusal is the part of the bus refusal no other refusal has.
	helpersBusRefusal = "may set bus true only on the scripts the chart allows it on"
	// The "bus" case's chart copy: helpersBusRequired is required (and allowed),
	// helpersBusAllowedOnly allowed alone, and helpersBusUnlisted, an entry of the chart's
	// profile, neither.
	helpersBusRequired    = "memory-dream"
	helpersBusAllowedOnly = "feedback-prompt"
	helpersBusUnlisted    = "sa-role-watch"
)

// helpersPolicyRepositories reads the two repositories a rendered policy pins.
func helpersPolicyRepositories(t *testing.T, path string) (harness, persona string) {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	decoder := utilyaml.NewYAMLOrJSONDecoder(bytes.NewReader(raw), len(raw))
	for {
		u := &unstructured.Unstructured{}
		if err := decoder.Decode(&u.Object); err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			t.Fatal(err)
		}
		if u.GetKind() != "ValidatingAdmissionPolicy" {
			continue
		}
		vars, _, _ := unstructured.NestedSlice(u.Object, "spec", "variables")
		for _, v := range vars {
			m, _ := v.(map[string]any)
			expr, _ := m["expression"].(string)
			var literal string
			switch m["name"] {
			case "harnessRepository":
				if err := json.Unmarshal([]byte(expr), &literal); err != nil {
					t.Fatalf("harnessRepository %q: %v", expr, err)
				}
				harness = literal
			case "personaRepository":
				if err := json.Unmarshal([]byte(expr), &literal); err != nil {
					t.Fatalf("personaRepository %q: %v", expr, err)
				}
				persona = literal
			}
		}
	}
	if harness == "" || persona == "" {
		t.Fatalf("%s pins no repositories", path)
	}
	return harness, persona
}

// chartHelpersProfile reads a rendered helpers AgentProfile, as the chart writes it.
func chartHelpersProfile(t *testing.T, path string) *agentv1alpha1.AgentProfile {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var p agentv1alpha1.AgentProfile
	if err := yaml.UnmarshalStrict(raw, &p); err != nil {
		t.Fatalf("%s: %v", path, err)
	}
	if p.Name != "helpers" || p.Namespace != helpersScriptPathsNamespace {
		t.Fatalf("%s is %s/%s, want %s/helpers", path, p.Namespace, p.Name, helpersScriptPathsNamespace)
	}
	return &p
}

// busRefusal is the bus refusal naming the entry, as the policy's messageExpression writes it.
func busRefusal(name string) string {
	return "scripts." + name + ".bus: the helpers AgentProfile " + helpersBusRefusal
}

func pinnedHelpersProfile(name, harness, persona string, scripts ...agentv1alpha1.AgentProfileScript) *agentv1alpha1.AgentProfile {
	p := testAgentProfile(helpersScriptPathsNamespace, name, func(p *agentv1alpha1.AgentProfile) {
		p.UID, p.Generation = "", 0
		p.Spec.Harness.Image = harness
		p.Spec.Persona.Image = persona
		p.Spec.ScriptsOnly = true
		p.Spec.Scripts = scripts
	})
	return &p
}

func saRoleWatchAt(path string) agentv1alpha1.AgentProfileScript {
	return agentv1alpha1.AgentProfileScript{Name: "sa-role-watch", Path: path, TimeoutSeconds: 600}
}

// upgradeReadinessWatchAt is the upgrade-readiness watch's entry (#5622),
// whose broker routes the same policy pins.
func upgradeReadinessWatchAt(path string) agentv1alpha1.AgentProfileScript {
	return agentv1alpha1.AgentProfileScript{Name: "upgrade-readiness-watch", Path: path, TimeoutSeconds: 600}
}

// listingNoneWatchAt is the listing-none watch's entry (#5622, I-1030),
// whose broker route the same policy pins.
func listingNoneWatchAt(path string) agentv1alpha1.AgentProfileScript {
	return agentv1alpha1.AgentProfileScript{Name: "listing-none-watch", Path: path, TimeoutSeconds: 600}
}

// eodReportAt is the weekday recap's entry (#10605), whose broker read the
// same policy pins.
func eodReportAt(path string) agentv1alpha1.AgentProfileScript {
	return agentv1alpha1.AgentProfileScript{Name: "eod-event-watcher-daily-report", Path: path, TimeoutSeconds: 300}
}

// TestTheHelpersProfileKeepsItsPinnedScriptPathsModeAndImages runs the chart's
// rendered policy in a real API server (#5622), once per set of values. An
// AgentProfile named helpers keeps its sa-role-watch entry at the image's
// path, spec.scriptsOnly true, no spec.tools, and its harness and persona images in the
// repositories the chart renders, followed by a tag, a digest or both, on
// create or on update, for anyone: it pins content, not a writer. A change
// of the tag or the digest alone passes either way, and another profile passes.
func TestTheHelpersProfileKeepsItsPinnedScriptPathsModeAndImages(t *testing.T) {
	for _, file := range helpersScriptPathsPolicyFiles {
		t.Run(filepath.Base(file), func(t *testing.T) {
			helpersPolicyCases(t, file)
		})
	}
}

func helpersPolicyCases(t *testing.T, file string) {
	harnessRepo, personaRepo := helpersPolicyRepositories(t, file)
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: helpersScriptPathsNamespace}})
	applyAdmissionPolicyFile(ctx, t, admin, file)

	worker, persona := harnessRepo+":1.2.3", personaRepo+":1.2.3"
	pinned := saRoleWatchAt(helpersSaRoleWatchPath)
	repointed := "/opt/kube-agents/scripts/fleet-audit/collect.py"
	deadline := time.Now().Add(helpersScriptPathsActivation)
	for {
		err := admin.Create(ctx, pinnedHelpersProfile("helpers", worker, persona, saRoleWatchAt(repointed)))
		if err != nil && strings.Contains(err.Error(), helpersScriptPathRefusal) {
			break
		}
		if err == nil {
			_ = admin.Delete(ctx, pinnedHelpersProfile("helpers", worker, persona))
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last create: %v)", helpersScriptPathsActivation, err)
		}
		time.Sleep(helpersScriptPathsPoll)
	}

	refused := func(err error, want, what string) {
		t.Helper()
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: %v, want the refusal %q", what, err, want)
		}
	}
	// A create the policy should refuse but that went through is removed, so
	// one hole doesn't turn the cases after it into "already exists".
	refusedCreate := func(p *agentv1alpha1.AgentProfile, want, what string) {
		t.Helper()
		err := admin.Create(ctx, p)
		if err == nil {
			_ = admin.Delete(ctx, p)
		}
		refused(err, want, what)
	}
	allowed := func(err error, what string) {
		t.Helper()
		if err != nil {
			t.Errorf("%s: %v", what, err)
		}
	}
	// Images in another repository, or with nothing or something else after it.
	badImages := func(repo string) []string {
		return []string{
			repo,
			repo + "-evil:1.2.3",
			repo + "/sub:1.2.3",
			repo + "evil:1.2.3",
			repo + ":1.2.3/x",
			repo + "@sha256:short",
			"registry.example/elsewhere:1.2.3",
			"x" + repo + ":1.2.3",
		}
	}

	// Create.
	for _, path := range []string{
		repointed,
		"/opt/kube-agents/scripts/sa_role_watch.py",
		helpersSaRoleWatchPath + ".bak",
		"/opt/kube-agents/scripts/helpers/sa_role_watch",
	} {
		refusedCreate(pinnedHelpersProfile("helpers", worker, persona, saRoleWatchAt(path)), helpersScriptPathRefusal, "sa-role-watch at "+path)
	}
	for _, path := range []string{
		helpersSaRoleWatchPath,
		"/opt/kube-agents/scripts/upgrade_readiness_watch.py",
		helpersUpgradeReadinessPath + ".bak",
	} {
		refusedCreate(pinnedHelpersProfile("helpers", worker, persona, pinned, upgradeReadinessWatchAt(path)), helpersScriptPathRefusal, "upgrade-readiness-watch at "+path)
	}
	for _, path := range []string{
		helpersUpgradeReadinessPath,
		"/opt/kube-agents/scripts/listing_none_watch.py",
		helpersListingNonePath + ".bak",
	} {
		refusedCreate(pinnedHelpersProfile("helpers", worker, persona, pinned, listingNoneWatchAt(path)), helpersScriptPathRefusal, "listing-none-watch at "+path)
	}
	eodPinned := eodReportAt(helpersEodReportPath)
	for _, path := range []string{
		repointed,
		helpersSaRoleWatchPath,
		"/opt/kube-agents/scripts/eod_report_generator.py",
		helpersEodReportPath + ".bak",
	} {
		refusedCreate(pinnedHelpersProfile("helpers", worker, persona, pinned, eodReportAt(path)), helpersScriptPathRefusal, "eod-event-watcher-daily-report at "+path)
	}
	notScriptsOnly := pinnedHelpersProfile("helpers", worker, persona, pinned)
	notScriptsOnly.Spec.ScriptsOnly = false
	refusedCreate(notScriptsOnly, helpersScriptsOnlyRefusal, "a helpers profile without scriptsOnly")
	withTool := pinnedHelpersProfile("helpers", worker, persona, pinned)
	withTool.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "py", Image: "registry.example/tools:1"}}
	refusedCreate(withTool, helpersToolsRefusal, "a helpers profile with a tools image")
	for _, image := range badImages(harnessRepo) {
		refusedCreate(pinnedHelpersProfile("helpers", image, persona, pinned), helpersHarnessImageRefusal, "harness image "+image)
	}
	for _, image := range badImages(personaRepo) {
		refusedCreate(pinnedHelpersProfile("helpers", worker, image, pinned), helpersPersonaImageRefusal, "persona image "+image)
	}
	// The policy's bus list is empty: bus true on any entry, the pinned ones included, is
	// refused, the refusal naming it.
	onBus := agentv1alpha1.AgentProfileScript{Name: "stall-watch", Path: repointed, TimeoutSeconds: 60, Bus: true}
	refusedCreate(pinnedHelpersProfile("helpers", worker, persona, onBus, pinned), busRefusal("stall-watch"), "bus on an unlisted script")
	pinnedOnBus := pinned
	pinnedOnBus.Bus = true
	refusedCreate(pinnedHelpersProfile("helpers", worker, persona, pinnedOnBus), busRefusal("sa-role-watch"), "bus on a pinned, unlisted script")
	if file == helpersScriptPathsPolicyFiles[0] {
		chart := chartHelpersProfile(t, helpersChartProfileFile)
		allowed(admin.Create(ctx, chart), "the chart's own helpers profile")
		allowed(admin.Delete(ctx, chart), "deleting the chart's own helpers profile")
	}
	allowed(admin.Create(ctx, pinnedHelpersProfile("other", "registry.example/elsewhere:1", "registry.example/elsewhere:1", saRoleWatchAt(repointed))),
		"another profile at any path and image")
	allowed(admin.Create(ctx, pinnedHelpersProfile("helpers", worker, persona,
		agentv1alpha1.AgentProfileScript{Name: "stall-watch", Path: repointed, TimeoutSeconds: 60}, pinned,
		upgradeReadinessWatchAt(helpersUpgradeReadinessPath), listingNoneWatchAt(helpersListingNonePath), eodPinned)),
		"the chart's shape, the upgrade-readiness and listing-none watches and the weekday recap at their paths, beside another entry name at any path")

	// Update.
	key := client.ObjectKey{Namespace: helpersScriptPathsNamespace, Name: "helpers"}
	update := func(mutate func(*agentv1alpha1.AgentProfile)) error {
		var stored agentv1alpha1.AgentProfile
		if err := admin.Get(ctx, key, &stored); err != nil {
			t.Fatal(err)
		}
		changed := stored.DeepCopy()
		mutate(changed)
		return admin.Update(ctx, changed)
	}
	patch := func(body string) error {
		var stored agentv1alpha1.AgentProfile
		if err := admin.Get(ctx, key, &stored); err != nil {
			t.Fatal(err)
		}
		return admin.Patch(ctx, &stored, client.RawPatch(types.MergePatchType, []byte(body)))
	}
	refused(update(func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Scripts = []agentv1alpha1.AgentProfileScript{
			{Name: "stall-watch", Path: repointed, TimeoutSeconds: 60}, saRoleWatchAt(repointed)}
	}), helpersScriptPathRefusal, "repointing sa-role-watch")
	refused(update(func(p *agentv1alpha1.AgentProfile) {
		for i := range p.Spec.Scripts {
			if p.Spec.Scripts[i].Name == eodPinned.Name {
				p.Spec.Scripts[i].Path = repointed
			}
		}
	}), helpersScriptPathRefusal, "repointing eod-event-watcher-daily-report")
	if err := patch(`{"spec":{"scriptsOnly":false}}`); err == nil {
		_ = patch(`{"spec":{"scriptsOnly":true}}`)
		refused(err, helpersScriptsOnlyRefusal, "scriptsOnly set false")
	} else {
		refused(err, helpersScriptsOnlyRefusal, "scriptsOnly set false")
	}
	if err := patch(`{"spec":{"scriptsOnly":null}}`); err == nil {
		_ = patch(`{"spec":{"scriptsOnly":true}}`)
		refused(err, helpersScriptsOnlyRefusal, "scriptsOnly removed")
	} else {
		refused(err, helpersScriptsOnlyRefusal, "scriptsOnly removed")
	}
	refused(update(func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "py", Image: "registry.example/tools:1"}}
	}), helpersToolsRefusal, "adding a tools image")
	refused(update(func(p *agentv1alpha1.AgentProfile) { p.Spec.Scripts[0].Bus = true }), busRefusal("stall-watch"), "setting bus on an unlisted script")
	for _, image := range badImages(harnessRepo) {
		refused(update(func(p *agentv1alpha1.AgentProfile) { p.Spec.Harness.Image = image }), helpersHarnessImageRefusal, "harness image to "+image)
	}
	for _, image := range badImages(personaRepo) {
		refused(update(func(p *agentv1alpha1.AgentProfile) { p.Spec.Persona.Image = image }), helpersPersonaImageRefusal, "persona image to "+image)
	}
	// A release moves the tag, the digest or both, forward or back (N to N+1
	// and N+1 to N): each passes.
	for _, step := range []struct{ harness, persona string }{
		{harnessRepo + ":1.2.4", personaRepo + ":1.2.4"},
		{harnessRepo + ":1.2.4@" + helpersTestDigest, personaRepo + ":1.2.4@" + helpersTestDigest},
		{harnessRepo + "@" + helpersTestDigest, personaRepo + "@" + helpersTestDigest},
		{harnessRepo + ":1.2.3", personaRepo + ":1.2.3"},
	} {
		allowed(update(func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Harness.Image, p.Spec.Persona.Image = step.harness, step.persona
		}), "the images to "+step.harness+" and "+step.persona)
	}
	allowed(update(func(p *agentv1alpha1.AgentProfile) { p.Spec.Scripts = []agentv1alpha1.AgentProfileScript{pinned} }), "dropping the other entry")
	allowed(update(func(p *agentv1alpha1.AgentProfile) { p.Spec.Scripts = nil }), "clearing the scripts")
	refused(update(func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Scripts = []agentv1alpha1.AgentProfileScript{saRoleWatchAt(repointed)}
	}),
		helpersScriptPathRefusal, "adding sa-role-watch at another path")
	var other agentv1alpha1.AgentProfile
	if err := admin.Get(ctx, client.ObjectKey{Namespace: helpersScriptPathsNamespace, Name: "other"}, &other); err != nil {
		t.Fatal(err)
	}
	other.Spec.Scripts[0].Path = "/opt/kube-agents/scripts/helpers/elsewhere.py"
	other.Spec.ScriptsOnly = false
	other.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "py", Image: "registry.example/tools:1"}}
	allowed(admin.Update(ctx, &other), "another profile's update")
}

// TestTheHelpersPolicyHoldsOnlyThisReleasesLiveProfile runs the default
// rendered policy against a helpers profile that was there before it and does
// not match its pins, as one edited outside helm, or left behind when an
// upgrade turned the profile off and moved the images in the same step. While
// the profile lives, any change to it is refused, its metadata included. Once
// it is being deleted, removing the operator's finalizer with spec unchanged
// passes, so the delete completes, and a spec change is still refused. A
// helpers profile in another namespace is another release's and passes.
func TestTheHelpersPolicyHoldsOnlyThisReleasesLiveProfile(t *testing.T) {
	file := helpersScriptPathsPolicyFiles[0]
	_, personaRepo := helpersPolicyRepositories(t, file)
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: helpersScriptPathsNamespace}})
	const elsewhere = "registry.example/elsewhere:1"
	const finalizer = "kubeagents.x-k8s.io/agentprofile-finalizer"
	stale := pinnedHelpersProfile("helpers", elsewhere, elsewhere, saRoleWatchAt(helpersSaRoleWatchPath))
	stale.Finalizers = []string{finalizer}
	mustCreate(ctx, t, admin, stale)
	applyAdmissionPolicyFile(ctx, t, admin, file)

	key := client.ObjectKey{Namespace: helpersScriptPathsNamespace, Name: "helpers"}
	patch := func(body string) error {
		var stored agentv1alpha1.AgentProfile
		if err := admin.Get(ctx, key, &stored); err != nil {
			t.Fatal(err)
		}
		return admin.Patch(ctx, &stored, client.RawPatch(types.MergePatchType, []byte(body)))
	}
	// Enforced once a label on the stale, live profile is refused.
	deadline := time.Now().Add(helpersScriptPathsActivation)
	for {
		err := patch(`{"metadata":{"labels":{"touched":"yes"}}}`)
		if err != nil && strings.Contains(err.Error(), helpersHarnessImageRefusal) {
			break
		}
		if err == nil {
			_ = patch(`{"metadata":{"labels":{"touched":null}}}`)
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last patch: %v)", helpersScriptPathsActivation, err)
		}
		time.Sleep(helpersScriptPathsPoll)
	}

	if err := admin.Delete(ctx, stale); err != nil {
		t.Fatal(err)
	}
	if err := patch(`{"spec":{"tools":[{"name":"py","image":"registry.example/tools:1"}]}}`); err == nil || !strings.Contains(err.Error(), helpersToolsRefusal) {
		t.Errorf("a spec change on the profile being deleted: %v, want the refusal %q", err, helpersToolsRefusal)
	}
	if err := patch(`{"metadata":{"finalizers":null}}`); err != nil {
		t.Fatalf("removing the finalizer from the profile being deleted: %v", err)
	}
	gone := time.Now().Add(helpersScriptPathsActivation)
	for {
		var stored agentv1alpha1.AgentProfile
		if err := admin.Get(ctx, key, &stored); apierrors.IsNotFound(err) {
			break
		}
		if time.Now().After(gone) {
			t.Fatal("the profile was not deleted once its finalizer was removed")
		}
		time.Sleep(helpersScriptPathsPoll)
	}

	const otherNamespace = "kubeagents-second-release"
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: otherNamespace}})
	second := pinnedHelpersProfile("helpers", elsewhere, elsewhere, saRoleWatchAt("/opt/kube-agents/scripts/fleet-audit/collect.py"))
	second.Namespace = otherNamespace
	if err := admin.Create(ctx, second); err != nil {
		t.Errorf("a helpers profile in another namespace: %v", err)
	}
	// The pins still hold in this release's namespace.
	if err := admin.Create(ctx, pinnedHelpersProfile("helpers", elsewhere, personaRepo+":1", saRoleWatchAt(helpersSaRoleWatchPath))); err == nil || !strings.Contains(err.Error(), helpersHarnessImageRefusal) {
		t.Errorf("a helpers profile in this namespace with another image: %v, want the refusal %q", err, helpersHarnessImageRefusal)
	}
}

// TestTheHelpersPolicyHoldsEachScriptsBusToTheChartsList runs the policy rendered from a
// chart copy that allows feedback-prompt and memory-dream on the bus and requires
// memory-dream, against that copy's helpers profile. The policy allows and the operator
// requires: the chart's profile is admitted, an allowed name with bus or without it is
// admitted, and bus on a script not allowed is refused on create and on update, the refusal
// naming scripts.<name>.bus.
func TestTheHelpersPolicyHoldsEachScriptsBusToTheChartsList(t *testing.T) {
	chart := chartHelpersProfile(t, helpersBusProfileFile)
	at := map[string]int{}
	for i, s := range chart.Spec.Scripts {
		at[s.Name] = i
	}
	for _, name := range []string{helpersBusRequired, helpersBusAllowedOnly, helpersBusUnlisted} {
		i, ok := at[name]
		if !ok || chart.Spec.Scripts[i].Bus != (name == helpersBusRequired) {
			t.Fatalf("%s doesn't set bus on %s alone: %+v", helpersBusProfileFile, helpersBusRequired, chart.Spec.Scripts)
		}
	}
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: helpersScriptPathsNamespace}})
	applyAdmissionPolicyFile(ctx, t, admin, helpersBusPolicyFile)

	variant := func(mutate func(*agentv1alpha1.AgentProfile)) *agentv1alpha1.AgentProfile {
		p := chart.DeepCopy()
		mutate(p)
		return p
	}
	setBus := func(name string, bus bool) func(*agentv1alpha1.AgentProfile) {
		return func(p *agentv1alpha1.AgentProfile) { p.Spec.Scripts[at[name]].Bus = bus }
	}
	deadline := time.Now().Add(helpersScriptPathsActivation)
	for {
		p := variant(setBus(helpersBusUnlisted, true))
		err := admin.Create(ctx, p)
		if err != nil && strings.Contains(err.Error(), helpersBusRefusal) {
			break
		}
		if err == nil {
			_ = admin.Delete(ctx, p)
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last create: %v)", helpersScriptPathsActivation, err)
		}
		time.Sleep(helpersScriptPathsPoll)
	}
	refusedCreate := func(p *agentv1alpha1.AgentProfile, want, what string) {
		t.Helper()
		err := admin.Create(ctx, p)
		if err == nil {
			_ = admin.Delete(ctx, p)
		}
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: %v, want the refusal %q", what, err, want)
		}
	}
	admittedCreate := func(p *agentv1alpha1.AgentProfile, what string) {
		t.Helper()
		if err := admin.Create(ctx, p); err != nil {
			t.Errorf("%s: %v", what, err)
			return
		}
		if err := admin.Delete(ctx, p); err != nil {
			t.Fatalf("%s: delete: %v", what, err)
		}
	}
	refusedCreate(variant(setBus(helpersBusUnlisted, true)), busRefusal(helpersBusUnlisted), "bus on a script not allowed")
	admittedCreate(variant(setBus(helpersBusRequired, false)), "a required script without bus (the operator requires, not the policy)")
	admittedCreate(variant(setBus(helpersBusAllowedOnly, true)), "an allowed script with bus")

	if err := admin.Create(ctx, chart.DeepCopy()); err != nil {
		t.Fatalf("the chart's own helpers profile: %v", err)
	}
	key := client.ObjectKey{Namespace: helpersScriptPathsNamespace, Name: "helpers"}
	update := func(mutate func(*agentv1alpha1.AgentProfile)) error {
		var stored agentv1alpha1.AgentProfile
		if err := admin.Get(ctx, key, &stored); err != nil {
			t.Fatal(err)
		}
		changed := stored.DeepCopy()
		mutate(changed)
		return admin.Update(ctx, changed)
	}
	if err := update(setBus(helpersBusUnlisted, true)); err == nil || !strings.Contains(err.Error(), busRefusal(helpersBusUnlisted)) {
		t.Errorf("setting bus on a script not allowed: %v, want the refusal %q", err, busRefusal(helpersBusUnlisted))
	}
	if err := update(setBus(helpersBusAllowedOnly, true)); err != nil {
		t.Errorf("setting bus on an allowed script: %v", err)
	}
	if err := update(func(p *agentv1alpha1.AgentProfile) {
		setBus(helpersBusAllowedOnly, false)(p)
		setBus(helpersBusRequired, false)(p)
	}); err != nil {
		t.Errorf("clearing bus on the allowed scripts: %v", err)
	}
	if err := update(func(p *agentv1alpha1.AgentProfile) {
		setBus(helpersBusUnlisted, true)(p)
		setBus(helpersBusAllowedOnly, true)(p)
	}); err == nil || !strings.Contains(err.Error(), busRefusal(helpersBusUnlisted)) || strings.Contains(err.Error(), "scripts."+helpersBusAllowedOnly+".bus") {
		t.Errorf("bus on an allowed and a not-allowed script: %v, want the refusal naming %s alone", err, helpersBusUnlisted)
	}
	// An explicit bus: false on a script not allowed passes: the rule is has(s.bus) && s.bus,
	// not has(s.bus). The Go field is omitempty, so a raw merge patch writes the false out;
	// spec.scripts is a map list keyed by name, which a merge patch replaces whole.
	scripts, err := json.Marshal(chart.Spec.Scripts)
	if err != nil {
		t.Fatal(err)
	}
	explicitFalse := strings.Replace(string(scripts), `"name":"`+helpersBusUnlisted+`",`, `"name":"`+helpersBusUnlisted+`","bus":false,`, 1)
	if explicitFalse == string(scripts) {
		t.Fatalf("no %s entry in %s", helpersBusUnlisted, scripts)
	}
	var stored agentv1alpha1.AgentProfile
	if err := admin.Get(ctx, key, &stored); err != nil {
		t.Fatal(err)
	}
	if err := admin.Patch(ctx, &stored, client.RawPatch(types.MergePatchType, []byte(`{"spec":{"scripts":`+explicitFalse+`}}`))); err != nil {
		t.Errorf("bus: false written out on a script not allowed: %v", err)
	}
	var patched unstructured.Unstructured
	patched.SetGroupVersionKind(agentv1alpha1.GroupVersion.WithKind("AgentProfile"))
	if err := admin.Get(ctx, key, &patched); err != nil {
		t.Fatal(err)
	}
	written, _, _ := unstructured.NestedSlice(patched.Object, "spec", "scripts")
	found := false
	for _, e := range written {
		m, _ := e.(map[string]any)
		if bus, ok := m["bus"]; m["name"] == helpersBusUnlisted && ok && bus == false {
			found = true
		}
	}
	if !found {
		t.Errorf("the stored %s entry doesn't hold an explicit bus: false: %v", helpersBusUnlisted, written)
	}
}

// The in-between state #11093 creates (tests/test_chart_helpers_script_paths_policy.py writes
// both files): memory-dream's entry hand-writes bus: true while the chart allows memory-dream
// on the bus and requires nothing.
var (
	helpersHandBusPolicyFile  = filepath.Join("testdata", "helpers-script-paths-policy-handbus.yaml")
	helpersHandBusProfileFile = filepath.Join("testdata", "helpers-profile-handbus.yaml")
)

// helpersHandBusScript is the entry that hand-writes bus in the #11093 state.
const helpersHandBusScript = "memory-dream"

// TestTheHelpersPolicyAdmitsAHandWrittenBusOnAnAllowedScript runs the #11093 state: the
// policy rendered with memory-dream allowed admits the profile whose memory-dream entry
// hand-writes bus: true, and the default policy (nothing allowed), which the same chart copy
// renders with the allowed list empty, refuses it naming scripts.memory-dream.bus. The
// allowed list is what admits it.
func TestTheHelpersPolicyAdmitsAHandWrittenBusOnAnAllowedScript(t *testing.T) {
	profile := chartHelpersProfile(t, helpersHandBusProfileFile)
	onBus := 0
	for _, s := range profile.Spec.Scripts {
		if s.Bus {
			onBus++
			if s.Name != helpersHandBusScript {
				t.Fatalf("%s sets bus on %s", helpersHandBusProfileFile, s.Name)
			}
		}
	}
	if onBus != 1 {
		t.Fatalf("%s sets bus on %d entries, want %s alone", helpersHandBusProfileFile, onBus, helpersHandBusScript)
	}
	for _, c := range []struct {
		policy string
		admit  bool
	}{
		{helpersHandBusPolicyFile, true},
		{helpersScriptPathsPolicyFiles[0], false},
	} {
		t.Run(filepath.Base(c.policy), func(t *testing.T) {
			cfg, scheme := startEnvtestConfig(t)
			admin, err := client.New(cfg, client.Options{Scheme: scheme})
			if err != nil {
				t.Fatal(err)
			}
			ctx := context.Background()
			mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: helpersScriptPathsNamespace}})
			applyAdmissionPolicyFile(ctx, t, admin, c.policy)
			// Enforced once a bus on a script neither policy allows is refused.
			unlisted := profile.DeepCopy()
			for i := range unlisted.Spec.Scripts {
				unlisted.Spec.Scripts[i].Bus = unlisted.Spec.Scripts[i].Name == saRoleWatchScript
			}
			deadline := time.Now().Add(helpersScriptPathsActivation)
			for {
				err := admin.Create(ctx, unlisted.DeepCopy())
				if err != nil && strings.Contains(err.Error(), helpersBusRefusal) {
					break
				}
				if err == nil {
					_ = admin.Delete(ctx, unlisted.DeepCopy())
				}
				if time.Now().After(deadline) {
					t.Fatalf("the policy was not enforced within %s (last create: %v)", helpersScriptPathsActivation, err)
				}
				time.Sleep(helpersScriptPathsPoll)
			}
			err = admin.Create(ctx, profile.DeepCopy())
			switch {
			case c.admit && err != nil:
				t.Errorf("the hand-written bus on allowed %s: %v", helpersHandBusScript, err)
			case !c.admit && (err == nil || !strings.Contains(err.Error(), busRefusal(helpersHandBusScript))):
				t.Errorf("the hand-written bus with nothing allowed: %v, want the refusal %q", err, busRefusal(helpersHandBusScript))
			}
		})
	}
}

// The operator gate passes the #11093 state: the live profile whose memory-dream entry
// hand-writes bus: true, against a document that allows memory-dream and requires nothing.
func TestThePinGatePassesAHandWrittenBusOnAnAllowedScript(t *testing.T) {
	profile := chartHelpersProfile(t, helpersHandBusProfileFile)
	doc := pinDocWithEntry(t, true, map[string]string{saRoleWatchScript: testSARoleWatchPath}, func(e map[string]any) {
		e["scriptBusAllowed"] = []string{helpersHandBusScript}
		e["scriptBus"] = []string{}
	})
	pass, failed, older := pinVerdict(doc, profile, saRoleWatchRow(saRoleWatchTestAgent()))
	if !pass || older != nil {
		t.Fatalf("pass %v, failed %q, older %v, want pass", pass, failed, older)
	}
	// With nothing allowed, the same entry fails the gate, naming it.
	none := pinDocWithEntry(t, true, map[string]string{saRoleWatchScript: testSARoleWatchPath}, func(map[string]any) {})
	want := fmt.Sprintf(scriptBusNotAllowedFmt, helpersHandBusScript)
	if pass, failed, _ := pinVerdict(none, profile, saRoleWatchRow(saRoleWatchTestAgent())); pass || !slices.Contains(failed, want) {
		t.Fatalf("pass %v, failed %q with nothing allowed, want %q", pass, failed, want)
	}
}
