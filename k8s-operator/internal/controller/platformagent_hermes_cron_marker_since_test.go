package controller

import (
	"slices"
	"testing"
)

// The shipped marker release names a release, and every removal prerequisite
// it is held to sees it.
func TestTheShippedMarkerSinceIsARelease(t *testing.T) {
	if _, _, ok := hermesCronRowRelease(hermesCronMarkerSince); !ok {
		t.Fatalf("hermesCronMarkerSince %q names no release (X.Y.0)", hermesCronMarkerSince)
	}
}

// With the shipped marker and no gate row live yet, nothing is marked on any
// release: setting the marker turns on no mark by itself.
func TestTheShippedMarkerMarksNothingWithoutALiveRow(t *testing.T) {
	savedThis := hermesCronThisRelease
	t.Cleanup(func() { hermesCronThisRelease = savedThis })
	for id, gate := range hermesCronGates {
		if gate.liveSince != "" {
			t.Skipf("gate row %s is live since %s; this test holds only while none is", id, gate.liveSince)
		}
	}
	for _, this := range []string{"0.62.0", "0.63.0", "0.90.0"} {
		hermesCronThisRelease = func() string { return this }
		if got := hermesCronMarked(slices.Clone(hermesCronShippedRoster)); len(got) != 0 {
			t.Errorf("release %s marks %v with no gate row live", this, got)
		}
	}
}

// The shipped marker, unchanged, against one replaced gate row live since it:
// the release after marks the job; the marker's own release doesn't (a
// rollback from it lands on 0.61.0, whose agent image can't honour the mark);
// and a row live before the marker is refused.
func TestTheShippedMarkerSinceMarksFromTheReleaseAfterIt(t *testing.T) {
	const row = "compliance-audit"
	marker := hermesCronMarkerSince
	for _, tc := range []struct {
		this, liveSince string
		want            bool
	}{
		{"0.63.0", marker, true},
		{marker, marker, false},
		{"0.63.0", "0.63.0", false},
	} {
		withMarkRelease(t, tc.this, marker, row, tc.liveSince)
		if got := slices.Contains(hermesCronMarked([]string{row}), row); got != tc.want {
			t.Errorf("release %s, row live since %s, marker %s: marked %v, want %v", tc.this, tc.liveSince, marker, got, tc.want)
		}
	}
	if marker != "0.62.0" {
		t.Fatalf("hermesCronMarkerSince is %q; the release whose agent image first carries #9913 and #10662 is 0.62.0", marker)
	}
}
