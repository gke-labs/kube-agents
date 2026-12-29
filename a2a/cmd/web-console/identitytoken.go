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
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib/identitytoken"
)

const (
	// envGatewayIdentityToken carries the identityToken block as JSON.
	envGatewayIdentityToken = "GATEWAY_IDENTITY_TOKEN"
	// identityTokenSetting is the setting's name in a refusal and a log line.
	identityTokenSetting = "webConsole.gateway.identityToken" // #nosec G101 -- a setting's name, not a credential

	identityKeysTTL          = identitytoken.KeysTTL
	identityKeysMinRefresh   = identitytoken.KeysMinRefresh
	identityKeysMaxBytes     = identitytoken.KeysMaxBytes
	identityTokenMaxBytes    = identitytoken.TokenMaxBytes
	identityFetchTimeout     = identitytoken.FetchTimeout
	identityTokenMaxLifetime = time.Hour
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
// set that holds no usable key fails the start.
func newTokenVerifier(cfg *identityTokenConfig) (*tokenVerifier, error) {
	v := &tokenVerifier{cfg: cfg, client: identitytoken.DefaultClient(), now: time.Now}
	maxLifetime := identityTokenMaxLifetime
	if cfg.MaxLifetimeSeconds > 0 {
		maxLifetime = time.Duration(cfg.MaxLifetimeSeconds) * time.Second
	}
	inner, err := identitytoken.New(cfg.shared(), identitytoken.Options{
		Where:   "the " + cfg.Header + " header",
		Setting: identityTokenSetting,
		Logf: func(format string, args ...any) {
			log.Printf(logPrefix+format, args...)
		},
		Now:           func() time.Time { return v.now() },
		Client:        func() *http.Client { return v.client },
		KeepStaleKeys: false,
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
