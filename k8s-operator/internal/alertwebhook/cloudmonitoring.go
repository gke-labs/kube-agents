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

package alertwebhook

import (
	"fmt"
	"maps"
	"strings"
	"time"
)

const (
	// FormatCloudMonitoring is the format of a record that
	// ParseCloudMonitoring makes, by the name that the design gives a sender's
	// configuration.
	FormatCloudMonitoring = "cloud-monitoring"

	// cloudMonitoringFormatName names the format in an error text.
	cloudMonitoringFormatName = "Cloud Monitoring"

	// cloudMonitoringVersion is the schema version of a notice that the
	// adapter reads: the one of the webhook channel and of the Pub/Sub
	// channel of Cloud Monitoring.
	cloudMonitoringVersion = "1.2"

	// The two states of a Cloud Monitoring incident.
	cloudMonitoringOpen   = "open"
	cloudMonitoringClosed = "closed"

	// The label names by which the Kubernetes monitored resources of Cloud
	// Monitoring (k8s_cluster, k8s_node, k8s_pod, k8s_container) name where
	// the resource is. The adapter reads a field of the target from the
	// label of this name when the configuration of the sender names no
	// label for that field. It reads the label on a resource of each type:
	// it does not read the type of the resource.
	cloudMonitoringProjectLabel   = "project_id"
	cloudMonitoringLocationLabel  = "location"
	cloudMonitoringClusterLabel   = "cluster_name"
	cloudMonitoringNamespaceLabel = "namespace_name"
	cloudMonitoringPodLabel       = "pod_name"

	// cloudMonitoringConditionPart is the part of the resource name of a
	// condition that follows the resource name of its alert policy:
	// projects/<project>/alertPolicies/<id>/conditions/<id>.
	cloudMonitoringConditionPart = "/conditions/"

	// cloudMonitoringMaxStart is the last started_at, in seconds, that is a
	// time of RFC 3339: 9999-12-31T23:59:59Z.
	cloudMonitoringMaxStart = 253402300799
)

// cloudMonitoringSeverities maps the severity of an alert policy, in lower
// case, to a severity of the record. A policy with no severity, and each
// other text, is SeverityUnknown.
var cloudMonitoringSeverities = map[string]string{
	"critical": SeverityCritical,
	"error":    SeverityCritical,
	"warning":  SeverityWarning,
}

// TargetLabels names, for each field of the target, the label of the
// monitored resource of a notice that holds it: the targetLabels entry that
// the design gives a sender's configuration. The adapter reads a configured
// name only in the labels of the monitored resource; a name that the
// resource does not have gives an empty field. An empty name gives the
// adapter's own label for that field. The adapter has no own label for the
// workload, so the workload is empty when no name is configured for it.
type TargetLabels struct {
	Project   string
	Location  string
	Cluster   string
	Namespace string
	Workload  string
	Pod       string
}

// cloudMonitoringNotice is the part of a notice of schema version 1.2 that
// the adapter reads.
type cloudMonitoringNotice struct {
	Version  string `json:"version"`
	Incident *struct {
		IncidentID       string            `json:"incident_id"`
		URL              string            `json:"url"`
		Severity         string            `json:"severity"`
		StartedAt        int64             `json:"started_at"`
		State            string            `json:"state"`
		Summary          string            `json:"summary"`
		PolicyName       string            `json:"policy_name"`
		ConditionName    string            `json:"condition_name"`
		PolicyUserLabels map[string]string `json:"policy_user_labels"`
		Resource         struct {
			Labels map[string]string `json:"labels"`
		} `json:"resource"`
		Metric struct {
			Labels map[string]string `json:"labels"`
		} `json:"metric"`
		Condition struct {
			Name string `json:"name"`
		} `json:"condition"`
	} `json:"incident"`
}

// ParseCloudMonitoring reads one notice of Cloud Monitoring, schema version
// 1.2, as its webhook channel and its Pub/Sub channel send it. One notice is
// one incident. sender is the configured name of the sender, and labels is
// its targetLabels entry.
//
//   - The identifier of the episode is incident.incident_id.
//   - The state open is StateFiring, and closed is StateResolved.
//   - The title is the name of the alert policy, or the name of the
//     condition when the notice names no policy. The summary is
//     incident.summary.
//   - The severity is the one of the alert policy, by
//     cloudMonitoringSeverities.
//   - The start time is incident.started_at, in seconds, in UTC. A value
//     that is no time of RFC 3339 gives no start time.
//   - The labels of the record are the user labels of the policy, the labels
//     of the metric and the labels of the monitored resource. On one key the
//     resource wins, then the metric. A key with a character that the clean
//     removes loses to a key with none (normalizeLabels).
//   - The target comes from the labels of the monitored resource
//     (TargetLabels) and from nothing else. A resource that names no
//     project gives an empty project: incident.scoping_project_id is the
//     project of the metrics scope, which can be another project than the
//     one of the cluster, so the adapter does not read it.
//   - source.monitorId is the resource name of the alert policy, from the
//     resource name of the condition; source.incidentId is the incident;
//     source.url is incident.url.
//
// It refuses a notice of another schema version, with no incident, with
// another state than the two, or with no incident identifier, and a sender
// name that is no DNS-1123 label of MaxSenderLen characters at most. The
// result is the record, held to the limits of the package, and the sorted
// names of the fields that it changed to hold them.
func ParseCloudMonitoring(sender string, labels TargetLabels, body []byte) (Alert, []string, error) {
	var notice cloudMonitoringNotice
	if err := decodeNotice(body, &notice, cloudMonitoringFormatName); err != nil {
		return Alert{}, nil, err
	}
	if notice.Version != cloudMonitoringVersion {
		return Alert{}, nil, fmt.Errorf("the notice does not have the schema version %s", cloudMonitoringVersion)
	}
	if notice.Incident == nil {
		return Alert{}, nil, fmt.Errorf("the notice has no incident")
	}
	incident := notice.Incident

	a := Alert{
		DedupeID: incident.IncidentID,
		Title:    incident.PolicyName,
		Summary:  incident.Summary,
		Severity: SeverityUnknown,
		Labels:   map[string]string{},
		Source:   Source{IncidentID: incident.IncidentID, URL: incident.URL},
	}
	switch incident.State {
	case cloudMonitoringOpen:
		a.State = StateFiring
	case cloudMonitoringClosed:
		a.State = StateResolved
	default:
		return Alert{}, nil, fmt.Errorf("the state of the incident is not %q or %q", cloudMonitoringOpen, cloudMonitoringClosed)
	}
	// Each choice below reads a text as the record will hold it, after the
	// clean: a name of white space only is no name.
	if clean(a.Title) == "" {
		a.Title = incident.ConditionName
	}
	if severity, ok := cloudMonitoringSeverities[strings.ToLower(clean(incident.Severity))]; ok {
		a.Severity = severity
	}
	if incident.StartedAt > 0 && incident.StartedAt <= cloudMonitoringMaxStart {
		a.StartsAt = time.Unix(incident.StartedAt, 0).UTC().Format(time.RFC3339)
	}
	if policy, _, ok := strings.Cut(incident.Condition.Name, cloudMonitoringConditionPart); ok {
		a.Source.MonitorID = policy
	}

	maps.Copy(a.Labels, incident.PolicyUserLabels)
	maps.Copy(a.Labels, incident.Metric.Labels)
	maps.Copy(a.Labels, incident.Resource.Labels)

	resource := incident.Resource.Labels
	label := func(configured, own string) string {
		name := own
		if configured != "" {
			name = configured
		}
		if name == "" {
			return ""
		}
		return resource[name]
	}
	a.Target = Target{
		Project:   label(labels.Project, cloudMonitoringProjectLabel),
		Location:  label(labels.Location, cloudMonitoringLocationLabel),
		Cluster:   label(labels.Cluster, cloudMonitoringClusterLabel),
		Namespace: label(labels.Namespace, cloudMonitoringNamespaceLabel),
		Workload:  label(labels.Workload, ""),
		Pod:       label(labels.Pod, cloudMonitoringPodLabel),
	}
	return Normalize(a, sender, FormatCloudMonitoring)
}
