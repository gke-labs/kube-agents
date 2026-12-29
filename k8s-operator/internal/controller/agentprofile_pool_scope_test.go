package controller

import (
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Every profile worker pod, pool and one-shot, at every tier, with or without
// a scope block on the install, tells the fleet collectors it runs profile
// tasks: a profile task takes its project from the task and has no fleet_scope
// tool, so a collector run without scope flags refuses rather than discovering
// projects (fleet_scope_args.SCOPE_DECLARED_PROFILE_TASK). The sandbox keeps
// its own answer, the install's spec.scope (TestShellSandboxScopeDeclaredEnv).
func TestAProfileWorkerPodSaysItRunsProfileTasks(t *testing.T) {
	scoped := a2aTestAgent()
	scoped.Spec.Scope = &agentv1alpha1.ScopeSpec{}
	for _, agent := range []*agentv1alpha1.PlatformAgent{a2aTestAgent(), scoped} {
		profile := testAgentProfile(agent.Namespace, "auditor")
		for _, mode := range []profileWorkerMode{profileWorkerPool, profileWorkerOneShot} {
			for _, tier := range []string{"read", "unattended"} {
				spec := buildProfileWorkerPodSpec(agent, &profile, tier, "agentprofile-auditor-"+tier, mode, false)
				var got []string
				for _, c := range spec.Containers {
					for _, env := range c.Env {
						if env.Name == envScopeDeclared {
							got = append(got, c.Name+"="+env.Value)
						}
					}
				}
				if len(got) != 1 || got[0] != profileWorkerContainer+"="+profileWorkerScopeDeclared {
					t.Errorf("scope block %v, mode %d, tier %s: %s on %v, want once on the worker as %q",
						agent.Spec.Scope != nil, mode, tier, envScopeDeclared, got, profileWorkerScopeDeclared)
				}
			}
		}
	}
	if profileWorkerScopeDeclared == "true" || profileWorkerScopeDeclared == "false" {
		t.Errorf("the profile worker's value %q is one the sandbox uses for the install's scope", profileWorkerScopeDeclared)
	}
}
