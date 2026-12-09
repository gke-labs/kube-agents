/*
Copyright 2026 Google LLC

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

// PlatformAgent status.usage, as the console reads it: the operator's
// counters, readings, proposal origins, token and spend totals since install,
// the broker's top tools and the two activity timestamps.
//
// GET /api/environment carries the block for the feedback modal, so a bug
// report drafted here says the same about the install as "/feedback summary"
// in chat, and GET /api/insights reads the three totals so the banner's
// token and spend figures survive a LiteLLM restart. The field lists below are
// the decoder's allowlist, a copy of a2a/lib/feedbacksummary/summary.go's, and
// tests/test_web_console_usage_parity.py holds the two equal, as that file's
// own pin test holds it to agents/platform/scripts/feedback_summary.py. The
// decoder copies only the fields named here off the status: a field the
// operator adds later reaches the response once it is added to a list, never
// before, so a status field that one day holds a name cannot leak into a
// report. The render is lib/feedbacksummary's, the one the gateway's block is
// made of: its usage, tools and performance lines, less the latency note that
// points at the workstation script. The whole block is GET
// /api/feedback-summary's (feedback_summary.go). The totals are as of the
// operator's last poll of LiteLLM, so a live scrape can run ahead of them.

package main

import (
	"sort"
	"strconv"

	"github.com/gke-labs/kube-agents/a2a/lib/feedbacksummary"
)

const (
	// status.usage's three inference totals, in the order the gateway's
	// render reads them; the spend is in micro-dollars (usageMicrosPerUSD).
	usageInputTokensField  = "inputTokensTotal"
	usageOutputTokensField = "outputTokensTotal"
	usageSpendMicrosField  = "spendMicrosUSDTotal"
	usageMicrosPerUSD      = 1_000_000.0

	// status.usage.topTools, the broker's five most-invoked tool and
	// subcommand pairs since its pod started, and the row fields it carries.
	usageTopToolsKey         = "topTools"
	usageToolField           = "tool"
	usageToolSubcommandField = "subcommand"
	usageToolTotalField      = "total"

	// The timestamps and the interface list the block reads by name.
	usageLastActiveField       = "lastActiveTime"
	usageLastHumanActiveField  = "lastHumanActiveTime"
	usageActiveInterfacesField = "activeInterfaces"

	// What GET /api/insights says the banner's headline figures are:
	// the operator's totals since install off status.usage, or the sum of
	// the LiteLLM replicas' counters since each last restarted.
	usageSourcePlatformAgent = "platformagent"
	usageSourceLiteLLM       = "litellm"

	// What /api/environment says when the status carries no usage block:
	// the served CRD predates it, or the operator has not written it yet.
	usageAbsentReason = "the PlatformAgent status carries no usage block"
)

// usageCounters are the status.usage counters and readings the block prints,
// in its order. lib/feedbacksummary's usageSummaryCounters verbatim.
var usageCounters = []string{
	"clustersRegistered", "clustersMonitored", "chatMessagesInboundTotal", "sessionsTotal",
	"chatSessionsTotal", "toolExecutionsTotal", "toolExecutionsBlockedTotal", "brokerFailuresTotal",
	"eventsIngestedTotal", "chatTurnsErroredTotal", "backgroundTasksGaveUpTotal", "negativeFeedbackTotal",
	"remediationsProposedTotal", "remediationsMergedTotal", "proposalsAuthored", "remediationsOpen",
	"remediationsClosedUnmergedTotal", "proposalHumanTouches", "proposalsMergedUntouched",
	"peopleSeen7d", "peopleSeen30d",
}

// usageOriginFields are the nine proposal-origin readings, in the origin
// table's order; the block prints them as one line.
// lib/feedbacksummary's usageSummaryOriginFields verbatim.
var usageOriginFields = []string{
	"proposalsFromChat", "proposalsFromConsole", "proposalsFromApi", "proposalsFromEvent", "proposalsFromDrift",
	"proposalsFromAudit", "proposalsFromScheduled", "proposalsFromIssue", "proposalsFromOther",
}

// usageStockoutFields are the four stockout-investigator proposal readings;
// the block prints them as one line when present.
// lib/feedbacksummary's usageSummaryStockoutFields verbatim.
var usageStockoutFields = []string{
	"stockoutProposalsAuthored", "stockoutProposalsOpen", "stockoutProposalsMerged", "stockoutProposalsClosed",
}

// usageToolStatusOrder is the broker's outcome vocabulary in the order a
// tools row prints its breakdown, and the row's field names.
// lib/feedbacksummary's usageSummaryToolStatusOrder verbatim.
var usageToolStatusOrder = []string{"success", "error", "blocked", "busy", "abandoned"}

// usageTotalFields are the three totals, in the render's order.
var usageTotalFields = []string{usageInputTokensField, usageOutputTokensField, usageSpendMicrosField}

// usageTimestampFields are the two activity timestamps the block prints.
var usageTimestampFields = []string{usageLastActiveField, usageLastHumanActiveField}

// usageStatus is status.usage as the console carries it.
type usageStatus struct {
	// Fields holds the allowlisted status.usage fields as the status spells
	// them: integers, the two RFC 3339 timestamps, the interface words and the
	// topTools rows. Nothing else is copied.
	Fields map[string]any `json:"fields"`
	// Lines is the summary block's usage, tools and performance lines.
	Lines []string `json:"lines"`
}

// usageTotals are the three totals read off status.usage, when present.
type usageTotals struct {
	InputTokens    int64
	OutputTokens   int64
	SpendMicrosUSD int64
}

// usageAsInt reads a status number as the gateway does: the API serves
// integers, a JSON decode yields float64, and a string is a quoted number.
func usageAsInt(v any) int64 {
	switch n := v.(type) {
	case int64:
		return n
	case int:
		return int64(n)
	case float64:
		return int64(n)
	case string:
		i, _ := strconv.ParseInt(n, 10, 64)
		return i
	}
	return 0
}

func usageAsString(v any) string {
	s, _ := v.(string)
	return s
}

// decodeUsage copies the allowlisted fields off a decoded status.usage. A
// counter, reading, origin or total is kept as an integer when present; a
// timestamp as a string; activeInterfaces as its string items; topTools as
// rows of the tool, subcommand, total and the outcome fields. A key outside
// the lists, whatever it holds, is dropped. A nil status (the key was absent)
// yields nil.
func decodeUsage(raw map[string]any) map[string]any {
	if raw == nil {
		return nil
	}
	out := map[string]any{}
	for _, lists := range [][]string{usageCounters, usageOriginFields, usageStockoutFields, usageTotalFields} {
		for _, field := range lists {
			if v, ok := raw[field]; ok && v != nil {
				out[field] = usageAsInt(v)
			}
		}
	}
	for _, field := range usageTimestampFields {
		if s := usageAsString(raw[field]); s != "" {
			out[field] = s
		}
	}
	if items, ok := raw[usageActiveInterfacesField].([]any); ok {
		interfaces := []string{}
		for _, item := range items {
			if s := usageAsString(item); s != "" {
				interfaces = append(interfaces, s)
			}
		}
		out[usageActiveInterfacesField] = interfaces
	}
	if items, ok := raw[usageTopToolsKey].([]any); ok {
		rows := []map[string]any{}
		for _, item := range items {
			entry, ok := item.(map[string]any)
			if !ok {
				continue
			}
			row := map[string]any{
				usageToolField:           usageAsString(entry[usageToolField]),
				usageToolSubcommandField: usageAsString(entry[usageToolSubcommandField]),
				usageToolTotalField:      usageAsInt(entry[usageToolTotalField]),
			}
			for _, status := range usageToolStatusOrder {
				if v, ok := entry[status]; ok && v != nil {
					row[status] = usageAsInt(v)
				}
			}
			rows = append(rows, row)
		}
		out[usageTopToolsKey] = rows
	}
	return out
}

// usageTotalsOf returns the three totals off a decoded status and whether any
// of them is present. The operator omits a zero, so an install that has not
// been polled yet, or has used no tokens, has none.
func usageTotalsOf(fields map[string]any) (usageTotals, bool) {
	var t usageTotals
	present := false
	for _, field := range usageTotalFields {
		if _, ok := fields[field]; ok {
			present = true
		}
	}
	if !present {
		return t, false
	}
	t.InputTokens = usageAsInt(fields[usageInputTokensField])
	t.OutputTokens = usageAsInt(fields[usageOutputTokensField])
	t.SpendMicrosUSD = usageAsInt(fields[usageSpendMicrosField])
	return t, true
}

// renderUsageLines prints the decoded status as the summary block's usage,
// tools and performance sections, through the one render the gateway's block
// uses. The render reads status.usage as the API serves it, so the decoded
// rows go back to that shape; everything else it reads by name off the map.
func renderUsageLines(fields map[string]any) []string {
	usage := make(map[string]any, len(fields))
	for field, value := range fields {
		usage[field] = value
	}
	if rows, ok := fields[usageTopToolsKey].([]map[string]any); ok {
		items := make([]any, 0, len(rows))
		for _, row := range rows {
			items = append(items, row)
		}
		usage[usageTopToolsKey] = items
	}
	return feedbacksummary.UsageLines(usage)
}

// newUsageStatus decodes and renders status.usage; nil when the status
// carries no usage block.
func newUsageStatus(raw map[string]any) *usageStatus {
	fields := decodeUsage(raw)
	if fields == nil {
		return nil
	}
	if interfaces, ok := fields[usageActiveInterfacesField].([]string); ok {
		sort.Strings(interfaces)
	}
	return &usageStatus{Fields: fields, Lines: renderUsageLines(fields)}
}
