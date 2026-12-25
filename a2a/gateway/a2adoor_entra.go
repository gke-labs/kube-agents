package gateway

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"regexp"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib/jwks"
)

// The A2A door's third identity class: a person signed in with Microsoft
// Entra ID. A caller presents the JWT Entra issued it for the install's one
// registered application; the door checks it locally against the tenant's
// published signing keys; the token's object id is the principal. It is
// built on the Google class's shape (a2adoor_google.go) and sits beside it
// and the eval class: a bearer that is the door's static token is the eval
// class as before, a bearer carrying Google's fixed prefix goes to that
// class, and every other bearer reaches this verifier.
//
// Unlike a Google access token, an Entra token is a signed JWT, so nothing
// is asked of Microsoft per request: the one outbound call is the fetch of
// the tenant's key set, cached and refetched when a token names a key the
// cache does not hold. Nothing here holds a client secret or anyone's
// credential: the door holds a tenant id, a client id and the allowlist the
// verified object id must be on, and the gateway checks the same allowlist
// again before it resolves the principal.
//
// The object id (the oid claim), never the UPN or the display name, is the
// principal: it is immutable for the account's life, while a user principal
// name is renamed. It is the same string the Teams backend reads for the
// same person (from.aadObjectId), so a person's Teams turns and API calls
// share one principal. The preferred_username claim (upn on a v1.0 access
// token) is read for one log line, the refusal of an account off the allowlist, so an admin can tell
// whose object id to add, and for nothing else.

const (
	// a2aEntraBackend names the class in authority blocks and in the
	// gateway's per-backend switches. The door stamps it on what an
	// Entra-verified caller delivers; nothing else may.
	a2aEntraBackend = "a2a-entra"

	// a2aEntraVerifiedBy is the mechanism the authority block records.
	a2aEntraVerifiedBy = "a2a-entra-token"

	// a2aEntraCallerPrefix qualifies a verified caller inside the door, for
	// the reason a2aGoogleCallerPrefix has its leading colon: an eval
	// caller may not contain one, so no eval caller spells this class's
	// task scope or conversation key.
	a2aEntraCallerPrefix = ":entra:"

	// a2aEntraAuthorityHost is where every Entra tenant publishes its
	// issuer, its keys and its OpenID configuration; the tenant id is the
	// path's first segment in each of the three formats below.
	a2aEntraAuthorityHost = "https://login.microsoftonline.com/"
	// a2aEntraIssuerV2Format is the issuer of a v2.0 token.
	a2aEntraIssuerV2Format = a2aEntraAuthorityHost + "%s/v2.0"
	// a2aEntraIssuerV1Host and a2aEntraIssuerV1Format: the issuer of a v1.0
	// access token, which is what an application registration issues for
	// its own scopes unless its manifest asks for v2.0. Both are the same
	// tenant signing with the same keys, so both are accepted.
	a2aEntraIssuerV1Host   = "https://sts.windows.net/"
	a2aEntraIssuerV1Format = a2aEntraIssuerV1Host + "%s/"
	// a2aEntraKeysURLFormat is the tenant's signing-key set (a JWK Set).
	a2aEntraKeysURLFormat = a2aEntraAuthorityHost + "%s/discovery/v2.0/keys"
	// a2aEntraOpenIDConfigFormat is the agent card's scheme URL for the
	// class: the tenant's OpenID configuration, from which a client finds
	// the endpoints it signs in at.
	a2aEntraOpenIDConfigFormat = a2aEntraAuthorityHost + "%s/v2.0/.well-known/openid-configuration"
	// a2aEntraSchemeName names the scheme on the card.
	a2aEntraSchemeName = "entra"

	// a2aEntraAudienceURIPrefix: an application that exposes an API names
	// itself in a token's audience either by its client id or by its
	// application id URI, which by default is the client id under this
	// prefix. Both are the install's one application.
	a2aEntraAudienceURIPrefix = "api://"

	// a2aEntraAlgorithm is the one signing algorithm accepted. Entra signs
	// every token with it; a token naming any other (an HMAC alg with the
	// public key as its secret, or none) is refused before any key is read.
	a2aEntraAlgorithm = jwks.AlgorithmRS256
	// a2aEntraMaxTokenBytes bounds a bearer this class will parse. An Entra
	// token with the usual claims is one to three kilobytes; one that also
	// carries group membership claims grows by about fifty bytes per group
	// up to Entra's own ceiling of 200 groups in a token, so the bound sits
	// well above that. A bearer past it is refused by shape, so a junk
	// bearer costs no decode.
	a2aEntraMaxTokenBytes = 32 << 10

	// a2aEntraClockSkew is the tolerance on exp and nbf: a token is live
	// from nbf minus this to exp plus this. Microsoft's own token
	// validation defaults to five minutes, and a tighter bound would refuse
	// tokens of clients whose clocks are no worse than a cluster node's.
	a2aEntraClockSkew = 5 * time.Minute

	// a2aEntraKeysTimeout bounds one key-set fetch. Past it the token that
	// needed the fetch is not admitted.
	a2aEntraKeysTimeout = 5 * time.Second
	// a2aEntraKeysMaxBytes bounds the key-set read. A tenant's set is a
	// handful of keys, a few kilobytes.
	a2aEntraKeysMaxBytes = 256 << 10
	// a2aEntraKeysTTL is how long a fetched key set is used without being
	// refetched. Entra rotates its keys on a cadence of weeks and keeps the
	// old ones in the set for the overlap, so a day is well inside it.
	a2aEntraKeysTTL = 24 * time.Hour
	// a2aEntraKeysMinRefresh is the least time between two fetches — when a
	// token names a key the set does not hold, or when retrying a failed
	// refresh of an expired set. A real rotation needs one such fetch;
	// anyone who can reach the door can present tokens naming invented
	// keys, and this is what keeps that from becoming a stream of fetches.
	a2aEntraKeysMinRefresh = time.Minute

	// a2aMaxObjectIDRunes bounds the verified object id: with the prefix it
	// must still fit the caller bound every key segment is held to.
	a2aMaxObjectIDRunes = a2aMaxCallerRunes - len(a2aEntraCallerPrefix)
)

// a2aEntraObjectIDPattern is the shape of an Entra object id: a GUID.
// Pinning the shape keeps the principal, which becomes a key segment, free
// of anything a key cannot carry, and a token whose oid is anything else
// was not minted by Entra for a person.
var a2aEntraObjectIDPattern = regexp.MustCompile(`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`)

// errEntraTokenRefused is every refusal's root, so a caller can tell a
// verdict on the token from a failure to reach one. The message under it is
// what the client is told; it never carries the token.
var errEntraTokenRefused = errors.New("the Microsoft Entra token was refused")

// entraTokenVerifier checks Entra tokens for one tenant and one application
// against the tenant's published keys, which it caches.
type entraTokenVerifier struct {
	tenantID string
	clientID string
	keysURL  string
	// issuers are the issuer values a token of this tenant may carry.
	issuers []string
	client  *http.Client
	now     func() time.Time
	keys    *jwks.Cache
}

// entraIdentity is what a verified token says about its holder.
type entraIdentity struct {
	// objectID is the principal, as Entra sent it.
	objectID string
	// username is the preferred_username claim, or upn on a v1.0 access
	// token, for the log alone.
	username string
}

// entraClaims is the part of the payload the door reads. aud is a string
// in every token Entra issues, and a JWT may carry it as an array; both
// shapes decode.
type entraClaims struct {
	Iss      string        `json:"iss"`
	Aud      jwks.Audience `json:"aud"`
	Tid      string        `json:"tid"`
	Oid      string        `json:"oid"`
	Username string        `json:"preferred_username"`
	// Upn is what a v1.0 access token carries in place of preferred_username.
	Upn string `json:"upn"`
	Exp int64  `json:"exp"`
	Nbf int64  `json:"nbf"`
	// Scp (the delegated scopes) is what makes the token an access token a
	// person obtained for the application; an ID token for the same
	// application carries the same audience and no scp (it may carry
	// roles, so roles are no substitute).
	Scp string `json:"scp"`
}

func newEntraTokenVerifier(tenantID, clientID string) *entraTokenVerifier {
	v := &entraTokenVerifier{
		tenantID: tenantID,
		clientID: clientID,
		keysURL:  fmt.Sprintf(a2aEntraKeysURLFormat, tenantID),
		issuers: []string{
			fmt.Sprintf(a2aEntraIssuerV2Format, tenantID),
			fmt.Sprintf(a2aEntraIssuerV1Format, tenantID),
		},
		client: &http.Client{Timeout: a2aEntraKeysTimeout},
		now:    time.Now,
	}
	v.keys = jwks.NewCache(jwks.CacheConfig{
		Fetch:      v.fetchKeys,
		TTL:        a2aEntraKeysTTL,
		MinRefresh: a2aEntraKeysMinRefresh,
		Now:        func() time.Time { return v.now() },
	})
	return v
}

// entraVerifierFor is the verifier for a configured tenant and client, or
// nil when the class is off.
func entraVerifierFor(tenantID, clientID string) *entraTokenVerifier {
	tenantID, clientID = strings.TrimSpace(tenantID), strings.TrimSpace(clientID)
	if tenantID == "" || clientID == "" {
		return nil
	}
	return newEntraTokenVerifier(tenantID, clientID)
}

// verify returns the identity the token was issued to, or an error saying
// why not. A refusal wraps errEntraTokenRefused; a failure to reach a
// verdict (the key set unreachable and the token's key not cached) does
// not.
func (v *entraTokenVerifier) verify(ctx context.Context, token string) (entraIdentity, error) {
	var id entraIdentity
	tok, err := jwks.ParseRS256(token, a2aEntraMaxTokenBytes)
	if err != nil {
		return id, entraParseError(err)
	}
	key, err := v.keys.Lookup(ctx, tok.Kid)
	if err != nil {
		switch {
		case errors.Is(err, jwks.ErrKeyNotFound):
			return id, fmt.Errorf("%w: it names a signing key the tenant does not publish", errEntraTokenRefused)
		case errors.Is(err, jwks.ErrFetchCanceled):
			return id, errors.New("the Microsoft Entra token could not be checked: the request ended while the tenant's signing keys were being fetched")
		case errors.Is(err, jwks.ErrRefreshThrottled):
			return id, errors.New("the Microsoft Entra token could not be checked: it names a signing key the cached set does not hold, and the set was refreshed too recently to refresh again; retry shortly")
		default:
			return id, err
		}
	}
	var claims entraClaims
	if err := tok.VerifyClaims(key.PublicKey, &claims); err != nil {
		if errors.Is(err, jwks.ErrInvalidPayload) {
			return id, fmt.Errorf("%w: its claims do not decode", errEntraTokenRefused)
		}
		return id, fmt.Errorf("%w: its signature does not verify against the tenant's key", errEntraTokenRefused)
	}
	return v.identity(claims)
}

func entraParseError(err error) error {
	switch {
	case errors.Is(err, jwks.ErrTokenTooLarge), errors.Is(err, jwks.ErrMalformedToken):
		return fmt.Errorf("%w: it is not shaped like a signed JWT", errEntraTokenRefused)
	case errors.Is(err, jwks.ErrInvalidHeader):
		return fmt.Errorf("%w: its header does not decode", errEntraTokenRefused)
	case errors.Is(err, jwks.ErrUnsupportedAlgorithm):
		return fmt.Errorf("%w: it is not signed with %s", errEntraTokenRefused, a2aEntraAlgorithm)
	case errors.Is(err, jwks.ErrMissingKeyID):
		return fmt.Errorf("%w: it names no signing key", errEntraTokenRefused)
	case errors.Is(err, jwks.ErrInvalidSignatureEncoding):
		return fmt.Errorf("%w: its signature does not decode", errEntraTokenRefused)
	default:
		return fmt.Errorf("%w: %v", errEntraTokenRefused, err)
	}
}

// identity checks the claims of a token whose signature verified and
// returns the identity they assert.
func (v *entraTokenVerifier) identity(claims entraClaims) (entraIdentity, error) {
	var id entraIdentity
	// Tenant and client ids are GUIDs, which compare without case: an
	// operator who pastes either in upper case from the portal must not
	// have every token refused for it.
	issued := false
	for _, iss := range v.issuers {
		if strings.EqualFold(claims.Iss, iss) {
			issued = true
		}
	}
	if !issued || !strings.EqualFold(claims.Tid, v.tenantID) {
		return id, fmt.Errorf("%w: it was not issued by this install's tenant", errEntraTokenRefused)
	}
	audience := claims.Aud.ContainsFold(v.clientID) || claims.Aud.ContainsFold(a2aEntraAudienceURIPrefix+v.clientID)
	if !audience {
		return id, fmt.Errorf("%w: it was not issued for this install's application (its audience must be %s or %s%s)", errEntraTokenRefused, v.clientID, a2aEntraAudienceURIPrefix, v.clientID)
	}
	// An ID token for the application has the same audience, issuer and
	// object id, and reaches browser scripts, redirect fragments and client
	// logs far more readily than an access token does. Only a token that
	// grants a delegated scope is one a person obtained to call this API;
	// an app role is no substitute, since an ID token carries roles too.
	if strings.TrimSpace(claims.Scp) == "" {
		return id, fmt.Errorf("%w: it grants no scope for this install's application (an ID token is not an access token; request the exposed scope)", errEntraTokenRefused)
	}
	if err := jwks.CheckTimeClaims(claims.Exp, claims.Nbf, v.now(), a2aEntraClockSkew); err != nil {
		if errors.Is(err, jwks.ErrTokenNotYetValid) {
			return id, fmt.Errorf("%w: it is not valid yet", errEntraTokenRefused)
		}
		return id, fmt.Errorf("%w: it has expired", errEntraTokenRefused)
	}
	oid := strings.TrimSpace(claims.Oid)
	if err := entraObjectIDWellFormed(oid); err != nil {
		return id, fmt.Errorf("%w: %v", errEntraTokenRefused, err)
	}
	username := strings.TrimSpace(claims.Username)
	if username == "" {
		username = strings.TrimSpace(claims.Upn)
	}
	return entraIdentity{objectID: oid, username: username}, nil
}

// entraObjectIDWellFormed holds the object id to the GUID shape, which is
// inside the rules every caller-derived key segment is held to.
func entraObjectIDWellFormed(oid string) error {
	if oid == "" {
		return errors.New("it carries no object id")
	}
	if len(oid) > a2aMaxObjectIDRunes || !a2aEntraObjectIDPattern.MatchString(oid) {
		return errors.New("its object id is not shaped like one")
	}
	return nil
}

// fetchKeys reads the tenant's JWK Set and returns its RSA keys by id. A
// failure to read it is said as such, since admitting a caller nobody
// vouched for is the one outcome this must not have.
func (v *entraTokenVerifier) fetchKeys(ctx context.Context) (map[string]jwks.Key, error) {
	keys, err := jwks.FetchKeySet(ctx, v.client, v.keysURL, a2aEntraKeysMaxBytes)
	if err != nil {
		return nil, fmt.Errorf("the Microsoft Entra token could not be checked: the tenant's signing keys %w", err)
	}
	return keys, nil
}

// a2aEntraCaller is the door's caller for a verified object id.
func a2aEntraCaller(objectID string) string {
	return a2aEntraCallerPrefix + objectID
}

// a2aEntraOpenIDConfigURL is the card's scheme URL for the tenant.
func a2aEntraOpenIDConfigURL(tenantID string) string {
	return fmt.Sprintf(a2aEntraOpenIDConfigFormat, tenantID)
}

// identifyEntra is identify's arm for a bearer without Google's prefix when
// the class is armed: the verified caller if its object id is on the door's
// allowlist, else the refusal. An account off the list is a 403 that signing
// in again cannot help; every other refusal is refuseDoorBearer's split.
func (d *A2ADoor) identifyEntra(w http.ResponseWriter, r *http.Request, presented string) (verified string, ok bool) {
	id, err := d.entra.verify(r.Context(), presented)
	if err == nil && !d.entraAllowed[strings.ToLower(id.objectID)] {
		// Checked here, before the door holds anything for the caller, as
		// well as by the gateway (resolveA2AEntraPrincipal), for the reason
		// identify gives on the Google arm. The object id is what the admin
		// adds; the username says who that is.
		d.log.Warn("the A2A door refused an Entra-verified caller who is not on its allowlist", "objectID", id.objectID, "username", id.username)
		injectError(w, http.StatusForbidden, "this Microsoft Entra account is not on the A2A door's allowed users list; an admin adds its object id to A2A_DOOR_ENTRA_ALLOWED_USERS")
		return "", false
	}
	if err != nil {
		d.log.Warn("the A2A door refused a bearer as a Microsoft Entra token", "reason", err.Error())
		refuseDoorBearer(w, err, errEntraTokenRefused, "a Microsoft Entra token")
		return "", false
	}
	return a2aEntraCaller(id.objectID), true
}
