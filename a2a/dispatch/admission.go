package dispatch

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// Verifier is the one verifier call the dispatcher makes: may the grant at
// ref run profile at tier for target, started by trigger (nil for none),
// with the run claims the submission claims (#4685, Track 7). It is
// capability.Client's CheckProfileRunClaims (#3734); a nil error means
// permitted, an error wrapping ErrVerifierUnreachable means no verifier
// answered, and anything else is a refusal. claimsChecked is the permitting
// answer's RunClaimsChecked: a verifier from before the claims permits
// without comparing them, and then the task runs without them.
type Verifier interface {
	CheckProfileRun(ctx context.Context, ref capability.Ref, profile string, tier capability.Tier, target capability.Scope, trigger *capability.Trigger, childScript string, claims capability.RunClaims) (capability.Response, error)
}

// The task parameters that make a cluster target, and the target shapes the
// verifier is asked about (contract section 6).
const (
	paramProject      = "project"
	paramLocation     = "location"
	paramCluster      = "cluster"
	clusterTargetForm = "project/%s/location/%s/cluster/%s"
	// projectTargetForm is a project target's scope (#6667, row 3).
	projectTargetForm = "project/"
	namespaceTarget   = "namespace/"
)

// errStopping marks an admission that could not finish because the
// dispatcher is shutting down: not a verdict, so the submission is given
// back rather than refused.
var errStopping = errors.New("dispatcher stopping")

// ErrVerifierUnreachable is a Verifier's error when no verifier answered
// (the bus or the verifiers away, the dispatcher's own connection being
// replaced): not a verdict, so the submission stays queued and is asked
// about again, until a verdict or its queue timeout ends it.
var ErrVerifierUnreachable = errors.New("the verifier could not be reached")

// refusal is an admission verdict against a submission.
type refusal struct {
	reason string
	detail string
}

// errStopped marks a submission with a stop record (stop.go): ended
// canceled, never run.
var errStopped = errors.New("stopped before it started")

// errHeldBack marks an admission that is neither a verdict nor a stop: the
// submission stays queued, as over a cap, and comes back (an open breaker,
// or a half-open one trying the oldest held task first).
var errHeldBack = errors.New("held back at admission")

// noRunner reports whether a task of prof's at tier has nothing to run on,
// so admission refuses it at once rather than leave it queued until its
// queue timeout: an unattended tier without Job mode for the profile (no
// JobRunner, or no Job template, which the operator renders only where the
// chart installed the Job admission policy) and with no pod in the tier's
// pool, which the operator builds for the read tier only. A pool that hasn't
// listed its pods yet says nothing, so a dispatcher just started refuses
// nothing on it.
func (d *Dispatcher) noRunner(prof lib.DispatchProfile, tier string) bool {
	if !d.cfg.unattendedFor(prof, tier) || d.jobRunner(prof, tier) {
		return false
	}
	if p, ok := d.pool.(interface{ Synced() bool }); ok && !p.Synced() {
		return false
	}
	return len(d.pool.Pods(prof.Name, tier)) == 0
}

// jobRunner reports whether a task of prof's at tier can run in a Job of its
// own: Job mode (a JobRunner, and a Job template for the tier, which the
// operator renders only where the chart installed the Job admission policy).
// An unattended tier's template is the profile's own; any other tier has one
// only when the profile's templates are per tier (#5646), for the tasks that
// carry a permit. Placement and the permit refusal both read it, so a task
// admitted for a permit is one placement puts on a Job.
func (d *Dispatcher) jobRunner(prof lib.DispatchProfile, tier string) bool {
	if d.jobs == nil || !prof.HasJobTemplate(tier) {
		return false
	}
	return d.cfg.unattendedFor(prof, tier) || prof.JobTemplatesPerTier()
}

// ownJobOffPool reports whether a task of prof's at tier runs in its own
// Job, for its permit (#5646) or as a script child (#8282), at a tier whose
// runner is otherwise a warm pool.
// Such a task stays clear of that tier's breaker: it guards the pool, which
// the task doesn't use, so the task neither waits on it nor counts toward it.
// At an unattended tier the Job is the tier's runner, and the breaker
// guards it as before.
func (d *Dispatcher) ownJobOffPool(prof lib.DispatchProfile, tier string, changeRequested bool, cluster *taskcred.Target, childScript string) bool {
	return (carriesPermit(changeRequested, cluster) || childScript != "") && !d.cfg.unattendedFor(prof, tier) && d.jobRunner(prof, tier)
}

// carriesPermit reports whether a task's credential-proxy credential would
// carry the vcs:proposal-create permit: a confirmed change (changeRequested,
// which only the gateway sets, on a structured confirm) on a task with a
// cluster, the only tasks a targeted proxy credential is minted for (a report
// credential, which names no cluster, never carries a permit). The mint and
// the refusal read this one predicate.
//
// The test is for a cluster target, not any target: a project target (#6667,
// docs/designs/profile-reads-with-no-cluster.md row 10) never carries a
// permit, whatever changeRequested says.
func carriesPermit(changeRequested bool, cluster *taskcred.Target) bool {
	return changeRequested && cluster != nil && cluster.IsCluster()
}

// admit runs the admission checks in order, cheapest first: the tier, a runner
// for it, the queue age, the parameters, the trigger's script against the
// profile's list, then the verifier. A nil refusal admits, and then adm is
// what the task's credentials are minted from: the cluster the verifier
// permitted the task on (nil when the task names none and was checked against
// the namespace), the target a task credential for the credential proxy
// confines it to (#3889), and whether a change was asked for. An
// error is no verdict (errStopping, or a verifier that could not be reached,
// ErrVerifierUnreachable), and the submission is not refused for it. The
// verifier's permit is reused for verifiedFor across the same submission's
// retries over a cap, so a queue waiting on a cap doesn't call the verifier
// once per retry delay, but only while the retry asks for the same ref and
// target the permit was given for; the cheap checks run every time. log is
// the submission's logger, for the read of the stop stream.
func (d *Dispatcher) admit(ctx context.Context, log *slog.Logger, del lib.Delivery, snap lib.DispatchConfig, prof lib.DispatchProfile, hk holdKey, now time.Time) (_ admitted, _ *refusal, _ error) {
	env := del.Envelope()
	tier := hk.tier
	if prof.DrainsTier(tier) {
		return admitted{}, &refusal{ReasonTierWithdrawn, fmt.Sprintf("profile %s no longer runs tier %s; it is draining, so tasks already running at it finish and nothing new starts", prof.Name, tier)}, nil
	}
	if !allowsTier(prof, tier) {
		return admitted{}, &refusal{ReasonTierNotAllowed, fmt.Sprintf("profile %s does not allow tier %s", prof.Name, tier)}, nil
	}
	if d.noRunner(prof, tier) {
		return admitted{}, &refusal{ReasonNoWorker, fmt.Sprintf("no runner for %s on this install: Job mode is off for profile %s, and no %s worker pool serves it", tier, prof.Name, tier)}, nil
	}
	if rec := del.Received(); !rec.IsZero() {
		if age, limit := now.Sub(rec), queueTimeout(prof); age > limit {
			return admitted{}, &refusal{ReasonQueueTimeout, fmt.Sprintf("queued %s, over the profile's %s", age.Round(time.Second), limit)}, nil
		}
	}
	if d.stopRequested(ctx, log, prof.Name, hk.taskID) {
		return admitted{}, nil, errStopped
	}
	// After the age check: a submission a breaker holds still ends at its
	// queue timeout. The breaker wait itself comes after the target, below.
	queued := del.Received()
	if queued.IsZero() {
		queued = now
	}
	target, cluster, changeRequested, targets, bad := taskTarget(env, prof, snap.Namespace)
	if bad != "" {
		return admitted{}, &refusal{ReasonParametersInvalid, bad}, nil
	}
	// A batch script child's members (#9950), nil for every other task.
	members, bad := taskBatch(prof, targets, cluster)
	if bad != "" {
		return admitted{}, &refusal{ReasonParametersInvalid, bad}, nil
	}
	// A task whose credential would carry a write permit runs in its own
	// one-pod Job, never on a pool pod: with no Job runner for its tier it
	// is refused, not run without one.
	if carriesPermit(changeRequested, cluster) && !d.jobRunner(prof, tier) {
		return admitted{}, &refusal{ReasonChangeNeedsJob, fmt.Sprintf("this change runs in its own Job, and profile %s has no Job runner at tier %s", prof.Name, tier)}, nil
	}
	// The child script (#8282) is a script child's one script, which the
	// verifier permits only when it is the grant's own. It is read from the
	// authority block and nowhere else, and reaches the credential only when
	// the verifier says it compared it. It is read before the breaker: a
	// script child runs on its own Job, which the breaker doesn't guard.
	childScript, err := capability.ChildScriptFromAuthority(env.Authority)
	if err != nil {
		return admitted{}, &refusal{ReasonVerifierRefused, "the authority block's child script is not well-formed"}, nil
	}
	// Members are a script child's alone (#9950): every other task reads its
	// one target, and a member list on it is a parameter it may not carry,
	// so it is refused as parameters-invalid rather than read as one cluster
	// with the rest ignored. The child-script checks below hold a batch to
	// a child at read in Job mode, as they hold every script child. A batch
	// reads: it asks for no change, so no member's token ever carries the
	// write permit.
	switch {
	case members != nil && childScript == "":
		return admitted{}, &refusal{ReasonParametersInvalid, "batch targets are for a script child alone, and this submission names no child script"}, nil
	case members != nil && changeRequested:
		return admitted{}, &refusal{ReasonParametersInvalid, "a batch script child reads, so it asks for no change"}, nil
	}
	// A child of the current half-open probe is part of the probe's own
	// attempt, not a fresh one: holding it would hold the probe until its
	// deadline. Every other child waits as a top task does. A permit-carrying
	// task or a script child that runs in its own Job at a pool's tier
	// doesn't wait on the breaker at all: the breaker guards the pool, which
	// it doesn't use.
	if !d.ownJobOffPool(prof, tier, changeRequested, cluster, childScript) && !d.probesChild(prof.Name, tier, hk.kind, env.CorrelationID) {
		if wait, _ := d.breakers.wait(prof.Name, tier, now, func() bool { return d.probing(prof.Name, tier) },
			func() bool { return d.olderWaiting(hk, queued) }); wait {
			return admitted{}, nil, errHeldBack
		}
	}
	if ref := profileParentRefusal(env, snap, prof, hk.kind, target); ref != nil {
		return admitted{}, ref, nil
	}
	// Each member is held to the parent's scope as the first is: a member
	// outside it would read a cluster the parent can't.
	for _, m := range members {
		if ref := profileParentRefusal(env, snap, prof, hk.kind, clusterScope(m)); ref != nil {
			return admitted{}, ref, nil
		}
	}
	ref, present, err := capability.RefFromAuthority(env.Authority)
	if err != nil {
		return admitted{}, &refusal{ReasonVerifierRefused, "the authority block is not well-formed"}, nil
	}
	// The trigger the submission claims is asked about, not trusted: the
	// verifier permits only when it is the grant's own (#4685).
	trigger, err := capability.TriggerFromAuthority(env.Authority)
	if err != nil {
		return admitted{}, &refusal{ReasonVerifierRefused, "the authority block's trigger is not well-formed"}, nil
	}
	// A project target is a built-in schedule's own run's alone (#6667, row
	// 4; this release mints the top task's alone, and a child below it
	// follows): the gateway resolves it for no other source, and taskcred.Mint
	// refuses it under any other trigger. Refused here too, so a submission
	// that reached the dispatcher anyway ends refused rather than failing at
	// the mint.
	if cluster != nil && cluster.IsProject() && (hk.kind != lib.SubmitKindTop || trigger == nil ||
		trigger.Origin != lib.TriggerOriginBuiltin || !strings.HasPrefix(trigger.Name, lib.TriggerSourceSchedule+"/")) {
		return admitted{}, &refusal{ReasonVerifierRefused, "a project target is for a built-in schedule's own run alone"}, nil
	}
	// So are the run claims (#4685, Track 7): each must equal the grant's,
	// and only the ones the verifier says it compared reach the credential.
	claims, err := capability.RunClaimsFromAuthority(env.Authority)
	switch {
	case err != nil:
		return admitted{}, &refusal{ReasonVerifierRefused, "the authority block's run claims are not well-formed"}, nil
	case claims.Interactive && hk.kind == lib.SubmitKindChild:
		// A child's grant is a fresh root the gateway mints, not a hop the
		// verifier narrows from its parent's, so nothing upstream compares
		// the two: this is where a task below the turn is kept from the
		// interactive claim, and with it from writing a schedule.
		return admitted{}, &refusal{ReasonVerifierRefused, "a child task never carries the interactive claim"}, nil
	case !present:
		return admitted{}, &refusal{ReasonVerifierRefused, "the submission carries no capability"}, nil
	case d.verifier == nil:
		return admitted{}, &refusal{ReasonVerifierRefused, "no verifier is configured"}, nil
	}
	// A scriptsOnly profile (spec.scriptsOnly, #5622) takes a script run
	// alone: a trigger's script, or a script child's claim (#8282), which
	// still has to clear every child-script check below. The gateway refuses
	// any other submission from the card; this holds one an older gateway,
	// or a card it hadn't read yet, let through.
	if prof.ScriptsOnly && (trigger == nil || trigger.Script == "") && childScript == "" {
		return admitted{}, &refusal{ReasonScriptsOnly, fmt.Sprintf("profile %s accepts scripts only, and this submission names no script", prof.Name)}, nil
	}
	// A script-run task's script must be one the profile allowlists
	// (#5622). The verifier holds the script to the grant's; this holds it to
	// the profile, whose list is where the path comes from.
	// It runs only in Job mode, where each task gets a fresh pod: never on
	// a pool pod that takes the next task after it.
	var script *lib.DispatchScript
	if trigger != nil && trigger.Script != "" {
		sc, ok := prof.Script(trigger.Script)
		if !ok {
			return admitted{}, &refusal{ReasonScriptNotAllowed, fmt.Sprintf("profile %s allowlists no script %q", prof.Name, trigger.Script)}, nil
		}
		if !d.cfg.unattendedFor(prof, tier) || d.jobs == nil || !prof.HasJobTemplate(tier) {
			return admitted{}, &refusal{ReasonScriptNotAllowed, fmt.Sprintf("script %q runs only in Job mode, which profile %s at tier %s doesn't have here", sc.Name, prof.Name, tier)}, nil
		}
		script = &sc
	}
	// A script child's script (#8282) runs at read, in Job mode only, on a
	// cluster target, and only from the child-script claim: every other read
	// script run keeps the refusal above, which a read tier never passes.
	if childScript != "" {
		sc, ok := prof.Script(childScript)
		switch {
		case hk.kind != lib.SubmitKindChild:
			return admitted{}, &refusal{ReasonVerifierRefused, "a child script names a task that is not a child"}, nil
		case trigger != nil:
			return admitted{}, &refusal{ReasonVerifierRefused, "a submission names both a trigger and a child script"}, nil
		case !ok:
			return admitted{}, &refusal{ReasonScriptNotAllowed, fmt.Sprintf("profile %s allowlists no script %q", prof.Name, childScript)}, nil
		case tier != string(capability.TierRead):
			return admitted{}, &refusal{ReasonScriptNotAllowed, fmt.Sprintf("a child script runs only at tier read, not %s", tier)}, nil
		case cluster == nil || !cluster.IsCluster():
			// A project target takes no child script: the design's rows give
			// a script child a cluster (#8282) and a project task none.
			return admitted{}, &refusal{ReasonScriptNotAllowed, fmt.Sprintf("child script %q names no cluster for its credential", sc.Name)}, nil
		case !d.jobRunner(prof, tier):
			return admitted{}, &refusal{ReasonScriptNotAllowed, fmt.Sprintf("script %q runs only in Job mode, which profile %s at tier %s doesn't have here", sc.Name, prof.Name, tier)}, nil
		}
		script = &sc
	}
	// A migrated schedule's run (#9880) is no report run: it binds no
	// report stream, so it takes a cluster for its credential, or there is
	// nothing for the broker to confine it to. Refused here, with its reason,
	// rather than failing at the mint on every offer.
	if trigger != nil && trigger.Origin == lib.TriggerOriginMigrated && cluster == nil {
		return admitted{}, &refusal{ReasonParametersInvalid, "a migrated schedule's run names no cluster for its credential; only a built-in schedule's run goes without one"}, nil
	}
	// The permit is for what the verifier was asked: this ref, this target,
	// this trigger and these run claims.
	// The stream keeps one submission per subject and a newer one replaces
	// it, so a retry can carry another capability or another cluster under
	// the same key: that is a cache miss, checked afresh, never the old
	// permit stretched over an unchecked target.
	asked := permit{ref: ref, target: target, cluster: cluster, members: members, trigger: trigger, childScript: childScript, claims: claims}
	// changeRequested is read from this delivery every time, never cached
	// with the permit: it is not the verifier's to answer, and a retry's
	// newer submission says whether a change is asked for now.
	adm := admitted{cluster: cluster, members: members, trigger: credentialTrigger(trigger), changeRequested: changeRequested, script: script}
	d.mu.Lock()
	p, cached := d.verified[hk]
	d.mu.Unlock()
	if cached && now.Sub(p.at) <= verifiedFor && p.covers(asked) {
		adm.claims = credentialRunClaims(claims, p.answer.RunClaimsChecked)
		return d.withChildScript(adm, childScript, p.answer)
	}
	if members != nil {
		answer, why, err := d.verifyBatch(ctx, ref, prof.Name, tier, members, childScript, claims)
		if why != nil || err != nil {
			return admitted{}, why, err
		}
		asked.at, asked.answer = now, answer
		adm.claims = credentialRunClaims(claims, answer.RunClaimsChecked)
		d.mu.Lock()
		d.verified[hk] = asked
		d.mu.Unlock()
		return d.withChildScript(adm, childScript, answer)
	}
	answer, err := d.verifier.CheckProfileRun(ctx, ref, prof.Name, capability.Tier(tier), target, trigger, childScript, claims)
	if err != nil {
		if ctx.Err() != nil {
			return admitted{}, nil, errStopping
		}
		if errors.Is(err, ErrVerifierUnreachable) {
			return admitted{}, nil, err
		}
		return admitted{}, &refusal{ReasonVerifierRefused, capability.Reason(err)}, nil
	}
	asked.at, asked.answer = now, answer
	adm.claims = credentialRunClaims(claims, answer.RunClaimsChecked)
	d.mu.Lock()
	d.verified[hk] = asked
	d.mu.Unlock()
	return d.withChildScript(adm, childScript, answer)
}

// verifyBatch asks the verifier about each member of a batch script child
// (#9950) in turn, with the same ref, profile, tier, child script and run
// claims, and no trigger (admission refuses a trigger beside a child
// script): one question per member's cluster, the scope a single script
// child on that cluster is asked about. Every member must be permitted with
// its child script compared, or the whole task is refused, naming the
// member: a batch is never admitted in part. The answer handed back is one
// permitting answer whose RunClaimsChecked holds only when every member's
// did, so a claim reaches the members' tokens only if each check compared
// it.
func (d *Dispatcher) verifyBatch(ctx context.Context, ref capability.Ref, profile, tier string, members []taskcred.Target, childScript string, claims capability.RunClaims) (capability.Response, *refusal, error) {
	all := capability.Response{Allowed: true, RunClaimsChecked: true, ChildScriptChecked: true}
	for i, m := range members {
		scope := clusterScope(m)
		answer, err := d.verifier.CheckProfileRun(ctx, ref, profile, capability.Tier(tier), scope, nil, childScript, claims)
		if err != nil {
			if ctx.Err() != nil {
				return capability.Response{}, nil, errStopping
			}
			if errors.Is(err, ErrVerifierUnreachable) {
				return capability.Response{}, nil, err
			}
			return capability.Response{}, &refusal{ReasonVerifierRefused, fmt.Sprintf("batch member %d (%s): %s", i+1, scope, capability.Reason(err))}, nil
		}
		if !answer.ChildScriptChecked {
			// As withChildScript refuses a single script child an older
			// verifier permitted unchecked, named here by member.
			return capability.Response{}, &refusal{ReasonVerifierRefused, fmt.Sprintf("batch member %d (%s): the verifier did not compare the child script with the grant's", i+1, scope)}, nil
		}
		all.RunClaimsChecked = all.RunClaimsChecked && answer.RunClaimsChecked
	}
	return all, nil, nil
}

// withChildScript finishes a permitted admission for a script child: the
// claim goes on the credential only through credentialChildScript, and a
// script child whose claim the verifier didn't compare runs nothing.
func (d *Dispatcher) withChildScript(adm admitted, childScript string, answer capability.Response) (admitted, *refusal, error) {
	if childScript == "" {
		return adm, nil, nil
	}
	adm.childScript = credentialChildScript(childScript, answer)
	if adm.childScript == "" {
		// A verifier from before the claim permits without comparing it:
		// the script child doesn't run rather than run unchecked.
		return admitted{}, &refusal{ReasonVerifierRefused, "the verifier did not compare the child script with the grant's"}, nil
	}
	return adm, nil, nil
}

// credentialChildScript is the child script a task credential carries: the
// submission's, and only when the verifier's answer says it compared it
// with the grant's (#8282). The one place the claim is copied.
func credentialChildScript(script string, answer capability.Response) string {
	if !answer.ChildScriptChecked {
		return ""
	}
	return script
}

// admitted is what an admitted submission hands on to its holding: the
// cluster and the trigger its credential-proxy token carries, each nil when
// the submission names none; and whether the submission asked for a change
// (lib.TaskParameters.ChangeRequested), which puts the vcs:proposal-create
// permit on that credential (#3993).
type admitted struct {
	cluster         *taskcred.Target
	trigger         *taskcred.Trigger
	changeRequested bool
	// members are a batch script child's member clusters (#9950), in the
	// order its submission listed them, the first equal to cluster; nil for
	// every other task. Each gets its own single-cluster credential-proxy
	// token.
	members []taskcred.Target
	// script is the profile's entry for the trigger's script, resolved from
	// the snapshot admission checked: what the confirm hands the worker.
	script *lib.DispatchScript
	// childScript is the child script the credential-proxy token carries
	// (#8282), "" for none: set only through credentialChildScript.
	childScript string
	// claims are the run claims the credential-proxy token carries: the
	// submission's, and only when the verifier said it compared them with
	// the grant's (RunClaimsChecked). The zero value, none, otherwise.
	claims runClaims
}

// runClaims are the verifier-checked run claims (#4685, Track 7) in the
// credential's shape. The zero value names none: no requester, not
// interactive, no scheduled run.
type runClaims struct {
	requester    *taskcred.Requester
	interactive  bool
	scheduledRun *taskcred.ScheduledRun
}

// any says rc names at least one claim.
func (rc runClaims) any() bool {
	return rc.requester != nil || rc.interactive || rc.scheduledRun != nil
}

// names lists the claims rc carries by their credential keys, for a log
// line: never a claim's value.
func (rc runClaims) names() []string {
	var out []string
	if rc.requester != nil {
		out = append(out, "requester")
	}
	if rc.interactive {
		out = append(out, "interactive")
	}
	if rc.scheduledRun != nil {
		out = append(out, "scheduled_run")
	}
	return out
}

// credentialRunClaims is the submission's run claims in the credential's
// shape when the verifier checked them, and none when it didn't: an older
// verifier permits without comparing them, and a claim no verifier compared
// with the grant is never minted. The task then runs as it did before the
// claims, with less authority, never more.
func credentialRunClaims(c capability.RunClaims, checked bool) runClaims {
	if !checked {
		return runClaims{}
	}
	var rc runClaims
	if c.Requester != nil {
		rc.requester = &taskcred.Requester{Backend: c.Requester.Backend, Subject: c.Requester.Subject}
	}
	rc.interactive = c.Interactive
	if c.ScheduledRun != nil {
		rc.scheduledRun = &taskcred.ScheduledRun{Origin: c.ScheduledRun.Origin, Schedule: c.ScheduledRun.Schedule}
	}
	return rc
}

// credentialTrigger is the verifier-checked trigger in the credential's
// shape, nil for none.
func credentialTrigger(t *capability.Trigger) *taskcred.Trigger {
	if t == nil {
		return nil
	}
	return &taskcred.Trigger{Name: t.Name, Origin: t.Origin, Stream: t.Stream, Script: t.Script}
}

// permit is a verifier permit admission reuses: when it was given, and the
// ref, target, cluster, trigger and run claims it was given for, and whether
// the verifier said it compared the claims.
type permit struct {
	at          time.Time
	ref         capability.Ref
	target      capability.Scope
	cluster     *taskcred.Target
	trigger     *capability.Trigger
	childScript string
	claims      capability.RunClaims
	// members are the batch members the verifier was asked about, one
	// question each, in order (#9950); nil for a task that is no batch.
	members []taskcred.Target
	// answer is the verifier's permitting answer; the reuse mints the
	// claims and the child script only on its flags, as the first
	// admission did.
	answer capability.Response
}

// covers says p was given for exactly what q asks: the same ref, the same
// verifier target, the same cluster fields, the same batch members in the
// same order, the same trigger and the same run claims. A single target's
// permit (no members) never covers a batch, nor a batch's a single target or
// another batch, even one holding the same clusters in another order.
func (p permit) covers(q permit) bool {
	if p.ref != q.ref || p.target != q.target || (p.cluster == nil) != (q.cluster == nil) {
		return false
	}
	if (p.members == nil) != (q.members == nil) || !slices.Equal(p.members, q.members) {
		return false
	}
	if (p.trigger == nil) != (q.trigger == nil) || (p.trigger != nil && *p.trigger != *q.trigger) {
		return false
	}
	if p.childScript != q.childScript || !sameRunClaims(p.claims, q.claims) {
		return false
	}
	return p.cluster == nil || *p.cluster == *q.cluster
}

// sameRunClaims says a and b name the same run claims, each pointer claim
// compared by value, nil equal only to nil.
func sameRunClaims(a, b capability.RunClaims) bool {
	if a.Interactive != b.Interactive {
		return false
	}
	if (a.Requester == nil) != (b.Requester == nil) || (a.Requester != nil && *a.Requester != *b.Requester) {
		return false
	}
	return (a.ScheduledRun == nil) == (b.ScheduledRun == nil) && (a.ScheduledRun == nil || *a.ScheduledRun == *b.ScheduledRun)
}

// taskTarget reads the submission's task parameters, checks them against
// the profile's declared ones, and builds the verifier's target: the cluster
// path when the task names a cluster, the install's namespace otherwise.
// cluster is the same cluster as fields, nil for a namespace target,
// changeRequested is the submission's ChangeRequested, and targets are its
// batch members (lib.TaskParameters.Targets, #9950), nil for none, which
// taskBatch checks. A non-empty bad is the parameters-invalid detail.
func taskTarget(env *lib.Envelope, prof lib.DispatchProfile, namespace string) (target capability.Scope, cluster *taskcred.Target, changeRequested bool, targets []lib.TaskTarget, bad string) {
	var msg lib.Message
	if err := json.Unmarshal(env.Payload, &msg); err != nil {
		return "", nil, false, nil, "the submission's message does not parse"
	}
	tp, _, err := lib.TaskParametersOf(msg.Parts)
	if err != nil {
		return "", nil, false, nil, err.Error()
	}
	changeRequested = tp.ChangeRequested
	params := tp.Parameters
	var missing []string
	for _, p := range prof.Parameters {
		if _, ok := params[p.Name]; p.Required && !ok {
			missing = append(missing, p.Name)
		}
	}
	if len(missing) > 0 {
		return "", nil, false, nil, "missing required parameters: " + strings.Join(missing, ", ")
	}
	project, hasProject := params[paramProject]
	location, hasLocation := params[paramLocation]
	clusterName, hasCluster := params[paramCluster]
	// A profile that declares project and neither location nor cluster
	// takes a project target (#6667, row 3): a submission naming a location
	// or a cluster for it is refused, so no cluster credential is minted for
	// a profile shaped to read a project.
	if takesProjectTarget(prof) && (hasLocation || hasCluster) {
		return "", nil, false, nil, fmt.Sprintf("profile %s takes a project target, so a task for it names no location or cluster", prof.Name)
	}
	switch {
	case takesProjectTarget(prof) && projectRequired(prof) && hasProject:
		// A project target (#6667, rows 3 and 4): the project alone. The
		// gateway resolves it for a built-in schedule's own run only, and
		// taskcred.Mint refuses it under any other trigger, so this mints
		// nothing for another source whatever reached here.
		// The value is one parameter token (lib.ValidateTaskParameters, on
		// the way in): no "/", so the scope is project/<id> and no other.
		return capability.Scope(projectTargetForm + project), &taskcred.Target{Project: project}, changeRequested, tp.Targets, ""
	case hasProject && hasLocation && hasCluster:
		c := taskcred.Target{Project: project, Location: location, Cluster: clusterName}
		return clusterScope(c), &c, changeRequested, tp.Targets, ""
	case hasProject || hasLocation || hasCluster:
		return "", nil, false, nil, "a cluster target needs all of project, location and cluster"
	case namespace == "":
		return "", nil, false, nil, "the task names no cluster and the dispatcher has no namespace to scope it to"
	}
	return capability.Scope(namespaceTarget + namespace), nil, changeRequested, tp.Targets, ""
}

// clusterScope is the verifier's target for cluster c: the one spelling of a
// cluster scope, for a task's single cluster and for each batch member.
func clusterScope(c taskcred.Target) capability.Scope {
	return capability.Scope(fmt.Sprintf(clusterTargetForm, c.Project, c.Location, c.Cluster))
}

// taskBatch checks a batch script child's members (#9950), as taskTarget
// read them from the task parameters: nil and no detail for a task that
// names none. lib.TaskParametersOf already holds the list to its wire
// bounds (1 to lib.BatchTargetsMax tokens, no cluster twice). This holds
// what the wire can't know: a pinned profile takes no batch, since the
// gateway sets its one cluster from the pin and nothing holds the other
// members to it; the first member is the cluster the parameters name
// (cluster, from taskTarget), so the task's single target stays its first
// member and the batch never widens it; and every member is a full
// cluster, since each is minted a cluster credential. A non-empty bad is
// the parameters-invalid detail.
func taskBatch(prof lib.DispatchProfile, targets []lib.TaskTarget, cluster *taskcred.Target) (members []taskcred.Target, bad string) {
	if len(targets) == 0 {
		return nil, ""
	}
	if prof.Pinned {
		return nil, fmt.Sprintf("profile %s is pinned to one cluster, so it takes no batch", prof.Name)
	}
	if cluster == nil || !cluster.IsCluster() {
		return nil, "a batch's parameters name no cluster for its first member"
	}
	members = make([]taskcred.Target, 0, len(targets))
	for i, t := range targets {
		m := taskcred.Target{Project: t.Project, Location: t.Location, Cluster: t.Cluster}
		switch {
		case m.Project == "" || !m.IsCluster():
			return nil, fmt.Sprintf("batch member %d is not a full cluster: it needs all of project, location and cluster", i+1)
		case i == 0 && m != *cluster:
			return nil, fmt.Sprintf("batch member 1 (%s) is not the cluster the task's parameters name (%s)", clusterScope(m), clusterScope(*cluster))
		}
		members = append(members, m)
	}
	return members, ""
}

// takesProjectTarget reports whether prof declares the project parameter and
// neither location nor cluster, and isn't pinned: the shape of a profile
// whose tasks read a project and no cluster (#6667, row 3). A pinned profile
// keeps its cluster target (row 4): the gateway sets its three target
// parameters from the pin whatever its card declares. Whether project is
// required doesn't matter here: refusing a cluster for a card that declares
// project optionally refuses more than row 3 needs, never less, and the
// gateway already refuses either parameter for such a card.
func takesProjectTarget(prof lib.DispatchProfile) bool {
	if prof.Pinned {
		return false
	}
	var project, other bool
	for _, p := range prof.Parameters {
		switch p.Name {
		case paramProject:
			project = true
		case paramLocation, paramCluster:
			other = true
		}
	}
	return project && !other
}

// parentChainSeparator joins a parent's chain in a parent-cycle refusal.
const parentChainSeparator = " → "

// profileParentRefusal re-checks a child whose parent is an AgentProfile task
// (#5686): the gateway holds it to these rules at mint, and this holds the
// child to them even when the gateway that sent it is an older one that
// never checked, during a roll or after a rollback. The parent is a profile
// task when the child's `via.session` names a profile this install
// dispatches; a session's child names its session pod instead. Such a child
// must carry the parent's scope (the gateway writes it with the parent's
// chain), its profile must not be on the parent's chain unless the parent
// heads it and starts its own profile once, and its target must lie inside
// the parent's scope, where the install's namespace scope holds any target
// the install admits. nil admits.
func profileParentRefusal(env *lib.Envelope, snap lib.DispatchConfig, prof lib.DispatchProfile, kind string, target capability.Scope) *refusal {
	if kind != lib.SubmitKindChild {
		return nil
	}
	via, err := capability.ViaFromAuthority(env.Authority)
	if err != nil || via == nil || !dispatchesProfile(snap, via.Session) {
		return nil
	}
	if via.Scope == "" {
		return &refusal{ReasonParentUnchecked, fmt.Sprintf("a child of profile %s's task carries no parent scope, so its chain and scope were never checked", via.Session)}
	}
	// A task whose scope is a project's runs no child (#6667, row 10),
	// whatever its profile's delegate list says: a project scope contains
	// each of its clusters, so a child would reach a cluster the task can't.
	if via.Scope.IsProject() {
		return &refusal{ReasonOutsideParentScope, fmt.Sprintf("profile %s's task reads a project (%s), and a project task runs no child", via.Session, via.Scope)}
	}
	chain := append(slices.Clone(via.ProfileChain), via.Session)
	headSelfNest := len(via.ProfileChain) == 0 && prof.Name == via.Session
	if slices.Contains(chain, prof.Name) && !headSelfNest {
		return &refusal{ReasonParentCycle, fmt.Sprintf("profile %s is already on its parent's chain (%s)", prof.Name, strings.Join(chain, parentChainSeparator))}
	}
	if via.Scope != capability.NamespaceScope(snap.Namespace) && !via.Scope.Contains(target) {
		return &refusal{ReasonOutsideParentScope, fmt.Sprintf("target %s is outside its parent's scope %s", target, via.Scope)}
	}
	return nil
}

// dispatchesProfile reports whether name is a profile in snap.
func dispatchesProfile(snap lib.DispatchConfig, name string) bool {
	for _, p := range snap.Profiles {
		if p.Name == name {
			return true
		}
	}
	return false
}

// projectRequired reports whether prof declares project as required: the
// project-shaped profile the gateway resolves a project target for (#6667,
// row 4). The location and cluster refusal above reads a declared project,
// required or not; the project target itself is minted only for a required
// one, as the gateway's takesProjectTarget requires.
func projectRequired(prof lib.DispatchProfile) bool {
	for _, p := range prof.Parameters {
		if p.Name == paramProject {
			return p.Required
		}
	}
	return false
}
