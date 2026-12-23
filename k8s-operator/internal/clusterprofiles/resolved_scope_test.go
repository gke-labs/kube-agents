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

package clusterprofiles

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

var testScopeNow = time.Date(2026, 11, 2, 14, 30, 0, 0, time.UTC)

type scopeFixture struct {
	dir               string
	scopePath         string
	resolvedPath      string
	scopeClustersPath string
	management        string
	now               time.Time
}

func newScopeFixture(t *testing.T, management string) *scopeFixture {
	t.Helper()
	dir := t.TempDir()
	return &scopeFixture{
		dir:               dir,
		scopePath:         filepath.Join(dir, "scope.json"),
		resolvedPath:      filepath.Join(dir, "resolved-scope.json"),
		scopeClustersPath: filepath.Join(dir, "scope-clusters.json.gz"),
		management:        management,
		now:               testScopeNow,
	}
}

func (fx *scopeFixture) files() ScopeFiles {
	return ScopeFiles{
		ScopeFile:         fx.scopePath,
		ResolvedScopeFile: fx.resolvedPath,
		ScopeClustersFile: fx.scopeClustersPath,
		ManagementProject: fx.management,
		Now:               func() time.Time { return fx.now },
	}
}

func (fx *scopeFixture) writeScope(t *testing.T, raw string) string {
	t.Helper()
	if err := os.WriteFile(fx.scopePath, []byte(raw), 0o600); err != nil {
		t.Fatal(err)
	}
	var decl scopeDeclaration
	if err := json.Unmarshal([]byte(raw), &decl); err != nil {
		t.Fatal(err)
	}
	return memberHash(&decl)
}

func gzipBytes(t *testing.T, raw []byte) ([]byte, string) {
	t.Helper()
	var buf bytes.Buffer
	zw := gzip.NewWriter(&buf)
	if _, err := zw.Write(raw); err != nil {
		t.Fatal(err)
	}
	if err := zw.Close(); err != nil {
		t.Fatal(err)
	}
	gz := buf.Bytes()
	sum := sha256.Sum256(gz)
	return gz, hex.EncodeToString(sum[:])
}

func (fx *scopeFixture) writeListing(t *testing.T, listingJSON string) string {
	t.Helper()
	gz, digest := gzipBytes(t, []byte(listingJSON))
	if err := os.WriteFile(fx.scopeClustersPath, gz, 0o600); err != nil {
		t.Fatal(err)
	}
	return digest
}

func (fx *scopeFixture) writeResolved(t *testing.T, doc map[string]any) {
	t.Helper()
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(fx.resolvedPath, raw, 0o600); err != nil {
		t.Fatal(err)
	}
}

func validDoc(resolvedAt, hash, sha string, rows []map[string]any, excluded []string) map[string]any {
	if rows == nil {
		rows = []map[string]any{}
	}
	if excluded == nil {
		excluded = []string{}
	}
	return map[string]any{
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
}

func TestScopeProfileName_DeterministicSafeAndCollisionFree(t *testing.T) {
	t.Parallel()
	a := ScopeProfileName(Identity{Project: "a-b", Location: "us-central1", Cluster: "c"})
	b := ScopeProfileName(Identity{Project: "a", Location: "us-central1", Cluster: "b-c"})
	if a == b {
		t.Fatalf("distinct triples collided on %q", a)
	}
	if !strings.HasPrefix(a, ScopeProfilePrefix) || !strings.HasPrefix(b, ScopeProfilePrefix) {
		t.Fatalf("names %q, %q must start with %q", a, b, ScopeProfilePrefix)
	}
	if a == "direct" || a == NoProfile {
		t.Fatalf("name %q collides with reserved key", a)
	}
	longID := Identity{
		Project:  "very-long-domain.example.com:project-name-0123456789",
		Location: "northamerica-northeast1-a",
		Cluster:  "production-workload-cluster-alpha",
	}
	longName := ScopeProfileName(longID)
	if len(longName) > maxScopeProfileNameLen {
		t.Fatalf("len(%q) = %d, want <= %d", longName, len(longName), maxScopeProfileNameLen)
	}
	if longName != ScopeProfileName(longID) {
		t.Fatalf("ScopeProfileName is not deterministic")
	}
	if strings.ContainsAny(longName, "/:.") {
		t.Fatalf("ScopeProfileName(%q) contains unsafe path chars", longName)
	}
}

func TestReadScopeSnapshot_VersionsStatesHashesAndFreshnessBoundaries(t *testing.T) {
	t.Parallel()
	at := testScopeNow.Add(-5 * time.Minute).Format(time.RFC3339)
	listing := `{"p1":{"at":"` + at + `","clusters":[["us-central1","c1"]],"complete":true}}`
	rows := []map[string]any{{"id": "p1", "via": []string{"folders/123"}, "outcome": "ok", "confirmedAt": at}}

	cases := []struct {
		name         string
		mutate       func(doc map[string]any)
		wantUsable   bool
		wantClusters int
		wantReason   string
	}{
		{name: "valid v=1 state=ok", mutate: func(map[string]any) {}, wantUsable: true, wantClusters: 1},
		{name: "v=0 refused", mutate: func(d map[string]any) { d["v"] = 0 }, wantUsable: false, wantReason: "version is 0"},
		{name: "v=2 refused", mutate: func(d map[string]any) { d["v"] = 2 }, wantUsable: false, wantReason: "version is 2"},
		{name: "state too-large refused", mutate: func(d map[string]any) { d["state"] = "too-large" }, wantUsable: false, wantReason: `state is "too-large"`},
		{name: "state error refused", mutate: func(d map[string]any) { d["state"] = "error" }, wantUsable: false, wantReason: `state is "error"`},
		{name: "state empty refused", mutate: func(d map[string]any) { d["state"] = "" }, wantUsable: false, wantReason: `state is ""`},
		{name: "memberHash mismatch refused", mutate: func(d map[string]any) { d["memberHash"] = "sha256:deadbeef" }, wantUsable: false, wantReason: "memberHash"},
		{name: "resolvedAt exact bound (40m) admitted", mutate: func(d map[string]any) {
			edge := testScopeNow.Add(-40 * time.Minute).Format(time.RFC3339)
			d["resolvedAt"] = edge
			d["clustersRef"].(map[string]any)["resolvedAt"] = edge
		}, wantUsable: true, wantClusters: 1},
		{name: "resolvedAt 1s past bound refused", mutate: func(d map[string]any) {
			stale := testScopeNow.Add(-40*time.Minute - time.Second).Format(time.RFC3339)
			d["resolvedAt"] = stale
			d["clustersRef"].(map[string]any)["resolvedAt"] = stale
		}, wantUsable: false, wantReason: "stale"},
		{name: "resolvedAt exact +60s clock skew admitted", mutate: func(d map[string]any) {
			edge := testScopeNow.Add(time.Minute).Format(time.RFC3339)
			d["resolvedAt"] = edge
			d["clustersRef"].(map[string]any)["resolvedAt"] = edge
		}, wantUsable: true, wantClusters: 1},
		{name: "resolvedAt +61s past clock skew refused", mutate: func(d map[string]any) {
			future := testScopeNow.Add(time.Minute + time.Second).Format(time.RFC3339)
			d["resolvedAt"] = future
			d["clustersRef"].(map[string]any)["resolvedAt"] = future
		}, wantUsable: false, wantReason: "ahead of clock"},
		{name: "clustersRef absent with overflow refused (inline clusters ignored)", mutate: func(d map[string]any) {
			delete(d, "clustersRef")
			d["clustersListingOverflow"] = 3
			d["clusters"] = map[string]any{"p1": map[string]any{"at": at, "clusters": [][]string{{"us-central1", "c1"}}, "complete": true}}
		}, wantUsable: false, wantReason: "clustersListingOverflow"},
		{name: "clustersRef absent with unwritten refused", mutate: func(d map[string]any) {
			delete(d, "clustersRef")
			d["clustersListingUnwritten"] = map[string]any{"code": "forbidden", "projects": 1}
		}, wantUsable: false, wantReason: "clustersListingUnwritten"},
		{name: "clustersRef resolvedAt mismatch refused", mutate: func(d map[string]any) {
			d["clustersRef"].(map[string]any)["resolvedAt"] = testScopeNow.Add(-10 * time.Minute).Format(time.RFC3339)
		}, wantUsable: false, wantReason: "clustersRef"},
		{name: "clustersRef empty name refused", mutate: func(d map[string]any) {
			d["clustersRef"].(map[string]any)["name"] = ""
		}, wantUsable: false, wantReason: "clustersRef"},
		{name: "clustersRef sha256 mismatch refused", mutate: func(d map[string]any) {
			d["clustersRef"].(map[string]any)["sha256"] = strings.Repeat("0", 64)
		}, wantUsable: false, wantReason: "digest mismatch"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fx := newScopeFixture(t, "mgmt")
			hash := fx.writeScope(t, `{"present":true,"folders":["123"]}`)
			sha := fx.writeListing(t, listing)
			doc := validDoc(at, hash, sha, rows, nil)
			tc.mutate(doc)
			fx.writeResolved(t, doc)

			snap := ReadScopeSnapshot(fx.files())
			if !snap.ScopeReadable {
				t.Fatal("ScopeReadable = false, want true")
			}
			if snap.Usable != tc.wantUsable {
				t.Fatalf("Usable = %v (reason=%q), want %v", snap.Usable, snap.DegradedReason, tc.wantUsable)
			}
			if len(snap.Clusters) != tc.wantClusters {
				t.Fatalf("len(Clusters) = %d, want %d", len(snap.Clusters), tc.wantClusters)
			}
			if tc.wantReason != "" && !strings.Contains(snap.DegradedReason, tc.wantReason) {
				t.Fatalf("DegradedReason = %q, want substring %q", snap.DegradedReason, tc.wantReason)
			}
		})
	}
}

func TestReadScopeSnapshot_InflateBoundExactBoundaries(t *testing.T) {
	t.Parallel()
	at := testScopeNow.Add(-5 * time.Minute).Format(time.RFC3339)
	listing := `{"p1":{"at":"` + at + `","clusters":[["us-central1","c1"]],"complete":true}}`
	rows := []map[string]any{{"id": "p1", "outcome": "ok", "confirmedAt": at}}
	exactLen := len(listing)

	for _, tc := range []struct {
		name       string
		maxBytes   int
		wantUsable bool
	}{
		{name: "B+1 admits", maxBytes: exactLen + 1, wantUsable: true},
		{name: "exact B admits", maxBytes: exactLen, wantUsable: true},
		{name: "B-1 refuses", maxBytes: exactLen - 1, wantUsable: false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fx := newScopeFixture(t, "mgmt")
			hash := fx.writeScope(t, `{"present":true,"folders":["123"]}`)
			sha := fx.writeListing(t, listing)
			fx.writeResolved(t, validDoc(at, hash, sha, rows, nil))
			files := fx.files()
			files.maxListingBytes = tc.maxBytes

			snap := ReadScopeSnapshot(files)
			if snap.Usable != tc.wantUsable {
				t.Fatalf("maxBytes=%d (payload=%d): Usable=%v (reason=%q), want %v",
					tc.maxBytes, exactLen, snap.Usable, snap.DegradedReason, tc.wantUsable)
			}
		})
	}
}

func TestReadScopeSnapshot_ZeroClustersOneClusterDeduplicationAndDomainProject(t *testing.T) {
	t.Parallel()
	at := testScopeNow.Add(-2 * time.Minute).Format(time.RFC3339)

	t.Run("zero clusters complete listing", func(t *testing.T) {
		fx := newScopeFixture(t, "mgmt")
		hash := fx.writeScope(t, `{"present":true,"projects":["p1"]}`)
		sha := fx.writeListing(t, `{"p1":{"at":"`+at+`","clusters":[],"complete":true}}`)
		fx.writeResolved(t, validDoc(at, hash, sha, nil, nil))

		snap := ReadScopeSnapshot(fx.files())
		if !snap.Usable || len(snap.Clusters) != 0 {
			t.Fatalf("got Usable=%v len=%d, want Usable=true len=0", snap.Usable, len(snap.Clusters))
		}
		if drop, _ := snap.ShouldDrop(Identity{Project: "p1", Location: "us-central1", Cluster: "gone"}); !drop {
			t.Fatal("ShouldDrop = false for absent cluster in complete fresh zero-cluster project, want true")
		}
	})

	t.Run("one cluster, duplicate pair collapsed, out-of-scope project and invalid path tokens dropped", func(t *testing.T) {
		fx := newScopeFixture(t, "mgmt")
		hash := fx.writeScope(t, `{"present":true,"projects":["example.com:p1"],"exclude":{"clusters":[{"projectId":"example.com:p1","location":"us-central1","clusterName":"excluded"}]}}`)
		listing := `{
			"example.com:p1":{"at":"` + at + `","clusters":[["us-central1","c1"],["us-central1","c1"],["us-central1","excluded"],["../bad","traversal"]],"complete":true},
			"rogue":{"at":"` + at + `","clusters":[["us-central1","r1"]],"complete":true}
		}`
		sha := fx.writeListing(t, listing)
		fx.writeResolved(t, validDoc(at, hash, sha, nil, nil))

		snap := ReadScopeSnapshot(fx.files())
		if !snap.Usable {
			t.Fatalf("Usable = false (%s), want true", snap.DegradedReason)
		}
		if len(snap.Clusters) != 1 || snap.Clusters[0].Identity != (Identity{Project: "example.com:p1", Location: "us-central1", Cluster: "c1"}) {
			t.Fatalf("Clusters = %+v, want only example.com:p1/us-central1/c1", snap.Clusters)
		}
		// Because example.com:p1 had an invalid pair ("../bad"), whole=false so
		// an absent cluster in that project must be retained fail-safe.
		if drop, reason := snap.ShouldDrop(Identity{Project: "example.com:p1", Location: "us-east1", Cluster: "running"}); drop {
			t.Fatalf("ShouldDrop = true (%s) on project with malformed pair, want fail-safe retain", reason)
		}
		// Excluded cluster still drops immediately.
		if drop, _ := snap.ShouldDrop(Identity{Project: "example.com:p1", Location: "us-central1", Cluster: "excluded"}); !drop {
			t.Fatal("ShouldDrop = false for excluded cluster, want true")
		}
		// Out-of-scope project drops cleanly.
		if drop, _ := snap.ShouldDrop(Identity{Project: "rogue", Location: "us-central1", Cluster: "r1"}); !drop {
			t.Fatal("ShouldDrop = false for out-of-scope project, want true")
		}
	})
}

func TestScopeSnapshot_ShouldDropFailSafeRetentionAndImmediateExclusion(t *testing.T) {
	t.Parallel()
	at := testScopeNow.Add(-5 * time.Minute).Format(time.RFC3339)
	staleAt := testScopeNow.Add(-45 * time.Minute).Format(time.RFC3339)

	t.Run("unreadable scope.json drops nothing", func(t *testing.T) {
		fx := newScopeFixture(t, "mgmt")
		snap := ReadScopeSnapshot(fx.files())
		if snap.ScopeReadable || snap.Usable {
			t.Fatalf("expected unreadable snapshot, got %+v", snap)
		}
		if drop, _ := snap.ShouldDrop(Identity{Project: "p1", Location: "us-central1", Cluster: "c1"}); drop {
			t.Fatal("ShouldDrop = true when scope.json is missing, want false")
		}
	})

	t.Run("scope.json exclusions drop immediately even while resolved-scope is stale or hash-mismatched", func(t *testing.T) {
		fx := newScopeFixture(t, "mgmt")
		fx.writeScope(t, `{"present":true,"folders":["123"],"exclude":{"projects":["drop-*","mgmt"],"clusters":[{"projectId":"mgmt","location":"us-central1","clusterName":"mgmt-drop"}]}}`)
		// Deliberately leave resolved-scope.json absent (or mismatched).
		snap := ReadScopeSnapshot(fx.files())
		if !snap.ScopeReadable || snap.Usable {
			t.Fatalf("got ScopeReadable=%v Usable=%v, want true/false", snap.ScopeReadable, snap.Usable)
		}
		if drop, _ := snap.ShouldDrop(Identity{Project: "drop-me", Location: "us-central1", Cluster: "c1"}); !drop {
			t.Fatal("excluded project was not dropped while resolved-scope was missing")
		}
		if drop, _ := snap.ShouldDrop(Identity{Project: "mgmt", Location: "us-central1", Cluster: "mgmt-drop"}); !drop {
			t.Fatal("excluded management cluster was not dropped")
		}
		// Management project is exempt from exclude.projects.
		if drop, _ := snap.ShouldDrop(Identity{Project: "mgmt", Location: "us-central1", Cluster: "mgmt-keep"}); drop {
			t.Fatal("management project was wrongly dropped by exclude.projects")
		}
		// Non-excluded running cluster retained fail-safe while resolved-scope is missing.
		if drop, _ := snap.ShouldDrop(Identity{Project: "keep-me", Location: "us-central1", Cluster: "c1"}); drop {
			t.Fatal("non-excluded cluster was dropped while resolved-scope was missing")
		}
	})

	t.Run("per-project completeness, staleness, unlisted, and row outcomes", func(t *testing.T) {
		fx := newScopeFixture(t, "mgmt")
		hash := fx.writeScope(t, `{"present":true,"folders":["123"]}`)
		listing := `{
			"p-complete":{"at":"` + at + `","clusters":[["us-central1","kept"]],"complete":true},
			"p-partial":{"at":"` + at + `","clusters":[["us-central1","kept"]],"complete":false,"missingLocations":["us-east1"]},
			"p-empty-missing":{"at":"` + at + `","clusters":[["us-central1","kept"]],"complete":true,"missingLocations":[]},
			"p-null-missing":{"at":"` + at + `","clusters":[["us-central1","kept"]],"complete":true,"missingLocations":null},
			"p-stale-entry":{"at":"` + staleAt + `","clusters":[["us-central1","kept"]],"complete":true},
			"p-unreachable":{"at":"` + at + `","clusters":[],"complete":true},
			"p-denied":{"at":"` + at + `","clusters":[],"complete":true},
			"p-over-cap":{"at":"` + at + `","clusters":[],"complete":true},
			"p-stale-row":{"at":"` + at + `","clusters":[],"complete":true}
		}`
		sha := fx.writeListing(t, listing)
		rows := []map[string]any{
			{"id": "p-complete", "outcome": "ok", "confirmedAt": at},
			{"id": "p-partial", "outcome": "ok", "confirmedAt": at},
			{"id": "p-empty-missing", "outcome": "ok", "confirmedAt": at},
			{"id": "p-null-missing", "outcome": "ok", "confirmedAt": at},
			{"id": "p-stale-entry", "outcome": "ok", "confirmedAt": at},
			{"id": "p-unlisted", "outcome": "ok", "confirmedAt": at},
			{"id": "p-unreachable", "outcome": "unreachable", "confirmedAt": at},
			{"id": "p-denied", "outcome": "denied", "confirmedAt": at},
			{"id": "p-over-cap", "outcome": "over-cap", "confirmedAt": at},
			{"id": "p-stale-row", "outcome": "ok", "confirmedAt": staleAt},
		}
		fx.writeResolved(t, validDoc(at, hash, sha, rows, []string{"p-excluded"}))

		snap := ReadScopeSnapshot(fx.files())
		if !snap.Usable {
			t.Fatalf("Usable = false (%s), want true", snap.DegradedReason)
		}
		checks := []struct {
			project, location, cluster string
			wantDrop                   bool
		}{
			{"p-complete", "us-central1", "kept", false},
			{"p-complete", "us-east1", "deleted", true},
			{"p-partial", "us-east1", "missing-region-cluster", false},
			{"p-empty-missing", "us-east1", "c", false},
			{"p-null-missing", "us-east1", "c", false},
			{"p-stale-entry", "us-east1", "c", false},
			{"p-unlisted", "us-east1", "c", false},
			{"p-unreachable", "us-east1", "c", false},
			{"p-stale-row", "us-east1", "c", false},
			{"p-denied", "us-east1", "c", true},
			{"p-over-cap", "us-east1", "c", true},
			{"p-excluded", "us-east1", "c", true},
			{"p-left-folder", "us-east1", "c", true},
		}
		for _, tc := range checks {
			drop, reason := snap.ShouldDrop(Identity{Project: tc.project, Location: tc.location, Cluster: tc.cluster})
			if drop != tc.wantDrop {
				t.Errorf("%s/%s/%s: ShouldDrop=%v (reason=%q), want %v", tc.project, tc.location, tc.cluster, drop, reason, tc.wantDrop)
			}
		}
	})
}

func TestDiscoverIdentitiesAndBuild_PipelineAndBrokerFatalError(t *testing.T) {
	t.Parallel()
	captureLog(t)

	t.Run("discovers valid candidates, respects Want, skips duplicates and incomplete", func(t *testing.T) {
		s := newStub()
		d := s.discoverer()
		d.Want = func(id Identity) bool { return id.Cluster != "unwanted" }

		var skipped []string
		opts := testScanOptions
		opts.OnSkip = func(profile string, _ error) { skipped = append(skipped, profile) }
		id1 := Identity{Project: "p1", Location: "us-central1", Cluster: "c1"}
		candidates := []ProfileIdentity{
			{Profile: ScopeProfileName(id1), Identity: id1},
			{Profile: "dup-profile", Identity: id1},
			{Profile: "unwanted-profile", Identity: Identity{Project: "p1", Location: "us-central1", Cluster: "unwanted"}},
			{Profile: "bad-profile", Identity: Identity{Project: "p1", Location: "", Cluster: "incomplete"}},
		}
		scan, err := DiscoverIdentitiesAndBuild(context.Background(), d, candidates, opts, func(c Cluster) (string, error) {
			return c.Identity.String(), nil
		})
		if err != nil {
			t.Fatalf("DiscoverIdentitiesAndBuild: %v", err)
		}
		if len(scan.Built) != 1 || scan.Built[0] != "p1/us-central1/c1" {
			t.Fatalf("Built = %v, want [p1/us-central1/c1]", scan.Built)
		}
		if scan.Skipped != 2 || len(skipped) != 2 {
			t.Fatalf("Skipped = %d (%v), want 2 (dup + incomplete)", scan.Skipped, skipped)
		}
	})

	t.Run("broker fatal own failure propagates as error", func(t *testing.T) {
		tokFile := filepath.Join(t.TempDir(), "token")
		if err := os.WriteFile(tokFile, []byte("tok"), 0o600); err != nil {
			t.Fatal(err)
		}
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"error":"no credential","code":"RELAY_CREDENTIAL_UNAVAILABLE"}`))
		}))
		t.Cleanup(srv.Close)

		d := Discoverer{Broker: &Broker{URL: srv.URL, TokenFile: tokFile}}
		id := Identity{Project: "p1", Location: "us-central1", Cluster: "c1"}
		_, err := DiscoverIdentitiesAndBuild(context.Background(), d, []ProfileIdentity{{Profile: ScopeProfileName(id), Identity: id}}, testScanOptions, func(c Cluster) (string, error) {
			return c.Profile, nil
		})
		if err == nil || !strings.Contains(err.Error(), "RELAY_CREDENTIAL_UNAVAILABLE") {
			t.Fatalf("err = %v, want broker fatal RELAY_CREDENTIAL_UNAVAILABLE", err)
		}
	})

	t.Run("per-cluster relayed 404 is skipped not fatal", func(t *testing.T) {
		s := newStub()
		s.failures["p1/us-central1/gone"] = errors.New("404 not found")
		d := s.discoverer()
		candidates := []ProfileIdentity{
			{Profile: "scope-gone", Identity: Identity{Project: "p1", Location: "us-central1", Cluster: "gone"}},
			{Profile: "scope-live", Identity: Identity{Project: "p1", Location: "us-central1", Cluster: "live"}},
		}
		scan, err := DiscoverIdentitiesAndBuild(context.Background(), d, candidates, testScanOptions, func(c Cluster) (string, error) {
			return c.Profile, nil
		})
		if err != nil {
			t.Fatalf("unexpected fatal err: %v", err)
		}
		if len(scan.Built) != 1 || scan.Built[0] != "scope-live" || scan.Skipped != 1 {
			t.Fatalf("Built=%v Skipped=%d, want [scope-live] and 1 skip", scan.Built, scan.Skipped)
		}
	})
}
