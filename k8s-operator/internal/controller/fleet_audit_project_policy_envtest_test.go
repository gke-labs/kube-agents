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
	"io"
	"os"
	"path/filepath"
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

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The chart's fleet-audit-project admission policy (#6667), rendered under two
// sets of values. tests/test_chart_fleet_audit_project_policy.py holds each
// file equal to `helm template` of
// charts/kube-agents/templates/fleet-audit-project-admission-policy.yaml; the
// chart template is the source.
var fleetAuditProjectPolicyFiles = []string{
	filepath.Join("testdata", "fleet-audit-project-policy-default.yaml"),
	filepath.Join("testdata", "fleet-audit-project-policy-registry.yaml"),
}

const (
	fleetAuditProjectPolicyNamespace = "kubeagents-system"
	// Parts of the policy's messages that no other refusal of the API server has.
	fapParametersRefusal = "parameters must be project (required) and dry_run"
	fapPinnedRefusal     = "must not be pinned to a cluster"
	fapWidenRefusal      = "must not delegate, read repositories, or carry tools or scripts"
	fapTiersRefusal      = "tiers must be read or unattended"
	fapBusRefusal        = "must have no bus topics and no ServiceAccount of its own"
	fapHarnessRefusal    = "harness image must be in the worker image repository"
	fapPersonaRefusal    = "persona image must be in the persona image repository"
	fapActivation        = 30 * time.Second
	fapPoll              = 250 * time.Millisecond
)

// fapPolicyRepositories reads the two repositories a rendered policy pins.
func fapPolicyRepositories(t *testing.T, path string) (harness, persona string) {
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

// fapProfile is the chart's fleet-audit-project shape under name, with the
// given images, changed by mutate.
func fapProfile(name, harness, persona string, mutate ...func(*agentv1alpha1.AgentProfile)) *agentv1alpha1.AgentProfile {
	p := testAgentProfile(fleetAuditProjectPolicyNamespace, name, func(p *agentv1alpha1.AgentProfile) {
		p.UID, p.Generation = "", 0
		p.Spec.Harness.Image = harness
		p.Spec.Persona.Image = persona
		p.Spec.AllowedTiers = []string{"read", "unattended"}
		p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "project", Required: true}, {Name: "dry_run"}}
		p.Spec.ClusterRef = nil
		p.Spec.Delegates, p.Spec.RepositoryReads, p.Spec.ScriptsOnly = false, false, false
		p.Spec.Tools, p.Spec.Scripts = nil, nil
		for _, m := range mutate {
			m(p)
		}
	})
	return &p
}

// TestTheFleetAuditProjectProfileKeepsItsShapeAndImages runs the chart's
// rendered policy in a real API server, once per set of values. An
// AgentProfile named fleet-audit-project keeps its project-shaped parameters,
// no pin, no delegation, repository reads, tools or scripts, its tiers within
// read and unattended, and its images in the chart's repositories, for anyone.
// Another profile passes.
func TestTheFleetAuditProjectProfileKeepsItsShapeAndImages(t *testing.T) {
	for _, file := range fleetAuditProjectPolicyFiles {
		t.Run(filepath.Base(file), func(t *testing.T) { fapPolicyCases(t, file) })
	}
}

func fapPolicyCases(t *testing.T, file string) {
	harnessRepo, personaRepo := fapPolicyRepositories(t, file)
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: fleetAuditProjectPolicyNamespace}})
	applyAdmissionPolicyFile(ctx, t, admin, file)

	worker, persona := harnessRepo+":1.2.3", personaRepo+":1.2.3"
	delegating := func(p *agentv1alpha1.AgentProfile) { p.Spec.Delegates = true }
	deadline := time.Now().Add(fapActivation)
	for {
		err := admin.Create(ctx, fapProfile("fleet-audit-project", worker, persona, delegating))
		if err != nil && strings.Contains(err.Error(), fapWidenRefusal) {
			break
		}
		if err == nil {
			_ = admin.Delete(ctx, fapProfile("fleet-audit-project", worker, persona))
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last create: %v)", fapActivation, err)
		}
		time.Sleep(fapPoll)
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
	// Every shape the policy refuses, the operator's own pin check refuses too
	// (fleetAuditProjectPinFailures, which gates the profile's built-in rows where
	// the policy doesn't ship or a profile predates it), naming the same pin.
	for _, c := range fapRefusedShapes(harnessRepo, personaRepo) {
		p := fapProfile("fleet-audit-project", worker, persona, c.mutate)
		refusedCreate(p, c.refusal, c.what)
		if failed := fleetAuditProjectPinFailures(p, harnessRepo, personaRepo); !fapPinFailuresName(failed, c.pin) {
			t.Errorf("%s: the policy refuses it, and the operator's pin check says %q, want it to name %s", c.what, failed, c.pin)
		}
	}
	// The chart's shape is admitted, and a tag or digest change alone passes.
	if err := admin.Create(ctx, fapProfile("fleet-audit-project", worker, persona)); err != nil {
		t.Fatalf("the chart's own shape: %v", err)
	}
	if failed := fleetAuditProjectPinFailures(fapProfile("fleet-audit-project", worker, persona), harnessRepo, personaRepo); len(failed) > 0 {
		t.Errorf("the chart's own shape fails the operator's pin check: %q", failed)
	}
	var stored agentv1alpha1.AgentProfile
	if err := admin.Get(ctx, client.ObjectKey{Namespace: fleetAuditProjectPolicyNamespace, Name: "fleet-audit-project"}, &stored); err != nil {
		t.Fatal(err)
	}
	stored.Spec.Harness.Image = harnessRepo + ":2.0.0@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
	if err := admin.Update(ctx, &stored); err != nil {
		t.Errorf("a tag and digest change alone: %v", err)
	}
	if failed := fleetAuditProjectPinFailures(&stored, harnessRepo, personaRepo); len(failed) > 0 {
		t.Errorf("a tag and digest change alone fails the operator's pin check: %q", failed)
	}
	// An update that widens it is refused too.
	if err := admin.Get(ctx, client.ObjectKey{Namespace: fleetAuditProjectPolicyNamespace, Name: "fleet-audit-project"}, &stored); err != nil {
		t.Fatal(err)
	}
	stored.Spec.Delegates = true
	if err := admin.Update(ctx, &stored); err == nil || !strings.Contains(err.Error(), fapWidenRefusal) {
		t.Errorf("an update that sets delegates: %v, want the refusal %q", err, fapWidenRefusal)
	}
	// The same name in another namespace passes: the broker and dispatcher
	// serve this release's own namespace alone.
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "elsewhere"}})
	other := fapProfile("fleet-audit-project", "registry.example/elsewhere:1", "registry.example/elsewhere:1", delegating)
	other.Namespace = "elsewhere"
	if err := admin.Create(ctx, other); err != nil {
		t.Errorf("the name in another namespace: %v", err)
	}
	// Another profile passes, whatever its shape.
	if err := admin.Create(ctx, fapProfile("other", "registry.example/elsewhere:1", "registry.example/elsewhere:1", delegating)); err != nil {
		t.Errorf("another profile: %v", err)
	}
}

// TestTheFleetAuditProjectPolicyLetsADeleteFinish runs the default rendered
// policy against a fleet-audit-project profile that was there before it and
// does not match its pins (made by hand, or before the upgrade). While it lives,
// any change to it is refused, its metadata included. Once it is being deleted,
// removing the operator's finalizer with spec unchanged passes, so the delete
// completes, and a spec change is still refused.
func TestTheFleetAuditProjectPolicyLetsADeleteFinish(t *testing.T) {
	file := fleetAuditProjectPolicyFiles[0]
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: fleetAuditProjectPolicyNamespace}})
	const elsewhere = "registry.example/elsewhere:1"
	const finalizer = "kubeagents.x-k8s.io/agentprofile-finalizer"
	stale := fapProfile("fleet-audit-project", elsewhere, elsewhere)
	stale.Finalizers = []string{finalizer}
	mustCreate(ctx, t, admin, stale)
	applyAdmissionPolicyFile(ctx, t, admin, file)

	key := client.ObjectKey{Namespace: fleetAuditProjectPolicyNamespace, Name: "fleet-audit-project"}
	patch := func(body string) error {
		var stored agentv1alpha1.AgentProfile
		if err := admin.Get(ctx, key, &stored); err != nil {
			t.Fatal(err)
		}
		return admin.Patch(ctx, &stored, client.RawPatch(types.MergePatchType, []byte(body)))
	}
	// Enforced once a label on the stale, live profile is refused.
	deadline := time.Now().Add(fapActivation)
	for {
		err := patch(`{"metadata":{"labels":{"touched":"yes"}}}`)
		if err != nil && strings.Contains(err.Error(), fapHarnessRefusal) {
			break
		}
		if err == nil {
			_ = patch(`{"metadata":{"labels":{"touched":null}}}`)
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last patch: %v)", fapActivation, err)
		}
		time.Sleep(fapPoll)
	}

	if err := admin.Delete(ctx, stale); err != nil {
		t.Fatal(err)
	}
	if err := patch(`{"spec":{"delegates":true}}`); err == nil || !strings.Contains(err.Error(), fapWidenRefusal) {
		t.Errorf("a spec change on the profile being deleted: %v, want the refusal %q", err, fapWidenRefusal)
	}
	if err := patch(`{"metadata":{"finalizers":null}}`); err != nil {
		t.Fatalf("removing the finalizer from the profile being deleted: %v", err)
	}
	gone := time.Now().Add(fapActivation)
	for {
		var stored agentv1alpha1.AgentProfile
		if err := admin.Get(ctx, key, &stored); apierrors.IsNotFound(err) {
			break
		}
		if time.Now().After(gone) {
			t.Fatal("the profile was not deleted once its finalizer was removed")
		}
		time.Sleep(fapPoll)
	}
}

// fapRefusedShape is one spec the fleet-audit-project policy refuses: what it
// is, the change to the chart's shape, the policy's refusal, and the pin
// fleetAuditProjectPinFailures names for it.
type fapRefusedShape struct {
	what, refusal, pin string
	mutate             func(*agentv1alpha1.AgentProfile)
}

// fapRefusedShapes is every spec the policy envtest refuses, for the policy
// and for the operator's pin check alike.
func fapRefusedShapes(harnessRepo, personaRepo string) []fapRefusedShape {
	params := func(ps ...agentv1alpha1.AgentProfileParameter) func(*agentv1alpha1.AgentProfile) {
		return func(p *agentv1alpha1.AgentProfile) { p.Spec.Parameters = ps }
	}
	required := func(name string) agentv1alpha1.AgentProfileParameter {
		return agentv1alpha1.AgentProfileParameter{Name: name, Required: true}
	}
	optional := func(name string) agentv1alpha1.AgentProfileParameter {
		return agentv1alpha1.AgentProfileParameter{Name: name}
	}
	out := []fapRefusedShape{
		{"an optional project", fapParametersRefusal, "parameters:", params(optional("project"), optional("dry_run"))},
		{"a location parameter", fapParametersRefusal, "parameters:", params(required("project"), optional("location"))},
		{"a cluster parameter", fapParametersRefusal, "parameters:", params(required("project"), optional("dry_run"), optional("cluster"))},
		{"no project", fapParametersRefusal, "parameters:", params(optional("dry_run"))},
		{"no parameters", fapParametersRefusal, "parameters:", params()},
		{"a required dry_run", fapParametersRefusal, "parameters:", params(required("project"), required("dry_run"))},
		{"a pin", fapPinnedRefusal, "clusterRef:", func(p *agentv1alpha1.AgentProfile) {
			p.Spec.ClusterRef = &agentv1alpha1.AgentProfileClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}
		}},
		// A namespace target shape on this profile's spec is refused by the
		// CRD's own rules before the policy runs, so only yieldToPinned is
		// reached here; the conformance row holds the policy's targetShape
		// clause, and the gate's unit test the operator's.
		{"yieldToPinned", fapPinnedRefusal, "yieldToPinned:", func(p *agentv1alpha1.AgentProfile) { p.Spec.YieldToPinned = true }},
		{"delegates", fapWidenRefusal, "delegates:", func(p *agentv1alpha1.AgentProfile) { p.Spec.Delegates = true }},
		{"repositoryReads", fapWidenRefusal, "repositoryReads:", func(p *agentv1alpha1.AgentProfile) { p.Spec.RepositoryReads = true }},
		{"a tools image", fapWidenRefusal, "tools:", func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "py", Image: "registry.example/tools:1"}}
		}},
		{"scriptsOnly", fapWidenRefusal, "scriptsOnly:", func(p *agentv1alpha1.AgentProfile) { p.Spec.ScriptsOnly = true }},
		{"a script", fapWidenRefusal, "scripts:", func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Scripts = []agentv1alpha1.AgentProfileScript{{Name: "x", Path: "/opt/kube-agents/scripts/x.py", TimeoutSeconds: 60}}
		}},
		{"an operator tier", fapTiersRefusal, "allowedTiers:", func(p *agentv1alpha1.AgentProfile) { p.Spec.AllowedTiers = []string{"read", "operator"} }},
		{"a publish topic", fapBusRefusal, "bus:", func(p *agentv1alpha1.AgentProfile) { p.Spec.Bus.PublishTopics = []string{"shared.reports"} }},
		{"a subscribe topic", fapBusRefusal, "bus:", func(p *agentv1alpha1.AgentProfile) { p.Spec.Bus.SubscribeTopics = []string{"shared.reports"} }},
		{"a ServiceAccount", fapBusRefusal, "identity:", func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Identity.ServiceAccountName = "elsewhere"
			p.Spec.AllowedTiers = []string{"unattended"}
		}},
	}
	for _, image := range []string{harnessRepo, harnessRepo + "-evil:1", "registry.example/elsewhere:1", harnessRepo + ":1/x"} {
		out = append(out, fapRefusedShape{"harness image " + image, fapHarnessRefusal, "images.harness:", func(p *agentv1alpha1.AgentProfile) { p.Spec.Harness.Image = image }})
	}
	for _, image := range []string{personaRepo, personaRepo + "-evil:1", "registry.example/elsewhere:1"} {
		out = append(out, fapRefusedShape{"persona image " + image, fapPersonaRefusal, "images.persona:", func(p *agentv1alpha1.AgentProfile) { p.Spec.Persona.Image = image }})
	}
	return out
}

// fapPinFailuresName reports failures naming pin and no other.
func fapPinFailuresName(failures []string, pin string) bool {
	if len(failures) == 0 {
		return false
	}
	for _, f := range failures {
		if !strings.HasPrefix(f, pin) {
			return false
		}
	}
	return true
}
