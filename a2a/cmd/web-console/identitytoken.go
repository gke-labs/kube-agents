// The ingress gateway's signed login token (webConsole.gateway.identityToken).
// With the setting, a request on a listed host is served only when the named
// header carries a token the issuer's keys signed, for the issuer and one of
// the audiences, inside its validity time, with every required claim. Without
// the setting none of this runs. A port-forward carries no token and is not
// asked for one. The check itself is a2a/lib/identitytoken, shared with the
// A2A gateway (#9208); this file is the console's setting and header.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib/identitytoken"
)

const (
	// envGatewayIdentityToken carries the identityToken block as JSON.
	envGatewayIdentityToken = "GATEWAY_IDENTITY_TOKEN"
	// identityTokenSetting is the setting's name in a refusal and a log line.
	identityTokenSetting = "webConsole.gateway.identityToken" // #nosec G101 -- a setting's name, not a credential

	identityKeysTTL        = identitytoken.KeysTTL
	identityKeysMinRefresh = identitytoken.KeysMinRefresh
	identityKeysMaxBytes   = identitytoken.KeysMaxBytes
	identityTokenMaxBytes  = identitytoken.TokenMaxBytes
	identityFetchTimeout   = identitytoken.FetchTimeout
	// identityTokenMaxLifetime is the longest token life the console accepts
	// with webConsole.gateway.enforceTokenMaxLifetime on and no
	// maxLifetimeSeconds written: the A2A gateway's default.
	identityTokenMaxLifetime = time.Hour
	// identityTokenMaxLifetimeSecondsMax is the chart schema's maximum for
	// identityToken.maxLifetimeSeconds (a day).
	identityTokenMaxLifetimeSecondsMax = 86400

	// envGatewayEnforceTokenMaxLifetime carries
	// webConsole.gateway.enforceTokenMaxLifetime: "true" makes the console
	// refuse a token living longer than maxLifetimeSeconds (default
	// identityTokenMaxLifetime). Unset, the console sets no bound.
	envGatewayEnforceTokenMaxLifetime = "GATEWAY_ENFORCE_TOKEN_MAX_LIFETIME"
	// envGatewayRefuseStaleKeys carries webConsole.gateway.refuseStaleKeys:
	// "true" makes a fetched key set past its lifetime that cannot be
	// refetched check nothing. Unset, the console keeps using it.
	envGatewayRefuseStaleKeys = "GATEWAY_REFUSE_STALE_KEYS"
)

// identityHeaderPattern is an HTTP header name.
var identityHeaderPattern = regexp.MustCompile(`^[A-Za-z0-9!#$%&'*+.^_|~-]{1,64}$`)

// errTokenRefused and errTokenUnchecked are the shared check's two roots: a
// verdict against the token, and no verdict reached.
var (
	errTokenRefused   = identitytoken.ErrRefused
	errTokenUnchecked = identitytoken.ErrUnchecked
)

// identityTokenConfig is the identityToken block.
type identityTokenConfig struct {
	Header             string              `json:"header"`
	Issuer             string              `json:"issuer"`
	Audiences          []string            `json:"audiences"`
	JWKSURI            string              `json:"jwksUri,omitempty"`
	JWKS               json.RawMessage     `json:"jwks,omitempty"`
	RequiredClaims     map[string][]string `json:"requiredClaims,omitempty"`
	MaxLifetimeSeconds int                 `json:"maxLifetimeSeconds,omitempty"`

	// EnforceMaxLifetime and RefuseStaleKeys come from their own environment
	// variables (envGatewayEnforceTokenMaxLifetime, envGatewayRefuseStaleKeys),
	// not from the block.
	EnforceMaxLifetime bool `json:"-"`
	RefuseStaleKeys    bool `json:"-"`
}

// parseIdentitySwitch reads one of the two on/off variables: unset is off,
// and a value strconv.ParseBool cannot read is an error, so the console
// refuses to start rather than guess.
func parseIdentitySwitch(name, raw string) (bool, error) {
	if strings.TrimSpace(raw) == "" {
		return false, nil
	}
	on, err := strconv.ParseBool(strings.TrimSpace(raw))
	if err != nil {
		return false, fmt.Errorf("%s=%q is not true or false", name, raw)
	}
	return on, nil
}

// applyIdentitySwitches reads envGatewayEnforceTokenMaxLifetime and
// envGatewayRefuseStaleKeys through getenv into cfg. Each is read even when
// cfg is nil, so an unreadable value fails the start either way.
func applyIdentitySwitches(cfg *identityTokenConfig, getenv func(string) string) error {
	enforce, err := parseIdentitySwitch(envGatewayEnforceTokenMaxLifetime, getenv(envGatewayEnforceTokenMaxLifetime))
	if err != nil {
		return err
	}
	refuse, err := parseIdentitySwitch(envGatewayRefuseStaleKeys, getenv(envGatewayRefuseStaleKeys))
	if err != nil {
		return err
	}
	if cfg != nil {
		cfg.EnforceMaxLifetime = enforce
		cfg.RefuseStaleKeys = refuse
	}
	return nil
}

func (c *identityTokenConfig) shared() *identitytoken.Config {
	return &identitytoken.Config{Issuer: c.Issuer, Audiences: c.Audiences, JWKSURI: c.JWKSURI, JWKS: c.JWKS, RequiredClaims: c.RequiredClaims}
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
	if cfg.MaxLifetimeSeconds < 0 {
		return nil, fmt.Errorf("%s: maxLifetimeSeconds is negative", envGatewayIdentityToken)
	}
	if cfg.MaxLifetimeSeconds > identityTokenMaxLifetimeSecondsMax {
		return nil, fmt.Errorf("%s: maxLifetimeSeconds is above %d", envGatewayIdentityToken, identityTokenMaxLifetimeSecondsMax)
	}
	shared := cfg.shared()
	if err := shared.Validate(); err != nil {
		return nil, fmt.Errorf("%s: %w", envGatewayIdentityToken, err)
	}
	cfg.JWKS = shared.JWKS
	return &cfg, nil
}

// tokenVerifier is the shared check with the console's header, log line and
// error wording. now and client are read at each use.
type tokenVerifier struct {
	cfg    *identityTokenConfig
	client *http.Client
	now    func() time.Time
	inner  *identitytoken.Verifier
}

// newTokenVerifier builds the verifier. Written-in keys are read here, and a
// set that holds no usable key fails the start. By default a fetched set past
// its lifetime that cannot be refetched stays in use, as before #9208, and no
// bound is set on a token's life; RefuseStaleKeys and EnforceMaxLifetime turn
// each on.
func newTokenVerifier(cfg *identityTokenConfig) (*tokenVerifier, error) {
	v := &tokenVerifier{cfg: cfg, client: identitytoken.DefaultClient(), now: time.Now}
	var maxLifetime time.Duration
	if cfg.EnforceMaxLifetime {
		maxLifetime = identityTokenMaxLifetime
		if cfg.MaxLifetimeSeconds > 0 {
			maxLifetime = time.Duration(cfg.MaxLifetimeSeconds) * time.Second
		}
	}
	inner, err := identitytoken.New(cfg.shared(), identitytoken.Options{
		Where:   "the " + cfg.Header + " header",
		Setting: identityTokenSetting,
		Logf: func(format string, args ...any) {
			log.Printf(logPrefix+format, args...)
		},
		Now:           func() time.Time { return v.now() },
		Client:        func() *http.Client { return v.client },
		KeepStaleKeys: !cfg.RefuseStaleKeys,
		MaxLifetime:   maxLifetime,
	})
	if err != nil {
		return nil, fmt.Errorf("%s: %w", envGatewayIdentityToken, err)
	}
	v.inner = inner
	return v, nil
}

// verify checks the header value and returns the token's subject. Every
// failure is an errTokenRefused or an errTokenUnchecked.
func (v *tokenVerifier) verify(ctx context.Context, value string) (string, error) {
	return v.inner.Verify(ctx, value)
}

// warm fetches the keys once ahead of the first request.
func (v *tokenVerifier) warm(ctx context.Context) {
	v.inner.Warm(ctx)
}
