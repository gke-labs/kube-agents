/*
Copyright 2026 The Kubernetes Authors.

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
	"strconv"
	"strings"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The decision-memory dream pass as a helpers script row (#9951), shipped
// as a canary beside the Hermes github-repo-watcher job's memory_dream sweep,
// which keeps running unchanged. The canary decides which managed repository
// a live run would dream for and records it in its own report stream; it
// runs no curator command and posts nothing, so it needs no curator bus
// grant and does the Hermes sweep's work never. The live row, with that
// grant, replaces the sweep in a later release.
const (
	memoryDreamCanaryName = "memory-dream" + builtinCanarySuffix
	// Hourly: the Hermes sweep looks every 10 minutes but dreams for at most
	// one repository a pass, at most once a day each, so an hourly shadow
	// pass sees the same decisions without the extra runs.
	memoryDreamSchedule = "23 * * * *"
	memoryDreamScript   = "memory-dream"

	memoryDreamIntervalHoursParameter = "interval_hours"
	// The Hermes sweep's own variable (github_scan_gate.py
	// DECISION_MEMORY_DREAM_INTERVAL_HOURS), read from the agent's
	// spec.deployment.env so the canary decides on the interval the sweep uses.
	memoryDreamIntervalHoursEnv = "DECISION_MEMORY_DREAM_INTERVAL_HOURS"
)

func memoryDreamRow(agent *agentv1alpha1.PlatformAgent) builtinSchedule {
	return builtinSchedule{
		Name:   memoryDreamCanaryName,
		Canary: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:   memoryDreamSchedule,
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: helpersProfileName},
			Script:     memoryDreamScript,
			Parameters: memoryDreamParameters(agent),
		},
	}
}

// memoryDreamParameters carries the agent's dream interval when it sets one
// that reads as a whole number; the script clamps it as the sweep does, and
// leaves an unset or malformed one at the sweep's default.
func memoryDreamParameters(agent *agentv1alpha1.PlatformAgent) map[string]string {
	if agent.Spec.Deployment == nil {
		return nil
	}
	for _, v := range agent.Spec.Deployment.Env {
		if v.ValueFrom != nil || v.Name != memoryDreamIntervalHoursEnv {
			continue
		}
		if hours, err := strconv.Atoi(strings.TrimSpace(v.Value)); err == nil {
			return map[string]string{memoryDreamIntervalHoursParameter: strconv.Itoa(hours)}
		}
	}
	return nil
}
