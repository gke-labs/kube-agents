// Package identitytoken checks an ingress gateway's signed login token: a JWT
// the install's issuer signed, for the issuer and one of the audiences, inside
// its validity time, with every required claim. The web console checks it on
// each request to a listed host; the A2A gateway checks the same token when the
// console forwards it on a console read or turn (#9208). Both read the same
// setting, webConsole.gateway.identityToken, through Config.
package identitytoken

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
	"math/big"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"sync"
	"time"
)

const (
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
	// bearerScheme is dropped from the front of the value, in any case, when
	// it is there.
	bearerScheme = "bearer "

	claimIssuer    = "iss"
	claimAudience  = "aud"
	claimExpiry    = "exp"
	claimNotBefore = "nbf"
	claimIssuedAt  = "iat"
	claimSubject   = "sub"

	// ClockSkew is the clock difference allowed on exp and nbf.
	ClockSkew = 30 * time.Second
	// claimTimeMax bounds a time claim, in seconds since the epoch: far past
	// any real date, and far below where the conversion to a time wraps
	// round to the distant past.
	claimTimeMax = 1e12
	// KeysTTL is how long a fetched key set is used before it is fetched
	// again.
	KeysTTL = 24 * time.Hour
	// KeysMinRefresh is the least time between two fetches, so a stream of
	// tokens naming an unknown key cannot make the checker call the login
	// system once per request.
	KeysMinRefresh = time.Minute
	// KeysMaxBytes bounds the key set document, fetched or written in.
	KeysMaxBytes = 1 << 20
	// TokenMaxBytes bounds the value read as a token.
	TokenMaxBytes     = 16 << 10
	FetchTimeout      = 10 * time.Second
	minRSAExp         = 3
	minRSABits        = 2048
	jwsSegmentCount   = 3
	schemeHTTPSPrefix = "https://"
	// AudiencesMax and ClaimsMax bound the setting.
	AudiencesMax = 16
	ClaimsMax    = 16
)

// ErrRefused is the root of every verdict against a token; the message under
// it is what the client is told, and it never carries the token.
var ErrRefused = errors.New("the login token was refused")

// ErrUnchecked is the root of every failure to reach a verdict: no key set
// could be read. The request is refused all the same.
var ErrUnchecked = errors.New("the login token could not be checked")

// Config is the identityToken setting less the header, which is an HTTP
// concern of the web console's.
type Config struct {
	Issuer         string              `json:"issuer"`
	Audiences      []string            `json:"audiences"`
	JWKSURI        string              `json:"jwksUri,omitempty"`
	JWKS           json.RawMessage     `json:"jwks,omitempty"`
	RequiredClaims map[string][]string `json:"requiredClaims,omitempty"`
}

// Validate refuses a setting no token can be checked against. The messages
// name the field and not the setting; a caller prefixes its own name. JWKS
// that is null or blank counts as unset, and Validate clears it.
func (c *Config) Validate() error {
	if !HTTPSURL(c.Issuer) {
		return fmt.Errorf("issuer %q is not an https address", c.Issuer)
	}
	if len(c.Audiences) == 0 || len(c.Audiences) > AudiencesMax || slices.Contains(c.Audiences, "") {
		return fmt.Errorf("audiences takes 1 to %d entries, none empty", AudiencesMax)
	}
	written := len(bytes.TrimSpace(c.JWKS)) > 0 && !bytes.Equal(bytes.TrimSpace(c.JWKS), []byte("null"))
	if written == (c.JWKSURI != "") {
		return errors.New("set exactly one of jwksUri and jwks")
	}
	if c.JWKSURI != "" && !HTTPSURL(c.JWKSURI) {
		return fmt.Errorf("jwksUri %q is not an https address", c.JWKSURI)
	}
	if len(c.RequiredClaims) > ClaimsMax {
		return fmt.Errorf("requiredClaims takes at most %d claims", ClaimsMax)
	}
	for claim, values := range c.RequiredClaims {
		if claim == "" || len(values) == 0 || slices.Contains(values, "") {
			return errors.New("a requiredClaims entry has an empty claim name, no value or an empty value")
		}
	}
	if !written {
		c.JWKS = nil
	}
	return nil
}

// HTTPSURL reports whether raw is an https address with a host and no user.
func HTTPSURL(raw string) bool {
	u, err := url.Parse(raw)
	return err == nil && strings.HasPrefix(raw, schemeHTTPSPrefix) && u.Host != "" && u.User == nil
}

// Options shape a Verifier around its caller.
type Options struct {
	// Where names where the token was read, in a refusal: "the
	// Authorization header" for the web console. Empty is "the request".
	Where string
	// Setting names the setting in a log line.
	Setting string
	// Logf receives a failed key fetch, with the address; nil logs nothing.
	Logf func(format string, args ...any)
	// Now and Client override the clock and the key-fetching client, read
	// at each use. Nil is time.Now and DefaultClient.
	Now    func() time.Time
	Client func() *http.Client
	// KeepStaleKeys keeps checking tokens under a fetched set past KeysTTL
	// while it cannot be refetched (the web console's default, which
	// webConsole.gateway.refuseStaleKeys turns off). Off, such a set checks
	// nothing and every token under it is refused as unchecked until a fetch
	// succeeds.
	KeepStaleKeys bool
	// MaxLifetime, when set, refuses a token whose issuer gave it a longer
	// life (from iat when present, else from now to exp).
	MaxLifetime time.Duration
}

// identityKey is one published key. The algorithm a token may use under it
// follows from its type: RS256 for an RSA key, ES256 for a P-256 key.
type identityKey struct {
	rsa *rsa.PublicKey
	ec  *ecdsa.PublicKey
}

// Verifier checks login tokens against the issuer's keys: the set
// written into the setting, or the set fetched from jwksUri and cached.
type Verifier struct {
	cfg  *Config
	opts Options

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

// New builds the verifier. Written-in keys are read here, and a set that holds
// no usable key is an error.
func New(cfg *Config, opts Options) (*Verifier, error) {
	v := &Verifier{cfg: cfg, opts: opts}
	if cfg.JWKSURI == "" {
		if len(cfg.JWKS) > KeysMaxBytes {
			return nil, fmt.Errorf("jwks is larger than %d bytes", KeysMaxBytes)
		}
		keys, err := parseKeySet(cfg.JWKS)
		if err != nil {
			return nil, fmt.Errorf("jwks: %w", err)
		}
		v.keys = keys
	}
	return v, nil
}

// DefaultClient is the client a Verifier fetches keys with when Options names
// none: bounded in time, and following no redirect, since the key set's
// address is the install's and a redirect could name another.
func DefaultClient() *http.Client {
	return &http.Client{
		Timeout:       FetchTimeout,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
}

func (v *Verifier) clock() time.Time {
	if v.opts.Now != nil {
		return v.opts.Now()
	}
	return time.Now()
}

func (v *Verifier) httpClient() *http.Client {
	if v.opts.Client != nil {
		if c := v.opts.Client(); c != nil {
			return c
		}
	}
	return DefaultClient()
}

func (v *Verifier) where() string {
	if v.opts.Where != "" {
		return v.opts.Where
	}
	return "the request"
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
	if !ex.IsInt64() || ex.Int64() > int64(^uint32(0)) || ex.Int64() < minRSAExp {
		return nil, errors.New("exponent out of range")
	}
	pub := &rsa.PublicKey{N: new(big.Int).SetBytes(modulus), E: int(ex.Int64())}
	if pub.N.BitLen() < minRSABits {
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

// Issuer is the one issuer this verifier accepts tokens from. A token's
// subject is unique only within its issuer, so a caller that keys a person
// on the subject keys them on this pair.
func (v *Verifier) Issuer() string { return v.cfg.Issuer }

// Verify checks a token, with or without a leading "Bearer ", and returns its
// subject. Every failure is an ErrRefused or an ErrUnchecked.
func (v *Verifier) Verify(ctx context.Context, value string) (string, error) {
	token := strings.TrimSpace(value)
	if len(token) >= len(bearerScheme) && strings.EqualFold(token[:len(bearerScheme)], bearerScheme) {
		token = strings.TrimSpace(token[len(bearerScheme):])
	}
	if token == "" {
		return "", fmt.Errorf("%w: the request carries no token in %s", ErrRefused, v.where())
	}
	if len(token) > TokenMaxBytes {
		return "", fmt.Errorf("%w: %s is larger than a login token", ErrRefused, v.where())
	}
	parts := strings.Split(token, ".")
	if len(parts) != jwsSegmentCount || parts[0] == "" || parts[1] == "" || parts[2] == "" {
		return "", fmt.Errorf("%w: %s does not hold a signed token", ErrRefused, v.where())
	}
	headerJSON, err := base64.RawURLEncoding.DecodeString(parts[0])
	if err != nil {
		return "", fmt.Errorf("%w: the token header does not decode", ErrRefused)
	}
	var header jwsHeader
	if err := json.Unmarshal(headerJSON, &header); err != nil {
		return "", fmt.Errorf("%w: the token header does not decode", ErrRefused)
	}
	if header.Alg != algRS256 && header.Alg != algES256 {
		return "", fmt.Errorf("%w: the token is not signed with %s or %s", ErrRefused, algRS256, algES256)
	}
	if header.Kid == "" {
		return "", fmt.Errorf("%w: the token names no signing key", ErrRefused)
	}
	if len(header.Crit) > 0 {
		return "", fmt.Errorf("%w: the token header lists a critical extension this check does not know", ErrRefused)
	}
	signature, err := base64.RawURLEncoding.DecodeString(parts[2])
	if err != nil {
		return "", fmt.Errorf("%w: the token signature does not decode", ErrRefused)
	}
	key, err := v.key(ctx, header.Kid)
	if err != nil {
		return "", err
	}
	digest := sha256.Sum256([]byte(parts[0] + "." + parts[1]))
	switch {
	case header.Alg == algRS256 && key.rsa != nil:
		if err := rsa.VerifyPKCS1v15(key.rsa, crypto.SHA256, digest[:], signature); err != nil {
			return "", fmt.Errorf("%w: the token signature does not verify", ErrRefused)
		}
	case header.Alg == algES256 && key.ec != nil:
		if len(signature) != 2*p256CoordinateBytes {
			return "", fmt.Errorf("%w: the token signature does not verify", ErrRefused)
		}
		r := new(big.Int).SetBytes(signature[:p256CoordinateBytes])
		s := new(big.Int).SetBytes(signature[p256CoordinateBytes:])
		if !ecdsa.Verify(key.ec, digest[:], r, s) {
			return "", fmt.Errorf("%w: the token signature does not verify", ErrRefused)
		}
	default:
		return "", fmt.Errorf("%w: the token's algorithm does not fit its signing key", ErrRefused)
	}
	payloadJSON, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return "", fmt.Errorf("%w: the token payload does not decode", ErrRefused)
	}
	var claims map[string]json.RawMessage
	if err := json.Unmarshal(payloadJSON, &claims); err != nil {
		return "", fmt.Errorf("%w: the token payload does not decode", ErrRefused)
	}
	return v.checkClaims(claims)
}

// checkClaims holds a signed token to the setting and returns its subject.
func (v *Verifier) checkClaims(claims map[string]json.RawMessage) (string, error) {
	if issuer, ok := claimText(claims[claimIssuer]); !ok || issuer != v.cfg.Issuer {
		return "", fmt.Errorf("%w: the token was not issued by %s", ErrRefused, v.cfg.Issuer)
	}
	if !claimHolds(claims[claimAudience], v.cfg.Audiences) {
		return "", fmt.Errorf("%w: the token is for another audience", ErrRefused)
	}
	now := v.clock()
	expiry, ok := claimTime(claims[claimExpiry])
	if !ok {
		return "", fmt.Errorf("%w: the token carries no expiry", ErrRefused)
	}
	if now.After(expiry.Add(ClockSkew)) {
		return "", fmt.Errorf("%w: the token has expired", ErrRefused)
	}
	if raw, present := claims[claimNotBefore]; present {
		notBefore, ok := claimTime(raw)
		if !ok || now.Before(notBefore.Add(-ClockSkew)) {
			return "", fmt.Errorf("%w: the token is not yet valid", ErrRefused)
		}
	}
	if v.opts.MaxLifetime > 0 {
		// The lifetime the issuer gave the token, from its issue time
		// where it states one, else what is left of it now. A token that
		// lives longer is one a holder could replay for longer than the
		// setting allows.
		lifetime := expiry.Sub(now)
		if issued, ok := claimTime(claims[claimIssuedAt]); ok {
			lifetime = expiry.Sub(issued)
		}
		if lifetime > v.opts.MaxLifetime+ClockSkew {
			return "", fmt.Errorf("%w: the token lives longer than %s", ErrRefused, v.opts.MaxLifetime)
		}
	}
	for claim, accepted := range v.cfg.RequiredClaims {
		if !claimHolds(claims[claim], accepted) {
			return "", fmt.Errorf("%w: the token lacks a value requiredClaims accepts for %q", ErrRefused, claim)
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
// claimTimeMax is no time: unbounded, a huge not-before would wrap to
// the past and pass.
func claimTime(raw json.RawMessage) (time.Time, bool) {
	var seconds float64
	if len(raw) == 0 || json.Unmarshal(raw, &seconds) != nil || seconds <= 0 || seconds > claimTimeMax {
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
func (v *Verifier) key(ctx context.Context, kid string) (identityKey, error) {
	v.keysMu.Lock()
	if v.cfg.JWKSURI == "" {
		defer v.keysMu.Unlock()
		if key, ok := v.keys[kid]; ok {
			return key, nil
		}
		return identityKey{}, fmt.Errorf("%w: the token names a signing key the setting's jwks does not hold", ErrRefused)
	}
	now := v.clock()
	if key, ok := v.keys[kid]; ok && now.Sub(v.fetched) < KeysTTL {
		v.keysMu.Unlock()
		return key, nil
	}
	if key, ok := v.keys[kid]; ok && v.opts.KeepStaleKeys {
		// A stale set that holds the key: the token is checked under it
		// now, and the refetch, if one is due, runs beside the request.
		if v.pending == nil && (v.attempted.IsZero() || now.Sub(v.attempted) >= KeysMinRefresh) {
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
			return identityKey{}, fmt.Errorf("%w: the request ended while the issuer's keys were being fetched", ErrUnchecked)
		}
		v.keysMu.Lock()
		fresh = true
	case v.attempted.IsZero() || now.Sub(v.attempted) >= KeysMinRefresh:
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
	// Without KeepStaleKeys a set past KeysTTL that could not be refetched
	// checks nothing: the token is refused below on the fetch's failure.
	if key, ok := v.keys[kid]; ok && (v.opts.KeepStaleKeys || v.clock().Sub(v.fetched) < KeysTTL) {
		return key, nil
	}
	if fresh && v.fetchErr == nil {
		return identityKey{}, fmt.Errorf("%w: the token names a signing key the issuer does not publish", ErrRefused)
	}
	if v.fetchErr != nil {
		return identityKey{}, v.fetchErr
	}
	return identityKey{}, fmt.Errorf("%w: the token names a signing key the cached set does not hold, and the set was fetched too recently to fetch again", ErrUnchecked)
}

// storeFetch records a finished fetch and releases those waiting on it. The
// caller holds keysMu.
func (v *Verifier) storeFetch(keys map[string]identityKey, err error, done chan struct{}) {
	v.fetchErr = err
	if err == nil {
		v.keys = keys
		v.fetched = v.clock()
	}
	v.pending = nil
	close(done)
}

// fetchKeys reads the key set at jwksUri, bounded in time and size. Transport
// detail stays out of the error; the log line has the address.
func (v *Verifier) fetchKeys(ctx context.Context) (map[string]identityKey, error) {
	keys, err := v.fetchKeySet(ctx)
	if err != nil && v.opts.Logf != nil {
		v.opts.Logf("%s: fetching the keys at %s failed: %v", v.opts.Setting, v.cfg.JWKSURI, err)
	}
	return keys, err
}

func (v *Verifier) fetchKeySet(ctx context.Context) (map[string]identityKey, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, v.cfg.JWKSURI, nil)
	if err != nil {
		return nil, fmt.Errorf("%w: the issuer's keys could not be requested", ErrUnchecked)
	}
	resp, err := v.httpClient().Do(req)
	if err != nil {
		return nil, fmt.Errorf("%w: the issuer's key address did not answer", ErrUnchecked)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("%w: the issuer's key address answered HTTP %d", ErrUnchecked, resp.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, KeysMaxBytes+1))
	if err != nil {
		return nil, fmt.Errorf("%w: the issuer's keys did not arrive whole", ErrUnchecked)
	}
	if len(body) > KeysMaxBytes {
		return nil, fmt.Errorf("%w: the issuer's key set is larger than %d bytes", ErrUnchecked, KeysMaxBytes)
	}
	keys, err := parseKeySet(body)
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrUnchecked, err)
	}
	return keys, nil
}

// Warm fetches the keys once ahead of the first request, so a jwksUri the pod
// cannot reach is in the log at start. Written-in keys need none.
func (v *Verifier) Warm(ctx context.Context) {
	if v.cfg.JWKSURI == "" {
		return
	}
	// A key id no issuer uses: the lookup fetches the set and finds nothing.
	_, _ = v.key(ctx, "")
}
