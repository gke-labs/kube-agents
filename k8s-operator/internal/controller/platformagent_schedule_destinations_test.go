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
	"os"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/yaml"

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
		"teams on the gateway": {teamsBackendAgent(teamsTestBackendGateway), true},
		"teams, stored hermes": {teamsBackendAgent(teamsTestBackendHermes), true},
		"teams disabled":       {teamsTestAgent(false), false},
		"slack disabled":       {slackTestAgent("next", false), false},
		"no chat":              {a2aTestAgent(), false},
	}
}

// TestScheduleDestinationsTableRendersEmpty: the table is one ConfigMap named
// after the agent, in its namespace, holding one key whose value is an empty
// JSON object, whatever chat the install has.
func TestScheduleDestinationsTableRendersEmpty(t *testing.T) {
	for name, tc := range scheduleDestinationsAgents() {
		cm := buildScheduleDestinations(tc.agent, nil)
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

	// A CR with Teams and no backend named is on the gateway, and the retired
	// operator switch does not move it.
	unnamed := teamsTestAgent(true)
	if !scheduleDestinationsMounted(unnamed) {
		t.Error("the table is not mounted for a Teams the gateway serves by default")
	}
	t.Setenv(teamsTestRetiredSwitch, "false")
	if !scheduleDestinationsMounted(unnamed) {
		t.Error("the table is not mounted with the retired operator switch off")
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

	// A destination on the spec reaches the table through the reconcile,
	// for the built-in table the reconciler ships, whatever it renders now.
	r.BuiltinSchedules = func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return destinationsTestRows() }
	stored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, stored); err != nil {
		t.Fatal(err)
	}
	withDestinations(stored,
		agentv1alpha1.AgentScheduleDestination{Name: "compliance-audit", Slack: "C0AUDIT"},
		agentv1alpha1.AgentScheduleDestination{Name: "compliance-audit-canary", Slack: "C0CANARY"})
	if err := cl.Update(ctx, stored); err != nil {
		t.Fatal(err)
	}
	reconcile()
	if got, want := table().Data["destinations.json"], `{"compliance-audit":{"slack":"C0AUDIT"}}`; got != want {
		t.Fatalf("table after a destination is set = %s, want %s", got, want)
	}
	if err := cl.Get(ctx, req.NamespacedName, stored); err != nil {
		t.Fatal(err)
	}
	if cond := meta.FindStatusCondition(stored.Status.Conditions, builtinSchedulesConditionType); cond == nil ||
		cond.Reason != builtinSchedulesReasonDestinationNotHonoured || !strings.Contains(cond.Message, "compliance-audit-canary") {
		t.Fatalf("condition after a canary's destination is set = %+v", cond)
	}
	r.BuiltinSchedules = nil
	stored.Spec.Schedules = nil
	if err := cl.Update(ctx, stored); err != nil {
		t.Fatal(err)
	}
	reconcile()
	if got := table().Data["destinations.json"]; got != "{}" {
		t.Fatalf("table after the list is removed = %s, want the empty document", got)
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

// destinationsTestRows is a built-in table for the destination tests: a row
// that posts to chat, its canary, and a row whose spec delivers locally. The
// shipped table has canaries only, so a test brings its own posting row.
func destinationsTestRows() []builtinSchedule {
	return []builtinSchedule{
		builtinTestRow("compliance-audit", nil),
		builtinTestRow("compliance-audit-canary", func(row *builtinSchedule) { row.Canary = true }),
		builtinTestRow("quiet-audit", func(row *builtinSchedule) {
			row.Spec.Delivery.Mode = agentv1alpha1.AgentScheduleDeliveryLocal
		}),
	}
}

// withDestinations is agent with spec.schedules.destinations set.
func withDestinations(agent *agentv1alpha1.PlatformAgent, destinations ...agentv1alpha1.AgentScheduleDestination) *agentv1alpha1.PlatformAgent {
	if agent.Spec.Schedules == nil {
		agent.Spec.Schedules = &agentv1alpha1.PlatformAgentSchedulesSpec{}
	}
	agent.Spec.Schedules.Destinations = destinations
	return agent
}

// destinationsDocument is the table the operator writes for agent and rows,
// decoded.
func destinationsDocument(t *testing.T, agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule) map[string]map[string]string {
	t.Helper()
	var doc map[string]map[string]string
	raw := buildScheduleDestinations(agent, rows).Data[scheduleDestinationsKey]
	if err := json.Unmarshal([]byte(raw), &doc); err != nil || doc == nil {
		t.Fatalf("destinations.json = %q (%v), want a JSON object", raw, err)
	}
	return doc
}

// TestAHonouredDestinationIsWrittenToTheTable: an entry naming a built-in
// that posts to chat, for a platform the gateway serves, lands in the
// document under the schedule's name and the reader's platform key, and
// nothing is reported. The document's bytes are the same on every pass.
func TestAHonouredDestinationIsWrittenToTheTable(t *testing.T) {
	agent := withDestinations(chatAndSlackTestAgent("next"),
		agentv1alpha1.AgentScheduleDestination{Name: "compliance-audit", Slack: "C0AUDIT", GoogleChat: "spaces/AAAAaudit"})
	rows := destinationsTestRows()
	want := map[string]map[string]string{"compliance-audit": {"slack": "C0AUDIT", "googleChat": "spaces/AAAAaudit"}}
	if got := destinationsDocument(t, agent, rows); !reflect.DeepEqual(got, want) {
		t.Errorf("table = %v, want %v", got, want)
	}
	first := buildScheduleDestinations(agent, rows).Data[scheduleDestinationsKey]
	if again := buildScheduleDestinations(agent, rows).Data[scheduleDestinationsKey]; again != first {
		t.Errorf("the document changed between passes: %q then %q", first, again)
	}
	if _, problems := scheduleDestinations(agent, rows); problems.any() {
		t.Errorf("problems for an honoured entry = %+v", problems)
	}
	if cond := builtinSchedulesCondition(agent, rows, nil, nil, builtinScheduleNames(rows), scheduleDestinationProblems{}); cond != nil {
		t.Errorf("condition for an honoured entry = %+v", cond)
	}
}

// TestTheTableKeysAreTheEntrysFieldNames: the platform keys the operator
// writes are the JSON names of the entry's fields, which the readers'
// lib.ScheduleDestinationKey* constants also are.
func TestTheTableKeysAreTheEntrysFieldNames(t *testing.T) {
	raw, err := json.Marshal(agentv1alpha1.AgentScheduleDestination{Name: "n", Slack: "s", GoogleChat: "g", Teams: "t"})
	if err != nil {
		t.Fatal(err)
	}
	var fields map[string]string
	if err := json.Unmarshal(raw, &fields); err != nil {
		t.Fatal(err)
	}
	for key, want := range map[string]string{scheduleDestinationKeySlack: "s", scheduleDestinationKeyGchat: "g", scheduleDestinationKeyTeams: "t"} {
		if fields[key] != want {
			t.Errorf("entry field %q = %q, want %q", key, fields[key], want)
		}
	}
}

// TestADestinationNotHonouredIsLeftOutAndReported: each class of entry the
// operator does not honour stays out of the table and is named in its own
// part of the report, and an honoured entry beside it, on an install with
// Slack, is still written.
func TestADestinationNotHonouredIsLeftOutAndReported(t *testing.T) {
	good := agentv1alpha1.AgentScheduleDestination{Name: "compliance-audit", Slack: "C0AUDIT"}
	for name, tc := range map[string]struct {
		agent *agentv1alpha1.PlatformAgent
		entry agentv1alpha1.AgentScheduleDestination
		pick  func(scheduleDestinationProblems) []string
		want  string
		says  string
	}{
		"a name matching nothing": {slackTestAgent("next", true), agentv1alpha1.AgentScheduleDestination{Name: "complience-audit", Slack: "C0X"},
			func(p scheduleDestinationProblems) []string { return p.unknown }, "complience-audit", "naming no built-in schedule"},
		"a roster job id": {slackTestAgent("next", true), agentv1alpha1.AgentScheduleDestination{Name: imageCronJobIDs[0], Slack: "C0X"},
			func(p scheduleDestinationProblems) []string { return p.roster }, imageCronJobIDs[0], "cron roster"},
		"a canary": {slackTestAgent("next", true), agentv1alpha1.AgentScheduleDestination{Name: "compliance-audit-canary", Slack: "C0X"},
			func(p scheduleDestinationProblems) []string { return p.local }, "compliance-audit-canary", "delivers locally"},
		"a row delivering locally": {slackTestAgent("next", true), agentv1alpha1.AgentScheduleDestination{Name: "quiet-audit", Slack: "C0X"},
			func(p scheduleDestinationProblems) []string { return p.local }, "quiet-audit", "delivers locally"},
		"a platform not enabled": {slackTestAgent("next", true), agentv1alpha1.AgentScheduleDestination{Name: "quiet-audit-2", GoogleChat: "spaces/AAAA"},
			func(p scheduleDestinationProblems) []string { return p.unrouted }, "quiet-audit-2 (googleChat)", "does not serve here"},
		"teams not enabled": {teamsTestAgent(false), agentv1alpha1.AgentScheduleDestination{Name: "quiet-audit-2", Teams: "19:abc@thread.tacv2"},
			func(p scheduleDestinationProblems) []string { return p.unrouted }, "quiet-audit-2 (teams)", "does not serve here"},
		"a slack value that is no channel id": {slackTestAgent("next", true), agentv1alpha1.AgentScheduleDestination{Name: "quiet-audit-2", Slack: "#audits"},
			func(p scheduleDestinationProblems) []string { return p.malformed }, "quiet-audit-2 (slack)", "not a channel of their platform"},
		"a teams value with a thread suffix": {teamsBackendAgent(teamsTestBackendGateway), agentv1alpha1.AgentScheduleDestination{Name: "quiet-audit-2", Teams: "19:abc@thread.tacv2;messageid=17"},
			func(p scheduleDestinationProblems) []string { return p.malformed }, "quiet-audit-2 (teams)", "not a channel of their platform"},
		"a chat value that is no space": {gchatTestAgent("next", true), agentv1alpha1.AgentScheduleDestination{Name: "quiet-audit-2", GoogleChat: "spaces/AAAA/messages/1"},
			func(p scheduleDestinationProblems) []string { return p.malformed }, "quiet-audit-2 (googleChat)", "not a channel of their platform"},
	} {
		t.Run(name, func(t *testing.T) {
			table := append(destinationsTestRows(), builtinTestRow("quiet-audit-2", nil))
			// The entry beside it is a Slack one, so it is there only where
			// the gateway serves Slack.
			goodHonoured := a2aSlackNotifyArmed(tc.agent)
			agent := withDestinations(tc.agent, tc.entry)
			if goodHonoured {
				withDestinations(agent, tc.entry, good)
			}
			doc := destinationsDocument(t, agent, table)
			if _, written := doc[tc.entry.Name]; written {
				t.Errorf("table holds the entry: %v", doc)
			}
			if _, written := doc[good.Name]; written != goodHonoured {
				t.Errorf("the entry beside it: written = %v, want %v (%v)", written, goodHonoured, doc)
			}
			_, problems := scheduleDestinations(agent, table)
			if got := tc.pick(problems); len(got) != 1 || got[0] != tc.want {
				t.Errorf("reported = %v (all: %+v), want [%s]", got, problems, tc.want)
			}
			cond := builtinSchedulesCondition(agent, table, nil, nil, builtinScheduleNames(table), problems)
			if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != builtinSchedulesReasonDestinationNotHonoured ||
				!strings.Contains(cond.Message, tc.want) || !strings.Contains(cond.Message, tc.says) || !strings.Contains(cond.Message, "home channel") {
				t.Errorf("condition = %+v", cond)
			}
		})
	}
}

// TestADestinationKeepsThePlatformsTheGatewayServes: an entry naming two
// platforms where the gateway serves one is written with that one key, and
// the other is reported.
func TestADestinationKeepsThePlatformsTheGatewayServes(t *testing.T) {
	agent := withDestinations(slackTestAgent("next", true),
		agentv1alpha1.AgentScheduleDestination{Name: "compliance-audit", Slack: "C0AUDIT", GoogleChat: "spaces/AAAAaudit"})
	rows := destinationsTestRows()
	want := map[string]map[string]string{"compliance-audit": {"slack": "C0AUDIT"}}
	if got := destinationsDocument(t, agent, rows); !reflect.DeepEqual(got, want) {
		t.Errorf("table = %v, want %v", got, want)
	}
	_, problems := scheduleDestinations(agent, rows)
	if !reflect.DeepEqual(problems, scheduleDestinationProblems{unrouted: []string{"compliance-audit (googleChat)"}}) {
		t.Errorf("problems = %+v", problems)
	}
}

// TestAShippedBuiltinTakesADestinationOnlyWhereItPostsToChat: over the
// table the operator ships, an entry for a canary or a row that delivers
// locally is reported and left out, and an entry for any other row is
// written. Today every shipped row is a canary, so the table stays empty on
// a stock install; the test holds either way.
func TestAShippedBuiltinTakesADestinationOnlyWhereItPostsToChat(t *testing.T) {
	agent := slackTestAgent("next", true)
	shipped := builtinSchedules(agent)
	if len(shipped) == 0 {
		t.Fatal("the shipped table is empty")
	}
	var entries []agentv1alpha1.AgentScheduleDestination
	posts := map[string]bool{}
	for _, row := range shipped {
		entries = append(entries, agentv1alpha1.AgentScheduleDestination{Name: row.Name, Slack: "C0AUDIT"})
		posts[row.Name] = !row.Canary && row.Spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal
	}
	withDestinations(agent, entries...)
	doc := destinationsDocument(t, agent, shipped)
	_, problems := scheduleDestinations(agent, shipped)
	for name, want := range posts {
		if _, written := doc[name]; written != want {
			t.Errorf("%s: written to the table = %v, want %v", name, written, want)
		}
		if reported := slices.Contains(problems.local, name); reported == want {
			t.Errorf("%s: reported as delivering locally = %v, want %v", name, reported, !want)
		}
	}
}

// TestADestinationProblemIsTheLeastSeriousReason: beside an override naming
// nothing the reason is the override's, and the message carries both.
func TestADestinationProblemIsTheLeastSeriousReason(t *testing.T) {
	agent := withDestinations(builtinTestAgent(agentv1alpha1.AgentScheduleOverride{Name: "onbording", Suspend: true}),
		agentv1alpha1.AgentScheduleDestination{Name: "complience-audit", Slack: "C0X"})
	_, problems := scheduleDestinations(agent, nil)
	cond := builtinSchedulesCondition(agent, nil, nil, nil, nil, problems)
	if cond == nil || cond.Reason != builtinSchedulesReasonOverrideUnknown ||
		!strings.Contains(cond.Message, "onbording") || !strings.Contains(cond.Message, "complience-audit") {
		t.Fatalf("condition = %+v", cond)
	}
}

// TestTheReconcilerReportsADestinationWithSchedulesUnreadable: the report is
// from the PlatformAgent's spec alone, so a pass that can read no schedule
// still makes it.
func TestTheReconcilerReportsADestinationWithSchedulesUnreadable(t *testing.T) {
	agent := withDestinations(builtinTestAgent(), agentv1alpha1.AgentScheduleDestination{Name: "complience-audit", Slack: "C0X"})
	g := newBuiltinRig(t, agent, destinationsTestRows())
	g.r.schedulesUnreadable = true
	cond, _ := g.pass(t)
	if cond == nil || cond.Reason != builtinSchedulesReasonDestinationNotHonoured || !strings.Contains(cond.Message, "complience-audit") {
		t.Fatalf("condition with schedules unreadable = %+v", cond)
	}
	g.r.schedulesUnreadable = false
	cond, _ = g.pass(t)
	if cond == nil || cond.Reason != builtinSchedulesReasonDestinationNotHonoured || !strings.Contains(cond.Message, "complience-audit") {
		t.Fatalf("condition on a full pass = %+v", cond)
	}
}

// destinationsSchema is the schema of one spec.schedules.destinations entry
// and of the list, from the generated CRD, the file the API server enforces.
func destinationsSchema(t *testing.T) (list, entry map[string]any) {
	t.Helper()
	raw, err := os.ReadFile("../../config/crd/bases/kubeagents.x-k8s.io_platformagents.yaml")
	if err != nil {
		t.Fatal(err)
	}
	var crd map[string]any
	if err := yaml.Unmarshal(raw, &crd); err != nil {
		t.Fatal(err)
	}
	node := crd["spec"].(map[string]any)["versions"].([]any)[0]
	for _, key := range []string{"schema", "openAPIV3Schema", "properties", "spec", "properties", "schedules", "properties", "destinations"} {
		next, ok := node.(map[string]any)[key]
		if !ok {
			t.Fatalf("the CRD has no %q on the way to spec.schedules.destinations", key)
		}
		node = next
	}
	list = node.(map[string]any)
	return list, list["items"].(map[string]any)
}

// TestTheCRDHoldsADestinationToTheListsRules: the list is a map keyed on
// name with the overrides' cap, an entry needs a name and one platform, and a
// Teams value with a thread suffix is refused by a rule of its own.
func TestTheCRDHoldsADestinationToTheListsRules(t *testing.T) {
	list, entry := destinationsSchema(t)
	if list["x-kubernetes-list-type"] != "map" || !reflect.DeepEqual(list["x-kubernetes-list-map-keys"], []any{"name"}) {
		t.Errorf("list type = %v keyed on %v, want a map keyed on name", list["x-kubernetes-list-type"], list["x-kubernetes-list-map-keys"])
	}
	if got, _ := list["maxItems"].(float64); got != 64 {
		t.Errorf("maxItems = %v, want 64", list["maxItems"])
	}
	if !reflect.DeepEqual(entry["required"], []any{"name"}) {
		t.Errorf("required = %v, want name alone", entry["required"])
	}
	rules := func(node map[string]any) string {
		var out []string
		for _, rule := range node["x-kubernetes-validations"].([]any) {
			out = append(out, rule.(map[string]any)["rule"].(string))
		}
		return strings.Join(out, "\n")
	}
	if got := rules(entry); got != "has(self.slack) || has(self.googleChat) || has(self.teams)" {
		t.Errorf("entry rules = %q, want the at-least-one-platform rule", got)
	}
	teams := entry["properties"].(map[string]any)["teams"].(map[string]any)
	if got := rules(teams); got != "!self.lowerAscii().contains(';messageid=')" {
		t.Errorf("teams rules = %q, want the thread-suffix rule", got)
	}
}

// TestTheOperatorPassesEveryDestinationTheCRDAdmits: for each platform, a
// value the CRD's pattern and length admit is one the operator's own check
// passes, so an entry the API server took is never reported as malformed.
// That holds for a value with no whitespace outside ASCII: the CRD's \s is
// ASCII alone and the operator's check is Unicode's, so a value carrying,
// say, a no-break space passes the API server and is reported, which the
// last lines here hold. The CRD also bounds the length, which the operator's
// check leaves to the gateway, so the other direction is not held; the
// values the CRD refuses are here to show the pattern refuses something. The
// Teams thread suffix is the CRD's CEL rule, applied here as the rule reads.
func TestTheOperatorPassesEveryDestinationTheCRDAdmits(t *testing.T) {
	_, entry := destinationsSchema(t)
	props := entry["properties"].(map[string]any)
	long := func(prefix string, n int) string { return prefix + strings.Repeat("A", n-len(prefix)) }
	for _, tc := range []struct {
		field  string
		shaped func(string) string
		extra  func(string) bool
		values []string
	}{
		{"slack", slackChannelID, nil, []string{
			"C0123ABCD", "G0123ABCD", "C01", long("C", 32),
			"", "C0", "D0123ABCD", "#audits", "c0123abcd", "C0123abcd", " C0123ABCD", "C0123 ABCD", long("C", 33),
		}},
		{"googleChat", gchatSpaceName, nil, []string{
			"spaces/AAAAexample", "spaces/a", long("spaces/", 64),
			"", "spaces/", "spaces/AAAA/messages/1", "space/AAAA", "AAAA", "spaces/AA AA", " spaces/AAAA", long("spaces/", 65),
		}},
		{"teams", teamsConversationID, func(s string) bool { return !strings.Contains(strings.ToLower(s), ";messageid=") }, []string{
			"19:0123abcd@thread.tacv2", "a:1abcDEF", "19:meeting_abc@thread.v2", long("19:", 255),
			"", "19:", "a:", "28:bot", "19:abc@thread.tacv2;messageid=17", "19:abc@thread.tacv2;MessageID=17",
			"19:abc def", "19:abc/def", "19:abc?x", "19:abc#x", "19:abc%20", "19:abc\\def", " 19:abc", long("19:", 256),
		}},
	} {
		prop := props[tc.field].(map[string]any)
		pattern, _ := prop["pattern"].(string)
		maxLength, _ := prop["maxLength"].(float64)
		if pattern == "" || maxLength == 0 {
			t.Fatalf("%s has pattern %q and maxLength %v in the CRD, want both", tc.field, pattern, prop["maxLength"])
		}
		re := regexp.MustCompile(pattern)
		admitted := 0
		for _, value := range tc.values {
			crd := value != "" && re.MatchString(value) && len([]rune(value)) <= int(maxLength) && (tc.extra == nil || tc.extra(value))
			// The operator's check trims, and reports a value it had to
			// change; an empty value is an unset key, not a refusal.
			operator := value != "" && tc.shaped(value) == value
			if crd && !operator {
				t.Errorf("%s %q: the CRD admits it and the operator reports it as malformed", tc.field, value)
			}
			if crd {
				admitted++
			}
		}
		if admitted == 0 || admitted == len(tc.values) {
			t.Errorf("%s: %d of %d values admitted, want some of each", tc.field, admitted, len(tc.values))
		}
	}
	// The known gap, in the safe direction: left out and reported.
	const noBreakSpace = "\u00a0"
	agent := withDestinations(teamsBackendAgent(teamsTestBackendGateway),
		agentv1alpha1.AgentScheduleDestination{Name: "compliance-audit", Teams: "19:abc" + noBreakSpace + "def"})
	if !regexp.MustCompile(props["teams"].(map[string]any)["pattern"].(string)).MatchString(agent.Spec.Schedules.Destinations[0].Teams) {
		t.Fatal("the CRD's Teams pattern refuses a no-break space; the gap this holds is closed, so drop these lines")
	}
	table, problems := scheduleDestinations(agent, destinationsTestRows())
	if len(table) != 0 || !reflect.DeepEqual(problems.malformed, []string{"compliance-audit (teams)"}) {
		t.Errorf("a Teams value with a no-break space: table = %v, problems = %+v, want it left out and reported", table, problems)
	}
}
