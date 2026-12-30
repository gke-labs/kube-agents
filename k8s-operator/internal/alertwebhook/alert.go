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

// Package alertwebhook holds the normalized alert of
// docs/designs/inbound-alert-webhook.md ("4. The normalized alert"): the
// record (Alert) and the rules that hold a record to its limits (Normalize).
// It also has the key rules of an incident ("5. The incident key"): what one
// record of one sender does (IncidentRules).
//
// It has two parsers, which read the notice of a sender into a record and
// give the record to Normalize: ParseGeneric for the generic format, and
// ParseCloudMonitoring for a Cloud Monitoring notice. For each other sender,
// its caller reads a notice into a record and gives the record to Normalize.
// It is a library: it reads no network, no file and no environment.
//
// The text of a notice comes from outside the install. Normalize cleans each
// text: control and format characters go out, each white space character
// becomes a plain space, and the spaces at the two ends go. Then it holds
// each field to a limit:
//
//   - A free text (the title, the summary, a label value) over its limit is
//     cut, and the cut text ends with CutMarker.
//   - A name or an identifier is never cut, because a cut name is the name
//     of another thing. The identifier of the episode (dedupeId) is also
//     never kept in a changed form: a dedupeId that is over its limit, that
//     the clean would change, or that starts as a digest starts, becomes a
//     digest of the whole identifier as it came, so two identifiers never
//     become one. A dedupeId with no character left after the clean names
//     no episode, and Normalize refuses its record. Each other name over its
//     limit (a field of the target or of the source) becomes empty.
//   - A label map over MaxLabels keeps the first labels in key order. A
//     label is left out when its key is empty or over its limit, or when its
//     key is the key of another label after the clean.
//   - When the encoded record is still over MaxEncodedRunes, labels go from
//     the end of the key order, and then the summary gets shorter.
//
// Normalize returns, beside the record, the names of the fields that it
// changed in one of these ways, sorted. The record has no field for them.
//
// The limits make a record short. They do not make its text safe to follow:
// a caller that puts the record into a prompt still puts it into the wrapper
// for untrusted text.
package alertwebhook

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"slices"
	"sort"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"k8s.io/apimachinery/pkg/util/validation"
)

const (
	// Schema is the schema name of the normalized alert.
	Schema = "kube-agents.alert/v1"

	// StateFiring and StateResolved are the two states of a record.
	StateFiring   = "firing"
	StateResolved = "resolved"

	// The four severities of a record.
	SeverityCritical = "critical"
	SeverityWarning  = "warning"
	SeverityInfo     = "info"
	SeverityUnknown  = "unknown"

	// MaxSenderLen is the limit of a sender name, which is also a
	// DNS-1123 label (the design, "4. The normalized alert").
	MaxSenderLen = 40
	// MaxFormatLen is the limit of a format name, which is a DNS-1123 label
	// too. The design names five formats, and each one is such a label.
	MaxFormatLen = 40

	// The limits of the fields, in characters (runes), as the trigger
	// ingress counts a prompt.
	MaxTitleRunes      = 200
	MaxSummaryRunes    = 1500
	MaxDedupeIDRunes   = 256
	MaxLabels          = 24
	MaxLabelKeyRunes   = 63
	MaxLabelValueRunes = 128
	// MaxNameRunes holds each field of the target, and the monitor and
	// incident identifiers and the site of the source: the longest
	// Kubernetes object name.
	MaxNameRunes = 253
	MaxURLRunes  = 512

	// triggerPromptMaxRunes is the prompt limit of the trigger ingress
	// (TriggerSubmitPromptMaxLen in a2a/lib/trigger_submit.go). That file is
	// in another Go module, so the value is written here.
	triggerPromptMaxRunes = 16384
	// MaxEncodedRunes is the limit of a record of Normalize as Encode writes
	// it. The task text and the record together must fit the prompt limit:
	// the record takes half at most.
	MaxEncodedRunes = triggerPromptMaxRunes / 2

	// CutMarker ends a free text that was cut. It is inside the limit of
	// the field.
	CutMarker = " [cut]"

	// dedupeDigestPrefix starts a dedupeId that stands for an identifier
	// that the record cannot hold as it came: the SHA-256 of the whole
	// identifier, in hex.
	dedupeDigestPrefix = "sha256:"

	// summaryCutStep is how many characters the summary loses in one step
	// while the encoded record is over MaxEncodedRunes.
	summaryCutStep = 100

	// maxStartYear is the last year that an RFC 3339 time can name.
	maxStartYear = 9999

	// The names of the fields in the list of changed fields: the JSON names
	// of the record, with the name of the object in front for a field of the
	// target or of the source.
	fieldTitle            = "title"
	fieldSummary          = "summary"
	fieldDedupeID         = "dedupeId"
	fieldLabels           = "labels"
	fieldTargetProject    = "target.project"
	fieldTargetLocation   = "target.location"
	fieldTargetCluster    = "target.cluster"
	fieldTargetNamespace  = "target.namespace"
	fieldTargetWorkload   = "target.workload"
	fieldTargetPod        = "target.pod"
	fieldSourceSite       = "source.site"
	fieldSourceMonitorID  = "source.monitorId"
	fieldSourceIncidentID = "source.incidentId"
	fieldSourceURL        = "source.url"
)

// Alert is the normalized alert.
type Alert struct {
	Schema   string            `json:"schema"`
	Sender   string            `json:"sender"`
	Format   string            `json:"format"`
	State    string            `json:"state"`
	DedupeID string            `json:"dedupeId"`
	Title    string            `json:"title"`
	Summary  string            `json:"summary"`
	Severity string            `json:"severity"`
	StartsAt string            `json:"startsAt"`
	Labels   map[string]string `json:"labels"`
	Target   Target            `json:"target"`
	Source   Source            `json:"source"`
}

// Target names where the alert is.
type Target struct {
	Project   string `json:"project"`
	Location  string `json:"location"`
	Cluster   string `json:"cluster"`
	Namespace string `json:"namespace"`
	Workload  string `json:"workload"`
	Pod       string `json:"pod"`
}

// Source holds the identifiers that a later read of the source needs.
type Source struct {
	Site       string `json:"site"`
	MonitorID  string `json:"monitorId"`
	IncidentID string `json:"incidentId"`
	URL        string `json:"url"`
}

// Encode is the record as compact JSON, with the keys of a map in order and
// no HTML escape. It is the form whose length Normalize holds to
// MaxEncodedRunes; Encode itself checks no length.
func Encode(a Alert) (string, error) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(a); err != nil {
		return "", err
	}
	return strings.TrimSuffix(buf.String(), "\n"), nil
}

// validSender reports an error for a sender name that is no DNS-1123 label
// of MaxSenderLen characters at most. The caller gives the name: it is never
// a text of a notice.
func validSender(sender string) error {
	if len(sender) > MaxSenderLen || len(validation.IsDNS1123Label(sender)) > 0 {
		return fmt.Errorf("the sender name is no DNS-1123 label of %d characters at most", MaxSenderLen)
	}
	return nil
}

// validFormat reports an error for a format name that is no DNS-1123 label
// of MaxFormatLen characters at most. The caller gives this name too.
func validFormat(format string) error {
	if len(format) > MaxFormatLen || len(validation.IsDNS1123Label(format)) > 0 {
		return fmt.Errorf("the format name is no DNS-1123 label of %d characters at most", MaxFormatLen)
	}
	return nil
}

// clean removes each control character and each format character from s.
// Each white space character (a line end, a tab, a line or paragraph
// separator, a no-break space) becomes one plain space, so that two words do
// not become one. Spaces at the two ends go. A byte that is no UTF-8 becomes
// U+FFFD, the character that a JSON decoder writes in its place.
func clean(s string) string {
	var b strings.Builder
	for _, r := range s {
		switch {
		case unicode.IsSpace(r):
			b.WriteRune(' ')
		case unicode.IsControl(r), unicode.Is(unicode.Cf, r):
		default:
			b.WriteRune(r)
		}
	}
	return strings.TrimSpace(b.String())
}

// cutText is s held to limit characters: a longer s keeps its start and
// ends with CutMarker. The second result says that it was cut.
func cutText(s string, limit int) (string, bool) {
	if utf8.RuneCountInString(s) <= limit {
		return s, false
	}
	keep := limit - utf8.RuneCountInString(CutMarker)
	return strings.TrimRight(string([]rune(s)[:keep]), " ") + CutMarker, true
}

// nameOrEmpty is s, or "" when s is over limit characters: a name is not cut.
func nameOrEmpty(s string, limit int) (string, bool) {
	if utf8.RuneCountInString(s) <= limit {
		return s, false
	}
	return "", true
}

// holdToLimits cleans each text of a and holds a to the limits of the
// package. It returns the record and the sorted names of the fields that it
// changed to hold a limit, and of a dedupeId that became a digest. It does
// not check the state, the severity or the start time: Normalize does,
// before it.
func holdToLimits(a Alert) (Alert, []string, error) {
	changed := map[string]bool{}
	note := func(name string, did bool) {
		if did {
			changed[name] = true
		}
	}
	var did bool

	a.Title, did = cutText(clean(a.Title), MaxTitleRunes)
	note(fieldTitle, did)
	a.Summary, did = cutText(clean(a.Summary), MaxSummaryRunes)
	note(fieldSummary, did)

	// The identifier of the episode stays as it came, or it becomes a digest
	// of what came: an identifier that the clean changed can be the
	// identifier of another episode. An identifier that starts as a digest
	// starts becomes a digest too, so that no identifier is the digest of
	// another one. An identifier with no character left after the clean names
	// no episode.
	switch id := clean(a.DedupeID); {
	case id == "":
		a.DedupeID = ""
	case id != a.DedupeID || utf8.RuneCountInString(id) > MaxDedupeIDRunes || strings.HasPrefix(id, dedupeDigestPrefix):
		sum := sha256.Sum256([]byte(a.DedupeID))
		a.DedupeID = dedupeDigestPrefix + hex.EncodeToString(sum[:])
		note(fieldDedupeID, true)
	}

	for _, f := range []struct {
		name  string
		value *string
		limit int
	}{
		{fieldTargetProject, &a.Target.Project, MaxNameRunes},
		{fieldTargetLocation, &a.Target.Location, MaxNameRunes},
		{fieldTargetCluster, &a.Target.Cluster, MaxNameRunes},
		{fieldTargetNamespace, &a.Target.Namespace, MaxNameRunes},
		{fieldTargetWorkload, &a.Target.Workload, MaxNameRunes},
		{fieldTargetPod, &a.Target.Pod, MaxNameRunes},
		{fieldSourceSite, &a.Source.Site, MaxNameRunes},
		{fieldSourceMonitorID, &a.Source.MonitorID, MaxNameRunes},
		{fieldSourceIncidentID, &a.Source.IncidentID, MaxNameRunes},
		{fieldSourceURL, &a.Source.URL, MaxURLRunes},
	} {
		*f.value, did = nameOrEmpty(clean(*f.value), f.limit)
		note(f.name, did)
	}

	a.Labels, did = normalizeLabels(a.Labels)
	note(fieldLabels, did)

	fitted, err := fitEncoded(&a)
	if err != nil {
		return Alert{}, nil, err
	}
	for _, name := range fitted {
		changed[name] = true
	}

	names := make([]string, 0, len(changed))
	for name := range changed {
		names = append(names, name)
	}
	sort.Strings(names)
	return a, names, nil
}

// normalizeLabels cleans the keys and the values of labels. It leaves out a
// label whose key is empty or over MaxLabelKeyRunes, cuts a value over
// MaxLabelValueRunes, and keeps the first MaxLabels labels in key order.
// When two keys are one key after the clean, a key that the clean does not
// change wins; among keys that it changes, the first in their sorted order
// wins. The result is never nil.
func normalizeLabels(labels map[string]string) (map[string]string, bool) {
	changed := false
	keys := make([]string, 0, len(labels))
	for key := range labels {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	out := make(map[string]string, min(len(keys), MaxLabels))
	for _, unchanged := range []bool{true, false} {
		for _, raw := range keys {
			key := clean(raw)
			if (key == raw) != unchanged {
				continue
			}
			if key == "" || utf8.RuneCountInString(key) > MaxLabelKeyRunes {
				changed = true
				continue
			}
			if _, there := out[key]; there {
				changed = true
				continue
			}
			value, cut := cutText(clean(labels[raw]), MaxLabelValueRunes)
			changed = changed || cut
			out[key] = value
		}
	}
	if len(out) > MaxLabels {
		kept := make([]string, 0, len(out))
		for key := range out {
			kept = append(kept, key)
		}
		sort.Strings(kept)
		for _, key := range kept[MaxLabels:] {
			delete(out, key)
		}
		changed = true
	}
	return out, changed
}

// fitEncoded holds the encoded record to MaxEncodedRunes: it takes labels
// away from the end of the key order, and then makes the summary shorter. It
// returns the names of the fields that it changed. A record that Normalize
// checked fits with no label and no summary, so the error is for a record
// that did not come through Normalize.
func fitEncoded(a *Alert) ([]string, error) {
	var changed []string
	for {
		encoded, err := Encode(*a)
		if err != nil {
			return nil, err
		}
		if utf8.RuneCountInString(encoded) <= MaxEncodedRunes {
			return changed, nil
		}
		switch {
		case len(a.Labels) > 0:
			keys := make([]string, 0, len(a.Labels))
			for key := range a.Labels {
				keys = append(keys, key)
			}
			delete(a.Labels, slices.Max(keys))
			if !slices.Contains(changed, fieldLabels) {
				changed = append(changed, fieldLabels)
			}
		case a.Summary != "":
			keep := utf8.RuneCountInString(a.Summary) - summaryCutStep
			if keep <= utf8.RuneCountInString(CutMarker) {
				a.Summary = ""
			} else {
				a.Summary, _ = cutText(a.Summary, keep)
			}
			if !slices.Contains(changed, fieldSummary) {
				changed = append(changed, fieldSummary)
			}
		default:
			return nil, fmt.Errorf("the record does not fit %d characters", MaxEncodedRunes)
		}
	}
}

// Normalize is a, a record that a caller read from the notice of a sender,
// as the normalized alert: checked, with the schema of the package, cleaned
// and held to the limits of the package (the package comment says how).
// sender is the name of the sender and format the name of its format; the
// caller gives the two, and what a has in these two fields and in its schema
// is dropped. The label map of the result is never nil.
//
// The checks, each with an error of its own: sender and format are DNS-1123
// labels of MaxSenderLen and MaxFormatLen characters at most; the state is
// one of the two states and the severity one of the four severities; the
// start time is empty or a time that the RFC 3339 layout of the time package
// reads; the record names an episode (dedupeId). The state, the severity and
// the start time are checked before the limits, so that a wrong value of any
// length gets its own error. A start time is written in UTC, in whole
// seconds.
//
// The second result is the sorted names of the fields that Normalize changed
// to hold a limit, and of a dedupeId that became a digest, by their JSON
// names, with "target." or "source." in front for a field of these two
// objects. A field from which the clean only took characters is not named.
func Normalize(a Alert, sender, format string) (Alert, []string, error) {
	if err := validSender(sender); err != nil {
		return Alert{}, nil, err
	}
	if err := validFormat(format); err != nil {
		return Alert{}, nil, err
	}
	if a.State != StateFiring && a.State != StateResolved {
		return Alert{}, nil, fmt.Errorf("the state is not %q or %q", StateFiring, StateResolved)
	}
	switch a.Severity {
	case SeverityCritical, SeverityWarning, SeverityInfo, SeverityUnknown:
	default:
		return Alert{}, nil, fmt.Errorf("the severity is not one of the four severities")
	}
	if a.StartsAt != "" {
		at, err := time.Parse(time.RFC3339, a.StartsAt)
		// A time near the first or the last year can leave the years of
		// RFC 3339 when it goes to UTC.
		if err != nil || at.UTC().Year() < 0 || at.UTC().Year() > maxStartYear {
			return Alert{}, nil, fmt.Errorf("startsAt is no RFC 3339 time")
		}
		a.StartsAt = at.UTC().Format(time.RFC3339)
	}
	a.Schema, a.Sender, a.Format = Schema, sender, format
	a, changed, err := holdToLimits(a)
	if err != nil {
		return Alert{}, nil, err
	}
	if a.DedupeID == "" {
		return Alert{}, nil, fmt.Errorf("the record names no episode: dedupeId is empty")
	}
	return a, changed, nil
}
