package main

import (
	"context"
	"errors"
	"fmt"
	"net/http"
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
	watcherNoReadingDetail    = "No current reading from the event watcher (it may be starting, or not reachable); the PlatformAgent's events say which."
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
	// The event watcher block comes from the PlatformAgent the environment
	// card already reads (#10224). The read runs alongside the gateway's
	// answer, on the environment card's own budget and detached from this
	// request, so a cold read that outlasts the scope still finishes and
	// caches for the next load; this request waits no longer than its own
	// deadline and keeps the fallback if the read isn't back.
	envc := make(chan environmentResponse, 1)
	go func() {
		ectx, cancel := context.WithTimeout(context.WithoutCancel(ctx), environmentTimeout)
		defer cancel()
		envc <- s.currentEnvironment(ectx)
	}()
	out := s.readGatewayScopeAnswer(ctx, token, now)
	select {
	case env := <-envc:
		if w, ok := watcherFromEnvironment(env); ok {
			out.EventWatcher = w
		}
	case <-ctx.Done():
	}
	return out
}

// readGatewayScopeAnswer is the page from the gateway's scope answer alone.
func (s *server) readGatewayScopeAnswer(ctx context.Context, token string, now time.Time) scopeResponse {
	if token == "" {
		h := s.gatewayHealth(ctx)
		out := gatewayScopeResponse(s.cfg, nil, h.Healthy, h.Detail, now)
		out.Notice = scopeNeedsLoginNotice
		return out
	}
	ans, err := s.door.read(ctx, lib.ConsoleReadScope, lib.ConsoleReadAsk{Token: token}, consoleScopeReadTimeout)
	var refusal *consoleReadRefusal
	switch {
	case err == nil && ans.Scope != nil:
		out := gatewayScopeResponse(s.cfg, ans.Scope, true, gatewayHealthyDetail, now)
		if ans.Scope.ClustersTruncated || ans.Scope.ProjectsTruncated {
			out.Notice = scopeTruncatedNotice
		}
		return out
	case err == nil:
		// An answer with neither a scope nor a code: the gateway is up.
		out := gatewayScopeResponse(s.cfg, nil, true, gatewayHealthyDetail, now)
		out.Notice = scopeMissingNotice
		return out
	case errors.As(err, &refusal):
		// The gateway answered, so it is up; the scope is what it refused.
		out := gatewayScopeResponse(s.cfg, nil, true, gatewayHealthyDetail, now)
		out.Notice = scopeRefusedNoticePrefix + refusal.Message
		return out
	default:
		return gatewayScopeResponse(s.cfg, nil, false, gatewayHealthDetail(err), now)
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
// console can't read the PlatformAgent (watcherFromEnvironment says false):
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

// watcherFromEnvironment is the event watcher block from the PlatformAgent
// (#10224): the spec's switch, and the two gauges the operator writes to
// status.usage from the watcher's metrics (clustersRegistered, clustersMonitored),
// absent while it has no current reading. False when the console couldn't
// read the PlatformAgent at all; the caller keeps its fallback then.
func watcherFromEnvironment(env environmentResponse) (scopeWatcherStatus, bool) {
	if why, ok := env.Unavailable[unavailableUsageKey]; ok && why != usageAbsentReason {
		return scopeWatcherStatus{}, false
	}
	if env.eventWatcherOff {
		return scopeWatcherStatus{Enabled: false, Status: watcherStatusDisabled, Detail: watcherSpecDisabledDetail}, true
	}
	var fields map[string]any
	if env.Usage != nil {
		fields = env.Usage.Fields
	}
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
