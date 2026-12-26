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
	"strings"
	"time"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The feedback request as a helpers script row (#9839): the Hermes job
// feedback-prompt's replacement. It ships as a canary beside the unchanged
// Hermes job: it records its decision in its own report-store stream and
// posts nothing (dry_run), and its result is delivered locally. Going live (after #5625 piece 2) takes the canary out,
// adds the live row and retires the Hermes job in one release.
const (
	feedbackPromptCanaryName = "feedback-prompt" + builtinCanarySuffix
	// The Hermes job's time, which feedback_prompt_row.py's TICK_SECONDS_OF_DAY
	// assumes: it computes the tick Hermes asked on.
	feedbackPromptSchedule = "0 13 * * *"
	helpersProfileName     = "helpers"
	// The helpers profile's spec.scripts name for feedback_prompt_row.py.
	feedbackPromptScript = "feedback-prompt"

	// The row's parameters (agents/helpers/persona/persona.yaml).
	feedbackPromptInstalledAtParameter = "installed_at"
	feedbackPromptEnabledParameter     = "enabled"
	feedbackPromptDelayParameter       = "delay"

	// The PlatformAgent's settings for the Hermes job (feedback_prompt.py),
	// which the row reads the same way.
	feedbackPromptEnabledEnv = "FEEDBACK_PROMPT_ENABLED"
	feedbackPromptDelayEnv   = "FEEDBACK_PROMPT_DELAY"
)

// feedbackPromptRow is the canary row. The script computes the tick Hermes
// asked on from the PlatformAgent's creation, which no later reconcile moves,
// so the row needs no state carried over from Hermes: a first run a tick or
// more after it reads as Hermes having asked already (feedback_prompt_row.py).
func feedbackPromptRow(agent *agentv1alpha1.PlatformAgent) builtinSchedule {
	return builtinSchedule{
		Name:   feedbackPromptCanaryName,
		Canary: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:   feedbackPromptSchedule,
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: helpersProfileName},
			Script:     feedbackPromptScript,
			// No activeDeadlineSeconds: a run takes the profile's deadline
			// whatever the row says (the Accepted condition notes a row's
			// value isn't applied), and the script's own spec.scripts
			// timeout, 300 s, bounds it well inside that.
			Parameters: feedbackPromptParameters(agent),
		},
	}
}

// feedbackPromptParameters are installed_at, and enabled and delay when the
// PlatformAgent's spec.deployment.env sets them: the last literal entry of
// each, as the container's environment would take it. A valueFrom is never
// read. Each is read as Hermes's feedback_prompt.py reads its variable, and
// passed in a form the gateway's parameter check takes (no spaces):
//   - enabled is trimmed and lowercased, then passed as "false" for an
//     explicit off (0, false, no, off) and "true" for anything else;
//   - delay is trimmed and lowercased, and one that trims to nothing is left
//     out, which the script reads as the default.
//
// A delay that still doesn't parse is the script's to refuse, as Hermes's
// does, unless its characters are ones the gateway refuses first.
func feedbackPromptParameters(agent *agentv1alpha1.PlatformAgent) map[string]string {
	params := map[string]string{
		feedbackPromptInstalledAtParameter: agent.CreationTimestamp.UTC().Format(time.RFC3339),
	}
	if agent.Spec.Deployment == nil {
		return params
	}
	enabled, delay := "", ""
	for _, v := range agent.Spec.Deployment.Env {
		if v.ValueFrom != nil {
			continue
		}
		switch v.Name {
		case feedbackPromptEnabledEnv:
			enabled = strings.ToLower(strings.TrimSpace(v.Value))
		case feedbackPromptDelayEnv:
			delay = strings.ToLower(strings.TrimSpace(v.Value))
		}
	}
	switch enabled {
	case "":
	case "0", "false", "no", "off":
		params[feedbackPromptEnabledParameter] = "false"
	default:
		params[feedbackPromptEnabledParameter] = "true"
	}
	if delay != "" {
		params[feedbackPromptDelayParameter] = delay
	}
	return params
}
