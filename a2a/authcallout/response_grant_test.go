package authcallout

import (
	"strings"
	"testing"
	"time"
)

func responseGrantMap(entry string) []byte {
	return []byte(`{"version":"v1","identities":[` + entry + `]}`)
}

// An un-narrowed APP entry may answer the requests it receives: one reply
// each, within the expiry it names, and the minted user carries exactly that.
func TestAResponseGrantIsMintedAsWritten(t *testing.T) {
	m, err := ParseIdentityMap(responseGrantMap(`{"serviceAccount":"system:serviceaccount:ns:curator","user":"curator","account":"APP",
		"grants":{"publish":["a2a.x"],"subscribe":["a2a.memory.project"],"allowResponses":{"maxMsgs":1,"expiresSeconds":30}}}`))
	if err != nil {
		t.Fatalf("ParseIdentityMap: %v", err)
	}
	id, ok := m.Lookup("system:serviceaccount:ns:curator")
	if !ok {
		t.Fatal("entry not found")
	}
	p := permissionsFor(id.Grants)
	if p.Resp == nil || p.Resp.MaxMsgs != 1 || p.Resp.Expires != 30*time.Second {
		t.Fatalf("Resp = %+v, want one reply within 30s", p.Resp)
	}
}

// An entry that names no response permission gets none: the field is the
// only way to the server's allow-responses.
func TestNoResponseGrantMintsNoResponsePermission(t *testing.T) {
	if p := permissionsFor(Grants{Publish: []string{"a"}, Subscribe: []string{"b"}}); p.Resp != nil {
		t.Fatalf("Resp = %+v, want none", p.Resp)
	}
}

// A response permission anywhere but an un-narrowed APP entry, or wider than
// one reply within MaxResponseExpirySeconds, refuses the map.
func TestAResponseGrantIsRefusedOutsideItsShape(t *testing.T) {
	grants := func(resp string) string {
		return `"grants":{"publish":["a2a.x"],"subscribe":["s.>"],"allowResponses":` + resp + `}`
	}
	cases := map[string]struct{ entry, want string }{
		"two replies": {
			`{"serviceAccount":"system:serviceaccount:ns:c","user":"c","account":"APP",` + grants(`{"maxMsgs":2,"expiresSeconds":30}`) + `}`,
			"exactly 1 is allowed",
		},
		"unlimited replies": {
			`{"serviceAccount":"system:serviceaccount:ns:c","user":"c","account":"APP",` + grants(`{"maxMsgs":-1,"expiresSeconds":30}`) + `}`,
			"exactly 1 is allowed",
		},
		"no reply count": {
			`{"serviceAccount":"system:serviceaccount:ns:c","user":"c","account":"APP",` + grants(`{"expiresSeconds":30}`) + `}`,
			"exactly 1 is allowed",
		},
		"no expiry": {
			`{"serviceAccount":"system:serviceaccount:ns:c","user":"c","account":"APP",` + grants(`{"maxMsgs":1}`) + `}`,
			"between 1 and 60",
		},
		"a long expiry": {
			`{"serviceAccount":"system:serviceaccount:ns:c","user":"c","account":"APP",` + grants(`{"maxMsgs":1,"expiresSeconds":61}`) + `}`,
			"between 1 and 60",
		},
		"the control account": {
			`{"serviceAccount":"system:serviceaccount:ns:c","user":"c","account":"TRUSTED",` + grants(`{"maxMsgs":1,"expiresSeconds":30}`) + `}`,
			`only an entry in "APP"`,
		},
		"a pod-narrowed entry": {
			`{"serviceAccount":"system:serviceaccount:ns:c","user":"c","account":"APP","narrowing":"pod","grants":{"allowResponses":{"maxMsgs":1,"expiresSeconds":30}}}`,
			"may not carry allowResponses",
		},
		"the dispatcher's entry": {
			`{"serviceAccount":"system:serviceaccount:ns:c","user":"c","account":"TRUSTED","narrowing":"dispatcher",` + grants(`{"maxMsgs":1,"expiresSeconds":30}`) + `}`,
			"may not carry allowResponses",
		},
		"an unknown key": {
			`{"serviceAccount":"system:serviceaccount:ns:c","user":"c","account":"APP",` + grants(`{"maxMsgs":1,"expiresSeconds":30,"maxBytes":1}`) + `}`,
			"unknown field",
		},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			_, err := ParseIdentityMap(responseGrantMap(tc.entry))
			if err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("err = %v, want %q", err, tc.want)
			}
		})
	}
}
