package capability

// Verb is an action a broker is about to take on behalf of a request.
//
// The entry does not carry a list of these, deliberately: 09's shape is
// {tier, scope, delegate} and A4 owes 09 the action-list amendment along with
// the per-call lookup. So a verb is permitted by the *tier* the entry carries,
// through tierVerbs below, and that mapping is code rather than data on the
// wire. The consequence worth stating plainly: adding a verb to a tier's set
// widens what every existing capability at that tier already permits,
// retroactively and without a rewrite. That is the property the action list
// would remove, and it is A4's to remove. The same holds for narrowing:
// Narrows compares the sets, so changing a tier's set also changes which
// stored chains still resolve, not only what Permits allows. A tier must never
// have an empty set; that set is a subset of every other, so the tier would sit
// under any parent (TestTierSetsAreNonEmpty).
type Verb string

const (
	// VerbTaskExecute is an executor picking up a submitted task. The
	// narrowest thing any agent does, and the one the worker adapter gates.
	VerbTaskExecute Verb = "task.execute"

	// VerbTaskDelegate is a broker dispatching work onward to another
	// principal, which is also what writing a child entry is for.
	VerbTaskDelegate Verb = "task.delegate"

	// VerbTopicPublishShared is a publish onto the shared topic plane,
	// which every tier can read — so it crosses scopes by construction and
	// is not a developer-team action.
	VerbTopicPublishShared Verb = "topics.publish.shared"

	// VerbClusterMutate is any write against a cluster's control plane.
	VerbClusterMutate Verb = "cluster.mutate"

	// VerbFleetRead is a read that spans clusters.
	VerbFleetRead Verb = "fleet.read"

	// VerbProfileRun is the dispatcher starting a profile task: does this
	// grant permit running profile P at tier T for this target. It is the
	// one verb whose request carries a profile and a tier, and it is
	// answered by PermitsProfile, not Permits alone (#3659).
	VerbProfileRun Verb = "profile.run"
)

// tierVerbs is each tier's verb set: the tier permits exactly these verbs and
// nothing else. It replaced a ranked lattice (#3659) because the tiers to come
// are not a rank: one that may only propose is not "below" one that may read
// logs, it simply holds a different set. The three tiers here still nest,
// developer-team inside cluster-admin inside platform, so every decision the
// rank used to make comes out the same (TestTierSetsMatchTheRetiredRank pins
// each pair).
//
// The table is the allowlist twice over. A tier absent from it is not a tier:
// an entry carrying one is refused rather than given an empty set, because an
// empty set would still pass the subset check against any parent. And a verb in
// no tier's set is refused as unknown, because a caller and a verifier that
// disagree about the vocabulary is not a condition to resolve in the permissive
// direction.
var tierVerbs = map[Tier]verbSet{
	TierDeveloperTeam: newVerbSet(VerbTaskExecute, VerbTaskDelegate),
	TierClusterAdmin:  newVerbSet(VerbTaskExecute, VerbTaskDelegate, VerbTopicPublishShared, VerbClusterMutate),
	TierPlatform: newVerbSet(
		VerbTaskExecute, VerbTaskDelegate, VerbTopicPublishShared, VerbClusterMutate, VerbFleetRead,
	),
	// The profile tiers. Read runs interactive profile tasks; Unattended
	// is a trigger's principal and only ever starts profile tasks, so it
	// holds neither task.execute nor task.delegate. Neither holds a write
	// verb: in this round a profile proposes changes, it does not make
	// them. profile.run is in neither of the original three sets, so
	// their nesting is untouched.
	TierRead:       newVerbSet(VerbTaskExecute, VerbProfileRun),
	TierUnattended: newVerbSet(VerbProfileRun),
}

// verbSet is a tier's verbs. A map rather than a slice so membership is one
// lookup and a duplicate in the table cannot change a decision.
type verbSet map[Verb]struct{}

func newVerbSet(verbs ...Verb) verbSet {
	s := make(verbSet, len(verbs))
	for _, v := range verbs {
		s[v] = struct{}{}
	}
	return s
}

func (s verbSet) has(v Verb) bool {
	_, ok := s[v]
	return ok
}

// subsetOf reports whether every verb in s is also in other. It is what
// "narrower" means between two tiers: a child may carry a tier whose set is
// inside its parent's, and nothing else.
func (s verbSet) subsetOf(other verbSet) bool {
	for v := range s {
		if !other.has(v) {
			return false
		}
	}
	return true
}

// knownVerb reports whether any tier's set names v.
func knownVerb(v Verb) bool {
	for _, set := range tiers().verbs {
		if set.has(v) {
			return true
		}
	}
	return false
}

// Permits answers the question the verifier exists to answer: does this
// capability permit verb v on resource r. It is applied to the *leaf* of a
// resolved chain, after the chain itself has been walked — a leaf is never
// wider than its root, so checking the leaf checks the chain.
func Permits(e Entry, v Verb, r Scope) error {
	if !knownVerb(v) {
		return refuse("verb is not in the table")
	}
	set, ok := tiers().verbs[e.Tier]
	if !ok {
		return refuse("capability carries a tier that is not a known tier")
	}
	if !set.has(v) {
		return refuse("capability's tier does not permit the verb: its verb set does not include it")
	}
	if err := r.validate(); err != nil {
		return refuse("the resource is not a well-formed scope")
	}
	if !e.Scope.Contains(r) {
		return refuse("resource is outside the capability's scope")
	}
	return nil
}

// PermitsProfile answers profile.run: does grant e permit running profile at
// tier for target r. On top of Permits (the verb is in the tier's set and the
// target is in scope, exactly the grant's own scope when that is a
// project's or when the target has a `namespace/<n>` pair after its first
// pair, Scope.HasNamespace), the request's tier must be the grant's own tier
// and the request's profile the one the grant was minted for, and the request's
// trigger the grant's (nil only against a grant that binds none, #4685), and
// so must each of its run claims (RunClaims), but for the downgrade below.
// The dispatcher never reads any of them out of the grant; it
// states what it means to run, and the verifier says yes or no.
//
// claimsChecked says the run claims were held equal to the grant's, and is
// what the verifier answers as RunClaimsChecked. It is false on one permit
// alone, the downgrade (#5624, #7733): a request naming no run claims at
// all, against a grant binding some, is permitted on everything else, but
// unchecked. A dispatcher from before #7644 forwards no claims, and a
// gateway minting them may run beside one (an install that skipped or
// rolled back past 0.46.0); refusing would stop every claimed run there.
// Unchecked, the dispatcher mints none of the claims into any credential,
// so the task runs with less authority than its grant, never more. A
// request naming some claims that differ from the grant's, or claims the
// grant lacks, is still refused, and so is a claimless request against a
// grant binding a scheduled run (a restriction, not an authority).
func PermitsProfile(e Entry, profile string, tier Tier, r Scope, trigger *Trigger, claims RunClaims) (claimsChecked bool, err error) {
	return PermitsProfileScript(e, profile, tier, r, trigger, "", claims)
}

// PermitsProfileScript is PermitsProfile for a request that also names the
// child script it claims (#8282), "" for none. The request's script must
// equal the grant's both ways, with no downgrade: a request naming none
// against a grant binding one is refused, since that grant is for one
// script's run only, and a request naming one against a grant with none is
// refused, since nothing else lets a read task run a script.
func PermitsProfileScript(e Entry, profile string, tier Tier, r Scope, trigger *Trigger, childScript string, claims RunClaims) (claimsChecked bool, err error) {
	if err := Permits(e, VerbProfileRun, r); err != nil {
		return false, err
	}
	// Under a project's grant, profile.run admits that project's own scope
	// alone, not a cluster scope it contains (#6667, row 3): so a card that
	// gained location and cluster while such a grant was live mints no
	// cluster credential under it.
	if e.Scope.IsProject() && r != e.Scope {
		return false, refuse("the grant's scope is a project, and profile.run under it admits that project's scope alone")
	}
	// A target that names a namespace is admitted under a grant with exactly
	// that scope alone, not under a cluster's grant that contains it (#3009,
	// docs/designs/profile-namespace-bound.md "Release order and rollback"):
	// so a credential gets a namespace only when the grant itself names it.
	// It runs before the downgrade below, which is a permit.
	if r.HasNamespace() && r != e.Scope {
		return false, refuse("the request's scope names a namespace, and profile.run admits it under a grant with exactly that scope alone")
	}
	if _, ok := tiers().verbs[tier]; !ok {
		return false, refuse("the request names a tier that is not a known tier")
	}
	if tier != e.Tier {
		return false, refuse("the request's tier is not the grant's tier")
	}
	if !validProfileName(profile) {
		return false, refuse("the request's profile is not a DNS label")
	}
	if e.Profile == "" {
		return false, refuse("the grant was not minted for a profile")
	}
	if profile != e.Profile {
		return false, refuse("the grant was minted for another profile")
	}
	switch {
	case trigger == nil && e.Trigger != nil:
		return false, refuse("the request names no trigger and the grant binds one")
	case trigger != nil && e.Trigger == nil:
		return false, refuse("the request names a trigger and the grant binds no trigger")
	case !trigger.equal(e.Trigger):
		return false, refuse("the request's trigger is not the grant's")
	}
	switch {
	case childScript == "" && e.ChildScript != "":
		return false, refuse("the request names no child script and the grant binds one")
	case childScript != "" && e.ChildScript == "":
		return false, refuse("the request names a child script and the grant binds none")
	case childScript != e.ChildScript:
		return false, refuse("the request's child script is not the grant's")
	}
	// The downgrade, above: none asked, some bound, so permitted unchecked.
	// Never for a grant that binds a scheduled run: that claim is a deny
	// marker (scheduled work gets the schedule tool's reads only), so
	// stripping it would lift a restriction rather than drop an authority.
	// No dispatcher from before #7644 can meet one, as the marker ships
	// after those readers, so the comparison below refuses it.
	if claims.none() && !e.runClaims().none() && e.ScheduledRun == nil {
		return false, nil
	}
	// The run claims, each held to the grant's as the trigger is (#4685,
	// Track 7): the dispatcher puts in the credential only what the
	// verifier found the grant binds.
	switch {
	case !claims.Requester.equal(e.Requester):
		return false, refuse("the request's requester is not the grant's")
	case claims.Interactive != e.Interactive:
		return false, refuse("the request's interactive claim is not the grant's")
	case !claims.ScheduledRun.equal(e.ScheduledRun):
		return false, refuse("the request's scheduled run is not the grant's")
	}
	return true, nil
}

// Verbs returns the verb vocabulary, every verb some tier's set names,
// sorted. TestTierSetsKeepTheVocabulary holds it to the verbs the retired
// rank knew.
func Verbs() []Verb {
	all := verbSet{}
	for _, set := range tiers().verbs {
		for v := range set {
			all[v] = struct{}{}
		}
	}
	out := make([]Verb, 0, len(all))
	for v := range all {
		out = append(out, v)
	}
	sortVerbs(out)
	return out
}

func sortVerbs(v []Verb) {
	for i := 1; i < len(v); i++ {
		for j := i; j > 0 && v[j] < v[j-1]; j-- {
			v[j], v[j-1] = v[j-1], v[j]
		}
	}
}
