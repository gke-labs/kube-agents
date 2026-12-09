// Package tokenreview is a k8sapiproxy.CallerAuthenticator that admits a caller whose bearer
// token a Kubernetes TokenReview accepts for a configured audience, from the pod the token was
// issued to (podbinding.go). It lives outside the core package so an embedder that
// authenticates callers another way does not import client-go or the API server's
// authenticator and token-cache packages.
package tokenreview

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"net/http"
	"slices"
	"strings"
	"time"

	authenticationv1 "k8s.io/api/authentication/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/sets"
	"k8s.io/apiserver/pkg/authentication/authenticator"
	"k8s.io/apiserver/pkg/authentication/request/bearertoken"
	"k8s.io/apiserver/pkg/authentication/token/cache"
	"k8s.io/apiserver/pkg/authentication/user"
	authenticationv1client "k8s.io/client-go/kubernetes/typed/authentication/v1"
	corev1client "k8s.io/client-go/kubernetes/typed/core/v1"
	"k8s.io/client-go/rest"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
)

const (
	// defaultTokenReviewCacheTTL bounds how long a token stays accepted after it is revoked
	// or expires; kube-apiserver uses the same for delegated authentication.
	defaultTokenReviewCacheTTL = 10 * time.Second
	tokenReviewTimeout         = 10 * time.Second
	// tokenReviewQPS and tokenReviewBurst replace client-go's 5 and 10, which a burst of
	// unknown tokens would exhaust; kube-apiserver's delegated authentication uses the same.
	tokenReviewQPS   = 200
	tokenReviewBurst = 400
)

var errNotAuthenticated = errors.New("the caller's token was not accepted")

// Config configures NewAuthenticator.
type Config struct {
	// Kubernetes reaches the API server that reviews caller tokens, as the proxy's own
	// identity, which needs create on tokenreviews, and get on pods in every namespace whose
	// pods call the proxy (see podBinder). Required; rest.InClusterConfig in a pod.
	Kubernetes *rest.Config
	// Audience is the audience a caller's token must be issued for. Set it to one the API
	// server does not accept, so a token sent to the proxy cannot be used against the API
	// server directly. Comma-separated values are split. Either Audience, Audiences, or
	// AudienceCallers is required.
	Audience string
	// Audiences lists additional accepted TokenReview audiences bound to AllowedCallers.
	Audiences []string
	// AllowedCallers are the usernames admitted for Audience / Audiences, such as
	// "system:serviceaccount:<namespace>:<name>".
	AllowedCallers []string
	// AudienceCallers binds additional audiences to their own allowed caller usernames, so a
	// caller admitted for one audience cannot authenticate with another audience's token.
	AudienceCallers map[string][]string
	// ReloadableAudienceCallers binds additional audiences to caller sets whose members may
	// change while the authenticator runs (CallerSet): each request is checked against the
	// set as it is then. The audiences themselves are fixed at construction. A caller that
	// AllowedCallers, AudienceCallers or another reloadable set admits is refused for a
	// reloadable audience, checked per request, since a set that changes can't be checked
	// once: a caller is admitted for one audience. An empty set admits no one, and so does
	// one set bound to two audiences, since each audience's check finds the caller in the
	// other's set. A key is one audience, not a comma-separated list, and must not repeat an
	// audience Audience, Audiences or AudienceCallers binds to callers. A nil set, including a
	// nil *CallerList, is refused at construction. The check is made when a request is
	// authenticated, so a long-running request (a watch, an exec stream) admitted before
	// its caller left the set runs on until it ends; closing those is the set owner's job.
	ReloadableAudienceCallers map[string]CallerSet
	// CacheTTL is how long a review is reused; defaultTokenReviewCacheTTL when zero. A
	// caller pod's addresses are reused for the same time, at most maxPodLookupTTL.
	CacheTTL time.Duration
	// Logger receives the line that says the proxy may not read a caller's pod; slog.Default()
	// when nil.
	Logger *slog.Logger
}

type tokenReviewAuthenticator struct {
	audiences         authenticator.Audiences
	allowedByAudience map[string]sets.Set[string]
	// fixedCallers is every caller allowedByAudience admits, for the reloadable sets'
	// one-audience check.
	fixedCallers sets.Set[string]
	reloadable   map[string]CallerSet
	bearer       authenticator.Request
	pods         *podBinder
}

// NewAuthenticator returns a k8sapiproxy.CallerAuthenticator that accepts a bearer token in
// the Authorization header when a TokenReview finds it valid for a configured audience and
// its user is in that audience's allowed caller set, and the request comes from the pod the
// token was issued to: the TokenReview names the pod, and the request's direct peer has to be
// one of that pod's addresses (podBinder). A token that names no pod is refused. The caller it
// returns carries the review's status.user.extra as CallerIdentity.Extra. Reviews that accept
// or refuse the token are cached for cfg.CacheTTL; a review that fails is not.
func NewAuthenticator(cfg Config) (k8sapiproxy.CallerAuthenticator, error) {
	if cfg.Kubernetes == nil {
		return nil, errors.New("tokenreview: Config.Kubernetes is required")
	}
	var audiences authenticator.Audiences
	seenAudiences := sets.New[string]()
	allowedByAudience := make(map[string]sets.Set[string])
	callerPrimaryAudience := make(map[string]string)

	normalizeCallers := func(callers []string) sets.Set[string] {
		out := sets.New[string]()
		for _, c := range callers {
			if c = strings.TrimSpace(c); c != "" {
				out.Insert(c)
			}
		}
		return out
	}

	primaryCallers := normalizeCallers(cfg.AllowedCallers)
	if primaryCallers.Len() > 0 {
		for _, raw := range append([]string{cfg.Audience}, cfg.Audiences...) {
			for _, entry := range strings.Split(raw, ",") {
				aud := strings.TrimSpace(entry)
				if aud == "" {
					continue
				}
				if !seenAudiences.Has(aud) {
					seenAudiences.Insert(aud)
					audiences = append(audiences, aud)
				}
				allowedByAudience[aud] = primaryCallers.Clone()
			}
		}
		if len(audiences) > 0 {
			firstPrimary := audiences[0]
			for c := range primaryCallers {
				callerPrimaryAudience[c] = firstPrimary
			}
		}
	}

	// Sort keys so validation errors are deterministic.
	extraKeys := make([]string, 0, len(cfg.AudienceCallers))
	for k := range cfg.AudienceCallers {
		extraKeys = append(extraKeys, k)
	}
	for i := 1; i < len(extraKeys); i++ {
		for j := i; j > 0 && extraKeys[j] < extraKeys[j-1]; j-- {
			extraKeys[j], extraKeys[j-1] = extraKeys[j-1], extraKeys[j]
		}
	}
	for _, rawAud := range extraKeys {
		callerSet := normalizeCallers(cfg.AudienceCallers[rawAud])
		if callerSet.Len() == 0 {
			continue
		}
		var groupAudiences []string
		for _, entry := range strings.Split(rawAud, ",") {
			aud := strings.TrimSpace(entry)
			if aud == "" {
				continue
			}
			if seenAudiences.Has(aud) {
				return nil, fmt.Errorf("tokenreview: AudienceCallers audience %q duplicates an already configured audience", aud)
			}
			seenAudiences.Insert(aud)
			audiences = append(audiences, aud)
			allowedByAudience[aud] = callerSet.Clone()
			groupAudiences = append(groupAudiences, aud)
		}
		if len(groupAudiences) == 0 {
			continue
		}
		for _, c := range sets.List(callerSet) {
			if prevAud, exists := callerPrimaryAudience[c]; exists {
				return nil, fmt.Errorf("tokenreview: caller %q cannot be bound to both %q and %q", c, prevAud, groupAudiences[0])
			}
			callerPrimaryAudience[c] = groupAudiences[0]
		}
	}
	reloadable := make(map[string]CallerSet, len(cfg.ReloadableAudienceCallers))
	for _, aud := range slices.Sorted(maps.Keys(cfg.ReloadableAudienceCallers)) {
		if aud == "" || aud != strings.TrimSpace(aud) || strings.Contains(aud, ",") {
			return nil, fmt.Errorf("tokenreview: ReloadableAudienceCallers audience %q is not one audience name", aud)
		}
		if seenAudiences.Has(aud) {
			return nil, fmt.Errorf("tokenreview: ReloadableAudienceCallers audience %q duplicates an already configured audience", aud)
		}
		set := cfg.ReloadableAudienceCallers[aud]
		if IsNilCallerSet(set) {
			return nil, fmt.Errorf("tokenreview: ReloadableAudienceCallers audience %q has no caller set", aud)
		}
		seenAudiences.Insert(aud)
		audiences = append(audiences, aud)
		reloadable[aud] = set
	}
	if len(audiences) == 0 {
		hasAudience := strings.TrimSpace(cfg.Audience) != ""
		for _, a := range cfg.Audiences {
			if strings.TrimSpace(a) != "" {
				hasAudience = true
			}
		}
		for a := range cfg.AudienceCallers {
			if strings.TrimSpace(a) != "" {
				hasAudience = true
			}
		}
		if !hasAudience {
			return nil, errors.New("tokenreview: Config.Audience is required")
		}
		return nil, errors.New("tokenreview: Config.AllowedCallers is required")
	}
	ttl := cfg.CacheTTL
	if ttl <= 0 {
		ttl = defaultTokenReviewCacheTTL
	}

	kc := rest.CopyConfig(cfg.Kubernetes)
	kc.QPS, kc.Burst = tokenReviewQPS, tokenReviewBurst
	client, err := authenticationv1client.NewForConfig(kc)
	if err != nil {
		return nil, fmt.Errorf("tokenreview: TokenReview client: %w", err)
	}
	pods, err := corev1client.NewForConfig(kc)
	if err != nil {
		return nil, fmt.Errorf("tokenreview: pod client: %w", err)
	}
	review := &tokenReviewer{reviews: client.TokenReviews()}
	return &tokenReviewAuthenticator{
		audiences:         audiences,
		allowedByAudience: allowedByAudience,
		fixedCallers:      sets.KeySet(callerPrimaryAudience),
		reloadable:        reloadable,
		bearer:            bearertoken.New(cache.New(review, false, ttl, ttl)),
		pods:              newPodBinder(pods, ttl, cfg.Logger),
	}, nil
}

func (a *tokenReviewAuthenticator) AuthenticateRequest(r *http.Request) (*k8sapiproxy.CallerIdentity, error) {
	r = r.WithContext(authenticator.WithAudiences(r.Context(), a.audiences))
	resp, ok, err := a.bearer.AuthenticateRequest(r)
	if errors.Is(err, k8sapiproxy.ErrAuthenticationUnavailable) {
		return nil, err
	}
	if !ok {
		return nil, errNotAuthenticated
	}
	name := resp.User.GetName()
	if !a.admits(resp.Audiences, name) {
		return nil, fmt.Errorf("caller %q is not allowed", name)
	}
	// Refused like an unknown token, a 401, whatever the cause: an API error here must not
	// become a 503 the caller retries past. Final in a chain: the token is a pod's, accepted
	// by the TokenReview, and no other authenticator may admit it from somewhere else.
	if err := a.pods.check(r.Context(), r.RemoteAddr, resp.User); err != nil {
		return nil, fmt.Errorf("%w: caller %q: %w", k8sapiproxy.ErrCallerRefused, name, err)
	}
	return &k8sapiproxy.CallerIdentity{
		Username: name,
		UID:      resp.User.GetUID(),
		// The response is the cache's, shared by every request with this token.
		Groups: slices.Clone(resp.User.GetGroups()),
		Extra:  copyExtra(resp.User.GetExtra()),
	}, nil
}

// admits reports whether name is admitted for one of the audiences its token was accepted
// for. A reloadable audience admits name only when its set has it and no other audience
// admits it, fixed or reloadable.
func (a *tokenReviewAuthenticator) admits(audiences authenticator.Audiences, name string) bool {
	for _, aud := range audiences {
		if callers, ok := a.allowedByAudience[aud]; ok && callers.Has(name) {
			return true
		}
	}
	for _, aud := range audiences {
		set, ok := a.reloadable[aud]
		if !ok || !set.Has(name) || a.fixedCallers.Has(name) {
			continue
		}
		elsewhere := false
		for other, otherSet := range a.reloadable {
			if other != aud && otherSet.Has(name) {
				elsewhere = true
				break
			}
		}
		if !elsewhere {
			return true
		}
	}
	return false
}

// copyExtra returns a copy of a user's extra attributes that shares nothing with in; nil
// when there are none.
func copyExtra[V ~[]string](in map[string]V) map[string][]string {
	if len(in) == 0 {
		return nil
	}
	out := make(map[string][]string, len(in))
	for key, values := range in {
		out[key] = slices.Clone([]string(values))
	}
	return out
}

// tokenReviewer is an authenticator.Token backed by the TokenReview API. A refused token is
// (nil, false, nil), which the cache keeps; a failed review is k8sapiproxy.ErrAuthenticationUnavailable
// wrapping the cause, which it does not.
type tokenReviewer struct {
	reviews authenticationv1client.TokenReviewInterface
}

func (t *tokenReviewer) AuthenticateToken(ctx context.Context, token string) (*authenticator.Response, bool, error) {
	want, ok := authenticator.AudiencesFrom(ctx)
	if !ok || len(want) == 0 {
		return nil, false, nil
	}
	ctx, cancel := context.WithTimeout(ctx, tokenReviewTimeout)
	defer cancel()
	result, err := t.reviews.Create(ctx, &authenticationv1.TokenReview{
		Spec: authenticationv1.TokenReviewSpec{Token: token, Audiences: want},
	}, metav1.CreateOptions{})
	if err != nil {
		return nil, false, fmt.Errorf("%w: %w", k8sapiproxy.ErrAuthenticationUnavailable, err)
	}
	got := want.Intersect(result.Status.Audiences)
	if !result.Status.Authenticated || len(got) == 0 {
		return nil, false, nil
	}
	u := result.Status.User
	var extra map[string][]string
	if len(u.Extra) > 0 {
		extra = make(map[string][]string, len(u.Extra))
		for k, v := range u.Extra {
			extra[k] = []string(v)
		}
	}
	return &authenticator.Response{
		User:      &user.DefaultInfo{Name: u.Username, UID: u.UID, Groups: u.Groups, Extra: extra},
		Audiences: got,
	}, true, nil
}
