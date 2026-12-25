package gateway

import (
	"encoding/json"
	"errors"
	"slices"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The console's scope read (#9348): the install's scope as the gateway reads
// it, for the web console's scope page once it no longer asks the platform
// agent through the agent API door. Any verified login may read it, the read
// floor: the door showed the same projects and clusters to every signed-in
// person.

const (
	consoleScopeViaManagement = "management"
	consoleScopeViaExplicit   = "explicit"
	consoleScopeResolverAsset = "asset-inventory"
	consoleScopeResolverExpl  = "explicit"
	consoleScopeOutcomeOK     = "ok"
)

// consoleScope reads the declaration and the resolved document and builds the
// answer. An install with no scope file answers Present false with the
// management project alone, so the page still shows the install's own
// project; a scope file that can't be read is an error, which the route
// answers unavailable.
func (g *Gateway) consoleScope() (lib.ConsoleScope, error) {
	decl, err := loadScope(g.cfg.ScopeFile)
	if errors.Is(err, errNoScopeFile) {
		return buildConsoleScope(nil, nil, nil, g.cfg.ManagementProject), nil
	}
	if err != nil {
		return lib.ConsoleScope{}, err
	}
	doc, lerr := g.loadResolvedScope()
	if lerr != nil {
		// The rows and listings are missing, not the declaration: the page
		// still shows the explicit and management projects.
		g.log.Warn("resolved scope unreadable; the console's scope lists declared projects only", "err", lerr)
		doc = nil
	}
	var listing map[string]resolvedClusters
	if doc != nil && g.resolvedScope != nil {
		listing, _, _ = g.resolvedClusters(doc)
	}
	return buildConsoleScope(decl, doc, listing, g.cfg.ManagementProject), nil
}

// buildConsoleScope is the answer from what consoleScope read. Projects are
// the management project, then the declared explicit projects not excluded,
// then the resolved document's rows (which never repeat those two: the
// publisher gives them no row), each once. Exclusion is the gateway's own
// rule (projectExcluded: IDs, shell globs and numbers; an entry that can't
// be compiled excludes everything it might have meant, failing closed), and
// the management project is never excluded, as checkTargetScope treats it.
// The document's rows count only while it was resolved from this declaration
// (its member hash), as admission reads it; a stale one gives no rows. A
// project's cluster count and its clusters come from the document's
// listings, less the declared cluster exclusions; a project no listing has
// read has no count.
func buildConsoleScope(decl *scopeDeclaration, doc *resolvedScope, listing map[string]resolvedClusters, management string) lib.ConsoleScope {
	out := lib.ConsoleScope{Projects: []lib.ConsoleScopeProject{}, Clusters: []lib.ScopeCluster{}}
	if decl == nil {
		// No scope declared: the install's own project, as the page's
		// fallback has always shown it.
		if management != "" {
			out.Projects = append(out.Projects, lib.ConsoleScopeProject{ID: management, Via: []string{consoleScopeViaManagement}})
		}
		return out
	}
	out.Present = decl.Present
	out.MaxProjects = scopeMaxProjects(decl)
	out.Resolver = consoleScopeResolverExpl
	if len(decl.Folders) > 0 || len(decl.Organizations) > 0 {
		out.Resolver = consoleScopeResolverAsset
	}

	excluded := func(id string) bool {
		if id == management {
			return false
		}
		hit, err := projectExcluded(id, decl.Exclude.Projects)
		return hit || err != nil
	}
	excludedCluster := map[lib.ScopeCluster]bool{}
	for _, c := range decl.Exclude.Clusters {
		excludedCluster[lib.ScopeCluster{Project: c.ProjectID, Location: c.Location, Cluster: c.ClusterName}] = true
	}

	// The document counts, rows and listings alike, only while it was
	// resolved from this declaration, as admission reads it: one in error, of
	// another version, or stale would show old clusters as current.
	trusted := doc != nil && doc.V == resolvedScopeVersion && doc.State == resolvedScopeStateOK && doc.MemberHash == memberHash(decl)
	if !trusted {
		listing = nil
	} else if listingLeftOut(doc) {
		// The run wrote no cluster listing (it wouldn't fit one, or the write
		// was refused): the projects show no clusters, so say the list is short.
		out.ClustersTruncated = true
	}

	seen := map[string]bool{}
	add := func(id string, via []string, outcome string) {
		if id == "" || seen[id] || excluded(id) {
			return
		}
		seen[id] = true
		p := lib.ConsoleScopeProject{ID: id, Via: via, Outcome: outcome}
		if entry, ok := listing[id]; ok {
			n := 0
			for _, pair := range entry.Clusters {
				c := lib.ScopeCluster{Project: id, Location: pair[0], Cluster: pair[1]}
				if excludedCluster[c] {
					continue
				}
				n++
				if len(out.Clusters) < lib.ConsoleScopeClustersMax {
					out.Clusters = append(out.Clusters, c)
				} else {
					out.ClustersTruncated = true
				}
			}
			p.Clusters = &n
			if p.Outcome == "" {
				// A listing read it, so the project answered.
				p.Outcome = consoleScopeOutcomeOK
			}
		}
		out.Projects = append(out.Projects, p)
	}

	add(management, []string{consoleScopeViaManagement}, "")
	for _, id := range decl.Projects {
		add(id, []string{consoleScopeViaExplicit}, "")
	}
	if trusted {
		out.ResolvedAt = doc.ResolvedAt
		for _, row := range doc.Projects {
			add(row.ID, slices.Clone(row.Via), row.Outcome)
		}
	}
	return out
}

// boundConsoleScope trims sc until it encodes within lib.ConsoleScopeMaxBytes,
// so the answer fits one bus message: from the end of each list in turn,
// clusters, then the display-only lists (retiring, counted in
// RetiringOmitted; unmanaged; containers), then projects, keeping the share
// that fits, with the matching Truncated flag set. A
// declaration may admit thousands of projects (maxProjects), each with its
// own via list, and an answer the bus refuses would reach the console as
// silence.
func boundConsoleScope(sc *lib.ConsoleScope) {
	for {
		b, err := json.Marshal(sc)
		if err != nil || len(b) <= lib.ConsoleScopeMaxBytes {
			return
		}
		// Keep the share of entries that fits, a little under, so a pass or
		// two settles it; at least one entry goes each pass.
		keep := func(n int) int {
			k := int(float64(n) * float64(lib.ConsoleScopeMaxBytes) / float64(len(b)) * 0.95)
			return min(k, n-1)
		}
		switch {
		case len(sc.Clusters) > 0:
			sc.Clusters = sc.Clusters[:max(keep(len(sc.Clusters)), 0)]
			sc.ClustersTruncated = true
		case len(sc.Retiring) > 0:
			k := max(keep(len(sc.Retiring)), 0)
			sc.RetiringOmitted += len(sc.Retiring) - k
			sc.Retiring = sc.Retiring[:k]
		case len(sc.Unmanaged) > 0:
			sc.Unmanaged = sc.Unmanaged[:max(keep(len(sc.Unmanaged)), 0)]
			sc.ProjectsTruncated = true
		case len(sc.Containers) > 0:
			sc.Containers = sc.Containers[:max(keep(len(sc.Containers)), 0)]
			sc.ProjectsTruncated = true
		case len(sc.Projects) > 0:
			sc.Projects = sc.Projects[:max(keep(len(sc.Projects)), 0)]
			sc.ProjectsTruncated = true
		default:
			return
		}
	}
}

// listingLeftOut is whether doc's run wrote no cluster listing: the listing
// would not fit its ConfigMap (clustersListingOverflow), or its write was
// refused (clustersListingUnwritten). Either mark, well formed or not, means
// no listing stands behind the rows.
func listingLeftOut(doc *resolvedScope) bool {
	present := func(r json.RawMessage) bool { return len(r) > 0 && string(r) != "null" }
	return present(doc.ClustersListingOverflow) || present(doc.ClustersListingUnwritten)
}
