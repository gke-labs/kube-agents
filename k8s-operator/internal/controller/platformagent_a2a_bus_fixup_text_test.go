package controller

import (
	"strings"
	"testing"
)

// The bus hold's fix-up for a pin whose image never pulled: partition first,
// a check that the stuck pod never started, then the image set back and the
// pod deleted only once a recreated pod comes back on that image, and the
// partition reset at the end unless the operator's freeze owns it.
func checkBusFixUpOrder(t *testing.T, msg string) {
	t.Helper()
	steps := []string{
		"note the bus StatefulSet's spec.updateStrategy.rollingUpdate.partition",
		"never started",
		"roll forward",
		"status.currentRevision equals its status.updateRevision",
		"delete each stuck pod",
		"set the partition back to the value you noted",
		a2aBusRollFrozenAnnotation,
	}
	last := -1
	for _, s := range steps {
		i := strings.Index(msg, s)
		if i < 0 {
			t.Fatalf("message %q lacks %q", msg, s)
		}
		if i < last {
			t.Fatalf("message %q names %q out of order", msg, s)
		}
		last = i
	}
	if strings.Contains(msg, "hands back") {
		t.Fatalf("message %q claims the freeze hands the partition back", msg)
	}
}

// The older-image hold says what the record shows, not that the version ran,
// and names the fix-up for a pin that never pulled. It keeps its roll-forward
// advice for a version that did run.
func TestTheOlderImageHoldSaysWhatTheRecordShowsAndNamesTheFixUp(t *testing.T) {
	rec, _ := parseA2ABusServerVersion("2.15.0")
	d := a2aBusImageDecision{Refused: a2aBusImageOlder}
	msg := a2aBusImageHeldMessage("nats:2.14.10-alpine", d, &a2aBusVersionRecord{Version: rec}, nil)
	if strings.Contains(msg, "which the bus has run") {
		t.Fatalf("message %q says the recorded version ran; it should say what the record shows", msg)
	}
	if !strings.Contains(msg, "Upgrade the operator") {
		t.Fatalf("message %q lost its roll-forward advice", msg)
	}
	checkBusFixUpOrder(t, msg)
}
