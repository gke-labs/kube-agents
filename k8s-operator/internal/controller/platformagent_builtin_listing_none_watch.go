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

// The listing-none watch as a helpers script row (#5622, I-1030): the home of the Hermes
// github-repo-watcher job's listing_none sweep (github_scan_gate.sweep_listing_none). It
// ships as a canary beside the unchanged sweep: its result is delivered locally and it
// carries dry_run, so it posts nothing and keeps no record.
//
// A run of the listing-none-watch script on the helpers profile is the one task the
// credential broker gives the listing-none-watch route
// (credential_proxy.report_listing_none_watch_permits), which reads the broker's kept
// proposal listing. The broker trusts the script and profile names, so the row sets PinGate,
// as sa-role-watch-canary does (platformagent_builtin_sa_role_watch.go says why): it renders
// only while the live helpers profile passes the chart's pins, and its script's path is the
// pin document's.
const (
	listingNoneWatchCanaryName = "listing-none-watch" + builtinCanarySuffix
	// Hourly, at a minute no other helpers row takes (sa-role-watch runs at :25). The Hermes
	// job ticks every ten minutes for all six of its sweeps, but a listing-none notice waits a
	// day (LISTING_NONE_NOTICE_AFTER), so an hourly read loses nothing a person would notice and
	// runs a sixth of the worker tasks.
	listingNoneWatchSchedule = "40 * * * *"
	// The helpers profile's spec.scripts name for listing_none_watch.py.
	listingNoneWatchScript = "listing-none-watch"
	// The incident count's switch reads on when it is this, trimmed and in any case
	// (github_scan_gate.py INCIDENT_PR_OPT_IN_ON, session_kv_server.py
	// INCIDENT_TRIAGE_OPEN_PR_ON).
	listingNoneWatchIncidentOptInOn = "true"
)

// listingNoneWatchRow is the canary row. A run that finds nothing to say posts nothing
// (silentWhenClean): the script prints [SILENT] then. It takes no parameters but the
// canary's dry_run.
func listingNoneWatchRow() builtinSchedule {
	return builtinSchedule{
		Name:    listingNoneWatchCanaryName,
		Canary:  true,
		PinGate: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:   listingNoneWatchSchedule,
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: helpersProfileName},
			Script:     listingNoneWatchScript,
			Delivery:   agentv1alpha1.AgentScheduleDelivery{SilentWhenClean: true},
		},
	}
}

// listingNoneWatchRows is the row while the install's incident count reads the proposal
// listing, and nothing otherwise. The absence is silent, not a pinRowRequirements entry
// with a BuiltinWithheld condition: an install that counts nothing from the listing has
// nothing for the watch to watch, which is no fault to report. A row rendered while the
// count read the listing is deleted once it doesn't (pinGateRetiredRows).
func listingNoneWatchRows(agent *agentv1alpha1.PlatformAgent) []builtinSchedule {
	if !incidentCountReadsListing(agent) {
		return nil
	}
	return []builtinSchedule{listingNoneWatchRow()}
}

// incidentCountReadsListing is the sweep's _listing_is_counted_from on the two settings as
// the platform-agent container and the broker get them (incidentCountEnv), the last entry
// of each name winning as in a container's env: the switch, trimmed, is "true" in any case,
// and the limit, trimmed, is a whole number above 0.
func incidentCountReadsListing(agent *agentv1alpha1.PlatformAgent) bool {
	last := map[string]string{}
	for _, env := range incidentCountEnv(agent) {
		last[env.Name] = env.Value
	}
	if !strings.EqualFold(strings.TrimSpace(last[envIncidentTriageOpenPullRequest]), listingNoneWatchIncidentOptInOn) {
		return false
	}
	limit, err := strconv.Atoi(strings.TrimSpace(last[envIncidentTriageMaxOpenPullRequests]))
	return err == nil && limit > 0
}
