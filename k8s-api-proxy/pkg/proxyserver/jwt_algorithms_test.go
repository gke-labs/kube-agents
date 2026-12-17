package proxyserver

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/rsa"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"sync/atomic"
	"testing"
	"time"

	"github.com/go-jose/go-jose/v4"
	"github.com/go-jose/go-jose/v4/jwt"
)

const (
	testAlgRSAKeyID = "rsa-1"
	testAlgECKeyID  = "ec-1"
	testAlgRSABits  = 2048
	testAlgSubject  = "agent-1"
)

// signatureAlgorithmsError is how every refusal of a --jwt-signature-algorithms value
// starts: the flag, its environment variable and the value as it was read.
func signatureAlgorithmsError(value string) string {
	return fmt.Sprintf("--%s (or %s) %q", jwtSignatureAlgorithmsFlag, jwtSignatureAlgorithmsEnv, value)
}

// algorithmIssuer is an issuer that signs with RS256 and with ES256, each under its own
// key, and serves its metadata and both keys over TLS. served counts the requests its
// server got, so a test can tell a token refused before any key set lookup.
type algorithmIssuer struct {
	t       *testing.T
	srv     *httptest.Server
	signers map[jose.SignatureAlgorithm]jose.Signer
	caFile  string
	seq     atomic.Int64
	served  atomic.Int32
}

func newAlgorithmIssuer(t *testing.T) *algorithmIssuer {
	t.Helper()
	rsaKey, err := rsa.GenerateKey(rand.Reader, testAlgRSABits)
	if err != nil {
		t.Fatal(err)
	}
	ecKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	is := &algorithmIssuer{t: t, signers: map[jose.SignatureAlgorithm]jose.Signer{}}
	for _, k := range []struct {
		alg jose.SignatureAlgorithm
		kid string
		key any
	}{
		{jose.RS256, testAlgRSAKeyID, rsaKey},
		{jose.ES256, testAlgECKeyID, ecKey},
	} {
		signer, err := jose.NewSigner(jose.SigningKey{Algorithm: k.alg, Key: k.key},
			(&jose.SignerOptions{}).WithType("JWT").WithHeader(jose.HeaderKey("kid"), k.kid))
		if err != nil {
			t.Fatal(err)
		}
		is.signers[k.alg] = signer
	}
	keySet := jose.JSONWebKeySet{Keys: []jose.JSONWebKey{
		{Key: &rsaKey.PublicKey, KeyID: testAlgRSAKeyID, Algorithm: string(jose.RS256), Use: "sig"},
		{Key: &ecKey.PublicKey, KeyID: testAlgECKeyID, Algorithm: string(jose.ES256), Use: "sig"},
	}}
	is.srv = httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		is.served.Add(1)
		w.Header().Set("Content-Type", testContentJSON)
		switch r.URL.Path {
		case testJWTMetadataPath:
			_ = json.NewEncoder(w).Encode(map[string]string{"issuer": is.srv.URL, "jwks_uri": is.srv.URL + testJWTKeySetPath})
		case testJWTKeySetPath:
			_ = json.NewEncoder(w).Encode(keySet)
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(is.srv.Close)
	is.caFile = filepath.Join(t.TempDir(), "issuer-ca.crt")
	block := &pem.Block{Type: "CERTIFICATE", Bytes: is.srv.Certificate().Raw}
	if err := os.WriteFile(is.caFile, pem.EncodeToMemory(block), 0o600); err != nil {
		t.Fatal(err)
	}
	return is
}

// sign returns a token the proxy would admit but for its algorithm. Each is distinct.
func (is *algorithmIssuer) sign(alg jose.SignatureAlgorithm) string {
	is.t.Helper()
	now := time.Now()
	raw, err := jwt.Signed(is.signers[alg]).Claims(map[string]any{
		"iss": is.srv.URL,
		"sub": testAlgSubject,
		"aud": testJWTAudience,
		"iat": now.Unix(),
		"exp": now.Add(testJWTTTL).Unix(),
		"jti": fmt.Sprintf("token-%d", is.seq.Add(1)),
	}).Serialize()
	if err != nil {
		is.t.Fatal(err)
	}
	return raw
}

func (is *algorithmIssuer) jwtArgs(upstreamURL string, more ...string) []string {
	return append([]string{
		"--upstream-url=" + upstreamURL,
		"--jwt-issuer=" + is.srv.URL,
		"--jwt-audiences=" + testJWTAudience,
		"--jwt-ca-file=" + is.caFile,
		"--cache-max-bytes=0",
	}, more...)
}

// --jwt-signature-algorithms decides which algorithms the binary's JWT authenticator
// accepts, alone and in a chain. Unset, it is the library's default set, RS256 and ES256,
// as before the flag existed. A token signed with an algorithm outside the set is refused
// without a request to the issuer.
func TestBuildHandlerJWTSignatureAlgorithms(t *testing.T) {
	clearProxyEnv(t)
	is := newAlgorithmIssuer(t)
	up := newCountingUpstream(t)
	review := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", testContentJSON)
		_, _ = w.Write([]byte(testReviewRefused))
	}))
	t.Cleanup(review.Close)
	chain := []string{
		"--auth-mode=token-review,jwt",
		"--allowed-callers=" + testReviewCaller,
		"--kube-api-server=" + review.URL,
		"--kube-ca-file=",
		"--kube-token-file=",
	}
	single := []string{"--auth-mode=jwt"}
	both := []jose.SignatureAlgorithm{jose.RS256, jose.ES256}

	for _, tc := range []struct {
		name string
		env  string
		args []string
		want []jose.SignatureAlgorithm
	}{
		{"unset", "", single, both},
		{"flag passed empty", "", append([]string{"--jwt-signature-algorithms="}, single...), both},
		{"whitespace-only flag", "", append([]string{"--jwt-signature-algorithms= \t"}, single...), both},
		{"RS256", "", append([]string{"--jwt-signature-algorithms=RS256"}, single...), []jose.SignatureAlgorithm{jose.RS256}},
		{"ES256", "", append([]string{"--jwt-signature-algorithms=ES256"}, single...), []jose.SignatureAlgorithm{jose.ES256}},
		{"RS256 and ES256, padded", "", append([]string{"--jwt-signature-algorithms= ES256 , RS256\n"}, single...), both},
		{"neither of the issuer's", "", append([]string{"--jwt-signature-algorithms=PS256,ES384"}, single...), nil},
		{"environment variable", "RS256", single, []jose.SignatureAlgorithm{jose.RS256}},
		{"flag over the environment variable", "RS256", append([]string{"--jwt-signature-algorithms=ES256"}, single...), []jose.SignatureAlgorithm{jose.ES256}},
		{"empty flag over the environment variable", "RS256", append([]string{"--jwt-signature-algorithms="}, single...), both},
		{"unset, in a chain", "", chain, both},
		{"RS256, in a chain", "", append([]string{"--jwt-signature-algorithms=RS256"}, chain...), []jose.SignatureAlgorithm{jose.RS256}},
		{"ES256, in a chain", "", append([]string{"--jwt-signature-algorithms=ES256"}, chain...), []jose.SignatureAlgorithm{jose.ES256}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(jwtSignatureAlgorithmsEnv, tc.env)
			cfg := parseTestFlags(t, is.jwtArgs(up.srv.URL, tc.args...)...)
			h := buildTestHandler(t, cfg, slog.New(slog.DiscardHandler))

			// The refusals first: the handler has fetched nothing yet, so a request to the
			// issuer here would be one a refused token caused.
			served := is.served.Load()
			for _, alg := range both {
				if slices.Contains(tc.want, alg) {
					continue
				}
				if rec := getPods(h, is.sign(alg)); rec.Code != http.StatusUnauthorized {
					t.Errorf("%s token: code = %d, want 401; body = %s", alg, rec.Code, rec.Body.String())
				}
			}
			if got := is.served.Load(); got != served {
				t.Errorf("the issuer served %d requests for tokens signed with an algorithm that is not accepted, want none", got-served)
			}
			for _, alg := range tc.want {
				if rec := getPods(h, is.sign(alg)); rec.Code != http.StatusOK {
					t.Errorf("%s token: code = %d, want 200; body = %s", alg, rec.Code, rec.Body.String())
				}
			}
		})
	}
}

func TestParseJWTSignatureAlgorithms(t *testing.T) {
	for _, tc := range []struct {
		raw  string
		want []jose.SignatureAlgorithm
	}{
		{"", nil},
		{"RS256", []jose.SignatureAlgorithm{jose.RS256}},
		{"ES256,RS256", []jose.SignatureAlgorithm{jose.ES256, jose.RS256}},
		{" PS512 ,\tES384", []jose.SignatureAlgorithm{jose.PS512, jose.ES384}},
	} {
		got, err := parseJWTSignatureAlgorithms(tc.raw)
		if err != nil {
			t.Errorf("parseJWTSignatureAlgorithms(%q): %v", tc.raw, err)
			continue
		}
		if !slices.Equal(got, tc.want) {
			t.Errorf("parseJWTSignatureAlgorithms(%q) = %v, want %v", tc.raw, got, tc.want)
		}
	}
	for _, raw := range []string{",", "RS256,", ",RS256", "RS256,,ES256", "RS256, ", "HS256", "none", "RS256,RS256", "EdDSA", "rs256"} {
		if got, err := parseJWTSignatureAlgorithms(raw); err == nil {
			t.Errorf("parseJWTSignatureAlgorithms(%q) = %v, want an error", raw, got)
		}
	}
}
