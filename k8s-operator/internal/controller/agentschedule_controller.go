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
	"context"
	"errors"
	"fmt"
	"os"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/robfig/cron/v3"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/metrics"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// AgentSchedulesEnvVar turns the AgentSchedule reconciler off. On by default
// (gke-labs/kube-agents#5617): the profile dispatcher runs by default and the
// trigger ingress has landed. "false" turns it off (the chart's
// operator.agentSchedules.enabled=false): an AgentSchedule is then stored and
// nothing fires, and the operator holds no trigger grant.
const AgentSchedulesEnvVar = "A2A_AGENT_SCHEDULES"

// a2aScheduleCheckEnvVar arms the gateway's schedule check
// (a2a/gateway Config.ScheduleCheck): set on the gateway, with its Role's
// AgentSchedules read, whenever AgentSchedulesEnabled.
const a2aScheduleCheckEnvVar = "A2A_SCHEDULE_CHECK"

// AgentSchedulesEnabled reports whether the operator runs schedules: unless
// A2A_AGENT_SCHEDULES is "false" (any case). Any other value, unset included,
// is on.
func AgentSchedulesEnabled() bool {
	return !strings.EqualFold(strings.TrimSpace(os.Getenv(AgentSchedulesEnvVar)), "false")
}

// The Accepted condition's reasons.
const (
	agentScheduleReasonValid           = "ScheduleValid"
	agentScheduleReasonInvalidSchedule = "InvalidSchedule"
	// agentScheduleReasonUnknownTimeZone: spec.timeZone names a zone the
	// operator's time zone database doesn't hold.
	agentScheduleReasonUnknownTimeZone   = "UnknownTimeZone"
	agentScheduleReasonProfileNotFound   = "ProfileNotFound"
	agentScheduleReasonProfileDisallowed = "ProfileTierDisallowed"
	agentScheduleReasonNoPlatformAgent   = "NoPlatformAgent"
	// agentScheduleReasonUserDeferred: a user schedule with a creator that is
	// admitted (written under the creator policy in place; within the limits;
	// its profile exists) but doesn't fire yet, since its PlatformAgent's run
	// claims are off (the RunClaims condition not True, #5624 Track 7) and the
	// gateway refuses a user run without them. An admitted migrated schedule
	// fires instead (acceptMigrated).
	agentScheduleReasonUserDeferred = "UserSchedulesDeferred"
	// agentScheduleReasonUserAdmitted: a user schedule with a creator that is
	// admitted and fires: its PlatformAgent mints run claims, so each run is
	// submitted under the user origin and runs at its creator's tier
	// (acceptUser).
	agentScheduleReasonUserAdmitted = "UserScheduleAdmitted"
	// agentScheduleEventRunNowIgnored: the Warning a not-admitted user
	// schedule's run-now token gets (ignoreUserRunNow).
	agentScheduleEventRunNowIgnored = "RunNowIgnored"
	// agentScheduleEventClaimDropped: the Warning a user schedule's claim
	// waiting on a gateway retry gets when run claims turn off before the
	// gateway takes it (holdUserSchedule).
	agentScheduleEventClaimDropped = "ClaimDropped"
	// agentScheduleEventClaimDroppedOutcomeUnknown: the Warning a claimed
	// slot gets when it is dropped while its profile's pin is not in force
	// after a submission whose answer did not arrive (refuseForProfilePin).
	agentScheduleEventClaimDroppedOutcomeUnknown = "ClaimDroppedOutcomeUnknown"
	// agentScheduleEventRunStoredNoReport,
	// agentScheduleEventRunHadNoClusterInScope and
	// agentScheduleEventRunScopeListingUnavailable: the Warnings a built-in
	// run gets when the gateway fails it for storing no report (#9934), one
	// per cause so they filter apart: the second is the install's scope
	// holding no cluster, a configuration state rather than a run going
	// wrong; the third is the run's cluster listing being unavailable
	// (#9652), so whether the scope held a cluster is not known.
	agentScheduleEventRunStoredNoReport          = "RunStoredNoReport"
	agentScheduleEventRunHadNoClusterInScope     = "RunHadNoClusterInScope"
	agentScheduleEventRunScopeListingUnavailable = "RunScopeListingUnavailable"
	// agentScheduleCauseNoStoredReport, agentScheduleCauseNoClusterInScope and
	// agentScheduleCauseScopeListingUnavailable are the reasons the gateway
	// fails such a run with (#7966, #9372, #9652). The
	// modules can't import each other, so both hold their constants to
	// a2a/lib/testdata/schedule-run-causes.json.
	agentScheduleCauseNoStoredReport          = "no-stored-report"
	agentScheduleCauseNoClusterInScope        = "no-cluster-in-scope"
	agentScheduleCauseScopeListingUnavailable = "scope-listing-unavailable"
	// agentScheduleReasonNeedsAdoption: a user schedule with no creator
	// stamped on it that isn't a migrated one (one written around the
	// broker, say), a creator not written under the live creator policy
	// (created-under-policy isn't its uid), or a migrated schedule created
	// before the provenance policy in force: so no one's tier to run at. The
	// schedule tool's confirm adopts it.
	agentScheduleReasonNeedsAdoption = "NeedsAdoption"
	// agentScheduleReasonKeptOnly: a record the Hermes cron import kept from
	// a job it couldn't import to run (its store-only code is not one that
	// runs, migratedStoreOnlyRunnable). It never runs, and no adoption lifts
	// that: a confirm that brings the job back makes a new schedule from the
	// kept record.
	agentScheduleReasonKeptOnly = "KeptOnly"
	// keptOnlyStoredNote and keptOnlySHA256OnlyNote end a KeptOnly message:
	// the first only where the import stored the original record
	// (MigratedOriginalAnnotation set), the second otherwise.
	keptOnlyStoredNote     = "; its original Hermes record is kept in its profile's originals Secret"
	keptOnlySHA256OnlyNote = "; only its original Hermes record's sha256 is kept"
	// agentScheduleReasonUserLimitExceeded: a user schedule beyond the
	// install's maxUserSchedules oldest, or firing more often than every
	// userScheduleMinInterval (design section 6; the reconciler is the
	// backstop for anything written around the broker).
	agentScheduleReasonUserLimitExceeded = "UserLimitExceeded"
	// agentScheduleReasonCreatorPolicyMissing: the AgentSchedule creator
	// admission policy isn't in place as shipped (creatorPolicyInPlace), so
	// no user schedule is admitted.
	agentScheduleReasonCreatorPolicyMissing = "CreatorPolicyMissing"
	// agentScheduleReasonProvenancePolicyMissing: a migrated schedule (the
	// Hermes cron import's marks, no creator) while the AgentSchedule
	// provenance admission policy isn't in place as shipped
	// (provenancePolicyInPlace): its marks are trusted, and it runs at its
	// profile's unattended tier, only while that policy keeps them to the
	// operator.
	agentScheduleReasonProvenancePolicyMissing = "ProvenancePolicyMissing"
	// agentScheduleReasonBuiltinNotFromOperator: labelled builtin, but not
	// one of the built-in schedules the install's PlatformAgent renders (a
	// schedule someone else labelled, say, before the admission policy
	// refused that), so it isn't read as built-in.
	agentScheduleReasonBuiltinNotFromOperator = "BuiltinNotFromOperator"
	// agentScheduleReasonInvalidName: a name the run's trigger can't carry.
	// The trigger name is schedule/<name>, and the gateway holds <name> to a
	// dot-free DNS-1123 label, so any other name would be refused at every
	// slot.
	agentScheduleReasonInvalidName = "InvalidName"
	// agentScheduleReasonProfileScriptUnknown: spec.script names a helper
	// script the referenced profile's spec.scripts doesn't list. The
	// dispatcher would refuse the run, so none is submitted; adding the
	// script to the profile accepts the schedule (the profile watch
	// re-queues it).
	agentScheduleReasonProfileScriptUnknown = "ProfileScriptUnknown"
	// agentScheduleReasonProfileScriptsOnly: the schedule asks a prompt of
	// a profile whose spec.scriptsOnly takes script runs alone (#5622). The
	// gateway would refuse every run, so none is submitted; a user schedule
	// can't name a script, so one on such a profile never runs.
	agentScheduleReasonProfileScriptsOnly = "ProfileScriptsOnly"
	// agentScheduleReasonProfilePinNotInForce: the schedule's profile is one
	// whose admission policy the PlatformAgent expects (the fleet-audit
	// profile while the chart's entry says its policy ships, the helpers
	// profile while the helper routes are requested), and that policy is not
	// in force (scheduleProfilePinRefusal). No scheduled run or run-now
	// fires, a run-now's token is marked handled, and the schedule is looked
	// at again in profilePinRetry, since nothing watches the policy.
	agentScheduleReasonProfilePinNotInForce = builtinSchedulesReasonProfilePinNotInForce
)

// The Submitted condition's reasons.
const (
	agentScheduleReasonSubmitted      = "RunSubmitted"
	agentScheduleReasonGatewayRefused = "GatewayRefused"
)

const (
	// agentProfileDefaultMaxTurns is the worker's turn budget when its profile
	// sets no spec.harness.maxTurns (the operator then sets no A2A_MAX_TURNS):
	// the worker adapter's defaultMaxTurns (a2a/cmd/worker-adapter/main.go). The
	// two modules don't share code; tests/test_default_max_turns_agree.py holds
	// them equal.
	agentProfileDefaultMaxTurns int32 = 20

	// userScheduleAdmittedMessage is an admitted user schedule's Accepted
	// message (UserSchedulesDeferred), before any note after it.
	userScheduleAdmittedMessage = "admitted: it has a creator written under the creator policy in force, is within the limits, and its profile exists; it fires once this PlatformAgent's run claims are on (spec.harness.tuning.runClaims, with its RunClaims condition True)"
	// migratedScheduleAdmittedMessage is the same for a migrated schedule.
	migratedScheduleAdmittedMessage = "admitted: migrated from Hermes cron under the provenance policy in force, within the limits, and its profile exists"

	// agentScheduleDefaultStartingDeadline and the active deadline are the
	// CRD defaults, used when a stored object predates the defaulting.
	agentScheduleDefaultStartingDeadline = 900 * time.Second
	agentScheduleDefaultActiveDeadline   = 3600 * time.Second
	// agentScheduleLostGrace is how long past its active deadline a run may
	// go without a terminal before it is recorded Lost (design section 2).
	agentScheduleLostGrace = 5 * time.Minute
	// agentScheduleJobStart mirrors the dispatcher's default jobStartSeconds
	// (a2a/dispatch/job.go defaultJobStart), which the operator doesn't
	// override: how long a Job-mode task's pod may take to be Ready before
	// its deadline starts.
	agentScheduleJobStart = 5 * time.Minute
	// agentScheduleActivePoll is how often a run in flight is checked for
	// its terminal while no event says it ended.
	agentScheduleActivePoll = 30 * time.Second
	// agentScheduleRetry is the back-off for a slot the gateway did not take.
	agentScheduleRetry = 15 * time.Second
	// agentScheduleRecentRuns bounds status.recentRuns.
	agentScheduleRecentRuns = 10
	// agentScheduleMaxSlotWalk bounds the walk to the latest missed slot.
	agentScheduleMaxSlotWalk = 100000
)

// ErrScheduleGatewayUnavailable is a submission the gateway did not answer:
// the slot stays claimed and is retried with the same idempotency key.
var ErrScheduleGatewayUnavailable = errors.New("the gateway did not accept the submission")

// ErrScheduleSubmitOutcomeUnknown is a submission that reached the bus and
// whose answer did not arrive, or did not decode: the gateway may have
// started the run. It comes wrapped with ErrScheduleGatewayUnavailable, so
// the slot is retried as for any submission the gateway did not answer.
var ErrScheduleSubmitOutcomeUnknown = errors.New("the submission was sent and its answer did not arrive")

// ErrScheduleRateLimited is the gateway refusing a run under the trigger's
// cap: the slot is counted and dropped, never retried.
var ErrScheduleRateLimited = errors.New("the gateway refused the submission under the trigger's rate cap")

// ErrScheduleCreatorUnauthorized is the gateway refusing a user schedule's
// run because its creator is no longer accepted (#5624): the install no
// longer has an identity for them, or the target profile's allowlist excludes
// them. The slot is counted and dropped, never retried, and nothing falls back
// to another tier.
var ErrScheduleCreatorUnauthorized = errors.New("the gateway refused the run: its creator isn't accepted by this install or by the target profile")

// ErrScheduleRunClaimsOff is the gateway refusing a user schedule's run
// because it mints no run claims (A2A_MINT_RUN_CLAIMS off, #5624): a user run
// never goes without its scheduledRun marker. Counted and dropped, never
// retried; turning the switch on is what enables user schedules.
var ErrScheduleRunClaimsOff = errors.New("the gateway refused the run: user schedules need run claims on (A2A_MINT_RUN_CLAIMS)")

// runReasonShape is the CRD's pattern for a run's Reason, the gateway's own
// token alphabet (reasonToken: letters, digits, '.', '_', '-'). The gateway sends
// only tokens from its reason tables, all of this shape
// (TestRunReasonTokensFitTheOperatorsPattern pins that across the modules);
// anything else is dropped here rather than failing the status write.
var runReasonShape = regexp.MustCompile(`^[A-Za-z0-9._-]{1,64}$`)

// deliveryReasonShape is the CRD's pattern for a run's DeliveryReason: the
// shape of the gateway's fixed tokens (lower-case words joined by '_'). A
// token of this shape is stored as it is, so one a newer gateway adds shows
// in status without an operator upgrade; the shape admits no spaces or
// punctuation, so an error's text never passes. Anything else is dropped
// rather than failing the status write.
var deliveryReasonShape = regexp.MustCompile(`^[a-z][a-z0-9_]{0,63}$`)

// ScheduleSubmission is one run, as the reconciler hands it to the gateway.
type ScheduleSubmission struct {
	IdempotencyKey string
	TriggerName    string
	Origin         string
	SlotTime       time.Time
	Schedule       *agentv1alpha1.AgentSchedule
}

// ScheduleSubmitter submits a run and returns its task id. The same
// idempotency key returns the same task id, so a re-send after a crash never
// starts a second run. It returns ErrScheduleGatewayUnavailable or
// ErrScheduleRateLimited for the two outcomes the reconciler treats apart.
type ScheduleSubmitter interface {
	Submit(ctx context.Context, sub ScheduleSubmission) (string, error)
}

// ScheduleTaskState is what the bus says about a run in flight.
type ScheduleTaskState struct {
	// Found is false when no record of the task remains.
	Found bool
	// Terminal is true once the task ended.
	Terminal bool
	// Outcome is the run's outcome when Terminal (an AgentScheduleOutcome).
	Outcome string
	// CompletedAt is when it ended.
	CompletedAt time.Time
	// Delivery is how its report was delivered (an AgentScheduleReport*
	// value), or empty while the gateway has no record of it.
	Delivery string
	// DeliveryReason is why the report was not posted, beside a Delivery of
	// post_failed or post_unknown: the gateway's bare token, or empty.
	DeliveryReason string
	// Reason is why it ended when Terminal: the gateway's bare reason
	// token, or empty.
	Reason string
}

// ScheduleTaskTracker reports on a run in flight.
type ScheduleTaskTracker interface {
	State(ctx context.Context, sched *agentv1alpha1.AgentSchedule, taskID string) (ScheduleTaskState, error)
}

// ScheduleTaskStopper stops a run in flight through the gateway, and returns
// the gateway's outcome: stopped, already_final or unknown_run.
type ScheduleTaskStopper interface {
	Stop(ctx context.Context, sched *agentv1alpha1.AgentSchedule, taskID string) (string, error)
}

// The skip reasons and run outcomes the metrics carry.
const (
	agentScheduleSkipSuspended          = "suspended"
	agentScheduleSkipIdleHeld           = "idle_held"
	agentScheduleSkipAlreadyRunning     = "already_running"
	agentScheduleSkipMissedWindow       = "missed_window"
	agentScheduleSkipGatewayUnavailable = "gateway_unavailable"
	agentScheduleSkipRateLimited        = "rate_limited"
	agentScheduleSkipRefused            = "refused"
	// agentScheduleSkipProvenanceChanged: a migrated run not submitted
	// because the check just before the submit (migratedStillAdmitted)
	// failed: the provenance policy gone or loosened since the pass's
	// admission.
	agentScheduleSkipProvenanceChanged   = "provenance_changed"
	agentScheduleSkipCreatorUnauthorized = "creator_unauthorized"
	agentScheduleSkipRunClaimsOff        = "run_claims_off"
	agentScheduleRunSubmitted            = "submitted"
)

var (
	agentScheduleRunsTotal = prometheus.NewCounterVec(prometheus.CounterOpts{
		Name: "kubeagents_schedule_runs_total",
		Help: "Scheduled runs by outcome (submitted, succeeded, failed, cancelled, lost).",
	}, []string{"schedule", "outcome"})
	agentScheduleSkipsTotal = prometheus.NewCounterVec(prometheus.CounterOpts{
		Name: "kubeagents_schedule_skips_total",
		Help: "Scheduled slots that did not run, by reason.",
	}, []string{"schedule", "reason"})
	// agentScheduleDeliveriesTotal counts each run's report delivery once,
	// when the gateway's answer is final (recordDelivery), by delivery and,
	// beside post_failed and post_unknown, the gateway's reason token. It is
	// the alerting hook beside the ChatDeliveryHealthy condition (#5622).
	agentScheduleDeliveriesTotal = prometheus.NewCounterVec(prometheus.CounterOpts{
		Name: "kubeagents_schedule_deliveries_total",
		Help: "Scheduled runs' report deliveries once final, by delivery (posted, post_failed, post_unknown, silent, local, stored_no_home, no_delivery) and, for post_failed and post_unknown, the gateway's reason token.",
	}, []string{"schedule", "delivery", "reason"})
)

func init() {
	metrics.Registry.MustRegister(agentScheduleRunsTotal, agentScheduleSkipsTotal, agentScheduleDeliveriesTotal)
}

// schedulePass is one Reconcile's state: the metrics it counted, which go
// out only once the status write that records them succeeds (a conflict's
// retry would count them again), and the run deadline its profile sets.
type schedulePass struct {
	metrics []prometheus.Counter
	// events are the Warnings the pass decided on, sent like metrics once
	// the status they describe is stored, so a write that fails and a pass
	// that settles the run again don't send them twice.
	events []func()
	// activeDeadline is how long after submission a run may still be
	// legitimately running: the profile's queue timeout, the Job's start
	// and the profile's capped deadline.
	activeDeadline time.Duration
	// offerWindow is how long after submission a run may still be waiting
	// for the dispatcher's offer: the profile's queue timeout and the Job's
	// start.
	offerWindow time.Duration
	// origin is the schedule's origin (agentScheduleOrigin), once accept()
	// has read it; "" when accept() stopped before that.
	origin string
	// stored is the status as last read or written, so an unchanged status
	// isn't written again.
	stored agentv1alpha1.AgentScheduleStatus
	// capReadPolicy is whether the user schedule cap's verdict rested on an
	// admission policy this schedule doesn't itself need: the provenance
	// policy (a migrated schedule ahead counted only while it holds), or, for
	// a migrated schedule, the creator policy (a stamped one ahead counted
	// only while it holds). Nothing watches either policy, and the
	// neighbours' own status moves don't requeue it, so such a schedule is
	// retried.
	capReadPolicy bool
	// runClaimsOffCron is set, to the schedule's parsed cron, when accept()
	// found an admitted user schedule with a creator deferred only because
	// its PlatformAgent's run claims are off (holdUserSchedule).
	runClaimsOffCron cron.Schedule
	// pinRefused: accept() refused the schedule because its profile's
	// admission policy is expected and not in force
	// (agentScheduleReasonProfilePinNotInForce).
	pinRefused bool
}

func (p *schedulePass) count(c prometheus.Counter) { p.metrics = append(p.metrics, c) }

// AgentScheduleReconciler fires AgentSchedules: when a slot comes due it
// claims it in status, submits an Unattended task through the gateway, and
// records the run (docs/designs/scheduling-on-profiles.md, section 2). It runs
// only on the elected operator leader, as every controller does.
type AgentScheduleReconciler struct {
	client.Client
	Scheme *runtime.Scheme
	// Recorder emits the schedule's Warnings (a run-now it ignores, a run
	// failed for storing no report); nil
	// emits none.
	Recorder  record.EventRecorder
	Submitter ScheduleSubmitter
	Tracker   ScheduleTaskTracker
	Stopper   ScheduleTaskStopper
	// Now is the clock; nil means time.Now.
	Now func() time.Time
	// BuiltinNames, when set, replaces the built-in set the PlatformAgent
	// renders (agentScheduleBuiltinNames). Tests set it.
	BuiltinNames func(*agentv1alpha1.PlatformAgent) []string
	// ReplacingNames, when set, replaces the built-in rows that replace a
	// Hermes cron job of their name (agentScheduleReplacingNames). Tests set it.
	ReplacingNames func(*agentv1alpha1.PlatformAgent) []string
	// APIReader reads the AgentSchedule creator admission policy uncached
	// (creatorPolicyInPlace): the operator may get it by name and nothing
	// more, so a cached read, which lists and watches, would be refused.
	APIReader client.Reader
	// TiersUnreadable is the operator's role refusing to read Tiers: the
	// schedule's profile is then narrowed against the built-in tiers alone,
	// as the AgentProfile controller's is (renderedUnattendedTier).
	TiersUnreadable bool
	// CreatorPolicySignalled, when set, replaces the chart's signal that it
	// rendered the creator admission policy (A2A_AGENTSCHEDULE_CREATOR_POLICY).
	// Tests set it.
	CreatorPolicySignalled func() bool
	// OperatorUsername, when set, replaces the operator's own username as
	// the API server reports it (operatorUsername), the one identity the
	// creator policy may exempt. Tests set it.
	OperatorUsername func(context.Context) (string, error)

	selfMu   sync.Mutex
	selfName string
}

func (r *AgentScheduleReconciler) now() time.Time {
	if r.Now != nil {
		return r.Now().UTC()
	}
	return time.Now().UTC()
}

// parseAgentSchedule reads a schedule as the CronJob controller does: five
// standard fields, no seconds, in UTC. A zone comes from spec.timeZone
// (parseAgentScheduleIn), never a prefix on the expression.
func parseAgentSchedule(expr string) (cron.Schedule, error) {
	if strings.Contains(expr, "TZ=") {
		return nil, fmt.Errorf("a schedule takes no time zone prefix: set spec.timeZone")
	}
	return cron.ParseStandard(expr)
}

func durationOr(seconds *int64, def time.Duration) time.Duration {
	if seconds == nil || *seconds <= 0 {
		return def
	}
	return time.Duration(*seconds) * time.Second
}

// AgentScheduleTriggerName is a schedule's trigger name, as the gateway
// verifies it and the run's grant carries it.
func AgentScheduleTriggerName(sched *agentv1alpha1.AgentSchedule) string {
	return "schedule/" + sched.Name
}

// agentScheduleBuiltinNames is the set of built-in schedules the install's
// PlatformAgent renders: the names of the table the PlatformAgent reconciler
// renders from (builtinSchedules, platformagent_builtin_schedules.go), so a
// schedule is read as built-in only when the operator would have written it.
//
// That renderer must own the whole object it renders: a schedule someone
// created under a built-in's name before the admission policy existed has to
// be overwritten in full (labels, references and spec) or deleted and
// created again, never adopted by name with its content kept.
func agentScheduleBuiltinNames(agent *agentv1alpha1.PlatformAgent) []string {
	if !AgentSchedulesEnabled() {
		return nil
	}
	return builtinScheduleNames(builtinSchedules(agent))
}

// agentScheduleReplacingNames is the built-in rows the install renders that
// replace the Hermes cron job of their name (hermesCronReplacingRow). Their
// runs are held while that job still runs on Hermes cron
// (replacingBuiltinYielded).
func agentScheduleReplacingNames(agent *agentv1alpha1.PlatformAgent) []string {
	var names []string
	for _, row := range builtinSchedules(agent) {
		if hermesCronReplacingRow(row) {
			names = append(names, row.Name)
		}
	}
	return names
}

// replacingNames is the reconciler's replacing set: ReplacingNames when a
// test sets it, the rendered set otherwise.
func (r *AgentScheduleReconciler) replacingNames(agent *agentv1alpha1.PlatformAgent) []string {
	if r.ReplacingNames != nil {
		return r.ReplacingNames(agent)
	}
	return agentScheduleReplacingNames(agent)
}

// builtinNames is the reconciler's built-in set: BuiltinNames when a test
// sets it, the rendered set otherwise.
func (r *AgentScheduleReconciler) builtinNames(agent *agentv1alpha1.PlatformAgent) []string {
	if r.BuiltinNames != nil {
		return r.BuiltinNames(agent)
	}
	return agentScheduleBuiltinNames(agent)
}

// agentScheduleOrigin is builtin only for a schedule the operator rendered:
// its controller is the install's PlatformAgent, its origin label reads
// builtin, and its name is one of the built-in schedules that PlatformAgent
// renders. The admission policy (config/admission/agentschedule-builtin-
// policy.yaml) keeps anyone but the operator from setting the label or the
// controller reference, and the name check covers a schedule written before
// the policy existed: whoever created it set both, and nothing it carries
// (its managed fields name a client-chosen manager) proves who. A builtin
// origin unlocks a built-in audit's report stream (design section 1); the
// gateway checks the stream against the trigger again.
func agentScheduleOrigin(sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent, builtins []string) string {
	if agent != nil && metav1.IsControlledBy(sched, agent) && controlledByAPlatformAgent(sched) &&
		sched.Labels[agentv1alpha1.AgentScheduleOriginLabel] == agentv1alpha1.AgentScheduleOriginBuiltin &&
		slices.Contains(builtins, sched.Name) {
		return agentv1alpha1.AgentScheduleOriginBuiltin
	}
	return agentv1alpha1.AgentScheduleOriginUser
}

// agentScheduleScriptProblem says why a schedule's prompt or script can't
// run, or "" when they can. Exactly one of them is set, and a script sets
// neither skills nor maxTurns, which the CRD's rules hold too; this is the
// same check for an object stored without them. A script runs only on a
// built-in schedule (agentScheduleOrigin): a helper script runs with no model
// in the loop, so only the operator may pick one, and the gateway, dispatcher
// and worker each check the script again. Whether the profile lists the
// script is accept()'s check, once it has read the profile. spec.writes is
// held the same way: the operator alone copies write families to a built-in
// (platformagent_unattended_writes.go), so any other schedule that carries
// them is not accepted. spec.settings likewise: the operator alone copies the
// install's helper settings onto a built-in (platformagent_schedule_settings.go).
func agentScheduleScriptProblem(sched *agentv1alpha1.AgentSchedule, origin string) string {
	hasPrompt, hasScript := sched.Spec.Prompt != "", sched.Spec.Script != ""
	switch {
	case len(sched.Spec.Writes) > 0 && origin != agentv1alpha1.AgentScheduleOriginBuiltin:
		return "spec.writes names write families, which only a built-in schedule the PlatformAgent renders may carry"
	case sched.Spec.Settings != nil && origin != agentv1alpha1.AgentScheduleOriginBuiltin:
		return "spec.settings carries helper settings, which only a built-in schedule the PlatformAgent renders may carry"
	case hasPrompt == hasScript:
		return "exactly one of spec.prompt and spec.script must be set"
	case hasScript && (len(sched.Spec.Skills) > 0 || sched.Spec.MaxTurns != nil):
		return "spec.skills and spec.maxTurns apply to a model run; a script run takes neither"
	case hasScript && origin != agentv1alpha1.AgentScheduleOriginBuiltin:
		return fmt.Sprintf("spec.script names helper script %q, which only a built-in schedule the PlatformAgent renders may run", sched.Spec.Script)
	}
	return ""
}

// controlledByAPlatformAgent reports whether the schedule's controller
// reference names a PlatformAgent, not only its uid: metav1.IsControlledBy
// compares uids alone.
func controlledByAPlatformAgent(sched *agentv1alpha1.AgentSchedule) bool {
	ref := metav1.GetControllerOf(sched)
	return ref != nil && ref.Kind == "PlatformAgent" && ref.APIVersion == agentv1alpha1.GroupVersion.String()
}

func slotKey(sched *agentv1alpha1.AgentSchedule, slot time.Time) string {
	return fmt.Sprintf("schedule/%s/%s/%d", sched.Namespace, sched.Name, slot.Unix())
}

func runNowKey(sched *agentv1alpha1.AgentSchedule, token string) string {
	return fmt.Sprintf("run-now/%s/%s/%s", sched.Namespace, sched.Name, token)
}

// +kubebuilder:rbac:groups=admissionregistration.k8s.io,resources=validatingadmissionpolicies;validatingadmissionpolicybindings,resourceNames=kube-agents-agentschedule-creator,verbs=get
// +kubebuilder:rbac:groups=admissionregistration.k8s.io,resources=validatingadmissionpolicies;validatingadmissionpolicybindings,resourceNames=kube-agents-agentschedule-provenance,verbs=get
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=agentschedules,verbs=get;list;watch
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=agentschedules/status,verbs=get;update

func (r *AgentScheduleReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var sched agentv1alpha1.AgentSchedule
	if err := r.Get(ctx, req.NamespacedName, &sched); err != nil {
		if apierrors.IsNotFound(err) {
			// A deleted PlatformAgent's built-in schedules are collected
			// with it; the last one gone is the cue to close its bus
			// connection, which reconnects forever otherwise.
			return ctrl.Result{}, r.forgetIfNoAgent(ctx, req.Namespace)
		}
		return ctrl.Result{}, err
	}
	pass := &schedulePass{stored: *sched.Status.DeepCopy()}
	cronSched, agent, accepted, err := r.accept(ctx, &sched, pass)
	if err != nil {
		return ctrl.Result{}, err
	}
	if !accepted && pass.pinRefused {
		return r.refuseForProfilePin(ctx, &sched, cronSched, pass)
	}
	if !accepted && pass.runClaimsOffCron != nil {
		return r.holdUserSchedule(ctx, &sched, pass)
	}
	if !accepted {
		// A user schedule that isn't admitted runs no run-now: its token is
		// marked handled and a Warning says why (#5624). Left pending, a
		// token written before the creator policy held it (a creatorless
		// schedule anyone may annotate, adopted later) could fire at the
		// creator's tier once the schedule is admitted. A token and an
		// adoption that land before any reconcile sees the schedule
		// unadopted aren't caught here: the adopting writer clears run-now
		// (the schedule tool's change, when it ships).
		r.ignoreUserRunNow(&sched, pass)
		// Nothing fires; a profile or spec change requeues it. Nothing
		// watches the creator or provenance admission policy, which Helm may
		// apply after the operator rolls, so a schedule waiting on either is
		// retried. (An admitted migrated schedule is accepted, and retried
		// from the end of the firing pass instead.) So is any user schedule
		// whose place under the cap counted neighbours by a policy it doesn't
		// itself need (capReadPolicy): a policy change, or a neighbour's own
		// status move, requeues nothing, so without the retry a schedule kept
		// out by neighbours that no longer count would keep its verdict until
		// an unrelated event.
		if c := meta.FindStatusCondition(sched.Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted); c != nil &&
			(c.Reason == agentScheduleReasonCreatorPolicyMissing || c.Reason == agentScheduleReasonProvenancePolicyMissing || pass.capReadPolicy) {
			return ctrl.Result{RequeueAfter: creatorPolicyRetry}, r.writeStatus(ctx, &sched, pass)
		}
		return ctrl.Result{}, r.writeStatus(ctx, &sched, pass)
	}
	syncNextSlot(&sched, cronSched, r.now())
	return r.fire(ctx, &sched, cronSched, agent, pass)
}

// forgetIfNoAgent closes the submitter's bus connection for namespace when no
// PlatformAgent is left there.
func (r *AgentScheduleReconciler) forgetIfNoAgent(ctx context.Context, namespace string) error {
	var agents agentv1alpha1.PlatformAgentList
	if err := r.List(ctx, &agents, client.InNamespace(namespace)); err != nil {
		return err
	}
	if len(agents.Items) == 0 {
		r.forgetNamespace(namespace)
	}
	return nil
}

// forgetNamespace closes the submitter's bus connection for namespace, when
// the submitter holds one (the bus submitter does; a test's fake doesn't).
func (r *AgentScheduleReconciler) forgetNamespace(namespace string) {
	if f, ok := r.Submitter.(interface{ forget(namespace string) }); ok {
		f.forget(namespace)
	}
}

// accept sets the Accepted condition: the schedule parses and its name is
// valid; for a built-in, its profile exists, allows the unattended tier, and
// lists the schedule's script if it names one; for a user schedule,
// userScheduleProblem's checks (a creator or the migration's marks, the
// limits, the profile exists; a tier only for a migrated one, whose profile
// must allow unattended). The gateway checks the tier again at every submission, and the
// dispatcher the script, since a profile can change after this ran.
func (r *AgentScheduleReconciler) accept(ctx context.Context, sched *agentv1alpha1.AgentSchedule, pass *schedulePass) (cron.Schedule, *agentv1alpha1.PlatformAgent, bool, error) {
	cond := metav1.Condition{Type: agentv1alpha1.AgentScheduleConditionAccepted, ObservedGeneration: sched.Generation}
	sched.Status.ObservedGeneration = sched.Generation
	cronSched, perr := parseAgentScheduleIn(sched.Spec.Schedule, sched.Spec.TimeZone)
	if errors.Is(perr, errUnknownTimeZone) {
		cond.Status, cond.Reason = metav1.ConditionFalse, agentScheduleReasonUnknownTimeZone
		cond.Message = fmt.Sprintf("spec.timeZone %q: %v", sched.Spec.TimeZone, errUnknownTimeZone)
		meta.SetStatusCondition(&sched.Status.Conditions, cond)
		return nil, nil, false, nil
	}
	if perr == nil && cronSched.Next(r.now()).IsZero() {
		// A schedule no date matches (the 30th of February): the parser's
		// Next gives up and returns the zero time, which would read as a
		// slot that is always due.
		perr = errors.New("no date matches it")
	}
	if perr != nil {
		cond.Status, cond.Reason = metav1.ConditionFalse, agentScheduleReasonInvalidSchedule
		cond.Message = fmt.Sprintf("schedule %q does not parse: %v", sched.Spec.Schedule, perr)
		if errors.Is(perr, errLocalTimeZone) {
			cond.Message = fmt.Sprintf("spec.timeZone: %v", perr)
		}
		meta.SetStatusCondition(&sched.Status.Conditions, cond)
		return nil, nil, false, nil
	}
	if errs := validation.IsDNS1123Label(sched.Name); len(errs) > 0 {
		cond.Status, cond.Reason = metav1.ConditionFalse, agentScheduleReasonInvalidName
		cond.Message = fmt.Sprintf("the name must be a dot-free DNS-1123 label, since the run's trigger is schedule/<name>: %s", strings.Join(errs, "; "))
		meta.SetStatusCondition(&sched.Status.Conditions, cond)
		return nil, nil, false, nil
	}
	// A schedule fires only in an install's namespace, through the active
	// PlatformAgent's gateway (activeAgentOf: a newer agent there is parked).
	// Elsewhere it would submit as the install's trigger under a name nothing
	// there owns.
	agent, err := activeAgent(ctx, r, sched.Namespace)
	if err != nil {
		return nil, nil, false, err
	}
	if agent == nil {
		r.forgetNamespace(sched.Namespace)
		cond.Status, cond.Reason = metav1.ConditionFalse, agentScheduleReasonNoPlatformAgent
		cond.Message = "no active PlatformAgent in this namespace: there is none, or the one there is parked behind the cluster's active agent; schedules run only in the active install's namespace"
		meta.SetStatusCondition(&sched.Status.Conditions, cond)
		return nil, nil, false, nil
	}
	origin := agentScheduleOrigin(sched, agent, r.builtinNames(agent))
	pass.origin = origin
	if origin == agentv1alpha1.AgentScheduleOriginBuiltin && scheduleZone(sched.Spec.TimeZone) != "" {
		cond.Status, cond.Reason = metav1.ConditionFalse, agentScheduleReasonInvalidSchedule
		cond.Message = fmt.Sprintf("a built-in schedule is read in UTC and takes no spec.timeZone (%q): the operator renders its schedule", sched.Spec.TimeZone)
		meta.SetStatusCondition(&sched.Status.Conditions, cond)
		return nil, nil, false, nil
	}
	if msg := agentScheduleScriptProblem(sched, origin); msg != "" {
		cond.Status, cond.Reason, cond.Message = metav1.ConditionFalse, agentScheduleReasonInvalidSchedule, msg
		meta.SetStatusCondition(&sched.Status.Conditions, cond)
		return nil, nil, false, nil
	}
	// Ahead of every origin's own checks, so no schedule on a pinned profile
	// fires while its pin is expected and not in force.
	if why := scheduleProfilePinRefusal(ctx, r.profilePinChecker(), agent, sched); why != "" {
		cond.Status, cond.Reason, cond.Message = metav1.ConditionFalse, agentScheduleReasonProfilePinNotInForce, why
		pass.pinRefused = true
		meta.SetStatusCondition(&sched.Status.Conditions, cond)
		// The schedule, parsed: the refusal still moves a claimed cadence
		// slot to the next one (dropPending).
		return cronSched, nil, false, nil
	}
	if origin != agentv1alpha1.AgentScheduleOriginBuiltin {
		cond.Status = metav1.ConditionFalse
		switch {
		case sched.Labels[agentv1alpha1.AgentScheduleOriginLabel] == agentv1alpha1.AgentScheduleOriginBuiltin:
			cond.Reason = agentScheduleReasonBuiltinNotFromOperator
			cond.Message = "labelled builtin, but not a built-in schedule this install's PlatformAgent renders, so it runs as nothing"
		default:
			reason, msg, err := r.userScheduleProblem(ctx, sched, agent, cronSched, pass)
			if err != nil {
				return nil, nil, false, err
			}
			if reason == agentScheduleReasonUserDeferred && migratedSchedule(sched) {
				// Admitted and migrated: it fires at its profile's
				// unattended tier (decided on #9880), under the migrated
				// trigger origin, whatever the run claims.
				return r.acceptMigrated(ctx, sched, agent, cronSched, cond, pass)
			}
			// Admitted with a creator, and its PlatformAgent mints run
			// claims: it fires at its creator's tier (#5624 Track 7). Without
			// run claims the gateway refuses every user run, so it stays
			// deferred rather than submitting a run per slot to be refused.
			if reason == agentScheduleReasonUserDeferred {
				if runClaimsOn(agent) {
					return r.acceptUser(ctx, sched, agent, cronSched, cond, pass)
				}
				// Gate closed: nothing new is submitted, but a run it started
				// while it was open is still tracked and stoppable
				// (holdUserSchedule), against its profile's run windows.
				if _, err := r.setUserRunWindows(ctx, sched, agent, pass); err != nil {
					return nil, nil, false, err
				}
				pass.runClaimsOffCron = cronSched
			}
			cond.Reason, cond.Message = reason, msg
		}
		meta.SetStatusCondition(&sched.Status.Conditions, cond)
		return nil, nil, false, nil
	}
	var profile agentv1alpha1.AgentProfile
	err = r.Get(ctx, types.NamespacedName{Namespace: sched.Namespace, Name: sched.Spec.ProfileRef.Name}, &profile)
	var tier string
	if err == nil {
		if tier, err = r.renderedUnattendedTier(ctx, agent, &profile); err != nil {
			return nil, nil, false, err
		}
	}
	switch {
	case apierrors.IsNotFound(err):
		cond.Status, cond.Reason = metav1.ConditionFalse, agentScheduleReasonProfileNotFound
		cond.Message = fmt.Sprintf("AgentProfile %q does not exist in this namespace", sched.Spec.ProfileRef.Name)
	case err != nil:
		return nil, nil, false, err
	// By mode (#9769): the built-in unattended, or a Tier resource of that
	// mode the profile lists and the operator renders (renderedUnattendedTier).
	case tier == "":
		cond.Status, cond.Reason = metav1.ConditionFalse, agentScheduleReasonProfileDisallowed
		cond.Message = fmt.Sprintf("AgentProfile %q does not allow an unattended-mode tier", profile.Name)
	// A script run at a Tier resource of the unattended mode names a cluster,
	// or the gateway refuses it: the worker re-verifies a script run's
	// credential with no tier table, so one with no cluster runs only at the
	// built-in tier. The target is the profile's pin, or the cluster parameter.
	case sched.Spec.Script != "" && tier != agentv1alpha1.AgentProfileTierUnattended && profile.Spec.ClusterRef == nil && sched.Spec.Parameters["cluster"] == "":
		cond.Status, cond.Reason = metav1.ConditionFalse, agentScheduleReasonProfileDisallowed
		cond.Message = fmt.Sprintf("AgentProfile %q runs scheduled work at tier %q, a Tier resource, and a script run there needs a cluster target; the profile is pinned to none and the schedule names no cluster", profile.Name, tier)
	case sched.Spec.Script != "" && !slices.ContainsFunc(profile.Spec.Scripts, func(s agentv1alpha1.AgentProfileScript) bool {
		return s.Name == sched.Spec.Script
	}):
		cond.Status, cond.Reason = metav1.ConditionFalse, agentScheduleReasonProfileScriptUnknown
		cond.Message = fmt.Sprintf("spec.script names helper script %q, which AgentProfile %q's spec.scripts does not list", sched.Spec.Script, profile.Name)
	case sched.Spec.Script == "" && profile.Spec.ScriptsOnly:
		cond.Status, cond.Reason = metav1.ConditionFalse, agentScheduleReasonProfileScriptsOnly
		cond.Message = scriptsOnlyPromptMessage(profile.Name)
	default:
		cond.Status, cond.Reason = metav1.ConditionTrue, agentScheduleReasonValid
		cond.Message = "the schedule parses and its profile allows the unattended tier"
		// The run is bounded by the profile's deadline, capped as the
		// dispatcher's copy is: the dispatcher sizes the Job and the task's
		// deadline from it and never sees the schedule's own (#8276). A
		// script run's spec.scripts[].timeoutSeconds ends the script sooner,
		// but the task still has the profile's deadline. That clock starts
		// at the offer, after the queue and the Job's start, so a run is
		// recorded Lost only past all three.
		cond.Message += setRunWindows(sched, agent, &profile, pass)
	}
	meta.SetStatusCondition(&sched.Status.Conditions, cond)
	return cronSched, agent, cond.Status == metav1.ConditionTrue, nil
}

// runClaimsOn is whether agent's run claims are in force: its RunClaims
// condition True, which the PlatformAgent reconciler sets only when it renders
// the gateway's A2A_MINT_RUN_CLAIMS. Absent or False (the field unset, or the
// operator refusing it) is off.
//
// The condition's observedGeneration isn't checked: a True condition from an
// older generation (spec.harness.tuning.runClaims just turned off, the
// PlatformAgent not yet reconciled) still reads on. Treating it as off would
// defer every user schedule across each PlatformAgent spec edit, dropping a
// claim waiting on a gateway retry (holdUserSchedule), and buys nothing: the
// gateway's own run-claims gate refuses a user run run_claims_off until the
// operator has rendered the new setting, and that refusal is counted and the
// slot dropped (submitPending). The condition turning False then closes the
// gate here too.
func runClaimsOn(agent *agentv1alpha1.PlatformAgent) bool {
	return agent != nil && meta.IsStatusConditionTrue(agent.Status.Conditions, runClaimsCondition)
}

// runClaimsChanged passes a PlatformAgent update whose run claims turned on or
// off (runClaimsOn), so its user schedules are re-decided: the condition is a
// status write, which the generation predicate drops.
var runClaimsChanged = predicate.Funcs{
	CreateFunc:  func(event.CreateEvent) bool { return false },
	DeleteFunc:  func(event.DeleteEvent) bool { return false },
	GenericFunc: func(event.GenericEvent) bool { return false },
	UpdateFunc: func(e event.UpdateEvent) bool {
		oldAgent, ok1 := e.ObjectOld.(*agentv1alpha1.PlatformAgent)
		newAgent, ok2 := e.ObjectNew.(*agentv1alpha1.PlatformAgent)
		return ok1 && ok2 && runClaimsOn(oldAgent) != runClaimsOn(newAgent)
	},
}

// acceptUser accepts a user schedule with a creator that userScheduleProblem
// admitted, on a PlatformAgent that mints run claims: Accepted=True,
// UserScheduleAdmitted, with its run windows from its profile as a built-in's.
// Its runs are submitted under the user origin with the creator
// (triggerSubmitFor), and the gateway runs each at the creator's tier.
func (r *AgentScheduleReconciler) acceptUser(ctx context.Context, sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent,
	cronSched cron.Schedule, cond metav1.Condition, pass *schedulePass) (cron.Schedule, *agentv1alpha1.PlatformAgent, bool, error) {
	note, err := r.setUserRunWindows(ctx, sched, agent, pass)
	if err != nil {
		return nil, nil, false, err
	}
	cond.Status, cond.Reason = metav1.ConditionTrue, agentScheduleReasonUserAdmitted
	cond.Message = "admitted: it has a creator written under the creator policy in force, is within the limits, and its profile exists; it runs at its creator's tier" + note
	meta.SetStatusCondition(&sched.Status.Conditions, cond)
	return cronSched, agent, true, nil
}

// setUserRunWindows sets a user schedule's run windows from its profile
// (setRunWindows) and returns the note for any run limit its runs don't get.
func (r *AgentScheduleReconciler) setUserRunWindows(ctx context.Context, sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent,
	pass *schedulePass) (string, error) {
	var profile agentv1alpha1.AgentProfile
	if err := r.Get(ctx, types.NamespacedName{Namespace: sched.Namespace, Name: sched.Spec.ProfileRef.Name}, &profile); err != nil {
		return "", err
	}
	return setRunWindows(sched, agent, &profile, pass), nil
}

// setRunWindows sets the pass's offer window and active deadline from the
// profile, as a built-in run gets them, and returns the note for any run
// limit the schedule sets that its runs don't get (unappliedRunLimits).
func setRunWindows(sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent, profile *agentv1alpha1.AgentProfile, pass *schedulePass) string {
	applied := agentScheduleDefaultActiveDeadline
	if d, _ := cappedTaskDeadline(agent, profile); d > 0 {
		applied = time.Duration(d) * time.Second
	}
	pass.offerWindow = time.Duration(profile.QueueTimeout())*time.Second + agentScheduleJobStart
	pass.activeDeadline = pass.offerWindow + applied
	return unappliedRunLimits(sched, applied, profile)
}

// holdUserSchedule is the pass of an admitted user schedule whose run claims
// are off: it submits nothing, but a run it started while they were on is
// still tracked to its end (or loss) and still stopped by a stop token. A
// claim still waiting on a gateway retry is dropped, counted as a run-claims
// refusal and reported in a Warning, since the gateway would refuse it and,
// held, it would be sent as soon as run claims turn on again, however late (a
// run-now told meanwhile it was ignored, or a slot past its starting
// deadline). A claim the gateway did take before an unanswered submit can't
// be told apart; dropped, that run ends at its own deadline untracked, as a
// claim dropped at its starting deadline does (submitPending).
func (r *AgentScheduleReconciler) holdUserSchedule(ctx context.Context, sched *agentv1alpha1.AgentSchedule, pass *schedulePass) (ctrl.Result, error) {
	st := &sched.Status
	now := r.now()
	if p := st.PendingSlot; p != nil {
		what := "the slot at " + p.SlotTime.UTC().Format(time.RFC3339)
		if p.RunNow != "" {
			what = fmt.Sprintf("run-now %q", p.RunNow)
		}
		r.skip(pass, sched, agentScheduleSkipRunClaimsOff, &st.SkipCounts.RunClaimsOff)
		r.dropPending(sched, pass.runClaimsOffCron, now)
		if r.Recorder != nil {
			pass.events = append(pass.events, func() {
				r.Recorder.Eventf(sched, corev1.EventTypeWarning, agentScheduleEventClaimDropped,
					"%s was dropped before the gateway took it: this PlatformAgent's run claims turned off, so it doesn't run", what)
			})
		}
	}
	r.ignoreUserRunNow(sched, pass)
	r.trackDeliveries(ctx, sched, now, pass)
	if st.ActiveTaskID != "" {
		r.trackActive(ctx, sched, now, pass)
	}
	stopRetry, err := r.handleStop(ctx, sched, pass)
	if err != nil {
		return ctrl.Result{}, err
	}
	if err := r.writeStatus(ctx, sched, pass); err != nil {
		return ctrl.Result{}, err
	}
	// Only a run in flight, a report delivery still awaited or a stop being
	// retried needs a pass before the next event; the cadence doesn't.
	var requeue time.Duration
	if st.ActiveTaskID != "" {
		requeue = agentScheduleActivePoll
	}
	for _, run := range st.RecentRuns {
		if awaitingDelivery(run, st.ActiveTaskID, now) {
			requeue = agentScheduleActivePoll
		}
	}
	if stopRetry && (requeue == 0 || agentScheduleRetry < requeue) {
		requeue = agentScheduleRetry
	}
	// Admitted on a cap verdict that rested on a policy nothing watches
	// (capReadPolicy): retried, as Reconcile retries any such schedule.
	if pass.capReadPolicy && (requeue == 0 || creatorPolicyRetry < requeue) {
		requeue = creatorPolicyRetry
	}
	return ctrl.Result{RequeueAfter: requeue}, nil
}

// acceptMigrated accepts a migrated schedule userScheduleProblem admitted:
// Accepted=True, ScheduleValid, as a built-in that fires reads, with its run
// windows from its profile, and the pass's origin the migrated trigger origin
// its runs are submitted under. userScheduleProblem has already checked the
// provenance policy, the schedule's creation under it, the wait annotations,
// that the profile allows unattended and isn't scriptsOnly, the floor and the
// cap; submitPending checks the first three again before each submit.
func (r *AgentScheduleReconciler) acceptMigrated(ctx context.Context, sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent,
	cronSched cron.Schedule, cond metav1.Condition, pass *schedulePass) (cron.Schedule, *agentv1alpha1.PlatformAgent, bool, error) {
	var profile agentv1alpha1.AgentProfile
	if err := r.Get(ctx, types.NamespacedName{Namespace: sched.Namespace, Name: sched.Spec.ProfileRef.Name}, &profile); err != nil {
		return nil, nil, false, err
	}
	pass.origin = scheduleTriggerOriginMigrated
	if rf := sched.Status.MigratedRefused; rf != nil && rf.Count >= migratedRefusedStop {
		// It reached the stop and is admitted now, so its refusals' basis
		// changed (the profile, the install or the schedule): the count
		// starts afresh, whatever reason Accepted carried in between (a
		// profile deleted and recreated reads ProfileNotFound first).
		sched.Status.MigratedRefused = nil
		if r.Recorder != nil {
			job := sched.Annotations[MigratedJobIDAnnotation]
			// Sent once the status that clears the stop is written.
			pass.events = append(pass.events, func() {
				r.Recorder.Eventf(sched, corev1.EventTypeNormal, agentScheduleEventMigratedRunResumed,
					"migrated job %q fires again: the profile, the PlatformAgent or the schedule changed since its runs were refused", job)
			})
		}
	}
	cond.Status, cond.Reason = metav1.ConditionTrue, agentScheduleReasonValid
	cond.Message = "migrated from Hermes cron and admitted under the provenance policy in force: it runs at its profile's unattended tier" + setRunWindows(sched, agent, &profile, pass)
	meta.SetStatusCondition(&sched.Status.Conditions, cond)
	return cronSched, agent, true, nil
}

// ignoredRunNowSubject names what kind of schedule an ignored run-now was on,
// for its Warning.
func ignoredRunNowSubject(sched *agentv1alpha1.AgentSchedule) string {
	if migratedSchedule(sched) {
		return "a migrated schedule that isn't admitted"
	}
	return "a user schedule"
}

// migratedStillAdmitted is why an admitted migrated schedule must not be
// submitted now, or "" (with the reason for its Accepted condition): the
// provenance policy is read again immediately before each submit, so one
// deleted or loosened since the pass's admission stops the run. The marks,
// the wait annotations and, on a marked schedule, the creator annotations
// can't change meanwhile (the policy holds them all), so this checks them
// on the pass's copy only as a guard.
func (r *AgentScheduleReconciler) migratedStillAdmitted(ctx context.Context, sched *agentv1alpha1.AgentSchedule) (string, string, error) {
	self := r.operatorUsername
	if r.OperatorUsername != nil {
		self = r.OperatorUsername
	}
	p, why, err := provenancePolicyInPlace(ctx, r.APIReader, self, sched.Namespace)
	switch {
	case err != nil:
		return "", "", err
	case p.uid == "":
		return agentScheduleReasonProvenancePolicyMissing, why + "; checked again before the run, which wasn't submitted", nil
	case !migratedSchedule(sched):
		return agentScheduleReasonNeedsAdoption, "it no longer reads as migrated (a creator, or a mark missing), so the run wasn't submitted", nil
	case !migratedUnder(sched, p):
		return agentScheduleReasonNeedsAdoption, "it was created before the provenance policy in force, so the run wasn't submitted", nil
	}
	if w := migratedWaitsForAdoption(sched); w != "" {
		return agentScheduleReasonNeedsAdoption, w + "; the run wasn't submitted", nil
	}
	return "", "", nil
}

// unappliedRunLimits is the note an accepted schedule's condition carries for
// a run limit it sets that its runs don't get. spec.activeDeadlineSeconds
// other than the profile's applied deadline is validated and not passed to
// the run (#8276), so the run has the profile's. spec.maxTurns is applied,
// but only as a cap below the profile's per-turn budget (#8121): a value
// above that budget leaves the budget, which is said here so the schedule's
// owner sees it, not only the worker's log (#8659). Said, not refused:
// refusing would stop a schedule that runs today, and the run is the same
// either way.
func unappliedRunLimits(sched *agentv1alpha1.AgentSchedule, applied time.Duration, profile *agentv1alpha1.AgentProfile) string {
	var notes []string
	if d := sched.Spec.ActiveDeadlineSeconds; d != nil && time.Duration(*d)*time.Second != applied {
		notes = append(notes, fmt.Sprintf("spec.activeDeadlineSeconds %d is not applied: runs have the profile's %d", *d, int64(applied/time.Second)))
	}
	if n := maxTurnsAboveBudgetNote(sched, profile); n != "" {
		notes = append(notes, n)
	}
	if len(notes) == 0 {
		return ""
	}
	return "; " + strings.Join(notes, "; ")
}

// maxTurnsAboveBudgetNote is the note for a schedule whose spec.maxTurns is
// above its profile's per-turn budget, which its runs get instead (#8659),
// and "" otherwise. A built-in's condition carries it through
// unappliedRunLimits, as does an admitted user schedule's.
func maxTurnsAboveBudgetNote(sched *agentv1alpha1.AgentSchedule, profile *agentv1alpha1.AgentProfile) string {
	t := sched.Spec.MaxTurns
	if t == nil || profile == nil {
		return ""
	}
	if budget := agentProfileTurnBudget(profile); *t > budget {
		return fmt.Sprintf("spec.maxTurns %d is above AgentProfile %q's turn budget %d: each turn gets %d", *t, profile.Name, budget, budget)
	}
	return ""
}

// agentProfileTurnBudget is the per-turn model-call budget profile's workers
// run with: spec.harness.maxTurns, else the worker's default.
func agentProfileTurnBudget(profile *agentv1alpha1.AgentProfile) int32 {
	if n := profile.Spec.Harness.MaxTurns; n > 0 {
		return n
	}
	return agentProfileDefaultMaxTurns
}

// ignoreUserRunNow marks a not-admitted user schedule's unhandled run-now
// token handled, and says so in a Warning naming why the schedule isn't
// admitted. Only a schedule positively known to be built-in keeps its token
// for when it is accepted: one accept() stopped on before reading its origin
// (a bad name or cron, or no PlatformAgent) is treated as a user schedule
// unless it carries the built-in marks, so a token can't wait out the fault
// and fire at a creator's tier once it clears.
func (r *AgentScheduleReconciler) ignoreUserRunNow(sched *agentv1alpha1.AgentSchedule, pass *schedulePass) {
	token := sched.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation]
	if token == "" || token == sched.Status.LastHandledRunNow || positivelyBuiltin(sched, pass.origin) {
		return
	}
	sched.Status.LastHandledRunNow = token
	why := "the schedule isn't admitted"
	if c := meta.FindStatusCondition(sched.Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted); c != nil && c.Reason != "" {
		why = "the schedule isn't admitted (" + c.Reason + ")"
	}
	if r.Recorder != nil {
		r.Recorder.Eventf(sched, corev1.EventTypeWarning, agentScheduleEventRunNowIgnored,
			"run-now %q ignored: %s, so a run-now on %s doesn't run", token, why, ignoredRunNowSubject(sched))
	}
}

// refuseForProfilePin is the pass of a schedule refused for its profile's
// pin, whatever its origin. A run already in flight is still tracked and
// still stopped by a stop token: the refusal starts nothing, and ends
// nothing an admin can end. A slot claimed before the refusal is dropped,
// not sent once the pin is in force again, and so is a run-now asked for
// meanwhile. The schedule is looked at again soon, since nothing watches the
// policy.
func (r *AgentScheduleReconciler) refuseForProfilePin(ctx context.Context, sched *agentv1alpha1.AgentSchedule, cronSched cron.Schedule, pass *schedulePass) (ctrl.Result, error) {
	st := &sched.Status
	now := r.now()
	r.trackDeliveries(ctx, sched, now, pass)
	if st.ActiveTaskID != "" {
		r.trackActive(ctx, sched, now, pass)
	}
	stopRetry, err := r.handleStop(ctx, sched, pass)
	if err != nil {
		return ctrl.Result{}, err
	}
	if st.PendingSlot != nil {
		logf.FromContext(ctx).Info("dropped a claimed slot: the schedule's profile pin is not in force",
			"schedule", sched.Name, "slot", st.PendingSlot.SlotTime.UTC(), "runNow", st.PendingSlot.RunNow)
		r.warnDroppedClaimOutcomeUnknown(sched)
		r.dropPending(sched, cronSched, now)
	}
	r.ignoreRunNowWhilePinNotInForce(sched)
	requeue := profilePinRetry
	if stopRetry && agentScheduleRetry < requeue {
		requeue = agentScheduleRetry
	}
	return ctrl.Result{RequeueAfter: requeue}, r.writeStatus(ctx, sched, pass)
}

// warnDroppedClaimOutcomeUnknown says in a Warning that the schedule's
// claimed slot, being dropped, was submitted and its answer did not arrive,
// naming the slot (its time, or the run-now token) and the submission's
// idempotency key. A claim never submitted, or one the gateway refused, gets
// none.
func (r *AgentScheduleReconciler) warnDroppedClaimOutcomeUnknown(sched *agentv1alpha1.AgentSchedule) {
	p := sched.Status.PendingSlot
	if p == nil || !p.SubmitOutcomeUnknown || r.Recorder == nil {
		return
	}
	slot := "slot " + p.SlotTime.UTC().Format(time.RFC3339)
	if p.RunNow != "" {
		slot = fmt.Sprintf("run-now %q", p.RunNow)
	}
	r.Recorder.Eventf(sched, corev1.EventTypeWarning, agentScheduleEventClaimDroppedOutcomeUnknown,
		"dropped the claimed %s (idempotency key %s) while the schedule isn't admitted (%s): its submission got no answer, so the gateway may have started the run",
		slot, p.IdempotencyKey, agentScheduleReasonProfilePinNotInForce)
}

// ignoreRunNowWhilePinNotInForce marks the schedule's unhandled run-now
// token handled while its profile's pin is not in force, for any origin, and
// says so in a Warning.
func (r *AgentScheduleReconciler) ignoreRunNowWhilePinNotInForce(sched *agentv1alpha1.AgentSchedule) {
	token := sched.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation]
	if token == "" || token == sched.Status.LastHandledRunNow {
		return
	}
	sched.Status.LastHandledRunNow = token
	if r.Recorder != nil {
		r.Recorder.Eventf(sched, corev1.EventTypeWarning, agentScheduleEventRunNowIgnored,
			"run-now %q ignored: the schedule isn't admitted (%s), so it doesn't run", token, agentScheduleReasonProfilePinNotInForce)
	}
}

// profilePinChecker is the reconciler's reading of the profile pins: the
// policies uncached through APIReader, the profile through the client, and
// again through APIReader where a dry-run met a conflict.
func (r *AgentScheduleReconciler) profilePinChecker() profilePinChecker {
	policies := r.APIReader
	if policies == nil {
		policies = r.Client
	}
	return profilePinChecker{policies: policies, profiles: r.Client, fresh: policies}
}

// positivelyBuiltin is whether a schedule is known to be built-in: its origin
// as accept() read it, or, when accept() stopped first (origin ""), the marks
// only the operator may set (the builtin origin label, which the built-in
// admission policy holds, and a PlatformAgent as its controller).
func positivelyBuiltin(sched *agentv1alpha1.AgentSchedule, origin string) bool {
	if origin != "" {
		return origin == agentv1alpha1.AgentScheduleOriginBuiltin
	}
	return sched.Labels[agentv1alpha1.AgentScheduleOriginLabel] == agentv1alpha1.AgentScheduleOriginBuiltin && controlledByAPlatformAgent(sched)
}

// fire is the slot logic. Each claim is written to status before its
// submission, so a restart at any point re-sends the same idempotency key.
func (r *AgentScheduleReconciler) fire(ctx context.Context, sched *agentv1alpha1.AgentSchedule, cronSched cron.Schedule,
	agent *agentv1alpha1.PlatformAgent, pass *schedulePass) (ctrl.Result, error) {
	st := &sched.Status
	now := r.now()
	startingDeadline := durationOr(sched.Spec.StartingDeadlineSeconds, agentScheduleDefaultStartingDeadline)

	// 1. Runs that ended on an earlier pass: how was each one's report
	// delivered? Asked before the run in flight is tracked, so a run that
	// ends on this pass, whose answer was just read, isn't asked again until
	// the next one.
	r.trackDeliveries(ctx, sched, now, pass)
	// 1b. A run in flight: did it end, or vanish, or outlive its deadline?
	if st.ActiveTaskID != "" {
		r.trackActive(ctx, sched, now, pass)
	}

	// 1c. Stop: a token not handled yet ends the run in flight. A gateway
	// that doesn't answer leaves the token for the next pass.
	stopRetry, err := r.handleStop(ctx, sched, pass)
	if err != nil {
		return ctrl.Result{}, err
	}

	// 2. A claimed slot the gateway has not taken yet (a retry, or a
	// restart between the claim and the status write after it).
	if st.PendingSlot != nil {
		retry, err := r.submitPending(ctx, sched, agent, cronSched, now, startingDeadline, pass)
		if err != nil {
			return ctrl.Result{}, err
		}
		if retry {
			return ctrl.Result{RequeueAfter: agentScheduleRetry}, r.writeStatus(ctx, sched, pass)
		}
	}

	// 3. Run now: a token not handled yet starts a run, or adopts the one
	// in flight. It leaves the cadence alone.
	// run-now is handled before the slot below, whose suspend skip it must
	// not reach: a run-now-only built-in (onboarding) renders suspended and
	// runs only this way (TestARunNowRunsASuspendedSchedule).
	if token := sched.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation]; token != "" && token != st.LastHandledRunNow && st.PendingSlot == nil {
		// A run in flight that is being stopped isn't adopted: a run-now
		// asked for after a stop is a new run, started once the stopped one
		// has settled.
		stopping := st.ActiveTaskID != "" && st.ActiveTaskID == st.StoppedTaskID
		if st.ActiveTaskID != "" && !stopping {
			st.LastHandledRunNow = token
		} else if !stopping {
			st.PendingSlot = &agentv1alpha1.AgentSchedulePendingSlot{
				SlotTime: metav1.NewTime(now), IdempotencyKey: runNowKey(sched, token), RunNow: token, ClaimedAt: metav1.NewTime(now),
			}
			if err := r.writeStatus(ctx, sched, pass); err != nil {
				return ctrl.Result{}, err
			}
			retry, err := r.submitPending(ctx, sched, agent, cronSched, now, startingDeadline, pass)
			if err != nil {
				return ctrl.Result{}, err
			}
			if retry {
				return ctrl.Result{RequeueAfter: agentScheduleRetry}, r.writeStatus(ctx, sched, pass)
			}
		}
	}

	// 4. The cadence.
	if st.NextScheduleTime == nil {
		from := sched.CreationTimestamp.UTC()
		if st.LastScheduleTime != nil && st.LastScheduleTime.After(from) {
			from = st.LastScheduleTime.UTC()
		}
		st.NextScheduleTime = ptrTime(cronSched.Next(from))
	}
	if next := st.NextScheduleTime.UTC(); !now.Before(next) {
		switch {
		case sched.Spec.Suspend:
			r.skip(pass, sched, agentScheduleSkipSuspended, &st.SkipCounts.Suspended)
			st.NextScheduleTime = ptrTime(cronSched.Next(now))
		case st.ActiveTaskID != "" || st.PendingSlot != nil:
			r.skip(pass, sched, agentScheduleSkipAlreadyRunning, &st.SkipCounts.AlreadyRunning)
			st.NextScheduleTime = ptrTime(cronSched.Next(now))
		case idleHold(sched, agent, now) != "":
			// Nobody has written to the install for a while: the slot doesn't
			// run, as profile-cron-tick's idle policy held it on Hermes
			// (agentschedule_idle_hold.go). Checked at each slot, so a person
			// writing releases the next.
			r.skip(pass, sched, agentScheduleSkipIdleHeld, &st.SkipCounts.IdleHeld)
			st.NextScheduleTime = ptrTime(cronSched.Next(now))
		default:
			slot := next
			if now.Sub(next) > startingDeadline {
				// Missed while the operator or the gateway was down: one
				// count, and the latest slot still inside the deadline
				// runs, if there is one.
				r.skip(pass, sched, agentScheduleSkipMissedWindow, &st.SkipCounts.MissedWindow)
				latest := latestSlot(cronSched, next, now)
				if now.Sub(latest) > startingDeadline {
					st.NextScheduleTime = ptrTime(cronSched.Next(now))
					break
				}
				slot = latest
			}
			st.PendingSlot = &agentv1alpha1.AgentSchedulePendingSlot{
				SlotTime: metav1.NewTime(slot), IdempotencyKey: slotKey(sched, slot), ClaimedAt: metav1.NewTime(now),
			}
			if err := r.writeStatus(ctx, sched, pass); err != nil {
				return ctrl.Result{}, err
			}
			retry, err := r.submitPending(ctx, sched, agent, cronSched, now, startingDeadline, pass)
			if err != nil {
				return ctrl.Result{}, err
			}
			if retry {
				return ctrl.Result{RequeueAfter: agentScheduleRetry}, r.writeStatus(ctx, sched, pass)
			}
		}
	}

	if err := r.writeStatus(ctx, sched, pass); err != nil {
		return ctrl.Result{}, err
	}
	requeue := r.requeueAfter(sched, now)
	if stopRetry && agentScheduleRetry < requeue {
		requeue = agentScheduleRetry
	}
	// An admitted migrated schedule's admission holds only while the
	// provenance policy does, and nothing watches the policy: so it is
	// re-read within the retry, and the schedule's Accepted (which retiring
	// Hermes cron reads as "it runs") never says True for long after the
	// policy is gone. submitPending checks again before each submit. An
	// admitted user schedule whose cap verdict rested on that policy
	// (capReadPolicy) is retried the same way, as the deferred path retries it.
	if (pass.origin == scheduleTriggerOriginMigrated || pass.capReadPolicy) && creatorPolicyRetry < requeue {
		requeue = creatorPolicyRetry
	}
	return ctrl.Result{RequeueAfter: requeue}, nil
}

// trackActive settles a run in flight that ended, vanished or outlived its
// deadline plus grace, so a lost task never wedges the schedule.
func (r *AgentScheduleReconciler) trackActive(ctx context.Context, sched *agentv1alpha1.AgentSchedule, now time.Time, pass *schedulePass) {
	st := &sched.Status
	state, err := r.Tracker.State(ctx, sched, st.ActiveTaskID)
	if err != nil {
		// No answer from the bus is no answer: the deadline still applies,
		// so a bus that keeps failing cannot hold the schedule forever.
		logf.FromContext(ctx).Error(err, "reading a scheduled run's state", "schedule", sched.Name, "task", st.ActiveTaskID)
		state = ScheduleTaskState{Found: true}
	}
	// The run is judged against the deadline it was given when it was
	// accepted, not the profile's current one: the dispatcher set the task's
	// deadline at the offer, and a profile edit since doesn't change it
	// (#8284). A run accepted by an operator that didn't record it falls back
	// to the profile's current deadline.
	deadline := pass.activeDeadline
	if d := st.ActiveTaskDeadlineSeconds; d != nil && *d > 0 {
		deadline = time.Duration(*d) * time.Second
		// A run still inside its queue and Job start may not have been
		// offered yet, and the offer takes the profile's deadline as it is
		// then. A deadline raised meanwhile is taken up, so the run is never
		// recorded Lost before the dispatcher ends it; a lowered one is not,
		// which at worst records it Lost late.
		if st.ActiveTaskStartedAt != nil && now.Sub(st.ActiveTaskStartedAt.UTC()) <= pass.offerWindow && pass.activeDeadline > deadline {
			deadline = pass.activeDeadline
			secs := int64(deadline / time.Second)
			st.ActiveTaskDeadlineSeconds = &secs
		}
	}
	if deadline <= 0 {
		// accept sets the profile's deadline on every schedule it accepts,
		// and only an accepted schedule's run is tracked, so this is a
		// floor, not a path: the default, never the schedule's own, which
		// the run doesn't get (#8276).
		deadline = agentScheduleDefaultActiveDeadline
	}
	switch {
	case state.Found && state.Terminal:
		taskID := st.ActiveTaskID
		r.settle(pass, sched, state.Outcome, state.Reason, state.CompletedAt)
		countDelivery(pass, sched, recordDelivery(st, taskID, state.Delivery, state.DeliveryReason))
	case !state.Found:
		r.settle(pass, sched, agentv1alpha1.AgentScheduleOutcomeLost, "", now)
	case st.ActiveTaskStartedAt != nil && now.Sub(st.ActiveTaskStartedAt.UTC()) > deadline+agentScheduleLostGrace:
		r.settle(pass, sched, agentv1alpha1.AgentScheduleOutcomeLost, "", now)
	}
}

// agentScheduleDeliveryWindow is how long after a run ends the reconciler
// keeps asking how its report was delivered: the relay's redeliveries finish
// well inside it, and past it the run keeps an empty Delivery.
const agentScheduleDeliveryWindow = 10 * time.Minute

// awaitingDelivery reports whether run ended recently enough, and with a task
// the gateway may still hold, for its delivery to be asked after.
func awaitingDelivery(run agentv1alpha1.AgentScheduleRun, active string, now time.Time) bool {
	return run.Delivery == "" && run.TaskID != active && run.CompletionTime != nil &&
		run.Outcome != agentv1alpha1.AgentScheduleOutcomeLost &&
		now.Sub(run.CompletionTime.UTC()) <= agentScheduleDeliveryWindow
}

// trackDeliveries asks the gateway, for each recent run still awaiting it, how
// its report was delivered, and records a final answer. A run settles when it
// ends, so this never holds up the next slot.
func (r *AgentScheduleReconciler) trackDeliveries(ctx context.Context, sched *agentv1alpha1.AgentSchedule, now time.Time, pass *schedulePass) {
	st := &sched.Status
	for i := range st.RecentRuns {
		if !awaitingDelivery(st.RecentRuns[i], st.ActiveTaskID, now) {
			continue
		}
		state, err := r.Tracker.State(ctx, sched, st.RecentRuns[i].TaskID)
		if err != nil {
			logf.FromContext(ctx).Error(err, "reading a scheduled run's delivery", "schedule", sched.Name, "task", st.RecentRuns[i].TaskID)
			return
		}
		countDelivery(pass, sched, recordDelivery(st, st.RecentRuns[i].TaskID, state.Delivery, state.DeliveryReason))
	}
}

// countDelivery counts a delivery recordDelivery just made final, through the
// pass, so it goes out only once the status write that records it succeeds.
func countDelivery(pass *schedulePass, sched *agentv1alpha1.AgentSchedule, run *agentv1alpha1.AgentScheduleRun) {
	if run == nil {
		return
	}
	pass.count(agentScheduleDeliveriesTotal.WithLabelValues(sched.Name, run.Delivery, run.DeliveryReason))
}

// recordDelivery stores delivery on taskID's run when it is final and one the
// status's enum admits, once, counting post_failed and post_unknown. posting, empty or an
// unknown spelling leaves the run as it was. reason is stored beside a
// post_failed or post_unknown alone, when it has the CRD's shape
// (knownDeliveryReason). It returns the run it made final, or nil.
func recordDelivery(st *agentv1alpha1.AgentScheduleStatus, taskID, delivery, reason string) *agentv1alpha1.AgentScheduleRun {
	switch delivery {
	case agentv1alpha1.AgentScheduleReportNone, agentv1alpha1.AgentScheduleReportLocal, agentv1alpha1.AgentScheduleReportSilent,
		agentv1alpha1.AgentScheduleReportStoredNoHome, agentv1alpha1.AgentScheduleReportPosted, agentv1alpha1.AgentScheduleReportPostFailed,
		agentv1alpha1.AgentScheduleReportPostUnknown:
	default:
		return nil
	}
	var made *agentv1alpha1.AgentScheduleRun
	for i := range st.RecentRuns {
		if st.RecentRuns[i].TaskID == taskID && st.RecentRuns[i].Delivery == "" {
			made = &st.RecentRuns[i]
			st.RecentRuns[i].Delivery = delivery
			switch delivery {
			case agentv1alpha1.AgentScheduleReportPostFailed:
				st.PostFailed++
				st.RecentRuns[i].DeliveryReason = knownDeliveryReason(reason)
			case agentv1alpha1.AgentScheduleReportPostUnknown:
				st.PostUnknown++
				st.RecentRuns[i].DeliveryReason = knownDeliveryReason(reason)
			}
		}
	}
	if made != nil {
		trackDeliveryFailing(st, made)
	}
	return made
}

// trackDeliveryFailing updates DeliveryFailing for a run whose delivery just
// became final: a post clears it; a failed post sets it once the newest
// chatDeliveryFailureStreak pieces of evidence (posted or
// post_failed, newest first) are all failures, and refreshes its reason.
// Every other delivery is no evidence and leaves it as it was, so it
// outlives the runs RecentRuns keeps.
func trackDeliveryFailing(st *agentv1alpha1.AgentScheduleStatus, run *agentv1alpha1.AgentScheduleRun) {
	switch run.Delivery {
	case agentv1alpha1.AgentScheduleReportPosted:
		st.DeliveryFailing, st.DeliveryFailingReason = false, ""
	case agentv1alpha1.AgentScheduleReportPostFailed:
		if !st.DeliveryFailing {
			streak := 0
			for _, r := range st.RecentRuns { // newest first
				if r.Delivery == agentv1alpha1.AgentScheduleReportPosted {
					break
				}
				if r.Delivery == agentv1alpha1.AgentScheduleReportPostFailed {
					streak++
				}
			}
			st.DeliveryFailing = streak >= chatDeliveryFailureStreak
		}
		if st.DeliveryFailing {
			st.DeliveryFailingReason = run.DeliveryReason
		}
	}
}

// knownDeliveryReason is reason when it has the CRD's shape, else empty.
func knownDeliveryReason(reason string) string {
	if deliveryReasonShape.MatchString(reason) {
		return reason
	}
	return ""
}

// knownOutcome is outcome when the status's enum admits it, else Failed: an
// outcome the bus spells some other way must not make every status write
// fail validation.
func knownOutcome(outcome string) string {
	switch outcome {
	case agentv1alpha1.AgentScheduleOutcomeSucceeded, agentv1alpha1.AgentScheduleOutcomeFailed,
		agentv1alpha1.AgentScheduleOutcomeCancelled, agentv1alpha1.AgentScheduleOutcomeLost:
		return outcome
	}
	return agentv1alpha1.AgentScheduleOutcomeFailed
}

// knownReason is reason when it has the CRD's shape, else empty.
func knownReason(reason string) string {
	if runReasonShape.MatchString(reason) {
		return reason
	}
	return ""
}

// settle records a run's end and clears it from flight.
func (r *AgentScheduleReconciler) settle(pass *schedulePass, sched *agentv1alpha1.AgentSchedule, outcome, reason string, at time.Time) {
	st := &sched.Status
	outcome = knownOutcome(outcome)
	reason = knownReason(reason)
	if at.IsZero() {
		at = r.now()
	}
	done := metav1.NewTime(at)
	st.LastCompletionTime = &done
	st.LastOutcome = outcome
	st.LastReason = reason
	for i := range st.RecentRuns {
		if st.RecentRuns[i].TaskID == st.ActiveTaskID {
			st.RecentRuns[i].CompletionTime = &done
			st.RecentRuns[i].Outcome = outcome
			st.RecentRuns[i].Reason = reason
		}
	}
	pass.count(agentScheduleRunsTotal.WithLabelValues(sched.Name, strings.ToLower(outcome)))
	r.warnNoReport(pass, sched, outcome, reason)
	st.ActiveTaskID = ""
	st.ActiveTaskStartedAt = nil
	st.ActiveTaskDeadlineSeconds = nil
	st.StoppedTaskID = ""
}

// warnNoReport queues a Warning on a built-in schedule whose run the gateway
// failed for storing no report, naming the run. The status already says so
// (lastReason); the Warning is what alerting and kubectl describe see.
func (r *AgentScheduleReconciler) warnNoReport(pass *schedulePass, sched *agentv1alpha1.AgentSchedule, outcome, reason string) {
	if r.Recorder == nil || outcome != agentv1alpha1.AgentScheduleOutcomeFailed || !positivelyBuiltin(sched, pass.origin) {
		return
	}
	task := sched.Status.ActiveTaskID
	var event, message string
	switch reason {
	case agentScheduleCauseNoStoredReport:
		event, message = agentScheduleEventRunStoredNoReport, "run %s completed without storing its report, so it is recorded as Failed"
	case agentScheduleCauseNoClusterInScope:
		event, message = agentScheduleEventRunHadNoClusterInScope, "run %s stored no report because the install's scope holds no cluster; it is recorded as Failed"
	case agentScheduleCauseScopeListingUnavailable:
		event, message = agentScheduleEventRunScopeListingUnavailable, "run %s stored no report and its cluster listing was unavailable; it is recorded as Failed"
	default:
		return
	}
	// Sent once the settled status is stored (writeStatus).
	pass.events = append(pass.events, func() { r.Recorder.Eventf(sched, corev1.EventTypeWarning, event, message, task) })
}

// handleStop acts on a stop token the status hasn't handled yet. It reports
// retry when the gateway didn't answer, so the token waits for the next pass.
func (r *AgentScheduleReconciler) handleStop(ctx context.Context, sched *agentv1alpha1.AgentSchedule, pass *schedulePass) (bool, error) {
	st := &sched.Status
	token := sched.Annotations[agentv1alpha1.AgentScheduleStopAnnotation]
	if token == "" || token == st.LastHandledStop {
		return false, nil
	}
	if st.PendingSlot != nil {
		// A claim in flight may already be a run the gateway took (a submit
		// that timed out after the publish). Dropping it would leave that run
		// untracked, so the token waits until the claim resolves: into a run,
		// which the next pass stops, or into a dropped slot.
		return false, nil
	}
	if st.ActiveTaskID == "" {
		st.LastHandledStop = token
		return false, nil
	}
	if r.Stopper == nil {
		return false, nil
	}
	// Two phases. First the run being stopped (stoppedTaskID) is written and
	// checked kept: an API server still serving a CRD from before these
	// fields (helm upgrade never applies crds/) prunes it, and there a token
	// could never be recorded, would read as new on every pass, and would
	// stop every later run. The token itself is recorded only once the
	// gateway has answered, so a stop lost to a crash, a lost leadership or a
	// failed write before it is sent again on the next pass (the gateway
	// answers a repeat for a run it already stopped as stopped).
	st.StoppedTaskID = st.ActiveTaskID
	if err := r.writeStatus(ctx, sched, pass); err != nil {
		return false, err
	}
	if st.StoppedTaskID != st.ActiveTaskID {
		logf.FromContext(ctx).Error(nil, "not stopping a scheduled run: the AgentSchedule CRD drops status.stoppedTaskID and lastHandledStop; apply this release's CRDs",
			"schedule", sched.Name, "taskId", st.ActiveTaskID)
		return false, nil
	}
	result, err := r.Stopper.Stop(ctx, sched, st.ActiveTaskID)
	switch {
	case errors.Is(err, errTriggerStopRefused):
		// The gateway refused this stop for good (the run predates the
		// record of its trigger, say): the token is handled, and the run
		// ends at its deadline.
		logf.FromContext(ctx).Error(err, "the gateway refused a scheduled run's stop", "schedule", sched.Name, "taskId", st.ActiveTaskID)
		st.LastHandledStop, st.StoppedTaskID = token, ""
		return false, nil
	case err != nil:
		// Kept while the stop is retried, as a claimed slot is
		// (PendingSlot): a run-now meanwhile doesn't adopt the run being
		// stopped, and a retry pass has nothing new to write.
		logf.FromContext(ctx).Error(err, "stopping a scheduled run", "schedule", sched.Name, "taskId", st.ActiveTaskID)
		return true, nil
	}
	st.LastHandledStop = token
	// Stopped: the run's terminal (canceled) arrives through the tracker,
	// which records it as Cancelled. Already final or unknown: the tracker
	// settles it as it ends or goes missing.
	logf.FromContext(ctx).Info("scheduled run stop", "schedule", sched.Name, "taskId", st.ActiveTaskID, "result", result)
	return false, nil
}

// holdForHermes drops the claimed slot of a schedule whose Hermes cron copy
// still runs its job (migratedYielded, replacingBuiltinYielded): the slot is
// Hermes's, so it isn't submitted and the job never runs twice. Accepted
// stays True, which is what lets the yield list stand the Hermes copy down.
// kind names the schedule in a run-now's Warning ("migrated job", "built-in
// row"), whose token is handled with nothing run.
func (r *AgentScheduleReconciler) holdForHermes(sched *agentv1alpha1.AgentSchedule, cronSched cron.Schedule, now time.Time, pass *schedulePass, kind string) {
	st := &sched.Status
	meta.SetStatusCondition(&st.Conditions, metav1.Condition{
		Type: agentv1alpha1.AgentScheduleConditionSubmitted, Status: metav1.ConditionFalse,
		Reason: agentScheduleReasonHermesStillRunning, ObservedGeneration: sched.Generation,
		Message: "held: Hermes cron still runs this job, so this run wasn't submitted; it's submitted once the job yields (spec.schedules.hermesCron Disabled in effect, the job in the yield list) or Hermes cron is removed and this install no longer runs it",
	})
	pass.count(agentScheduleSkipsTotal.WithLabelValues(sched.Name, agentScheduleSkipHermesStillRunning))
	if p := st.PendingSlot; p != nil && p.RunNow != "" && r.Recorder != nil {
		// Hermes cron runs the job on its own schedule only.
		r.Recorder.Eventf(sched, corev1.EventTypeWarning, agentScheduleEventRunNowIgnored,
			"run-now %q ignored: Hermes cron still runs this %s, so its AgentSchedule doesn't run it", p.RunNow, kind)
	}
	r.dropPending(sched, cronSched, now)
}

// submitPending sends the claimed slot. It reports retry when the gateway
// did not take it and the deadline still allows another try.
func (r *AgentScheduleReconciler) submitPending(ctx context.Context, sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent, cronSched cron.Schedule,
	now time.Time, startingDeadline time.Duration, pass *schedulePass) (bool, error) {
	st := &sched.Status
	p := st.PendingSlot
	origin := agentScheduleOrigin(sched, agent, r.builtinNames(agent))
	if pass.origin == scheduleTriggerOriginMigrated {
		reason, msg, err := r.migratedStillAdmitted(ctx, sched)
		if err != nil {
			return false, err
		}
		if reason != "" {
			meta.SetStatusCondition(&st.Conditions, metav1.Condition{
				Type: agentv1alpha1.AgentScheduleConditionAccepted, Status: metav1.ConditionFalse,
				Reason: reason, Message: msg, ObservedGeneration: sched.Generation,
			})
			pass.count(agentScheduleSkipsTotal.WithLabelValues(sched.Name, agentScheduleSkipProvenanceChanged))
			r.dropPending(sched, cronSched, now)
			return false, nil
		}
		yielded, err := migratedYielded(ctx, r.APIReader, sched, agent)
		if err != nil {
			return false, err
		}
		if !yielded {
			// Hermes cron still runs this job: the slot is its, so it's
			// dropped here rather than run twice.
			r.holdForHermes(sched, cronSched, now, pass, "migrated job")
			return false, nil
		}
		origin = scheduleTriggerOriginMigrated
	}
	if origin == agentv1alpha1.AgentScheduleOriginBuiltin && slices.Contains(r.replacingNames(agent), sched.Name) {
		yielded, err := replacingBuiltinYielded(ctx, r.APIReader, sched, agent)
		if err != nil {
			return false, err
		}
		if !yielded {
			// The same hold as a migrated job's: Hermes cron still runs the
			// job this row replaces, on the same report stream, so the slot
			// is Hermes's and it's dropped here rather than run twice.
			r.holdForHermes(sched, cronSched, now, pass, "built-in row")
			return false, nil
		}
	}
	taskID, err := r.Submitter.Submit(ctx, ScheduleSubmission{
		IdempotencyKey: p.IdempotencyKey,
		TriggerName:    AgentScheduleTriggerName(sched),
		Origin:         origin,
		SlotTime:       p.SlotTime.UTC(),
		Schedule:       sched,
	})
	switch {
	case err == nil:
		started := metav1.NewTime(now)
		st.ActiveTaskID, st.ActiveTaskStartedAt, st.LastTaskID = taskID, &started, taskID
		// The deadline the run was given, kept so a later profile edit
		// can't get it recorded Lost while the dispatcher still lets it run
		// (#8284).
		st.ActiveTaskDeadlineSeconds = nil
		if secs := int64(pass.activeDeadline / time.Second); secs > 0 {
			st.ActiveTaskDeadlineSeconds = &secs
		}
		st.RecentRuns = append([]agentv1alpha1.AgentScheduleRun{{TaskID: taskID, SlotTime: p.SlotTime}}, st.RecentRuns...)
		if len(st.RecentRuns) > agentScheduleRecentRuns {
			st.RecentRuns = st.RecentRuns[:agentScheduleRecentRuns]
		}
		if p.RunNow != "" {
			st.LastHandledRunNow = p.RunNow
		} else {
			slot := p.SlotTime
			st.LastScheduleTime = &slot
			st.NextScheduleTime = ptrTime(cronSched.Next(now))
		}
		pass.count(agentScheduleRunsTotal.WithLabelValues(sched.Name, agentScheduleRunSubmitted))
		st.MigratedRefused = nil
		meta.SetStatusCondition(&st.Conditions, metav1.Condition{
			Type: agentv1alpha1.AgentScheduleConditionSubmitted, Status: metav1.ConditionTrue,
			Reason: agentScheduleReasonSubmitted, Message: "the gateway took the last run", ObservedGeneration: sched.Generation,
		})
		st.PendingSlot = nil
		return false, nil
	case errors.Is(err, ErrScheduleRateLimited):
		r.skip(pass, sched, agentScheduleSkipRateLimited, &st.SkipCounts.RateLimited)
		r.dropPending(sched, cronSched, now)
		return false, nil
	case errors.Is(err, ErrScheduleCreatorUnauthorized), errors.Is(err, ErrScheduleRunClaimsOff):
		// Counted apart from the other refusals, and shown on the
		// condition: the schedule stays as it is, and its next slot asks
		// again, since an administrator can list the creator again or turn
		// run claims on.
		if errors.Is(err, ErrScheduleRunClaimsOff) {
			r.skip(pass, sched, agentScheduleSkipRunClaimsOff, &st.SkipCounts.RunClaimsOff)
		} else {
			r.skip(pass, sched, agentScheduleSkipCreatorUnauthorized, &st.SkipCounts.CreatorUnauthorized)
		}
		meta.SetStatusCondition(&st.Conditions, metav1.Condition{
			Type: agentv1alpha1.AgentScheduleConditionSubmitted, Status: metav1.ConditionFalse,
			Reason: agentScheduleReasonGatewayRefused, Message: agentScheduleRefusalMessage(err), ObservedGeneration: sched.Generation,
		})
		r.dropPending(sched, cronSched, now)
		return false, nil
	case errors.Is(err, errTriggerRefused):
		// The gateway refused the submission itself (invalid,
		// profile_unknown, tier_not_allowed): sending it again won't help, so
		// the slot is dropped at once and the refusal is shown. The next slot
		// tries again, since a profile still being published can clear; a
		// migrated schedule refused twice in a row stops firing instead
		// (recordMigratedRefusal).
		logf.FromContext(ctx).Error(err, "the gateway refused a scheduled run", "schedule", sched.Name, "key", p.IdempotencyKey)
		meta.SetStatusCondition(&st.Conditions, metav1.Condition{
			Type: agentv1alpha1.AgentScheduleConditionSubmitted, Status: metav1.ConditionFalse,
			Reason: agentScheduleReasonGatewayRefused, Message: agentScheduleRefusalMessage(err), ObservedGeneration: sched.Generation,
		})
		pass.count(agentScheduleSkipsTotal.WithLabelValues(sched.Name, agentScheduleSkipRefused))
		if pass.origin == scheduleTriggerOriginMigrated {
			if err := r.recordMigratedRefusal(ctx, sched, agent, agentScheduleRefusalMessage(err), now, pass); err != nil {
				return false, err
			}
		}
		r.dropPending(sched, cronSched, now)
		return false, nil
	default:
		// The gateway unreachable, or an answer this reconciler doesn't
		// know: the claim is held and retried until the starting deadline,
		// then counted and dropped, so no error can wedge the schedule.
		if !errors.Is(err, ErrScheduleGatewayUnavailable) {
			logf.FromContext(ctx).Error(err, "submitting a scheduled run", "schedule", sched.Name, "key", p.IdempotencyKey)
		}
		if errors.Is(err, ErrScheduleSubmitOutcomeUnknown) {
			p.SubmitOutcomeUnknown = true
		}
		claimed := p.SlotTime.UTC()
		if p.RunNow != "" {
			claimed = p.ClaimedAt.UTC()
		}
		if now.Sub(claimed) > startingDeadline {
			// Counted once here, so the next pass doesn't count the same
			// slot again as a missed window.
			r.skip(pass, sched, agentScheduleSkipGatewayUnavailable, &st.SkipCounts.GatewayUnavailable)
			r.dropPending(sched, cronSched, now)
			return false, nil
		}
		return true, nil
	}
}

// agentScheduleRefusalMaxRunes bounds the refusal shown on the Submitted
// condition: the gateway's detail is its own text, and a condition message
// has to fit the API server's limit.
const agentScheduleRefusalMaxRunes = 1024

// agentScheduleRefusalMessage is a refusal as the Submitted condition shows
// it.
func agentScheduleRefusalMessage(err error) string {
	msg := []rune(err.Error())
	if len(msg) > agentScheduleRefusalMaxRunes {
		return string(msg[:agentScheduleRefusalMaxRunes]) + "…"
	}
	return string(msg)
}

// dropPending abandons the claimed slot: a run-now token is marked handled,
// and a cadence slot moves the schedule to its next slot.
func (r *AgentScheduleReconciler) dropPending(sched *agentv1alpha1.AgentSchedule, cronSched cron.Schedule, now time.Time) {
	st := &sched.Status
	if st.PendingSlot.RunNow != "" {
		st.LastHandledRunNow = st.PendingSlot.RunNow
	} else {
		st.NextScheduleTime = ptrTime(cronSched.Next(now))
	}
	st.PendingSlot = nil
}

func (r *AgentScheduleReconciler) skip(pass *schedulePass, sched *agentv1alpha1.AgentSchedule, reason string, counter *int64) {
	*counter++
	pass.count(agentScheduleSkipsTotal.WithLabelValues(sched.Name, reason))
}

// requeueAfter is the next time the schedule needs looking at: its next
// slot, or sooner while a run is in flight.
func (r *AgentScheduleReconciler) requeueAfter(sched *agentv1alpha1.AgentSchedule, now time.Time) time.Duration {
	d := time.Hour
	if sched.Status.NextScheduleTime != nil {
		if until := sched.Status.NextScheduleTime.UTC().Sub(now); until < d {
			d = until
		}
	}
	if sched.Status.ActiveTaskID != "" && agentScheduleActivePoll < d {
		d = agentScheduleActivePoll
	}
	for _, run := range sched.Status.RecentRuns {
		if awaitingDelivery(run, sched.Status.ActiveTaskID, now) && agentScheduleActivePoll < d {
			d = agentScheduleActivePoll
		}
	}
	if d < time.Second {
		d = time.Second
	}
	return d
}

// writeStatus stores the status and, once it is stored, the metrics the pass
// counted for it and the Warnings it decided on.
func (r *AgentScheduleReconciler) writeStatus(ctx context.Context, sched *agentv1alpha1.AgentSchedule, pass *schedulePass) error {
	if equality.Semantic.DeepEqual(pass.stored, sched.Status) {
		return nil
	}
	if err := r.Status().Update(ctx, sched); err != nil {
		return err
	}
	pass.stored = *sched.Status.DeepCopy()
	for _, c := range pass.metrics {
		c.Inc()
	}
	pass.metrics = nil
	for _, e := range pass.events {
		e()
	}
	pass.events = nil
	return nil
}

// latestSlot is the latest slot at or before now, walking from next.
func latestSlot(cronSched cron.Schedule, next, now time.Time) time.Time {
	latest := next
	for i := 0; i < agentScheduleMaxSlotWalk; i++ {
		after := cronSched.Next(latest)
		if after.IsZero() || !after.After(latest) || after.After(now) {
			return latest
		}
		latest = after
	}
	return latest
}

func ptrTime(t time.Time) *metav1.Time {
	mt := metav1.NewTime(t.UTC())
	return &mt
}

// schedulesForProfile maps an AgentProfile event to the schedules that name
// it, so a tier change re-runs their Accepted check, and to every user
// schedule beside it, whose place under the cap depends on which profiles
// exist.
func (r *AgentScheduleReconciler) schedulesForProfile(ctx context.Context, obj client.Object) []reconcile.Request {
	var list agentv1alpha1.AgentScheduleList
	if err := r.List(ctx, &list, client.InNamespace(obj.GetNamespace())); err != nil {
		return nil
	}
	var reqs []reconcile.Request
	for i := range list.Items {
		s := &list.Items[i]
		// A user schedule on any profile, too: only one whose profile exists
		// counts toward the cap, so creating or deleting a profile can move
		// another profile's schedule across it.
		if s.Spec.ProfileRef.Name == obj.GetName() ||
			(s.Labels[agentv1alpha1.AgentScheduleOriginLabel] != agentv1alpha1.AgentScheduleOriginBuiltin && metav1.GetControllerOf(s) == nil) {
			reqs = append(reqs, reconcile.Request{NamespacedName: types.NamespacedName{Namespace: s.Namespace, Name: s.Name}})
		}
	}
	return reqs
}

// schedulesInNamespace maps a PlatformAgent or Tier event to every schedule
// beside it: a schedule created before its install is accepted once it
// exists, and a built-in schedule follows a change to its profile's Tier. A
// PlatformAgent event also maps to every schedule in each other namespace
// holding a PlatformAgent: any agent's create or delete can move the
// cluster's active agent (activeAgent), so a promoted agent's schedules fire
// without waiting for a resync. A Tier event stays in its own namespace.
func (r *AgentScheduleReconciler) schedulesInNamespace(ctx context.Context, obj client.Object) []reconcile.Request {
	namespaces := []string{obj.GetNamespace()}
	if _, ok := obj.(*agentv1alpha1.PlatformAgent); ok {
		namespaces = platformAgentNamespaces(ctx, r, obj.GetNamespace())
	}
	var reqs []reconcile.Request
	for _, ns := range namespaces {
		var list agentv1alpha1.AgentScheduleList
		if err := r.List(ctx, &list, client.InNamespace(ns)); err != nil {
			continue
		}
		for _, s := range list.Items {
			reqs = append(reqs, reconcile.Request{NamespacedName: types.NamespacedName{Namespace: s.Namespace, Name: s.Name}})
		}
	}
	return reqs
}

func (r *AgentScheduleReconciler) SetupWithManager(mgr ctrl.Manager) error {
	// The bus side, unless a test injected its own: submissions, status
	// queries and stops to the gateway's trigger ingress on the operator's
	// own bus connection (agentschedule_submitter.go).
	if r.Submitter == nil || r.Tracker == nil || r.Stopper == nil {
		bus := newNATSScheduleSubmitter(newNATSCardPublisher(mgr.GetClient()), mgr.GetClient())
		if r.Submitter == nil {
			r.Submitter = bus
		}
		if r.Tracker == nil {
			r.Tracker = bus
		}
		if r.Stopper == nil {
			r.Stopper = bus
		}
	}
	bld := ctrl.NewControllerManagedBy(mgr).
		For(&agentv1alpha1.AgentSchedule{}).
		// Only spec changes matter here (a profile's tiers, an install
		// appearing): status writes, which the operator makes often, don't
		// re-queue every schedule.
		Watches(&agentv1alpha1.AgentProfile{}, handler.EnqueueRequestsFromMapFunc(r.schedulesForProfile),
			builder.WithPredicates(predicate.GenerationChangedPredicate{})).
		// A PlatformAgent's RunClaims condition is a status write, but it
		// decides whether its user schedules fire (runClaimsOn), so it
		// turning on or off re-queues them too.
		Watches(&agentv1alpha1.PlatformAgent{}, handler.EnqueueRequestsFromMapFunc(r.schedulesInNamespace),
			builder.WithPredicates(predicate.Or(predicate.GenerationChangedPredicate{}, runClaimsChanged))).
		// A user schedule's place under the cap depends on its neighbours:
		// one created, deleted, adopted (annotated) or re-timed re-queues the
		// others. Status writes change none of these, so they don't fan out.
		Watches(&agentv1alpha1.AgentSchedule{}, handler.EnqueueRequestsFromMapFunc(r.userSchedulesInNamespace),
			builder.WithPredicates(predicate.Or(predicate.GenerationChangedPredicate{}, predicate.AnnotationChangedPredicate{}, predicate.LabelChangedPredicate{})))
	// A built-in schedule is accepted by its profile's unattended-mode tier,
	// read from the Tiers (renderedUnattendedTier, #9769): a Tier created,
	// edited or deleted re-queues the schedules in its namespace, as it
	// re-reconciles the profiles there. Registered under the AgentProfile
	// controller's conditions: the role can read Tiers and the CRD is served.
	tierGVK := agentv1alpha1.GroupVersion.WithKind("Tier")
	if !r.TiersUnreadable && mgr.GetRESTMapper() != nil {
		if _, err := mgr.GetRESTMapper().RESTMapping(tierGVK.GroupKind(), tierGVK.Version); err == nil {
			bld = bld.Watches(&agentv1alpha1.Tier{}, handler.EnqueueRequestsFromMapFunc(r.schedulesInNamespace),
				builder.WithPredicates(predicate.GenerationChangedPredicate{}))
		}
	}
	return bld.Named("agentschedule").Complete(r)
}

// maxUserSchedules and userScheduleMinInterval are design section 6's limits
// on user schedules: an install admits its 32 oldest, and none may fire more
// often than every 5 minutes.
const (
	maxUserSchedules        = 32
	userScheduleMinInterval = 5 * time.Minute
)

// userScheduleIntervalFrom and userScheduleIntervalSpan are where and how far
// a schedule's fire times are walked to find its shortest gap: a leap year
// and the common year after it (2024 and 2025), plus a day into the next, so
// every month end is crossed, 29 February and the 28 February that runs
// straight into 1 March included. A fixed start makes the answer a property
// of the expression alone, not of when it was asked, so it is cached per
// expression and never changes under a schedule that didn't. It can miss a
// gap that appears only when a day of the week falls on a particular date in
// a year it doesn't walk.
var (
	userScheduleIntervalFrom = time.Date(2024, 1, 1, 0, 0, 0, 0, time.UTC)
	userScheduleIntervalSpan = (366 + 365 + 1) * 24 * time.Hour
	shortestIntervalCache    sync.Map // expression -> time.Duration
)

// renderedUnattendedTier is the unattended-mode tier the operator renders for
// p, "" for none. A profile as stored carries no tier modes: p is narrowed as
// its renderers narrow it (renderableAgentProfiles), against the Tier
// resources, so a Tier resource counts only at the mode the operator renders
// it at, and the built-in unattended by name.
func (r *AgentScheduleReconciler) renderedUnattendedTier(ctx context.Context, agent *agentv1alpha1.PlatformAgent, p *agentv1alpha1.AgentProfile) (string, error) {
	narrowed, _, err := renderableAgentProfiles(ctx, r.Client, agent, []agentv1alpha1.AgentProfile{*p}, r.TiersUnreadable)
	if err != nil || len(narrowed) == 0 {
		return "", err
	}
	return unattendedTierOf(&narrowed[0]), nil
}

// userScheduleProblem is a user schedule's Accepted reason and message:
// NeedsAdoption with no creator in the gateway's form, UserLimitExceeded past the floor,
// ProfileNotFound with no profile, CreatorPolicyMissing without the creator
// admission policy in place, NeedsAdoption with a creator not written under
// it (its provenance), UserLimitExceeded past the cap, and otherwise
// admitted, which reads UserSchedulesDeferred: for a schedule with a
// creator the run's tier is its creator's, resolved by the gateway when it
// fires, so no tier is checked here for it, and acceptUser turns it into
// UserScheduleAdmitted where the PlatformAgent mints run claims. A migrated
// schedule admitted here runs at its profile's unattended tier, which its
// profile must allow, and is accepted and fired by acceptMigrated instead.
// The checks before the cap make the schedule fully
// admissible, so the cap compares it only with schedules as admissible.
func (r *AgentScheduleReconciler) userScheduleProblem(ctx context.Context, sched *agentv1alpha1.AgentSchedule,
	agent *agentv1alpha1.PlatformAgent, cronSched cron.Schedule, pass *schedulePass) (string, string, error) {
	self := r.operatorUsername
	if r.OperatorUsername != nil {
		self = r.OperatorUsername
	}
	signalled := agentScheduleCreatorPolicySignalled
	if r.CreatorPolicySignalled != nil {
		signalled = r.CreatorPolicySignalled
	}
	creatorPolicy := sync.OnceValues(func() (types.UID, error) {
		uid, _, err := creatorPolicyInPlace(ctx, signalled(), r.APIReader, self, sched.Namespace)
		return uid, err
	})
	provenancePolicy := sync.OnceValues(func() (provenancePolicyInForce, error) {
		p, _, err := provenancePolicyInPlace(ctx, r.APIReader, self, sched.Namespace)
		return p, err
	})
	// A migrated schedule (the Hermes cron import's marks, no creator) runs
	// at its profile's unattended tier (design section 6), which rests on
	// the provenance policy keeping the marks to the operator: so it is
	// admitted only while that policy is in place, and only if it was
	// created under it.
	// A record the import kept, never run, is held whether or not it still
	// reads as migrated: a creator stamped on it later (an adoption in
	// place, or a write in a window with no provenance policy) must not let
	// it run. Default deny on the store-only code (MigratedStoreOnlyRuns).
	if code, ok := sched.Annotations[MigratedStoreOnlyAnnotation]; ok && !MigratedStoreOnlyRuns(code) {
		// The import sets the migrated-original mark only once the record is
		// stored: past the size cap, a full or foreign Secret, or a key that
		// holds another record, only its sha256 is kept.
		note := keptOnlySHA256OnlyNote
		if sched.Annotations[MigratedOriginalAnnotation] != "" {
			note = keptOnlyStoredNote
		}
		return agentScheduleReasonKeptOnly, migratedWaitsForAdoption(sched) + note, nil
	}
	migrated := migratedSchedule(sched)
	if migrated {
		p, why, err := provenancePolicyInPlace(ctx, r.APIReader, self, sched.Namespace)
		if err != nil {
			return "", "", err
		}
		if p.uid == "" {
			return agentScheduleReasonProvenancePolicyMissing, why + "; until it is in place no migrated schedule is admitted, because anyone who can write an AgentSchedule could mark one", nil
		}
		if !migratedUnder(sched, p) {
			return agentScheduleReasonNeedsAdoption, "it carries the Hermes cron import's marks but was created before the provenance policy in force, so anyone could have set them; the schedule tool's confirm (not shipped yet) adopts it", nil
		}
		if why := migratedWaitsForAdoption(sched); why != "" {
			// A kept record never reaches here: the store-only hold above
			// answers first, whether or not it reads as migrated.
			return agentScheduleReasonNeedsAdoption, why + " (the schedule tool's confirm, not shipped yet)", nil
		}
		provenancePolicy = func() (provenancePolicyInForce, error) { return p, nil }
	} else if !hasUserScheduleCreator(sched) {
		return agentScheduleReasonNeedsAdoption, fmt.Sprintf("no creator: %s and %s are unset or not a backend and a pseudonymous subject, so there is no one whose tier it could run at; the schedule tool's update (not shipped yet) adopts it",
			agentv1alpha1.AgentScheduleCreatedByBackendAnnotation, agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation), nil
	}
	if gap := shortestFireInterval(sched.Spec.Schedule, cronSched); gap < userScheduleMinInterval {
		return agentScheduleReasonUserLimitExceeded, fmt.Sprintf("it fires as often as every %s; a user schedule may fire at most every 5 minutes", gap), nil
	}
	var profile agentv1alpha1.AgentProfile
	err := r.Get(ctx, types.NamespacedName{Namespace: sched.Namespace, Name: sched.Spec.ProfileRef.Name}, &profile)
	switch {
	case apierrors.IsNotFound(err):
		return agentScheduleReasonProfileNotFound, fmt.Sprintf("AgentProfile %q does not exist in this namespace", sched.Spec.ProfileRef.Name), nil
	case err != nil:
		return "", "", err
	case profile.Spec.ScriptsOnly:
		// A user schedule always asks a prompt (agentScheduleScriptProblem).
		return agentScheduleReasonProfileScriptsOnly, scriptsOnlyPromptMessage(profile.Name), nil
	case migrated && !slices.Contains(profile.AllowedTierList(), agentv1alpha1.AgentProfileTierUnattended):
		// A migrated schedule runs at its profile's unattended tier, as a
		// built-in does, so its profile must allow it.
		return agentScheduleReasonProfileDisallowed, fmt.Sprintf("a migrated schedule runs at its profile's %s tier, and AgentProfile %q doesn't allow it", agentv1alpha1.AgentProfileTierUnattended, profile.Name), nil
	case migrated && migratedParamsProblem(&profile, sched.Spec.Parameters) != "":
		return agentScheduleReasonProfileDisallowed, fmt.Sprintf("the gateway would refuse a migrated run's parameters: %s, so its job keeps running on Hermes cron", migratedParamsProblem(&profile, sched.Spec.Parameters)), nil
	case migrated && migratedRefusedStopped(sched, &profile, agent):
		// The gateway refused its runs twice in a row under this basis, for
		// a reason admission doesn't mirror: it stops firing, so its Hermes
		// copy runs again, until the profile, the install or the schedule
		// changes.
		return agentScheduleReasonMigratedRunRefused, migratedRefusedMessage(sched, agent), nil
	case migrated && migratedClusterProblem(&profile, sched.Spec.Parameters) != "":
		// A migrated run gets no report credential, so the gateway refuses
		// one whose route names no cluster. Admitted, it would stand its
		// Hermes copy down and then run nowhere; not admitted, Hermes keeps
		// running it.
		return agentScheduleReasonProfileDisallowed, fmt.Sprintf("a migrated schedule's run must name a cluster, since it gets no report credential: %s, so its job keeps running on Hermes cron", migratedClusterProblem(&profile, sched.Spec.Parameters)), nil
	}
	// For a schedule with a creator, the creator admission policy next,
	// since only it keeps anyone but the schedule tool from naming a creator:
	// without it in place no such schedule is admitted. Then the creator's
	// provenance, the live policy's uid, so a creator written before it, or
	// under an earlier copy, isn't trusted. Both come before the cap, which
	// counts only schedules as admissible as this one.
	msg := migratedScheduleAdmittedMessage
	if !migrated {
		policyUID, why, err := creatorPolicyInPlace(ctx, signalled(), r.APIReader, self, sched.Namespace)
		if err != nil {
			return "", "", err
		}
		if policyUID == "" {
			return agentScheduleReasonCreatorPolicyMissing, why + "; until it is in place no user schedule is admitted, because anyone who can write an AgentSchedule could name its creator", nil
		}
		if !creatorWrittenUnder(sched, policyUID) {
			return agentScheduleReasonNeedsAdoption, fmt.Sprintf("its creator wasn't written under the creator admission policy in force: %s doesn't name it, so the creator may predate the policy or an earlier copy of it; the schedule tool's update (not shipped yet) adopts it",
				agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation), nil
		}
		creatorPolicy = func() (types.UID, error) { return policyUID, nil }
		msg = userScheduleAdmittedMessage
	}
	// A stamped schedule needs the creator policy itself (checked above), so
	// a change to it re-decides the schedule anyway; a migrated one doesn't.
	capCreatorPolicy := creatorPolicy
	if migrated {
		capCreatorPolicy = func() (types.UID, error) {
			pass.capReadPolicy = true
			return creatorPolicy()
		}
	}
	over, err := r.beyondUserScheduleCap(ctx, sched, agent, capCreatorPolicy, func() (provenancePolicyInForce, error) {
		pass.capReadPolicy = true
		return provenancePolicy()
	})
	if err != nil {
		return "", "", err
	}
	if over {
		return agentScheduleReasonUserLimitExceeded, fmt.Sprintf("beyond the install's %d oldest user schedules", maxUserSchedules), nil
	}
	if n := maxTurnsAboveBudgetNote(sched, &profile); n != "" {
		msg += "; " + n
	}
	return agentScheduleReasonUserDeferred, msg, nil
}

// scriptsOnlyPromptMessage is the Accepted message for a prompt schedule on
// a scriptsOnly profile.
func scriptsOnlyPromptMessage(profile string) string {
	return fmt.Sprintf("AgentProfile %q takes script runs alone (spec.scriptsOnly), and this schedule asks a prompt; the gateway would refuse every run", profile)
}

// creatorWrittenUnder is whether sched's creator provenance names policyUID,
// the creator admission policy in force.
func creatorWrittenUnder(sched *agentv1alpha1.AgentSchedule, policyUID types.UID) bool {
	return policyUID != "" && sched.Annotations[agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation] == string(policyUID)
}

// hasUserScheduleCreator is whether the creator annotations name a requester
// in the form the gateway resolves a tier for (a2a/lib.ValidateRequester): a
// backend that is a dot-free DNS-1123 label, and a subject that is "hmac:"
// and 32 lowercase hex digits. Either one missing, padded or in another form
// is no creator.
func hasUserScheduleCreator(sched *agentv1alpha1.AgentSchedule) bool {
	backend := sched.Annotations[agentv1alpha1.AgentScheduleCreatedByBackendAnnotation]
	return len(validation.IsDNS1123Label(backend)) == 0 &&
		validCreatorSubject(sched.Annotations[agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation])
}

// creatorSubjectPrefix and creatorSubjectHexLen are the gateway's pseudonym:
// "hmac:" and the first 16 bytes of an HMAC-SHA256 in lowercase hex
// (a2a/lib.RequesterSubjectPrefix).
const (
	creatorSubjectPrefix = "hmac:"
	creatorSubjectHexLen = 32
)

// validCreatorSubject is whether s is the gateway's pseudonym.
func validCreatorSubject(s string) bool {
	hex, ok := strings.CutPrefix(s, creatorSubjectPrefix)
	if !ok || len(hex) != creatorSubjectHexLen {
		return false
	}
	for i := 0; i < len(hex); i++ {
		if c := hex[i]; !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f') {
			return false
		}
	}
	return true
}

// shortestFireInterval is the shortest gap between consecutive fire times of
// expr (parsed as s), walked over userScheduleIntervalSpan from
// userScheduleIntervalFrom and cached per expression. The walk stops at the
// first gap under the floor. A schedule that fires once or never in the span
// reads as the span.
func shortestFireInterval(expr string, s cron.Schedule) time.Duration {
	// The floor is the expression's on the wall clock, whatever its zone:
	// a DST change only merges slots or moves one to after its gap, so it
	// never adds a fire (agentschedule_timezone.go). A moved slot can still
	// land closer to the next one than any wall-clock gap, once at the
	// change: in Australia/Lord_Howe, whose change is half an hour,
	// "20,47 * * * *" fires at 02:47 and 02:50 on the morning it moves.
	// Forbid concurrency keeps the two runs apart.
	if z, ok := s.(zonedSchedule); ok {
		s = z.wall
	}
	if v, ok := shortestIntervalCache.Load(expr); ok {
		return v.(time.Duration)
	}
	shortest := userScheduleIntervalSpan
	end := userScheduleIntervalFrom.Add(userScheduleIntervalSpan)
	for prev := s.Next(userScheduleIntervalFrom); !prev.IsZero() && !prev.After(end); {
		next := s.Next(prev)
		if next.IsZero() {
			break
		}
		if gap := next.Sub(prev); gap < shortest {
			shortest = gap
		}
		if shortest < userScheduleMinInterval {
			break
		}
		prev = next
	}
	shortestIntervalCache.Store(expr, shortest)
	return shortest
}

// beyondUserScheduleCap is whether sched is past the install's
// maxUserSchedules oldest admissible user schedules, by creation time (name
// breaks a tie). Another schedule counts only if it would be admitted itself
// (userScheduleAdmissible): with its creator written under the creator policy
// in force, or, migrated, created under the provenance policy in force. So
// one that can never run takes no place: nor can a creator or marks forged
// before their policy fill the cap. Each policy is read (creatorPolicy,
// provenancePolicy) only if a schedule ahead needs it.
func (r *AgentScheduleReconciler) beyondUserScheduleCap(ctx context.Context, sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent,
	creatorPolicy func() (types.UID, error), provenancePolicy func() (provenancePolicyInForce, error)) (bool, error) {
	var all agentv1alpha1.AgentScheduleList
	if err := r.List(ctx, &all, client.InNamespace(sched.Namespace)); err != nil {
		return false, err
	}
	var profiles agentv1alpha1.AgentProfileList
	if err := r.List(ctx, &profiles, client.InNamespace(sched.Namespace)); err != nil {
		return false, err
	}
	// A scriptsOnly profile runs no user schedule (each asks a prompt), so
	// one naming it takes no place.
	known := make(map[string]bool, len(profiles.Items))
	byName := make(map[string]*agentv1alpha1.AgentProfile, len(profiles.Items))
	for i := range profiles.Items {
		known[profiles.Items[i].Name] = !profiles.Items[i].Spec.ScriptsOnly
		byName[profiles.Items[i].Name] = &profiles.Items[i]
	}
	builtins := r.builtinNames(agent)
	now := r.now()
	ahead := 0
	for i := range all.Items {
		o := &all.Items[i]
		if o.Name == sched.Name || !userScheduleAdmissible(o, agent, builtins, known, byName, now) {
			continue
		}
		if !o.CreationTimestamp.Before(&sched.CreationTimestamp) &&
			(!o.CreationTimestamp.Equal(&sched.CreationTimestamp) || o.Name >= sched.Name) {
			continue
		}
		if migratedSchedule(o) {
			p, err := provenancePolicy()
			if err != nil {
				return false, err
			}
			if !migratedUnder(o, p) {
				continue
			}
		} else {
			uid, err := creatorPolicy()
			if err != nil {
				return false, err
			}
			if !creatorWrittenUnder(o, uid) {
				continue
			}
		}
		ahead++
	}
	return ahead >= maxUserSchedules, nil
}

// userScheduleAdmissible is whether o would be admitted but for the cap: a
// user schedule, not being deleted, whose name the trigger can carry, whose
// prompt or script is valid for a user schedule, that matches a date, has a
// creator or is migrated (migratedSchedule) with nothing it waits on, a
// profile allowing unattended and a run naming a cluster
// (migratedClusterProblem; byName maps a name to its profile), keeps the floor, and whose profile exists and isn't scriptsOnly
// (profiles maps a name to that). accept's own checks,
// in the same terms, so the cap counts exactly the schedules that run.
func userScheduleAdmissible(o *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent, builtins []string, profiles map[string]bool, byName map[string]*agentv1alpha1.AgentProfile, now time.Time) bool {
	if o.DeletionTimestamp != nil ||
		agentScheduleOrigin(o, agent, builtins) != agentv1alpha1.AgentScheduleOriginUser ||
		o.Labels[agentv1alpha1.AgentScheduleOriginLabel] == agentv1alpha1.AgentScheduleOriginBuiltin ||
		len(validation.IsDNS1123Label(o.Name)) > 0 ||
		agentScheduleScriptProblem(o, agentv1alpha1.AgentScheduleOriginUser) != "" ||
		!(hasUserScheduleCreator(o) || migratedSchedule(o)) || !profiles[o.Spec.ProfileRef.Name] {
		return false
	}
	if code, ok := o.Annotations[MigratedStoreOnlyAnnotation]; ok && !MigratedStoreOnlyRuns(code) {
		return false // a kept record never runs, whatever else it carries
	}
	if migratedSchedule(o) {
		p := byName[o.Spec.ProfileRef.Name]
		if migratedWaitsForAdoption(o) != "" || p == nil ||
			!slices.Contains(p.AllowedTierList(), agentv1alpha1.AgentProfileTierUnattended) ||
			migratedClusterProblem(p, o.Spec.Parameters) != "" || migratedRefusedStopped(o, p, agent) {
			return false
		}
	}
	cs, err := parseAgentScheduleIn(o.Spec.Schedule, o.Spec.TimeZone)
	if err != nil || cs.Next(now).IsZero() {
		return false
	}
	return shortestFireInterval(o.Spec.Schedule, cs) >= userScheduleMinInterval
}

// userSchedulesInNamespace re-queues the user schedules beside a schedule
// that was created, deleted, relabelled or re-annotated (a creator stamped,
// say), since each one's place under the cap depends on the others.
func (r *AgentScheduleReconciler) userSchedulesInNamespace(ctx context.Context, obj client.Object) []reconcile.Request {
	var all agentv1alpha1.AgentScheduleList
	if err := r.List(ctx, &all, client.InNamespace(obj.GetNamespace())); err != nil {
		return nil
	}
	var reqs []reconcile.Request
	for i := range all.Items {
		o := &all.Items[i]
		if o.Name == obj.GetName() || o.Labels[agentv1alpha1.AgentScheduleOriginLabel] == agentv1alpha1.AgentScheduleOriginBuiltin || metav1.GetControllerOf(o) != nil {
			continue
		}
		reqs = append(reqs, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(o)})
	}
	return reqs
}
