package main

import (
	"bytes"
	"encoding/json"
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

// With no model auth configured the harness is pointed at the install's
// LiteLLM, which is the one destination the session fence permits besides the
// bus and DNS.
func TestHarnessEnvDefaultsToTheInstallLiteLLM(t *testing.T) {
	for _, key := range []string{"ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_API_KEY"} {
		t.Setenv(key, "")
		_ = os.Unsetenv(key)
	}

	var base string
	for _, kv := range harnessEnv() {
		if key, value, _ := strings.Cut(kv, "="); key == "ANTHROPIC_BASE_URL" {
			base = value
		}
	}
	if base != "http://inference-gateway" {
		t.Errorf("ANTHROPIC_BASE_URL = %q, want the in-namespace inference gateway", base)
	}
}

// An AgentProfile worker pod sets ANTHROPIC_BASE_URL (the full gateway name)
// and no ANTHROPIC_API_KEY: a literal key in a pod spec is a finding of the
// AI workload audit. The adapter must then add the placeholder key to the
// child env, and keep the base URL that the pod sets. With Vertex or a bearer
// token, the adapter must not add the key.
func TestHarnessEnvAddsThePlaceholderKeyWhenThePodSetsNone(t *testing.T) {
	const podBaseURL = "http://inference-gateway.kubeagents-system.svc.cluster.local"
	lookup := func(env []string) map[string][]string {
		got := map[string][]string{}
		for _, kv := range env {
			key, value, _ := strings.Cut(kv, "=")
			got[key] = append(got[key], value)
		}
		return got
	}
	for name, tc := range map[string]struct {
		set     map[string]string
		wantKey []string
	}{
		"nothing set":            {set: map[string]string{}, wantKey: []string{"a2a-playground"}},
		"base URL set, no key":   {set: map[string]string{"ANTHROPIC_BASE_URL": podBaseURL}, wantKey: []string{"a2a-playground"}},
		"key set":                {set: map[string]string{"ANTHROPIC_BASE_URL": podBaseURL, "ANTHROPIC_API_KEY": "from-a-secret"}, wantKey: []string{"from-a-secret"}},
		"vertex":                 {set: map[string]string{"CLAUDE_CODE_USE_VERTEX": "1"}, wantKey: nil},
		"bearer token, base URL": {set: map[string]string{"ANTHROPIC_BASE_URL": podBaseURL, "ANTHROPIC_AUTH_TOKEN": "t"}, wantKey: nil},
	} {
		t.Run(name, func(t *testing.T) {
			for _, key := range []string{"ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"} {
				t.Setenv(key, "")
				_ = os.Unsetenv(key)
			}
			for k, v := range tc.set {
				t.Setenv(k, v)
			}
			got := lookup(harnessEnv())
			if !reflect.DeepEqual(got["ANTHROPIC_API_KEY"], tc.wantKey) {
				t.Errorf("ANTHROPIC_API_KEY in the child env = %q, want %q", got["ANTHROPIC_API_KEY"], tc.wantKey)
			}
			if base, ok := tc.set["ANTHROPIC_BASE_URL"]; ok && !reflect.DeepEqual(got["ANTHROPIC_BASE_URL"], []string{base}) {
				t.Errorf("ANTHROPIC_BASE_URL in the child env = %q, want only the pod's %q", got["ANTHROPIC_BASE_URL"], base)
			}
		})
	}
}

// The default tool surface and the session fence have to agree: a tool that
// needs egress the policy denies does not fail, it hangs until the connect
// timeout, spending the task deadline on a black hole.
func TestDefaultToolSurfaceNeedsNoEgressTheFenceDenies(t *testing.T) {
	t.Setenv("A2A_ALLOWED_TOOLS", "")
	_ = os.Unsetenv("A2A_ALLOWED_TOOLS")
	t.Setenv("A2A_HARNESS_CMD", "")
	_ = os.Unsetenv("A2A_HARNESS_CMD")

	argv := harnessCommand()
	var allowed string
	for i, arg := range argv {
		if arg == "--allowedTools" && i+1 < len(argv) {
			allowed = argv[i+1]
		}
	}
	if allowed == "" {
		t.Fatalf("no --allowedTools in argv: %v", argv)
	}
	for _, networked := range []string{"WebFetch", "WebSearch", "Bash"} {
		if strings.Contains(allowed, networked) {
			t.Errorf("%s is in the default tool surface; the session fence permits only DNS, the bus and LiteLLM", networked)
		}
	}
}

// TestClusterViewAllowsBashAndSaysInspectOnly: A2A_CLUSTER_VIEW=true is the
// spawner telling the adapter the pod has the broker's read-only wrappers;
// Bash joins the surface and the system prompt says what the fence is.
func TestClusterViewAllowsBashAndSaysInspectOnly(t *testing.T) {
	for _, key := range []string{"A2A_ALLOWED_TOOLS", "A2A_HARNESS_CMD", "A2A_HARNESS_EXTRA_ARGS", "A2A_DELEGATE_TOOL", lib.EnvProfileExecutor} {
		t.Setenv(key, "")
		_ = os.Unsetenv(key)
	}
	flags := func(argv []string) (allowed, disallowed, prompt string) {
		for i, arg := range argv {
			if i+1 >= len(argv) {
				break
			}
			switch arg {
			case "--allowedTools":
				allowed = argv[i+1]
			case "--disallowedTools":
				disallowed = argv[i+1]
			case "--append-system-prompt":
				prompt = argv[i+1]
			}
		}
		return
	}
	t.Setenv(lib.EnvClusterView, "")
	_ = os.Unsetenv(lib.EnvClusterView)
	allowed, disallowed, prompt := flags(harnessCommand())
	// The delegate tool is on by default (its switch is A2A_DELEGATE_TOOL,
	// not the cluster view), so it is expected here too: appended to
	// allowed, and its prompt is all there is since the view is off.
	if strings.Contains(allowed, "Bash") || !strings.Contains(disallowed, "Bash") || !strings.Contains(allowed, delegateToolID) || prompt != noClusterPrompt+"\n\n"+delegatePrompt {
		t.Fatalf("view off: allowed=%q disallowed=%q prompt=%q", allowed, disallowed, prompt)
	}
	t.Setenv(lib.EnvClusterView, "true")
	allowed, disallowed, prompt = flags(harnessCommand())
	if !strings.Contains(allowed, "Bash(kubectl:*)") || !strings.Contains(allowed, "Bash(gcloud:*)") || strings.Contains(disallowed, "Bash") || !strings.Contains(allowed, delegateToolID) {
		t.Fatalf("view on: allowed=%q disallowed=%q", allowed, disallowed)
	}
	// Confined to the two shims: a bare Bash would let the harness run node,
	// python3 or a loop against the keyless inference gateway the fence admits.
	for _, tool := range strings.Split(allowed, ",") {
		if tool == "Bash" {
			t.Fatalf("view on allows bare Bash: %q", allowed)
		}
	}
	for _, still := range []string{"Edit", "NotebookEdit"} {
		if !strings.Contains(disallowed, still) {
			t.Errorf("view on dropped %s from the disallowed list", still)
		}
	}
	// Both prompts apply with the view on and the delegate tool on (its
	// default): joined, not one replacing the other.
	if !strings.Contains(prompt, clusterViewPrompt) || !strings.Contains(prompt, "policy rule") || !strings.Contains(prompt, "delegate") || strings.Contains(prompt, noClusterPrompt) {
		t.Fatalf("view on prompt = %q", prompt)
	}
	// An A2A_ALLOWED_TOOLS override without Bash wins over the view: Bash
	// stays disallowed, and the view's own prompt is not appended. Nor is
	// the no-cluster line, since the pod still holds the view's shims. The
	// delegate tool is unaffected by this override -- A2A_DELEGATE_TOOL is
	// its only switch -- so it still joins the allowed list and its prompt
	// is the one that shows up.
	t.Setenv("A2A_ALLOWED_TOOLS", "Read,Grep")
	allowed, disallowed, prompt = flags(harnessCommand())
	if allowed != "Read,Grep,"+delegateToolID || !strings.Contains(disallowed, "Bash") || prompt != delegatePrompt {
		t.Fatalf("view on, override without Bash: allowed=%q disallowed=%q prompt=%q", allowed, disallowed, prompt)
	}
	// One that names Bash, bare or as a pattern, gets the view. The delegate
	// tool is appended on top of the override either way.
	for _, override := range []string{"Read,Bash", "Read Bash(kubectl:*)"} {
		t.Setenv("A2A_ALLOWED_TOOLS", override)
		allowed, disallowed, prompt = flags(harnessCommand())
		if allowed != override+","+delegateToolID || strings.Contains(disallowed, "Bash") || !strings.Contains(prompt, clusterViewPrompt) || !strings.Contains(prompt, "delegate") {
			t.Fatalf("view on, override %q: allowed=%q disallowed=%q prompt=%q", override, allowed, disallowed, prompt)
		}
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

// TestTheHarnessIsHandedTheDelegateTool: the harness learns about the
// delegate tool over --mcp-config, pointed at this same binary run as `mcp`
// (worker-adapter/mcp.go), with --strict-mcp-config so a stray project or
// user MCP config cannot add tools the gateway never vetted. The tool is
// appended to --allowedTools regardless of what A2A_ALLOWED_TOOLS already
// names, because A2A_DELEGATE_TOOL=off -- not the allowed-tools override -- is
// the one switch for it.
func TestTheHarnessIsHandedTheDelegateTool(t *testing.T) {
	for _, key := range []string{"A2A_ALLOWED_TOOLS", "A2A_HARNESS_CMD", "A2A_HARNESS_EXTRA_ARGS", "A2A_DELEGATE_TOOL", lib.EnvClusterView} {
		t.Setenv(key, "")
	}
	argv := harnessCommand()
	flags := func(name string) string {
		for i, a := range argv {
			if a == name && i+1 < len(argv) {
				return argv[i+1]
			}
		}
		return ""
	}
	if !strings.Contains(flags("--allowedTools"), "mcp__a2a__delegate") {
		t.Fatalf("allowedTools = %q", flags("--allowedTools"))
	}
	var mcp struct {
		Servers map[string]struct {
			Command string            `json:"command"`
			Args    []string          `json:"args"`
			Env     map[string]string `json:"env"`
		} `json:"mcpServers"`
	}
	if err := json.Unmarshal([]byte(flags("--mcp-config")), &mcp); err != nil {
		t.Fatalf("mcp-config: %v (%q)", err, flags("--mcp-config"))
	}
	srv, ok := mcp.Servers[workeradapter.DelegateMCPServer]
	if !ok || len(srv.Args) != 1 || srv.Args[0] != "mcp" || srv.Env[workeradapter.EnvDelegateSocket] == "" {
		t.Fatalf("server = %+v", srv)
	}
	if !slices.Contains(argv, "--strict-mcp-config") {
		t.Fatal("strict mcp config missing")
	}
	if !strings.Contains(flags("--append-system-prompt"), "delegate") {
		t.Fatalf("prompt = %q", flags("--append-system-prompt"))
	}
	t.Setenv("A2A_DELEGATE_TOOL", "off")
	argv = harnessCommand()
	if slices.Contains(argv, "--mcp-config") || strings.Contains(flags("--allowedTools"), "mcp__") {
		t.Fatal("A2A_DELEGATE_TOOL=off still hands the tool over")
	}
}

// TestEveryHarnessArgvKeepsOnDiskConfigOut: both argvs a pod holds -- the
// one with the delegate tool (a human turn, first or follow-up) and the one
// without (a wake) -- carry --strict-mcp-config and --setting-sources user,
// with and without the cluster view and under A2A_DELEGATE_TOOL=off. In a
// reused pod the cwd and the config dir have hosted an earlier turn's
// harness, which had Write; the wake's argv has no --mcp-config, so without
// the strict flag it would load an .mcp.json that turn left in /scratch.
func TestEveryHarnessArgvKeepsOnDiskConfigOut(t *testing.T) {
	for _, key := range []string{"A2A_ALLOWED_TOOLS", "A2A_HARNESS_CMD", "A2A_HARNESS_EXTRA_ARGS", "A2A_DELEGATE_TOOL", lib.EnvClusterView} {
		t.Setenv(key, "")
	}
	check := func(name string, argv []string, wantMCP bool) {
		t.Helper()
		if !slices.Contains(argv, strictMCPConfigFlag) {
			t.Errorf("%s: no %s in %q", name, strictMCPConfigFlag, argv)
		}
		i := slices.Index(argv, settingSourcesFlag)
		if i < 0 || i+1 >= len(argv) || argv[i+1] != adapterSettingSources {
			t.Errorf("%s: want %s %s in %q", name, settingSourcesFlag, adapterSettingSources, argv)
		}
		if got := slices.Contains(argv, workeradapter.MCPConfigFlag); got != wantMCP {
			t.Errorf("%s: --mcp-config present = %v, want %v", name, got, wantMCP)
		}
	}
	for _, view := range []string{"", "true"} {
		t.Setenv(lib.EnvClusterView, view)
		check("view="+view+" with the tool", harnessCommand(), true)
		check("view="+view+" a wake", harnessCommandWithoutDelegate(), false)
	}
	t.Setenv(lib.EnvClusterView, "")
	t.Setenv("A2A_DELEGATE_TOOL", "off")
	check("A2A_DELEGATE_TOOL=off", harnessCommand(), false)
}

// TestHarnessUserSettingsFollowsTheConfigDir: the file a reused pod removes
// before each turn is the one the harness reads as its user settings.
func TestHarnessUserSettingsFollowsTheConfigDir(t *testing.T) {
	t.Setenv(claudeConfigDirEnv, "/home/node/.claude")
	if got := harnessUserSettings(); got != "/home/node/.claude/settings.json" {
		t.Errorf("with CLAUDE_CONFIG_DIR: %q", got)
	}
	t.Setenv(claudeConfigDirEnv, "")
	t.Setenv("HOME", "/home/x")
	if got := harnessUserSettings(); got != "/home/x/.claude/settings.json" {
		t.Errorf("from HOME: %q", got)
	}
	t.Setenv("HOME", "")
	if got := harnessUserSettings(); got != "" {
		t.Errorf("neither set: %q, want empty", got)
	}
}

// TestBothPromptsWhenTheViewAndTheToolAreOn: the cluster-view prompt and the
// delegate prompt are two different features that can both be on for the
// same pod, and --append-system-prompt only accepts the flag once, so this
// pins that the two get joined into a single value rather than the second
// silently winning.
func TestBothPromptsWhenTheViewAndTheToolAreOn(t *testing.T) {
	t.Setenv("A2A_DELEGATE_TOOL", "")
	t.Setenv(lib.EnvClusterView, "true")
	t.Setenv("A2A_ALLOWED_TOOLS", "")
	argv := harnessCommand()
	var prompt string
	for i, a := range argv {
		if a == "--append-system-prompt" {
			prompt = argv[i+1]
		}
	}
	if !strings.Contains(prompt, "kubectl") || !strings.Contains(prompt, "delegate") {
		t.Fatalf("prompt = %q", prompt)
	}
	if n := strings.Count(strings.Join(argv, " "), "--append-system-prompt"); n != 1 {
		t.Fatalf("append-system-prompt given %d times", n)
	}
}

// A session turn with no cluster view is told it has none and that the pod
// holds no cluster credentials or tools to search, which is what kept a turn
// that couldn't reach the cluster (a wake, once its delegate tool is off)
// from rummaging its filesystem and narrating it into the answer. With the
// view, the view's own prompt says what it has instead, and an AgentProfile's
// pod, which reaches clusters its own way, isn't told it has none.
func TestASessionWithNoClusterViewIsToldNotToSearchThePod(t *testing.T) {
	for _, key := range []string{"A2A_ALLOWED_TOOLS", "A2A_HARNESS_CMD", "A2A_HARNESS_EXTRA_ARGS", lib.EnvProfileExecutor} {
		t.Setenv(key, "")
		_ = os.Unsetenv(key)
	}
	prompt := func() string {
		argv := harnessCommand()
		for i, arg := range argv {
			if arg == "--append-system-prompt" && i+1 < len(argv) {
				return argv[i+1]
			}
		}
		return ""
	}
	t.Setenv("A2A_DELEGATE_TOOL", "off") // the wake shape once its tool is off
	t.Setenv(lib.EnvClusterView, "")
	if p := prompt(); !strings.Contains(p, noClusterPrompt) || strings.Contains(p, delegatePrompt) {
		t.Errorf("wake with no view: prompt = %q", p)
	}
	t.Setenv(lib.EnvClusterView, "true")
	if p := prompt(); strings.Contains(p, noClusterPrompt) || !strings.Contains(p, clusterViewPrompt) {
		t.Errorf("with the view: prompt = %q", p)
	}
	// A view pod whose override leaves Bash out still holds the shims, so
	// it isn't told they're absent.
	t.Setenv("A2A_ALLOWED_TOOLS", "Read,Grep")
	if p := prompt(); strings.Contains(p, noClusterPrompt) || strings.Contains(p, clusterViewPrompt) {
		t.Errorf("view on, override without Bash: prompt = %q", p)
	}
	t.Setenv("A2A_ALLOWED_TOOLS", "")
	_ = os.Unsetenv("A2A_ALLOWED_TOOLS")
	t.Setenv(lib.EnvClusterView, "")
	t.Setenv(lib.EnvProfileExecutor, "true")
	if p := prompt(); strings.Contains(p, noClusterPrompt) {
		t.Errorf("an AgentProfile's pod was told it has no cluster access: prompt = %q", p)
	}
}

// A profile worker's base argv carries no tool, MCP or settings flags: the
// persona's rendering supplies those for each task, and a second allowlist
// here would leave the harness to choose between two.
func TestAProfileWorkersBaseArgvLeavesToolsToThePersona(t *testing.T) {
	t.Setenv("A2A_HARNESS_CMD", "")
	argv := strings.Join(profileHarnessCommand(), " ")
	for _, flag := range []string{"--allowedTools", "--disallowedTools", "--mcp-config", "--strict-mcp-config", "--setting-sources", "--append-system-prompt"} {
		if strings.Contains(argv, flag) {
			t.Errorf("the profile base argv carries %s: %s", flag, argv)
		}
	}
	for _, want := range []string{"--print", "--output-format stream-json", "--input-format stream-json", "--model", "--max-turns"} {
		if !strings.Contains(argv, want) {
			t.Errorf("the profile base argv lacks %s: %s", want, argv)
		}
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
			d := workeradapter.ProfileDelegate("/self", got.DelegateSocket)
			if (d.Command != "") != tc.want {
				t.Fatalf("persona delegate server = %+v, want one: %v", d, tc.want)
			}
			if tc.want && (d.Tool != workeradapter.DelegateToolName || d.Env[workeradapter.EnvDelegateSocket] != got.DelegateSocket) {
				t.Fatalf("persona delegate server = %+v", d)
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

// For the default harness, Claude Code, harnessConfigDir is
// $CLAUDE_CONFIG_DIR, else ~/.claude, else unknown.
func TestHarnessConfigDir(t *testing.T) {
	t.Setenv(claudeConfigDirEnv, "/cfg")
	t.Setenv("HOME", "/home/u")
	if got := harnessConfigDir(); got != "/cfg" {
		t.Errorf("with %s set: %q", claudeConfigDirEnv, got)
	}
	t.Setenv(claudeConfigDirEnv, "")
	if got := harnessConfigDir(); got != filepath.Join("/home/u", claudeDefaultConfigDir) {
		t.Errorf("with HOME only: %q", got)
	}
	t.Setenv("HOME", "")
	if got := harnessConfigDir(); got != "" {
		t.Errorf("with neither: %q", got)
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
	t.Setenv(claudeConfigDirEnv, "/cfg")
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
// rendering with a manifest over instructions.md passes, where Claude Code's
// scope would refuse instructions.md as outside the files it covers.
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
	if err := checkSessionPersona(claudeBuilder{}, dir, log); err == nil {
		t.Error("Claude Code's scope passed a manifest naming instructions.md")
	}
}

// A session with the cluster view reads for itself, and that pulls an ask
// that also needs a change toward reading first: the reads fan out to read
// delegations and the change never reaches platform (#6859). The delegate
// prompt says to hand such an ask over whole, in the turn it arrives, when
// platform is listed and the person named no other agent; a fix only asked
// for as a proposal stays in the reply. It rests that on the shorter path,
// not on a wake turn being unable to delegate, which a later change makes
// false (#6861). A pod without the delegate tool gets no such line, since it
// has nothing to hand over with.
func TestTheClusterViewSessionHandsAChangeRequiringAskToPlatformWhole(t *testing.T) {
	for _, key := range []string{"A2A_ALLOWED_TOOLS", "A2A_HARNESS_CMD", "A2A_HARNESS_EXTRA_ARGS", "A2A_DELEGATE_TOOL", lib.EnvProfileExecutor} {
		t.Setenv(key, "")
		_ = os.Unsetenv(key)
	}
	prompt := func() string {
		argv := harnessCommand()
		for i, a := range argv {
			if a == "--append-system-prompt" && i+1 < len(argv) {
				return argv[i+1]
			}
		}
		return ""
	}
	t.Setenv(lib.EnvClusterView, "true")
	p := prompt()
	if !strings.Contains(p, clusterViewPrompt) {
		t.Fatalf("view-on session prompt lacks the view's own prompt, so this is not the case under test: %q", p)
	}
	for _, want := range []string{
		"wants a change made",
		"opened as a pull request",
		"`platform` is listed",
		"hand the whole ask to `platform` in the turn it arrives",
		"with the reads it depends on",
		"unless they named another agent",
		"only asked to propose is not a change",
	} {
		if !strings.Contains(p, want) {
			t.Errorf("view-on session prompt lacks %q: %q", want, p)
		}
	}
	for _, never := range []string{"can't delegate again", "cannot delegate again", "only one delegation"} {
		if strings.Contains(strings.ToLower(p), never) {
			t.Errorf("view-on session prompt rests the handoff on %q, which re-delegation on a wake makes false: %q", never, p)
		}
	}
	// Read-only asks keep the view's latency win: the read-it-yourself line stays.
	if !strings.Contains(p, "answer yourself when you can") {
		t.Errorf("view-on session prompt dropped the answer-yourself line: %q", p)
	}
	t.Setenv(lib.EnvDelegateTool, "off")
	p = prompt()
	if !strings.Contains(p, clusterViewPrompt) {
		t.Fatalf("delegate-off view pod lost the view's prompt, so the check below would pass on nothing: %q", p)
	}
	if strings.Contains(p, "hand the whole ask") {
		t.Errorf("a pod without the delegate tool is told to hand asks over: %q", p)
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
