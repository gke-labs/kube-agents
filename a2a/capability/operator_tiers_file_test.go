package capability

import (
	"os"
	"path/filepath"
	"testing"
)

// TestTheOperatorsTiersFileStillParses: the tiers.json the operator renders
// from Tiers that carry permissions (written by the operator's
// TestTheTiersFileIsUnchangedByPermissions) is one this parser accepts. The
// permissions go to tier-permissions.json instead: this parser refuses
// unknown fields, so a tiers.json carrying them would be dropped whole by a
// component that hasn't rolled yet.
func TestTheOperatorsTiersFileStillParses(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("testdata", "operator-tiers.json"))
	if err != nil {
		t.Fatal(err)
	}
	defs, err := ParseTierFile(raw)
	if err != nil {
		t.Fatalf("ParseTierFile refused the operator's tiers.json: %v", err)
	}
	got := map[string]TierMode{}
	for _, d := range defs {
		got[d.Name] = d.Mode
	}
	want := map[string]TierMode{"auditor": "interactive", "nightly": "unattended", "oncall": "interactive", "sre": "interactive"}
	if len(got) != len(want) {
		t.Fatalf("parsed %v, want %v", got, want)
	}
	for name, mode := range want {
		if got[name] != mode {
			t.Errorf("tier %s parsed at %q, want %q", name, got[name], mode)
		}
	}
}
