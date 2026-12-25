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
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The chart's fleet-audit profile admission policy and the chart's fleet-audit
// AgentProfile, each rendered under two sets of values.
// tests/test_chart_fleet_audit_policy.py holds each file equal to `helm
// template` of charts/kube-agents/templates/fleet-audit-admission-policy.yaml
// and templates/profiles.yaml and rewrites them when asked; the chart
// templates are the source.
var fleetAuditPolicyCases = []struct{ policy, profile string }{
	{filepath.Join("testdata", "fleet-audit-policy-default.yaml"), filepath.Join("testdata", "fleet-audit-profile-default.yaml")},
	{filepath.Join("testdata", "fleet-audit-policy-registry.yaml"), filepath.Join("testdata", "fleet-audit-profile-registry.yaml")},
}

const (
	fleetAuditPolicyNamespace   = "kubeagents-system"
	fleetAuditPolicyProfileName = "fleet-audit"
	// Parts of the policy's messages that no other refusal of the API server has.
	fleetAuditParametersRefusal   = "parameters must be dry_run and optionally report_only"
	fleetAuditClusterRefRefusal   = "must not be pinned to a cluster"
	fleetAuditWideningRefusal     = "must not read repositories, run scripts only, or carry tools or scripts"
	fleetAuditBusIdentityRefusal  = "must have no bus topics and no ServiceAccount of its own"
	fleetAuditTiersRefusal        = "tiers must be read or unattended"
	fleetAuditHarnessImageRefusal = "harness image must be in the worker image repository"
	fleetAuditPersonaImageRefusal = "persona image must be in the persona image repository"
	fleetAuditPolicyActivation    = 30 * time.Second
	fleetAuditPolicyPoll          = 250 * time.Millisecond
	fleetAuditTestDigest          = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
	fleetAuditFinalizer           = "kubeagents.x-k8s.io/agentprofile-finalizer"
)

// chartFleetAuditProfile reads the chart's rendered fleet-audit AgentProfile.
func chartFleetAuditProfile(t *testing.T, path string) *agentv1alpha1.AgentProfile {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var p agentv1alpha1.AgentProfile
	if err := yaml.UnmarshalStrict(raw, &p); err != nil {
		t.Fatalf("%s: %v", path, err)
	}
	if p.Name != fleetAuditPolicyProfileName || p.Namespace != fleetAuditPolicyNamespace {
		t.Fatalf("%s is %s/%s, want %s/%s", path, p.Namespace, p.Name, fleetAuditPolicyNamespace, fleetAuditPolicyProfileName)
	}
	return &p
}

// TestFleetAuditPolicyHoldsTheProfileToItsChartShape runs the chart's rendered
// policy in a real API server (#10332), once per set of values, against the
// chart's own rendered fleet-audit profile. The chart's profile is admitted, as
// is each change the chart may make to it (report_only removed and added back, the images'
// tags and digests moved, delegates off, the read tier). Each widening field,
// set alone, is refused on create and on update, for anyone; another profile
// and another namespace pass.
func TestFleetAuditPolicyHoldsTheProfileToItsChartShape(t *testing.T) {
	for _, c := range fleetAuditPolicyCases {
		t.Run(filepath.Base(c.policy), func(t *testing.T) {
			fleetAuditPolicyCasesFor(t, c.policy, c.profile)
		})
	}
}

func fleetAuditPolicyCasesFor(t *testing.T, policyFile, profileFile string) {
	harnessRepo, personaRepo := helpersPolicyRepositories(t, policyFile)
	chart := chartFleetAuditProfile(t, profileFile)
	if !strings.HasPrefix(chart.Spec.Harness.Image, harnessRepo+":") || !strings.HasPrefix(chart.Spec.Persona.Image, personaRepo+":") {
		t.Fatalf("the rendered profile's images %q and %q are not in the policy's repositories %q and %q",
			chart.Spec.Harness.Image, chart.Spec.Persona.Image, harnessRepo, personaRepo)
	}
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: fleetAuditPolicyNamespace}})
	applyAdmissionPolicyFile(ctx, t, admin, policyFile)

	// A copy of the chart's profile, changed.
	shaped := func(mutate func(*agentv1alpha1.AgentProfile)) *agentv1alpha1.AgentProfile {
		p := chart.DeepCopy()
		if mutate != nil {
			mutate(p)
		}
		return p
	}
	withClusterRef := func(p *agentv1alpha1.AgentProfile) {
		p.Spec.ClusterRef = &agentv1alpha1.AgentProfileClusterRef{ProjectID: "p", Cluster: "c", Location: "us-east4"}
	}
	deadline := time.Now().Add(fleetAuditPolicyActivation)
	for {
		p := shaped(withClusterRef)
		err := admin.Create(ctx, p)
		if err != nil && strings.Contains(err.Error(), fleetAuditClusterRefRefusal) {
			break
		}
		if err == nil {
			_ = admin.Delete(ctx, p)
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last create: %v)", fleetAuditPolicyActivation, err)
		}
		time.Sleep(fleetAuditPolicyPoll)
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
	// An admitted create is removed again, so the next case creates afresh.
	allowedCreate := func(p *agentv1alpha1.AgentProfile, what string) {
		t.Helper()
		if err := admin.Create(ctx, p); err != nil {
			t.Errorf("%s: %v", what, err)
			return
		}
		if err := admin.Delete(ctx, p); err != nil {
			t.Fatalf("%s: delete: %v", what, err)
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

	// Admitted creates: the chart's profile (T3), and what the chart may change in it.
	allowedCreate(shaped(nil), "the chart's rendered fleet-audit profile")
	allowedCreate(shaped(func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "dry_run"}}
	}), "the chart's profile with dry_run alone, as a chart before report_only renders it")
	for _, images := range []struct{ harness, persona string }{
		{harnessRepo + ":1.2.4", personaRepo + ":1.2.4"},
		{harnessRepo + "@" + fleetAuditTestDigest, personaRepo + "@" + fleetAuditTestDigest},
		{harnessRepo + ":1.2.4@" + fleetAuditTestDigest, personaRepo + ":1.2.4@" + fleetAuditTestDigest},
	} {
		allowedCreate(shaped(func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Harness.Image, p.Spec.Persona.Image = images.harness, images.persona
		}), "the images "+images.harness+" and "+images.persona)
	}
	allowedCreate(shaped(func(p *agentv1alpha1.AgentProfile) { p.Spec.Delegates = false }), "delegates false")
	allowedCreate(shaped(func(p *agentv1alpha1.AgentProfile) { p.Spec.AllowedTiers = []string{"read", "unattended"} }), "the read and unattended tiers")
	allowedCreate(shaped(func(p *agentv1alpha1.AgentProfile) {
		p.Name = "other"
		withClusterRef(p)
		p.Spec.AllowedTiers = []string{"write"}
		p.Spec.Harness.Image = "registry.example/elsewhere:1"
		p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "project", Required: true}}
	}), "another profile of any shape")
	const otherNamespace = "kubeagents-second-release"
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: otherNamespace}})
	allowedCreate(shaped(func(p *agentv1alpha1.AgentProfile) {
		p.Namespace = otherNamespace
		withClusterRef(p)
		p.Spec.Harness.Image = "registry.example/elsewhere:1"
	}), "a fleet-audit profile in another namespace")

	// Refused creates, one widening field at a time.
	for _, c := range []struct {
		what   string
		want   string
		mutate func(*agentv1alpha1.AgentProfile)
	}{
		{"an extra parameter", fleetAuditParametersRefusal, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Parameters = append(p.Spec.Parameters, agentv1alpha1.AgentProfileParameter{Name: "cluster"})
		}},
		{"no dry_run", fleetAuditParametersRefusal, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "report_only"}}
		}},
		{"no parameters", fleetAuditParametersRefusal, func(p *agentv1alpha1.AgentProfile) { p.Spec.Parameters = nil }},
		{"dry_run required", fleetAuditParametersRefusal, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "dry_run", Required: true}}
		}},
		{"report_only required", fleetAuditParametersRefusal, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "dry_run"}, {Name: "report_only", Required: true}}
		}},
		{"a clusterRef", fleetAuditClusterRefRefusal, withClusterRef},
		{"yieldToPinned", fleetAuditClusterRefRefusal, func(p *agentv1alpha1.AgentProfile) { p.Spec.YieldToPinned = true }},
		{"a tools image", fleetAuditWideningRefusal, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "py", Image: "registry.example/tools:1"}}
		}},
		{"a script", fleetAuditWideningRefusal, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Scripts = []agentv1alpha1.AgentProfileScript{
				{Name: "collect", Path: "/opt/kube-agents/scripts/fleet-audit/collect.py", TimeoutSeconds: 60}}
		}},
		{"scriptsOnly true", fleetAuditWideningRefusal, func(p *agentv1alpha1.AgentProfile) { p.Spec.ScriptsOnly = true }},
		{"repositoryReads true", fleetAuditWideningRefusal, func(p *agentv1alpha1.AgentProfile) { p.Spec.RepositoryReads = true }},
		{"a published bus topic", fleetAuditBusIdentityRefusal, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Bus.PublishTopics = []string{"shared.findings"}
		}},
		{"a subscribed bus topic", fleetAuditBusIdentityRefusal, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Bus.SubscribeTopics = []string{"shared.findings"}
		}},
		{"a ServiceAccount of its own", fleetAuditBusIdentityRefusal, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Identity.ServiceAccountName = "fleet-audit-sa"
		}},
		{"the write tier", fleetAuditTiersRefusal, func(p *agentv1alpha1.AgentProfile) { p.Spec.AllowedTiers = []string{"write"} }},
		{"a Tier resource beside unattended", fleetAuditTiersRefusal, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.AllowedTiers = []string{"unattended", "ops"}
		}},
	} {
		refusedCreate(shaped(c.mutate), c.want, c.what)
	}
	for _, image := range badImages(harnessRepo) {
		refusedCreate(shaped(func(p *agentv1alpha1.AgentProfile) { p.Spec.Harness.Image = image }), fleetAuditHarnessImageRefusal, "harness image "+image)
	}
	for _, image := range badImages(personaRepo) {
		refusedCreate(shaped(func(p *agentv1alpha1.AgentProfile) { p.Spec.Persona.Image = image }), fleetAuditPersonaImageRefusal, "persona image "+image)
	}

	// Update, from the chart's profile.
	mustCreate(ctx, t, admin, shaped(nil))
	key := client.ObjectKey{Namespace: fleetAuditPolicyNamespace, Name: fleetAuditPolicyProfileName}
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
	refused(update(func(p *agentv1alpha1.AgentProfile) { p.Spec.AllowedTiers = []string{"write"} }), fleetAuditTiersRefusal, "the tier changed to write")
	refused(update(func(p *agentv1alpha1.AgentProfile) { p.Spec.Harness.Image = harnessRepo + "-evil:1.2.3" }),
		fleetAuditHarnessImageRefusal, "the harness image changed to the -evil repository")
	refused(update(func(p *agentv1alpha1.AgentProfile) { p.Spec.Persona.Image = personaRepo + "-evil:1.2.3" }),
		fleetAuditPersonaImageRefusal, "the persona image changed to the -evil repository")
	refused(update(func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Parameters = append(p.Spec.Parameters, agentv1alpha1.AgentProfileParameter{Name: "namespace"})
	}), fleetAuditParametersRefusal, "a parameter added")
	refused(patch(`{"spec":{"repositoryReads":true}}`), fleetAuditWideningRefusal, "repositoryReads set")
	// A release moves the tag, the digest or both, forward or back: each passes.
	for _, step := range []struct{ harness, persona string }{
		{harnessRepo + ":1.2.4", personaRepo + ":1.2.4"},
		{harnessRepo + ":1.2.4@" + fleetAuditTestDigest, personaRepo + ":1.2.4@" + fleetAuditTestDigest},
		{chart.Spec.Harness.Image, chart.Spec.Persona.Image},
	} {
		if err := update(func(p *agentv1alpha1.AgentProfile) {
			p.Spec.Harness.Image, p.Spec.Persona.Image = step.harness, step.persona
		}); err != nil {
			t.Errorf("the images to %s and %s: %v", step.harness, step.persona, err)
		}
	}
	if err := update(func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "dry_run"}}
	}); err != nil {
		t.Errorf("report_only removed: %v", err)
	}
	if err := update(func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "dry_run"}, {Name: "report_only"}}
	}); err != nil {
		t.Errorf("report_only added: %v", err)
	}
}

// TestFleetAuditPolicyLetsAFinalizerRemovalThrough runs the default rendered
// policy against a fleet-audit profile that was there before it and does not
// match its pins, as one edited outside helm. While the profile lives, any
// change to it is refused, its metadata included. Once it is being deleted,
// removing the operator's finalizer with spec unchanged passes, so the delete
// completes, and a spec change is still refused.
func TestFleetAuditPolicyLetsAFinalizerRemovalThrough(t *testing.T) {
	c := fleetAuditPolicyCases[0]
	chart := chartFleetAuditProfile(t, c.profile)
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: fleetAuditPolicyNamespace}})
	stale := chart.DeepCopy()
	stale.Spec.AllowedTiers = []string{"write"}
	stale.Finalizers = []string{fleetAuditFinalizer}
	mustCreate(ctx, t, admin, stale)
	applyAdmissionPolicyFile(ctx, t, admin, c.policy)

	key := client.ObjectKey{Namespace: fleetAuditPolicyNamespace, Name: fleetAuditPolicyProfileName}
	patch := func(body string) error {
		var stored agentv1alpha1.AgentProfile
		if err := admin.Get(ctx, key, &stored); err != nil {
			t.Fatal(err)
		}
		return admin.Patch(ctx, &stored, client.RawPatch(types.MergePatchType, []byte(body)))
	}
	// Enforced once a label on the stale, live profile is refused.
	deadline := time.Now().Add(fleetAuditPolicyActivation)
	for {
		err := patch(`{"metadata":{"labels":{"touched":"yes"}}}`)
		if err != nil && strings.Contains(err.Error(), fleetAuditTiersRefusal) {
			break
		}
		if err == nil {
			_ = patch(`{"metadata":{"labels":{"touched":null}}}`)
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last patch: %v)", fleetAuditPolicyActivation, err)
		}
		time.Sleep(fleetAuditPolicyPoll)
	}

	if err := admin.Delete(ctx, stale); err != nil {
		t.Fatal(err)
	}
	if err := patch(`{"spec":{"repositoryReads":true}}`); err == nil || !strings.Contains(err.Error(), fleetAuditWideningRefusal) {
		t.Errorf("a spec change on the profile being deleted: %v, want the refusal %q", err, fleetAuditWideningRefusal)
	}
	if err := patch(`{"metadata":{"finalizers":null}}`); err != nil {
		t.Fatalf("removing the finalizer from the profile being deleted: %v", err)
	}
	gone := time.Now().Add(fleetAuditPolicyActivation)
	for {
		var stored agentv1alpha1.AgentProfile
		if err := admin.Get(ctx, key, &stored); apierrors.IsNotFound(err) {
			break
		}
		if time.Now().After(gone) {
			t.Fatal("the profile was not deleted once its finalizer was removed")
		}
		time.Sleep(fleetAuditPolicyPoll)
	}
	// The pins still hold for a new profile of the name.
	again := chart.DeepCopy()
	again.Spec.AllowedTiers = []string{"write"}
	if err := admin.Create(ctx, again); err == nil || !strings.Contains(err.Error(), fleetAuditTiersRefusal) {
		t.Errorf("a new fleet-audit profile with the write tier: %v, want the refusal %q", err, fleetAuditTiersRefusal)
	}
}
