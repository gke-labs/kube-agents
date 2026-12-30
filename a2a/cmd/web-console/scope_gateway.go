package main

import (
	"context"
	"errors"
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

	gatewayHealthyDetail     = "the A2A gateway answered"
	gatewayBusDownDetail     = "the web console is not connected to the A2A bus"
	gatewayRefusedPingPrefix = "the A2A gateway refused the ping: "
	gatewayUnaskablePrefix   = "the A2A gateway could not be asked: "
	scopeNeedsLoginNotice    = "Sign in through the install's login to see its scope."
	scopeRefusedNoticePrefix = "The A2A gateway did not answer the scope: "
	scopeMissingNotice       = "The A2A gateway answered without a scope."
	scopeTruncatedNotice     = "The scope is too large to show whole; some projects or clusters are left out."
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
	if token == "" {
		// Nothing is asked: the install's own project and cluster as not
		// available (gatewayTurnsScope), and the notice. The bus's state is
		// the status chip's to say.
		out := gatewayTurnsScope(s.cfg, now)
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
// project not in scope. The event watcher isn't reported on the gateway yet
// (#10224). With no answer, or an answer with no project, the page gets the
// install's own project and cluster from the console's settings, as not
// available (gatewayTurnsScope).
func gatewayScopeResponse(cfg config, sc *lib.ConsoleScope, healthy bool, detail string, now time.Time) scopeResponse {
	if sc == nil || len(sc.Projects) == 0 {
		// The install's own project and cluster as not available, never as
		// unreachable with a GKE remediation: what failed is the gateway's
		// answer, which the event watcher block names.
		out := gatewayTurnsScope(cfg, now)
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

// gatewayWatcherStatus is the event watcher block on the gateway, which
// doesn't report the watcher yet (#10224): watcherStatusUnavailable, as with
// any gateway-turns read of it, never "watching", so the page doesn't claim a
// watcher it can't see. An unreachable gateway still reads as unreachable.
func gatewayWatcherStatus(healthy bool, detail string) scopeWatcherStatus {
	if !healthy {
		return scopeWatcherStatus{Enabled: true, Status: watcherStatusUnreachable, Detail: detail}
	}
	return scopeWatcherStatus{Enabled: true, Status: watcherStatusUnavailable, Detail: watcherGatewayTurnsDetail}
}

// handleGatewayScope is handleScope with the console door on.
func (s *server) handleGatewayScope(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), scopeTimeout)
	defer cancel()
	writeJSON(w, http.StatusOK, s.readGatewayScope(ctx, s.loginToken(r), time.Now().UTC()))
}
