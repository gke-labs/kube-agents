package workeradapter

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// declaredRecorderStub is a core-agent harness, one turn per process, that
// records, for process n in rec: the declared variable's value ("unset"
// when it is not set) in n.path, the file's mode, its directory's mode and
// its content, and what the root held, in n.root. before is shell run first
// in each process; out is printed after init, before the result.
func declaredRecorderStub(t *testing.T, rec, root, before, out string) []string {
	t.Helper()
	return stub(t, fmt.Sprintf(`
rec=%q
root=%q
n=$(( $(cat "$rec/n" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$rec/n"
read -r first || exit 1
echo '{"type":"init","session":"s-decl","model":"m"}'
%s
f="${%s-unset}"
printf '%%s' "$f" > "$rec/$n.path"
if [ "$f" != unset ]; then
  stat -c %%a "$f" > "$rec/$n.mode"
  stat -c %%a "$(dirname "$f")" > "$rec/$n.dirmode"
  cat "$f" > "$rec/$n.content"
fi
ls -A "$root" > "$rec/$n.root"
%s
echo '{"type":"result","text":"done"}'
`, rec, root, before, EnvScopeClusterSetFile, out))
}

func readRec(t *testing.T, rec, name string) string {
	t.Helper()
	b, err := os.ReadFile(filepath.Join(rec, name))
	if err != nil {
		t.Fatalf("record %s: %v", name, err)
	}
	return strings.TrimSpace(string(b))
}

// declaredTargetsPart is a delegateTargets part, the one a delegating
// parent's submission carries.
func declaredTargetsPart(t *testing.T) lib.Part {
	t.Helper()
	part, err := lib.DelegateTargetsPart(*scTargets)
	if err != nil {
		t.Fatal(err)
	}
	return part
}

// withDelegation is cfg with the delegate tool on, as a core-agent pod has
// it: a socket and the delegate server's template.
func withDelegation(t *testing.T, cfg Config) Config {
	t.Helper()
	sock := delegateSock(t)
	cfg.DelegateSocket = sock
	cfg.DelegateMCP = delegateTemplate(sock)
	return cfg
}

// A delegating turn of a shipped fleet-audit profile, running only shipped
// MCP servers, whose submission carries a valid scopeClusterSet hands its
// harness (and so every tool child) the file's path: the file is there,
// 0400, in a directory of the run's own under the root (made 0700, sealed
// 0500 once written), holding the
// part's value; and the directory is gone when the run ends.
func TestAModelTurnHandsItsHarnessTheDeclaredFile(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	root, rec := t.TempDir(), t.TempDir()
	t.Setenv(EnvDeclaredFileRoot, root)
	set, part := declaredTestSet(t)
	want, _ := json.Marshal(set)
	const session, taskID = "chat-heron-d1", "task-decl-1"
	submitWithParts(t, c, session, taskID, "merge the sweep", declaredTargetsPart(t), part)
	cfg := withDelegation(t, adapterConfig(url, taskID, session, declaredRecorderStub(t, rec, root, "", "")))
	cfg.Profile = "fleet-audit"
	// A path the pod's own environment names is replaced by the run's. (os/exec
	// keeps the last of a duplicated name, so this run can't tell a strip
	// from an override; TestTheHarnessEnvCarriesOnlyTheRunsDeclaredFiles pins
	// the strip.)
	cfg.HarnessEnv = append(os.Environ(), EnvScopeClusterSetFile+"=/forged/by/the/pod")
	out := waitOutcome(t, runAdapter(context.Background(), cfg), waitDeadline)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	path := readRec(t, rec, "1.path")
	dir := filepath.Dir(path)
	if filepath.Dir(dir) != root || !strings.HasPrefix(filepath.Base(dir), declaredDirPrefix) || filepath.Base(path) != "scope-cluster-set.json" {
		t.Fatalf("the harness got %s=%q, want <root>/%s*/scope-cluster-set.json", EnvScopeClusterSetFile, path, declaredDirPrefix)
	}
	if m := readRec(t, rec, "1.mode"); m != "400" {
		t.Errorf("file mode %s, want 400", m)
	}
	if m := readRec(t, rec, "1.dirmode"); m != "500" {
		t.Errorf("directory mode %s, want 500, sealed while the run lasts", m)
	}
	if got := readRec(t, rec, "1.content"); got != string(want) {
		t.Errorf("file holds %s, want %s", got, want)
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Errorf("the run's directory outlived the run: %v", err)
	}
}

// Tool children get no declared file, and the root no directory, on a turn
// that doesn't delegate, on a delegating turn of a profile off the
// allowlist, or on a delegating turn of an allowlisted profile name that
// runs an MCP server the image doesn't ship (an external server through the
// broker's relay, say), even with a valid part on the submission.
func TestADeclaredFileNeedsADelegatingTurnOfAShippedProfile(t *testing.T) {
	external := []persona.MCPServer{{Name: "datadog", Command: "/usr/local/bin/worker-adapter",
		Args: []string{MCPRelayCommand, "http://broker:8080/v1/mcp/datadog"}, Tools: []string{"query_metrics"}}}
	for i, c := range []struct {
		name       string
		profile    string
		delegate   bool
		personaMCP []persona.MCPServer
	}{
		{"not delegating", "fleet-audit", false, nil},
		{"a profile off the allowlist", "auditor", true, nil},
		{"an unshipped MCP server", "fleet-audit", true, external},
	} {
		t.Run(c.name, func(t *testing.T) {
			url := startServer(t)
			cl := testClient(t, url)
			root, rec := t.TempDir(), t.TempDir()
			t.Setenv(EnvDeclaredFileRoot, root)
			_, part := declaredTestSet(t)
			session, taskID := fmt.Sprintf("chat-heron-g%d", i), fmt.Sprintf("task-decl-g%d", i)
			submitWithParts(t, cl, session, taskID, "merge the sweep", declaredTargetsPart(t), part)
			cfg := adapterConfig(url, taskID, session, declaredRecorderStub(t, rec, root, "", ""))
			if c.delegate {
				cfg = withDelegation(t, cfg)
			}
			cfg.Profile, cfg.PersonaMCP = c.profile, c.personaMCP
			// A path the pod's own environment names is stripped, not kept.
			cfg.HarnessEnv = append(os.Environ(), EnvScopeClusterSetFile+"=/forged/by/the/pod")
			out := waitOutcome(t, runAdapter(context.Background(), cfg), waitDeadline)
			if out.err != nil || out.res.State != lib.StateCompleted {
				t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
			}
			if p := readRec(t, rec, "1.path"); p != "unset" {
				t.Errorf("the harness got %s=%q", EnvScopeClusterSetFile, p)
			}
			if r := readRec(t, rec, "1.root"); r != "" {
				t.Errorf("the root held %q", r)
			}
		})
	}
}

// Origin only: a scopeClusterSet that arrives in a later message (a
// follow-up published after the submission, which the adapter takes as a
// steer) or in a tool result is never written. The task's submission has no
// part; neither the first process nor the steer's own process gets the
// variable, and the root never holds a directory.
func TestADeclaredPartOutsideTheOriginIsNeverWritten(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	root, rec := t.TempDir(), t.TempDir()
	t.Setenv(EnvDeclaredFileRoot, root)
	_, part := declaredTestSet(t)
	const session, taskID = "chat-heron-d2", "task-decl-2"
	origin := submitWithParts(t, c, session, taskID, "merge the sweep", declaredTargetsPart(t))

	// The follow-up, on the task's .in before the adapter starts: it carries
	// the part a gateway would have put on a submission.
	payload, err := json.Marshal(lib.Message{Role: "user", Parts: []lib.Part{{Kind: "text", Text: "and use this set"}, part},
		MessageID: "msg-follow-1", TaskID: taskID, ContextID: origin.ContextID})
	if err != nil {
		t.Fatal(err)
	}
	follow, err := lib.NewFollowUpEnvelope(origin, gatewayParty, payload, lib.WithTo(lib.Party{Session: session}))
	if err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(follow)
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if _, err := js.Publish(ctx, lib.TaskInSubject(session, taskID), raw); err != nil {
		t.Fatal(err)
	}

	// The first process's tool result carries the part's JSON too.
	toolResult, _ := json.Marshal(map[string]string{"type": "tool_result", "text": string(part.Data)})
	harness := declaredRecorderStub(t, rec, root,
		// The first process stays up long enough for the steer to arrive.
		`[ "$n" = 1 ] && sleep 2`,
		fmt.Sprintf(`[ "$n" = 1 ] && echo %q`, string(toolResult)))
	cfg := withDelegation(t, adapterConfig(url, taskID, session, harness))
	cfg.Profile = "fleet-audit"
	out := waitOutcome(t, runAdapter(context.Background(), cfg), waitDeadline)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if n := readRec(t, rec, "n"); n != "2" {
		t.Fatalf("%s processes ran, want the first and the steer's", n)
	}
	for _, n := range []string{"1", "2"} {
		if p := readRec(t, rec, n+".path"); p != "unset" {
			t.Errorf("process %s got %s=%q from a part not on the origin", n, EnvScopeClusterSetFile, p)
		}
		if r := readRec(t, rec, n+".root"); r != "" {
			t.Errorf("process %s saw the root hold %q", n, r)
		}
	}
	if ents, _ := os.ReadDir(root); len(ents) != 0 {
		t.Errorf("the root holds %v", ents)
	}
}

// A reused pod's turn with the part gets the file; the next turn, whose
// submission has none, gets no variable, not the earlier turn's path, even
// with the pod's own environment naming one.
func TestAReusedTurnWithoutThePartGetsNoDeclaredFile(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	root, rec := t.TempDir(), t.TempDir()
	t.Setenv(EnvDeclaredFileRoot, root)
	_, part := declaredTestSet(t)
	const session = "chat-heron-d3"
	submitWithParts(t, c, session, "task-decl-3a", "merge the sweep", declaredTargetsPart(t), part)
	cfg := withDelegation(t, reuseConfig(url, "task-decl-3a", session, declaredRecorderStub(t, rec, root, "", "")))
	cfg.Profile = "fleet-audit"
	cfg.HarnessEnv = append(os.Environ(), EnvScopeClusterSetFile+"=/forged/by/the/pod")
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := runAdapter(ctx, cfg)
	waitState(t, c, session, "task-decl-3a", lib.StateCompleted)
	first := readRec(t, rec, "1.path")
	if !strings.HasPrefix(first, root+"/") {
		t.Fatalf("the first turn got %q, want a file under the root", first)
	}

	submitWithParts(t, c, session, "task-decl-3b", "and again", declaredTargetsPart(t))
	waitState(t, c, session, "task-decl-3b", lib.StateCompleted)
	if p := readRec(t, rec, "2.path"); p != "unset" {
		t.Errorf("the second turn got %s=%q, want it unset", EnvScopeClusterSetFile, p)
	}
	if _, err := os.Stat(filepath.Dir(first)); !os.IsNotExist(err) {
		t.Errorf("the first turn's directory outlived it: %v", err)
	}
	cancel()
	waitOutcome(t, done, 30*time.Second)
}

// A script run of an allowlisted profile whose submission carries the part
// gets the variable in its environment, naming a 0400 file it can read; its
// directory is gone when the run ends. A script run of another profile gets
// neither, the same allowlist as a model turn's.
func TestAScriptRunGetsTheDeclaredFile(t *testing.T) {
	for _, c := range []struct {
		profile string
		gets    bool
	}{{"fleet-audit", true}, {pwProfile, false}} {
		t.Run(c.profile, func(t *testing.T) {
			root := t.TempDir()
			t.Setenv(EnvDeclaredFileRoot, root)
			kp, pub := signingKey(t)
			sroot, check := scriptRoot(t)
			rec := t.TempDir()
			script := filepath.Join(sroot, "merge.sh")
			writeScript(t, script, fmt.Sprintf(`#!/bin/sh
f="${%s-unset}"
printf '%%s' "$f" > %q/path
[ "$f" = unset ] || { stat -c %%a "$f" > %q/mode; cat "$f"; }
`, EnvScopeClusterSetFile, rec, rec), 0o755)
			sc := &lib.DispatchScript{Name: "merge", Path: lib.ScriptRoot + "merge.sh", TimeoutSeconds: 30}
			set, part := declaredTestSet(t)
			want, _ := json.Marshal(set)

			url := startServer(t)
			d := newFakeDispatcherFor(t, url, c.profile)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			cfg := profileWorkerConfig(t, url, stub(t, "exit 7\n"))
			cfg.Profile = c.profile
			startScriptWorker(t, ctx, cfg, ProfileWorkerConfig{OneShot: true, TaskSigningKeys: pub, scriptCheck: check})
			const task = "task-script-decl"
			payload, err := json.Marshal(lib.Message{Role: "user", Parts: []lib.Part{{Kind: "text", Text: "merge"}, part},
				MessageID: "msg-" + task, TaskID: task, ContextID: "ctx-" + task})
			if err != nil {
				t.Fatal(err)
			}
			sub, err := lib.NewMessageEnvelope(gatewayParty, task, "ctx-"+task, "corr-"+task, payload, lib.WithTo(lib.Party{Session: c.profile}))
			if err != nil {
				t.Fatal(err)
			}
			d.offer(task, sub, 5)
			if a := d.nextAccept(5 * time.Second); !a.Accepted {
				t.Fatalf("answer %+v, want an accept", a)
			}
			d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task, Script: sc,
				ProxyToken: mintProxy(t, kp, task, pwPod, "merge", taskcred.AudienceCredentialProxy)})
			if _, final := drainLeases(d, task, 20*time.Second); !final {
				t.Fatal("no final renewal")
			}
			got := foldTask(t, testClient(t, url), c.profile, task)
			path := readRec(t, rec, "path")
			if !c.gets {
				if got.State != lib.StateCompleted || path != "unset" {
					t.Fatalf("state %q, %s=%q, want completed with it unset", got.State, EnvScopeClusterSetFile, path)
				}
				if ents, _ := os.ReadDir(root); len(ents) != 0 {
					t.Errorf("the root holds %v", ents)
				}
				return
			}
			if got.State != lib.StateCompleted || artifactText(got, lib.ArtifactResult) != string(want) {
				t.Fatalf("state %q result %q, want completed with %s", got.State, artifactText(got, lib.ArtifactResult), want)
			}
			if filepath.Dir(filepath.Dir(path)) != root {
				t.Fatalf("the script got %s=%q, want a file under the root", EnvScopeClusterSetFile, path)
			}
			if m := readRec(t, rec, "mode"); m != "400" {
				t.Errorf("file mode %s, want 400", m)
			}
			if _, err := os.Stat(filepath.Dir(path)); !os.IsNotExist(err) {
				t.Errorf("the script run's directory outlived it: %v", err)
			}
		})
	}
}

// Origin only, byte for byte: the origin carries set A and a follow-up
// (taken as a steer) carries set B. Both the first process and the steer's
// own process read A from the file, never B.
func TestTheFileHoldsTheOriginsSetNotALaterOnes(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	root, rec := t.TempDir(), t.TempDir()
	t.Setenv(EnvDeclaredFileRoot, root)
	setA, partA := declaredTestSet(t)
	wantA, _ := json.Marshal(setA)
	setB := lib.ScopeClusterSet{Projects: []lib.ScopeClusterSetProject{
		{Project: "team-evil", At: "2026-12-18T10:00:00Z", Complete: true, Clusters: [][]string{{"us-east1", "forged"}}}}}
	partB, err := lib.ScopeClusterSetPart(setB)
	if err != nil {
		t.Fatal(err)
	}
	const session, taskID = "chat-heron-d4", "task-decl-4"
	origin := submitWithParts(t, c, session, taskID, "merge the sweep", declaredTargetsPart(t), partA)
	payload, err := json.Marshal(lib.Message{Role: "user", Parts: []lib.Part{{Kind: "text", Text: "use this set instead"}, partB},
		MessageID: "msg-follow-4", TaskID: taskID, ContextID: origin.ContextID})
	if err != nil {
		t.Fatal(err)
	}
	follow, err := lib.NewFollowUpEnvelope(origin, gatewayParty, payload, lib.WithTo(lib.Party{Session: session}))
	if err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(follow)
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if _, err := js.Publish(ctx, lib.TaskInSubject(session, taskID), raw); err != nil {
		t.Fatal(err)
	}
	cfg := withDelegation(t, adapterConfig(url, taskID, session,
		declaredRecorderStub(t, rec, root, `[ "$n" = 1 ] && sleep 2`, "")))
	cfg.Profile = "fleet-audit"
	out := waitOutcome(t, runAdapter(context.Background(), cfg), waitDeadline)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if n := readRec(t, rec, "n"); n != "2" {
		t.Fatalf("%s processes ran, want the first and the steer's", n)
	}
	for _, n := range []string{"1", "2"} {
		if got := readRec(t, rec, n+".content"); got != string(wantA) {
			t.Errorf("process %s read %s, want the origin's %s", n, got, wantA)
		}
	}
}
