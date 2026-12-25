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
	"encoding/json"
	"fmt"
	"slices"
	"strings"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The fleet-audit-project profile's pins (#10241), checked by the generic pin gate
// (platformagent_builtin_pin_gate.go) for each row that sets PinGate and runs the profile.
//
// A built-in schedule's run of fleet-audit-project gets a project target, a credential that
// reaches one Google Cloud project, read-only (#10275). The mint checks the profile's name and
// shape and that the run is a built-in's, not who wrote the profile or which images it runs. The
// chart's kube-agents-fleet-audit-project-shape admission policy pins the profile to the chart's
// shape and images, but only on a create or update, and only where it ships. So the gate re-checks
// the live profile against the same pins on every pass: the chart's pin document carries the
// profile's entry (kube-agents.profilePins: whether the policy renders, whether the chart ships
// the profile, and the two image repositories the policy pins), and the shape pins below are the
// policy's rules, which take no value from the chart.

const (
	// fleetAuditProjectPolicyName is the admission policy whose pins the check mirrors.
	fleetAuditProjectPolicyName = "kube-agents-fleet-audit-project-shape"
	// fleetAuditProjectDryRunParameter is the profile's one optional parameter.
	fleetAuditProjectDryRunParameter = "dry_run"
)

// fleetAuditProjectTiers are the tiers the policy admits on the profile (the design's row 10).
var fleetAuditProjectTiers = []string{"read", "unattended"}

func init() {
	profilePinChecks[fleetAuditProjectProfileName] = fleetAuditProjectPinCheck
	pinRowRequirements[gceComputeFleetAuditCanaryName] = func(row builtinSchedule) string {
		if row.Spec.Parameters[builtinProjectParameter] == "" {
			return "the PlatformAgent sets no management project (spec.harness.projectId), which a scheduled run's project target needs"
		}
		return ""
	}
}

// fleetAuditProjectPins is the fleet-audit-project profile's entry in the pin document, as the
// chart writes it.
type fleetAuditProjectPins struct {
	// AdmissionPolicy is whether the chart renders kube-agents-fleet-audit-project-shape.
	AdmissionPolicy *bool `json:"admissionPolicy"`
	// ProfileShips is whether the chart ships the profile.
	ProfileShips *bool `json:"profileShips"`
	Images       struct {
		Harness string `json:"harness"`
		Persona string `json:"persona"`
	} `json:"images"`
}

// fleetAuditProjectPinCheck is the profile's entry in profilePinChecks: each pin the profile
// fails for row, named. A row renders only where the chart ships both the profile and its
// admission policy, so the policy holds the profile between passes too, and the profile passes
// every one of the policy's pins (fleetAuditProjectPinFailures).
func fleetAuditProjectPinCheck(entry json.RawMessage, profile *agentv1alpha1.AgentProfile, _ builtinSchedule) ([]string, error) {
	var pins fleetAuditProjectPins
	if err := json.Unmarshal(entry, &pins); err != nil {
		return nil, err
	}
	if pins.AdmissionPolicy == nil || pins.ProfileShips == nil || pins.Images.Harness == "" || pins.Images.Persona == "" {
		return nil, fmt.Errorf("not the {admissionPolicy, profileShips, images: {harness, persona}} the chart writes")
	}
	var failed []string
	if !*pins.ProfileShips {
		failed = append(failed, "profile-not-shipped: the chart doesn't ship the "+fleetAuditProjectProfileName+" profile, so this one isn't the chart's")
	}
	if !*pins.AdmissionPolicy {
		failed = append(failed, "no-admission-policy: the "+fleetAuditProjectPolicyName+" admission policy doesn't render on this install")
	}
	return append(failed, fleetAuditProjectPinFailures(profile, pins.Images.Harness, pins.Images.Persona)...), nil
}

// fleetAuditProjectPinFailures is each of the admission policy's pins the profile fails, named,
// in the policy's order: its parameters, no pin, no delegation, repository reads, scripts or
// tools, no bus topics or ServiceAccount of its own, its tiers, and the harness and persona
// images with the image seen. Empty when it passes every one.
func fleetAuditProjectPinFailures(profile *agentv1alpha1.AgentProfile, harnessRepo, personaRepo string) []string {
	var failed []string
	spec := &profile.Spec
	if !fleetAuditProjectParametersPinned(spec.Parameters) {
		names := make([]string, 0, len(spec.Parameters))
		for _, p := range spec.Parameters {
			n := truncateForCondition(p.Name, pinValueCap)
			if p.Required {
				n += " (required)"
			}
			names = append(names, n)
		}
		failed = append(failed, fmt.Sprintf("parameters: [%s], not %s (required) and %s", strings.Join(names, ", "), builtinProjectParameter, fleetAuditProjectDryRunParameter))
	}
	if spec.ClusterRef != nil {
		failed = append(failed, "clusterRef: the profile is pinned to a cluster")
	}
	if spec.TargetShape != "" {
		failed = append(failed, fmt.Sprintf("targetShape: %q is set", truncateForCondition(spec.TargetShape, pinValueCap)))
	}
	if spec.YieldToPinned {
		failed = append(failed, "yieldToPinned: spec.yieldToPinned is true")
	}
	if spec.Delegates {
		failed = append(failed, "delegates: spec.delegates is true")
	}
	if spec.RepositoryReads {
		failed = append(failed, "repositoryReads: spec.repositoryReads is true")
	}
	if spec.ScriptsOnly {
		failed = append(failed, "scriptsOnly: spec.scriptsOnly is true")
	}
	if n := len(spec.Tools); n > 0 {
		failed = append(failed, fmt.Sprintf("tools: spec.tools has %d entries, and must have none", n))
	}
	if n := len(spec.Scripts); n > 0 {
		failed = append(failed, fmt.Sprintf("scripts: spec.scripts has %d entries, and must have none", n))
	}
	if n := len(spec.Bus.PublishTopics) + len(spec.Bus.SubscribeTopics); n > 0 {
		failed = append(failed, fmt.Sprintf("bus: spec.bus names %d topics, and must name none", n))
	}
	if spec.Identity.ServiceAccountName != "" {
		failed = append(failed, fmt.Sprintf("identity: spec.identity.serviceAccountName is %q, and must be empty", truncateForCondition(spec.Identity.ServiceAccountName, pinValueCap)))
	}
	for _, tier := range spec.AllowedTiers {
		if !slices.Contains(fleetAuditProjectTiers, tier) {
			failed = append(failed, fmt.Sprintf("allowedTiers: %q isn't read or unattended", truncateForCondition(tier, pinValueCap)))
		}
	}
	if !helpersImageInRepository(spec.Harness.Image, harnessRepo) {
		failed = append(failed, fmt.Sprintf("images.harness: %q isn't in the repository %q", truncateForCondition(spec.Harness.Image, pinValueCap), harnessRepo))
	}
	if !helpersImageInRepository(spec.Persona.Image, personaRepo) {
		failed = append(failed, fmt.Sprintf("images.persona: %q isn't in the repository %q", truncateForCondition(spec.Persona.Image, pinValueCap), personaRepo))
	}
	return failed
}

// fleetAuditProjectParametersPinned is the policy's first rule: exactly two parameters, project
// (required) and dry_run (not required). The CRD refuses a duplicate name, so two entries that
// are each one of the two are both.
func fleetAuditProjectParametersPinned(params []agentv1alpha1.AgentProfileParameter) bool {
	if len(params) != 2 {
		return false
	}
	project, dryRun := false, false
	for _, p := range params {
		switch p.Name {
		case builtinProjectParameter:
			project = p.Required
		case fleetAuditProjectDryRunParameter:
			dryRun = !p.Required
		default:
			return false
		}
	}
	return project && dryRun
}
