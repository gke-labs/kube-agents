package controller

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// helpersUnattendedRefusal is the message of the AgentProfile rule that holds
// the chart's helper profiles to scriptsOnly when they list unattended.
const helpersUnattendedRefusal = "may list the unattended tier only with spec.scriptsOnly set"

func helpersProfile(ns, name string, scriptsOnly bool, tiers ...string) *agentv1alpha1.AgentProfile {
	p := testAgentProfile(ns, name, func(p *agentv1alpha1.AgentProfile) {
		p.Spec.AllowedTiers = tiers
		p.Spec.ScriptsOnly = scriptsOnly
	})
	p.ResourceVersion, p.Generation, p.UID = "", 0, ""
	return &p
}

// The rule runs on the generated CRD's root object, where it reads
// metadata.name: these cases hold that it does, against the CRD the chart
// ships, not a hand-written one.
func TestTheAgentProfileCRDHoldsTheHelperProfilesToScriptsOnlyForUnattended(t *testing.T) {
	c, _ := startEnvtest(t)
	ctx := context.Background()
	const ns = "agentprofile-helpers-unattended"
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}}); err != nil {
		t.Fatal(err)
	}
	read, unattended := agentv1alpha1.AgentProfileTierRead, agentv1alpha1.AgentProfileTierUnattended
	cases := []struct {
		name        string
		profile     string
		scriptsOnly bool
		tiers       []string
		refused     bool
	}{
		{"helpers-cluster with unattended and no scriptsOnly is refused", "helpers-cluster", false, []string{read, unattended}, true},
		{"helpers-cluster with unattended alone and no scriptsOnly is refused", "helpers-cluster", false, []string{unattended}, true},
		{"helpers-cluster with unattended and scriptsOnly is admitted", "helpers-cluster", true, []string{read, unattended}, false},
		{"helpers-cluster at read with no scriptsOnly is admitted", "helpers-cluster", false, []string{read}, false},
		// The rule reads allowedTiers' four items by index: unattended in
		// each place.
		{"helpers-cluster with unattended third and no scriptsOnly is refused", "helpers-cluster", false, []string{read, "oncall", unattended}, true},
		{"helpers-cluster with unattended fourth and no scriptsOnly is refused", "helpers-cluster", false, []string{read, "oncall", "write", unattended}, true},
		{"helpers-cluster with four tiers and no unattended is admitted", "helpers-cluster", false, []string{read, "oncall", "write", "audit"}, false},
		{"helpers with unattended and no scriptsOnly is refused", "helpers", false, []string{unattended}, true},
		{"helpers with unattended and scriptsOnly is admitted", "helpers", true, []string{unattended}, false},
		{"fleet-audit with unattended and no scriptsOnly is untouched", "fleet-audit", false, []string{read, unattended}, false},
		{"cluster with unattended and no scriptsOnly is untouched", "cluster", false, []string{read, unattended}, false},
		{"a name that only starts with helpers is untouched", "helpers-clusters", false, []string{read, unattended}, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			p := helpersProfile(ns, tc.profile, tc.scriptsOnly, tc.tiers...)
			err := c.Create(ctx, p)
			if tc.refused {
				if err == nil {
					_ = c.Delete(ctx, p)
				}
				if err == nil || !strings.Contains(err.Error(), helpersUnattendedRefusal) {
					t.Fatalf("create = %v, want the helpers unattended refusal", err)
				}
				return
			}
			if err != nil {
				t.Fatalf("create: %v", err)
			}
			if err := c.Delete(ctx, p); err != nil {
				t.Fatalf("delete: %v", err)
			}
		})
	}

	// An admitted helpers-cluster can't drop scriptsOnly while it lists
	// unattended, nor take on unattended without it.
	p := helpersProfile(ns, "helpers-cluster", true, read, unattended)
	if err := c.Create(ctx, p); err != nil {
		t.Fatal(err)
	}
	p.Spec.ScriptsOnly = false
	if err := c.Update(ctx, p); err == nil || !strings.Contains(err.Error(), helpersUnattendedRefusal) {
		t.Errorf("dropping scriptsOnly from helpers-cluster with unattended = %v, want refused", err)
	}
	q := helpersProfile(ns, "helpers", false, read)
	if err := c.Create(ctx, q); err != nil {
		t.Fatal(err)
	}
	q.Spec.AllowedTiers = []string{read, unattended}
	if err := c.Update(ctx, q); err == nil || !strings.Contains(err.Error(), helpersUnattendedRefusal) {
		t.Errorf("helpers taking on unattended without scriptsOnly = %v, want refused", err)
	}

	// scriptsOnly present and false is no more enough than absent. The
	// typed client omits a false scriptsOnly, so these send it as raw JSON.
	// Its own namespace, as one already holds an admitted helpers-cluster.
	const rawNS = "agentprofile-helpers-unattended-raw"
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: rawNS}}); err != nil {
		t.Fatal(err)
	}
	raw := helpersProfile(rawNS, "helpers-cluster", false, read, unattended)
	obj, err := runtime.DefaultUnstructuredConverter.ToUnstructured(raw)
	if err != nil {
		t.Fatal(err)
	}
	u := &unstructured.Unstructured{Object: obj}
	u.SetGroupVersionKind(agentv1alpha1.GroupVersion.WithKind("AgentProfile"))
	if err := unstructured.SetNestedField(u.Object, false, "spec", "scriptsOnly"); err != nil {
		t.Fatal(err)
	}
	if err := c.Create(ctx, u); err == nil || !strings.Contains(err.Error(), helpersUnattendedRefusal) {
		t.Errorf("helpers-cluster with unattended and scriptsOnly: false sent as JSON = %v, want refused", err)
	}
	if err := c.Patch(ctx, p, client.RawPatch(types.MergePatchType, []byte(`{"spec":{"scriptsOnly":false}}`))); err == nil || !strings.Contains(err.Error(), helpersUnattendedRefusal) {
		t.Errorf("a merge patch setting scriptsOnly: false on helpers-cluster with unattended = %v, want refused", err)
	}
}

// agentProfileCRDWithoutHelpersRule is this release's AgentProfile CRD less
// the helpers unattended rule: what an install before it served.
func agentProfileCRDWithoutHelpersRule(t *testing.T) (old []byte, full map[string]any) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(envtestCRDDir, agentProfileCRDFile))
	if err != nil {
		t.Fatalf("reading the CRD: %v", err)
	}
	if err := yaml.Unmarshal(raw, &full); err != nil {
		t.Fatalf("parsing the CRD: %v", err)
	}
	var doc map[string]any
	if err := yaml.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("parsing the CRD: %v", err)
	}
	dropped := 0
	for _, version := range doc["spec"].(map[string]any)["versions"].([]any) {
		root := version.(map[string]any)["schema"].(map[string]any)["openAPIV3Schema"].(map[string]any)
		var kept []any
		for _, r := range root["x-kubernetes-validations"].([]any) {
			if strings.Contains(r.(map[string]any)["message"].(string), helpersUnattendedRefusal) {
				dropped++
				continue
			}
			kept = append(kept, r)
		}
		root["x-kubernetes-validations"] = kept
	}
	if dropped == 0 {
		t.Fatal("the CRD has no helpers unattended rule to drop; the fixture would not be an upgrade")
	}
	old, err = yaml.Marshal(doc)
	if err != nil {
		t.Fatalf("serialising the old CRD: %v", err)
	}
	return old, full
}

// An earlier chart's helpers profile listed unattended with no scriptsOnly.
// The rule ratchets, so after the CRD upgrade that profile still takes its
// status, spec and finalizer writes and can be deleted, rather than hanging
// on its next write until the chart's apply sets scriptsOnly. Anything new is
// still held to the rule.
func TestAHelpersProfileFromBeforeTheRuleSurvivesTheCRDUpgrade(t *testing.T) {
	old, full := agentProfileCRDWithoutHelpersRule(t)
	crdDir := t.TempDir()
	if err := os.WriteFile(filepath.Join(crdDir, agentProfileCRDFile), old, 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, scheme := startEnvtestConfigWithCRDs(t, crdDir)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const ns = "agentprofile-helpers-upgrade"
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}}); err != nil {
		t.Fatal(err)
	}
	unattended := agentv1alpha1.AgentProfileTierUnattended
	for _, name := range []string{"helpers", "helpers-cluster"} {
		before := helpersProfile(ns, name, false, unattended)
		before.Finalizers = []string{agentProfileFinalizer}
		if err := c.Create(ctx, before); err != nil {
			t.Fatalf("creating %s under the old CRD: %v", name, err)
		}
	}

	live := &unstructured.Unstructured{}
	live.SetGroupVersionKind(schema.GroupVersionKind{Group: "apiextensions.k8s.io", Version: "v1", Kind: "CustomResourceDefinition"})
	if err := c.Get(ctx, client.ObjectKey{Name: agentProfileCRDName}, live); err != nil {
		t.Fatalf("reading the served CRD: %v", err)
	}
	live.Object["spec"] = full["spec"]
	if err := c.Update(ctx, live); err != nil {
		t.Fatalf("upgrading the CRD: %v", err)
	}

	// The rule is in force once a fresh helpers-cluster in a probe namespace
	// is refused; one admitted before that is left in its own namespace.
	deadline := time.Now().Add(crdSettleTimeout)
	for i := 0; ; i++ {
		probeNS := fmt.Sprintf("helpers-probe-%03d", i)
		if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: probeNS}}); err != nil {
			t.Fatal(err)
		}
		err := c.Create(ctx, helpersProfile(probeNS, "helpers-cluster", false, unattended))
		if err != nil && strings.Contains(err.Error(), helpersUnattendedRefusal) {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("the upgraded CRD never refused helpers-cluster with unattended and no scriptsOnly: %v", err)
		}
		time.Sleep(200 * time.Millisecond)
	}

	get := func(name string) *agentv1alpha1.AgentProfile {
		t.Helper()
		var p agentv1alpha1.AgentProfile
		if err := c.Get(ctx, client.ObjectKey{Namespace: ns, Name: name}, &p); err != nil {
			t.Fatalf("get %s: %v", name, err)
		}
		return &p
	}
	p := get("helpers")
	p.Status.AgentRef = "after-upgrade"
	if err := c.Status().Update(ctx, p); err != nil {
		t.Errorf("status write on the old helpers profile: %v", err)
	}
	p = get("helpers")
	p.Spec.Description = "edited after the upgrade"
	if err := c.Update(ctx, p); err != nil {
		t.Errorf("spec update on the old helpers profile: %v", err)
	}
	// The old helpers-cluster, still without scriptsOnly, can be deleted:
	// its finalizer removal goes through.
	if err := c.Delete(ctx, get("helpers-cluster")); err != nil {
		t.Errorf("delete of the old helpers-cluster: %v", err)
	}
	p = get("helpers-cluster")
	p.Finalizers = nil
	if err := c.Update(ctx, p); err != nil {
		t.Errorf("finalizer removal on the old helpers-cluster: %v", err)
	}
	var gone agentv1alpha1.AgentProfile
	if err := c.Get(ctx, client.ObjectKey{Namespace: ns, Name: "helpers-cluster"}, &gone); err == nil {
		t.Errorf("the old helpers-cluster is still there (finalizers %v, deleting %v)", gone.Finalizers, gone.DeletionTimestamp)
	}
	// The chart's next apply sets scriptsOnly on helpers; after it, dropping
	// it again newly breaks the rule and is refused.
	p = get("helpers")
	p.Spec.ScriptsOnly = true
	if err := c.Update(ctx, p); err != nil {
		t.Fatalf("setting scriptsOnly on the old helpers profile: %v", err)
	}
	p = get("helpers")
	p.Spec.ScriptsOnly = false
	if err := c.Update(ctx, p); err == nil || !strings.Contains(err.Error(), helpersUnattendedRefusal) {
		t.Errorf("dropping scriptsOnly again = %v, want refused", err)
	}
}
