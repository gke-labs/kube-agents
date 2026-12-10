package busmigrate

import (
	"bytes"
	"context"
	"testing"
	"time"
)

// The raise refuses an age the operator never renders before it connects.
func TestCapRaiseRefusesAnAgeOutsideTheOperatorsBounds(t *testing.T) {
	for _, v := range []string{"", "x", "1.5", "+604800", "604799", "31561201"} {
		var errOut bytes.Buffer
		if code := CapRaiseMain(context.Background(), []string{"--server", "nats://127.0.0.1:1", "--max-age-seconds", v}, &errOut); code != 2 {
			t.Errorf("--max-age-seconds=%q: exit %d, want 2 (%s)", v, code, errOut.String())
		}
	}
	if _, err := RaiseCapBucketAge(context.Background(), nil, CapRaiseMinAge-time.Second); err == nil {
		t.Error("a target under the floor was accepted")
	}
	if got := int64(CapRaiseMaxAge / time.Second); got != 31561200 {
		t.Errorf("the ceiling is %d s, want 31561200, the operator's highest bound", got)
	}
}
