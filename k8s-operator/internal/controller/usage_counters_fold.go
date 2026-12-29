// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package controller

import (
	"slices"
	"sort"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// The accumulator behind status.usage's counters: pure functions over the
// document the poller keeps in the CR's ConfigMap, so that every branch of the
// design's resets section (docs/designs/usage-counters-producer.md) is a test
// that needs no socket and no API server. usage_counters_poller.go reads and
// writes the document; usage_counters_scrape.go produces the samples.

const (
	// usageDeltaCeiling bounds what one pod's body may add to one counter in
	// one poll, on every adding branch and whatever the gap since the pod was
	// last counted. Sized to what a listener could plausibly count in one
	// usageCountersPollInterval rather than in a pod's lifetime: ten thousand
	// in five minutes is thirty-three commands or accepted events a second,
	// past any honest broker, whose command slots serialise the sandbox's
	// calls, and any honest watcher, whose daemon drops alerts on a daily
	// ceiling far below it. A body whose addition would exceed it is refused
	// with the baseline advanced, so an honest burst past it costs that
	// interval's count once, and a body that is not the listener's can raise
	// a total by at most this much per poll. The three inference totals take
	// their own ceilings (usageDeltaCeilingFor): a model call bills thousands
	// of tokens, and one five-minute interval of a busy install is millions.
	usageDeltaCeiling int64 = 10000
	// usageTokenDeltaCeiling bounds what one LiteLLM pod's body may add to a
	// token total in one poll: a hundred million tokens in five minutes is
	// three hundred thousand a second, past what any model the install can
	// reach bills through one gateway pod, so an honest interval always
	// folds, and a body that is not LiteLLM's can raise a token total by at
	// most this much per poll.
	usageTokenDeltaCeiling int64 = 100_000_000
	// usageSpendDeltaCeiling bounds what one LiteLLM pod's body may add to
	// the spend total in one poll, in micro-dollars: a thousand dollars in
	// five minutes, the same reasoning at the price of the dearest model.
	usageSpendDeltaCeiling int64 = 1_000_000_000
	// usageTotalCeiling is the read-back bound on a stored total: the largest
	// integer a float64 holds exactly. The operator keeps a total as an int64
	// end to end, but a reader that decodes the CR's JSON untyped, a dynamic
	// client, jq, a collector in another language, gets a float64, and under
	// this bound the number it reads is the number written. It is far below
	// the int64 headroom the status field has, so a document a namespace
	// editor raised can neither overflow the status patch nor wrap on the
	// next add. A document past it is treated as absent.
	usageTotalCeiling int64 = 1 << 53
	// usageDocumentVersion is the document's layout. A later layout changes
	// it, so that an older document is migrated where the layout allows
	// (migrateUsageDocument) and re-seeded rather than read wrong otherwise.
	// Version 2 keys the pod entries by pod UID and counter, since the broker
	// pod feeds several counters from one body; version 1 keyed them by pod UID.
	usageDocumentVersion         = 2
	usageDocumentVersionPodKeyed = 1

	// The counters the document keeps, named for the status fields they
	// project to, so the JSON reads beside the status.
	usageCounterToolExecutions        = "toolExecutionsTotal"
	usageCounterEventsIngested        = "eventsIngestedTotal"
	usageCounterRemediationsProposed  = "remediationsProposedTotal"
	usageCounterChatMessagesInbound   = "chatMessagesInboundTotal"
	usageCounterBrokerFailures        = "brokerFailuresTotal"
	usageCounterChatTurnsErrored      = "chatTurnsErroredTotal"
	usageCounterBackgroundTasksGaveUp = "backgroundTasksGaveUpTotal"
	usageCounterNegativeFeedback      = "negativeFeedbackTotal"
	usageCounterPositiveFeedback      = "positiveFeedbackTotal"
	// The two ratings of the posts the agent made on its own (alerts and
	// scheduled or audit reports), kept apart from the answer ratings above.
	usageCounterAutonomousNegativeFeedback = "autonomousNegativeFeedbackTotal"
	usageCounterAutonomousPositiveFeedback = "autonomousPositiveFeedbackTotal"
	// The three inference totals, read from the LiteLLM pods: the tokens in
	// and out, and the spend in micro-dollars (usageSpendMicrosPerUSD).
	usageCounterInputTokens  = "inputTokensTotal"
	usageCounterOutputTokens = "outputTokensTotal"
	usageCounterSpendMicros  = "spendMicrosUSDTotal"
	// The two ComputeClass stockout report totals, read from the A2A gateway's
	// event_reports_total under trigger event-watcher/ccc-stockout.
	usageCounterStockoutReportsPosted       = "stockoutReportsPostedTotal"
	usageCounterStockoutReportsStoredNoHome = "stockoutReportsStoredNoHomeTotal"
	// The two counters an earlier release kept for the proposals merged and
	// closed unmerged, which are readings now (usageReadingSpecs): a document
	// that carries them has their totals and pod entries dropped on read
	// (migrateUsageDocument). Named for the fields they projected to.
	usageCounterRemediationsMerged         = usageExportRemediationsMerged
	usageCounterRemediationsClosedUnmerged = usageExportRemediationsClosedUnmerged
	// sessionsTotal is two document counters, because its halves aggregate
	// differently (usageAggregationFor): the sessions the watcher opens for
	// triage, read on every gateway replica over the same event stream, and
	// the sessions the chat gateways open for conversations, each listener
	// counting its own. The status field is their sum
	// (usageStatusFieldSessions); neither name is a status field.
	usageCounterSessionsTriage = "sessionsTriage"
	usageCounterSessionsChat   = "sessionsChat"
	// usageStatusFieldSessions is the status field the two sessions
	// counters project to, and the name the Warning for a failed listener
	// carries. The field is in status.usage's first schema, so it has no
	// pruning record of its own.
	usageStatusFieldSessions = "sessionsTotal"
	// usageStatusFieldChatSessions is the status field the chat half alone
	// projects to, and its pruning record's key: it arrived after the first
	// schema, and usageExportFieldsOfRecord maps a record named for its
	// field to that field.
	usageStatusFieldChatSessions      = "chatSessionsTotal"
	usageCounterToolExecutionsBlocked = "toolExecutionsBlockedTotal"
	// usageCounterPRsScannedForMemory is the broker's count of pull requests
	// fetched from a forge for decision-memory scanning.
	usageCounterPRsScannedForMemory = "prsScannedForMemoryTotal"
	// usagePodEntryKeySeparator joins a pod UID and a counter into an entry
	// key; a UID carries no slash.
	usagePodEntryKeySeparator = "/"
)

var (
	// usageGatewayCounters, usageChatCounters and usageBrokerCounters are the
	// counters each pod group's body feeds, in the order the stub source hands
	// samples out.
	usageGatewayCounters = []string{usageCounterEventsIngested, usageCounterSessionsTriage}
	usageChatCounters    = []string{usageCounterChatMessagesInbound, usageCounterSessionsChat, usageCounterChatTurnsErrored, usageCounterBackgroundTasksGaveUp, usageCounterNegativeFeedback}
	// usageA2AChatCounters are the counters the A2A gateway's body feeds: the
	// chat counter, the chat sessions, the errored turns, the two answer
	// ratings, the two post ratings and the two stockout report counters
	// through its own families, and not the
	// board's gave_up cards, which the chat_metrics listener alone serves;
	// asking would seed an idle entry per A2A pod and name the field in that
	// pod's Warning. The thumbs-ups, the post ratings and the stockout report
	// counters are the A2A
	// gateway's alone: the Hermes gateway's reaction hook counts thumbs-downs
	// on answers only, so usageChatCounters does not ask for them.
	usageA2AChatCounters = []string{usageCounterChatMessagesInbound, usageCounterSessionsChat, usageCounterChatTurnsErrored, usageCounterNegativeFeedback, usageCounterPositiveFeedback, usageCounterAutonomousNegativeFeedback, usageCounterAutonomousPositiveFeedback, usageCounterStockoutReportsPosted, usageCounterStockoutReportsStoredNoHome}
	// usageStockoutReportCounters are the two ComputeClass stockout report
	// counters that share one pruning record (usageNewerFieldStockoutReports),
	// since they arrived in one release.
	usageStockoutReportCounters = []string{usageCounterStockoutReportsPosted, usageCounterStockoutReportsStoredNoHome}
	usageBrokerCounters         = []string{usageCounterToolExecutions, usageCounterRemediationsProposed, usageCounterToolExecutionsBlocked, usageCounterBrokerFailures, usageCounterPRsScannedForMemory}
	// usageExecTierCounters are the broker counters the exec tier's pods move:
	// the commands they run, refuse or fail. The version-control counters are
	// the stateful broker's alone, because /v1/vcs is not served on an exec pod.
	usageExecTierCounters = []string{usageCounterToolExecutions, usageCounterToolExecutionsBlocked, usageCounterBrokerFailures}
	// usageLiteLLMCounters are the counters each LiteLLM pod's body feeds, in
	// the order the status names them; the three share one pruning record
	// (usageNewerFieldInference), since they arrived in one release.
	usageLiteLLMCounters = []string{usageCounterInputTokens, usageCounterOutputTokens, usageCounterSpendMicros}
	// usageCounters is every counter the document keeps and the status seeds.
	usageCounters = []string{usageCounterToolExecutions, usageCounterEventsIngested, usageCounterRemediationsProposed, usageCounterChatMessagesInbound, usageCounterSessionsTriage, usageCounterSessionsChat, usageCounterToolExecutionsBlocked, usageCounterBrokerFailures, usageCounterPRsScannedForMemory, usageCounterChatTurnsErrored, usageCounterBackgroundTasksGaveUp, usageCounterNegativeFeedback, usageCounterPositiveFeedback, usageCounterAutonomousNegativeFeedback, usageCounterAutonomousPositiveFeedback, usageCounterInputTokens, usageCounterOutputTokens, usageCounterSpendMicros, usageCounterStockoutReportsPosted, usageCounterStockoutReportsStoredNoHome}
	// usageRetiredCounters are the counters an earlier release kept and this
	// one does not: migrateUsageDocument drops them from a document.
	usageRetiredCounters = []string{usageCounterRemediationsMerged, usageCounterRemediationsClosedUnmerged}
	// usageQuietCounters are the counters whose advance is not activity and
	// leaves LastMoved alone: the broker's failures, which a watcher retrying
	// an unreachable fleet cluster through the relay produces every poll on
	// an install nobody is using; the failed turns, each a failure whose
	// message already moved the time; and a background card giving up, a
	// failure, not the agent at work; and a rating either way, of an answer
	// or of a post the agent made on its own, a person's verdict on a
	// message, not the agent at work; and the three inference
	// totals, which memory consolidation and the scheduled jobs move through
	// LiteLLM with nobody asking, where the turn or command that billed them
	// has already moved the time when it was activity.
	usageQuietCounters = map[string]bool{
		usageCounterBrokerFailures: true, usageCounterPRsScannedForMemory: true, usageCounterChatTurnsErrored: true, usageCounterBackgroundTasksGaveUp: true, usageCounterNegativeFeedback: true, usageCounterPositiveFeedback: true,
		usageCounterAutonomousNegativeFeedback: true, usageCounterAutonomousPositiveFeedback: true,
		usageCounterInputTokens: true, usageCounterOutputTokens: true, usageCounterSpendMicros: true,
	}
	// usageSessionsCounters is the pair that projects to usageStatusFieldSessions.
	usageSessionsCounters = []string{usageCounterSessionsTriage, usageCounterSessionsChat}
	// usageHumanCounters is the counter only a person moves: a chat message.
	// An advance in it stamps LastHumanMoved as well as LastMoved. Every other
	// counter stamps LastMoved alone: the stall-watch cron runs brokered
	// commands and the event watcher accepts events on their own, the fleet
	// audits open proposals with nobody asking, and a chat session begins
	// with a message this counter already counted.
	usageHumanCounters = map[string]bool{usageCounterChatMessagesInbound: true}
)

// usageDeltaCeilingFor is the per-poll delta ceiling a counter takes, on every
// adding branch: the token ceiling for the two token totals, the spend
// ceiling for the spend total, and usageDeltaCeiling for every other counter.
func usageDeltaCeilingFor(counter string) int64 {
	switch counter {
	case usageCounterInputTokens, usageCounterOutputTokens:
		return usageTokenDeltaCeiling
	case usageCounterSpendMicros:
		return usageSpendDeltaCeiling
	}
	return usageDeltaCeiling
}

// usageStatusFieldFor is the status.usage field a document counter projects
// to: the counter's own name, except the two sessions halves, which share one.
func usageStatusFieldFor(counter string) string {
	if slices.Contains(usageSessionsCounters, counter) {
		return usageStatusFieldSessions
	}
	return counter
}

// usageSessionsTotal is the sum of the two sessions halves in totals: the
// value status.usage.sessionsTotal takes.
func usageSessionsTotal(totals map[string]int64) int64 {
	return totals[usageCounterSessionsTriage] + totals[usageCounterSessionsChat]
}

// usageFieldFloor is the status floor of the field a counter projects to: the
// counter's own for every counter but the sessions halves, whose floor is the
// two halves' summed floors, sessionsTotal as the seed split it
// (usageStatusSeed). The unfolded rule reads this rather than the half's own
// floor, because a zero floor means none of any sample is in the total, and
// after a rollback and return the triage half's share of a non-zero status
// may be in the chat half's floor.
func usageFieldFloor(floors map[string]int64, counter string) int64 {
	if slices.Contains(usageSessionsCounters, counter) {
		return floors[usageCounterSessionsChat] + floors[usageCounterSessionsTriage]
	}
	return floors[counter]
}

// usageBodyRead reports whether one of read, the counters a pod has entries
// for, comes from the same listener body as counter: some pod group's list
// holds both. A body is read whole or not at all, so such an entry means the
// listener was read before and counter was not asked of it then.
func usageBodyRead(read []string, counter string) bool {
	for _, group := range [][]string{usageGatewayCounters, usageChatCounters, usageA2AChatCounters, usageBrokerCounters, usageLiteLLMCounters} {
		if !slices.Contains(group, counter) {
			continue
		}
		for _, other := range read {
			if other != counter && slices.Contains(group, other) {
				return true
			}
		}
	}
	return false
}

// usagePodEntryKey is the document key of one pod's entry for one counter.
func usagePodEntryKey(uid, counter string) string {
	return uid + usagePodEntryKeySeparator + counter
}

// usageZeroTotals is every counter at zero, the totals a fresh document starts
// from before the seed is laid over them.
func usageZeroTotals() map[string]int64 {
	totals := make(map[string]int64, len(usageCounters))
	for _, counter := range usageCounters {
		totals[counter] = 0
	}
	return totals
}

// usageAggregation says how the deltas of the pods feeding one counter combine
// in a poll.
type usageAggregation int

const (
	// usageAggregateSum adds every pod's delta: the broker, whose pods never
	// broker the same command twice.
	usageAggregateSum usageAggregation = iota
	// usageAggregateMax takes the largest delta: the gateway replicas, whose
	// watchers work the same event stream, so the sum would count an event
	// once per replica. With one pod the two are the same.
	usageAggregateMax
)

// usageAggregationFor is the aggregation each counter takes: the watcher's two
// counters, read on every replica over the one event stream, the largest
// delta; every other, the sum.
func usageAggregationFor(counter string) usageAggregation {
	if counter == usageCounterEventsIngested || counter == usageCounterSessionsTriage {
		return usageAggregateMax
	}
	return usageAggregateSum
}

// usageDocument is the accumulator's state for one PlatformAgent: the totals
// and the per-pod baseline together, in the ConfigMap the poller owns, so an
// operator restart loses nothing and the status is only ever a projection of
// it.
type usageDocument struct {
	Version int `json:"version"`
	// AgentUID is the CR the document was accumulated for. A CR deleted and
	// re-applied under the same name must not inherit a predecessor's totals,
	// and a name is not ownership.
	AgentUID string `json:"agentUID"`
	// FirstRecorded is the poll at which every pod was last re-baselined: the
	// first poll, and each re-seed after a mismatch or a failed bound. A pod
	// created after it, or a never-read pod whose Sum-counter process started
	// after it, starts from zero with none of its count seen, the cases in
	// which a whole sample is added.
	FirstRecorded metav1.Time      `json:"firstRecorded"`
	Totals        map[string]int64 `json:"totals"`
	// LastMoved is the poll in which a total last advanced, projected to
	// status.usage.lastActiveTime; nil until one has.
	LastMoved *metav1.Time `json:"lastMoved,omitempty"`
	// LastHumanMoved is the poll in which a usageHumanCounters total last
	// advanced, projected to status.usage.lastHumanActiveTime; nil until one
	// has. An operator from before the field ignores and drops it on its next
	// write, and its Ready writer drops the status field too, so a rollback
	// and return loses the time until the next message; the older operator
	// itself loses nothing it uses.
	LastHumanMoved *metav1.Time `json:"lastHumanMoved,omitempty"`
	// Pods is the baseline, keyed by pod UID and counter (usagePodEntryKey).
	Pods map[string]*usagePodEntry `json:"pods"`
	// migrated is set by migrateUsageDocument on a document it changed on read,
	// so the poll writes it back even when the fold changed nothing; rekeyed
	// says the change was the layout, not only a counter the document predated.
	// Not serialised.
	migrated bool
	// retired says migrateUsageDocument dropped a retired counter's total or
	// pod entries. Not serialised.
	retired bool
	// added is whether a counter this operator keeps was missing from the
	// document and was added at its status floor.
	added bool
	// Unfolded names the counters migrateUsageDocument added to Totals at
	// zero and no pod has been recorded for since: the status carried nothing
	// for them and no pod's sample has been folded into them through this
	// document, so nothing of any pod's sample has been seen, and a pod older
	// than the document adds its whole sample the way a pod created after
	// FirstRecorded does. Serialised, since the migrating poll may not read
	// the pod that feeds the counter: the document is written at the current
	// layout regardless, and a set that lived only in memory would be gone by
	// the poll that does read it, which would baseline the pod and lose what
	// it counted before the upgrade. A counter leaves the set in the poll
	// that first records a pod for it.
	Unfolded []string `json:"unfolded,omitempty"`
	rekeyed  bool
}

// usageUnfolded reports whether counter is in doc's unfolded set.
func usageUnfolded(doc *usageDocument, counter string) bool {
	return slices.Contains(doc.Unfolded, counter)
}

// migrateUsageDocument brings a document an earlier release wrote to the
// current layout in place. A version-1 document, entries keyed by pod UID with
// no PodUID, has its keys gain their counter and its entries their pod; a
// document of either version that predates a counter gains that counter's
// total, since a release that adds a counter does not change the layout.
// Nothing is lost, which a re-seed cannot say: a re-seed starts from the
// status, which a pruning CRD leaves empty, and re-baselines every pod at its
// current sample, so whatever the listeners counted since the last poll is
// never added. A total the document lacked starts at its floor, the status
// value the read-back holds every total to, rather than at zero: an operator
// that wrote the newer field, was rolled back to one that kept a document
// without it, and came back again finds the status still carrying what it
// wrote, and a zero under that floor would have usageDocumentInvalid refuse
// the document and re-seed it, losing the interval's counts on every counter.
// What the listeners counted during the rollback is not recovered: the pods
// are baselined at their samples, and only a counter whose field's floor is
// zero (usageFieldFloor), so that none of any sample can be in the total, is
// recorded in Unfolded for foldUsage to add whole, on this poll or on the
// first that reads the pod. The two sessions halves share one field, whose
// floor is the halves' summed floors: with a status that carries sessions,
// neither half is unfolded, since the triage half's share of that status sits
// in the chat half's floor, or, under a split seed, in the triage half's own.
// A retired counter (usageRetiredCounters) loses its total, its pod entries
// and its unfolded mark, the same at either version, so the layout keeps its
// version: dropping is idempotent, and every other counter keeps its baseline
// where a re-seed would reset them all.
// Any other version is left for usageDocumentInvalid to refuse.
func migrateUsageDocument(doc *usageDocument, floors map[string]int64) {
	if doc.Pods == nil || doc.Totals == nil {
		return
	}
	switch doc.Version {
	case usageDocumentVersionPodKeyed:
		rekeyed := make(map[string]*usagePodEntry, len(doc.Pods))
		for key, entry := range doc.Pods {
			if entry == nil {
				continue
			}
			if entry.PodUID == "" {
				entry.PodUID = key
			}
			rekeyed[usagePodEntryKey(entry.PodUID, entry.Counter)] = entry
		}
		doc.Pods = rekeyed
		doc.Version = usageDocumentVersion
		doc.migrated = true
		doc.rekeyed = true
	case usageDocumentVersion:
	default:
		return
	}
	for _, counter := range usageRetiredCounters {
		if _, ok := doc.Totals[counter]; ok {
			delete(doc.Totals, counter)
			doc.retired = true
		}
		if i := slices.Index(doc.Unfolded, counter); i >= 0 {
			doc.Unfolded = slices.Delete(doc.Unfolded, i, i+1)
			doc.retired = true
		}
	}
	for key, entry := range doc.Pods {
		if entry != nil && slices.Contains(usageRetiredCounters, entry.Counter) {
			delete(doc.Pods, key)
			doc.retired = true
		}
	}
	if doc.retired {
		doc.migrated = true
	}
	for _, counter := range usageCounters {
		if _, ok := doc.Totals[counter]; ok {
			continue
		}
		doc.Totals[counter] = floors[counter]
		doc.migrated = true
		doc.added = true
		if usageFieldFloor(floors, counter) == 0 && !usageUnfolded(doc, counter) {
			doc.Unfolded = append(doc.Unfolded, counter)
		}
	}
	slices.Sort(doc.Unfolded)
}

// usagePodEntry is one pod's baseline for one counter, keyed by
// usagePodEntryKey.
type usagePodEntry struct {
	// Name is for a reader of the ConfigMap; PodUID is the pod the entry
	// belongs to, the half of the key the live set is matched on.
	Name    string `json:"name"`
	PodUID  string `json:"podUID"`
	Counter string `json:"counter"`
	// Sample is the last sample taken from the pod's listener.
	Sample int64 `json:"sample"`
	// StartTime is the process_start_time_seconds the last body carried; nil
	// while the pod's listener predates the gauge.
	StartTime *float64 `json:"startTime,omitempty"`
	// Marker is the poll at which the entry last supplied a delta the total
	// took, the current poll for an entry just recorded, or the sibling's
	// marker the entry was last reset against. A quiet poll does not move it,
	// which is what lets the HA rule tell a pod that was quiet through a gap
	// from one whose sibling was counted during it.
	Marker metav1.Time `json:"marker"`
}

// usageScrapedPod is one pod a poll read: what the pod is and what its body
// said.
type usageScrapedPod struct {
	UID     string
	Name    string
	Created time.Time
	Counter string
	Sample  int64
	// StartTime is nil when the body carried no process_start_time_seconds.
	StartTime *float64
	// Clusters is the watcher's cluster gauges, nil for any pod but a gateway's.
	// Not folded: the poll projects the largest reading as it stands.
	Clusters *usageClusterGauges
	// FleetShape is the watcher's fleet-shape probe totals (nodes, node pools,
	// controllers, pods, largest cluster pods), non-nil when at least one
	// cluster was counted.
	FleetShape *usageFleetShape
	// Readings and ReadingsPresent are the readings the pod's target asked
	// for: the broker's proposal readings or the A2A gateway's people reading,
	// nil for any other pod. Not folded either: the poll projects the largest
	// of each field across the pods read (usageReadingsForPoll).
	Readings        map[string]int64
	ReadingsPresent map[usageReadingKind]bool
	// DataVolume is the watcher's data volume reading, nil for any pod but a
	// gateway's and for a watcher body that carried none. Not folded either.
	DataVolume *usageDataVolume
	// Dispatcher is the chat plugin's kanban dispatcher reading, nil for any
	// pod but the gateway's chat_metrics body. Not folded either.
	Dispatcher *usageDispatcherReading
	// ToolPairs is the broker's tool counter by tool and subcommand, nil for
	// any pod but a broker's. Not folded either: the poll sums it across the
	// broker pods read and projects the top rows (usageTopToolsForPoll).
	ToolPairs map[usageToolPair]usageToolCounts
	// Forges is the stateful broker's forge connection reading, nil for any
	// pod but that broker's. Not folded either: the poll projects it into the
	// ForgeConnected condition as it stands (usageForgesForPoll).
	Forges *usageForgeReading
	// Pace is the stateful broker's pace reading, nil for any other pod and
	// for a broker that predates the series. Not folded either: a poll that
	// reads none leaves the two pace conditions as they stand
	// (usageForgePaceForPoll).
	Pace *usageForgePaceReading
	// SlackConnected is the A2A gateway's kubeagents_a2a_gateway_slack_connected
	// gauge reading; nil when the body did not export the series.
	SlackConnected *bool
}

// usageSeed is what a poll that finds no usable document starts from: the
// status's counters, when it carries any, and the time they last moved.
type usageSeed struct {
	Totals         map[string]int64
	LastMoved      *metav1.Time
	LastHumanMoved *metav1.Time
}

// usageFoldResult is a poll's outcome: the document to keep and whether it
// differs from the one read. Whether a total advanced is the document's
// LastMoved, stamped with the poll that moved it.
type usageFoldResult struct {
	Document *usageDocument
	Changed  bool
}

// usageCandidate is a pod whose body adds under the rules, waiting on the
// aggregation of its counter.
type usageCandidate struct {
	entry     *usagePodEntry
	delta     int64
	sample    int64
	startTime *float64
}

// foldUsage folds one poll's samples into doc under the design's resets rules
// and returns the next document. doc, when not nil, has passed
// usageDocumentInvalid, so its maps exist. A nil doc is a poll with no usable document:
// every scraped pod is recorded at its sample, nothing is added, and the totals
// come from seed. live is every pod that exists, scraped or not; entries for
// pods outside it are dropped, their counts already in the totals. now is the
// poll's time at the precision the document keeps.
func foldUsage(doc *usageDocument, agentUID string, seed usageSeed, live map[string]bool, scraped []usageScrapedPod, now time.Time) usageFoldResult {
	stamp := metav1.NewTime(now)
	ordered := append([]usageScrapedPod(nil), scraped...)
	sort.Slice(ordered, func(i, j int) bool {
		if ordered[i].Name != ordered[j].Name {
			return ordered[i].Name < ordered[j].Name
		}
		return ordered[i].UID < ordered[j].UID
	})

	if doc == nil {
		next := &usageDocument{
			Version:        usageDocumentVersion,
			AgentUID:       agentUID,
			FirstRecorded:  stamp,
			Totals:         usageZeroTotals(),
			LastMoved:      seed.LastMoved,
			LastHumanMoved: seed.LastHumanMoved,
			Pods:           map[string]*usagePodEntry{},
		}
		for counter, total := range seed.Totals {
			if total > 0 {
				next.Totals[counter] = total
			}
		}
		// Every pod is recorded level, at the seed poll's own marker. A re-seed
		// cannot order its replicas on the shared stream: the lifetime sample a
		// watcher reports is the count since its own process started, and the
		// replicas' processes start at different times by construction -- a
		// rollout replaces them one at a time, and the supervisor restarts each
		// watcher in place on its own -- so the larger sample is the older
		// process, not the one that has injected more of the stream. There is no
		// signal at the seed for which replica's informer trails, so none is
		// guessed. A replica that trailed and catches up on a later poll than its
		// sibling is reset against the sibling's marker (the reset in the fold
		// below); the one case that reset cannot reach -- a trailing replica that
		// advances in the same poll as a current sibling, markers level -- is the
		// bounded re-seed over-count the design records, in return for never
		// guessing from samples that cannot say.
		for _, s := range ordered {
			next.Pods[usagePodEntryKey(s.UID, s.Counter)] = &usagePodEntry{Name: s.Name, PodUID: s.UID, Counter: s.Counter, Sample: s.Sample, StartTime: s.StartTime, Marker: stamp}
		}
		return usageFoldResult{Document: next, Changed: true}
	}

	changed := false
	for key, entry := range doc.Pods {
		if !live[entry.PodUID] {
			delete(doc.Pods, key)
			changed = true
		}
	}

	// The markers as read, before this poll records anything: the comparison
	// set is the live pods the document already knew, so an entry recorded
	// this poll, whose marker is this poll, resets no sibling.
	markers := make(map[string]metav1.Time, len(doc.Pods))
	// The counters the document already read on each pod, before this poll
	// records anything: a counter first asked of a body the document already
	// read under another counter (an upgrade that reads a new family from a
	// listener it already scrapes) finds a sample that predates the asking,
	// not one the pod started from zero.
	readPods := map[string][]string{}
	for key, entry := range doc.Pods {
		markers[key] = entry.Marker
		readPods[entry.PodUID] = append(readPods[entry.PodUID], entry.Counter)
	}

	candidates := map[string][]usageCandidate{}
	// The unfolded counters a pod was recorded for this poll, cleared from the
	// set after the loop so that every pod first read in the same poll adds
	// whole. A pod first read on a later poll is baselined: the counter has a
	// recorded baseline by then, and the rule for a pod older than the document
	// applies to it as to any other counter. A second pod of a Sum counter
	// first read later is the under-count that rule already accepts, taken
	// over a set kept per pod.
	folded := map[string]bool{}
	// refusedInference is the pods whose body put one of the three inference
	// totals past its ceiling this poll, on either adding branch. The three
	// are one reading of one process, so they refuse together: a LiteLLM pod
	// whose history is past the token ceiling when it is first read (an
	// operator upgrade onto a pod that has run for weeks) would otherwise
	// keep its spend and lose its tokens, or the reverse, and the status
	// would carry a spend with no tokens behind it. Their candidates are
	// dropped below, baselines advanced, and the three start together from
	// the next poll's deltas.
	refusedInference := map[string]bool{}
	for _, s := range ordered {
		key := usagePodEntryKey(s.UID, s.Counter)
		entry, known := doc.Pods[key]
		if !known {
			// Recorded whatever its sample. Created after the document was
			// first recorded, it started from zero and none of it was seen, so
			// the whole sample adds, under the ceiling; so does a sample for a
			// counter the migration added unfolded, which no document and no
			// status has seen any of; older on any other counter, its listener
			// already read under another counter (usageBodyRead), or past the
			// ceiling, it is recorded and adds nothing.
			entry = &usagePodEntry{Name: s.Name, PodUID: s.UID, Counter: s.Counter, Sample: s.Sample, StartTime: s.StartTime, Marker: stamp}
			doc.Pods[key] = entry
			changed = true
			unfolded := usageUnfolded(doc, s.Counter)
			if unfolded {
				folded[s.Counter] = true
			}
			// A new replica feeding a Max counter beside a live sibling is
			// recorded with the sibling's as-read marker, not this poll's
			// stamp. A sibling counted after this replica started supplied the
			// events it has injected since, so the whole-sample rule does not
			// fit and it adds nothing (the late-read rule). Otherwise it still
			// competes as a candidate below, but behind the sibling, so a
			// catch-up that loses the fold is reset next poll rather than
			// counted on top -- the treatment a known replica behind its
			// sibling gets. The Max branch moves it to stamp only if it is
			// taken or ties.
			if usageAggregationFor(s.Counter) == usageAggregateMax {
				if latest, ok := latestSiblingMarker(doc, markers, s.UID, s.Counter); ok {
					entry.Marker = latest
					if latest.Time.After(s.Created) {
						continue
					}
				} else {
					// No live sibling was read this poll: every replica of this
					// counter is new, so there is no as-read marker to inherit.
					// Record it behind this poll at FirstRecorded, a prior poll,
					// so that the one that loses the fold below is reset next
					// poll rather than counted on top; the winner still advances
					// to stamp through the Max branch. Without this it would keep
					// stamp, read as current next poll, and double-count.
					entry.Marker = doc.FirstRecorded
				}
			}
			// A pod older than the document whose body carries a process
			// start later than the document was first recorded has, for a
			// Sum counter, counted nothing any document has seen either: a
			// pod keeps its entry once read, so only a never-read pod is
			// here, and its process began after the baseline did. The
			// standby that takes the lease is that pod, and its first
			// interval of messages counts. Max counters are read on every
			// replica from the first poll, so none reaches here that way.
			youngProcess := usageAggregationFor(s.Counter) == usageAggregateSum && s.StartTime != nil && *s.StartTime > float64(doc.FirstRecorded.Unix())
			fresh := !usageBodyRead(readPods[s.UID], s.Counter) && (s.Created.After(doc.FirstRecorded.Time) || youngProcess)
			wholeSample := fresh || unfolded
			if wholeSample && s.Sample > usageDeltaCeilingFor(s.Counter) && slices.Contains(usageLiteLLMCounters, s.Counter) {
				refusedInference[s.UID] = true
			}
			if wholeSample && s.Sample <= usageDeltaCeilingFor(s.Counter) {
				candidates[s.Counter] = append(candidates[s.Counter], usageCandidate{entry: entry, delta: s.Sample, sample: s.Sample, startTime: s.StartTime})
			}
			continue
		}
		// The counter is half the key, so only the name can drift.
		if entry.Name != s.Name {
			entry.Name = s.Name
			changed = true
		}

		// A replica behind a live sibling's marker was quiet, or missed, for
		// a poll in which the sibling was counted, so what it presents when
		// it next advances is what the sibling already supplied: reset to its
		// body, take the sibling's marker, add nothing. Before either adding
		// branch, so a restart with a later start time is reset too, since the
		// events its new process replayed are the ones the sibling supplied.
		// Only when it advances: a quiet body neither moves the marker nor
		// writes the document, so the entry still reads as behind when the
		// catch-up arrives.
		if usageAggregationFor(s.Counter) == usageAggregateMax && usageBodyAdvanced(entry, s) {
			if latest, ok := latestSiblingMarker(doc, markers, s.UID, s.Counter); ok && entry.Marker.Before(&latest) {
				// The recorded start time stays when the body carries none,
				// as every other baseline advance keeps it: a reset that
				// dropped it would hand the next gauge-bearing body the
				// whole-sample branch.
				advanceUsageBaseline(entry, s.Sample, s.StartTime)
				entry.Marker = latest
				changed = true
				continue
			}
		}

		delta, adds := usageBranch(entry, s)
		if !adds || delta > usageDeltaCeilingFor(s.Counter) {
			if adds && slices.Contains(usageLiteLLMCounters, s.Counter) {
				refusedInference[s.UID] = true
			}
			// Refused, and because the body parsed the baseline advances to
			// it: a refusal that kept the baseline would be repeated on every
			// poll until the pod restarted.
			if advanceUsageBaseline(entry, s.Sample, s.StartTime) {
				changed = true
			}
			continue
		}
		candidates[s.Counter] = append(candidates[s.Counter], usageCandidate{entry: entry, delta: delta, sample: s.Sample, startTime: s.StartTime})
	}

	if len(folded) > 0 {
		doc.Unfolded = slices.DeleteFunc(doc.Unfolded, func(counter string) bool { return folded[counter] })
		if len(doc.Unfolded) == 0 {
			doc.Unfolded = nil
		}
	}
	for _, counter := range usageLiteLLMCounters {
		if len(refusedInference) == 0 {
			break
		}
		kept := candidates[counter][:0]
		for _, c := range candidates[counter] {
			if !refusedInference[c.entry.PodUID] {
				kept = append(kept, c)
				continue
			}
			// A sibling of a refused total: dropped as the refused one was,
			// its baseline advanced to the body it would have added.
			if advanceUsageBaseline(c.entry, c.sample, c.startTime) {
				changed = true
			}
		}
		if len(kept) == 0 {
			delete(candidates, counter)
		} else {
			candidates[counter] = kept
		}
	}

	moved, humanMoved := false, false
	counters := make([]string, 0, len(candidates))
	for counter := range candidates {
		counters = append(counters, counter)
	}
	sort.Strings(counters)
	for _, counter := range counters {
		list := candidates[counter]
		switch usageAggregationFor(counter) {
		case usageAggregateMax:
			// The largest delta, the first in name order on a tie. Every
			// candidate's baseline moves to its sample, so a delta the total
			// did not take is not re-presented. The taken one moves its
			// marker, and so does a candidate whose delta equalled it: both
			// replicas injected the same events, so neither has a catch-up
			// pending, and a marker left behind would reset the next lone
			// advance of a replica whose baseline is current. A smaller
			// delta keeps its marker, so its catch-up is reset rather than
			// counted on top of what the total took. On the first poll after a
			// re-seed, a replica that trailed at the seed and advances in the
			// same poll as a current sibling has a level marker, so this takes
			// the larger delta, which carries its seed catch-up: the bounded
			// re-seed over-count the design records, in return for never
			// guessing which replica trailed from samples that cannot say.
			best := -1
			for i, c := range list {
				if c.delta > 0 && (best < 0 || c.delta > list[best].delta) {
					best = i
				}
			}
			taken := false
			if best >= 0 {
				taken = addUsageTotal(doc, counter, list[best].delta)
			}
			for i, c := range list {
				if advanceUsageBaseline(c.entry, c.sample, c.startTime) {
					changed = true
				}
				if taken && (i == best || c.delta == list[best].delta) {
					c.entry.Marker = stamp
					moved = moved || !usageQuietCounters[counter]
					humanMoved = humanMoved || usageHumanCounters[counter]
				}
			}
		default:
			for _, c := range list {
				if advanceUsageBaseline(c.entry, c.sample, c.startTime) {
					changed = true
				}
				if addUsageTotal(doc, counter, c.delta) {
					c.entry.Marker = stamp
					moved = moved || !usageQuietCounters[counter]
					humanMoved = humanMoved || usageHumanCounters[counter]
				}
			}
		}
	}
	if moved {
		doc.LastMoved = &stamp
		changed = true
	}
	if humanMoved {
		doc.LastHumanMoved = &stamp
	}
	return usageFoldResult{Document: doc, Changed: changed}
}

// usageBodyAdvanced reports whether a body says anything the entry does not:
// what advanceUsageBaseline would change, asked of a copy.
func usageBodyAdvanced(entry *usagePodEntry, s usageScrapedPod) bool {
	probe := *entry
	return advanceUsageBaseline(&probe, s.Sample, s.StartTime)
}

// usageBranch classifies a known pod's body against its entry: the delta it
// would add and whether it adds at all. A body that does not add is one that
// is not the listener's by the design's rules, or whose gauge the listener
// cannot have lost; the caller advances the baseline either way.
func usageBranch(entry *usagePodEntry, s usageScrapedPod) (delta int64, adds bool) {
	switch {
	case entry.StartTime == nil && s.StartTime == nil:
		// The rule without the gauge, for a listener from before it shipped:
		// the difference when the sample did not fall.
		if s.Sample >= entry.Sample {
			return s.Sample - entry.Sample, true
		}
		return 0, false
	case entry.StartTime == nil:
		// The first body carrying the gauge for an entry that recorded none:
		// a process that started, a container restarted in place onto a newer
		// image. An absent recorded start time counts as earlier.
		return s.Sample, true
	case s.StartTime == nil:
		// A listener does not lose the gauge inside one pod.
		return 0, false
	case *s.StartTime == *entry.StartTime:
		// One process: a counter cannot fall inside it.
		if s.Sample >= entry.Sample {
			return s.Sample - entry.Sample, true
		}
		return 0, false
	case *s.StartTime > *entry.StartTime:
		// The process restarted inside the same pod; everything it has
		// counted is new.
		return s.Sample, true
	default:
		// A start time earlier than the recorded one is not the listener's.
		return 0, false
	}
}

// advanceUsageBaseline moves entry to the body's sample and, when the body
// carried one, its start time, reporting whether anything changed. A body
// without the gauge leaves the recorded start time alone: the baseline it
// advances is the sample.
func advanceUsageBaseline(entry *usagePodEntry, sample int64, startTime *float64) bool {
	changed := false
	if entry.Sample != sample {
		entry.Sample = sample
		changed = true
	}
	if startTime != nil && (entry.StartTime == nil || *entry.StartTime != *startTime) {
		value := *startTime
		entry.StartTime = &value
		changed = true
	}
	return changed
}

// addUsageTotal adds delta to counter's total and reports whether it did: a
// delta that is not positive, or that would carry the total past its ceiling,
// adds nothing.
func addUsageTotal(doc *usageDocument, counter string, delta int64) bool {
	total := doc.Totals[counter]
	if delta <= 0 || total > usageTotalCeiling-delta {
		return false
	}
	doc.Totals[counter] = total + delta
	return true
}

// latestSiblingMarker is the latest marker among the other pods' entries for
// counter, as the document read them (markers holds the live entries only,
// by entry key), and whether there is one.
func latestSiblingMarker(doc *usageDocument, markers map[string]metav1.Time, uid, counter string) (metav1.Time, bool) {
	var latest metav1.Time
	found := false
	for other, marker := range markers {
		if entry := doc.Pods[other]; entry.PodUID == uid || entry.Counter != counter {
			continue
		}
		if !found || marker.After(latest.Time) {
			latest = marker
			found = true
		}
	}
	return latest, found
}
