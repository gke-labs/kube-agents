package jwks

import (
	"context"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"math/big"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

var (
	testKeysOnce sync.Once
	testKey1     *rsa.PrivateKey
	testKey2     *rsa.PrivateKey
	testWeakKey  *rsa.PrivateKey
)

func testRSAKeys(t *testing.T) (primary, rotated, weak *rsa.PrivateKey) {
	t.Helper()
	testKeysOnce.Do(func() {
		var err error
		if testKey1, err = rsa.GenerateKey(rand.Reader, 2048); err != nil {
			panic(err)
		}
		if testKey2, err = rsa.GenerateKey(rand.Reader, 2048); err != nil {
			panic(err)
		}
		if testWeakKey, err = rsa.GenerateKey(rand.Reader, 1024); err != nil {
			panic(err)
		}
	})
	return testKey1, testKey2, testWeakKey
}

func b64Int(v *big.Int) string {
	return base64.RawURLEncoding.EncodeToString(v.Bytes())
}

func mintToken(t *testing.T, key *rsa.PrivateKey, header, claims map[string]any) string {
	t.Helper()
	h, err := json.Marshal(header)
	if err != nil {
		t.Fatal(err)
	}
	c, err := json.Marshal(claims)
	if err != nil {
		t.Fatal(err)
	}
	input := base64.RawURLEncoding.EncodeToString(h) + "." + base64.RawURLEncoding.EncodeToString(c)
	digest := sha256.Sum256([]byte(input))
	sig, err := rsa.SignPKCS1v15(rand.Reader, key, crypto.SHA256, digest[:])
	if err != nil {
		t.Fatal(err)
	}
	return input + "." + base64.RawURLEncoding.EncodeToString(sig)
}

func jwksJSON(t *testing.T, entries []map[string]any) []byte {
	t.Helper()
	b, err := json.Marshal(map[string]any{"keys": entries})
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func rsaEntry(kid string, pub *rsa.PublicKey, endorsements ...string) map[string]any {
	entry := map[string]any{
		"kty": KeyTypeRSA,
		"kid": kid,
		"n":   b64Int(pub.N),
		"e":   b64Int(big.NewInt(int64(pub.E))),
	}
	if len(endorsements) > 0 {
		entry["endorsements"] = endorsements
	}
	return entry
}

func TestParseRSAPublicKey(t *testing.T) {
	t.Parallel()
	primary, _, weak := testRSAKeys(t)
	validN := b64Int(primary.N)
	validE := b64Int(big.NewInt(int64(primary.E)))

	pub, err := ParseRSAPublicKey(validN, validE)
	if err != nil {
		t.Fatalf("2048-bit key rejected: %v", err)
	}
	if pub.N.Cmp(primary.N) != 0 || pub.E != primary.E {
		t.Fatalf("parsed key does not match input")
	}

	paddedWeak := make([]byte, 256)
	weak.N.FillBytes(paddedWeak)
	bits2047 := make([]byte, 256)
	bits2047[0] = 0x7f
	expTooLarge := make([]byte, 5)
	expTooLarge[0] = 1

	cases := map[string]struct {
		n, e string
	}{
		"1024-bit modulus":             {b64Int(weak.N), validE},
		"zero-padded 1024-bit modulus": {base64.RawURLEncoding.EncodeToString(paddedWeak), validE},
		"2047-bit modulus":             {base64.RawURLEncoding.EncodeToString(bits2047), validE},
		"empty modulus":                {"", validE},
		"empty exponent":               {validN, ""},
		"exponent 0":                   {validN, base64.RawURLEncoding.EncodeToString([]byte{0})},
		"exponent 1":                   {validN, base64.RawURLEncoding.EncodeToString([]byte{1})},
		"exponent 2":                   {validN, base64.RawURLEncoding.EncodeToString([]byte{2})},
		"exponent exceeds uint32":      {validN, base64.RawURLEncoding.EncodeToString(expTooLarge)},
		"invalid base64 modulus":       {"not=base64!", validE},
		"invalid base64 exponent":      {validN, "AQAB="},
	}
	for name, tc := range cases {
		if _, err := ParseRSAPublicKey(tc.n, tc.e); err == nil {
			t.Errorf("%s: ParseRSAPublicKey unexpectedly accepted invalid key", name)
		}
	}
}

func TestParseKeySet(t *testing.T) {
	t.Parallel()
	primary, _, weak := testRSAKeys(t)

	doc := jwksJSON(t, []map[string]any{
		{"kty": "EC", "kid": "ec-1", "crv": "P-256", "x": "AA", "y": "AA"},
		{"kty": "RSA", "kid": "", "n": b64Int(primary.N), "e": b64Int(big.NewInt(int64(primary.E)))},
		rsaEntry("weak-1", &weak.PublicKey, "msteams"),
		rsaEntry("k1", &primary.PublicKey, "msteams", "directline"),
	})
	keys, err := ParseKeySet(doc)
	if err != nil {
		t.Fatalf("ParseKeySet: %v", err)
	}
	if len(keys) != 1 {
		t.Fatalf("len(keys) = %d, want 1", len(keys))
	}
	k, ok := keys["k1"]
	if !ok || k.PublicKey.N.Cmp(primary.N) != 0 {
		t.Fatalf("missing or wrong k1: %+v", k)
	}
	if len(k.Endorsements) != 2 || k.Endorsements[0] != "msteams" || k.Endorsements[1] != "directline" {
		t.Fatalf("endorsements = %v", k.Endorsements)
	}

	if _, err := ParseKeySet(jwksJSON(t, []map[string]any{
		{"kty": "EC", "kid": "ec-1"},
		rsaEntry("weak-only", &weak.PublicKey),
	})); !errors.Is(err, ErrNoRSAKeys) {
		t.Fatalf("no usable RSA keys: err = %v, want ErrNoRSAKeys", err)
	}
	if _, err := ParseKeySet([]byte("not-json")); err == nil {
		t.Fatal("invalid JSON accepted")
	}
}

func TestFetchJSONAndFetchKeySet(t *testing.T) {
	t.Parallel()
	primary, _, _ := testRSAKeys(t)

	t.Run("success", func(t *testing.T) {
		t.Parallel()
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			_, _ = w.Write(jwksJSON(t, []map[string]any{rsaEntry("k1", &primary.PublicKey, "msteams")}))
		}))
		t.Cleanup(srv.Close)

		keys, err := FetchKeySet(context.Background(), srv.Client(), srv.URL, 64<<10)
		if err != nil {
			t.Fatalf("FetchKeySet: %v", err)
		}
		if _, ok := keys["k1"]; !ok {
			t.Fatalf("missing k1 in %+v", keys)
		}
	})

	t.Run("non-200 status", func(t *testing.T) {
		t.Parallel()
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusServiceUnavailable)
		}))
		t.Cleanup(srv.Close)

		_, err := FetchKeySet(context.Background(), srv.Client(), srv.URL, 64<<10)
		var statusErr *HTTPStatusError
		if !errors.As(err, &statusErr) || statusErr.StatusCode != http.StatusServiceUnavailable {
			t.Fatalf("err = %v, want HTTPStatusError(503)", err)
		}
		if strings.Contains(err.Error(), srv.URL) {
			t.Errorf("error leaks URL: %v", err)
		}
	})

	t.Run("oversized body rejected", func(t *testing.T) {
		t.Parallel()
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			_, _ = w.Write([]byte(`{"pad":"` + strings.Repeat("a", 512) + `"}`))
		}))
		t.Cleanup(srv.Close)

		var dst map[string]string
		if err := FetchJSON(context.Background(), srv.Client(), srv.URL, 128, &dst); !errors.Is(err, ErrResponseTooLarge) {
			t.Fatalf("err = %v, want ErrResponseTooLarge", err)
		}
	})

	t.Run("transport error omits URL", func(t *testing.T) {
		t.Parallel()
		srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
		url := srv.URL
		srv.Close()

		_, err := FetchKeySet(context.Background(), srv.Client(), url, 64<<10)
		if err == nil {
			t.Fatal("expected transport error")
		}
		if strings.Contains(err.Error(), url) {
			t.Errorf("transport error leaks URL: %v", err)
		}
	})

	t.Run("nil client or non-positive limit rejected", func(t *testing.T) {
		t.Parallel()
		var dst map[string]any
		if err := FetchJSON(context.Background(), nil, "https://example.invalid/keys", 1024, &dst); err == nil {
			t.Error("nil client accepted")
		}
		if err := FetchJSON(context.Background(), &http.Client{}, "https://example.invalid/keys", 0, &dst); err == nil {
			t.Error("zero maxBytes accepted")
		}
	})
}

func TestParseRS256AndVerifyClaims(t *testing.T) {
	t.Parallel()
	primary, rotated, weak := testRSAKeys(t)

	valid := mintToken(t, primary,
		map[string]any{"alg": AlgorithmRS256, "typ": "JWT", "kid": "k1"},
		map[string]any{"sub": "user-1", "aud": "app-1"},
	)
	tok, err := ParseRS256(valid, 16<<10)
	if err != nil {
		t.Fatalf("ParseRS256: %v", err)
	}
	if tok.Kid != "k1" {
		t.Fatalf("Kid = %q, want k1", tok.Kid)
	}
	var claims struct {
		Sub string   `json:"sub"`
		Aud Audience `json:"aud"`
	}
	if err := tok.VerifyClaims(&primary.PublicKey, &claims); err != nil {
		t.Fatalf("VerifyClaims: %v", err)
	}
	if claims.Sub != "user-1" || !claims.Aud.ContainsFold("APP-1") {
		t.Fatalf("claims = %+v", claims)
	}

	// Wrong key, nil key, or weak key directly passed to VerifyClaims.
	if err := tok.VerifyClaims(&rotated.PublicKey, &claims); !errors.Is(err, ErrSignatureInvalid) {
		t.Errorf("wrong key: err = %v, want ErrSignatureInvalid", err)
	}
	if err := tok.VerifyClaims(nil, &claims); !errors.Is(err, ErrSignatureInvalid) {
		t.Errorf("nil key: err = %v, want ErrSignatureInvalid", err)
	}
	weakTok, err := ParseRS256(mintToken(t, weak,
		map[string]any{"alg": AlgorithmRS256, "kid": "weak"},
		map[string]any{"sub": "user-1"},
	), 16<<10)
	if err != nil {
		t.Fatalf("ParseRS256 weak token: %v", err)
	}
	if err := weakTok.VerifyClaims(&weak.PublicKey, &claims); !errors.Is(err, ErrSignatureInvalid) {
		t.Errorf("weak key passed directly to VerifyClaims: err = %v, want ErrSignatureInvalid", err)
	}

	// Signed non-JSON payload reaches ErrInvalidPayload only after valid signature.
	hdr, _ := json.Marshal(map[string]any{"alg": AlgorithmRS256, "kid": "k1"})
	input := base64.RawURLEncoding.EncodeToString(hdr) + "." + base64.RawURLEncoding.EncodeToString([]byte("not-json"))
	digest := sha256.Sum256([]byte(input))
	sig, err := rsa.SignPKCS1v15(rand.Reader, primary, crypto.SHA256, digest[:])
	if err != nil {
		t.Fatal(err)
	}
	badPayloadTok, err := ParseRS256(input+"."+base64.RawURLEncoding.EncodeToString(sig), 16<<10)
	if err != nil {
		t.Fatalf("ParseRS256 bad payload: %v", err)
	}
	if err := badPayloadTok.VerifyClaims(&primary.PublicKey, &claims); !errors.Is(err, ErrInvalidPayload) {
		t.Errorf("non-JSON signed payload: err = %v, want ErrInvalidPayload", err)
	}

	// Parse failure modes.
	parts := strings.Split(valid, ".")
	parseCases := map[string]struct {
		raw      string
		maxBytes int
		want     error
	}{
		"exceeds maxBytes":          {valid, len(valid) - 1, ErrTokenTooLarge},
		"non-positive maxBytes":     {valid, 0, ErrTokenTooLarge},
		"two segments":              {parts[0] + "." + parts[1], 16 << 10, ErrMalformedToken},
		"four segments":             {valid + ".extra", 16 << 10, ErrMalformedToken},
		"empty segment":             {parts[0] + ".." + parts[2], 16 << 10, ErrMalformedToken},
		"padded signature":          {parts[0] + "." + parts[1] + ".c2ln=", 16 << 10, ErrMalformedToken},
		"non-base64url chars":       {parts[0] + "." + parts[1] + ".ab+cd/ef", 16 << 10, ErrMalformedToken},
		"header not JSON":           {"bm90LWpzb24." + parts[1] + "." + parts[2], 16 << 10, ErrInvalidHeader},
		"alg none":                  {mintToken(t, primary, map[string]any{"alg": "none", "kid": "k1"}, map[string]any{}), 16 << 10, ErrUnsupportedAlgorithm},
		"alg HS256":                 {mintToken(t, primary, map[string]any{"alg": "HS256", "kid": "k1"}, map[string]any{}), 16 << 10, ErrUnsupportedAlgorithm},
		"missing kid":               {mintToken(t, primary, map[string]any{"alg": AlgorithmRS256}, map[string]any{}), 16 << 10, ErrMissingKeyID},
		"bad signature b64u length": {parts[0] + "." + parts[1] + ".a", 16 << 10, ErrInvalidSignatureEncoding},
	}
	for name, tc := range parseCases {
		if _, err := ParseRS256(tc.raw, tc.maxBytes); !errors.Is(err, tc.want) {
			t.Errorf("%s: err = %v, want %v", name, err, tc.want)
		}
	}
}

func TestAudienceUnmarshalAndContainsFold(t *testing.T) {
	t.Parallel()
	var single Audience
	if err := json.Unmarshal([]byte(`"App-ID"`), &single); err != nil {
		t.Fatalf("single string: %v", err)
	}
	if len(single) != 1 || !single.ContainsFold("app-id") || single.ContainsFold("other") {
		t.Fatalf("single = %v", single)
	}

	var multi Audience
	if err := json.Unmarshal([]byte(`["other","api://App-ID"]`), &multi); err != nil {
		t.Fatalf("string array: %v", err)
	}
	if len(multi) != 2 || !multi.ContainsFold("API://app-id") {
		t.Fatalf("multi = %v", multi)
	}

	var nullAud Audience = Audience{"preset"}
	if err := json.Unmarshal([]byte(`null`), &nullAud); err != nil {
		t.Fatalf("null: %v", err)
	}
	if len(nullAud) != 0 {
		t.Fatalf("null audience = %v, want empty", nullAud)
	}

	var bad Audience
	if err := json.Unmarshal([]byte(`123`), &bad); err == nil {
		t.Fatal("numeric aud unexpectedly accepted")
	}
}

func TestCheckTimeClaims(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)
	const skew = 5 * time.Minute

	cases := map[string]struct {
		exp, nbf int64
		now      time.Time
		want     error
	}{
		"valid window":                     {now.Add(time.Hour).Unix(), now.Add(-time.Minute).Unix(), now, nil},
		"no nbf":                           {now.Add(time.Hour).Unix(), 0, now, nil},
		"missing exp":                      {0, 0, now, ErrTokenExpired},
		"negative exp":                     {-1, 0, now, ErrTokenExpired},
		"1ns before exp+skew is valid":     {now.Add(-skew).Unix(), 0, now.Add(-time.Nanosecond), nil},
		"exact exp+skew is expired":        {now.Add(-skew).Unix(), 0, now, ErrTokenExpired},
		"past exp+skew is expired":         {now.Add(-skew - time.Second).Unix(), 0, now, ErrTokenExpired},
		"exact nbf-skew is valid":          {now.Add(time.Hour).Unix(), now.Add(skew).Unix(), now, nil},
		"1ns before nbf-skew is not valid": {now.Add(time.Hour).Unix(), now.Add(skew).Unix(), now.Add(-time.Nanosecond), ErrTokenNotYetValid},
		"future nbf is not valid":          {now.Add(time.Hour).Unix(), now.Add(skew + time.Second).Unix(), now, ErrTokenNotYetValid},
		"huge nbf does not wrap to past":   {now.Add(time.Hour).Unix(), math.MaxInt64, now, ErrTokenNotYetValid},
		"huge exp is rejected":             {math.MaxInt64, 0, now, ErrTokenExpired},
	}
	for name, tc := range cases {
		err := CheckTimeClaims(tc.exp, tc.nbf, tc.now, skew)
		if !errors.Is(err, tc.want) {
			t.Errorf("%s: err = %v, want %v", name, err, tc.want)
		}
	}
}

func TestCacheFetchedVsAttemptedAndSingleFlight(t *testing.T) {
	t.Parallel()
	primary, rotated, _ := testRSAKeys(t)

	t.Run("failed refresh retries after MinRefresh without extending TTL", func(t *testing.T) {
		t.Parallel()
		clock := time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)
		var mu sync.Mutex
		published := map[string]Key{"k1": {PublicKey: &primary.PublicKey}}
		var fetchErr error
		var fetches atomic.Int64

		cache := NewCache(CacheConfig{
			TTL:        24 * time.Hour,
			MinRefresh: time.Minute,
			Now:        func() time.Time { return clock },
			Fetch: func(context.Context) (map[string]Key, error) {
				fetches.Add(1)
				mu.Lock()
				defer mu.Unlock()
				if fetchErr != nil {
					return nil, fetchErr
				}
				cp := make(map[string]Key, len(published))
				for k, v := range published {
					cp[k] = v
				}
				return cp, nil
			},
		})
		if cache.Ready() {
			t.Fatal("cache ready before first fetch")
		}
		if _, err := cache.Lookup(context.Background(), "k1"); err != nil {
			t.Fatalf("initial lookup: %v", err)
		}
		if !cache.Ready() || fetches.Load() != 1 {
			t.Fatalf("ready=%v fetches=%d", cache.Ready(), fetches.Load())
		}

		// Unknown key inside MinRefresh is throttled with no fetch.
		if _, err := cache.Lookup(context.Background(), "k2"); !errors.Is(err, ErrRefreshThrottled) {
			t.Fatalf("inside MinRefresh: err = %v, want ErrRefreshThrottled", err)
		}
		if fetches.Load() != 1 {
			t.Fatalf("fetches = %d, want 1", fetches.Load())
		}

		// Failed unknown-key fetch just before TTL must NOT extend TTL.
		clock = clock.Add(23 * time.Hour)
		mu.Lock()
		fetchErr = errors.New("upstream 503")
		mu.Unlock()
		if _, err := cache.Lookup(context.Background(), "k2"); err == nil || errors.Is(err, ErrKeyNotFound) {
			t.Fatalf("outage unknown key: err = %v, want fetch error", err)
		}
		if fetches.Load() != 2 {
			t.Fatalf("fetches = %d, want 2", fetches.Load())
		}

		// At original TTL expiry, stale set tries a refresh; while failing,
		// cached k1 still verifies and retries after MinRefresh (not TTL).
		clock = clock.Add(time.Hour)
		if _, err := cache.Lookup(context.Background(), "k1"); err != nil {
			t.Fatalf("cached key during outage: %v", err)
		}
		if fetches.Load() != 3 {
			t.Fatalf("fetches at TTL = %d, want 3", fetches.Load())
		}
		clock = clock.Add(30 * time.Second)
		if _, err := cache.Lookup(context.Background(), "k1"); err != nil {
			t.Fatalf("cached key inside backoff: %v", err)
		}
		if fetches.Load() != 3 {
			t.Fatalf("fetches inside backoff = %d, want 3", fetches.Load())
		}

		// Recovery past MinRefresh picks up rotated k2 and revokes k1.
		mu.Lock()
		fetchErr = nil
		published = map[string]Key{"k2": {PublicKey: &rotated.PublicKey}}
		mu.Unlock()
		clock = clock.Add(30 * time.Second)
		if _, err := cache.Lookup(context.Background(), "k1"); !errors.Is(err, ErrKeyNotFound) {
			t.Fatalf("revoked key after recovery: err = %v, want ErrKeyNotFound", err)
		}
		if fetches.Load() != 4 {
			t.Fatalf("fetches on recovery = %d, want 4", fetches.Load())
		}
		if _, err := cache.Lookup(context.Background(), "k2"); err != nil {
			t.Fatalf("rotated key from fresh cache: %v", err)
		}
		if fetches.Load() != 4 {
			t.Fatalf("fetches from fresh cache = %d, want 4", fetches.Load())
		}
	})

	t.Run("empty keyset never overwrites cache or advances fetched", func(t *testing.T) {
		t.Parallel()
		clock := time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)
		returnEmpty := false
		cache := NewCache(CacheConfig{
			TTL:        time.Hour,
			MinRefresh: time.Minute,
			Now:        func() time.Time { return clock },
			Fetch: func(context.Context) (map[string]Key, error) {
				if returnEmpty {
					return map[string]Key{}, nil
				}
				return map[string]Key{"k1": {PublicKey: &primary.PublicKey}}, nil
			},
		})
		if _, err := cache.Lookup(context.Background(), "k1"); err != nil {
			t.Fatalf("initial: %v", err)
		}
		returnEmpty = true
		clock = clock.Add(2 * time.Hour)
		if _, err := cache.Lookup(context.Background(), "k1"); err != nil {
			t.Fatalf("existing key should still verify when refresh returns empty: %v", err)
		}
		if _, err := cache.Lookup(context.Background(), "k2"); !errors.Is(err, ErrNoRSAKeys) {
			t.Fatalf("unknown key after empty refresh: err = %v, want ErrNoRSAKeys", err)
		}
	})

	t.Run("single-flight coalescing, unlocked mutex during fetch, and Warm respects ctx", func(t *testing.T) {
		t.Parallel()
		clock := time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)
		started := make(chan struct{}, 2)
		release := make(chan struct{})
		var fetches atomic.Int64

		cache := NewCache(CacheConfig{
			TTL:        time.Hour,
			MinRefresh: time.Minute,
			Now:        func() time.Time { return clock },
			Fetch: func(ctx context.Context) (map[string]Key, error) {
				n := fetches.Add(1)
				if n == 1 {
					return map[string]Key{"k1": {PublicKey: &primary.PublicKey}}, nil
				}
				started <- struct{}{}
				select {
				case <-release:
					return map[string]Key{
						"k1": {PublicKey: &primary.PublicKey},
						"k2": {PublicKey: &rotated.PublicKey},
					}, nil
				case <-ctx.Done():
					return nil, ctx.Err()
				}
			},
		})
		if err := cache.Warm(context.Background()); err != nil || !cache.Ready() {
			t.Fatalf("initial Warm: err=%v ready=%v", err, cache.Ready())
		}

		// Trigger a second fetch for unknown k2 past MinRefresh.
		clock = clock.Add(2 * time.Minute)
		const waiters = 6
		var wg sync.WaitGroup
		errs := make(chan error, waiters)
		for i := 0; i < waiters; i++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				_, err := cache.Lookup(context.Background(), "k2")
				errs <- err
			}()
		}
		<-started

		// While the fetch is in flight: mu is not held and cached k1 verifies immediately.
		if _, err := cache.Lookup(context.Background(), "k1"); err != nil {
			t.Fatalf("cached key blocked or failed during in-flight fetch: %v", err)
		}

		// A waiting caller whose ctx cancels receives ErrFetchCanceled without
		// aborting the shared fetch.
		canceledCtx, cancel := context.WithCancel(context.Background())
		cancel()
		if _, err := cache.Lookup(canceledCtx, "k2"); !errors.Is(err, ErrFetchCanceled) {
			t.Fatalf("canceled waiter: err = %v, want ErrFetchCanceled", err)
		}

		close(release)
		wg.Wait()
		close(errs)
		for err := range errs {
			if err != nil {
				t.Errorf("waiting caller failed: %v", err)
			}
		}
		if got := fetches.Load(); got != 2 {
			t.Fatalf("fetches = %d, want 2 (1 warm + 1 coalesced)", got)
		}
	})

	t.Run("Warm ignores MinRefresh and respects caller context", func(t *testing.T) {
		t.Parallel()
		clock := time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)
		var fetches atomic.Int64
		cache := NewCache(CacheConfig{
			TTL:        time.Hour,
			MinRefresh: time.Minute,
			Now:        func() time.Time { return clock },
			Fetch: func(ctx context.Context) (map[string]Key, error) {
				n := fetches.Add(1)
				if n == 1 {
					return nil, fmt.Errorf("startup outage")
				}
				if err := ctx.Err(); err != nil {
					return nil, err
				}
				return map[string]Key{"k1": {PublicKey: &primary.PublicKey}}, nil
			},
		})
		if err := cache.Warm(context.Background()); err == nil || cache.Ready() {
			t.Fatalf("first Warm: err=%v ready=%v", err, cache.Ready())
		}
		// Immediately retry (0s elapsed, well inside MinRefresh): Warm must still run.
		canceledCtx, cancel := context.WithCancel(context.Background())
		cancel()
		if err := cache.Warm(canceledCtx); !errors.Is(err, context.Canceled) || cache.Ready() {
			t.Fatalf("canceled Warm: err=%v ready=%v", err, cache.Ready())
		}
		if err := cache.Warm(context.Background()); err != nil || !cache.Ready() {
			t.Fatalf("recovery Warm: err=%v ready=%v", err, cache.Ready())
		}
		if fetches.Load() != 3 {
			t.Fatalf("fetches = %d, want 3", fetches.Load())
		}
	})

	t.Run("Fetch panic clears pending so later lookups recover", func(t *testing.T) {
		t.Parallel()
		var calls atomic.Int64
		cache := NewCache(CacheConfig{
			TTL:        time.Hour,
			MinRefresh: 0,
			Fetch: func(context.Context) (map[string]Key, error) {
				if calls.Add(1) == 1 {
					panic("boom")
				}
				return map[string]Key{"k1": {PublicKey: &primary.PublicKey}}, nil
			},
		})
		func() {
			defer func() { _ = recover() }()
			_, _ = cache.Lookup(context.Background(), "k1")
		}()
		got, err := cache.Lookup(context.Background(), "k1")
		if err != nil || got.PublicKey == nil {
			t.Fatalf("post-panic Lookup: got=%+v err=%v", got, err)
		}
	})
}

func TestParseRSAPublicKeyRejectsExponentAboveMaxInt32(t *testing.T) {
	t.Parallel()
	key, _, _ := testRSAKeys(t)
	n := base64.RawURLEncoding.EncodeToString(key.N.Bytes())
	tooLargeExp := base64.RawURLEncoding.EncodeToString([]byte{0x80, 0x00, 0x00, 0x00}) // math.MaxInt32 + 1
	if _, err := ParseRSAPublicKey(n, tooLargeExp); !errors.Is(err, errRSAExponentOutOfRange) {
		t.Fatalf("ParseRSAPublicKey(e=math.MaxInt32+1): err = %v, want errRSAExponentOutOfRange", err)
	}
}
