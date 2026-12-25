package gateway

import (
	"encoding/json"
	"errors"
	"slices"
	"sort"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The fixed codes a clustersListingUnwritten mark carries
// (scope_publisher.LISTING_UNWRITTEN_CODES); any other logs as "unknown".
var listingUnwrittenCodes = []string{"forbidden", "not-found", "api-error"}

// profileScopeClusters is the scopeClusters part a delegating profile
// parent's submission carries beside its delegateTargets (#6789): one page of
// the clusters a `cluster` child delegation from parent would be accepted
// for, as far as the install's scope decides it. The clusters come from the
// cluster listing the scope publisher writes for member projects to its own
// ConfigMap, which the resolved scope document points to (#9662; the
// document's own `clusters` map is never read, #10680); each is held to the
// delegation's own scope check (scopeVerdict: exclusions, the declaration,
// the resolved rows) and to the parent's scope (parentScopeHolds), so the
// page offers nothing the delegation refuses on scope. A profile's own rules (tiers, pins, lists)
// are the delegateTargets list's, and are left to the delegation.
//
// The page is the first min(widthFor(parent), ScopeClustersPageMax) in
// (project, location, cluster) order; Count is every cluster accepted.
// Projects in scope the map doesn't cover (an explicit project, the
// management project, a member no probe has listed) go in UnlistedProjects.
// With no listing at all (no document, no pointer, or a listing that can't
// be read or verified) Count is only what is known: Unknown, and Truncated. An install whose
// scope declares no boundary admits any project not excluded, so no list can
// be complete: Unknown and Unbounded, and no projects named as listed
// elsewhere. OldestListing is the oldest `at` among the projects the counted
// clusters came from; a stamp ahead of this clock (past the skew allowed)
// makes the age unknown, and OldestListing is left out.
//
// A parent scoped to one cluster is accepted for that cluster only, so its
// page is that cluster when it is in scope and nothing otherwise, with no map
// read, marked ParentScoped. A parent the delegation refuses outright, or an
// install whose scope file can't be read (every target refused), gets an
// empty page with a known count of zero. taskID is the task of the
// submission, for the log line: a parent ref of a turn holds no id.
func (g *Gateway) profileScopeClusters(parent TaskRef, taskID string) lib.ScopeClusters {
	return g.profileScopeView(parent, taskID).page
}

// scopeClustersView is one build's page and, from the same pass, the
// per-project cluster set (#10284) for the same parent: set is in project
// order, before the caps (lib.NewScopeClusterSet packs it), and setUnknown
// is the set's unknown bit.
type scopeClustersView struct {
	page       lib.ScopeClusters
	set        []lib.ScopeClusterSetProject
	setUnknown bool
}

// profileScopeView is profileScopeClusters' page and the cluster set beside
// it. A parent that gets an empty, known page gets an empty, known set.
func (g *Gateway) profileScopeView(parent TaskRef, taskID string) scopeClustersView {
	return g.profileScopeViewUpTo(parent, taskID, scopeClustersPageMax(g.widthFor(parent)))
}

// profileScopeClustersUpTo is profileScopeClusters with the page cut at
// pageMax instead of the width: a script run's sweep (scriptScopeSweep) asks
// for every accepted cluster through the same verdict and order, so the page,
// built from the same resolved scope, is its first entries.
func (g *Gateway) profileScopeClustersUpTo(parent TaskRef, taskID string, pageMax int) lib.ScopeClusters {
	return g.profileScopeViewUpTo(parent, taskID, pageMax).page
}

// profileScopeViewUpTo is profileScopeView with the page cut at pageMax.
func (g *Gateway) profileScopeViewUpTo(parent TaskRef, taskID string, pageMax int) scopeClustersView {
	out := scopeClustersView{page: lib.ScopeClusters{Clusters: []lib.ScopeCluster{}}}
	if parent.Requester == nil || parent.Depth >= g.cfg.DelegationDepthMax {
		return out
	}
	if rule, _ := profileParentRefusal(parent); rule != "" {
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
		g.log.Warn("resolved scope unreadable; the scope clusters page lists none", lib.LogKeyTask, taskID, correlationAttr(parent.CorrelationID), "err", lerr)
	}
	return g.buildScopeViewForUpTo(decl, doc, capability.Scope(parent.Scope), time.Now(), pageMax)
}

// warnNoListing logs, once per published document (its resolvedAt) and
// gateway replica, on the first scopeClusters page built from it, that the
// document's run wrote no cluster listing, so every scopeClusters page lists
// none until a run writes one (#10680): the listing would not fit one object
// (clustersListingOverflow) or its write was refused
// (clustersListingUnwritten). The operator's ScopeClustersListed condition
// says the same on the PlatformAgent; this puts it in the gateway's log
// beside the canary runs it explains. listed is whether the listings' own
// ConfigMap (#9662) served this page: then the document isn't short of
// them. Each mark is decoded on its own, so a malformed one costs only its
// part of the warning, never the rows.
func (g *Gateway) warnNoListing(doc *resolvedScope, listed bool) {
	if doc == nil || listed || doc.V != resolvedScopeVersion || doc.State != resolvedScopeStateOK {
		return
	}
	var attrs []any
	var overflow int
	if len(doc.ClustersListingOverflow) > 0 && string(doc.ClustersListingOverflow) != "null" && json.Unmarshal(doc.ClustersListingOverflow, &overflow) == nil && overflow >= 0 {
		attrs = append(attrs, "projectsOverflow", overflow)
	}
	// Both fields are kept raw and read on their own, so a malformed one costs
	// only its own detail (the operator's ListingNotWritten reads them the same way).
	var unwritten struct {
		Code     json.RawMessage `json:"code"`
		Projects json.RawMessage `json:"projects"`
	}
	// Any unwritten mark is said, as the operator's ListingNotWritten says it:
	// a malformed one costs only its detail (the count, the code).
	if len(doc.ClustersListingUnwritten) > 0 && string(doc.ClustersListingUnwritten) != "null" {
		code := "unknown"
		if json.Unmarshal(doc.ClustersListingUnwritten, &unwritten) == nil {
			var c string
			if json.Unmarshal(unwritten.Code, &c) == nil && slices.Contains(listingUnwrittenCodes, c) {
				code = c
			}
			var n int
			if len(unwritten.Projects) > 0 && string(unwritten.Projects) != "null" && json.Unmarshal(unwritten.Projects, &n) == nil && n >= 0 {
				attrs = append(attrs, "projectsUnwritten", n)
			}
		}
		attrs = append(attrs, "code", code)
	}
	if len(attrs) == 0 {
		return
	}
	g.noListingMu.Lock()
	seen := g.noListingWarned == doc.ResolvedAt
	g.noListingWarned = doc.ResolvedAt
	g.noListingMu.Unlock()
	if seen {
		return
	}
	g.log.Warn("resolved scope has no cluster listing (not written for this run); scope clusters pages list none",
		append([]any{"resolvedAt", doc.ResolvedAt}, attrs...)...)
}

// buildScopeClustersFor is the page for decl and doc under a parent at
// parentScope: the document indexed once, its listing from the source's
// cache, and the gateway's own verdict.
func (g *Gateway) buildScopeClustersFor(decl *scopeDeclaration, doc *resolvedScope, parentScope capability.Scope, width int, now time.Time) lib.ScopeClusters {
	return g.buildScopeViewFor(decl, doc, parentScope, width, now).page
}

// buildScopeViewFor is buildScopeClustersFor's page and the cluster set
// beside it, from one read and one pass.
func (g *Gateway) buildScopeViewFor(decl *scopeDeclaration, doc *resolvedScope, parentScope capability.Scope, width int, now time.Time) scopeClustersView {
	return g.buildScopeViewForUpTo(decl, doc, parentScope, now, scopeClustersPageMax(width))
}

// buildScopeViewForUpTo is buildScopeViewFor with the page cut at pageMax.
func (g *Gateway) buildScopeViewForUpTo(decl *scopeDeclaration, doc *resolvedScope, parentScope capability.Scope, now time.Time, pageMax int) scopeClustersView {
	listing, known, listed := g.resolvedClusters(doc)
	g.warnNoListing(doc, listed)
	return buildScopeView(scopeClustersInput{
		decl: decl, doc: doc, listing: listing, known: known, now: now,
		parentScope: parentScope, pageMax: pageMax,
		verdict: g.scopeVerdict(decl, newResolvedIndex(doc, decl), g.resolvedScope != nil, now),
		holds:   g.parentScopeHolds, management: g.cfg.ManagementProject,
	})
}

// scopeClustersPageMax is the page size: the parent's delegation width
// (widthFor), so the page is one batch of targets, under the part's own cap.
func scopeClustersPageMax(width int) int {
	return max(1, min(width, lib.ScopeClustersPageMax))
}

// scopeClustersInput is what buildScopeView reads: the declaration, the
// resolved document and its parsed listing, and the checks it applies.
type scopeClustersInput struct {
	decl        *scopeDeclaration
	doc         *resolvedScope
	listing     map[string]resolvedClusters
	known       bool
	now         time.Time
	parentScope capability.Scope
	pageMax     int
	management  string
	verdict     func(t clusterTarget) error
	holds       func(parent, child capability.Scope) bool
}

// buildScopeView is the page, and in the same pass the cluster set: for
// each project the page's verdict admits, the clusters the page would offer
// (every one, not just a page's worth), the listing's `at`, and whether the
// project is complete for this run. A project is complete only when the
// publisher's entry says so (resolvedClustersEntry), its `at` is within the
// resolved scope's bound and not ahead of this clock past the skew allowed
// (freshWithin), and the parent's scope holds the whole project with no
// cluster dropped but by exclude.clusters. A project in scope that no
// listing carries is in the set with no clusters, not complete. The set is
// unknown when the page is (no listing, or no boundary), and for a parent
// scoped to one cluster, whose page reads no listing.
func buildScopeView(in scopeClustersInput) scopeClustersView {
	out := lib.ScopeClusters{Clusters: []lib.ScopeCluster{}}
	view := scopeClustersView{}
	if pc, ok := scopeCluster(in.parentScope); ok {
		out.ParentScoped = true
		if validClusterTarget(pc) && in.verdict(pc) == nil && in.holds(in.parentScope, pc.scope()) {
			out.Count = 1
			out.Clusters = append(out.Clusters, lib.ScopeCluster{Project: pc.Project, Location: pc.Location, Cluster: pc.Cluster})
		}
		view.page, view.setUnknown = out, true
		return view
	}
	bound := resolvedScopeBound(scopeMaxProjects(in.decl))
	holdsProject := func(p string) bool {
		return in.holds(in.parentScope, clusterTarget{Project: p, Location: probeTargetToken, Cluster: probeTargetToken}.scope())
	}
	// A cluster exclude.clusters doesn't name is in scope exactly when its
	// project is: checkTargetScope decides the rest by project, and
	// checkResolvedScope only by project. So each project's verdict is taken
	// once, on a probe no exclude.clusters entry matches.
	verdicts := map[string]bool{}
	projectIn := func(p string) bool {
		v, seen := verdicts[p]
		if !seen {
			v = in.verdict(clusterTarget{Project: p, Location: probeTargetToken, Cluster: probeTargetToken}) == nil
			verdicts[p] = v
		}
		return v
	}

	listing := in.listing
	projects := make([]string, 0, len(listing))
	for p := range listing {
		projects = append(projects, p)
	}
	sort.Strings(projects)
	var oldest time.Time
	ageUnknown := false
	for _, p := range projects {
		if !lib.ValidSubjectToken(p) || !projectIn(p) {
			continue
		}
		entry := listing[p]
		targets := make([]clusterTarget, 0, len(entry.Clusters))
		// whole: every cluster of the listing is offered or excluded.
		whole := holdsProject(p)
		for _, pair := range entry.Clusters {
			if len(pair) != 2 {
				whole = false
				continue
			}
			t := clusterTarget{Project: p, Location: pair[0], Cluster: pair[1]}
			if clusterExcluded(in.decl, t) {
				continue
			}
			if validClusterTarget(t) && in.holds(in.parentScope, t.scope()) {
				targets = append(targets, t)
			} else {
				whole = false
			}
		}
		sort.Slice(targets, func(i, j int) bool {
			if targets[i].Location != targets[j].Location {
				return targets[i].Location < targets[j].Location
			}
			return targets[i].Cluster < targets[j].Cluster
		})
		targets = slices.Compact(targets)
		if holdsProject(p) || len(targets) > 0 {
			e := lib.ScopeClusterSetProject{Project: p, Clusters: make([][]string, 0, len(targets))}
			// An `at` the part's format doesn't hold exactly (this reader takes
			// fractional seconds) reads in the set as no listing, so one entry
			// never costs the whole set.
			if at, err := time.Parse(lib.ScopeClusterSetTimeFormat, entry.At); err == nil && at.Format(lib.ScopeClusterSetTimeFormat) == entry.At {
				e.At = entry.At
				e.Complete = whole && entry.Complete && freshWithin(entry.At, in.now, bound)
				for _, t := range targets {
					e.Clusters = append(e.Clusters, []string{t.Location, t.Cluster})
				}
			}
			view.set = append(view.set, e)
		}
		if len(targets) == 0 {
			continue
		}
		out.Count += len(targets)
		for _, t := range targets {
			if len(out.Clusters) == in.pageMax {
				break
			}
			out.Clusters = append(out.Clusters, lib.ScopeCluster{Project: t.Project, Location: t.Location, Cluster: t.Cluster})
		}
		at, err := time.Parse(resolvedListingTimeFormat, entry.At)
		switch {
		case err != nil || at.After(in.now.Add(resolvedScopeClockSkew)):
			// No age to give: a stamp ahead of this clock would read as
			// fresher than any listing can be.
			ageUnknown = true
		case oldest.IsZero() || at.Before(oldest):
			oldest = at
		}
	}
	if !oldest.IsZero() && !ageUnknown {
		out.OldestListing = oldest.UTC().Format(time.RFC3339)
	}
	out.Unbounded = !in.decl.Present
	out.Unknown = !in.known || out.Unbounded
	out.Truncated = out.Unknown || out.Count > len(out.Clusters)
	view.setUnknown = out.Unknown
	if out.Unbounded {
		// Every project not excluded is in scope, so there is no set the
		// unlisted ones could be the rest of.
		view.page = out
		return view
	}

	// The projects in scope whose clusters the map doesn't carry: a member
	// row no probe has listed yet and, from a publisher before #7107, the
	// explicit ones and the management project, which it never probed (from
	// #7107 it lists those too). Without a map, every project in scope is one.
	candidates := slices.Clone(in.decl.Projects)
	if in.management != "" {
		candidates = append(candidates, in.management)
	}
	if in.doc != nil {
		for _, r := range in.doc.Projects {
			candidates = append(candidates, r.ID)
		}
	}
	slices.Sort(candidates)
	candidates = slices.Compact(candidates)
	probe := clusterTarget{Location: probeTargetToken, Cluster: probeTargetToken}
	for _, p := range candidates {
		if _, listed := listing[p]; listed || !lib.ValidSubjectToken(p) || !projectIn(p) {
			continue
		}
		probe.Project = p
		if !in.holds(in.parentScope, probe.scope()) {
			continue
		}
		out.UnlistedCount++
		if len(out.UnlistedProjects) < lib.ScopeClustersUnlistedMax {
			out.UnlistedProjects = append(out.UnlistedProjects, p)
		}
		view.set = append(view.set, lib.ScopeClusterSetProject{Project: p, Clusters: [][]string{}})
	}
	slices.SortFunc(view.set, func(a, b lib.ScopeClusterSetProject) int { return strings.Compare(a.Project, b.Project) })
	view.page = out
	return view
}

// clusterExcluded reports whether decl's exclude.clusters names t, the one
// part of checkTargetScope that reads a target's location and cluster.
func clusterExcluded(decl *scopeDeclaration, t clusterTarget) bool {
	if decl == nil {
		return false
	}
	for _, c := range decl.Exclude.Clusters {
		if c.ProjectID == t.Project && c.Location == t.Location && c.ClusterName == t.Cluster {
			return true
		}
	}
	return false
}

// validClusterTarget reports whether each part of t is a subject token, as
// the part's own bound and a delegation's parameters hold them.
func validClusterTarget(t clusterTarget) bool {
	return lib.ValidSubjectToken(t.Project) && lib.ValidSubjectToken(t.Location) && lib.ValidSubjectToken(t.Cluster)
}

// scopeClustersParts is the scopeClusters part for a delegating profile
// parent (profileTargetsParts), or none when it can't be built, logged.
func (g *Gateway) scopeClustersParts(parent TaskRef, taskID string) []lib.Part {
	return g.scopeViewParts(g.profileScopeView(parent, taskID), parent, taskID)
}

// scopeViewParts is view's page part and, beside it, its set part: a page
// that can't be built takes the set with it, and a set that can't be built
// costs only the set.
func (g *Gateway) scopeViewParts(view scopeClustersView, parent TaskRef, taskID string) []lib.Part {
	part, err := lib.ScopeClustersPart(view.page)
	if err != nil {
		g.log.Warn("scope clusters not attached to a profile task", lib.LogKeyTask, taskID, correlationAttr(parent.CorrelationID), "err", err)
		return nil
	}
	return append([]lib.Part{part}, g.scopeClusterSetParts(view, parent, taskID)...)
}

// scopeClusterSetParts is the scopeClusterSet part beside the page (#10284),
// packed under its caps, or none when it can't be built, logged: a reader
// with no set treats every project as not complete. It goes only where the
// page goes, and from the same build.
func (g *Gateway) scopeClusterSetParts(view scopeClustersView, parent TaskRef, taskID string) []lib.Part {
	part, err := lib.PackScopeClusterSetPart(view.setUnknown, view.set)
	if err == nil {
		return []lib.Part{part}
	}
	g.log.Warn("scope cluster set not attached to a profile task", lib.LogKeyTask, taskID, correlationAttr(parent.CorrelationID), "err", err)
	return nil
}

// sessionScopeProjectsPart builds the scopeProjects part for a session turn
// from the install's rendered scope.json and resolved scope ConfigMap. When
// scope.json is absent or unreadable, it returns false so the turn runs
// without a scope block and delegates scope questions to platform.
func (g *Gateway) sessionScopeProjectsPart(taskID, correlationID string) (lib.Part, bool) {
	decl, err := loadScope(g.cfg.ScopeFile)
	if err != nil {
		if !errors.Is(err, errNoScopeFile) {
			g.log.Warn("scope file unreadable; session scope projects not attached", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
		}
		return lib.Part{}, false
	}
	var sp lib.ScopeProjects
	if !decl.Present {
		sp = lib.ScopeProjects{Projects: []string{}, Unbounded: true}
	} else {
		var doc *resolvedScope
		var idx *resolvedIndex
		armed := false
		now := time.Now()
		if declaresResolution(decl) {
			var lerr error
			doc, lerr = g.loadResolvedScope()
			if lerr != nil && !errors.Is(lerr, errNoResolvedScope) {
				g.log.Warn("resolved scope unreadable; session scope projects may be partial", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", lerr)
			}
			armed = g.resolvedScope != nil
			idx = newResolvedIndex(doc, decl)
		}
		sp = buildScopeProjects(decl, doc, idx, armed, g.cfg.ManagementProject, now, g.scopeVerdict(decl, idx, armed, now))
	}
	part, err := lib.ScopeProjectsPart(sp)
	if err != nil {
		g.log.Warn("scope projects not attached to session turn", lib.LogKeyTask, taskID, correlationAttr(correlationID), "err", err)
		return lib.Part{}, false
	}
	return part, true
}

// buildScopeProjects summarizes the install's in-scope GCP project IDs for a
// session turn using the same declaration, resolved scope and verdict rules as
// buildScopeView.
func buildScopeProjects(decl *scopeDeclaration, doc *resolvedScope, idx *resolvedIndex, armed bool, management string, now time.Time, verdict func(clusterTarget) error) lib.ScopeProjects {
	if !decl.Present {
		return lib.ScopeProjects{Projects: []string{}, Unbounded: true}
	}
	candidates := slices.Clone(decl.Projects)
	if management != "" {
		candidates = append(candidates, management)
	}
	if doc != nil {
		for _, r := range doc.Projects {
			candidates = append(candidates, r.ID)
		}
	}
	slices.Sort(candidates)
	candidates = slices.Compact(candidates)
	probe := clusterTarget{Location: probeTargetToken, Cluster: probeTargetToken}
	inScope := make([]string, 0, len(candidates))
	for _, p := range candidates {
		if !lib.ValidSubjectToken(p) {
			continue
		}
		probe.Project = p
		if verdict(probe) == nil {
			inScope = append(inScope, p)
		}
	}
	partial := false
	if declaresResolution(decl) {
		if !armed || doc == nil || idx == nil || doc.V != resolvedScopeVersion || doc.State != resolvedScopeStateOK || !idx.current || !freshWithin(doc.ResolvedAt, now, idx.bound) {
			partial = true
		} else {
			if containers, ok := resolvedContainersOf(doc); !ok {
				partial = true
			} else {
				for _, c := range containers {
					if c.Outcome != resolvedOutcomeOK {
						partial = true
						break
					}
				}
			}
			if !partial {
				for _, r := range doc.Projects {
					if r.ID == management || idx.excluded[r.ID] {
						continue
					}
					if excl, err := projectExcluded(r.ID, decl.Exclude.Projects); err != nil {
						partial = true
						break
					} else if excl {
						continue
					}
					if r.Outcome != resolvedOutcomeOK || !freshWithin(r.ConfirmedAt, now, idx.bound) {
						partial = true
						break
					}
				}
			}
			if !partial {
				if carried, ok := resolvedCarriedOf(doc); !ok {
					partial = true
				} else {
					for _, c := range carried {
						_, found := slices.BinarySearch(inScope, c.ID)
						if !found || (c.Outcome != "" && c.Outcome != resolvedOutcomeOK) {
							partial = true
							break
						}
					}
				}
			}
		}
	}
	if !partial {
		for _, p := range decl.Projects {
			if !lib.ValidSubjectToken(p) || p == management {
				continue
			}
			if excl, err := projectExcluded(p, decl.Exclude.Projects); err != nil {
				partial = true
				break
			} else if excl {
				continue
			}
			if _, found := slices.BinarySearch(inScope, p); !found {
				partial = true
				break
			}
		}
	}
	total := len(inScope)
	if len(inScope) > lib.ScopeProjectsMax {
		inScope = inScope[:lib.ScopeProjectsMax]
	}
	return lib.ScopeProjects{Projects: inScope, Total: total, Partial: partial}
}
