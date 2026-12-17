// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package main

import (
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	"k8s.io/apimachinery/pkg/types"

	"github.com/gke-labs/kube-agents/k8s-operator/pkg/fakeapiserver"
)

const (
	clusterPrefix         = "c-"
	clusterNameFormat     = "c-%04d"
	injectedEventReason   = "BackOff"
	injectedEventNS       = "team-0"
	injectedEventFormat   = "injected-%d-%d-%d"
	injectedPodKind       = "Pod"
	injectedPodNameFormat = "workload-svc-%d-pod"
	injectedPodUIDFormat  = "mock-pod-uid-%d-%d"
	injectedAPIVersion    = "v1"
	injectedEventMessage  = "Back-off restarting failed container app"
	injectedEventCount    = int32(5)
	injectedEventSpan     = 5 * time.Minute
	unknownClusterMsg     = "unknown virtual cluster host"
	outOfRangeClusterMsg  = "cluster index outside active fleet size"
)

// ClusterFarm multiplexes N procedural fakeapiserver.Handler instances on one
// process with O(1) memory per cluster.
type ClusterFarm struct {
	store *ConfigStore

	mu       sync.RWMutex
	handlers map[int]*fakeapiserver.Handler

	requests atomic.Int64
	notFound atomic.Int64
}

func newClusterFarm(store *ConfigStore) *ClusterFarm {
	return &ClusterFarm{
		store:    store,
		handlers: make(map[int]*fakeapiserver.Handler),
	}
}

func clusterName(index int) string {
	return fmt.Sprintf(clusterNameFormat, index)
}

func (f *ClusterFarm) clusterHost(index int) string {
	return clusterName(index) + "." + f.store.Get().ClusterDomain
}

func parseClusterIndex(hostOrName string, domain string) (int, bool) {
	name := strings.TrimSuffix(hostOrName, "."+domain)
	if !strings.HasPrefix(name, clusterPrefix) {
		return 0, false
	}
	numStr := strings.TrimPrefix(name, clusterPrefix)
	idx, err := strconv.Atoi(numStr)
	// Only the canonical name is a cluster: c-1 or c-+1 for c-0001 would
	// each be a host the proxy mints a leaf certificate for.
	if err != nil || idx < 1 || name != clusterName(idx) {
		return 0, false
	}
	return idx, true
}

// Reset expires open watch streams and drops cached handlers after a
// scale-profile change so subsequent requests observe the updated per-cluster
// sizes and throttle settings.
func (f *ClusterFarm) Reset() {
	f.mu.Lock()
	old := f.handlers
	f.handlers = make(map[int]*fakeapiserver.Handler)
	f.mu.Unlock()
	for _, h := range old {
		h.Expire()
	}
}

func (f *ClusterFarm) handlerFor(index int) (*fakeapiserver.Handler, bool) {
	cfg := f.store.Get()
	if index < 1 || index > cfg.Clusters {
		return nil, false
	}
	f.mu.RLock()
	h, ok := f.handlers[index]
	f.mu.RUnlock()
	if ok {
		return h, true
	}

	f.mu.Lock()
	defer f.mu.Unlock()
	if h, ok := f.handlers[index]; ok {
		return h, true
	}
	// Read again under the lock Reset takes: a handler built from a config
	// read before a config change must not land in the map after its Reset.
	cfg = f.store.Get()
	if index > cfg.Clusters {
		return nil, false
	}
	h = fakeapiserver.NewHandler(fakeapiserver.Options{
		Seed:                 int64(index),
		Sizes:                cfg.clusterSizes(),
		WatchListUnsupported: cfg.WatchListUnsupported,
	})
	if cfg.ThrottleEveryN > 0 {
		h.ThrottleEveryN(cfg.ThrottleEveryN, time.Duration(cfg.RetryAfterSeconds)*time.Second)
	}
	f.handlers[index] = h
	return h, true
}

// ServeCluster handles one Kubernetes API request addressed to host.
func (f *ClusterFarm) ServeCluster(host string, w http.ResponseWriter, r *http.Request) {
	f.requests.Add(1)
	cfg := f.store.Get()
	idx, ok := parseClusterIndex(host, cfg.ClusterDomain)
	if !ok {
		f.notFound.Add(1)
		http.Error(w, unknownClusterMsg, http.StatusNotFound)
		return
	}
	h, ok := f.handlerFor(idx)
	if !ok {
		f.notFound.Add(1)
		http.Error(w, outOfRangeClusterMsg, http.StatusNotFound)
		return
	}
	h.ServeHTTP(w, r)
}

// ExpireAll triggers a 410 watch rollover across every active cluster handler.
func (f *ClusterFarm) ExpireAll() int {
	f.mu.RLock()
	list := make([]*fakeapiserver.Handler, 0, len(f.handlers))
	for _, h := range f.handlers {
		list = append(list, h)
	}
	f.mu.RUnlock()
	for _, h := range list {
		h.Expire()
	}
	return len(list)
}

// InjectEvents pushes perCluster synthetic Warning events to every active
// cluster handler and returns how many it pushed.
func (f *ClusterFarm) InjectEvents(perCluster int) int {
	f.mu.RLock()
	// Keyed by cluster index: the names and UIDs below carry it, so the
	// same Pod of the same cluster has the same UID on every call.
	list := make(map[int]*fakeapiserver.Handler, len(f.handlers))
	for index, h := range f.handlers {
		list[index] = h
	}
	f.mu.RUnlock()
	now := metav1.Now()
	firstSeen := metav1.NewTime(now.Add(-injectedEventSpan))
	total := 0
	for cIdx, h := range list {
		gen := h.Generator()
		podCount := gen.Sizes().Pods
		for j := 0; j < perCluster; j++ {
			podName := fmt.Sprintf(injectedPodNameFormat, j)
			podNS := injectedEventNS
			podUID := types.UID(fmt.Sprintf(injectedPodUIDFormat, cIdx, j))
			if podCount > 0 {
				podIdx := j % podCount
				podName, podNS = gen.PodName(podIdx)
				podUID = gen.Pod(podIdx).UID
			}
			h.AddEvent(corev1.Event{
				ObjectMeta: metav1.ObjectMeta{
					Name:      fmt.Sprintf(injectedEventFormat, cIdx, j, now.UnixNano()),
					Namespace: podNS,
				},
				InvolvedObject: corev1.ObjectReference{
					Kind:       injectedPodKind,
					Namespace:  podNS,
					Name:       podName,
					UID:        podUID,
					APIVersion: injectedAPIVersion,
				},
				Reason:         injectedEventReason,
				Type:           corev1.EventTypeWarning,
				Message:        injectedEventMessage,
				FirstTimestamp: firstSeen,
				LastTimestamp:  now,
				Count:          injectedEventCount,
			})
			total++
		}
	}
	return total
}

// ActiveHandlers returns how many virtual cluster handlers are currently instantiated.
func (f *ClusterFarm) ActiveHandlers() int {
	f.mu.RLock()
	defer f.mu.RUnlock()
	return len(f.handlers)
}
