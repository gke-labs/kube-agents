package main

import (
	"context"
	"encoding/json"
	"fmt"
	"sync"
	"time"
)

// The event watcher's reading for the scope page on the A2A gateway (#10224):
// the PlatformAgent's spec switch and the two gauges the operator's usage
// poller writes to status.usage from the watcher's metrics. Read with one GET
// of the PlatformAgent, not the environment card's whole walk, and cached on
// its own: a load is served the last reading at once, past its TTL too, while
// one background refresh runs, and a load with no reading yet gets the
// fallback without waiting.

const (
	// watcherCacheTTL is how long a reading counts as current before a load
	// starts a refresh; the load is still served it meanwhile.
	watcherCacheTTL = 60 * time.Second
	// watcherRetryAfter is how soon a cold read that timed out is tried
	// again.
	watcherRetryAfter = 10 * time.Second
)

// watcherReadTimeout bounds one refresh's GET (a variable so a test can
// shorten it).
var watcherReadTimeout = 5 * time.Second

// onWatcherRefresh, when set (tests), is called as each refresh starts.
var onWatcherRefresh func()

// watcherSource is what the watcher block reads off the PlatformAgent.
type watcherSource struct {
	// unreadable says why the console couldn't read the PlatformAgent;
	// empty when it could.
	unreadable string
	// off is spec.harness.eventWatcher.enabled set false (absent is on).
	off bool
	// fields is status.usage through the console's usage allowlist
	// (decodeUsage); nil with no usage block.
	fields map[string]any
	// unmonitored is status.usage.clustersUnmonitored and its More count and
	// stamp as written (#10285), before any check: watcherUnmonitored decides
	// whether they're current.
	unmonitored     []unmonitoredCluster
	unmonitoredMore int64
	unmonitoredAt   time.Time
	hasUnmonitored  bool
}

// unmonitoredCluster is one clustersUnmonitored entry.
type unmonitoredCluster struct {
	Project  string `json:"project"`
	Location string `json:"location"`
	Cluster  string `json:"cluster"`
}

// watcherCache holds the last reading. refreshing makes the refresh single:
// a load past the TTL starts one only when none is running.
type watcherCache struct {
	mu         sync.Mutex
	value      *watcherSource
	readAt     time.Time
	refreshing bool
}

// readWatcherSource is one GET of the install's PlatformAgent.
func (s *server) readWatcherSource(ctx context.Context) watcherSource {
	if s.kube == nil {
		return watcherSource{unreadable: noServiceAccountReason}
	}
	ns := s.cfg.PodNamespace
	if ns == "" {
		return watcherSource{unreadable: podNamespaceUnsetReason}
	}
	var pa struct {
		Spec struct {
			Harness struct {
				EventWatcher struct {
					Enabled *bool `json:"enabled"`
				} `json:"eventWatcher"`
			} `json:"harness"`
		} `json:"spec"`
		Status struct {
			Usage map[string]any `json:"usage"`
		} `json:"status"`
	}
	if err := s.kube.get(ctx, fmt.Sprintf(platformAgentsAPIPath, ns, s.cfg.PlatformAgentName), &pa); err != nil {
		return watcherSource{unreadable: "platformagent: " + err.Error()}
	}
	enabled := pa.Spec.Harness.EventWatcher.Enabled
	src := watcherSource{off: enabled != nil && !*enabled, fields: decodeUsage(pa.Status.Usage)}
	readUnmonitored(&src, pa.Status.Usage)
	return src
}

// cachedWatcherSource is the last reading, nil when there is none yet, and
// starts a background refresh when there is none or it is past
// watcherCacheTTL and no refresh is running. It never waits on the read. A
// refresh that runs out of time keeps the previous reading, or, with none,
// keeps the timed-out one and retries after watcherRetryAfter.
func (s *server) cachedWatcherSource() *watcherSource {
	s.watcher.mu.Lock()
	defer s.watcher.mu.Unlock()
	v := s.watcher.value
	if (v == nil || time.Since(s.watcher.readAt) >= watcherCacheTTL) && !s.watcher.refreshing {
		s.watcher.refreshing = true
		if onWatcherRefresh != nil {
			onWatcherRefresh()
		}
		go func() {
			// However the refresh ends, a panic included, the next load
			// may start another: the reading never stops refreshing.
			defer func() {
				_ = recover()
				s.watcher.mu.Lock()
				s.watcher.refreshing = false
				s.watcher.mu.Unlock()
			}()
			ctx, cancel := context.WithTimeout(context.Background(), watcherReadTimeout)
			defer cancel()
			src := s.readWatcherSource(ctx)
			s.watcher.mu.Lock()
			defer s.watcher.mu.Unlock()
			switch {
			case ctx.Err() == nil:
				s.watcher.value, s.watcher.readAt = &src, time.Now()
			case s.watcher.value == nil:
				// A cold read that timed out: keep it, so the page says why,
				// but retry after watcherRetryAfter rather than a whole TTL.
				s.watcher.value, s.watcher.readAt = &src, time.Now().Add(watcherRetryAfter-watcherCacheTTL)
			}
		}()
	}
	return v
}

// readUnmonitored copies the unmonitored list's three fields out of
// status.usage as served. The stamp is what says the operator wrote them: an
// absent list beside a stamp is an empty one (none down, omitted when
// written), and an absent More is zero. A field of the wrong shape leaves the
// list unread, so the block shows counts.
func readUnmonitored(src *watcherSource, usage map[string]any) {
	list := []unmonitoredCluster{}
	if raw, ok := usage["clustersUnmonitored"]; ok && raw != nil {
		b, err := json.Marshal(raw)
		if err != nil || json.Unmarshal(b, &list) != nil {
			return
		}
	}
	stamp, ok := usage["clustersUnmonitoredObservedAt"].(string)
	if !ok {
		return
	}
	at, err := time.Parse(time.RFC3339, stamp)
	if err != nil {
		return
	}
	if v, ok := usage["clustersUnmonitoredMore"]; ok && v != nil {
		f, isNum := v.(float64)
		if !isNum || f < 0 || f != float64(int64(f)) {
			return
		}
		src.unmonitoredMore = int64(f)
	}
	src.unmonitored, src.unmonitoredAt, src.hasUnmonitored = list, at, true
}
