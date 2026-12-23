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
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus/testutil"
	container "google.golang.org/api/container/v1"
	"k8s.io/client-go/kubernetes/fake"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/clusterprofiles"
)

var scopeTestNow = time.Date(2026, 11, 2, 14, 30, 0, 0, time.UTC)

type watcherScopeDir struct {
	t                 *testing.T
	dir               string
	scopePath         string
	resolvedPath      string
	scopeClustersPath string
}

func newWatcherScopeDir(t *testing.T) *watcherScopeDir {
	t.Helper()
	dir := t.TempDir()
	return &watcherScopeDir{
		t:                 t,
		dir:               dir,
		scopePath:         filepath.Join(dir, "scope.json"),
		resolvedPath:      filepath.Join(dir, "resolved-scope.json"),
		scopeClustersPath: filepath.Join(dir, "scope-clusters.json.gz"),
	}
}

// writeAll writes scope.json, scope-clusters.json.gz, and resolved-scope.json
// with matching memberHash and clustersRef digest.
func (d *watcherScopeDir) writeAll(scopeJSON, listingJSON string, rows []map[string]any, excluded []string, resolvedAt string) {
	d.t.Helper()
	if err := os.WriteFile(d.scopePath, []byte(scopeJSON), 0o600); err != nil {
		d.t.Fatal(err)
	}
	var buf bytes.Buffer
	zw := gzip.NewWriter(&buf)
	if _, err := zw.Write([]byte(listingJSON)); err != nil {
		d.t.Fatal(err)
	}
	if err := zw.Close(); err != nil {
		d.t.Fatal(err)
	}
	gz := buf.Bytes()
	if err := os.WriteFile(d.scopeClustersPath, gz, 0o600); err != nil {
		d.t.Fatal(err)
	}
	sum := sha256.Sum256(gz)
	sha := hex.EncodeToString(sum[:])

	hash := computeTestMemberHash(d.t, scopeJSON)
	if rows == nil {
		rows = []map[string]any{}
	}
	if excluded == nil {
		excluded = []string{}
	}
	doc := map[string]any{
		"v":                1,
		"resolvedAt":       resolvedAt,
		"memberHash":       hash,
		"state":            "ok",
		"excludedProjects": excluded,
		"projects":         rows,
		"clustersRef": map[string]any{
			"name":       "pa-scope-clusters",
			"resolvedAt": resolvedAt,
			"sha256":     sha,
		},
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		d.t.Fatal(err)
	}
	if err := os.WriteFile(d.resolvedPath, raw, 0o600); err != nil {
		d.t.Fatal(err)
	}
}

func computeTestMemberHash(t *testing.T, scopeJSON string) string {
	t.Helper()
	var parsed struct {
		Projects       []string `json:"projects"`
		Folders        []string `json:"folders"`
		Organizations  []string `json:"organizations"`
		SharedVpcHosts []string `json:"sharedVpcHosts"`
		MetricsScopes  []string `json:"metricsScopes"`
		MaxProjects    *int     `json:"maxProjects"`
		Exclude        struct {
			Projects []string `json:"projects"`
		} `json:"exclude"`
	}
	if err := json.Unmarshal([]byte(scopeJSON), &parsed); err != nil {
		t.Fatal(err)
	}
	norm := func(in []string) []string {
		if len(in) == 0 {
			return []string{}
		}
		cp := append([]string(nil), in...)
		sort.Strings(cp)
		out := cp[:0]
		for _, v := range cp {
			if len(out) == 0 || out[len(out)-1] != v {
				out = append(out, v)
			}
		}
		return out
	}
	maxP := 100
	if parsed.MaxProjects != nil && *parsed.MaxProjects > 0 {
		maxP = *parsed.MaxProjects
	}
	canonical := map[string]any{
		"exclude":        map[string]any{"projects": norm(parsed.Exclude.Projects)},
		"folders":        norm(parsed.Folders),
		"maxProjects":    maxP,
		"metricsScopes":  norm(parsed.MetricsScopes),
		"organizations":  norm(parsed.Organizations),
		"projects":       norm(parsed.Projects),
		"sharedVpcHosts": norm(parsed.SharedVpcHosts),
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(canonical); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(bytes.TrimRight(buf.Bytes(), "\n"))
	return "sha256:" + hex.EncodeToString(sum[:])
}

func stubScopeClock(t *testing.T, clock func() time.Time) {
	t.Helper()
	saved := scopeClock
	scopeClock = clock
	t.Cleanup(func() { scopeClock = saved })
}

func TestValidate_ScopeDiscoveryFlags(t *testing.T) {
	base := func() flags {
		return flags{
			daemonURL:   "http://localhost:8699",
			tokenEnv:    "TOKEN",
			mode:        "per-incident",
			owner:       "watcher",
			dedupWindow: time.Minute,
		}
	}

	// All 1-of-3 and 2-of-3 partial combinations must be rejected.
	partials := []struct {
		name              string
		scope, res, clust string
	}{
		{"only scope-file", "/s", "", ""},
		{"only resolved-scope-file", "", "/r", ""},
		{"only scope-clusters-file", "", "", "/c"},
		{"missing scope-clusters-file", "/s", "/r", ""},
		{"missing resolved-scope-file", "/s", "", "/c"},
		{"missing scope-file", "", "/r", "/c"},
	}
	for _, tc := range partials {
		t.Run(tc.name, func(t *testing.T) {
			f := base()
			f.clusterName = "host"
			f.scopeFile, f.resolvedScopeFile, f.scopeClustersFile = tc.scope, tc.res, tc.clust
			err := f.validate()
			if err == nil || !strings.Contains(err.Error(), "must all be set together") {
				t.Fatalf("err = %v, want partial scope flags error", err)
			}
		})
	}

	t.Run("scope triple alone requires no cluster-name", func(t *testing.T) {
		f := base()
		f.scopeFile, f.resolvedScopeFile, f.scopeClustersFile = "/s", "/r", "/c"
		if err := f.validate(); err != nil {
			t.Fatalf("unexpected err: %v", err)
		}
	})

	t.Run("scope triple with in-cluster requires cluster-name", func(t *testing.T) {
		f := base()
		f.inCluster = true
		f.scopeFile, f.resolvedScopeFile, f.scopeClustersFile = "/s", "/r", "/c"
		err := f.validate()
		if err == nil || !strings.Contains(err.Error(), "--cluster-name is required when combining --scope-file") {
			t.Fatalf("err = %v, want --cluster-name error", err)
		}
	})

	t.Run("cluster-location requires management-project", func(t *testing.T) {
		f := base()
		f.clusterName = "host"
		f.clusterLocation = "us-central1"
		err := f.validate()
		if err == nil || !strings.Contains(err.Error(), "--cluster-location requires --management-project") {
			t.Fatalf("err = %v, want --management-project error", err)
		}
	})

	t.Run("cluster-location requires cluster-name", func(t *testing.T) {
		f := base()
		f.scopeFile, f.resolvedScopeFile, f.scopeClustersFile = "/s", "/r", "/c"
		f.managementProject = "mgmt"
		f.clusterLocation = "us-central1"
		err := f.validate()
		if err == nil || !strings.Contains(err.Error(), "--cluster-location requires --cluster-name") {
			t.Fatalf("err = %v, want --cluster-name error", err)
		}
	})

	t.Run("full explicit direct triple with scope is valid", func(t *testing.T) {
		f := base()
		f.inCluster = true
		f.clusterName = "host"
		f.managementProject = "mgmt"
		f.clusterLocation = "us-central1"
		f.scopeFile, f.resolvedScopeFile, f.scopeClustersFile = "/s", "/r", "/c"
		if err := f.validate(); err != nil {
			t.Fatalf("unexpected err: %v", err)
		}
	})
}

func TestBuildWatchSet_ScopeOnlyAndMissingProfilesDirDoesNotCrashloop(t *testing.T) {
	captureLog(t)
	stubGKE(t)
	stubScopeClock(t, func() time.Time { return scopeTestNow })
	at := scopeTestNow.Add(-5 * time.Minute).Format(time.RFC3339)

	sd := newWatcherScopeDir(t)
	sd.writeAll(
		`{"present":true,"projects":["p1"]}`,
		`{"p1":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true}}`,
		nil, nil, at,
	)

	// Post-Hermes transition: --profiles-dir points to a non-existent directory,
	// while scope ConfigMaps are mounted. Must succeed without crashlooping.
	f := &flags{
		profilesDir:       filepath.Join(t.TempDir(), "does-not-exist"),
		scopeFile:         sd.scopePath,
		resolvedScopeFile: sd.resolvedPath,
		scopeClustersFile: sd.scopeClustersPath,
		managementProject: "mgmt",
	}
	got, err := buildWatchSet(context.Background(), f, newMetrics())
	if err != nil {
		t.Fatalf("buildWatchSet failed when profilesDir missing with scope enabled: %v", err)
	}
	if len(got) != 1 || got[0].identity() != "p1/us-central1/c1" || !strings.HasPrefix(got[0].Profile, clusterprofiles.ScopeProfilePrefix) {
		t.Fatalf("got = %+v, want single scope cluster p1/us-central1/c1", got)
	}

	// Contrast: inert default (scope disabled) still fails on missing profilesDir.
	fLegacy := &flags{profilesDir: filepath.Join(t.TempDir(), "does-not-exist")}
	if _, err := buildWatchSet(context.Background(), fLegacy, newMetrics()); err == nil {
		t.Fatal("missing --profiles-dir with scope disabled must still return an error")
	}
}

func TestBuildWatchSet_BothSourcesDeduplicateAndApplyExclusions(t *testing.T) {
	captureLog(t)
	var described []string
	stubGKE(t)
	base := discovery.Describe
	discovery.Describe = func(ctx context.Context, id clusterprofiles.Identity) (*container.Cluster, error) {
		described = append(described, id.String())
		return base(ctx, id)
	}
	stubScopeClock(t, func() time.Time { return scopeTestNow })
	at := scopeTestNow.Add(-5 * time.Minute).Format(time.RFC3339)

	profilesDir := t.TempDir()
	// Shared cluster (present in BOTH profiles and scope).
	writeClusterProfile(t, profilesDir, "cluster-shared", "p1", "shared", "us-central1")
	// Profile-only cluster that is explicitly excluded in scope.json.
	writeClusterProfile(t, profilesDir, "cluster-excluded", "p1", "excluded", "us-central1")
	// Profile-only cluster that is NOT excluded.
	writeClusterProfile(t, profilesDir, "cluster-prof-only", "p1", "prof-only", "us-central1")

	sd := newWatcherScopeDir(t)
	sd.writeAll(
		`{"present":true,"projects":["p1"],"exclude":{"clusters":[{"projectId":"p1","location":"us-central1","clusterName":"excluded"}]}}`,
		`{"p1":{"at":"`+at+`","clusters":[["us-central1","shared"],["us-central1","scope-only"],["us-central1","excluded"]],"complete":true}}`,
		nil, nil, at,
	)

	f := &flags{
		profilesDir:       profilesDir,
		scopeFile:         sd.scopePath,
		resolvedScopeFile: sd.resolvedPath,
		scopeClustersFile: sd.scopeClustersPath,
		managementProject: "mgmt",
	}
	got, err := buildWatchSet(context.Background(), f, newMetrics())
	if err != nil {
		t.Fatalf("buildWatchSet: %v", err)
	}

	gotIDs := map[string]string{}
	for _, tc := range got {
		gotIDs[tc.identity()] = tc.Profile
	}
	if len(got) != 3 {
		t.Fatalf("len(got) = %d (%v), want 3 (shared, prof-only, scope-only)", len(got), gotIDs)
	}
	if gotIDs["p1/us-central1/shared"] != "cluster-shared" {
		t.Errorf("shared cluster profile = %q, want cluster-shared", gotIDs["p1/us-central1/shared"])
	}
	if _, ok := gotIDs["p1/us-central1/excluded"]; ok {
		t.Errorf("excluded cluster was admitted into watch set")
	}
	if !strings.HasPrefix(gotIDs["p1/us-central1/scope-only"], clusterprofiles.ScopeProfilePrefix) {
		t.Errorf("scope-only cluster profile = %q, want scope- prefix", gotIDs["p1/us-central1/scope-only"])
	}
	// Shared cluster must be described only ONCE across both sources.
	sharedCalls := 0
	for _, id := range described {
		if id == "p1/us-central1/shared" {
			sharedCalls++
		}
	}
	if sharedCalls != 1 {
		t.Errorf("shared cluster described %d times, want 1", sharedCalls)
	}
}

func TestBuildWatchSet_ExplicitDirectTripleDisambiguatesSameClusterName(t *testing.T) {
	captureLog(t)
	stubGKE(t)
	autopilotClusters(t, "prod")
	stubScopeClock(t, func() time.Time { return scopeTestNow })
	at := scopeTestNow.Add(-5 * time.Minute).Format(time.RFC3339)

	sd := newWatcherScopeDir(t)
	sd.writeAll(
		`{"present":true,"projects":["mgmt","peer"]}`,
		`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","prod"]],"complete":true},"peer":{"at":"`+at+`","clusters":[["us-east1","prod"]],"complete":true}}`,
		nil, nil, at,
	)
	kc := filepath.Join(t.TempDir(), "kubeconfig")
	if err := os.WriteFile(kc, []byte(minimalKubeconfig("https://127.0.0.1:1", "host")), 0o600); err != nil {
		t.Fatal(err)
	}

	f := &flags{
		kubeconfig:        kc,
		clusterName:       "prod",
		managementProject: "mgmt",
		clusterLocation:   "us-central1",
		scopeFile:         sd.scopePath,
		resolvedScopeFile: sd.resolvedPath,
		scopeClustersFile: sd.scopeClustersPath,
	}
	got, err := buildWatchSet(context.Background(), f, newMetrics())
	if err != nil {
		t.Fatalf("buildWatchSet: %v", err)
	}
	if len(got) != 2 {
		t.Fatalf("len(got) = %d, want 2 (direct mgmt/us-central1/prod + remote peer/us-east1/prod)", len(got))
	}
	var directTC, peerTC *targetCluster
	for i := range got {
		if got[i].Profile == directProfile {
			directTC = &got[i]
		} else {
			peerTC = &got[i]
		}
	}
	if directTC == nil || directTC.identity() != "mgmt/us-central1/prod" || !directTC.Autopilot {
		t.Fatalf("direct = %+v, want mgmt/us-central1/prod with Autopilot=true", directTC)
	}
	if peerTC == nil || peerTC.identity() != "peer/us-east1/prod" {
		t.Fatalf("peer = %+v, want peer/us-east1/prod", peerTC)
	}

	// A numeric project number in --management-project must NOT be treated as an
	// explicit project ID triple (it would fail to absorb the real project ID and
	// would stamp a number into payloads/metrics); fall back to bare-name matching.
	sdNum := newWatcherScopeDir(t)
	sdNum.writeAll(
		`{"present":true,"projects":["mgmt"]}`,
		`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","prod"]],"complete":true}}`,
		nil, nil, at,
	)
	fNum := &flags{
		kubeconfig:        kc,
		clusterName:       "prod",
		managementProject: "123456789012",
		clusterLocation:   "us-central1",
		scopeFile:         sdNum.scopePath,
		resolvedScopeFile: sdNum.resolvedPath,
		scopeClustersFile: sdNum.scopeClustersPath,
	}
	gotNum, err := buildWatchSet(context.Background(), fNum, newMetrics())
	if err != nil {
		t.Fatalf("buildWatchSet with numeric management-project: %v", err)
	}
	if len(gotNum) != 1 || gotNum[0].Profile != directProfile || gotNum[0].identity() != "mgmt/us-central1/prod" {
		t.Fatalf("gotNum = %+v, want single absorbed direct entry mgmt/us-central1/prod", gotNum)
	}
}

func TestBuildWatchSet_ScopeEmptyAtBootWithDirectDoesNotCrashloop(t *testing.T) {
	captureLog(t)
	stubGKE(t)
	stubScopeClock(t, func() time.Time { return scopeTestNow })

	sd := newWatcherScopeDir(t) // files not written yet (fresh install before first publisher run)
	kc := filepath.Join(t.TempDir(), "kubeconfig")
	if err := os.WriteFile(kc, []byte(minimalKubeconfig("https://127.0.0.1:1", "host")), 0o600); err != nil {
		t.Fatal(err)
	}

	f := &flags{
		kubeconfig:        kc,
		clusterName:       "host",
		managementProject: "mgmt",
		clusterLocation:   "us-central1",
		scopeFile:         sd.scopePath,
		resolvedScopeFile: sd.resolvedPath,
		scopeClustersFile: sd.scopeClustersPath,
	}
	got, err := buildWatchSet(context.Background(), f, newMetrics())
	if err != nil {
		t.Fatalf("buildWatchSet should watch direct while scope ConfigMaps are empty: %v", err)
	}
	if len(got) != 1 || got[0].Profile != directProfile || got[0].identity() != "mgmt/us-central1/host" {
		t.Fatalf("got = %+v, want direct mgmt/us-central1/host", got)
	}

	// Without --in-cluster or --kubeconfig, zero clusters is still an error.
	fNoDirect := &flags{
		scopeFile:         sd.scopePath,
		resolvedScopeFile: sd.resolvedPath,
		scopeClustersFile: sd.scopeClustersPath,
	}
	if _, err := buildWatchSet(context.Background(), fNoDirect, newMetrics()); err == nil {
		t.Fatal("empty scope with no direct client should return an error")
	}
}

func newScopeReloadFixture(t *testing.T, withProfilesDir bool) (*reloadFixture, *watcherScopeDir, *time.Time) {
	t.Helper()
	fx := newReloadFixture(t, "host")
	sd := newWatcherScopeDir(t)
	clock := scopeTestNow
	if !withProfilesDir {
		fx.set.f.profilesDir = ""
	}
	fx.set.f.scopeFile = sd.scopePath
	fx.set.f.resolvedScopeFile = sd.resolvedPath
	fx.set.f.scopeClustersFile = sd.scopeClustersPath
	fx.set.f.managementProject = "mgmt"
	fx.set.now = func() time.Time { return clock }
	return fx, sd, &clock
}

func runningIdentities(s *clusterSet) []string {
	var out []string
	for _, tc := range s.clusters() {
		out = append(out, tc.identity())
	}
	sort.Strings(out)
	return out
}

func TestReconcileWatchSet_ConfigMapUpdatesFailSafeAndExclusions(t *testing.T) {
	fx, sd, clock := newScopeReloadFixture(t, false)
	at := func() string { return clock.Add(-2 * time.Minute).Format(time.RFC3339) }

	// 1. Initial valid snapshot: 2 clusters in p1 and 1 in p2.
	rows := []map[string]any{
		{"id": "p1", "outcome": "ok", "confirmedAt": at()},
		{"id": "p2", "outcome": "ok", "confirmedAt": at()},
	}
	sd.writeAll(
		`{"present":true,"folders":["123"]}`,
		`{"p1":{"at":"`+at()+`","clusters":[["us-central1","a"],["us-east1","b"]],"complete":true},"p2":{"at":"`+at()+`","clusters":[["us-central1","c"]],"complete":true}}`,
		rows, nil, at(),
	)
	fx.set.reconcileWatchSet(fx.ctx)
	want1 := []string{"p1/us-central1/a", "p1/us-east1/b", "p2/us-central1/c"}
	if got := runningIdentities(fx.set); strings.Join(got, ",") != strings.Join(want1, ",") {
		t.Fatalf("after initial scope rescan = %v, want %v", got, want1)
	}

	// Unchanged rescan must not describe any already-running cluster again.
	fx.failures["p1/us-central1/a"] = errors.New("must not re-describe")
	fx.set.reconcileWatchSet(fx.ctx)
	delete(fx.failures, "p1/us-central1/a")
	if got := fx.set.count(); got != 3 {
		t.Fatalf("unchanged rescan count = %d, want 3", got)
	}

	// 2. Digest mismatch (kubelet two-ConfigMap update lag): overwrite scope-clusters
	// without updating resolved-scope. Must retain all 3 running watches and widen nothing.
	var buf bytes.Buffer
	zw := gzip.NewWriter(&buf)
	_, _ = zw.Write([]byte(`{"p1":{"at":"` + at() + `","clusters":[["us-central1","new-unverified"]],"complete":true}}`))
	_ = zw.Close()
	if err := os.WriteFile(sd.scopeClustersPath, buf.Bytes(), 0o600); err != nil {
		t.Fatal(err)
	}
	fx.set.reconcileWatchSet(fx.ctx)
	if got := runningIdentities(fx.set); strings.Join(got, ",") != strings.Join(want1, ",") {
		t.Fatalf("digest mismatch changed watch set to %v, want %v retained", got, want1)
	}

	// 3. Partial listing (complete: false, missingLocations: ["us-east1"]) adds new cluster "d"
	// in us-central1 while RETAINING "b" in missing location us-east1.
	sd.writeAll(
		`{"present":true,"folders":["123"]}`,
		`{"p1":{"at":"`+at()+`","clusters":[["us-central1","a"],["us-central1","d"]],"complete":false,"missingLocations":["us-east1"]},"p2":{"at":"`+at()+`","clusters":[["us-central1","c"]],"complete":true}}`,
		rows, nil, at(),
	)
	fx.set.reconcileWatchSet(fx.ctx)
	want3 := []string{"p1/us-central1/a", "p1/us-central1/d", "p1/us-east1/b", "p2/us-central1/c"}
	if got := runningIdentities(fx.set); strings.Join(got, ",") != strings.Join(want3, ",") {
		t.Fatalf("after partial listing = %v, want %v", got, want3)
	}

	// 4. Stale resolvedAt (advance clock past 40m bound): retain all 4, widen nothing.
	*clock = clock.Add(45 * time.Minute)
	fx.set.reconcileWatchSet(fx.ctx)
	if got := runningIdentities(fx.set); strings.Join(got, ",") != strings.Join(want3, ",") {
		t.Fatalf("stale resolvedAt changed watch set to %v, want %v retained", got, want3)
	}

	// 5. Immediate exclusion via scope.json exclude.projects while resolved-scope is STILL stale
	// (and memberHash no longer matches): p2 stops immediately, p1's 3 watches stay!
	if err := os.WriteFile(sd.scopePath, []byte(`{"present":true,"folders":["123"],"exclude":{"projects":["p2"]}}`), 0o600); err != nil {
		t.Fatal(err)
	}
	fx.set.reconcileWatchSet(fx.ctx)
	want5 := []string{"p1/us-central1/a", "p1/us-central1/d", "p1/us-east1/b"}
	if got := runningIdentities(fx.set); strings.Join(got, ",") != strings.Join(want5, ",") {
		t.Fatalf("immediate exclude.projects during stale resolved-scope = %v, want %v", got, want5)
	}
	if got := fx.clusterUpSeries(); got != 3 {
		t.Fatalf("cluster_up series after stopping p2 = %d, want 3", got)
	}

	// 6. Complete, fresh update removes "b" cleanly and snapshots its dedup cache.
	bProfile := clusterprofiles.ScopeProfileName(clusterprofiles.Identity{Project: "p1", Location: "us-east1", Cluster: "b"})
	freshRows := []map[string]any{{"id": "p1", "outcome": "ok", "confirmedAt": at()}}
	sd.writeAll(
		`{"present":true,"folders":["123"],"exclude":{"projects":["p2"]}}`,
		`{"p1":{"at":"`+at()+`","clusters":[["us-central1","a"],["us-central1","d"]],"complete":true}}`,
		freshRows, []string{"p2"}, at(),
	)
	fx.set.reconcileWatchSet(fx.ctx)
	want6 := []string{"p1/us-central1/a", "p1/us-central1/d"}
	if got := runningIdentities(fx.set); strings.Join(got, ",") != strings.Join(want6, ",") {
		t.Fatalf("after complete removal = %v, want %v", got, want6)
	}
	if _, err := os.Stat(dedupPersistPath(fx.persist, bProfile)); err != nil {
		t.Errorf("removed scope cluster %s wrote no dedup snapshot: %v", bProfile, err)
	}
}

func TestReconcileWatchSet_AtomicKubeletSymlinkSwapAndDirectAbsorption(t *testing.T) {
	fx := newReloadFixture(t, "host")
	autopilotClusters(t, "host")

	// Simulate Kubernetes ConfigMap mounts with ..data symlinks in separate dirs.
	root := t.TempDir()
	swapDir := func(sub, filename string, data []byte, gen string) string {
		mountDir := filepath.Join(root, sub)
		if err := os.MkdirAll(mountDir, 0o700); err != nil {
			t.Fatal(err)
		}
		targetDir := filepath.Join(mountDir, ".."+gen)
		if err := os.MkdirAll(targetDir, 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(targetDir, filename), data, 0o600); err != nil {
			t.Fatal(err)
		}
		tmpLink := filepath.Join(mountDir, "..data_tmp")
		_ = os.Remove(tmpLink)
		if err := os.Symlink(".."+gen, tmpLink); err != nil {
			t.Fatal(err)
		}
		if err := os.Rename(tmpLink, filepath.Join(mountDir, "..data")); err != nil {
			t.Fatal(err)
		}
		fileLink := filepath.Join(mountDir, filename)
		if _, err := os.Lstat(fileLink); errors.Is(err, os.ErrNotExist) {
			if err := os.Symlink(filepath.Join("..data", filename), fileLink); err != nil {
				t.Fatal(err)
			}
		}
		return fileLink
	}

	scopeFile := swapDir("scope", "scope.json", []byte(`{"present":true,"projects":["mgmt"]}`), "v1")
	resolvedFile := swapDir("resolved", "resolved-scope.json", []byte(""), "v1")
	clustersFile := swapDir("clusters", "scope-clusters.json.gz", []byte(""), "v1")

	fx.set.f.profilesDir = ""
	fx.set.f.scopeFile = scopeFile
	fx.set.f.resolvedScopeFile = resolvedFile
	fx.set.f.scopeClustersFile = clustersFile
	fx.set.f.managementProject = "mgmt"
	fx.set.now = func() time.Time { return scopeTestNow }

	// Boot with direct only (scope ConfigMaps empty).
	if err := fx.set.start(fx.ctx, targetCluster{Name: "host", Profile: directProfile, Client: fake.NewClientset()}); err != nil {
		t.Fatal(err)
	}
	fx.set.reconcileWatchSet(fx.ctx)
	if got := fx.profiles(); strings.Join(got, ",") != directProfile {
		t.Fatalf("with empty scope ConfigMaps running = %v, want [direct]", got)
	}

	// Atomically swap in populated resolved-scope and scope-clusters via ..data symlink.
	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)
	listing := `{"mgmt":{"at":"` + at + `","clusters":[["us-central1","host"],["us-central1","worker"]],"complete":true}}`
	var buf bytes.Buffer
	zw := gzip.NewWriter(&buf)
	_, _ = zw.Write([]byte(listing))
	_ = zw.Close()
	gz := buf.Bytes()
	sum := sha256.Sum256(gz)
	docRaw, _ := json.Marshal(map[string]any{
		"v": 1, "resolvedAt": at, "memberHash": computeTestMemberHash(t, `{"present":true,"projects":["mgmt"]}`),
		"state": "ok", "excludedProjects": []string{}, "projects": []any{},
		"clustersRef": map[string]any{"name": "pa-scope-clusters", "resolvedAt": at, "sha256": hex.EncodeToString(sum[:])},
	})
	swapDir("clusters", "scope-clusters.json.gz", gz, "v2")
	swapDir("resolved", "resolved-scope.json", docRaw, "v2")

	fx.set.reconcileWatchSet(fx.ctx)
	if got := fx.set.count(); got != 2 {
		t.Fatalf("after atomic symlink swap count = %d (%v), want 2 (direct host + scope worker)", got, runningIdentities(fx.set))
	}
	var directTC *targetCluster
	for _, tc := range fx.set.clusters() {
		if tc.Profile == directProfile {
			tc := tc
			directTC = &tc
		}
	}
	if directTC == nil || directTC.identity() != "mgmt/us-central1/host" || !directTC.Autopilot {
		t.Fatalf("direct after scope absorption = %+v, want mgmt/us-central1/host with Autopilot=true", directTC)
	}
}

func TestReconcileWatchSet_DualSourceSeamlessHermesRetirement(t *testing.T) {
	fx, sd, _ := newScopeReloadFixture(t, true)
	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)

	// Cluster exists in BOTH profiles dir and scope ConfigMaps.
	writeClusterProfile(t, fx.dir, "cluster-prod", "p1", "prod", "us-central1")
	sd.writeAll(
		`{"present":true,"projects":["p1"]}`,
		`{"p1":{"at":"`+at+`","clusters":[["us-central1","prod"]],"complete":true}}`,
		nil, nil, at,
	)

	fx.set.reconcileWatchSet(fx.ctx)
	if got := fx.profiles(); strings.Join(got, ",") != "cluster-prod" {
		t.Fatalf("initial dual-source running = %v, want [cluster-prod]", got)
	}
	// Dual-source overlap must not emit duplicate-claim discovery errors.
	if got := testutil.ToFloat64(fx.set.m.clusterDiscoveryErrors.WithLabelValues("cluster-prod")); got != 0 {
		t.Fatalf("cluster_discovery_errors_total = %v, want 0", got)
	}

	// Hermes is retired: delete the entire profiles directory while scope still lists p1/us-central1/prod.
	if err := os.RemoveAll(fx.dir); err != nil {
		t.Fatal(err)
	}
	// Must keep watching seamlessly with ZERO re-describe and ZERO interruption.
	fx.failures["p1/us-central1/prod"] = errors.New("must not re-describe retained dual-source watch")
	fx.set.reconcileWatchSet(fx.ctx)
	delete(fx.failures, "p1/us-central1/prod")
	if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/prod" {
		t.Fatalf("after Hermes profiles dir removed = %v, want [p1/us-central1/prod] retained", got)
	}
}

func TestReconcileWatchSet_ExplicitDirectTripleAbsorbsAutopilotAndIgnoresSameNamePeer(t *testing.T) {
	fx, sd, _ := newScopeReloadFixture(t, false)
	autopilotClusters(t, "prod")
	fx.set.f.clusterName = "prod"
	fx.set.f.managementProject = "mgmt"
	fx.set.f.clusterLocation = "us-central1"

	// Boot direct with explicit triple while scope ConfigMaps are empty (Autopilot unknown/false).
	if err := fx.set.start(fx.ctx, targetCluster{
		Name:      "prod",
		ProjectID: "mgmt",
		Location:  "us-central1",
		Profile:   directProfile,
		Client:    fake.NewClientset(),
	}); err != nil {
		t.Fatal(err)
	}

	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)
	sd.writeAll(
		`{"present":true,"projects":["mgmt","peer"]}`,
		`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","prod"]],"complete":true},"peer":{"at":"`+at+`","clusters":[["us-east1","prod"]],"complete":true}}`,
		nil, nil, at,
	)

	// First rescan: absorbs mgmt/us-central1/prod into direct (picking up Autopilot=true)
	// and starts peer/us-east1/prod remotely without treating the shared name as ambiguous.
	fx.set.reconcileWatchSet(fx.ctx)
	if got := fx.set.count(); got != 2 {
		t.Fatalf("count = %d (%v), want 2", got, runningIdentities(fx.set))
	}
	var directTC *targetCluster
	for _, tc := range fx.set.clusters() {
		if tc.Profile == directProfile {
			tc := tc
			directTC = &tc
		}
	}
	if directTC == nil || directTC.identity() != "mgmt/us-central1/prod" || !directTC.Autopilot {
		t.Fatalf("direct = %+v, want mgmt/us-central1/prod with Autopilot=true", directTC)
	}

	// Second rescan: neither mgmt/us-central1/prod nor peer/us-east1/prod is re-described.
	fx.failures["mgmt/us-central1/prod"] = errors.New("must not re-describe absorbed direct triple")
	fx.failures["peer/us-east1/prod"] = errors.New("must not re-describe running peer")
	fx.set.reconcileWatchSet(fx.ctx)
	delete(fx.failures, "mgmt/us-central1/prod")
	delete(fx.failures, "peer/us-east1/prod")
	if got := fx.set.count(); got != 2 {
		t.Fatalf("count after unchanged rescan = %d, want 2", got)
	}
}

// TestScopeDiscovery_HeldClusterHonouredViaBroker verifies end-to-end that a
// cluster discovered exclusively from scope ConfigMaps reaches its Kubernetes
// API through the credential broker, stays held (cluster_up=0) while the
// broker refuses /v1/k8s/ with 403 (scope.held-cluster), and automatically
// resumes watching (cluster_up=1) once the hold lifts.
func TestScopeDiscovery_HeldClusterHonouredViaBroker(t *testing.T) {
	captureLog(t)
	tokFile := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokFile, []byte("watcher-token"), 0o600); err != nil {
		t.Fatal(err)
	}

	var held atomic.Bool
	held.Store(true)
	heldObserved := make(chan struct{}, 1)
	watchOpened := make(chan struct{}, 1)
	unblockWatch := make(chan struct{})
	t.Cleanup(func() { close(unblockWatch) })

	caB64 := base64.StdEncoding.EncodeToString(testCAPEM(t))
	brokerSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.HasPrefix(r.URL.Path, "/v1/watcher/gcp/container.googleapis.com/v1/projects/p1/locations/us-central1/clusters/held-c"):
			// Broker enforces include_holds=False on metadata describe.
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"name":       "held-c",
				"location":   "us-central1",
				"endpoint":   "10.0.0.1",
				"masterAuth": map[string]any{"clusterCaCertificate": caB64},
			})
		case strings.HasPrefix(r.URL.Path, "/v1/k8s/p1/us-central1/held-c/api/v1/events"):
			if held.Load() {
				select {
				case heldObserved <- struct{}{}:
				default:
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusForbidden)
				_, _ = w.Write([]byte(`{"kind":"Status","apiVersion":"v1","status":"Failure","message":"policy rule: scope.held-cluster","reason":"Forbidden","code":403}`))
				return
			}
			w.Header().Set("Content-Type", "application/json")
			if r.URL.Query().Get("watch") == "true" {
				if r.URL.Query().Get("sendInitialEvents") == "true" {
					// Refuse watch-list so client-go uses plain list + watch cleanly.
					w.WriteHeader(http.StatusForbidden)
					_, _ = w.Write([]byte(`{"kind":"Status","apiVersion":"v1","status":"Failure","message":"sendInitialEvents is forbidden","reason":"Forbidden","code":403}`))
					return
				}
				flusher, _ := w.(http.Flusher)
				w.WriteHeader(http.StatusOK)
				if flusher != nil {
					flusher.Flush()
				}
				select {
				case watchOpened <- struct{}{}:
				default:
				}
				select {
				case <-r.Context().Done():
				case <-unblockWatch:
				}
				return
			}
			_, _ = w.Write([]byte(`{"kind":"EventList","apiVersion":"v1","metadata":{"resourceVersion":"1"},"items":[]}`))
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(brokerSrv.Close)

	saved := discovery
	t.Cleanup(func() { discovery = saved })
	discovery = clusterprofiles.Discoverer{
		Broker: &clusterprofiles.Broker{URL: brokerSrv.URL, TokenFile: tokFile},
	}
	stubScopeClock(t, func() time.Time { return scopeTestNow })
	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)
	sd := newWatcherScopeDir(t)
	sd.writeAll(
		`{"present":true,"projects":["p1"]}`,
		`{"p1":{"at":"`+at+`","clusters":[["us-central1","held-c"]],"complete":true}}`,
		nil, nil, at,
	)

	f := &flags{
		scopeFile:         sd.scopePath,
		resolvedScopeFile: sd.resolvedPath,
		scopeClustersFile: sd.scopeClustersPath,
		managementProject: "mgmt",
	}
	m := newMetrics()
	clusters, err := buildWatchSet(context.Background(), f, m)
	if err != nil {
		t.Fatalf("buildWatchSet through broker: %v", err)
	}
	if len(clusters) != 1 || clusters[0].identity() != "p1/us-central1/held-c" {
		t.Fatalf("clusters = %+v, want [p1/us-central1/held-c]", clusters)
	}

	// Run the watcher against the broker-backed client with a short forbiddenHold
	// and verify: held at 403 -> lift hold -> transitions to watching=true!
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	tc := clusters[0]
	disp := newDispatcher(&flags{mode: "per-incident", dryRun: true, dedupWindow: time.Minute},
		newFilter(newFilterConfig(nil, nil, nil, filterThresholds{})),
		mustNewDedup(t, time.Minute), nil, m)
	w := newWatcher(tc.Client, disp, tc)
	w.forbiddenHold = 10 * time.Millisecond

	watchingCh := make(chan bool, 4)
	done := make(chan error, 1)
	go func() {
		done <- w.Run(ctx, func(watching bool) { watchingCh <- watching })
	}()

	select {
	case <-heldObserved:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for broker 403 on held cluster")
	}
	select {
	case got := <-watchingCh:
		t.Fatalf("received onWatching(%v) while cluster was held at 403", got)
	default:
	}

	// Lift the hold; the scope-discovered watcher must sync and start watching.
	held.Store(false)
	select {
	case got := <-watchingCh:
		if !got {
			t.Fatal("onWatching = false after hold lifted, want true")
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for held cluster to resume watching after hold lifted")
	}
	select {
	case <-watchOpened:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for Events watch stream after hold lifted")
	}
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("watcher.Run returned error on cancel: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for watcher shutdown")
	}
}

func mustNewDedup(t *testing.T, window time.Duration) *dedupCache {
	t.Helper()
	c, err := newDedupCache(window, "")
	if err != nil {
		t.Fatal(err)
	}
	return c
}
