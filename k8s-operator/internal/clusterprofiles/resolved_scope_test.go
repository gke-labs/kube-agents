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
	// Look-alike sanitized names ("a-b"/"c" vs "a"/"b-c") must stay distinct.
	a := ScopeProfileName(Identity{Project: "a-b", Location: "us-central1", Cluster: "c"})
	b := ScopeProfileName(Identity{Project: "a", Location: "us-central1", Cluster: "b-c"})
	if a == b {
		t.Fatalf("distinct triples collided on %q", a)
	}
	// Triples whose raw concatenation without NUL separators is identical
	// ("ab"+"c"+"d" == "a"+"bc"+"d") must produce distinct hash suffixes.
	n1 := ScopeProfileName(Identity{Project: "ab", Location: "c", Cluster: "d"})
	n2 := ScopeProfileName(Identity{Project: "a", Location: "bc", Cluster: "d"})
	if n1[len(n1)-8:] == n2[len(n2)-8:] {
		t.Fatalf("NUL-separated hash suffixes collided: %q vs %q", n1, n2)
	}
	if !strings.HasPrefix(a, ScopeProfilePrefix) || !strings.HasPrefix(b, ScopeProfilePrefix) {
		t.Fatalf("names %q, %q must start with %q", a, b, ScopeProfilePrefix)
	}
	if a == "direct" || a == NoProfile {
		t.Fatalf("name %q collides with reserved key", a)
	}

	// Pin literal 63-char cap across exact maxStem=48 boundaries (47, 48, 49).
	// Format: "scope-" (6) + stem (<=48) + "-" (1) + hash (8) <= 63.
	for _, tc := range []struct {
		stemLen int
		wantLen int
	}{
		{47, 62},
		{48, 63},
		{49, 63},
	} {
		// project + "-" + "cc" + "-" + "ll" => len(project) + 6 == stemLen,
		// so truncating stemLen=49 to 48 ends on 'l' rather than '-'.
		proj := strings.Repeat("p", tc.stemLen-6)
		got := ScopeProfileName(Identity{Project: proj, Location: "ll", Cluster: "cc"})
		if len(got) != tc.wantLen {
			t.Errorf("stemLen=%d: len(%q) = %d, want literal %d", tc.stemLen, got, len(got), tc.wantLen)
		}
		if len(got) > 63 {
			t.Errorf("len(%q) = %d exceeds literal 63", got, len(got))
		}
	}

	// Truncation landing right on '-' (index 47 of stem = 48th char) must trim
	// trailing '-' before appending "-<hash>" so no "--" is emitted.
	dashAtEdge := ScopeProfileName(Identity{
		Project:  strings.Repeat("a", 47),
		Cluster:  "beta",
		Location: "us-central1",
	})
	if strings.Contains(dashAtEdge, "--") {
		t.Errorf("ScopeProfileName produced double dash after truncation: %q", dashAtEdge)
	}
	if len(dashAtEdge) > 63 {
		t.Errorf("len(%q) = %d, want <= 63", dashAtEdge, len(dashAtEdge))
	}

	// All-punctuation identity yields empty sanitized stem -> "scope-<8hex>" (no "--").
	punct := ScopeProfileName(Identity{Project: "...", Location: "---", Cluster: "___"})
	if len(punct) != len(ScopeProfilePrefix)+8 || !strings.HasPrefix(punct, ScopeProfilePrefix) || strings.Contains(punct, "--") {
		t.Errorf("all-punctuation ScopeProfileName = %q, want %q + 8 hex chars with no double dash", punct, ScopeProfilePrefix)
	}

	longID := Identity{
		Project:  "very-long-domain.example.com:project-name-0123456789",
		Location: "northamerica-northeast1-a",
		Cluster:  "production-workload-cluster-alpha",
	}
	longName := ScopeProfileName(longID)
	if len(longName) > 63 {
		t.Fatalf("len(%q) = %d, want <= 63", longName, len(longName))
	}
	if longName != ScopeProfileName(longID) {
		t.Fatalf("ScopeProfileName is not deterministic")
	}
	if strings.ContainsAny(longName, "/:.") {
		t.Fatalf("ScopeProfileName(%q) contains unsafe path chars", longName)
	}

	// Pin the trailing 8-hex hash matched by _count_active_discovery_errors in
	// agents/platform/scripts/credential_proxy.py.
	pinned := ScopeProfileName(Identity{Project: "p1", Location: "us-central1", Cluster: "broken"})
	if !strings.HasSuffix(pinned, "-71ed2bf6") {
		t.Fatalf("ScopeProfileName(p1/us-central1/broken) = %q, want suffix -71ed2bf6", pinned)
	}
}

func TestLegacyProfileName_MatchesClusterAgentProfilePy(t *testing.T) {
	t.Parallel()
	short := LegacyProfileName(Identity{Project: "my-proj", Location: "us-central1", Cluster: "prod"})
	if short != "cluster-my-proj-prod-us-central1" {
		t.Fatalf("short LegacyProfileName = %q, want cluster-my-proj-prod-us-central1", short)
	}
	// Pin exact 62 / 63 / 64-char boundaries against cluster_agent_profile.py:profile_name.
	if got := LegacyProfileName(Identity{Project: strings.Repeat("a", 43), Location: "us-east1", Cluster: "b"}); got != "cluster-"+strings.Repeat("a", 43)+"-b-us-east1" || len(got) != 62 {
		t.Fatalf("len-62 LegacyProfileName = %q (len=%d)", got, len(got))
	}
	if got := LegacyProfileName(Identity{Project: strings.Repeat("a", 44), Location: "us-east1", Cluster: "b"}); got != "cluster-"+strings.Repeat("a", 44)+"-b-us-east1" || len(got) != 63 {
		t.Fatalf("len-63 LegacyProfileName = %q (len=%d), want unhashed 63-char name", got, len(got))
	}
	if got := LegacyProfileName(Identity{Project: strings.Repeat("a", 45), Location: "us-east1", Cluster: "b"}); got != "cluster-"+strings.Repeat("a", 45)+"--016a8694" {
		t.Fatalf("len-64 LegacyProfileName = %q, want exact Python hash output", got)
	}
	longID := Identity{
		Project:  "very-long-domain.example.com:project-name-0123456789",
		Location: "northamerica-northeast1-a",
		Cluster:  "production-workload-cluster-alpha",
	}
	const wantLong = "cluster-very-long-domain-example-com-project-name-0123-4d702c66"
	if longName := LegacyProfileName(longID); longName != wantLong {
		t.Fatalf("long LegacyProfileName = %q, want exact Python output %q", longName, wantLong)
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
	if scopeClustersMaxBytes != 16<<20 {
		t.Fatalf("scopeClustersMaxBytes = %d, want %d (16 MiB)", scopeClustersMaxBytes, 16<<20)
	}
	at := testScopeNow.Add(-5 * time.Minute).Format(time.RFC3339)
	// Pad with trailing spaces so truncating 1 byte off the end still leaves
	// valid JSON: this guarantees LimitReader(maxBytes+1) vs LimitReader(maxBytes)
	// is genuinely exercised and rejects with "exceeds bound", not a parse error.
	listing := `{"p1":{"at":"` + at + `","clusters":[["us-central1","c1"]],"complete":true}}   `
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
			if !tc.wantUsable && !strings.Contains(snap.DegradedReason, "exceeds bound") {
				t.Fatalf("maxBytes=%d: DegradedReason = %q, want substring %q", tc.maxBytes, snap.DegradedReason, "exceeds bound")
			}
		})
	}
}

func TestReadScopeSnapshot_RejectsMalformedProjectKeyUnderUnboundedScope(t *testing.T) {
	t.Parallel()
	at := testScopeNow.Add(-2 * time.Minute).Format(time.RFC3339)
	fx := newScopeFixture(t, "mgmt")
	hash := fx.writeScope(t, `{"present":false}`)
	sha := fx.writeListing(t, `{"../evil":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true}}`)
	fx.writeResolved(t, validDoc(at, hash, sha, nil, nil))

	snap := ReadScopeSnapshot(fx.files())
	if !snap.Usable {
		t.Fatalf("Usable = false (%s), want true", snap.DegradedReason)
	}
	if len(snap.Clusters) != 0 {
		t.Fatalf("malformed project key admitted into Clusters: %+v", snap.Clusters)
	}
}

func TestScopeSnapshot_MalformedExcludeGlobBothOrders(t *testing.T) {
	t.Parallel()
	at := testScopeNow.Add(-2 * time.Minute).Format(time.RFC3339)
	for _, tc := range []struct {
		name     string
		patterns string
	}{
		{"bad before valid", `["bad-[z-a]","drop-*"]`},
		{"valid before bad", `["drop-*","bad-[z-a]"]`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fx := newScopeFixture(t, "mgmt")
			hash := fx.writeScope(t, `{"present":true,"projects":["drop-me","keep-me"],"exclude":{"projects":`+tc.patterns+`}}`)
			// Even while resolved-scope is missing (Usable=false), valid exclusions must still drop.
			degraded := ReadScopeSnapshot(fx.files())
			if !degraded.ScopeReadable || degraded.Usable {
				t.Fatalf("expected ScopeReadable=true Usable=false, got %+v", degraded)
			}
			if len(degraded.MalformedExcludeGlobs) != 1 || degraded.MalformedExcludeGlobs[0] != "bad-[z-a]" || degraded.MalformedExcludeGlobErr == nil {
				t.Fatalf("MalformedExcludeGlobs=%v err=%v", degraded.MalformedExcludeGlobs, degraded.MalformedExcludeGlobErr)
			}
			dropID := Identity{Project: "drop-me", Location: "us-central1", Cluster: "c1"}
			keepID := Identity{Project: "keep-me", Location: "us-central1", Cluster: "c1"}
			mgmtID := Identity{Project: "mgmt", Location: "us-central1", Cluster: "c1"}
			if ex, _ := degraded.IsExcluded(dropID); !ex {
				t.Errorf("IsExcluded(drop-me) = false with %s, want true", tc.patterns)
			}
			if drop, _ := degraded.ShouldDrop(dropID); !drop {
				t.Errorf("ShouldDrop(drop-me) = false with %s, want true", tc.patterns)
			}
			if drop, _ := degraded.ShouldDrop(keepID); drop {
				t.Errorf("ShouldDrop(keep-me) = true with %s, want false (retain unrelated)", tc.patterns)
			}
			if ok, _ := degraded.ProfileAdmissible(dropID); ok {
				t.Errorf("ProfileAdmissible(drop-me) = true, want false")
			}
			if ok, _ := degraded.ProfileAdmissible(keepID); ok {
				t.Errorf("ProfileAdmissible(keep-me) = true, want false (fail-closed on malformed glob)")
			}
			if ok, _ := degraded.ProfileAdmissible(mgmtID); !ok {
				t.Errorf("ProfileAdmissible(mgmt) = false, want true (management exempt from exclude.projects)")
			}

			// With a usable listing, ReadScopeSnapshot admits only mgmt, refuses keep-me
			// in MalformedGlobRefused, and excludes drop-me normally.
			sha := fx.writeListing(t, `{"drop-me":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true},"keep-me":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true},"mgmt":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true}}`)
			fx.writeResolved(t, validDoc(at, hash, sha, nil, nil))
			usable := ReadScopeSnapshot(fx.files())
			if !usable.Usable {
				t.Fatalf("usable = false (%s)", usable.DegradedReason)
			}
			if len(usable.Clusters) != 1 || usable.Clusters[0].Identity != mgmtID {
				t.Fatalf("Clusters = %+v, want only mgmt", usable.Clusters)
			}
			if len(usable.MalformedGlobRefused) != 1 || usable.MalformedGlobRefused[0].Identity != keepID {
				t.Fatalf("MalformedGlobRefused = %+v, want only keep-me", usable.MalformedGlobRefused)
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
			"p-api-disabled":{"at":"` + at + `","clusters":[],"complete":true},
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
			{"id": "p-api-disabled", "outcome": "api-disabled", "confirmedAt": at},
			{"id": "p-stale-row", "outcome": "ok", "confirmedAt": staleAt},
		}
		doc := validDoc(at, hash, sha, rows, []string{"p-excluded"})
		doc["containers"] = []map[string]any{{"id": "folders/123", "outcome": "ok", "projects": len(rows)}}
		fx.writeResolved(t, doc)

		snap := ReadScopeSnapshot(fx.files())
		if !snap.Usable {
			t.Fatalf("Usable = false (%s), want true", snap.DegradedReason)
		}
		// Verify IsExcluded catches resolved-scope excludedProjects directly.
		if ex, reason := snap.IsExcluded(Identity{Project: "p-excluded", Location: "us-east1", Cluster: "c"}); !ex || !strings.Contains(reason, "excludedProjects") {
			t.Errorf("IsExcluded(p-excluded) = (%v, %q), want (true, excludedProjects)", ex, reason)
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
			{"p-api-disabled", "us-east1", "c", true},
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

	t.Run("failed container lookup or unreachable carried member retains missing rows; over-cap drops with over cap reason", func(t *testing.T) {
		fx := newScopeFixture(t, "mgmt")
		hash := fx.writeScope(t, `{"present":true,"folders":["1","2"]}`)
		sha := fx.writeListing(t, `{"p1":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true}}`)
		rows := []map[string]any{{"id": "p1", "outcome": "ok", "confirmedAt": at}}

		// Folder 2 failed with outcome="unreachable": p2 has no row, MUST NOT drop.
		docFailed := validDoc(at, hash, sha, rows, nil)
		docFailed["containers"] = []map[string]any{
			{"id": "folders/1", "outcome": "ok", "projects": 1},
			{"id": "folders/2", "outcome": "unreachable", "projects": 0},
		}
		fx.writeResolved(t, docFailed)
		snapFailed := ReadScopeSnapshot(fx.files())
		if drop, reason := snapFailed.ShouldDrop(Identity{Project: "p2", Location: "us-central1", Cluster: "c2"}); drop {
			t.Fatalf("failed container dropped missing project p2 (%q), want fail-safe retain", reason)
		}

		// Carried unnamed members (all-digit IDs) with any outcome (unreachable,
		// denied, api-disabled) keep missing project rows fail-safe, matching
		// scope_publisher.py's settled rule; a named carried entry with outcome
		// "ok" does not block confirmed departure.
		for _, outcome := range []string{"unreachable", "denied", "api-disabled"} {
			docCarried := validDoc(at, hash, sha, rows, nil)
			docCarried["containers"] = []map[string]any{{"id": "folders/1", "outcome": "ok", "projects": 1}}
			docCarried["carried"] = []map[string]any{{"id": "222333444555", "outcome": outcome}}
			fx.writeResolved(t, docCarried)
			snapCarried := ReadScopeSnapshot(fx.files())
			if drop, reason := snapCarried.ShouldDrop(Identity{Project: "p2", Location: "us-central1", Cluster: "c2"}); drop {
				t.Fatalf("carried unnamed member (outcome=%q) dropped missing project p2 (%q), want fail-safe retain", outcome, reason)
			}
		}
		docNamedCarried := validDoc(at, hash, sha, rows, nil)
		docNamedCarried["containers"] = []map[string]any{{"id": "folders/1", "outcome": "ok", "projects": 1}}
		docNamedCarried["carried"] = []map[string]any{{"id": "explicit-proj", "outcome": "ok"}}
		fx.writeResolved(t, docNamedCarried)
		snapNamedCarried := ReadScopeSnapshot(fx.files())
		if drop, _ := snapNamedCarried.ShouldDrop(Identity{Project: "p2", Location: "us-central1", Cluster: "c2"}); !drop {
			t.Fatal("named ok carried entry should not block confirmed departure of p2")
		}

		// Over-cap container (all sources answered): missing project row drops with "over cap".
		docOverCap := validDoc(at, hash, sha, rows, nil)
		docOverCap["containers"] = []map[string]any{
			{"id": "folders/1", "outcome": "ok", "projects": 1},
			{"id": "folders/2", "outcome": "over-cap", "projects": 101},
		}
		fx.writeResolved(t, docOverCap)
		snapOverCap := ReadScopeSnapshot(fx.files())
		if drop, reason := snapOverCap.ShouldDrop(Identity{Project: "p2", Location: "us-central1", Cluster: "c2"}); !drop || !strings.Contains(reason, "over cap") {
			t.Fatalf("over-cap container ShouldDrop = (%v, %q), want (true, containing 'over cap')", drop, reason)
		}

		// Malformed carried or containers payloads, blank/missing carried IDs,
		// and named unreachable carried entries must fail safe and retain
		// missing project rows rather than dropping running watches.
		malformedCarriedCases := []struct {
			name    string
			carried any
		}{
			{"object_instead_of_array", map[string]any{"id": "p2", "outcome": "ok"}},
			{"string_instead_of_array", "not-an-array"},
			{"numeric_id", []map[string]any{{"id": 12345, "outcome": "ok"}}},
			{"empty_id", []map[string]any{{"id": "", "outcome": "ok"}}},
			{"whitespace_id", []map[string]any{{"id": "   ", "outcome": "ok"}}},
			{"missing_id", []map[string]any{{"outcome": "ok"}}},
			{"null_element", []any{nil}},
			{"named_unreachable", []map[string]any{{"id": "p2", "outcome": "unreachable"}}},
		}
		for _, tc := range malformedCarriedCases {
			docBad := validDoc(at, hash, sha, rows, nil)
			docBad["containers"] = []map[string]any{{"id": "folders/1", "outcome": "ok", "projects": 1}}
			docBad["carried"] = tc.carried
			fx.writeResolved(t, docBad)
			snapBad := ReadScopeSnapshot(fx.files())
			if !snapBad.Usable {
				t.Fatalf("carried=%s: Usable = false (%s), want true (retaining via hasUnresolvedCarried)", tc.name, snapBad.DegradedReason)
			}
			if drop, reason := snapBad.ShouldDrop(Identity{Project: "p2", Location: "us-central1", Cluster: "c2"}); drop {
				t.Fatalf("carried=%s dropped missing project p2 (%q), want fail-safe retain", tc.name, reason)
			}
		}

		// Explicit empty array or null carried must not block confirmed departure.
		for _, okCarried := range []any{[]any{}, nil} {
			docOK := validDoc(at, hash, sha, rows, nil)
			docOK["containers"] = []map[string]any{{"id": "folders/1", "outcome": "ok", "projects": 1}}
			docOK["carried"] = okCarried
			fx.writeResolved(t, docOK)
			snapOK := ReadScopeSnapshot(fx.files())
			if drop, _ := snapOK.ShouldDrop(Identity{Project: "p2", Location: "us-central1", Cluster: "c2"}); !drop {
				t.Fatalf("carried=%v blocked confirmed departure of p2", okCarried)
			}
		}

		// Malformed containers payloads fail safe too: non-array fails document
		// decode (Usable=false), and null array elements have empty outcome
		// (hasFailedContainers=true).
		docObjContainers := validDoc(at, hash, sha, rows, nil)
		docObjContainers["containers"] = map[string]any{"id": "folders/1", "outcome": "ok"}
		fx.writeResolved(t, docObjContainers)
		snapObjContainers := ReadScopeSnapshot(fx.files())
		if snapObjContainers.Usable {
			t.Fatal("object containers unexpectedly decoded as Usable=true")
		}
		if drop, reason := snapObjContainers.ShouldDrop(Identity{Project: "p2", Location: "us-central1", Cluster: "c2"}); drop {
			t.Fatalf("object containers dropped missing project p2 (%q), want fail-safe retain", reason)
		}

		docNullContainer := validDoc(at, hash, sha, rows, nil)
		docNullContainer["containers"] = []any{nil}
		fx.writeResolved(t, docNullContainer)
		snapNullContainer := ReadScopeSnapshot(fx.files())
		if drop, reason := snapNullContainer.ShouldDrop(Identity{Project: "p2", Location: "us-central1", Cluster: "c2"}); drop {
			t.Fatalf("null container entry dropped missing project p2 (%q), want fail-safe retain", reason)
		}
	})

	t.Run("explicit-only scope with project-number exclusion retains running watches (scopeUnconfirmed)", func(t *testing.T) {
		fx := newScopeFixture(t, "mgmt")
		hash := fx.writeScope(t, `{"present":true,"projects":["p1"],"exclude":{"projects":["123456789012"]}}`)
		sha := fx.writeListing(t, `{"p1":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true}}`)
		fx.writeResolved(t, validDoc(at, hash, sha, nil, nil))

		snap := ReadScopeSnapshot(fx.files())
		if !snap.Usable {
			t.Fatalf("Usable = false (%s), want true", snap.DegradedReason)
		}
		if len(snap.Clusters) != 0 {
			t.Fatalf("explicit project with unresolved number exclusion should not be admitted: %+v", snap.Clusters)
		}
		if drop, reason := snap.ShouldDrop(Identity{Project: "p1", Location: "us-central1", Cluster: "c1"}); drop {
			t.Fatalf("scopeUnconfirmed ShouldDrop = true (%q), want false (retain)", reason)
		}
	})
}

// Serial: swaps package-level log output via captureLog.
func TestDiscoverIdentitiesAndBuild_PipelineAndBrokerFatalError(t *testing.T) {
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
		fb, broker := newFakeBroker(t)
		fb.answers["gone"] = fakeAnswer{
			status: http.StatusNotFound,
			body:   `{"error":{"code":404,"message":"Not found","status":"NOT_FOUND"}}`,
		}
		var skipped []string
		opts := testScanOptions
		opts.OnSkip = func(profile string, _ error) { skipped = append(skipped, profile) }
		d := Discoverer{Broker: broker}
		candidates := []ProfileIdentity{
			{Profile: "scope-gone", Identity: Identity{Project: "p1", Location: "us-central1", Cluster: "gone"}},
			{Profile: "scope-live", Identity: Identity{Project: "p1", Location: "us-central1", Cluster: "live"}},
		}
		scan, err := DiscoverIdentitiesAndBuild(context.Background(), d, candidates, opts, func(c Cluster) (string, error) {
			return c.Profile, nil
		})
		if err != nil {
			t.Fatalf("unexpected fatal err: %v", err)
		}
		if len(scan.Built) != 1 || scan.Built[0] != "scope-live" || scan.Skipped != 1 || len(skipped) != 1 || skipped[0] != "scope-gone" {
			t.Fatalf("Built=%v Skipped=%d (%v), want [scope-live] and 1 skip [scope-gone]", scan.Built, scan.Skipped, skipped)
		}
		reqs, _ := fb.seen()
		if len(reqs) != 2 {
			t.Fatalf("broker requests = %v, want 2 (relayed 404 for gone + 200 for live)", reqs)
		}
	})

	t.Run("Discover ValidateProfile rejects reserved names before Want, seen, and Describe", func(t *testing.T) {
		dir := t.TempDir()
		writeProfile := func(name, project, cluster, location string) {
			pdir := filepath.Join(dir, name)
			if err := os.MkdirAll(pdir, 0o700); err != nil {
				t.Fatal(err)
			}
			body := "cluster_identity:\n  project: " + project + "\n  cluster: " + cluster + "\n  location: " + location + "\n"
			if err := os.WriteFile(filepath.Join(pdir, "config.yaml"), []byte(body), 0o600); err != nil {
				t.Fatal(err)
			}
		}
		writeProfile("scope-shadow", "p1", "prod", "us-central1")
		writeProfile("team-prod", "p1", "prod", "us-central1")
		writeProfile("scope-unwanted", "p1", "other", "us-central1")

		fb, broker := newFakeBroker(t)
		d := Discoverer{
			Broker: broker,
			ValidateProfile: func(profile string) error {
				if strings.HasPrefix(profile, ScopeProfilePrefix) {
					return errors.New("reserved scope- prefix")
				}
				return nil
			},
		}
		var skipped []string
		opts := testScanOptions
		opts.OnSkip = func(profile string, _ error) { skipped = append(skipped, profile) }

		scan, err := DiscoverAndBuild(context.Background(), d, dir, opts, func(c Cluster) (string, error) {
			return c.Profile, nil
		})
		if err != nil {
			t.Fatalf("DiscoverAndBuild: %v", err)
		}
		if len(scan.Built) != 1 || scan.Built[0] != "team-prod" {
			t.Fatalf("Built = %v, want [team-prod]", scan.Built)
		}
		reqs, _ := fb.seen()
		if len(reqs) != 1 || !strings.HasSuffix(reqs[0], "/clusters/prod") {
			t.Fatalf("broker describe requests = %v, want exactly 1 for prod (zero for scope-*)", reqs)
		}
		if len(skipped) != 2 || skipped[0] != "scope-shadow" || skipped[1] != "scope-unwanted" {
			t.Fatalf("skipped = %v, want [scope-shadow scope-unwanted]", skipped)
		}
	})
}

func TestFileScopeReader_RevisionStateAndCanceledContext(t *testing.T) {
	t.Parallel()
	at := testScopeNow.Add(-2 * time.Minute).Format(time.RFC3339)

	t.Run("populates ScopeRevision and State on valid snapshot and changes ScopeSHA256 on scope.json edits", func(t *testing.T) {
		fx := newScopeFixture(t, "mgmt")
		scopeA := `{"present":true,"projects":["p1"]}`
		hashA := fx.writeScope(t, scopeA)
		shaA := fx.writeListing(t, `{"p1":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true}}`)
		fx.writeResolved(t, validDoc(at, hashA, shaA, nil, nil))

		var reader ScopeReader = NewFileScopeReader(fx.files())
		snapA := reader.Read(context.Background())
		if !snapA.Usable {
			t.Fatalf("snapA Usable=false (%s)", snapA.DegradedReason)
		}
		if snapA.State != "ok" {
			t.Fatalf("snapA.State = %q, want ok", snapA.State)
		}
		if snapA.Revision.MemberHash != hashA {
			t.Fatalf("snapA.Revision.MemberHash = %q, want %q", snapA.Revision.MemberHash, hashA)
		}
		if snapA.Revision.ResolvedAt != at {
			t.Fatalf("snapA.Revision.ResolvedAt = %q, want %q", snapA.Revision.ResolvedAt, at)
		}
		if snapA.Revision.ClustersSHA256 != shaA {
			t.Fatalf("snapA.Revision.ClustersSHA256 = %q, want %q", snapA.Revision.ClustersSHA256, shaA)
		}
		wantSumA := sha256.Sum256([]byte(scopeA))
		if wantHexA := hex.EncodeToString(wantSumA[:]); snapA.Revision.ScopeSHA256 != wantHexA {
			t.Fatalf("snapA.Revision.ScopeSHA256 = %q, want %q", snapA.Revision.ScopeSHA256, wantHexA)
		}

		// Lagged scope-clusters.json.gz (resolved-scope points at a new digest
		// while the old listing file is still on disk) must leave ClustersSHA256
		// empty so the lagged unusable snapshot never shares a cache key with
		// the verified snapshot once the listing catches up.
		fxLag := newScopeFixture(t, "mgmt")
		hashLag := fxLag.writeScope(t, scopeA)
		_ = fxLag.writeListing(t, `{"p1":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true}}`)
		wantListing2 := `{"p1":{"at":"` + at + `","clusters":[["us-central1","c1"],["us-central1","c2"]],"complete":true}}`
		var gzBuf bytes.Buffer
		zw := gzip.NewWriter(&gzBuf)
		_, _ = zw.Write([]byte(wantListing2))
		_ = zw.Close()
		sha2Sum := sha256.Sum256(gzBuf.Bytes())
		sha2 := hex.EncodeToString(sha2Sum[:])
		fxLag.writeResolved(t, validDoc(at, hashLag, sha2, nil, nil))

		lagged := NewFileScopeReader(fxLag.files()).Read(context.Background())
		if lagged.Usable {
			t.Fatal("lagged snapshot must not be Usable")
		}
		if lagged.Revision.ClustersSHA256 != "" {
			t.Fatalf("lagged Revision.ClustersSHA256 = %q, want empty until verified", lagged.Revision.ClustersSHA256)
		}
		// Now the listing catches up under the same MemberHash, ResolvedAt, and ScopeSHA256.
		gotSha2 := fxLag.writeListing(t, wantListing2)
		if gotSha2 != sha2 {
			t.Fatalf("listing sha2 mismatch: %q vs %q", gotSha2, sha2)
		}
		caughtUp := NewFileScopeReader(fxLag.files()).Read(context.Background())
		if !caughtUp.Usable {
			t.Fatalf("caughtUp Usable=false (%s)", caughtUp.DegradedReason)
		}
		if caughtUp.Revision.ClustersSHA256 != sha2 {
			t.Fatalf("caughtUp Revision.ClustersSHA256 = %q, want %q", caughtUp.Revision.ClustersSHA256, sha2)
		}
		if caughtUp.Revision == lagged.Revision {
			t.Fatalf("lagged and caught-up snapshots collided on Revision: %+v", caughtUp.Revision)
		}
		if caughtUp.Revision == snapA.Revision {
			t.Fatalf("different scope-clusters listings under identical scope/resolvedAt collided on Revision: %+v", caughtUp.Revision)
		}

		// Adding a cluster exclusion changes scope.json bytes (and therefore
		// ScopeSHA256) even when memberHash and resolved-scope.json stay identical.
		scopeB := `{"present":true,"projects":["p1"],"exclude":{"clusters":[{"projectId":"p1","location":"us-central1","clusterName":"c1"}]}}`
		hashB := fx.writeScope(t, scopeB)
		if hashB != hashA {
			t.Fatalf("expected exclude.clusters to leave memberHash unchanged (%q vs %q)", hashA, hashB)
		}
		snapB := reader.Read(context.Background())
		if !snapB.Usable {
			t.Fatalf("snapB Usable=false (%s)", snapB.DegradedReason)
		}
		if snapB.Revision.ScopeSHA256 == snapA.Revision.ScopeSHA256 || snapB.Revision.ScopeSHA256 == "" {
			t.Fatalf("ScopeSHA256 did not change on exclude.clusters edit: %q vs %q", snapA.Revision.ScopeSHA256, snapB.Revision.ScopeSHA256)
		}
		if snapB.Revision == snapA.Revision {
			t.Fatalf("ScopeRevision stayed equal after scope.json change: %+v", snapB.Revision)
		}
	})

	t.Run("passes through State and Revision on degraded/non-ok/unreadable resolved-scope.json", func(t *testing.T) {
		for _, tc := range []struct {
			name           string
			state          string
			removeResolved bool
			wantState      string
			wantMemberHash bool
			wantResolvedAt bool
		}{
			{"state=too-large", "too-large", false, "too-large", true, true},
			{"state=error", "error", false, "error", true, true},
			{"missing resolved-scope.json", "", true, "", false, false},
		} {
			t.Run(tc.name, func(t *testing.T) {
				fx := newScopeFixture(t, "mgmt")
				scopeJSON := `{"present":true,"folders":["123"]}`
				hash := fx.writeScope(t, scopeJSON)
				if !tc.removeResolved {
					doc := validDoc(at, hash, "", nil, nil)
					doc["state"] = tc.state
					fx.writeResolved(t, doc)
				}
				snap := NewFileScopeReader(fx.files()).Read(context.Background())
				if snap.Usable {
					t.Fatalf("expected Usable=false for %s", tc.name)
				}
				if !snap.ScopeReadable || snap.Revision.ScopeSHA256 == "" {
					t.Fatalf("expected ScopeReadable=true and non-empty ScopeSHA256, got %+v", snap)
				}
				if snap.State != tc.wantState {
					t.Fatalf("State = %q, want %q", snap.State, tc.wantState)
				}
				if tc.wantMemberHash && snap.Revision.MemberHash != hash {
					t.Fatalf("Revision.MemberHash = %q, want %q", snap.Revision.MemberHash, hash)
				}
				if !tc.wantMemberHash && snap.Revision.MemberHash != "" {
					t.Fatalf("Revision.MemberHash = %q, want empty", snap.Revision.MemberHash)
				}
				if tc.wantResolvedAt && snap.Revision.ResolvedAt != at {
					t.Fatalf("Revision.ResolvedAt = %q, want %q", snap.Revision.ResolvedAt, at)
				}
				if !tc.wantResolvedAt && snap.Revision.ResolvedAt != "" {
					t.Fatalf("Revision.ResolvedAt = %q, want empty", snap.Revision.ResolvedAt)
				}
			})
		}
	})

	t.Run("canceled context fails safe without admitting clusters", func(t *testing.T) {
		fx := newScopeFixture(t, "mgmt")
		hash := fx.writeScope(t, `{"present":true,"projects":["p1"]}`)
		sha := fx.writeListing(t, `{"p1":{"at":"`+at+`","clusters":[["us-central1","c1"]],"complete":true}}`)
		fx.writeResolved(t, validDoc(at, hash, sha, nil, nil))

		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		snap := NewFileScopeReader(fx.files()).Read(ctx)
		if snap.Usable || snap.ScopeReadable || len(snap.Clusters) != 0 {
			t.Fatalf("canceled Read admitted clusters or marked usable: %+v", snap)
		}
		if !strings.Contains(snap.DegradedReason, "canceled") {
			t.Fatalf("DegradedReason = %q, want 'canceled'", snap.DegradedReason)
		}

		// Nil receiver fails safe too.
		var nilReader *FileScopeReader
		nilSnap := nilReader.Read(context.Background())
		if nilSnap.Usable || nilSnap.DegradedReason == "" {
			t.Fatalf("nil FileScopeReader.Read = %+v, want degraded non-usable", nilSnap)
		}
	})
}
