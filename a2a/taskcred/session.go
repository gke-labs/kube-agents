package taskcred

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"time"
)

// The session-signing key (#5624, Track 7) signs one shape of credential: the
// claims-only credential-proxy credential for a person's own chat turn on a
// session pod (ClaimsOnly). The gateway holds the seed; the credential broker
// trusts the public half for the session role alone. It is a separate keypair
// from the dispatcher's task-signing key, in the same format (a cluster nkey,
// keyPrefix), and the two are never trusted for each other's credentials.
//
// SessionKeys is its own type, not a []string, so a session key list can't be
// handed to Verify, and a task-signing list can't be handed to VerifySession,
// without a conversion someone has to write on purpose.

// SessionSigningKeysEnv is the variable the session-signing public keys reach
// a verifier in: comma separated, at most MaxTrustedKeys, the same format as
// A2A_TASK_SIGNING_PUBLIC_KEYS.
const SessionSigningKeysEnv = "A2A_SESSION_SIGNING_PUBLIC_KEYS" // #nosec G101 -- an environment variable name

// SessionKeys is a verifier's trusted session-signing public keys.
type SessionKeys struct {
	keys []string
}

// ParseSessionKeys reads a session-signing key list as ParseTrustedKeys reads
// a task-signing one: empty is none, and an empty element, a malformed key, a
// repeat or more than MaxTrustedKeys is an error.
func ParseSessionKeys(raw string) (SessionKeys, error) {
	keys, err := ParseTrustedKeys(raw)
	if err != nil {
		return SessionKeys{}, fmt.Errorf("session-signing keys: %w", err)
	}
	for i, k := range keys {
		if slices.Contains(keys[:i], k) {
			return SessionKeys{}, fmt.Errorf("the session-signing key list names %q twice", k)
		}
	}
	return SessionKeys{keys: keys}, nil
}

// Empty reports whether no session-signing key is trusted.
func (s SessionKeys) Empty() bool {
	return len(s.keys) == 0
}

// Overlaps reports whether any session-signing key is also in taskKeys. A
// verifier configured that way can't tell the two kinds of credential apart
// by issuer, so it should refuse to start.
func (s SessionKeys) Overlaps(taskKeys []string) bool {
	for _, k := range s.keys {
		if slices.Contains(taskKeys, k) {
			return true
		}
	}
	return false
}

// VerifySession checks a session credential and returns its claims: Verify
// for AudienceCredentialProxy against the session-signing keys alone, and
// then the claims-only shape (ClaimsOnly) and nothing else. A credential with
// a target, a permit, a trigger or a scheduled run is refused, whatever key
// signed it, and so is one that carries a target, trigger or scheduled_run
// claim at all, null included: Verify reads a null there as absent, and the
// Python reader (task_credential.verify_session) refuses it, so the session
// shape is held to the stricter of the two. The expiry is held to maxLifetime
// as Verify holds it. Binding to the caller's pod, pod UID and profile is the
// verifier's, as for Verify.
func VerifySession(token string, trusted SessionKeys, now time.Time, maxLifetime, skew time.Duration) (Claims, error) {
	return VerifySessionWith(token, trusted, now, maxLifetime, skew, nil)
}

// VerifySessionWith is VerifySession with the reader's own answer for which
// tiers are in unattended mode (UnattendedMode; nil knows only ReportTier),
// so the claims-only shape refuses a session credential at any of them, as
// Verify's shapes do under VerifyWith.
func VerifySessionWith(token string, trusted SessionKeys, now time.Time, maxLifetime, skew time.Duration, unattended UnattendedMode) (Claims, error) {
	if trusted.Empty() {
		return Claims{}, fmt.Errorf("no session-signing key is trusted")
	}
	c, err := Verify(token, trusted.keys, AudienceCredentialProxy, now, maxLifetime, skew)
	if err != nil {
		return Claims{}, fmt.Errorf("session credential: %w", err)
	}
	if !c.ClaimsOnly(unattended) {
		return Claims{}, fmt.Errorf("a session credential must be claims-only: a requester and interactive, with no target, permit, trigger or scheduled run")
	}
	present, err := sessionAbsentClaimsPresent(token)
	if err != nil {
		return Claims{}, fmt.Errorf("session credential: %w", err)
	}
	if present != "" {
		return Claims{}, fmt.Errorf("a session credential must be claims-only: it carries a %s claim, even as null", present)
	}
	return c, nil
}

// sessionAbsentClaims are the nats claims a session credential never carries,
// in any spelling. permits, repo_read and requester need no entry: Verify
// refuses a null permits or repo_read claim, and a null requester is not
// claims-only.
var sessionAbsentClaims = []string{"target", "trigger", "scheduled_run"}

// sessionAbsentClaimsPresent names the first of sessionAbsentClaims the
// token's nats block carries, whatever its value, or "". The token has passed
// Verify, so its payload is canonical JSON with exact, unrepeated keys.
func sessionAbsentClaimsPresent(token string) (string, error) {
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return "", fmt.Errorf("not a JWT")
	}
	raw, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return "", fmt.Errorf("payload: %w", err)
	}
	var doc struct {
		Nats map[string]json.RawMessage `json:"nats"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return "", fmt.Errorf("payload: %w", err)
	}
	for _, name := range sessionAbsentClaims {
		if _, ok := doc.Nats[name]; ok {
			return name, nil
		}
	}
	return "", nil
}
