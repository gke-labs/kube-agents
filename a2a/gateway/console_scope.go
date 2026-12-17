package gateway

import (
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
// answer. An install with no scope file answers Present false and nothing
// else, as the door did with no snapshot; a scope file that can't be read is
// an error, which the route answers unavailable.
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
// publisher gives them no row), each once. A project's cluster count and its
// clusters come from the document's listings, less the declared cluster
// exclusions; a project no listing has read has no count.
func buildConsoleScope(decl *scopeDeclaration, doc *resolvedScope, listing map[string]resolvedClusters, management string) lib.ConsoleScope {
	out := lib.ConsoleScope{Projects: []lib.ConsoleScopeProject{}, Clusters: []lib.ScopeCluster{}}
	if decl == nil {
		return out
	}
	out.Present = decl.Present
	out.MaxProjects = defaultScopeMaxProjects
	if decl.MaxProjects != nil {
		out.MaxProjects = *decl.MaxProjects
	}
	out.Resolver = consoleScopeResolverExpl
	if len(decl.Folders) > 0 || len(decl.Organizations) > 0 {
		out.Resolver = consoleScopeResolverAsset
	}

	excludedProject := map[string]bool{}
	for _, p := range decl.Exclude.Projects {
		excludedProject[p] = true
	}
	excludedCluster := map[lib.ScopeCluster]bool{}
	for _, c := range decl.Exclude.Clusters {
		excludedCluster[lib.ScopeCluster{Project: c.ProjectID, Location: c.Location, Cluster: c.ClusterName}] = true
	}

	seen := map[string]bool{}
	add := func(id string, via []string, outcome string) {
		if id == "" || seen[id] || excludedProject[id] {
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
	if doc != nil && doc.V == resolvedScopeVersion && doc.State == resolvedScopeStateOK {
		out.ResolvedAt = doc.ResolvedAt
		for _, row := range doc.Projects {
			add(row.ID, slices.Clone(row.Via), row.Outcome)
		}
	}
	return out
}
