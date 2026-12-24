package lib

import (
	"math"
	"testing"
)

// A report cursor round-trips every revision, and the ask carries it (#10223).
func TestAConsoleReportCursorRoundTrips(t *testing.T) {
	for _, rev := range []uint64{1, 9, 10, 123456789, math.MaxUint64} {
		got, err := ParseConsoleReportCursor(FormatConsoleReportCursor(rev))
		if err != nil || got != rev {
			t.Errorf("revision %d: parsed %d, %v", rev, got, err)
		}
	}
	ask, err := DecodeConsoleReadAsk([]byte(`{"token":"x","before":"r1.42"}`))
	if err != nil || ask.Before != "r1.42" {
		t.Fatalf("an ask with before: %+v, %v", ask, err)
	}
}
