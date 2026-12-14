// The ingress gateway's signed login token (webConsole.gateway.identityToken).
// With the setting, a request on a listed host is served only when the named
// header carries a token the issuer's keys signed, for the issuer and one of
// the audiences, inside its validity time, with every required claim. Without
// the setting none of this runs. A port-forward carries no token and is not
// asked for one.
package main

import (
	"bytes"
	"context"
	"crypto"
	"crypto/ecdh"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math/big"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"
)

const (
	// envGatewayIdentityToken carries the identityToken block as JSON.
	envGatewayIdentityToken = "GATEWAY_IDENTITY_TOKEN"
	// identityTokenSetting is the setting's name in a refusal and a log line.
	identityTokenSetting = "webConsole.gateway.identityToken" // #nosec G101 -- a setting's name, not a credential

	algRS256 = "RS256"
	algES256 = "ES256"
	ktyRSA   = "RSA"
	ktyEC    = "EC"
	crvP256  = "P-256"
	// p256CoordinateBytes is the length of one P-256 coordinate, and of each
	// half of an ES256 signature.
	p256CoordinateBytes = 32
	// uncompressedPoint is the first byte of an uncompressed curve point.
	uncompressedPoint = 0x04
	// identityBearerScheme is dropped from the front of the header value, in
	// any case, when it is there.
	identityBearerScheme = "bearer "

	claimIssuer    = "iss"
	claimAudience  = "aud"
	claimExpiry    = "exp"
	claimNotBefore = "nbf"
	claimSubject   = "sub"

	// identityClockSkew is the clock difference allowed on exp and nbf.
	identityClockSkew = 30 * time.Second
	// identityClaimTimeMax bounds a time claim, in seconds since the epoch:
	// far past any real date, and far below where the conversion to a time
	// wraps round to the distant past.
	identityClaimTimeMax = 1e12
	// identityKeysTTL is how long a fetched key set is used before it is
	// fetched again; a set that cannot be refetched stays in use.
	identityKeysTTL = 24 * time.Hour
	// identityKeysMinRefresh is the least time between two fetches, so a
	// stream of tokens naming an unknown key cannot make the console call
	// the login system once per request.
	identityKeysMinRefresh = time.Minute
	// identityKeysMaxBytes bounds the key set document, fetched or written in.
	identityKeysMaxBytes = 1 << 20
	// identityTokenMaxBytes bounds the header value read as a token.
	identityTokenMaxBytes = 16 << 10
	identityFetchTimeout  = 10 * time.Second
	identityMinRSAExp     = 3
	identityMinRSABits    = 2048
	jwsSegmentCount       = 3
	schemeHTTPSPrefix     = "https://"
	identityAudiencesMax  = 16
	identityClaimsMax     = 16
)

// identityHeaderPattern is an HTTP header name.
var identityHeaderPattern = regexp.MustCompile(`^[A-Za-z0-9!#$%&'*+.^_|~-]{1,64}$`)

// errTokenRefused is the root of every verdict against a token; the message
// under it is what the client is told, and it never carries the token.
var errTokenRefused = errors.New("the login token was refused")

// errTokenUnchecked is the root of every failure to reach a verdict: no key
// set could be read. The request is refused all the same.
var errTokenUnchecked = errors.New("the login token could not be checked")

// identityTokenConfig is the identityToken block.
type identityTokenConfig struct {
	Header         string              `json:"header"`
	Issuer         string              `json:"issuer"`
	Audiences      []string            `json:"audiences"`
	JWKSURI        string              `json:"jwksUri,omitempty"`
	JWKS           json.RawMessage     `json:"jwks,omitempty"`
	RequiredClaims map[string][]string `json:"requiredClaims,omitempty"`
}

// parseIdentityToken reads the block and refuses a block the console cannot
// check tokens with, so a Deployment edited outside the chart fails at start.
// The chart's schema and template are stricter on spellings (trailing text,
// the count of written-in keys). An empty value is no setting.
func parseIdentityToken(raw string) (*identityTokenConfig, error) {
	if strings.TrimSpace(raw) == "" {
		return nil, nil
	}
	var cfg identityTokenConfig
	decoder := json.NewDecoder(strings.NewReader(raw))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&cfg); err != nil {
		return nil, fmt.Errorf("%s is not the identityToken block as JSON: %w", envGatewayIdentityToken, err)
	}
	if !identityHeaderPattern.MatchString(cfg.Header) {
		return nil, fmt.Errorf("%s: header %q is not a header name", envGatewayIdentityToken, cfg.Header)
	}
	if !httpsURL(cfg.Issuer) {
		return nil, fmt.Errorf("%s: issuer %q is not an https address", envGatewayIdentityToken, cfg.Issuer)
	}
	if len(cfg.Audiences) == 0 || len(cfg.Audiences) > identityAudiencesMax || slices.Contains(cfg.Audiences, "") {
		return nil, fmt.Errorf("%s: audiences takes 1 to %d entries, none empty", envGatewayIdentityToken, identityAudiencesMax)
	}
	written := len(bytes.TrimSpace(cfg.JWKS)) > 0 && !bytes.Equal(bytes.TrimSpace(cfg.JWKS), []byte("null"))
	if written == (cfg.JWKSURI != "") {
		return nil, fmt.Errorf("%s: set exactly one of jwksUri and jwks", envGatewayIdentityToken)
	}
	if cfg.JWKSURI != "" && !httpsURL(cfg.JWKSURI) {
		return nil, fmt.Errorf("%s: jwksUri %q is not an https address", envGatewayIdentityToken, cfg.JWKSURI)
	}
	if len(cfg.RequiredClaims) > identityClaimsMax {
		return nil, fmt.Errorf("%s: requiredClaims takes at most %d claims", envGatewayIdentityToken, identityClaimsMax)
	}
	for claim, values := range cfg.RequiredClaims {
		if claim == "" || len(values) == 0 || slices.Contains(values, "") {
			return nil, fmt.Errorf("%s: a requiredClaims entry has an empty claim name, no value or an empty value", envGatewayIdentityToken)
		}
	}
	if !written {
		cfg.JWKS = nil
	}
	return &cfg, nil
}

func httpsURL(raw string) bool {
	u, err := url.Parse(raw)
	return err == nil && strings.HasPrefix(raw, schemeHTTPSPrefix) && u.Host != "" && u.User == nil
}

// identityKey is one published key. The algorithm a token may use under it
// follows from its type: RS256 for an RSA key, ES256 for a P-256 key.
type identityKey struct {
	rsa *rsa.PublicKey
	ec  *ecdsa.PublicKey
}

// tokenVerifier checks login tokens against the issuer's keys: the set
// written into the setting, or the set fetched from jwksUri and cached.
type tokenVerifier struct {
	cfg    *identityTokenConfig
	client *http.Client
	now    func() time.Time

	// keysMu guards the fields below. No fetch runs under it: a fetch in
	// progress is announced through pending, so tokens under a cached key
	// are checked while it runs, and tokens that need it wait for that one.
	keysMu sync.Mutex
	keys   map[string]identityKey
	// fetched is when the set was last read; attempted is when a fetch last
	// started, successful or not.
	fetched   time.Time
	attempted time.Time
	fetchErr  error
	pending   chan struct{}
}

// newTokenVerifier builds the verifier. Written-in keys are read here, and a
// set that holds no usable key fails the start.
func newTokenVerifier(cfg *identityTokenConfig) (*tokenVerifier, error) {
	v := &tokenVerifier{
		cfg: cfg,
		// The key set's address is the install's, and a redirect could name
		// another: none is followed.
		client: &http.Client{
			Timeout:       identityFetchTimeout,
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
		now: time.Now,
	}
	if cfg.JWKSURI == "" {
		if len(cfg.JWKS) > identityKeysMaxBytes {
			return nil, fmt.Errorf("%s: jwks is larger than %d bytes", envGatewayIdentityToken, identityKeysMaxBytes)
		}
		keys, err := parseKeySet(cfg.JWKS)
		if err != nil {
			return nil, fmt.Errorf("%s: jwks: %w", envGatewayIdentityToken, err)
		}
		v.keys = keys
	}
	return v, nil
}

// jwkSet is the key set document. Only the fields that make a public key are
// read: a key's own x5u, x5c and the like are ignored.
type jwkSet struct {
	Keys []struct {
		Kty string `json:"kty"`
		Kid string `json:"kid"`
		Use string `json:"use"`
		N   string `json:"n"`
		E   string `json:"e"`
		Crv string `json:"crv"`
		X   string `json:"x"`
		Y   string `json:"y"`
	} `json:"keys"`
}

const jwkUseSignature = "sig"

// parseKeySet returns the usable signing keys by id. A key of another type,
// with no id, marked for another use or malformed is skipped; a set with no
// usable key is an error.
func parseKeySet(document []byte) (map[string]identityKey, error) {
	var set jwkSet
	if err := json.Unmarshal(document, &set); err != nil {
		return nil, errors.New("the key set does not decode")
	}
	keys := map[string]identityKey{}
	for _, k := range set.Keys {
		if k.Kid == "" || (k.Use != "" && k.Use != jwkUseSignature) {
			continue
		}
		switch k.Kty {
		case ktyRSA:
			if pub, err := rsaPublicKey(k.N, k.E); err == nil {
				keys[k.Kid] = identityKey{rsa: pub}
			}
		case ktyEC:
			if k.Crv != crvP256 {
				continue
			}
			if pub, err := p256PublicKey(k.X, k.Y); err == nil {
				keys[k.Kid] = identityKey{ec: pub}
			}
		}
	}
	if len(keys) == 0 {
		return nil, errors.New("the key set holds no RSA or P-256 signing key with a key id")
	}
	return keys, nil
}

func rsaPublicKey(n, e string) (*rsa.PublicKey, error) {
	modulus, err := base64.RawURLEncoding.DecodeString(n)
	if err != nil {
		return nil, err
	}
	exponent, err := base64.RawURLEncoding.DecodeString(e)
	if err != nil {
		return nil, err
	}
	ex := new(big.Int).SetBytes(exponent)
	if !ex.IsInt64() || ex.Int64() > int64(^uint32(0)) || ex.Int64() < identityMinRSAExp {
		return nil, errors.New("exponent out of range")
	}
	pub := &rsa.PublicKey{N: new(big.Int).SetBytes(modulus), E: int(ex.Int64())}
	if pub.N.BitLen() < identityMinRSABits {
		return nil, errors.New("modulus too short")
	}
	return pub, nil
}

func p256PublicKey(x, y string) (*ecdsa.PublicKey, error) {
	xb, err := base64.RawURLEncoding.DecodeString(x)
	if err != nil {
		return nil, err
	}
	yb, err := base64.RawURLEncoding.DecodeString(y)
	if err != nil {
		return nil, err
	}
	if len(xb) != p256CoordinateBytes || len(yb) != p256CoordinateBytes {
		return nil, errors.New("coordinate of the wrong length")
	}
	// crypto/ecdh refuses a point that is not on the curve.
	point := append(append([]byte{uncompressedPoint}, xb...), yb...)
	if _, err := ecdh.P256().NewPublicKey(point); err != nil {
		return nil, err
	}
	return &ecdsa.PublicKey{Curve: elliptic.P256(), X: new(big.Int).SetBytes(xb), Y: new(big.Int).SetBytes(yb)}, nil
}

// jwsHeader is what the check reads of a token's header. A token's own key
// (jwk) or key address (jku, x5u) is never read.
type jwsHeader struct {
	Alg string `json:"alg"`
	Kid string `json:"kid"`
	// Crit lists header extensions a reader must understand (RFC 7515
	// 4.1.11). This check understands none, so a token that lists any is
	// refused.
	Crit json.RawMessage `json:"crit"`
}

// verify checks the header value and returns the token's subject. Every
// failure is an errTokenRefused or an errTokenUnchecked.
func (v *tokenVerifier) verify(ctx context.Context, value string) (string, error) {
	token := strings.TrimSpace(value)
	if len(token) >= len(identityBearerScheme) && strings.EqualFold(token[:len(identityBearerScheme)], identityBearerScheme) {
		token = strings.TrimSpace(token[len(identityBearerScheme):])
	}
	if token == "" {
		return "", fmt.Errorf("%w: the request carries no token in the %s header", errTokenRefused, v.cfg.Header)
	}
	if len(token) > identityTokenMaxBytes {
		return "", fmt.Errorf("%w: the %s header is larger than a login token", errTokenRefused, v.cfg.Header)
	}
	parts := strings.Split(token, ".")
	if len(parts) != jwsSegmentCount || parts[0] == "" || parts[1] == "" || parts[2] == "" {
		return "", fmt.Errorf("%w: the %s header does not hold a signed token", errTokenRefused, v.cfg.Header)
	}
	headerJSON, err := base64.RawURLEncoding.DecodeString(parts[0])
	if err != nil {
		return "", fmt.Errorf("%w: the token header does not decode", errTokenRefused)
	}
	var header jwsHeader
	if err := json.Unmarshal(headerJSON, &header); err != nil {
		return "", fmt.Errorf("%w: the token header does not decode", errTokenRefused)
	}
	if header.Alg != algRS256 && header.Alg != algES256 {
		return "", fmt.Errorf("%w: the token is not signed with %s or %s", errTokenRefused, algRS256, algES256)
	}
	if header.Kid == "" {
		return "", fmt.Errorf("%w: the token names no signing key", errTokenRefused)
	}
	if len(header.Crit) > 0 {
		return "", fmt.Errorf("%w: the token header lists a critical extension this check does not know", errTokenRefused)
	}
	signature, err := base64.RawURLEncoding.DecodeString(parts[2])
	if err != nil {
		return "", fmt.Errorf("%w: the token signature does not decode", errTokenRefused)
	}
	key, err := v.key(ctx, header.Kid)
	if err != nil {
		return "", err
	}
	digest := sha256.Sum256([]byte(parts[0] + "." + parts[1]))
	switch {
	case header.Alg == algRS256 && key.rsa != nil:
		if err := rsa.VerifyPKCS1v15(key.rsa, crypto.SHA256, digest[:], signature); err != nil {
			return "", fmt.Errorf("%w: the token signature does not verify", errTokenRefused)
		}
	case header.Alg == algES256 && key.ec != nil:
		if len(signature) != 2*p256CoordinateBytes {
			return "", fmt.Errorf("%w: the token signature does not verify", errTokenRefused)
		}
		r := new(big.Int).SetBytes(signature[:p256CoordinateBytes])
		s := new(big.Int).SetBytes(signature[p256CoordinateBytes:])
		if !ecdsa.Verify(key.ec, digest[:], r, s) {
			return "", fmt.Errorf("%w: the token signature does not verify", errTokenRefused)
		}
	default:
		return "", fmt.Errorf("%w: the token's algorithm does not fit its signing key", errTokenRefused)
	}
	payloadJSON, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return "", fmt.Errorf("%w: the token payload does not decode", errTokenRefused)
	}
	var claims map[string]json.RawMessage
	if err := json.Unmarshal(payloadJSON, &claims); err != nil {
		return "", fmt.Errorf("%w: the token payload does not decode", errTokenRefused)
	}
	return v.checkClaims(claims)
}

// checkClaims holds a signed token to the setting and returns its subject.
func (v *tokenVerifier) checkClaims(claims map[string]json.RawMessage) (string, error) {
	if issuer, ok := claimText(claims[claimIssuer]); !ok || issuer != v.cfg.Issuer {
		return "", fmt.Errorf("%w: the token was not issued by %s", errTokenRefused, v.cfg.Issuer)
	}
	if !claimHolds(claims[claimAudience], v.cfg.Audiences) {
		return "", fmt.Errorf("%w: the token is for another audience", errTokenRefused)
	}
	now := v.now()
	expiry, ok := claimTime(claims[claimExpiry])
	if !ok {
		return "", fmt.Errorf("%w: the token carries no expiry", errTokenRefused)
	}
	if now.After(expiry.Add(identityClockSkew)) {
		return "", fmt.Errorf("%w: the token has expired", errTokenRefused)
	}
	if raw, present := claims[claimNotBefore]; present {
		notBefore, ok := claimTime(raw)
		if !ok || now.Before(notBefore.Add(-identityClockSkew)) {
			return "", fmt.Errorf("%w: the token is not yet valid", errTokenRefused)
		}
	}
	for claim, accepted := range v.cfg.RequiredClaims {
		if !claimHolds(claims[claim], accepted) {
			return "", fmt.Errorf("%w: the token lacks a value requiredClaims accepts for %q", errTokenRefused, claim)
		}
	}
	subject, _ := claimText(claims[claimSubject])
	return subject, nil
}

// claimText reads a claim that holds text.
func claimText(raw json.RawMessage) (string, bool) {
	var text string
	if len(raw) == 0 || json.Unmarshal(raw, &text) != nil {
		return "", false
	}
	return text, true
}

// claimTime reads a claim that holds seconds since the epoch. A value past
// identityClaimTimeMax is no time: unbounded, a huge not-before would wrap to
// the past and pass.
func claimTime(raw json.RawMessage) (time.Time, bool) {
	var seconds float64
	if len(raw) == 0 || json.Unmarshal(raw, &seconds) != nil || seconds <= 0 || seconds > identityClaimTimeMax {
		return time.Time{}, false
	}
	return time.Unix(int64(seconds), 0), true
}

// claimHolds reports whether the claim equals one of the accepted values, as
// exact text, or is a list with an entry that does. A number or a boolean is
// compared as it is written in the token.
func claimHolds(raw json.RawMessage, accepted []string) bool {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return false
	}
	var entries []json.RawMessage
	if trimmed[0] == '[' {
		if json.Unmarshal(trimmed, &entries) != nil {
			return false
		}
	} else {
		entries = []json.RawMessage{trimmed}
	}
	for _, entry := range entries {
		entry = bytes.TrimSpace(entry)
		if len(entry) == 0 || entry[0] == '{' || entry[0] == '[' {
			continue
		}
		text, isText := claimText(entry)
		if !isText {
			text = string(entry)
		}
		if slices.Contains(accepted, text) {
			return true
		}
	}
	return false
}

// key returns the signing key for kid. Written-in keys are looked up and
// nothing else. Fetched keys are fetched again when the set is stale or does
// not hold the key, at most once a minute. A token whose key the set holds is
// never held up by a fetch; callers whose key it does not hold share the one
// in progress, and a set that cannot be refetched stays in use.
func (v *tokenVerifier) key(ctx context.Context, kid string) (identityKey, error) {
	v.keysMu.Lock()
	if v.cfg.JWKSURI == "" {
		defer v.keysMu.Unlock()
		if key, ok := v.keys[kid]; ok {
			return key, nil
		}
		return identityKey{}, fmt.Errorf("%w: the token names a signing key the setting's jwks does not hold", errTokenRefused)
	}
	now := v.now()
	if key, ok := v.keys[kid]; ok && now.Sub(v.fetched) < identityKeysTTL {
		v.keysMu.Unlock()
		return key, nil
	}
	if key, ok := v.keys[kid]; ok {
		// A stale set that holds the key: the token is checked under it
		// now, and the refetch, if one is due, runs beside the request.
		if v.pending == nil && (v.attempted.IsZero() || now.Sub(v.attempted) >= identityKeysMinRefresh) {
			done := make(chan struct{})
			v.pending = done
			v.attempted = now
			go func() {
				keys, err := v.fetchKeys(context.WithoutCancel(ctx))
				v.keysMu.Lock()
				v.storeFetch(keys, err, done)
				v.keysMu.Unlock()
			}()
		}
		v.keysMu.Unlock()
		return key, nil
	}
	fresh := false
	switch {
	case v.pending != nil:
		done := v.pending
		v.keysMu.Unlock()
		select {
		case <-done:
		case <-ctx.Done():
			return identityKey{}, fmt.Errorf("%w: the request ended while the issuer's keys were being fetched", errTokenUnchecked)
		}
		v.keysMu.Lock()
		fresh = true
	case v.attempted.IsZero() || now.Sub(v.attempted) >= identityKeysMinRefresh:
		done := make(chan struct{})
		v.pending = done
		v.attempted = now
		v.keysMu.Unlock()
		// Not on the requester's context: others may be waiting on this
		// fetch. The client's timeout bounds it.
		keys, err := v.fetchKeys(context.WithoutCancel(ctx))
		v.keysMu.Lock()
		v.storeFetch(keys, err, done)
		fresh = true
	}
	defer v.keysMu.Unlock()
	if key, ok := v.keys[kid]; ok {
		return key, nil
	}
	if fresh && v.fetchErr == nil {
		return identityKey{}, fmt.Errorf("%w: the token names a signing key the issuer does not publish", errTokenRefused)
	}
	if v.fetchErr != nil {
		return identityKey{}, v.fetchErr
	}
	return identityKey{}, fmt.Errorf("%w: the token names a signing key the cached set does not hold, and the set was fetched too recently to fetch again", errTokenUnchecked)
}

// storeFetch records a finished fetch and releases those waiting on it. The
// caller holds keysMu.
func (v *tokenVerifier) storeFetch(keys map[string]identityKey, err error, done chan struct{}) {
	v.fetchErr = err
	if err == nil {
		v.keys = keys
		v.fetched = v.now()
	}
	v.pending = nil
	close(done)
}

// fetchKeys reads the key set at jwksUri, bounded in time and size. Transport
// detail stays out of the error; the log line has the address.
func (v *tokenVerifier) fetchKeys(ctx context.Context) (map[string]identityKey, error) {
	keys, err := v.fetchKeySet(ctx)
	if err != nil {
		log.Printf(logPrefix+"%s: fetching the keys at %s failed: %v", identityTokenSetting, v.cfg.JWKSURI, err)
	}
	return keys, err
}

func (v *tokenVerifier) fetchKeySet(ctx context.Context) (map[string]identityKey, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, v.cfg.JWKSURI, nil)
	if err != nil {
		return nil, fmt.Errorf("%w: the issuer's keys could not be requested", errTokenUnchecked)
	}
	resp, err := v.client.Do(req)
	if err != nil {
		return nil, fmt.Errorf("%w: the issuer's key address did not answer", errTokenUnchecked)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("%w: the issuer's key address answered HTTP %d", errTokenUnchecked, resp.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, identityKeysMaxBytes+1))
	if err != nil {
		return nil, fmt.Errorf("%w: the issuer's keys did not arrive whole", errTokenUnchecked)
	}
	if len(body) > identityKeysMaxBytes {
		return nil, fmt.Errorf("%w: the issuer's key set is larger than %d bytes", errTokenUnchecked, identityKeysMaxBytes)
	}
	keys, err := parseKeySet(body)
	if err != nil {
		return nil, fmt.Errorf("%w: %v", errTokenUnchecked, err)
	}
	return keys, nil
}

// warm fetches the keys once ahead of the first request, so a jwksUri the pod
// cannot reach is in the log at start. Written-in keys need none.
func (v *tokenVerifier) warm(ctx context.Context) {
	if v.cfg.JWKSURI == "" {
		return
	}
	// A key id no issuer uses: the lookup fetches the set and finds nothing.
	_, _ = v.key(ctx, "")
}
