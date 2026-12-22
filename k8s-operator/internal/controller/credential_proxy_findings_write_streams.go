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
)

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
// whose FindingsQueue names at least one verb. With no such row it is the
// empty table, which writes nothing.
func findingsWriteStreamsTable(rows []builtinSchedule) string {
	document := findingsWriteStreamsDocument{Version: findingsWriteStreamsVersion, Rows: map[string]findingsWriteStreamsRow{}}
	for _, row := range rows {
		queue := row.FindingsQueue
		if queue == nil || len(queue.Verbs) == 0 || row.Canary || strings.HasSuffix(row.Name, builtinCanarySuffix) {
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
