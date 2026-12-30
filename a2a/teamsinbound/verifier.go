package teamsinbound

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib/jwks"
)

// What a Bot Framework token must say, and how long its keys are kept.
const (
	// botFrameworkIssuer is the issuer of every token Bot Framework sends
	// to a bot's messaging endpoint.
	botFrameworkIssuer = "https://api.botframework.com"
	// httpsScheme is the only URL scheme accepted for the jwks_uri named by
	// Bot Framework's OpenID configuration.
	httpsScheme = "https"
	// signingAlgorithm is the one algorithm accepted. Bot Framework signs
	// with RSA; pinning it before the key is read closes the algorithm
	// confusion family.
	signingAlgorithm = jwks.AlgorithmRS256
	// clockSkew is the tolerance on exp and nbf.
	clockSkew = 5 * time.Minute
	// keysTTL is how long a fetched key set is trusted before it is fetched
	// again; Microsoft rotates on a schedule of days.
	keysTTL = 24 * time.Hour
	// keysMinRefresh bounds how often an unknown key id may trigger a fetch,
	// so a stream of junk tokens cannot make the receiver hammer Microsoft.
	keysMinRefresh = time.Minute
	// keysMaxBytes bounds the OpenID configuration and the key set.
	keysMaxBytes = 1 << 20
	// maxTokenBytes bounds a bearer before it is decoded; a Bot Framework
	// token is well under 4 KiB.
	maxTokenBytes = 16 << 10
	// httpTimeout bounds each fetch of the configuration or the key set.
	httpTimeout = 10 * time.Second
	// warmBackoffFactor doubles the retry interval after each failed startup
	// key-set read up to the caller's ceiling.
	warmBackoffFactor = 2
)

// ErrRefused is the root of every verdict against a token or an activity: a
// caller can tell "this request is not Microsoft's" from "this could not be
// checked". The message under it is what the client is told; it never
// carries the token.
var ErrRefused = errors.New("the request was refused")

// ErrUnchecked is the root of every failure to reach a verdict: the key set
// could not be read, or was read too recently to read again. The client gets
// a 503 and Microsoft retries.
var ErrUnchecked = errors.New("the request could not be checked")

// Verifier checks Bot Framework tokens for one bot against Microsoft's
// published signing keys, which it caches.
type Verifier struct {
	appID           string
	openIDConfigURL string
	client          *http.Client
	now             func() time.Time
	keys            *jwks.Cache
}

// NewVerifier makes a verifier for one bot. openIDConfigURL is where the
// configuration naming the key set is read; the default is Bot Framework's.
func NewVerifier(appID, openIDConfigURL string) *Verifier {
	v := &Verifier{
		appID:           appID,
		openIDConfigURL: openIDConfigURL,
		client:          &http.Client{Timeout: httpTimeout},
		now:             time.Now,
	}
	v.keys = jwks.NewCache(jwks.CacheConfig{
		Fetch:      v.fetchKeys,
		TTL:        keysTTL,
		MinRefresh: keysMinRefresh,
		Now:        func() time.Time { return v.now() },
	})
	return v
}

// Ready reports whether a key set has been read at least once, so a request
// arriving now could be checked.
func (v *Verifier) Ready() bool {
	return v.keys.Ready()
}

// Warm reads the key set once, ahead of the first request, bounded by ctx
// (unlike a request's fetch, which outlives its requester). It announces
// itself through pending like a request's fetch, so a request arriving
// while it runs waits for it rather than starting another.
func (v *Verifier) Warm(ctx context.Context) error {
	err := v.keys.Warm(ctx)
	if errors.Is(err, jwks.ErrFetchCanceled) {
		return fmt.Errorf("%w: the warm-up ended while Microsoft's signing keys were being fetched", ErrUnchecked)
	}
	return err
}

// WarmUntilReady calls Warm until a key set is read or ctx ends, each
// attempt bounded by attemptTimeout, waiting first between the first two
// attempts and twice as long after each failure, up to most. onFail is told
// each failure and the wait before the next attempt. It returns once a key
// set is held, so the receiver's readiness probe, which answers 200 only
// then, recovers on its own from an outage of Microsoft's endpoints at
// startup rather than waiting for someone to restart the pod.
func (v *Verifier) WarmUntilReady(ctx context.Context, attemptTimeout, first, most time.Duration, onFail func(err error, next time.Duration)) {
	wait := first
	for {
		attemptCtx, cancel := context.WithTimeout(ctx, attemptTimeout)
		err := v.Warm(attemptCtx)
		cancel()
		if err == nil || ctx.Err() != nil {
			return
		}
		if onFail != nil {
			onFail(err, wait)
		}
		timer := time.NewTimer(wait)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
		wait = min(wait*warmBackoffFactor, most)
	}
}

type tokenClaims struct {
	Iss        string        `json:"iss"`
	Aud        jwks.Audience `json:"aud"`
	Exp        int64         `json:"exp"`
	Nbf        int64         `json:"nbf"`
	ServiceURL string        `json:"serviceurl"`
}

type openIDConfig struct {
	JWKSURI string `json:"jwks_uri"`
}

// Verify checks that token is Microsoft's, for this bot, current, minted for
// the activity's service, and signed by a key endorsed for the activity's
// channel. Every failure is an ErrRefused or an ErrUnchecked.
func (v *Verifier) Verify(ctx context.Context, token string, act activity) error {
	tok, err := jwks.ParseRS256(token, maxTokenBytes)
	if err != nil {
		return teamsParseError(err)
	}
	sk, err := v.keys.Lookup(ctx, tok.Kid)
	if err != nil {
		switch {
		case errors.Is(err, jwks.ErrKeyNotFound):
			return fmt.Errorf("%w: the token names a signing key Microsoft does not publish", ErrRefused)
		case errors.Is(err, jwks.ErrFetchCanceled):
			return fmt.Errorf("%w: the request ended while Microsoft's signing keys were being fetched", ErrUnchecked)
		case errors.Is(err, jwks.ErrRefreshThrottled):
			return fmt.Errorf("%w: the token names a signing key the cached set does not hold, and the set was refreshed too recently to refresh again", ErrUnchecked)
		default:
			return err
		}
	}
	var claims tokenClaims
	if err := tok.VerifyClaims(sk.PublicKey, &claims); err != nil {
		if errors.Is(err, jwks.ErrInvalidPayload) {
			return fmt.Errorf("%w: the token payload does not decode", ErrRefused)
		}
		return fmt.Errorf("%w: the token signature does not verify", ErrRefused)
	}
	if claims.Iss != botFrameworkIssuer {
		return fmt.Errorf("%w: the token was not issued by Bot Framework", ErrRefused)
	}
	if !claims.Aud.ContainsFold(v.appID) {
		return fmt.Errorf("%w: the token is not for this bot", ErrRefused)
	}
	if err := jwks.CheckTimeClaims(claims.Exp, claims.Nbf, v.now(), clockSkew); err != nil {
		if errors.Is(err, jwks.ErrTokenNotYetValid) {
			return fmt.Errorf("%w: the token is not yet valid", ErrRefused)
		}
		return fmt.Errorf("%w: the token has expired", ErrRefused)
	}
	if !sameServiceURL(claims.ServiceURL, act.ServiceURL) {
		return fmt.Errorf("%w: the token was minted for another service URL than the activity names", ErrRefused)
	}
	if len(sk.Endorsements) > 0 && !slices.Contains(sk.Endorsements, act.ChannelID) {
		return fmt.Errorf("%w: the signing key is not endorsed for the activity's channel", ErrRefused)
	}
	return nil
}

func teamsParseError(err error) error {
	switch {
	case errors.Is(err, jwks.ErrTokenTooLarge):
		return fmt.Errorf("%w: the bearer is larger than any token Microsoft issues", ErrRefused)
	case errors.Is(err, jwks.ErrMalformedToken):
		return fmt.Errorf("%w: the bearer is not shaped like a signed token", ErrRefused)
	case errors.Is(err, jwks.ErrInvalidHeader):
		return fmt.Errorf("%w: the token header does not decode", ErrRefused)
	case errors.Is(err, jwks.ErrUnsupportedAlgorithm):
		return fmt.Errorf("%w: the token is not signed with %s", ErrRefused, signingAlgorithm)
	case errors.Is(err, jwks.ErrMissingKeyID):
		return fmt.Errorf("%w: the token names no signing key", ErrRefused)
	case errors.Is(err, jwks.ErrInvalidSignatureEncoding):
		return fmt.Errorf("%w: the token signature does not decode", ErrRefused)
	default:
		return fmt.Errorf("%w: %v", ErrRefused, err)
	}
}

// sameServiceURL compares the token's service URL with the activity's as
// Bot Framework documents it: equal after a trailing slash is dropped, with
// the scheme and host compared without case. Both must be present.
func sameServiceURL(claimed, named string) bool {
	c, err := url.Parse(strings.TrimSuffix(strings.TrimSpace(claimed), "/"))
	if err != nil || c.Host == "" {
		return false
	}
	n, err := url.Parse(strings.TrimSuffix(strings.TrimSpace(named), "/"))
	if err != nil || n.Host == "" {
		return false
	}
	return strings.EqualFold(c.Scheme, n.Scheme) && strings.EqualFold(c.Host, n.Host) && c.Path == n.Path
}

// fetchKeys reads the OpenID configuration, then the key set it names, and
// returns the RSA keys by id with their endorsements.
func (v *Verifier) fetchKeys(ctx context.Context) (map[string]jwks.Key, error) {
	var cfg openIDConfig
	if err := jwks.FetchJSON(ctx, v.client, v.openIDConfigURL, keysMaxBytes, &cfg); err != nil {
		return nil, fmt.Errorf("%w: Microsoft's OpenID configuration %v", ErrUnchecked, err)
	}
	u, err := url.Parse(cfg.JWKSURI)
	if err != nil || u.Scheme != httpsScheme || u.Host == "" {
		return nil, fmt.Errorf("%w: Microsoft's OpenID configuration names no https key set", ErrUnchecked)
	}
	keys, err := jwks.FetchKeySet(ctx, v.client, cfg.JWKSURI, keysMaxBytes)
	if err != nil {
		return nil, fmt.Errorf("%w: Microsoft's signing keys %v", ErrUnchecked, err)
	}
	return keys, nil
}
