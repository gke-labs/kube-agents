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
	"encoding/json"
	"reflect"
	"strings"
	"testing"
	"time"
)

// cloudMonitoringNoticeWith is the open notice of testdata with edit over
// its incident.
func cloudMonitoringNoticeWith(t *testing.T, edit func(incident map[string]any)) []byte {
	t.Helper()
	var notice map[string]any
	if err := json.Unmarshal(readNotice(t, "cloud_monitoring_open.json"), &notice); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	edit(notice["incident"].(map[string]any))
	body, err := json.Marshal(notice)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	return body
}

func resourceLabels(incident map[string]any) map[string]any {
	return incident["resource"].(map[string]any)["labels"].(map[string]any)
}

// A Cloud Monitoring notice of an open incident gives each field of the
// record that the adapter fills from it: a wrong map of one field of the
// notice shows as one field here. The notice gives no workload and no site.
func TestParseCloudMonitoringGivesTheWholeRecord(t *testing.T) {
	got, changed, err := ParseCloudMonitoring(testSender, TargetLabels{}, readNotice(t, "cloud_monitoring_open.json"))
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	want := Alert{
		Schema:   Schema,
		Sender:   testSender,
		Format:   FormatCloudMonitoring,
		State:    StateFiring,
		DedupeID: "0.example1incident",
		Title:    "Example container restarts",
		Summary:  "Restart count for example-workload-project checkout-7d9c5b6f4-x2x7q is above the threshold of 3 with a value of 5.",
		Severity: SeverityCritical,
		StartsAt: "2026-01-01T10:00:00Z",
		Labels: map[string]string{
			// The policy and the metric give "reason"; the metric wins. The
			// metric and the resource give "container_name"; the resource wins.
			"team": "payments", "reason": "example", "container_name": "checkout",
			"project_id": "example-workload-project", "location": "us-central1", "cluster_name": "example-cluster-1",
			"namespace_name": "shop", "pod_name": "checkout-7d9c5b6f4-x2x7q",
		},
		Target: Target{
			Project: "example-workload-project", Location: "us-central1", Cluster: "example-cluster-1",
			Namespace: "shop", Pod: "checkout-7d9c5b6f4-x2x7q",
		},
		Source: Source{
			MonitorID:  "projects/example-scoping-project/alertPolicies/1111111111111111111",
			IncidentID: "0.example1incident",
			URL:        "https://console.cloud.google.com/monitoring/alerting/incidents/0.example1incident?project=example-scoping-project",
		},
	}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("record:\n got %+v\nwant %+v", got, want)
	}
	if len(changed) != 0 {
		t.Errorf("a notice inside each limit has changed fields: %q", changed)
	}
}

// The adapter reads the episode from incident.incident_id and the state from
// incident.state: the repeat and the closed notice of one incident give the
// identifier of the open notice, and a second incident gives another. The
// four files are made up, so this test holds which fields the adapter
// reads. It does not hold that Cloud Monitoring sends the same incident_id
// in a closed notice.
func TestParseCloudMonitoringNamesOneEpisode(t *testing.T) {
	for _, tc := range []struct {
		file, state, dedupeID string
	}{
		{"cloud_monitoring_open.json", StateFiring, "0.example1incident"},
		{"cloud_monitoring_repeat.json", StateFiring, "0.example1incident"},
		{"cloud_monitoring_closed.json", StateResolved, "0.example1incident"},
		{"cloud_monitoring_second_episode.json", StateFiring, "0.example2incident"},
	} {
		got, _, err := ParseCloudMonitoring(testSender, TargetLabels{}, readNotice(t, tc.file))
		if err != nil {
			t.Errorf("%s: %v", tc.file, err)
			continue
		}
		if got.State != tc.state || got.DedupeID != tc.dedupeID {
			t.Errorf("%s: state %q and dedupeId %q, want %q and %q", tc.file, got.State, got.DedupeID, tc.state, tc.dedupeID)
		}
		if got.Target.Cluster != "example-cluster-1" || got.Target.Pod != "checkout-7d9c5b6f4-x2x7q" {
			t.Errorf("%s: target %+v does not name the cluster and the pod of the notice", tc.file, got.Target)
		}
	}
}

// A label name of the sender's configuration wins over the adapter's own
// label for a field, and a configured name that the resource does not have
// gives an empty field, not the adapter's own label. A resource that names
// no project gives no project: the scoping project of the notice is the
// project of the metrics scope, and the adapter does not take it for the
// project of the cluster.
func TestParseCloudMonitoringReadsTheTargetFromTheConfiguredLabels(t *testing.T) {
	body := cloudMonitoringNoticeWith(t, func(incident map[string]any) {
		labels := resourceLabels(incident)
		labels["team_cluster"] = "example-cluster-2"
		labels["owner_workload"] = "checkout"
		delete(labels, "project_id")
	})
	got, _, err := ParseCloudMonitoring(testSender, TargetLabels{Cluster: "team_cluster", Workload: "owner_workload", Pod: "no_such_label"}, body)
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	want := Target{Location: "us-central1", Cluster: "example-cluster-2", Namespace: "shop", Workload: "checkout"}
	if got.Target != want {
		t.Errorf("target %+v, want %+v", got.Target, want)
	}
}

// The adapter has no label of its own for the workload: with no configured
// name the workload is empty, also when the resource has a label with an
// empty key.
func TestParseCloudMonitoringHasNoOwnLabelForTheWorkload(t *testing.T) {
	body := cloudMonitoringNoticeWith(t, func(incident map[string]any) {
		resourceLabels(incident)[""] = "a-value-with-no-key"
	})
	got, _, err := ParseCloudMonitoring(testSender, TargetLabels{}, body)
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	if got.Target.Workload != "" {
		t.Errorf("the workload is %q, want none", got.Target.Workload)
	}
}

// The severity is read with no regard to capitals, and as the record holds
// a text: with no space at its ends and no format character.
func TestParseCloudMonitoringMapsTheSeverity(t *testing.T) {
	for severity, want := range map[string]string{
		"Critical": SeverityCritical, "CRITICAL": SeverityCritical, "Error": SeverityCritical, " warning ": SeverityWarning,
		"Critical\n": SeverityCritical, "Critical\u200b": SeverityCritical,
		"no severity": SeverityUnknown, "": SeverityUnknown, "page-me": SeverityUnknown,
	} {
		body := cloudMonitoringNoticeWith(t, func(incident map[string]any) { incident["severity"] = severity })
		got, _, err := ParseCloudMonitoring(testSender, TargetLabels{}, body)
		if err != nil {
			t.Errorf("severity %q: %v", severity, err)
			continue
		}
		if got.Severity != want {
			t.Errorf("severity %q gives %q, want %q", severity, got.Severity, want)
		}
	}
}

// A notice with no policy name has the name of the condition as its title,
// a notice with no start time has none, and a condition name of another
// form gives no monitor identifier.
func TestParseCloudMonitoringWithFieldsThatTheNoticeDoesNotGive(t *testing.T) {
	body := cloudMonitoringNoticeWith(t, func(incident map[string]any) {
		delete(incident, "policy_name")
		delete(incident, "started_at")
		incident["condition"] = map[string]any{"name": "a-name-of-another-form"}
	})
	got, _, err := ParseCloudMonitoring(testSender, TargetLabels{}, body)
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	if got.Title != "Example restart count above 3" || got.StartsAt != "" || got.Source.MonitorID != "" {
		t.Errorf("title %q, startsAt %q, monitorId %q", got.Title, got.StartsAt, got.Source.MonitorID)
	}
}

// A name that is only white space or format characters is no name: the
// title is then the name of the condition, and the project is empty.
func TestParseCloudMonitoringTakesABlankNameAsNoName(t *testing.T) {
	for _, blank := range []string{" ", "\u200b", "\n\t"} {
		body := cloudMonitoringNoticeWith(t, func(incident map[string]any) {
			incident["policy_name"] = blank
			resourceLabels(incident)["project_id"] = blank
		})
		got, _, err := ParseCloudMonitoring(testSender, TargetLabels{}, body)
		if err != nil {
			t.Fatalf("a blank name %q: %v", blank, err)
		}
		if got.Title != "Example restart count above 3" || got.Target.Project != "" {
			t.Errorf("a blank name %q: title %q, project %q", blank, got.Title, got.Target.Project)
		}
	}
}

// The start time is started_at in seconds, in UTC, whatever the time zone
// of the process. A value that is no time of RFC 3339 (a time in
// milliseconds, a time after the year 9999) gives no start time and does
// not refuse the notice.
//
// Serial: it swaps time.Local.
func TestParseCloudMonitoringReadsTheStartTimeInUTC(t *testing.T) {
	local := time.Local
	t.Cleanup(func() { time.Local = local })
	for _, zone := range []*time.Location{time.UTC, time.FixedZone("plus8", 8*60*60), time.FixedZone("minus8", -8*60*60)} {
		time.Local = zone
		for startedAt, want := range map[int64]string{
			1767261600:    "2026-01-01T10:00:00Z",
			253402300799:  "9999-12-31T23:59:59Z",
			253402300800:  "",
			1767261600000: "",
			0:             "",
			-1:            "",
		} {
			body := cloudMonitoringNoticeWith(t, func(incident map[string]any) { incident["started_at"] = startedAt })
			got, _, err := ParseCloudMonitoring(testSender, TargetLabels{}, body)
			if err != nil || got.StartsAt != want {
				t.Errorf("zone %s, started_at %d: startsAt %q and the error %v, want %q", zone, startedAt, got.StartsAt, err, want)
			}
		}
	}
}

// On one label key the resource wins over the metric and the policy, also
// when the key of the policy has a character that the clean removes.
func TestParseCloudMonitoringKeepsTheLabelOfTheResource(t *testing.T) {
	body := cloudMonitoringNoticeWith(t, func(incident map[string]any) {
		incident["policy_user_labels"] = map[string]any{"cluster\x00_name": "from-the-policy", "cluster_name": "from-the-policy-too"}
	})
	got, changed, err := ParseCloudMonitoring(testSender, TargetLabels{}, body)
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	if got.Labels["cluster_name"] != "example-cluster-1" || got.Target.Cluster != "example-cluster-1" {
		t.Errorf("label cluster_name %q, target cluster %q", got.Labels["cluster_name"], got.Target.Cluster)
	}
	if !reflect.DeepEqual(changed, []string{"labels"}) {
		t.Errorf("changed %q, want only labels", changed)
	}
}

func TestParseCloudMonitoringRefuses(t *testing.T) {
	open := readNotice(t, "cloud_monitoring_open.json")
	for name, tc := range map[string]struct {
		sender string
		body   []byte
	}{
		"no JSON":                 {testSender, []byte("incident=open")},
		"a JSON list":             {testSender, []byte(`[{"version":"1.2"}]`)},
		"another schema version":  {testSender, []byte(strings.Replace(string(open), `"version": "1.2"`, `"version": "1.0"`, 1))},
		"no schema version":       {testSender, []byte(`{"incident":{"incident_id":"0.example1incident","state":"open"}}`)},
		"no incident":             {testSender, []byte(`{"version":"1.2"}`)},
		"another state":           {testSender, cloudMonitoringNoticeWith(t, func(i map[string]any) { i["state"] = "acknowledged" })},
		"no incident identifier":  {testSender, cloudMonitoringNoticeWith(t, func(i map[string]any) { delete(i, "incident_id") })},
		"a label that is no text": {testSender, cloudMonitoringNoticeWith(t, func(i map[string]any) { i["policy_user_labels"] = map[string]any{"team": 7} })},
		"a sender with a capital": {"Example-Sender", open},
	} {
		if got, changed, err := ParseCloudMonitoring(tc.sender, TargetLabels{}, tc.body); err == nil {
			t.Errorf("%s: no error; record %+v, changed %q", name, got, changed)
		}
	}
}

// The target comes from the labels of the monitored resource and from no
// other label map of the notice. A resource with no label for a field gives
// an empty field, also when the user labels of the policy and the labels of
// the metric have a label of that name: the adapter's own name, or a
// configured one.
func TestParseCloudMonitoringReadsNoTargetFromTheOtherLabelMaps(t *testing.T) {
	for _, tc := range []struct {
		name   string
		labels TargetLabels
		key    string
	}{
		{name: "the adapter's own label name", key: cloudMonitoringClusterLabel},
		{name: "a configured label name", labels: TargetLabels{Cluster: "team_cluster"}, key: "team_cluster"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := cloudMonitoringNoticeWith(t, func(incident map[string]any) {
				delete(resourceLabels(incident), tc.key)
				incident["policy_user_labels"] = map[string]any{tc.key: "from-the-policy"}
				incident["metric"] = map[string]any{"labels": map[string]any{tc.key: "from-the-metric"}}
			})
			got, _, err := ParseCloudMonitoring(testSender, tc.labels, body)
			if err != nil {
				t.Fatal(err)
			}
			if got.Target.Cluster != "" {
				t.Errorf("target.cluster = %q, want no cluster: the resource has no label %q", got.Target.Cluster, tc.key)
			}
			if got.Labels[tc.key] == "" {
				t.Errorf("the record has no label %q, so the notice of the test does not have it in another label map", tc.key)
			}
		})
	}
}
