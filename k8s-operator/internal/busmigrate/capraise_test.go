package busmigrate

import (
	"bytes"
	"context"
	"encoding/json"
	"reflect"
	"testing"
	"time"
)

// The raise refuses an age the operator never renders before it connects.
func TestCapRaiseRefusesAnAgeOutsideTheOperatorsBounds(t *testing.T) {
	t.Parallel()
	for _, v := range []string{"", "x", "1.5", "+604800", "604799", "31561201", "9223372037", "18447348874"} {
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

// The read-back compares every field the server sent, including ones this
// client's StreamConfig doesn't know, apart from the max age and what a
// server fills in on its own.
func TestTheCapRaiseReadBackComparesEveryField(t *testing.T) {
	t.Parallel()
	cfg := func(extra string) capRaiseConfig {
		var c capRaiseConfig
		if err := json.Unmarshal([]byte(`{"name":"KV_cap","max_age":0,"allow_msg_counter":false`+extra+`}`), &c); err != nil {
			t.Fatal(err)
		}
		return c
	}
	same := func(a, b capRaiseConfig) bool {
		t.Helper()
		x, err := capRaiseComparable(a)
		if err != nil {
			t.Fatal(err)
		}
		y, err := capRaiseComparable(b)
		if err != nil {
			t.Fatal(err)
		}
		return reflect.DeepEqual(x, y)
	}
	base := cfg("")
	if !same(base, cfg(`,"metadata":{"_nats.req.level":"1"}`)) || !same(base, cfg(`,"placement":{"cluster":""}`)) {
		t.Error("a server's own metadata or an empty placement counted as a change")
	}
	moved := cfg("")
	moved["max_age"] = json.RawMessage("604800000000000")
	if !same(base, moved) {
		t.Error("the max age counted as another field")
	}
	flipped := cfg("")
	flipped["allow_msg_counter"] = json.RawMessage("true")
	if same(base, flipped) {
		t.Error("a field this client doesn't know changed, and the read-back didn't see it")
	}
	if same(base, cfg(`,"placement":{"cluster":"c"}`)) {
		t.Error("a real placement counted as empty")
	}
}
