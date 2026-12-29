package controller

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/validation"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/event"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The built-in AgentSchedules the operator renders (docs/designs/scheduling-on-profiles.md,
// section 5). One table, builtinSchedules, is both what the PlatformAgent reconciler renders
// and the name set the schedule reconciler reads a schedule as built-in against
// (agentScheduleBuiltinNames), so the two can't disagree.
//
// A built-in's name is reserved: exact, listed in the docs, and the operator's alone. A schedule
// on a reserved name that the operator didn't render (no controller reference to this
// PlatformAgent, or no builtin origin label) is deleted and created again, with an Event, never
// adopted with its content kept (#6605). Any other schedule is never touched, whatever its name
// looks like: the operator's create, update and delete on agentschedules reach the whole
// namespace, so the renderer changes or deletes only what carries its own marks, and a squatter
// on an exact reserved name.

// The renderer creates, rewrites and deletes the built-in schedules: the only writes the
// operator makes to agentschedules, and checked against its own marks before each one. In the
// install namespace only, like every other write the operator makes there (the reads stay
// cluster-wide, on the schedule reconciler's marker).
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=agentschedules,verbs=create;update;patch;delete,namespace=kubeagents-system

// builtinCanarySuffix ends a canary row's name. A canary runs a built-in in shadow beside the
// job it will replace: its own name gives it its own report stream (the stream is the schedule's
// name), so the real job's baseline and ledger are untouched. Going live removes the canary row
// and adds the real one; it never renames an object, so the two streams never cross and the
// canary's history stays readable for the comparison.
const builtinCanarySuffix = "-canary"

// builtinDryRunParameter is the task parameter every canary row carries, set to "true": the
// profile's scripts read it and skip every write but the report store's own stream (no ledger,
// no findings queue, no remediation PRs, no cluster change). It is behaviour, not enforcement:
// what stops a shadow run writing is that its unattended grant holds no write permit. The
// profile declares it on its card, so the gateway's declared-parameter check carries it.
const builtinDryRunParameter = "dry_run"

// builtinReportOnlyParameter is the task parameter a live fleet-audit row carries, set to
// "true" (#11071): the fleet-audit skill then finishes live on the schedule's own stream but
// writes only the report (no forge ledger, labels or pull requests), and a scheduled run that
// found nothing new is silent. The operator sets it from the row, never the prompt: a canary
// never carries it (dry_run wins, and the operator removes it), and a live fleet-audit row
// always does. The chart's fleet-audit profile declares it, and its admission policy admits it.
const builtinReportOnlyParameter = "report_only"

// builtinSchedule is one row of the built-in table.
type builtinSchedule struct {
	// Name is the schedule's exact, reserved name. A canary's ends in builtinCanarySuffix.
	Name string
	// Canary marks a shadow row: delivery is forced to local and the dry-run parameter is set,
	// whatever Spec says.
	Canary bool
	// ReplacesHermes marks a live row that replaces the Hermes cron job of its name: it delivers
	// what that job delivers, to the same place (a chat post where the job posts). Set it only
	// then, together with the gate row's liveSince (hermesCronLiveRowProblems requires both): a
	// row that stores its report without posting never stands in for a job that posts, whatever
	// its write authority. False by default, so a row that forgets it leaves the Hermes job
	// running, a visible double run, never a job standing down for a row that doesn't deliver
	// (hermesCronReplacingRow).
	ReplacesHermes bool
	// RunNowOnly marks a row that runs only when the operator sets its run-now annotation, such
	// as onboarding. spec.schedule is required, so it renders suspended on a nominal schedule;
	// the schedule reconciler handles run-now before it skips a suspended slot
	// (TestARunNowRunsASuspendedSchedule pins that order). An override may only suspend it
	// further (builtinRunNowSuspended), never unsuspend it.
	RunNowOnly bool
	// FirstBootRunNow marks a run-now-only row the operator runs once, on a session-route
	// install's first boot (onboardingRunNowDue): onboarding.
	FirstBootRunNow bool
	// StoredReport marks a row whose runs store their report in the report store (the
	// fleet-audit persona's `audit_report.py finish`): the operator stamps
	// builtinStoredReportAnnotation on it, and the gateway records a completed run that stored
	// none as failed (#7966).
	StoredReport bool
	// TriageTerms is the triage the row's script runs may ask for (#10779): the source the
	// triage runs are submitted under, the profile and tier they run at, and their caps. The
	// operator stamps them as builtinTriageTermsAnnotation and puts the annotation back if it is
	// edited, removed or added (builtinAnnotationsChanged queues that pass), and the builtin
	// admission policy lets no one else write it. It is the format the gateway's
	// parseTriageTerms reads. Nil, as on every row shipped so far, gives none.
	TriageTerms *builtinTriageTerms
	// WriteCeiling is the write families an entry of
	// spec.schedules.unattendedWrites can give the row: the operator cuts an
	// entry to it (platformagent_unattended_writes.go). Empty, as on every row
	// shipped so far, gives none.
	WriteCeiling []agentv1alpha1.AgentScheduleWriteFamily
	// PinNotInForce marks a row whose profile's admission policy is expected
	// and not in force at this pass (rowsWithProfilePins): it renders
	// suspended, whatever an override, spec.schedules.suspendAll or the row's
	// default says; the AgentSchedule reconciler refuses its runs, run-now
	// included, at fire time (scheduleProfilePinRefusal). Set by the pass,
	// never in the table.
	PinNotInForce bool
	// PinGate marks a row that renders only while the live AgentProfile it names passes that
	// profile's pins, from the chart's pin document, checked on every pass (pinGateVerdict:
	// the release namespace, an installed profile, every pin, and the row's own
	// requirements). It is deleted otherwise. A profile the document doesn't cover withholds
	// the row, loudly.
	PinGate bool
	// FindingsQueue is the row's queue verbs: the writes to the findings queue
	// its runs may make, and the publisher they act as. The operator renders
	// one row of the broker's table of streams for it when the row is live
	// (no canary) and names a verb (findingsWriteStreamsTable). Nil, as on
	// every row shipped so far, gives none, and the broker writes nothing for
	// the stream.
	FindingsQueue *builtinFindingsQueueRow
	// Spec is what the schedule runs. Its Suspend is the default for a row no override names.
	Spec agentv1alpha1.AgentScheduleSpec
}

// The compliance-audit canary (#5620): the first built-in. It runs the compliance audit in
// shadow on the fleet-audit profile, beside the Platform Agent's Hermes cron job of the same
// audit, until a comparison of the two shows parity. As a canary it delivers locally (no chat
// post) and carries dry_run=true. What keeps it shadow is enforcement: the parent task's
// credential is a report-only one the broker takes on the audit-report routes alone, and
// only for this schedule's own stream; its delegated children run at read with no permit; and
// the gateway posts nothing to a trigger's conversation. The fleet-audit persona maps dry_run
// to `audit_report.py start/finish --store-only`, which stores the report on that stream
// (a persona image older than that mapping finishes `--dry-run` and stores nothing). It runs at the Hermes job's time (agents/platform/cron/jobs.json:
// compliance-audit, "20 6 * * *") so the two runs see the same fleet.
const (
	complianceAuditCanaryName     = "compliance-audit" + builtinCanarySuffix
	complianceAuditCanarySchedule = "20 6 * * *"
	// fleetAuditProfileName is the chart's fleet-audit AgentProfile, rendered only under
	// profiles.fleetAudit.enabled (charts/kube-agents/templates/profiles.yaml).
	fleetAuditProfileName = "fleet-audit"
)

// complianceAuditCanaryPrompt is the task's request; the fleet-audit persona delegates one
// cluster task per cluster the delegate tool lists in scope (scopeClusters, #6789).
var complianceAuditCanaryPrompt = "Run the compliance-audit fleet audit (audit id compliance-audit) on every cluster the delegate tool lists as in scope.\n\n" +
	collectorChildRecordSteps("compliance-audit", complianceAuditCanaryClones)

// complianceAuditCanaryClones turns on the parent's checkout for the compliance canary (#10462).
// Off: the broker's scheduled reads table (credential_proxy.REPORT_VCS_READ_SCHEDULES) lists the
// compliance-audit schedule and not this canary, so each canary run's clone would be refused and
// logged as a blocked request. The flip that moves the audit to its profile schedule turns it on,
// with a live run that shows the clone and the location notes reaching `assemble`.
const complianceAuditCanaryClones = false

// fleetAuditScripts is where the worker image carries the fleet-audit scripts (a2a/Dockerfile.worker).
const fleetAuditScripts = "/opt/kube-agents/scripts/fleet-audit/"

// fleetAuditFinish is how a row's parent ends `finish`: the flag that says which run it is.
type fleetAuditFinish string

const (
	// fleetAuditFinishShadow is a canary's: the report goes to its own shadow stream and
	// nothing else is written (dry_run=true; the skill refuses any other finish).
	fleetAuditFinishShadow fleetAuditFinish = "--store-only"
	// fleetAuditFinishReportOnly is a live fleet-audit row's (#11071): the scheduled finish on
	// the row's own stream, which the skill keeps report-only under report_only=true, and
	// which is silent when the run found nothing new.
	fleetAuditFinishReportOnly fleetAuditFinish = "--scheduled"
)

// fleetAuditLiveRow is a row whose runs finish live on the fleet-audit profile: not a canary,
// storing its report, on that profile. desiredBuiltinSpec gives it report_only=true.
func fleetAuditLiveRow(row builtinSchedule) bool {
	return !row.Canary && row.StoredReport && row.Spec.ProfileRef.Name == fleetAuditProfileName
}

// fleetAuditFinishSteps is the parent's route from a document source to `finish` (#9572): one
// `assemble`, a `fill` per finding it lists, and `finish --assembled`, all on one findings path.
// source is assemble's flag for what it builds from; finishFlag is finish's collector
// manifest flag, or its waiver; finish is the row's kind of finish.
func fleetAuditFinishSteps(audit, source, finishFlag string, finish fleetAuditFinish) string {
	return "Then build the findings document with the skill's `audit_report.py`, on one findings path, `/tmp/findings-" + audit + ".json`: " +
		"run `assemble --audit " + audit + " --out <that path> " + source + "` once, adding `--listing-unavailable <project id>` for each project the delegate tool names among the projects whose clusters are listed elsewhere; " +
		"run `fill --audit " + audit + " --findings-file <that path> --finding <id> --action ... --rationale ... --risk ...` once for each finding it lists; " +
		"and finish with `finish --audit " + audit + " --findings-file <that path> --assembled " + finishFlag + " " + string(finish) + "`. " +
		"Never write the document by hand or copy a child's text into it."
}

// collectorRecordWaiver is the collector canaries' finish flag: the parent holds no collector
// manifest of its own, so it waives one, which publishes the run as partial, as a parent
// with no manifest always has.
const collectorRecordWaiver = "--no-collector-manifest \"the cluster tasks ran the collector; each collection reached this run as its child's sealed record\""

// collectorChildRecordFile is a cluster child's record, which its seal creates exclusively, and
// collectorChildManifestFile the collector's manifest it reads. Each child runs in its own pod,
// whose /tmp is emptied after the task, so fixed paths name one child's files.
const (
	collectorChildRecordFile   = "/tmp/fleet-audit-record.json"
	collectorChildManifestFile = "/tmp/fleet-audit-manifest.json"
)

// collectorChildSealCommand is the one command a cluster child runs to draft, create and print
// its sealed record, alone, so the worker returns its stdout record verbatim. Every token is
// plain once the placeholders are filled: a quote, a variable or a second command would take it
// off the allowlist (verbatim-results.json, whose entry matches this form, the collecting seal
// and the item route's seal, and no other).
func collectorChildSealCommand(audit string) string {
	return "python3 " + fleetAuditScripts + "audit_report.py record --audit " + audit + " --file " + collectorChildRecordFile +
		" --from-manifest " + collectorChildManifestFile + " --cluster <project>/<location>/<cluster> --seal"
}

// collectorChildRecordSteps is the record route for an audit whose collector, collect.py, reads
// one cluster (#9572). Each child collects its own cluster and returns its collection as a
// sealed record (`record --from-manifest ... --seal`), which carries the audit's check roster,
// so no canary's prompt has to. The seal runs as its own plain command, so it qualifies for the
// worker's verbatim allowlist (#5620): the worker returns the record from that call's stdout,
// and the model never retypes it. The parent merges the records by the saved paths, each bound
// to the cluster it delegated. It has no collector manifest of its own, so it finishes with the
// waiver, as a parent without one always has.
//
// With workspace, the parent first clones the GitOps repository (`workspace`, #10462) and hands
// the checkout to `assemble --workspace`, which writes where each manual fix belongs, as the
// Hermes job's collector does from its own workspace. Only an audit whose schedule the broker's
// scheduled reads table lists (credential_proxy.REPORT_VCS_READ_SCHEDULES) can clone; on any
// other run `workspace` prints one gap line, and `assemble` runs without the flag.
func collectorChildRecordSteps(audit string, workspace bool) string {
	source := "--record-file <project>/<location>/<cluster>=<that child's saved path> ..."
	before := ""
	if workspace {
		source += " --workspace <the checkout path>"
		before = "Before `assemble`, run the skill's `audit_report.py workspace --audit " + audit + "` once, as its own command. " +
			"If it prints a path, that is the checkout path; if it prints a `no candidate will carry a declaration` line, or anything else, leave `--workspace` out of `assemble`. " +
			"A `no candidate will carry a declaration` line from `assemble` itself only means some findings get no location note: never run `assemble` again for it. "
	}
	return "Each cluster task's text: run `python3 " + fleetAuditScripts + "collect.py " + audit +
		" --project <project> --cluster <location>/<cluster> --scope-projects <project> --out " + collectorChildManifestFile + "`, " +
		"then, as its own command, exactly `" + collectorChildSealCommand(audit) + "`, " +
		"and end with a one-line reply; the worker returns the record that command prints, so never copy it into your reply.\n\n" +
		"When every result is in, each child's report has a line `Saved verbatim to <path>`, the file its result was saved to. Never copy a child's quoted text into a file yourself. " +
		"Give `assemble` one `--record-file` pair for each cluster you delegated; a cluster whose report has no `Saved verbatim to` line, or no report, gets its pair with nothing after the `=`. " +
		before +
		fleetAuditFinishSteps(audit, source, collectorRecordWaiver, fleetAuditFinishShadow) +
		" If `assemble` refuses a record, that cluster is not inspected: never edit a saved file or run `assemble` again."
}

// The fleet-consistency-drift canary (#5620): the drift audit in shadow on the fleet-audit
// profile, beside the Hermes job, as the compliance canary is. Drift compares clusters with each
// other, so no child can judge its own cluster: each child prints its cluster's record
// (`fleet_drift.py --cluster-record`), and the parent, which reaches no cluster, votes over the
// records (`--vote-records`), each paired with the cluster its child was delegated, and makes a
// changed, cut, missing or misnamed one a coverage gap. At the Hermes job's time (agents/platform/cron/jobs.json:
// fleet-consistency-drift, "20 8 * * 1").
const (
	fleetDriftCanaryName     = "fleet-consistency-drift" + builtinCanarySuffix
	fleetDriftCanarySchedule = "20 8 * * 1"
	fleetDriftCollector      = "/opt/kube-agents/scripts/fleet-audit/fleet_drift.py"
)

var fleetDriftCanaryPrompt = "Run the fleet-consistency-drift fleet audit (audit id fleet-consistency-drift) on every cluster the delegate tool lists as in scope.\n\n" +
	"Each cluster task's text: run `python3 " + fleetDriftCollector + " --cluster-record --project <project> --location <location> --cluster <cluster> --scope-projects <project> --config-connector` " +
	"and return the line it prints, starting FLEET_DRIFT_RECORD, exactly as printed: unchanged, whole, on one line.\n\n" +
	"When every result is in, each child's report has a line `Saved verbatim to <path>`, the file its result was saved to. Never copy a child's quoted text into a file yourself. " +
	"Run `python3 " + fleetDriftCollector + " --vote-records <project>/<location>/<cluster>=<that child's saved path> ...`, one pair for each cluster you delegated. " +
	"A cluster whose report has no `Saved verbatim to` line, or no report, is not compared: name an empty file for it. " +
	"Run that vote once. If it refuses a record, that cluster is not compared: never edit a record file or run the vote again. " +
	"Save the vote's output as the collector manifest, `/tmp/manifest-fleet-consistency-drift.json`. " +
	fleetAuditFinishSteps("fleet-consistency-drift", "--manifest-file <that manifest>", "--manifest-file <that manifest>", fleetAuditFinishShadow) +
	" `assemble` lists each candidate the vote named as a finding and each gate-failed row as a cluster not compared."

// The obtainability-audit canary (#5620): the obtainability audit in shadow on the fleet-audit
// profile, on the compliance canary's terms above. Each child runs the stream's collector
// (`collect.py obtainability-audit`, already in the worker image) for its one cluster. Its
// declarable postures go through the declared-intent search the broker runs for a scheduled shadow
// run (#7950), as the compliance canary's do.
// It runs at the Hermes job's time (agents/platform/cron/jobs.json: obtainability-audit,
// "50 6 * * *") so the two runs see the same fleet.
const (
	obtainabilityAuditCanaryName     = "obtainability-audit" + builtinCanarySuffix
	obtainabilityAuditCanarySchedule = "50 6 * * *"
)

// obtainabilityAuditCanaryPrompt is the task's request: each child records its cluster on the
// collector's record route, as the compliance canary's do (collectorChildRecordSteps).
var obtainabilityAuditCanaryPrompt = "Run the obtainability-audit fleet audit (audit id obtainability-audit) on every cluster the delegate tool lists as in scope.\n\n" +
	collectorChildRecordSteps("obtainability-audit", false)

// The ai-security-audit canary (#5620): the AI workload security audit in shadow on the
// fleet-audit profile, on the compliance canary's terms above. Each child runs the stream's
// collector (`collect.py ai-security-audit`, already in the worker image) for its one cluster.
// It runs at the Hermes job's time (agents/platform/cron/jobs.json: ai-security-audit,
// "50 8 * * *") so the two runs see the same fleet.
const (
	aiSecurityAuditCanaryName     = "ai-security-audit" + builtinCanarySuffix
	aiSecurityAuditCanarySchedule = "50 8 * * *"
)

// aiSecurityAuditCanaryPrompt: the compliance canary's record route, on its own collector stream.
// The gce-compute-fleet-audit canary (#10241): the GCE compute and MIG audit in shadow, the
// first row on the fleet-audit-project profile. Its targets are projects, not clusters, so it
// runs as one project task, with no children: the profile's card takes project (required) and a
// built-in schedule's own run gets a credential that reaches that one project, read-only
// (#10275). Its project is the install's management project, the one project a scheduled run's
// project target is always admitted for; a declared scope's other projects aren't swept yet. It
// runs at the Hermes job's time (agents/platform/cron/jobs.json: gce-compute-fleet-audit,
// "45 7 * * *") so the two runs see the same project. It sets PinGate: the profile's pins are
// the fleet-audit-project entry of the chart's pin document (fleetAuditProjectPinFailures).
const (
	fleetAuditProjectProfileName       = "fleet-audit-project"
	gceComputeFleetAuditCanaryName     = "gce-compute-fleet-audit" + builtinCanarySuffix
	gceComputeFleetAuditCanarySchedule = "45 7 * * *"
	gceComputeFleetAuditCollector      = "/opt/kube-agents/scripts/fleet-audit/compute_fleet_audit.py"
	builtinProjectParameter            = "project"
	gceComputeFleetAuditCanaryManifest = "/tmp/manifest-gce-compute-fleet-audit.json"
)

// gceComputeFleetAuditCanaryPrompt names the audit, its collector and its scope flags, which is
// all the fleet-audit-project persona takes from the request: it runs start, the collector, the
// evaluation and finish itself. Its finish ends with the shadow finish, as every canary's does.
var gceComputeFleetAuditCanaryPrompt = "Run the gce-compute-fleet-audit audit (audit id gce-compute-fleet-audit) for your project.\n\n" +
	"Its collector: `python3 " + gceComputeFleetAuditCollector + " --project-id <your project> --scope-projects <your project> --output " + gceComputeFleetAuditCanaryManifest + "`, " +
	"after the skill's `start`; the manifest it writes is the collector manifest. " +
	"Evaluate the checks the manifest lists for your project, from the manifest alone, and finish with the skill's " +
	"`audit_report.py finish --audit gce-compute-fleet-audit --findings-file <your findings document> --manifest-file " + gceComputeFleetAuditCanaryManifest + " " + string(fleetAuditFinishShadow) + "`."

var aiSecurityAuditCanaryPrompt = "Run the ai-security-audit fleet audit (audit id ai-security-audit) on every cluster the delegate tool lists as in scope.\n\n" +
	collectorChildRecordSteps("ai-security-audit", false)

// The upgrade-retrospective canary (#5620): the weekly upgrade retrospective in shadow on the
// fleet-audit profile, beside the Hermes job. The collector keeps state (a ledger and guards) in the
// report store, which only the parent reaches, and its review reads more of a cluster than a
// child's result may carry, so the review runs in the child over the parent's slice of the state:
// the parent prints each cluster's slice (`--slices`), or, on a worker whose delegate tool takes
// text_file, writes each cluster's task carrying it to a file the tool sends (#8843, #9058), and
// the collector's NEXT STEP line names the form; each child reviews its cluster over its
// slice and prints a sealed record (`--cluster-review`), and the parent runs again over the whole
// state with every read answered from the records (`--merge-reviews`), reading no cluster. A
// record that is missing, changed, misnamed or made over another slice leaves its cluster held,
// its state kept. At the Hermes job's time (agents/platform/cron/jobs.json: upgrade-retrospective,
// "0 18 * * 0").
const (
	upgradeRetroCanaryName     = "upgrade-retrospective" + builtinCanarySuffix
	upgradeRetroCanarySchedule = "0 18 * * 0"
	upgradeRetroCollector      = "/opt/kube-agents/scripts/fleet-audit/upgrade_retrospective.py"
)

var upgradeRetroCanaryPrompt = "Run the upgrade-retrospective fleet audit (audit id upgrade-retrospective) on every cluster the delegate tool lists as in scope.\n\n" +
	"Run the skill's `start` and then the slices command below before you open a skill reference or read any file, since neither needs anything they hold, and delegate as soon as the slices print: the findings-document reference is for after the merge. " +
	"First run `python3 " + upgradeRetroCollector + " --full --scope-projects <every in-scope cluster's project, comma-separated> --slices <project>/<location>/<cluster> ...`, naming every in-scope cluster. " +
	"It prints one line per cluster: the cluster, a space, and either the path of a file holding that cluster's whole task or that cluster's slice line, starting UPGRADE_RETROSPECTIVE_SLICE; " +
	"then a last line starting NEXT STEP:, which is your next step: it says how to send each task.\n\n" +
	"For a file path, send that cluster's task with the delegate tool's text_file set to the path exactly as printed, and no text. " +
	"For a slice line, the cluster task's text: run `python3 " + upgradeRetroCollector + " --scope-projects <project> --cluster-review <project>/<location>/<cluster> --slice-file - <<'SLICE'`, " +
	"then that cluster's slice line exactly as printed, then a line `SLICE`; and return the line it prints, starting UPGRADE_RETROSPECTIVE_REVIEW, exactly as printed: unchanged, whole, on one line.\n\n" +
	"When every result is in, each child's report has a line `Saved verbatim to <path>`, the file its result was saved to. Never copy a child's quoted text into a file yourself. " +
	"Run `python3 " + upgradeRetroCollector + " --full --scope-projects <the same projects> --merge-reviews <project>/<location>/<cluster>=<that child's saved path> ... --manifest-file <path>`, one pair for each cluster you delegated. " +
	"A cluster whose report has no `Saved verbatim to` line, or no report, is not reviewed: name an empty file for it. " +
	"Run that merge once. If it refuses a review, that cluster is not reviewed: never edit a review file or run the merge again. " +
	fleetAuditFinishSteps("upgrade-retrospective", "--manifest-file <the merge's manifest path>", "--manifest-file <the merge's manifest path>", fleetAuditFinishShadow) +
	" `assemble` lists each cluster the manifest holds, or names under reads that failed, as a cluster not reviewed. " +
	"Finish once, after the merge: run no other collector pass and no finish before it, since the run's state is saved once."

// The security-patch-orchestrator canary (#10244): the weekly upgrade and patch readiness audit
// in shadow on the fleet-audit profile, beside the Hermes job, on the compliance canary's terms.
// Its collector (patch_readiness.py, in the worker image) keeps the served order, which clusters
// it reached least recently, in the scratch's last-run.json files, which `start` restores from
// the stream's carry and only the parent holds. A canary is a shadow run, which neither restores
// nor saves the carry (audit_report.py's _carry_target), so on this row the order is by name
// and the rotation is the live row's to exercise. The parent orders the clusters
// (`--delegation-order`) and delegates in that order; each child reads its one cluster and prints
// a sealed record (`--cluster-record`); and the parent, which reaches no cluster, merges the
// records, each paired with the cluster its child was delegated, into the manifest
// (`--merge-records`) and writes the served order back to the scratch, which a canary's finish doesn't carry. A record that is missing, changed or
// misnamed leaves its cluster a gate-failed row. At the Hermes job's time
// (agents/platform/cron/jobs.json: security-patch-orchestrator, "20 7 * * 1") so the two runs see
// the same fleet.
const (
	securityPatchAudit          = "security-patch-orchestrator"
	securityPatchCanaryName     = "security-patch-orchestrator" + builtinCanarySuffix
	securityPatchCanarySchedule = "20 7 * * 1"
	patchReadinessCollector     = fleetAuditScripts + "patch_readiness.py"
	// patchReadinessManifestFile is where the parent saves the merge's manifest, the one
	// `assemble` and `finish` read.
	patchReadinessManifestFile = "/tmp/manifest-" + securityPatchAudit + ".json"
	// patchReadinessChildCommand is the one command a cluster child runs, alone, so the worker
	// returns its stdout record verbatim. Every token is plain once the placeholders are filled:
	// a quote, a variable or a second command would take it off the allowlist
	// (verbatim-results.json, whose entry matches this form and no other).
	patchReadinessChildCommand = "python3 " + patchReadinessCollector +
		" --cluster-record --project <project> --location <location> --cluster <cluster> --scope-projects <project> --config-connector"
)

// patchReadinessChildSteps is the security-patch canary's route: start, the served order, one
// child per cluster printing its record, one merge into the manifest, and the finish steps on
// it. The merge takes the declared projects, since a profile worker refuses a collector run that
// names none, and an empty file for a cluster with no saved result, since it refuses an empty
// pair; and the cluster set file the worker writes, which the merge reads to judge 3.3 and name
// the fleet's notification topic only when its records are every cluster of the run. The child's
// command takes --config-connector, as the Hermes job's collector run does.
func patchReadinessChildSteps() string {
	return "Run the skill's `start` first. " +
		"Then run `python3 " + patchReadinessCollector + " --delegation-order <project>/<location>/<cluster> ...`, naming every in-scope cluster, " +
		"and delegate one cluster task per cluster in the order it prints, one cluster a line.\n\n" +
		"Each cluster task's text: run, as its own command, exactly `" + patchReadinessChildCommand + "`, " +
		"and end with a one-line reply; the worker returns the record that command prints, starting FLEET_PATCH_RECORD, so never copy it into your reply.\n\n" +
		"When every result is in, each child's report has a line `Saved verbatim to <path>`, the file its result was saved to. Never copy a child's quoted text into a file yourself. " +
		"Run `python3 " + patchReadinessCollector + " --scope-projects <every in-scope cluster's project, comma-separated> --merge-records <project>/<location>/<cluster>=<that child's saved path> ... --cluster-set \"$KA_SCOPE_CLUSTER_SET_FILE\" > " + patchReadinessManifestFile + "`, " +
		"one pair for each cluster you delegated; that file is the merge's manifest path. " +
		"A cluster whose report has no `Saved verbatim to` line, or no report, is not inspected: name an empty file, `/dev/null`, for it. " +
		"Run that merge once. A record it can't read leaves that cluster not inspected: never edit a saved file or run the merge again. " +
		fleetAuditFinishSteps(securityPatchAudit, "--manifest-file <the merge's manifest path>", "--manifest-file <the merge's manifest path>", fleetAuditFinishShadow)
}

var securityPatchCanaryPrompt = "Run the security-patch-orchestrator fleet audit (audit id security-patch-orchestrator) on every cluster the delegate tool lists as in scope.\n\n" +
	patchReadinessChildSteps()

// The stockout-prevention canary (#10245): the daily stockout prevention and capacity audit in
// shadow on the fleet-audit profile, beside the Hermes job, on the compliance canary's terms. Its
// collector (fleet_stockout.py, in the worker image since #10995) splits as drift's does: each
// child reads its one cluster and prints a sealed record (`--cluster-record`), and the parent,
// which reaches no cluster, merges the records, each paired with the cluster its child was
// delegated, into the manifest (`--merge-records`). A project's own reservations are read once,
// by the one child that carries `--project-reads`: the first cluster the parent delegates in that
// project. A record that is missing, changed or misnamed leaves its cluster a gate-failed row,
// and a missing project-reads record leaves only that project's reservation check unevaluated.
// The merge is not handed the project's whole cluster list (`--cluster-set`, #10284), so it
// leaves the reservation comparison unevaluated with its own reason. At the Hermes job's time
// (agents/platform/cron/jobs.json: stockout-prevention, "20 9 * * *") so the two runs see the
// same fleet.
const (
	stockoutAudit          = "stockout-prevention"
	stockoutCanaryName     = stockoutAudit + builtinCanarySuffix
	stockoutCanarySchedule = "20 9 * * *"
	stockoutCollector      = fleetAuditScripts + "fleet_stockout.py"
	// stockoutManifestFile is where the parent saves the merge's manifest, the one `assemble`
	// and `finish` read.
	stockoutManifestFile = "/tmp/manifest-" + stockoutAudit + ".json"
)

// stockoutChildCommand is the one command a cluster child runs, alone, so the worker returns its
// stdout record verbatim. Every token is plain once the placeholders are filled: a quote, a
// variable or a second command would take it off the allowlist (verbatim-results.json, whose
// entry matches both forms). projectReads adds `--project-reads`, which exactly one child per
// project carries.
func stockoutChildCommand(projectReads bool) string {
	cmd := "python3 " + stockoutCollector + " --cluster-record --project <project> --location <location> --cluster <cluster>"
	if projectReads {
		cmd += " --project-reads"
	}
	return cmd + " --scope-projects <project> --config-connector"
}

// stockoutChildSteps is the stockout canary's route: one child per cluster printing its record,
// the first of each project also reading the project's reservations, one merge into the
// manifest, and the finish steps on it. The merge takes the declared projects, since a profile
// worker refuses a collector run that names none, and `/dev/null` for a cluster with no saved
// result, since it refuses an empty pair; the child's command takes --config-connector, as the
// Hermes job's collector run does.
func stockoutChildSteps() string {
	return "Delegate one cluster task per in-scope cluster. In each project, the first cluster you delegate reads the project's reservations, and no other cluster of that project does.\n\n" +
		"Each cluster task's text: run, as its own command, exactly `" + stockoutChildCommand(true) + "` for the first cluster you delegate in its project, " +
		"and exactly `" + stockoutChildCommand(false) + "` for every other cluster, " +
		"and end with a one-line reply; the worker returns the record that command prints, starting FLEET_STOCKOUT_RECORD, so never copy it into your reply.\n\n" +
		"When every result is in, each child's report has a line `Saved verbatim to <path>`, the file its result was saved to. Never copy a child's quoted text into a file yourself. " +
		"Run `python3 " + stockoutCollector + " --scope-projects <every in-scope cluster's project, comma-separated> --merge-records <project>/<location>/<cluster>=<that child's saved path> ... > " + stockoutManifestFile + "`, " +
		"one pair for each cluster you delegated; that file is the merge's manifest path. " +
		"A cluster whose report has no `Saved verbatim to` line, or no report, is not inspected: name an empty file, `/dev/null`, for it. " +
		"Run that merge once. A record it can't read leaves that cluster not inspected: never edit a saved file or run the merge again. " +
		fleetAuditFinishSteps(stockoutAudit, "--manifest-file <the merge's manifest path>", "--manifest-file <the merge's manifest path>", fleetAuditFinishShadow)
}

var stockoutCanaryPrompt = "Run the stockout-prevention fleet audit (audit id stockout-prevention) on every cluster the delegate tool lists as in scope.\n\n" +
	stockoutChildSteps()

// builtinSchedules is the install's built-in table.
// The weekday recap's row is in it only where its findings listener renders (eodReportRows).
// listing-none-watch-canary is in it only where the incident count reads the proposal listing
// (listingNoneWatchRows).
func builtinSchedules(agent *agentv1alpha1.PlatformAgent) []builtinSchedule {
	return append(append([]builtinSchedule{{
		Name:         complianceAuditCanaryName,
		Canary:       true,
		StoredReport: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:              complianceAuditCanarySchedule,
			ProfileRef:            agentv1alpha1.AgentScheduleProfileRef{Name: fleetAuditProfileName},
			Prompt:                complianceAuditCanaryPrompt,
			ActiveDeadlineSeconds: ptrInt64(3600),
		},
	}, {
		Name:         fleetDriftCanaryName,
		Canary:       true,
		StoredReport: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:              fleetDriftCanarySchedule,
			ProfileRef:            agentv1alpha1.AgentScheduleProfileRef{Name: fleetAuditProfileName},
			Prompt:                fleetDriftCanaryPrompt,
			ActiveDeadlineSeconds: ptrInt64(3600),
		},
	}, {
		Name:         aiSecurityAuditCanaryName,
		Canary:       true,
		StoredReport: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:              aiSecurityAuditCanarySchedule,
			ProfileRef:            agentv1alpha1.AgentScheduleProfileRef{Name: fleetAuditProfileName},
			Prompt:                aiSecurityAuditCanaryPrompt,
			ActiveDeadlineSeconds: ptrInt64(3600),
		},
	}, {
		Name:         upgradeRetroCanaryName,
		Canary:       true,
		StoredReport: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:              upgradeRetroCanarySchedule,
			ProfileRef:            agentv1alpha1.AgentScheduleProfileRef{Name: fleetAuditProfileName},
			Prompt:                upgradeRetroCanaryPrompt,
			ActiveDeadlineSeconds: ptrInt64(3600),
		},
	}, {
		Name:         obtainabilityAuditCanaryName,
		Canary:       true,
		StoredReport: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:              obtainabilityAuditCanarySchedule,
			ProfileRef:            agentv1alpha1.AgentScheduleProfileRef{Name: fleetAuditProfileName},
			Prompt:                obtainabilityAuditCanaryPrompt,
			ActiveDeadlineSeconds: ptrInt64(3600),
		},
	}, {
		Name:         securityPatchCanaryName,
		Canary:       true,
		StoredReport: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:              securityPatchCanarySchedule,
			ProfileRef:            agentv1alpha1.AgentScheduleProfileRef{Name: fleetAuditProfileName},
			Prompt:                securityPatchCanaryPrompt,
			ActiveDeadlineSeconds: ptrInt64(3600),
		},
	}, {
		Name:         stockoutCanaryName,
		Canary:       true,
		StoredReport: true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:              stockoutCanarySchedule,
			ProfileRef:            agentv1alpha1.AgentScheduleProfileRef{Name: fleetAuditProfileName},
			Prompt:                stockoutCanaryPrompt,
			ActiveDeadlineSeconds: ptrInt64(3600),
		},
	}, {
		Name:         gceComputeFleetAuditCanaryName,
		Canary:       true,
		StoredReport: true,
		PinGate:      true,
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:              gceComputeFleetAuditCanarySchedule,
			ProfileRef:            agentv1alpha1.AgentScheduleProfileRef{Name: fleetAuditProjectProfileName},
			Prompt:                gceComputeFleetAuditCanaryPrompt,
			Parameters:            map[string]string{builtinProjectParameter: scopeManagementProject(agent)},
			ActiveDeadlineSeconds: ptrInt64(3600),
		},
	}, feedbackPromptRow(agent), memoryDreamRow(agent), saRoleWatchRow(agent), onboardingRow()}, eodReportRows(agent)...), listingNoneWatchRows(agent)...)
}

func ptrInt64(v int64) *int64 { return &v }

// The BuiltinSchedules condition's reasons.
const (
	builtinSchedulesConditionType = "BuiltinSchedules"
	// builtinSchedulesReasonOverrideUnknown: an override names no built-in schedule and no job in
	// the image's cron roster.
	builtinSchedulesReasonOverrideUnknown = "OverrideUnknown"
	// builtinSchedulesReasonOverrideRefused: an override would unsuspend a run-now-only schedule.
	builtinSchedulesReasonOverrideRefused = "OverrideRefused"
	// builtinSchedulesReasonReplaced: a schedule on a reserved name that the operator didn't
	// render was deleted, to be created again as the built-in.
	builtinSchedulesReasonReplaced = "ReplacedUnownedSchedule"
	// builtinSchedulesReasonForbidden: the operator's role refuses a write the renderer needs,
	// as an operator image ahead of its RBAC (the namespaced Role holds the writes) would see. The
	// rest of the reconcile goes on.
	builtinSchedulesReasonForbidden = "WritesForbidden"
	// builtinSchedulesReasonDestinationNotHonoured: an entry of spec.schedules.destinations, or
	// one of its platforms, is left out of the destinations table
	// (platformagent_schedule_destinations.go).
	builtinSchedulesReasonDestinationNotHonoured = "DestinationNotHonoured"
	// builtinSchedulesReasonWithheld: a pin-gated row's profile is installed but the
	// row isn't rendered (withheldPinGateRows), or a withheld row couldn't be removed
	// (withdrawPinGateRows): the profile couldn't be read or fails a pin, or the
	// PlatformAgent or the operator lacks what the row needs. The message says which.
	builtinSchedulesReasonWithheld = "BuiltinWithheld"
)

// builtinSchedulesConditionReasons are the condition's reasons, for its docs row, most
// serious first: the order builtinSchedulesConditionWithheld ranks them in.
var builtinSchedulesConditionReasons = []string{
	builtinSchedulesReasonForbidden,
	builtinSchedulesReasonReplaced,
	builtinSchedulesReasonWithheld,
	builtinSchedulesReasonOverrideRefused,
	builtinSchedulesReasonOverrideUnknown,
	builtinSchedulesReasonDestinationNotHonoured,
	builtinSchedulesReasonProfilePinNotInForce,
	builtinSchedulesReasonUnattendedWriteNotHonoured,
}

// builtinScheduleRows is the reconciler's table: BuiltinSchedules when a test sets it, the
// shipped table otherwise. Off while the schedule reconciler is off (A2A_AGENT_SCHEDULES=false), so a
// schedule is rendered only where something will run it.
func (r *PlatformAgentReconciler) builtinScheduleRows(agent *agentv1alpha1.PlatformAgent) []builtinSchedule {
	if r.BuiltinSchedules != nil {
		return r.BuiltinSchedules(agent)
	}
	if !AgentSchedulesEnabled() {
		return nil
	}
	return builtinSchedules(agent)
}

// shippedBuiltinRows is every row the table holds, whether or not the schedule reconciler is
// on: BuiltinSchedules' when a test sets it, the shipped table's otherwise. An override, a
// destination or an unattended write entry naming one names something, even while nothing
// renders it.
func (r *PlatformAgentReconciler) shippedBuiltinRows(agent *agentv1alpha1.PlatformAgent) []builtinSchedule {
	if r.BuiltinSchedules != nil {
		return r.BuiltinSchedules(agent)
	}
	return builtinSchedules(agent)
}

// builtinScheduleNames is the table's names.
func builtinScheduleNames(rows []builtinSchedule) []string {
	names := make([]string, 0, len(rows))
	for _, row := range rows {
		names = append(names, row.Name)
	}
	return names
}

// overrideFor is the PlatformAgent's override for a rendered name.
func overrideFor(agent *agentv1alpha1.PlatformAgent, name string) (agentv1alpha1.AgentScheduleOverride, bool) {
	if agent.Spec.Schedules == nil {
		return agentv1alpha1.AgentScheduleOverride{}, false
	}
	for _, o := range agent.Spec.Schedules.Overrides {
		if o.Name == name {
			return o, true
		}
	}
	return agentv1alpha1.AgentScheduleOverride{}, false
}

// builtinSuspendAll is spec.schedules.suspendAll: every built-in no override names is suspended.
func builtinSuspendAll(agent *agentv1alpha1.PlatformAgent) bool {
	return agent.Spec.Schedules != nil && agent.Spec.Schedules.SuspendAll
}

// builtinRunNowSuspended reports a run-now-only built-in that an override suspends: the
// operator then never sets its run-now, so an operator can stop it without a release.
func builtinRunNowSuspended(agent *agentv1alpha1.PlatformAgent, row builtinSchedule) bool {
	o, ok := overrideFor(agent, row.Name)
	return row.RunNowOnly && ok && o.Suspend
}

// ownedBuiltinSchedule reports a schedule carrying the operator's marks for this PlatformAgent:
// its controller is the PlatformAgent, named by kind, and its origin label reads builtin.
func ownedBuiltinSchedule(sched *agentv1alpha1.AgentSchedule, agent *agentv1alpha1.PlatformAgent) bool {
	return metav1.IsControlledBy(sched, agent) && controlledByAPlatformAgent(sched) &&
		sched.Labels[agentv1alpha1.AgentScheduleOriginLabel] == agentv1alpha1.AgentScheduleOriginBuiltin
}

// builtinAppliedSuspendAnnotation records the spec.suspend the operator last wrote on a built-in,
// from an override or the row's default. With no override, a spec.suspend that still equals it
// is the operator's own and follows the row's default, so removing an override, or a release
// changing a row's default, reaches existing schedules. One that differs was set by someone
// directly, which the admission policy allows, and stands.
const builtinAppliedSuspendAnnotation = "kubeagents.x-k8s.io/builtin-applied-suspend"

// builtinStoredReportAnnotation, at builtinStoredReportRequired, says a built-in's runs store
// their report in the report store, so the gateway records a run that completed with none as
// failed, reason no-stored-report (a2a/gateway/scheduled_reports.go, #7966). The operator
// stamps it on every StoredReport row and puts it back if it is edited or removed; the gateway
// honours it on a built-in only and ignores it on a user schedule, so it is not a knob a user
// schedule can set.
const (
	builtinStoredReportAnnotation = "kubeagents.x-k8s.io/stored-report"
	builtinStoredReportRequired   = "required"
)

// builtinTriageTermsAnnotation carries a built-in row's triage terms, as
// builtinTriageTerms.annotation renders them. It is the operator's alone: the builtin admission
// policy refuses anyone else's create carrying it or update adding, changing or removing it,
// on any AgentSchedule. a2a/gateway/triage_requests.go reads it (parseTriageTerms), and
// tests/conformance/fixtures/triage-terms-v1.json holds both sides to one format.
const builtinTriageTermsAnnotation = "kubeagents.x-k8s.io/triage-terms"

// The bounds on a row's triage terms, the gateway's own (parseTriageTerms): a row outside them
// would be refused there, so the table may not ship one.
const (
	builtinTriageTermsVersion   = 1
	builtinTriageRunCapMax      = 10
	builtinTriageEpisodeObjsMax = 50 // a2a/lib TriageRequestsMax
)

var builtinTriageSourceRE = regexp.MustCompile(`^[a-z][a-z0-9-]{0,62}$`)

// builtinTriageTerms are a row's triage terms (builtinSchedule.TriageTerms).
type builtinTriageTerms struct {
	Source            string
	Profile           string
	Tier              string
	RunCap            int
	EpisodeObjectsCap int
}

// annotation is the terms as builtinTriageTermsAnnotation carries them: one JSON object in a
// fixed key order, so the same terms always render the same bytes and the operator's
// byte-for-byte check sees any edit.
func (t builtinTriageTerms) annotation() string {
	b, err := json.Marshal(struct {
		V                 int    `json:"v"`
		Source            string `json:"source"`
		Profile           string `json:"profile"`
		Tier              string `json:"tier"`
		RunCap            int    `json:"runCap"`
		EpisodeObjectsCap int    `json:"episodeObjectsCap"`
	}{builtinTriageTermsVersion, t.Source, t.Profile, t.Tier, t.RunCap, t.EpisodeObjectsCap})
	if err != nil {
		panic(err) // strings and ints only: Marshal can't fail
	}
	return string(b)
}

// problem is why the terms fall outside the gateway's bounds, or "" when they are within them.
func (t builtinTriageTerms) problem() string {
	switch {
	case !builtinTriageSourceRE.MatchString(t.Source):
		return "source is not a source token"
	case len(validation.IsDNS1123Label(t.Profile)) > 0:
		return "profile is not a profile name"
	case t.Tier != agentv1alpha1.AgentProfileTierRead && t.Tier != agentv1alpha1.AgentProfileTierUnattended:
		return "tier is neither read nor unattended"
	case t.RunCap < 1 || t.RunCap > builtinTriageRunCapMax:
		return fmt.Sprintf("runCap %d, want 1 to %d", t.RunCap, builtinTriageRunCapMax)
	case t.EpisodeObjectsCap < 1 || t.EpisodeObjectsCap > builtinTriageEpisodeObjsMax:
		return fmt.Sprintf("episodeObjectsCap %d, want 1 to %d", t.EpisodeObjectsCap, builtinTriageEpisodeObjsMax)
	}
	return ""
}

// builtinOwnedAnnotations lists the annotations setBuiltinAnnotations writes (the applied
// suspend, the stored-report mark and the triage terms), for builtinAnnotationsChanged.
// Add an annotation there and it goes here too: TestTheOwnedAnnotationsAreWhatTheOperatorWrites
// fails otherwise. The onboarding note is put back by updateBuiltinSchedule, outside this list.
var builtinOwnedAnnotations = []string{
	builtinAppliedSuspendAnnotation,
	builtinStoredReportAnnotation,
	builtinTriageTermsAnnotation,
}

// builtinAnnotationsChanged passes an update that changes one of builtinOwnedAnnotations, in
// value or presence. An annotation edit doesn't bump metadata.generation, so without it the
// operator would put the annotation back only on its next unrelated pass; with it, at once,
// also where no admission policy refuses the edit.
func builtinAnnotationsChanged() predicate.Predicate {
	return predicate.Funcs{
		UpdateFunc: func(e event.UpdateEvent) bool {
			if e.ObjectOld == nil || e.ObjectNew == nil {
				return false
			}
			for _, key := range builtinOwnedAnnotations {
				was, wasSet := e.ObjectOld.GetAnnotations()[key]
				is, isSet := e.ObjectNew.GetAnnotations()[key]
				if was != is || wasSet != isSet {
					return true
				}
			}
			return false
		},
		CreateFunc:  func(event.CreateEvent) bool { return false },
		DeleteFunc:  func(event.DeleteEvent) bool { return false },
		GenericFunc: func(event.GenericEvent) bool { return false },
	}
}

// builtinAnnotationsCurrent reports whether sched carries the operator's annotations for row:
// the applied suspend value (nil when it kept a directly set one), the stored-report mark and
// the triage terms.
func builtinAnnotationsCurrent(row builtinSchedule, sched *agentv1alpha1.AgentSchedule, applied *bool) bool {
	if applied != nil && sched.Annotations[builtinAppliedSuspendAnnotation] != strconv.FormatBool(*applied) {
		return false
	}
	v, ok := sched.Annotations[builtinStoredReportAnnotation]
	if row.StoredReport && v != builtinStoredReportRequired || !row.StoredReport && ok {
		return false
	}
	terms, has := sched.Annotations[builtinTriageTermsAnnotation]
	if row.TriageTerms != nil {
		return has && terms == row.TriageTerms.annotation()
	}
	return !has
}

// setBuiltinAnnotations writes the operator's annotations for row onto sched, leaving every
// other annotation (run-now among them) as it is.
func setBuiltinAnnotations(row builtinSchedule, sched *agentv1alpha1.AgentSchedule, applied *bool) {
	if sched.Annotations == nil {
		sched.Annotations = map[string]string{}
	}
	if applied != nil {
		sched.Annotations[builtinAppliedSuspendAnnotation] = strconv.FormatBool(*applied)
	}
	if row.StoredReport {
		sched.Annotations[builtinStoredReportAnnotation] = builtinStoredReportRequired
	} else {
		delete(sched.Annotations, builtinStoredReportAnnotation)
	}
	if row.TriageTerms != nil {
		sched.Annotations[builtinTriageTermsAnnotation] = row.TriageTerms.annotation()
	} else {
		delete(sched.Annotations, builtinTriageTermsAnnotation)
	}
	if len(sched.Annotations) == 0 {
		sched.Annotations = nil
	}
}

// desiredBuiltinSpec is the spec a row renders onto existing (nil on a create), and the suspend
// value the operator applied, for builtinAppliedSuspendAnnotation, or nil when it kept a value
// someone set directly.
func desiredBuiltinSpec(agent *agentv1alpha1.PlatformAgent, row builtinSchedule, existing *agentv1alpha1.AgentSchedule) (agentv1alpha1.AgentScheduleSpec, *bool) {
	spec := *row.Spec.DeepCopy()
	defaultBuiltinSpec(&spec)
	if row.Canary {
		spec.Delivery.Mode = agentv1alpha1.AgentScheduleDeliveryLocal
		if spec.Parameters == nil {
			spec.Parameters = map[string]string{}
		}
		spec.Parameters[builtinDryRunParameter] = "true"
		// A shadow run is never a live finish, whatever its row says.
		delete(spec.Parameters, builtinReportOnlyParameter)
	} else if fleetAuditLiveRow(row) {
		// A live fleet-audit row finishes report-only, and a run that found nothing new posts
		// nothing, as the Hermes job's scheduled finish answers [SILENT] (#11071).
		if spec.Parameters == nil {
			spec.Parameters = map[string]string{}
		}
		spec.Parameters[builtinReportOnlyParameter] = "true"
		spec.Delivery.SilentWhenClean = true
	}
	o, overridden := overrideFor(agent, row.Name)
	switch {
	case row.PinNotInForce:
		// Ahead of an override: only a suspend is taken while the pin is not
		// in force.
		spec.Suspend = true
		if existing != nil && existing.Spec.Suspend && directlySetSuspend(existing) {
			// A suspend someone set directly stands, and still stands once
			// the pin is in force again.
			return spec, nil
		}
	case row.RunNowOnly:
		spec.Suspend = true
	case overridden:
		spec.Suspend = o.Suspend
	case builtinSuspendAll(agent):
		// Ahead of a directly set value: the PlatformAgent says every built-in is off.
		spec.Suspend = true
	case existing != nil && directlySetSuspend(existing):
		// Someone set it directly since the operator last did: it stands.
		spec.Suspend = existing.Spec.Suspend
		return spec, nil
	default:
		spec.Suspend = row.Spec.Suspend
	}
	applied := spec.Suspend
	return spec, &applied
}

// defaultBuiltinSpec fills in what the AgentSchedule CRD defaults, so a
// schedule the API server has defaulted compares equal to its row and isn't
// written again on every pass.
func defaultBuiltinSpec(spec *agentv1alpha1.AgentScheduleSpec) {
	if spec.ConcurrencyPolicy == "" {
		spec.ConcurrencyPolicy = agentv1alpha1.AgentScheduleConcurrencyForbid
	}
	if spec.StartingDeadlineSeconds == nil {
		d := int64(agentScheduleDefaultStartingDeadline / time.Second)
		spec.StartingDeadlineSeconds = &d
	}
	if spec.Delivery.Mode == "" {
		spec.Delivery.Mode = agentv1alpha1.AgentScheduleDeliveryChat
	}
}

// directlySetSuspend is a built-in whose suspend someone set since the
// operator last did: the annotation records what the operator applied, and
// the schedule now says otherwise. A schedule without the annotation (one a
// GitOps tool stripped, say) isn't one: it follows its row and gets the
// annotation back.
func directlySetSuspend(s *agentv1alpha1.AgentSchedule) bool {
	applied, ok := s.Annotations[builtinAppliedSuspendAnnotation]
	return ok && applied != strconv.FormatBool(s.Spec.Suspend)
}

// builtinOverrideProblems is what the condition reports about the overrides: entries naming
// nothing, and entries that would unsuspend a run-now-only one. An entry names something when it
// names a rendered row, a job in the image's cron roster (imageCronJobIDs: the agent pod applies
// it, whether or not schedules are on), or a name in shipped, the built-in table as it renders
// with schedules on: with schedules off or unreadable that entry applies once they are on, so
// it isn't a mistyped name. Any other entry can never apply, and is reported in every state.
func builtinOverrideProblems(agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule, shipped []string) (unknown, refused []string) {
	if agent.Spec.Schedules == nil {
		return nil, nil
	}
	byName := map[string]builtinSchedule{}
	for _, row := range rows {
		byName[row.Name] = row
	}
	for _, o := range agent.Spec.Schedules.Overrides {
		row, ok := byName[o.Name]
		switch {
		case !ok && (imageCronJob(o.Name) || slices.Contains(shipped, o.Name)):
		case !ok:
			unknown = append(unknown, o.Name)
		case ok && row.RunNowOnly && !o.Suspend:
			refused = append(refused, o.Name)
		}
	}
	return unknown, refused
}

// builtinSchedulesTerminatingRequeue is how soon a pass looks again at a replaced squatter whose
// deletion is held (a finalizer someone else owns): slower than builtinSchedulesPendingRequeue,
// which follows a deletion this pass issued.
const builtinSchedulesTerminatingRequeue = time.Minute

// reconcileBuiltinSchedules renders the built-in table into the PlatformAgent's namespace. Each
// row's schedule is created, or brought back to what the row says (labels, controller reference
// and spec) when it drifted. A schedule on a row's name that the operator didn't render is
// deleted, with an Event, and created again on a later pass once it is gone. A schedule the
// operator rendered whose row is gone (or every row, with schedules off) is deleted. Nothing
// else is touched. It reads and writes no schedule when the CRD is missing or the role can't read
// schedules (schedulesUnreadable): the condition then carries only what the PlatformAgent's own
// spec shows, an override naming nothing, a destination not honoured, an unattended write
// entry not honoured and a repository of one that does not resolve. Each row's spec.writes is what spec.schedules.unattendedWrites gives it at
// this pass (unattendedWritesOfThisPass). Each row on a profile whose admission policy is
// expected and not in force renders suspended (rowsWithProfilePins), and the condition says so,
// as it does when the broker step read the helpers profile's policy not in force. It returns the BuiltinSchedules condition to write (nil: none),
// and how soon to look again (zero: no need).
func (r *PlatformAgentReconciler) reconcileBuiltinSchedules(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (condition *metav1.Condition, requeue time.Duration, err error) {
	shippedRows := r.shippedBuiltinRows(agent)
	shipped := builtinScheduleNames(shippedRows)
	// What the destinations table leaves out, by the PlatformAgent's own spec: reported in
	// every state, as an override naming nothing is.
	_, destinations := scheduleDestinations(agent, shippedRows)
	// What spec.schedules.unattendedWrites gives each row at this pass, and what it leaves out.
	// The operator's record of the list is kept at each pass, also with schedules unreadable.
	writes, unattended, requeue, err := r.unattendedWritesOfThisPass(ctx, agent, shippedRows)
	if err != nil {
		return nil, 0, err
	}
	// The broker step's reading of the helpers pin, while spec.deployment.env
	// names a helper route switch.
	pins := profilePinProblems{}.helpersRoutes(agent, helpersPinReadFrom(ctx))
	if r.schedulesUnreadable {
		return unattended.onto(agent, pins.onto(agent, builtinSchedulesCondition(agent, nil, nil, nil, shipped, destinations))), minPositive(requeue, pins.requeue()), nil
	}
	log := logf.FromContext(ctx)
	var replaced, forbidden []string
	// refused records a write that was refused with a 403 (the role, an admission policy, a
	// quota), naming the verb and the API's reason, and skips it so the rest of the
	// PlatformAgent's reconcile goes on.
	refused := func(verb, name string, err error) bool {
		if !apierrors.IsForbidden(err) {
			return false
		}
		log.Info("a built-in schedule write was refused; skipped", "verb", verb, "schedule", name, "err", err)
		forbidden = append(forbidden, builtinRefusedWriteEntry(verb, name, err))
		return true
	}
	soon := func(d time.Duration) {
		if requeue == 0 || d < requeue {
			requeue = d
		}
	}
	gated, withheld := r.withheldPinGateRows(ctx, agent, r.builtinScheduleRows(agent))
	// A withheld pin-gated row is deleted first, before any schedule read or write here
	// can fail the pass and leave it in place (withdrawPinGateRows, at the top of
	// Reconcile, has already tried).
	withdrawn, conflicted, err := r.deleteWithheldPinGateRows(ctx, agent, gated, refused)
	if err != nil {
		return nil, 0, err
	}
	if conflicted {
		// The schedule was replaced since the read; the next pass judges the new one.
		soon(builtinSchedulesPendingRequeue)
	}
	rows, err := r.installedProfileRows(ctx, agent, gated)
	if err != nil {
		return nil, 0, err
	}
	rows = rowsWithUnattendedWrites(rows, writes)
	// Each row on a profile whose pin is expected and not in force renders
	// suspended.
	rows, schedulePins := r.rowsWithProfilePins(ctx, agent, rows)
	pins.recheck = schedulePins.recheck
	pins.parts = append(pins.parts, schedulePins.parts...)
	requeue = minPositive(requeue, pins.requeue())
	want := map[string]builtinSchedule{}
	for _, row := range rows {
		want[row.Name] = row
	}

	var list agentv1alpha1.AgentScheduleList
	if err := r.List(ctx, &list, client.InNamespace(agent.Namespace)); err != nil {
		return nil, 0, fmt.Errorf("list agent schedules: %w", err)
	}
	have := map[string]*agentv1alpha1.AgentSchedule{}
	for i := range list.Items {
		sched := &list.Items[i]
		row, reserved := want[sched.Name]
		owned := ownedBuiltinSchedule(sched, agent)
		switch {
		case reserved && !owned:
			// A squatter on a reserved name: replaced, never adopted.
			replaced = append(replaced, sched.Name)
			if sched.DeletionTimestamp != nil {
				// Already going; something else holds it.
				soon(builtinSchedulesTerminatingRequeue)
				continue
			}
			if err := r.Delete(ctx, sched); err != nil && !apierrors.IsNotFound(err) {
				if refused("delete", sched.Name, err) {
					continue
				}
				return nil, 0, fmt.Errorf("delete the unowned schedule on reserved name %s: %w", sched.Name, err)
			}
			log.Info("deleted a schedule on a reserved built-in name that the operator didn't render; it is created again as the built-in", "schedule", sched.Name)
			if r.Recorder != nil {
				r.Recorder.Eventf(agent, corev1.EventTypeWarning, builtinSchedulesReasonReplaced,
					"deleted AgentSchedule %s, which sat on a reserved built-in name without the operator's marks; it is created again as the built-in", sched.Name)
			}
			soon(builtinSchedulesPendingRequeue)
		case reserved:
			have[sched.Name] = sched
			if err := r.updateBuiltinSchedule(ctx, agent, row, sched); err != nil {
				switch {
				case apierrors.IsConflict(err):
					// The schedule reconciler wrote its status since the cache read.
					soon(builtinSchedulesPendingRequeue)
				case refused("update", sched.Name, err):
				default:
					return nil, 0, err
				}
			}
		case owned && sched.DeletionTimestamp == nil && !withdrawn[sched.Name]:
			// Rendered by the operator, and no longer in the table. A withheld row is
			// deleteWithheldPinGateRows' alone: it already tried, with a UID precondition,
			// and a second delete here would send one without it and repeat a refusal.
			if err := r.Delete(ctx, sched); err != nil && !apierrors.IsNotFound(err) {
				if refused("delete", sched.Name, err) {
					continue
				}
				return nil, 0, fmt.Errorf("delete the retired built-in schedule %s: %w", sched.Name, err)
			}
			log.Info("deleted a built-in schedule no longer rendered", "schedule", sched.Name)
		}
	}
	for _, row := range rows {
		if _, ok := have[row.Name]; ok || slices.Contains(replaced, row.Name) {
			continue
		}
		if err := r.createBuiltinSchedule(ctx, agent, row); err != nil {
			switch {
			case apierrors.IsAlreadyExists(err):
				soon(builtinSchedulesPendingRequeue)
			case refused("create", row.Name, err):
			default:
				return nil, 0, err
			}
		}
	}
	return unattended.onto(agent, pins.onto(agent, builtinSchedulesConditionWithheld(agent, rows, replaced, forbidden, shipped, destinations, withheld))), requeue, nil
}

// deleteWithheldPinGateRows deletes the operator's own schedule for each PinGate
// row of the table that kept doesn't hold, ahead of every other read and write the renderer
// makes. A delete refused with a 403 goes to refused and the pass goes on; one that fails its
// UID precondition (the schedule was replaced since the read) is reported as conflicted, for
// a requeue soon; any other failure is returned. withdrawn names every such row, whatever
// became of its delete, so the renderer's own retired-row delete leaves it alone.
func (r *PlatformAgentReconciler) deleteWithheldPinGateRows(ctx context.Context, agent *agentv1alpha1.PlatformAgent, kept []builtinSchedule, refused func(verb, name string, err error) bool) (withdrawn map[string]bool, conflicted bool, err error) {
	withdrawn = map[string]bool{}
	for _, row := range r.builtinScheduleRows(agent) {
		if !row.PinGate || slices.ContainsFunc(kept, func(k builtinSchedule) bool { return k.Name == row.Name }) {
			continue
		}
		withdrawn[row.Name] = true
		var sched agentv1alpha1.AgentSchedule
		if err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: row.Name}, &sched); err != nil {
			if apierrors.IsNotFound(err) {
				continue
			}
			return withdrawn, conflicted, fmt.Errorf("read the withheld built-in schedule %s: %w", row.Name, err)
		}
		if !ownedBuiltinSchedule(&sched, agent) || sched.DeletionTimestamp != nil {
			continue
		}
		if err := r.Delete(ctx, &sched, client.Preconditions{UID: &sched.UID}); err != nil && !apierrors.IsNotFound(err) {
			if refused("delete", row.Name, err) {
				continue
			}
			if apierrors.IsConflict(err) {
				logf.FromContext(ctx).Info("a withheld built-in schedule was replaced since it was read; looking again soon", "schedule", row.Name)
				conflicted = true
				continue
			}
			return withdrawn, conflicted, fmt.Errorf("delete the withheld built-in schedule %s: %w", row.Name, err)
		}
		logf.FromContext(ctx).Info("deleted a built-in schedule that is withheld this pass", "schedule", row.Name)
	}
	return withdrawn, conflicted, nil
}

// builtinRefusedWritePrefix opens the condition's entry for a write refused with a 403:
// "<verb> <name> (". The renderer writes it (builtinRefusedWriteEntry) and
// pinGateConditionCovers matches it, so the two can't drift apart.
func builtinRefusedWritePrefix(verb, name string) string {
	return verb + " " + name + " ("
}

// builtinRefusedWriteEntry is the condition's entry for a write refused with a 403.
func builtinRefusedWriteEntry(verb, name string, err error) string {
	return builtinRefusedWritePrefix(verb, name) + fmt.Sprintf("%v)", err)
}

func (r *PlatformAgentReconciler) createBuiltinSchedule(ctx context.Context, agent *agentv1alpha1.PlatformAgent, row builtinSchedule) error {
	sched := &agentv1alpha1.AgentSchedule{ObjectMeta: metav1.ObjectMeta{Name: row.Name, Namespace: agent.Namespace}}
	sched.Labels = map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginBuiltin}
	spec, applied := desiredBuiltinSpec(agent, row, nil)
	sched.Spec = spec
	setBuiltinAnnotations(row, sched, applied)
	runNow, note := onboardingRunNow(agent, row, nil, r.builtinNow())
	if runNow {
		setOnboardingRunNow(sched)
		// The run-now is set, so the next pass's note is the one it reads.
		_, note = onboardingRunNow(agent, row, sched, r.builtinNow())
	}
	setOnboardingNote(sched, note)
	if err := controllerutil.SetControllerReference(agent, sched, r.Scheme); err != nil {
		return fmt.Errorf("controller reference on built-in schedule %s: %w", row.Name, err)
	}
	if err := r.Create(ctx, sched); err != nil {
		return fmt.Errorf("create built-in schedule %s: %w", row.Name, err)
	}
	logf.FromContext(ctx).Info("created a built-in schedule", "schedule", row.Name)
	return nil
}

// updateBuiltinSchedule brings an owned built-in back to its row. Annotations other than
// builtinAppliedSuspendAnnotation, builtinStoredReportAnnotation and builtinTriageTermsAnnotation
// (run-now among them) and
// labels other than the origin label are left as they are, except the onboarding first-boot
// run-now, which it sets once, and the onboarding note (onboardingRunNow).
func (r *PlatformAgentReconciler) updateBuiltinSchedule(ctx context.Context, agent *agentv1alpha1.PlatformAgent, row builtinSchedule, sched *agentv1alpha1.AgentSchedule) error {
	spec, applied := desiredBuiltinSpec(agent, row, sched)
	runNow, note := onboardingRunNow(agent, row, sched, r.builtinNow())
	if runNow {
		// The run-now about to be set is what the note describes.
		after := sched.DeepCopy()
		setOnboardingRunNow(after)
		_, note = onboardingRunNow(agent, row, after, r.builtinNow())
	}
	_, hasNote := sched.Annotations[onboardingNoteAnnotation]
	noteCurrent := sched.Annotations[onboardingNoteAnnotation] == note && (note != "" || !hasNote)
	if equality.Semantic.DeepEqual(sched.Spec, spec) && builtinAnnotationsCurrent(row, sched, applied) && !runNow && noteCurrent {
		return nil
	}
	sched.Spec = spec
	setBuiltinAnnotations(row, sched, applied)
	if runNow {
		setOnboardingRunNow(sched)
	}
	setOnboardingNote(sched, note)
	if err := r.Update(ctx, sched); err != nil {
		return fmt.Errorf("update built-in schedule %s: %w", row.Name, err)
	}
	logf.FromContext(ctx).Info("brought a built-in schedule back to its row", "schedule", row.Name)
	return nil
}

// builtinSchedulesCondition is the BuiltinSchedules condition while something needs saying, and
// nil otherwise. The reason is the most serious that holds: a refused write, a squatter
// replaced, a pinned row withheld, an override refused, an override naming nothing, a
// destination not honoured. The message lists all of them. shipped is
// builtinOverrideProblems's, and destinations is scheduleDestinations'. The caller adds what
// spec.schedules.unattendedWrites leaves out (unattendedWriteProblems.onto), the least
// serious reason.
func builtinSchedulesCondition(agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule, replaced, forbidden, shipped []string, destinations scheduleDestinationProblems) *metav1.Condition {
	return builtinSchedulesConditionWithheld(agent, rows, replaced, forbidden, shipped, destinations, nil)
}

// builtinSchedulesConditionWithheld is builtinSchedulesCondition with withheldPinGateRows'
// reasons, ranked after a squatter replaced (builtinSchedulesConditionReasons' order).
func builtinSchedulesConditionWithheld(agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule, replaced, forbidden, shipped []string, destinations scheduleDestinationProblems, withheld []string) *metav1.Condition {
	unknown, refused := builtinOverrideProblems(agent, rows, shipped)
	var reason string
	var parts []string
	note := func(r, part string) {
		if reason == "" {
			reason = r
		}
		parts = append(parts, part)
	}
	if len(forbidden) > 0 {
		note(builtinSchedulesReasonForbidden, "a built-in schedule write was refused: "+strings.Join(forbidden, "; ")+". If RBAC refused it, apply the chart's RBAC: the writes are on the operator's namespaced Role in the install namespace")
	}
	if len(replaced) > 0 {
		note(builtinSchedulesReasonReplaced, "replacing the unowned schedule on reserved name(s) "+strings.Join(replaced, ", "))
	}
	if len(withheld) > 0 {
		note(builtinSchedulesReasonWithheld, strings.Join(withheld, "; "))
	}
	if len(refused) > 0 {
		note(builtinSchedulesReasonOverrideRefused, "refused suspend: false for run-now-only schedule(s) "+strings.Join(refused, ", ")+", which would put them on their nominal cron")
	}
	if len(unknown) > 0 {
		note(builtinSchedulesReasonOverrideUnknown, "override(s) naming no built-in schedule and no job in the Platform Agent's cron roster: "+strings.Join(unknown, ", "))
	}
	if destinations.any() {
		note(builtinSchedulesReasonDestinationNotHonoured, destinations.message())
	}
	if reason == "" {
		return nil
	}
	return &metav1.Condition{
		Type:               builtinSchedulesConditionType,
		Status:             metav1.ConditionFalse,
		Reason:             reason,
		Message:            strings.Join(parts, "; "),
		ObservedGeneration: agent.Generation,
	}
}

// builtinSchedulesConditionCurrent reports whether the agent already carries want (nil: none).
func builtinSchedulesConditionCurrent(agent *agentv1alpha1.PlatformAgent, want *metav1.Condition) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, builtinSchedulesConditionType)
	if want == nil {
		return existing == nil
	}
	return existing != nil && existing.Status == want.Status && existing.Reason == want.Reason &&
		existing.Message == want.Message && existing.ObservedGeneration == want.ObservedGeneration
}

// setBuiltinSchedulesCondition writes want, or removes the condition for nil.
func setBuiltinSchedulesCondition(agent *agentv1alpha1.PlatformAgent, want *metav1.Condition, now metav1.Time) {
	if want == nil {
		meta.RemoveStatusCondition(&agent.Status.Conditions, builtinSchedulesConditionType)
		return
	}
	condition := *want
	condition.LastTransitionTime = now
	meta.SetStatusCondition(&agent.Status.Conditions, condition)
}

// builtinSchedulesPendingRequeue is how soon the pass after a replaced schedule's deletion comes.
const builtinSchedulesPendingRequeue = 5 * time.Second

// installedProfileRows is rows less each row whose profile isn't installed in the agent's
// namespace: a built-in renders only where the AgentProfile it runs on exists, so an install
// that doesn't enable that profile (the fleet-audit profile is off by default) gets no schedule
// at all, and one that turns the profile off has the schedule removed with it (a row that leaves
// the table is deleted). A role that can't read AgentProfiles reads as none installed; any other
// read error is an error, and nothing is written.
func (r *PlatformAgentReconciler) installedProfileRows(ctx context.Context, agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule) ([]builtinSchedule, error) {
	if len(rows) == 0 || r.agentProfilesUnreadable {
		// A role that can't read AgentProfiles: the controller skipped that watch, and a cached
		// read would start an informer that never syncs and stall the reconcile. Nothing would
		// run the schedule anyway, since no profile workers render either.
		return nil, nil
	}
	var kept []builtinSchedule
	present := map[string]bool{}
	for _, row := range rows {
		name := row.Spec.ProfileRef.Name
		ok, seen := present[name]
		if !seen {
			var profile agentv1alpha1.AgentProfile
			err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: name}, &profile)
			switch {
			case err == nil:
				ok = profile.DeletionTimestamp == nil
			case apierrors.IsNotFound(err), apierrors.IsForbidden(err), meta.IsNoMatchError(err):
				// Forbidden, or no AgentProfile CRD: no profile workers
				// render either, so nothing would run the schedule.
				ok = false
			default:
				return nil, fmt.Errorf("read AgentProfile %s for built-in schedule %s: %w", name, row.Name, err)
			}
			present[name] = ok
		}
		if ok {
			kept = append(kept, row)
		}
	}
	return kept, nil
}
