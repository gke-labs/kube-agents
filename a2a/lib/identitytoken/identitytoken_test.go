package identitytoken

import (
	"context"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"math/big"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"
)

// The web console's own tests (a2a/cmd/web-console/identitytoken_test.go) pin
// every check this package shares with it. These cover what the A2A gateway
// adds: refusing under a stale key set, and a bound on a token's lifetime.

const (
	tIssuer   = "https://login.example.com"
	tAudience = "kube-agents-gateway"
	tKid      = "k1"
)

var tNow = time.Date(2026, 12, 11, 12, 0, 0, 0, time.UTC)

func b64(b []byte) string { return base64.RawURLEncoding.EncodeToString(b) }

func newKey(t *testing.T) (*rsa.PrivateKey, []byte) {
	t.Helper()
	k, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	doc, err := json.Marshal(map[string]any{"keys": []map[string]any{
		{"kty": "RSA", "kid": tKid, "use": "sig", "n": b64(k.N.Bytes()), "e": b64(big.NewInt(int64(k.E)).Bytes())},
	}})
	if err != nil {
		t.Fatal(err)
	}
	return k, doc
}

func sign(t *testing.T, k *rsa.PrivateKey, claims map[string]any) string {
	t.Helper()
	h, _ := json.Marshal(map[string]any{"alg": "RS256", "kid": tKid})
	c, _ := json.Marshal(claims)
	input := b64(h) + "." + b64(c)
	digest := sha256.Sum256([]byte(input))
	sig, err := rsa.SignPKCS1v15(rand.Reader, k, crypto.SHA256, digest[:])
	if err != nil {
		t.Fatal(err)
	}
	return input + "." + b64(sig)
}

func claims(issued, expires time.Time) map[string]any {
	return map[string]any{"iss": tIssuer, "aud": tAudience, "sub": "person-1", "iat": issued.Unix(), "exp": expires.Unix()}
}

// A key set fetched once, then unreachable: past KeysTTL the gateway's
// verifier refuses every token as unchecked, where the web console's
// (KeepStaleKeys) goes on checking under the old set.
func TestAStaleKeySetThatCannotBeRefetchedChecksNothingWithoutKeepStaleKeys(t *testing.T) {
	key, doc := newKey(t)
	var up atomic.Bool
	up.Store(true)
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		if !up.Load() {
			http.Error(w, "down", http.StatusServiceUnavailable)
			return
		}
		_, _ = w.Write(doc)
	}))
	defer srv.Close()
	for _, keep := range []bool{false, true} {
		now := tNow
		cfg := &Config{Issuer: tIssuer, Audiences: []string{tAudience}, JWKSURI: srv.URL + "/jwks"}
		if err := cfg.Validate(); err != nil {
			t.Fatal(err)
		}
		v, err := New(cfg, Options{Now: func() time.Time { return now }, Client: srv.Client, KeepStaleKeys: keep})
		if err != nil {
			t.Fatal(err)
		}
		up.Store(true)
		if _, err := v.Verify(context.Background(), sign(t, key, claims(now, now.Add(5*time.Minute)))); err != nil {
			t.Fatalf("keep=%v: a fresh set refused a good token: %v", keep, err)
		}
		up.Store(false)
		now = tNow.Add(KeysTTL + time.Hour)
		_, err = v.Verify(context.Background(), sign(t, key, claims(now, now.Add(5*time.Minute))))
		switch {
		case keep && err != nil:
			t.Errorf("keep=true: the stale set refused a good token: %v", err)
		case !keep && !errors.Is(err, ErrUnchecked):
			t.Errorf("keep=false: a stale set that cannot be refetched checked a token (err %v); want ErrUnchecked", err)
		}
	}
}

func TestATokenLivingLongerThanMaxLifetimeIsRefused(t *testing.T) {
	key, doc := newKey(t)
	cfg := &Config{Issuer: tIssuer, Audiences: []string{tAudience}, JWKS: doc}
	v, err := New(cfg, Options{Now: func() time.Time { return tNow }, MaxLifetime: 10 * time.Minute})
	if err != nil {
		t.Fatal(err)
	}
	for name, c := range map[string]map[string]any{
		"issued for an hour":   claims(tNow.Add(-time.Minute), tNow.Add(59*time.Minute)),
		"no iat, an hour left": func() map[string]any { m := claims(tNow, tNow.Add(time.Hour)); delete(m, "iat"); return m }(),
	} {
		if _, err := v.Verify(context.Background(), sign(t, key, c)); !errors.Is(err, ErrRefused) {
			t.Errorf("%s: err = %v, want ErrRefused", name, err)
		}
	}
	if sub, err := v.Verify(context.Background(), sign(t, key, claims(tNow.Add(-time.Minute), tNow.Add(5*time.Minute)))); err != nil || sub != "person-1" {
		t.Errorf("a token inside the bound: sub %q, err %v", sub, err)
	}
}

func TestValidateRefusesASettingNoTokenCanBeCheckedAgainst(t *testing.T) {
	for name, c := range map[string]Config{
		"http issuer":       {Issuer: "http://x", Audiences: []string{"a"}, JWKSURI: "https://x/j"},
		"no audience":       {Issuer: tIssuer, JWKSURI: "https://x/j"},
		"both key sources":  {Issuer: tIssuer, Audiences: []string{"a"}, JWKSURI: "https://x/j", JWKS: json.RawMessage(`{"keys":[]}`)},
		"neither":           {Issuer: tIssuer, Audiences: []string{"a"}},
		"empty claim value": {Issuer: tIssuer, Audiences: []string{"a"}, JWKSURI: "https://x/j", RequiredClaims: map[string][]string{"hd": {""}}},
	} {
		c := c
		if err := c.Validate(); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}
