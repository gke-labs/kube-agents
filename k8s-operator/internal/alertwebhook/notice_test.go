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
	"os"
	"path/filepath"
	"strings"
	"testing"
	"unicode"
	"unicode/utf8"
)

// Each payload and each name of the notices in testdata and in the tests of
// the two parsers is made up, in the form that the design and the public
// page of the sender give. No file is a recorded notice of a sender.

// maxErrorRunes is over the longest error text of a refused notice: the
// fixed start and the part of the JSON decoder at its limit of 200
// characters. It is a number of its own, so that the test fails when the
// limit of the source grows.
const maxErrorRunes = 300

func readNotice(t *testing.T, name string) []byte {
	t.Helper()
	body, err := os.ReadFile(filepath.Join("testdata", name))
	if err != nil {
		t.Fatalf("read %s: %v", name, err)
	}
	return body
}

// The JSON decoder names the key of a bad value, and a number, as the notice
// wrote them. The error of a refused notice holds that text with no control
// or format character, and short: a caller can write it to a log.
func TestTheErrorOfARefusedNoticeIsCleanAndShort(t *testing.T) {
	key := strings.Repeat("evil\x1b[2J\u202e\n", 20000)
	digits := strings.Repeat("7", 5000)
	errs := map[string]error{}
	_, _, errs["generic, a label of a long key that is no text"] = ParseGeneric(testSender,
		genericNotice(t, map[string]any{"labels": map[string]any{key: 7}}))
	_, _, errs["generic, a long number as the title"] = ParseGeneric(testSender,
		[]byte(`{"schema":"kube-agents.alert/v1","state":"firing","dedupeId":"e","title":`+digits+`}`))
	for _, labels := range []string{"policy_user_labels", "resource", "metric"} {
		_, _, errs["cloud monitoring, "+labels] = ParseCloudMonitoring(testSender, TargetLabels{},
			cloudMonitoringNoticeWith(t, func(incident map[string]any) {
				if labels == "policy_user_labels" {
					incident[labels] = map[string]any{key: 7}
					return
				}
				incident[labels] = map[string]any{"labels": map[string]any{key: 7}}
			}))
	}
	for name, err := range errs {
		if err == nil {
			t.Errorf("%s: no error", name)
			continue
		}
		text := err.Error()
		if n := utf8.RuneCountInString(text); n > maxErrorRunes {
			t.Errorf("%s: the error text has %d characters, want %d at most", name, n, maxErrorRunes)
		}
		if strings.ContainsFunc(text, func(r rune) bool { return unicode.IsControl(r) || unicode.Is(unicode.Cf, r) }) {
			t.Errorf("%s: the error text has a control or format character: %q", name, text[:min(len(text), 120)])
		}
		if !strings.Contains(text, "no JSON object") {
			t.Errorf("%s: the error text %q does not say what is wrong", name, text[:min(len(text), 120)])
		}
	}
}

// A notice is one JSON value. A body with a second value behind the first is
// refused, also when the first value alone is a notice that the parser takes.
func TestABodyWithASecondJSONValueIsRefused(t *testing.T) {
	generic := genericNotice(t, nil)
	cloud := readNotice(t, "cloud_monitoring_open.json")
	if _, _, err := ParseGeneric(testSender, generic); err != nil {
		t.Fatalf("the generic notice alone: %v", err)
	}
	if _, _, err := ParseCloudMonitoring(testSender, TargetLabels{}, cloud); err != nil {
		t.Fatalf("the Cloud Monitoring notice alone: %v", err)
	}
	for _, second := range []string{`{}`, ` {"state":"resolved"}`, ` x`} {
		if _, _, err := ParseGeneric(testSender, append(append([]byte{}, generic...), second...)); err == nil {
			t.Errorf("generic: a body with the second value %q is taken", second)
		}
		if _, _, err := ParseCloudMonitoring(testSender, TargetLabels{}, append(append([]byte{}, cloud...), second...)); err == nil {
			t.Errorf("Cloud Monitoring: a body with the second value %q is taken", second)
		}
	}
}
