package capability

import (
	"encoding/json"
	"reflect"
	"testing"
)

// A child submission's depth (#9355): what the gateway stamped, and 1 for a
// block that names none (an older gateway's), names less than 1, or doesn't
// parse, so only a stamped 2 or more ever earns a grandchild's slot.
func TestDepthFromAuthorityReadsTheStampAndDefaultsToOne(t *testing.T) {
	for raw, want := range map[string]int{
		``: 1,
		`{"requester":{"backend":"trigger"},"grants":null}`:            1,
		`{"requester":{"backend":"trigger"},"depth":1,"grants":null}`:  1,
		`{"requester":{"backend":"trigger"},"depth":2,"grants":null}`:  2,
		`{"requester":{"backend":"trigger"},"depth":4,"grants":null}`:  4,
		`{"requester":{"backend":"trigger"},"depth":0,"grants":null}`:  1,
		`{"requester":{"backend":"trigger"},"depth":-3,"grants":null}`: 1,
		`{"depth":"2"}`: 1,
		`not json`:      1,
	} {
		if got := DepthFromAuthority(json.RawMessage(raw)); got != want {
			t.Errorf("DepthFromAuthority(%s) = %d, want %d", raw, got, want)
		}
	}
}

// An older dispatcher reads the block with the readers below and none of
// them knows the depth key: a block carrying one reads exactly as the same
// block without it, so a newer gateway's submission is admitted and placed
// as today.
func TestTheOtherAuthorityReadersIgnoreTheDepth(t *testing.T) {
	without := json.RawMessage(`{"requester":{"backend":"trigger","id":"sched"},"audience":{"conversation":"c","kind":"","roster":null,"rosterComplete":false},"via":{"taskId":"task-1","session":"s"},"childScript":"scan","grants":{"capability":{"key":"k","revision":3}}}`)
	with := json.RawMessage(`{"requester":{"backend":"trigger","id":"sched"},"audience":{"conversation":"c","kind":"","roster":null,"rosterComplete":false},"via":{"taskId":"task-1","session":"s"},"childScript":"scan","depth":2,"grants":{"capability":{"key":"k","revision":3}}}`)
	read := func(raw json.RawMessage) []any {
		backend, berr := RequesterBackendFromAuthority(raw)
		via, verr := ViaFromAuthority(raw)
		ref, present, rerr := RefFromAuthority(raw)
		script, serr := ChildScriptFromAuthority(raw)
		trig, terr := TriggerFromAuthority(raw)
		claims, cerr := RunClaimsFromAuthority(raw)
		return []any{backend, berr, via, verr, ref, present, rerr, script, serr, trig, terr, claims, cerr}
	}
	a, b := read(without), read(with)
	if !reflect.DeepEqual(a, b) {
		t.Fatalf("the depth key changed what a reader takes:\nwithout %v\nwith    %v", a, b)
	}
	if a[1] != nil || a[3] != nil || a[6] != nil || a[8] != nil || a[10] != nil || a[12] != nil {
		t.Fatalf("the reference block doesn't parse cleanly: %v", a)
	}
}
