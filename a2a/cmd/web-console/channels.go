/*
Copyright 2026 Google LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

// The channel feeds: event triage sessions under #alerts and scheduled
// checks under #scheduled, each with its summary line and reply count.

package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"time"
)

const (
	// channelListLimit is how many sessions one channel request reads from
	// Hermes, newest activity first. It is Hermes' own maximum page size.
	channelListLimit = 200
	// channelPostsLimit is how many posts a channel returns.
	channelPostsLimit = 50
	// channelStreamPollInterval is how often the alerts SSE stream checks for
	// updates so active alerts update without a manual browser refresh.
	channelStreamPollInterval = 2500 * time.Millisecond
	// channelStreamKeepaliveInterval keeps proxies/IAP from closing idle streams.
	channelStreamKeepaliveInterval = 15 * time.Second
	// channelStreamMaxLifetime caps a single SSE connection so EventSource
	// reconnects and re-validates the operator's gateway identity token.
	channelStreamMaxLifetime = 15 * time.Minute
	channelStreamEventPosts  = "posts"
	// channelSnapshotCacheTTL serves warm channel reads from cache within the
	// TTL to coalesce concurrent SSE/REST reads and reduce repeated Hermes list
	// calls across open browser tabs (cold misses are not coalesced).
	channelSnapshotCacheTTL = 5 * time.Second
	// recentSessionsCacheTTL serves warm /api/sessions/recent reads from cache
	// within the TTL (cold misses are not coalesced).
	recentSessionsCacheTTL = 5 * time.Second
	// channelSnapshotStaleMaxAge allows serving a recent cached snapshot
	// immediately while refreshing in the background so clicks never stall.
	channelSnapshotStaleMaxAge = 30 * time.Second
	// channelErrorFallbackMaxAge caps how old a cached snapshot may be when
	// served as a fallback during brief gateway rolling restarts.
	channelErrorFallbackMaxAge = 2 * time.Minute
	// channelWarmInterval keeps alerts and scheduled channel caches warm
	// proactively so cold page loads return in milliseconds instead of seconds.
	channelWarmInterval = 15 * time.Second
	// channelWarmTimeout bounds background cache warming so cold 50-post
	// summary batches finish cleanly instead of caching partial summaries.
	channelWarmTimeout = 20 * time.Second
	// channelPartialCacheBackdate keeps a partial-summary snapshot fresh only
	// briefly so the next poll completes missing summaries promptly.
	channelPartialCacheBackdate = channelSnapshotStaleMaxAge - 3*time.Second
	// channelFreshQueryParam bypasses the warm snapshot cache when set to "1".
	channelFreshQueryParam = "fresh"
	channelFreshQueryValue = "1"
)

// channelStreamLifetime is the active ceiling for handleChannelStream; tests
// override it to exercise expiry without waiting 15 minutes.
var channelStreamLifetime = channelStreamMaxLifetime

type channelSnapshotEntry struct {
	at    time.Time
	resp  map[string]any
	posts []recentSession
}

// channelKinds maps a channel name to the session kind it lists.
var channelKinds = map[string]string{
	"alerts":    kindEventTriage,
	"scheduled": kindScheduled,
}

func (s *server) buildChannelPostsResponse(ctx context.Context, name, kind string, allowCache bool) (map[string]any, []recentSession, *upstreamFailure) {
	s.channelCacheMu.Lock()
	gen := s.channelCacheGen
	s.channelCacheMu.Unlock()
	if allowCache {
		s.channelCacheMu.Lock()
		if s.channelCache != nil {
			if cached, ok := s.channelCache[name]; ok {
				age := time.Since(cached.at)
				if age < channelSnapshotCacheTTL {
					s.channelCacheMu.Unlock()
					return cached.resp, cached.posts, nil
				}
				if age < channelSnapshotStaleMaxAge {
					if s.channelCacheRefreshing == nil {
						s.channelCacheRefreshing = map[string]bool{}
					}
					if !s.channelCacheRefreshing[name] {
						s.channelCacheRefreshing[name] = true
						go func(chName, chKind string) {
							bgCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), channelWarmTimeout)
							defer cancel()
							_, _, _ = s.buildChannelPostsResponse(bgCtx, chName, chKind, false)
							s.channelCacheMu.Lock()
							delete(s.channelCacheRefreshing, chName)
							s.channelCacheMu.Unlock()
						}(name, kind)
					}
					s.channelCacheMu.Unlock()
					return cached.resp, cached.posts, nil
				}
			}
		}
		s.channelCacheMu.Unlock()
	}

	listCtx, cancel := context.WithTimeout(ctx, sessionListTimeout)
	defer cancel()
	listed, failure := s.listSessions(listCtx, fmt.Sprintf("/api/sessions?source=%s&limit=%d", sourceAPIServer, channelListLimit))
	if failure != nil {
		// During brief gateway rolling restarts, keep serving the last good
		// cached snapshot within channelErrorFallbackMaxAge rather than
		// blanking the operator dashboard.
		if allowCache {
			s.channelCacheMu.Lock()
			if cached, ok := s.channelCache[name]; ok && time.Since(cached.at) < channelErrorFallbackMaxAge {
				s.channelCacheMu.Unlock()
				return cached.resp, cached.posts, nil
			}
			s.channelCacheMu.Unlock()
		}
		return nil, nil, failure
	}
	posts := make([]recentSession, 0, channelPostsLimit)
	for _, sess := range listed {
		if sess.Kind == kind && len(posts) < channelPostsLimit {
			posts = append(posts, sess)
		}
	}
	s.attachSummaries(ctx, posts)
	partial := false
	for i := range posts {
		if summaryKinds[posts[i].Kind] && posts[i].MessageCount != nil && posts[i].Summary == nil {
			partial = true
			break
		}
	}
	cachedAt := time.Now()
	if partial {
		cachedAt = cachedAt.Add(-channelPartialCacheBackdate)
	}
	resp := map[string]any{"channel": name, "posts": posts}
	if ctx.Err() == nil {
		s.channelCacheMu.Lock()
		if s.channelCacheGen == gen {
			if s.channelCache == nil {
				s.channelCache = map[string]channelSnapshotEntry{}
			}
			s.channelCache[name] = channelSnapshotEntry{at: cachedAt, resp: resp, posts: posts}
		}
		s.channelCacheMu.Unlock()
	}
	return resp, posts, nil
}

func channelPostsFingerprint(posts []recentSession) string {
	var b strings.Builder
	for _, p := range posts {
		stage := ""
		prCount := 0
		traceLen := 0
		msgCount := 0
		if p.MessageCount != nil {
			msgCount = *p.MessageCount
		}
		if p.Summary != nil {
			stage = p.Summary.PipelineStage
			prCount = len(p.Summary.PullRequests)
			traceLen = len(p.Summary.Trace)
		}
		fmt.Fprintf(&b, "%s:%d:%s:%d:%d;", p.ID, msgCount, stage, prCount, traceLen)
	}
	return b.String()
}

func (s *server) invalidateChannelCache() {
	s.channelCacheMu.Lock()
	s.channelCacheGen++
	clear(s.channelCache)
	s.channelCacheMu.Unlock()
}

// warmChannelCaches primes alerts, scheduled, model, and usage caches at
// startup and keeps them warm periodically so user hits return immediately.
func (s *server) warmChannelCaches(ctx context.Context) {
	s.channelCacheMu.Lock()
	s.channelCacheEnabled = true
	s.channelCacheMu.Unlock()
	warmOnce := func() {
		// With the console door on, the channels are the gateway's reports
		// (handleChannelPosts), so there is no agent API list to warm.
		if s.door == nil {
			for chName, chKind := range channelKinds {
				wctx, cancel := context.WithTimeout(ctx, channelWarmTimeout)
				_, _, _ = s.buildChannelPostsResponse(wctx, chName, chKind, false)
				cancel()
			}
		}
		ictx, icancel := context.WithTimeout(ctx, sessionListTimeout)
		_ = s.currentModel(ictx)
		_ = s.currentUsage(ictx)
		icancel()
	}
	warmOnce()
	ticker := time.NewTicker(channelWarmInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			warmOnce()
		}
	}
}

// handleChannelPosts lists a channel's newest posts, newest activity first.
// It reads only sessions the gateway API created, so a chat platform's
// session never reaches a channel even when its title looks like one.
func (s *server) handleChannelPosts(w http.ResponseWriter, r *http.Request) {
	name := r.PathValue("name")
	kind, ok := channelKinds[name]
	if !ok {
		writeError(w, http.StatusNotFound, "unknown_channel", "The console has two channels: alerts and scheduled.")
		return
	}
	if s.door != nil {
		// The console door is on: the channel is the gateway's reports.
		s.doorChannelPosts(w, r, name, kind)
		return
	}
	s.channelCacheMu.Lock()
	cacheEnabled := s.channelCacheEnabled
	s.channelCacheMu.Unlock()
	allowCache := cacheEnabled && r.URL.Query().Get(channelFreshQueryParam) != channelFreshQueryValue
	resp, _, failure := s.buildChannelPostsResponse(r.Context(), name, kind, allowCache)
	if failure != nil {
		writeError(w, failure.status, failure.code, failure.message)
		return
	}
	writeJSON(w, http.StatusOK, resp)
}

// handleChannelStream pushes Server-Sent Events whenever a channel's posts,
// pipeline stages, execution traces, or PR links change.
func (s *server) handleChannelStream(w http.ResponseWriter, r *http.Request) {
	name := r.PathValue("name")
	kind, ok := channelKinds[name]
	if !ok {
		writeError(w, http.StatusNotFound, "unknown_channel", "The console has two channels: alerts and scheduled.")
		return
	}
	w.Header().Set("Content-Type", contentTypeEventStream)
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Accel-Buffering", "no")
	w.WriteHeader(http.StatusOK)

	rc := http.NewResponseController(w)
	_ = rc.SetWriteDeadline(time.Time{})
	_ = rc.Flush()

	var lastFP string
	sentInitial := false
	sendSnapshot := func() bool {
		resp, posts, failure := s.buildChannelPostsResponse(r.Context(), name, kind, true)
		if failure != nil {
			return true
		}
		fp := channelPostsFingerprint(posts)
		if sentInitial && fp == lastFP {
			return true
		}
		sentInitial = true
		lastFP = fp
		payload, err := json.Marshal(resp)
		if err != nil {
			return true
		}
		if _, err := fmt.Fprintf(w, "event: %s\ndata: %s\n\n", channelStreamEventPosts, payload); err != nil {
			return false
		}
		_ = rc.Flush()
		return true
	}

	if !sendSnapshot() {
		return
	}

	pollTicker := time.NewTicker(channelStreamPollInterval)
	defer pollTicker.Stop()
	keepaliveTicker := time.NewTicker(channelStreamKeepaliveInterval)
	defer keepaliveTicker.Stop()
	lifetimeTimer := time.NewTimer(channelStreamLifetime)
	defer lifetimeTimer.Stop()

	for {
		select {
		case <-r.Context().Done():
			return
		case <-lifetimeTimer.C:
			return
		case <-keepaliveTicker.C:
			if _, err := fmt.Fprint(w, sseKeepalive); err != nil {
				return
			}
			_ = rc.Flush()
		case <-pollTicker.C:
			if !sendSnapshot() {
				return
			}
		}
	}
}
