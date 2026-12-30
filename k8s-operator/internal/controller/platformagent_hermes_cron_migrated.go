package controller

import (
	"context"
	"fmt"
	"regexp"
	"sort"

	corev1 "k8s.io/api/core/v1"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/predicate"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// A person's Hermes cron jobs, migrated into AgentSchedules by the Hermes
// cron import (#9880), yield to their schedules profile by profile (#5625
// piece 3). Ids are unique only within a profile's store, so they go under
// the yield list's profiles map (version 2), which the agent applies to that
// profile's store alone.

// hermesCronProfilesSince is the first release whose agent image reads a
// yield list's profiles map (version 2; cron_off_gate.py, piece 3a). The
// operator renders version 2 only from the release after it
// (hermesCronProfilesWritable), so an agent pod still on the previous image
// never reads the list as unreadable mid-rollout; until then the list is
// version 1 and every migrated job runs on Hermes cron alone. "" until known:
// nothing migrated yields.
var hermesCronProfilesSince = ""

// hermesCronMigratedSince is the first release whose operator fires a
// migrated schedule (#9880's fire path, and the gateway's `migrated` origin
// with it). A migrated job yields at all only when that release is strictly
// before this one (hermesCronMigratedFiringSettled): during the upgrade into
// it, gateway pods still on the previous image refuse every migrated run
// while the schedule already reads Accepted, so a yielded job would run
// nowhere. It is marked, so a rollback keeps it off, under the same rule
// with the profile reader and the marker also before this release.
// 0.67.0 is the first whose operator fires one (#10435, checked against the
// released operator image, which 0.66.0's lacks). It turns nothing on by
// itself: nothing migrated yields while hermesCronProfilesSince is unset.
var hermesCronMigratedSince = "0.67.0"

// hermesCronTimeZoneSince is the first release whose operator fires a
// migrated schedule that carries the import's time-zone annotation, because
// spec.timeZone gives it the job's zone (#10035). The annotation stays on
// such a schedule, so a release before that holds it for adoption again; a
// yielded job of one is marked only when that release also precedes this
// one, or a rollback would leave it running nowhere. 0.67.0: spec.timeZone
// has shipped since 0.64.0 (#10288), so the binding release is the first
// that fires migrated schedules at all (hermesCronMigratedSince). It marks
// nothing while the profiles map isn't written (hermesCronProfilesSince).
var hermesCronTimeZoneSince = "0.67.0"

// hermesCronMaxProfileIDs and hermesCronMaxProfiles bound the profiles map
// as the agent's reader does (MAX_IDS, across every profile's yield, and
// MAX_PROFILES in cron_off_gate.py): a list past either is one the agent
// reads as unreadable, which yields nothing at all, so the operator never
// renders one. Jobs past a bound run on Hermes cron and count as remaining.
const (
	hermesCronMaxProfileIDs = 1000
	hermesCronMaxProfiles   = 256
	// hermesCronMaxProfileBytes bounds the profiles map's rendered size, well
	// inside the reader's whole-file cap (MAX_FILE_BYTES, 256 KiB) beside the
	// built-in lists.
	hermesCronMaxProfileBytes = 192 << 10
	// hermesCronProfileEntryOverhead is a profile entry's rendered bytes
	// besides its ids: its quoted name, the two list keys, brackets and
	// separators, rounded up.
	hermesCronProfileEntryOverhead = 32
	// hermesCronProfileIDOverhead is an id's rendered bytes besides itself:
	// its quotes and a separator.
	hermesCronProfileIDOverhead = 3
	// hermesCronProfileIDCopies is how many times each id is rendered: once
	// under yield and once under mark (the most marks can hold).
	hermesCronProfileIDCopies = 2
)

// hermesCronMaxIDLen is the longest job id the agent's reader accepts
// (MAX_ID_LEN in cron_off_gate.py).
const hermesCronMaxIDLen = 253

// hermesCronProfileName is the AgentProfile name rule the agent's reader
// checks (a DNS-1123 label, AgentScheduleProfileRef.Name's bound): a profile
// it would refuse makes the whole list unreadable, so such a schedule never
// yields.
var hermesCronProfileName = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$`)

// hermesCronMigrated is what the migrated schedules say for one pass.
type hermesCronMigrated struct {
	// yield is profile to the job ids whose schedule fires, each sorted.
	yield map[string][]string
	// zoned is profile to the yielded ids whose schedule carries the
	// import's time-zone annotation (hermesCronTimeZoneSince).
	zoned map[string]map[string]bool
	// yielded is how many jobs yield, across profiles.
	yielded int
	// running is how many distinct migrated jobs keep running on Hermes cron:
	// untrusted, waiting for adoption, not firing, past a bound, or held back
	// by the caller (clear).
	running int
	// overBound is how many firing jobs were left off the list because it
	// would pass the reader's bounds, and fireProfiles how many profiles
	// hold a firing job; they run on Hermes cron (YieldListOverBound).
	overBound    int
	fireProfiles int
	// nonUTC names the trusted schedules that wait for adoption because
	// their Hermes time zone isn't UTC, sorted.
	nonUTC []string
	// untrusted is whether any migrated schedule isn't trusted because the
	// provenance policy isn't in force.
	untrusted bool
	// total is how many distinct migrated jobs there are.
	total int
	// fireUnsettled is whether the release that first fires migrated
	// schedules isn't yet before this one, so nothing migrated yields.
	fireUnsettled bool
	// gatewayMixed is why not every A2A gateway pod runs the rendered gateway
	// image (hermesCronGatewayImagesSettled), "" when they all do.
	gatewayMixed string
	// runClaimsOff is whether run claims aren't on (runClaimsDecide), so
	// nothing migrated yields: the switch requires them, and their check is
	// also what verifies the gateway is the operator's own, where an older
	// gateway refuses every migrated run.
	runClaimsOff bool
}

// hermesCronScheduleFires is whether sched fires: Accepted True with the
// reason a firing schedule carries, at its current generation, not suspended
// and not being deleted. Every other state (waiting for adoption, the provenance policy missing, refused by its
// profile or a limit, or a status from an older generation) doesn't fire, so
// its Hermes job must keep running. Reading the schedule's own status, not
// the PlatformAgent's ProvenancePolicy condition alone, means a policy that
// has just come into force can't stand a job down before the schedule's own
// reconcile admits it.
func hermesCronScheduleFires(sched *agentv1alpha1.AgentSchedule) bool {
	if sched.Spec.Suspend || sched.DeletionTimestamp != nil {
		return false
	}
	c := apimeta.FindStatusCondition(sched.Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
	return c != nil && c.Status == metav1.ConditionTrue && c.Reason == agentScheduleReasonValid && c.ObservedGeneration == sched.Generation
}

// hermesCronMigratedJobs reads the migrated schedules among schedules. A job
// is listed only when a schedule carrying its marks is trusted (policyTrue,
// the ProvenancePolicy condition this pass, and created under policy, by
// migratedUnder), doesn't wait for adoption (migratedWaitsForAdoption, keyed
// on the import's annotations, never on spec.suspend), and fires. The caller
// narrows further (the reader's and the fire path's releases, run claims,
// the image, Off in effect), clearing the list when any fails. Every other
// migrated job keeps running on Hermes cron.
func hermesCronMigratedJobs(schedules map[string]*agentv1alpha1.AgentSchedule, policyTrue bool, policy provenancePolicyInForce) hermesCronMigrated {
	names := make([]string, 0, len(schedules))
	for name, s := range schedules {
		if migratedSchedule(s) {
			names = append(names, name)
		}
	}
	sort.Strings(names)
	type job struct{ profile, id string }
	seen := map[job]bool{}
	fires := map[job]bool{}
	zoned := map[job]bool{}
	var out hermesCronMigrated
	for _, name := range names {
		s := schedules[name]
		j := job{profile: s.Spec.ProfileRef.Name, id: s.Annotations[MigratedJobIDAnnotation]}
		seen[j] = true
		if !policyTrue || !migratedUnder(s, policy) {
			out.untrusted = out.untrusted || !policyTrue
			continue
		}
		if why := migratedWaitsForAdoption(s); why != "" {
			if why == MigratedNonUTCReason {
				out.nonUTC = append(out.nonUTC, name)
			}
			continue
		}
		if hermesCronScheduleFires(s) && hermesCronProfileName.MatchString(j.profile) && len(j.id) <= hermesCronMaxIDLen {
			fires[j] = true
			if s.Annotations[MigratedTimezoneAnnotation] != "" {
				zoned[j] = true
			}
		}
	}
	out.total = len(seen)
	byProfile := map[string][]string{}
	for j := range fires {
		byProfile[j.profile] = append(byProfile[j.profile], j.id)
	}
	profiles := make([]string, 0, len(byProfile))
	for p := range byProfile {
		profiles = append(profiles, p)
	}
	sort.Strings(profiles)
	size := 0
	for _, p := range profiles {
		room := hermesCronMaxProfileIDs - out.yielded
		if len(out.yield) >= hermesCronMaxProfiles || room <= 0 {
			break
		}
		ids := byProfile[p]
		sort.Strings(ids)
		if len(ids) > room {
			ids = ids[:room]
		}
		// The entry's rendered size: the name and its two lists, each id
		// quoted twice (yield and mark) with separators.
		entry := len(p) + hermesCronProfileEntryOverhead
		kept := 0
		for _, id := range ids {
			idBytes := hermesCronProfileIDCopies * (len(id) + hermesCronProfileIDOverhead)
			if size+entry+idBytes > hermesCronMaxProfileBytes {
				break
			}
			entry += idBytes
			kept++
		}
		if kept == 0 {
			break
		}
		ids = ids[:kept]
		size += entry
		if out.yield == nil {
			out.yield = map[string][]string{}
		}
		out.yield[p] = ids
		out.yielded += len(ids)
		for _, id := range ids {
			if zoned[job{profile: p, id: id}] {
				if out.zoned == nil {
					out.zoned = map[string]map[string]bool{}
				}
				if out.zoned[p] == nil {
					out.zoned[p] = map[string]bool{}
				}
				out.zoned[p][id] = true
			}
		}
	}
	out.running = out.total - out.yielded
	out.overBound = len(fires) - out.yielded
	out.fireProfiles = len(profiles)
	return out
}

// hermesCronMigratedFiringSettled is whether migrated schedules fired in the
// release before this one too (hermesCronMigratedSince strictly before it),
// so a gateway pod a one-release upgrade leaves running takes their runs. It
// reads releases, not pods: a gateway pinned by the run-claims annotation
// is outside it.
func hermesCronMigratedFiringSettled() bool {
	major, minor, _, ok := hermesCronRelease(hermesCronThisRelease())
	return ok && hermesCronLiveInReleaseBefore(hermesCronMigratedSince, major, minor)
}

// hermesCronProfilesWritable is whether this release may render the yield
// list's profiles map: hermesCronProfilesSince, the release whose agent image
// reads it, is strictly before this one. In the reader's own release an agent
// pod still on the previous image would read version 2 as unreadable during
// the rollout (the list is written before the workload), and nothing would
// yield; one release later the previous image reads it too.
func hermesCronProfilesWritable() bool {
	major, minor, _, ok := hermesCronRelease(hermesCronThisRelease())
	return ok && hermesCronLiveInReleaseBefore(hermesCronProfilesSince, major, minor)
}

// clear drops every migrated entry: those jobs keep running on Hermes cron
// and count as remaining.
func (m *hermesCronMigrated) clear() {
	m.yield, m.zoned, m.yielded, m.overBound, m.fireProfiles = nil, nil, 0, 0, 0
	m.running = m.total
}

// hermesCronProfileIDs is how many ids the profiles map holds.
func hermesCronProfileIDs(profiles map[string][]string) int {
	n := 0
	for _, ids := range profiles {
		n += len(ids)
	}
	return n
}

// hermesCronMarkedProfiles is the profiles map's marks: every yielded id,
// when the release before this one already fired migrated schedules, read
// the profiles map and honoured the mark; none otherwise. An id in zoned (its
// schedule fires only through spec.timeZone) is marked only when the release
// before also fired those. Each mark list is within its yield list and never
// null.
func hermesCronMarkedProfiles(yield map[string][]string, zoned map[string]map[string]bool) map[string][]string {
	major, minor, _, ok := hermesCronRelease(hermesCronThisRelease())
	markable := ok &&
		hermesCronLiveInReleaseBefore(hermesCronMarkerSince, major, minor) &&
		hermesCronLiveInReleaseBefore(hermesCronProfilesSince, major, minor) &&
		hermesCronLiveInReleaseBefore(hermesCronMigratedSince, major, minor)
	zonedMarkable := ok && hermesCronLiveInReleaseBefore(hermesCronTimeZoneSince, major, minor)
	out := make(map[string][]string, len(yield))
	for p, ids := range yield {
		out[p] = []string{}
		if !markable {
			continue
		}
		for _, id := range ids {
			if !zoned[p][id] || zonedMarkable {
				out[p] = append(out[p], id)
			}
		}
	}
	return out
}

// hermesCronProvenancePolicy is the policy in force for this pass when the
// PlatformAgent's ProvenancePolicy condition, written earlier in the same
// pass, is True and there are migrated schedules to trust; empty otherwise
// (nothing migrated is trusted). It reads the policy again, as the schedule
// reconcile does, for the time it came into force.
func (r *PlatformAgentReconciler) hermesCronProvenancePolicy(ctx context.Context, agent *agentv1alpha1.PlatformAgent, schedules map[string]*agentv1alpha1.AgentSchedule) (bool, provenancePolicyInForce) {
	if !apimeta.IsStatusConditionTrue(agent.Status.Conditions, platformAgentConditionProvenancePolicy) {
		return false, provenancePolicyInForce{}
	}
	any := false
	for _, s := range schedules {
		if migratedSchedule(s) {
			any = true
			break
		}
	}
	if !any {
		return true, provenancePolicyInForce{}
	}
	reader := r.APIReader
	if reader == nil {
		reader = r.Client
	}
	p, _, err := provenancePolicyInPlace(ctx, reader, r.operatorUsername, agent.Namespace)
	if err != nil || p.uid == "" {
		return false, provenancePolicyInForce{}
	}
	return true, p
}

// hermesCronMigratedClause is what the HermesCron condition adds about
// migrated jobs, "" when there are none: how many yield, which wait for
// adoption because their Hermes time zone isn't UTC (the import's own reason
// text), and why none yield when that is run claims, the provenance policy,
// the agent image's reader, an A2A gateway pod on another image, or the fire
// path's release.
func hermesCronMigratedClause(m hermesCronMigrated, profilesWritable, listRead bool) string {
	if m.total == 0 {
		return ""
	}
	out := ""
	switch {
	case m.yielded > 0 && listRead:
		out += fmt.Sprintf("; %d migrated jobs yield to their AgentSchedules", m.yielded)
	case m.yielded > 0:
		// The agent can't read the list, so these don't yield there: their
		// Hermes copies run, and their schedules hold them (migratedYielded).
		out += fmt.Sprintf("; %d migrated jobs should yield under their profiles", m.yielded)
	}
	if len(m.nonUTC) > 0 {
		out += fmt.Sprintf("; %d migrated AgentSchedules wait, so their jobs keep running on Hermes cron: %s (%s)", len(m.nonUTC), namedList(m.nonUTC), MigratedNonUTCReason)
	}
	if m.overBound > 0 {
		out += hermesCronOverBoundClause(m)
	}
	switch {
	case m.runClaimsOff:
		out += "; migrated jobs run on Hermes cron alone while run claims aren't on (spec.harness.tuning.runClaims true and the RunClaims condition Enabled, which also verifies the gateway is the one this operator ships)"
	case m.untrusted:
		out += "; migrated jobs run on Hermes cron alone while the AgentSchedule provenance policy isn't in place or can't be read (their AgentSchedules don't fire until it is)"
	case !profilesWritable:
		out += "; migrated jobs run on Hermes cron alone: this release's agent image doesn't take a profile's yield list"
	case m.gatewayMixed != "":
		out += "; migrated jobs run on Hermes cron alone until every A2A gateway pod runs this release's gateway image (" + m.gatewayMixed + ")"
	case m.fireUnsettled:
		out += "; migrated jobs run on Hermes cron alone while this release can't confirm every gateway pod takes migrated runs (that needs the release that first fires migrated schedules to be before this one)"
	}
	return out
}

// hermesCronOverBoundClause says how far the firing migrated jobs pass the
// agent reader's bounds, and that those past them run on Hermes cron.
func hermesCronOverBoundClause(m hermesCronMigrated) string {
	return fmt.Sprintf("; %d migrated jobs in %d profiles fire, past the yield list's bounds (%d ids across at most %d profiles, within %d KiB), so %d of them aren't listed and run on Hermes cron alone (their AgentSchedules hold them, HermesStillRunning)",
		m.yielded+m.overBound, m.fireProfiles, hermesCronMaxProfileIDs, hermesCronMaxProfiles, hermesCronMaxProfileBytes>>10, m.overBound)
}

// migratedScheduleEventMatters is whether a change to an AgentSchedule can
// change what yields: a migrated schedule created or deleted, or one whose
// spec, deletion or Accepted condition changed. Status moves at every slot
// otherwise, and those passes needn't follow it.
func migratedScheduleEventMatters(oldObj, newObj client.Object) bool {
	n, ok := newObj.(*agentv1alpha1.AgentSchedule)
	if !ok {
		return false
	}
	o, _ := oldObj.(*agentv1alpha1.AgentSchedule)
	if !migratedLabelled(n) && (o == nil || !migratedLabelled(o)) {
		return false
	}
	if o == nil || o.Generation != n.Generation || (o.DeletionTimestamp == nil) != (n.DeletionTimestamp == nil) {
		return true
	}
	oc := apimeta.FindStatusCondition(o.Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
	nc := apimeta.FindStatusCondition(n.Status.Conditions, agentv1alpha1.AgentScheduleConditionAccepted)
	if (oc == nil) != (nc == nil) {
		return true
	}
	return oc != nil && (oc.Status != nc.Status || oc.Reason != nc.Reason || oc.ObservedGeneration != nc.ObservedGeneration)
}

// migratedLabelled is the cheap test for the watch: the import's label.
func migratedLabelled(s *agentv1alpha1.AgentSchedule) bool {
	return s.Labels[MigratedFromLabel] == MigratedFromHermesCron
}

func migratedSchedulePredicate() predicate.Funcs {
	return predicate.Funcs{
		CreateFunc:  func(e event.CreateEvent) bool { return migratedScheduleEventMatters(nil, e.Object) },
		UpdateFunc:  func(e event.UpdateEvent) bool { return migratedScheduleEventMatters(e.ObjectOld, e.ObjectNew) },
		DeleteFunc:  func(e event.DeleteEvent) bool { return migratedScheduleEventMatters(nil, e.Object) },
		GenericFunc: func(event.GenericEvent) bool { return false },
	}
}

// hermesCronGatewayImagesSettled is whether every A2A gateway pod runs the
// gateway image this operator renders, so each takes migrated runs: during
// an upgrade that skipped a release, pods from before the fire path refuse
// them while the schedules already read Accepted. It keys on images, not on
// a finished rollout, so a config-only rollout of the same image keeps
// yields. A pod list that fails reads as not settled (nothing migrated
// yields), with why.
func (r *PlatformAgentReconciler) hermesCronGatewayImagesSettled(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, string) {
	var pods corev1.PodList
	if err := r.podReader().List(ctx, &pods, client.InNamespace(agent.Namespace), client.MatchingLabels{"app": a2aGatewayName(agent)}); err != nil {
		return false, "the A2A gateway's pods can't be listed: " + err.Error()
	}
	want := a2aGatewayImage()
	for i := range pods.Items {
		// A pod that has finished (Failed, or Succeeded) runs nothing and
		// takes no run, so a leftover one doesn't hold yields back forever.
		if phase := pods.Items[i].Status.Phase; phase == corev1.PodFailed || phase == corev1.PodSucceeded {
			continue
		}
		for _, c := range pods.Items[i].Spec.Containers {
			if c.Name == a2aGatewayContainerName && c.Image != want {
				return false, "A2A gateway pod " + pods.Items[i].Name + " runs " + c.Image + ", not " + want
			}
		}
	}
	return true, ""
}
