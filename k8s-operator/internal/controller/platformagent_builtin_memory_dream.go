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
	"errors"
	"strconv"
	"strings"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The decision-memory dream pass as a helpers script row (#9951). While this
// release's image still ships the Hermes github-repo-watcher job, whose
// memory_dream sweep does the work, the row is a canary beside it: it
// decides which managed repository a live run would dream for and records it
// in its own report stream, runs no curator command and posts nothing. The
// watcher leaves the roster only once all of its sweeps have live homes
// (decided on #9951), so the row goes live in the release whose roster no longer ships
// the watcher: it dreams through the curator and posts the sweep's diary
// (repoWatcherSweepRowLive). Until then the live row is never rendered.
const (
	memoryDreamName       = "memory-dream"
	memoryDreamCanaryName = memoryDreamName + builtinCanarySuffix
	// Hourly, deciding for up to six repositories a run (memory_dream_row.py
	// MAX_REPOS_PER_RUN): the Hermes sweep dreams for one a 10-minute tick, so
	// the canary keeps the same throughput with a sixth of the runs.
	memoryDreamSchedule = "23 * * * *"
	memoryDreamScript   = "memory-dream"

	memoryDreamIntervalHoursParameter = "interval_hours"
	// The Hermes sweep's own variable (github_scan_gate.py
	// DECISION_MEMORY_DREAM_INTERVAL_HOURS), read from the agent's
	// spec.deployment.env so the canary decides on the interval the sweep uses.
	memoryDreamIntervalHoursEnv = "DECISION_MEMORY_DREAM_INTERVAL_HOURS"
	// memoryDreamMinIntervalHours and memoryDreamMaxIntervalHours are the Hermes
	// sweep's bounds (github_scan_gate.py MIN_/MAX_DREAM_INTERVAL_HOURS), which
	// it clamps the variable to; the canary clamps the same way, so a value out
	// of range never renders a parameter the gateway refuses (a sign is not a
	// task parameter value).
	memoryDreamMinIntervalHours = 1
	memoryDreamMaxIntervalHours = 168
	// The sweep's off switch (github_scan_gate.py DECISION_MEMORY_DREAM), carried
	// as the persona's shared `enabled` parameter.
	memoryDreamEnabledParameter = "enabled"
	memoryDreamEnabledEnv       = "DECISION_MEMORY_DREAM"
)

// Both rows set PinGate, as sa-role-watch-canary does: the row's trigger stream carries its
// grants (its state record and report writes, and the live row's curator calls and chat
// post), so it renders only while the live helpers profile maps memory-dream to the pinned
// path (kube-agents.helpersScriptPaths), read on every pass (pinGateVerdict).
func memoryDreamRow(agent *agentv1alpha1.PlatformAgent) builtinSchedule {
	if repoWatcherSweepRowLive(agent) {
		// Not a canary: chat delivery (the diary, or "[SILENT]") and no
		// dry_run, which the script reads as a live run.
		return builtinSchedule{
			Name:    memoryDreamName,
			PinGate: true,
			Spec: agentv1alpha1.AgentScheduleSpec{
				Schedule:   memoryDreamSchedule,
				ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: helpersProfileName},
				Script:     memoryDreamScript,
				Parameters: memoryDreamParameters(agent),
			},
		}
	}
	return builtinSchedule{
		Name:    memoryDreamCanaryName,
		Canary:  true,
		PinGate: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:   memoryDreamSchedule,
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: helpersProfileName},
			Script:     memoryDreamScript,
			Parameters: memoryDreamParameters(agent),
		},
	}
}

// memoryDreamParameters carries the agent's dream settings, read as the
// container reads its env: the last entry of a name wins, and one whose last
// entry is a valueFrom is left out (the script then takes its default).
// interval_hours goes on only when it reads as a whole number; the script
// clamps it as the sweep does. enabled is "false" when DECISION_MEMORY_DREAM
// is one of the sweep's off values, so the canary is off where the sweep is.
func memoryDreamParameters(agent *agentv1alpha1.PlatformAgent) map[string]string {
	if agent.Spec.Deployment == nil {
		return nil
	}
	last := map[string]*corev1.EnvVar{}
	for i := range agent.Spec.Deployment.Env {
		v := &agent.Spec.Deployment.Env[i]
		if v.Name == memoryDreamIntervalHoursEnv || v.Name == memoryDreamEnabledEnv {
			last[v.Name] = v
		}
	}
	params := map[string]string{}
	if v := last[memoryDreamIntervalHoursEnv]; v != nil && v.ValueFrom == nil {
		// Atoi saturates a whole number outside the int range and reports
		// ErrRange; the sweep's Python int reads it whole and clamps it, so the
		// saturated value, clamped, is the sweep's answer too.
		hours, err := strconv.Atoi(strings.TrimSpace(v.Value))
		if err == nil || errors.Is(err, strconv.ErrRange) {
			params[memoryDreamIntervalHoursParameter] = strconv.Itoa(min(max(hours, memoryDreamMinIntervalHours), memoryDreamMaxIntervalHours))
		}
	}
	if v := last[memoryDreamEnabledEnv]; v != nil && v.ValueFrom == nil {
		switch strings.ToLower(strings.TrimSpace(v.Value)) {
		case "0", "false", "no", "off", "disabled":
			params[memoryDreamEnabledParameter] = "false"
		}
	}
	if len(params) == 0 {
		return nil
	}
	return params
}
