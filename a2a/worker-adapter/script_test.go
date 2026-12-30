package workeradapter

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nkeys"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

const (
	slowScriptTimeout   = 300 * time.Millisecond
	slowScriptWallBound = 30 * time.Second
)

// scriptRoot is a script root in a temp dir, owned by the test's uid,
// with a check that takes that uid as the scripts' owner and some other uid
// as the worker's.
func scriptRoot(t *testing.T) (string, scriptFileCheck) {
	t.Helper()
	tmp, err := filepath.EvalSymlinks(t.TempDir()) // macOS: /var is /private/var
	if err != nil {
		t.Fatal(err)
	}
	root := filepath.Join(tmp, "scripts")
	if err := os.Mkdir(root, 0o755); err != nil {
		t.Fatal(err)
	}
	return root, scriptFileCheck{root: root + "/", ownerUID: uint32(os.Getuid()), workerUID: os.Getuid() + 4242, set: true}
}

func writeScript(t *testing.T, path, body string, mode os.FileMode) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(path, mode); err != nil { // past the umask
		t.Fatal(err)
	}
}

// A script's file is resolved and checked before it runs: under the root
// after every symlink, a regular file, owned by the scripts' owner and
// writable by no one else, in directories that are the same, and never
// owned by the worker itself.
func TestAScriptFileIsCheckedBeforeItRuns(t *testing.T) {
	root, check := scriptRoot(t)
	good := filepath.Join(root, "helpers", "watch.sh")
	writeScript(t, good, "#!/bin/sh\necho ok\n", 0o755)
	if got, err := check.resolve(lib.ScriptRoot + "helpers/watch.sh"); err != nil || got != good {
		t.Fatalf("a good script: %q, %v", got, err)
	}
	inside := filepath.Join(root, "alias.sh")
	if err := os.Symlink(good, inside); err != nil {
		t.Fatal(err)
	}
	if got, err := check.resolve(lib.ScriptRoot + "alias.sh"); err != nil || got != good {
		t.Errorf("a symlink to a script inside the root: %q, %v; want the target", got, err)
	}

	outside := filepath.Join(t.TempDir(), "evil.sh")
	writeScript(t, outside, "#!/bin/sh\nid\n", 0o755)
	escape := filepath.Join(root, "escape.sh")
	if err := os.Symlink(outside, escape); err != nil {
		t.Fatal(err)
	}
	groupWritable := filepath.Join(root, "gw.sh")
	writeScript(t, groupWritable, "#!/bin/sh\n", 0o775)
	worldWritableDir := filepath.Join(root, "open", "a.sh")
	writeScript(t, worldWritableDir, "#!/bin/sh\n", 0o755)
	if err := os.Chmod(filepath.Dir(worldWritableDir), 0o777); err != nil {
		t.Fatal(err)
	}
	notRegular := filepath.Join(root, "adir")
	if err := os.Mkdir(notRegular, 0o755); err != nil {
		t.Fatal(err)
	}
	fifo := filepath.Join(root, "fifo")
	if err := syscall.Mkfifo(fifo, 0o644); err != nil {
		t.Fatal(err)
	}
	// sp is a file under the test's root as the confirm names it.
	sp := func(fsPath string) string { return lib.ScriptRoot + strings.TrimPrefix(fsPath, root+"/") }
	for name, tc := range map[string]struct {
		path  string
		check scriptFileCheck
	}{
		"a path outside the root":        {outside, check},
		"a symlink escaping the root":    {sp(escape), check},
		"a group-writable file":          {sp(groupWritable), check},
		"a world-writable directory":     {sp(worldWritableDir), check},
		"a directory":                    {sp(notRegular), check},
		"a fifo":                         {sp(fifo), check},
		"a missing file":                 {lib.ScriptRoot + "nope.sh", check},
		"a file another uid owns":        {sp(good), scriptFileCheck{root: check.root, ownerUID: check.ownerUID + 1, workerUID: check.workerUID, set: true}},
		"a worker that owns the scripts": {sp(good), scriptFileCheck{root: check.root, ownerUID: check.ownerUID, workerUID: int(check.ownerUID), set: true}},
	} {
		if got, err := tc.check.resolve(tc.path); err == nil {
			t.Errorf("%s: resolved to %q; want a refusal", name, got)
		}
	}

	// The image's own check holds the path to the script root's shape
	// before it touches the file system.
	for _, p := range []string{lib.ScriptRoot + "../../bin/sh", "/bin/sh", lib.ScriptRoot + "a//b", lib.ScriptRoot + "a;id"} {
		if _, err := (scriptFileCheck{}).resolve(p); err == nil || !strings.Contains(err.Error(), "not a script path") {
			t.Errorf("%q: %v; want it refused as not a script path", p, err)
		}
	}
}

// A script file with the setuid or setgid bit is refused, and the same file without either
// resolves.
func TestAScriptFileThatIsSetuidOrSetgidIsRefused(t *testing.T) {
	root, check := scriptRoot(t)
	for name, bit := range map[string]os.FileMode{"setuid": os.ModeSetuid, "setgid": os.ModeSetgid} {
		p := filepath.Join(root, name+".sh")
		writeScript(t, p, "#!/bin/sh\necho ok\n", 0o755)
		if got, err := check.resolve(lib.ScriptRoot + name + ".sh"); err != nil || got != p {
			t.Fatalf("%s: without the bit: %q, %v; want it resolved", name, got, err)
		}
		if err := os.Chmod(p, 0o755|bit); err != nil {
			t.Fatal(err)
		}
		fi, err := os.Stat(p)
		if err != nil {
			t.Fatal(err)
		}
		if fi.Mode()&bit == 0 {
			// A setgid bit for a group the test's user isn't in is cleared by the kernel.
			t.Logf("%s: the file system cleared the bit (%v), so this case can't be checked here", name, fi.Mode())
			continue
		}
		if got, err := check.resolve(lib.ScriptRoot + name + ".sh"); err == nil || !strings.Contains(err.Error(), "setuid or setgid") {
			t.Errorf("%s: resolved to %q, %v; want it refused as setuid or setgid", name, got, err)
		}
	}
}

// mintProxy is a credential-proxy task credential from kp, for task on pod,
// with a trigger naming script (none when script is "").
func mintProxy(t *testing.T, kp nkeys.KeyPair, task, pod, script string, aud taskcred.Audience) string {
	t.Helper()
	c := taskcred.Claims{Task: task, Profile: pwProfile, Tier: "unattended", Pod: pod,
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: aud, Expires: time.Now().Add(10 * time.Minute)}
	if aud == taskcred.AudienceCredentialProxy {
		c.Trigger = &taskcred.Trigger{Name: "schedule/stall-watch", Origin: lib.TriggerOriginBuiltin, Script: script}
	}
	tok, err := taskcred.Mint(kp, c)
	if err != nil {
		t.Fatal(err)
	}
	return tok
}

func signingKey(t *testing.T) (nkeys.KeyPair, string) {
	t.Helper()
	kp, err := taskcred.NewSigningKey()
	if err != nil {
		t.Fatal(err)
	}
	pub, err := kp.PublicKey()
	if err != nil {
		t.Fatal(err)
	}
	return kp, pub
}

// The confirm's script runs only when the task credential verifies against
// the install's keys, is this task's on this pod, and names the same
// script. A credential signed with a retired key is refused; one signed
// with the key a rotation replaces is taken while both are trusted.
func TestAScriptRunsOnlyWithAVerifiedCredentialNamingIt(t *testing.T) {
	kp, pub := signingKey(t)
	old, oldPub := signingKey(t)
	now := time.Now()
	good := mintProxy(t, kp, "t1", pwPod, "stall-watch", taskcred.AudienceCredentialProxy)
	if err := verifyScriptCredential(good, []string{pub}, now, "t1", pwPod, "stall-watch", scriptUnattendedMode("", "")); err != nil {
		t.Fatalf("a good credential: %v", err)
	}
	byOld := mintProxy(t, old, "t1", pwPod, "stall-watch", taskcred.AudienceCredentialProxy)
	if err := verifyScriptCredential(byOld, []string{pub, oldPub}, now, "t1", pwPod, "stall-watch", scriptUnattendedMode("", "")); err != nil {
		t.Errorf("a credential from the key a rotation replaces, while both are trusted: %v", err)
	}
	for name, tc := range map[string]struct {
		token  string
		keys   []string
		script string
	}{
		"no keys":                  {good, nil, "stall-watch"},
		"no credential":            {"", []string{pub}, "stall-watch"},
		"a retired key":            {byOld, []string{pub}, "stall-watch"},
		"another task":             {mintProxy(t, kp, "t2", pwPod, "stall-watch", taskcred.AudienceCredentialProxy), []string{pub}, "stall-watch"},
		"another pod":              {mintProxy(t, kp, "t1", "other-pod", "stall-watch", taskcred.AudienceCredentialProxy), []string{pub}, "stall-watch"},
		"no script in the trigger": {mintProxy(t, kp, "t1", pwPod, "", taskcred.AudienceCredentialProxy), []string{pub}, "stall-watch"},
		"another script":           {good, []string{pub}, "leeway-watch"},
		"the nats credential":      {mintProxy(t, kp, "t1", pwPod, "", taskcred.AudienceNATS), []string{pub}, "stall-watch"},
		"a tampered credential":    {good[:len(good)-2] + "xx", []string{pub}, "stall-watch"},
	} {
		if err := verifyScriptCredential(tc.token, tc.keys, now, "t1", pwPod, tc.script, scriptUnattendedMode("", "")); err == nil {
			t.Errorf("%s: verified; want a refusal", name)
		}
	}
}

// A script child's credential names its script through the child-script
// claim (#8282), not a trigger: the confirm's script runs only when that
// claim names it, and a read credential naming no script runs nothing.
func TestAScriptChildRunsOnlyTheScriptItsCredentialsClaimNames(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	mint := func(script string) string {
		t.Helper()
		c := taskcred.Claims{Task: "t1", Profile: pwProfile, Tier: "read", Pod: pwPod,
			PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: taskcred.AudienceCredentialProxy,
			Expires: time.Now().Add(10 * time.Minute), ChildScript: script,
			Target: &taskcred.Target{Project: "proj-a", Location: "us-central1", Cluster: "cluster-a"}}
		tok, err := taskcred.Mint(kp, c)
		if err != nil {
			t.Fatal(err)
		}
		return tok
	}
	if err := verifyScriptCredential(mint("drift-record"), []string{pub}, now, "t1", pwPod, "drift-record", scriptUnattendedMode("", "")); err != nil {
		t.Fatalf("a script child's credential naming its script: %v", err)
	}
	for name, tc := range map[string]struct{ token, script string }{
		"another script":          {mint("drift-record"), "retro-review"},
		"a read credential, none": {mint(""), "drift-record"},
	} {
		if err := verifyScriptCredential(tc.token, []string{pub}, now, "t1", pwPod, tc.script, scriptUnattendedMode("", "")); err == nil {
			t.Errorf("%s: verified; want a refusal", name)
		}
	}
}

// The script check reads the credential with taskcred.Verify and nothing of
// its target, so it takes each target shape the verifier takes: a cluster,
// and a project (#6667, docs/designs/profile-reads-with-no-cluster.md row 2),
// which nothing mints yet, so the case is the shared fixture's hand-signed one.
func TestTheScriptCheckTakesEachTargetShapeTheVerifierTakes(t *testing.T) {
	raw, err := os.ReadFile("../taskcred/testdata/credential_proxy_fixtures.json")
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Trusted []string `json:"trusted"`
		Cases   []struct {
			Name  string `json:"name"`
			Token string `json:"token"`
			Now   int64  `json:"now"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	want := map[string]bool{
		"a builtin schedule trigger naming a script":                   true,
		"a project target, a builtin schedule trigger naming a script": true,
	}
	for _, c := range file.Cases {
		if !want[c.Name] {
			continue
		}
		delete(want, c.Name)
		if err := verifyScriptCredential(c.Token, file.Trusted, time.Unix(c.Now, 0), "task-1", "auditor-read-x7k2p", "compliance-audit", scriptUnattendedMode("", "")); err != nil {
			t.Errorf("%s: %v", c.Name, err)
		}
	}
	for name := range want {
		t.Errorf("the shared fixtures have no case %q", name)
	}
}

// The script check's half of the state "The worker adapter is below A" of
// docs/designs/profile-namespace-bound.md (#3009): it refuses a credential
// whose target has the key namespace, because taskcred.Verify knows no such
// field and refuses the whole credential. The control is the shared fixtures'
// case "a builtin schedule trigger naming a script": it differs from this one
// by that key alone, and
// TestTheScriptCheckTakesEachTargetShapeTheVerifierTakes holds that it passes.
func TestTheScriptCheckRefusesATargetWithANamespaceKey(t *testing.T) {
	raw, err := os.ReadFile("../taskcred/testdata/credential_proxy_fixtures.json")
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Trusted []string `json:"trusted"`
		Cases   []struct {
			Name  string `json:"name"`
			Token string `json:"token"`
			Now   int64  `json:"now"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	const name = "a namespace target, a builtin schedule trigger naming a script"
	found := false
	for _, c := range file.Cases {
		if c.Name != name {
			continue
		}
		found = true
		err := verifyScriptCredential(c.Token, file.Trusted, time.Unix(c.Now, 0), "task-1", "auditor-read-x7k2p", "compliance-audit", scriptUnattendedMode("", ""))
		if err == nil || !strings.Contains(err.Error(), "doesn't verify") || !strings.Contains(err.Error(), "unknown field") {
			t.Errorf("%s: %v; want a credential that doesn't verify, for an unknown field", name, err)
		}
	}
	if !found {
		t.Errorf("the shared fixtures have no case %q", name)
	}
}

// A script's environment is the worker's rendered hand-off and the task's
// parameters as KA_PARAM_<NAME>, nothing else: a parameter named for a
// loader or search path lands under the prefix, and the worker's other
// variables stay out.
func TestAScriptsEnvironmentIsTheHandOffAndItsParametersOnly(t *testing.T) {
	worker := map[string]string{"PATH": "/opt/tools/kubectl/bin:/usr/bin", "HOME": "/home/worker",
		"CREDENTIAL_PROXY_URL": "http://broker", "CREDENTIAL_PROXY_TOKEN_FILE": "/var/run/broker/token",
		"CREDENTIAL_PROXY_TASK_TOKEN_FILE": "/var/run/task/token", "ANTHROPIC_API_KEY": "secret", "NATS_URL": "nats://bus"}
	origin := profileSubmission(t, "t1", "ignored", map[string]string{"ld_preload": "x.so", "path": "tmp", "pythonpath": "tmp", "cluster": "prod"})
	env, err := scriptEnv(origin, func(k string) string { return worker[k] })
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"PATH=/opt/tools/kubectl/bin:/usr/bin", "HOME=/home/worker", "CREDENTIAL_PROXY_URL=http://broker",
		"CREDENTIAL_PROXY_TOKEN_FILE=/var/run/broker/token", "CREDENTIAL_PROXY_TASK_TOKEN_FILE=/var/run/task/token",
		"KA_PARAM_CLUSTER=prod", "KA_PARAM_LD_PRELOAD=x.so", "KA_PARAM_PATH=tmp", "KA_PARAM_PYTHONPATH=tmp"}
	if !slices.Equal(env, want) {
		t.Errorf("env %q\nwant %q", env, want)
	}
	for _, e := range env {
		for _, name := range []string{"LD_PRELOAD=", "PYTHONPATH=", "ANTHROPIC_API_KEY=", "NATS_URL="} {
			if strings.HasPrefix(e, name) {
				t.Errorf("%s reached the script's environment", e)
			}
		}
	}
	long := profileSubmission(t, "t1", "x", map[string]string{strings.Repeat("a", 33): "v"})
	if _, err := scriptEnv(long, func(string) string { return "" }); err == nil {
		t.Error("a parameter name too long for KA_PARAM_<NAME> was taken")
	}
}

// The conformance row: no field of the task's payload reaches the exec'd
// path or the process's environment, except a parameter as KA_PARAM_*. The
// script here is env itself, so what it prints is exactly what it got.
func TestNoTaskPayloadFieldReachesTheScriptButItsParameters(t *testing.T) {
	const sentinel = "SENTINEL-7d1f"
	origin := profileSubmission(t, "t1", "text "+sentinel, map[string]string{"cluster": sentinel})
	origin.ContextID, origin.CorrelationID = "ctx-"+sentinel, "corr-"+sentinel
	env, err := scriptEnv(origin, func(k string) string {
		if k == "PATH" {
			return "/usr/bin:/bin"
		}
		return ""
	})
	if err != nil {
		t.Fatal(err)
	}
	res := execScript(context.Background(), &scriptRun{name: "env", path: "/usr/bin/env", env: env, timeout: 10 * time.Second}, scriptSignals{})
	if res.exitCode != 0 || res.startErr != nil {
		t.Fatalf("env: exit %d, %v", res.exitCode, res.startErr)
	}
	for _, line := range strings.Split(strings.TrimSpace(res.stdout), "\n") {
		if strings.Contains(line, sentinel) && line != "KA_PARAM_CLUSTER="+sentinel {
			t.Errorf("the payload reached the script outside KA_PARAM_*: %q", line)
		}
	}
	if !strings.Contains(res.stdout, "KA_PARAM_CLUSTER="+sentinel) {
		t.Errorf("the parameter didn't reach the script: %q", res.stdout)
	}
}

// A script's stdout, capped and marked when cut, is its result; its stderr
// is capped; its exit code and its timeout are reported, and a timeout
// kills its whole process group.
func TestAScriptsOutputIsCappedAndItsEndReported(t *testing.T) {
	root, _ := scriptRoot(t)
	run := func(name, body string, timeout time.Duration) scriptResult {
		t.Helper()
		p := filepath.Join(root, name)
		writeScript(t, p, "#!/bin/sh\n"+body, 0o755)
		return execScript(context.Background(), &scriptRun{name: name, path: p, env: []string{"PATH=/usr/bin:/bin"}, timeout: timeout}, scriptSignals{})
	}
	big := run("big.sh", "head -c 200000 /dev/zero | tr '\\0' a\nhead -c 50000 /dev/zero | tr '\\0' e >&2\n", 10*time.Second)
	if want := scriptStdoutCap + len(scriptTruncated); len(big.stdout) != want || !strings.HasSuffix(big.stdout, scriptTruncated) {
		t.Errorf("stdout of %d bytes, want %d ending in the truncation mark", len(big.stdout), want)
	}
	if len(big.stderr) > scriptStderrCap {
		t.Errorf("stderr of %d bytes, over the %d cap", len(big.stderr), scriptStderrCap)
	}
	if r := run("fail.sh", "echo partial\nexit 3\n", 10*time.Second); r.exitCode != 3 || r.timedOut {
		t.Errorf("exit %d timedOut %v; want 3", r.exitCode, r.timedOut)
	}
	marker := filepath.Join(root, "child-alive")
	start := time.Now()
	r := run("slow.sh", "(sleep 3; touch "+marker+") &\nsleep 30\n", slowScriptTimeout)
	if !r.timedOut || time.Since(start) > slowScriptWallBound {
		t.Fatalf("timedOut %v (exit %d, startErr %v) after %s; want a timeout at its bound", r.timedOut, r.exitCode, r.startErr, time.Since(start))
	}
	time.Sleep(4 * time.Second)
	if _, err := os.Stat(marker); err == nil {
		t.Error("the script's child outlived its timeout: the process group wasn't killed")
	}
}

// A script's timeout starts after its process launches, so a sub-millisecond bound still reports a
// timeout with exit -1 rather than a pre-launch failure, and a script that fails to start reports
// exit -1 (and stopped when the worker's context has already ended) rather than exit 0.
func TestAScriptsTimeoutStartsAfterLaunchAndAStartFailureIsNeverExitZero(t *testing.T) {
	root, _ := scriptRoot(t)
	p := filepath.Join(root, "slow.sh")
	writeScript(t, p, "#!/bin/sh\nsleep 30\n", 0o755)
	for i := range 10 {
		r := execScript(context.Background(), &scriptRun{name: "slow", path: p, env: []string{"PATH=/usr/bin:/bin"}, timeout: 100 * time.Microsecond}, scriptSignals{})
		if !r.timedOut || r.exitCode != -1 || r.startErr != nil {
			t.Fatalf("run %d: timedOut %v exit %d startErr %v; want timedOut with exit -1", i, r.timedOut, r.exitCode, r.startErr)
		}
	}

	missing := execScript(context.Background(), &scriptRun{name: "missing", path: filepath.Join(root, "nope.sh"), env: []string{"PATH=/usr/bin:/bin"}, timeout: time.Second}, scriptSignals{})
	if missing.startErr == nil || missing.exitCode != -1 || missing.timedOut || missing.stopped {
		t.Errorf("missing script: exit %d startErr %v timedOut %v stopped %v; want startErr with exit -1", missing.exitCode, missing.startErr, missing.timedOut, missing.stopped)
	}

	stoppedCtx, cancel := context.WithCancel(context.Background())
	cancel()
	stopped := execScript(stoppedCtx, &scriptRun{name: "stopped", path: p, env: []string{"PATH=/usr/bin:/bin"}, timeout: time.Second}, scriptSignals{})
	if !stopped.stopped || stopped.exitCode != -1 || stopped.startErr != nil || stopped.timedOut {
		t.Errorf("stopped context: stopped %v exit %d startErr %v timedOut %v; want stopped with exit -1", stopped.stopped, stopped.exitCode, stopped.startErr, stopped.timedOut)
	}
}

// startScriptWorker is startProfileWorker with a script check and the
// task-signing keys.
func startScriptWorker(t *testing.T, ctx context.Context, cfg Config, pw ProfileWorkerConfig) <-chan error {
	t.Helper()
	ln, addr := readyListener(t)
	pw.Tier, pw.ReadyAddr, pw.readyListener, pw.deadlineMargin = pwTier, addr, ln, time.Second
	done := make(chan error, 1)
	go func() { done <- RunProfileWorker(ctx, cfg, pw) }()
	deadline := time.Now().Add(10 * time.Second)
	for time.Now().Before(deadline) {
		if resp, err := http.Get("http://" + addr + "/readyz"); err == nil {
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return done
			}
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatal("the worker never became ready")
	return done
}

// End to end on a one-shot worker: a confirm naming a script, with a
// credential naming the same one, runs the script in place of the harness;
// its stdout is the result. A mismatched credential, or a pool worker,
// rejects the task with script-refused and runs nothing.
func TestAScriptRunTaskRunsItsScriptOrIsRefused(t *testing.T) {
	kp, pub := signingKey(t)
	root, check := scriptRoot(t)
	marker := filepath.Join(t.TempDir(), "ran")
	script := filepath.Join(root, "watch.sh")
	writeScript(t, script, "#!/bin/sh\ntouch "+marker+"\necho \"watched $KA_PARAM_CLUSTER\"\n", 0o755)
	sc := &lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "watch.sh", TimeoutSeconds: 30}
	// The harness must never run for a script task.
	harness := stub(t, "echo harness-ran >&2\nexit 7\n")

	for _, tc := range []struct {
		name       string
		oneShot    bool
		credScript string
		want       lib.TaskState
	}{
		{"runs", true, "stall-watch", lib.StateCompleted},
		{"another script in the credential", true, "leeway-watch", lib.StateRejected},
		{"a pool worker", false, "stall-watch", lib.StateRejected},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_ = os.Remove(marker)
			url := startServer(t)
			d := newFakeDispatcher(t, url)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			startScriptWorker(t, ctx, profileWorkerConfig(t, url, harness), ProfileWorkerConfig{
				OneShot: tc.oneShot, TaskSigningKeys: pub, scriptCheck: check})
			task := "task-script-1"
			d.offer(task, profileSubmission(t, task, "run the watch", map[string]string{"cluster": "prod-east"}), 5)
			if a := d.nextAccept(5 * time.Second); !a.Accepted {
				t.Fatalf("answer %+v, want an accept", a)
			}
			d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task, Script: sc,
				ProxyToken: mintProxy(t, kp, task, pwPod, tc.credScript, taskcred.AudienceCredentialProxy)})
			if _, final := drainLeases(d, task, 20*time.Second); !final {
				t.Fatal("no final renewal")
			}
			got := foldTask(t, testClient(t, url), pwProfile, task)
			if got.State != tc.want {
				t.Fatalf("state %q, want %q", got.State, tc.want)
			}
			_, err := os.Stat(marker)
			switch tc.want {
			case lib.StateCompleted:
				if err != nil {
					t.Error("the script didn't run")
				}
				if text := artifactText(got, lib.ArtifactResult); text != "watched prod-east\n" {
					t.Errorf("result %q, want the script's stdout", text)
				}
				// Tool output, not a model answer: no chat layout read off it.
				if a := got.Artifact(lib.ArtifactResult); a != nil {
					for _, p := range a.Parts {
						if p.Kind == "data" {
							t.Errorf("a script's result carries a data part %s, want its stdout alone", p.Data)
						}
					}
				}
			default:
				if err == nil {
					t.Error("a refused script ran")
				}
				if msg := terminalText(t, url, pwProfile, task); !strings.Contains(msg, "script-refused") {
					t.Errorf("terminal %q, want script-refused", msg)
				}
			}
		})
	}
}

// scriptTaskRig is a one-shot worker with a script check and keys, offered
// and accepted one task; the caller sends the confirm.
func scriptTaskRig(t *testing.T, harness []string, pw ProfileWorkerConfig) (url string, d *fakeDispatcher, task string) {
	t.Helper()
	url = startServer(t)
	d = newFakeDispatcher(t, url)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	startScriptWorker(t, ctx, profileWorkerConfig(t, url, harness), pw)
	task = "task-script-2"
	d.offer(task, profileSubmission(t, task, "run the watch", map[string]string{"cluster": "prod-east"}), 5)
	if a := d.nextAccept(5 * time.Second); !a.Accepted {
		t.Fatalf("answer %+v, want an accept", a)
	}
	return url, d, task
}

// A cancel on the task's .in stops a running script (its process group
// killed) and ends the task canceled; an abandon stops it and publishes no
// terminal, the dispatcher's being the one.
func TestARunningScriptIsStoppedByACancelOrAnAbandon(t *testing.T) {
	kp, pub := signingKey(t)
	root, check := scriptRoot(t)
	started := filepath.Join(t.TempDir(), "started")
	writeScript(t, filepath.Join(root, "slow.sh"), "#!/bin/sh\ntouch "+started+"\nsleep 30\necho never\n", 0o755)
	sc := &lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "slow.sh", TimeoutSeconds: 60}
	harness := stub(t, "exit 7\n")
	waitStarted := func() {
		t.Helper()
		deadline := time.Now().Add(10 * time.Second)
		for time.Now().Before(deadline) {
			if _, err := os.Stat(started); err == nil {
				return
			}
			time.Sleep(50 * time.Millisecond)
		}
		t.Fatal("the script never started")
	}

	t.Run("cancel", func(t *testing.T) {
		_ = os.Remove(started)
		url, d, task := scriptTaskRig(t, harness, ProfileWorkerConfig{OneShot: true, TaskSigningKeys: pub, scriptCheck: check})
		d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task, Script: sc,
			ProxyToken: mintProxy(t, kp, task, pwPod, "stall-watch", taskcred.AudienceCredentialProxy)})
		waitStarted()
		env, err := lib.NewCancelEnvelope(gatewayParty, task, "ctx-"+task, "corr-"+task, lib.WithTo(lib.Party{Session: pwProfile}))
		if err != nil {
			t.Fatal(err)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		start := time.Now()
		if err := testClient(t, url).Publish(ctx, lib.TaskInSubject(pwProfile, task), env); err != nil {
			t.Fatal(err)
		}
		if _, final := drainLeases(d, task, 20*time.Second); !final {
			t.Fatal("no final renewal")
		}
		if took := time.Since(start); took > 15*time.Second {
			t.Errorf("the cancel took %s; the script wasn't stopped", took)
		}
		if got := foldTask(t, testClient(t, url), pwProfile, task); got.State != lib.StateCanceled {
			t.Errorf("state %q, want canceled", got.State)
		}
	})

	t.Run("abandon", func(t *testing.T) {
		_ = os.Remove(started)
		url, d, task := scriptTaskRig(t, harness, ProfileWorkerConfig{OneShot: true, TaskSigningKeys: pub, scriptCheck: check})
		d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task, Script: sc,
			ProxyToken: mintProxy(t, kp, task, pwPod, "stall-watch", taskcred.AudienceCredentialProxy)})
		waitStarted()
		d.send(lib.DispatchMessage{Type: lib.DispatchAbandon, TaskID: task, Reason: "deadline-exceeded"})
		time.Sleep(3 * time.Second)
		if got := foldTask(t, testClient(t, url), pwProfile, task); got.Final {
			t.Errorf("an abandoned script task published terminal %q; the dispatcher writes it", got.State)
		}
	})
}

// No script runs without keys to verify its credential, and a confirm
// with no script whose credential names one is refused rather than run as
// a model turn: either way the task is rejected script-refused and neither
// the script nor the harness runs.
func TestAScriptTaskWithoutKeysOrWithoutAScriptConfirmRunsNothing(t *testing.T) {
	kp, pub := signingKey(t)
	root, check := scriptRoot(t)
	ran := filepath.Join(t.TempDir(), "ran")
	writeScript(t, filepath.Join(root, "watch.sh"), "#!/bin/sh\ntouch "+ran+"\n", 0o755)
	harness := stub(t, "touch "+ran+"\nexit 7\n")
	sc := &lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "watch.sh", TimeoutSeconds: 30}
	for name, tc := range map[string]struct {
		keys   string
		script *lib.DispatchScript
	}{
		"no keys on the worker":        {"", sc},
		"malformed keys":               {"not-a-key", sc},
		"no script on the confirm":     {pub, nil},
		"no script and no keys either": {"", nil},
	} {
		t.Run(name, func(t *testing.T) {
			_ = os.Remove(ran)
			url, d, task := scriptTaskRig(t, harness, ProfileWorkerConfig{OneShot: true, TaskSigningKeys: tc.keys, scriptCheck: check})
			d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task, Script: tc.script,
				ProxyToken: mintProxy(t, kp, task, pwPod, "stall-watch", taskcred.AudienceCredentialProxy)})
			if _, final := drainLeases(d, task, 20*time.Second); !final {
				t.Fatal("no final renewal")
			}
			if got := foldTask(t, testClient(t, url), pwProfile, task); got.State != lib.StateRejected {
				t.Errorf("state %q, want rejected", got.State)
			}
			if msg := terminalText(t, url, pwProfile, task); !strings.Contains(msg, "script-refused") {
				t.Errorf("terminal %q, want script-refused", msg)
			}
			if _, err := os.Stat(ran); err == nil {
				t.Error("the script or the harness ran")
			}
		})
	}
}

// A script with nothing to pass gets an empty environment, never the
// worker's; and one that exits 0 with a child still holding its output is
// a success, with the child killed.
func TestAScriptGetsNoInheritedEnvironmentAndLeavesNoChild(t *testing.T) {
	t.Setenv("KA_TEST_WORKER_SECRET", "leaked")
	env, err := scriptEnv(profileSubmission(t, "t1", "x", nil), func(string) string { return "" })
	if err != nil || env == nil || len(env) != 0 {
		t.Fatalf("env %q (nil %v), %v; want empty and not nil", env, env == nil, err)
	}
	res := execScript(context.Background(), &scriptRun{name: "env", path: "/usr/bin/env", env: env, timeout: 10 * time.Second}, scriptSignals{})
	if strings.Contains(res.stdout, "KA_TEST_WORKER_SECRET") {
		t.Errorf("the worker's environment reached the script: %q", res.stdout)
	}

	root, _ := scriptRoot(t)
	marker := filepath.Join(root, "child-alive")
	p := filepath.Join(root, "bg.sh")
	writeScript(t, p, "#!/bin/sh\n(sleep 8; touch "+marker+") &\necho done\nexit 0\n", 0o755)
	r := execScript(context.Background(), &scriptRun{name: "bg", path: p, env: []string{"PATH=/usr/bin:/bin"}, timeout: 30 * time.Second}, scriptSignals{})
	if r.exitCode != 0 || r.timedOut || !strings.HasPrefix(r.stdout, "done") {
		t.Errorf("exit %d timedOut %v stdout %q; want a success", r.exitCode, r.timedOut, r.stdout)
	}
	time.Sleep(9 * time.Second)
	if _, err := os.Stat(marker); err == nil {
		t.Error("the script's child outlived a successful exit")
	}
}

// A cap that falls inside a multi-byte character drops that character's leading bytes, so the
// truncated stdout is valid UTF-8 before its marker.
func TestACappedOutputIsCutOnACharacterBoundary(t *testing.T) {
	b := &cappedBuffer{max: 5}
	_, _ = b.Write([]byte("abcd\u00e9xyz")) // "é" is two bytes, the 5th and 6th
	got := b.text()
	if !utf8.ValidString(got) {
		t.Fatalf("text %q is not valid UTF-8", got)
	}
	if want := "abcd" + scriptTruncated; got != want {
		t.Errorf("text = %q, want %q", got, want)
	}
}

// Only an incomplete character at the cut is trimmed, by at most three bytes, whatever its width
// and wherever the cut falls inside it.
func TestACappedOutputTrimsAtMostThreeBytesAtTheCut(t *testing.T) {
	for _, r := range []string{"\u00e9", "\u20ac", "\U0001F600"} { // two, three and four bytes
		for split := 1; split < len(r); split++ {
			prefix := strings.Repeat("a", 10)
			b := &cappedBuffer{max: len(prefix) + split}
			_, _ = b.Write([]byte(prefix + r + "tail"))
			got := strings.TrimSuffix(b.text(), scriptTruncated)
			if got != prefix {
				t.Errorf("%q cut after %d of its %d bytes: kept %q, want %q", r, split, len(r), got, prefix)
			}
			if trimmed := b.max - len(got); trimmed > utf8.UTFMax-1 {
				t.Errorf("%q cut after %d bytes: trimmed %d bytes, more than %d", r, split, trimmed, utf8.UTFMax-1)
			}
		}
		// A whole character at the cut is kept.
		b := &cappedBuffer{max: len(r)}
		_, _ = b.Write([]byte(r + "tail"))
		if got := b.text(); got != r+scriptTruncated {
			t.Errorf("%q whole at the cut: text %q, want it kept", r, got)
		}
	}
}

// An invalid byte early in a capped output doesn't cost the output after it: the result keeps
// the full cap.
func TestAnInvalidByteEarlyInACappedOutputKeepsTheRest(t *testing.T) {
	b := &cappedBuffer{max: scriptStdoutCap}
	_, _ = b.Write(append([]byte("ok\xff"), bytes.Repeat([]byte("a"), 2*scriptStdoutCap)...))
	got := b.text()
	if want := scriptStdoutCap + len(scriptTruncated); len(got) != want {
		t.Errorf("text of %d bytes, want %d (the cap and the marker)", len(got), want)
	}
	if !strings.HasPrefix(got, "ok\xffaaa") {
		t.Errorf("text starts %q, want the script's bytes as written", got[:8])
	}
}

// A script that exits 0 while a child it started still holds its stdout, with its bound passing
// before the worker stops waiting on the pipe, is reported by its exit, not as a timeout: the
// script finished inside its bound.
func TestAScriptThatExitsZeroWithAChildHoldingItsOutputIsNotATimeout(t *testing.T) {
	root, _ := scriptRoot(t)
	p := filepath.Join(root, "linger.sh")
	writeScript(t, p, "#!/bin/sh\nsleep 30 &\necho done\nexit 0\n", 0o755)
	// The bound is shorter than the grace the worker gives a held pipe, so it passes while the
	// child holds stdout, and long enough for the script to start and exit on a loaded machine.
	timeout := scriptKillGrace * 4 / 5
	r := execScript(context.Background(), &scriptRun{name: "linger", path: p, env: []string{"PATH=/usr/bin:/bin"}, timeout: timeout}, scriptSignals{})
	if r.timedOut || r.exitCode != 0 || r.startErr != nil || !strings.HasPrefix(r.stdout, "done") {
		t.Errorf("timedOut %v exit %d startErr %v stdout %q; want a success by its exit", r.timedOut, r.exitCode, r.startErr, r.stdout)
	}
}

// The directories on the path the confirm names are checked as well as the resolved file's: a
// symlinked directory, or a group-writable one, on the named path is refused even when the file
// it leads to passes every check, and a world-writable directory on the resolved path is refused
// even when the named path's directories pass.
func TestAScriptsNamedPathsDirectoriesAreCheckedToo(t *testing.T) {
	root, check := scriptRoot(t)
	good := filepath.Join(root, "helpers", "watch.sh")
	writeScript(t, good, "#!/bin/sh\necho ok\n", 0o755)
	if err := os.Symlink(filepath.Join(root, "helpers"), filepath.Join(root, "linked")); err != nil {
		t.Fatal(err)
	}
	openDir := filepath.Join(root, "open")
	if err := os.Mkdir(openDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(openDir, 0o775); err != nil { // past the umask
		t.Fatal(err)
	}
	if err := os.Symlink(good, filepath.Join(openDir, "watch.sh")); err != nil {
		t.Fatal(err)
	}
	// A named path whose own directories pass, through a symlinked file, still resolves.
	tidy := filepath.Join(root, "tidy")
	if err := os.Mkdir(tidy, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(good, filepath.Join(tidy, "watch.sh")); err != nil {
		t.Fatal(err)
	}
	if got, err := check.resolve(lib.ScriptRoot + "tidy/watch.sh"); err != nil || got != good {
		t.Fatalf("a symlinked file in a sound directory: %q, %v; want the target", got, err)
	}
	// A named path whose own directories pass, through a symlinked file whose target lies in a
	// world-writable directory: only the resolved file's chain is unsound.
	loose := filepath.Join(root, "loose", "watch.sh")
	writeScript(t, loose, "#!/bin/sh\necho ok\n", 0o755)
	if err := os.Chmod(filepath.Dir(loose), 0o777); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(loose, filepath.Join(tidy, "loose.sh")); err != nil {
		t.Fatal(err)
	}
	for name, p := range map[string]string{
		"a symlinked directory on the named path":              lib.ScriptRoot + "linked/watch.sh",
		"a group-writable directory on the named path":         lib.ScriptRoot + "open/watch.sh",
		"a world-writable directory on the resolved path only": lib.ScriptRoot + "tidy/loose.sh",
	} {
		if got, err := check.resolve(p); err == nil {
			t.Errorf("%s: resolved to %q; want a refusal", name, got)
		}
	}
}

// A script file may be one symlink straight to its file, absolute or relative, and no more: a link
// to a link (whose own directory the other checks don't reach) or a link through a symlinked
// directory is refused.
func TestAScriptsSymlinkMustLeadStraightToItsFile(t *testing.T) {
	root, check := scriptRoot(t)
	good := filepath.Join(root, "helpers", "watch.sh")
	writeScript(t, good, "#!/bin/sh\necho ok\n", 0o755)
	tidy := filepath.Join(root, "tidy")
	if err := os.Mkdir(tidy, 0o755); err != nil {
		t.Fatal(err)
	}
	openDir := filepath.Join(root, "open")
	if err := os.Mkdir(openDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(openDir, 0o777); err != nil { // past the umask
		t.Fatal(err)
	}
	links := map[string]string{
		"tidy/abs.sh":     good,
		"tidy/rel.sh":     "../helpers/watch.sh",
		"open/hop.sh":     good,
		"tidy/in.sh":      filepath.Join(openDir, "hop.sh"),
		"tidy/hop.sh":     good,
		"tidy/chain.sh":   "hop.sh",
		"linkdir":         "helpers",
		"tidy/viadir.sh":  "../linkdir/watch.sh",
		"tidy/selfdir.sh": "../tidy/../helpers/watch.sh",
	}
	for name, target := range links {
		if err := os.Symlink(target, filepath.Join(root, name)); err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range []string{"tidy/abs.sh", "tidy/rel.sh", "tidy/selfdir.sh"} {
		if got, err := check.resolve(lib.ScriptRoot + name); err != nil || got != good {
			t.Errorf("one link straight to the file (%s -> %s): %q, %v; want the target", name, links[name], got, err)
		}
	}
	for name, why := range map[string]string{
		"tidy/in.sh":     "a link to a link in a world-writable directory",
		"tidy/chain.sh":  "a link to a link in a sound directory",
		"tidy/viadir.sh": "a link through a symlinked directory",
	} {
		if got, err := check.resolve(lib.ScriptRoot + name); err == nil || !strings.Contains(err.Error(), "one link to its file") {
			t.Errorf("%s (%s): %q, %v; want it refused as more than one link", why, name, got, err)
		}
	}
}

// A submission whose own trigger or child script names a script is a script task's even when the confirm carries
// no script and the task credential names none (or there is no credential at all): it is
// rejected script-refused and never falls through to a model turn.
func TestASubmissionNamingAScriptNeverRunsAsAModelTurn(t *testing.T) {
	kp, pub := signingKey(t)
	_, check := scriptRoot(t)
	ran := filepath.Join(t.TempDir(), "ran")
	harness := stub(t, "touch "+ran+"\nexit 7\n")
	const scriptAuthority = `{"grants":{"capability":{"key":"cap-a","revision":1}},"trigger":{"name":"schedule/stall-watch","origin":"builtin","script":"stall-watch"}}`
	const childScriptAuthority = `{"grants":{"capability":{"key":"cap-a","revision":1}},"childScript":"stall-watch"}`
	for name, tc := range map[string]struct {
		token     func(task string) string
		authority string
		want      string
	}{
		"no task credential":                    {func(string) string { return "" }, scriptAuthority, "submission's trigger"},
		"a credential whose trigger names none": {func(task string) string { return mintProxy(t, kp, task, pwPod, "", taskcred.AudienceCredentialProxy) }, scriptAuthority, "submission's trigger"},
		"an authority block that can't be read": {func(string) string { return "" }, `[1]`, "authority block can't be read"},
		// A script child (#8282): its own claim marks it, in the
		// submission or in the credential.
		"a submission naming a child script": {func(string) string { return "" }, childScriptAuthority, "submission's child script"},
		"a credential naming a child script": {func(task string) string {
			t.Helper()
			tok, err := taskcred.Mint(kp, taskcred.Claims{Task: task, Profile: pwProfile, Tier: "read", Pod: pwPod,
				PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: taskcred.AudienceCredentialProxy,
				Expires: time.Now().Add(10 * time.Minute), ChildScript: "stall-watch",
				Target: &taskcred.Target{Project: "proj-a", Location: "us-central1", Cluster: "prod-east"}})
			if err != nil {
				t.Fatal(err)
			}
			return tok
		}, `{"grants":{"capability":{"key":"cap-a","revision":1}}}`, "task credential"},
	} {
		token := tc.token
		t.Run(name, func(t *testing.T) {
			_ = os.Remove(ran)
			url := startServer(t)
			d := newFakeDispatcher(t, url)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			startScriptWorker(t, ctx, profileWorkerConfig(t, url, harness), ProfileWorkerConfig{OneShot: true, TaskSigningKeys: pub, scriptCheck: check})
			task := "task-script-3"
			origin := profileSubmission(t, task, "run the watch", map[string]string{"cluster": "prod-east"})
			origin.Authority = []byte(tc.authority)
			d.offer(task, origin, 5)
			if a := d.nextAccept(5 * time.Second); !a.Accepted {
				t.Fatalf("answer %+v, want an accept", a)
			}
			d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task, ProxyToken: token(task)})
			if _, final := drainLeases(d, task, 20*time.Second); !final {
				t.Fatal("no final renewal")
			}
			if got := foldTask(t, testClient(t, url), pwProfile, task); got.State != lib.StateRejected {
				t.Errorf("state %q, want rejected", got.State)
			}
			if msg := terminalText(t, url, pwProfile, task); !strings.Contains(msg, "script-refused") || !strings.Contains(msg, tc.want) {
				t.Errorf("terminal %q, want script-refused naming %q", msg, tc.want)
			}
			if _, err := os.Stat(ran); err == nil {
				t.Error("the harness ran a model turn for a script task")
			}
		})
	}
}

// End to end: a script that exits non-zero ends the task failed script-failed with its exit code,
// one that runs past its bound ends it failed script-timeout, and the worker's log line for a run
// carries the stderr's size, never its text.
func TestAScriptsFailureAndTimeoutAreItsTerminalsAndOnlyItsStderrSizeIsLogged(t *testing.T) {
	const sentinel = "STDERR-SENTINEL-41c9"
	kp, pub := signingKey(t)
	root, check := scriptRoot(t)
	writeScript(t, filepath.Join(root, "fail.sh"), "#!/bin/sh\necho "+sentinel+" >&2\nexit 3\n", 0o755)
	writeScript(t, filepath.Join(root, "slow.sh"), "#!/bin/sh\nsleep 30\n", 0o755)
	harness := stub(t, "exit 7\n")
	for _, tc := range []struct {
		name, file string
		want       []string
	}{
		{"fails", "fail.sh", []string{"reason: script-failed", "exited 3"}},
		{"times out", "slow.sh", []string{"reason: script-timeout", "1s bound"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs := &syncBuffer{}
			url := startServer(t)
			d := newFakeDispatcher(t, url)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			cfg := profileWorkerConfig(t, url, harness)
			cfg.Logger = slog.New(slog.NewTextHandler(logs, nil))
			startScriptWorker(t, ctx, cfg, ProfileWorkerConfig{OneShot: true, TaskSigningKeys: pub, scriptCheck: check})
			task := "task-script-4"
			d.offer(task, profileSubmission(t, task, "run the watch", nil), 5)
			if a := d.nextAccept(5 * time.Second); !a.Accepted {
				t.Fatalf("answer %+v, want an accept", a)
			}
			d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task,
				Script:     &lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + tc.file, TimeoutSeconds: 1},
				ProxyToken: mintProxy(t, kp, task, pwPod, "stall-watch", taskcred.AudienceCredentialProxy)})
			if _, final := drainLeases(d, task, 20*time.Second); !final {
				t.Fatal("no final renewal")
			}
			if got := foldTask(t, testClient(t, url), pwProfile, task); got.State != lib.StateFailed {
				t.Errorf("state %q, want failed", got.State)
			}
			msg := terminalText(t, url, pwProfile, task)
			for _, w := range tc.want {
				if !strings.Contains(msg, w) {
					t.Errorf("terminal %q, want %q in it", msg, w)
				}
			}
			out := logs.String()
			if !strings.Contains(out, "script ran") || !strings.Contains(out, "stderrBytes=") {
				t.Errorf("no script-ran log line with the stderr's size in:\n%s", out)
			}
			if tc.file == "fail.sh" && !strings.Contains(out, fmt.Sprintf("stderrBytes=%d", len(sentinel)+1)) {
				t.Errorf("the log line doesn't carry the stderr's %d bytes:\n%s", len(sentinel)+1, out)
			}
			if strings.Contains(out, sentinel) {
				t.Errorf("the script's stderr text reached the log:\n%s", out)
			}
		})
	}
}

// prepareScript bounds a script by its own timeout within what is left of the task's deadline,
// and refuses one with no time left.
func TestAScriptsBoundIsItsTimeoutWithinTheTasksDeadline(t *testing.T) {
	kp, pub := signingKey(t)
	root, check := scriptRoot(t)
	writeScript(t, filepath.Join(root, "watch.sh"), "#!/bin/sh\necho ok\n", 0o755)
	w := &profileWorker{cfg: Config{PodName: pwPod}, pw: ProfileWorkerConfig{OneShot: true, TaskSigningKeys: pub, scriptCheck: check}}
	heldFor := func(timeoutSeconds int) *held {
		return &held{offer: lib.DispatchMessage{TaskID: "t1"}, origin: profileSubmission(t, "t1", "x", nil),
			proxyToken: mintProxy(t, kp, "t1", pwPod, "stall-watch", taskcred.AudienceCredentialProxy),
			script:     &lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "watch.sh", TimeoutSeconds: timeoutSeconds}}
	}
	for name, tc := range map[string]struct {
		timeoutSeconds int
		taskDeadline   time.Duration
		want           time.Duration
	}{
		"the script's timeout, inside the deadline": {2, 10 * time.Second, 2 * time.Second},
		"the deadline, inside the script's timeout": {60, 10 * time.Second, 10 * time.Second},
	} {
		sr, why := w.prepareScript(heldFor(tc.timeoutSeconds), tc.taskDeadline)
		if why != "" || sr == nil || sr.timeout != tc.want {
			t.Errorf("%s: bound %v, refusal %q; want a bound of %s", name, boundOf(sr), why, tc.want)
		}
	}
	for name, deadline := range map[string]time.Duration{"no time left": 0, "past the deadline": -time.Second} {
		if sr, why := w.prepareScript(heldFor(60), deadline); sr != nil || !strings.Contains(why, "no time is left") {
			t.Errorf("%s: bound %v, refusal %q; want it refused for the deadline", name, boundOf(sr), why)
		}
	}
}

// A script is told when the worker will kill it, as KA_SCRIPT_DEADLINE: the start plus the
// bound prepareScript chose, the smaller of its own timeout and what is left of the task's
// deadline, in whole unix seconds.
func TestAScriptIsToldTheDeadlineItsBoundSets(t *testing.T) {
	kp, pub := signingKey(t)
	root, check := scriptRoot(t)
	writeScript(t, filepath.Join(root, "watch.sh"), "#!/bin/sh\necho ok\n", 0o755)
	w := &profileWorker{cfg: Config{PodName: pwPod}, pw: ProfileWorkerConfig{OneShot: true, TaskSigningKeys: pub, scriptCheck: check}}
	heldFor := func(timeoutSeconds int) *held {
		return &held{offer: lib.DispatchMessage{TaskID: "t1"}, origin: profileSubmission(t, "t1", "x", nil),
			proxyToken: mintProxy(t, kp, "t1", pwPod, "stall-watch", taskcred.AudienceCredentialProxy),
			script:     &lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "watch.sh", TimeoutSeconds: timeoutSeconds}}
	}
	for name, tc := range map[string]struct {
		timeoutSeconds int
		taskDeadline   time.Duration
		want           time.Duration
	}{
		"the script's timeout, inside the task's deadline": {120, time.Hour, 120 * time.Second},
		"the task's deadline, inside the script's timeout": {3600, 300 * time.Second, 300 * time.Second},
	} {
		// Taken before prepareScript: where the task's deadline is the tighter
		// limit, the stamped deadline is prepareScript's time plus it.
		before := time.Now()
		sr, why := w.prepareScript(heldFor(tc.timeoutSeconds), tc.taskDeadline)
		if why != "" || sr == nil {
			t.Fatalf("%s: refused: %q", name, why)
		}
		// env itself prints what the script was given.
		sr.path = "/usr/bin/env"
		res := execScript(context.Background(), sr, scriptSignals{})
		after := time.Now()
		if res.exitCode != 0 || res.startErr != nil {
			t.Fatalf("%s: env: exit %d, %v", name, res.exitCode, res.startErr)
		}
		got, ok := scriptDeadlineIn(res.stdout)
		if !ok {
			t.Fatalf("%s: no %s in the script's environment: %q", name, scriptDeadlineEnv, res.stdout)
		}
		if lo, hi := before.Add(tc.want).Unix(), after.Add(tc.want).Unix(); got < lo || got > hi {
			t.Errorf("%s: %s=%d; want the start plus %s, in [%d, %d]", name, scriptDeadlineEnv, got, tc.want, lo, hi)
		}
	}
}

// The deadline is floored to a whole second, never rounded up past the kill, and adding it
// leaves the run's own environment as it was.
func TestTheScriptDeadlineIsFlooredAndAddedToACopy(t *testing.T) {
	now := time.Unix(1000, 900_000_000) // 1000.9 s
	env := make([]string, 1, 4)
	env[0] = "PATH=/usr/bin:/bin"
	got := withScriptDeadline(env, now, 2*time.Second)
	if want := []string{"PATH=/usr/bin:/bin", scriptDeadlineEnv + "=1002"}; !slices.Equal(got, want) {
		t.Errorf("env %q; want %q (1000.9 s plus 2 s, floored)", got, want)
	}
	if spare := env[:cap(env)]; spare[1] != "" {
		t.Errorf("the run's own environment was written past its length: %q", spare)
	}
	if got := withScriptDeadline(nil, now, 0); len(got) != 1 || got[0] != scriptDeadlineEnv+"=1000" {
		t.Errorf("an empty environment gave %q; want only the deadline", got)
	}
}

// A script killed at its bound was told a deadline no later than the kill.
func TestAScriptKilledAtItsBoundWasToldADeadlineBeforeTheKill(t *testing.T) {
	root, _ := scriptRoot(t)
	p := filepath.Join(root, "slow.sh")
	writeScript(t, p, "#!/bin/sh\necho \"$KA_SCRIPT_DEADLINE\"\nsleep 30\n", 0o755)
	res := execScript(context.Background(), &scriptRun{name: "slow", path: p, env: []string{"PATH=/usr/bin:/bin"}, timeout: 3 * time.Second}, scriptSignals{})
	killedBy := time.Now().Unix()
	if !res.timedOut {
		t.Fatalf("the script wasn't killed at its bound: %+v", res)
	}
	told, err := strconv.ParseInt(strings.TrimSpace(res.stdout), 10, 64)
	if err != nil {
		t.Fatalf("the script printed %q, not a deadline: %v", res.stdout, err)
	}
	if told > killedBy {
		t.Errorf("told %d, but killed by %d", told, killedBy)
	}
}

// A script that starts some time after it was prepared, where the task's deadline is the
// tighter of its two limits, is told and killed at that deadline, not at its start plus the
// bound prepareScript measured: setup time between the two never pushes either past the task's
// deadline.
func TestASlowStartingScriptIsStillToldTheTasksDeadline(t *testing.T) {
	kp, pub := signingKey(t)
	root, check := scriptRoot(t)
	writeScript(t, filepath.Join(root, "watch.sh"), "#!/bin/sh\necho ok\n", 0o755)
	w := &profileWorker{cfg: Config{PodName: pwPod}, pw: ProfileWorkerConfig{OneShot: true, TaskSigningKeys: pub, scriptCheck: check}}
	h := &held{offer: lib.DispatchMessage{TaskID: "t1"}, origin: profileSubmission(t, "t1", "x", nil),
		proxyToken: mintProxy(t, kp, "t1", pwPod, "stall-watch", taskcred.AudienceCredentialProxy),
		script:     &lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "watch.sh", TimeoutSeconds: 600}}
	prepared := time.Now()
	sr, why := w.prepareScript(h, 10*time.Second)
	if why != "" || sr == nil {
		t.Fatalf("refused: %q", why)
	}
	time.Sleep(3 * time.Second) // the run's setup, between prepareScript and the start
	sr.path = "/usr/bin/env"
	res := execScript(context.Background(), sr, scriptSignals{})
	got, ok := scriptDeadlineIn(res.stdout)
	if !ok {
		t.Fatalf("no %s in the script's environment: %q", scriptDeadlineEnv, res.stdout)
	}
	if limit := prepared.Add(10 * time.Second).Add(time.Second).Unix(); got > limit {
		t.Errorf("%s=%d is past the task's deadline (%d): it was measured from the start, not the end", scriptDeadlineEnv, got, limit)
	}
	// And the kill follows it: a script that would outlive the task's deadline is cut there.
	p := filepath.Join(root, "slow.sh")
	writeScript(t, p, "#!/bin/sh\nsleep 60\n", 0o755)
	slow := &scriptRun{name: "slow", path: p, env: []string{"PATH=/usr/bin:/bin"}, timeout: 2 * time.Minute, end: time.Now().Add(5 * time.Second)}
	began := time.Now()
	r := execScript(context.Background(), slow, scriptSignals{})
	if r.notStarted {
		t.Fatalf("the run missed its 5s window before starting: %+v", r)
	}
	if !r.timedOut {
		t.Fatalf("a script past the task's deadline wasn't killed at its bound: %+v", r)
	}
	if took := time.Since(began); took > 40*time.Second {
		t.Errorf("killed after %s: the timer ran to the script's own timeout, not the task's deadline", took)
	}
	// Its reason names the bound it was held to, in whole seconds, and that the task's deadline
	// cut it; not the two minutes its timeoutSeconds gave.
	if r.bound <= 0 || r.bound > 5*time.Second {
		t.Errorf("held to %s; want the task deadline's cut of at most 5s", r.bound)
	}
	if why := scriptTimeoutReason("slow", slow.timeout, r); strings.Contains(why, "2m0s") || !strings.Contains(why, "cut to the task's deadline") || strings.Contains(why, ".") {
		t.Errorf("reason %q; want the bound it was held to, whole seconds, cut to the task's deadline", why)
	}
	if why := scriptTimeoutReason("slow", time.Minute, scriptResult{timedOut: true, bound: time.Minute}); why != "reason: script-timeout - script slow ran past its 1m0s bound" {
		t.Errorf("a run held to its own timeout: reason %q", why)
	}
}

// The delegate's reserve falls inside the bound the kill timer uses, however tight the task's
// deadline: reserve-length before that bound's end, never before the end of timeoutSeconds.
func TestTheDelegateReserveFallsInsideATightTaskDeadline(t *testing.T) {
	start := time.Unix(10_000, 0)
	tight := &scriptRun{timeout: 10 * time.Minute, end: start.Add(time.Minute)}
	if got, want := scriptDelegateReserveAt(tight, start), start.Add(time.Minute-childWaitReserve(time.Minute)); !got.Equal(want) {
		t.Errorf("reserve at %s; want %s, inside the task's deadline", got.Sub(start), want.Sub(start))
	}
	loose := &scriptRun{timeout: 10 * time.Minute, end: start.Add(time.Hour)}
	if got, want := scriptDelegateReserveAt(loose, start), start.Add(10*time.Minute-childWaitReserve(10*time.Minute)); !got.Equal(want) {
		t.Errorf("reserve at %s; want %s, from timeoutSeconds", got.Sub(start), want.Sub(start))
	}
}

// A run whose task deadline ran out during its setup doesn't start the script at all.
func TestAScriptWhoseDeadlinePassedDuringSetupDoesNotStart(t *testing.T) {
	root, _ := scriptRoot(t)
	marker := filepath.Join(root, "ran")
	p := filepath.Join(root, "late.sh")
	writeScript(t, p, "#!/bin/sh\ntouch "+marker+"\n", 0o755)
	r := execScript(context.Background(), &scriptRun{name: "late", path: p, env: []string{"PATH=/usr/bin:/bin"}, timeout: time.Minute, end: time.Now().Add(-time.Second)}, scriptSignals{})
	if !r.timedOut {
		t.Errorf("result %+v; want it timed out", r)
	}
	if _, err := os.Stat(marker); err == nil {
		t.Error("the script ran after its task's deadline had passed")
	}
	if why := scriptTimeoutReason("late", time.Minute, r); !strings.Contains(why, "passed before script late could start") {
		t.Errorf("reason %q; want it to say the script never started", why)
	}
	// A SIGTERM during the setup is still an eviction, not a timeout.
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	ev := execScript(ctx, &scriptRun{name: "late", path: p, env: []string{"PATH=/usr/bin:/bin"}, timeout: time.Minute, end: time.Now().Add(-time.Second)}, scriptSignals{})
	if !ev.stopped || ev.timedOut {
		t.Errorf("result %+v; want it stopped, not timed out", ev)
	}
}

// scriptDeadlineIn is KA_SCRIPT_DEADLINE's value in env's output, if there is exactly one.
func scriptDeadlineIn(out string) (int64, bool) {
	var vals []string
	for _, line := range strings.Split(out, "\n") {
		if v, ok := strings.CutPrefix(line, scriptDeadlineEnv+"="); ok {
			vals = append(vals, v)
		}
	}
	if len(vals) != 1 {
		return 0, false
	}
	n, err := strconv.ParseInt(vals[0], 10, 64)
	return n, err == nil
}

// boundOf is a prepared run's bound, or nil for none: what a failure prints, not the run's
// environment.
func boundOf(sr *scriptRun) any {
	if sr == nil {
		return nil
	}
	return sr.timeout
}

// statSession reads the session field after the command name's last ")", whatever the name holds,
// and sessionMembers lists the live processes in one session from a /proc-shaped tree, skipping
// zombies, other sessions, entries that aren't pids and stat lines it can't read.
func TestASessionsMembersAreReadFromProcStat(t *testing.T) {
	for line, want := range map[string]struct {
		sid      int
		live, ok bool
	}{
		"412 (sleep) S 400 412 412 0 -1 4194560": {412, true, true},
		"413 (a) b) (c) R 412 413 412 0 -1":      {412, true, true},
		"414 (sh) Z 412 412 412 0 -1":            {412, false, true},
		"415 (x y) S 1 415 9 0":                  {9, true, true},
		"416 sleep S 1 2 3":                      {0, false, false},
		"417 (sleep) S 1 2":                      {0, false, false},
		"418 (sleep) S 1 2 three":                {0, false, false},

		// Read from the first ")", this name's fields would be "Z 1 2) S", which don't parse.
		"419 (a) Z 1 2) S 400 419 77 0": {77, true, true},
	} {
		sid, live, ok := statSession(line)
		if sid != want.sid || live != want.live || ok != want.ok {
			t.Errorf("%q: sid %d live %v ok %v; want %d %v %v", line, sid, live, ok, want.sid, want.live, want.ok)
		}
	}

	proc := t.TempDir()
	for name, stat := range map[string]string{
		"412":  "412 (sh) S 400 412 412 0 -1\n",
		"413":  "413 (perl) S 412 413 412 0 -1\n",
		"414":  "414 (sleep) Z 412 412 412 0 -1\n",
		"415":  "415 (other) S 1 415 415 0 -1\n",
		"416":  "garbage\n",
		"self": "412 (sh) S 400 412 412 0 -1\n",
	} {
		if err := os.Mkdir(filepath.Join(proc, name), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(proc, name, "stat"), []byte(stat), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Mkdir(filepath.Join(proc, "417"), 0o755); err != nil { // exited: no stat
		t.Fatal(err)
	}
	got := sessionMembers(proc, 412)
	slices.Sort(got)
	if !slices.Equal(got, []int{412, 413}) {
		t.Errorf("members of session 412: %v; want [412 413]", got)
	}
	if got := sessionMembers(filepath.Join(proc, "missing"), 412); got != nil {
		t.Errorf("no proc tree: %v; want nothing", got)
	}
}

// killSessionSelfEnv tells a re-run of this test binary to be the process killSession must spare.
const killSessionSelfEnv = "WORKER_ADAPTER_TEST_KILL_SESSION_SELF"

// killSessionSweptMarker is what the child prints once its sweep returns.
const killSessionSweptMarker = "kill-session-swept"

// killSession never signals the worker, even when procRoot lists it in the target session. The
// sweep runs in a child copy of the test binary, so a sweep that kills itself fails the test
// rather than ending the run.
func TestKillSessionSparesTheWorkerListedInTheSession(t *testing.T) {
	const sid = 4242
	if proc := os.Getenv(killSessionSelfEnv); proc != "" {
		self := fmt.Sprint(os.Getpid())
		if err := os.Mkdir(filepath.Join(proc, self), 0o755); err != nil {
			t.Fatal(err)
		}
		stat := fmt.Sprintf("%s (worker) S 1 %d %d 0 -1\n", self, sid, sid)
		if err := os.WriteFile(filepath.Join(proc, self, "stat"), []byte(stat), 0o644); err != nil {
			t.Fatal(err)
		}
		if !slices.Contains(sessionMembers(proc, sid), os.Getpid()) {
			t.Fatalf("the worker is not a member of session %d, so the sweep would test nothing", sid)
		}
		killSession(proc, sid)
		fmt.Println(killSessionSweptMarker)
		return
	}

	cmd := exec.Command(os.Args[0], "-test.run=^"+t.Name()+"$") // #nosec G204 -- the test binary itself
	cmd.Env = append(os.Environ(), killSessionSelfEnv+"="+t.TempDir())
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("the child failed (signal: killed means the sweep killed the worker): %v\n%s", err, out)
	}
	if !strings.Contains(string(out), killSessionSweptMarker) {
		t.Fatalf("the child never swept the session:\n%s", out)
	}
}

// getsid is the session id of pid.
func getsid(t *testing.T, pid int) int {
	t.Helper()
	sid, _, errno := syscall.RawSyscall(syscall.SYS_GETSID, uintptr(pid), 0, 0)
	if errno != 0 {
		t.Fatalf("getsid(%d): %v", pid, errno)
	}
	return int(sid)
}

// waitForPID is the pid written to file once it holds one.
func waitForPID(t *testing.T, file string) int {
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for time.Now().Before(deadline) {
		if b, err := os.ReadFile(file); err == nil {
			var pid int
			if _, err := fmt.Sscanf(strings.TrimSpace(string(b)), "%d", &pid); err == nil && pid > 0 {
				return pid
			}
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("no pid in %s", file)
	return 0
}

// waitGone fails unless pid has exited (or is a zombie, which runs nothing) within bound.
func waitGone(t *testing.T, pid int, bound time.Duration, what string) {
	t.Helper()
	deadline := time.Now().Add(bound)
	for {
		if syscall.Kill(pid, 0) != nil {
			return
		}
		if b, err := os.ReadFile(fmt.Sprintf("/proc/%d/stat", pid)); err == nil {
			if _, live, ok := statSession(string(b)); ok && !live {
				return
			}
		}
		if time.Now().After(deadline) {
			t.Fatalf("%s (pid %d) is still running", what, pid)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// A script runs as the leader of a session of its own: its session id is its pid, not the
// worker's session.
func TestAScriptRunsInASessionOfItsOwn(t *testing.T) {
	root, _ := scriptRoot(t)
	pidFile := filepath.Join(root, "pid")
	p := filepath.Join(root, "sid.sh")
	writeScript(t, p, "#!/bin/sh\necho $$ > "+pidFile+"\nsleep 30\n", 0o755)
	done := make(chan scriptResult, 1)
	go func() {
		done <- execScript(context.Background(), &scriptRun{name: "sid", path: p, env: []string{"PATH=/usr/bin:/bin"}, timeout: 20 * time.Second}, scriptSignals{})
	}()
	pid := waitForPID(t, pidFile)
	got := getsid(t, pid)
	mine := getsid(t, os.Getpid())
	_ = syscall.Kill(-pid, syscall.SIGKILL)
	<-done
	if got != pid || got == mine {
		t.Errorf("the script's session is %d (its pid %d, the worker's session %d); want its own pid", got, pid, mine)
	}
}

// On Linux, a process the script started in a process group of its own, but still in the
// script's session, is killed at the script's bound by the session sweep: the group kill alone
// misses it. Skipped where there is no /proc.
func TestAScriptsBoundKillsItsWholeSession(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("the session sweep reads /proc, which only Linux has")
	}
	if _, err := exec.LookPath("perl"); err != nil {
		t.Skip("perl is needed to start a process in a process group of its own")
	}
	root, _ := scriptRoot(t)
	pidFile := filepath.Join(root, "child")
	p := filepath.Join(root, "group.sh")
	writeScript(t, p, "#!/bin/sh\nperl -e 'setpgrp(0, 0); open(my $f, \">\", $ARGV[0]) or die; print $f $$; close($f); exec \"sleep\", \"300\"' "+pidFile+" >/dev/null 2>&1 &\nsleep 300\n", 0o755)
	done := make(chan scriptResult, 1)
	go func() {
		done <- execScript(context.Background(), &scriptRun{name: "group", path: p, env: []string{"PATH=/usr/bin:/bin"}, timeout: 3 * time.Second}, scriptSignals{})
	}()
	child := waitForPID(t, pidFile)
	t.Cleanup(func() { _ = syscall.Kill(child, syscall.SIGKILL) })
	if pgid, err := syscall.Getpgid(child); err != nil || pgid != child {
		t.Fatalf("the child's group is %d (%v); want its own, %d", pgid, err, child)
	}
	res := <-done
	if !res.timedOut {
		t.Errorf("timedOut %v exit %d; want the bound to end it", res.timedOut, res.exitCode)
	}
	waitGone(t, child, 2*time.Second, "a child in its own process group but the script's session")
}

// A process the script started in a session of its own leaves the script's group and session, so
// neither kill reaches it. As the worker container's pid 1 the worker also kills every other
// process in the pid namespace, at the bound and after the script exits, and then reaps. A test
// can't be pid 1, and kill(-1) from here would reach every process the user owns, so the
// namespace-wide kill is stood in for by one that kills the child the script recorded: what this
// shows is that such a child survives the group and session kills, and that the namespace-wide
// kill runs, and the reap after the script's own Wait, only when the worker is pid 1.
func TestAScriptsKillAsInitReachesAChildInASessionOfItsOwn(t *testing.T) {
	if _, err := exec.LookPath("perl"); err != nil {
		t.Skip("perl is needed to start a process in a session of its own")
	}
	for _, tc := range []struct {
		name   string
		body   string
		bound  time.Duration
		asInit bool
	}{
		{"bound, not init", "sleep 300\n", 2 * time.Second, false},
		{"bound, init", "sleep 300\n", 2 * time.Second, true},
		{"exit, not init", "exit 0\n", 20 * time.Second, false},
		{"exit, init", "exit 0\n", 20 * time.Second, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			root, _ := scriptRoot(t)
			pidFile, scriptPIDFile := filepath.Join(root, "child"), filepath.Join(root, "script")
			p := filepath.Join(root, "detach.sh")
			writeScript(t, p, "#!/bin/sh\necho $$ > "+scriptPIDFile+"\n"+
				"perl -MPOSIX -e 'POSIX::setsid(); open(my $f, \">\", $ARGV[0]) or die; print $f $$; close($f); exec \"sleep\", \"300\"' "+pidFile+" >/dev/null 2>&1 &\n"+
				"while [ ! -s "+pidFile+" ]; do sleep 0.05; done\n"+tc.body, 0o755)
			var killed, reaped int
			var scriptGoneAtReap bool
			prevPID, prevKill, prevReap := adapterPID, killEveryoneButMe, reapKilledChildren
			t.Cleanup(func() { adapterPID, killEveryoneButMe, reapKilledChildren = prevPID, prevKill, prevReap })
			if tc.asInit {
				adapterPID = func() int { return containerInitPID }
			} else {
				// The package stands in as init by default (TestMain); this
				// leg is the adapter as an ordinary process.
				adapterPID = os.Getpid
			}
			killEveryoneButMe = func() {
				killed++
				if b, err := os.ReadFile(pidFile); err == nil {
					var pid int
					if _, err := fmt.Sscanf(strings.TrimSpace(string(b)), "%d", &pid); err == nil && pid > 0 {
						_ = syscall.Kill(pid, syscall.SIGKILL)
					}
				}
			}
			reapKilledChildren = func(time.Duration) {
				reaped++
				// Wait has reaped the script by now: its pid is gone.
				var pid int
				if b, err := os.ReadFile(scriptPIDFile); err == nil {
					_, _ = fmt.Sscanf(strings.TrimSpace(string(b)), "%d", &pid)
				}
				scriptGoneAtReap = pid > 0 && syscall.Kill(pid, 0) != nil
			}
			res := execScript(context.Background(), &scriptRun{name: "detach", path: p, env: []string{"PATH=/usr/bin:/bin"}, timeout: tc.bound}, scriptSignals{})
			child := waitForPID(t, pidFile)
			t.Cleanup(func() { _ = syscall.Kill(child, syscall.SIGKILL) })
			if res.startErr != nil {
				t.Fatal(res.startErr)
			}
			if tc.asInit {
				waitGone(t, child, 2*time.Second, "a child in a session of its own")
				if killed == 0 || reaped != 1 || !scriptGoneAtReap {
					t.Errorf("as init: namespace kills %d, reaps %d, script reaped first %v; want at least one kill, one reap after the script's Wait", killed, reaped, scriptGoneAtReap)
				}
				return
			}
			if killed != 0 || reaped != 0 {
				t.Errorf("not init: namespace kills %d, reaps %d; want none", killed, reaped)
			}
			if syscall.Kill(child, 0) != nil {
				t.Error("not init, the child in a session of its own is gone; the group and session kills shouldn't reach it, so this test no longer shows what the namespace-wide kill adds")
			}
		})
	}
}

// A script run's credential at a Tier resource of the unattended mode (#9887): the worker takes
// it only when the pod's own tier is that tier and the operator rendered its mode as unattended
// beside it. Any other mode, no mode, junk, another pod tier or no pod tier leaves the built-in
// unattended tier alone, taskcred's rule with no tier table, so a template without the mode
// fails closed. A credential at the built-in tier verifies with no mode at all.
func TestAScriptRunAtACustomUnattendedTierNeedsThePodsRenderedMode(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	const custom = "opsauto"
	c := taskcred.Claims{Task: "t1", Profile: pwProfile, Tier: custom, Pod: pwPod,
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: taskcred.AudienceCredentialProxy, Expires: now.Add(10 * time.Minute),
		Trigger: &taskcred.Trigger{Name: "schedule/stall-watch", Origin: lib.TriggerOriginBuiltin, Script: "stall-watch"}}
	// The gateway mints it under its tier table, where the custom tier is in unattended mode.
	tok, err := taskcred.MintWith(kp, c, func(tier string) bool { return tier == custom || tier == taskcred.ReportTier })
	if err != nil {
		t.Fatal(err)
	}
	if err := verifyScriptCredential(tok, []string{pub}, now, "t1", pwPod, "stall-watch", scriptUnattendedMode(custom, lib.ProfileTierModeUnattended)); err != nil {
		t.Fatalf("the pod's tier, rendered unattended: %v, want it taken", err)
	}
	for name, rule := range map[string]taskcred.UnattendedMode{
		"the pod's tier rendered interactive":   scriptUnattendedMode(custom, "interactive"),
		"no mode rendered":                      scriptUnattendedMode(custom, ""),
		"a mode that isn't one":                 scriptUnattendedMode(custom, "Unattended"),
		"another pod tier, rendered unattended": scriptUnattendedMode("other", lib.ProfileTierModeUnattended),
		"no pod tier":                           scriptUnattendedMode("", lib.ProfileTierModeUnattended),
	} {
		if err := verifyScriptCredential(tok, []string{pub}, now, "t1", pwPod, "stall-watch", rule); err == nil {
			t.Errorf("%s: the credential at %s was taken, want refused", name, custom)
		}
	}
	builtin := mintProxy(t, kp, "t1", pwPod, "stall-watch", taskcred.AudienceCredentialProxy)
	for _, rule := range []taskcred.UnattendedMode{scriptUnattendedMode("", ""), scriptUnattendedMode(custom, "interactive"), scriptUnattendedMode(custom, lib.ProfileTierModeUnattended)} {
		if err := verifyScriptCredential(builtin, []string{pub}, now, "t1", pwPod, "stall-watch", rule); err != nil {
			t.Errorf("the built-in tier: %v, want it taken whatever the pod's mode", err)
		}
	}
}

// prepareScript hands the check the pod's own tier and rendered mode (#9887): the same custom-tier
// credential is taken on a worker whose config carries the tier rendered unattended, and refused on
// one with no mode or another, so the wiring, not just the rule, is what a test holds.
func TestPrepareScriptChecksTheCredentialUnderThePodsTierAndMode(t *testing.T) {
	kp, pub := signingKey(t)
	root, check := scriptRoot(t)
	writeScript(t, filepath.Join(root, "sw.sh"), "#!/bin/sh\necho ok\n", 0o755)
	const custom = "opsauto"
	c := taskcred.Claims{Task: "t1", Profile: pwProfile, Tier: custom, Pod: pwPod,
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: taskcred.AudienceCredentialProxy, Expires: time.Now().Add(10 * time.Minute),
		Trigger: &taskcred.Trigger{Name: "schedule/stall-watch", Origin: lib.TriggerOriginBuiltin, Script: "stall-watch"}}
	tok, err := taskcred.MintWith(kp, c, func(tier string) bool { return tier == custom || tier == taskcred.ReportTier })
	if err != nil {
		t.Fatal(err)
	}
	h := &held{offer: lib.DispatchMessage{TaskID: "t1"},
		origin:     profileSubmission(t, "t1", "x", nil),
		proxyToken: tok,
		script:     &lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "sw.sh", TimeoutSeconds: 60}}
	worker := func(tier, mode string) *profileWorker {
		return &profileWorker{cfg: Config{PodName: pwPod, Profile: pwProfile},
			pw: ProfileWorkerConfig{OneShot: true, TaskSigningKeys: pub, scriptCheck: check, Tier: tier, TierMode: mode}}
	}
	if sr, why := worker(custom, lib.ProfileTierModeUnattended).prepareScript(h, time.Minute); why != "" || sr == nil {
		t.Fatalf("the pod's tier, rendered unattended: refused %q, want it taken", why)
	}
	for name, w := range map[string]*profileWorker{
		"no mode":                  worker(custom, ""),
		"interactive":              worker(custom, "interactive"),
		"another tier, unattended": worker("other", lib.ProfileTierModeUnattended),
	} {
		if sr, why := w.prepareScript(h, time.Minute); sr != nil || why == "" {
			t.Errorf("%s: the credential at %s was taken, want refused", name, custom)
		}
	}
}
