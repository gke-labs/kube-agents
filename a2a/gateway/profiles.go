package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"regexp"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The task parameters that name a cluster target. A profile that declares all
// three takes one (spec-profiles-dispatch.md, "Addressing"); the dispatcher
// joins them into the verifier's resource in this order.
const (
	paramProject  = "project"
	paramLocation = "location"
	paramCluster  = "cluster"
)

// The kinds a target's verifier resource names, in its order:
// project/P/location/L/cluster/C (capability.Scope's profile form).
const (
	scopeKindProject  = "project"
	scopeKindLocation = "location"
	scopeKindCluster  = "cluster"
)

// The refusals resolveProfile and checkTargetScope give, as reasons a caller
// prefixes for the room (refusalNotice). Each names what was asked, since the
// asker may not know the install's profiles or scope.
const (
	noticeProfileUnknown     = "there is no agent profile named %q"
	noticeProfilePinnedOther = "%s works only on cluster %s, not %s"
	noticeProfileNoTarget    = "%s needs a target cluster (project, location and cluster)"
	noticeProfileTakesNone   = "%s doesn't take a target cluster"
	// noticeProfileNoProject refuses a task for a project-shaped profile
	// (#6667, row 4: project and no location or cluster) that names no
	// project; noticeProfileProjectShape one that names a location or a
	// cluster for it; noticeProjectTargetSource a project target from any
	// source but a built-in schedule's own run (row 4, the I-97 narrowing).
	noticeProfileNoProject    = "%s needs a target project (project)"
	noticeProfileProjectShape = "%s reads a project: a task for it names no location or cluster"
	noticeProjectTargetSource = "%s reads a project, which only a built-in schedule's own run may ask for"
	// noticeProjectTargetNoScope refuses a project target on an install
	// that declares no scope, other than the management project (row 4).
	noticeProjectTargetNoScope = "project %s isn't this install's management project, and the install declares no scope"
	noticeProfileTier          = "%s doesn't run at tier %s"
	// noticeProfileScriptsOnly refuses a model turn for a profile that runs
	// scheduled scripts alone (spec.scriptsOnly, #5622).
	noticeProfileScriptsOnly = "%s accepts scripts only: it runs scheduled helper scripts, not requests; ask another agent"
	noticePinnedTier         = "cluster %s is pinned to %s, which doesn't allow tier %s"
	noticeProfileAmbiguous   = "more than one agent profile is pinned to cluster %s"
	noticeProfileNoGeneric   = "no agent profile serves cluster %s"
	noticeTargetExcluded     = "cluster %s is excluded from this install's scope"
	noticeTargetOutOfScope   = "cluster %s is outside this install's scope"
	noticeTargetUnconfirmed  = "can't confirm %s is in this install's scope yet"
	// noticeTargetStale refuses a target the resolved scope would decide,
	// when the resolved scope is missing, stale or from another declaration.
	noticeTargetStale = "can't confirm %s is in this install's scope yet (the resolved scope is stale)"
	// noticeTargetUnpublished refuses a target the resolved scope would decide,
	// when the document reads too-large or error; the second verb is that state.
	noticeTargetUnpublished = "can't confirm %s is in this install's scope (the resolved scope reads %s)"
	// noticeTargetUnreadable refuses a member project the publisher's probe
	// could not read; the second verb is the probe's outcome.
	noticeTargetUnreadable    = "can't confirm %s is in this install's scope (its project can't be read: %s)"
	noticeTargetParamsInvalid = "the task's parameters aren't valid: %v"
	noticeParamUndeclared     = "%s doesn't take parameter %q; it takes %s"
	noticeParamMissing        = "%s needs parameter %s; it takes %s"
	noticeProfileNoIdentity   = "an agent profile runs a task only for an identified requester"
	noticeProfileRouteFailed  = "the task couldn't be routed to its agent profile"
	// noticeProfileParentToPlatform refuses a profile task's delegation to
	// platform, whose child would be minted wider than its parent.
	noticeProfileParentToPlatform = "an agent profile's task delegates only to another agent profile"
	// noticeUnattendedChild refuses a scheduled run's child whose profile
	// doesn't allow unattended runs (#6744).
	noticeUnattendedChild = "%s doesn't take scheduled work, so a scheduled run can't hand it a task"
	// noticeBelowScheduleSession refuses a delegation from a session turn
	// in a chain a schedule started: such a turn never gets the delegate
	// tool (wakeMayDelegate), so one arriving anyway is refused here too.
	noticeBelowScheduleSession = "a turn in a chain a schedule started doesn't delegate"
	// noticeScriptChildParent refuses a script child (#8282) asked for by a
	// task that isn't a script run, and says what works instead (chat_ux.md,
	// "A failure is one plain line").
	noticeScriptChildParent = "only a scheduled script run can hand a script to another agent; ask for the work in words instead"
	// noticeUnknownScript refuses a script child whose script the child
	// profile's card doesn't name.
	noticeUnknownScript = "%s has no script %s"
	// noticeScriptNeedsCluster refuses a script child whose target names no
	// cluster: the dispatcher runs a child script only for one.
	noticeScriptNeedsCluster = "%s runs a script only on a cluster; name one, or hand the script to an agent whose card lists it and takes a cluster"
	// noticeWakeNotGranted refuses a delegation from a wake the gateway
	// didn't let delegate again (wakeMayDelegate): it has no delegate tool,
	// so one arriving anyway is refused.
	noticeWakeNotGranted = "this turn reports what came back and wasn't let delegate again"
	// noticeWakeToPlatform refuses a wake's delegation to platform: a wake
	// delegates only to an agent profile.
	noticeWakeToPlatform = "a turn that reports what came back hands work on only to an agent profile; a change still needed is for the person to ask for"
	// The profile parent's chain and scope refusals (#5686). The chain and
	// scope named are the parent's own.
	noticeProfileCycle         = "%s is already working on this request above this task (%s), so it can't take it again"
	noticeOutsideParentScope   = "%s is outside this task's %s; it delegates only within that cluster"
	noticeChildWiderThanParent = "a task with no target cluster is wider than this task's %s; name a cluster inside it"
	noticeParentScopeUnknown   = "this task started before its delegations were checked, so it can't delegate; ask again to start a new task"
	// noticeProjectParent refuses a project task's delegation (#6667, row 10).
	noticeProjectParent       = "a task that reads a project starts no other task"
	noticeParentChainMismatch = "this task's delegation history can't be verified, so it can't delegate; ask again to start a new task"
	// noticeParentScopeStale: the parent's scope is neither a cluster nor this
	// install's, as when the install's namespace changed under an open task.
	noticeParentScopeStale = "this task's scope no longer matches this install, so it can't delegate; ask again to start a new task"
	// noticeChainSeparator joins a chain's profiles in noticeProfileCycle.
	noticeChainSeparator = " → "
	// noticePlatformTakesNoParameters: platform takes its target from the text.
	noticePlatformTakesNoParameters = "platform takes no parameters; put the target in the text"
	// noticeProfileWhileRunning refuses a turn naming a profile while the
	// conversation has a task running, which would otherwise be steered
	// into that task with the profile dropped.
	noticeProfileWhileRunning = "a task is still running here; stop it or wait for it before asking an agent profile"
	// noticeConfirmWhileRunning refuses a confirm (IntentConfirm) while
	// the conversation has a task running, which a steer can't grant.
	noticeConfirmWhileRunning = "a task is still running here; stop it or wait for it before confirming a change"
	// noticeOptionClickWhileRunning refuses a click on an incident option
	// (a fixed option reply, chattext.IsOptionReply) while the conversation
	// has a task running, or a turn waiting at the session cap: the click
	// starts nothing then. The clicked message keeps its buttons.
	noticeOptionClickWhileRunning = "a task is still running here; click the option again once it has finished"
	// noticeOptionClickNoReport refuses a click on an incident option whose
	// turn would run on a session pod while the gateway holds no report for
	// the clicked message (unreportedOptionClick): the click starts nothing.
	// The clicked message keeps its buttons. By the design page the notify
	// route keeps no triage of an alert, so a click on an alert's option is
	// expected to get it on that route; one whose report is kept goes on.
	// The one source of these words: the queued notice of a retry from the
	// session cap's line carries them too (session_cap_queue.go).
	noticeOptionClickNoReport = "this button does not work in this thread; say what to apply in your own words"
	// noticeOptionClickNewerReport refuses a click on an incident option
	// that carries the mark of a card held to its thread's newest report
	// (InboundMessage.NewestOnly) when a newer report is in the thread
	// (heldClickRefusal): the click starts nothing. The message of a direct
	// click keeps its buttons; a retry from the session cap's line lost its
	// buttons when the click took its place in the line. The newest report
	// may have no buttons left, or none at all, so the line also names the
	// way of each refused click: the person's own words. The one source of
	// these words: the queued notice of a retry from the session cap's line
	// carries them too (session_cap_queue.go).
	noticeOptionClickNewerReport = "the card you clicked is from an earlier report and a newer report is in this thread; use the buttons of the newest report, or say what to apply in your own words"
	// noticeOptionClickCardUntied refuses the same marked click when the
	// gateway can tie it to no report: it holds none as the clicked message,
	// and the thread's stored row is gone, names no message or could not be
	// read, or the gateway has no bucket. The age of the card is one cause
	// among these, so the line names none. The buttons are as for the line
	// above.
	noticeOptionClickCardUntied = "the card you clicked can no longer be acted on; say what to apply in your own words"
	// noticeProfileNoCapability refuses a profile task whose grant couldn't
	// be minted: its grant carries the tier and target the dispatcher checks.
	noticeProfileNoCapability = "⚠️ not started: could not mint this task's capability"
)

// The prefixes a profile refusal is posted under.
const (
	noticeTurnNotStarted       = "⚠️ not started: "
	noticeDelegationRefusedFor = "⚠️ delegation refused: "
	// noticeDelegationNotStarted begins a profile parent's word that its
	// request was accepted but started no child (#4860).
	noticeDelegationNotStarted = "⚠️ delegation didn't start: "
	// noticeProfileDoesNotDelegate refuses a task of a profile whose card
	// doesn't say it delegates (AgentProfile spec.delegates, #6789).
	noticeProfileDoesNotDelegate = "%s isn't set up to hand tasks on"
	// noticeDelegationRounds refuses a profile parent's request made once
	// its task has used its delegation rounds (delegation.rounds), with
	// the count.
	noticeDelegationRounds = "this task has used its %d delegation round%s"
	// noticeDelegationRoundsChildren follows noticeDelegationRounds when
	// the rounds used minted children: they still report back.
	noticeDelegationRoundsChildren = "; the tasks it started will still report back"
	// noticeDelegationRoundBusy refuses a profile parent's request made
	// with rounds left while its current round hasn't settled on the
	// gateway (delegation.busy): an end still to send, or a child still
	// routed. No "still report back" here: the worker has had an end for
	// every entry by then, and drops a later one (#7547).
	noticeDelegationRoundBusy = "this task's last round of delegated tasks hasn't finished on the gateway, so another round can't start yet"
)

// How noticeParamUndeclared and noticeParamMissing spell a profile's
// declared parameters: each name, marked when a task must carry it, or
// paramsNone for a profile that declares none.
const (
	paramRequiredMark = " (required)"
	paramListSep      = ", "
	paramsNone        = "none"
)

// childNeverStarted is a child's end when it never reached an executor.
const childNeverStarted = "the delegated task never started"

// childResultCutNote ends a child result cut to lib.ChildResultTextCap.
const childResultCutNote = " … (cut; the child's full result is on its own task)"

// profileGrantDelegate is the principal a profile task's grant names as its
// delegate: the dispatcher, which resolves the grant when it asks the
// verifier whether the task may run (the contract on #3655, section 6). The
// verifier resolves an entry only for the caller it names.
const profileGrantDelegate = "dispatcher"

// mintTaskCapability mints a task's root grant: against the resolved profile
// for a profile route, binding claims (runClaimsFor, the same value the
// submission's authority block claims) and the route's child script, and as
// mintCapability does for everything else. It is the one gateway writer of a
// grant's ChildScript, which it takes from the route alone: a child's grant
// is a fresh root, so nothing of the parent's grant reaches it.
func (g *Gateway) mintTaskCapability(ctx context.Context, taskID, addressee string, route *profileRoute, claims capability.RunClaims) (*capability.Ref, error) {
	if route == nil {
		return g.mintCapability(ctx, taskID, addressee)
	}
	ref, err := g.capMinter().Mint(ctx, taskID, capability.Entry{
		Tier:         route.Tier,
		Scope:        route.Scope,
		Profile:      route.Profile,
		Delegate:     profileGrantDelegate,
		Requester:    claims.Requester,
		Interactive:  claims.Interactive,
		ScheduledRun: claims.ScheduledRun,
		ChildScript:  route.ChildScript,
	})
	if err != nil {
		return nil, err
	}
	return &ref, nil
}

// routeChildScript is the child script a task's route carries, "" for a task
// with no profile route.
func routeChildScript(route *profileRoute) string {
	if route == nil {
		return ""
	}
	return route.ChildScript
}

// submissionDepth is the depth a submission's authority block carries
// (#9355): a profile child's recorded depth, at least 1, and 0 (no key) for
// anything else, which the dispatcher never reads a depth from.
func submissionDepth(ts taskStart) int {
	if ts.Route == nil || ts.Route.Kind != lib.SubmitKindChild {
		return 0
	}
	return max(1, ts.Depth)
}

// submissionPayload is the submission's message: the text, for a profile
// route with parameters, a change requested or a turn cap the
// taskParameters part beside it, and any extra parts after (a session
// turn's delegateTargets).
// A task addressed to platform or a session carries no taskParameters part:
// the dispatcher is its only reader, and the entry keeps changeRequested for
// the profile children such a task delegates.
func submissionPayload(text, taskID, contextID string, route *profileRoute, changeRequested bool, extra ...lib.Part) ([]byte, error) {
	parts := []lib.Part{{Kind: "text", Text: text}}
	if route != nil && (len(route.Params) > 0 || changeRequested || route.MaxTurns > 0) {
		params, err := lib.TaskParametersPart(lib.TaskParameters{Parameters: route.Params, ChangeRequested: changeRequested, MaxTurns: route.MaxTurns})
		if err != nil {
			return nil, err
		}
		parts = append(parts, params)
	}
	return messagePayloadParts(append(parts, extra...), taskID, contextID)
}

// lineProfile is the profile a profile task was routed to, top-level or a
// delegated child, for its status line (OutMessage.Profile), and "" for a
// task not routed to a profile (#9238). A console client keys the line to the
// task by it; only a top-level task's line also names its turn
// (topInReplyTo), so a child's line is never taken for the turn's task.
func lineProfile(route *profileRoute) string {
	if route == nil {
		return ""
	}
	return route.Profile
}

// topInReplyTo is the message id of the turn that started a top-level
// profile task, for its status line (OutMessage.InReplyTo), and "" for any
// other task.
func topInReplyTo(ts taskStart) string {
	if ts.Route == nil || ts.Route.Kind != lib.SubmitKindTop {
		return ""
	}
	return ts.MessageID
}

// lineParent is the task that delegated a profile child, for its status
// line (OutMessage.ParentTaskID, #9395), and "" for any other task: a
// top-level task, a wake, or a child routed to the platform agent or a
// session, whose line names no profile.
func lineParent(ts taskStart) string {
	if ts.Route == nil || ts.Role != taskRoleChild {
		return ""
	}
	return ts.ParentTaskID
}

// submissionSubject is where a new task is published: a profile's submission
// subject, carrying the tier and kind its durables route on, or the
// addressee's .in subject for platform and sessions.
func submissionSubject(addressee, taskID string, route *profileRoute) string {
	if route == nil {
		return lib.TaskInSubject(addressee, taskID)
	}
	return lib.TaskSubmitSubject(route.Profile, string(route.Tier), route.Kind, taskID)
}

// takesTarget reports whether a profile's card declares the three
// parameters that name a cluster (the contract on #3655, addendum 1).
func takesTarget(c lib.AgentCard) bool {
	have := map[string]bool{}
	for _, p := range c.Parameters {
		have[p.Name] = true
	}
	return have[paramProject] && have[paramLocation] && have[paramCluster]
}

// clusterTarget is a cluster a task is addressed to, or, with no location and
// no cluster, a project (#6667: a project-shaped profile's target, resolved
// for a built-in schedule's own run alone).
type clusterTarget struct {
	Project, Location, Cluster string
}

func (t clusterTarget) String() string {
	if t.isProject() {
		return t.Project
	}
	return strings.Join([]string{t.Project, t.Location, t.Cluster}, "/")
}

// isProject reports a project target: a project and no location or cluster.
func (t clusterTarget) isProject() bool {
	return t.Project != "" && t.Location == "" && t.Cluster == ""
}

func (t clusterTarget) matches(r *lib.ClusterRef) bool {
	return r != nil && r.ProjectID == t.Project && r.Location == t.Location && r.Cluster == t.Cluster
}

// covers reports whether a task at t reaches the cluster r pins: the same
// cluster, or, for a project target, any cluster in its project.
func (t clusterTarget) covers(r *lib.ClusterRef) bool {
	if t.isProject() {
		return r != nil && r.ProjectID == t.Project
	}
	return t.matches(r)
}

// scope is the target as the verifier's resource: project/P/location/L/cluster/C,
// or project/P for a project target.
func (t clusterTarget) scope() capability.Scope {
	if t.isProject() {
		return capability.Scope(scopeKindProject + "/" + t.Project)
	}
	return capability.Scope(strings.Join([]string{scopeKindProject, t.Project, scopeKindLocation, t.Location, scopeKindCluster, t.Cluster}, "/"))
}

// takesProjectTarget reports a project-shaped profile (#6667, row 4): its card
// declares project as required and neither location nor cluster, and it isn't
// pinned. The dispatcher mints the same shape (takesProjectTarget plus
// projectRequired in a2a/dispatch).
func takesProjectTarget(c lib.AgentCard) bool {
	if c.ClusterRef != nil {
		return false
	}
	project := false
	for _, p := range c.Parameters {
		switch p.Name {
		case paramProject:
			project = p.Required
		case paramLocation, paramCluster:
			return false
		}
	}
	return project
}

// refusedFor is refused with notice for t, reading "project P" where a scope
// notice reads "cluster %s" when t is a project target.
func refusedFor(t clusterTarget, notice string, args ...any) error {
	if t.isProject() {
		notice = strings.Replace(notice, "cluster %s", "project %s", 1)
	}
	return refused(notice, args...)
}

// targetOf reads a cluster target out of task parameters. ok is false when
// none of the three is set; partial is true when some but not all are.
func targetOf(params map[string]string) (t clusterTarget, ok, partial bool) {
	t = clusterTarget{Project: params[paramProject], Location: params[paramLocation], Cluster: params[paramCluster]}
	set := 0
	for _, v := range []string{t.Project, t.Location, t.Cluster} {
		if v != "" {
			set++
		}
	}
	return t, set == 3, set > 0 && set < 3
}

// profileDirectory is the gateway's view of the profiles it can address, kept
// from their cards on DIRECTORY (a2a.agents.<profile>). Safe for concurrent
// use; a nil directory reads as empty.
type profileDirectory struct {
	mu    sync.RWMutex
	cards map[string]lib.AgentCard
}

func newProfileDirectory() *profileDirectory {
	return &profileDirectory{cards: map[string]lib.AgentCard{}}
}

// put records a card, or forgets the profile when card is nil (a deleted
// profile's card).
func (d *profileDirectory) put(name string, card *lib.AgentCard) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if card == nil {
		delete(d.cards, name)
		return
	}
	d.cards[name] = *card
}

func (d *profileDirectory) lookup(name string) (lib.AgentCard, bool) {
	if d == nil {
		return lib.AgentCard{}, false
	}
	d.mu.RLock()
	defer d.mu.RUnlock()
	c, ok := d.cards[name]
	return c, ok
}

// names is every profile the directory holds.
func (d *profileDirectory) names() []string {
	d.mu.RLock()
	defer d.mu.RUnlock()
	out := make([]string, 0, len(d.cards))
	for name := range d.cards {
		out = append(out, name)
	}
	return out
}

// pinnedToForTurns is pinnedTo less the profiles whose card says
// scriptsOnly (#5622): the profiles a task addressed to a yielding profile
// may be handed to. A scriptsOnly profile pinned to a cluster runs its
// scripts there and takes no model turn, so it neither takes the generic
// agent's turns for that cluster nor makes them ambiguous. Its tiers still
// bound the cluster's other profiles (checkPinnedTiers), as any pin's do.
func (d *profileDirectory) pinnedToForTurns(t clusterTarget) []string {
	var out []string
	for _, name := range d.pinnedTo(t) {
		if c, ok := d.lookup(name); ok && c.ScriptsOnly {
			continue
		}
		out = append(out, name)
	}
	return out
}

// pinnedTo is every profile pinned to t, in name order.
func (d *profileDirectory) pinnedTo(t clusterTarget) []string {
	if d == nil {
		return nil
	}
	d.mu.RLock()
	defer d.mu.RUnlock()
	var out []string
	for name, c := range d.cards {
		if t.covers(c.ClusterRef) {
			out = append(out, name)
		}
	}
	sort.Strings(out)
	return out
}

// profileRoute is a task addressed to an AgentProfile: what the gateway mints
// the grant against and the subject it submits on.
type profileRoute struct {
	Profile string
	Tier    capability.Tier
	Kind    string
	Params  map[string]string
	Scope   capability.Scope
	// MaxTurns is a trigger run's cap on its model turns (a schedule's
	// spec.maxTurns), carried on the task's taskParameters part; zero is
	// none. Only a trigger run sets it: a child task keeps its own
	// profile's cap (#8121).
	MaxTurns int32
	// ChildScript is a script child's script (#8282), set only by
	// delegateEntryCheck from that child's own delegate entry, once the
	// child's card names it (cardListsScript). mintTaskCapability mints it
	// into the child's grant and startTaskWith into its authority block;
	// empty on every other route, so no other task's grant names one.
	ChildScript string
}

// routeAuthors is the people a task is routed for, as its call site knows
// them: delegateAuthors' three results for a turn and for a session's
// delegation. The zero value is a task with no author of its own: a profile
// parent's delegation, and a schedule's or a trigger's run. The route
// functions carry it to resolveProfile, and no route rule reads it.
type routeAuthors struct {
	Authors []TaskRequester
	// Unknown and Approximate are delegateAuthors' unknown and approximate.
	Unknown     bool
	Approximate bool
	// BuiltinScheduleRun says the route is a built-in schedule's own run
	// (its trigger submission), the one source a project target resolves
	// for (#6667, row 4). Every other route leaves it false, and a
	// project-shaped profile is refused there.
	BuiltinScheduleRun bool
}

// errRefused carries a notice for the room.
type errRefused struct{ notice string }

func (e errRefused) Error() string { return e.notice }

// refusalNotice is err's notice for the room after prefix (the turn's own
// "not started" or a delegation's "delegation refused"): a refusal's reason,
// or a generic line for anything else, whose detail stays in the log.
func refusalNotice(prefix string, err error) string {
	var r errRefused
	if errors.As(err, &r) {
		return prefix + r.notice
	}
	return prefix + noticeProfileRouteFailed
}

func refused(format string, args ...any) error {
	return errRefused{notice: fmt.Sprintf(format, args...)}
}

// resolveProfile picks the profile a task addressed to `addressee` with
// `params` goes to (spec-profiles-dispatch.md, "Addressing", step 1):
//   - addressed to a pinned profile, the target must be its cluster;
//   - addressed to a profile that takes a target and yields to pinned
//     profiles (the generic cluster agent), a profile pinned to that target
//     gets it instead, and otherwise the addressed profile does;
//   - addressed to any other profile that takes a target (a specialist), the
//     addressed profile keeps it, pinned cluster or not;
//   - addressed to an unpinned project-shaped profile, the target is the
//     project alone, for a built-in schedule's own run only (#6667);
//   - addressed to a profile that takes none, the task carries no target.
//
// Two profiles pinned to one cluster is refused rather than guessed between.
func resolveProfile(dir *profileDirectory, addressee string, params map[string]string, authors routeAuthors) (string, *clusterTarget, error) {
	if err := lib.ValidateTaskParameters(params); err != nil {
		return "", nil, refused(noticeTargetParamsInvalid, err)
	}
	card, ok := dir.lookup(addressee)
	if !ok {
		// The addressee is the asker's to write, so the room gets it capped.
		return "", nil, refused(noticeProfileUnknown, truncateRunes(addressee, delegateAddresseeLogCap))
	}
	target, hasTarget, partial := targetOf(params)
	switch {
	case card.ClusterRef != nil:
		if card.ClusterRef.ProjectID == "" || card.ClusterRef.Location == "" || card.ClusterRef.Cluster == "" {
			// A pin names a whole cluster (the CRD holds each field to at
			// least one character); one that doesn't is refused, never read
			// as a project target that skipped its source check.
			return "", nil, refused(noticeProfileNoTarget, addressee)
		}
		if partial {
			// Half a target names no cluster, and filling the rest from
			// the pin would run the task somewhere the asker didn't say.
			return "", nil, refused(noticeProfileNoTarget, addressee)
		}
		if !hasTarget {
			// A pinned profile's target is its own cluster.
			t := clusterTarget{Project: card.ClusterRef.ProjectID, Location: card.ClusterRef.Location, Cluster: card.ClusterRef.Cluster}
			return addressee, &t, nil
		}
		if !target.matches(card.ClusterRef) {
			ref := clusterTarget{Project: card.ClusterRef.ProjectID, Location: card.ClusterRef.Location, Cluster: card.ClusterRef.Cluster}
			return "", nil, refused(noticeProfilePinnedOther, addressee, ref, target)
		}
		return addressee, &target, nil
	case takesProjectTarget(card):
		// A project target (#6667, row 4; this release mints the top task's
		// alone, and a child below it follows): the project alone, and only
		// for a built-in schedule's own run. A child, a person's turn, a
		// session's delegation, a user schedule's run and an event trigger
		// are refused.
		if params[paramLocation] != "" || params[paramCluster] != "" {
			return "", nil, refused(noticeProfileProjectShape, addressee)
		}
		if params[paramProject] == "" {
			return "", nil, refused(noticeProfileNoProject, addressee)
		}
		if !authors.BuiltinScheduleRun {
			return "", nil, refused(noticeProjectTargetSource, addressee)
		}
		t := clusterTarget{Project: params[paramProject]}
		return addressee, &t, nil
	case takesTarget(card):
		if !hasTarget {
			return "", nil, refused(noticeProfileNoTarget, addressee)
		}
		if !card.YieldToPinned {
			return addressee, &target, nil
		}
		switch pinned := dir.pinnedToForTurns(target); len(pinned) {
		case 0:
			return addressee, &target, nil
		case 1:
			return pinned[0], &target, nil
		default:
			return "", nil, refused(noticeProfileAmbiguous, target)
		}
	default:
		if hasTarget || partial {
			return "", nil, refused(noticeProfileTakesNone, addressee)
		}
		return addressee, nil, nil
	}
}

// scopeDeclaration is the operator's rendered spec.scope (scope.json, the
// file the platform agent also reads; renderScopeJSON in the operator).
type scopeDeclaration struct {
	Present       bool     `json:"present"`
	Projects      []string `json:"projects"`
	Folders       []string `json:"folders"`
	Organizations []string `json:"organizations"`
	// SharedVpcHosts and MetricsScopes are selectors whose member projects
	// the reconcile resolves, like folders and organizations.
	SharedVpcHosts []string `json:"sharedVpcHosts"`
	MetricsScopes  []string `json:"metricsScopes"`
	MaxProjects    *int     `json:"maxProjects"`
	Exclude        struct {
		Projects []string `json:"projects"`
		Clusters []struct {
			ProjectID   string `json:"projectId"`
			Location    string `json:"location"`
			ClusterName string `json:"clusterName"`
		} `json:"clusters"`
	} `json:"exclude"`
}

// errNoScopeFile is loadScope's answer when the file isn't there: an operator
// that renders none into the gateway pod.
var errNoScopeFile = errors.New("no scope file")

func loadScope(path string) (*scopeDeclaration, error) {
	raw, err := os.ReadFile(path) // #nosec G304 -- the scope file the operator renders into the pod
	if errors.Is(err, os.ErrNotExist) {
		return nil, errNoScopeFile
	}
	if err != nil {
		return nil, err
	}
	var d scopeDeclaration
	if err := json.Unmarshal(raw, &d); err != nil {
		return nil, fmt.Errorf("scope file %s: %w", path, err)
	}
	return &d, nil
}

// checkTargetScope refuses a target outside the install's scope
// (spec-profiles-dispatch.md, "Addressing", step 2). An exclusion always
// refuses. A declared project list admits only its projects. Past that, a
// project a folder, organization, Shared VPC host or Metrics Scope may reach
// can't be confirmed from the declaration, so it refuses with errUnresolved,
// which Gateway.checkScope settles against the resolved scope: "not
// excluded" isn't "in scope". An install that declares no scope draws no
// boundary, as the platform agent reads it, so only exclusions apply. A nil
// declaration (no file rendered, or one that didn't parse) refuses every
// target.
func checkTargetScope(decl *scopeDeclaration, management string, t clusterTarget) error {
	if decl == nil {
		return refusedFor(t, noticeTargetUnconfirmed, t)
	}
	// The management project is always in scope, and an exclude.projects
	// entry matching it is ignored, as the reconcile does. Its own
	// clusters can still be excluded by name below.
	isManagement := management != "" && t.Project == management
	// A number entry also drops the project the number names, which the
	// reconcile ties to an ID through Metrics Scope naming. The declaration
	// has no number for an ID; the resolved scope does (its
	// excludedProjects), so only a target it decides can be confirmed.
	numberUnresolved := false
	if !isManagement {
		excluded, err := projectExcluded(t.Project, decl.Exclude.Projects)
		if err != nil {
			return refusedFor(t, noticeTargetUnconfirmed, t)
		}
		if excluded {
			return refusedFor(t, noticeTargetExcluded, t)
		}
		numberUnresolved = !isProjectNumber(t.Project) && slices.ContainsFunc(decl.Exclude.Projects, isProjectNumber)
	}
	for _, c := range decl.Exclude.Clusters {
		if c.ProjectID == t.Project && c.Location == t.Location && c.ClusterName == t.Cluster {
			return refusedFor(t, noticeTargetExcluded, t)
		}
	}
	explicit := slices.Contains(decl.Projects, t.Project)
	if numberUnresolved && (!decl.Present || explicit || !declaresResolution(decl)) {
		return refusedFor(t, noticeTargetUnconfirmed, t)
	}
	if !decl.Present && t.isProject() && !isManagement {
		// With no scope declared a cluster target of any project is
		// admitted (only exclusions apply), but a project target is the
		// management project's alone (#6667, row 4).
		return refused(noticeProjectTargetNoScope, t.Project)
	}
	if !decl.Present || isManagement {
		return nil
	}
	if explicit {
		return nil
	}
	if declaresResolution(decl) {
		// Only the resolved scope can confirm a project a folder,
		// organization or selector reaches (Gateway.checkScope).
		return errUnresolved{errRefused{notice: refusedFor(t, noticeTargetUnconfirmed, t).Error()}}
	}
	return refusedFor(t, noticeTargetOutOfScope, t)
}

// projectExcluded matches a project against exclude.projects as the
// reconcile's _excluded_by does: an entry is a project ID or a shell-style
// glob over IDs, and an all-digit project (a number) matches only an equal
// entry. A number entry against an ID target is checkTargetScope's to refuse. An entry that can't be compiled is an error, so the caller refuses
// rather than admitting a project the entry may have meant to drop.
func projectExcluded(project string, patterns []string) (bool, error) {
	if isProjectNumber(project) {
		return slices.Contains(patterns, project), nil
	}
	for _, pattern := range patterns {
		re, err := regexp.Compile(fnmatchRegexp(pattern))
		if err != nil {
			return false, fmt.Errorf("exclude.projects entry %q: %w", pattern, err)
		}
		if re.MatchString(project) {
			return true, nil
		}
	}
	return false, nil
}

func isProjectNumber(project string) bool {
	if project == "" {
		return false
	}
	for _, r := range project {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

// fnmatchRegexp translates a shell-style glob to an anchored regexp the way
// Python's fnmatch.translate does: * and ? match any run and any one
// character, [seq] and [!seq] are sets, a ] first in a set is literal, and a
// [ with no closing ] is a literal [.
func fnmatchRegexp(pattern string) string {
	var b strings.Builder
	b.WriteString("^(?s:")
	runes := []rune(pattern)
	for i := 0; i < len(runes); i++ {
		switch c := runes[i]; c {
		case '*':
			b.WriteString(".*")
			for i+1 < len(runes) && runes[i+1] == '*' {
				i++
			}
		case '?':
			b.WriteString(".")
		case '[':
			j := i + 1
			if j < len(runes) && runes[j] == '!' {
				j++
			}
			if j < len(runes) && runes[j] == ']' {
				j++
			}
			for j < len(runes) && runes[j] != ']' {
				j++
			}
			if j >= len(runes) {
				b.WriteString(`\[`)
				continue
			}
			set := runes[i+1 : j]
			i = j
			switch {
			case len(set) == 0:
				b.WriteString(`[^\x00-\x{10FFFF}]`)
			case len(set) == 1 && set[0] == '!':
				b.WriteString(".")
			default:
				b.WriteString("[")
				k := 0
				if set[0] == '!' {
					b.WriteString("^")
					k = 1
				}
				for ; k < len(set); k++ {
					switch set[k] {
					case '\\', '[', '^':
						b.WriteString(`\`)
					}
					b.WriteRune(set[k])
				}
				b.WriteString("]")
			}
		default:
			b.WriteString(regexp.QuoteMeta(string(c)))
		}
	}
	b.WriteString(")$")
	return b.String()
}

// profileRouteFor resolves addressee and params to the route a task takes:
// the resolved profile, the target checked against the install's scope, and
// the grant's scope (spec-profiles-dispatch.md, "Addressing", steps 1 to 3).
// A pinned profile addressed with no target gets its own cluster's three
// parameters, so the submission names its target either way. A task with no
// target is scoped to the install's namespace.
func (g *Gateway) profileRouteFor(addressee string, params map[string]string, tier capability.Tier, kind string, authors routeAuthors) (*profileRoute, error) {
	return g.profileRouteWith(addressee, params, tier, kind, true, authors)
}

// profileRouteWith is profileRouteFor, with the target's install-scope check
// (checkScope) left out when scopeChecked is false. Only the probe behind a
// profile parent's delegate list does that (profileDelegateTargets), for a
// profile whose cluster the parent's worker will choose: whether that cluster
// is in scope is checked when the delegation arrives, through
// profileRouteFor. Every route a task is minted on is checked.
func (g *Gateway) profileRouteWith(addressee string, params map[string]string, tier capability.Tier, kind string, scopeChecked bool, authors routeAuthors) (*profileRoute, error) {
	return g.profileRouteRunning(addressee, params, tier, kind, scopeChecked, "", authors)
}

// scriptRouteFor is profileRouteFor for a schedule's run, which names the
// script it runs, or "" for a run with a prompt: only a script run reaches a
// profile whose card says scriptsOnly.
func (g *Gateway) scriptRouteFor(addressee string, params map[string]string, tier capability.Tier, kind, script string, authors routeAuthors) (*profileRoute, error) {
	return g.profileRouteRunning(addressee, params, tier, kind, true, script, authors)
}

// profileRouteRunning is profileRouteWith for a task that runs script, or a
// model turn when script is "". Every route is resolved here, so a
// scriptsOnly profile (AgentProfile spec.scriptsOnly, #5622) is refused a
// chat turn, a model child and a schedule run with a prompt alike, and a
// delegating task's target list (profileDelegateTargets, which probes
// through here) offers it only for a script child (#8282), whose script is
// the delegate entry's own, checked against the card by delegateEntryCheck.
func (g *Gateway) profileRouteRunning(addressee string, params map[string]string, tier capability.Tier, kind string, scopeChecked bool, script string, authors routeAuthors) (*profileRoute, error) {
	if g.routeAuthorsHook != nil {
		g.routeAuthorsHook(addressee, kind, authors)
	}
	profile, target, err := resolveProfile(g.profiles, addressee, params, authors)
	if err != nil {
		return nil, err
	}
	// The dispatcher has a durable only for each tier the profile allows
	// (its card's tiers), so a submission at another tier would sit with
	// nothing to consume it until the never-started heal. A card with no
	// tiers is from an operator that predates them, and isn't checked.
	card, haveCard := g.profiles.lookup(profile)
	if haveCard && card.ScriptsOnly && script == "" {
		return nil, refused(noticeProfileScriptsOnly, profile)
	}
	if haveCard && len(card.Tiers) > 0 && !slices.Contains(card.Tiers, string(tier)) {
		return nil, refused(noticeProfileTier, profile, tier)
	}
	if err := g.checkPinnedTiers(profile, target, tier); err != nil {
		return nil, err
	}
	route := &profileRoute{Profile: profile, Tier: tier, Kind: kind, Params: maps.Clone(params),
		Scope: capability.NamespaceScope(g.cfg.Namespace)}
	if target == nil {
		if haveCard {
			if err := checkDeclaredParameters(profile, card, route.Params); err != nil {
				return nil, err
			}
		}
		return route, nil
	}
	if scopeChecked {
		decl, err := loadScope(g.cfg.ScopeFile)
		if err != nil {
			g.log.Warn("scope file unreadable; refusing the target", "path", g.cfg.ScopeFile, "err", err)
			decl = nil
		}
		if err := g.checkScope(decl, *target); err != nil {
			return nil, err
		}
	}
	if route.Params == nil {
		route.Params = map[string]string{}
	}
	if target.isProject() {
		// A project target's task names its project alone (row 3).
		route.Params[paramProject] = target.Project
	} else {
		route.Params[paramProject], route.Params[paramLocation], route.Params[paramCluster] = target.Project, target.Location, target.Cluster
	}
	// The merge can make a valid set invalid: a pin's cluster added to a set
	// at the cap, or a clusterRef value the CRD admits and the parameter
	// grammar doesn't. Refused here, before the mint, with the notice.
	if err := lib.ValidateTaskParameters(route.Params); err != nil {
		return nil, refused(noticeTargetParamsInvalid, err)
	}
	if haveCard {
		if err := checkDeclaredParameters(profile, card, route.Params); err != nil {
			return nil, err
		}
	}
	route.Scope = target.scope()
	return route, nil
}

// checkPinnedTiers keeps a pin's tiers as the cap on its cluster when a task
// for that cluster stays with another profile: a specialist that doesn't
// yield to pinned profiles keeps its persona there, but not a tier the pin
// refuses (spec-profiles-dispatch.md, "Tiers and identity"). A pin only ever
// narrows, so every profile pinned to the target is checked, and a card with
// no tiers (an operator from before them) isn't. The tier is matched by name:
// a task runs with its tier's identity, so a pin that lists one tier of a mode
// doesn't admit another of the same mode (#9769).
func (g *Gateway) checkPinnedTiers(profile string, target *clusterTarget, tier capability.Tier) error {
	if target == nil {
		return nil
	}
	for _, pin := range g.profiles.pinnedTo(*target) {
		if pin == profile {
			continue
		}
		if card, ok := g.profiles.lookup(pin); ok && len(card.Tiers) > 0 && !slices.Contains(card.Tiers, string(tier)) {
			return refusedFor(*target, noticePinnedTier, *target, pin, tier)
		}
	}
	return nil
}

// checkPinnedScheduledWork holds every profile pinned to target, other than
// profile, to taking scheduled work: a tier of the unattended mode on its
// card, by mode, whatever it is called (#9769). It is the scheduled-child
// rule's pin check alone: that child runs at read, with read's identity, which
// checkPinnedTiers holds to each pin, so only the pin's consent to scheduled
// work is asked here, not a tier the child never runs at. A card with no
// tiers isn't checked, as in checkPinnedTiers.
func (g *Gateway) checkPinnedScheduledWork(profile string, target *clusterTarget) error {
	if target == nil {
		return nil
	}
	for _, pin := range g.profiles.pinnedTo(*target) {
		if pin == profile {
			continue
		}
		if card, ok := g.profiles.lookup(pin); ok && len(card.Tiers) > 0 && !cardListsUnattendedMode(card) {
			return refused(noticePinnedTier, *target, pin, capability.TierUnattended)
		}
	}
	return nil
}

// checkDeclaredParameters holds a task's parameters to what the resolved
// profile's card declares: a name it doesn't declare is refused, and so is a
// required one the set leaves out. A pinned profile takes its own cluster's
// three target parameters whether its card declares them or not, since
// profileRouteFor sets them from the pin. The refusal names what the profile
// does take, so the asker can correct the call. The dispatcher checks the
// required ones again on admission, against the AgentProfile itself.
func checkDeclaredParameters(profile string, card lib.AgentCard, params map[string]string) error {
	declared := map[string]bool{}
	for _, p := range card.Parameters {
		declared[p.Name] = true
	}
	if card.ClusterRef != nil {
		declared[paramProject], declared[paramLocation], declared[paramCluster] = true, true, true
	}
	names := slices.Sorted(maps.Keys(params))
	for _, name := range names {
		if !declared[name] {
			return refused(noticeParamUndeclared, profile, name, declaredParameters(card))
		}
	}
	for _, p := range card.Parameters {
		if _, ok := params[p.Name]; p.Required && !ok {
			return refused(noticeParamMissing, profile, p.Name, declaredParameters(card))
		}
	}
	return nil
}

// declaredParameters is a card's parameters for a refusal: each name in the
// card's order, marked when required.
func declaredParameters(card lib.AgentCard) string {
	if len(card.Parameters) == 0 {
		return paramsNone
	}
	out := make([]string, 0, len(card.Parameters))
	for _, p := range card.Parameters {
		name := p.Name
		if p.Required {
			name += paramRequiredMark
		}
		out = append(out, name)
	}
	return strings.Join(out, paramListSep)
}

// deliverChildResult hands a child's end to a parent addressed to an
// AgentProfile: a childResult message on the parent's .in, which the parent
// reads while it waits open. It reports false only for a parent that isn't a
// profile task, which is woken instead. A delivery that fails is logged and
// the parent still holds the conversation again, so a stop reaches it.
func (g *Gateway) deliverChildResult(ctx context.Context, rec *SessionRecord, child TaskRef, state lib.TaskState, result, reason string) bool {
	handled, _ := g.handChildResult(ctx, rec, child, state, result, reason, relayedRecord{})
	return handled
}

// handChildResult is deliverChildResult, and also reports whether the
// parent was sent the end: not when it no longer reads, nor when the publish
// failed. The relay posts a completed child's answer it held back for the
// parent when it wasn't sent, so the answer is never shown nowhere (#7904).
//
// record is the child's record artifact, relayed beside a completed result
// (publishChildResult); nil when none came.
func (g *Gateway) handChildResult(ctx context.Context, rec *SessionRecord, child TaskRef, state lib.TaskState, result, reason string, record relayedRecord) (handled, sent bool) {
	parent, ok := rec.TaskRefFor(child.ParentTaskID)
	if !ok || parent.Tier == "" {
		return false, false
	}
	if !g.profileParentListens(ctx, &parent, child) {
		// Restoring it would hand the conversation a task the user already
		// saw end, or steer the next message into one they stopped.
		// Handled, so no session is woken.
		return true, false
	}
	sent = g.sendChildResult(ctx, rec, parent, child, state, result, reason, record)
	// The parent is running again: it holds the conversation, so a stop
	// reaches it, a steer goes to it, and a new ask waits behind it. Its
	// rolling line comes back from the entry that kept it while the child ran.
	if rec.ActiveTask == nil || rec.ActiveTask.TaskID == child.ID {
		rec.ActiveTask = &ActiveTask{TaskID: parent.ID, CorrelationID: parent.CorrelationID,
			Capability: parent.Capability, SubmittedAt: parent.StartedAt, Ask: truncateRunes(parent.Request, askCap),
			StatusMsgID: parent.StatusMsgID, LineNote: parent.LineNote}
		setParentLine(rec, parent.ID, "")
		rec.Addressee = parent.Addressee
	}
	return true, sent
}

// profileParentListens reports whether a profile parent still reads its .in:
// not when a stop cancelled it with its child, or it has ended. It logs a
// result it won't deliver. child is the child whose result it is, or the
// empty entry for a caller that has none.
func (g *Gateway) profileParentListens(ctx context.Context, parent *TaskRef, child TaskRef) bool {
	ref := childLineTask(child, *parent)
	if parent.endedUnread {
		g.log.Info("child result not delivered: the parent has ended (its terminal is on the stream, not yet handled)",
			lib.LogKeyTask, ref.ID, correlationAttr(ref.CorrelationID), "child", child.ID, "parent", parent.ID)
		return false
	}
	if !parent.Canceled && !parent.TerminalObserved && g.parentEnded(ctx, *parent) {
		// The relay retires a task's index entry on its terminal and sets
		// no flag on the history entry.
		parent.TerminalObserved = true
	}
	if parent.Canceled || parent.TerminalObserved {
		g.log.Info("child result not delivered: the parent is cancelled or has ended",
			lib.LogKeyTask, ref.ID, correlationAttr(ref.CorrelationID), "child", child.ID, "parent", parent.ID, "canceled", parent.Canceled, "ended", parent.TerminalObserved)
		return false
	}
	return true
}

// profileParentWaitsOn reports whether ref is a delegated child whose parent
// is a profile task still waiting open on it: the parent deliverChildResult
// would hand the child's end to. Unlike profileParentListens it logs nothing
// and records nothing on the parent, so the relay can ask before it posts.
// A parent whose executor said it closed the wait on the child's round
// (WaitClosedRound) drops the child's end, so it isn't waiting.
func (g *Gateway) profileParentWaitsOn(ctx context.Context, rec *SessionRecord, ref TaskRef) bool {
	if ref.Role != taskRoleChild || ref.ParentTaskID == "" {
		return false
	}
	parent, ok := rec.TaskRefFor(ref.ParentTaskID)
	if !ok || parent.Tier == "" || parent.endedUnread || parent.Canceled || parent.TerminalObserved {
		return false
	}
	if parent.WaitClosedRound > 0 && roundOf(ref.BatchRound) <= parent.WaitClosedRound {
		return false
	}
	return !g.parentEnded(ctx, parent)
}

// sendChildResult publishes a child's end to its profile parent, logs how
// that went, and reports whether it was published.
func (g *Gateway) sendChildResult(ctx context.Context, rec *SessionRecord, parent, child TaskRef, state lib.TaskState, result, reason string, record relayedRecord) bool {
	ref := childLineTask(child, parent)
	if err := g.publishChildResult(ctx, rec, parent, child, state, result, reason, record); err != nil {
		g.log.Error("child result not delivered", lib.LogKeyTask, ref.ID, correlationAttr(ref.CorrelationID), "child", child.ID, "entry", child.BatchIndex, "parent", parent.ID, "err", err)
		return false
	}
	g.log.Info("child result delivered", lib.LogKeyTask, ref.ID, correlationAttr(ref.CorrelationID), "child", child.ID, "entry", child.BatchIndex, "parent", parent.ID, "state", state)
	return true
}

// profileBatchChildEnded sends a profile parent one batch child's end as it
// ends, with its entry, since the parent waits open and counts its batch's
// ends (lib.ChildResult). Nothing is sent once the batch was withdrawn,
// whose entries were each ended then (endWithdrawnProfileBatch), or to a
// parent that no longer reads. It reports false only for a send that
// failed, which the caller records Unsent for the heal to send again
// (healProfileBatch).
func (g *Gateway) profileBatchChildEnded(ctx context.Context, rec *SessionRecord, parent, child TaskRef, end BatchEnd) bool {
	if parent.DelegationEnd != "" || !g.profileParentListens(ctx, &parent, child) {
		return true
	}
	state := profileBatchEndState(end)
	return g.sendChildResult(ctx, rec, parent, child, state, end.Text, end.Text, end.Record)
}

// profileBatchEndState is the state a profile parent is sent for a batch
// child's recorded end, by every path that sends one (as it ends, the
// heal's resend, a withdrawal's): a child that asked ends input-required on
// the record, but a batch child that asks is cancelled (batchChildAsks), and
// its question is its result, so the parent is sent canceled and decides
// whether to ask. lib.ChildResultPart refuses a state that isn't terminal.
func profileBatchEndState(end BatchEnd) lib.TaskState {
	if end.State == lib.StateInputRequired {
		return lib.StateCanceled
	}
	return end.State
}

// wireRound is a child's round as its end carries it (lib.ChildResult.Round):
// omitted for round one, as an end from before rounds is.
func wireRound(r int) int {
	if r <= 1 {
		return 0
	}
	return r
}

// endWithdrawnProfileBatch ends each entry of a profile parent's batch that
// was withdrawn (it was cut short, or a child couldn't reach the bus) and
// had no end yet, so a parent counting its batch's ends isn't left waiting
// for children that never ran. ended is the entries whose child had already
// ended before the withdrawal (endedBatchEntries): one whose end was sent gets
// nothing more, and one recorded Unsent is sent its recorded end. Each
// other end is failed with why. A child still on the
// record after withdrawBatch is one whose cancel couldn't be sent, so it
// may still run: its end names it. The rest name only the entry. A parent
// that isn't a profile task is left alone; a session parent is woken by
// nothing for a batch that minted nothing.
func (g *Gateway) endWithdrawnProfileBatch(ctx context.Context, rec *SessionRecord, taskID string, size int, why string, ended map[int]TaskRef) {
	parent, ok := rec.TaskRefFor(taskID)
	if !ok || parent.Tier == "" || !g.profileParentListens(ctx, &parent, TaskRef{}) {
		return
	}
	kept := map[int]TaskRef{}
	for _, k := range rec.batchChildren(taskID) {
		kept[k.BatchIndex] = k
	}
	for i := 1; i <= size; i++ {
		if k, done := ended[i]; done {
			// Its end was recorded before the withdrawal. One the parent
			// never got (Unsent) is sent now, as it was recorded: the
			// withdrawal drops the child from the record, so the heal
			// would never find it again.
			if k.BatchEnd.Unsent {
				g.sendWithdrawnEnd(ctx, rec, parent, k, profileBatchEndState(*k.BatchEnd), k.BatchEnd.Text, k.BatchEnd.Text)
			}
			continue
		}
		child, ok := kept[i]
		if !ok {
			child = TaskRef{BatchIndex: i, BatchRound: parent.DelegationRound}
		}
		g.sendWithdrawnEnd(ctx, rec, parent, child, lib.StateFailed, "", why)
	}
}

// sendWithdrawnEnd sends one of a withdrawn batch's ends with a few tries
// (withRetry), since nothing sends it again: the withdrawal leaves no child
// for the heal to find, and the parent's mark (DelegationEnd) holds back any
// later end. One that still fails is logged and lost; the parent's own
// deadline bounds its wait, as for an end a restart drops.
func (g *Gateway) sendWithdrawnEnd(ctx context.Context, rec *SessionRecord, parent, child TaskRef, state lib.TaskState, result, reason string) {
	err := withRetry(ctx, kvRetryAttempts, func() error {
		if g.sendChildResult(ctx, rec, parent, child, state, result, reason, relayedRecord{}) {
			return nil
		}
		return errWithdrawnEndUnsent
	})
	if err != nil {
		ref := childLineTask(child, parent)
		g.log.Error("a withdrawn batch's end was not delivered after retries; the parent's deadline bounds its wait",
			lib.LogKeyTask, ref.ID, correlationAttr(ref.CorrelationID), "parent", parent.ID, "entry", child.BatchIndex, "child", child.ID)
	}
}

var errWithdrawnEndUnsent = errors.New("withdrawn batch end not sent")

// parentEnded reports whether a task's index entry is gone, which the relay
// does on the task's terminal. A failed read reports false: the delivery
// goes ahead, as it did before the check.
func (g *Gateway) parentEnded(ctx context.Context, parent TaskRef) bool {
	key, err := g.reg.SessionForTask(ctx, parent.ID)
	if err != nil {
		g.log.Warn("parent task index unreadable", lib.LogKeyTask, parent.ID, correlationAttr(parent.CorrelationID), "parent", parent.ID, "err", err)
		return false
	}
	return key == ""
}

// publishChildResult writes the childResult message on the parent's .in.
//
// The text goes through the gateway's scrub first (gatewayScrub), as defence in depth
// behind the executor's own scrub (#9807): a credential an executor let
// through is masked here before the parent's model reads it. The scrub runs
// before the cut, over the part of the text that can survive it, and knows
// nothing of sealed records: a sealed line it changes fails its digest at
// the parent, which refuses the record (fail-closed). A changed text is
// logged at Warn, naming the child and its profile, never the text.
//
// A completed child's record artifact (#9795) goes beside the text as
// Record when the same scrub leaves it as it is (childRecord), and as
// RecordRefused, a fixed reason, when the scrub would change it or the
// child's worker refused it. An end over childResultRecordBudget with it
// goes without it, and an end the bus refuses with it is sent again without
// it, so the parent always gets the end; its text's record is capped.
func (g *Gateway) publishChildResult(ctx context.Context, rec *SessionRecord, parent, child TaskRef, state lib.TaskState, result, reason string, record relayedRecord) error {
	text := reason
	if state == lib.StateCompleted {
		text = result
	}
	text, scrubbed := childResultText(text)
	if scrubbed {
		g.noteChildScrubbed(scrubPathChildResult, child, parent.ID, state)
	}
	if g.childResultFails != nil && g.childResultFails() {
		return errors.New("publish: failed by the test hook")
	}
	end := lib.ChildResult{ChildTaskID: child.ID, Addressee: child.Addressee, State: state, Text: text,
		Entry: child.BatchIndex, Round: wireRound(child.BatchRound)}
	switch {
	case state != lib.StateCompleted:
	case record.refused:
		end.RecordRefused = childRecordWorkerScrubbed
	case len(record.data) > 0:
		end.Record, end.RecordRefused = childRecord(record.data)
		if end.RecordRefused != "" {
			g.log.Warn("child record artifact not relayed: the gateway's scrub changed it", lib.LogKeyTask, child.ID, correlationAttr(child.CorrelationID),
				"child", child.ID, "profile", child.Addressee, "parent", parent.ID)
			g.metrics.childResultScrubbed(scrubPathChildResult)
		}
	}
	part, err := lib.ChildResultPart(end)
	if err == nil && len(part.Data) > childResultRecordBudget {
		// The record and the text together would crowd the bus's payload
		// limit: the end goes with the text alone, whose record is capped.
		g.log.Warn("child record artifact not relayed: the end would be over the bus budget with it", lib.LogKeyTask, child.ID, correlationAttr(child.CorrelationID),
			"child", child.ID, "profile", child.Addressee, "parent", parent.ID, "bytes", len(part.Data))
		end.Record, end.RecordRefused = nil, ""
		part, err = lib.ChildResultPart(end)
	}
	if err != nil {
		return fmt.Errorf("build: %w", err)
	}
	err = g.publishChildEnd(ctx, rec, parent, part)
	if err != nil && len(end.Record) > 0 {
		// A bus whose payload limit is under the budget refuses the end
		// with its record: it goes again with the text alone, so the parent
		// still gets the end (its text's record is capped).
		g.log.Warn("child record artifact not relayed: the end was refused with it; sending it without", lib.LogKeyTask, child.ID, correlationAttr(child.CorrelationID),
			"child", child.ID, "profile", child.Addressee, "parent", parent.ID, "err", err)
		end.Record = nil
		if part, err = lib.ChildResultPart(end); err != nil {
			return fmt.Errorf("build: %w", err)
		}
		err = g.publishChildEnd(ctx, rec, parent, part)
	}
	return err
}

// publishChildEnd publishes a childResult part on the parent's .in.
func (g *Gateway) publishChildEnd(ctx context.Context, rec *SessionRecord, parent TaskRef, part lib.Part) error {
	if g.childEndPublishHook != nil {
		if err := g.childEndPublishHook(part); err != nil {
			return fmt.Errorf("publish: %w", err)
		}
	}
	payload, err := messagePayloadParts([]lib.Part{part}, parent.ID, rec.ContextID)
	if err != nil {
		return fmt.Errorf("payload: %w", err)
	}
	authority, err := AuthorityFromAttribution(parent.Attribution)
	if err != nil {
		return fmt.Errorf("authority: %w", err)
	}
	// The parent's own capability: the message continues the parent's task,
	// as a steer does, and is no new request.
	env, err := lib.NewMessageEnvelope(gatewayParty, parent.ID, rec.ContextID, parent.CorrelationID, payload,
		lib.WithTo(lib.Party{Session: parent.Addressee}),
		lib.WithAuthority(authority.Render(parent.Capability)))
	if err != nil {
		return fmt.Errorf("envelope: %w", err)
	}
	if err := g.client.Publish(ctx, lib.TaskInSubject(parent.Addressee, parent.ID), env); err != nil {
		return fmt.Errorf("publish: %w", err)
	}
	return nil
}

// childResultRecordBudget bounds a childResult data part that carries a
// record artifact, under the bus's 1 MiB payload limit with room for the
// envelope: a record at lib.ChildRecordCap is about 683 KiB of base64, and
// the text's escaping can add more.
const childResultRecordBudget = 896 * 1024

// relayedRecord is what a child's record artifact carried: the record, or
// the worker's word that it refused it (lib.RecordRefusedPart).
type relayedRecord struct {
	data    []byte
	refused bool
}

// childRecordWorkerScrubbed is ChildResult.RecordRefused when the child's
// worker refused its record: its scrub would change it.
const childRecordWorkerScrubbed = "the worker's secret scrub changed it"

// childRecordScrubbed is ChildResult.RecordRefused when the gateway's
// scrub changed a child's record artifact.
const childRecordScrubbed = "the gateway's secret scrub changed it"

// childRecord is what the parent's .in carries of a child's record
// artifact: the record when the scrub (gatewayScrub, as childResultText's)
// leaves it as it is and it is within lib.ChildRecordCap,
// else why not. A record over the cap, which a child's worker never
// attaches, is dropped with no reason: the parent reads the result's text,
// whose record says what it left out.
func childRecord(record []byte) ([]byte, string) {
	if len(record) > lib.ChildRecordCap {
		return nil, ""
	}
	if gatewayScrub(string(record)) != string(record) {
		return nil, childRecordScrubbed
	}
	return record, ""
}

// childResultText is a child's text as a profile parent's childResult
// carries it, and whether the gateway's scrub changed it: scrubbed over the
// part of it that can survive the cut (scrubWindow), then cut to
// lib.ChildResultTextCap with childResultCutNote.
func childResultText(text string) (string, bool) {
	return childResultTextWith(text, gatewayScrub)
}

// childResultTextWith is childResultText with the scrub passed in, for tests.
func childResultTextWith(text string, scrub func(string) string) (string, bool) {
	out, changed, cut := scrubWindowWith(text, lib.ChildResultTextCap, scrub)
	return capWithNote(out, cut, lib.ChildResultTextCap, childResultCutNote), changed
}

// wakeChildTexts is a child's result, reason and earlier turns' answers as a
// session parent's wake carries them, each through scrubWakePiece, and
// whether any the wake carries changed.
func wakeChildTexts(state lib.TaskState, result, reason string, turns []string) (string, string, []string, bool) {
	piece := scrubWakePiece
	// Both are scrubbed, but only the one wakeText carries counts: the
	// other never reaches the parent, so a change to it is no signal.
	result, resultChanged := piece(result)
	reason, reasonChanged := piece(reason)
	scrubbed := resultChanged
	if wakeCarriesReason(state) {
		scrubbed = reasonChanged
	}
	if len(turns) > 0 {
		out := make([]string, len(turns))
		for i, t := range turns {
			var changed bool
			out[i], changed = piece(t)
			scrubbed = scrubbed || changed
		}
		turns = out
	}
	return result, reason, turns, scrubbed
}

// scrubWakePiece is one piece of a child's words as a session parent's wake
// carries it, and whether the scrub changed it: scrubbed over
// lib.DelegateTextCap, the most of it a wake can carry (scrubWindow), and cut
// there with wakeTruncatedNote; fenceWakeBody cuts it to the wake's budget.
func scrubWakePiece(text string) (string, bool) {
	out, changed, cut := scrubWindow(text, lib.DelegateTextCap)
	return capWithNote(out, cut, lib.DelegateTextCap, wakeTruncatedNote), changed
}

// wakeCarriesReason is whether a wake for a child that ended in state
// carries the child's reason rather than its result, as wakeText chooses.
func wakeCarriesReason(state lib.TaskState) bool {
	switch state {
	case lib.StateFailed, lib.StateCanceled, lib.StateRejected:
		return true
	}
	return false
}

// truncateBytes cuts s to at most n bytes without splitting a UTF-8 rune.
func truncateBytes(s string, n int) string {
	if len(s) <= n {
		return s
	}
	for n > 0 && !utf8.RuneStart(s[n]) {
		n--
	}
	return s[:n]
}

// publishDispatchStop writes the stop record for a profile task, beside the
// cancel already sent on its `…in`, for the dispatcher, which has no read on
// `…in` (addendum 9 on #3655). The dispatcher ends a task it still holds
// queued when it finds the record (a2a/dispatch/stop.go). A task addressed
// to platform or a session has no record. A failed publish is logged and
// leaves the cancel standing: a held task still gets the cancel, and only
// one still queued would run.
// dispatchStopWait bounds one stop record's publish, its resend while the
// connection comes back included (lib.PublishDispatchStop resends a record
// whose ack is lost). Long enough to ride out a reconnect, whose delay the
// library caps at 5s; short enough that a stop, or a stop tree sending one
// record per task, isn't held for the library's whole limit while the bus is
// down. The trigger stop handler, which has no deadline of its own, takes it
// too. A variable so a test can shorten it.
var dispatchStopWait = 10 * time.Second

func (g *Gateway) publishDispatchStop(ctx context.Context, ref TaskRef) {
	if ref.Tier == "" {
		return
	}
	ctx, cancel := context.WithTimeout(ctx, dispatchStopWait)
	defer cancel()
	if err := g.client.PublishDispatchStop(ctx, ref.Addressee, ref.ID); err != nil {
		g.log.Error("dispatch stop record failed", lib.LogKeyTask, ref.ID, correlationAttr(ref.CorrelationID), lib.LogKeyProfile, ref.Addressee, "err", err)
	}
}

// cancelWaitingProfileParents cancels the AgentProfile tasks waiting open on
// taskID, parent by parent up the chain, so a stop cancels the task tree
// (spec-profiles-dispatch.md, "Results and stop") and not only the child that
// held the conversation. A session parent's turn has already ended, so the
// walk stops at the first parent that isn't a profile task. Each cancel rides
// the parent's own chain and grant, and is recorded on its history entry.
func (g *Gateway) cancelWaitingProfileParents(ctx context.Context, rec *SessionRecord, taskID string, authority Authority) {
	ref, ok := rec.TaskRefFor(taskID)
	// Only a child's parent waits on it. A wake's parent link names the
	// child it continues, which has ended.
	if !ok || ref.Role != taskRoleChild {
		return
	}
	for steps := 0; ok && ref.ParentTaskID != "" && steps <= taskHistoryCap; steps++ {
		parent, held := rec.TaskRefFor(ref.ParentTaskID)
		if !held || parent.Tier == "" || parent.TerminalObserved || g.parentEnded(ctx, parent) {
			return
		}
		if !parent.Canceled && parent.CorrelationID != "" {
			env, err := lib.NewCancelEnvelope(gatewayParty, parent.ID, rec.ContextID, parent.CorrelationID,
				lib.WithTo(lib.Party{Session: parent.Addressee}),
				lib.WithAuthority(authority.Render(parent.Capability)))
			if err == nil {
				err = g.client.Publish(ctx, lib.TaskInSubject(parent.Addressee, parent.ID), env)
			}
			if err != nil {
				g.log.Error("cancel of a waiting profile parent failed", lib.LogKeyTask, parent.ID, correlationAttr(parent.CorrelationID), "child", ref.ID, "err", err)
				return
			}
			rec.MarkCanceled(parent.ID)
			g.dropConsoleSteps(parent.ID)
			g.publishDispatchStop(ctx, parent)
		}
		ref, ok = parent, true
	}
}
