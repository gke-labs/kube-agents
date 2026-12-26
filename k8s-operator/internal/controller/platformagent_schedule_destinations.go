/*
Copyright 2026.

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
	"strings"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The schedule destinations table
// (docs/designs/scheduling-on-profiles.md, "A destination override per
// schedule"): the channels a built-in schedule's reports post to instead of
// the home channel, in a ConfigMap the operator owns and mounts as a
// directory in the A2A gateway pod and, for the Hermes bridge, in the agent
// pod. It is the home-channel projection's shape
// (platformagent_home_channel_record.go) with two differences: it is mounted
// for any chat backend on the gateway, the gateway's Teams backend included,
// and in the agent pod only the bridge mounts it, never the agent container.
// Nothing but the operator writes it. The Hermes bridge's incident route
// reads it (a2a/hermes-bridge/report_incident_destinations.go), and so does
// the gateway's delivery of a scheduled report
// (a2a/gateway/schedule_destinations.go); a test of each holds its path to
// the directory and key below. spec.schedules.destinations fills it: the
// operator writes the entries it honours (scheduleDestinations) and reports
// the rest on the BuiltinSchedules condition.
const (
	// scheduleDestinationsSuffix names the ConfigMap after the agent.
	scheduleDestinationsSuffix = "-schedule-destinations"
	// One key, so one file: a reader sees the whole table or the previous
	// whole table across a kubelet refresh, never half of each.
	scheduleDestinationsKey = "destinations.json"
	// The table with no entry: a JSON object (schedule name to platform to
	// channel), so a reader that decodes strictly takes it as it takes a
	// filled one.
	scheduleDestinationsEmptyDocument = "{}"
	scheduleDestinationsVolumeName    = "schedule-destinations"
	// World-readable: the bridge runs as the agent's user, not root.
	scheduleDestinationsFileMode int32 = 0444
	// Where each reader finds the directory: beside the home-channel
	// projection's in both pods.
	agentScheduleDestinationsDir      = "/etc/kube-agents/schedule-destinations"
	a2aGatewayScheduleDestinationsDir = "/etc/a2a/schedule-destinations"
	// The ConfigMap's component label, the home-channel projection's.
	scheduleDestinationsComponent = "gateway"
)

// The platform keys of a table entry, the field names of a
// spec.schedules.destinations entry. The readers are another module, and
// their lib.ScheduleDestinationKey* must hold the same values: a test on the
// gateway's side holds these lines to them.
const (
	scheduleDestinationKeySlack = "slack"
	scheduleDestinationKeyGchat = "googleChat"
	scheduleDestinationKeyTeams = "teams"
)

// scheduleDestinationPlatformFormat names one platform of an entry in the
// condition's message: the schedule, then the platform key.
const scheduleDestinationPlatformFormat = "%s (%s)"

// scheduleDestinationsName is the table ConfigMap's name.
func scheduleDestinationsName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + scheduleDestinationsSuffix
}

// buildScheduleDestinations is the table for this pass, holding the entries
// of spec.schedules.destinations the operator honours for the built-in table
// shipped (scheduleDestinations). The operator owns the data, so a hand edit
// of the document is rewritten on the next pass.
func buildScheduleDestinations(agent *agentv1alpha1.PlatformAgent, shipped []builtinSchedule) *corev1.ConfigMap {
	document := scheduleDestinationsEmptyDocument
	if table, _ := scheduleDestinations(agent, shipped); len(table) > 0 {
		// A map of maps of strings always marshals, with its keys sorted, so
		// the document is the same on every pass.
		if raw, err := json.Marshal(table); err == nil {
			document = string(raw)
		}
	}
	return &corev1.ConfigMap{
		TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{Name: scheduleDestinationsName(agent), Namespace: agent.Namespace, Labels: a2aLabels(agent, scheduleDestinationsComponent)},
		Data:       map[string]string{scheduleDestinationsKey: document},
	}
}

// scheduleDestinationPlatform is one chat platform of a destination entry:
// its table key, the entry's value for it, the shape a value must have (the
// home channel's, checked again here because a CRD older than the field's
// rules admits anything), and whether the gateway has a chat.notify route for
// the platform on this install.
type scheduleDestinationPlatform struct {
	key    string
	value  string
	shaped func(string) string
	routed func(*agentv1alpha1.PlatformAgent) bool
}

// scheduleDestinationPlatforms is d's platforms, in the table's key order.
func scheduleDestinationPlatforms(d agentv1alpha1.AgentScheduleDestination) []scheduleDestinationPlatform {
	return []scheduleDestinationPlatform{
		{scheduleDestinationKeyGchat, d.GoogleChat, gchatSpaceName, a2aGchatNotifyArmed},
		{scheduleDestinationKeySlack, d.Slack, slackChannelID, a2aSlackNotifyArmed},
		{scheduleDestinationKeyTeams, d.Teams, teamsConversationID, a2aTeamsNotifyArmed},
	}
}

// scheduleDestinationProblems is what the BuiltinSchedules condition reports
// about spec.schedules.destinations: the entries, or the platform keys of
// one, the operator leaves out of the table. A schedule so reported keeps
// posting to the home channel.
type scheduleDestinationProblems struct {
	// unknown names no built-in AgentSchedule and no roster job.
	unknown []string
	// roster names a job id in the Platform Agent's cron roster, whose
	// reports take no destination.
	roster []string
	// local names a canary, or another built-in that delivers locally and so
	// posts nothing.
	local []string
	// unrouted is "<name> (<key>)" for a platform the gateway has no route
	// for on this install: not enabled, Teams on Hermes, or a home channel
	// that is set and malformed, which turns the platform's route off.
	unrouted []string
	// malformed is "<name> (<key>)" for a value that is not a channel of its
	// platform.
	malformed []string
}

// any reports whether there is anything to say.
func (p scheduleDestinationProblems) any() bool {
	return len(p.unknown)+len(p.roster)+len(p.local)+len(p.unrouted)+len(p.malformed) > 0
}

// message is the condition's text for the problems.
func (p scheduleDestinationProblems) message() string {
	var parts []string
	say := func(names []string, what string) {
		if len(names) > 0 {
			parts = append(parts, what+": "+strings.Join(names, ", "))
		}
	}
	say(p.unknown, "destination(s) naming no built-in schedule")
	say(p.roster, "destination(s) naming a job in the Platform Agent's cron roster, which takes none")
	say(p.local, "destination(s) naming a schedule that delivers locally and posts nothing")
	say(p.unrouted, "destination(s) for a chat platform the A2A gateway does not serve here")
	say(p.malformed, "destination(s) that are not a channel of their platform")
	if len(parts) == 0 {
		return ""
	}
	return strings.Join(parts, "; ") + ". Reports of a schedule named here that posts to chat go to the home channel"
}

// scheduleDestinations is the table the operator writes for
// spec.schedules.destinations, schedule name to platform key to channel, and
// what it leaves out. shipped is the built-in table as it renders with
// schedules on: an entry is honoured for a row that table holds whether or
// not the row is rendered now (schedules off, or its profile not installed),
// since only a run of that built-in is ever looked up by its name. An entry
// is written with the platform keys the gateway has a route for; one left
// with none is not written.
func scheduleDestinations(agent *agentv1alpha1.PlatformAgent, shipped []builtinSchedule) (map[string]map[string]string, scheduleDestinationProblems) {
	var problems scheduleDestinationProblems
	if agent.Spec.Schedules == nil || len(agent.Spec.Schedules.Destinations) == 0 {
		return nil, problems
	}
	rows := map[string]builtinSchedule{}
	for _, row := range shipped {
		rows[row.Name] = row
	}
	table := map[string]map[string]string{}
	for _, d := range agent.Spec.Schedules.Destinations {
		row, ok := rows[d.Name]
		switch {
		case !ok && imageCronJob(d.Name):
			problems.roster = append(problems.roster, d.Name)
			continue
		case !ok:
			problems.unknown = append(problems.unknown, d.Name)
			continue
		case builtinDeliversLocally(row):
			problems.local = append(problems.local, d.Name)
			continue
		}
		entry := map[string]string{}
		for _, platform := range scheduleDestinationPlatforms(d) {
			switch {
			case platform.value == "":
			case platform.shaped(platform.value) != platform.value:
				problems.malformed = append(problems.malformed, fmt.Sprintf(scheduleDestinationPlatformFormat, d.Name, platform.key))
			case !platform.routed(agent):
				problems.unrouted = append(problems.unrouted, fmt.Sprintf(scheduleDestinationPlatformFormat, d.Name, platform.key))
			default:
				entry[platform.key] = platform.value
			}
		}
		if len(entry) > 0 {
			table[d.Name] = entry
		}
	}
	return table, problems
}

// builtinDeliversLocally reports a row whose runs post nothing to chat: a
// canary, which the renderer forces to local delivery, or a row whose spec
// says local.
func builtinDeliversLocally(row builtinSchedule) bool {
	spec := *row.Spec.DeepCopy()
	defaultBuiltinSpec(&spec)
	return row.Canary || spec.Delivery.Mode == agentv1alpha1.AgentScheduleDeliveryLocal
}

// scheduleDestinationsMounted reports whether the pods mount the table: the
// gateway holds a chat backend, any of the three. It is wider than
// a2aHomeChannelProjected, which leaves Teams out.
func scheduleDestinationsMounted(agent *agentv1alpha1.PlatformAgent) bool {
	return a2aSlackArmed(agent) || a2aChatArmed(agent) || a2aTeamsArmed(agent)
}

// scheduleDestinationsVolume mounts the table as a directory: Optional, so a
// pod under an operator that has not written it yet starts with an empty
// directory instead of waiting in ContainerCreating; no subPath, so the
// kubelet refreshes the file in place and a change rolls no pod.
func scheduleDestinationsVolume(agent *agentv1alpha1.PlatformAgent) corev1.Volume {
	return corev1.Volume{
		Name: scheduleDestinationsVolumeName,
		VolumeSource: corev1.VolumeSource{
			ConfigMap: &corev1.ConfigMapVolumeSource{
				LocalObjectReference: corev1.LocalObjectReference{Name: scheduleDestinationsName(agent)},
				Optional:             ptr.To(true),
				DefaultMode:          ptr.To(scheduleDestinationsFileMode),
			},
		},
	}
}

// scheduleDestinationsMount is the read-only directory mount of the table at
// dir, in the gateway container and in the bridge's.
func scheduleDestinationsMount(dir string) corev1.VolumeMount {
	return corev1.VolumeMount{Name: scheduleDestinationsVolumeName, MountPath: dir, ReadOnly: true}
}
