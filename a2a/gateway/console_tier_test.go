package gateway

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"testing"
	"time"
)

// The gateway's own login check, which is the only path for a console turn
// above read (#9346), refuses every token that isn't the install's issuer,
// for its audience, current and signed by a key it trusts. Each refused one
// leaves the frame dropped, never the turn of the token's subject.
func TestTheGatewaysLoginCheckRefusesEveryOtherToken(t *testing.T) {
	keys := newCRKeys(t)
	other := newCRKeys(t) // a key pair the install doesn't trust, same key id
	enc := base64.RawURLEncoding.EncodeToString
	header, _ := json.Marshal(map[string]any{"alg": "none", "kid": crKid})
	body, _ := json.Marshal(map[string]any{"iss": crIssuer, "aud": crAudience, "sub": "alice", "iat": time.Now().Unix(), "exp": time.Now().Add(5 * time.Minute).Unix()})
	good := keys.token(t, "alice", nil)
	for name, tok := range map[string]string{
		"another issuer":        keys.token(t, "alice", map[string]any{"iss": "https://other.example.com"}),
		"another audience":      keys.token(t, "alice", map[string]any{"aud": "someone-else"}),
		"expired":               keys.token(t, "alice", map[string]any{"iat": time.Now().Add(-2 * time.Hour).Unix(), "exp": time.Now().Add(-time.Hour).Unix()}),
		"unsigned (alg none)":   enc(header) + "." + enc(body) + ".",
		"no signature part":     enc(header) + "." + enc(body),
		"an untrusted key":      other.token(t, "alice", nil),
		"a tampered good token": good[:len(good)-4] + "AAAA",
		"empty":                 "",
	} {
		if sub, err := keys.v.Verify(context.Background(), tok); err == nil || sub != "" {
			t.Errorf("%s: verified as %q", name, sub)
		}
	}
	if sub, err := keys.v.Verify(context.Background(), good); err != nil || sub != "alice" || keys.v.Issuer() != crIssuer {
		t.Fatalf("the good token: %q, %v (issuer %q)", sub, err, keys.v.Issuer())
	}
}
