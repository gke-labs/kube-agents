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
	fx.set.scopeReader = clusterprofiles.NewFileScopeReader(fx.set.f.scopeFiles(func() time.Time { return clock }))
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
	fx.set.scopeReader = clusterprofiles.NewFileScopeReader(fx.set.f.scopeFiles(func() time.Time { return scopeTestNow }))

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
	logs := captureLog(t)
	tokFile := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokFile, []byte("watcher-token"), 0o600); err != nil {
		t.Fatal(err)
	}

	var held atomic.Bool
	held.Store(true)
	heldObserved := make(chan struct{}, 1)
	watchOpened := make(chan struct{}, 1)
	unblockWatch := make(chan struct{})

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
	// Registered AFTER brokerSrv.Close so LIFO cleanup unblocks open watch
	// handlers before httptest.Server.Close waits for active connections.
	t.Cleanup(func() { close(unblockWatch) })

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
	case <-time.After(30 * time.Second):
		t.Fatal("timed out waiting for broker 403 on held cluster")
	}

	// Prove the broker's 403 actually reached watcher.handleWatchError (setting
	// w.held and logging the hold with the broker's scope.held-cluster reason)
	// before lifting the hold, rather than racing ahead of client-go's response
	// handling.
	holdDeadline := time.Now().Add(30 * time.Second)
	for {
		w.stateMu.Lock()
		isHeld := w.held
		w.stateMu.Unlock()
		logText := logs.String()
		if isHeld && strings.Contains(logText, "[held-c] events forbidden, holding") && strings.Contains(logText, "scope.held-cluster") {
			break
		}
		if time.Now().After(holdDeadline) {
			t.Fatalf("timed out waiting for watcher to enter 403 hold (w.held=%v); logs:\n%s", isHeld, logText)
		}
		time.Sleep(5 * time.Millisecond)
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
	case <-time.After(30 * time.Second):
		t.Fatal("timed out waiting for held cluster to resume watching after hold lifted")
	}
	select {
	case <-watchOpened:
	case <-time.After(30 * time.Second):
		t.Fatal("timed out waiting for Events watch stream after hold lifted")
	}
	w.stateMu.Lock()
	stillHeld := w.held
	w.stateMu.Unlock()
	if stillHeld {
		t.Fatal("w.held = true after hold lifted and watch opened, want false")
	}
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("watcher.Run returned error on cancel: %v", err)
		}
	case <-time.After(30 * time.Second):
		t.Fatal("timed out waiting for watcher shutdown")
	}
}

func TestBuildWatchSet_AndReconcile_ExcludedHostNeverHijacksPeerIdentity(t *testing.T) {
	captureLog(t)
	stubGKE(t)
	stubScopeClock(t, func() time.Time { return scopeTestNow })
	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)
	kc := filepath.Join(t.TempDir(), "kubeconfig")
	if err := os.WriteFile(kc, []byte(minimalKubeconfig("https://127.0.0.1:1", "host")), 0o600); err != nil {
		t.Fatal(err)
	}

	// Host mgmt/us-central1/prod is excluded; peer peer/us-east1/prod shares the bare name "prod".
	sd := newWatcherScopeDir(t)
	sd.writeAll(
		`{"present":true,"projects":["mgmt","peer"],"exclude":{"clusters":[{"projectId":"mgmt","location":"us-central1","clusterName":"prod"}]}}`,
		`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","prod"]],"complete":true},"peer":{"at":"`+at+`","clusters":[["us-east1","prod"]],"complete":true}}`,
		nil, nil, at,
	)

	for _, tc := range []struct {
		name              string
		managementProject string
		wantDirect        bool
	}{
		// With --management-project=mgmt, peer is outside mgmt's candidate set so
		// direct stays unlabelled and peer is watched remotely (zero hijack).
		{"management project ID without location", "mgmt", true},
		// Without a project ID filter, excluded mgmt/prod + admitted peer/prod
		// are 2 bare-name candidates -> ambiguous: drop direct, watch peer once.
		{"no management project (bare name conflict with excluded host)", "", false},
		{"numeric management project (falls back to bare name)", "123456789012", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := &flags{
				kubeconfig:        kc,
				clusterName:       "prod",
				managementProject: tc.managementProject,
				scopeFile:         sd.scopePath,
				resolvedScopeFile: sd.resolvedPath,
				scopeClustersFile: sd.scopeClustersPath,
			}
			got, err := buildWatchSet(context.Background(), f, newMetrics())
			if err != nil {
				t.Fatalf("buildWatchSet: %v", err)
			}
			wantLen := 1
			if tc.wantDirect {
				wantLen = 2
			}
			if len(got) != wantLen {
				t.Fatalf("len(got) = %d (%+v), want %d", len(got), got, wantLen)
			}
			var directTC, peerTC *targetCluster
			for i := range got {
				if got[i].Profile == directProfile {
					directTC = &got[i]
				} else {
					peerTC = &got[i]
				}
			}
			if tc.wantDirect {
				if directTC == nil || directTC.ProjectID != "" || directTC.Location != "" {
					t.Fatalf("direct hijacked another cluster's identity: %+v", directTC)
				}
			} else if directTC != nil {
				t.Fatalf("ambiguous direct should have been dropped, got %+v", directTC)
			}
			if peerTC == nil || peerTC.identity() != "peer/us-east1/prod" {
				t.Fatalf("peer missing or misidentified: %+v", peerTC)
			}
		})
	}

	// R2-M1: host mgmt/us-central1/prod is NOT excluded while another cluster
	// named "prod" IS excluded -> host must be watched ONCE (never twice via
	// both unlabelled direct AND its own remote client) at boot AND on rescan.
	for _, tc := range []struct {
		name              string
		managementProject string
		scopeJSON         string
		listingJSON       string
		useProfile        bool
		degradeScope      bool
	}{
		{
			name:              "numeric management project with excluded peer",
			managementProject: "123456789012",
			scopeJSON:         `{"present":true,"projects":["mgmt","peer"],"exclude":{"clusters":[{"projectId":"peer","location":"us-east1","clusterName":"prod"}]}}`,
			listingJSON:       `{"mgmt":{"at":"` + at + `","clusters":[["us-central1","prod"]],"complete":true},"peer":{"at":"` + at + `","clusters":[["us-east1","prod"]],"complete":true}}`,
		},
		{
			name:              "no management project with excluded peer",
			managementProject: "",
			scopeJSON:         `{"present":true,"projects":["mgmt","peer"],"exclude":{"clusters":[{"projectId":"peer","location":"us-east1","clusterName":"prod"}]}}`,
			listingJSON:       `{"mgmt":{"at":"` + at + `","clusters":[["us-central1","prod"]],"complete":true},"peer":{"at":"` + at + `","clusters":[["us-east1","prod"]],"complete":true}}`,
		},
		{
			name:              "management project ID without location and second prod in mgmt excluded",
			managementProject: "mgmt",
			scopeJSON:         `{"present":true,"projects":["mgmt"],"exclude":{"clusters":[{"projectId":"mgmt","location":"us-east1","clusterName":"prod"}]}}`,
			listingJSON:       `{"mgmt":{"at":"` + at + `","clusters":[["us-central1","prod"],["us-east1","prod"]],"complete":true}}`,
		},
		{
			name:              "peer excluded via exclude.projects in listing",
			managementProject: "",
			scopeJSON:         `{"present":true,"projects":["mgmt","peer"],"exclude":{"projects":["peer"]}}`,
			listingJSON:       `{"mgmt":{"at":"` + at + `","clusters":[["us-central1","prod"]],"complete":true},"peer":{"at":"` + at + `","clusters":[["us-east1","prod"]],"complete":true}}`,
		},
		{
			name:              "peer excluded via profile on disk under degraded scope",
			managementProject: "",
			scopeJSON:         `{"present":true,"projects":["mgmt","peer"],"exclude":{"projects":["peer"]}}`,
			useProfile:        true,
			degradeScope:      true,
		},
	} {
		t.Run("no double watch/"+tc.name, func(t *testing.T) {
			sdCase := newWatcherScopeDir(t)
			profDir := ""
			if tc.useProfile {
				profDir = t.TempDir()
				writeClusterProfile(t, profDir, "cluster-host", "mgmt", "prod", "us-central1")
				writeClusterProfile(t, profDir, "cluster-peer", "peer", "prod", "us-east1")
			}
			if tc.degradeScope {
				if err := os.WriteFile(sdCase.scopePath, []byte(tc.scopeJSON), 0o600); err != nil {
					t.Fatal(err)
				}
			} else {
				sdCase.writeAll(tc.scopeJSON, tc.listingJSON, nil, nil, at)
			}

			// Boot check.
			got, err := buildWatchSet(context.Background(), &flags{
				kubeconfig:        kc,
				profilesDir:       profDir,
				clusterName:       "prod",
				managementProject: tc.managementProject,
				scopeFile:         sdCase.scopePath,
				resolvedScopeFile: sdCase.resolvedPath,
				scopeClustersFile: sdCase.scopeClustersPath,
			}, newMetrics())
			if err != nil {
				t.Fatalf("buildWatchSet: %v", err)
			}
			if len(got) != 1 || got[0].Profile == directProfile || got[0].identity() != "mgmt/us-central1/prod" {
				t.Fatalf("boot got = %+v, want single remote watch of mgmt/us-central1/prod (no direct double-watch)", got)
			}

			// Rescan check (direct running unlabelled before scope/profiles appear).
			fxR, sdR, clockR := newScopeReloadFixture(t, tc.useProfile)
			fxR.set.f.clusterName = "prod"
			fxR.set.f.managementProject = tc.managementProject
			fxR.set.f.clusterLocation = ""
			fxR.set.scopeReader = clusterprofiles.NewFileScopeReader(fxR.set.f.scopeFiles(func() time.Time { return *clockR }))
			if err := fxR.set.start(fxR.ctx, targetCluster{Name: "prod", Profile: directProfile, Client: fake.NewClientset()}); err != nil {
				t.Fatal(err)
			}
			if tc.useProfile {
				writeClusterProfile(t, fxR.dir, "cluster-host", "mgmt", "prod", "us-central1")
				writeClusterProfile(t, fxR.dir, "cluster-peer", "peer", "prod", "us-east1")
			}
			if tc.degradeScope {
				if err := os.WriteFile(sdR.scopePath, []byte(tc.scopeJSON), 0o600); err != nil {
					t.Fatal(err)
				}
			} else {
				sdR.writeAll(tc.scopeJSON, tc.listingJSON, nil, nil, at)
			}
			fxR.set.reconcileWatchSet(fxR.ctx)
			fxR.set.reconcileWatchSet(fxR.ctx)
			clusters := fxR.set.clusters()
			if len(clusters) != 1 || clusters[0].Profile == directProfile || clusters[0].identity() != "mgmt/us-central1/prod" {
				t.Fatalf("rescan clusters = %+v, want single remote watch of mgmt/us-central1/prod (no direct double-watch)", clusters)
			}
		})
	}

	// On boot with --management-project=mgmt (no location, no exclusions) when
	// mgmt has no listing yet, direct must never hijack peer/us-east1/prod.
	sdMissingMgmt := newWatcherScopeDir(t)
	sdMissingMgmt.writeAll(
		`{"present":true,"projects":["mgmt","peer"]}`,
		`{"peer":{"at":"`+at+`","clusters":[["us-east1","prod"]],"complete":true}}`,
		nil, nil, at,
	)
	gotMissingMgmt, err := buildWatchSet(context.Background(), &flags{
		kubeconfig:        kc,
		clusterName:       "prod",
		managementProject: "mgmt",
		scopeFile:         sdMissingMgmt.scopePath,
		resolvedScopeFile: sdMissingMgmt.resolvedPath,
		scopeClustersFile: sdMissingMgmt.scopeClustersPath,
	}, newMetrics())
	if err != nil {
		t.Fatalf("buildWatchSet (missing mgmt): %v", err)
	}
	if len(gotMissingMgmt) != 2 {
		t.Fatalf("gotMissingMgmt len = %d (%+v), want 2", len(gotMissingMgmt), gotMissingMgmt)
	}
	for _, tc := range gotMissingMgmt {
		if tc.Profile == directProfile && tc.ProjectID != "" {
			t.Fatalf("direct hijacked peer at boot when mgmt listing was missing: %+v", tc)
		}
	}

	// On rescan with --management-project=mgmt and no location, missing mgmt
	// listing must never let direct absorb peer/us-east1/prod.
	fx, sdRescan, _ := newScopeReloadFixture(t, false)
	fx.set.f.clusterName = "prod"
	fx.set.f.managementProject = "mgmt"
	fx.set.f.clusterLocation = ""
	if err := fx.set.start(fx.ctx, targetCluster{Name: "prod", Profile: directProfile, Client: fake.NewClientset()}); err != nil {
		t.Fatal(err)
	}
	sdRescan.writeAll(
		`{"present":true,"projects":["mgmt","peer"]}`,
		`{"peer":{"at":"`+at+`","clusters":[["us-east1","prod"]],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	if got := fx.set.count(); got != 2 {
		t.Fatalf("rescan count = %d (%v), want 2 (direct + peer)", got, runningIdentities(fx.set))
	}
	for _, tc := range fx.set.clusters() {
		if tc.Profile == directProfile && tc.ProjectID == "peer" {
			t.Fatalf("direct hijacked peer on rescan: %+v", tc)
		}
	}

	// On rescan with numeric/unset --management-project when the host cluster is
	// excluded in scope.json, ambiguous direct is dropped and peer is watched once.
	fxExRescan, sdExRescan, clockEx := newScopeReloadFixture(t, false)
	fxExRescan.set.f.clusterName = "prod"
	fxExRescan.set.f.managementProject = "123456789012"
	fxExRescan.set.f.clusterLocation = ""
	fxExRescan.set.scopeReader = clusterprofiles.NewFileScopeReader(fxExRescan.set.f.scopeFiles(func() time.Time { return *clockEx }))
	if err := fxExRescan.set.start(fxExRescan.ctx, targetCluster{Name: "prod", Profile: directProfile, Client: fake.NewClientset()}); err != nil {
		t.Fatal(err)
	}
	sdExRescan.writeAll(
		`{"present":true,"projects":["mgmt","peer"],"exclude":{"clusters":[{"projectId":"mgmt","location":"us-central1","clusterName":"prod"}]}}`,
		`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","prod"]],"complete":true},"peer":{"at":"`+at+`","clusters":[["us-east1","prod"]],"complete":true}}`,
		nil, nil, at,
	)
	fxExRescan.set.reconcileWatchSet(fxExRescan.ctx)
	exClusters := fxExRescan.set.clusters()
	if len(exClusters) != 1 || exClusters[0].Profile == directProfile || exClusters[0].identity() != "peer/us-east1/prod" {
		t.Fatalf("excluded-host rescan clusters = %+v, want single remote peer/us-east1/prod", exClusters)
	}

	// Conversely, excluding a same-named peer in ANOTHER project must not stop
	// direct from adopting the host cluster inside --management-project=mgmt.
	sdPeerExcluded := newWatcherScopeDir(t)
	sdPeerExcluded.writeAll(
		`{"present":true,"projects":["mgmt","peer"],"exclude":{"clusters":[{"projectId":"peer","location":"us-east1","clusterName":"prod"}]}}`,
		`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","prod"]],"complete":true},"peer":{"at":"`+at+`","clusters":[["us-east1","prod"]],"complete":true}}`,
		nil, nil, at,
	)
	gotHost, err := buildWatchSet(context.Background(), &flags{
		kubeconfig:        kc,
		clusterName:       "prod",
		managementProject: "mgmt",
		scopeFile:         sdPeerExcluded.scopePath,
		resolvedScopeFile: sdPeerExcluded.resolvedPath,
		scopeClustersFile: sdPeerExcluded.scopeClustersPath,
	}, newMetrics())
	if err != nil {
		t.Fatalf("buildWatchSet (peer excluded): %v", err)
	}
	if len(gotHost) != 1 || gotHost[0].Profile != directProfile || gotHost[0].identity() != "mgmt/us-central1/prod" {
		t.Fatalf("gotHost = %+v, want single direct mgmt/us-central1/prod", gotHost)
	}
}

func TestReconcileWatchSet_DeletedProfileOnlyStopsWhileScopeBackedAndFaultsRetain(t *testing.T) {
	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)

	t.Run("deleted profile-only cluster under present:false unlisted project stops immediately", func(t *testing.T) {
		fx, sd, _ := newScopeReloadFixture(t, true)
		writeClusterProfile(t, fx.dir, "cluster-unlisted", "other-proj", "x", "us-central1")
		sd.writeAll(
			`{"present":false}`,
			`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","host"]],"complete":true}}`,
			nil, nil, at,
		)
		fx.set.reconcileWatchSet(fx.ctx)
		if got := runningIdentities(fx.set); strings.Join(got, ",") != "mgmt/us-central1/host,other-proj/us-central1/x" {
			t.Fatalf("initial running = %v", got)
		}
		if err := os.RemoveAll(filepath.Join(fx.dir, "cluster-unlisted")); err != nil {
			t.Fatal(err)
		}
		fx.set.reconcileWatchSet(fx.ctx)
		if got := runningIdentities(fx.set); strings.Join(got, ",") != "mgmt/us-central1/host" {
			t.Fatalf("deleted profile-only cluster leaked under present:false: %v", got)
		}
	})

	t.Run("deleted profile-only cluster stops even when scope is degraded, while scope-backed retains", func(t *testing.T) {
		fx, sd, _ := newScopeReloadFixture(t, true)
		writeClusterProfile(t, fx.dir, "cluster-prof-only", "other-proj", "only", "us-central1")
		writeClusterProfile(t, fx.dir, "cluster-both", "p1", "both", "us-central1")
		sd.writeAll(
			`{"present":true,"projects":["p1"]}`,
			`{"p1":{"at":"`+at+`","clusters":[["us-central1","both"]],"complete":true}}`,
			nil, nil, at,
		)
		fx.set.reconcileWatchSet(fx.ctx)
		// Rule 2: profile-only cluster outside scope stays running while its profile exists on disk.
		if got := runningIdentities(fx.set); strings.Join(got, ",") != "other-proj/us-central1/only,p1/us-central1/both" {
			t.Fatalf("profile-only cluster outside scope was wrongly dropped while profile existed: %v", got)
		}

		// Degrade scope (delete resolved-scope.json) AND delete BOTH profile directories.
		if err := os.Remove(sd.resolvedPath); err != nil {
			t.Fatal(err)
		}
		if err := os.RemoveAll(filepath.Join(fx.dir, "cluster-prof-only")); err != nil {
			t.Fatal(err)
		}
		if err := os.RemoveAll(filepath.Join(fx.dir, "cluster-both")); err != nil {
			t.Fatal(err)
		}
		fx.set.reconcileWatchSet(fx.ctx)
		// Profile-only cluster must stop; scope-backed dual-source cluster must be retained!
		if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/both" {
			t.Fatalf("after deleting profiles under degraded scope = %v, want only [p1/us-central1/both]", got)
		}
	})

	t.Run("corrupt config.yaml inside existing profile directory retains watch", func(t *testing.T) {
		fx, sd, _ := newScopeReloadFixture(t, true)
		writeClusterProfile(t, fx.dir, "cluster-prof", "other-proj", "c", "us-central1")
		sd.writeAll(
			`{"present":true,"projects":["p1"]}`,
			`{"p1":{"at":"`+at+`","clusters":[["us-central1","s"]],"complete":true}}`,
			nil, nil, at,
		)
		fx.set.reconcileWatchSet(fx.ctx)
		if err := os.WriteFile(filepath.Join(fx.dir, "cluster-prof", "config.yaml"), []byte(":::not yaml"), 0o600); err != nil {
			t.Fatal(err)
		}
		fx.set.reconcileWatchSet(fx.ctx)
		if got := runningIdentities(fx.set); strings.Join(got, ",") != "other-proj/us-central1/c,p1/us-central1/s" {
			t.Fatalf("corrupt config.yaml stopped running profile watch: %v", got)
		}
	})

	t.Run("whole profiles directory deleted retires out-of-scope profile cluster", func(t *testing.T) {
		fx, sd, _ := newScopeReloadFixture(t, true)
		writeClusterProfile(t, fx.dir, "cluster-old", "other-proj", "old", "us-central1")
		sd.writeAll(
			`{"present":true,"projects":["p1"]}`,
			`{"p1":{"at":"`+at+`","clusters":[["us-central1","s"]],"complete":true}}`,
			nil, nil, at,
		)
		fx.set.reconcileWatchSet(fx.ctx)
		if err := os.RemoveAll(fx.dir); err != nil {
			t.Fatal(err)
		}
		fx.set.reconcileWatchSet(fx.ctx)
		if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/s" {
			t.Fatalf("out-of-scope profile not retired after profiles dir removal: %v", got)
		}
	})

	t.Run("unreadable profiles directory retains running profile watches", func(t *testing.T) {
		if os.Geteuid() == 0 {
			t.Skip("running as root bypasses chmod 0000")
		}
		// Nested under a dedicated parent directory so we can test both
		// unreadable profilesDir (ReadIdentities EACCES) and unreadable parent
		// (os.Stat(profilesDir) EACCES -> profilesDirPresent=false, profilesDirOK=false).
		parent := filepath.Join(t.TempDir(), "parent")
		nestedDir := filepath.Join(parent, "profiles")
		if err := os.MkdirAll(nestedDir, 0o700); err != nil {
			t.Fatal(err)
		}
		fx, sd, _ := newScopeReloadFixture(t, true)
		fx.dir = nestedDir
		fx.set.f.profilesDir = nestedDir
		writeClusterProfile(t, fx.dir, "cluster-keep", "other-proj", "keep", "us-central1")
		sd.writeAll(
			`{"present":true,"projects":["p1"]}`,
			`{"p1":{"at":"`+at+`","clusters":[["us-central1","s"]],"complete":true}}`,
			nil, nil, at,
		)
		fx.set.reconcileWatchSet(fx.ctx)
		if err := os.Chmod(fx.dir, 0o000); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() {
			_ = os.Chmod(parent, 0o700)
			_ = os.Chmod(fx.dir, 0o700)
		})
		fx.set.reconcileWatchSet(fx.ctx)
		if got := runningIdentities(fx.set); strings.Join(got, ",") != "other-proj/us-central1/keep,p1/us-central1/s" {
			t.Fatalf("unreadable profiles dir dropped profile watch: %v", got)
		}
		if err := os.Chmod(fx.dir, 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.Chmod(parent, 0o000); err != nil {
			t.Fatal(err)
		}
		fx.set.reconcileWatchSet(fx.ctx)
		if got := runningIdentities(fx.set); strings.Join(got, ",") != "other-proj/us-central1/keep,p1/us-central1/s" {
			t.Fatalf("unreadable profiles parent dir (os.Stat EACCES) dropped profile watch: %v", got)
		}
	})
}

func TestReconcileWatchSet_Rule1ExclusionOverridesProfileOnDiskAndReverts(t *testing.T) {
	fx, sd, _ := newScopeReloadFixture(t, true)
	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)
	writeClusterProfile(t, fx.dir, "cluster-a", "p1", "a", "us-central1")
	sd.writeAll(
		`{"present":true,"projects":["p1"]}`,
		`{"p1":{"at":"`+at+`","clusters":[["us-central1","a"]],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/a" {
		t.Fatalf("initial = %v, want [p1/us-central1/a]", got)
	}

	// Exclude p1/us-central1/a while its profile stays on disk -> Rule 1 stops it.
	sd.writeAll(
		`{"present":true,"projects":["p1"],"exclude":{"clusters":[{"projectId":"p1","location":"us-central1","clusterName":"a"}]}}`,
		`{"p1":{"at":"`+at+`","clusters":[["us-central1","a"]],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	if got := fx.set.count(); got != 0 {
		t.Fatalf("Rule 1 did not stop excluded cluster with profile on disk: %v", runningIdentities(fx.set))
	}
	// Next rescan with profile still on disk must NOT re-start it.
	fx.set.reconcileWatchSet(fx.ctx)
	if got := fx.set.count(); got != 0 {
		t.Fatalf("profile rescan re-started excluded cluster: %v", runningIdentities(fx.set))
	}

	// Revert exclusion -> cluster resumes watching.
	sd.writeAll(
		`{"present":true,"projects":["p1"]}`,
		`{"p1":{"at":"`+at+`","clusters":[["us-central1","a"]],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/a" {
		t.Fatalf("after reverting exclusion = %v, want [p1/us-central1/a]", got)
	}
}

func TestReconcileWatchSet_ScopeStartedProfileRetentionAndNoFalseDuplicates(t *testing.T) {
	fx, sd, _ := newScopeReloadFixture(t, true)
	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)

	// Start direct + scope-discovered host and remote cluster (no profiles yet).
	if err := fx.set.start(fx.ctx, targetCluster{Name: "host", Profile: directProfile, Client: fake.NewClientset()}); err != nil {
		t.Fatal(err)
	}
	sd.writeAll(
		`{"present":true,"projects":["mgmt","p1"]}`,
		`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","host"]],"complete":true},"p1":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	if got := fx.set.count(); got != 2 {
		t.Fatalf("initial scope count = %d (%v), want 2", got, runningIdentities(fx.set))
	}

	// Later, Hermes writes profiles for BOTH host (absorbed by scope-) and c1 (running under scope-).
	writeClusterProfile(t, fx.dir, "cluster-host", "mgmt", "host", "us-central1")
	writeClusterProfile(t, fx.dir, "cluster-c1", "p1", "c1", "us-central1")
	fx.set.reconcileWatchSet(fx.ctx)
	if got := testutil.ToFloat64(fx.set.m.clusterDiscoveryErrors.WithLabelValues("cluster-host")); got != 0 {
		t.Fatalf("false duplicate discovery error on scope-absorbed direct profile: %v", got)
	}
	if got := testutil.ToFloat64(fx.set.m.clusterDiscoveryErrors.WithLabelValues("cluster-c1")); got != 0 {
		t.Fatalf("false duplicate discovery error on scope-started cluster profile: %v", got)
	}

	// Now c1 leaves scope while cluster-c1 profile still exists on disk -> kept
	// seamlessly on its existing scope- run by profileByID (no stop/restart).
	scopeC1Key := clusterprofiles.ScopeProfileName(clusterprofiles.Identity{Project: "p1", Location: "us-central1", Cluster: "c1"})
	fx.set.mu.Lock()
	origC1Run := fx.set.running[scopeC1Key]
	fx.set.mu.Unlock()
	if origC1Run == nil {
		t.Fatalf("expected c1 running under %q", scopeC1Key)
	}
	sd.writeAll(
		`{"present":true,"projects":["mgmt","p1"]}`,
		`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","host"]],"complete":true},"p1":{"at":"`+at+`","clusters":[],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	if got := runningIdentities(fx.set); strings.Join(got, ",") != "mgmt/us-central1/host,p1/us-central1/c1" {
		t.Fatalf("scope-started cluster backed by active profile was wrongly stopped: %v", got)
	}
	fx.set.mu.Lock()
	afterC1Run := fx.set.running[scopeC1Key]
	fx.set.mu.Unlock()
	if afterC1Run != origC1Run {
		t.Fatalf("scope-started cluster %q was stopped/restarted instead of retained via profileByID", scopeC1Key)
	}
}

func TestReconcileWatchSet_ExplicitDirectStandardDoesNotRestart(t *testing.T) {
	fx, sd, _ := newScopeReloadFixture(t, false)
	fx.set.f.clusterName = "prod"
	fx.set.f.managementProject = "mgmt"
	fx.set.f.clusterLocation = "us-central1"

	if err := fx.set.start(fx.ctx, targetCluster{
		Name:      "prod",
		ProjectID: "mgmt",
		Location:  "us-central1",
		Profile:   directProfile,
		Client:    fake.NewClientset(),
	}); err != nil {
		t.Fatal(err)
	}
	fx.set.mu.Lock()
	origRun := fx.set.running[directProfile]
	fx.set.mu.Unlock()

	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)
	sd.writeAll(
		`{"present":true,"projects":["mgmt"]}`,
		`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","prod"]],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)

	fx.set.mu.Lock()
	afterRun := fx.set.running[directProfile]
	fx.set.mu.Unlock()
	if afterRun != origRun {
		t.Fatal("Standard explicit direct cluster was needlessly restarted when Autopilot bit already matched")
	}
}

func TestReconcileWatchSet_TransientDescribeRetryAndBrokerFatalRetention(t *testing.T) {
	fx, sd, _ := newScopeReloadFixture(t, false)
	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)
	sd.writeAll(
		`{"present":true,"projects":["p1"]}`,
		`{"p1":{"at":"`+at+`","clusters":[["us-central1","flaky"]],"complete":true}}`,
		nil, nil, at,
	)
	// Tick 1: transient 429 on GKE describe -> skipped.
	fx.failures["p1/us-central1/flaky"] = errors.New("googleapi: Error 429: rate limit")
	fx.set.reconcileWatchSet(fx.ctx)
	if got := fx.set.count(); got != 0 {
		t.Fatalf("after 429 describe count = %d, want 0", got)
	}
	// Tick 2: 429 clears -> started.
	delete(fx.failures, "p1/us-central1/flaky")
	fx.set.reconcileWatchSet(fx.ctx)
	if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/flaky" {
		t.Fatalf("after 429 cleared = %v, want [p1/us-central1/flaky]", got)
	}

	// Tick 3: new cluster arrives while broker answers 503 RELAY_CREDENTIAL_UNAVAILABLE ->
	// rescan logs error and RETAINS running watch for flaky.
	tokFile := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokFile, []byte("tok"), 0o600); err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`{"error":"no cred","code":"RELAY_CREDENTIAL_UNAVAILABLE"}`))
	}))
	t.Cleanup(srv.Close)
	saved := discovery
	discovery = clusterprofiles.Discoverer{Broker: &clusterprofiles.Broker{URL: srv.URL, TokenFile: tokFile}}
	t.Cleanup(func() { discovery = saved })

	sd.writeAll(
		`{"present":true,"projects":["p1"]}`,
		`{"p1":{"at":"`+at+`","clusters":[["us-central1","flaky"],["us-central1","second"]],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/flaky" {
		t.Fatalf("broker fatal error during scope rescan dropped running watch: %v", got)
	}
}

func TestScopeDiscovery_DedupSnapshotSeedsFromLegacyProfileOnHermesRetirement(t *testing.T) {
	for _, tc := range []struct {
		name string
		id   clusterprofiles.Identity
	}{
		{"short name", clusterprofiles.Identity{Project: "p1", Location: "us-central1", Cluster: "prod"}},
		{"long >63-char name", clusterprofiles.Identity{
			Project:  "very-long-domain-project-name-0123456789",
			Location: "northamerica-northeast1-a",
			Cluster:  "production-workload-cluster-alpha",
		}},
	} {
		t.Run("cluster->scope missing primary/"+tc.name, func(t *testing.T) {
			fx := newReloadFixture(t, "host")
			legacyProfile := clusterprofiles.LegacyProfileName(tc.id)
			scopeProfile := clusterprofiles.ScopeProfileName(tc.id)

			legacyCache, err := newDedupCache(5*time.Minute, dedupPersistPath(fx.persist, legacyProfile))
			if err != nil {
				t.Fatal(err)
			}
			key := EventKey{UID: "pod-uid-1", Reason: "BackOff"}
			now := time.Now()
			if res := legacyCache.Observe(key, "Back-off restarting failed container", now); res.Kind != dedupNewIncident {
				t.Fatalf("expected new incident, got %+v", res)
			}
			if err := legacyCache.Snapshot(); err != nil {
				t.Fatal(err)
			}

			if err := fx.set.start(fx.ctx, targetCluster{
				Name:      tc.id.Cluster,
				ProjectID: tc.id.Project,
				Location:  tc.id.Location,
				Profile:   scopeProfile,
				FromScope: true,
				Client:    fake.NewClientset(),
			}); err != nil {
				t.Fatal(err)
			}
			fx.set.mu.Lock()
			run := fx.set.running[scopeProfile]
			fx.set.mu.Unlock()
			if res := run.cache.Observe(key, "Back-off restarting failed container", now.Add(time.Second)); res.Kind != dedupDuplicate {
				t.Fatalf("active incident was NOT deduplicated after Hermes retirement restart: %+v", res)
			}
			fx.set.stop(scopeProfile)
			if _, err := os.Stat(dedupPersistPath(fx.persist, scopeProfile)); err != nil {
				t.Fatalf("expected new scope snapshot %s on stop: %v", dedupPersistPath(fx.persist, scopeProfile), err)
			}
		})
	}

	// R2-M2: bidirectional newest-wins (scope->cluster when scope saw the
	// cluster first, then cluster->scope over an older scope-* snapshot).
	t.Run("bidirectional newest-wins across restarts", func(t *testing.T) {
		fx, sd, _ := newScopeReloadFixture(t, true)
		_ = sd
		id := clusterprofiles.Identity{Project: "p1", Location: "us-central1", Cluster: "prod"}
		legacyProfile := clusterprofiles.LegacyProfileName(id)
		scopeProfile := clusterprofiles.ScopeProfileName(id)
		legacyPath := dedupPersistPath(fx.persist, legacyProfile)
		scopePath := dedupPersistPath(fx.persist, scopeProfile)

		now := time.Now()
		k1 := EventKey{UID: "pod-from-scope", Reason: "BackOff"}
		k2 := EventKey{UID: "pod-from-profile", Reason: "OOMKilled"}
		k3 := EventKey{UID: "pod-from-newer-scope", Reason: "FailedMount"}

		// Step 1: scope-* runs first and snapshots k1 at t1.
		scopeCache, err := newDedupCache(5*time.Minute, scopePath)
		if err != nil {
			t.Fatal(err)
		}
		scopeCache.Observe(k1, "msg1", now)
		if err := scopeCache.Snapshot(); err != nil {
			t.Fatal(err)
		}
		t1 := now.Add(-2 * time.Minute)
		if err := os.Chtimes(scopePath, t1, t1); err != nil {
			t.Fatal(err)
		}

		// Restart under cluster-* (legacyPath absent) -> seeds from scope-* (k1 deduped).
		if err := fx.set.start(fx.ctx, targetCluster{
			Name: id.Cluster, ProjectID: id.Project, Location: id.Location,
			Profile: legacyProfile, Client: fake.NewClientset(),
		}); err != nil {
			t.Fatal(err)
		}
		fx.set.mu.Lock()
		profRun := fx.set.running[legacyProfile]
		fx.set.mu.Unlock()
		if res := profRun.cache.Observe(k1, "msg1", now.Add(time.Second)); res.Kind != dedupDuplicate {
			t.Fatalf("scope->cluster restart lost k1: %+v", res)
		}
		// Record k2 while running as cluster-* and snapshot at t2 > t1.
		profRun.cache.Observe(k2, "msg2", now.Add(2*time.Second))
		fx.set.stop(legacyProfile)
		t2 := now.Add(-1 * time.Minute)
		if err := os.Chtimes(legacyPath, t2, t2); err != nil {
			t.Fatal(err)
		}

		// Step 2: Hermes retired -> restart as scope-* while older scopePath (t1) still exists.
		// Newer legacyPath (t2 > t1) must win so k2 is deduplicated!
		if err := fx.set.start(fx.ctx, targetCluster{
			Name: id.Cluster, ProjectID: id.Project, Location: id.Location,
			Profile: scopeProfile, FromScope: true, Client: fake.NewClientset(),
		}); err != nil {
			t.Fatal(err)
		}
		fx.set.mu.Lock()
		scopeRun := fx.set.running[scopeProfile]
		fx.set.mu.Unlock()
		if res := scopeRun.cache.Observe(k2, "msg2", now.Add(3*time.Second)); res.Kind != dedupDuplicate {
			t.Fatalf("cluster->scope restart ignored newer legacy snapshot (lost k2): %+v", res)
		}
		scopeRun.cache.Observe(k3, "msg3", now.Add(4*time.Second))
		fx.set.stop(scopeProfile)
		t3 := now
		if err := os.Chtimes(scopePath, t3, t3); err != nil {
			t.Fatal(err)
		}

		// Step 3: primary scopePath (t3) is newer than legacyPath (t2) -> loads primary (has k3).
		reloaded, err := newDedupCacheWithPeer(5*time.Minute, scopePath, legacyPath)
		if err != nil {
			t.Fatal(err)
		}
		if res := reloaded.Observe(k3, "msg3", now.Add(5*time.Second)); res.Kind != dedupDuplicate {
			t.Fatalf("newer primary scope snapshot was overridden by older peer (lost k3): %+v", res)
		}
	})

	// Corrupt newer primary must NOT fall back to an older peer snapshot; corrupt
	// peer when primary is missing must NOT log "seeded".
	t.Run("corrupt primary does not revert to older peer; corrupt peer does not log seeded", func(t *testing.T) {
		captureLog(t)
		dir := t.TempDir()
		primaryPath := filepath.Join(dir, "dedup.scope-a.json")
		peerPath := filepath.Join(dir, "dedup.cluster-a.json")

		now := time.Now()
		kOld := EventKey{UID: "old-uid", Reason: "BackOff"}
		peerCache, err := newDedupCache(5*time.Minute, peerPath)
		if err != nil {
			t.Fatal(err)
		}
		peerCache.Observe(kOld, "old", now)
		if err := peerCache.Snapshot(); err != nil {
			t.Fatal(err)
		}
		tOld := now.Add(-2 * time.Minute)
		if err := os.Chtimes(peerPath, tOld, tOld); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(primaryPath, []byte("{corrupt json"), 0o600); err != nil {
			t.Fatal(err)
		}
		tNew := now.Add(-1 * time.Minute)
		if err := os.Chtimes(primaryPath, tNew, tNew); err != nil {
			t.Fatal(err)
		}

		c, err := newDedupCacheWithPeer(5*time.Minute, primaryPath, peerPath)
		if err != nil {
			t.Fatal(err)
		}
		if res := c.Observe(kOld, "old", now.Add(time.Second)); res.Kind != dedupNewIncident {
			t.Fatalf("corrupt newer primary fell back to older peer snapshot: %+v", res)
		}

		// Now missing primary + corrupt peer -> starts fresh and must NOT log "seeded".
		peerLogs := captureLog(t)
		missingPrimary := filepath.Join(dir, "dedup.missing.json")
		corruptPeer := filepath.Join(dir, "dedup.corrupt-peer.json")
		if err := os.WriteFile(corruptPeer, []byte("{bad"), 0o600); err != nil {
			t.Fatal(err)
		}
		c2, err := newDedupCacheWithPeer(5*time.Minute, missingPrimary, corruptPeer)
		if err != nil {
			t.Fatal(err)
		}
		if c2.Len() != 0 {
			t.Fatalf("c2.Len() = %d, want 0", c2.Len())
		}
		if strings.Contains(peerLogs.String(), "seeded") {
			t.Fatalf("corrupt peer snapshot logged misleading 'seeded' message: %s", peerLogs.String())
		}
	})
}

func TestReconcileWatchSet_ScopeBackedBootAndRescanRefresh(t *testing.T) {
	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)

	t.Run("boot sets ScopeBacked on dual-source profile so later degraded+delete retains", func(t *testing.T) {
		captureLog(t)
		stubGKE(t)
		stubScopeClock(t, func() time.Time { return scopeTestNow })
		dir := t.TempDir()
		writeClusterProfile(t, dir, "cluster-boot-both", "p1", "c1", "us-central1")
		sd := newWatcherScopeDir(t)
		sd.writeAll(
			`{"present":true,"projects":["p1"]}`,
			`{"p1":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true}}`,
			nil, nil, at,
		)
		f := &flags{
			profilesDir:       dir,
			scopeFile:         sd.scopePath,
			resolvedScopeFile: sd.resolvedPath,
			scopeClustersFile: sd.scopeClustersPath,
		}
		got, err := buildWatchSet(context.Background(), f, newMetrics())
		if err != nil {
			t.Fatalf("buildWatchSet: %v", err)
		}
		if len(got) != 1 || !got[0].ScopeBacked {
			t.Fatalf("boot dual-source cluster ScopeBacked = %+v, want true", got)
		}

		// Start it in a clusterSet, degrade scope AND delete its profile dir -> MUST retain.
		fx := newReloadFixture(t, "host")
		fx.dir = dir
		fx.set.f.profilesDir = dir
		fx.set.f.scopeFile = sd.scopePath
		fx.set.f.resolvedScopeFile = sd.resolvedPath
		fx.set.f.scopeClustersFile = sd.scopeClustersPath
		fx.set.scopeReader = clusterprofiles.NewFileScopeReader(fx.set.f.scopeFiles(func() time.Time { return scopeTestNow }))
		got[0].Client = fake.NewClientset()
		if err := fx.set.start(fx.ctx, got[0]); err != nil {
			t.Fatal(err)
		}
		if err := os.Remove(sd.resolvedPath); err != nil {
			t.Fatal(err)
		}
		if err := os.RemoveAll(filepath.Join(dir, "cluster-boot-both")); err != nil {
			t.Fatal(err)
		}
		fx.set.reconcileWatchSet(fx.ctx)
		if runs := runningIdentities(fx.set); strings.Join(runs, ",") != "p1/us-central1/c1" {
			t.Fatalf("boot ScopeBacked cluster dropped on degraded+delete: %v", runs)
		}
	})

	t.Run("rescan flips ScopeBacked false->true when scope starts listing it, and true->false when it leaves scope", func(t *testing.T) {
		fx, sd, _ := newScopeReloadFixture(t, true)
		writeClusterProfile(t, fx.dir, "cluster-a", "p1", "a", "us-central1")
		writeClusterProfile(t, fx.dir, "cluster-b", "p1", "b", "us-central1")
		// Tick 1: scope degraded -> both start with ScopeBacked=false.
		if err := os.WriteFile(sd.scopePath, []byte(`{"present":true,"projects":["p1"]}`), 0o600); err != nil {
			t.Fatal(err)
		}
		fx.set.reconcileWatchSet(fx.ctx)
		// Tick 2: scope becomes usable listing both a and b -> both flip ScopeBacked=true.
		sd.writeAll(
			`{"present":true,"projects":["p1"]}`,
			`{"p1":{"at":"`+at+`","clusters":[["us-central1","a"],["us-central1","b"]],"complete":true}}`,
			nil, nil, at,
		)
		fx.set.reconcileWatchSet(fx.ctx)
		// Tick 3: b leaves scope (complete listing has only a) while cluster-b stays on disk ->
		// b flips ScopeBacked=false while staying watched via profile.
		sd.writeAll(
			`{"present":true,"projects":["p1"]}`,
			`{"p1":{"at":"`+at+`","clusters":[["us-central1","a"]],"complete":true}}`,
			nil, nil, at,
		)
		fx.set.reconcileWatchSet(fx.ctx)
		if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/a,p1/us-central1/b" {
			t.Fatalf("tick 3 running = %v", got)
		}
		// Tick 4: scope degrades AND both profile dirs are deleted -> a (ScopeBacked=true)
		// retains, b (ScopeBacked=false) stops immediately.
		if err := os.Remove(sd.resolvedPath); err != nil {
			t.Fatal(err)
		}
		if err := os.RemoveAll(filepath.Join(fx.dir, "cluster-a")); err != nil {
			t.Fatal(err)
		}
		if err := os.RemoveAll(filepath.Join(fx.dir, "cluster-b")); err != nil {
			t.Fatal(err)
		}
		fx.set.reconcileWatchSet(fx.ctx)
		if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/a" {
			t.Fatalf("after ScopeBacked refresh + degrade/delete = %v, want only [p1/us-central1/a]", got)
		}
	})
}

func TestReconcileWatchSet_UnreadableProfilesDirRetainsScopeStartedCluster(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("running as root bypasses chmod 0000")
	}
	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)
	parent := filepath.Join(t.TempDir(), "parent")
	nestedDir := filepath.Join(parent, "profiles")
	if err := os.MkdirAll(nestedDir, 0o700); err != nil {
		t.Fatal(err)
	}
	fx, sd, _ := newScopeReloadFixture(t, true)
	fx.dir = nestedDir
	fx.set.f.profilesDir = nestedDir

	// Start p1/us-central1/c1 from scope ConfigMaps (scope-* profile key).
	sd.writeAll(
		`{"present":true,"projects":["p1"]}`,
		`{"p1":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/c1" {
		t.Fatalf("initial = %v", got)
	}

	// Remove c1 from scope AND make --profiles-dir unreadable (EACCES) -> Rule 3 MUST retain.
	sd.writeAll(
		`{"present":true,"projects":["p1"]}`,
		`{"p1":{"at":"`+at+`","clusters":[],"complete":true}}`,
		nil, nil, at,
	)
	if err := os.Chmod(fx.dir, 0o000); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		_ = os.Chmod(parent, 0o700)
		_ = os.Chmod(fx.dir, 0o700)
	})
	fx.set.reconcileWatchSet(fx.ctx)
	if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/c1" {
		t.Fatalf("unreadable profiles dir stopped scope-started cluster: %v", got)
	}

	// Restore readable empty --profiles-dir -> c1 now drops cleanly.
	if err := os.Chmod(fx.dir, 0o700); err != nil {
		t.Fatal(err)
	}
	fx.set.reconcileWatchSet(fx.ctx)
	if got := fx.set.count(); got != 0 {
		t.Fatalf("after profiles dir readable again count = %d (%v), want 0", got, runningIdentities(fx.set))
	}
}

func TestReconcileWatchSet_RepointedProfileToExcludedIdentityStopsOldWatch(t *testing.T) {
	fx, sd, _ := newScopeReloadFixture(t, true)
	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)
	writeClusterProfile(t, fx.dir, "cluster-a", "p1", "a", "us-central1")
	sd.writeAll(
		`{"present":true,"projects":["p1","p2"],"exclude":{"clusters":[{"projectId":"p2","location":"us-central1","clusterName":"b"}]}}`,
		`{"p1":{"at":"`+at+`","clusters":[["us-central1","a"]],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/a" {
		t.Fatalf("initial = %v", got)
	}

	// Repoint cluster-a on disk to excluded p2/us-central1/b, while p1/a also leaves scope.
	writeClusterProfile(t, fx.dir, "cluster-a", "p2", "b", "us-central1")
	sd.writeAll(
		`{"present":true,"projects":["p1","p2"],"exclude":{"clusters":[{"projectId":"p2","location":"us-central1","clusterName":"b"}]}}`,
		`{"p1":{"at":"`+at+`","clusters":[],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	if got := fx.set.count(); got != 0 {
		t.Fatalf("repointed profile to excluded identity left watch running: %v", runningIdentities(fx.set))
	}
}

func TestScopeDiscovery_MalformedGlobMetricAndLogOnce(t *testing.T) {
	captureLog(t)
	stubGKE(t)
	stubScopeClock(t, func() time.Time { return scopeTestNow })
	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)

	// Boot check: malformed glob refuses non-management clusters and counts
	// them in cluster_discovery_errors_total without counting excluded/mgmt clusters.
	dir := t.TempDir()
	writeClusterProfile(t, dir, "cluster-keep-prof", "keep-prof", "cp", "us-central1")
	writeClusterProfile(t, dir, "cluster-drop-prof", "drop-me", "dp", "us-central1")
	sd := newWatcherScopeDir(t)
	sd.writeAll(
		`{"present":true,"projects":["mgmt","keep-prof","keep-scope","drop-me"],"exclude":{"projects":["bad-[z-a]","drop-*"]}}`,
		`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","host"]],"complete":true},"keep-prof":{"at":"`+at+`","clusters":[["us-central1","cp"]],"complete":true},"keep-scope":{"at":"`+at+`","clusters":[["us-central1","cs"]],"complete":true},"drop-me":{"at":"`+at+`","clusters":[["us-central1","dp"]],"complete":true}}`,
		nil, nil, at,
	)
	m := newMetrics()
	got, err := buildWatchSet(context.Background(), &flags{
		profilesDir:       dir,
		managementProject: "mgmt",
		scopeFile:         sd.scopePath,
		resolvedScopeFile: sd.resolvedPath,
		scopeClustersFile: sd.scopeClustersPath,
	}, m)
	if err != nil {
		t.Fatalf("buildWatchSet: %v", err)
	}
	if len(got) != 1 || got[0].identity() != "mgmt/us-central1/host" {
		t.Fatalf("boot clusters = %+v, want only mgmt/us-central1/host", got)
	}
	scopeKeepKey := clusterprofiles.ScopeProfileName(clusterprofiles.Identity{Project: "keep-scope", Location: "us-central1", Cluster: "cs"})
	if v := testutil.ToFloat64(m.clusterDiscoveryErrors.WithLabelValues("cluster-keep-prof")); v != 1 {
		t.Fatalf("boot clusterDiscoveryErrors{cluster-keep-prof} = %v, want 1", v)
	}
	if v := testutil.ToFloat64(m.clusterDiscoveryErrors.WithLabelValues(scopeKeepKey)); v != 1 {
		t.Fatalf("boot clusterDiscoveryErrors{%s} = %v, want 1", scopeKeepKey, v)
	}
	if v := testutil.ToFloat64(m.clusterDiscoveryErrors.WithLabelValues("cluster-drop-prof")); v != 0 {
		t.Fatalf("validly excluded cluster-drop-prof should not count as discovery error: %v", v)
	}

	// Rescan check: 3 rescans on the same malformed glob log the warning ONCE,
	// increment cluster_discovery_errors_total, and re-log once after fix + relapse.
	fx, sdR, _ := newScopeReloadFixture(t, true)
	fx.set.f.managementProject = "mgmt"
	writeClusterProfile(t, fx.dir, "cluster-keep-prof", "keep-prof", "cp", "us-central1")
	sdR.writeAll(
		`{"present":true,"projects":["mgmt","keep-prof","keep-scope"],"exclude":{"projects":["bad-[z-a]"]}}`,
		`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","host"]],"complete":true},"keep-scope":{"at":"`+at+`","clusters":[["us-central1","cs"]],"complete":true}}`,
		nil, nil, at,
	)
	rescanLogs := captureLog(t)
	fx.set.reconcileWatchSet(fx.ctx)
	fx.set.reconcileWatchSet(fx.ctx)
	fx.set.reconcileWatchSet(fx.ctx)
	if n := strings.Count(rescanLogs.String(), "malformed exclude.projects glob"); n != 1 {
		t.Fatalf("3 rescans emitted malformed glob warning %d times, want 1:\n%s", n, rescanLogs.String())
	}
	if v := testutil.ToFloat64(fx.set.m.clusterDiscoveryErrors.WithLabelValues("cluster-keep-prof")); v != 3 {
		t.Fatalf("rescan clusterDiscoveryErrors{cluster-keep-prof} = %v, want 3", v)
	}
	if v := testutil.ToFloat64(fx.set.m.clusterDiscoveryErrors.WithLabelValues(scopeKeepKey)); v != 3 {
		t.Fatalf("rescan clusterDiscoveryErrors{%s} = %v, want 3", scopeKeepKey, v)
	}
	// Fix glob, then re-introduce a bad glob -> logs once again.
	sdR.writeAll(
		`{"present":true,"projects":["mgmt","keep-prof","keep-scope"]}`,
		`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","host"]],"complete":true},"keep-scope":{"at":"`+at+`","clusters":[["us-central1","cs"]],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	sdR.writeAll(
		`{"present":true,"projects":["mgmt","keep-prof","keep-scope"],"exclude":{"projects":["bad-[z-a]"]}}`,
		`{"mgmt":{"at":"`+at+`","clusters":[["us-central1","host"]],"complete":true},"keep-scope":{"at":"`+at+`","clusters":[["us-central1","cs"]],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	if n := strings.Count(rescanLogs.String(), "malformed exclude.projects glob"); n != 2 {
		t.Fatalf("after fix + relapse, malformed glob warning count = %d, want 2", n)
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

type fakeScopeReader struct {
	snap  clusterprofiles.ScopeSnapshot
	calls int
	ctxs  []context.Context
}

func (r *fakeScopeReader) Read(ctx context.Context) clusterprofiles.ScopeSnapshot {
	r.calls++
	r.ctxs = append(r.ctxs, ctx)
	return r.snap
}

func TestScopeDiscovery_FakeInMemoryScopeReader(t *testing.T) {
	captureLog(t)
	stubGKE(t)

	id1 := clusterprofiles.Identity{Project: "p1", Location: "us-central1", Cluster: "c1"}
	id2 := clusterprofiles.Identity{Project: "p2", Location: "us-east1", Cluster: "c2"}
	reader := &fakeScopeReader{
		snap: clusterprofiles.ScopeSnapshot{
			Usable:        true,
			ScopeReadable: true,
			State:         "ok",
			Revision: clusterprofiles.ScopeRevision{
				MemberHash:  "sha256:fake1",
				ResolvedAt:  scopeTestNow.Format(time.RFC3339),
				ScopeSHA256: "fake-scope-sha-1",
			},
			Clusters: []clusterprofiles.ProfileIdentity{
				{Profile: clusterprofiles.ScopeProfileName(id1), Identity: id1},
			},
		},
	}

	// Boot strictly through the injected ScopeReader with ZERO filesystem scope files.
	type ctxKey struct{}
	bootCtx := context.WithValue(context.Background(), ctxKey{}, "boot")
	f := &flags{
		scopeReader: reader,
	}
	got, err := buildWatchSet(bootCtx, f, newMetrics())
	if err != nil {
		t.Fatalf("buildWatchSet via fake ScopeReader: %v", err)
	}
	if reader.calls != 1 || reader.ctxs[0].Value(ctxKey{}) != "boot" {
		t.Fatalf("boot Read calls=%d ctx=%v, want 1 with boot ctx", reader.calls, reader.ctxs)
	}
	if len(got) != 1 || got[0].identity() != "p1/us-central1/c1" || !got[0].ScopeBacked || !got[0].FromScope {
		t.Fatalf("boot clusters = %+v, want [p1/us-central1/c1] FromScope=true ScopeBacked=true", got)
	}

	// Rescan strictly through the same injected ScopeReader (still zero files on disk).
	fx := newReloadFixture(t, "host")
	fx.set.f.profilesDir = ""
	fx.set.f.scopeFile = ""
	fx.set.f.resolvedScopeFile = ""
	fx.set.f.scopeClustersFile = ""
	fx.set.scopeReader = reader
	got[0].Client = fake.NewClientset()
	if err := fx.set.start(fx.ctx, got[0]); err != nil {
		t.Fatal(err)
	}

	// Update in-memory snapshot to add id2.
	reader.snap.Clusters = append(reader.snap.Clusters, clusterprofiles.ProfileIdentity{
		Profile: clusterprofiles.ScopeProfileName(id2), Identity: id2,
	})
	rescanCtx := context.WithValue(fx.ctx, ctxKey{}, "rescan")
	fx.set.reconcileWatchSet(rescanCtx)
	if reader.calls != 2 || reader.ctxs[1].Value(ctxKey{}) != "rescan" {
		t.Fatalf("rescan Read calls=%d ctx=%v, want 2 with rescan ctx", reader.calls, reader.ctxs)
	}
	if runs := runningIdentities(fx.set); strings.Join(runs, ",") != "p1/us-central1/c1,p2/us-east1/c2" {
		t.Fatalf("after fake ScopeReader rescan = %v, want [p1/us-central1/c1 p2/us-east1/c2]", runs)
	}

	// Degrade snapshot in memory (state="too-large", Usable=false) -> retains both watches.
	reader.snap = clusterprofiles.ScopeSnapshot{
		Usable:         false,
		ScopeReadable:  true,
		State:          "too-large",
		DegradedReason: `resolved scope state is "too-large", want "ok"`,
	}
	fx.set.reconcileWatchSet(fx.ctx)
	if runs := runningIdentities(fx.set); strings.Join(runs, ",") != "p1/us-central1/c1,p2/us-east1/c2" {
		t.Fatalf("degraded fake ScopeReader dropped running watches: %v", runs)
	}
}

func TestReconcileWatchSet_UnreadableScopeStartsNoNewProfiles(t *testing.T) {
	fx, sd, _ := newScopeReloadFixture(t, true)
	at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)

	// Tick 1: valid scope with p1/c1 running.
	writeClusterProfile(t, fx.dir, "cluster-c1", "p1", "c1", "us-central1")
	sd.writeAll(
		`{"present":true,"projects":["p1","p2"],"exclude":{"clusters":[{"projectId":"p2","location":"us-central1","clusterName":"excluded"}]}}`,
		`{"p1":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/c1" {
		t.Fatalf("tick 1 running = %v, want [p1/us-central1/c1]", got)
	}

	// Tick 2: scope.json becomes corrupt (ScopeReadable=false) while BOTH an
	// excluded profile AND an allowed new profile appear on disk.
	// Running p1/c1 must be retained, and NEITHER new profile may start.
	if err := os.WriteFile(sd.scopePath, []byte("{corrupt json"), 0o600); err != nil {
		t.Fatal(err)
	}
	writeClusterProfile(t, fx.dir, "cluster-excluded", "p2", "excluded", "us-central1")
	writeClusterProfile(t, fx.dir, "cluster-allowed", "p2", "allowed", "us-central1")
	fx.set.reconcileWatchSet(fx.ctx)
	if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/c1" {
		t.Fatalf("unreadable scope.json widened watch set on rescan: %v, want only [p1/us-central1/c1]", got)
	}

	// Tick 3: scope.json recovers -> allowed starts, excluded stays refused.
	sd.writeAll(
		`{"present":true,"projects":["p1","p2"],"exclude":{"clusters":[{"projectId":"p2","location":"us-central1","clusterName":"excluded"}]}}`,
		`{"p1":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true}}`,
		nil, nil, at,
	)
	fx.set.reconcileWatchSet(fx.ctx)
	if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/c1,p2/us-central1/allowed" {
		t.Fatalf("after scope.json recovery = %v, want [p1/us-central1/c1 p2/us-central1/allowed]", got)
	}
}

func TestScopeDiscovery_ScopePrefixProfilesAndExplicitProvenance(t *testing.T) {
	t.Run("scope mode reserves scope- prefix in profiles-dir at boot and rescan without blocking scope watches", func(t *testing.T) {
		logs := captureLog(t)
		stubScopeClock(t, func() time.Time { return scopeTestNow })
		stubGKE(t)
		at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)

		sd := newWatcherScopeDir(t)
		sd.writeAll(
			`{"present":true,"projects":["p1"]}`,
			`{"p1":{"at":"`+at+`","clusters":[["us-central1","c-scope"]],"complete":true}}`,
			nil, nil, at,
		)
		dir := t.TempDir()
		writeClusterProfile(t, dir, "scope-unlisted", "p1", "c-unlisted", "us-central1")
		writeClusterProfile(t, dir, "scope-shadow", "p1", "c-scope", "us-central1")
		writeClusterProfile(t, dir, "cluster-ok", "p1", "c-ok", "us-central1")

		m := newMetrics()
		f := &flags{
			profilesDir:       dir,
			scopeFile:         sd.scopePath,
			resolvedScopeFile: sd.resolvedPath,
			scopeClustersFile: sd.scopeClustersPath,
			managementProject: "mgmt",
		}
		got, err := buildWatchSet(context.Background(), f, m)
		if err != nil {
			t.Fatalf("buildWatchSet: %v", err)
		}
		if errCount := testutil.ToFloat64(m.clusterDiscoveryErrors.WithLabelValues("scope-unlisted")); errCount != 1 {
			t.Fatalf("cluster_discovery_errors{scope-unlisted} = %v, want 1", errCount)
		}
		if errCount := testutil.ToFloat64(m.clusterDiscoveryErrors.WithLabelValues("scope-shadow")); errCount != 1 {
			t.Fatalf("cluster_discovery_errors{scope-shadow} = %v, want 1", errCount)
		}
		if !strings.Contains(logs.String(), `uses the reserved "scope-" prefix`) {
			t.Fatalf("expected reserved-prefix log, got:\n%s", logs.String())
		}

		byID := map[string]targetCluster{}
		for _, tc := range got {
			byID[tc.identity()] = tc
		}
		if len(byID) != 2 {
			t.Fatalf("boot clusters = %+v, want [c-ok, c-scope] (and neither scope-* profile)", got)
		}
		if okTC, ok := byID["p1/us-central1/c-ok"]; !ok || okTC.FromScope || okTC.Profile != "cluster-ok" {
			t.Fatalf("c-ok = %+v, want Profile=cluster-ok FromScope=false", okTC)
		}
		if scTC, ok := byID["p1/us-central1/c-scope"]; !ok || !scTC.FromScope || !scTC.ScopeBacked {
			t.Fatalf("c-scope = %+v, want FromScope=true ScopeBacked=true despite scope-shadow dir", scTC)
		}

		// Rescan: a newly added scope-new profile is refused cleanly and counted,
		// AND a reserved scope-shadow dir on disk must NOT keep a departing scope
		// watch alive via profileByID under Rule 3.
		fx, sd2, _ := newScopeReloadFixture(t, true)
		sd2.writeAll(
			`{"present":true,"projects":["p1"]}`,
			`{"p1":{"at":"`+at+`","clusters":[["us-central1","c-scope"]],"complete":true}}`,
			nil, nil, at,
		)
		writeClusterProfile(t, fx.dir, "scope-shadow", "p1", "c-scope", "us-central1")
		writeClusterProfile(t, fx.dir, "scope-new", "p1", "c-new", "us-central1")
		fx.set.reconcileWatchSet(fx.ctx)

		if got := runningIdentities(fx.set); strings.Join(got, ",") != "p1/us-central1/c-scope" {
			t.Fatalf("rescan running = %v, want only [p1/us-central1/c-scope]", got)
		}
		if errCount := testutil.ToFloat64(fx.set.m.clusterDiscoveryErrors.WithLabelValues("scope-new")); errCount != 1 {
			t.Fatalf("rescan cluster_discovery_errors{scope-new} = %v, want 1", errCount)
		}
		// Now c-scope leaves scope cleanly -> scope-shadow is reserved so Rule 3
		// must stop c-scope instead of treating scope-shadow as an active profile.
		sd2.writeAll(
			`{"present":true,"projects":["p1"]}`,
			`{"p1":{"at":"`+at+`","clusters":[],"complete":true}}`,
			nil, nil, at,
		)
		fx.set.reconcileWatchSet(fx.ctx)
		if got := runningIdentities(fx.set); len(got) != 0 {
			t.Fatalf("departed scope cluster kept alive by reserved scope-shadow dir: %v", got)
		}
	})

	t.Run("non-scope mode still admits scope-prefixed profiles-dir entries", func(t *testing.T) {
		captureLog(t)
		stubGKE(t)
		dir := t.TempDir()
		writeClusterProfile(t, dir, "scope-custom", "p1", "c1", "us-central1")
		m := newMetrics()
		got, err := buildWatchSet(context.Background(), &flags{profilesDir: dir}, m)
		if err != nil {
			t.Fatalf("buildWatchSet (non-scope): %v", err)
		}
		if len(got) != 1 || got[0].Profile != "scope-custom" || got[0].FromScope {
			t.Fatalf("non-scope buildWatchSet = %+v, want [Profile=scope-custom FromScope=false]", got)
		}
	})

	t.Run("explicit FromScope=false on scope-named targetCluster governs start, dedup pairing, and scopeBacked", func(t *testing.T) {
		fx, _, _ := newScopeReloadFixture(t, true)
		id := clusterprofiles.Identity{Project: "p1", Location: "us-central1", Cluster: "c1"}
		legacyPath := dedupPersistPath(fx.persist, clusterprofiles.LegacyProfileName(id))
		scopePath := dedupPersistPath(fx.persist, clusterprofiles.ScopeProfileName(id))
		now := time.Now()

		// Seed legacy snapshot with kLegacy and scope snapshot with kScope.
		kLegacy := EventKey{UID: "uid-legacy-only", Reason: "BackOff"}
		kScope := EventKey{UID: "uid-scope-peer", Reason: "OOMKilled"}
		lc, err := newDedupCache(5*time.Minute, legacyPath)
		if err != nil {
			t.Fatal(err)
		}
		lc.Observe(kLegacy, "legacy", now)
		if err := lc.Snapshot(); err != nil {
			t.Fatal(err)
		}
		sc, err := newDedupCache(5*time.Minute, scopePath)
		if err != nil {
			t.Fatal(err)
		}
		sc.Observe(kScope, "scope", now)
		if err := sc.Snapshot(); err != nil {
			t.Fatal(err)
		}

		// Start a profile-originated watch (FromScope=false, ScopeBacked=false)
		// whose Profile happens to start with "scope-".
		if err := fx.set.start(fx.ctx, targetCluster{
			Name:        id.Cluster,
			ProjectID:   id.Project,
			Location:    id.Location,
			Profile:     "scope-custom",
			FromScope:   false,
			ScopeBacked: false,
			Client:      fake.NewClientset(),
		}); err != nil {
			t.Fatal(err)
		}
		fx.set.mu.Lock()
		run := fx.set.running["scope-custom"]
		fx.set.mu.Unlock()
		if run.fromScope {
			t.Fatal("run.fromScope = true for FromScope=false targetCluster, want false")
		}
		if run.scopeBacked {
			t.Fatal("run.scopeBacked = true for FromScope=false ScopeBacked=false targetCluster, want false")
		}
		// Must pair with ScopeProfileName(id) (kScope deduped), NOT LegacyProfileName(id) (kLegacy fresh).
		if res := run.cache.Observe(kScope, "scope", now.Add(time.Second)); res.Kind != dedupDuplicate {
			t.Fatalf("FromScope=false did not pair dedup with ScopeProfileName(id): %+v", res)
		}
		if res := run.cache.Observe(kLegacy, "legacy", now.Add(time.Second)); res.Kind != dedupNewIncident {
			t.Fatalf("FromScope=false wrongly paired dedup with LegacyProfileName(id): %+v", res)
		}
	})

	t.Run("explicit FromScope=false scope-named run obeys Rule 2 delete and repoint under degraded scope", func(t *testing.T) {
		fx, sd, _ := newScopeReloadFixture(t, true)
		// Degrade scope (missing resolved-scope.json) while keeping scope.json readable.
		if err := os.WriteFile(sd.scopePath, []byte(`{"present":true,"projects":["p1"]}`), 0o600); err != nil {
			t.Fatal(err)
		}
		_ = os.Remove(sd.resolvedPath)

		// Start two profile-originated watches whose names start with "scope-".
		writeClusterProfile(t, fx.dir, "scope-del", "p1", "c-del", "us-central1")
		writeClusterProfile(t, fx.dir, "scope-repoint", "p1", "c-old", "us-central1")
		for _, tc := range []targetCluster{
			{Name: "c-del", ProjectID: "p1", Location: "us-central1", Profile: "scope-del", FromScope: false, ScopeBacked: false, Client: fake.NewClientset()},
			{Name: "c-old", ProjectID: "p1", Location: "us-central1", Profile: "scope-repoint", FromScope: false, ScopeBacked: false, Client: fake.NewClientset()},
		} {
			if err := fx.set.start(fx.ctx, tc); err != nil {
				t.Fatal(err)
			}
		}

		// Delete scope-del and repoint scope-repoint from c-old to c-new while scope is degraded.
		if err := os.RemoveAll(filepath.Join(fx.dir, "scope-del")); err != nil {
			t.Fatal(err)
		}
		writeClusterProfile(t, fx.dir, "scope-repoint", "p1", "c-new", "us-central1")

		fx.set.reconcileWatchSet(fx.ctx)

		// Rule 2 MUST stop BOTH (delete stopped scope-del immediately; repoint
		// stopped scope-repoint for c-old, and scope-repoint is not re-admitted
		// in scope mode because scope- is reserved).
		if got := runningIdentities(fx.set); len(got) != 0 {
			t.Fatalf("Rule 2 did not stop deleted/repointed FromScope=false scope-* watches under degraded scope: %v", got)
		}
	})

	t.Run("explicit provenance governs reportClaimedDuplicates for profile and direct owners", func(t *testing.T) {
		fx, _, _ := newScopeReloadFixture(t, true)

		// Case A: profile-originated watch named scope-custom owns p1/us-central1/c1.
		if err := fx.set.start(fx.ctx, targetCluster{
			Name: "c1", ProjectID: "p1", Location: "us-central1",
			Profile: "scope-custom", FromScope: false, Client: fake.NewClientset(),
		}); err != nil {
			t.Fatal(err)
		}
		// Case B: direct entry absorbed a profile-originated watch named scope-host (SourceFromScope=false).
		if err := fx.set.start(fx.ctx, targetCluster{
			Name: "host", ProjectID: "mgmt", Location: "us-central1",
			Profile: directProfile, Source: "scope-host", SourceFromScope: false, Client: fake.NewClientset(),
		}); err != nil {
			t.Fatal(err)
		}
		writeClusterProfile(t, fx.dir, "cluster-dup-c1", "p1", "c1", "us-central1")
		writeClusterProfile(t, fx.dir, "cluster-dup-host", "mgmt", "host", "us-central1")

		fx.set.reportClaimedDuplicates(fx.dir)

		if got := testutil.ToFloat64(fx.set.m.clusterDiscoveryErrors.WithLabelValues("cluster-dup-c1")); got != 1 {
			t.Fatalf("duplicate against FromScope=false scope-custom owner: errors = %v, want 1", got)
		}
		if got := testutil.ToFloat64(fx.set.m.clusterDiscoveryErrors.WithLabelValues("cluster-dup-host")); got != 1 {
			t.Fatalf("duplicate against SourceFromScope=false scope-host direct owner: errors = %v, want 1", got)
		}

		// Case C: direct entry absorbed a true scope watch (SourceFromScope=true) ->
		// reportClaimedDuplicates must NOT report cluster-host as a duplicate.
		fx2, _, _ := newScopeReloadFixture(t, true)
		hostID := clusterprofiles.Identity{Project: "mgmt", Location: "us-central1", Cluster: "host"}
		if err := fx2.set.start(fx2.ctx, targetCluster{
			Name: "host", ProjectID: "mgmt", Location: "us-central1",
			Profile: directProfile, Source: clusterprofiles.ScopeProfileName(hostID), SourceFromScope: true, Client: fake.NewClientset(),
		}); err != nil {
			t.Fatal(err)
		}
		writeClusterProfile(t, fx2.dir, "cluster-host", "mgmt", "host", "us-central1")
		fx2.set.reportClaimedDuplicates(fx2.dir)
		if got := testutil.ToFloat64(fx2.set.m.clusterDiscoveryErrors.WithLabelValues("cluster-host")); got != 0 {
			t.Fatalf("false duplicate against SourceFromScope=true direct owner: errors = %v, want 0", got)
		}
	})

	t.Run("reserved scope- or direct dir never shadows later-sorting valid profile and triggers zero describes", func(t *testing.T) {
		captureLog(t)
		stubScopeClock(t, func() time.Time { return scopeTestNow })
		at := scopeTestNow.Add(-2 * time.Minute).Format(time.RFC3339)

		// Count every GKE Describe call by identity.
		stubGKE(t)
		described := map[string]int{}
		wrapDescribe := func() {
			orig := discovery.Describe
			discovery.Describe = func(ctx context.Context, id clusterprofiles.Identity) (*container.Cluster, error) {
				described[id.String()]++
				return orig(ctx, id)
			}
		}
		wrapDescribe()

		sd := newWatcherScopeDir(t)
		sd.writeAll(
			`{"present":true,"projects":["p1"]}`,
			`{"p1":{"at":"`+at+`","clusters":[],"complete":true}}`,
			nil, nil, at,
		)
		dir := t.TempDir()
		// "scope-shadow" sorts lexicographically BEFORE "team-prod", and both
		// name p1/us-central1/prod; "scope-only" names p1/us-central1/never-describe;
		// "direct" sorts BEFORE "team-direct" and both name p1/us-central1/d1.
		writeClusterProfile(t, dir, "scope-shadow", "p1", "prod", "us-central1")
		writeClusterProfile(t, dir, "team-prod", "p1", "prod", "us-central1")
		writeClusterProfile(t, dir, "scope-only", "p1", "never-describe", "us-central1")
		writeClusterProfile(t, dir, directProfile, "p1", "d1", "us-central1")
		writeClusterProfile(t, dir, "team-direct", "p1", "d1", "us-central1")

		m := newMetrics()
		f := &flags{
			profilesDir:       dir,
			scopeFile:         sd.scopePath,
			resolvedScopeFile: sd.resolvedPath,
			scopeClustersFile: sd.scopeClustersPath,
			managementProject: "mgmt",
		}
		got, err := buildWatchSet(context.Background(), f, m)
		if err != nil {
			t.Fatalf("buildWatchSet: %v", err)
		}
		if len(got) != 2 {
			t.Fatalf("boot clusters = %+v, want [team-direct, team-prod] unshadowed", got)
		}
		profs := []string{got[0].Profile, got[1].Profile}
		sort.Strings(profs)
		if strings.Join(profs, ",") != "team-direct,team-prod" {
			t.Fatalf("boot profiles = %v, want [team-direct team-prod]", profs)
		}
		if described["p1/us-central1/never-describe"] != 0 {
			t.Fatalf("reserved scope-only triggered %d Describe calls at boot, want 0", described["p1/us-central1/never-describe"])
		}
		if described["p1/us-central1/prod"] != 1 {
			t.Fatalf("p1/us-central1/prod Describe calls at boot = %d, want 1 (team-prod only, zero for scope-shadow)", described["p1/us-central1/prod"])
		}
		if described["p1/us-central1/d1"] != 1 {
			t.Fatalf("p1/us-central1/d1 Describe calls at boot = %d, want 1 (team-direct only, zero for direct)", described["p1/us-central1/d1"])
		}
		if c := testutil.ToFloat64(m.clusterDiscoveryErrors.WithLabelValues("scope-shadow")); c != 1 {
			t.Fatalf("boot errors{scope-shadow} = %v, want 1", c)
		}
		if c := testutil.ToFloat64(m.clusterDiscoveryErrors.WithLabelValues("scope-only")); c != 1 {
			t.Fatalf("boot errors{scope-only} = %v, want 1", c)
		}

		// Rescan: start team-prod and team-direct, then reconcile twice; reserved
		// dirs must trigger ZERO Describe calls and increment discovery errors
		// exactly once per rescan (no double-count with reportClaimedDuplicates).
		fx := newReloadFixture(t, "host")
		fx.dir = dir
		fx.set.f.profilesDir = dir
		fx.set.f.scopeFile = sd.scopePath
		fx.set.f.resolvedScopeFile = sd.resolvedPath
		fx.set.f.scopeClustersFile = sd.scopeClustersPath
		fx.set.f.managementProject = "mgmt"
		fx.set.scopeReader = fx.set.f.resolvedScopeReader()
		for _, tc := range got {
			tc.Client = fake.NewClientset()
			if err := fx.set.start(fx.ctx, tc); err != nil {
				t.Fatal(err)
			}
		}
		// Reset describe counts before rescan and wrap newReloadFixture's Describe.
		for k := range described {
			delete(described, k)
		}
		wrapDescribe()

		fx.set.reconcileWatchSet(fx.ctx)
		if len(described) != 0 {
			t.Fatalf("rescan made unexpected Describe calls for reserved dirs: %v", described)
		}
		if c := testutil.ToFloat64(fx.set.m.clusterDiscoveryErrors.WithLabelValues("scope-shadow")); c != 1 {
			t.Fatalf("rescan errors{scope-shadow} = %v, want exactly 1 (no double count)", c)
		}
		if c := testutil.ToFloat64(fx.set.m.clusterDiscoveryErrors.WithLabelValues("scope-only")); c != 1 {
			t.Fatalf("rescan errors{scope-only} = %v, want 1", c)
		}
		if c := testutil.ToFloat64(fx.set.m.clusterDiscoveryErrors.WithLabelValues(directProfile)); c != 1 {
			t.Fatalf("rescan errors{direct} = %v, want 1", c)
		}
	})
}
