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
	"os"
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Every fleet-audit row the table ships renders byte for byte the golden file, which was
// written from the table before the report-only finish (#11071) existed: the live finish
// changes no canary's prompt, parameters or delivery.
func TestTheFleetAuditRowsRenderTheirGolden(t *testing.T) {
	agent := builtinTestAgent()
	rendered := map[string]agentv1alpha1.AgentScheduleSpec{}
	for _, row := range builtinSchedules(agent) {
		if row.Spec.ProfileRef.Name != fleetAuditProfileName {
			continue
		}
		spec, _ := desiredBuiltinSpec(agent, row, nil)
		rendered[row.Name] = spec
	}
	raw, err := json.MarshalIndent(rendered, "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	golden, err := os.ReadFile("testdata/fleet-audit-builtin-specs.golden.json")
	if err != nil {
		t.Fatal(err)
	}
	if string(raw) != strings.TrimSpace(string(golden)) {
		t.Errorf("the fleet-audit rows are not testdata/fleet-audit-builtin-specs.golden.json:\n%s", raw)
	}
}

// A canary is shadow whatever its row says: local delivery, dry_run=true, and never
// report_only, even when the row's own spec names it. Every shipped stored-report canary,
// a prompt row or a script row, renders those three. A prompt canary's prompt also ends
// with the shadow finish and never the scheduled one. A script canary (a helpers row that
// stores its own report, upgrade-readiness-watch-canary) carries no prompt, so no live
// finish can sit in one: it relies on the rendered dry_run, and its script on the shadow
// stream it stores to.
func TestACanaryNeverFinishesLive(t *testing.T) {
	agent := builtinTestAgent()
	row := builtinSchedule{
		Name: "compliance-audit" + builtinCanarySuffix, Canary: true, StoredReport: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:   "20 6 * * *",
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: fleetAuditProfileName},
			Parameters: map[string]string{builtinReportOnlyParameter: "true"},
			Delivery:   agentv1alpha1.AgentScheduleDelivery{Mode: agentv1alpha1.AgentScheduleDeliveryChat},
		},
	}
	spec, _ := desiredBuiltinSpec(agent, row, nil)
	if _, ok := spec.Parameters[builtinReportOnlyParameter]; ok || spec.Parameters[builtinDryRunParameter] != "true" ||
		spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal {
		t.Errorf("a canary naming report_only renders parameters %v, delivery %+v: want dry_run alone, local", spec.Parameters, spec.Delivery)
	}
	if fleetAuditLiveRow(row) {
		t.Error("a canary counts as a live fleet-audit row")
	}
	for _, shipped := range builtinSchedules(agent) {
		if !shipped.Canary || !shipped.StoredReport {
			continue
		}
		if shipped.Spec.Script == "" {
			if !strings.Contains(shipped.Spec.Prompt, " "+string(fleetAuditFinishShadow)+"`") ||
				strings.Contains(shipped.Spec.Prompt, " "+string(fleetAuditFinishReportOnly)+"`") {
				t.Errorf("%s: its prompt doesn't end its finish with %s alone", shipped.Name, fleetAuditFinishShadow)
			}
		} else if shipped.Spec.Prompt != "" {
			t.Errorf("%s: a script canary carries a prompt, which no finish check reads", shipped.Name)
		}
		spec, _ := desiredBuiltinSpec(agent, shipped, nil)
		if _, ok := spec.Parameters[builtinReportOnlyParameter]; ok || spec.Parameters[builtinDryRunParameter] != "true" ||
			spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal {
			t.Errorf("%s renders parameters %v, delivery %+v: want dry_run, local, and no report_only", shipped.Name, spec.Parameters, spec.Delivery)
		}
	}
}

// A live fleet-audit row (none ships: each audit's flip adds its own) finishes report-only:
// the operator sets report_only=true and silentWhenClean, so a run that found nothing new
// posts nothing, as the Hermes job's scheduled finish answers [SILENT]. Its finish step is
// the scheduled one. A live row on another profile is untouched.
func TestALiveFleetAuditRowFinishesReportOnly(t *testing.T) {
	agent := builtinTestAgent()
	live := builtinSchedule{
		Name: "compliance-audit", StoredReport: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:   "20 6 * * *",
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: fleetAuditProfileName},
			Prompt:     fleetAuditFinishSteps("compliance-audit", "--record-file ...", collectorRecordWaiver, fleetAuditFinishReportOnly),
		},
	}
	if !fleetAuditLiveRow(live) {
		t.Fatal("a stored, non-canary fleet-audit row isn't a live fleet-audit row")
	}
	spec, _ := desiredBuiltinSpec(agent, live, nil)
	if spec.Parameters[builtinReportOnlyParameter] != "true" || spec.Parameters[builtinDryRunParameter] != "" {
		t.Errorf("live row parameters %v, want report_only=true and no dry_run", spec.Parameters)
	}
	if spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryChat || !spec.Delivery.SilentWhenClean {
		t.Errorf("live row delivery %+v, want chat, silent when clean", spec.Delivery)
	}
	if !strings.HasSuffix(strings.TrimSuffix(spec.Prompt, " Never write the document by hand or copy a child's text into it."),
		"--assembled "+collectorRecordWaiver+" --scheduled`.") || strings.Contains(spec.Prompt, "--store-only") {
		t.Errorf("live row finish isn't the scheduled one: %q", spec.Prompt)
	}

	for name, row := range map[string]builtinSchedule{
		"another profile":  {Name: "helpers-live", StoredReport: true, Spec: agentv1alpha1.AgentScheduleSpec{ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "helpers"}}},
		"no stored report": {Name: "fleet-live", Spec: agentv1alpha1.AgentScheduleSpec{ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: fleetAuditProfileName}}},
	} {
		spec, _ := desiredBuiltinSpec(agent, row, nil)
		if _, ok := spec.Parameters[builtinReportOnlyParameter]; ok || spec.Delivery.SilentWhenClean {
			t.Errorf("%s: parameters %v, delivery %+v: want neither report_only nor silent", name, spec.Parameters, spec.Delivery)
		}
	}
}
