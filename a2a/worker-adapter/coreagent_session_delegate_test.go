package workeradapter

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"path/filepath"
	"slices"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// delegateTemplate is the session's delegate server as cmd/worker-adapter
// builds it, at the pod's own socket.
func delegateTemplate(sock string) *persona.MCPServer {
	return &persona.MCPServer{
		Name:    persona.ReservedServer,
		Command: "/usr/local/bin/worker-adapter",
		Args:    []string{"mcp"},
		Env:     map[string]string{EnvDelegateSocket: sock},
		Tools:   []string{DelegateToolName},
	}
}

const delegatePromptMarker = "DELEGATE-PROMPT-MARKER"

// hasDelegateAllow reports whether a turn's policy lets the gate pass a call
// to the delegate tool.
func hasDelegateAllow(p coreagentwire.Policy) bool {
	name := persona.ReservedServer + "_" + DelegateToolName
	return slices.Contains(p.Allow, "mcp:"+name) && slices.Contains(p.Allow, "mcp:"+name+" *")
}

// hasDelegateParts reports which of the three delegate parts a turn's
// envelope carries: the server, the gate's allow rule, the prompt.
func hasDelegateParts(env coreagentwire.Envelope) (server, grant, prompt bool) {
	server = slices.ContainsFunc(env.MCP, func(s coreagentwire.MCPServer) bool { return s.Name == persona.ReservedServer })
	return server, hasDelegateAllow(env.Policy), slices.Contains(env.Instructions, delegatePromptMarker)
}

// recordingCoreAgentStub is a core-agent harness that keeps each run's stdin
// envelope as envelope.<n> under dir and answers with a recorded text turn.
func recordingCoreAgentStub(t *testing.T, dir string) []string {
	t.Helper()
	fixture, err := filepath.Abs("testdata/coreagent/text-only.jsonl")
	if err != nil {
		t.Fatal(err)
	}
	return stub(t, fmt.Sprintf(`
dir=%q
n=$(( $(cat "$dir/n" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$dir/n"
read -r first || exit 1
printf '%%s' "$first" > "$dir/envelope.$n"
cat %q
`, dir, fixture))
}

func readEnvelope(t *testing.T, dir string, n int) coreagentwire.Envelope {
	t.Helper()
	var env coreagentwire.Envelope
	if err := json.Unmarshal([]byte(readRun(t, dir, "envelope", n)), &env); err != nil {
		t.Fatalf("run %d's envelope doesn't parse: %v", n, err)
	}
	return env
}

// Through a reused session pod's own runs on core-agent: a human turn gets
// the delegate server (at that turn's own socket, with the gateway's targets
// for it), the gate's allow rule for the delegate tool beside the session's
// own grant, and the delegate prompt, all three together; a wake gets none
// of them, and nothing the first turn was given carries over.
func TestACoreAgentSessionTurnGetsTheDelegateServerGrantAndPromptTogetherExceptOnAWake(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session = "chat-otter-ca1"
	dir := t.TempDir()
	sock := delegateSock(t)
	targets := lib.DelegateTargets{Targets: []lib.DelegateTarget{{Name: "platform"}, {Name: "cluster", Description: "reads one cluster"}}}
	part, err := lib.DelegateTargetsPart(targets)
	if err != nil {
		t.Fatal(err)
	}
	scopePart, err := lib.ScopeProjectsPart(lib.ScopeProjects{Projects: []string{"mgmt-proj", "proj-a"}, Total: 2})
	if err != nil {
		t.Fatal(err)
	}
	submitWithParts(t, c, session, "task-ca-1", "use cluster", part, scopePart)
	cfg := reuseConfig(url, "task-ca-1", session, recordingCoreAgentStub(t, dir))
	cfg.DelegateSocket = sock
	cfg.Driver = NewCoreAgentDriver(coreagentwire.Policy{Tools: []string{"read_file"}, Allow: []string{"read_file:/workspace/*"}}, nil)
	cfg.Driver = WithInstructions(cfg.Driver, []string{"session prompt"})
	cfg.DelegateMCP = delegateTemplate(sock)
	cfg.DelegateInstructions = []string{delegatePromptMarker}
	// The core-agent driver checks it is the container's init before every
	// process; a test stands in for that.
	useRespawnScope(t)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := runAdapter(ctx, cfg)
	waitState(t, c, session, "task-ca-1", lib.StateCompleted)

	first := readEnvelope(t, dir, 1)
	if s, g, p := hasDelegateParts(first); !s || !g || !p {
		t.Fatalf("the human turn's delegate parts: server %v, grant %v, prompt %v; want all three", s, g, p)
	}
	if len(first.MCP) != 1 {
		t.Fatalf("the human turn's servers = %+v, want the delegate server alone", first.MCP)
	}
	d := first.MCP[0]
	if d.Env[EnvDelegateSocket] == "" || d.Env[EnvDelegateSocket] == sock {
		t.Errorf("the reused pod's turn dials %q, want a socket of its own beside %q", d.Env[EnvDelegateSocket], sock)
	}
	var got lib.DelegateTargets
	if err := json.Unmarshal([]byte(d.Env[EnvDelegateTargets]), &got); err != nil || len(got.Targets) != 2 || got.Targets[1].Name != "cluster" {
		t.Errorf("the turn's targets %q (%v), want the gateway's two", d.Env[EnvDelegateTargets], err)
	}
	delegateRule := "mcp:" + persona.ReservedServer + "_" + DelegateToolName
	if want := []string{"read_file:/workspace/*", delegateRule, delegateRule + " *"}; !slices.Equal(first.Policy.Allow, want) {
		t.Errorf("the human turn's allow rules = %v, want exactly %v: the session's and the delegate tool's, nothing wider", first.Policy.Allow, want)
	}
	if !slices.Contains(first.Instructions, "session prompt") {
		t.Errorf("the human turn's instructions = %q, want the session's beside the delegate prompt", first.Instructions)
	}
	if want := "GCP Projects in Scope: mgmt-proj, proj-a."; !slices.Contains(first.Instructions, want) {
		t.Errorf("the human turn's instructions = %q, want %q", first.Instructions, want)
	}

	// Even if a wake carries a scopeProjects part (for example from an older
	// gateway), the adapter suppresses the scope instruction on wakes.
	wakePayload, err := json.Marshal(lib.Message{
		Role:      "user",
		Parts:     []lib.Part{{Kind: "text", Text: "the delegation came back"}, scopePart},
		MessageID: "msg-task-ca-2",
		TaskID:    "task-ca-2",
		ContextID: "ctx-task-ca-2",
	})
	if err != nil {
		t.Fatal(err)
	}
	wakeEnv, err := lib.NewMessageEnvelope(gatewayParty, "task-ca-2", "ctx-task-ca-2", "corr-task-ca-2", wakePayload,
		lib.WithTo(lib.Party{Session: session}),
		lib.WithAuthority(authorityWithVia(t, c, "task-ca-2", session)))
	if err != nil {
		t.Fatal(err)
	}
	pubCtx, pubCancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer pubCancel()
	if err := c.Publish(pubCtx, lib.TaskInSubject(session, "task-ca-2"), wakeEnv); err != nil {
		t.Fatal(err)
	}
	waitRun(t, dir, "envelope", 2)
	waitState(t, c, session, "task-ca-2", lib.StateCompleted)
	wake := readEnvelope(t, dir, 2)
	if s, g, p := hasDelegateParts(wake); s || g || p {
		t.Errorf("the wake's delegate parts: server %v, grant %v, prompt %v; want none", s, g, p)
	}
	if len(wake.MCP) != 0 {
		t.Errorf("the wake's servers = %+v, want none", wake.MCP)
	}
	if !slices.Contains(wake.Policy.Allow, "read_file:/workspace/*") || !slices.Contains(wake.Instructions, "session prompt") {
		t.Errorf("the wake lost the session's own grant or prompt: allow %v, instructions %q", wake.Policy.Allow, wake.Instructions)
	}
	if slices.Contains(wake.Instructions, "GCP Projects in Scope: mgmt-proj, proj-a.") {
		t.Errorf("the wake carried scope projects instruction: %q", wake.Instructions)
	}
	cancel()
	waitOutcome(t, done, 30*time.Second)
}

// One turn's delegate server: the turn's socket over the template's, the
// submission's delegateTargets part when it has one, no stale list when it
// hasn't, nothing for a turn that may not delegate, and the template left as
// it was.
func TestTurnDelegateServerCarriesTheTurnsSocketAndTargets(t *testing.T) {
	tmpl := delegateTemplate("/run/base.sock")
	tmpl.Env[EnvDelegateTargets] = `{"targets":[{"name":"stale"}]}`

	targets := lib.DelegateTargets{Targets: []lib.DelegateTarget{{Name: "platform"}, {Name: "e2e5"}}}
	part, err := lib.DelegateTargetsPart(targets)
	if err != nil {
		t.Fatal(err)
	}
	msg := func(parts ...lib.Part) *lib.Envelope {
		raw, err := json.Marshal(lib.Message{Role: "user", Parts: append([]lib.Part{{Kind: "text", Text: "hi"}}, parts...)})
		if err != nil {
			t.Fatal(err)
		}
		return &lib.Envelope{Payload: raw}
	}

	s := turnDelegateServer(tmpl, true, "/run/turn-1.sock", DefaultDelegateTaskDir, msg(part))
	if s.Env[EnvDelegateSocket] != "/run/turn-1.sock" {
		t.Errorf("socket %q, want the turn's", s.Env[EnvDelegateSocket])
	}
	var gotTargets lib.DelegateTargets
	if err := json.Unmarshal([]byte(s.Env[EnvDelegateTargets]), &gotTargets); err != nil || len(gotTargets.Targets) != 2 || gotTargets.Targets[1].Name != "e2e5" {
		t.Errorf("targets %q (%v), want the turn's two", s.Env[EnvDelegateTargets], err)
	}
	if s := turnDelegateServer(tmpl, true, "/run/turn-2.sock", DefaultDelegateTaskDir, msg()); s.Env[EnvDelegateTargets] != "" {
		t.Errorf("a turn with no part kept a list: %q", s.Env[EnvDelegateTargets])
	}
	if turnDelegateServer(tmpl, false, "/run/turn-3.sock", DefaultDelegateTaskDir, msg(part)) != nil || turnDelegateServer(nil, true, "/run/t.sock", DefaultDelegateTaskDir, msg()) != nil || turnDelegateServer(tmpl, true, "", DefaultDelegateTaskDir, msg()) != nil {
		t.Error("a turn that may not delegate got a server")
	}
	if tmpl.Env[EnvDelegateSocket] != "/run/base.sock" || tmpl.Env[EnvDelegateTargets] == "" {
		t.Errorf("the template was changed: %+v", tmpl.Env)
	}
}

// The grant is exactly the delegate tool's two mcp: rules and nothing wider,
// added once beside the policy's own, with the driver it came from untouched.
func TestWithDelegateGrantAddsExactlyTheDelegateRules(t *testing.T) {
	base := NewCoreAgentDriver(coreagentwire.Policy{Tools: []string{"read_file"}, Allow: []string{"read_file:/workspace/*"}}, nil)
	d, err := withDelegateGrant(base, delegateTemplate("/run/d.sock"))
	if err != nil {
		t.Fatal(err)
	}
	d, err = withDelegateGrant(d, delegateTemplate("/run/d.sock"))
	if err != nil {
		t.Fatal(err)
	}
	name := "mcp:" + persona.ReservedServer + "_" + DelegateToolName
	want := []string{"read_file:/workspace/*", name, name + " *"}
	got := d.(coreAgentDriver).Policy.Allow
	if !slices.Equal(got, want) {
		t.Errorf("allow = %q, want exactly %q", got, want)
	}
	if b := base.(coreAgentDriver).Policy.Allow; !slices.Equal(b, []string{"read_file:/workspace/*"}) {
		t.Errorf("the base driver's allow changed: %q", b)
	}
}

// A scopeClusters part beside the targets reaches the core-agent session's
// delegate server too, as it does Claude Code's (withDelegateTargetsFor),
// and a template's stale page never does.
func TestTurnDelegateServerCarriesTheScopeClustersBesideTheTargets(t *testing.T) {
	tmpl := delegateTemplate("/run/base.sock")
	tmpl.Env[EnvScopeClusters] = `{"count":9}`
	targets, err := lib.DelegateTargetsPart(lib.DelegateTargets{Targets: []lib.DelegateTarget{{Name: "platform"}}})
	if err != nil {
		t.Fatal(err)
	}
	scope, err := lib.ScopeClustersPart(lib.ScopeClusters{Count: 1, Clusters: []lib.ScopeCluster{{Project: "p", Location: "l", Cluster: "c"}}})
	if err != nil {
		t.Fatal(err)
	}
	msg := func(parts ...lib.Part) *lib.Envelope {
		raw, err := json.Marshal(lib.Message{Role: "user", Parts: append([]lib.Part{{Kind: "text", Text: "hi"}}, parts...)})
		if err != nil {
			t.Fatal(err)
		}
		return &lib.Envelope{Payload: raw}
	}
	s := turnDelegateServer(tmpl, true, "/run/t.sock", DefaultDelegateTaskDir, msg(targets, scope))
	var got lib.ScopeClusters
	if err := json.Unmarshal([]byte(s.Env[EnvScopeClusters]), &got); err != nil || got.Count != 1 || len(got.Clusters) != 1 {
		t.Errorf("scope %q (%v), want the turn's page", s.Env[EnvScopeClusters], err)
	}
	if s := turnDelegateServer(tmpl, true, "/run/t.sock", DefaultDelegateTaskDir, msg(targets)); s.Env[EnvScopeClusters] != "" {
		t.Errorf("a turn with no page kept the template's: %q", s.Env[EnvScopeClusters])
	}
}

// A grant that can't render (a server name the toolgrant rules refuse) is an
// error, never a turn run without its grant or with a wider one.
func TestWithDelegateGrantRefusesAServerItCannotRender(t *testing.T) {
	base := NewCoreAgentDriver(coreagentwire.Policy{Tools: []string{"read_file"}}, nil)
	bad := delegateTemplate("/run/d.sock")
	bad.Name = "a2a delegate"
	if _, err := withDelegateGrant(base, bad); err == nil {
		t.Fatal("a server name toolgrant refuses rendered a grant")
	}
}

// A delegating core-agent profile task, as cmd/worker-adapter's
// profileModeConfig sets it up: the persona's own MCP servers (PersonaMCP),
// the per-turn delegate server (DelegateMCP) and no session prompt. A task
// that may delegate gets the persona's servers then the delegate server, with
// the submission's targets, and the delegate tool's grant beside the
// persona's; a task the delegate tool is off for (a via submission) gets the
// persona's servers and grant alone, and the persona's servers are left as
// they were.
func TestACoreAgentProfileTaskGetsTheDelegateServerAndGrantOnlyWhenItMayDelegate(t *testing.T) {
	personaGrant := coreagentwire.Policy{Tools: []string{"read_file"}, Allow: []string{"read_file:/workspace/*"}}
	personaMCP := []persona.MCPServer{relayServer}
	run := func(t *testing.T, taskID string, via bool) coreagentwire.Envelope {
		t.Helper()
		url := startServer(t)
		c := testClient(t, url)
		const profile = "cluster"
		dir := t.TempDir()
		sock := delegateSock(t)
		if via {
			submitWithAuthority(t, c, profile, taskID, "the delegation came back", authorityWithVia(t, c, taskID, profile))
		} else {
			part, err := lib.DelegateTargetsPart(lib.DelegateTargets{Targets: []lib.DelegateTarget{{Name: "tse", Description: "reads one cluster"}}})
			if err != nil {
				t.Fatal(err)
			}
			submitWithParts(t, c, profile, taskID, "read it through tse", part)
		}
		cfg := adapterConfig(url, taskID, profile, recordingCoreAgentStub(t, dir))
		cfg.DelegateSocket = sock
		cfg.Driver = NewCoreAgentDriver(personaGrant, nil)
		cfg.PersonaMCP = personaMCP
		cfg.DelegateMCP = delegateTemplate(sock)
		useRespawnScope(t)
		waitOutcome(t, runAdapter(context.Background(), cfg), 60*time.Second)
		return readEnvelope(t, dir, 1)
	}

	t.Run("may delegate", func(t *testing.T) {
		env := run(t, "task-prof-1", false)
		if len(env.MCP) != 2 || env.MCP[0].Name != relayServer.Name || env.MCP[1].Name != persona.ReservedServer {
			t.Fatalf("servers = %+v, want the persona's then the delegate server", env.MCP)
		}
		var got lib.DelegateTargets
		if err := json.Unmarshal([]byte(env.MCP[1].Env[EnvDelegateTargets]), &got); err != nil || len(got.Targets) != 1 || got.Targets[0].Name != "tse" {
			t.Errorf("the delegate server's targets %q (%v), want the submission's", env.MCP[1].Env[EnvDelegateTargets], err)
		}
		if !hasDelegateAllow(env.Policy) || !slices.Contains(env.Policy.Allow, "read_file:/workspace/*") {
			t.Errorf("allow rules = %v, want the persona's and the delegate tool's", env.Policy.Allow)
		}
		if slices.Contains(env.Instructions, delegatePromptMarker) {
			t.Errorf("a profile turn got a delegate prompt: %q", env.Instructions)
		}
	})
	t.Run("delegate off for the task", func(t *testing.T) {
		env := run(t, "task-prof-2", true)
		if s, g, _ := hasDelegateParts(env); s || g {
			t.Errorf("a via task's delegate parts: server %v, grant %v; want neither", s, g)
		}
		if len(env.MCP) != 1 || env.MCP[0].Name != relayServer.Name || !slices.Contains(env.Policy.Allow, "read_file:/workspace/*") {
			t.Errorf("a via task's servers %+v / allow %v, want the persona's alone", env.MCP, env.Policy.Allow)
		}
	})
	if len(personaMCP) != 1 || personaMCP[0].Name != relayServer.Name || len(personaMCP[0].Env) != len(relayServer.Env) {
		t.Errorf("the persona's servers changed: %+v", personaMCP)
	}
}

// The same delegating core-agent profile task, end to end through
// RunProfileWorker: the worker's Config (cfg := w.cfg per task) carries the
// delegate socket and template to each task's turn, the turn's delegate
// server is built from that task's submission, and the turn's grant is the
// persona's rendered grant with the delegate tool's rule beside it. Two tasks
// on one worker with different targets: each gets only its own, and the
// second's servers and rules match the first's.
func TestADelegatingCoreAgentProfileWorkerGivesEachTaskItsOwnDelegateServerAndGrant(t *testing.T) {
	useRespawnScope(t)
	url := startServer(t)
	d := newFakeDispatcher(t, url)
	dir := t.TempDir()
	sock := delegateSock(t)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg := profileWorkerConfig(t, url, recordingCoreAgentStub(t, dir))
	cfg.Driver = NewCoreAgentDriver(coreagentwire.Policy{Tools: []string{"read_file", "write_file"}, Allow: []string{"write_file:/scratch/*"}}, nil)
	cfg.DelegateSocket = sock
	tmpl := delegateTemplate(sock)
	tmplEnv := maps.Clone(tmpl.Env)
	cfg.DelegateMCP = tmpl
	ln, addr := readyListener(t)
	go func() {
		_ = RunProfileWorker(ctx, cfg, ProfileWorkerConfig{
			Tier: pwTier, ReadyAddr: addr, readyListener: ln, deadlineMargin: time.Second,
			PersonaDir: "../../agents/cluster/persona", Harness: persona.CoreAgent,
			Relay: parityRelay, Workdir: "/scratch",
		})
	}()
	waitReady(t, addr)

	run := func(task, target string) coreagentwire.Envelope {
		t.Helper()
		part, err := lib.DelegateTargetsPart(lib.DelegateTargets{Targets: []lib.DelegateTarget{{Name: target, Description: "reads one cluster"}}})
		if err != nil {
			t.Fatal(err)
		}
		scopePart, err := lib.ScopeProjectsPart(lib.ScopeProjects{Projects: []string{"mgmt-proj", "proj-a"}, Total: 2})
		if err != nil {
			t.Fatal(err)
		}
		d.offer(task, profileSubmissionWithParts(t, task, "read it through "+target, part, scopePart), 5)
		if a := d.nextAccept(5 * time.Second); a.TaskID != task || !a.Accepted {
			t.Fatalf("answer = %+v, want an accept", a)
		}
		d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task})
		if _, final := drainLeases(d, task, 20*time.Second); !final {
			t.Fatalf("%s: no final renewal", task)
		}
		waitState(t, testClient(t, url), pwProfile, task, lib.StateCompleted)
		return readEnvelope(t, dir, runCount(dir))
	}
	check := func(env coreagentwire.Envelope, task, target string) {
		t.Helper()
		var delegates []coreagentwire.MCPServer
		for _, s := range env.MCP {
			if s.Name == persona.ReservedServer {
				delegates = append(delegates, s)
			}
		}
		if len(env.MCP) < 2 || env.MCP[len(env.MCP)-1].Name != persona.ReservedServer || len(delegates) != 1 {
			t.Fatalf("%s: servers %+v, want the persona's then one delegate server", task, env.MCP)
		}
		var got lib.DelegateTargets
		if err := json.Unmarshal([]byte(delegates[0].Env[EnvDelegateTargets]), &got); err != nil || len(got.Targets) != 1 || got.Targets[0].Name != target {
			t.Errorf("%s: the delegate server's targets %q (%v), want only %q", task, delegates[0].Env[EnvDelegateTargets], err, target)
		}
		p := env.Policy
		if !hasDelegateAllow(p) || !slices.Contains(p.Allow, "bash:*") || !slices.Contains(p.Allow, "mcp:developer_knowledge_search_documents") ||
			slices.Contains(p.Tools, "write_file") {
			t.Errorf("%s: policy %+v, want the cluster persona's grant and the delegate tool's rule", task, p)
		}
		seen := map[string]bool{}
		for _, r := range p.Allow {
			if seen[r] {
				t.Errorf("%s: allow rule %q appears twice: %v", task, r, p.Allow)
			}
			seen[r] = true
		}
		if slices.Contains(env.Instructions, "GCP Projects in Scope: mgmt-proj, proj-a.") {
			t.Errorf("%s: profile worker carried session scope projects instruction: %q", task, env.Instructions)
		}
	}
	first := run("task-pw-delegate-1", "tse")
	check(first, "task-pw-delegate-1", "tse")
	second := run("task-pw-delegate-2", "fleet")
	check(second, "task-pw-delegate-2", "fleet")
	if len(second.MCP) != len(first.MCP) || len(second.Policy.Allow) != len(first.Policy.Allow) {
		t.Errorf("the second task's servers (%d) or allow rules (%d) differ from the first's (%d, %d)",
			len(second.MCP), len(second.Policy.Allow), len(first.MCP), len(first.Policy.Allow))
	}
	// Each turn's server is a copy: no task's targets reach the worker's
	// template, which the next task's server is built from.
	if !maps.Equal(tmpl.Env, tmplEnv) {
		t.Errorf("the delegate template's env changed under the tasks: %v, was %v", tmpl.Env, tmplEnv)
	}
}
