package gateway

import (
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"os"
	"testing"
	"time"
)

type resolvedScopeParityFixture struct {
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

func TestResolvedScopeParityVectors(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile("testdata/resolved-scope-parity.json")
	if err != nil {
		t.Fatal(err)
	}
	var fx resolvedScopeParityFixture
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
		logger := slog.New(slog.NewTextHandler(io.Discard, nil))
		for _, tc := range fx.VerdictCases {
			t.Run(tc.Name, func(t *testing.T) {
				decl := scopeFrom(t, string(tc.Scope))
				var doc *resolvedScope
				if len(tc.Doc) > 0 && string(tc.Doc) != "null" {
					doc = &resolvedScope{}
					if err := json.Unmarshal(tc.Doc, doc); err != nil {
						t.Fatal(err)
					}
					if tc.UseMatchingHash {
						doc.MemberHash = memberHash(decl)
					}
				}
				g := &Gateway{cfg: &Config{ManagementProject: tc.Management}, log: logger}
				verdict := g.scopeVerdict(decl, newResolvedIndex(doc, decl), true, now)
				err := verdict(clusterTarget{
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
