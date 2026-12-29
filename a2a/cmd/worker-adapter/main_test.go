package main

import (
	"bytes"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
	workeradapter "github.com/gke-labs/kube-agents/a2a/worker-adapter"
)

// The bus credential must not reach the harness. The worker NATS user is
// shared across every session pod and its grants cover the whole task plane,
// while the harness is a model-directed subprocess with a file-reading tool
// and /proc/self/environ readable at its own UID. Assert the refusal — that
// the values are absent — rather than that the filter exists.
func TestHarnessEnvWithholdsTheBusCredential(t *testing.T) {
	t.Setenv("NATS_PASSWORD", "s3cret-worker-password")
	t.Setenv("NATS_USER", "worker")
	t.Setenv("NATS_URL", "nats://platform-agent-a2a-nats.kubeagents-system.svc:4222")
	t.Setenv("TASK_ID", "task-abc")

	env := harnessEnv()

	for _, kv := range env {
		key, value, _ := strings.Cut(kv, "=")
		for _, withheld := range busCredentialEnv {
			if key == withheld {
				t.Errorf("%s reached the harness environment", key)
			}
		}
		if strings.Contains(value, "s3cret-worker-password") {
			t.Errorf("the bus password reached the harness as %s", key)
		}
	}

	// The filter is not a blanket drop: everything else the pod was given
	// still has to arrive, or the harness loses its task identity.
	var sawTask bool
	for _, kv := range env {
		if kv == "TASK_ID=task-abc" {
			sawTask = true
		}
	}
	if !sawTask {
		t.Error("TASK_ID did not survive the filter")
	}
}

// originSeq is the join between the two halves the origin-sequence fix already
// pins: the spawner renders lib.EnvOriginSeq (spawn_test.go) and the adapter
// honours Config.OriginSeq / Config.OriginSeqStated (adapter_origin_cap_test.go,
// session_adapter_test.go), but both of those set the Config fields directly.
// Nothing read the pod env into them. A regression that returned (0, true) for a
// valid sequence, or (n, false), would leave both suites green while every
// gateway-spawned worker fell back to the scan this fix exists to stop — the
// scan that hands back the oldest surviving steer and executes it as the
// request.
//
// The two return values answer different questions and the test keeps them
// apart: the uint64 is the sequence, the bool is only "did the spawner say
// anything at all". Everything except an unset variable is a spawner that spoke,
// including the ones that spoke uselessly.
func TestOriginSeqReadsThePodEnv(t *testing.T) {
	for _, tc := range []struct {
		name       string
		raw        string // "" with unset=true means the variable is absent
		unset      bool
		wantSeq    uint64
		wantStated bool
		wantWarn   bool
	}{
		{
			// The by-hand and dispatcher-spawned shapes, and any pod from a
			// spawner older than the variable. Not stated, so the adapter
			// falls back to the scan.
			name:       "absent is nobody told me",
			unset:      true,
			wantSeq:    0,
			wantStated: false,
		},
		{
			// A current spawner whose own publish returned no usable
			// sequence. Stated, so the adapter can tell it from an old
			// spawner, and no warning: this is the sentinel working.
			name:       "the unknown sentinel is stated, not a fault",
			raw:        lib.OriginSeqUnknown,
			wantSeq:    0,
			wantStated: true,
		},
		{
			name:       "a real sequence",
			raw:        "42",
			wantSeq:    42,
			wantStated: true,
		},
		{
			// uint64's ceiling, to prove the parse is not an int.
			name:       "the largest sequence uint64 holds",
			raw:        "18446744073709551615",
			wantSeq:    18446744073709551615,
			wantStated: true,
		},
		{
			// Unparseable is the sentinel rather than a boot failure: the
			// worst it costs is the scan an older spawner already gets,
			// whereas refusing to start turns a typo into a dead session.
			name:       "junk warns and degrades to the sentinel",
			raw:        "not-a-number",
			wantSeq:    0,
			wantStated: true,
			wantWarn:   true,
		},
		{
			// JetStream sequences start at 1, so a zero is a spawner that
			// read an empty PubAck, not a message at the head.
			name:       "zero warns and degrades to the sentinel",
			raw:        "0",
			wantSeq:    0,
			wantStated: true,
			wantWarn:   true,
		},
		{
			// ParseUint rejects the sign rather than wrapping it.
			name:       "negative warns and degrades to the sentinel",
			raw:        "-1",
			wantSeq:    0,
			wantStated: true,
			wantWarn:   true,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(lib.EnvOriginSeq, tc.raw)
			if tc.unset {
				_ = os.Unsetenv(lib.EnvOriginSeq)
			}

			var logged bytes.Buffer
			log := slog.New(slog.NewJSONHandler(&logged, &slog.HandlerOptions{Level: slog.LevelWarn}))

			seq, stated := originSeq(log)

			if seq != tc.wantSeq {
				t.Errorf("sequence = %d, want %d for %s=%q", seq, tc.wantSeq, lib.EnvOriginSeq, tc.raw)
			}
			if stated != tc.wantStated {
				// Naming which way it is wrong, because the two
				// directions have opposite consequences: a false
				// negative sends a worker that was told the answer
				// back to the scan, a false positive makes a worker
				// that was told nothing act as if it were told 0.
				if tc.wantStated {
					t.Errorf("stated = false for %s=%q; the spawner did set the variable, so the adapter must not fall back to the scan", lib.EnvOriginSeq, tc.raw)
				} else {
					t.Errorf("stated = true with %s unset; nothing told this pod a sequence, so it has to take the scan", lib.EnvOriginSeq)
				}
			}

			warned := strings.Contains(logged.String(), "ignoring unusable origin sequence")
			if warned != tc.wantWarn {
				if tc.wantWarn {
					t.Errorf("no warning logged for %s=%q; an unusable value silently costs the worker its origin sequence, and the log line is the only place that says so. log: %q", lib.EnvOriginSeq, tc.raw, logged.String())
				} else {
					t.Errorf("warned on %s=%q, which is a usable value: %q", lib.EnvOriginSeq, tc.raw, logged.String())
				}
			}
			// The warning has to carry the value that caused it, or it
			// names no fault an operator can act on.
			if tc.wantWarn && !strings.Contains(logged.String(), tc.raw) {
				t.Errorf("warning does not quote the offending %s=%q: %q", lib.EnvOriginSeq, tc.raw, logged.String())
			}
		})
	}
}

// The capability switch, asserted against the Config this binary actually
// builds. Its sibling in a2a/worker-adapter read the field off a Config the
// test itself constructed and never set, so it asserted the zero value of a
// Go bool and would have passed against the `!= "true"` spelling that turns
// an unset variable fail-open. configFromEnv exists so this reaches the real
// mapping.
func TestTheWorkerBinaryRequiresACapabilityUnlessExactlyFalse(t *testing.T) {
	keepActiveHarness(t)
	useTestHarness(t)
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
			t.Setenv("TASK_ID", "task-env-contract")
			t.Setenv("PROFILE", "chat")
			t.Setenv("NATS_URL", "nats://127.0.0.1:1")
			t.Setenv("A2A_CAPABILITY_REQUIRED", tc.value)
			if !tc.set {
				if err := os.Unsetenv("A2A_CAPABILITY_REQUIRED"); err != nil {
					t.Fatalf("could not unset: %v", err)
				}
			}
			cfg, ok := configFromEnv(slog.New(slog.NewJSONHandler(io.Discard, nil)))
			if !ok {
				t.Fatal("configFromEnv rejected an environment that has the required trio")
			}
			if cfg.CapabilityOptional != tc.want {
				t.Errorf("CapabilityOptional = %v, want %v with A2A_CAPABILITY_REQUIRED=%q (set=%v)",
					cfg.CapabilityOptional, tc.want, tc.value, tc.set)
			}
		})
	}
}

// TestAMalformedAuthorityScopeRefusesToStart: the session executor's
// A2A_AUTHORITY_SCOPE arrives resolved from the gateway's spawner, so a bad
// one should not reach a rendered pod. The check is here anyway because the
// bridge's sibling of this variable IS hand-typed and validates at boot, and
// the two executors sharing a security parser but not a validation is how the
// pair drifts. Unset stays legitimate.
func TestAMalformedAuthorityScopeRefusesToStart(t *testing.T) {
	keepActiveHarness(t)
	useTestHarness(t)
	for _, tc := range []struct {
		scope  string
		wantOK bool
	}{
		{scope: "kubeagents-system"},
		{scope: "namespace/"},
		{scope: "namespace/a/task"},
		{scope: "namespace/kubeagents-system", wantOK: true},
		{scope: "namespace/kubeagents-system/task/t-1", wantOK: true},
		{scope: "", wantOK: true},
	} {
		t.Run(tc.scope, func(t *testing.T) {
			t.Setenv("TASK_ID", "task-scope-contract")
			t.Setenv("PROFILE", "chat")
			t.Setenv("NATS_URL", "nats://127.0.0.1:1")
			t.Setenv("A2A_AUTHORITY_SCOPE", tc.scope)
			cfg, ok := configFromEnv(slog.New(slog.NewJSONHandler(io.Discard, nil)))
			if ok != tc.wantOK {
				t.Fatalf("configFromEnv with A2A_AUTHORITY_SCOPE=%q ok = %v, want %v", tc.scope, ok, tc.wantOK)
			}
			if ok && string(cfg.Scope) != tc.scope {
				t.Errorf("configFromEnv scope = %q, want %q", cfg.Scope, tc.scope)
			}
		})
	}
}

// TestAMalformedPodNamespaceRefusesToStart is the sibling of the bridge's
// TestAMalformedPodNamespaceIsABootFailure, and it exists because the bridge
// got that check one review round before this binary did. The comment here
// used to waive it on the grounds that "NamespaceScope never produces a
// malformed pair", which is false: NamespaceScope is "namespace/" + ns with
// no check on ns.
//
// Both separator parities are rows, because they fail differently and only
// one of them is loud. "team/x" builds a three-segment scope that
// Scope.Validate refuses, so the adapter boots and refuses every submission
// with "the resource is not a well-formed scope". "a/b/c" builds a
// four-segment scope that Scope.Validate ACCEPTS, as namespace=a plus a
// second pair b/c — the adapter runs, submissions are checked, and the
// ceiling is simply not the one anyone chose. A check written against the
// scope rather than the namespace would pass this test's first row and fail
// its second.
//
// The scope is left unset on every row: with it set, adapter.go never calls
// NamespaceScope and the namespace reaches nothing that parses it. That is
// also why the shipped install does not hit this — the spawner always writes
// A2A_AUTHORITY_SCOPE — and why the rows below describe a hand-run harness
// or a Deployment the operator did not render.
func TestAMalformedPodNamespaceRefusesToStart(t *testing.T) {
	keepActiveHarness(t)
	useTestHarness(t)
	for _, tc := range []struct {
		namespace string
		wantOK    bool
	}{
		{namespace: "team/x"},
		{namespace: "a/b/c"},
		{namespace: "/"},
		{namespace: "kubeagents-system", wantOK: true},
		{namespace: "", wantOK: true},
	} {
		t.Run(tc.namespace, func(t *testing.T) {
			t.Setenv("TASK_ID", "task-namespace-contract")
			t.Setenv("PROFILE", "chat")
			t.Setenv("NATS_URL", "nats://127.0.0.1:1")
			t.Setenv("A2A_AUTHORITY_SCOPE", "")
			t.Setenv("POD_NAMESPACE", tc.namespace)
			cfg, ok := configFromEnv(slog.New(slog.NewJSONHandler(io.Discard, nil)))
			if ok != tc.wantOK {
				t.Fatalf("configFromEnv with POD_NAMESPACE=%q ok = %v, want %v", tc.namespace, ok, tc.wantOK)
			}
			if ok && cfg.Namespace != tc.namespace {
				t.Errorf("configFromEnv namespace = %q, want %q", cfg.Namespace, tc.namespace)
			}
		})
	}
}

// TestEveryHarnessArgvKeepsOnDiskConfigOut: both argvs a pod holds -- the
// one with the delegate tool (a human turn, first or follow-up) and the one
// without (a wake) -- are the core-agent harness's fixed flags and nothing
// that names on-disk configuration, with and without the cluster view and
// under A2A_DELEGATE_TOOL=off. In a reused pod the cwd and HOME have hosted
// an earlier turn's harness; core-agent takes its persona from --persona-dir
// and its MCP servers and grant from the stdin envelope, so an argv that
// stays this shape leaves nothing an earlier turn wrote for it to load.
func TestEveryHarnessArgvKeepsOnDiskConfigOut(t *testing.T) {
	keepActiveHarness(t)
	activeHarness = coreAgentBuilder{}
	for _, key := range []string{"A2A_ALLOWED_TOOLS", "A2A_HARNESS_CMD", "A2A_HARNESS_EXTRA_ARGS", "A2A_HARNESS_PATH", "A2A_DELEGATE_TOOL", lib.EnvClusterView, lib.EnvProfileWorker} {
		t.Setenv(key, "")
	}
	check := func(name string, argv []string) {
		t.Helper()
		// argv[2] is the model, whatever the pod names.
		if len(argv) != 6 || argv[0] != coreAgentHarnessPath || argv[1] != "--model" ||
			!slices.Equal(argv[3:], []string{"--persona-dir", coreAgentSessionPersonaDir, "--persona-required"}) {
			t.Errorf("%s: argv = %q, want %s --model <model> --persona-dir %s --persona-required", name, argv, coreAgentHarnessPath, coreAgentSessionPersonaDir)
		}
	}
	for _, view := range []string{"", "true"} {
		t.Setenv(lib.EnvClusterView, view)
		check("view="+view+" with the tool", harnessCommand())
		check("view="+view+" a wake", harnessCommandWithoutDelegate())
	}
	t.Setenv(lib.EnvClusterView, "")
	t.Setenv("A2A_DELEGATE_TOOL", "off")
	check("A2A_DELEGATE_TOOL=off", harnessCommand())
}

// TestTheHarnessArgvOverridesStillApply: A2A_HARNESS_PATH names the binary,
// A2A_HARNESS_EXTRA_ARGS appends to the core-agent argv, and A2A_HARNESS_CMD
// replaces it whole, on a session pod and a profile worker alike.
func TestTheHarnessArgvOverridesStillApply(t *testing.T) {
	keepActiveHarness(t)
	activeHarness = coreAgentBuilder{}
	t.Setenv("A2A_MODEL", "m")
	for _, role := range []string{"", "true"} {
		t.Setenv(lib.EnvProfileWorker, role)
		dir := coreAgentPersonaDir(os.Getenv)
		t.Setenv("A2A_HARNESS_CMD", "")
		t.Setenv("A2A_HARNESS_PATH", "/opt/h")
		t.Setenv("A2A_HARNESS_EXTRA_ARGS", "--a --b")
		want := []string{"/opt/h", "--model", "m", "--persona-dir", dir, "--persona-required", "--a", "--b"}
		for name, got := range map[string][]string{"session": harnessCommand(), "profile": profileHarnessCommand()} {
			if !slices.Equal(got, want) {
				t.Errorf("role %q %s: argv %q, want %q", role, name, got, want)
			}
		}
		t.Setenv("A2A_HARNESS_CMD", "stub one two")
		if got := harnessCommand(); !slices.Equal(got, []string{"stub", "one", "two"}) {
			t.Errorf("role %q: A2A_HARNESS_CMD argv %q, want it whole", role, got)
		}
	}
}

// TestACoreAgentPodHasNoUserSettingsToRemove: core-agent reads no settings
// file, so a reused pod has none to remove before a turn, whatever HOME or
// a stale Claude Code variable says.
func TestACoreAgentPodHasNoUserSettingsToRemove(t *testing.T) {
	keepActiveHarness(t)
	activeHarness = coreAgentBuilder{}
	t.Setenv("CLAUDE_CONFIG_DIR", "/home/node/.claude")
	t.Setenv("HOME", "/home/x")
	if got := harnessUserSettings(); got != "" {
		t.Errorf("harnessUserSettings() = %q, want none", got)
	}
}

// A profile worker whose profile doesn't delegate binds no delegate socket:
// its harness argv is the persona's, which carries no delegate MCP server, so
// a listener would serve a tool the harness is never told of.
func TestAProfileWorkerBindsNoDelegateSocket(t *testing.T) {
	keepActiveHarness(t)
	useTestHarness(t)
	t.Setenv("TASK_ID", "task-profile")
	t.Setenv("PROFILE", "chat")
	t.Setenv("NATS_URL", "nats://127.0.0.1:1")
	t.Setenv("A2A_CAPABILITY_REQUIRED", "false")
	cfg, ok := configFromEnv(slog.New(slog.NewJSONHandler(io.Discard, nil)))
	if !ok {
		t.Fatal("configFromEnv rejected the environment")
	}
	if cfg.DelegateSocket == "" {
		t.Fatal("the session config binds no delegate socket to begin with; the check below would pass on nothing")
	}
	got := profileModeConfig(cfg)
	if got.DelegateSocket != "" {
		t.Errorf("profile mode keeps the delegate socket %q", got.DelegateSocket)
	}
	if !reflect.DeepEqual(got.HarnessCommand, profileHarnessCommand()) || got.HarnessCommandNoDelegate != nil {
		t.Errorf("profile mode argv = %q / %q, want the persona's base argv and no no-delegate variant", got.HarnessCommand, got.HarnessCommandNoDelegate)
	}
}

// A profile that delegates keeps the socket, but only with both switches: the
// operator's opt-in and the tool's own switch not off. An operator that
// predates the opt-in turns the tool off on every profile pod, and a pod with
// the opt-in alone (the tool switched off by hand) gets no tool either.
func TestAProfileWorkerKeepsTheDelegateSocketOnlyWhenItsProfileDelegates(t *testing.T) {
	keepActiveHarness(t)
	for _, tc := range []struct {
		name, delegates, tool string
		want                  bool
	}{
		{"opted in", "true", "", true},
		{"no opt-in", "", "", false},
		{"opt-in but the tool off", "true", "off", false},
		{"no opt-in, the tool off (an older operator)", "", "off", false},
		{"opt-in not literal true", "yes", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("TASK_ID", "task-profile")
			t.Setenv("PROFILE", "chat")
			t.Setenv("NATS_URL", "nats://127.0.0.1:1")
			t.Setenv("A2A_CAPABILITY_REQUIRED", "false")
			t.Setenv(lib.EnvProfileDelegates, tc.delegates)
			t.Setenv(lib.EnvDelegateTool, tc.tool)
			cfg, ok := configFromEnv(slog.New(slog.NewJSONHandler(io.Discard, nil)))
			if !ok {
				t.Fatal("configFromEnv rejected the environment")
			}
			got := profileModeConfig(cfg)
			if (got.DelegateSocket != "") != tc.want {
				t.Fatalf("delegate socket = %q, want one: %v", got.DelegateSocket, tc.want)
			}
			if !reflect.DeepEqual(got.HarnessCommand, profileHarnessCommand()) || got.HarnessCommandNoDelegate != nil {
				t.Errorf("profile mode argv = %q / %q", got.HarnessCommand, got.HarnessCommandNoDelegate)
			}
		})
	}
}

// The reset paths come from the operator, and the worker empties only
// absolute paths it was given: never a relative one (the worker's own
// directory) or the root.
func TestResetPathsTakeOnlyAbsoluteDirectories(t *testing.T) {
	got := resetPaths("/scratch::relative:/:/home/node/:/tmp")
	want := []string{"/scratch", "/home/node", "/tmp"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("resetPaths = %q, want %q", got, want)
	}
	if got := resetPaths(""); len(got) != 0 {
		t.Errorf("resetPaths(\"\") = %q, want none", got)
	}
}

// The servers that are off come from the operator as one comma-separated
// entry; an empty entry names no server.
func TestTheServersOffAreTheNamesOfTheOperatorsEntry(t *testing.T) {
	got := mcpServersOff("datadog, ,other,")
	want := []string{"datadog", "other"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("mcpServersOff = %q, want %q", got, want)
	}
	if got := mcpServersOff(""); len(got) != 0 {
		t.Errorf("mcpServersOff(\"\") = %q, want none", got)
	}
	// run builds the profile worker's configuration in place, so no test
	// calls it; its source must give the worker the operator's entry.
	src, err := os.ReadFile("main.go")
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(src), "MCPServersOff: mcpServersOff(os.Getenv(lib.EnvProfileMCPServersOff)),") {
		t.Error("run does not give the profile worker lib.EnvProfileMCPServersOff")
	}
}

// TestSessionWriteRefusalDir: only a session pod with the cluster view keeps a
// per-turn write-refusal record, under its workdir.
func TestSessionWriteRefusalDir(t *testing.T) {
	for _, tc := range []struct {
		name, session, clusterView, want string
	}{
		{"session with the cluster view", "chat-a", "true", "/scratch/.kube-agents"},
		{"session without the cluster view", "chat-a", "", ""},
		{"cluster view spelled otherwise", "chat-a", "TRUE", ""},
		{"no session (a profile pod)", "", "true", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(lib.EnvClusterView, tc.clusterView)
			if got := sessionWriteRefusalDir(tc.session, "/scratch"); got != tc.want {
				t.Fatalf("sessionWriteRefusalDir(%q) = %q, want %q", tc.session, got, tc.want)
			}
		})
	}
}

// TestSessionTurnCredentialFile: only a session pod writes a per-turn
// credential, at the absolute path the gateway names; a profile pod's worker
// keeps its own task token there.
func TestSessionTurnCredentialFile(t *testing.T) {
	const path = "/var/run/kube-agents/turn-credential/token"
	for _, tc := range []struct {
		name, session, profileWorker, file, want string
	}{
		{"session with the file", "chat-a", "", path, path},
		{"session without the file", "chat-a", "", "", ""},
		{"a relative path", "chat-a", "", "token", ""},
		{"an unclean path", "chat-a", "", "/var/run/../token", ""},
		{"no session (a profile pod)", "", "", path, ""},
		{"a profile worker", "chat-a", "true", path, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			env := map[string]string{
				lib.EnvProfileWorker:                         tc.profileWorker,
				workeradapter.EnvCredentialProxySessionToken: tc.file,
			}
			if got := sessionTurnCredentialFile(tc.session, func(k string) string { return env[k] }); got != tc.want {
				t.Fatalf("sessionTurnCredentialFile = %q, want %q", got, tc.want)
			}
		})
	}
	if got := profileModeConfig(workeradapter.Config{TurnCredentialFile: path}).TurnCredentialFile; got != "" {
		t.Errorf("profileModeConfig kept the turn credential file %q", got)
	}
}

// On a core-agent worker the session check reads the rendered persona the
// harness reads, never Claude Code's config directory, whatever the Claude
// variables say, and it checks only the names a rendering holds.
func TestACoreAgentWorkerChecksItsOwnPersonaTree(t *testing.T) {
	prev := activeHarness
	t.Cleanup(func() { activeHarness = prev })
	activeHarness = coreAgentBuilder{}
	t.Setenv("CLAUDE_CONFIG_DIR", "/cfg")
	t.Setenv("HOME", "/home/u")
	t.Setenv(lib.EnvProfileWorker, "")
	if got := harnessConfigDir(); got != coreAgentSessionPersonaDir {
		t.Errorf("harnessConfigDir() on a session pod = %q, want %q", got, coreAgentSessionPersonaDir)
	}
	t.Setenv(lib.EnvProfileWorker, "true")
	if got := harnessConfigDir(); got != coreAgentProfilePersonaDir {
		t.Errorf("harnessConfigDir() on a profile pod = %q, want %q", got, coreAgentProfilePersonaDir)
	}
	for rel, want := range map[string]bool{
		"instructions.md": true, "skills/triage/SKILL.md": true,
		"CLAUDE.md": false, "GEMINI.md": false, "hooks.json": false,
	} {
		if got := activeHarness.personaCovers(rel); got != want {
			t.Errorf("personaCovers(%q) = %v, want %v", rel, got, want)
		}
	}
}

// The session check takes its scope from the active harness: a core-agent
// rendering with a manifest over instructions.md passes, where a harness
// whose scope covers no persona file (agy) refuses instructions.md as
// outside the files it covers.
func TestTheSessionCheckUsesTheActiveHarnessScope(t *testing.T) {
	files := map[string][]byte{"instructions.md": []byte("persona\n")}
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "instructions.md"), files["instructions.md"], 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, persona.IntegrityManifestFile), persona.FormatIntegrityManifest(files), 0o644); err != nil {
		t.Fatal(err)
	}
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	if err := checkSessionPersona(coreAgentBuilder{}, dir, log); err != nil {
		t.Errorf("core-agent's scope: %v", err)
	}
	if err := checkSessionPersona(agyBuilder{}, dir, log); err == nil {
		t.Error("agy's scope passed a manifest naming instructions.md")
	}
}

// A warm session pod's env: no TASK_ID, warm and reuse on, the idle bound in
// seconds, and the pod's ready file. Without the warm switch an empty TASK_ID
// still refuses to start. The readiness subcommand answers from the file.
func TestAWarmSessionPodStartsWithNoTaskID(t *testing.T) {
	keepActiveHarness(t)
	quiet := slog.New(slog.NewJSONHandler(io.Discard, nil))
	t.Setenv("TASK_ID", "")
	t.Setenv("PROFILE", "chat")
	t.Setenv("NATS_URL", "nats://127.0.0.1:1")
	t.Setenv(lib.EnvSessionReuse, "true")
	t.Setenv(lib.EnvSessionWarm, "")
	if _, ok := configFromEnv(quiet); ok {
		t.Fatal("an empty TASK_ID started without the warm switch")
	}
	t.Setenv(lib.EnvSessionWarm, "true")
	t.Setenv(lib.EnvSessionWarmIdleSeconds, "1800")
	cfg, ok := configFromEnv(quiet)
	if !ok {
		t.Fatal("a warm pod's environment was refused")
	}
	if !cfg.Warm || !cfg.SessionReuse || cfg.WarmIdle != 30*time.Minute || cfg.WarmStatusAddr != warmStatusHostPort() {
		t.Errorf("warm config = Warm %v SessionReuse %v WarmIdle %v WarmStatusAddr %q", cfg.Warm, cfg.SessionReuse, cfg.WarmIdle, cfg.WarmStatusAddr)
	}
	if !strings.HasPrefix(cfg.WarmStatusAddr, warmStatusHost+":") {
		t.Errorf("the warm status endpoint binds %q, not the loopback interface alone", cfg.WarmStatusAddr)
	}
	// The probe waits out the adapter's start rather than failing during it,
	// so a routine warm pod start records no Unhealthy Event, and fails only
	// when nothing ever answers.
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	url := "http://" + ln.Addr().String() + lib.SessionWarmReadyPath
	if warmReady(url, 0) == 0 {
		t.Error("the readiness probe passed with nothing answering")
	}
	go func() {
		time.Sleep(300 * time.Millisecond)
		_ = http.Serve(ln, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) }))
	}()
	if warmReady(url, 10*time.Second) != 0 {
		t.Error("the readiness probe failed while the endpoint was on its way")
	}
}

// A session pod with a turn credential places its active-skill file beside
// TurnCredentialFile (on the task-token tmpfs off /scratch; tool children share
// the pod UID and inherit CREDENTIAL_PROXY_ACTIVE_SKILL_FILE, so spoofing is
// possible and harmless because attribution is metrics-only). Without
// TurnCredentialFile no file is configured, and profileModeConfig clears it so
// profile workers bind beside TaskTokenFile.
func TestSessionActiveSkillFileFollowsTurnCredential(t *testing.T) {
	if got := sessionActiveSkillFile(""); got != "" {
		t.Fatalf("empty TurnCredentialFile gave %q, want empty", got)
	}
	got := sessionActiveSkillFile("/var/run/kube-agents/task-token/session-token")
	want := "/var/run/kube-agents/task-token/" + workeradapter.ActiveSkillFileName
	if got != want {
		t.Fatalf("sessionActiveSkillFile = %q, want %q", got, want)
	}
	cfg := profileModeConfig(workeradapter.Config{
		TurnCredentialFile: "/var/run/kube-agents/task-token/session-token",
		ActiveSkillFile:    want,
	})
	if cfg.ActiveSkillFile != "" {
		t.Fatalf("profileModeConfig left ActiveSkillFile = %q, want empty", cfg.ActiveSkillFile)
	}
}

func TestRemoteToolsEnabledOnlyOnCoreAgentSessionPods(t *testing.T) {
	keepActiveHarness(t)
	quiet := slog.New(slog.NewJSONHandler(io.Discard, nil))
	for _, tc := range []struct {
		name string
		env  map[string]string
		want bool
	}{
		{"core-agent session", map[string]string{lib.EnvHarness: string(persona.CoreAgent)}, true},
		{"profile executor", map[string]string{lib.EnvHarness: string(persona.CoreAgent), lib.EnvProfileExecutor: "true"}, false},
		{"profile worker", map[string]string{lib.EnvHarness: string(persona.CoreAgent), lib.EnvProfileWorker: "true"}, false},
		{"agy session", map[string]string{lib.EnvHarness: string(persona.Antigravity), lib.EnvHarnessUnisolated: lib.HarnessUnisolatedAllow, "A2A_HARNESS_PATH": "/bin/agy"}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("TASK_ID", "task-rt")
			t.Setenv("PROFILE", "chat")
			t.Setenv("NATS_URL", "nats://127.0.0.1:1")
			for _, k := range []string{lib.EnvHarness, lib.EnvProfileWorker, lib.EnvProfileExecutor, lib.EnvHarnessUnisolated, "A2A_HARNESS_PATH"} {
				t.Setenv(k, tc.env[k])
			}
			cfg, ok := configFromEnv(quiet)
			if !ok || cfg.RemoteToolsEnabled != tc.want {
				t.Fatalf("ok=%v RemoteToolsEnabled=%v, want %v", ok, cfg.RemoteToolsEnabled, tc.want)
			}
		})
	}
	pm := profileModeConfig(workeradapter.Config{RemoteToolsEnabled: true, RemoteToolsSocket: "/tmp/x.sock"})
	if pm.RemoteToolsEnabled || pm.RemoteToolsSocket != "" {
		t.Fatalf("profileModeConfig kept remote tools: enabled=%v sock=%q", pm.RemoteToolsEnabled, pm.RemoteToolsSocket)
	}
}
