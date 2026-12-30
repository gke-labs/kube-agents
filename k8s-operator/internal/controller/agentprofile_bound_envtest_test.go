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
	"reflect"
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// A bound profile is an AgentProfile with spec.targetShape (the mark). The
// design is docs/designs/profile-namespace-bound.md, "The profile and the
// binding": a bound profile can set only the fields of a closed list, and the
// rules of the CRD refuse each other field. The two lists below are that
// design's lists, plus the fields that the type got after it.

const (
	// envtestBoundProfileNamespace holds the cases of a bound profile.
	envtestBoundProfileNamespace = "agentprofile-bound"
	// boundProfileMarkField is the field of the mark.
	boundProfileMarkField = "targetShape"
	// boundProfileMarkWords is in the message of each rule that applies only
	// with the mark, so a refusal by another rule fails its case.
	boundProfileMarkWords = "a profile with spec.targetShape"
)

// boundProfileAllowedFields is the closed list: the fields of the spec that a
// bound profile can set.
var boundProfileAllowedFields = []string{
	"allowedTiers",
	"concurrency",
	"description",
	"harness",
	"lifecycle",
	"parameters",
	"persona",
	"queueTimeoutSeconds",
	"resources",
	"tools",
}

// boundProfileRefusedFields is each other field of the spec. A rule of the
// CRD refuses each of them with the mark, and boundProfileRefusals has a case
// for each.
var boundProfileRefusedFields = []string{
	"bus",
	"clusterRef",
	"delegates",
	"identity",
	"repositoryReads",
	"scheduledChildren",
	"scripts",
	"scriptsOnly",
	"yieldToPinned",
}

// boundProfileRefusedLeaves are the keys of the refused fields whose rule
// reads the leaf keys and not the presence of the field: a typed client
// sends `identity: {}` and `bus: {}` for an unset one, and the chart sends
// `identity: {}`. A new key of one of these types needs a rule of its own,
// and boundProfileRefusals has a case for each key.
var boundProfileRefusedLeaves = map[string][]string{
	"bus":      {"publishTopics", "subscribeTopics"},
	"identity": {"serviceAccountName"},
}

// boundProfileRefusal is one write that the CRD refuses with the mark.
type boundProfileRefusal struct {
	name string
	// field is the refused field of boundProfileRefusedFields that the case
	// holds, or "" for a limit on a field of the closed list.
	field string
	// leaf is the key of boundProfileRefusedLeaves[field] that the case
	// holds, or "" for a field whose rule reads the field itself.
	leaf   string
	mutate func(*agentv1alpha1.AgentProfile)
	// words is a part of the message of the rule that must refuse the case.
	words string
	// plainRefuses is true when the same write is refused for a profile with
	// no mark too, so the case has no control.
	plainRefuses bool
}

var boundProfileRefusals = []boundProfileRefusal{
	{name: "clusterRef", field: "clusterRef", words: "may not set spec.clusterRef", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.ClusterRef = &agentv1alpha1.AgentProfileClusterRef{ProjectID: "p", Cluster: "c", Location: "l"}
	}},
	{name: "yieldToPinned", field: "yieldToPinned", words: "may not set spec.yieldToPinned", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.YieldToPinned = true
	}},
	{name: "identity.serviceAccountName", field: "identity", leaf: "serviceAccountName", words: "may not set spec.identity.serviceAccountName", mutate: func(p *agentv1alpha1.AgentProfile) {
		// One tier: another rule refuses a named ServiceAccount with two.
		p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead}
		p.Spec.Identity.ServiceAccountName = "team-sa"
	}},
	{name: "delegates", field: "delegates", words: "may not set spec.delegates", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Delegates = true
	}},
	{name: "scheduledChildren", field: "scheduledChildren", words: "may not set spec.scheduledChildren", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.ScheduledChildren = "Accept"
	}},
	{name: "repositoryReads", field: "repositoryReads", words: "may not set spec.repositoryReads", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.RepositoryReads = true
	}},
	{name: "bus.publishTopics", field: "bus", leaf: "publishTopics", words: "may not set a topic in spec.bus", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Bus.PublishTopics = []string{"shared.findings"}
	}},
	{name: "bus.subscribeTopics", field: "bus", leaf: "subscribeTopics", words: "may not set a topic in spec.bus", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Bus.SubscribeTopics = []string{"shared.blueprint"}
	}},
	{name: "scripts", field: "scripts", words: "may not set spec.scripts", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Scripts = []agentv1alpha1.AgentProfileScript{
			{Name: "helper", Path: agentv1alpha1.AgentProfileScriptRoot + "helper.py", TimeoutSeconds: 300},
		}
	}},
	{name: "scriptsOnly", field: "scriptsOnly", words: "may not set spec.scriptsOnly", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.ScriptsOnly = true
	}},
	{name: "the unattended tier", words: "may not list the unattended tier", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead, agentv1alpha1.AgentProfileTierUnattended}
	}},
	{name: "the unattended tier alone", words: "may not list the unattended tier", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierUnattended}
	}},
	{name: "the parameter project", words: "may not declare the parameter project, location or cluster", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Parameters = append(p.Spec.Parameters, agentv1alpha1.AgentProfileParameter{Name: "project"})
	}},
	{name: "the parameter location", words: "may not declare the parameter project, location or cluster", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Parameters = append(p.Spec.Parameters, agentv1alpha1.AgentProfileParameter{Name: "location", Required: true})
	}},
	{name: "the parameter cluster", words: "may not declare the parameter project, location or cluster", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Parameters = append(p.Spec.Parameters, agentv1alpha1.AgentProfileParameter{Name: "cluster", Required: true})
	}},
	{name: "no parameters", words: "must declare the parameter namespace as required", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Parameters = nil
	}},
	{name: "no namespace parameter", words: "must declare the parameter namespace as required", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "team_cluster", Required: true}}
	}},
	{name: "the namespace parameter is not required", words: "must declare the parameter namespace as required", mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "namespace"}}
	}},
	{name: "another value of the mark", words: "Unsupported value", plainRefuses: true, mutate: func(p *agentv1alpha1.AgentProfile) {
		p.Spec.TargetShape = "cluster"
	}},
}

// boundAgentProfile is a profile with the mark and each field of the closed
// list.
func boundAgentProfile(name string) *agentv1alpha1.AgentProfile {
	p := testAgentProfile(envtestBoundProfileNamespace, name, func(p *agentv1alpha1.AgentProfile) {
		p.Spec.TargetShape = agentv1alpha1.AgentProfileTargetShapeNamespace
		p.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "jq", Image: "registry.example/jq:1"}}
		p.Spec.QueueTimeoutSeconds = 600
		p.Spec.AllowedTiers = []string{agentv1alpha1.AgentProfileTierRead, "developer"}
		p.Spec.Parameters = []agentv1alpha1.AgentProfileParameter{{Name: "namespace", Required: true}, {Name: "team_cluster"}}
	})
	p.Generation = 0
	return &p
}

// agentProfileSpecFields are the JSON names of the fields of a struct type of
// the AgentProfile API.
func agentProfileSpecFields(t *testing.T, structType reflect.Type) []string {
	t.Helper()
	var names []string
	for i := range structType.NumField() {
		name, _, _ := strings.Cut(structType.Field(i).Tag.Get("json"), ",")
		if name == "" || name == "-" {
			t.Fatalf("field %s of %s has no JSON name", structType.Field(i).Name, structType)
		}
		names = append(names, name)
	}
	slices.Sort(names)
	return names
}

// Each field of the spec is on one of the two lists, or is the mark. So a new
// field of the type fails here until it is on the closed list (a bound
// profile can set it) or on the refused list, which needs a rule of the CRD
// and a case in boundProfileRefusals. A refused case with no rule fails the
// API server test below.
//
// The lists hold the fields of the spec itself, and the keys of the two
// refused fields whose rule reads its leaf keys. A new key below a field of
// the closed list is not held here.
func TestEachAgentProfileFieldIsOnOneListOfABoundProfile(t *testing.T) {
	onLists := append(slices.Clone(boundProfileAllowedFields), boundProfileRefusedFields...)
	onLists = append(onLists, boundProfileMarkField)
	slices.Sort(onLists)
	if dup := slices.Compact(slices.Clone(onLists)); len(dup) != len(onLists) {
		t.Fatalf("a field is on more than one list: %v", onLists)
	}
	fromType := agentProfileSpecFields(t, reflect.TypeFor[agentv1alpha1.AgentProfileSpec]())
	if !slices.Equal(fromType, onLists) {
		t.Errorf("the fields of AgentProfileSpec and the two lists of a bound profile disagree.\ntype:  %v\nlists: %v\n"+
			"A new field goes on boundProfileAllowedFields, or on boundProfileRefusedFields with a rule of the CRD and a case.", fromType, onLists)
	}

	for field, structType := range map[string]reflect.Type{
		"bus":      reflect.TypeFor[agentv1alpha1.AgentProfileBus](),
		"identity": reflect.TypeFor[agentv1alpha1.AgentProfileIdentity](),
	} {
		want := slices.Clone(boundProfileRefusedLeaves[field])
		slices.Sort(want)
		if got := agentProfileSpecFields(t, structType); !slices.Equal(got, want) {
			t.Errorf("the keys of spec.%s = %v, and the rule of a bound profile reads %v: a new key needs a rule and a case", field, got, want)
		}
	}

	var held []string
	for _, refusal := range boundProfileRefusals {
		if refusal.field != "" {
			held = append(held, refusal.field)
		}
	}
	for _, field := range boundProfileRefusedFields {
		if !slices.Contains(held, field) {
			t.Errorf("the refused field %q has no case in boundProfileRefusals", field)
		}
	}
	for _, field := range held {
		if !slices.Contains(boundProfileRefusedFields, field) {
			t.Errorf("a case holds the field %q, which is not on boundProfileRefusedFields", field)
		}
	}

	// Each leaf key has a case of its own, so a key that comes on the list
	// with no rule fails the API server test ("admitted with the mark").
	for field, leaves := range boundProfileRefusedLeaves {
		for _, leaf := range leaves {
			if !slices.ContainsFunc(boundProfileRefusals, func(r boundProfileRefusal) bool { return r.field == field && r.leaf == leaf }) {
				t.Errorf("the key %q of the refused field %q has no case in boundProfileRefusals", leaf, field)
			}
		}
	}
	for _, refusal := range boundProfileRefusals {
		leaves, hasLeaves := boundProfileRefusedLeaves[refusal.field]
		if hasLeaves != (refusal.leaf != "") || (hasLeaves && !slices.Contains(leaves, refusal.leaf)) {
			t.Errorf("the case %q holds the key %q of the field %q, and boundProfileRefusedLeaves has %v for that field", refusal.name, refusal.leaf, refusal.field, leaves)
		}
	}
}

// The API server, with the generated CRD, holds a profile with the mark to
// the closed list. Each case is one write with one field or one limit off the
// list. The API server must refuse it with the message of that rule, so a
// refusal for another reason fails the case. The same write to a profile with
// no mark must pass: the rules apply only with the mark.
func TestTheAgentProfileCRDHoldsABoundProfileToItsClosedList(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: envtestBoundProfileNamespace}}); err != nil {
		t.Fatal(err)
	}

	bound := boundAgentProfile("bound")
	if err := c.Create(ctx, bound); err != nil {
		t.Fatalf("a bound profile with each field of the closed list was refused: %v", err)
	}
	var back agentv1alpha1.AgentProfile
	if err := c.Get(ctx, client.ObjectKeyFromObject(bound), &back); err != nil || back.Spec.TargetShape != agentv1alpha1.AgentProfileTargetShapeNamespace {
		t.Fatalf("the mark read back as %q (%v), want %q", back.Spec.TargetShape, err, agentv1alpha1.AgentProfileTargetShapeNamespace)
	}

	for _, refusal := range boundProfileRefusals {
		t.Run(refusal.name, func(t *testing.T) {
			p := boundAgentProfile("case")
			refusal.mutate(p)
			err := c.Create(ctx, p)
			if err == nil {
				_ = c.Delete(ctx, p)
				t.Fatal("admitted with the mark; want refused")
			}
			if !apierrors.IsInvalid(err) || !strings.Contains(err.Error(), refusal.words) {
				t.Fatalf("refused with %v, want an invalid error that has %q", err, refusal.words)
			}
			if !refusal.plainRefuses && !strings.Contains(err.Error(), boundProfileMarkWords) {
				t.Fatalf("refused with %v, want the message of a rule of the mark (%q)", err, boundProfileMarkWords)
			}
			if refusal.plainRefuses {
				return
			}
			// Control: the same write with no mark passes.
			plain := boundAgentProfile("control")
			plain.Spec.TargetShape = ""
			refusal.mutate(plain)
			if err := c.Create(ctx, plain); err != nil {
				t.Fatalf("control: the same write with no mark was refused: %v", err)
			}
			if err := c.Delete(ctx, plain); err != nil {
				t.Fatal(err)
			}
		})
	}

	// "A profile that was bound gets a cluster parameter" (the design,
	// "Release order and rollback"): an update of a bound profile is held to
	// the same rules as its create.
	t.Run("an update that adds a cluster parameter", func(t *testing.T) {
		var current agentv1alpha1.AgentProfile
		if err := c.Get(ctx, client.ObjectKeyFromObject(bound), &current); err != nil {
			t.Fatal(err)
		}
		current.Spec.Parameters = append(current.Spec.Parameters, agentv1alpha1.AgentProfileParameter{Name: "cluster", Required: true})
		err := c.Update(ctx, &current)
		if err == nil || !apierrors.IsInvalid(err) || !strings.Contains(err.Error(), "may not declare the parameter project, location or cluster") {
			t.Fatalf("the update = %v, want refused by the parameter rule", err)
		}
	})

	// What the rules check: an object at its create and at its update, each by
	// itself. No rule compares the mark with the old object. So an update
	// that sets the mark is held to the rules as a create is, and an update
	// that takes the mark off is a write to a profile with no mark.
	t.Run("an update that sets or takes off the mark is checked as the new object alone", func(t *testing.T) {
		plain := boundAgentProfile("plain-then-marked")
		plain.Spec.TargetShape = ""
		if err := c.Create(ctx, plain); err != nil {
			t.Fatal(err)
		}
		plain.Spec.TargetShape = agentv1alpha1.AgentProfileTargetShapeNamespace
		if err := c.Update(ctx, plain); err != nil {
			t.Fatalf("an update that sets the mark on a profile that fits the closed list was refused: %v", err)
		}

		pinned := boundAgentProfile("pinned-then-marked")
		pinned.Spec.TargetShape = ""
		pinned.Spec.ClusterRef = &agentv1alpha1.AgentProfileClusterRef{ProjectID: "p", Cluster: "c", Location: "l"}
		if err := c.Create(ctx, pinned); err != nil {
			t.Fatal(err)
		}
		pinned.Spec.TargetShape = agentv1alpha1.AgentProfileTargetShapeNamespace
		if err := c.Update(ctx, pinned); err == nil || !apierrors.IsInvalid(err) || !strings.Contains(err.Error(), "may not set spec.clusterRef") {
			t.Fatalf("an update that sets the mark on a profile with a clusterRef = %v, want refused by the clusterRef rule", err)
		}

		marked := boundAgentProfile("marked-then-plain")
		if err := c.Create(ctx, marked); err != nil {
			t.Fatal(err)
		}
		marked.Spec.TargetShape = ""
		marked.Spec.ClusterRef = &agentv1alpha1.AgentProfileClusterRef{ProjectID: "p", Cluster: "c", Location: "l"}
		if err := c.Update(ctx, marked); err != nil {
			t.Fatalf("an update that takes the mark off and sets a clusterRef was refused: %v", err)
		}
		var stored agentv1alpha1.AgentProfile
		if err := c.Get(ctx, client.ObjectKeyFromObject(marked), &stored); err != nil || stored.Spec.TargetShape != "" || stored.Spec.ClusterRef == nil {
			t.Fatalf("after the update the profile has the mark %q and the clusterRef %v (%v), want no mark and the clusterRef", stored.Spec.TargetShape, stored.Spec.ClusterRef, err)
		}
	})

	// The forms that a client sends for an unset refused field pass: an empty
	// object, an empty list and an explicit false. A rule on the presence of
	// the field would refuse the chart's own `identity: {}`.
	t.Run("the unset forms of the refused fields pass", func(t *testing.T) {
		raw, err := runtime.DefaultUnstructuredConverter.ToUnstructured(boundAgentProfile("unset-forms"))
		if err != nil {
			t.Fatal(err)
		}
		u := &unstructured.Unstructured{Object: raw}
		unstructured.RemoveNestedField(u.Object, "status")
		for path, value := range map[string]any{
			"bus":             map[string]any{"publishTopics": []any{}, "subscribeTopics": []any{}},
			"scripts":         []any{},
			"yieldToPinned":   false,
			"delegates":       false,
			"repositoryReads": false,
			"scriptsOnly":     false,
		} {
			if err := unstructured.SetNestedField(u.Object, value, "spec", path); err != nil {
				t.Fatal(err)
			}
		}
		if err := c.Create(ctx, u); err != nil {
			t.Fatalf("a bound profile with the unset forms was refused: %v", err)
		}
		empty := &unstructured.Unstructured{Object: runtime.DeepCopyJSON(raw)}
		empty.SetName("unset-objects")
		unstructured.RemoveNestedField(empty.Object, "status")
		for _, path := range []string{"identity", "bus"} {
			if err := unstructured.SetNestedField(empty.Object, map[string]any{}, "spec", path); err != nil {
				t.Fatal(err)
			}
		}
		if err := c.Create(ctx, empty); err != nil {
			t.Fatalf("a bound profile with `identity: {}` and `bus: {}` was refused: %v", err)
		}
		// A null: the form of a manifest that has the key and no value.
		null := &unstructured.Unstructured{Object: runtime.DeepCopyJSON(raw)}
		null.SetName("unset-nulls")
		unstructured.RemoveNestedField(null.Object, "status")
		for _, path := range []string{"identity", "bus", "clusterRef", "scripts"} {
			if err := unstructured.SetNestedField(null.Object, nil, "spec", path); err != nil {
				t.Fatal(err)
			}
		}
		if err := c.Create(ctx, null); err != nil {
			t.Fatalf("a bound profile with a null `identity`, `bus`, `clusterRef` and `scripts` was refused: %v", err)
		}
	})

	// An empty mark is not "no mark": the API server refuses it, so a profile
	// has the one value or no such key.
	t.Run("an empty mark", func(t *testing.T) {
		raw, err := runtime.DefaultUnstructuredConverter.ToUnstructured(boundAgentProfile("empty-mark"))
		if err != nil {
			t.Fatal(err)
		}
		u := &unstructured.Unstructured{Object: raw}
		unstructured.RemoveNestedField(u.Object, "status")
		if err := unstructured.SetNestedField(u.Object, "", "spec", boundProfileMarkField); err != nil {
			t.Fatal(err)
		}
		if err := c.Create(ctx, u); err == nil || !apierrors.IsInvalid(err) || !strings.Contains(err.Error(), "Unsupported value") {
			t.Fatalf("an empty mark: create = %v, want refused as an unsupported value", err)
		}
	})
}
