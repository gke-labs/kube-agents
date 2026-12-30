// Package jwks caches and parses RS256 JSON Web Key Sets (JWKS) and verifies
// compact RS256 JWS tokens. The A2A door's Microsoft Entra verifier and the
// Teams inbound Bot Framework verifier share it so RSA key validation,
// single-flight key-set caching, compact JWS parsing, audience decoding, and
// exp/nbf checks have one implementation.
package jwks

import (
	"context"
	"crypto/rsa"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"math/big"
	"net/http"
	"sync"
	"time"
)

const (
	// AlgorithmRS256 is the one JWS signing algorithm this package accepts.
	// Pinning it before any key is read closes the algorithm-confusion family
	// (alg none or HMAC keyed with the public key).
	AlgorithmRS256 = "RS256"
	// KeyTypeRSA is the JWK kty accepted when parsing a key set; every other
	// key type is skipped.
	KeyTypeRSA = "RSA"
	// MinRSAExponent is the least RSA public exponent a published key may
	// carry; 1 or 2 proves nothing and crypto/rsa refuses smaller values.
	MinRSAExponent = 3
	// maxRSAExponent bounds the public exponent to crypto/rsa's maximum
	// (1<<31 - 1, math.MaxInt32), keeping unusable keys out of ParseKeySet.
	maxRSAExponent = math.MaxInt32
	// MinRSAModulusBits is the least RSA modulus length a published key may
	// carry, matching minRSABits in a2a/lib/identitytoken/identitytoken.go.
	MinRSAModulusBits = 2048
)

var (
	// ErrKeyNotFound means a fresh key set was successfully read and does not
	// contain the requested key id. Callers treat this as a token refusal.
	ErrKeyNotFound = errors.New("signing key is not in the published key set")
	// ErrRefreshThrottled means the requested key id is not in the cached set
	// and the set was refreshed too recently (within MinRefresh) to fetch
	// again. Callers treat this as a failure to check, not a refusal.
	ErrRefreshThrottled = errors.New("signing key set was refreshed too recently to refresh again")
	// ErrFetchCanceled means the caller's context ended while waiting on an
	// in-flight key-set fetch. Callers treat this as a failure to check.
	ErrFetchCanceled = errors.New("request ended while signing keys were being fetched")
	// ErrNoRSAKeys means a parsed key set contains no usable RSA key with a
	// non-empty key id.
	ErrNoRSAKeys = errors.New("hold no RSA key")
	// ErrResponseTooLarge means an HTTP JSON response exceeded its size cap.
	ErrResponseTooLarge = errors.New("exceeded the size limit")

	errRequestFailed         = errors.New("could not be requested")
	errDidNotAnswer          = errors.New("did not answer")
	errDidNotArriveWhole     = errors.New("did not arrive whole")
	errDidNotDecode          = errors.New("did not decode")
	errNoFetcher             = errors.New("no key-set fetcher configured")
	errEmptyRSAField         = errors.New("empty modulus or exponent")
	errRSAExponentOutOfRange = errors.New("exponent out of range")
	errRSAModulusTooShort    = errors.New("modulus too short")
)

// HTTPStatusError reports a non-200 HTTP response from a JSON or JWKS fetch.
// It carries only the status code so client-facing errors never leak URLs.
type HTTPStatusError struct {
	StatusCode int
}

// Error returns a concise status description without the endpoint URL.
func (e *HTTPStatusError) Error() string {
	return fmt.Sprintf("answered HTTP %d", e.StatusCode)
}

// Key is one validated RSA public key from a JWK Set together with any
// optional channel endorsements published on the JWK entry (used by Microsoft
// Bot Framework).
type Key struct {
	PublicKey    *rsa.PublicKey
	Endorsements []string
}

// jwkSet is the JSON shape read from a JWK Set document.
type jwkSet struct {
	Keys []struct {
		Kty          string   `json:"kty"`
		Kid          string   `json:"kid"`
		N            string   `json:"n"`
		E            string   `json:"e"`
		Endorsements []string `json:"endorsements"`
	} `json:"keys"`
}

// ParseRSAPublicKey builds a validated RSA public key from a JWK's base64url
// modulus (n) and public exponent (e). It enforces non-empty parameters,
// MinRSAExponent <= e <= maxRSAExponent, and modulus bit length >=
// MinRSAModulusBits.
func ParseRSAPublicKey(n, e string) (*rsa.PublicKey, error) {
	modulus, err := base64.RawURLEncoding.DecodeString(n)
	if err != nil {
		return nil, err
	}
	exponent, err := base64.RawURLEncoding.DecodeString(e)
	if err != nil {
		return nil, err
	}
	if len(modulus) == 0 || len(exponent) == 0 {
		return nil, errEmptyRSAField
	}
	ex := new(big.Int).SetBytes(exponent)
	if !ex.IsInt64() || ex.Int64() > maxRSAExponent || ex.Int64() < MinRSAExponent {
		return nil, errRSAExponentOutOfRange
	}
	pub := &rsa.PublicKey{N: new(big.Int).SetBytes(modulus), E: int(ex.Int64())}
	if pub.N.BitLen() < MinRSAModulusBits {
		return nil, errRSAModulusTooShort
	}
	return pub, nil
}

// ParseKeySet decodes a JWK Set JSON document and returns its valid RSA keys
// keyed by kid. Non-RSA entries, entries without a kid, and RSA keys that fail
// ParseRSAPublicKey are skipped; a set with no usable RSA keys returns
// ErrNoRSAKeys.
func ParseKeySet(document []byte) (map[string]Key, error) {
	var set jwkSet
	if err := json.Unmarshal(document, &set); err != nil {
		return nil, errDidNotDecode
	}
	return keysFromSet(set)
}

func keysFromSet(set jwkSet) (map[string]Key, error) {
	keys := make(map[string]Key, len(set.Keys))
	for _, k := range set.Keys {
		if k.Kty != KeyTypeRSA || k.Kid == "" {
			continue
		}
		pub, err := ParseRSAPublicKey(k.N, k.E)
		if err != nil {
			continue
		}
		keys[k.Kid] = Key{PublicKey: pub, Endorsements: k.Endorsements}
	}
	if len(keys) == 0 {
		return nil, ErrNoRSAKeys
	}
	return keys, nil
}

// FetchJSON reads one bounded JSON document from rawURL using client and
// unmarshals it into dst. Transport errors omit the underlying *url.Error so
// client-facing error messages never leak the endpoint URL.
func FetchJSON(ctx context.Context, client *http.Client, rawURL string, maxBytes int64, dst any) error {
	if client == nil || maxBytes <= 0 {
		return errRequestFailed
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, rawURL, nil)
	if err != nil {
		return errRequestFailed
	}
	resp, err := client.Do(req)
	if err != nil {
		// Drop *url.Error so endpoint URLs and transport internals do not leak.
		return errDidNotAnswer
	}
	defer func() { _ = resp.Body.Close() }()
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxBytes+1))
	if err != nil {
		return errDidNotArriveWhole
	}
	if resp.StatusCode != http.StatusOK {
		return &HTTPStatusError{StatusCode: resp.StatusCode}
	}
	if int64(len(body)) > maxBytes {
		return ErrResponseTooLarge
	}
	if err := json.Unmarshal(body, dst); err != nil {
		return errDidNotDecode
	}
	return nil
}

// FetchKeySet reads a bounded JWK Set JSON document from rawURL and returns
// its validated RSA keys by kid.
func FetchKeySet(ctx context.Context, client *http.Client, rawURL string, maxBytes int64) (map[string]Key, error) {
	var set jwkSet
	if err := FetchJSON(ctx, client, rawURL, maxBytes, &set); err != nil {
		return nil, err
	}
	return keysFromSet(set)
}

// CacheConfig configures a Cache.
type CacheConfig struct {
	// Fetch loads the current key set. It must return a non-empty map on
	// success; an empty map is treated as ErrNoRSAKeys so a broken endpoint
	// never replaces a cached set with an empty one.
	Fetch func(ctx context.Context) (map[string]Key, error)
	// TTL is how long a successfully fetched key set is trusted before a
	// refresh is attempted.
	TTL time.Duration
	// MinRefresh is the least time between two fetch attempts, measured from
	// when the previous attempt started (whether it succeeded or failed).
	MinRefresh time.Duration
	// Now overrides the clock; nil defaults to time.Now.
	Now func() time.Time
}

// Cache caches a published RSA key set with single-flight coalescing and
// separate fetched and attempted timestamps. No network call runs under mu:
// tokens under a cached key continue verifying while a fetch is in flight, and
// concurrent callers that need a fetch wait for the one already running.
type Cache struct {
	fetch      func(ctx context.Context) (map[string]Key, error)
	ttl        time.Duration
	minRefresh time.Duration
	now        func() time.Time

	mu   sync.Mutex
	keys map[string]Key
	// fetched is when the key set was last read successfully; ttl is measured
	// from it. attempted is when a fetch last started, successful or not;
	// minRefresh is measured from it, so a failed refresh retries after
	// minRefresh rather than after ttl.
	fetched     time.Time
	attempted   time.Time
	fetchErr    error
	everFetched bool
	// pending is closed when the fetch in progress ends; nil when none is.
	pending chan struct{}
}

// NewCache builds a Cache from cfg.
func NewCache(cfg CacheConfig) *Cache {
	return &Cache{
		fetch:      cfg.Fetch,
		ttl:        cfg.TTL,
		minRefresh: cfg.MinRefresh,
		now:        cfg.Now,
		keys:       map[string]Key{},
	}
}

func (c *Cache) clock() time.Time {
	if c.now != nil {
		return c.now()
	}
	return time.Now()
}

// Ready reports whether a non-empty key set has been read at least once.
func (c *Cache) Ready() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.everFetched
}

// Warm reads the key set once, bounded by ctx (unlike Lookup, whose fetch
// outlives the requester). It ignores MinRefresh so startup retries follow the
// caller's backoff schedule, and joins an in-flight fetch if one is running.
func (c *Cache) Warm(ctx context.Context) error {
	c.mu.Lock()
	if done := c.pending; done != nil {
		c.mu.Unlock()
		select {
		case <-done:
		case <-ctx.Done():
			return ErrFetchCanceled
		}
		c.mu.Lock()
		err := c.fetchErr
		c.mu.Unlock()
		return err
	}
	done := make(chan struct{})
	c.pending = done
	c.attempted = c.clock()
	c.mu.Unlock()

	return c.finishFetch(ctx, done)
}

// Lookup returns the cached key for kid, fetching a fresh key set when the
// cached set is stale or does not hold kid, rate-limited by MinRefresh.
// Concurrent callers that need a fetch share the one in progress, and the
// initiated fetch runs under context.WithoutCancel(ctx) so a leaving caller
// does not abort it for others. A failed fetch leaves the prior cached set in
// place so cached keys continue verifying through an outage.
//
// Errors are ErrKeyNotFound (a fresh set did not contain kid — caller should
// refuse the token), ErrFetchCanceled (caller's ctx ended while waiting),
// ErrRefreshThrottled (unknown kid within MinRefresh), or the fetch error.
func (c *Cache) Lookup(ctx context.Context, kid string) (Key, error) {
	c.mu.Lock()
	now := c.clock()
	if key, ok := c.keys[kid]; ok && c.everFetched && now.Sub(c.fetched) < c.ttl {
		c.mu.Unlock()
		return key, nil
	}
	fresh := false
	switch {
	case c.pending != nil:
		done := c.pending
		c.mu.Unlock()
		select {
		case <-done:
		case <-ctx.Done():
			return Key{}, ErrFetchCanceled
		}
		c.mu.Lock()
		fresh = true
	case c.attempted.IsZero() || now.Sub(c.attempted) >= c.minRefresh:
		done := make(chan struct{})
		c.pending = done
		c.attempted = now
		c.mu.Unlock()
		// Decouple from the requester's context: other callers may be waiting
		// on this fetch, and a client that leaves must not fail theirs or
		// leave the set unread for the next MinRefresh window. The HTTP
		// client's timeout bounds the fetch.
		_ = c.finishFetch(context.WithoutCancel(ctx), done)
		c.mu.Lock()
		fresh = true
	}
	defer c.mu.Unlock()
	if key, ok := c.keys[kid]; ok {
		return key, nil
	}
	if fresh && c.fetchErr == nil {
		return Key{}, ErrKeyNotFound
	}
	if c.fetchErr != nil {
		return Key{}, c.fetchErr
	}
	return Key{}, ErrRefreshThrottled
}

func (c *Cache) finishFetch(ctx context.Context, done chan struct{}) error {
	completed := false
	defer func() {
		if !completed {
			c.mu.Lock()
			c.pending = nil
			close(done)
			c.mu.Unlock()
		}
	}()
	keys, err := c.runFetch(ctx)
	c.mu.Lock()
	c.record(keys, err)
	c.pending = nil
	close(done)
	fetchErr := c.fetchErr
	completed = true
	c.mu.Unlock()
	return fetchErr
}

func (c *Cache) runFetch(ctx context.Context) (map[string]Key, error) {
	if c.fetch == nil {
		return nil, errNoFetcher
	}
	return c.fetch(ctx)
}

// record stores a fetch's outcome; the caller holds mu. A fetch that fails or
// returns an empty key set leaves the previous keys and fetched timestamp
// untouched.
func (c *Cache) record(keys map[string]Key, err error) {
	if err == nil && len(keys) == 0 {
		err = ErrNoRSAKeys
	}
	c.fetchErr = err
	if err == nil {
		c.keys = keys
		c.fetched = c.clock()
		c.everFetched = true
	}
}
