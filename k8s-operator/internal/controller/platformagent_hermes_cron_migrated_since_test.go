package controller

import (
	"encoding/json"
	"reflect"
	"testing"
)

// shippedMigratedSince is the release whose operator first fires a migrated
// schedule (#10435); the time-zone release is the same one, since
// spec.timeZone shipped earlier (#10288).
const shippedMigratedSince = "0.67.0"

func TestTheShippedMigratedAndTimeZoneSincesAreThatRelease(t *testing.T) {
	for name, got := range map[string]string{"hermesCronMigratedSince": hermesCronMigratedSince, "hermesCronTimeZoneSince": hermesCronTimeZoneSince} {
		if got != shippedMigratedSince {
			t.Errorf("%s is %q; the release whose operator first fires a migrated schedule is %s (change shippedMigratedSince with it if that's deliberate)", name, got, shippedMigratedSince)
		}
		if _, _, ok := hermesCronRowRelease(got); !ok {
			t.Errorf("%s %q names no release (X.Y.0)", name, got)
		}
	}
}

// With the shipped values and the profiles map readable, migrated jobs settle
// and zoned ones are marked from the release after 0.67.0, never in it.
func TestTheShippedMigratedSincesTakeEffectTheReleaseAfter(t *testing.T) {
	yield := map[string][]string{"alice": {"j1", "j2"}}
	zoned := map[string]map[string]bool{"alice": {"j2": true}}
	for _, tc := range []struct {
		this    string
		settled bool
		marks   []string
	}{
		{"0.67.0", false, []string{}},
		{"0.68.0", true, []string{"j1", "j2"}},
	} {
		t.Run(tc.this, func(t *testing.T) {
			withProfileReleases(t, tc.this, hermesCronMarkerSince, "0.60.0", hermesCronMigratedSince)
			if got := hermesCronMigratedFiringSettled(); got != tc.settled {
				t.Errorf("release %s: settled = %v, want %v", tc.this, got, tc.settled)
			}
			if got := hermesCronMarkedProfiles(yield, zoned)["alice"]; !reflect.DeepEqual(got, tc.marks) {
				t.Errorf("release %s: marks = %v, want %v", tc.this, got, tc.marks)
			}
		})
	}
}

// With the profiles map still unread (hermesCronProfilesSince unset, as it
// ships), nothing migrated is written or marked on any release.
func TestTheShippedMigratedSincesTurnNothingOnWithoutTheProfilesMap(t *testing.T) {
	if hermesCronProfilesSince != "" {
		t.Fatalf("hermesCronProfilesSince is %q: this test holds only while it is unset; update it with that change", hermesCronProfilesSince)
	}
	for _, this := range []string{"0.67.0", "0.68.0", "0.90.0"} {
		withProfileReleases(t, this, hermesCronMarkerSince, hermesCronProfilesSince, hermesCronMigratedSince)
		if hermesCronProfilesWritable() {
			t.Errorf("release %s writes the profiles map with no reader release", this)
		}
		for p, ids := range hermesCronMarkedProfiles(map[string][]string{"alice": {"j1"}}, map[string]map[string]bool{"alice": {"j1": true}}) {
			if len(ids) != 0 {
				t.Errorf("release %s marks %v on %s", this, ids, p)
			}
		}
		cm, err := hermesCronYieldConfigMap(hermesCronAgent(hermesCronOff, 3), []string{"compliance-audit"}, map[string][]string{"alice": {"j1"}}, map[string]map[string]bool{"alice": {"j1": true}})
		if err != nil {
			t.Fatal(err)
		}
		var doc map[string]any
		if err := json.Unmarshal([]byte(cm.Data[hermesCronYieldKey]), &doc); err != nil {
			t.Fatalf("release %s: the yield list doesn't parse: %v", this, err)
		}
		if _, has := doc["profiles"]; has || doc["version"] != float64(1) {
			t.Errorf("release %s renders version %v with profiles %v; want version 1 with no profiles map", this, doc["version"], doc["profiles"])
		}
	}
}
