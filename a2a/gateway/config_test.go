package gateway

import (
	"bytes"
	"context"
	"crypto/hkdf"
	"crypto/sha256"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"log/slog"
	"os"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// setBaseEnv pins the required env plus empty values for every optional
// knob these tests exercise, so a developer's exported variables cannot
// leak in (envOr treats empty as unset).
func setBaseEnv(t *testing.T) {
	t.Helper()
	t.Setenv("NATS_URL", "nats://127.0.0.1:4222")
	t.Setenv(lib.EnvNATSCAFile, "")
	t.Setenv(EnvNATSCAConfigMap, "")
	t.Setenv("NATS_PASSWORD", "pw")
	t.Setenv("DISCORD_TOKEN", "x")
	t.Setenv("SLACK_BOT_TOKEN", "")
	t.Setenv("SLACK_APP_TOKEN", "")
	t.Setenv("SESSION_KV_SALT", "")
	t.Setenv("A2A_ATTRIBUTION_SALT", "")
	t.Setenv("A2A_TASK_DEADLINE_SECONDS", "")
	t.Setenv("A2A_ASK_TTL", "")
	t.Setenv("A2A_SESSION_TTL", "")
	t.Setenv("A2A_FIRST_EVENT_GRACE", "")
	t.Setenv("A2A_CARD_STOP", "")
	t.Setenv("A2A_CARD_STOP_TIMEOUT", "")
	t.Setenv("A2A_OWNER_DEPLOYMENT", "")
	t.Setenv("A2A_MAX_SESSIONS", "")
	t.Setenv("A2A_DELEGATION_DEPTH_MAX", "")
	t.Setenv("A2A_DELEGATION_WIDTH_MAX", "")
	t.Setenv("A2A_DELEGATION_ROUNDS_MAX", "")
	t.Setenv("A2A_SCRIPT_DELEGATION_ROUNDS_MAX", "")
	t.Setenv("A2A_BUSY_NOTICE_AT", "")
	t.Setenv("A2A_IDLE_TTL", "")
	t.Setenv("A2A_DM_IDLE_TTL", "")
	for _, k := range []string{"A2A_SESSION_CPU_REQUEST", "A2A_SESSION_MEMORY_REQUEST", "A2A_SESSION_CPU_LIMIT", "A2A_SESSION_MEMORY_LIMIT"} {
		t.Setenv(k, "")
	}
	t.Setenv("A2A_GCHAT_RELAY_URL", "")
	t.Setenv("A2A_GCHAT_TOKEN_PATH", "")
	t.Setenv("A2A_GCHAT_ALLOWED_USERS", "")
	t.Setenv("A2A_GCHAT_ALLOW_ALL_USERS", "")
	t.Setenv("A2A_SLACK_ALLOWED_USERS", "")
	t.Setenv("A2A_SLACK_ALLOW_ALL_USERS", "")
	t.Setenv("A2A_TEAMS_RELAY_URL", "")
	t.Setenv("A2A_TEAMS_TOKEN_PATH", "")
	t.Setenv("A2A_TEAMS_ALLOWED_USERS", "")
	t.Setenv("A2A_TEAMS_ALLOW_ALL_USERS", "")
	t.Setenv("A2A_TEAMS_HOME_CHANNEL", "")
	t.Setenv("A2A_TEAMS_TENANT_ID", "")
	t.Setenv("A2A_TEAMS_ADAPTIVE_CARDS", "")
	t.Setenv("A2A_CHAT_DISPLAY_MODE", "")
	t.Setenv("A2A_INJECT_LISTEN", "")
	t.Setenv("A2A_INJECT_TOKEN", "")
	t.Setenv("A2A_INJECT_PRINCIPAL_MAP", "")
	t.Setenv("A2A_INJECT_CONFIRM", "")
	t.Setenv("A2A_DOOR_LISTEN", "")
	t.Setenv("A2A_DOOR_TOKEN", "")
	t.Setenv("A2A_DOOR_PRINCIPAL_MAP", "")
	t.Setenv("A2A_DOOR_PUBLIC_URL", "")
	t.Setenv("A2A_CONSOLE_DOOR", "")
	t.Setenv(EnvMintRunClaims, "")
	t.Setenv(envSessionRuntimeClass, "")
	t.Setenv(EnvAuditExport, "")
	t.Setenv(EnvAuditDurable, "")
}

// TestFromEnvSaltPrecedence: the salt is SESSION_KV_SALT, the one the
// install provisions (settled 8/31) — it wins over the playground override,
// which wins over the derived fallback. Deriving from the bus password is
// the recorded deviation: it breaks the cross-surface join and hands a
// de-anonymization key to whoever holds that credential.
func TestFromEnvSaltPrecedence(t *testing.T) {
	setBaseEnv(t)

	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if string(cfg.AttributionSalt) == "pw" || len(cfg.AttributionSalt) != 32 {
		t.Fatalf("derived fallback should be a 32-byte digest, not the password: %d bytes", len(cfg.AttributionSalt))
	}

	t.Setenv("A2A_ATTRIBUTION_SALT", "legacy-salt")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if string(cfg.AttributionSalt) != "legacy-salt" {
		t.Fatalf("A2A_ATTRIBUTION_SALT not honored: %q", cfg.AttributionSalt)
	}

	t.Setenv("SESSION_KV_SALT", "install-salt")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if string(cfg.AttributionSalt) != "install-salt" {
		t.Fatalf("SESSION_KV_SALT must win over every fallback: %q", cfg.AttributionSalt)
	}

	// The shipped redactor does .strip() on this env; a Secret made from a
	// file with a trailing newline must hash the same on both surfaces.
	t.Setenv("SESSION_KV_SALT", "\ninstall-salt \n")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if string(cfg.AttributionSalt) != "install-salt" {
		t.Fatalf("SESSION_KV_SALT not trimmed to match the redactor: %q", cfg.AttributionSalt)
	}

	// No salt of any kind and an empty password: the derived fallback would
	// be a public constant — refuse at boot.
	t.Setenv("SESSION_KV_SALT", "")
	t.Setenv("A2A_ATTRIBUTION_SALT", "")
	t.Setenv("NATS_PASSWORD", "")
	if _, err := FromEnv(); err == nil {
		t.Fatal("empty password with no salt accepted")
	}
}

// TestFromEnvDerivedSaltIsHKDF: with no salt provisioned and no override,
// the fallback expands the bus password through HKDF-SHA-256 under a fixed
// info string — not a bare digest of the credential (CodeQL
// go/weak-sensitive-data-hashing). The old derivation is pinned as a
// negative so reintroducing it fails here and not only in a scanner.
func TestFromEnvDerivedSaltIsHKDF(t *testing.T) {
	setBaseEnv(t)
	t.Setenv("NATS_PASSWORD", "bus-password")

	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if len(cfg.AttributionSalt) != 32 {
		t.Fatalf("derived salt is %d bytes, want 32", len(cfg.AttributionSalt))
	}
	if string(cfg.AttributionSalt) == "bus-password" {
		t.Fatal("derived salt is the bus password verbatim")
	}

	// The info string is a wire constant: spelled out here rather than read
	// from the package, so editing it in config.go fails this test.
	want, err := hkdf.Key(sha256.New, []byte("bus-password"), nil, "a2a-attribution-salt", 32)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(cfg.AttributionSalt, want) {
		t.Fatalf("derived salt = %x, want HKDF-SHA-256(password, info=%q) = %x", cfg.AttributionSalt, "a2a-attribution-salt", want)
	}

	old := sha256.Sum256([]byte("a2a-attribution-salt:bus-password"))
	if bytes.Equal(cfg.AttributionSalt, old[:]) {
		t.Fatal("derived salt is the pre-HKDF sha256(\"a2a-attribution-salt:\"+password)")
	}

	// Deterministic for one password — every gateway replica reading the
	// same Secret must produce the same pseudonyms — and different for
	// another, so the salt is not a constant with the password decorating it.
	again, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(cfg.AttributionSalt, again.AttributionSalt) {
		t.Fatal("derived salt is not deterministic for one password")
	}
	t.Setenv("NATS_PASSWORD", "other-password")
	other, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if bytes.Equal(cfg.AttributionSalt, other.AttributionSalt) {
		t.Fatal("two passwords derived the same salt")
	}
}

// TestConfigSourceHashesOnlyThroughHKDF: config.go is the file that handles
// the bus password, so no bare hash may appear in it — the hash packages it
// imports may be reached only as the constructor argument to hkdf.Key. A
// behavioural test cannot tell a digest of the password from a digest of
// something harmless; this can, and it holds for sha256.Sum256, for the
// streaming h := sha256.New(); h.Write(password) spelling, for an aliased
// import, and for a switch to sha512.
//
// Two limits, stated rather than papered over: it is scoped to this one
// file, because registry.go hashes a session key legitimately, so moving the
// derivation into another file of the package escapes it — the required
// hkdf.Key call below turns that into a failure here rather than a silent
// pass. And a repo-wide ban on this pattern belongs in
// .github/semgrep-security-audit.yml, which this test does not replace.
func TestConfigSourceHashesOnlyThroughHKDF(t *testing.T) {
	const src = "config.go"
	file, err := parser.ParseFile(token.NewFileSet(), src, nil, 0)
	if err != nil {
		t.Fatal(err)
	}

	// Local names of the bare-hash packages and of crypto/hkdf, read from
	// the import block so an alias renames nothing out of the test's sight.
	hashPkgs := map[string]bool{}
	hkdfPkg := ""
	for _, imp := range file.Imports {
		path, err := strconv.Unquote(imp.Path.Value)
		if err != nil {
			t.Fatal(err)
		}
		name := path[strings.LastIndex(path, "/")+1:]
		if imp.Name != nil {
			name = imp.Name.Name
		}
		switch path {
		case "crypto/md5", "crypto/sha1", "crypto/sha256", "crypto/sha512":
			hashPkgs[name] = true
		case "crypto/hkdf":
			hkdfPkg = name
		}
	}
	if hkdfPkg == "" {
		t.Fatalf("%s does not import crypto/hkdf: the salt derivation moved or changed, and this guard no longer covers it", src)
	}

	// The one permitted reference: the hash constructor handed to hkdf.Key.
	permitted := map[ast.Expr]bool{}
	derivations := 0
	ast.Inspect(file, func(n ast.Node) bool {
		call, ok := n.(*ast.CallExpr)
		if !ok {
			return true
		}
		fn, ok := call.Fun.(*ast.SelectorExpr)
		if !ok {
			return true
		}
		pkg, ok := fn.X.(*ast.Ident)
		if !ok || pkg.Name != hkdfPkg || fn.Sel.Name != "Key" || len(call.Args) == 0 {
			return true
		}
		derivations++
		permitted[call.Args[0]] = true
		return true
	})
	if derivations == 0 {
		t.Fatalf("%s imports crypto/hkdf but calls no hkdf.Key: the salt derivation moved or changed", src)
	}

	ast.Inspect(file, func(n ast.Node) bool {
		sel, ok := n.(*ast.SelectorExpr)
		if !ok {
			return true
		}
		pkg, ok := sel.X.(*ast.Ident)
		if !ok || !hashPkgs[pkg.Name] || permitted[sel] {
			return true
		}
		t.Errorf("%s reaches %s.%s outside hkdf.Key: the only secret in this file is NATS_PASSWORD, and a credential may not go through a bare hash", src, pkg.Name, sel.Sel.Name)
		return true
	})
}

// TestFromEnvTaskDeadline: the env contract shared with the worker adapter
// (A2A_TASK_DEADLINE_SECONDS, integer seconds) — absent means the adapter's
// own 1800s default, and a value the deadline cannot honestly enforce
// refuses at boot.
func TestFromEnvTaskDeadline(t *testing.T) {
	setBaseEnv(t)

	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.TaskDeadline != 30*time.Minute {
		t.Fatalf("default TaskDeadline = %v, want 30m", cfg.TaskDeadline)
	}

	t.Setenv("A2A_TASK_DEADLINE_SECONDS", "900")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.TaskDeadline != 15*time.Minute {
		t.Fatalf("TaskDeadline = %v, want 15m", cfg.TaskDeadline)
	}

	for _, bad := range []string{"59", "0", "-1", "30m"} {
		t.Setenv("A2A_TASK_DEADLINE_SECONDS", bad)
		if _, err := FromEnv(); err == nil {
			t.Fatalf("A2A_TASK_DEADLINE_SECONDS=%q accepted", bad)
		}
	}
}

// TestFromEnvKubectlCostTier: A2A_KUBECTL_COST_TIER, which the operator
// forwards normalised, reaches KubectlCostTier only as a plain lowercase tier
// name; anything else is dropped, and the session pod's admission charges its
// default tier.
func TestFromEnvKubectlCostTier(t *testing.T) {
	setBaseEnv(t)
	for raw, want := range map[string]string{
		"":                      "",
		"fleet":                 "fleet",
		" fleet-2\n":            "fleet-2",
		"Fleet":                 "",
		"2fleet":                "",
		"-fleet":                "",
		"fleet_x":               "",
		"../fleet":              "",
		"fl\u00e9et":            "",
		strings.Repeat("a", 32): strings.Repeat("a", 32),
		strings.Repeat("a", 33): "",
	} {
		t.Setenv("A2A_KUBECTL_COST_TIER", raw)
		cfg, err := FromEnv()
		if err != nil {
			t.Fatal(err)
		}
		if cfg.KubectlCostTier != want {
			t.Errorf("A2A_KUBECTL_COST_TIER=%q: KubectlCostTier = %q, want %q", raw, cfg.KubectlCostTier, want)
		}
	}
}

// TestFromEnvResolvedScopeConfigMap: A2A_RESOLVED_SCOPE_CONFIGMAP, which the
// operator sets on the gateway, reaches ResolvedScopeConfigMap beside the
// other scope and credential fields; absent leaves it empty, which keeps a
// target only the resolved scope reaches unconfirmed.
func TestFromEnvResolvedScopeConfigMap(t *testing.T) {
	setBaseEnv(t)

	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.ResolvedScopeConfigMap != "" {
		t.Fatalf("default ResolvedScopeConfigMap = %q, want empty", cfg.ResolvedScopeConfigMap)
	}

	t.Setenv("A2A_RESOLVED_SCOPE_CONFIGMAP", "platform-agent-resolved-scope")
	t.Setenv("A2A_MANAGEMENT_PROJECT", "mgmt-project")
	t.Setenv("A2A_CREDENTIAL_PROXY_EXEC_URL", "http://exec.example:8080")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.ResolvedScopeConfigMap != "platform-agent-resolved-scope" {
		t.Fatalf("ResolvedScopeConfigMap = %q, want platform-agent-resolved-scope", cfg.ResolvedScopeConfigMap)
	}
	if cfg.ManagementProject != "mgmt-project" || cfg.CredentialProxyExecURL != "http://exec.example:8080" {
		t.Fatalf("ManagementProject = %q, CredentialProxyExecURL = %q", cfg.ManagementProject, cfg.CredentialProxyExecURL)
	}
}

// TestFromEnvAskTTL: the independent bound on the KV ask copy — absent
// means 24h (under the stream's 72h retention, above any legitimate task),
// and a sub-minute value refuses at boot.
func TestFromEnvAskTTL(t *testing.T) {
	setBaseEnv(t)

	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.AskTTL != 24*time.Hour {
		t.Fatalf("default AskTTL = %v, want 24h", cfg.AskTTL)
	}

	t.Setenv("A2A_ASK_TTL", "2h")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.AskTTL != 2*time.Hour {
		t.Fatalf("AskTTL = %v, want 2h", cfg.AskTTL)
	}

	for _, bad := range []string{"30s", "junk"} {
		t.Setenv("A2A_ASK_TTL", bad)
		if _, err := FromEnv(); err == nil {
			t.Fatalf("A2A_ASK_TTL=%q accepted", bad)
		}
	}
}

// TestFromEnvBackendSelection: the credential set decides which backends a
// gateway runs, several may run in one process, and zero backends is a
// gateway with no front door. Socket Mode needs both Slack tokens, so half a
// pair refuses.
func TestFromEnvBackendSelection(t *testing.T) {
	setBaseEnv(t)

	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Backend() != "discord" {
		t.Fatalf("Backend() = %q, want discord", cfg.Backend())
	}

	t.Setenv("DISCORD_TOKEN", "")
	t.Setenv("SLACK_BOT_TOKEN", "xoxb-1")
	t.Setenv("SLACK_APP_TOKEN", "xapp-1")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Backend() != "slack" {
		t.Fatalf("Backend() = %q, want slack", cfg.Backend())
	}

	t.Setenv("DISCORD_TOKEN", "x")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatalf("slack and discord in one process refused: %v", err)
	}
	if got, want := cfg.Backends(), []string{"slack", "discord"}; !slices.Equal(got, want) {
		t.Fatalf("Backends() = %v, want %v", got, want)
	}

	t.Setenv("DISCORD_TOKEN", "")
	t.Setenv("SLACK_BOT_TOKEN", "")
	t.Setenv("SLACK_APP_TOKEN", "")
	if _, err := FromEnv(); err == nil {
		t.Fatal("no backend accepted")
	}

	t.Setenv("SLACK_BOT_TOKEN", "xoxb-1")
	if _, err := FromEnv(); err == nil {
		t.Fatal("half a Slack token pair accepted; Socket Mode needs both")
	}
}

// TestFromEnvSessionTTL: the bound on idle session records in session-state —
// absent means 7 days (well past TASKS 72h retention), and a sub-72h
// value or invalid format refuses at boot.
func TestFromEnvSessionTTL(t *testing.T) {
	setBaseEnv(t)

	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.SessionTTL != 7*24*time.Hour {
		t.Fatalf("default SessionTTL = %v, want 168h", cfg.SessionTTL)
	}

	t.Setenv("A2A_SESSION_TTL", "96h")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.SessionTTL != 96*time.Hour {
		t.Fatalf("SessionTTL = %v, want 96h", cfg.SessionTTL)
	}

	for _, bad := range []string{"71h", "48h", "30m", "junk"} {
		t.Setenv("A2A_SESSION_TTL", bad)
		if _, err := FromEnv(); err == nil {
			t.Fatalf("A2A_SESSION_TTL=%q accepted", bad)
		}
	}

	// Refusal when SessionTTL <= TaskDeadline
	t.Setenv("A2A_SESSION_TTL", "96h")
	t.Setenv("A2A_TASK_DEADLINE_SECONDS", fmt.Sprintf("%d", int((100*time.Hour).Seconds())))
	if _, err := FromEnv(); err == nil {
		t.Fatal("expected refusal when SessionTTL <= TaskDeadline, got nil")
	}
}

// pairs are exactly what a hand-enumerated switch leaves a hole in — the
// two-backend switch this merged from only knew about one pair, and a fourth
// backend must not be addable with a combination nobody checked. Any set of
// real backends is accepted, listed by Backends() in order gchat, slack,
// discord; zero with no door, and any half Slack pair, refuse. The door is
// the other axis: it is not a backend, so it must sit beside any of them
// without displacing one, count as an ingress on its own, and change none of
// the refusals.
func TestFromEnvBackendCombinations(t *testing.T) {
	const (
		discord = "x"
		bot     = "xoxb-1"
		app     = "xapp-1"
		relay   = "http://relay.ns.svc:8081"
		door    = ":8099"
	)
	for _, d := range []string{"", discord} {
		for _, b := range []string{"", bot} {
			for _, a := range []string{"", app} {
				for _, g := range []string{"", relay} {
					for _, i := range []string{"", door} {
						name := fmt.Sprintf("discord=%t/bot=%t/app=%t/gchat=%t/door=%t", d != "", b != "", a != "", g != "", i != "")
						t.Run(name, func(t *testing.T) {
							setBaseEnv(t)
							t.Setenv("DISCORD_TOKEN", d)
							t.Setenv("SLACK_BOT_TOKEN", b)
							t.Setenv("SLACK_APP_TOKEN", a)
							t.Setenv("A2A_GCHAT_RELAY_URL", g)
							t.Setenv("A2A_INJECT_LISTEN", i)
							if i != "" {
								t.Setenv("A2A_INJECT_TOKEN", "s3cret")
							}

							// A half Slack pair is a typo, never a choice.
							halfPair := (b != "") != (a != "")
							var armed []string
							if g != "" {
								armed = append(armed, "gchat")
							}
							if b != "" {
								armed = append(armed, "slack")
							}
							if d != "" {
								armed = append(armed, "discord")
							}
							// The door alone is an ingress (decided 2026-09-17,
							// see FromEnv); with nothing else armed Backend()
							// is "" rather than a real backend's name.
							want := ""
							if len(armed) > 0 {
								want = armed[0]
							}

							cfg, err := FromEnv()
							if halfPair || (len(armed) == 0 && i == "") {
								if err == nil {
									t.Fatalf("FromEnv() accepted %s (armed=%v, halfPair=%t); backend = %q",
										name, armed, halfPair, cfg.Backend())
								}
								return
							}
							if err != nil {
								t.Fatalf("FromEnv() refused %s: %v", name, err)
							}
							if got := cfg.Backends(); !slices.Equal(got, armed) {
								t.Fatalf("Backends() = %v, want %v", got, armed)
							}
							if got := cfg.Backend(); got != want {
								t.Fatalf("Backend() = %q, want %q: the door must not displace or stand in for a real backend", got, want)
							}
							if cfg.InjectArmed() != (i != "") {
								t.Fatalf("InjectArmed() = %t with A2A_INJECT_LISTEN=%q", cfg.InjectArmed(), i)
							}
						})
					}
				}
			}
		}
	}
}

// TestFromEnvFirstEventGrace: the bound on a task with no events at all —
// absent means 10m (the pod deadline's pre-start budget), and a sub-minute
// value refuses at boot.
func TestFromEnvFirstEventGrace(t *testing.T) {
	setBaseEnv(t)

	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.FirstEventGrace != 10*time.Minute {
		t.Fatalf("default FirstEventGrace = %v, want 10m", cfg.FirstEventGrace)
	}

	t.Setenv("A2A_FIRST_EVENT_GRACE", "3m")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.FirstEventGrace != 3*time.Minute {
		t.Fatalf("FirstEventGrace = %v, want 3m", cfg.FirstEventGrace)
	}

	for _, bad := range []string{"30s", "junk"} {
		t.Setenv("A2A_FIRST_EVENT_GRACE", bad)
		if _, err := FromEnv(); err == nil {
			t.Fatalf("A2A_FIRST_EVENT_GRACE=%q accepted", bad)
		}
	}
}

// TestFromEnvCardStop: the card stop is off unless exactly "true" (a rollout
// switch, so a typo leaves the old reply), and its bound is 75s by default,
// a Go duration, and never under the floor the bridge's own turn wait sets.
func TestFromEnvCardStop(t *testing.T) {
	setBaseEnv(t)
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.CardStop || cfg.CardStopTimeout != 75*time.Second {
		t.Fatalf("defaults: CardStop %v, CardStopTimeout %v; want off and 75s", cfg.CardStop, cfg.CardStopTimeout)
	}
	for value, want := range map[string]bool{"true": true, "TRUE": false, "1": false, "false": false} {
		t.Setenv("A2A_CARD_STOP", value)
		if cfg, err = FromEnv(); err != nil || cfg.CardStop != want {
			t.Errorf("A2A_CARD_STOP=%q: CardStop %v (err %v), want %v", value, cfg.CardStop, err, want)
		}
	}
	t.Setenv("A2A_CARD_STOP_TIMEOUT", "2m")
	if cfg, err = FromEnv(); err != nil || cfg.CardStopTimeout != 2*time.Minute {
		t.Fatalf("A2A_CARD_STOP_TIMEOUT=2m: %v (err %v)", cfg.CardStopTimeout, err)
	}
	for _, bad := range []string{"29s", "75", "junk"} {
		t.Setenv("A2A_CARD_STOP_TIMEOUT", bad)
		if _, err := FromEnv(); err == nil {
			t.Errorf("A2A_CARD_STOP_TIMEOUT=%q accepted", bad)
		}
	}
}

// TestFromEnvOwnerDeployment: the owner passes through; empty stays empty
// (playground spawns unowned pods, the documented fallback).
func TestFromEnvOwnerDeployment(t *testing.T) {
	setBaseEnv(t)

	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.OwnerDeployment != "" {
		t.Fatalf("OwnerDeployment = %q, want empty", cfg.OwnerDeployment)
	}

	t.Setenv("A2A_OWNER_DEPLOYMENT", "agent-a2a-gateway")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.OwnerDeployment != "agent-a2a-gateway" {
		t.Fatalf("OwnerDeployment = %q", cfg.OwnerDeployment)
	}
}

// TestFromEnvGchatBackendSelection: setting the relay URL selects the gchat
// backend and carries the allowlist; the token path has a projected default.
func TestFromEnvGchatBackendSelection(t *testing.T) {
	setBaseEnv(t)
	t.Setenv("DISCORD_TOKEN", "")
	t.Setenv("A2A_GCHAT_RELAY_URL", "http://relay.ns.svc:8081")
	t.Setenv("A2A_GCHAT_ALLOWED_USERS", "a@example.com, B@example.com ,")
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Backend() != "gchat" {
		t.Fatalf("Backend() = %q, want gchat", cfg.Backend())
	}
	if cfg.GchatTokenPath != "/var/run/secrets/a2a-chat-relay/token" {
		t.Fatalf("token path default = %q", cfg.GchatTokenPath)
	}
	if len(cfg.GchatAllowedUsers) != 2 || cfg.GchatAllowedUsers[0] != "a@example.com" || cfg.GchatAllowedUsers[1] != "B@example.com" {
		t.Fatalf("allowed users = %v", cfg.GchatAllowedUsers)
	}
	if cfg.GchatAllowAllUsers {
		t.Fatal("allow-all must be off unless stated")
	}
	t.Setenv("A2A_GCHAT_ALLOW_ALL_USERS", "true")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if !cfg.GchatAllowAllUsers {
		t.Fatal("A2A_GCHAT_ALLOW_ALL_USERS=true not honored")
	}
}

// TestFromEnvTeamsBackendSelection: the Teams relay URL selects the teams
// backend; the token path defaults to the chat relay's projected token (one
// audience serves both relays); the allowlist is split, trimmed and
// case-preserved; allow-all is off unless stated; cards are on unless
// A2A_TEAMS_ADAPTIVE_CARDS is exactly "false"; home and tenant are trimmed.
func TestFromEnvTeamsBackendSelection(t *testing.T) {
	setBaseEnv(t)
	t.Setenv("DISCORD_TOKEN", "")
	t.Setenv("A2A_TEAMS_RELAY_URL", " http://relay.ns.svc:8081 ")
	t.Setenv("A2A_TEAMS_ALLOWED_USERS", "05E62547-5ee7-41be-9639-155d9212be8f, 29:1abc ,")
	t.Setenv("A2A_TEAMS_HOME_CHANNEL", " 19:abc@thread.tacv2 ")
	t.Setenv("A2A_TEAMS_TENANT_ID", " 759d68f0 ")
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Backend() != "teams" {
		t.Fatalf("Backend() = %q, want teams", cfg.Backend())
	}
	if cfg.TeamsRelayURL != "http://relay.ns.svc:8081" {
		t.Fatalf("relay URL = %q", cfg.TeamsRelayURL)
	}
	if cfg.TeamsTokenPath != "/var/run/secrets/a2a-chat-relay/token" {
		t.Fatalf("token path default = %q", cfg.TeamsTokenPath)
	}
	if len(cfg.TeamsAllowedUsers) != 2 || cfg.TeamsAllowedUsers[0] != "05E62547-5ee7-41be-9639-155d9212be8f" || cfg.TeamsAllowedUsers[1] != "29:1abc" {
		t.Fatalf("allowed users = %v", cfg.TeamsAllowedUsers)
	}
	if cfg.TeamsAllowAllUsers {
		t.Fatal("allow-all must be off unless stated")
	}
	if cfg.TeamsHomeChannel != "19:abc@thread.tacv2" || cfg.TeamsTenantID != "759d68f0" {
		t.Fatalf("home %q tenant %q", cfg.TeamsHomeChannel, cfg.TeamsTenantID)
	}
	if !cfg.TeamsAdaptiveCards {
		t.Fatal("cards must be on unless stated")
	}
	if !cfg.TeamsMessageMarks {
		t.Fatal("message marks must be on unless stated")
	}
	t.Setenv("A2A_TEAMS_ALLOW_ALL_USERS", "true")
	t.Setenv("A2A_TEAMS_ADAPTIVE_CARDS", "false")
	t.Setenv("A2A_TEAMS_TOKEN_PATH", "/var/run/secrets/teams/token")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if !cfg.TeamsAllowAllUsers || cfg.TeamsAdaptiveCards || cfg.TeamsTokenPath != "/var/run/secrets/teams/token" {
		t.Fatalf("allow-all %v cards %v token path %q", cfg.TeamsAllowAllUsers, cfg.TeamsAdaptiveCards, cfg.TeamsTokenPath)
	}
	t.Setenv("A2A_TEAMS_ADAPTIVE_CARDS", "off")
	if cfg, err = FromEnv(); err != nil || !cfg.TeamsAdaptiveCards {
		t.Fatalf("only the word false turns cards off: cards %v err %v", cfg.TeamsAdaptiveCards, err)
	}
	t.Setenv("A2A_TEAMS_MESSAGE_MARKS", "false")
	if cfg, err = FromEnv(); err != nil || cfg.TeamsMessageMarks {
		t.Fatalf("false turns message marks off: marks %v err %v", cfg.TeamsMessageMarks, err)
	}
	t.Setenv("A2A_TEAMS_MESSAGE_MARKS", "off")
	if cfg, err = FromEnv(); err != nil || !cfg.TeamsMessageMarks {
		t.Fatalf("only the word false turns message marks off: marks %v err %v", cfg.TeamsMessageMarks, err)
	}
}

// TestFromEnvSlackAllowlist: the Slack backend carries its allowlist the way
// gchat does (TestFromEnvGchatBackendSelection): split on commas, trimmed,
// empties dropped, case preserved (Slack member ids compare exactly), and
// allow-all off unless stated.
func TestFromEnvSlackAllowlist(t *testing.T) {
	setBaseEnv(t)
	t.Setenv("DISCORD_TOKEN", "")
	t.Setenv("SLACK_BOT_TOKEN", "xoxb-1")
	t.Setenv("SLACK_APP_TOKEN", "xapp-1")
	t.Setenv("A2A_SLACK_ALLOWED_USERS", "U1, u2 ,")
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if len(cfg.SlackAllowedUsers) != 2 || cfg.SlackAllowedUsers[0] != "U1" || cfg.SlackAllowedUsers[1] != "u2" {
		t.Fatalf("allowed users = %v", cfg.SlackAllowedUsers)
	}
	if cfg.SlackAllowAllUsers {
		t.Fatal("allow-all must be off unless stated")
	}
	t.Setenv("A2A_SLACK_ALLOW_ALL_USERS", "true")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if !cfg.SlackAllowAllUsers {
		t.Fatal("A2A_SLACK_ALLOW_ALL_USERS=true not honored")
	}
}

// TestFromEnvSlackTokensStripLikeTheBroker: the broker reads the same Secret
// keys with Python's str.strip() (credential_proxy.py, SLACK_BOT_TOKEN and
// SLACK_APP_TOKEN), so a value with a trailing newline (a Secret made with
// --from-file, or an `echo` without -n) worked under `today`. The gateway
// strips the same set and nothing else: the separators U+001C-U+001F that
// Python counts as whitespace and Go's unicode.IsSpace does not, and no
// comma handling (a list stays one token, which auth.test then refuses).
func TestFromEnvSlackTokensStripLikeTheBroker(t *testing.T) {
	for _, tc := range []struct {
		name, bot, app, wantBot, wantApp string
	}{
		{"trailing newline", "xoxb-1\n", "xapp-1\n", "xoxb-1", "xapp-1"},
		{"trailing space", "xoxb-1 ", "xapp-1 ", "xoxb-1", "xapp-1"},
		{"surrounding mixed", " \txoxb-1\r\n", "\u00a0xapp-1\u3000", "xoxb-1", "xapp-1"},
		{"python-only separators", "\x1cxoxb-1\x1f", "xapp-1\x1d\x1e", "xoxb-1", "xapp-1"},
		{"inner text untouched", "xoxb-A, xoxb-B\n", "xapp-1", "xoxb-A, xoxb-B", "xapp-1"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			setBaseEnv(t)
			t.Setenv("DISCORD_TOKEN", "")
			t.Setenv("SLACK_BOT_TOKEN", tc.bot)
			t.Setenv("SLACK_APP_TOKEN", tc.app)
			cfg, err := FromEnv()
			if err != nil {
				t.Fatal(err)
			}
			if cfg.SlackBotToken != tc.wantBot || cfg.SlackAppToken != tc.wantApp {
				t.Fatalf("tokens = %q, %q; want %q, %q", cfg.SlackBotToken, cfg.SlackAppToken, tc.wantBot, tc.wantApp)
			}
		})
	}
	// A whitespace-only value strips to empty, as the broker's does, so it
	// counts as unset: half a pair is refused rather than armed.
	setBaseEnv(t)
	t.Setenv("DISCORD_TOKEN", "")
	t.Setenv("SLACK_BOT_TOKEN", "xoxb-1")
	t.Setenv("SLACK_APP_TOKEN", " \n")
	if _, err := FromEnv(); err == nil || !strings.Contains(err.Error(), "arm Slack together") {
		t.Fatalf("whitespace-only app token: err = %v, want the half-pair refusal", err)
	}
}

// TestFromEnvInjectDoorArmsOnItsOwn: the door alone is enough for the gateway
// to start, which is what makes it the answer for an eval install (#1660) --
// a gateway with no ingress at all crash-loops, so a `mode: next` install
// never reads Ready and nothing can gate a rollout on it.
func TestFromEnvInjectDoorArmsOnItsOwn(t *testing.T) {
	setBaseEnv(t)
	t.Setenv("DISCORD_TOKEN", "")
	t.Setenv("A2A_INJECT_LISTEN", " :8099 ")
	t.Setenv("A2A_INJECT_TOKEN", " s3cret ")
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if !cfg.InjectArmed() {
		t.Fatal("the door is not armed")
	}
	// No REAL backend, and Backend() says so rather than naming the door:
	// which backend a gateway has and whether its door is open are two
	// questions, and collapsing them is what made the door exclusive.
	if cfg.Backend() != "" {
		t.Fatalf("Backend() = %q, want empty: the door is not a backend", cfg.Backend())
	}
	// Trimmed, because a value that is nothing but whitespace must read as
	// unset rather than as a door armed on an address net.Listen refuses.
	if cfg.InjectListen != ":8099" || cfg.InjectToken != "s3cret" {
		t.Fatalf("listen = %q token = %q, want both trimmed", cfg.InjectListen, cfg.InjectToken)
	}
	// Its own map, and never the chat backends'. An entry written for a
	// Discord sender must be unreachable from a door that takes its author
	// from a request body.
	if cfg.InjectPrincipalMapPath != defaultInjectPrincipalMapPath {
		t.Fatalf("InjectPrincipalMapPath = %q, want %q", cfg.InjectPrincipalMapPath, defaultInjectPrincipalMapPath)
	}
	if cfg.InjectPrincipalMapPath == cfg.PrincipalMapPath {
		t.Fatal("the door reads the chat backends' principal map")
	}

	t.Setenv("A2A_INJECT_LISTEN", "   ")
	if _, err := FromEnv(); err == nil {
		t.Fatal("a whitespace-only A2A_INJECT_LISTEN with no other ingress must refuse, not arm a door")
	}
}

// TestFromEnvRefusesADoorWithNoToken: there is no unauthenticated mode. The
// fence in front of the door does not govern the port-forward its caller
// uses, so a door without a token would widen who can drive the platform
// persona from the holders of the agent's API key to anyone with
// pods/portforward in the namespace.
func TestFromEnvRefusesADoorWithNoToken(t *testing.T) {
	setBaseEnv(t)
	t.Setenv("DISCORD_TOKEN", "")
	t.Setenv("A2A_INJECT_LISTEN", ":8099")
	t.Setenv("A2A_INJECT_TOKEN", "")
	_, err := FromEnv()
	if err == nil {
		t.Fatal("the door armed with no bearer token")
	}
	if !strings.Contains(err.Error(), "A2A_INJECT_TOKEN") {
		t.Fatalf("the refusal does not name the variable to set: %v", err)
	}
	// Whitespace is not a token either.
	t.Setenv("A2A_INJECT_TOKEN", "   ")
	if _, err := FromEnv(); err == nil {
		t.Fatal("whitespace passed as a bearer token")
	}
}

// TestFromEnvTheDoorSitsBesideARealBackend is the decision this guard
// encodes (bnaylor, 2026-09-17): the door is a side door, not a backend.
//
// The guard exists so that a two-backend misconfiguration cannot leave one
// backend silently unconsumed -- two processes on one Chat relay durable
// split its deliveries. A local HTTP door consumes nothing and competes for
// nothing, so counting it would buy no safety and would cost stage 2 the
// thing it needs: the eval door and the Chat relay on one install, so the
// two transports can be compared against it.
func TestFromEnvTheDoorSitsBesideARealBackend(t *testing.T) {
	for _, tc := range []struct {
		name    string
		env     map[string]string
		backend string
	}{
		{"beside discord", map[string]string{"DISCORD_TOKEN": "x"}, discordBackend},
		{"beside the chat relay", map[string]string{
			"DISCORD_TOKEN": "", "A2A_GCHAT_RELAY_URL": "http://relay.ns.svc:8081",
		}, gchatBackend},
		{"beside the slack pair", map[string]string{
			"DISCORD_TOKEN": "", "SLACK_BOT_TOKEN": "xoxb-1", "SLACK_APP_TOKEN": "xapp-1",
		}, slackBackend},
	} {
		t.Run(tc.name, func(t *testing.T) {
			setBaseEnv(t)
			for key, value := range tc.env {
				t.Setenv(key, value)
			}
			t.Setenv("A2A_INJECT_LISTEN", ":8099")
			t.Setenv("A2A_INJECT_TOKEN", "s3cret")
			cfg, err := FromEnv()
			if err != nil {
				t.Fatalf("the door beside one real backend must be accepted: %v", err)
			}
			if cfg.Backend() != tc.backend {
				t.Fatalf("Backend() = %q, want %q: the door must not displace the real backend",
					cfg.Backend(), tc.backend)
			}
			if !cfg.InjectArmed() {
				t.Fatal("the door is not armed beside the backend")
			}
		})
	}
}

// TestFromEnvRefusesNoIngressAtAll: no backend and no door is a
// misconfiguration, not a default.
func TestFromEnvRefusesNoIngressAtAll(t *testing.T) {
	setBaseEnv(t)
	t.Setenv("DISCORD_TOKEN", "")
	t.Setenv("A2A_GCHAT_RELAY_URL", "")
	t.Setenv("A2A_INJECT_LISTEN", "")
	if _, err := FromEnv(); err == nil {
		t.Fatal("no backend at all must refuse")
	}
}

// A typo in the display mode must be refused, not silently rendered as
// debug (the relay branches on != default).
func TestFromEnvRefusesAnUnknownDisplayMode(t *testing.T) {
	setBaseEnv(t)
	t.Setenv("A2A_CHAT_DISPLAY_MODE", "verbose")
	if _, err := FromEnv(); err == nil || !strings.Contains(err.Error(), "A2A_CHAT_DISPLAY_MODE") {
		t.Fatalf("FromEnv() error = %v; want a refusal naming A2A_CHAT_DISPLAY_MODE", err)
	}
	t.Setenv("A2A_CHAT_DISPLAY_MODE", "default")
	if cfg, err := FromEnv(); err != nil || cfg.DisplayMode != "default" {
		t.Fatalf("FromEnv() = %+v, %v", cfg, err)
	}
}

// The advisory `…events` writer-class check has to be tightenable by config,
// because the instruction attached to it is "flip this one retention window
// after the split reaches an install" and a flip that needs a new image does
// not get made. The default is the loose one: a strict gateway started before
// the window elapses refuses supervisor terminals written before the split.
func TestFromEnvStrictEventsWriter(t *testing.T) {
	setBaseEnv(t)

	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.StrictEventsWriter {
		t.Fatal("StrictEventsWriter defaults on; pre-split supervisor terminals would be refused")
	}
	if SupervisorAgreement(cfg).StrictEventsWriter {
		t.Fatal("the default config produced a strict agreement policy")
	}

	t.Setenv("A2A_STRICT_EVENTS_WRITER", "true")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if !cfg.StrictEventsWriter {
		t.Fatal("A2A_STRICT_EVENTS_WRITER=true did not tighten the config")
	}
	if !SupervisorAgreement(cfg).StrictEventsWriter {
		t.Fatal("the tightened config did not reach the agreement policy")
	}
	// The supervisor name is not lost when the flag moves.
	if got := SupervisorAgreement(cfg).Supervisor; got != gatewayParty.Session {
		t.Fatalf("Supervisor = %q, want %q", got, gatewayParty.Session)
	}

	t.Setenv("A2A_STRICT_EVENTS_WRITER", "yes")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.StrictEventsWriter {
		t.Fatal("a near-miss value tightened the check; the safe direction is loose")
	}
}

// TestDefaultAddresseeIsPlatform: "Sessions by default" phase 1 keeps the
// platform agent as the default; /session is the per-conversation opt-in.
func TestDefaultAddresseeIsPlatform(t *testing.T) {
	setBaseEnv(t)                         // the file's shared FromEnv environment (NATS_URL, salt, principal map)
	t.Setenv("A2A_DEFAULT_ADDRESSEE", "") // envOr treats empty as unset
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.DefaultAddressee != "platform" {
		t.Fatalf("DefaultAddressee = %q, want platform", cfg.DefaultAddressee)
	}
}

// The gateway half of the capability switch, asserted through FromEnv rather
// than through a Config literal. The mint side and the check side are
// rendered from one variable so they cannot drift, which only holds if each
// end reads it the same way; this is the gateway end of that claim.
func TestFromEnvCapabilityOptionalOnlyOnExactlyFalse(t *testing.T) {
	for _, tc := range []struct {
		name  string
		value string
		set   bool
		want  bool
	}{
		{name: "a default install sets nothing", set: false, want: false},
		{name: "empty is not consent", value: "", set: true, want: false},
		{name: "the rollout window", value: "false", set: true, want: true},
		{name: "explicitly required", value: "true", set: true, want: false},
		{name: "a typo enforces", value: "False", set: true, want: false},
		{name: "so does a lie", value: "0", set: true, want: false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			setBaseEnv(t)
			t.Setenv("A2A_CAPABILITY_REQUIRED", tc.value)
			if !tc.set {
				if err := os.Unsetenv("A2A_CAPABILITY_REQUIRED"); err != nil {
					t.Fatalf("could not unset: %v", err)
				}
			}
			cfg, err := FromEnv()
			if err != nil {
				t.Fatalf("FromEnv: %v", err)
			}
			if cfg.CapabilityOptional != tc.want {
				t.Errorf("CapabilityOptional = %v, want %v with A2A_CAPABILITY_REQUIRED=%q (set=%v)",
					cfg.CapabilityOptional, tc.want, tc.value, tc.set)
			}
		})
	}
}

// TestAMalformedPodNamespaceIsAGatewayBootFailure covers the gateway's share
// of a rule that all three components reading POD_NAMESPACE now get from
// capability.ValidateNamespace. The gateway is the one with the most to lose:
// it MINTS, so a ceiling built from a namespace nobody validated is inherited
// by every hop of every task the install ever runs.
//
// The second row is why this is not redundant with the Entry check that
// follows it. "a/b/c" builds "namespace/a/b/c", which Entry.Validate accepts
// as namespace=a plus a second pair b/c — so before this check the gateway
// booted clean and minted against a ceiling nobody chose. The first row
// Entry.Validate would already have caught; keeping both is what shows the
// check is doing work the existing one did not.
//
// The scope is set explicitly on the last row to pin the deliberate choice
// that an explicit A2A_AUTHORITY_SCOPE does not excuse a malformed namespace:
// it only stops the namespace from reaching the ceiling, and the gateway
// reads POD_NAMESPACE for more than that.
func TestAMalformedPodNamespaceIsAGatewayBootFailure(t *testing.T) {
	for _, tc := range []struct {
		name      string
		namespace string
		scope     capability.Scope
		wantErr   bool
	}{
		{name: "odd separators are refused by the scope check too", namespace: "team/x", wantErr: true},
		{name: "even separators validate as a different ceiling", namespace: "a/b/c", wantErr: true},
		{name: "a real namespace boots", namespace: "kubeagents-system"},
		{name: "an explicit scope does not excuse it", namespace: "team/x",
			scope: capability.Scope("namespace/kubeagents-system"), wantErr: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := &Config{Namespace: tc.namespace, AuthorityScope: tc.scope}
			c.defaultCapabilityCeiling()
			if err := c.validateCapabilityCeiling(); (err != nil) != tc.wantErr {
				t.Fatalf("validateCapabilityCeiling with Namespace=%q scope=%q err = %v, wantErr %v",
					tc.namespace, tc.scope, err, tc.wantErr)
			}
		})
	}
}

// TestAProfileTierIsNotAGatewayCeiling: read and unattended are tiers a grant
// carries only with its profile, and the gateway's install-wide mint sets no
// profile. Entry.Validate refuses a profile tier with no profile, so a gateway
// configured with A2A_AUTHORITY_TIER=read or unattended fails boot instead of
// minting profile-less roots whose first hop could pick any profile (#3659).
func TestAProfileTierIsNotAGatewayCeiling(t *testing.T) {
	for _, tier := range []capability.Tier{capability.TierRead, capability.TierUnattended} {
		c := &Config{Namespace: "kubeagents-system", AuthorityTier: tier}
		c.defaultCapabilityCeiling()
		if err := c.validateCapabilityCeiling(); err == nil || !strings.Contains(err.Error(), "names no profile") {
			t.Errorf("A2A_AUTHORITY_TIER=%s: validateCapabilityCeiling = %v, want a boot failure naming the missing profile", tier, err)
		}
	}
	c := &Config{Namespace: "kubeagents-system", AuthorityTier: capability.TierDeveloperTeam}
	c.defaultCapabilityCeiling()
	if err := c.validateCapabilityCeiling(); err != nil {
		t.Fatalf("the default tier should still boot: %v", err)
	}
}

// TestDelegationDepthMaxFromEnv: unset means 3; a value below 1 or a
// non-integer refuses the boot, the way A2A_MAX_SESSIONS does, rather than
// quietly clamping a typo into a different bound.
func TestDelegationDepthMaxFromEnv(t *testing.T) {
	setBaseEnv(t)
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.DelegationDepthMax != 3 {
		t.Fatalf("default DelegationDepthMax = %d, want 3", cfg.DelegationDepthMax)
	}

	t.Setenv("A2A_DELEGATION_DEPTH_MAX", "5")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.DelegationDepthMax != 5 {
		t.Fatalf("DelegationDepthMax = %d, want 5", cfg.DelegationDepthMax)
	}

	for _, bad := range []string{"0", "-1", "junk"} {
		t.Setenv("A2A_DELEGATION_DEPTH_MAX", bad)
		if _, err := FromEnv(); err == nil {
			t.Fatalf("A2A_DELEGATION_DEPTH_MAX=%q accepted", bad)
		} else if !strings.Contains(err.Error(), "A2A_DELEGATION_DEPTH_MAX") {
			t.Fatalf("A2A_DELEGATION_DEPTH_MAX=%q: error %q does not name the variable", bad, err)
		}
	}
}

// TestDelegationWidthMaxFromEnv: unset means a batch of up to 10 children,
// the widest FromEnv accepts. Anything from 1 to 10 is taken as set; over 10
// is refused at boot, naming the variable and the bound. A value below 1 or
// a non-integer refuses the boot, as the depth bound does.
func TestDelegationWidthMaxFromEnv(t *testing.T) {
	setBaseEnv(t)
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.DelegationWidthMax != 10 {
		t.Fatalf("default DelegationWidthMax = %d, want 10", cfg.DelegationWidthMax)
	}

	for _, n := range []int{1, 2, 10} {
		t.Setenv("A2A_DELEGATION_WIDTH_MAX", strconv.Itoa(n))
		if cfg, err = FromEnv(); err != nil || cfg.DelegationWidthMax != n {
			t.Fatalf("A2A_DELEGATION_WIDTH_MAX=%d: %v, %v", n, cfg, err)
		}
	}

	for _, wide := range []string{"11", strconv.Itoa(lib.DelegateBatchMax)} {
		t.Setenv("A2A_DELEGATION_WIDTH_MAX", wide)
		_, err := FromEnv()
		if err == nil {
			t.Fatalf("A2A_DELEGATION_WIDTH_MAX=%q accepted over 10", wide)
		}
		if !strings.Contains(err.Error(), "A2A_DELEGATION_WIDTH_MAX") || !strings.Contains(err.Error(), "at most 10") {
			t.Fatalf("A2A_DELEGATION_WIDTH_MAX=%q: error %q does not name the variable and the bound", wide, err)
		}
	}

	for _, bad := range []string{"0", "-1", "junk", strconv.Itoa(lib.DelegateBatchMax + 1)} {
		t.Setenv("A2A_DELEGATION_WIDTH_MAX", bad)
		if _, err := FromEnv(); err == nil {
			t.Fatalf("A2A_DELEGATION_WIDTH_MAX=%q accepted", bad)
		} else if !strings.Contains(err.Error(), "A2A_DELEGATION_WIDTH_MAX") {
			t.Fatalf("A2A_DELEGATION_WIDTH_MAX=%q: error %q does not name the variable", bad, err)
		}
	}
}

// TestDelegationRoundsMaxFromEnvAndTheClamp: FromEnv reads
// A2A_DELEGATION_ROUNDS_MAX as set, unset reading as 0, and refuses a
// non-integer naming the variable. New then keeps 1 to
// lib.DelegateRoundsCeiling, and, until rounds past the first are supported,
// clamps any value over 1 to 1 with a warning naming the variable.
func TestDelegationRoundsMaxFromEnvAndTheClamp(t *testing.T) {
	setBaseEnv(t)
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.DelegationRoundsMax != 0 {
		t.Fatalf("unset DelegationRoundsMax = %d, want 0 (New's default)", cfg.DelegationRoundsMax)
	}
	t.Setenv("A2A_DELEGATION_ROUNDS_MAX", "3")
	if cfg, err = FromEnv(); err != nil || cfg.DelegationRoundsMax != 3 {
		t.Fatalf("A2A_DELEGATION_ROUNDS_MAX=3: %v, %v", cfg, err)
	}
	for _, bad := range []string{"junk", "1.5", "two", "0", "-1"} {
		t.Setenv("A2A_DELEGATION_ROUNDS_MAX", bad)
		if _, err := FromEnv(); err == nil || !strings.Contains(err.Error(), "A2A_DELEGATION_ROUNDS_MAX") {
			t.Fatalf("A2A_DELEGATION_ROUNDS_MAX=%q: err %v, want one naming the variable", bad, err)
		}
	}

	for _, tc := range []struct {
		set  int
		warn string
	}{
		{0, ""},
		{1, ""},
		{3, "A2A_DELEGATION_ROUNDS_MAX: rounds above 1 are not supported yet"},
		{lib.DelegateRoundsCeiling, "rounds above 1 are not supported yet"},
		{lib.DelegateRoundsCeiling + 5, "rounds above 1 are not supported yet"},
		{-2, "A2A_DELEGATION_ROUNDS_MAX: out of range"},
	} {
		logs := &lockedBuffer{}
		got := clampDelegationRounds(tc.set, slog.New(slog.NewTextHandler(logs, nil)))
		if got != 1 {
			t.Errorf("rounds %d kept as %d, want 1", tc.set, got)
		}
		if tc.warn == "" {
			if logs.String() != "" {
				t.Errorf("rounds %d logged %q, want nothing", tc.set, logs.String())
			}
			continue
		}
		if !strings.Contains(logs.String(), "level=WARN") || !strings.Contains(logs.String(), tc.warn) {
			t.Errorf("rounds %d logged %q, want a warning with %q", tc.set, logs.String(), tc.warn)
		}
	}
}

// The writers' bounds stay 16 while the readers' ceilings sit above them, so
// a release that raises a writer's bound finds the readers of the release
// before already taking the wider shape. An over-rounds refusal carries
// roundsMax + 1, so the round reader must stay strictly above the writer.
func TestTheWritersBoundsSitUnderTheReadersCeilings(t *testing.T) {
	if lib.DelegateBatchMax != 16 || lib.DelegateRoundsCeiling != 16 {
		t.Fatalf("the writers' bounds are %d and %d, want 16 and 16", lib.DelegateBatchMax, lib.DelegateRoundsCeiling)
	}
	if lib.DelegateBatchReadMax <= lib.DelegateBatchMax || lib.DelegateRoundsReadCeiling <= lib.DelegateRoundsCeiling {
		t.Fatalf("the readers' ceilings %d and %d are not past the writers' 16", lib.DelegateBatchReadMax, lib.DelegateRoundsReadCeiling)
	}
}

// A Config built directly, bypassing FromEnv, with a width past the writers'
// ceiling is clamped to it by New, with a warning, so no delegateTargets part
// offers a batch the readers of the release before may refuse.
func TestNewClampsADirectlyBuiltWidthToTheWritersCeiling(t *testing.T) {
	s := startServer(t)
	url := s.ClientURL()
	provision(t, url)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	client, err := lib.Connect(ctx, url, lib.WithName("gateway-test"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	for _, tc := range []struct{ set, want int }{
		{lib.DelegateBatchMax, lib.DelegateBatchMax},
		{lib.DelegateBatchMax + 1, lib.DelegateBatchMax},
		{lib.DelegateBatchReadMax, lib.DelegateBatchMax},
	} {
		logs := &bytes.Buffer{}
		cfg := &Config{
			NATSURL: url, DefaultAddressee: "platform", IdleTTL: 30 * time.Minute,
			AttributionSalt: []byte("test-salt"), ConsoleDoor: true, DelegationWidthMax: tc.set,
		}
		if _, err := New(Options{Client: client, Adapter: newFakeAdapter(), Config: cfg, Logger: slog.New(slog.NewTextHandler(logs, nil))}); err != nil {
			t.Fatal(err)
		}
		if cfg.DelegationWidthMax != tc.want {
			t.Errorf("width %d kept as %d, want %d", tc.set, cfg.DelegationWidthMax, tc.want)
		}
		if warned := strings.Contains(logs.String(), "level=WARN") && strings.Contains(logs.String(), "past the writers' ceiling"); warned != (tc.set != tc.want) {
			t.Errorf("width %d: warned %t, logs %q", tc.set, warned, logs.String())
		}
	}
}

// The CA file and its ConfigMap come as a pair: the gateway would connect on
// the file alone while every session pod it spawned got no CA.
func TestFromEnvRefusesHalfTheBusTrust(t *testing.T) {
	for _, tc := range []struct{ file, cm string }{{"/etc/a2a-nats-ca/ca.crt", ""}, {"", "agent-a2a-nats-ca-bundle"}} {
		setBaseEnv(t)
		t.Setenv(lib.EnvNATSCAFile, tc.file)
		t.Setenv(EnvNATSCAConfigMap, tc.cm)
		if _, err := FromEnv(); err == nil {
			t.Errorf("FromEnv accepted %s=%q with %s=%q", lib.EnvNATSCAFile, tc.file, EnvNATSCAConfigMap, tc.cm)
		}
	}
	setBaseEnv(t)
	t.Setenv(lib.EnvNATSCAFile, "/etc/a2a-nats-ca/ca.crt")
	t.Setenv(EnvNATSCAConfigMap, "agent-a2a-nats-ca-bundle")
	cfg, err := FromEnv()
	if err != nil {
		t.Fatalf("FromEnv refused the pair: %v", err)
	}
	if cfg.NATSCAFile != "/etc/a2a-nats-ca/ca.crt" || cfg.NATSCAConfigMap != "agent-a2a-nats-ca-bundle" {
		t.Errorf("cfg = %q / %q", cfg.NATSCAFile, cfg.NATSCAConfigMap)
	}
}

// The console door alone starts a gateway (A2A_CONSOLE_DOOR=true), as a door
// does: no backend name, and never in place of a real backend. Anything but
// "true" leaves the no-backend refusal as it was.
func TestFromEnvConsoleDoor(t *testing.T) {
	for value, wantErr := range map[string]bool{"true": false, "": true, "1": true, "TRUE": true} {
		t.Run("alone/"+value, func(t *testing.T) {
			setBaseEnv(t)
			t.Setenv("DISCORD_TOKEN", "")
			t.Setenv("A2A_CONSOLE_DOOR", value)
			cfg, err := FromEnv()
			if wantErr {
				if err == nil || !strings.Contains(err.Error(), "A2A_CONSOLE_DOOR") {
					t.Fatalf("A2A_CONSOLE_DOOR=%q: err = %v, want the no-backend refusal naming it", value, err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if !cfg.ConsoleDoor || cfg.Backend() != "" {
				t.Errorf("console door = %v, backend = %q; want the door and no backend", cfg.ConsoleDoor, cfg.Backend())
			}
		})
	}
	t.Run("beside a backend", func(t *testing.T) {
		setBaseEnv(t)
		t.Setenv("A2A_CONSOLE_DOOR", "true")
		t.Setenv("DISCORD_TOKEN", "x")
		cfg, err := FromEnv()
		if err != nil {
			t.Fatal(err)
		}
		if cfg.Backend() != discordBackend {
			t.Errorf("Backend() = %q; the console door must not displace a real backend", cfg.Backend())
		}
	})
}

// A gateway whose only ingress is the console door attributes to the console,
// never "": New's default must say what the backend is.
func TestNewDefaultsAConsoleOnlyGatewayToTheConsole(t *testing.T) {
	s := startServer(t)
	url := s.ClientURL()
	provision(t, url)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	client, err := lib.Connect(ctx, url, lib.WithName("gateway-test"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	cfg := &Config{
		NATSURL:          url,
		DefaultAddressee: "platform",
		IdleTTL:          30 * time.Minute,
		AttributionSalt:  []byte("test-salt"),
		ConsoleDoor:      true,
	}
	g, err := New(Options{Client: client, Adapter: newFakeAdapter(), Config: cfg})
	if err != nil {
		t.Fatal(err)
	}
	if g.backend != consoleBackend {
		t.Fatalf("a console-only gateway attributes to %q, want %q", g.backend, consoleBackend)
	}
}

func TestConfigHomeLearnArmed(t *testing.T) {
	armed := Config{SlackBotToken: "xoxb-x", HomeChannelRecord: "platform-agent-home-channel", HomeChannelLearn: true}
	cases := []struct {
		name string
		mut  func(*Config)
		want bool
	}{
		{"all gates hold", func(*Config) {}, true},
		{"policy absent is auto", func(c *Config) { c.SlackHomePolicy = "" }, true},
		{"CR home set", func(c *Config) { c.SlackHomeChannel = "C0HOME" }, false},
		{"CR home set but malformed", func(c *Config) { c.SlackHomeChannel = "general" }, false},
		{"policy manual", func(c *Config) { c.SlackHomePolicy = slackHomePolicyManual }, false},
		{"no record named", func(c *Config) { c.HomeChannelRecord = "" }, false},
		{"learn not armed by the operator", func(c *Config) { c.HomeChannelLearn = false }, false},
		{"Chat armed beside Slack", func(c *Config) { c.GchatRelayURL = "https://relay" }, true},
		{"no backend", func(c *Config) { c.SlackBotToken = "" }, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			c := armed
			tc.mut(&c)
			if got := c.HomeLearnArmed(); got != tc.want {
				t.Errorf("HomeLearnArmed = %v, want %v", got, tc.want)
			}
		})
	}
}

// TestFromEnvGatewayLease: no Lease runs the gateway unelected; a Lease needs
// the pod's name, the election's identity.
func TestFromEnvGatewayLease(t *testing.T) {
	setBaseEnv(t)
	t.Setenv("A2A_GATEWAY_LEASE", "")
	t.Setenv("POD_NAME", "platform-agent-a2a-gateway-7d9f-abcde")
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Elected() {
		t.Fatal("elected with no Lease named")
	}

	t.Setenv("A2A_GATEWAY_LEASE", "platform-agent-a2a-gateway")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if !cfg.Elected() || cfg.GatewayLease != "platform-agent-a2a-gateway" || cfg.PodName != "platform-agent-a2a-gateway-7d9f-abcde" {
		t.Fatalf("lease %q, identity %q, elected %v", cfg.GatewayLease, cfg.PodName, cfg.Elected())
	}

	t.Setenv("POD_NAME", "")
	if _, err := FromEnv(); err == nil || !strings.Contains(err.Error(), "POD_NAME") {
		t.Fatalf("a Lease with no pod name = %v, want it refused naming POD_NAME", err)
	}
}

func TestPeopleSeenOffIsReadFromItsEnv(t *testing.T) {
	for _, tc := range []struct {
		value string
		off   bool
	}{{"", false}, {"true", false}, {"false", true}, {" false ", true}} {
		setBaseEnv(t)
		t.Setenv(envPeopleSeen, tc.value)
		cfg, err := FromEnv()
		if err != nil {
			t.Fatal(err)
		}
		if cfg.PeopleSeenOff != tc.off {
			t.Errorf("%q: PeopleSeenOff=%v, want %v", tc.value, cfg.PeopleSeenOff, tc.off)
		}
	}
}

func TestBackendsListsEveryArmedBackendInOrder(t *testing.T) {
	for _, tc := range []struct {
		name string
		cfg  Config
		want []string
	}{
		{"none", Config{}, nil},
		{"door only", Config{InjectListen: ":1", InjectToken: "t"}, nil},
		{"gchat", Config{GchatRelayURL: "http://relay"}, []string{"gchat"}},
		{"slack", Config{SlackBotToken: "xoxb-1", SlackAppToken: "xapp-1"}, []string{"slack"}},
		{"gchat and slack", Config{GchatRelayURL: "http://relay", SlackBotToken: "xoxb-1", SlackAppToken: "xapp-1"}, []string{"gchat", "slack"}},
		{"all three, discord last", Config{DiscordToken: "x", SlackBotToken: "xoxb-1", SlackAppToken: "xapp-1", GchatRelayURL: "http://relay"}, []string{"gchat", "slack", "discord"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := tc.cfg.Backends(); !slices.Equal(got, tc.want) {
				t.Fatalf("Backends() = %v, want %v", got, tc.want)
			}
			// Backend() stays the first of the list, or today's default answers.
			if len(tc.want) > 0 && tc.cfg.Backend() != tc.want[0] {
				t.Fatalf("Backend() = %q, want %q", tc.cfg.Backend(), tc.want[0])
			}
		})
	}
}

func TestFromEnvAcceptsEveryArmedBackend(t *testing.T) {
	for _, tc := range []struct {
		name string
		env  map[string]string
		want []string
	}{
		{"gchat and slack", map[string]string{"A2A_GCHAT_RELAY_URL": "http://relay.ns.svc:8081", "SLACK_BOT_TOKEN": "xoxb-1", "SLACK_APP_TOKEN": "xapp-1"}, []string{"gchat", "slack"}},
		{"discord and gchat", map[string]string{"DISCORD_TOKEN": "x", "A2A_GCHAT_RELAY_URL": "http://relay.ns.svc:8081"}, []string{"gchat", "discord"}},
		{"all three with the door open", map[string]string{"DISCORD_TOKEN": "x", "A2A_GCHAT_RELAY_URL": "http://relay.ns.svc:8081", "SLACK_BOT_TOKEN": "xoxb-1", "SLACK_APP_TOKEN": "xapp-1", "A2A_INJECT_LISTEN": ":8099", "A2A_INJECT_TOKEN": "s3cret"}, []string{"gchat", "slack", "discord"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			setBaseEnv(t)
			t.Setenv("DISCORD_TOKEN", "")
			for k, v := range tc.env {
				t.Setenv(k, v)
			}
			cfg, err := FromEnv()
			if err != nil {
				t.Fatalf("two backends in one process refused: %v", err)
			}
			if got := cfg.Backends(); !slices.Equal(got, tc.want) {
				t.Fatalf("Backends() = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestHomeLearnArmedWithChatBesideSlack(t *testing.T) {
	cfg := Config{SlackBotToken: "xoxb-1", SlackAppToken: "xapp-1", GchatRelayURL: "http://relay",
		HomeChannelRecord: "platform-agent-chat-home", HomeChannelLearn: true}
	if !cfg.HomeLearnArmed() {
		t.Fatal("the Slack home learn went off because Chat is armed beside it")
	}
	cfg.SlackBotToken, cfg.SlackAppToken = "", ""
	if cfg.HomeLearnArmed() {
		t.Fatal("the learn armed with no Slack backend")
	}
}

// A2A_TRIGGER_EVENT_KINDS is empty by default, which admits no event
// trigger (#6572), lists the <source>/<kind> entries it names, and refuses
// an entry that isn't one, or whose source is schedule or run-now, the two
// words a schedule's keys open with.
func TestFromEnvTriggerEventKinds(t *testing.T) {
	setBaseEnv(t)
	t.Setenv("A2A_TRIGGER_EVENT_KINDS", "")
	cfg, err := FromEnv()
	if err != nil || len(cfg.TriggerEventKinds) != 0 {
		t.Fatalf("unset: %v, %v", cfg.TriggerEventKinds, err)
	}
	t.Setenv("A2A_TRIGGER_EVENT_KINDS", " triage/k8s-event, triage/gitops-drift ,")
	if cfg, err = FromEnv(); err != nil || !slices.Equal(cfg.TriggerEventKinds, []string{"triage/k8s-event", "triage/gitops-drift"}) {
		t.Fatalf("listed: %v, %v", cfg.TriggerEventKinds, err)
	}
	t.Setenv("A2A_TRIGGER_EVENT_KINDS", "event-watcher/k8s-event,event-watcher/ccc-stockout,drift-detector/gitops-drift")
	if cfg, err = FromEnv(); err != nil || !slices.Equal(cfg.TriggerEventKinds, []string{"event-watcher/k8s-event", "event-watcher/ccc-stockout", "drift-detector/gitops-drift"}) {
		t.Fatalf("operator triage list: %v, %v", cfg.TriggerEventKinds, err)
	}
	for _, bad := range []string{"triage", "schedule/k8s-event", "run-now/kubeagents-system", "Triage/k8s-event", "triage/k8s.event", "triage/a/b", "triage/", "triage/k8s-event,schedule/x"} {
		t.Setenv("A2A_TRIGGER_EVENT_KINDS", bad)
		if _, err := FromEnv(); err == nil {
			t.Errorf("%q accepted", bad)
		}
	}
}

func TestFromEnvReadsSessionRuntimeClass(t *testing.T) {
	const gvisorRuntimeClass = "gvisor"
	setBaseEnv(t)
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.SessionRuntimeClass != "" {
		t.Fatalf("unset %s gave %q, want empty", envSessionRuntimeClass, cfg.SessionRuntimeClass)
	}
	t.Setenv(envSessionRuntimeClass, "  \t\n ")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.SessionRuntimeClass != "" {
		t.Fatalf("whitespace %s gave %q, want empty", envSessionRuntimeClass, cfg.SessionRuntimeClass)
	}
	t.Setenv(envSessionRuntimeClass, " "+gvisorRuntimeClass+"\n")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.SessionRuntimeClass != gvisorRuntimeClass {
		t.Fatalf("trimmed %s gave %q, want %q", envSessionRuntimeClass, cfg.SessionRuntimeClass, gvisorRuntimeClass)
	}
}

// A2A_SCRIPT_DELEGATION_ROUNDS_MAX: unset is the wire ceiling, a whole
// number of at least one is taken, anything else names the variable.
func TestScriptDelegationRoundsMaxFromEnv(t *testing.T) {
	setBaseEnv(t)
	cfg, err := FromEnv()
	if err != nil || cfg.ScriptDelegationRoundsMax != lib.DelegateRoundsCeiling {
		t.Fatalf("unset: %v, %v; want %d", cfg, err, lib.DelegateRoundsCeiling)
	}
	t.Setenv("A2A_SCRIPT_DELEGATION_ROUNDS_MAX", "4")
	if cfg, err = FromEnv(); err != nil || cfg.ScriptDelegationRoundsMax != 4 {
		t.Fatalf("=4: %v, %v", cfg, err)
	}
	for _, bad := range []string{"junk", "0", "-3", "2.5"} {
		t.Setenv("A2A_SCRIPT_DELEGATION_ROUNDS_MAX", bad)
		if _, err := FromEnv(); err == nil || !strings.Contains(err.Error(), "A2A_SCRIPT_DELEGATION_ROUNDS_MAX") {
			t.Fatalf("=%q: err %v, want one naming the variable", bad, err)
		}
	}
}

// A2A_SHARED_RECALL_PROFILE: unset names no profile, and a value is taken
// stripped, since the shared recall compares it to a profile's name exactly.
func TestSharedRecallProfileFromEnv(t *testing.T) {
	setBaseEnv(t)
	t.Setenv(envSharedRecallProfile, "")
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.SharedRecallProfile != "" {
		t.Fatalf("unset gave %q, want no profile", cfg.SharedRecallProfile)
	}
	t.Setenv(envSharedRecallProfile, "  advisor\n")
	if cfg, err = FromEnv(); err != nil {
		t.Fatal(err)
	}
	if cfg.SharedRecallProfile != "advisor" {
		t.Fatalf("a padded value gave %q, want %q", cfg.SharedRecallProfile, "advisor")
	}
}

// The list of unattended-write schedules is a JSON array of names, each a
// valid object name. An absent or blank value is an empty list; any other
// value that is not such an array could not be read, and gives no name: one
// entry that is no valid object name makes the whole list unreadable.
func TestParseUnattendedWriteSchedules(t *testing.T) {
	for _, c := range []struct {
		name, value string
		want        []string
		unreadable  bool
	}{
		{"absent", "", nil, false},
		{"spaces", " \t\n", nil, false},
		{"an empty array", "[]", nil, false},
		{"one name", `["compliance-audit"]`, []string{"compliance-audit"}, false},
		{"two names", ` ["compliance-audit", "cost-report"]` + "\n", []string{"compliance-audit", "cost-report"}, false},
		{"a name with dots and dashes", `["audit-2.compliance.v1"]`, []string{"audit-2.compliance.v1"}, false},
		{"the longest name", `["` + strings.Repeat("a", 253) + `"]`, []string{strings.Repeat("a", 253)}, false},
		{"a padded name", `["compliance-audit", " cost-report "]`, nil, true},
		{"an empty name", `["compliance-audit", ""]`, nil, true},
		{"an upper-case name", `["Compliance-Audit"]`, nil, true},
		{"a name with a slash", `["kubeagents-system/compliance-audit"]`, nil, true},
		{"a name longer than an object name", `["` + strings.Repeat("a", 254) + `"]`, nil, true},
		{"null", "null", nil, true},
		{"an object", `{"compliance-audit": true}`, nil, true},
		{"a bare name", `"compliance-audit"`, nil, true},
		{"names with commas", "compliance-audit,cost-report", nil, true},
		{"an array with a number", `["compliance-audit", 7]`, nil, true},
		{"an array with a null", `["compliance-audit", null]`, nil, true},
		{"an array in an array", `[["compliance-audit"]]`, nil, true},
		{"broken JSON", `["compliance-audit"`, nil, true},
		{"text behind the array", `["compliance-audit"] cost-report`, nil, true},
		{"a second array", `["compliance-audit"]["cost-report"]`, nil, true},
	} {
		t.Run(c.name, func(t *testing.T) {
			got, unreadable := parseUnattendedWriteSchedules(c.value)
			if !slices.Equal(got, c.want) || unreadable != c.unreadable {
				t.Fatalf("parse(%q) = %q, unreadable %v; want %q, unreadable %v", c.value, got, unreadable, c.want, c.unreadable)
			}
		})
	}
}

// A2A_UNATTENDED_WRITE_SCHEDULES: unset is an empty list, an array is the
// list, and a value that could not be read is no start error: the config
// carries the mark and no name.
func TestUnattendedWriteSchedulesFromEnv(t *testing.T) {
	setBaseEnv(t)
	for _, c := range []struct {
		value      string
		want       []string
		unreadable bool
	}{
		{"", nil, false},
		{`["compliance-audit", "cost-report"]`, []string{"compliance-audit", "cost-report"}, false},
		{`["compliance-audit", 7]`, nil, true},
		{`["compliance-audit", "Cost Report"]`, nil, true},
	} {
		t.Setenv(envUnattendedWriteSchedules, c.value)
		cfg, err := FromEnv()
		if err != nil {
			t.Fatalf("=%q: %v", c.value, err)
		}
		if !slices.Equal(cfg.UnattendedWriteSchedules, c.want) || cfg.UnattendedWriteSchedulesUnreadable != c.unreadable {
			t.Fatalf("=%q gave %q, unreadable %v; want %q, unreadable %v", c.value, cfg.UnattendedWriteSchedules, cfg.UnattendedWriteSchedulesUnreadable, c.want, c.unreadable)
		}
	}
}

func TestFromEnvMemoryMode(t *testing.T) {
	setBaseEnv(t)
	cfg, err := FromEnv()
	if err != nil || cfg.MemoryMode != MemoryModeOff || cfg.HindsightAPIURL != "" {
		t.Fatalf("default = (%q, %q, %v), want (%q, \"\", nil)", cfg.MemoryMode, cfg.HindsightAPIURL, err, MemoryModeOff)
	}
	for _, tc := range []struct {
		raw, url, wantMode, wantURL string
		wantErr                     bool
	}{
		{" FILE ", "", MemoryModeFile, "", false},
		{"Hindsight", " http://hindsight.local:8888 ", MemoryModeHindsight, "http://hindsight.local:8888", false},
		{"off", "", MemoryModeOff, "", false},
		{"bogus", "", "", "", true},
	} {
		t.Setenv(envMemoryMode, tc.raw)
		t.Setenv(envHindsightAPIURL, tc.url)
		got, err := FromEnv()
		if (err != nil) != tc.wantErr {
			t.Fatalf("%q: err=%v, wantErr=%v", tc.raw, err, tc.wantErr)
		}
		if err == nil && (got.MemoryMode != tc.wantMode || got.HindsightAPIURL != tc.wantURL) {
			t.Fatalf("%q: got (%q, %q), want (%q, %q)", tc.raw, got.MemoryMode, got.HindsightAPIURL, tc.wantMode, tc.wantURL)
		}
	}
}
