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
	"encoding/json"
	"fmt"
	"go/ast"
	"go/parser"
	"go/printer"
	"go/token"
	"os"
	"testing"
	"time"
)

const (
	gatewayMemberHashVectorsPath = "../../../a2a/gateway/testdata/resolved-scope-member-hash.json"
	gatewayParityVectorsPath     = "../../../a2a/gateway/testdata/resolved-scope-parity.json"
	gatewayResolvedScopeSource   = "../../../a2a/gateway/resolved_scope.go"
)

func TestMemberHash_MatchesGatewaySharedVectors(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile(gatewayMemberHashVectorsPath)
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Vectors []struct {
			Scope json.RawMessage `json:"scope"`
			Hash  string          `json:"hash"`
		} `json:"vectors"`
	}
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	if len(file.Vectors) == 0 {
		t.Fatal("no shared memberHash vectors found")
	}
	for i, v := range file.Vectors {
		var decl scopeDeclaration
		if err := json.Unmarshal(v.Scope, &decl); err != nil {
			t.Fatalf("vector %d: %v", i, err)
		}
		if got := memberHash(&decl); got != v.Hash {
			t.Errorf("vector %d: memberHash = %s, want %s", i, got, v.Hash)
		}
	}
}

func TestResolvedScopeConstants_MatchGatewaySource(t *testing.T) {
	t.Parallel()
	fset := token.NewFileSet()
	file, err := parser.ParseFile(fset, gatewayResolvedScopeSource, nil, 0)
	if err != nil {
		t.Fatalf("parse %s: %v", gatewayResolvedScopeSource, err)
	}
	gwConsts := map[string]string{}
	for _, decl := range file.Decls {
		gd, ok := decl.(*ast.GenDecl)
		if !ok || gd.Tok != token.CONST {
			continue
		}
		for _, spec := range gd.Specs {
			vs, ok := spec.(*ast.ValueSpec)
			if !ok {
				continue
			}
			for i, name := range vs.Names {
				if i < len(vs.Values) {
					var buf bytes.Buffer
					if err := printer.Fprint(&buf, fset, vs.Values[i]); err != nil {
						t.Fatal(err)
					}
					gwConsts[name.Name] = buf.String()
				}
			}
		}
	}

	// Verify BOTH the gateway source AST expression AND clusterprofiles' own
	// compiled constant value so drifting on either side fails this test.
	checks := []struct {
		name      string
		wantExpr  string
		gotLocal  any
		wantLocal any
	}{
		{"resolvedScopeVersion", "1", resolvedScopeVersion, 1},
		{"scopeClustersMaxBytes", "16 << 20", scopeClustersMaxBytes, 16 << 20},
		{"resolvedScopeClockSkew", "time.Minute", resolvedScopeClockSkew, time.Minute},
		{"resolvedListingTimeFormat", `"2006-01-02T15:04:05Z"`, resolvedListingTimeFormat, "2006-01-02T15:04:05Z"},
		{"publisherInterval", "15 * time.Minute", publisherInterval, 15 * time.Minute},
		{"publisherListBudget", "300 * time.Second", publisherListBudget, 300 * time.Second},
		{"publisherProjectsPerBudget", "100", publisherProjectsPerBudget, 100},
		{"defaultScopeMaxProjects", "100", defaultScopeMaxProjects, 100},
	}
	for _, tc := range checks {
		gwExpr, ok := gwConsts[tc.name]
		if !ok {
			t.Errorf("%s missing const %s", gatewayResolvedScopeSource, tc.name)
			continue
		}
		if gwExpr != tc.wantExpr {
			t.Errorf("%s const %s = %s, want %s", gatewayResolvedScopeSource, tc.name, gwExpr, tc.wantExpr)
		}
		if tc.gotLocal != tc.wantLocal {
			t.Errorf("clusterprofiles const %s = %v, want %v (must match gateway)", tc.name, tc.gotLocal, tc.wantLocal)
		}
	}
}

func TestResolvedScopeParity_MatchesGatewayVectors(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile(gatewayParityVectorsPath)
	if err != nil {
		t.Fatal(err)
	}
	var fx struct {
		Now        string `json:"now"`
		BoundCases []struct {
			MaxProjects  int   `json:"maxProjects"`
			BoundSeconds int64 `json:"boundSeconds"`
		} `json:"bound_cases"`
		FreshCases []struct {
			Name         string `json:"name"`
			Stamp        string `json:"stamp"`
			BoundSeconds int64  `json:"boundSeconds"`
			Fresh        bool   `json:"fresh"`
		} `json:"fresh_cases"`
		FnmatchCases []struct {
			Project  string   `json:"project"`
			Patterns []string `json:"patterns"`
			Excluded bool     `json:"excluded"`
		} `json:"fnmatch_cases"`
		ListingEntryCases []struct {
			Name             string          `json:"name"`
			Raw              json.RawMessage `json:"raw"`
			Valid            bool            `json:"valid"`
			At               string          `json:"at"`
			Clusters         [][]string      `json:"clusters"`
			Complete         bool            `json:"complete"`
			MissingLocations []string        `json:"missingLocations"`
		} `json:"listing_entry_cases"`
		VerdictCases []struct {
			Name            string          `json:"name"`
			Scope           json.RawMessage `json:"scope"`
			Management      string          `json:"management"`
			UseMatchingHash bool            `json:"useMatchingHash"`
			Doc             json.RawMessage `json:"doc"`
			Target          struct {
				Project  string `json:"project"`
				Location string `json:"location"`
				Cluster  string `json:"cluster"`
			} `json:"target"`
			Admitted bool `json:"admitted"`
		} `json:"verdict_cases"`
	}
	if err := json.Unmarshal(raw, &fx); err != nil {
		t.Fatal(err)
	}
	now, err := time.Parse(time.RFC3339, fx.Now)
	if err != nil {
		t.Fatal(err)
	}

	t.Run("bound", func(t *testing.T) {
		for _, tc := range fx.BoundCases {
			maxP := tc.MaxProjects
			decl := &scopeDeclaration{}
			if maxP > 0 {
				decl.MaxProjects = &maxP
			}
			got := resolvedScopeBound(scopeMaxProjects(decl))
			want := time.Duration(tc.BoundSeconds) * time.Second
			if got != want {
				t.Errorf("maxProjects=%d: bound=%v, want %v", tc.MaxProjects, got, want)
			}
		}
	})

	t.Run("fresh", func(t *testing.T) {
		for _, tc := range fx.FreshCases {
			got := freshWithin(tc.Stamp, now, time.Duration(tc.BoundSeconds)*time.Second)
			if got != tc.Fresh {
				t.Errorf("%s (%q): fresh=%v, want %v", tc.Name, tc.Stamp, got, tc.Fresh)
			}
		}
	})

	t.Run("fnmatch", func(t *testing.T) {
		for _, tc := range fx.FnmatchCases {
			got, err := projectExcluded(tc.Project, tc.Patterns)
			if err != nil {
				t.Errorf("%q against %v: err=%v", tc.Project, tc.Patterns, err)
				continue
			}
			if got != tc.Excluded {
				t.Errorf("%q against %v: excluded=%v, want %v", tc.Project, tc.Patterns, got, tc.Excluded)
			}
		}
	})

	t.Run("listing_entry", func(t *testing.T) {
		for _, tc := range fx.ListingEntryCases {
			got, ok := resolvedClustersEntry(tc.Raw)
			if ok != tc.Valid {
				t.Errorf("%s: valid=%v, want %v", tc.Name, ok, tc.Valid)
				continue
			}
			if !ok {
				continue
			}
			if got.At != tc.At || got.Complete != tc.Complete ||
				fmt.Sprint(got.Clusters) != fmt.Sprint(tc.Clusters) ||
				fmt.Sprint(got.MissingLocations) != fmt.Sprint(tc.MissingLocations) {
				t.Errorf("%s: got %+v, want at=%q clusters=%v complete=%v missing=%v",
					tc.Name, got, tc.At, tc.Clusters, tc.Complete, tc.MissingLocations)
			}
		}
	})

	t.Run("verdict", func(t *testing.T) {
		for _, tc := range fx.VerdictCases {
			t.Run(tc.Name, func(t *testing.T) {
				var decl scopeDeclaration
				if err := json.Unmarshal(tc.Scope, &decl); err != nil {
					t.Fatal(err)
				}
				var doc *resolvedScope
				if len(tc.Doc) > 0 && string(tc.Doc) != "null" {
					doc = &resolvedScope{}
					if err := json.Unmarshal(tc.Doc, doc); err != nil {
						t.Fatal(err)
					}
					if tc.UseMatchingHash {
						doc.MemberHash = memberHash(&decl)
					}
				}
				idx := newResolvedIndex(doc, &decl)
				err := scopeAdmitsTarget(&decl, tc.Management, idx, now, Identity{
					Project:  tc.Target.Project,
					Location: tc.Target.Location,
					Cluster:  tc.Target.Cluster,
				})
				got := err == nil
				if got != tc.Admitted {
					t.Fatalf("admitted=%v (err=%v), want %v", got, err, tc.Admitted)
				}
			})
		}
	})
}
