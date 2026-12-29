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
	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The weekday recap as a helpers script row (#10605): the Hermes job
// eod-event-watcher-daily-report's replacement. It ships as a canary beside the unchanged
// Hermes job, as sa-role-watch-canary does: its result is delivered locally and it carries
// dry_run, so it posts nothing and records its recap only on its own report-store stream,
// as a ring entry and latest marked shadow.
//
// A run of the eod-event-watcher-daily-report script on the helpers profile is the one task
// the credential broker gives the recap's events read (credential_proxy.report_eod_report_permits),
// which reads the event ledger through the findings listener with the events key. The
// broker trusts the script and profile names as it does sa-role-watch's, so the row sets
// PinGate: it renders only in the release's own namespace, and only while the live helpers
// profile passes the chart's pins for it (pinGateVerdict), read on every pass. Its script's
// path is the pin document's (kube-agents.helpersScriptPaths), not a constant here.
//
// The row reads its events from the findings listener, so it is in the table only where the
// listener renders (findingsListenerRenderedStub). Where it doesn't, the row is left out of
// the table, not withheld: there is nothing to say, as there is nothing to say for a profile
// that isn't installed. A row rendered earlier is then withdrawn as one that has left the
// table (pinGateRetiredRows).
const (
	eodReportCanaryName = "eod-event-watcher-daily-report" + builtinCanarySuffix
	// The Hermes job's time (agents/platform/cron/jobs.json: eod-event-watcher-daily-report).
	// The script's window (eod_report_generator.default_window_hours) reaches back over the
	// weekend on a Monday because of it.
	eodReportSchedule = "0 21 * * 1-5"
	// The helpers profile's spec.scripts name for eod_report_generator.py.
	eodReportScript = "eod-event-watcher-daily-report"

	// The row's one parameter (agents/helpers/persona/persona.yaml), which the script reads
	// as KA_PARAM_CLUSTER_NAME: the cluster the recap titles itself with. Never a target.
	eodReportClusterNameParameter = "cluster_name"
)

// findingsListenerRenderedStub says whether the operator renders the findings listener the
// recap reads its events from. It stands in for findingsListenerRendered, which #10067 adds
// (it reads the operator's findings read pairs); when #10067 lands, eodReportRows calls that
// instead and this goes (tracked in #10605). Until then it says false, so the row is never in
// the table. A variable so the tests can say true.
var findingsListenerRenderedStub = func() bool { return false }

// eodReportRows is the weekday recap's row, where the findings listener renders, and nothing
// otherwise.
func eodReportRows(agent *agentv1alpha1.PlatformAgent) []builtinSchedule {
	if !findingsListenerRenderedStub() {
		return nil
	}
	return []builtinSchedule{eodReportRow(agent)}
}

// eodReportRow is the canary row. The recap posts on a quiet day too (it says the day was
// quiet), so the row sets no silentWhenClean; as a canary it posts nothing either way. It
// needs nothing of the PlatformAgent, so it has no pinRowRequirements entry.
//
// The install's namespace exclusions (the Hermes job's EOD_EXCLUDE_NAMESPACES) are not a
// parameter: a script run takes the script's defaults. TODO(#10787): they are to reach the
// script through the schedule settings, section eodEventWatcherDailyReport.excludeNamespaces.
func eodReportRow(agent *agentv1alpha1.PlatformAgent) builtinSchedule {
	return builtinSchedule{
		Name:    eodReportCanaryName,
		Canary:  true,
		PinGate: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:   eodReportSchedule,
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: helpersProfileName},
			Script:     eodReportScript,
			// No activeDeadlineSeconds: a run takes the profile's deadline whatever the row
			// says, as sa-role-watch-canary's does.
			Parameters: eodReportParameters(agent),
		},
	}
}

// eodReportParameters carries the cluster name the Hermes job titles the recap with: the
// GKE_CLUSTER_NAME the operator sets on the agent container from spec.harness.clusterName,
// which it leaves off on kind (platformagent_manifests.go). Without one the script titles the
// recap as the Hermes job then does, so the row renders either way.
func eodReportParameters(agent *agentv1alpha1.PlatformAgent) map[string]string {
	harness := agent.Spec.Harness
	if harness == nil || harness.ClusterName == "" || harnessOnKind(harness) {
		return nil
	}
	return map[string]string{eodReportClusterNameParameter: harness.ClusterName}
}
