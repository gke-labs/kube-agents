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
	"encoding/json"
	"testing"

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// rulesWritingConfigMap returns the rules that let their holder change the
// ConfigMap called name: a write verb, on configmaps in the core group, with
// no resourceNames or with this name among them. A wildcard counts wherever
// RBAC takes one.
func rulesWritingConfigMap(rules []rbacv1.PolicyRule, name string) []rbacv1.PolicyRule {
	has := func(list []string, want ...string) bool {
		for _, v := range list {
			for _, w := range want {
				if v == w {
					return true
				}
			}
		}
		return false
	}
	var out []rbacv1.PolicyRule
	for _, rule := range rules {
		if !has(rule.Verbs, "create", "update", "patch", "delete", "deletecollection", "*") {
			continue
		}
		if !has(rule.APIGroups, "", "*") || !has(rule.Resources, "configmaps", "*") {
			continue
		}
		if len(rule.ResourceNames) == 0 || has(rule.ResourceNames, name) {
			out = append(out, rule)
		}
	}
	return out
}

// TestRulesWritingConfigMapSeesAWrite: the check the two Role tests below
// stand on fails for each shape of grant that would let a pod write the
// table, and passes the grants the Roles really hold.
func TestRulesWritingConfigMapSeesAWrite(t *testing.T) {
	const table = "agent-schedule-destinations"
	for name, tc := range map[string]struct {
		rule  rbacv1.PolicyRule
		write bool
	}{
		"patch on the table by name": {rbacv1.PolicyRule{APIGroups: []string{""}, Resources: []string{"configmaps"}, ResourceNames: []string{table}, Verbs: []string{"get", "patch"}}, true},
		"update on every configmap":  {rbacv1.PolicyRule{APIGroups: []string{""}, Resources: []string{"configmaps"}, Verbs: []string{"update"}}, true},
		"delete on every resource":   {rbacv1.PolicyRule{APIGroups: []string{""}, Resources: []string{"*"}, Verbs: []string{"delete"}}, true},
		"every verb":                 {rbacv1.PolicyRule{APIGroups: []string{"*"}, Resources: []string{"configmaps"}, Verbs: []string{"*"}}, true},
		"create":                     {rbacv1.PolicyRule{APIGroups: []string{""}, Resources: []string{"configmaps"}, Verbs: []string{"create"}}, true},
		"patch on another configmap": {rbacv1.PolicyRule{APIGroups: []string{""}, Resources: []string{"configmaps"}, ResourceNames: []string{"agent-home-channel"}, Verbs: []string{"get", "patch"}}, false},
		"read on every configmap":    {rbacv1.PolicyRule{APIGroups: []string{""}, Resources: []string{"configmaps"}, Verbs: []string{"get", "list", "watch"}}, false},
		"write on leases":            {rbacv1.PolicyRule{APIGroups: []string{"coordination.k8s.io"}, Resources: []string{"leases"}, Verbs: []string{"update", "patch"}}, false},
		"write on another group":     {rbacv1.PolicyRule{APIGroups: []string{"apps"}, Resources: []string{"*"}, Verbs: []string{"*"}}, false},
	} {
		if got := len(rulesWritingConfigMap([]rbacv1.PolicyRule{tc.rule}, table)) == 1; got != tc.write {
			t.Errorf("%s: write = %v, want %v", name, got, tc.write)
		}
	}
}

// scheduleDestinationsAgents is one agent per chat shape the mount condition
// distinguishes, with whether the gateway holds a chat backend there.
func scheduleDestinationsAgents() map[string]struct {
	agent   *agentv1alpha1.PlatformAgent
	mounted bool
} {
	return map[string]struct {
		agent   *agentv1alpha1.PlatformAgent
		mounted bool
	}{
		"slack":                {slackTestAgent("next", true), true},
		"google chat":          {gchatTestAgent("next", true), true},
		"slack and chat":       {chatAndSlackTestAgent("next"), true},
		"teams on the gateway": {teamsBackendAgent(teamsBackendGateway), true},
		"teams on hermes":      {teamsBackendAgent(teamsBackendHermes), false},
		"slack disabled":       {slackTestAgent("next", false), false},
		"no chat":              {a2aTestAgent(), false},
	}
}

// TestScheduleDestinationsTableRendersEmpty: the table is one ConfigMap named
// after the agent, in its namespace, holding one key whose value is an empty
// JSON object, whatever chat the install has.
func TestScheduleDestinationsTableRendersEmpty(t *testing.T) {
	for name, tc := range scheduleDestinationsAgents() {
		cm := buildScheduleDestinations(tc.agent)
		if cm.Name != tc.agent.Name+"-schedule-destinations" || cm.Namespace != tc.agent.Namespace {
			t.Errorf("%s: table object = %s/%s", name, cm.Namespace, cm.Name)
		}
		if len(cm.Data) != 1 || len(cm.BinaryData) != 0 {
			t.Fatalf("%s: table data = %v, want the one key", name, cm.Data)
		}
		var doc map[string]map[string]string
		if err := json.Unmarshal([]byte(cm.Data["destinations.json"]), &doc); err != nil || doc == nil || len(doc) != 0 {
			t.Errorf("%s: destinations.json = %q (%v), want an empty JSON object", name, cm.Data["destinations.json"], err)
		}
	}
}

// TestScheduleDestinationsMountFollowsTheGatewaysChatBackends: the table is
// mounted exactly when the gateway holds a chat backend, Teams included,
// which the home-channel projection leaves out. Where it is mounted it is an
// Optional ConfigMap volume and a read-only directory mount with no subPath,
// in the gateway container and in the bridge sidecar, and in no other
// container of either pod: the agent container does not read the table.
func TestScheduleDestinationsMountFollowsTheGatewaysChatBackends(t *testing.T) {
	mountOf := func(c corev1.Container) *corev1.VolumeMount {
		for i := range c.VolumeMounts {
			if c.VolumeMounts[i].Name == scheduleDestinationsVolumeName {
				return &c.VolumeMounts[i]
			}
		}
		return nil
	}
	volumeOf := func(vs []corev1.Volume) *corev1.Volume {
		for i := range vs {
			if vs[i].Name == scheduleDestinationsVolumeName {
				return &vs[i]
			}
		}
		return nil
	}
	// check walks one pod: the volume, the mount in the container named
	// reader, and no mount in any other container, init containers included.
	check := func(t *testing.T, where string, agent *agentv1alpha1.PlatformAgent, spec corev1.PodSpec, reader, dir string, mounted bool) {
		t.Helper()
		v := volumeOf(spec.Volumes)
		if !mounted {
			if v != nil {
				t.Errorf("%s: the pod carries the table volume with no chat backend on the gateway", where)
			}
		} else if v == nil || v.ConfigMap == nil || v.ConfigMap.Name != scheduleDestinationsName(agent) ||
			v.ConfigMap.Optional == nil || !*v.ConfigMap.Optional ||
			v.ConfigMap.DefaultMode == nil || *v.ConfigMap.DefaultMode != 0444 || len(v.ConfigMap.Items) != 0 {
			t.Errorf("%s: table volume = %+v, want an Optional, world-readable ConfigMap volume of %s with every key", where, v, scheduleDestinationsName(agent))
		}
		found := false
		for _, c := range append(append([]corev1.Container{}, spec.InitContainers...), spec.Containers...) {
			m := mountOf(c)
			if c.Name != reader {
				if m != nil {
					t.Errorf("%s: container %s carries the table mount; only %s reads it", where, c.Name, reader)
				}
				continue
			}
			found = true
			if !mounted {
				if m != nil {
					t.Errorf("%s: %s carries the table mount with no chat backend on the gateway", where, reader)
				}
			} else if m == nil || m.MountPath != dir || !m.ReadOnly || m.SubPath != "" || m.SubPathExpr != "" {
				t.Errorf("%s: table mount in %s = %+v, want a read-only directory mount at %s with no subPath", where, reader, m, dir)
			}
		}
		if !found {
			t.Fatalf("%s: no container named %s", where, reader)
		}
	}
	for name, tc := range scheduleDestinationsAgents() {
		t.Run(name, func(t *testing.T) {
			if got := scheduleDestinationsMounted(tc.agent); got != tc.mounted {
				t.Fatalf("scheduleDestinationsMounted = %v, want %v", got, tc.mounted)
			}
			gw := buildA2AGatewayDeployment(tc.agent).Spec.Template.Spec
			check(t, "gateway pod", tc.agent, gw, gw.Containers[0].Name, "/etc/a2a/schedule-destinations", tc.mounted)
			pod := buildPodTemplateSpec(tc.agent, "h", "h", "h", "h", nil, renderOptions{})
			check(t, "agent pod", tc.agent, pod.Spec, a2aBridgeContainerName, "/etc/kube-agents/schedule-destinations", tc.mounted)
		})
	}

	// A CR with Teams and no backend named follows the operator's switch.
	unnamed := teamsTestAgent(true)
	t.Setenv(a2aTeamsBackendEnvVar, "false")
	if scheduleDestinationsMounted(unnamed) {
		t.Error("the table is mounted for a Teams the operator's switch keeps on Hermes")
	}
	t.Setenv(a2aTeamsBackendEnvVar, "")
	if !scheduleDestinationsMounted(unnamed) {
		t.Error("the table is not mounted for a Teams the gateway serves by default")
	}
}

// TestNoPodCanWriteTheScheduleDestinationsTable is the design's write-access
// test on the builders: neither the A2A gateway's Role nor the agent pod's
// (the leader Role, at one replica and above) holds a write verb that reaches
// the table, with any chat backend.
func TestNoPodCanWriteTheScheduleDestinationsTable(t *testing.T) {
	for name, tc := range scheduleDestinationsAgents() {
		table := scheduleDestinationsName(tc.agent)
		for role, rules := range map[string][]rbacv1.PolicyRule{
			"A2A gateway Role":            buildA2AGatewayRole(tc.agent).Rules,
			"agent leader Role":           buildPlatformLeaderRole(tc.agent).Rules,
			"agent leader Role, replicas": leaderRoleRules(3),
		} {
			if len(rules) == 0 {
				t.Fatalf("%s: the %s renders no rule, so this checks nothing", name, role)
			}
			if got := rulesWritingConfigMap(rules, table); len(got) != 0 {
				t.Errorf("%s: the %s may write %s: %+v", name, role, table, got)
			}
		}
	}
}

// TestPlatformAgentReconciler_Reconcile_ScheduleDestinationsTable: a
// reconcile writes the table empty and owned by the PlatformAgent, a hand
// edit of its document is rewritten on the next pass, and no Role or
// ClusterRole the reconcile bound to the gateway's or the agent pod's
// ServiceAccount can write it.
func TestPlatformAgentReconciler_Reconcile_ScheduleDestinationsTable(t *testing.T) {
	scheme := setupScheme()
	agent := slackTestAgent("next", true)
	agent.Name = "test-agent-destinations"
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ProjectID: "test-project", Location: "us-central1", ClusterName: "test-cluster",
	}
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(recordKeepingApply(agent)).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	ctx := context.Background()
	reconcile := func() {
		t.Helper()
		for i := 1; i <= 2; i++ {
			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatalf("Reconcile %d failed: %v", i, err)
			}
		}
	}
	key := types.NamespacedName{Name: agent.Name + "-schedule-destinations", Namespace: agent.Namespace}
	table := func() *corev1.ConfigMap {
		t.Helper()
		cm := &corev1.ConfigMap{}
		if err := cl.Get(ctx, key, cm); err != nil {
			t.Fatalf("get the table: %v", err)
		}
		return cm
	}

	reconcile()
	cm := table()
	if len(cm.Data) != 1 || cm.Data["destinations.json"] != "{}" {
		t.Fatalf("table data = %v, want destinations.json holding {}", cm.Data)
	}
	owner := metav1.GetControllerOf(cm)
	if owner == nil || owner.Kind != "PlatformAgent" || owner.Name != agent.Name {
		t.Fatalf("table owner = %+v, want the PlatformAgent, so the table is deleted with it", owner)
	}

	// A hand edit of the document is the operator's to undo.
	cm.Data["destinations.json"] = `{"compliance-audit":{"slack":"C0HAND"}}`
	if err := cl.Update(ctx, cm); err != nil {
		t.Fatal(err)
	}
	reconcile()
	if got := table().Data; len(got) != 1 || got["destinations.json"] != "{}" {
		t.Fatalf("table after a hand edit and a pass = %v, want the empty document back", got)
	}

	// Every binding the reconcile wrote for either pod's ServiceAccount,
	// followed to its Role or ClusterRole.
	bound := map[string]int{a2aGatewayName(agent): 0, gatewayServiceAccountName(agent): 0}
	follow := func(binding string, subjects []rbacv1.Subject, ref rbacv1.RoleRef, namespace string) {
		t.Helper()
		for _, s := range subjects {
			if s.Kind != rbacv1.ServiceAccountKind || s.Namespace != agent.Namespace {
				continue
			}
			if _, ours := bound[s.Name]; !ours {
				continue
			}
			var rules []rbacv1.PolicyRule
			if ref.Kind == "ClusterRole" {
				role := &rbacv1.ClusterRole{}
				if err := cl.Get(ctx, client.ObjectKey{Name: ref.Name}, role); err != nil {
					t.Fatalf("binding %s names ClusterRole %s: %v", binding, ref.Name, err)
				}
				rules = role.Rules
			} else {
				role := &rbacv1.Role{}
				if err := cl.Get(ctx, client.ObjectKey{Name: ref.Name, Namespace: namespace}, role); err != nil {
					t.Fatalf("binding %s names Role %s: %v", binding, ref.Name, err)
				}
				rules = role.Rules
			}
			bound[s.Name]++
			if got := rulesWritingConfigMap(rules, key.Name); len(got) != 0 {
				t.Errorf("ServiceAccount %s may write %s through %s %s: %+v", s.Name, key.Name, ref.Kind, ref.Name, got)
			}
		}
	}
	var roleBindings rbacv1.RoleBindingList
	if err := cl.List(ctx, &roleBindings); err != nil {
		t.Fatal(err)
	}
	for _, b := range roleBindings.Items {
		follow(b.Name, b.Subjects, b.RoleRef, b.Namespace)
	}
	var clusterRoleBindings rbacv1.ClusterRoleBindingList
	if err := cl.List(ctx, &clusterRoleBindings); err != nil {
		t.Fatal(err)
	}
	for _, b := range clusterRoleBindings.Items {
		follow(b.Name, b.Subjects, b.RoleRef, "")
	}
	for sa, n := range bound {
		if n == 0 {
			t.Errorf("the reconcile bound no Role to ServiceAccount %s, so this checked nothing for it", sa)
		}
	}
}

// TestADeclaredBridgeCanMountTheScheduleDestinationsTable: a CR that declares
// its own bridge sidecar gets no mount from the operator, which renders no
// bridge then, but the pod still carries the volume, so the declared bridge
// can mount the table by name, as it can the home-channel projection.
func TestADeclaredBridgeCanMountTheScheduleDestinationsTable(t *testing.T) {
	agent := slackTestAgent("next", true)
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{{
		Name: a2aBridgeContainerName, Image: "registry.example/declared-bridge:1",
	}}}
	pod := bridgeTestPod(agent)
	var found bool
	for _, v := range pod.Spec.Volumes {
		if v.Name == scheduleDestinationsVolumeName {
			found = v.ConfigMap != nil && v.ConfigMap.Name == agent.Name+"-schedule-destinations"
		}
	}
	if !found {
		t.Fatal("the pod of a declared bridge carries no schedule destinations volume to mount")
	}
	for _, c := range pod.Spec.Containers {
		for _, m := range c.VolumeMounts {
			if m.Name == scheduleDestinationsVolumeName {
				t.Errorf("container %s mounts the table; the operator renders no bridge to mount it on", c.Name)
			}
		}
	}
}
