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

// The upgrade-readiness watch as a helpers script row (#5622): the Hermes job
// upgrade-readiness-watch's replacement, first as a canary beside the unchanged
// Hermes job. The script reads its roster and version table through the
// broker's upgrade-readiness routes and keeps its ledger in its own
// report-store stream (the canary's name); it doesn't grade per-cluster
// readiness yet, which needs the cluster children, and each due version's line says so. Its
// result is delivered locally, as every canary's is. Going live comes after
// readiness is graded too: the canary row goes and the live row comes in one
// release, as feedback-prompt's does.
const (
	upgradeReadinessWatchCanaryName = "upgrade-readiness-watch" + builtinCanarySuffix
	// Half an hour after the Hermes job (agents/platform/cron/jobs.json, 10 10 * * *),
	// past its version table's 15-minute budget, so the two don't read the
	// fleet's versions at once (its readiness reports may still be running).
	upgradeReadinessWatchCanarySchedule = "40 10 * * *"
	// The helpers profile's spec.scripts name for upgrade_readiness_watch.py,
	// which the helpers script-paths admission policy pins.
	upgradeReadinessWatchScript = "upgrade-readiness-watch"
	// upgradeReadinessWatchScriptPath is where a2a/Dockerfile.worker puts the
	// script, the path the chart's profile entry and its admission policy's
	// `pinned` variable name (TestUpgradeReadinessWatchScriptIsTheProfilesEntry
	// and TestSARoleWatchScriptPathIsTheChartsPin hold the chart's two equal to
	// it; tests/test_worker_upgrade_readiness_watch.py holds the image's).
	upgradeReadinessWatchScriptPath = "/opt/kube-agents/scripts/helpers/upgrade_readiness_watch.py"
)

// upgradeReadinessWatchRow is the canary row. It carries no parameters of its
// own: the canary's dry_run is set by the table, and the script writes nothing
// but its own report-store stream in any case. The broker grants the script's
// task the upgrade-readiness routes on the script and profile names alone, so
// the row is pinned as sa-role-watch-canary is (HelpersPinGate): it renders
// only where the live helpers profile passes the admission policy's pins for
// this script's entry, and is withdrawn otherwise.
func upgradeReadinessWatchRow() builtinSchedule {
	return builtinSchedule{
		Name:           upgradeReadinessWatchCanaryName,
		Canary:         true,
		StoredReport:   true,
		HelpersPinGate: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:   upgradeReadinessWatchCanarySchedule,
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: helpersProfileName},
			Script:     upgradeReadinessWatchScript,
			// No activeDeadlineSeconds: a run takes the profile's deadline, and
			// the script's own spec.scripts timeout bounds it inside that.
		},
	}
}
