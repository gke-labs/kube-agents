package main

import (
	"context"
	"crypto"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/hmac"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"math/big"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const (
	testIssuer   = "https://login.example.com"
	testAudience = "kube-agents-console"
	testRSAKid   = "rsa-1"
	testECKid    = "ec-1"
)

var testNow = time.Unix(1_800_000_000, 0)

// identityKeys is one RSA and one P-256 key and the key set that publishes both.
type identityKeys struct {
	rsa  *rsa.PrivateKey
	ec   *ecdsa.PrivateKey
	jwks []byte
}

func b64(b []byte) string { return base64.RawURLEncoding.EncodeToString(b) }

func newIdentityKeys(t *testing.T) *identityKeys {
	t.Helper()
	rsaKey, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	ecKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	set := map[string]any{"keys": []map[string]any{
		{"kty": "RSA", "kid": testRSAKid, "use": "sig", "n": b64(rsaKey.N.Bytes()), "e": b64(big.NewInt(int64(rsaKey.E)).Bytes())},
		{"kty": "EC", "kid": testECKid, "crv": "P-256", "x": b64(ecKey.X.FillBytes(make([]byte, 32))), "y": b64(ecKey.Y.FillBytes(make([]byte, 32)))},
	}}
	doc, err := json.Marshal(set)
	if err != nil {
		t.Fatal(err)
	}
	return &identityKeys{rsa: rsaKey, ec: ecKey, jwks: doc}
}

func validClaims() map[string]any {
	return map[string]any{
		"iss": testIssuer,
		"aud": testAudience,
		"sub": "person-1",
		"exp": testNow.Add(10 * time.Minute).Unix(),
	}
}

func signingInput(t *testing.T, header, claims map[string]any) string {
	t.Helper()
	h, err := json.Marshal(header)
	if err != nil {
		t.Fatal(err)
	}
	c, err := json.Marshal(claims)
	if err != nil {
		t.Fatal(err)
	}
	return b64(h) + "." + b64(c)
}

func (k *identityKeys) rs256(t *testing.T, kid string, claims map[string]any) string {
	t.Helper()
	input := signingInput(t, map[string]any{"alg": "RS256", "kid": kid}, claims)
	digest := sha256.Sum256([]byte(input))
	sig, err := rsa.SignPKCS1v15(rand.Reader, k.rsa, crypto.SHA256, digest[:])
	if err != nil {
		t.Fatal(err)
	}
	return input + "." + b64(sig)
}

func (k *identityKeys) es256(t *testing.T, kid string, claims map[string]any) string {
	t.Helper()
	input := signingInput(t, map[string]any{"alg": "ES256", "kid": kid}, claims)
	digest := sha256.Sum256([]byte(input))
	r, s, err := ecdsa.Sign(rand.Reader, k.ec, digest[:])
	if err != nil {
		t.Fatal(err)
	}
	sig := append(r.FillBytes(make([]byte, 32)), s.FillBytes(make([]byte, 32))...)
	return input + "." + b64(sig)
}

func writtenInVerifier(t *testing.T, keys *identityKeys, requiredClaims map[string][]string) *tokenVerifier {
	t.Helper()
	v, err := newTokenVerifier(&identityTokenConfig{
		Header:         "Authorization",
		Issuer:         testIssuer,
		Audiences:      []string{testAudience, "second-audience"},
		JWKS:           keys.jwks,
		RequiredClaims: requiredClaims,
	})
	if err != nil {
		t.Fatal(err)
	}
	v.now = func() time.Time { return testNow }
	return v
}

func TestATokenTheIssuerSignedForAnAudiencePasses(t *testing.T) {
	keys := newIdentityKeys(t)
	v := writtenInVerifier(t, keys, nil)
	for name, token := range map[string]string{
		"RS256":                 keys.rs256(t, testRSAKid, validClaims()),
		"ES256":                 keys.es256(t, testECKid, validClaims()),
		"with the Bearer word":  "Bearer " + keys.rs256(t, testRSAKid, validClaims()),
		"with the bearer word":  "bearer " + keys.es256(t, testECKid, validClaims()),
		"audience as a list":    keys.rs256(t, testRSAKid, with(validClaims(), "aud", []string{"other", "second-audience"})),
		"expired 20 s ago":      keys.rs256(t, testRSAKid, with(validClaims(), "exp", testNow.Add(-20*time.Second).Unix())),
		"not before 20 s ahead": keys.rs256(t, testRSAKid, with(validClaims(), "nbf", testNow.Add(20*time.Second).Unix())),
	} {
		t.Run(name, func(t *testing.T) {
			subject, err := v.verify(context.Background(), token)
			if err != nil {
				t.Fatalf("refused: %v", err)
			}
			if subject != "person-1" {
				t.Fatalf("subject = %q", subject)
			}
		})
	}
}

func with(claims map[string]any, key string, value any) map[string]any {
	claims[key] = value
	return claims
}

func without(claims map[string]any, key string) map[string]any {
	delete(claims, key)
	return claims
}

func TestEveryOtherTokenIsRefused(t *testing.T) {
	keys := newIdentityKeys(t)
	other := newIdentityKeys(t)
	v := writtenInVerifier(t, keys, nil)

	// The public key's bytes as a shared secret: the algorithm-confusion token.
	publicDER, err := x509.MarshalPKIXPublicKey(&keys.rsa.PublicKey)
	if err != nil {
		t.Fatal(err)
	}
	hsInput := signingInput(t, map[string]any{"alg": "HS256", "kid": testRSAKid}, validClaims())
	mac := hmac.New(sha256.New, publicDER)
	mac.Write([]byte(hsInput))
	hs256 := hsInput + "." + b64(mac.Sum(nil))

	noneToken := signingInput(t, map[string]any{"alg": "none", "kid": testRSAKid}, validClaims()) + "."
	// An ES256 header over an RSA key id, and the reverse.
	esOnRSA := keys.es256(t, testRSAKid, validClaims())
	rsOnEC := keys.rs256(t, testECKid, validClaims())
	ownKeyHeader := signingInput(t, map[string]any{"alg": "RS256", "jku": "https://attacker.example/keys", "jwk": map[string]any{"kty": "RSA"}}, validClaims())
	tampered := keys.rs256(t, testRSAKid, validClaims())
	tampered = tampered[:len(tampered)-4] + "AAAA"

	for name, token := range map[string]string{
		"no token":                   "",
		"the Bearer word alone":      "Bearer ",
		"text that is no token":      "not-a-token",
		"two segments":               "a.b",
		"expired 31 s ago":           keys.rs256(t, testRSAKid, with(validClaims(), "exp", testNow.Add(-31*time.Second).Unix())),
		"no expiry":                  keys.rs256(t, testRSAKid, without(validClaims(), "exp")),
		"not before 31 s ahead":      keys.rs256(t, testRSAKid, with(validClaims(), "nbf", testNow.Add(31*time.Second).Unix())),
		"not before that is text":    keys.rs256(t, testRSAKid, with(validClaims(), "nbf", "soon")),
		"not before beyond any date": keys.rs256(t, testRSAKid, with(validClaims(), "nbf", 1e20)),
		"expiry beyond any date":     keys.rs256(t, testRSAKid, with(validClaims(), "exp", 1e20)),
		"another audience":           keys.rs256(t, testRSAKid, with(validClaims(), "aud", "another-app")),
		"no audience":                keys.rs256(t, testRSAKid, without(validClaims(), "aud")),
		"another issuer":             keys.rs256(t, testRSAKid, with(validClaims(), "iss", "https://accounts.example.org")),
		"issuer with a slash more":   keys.rs256(t, testRSAKid, with(validClaims(), "iss", testIssuer+"/")),
		"signed by another RSA key":  other.rs256(t, testRSAKid, validClaims()),
		"signed by another EC key":   other.es256(t, testECKid, validClaims()),
		"a key id not published":     keys.rs256(t, "rsa-2", validClaims()),
		"no key id":                  keys.rs256(t, "", validClaims()),
		"the none algorithm":         noneToken,
		"HS256 with the public key":  hs256,
		"ES256 under an RSA key":     esOnRSA,
		"RS256 under a P-256 key":    rsOnEC,
		"its own key in the header":  ownKeyHeader + ".AAAA",
		"a changed signature":        tampered,
		"larger than a login token":  strings.Repeat("a", identityTokenMaxBytes+1),
		"a payload that is not JSON": b64([]byte(`{"alg":"RS256","kid":"rsa-1"}`)) + "." + b64([]byte("x")) + ".AAAA",
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := v.verify(context.Background(), token); !errors.Is(err, errTokenRefused) {
				t.Fatalf("err = %v, want a refusal", err)
			}
		})
	}
}

func TestRequiredClaims(t *testing.T) {
	keys := newIdentityKeys(t)
	v := writtenInVerifier(t, keys, map[string][]string{"hd": {"example.com", "example.org"}, "groups": {"platform"}})
	base := func() map[string]any {
		return with(with(validClaims(), "hd", "example.com"), "groups", []string{"dev", "platform"})
	}
	for _, tc := range []struct {
		name   string
		claims map[string]any
		pass   bool
	}{
		{"a listed value and a list entry", base(), true},
		{"the second listed value", with(base(), "hd", "example.org"), true},
		{"the list claim as one text", with(base(), "groups", "platform"), true},
		{"a claim missing", without(base(), "hd"), false},
		{"another value", with(base(), "hd", "example.net"), false},
		{"another case", with(base(), "hd", "Example.com"), false},
		{"a list without the entry", with(base(), "groups", []string{"dev"}), false},
		{"an empty list", with(base(), "groups", []string{}), false},
		{"an object", with(base(), "hd", map[string]any{"example.com": true}), false},
		{"null", with(base(), "hd", nil), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := v.verify(context.Background(), keys.rs256(t, testRSAKid, tc.claims))
			if tc.pass && err != nil {
				t.Fatalf("refused: %v", err)
			}
			if !tc.pass && !errors.Is(err, errTokenRefused) {
				t.Fatalf("err = %v, want a refusal", err)
			}
		})
	}
}

func TestARequiredClaimThatIsABooleanIsComparedAsWritten(t *testing.T) {
	keys := newIdentityKeys(t)
	v := writtenInVerifier(t, keys, map[string][]string{"email_verified": {"true"}})
	if _, err := v.verify(context.Background(), keys.rs256(t, testRSAKid, with(validClaims(), "email_verified", true))); err != nil {
		t.Fatalf("refused: %v", err)
	}
	if _, err := v.verify(context.Background(), keys.rs256(t, testRSAKid, with(validClaims(), "email_verified", false))); !errors.Is(err, errTokenRefused) {
		t.Fatalf("err = %v, want a refusal", err)
	}
}

// fetchingVerifier points a verifier at a key server; the TLS client is the
// test server's, and the clock is the test's.
func fetchingVerifier(t *testing.T, handler http.HandlerFunc) (*tokenVerifier, *time.Time) {
	t.Helper()
	return fetchingVerifierWith(t, handler, func(*identityTokenConfig) {})
}

// fetchingVerifierWith is fetchingVerifier with the config changed by edit
// before the verifier is built.
func fetchingVerifierWith(t *testing.T, handler http.HandlerFunc, edit func(*identityTokenConfig)) (*tokenVerifier, *time.Time) {
	t.Helper()
	srv := httptest.NewTLSServer(handler)
	t.Cleanup(srv.Close)
	cfg := &identityTokenConfig{
		Header:    "X-Login-Token",
		Issuer:    testIssuer,
		Audiences: []string{testAudience},
		JWKSURI:   srv.URL,
	}
	edit(cfg)
	v, err := newTokenVerifier(cfg)
	if err != nil {
		t.Fatal(err)
	}
	client := srv.Client()
	client.Timeout = identityFetchTimeout
	client.CheckRedirect = v.client.CheckRedirect
	v.client = client
	now := testNow
	v.now = func() time.Time { return now }
	return v, &now
}

func TestFetchedKeysAreCachedAndAnUnknownKeyIdRefetchesAtMostOnceAMinute(t *testing.T) {
	keys := newIdentityKeys(t)
	var fetches atomic.Int32
	v, now := fetchingVerifier(t, func(w http.ResponseWriter, _ *http.Request) {
		fetches.Add(1)
		_, _ = w.Write(keys.jwks)
	})
	good := keys.rs256(t, testRSAKid, validClaims())
	for range 3 {
		if _, err := v.verify(context.Background(), good); err != nil {
			t.Fatalf("refused: %v", err)
		}
	}
	if got := fetches.Load(); got != 1 {
		t.Fatalf("fetches = %d after three tokens under one key, want 1", got)
	}
	// Tokens naming a key the set does not hold, inside the same minute:
	// no further fetch, and no verdict against the token either.
	unknown := keys.rs256(t, "rotated", validClaims())
	for range 5 {
		if _, err := v.verify(context.Background(), unknown); !errors.Is(err, errTokenUnchecked) {
			t.Fatalf("err = %v, want unchecked", err)
		}
	}
	if got := fetches.Load(); got != 1 {
		t.Fatalf("fetches = %d inside the minute, want 1", got)
	}
	*now = now.Add(identityKeysMinRefresh)
	if _, err := v.verify(context.Background(), unknown); !errors.Is(err, errTokenRefused) {
		t.Fatalf("err = %v, want a refusal once a fresh set lacks the key", err)
	}
	if got := fetches.Load(); got != 2 {
		t.Fatalf("fetches = %d after the minute, want 2", got)
	}
}

func TestAKeySetThatCannotBeFetchedRefusesAndTheLastSetStaysInUse(t *testing.T) {
	keys := newIdentityKeys(t)
	var down atomic.Bool
	v, now := fetchingVerifier(t, func(w http.ResponseWriter, _ *http.Request) {
		if down.Load() {
			http.Error(w, "down", http.StatusBadGateway)
			return
		}
		_, _ = w.Write(keys.jwks)
	})
	good := keys.es256(t, testECKid, validClaims())

	down.Store(true)
	if _, err := v.verify(context.Background(), good); !errors.Is(err, errTokenUnchecked) {
		t.Fatalf("err = %v, want unchecked while no set was ever read", err)
	}
	down.Store(false)
	*now = now.Add(identityKeysMinRefresh)
	if _, err := v.verify(context.Background(), good); err != nil {
		t.Fatalf("refused once the key address answers: %v", err)
	}
	// Past the set's lifetime with the address down: the last set is used.
	down.Store(true)
	*now = now.Add(identityKeysTTL + time.Minute)
	fresh := keys.es256(t, testECKid, with(validClaims(), "exp", now.Add(time.Minute).Unix()))
	if _, err := v.verify(context.Background(), fresh); err != nil {
		t.Fatalf("refused under the last set: %v", err)
	}
}

func TestAKeySetAnswerIsBoundedAndARedirectIsNotFollowed(t *testing.T) {
	keys := newIdentityKeys(t)
	good := keys.rs256(t, testRSAKid, validClaims())

	large, _ := fetchingVerifier(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"keys":[],"pad":"` + strings.Repeat("a", identityKeysMaxBytes) + `"}`))
	})
	if _, err := large.verify(context.Background(), good); !errors.Is(err, errTokenUnchecked) {
		t.Fatalf("err = %v, want unchecked for a key set over the size limit", err)
	}

	elsewhere := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write(keys.jwks) }))
	t.Cleanup(elsewhere.Close)
	redirecting, _ := fetchingVerifier(t, func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, elsewhere.URL, http.StatusFound)
	})
	if _, err := redirecting.verify(context.Background(), good); !errors.Is(err, errTokenUnchecked) {
		t.Fatalf("err = %v, want unchecked for a key address that redirects", err)
	}
}

func TestATokenThatListsACriticalExtensionIsRefused(t *testing.T) {
	keys := newIdentityKeys(t)
	v := writtenInVerifier(t, keys, nil)
	input := signingInput(t, map[string]any{"alg": "RS256", "kid": testRSAKid, "crit": []string{"x-unknown"}}, validClaims())
	digest := sha256.Sum256([]byte(input))
	sig, err := rsa.SignPKCS1v15(rand.Reader, keys.rsa, crypto.SHA256, digest[:])
	if err != nil {
		t.Fatal(err)
	}
	if _, err := v.verify(context.Background(), input+"."+b64(sig)); !errors.Is(err, errTokenRefused) {
		t.Fatalf("err = %v, want a refusal", err)
	}
}

func TestAStaleSetAnswersUnderACachedKeyWhileTheRefetchRuns(t *testing.T) {
	keys := newIdentityKeys(t)
	hold := make(chan struct{})
	var fetches atomic.Int32
	v, now := fetchingVerifier(t, func(w http.ResponseWriter, _ *http.Request) {
		if fetches.Add(1) > 1 {
			<-hold
		}
		_, _ = w.Write(keys.jwks)
	})
	t.Cleanup(func() { close(hold) })
	if _, err := v.verify(context.Background(), keys.rs256(t, testRSAKid, validClaims())); err != nil {
		t.Fatalf("refused: %v", err)
	}
	*now = now.Add(identityKeysTTL + time.Minute)
	fresh := keys.rs256(t, testRSAKid, with(validClaims(), "exp", now.Add(time.Minute).Unix()))
	answered := make(chan error, 2)
	for range 2 {
		go func() {
			_, err := v.verify(context.Background(), fresh)
			answered <- err
		}()
	}
	for range 2 {
		select {
		case err := <-answered:
			if err != nil {
				t.Fatalf("refused under the cached key: %v", err)
			}
		case <-time.After(5 * time.Second):
			t.Fatal("a token under a cached key waited for the refetch")
		}
	}
}

func TestParseIdentityToken(t *testing.T) {
	if cfg, err := parseIdentityToken("  "); cfg != nil || err != nil {
		t.Fatalf("empty value: cfg=%v err=%v, want no setting", cfg, err)
	}
	valid := map[string]any{
		"header":    "Authorization",
		"issuer":    testIssuer,
		"audiences": []string{testAudience},
		"jwksUri":   "https://login.example.com/.well-known/jwks.json",
	}
	encode := func(change func(map[string]any)) string {
		doc := map[string]any{}
		for k, v := range valid {
			doc[k] = v
		}
		change(doc)
		b, err := json.Marshal(doc)
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	if _, err := parseIdentityToken(encode(func(map[string]any) {})); err != nil {
		t.Fatalf("the valid block is refused: %v", err)
	}
	if _, err := parseIdentityToken(encode(func(d map[string]any) {
		delete(d, "jwksUri")
		d["jwks"] = map[string]any{"keys": []any{}}
		d["requiredClaims"] = map[string][]string{"hd": {"example.com"}}
	})); err != nil {
		t.Fatalf("written-in keys with required claims are refused: %v", err)
	}
	for name, change := range map[string]func(map[string]any){
		"both jwksUri and jwks":          func(d map[string]any) { d["jwks"] = map[string]any{"keys": []any{}} },
		"neither jwksUri nor jwks":       func(d map[string]any) { delete(d, "jwksUri") },
		"an http issuer":                 func(d map[string]any) { d["issuer"] = "http://login.example.com" },
		"an http jwksUri":                func(d map[string]any) { d["jwksUri"] = "http://login.example.com/keys" },
		"a jwksUri with a user":          func(d map[string]any) { d["jwksUri"] = "https://u:p@login.example.com/keys" },
		"no audiences":                   func(d map[string]any) { d["audiences"] = []string{} },
		"an empty audience":              func(d map[string]any) { d["audiences"] = []string{""} },
		"a header with a space":          func(d map[string]any) { d["header"] = "X Login" },
		"a header with a colon":          func(d map[string]any) { d["header"] = "Authorization:" },
		"no header":                      func(d map[string]any) { delete(d, "header") },
		"a required claim with no value": func(d map[string]any) { d["requiredClaims"] = map[string][]string{"hd": {}} },
		"a required claim with no name":  func(d map[string]any) { d["requiredClaims"] = map[string][]string{"": {"x"}} },
		"a required claim with an empty value": func(d map[string]any) {
			d["requiredClaims"] = map[string][]string{"hd": {""}}
		},
		"a key the setting does not take": func(d map[string]any) { d["algorithms"] = []string{"none"} },
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := parseIdentityToken(encode(change)); err == nil {
				t.Fatal("accepted")
			}
		})
	}
	if _, err := parseIdentityToken("{"); err == nil {
		t.Fatal("text that is not JSON is accepted")
	}
}

func TestWrittenInKeysWithNoUsableKeyFailTheStart(t *testing.T) {
	for name, jwks := range map[string]string{
		"no keys":                 `{"keys":[]}`,
		"a key with no id":        `{"keys":[{"kty":"RSA","n":"AQAB","e":"AQAB"}]}`,
		"a short RSA key":         `{"keys":[{"kty":"RSA","kid":"k","n":"` + b64(make([]byte, 64)) + `","e":"AQAB"}]}`,
		"a point off the curve":   `{"keys":[{"kty":"EC","kid":"k","crv":"P-256","x":"` + b64(make([]byte, 32)) + `","y":"` + b64(make([]byte, 32)) + `"}]}`,
		"another curve":           `{"keys":[{"kty":"EC","kid":"k","crv":"P-384","x":"AA","y":"AA"}]}`,
		"an encryption key":       `{"keys":[{"kty":"RSA","kid":"k","use":"enc","n":"AQAB","e":"AQAB"}]}`,
		"a shared-secret key":     `{"keys":[{"kty":"oct","kid":"k","k":"AAAA"}]}`,
		"text that is no key set": `nope`,
	} {
		t.Run(name, func(t *testing.T) {
			_, err := newTokenVerifier(&identityTokenConfig{Header: "Authorization", Issuer: testIssuer, Audiences: []string{testAudience}, JWKS: json.RawMessage(jwks)})
			if err == nil {
				t.Fatal("accepted")
			}
		})
	}
}

// identitySetup is gatewaySetup with the login token check on.
func identitySetup(t *testing.T, keys *identityKeys) http.Handler {
	t.Helper()
	_, s := setupServer(t)
	s.cfg.GatewayHosts = map[string]bool{listedHostName: true}
	s.identity = writtenInVerifier(t, keys, nil)
	return s.routes()
}

func TestListedHostServesOnlyWithAValidToken(t *testing.T) {
	keys := newIdentityKeys(t)
	h := identitySetup(t, keys)
	logged := captureLog(t)

	req := gatewayGet(listedHostName, podPeer)
	req.Header.Set("Authorization", "Bearer "+keys.rs256(t, testRSAKid, validClaims()))
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("with a valid token: %d %s", rec.Code, rec.Body)
	}
	if !strings.Contains(logged.String(), `subject="person-1"`) {
		t.Fatalf("the request line lacks the subject: %s", logged)
	}

	for name, value := range map[string]string{
		"no token":         "",
		"an expired token": "Bearer " + keys.rs256(t, testRSAKid, with(validClaims(), "exp", testNow.Add(-time.Hour).Unix())),
	} {
		t.Run(name, func(t *testing.T) {
			logged.Reset()
			req := gatewayGet(listedHostName, podPeer)
			if value != "" {
				req.Header.Set("Authorization", value)
			}
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, req)
			if rec.Code != http.StatusForbidden {
				t.Fatalf("status = %d, want 403", rec.Code)
			}
			if !strings.Contains(rec.Body.String(), identityTokenSetting) {
				t.Fatalf("the refusal does not name the setting: %s", rec.Body)
			}
			if !strings.Contains(logged.String(), "reason=identity_token_refused") {
				t.Fatalf("the refusal is not logged: %s", logged)
			}
			if value != "" && strings.Contains(logged.String()+rec.Body.String(), strings.TrimPrefix(value, "Bearer ")) {
				t.Fatal("the token is in the log or the answer")
			}
		})
	}
}

func TestAPortForwardIsNotAskedForAToken(t *testing.T) {
	h := identitySetup(t, newIdentityKeys(t))
	req := httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/status", nil)
	req.RemoteAddr = "127.0.0.1:41000"
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
}

func TestTheReadinessPathIsNotAskedForAToken(t *testing.T) {
	h := identitySetup(t, newIdentityKeys(t))
	req := httptest.NewRequest(http.MethodGet, "http://10.8.1.9:8080"+gatewayReadyPath, nil)
	req.RemoteAddr = podPeer
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
}

func TestEveryRouteOnAListedHostNeedsTheToken(t *testing.T) {
	h := identitySetup(t, newIdentityKeys(t))
	for _, r := range registeredRoutes(t) {
		method, path := r[0], routePath(r[1])
		if path == "/healthz" || path == gatewayReadyPath {
			continue
		}
		// Every other guard is satisfied, so the token is what refuses.
		req := httptest.NewRequest(method, "http://"+listedHostName+path, strings.NewReader(`{}`))
		req.RemoteAddr = podPeer
		req.Header.Set(headerForwardedProto, "https")
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set(consoleHeader, consoleHeaderValue)
		req.Header.Set("Origin", "https://"+listedHostName)
		rec := serve(h, req)
		if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "identity_token_refused") {
			t.Errorf("%s %s without a token: %d %s", method, path, rec.Code, rec.Body)
		}
	}
}

func TestWithRefuseStaleKeysAnUnfetchableSetPastItsLifetimeChecksNothing(t *testing.T) {
	keys := newIdentityKeys(t)
	var down atomic.Bool
	v, now := fetchingVerifierWith(t, func(w http.ResponseWriter, _ *http.Request) {
		if down.Load() {
			http.Error(w, "down", http.StatusBadGateway)
			return
		}
		_, _ = w.Write(keys.jwks)
	}, func(cfg *identityTokenConfig) { cfg.RefuseStaleKeys = true })
	if _, err := v.verify(context.Background(), keys.es256(t, testECKid, validClaims())); err != nil {
		t.Fatalf("refused while the key address answers: %v", err)
	}
	down.Store(true)
	*now = now.Add(identityKeysTTL + time.Minute)
	fresh := keys.es256(t, testECKid, with(validClaims(), "exp", now.Add(time.Minute).Unix()))
	if _, err := v.verify(context.Background(), fresh); !errors.Is(err, errTokenUnchecked) {
		t.Fatalf("err = %v, want unchecked once the set is past its lifetime and cannot be refetched", err)
	}
}

func TestTheTokenLifetimeBoundAppliesOnlyWhenEnforced(t *testing.T) {
	keys := newIdentityKeys(t)
	twoHours := keys.rs256(t, testRSAKid, with(with(validClaims(), "iat", testNow.Unix()), "exp", testNow.Add(2*time.Hour).Unix()))
	tenMinutes := keys.rs256(t, testRSAKid, with(validClaims(), "iat", testNow.Unix()))
	verifier := func(enforce bool, maxLifetimeSeconds int) *tokenVerifier {
		t.Helper()
		v, err := newTokenVerifier(&identityTokenConfig{
			Header:             "Authorization",
			Issuer:             testIssuer,
			Audiences:          []string{testAudience},
			JWKS:               keys.jwks,
			MaxLifetimeSeconds: maxLifetimeSeconds,
			EnforceMaxLifetime: enforce,
		})
		if err != nil {
			t.Fatal(err)
		}
		v.now = func() time.Time { return testNow }
		return v
	}

	if _, err := verifier(false, 0).verify(context.Background(), twoHours); err != nil {
		t.Fatalf("not enforced: refused a two-hour token: %v", err)
	}
	if _, err := verifier(false, 300).verify(context.Background(), twoHours); err != nil {
		t.Fatalf("not enforced with maxLifetimeSeconds: refused a two-hour token: %v", err)
	}
	if _, err := verifier(true, 0).verify(context.Background(), twoHours); !errors.Is(err, errTokenRefused) {
		t.Fatalf("enforced with the default bound: err = %v, want a refusal of a two-hour token", err)
	}
	if _, err := verifier(true, 0).verify(context.Background(), tenMinutes); err != nil {
		t.Fatalf("enforced with the default bound: refused a ten-minute token: %v", err)
	}
	if _, err := verifier(true, 300).verify(context.Background(), tenMinutes); !errors.Is(err, errTokenRefused) {
		t.Fatalf("enforced with maxLifetimeSeconds 300: err = %v, want a refusal of a ten-minute token", err)
	}
	if _, err := verifier(true, 3*60*60).verify(context.Background(), twoHours); err != nil {
		t.Fatalf("enforced with maxLifetimeSeconds three hours: refused a two-hour token: %v", err)
	}
}

func TestMaxLifetimeSecondsAboveADayIsRefused(t *testing.T) {
	block := func(seconds int) string {
		return fmt.Sprintf(`{"header":"Authorization","issuer":%q,"audiences":[%q],"jwksUri":"https://login.example.com/jwks.json","maxLifetimeSeconds":%d}`, testIssuer, testAudience, seconds)
	}
	if _, err := parseIdentityToken(block(86400)); err != nil {
		t.Fatalf("a day: %v", err)
	}
	if _, err := parseIdentityToken(block(86401)); err == nil || !strings.Contains(err.Error(), "maxLifetimeSeconds") {
		t.Fatalf("a day and a second: err = %v, want a refusal naming maxLifetimeSeconds", err)
	}
}

func TestTheIdentitySwitchesAreReadFromTheEnvironment(t *testing.T) {
	env := func(values map[string]string) func(string) string {
		return func(name string) string { return values[name] }
	}
	cfg := &identityTokenConfig{}
	if err := applyIdentitySwitches(cfg, env(nil)); err != nil || cfg.EnforceMaxLifetime || cfg.RefuseStaleKeys {
		t.Fatalf("unset: cfg = %+v, err = %v; want both off", cfg, err)
	}
	if err := applyIdentitySwitches(cfg, env(map[string]string{envGatewayEnforceTokenMaxLifetime: "true", envGatewayRefuseStaleKeys: "true"})); err != nil || !cfg.EnforceMaxLifetime || !cfg.RefuseStaleKeys {
		t.Fatalf("true: cfg = %+v, err = %v; want both on", cfg, err)
	}
	for _, name := range []string{envGatewayEnforceTokenMaxLifetime, envGatewayRefuseStaleKeys} {
		if err := applyIdentitySwitches(&identityTokenConfig{}, env(map[string]string{name: "yes please"})); err == nil || !strings.Contains(err.Error(), name) {
			t.Fatalf("%s unreadable: err = %v, want a refusal naming it", name, err)
		}
		if err := applyIdentitySwitches(nil, env(map[string]string{name: "maybe"})); err == nil {
			t.Fatalf("%s unreadable without the block: want a refusal", name)
		}
	}
}
