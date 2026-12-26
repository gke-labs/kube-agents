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
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"strconv"
	"strings"
	"testing"
	"unicode/utf8"
)

// Each name and each value below is made up.

const (
	testSender = "example-sender"
	testFormat = "generic"
)

// record is a small valid record with edit over it, through Normalize.
func record(edit func(a *Alert)) (Alert, []string, error) {
	a := Alert{State: StateFiring, Severity: SeverityUnknown, DedupeID: "example-episode-1"}
	if edit != nil {
		edit(&a)
	}
	return Normalize(a, testSender, testFormat)
}

// A free text over its limit is cut to the limit and ends with the marker.
// A text of exactly the limit is not cut. The limit counts characters, so a
// text of two-byte letters has the limit of a text of one-byte letters.
func TestAFreeTextOverItsLimitIsCutAndMarked(t *testing.T) {
	for _, tc := range []struct {
		field string
		limit int
		set   func(*Alert, string)
		read  func(Alert) string
	}{
		{"title", MaxTitleRunes, func(a *Alert, s string) { a.Title = s }, func(a Alert) string { return a.Title }},
		{"summary", MaxSummaryRunes, func(a *Alert, s string) { a.Summary = s }, func(a Alert) string { return a.Summary }},
	} {
		for _, letter := range []string{"a", "é"} {
			atLimit := strings.Repeat(letter, tc.limit)
			got, changed, err := record(func(a *Alert) { tc.set(a, atLimit) })
			if err != nil {
				t.Fatalf("%s at the limit: %v", tc.field, err)
			}
			if tc.read(got) != atLimit || len(changed) != 0 {
				t.Errorf("%s of %d times %q is changed (changed %q)", tc.field, tc.limit, letter, changed)
			}
			got, changed, err = record(func(a *Alert) { tc.set(a, atLimit+letter) })
			if err != nil {
				t.Fatalf("%s over the limit: %v", tc.field, err)
			}
			text := tc.read(got)
			if utf8.RuneCountInString(text) != tc.limit || !strings.HasSuffix(text, CutMarker) || !strings.HasPrefix(text, letter) {
				t.Errorf("%s over the limit: %d characters, ends %q", tc.field, utf8.RuneCountInString(text), text[max(len(text)-12, 0):])
			}
			if !reflect.DeepEqual(changed, []string{tc.field}) {
				t.Errorf("%s over the limit: changed %q, want only %q", tc.field, changed, tc.field)
			}
		}
	}
}

// A name is never cut. A dedupeId over its limit becomes a digest of the
// whole identifier: two identifiers with one start of 300 characters stay
// two episodes, and one identifier gives one digest each time. Each other
// name over its limit becomes empty, and the URL has a limit of its own.
func TestANameOverItsLimitIsNotCut(t *testing.T) {
	dedupeID := func(id string) (string, []string) {
		got, changed, err := record(func(a *Alert) { a.DedupeID = id })
		if err != nil {
			t.Fatalf("a dedupeId of %d characters: %v", len(id), err)
		}
		return got.DedupeID, changed
	}
	start := strings.Repeat("a", 300)
	first, changed := dedupeID(start + "-1")
	second, _ := dedupeID(start + "-2")
	again, _ := dedupeID(start + "-1")
	if first == second || first != again {
		t.Errorf("digests: first %q, second %q, first again %q", first, second, again)
	}
	if !strings.HasPrefix(first, "sha256:") || utf8.RuneCountInString(first) > MaxDedupeIDRunes || strings.Contains(first, "aaaa") {
		t.Errorf("the dedupeId of a long identifier is %q", first)
	}
	if !reflect.DeepEqual(changed, []string{"dedupeId"}) {
		t.Errorf("changed %q, want only dedupeId", changed)
	}
	atLimit := strings.Repeat("a", MaxDedupeIDRunes)
	if got, changed := dedupeID(atLimit); got != atLimit || len(changed) != 0 {
		t.Errorf("a dedupeId of %d characters is changed", MaxDedupeIDRunes)
	}

	long := strings.Repeat("p", MaxNameRunes+1)
	got, changed, err := record(func(a *Alert) {
		a.Target = Target{Cluster: strings.Repeat("c", MaxNameRunes), Namespace: "shop", Pod: long}
		a.Source = Source{IncidentID: long, URL: "https://alerts.example.com/" + strings.Repeat("u", MaxURLRunes)}
	})
	if err != nil {
		t.Fatalf("names over their limits: %v", err)
	}
	if got.Target.Pod != "" || got.Source.IncidentID != "" || got.Source.URL != "" {
		t.Errorf("a name over its limit is kept: pod %d, incidentId %d, url %d characters", len(got.Target.Pod), len(got.Source.IncidentID), len(got.Source.URL))
	}
	if got.Target.Cluster != strings.Repeat("c", MaxNameRunes) || got.Target.Namespace != "shop" {
		t.Errorf("a name inside its limit is changed: %+v", got.Target)
	}
	if want := []string{"source.incidentId", "source.url", "target.pod"}; !reflect.DeepEqual(changed, want) {
		t.Errorf("changed %q, want %q", changed, want)
	}

	// The URL has its own limit: a URL that is longer than a name stays.
	for _, length := range []int{MaxNameRunes + 1, MaxURLRunes} {
		url := strings.Repeat("u", length)
		if got, changed, _ := record(func(a *Alert) { a.Source.URL = url }); got.Source.URL != url || len(changed) != 0 {
			t.Errorf("a url of %d characters is changed (changed %q)", length, changed)
		}
	}
}

// The record never holds an identifier of an episode with characters taken
// out, because that text can be the identifier of another episode. An
// identifier that the clean would change becomes a digest of the identifier
// as it came: identifiers that differ only in such characters stay different
// episodes, and one identifier gives one digest each time.
func TestADedupeIDThatTheCleanWouldChangeBecomesADigest(t *testing.T) {
	ids := []string{"episode-1", "epi\u200bsode-1", "episode 1", "episode\n1", "episode\t1", " episode 1"}
	seen := map[string]string{}
	for _, id := range ids {
		got, changed, err := record(func(a *Alert) { a.DedupeID = id })
		if err != nil {
			t.Fatalf("dedupeId %q: %v", id, err)
		}
		again, _, _ := record(func(a *Alert) { a.DedupeID = id })
		if got.DedupeID != again.DedupeID {
			t.Errorf("dedupeId %q gives %q and then %q", id, got.DedupeID, again.DedupeID)
		}
		if other, there := seen[got.DedupeID]; there {
			t.Errorf("the identifiers %q and %q give one dedupeId %q", other, id, got.DedupeID)
		}
		seen[got.DedupeID] = id
		kept := id == "episode-1" || id == "episode 1"
		if kept != (got.DedupeID == id) || kept != (len(changed) == 0) {
			t.Errorf("dedupeId %q gives %q, changed %q", id, got.DedupeID, changed)
		}
		if !kept && (!strings.HasPrefix(got.DedupeID, "sha256:") || !reflect.DeepEqual(changed, []string{"dedupeId"})) {
			t.Errorf("dedupeId %q gives %q, changed %q, want a digest and only dedupeId", id, got.DedupeID, changed)
		}
	}
	for _, id := range []string{"", " \t ", "\u200b"} {
		if got, _, err := record(func(a *Alert) { a.DedupeID = id }); err == nil {
			t.Errorf("a dedupeId %q that names no episode: no error; dedupeId %q", id, got.DedupeID)
		}
	}
}

// A label map over its count keeps the first labels in key order, a label
// with an empty key or a key over its limit is left out, and a value over
// its limit is cut.
func TestTheLabelMapIsHeldToItsLimits(t *testing.T) {
	labels := map[string]string{}
	for i := range MaxLabels + 3 {
		labels[fmt.Sprintf("key-%02d", i)] = "value"
	}
	got, changed, err := record(func(a *Alert) { a.Labels = labels })
	if err != nil {
		t.Fatalf("labels over the count: %v", err)
	}
	if len(got.Labels) != MaxLabels {
		t.Fatalf("%d labels, want %d", len(got.Labels), MaxLabels)
	}
	for i := range MaxLabels + 3 {
		if _, kept := got.Labels[fmt.Sprintf("key-%02d", i)]; kept != (i < MaxLabels) {
			t.Errorf("label key-%02d kept: %t", i, kept)
		}
	}
	if !reflect.DeepEqual(changed, []string{"labels"}) {
		t.Errorf("changed %q, want only labels", changed)
	}

	got, changed, err = record(func(a *Alert) {
		a.Labels = map[string]string{
			strings.Repeat("k", MaxLabelKeyRunes):   strings.Repeat("v", MaxLabelValueRunes),
			strings.Repeat("l", MaxLabelKeyRunes+1): "value",
			"long-value":                            strings.Repeat("v", MaxLabelValueRunes+1),
			"":                                      "a value with no key",
		}
	})
	if err != nil {
		t.Fatalf("labels at the limits: %v", err)
	}
	if len(got.Labels) != 2 || got.Labels[strings.Repeat("k", MaxLabelKeyRunes)] != strings.Repeat("v", MaxLabelValueRunes) {
		t.Errorf("labels at the limits: %d labels", len(got.Labels))
	}
	if value := got.Labels["long-value"]; utf8.RuneCountInString(value) != MaxLabelValueRunes || !strings.HasSuffix(value, CutMarker) {
		t.Errorf("a label value over its limit is %d characters", utf8.RuneCountInString(value))
	}
	if !reflect.DeepEqual(changed, []string{"labels"}) {
		t.Errorf("changed %q, want only labels", changed)
	}

	// A record with no label has an empty map, and the encoded record has {}
	// for it, not null.
	got, _, _ = record(nil)
	if got.Labels == nil || len(got.Labels) != 0 {
		t.Errorf("the labels of a record with no label: %#v", got.Labels)
	}
	if encoded, err := Encode(got); err != nil || !strings.Contains(encoded, `"labels":{}`) {
		t.Errorf("the encoded record of a record with no label: %s (error %v)", encoded, err)
	}
}

// When two keys are one key after the clean, the key that the clean does
// not change wins, whatever its place in the order of the keys. Among keys
// that the clean changes, the first in their sorted order wins. The list of
// changed fields names the labels.
func TestOfTwoLabelKeysThatAreOneKeyTheCleanKeyWins(t *testing.T) {
	for name, tc := range map[string]struct {
		labels map[string]string
		want   string
	}{
		"the clean key sorts last":  {map[string]string{"team": "clean", "te\x00am": "changed"}, "clean"},
		"the clean key sorts first": {map[string]string{"team": "clean", "team\x00": "changed"}, "clean"},
		"two changed keys":          {map[string]string{"te\x00am": "first", "te\x01am": "second"}, "first"},
	} {
		got, changed, err := record(func(a *Alert) { a.Labels = tc.labels })
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if !reflect.DeepEqual(got.Labels, map[string]string{"team": tc.want}) || !reflect.DeepEqual(changed, []string{"labels"}) {
			t.Errorf("%s: labels %q, changed %q, want team %q", name, got.Labels, changed, tc.want)
		}
	}
}

// Each control character and each format character (a zero-width space, a
// direction override) goes out of each text. Each white space character (a
// line end, a tab, a vertical tab, a form feed, a next line character, a
// line or paragraph separator, a no-break space) becomes a plain space.
func TestControlCharactersGoOut(t *testing.T) {
	const nextLine, noBreakSpace = "\xc2\x85", "\xc2\xa0"
	dirty := "one\x00two\x1b[31m\u200bthree\u202e\nfour\r\tfive\u2028six\u2029seven\x0beight\x0cnine" + nextLine + "ten" + noBreakSpace + "eleven\x7f"
	got, _, err := record(func(a *Alert) {
		a.Title, a.Summary = dirty, dirty
		a.Labels = map[string]string{"te\x00am": dirty}
		a.Target.Pod = "check\u202eout\n"
		a.Source.URL = "https://alerts.example.com/\x07monitors"
	})
	if err != nil {
		t.Fatalf("a record with control characters: %v", err)
	}
	const want = "onetwo[31mthree four  five six seven eight nine ten eleven"
	if got.Title != want || got.Summary != want || got.Labels["team"] != want {
		t.Errorf("title %q, summary %q, label %q, want %q", got.Title, got.Summary, got.Labels["team"], want)
	}
	if got.Target.Pod != "checkout" || got.Source.URL != "https://alerts.example.com/monitors" {
		t.Errorf("pod %q, url %q", got.Target.Pod, got.Source.URL)
	}
}

// The encoded record fits its limit also when each label is at its limits
// and each character of a label needs an escape. Labels go from the end of
// the key order, the labels that stay are the first ones, and the same
// record gives the same result each time.
func TestTheEncodedRecordFitsItsLimit(t *testing.T) {
	key := func(i int) string { return fmt.Sprintf("%02d%s", i, strings.Repeat(`"`, MaxLabelKeyRunes-2)) }
	edit := func(a *Alert) {
		a.Labels = map[string]string{}
		for i := range MaxLabels {
			a.Labels[key(i)] = strings.Repeat(`\`, MaxLabelValueRunes)
		}
		a.Title, a.Summary = strings.Repeat(`"`, MaxTitleRunes), strings.Repeat(`"`, MaxSummaryRunes)
	}
	got, changed, err := record(edit)
	if err != nil {
		t.Fatalf("a record over the encoded limit: %v", err)
	}
	encoded, err := Encode(got)
	if err != nil {
		t.Fatalf("encode: %v", err)
	}
	if n := utf8.RuneCountInString(encoded); n > MaxEncodedRunes {
		t.Errorf("the encoded record has %d characters, the limit is %d", n, MaxEncodedRunes)
	}
	if len(got.Labels) == 0 || len(got.Labels) >= MaxLabels {
		t.Fatalf("%d labels stay; the case must take some labels and not each one", len(got.Labels))
	}
	for i := range MaxLabels {
		if _, kept := got.Labels[key(i)]; kept != (i < len(got.Labels)) {
			t.Errorf("label %02d kept: %t, with %d labels that stay", i, kept, len(got.Labels))
		}
	}
	if got.Title != strings.Repeat(`"`, MaxTitleRunes) || got.Summary != strings.Repeat(`"`, MaxSummaryRunes) {
		t.Error("the title or the summary changed while labels were there to take")
	}
	if !reflect.DeepEqual(changed, []string{"labels"}) {
		t.Errorf("changed %q, want only labels", changed)
	}
	again, _, _ := record(edit)
	if !reflect.DeepEqual(got, again) {
		t.Error("the same record gives another result the second time")
	}
}

// A record with each name at its limit, where each character needs an
// escape, fits with its names whole: the labels and a part of the summary
// make room, and no name is changed.
func TestARecordWithEachNameAtItsLimitKeepsItsNames(t *testing.T) {
	name := strings.Repeat(`"`, MaxNameRunes)
	target := Target{Project: name, Location: name, Cluster: name, Namespace: name, Workload: name, Pod: name}
	source := Source{Site: name, MonitorID: name, IncidentID: name, URL: strings.Repeat(`"`, MaxURLRunes)}
	got, changed, err := record(func(a *Alert) {
		a.DedupeID = strings.Repeat(`"`, MaxDedupeIDRunes)
		a.Title, a.Summary = strings.Repeat(`"`, MaxTitleRunes), strings.Repeat(`"`, MaxSummaryRunes)
		a.Labels = map[string]string{"team": "payments"}
		a.Target, a.Source = target, source
	})
	if err != nil {
		t.Fatalf("a record with each name at its limit: %v", err)
	}
	encoded, _ := Encode(got)
	if n := utf8.RuneCountInString(encoded); n > MaxEncodedRunes {
		t.Errorf("the encoded record has %d characters, the limit is %d", n, MaxEncodedRunes)
	}
	if got.Target != target || got.Source != source || got.DedupeID != strings.Repeat(`"`, MaxDedupeIDRunes) {
		t.Error("a name at its limit is changed")
	}
	if !reflect.DeepEqual(changed, []string{"labels", "summary"}) {
		t.Errorf("changed %q, want the labels and the summary", changed)
	}
}

// With no label to take, the summary gets shorter in small steps until the
// record fits: the result is near the limit, not far below it.
func TestTheSummaryGetsShorterWhenNoLabelIsLeft(t *testing.T) {
	a := Alert{
		Schema: Schema, Sender: testSender, Format: testFormat, State: StateFiring, Severity: SeverityUnknown,
		DedupeID: "example-episode-1", Labels: map[string]string{},
		Summary: strings.Repeat(`"`, MaxEncodedRunes),
	}
	changed, err := fitEncoded(&a)
	if err != nil {
		t.Fatalf("fit: %v", err)
	}
	encoded, _ := Encode(a)
	// Each character of this summary is two characters in the encoded
	// record, so one step of 100 characters takes 200 away.
	if n := utf8.RuneCountInString(encoded); n > MaxEncodedRunes || n <= MaxEncodedRunes-200 {
		t.Errorf("the encoded record has %d characters, want over %d and %d at most", n, MaxEncodedRunes-200, MaxEncodedRunes)
	}
	if !strings.HasSuffix(a.Summary, CutMarker) || !reflect.DeepEqual(changed, []string{"summary"}) {
		t.Errorf("summary ends %q, changed %q", a.Summary[max(len(a.Summary)-12, 0):], changed)
	}
}

// The summary goes as a whole when the rest of the record leaves it no room
// for more than the marker, and a record that is over the limit with no
// label and no summary is an error. A record of Normalize reaches neither
// case, so this test reads the function itself.
func TestTheFitWithNoRoomForTheSummary(t *testing.T) {
	a := Alert{Labels: map[string]string{}}
	empty, _ := Encode(a)
	a.Title = strings.Repeat("t", MaxEncodedRunes-utf8.RuneCountInString(empty)-3)
	a.Summary = strings.Repeat("s", 250)
	changed, err := fitEncoded(&a)
	if err != nil {
		t.Fatalf("fit: %v", err)
	}
	if a.Summary != "" || !reflect.DeepEqual(changed, []string{"summary"}) {
		t.Errorf("summary of %d characters stays, changed %q", len(a.Summary), changed)
	}

	a = Alert{Labels: map[string]string{"team": "payments"}, Summary: "a summary", Title: strings.Repeat("t", MaxEncodedRunes)}
	if _, err := fitEncoded(&a); err == nil {
		t.Error("a record with a title over the encoded limit: no error")
	}
}

// The encoded record is compact JSON with no HTML escape, with the keys of
// the design and the labels in key order.
func TestEncode(t *testing.T) {
	got, _, err := record(func(a *Alert) {
		a.Title = "a < b && c > d"
		a.Labels = map[string]string{"b": "2", "a": "1"}
	})
	if err != nil {
		t.Fatalf("a small record: %v", err)
	}
	encoded, err := Encode(got)
	if err != nil {
		t.Fatalf("encode: %v", err)
	}
	const want = `{"schema":"kube-agents.alert/v1","sender":"example-sender","format":"generic","state":"firing",` +
		`"dedupeId":"example-episode-1","title":"a < b && c > d","summary":"","severity":"unknown","startsAt":"",` +
		`"labels":{"a":"1","b":"2"},"target":{"project":"","location":"","cluster":"","namespace":"","workload":"","pod":""},` +
		`"source":{"site":"","monitorId":"","incidentId":"","url":""}}`
	if encoded != want {
		t.Errorf("encoded record:\n got %s\nwant %s", encoded, want)
	}
}

// The schema, the sender and the format of a record are the ones of the
// caller, also when the record came with others.
func TestTheSchemaTheSenderAndTheFormatComeFromTheCaller(t *testing.T) {
	got, _, err := record(func(a *Alert) { a.Schema, a.Sender, a.Format = "another-schema", "another-sender", "another-format" })
	if err != nil {
		t.Fatalf("a record with a sender of its own: %v", err)
	}
	if got.Schema != Schema || got.Sender != testSender || got.Format != testFormat {
		t.Errorf("schema %q, sender %q, format %q", got.Schema, got.Sender, got.Format)
	}
}

// A sender name is a DNS-1123 label of MaxSenderLen characters at most.
func TestTheSenderName(t *testing.T) {
	small := Alert{State: StateFiring, Severity: SeverityUnknown, DedupeID: "example-episode-1"}
	for _, sender := range []string{"Example-Sender", strings.Repeat("a", MaxSenderLen+1), "", "example-", "example.sender"} {
		if got, _, err := Normalize(small, sender, testFormat); err == nil {
			t.Errorf("the sender name %q: no error; record %+v", sender, got)
		}
	}
	if _, _, err := Normalize(small, strings.Repeat("a", MaxSenderLen), testFormat); err != nil {
		t.Errorf("a sender name of %d characters: %v", MaxSenderLen, err)
	}
}

// A format name is a DNS-1123 label of MaxFormatLen characters at most, as a
// sender name is: the two texts that Normalize takes as arguments are held
// to that form, and each other text is cleaned and held to a limit.
func TestTheFormatName(t *testing.T) {
	small := Alert{State: StateFiring, Severity: SeverityUnknown, DedupeID: "example-episode-1"}
	for _, format := range []string{"Generic", strings.Repeat("a", MaxFormatLen+1), "", "generic-", "cloud monitoring", "generic\n"} {
		got, _, err := Normalize(small, testSender, format)
		if err == nil || !strings.Contains(err.Error(), "format name") {
			t.Errorf("the format name %q: error %v; record %+v", format, err, got)
		}
	}
	for _, format := range []string{"generic", "cloud-monitoring", strings.Repeat("a", MaxFormatLen)} {
		if got, _, err := Normalize(small, testSender, format); err != nil || got.Format != format {
			t.Errorf("the format name %q gives %q and the error %v", format, got.Format, err)
		}
	}
}

// A byte that is no UTF-8 becomes U+FFFD, so each text of a record is valid
// UTF-8.
func TestAByteThatIsNoUTF8BecomesTheReplacementCharacter(t *testing.T) {
	got, _, err := record(func(a *Alert) { a.Title = "a\xffb\xc3" })
	if err != nil {
		t.Fatalf("a title with bytes that are no UTF-8: %v", err)
	}
	if want := "a" + string(utf8.RuneError) + "b" + string(utf8.RuneError); got.Title != want || !utf8.ValidString(got.Title) {
		t.Errorf("title %q, want %q", got.Title, want)
	}
}

// The start time is empty or an RFC 3339 time, and the record has it in UTC.
// A time that leaves the years of RFC 3339 when it goes to UTC is refused,
// so that the record never holds a start time that is no RFC 3339 time.
func TestTheStartTime(t *testing.T) {
	for startsAt, want := range map[string]string{
		"":                          "",
		"2026-11-26T05:00:00-05:00": "2026-11-26T10:00:00Z",
		"2026-11-26T10:00:00Z":      "2026-11-26T10:00:00Z",
		"9999-12-31T23:59:59Z":      "9999-12-31T23:59:59Z",
		"0000-01-01T00:00:00Z":      "0000-01-01T00:00:00Z",
	} {
		got, _, err := record(func(a *Alert) { a.StartsAt = startsAt })
		if err != nil || got.StartsAt != want {
			t.Errorf("startsAt %q gives %q and the error %v, want %q", startsAt, got.StartsAt, err, want)
		}
	}
	for _, startsAt := range []string{"yesterday", "2026-11-26", "9999-12-31T23:59:59-01:00", "0000-01-01T00:00:00+01:00"} {
		if got, _, err := record(func(a *Alert) { a.StartsAt = startsAt }); err == nil {
			t.Errorf("startsAt %q: no error; the record has %q", startsAt, got.StartsAt)
		}
	}
}

// A record with a wrong state, severity, start time or identifier is
// refused, and a wrong value of any length gets the error of its own field.
func TestARecordWithAWrongValueIsRefused(t *testing.T) {
	long := strings.Repeat("c", 100000)
	for name, tc := range map[string]struct {
		edit func(*Alert)
		want string
	}{
		"no state":               {func(a *Alert) { a.State = "" }, "state"},
		"a state of a vendor":    {func(a *Alert) { a.State = "open" }, "state"},
		"a state with a capital": {func(a *Alert) { a.State = "Firing" }, "state"},
		"a long state":           {func(a *Alert) { a.State = long }, "state"},
		"no severity":            {func(a *Alert) { a.Severity = "" }, "severity"},
		"another severity":       {func(a *Alert) { a.Severity = "page-me" }, "severity"},
		"a long severity":        {func(a *Alert) { a.Severity = long }, "severity"},
		"a long start time":      {func(a *Alert) { a.StartsAt = long }, "startsAt"},
		"no dedupeId":            {func(a *Alert) { a.DedupeID = "" }, "dedupeId"},
	} {
		got, changed, err := record(func(a *Alert) {
			a.Summary = "a summary"
			a.Labels = map[string]string{"team": "payments"}
			tc.edit(a)
		})
		if err == nil {
			t.Errorf("%s: no error; record %+v, changed %q", name, got, changed)
			continue
		}
		if !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: the error %q does not name %q", name, err, tc.want)
		}
	}
	for _, severity := range []string{SeverityCritical, SeverityWarning, SeverityInfo, SeverityUnknown} {
		if got, _, err := record(func(a *Alert) { a.Severity = severity }); err != nil || got.Severity != severity {
			t.Errorf("the severity %q gives %q and the error %v", severity, got.Severity, err)
		}
	}
	if got, _, err := record(func(a *Alert) { a.State = StateResolved }); err != nil || got.State != StateResolved {
		t.Errorf("the state %q gives %q and the error %v", StateResolved, got.State, err)
	}
}

// nameFields is each name of the record that is held to the limit of a name,
// with the name that the list of changed fields has for it.
var nameFields = []struct {
	name  string
	limit int
	set   func(*Alert, string)
	read  func(Alert) string
}{
	{"target.project", MaxNameRunes, func(a *Alert, s string) { a.Target.Project = s }, func(a Alert) string { return a.Target.Project }},
	{"target.location", MaxNameRunes, func(a *Alert, s string) { a.Target.Location = s }, func(a Alert) string { return a.Target.Location }},
	{"target.cluster", MaxNameRunes, func(a *Alert, s string) { a.Target.Cluster = s }, func(a Alert) string { return a.Target.Cluster }},
	{"target.namespace", MaxNameRunes, func(a *Alert, s string) { a.Target.Namespace = s }, func(a Alert) string { return a.Target.Namespace }},
	{"target.workload", MaxNameRunes, func(a *Alert, s string) { a.Target.Workload = s }, func(a Alert) string { return a.Target.Workload }},
	{"target.pod", MaxNameRunes, func(a *Alert, s string) { a.Target.Pod = s }, func(a Alert) string { return a.Target.Pod }},
	{"source.site", MaxNameRunes, func(a *Alert, s string) { a.Source.Site = s }, func(a Alert) string { return a.Source.Site }},
	{"source.monitorId", MaxNameRunes, func(a *Alert, s string) { a.Source.MonitorID = s }, func(a Alert) string { return a.Source.MonitorID }},
	{"source.incidentId", MaxNameRunes, func(a *Alert, s string) { a.Source.IncidentID = s }, func(a Alert) string { return a.Source.IncidentID }},
	{"source.url", MaxURLRunes, func(a *Alert, s string) { a.Source.URL = s }, func(a Alert) string { return a.Source.URL }},
}

// Each of the ten names has its own row: a value over its limit makes that
// field empty and no other, and the list names that field and no other. Each
// field has a text of its own here, so a wrong pair of a name and a field
// shows. A control character goes out of each name, and that alone is not in
// the list.
func TestEachNameIsHeldToItsLimitUnderItsOwnName(t *testing.T) {
	if len(nameFields) != 10 {
		t.Fatalf("%d name fields, want the six of the target and the four of the source", len(nameFields))
	}
	for i, f := range nameFields {
		got, changed, err := record(func(a *Alert) {
			for j, other := range nameFields {
				other.set(a, fmt.Sprintf("value-%d", j))
			}
			f.set(a, strings.Repeat("x", f.limit+1))
		})
		if err != nil {
			t.Fatalf("%s over its limit: %v", f.name, err)
		}
		if !reflect.DeepEqual(changed, []string{f.name}) {
			t.Errorf("%s over its limit: changed %q, want only %q", f.name, changed, f.name)
		}
		for j, other := range nameFields {
			want := fmt.Sprintf("value-%d", j)
			if j == i {
				want = ""
			}
			if text := other.read(got); text != want {
				t.Errorf("%s over its limit: %s is %q, want %q", f.name, other.name, text, want)
			}
		}

		got, changed, err = record(func(a *Alert) { f.set(a, "na\x00me\x1b-1\n") })
		if err != nil || f.read(got) != "name-1" || len(changed) != 0 {
			t.Errorf("%s with control characters: %q, changed %q, error %v", f.name, f.read(got), changed, err)
		}
	}
}

// The limits count characters, as the trigger ingress counts a prompt, and
// not bytes: a text of two-byte letters has the limit of a text of one-byte
// letters. This holds for each name, for the identifier of the episode, for
// a label key and its value, and for the encoded record.
func TestTheLimitsCountCharactersAndNotBytes(t *testing.T) {
	for _, f := range nameFields {
		atLimit := strings.Repeat("é", f.limit)
		if got, changed, err := record(func(a *Alert) { f.set(a, atLimit) }); err != nil || f.read(got) != atLimit || len(changed) != 0 {
			t.Errorf("%s of %d two-byte letters: %d bytes kept, changed %q, error %v", f.name, f.limit, len(f.read(got)), changed, err)
		}
	}

	id := strings.Repeat("é", MaxDedupeIDRunes)
	key := strings.Repeat("é", MaxLabelKeyRunes)
	value := strings.Repeat("é", MaxLabelValueRunes)
	got, changed, err := record(func(a *Alert) {
		a.DedupeID = id
		a.Labels = map[string]string{key: value}
	})
	if err != nil || got.DedupeID != id || got.Labels[key] != value || len(changed) != 0 {
		t.Errorf("a dedupeId, a label key and a label value of two-byte letters at their limits: changed %q, error %v", changed, err)
	}

	// An encoded record of more than MaxEncodedRunes bytes and fewer
	// characters keeps each label and its whole summary.
	labels := map[string]string{}
	for i := range MaxLabels {
		labels[fmt.Sprintf("label-%02d", i)] = value
	}
	got, changed, err = record(func(a *Alert) {
		a.Title, a.Summary = strings.Repeat("é", MaxTitleRunes), strings.Repeat("é", MaxSummaryRunes)
		a.Labels = labels
	})
	if err != nil {
		t.Fatalf("a record of two-byte letters: %v", err)
	}
	encoded, _ := Encode(got)
	if len(encoded) <= MaxEncodedRunes || utf8.RuneCountInString(encoded) > MaxEncodedRunes {
		t.Fatalf("the case must have over %d bytes and at most that many characters: %d bytes, %d characters", MaxEncodedRunes, len(encoded), utf8.RuneCountInString(encoded))
	}
	if len(got.Labels) != MaxLabels || got.Summary != strings.Repeat("é", MaxSummaryRunes) || len(changed) != 0 {
		t.Errorf("%d labels stay, the summary has %d characters, changed %q", len(got.Labels), utf8.RuneCountInString(got.Summary), changed)
	}
}

// An identifier that starts as a digest starts becomes a digest of itself, so
// that no identifier of a sender is the digest of another one.
func TestAnIdentifierThatStartsAsADigestBecomesADigest(t *testing.T) {
	digest, _, err := record(func(a *Alert) { a.DedupeID = "episode\n1" })
	if err != nil || !strings.HasPrefix(digest.DedupeID, "sha256:") {
		t.Fatalf("the control: dedupeId %q, error %v", digest.DedupeID, err)
	}
	for _, id := range []string{digest.DedupeID, "sha256:", "sha256:another-text"} {
		got, changed, err := record(func(a *Alert) { a.DedupeID = id })
		if err != nil {
			t.Fatalf("dedupeId %q: %v", id, err)
		}
		if got.DedupeID == id || got.DedupeID == digest.DedupeID || !strings.HasPrefix(got.DedupeID, "sha256:") {
			t.Errorf("dedupeId %q gives %q, want a digest of its own", id, got.DedupeID)
		}
		if !reflect.DeepEqual(changed, []string{"dedupeId"}) {
			t.Errorf("dedupeId %q: changed %q, want only dedupeId", id, changed)
		}
	}
	// A text that only holds the prefix further in stays.
	if got, changed, _ := record(func(a *Alert) { a.DedupeID = "episode-sha256:1" }); got.DedupeID != "episode-sha256:1" || len(changed) != 0 {
		t.Errorf("dedupeId %q, changed %q", got.DedupeID, changed)
	}
}

// The prompt limit of the trigger ingress is in another Go module, so the
// package has a copy of it. This test reads the declaration in that module's
// source, so that a change of the limit there turns it red.
func TestThePromptLimitIsTheOneOfTheTriggerIngress(t *testing.T) {
	source, err := os.ReadFile(filepath.Join("..", "..", "..", "a2a", "lib", "trigger_submit.go"))
	if err != nil {
		t.Fatalf("the source of the trigger ingress limit: %v", err)
	}
	found := regexp.MustCompile(`(?m)^\s*TriggerSubmitPromptMaxLen\s*=\s*(\d+)\s*$`).FindSubmatch(source)
	if found == nil {
		t.Fatal("the source has no declaration of TriggerSubmitPromptMaxLen")
	}
	limit, err := strconv.Atoi(string(found[1]))
	if err != nil || limit != triggerPromptMaxRunes {
		t.Errorf("the trigger ingress takes a prompt of %s characters, the package has %d", found[1], triggerPromptMaxRunes)
	}
	if MaxEncodedRunes*2 != triggerPromptMaxRunes {
		t.Errorf("the record takes %d characters, want half of %d", MaxEncodedRunes, triggerPromptMaxRunes)
	}
}
