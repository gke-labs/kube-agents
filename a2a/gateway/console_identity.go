package gateway

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib/identitytoken"
)

// ConsoleIdentityConfig is A2A_CONSOLE_IDENTITY_TOKEN: the ingress login
// token setting the web console checks (webConsole.gateway.identityToken),
// less its header, which the operator renders from the PlatformAgent's
// spec.integration.console.identityToken (#9208).
type ConsoleIdentityConfig struct {
	identitytoken.Config
	// MaxLifetimeSeconds refuses a token its issuer gave a longer life: the
	// console can replay a person's token to the gateway until it expires,
	// so the bound is how long that can be. Zero is consoleIdentityMaxLifetime.
	MaxLifetimeSeconds int `json:"maxLifetimeSeconds,omitempty"`
}

// consoleIdentityMaxLifetime is the default bound on a forwarded token's
// life: login proxies issue tokens of minutes, and an hour is past any of
// them.
const consoleIdentityMaxLifetime = time.Hour

func parseConsoleIdentity(raw string) (*ConsoleIdentityConfig, error) {
	var ci ConsoleIdentityConfig
	dec := json.NewDecoder(strings.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&ci); err != nil {
		return nil, fmt.Errorf("A2A_CONSOLE_IDENTITY_TOKEN is not the identityToken setting as JSON: %w", err)
	}
	if err := ci.Config.Validate(); err != nil {
		return nil, fmt.Errorf("A2A_CONSOLE_IDENTITY_TOKEN: %w", err)
	}
	if ci.MaxLifetimeSeconds < 0 {
		return nil, fmt.Errorf("A2A_CONSOLE_IDENTITY_TOKEN: maxLifetimeSeconds is negative")
	}
	return &ci, nil
}

// newConsoleIdentityVerifier builds the gateway's check. A fetched key set
// past its lifetime that can't be refetched checks nothing, and a token
// living longer than the bound is refused. The web console does neither by
// default; webConsole.gateway.refuseStaleKeys and enforceTokenMaxLifetime
// turn each on there.
func newConsoleIdentityVerifier(ci *ConsoleIdentityConfig, log *slog.Logger) (*identitytoken.Verifier, error) {
	if ci == nil {
		return nil, nil
	}
	max := consoleIdentityMaxLifetime
	if ci.MaxLifetimeSeconds > 0 {
		max = time.Duration(ci.MaxLifetimeSeconds) * time.Second
	}
	return identitytoken.New(&ci.Config, identitytoken.Options{
		Where:   "the forwarded login token",
		Setting: "A2A_CONSOLE_IDENTITY_TOKEN",
		Logf: func(format string, args ...any) {
			log.Warn(fmt.Sprintf(format, args...))
		},
		MaxLifetime: max,
	})
}

// consoleIdentityOrNone is the gateway's check, or none when the setting is
// unset or unusable. Unusable fails closed (no console reads, console turns
// the shared principal's) and is logged, rather than stopping a gateway every
// chat backend rides on.
func consoleIdentityOrNone(cfg *Config, log *slog.Logger) *identitytoken.Verifier {
	if cfg.ConsoleIdentityErr != nil {
		log.Error("console login check off: the setting was refused", "err", cfg.ConsoleIdentityErr)
		return nil
	}
	v, err := newConsoleIdentityVerifier(cfg.ConsoleIdentity, log)
	if err != nil {
		log.Error("console login check off: the setting was refused", "err", fmt.Errorf("A2A_CONSOLE_IDENTITY_TOKEN: %w", err))
		return nil
	}
	return v
}

// ConsoleIdentity is the gateway's console login check, or nil when it checks
// none; cmd/gateway hands it to the console adapter so both share one.
func (g *Gateway) ConsoleIdentity() *identitytoken.Verifier {
	return g.consoleIdentity
}
