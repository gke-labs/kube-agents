package capability

import (
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// The broker reads the tiers file in Python (agents/platform/scripts/
// tier_modes.py) to learn a tier's mode, and must read it as ParseTierFile and
// LoadTiers do. These fixtures are how: each case is a tiers file and the mode
// every tier it lists must have once the file is loaded (null: none).
// TestTierFileFixtures loads each here, and test_tier_modes.py loads each
// there, so a change to either reader that moves a tier's mode fails one of
// them.
const tierFileFixturesPath = "testdata/tier_file_fixtures.json"

type tierFileFixtures struct {
	Comment string            `json:"comment"`
	Cases   []tierFileFixture `json:"cases"`
}

type tierFileFixture struct {
	Name       string `json:"name"`
	File       string `json:"file"`
	FileBase64 string `json:"file_base64"`
	Missing    bool   `json:"missing"`
	// Modes is each tier's mode once the file is loaded: interactive,
	// unattended, or null for a tier with none.
	Modes map[string]*string `json:"modes"`
}

// tierModeOf is a tier's mode in the table in force, as a profile tier's
// verb set says it: "" when it is no profile tier.
func tierModeOf(tier string) string {
	switch {
	case !IsProfileTier(Tier(tier)):
		return ""
	case IsInteractiveProfileTier(Tier(tier)):
		return string(TierModeInteractive)
	default:
		return string(TierModeUnattended)
	}
}

func TestTierFileFixtures(t *testing.T) {
	restoreTiers(t)
	raw, err := os.ReadFile(tierFileFixturesPath)
	if err != nil {
		t.Fatal(err)
	}
	var doc tierFileFixtures
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if len(doc.Cases) < 30 {
		t.Fatalf("%d cases; the fixture file looks truncated", len(doc.Cases))
	}
	for _, c := range doc.Cases {
		t.Run(c.Name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "tiers.json")
			if !c.Missing {
				content := []byte(c.File)
				if c.FileBase64 != "" {
					if content, err = base64.StdEncoding.DecodeString(c.FileBase64); err != nil {
						t.Fatal(err)
					}
				}
				if err := os.WriteFile(path, content, 0o600); err != nil {
					t.Fatal(err)
				}
			}
			_, _ = LoadTierFile(path)
			if len(c.Modes) == 0 {
				t.Fatal("the case lists no tier")
			}
			for tier, want := range c.Modes {
				w := ""
				if want != nil {
					w = *want
				}
				if got := tierModeOf(tier); got != w {
					t.Errorf("tier %q: mode %q, want %q", tier, got, w)
				}
			}
		})
	}
}
