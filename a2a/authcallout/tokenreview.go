package authcallout

import (
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"golang.org/x/sync/singleflight"
	authnv1 "k8s.io/api/authentication/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
)

const (
	// reviewCacheTTL is how long a successful TokenReview is remembered, so
	// a reconnect burst costs one review per distinct token rather than one
	// per attempt. Failures are never remembered.
	//
	// The number is a security trade and is documented as one: a deleted
	// pod's token keeps opening NEW connections until the entry expires, so
	// the next-connection revocation clock becomes the API server's own
	// success cache (about ten seconds) plus this, about forty seconds in
	// all. The bound on an ALREADY-OPEN connection is the grant TTL and is
	// unchanged. docs/designs/spec-nats-deployment.md carries both clocks.
	reviewCacheTTL = 30 * time.Second

	// cacheKeyMaterialLen is the length of the random key each validator
	// draws at construction for the HMAC its cache entries are keyed by;
	// see cacheKey.
	cacheKeyMaterialLen = 32
)

// reviewSource says whether an attestation came from the API server on this
// call or from the cache of a recent one.
type reviewSource string

const (
	reviewFresh  reviewSource = "fresh"
	reviewCached reviewSource = "cached"
)

// TokenValidator turns a client-presented Kubernetes ServiceAccount token into
// the ServiceAccount username the cluster vouches for.
//
// TokenReview against the local API server is the primary path the deployment
// spec names, and it is deliberately the one with no key handling: the cluster
// is already an OIDC issuer with audience-bound, short-lived, kubelet-rotated
// tokens, and revocation is the issuer's problem, which it has already solved.
// Local JWKS verification is the offline alternative the spec keeps for a
// cluster where the callout must not depend on the API server; it is not
// implemented here, and the seam to add it is this type.
//
// A successful review is remembered for reviewCacheTTL, keyed by an HMAC of
// the token under a key drawn at construction so the token itself is not held
// on the heap (see cacheKey), and concurrent requests for one token share one
// review. The memory is checked twice on a miss, once before the shared call
// and once more as its first step, because a review writes the memory before
// singleflight forgets its key and a presentation can slip between the two;
// without the second check it would start a review of its own. It is safe
// for concurrent use; the callout's worker pool calls it from many goroutines
// at once.
type TokenValidator struct {
	client   kubernetes.Interface
	audience string

	// extraAudiences are the audiences besides the primary one a token may
	// be bound to, each of which keys identity map entries of its own (see
	// Attested.Audience). Empty on a callout that serves the bus audience
	// alone, which is every callout until the operator renders one.
	extraAudiences []string

	// now is injectable for tests. cacheTTL is reviewCacheTTL, or zero in
	// a test that has to see every review. reviewBudget is
	// authDecisionBudget, or the suite's connect budget in its harness.
	now          func() time.Time
	cacheTTL     time.Duration
	reviewBudget time.Duration

	// afterMiss, when set, runs after the first check of the memory has
	// missed and before the shared call is joined. It is nil outside tests;
	// a test sets it to hold a presentation in the window the second check
	// closes, where a review of its token completes and is remembered
	// before it joins.
	afterMiss func()

	// group collapses concurrent reviews of one token into one call.
	group singleflight.Group

	// cacheKeyMaterial keys the HMAC that turns a token into a cache key;
	// random per validator, never written anywhere. See cacheKey.
	cacheKeyMaterial []byte

	mu    sync.Mutex
	cache map[[sha256.Size]byte]cachedReview
}

// cachedReview is one remembered success and when it stops being one.
type cachedReview struct {
	att     Attested
	expires time.Time
}

// reviewed is what one shared call hands to every presentation waiting on
// it: the attestation and whether the call reviewed the token or found it
// remembered on its second check of the memory.
type reviewed struct {
	att    Attested
	source reviewSource
}

// NewTokenValidator builds a validator bound to one primary audience and any
// number of extra ones.
//
// The audience is not optional and it is not decoration. A TokenReview that
// requests no audience validates the token against the API server's own
// default audience, which every ordinary pod's ServiceAccount token already
// carries — so a callout that omits it would accept any token from any pod in
// the cluster as proof of that pod's identity, and any workload able to read
// another pod's default token could authenticate to the bus as it. Binding to
// a dedicated audience means the only tokens the bus accepts are ones minted
// for the bus, by a projected volume that names it.
//
// An extra audience is a second credential for a ServiceAccount the map
// already serves. A ServiceAccount token is issued per pod, so the primary
// audience cannot tell two containers in one pod apart. A token for an extra
// audience resolves to an entry of its own, and mounted into one container
// alone it makes that container a principal apart from its neighbours. Each extra audience keys map
// entries of its own (Identity.Audience), and a token bound to two of the
// audiences this validator accepts is refused rather than resolved, since
// which entry it meant is not something to pick. An extra audience may not be
// empty, padded or named twice. Nothing here can tell whether a value is one
// of the API server's own audiences, which every pod's default token carries:
// naming one would reopen the hole the paragraph above describes, for the
// entries that name it, so the operator that renders the list must not.
func NewTokenValidator(client kubernetes.Interface, audience string, extraAudiences ...string) (*TokenValidator, error) {
	if client == nil {
		return nil, fmt.Errorf("token validator needs a Kubernetes client")
	}
	if audience == "" {
		return nil, fmt.Errorf("token validator needs an audience; see NewTokenValidator on why it may not be empty")
	}
	seen := map[string]bool{audience: true}
	for _, extra := range extraAudiences {
		if extra == "" || strings.TrimSpace(extra) != extra {
			return nil, fmt.Errorf("token validator extra audience %q is empty or padded; see NewTokenValidator on why it may not be empty", extra)
		}
		if seen[extra] {
			return nil, fmt.Errorf("token validator audience %q is named twice", extra)
		}
		seen[extra] = true
	}
	keyMaterial := make([]byte, cacheKeyMaterialLen)
	if _, err := rand.Read(keyMaterial); err != nil {
		return nil, fmt.Errorf("drawing the cache key: %w", err)
	}
	return &TokenValidator{
		client:           client,
		audience:         audience,
		extraAudiences:   slices.Clone(extraAudiences),
		now:              time.Now,
		cacheTTL:         reviewCacheTTL,
		reviewBudget:     authDecisionBudget,
		cacheKeyMaterial: keyMaterial,
		cache:            map[[sha256.Size]byte]cachedReview{},
	}, nil
}

// Attested is what the cluster vouched for about one presented token.
//
// The pod fields are the API server's, not the client's. When a token is minted
// into a pod's projected volume it carries a bound-object reference, and the
// ServiceAccount token authenticator writes that pod's name and UID onto the
// review as Extra fields. A client cannot set them, and the API server stops
// authenticating the token once the pod object is gone. They are what makes one
// credential distinguishable from another when many pods share a
// ServiceAccount, which is the whole of claim narrowing; see session.go.
type Attested struct {
	// ServiceAccount is the full TokenReview username, in the
	// system:serviceaccount:<namespace>:<name> form the identity map is
	// keyed by.
	ServiceAccount string

	// PodName and PodUID are empty when the token is bound to no pod — a
	// legacy Secret-based token, or one minted with no boundObjectRef. An
	// entry that narrows on the pod refuses such a token rather than
	// falling back to whatever the map holds for it.
	PodName string
	PodUID  string

	// Audience is the extra audience the token is bound to, and empty when
	// it is bound to the primary one. Empty for the primary rather than its
	// name so an identity map entry that names no audience, which is every
	// entry written before audiences keyed the map, still means the bus
	// audience whatever this callout is configured to call it.
	Audience string
}

// Validate returns what the cluster vouches for about the token. Every failure
// is an error and no failure returns an identity: a caller that ignores the
// error must not be able to end up with a usable one.
func (v *TokenValidator) Validate(ctx context.Context, token string) (Attested, error) {
	att, _, err := v.validate(ctx, token)
	return att, err
}

// validate is Validate, also saying whether the answer was reviewed on this
// call or remembered from a recent one; the callout logs which.
func (v *TokenValidator) validate(ctx context.Context, token string) (Attested, reviewSource, error) {
	if token == "" {
		return Attested{}, "", fmt.Errorf("no token presented")
	}

	key := v.cacheKey(token)
	if att, ok := v.remembered(key); ok {
		return att, reviewCached, nil
	}
	if v.afterMiss != nil {
		v.afterMiss()
	}

	// One review per token however many connections present it at once:
	// the others wait for the first's answer. DoChan rather than Do so a
	// waiter whose own budget runs out leaves with its context's error
	// instead of outliving it; the review itself goes on for the rest.
	// The review runs on no caller's context, the first's included: the
	// first may have spent most of its budget waiting for a worker slot,
	// and its leaving must not tear down the review the others joined.
	// The review gets the decision budget of its own from the moment it
	// starts.
	results := v.group.DoChan(string(key[:]), func() (any, error) {
		// The memory is read once more here, under the key, before the
		// API server is asked. A review remembers its answer and then
		// returns, and only then does singleflight drop the key; a
		// presentation that missed the memory before that write and
		// reached here after the drop would otherwise review a token
		// the memory already answers. The check before DoChan stays
		// as the fast path: a hit there costs one mutex and no call.
		if att, ok := v.remembered(key); ok {
			return reviewed{att: att, source: reviewCached}, nil
		}
		reviewCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), v.reviewBudget)
		defer cancel()
		att, err := v.review(reviewCtx, token)
		if err != nil {
			return nil, err
		}
		v.remember(key, att)
		return reviewed{att: att, source: reviewFresh}, nil
	})
	select {
	case r := <-results:
		if r.Err != nil {
			return Attested{}, "", r.Err
		}
		answer := r.Val.(reviewed)
		return answer.att, answer.source, nil
	case <-ctx.Done():
		return Attested{}, "", fmt.Errorf("TokenReview call failed: %w", ctx.Err())
	}
}

// cacheKey is the map and singleflight key for a token: HMAC-SHA-256 under
// cacheKeyMaterial, not a bare digest. A bare digest of a credential is a
// fingerprint anyone holding a candidate token can recompute, so the key set
// would let a reader of this process's memory confirm a token it already
// suspects; under a key drawn at construction and held nowhere else, the keys
// say nothing about the tokens outside this process. The same construction
// keys the API server's own token-authenticator cache. It is a cache key,
// not a stored password verifier: the input is a signed ServiceAccount JWT
// with far more entropy than any guess reaches, a work factor would be
// paid on every connection for nothing, and the entry is gone in
// reviewCacheTTL. hash.Hash.Write never returns an error.
func (v *TokenValidator) cacheKey(token string) [sha256.Size]byte {
	mac := hmac.New(sha256.New, v.cacheKeyMaterial)
	mac.Write([]byte(token))
	return [sha256.Size]byte(mac.Sum(nil))
}

// remembered returns a cached success that has not expired.
func (v *TokenValidator) remembered(key [sha256.Size]byte) (Attested, bool) {
	v.mu.Lock()
	defer v.mu.Unlock()
	entry, ok := v.cache[key]
	if !ok || !v.now().Before(entry.expires) {
		return Attested{}, false
	}
	return entry.att, true
}

// remember stores a success until the TTL, and drops every entry that has
// expired while it is there, so the map holds at most the distinct tokens
// seen in one TTL.
func (v *TokenValidator) remember(key [sha256.Size]byte, att Attested) {
	if v.cacheTTL <= 0 {
		return
	}
	now := v.now()
	v.mu.Lock()
	defer v.mu.Unlock()
	for k, entry := range v.cache {
		if !now.Before(entry.expires) {
			delete(v.cache, k)
		}
	}
	v.cache[key] = cachedReview{att: att, expires: now.Add(v.cacheTTL)}
}

// review asks the API server, and refuses every answer short of an
// authenticated ServiceAccount for exactly one of the accepted audiences.
func (v *TokenValidator) review(ctx context.Context, token string) (Attested, error) {
	audiences := append([]string{v.audience}, v.extraAudiences...)
	review, err := v.client.AuthenticationV1().TokenReviews().Create(ctx, &authnv1.TokenReview{
		ObjectMeta: metav1.ObjectMeta{},
		Spec: authnv1.TokenReviewSpec{
			Token:     token,
			Audiences: audiences,
		},
	}, metav1.CreateOptions{})
	if err != nil {
		// The API server being unreachable is not a refusal — it is the
		// callout being unable to decide. Both end in a refused
		// connection, but they are different operational events and the
		// error text has to let 3 AM tell them apart.
		return Attested{}, fmt.Errorf("TokenReview call failed: %w", err)
	}

	if !review.Status.Authenticated {
		if msg := review.Status.Error; msg != "" {
			return Attested{}, fmt.Errorf("token not authenticated: %s", msg)
		}
		return Attested{}, fmt.Errorf("token not authenticated")
	}

	// Checked rather than assumed. The API server returns the intersection
	// of the requested audiences and the token's own, and an authenticator
	// that ignored spec.Audiences would report Authenticated with an
	// audience set that does not contain ours. That combination is exactly
	// the hole the audience binding exists to close, so it is asserted
	// here rather than inferred from Authenticated alone. Exactly one: a
	// token bound to two accepted audiences would resolve to whichever
	// entry was looked up first, and TokenRequest will mint one.
	var matched []string
	for _, a := range audiences {
		if slices.Contains(review.Status.Audiences, a) {
			matched = append(matched, a)
		}
	}
	switch {
	case len(matched) == 0:
		quoted := make([]string, len(audiences))
		for i, a := range audiences {
			quoted[i] = strconv.Quote(a)
		}
		return Attested{}, fmt.Errorf("token authenticated but not for audience %s (got %v)", strings.Join(quoted, " or "), review.Status.Audiences)
	case len(matched) > 1:
		return Attested{}, fmt.Errorf("token authenticated for more than one accepted audience %q, so it names no single identity map entry", matched)
	}
	attestedAudience := matched[0]
	if attestedAudience == v.audience {
		attestedAudience = ""
	}

	username := review.Status.User.Username
	if !strings.HasPrefix(username, ServiceAccountPrefix) ||
		len(strings.Split(username, ":")) != serviceAccountFields {
		// A human or a node authenticating to the bus is not something
		// this deployment has a meaning for, and mapping one would mean
		// the map's keys were no longer all the same kind of thing.
		return Attested{}, fmt.Errorf("authenticated as %q, which is not a ServiceAccount", username)
	}

	return Attested{
		ServiceAccount: username,
		PodName:        extraOne(review.Status.User.Extra, extraPodName),
		PodUID:         extraOne(review.Status.User.Extra, extraPodUID),
		Audience:       attestedAudience,
	}, nil
}

// extraOne reads a single-valued Extra field, and treats anything else as
// absent. Extra is multi-valued by type; the pod fields are written by the
// authenticator as exactly one value each, so a field carrying two of them is
// not something to pick a winner from.
func extraOne(extra map[string]authnv1.ExtraValue, key string) string {
	v, ok := extra[key]
	if !ok || len(v) != 1 {
		return ""
	}
	return v[0]
}
