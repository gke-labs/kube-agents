package workeradapter

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

// A script run's delegate socket (scriptdelegate.go), driven through the
// adapter's own run of a script task: the script is a file under a test
// script root, and the test binary stands in for its client
// (scriptDelegateHelper), dialing the socket the script was told.

// scriptDelegateHelperEnv names the helper's plan file. TestMain runs the
// helper instead of the tests when it is set.
const scriptDelegateHelperEnv = "SCRIPT_DELEGATE_HELPER_PLAN"

// scriptDelegatePlan is what the helper does: each step waits for its gate
// file when it names one, sends its request on the socket, and appends the
// reply to out as one line.
type scriptDelegatePlan struct {
	Out   string               `json:"out"`
	Steps []scriptDelegateStep `json:"steps"`
}

type scriptDelegateStep struct {
	Gate    string          `json:"gate,omitempty"`
	Request json.RawMessage `json:"request"`
}

// scriptDelegateHelper plays a plan as a script's client would, and exits
// non-zero, saying so, when it has no socket.
func scriptDelegateHelper(planPath string) int {
	raw, err := os.ReadFile(planPath)
	if err != nil {
		return 2
	}
	var plan scriptDelegatePlan
	if json.Unmarshal(raw, &plan) != nil {
		return 2
	}
	sock := os.Getenv(EnvDelegateSocket)
	if sock == "" {
		fmt.Fprintln(os.Stderr, "no delegate socket")
		return 3
	}
	out, err := os.OpenFile(plan.Out, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		return 2
	}
	defer out.Close()
	for _, st := range plan.Steps {
		if st.Gate != "" {
			deadline := time.Now().Add(waitDeadline)
			for {
				if _, err := os.Stat(st.Gate); err == nil {
					break
				}
				if time.Now().After(deadline) {
					return 4
				}
				time.Sleep(20 * time.Millisecond)
			}
		}
		c, err := net.Dial("unix", sock)
		if err != nil {
			return 5
		}
		_, _ = c.Write(st.Request)
		reply, _ := io.ReadAll(c)
		_ = c.Close()
		_, _ = out.Write(append(bytes.TrimSpace(reply), '\n'))
	}
	return 0
}

// scriptDelegateRig is one script task's bus, scratch and config: the pod
// started with delegates on, its profile scriptsOnly.
type scriptDelegateRig struct {
	url, addressee, taskID string
	c                      *lib.Client
	// root is the config's ScriptDelegateRoot; dir holds the test's own files.
	root, dir string
	cfg       Config
}

func newScriptDelegateRig(t *testing.T, name string) *scriptDelegateRig {
	t.Helper()
	url := startServer(t)
	// Short, under the system temp dir: a unix socket's path is at most 108
	// bytes, and a test's own temp dir can be longer.
	root, err := os.MkdirTemp("", "sd")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(root) })
	r := &scriptDelegateRig{url: url, addressee: "helpers-" + name, taskID: "task-sd-" + name, c: testClient(t, url), root: root, dir: t.TempDir()}
	r.cfg = adapterConfig(url, r.taskID, r.addressee, stub(t, "exit 7\n"))
	r.cfg.DelegateSocket = filepath.Join(root, "model.sock")
	r.cfg.ProfileScriptsOnly = true
	r.cfg.ScriptDelegateRoot = root
	r.cfg.TaskDeadline = 2 * time.Minute
	return r
}

func (r *scriptDelegateRig) path(name string) string { return filepath.Join(r.dir, name) }

// submit publishes the script run's submission with parts, under authority
// (the task's own capability when nil).
func (r *scriptDelegateRig) submit(t *testing.T, authority json.RawMessage, parts ...lib.Part) *lib.Envelope {
	t.Helper()
	if authority == nil {
		authority = authorityFor(t, mintFor(t, r.c, r.taskID, r.addressee))
	}
	payload, err := json.Marshal(lib.Message{Role: "user", Parts: append([]lib.Part{{Kind: "text", Text: "run the sweep"}}, parts...),
		MessageID: "msg-" + r.taskID, TaskID: r.taskID, ContextID: "ctx-" + r.taskID})
	if err != nil {
		t.Fatal(err)
	}
	env, err := lib.NewMessageEnvelope(gatewayParty, r.taskID, "ctx-"+r.taskID, "corr-"+r.taskID, payload,
		lib.WithTo(lib.Party{Session: r.addressee}), lib.WithAuthority(authority))
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := r.c.Publish(ctx, lib.TaskInSubject(r.addressee, r.taskID), env); err != nil {
		t.Fatal(err)
	}
	return env
}

// script writes body as a script under a test script root, resolves it with
// the script mode's own file check, and returns it cleared to run with the
// environment scriptEnv gives origin, bound to timeout.
func (r *scriptDelegateRig) script(t *testing.T, origin *lib.Envelope, body string, mode os.FileMode, timeout time.Duration) *scriptRun {
	t.Helper()
	root, check := scriptRoot(t)
	writeScript(t, filepath.Join(root, "sweep.sh"), body, mode)
	path, err := check.resolve(lib.ScriptRoot + "sweep.sh")
	if err != nil {
		t.Fatal(err)
	}
	env, err := scriptEnv(origin, func(k string) string {
		if k == "PATH" {
			return os.Getenv("PATH")
		}
		return ""
	})
	if err != nil {
		t.Fatal(err)
	}
	return &scriptRun{name: "sweep", path: path, env: env, timeout: timeout}
}

// helperScript is a script that runs the helper with steps.
func (r *scriptDelegateRig) helperScript(t *testing.T, origin *lib.Envelope, timeout time.Duration, steps ...scriptDelegateStep) *scriptRun {
	t.Helper()
	plan := r.path("plan.json")
	raw, err := json.Marshal(scriptDelegatePlan{Out: r.path("replies"), Steps: steps})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(plan, raw, 0o600); err != nil {
		t.Fatal(err)
	}
	bin, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	return r.script(t, origin, fmt.Sprintf("#!/bin/sh\nexport %s='%s'\nexec '%s'\n", scriptDelegateHelperEnv, plan, bin), 0o755, timeout)
}

// run runs the script task as a profile worker does: dispatched, the script
// in place of a harness. abandon may be nil.
func (r *scriptDelegateRig) run(ctx context.Context, sr *scriptRun, abandon chan string) <-chan runOutcome {
	done := make(chan runOutcome, 1)
	cfg := r.cfg
	go func() {
		cfg.applyDefaults()
		b, closeBus, err := dialBus(ctx, cfg)
		if err != nil {
			done <- runOutcome{err: err}
			return
		}
		defer closeBus()
		a := newTaskAdapter(cfg, b)
		a.dispatched = true
		a.abandon = abandon
		origin, seq, err := a.fetchOrigin(ctx)
		if err != nil {
			done <- runOutcome{err: err}
			return
		}
		out := a.execute(ctx, origin, seq, turnPlan{script: sr})
		done <- runOutcome{out.res, out.err}
	}()
	return done
}

// replies waits for n replies from the helper and returns them. Only lines
// ended by their newline count: the helper writes each reply and its newline
// in one write, and a read can land inside a long one.
func (r *scriptDelegateRig) replies(t *testing.T, n int) []lib.ScriptDelegateReply {
	t.Helper()
	deadline := time.Now().Add(waitDeadline)
	for {
		raw, _ := os.ReadFile(r.path("replies"))
		complete := string(raw)
		if i := strings.LastIndexByte(complete, '\n'); i >= 0 {
			complete = complete[:i]
		} else {
			complete = ""
		}
		lines := strings.Split(complete, "\n")
		if complete != "" && len(lines) >= n {
			out := make([]lib.ScriptDelegateReply, len(lines))
			for i, l := range lines {
				if err := json.Unmarshal([]byte(l), &out[i]); err != nil {
					t.Fatalf("reply %d %q: %v", i+1, l, err)
				}
			}
			return out
		}
		if time.Now().After(deadline) {
			t.Fatalf("the helper sent %d replies, want %d: %q", len(lines), n, raw)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// open touches a gate file.
func (r *scriptDelegateRig) open(t *testing.T, gate string) {
	t.Helper()
	if err := os.WriteFile(r.path(gate), nil, 0o600); err != nil {
		t.Fatal(err)
	}
}

// delegations is every delegate artifact the task published, decoded.
func (r *scriptDelegateRig) delegations(t *testing.T) []lib.DelegateRequest {
	t.Helper()
	var out []lib.DelegateRequest
	for _, ev := range replayEvents(t, r.url, r.addressee, r.taskID) {
		var u lib.ArtifactUpdate
		if ev.Kind != lib.KindArtifactUpdate || json.Unmarshal(ev.Payload, &u) != nil || u.Artifact.Name != lib.ArtifactDelegate {
			continue
		}
		for _, p := range u.Artifact.Parts {
			req, err := lib.ParseDelegateRequest(p.Data)
			if err != nil {
				t.Fatalf("the delegate artifact %s doesn't parse: %v", p.Data, err)
			}
			out = append(out, req)
		}
	}
	return out
}

// waitDelegations waits for n delegate artifacts.
func (r *scriptDelegateRig) waitDelegations(t *testing.T, n int) []lib.DelegateRequest {
	t.Helper()
	deadline := time.Now().Add(waitDeadline)
	for {
		if got := r.delegations(t); len(got) >= n {
			return got
		}
		if time.Now().After(deadline) {
			t.Fatalf("the task published fewer than %d delegations", n)
		}
		time.Sleep(50 * time.Millisecond)
	}
}

// rootEntries is what is left in the delegate root.
func (r *scriptDelegateRig) rootEntries(t *testing.T) []string {
	t.Helper()
	entries, err := os.ReadDir(r.root)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, e := range entries {
		names = append(names, e.Name())
	}
	return names
}

// helpersClusterTargets is a script run's advertisement: script children
// on, helpers-cluster offering stall-scan, width and rounds as given.
func helpersClusterTargets(width, rounds int) lib.DelegateTargets {
	return lib.DelegateTargets{ScriptChildren: true, WidthMax: width, RoundsMax: rounds, Targets: []lib.DelegateTarget{
		{Name: "helpers-cluster", ScriptsOnly: true, Scripts: []string{"stall-scan"}},
		{Name: "scanner", Scripts: []string{"drift-record"}},
	}}
}

func targetsPart(t *testing.T, targets lib.DelegateTargets) lib.Part {
	t.Helper()
	p, err := lib.DelegateTargetsPart(targets)
	if err != nil {
		t.Fatal(err)
	}
	return p
}

func requestJSON(t *testing.T, req lib.ScriptDelegateRequest) json.RawMessage {
	t.Helper()
	raw, err := json.Marshal(req)
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

func sweepEntry(cluster string) lib.DelegateTask {
	return lib.DelegateTask{Addressee: "helpers-cluster", Script: "stall-scan",
		Parameters: map[string]string{"project": "p1", "location": "us-east1", "cluster": cluster}}
}

func delegateStep(t *testing.T, gate string, entries ...lib.DelegateTask) scriptDelegateStep {
	t.Helper()
	req := lib.DelegateRequest{Tasks: entries}
	if len(entries) == 1 {
		e := entries[0]
		req = lib.DelegateRequest{Addressee: e.Addressee, Text: e.Text, Script: e.Script, Parameters: e.Parameters}
	}
	return scriptDelegateStep{Gate: gate, Request: requestJSON(t, lib.ScriptDelegateRequest{DelegateRequest: req})}
}

func waitStep(t *testing.T, gate string) scriptDelegateStep {
	t.Helper()
	return scriptDelegateStep{Gate: gate, Request: requestJSON(t, lib.ScriptDelegateRequest{Kind: lib.ScriptDelegateKindWait})}
}

func refusalPart(t *testing.T, r lib.DelegationRefusal) lib.Part {
	t.Helper()
	p, err := lib.DelegationRefusalPart(r)
	if err != nil {
		t.Fatal(err)
	}
	return p
}

// The socket is offered only when every gate holds: a script run, on a pod
// started with delegates on, whose profile is scriptsOnly, and which isn't a
// gateway-minted child. Then, and only then, the script's environment gains
// the socket and the targets file, the directory holding them is 0700 under
// the workdir, both are 0600, the file holds the submission's targets and
// scope parts, and the rest of the environment is scriptEnv's.
func TestAScriptRunGetsItsDelegateSocketOnlyWhenEveryGateHolds(t *testing.T) {
	scope := lib.ScopeClusters{Count: 1, Clusters: []lib.ScopeCluster{{Project: "p1", Location: "us-east1", Cluster: "prod"}}}
	for _, tc := range []struct {
		name  string
		tweak func(*Config)
		child bool
		batch bool
		want  bool
	}{
		{name: "every gate holds", want: true},
		{name: "the pod was started with delegates off", tweak: func(c *Config) { c.DelegateSocket = "" }},
		{name: "the profile is not scriptsOnly", tweak: func(c *Config) { c.ProfileScriptsOnly = false }},
		{name: "the task is a gateway-minted child", child: true},
		{name: "the task is a batch child", batch: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := newScriptDelegateRig(t, fmt.Sprintf("gate%d", len(tc.name)))
			if tc.tweak != nil {
				tc.tweak(&r.cfg)
			}
			var authority json.RawMessage
			if tc.child {
				authority = authorityWithVia(t, r.c, r.taskID, r.addressee)
			}
			scopePart, err := lib.ScopeClustersPart(scope)
			if err != nil {
				t.Fatal(err)
			}
			targets := helpersClusterTargets(4, 1)
			origin := r.submit(t, authority, targetsPart(t, targets), scopePart)
			sr := r.script(t, origin, `#!/bin/sh
env > '`+r.path("env")+`'
if [ -n "$A2A_DELEGATE_SOCKET" ]; then
  stat -c '%a %F' "$(dirname "$A2A_DELEGATE_SOCKET")" "$A2A_DELEGATE_SOCKET" "$KA_DELEGATE_TARGETS_FILE" > '`+r.path("modes")+`'
  cat "$KA_DELEGATE_TARGETS_FILE" > '`+r.path("targets")+`'
fi
echo swept
`, 0o755, 30*time.Second)
			sr.batch = tc.batch
			out := waitOutcome(t, r.run(context.Background(), sr, nil), 45*time.Second)
			if out.err != nil || out.res.State != lib.StateCompleted {
				t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
			}
			raw, err := os.ReadFile(r.path("env"))
			if err != nil {
				t.Fatal(err)
			}
			got := map[string]string{}
			for _, l := range strings.Split(strings.TrimSpace(string(raw)), "\n") {
				k, v, _ := strings.Cut(l, "=")
				got[k] = v
			}
			// What the shell itself sets, which no environment the worker
			// builds can keep out.
			for _, k := range []string{"PWD", "SHLVL", "_", "OLDPWD"} {
				delete(got, k)
			}
			for _, kv := range sr.env {
				k, v, _ := strings.Cut(kv, "=")
				if got[k] != v {
					t.Errorf("the script's %s is %q, want scriptEnv's %q", k, got[k], v)
				}
				delete(got, k)
			}
			// Every script is told its deadline, delegating or not.
			if _, err := strconv.ParseInt(got[scriptDeadlineEnv], 10, 64); err != nil {
				t.Errorf("the script's %s is %q, want unix seconds", scriptDeadlineEnv, got[scriptDeadlineEnv])
			}
			delete(got, scriptDeadlineEnv)
			sock, file := got[EnvDelegateSocket], got[lib.EnvScriptDelegateTargetsFile]
			delete(got, EnvDelegateSocket)
			delete(got, lib.EnvScriptDelegateTargetsFile)
			if len(got) != 0 {
				t.Errorf("the script's environment has more than scriptEnv's, its deadline and the delegate pair: %v", got)
			}
			if !tc.want {
				if sock != "" || file != "" {
					t.Fatalf("the script was given %s=%q and %s=%q; want neither", EnvDelegateSocket, sock, lib.EnvScriptDelegateTargetsFile, file)
				}
				return
			}
			dir := filepath.Dir(sock)
			if filepath.Dir(dir) != r.root || !strings.HasPrefix(filepath.Base(dir), scriptDelegateDirPattern) || filepath.Dir(file) != dir {
				t.Errorf("socket %s and targets file %s, want both in a fresh directory under %s", sock, file, r.root)
			}
			modes, err := os.ReadFile(r.path("modes"))
			if err != nil {
				t.Fatal(err)
			}
			if want := "700 directory\n600 socket\n600 regular file\n"; string(modes) != want {
				t.Errorf("modes %q, want %q", modes, want)
			}
			var held lib.ScriptDelegateTargets
			raw, err = os.ReadFile(r.path("targets"))
			if err != nil {
				t.Fatal(err)
			}
			if err := json.Unmarshal(raw, &held); err != nil {
				t.Fatal(err)
			}
			if held.DelegateTargets == nil || !reflect.DeepEqual(*held.DelegateTargets, targets) || held.ScopeClusters == nil || !reflect.DeepEqual(held.ScopeClusters.Clusters, scope.Clusters) {
				t.Errorf("the targets file holds %s, want the submission's targets and scope", raw)
			}
			if _, err := os.Stat(dir); !os.IsNotExist(err) {
				t.Errorf("the delegate directory %s outlived the task: %v", dir, err)
			}
		})
	}
}

// The only value that turns the gate on is the operator's literal "true".
func TestOnlyTheOperatorsLiteralTrueMarksAProfileScriptsOnly(t *testing.T) {
	for value, want := range map[string]bool{"true": true, "": false, "false": false, "1": false, "TRUE": false, "yes": false, " true": false} {
		getenv := func(name string) string {
			if name == "A2A_PROFILE_SCRIPTS_ONLY" {
				return value
			}
			return ""
		}
		if got := ProfileScriptsOnly(getenv); got != want {
			t.Errorf("A2A_PROFILE_SCRIPTS_ONLY=%q reads as scriptsOnly %v, want %v", value, got, want)
		}
	}
}

// The operator, a separate module, renders the entry under its own two
// constants: the name and the value in its source are the worker's.
func TestTheOperatorRendersTheWorkersScriptsOnlyEntry(t *testing.T) {
	src, err := os.ReadFile(filepath.Join("..", "..", "k8s-operator", "internal", "controller", "agentprofile_pool.go"))
	if err != nil {
		t.Fatal(err)
	}
	for constant, want := range map[string]string{
		"profileWorkerScriptsOnlyEnv": lib.EnvProfileScriptsOnly,
		"profileWorkerScriptsOnlyOn":  profileScriptsOnlyOn,
	} {
		m := regexp.MustCompile(`(?m)^\s*` + constant + `\s*=\s*"([^"]*)"$`).FindSubmatch(src)
		if m == nil {
			t.Errorf("the operator's source has no constant %s with a string value", constant)
			continue
		}
		if got := string(m[1]); got != want {
			t.Errorf("the operator's %s is %q, and the worker's is %q", constant, got, want)
		}
	}
}

// The directory and the socket are gone once the task ends, however the
// script ended: on its own, killed mid-run, at its bound, on a cancel, an
// abandon or the worker's SIGTERM, or when it couldn't start.
func TestAScriptsDelegateDirectoryIsRemovedHoweverTheScriptEnds(t *testing.T) {
	for _, tc := range []struct {
		name    string
		body    string
		mode    os.FileMode
		timeout time.Duration
		// end ends the running script, given its pid; nil lets it end.
		end  func(t *testing.T, r *scriptDelegateRig, pid int, cancel context.CancelFunc, abandon chan string)
		want func(Result) bool
	}{
		{name: "exit0", body: "exit 0\n", want: func(r Result) bool { return r.State == lib.StateCompleted }},
		{name: "exit3", body: "exit 3\n", want: func(r Result) bool { return r.State == lib.StateFailed }},
		{name: "sigkill", body: "exec sleep 30\n", end: func(t *testing.T, _ *scriptDelegateRig, pid int, _ context.CancelFunc, _ chan string) {
			if err := syscall.Kill(pid, syscall.SIGKILL); err != nil {
				t.Fatal(err)
			}
		}, want: func(r Result) bool { return r.State == lib.StateFailed }},
		{name: "timeout", body: "exec sleep 30\n", timeout: time.Second, want: func(r Result) bool { return r.State == lib.StateFailed }},
		{name: "cancel", body: "exec sleep 30\n", end: func(t *testing.T, r *scriptDelegateRig, _ int, _ context.CancelFunc, _ chan string) {
			env, err := lib.NewCancelEnvelope(gatewayParty, r.taskID, "ctx-"+r.taskID, "corr-"+r.taskID, lib.WithTo(lib.Party{Session: r.addressee}))
			if err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			if err := r.c.Publish(ctx, lib.TaskInSubject(r.addressee, r.taskID), env); err != nil {
				t.Fatal(err)
			}
		}, want: func(r Result) bool { return r.State == lib.StateCanceled }},
		{name: "abandon", body: "exec sleep 30\n", end: func(_ *testing.T, _ *scriptDelegateRig, _ int, _ context.CancelFunc, abandon chan string) {
			abandon <- "deadline-exceeded"
		}, want: func(r Result) bool { return r.Abandoned }},
		{name: "sigterm", body: "exec sleep 30\n", end: func(_ *testing.T, _ *scriptDelegateRig, _ int, cancel context.CancelFunc, _ chan string) {
			cancel()
		}, want: func(r Result) bool { return r.Evicted }},
		{name: "nostart", body: "exit 0\n", mode: 0o644, want: func(r Result) bool { return r.State == lib.StateFailed }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := newScriptDelegateRig(t, tc.name)
			origin := r.submit(t, nil, targetsPart(t, helpersClusterTargets(4, 1)))
			mode, timeout := tc.mode, tc.timeout
			if mode == 0 {
				mode = 0o755
			}
			if timeout == 0 {
				timeout = 30 * time.Second
			}
			sr := r.script(t, origin, "#!/bin/sh\necho \"$A2A_DELEGATE_SOCKET\" > '"+r.path("sock")+".tmp' && mv '"+r.path("sock")+".tmp' '"+r.path("sock")+"'\necho $$ > '"+r.path("pid")+".tmp' && mv '"+r.path("pid")+".tmp' '"+r.path("pid")+"'\n"+tc.body, mode, timeout)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			abandon := make(chan string, 1)
			done := r.run(ctx, sr, abandon)
			if mode&0o100 != 0 {
				waitPath(t, r.path("pid"), "the script never started")
				sock, err := os.ReadFile(r.path("sock"))
				if err != nil {
					t.Fatal(err)
				}
				// A script that runs on until something ends it still has its
				// socket here; one that exits at once may be gone already.
				if _, err := os.Stat(strings.TrimSpace(string(sock))); strings.Contains(tc.body, "sleep") && err != nil {
					t.Fatalf("the script's socket %q isn't there while it runs: %v", sock, err)
				}
				if tc.end != nil {
					raw, err := os.ReadFile(r.path("pid"))
					if err != nil {
						t.Fatal(err)
					}
					var pid int
					if _, err := fmt.Sscan(string(raw), &pid); err != nil {
						t.Fatal(err)
					}
					tc.end(t, r, pid, cancel, abandon)
				}
			}
			out := waitOutcome(t, done, 45*time.Second)
			if !tc.want(out.res) {
				t.Errorf("the task ended %+v (err %v)", out.res, out.err)
			}
			if left := r.rootEntries(t); len(left) != 0 {
				t.Errorf("the delegate root holds %v once the task ended; want nothing", left)
			}
		})
	}
}

// A script's entry outside the scope goes to the gateway as the script sent
// it: neither the client nor the worker filters a target, the gateway is the
// authority. The gateway's refusal, on the task's .in, is what the script's
// wait returns, one result an entry carrying the notice.
func TestAScriptsOutOfScopeEntryIsForwardedUnalteredAndItsRefusalReachesItsWait(t *testing.T) {
	r := newScriptDelegateRig(t, "outofscope")
	origin := r.submit(t, nil, targetsPart(t, helpersClusterTargets(4, 1)))
	outside := func(cluster string) lib.DelegateTask {
		return lib.DelegateTask{Addressee: "helpers-cluster", Script: "stall-scan",
			Parameters: map[string]string{"project": "p-outside", "location": "us-east1", "cluster": cluster}}
	}
	sent := lib.DelegateRequest{Tasks: []lib.DelegateTask{outside("a"), outside("b")}}
	sr := r.helperScript(t, origin, 30*time.Second, delegateStep(t, "", sent.Tasks...), waitStep(t, ""))
	done := r.run(context.Background(), sr, nil)
	got := r.waitDelegations(t, 1)
	if !reflect.DeepEqual(got[0], sent) {
		t.Fatalf("the task published %+v, want the script's request unaltered %+v", got[0], sent)
	}
	if first := r.replies(t, 1)[0]; !first.OK {
		t.Fatalf("the delegation's reply %+v, want ok", first)
	}
	const notice = "cluster p-outside/us-east1/a is outside the install's scope"
	sendChildEnd(t, r.c, r.addressee, r.taskID, refusalPart(t, lib.DelegationRefusal{Text: notice}))
	replies := r.replies(t, 2)
	want := []lib.ScriptChildResult{
		{Entry: 1, Target: "helpers-cluster", State: lib.ScriptChildRefused, Text: notice},
		{Entry: 2, Target: "helpers-cluster", State: lib.ScriptChildRefused, Text: notice},
	}
	if !replies[1].OK || !reflect.DeepEqual(replies[1].Results, want) {
		t.Errorf("the wait answered %+v, want %+v", replies[1], want)
	}
	if out := waitOutcome(t, done, 45*time.Second); out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
}

// A wait returns each child's end in entry order, its text cut at the
// child-result cap and scrubbed by the same rules as a model parent's
// delivery.
func TestAScriptsWaitReturnsEachChildsEndCappedAndScrubbed(t *testing.T) {
	r := newScriptDelegateRig(t, "capped")
	origin := r.submit(t, nil, targetsPart(t, helpersClusterTargets(4, 1)))
	sr := r.helperScript(t, origin, 30*time.Second, delegateStep(t, "", sweepEntry("a"), sweepEntry("b")), waitStep(t, ""))
	done := r.run(context.Background(), sr, nil)
	r.waitDelegations(t, 1)
	r.replies(t, 1)
	// The wire refuses a child end past the cap (lib.ChildResultOf), so the
	// longest end a child can send is the cap; childText's own cut is held
	// by TestChildTextCutsATextPastTheCap.
	long := strings.Repeat("x", lib.ChildResultTextCap+1000)
	// Entry 2 first: the wait still answers in entry order.
	sendChildEnd(t, r.c, r.addressee, r.taskID, childPart(t, lib.ChildResult{ChildTaskID: "child-b", Addressee: "helpers-cluster", Entry: 2,
		State: lib.StateFailed, Text: "start it with app --api-key=" + synthShapeValue}))
	sendChildEnd(t, r.c, r.addressee, r.taskID, childPart(t, lib.ChildResult{ChildTaskID: "child-a", Addressee: "helpers-cluster", Entry: 1,
		State: lib.StateCompleted, Text: long[:lib.ChildResultTextCap]}))
	got := r.replies(t, 2)[1]
	if !got.OK || len(got.Results) != 2 {
		t.Fatalf("the wait answered %+v, want two results", got)
	}
	a, b := got.Results[0], got.Results[1]
	if a.Target != "helpers-cluster" || a.State != string(lib.StateCompleted) || len(a.Text) > lib.ChildResultTextCap || !strings.HasPrefix(a.Text, "xxx") {
		t.Errorf("entry 1: %s %s, %d bytes", a.Target, a.State, len(a.Text))
	}
	if b.State != string(lib.StateFailed) || strings.Contains(b.Text, synthShapeValue) || !strings.Contains(b.Text, answerscrub.Redacted) {
		t.Errorf("entry 2: %+v, want failed and scrubbed", b)
	}
	if out := waitOutcome(t, done, 45*time.Second); out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	// The settled round was closed on the gateway, as a model's delivery
	// closes it, so a later child's answer isn't left to this task.
	if w := waitClosedParts(t, r.url, r.addressee, r.taskID); len(w) != 1 || w[0].Round != 0 {
		t.Errorf("wait-closed parts = %+v, want one for round one", w)
	}
}

// One round is live at a time, and a script makes at most the rounds the
// gateway advertised: a second request while the first round runs is
// refused and publishes nothing, and once the round is delivered a request
// past the rounds is refused too. A busy refusal used no round on the
// gateway, so it uses none here.
func TestAScriptHoldsToOneLiveRoundAndTheAdvertisedRounds(t *testing.T) {
	t.Run("rounds", func(t *testing.T) {
		r := newScriptDelegateRig(t, "rounds")
		origin := r.submit(t, nil, targetsPart(t, helpersClusterTargets(2, 1)))
		sr := r.helperScript(t, origin, 30*time.Second,
			delegateStep(t, "", sweepEntry("a")),
			delegateStep(t, "", sweepEntry("b")),
			waitStep(t, ""),
			delegateStep(t, "", sweepEntry("c")))
		done := r.run(context.Background(), sr, nil)
		replies := r.replies(t, 2)
		if !replies[0].OK || replies[1].OK || replies[1].Message != refuseScriptRoundLive {
			t.Fatalf("replies %+v, want the first ok and the second refused as %q", replies, refuseScriptRoundLive)
		}
		sendChildEnd(t, r.c, r.addressee, r.taskID, childPart(t, lib.ChildResult{ChildTaskID: "child-a", Addressee: "helpers-cluster", State: lib.StateCompleted, Text: "fine"}))
		replies = r.replies(t, 4)
		if !replies[2].OK || len(replies[2].Results) != 1 || replies[2].Results[0].Text != "fine" {
			t.Errorf("the wait answered %+v", replies[2])
		}
		if want := fmt.Sprintf(refuseScriptRoundsUsed, 1); replies[3].OK || replies[3].Message != want {
			t.Errorf("a request past the rounds answered %+v, want %q", replies[3], want)
		}
		if out := waitOutcome(t, done, 45*time.Second); out.err != nil || out.res.State != lib.StateCompleted {
			t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
		}
		if n := len(r.delegations(t)); n != 1 {
			t.Errorf("the task published %d delegations, want 1", n)
		}
	})
	t.Run("busy", func(t *testing.T) {
		r := newScriptDelegateRig(t, "busy")
		origin := r.submit(t, nil, targetsPart(t, helpersClusterTargets(2, 1)))
		sr := r.helperScript(t, origin, 30*time.Second,
			delegateStep(t, "", sweepEntry("a")),
			waitStep(t, ""),
			delegateStep(t, "", sweepEntry("a")))
		done := r.run(context.Background(), sr, nil)
		r.replies(t, 1)
		sendChildEnd(t, r.c, r.addressee, r.taskID, refusalPart(t, lib.DelegationRefusal{Text: "the last round is still settling", Busy: true}))
		replies := r.replies(t, 3)
		if !replies[1].OK || len(replies[1].Results) != 1 || replies[1].Results[0].State != lib.ScriptChildRefused {
			t.Errorf("the wait answered %+v, want the round refused", replies[1])
		}
		if !replies[2].OK {
			t.Errorf("the request after a busy refusal answered %+v; a busy refusal uses no round", replies[2])
		}
		if out := waitOutcome(t, done, 45*time.Second); out.err != nil || out.res.State != lib.StateCompleted {
			t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
		}
		// A refused round is given back, not closed: the retry reuses its
		// number, and a closed part for it would close the retry's wait.
		if w := waitClosedParts(t, r.url, r.addressee, r.taskID); len(w) != 0 {
			t.Errorf("wait-closed parts = %+v, want none for a refused round", w)
		}
	})
}

// A model or text entry, and a script entry the run's targets don't offer,
// are refused at the socket, and nothing is published: never a model child
// in its place, never the parameters as text.
func TestAScriptsModelOrUnadvertisedEntryIsRefusedAndNothingIsPublished(t *testing.T) {
	r := newScriptDelegateRig(t, "refused")
	origin := r.submit(t, nil, targetsPart(t, helpersClusterTargets(4, 1)))
	sr := r.helperScript(t, origin, 30*time.Second,
		delegateStep(t, "", lib.DelegateTask{Addressee: "helpers-cluster", Text: "sweep the clusters"}),
		delegateStep(t, "", lib.DelegateTask{Addressee: "helpers-cluster", Script: "drift-record"}),
		waitStep(t, ""))
	out := waitOutcome(t, r.run(context.Background(), sr, nil), 45*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	replies := r.replies(t, 3)
	if replies[0].OK || replies[0].Message != refuseScriptEntryNotScript {
		t.Errorf("a model entry answered %+v, want %q", replies[0], refuseScriptEntryNotScript)
	}
	if want := fmt.Sprintf(refuseScriptNotAdvertised, "helpers-cluster", "drift-record"); replies[1].OK || replies[1].Message != want {
		t.Errorf("an unadvertised script answered %+v, want %q", replies[1], want)
	}
	if replies[2].OK || replies[2].Message != refuseScriptWaitNoRound {
		t.Errorf("a wait with no round answered %+v, want %q", replies[2], refuseScriptWaitNoRound)
	}
	if n := len(r.delegations(t)); n != 0 {
		t.Errorf("the task published %d delegations, want none", n)
	}
}

// With no end in, the wait answers at the deadline reserve (measured against
// the script's own bound), naming the entry that never reported, and no
// round starts after the reserve's time.
func TestAScriptsWaitAnswersAtTheDeadlineReserveWithTheUnreportedEntry(t *testing.T) {
	r := newScriptDelegateRig(t, "reserve")
	origin := r.submit(t, nil, targetsPart(t, helpersClusterTargets(2, 2)))
	// A 4s bound leaves a 2s reserve (half the bound).
	sr := r.helperScript(t, origin, 4*time.Second, delegateStep(t, "", sweepEntry("a")), waitStep(t, ""), delegateStep(t, "", sweepEntry("b")))
	start := time.Now()
	out := waitOutcome(t, r.run(context.Background(), sr, nil), 45*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	replies := r.replies(t, 3)
	want := []lib.ScriptChildResult{{Entry: 1, Target: "helpers-cluster", State: lib.ScriptChildUnreported}}
	if !replies[1].OK || replies[1].Message != "deadline-reserve" || !reflect.DeepEqual(replies[1].Results, want) {
		t.Errorf("the wait answered %+v, want the reserve's %+v", replies[1], want)
	}
	if replies[2].OK || replies[2].Message != refuseScriptNoTime {
		t.Errorf("a round after the reserve answered %+v, want %q", replies[2], refuseScriptNoTime)
	}
	if took := time.Since(start); took > 4*time.Second {
		t.Errorf("the task took %s; the wait should answer at the reserve, 2s in", took)
	}
	// The reserve settles the round, and settling it closes it on the
	// gateway: the child still out isn't left to this task.
	if w := waitClosedParts(t, r.url, r.addressee, r.taskID); len(w) != 1 || w[0].Round != 0 {
		t.Errorf("wait-closed parts = %+v, want one for round one", w)
	}
}

// A script that ends with a round live ends its task then, without waiting
// on the round: the task's terminal is what has the gateway cancel the
// children (cancelOrphanedChildren), as for a model parent.
func TestAScriptThatExitsWithALiveRoundEndsItsTaskWithoutWaiting(t *testing.T) {
	r := newScriptDelegateRig(t, "exitlive")
	origin := r.submit(t, nil, targetsPart(t, helpersClusterTargets(2, 1)))
	sr := r.helperScript(t, origin, 30*time.Second, delegateStep(t, "", sweepEntry("a")))
	start := time.Now()
	out := waitOutcome(t, r.run(context.Background(), sr, nil), 45*time.Second)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	if took := time.Since(start); took > 15*time.Second {
		t.Errorf("the task took %s to end after its script did", took)
	}
	if n := len(r.delegations(t)); n != 1 {
		t.Errorf("the task published %d delegations, want 1", n)
	}
	if f := finalStatuses(t, r.url, r.addressee, r.taskID); len(f) != 1 || f[0].Status.State != lib.StateCompleted {
		t.Errorf("finals %+v, want one completed", f)
	}
	if left := r.rootEntries(t); len(left) != 0 {
		t.Errorf("the delegate root holds %v", left)
	}
}

// The worker's share of the check on a script's delegation: every entry a
// script entry (a script, no text, an addressee other than platform) that the
// run's targets offer that addressee, within the advertised width. Scope is
// not checked here: the gateway is the authority on it.
func TestAScriptsDelegationIsRefusedUnlessEveryEntryIsAnAdvertisedScript(t *testing.T) {
	targets := helpersClusterTargets(3, 1)
	single := func(e lib.DelegateTask) lib.DelegateRequest {
		return lib.DelegateRequest{Addressee: e.Addressee, Text: e.Text, Script: e.Script, Parameters: e.Parameters}
	}
	model := lib.DelegateTask{Addressee: "helpers-cluster", Text: "sweep"}
	for _, tc := range []struct {
		name    string
		req     lib.DelegateRequest
		targets lib.DelegateTargets
		want    string
	}{
		{"an advertised script", single(sweepEntry("a")), targets, ""},
		{"a batch of advertised scripts", lib.DelegateRequest{Tasks: []lib.DelegateTask{sweepEntry("a"), {Addressee: "scanner", Script: "drift-record"}}}, targets, ""},
		{"an entry outside the scope", single(lib.DelegateTask{Addressee: "helpers-cluster", Script: "stall-scan", Parameters: map[string]string{"project": "p-outside"}}), targets, ""},
		{"a model entry", single(model), targets, refuseScriptEntryNotScript},
		{"a script entry with text", single(lib.DelegateTask{Addressee: "helpers-cluster", Script: "stall-scan", Text: "run it"}), targets, refuseScriptEntryNotScript},
		{"a batch with a model entry", lib.DelegateRequest{Tasks: []lib.DelegateTask{sweepEntry("a"), model}}, targets, fmt.Sprintf(batchEntryRefusal, 2, refuseScriptEntryNotScript)},
		{"no addressee", single(lib.DelegateTask{Script: "stall-scan"}), targets, refuseScriptNoAddressee},
		{"platform", single(lib.DelegateTask{Addressee: "platform", Script: "stall-scan"}), targets, refuseScriptToPlatform},
		{"a run with no script children", single(sweepEntry("a")), lib.DelegateTargets{Targets: []lib.DelegateTarget{{Name: "helpers-cluster"}}}, refuseScriptNoChildren},
		{"a target not listed", single(lib.DelegateTask{Addressee: "elsewhere", Script: "stall-scan"}), targets, fmt.Sprintf(refuseScriptNotAdvertised, "elsewhere", "stall-scan")},
		{"a script listed for another target", single(lib.DelegateTask{Addressee: "helpers-cluster", Script: "drift-record"}), targets, fmt.Sprintf(refuseScriptNotAdvertised, "helpers-cluster", "drift-record")},
		{"a batch on a run of width one", lib.DelegateRequest{Tasks: []lib.DelegateTask{sweepEntry("a")}}, helpersClusterTargets(1, 1), refuseScriptBatchNoWidth},
		{"a batch past the width", lib.DelegateRequest{Tasks: []lib.DelegateTask{sweepEntry("a"), sweepEntry("b"), sweepEntry("c"), sweepEntry("d")}}, targets, fmt.Sprintf(refuseBatchOverWidth, 4, 3)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := validateScriptDelegate(tc.req, tc.targets); got != tc.want {
				t.Errorf("validateScriptDelegate = %q, want %q", got, tc.want)
			}
		})
	}
}

// The results a wait returns pair with the request's tasks by entry. Every
// task can go to one target, so the entry is the only thing that tells a
// script which task an end answers: when every end names its entry, the
// results are one per task in the request's order, an entry the reserve
// settled without reported in its own place. Ends that do not name their
// entry come in entry order, and what is still out can only be counted.
func TestAScriptsResultsPairWithTheirTasksByEntry(t *testing.T) {
	scrub := func(s string) string { return s }
	req := lib.DelegateRequest{Tasks: []lib.DelegateTask{sweepEntry("a"), sweepEntry("b"), sweepEntry("c")}}

	t.Run("an earlier entry still out at the reserve", func(t *testing.T) {
		w := newChildWait(req, 1)
		w.add(lib.ChildResult{ChildTaskID: "c3", Addressee: "helpers-cluster", Entry: 3, State: lib.StateCompleted, Text: "c ok"})
		w.add(lib.ChildResult{ChildTaskID: "c2", Addressee: "helpers-cluster", Entry: 2, State: lib.StateFailed, Text: "b failed"})
		want := []lib.ScriptChildResult{
			{Entry: 1, Target: "helpers-cluster", State: lib.ScriptChildUnreported},
			{Entry: 2, Target: "helpers-cluster", State: "failed", Text: "b failed"},
			{Entry: 3, Target: "helpers-cluster", State: "completed", Text: "c ok"},
		}
		if got := w.scriptResults(scrub); !slices.Equal(got, want) {
			t.Errorf("results %+v, want %+v", got, want)
		}
	})

	t.Run("ends that name no entry", func(t *testing.T) {
		w := newChildWait(req, 1)
		w.add(lib.ChildResult{ChildTaskID: "c9", Addressee: "helpers-cluster", State: lib.StateCompleted, Text: "an end"})
		want := []lib.ScriptChildResult{
			{Target: "helpers-cluster", State: "completed", Text: "an end"},
			{State: lib.ScriptChildUnreported},
			{State: lib.ScriptChildUnreported},
		}
		if got := w.scriptResults(scrub); !slices.Equal(got, want) {
			t.Errorf("results %+v, want %+v", got, want)
		}
	})

	// The single shape's end names no entry; it still answers entry 1, as
	// its unreported and refused results do.
	t.Run("a one-task round", func(t *testing.T) {
		one := lib.DelegateRequest{Addressee: "helpers-cluster", Script: "stall-scan"}
		w := newChildWait(one, 1)
		want := []lib.ScriptChildResult{{Entry: 1, Target: "helpers-cluster", State: lib.ScriptChildUnreported}}
		if got := w.scriptResults(scrub); !slices.Equal(got, want) {
			t.Errorf("unreported: results %+v, want %+v", got, want)
		}
		w.add(lib.ChildResult{ChildTaskID: "c1", Addressee: "helpers-cluster", State: lib.StateCompleted, Text: "ok"})
		want = []lib.ScriptChildResult{{Entry: 1, Target: "helpers-cluster", State: "completed", Text: "ok"}}
		if got := w.scriptResults(scrub); !slices.Equal(got, want) {
			t.Errorf("completed: results %+v, want %+v", got, want)
		}
		w.refusal = &lib.DelegationRefusal{Text: "refused"}
		if got := w.scriptResults(scrub); len(got) != 1 || got[0].Entry != 1 {
			t.Errorf("refused: results %+v, want one at entry 1", got)
		}
	})

	// scriptEntryRefusal trims the addressee before it checks the target,
	// so a padded one it accepted is named in the results as well.
	t.Run("a padded addressee", func(t *testing.T) {
		padded := lib.DelegateRequest{Tasks: []lib.DelegateTask{
			{Addressee: " helpers-cluster ", Script: "stall-scan"},
			{Addressee: "helpers-cluster\t", Script: "stall-scan"},
		}}
		w := newChildWait(padded, 1)
		w.add(lib.ChildResult{ChildTaskID: "c2", Addressee: "", Entry: 2, State: lib.StateCompleted, Text: "ok"})
		want := []lib.ScriptChildResult{
			{Entry: 1, Target: "helpers-cluster", State: lib.ScriptChildUnreported},
			{Entry: 2, Target: "helpers-cluster", State: "completed", Text: "ok"},
		}
		if got := w.scriptResults(scrub); !slices.Equal(got, want) {
			t.Errorf("results %+v, want %+v", got, want)
		}
		w.refusal = &lib.DelegationRefusal{Text: "refused"}
		for _, r := range w.scriptResults(scrub) {
			if r.Target != "helpers-cluster" {
				t.Errorf("a refused round named %q, want helpers-cluster", r.Target)
			}
		}
	})
}

// The Python client (agents/platform/scripts/delegate_client.py), run as a
// script's own command against the worker, delegates a round and waits for
// it: the two sides agree on the wire.
func TestThePythonClientDelegatesAndWaitsThroughTheWorker(t *testing.T) {
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("no python3")
	}
	client, err := filepath.Abs(filepath.Join("..", "..", "agents", "platform", "scripts", "delegate_client.py"))
	if err != nil {
		t.Fatal(err)
	}
	r := newScriptDelegateRig(t, "python")
	origin := r.submit(t, nil, targetsPart(t, helpersClusterTargets(4, 1)))
	tasks := `[{"addressee":"helpers-cluster","script":"stall-scan","parameters":{"project":"p1","location":"us-east1","cluster":"prod"}}]`
	sr := r.script(t, origin, fmt.Sprintf("#!/bin/sh\nset -e\n'%s' -I '%s' delegate '%s'\n'%s' -I '%s' wait > '%s'\n",
		python, client, tasks, python, client, r.path("waited")), 0o755, 30*time.Second)
	done := r.run(context.Background(), sr, nil)
	got := r.waitDelegations(t, 1)
	want := lib.DelegateRequest{Addressee: "helpers-cluster", Script: "stall-scan", Parameters: map[string]string{"project": "p1", "location": "us-east1", "cluster": "prod"}}
	if !reflect.DeepEqual(got[0], want) {
		t.Fatalf("the client's delegation reached the bus as %+v, want %+v", got[0], want)
	}
	sendChildEnd(t, r.c, r.addressee, r.taskID, childPart(t, lib.ChildResult{ChildTaskID: "child-1", Addressee: "helpers-cluster", State: lib.StateCompleted, Text: "prod ok"}))
	if out := waitOutcome(t, done, 45*time.Second); out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	raw, err := os.ReadFile(r.path("waited"))
	if err != nil {
		t.Fatal(err)
	}
	var results []lib.ScriptChildResult
	if err := json.Unmarshal(raw, &results); err != nil {
		t.Fatalf("the client's wait printed %q: %v", raw, err)
	}
	if want := []lib.ScriptChildResult{{Entry: 1, Target: "helpers-cluster", State: "completed", Text: "prod ok"}}; !slices.Equal(results, want) {
		t.Errorf("the client's wait returned %+v, want %+v", results, want)
	}
}

// childText cuts a text past the cap to the cap, for a script's wait and a
// model parent's delivery alike, whatever the wire let through.
func TestChildTextCutsATextPastTheCap(t *testing.T) {
	same := func(s string) string { return s }
	if got := childText(same, strings.Repeat("x", lib.ChildResultTextCap+1000)); len(got) != lib.ChildResultTextCap {
		t.Errorf("childText kept %d bytes, want the cap, %d", len(got), lib.ChildResultTextCap)
	}
	if got := childText(same, "short"); got != "short" {
		t.Errorf("childText changed a text under the cap: %q", got)
	}
}

// serveOne runs serveScriptDelegateConn on one end of a pipe and gives the
// other end, and a channel that is closed when the serve returns.
func serveOne(t *testing.T, ch chan<- scriptAsk, done <-chan struct{}) (net.Conn, <-chan struct{}) {
	t.Helper()
	client, server := net.Pipe()
	served := make(chan struct{})
	go func() {
		defer close(served)
		serveScriptDelegateConn(server, ch, done, slog.New(slog.NewTextHandler(io.Discard, nil)))
	}()
	t.Cleanup(func() { client.Close(); <-served })
	return client, served
}

// A wait lifts the connection's deadline: a round's children run for
// minutes, far past the deadline that bounds every other answer, and the
// wait's answer still arrives whole.
func TestAScriptsWaitIsAnsweredPastTheConnectionDeadline(t *testing.T) {
	old := scriptDelegateConnDeadline
	scriptDelegateConnDeadline = 50 * time.Millisecond
	t.Cleanup(func() { scriptDelegateConnDeadline = old })
	ch := make(chan scriptAsk, 1)
	client, _ := serveOne(t, ch, make(chan struct{}))
	go func() {
		ask := <-ch
		time.Sleep(10 * scriptDelegateConnDeadline)
		ask.reply <- lib.ScriptDelegateReply{OK: true, Message: "settled"}
	}()
	if err := json.NewEncoder(client).Encode(lib.ScriptDelegateRequest{Kind: lib.ScriptDelegateKindWait}); err != nil {
		t.Fatalf("writing the wait: %v", err)
	}
	var got lib.ScriptDelegateReply
	if err := json.NewDecoder(client).Decode(&got); err != nil {
		t.Fatalf("the wait's answer did not arrive past the deadline: %v", err)
	}
	if !got.OK || got.Message != "settled" {
		t.Errorf("the wait answered %+v", got)
	}
}

// A request past scriptDelegateRequestMax is refused as unreadable, read no
// further than the bound, even when it would parse whole.
func TestARequestPastTheBoundIsRefusedUnreadable(t *testing.T) {
	done := make(chan struct{})
	close(done)
	client, _ := serveOne(t, make(chan scriptAsk), done)
	body := []byte(`{"kind":"` + lib.ScriptDelegateKindWait + `"` + strings.Repeat(" ", scriptDelegateRequestMax) + `}`)
	go func() { _, _ = client.Write(body) }()
	var got lib.ScriptDelegateReply
	if err := json.NewDecoder(client).Decode(&got); err != nil {
		t.Fatalf("reading the answer: %v", err)
	}
	if got.OK || got.Message != refuseScriptUnreadable {
		t.Errorf("a request past the bound answered %+v, want %q", got, refuseScriptUnreadable)
	}
}
