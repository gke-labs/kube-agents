package controller

import (
	"slices"
	"testing"

	rbacv1 "k8s.io/api/rbac/v1"
)

func TestRoomPVCEnvAndRoleComeFromOperatorEnvironment(t *testing.T) {
	agent := a2aTestAgent()

	t.Setenv(a2aRoomPVCSizeEnvVar, "")
	if got := buildA2AGatewayRole(agent); hasPVCRule(got.Rules) {
		t.Fatalf("buildA2AGatewayRole unexpectedly granted PVC rule when %s is unset", a2aRoomPVCSizeEnvVar)
	}
	dep := buildA2AGatewayDeployment(agent)
	for _, e := range dep.Spec.Template.Spec.Containers[0].Env {
		if e.Name == a2aRoomPVCSizeEnvVar {
			t.Fatalf("gateway env unexpectedly set %s=%q when unset in operator", a2aRoomPVCSizeEnvVar, e.Value)
		}
	}

	for _, bad := range []string{"1GB", "0", "-1Gi", "false"} {
		t.Setenv(a2aRoomPVCSizeEnvVar, bad)
		if got := buildA2AGatewayRole(agent); hasPVCRule(got.Rules) {
			t.Fatalf("buildA2AGatewayRole unexpectedly granted PVC rule when %s=%q", a2aRoomPVCSizeEnvVar, bad)
		}
		badDep := buildA2AGatewayDeployment(agent)
		for _, e := range badDep.Spec.Template.Spec.Containers[0].Env {
			if e.Name == a2aRoomPVCSizeEnvVar {
				t.Fatalf("gateway env unexpectedly set %s=%q for invalid operator value %q", a2aRoomPVCSizeEnvVar, e.Value, bad)
			}
		}
	}

	t.Setenv(a2aRoomPVCSizeEnvVar, "1Gi")
	if got := buildA2AGatewayRole(agent); !hasPVCRule(got.Rules) {
		t.Fatalf("buildA2AGatewayRole missing PVC rule when %s=1Gi", a2aRoomPVCSizeEnvVar)
	}
	depWithPVC := buildA2AGatewayDeployment(agent)
	var found bool
	for _, e := range depWithPVC.Spec.Template.Spec.Containers[0].Env {
		if e.Name == a2aRoomPVCSizeEnvVar && e.Value == "1Gi" {
			found = true
		}
	}
	if !found {
		t.Fatalf("gateway env missing %s=1Gi", a2aRoomPVCSizeEnvVar)
	}
}

func hasPVCRule(rules []rbacv1.PolicyRule) bool {
	for _, r := range rules {
		if slices.Contains(r.Resources, "persistentvolumeclaims") &&
			slices.Equal(r.Verbs, []string{"create"}) {
			return true
		}
	}
	return false
}
