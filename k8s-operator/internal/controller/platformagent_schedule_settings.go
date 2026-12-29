package controller

import (
	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// stallWatchScheduleSettings is the stall watch's built-in row's
// spec.settings (#10787): spec.harness.stallWatch as the PlatformAgent holds
// it, and an empty stallWatch section when the PlatformAgent sets nothing,
// never an absent one. The script applies its defaults to an empty section; a
// missing one can then only mean a gateway, worker or operator from before
// the settings, and the script fails the run visibly rather than reading it
// as "exclude nothing". Each stall-watch row (the canary and the live row)
// will set its Spec.Settings from this once it calls the render; no row does
// yet.
func stallWatchScheduleSettings(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.AgentScheduleSettings {
	sw := &agentv1alpha1.StallWatchSpec{}
	if agent != nil && agent.Spec.Harness != nil && agent.Spec.Harness.StallWatch != nil {
		sw = agent.Spec.Harness.StallWatch.DeepCopy()
	}
	return &agentv1alpha1.AgentScheduleSettings{StallWatch: sw}
}
