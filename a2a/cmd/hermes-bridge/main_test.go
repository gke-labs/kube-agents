package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"runtime/debug"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	hermesbridge "github.com/gke-labs/kube-agents/a2a/hermes-bridge"
)

// unreachableNATSURL is a loopback port nothing listens on. lib.Connect
// dials once with no retry-on-failed-connect, so a refused port fails the
// dial immediately rather than waiting out a timeout.
const unreachableNATSURL = "nats://127.0.0.1:1"

// A missing NATS_URL is the one failure the bridge reports with a usage exit,
// and it is decided before anything is dialed, so a test can reach it.
func TestRealMainMissingNATSURLIsUsage(t *testing.T) {
	t.Setenv("NATS_URL", "")
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	err := realMain(context.Background(), log)
	if !errors.Is(err, errUsage) {
		t.Fatalf("realMain with empty NATS_URL returned %v, want errUsage", err)
	}
}

func TestRunMapsUsageErrorToExitUsage(t *testing.T) {
	t.Setenv("NATS_URL", "")
	if got := run(); got != exitUsage {
		t.Errorf("run() = %d, want %d", got, exitUsage)
	}
}

// A bus that is not there yet is waited for, not exited on (#5962): the
// operator renders the bridge from the first pass, before the provisioning Job
// has run, and a bridge that exited would crash-loop the agent pod. realMain
// keeps trying until its context ends, and an end there (SIGTERM on a pod
// deleted before the bus came up) is a clean stop, not an init failure.
func TestRealMainWaitsForAnUnreachableBusUntilItsContextEnds(t *testing.T) {
	t.Setenv("NATS_URL", unreachableNATSURL)
	t.Setenv("NATS_USER", "")
	t.Setenv(apiServerKeyEnv, "loopback-key")
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	ctx, cancel := context.WithTimeout(context.Background(), 1500*time.Millisecond)
	defer cancel()
	start := time.Now()
	err := realMain(ctx, log)
	if err != nil {
		t.Fatalf("realMain against %s returned %v, want a clean stop once its context ended", unreachableNATSURL, err)
	}
	if waited := time.Since(start); waited < time.Second {
		t.Fatalf("realMain gave up on the bus after %s; it must wait for it", waited)
	}
}

func TestExitCodeMapsEachResult(t *testing.T) {
	for _, tc := range []struct {
		err  error
		want int
	}{
		{nil, 0},
		{fmt.Errorf("bad env: %w", errUsage), exitUsage},
		{errors.New("anything else"), exitFailure},
	} {
		if got := exitCode(tc.err); got != tc.want {
			t.Errorf("exitCode(%v) = %d, want %d", tc.err, got, tc.want)
		}
	}
}

// The API executor needs the pod's key before the server honours the session
// headers. With no key the daemon refuses at start, before the bus is
// dialled, rather than once per task: named explicitly it is the library's
// refusal, and left unset it is the daemon's own, since the subprocess
// executor it used to fall back to is gone with the Hermes install the image
// no longer carries.
func TestRunAPIExecutorWithoutKey(t *testing.T) {
	t.Setenv("NATS_URL", unreachableNATSURL)
	t.Setenv("NATS_USER", "")
	t.Setenv(apiServerKeyEnv, "")
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	t.Setenv(executorEnv, "api")
	err := realMain(context.Background(), log)
	if err == nil || errors.Is(err, nats.ErrNoServers) || !strings.Contains(err.Error(), "APIKey") {
		t.Fatalf("realMain with %s=api and no %s returned %v, want the missing-key refusal before any dial", executorEnv, apiServerKeyEnv, err)
	}
	t.Setenv(executorEnv, "")
	if err := realMain(context.Background(), log); !errors.Is(err, errUsage) {
		t.Fatalf("realMain with %s unset and no %s returned %v, want errUsage before any dial", executorEnv, apiServerKeyEnv, err)
	}
}

// BRIDGE_EXECUTOR=cli is refused at start, with or without the key and
// before the bus is dialled: the image holds no Hermes for a child to run.
// The refusal is a usage exit, and it names the variable and what to set.
func TestRunRefusesTheCLIExecutor(t *testing.T) {
	t.Setenv("NATS_URL", unreachableNATSURL)
	t.Setenv("NATS_USER", "")
	t.Setenv(executorEnv, executorRetiredCLI)
	for _, key := range []string{"", "loopback-key"} {
		t.Setenv(apiServerKeyEnv, key)
		var logs bytes.Buffer
		err := realMain(context.Background(), slog.New(slog.NewJSONHandler(&logs, nil)))
		if !errors.Is(err, errUsage) {
			t.Fatalf("realMain with %s=cli (key %q) returned %v, want errUsage before any dial", executorEnv, key, err)
		}
		if got := exitCode(err); got != exitUsage {
			t.Errorf("exit code = %d, want %d", got, exitUsage)
		}
		for _, want := range []string{`"level":"ERROR"`, "BRIDGE_EXECUTOR=cli is no longer supported", "API_SERVER_KEY"} {
			if !strings.Contains(logs.String(), want) {
				t.Errorf("refusal log %q does not carry %q", logs.String(), want)
			}
		}
	}
}

func TestBridgeExecutorDefault(t *testing.T) {
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	for _, tc := range []struct {
		executor, key, want string
		refused             bool
	}{
		{executor: "", key: "loopback-key", want: "api"},
		{executor: "", key: "", refused: true},
		{executor: "", key: "  ", refused: true},
		{executor: "cli", key: "loopback-key", refused: true},
		{executor: "cli", key: "", refused: true},
		// Named with no key, and a name the library does not know, are
		// hermesbridge.New's to refuse.
		{executor: "api", key: "", want: "api"},
		{executor: "grpc", key: "loopback-key", want: "grpc"},
	} {
		t.Setenv(executorEnv, tc.executor)
		t.Setenv(apiServerKeyEnv, tc.key)
		got, err := bridgeExecutor(log)
		// The library's subprocess executor is test-only code: whatever the
		// environment says, the daemon never hands it to hermesbridge.New.
		if got == hermesbridge.ExecutorCLI {
			t.Errorf("bridgeExecutor(%s=%q, key=%q) selected the cli executor, which no shipped bridge may run", executorEnv, tc.executor, tc.key)
		}
		if tc.refused != errors.Is(err, errUsage) || got != tc.want {
			t.Errorf("bridgeExecutor(%s=%q, key=%q) = %q, %v; want %q, refused=%v", executorEnv, tc.executor, tc.key, got, err, tc.want, tc.refused)
		}
	}
}

func TestEnvOr(t *testing.T) {
	const key = "HERMES_BRIDGE_TEST_ENVOR"
	t.Setenv(key, "")
	if got := envOr(key, "fallback"); got != "fallback" {
		t.Errorf("envOr on empty = %q, want %q", got, "fallback")
	}
	t.Setenv(key, "set")
	if got := envOr(key, "fallback"); got != "set" {
		t.Errorf("envOr on set = %q, want %q", got, "set")
	}
}

func TestEnvInt(t *testing.T) {
	const key = "HERMES_BRIDGE_TEST_ENVINT"
	quiet := slog.New(slog.NewJSONHandler(io.Discard, nil))

	t.Setenv(key, "")
	if got := envInt(quiet, key, 7); got != 7 {
		t.Errorf("envInt on empty = %d, want 7", got)
	}
	t.Setenv(key, "42")
	if got := envInt(quiet, key, 7); got != 42 {
		t.Errorf("envInt on 42 = %d, want 42", got)
	}

	// A non-integer falls back to the default and says so once, naming the
	// key and the value it refused, so a typo in a manifest is visible.
	var buf bytes.Buffer
	loud := slog.New(slog.NewJSONHandler(&buf, nil))
	t.Setenv(key, "ten")
	if got := envInt(loud, key, 7); got != 7 {
		t.Errorf("envInt on non-integer = %d, want the default 7", got)
	}
	out := buf.String()
	if n := strings.Count(out, "\n"); n != 1 {
		t.Errorf("envInt on non-integer logged %d records, want 1:\n%s", n, out)
	}
	for _, want := range []string{`"level":"ERROR"`, `"key":"` + key + `"`, `"value":"ten"`, `"default":7`} {
		if !strings.Contains(out, want) {
			t.Errorf("envInt log record lacks %s:\n%s", want, out)
		}
	}
}

// The environment's "off" is the Config's empty string; anything else is an
// address, passed through for net.Listen to judge.
func TestActivityListenMapsOffToClosed(t *testing.T) {
	if got := activityListen(activityListenOff); got != "" {
		t.Errorf("activityListen(off) = %q, want empty", got)
	}
	if got := activityListen("127.0.0.1:9"); got != "127.0.0.1:9" {
		t.Errorf("activityListen(addr) = %q, want the address back", got)
	}
}

// In the environment 0 seconds is the heartbeat off; the Config's own zero is
// its default, so the daemon has to say off in the Config's word (negative).
func TestProgressIntervalMapsZeroToOff(t *testing.T) {
	quiet := slog.New(slog.NewJSONHandler(io.Discard, nil))
	if got := progressInterval(quiet, 0); got >= 0 {
		t.Errorf("progressInterval(0) = %v, want negative (off)", got)
	}
	if got := progressInterval(quiet, 30); got != 30*time.Second {
		t.Errorf("progressInterval(30) = %v, want 30s", got)
	}
}

// A count of seconds the duration cannot hold would wrap negative, which the
// Config reads as off; it is refused like a non-integer instead, loudly and
// with the default in its place. The largest count that fits is accepted
// quietly.
func TestProgressIntervalRefusesAnOverRangeValue(t *testing.T) {
	over := maxDurationSeconds + 1
	if int64(int(over)) != over {
		t.Skip("int cannot hold an over-range second count on this platform")
	}
	var buf bytes.Buffer
	loud := slog.New(slog.NewJSONHandler(&buf, nil))
	if got := progressInterval(loud, int(over)); got != time.Duration(defaultProgressIntervalSeconds)*time.Second {
		t.Errorf("progressInterval(over-range) = %v, want the default %ds", got, defaultProgressIntervalSeconds)
	}
	out := buf.String()
	if n := strings.Count(out, "\n"); n != 1 {
		t.Errorf("progressInterval on over-range logged %d records, want 1:\n%s", n, out)
	}
	for _, want := range []string{`"level":"ERROR"`, `"key":"BRIDGE_PROGRESS_INTERVAL_SECONDS"`, `"value":` + strconv.FormatInt(over, 10), `"default":` + strconv.Itoa(defaultProgressIntervalSeconds)} {
		if !strings.Contains(out, want) {
			t.Errorf("progressInterval log record lacks %s:\n%s", want, out)
		}
	}

	buf.Reset()
	if got := progressInterval(loud, int(maxDurationSeconds)); got != time.Duration(maxDurationSeconds)*time.Second || got <= 0 {
		t.Errorf("progressInterval(largest) = %v, want it accepted", got)
	}
	if buf.Len() != 0 {
		t.Errorf("the largest count that fits was logged about:\n%s", buf.String())
	}
}

// The capability switch, asserted against the Config this binary actually
// builds. The test this replaces asserted `(Config{}).CapabilityOptional ==
// false` -- the zero value of a Go bool, true by language definition for any
// implementation, including the `!= "true"` one that would turn a default
// install fail-open. configFromEnv exists so this can be an assertion about
// the binary instead of about the test's own struct literal.
func TestTheBridgeBinaryRequiresACapabilityUnlessExactlyFalse(t *testing.T) {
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
			t.Setenv("NATS_URL", unreachableNATSURL)
			t.Setenv(apiServerKeyEnv, "loopback-key") // the key the daemon requires (bridgeExecutor)
			t.Setenv("A2A_CAPABILITY_REQUIRED", tc.value)
			if !tc.set {
				if err := os.Unsetenv("A2A_CAPABILITY_REQUIRED"); err != nil {
					t.Fatalf("could not unset: %v", err)
				}
			}
			cfg, err := configFromEnv(slog.New(slog.NewJSONHandler(io.Discard, nil)))
			if err != nil {
				t.Fatalf("configFromEnv: %v", err)
			}
			if cfg.CapabilityOptional != tc.want {
				t.Errorf("CapabilityOptional = %v, want %v with A2A_CAPABILITY_REQUIRED=%q (set=%v)",
					cfg.CapabilityOptional, tc.want, tc.value, tc.set)
			}
		})
	}
}

// TestAMalformedAuthorityScopeIsABootFailure: A2A_AUTHORITY_SCOPE is the one
// rung of capabilityScope a human types, and the gateway fails boot on the
// same variable (validateCapabilityCeiling). Without this the bridge starts
// clean on `kubeagents-system` — the namespace with the `namespace/` kind
// left off, which is the mistake — and then refuses every `platform` task
// with "the resource is not a well-formed scope", with nothing at startup
// connecting the two.
//
// It is the usage exit, not the failure exit: the environment is wrong, which
// is the same class as a missing NATS_URL and not the same class as a bus
// that will not answer.
func TestAMalformedAuthorityScopeIsABootFailure(t *testing.T) {
	for _, tc := range []struct {
		scope   string
		wantErr bool
	}{
		{scope: "kubeagents-system", wantErr: true},
		{scope: "namespace/", wantErr: true},
		{scope: "namespace/a/task", wantErr: true},
		{scope: "namespace/kubeagents-system"},
		{scope: "namespace/kubeagents-system/task/t-1"},
		// Unset is not malformed: the POD_NAMESPACE rung below takes over.
		{scope: ""},
	} {
		t.Run(tc.scope, func(t *testing.T) {
			t.Setenv("NATS_URL", unreachableNATSURL)
			t.Setenv(apiServerKeyEnv, "loopback-key") // the key the daemon requires (bridgeExecutor)
			t.Setenv("A2A_AUTHORITY_SCOPE", tc.scope)
			t.Setenv("POD_NAMESPACE", "kubeagents-system")
			log := slog.New(slog.NewJSONHandler(io.Discard, nil))
			_, err := configFromEnv(log)
			if tc.wantErr {
				if !errors.Is(err, errUsage) {
					t.Fatalf("configFromEnv with A2A_AUTHORITY_SCOPE=%q returned %v, want errUsage", tc.scope, err)
				}
				return
			}
			if err != nil {
				t.Fatalf("configFromEnv with A2A_AUTHORITY_SCOPE=%q: %v", tc.scope, err)
			}
		})
	}
}

// And the usage exit reaches the process, so a rendered pod shows the
// operator a distinct code rather than the generic failure.
func TestAMalformedAuthorityScopeExitsUsage(t *testing.T) {
	t.Setenv("NATS_URL", unreachableNATSURL)
	t.Setenv("A2A_AUTHORITY_SCOPE", "kubeagents-system")
	if got := run(); got != exitUsage {
		t.Errorf("run() with a malformed A2A_AUTHORITY_SCOPE = %d, want %d", got, exitUsage)
	}
}

// TestAMalformedPodNamespaceIsABootFailure is the sibling of
// TestAMalformedAuthorityScopeIsABootFailure, on the rung that test holds
// well-formed in every row.
//
// POD_NAMESPACE is a default the operator renders, not a value it owns: a CR
// that sets the name deliberately wins. So it is as human-settable as
// A2A_AUTHORITY_SCOPE, and NamespaceScope does not check it -- it concatenates.
// A name with a separator in it makes a three-segment scope, and without this
// the bridge booted cleanly and refused every platform task with "the resource
// is not a well-formed scope", which is the precise failure the authority-scope
// check was added to prevent.
func TestAMalformedPodNamespaceIsABootFailure(t *testing.T) {
	for _, tc := range []struct {
		ns      string
		wantErr bool
	}{
		{ns: "team/x", wantErr: true},
		{ns: "a/b/c", wantErr: true},
		{ns: "kubeagents-system"},
		// A namespace that resolves to nothing is a different condition: the
		// bridge starts scopeless and says so, rather than failing usage.
		{ns: ""},
	} {
		name := tc.ns
		if name == "" {
			name = "(unset)"
		}
		t.Run(name, func(t *testing.T) {
			t.Setenv("NATS_URL", unreachableNATSURL)
			t.Setenv(apiServerKeyEnv, "loopback-key") // the key the daemon requires (bridgeExecutor)
			t.Setenv("A2A_AUTHORITY_SCOPE", "")
			t.Setenv("POD_NAMESPACE", tc.ns)
			log := slog.New(slog.NewJSONHandler(io.Discard, nil))
			_, err := configFromEnv(log)
			if tc.wantErr {
				if !errors.Is(err, errUsage) {
					t.Fatalf("configFromEnv with POD_NAMESPACE=%q returned %v, want errUsage "+
						"(it would otherwise boot and refuse every platform task)", tc.ns, err)
				}
				return
			}
			if errors.Is(err, errUsage) {
				t.Fatalf("configFromEnv with POD_NAMESPACE=%q returned errUsage, want a clean boot", tc.ns)
			}
		})
	}
}

// The card stop's request bound: unset is the default the Config applies,
// which defaultCardStopTimeoutSeconds must equal, and a count of seconds sets
// it.
func TestCardStopTimeoutFromTheEnvironment(t *testing.T) {
	if time.Duration(defaultCardStopTimeoutSeconds)*time.Second != hermesbridge.DefaultCardStopTimeout {
		t.Fatalf("defaultCardStopTimeoutSeconds = %d, want hermesbridge.DefaultCardStopTimeout (%s)",
			defaultCardStopTimeoutSeconds, hermesbridge.DefaultCardStopTimeout)
	}
	for _, tc := range []struct {
		value string
		want  time.Duration
	}{
		{"", hermesbridge.DefaultCardStopTimeout},
		{"90", 90 * time.Second},
		{"soon", hermesbridge.DefaultCardStopTimeout},
	} {
		t.Setenv("NATS_URL", unreachableNATSURL)
		// The key the daemon requires (bridgeExecutor); this test is about the timeout.
		t.Setenv(apiServerKeyEnv, "loopback-key")
		t.Setenv("BRIDGE_CARD_STOP_TIMEOUT_SECONDS", tc.value)
		cfg, err := configFromEnv(slog.New(slog.NewJSONHandler(io.Discard, nil)))
		if err != nil {
			t.Fatalf("configFromEnv: %v", err)
		}
		if cfg.CardStopTimeout != tc.want {
			t.Errorf("CardStopTimeout = %s with BRIDGE_CARD_STOP_TIMEOUT_SECONDS=%q, want %s", cfg.CardStopTimeout, tc.value, tc.want)
		}
	}
}

// The daemon turns the destinations table on: every bridge test sets the
// path on its own Config, so without this one a dropped line in configFromEnv
// leaves the incident route reading no table, with no log line and no red.
func TestTheDaemonReadsTheScheduleDestinationsTableAtTheOperatorsMount(t *testing.T) {
	t.Setenv("NATS_URL", unreachableNATSURL)
	// The key the daemon requires (bridgeExecutor); this test is about the table.
	t.Setenv(apiServerKeyEnv, "loopback-key")
	cfg, err := configFromEnv(slog.New(slog.NewJSONHandler(io.Discard, nil)))
	if err != nil {
		t.Fatalf("configFromEnv: %v", err)
	}
	if cfg.IncidentDestinationsFile != hermesbridge.DefaultIncidentDestinationsFile {
		t.Errorf("IncidentDestinationsFile = %q, want %q", cfg.IncidentDestinationsFile, hermesbridge.DefaultIncidentDestinationsFile)
	}
}

// The process applies the limit, not just the helper: realMain has to reach
// applyMemoryLimit before anything that can fail. An empty NATS_URL stops the
// run right after it with errUsage, and the runtime's limit and the startup
// line show whether the call happened. memlimit's own tests cover the
// derivation; this is the one test that reads the call from the main path.
func TestRealMainAppliesTheMemoryLimitBeforeReadingTheConfig(t *testing.T) {
	prev := debug.SetMemoryLimit(-1)
	t.Cleanup(func() { debug.SetMemoryLimit(prev) })
	t.Setenv("GOMEMLIMIT", "")
	t.Setenv(memoryLimitEnv, "2147483648")
	t.Setenv("NATS_URL", "")
	var logs bytes.Buffer
	log := slog.New(slog.NewJSONHandler(&logs, nil))

	if err := realMain(context.Background(), log); !errors.Is(err, errUsage) {
		t.Fatalf("realMain with empty NATS_URL returned %v, want errUsage", err)
	}
	if got := debug.SetMemoryLimit(-1); got != 1932735283 {
		t.Errorf("runtime soft limit after realMain = %d, want 1932735283, nine tenths of %s", got, memoryLimitEnv)
	}
	if !strings.Contains(logs.String(), "Go soft memory limit set from the container's memory limit") ||
		!strings.Contains(logs.String(), `"bytes":1932735283`) {
		t.Errorf("realMain logged %q, want the soft-limit line with the derived byte count", logs.String())
	}
}

// With GOMEMLIMIT set the runtime's own setting stands, and realMain says so
// rather than overriding it from the container variable.
func TestRealMainLeavesAnExplicitGoMemLimitAlone(t *testing.T) {
	prev := debug.SetMemoryLimit(-1)
	t.Cleanup(func() { debug.SetMemoryLimit(prev) })
	t.Setenv("GOMEMLIMIT", "3GiB")
	t.Setenv(memoryLimitEnv, "2147483648")
	t.Setenv("NATS_URL", "")
	var logs bytes.Buffer
	log := slog.New(slog.NewJSONHandler(&logs, nil))

	if err := realMain(context.Background(), log); !errors.Is(err, errUsage) {
		t.Fatalf("realMain with empty NATS_URL returned %v, want errUsage", err)
	}
	if got := debug.SetMemoryLimit(-1); got != prev {
		t.Errorf("runtime soft limit = %d with GOMEMLIMIT set, want it untouched at %d", got, prev)
	}
	if !strings.Contains(logs.String(), "Go soft memory limit not derived") || !strings.Contains(logs.String(), "GOMEMLIMIT=3GiB is set and takes precedence") {
		t.Errorf("realMain logged %q, want the not-derived line naming GOMEMLIMIT", logs.String())
	}
}
