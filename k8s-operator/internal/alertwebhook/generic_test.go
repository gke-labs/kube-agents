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
)

// genericNotice is a notice of the generic format with the fields of fields
// over a small valid notice. A field with the value nil is taken out of the
// notice.
func genericNotice(t *testing.T, fields map[string]any) []byte {
	t.Helper()
	notice := map[string]any{"schema": Schema, "state": StateFiring, "dedupeId": "example-episode-1"}
	for key, value := range fields {
		if value == nil {
			delete(notice, key)
			continue
		}
		notice[key] = value
	}
	body, err := json.Marshal(notice)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	return body
}

// The generic format is the record itself. The sender and the format come
// from the caller, also when the notice names others, as this one does.
func TestParseGenericGivesTheWholeRecord(t *testing.T) {
	got, changed, err := ParseGeneric(testSender, readNotice(t, "generic_firing.json"))
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	want := Alert{
		Schema:   Schema,
		Sender:   testSender,
		Format:   FormatGeneric,
		State:    StateFiring,
		DedupeID: "example-episode-1",
		Title:    "Example queue is too long",
		Summary:  "The example queue holds 1200 messages.",
		Severity: SeverityWarning,
		StartsAt: "2026-11-26T10:00:00Z",
		Labels:   map[string]string{"team": "payments"},
		Target: Target{
			Project: "example-workload-project", Location: "us-central1", Cluster: "example-cluster-1",
			Namespace: "shop", Workload: "checkout",
		},
		Source: Source{MonitorID: "example-monitor-7", URL: "https://alerts.example.com/monitors/7"},
	}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("record:\n got %+v\nwant %+v", got, want)
	}
	if len(changed) != 0 {
		t.Errorf("a notice inside each limit has changed fields: %q", changed)
	}
}

// A resolved notice with few fields: the severity is unknown, the labels are
// an empty map and not null, and the episode is the one of the firing
// notice.
func TestParseGenericResolvedWithFewFields(t *testing.T) {
	got, _, err := ParseGeneric(testSender, readNotice(t, "generic_resolved.json"))
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	if got.State != StateResolved || got.DedupeID != "example-episode-1" || got.Severity != SeverityUnknown || got.StartsAt != "" {
		t.Errorf("record %+v", got)
	}
	encoded, err := Encode(got)
	if err != nil {
		t.Fatalf("encode: %v", err)
	}
	if !strings.Contains(encoded, `"labels":{}`) {
		t.Errorf("the encoded record has no empty label map: %s", encoded)
	}
}

// The parser gives the record as the limits leave it, with the names of the
// changed fields.
func TestParseGenericHoldsTheLimits(t *testing.T) {
	got, changed, err := ParseGeneric(testSender, genericNotice(t, map[string]any{
		"title":  strings.Repeat("t", MaxTitleRunes+1),
		"target": map[string]any{"pod": strings.Repeat("p", MaxNameRunes+1)},
	}))
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	if !strings.HasSuffix(got.Title, CutMarker) || got.Target.Pod != "" {
		t.Errorf("title ends %q, pod of %d characters", got.Title[len(got.Title)-12:], len(got.Target.Pod))
	}
	if want := []string{"target.pod", "title"}; !reflect.DeepEqual(changed, want) {
		t.Errorf("changed %q, want %q", changed, want)
	}
}

func TestParseGenericRefuses(t *testing.T) {
	for name, body := range map[string][]byte{
		"no JSON":                   []byte("state=firing"),
		"a JSON list":               []byte(`[{"schema":"kube-agents.alert/v1"}]`),
		"no schema":                 genericNotice(t, map[string]any{"schema": nil}),
		"another schema":            genericNotice(t, map[string]any{"schema": "kube-agents.alert/v2"}),
		"no state":                  genericNotice(t, map[string]any{"state": nil}),
		"a state of a vendor":       genericNotice(t, map[string]any{"state": "open"}),
		"another severity":          genericNotice(t, map[string]any{"severity": "page-me"}),
		"no dedupeId":               genericNotice(t, map[string]any{"dedupeId": nil}),
		"a dedupeId of spaces":      genericNotice(t, map[string]any{"dedupeId": " \t "}),
		"a start that is no time":   genericNotice(t, map[string]any{"startsAt": "yesterday"}),
		"a label that is no text":   genericNotice(t, map[string]any{"labels": map[string]any{"team": 7}}),
		"a sender that is a number": genericNotice(t, map[string]any{"sender": 7}),
		"labels that are a list":    genericNotice(t, map[string]any{"labels": []string{"team"}}),
	} {
		if got, changed, err := ParseGeneric(testSender, body); err == nil {
			t.Errorf("%s: no error; record %+v, changed %q", name, got, changed)
		}
	}
	if _, _, err := ParseGeneric("Example-Sender", genericNotice(t, nil)); err == nil {
		t.Error("a sender name with a capital: no error")
	}
	if _, _, err := ParseGeneric(testSender, genericNotice(t, nil)); err != nil {
		t.Errorf("the small valid notice: %v", err)
	}
}
