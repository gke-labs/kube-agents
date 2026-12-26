package controller

import (
	"context"
	"fmt"
	"reflect"
	"slices"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/types"
)

// bindingTemplateChanges is, per proxy Deployment, the pod-template variables
// binding one more AgentProfile changes, on an install that already has one
// bound. A change to a Deployment's pod template rolls it, and a roll drops the
// proxy's in-flight requests (#8155), so this list is every roll a binding
// causes. Nothing else in either template may follow a binding: not an
// argument, a volume, an annotation or another variable.
//
// The identity map is in a Secret the proxies mount and re-read
// (profile_identities_secret.go), the broker admits the profile audience from
// the map's keys, and the operator confirms each replica's loaded map from its
// report (proxy_profile_confirm.go), so a binding changes neither template.
// Only a proxy in rollout fallback renders the map's hash, and rolls on a
// binding (bindingTemplateChangesInFallback).
var bindingTemplateChanges = map[string][]string{
	"kube-proxy":        nil,
	"credential broker": nil,
}

// bindingTemplateChangesInFallback is bindingTemplateChanges for proxies the
// operator can't read (no operator namespace, so no peer on their metrics
// ports): each is in rollout fallback, and the map's hash rolls it.
var bindingTemplateChangesInFallback = map[string][]string{
	"kube-proxy":        {credentialProxyProfileIdentitiesSHA256EnvVar},
	"credential broker": {credentialProxyProfileIdentitiesSHA256EnvVar},
}

// bindingTemplateAnnotations are the pod-template annotations that follow
// from the variables above rather than from the binding itself: the broker's
// hash of its own template (credentialProxyTemplateHashAnnotation), which
// changes whenever anything else in the template does.
var bindingTemplateAnnotations = map[string][]string{
	"credential broker": {credentialProxyTemplateHashAnnotation},
}

// Through the whole reconcile: with one AgentProfile bound and settled, binding
// a second changes kube-proxy's and the broker's pod templates in exactly the
// variables bindingTemplateChanges lists, which is none, and in nothing else.
// Where the operator can't read the proxies, each falls back to its rollout
// and changes in bindingTemplateChangesInFallback's.
func TestBindingAnotherProfileChangesOnlyTheListedProxyTemplateVariables(t *testing.T) {
	for name, tc := range map[string]struct {
		operatorNamespace string
		changes           map[string][]string
	}{
		"confirmed from the replicas": {operatorNamespace: "kubeagents-system", changes: bindingTemplateChanges},
		"in rollout fallback":         {changes: bindingTemplateChangesInFallback},
	} {
		t.Run(name, func(t *testing.T) {
			testBindingChangesOnly(t, tc.operatorNamespace, tc.changes)
		})
	}
}

func testBindingChangesOnly(t *testing.T, operatorNamespace string, changes map[string][]string) {
	agent := a2aTestAgent()
	first := testAgentProfile(agent.Namespace, "auditor")
	r, cl, req := a2aGateTestReconciler(t, agent, profileNamespaceObject(agent), &first)
	r.OperatorNamespace = operatorNamespace
	ctx := context.Background()
	settle := func() {
		t.Helper()
		for i := range 3 {
			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatalf("Reconcile %d: %v", i+1, err)
			}
		}
	}
	templates := func() map[string]corev1.PodTemplateSpec {
		t.Helper()
		broker := &appsv1.Deployment{}
		if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: credentialProxyName(agent)}, broker); err != nil {
			t.Fatalf("the broker's Deployment: %v", err)
		}
		return map[string]corev1.PodTemplateSpec{
			"kube-proxy":        *appliedKubeProxyDeployment(t, cl, agent).Spec.Template.DeepCopy(),
			"credential broker": *broker.Spec.Template.DeepCopy(),
		}
	}

	settle()
	before := templates()
	for name, template := range before {
		if _, ok := brokerEnvValue(template.Spec.Containers[0].Env, credentialProxyProfileIdentitiesFileEnvVar); !ok {
			t.Fatalf("the %s renders no identity map for the first bound profile, so this test compares nothing", name)
		}
	}

	second := testAgentProfile(agent.Namespace, "fixer")
	if err := cl.Create(ctx, &second); err != nil {
		t.Fatalf("binding a second AgentProfile: %v", err)
	}
	settle()
	after := templates()

	for name, listed := range changes {
		was, now := before[name], after[name]
		for _, env := range listed {
			if bindingEnvValues(was, env) == bindingEnvValues(now, env) {
				t.Errorf("binding a profile leaves the %s's %s as it was; if it no longer changes, take it off the list", name, env)
			}
		}
		derived := bindingTemplateAnnotations[name]
		strippedWas, strippedNow := withoutBindingChanges(was, listed, derived), withoutBindingChanges(now, listed, derived)
		if mustJSON(t, strippedWas) == mustJSON(t, strippedNow) {
			continue
		}
		for _, field := range bindingTemplateDiff(strippedWas, strippedNow) {
			t.Errorf("binding a profile changes the %s's pod template in %s, which is not on the list", name, field)
		}
	}
}

// bindingEnvValues is every value env has in template's containers, joined, so a
// variable that appears, goes or changes in any container reads differently.
func bindingEnvValues(template corev1.PodTemplateSpec, env string) string {
	var out string
	for _, c := range template.Spec.Containers {
		for _, e := range c.Env {
			if e.Name == env {
				out += fmt.Sprintf("%s=%q%v;", c.Name, e.Value, e.ValueFrom)
			}
		}
	}
	return out
}

// withoutBindingChanges is template with the named variables dropped from every container
// and the named annotations dropped from its metadata.
func withoutBindingChanges(template corev1.PodTemplateSpec, names, annotations []string) corev1.PodTemplateSpec {
	out := *template.DeepCopy()
	for _, key := range annotations {
		delete(out.Annotations, key)
	}
	for i := range out.Spec.Containers {
		out.Spec.Containers[i].Env = slices.DeleteFunc(out.Spec.Containers[i].Env, func(e corev1.EnvVar) bool {
			return slices.Contains(names, e.Name)
		})
	}
	return out
}

// bindingTemplateDiff names what differs between two pod templates: each
// container variable and each annotation by name, and anything else as "the
// rest of the template", so a failure says what moved without printing both.
func bindingTemplateDiff(was, now corev1.PodTemplateSpec) []string {
	var out []string
	for key, value := range was.Annotations {
		if now.Annotations[key] != value {
			out = append(out, "annotation "+key)
		}
	}
	for key := range now.Annotations {
		if _, ok := was.Annotations[key]; !ok {
			out = append(out, "annotation "+key)
		}
	}
	names := map[string]bool{}
	for _, tpl := range []corev1.PodTemplateSpec{was, now} {
		for _, c := range tpl.Spec.Containers {
			for _, e := range c.Env {
				names[e.Name] = true
			}
		}
	}
	for name := range names {
		if bindingEnvValues(was, name) != bindingEnvValues(now, name) {
			out = append(out, "variable "+name)
		}
	}
	rest := func(tpl corev1.PodTemplateSpec) corev1.PodTemplateSpec {
		tpl = *tpl.DeepCopy()
		tpl.Annotations = nil
		for i := range tpl.Spec.Containers {
			tpl.Spec.Containers[i].Env = nil
		}
		return tpl
	}
	if !reflect.DeepEqual(rest(was), rest(now)) {
		out = append(out, "the rest of the template (args, volumes, mounts, labels, ...)")
	}
	slices.Sort(out)
	return out
}
