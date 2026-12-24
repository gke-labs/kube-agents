package controller

import (
	"slices"
	"strings"
	"testing"
)

// shippedMarkerSince is the release whose agent image first carries both
// halves of the yield mark (#9913 and #10662); the tests below are written
// against it.
const shippedMarkerSince = "0.62.0"

func TestTheShippedMarkerSinceIsThatRelease(t *testing.T) {
	if hermesCronMarkerSince != shippedMarkerSince {
		t.Fatalf("hermesCronMarkerSince is %q; the release whose agent image first carries #9913 and #10662 is %s", hermesCronMarkerSince, shippedMarkerSince)
	}
	if _, _, ok := hermesCronRowRelease(hermesCronMarkerSince); !ok {
		t.Fatalf("hermesCronMarkerSince %q names no release (X.Y.0)", hermesCronMarkerSince)
	}
}

// With the shipped marker and no gate row live yet, nothing is marked on any
// release, on the agent's roster or on a profile's map: setting the marker
// turns on no mark by itself. When a gate row goes live, its own pull request
// takes this test over.
func TestTheShippedMarkerMarksNothingWithoutALiveRow(t *testing.T) {
	for id, gate := range hermesCronGates {
		if gate.liveSince != "" {
			t.Fatalf("gate row %s is live since %s: this test holds only while none is; update it with that row", id, gate.liveSince)
		}
	}
	savedThis := hermesCronThisRelease
	t.Cleanup(func() { hermesCronThisRelease = savedThis })
	profiles := map[string][]string{"fleet-audit": {"a-job"}}
	for _, this := range []string{"0.62.0", "0.63.0", "0.90.0"} {
		hermesCronThisRelease = func() string { return this }
		if got := hermesCronMarked(slices.Clone(hermesCronShippedRoster)); len(got) != 0 {
			t.Errorf("release %s marks %v with no gate row live", this, got)
		}
		for p, ids := range hermesCronMarkedProfiles(profiles, nil) {
			if len(ids) != 0 {
				t.Errorf("release %s marks %v on profile %s", this, ids, p)
			}
		}
	}
}

// The shipped marker against one replaced gate row: the release after the
// marker marks a job live since it; the marker's own release doesn't (a
// rollback from it lands on 0.61.0, whose agent image can't honour the mark);
// a row going live in this release isn't marked in it; and a live row whose
// replacement went live before the marker is refused.
func TestTheShippedMarkerSinceMarksFromTheReleaseAfterIt(t *testing.T) {
	const row = "compliance-audit"
	for _, tc := range []struct {
		this, liveSince string
		want            bool
	}{
		{"0.63.0", shippedMarkerSince, true},
		{shippedMarkerSince, shippedMarkerSince, false},
		{"0.63.0", "0.63.0", false},
	} {
		withMarkRelease(t, tc.this, hermesCronMarkerSince, row, tc.liveSince)
		if got := slices.Contains(hermesCronMarked([]string{row}), row); got != tc.want {
			t.Errorf("release %s, row live since %s: marked %v, want %v", tc.this, tc.liveSince, got, tc.want)
		}
	}
	live := builtinSchedule{Name: row, ReplacesHermes: true}
	withMarkRelease(t, "0.63.0", hermesCronMarkerSince, row, "0.61.0")
	if got := strings.Join(hermesCronLiveRowProblems([]builtinSchedule{live}), "; "); !strings.Contains(got, "before "+shippedMarkerSince+" honours the yield mark") {
		t.Errorf("a row live since 0.61.0 isn't refused against the shipped marker: %q", got)
	}
	withMarkRelease(t, "0.63.0", hermesCronMarkerSince, row, shippedMarkerSince)
	if got := hermesCronLiveRowProblems([]builtinSchedule{live}); len(got) != 0 {
		t.Errorf("a row live since the shipped marker is refused: %v", got)
	}
}
