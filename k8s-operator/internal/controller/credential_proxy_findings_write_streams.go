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
	"regexp"
	"strings"
)

// The broker's table of streams for findings writes
// (docs/designs/platform-as-profile-state-homes.md, the row "The table of
// streams", and question 4). A table of its own, versioned: the broker reads
// an absent table, an unknown version or an unknown column as no queue write.
// The rows come from the operator's built-in table alone, never from an
// AgentSchedule object or a value: one row for each live built-in row whose
// FindingsQueue names a verb. A canary row gets none, whatever it declares.
const (
	// credentialProxyFindingsWriteStreamsEnv carries the table to the broker.
	// Rendered on the broker alone and reserved in mergeCredentialProxyEnv; the
	// agent, agent-api-auth and the shell sandbox get no copy.
	credentialProxyFindingsWriteStreamsEnv = "CREDENTIAL_PROXY_FINDINGS_WRITE_STREAMS" // #nosec G101 -- Environment variable name, not hardcoded credentials
	// findingsWriteStreamsVersion is the one version the broker reads.
	findingsWriteStreamsVersion = 1
	// findingsWriteStreamNameMax is the broker's longest stream, a schedule
	// name (credential_proxy.py UNATTENDED_WRITE_SCHEDULE_NAME_MAX).
	findingsWriteStreamNameMax = 63
	// The two verbs the broker routes, by its names for them
	// (credential_proxy.py FINDINGS_WRITE_VERBS).
	findingsWriteVerbSurfaced      = "surfaced"
	findingsWriteVerbExpireSnoozes = "expire-snoozes"
)

var (
	// findingsWriteStreamRE is the broker's form of a stream
	// (credential_proxy.py _REPORT_AUDIT_ID), matched whole.
	findingsWriteStreamRE = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$`)
	// findingsWritePublisherRE is a publisher in the findings listener's
	// segment form (credential_proxy.py _FINDINGS_PUBLISHER).
	findingsWritePublisherRE = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9._-]{0,98}[a-z0-9])?$`)
	findingsWriteVerbs       = map[string]bool{findingsWriteVerbSurfaced: true, findingsWriteVerbExpireSnoozes: true}
)

// findingsWriteStreamsRowValid reports whether a row renders: a stream the
// broker reads as one, each verb one the broker routes and named once, a
// publisher in the listener's segment form, no surfaced mark beside a source,
// and no snooze expiry beside a source. The broker holds a mark to a row's
// source only by Session KV's source parameter, which it does not forward, so
// it refuses such a mark (findings.write.source); the operator renders no such
// row at all. A row
// that does not pass is dropped alone, as a reserved env entry is, so it never
// reaches the broker, which reads a table with one bad row as no table.
func findingsWriteStreamsRowValid(stream string, queue *builtinFindingsQueueRow) bool {
	if len(stream) > findingsWriteStreamNameMax || !findingsWriteStreamRE.MatchString(stream) {
		return false
	}
	if !findingsWritePublisherRE.MatchString(queue.Publisher) {
		return false
	}
	seen := map[string]bool{}
	for _, verb := range queue.Verbs {
		if !findingsWriteVerbs[verb] || seen[verb] {
			return false
		}
		seen[verb] = true
	}
	if seen[findingsWriteVerbSurfaced] && queue.Source != "" {
		return false
	}
	// The snooze expiry changes rows of each source, so a row that names a
	// source never gets it: docs/designs/platform-as-profile-state-homes.md,
	// "Only the row of the nudge gets it" (the verbs, ~319), and "The row of
	// the nudge names no source" (question 5, decided on 2026-12-16).
	if seen[findingsWriteVerbExpireSnoozes] && queue.Source != "" {
		return false
	}
	return true
}

// builtinFindingsQueueRow is a built-in row's queue verbs: the writes to the
// findings queue its runs may make (by the broker's names for them, such as
// "surfaced" and "expire-snoozes"), the publisher those writes act as, and the
// source and check family the row names, if any.
type builtinFindingsQueueRow struct {
	Verbs       []string
	Publisher   string
	Source      string
	CheckFamily string
}

// findingsWriteStreamsRow is one row as the broker reads it: exactly these
// four columns.
type findingsWriteStreamsRow struct {
	Verbs       []string `json:"verbs"`
	Publisher   string   `json:"publisher"`
	Source      string   `json:"source"`
	CheckFamily string   `json:"checkFamily"`
}

type findingsWriteStreamsDocument struct {
	Version int                                `json:"version"`
	Rows    map[string]findingsWriteStreamsRow `json:"rows"`
}

// findingsWriteStreamsTable renders the broker's table of streams from the
// built-in rows: one row, keyed by the row's name (its stream), for each row
// that is live (neither marked Canary nor named with builtinCanarySuffix) and
// whose FindingsQueue names at least one verb and passes
// findingsWriteStreamsRowValid, and whose publisher no other such row names.
// With no such row it is the empty table, which writes nothing.
func findingsWriteStreamsTable(rows []builtinSchedule) string {
	document := findingsWriteStreamsDocument{Version: findingsWriteStreamsVersion, Rows: map[string]findingsWriteStreamsRow{}}
	candidates := make([]builtinSchedule, 0, len(rows))
	publishers := map[string]int{}
	for _, row := range rows {
		queue := row.FindingsQueue
		if queue == nil || len(queue.Verbs) == 0 || row.Canary || strings.HasSuffix(row.Name, builtinCanarySuffix) {
			continue
		}
		if !findingsWriteStreamsRowValid(row.Name, queue) {
			continue
		}
		candidates = append(candidates, row)
		publishers[queue.Publisher]++
	}
	for _, row := range candidates {
		queue := row.FindingsQueue
		// A stream acts only as the publisher that its own row names, so no two
		// rows name one publisher: docs/designs/platform-as-profile-state-homes.md,
		// question 5, "A stream acts only as the publisher that its own row
		// names" and "a stream must not name a publisher that is not its own".
		// Both rows are dropped, not the later one, so the render does not hang
		// on the order of the built-in table. Only rows that would render are
		// counted: a canary or a row dropped above takes no live row with it.
		if publishers[queue.Publisher] > 1 {
			continue
		}
		document.Rows[row.Name] = findingsWriteStreamsRow{
			Verbs:       append([]string(nil), queue.Verbs...),
			Publisher:   queue.Publisher,
			Source:      queue.Source,
			CheckFamily: queue.CheckFamily,
		}
	}
	// A struct of strings and a map of them cannot fail to marshal; the map's
	// keys come out sorted, so the render is stable.
	table, _ := json.Marshal(document)
	return string(table)
}
