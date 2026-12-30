package main

import (
	"bytes"
	"encoding/json"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
	"github.com/gke-labs/kube-agents/a2a/lib/persona/coreagent"
	workeradapter "github.com/gke-labs/kube-agents/a2a/worker-adapter"
)

// The builder's default path is where the worker image puts the binary.
func TestTheCoreAgentHarnessPathIsWhereTheImagePutsIt(t *testing.T) {
	if p := (coreAgentBuilder{}).defaultPath(); p != coreAgentHarnessPath {
		t.Fatalf("defaultPath %q, want %q", p, coreAgentHarnessPath)
	}
	df, err := os.ReadFile(filepath.Join("..", "..", "Dockerfile.worker"))
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{
		"-o /out/core-agent-harness ./cmd/core-agent-harness", "COPY --from=build /out/core-agent-harness " + coreAgentHarnessPath,
		// The session persona, at the path a session pod reads, with no write bit.
		"-core-agent-out /out/core-agent-session", "COPY --from=build /out/core-agent-session/ " + coreAgentSessionPersonaDir + "/",
		"RUN chmod -R a-w " + coreAgentSessionPersonaDir,
	} {
		if !strings.Contains(string(df), want) {
			t.Errorf("Dockerfile.worker lacks %q", want)
		}
	}
	// The tree has to stay root-owned with no write bit: copied and sealed
	// after the runtime stage's last chown, and before it drops to the
	// harness's user.
	text := string(df)
	runtime := strings.LastIndex(text, "\nFROM ")
	chown := strings.LastIndex(text, "chown -R")
	cp := strings.Index(text, "COPY --from=build /out/core-agent-session/")
	seal := strings.Index(text, "RUN chmod -R a-w "+coreAgentSessionPersonaDir)
	user := strings.LastIndex(text, "\nUSER ")
	if !(runtime < chown && chown < cp && cp < seal && seal < user) {
		t.Errorf("Dockerfile.worker order: last FROM %d, chown %d, copy %d, chmod %d, USER %d; want the tree copied and sealed after the chown and before USER", runtime, chown, cp, seal, user)
	}
}

// The argv carries the model and the persona dir, and no session or resume
// flag: the conversation travels in the stdin envelope.
func TestTheCoreAgentArgvCarriesNoSession(t *testing.T) {
	t.Setenv(lib.EnvProfileWorker, "true")
	argv := (coreAgentBuilder{}).command(harnessSpec{path: coreAgentHarnessPath, model: "m"})
	got := strings.Join(argv, " ")
	if !strings.Contains(got, "--model m") || !strings.Contains(got, "--persona-dir "+coreAgentProfilePersonaDir) || strings.Contains(got, "--session") || strings.Contains(got, "--resume") {
		t.Errorf("argv %q", got)
	}
}

// A session pod reads the persona the image ships for sessions, and always
// requires it: the tree is in every worker image, so a missing or changed
// one fails the turn rather than run the session without its skills.
func TestACoreAgentSessionPodRequiresTheShippedSessionPersona(t *testing.T) {
	t.Setenv(lib.EnvProfileWorker, "")
	t.Setenv(coreAgentPersonaRequiredEnv, "")
	argv := strings.Join((coreAgentBuilder{}).command(harnessSpec{path: coreAgentHarnessPath, model: "m"}), " ")
	if !strings.Contains(argv, "--persona-dir "+coreAgentSessionPersonaDir) || !strings.Contains(argv, "--persona-required") {
		t.Errorf("argv %q, want the session persona, required", argv)
	}
	if strings.Contains(argv, coreAgentProfilePersonaDir) {
		t.Errorf("argv %q names the profile persona", argv)
	}
}

// A session pod reads the core-agent session persona whether its harness is
// unset, the default, or core-agent named explicitly.
func TestTheSessionPersonaFollowsTheSessionsHarness(t *testing.T) {
	for _, tc := range []struct {
		name, harness string
		wantCoreAgent bool
	}{
		{name: "unset", harness: "", wantCoreAgent: true},
		{name: "explicit core-agent", harness: string(persona.CoreAgent), wantCoreAgent: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			env := map[string]string{lib.EnvHarness: tc.harness, lib.EnvHarnessUnisolated: lib.HarnessUnisolatedAllow}
			getenv := func(k string) string { return env[k] }
			h, _, b, err := selectHarness(getenv)
			if err != nil {
				t.Fatal(err)
			}
			if got := h == persona.CoreAgent; got != tc.wantCoreAgent {
				t.Fatalf("harness %q, want core-agent %v", h, tc.wantCoreAgent)
			}
			dir := b.configDir(getenv)
			if tc.wantCoreAgent != (dir == coreAgentSessionPersonaDir) {
				t.Errorf("persona dir %q for harness %q", dir, h)
			}
		})
	}
}

// A profile pod whose rendered persona is missing refuses, even though the
// image carries the session's tree: it reads only its own path, required.
func TestAProfilePodWithoutItsRenderedPersonaRefusesDespiteTheSessionTree(t *testing.T) {
	session := writeCoreAgentTree(t)
	profile := filepath.Join(t.TempDir(), "agent-persona")
	prevS, prevP := coreAgentSessionPersonaDir, coreAgentProfilePersonaDir
	t.Cleanup(func() { coreAgentSessionPersonaDir, coreAgentProfilePersonaDir = prevS, prevP })
	coreAgentSessionPersonaDir, coreAgentProfilePersonaDir = session, profile
	if err := coreagent.VerifyRendering(session, -1); err != nil {
		t.Fatalf("the session tree should verify: %v", err)
	}
	t.Setenv(lib.EnvProfileWorker, "true")
	t.Setenv(coreAgentPersonaRequiredEnv, "true")
	argv := (coreAgentBuilder{}).command(harnessSpec{path: coreAgentHarnessPath, model: "m"})
	dir := argAfter(argv, "--persona-dir")
	if dir != profile || !slices.Contains(argv, "--persona-required") {
		t.Fatalf("argv %q, want the profile's own persona, required", argv)
	}
	if err := coreagent.VerifyRendering(dir, -1); err == nil {
		t.Error("the profile pod's missing persona verified")
	}
}

// A session pod's check finds the shipped session tree and verifies it.
func TestASessionPodVerifiesTheShippedSessionPersona(t *testing.T) {
	session := writeCoreAgentTree(t)
	prev := coreAgentSessionPersonaDir
	t.Cleanup(func() { coreAgentSessionPersonaDir = prev })
	coreAgentSessionPersonaDir = session
	t.Setenv(lib.EnvProfileWorker, "")
	var buf bytes.Buffer
	b := coreAgentBuilder{}
	if err := checkSessionPersona(b, b.configDir(os.Getenv), slog.New(slog.NewTextHandler(&buf, nil))); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(buf.String(), "session skills match their build-time manifest") {
		t.Errorf("log %q, want the session persona verified", buf.String())
	}
}

// writeCoreAgentTree writes a core-agent session tree, manifest included,
// with every write bit cleared, as the worker image ships it.
func writeCoreAgentTree(t *testing.T) string {
	t.Helper()
	root := filepath.Join(t.TempDir(), "session")
	files := map[string][]byte{
		coreagent.InstructionsFile:               []byte("You are the session agent.\n"),
		coreagent.SkillsDir + "/triage/SKILL.md": []byte("---\nname: triage\ndescription: d\n---\nbody\n"),
	}
	for rel, data := range files {
		p := filepath.Join(root, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, data, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(root, persona.IntegrityManifestFile), persona.FormatIntegrityManifest(files), 0o644); err != nil {
		t.Fatal(err)
	}
	var dirs []string
	_ = filepath.WalkDir(root, func(p string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			dirs = append(dirs, p)
			return nil
		}
		return os.Chmod(p, 0o444)
	})
	slices.Reverse(dirs)
	for _, d := range dirs {
		if err := os.Chmod(d, 0o555); err != nil {
			t.Fatal(err)
		}
	}
	t.Cleanup(func() {
		for _, d := range dirs {
			_ = os.Chmod(d, 0o755)
		}
	})
	return root
}

// A profile pod requires its persona even when the operator rendered no
// required flag: an older operator, or a render that didn't follow the
// default, can't make it run persona-less.
func TestACoreAgentProfileWorkerRequiresItsPersonaWithoutTheFlag(t *testing.T) {
	t.Setenv(lib.EnvProfileWorker, "true")
	t.Setenv(coreAgentPersonaRequiredEnv, "")
	argv := (coreAgentBuilder{}).command(harnessSpec{path: coreAgentHarnessPath, model: "m"})
	if argAfter(argv, "--persona-dir") != coreAgentProfilePersonaDir || !slices.Contains(argv, "--persona-required") {
		t.Errorf("argv %q, want the profile persona, required", argv)
	}
}

// argAfter is the argument after flag in argv, or "".
func argAfter(argv []string, flag string) string {
	for i, a := range argv {
		if a == flag && i+1 < len(argv) {
			return argv[i+1]
		}
	}
	return ""
}

// coreAgentInstructions is the system-prompt lines the configured driver
// sends in a turn's envelope.
func coreAgentInstructions(t *testing.T, cfg workeradapter.Config) []string {
	t.Helper()
	b, err := cfg.Driver.EncodeUser("hi")
	if err != nil {
		t.Fatal(err)
	}
	var env coreagentwire.Envelope
	if err := json.Unmarshal(b, &env); err != nil {
		t.Fatal(err)
	}
	return env.Instructions
}

// A core-agent session pod gets its cluster-access line in each turn's
// envelope: the view's line with the view on (an override that names Bash
// keeps it), the no-cluster line without it, neither when an override leaves
// the view's Bash out (the pod still holds the view's shims, so it isn't
// told they're absent) or on an AgentProfile's pod, which reaches clusters
// its own way. The delegate line isn't among them: it goes with the delegate
// server, per turn (TestTheDelegateLineGoesWithTheDelegateTool). A profile
// worker gets none.
func TestACoreAgentSessionGetsItsClusterPromptInTheEnvelope(t *testing.T) {
	t.Setenv("TASK_ID", "task-1")
	t.Setenv("PROFILE", "chat")
	t.Setenv("NATS_URL", "nats://localhost:4222")
	t.Setenv(lib.EnvProfileWorker, "")
	t.Setenv(lib.EnvProfileExecutor, "")
	t.Setenv("A2A_HARNESS_CMD", "")
	t.Setenv(lib.EnvHarness, "core-agent")
	t.Setenv(lib.EnvHarnessUnisolated, lib.HarnessUnisolatedAllow)
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	was := activeHarness
	t.Cleanup(func() { activeHarness = was })

	for _, tc := range []struct {
		name, view, allowed, delegate, executor string
		want                                    []string
	}{
		{"cluster view", "true", "", "", "", []string{clusterViewPrompt}},
		{"cluster view, delegate off", "true", "", "off", "", []string{clusterViewPrompt}},
		{"cluster view, an override naming Bash", "true", "Read Bash(kubectl:*)", "", "", []string{clusterViewPrompt}},
		{"no cluster view", "", "", "", "", []string{noClusterPrompt}},
		{"no cluster view, delegate off", "", "", "off", "", []string{noClusterPrompt}},
		{"view without Bash", "true", "Read,Glob", "", "", nil},
		{"an AgentProfile's pod", "", "", "", "true", nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(lib.EnvProfileExecutor, tc.executor)
			t.Setenv(lib.EnvClusterView, tc.view)
			t.Setenv("A2A_ALLOWED_TOOLS", tc.allowed)
			t.Setenv("A2A_DELEGATE_TOOL", tc.delegate)
			cfg, ok := configFromEnv(log)
			if !ok {
				t.Fatal("configFromEnv refused the core-agent session")
			}
			got := coreAgentInstructions(t, cfg)
			if !slices.Equal(got, tc.want) {
				t.Errorf("instructions %q, want %q", got, tc.want)
			}
			if slices.Contains(got, delegatePrompt) {
				t.Errorf("a core-agent session was told of the delegate tool it doesn't have")
			}
			if got := coreAgentInstructions(t, profileModeConfig(cfg)); len(got) != 0 {
				t.Errorf("profile worker instructions %q, want none", got)
			}
		})
	}
}

// The delegate line goes with the delegate tool, as the turn's delegate
// instructions beside its server, and not without it. A session with the
// cluster view reads for itself, and that pulls an ask that also needs a
// change toward reading first: the reads fan out to read delegations and the
// change never reaches platform (#6859). So the line says to hand such an
// ask over whole, in the turn it arrives, when platform is listed and the
// person named no other agent, and rests that on the shorter path, not on a
// wake turn being unable to delegate, which a later change makes false
// (#6861); a fix only asked for as a proposal stays in the reply unless it
// needs Terraform/IaC or alerting-policy authoring or curated team runbook or
// internal SOP lookup, which still go to platform first. Named profiles
// (including a listed cluster profile) still come first, except a Cluster
// Agent backing-model / runtime-identity ask or a "Cluster Agent" ask when no
// cluster profile is listed; delegated calls keep user-specified output format
// constraints in `text` and do not ask the wake to relay results verbatim.
func TestTheDelegateLineGoesWithTheDelegateTool(t *testing.T) {
	t.Setenv("TASK_ID", "task-1")
	t.Setenv("PROFILE", "chat")
	t.Setenv("NATS_URL", "nats://localhost:4222")
	t.Setenv(lib.EnvProfileWorker, "")
	t.Setenv(lib.EnvProfileExecutor, "")
	t.Setenv("A2A_HARNESS_CMD", "")
	t.Setenv("A2A_ALLOWED_TOOLS", "")
	t.Setenv(lib.EnvHarness, "core-agent")
	t.Setenv(lib.EnvHarnessUnisolated, lib.HarnessUnisolatedAllow)
	t.Setenv(lib.EnvClusterView, "true")
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	keepActiveHarness(t)

	t.Setenv(lib.EnvDelegateTool, "")
	cfg, ok := configFromEnv(log)
	if !ok {
		t.Fatal("configFromEnv refused the core-agent session")
	}
	if cfg.DelegateMCP == nil || !slices.Equal(cfg.DelegateInstructions, []string{delegatePrompt}) {
		t.Fatalf("with the tool on: server %+v, instructions %q; want the server and the delegate line", cfg.DelegateMCP, cfg.DelegateInstructions)
	}
	for _, want := range []string{
		"wants a change made",
		"opened as a pull request",
		"`platform` is listed",
		"hand the whole ask to `platform` in the turn it arrives",
		"with the reads it depends on",
		"unless they named another agent",
		"only asked to propose is not a change",
		// Read-only asks keep the view's latency win, and a session without
		// the view still answers what needs no cluster.
		"Answer yourself when what you have settles the ask: output the person pasted, a question one of your own skills covers, a conceptual question, or, with the cluster view, a few reads of one cluster, a value it shows such as its version or a replica count included.",
		// A fact the cluster can't show goes to the agent with the docs.
		"a fact the cluster can't show",
		// An ask it delegates goes over before its own reads (#10339).
		"your first tool call, before any read or skill load of your own",
		// Named profiles (including a listed cluster profile) still come first;
		// only a Cluster Agent backing-model/runtime-identity ask or a
		// "Cluster Agent" ask with no cluster profile listed routes to platform.
		"including a listed `cluster` profile",
		"backing model or runtime identity",
		"no `cluster` profile is listed in `addressee`",
		"when `platform` is listed in `addressee`",
		// Delegated calls preserve user-specified output format constraints in
		// the real `text` parameter, not a nonexistent `ask` parameter.
		"user-specified output format constraints verbatim in the `text` field",
		// Proposal-only Terraform/IaC, alerting-policy, and curated-runbook
		// asks still route to platform first.
		"Terraform/IaC or alerting-policy authoring",
		"curated team runbook or internal SOP lookup",
		"unless it requires Terraform/IaC or alerting-policy authoring or curated team runbook or internal SOP lookup",
	} {
		if !strings.Contains(delegatePrompt, want) {
			t.Errorf("the delegate line lacks %q: %q", want, delegatePrompt)
		}
	}
	for _, never := range []string{"can't delegate again", "cannot delegate again", "only one delegation"} {
		if strings.Contains(strings.ToLower(delegatePrompt), never) {
			t.Errorf("the delegate line rests the handoff on %q, which re-delegation on a wake makes false: %q", never, delegatePrompt)
		}
	}
	for _, never := range []string{
		"in the `ask`",
		"relay its answer verbatim",
		"When an ask is addressed to a \"Cluster Agent\", delegate it straight to `platform`",
	} {
		if strings.Contains(delegatePrompt, never) {
			t.Errorf("the delegate line must not contain %q: %q", never, delegatePrompt)
		}
	}

	// An A2A_ALLOWED_TOOLS override doesn't take the tool away: its own
	// switch is the only one.
	t.Setenv("A2A_ALLOWED_TOOLS", "Read,Grep")
	if cfg, ok = configFromEnv(log); !ok || cfg.DelegateMCP == nil || cfg.DelegateInstructions == nil {
		t.Errorf("with an allowlist override: ok %v, server %+v, instructions %q; want the tool still on", ok, cfg.DelegateMCP, cfg.DelegateInstructions)
	}
	t.Setenv("A2A_ALLOWED_TOOLS", "")

	t.Setenv(lib.EnvDelegateTool, "off")
	cfg, ok = configFromEnv(log)
	if !ok {
		t.Fatal("configFromEnv refused the core-agent session with the tool off")
	}
	if cfg.DelegateMCP != nil || cfg.DelegateInstructions != nil {
		t.Errorf("with the tool off: server %+v, instructions %q; want neither", cfg.DelegateMCP, cfg.DelegateInstructions)
	}
	if got := coreAgentInstructions(t, cfg); !slices.Equal(got, []string{clusterViewPrompt}) {
		t.Errorf("with the tool off the view's line went too: %q", got)
	}
}

// A profile worker's base argv is the harness's fixed flags with the
// profile's persona directory: no tool, MCP or settings flag, since the
// persona's rendering supplies those for each task in the envelope, and a
// second grant here would leave the harness to choose between two.
func TestAProfileWorkersBaseArgvLeavesToolsToThePersona(t *testing.T) {
	keepActiveHarness(t)
	activeHarness = coreAgentBuilder{}
	t.Setenv("A2A_HARNESS_CMD", "")
	t.Setenv("A2A_HARNESS_PATH", "")
	t.Setenv("A2A_HARNESS_EXTRA_ARGS", "")
	t.Setenv("A2A_MODEL", "m")
	t.Setenv(lib.EnvProfileWorker, "true")
	want := []string{coreAgentHarnessPath, "--model", "m", "--persona-dir", coreAgentProfilePersonaDir, "--persona-required"}
	if got := profileHarnessCommand(); !slices.Equal(got, want) {
		t.Errorf("profile base argv %q, want %q", got, want)
	}
}

// A profile pod that lost its role signal (A2A_PROFILE_WORKER) can't fall
// back to the session tree: without it the worker takes the session path,
// whose start needs a TASK_ID or the warm-pod flag, and the operator gives a
// profile pod neither. So it exits 1 at start, before any turn or persona
// read, rather than run the profile with the session's persona.
func TestAProfilePodMissingItsRoleSignalRefusesToStart(t *testing.T) {
	session := writeCoreAgentTree(t)
	code, stderr := runChild(t, "",
		"PROFILE=cluster", "NATS_URL=nats://127.0.0.1:1", "A2A_WORKDIR="+t.TempDir(),
		lib.EnvProfileTier+"=read", coreAgentPersonaRequiredEnv+"=true",
		lib.EnvHarness+"="+string(persona.CoreAgent), lib.EnvHarnessUnisolated+"="+lib.HarnessUnisolatedAllow,
		"A2A_HARNESS_PATH=/bin/false", runChildSessionPersonaEnv+"="+session)
	if code != 1 || !strings.Contains(stderr, "TASK_ID, PROFILE, and NATS_URL are required") {
		t.Errorf("exit %d, stderr %q; want 1 and the start-up refusal", code, stderr)
	}
	if strings.Contains(stderr, "session skills match") || strings.Contains(stderr, "adapter run failed") {
		t.Errorf("it went on past the refusal: %q", stderr)
	}
}

// A core-agent worker sends its turn budget in every turn's envelope, a
// session pod and a profile worker alike: A2A_MAX_TURNS (an AgentProfile's
// spec.harness.maxTurns), else defaultMaxTurns, the budget the same workers
// had before core-agent. A value that isn't a positive whole number stops
// the worker at start.
func TestACoreAgentWorkerSendsItsTurnBudget(t *testing.T) {
	base := map[string]string{lib.EnvHarness: "core-agent", "A2A_HARNESS_PATH": "/bin/core-agent-harness", "A2A_WORKDIR": "/work"}
	getenv := func(extra map[string]string) func(string) string {
		return func(k string) string {
			if v, ok := extra[k]; ok {
				return v
			}
			return base[k]
		}
	}
	wantDefault, err := strconv.Atoi(defaultMaxTurns)
	if err != nil {
		t.Fatal(err)
	}
	for _, role := range []string{"", "true"} {
		for _, c := range []struct {
			value   string
			want    int
			wantErr bool
		}{
			{"", wantDefault, false},
			{"7", 7, false},
			{"250", 250, false},
			{"0", 0, true},
			{"-3", 0, true},
			{"ten", 0, true},
			{"7.5", 0, true},
		} {
			name := map[string]string{"": "session", "true": "profile"}[role] + " A2A_MAX_TURNS=" + c.value
			_, driver, _, err := selectHarness(getenv(map[string]string{lib.EnvProfileWorker: role, "A2A_MAX_TURNS": c.value}))
			if c.wantErr {
				if err == nil || !strings.Contains(err.Error(), "A2A_MAX_TURNS") {
					t.Errorf("%s: err %v, want a refusal naming A2A_MAX_TURNS", name, err)
				}
				continue
			}
			if err != nil {
				t.Fatalf("%s: %v", name, err)
			}
			line, err := driver.EncodeUser("hi")
			if err != nil {
				t.Fatal(err)
			}
			var env coreagentwire.Envelope
			if err := json.Unmarshal(line, &env); err != nil {
				t.Fatal(err)
			}
			if env.MaxTurns != c.want {
				t.Errorf("%s: max_turns %d, want %d", name, env.MaxTurns, c.want)
			}
		}
	}
}

// A profile worker's tool log bounds a failed read to the rendered persona
// core-agent reads; another harness names none.
func TestTheHarnessPersonaDirIsTheRenderedOneForCoreAgent(t *testing.T) {
	if got := harnessPersonaDir(persona.CoreAgent); got != coreAgentProfilePersonaDir {
		t.Errorf("core-agent: %q, want %q", got, coreAgentProfilePersonaDir)
	}
	if got := harnessPersonaDir(persona.Harness("other")); got != "" {
		t.Errorf("another harness: %q, want none", got)
	}
}
