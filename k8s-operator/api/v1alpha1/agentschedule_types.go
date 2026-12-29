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

package v1alpha1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

const (
	// AgentScheduleOriginLabel says who owns a schedule: builtin (rendered by
	// the operator) or user (created through the schedule tool).
	AgentScheduleOriginLabel = "kubeagents.x-k8s.io/origin"
	// AgentScheduleOriginBuiltin is a schedule the operator renders.
	AgentScheduleOriginBuiltin = "builtin"
	// AgentScheduleOriginUser is a schedule a person created.
	AgentScheduleOriginUser = "user"

	// AgentScheduleCreatedByBackendAnnotation and
	// AgentScheduleCreatedBySubjectAnnotation name a user schedule's creator:
	// the verified backend (a dot-free DNS-1123 label, such as slack) and the
	// pseudonymous subject ("hmac:" and 32 lowercase hex digits, the
	// gateway's install-salted pseudonym) of the person who last defined what
	// its runs do, stamped by the broker's schedule tool from the requester
	// on that person's credential (docs/designs/scheduling-on-profiles.md,
	// section 6). Tier membership is keyed on the same pair, so the gateway
	// resolves the person's tier when the schedule fires. A user schedule
	// with no creator, or one in another form, reads NeedsAdoption.
	AgentScheduleCreatedByBackendAnnotation = "kubeagents.x-k8s.io/created-by-backend"
	AgentScheduleCreatedBySubjectAnnotation = "kubeagents.x-k8s.io/created-by-subject"
	// AgentScheduleCreatedUnderPolicyAnnotation is the creator's provenance
	// (decided on #5624, 2026-12-01): the metadata.uid of the creator
	// admission policy (kube-agents-agentschedule-creator) in force when the
	// creator was stamped, stamped beside it by the same writer. Only an
	// identity the policy exempts may set it, so a creator written before the
	// policy existed, or under an earlier copy of it, can't carry the live
	// policy's uid, and reads NeedsAdoption.
	AgentScheduleCreatedUnderPolicyAnnotation = "kubeagents.x-k8s.io/created-under-policy"

	// AgentScheduleRunNowAnnotation asks for one run now: setting it to a
	// token the status has not handled yet starts a run, or adopts the one
	// in flight (docs/designs/scheduling-on-profiles.md, section 7).
	AgentScheduleRunNowAnnotation = "kubeagents.x-k8s.io/run-now"

	// AgentScheduleStopAnnotation asks to stop the run in flight: setting it
	// to a token the status has not handled yet ends status.activeTaskID
	// through the gateway, which cancels a running task and removes the Job
	// of one still starting. With no run in flight, the token is handled and
	// nothing else happens.
	AgentScheduleStopAnnotation = "kubeagents.x-k8s.io/stop"

	// AgentScheduleConditionAccepted reports whether the schedule may fire: it
	// parses, and it passes the built-in checks (its profile allows the
	// unattended tier) or the user checks (a creator, within the limits, its
	// profile exists).
	AgentScheduleConditionAccepted = "Accepted"
	// AgentScheduleConditionSubmitted reports how the gateway answered the
	// schedule's last submission: True once it took a run, False when it
	// refused one (the reason and the gateway's detail in the message).
	AgentScheduleConditionSubmitted = "Submitted"

	// AgentScheduleConcurrencyForbid is the one concurrency policy: a run
	// never starts while the last one is still going.
	AgentScheduleConcurrencyForbid = "Forbid"

	// AgentScheduleDeliveryChat posts a run's report to the home channel, or
	// for a built-in schedule to its destination in the PlatformAgent's
	// spec.schedules.destinations.
	AgentScheduleDeliveryChat = "chat"
	// AgentScheduleDeliveryLocal keeps a run's report and posts nothing.
	AgentScheduleDeliveryLocal = "local"
)

// The outcomes a run ends with.
const (
	AgentScheduleOutcomeSucceeded = "Succeeded"
	AgentScheduleOutcomeFailed    = "Failed"
	AgentScheduleOutcomeCancelled = "Cancelled"
	// AgentScheduleOutcomeLost is a run whose task vanished or outlived its
	// deadline, so the schedule moved on without its terminal.
	AgentScheduleOutcomeLost = "Lost"
)

// How a run's report was delivered, as the gateway's scheduled-reports store
// records it (Track 3). Every value but posting is final.
const (
	AgentScheduleReportNone         = "no_delivery"
	AgentScheduleReportLocal        = "local"
	AgentScheduleReportSilent       = "silent"
	AgentScheduleReportStoredNoHome = "stored_no_home"
	AgentScheduleReportPosting      = "posting"
	AgentScheduleReportPosted       = "posted"
	AgentScheduleReportPostFailed   = "post_failed"
	AgentScheduleReportPostUnknown  = "post_unknown"
)

// Why a run's report was not posted (post_failed) or may not have been
// (post_unknown), as the gateway classes the failure: its fixed reason
// tokens (the bus library's ScheduleReport* reasons), never an error's text.
const (
	// AgentScheduleReportReasonChannelRefused: the channel was refused. The
	// chat platform refused the post (the bot is not a member, or the
	// channel is archived or not found), or the gateway's own check of the
	// channel did before posting (a channel shared outside the workspace, a
	// direct message, a malformed id).
	AgentScheduleReportReasonChannelRefused = "channel_refused"
	// AgentScheduleReportReasonCredentialRefused: the chat platform refused
	// the gateway's credential. Check the bot token or app credential: it is
	// invalid, revoked, expired or lacks the scope to post.
	AgentScheduleReportReasonCredentialRefused = "credential_refused" // #nosec G101 -- a reason token, not a credential
	// AgentScheduleReportReasonRateLimited: the chat platform rate-limited
	// the post.
	AgentScheduleReportReasonRateLimited = "rate_limited"
	// AgentScheduleReportReasonPlatformUnavailable: the chat platform could
	// not be reached, timed out, or answered with a server error.
	AgentScheduleReportReasonPlatformUnavailable = "platform_unavailable"
	// AgentScheduleReportReasonRouteUnavailable: the gateway's own notify
	// route did not take the post.
	AgentScheduleReportReasonRouteUnavailable = "route_unavailable"
	// AgentScheduleReportReasonNoAnswer: the post was started and no answer
	// came back in time.
	AgentScheduleReportReasonNoAnswer = "no_answer"
	// AgentScheduleReportReasonOutcomeLost: a post started and its outcome
	// was never recorded, as when the gateway stopped mid-post.
	AgentScheduleReportReasonOutcomeLost = "outcome_lost"
	// AgentScheduleReportReasonNoTime: the gateway had no time left to post
	// and could not try again later.
	AgentScheduleReportReasonNoTime = "no_time"
	// AgentScheduleReportReasonRecordUnavailable: the gateway could not read
	// or write the report's record.
	AgentScheduleReportReasonRecordUnavailable = "record_unavailable"
	// AgentScheduleReportReasonOther: a failure in none of the classes above.
	AgentScheduleReportReasonOther = "other"
)

// AgentScheduleProfileRef names the AgentProfile a schedule's runs go to.
type AgentScheduleProfileRef struct {
	// Name is the AgentProfile's name, in the schedule's namespace.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=63
	// +required
	Name string `json:"name"`
}

// AgentScheduleDelivery is where a run's report goes.
type AgentScheduleDelivery struct {
	// Mode is chat (the home channel, or for a built-in schedule its
	// destination in the PlatformAgent's spec.schedules.destinations) or local
	// (kept, not posted).
	// +kubebuilder:validation:Enum=chat;local
	// +kubebuilder:default=chat
	// +optional
	Mode string `json:"mode,omitempty"`

	// SilentWhenClean posts nothing for a run that found nothing.
	// +optional
	SilentWhenClean bool `json:"silentWhenClean,omitempty"`

	// JobKey groups a schedule's posts into one thread per UTC day. It keys
	// stored reports, so it is a DNS-1123 label. It defaults to the
	// schedule's name, which a schedule that runs already has to be.
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`
	// +optional
	JobKey string `json:"jobKey,omitempty"`
}

// AgentScheduleSpec is a recurring task: when it runs, which profile runs
// it, and what it asks or which script it runs
// (docs/designs/scheduling-on-profiles.md, section 1).
// Each run is submitted through the A2A gateway as an Unattended task.
// +kubebuilder:validation:XValidation:rule="has(self.prompt) != has(self.script)",message="exactly one of spec.prompt and spec.script must be set"
// +kubebuilder:validation:XValidation:rule="!has(self.script) || (!has(self.skills) && !has(self.maxTurns))",message="spec.skills and spec.maxTurns apply to a model run; a script run takes neither"
type AgentScheduleSpec struct {
	// Schedule is a 5-field cron expression, read in spec.timeZone (UTC
	// when unset).
	// +kubebuilder:validation:XValidation:rule="self.trim().split(' ').filter(f, f != '').size() == 5",message="schedule must be a 5-field cron expression (minute hour day-of-month month day-of-week)"
	// +kubebuilder:validation:MaxLength=128
	// +required
	Schedule string `json:"schedule"`

	// TimeZone is the IANA time zone spec.schedule is read in, such as
	// Europe/Paris, as CronJob's spec.timeZone takes; unset or UTC reads it
	// in UTC, and Local is refused. Every local time the schedule matches
	// fires once: a time a daylight-saving change repeats fires at its first
	// occurrence, and a time a change skips fires as far past the gap as it
	// was into it (02:30 on a day 02:00 becomes 03:00 fires at 03:30), as
	// Hermes' scheduler did. A name the operator's time zone database
	// doesn't hold reads Accepted=False UnknownTimeZone and never fires. A
	// built-in schedule is read in UTC: one that names another zone, Local
	// included, reads Accepted=False InvalidSchedule (UTC or an alias of it
	// is accepted, and an unknown zone reads UnknownTimeZone).
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=64
	// +kubebuilder:validation:Pattern=`^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)*$`
	// +optional
	TimeZone string `json:"timeZone,omitempty"`

	// Suspend skips every run while true. A slot that passes while
	// suspended is counted, not run later.
	// +optional
	Suspend bool `json:"suspend,omitempty"`

	// ProfileRef is the AgentProfile the runs go to. A built-in schedule's
	// must allow the unattended tier. A user schedule's must exist and not
	// set scriptsOnly: its runs go at its creator's tier and ask a prompt.
	// +required
	ProfileRef AgentScheduleProfileRef `json:"profileRef"`

	// Prompt is what each run asks. Exactly one of prompt and script is
	// set.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=16384
	// +optional
	Prompt string `json:"prompt,omitempty"`

	// Script names a helper script each run executes in place of a model
	// turn: one of the profile's spec.scripts, by name, never a path. It is a
	// DNS-1123 label (no dots), as the run's trigger carries it. Exactly one
	// of prompt and script is set. Only a built-in schedule, one the
	// PlatformAgent renders, may name a script: any other schedule that does
	// is not accepted, and never runs.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$`
	// +optional
	Script string `json:"script,omitempty"`

	// Parameters are passed to each run as task parameters, at most 16, the
	// bound every task submission has. A built-in schedule's report stream
	// is its own name, carried on its trigger, not a parameter.
	// +kubebuilder:validation:MaxProperties=16
	// +optional
	Parameters map[string]string `json:"parameters,omitempty"`

	// Skills the run asks the profile to use. A script run takes none: set
	// it only with prompt.
	// +kubebuilder:validation:MaxItems=16
	// +listType=set
	// +optional
	Skills []string `json:"skills,omitempty"`

	// Writes are the write families the PlatformAgent's
	// spec.schedules.unattendedWrites opts this schedule into, cut to the
	// families its built-in takes. The operator copies them here so that the
	// schedule shows them; nothing reads them to give a permit. Only a
	// built-in schedule, one the PlatformAgent renders, may carry them: any
	// other schedule that does is not accepted, and never runs.
	// +kubebuilder:validation:MaxItems=4
	// +listType=set
	// +optional
	Writes []AgentScheduleWriteFamily `json:"writes,omitempty"`

	// Settings are the install's settings for the built-in's helper script,
	// which the operator copies from the PlatformAgent (stallWatch from
	// spec.harness.stallWatch, always set, empty when the PlatformAgent sets
	// nothing). The gateway hands them to the run's script and every script
	// child of the run as one file. Only a built-in schedule, one the
	// PlatformAgent renders, may carry them: any other schedule that does is
	// not accepted, and never runs.
	// +optional
	Settings *AgentScheduleSettings `json:"settings,omitempty"`

	// Delivery is where each run's report goes. Omitted, it is the home
	// channel (chat).
	// +kubebuilder:default={}
	// +optional
	Delivery AgentScheduleDelivery `json:"delivery,omitempty"`

	// ConcurrencyPolicy is Forbid, the one policy: a slot that comes due
	// while a run is still going is skipped and counted.
	// +kubebuilder:validation:Enum=Forbid
	// +kubebuilder:default=Forbid
	// +optional
	ConcurrencyPolicy string `json:"concurrencyPolicy,omitempty"`

	// StartingDeadlineSeconds is how late a slot may still start. A slot
	// missed by more (an operator outage, a gateway that stayed down) is
	// counted and skipped. Defaults to 900.
	// +kubebuilder:validation:Minimum=60
	// +kubebuilder:validation:Maximum=86400
	// +kubebuilder:default=900
	// +optional
	StartingDeadlineSeconds *int64 `json:"startingDeadlineSeconds,omitempty"`

	// ActiveDeadlineSeconds is a deadline for each run that isn't applied
	// yet: the gateway validates it and doesn't pass it to the run, so a run
	// is bounded by the profile's lifecycle.activeDeadlineSeconds (capped by
	// the install's maxTaskDeadlineSeconds), counted from when the run
	// starts. A run that reported no terminal past the profile's queue
	// timeout, its Job's start, that deadline and a grace is recorded Lost. A
	// value other than the deadline runs get is noted on the Accepted
	// condition. Set a helper script's own bound
	// with the profile's spec.scripts[].timeoutSeconds.
	// +kubebuilder:validation:Minimum=60
	// +kubebuilder:validation:Maximum=86400
	// +optional
	ActiveDeadlineSeconds *int64 `json:"activeDeadlineSeconds,omitempty"`

	// MaxTurns caps how many model calls each turn of the run may make, as
	// its profile's turn budget (spec.harness.maxTurns, else the worker's
	// default of 20) does; a turn that resumes the run (a later message, the
	// answer after a delegation) counts again from zero. The run's turns get
	// the lower of the two: a schedule can lower the profile's cap, not raise
	// it, and a value above it leaves the profile's cap, which the Accepted
	// condition notes and the worker logs. A task the run delegates to keeps
	// its own profile's cap. A script run takes none: set it only with
	// prompt.
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=1000
	// +optional
	MaxTurns *int32 `json:"maxTurns,omitempty"`
}

// AgentSchedulePendingSlot is a run the reconciler has claimed but not yet
// seen accepted: it is written before the submission, so a restart re-sends
// the same idempotency key instead of firing twice or not at all.
type AgentSchedulePendingSlot struct {
	// SlotTime is the slot being run (now, for a run-now).
	SlotTime metav1.Time `json:"slotTime"`
	// IdempotencyKey identifies this run to the gateway.
	IdempotencyKey string `json:"idempotencyKey"`
	// RunNow is the run-now token this slot answers, when it is one.
	// +optional
	RunNow string `json:"runNow,omitempty"`
	// ClaimedAt is when the slot was claimed; the starting deadline is
	// counted from it for a run-now.
	ClaimedAt metav1.Time `json:"claimedAt"`
	// SubmitOutcomeUnknown is set once a submission of this slot reached
	// the bus and its answer did not arrive: the gateway may have started
	// the run. It stays set until the slot is taken or dropped.
	// +optional
	SubmitOutcomeUnknown bool `json:"submitOutcomeUnknown,omitempty"`
}

// AgentScheduleSkipCounts counts slots that did not run, by reason.
type AgentScheduleSkipCounts struct {
	// AlreadyRunning: the last run was still going (Forbid).
	AlreadyRunning int64 `json:"alreadyRunning"`
	// MissedWindow: the slot was more than the starting deadline late.
	MissedWindow int64 `json:"missedWindow"`
	// Suspended: the schedule was suspended.
	Suspended int64 `json:"suspended"`
	// IdleHeld: nobody had written to the install for long enough that the
	// idle hold kept a built-in, migrated or chat-made schedule's slot from
	// running (the CRON_IDLE_THROTTLE_DAYS and CRON_IDLE_HIBERNATE_DAYS stages).
	// +optional
	IdleHeld int64 `json:"idleHeld,omitempty"`
	// GatewayUnavailable: the gateway did not accept the run within the
	// starting deadline.
	GatewayUnavailable int64 `json:"gatewayUnavailable"`
	// RateLimited: the gateway refused the run under the trigger's cap.
	RateLimited int64 `json:"rateLimited"`
	// CreatorUnauthorized: the gateway refused a user schedule's run because
	// its creator isn't accepted: the install no longer has an identity for
	// them, or the target profile's allowlist excludes them.
	// +optional
	CreatorUnauthorized int64 `json:"creatorUnauthorized,omitempty"`
	// RunClaimsOff: the gateway refused a user schedule's run because it
	// mints no run claims; user schedules need run claims on.
	// +optional
	RunClaimsOff int64 `json:"runClaimsOff,omitempty"`
}

// AgentScheduleRun is one run in the recent-runs ring.
type AgentScheduleRun struct {
	// TaskID is the run's task.
	TaskID string `json:"taskID"`
	// SlotTime is the slot it ran for.
	SlotTime metav1.Time `json:"slotTime"`
	// CompletionTime is when it ended.
	// +optional
	CompletionTime *metav1.Time `json:"completionTime,omitempty"`
	// Outcome is how it ended.
	Outcome string `json:"outcome"`
	// Delivery is how its report was delivered, once that is final: posted,
	// stored for want of a home channel, kept local, silent when clean, not
	// delivered, post_failed when the gateway gave up posting it, or
	// post_unknown when a post started or timed out with no outcome, so it
	// may be in the channel and is never retried. Empty until the gateway
	// reports a final value, and on a run it never does.
	// +kubebuilder:validation:Enum=no_delivery;local;silent;stored_no_home;posted;post_failed;post_unknown
	// +optional
	Delivery string `json:"delivery,omitempty"`
	// DeliveryReason is why the report was not posted, beside a Delivery of
	// post_failed or post_unknown: one of the gateway's fixed tokens, and
	// never the chat platform's error text, which stays in the gateway's log
	// and its record of the report. channel_refused: the channel was refused,
	// by the platform (the bot is not a member, or the channel is archived
	// or not found) or by the gateway's own check before posting (a channel
	// shared outside the workspace, a direct message, a malformed id).
	// credential_refused: the platform refused the gateway's credential;
	// check the bot token or app credential (invalid, revoked, expired or
	// lacking the scope to post). rate_limited: the platform rate-limited the post.
	// platform_unavailable: the platform could not be reached, timed out or
	// answered with a server error. route_unavailable: the gateway's notify
	// route did not take the post. no_answer: the post was started and no
	// answer came back in time. outcome_lost: a post started and its outcome
	// was never recorded. no_time: the gateway had no time left to post and
	// could not try again later. record_unavailable: the gateway could not read or
	// write the report's record. other: none of these. Empty on any other
	// Delivery, and when the gateway sends none.
	// +kubebuilder:validation:Pattern=`^[a-z][a-z0-9_]{0,63}$`
	// +optional
	DeliveryReason string `json:"deliveryReason,omitempty"`
	// Reason is why the run's task ended, as the gateway names it: the
	// bare token of the executor's terminal reason, for example
	// deadline-exceeded, script-timeout or canceled-by-request, and never
	// its detail; or no-stored-report, a completed run whose schedule stores
	// its report that stored none; or no-cluster-in-scope, such a run on an
	// install whose scope holds no cluster; or scope-listing-unavailable,
	// such a run whose cluster listing was unavailable. Empty when the run
	// succeeded, when the task gave no token the gateway knows, and on a Lost
	// run.
	// +kubebuilder:validation:Pattern=`^[A-Za-z0-9._-]{1,64}$`
	// +optional
	Reason string `json:"reason,omitempty"`
}

// AgentScheduleStatus is the schedule's run state. It is the run ledger: no
// state lives in a pod.
type AgentScheduleStatus struct {
	// ObservedGeneration is the .metadata.generation last reconciled.
	// +optional
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`
	// LastScheduleTime is the last slot that was run.
	// +optional
	LastScheduleTime *metav1.Time `json:"lastScheduleTime,omitempty"`
	// NextScheduleTime is the next slot due.
	// +optional
	NextScheduleTime *metav1.Time `json:"nextScheduleTime,omitempty"`
	// Schedule is the cron expression NextScheduleTime was computed from. A
	// spec.schedule that differs moves the next slot to the new schedule's.
	// +optional
	Schedule string `json:"schedule,omitempty"`
	// TimeZone is the spec.timeZone NextScheduleTime was computed in, empty
	// for UTC and its aliases. A spec.timeZone that differs moves the next
	// slot to the new zone's.
	// +optional
	TimeZone string `json:"timeZone,omitempty"`
	// PendingSlot is a claimed run not yet accepted by the gateway.
	// +optional
	PendingSlot *AgentSchedulePendingSlot `json:"pendingSlot,omitempty"`
	// ActiveTaskID is the run in flight, if any.
	// +optional
	ActiveTaskID string `json:"activeTaskID,omitempty"`
	// ActiveTaskStartedAt is when the run in flight was accepted.
	// +optional
	ActiveTaskStartedAt *metav1.Time `json:"activeTaskStartedAt,omitempty"`
	// ActiveTaskDeadlineSeconds is the deadline of the run in flight, in seconds after ActiveTaskStartedAt, as given when it was accepted.
	// +kubebuilder:validation:Minimum=1
	// +optional
	ActiveTaskDeadlineSeconds *int64 `json:"activeTaskDeadlineSeconds,omitempty"`
	// LastTaskID is the most recent run's task.
	// +optional
	LastTaskID string `json:"lastTaskID,omitempty"`
	// LastCompletionTime is when the most recent run ended.
	// +optional
	LastCompletionTime *metav1.Time `json:"lastCompletionTime,omitempty"`
	// LastOutcome is how the most recent run ended.
	// +kubebuilder:validation:Enum=Succeeded;Failed;Cancelled;Lost
	// +optional
	LastOutcome string `json:"lastOutcome,omitempty"`
	// LastReason is the last run's Reason.
	// +kubebuilder:validation:Pattern=`^[A-Za-z0-9._-]{1,64}$`
	// +optional
	LastReason string `json:"lastReason,omitempty"`
	// LastHandledRunNow is the last run-now token acted on.
	// +optional
	LastHandledRunNow string `json:"lastHandledRunNow,omitempty"`
	// LastHandledStop is the last stop token acted on.
	// +optional
	LastHandledStop string `json:"lastHandledStop,omitempty"`
	// StoppedTaskID is the run in flight a stop was sent for, until it
	// settles: a run-now asked for meanwhile waits for it to end rather than
	// adopting it.
	// +optional
	StoppedTaskID string `json:"stoppedTaskID,omitempty"`
	// SkipCounts counts slots that did not run.
	// +optional
	SkipCounts AgentScheduleSkipCounts `json:"skipCounts,omitempty"`
	// PostFailed counts runs whose report the gateway couldn't post to chat,
	// after its redeliveries or with no time left to try (Delivery
	// post_failed).
	// +optional
	PostFailed int64 `json:"postFailed,omitempty"`
	// PostUnknown counts runs whose report post started or timed out with no
	// outcome (Delivery post_unknown): it may be in the channel, and the
	// gateway never posts it again.
	// +optional
	PostUnknown int64 `json:"postUnknown,omitempty"`
	// DeliveryFailing is true from the run whose post failed for the second
	// time with no post between (post_failed twice in a row, silent, local
	// and post_unknown runs being no evidence either way) until a run's
	// report is posted again. It outlives the runs RecentRuns keeps, so a
	// streak that silent runs push out of the list still counts: the
	// PlatformAgent's ChatDeliveryHealthy condition reads it.
	// +optional
	DeliveryFailing bool `json:"deliveryFailing,omitempty"`
	// DeliveryFailingReason is the gateway's reason token on the newest
	// failed post while DeliveryFailing holds.
	// +kubebuilder:validation:Pattern=`^[a-z][a-z0-9_]{0,63}$`
	// +optional
	DeliveryFailingReason string `json:"deliveryFailingReason,omitempty"`
	// RecentRuns are the last ten runs, newest first.
	// +kubebuilder:validation:MaxItems=10
	// +optional
	RecentRuns []AgentScheduleRun `json:"recentRuns,omitempty"`
	// MigratedRefused counts a migrated schedule's consecutive runs the
	// gateway refused. At two it stops firing (Accepted=False,
	// MigratedRunRefused), so its Hermes cron copy runs again, until
	// something its basis records changes. Only on migrated schedules.
	// +optional
	MigratedRefused *AgentScheduleMigratedRefused `json:"migratedRefused,omitempty"`
	// Conditions are the latest observations of the schedule.
	// +listType=map
	// +listMapKey=type
	// +optional
	Conditions []metav1.Condition `json:"conditions,omitempty"`
}

// AgentScheduleMigratedRefused is a migrated schedule's run refusals and
// what they were refused under: the stop lasts while the basis is unchanged.
type AgentScheduleMigratedRefused struct {
	// Count is the refusals in a row, reset only by a run the gateway takes
	// (or by its stop clearing).
	// +kubebuilder:validation:Minimum=0
	Count int32 `json:"count"`
	// Reason is the gateway's last refusal.
	// +kubebuilder:validation:MaxLength=1024
	// +optional
	Reason string `json:"reason,omitempty"`
	// Since is when the first refusal in the row came.
	// +optional
	Since *metav1.Time `json:"since,omitempty"`
	// ProfileUID is the profile's uid when refused.
	// +kubebuilder:validation:MaxLength=128
	// +optional
	ProfileUID string `json:"profileUID,omitempty"`
	// ProfileGeneration is the profile's generation when refused.
	// +optional
	ProfileGeneration int64 `json:"profileGeneration,omitempty"`
	// AgentGeneration is the PlatformAgent's generation when refused.
	// +optional
	AgentGeneration int64 `json:"agentGeneration,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:printcolumn:name="Schedule",type=string,JSONPath=`.spec.schedule`
// +kubebuilder:printcolumn:name="Profile",type=string,JSONPath=`.spec.profileRef.name`
// +kubebuilder:printcolumn:name="Suspend",type=boolean,JSONPath=`.spec.suspend`
// +kubebuilder:printcolumn:name="Next",type=string,JSONPath=`.status.nextScheduleTime`
// +kubebuilder:printcolumn:name="Last",type=string,JSONPath=`.status.lastOutcome`
// +kubebuilder:printcolumn:name="Reason",type=string,JSONPath=`.status.lastReason`

// AgentSchedule runs a prompt, or a built-in schedule's helper script, on an
// AgentProfile on a cron schedule, each run an Unattended task submitted
// through the A2A gateway (docs/designs/scheduling-on-profiles.md).
type AgentSchedule struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`

	Spec   AgentScheduleSpec   `json:"spec,omitempty"`
	Status AgentScheduleStatus `json:"status,omitempty"`
}

// +kubebuilder:object:root=true

// AgentScheduleList contains a list of AgentSchedule.
type AgentScheduleList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []AgentSchedule `json:"items"`
}

func init() {
	SchemeBuilder.Register(&AgentSchedule{}, &AgentScheduleList{})
}

// AgentScheduleSettings is a built-in schedule's helper settings, one section
// per helper. Each section is the PlatformAgent's own field type, so its
// limits are the PlatformAgent's.
type AgentScheduleSettings struct {
	// StallWatch is spec.harness.stallWatch, for the stall watch's script.
	// +optional
	StallWatch *StallWatchSpec `json:"stallWatch,omitempty"`
}
