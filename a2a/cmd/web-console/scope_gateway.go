package main

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The scope page and the status chip on the A2A gateway (#9348): with the
// console door on (WEB_CONSOLE_GATEWAY_TURNS, s.door set), /api/scope and
// /api/status read the gateway's console read route instead of the platform
// agent's agent API door. Health is the bus connection and a ping, which
// needs no login; the scope is the route's scope answer, which needs one.

const (
	// consolePingTimeout bounds the status chip's ping. A gateway that
	// doesn't answer in this long reads as not answering.
	consolePingTimeout = 2 * time.Second
	// consoleScopeReadTimeout bounds the scope ask inside scopeTimeout, so
	// a gateway that doesn't answer reads as not answering (perhaps older
	// than this console) rather than as the request's own deadline.
	consoleScopeReadTimeout = scopeTimeout - time.Second

	gatewayHealthyDetail      = "the A2A gateway answered"
	gatewayBusDownDetail      = "the web console is not connected to the A2A bus"
	gatewayRefusedPingPrefix  = "the A2A gateway refused the ping: "
	gatewayUnaskablePrefix    = "the A2A gateway could not be asked: "
	scopeNeedsLoginNotice     = "Sign in through the install's login to see its scope."
	scopeRefusedNoticePrefix  = "The A2A gateway did not answer the scope: "
	scopeMissingNotice        = "The A2A gateway answered without a scope."
	scopeTruncatedNotice      = "The scope is too large to show whole; some projects or clusters are left out."
	watcherStatusUnknown      = "unknown"
	watcherNoReadingDetail    = "No current reading from the event watcher: it may be starting or not reachable (the PlatformAgent's events say which), or the operator predates the cluster gauges."
	watcherReadingDetail      = "Reading the event watcher's status from the PlatformAgent."
	watcherSpecDisabledDetail = "k8s-event-watcher is disabled in the PlatformAgent (spec.harness.eventWatcher.enabled: false)."
	// watcherAsOfSuffix says how old the reading may be: the operator polls
	// every five minutes and drops a reading after two failed polls, and the
	// console caches the PlatformAgent for environmentCacheTTL.
	watcherAsOfSuffix        = " (as of the operator's reading, up to about 11 minutes old)"
	watcherNotReportedDetail = "The console couldn't read the PlatformAgent, where the operator keeps the event watcher's status."
)

// gatewayHealth is the status chip on the gateway: healthy when the bus is
// connected and the route answers a ping within consolePingTimeout.
// A bus that is down is read's errConsoleDoorDown, said as such.
func (s *server) gatewayHealth(ctx context.Context) upstreamStatus {
	_, err := s.door.read(ctx, lib.ConsoleReadPing, lib.ConsoleReadAsk{}, consolePingTimeout)
	return upstreamStatus{Healthy: err == nil, Detail: gatewayHealthDetail(err)}
}

// gatewayHealthDetail says what a read's error means for the gateway's health.
func gatewayHealthDetail(err error) string {
	var refusal *consoleReadRefusal
	switch {
	case err == nil:
		return gatewayHealthyDetail
	case errors.Is(err, errConsoleDoorDown):
		return gatewayBusDownDetail
	case errors.Is(err, errConsoleReadSilent):
		return errConsoleReadSilent.Error()
	case errors.As(err, &refusal):
		return gatewayRefusedPingPrefix + refusal.Message
	default:
		return gatewayUnaskablePrefix + err.Error()
	}
}

// readGatewayScope is /api/scope on the gateway. With no login token there
// is no scope to read (a port-forward): the page gets the install's own
// cluster from the console's settings and a notice, as it did when the door
// had no snapshot. A refused token gets the same with the gateway's word for
// why. A gateway that doesn't answer reads as unreachable.
func (s *server) readGatewayScope(ctx context.Context, token string, now time.Time) scopeResponse {
	out, verified := s.readGatewayScopeAnswer(ctx, token, now)
	// The event watcher block comes from the PlatformAgent (#10224), from a
	// cached reading that never holds this load (cachedWatcherSource). An
	// unreachable gateway wins: the page's watcher reads as unreachable with
	// the status chip, not as the operator's last reading of the watcher.
	src := s.cachedWatcherSource()
	switch {
	case out.EventWatcher.Status == watcherStatusUnreachable:
	case src == nil:
		// The first read is still under way; the next load has it.
		out.EventWatcher = scopeWatcherStatus{Enabled: true, Status: watcherStatusUnknown, Detail: watcherReadingDetail}
	default:
		if w, ok := watcherFromSource(*src); ok {
			out.EventWatcher = w
			// Cluster names only for a person the gateway accepted, who
			// was given the scope: the list is read with the console's own
			// ServiceAccount, and a page with no login (or a refused one)
			// gets counts, as the environment card shows them, not names.
			if list, more, current := watcherUnmonitored(*src, w, now); current && verified {
				markUnmonitored(&out, list, more)
			}
		}
	}
	return out
}

// readGatewayScopeAnswer is the page from the gateway's scope answer alone,
// and whether the gateway accepted the login and answered with a scope.
func (s *server) readGatewayScopeAnswer(ctx context.Context, token string, now time.Time) (scopeResponse, bool) {
	if token == "" {
		h := s.gatewayHealth(ctx)
		out := gatewayScopeResponse(s.cfg, nil, h.Healthy, h.Detail, now)
		out.Notice = scopeNeedsLoginNotice
		return out, false
	}
	ans, err := s.door.read(ctx, lib.ConsoleReadScope, lib.ConsoleReadAsk{Token: token}, consoleScopeReadTimeout)
	var refusal *consoleReadRefusal
	switch {
	case err == nil && ans.Scope != nil:
		out := gatewayScopeResponse(s.cfg, ans.Scope, true, gatewayHealthyDetail, now)
		if ans.Scope.ClustersTruncated || ans.Scope.ProjectsTruncated {
			out.Notice = scopeTruncatedNotice
		}
		return out, true
	case err == nil:
		// An answer with neither a scope nor a code: the gateway is up.
		out := gatewayScopeResponse(s.cfg, nil, true, gatewayHealthyDetail, now)
		out.Notice = scopeMissingNotice
		return out, false
	case errors.As(err, &refusal):
		// The gateway answered, so it is up; the scope is what it refused.
		out := gatewayScopeResponse(s.cfg, nil, true, gatewayHealthyDetail, now)
		out.Notice = scopeRefusedNoticePrefix + refusal.Message
		return out, false
	default:
		return gatewayScopeResponse(s.cfg, nil, false, gatewayHealthDetail(err), now), false
	}
}

// gatewayScopeResponse maps the gateway's scope answer into the page's
// scopeResponse, so the page reads one shape on either door. The gateway
// names no per-cluster profiles (the platform agent's own, gone with it), so
// the profile columns are empty and every listed cluster is ready. Retiring
// projects (#10228) are left out, as buildScopeResponse leaves out every
// project not in scope. The event watcher block here is the gateway-health
// fallback; readGatewayScope replaces it with the PlatformAgent's reading
// (#10224) when the console can read that. With no answer, or an answer with no project, the page gets the
// install's own cluster from the console's settings, as buildScopeResponse
// does.
func gatewayScopeResponse(cfg config, sc *lib.ConsoleScope, healthy bool, detail string, now time.Time) scopeResponse {
	if sc == nil || len(sc.Projects) == 0 {
		out := buildScopeResponse(cfg, upstreamScopePayload{}, false, healthy, detail, now)
		out.EventWatcher = gatewayWatcherStatus(healthy, detail)
		return out
	}
	byProject := map[string][]scopeClusterRow{}
	for _, c := range sc.Clusters {
		byProject[c.Project] = append(byProject[c.Project], scopeClusterRow{
			Project: c.Project, Location: c.Location, Name: c.Cluster, Outcome: outcomeOK, Ready: true,
		})
	}
	out := scopeResponse{
		ResolvedAt:   sc.ResolvedAt,
		Present:      sc.Present,
		MaxProjects:  sc.MaxProjects,
		Resolver:     sc.Resolver,
		Projects:     []scopeProjectRow{},
		Clusters:     []scopeClusterRow{},
		EventWatcher: gatewayWatcherStatus(healthy, detail),
		Schedule:     nextDailyAudit(now),
	}
	if sc.Boundary != nil {
		out.Boundary = *sc.Boundary
	}
	for _, p := range sc.Projects {
		outcome := p.Outcome
		if outcome == "" {
			outcome = outcomeOK
		}
		via := p.Via
		if via == nil {
			via = []string{}
		}
		remedy := outcomeRemediation(outcome)
		rows := byProject[p.ID]
		for i := range rows {
			if outcome != outcomeOK {
				rows[i].Outcome, rows[i].Remediation = outcome, remedy
			}
		}
		out.Projects = append(out.Projects, scopeProjectRow{
			ID: p.ID, Via: via, Outcome: outcome, State: stateInScope, Clusters: p.Clusters,
			Profiles: []string{}, ClusterRows: rows, Remediation: remedy,
		})
		out.Clusters = append(out.Clusters, rows...)
	}
	for _, c := range sc.Containers {
		if c.ID == "" {
			continue
		}
		out.Containers = append(out.Containers, scopeContainerRow{
			ID: c.ID, Outcome: c.Outcome, Projects: c.Projects, Remediation: containerOutcomeRemediation(c.ID, c.Outcome),
		})
	}
	out.Summary = scopeSummaryCounts{TotalProjects: len(out.Projects), TotalClusters: len(out.Clusters)}
	for _, p := range out.Projects {
		if p.Outcome == outcomeOK {
			out.Summary.OKProjects++
		} else {
			out.Summary.ErrorProjects++
		}
	}
	for _, c := range out.Clusters {
		if c.Outcome == outcomeOK {
			out.Summary.OKClusters++
		} else {
			out.Summary.ErrorClusters++
		}
	}
	return out
}

// gatewayWatcherStatus is the event watcher block on the gateway when the
// console has no reading of the PlatformAgent (cachedWatcherSource says nil,
// or watcherFromSource false), and whenever the gateway is unreachable:
// "unknown", never "watching", so the page doesn't claim a watcher it can't
// see. An unreachable gateway still reads as unreachable.
func gatewayWatcherStatus(healthy bool, detail string) scopeWatcherStatus {
	if !healthy {
		return scopeWatcherStatus{Enabled: true, Status: watcherStatusUnreachable, Detail: detail}
	}
	return scopeWatcherStatus{Enabled: true, Status: watcherStatusUnknown, Detail: watcherNotReportedDetail}
}

// handleGatewayScope is handleScope with the console door on.
func (s *server) handleGatewayScope(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), scopeTimeout)
	defer cancel()
	writeJSON(w, http.StatusOK, s.readGatewayScope(ctx, s.loginToken(r), time.Now().UTC()))
}

// watcherFromSource is the event watcher block from the PlatformAgent
// (#10224): the spec's switch, and the two gauges the operator writes to
// status.usage from the watcher's metrics (clustersRegistered, clustersMonitored),
// absent while it has no current reading. False when the console couldn't
// read the PlatformAgent; the caller keeps its fallback then.
func watcherFromSource(src watcherSource) (scopeWatcherStatus, bool) {
	if src.unreadable != "" {
		return scopeWatcherStatus{}, false
	}
	if src.off {
		return scopeWatcherStatus{Enabled: false, Status: watcherStatusDisabled, Detail: watcherSpecDisabledDetail}, true
	}
	fields := src.fields
	registered, okR := fields["clustersRegistered"].(int64)
	monitored, okM := fields["clustersMonitored"].(int64)
	if !okR || !okM {
		return scopeWatcherStatus{Enabled: true, Status: watcherStatusUnknown, Detail: watcherNoReadingDetail}, true
	}
	out := scopeWatcherStatus{Enabled: true, WatchSetReady: true, ClustersUp: int(monitored), ClustersTotal: int(registered)}
	switch {
	case registered == 0:
		out.Healthy, out.Status, out.Detail = true, watcherStatusWatching, watcherActiveNoClustersDetail+watcherAsOfSuffix
	case monitored > 0:
		out.Healthy, out.Status = true, watcherStatusWatching
		out.Detail = fmt.Sprintf(watcherWatchingFmt, monitored, registered, pluralWord(int(registered), wordCluster, wordClusters)) + watcherAsOfSuffix
	default:
		out.Status = watcherStatusDegraded
		out.Detail = fmt.Sprintf(watcherWatchingFmt, monitored, registered, pluralWord(int(registered), wordCluster, wordClusters)) + watcherAsOfSuffix
	}
	return out, true
}

const (
	// unmonitoredFreshFor is how old the unmonitored list's stamp may be and
	// still name clusters (#10285). The operator restamps it on every poll
	// with a current reading (every 5 minutes), keeps it through one poll
	// that can't read the watcher, and clears it once it has no current
	// reading, so a current operator's stamp is at most about 10 minutes
	// old, plus the scrape's own time; the console's PlatformAgent cache
	// (watcherCacheTTL, 60 s) adds a minute, and another minute covers the
	// scrape and the stamp's truncation to the second. Older than that, the
	// stamp is one no current operator wrote: an operator from before the
	// list, after a rollback, leaves it as it stood, and the block shows
	// counts rather than names that may be wrong.
	unmonitoredFreshFor = 12 * time.Minute
	// unmonitoredClockSkew is how far ahead of this console's clock a stamp
	// may be and still count as fresh: the operator's and the console's
	// clocks aren't the same clock.
	unmonitoredClockSkew = time.Minute
)

// watcherUnmonitored is the unmonitored list when it's current: written by an
// operator that knows it (a stamp within unmonitoredFreshFor), and adding up,
// with its More count, to the gauges in the same block (registered less
// monitored). Anything else, a stale or absent stamp included, is not
// current, and the block shows counts.
func watcherUnmonitored(src watcherSource, w scopeWatcherStatus, now time.Time) ([]unmonitoredCluster, int64, bool) {
	if !src.hasUnmonitored || !w.WatchSetReady {
		return nil, 0, false
	}
	age := now.Sub(src.unmonitoredAt)
	if age > unmonitoredFreshFor || age < -unmonitoredClockSkew {
		return nil, 0, false
	}
	if int64(len(src.unmonitored))+src.unmonitoredMore != int64(w.ClustersTotal-w.ClustersUp) {
		return nil, 0, false
	}
	for _, c := range src.unmonitored {
		if c.Cluster == "" {
			return nil, 0, false
		}
	}
	return src.unmonitored, src.unmonitoredMore, true
}

// markUnmonitored names the unmonitored clusters in the watcher's detail
// line, every listed one whether or not the page has a row for it, with "and
// N more" for the More count alone; and marks the page's cluster rows: a
// listed cluster not watched, and every other row left unknown: the rows are
// the gateway's scope and the list the watcher's labels, which needn't name
// the same clusters (a cluster with no watcher client isn't registered, so it
// can't be listed), so no row is ever claimed watched. An entry with no
// project and location (the watcher's directly reached cluster, before its
// profile is absorbed) marks a row by the cluster's name alone. The scope the gateway answers is the install's, the
// same for every verified login, so a listed cluster is one any accepted
// person may see named.
func markUnmonitored(out *scopeResponse, list []unmonitoredCluster, more int64) {
	down := map[[3]string]bool{}
	downByName := map[string]bool{}
	var names []string
	for _, c := range list {
		down[[3]string{c.Project, c.Location, c.Cluster}] = true
		if c.Project == "" && c.Location == "" {
			// By name alone: two same-named clusters in different projects
			// would both read not watched, which errs the safe way.
			downByName[c.Cluster] = true
		}
		var parts []string
		for _, p := range []string{c.Project, c.Location, c.Cluster} {
			if p != "" {
				parts = append(parts, p)
			}
		}
		names = append(names, strings.Join(parts, "/"))
	}
	line := ". Not watching: " + strings.Join(names, ", ")
	switch {
	case len(names) == 0 && more == 0:
		// None down: the line stands.
		line = ""
	case more > 0:
		if len(names) == 0 {
			line = fmt.Sprintf(". Not watching %d %s.", more, pluralWord(int(more), wordCluster, wordClusters))
		} else {
			line += fmt.Sprintf(" and %d more.", more)
		}
	default:
		line += "."
	}
	out.EventWatcher.Detail += line
	f := false
	mark := func(rows []scopeClusterRow) {
		for i := range rows {
			if down[[3]string{rows[i].Project, rows[i].Location, rows[i].Name}] || downByName[rows[i].Name] {
				rows[i].Watching = &f
			}
		}
	}
	mark(out.Clusters)
	for i := range out.Projects {
		mark(out.Projects[i].ClusterRows)
	}
}
