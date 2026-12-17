package main

import (
	"context"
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
	// watcherReadTimeout bounds one refresh's GET.
	watcherReadTimeout = 5 * time.Second
)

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
	return watcherSource{off: enabled != nil && !*enabled, fields: decodeUsage(pa.Status.Usage)}
}

// cachedWatcherSource is the last reading, nil when there is none yet, and
// starts a background refresh when there is none or it is past
// watcherCacheTTL and no refresh is running. It never waits on the read. A
// refresh that runs out of time keeps the previous reading.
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
			ctx, cancel := context.WithTimeout(context.Background(), watcherReadTimeout)
			defer cancel()
			src := s.readWatcherSource(ctx)
			s.watcher.mu.Lock()
			defer s.watcher.mu.Unlock()
			if ctx.Err() == nil || s.watcher.value == nil {
				s.watcher.value, s.watcher.readAt = &src, time.Now()
			}
			s.watcher.refreshing = false
		}()
	}
	return v
}
