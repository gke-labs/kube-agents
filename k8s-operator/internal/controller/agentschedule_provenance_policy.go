package controller

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"time"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The marks the one-time import of Hermes cron jobs (internal/cronmigrate)
// puts on each schedule it creates, and that the provenance policy keeps to
// the operator: the label, with this value, and the job's Hermes id.
const (
	MigratedFromLabel       = "kubeagents.x-k8s.io/migrated-from"
	MigratedFromHermesCron  = "hermes-cron"
	MigratedJobIDAnnotation = "kubeagents.x-k8s.io/migrated-job-id"
)

// The import's annotations for a job that waits for a person: one paused in
// Hermes, or one whose schedule was read in a time zone other than UTC (held
// until spec.timeZone names that zone, #10035). Neither runs until adopted
// (migratedWaitsForAdoption), whatever its spec.suspend says, except that the
// time-zone hold lifts with no adoption once spec.timeZone matches its
// annotation and no other hold applies. The import also records, without a
// wait, a delivery the CRD can't carry yet (its value is the original target;
// the job posts to the home channel when that was one of its targets, else
// runs store-only, #10780), and for a store-only job why (its code), the
// sha256 of its original Hermes record, and where that record is kept (a
// Secret name and key, set only once it is stored). The provenance policy
// lets only the operator set all of these, on create, and nobody change them:
// a later release delivers to the target in the record a schedule names, so
// moving the name would move the reports.
const (
	MigratedPausedAnnotation         = "kubeagents.x-k8s.io/migrated-paused"
	MigratedTimezoneAnnotation       = "kubeagents.x-k8s.io/migrated-timezone"
	MigratedDeliverAnnotation        = "kubeagents.x-k8s.io/migrated-deliver"
	MigratedStoreOnlyAnnotation      = "kubeagents.x-k8s.io/migrated-store-only"
	MigratedOriginalAnnotation       = "kubeagents.x-k8s.io/migrated-original"
	MigratedOriginalSHA256Annotation = "kubeagents.x-k8s.io/migrated-original-sha256"
)

// MigratedNonUTCReason is the one-line reason a migrated job whose Hermes
// time zone isn't UTC waits, for wherever it is shown.
const MigratedNonUTCReason = "its Hermes time zone isn't UTC; adopt it to run it"

// migratedPausedReason is the same for a job paused in Hermes.
const migratedPausedReason = "it was paused in Hermes; adopt it to run it"

// scheduleTriggerOriginMigrated is the trigger origin an admitted migrated
// schedule is submitted under: a2a/lib.TriggerOriginMigrated, added by the
// gateway's half of #9880 (a separate change), which mints it as a trigger at
// the profile's unattended tier with no run claims, report stream or script,
// and admits it only for a schedule that carries both marks, names no
// creator, reads Accepted=True, and whose PlatformAgent reads
// ProvenancePolicy=True. A gateway without that origin refuses each run.
const scheduleTriggerOriginMigrated = "migrated"

// MigratedStoreOnlyUncarriedDelivery is the store-only code of a job whose
// delivery target a schedule can't post to yet (#10780): it runs, keeping
// each run's report, and a later release carries the target over.
const MigratedStoreOnlyUncarriedDelivery = "uncarried-delivery"

// migratedStoreOnlyRunnable is every store-only code whose schedule may run.
// Default deny: any other code, an unknown one or one a later release adds
// included, is a record kept from Hermes cron that never runs
// (MigratedKeptOnlyReason), whatever spec.suspend says and whoever adopts it:
// a confirm that brings one back makes a new schedule from its kept record.
var migratedStoreOnlyRunnable = map[string]bool{MigratedStoreOnlyUncarriedDelivery: true}

// MigratedStoreOnlyRuns is whether a store-only schedule with code runs
// (migratedStoreOnlyRunnable): false for every kept-only record.
func MigratedStoreOnlyRuns(code string) bool { return migratedStoreOnlyRunnable[code] }

// MigratedKeptOnlyReason starts the reason a kept-only record never runs.
const MigratedKeptOnlyReason = "it was kept from Hermes cron and never runs"

// migratedKeptOnlyCauses is why a kept-only record was kept rather than
// imported to run, by its store-only code, for its reason; %s is its
// spec.profileRef.name. A code with no entry gets the reason alone.
var migratedKeptOnlyCauses = map[string]string{
	"unlisted-profile": "its profile %s is not an AgentProfile a user schedule may name",
}

// provenancePolicyEnforcementLag is how long after the provenance policy and
// its binding are created that a schedule must have been created to count as
// created under them: the API server starts enforcing a new policy a moment
// after it's stored, so a schedule created just after could have slipped by.
const provenancePolicyEnforcementLag = time.Minute

// agentScheduleProvenancePolicyName is the admission policy, and its binding,
// that keep a migrated AgentSchedule's origin marks and spec to the operator
// (config/admission/agentschedule-provenance-policy.yaml).
const agentScheduleProvenancePolicyName = "kube-agents-agentschedule-provenance"

// The PlatformAgent condition that says whether that policy holds, which the
// unattended tier of a migrated schedule, and the Hermes cron retirement's
// yield list, rest on.
const (
	platformAgentConditionProvenancePolicy = "ProvenancePolicy"
	provenancePolicyReasonInPlace          = "ProvenancePolicyInPlace"
	provenancePolicyReasonMissing          = "ProvenancePolicyMissing"
)

// provenancePolicyOperatorVariable is the one variable that names an
// identity: the operator, as the API server reports its username.
const provenancePolicyOperatorVariable = "isOperator"

// agentScheduleProvenancePolicyVariables are the policy's variables, name and
// expression, as the source file spells them; isOperator is checked against
// this operator's own username instead (provenancePolicyIsOperator).
var agentScheduleProvenancePolicyVariables = [][2]string{
	{"newLabels", "has(object.metadata.labels) ? object.metadata.labels : {}"},
	{"oldLabels", "request.operation == 'UPDATE' && has(oldObject.metadata.labels) ? oldObject.metadata.labels : {}"},
	{"newAnnotations", "has(object.metadata.annotations) ? object.metadata.annotations : {}"},
	{"oldAnnotations", "request.operation == 'UPDATE' && has(oldObject.metadata.annotations) ? oldObject.metadata.annotations : {}"},
	{"fromLabel", "'" + MigratedFromLabel + "'"},
	{"jobAnnotation", "'" + MigratedJobIDAnnotation + "'"},
	{"importAnnotations", "['" + MigratedPausedAnnotation + "', '" + MigratedTimezoneAnnotation + "', '" + MigratedDeliverAnnotation + "', '" +
		MigratedStoreOnlyAnnotation + "', '" + MigratedOriginalAnnotation + "', '" + MigratedOriginalSHA256Annotation + "']"},
	{"creatorAnnotations", "['" + agentv1alpha1.AgentScheduleCreatedByBackendAnnotation + "', '" + agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation + "', '" + agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation + "']"},
	{"marked", "variables.fromLabel in variables.newLabels || variables.jobAnnotation in variables.newAnnotations"},
	{"wasMarked", "variables.fromLabel in variables.oldLabels || variables.jobAnnotation in variables.oldAnnotations"},
	{"specChanged", "request.operation == 'UPDATE' && !(object.spec.all(k, k == 'suspend' || (k in oldObject.spec && object.spec[k] == oldObject.spec[k])) && oldObject.spec.all(k, k == 'suspend' || k in object.spec))"},
	{provenancePolicyOperatorVariable, ""},
}

// agentScheduleProvenancePolicyValidations are the policy's six rules, as
// the source file spells them.
var agentScheduleProvenancePolicyValidations = []string{
	"request.operation != 'CREATE' || !variables.marked || variables.isOperator",
	"request.operation != 'UPDATE' || ((variables.fromLabel in variables.newLabels) == (variables.fromLabel in variables.oldLabels) && " +
		"(!(variables.fromLabel in variables.newLabels) || variables.newLabels[variables.fromLabel] == variables.oldLabels[variables.fromLabel]) && " +
		"(variables.jobAnnotation in variables.newAnnotations) == (variables.jobAnnotation in variables.oldAnnotations) && " +
		"(!(variables.jobAnnotation in variables.newAnnotations) || variables.newAnnotations[variables.jobAnnotation] == variables.oldAnnotations[variables.jobAnnotation]))",
	"request.operation != 'UPDATE' || !variables.wasMarked || variables.isOperator || !variables.specChanged",
	"request.operation != 'UPDATE' || !variables.wasMarked || variables.isOperator || 'system:masters' in request.userInfo.groups || " +
		"!('kubeagents.x-k8s.io/run-now' in variables.newAnnotations) || ('kubeagents.x-k8s.io/run-now' in variables.oldAnnotations && " +
		"variables.newAnnotations['kubeagents.x-k8s.io/run-now'] == variables.oldAnnotations['kubeagents.x-k8s.io/run-now'])",
	"request.operation == 'CREATE' ? (variables.isOperator || !variables.importAnnotations.exists(k, k in variables.newAnnotations)) : " +
		"variables.importAnnotations.all(k, (k in variables.newAnnotations) == (k in variables.oldAnnotations) && " +
		"(!(k in variables.newAnnotations) || variables.newAnnotations[k] == variables.oldAnnotations[k]))",
	"request.operation != 'UPDATE' || !variables.wasMarked || variables.isOperator || " +
		"variables.creatorAnnotations.all(k, (k in variables.newAnnotations) == (k in variables.oldAnnotations) && " +
		"(!(k in variables.newAnnotations) || variables.newAnnotations[k] == variables.oldAnnotations[k]))",
}

// provenancePolicyIsOperator is the shipped isOperator expression for an
// operator running as username, with whitespace runs folded (normalizeCEL),
// as every other variable is compared. Whitespace is folded, never removed:
// removing it would also remove it inside the username literal, so a stored
// expression naming a different string could compare equal.
func provenancePolicyIsOperator(username string) string {
	return normalizeCEL("request.userInfo.username in [ '" + username + "']")
}

// provenancePolicyInForce is the provenance policy as read: its uid, empty
// when it isn't in place, and when it came into force, the later of its and
// its binding's creation.
type provenancePolicyInForce struct {
	uid   types.UID
	since time.Time
}

// provenancePolicyInPlace reports, for a schedule in namespace, whether the
// provenance admission policy and its binding hold in the cluster as shipped,
// and if not, why. A creatorless schedule carrying the migration's marks runs
// at its profile's unattended tier, and retiring Hermes cron stops a job's
// Hermes copy once a schedule carries its marks; both trust the marks only
// because this policy keeps them to the operator. So every reconcile reads
// both objects (uncached, by name: the operator holds get on these two names
// alone) and checks that the policy fails closed, matches every create and
// update of an AgentSchedule in namespace, names exactly this operator, and
// carries exactly the shipped variables and rules, and that its binding
// names it, denies, and narrows it to no subset of schedules. In place, it
// returns the policy's uid and when it came into force; otherwise no uid and
// why. Gone (NotFound), unreadable for want of the grant (Forbidden), or
// loosened is not in place. Any other read error says nothing either way and
// comes back as err, for a requeue.
func provenancePolicyInPlace(ctx context.Context, reader client.Reader, self func(context.Context) (string, error), namespace string) (provenancePolicyInForce, string, error) {
	if reader == nil {
		return provenancePolicyInForce{}, "the operator has no reader for the AgentSchedule provenance admission policy", nil
	}
	var policy admissionregistrationv1.ValidatingAdmissionPolicy
	if err := reader.Get(ctx, types.NamespacedName{Name: agentScheduleProvenancePolicyName}, &policy); err != nil {
		return provenancePolicyReadFailure("ValidatingAdmissionPolicy", err)
	}
	var binding admissionregistrationv1.ValidatingAdmissionPolicyBinding
	if err := reader.Get(ctx, types.NamespacedName{Name: agentScheduleProvenancePolicyName}, &binding); err != nil {
		return provenancePolicyReadFailure("ValidatingAdmissionPolicyBinding", err)
	}
	operator, err := self(ctx)
	if err != nil {
		return provenancePolicyInForce{}, "", fmt.Errorf("ask the API server who the operator is: %w", err)
	}
	if why := provenancePolicyLoosened(&policy, &binding, operator, namespace); why != "" {
		return provenancePolicyInForce{}, "the AgentSchedule provenance admission policy is not as shipped: " + why, nil
	}
	if policy.UID == "" {
		return provenancePolicyInForce{}, "the AgentSchedule provenance admission policy has no uid", nil
	}
	since := policy.CreationTimestamp.Time
	if binding.CreationTimestamp.After(since) {
		since = binding.CreationTimestamp.Time
	}
	return provenancePolicyInForce{uid: policy.UID, since: since}, "", nil
}

// migratedSchedule is whether sched is one the Hermes cron import made: no
// creator, the migrated-from label with the import's value, and a job id.
// One with a creator is that creator's; one with a mark missing or another
// value is no one's, as any creatorless schedule is.
func migratedSchedule(sched *agentv1alpha1.AgentSchedule) bool {
	return !hasUserScheduleCreator(sched) &&
		sched.Labels[MigratedFromLabel] == MigratedFromHermesCron &&
		sched.Annotations[MigratedJobIDAnnotation] != ""
}

// MigratedWaitsForAdoption is migratedWaitsForAdoption, for the import to
// check a record it means never to run against the reconciler it ships with
// (cronmigrate's apply guard, #9880 PR 2).
func MigratedWaitsForAdoption(sched *agentv1alpha1.AgentSchedule) string {
	return migratedWaitsForAdoption(sched)
}

// migratedWaitsForAdoption is why migrated schedule sched runs only once a
// person adopts it, or "". The time-zone hold is the exception: it lifts
// with no adoption once spec.timeZone matches the migrated-timezone
// annotation, which only the operator can set on a migrated schedule, and
// then the paused hold still applies. The import creates such a job suspended, but
// anyone who may write the schedule may change spec.suspend (the
// provenance policy lets that through), and resuming a job its owner paused,
// or one that would fire at another hour, must not run it at the profile's
// unattended tier: so admission keys on the import's annotations, not on
// spec.suspend.
func migratedWaitsForAdoption(sched *agentv1alpha1.AgentSchedule) string {
	if code, ok := sched.Annotations[MigratedStoreOnlyAnnotation]; ok && !MigratedStoreOnlyRuns(code) {
		// A record kept from Hermes cron, never run: no adoption lifts it
		// (migratedStoreOnlyRunnable). The annotation is the operator's,
		// set on create and immutable (the provenance policy's rule 5).
		if cause, ok := migratedKeptOnlyCauses[code]; ok {
			return MigratedKeptOnlyReason + ": " + fmt.Sprintf(cause, sched.Spec.ProfileRef.Name)
		}
		return MigratedKeptOnlyReason
	}
	switch {
	case sched.Annotations[MigratedTimezoneAnnotation] != "" && sched.Spec.TimeZone != sched.Annotations[MigratedTimezoneAnnotation]:
		// Held until spec.timeZone reads the schedule in its Hermes time
		// zone. The annotation can't change after create, so a release that
		// predates spec.timeZone, or a rollback that prunes it, still holds
		// the job rather than firing it in UTC; #5625's yield gate reads
		// this same predicate (hermesCronMigratedJobs' zoned set, marked
		// only after hermesCronTimeZoneSince), so the Hermes copy stands
		// down only once it fires.
		return MigratedNonUTCReason
	case sched.Annotations[MigratedPausedAnnotation] != "":
		return migratedPausedReason
	}
	return ""
}

// migratedUnder is whether migrated schedule sched was created while p was in
// force, so its marks passed the policy and are the operator's. The policy
// checks writes, not what is already stored: a schedule marked before it was
// installed, or before its current copy, keeps marks anyone could have set.
// A policy loosened and restored in place keeps its uid and creation time,
// so marks set in between pass this: only a principal who may write
// admission policies can open that window, and one who can could act as the
// operator outright (the creator policy's provenance has the same bound).
func migratedUnder(sched *agentv1alpha1.AgentSchedule, p provenancePolicyInForce) bool {
	return p.uid != "" && sched.CreationTimestamp.Time.After(p.since.Add(provenancePolicyEnforcementLag))
}

// provenancePolicyLoosened is why policy and binding don't hold a migrated
// schedule's marks as shipped for a schedule in namespace, or "".
func provenancePolicyLoosened(policy *admissionregistrationv1.ValidatingAdmissionPolicy, binding *admissionregistrationv1.ValidatingAdmissionPolicyBinding, operator, namespace string) string {
	ps := policy.Spec
	switch {
	case ps.FailurePolicy == nil || *ps.FailurePolicy != admissionregistrationv1.Fail:
		return "its failurePolicy is not Fail"
	case !creatorPolicyMatchesEverySchedule(ps.MatchConstraints, namespace):
		return "it doesn't match every create and update of an AgentSchedule in namespace " + namespace
	case len(ps.MatchConditions) != 0:
		return fmt.Sprintf("it has %d match conditions, and ships with none", len(ps.MatchConditions))
	case len(ps.Variables) != len(agentScheduleProvenancePolicyVariables):
		return "its variables differ"
	case len(ps.Validations) != len(agentScheduleProvenancePolicyValidations):
		return "its rules differ"
	case ps.AuditAnnotations != nil:
		return "it carries audit annotations it doesn't ship with"
	case ps.ParamKind != nil:
		return "it takes a param it doesn't ship with"
	}
	for i, v := range ps.Variables {
		want := agentScheduleProvenancePolicyVariables[i]
		if v.Name != want[0] {
			return fmt.Sprintf("its variable %d is %q, not %q", i+1, v.Name, want[0])
		}
		if v.Name == provenancePolicyOperatorVariable {
			if normalizeCEL(strings.ReplaceAll(v.Expression, "[", "[ ")) != provenancePolicyIsOperator(operator) {
				return "it names an operator other than this one (" + operator + ")"
			}
			continue
		}
		if normalizeCEL(v.Expression) != normalizeCEL(want[1]) {
			return fmt.Sprintf("its variable %q differs", v.Name)
		}
	}
	for i, v := range ps.Validations {
		if normalizeCEL(v.Expression) != normalizeCEL(agentScheduleProvenancePolicyValidations[i]) {
			return fmt.Sprintf("its rule %d differs", i+1)
		}
	}
	bs := binding.Spec
	switch {
	case bs.PolicyName != agentScheduleProvenancePolicyName:
		return fmt.Sprintf("its binding names policy %q", bs.PolicyName)
	case !slices.Contains(bs.ValidationActions, admissionregistrationv1.Deny):
		return "its binding does not deny"
	case bs.ParamRef != nil:
		return "its binding takes params its policy doesn't"
	case !matchResourcesSelectsEverything(bs.MatchResources, namespace):
		return "its binding narrows the schedules it applies to"
	}
	return ""
}

func provenancePolicyReadFailure(kind string, err error) (provenancePolicyInForce, string, error) {
	switch {
	case apierrors.IsNotFound(err), apimeta.IsNoMatchError(err):
		// An API server that doesn't serve the kind (Kubernetes 1.29, where
		// the chart installs no policy) has no such object: missing, not a
		// read to retry with backoff forever.
		return provenancePolicyInForce{}, fmt.Sprintf("the %s %s is not in the cluster", kind, agentScheduleProvenancePolicyName), nil
	case apierrors.IsForbidden(err):
		return provenancePolicyInForce{}, fmt.Sprintf("the operator can't read the %s %s (its role lacks the get grant)", kind, agentScheduleProvenancePolicyName), nil
	}
	return provenancePolicyInForce{}, "", fmt.Errorf("read the %s %s: %w", kind, agentScheduleProvenancePolicyName, err)
}
