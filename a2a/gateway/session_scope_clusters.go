package gateway

import (
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// sessionScopeClusters is the scopeClusters part a session turn carries beside
// its delegateTargets (#7877): one page of the clusters it could hand a fleet
// question to, one child per cluster, through a profile that takes a target
// (project, location and cluster parameters, such as the generic cluster
// profile). Without it a session has the cluster profile but no clusters to
// name, so a fleet question went to platform, which answers by filing a card
// and completing with an acknowledgement that the session's wake can only
// relay.
//
// The page offers no cluster the delegation would refuse for this turn. A
// session parent has no scope of its own (delegateEntryCheck holds no chain
// against it), so each listed cluster that passes the install's scope
// (buildScopeClustersFor's verdict and exclusions) is kept only when at least
// one target-taking profile on the turn's delegate-targets list (targets,
// already filtered by the author lists and the tier) accepts it as a
// delegation would: resolved for that target at the tier everyone whose text
// reached the session runs at (profileRouteWith, so a pinned profile's tiers
// narrow its cluster), and the profile it resolves to, a pinned variant
// included, allowed for each of them (authorRefusal: the door's own-list rule,
// then the target's list). everyone is that set, the requester first, as
// delegateTargetsFor read it.
//
// The page is empty when the turn may not delegate to a target-taking profile
// at all: none on targets, or a tier the authors don't resolve to.
func (g *Gateway) sessionScopeClusters(everyone []TaskRequester, targets lib.DelegateTargets) lib.ScopeClusters {
	out := lib.ScopeClusters{Clusters: []lib.ScopeCluster{}}
	var takers []lib.AgentCard
	for _, t := range targets.Targets {
		if c, ok := g.profiles.lookup(t.Name); ok && takesTarget(c) {
			takers = append(takers, c)
		}
	}
	if len(takers) == 0 {
		return out
	}
	tier, err := g.tierFor(everyone, false)
	if err != nil {
		return out
	}
	decl, err := loadScope(g.cfg.ScopeFile)
	if err != nil {
		// checkTargetScope refuses every target under a nil declaration, so
		// nothing is accepted and the empty page is the whole answer.
		return out
	}
	doc, lerr := g.loadResolvedScope()
	if lerr != nil {
		g.log.Warn("resolved scope unreadable; the session's scope clusters page lists none", "err", lerr)
	}
	// The lists are per profile, so each profile a cluster resolves to is
	// checked against everyone once per page, not once per cluster.
	allowed := map[string]bool{}
	allowedOnce := func(profile string) bool {
		ok, seen := allowed[profile]
		if !seen {
			ok = g.allowedForEveryone(profile, everyone)
			allowed[profile] = ok
		}
		return ok
	}
	anyTakerAllowed := func() bool {
		for _, c := range takers {
			if allowedOnce(c.Name) {
				return true
			}
		}
		return false
	}
	accepts := func(t clusterTarget) bool {
		for _, c := range takers {
			if g.sessionChildAccepted(c, t, tier, allowedOnce) {
				return true
			}
		}
		return false
	}
	listing, known := g.resolvedClusters(doc)
	return buildScopeClusters(scopeClustersInput{
		decl: decl, doc: doc, listing: listing, known: known, now: time.Now(),
		parentScope: capability.NamespaceScope(g.cfg.Namespace), pageMax: g.scopeClustersPageMax(),
		verdict: g.scopeVerdict(decl, newResolvedIndex(doc, decl), g.resolvedScope != nil, time.Now()),
		holds: func(_, child capability.Scope) bool {
			t, ok := scopeCluster(child)
			if !ok || (t.Location == probeTargetToken && t.Cluster == probeTargetToken) {
				// A project probe (UnlistedProjects): named as listed
				// elsewhere, not offered as a target, so held only to a
				// taker the authors may delegate to at all.
				return anyTakerAllowed()
			}
			return accepts(t)
		},
		management: g.cfg.ManagementProject,
	})
}

// sessionChildAccepted reports whether a session turn's delegation to card's
// profile for target would pass the profile checks delegateEntryCheck makes
// of a session parent's entry: the route resolves at tier (the card's tiers,
// a pin's tiers on target, the declared parameters, with the card's other
// required parameters given probe values as profileDelegateTargets gives
// them), and the profile it resolves to passes allowed: every one of the
// turn's people passes its lists (allowedForEveryone, memoized per page).
// The scope is the page's own verdict, so it isn't checked again here.
func (g *Gateway) sessionChildAccepted(card lib.AgentCard, target clusterTarget, tier capability.Tier, allowed func(profile string) bool) bool {
	params := map[string]string{}
	for _, p := range card.Parameters {
		if p.Required {
			params[p.Name] = probeParameterValue
		}
	}
	params[paramProject], params[paramLocation], params[paramCluster] = target.Project, target.Location, target.Cluster
	// A probe of where a child would route, not a route: no author rides on
	// it, and no route rule reads one (routeAuthors).
	route, err := g.profileRouteWith(card.Name, params, tier, lib.SubmitKindChild, false, routeAuthors{})
	if err != nil {
		return false
	}
	return allowed(route.Profile)
}

// allowedForEveryone reports whether every one of everyone passes target's
// lists (authorRefusal: the door's own-list rule, then the target's list).
func (g *Gateway) allowedForEveryone(target string, everyone []TaskRequester) bool {
	for _, a := range everyone {
		if g.authorRefusal(target, a, ruleDelegationSessionAuthor) != "" {
			return false
		}
	}
	return true
}

// sessionScopeClustersParts is the scopeClusters part for a session turn, or
// none when no cluster is on its page (a turn with no target-taking profile
// adds nothing to its submission) or the part can't be built, logged.
func (g *Gateway) sessionScopeClustersParts(everyone []TaskRequester, targets lib.DelegateTargets, taskID string) []lib.Part {
	page := g.sessionScopeClusters(everyone, targets)
	if page.Count == 0 && !page.Unknown && page.UnlistedCount == 0 {
		return nil
	}
	part, err := lib.ScopeClustersPart(page)
	if err != nil {
		g.log.Warn("scope clusters not attached to a session turn", "taskId", taskID, "err", err)
		return nil
	}
	return []lib.Part{part}
}

// sessionTurnCarriesScopePage reports whether a session turn whose
// delegate-targets list was attached may carry the scopeClusters page beside
// it: its people known (an unknown set refuses every target), not below a
// schedule (delegateEntryCheck refuses such a session turn outright), and
// under the depth bound (a turn at it is refused any delegation).
func sessionTurnCarriesScopePage(ts taskStart, unknownAuthors bool, depthMax int) bool {
	return !unknownAuthors && !ts.Scheduled && ts.Depth < depthMax
}
