package workeradapter

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nkeys"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// batchMembers is n distinct member clusters, member 1 first.
func batchMembers(n int) []lib.TaskTarget {
	out := make([]lib.TaskTarget, n)
	for i := range out {
		out[i] = lib.TaskTarget{Project: "proj-1", Location: "us-central1", Cluster: fmt.Sprintf("prod-%d", i+1)}
	}
	return out
}

// mintMember is a single-cluster script-child credential for one member of
// task t1 on the test pod, naming script.
func mintMember(t *testing.T, kp nkeys.KeyPair, m lib.TaskTarget, script string) string {
	t.Helper()
	tok, err := taskcred.Mint(kp, taskcred.Claims{Task: "t1", Profile: pwProfile, Tier: "read", Pod: pwPod,
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: taskcred.AudienceCredentialProxy,
		Expires: time.Now().Add(10 * time.Minute), ChildScript: script,
		Target: &taskcred.Target{Project: m.Project, Location: m.Location, Cluster: m.Cluster}})
	if err != nil {
		t.Fatal(err)
	}
	return tok
}

// mintMemberTarget is a script-child credential for task t1 on the test
// pod naming stall-watch, with target as its target.
func mintMemberTarget(t *testing.T, kp nkeys.KeyPair, target *taskcred.Target) string {
	t.Helper()
	tok, err := taskcred.Mint(kp, taskcred.Claims{Task: "t1", Profile: pwProfile, Tier: "read", Pod: pwPod,
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: taskcred.AudienceCredentialProxy,
		Expires: time.Now().Add(10 * time.Minute), ChildScript: "stall-watch", Target: target})
	if err != nil {
		t.Fatal(err)
	}
	return tok
}

// memberTokens is one credential per member, in the members' order.
func memberTokens(t *testing.T, kp nkeys.KeyPair, members []lib.TaskTarget) []lib.DispatchProxyToken {
	t.Helper()
	out := make([]lib.DispatchProxyToken, len(members))
	for i, m := range members {
		out[i] = lib.DispatchProxyToken{Project: m.Project, Location: m.Location, Cluster: m.Cluster, Token: mintMember(t, kp, m, "stall-watch")}
	}
	return out
}

// batchSubmission is task t1's submission carrying members as its targets,
// member 1 as its own cluster.
func batchSubmission(t *testing.T, members []lib.TaskTarget) *lib.Envelope {
	t.Helper()
	p, err := lib.TaskParametersPart(lib.TaskParameters{
		Parameters: map[string]string{"project": members[0].Project, "location": members[0].Location, "cluster": members[0].Cluster},
		Targets:    members,
	})
	if err != nil {
		t.Fatal(err)
	}
	return profileSubmissionWithParts(t, "t1", "x", p)
}

// batchRig is a Job-mode worker with a task-token directory, and its signing
// key.
type batchRig struct {
	w        *profileWorker
	kp       nkeys.KeyPair
	tokenDir string
}

func newBatchRig(t *testing.T) batchRig {
	t.Helper()
	kp, pub := signingKey(t)
	root, check := scriptRoot(t)
	writeScript(t, filepath.Join(root, "watch.sh"), "#!/bin/sh\necho ok\n", 0o755)
	dir := t.TempDir()
	w := &profileWorker{cfg: Config{PodName: pwPod},
		pw: ProfileWorkerConfig{OneShot: true, TaskSigningKeys: pub, scriptCheck: check, TaskTokenFile: filepath.Join(dir, "token")}}
	return batchRig{w: w, kp: kp, tokenDir: dir}
}

// held is a confirmed batch child for members, with tokens as its
// per-member credentials.
func (r batchRig) held(t *testing.T, members []lib.TaskTarget, tokens []lib.DispatchProxyToken) *held {
	t.Helper()
	return &held{offer: lib.DispatchMessage{TaskID: "t1"}, origin: batchSubmission(t, members), proxyTokens: tokens,
		script: &lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "watch.sh", TimeoutSeconds: 60}}
}

// batchFilesIn is the names of dir's batch file and member token files.
func batchFilesIn(t *testing.T, dir string) []string {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	var out []string
	for _, e := range entries {
		if e.Name() == batchTargetsFileName || strings.HasPrefix(e.Name(), batchTokenFilePrefix) {
			out = append(out, e.Name())
		}
	}
	return out
}

// A batch script child's members each get a token file of their own,
// holding that member's credential and nothing else, at 0400. The batch file
// names each member and its own file, in the order sent, with its start
// namespace. The script gets the batch file and no shared task token, so a
// read that names no member carries no credential.
func TestABatchScriptGetsEachMembersOwnTokenFileAndNoSharedOne(t *testing.T) {
	r := newBatchRig(t)
	t.Setenv(EnvCredentialProxyTaskToken, r.w.pw.TaskTokenFile)
	members := batchMembers(3)
	members[1].StartNamespace = "team-b"
	tokens := memberTokens(t, r.kp, members)
	sr, why := r.w.prepareScript(r.held(t, members, tokens), time.Minute)
	if why != "" || sr == nil {
		t.Fatalf("refused: %q", why)
	}
	if !sr.batch {
		t.Error("the run isn't marked a batch")
	}
	if v, ok := envValue(sr.env, EnvCredentialProxyTaskToken); ok {
		t.Errorf("the batch script was given %s=%q; want none", EnvCredentialProxyTaskToken, v)
	}
	path, ok := envValue(sr.env, EnvBatchTargetsFile)
	if !ok || filepath.Dir(path) != r.tokenDir {
		t.Fatalf("%s=%q, want the batch file in %s", EnvBatchTargetsFile, path, r.tokenDir)
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var doc batchTargetsDoc
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if doc.V != batchTargetsVersion || len(doc.Targets) != len(members) {
		t.Fatalf("batch file %s, want v%d with %d members", raw, batchTargetsVersion, len(members))
	}
	files := map[string]bool{}
	for i, line := range doc.Targets {
		m := members[i]
		if line.Project != m.Project || line.Location != m.Location || line.Cluster != m.Cluster || line.StartNamespace != m.StartNamespace {
			t.Errorf("member %d is %+v, want %+v", i+1, line, m)
		}
		if files[line.TokenFile] || filepath.Dir(line.TokenFile) != r.tokenDir {
			t.Errorf("member %d's token file %s is shared or outside %s", i+1, line.TokenFile, r.tokenDir)
		}
		files[line.TokenFile] = true
		body, err := os.ReadFile(line.TokenFile)
		if err != nil {
			t.Fatal(err)
		}
		if string(body) != tokens[i].Token {
			t.Errorf("member %d's token file holds another credential", i+1)
		}
		fi, err := os.Stat(line.TokenFile)
		if err != nil {
			t.Fatal(err)
		}
		if fi.Mode().Perm() != batchFileMode {
			t.Errorf("member %d's token file mode %v, want %v", i+1, fi.Mode().Perm(), os.FileMode(batchFileMode))
		}
	}
	if _, err := os.Stat(r.w.pw.TaskTokenFile); !os.IsNotExist(err) {
		t.Errorf("a batch left a single task token at %s: %v", r.w.pw.TaskTokenFile, err)
	}
}

// Batching rests on a script reading through the credential proxy's shims
// with no session key: a script given the loopback's URL would read through
// a loopback that holds one cluster, and one given a HERMES_* id would count
// its members' reads against one call ceiling. Every script's environment,
// single or batch, is pinned here to exactly its hand-off and parameters,
// with every loopback and session variable set in the worker's own.
func TestAScriptsEnvironmentNeverCarriesTheLoopbackOrASessionKey(t *testing.T) {
	r := newBatchRig(t)
	worker := map[string]string{
		"PATH": "/usr/bin", "HOME": "/home/worker",
		"CREDENTIAL_PROXY_URL": "http://broker", "CREDENTIAL_PROXY_TOKEN_FILE": "/var/run/broker/token",
		EnvCredentialProxyTaskToken: r.w.pw.TaskTokenFile,
	}
	barred := map[string]string{
		EnvKubeProxyURL: "https://kube-proxy", EnvKubeProxyCAFile: "/var/run/ca.crt", envKubeProxyHostContext: "gke_p_l_c", "KUBE_PROXY_MODE": "gate",
		"HERMES_KANBAN_TASK": "card-1", "HERMES_CRON_RUN": "run-1", "HERMES_SESSION_ID": "session-1",
	}
	for k, v := range worker {
		t.Setenv(k, v)
	}
	for k, v := range barred {
		t.Setenv(k, v)
	}
	members := batchMembers(2)
	single := &held{offer: lib.DispatchMessage{TaskID: "t1"}, origin: profileSubmission(t, "t1", "x", map[string]string{"cluster": "prod-1"}),
		proxyToken: mintMember(t, r.kp, members[0], "stall-watch"),
		script:     &lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "watch.sh", TimeoutSeconds: 60}}
	params := []string{"KA_PARAM_CLUSTER=prod-1", "KA_PARAM_LOCATION=us-central1", "KA_PARAM_PROJECT=proj-1"}
	for name, tc := range map[string]struct {
		h    *held
		want []string
	}{
		"a single script": {single, []string{"PATH=/usr/bin", "HOME=/home/worker", "CREDENTIAL_PROXY_URL=http://broker",
			"CREDENTIAL_PROXY_TOKEN_FILE=/var/run/broker/token", EnvCredentialProxyTaskToken + "=" + r.w.pw.TaskTokenFile, "KA_PARAM_CLUSTER=prod-1"}},
		"a batch script": {r.held(t, members, memberTokens(t, r.kp, members)), append([]string{"PATH=/usr/bin", "HOME=/home/worker",
			"CREDENTIAL_PROXY_URL=http://broker", "CREDENTIAL_PROXY_TOKEN_FILE=/var/run/broker/token"}, append(params,
			EnvBatchTargetsFile+"="+filepath.Join(r.tokenDir, batchTargetsFileName))...)},
	} {
		sr, why := r.w.prepareScript(tc.h, time.Minute)
		if why != "" || sr == nil {
			t.Fatalf("%s: refused: %q", name, why)
		}
		if !slices.Equal(sr.env, tc.want) {
			t.Errorf("%s: env %q\nwant %q", name, sr.env, tc.want)
		}
		for _, kv := range sr.env {
			if k, _, _ := strings.Cut(kv, "="); barred[k] != "" {
				t.Errorf("%s: %s reached the script", name, kv)
			}
		}
	}
	for _, k := range scriptHandoffEnv {
		if barred[k] != "" {
			t.Errorf("scriptHandoffEnv hands a script %s", k)
		}
	}
}

// A batch takes no loopback task: its script reads through the shims, and
// the loopback holds one cluster. The task's environment is left as it was
// and the loopback holds no task. A single-cluster task on the same worker
// still takes one.
func TestABatchTakesNoLoopbackTask(t *testing.T) {
	f := startKubeLoopback(t)
	w := &profileWorker{kubeProxy: f.p}
	env := []string{"PATH=/bin", EnvKubeProxyURL + "=" + f.up.srv.URL}
	cfg := Config{TaskID: "task-a", HarnessEnv: slices.Clone(env)}
	end := w.beginKubeProxyTask(&cfg, &held{proxyTokens: []lib.DispatchProxyToken{{Project: "proj", Location: "us-central1", Cluster: "alpha", Token: clusterCredential("alpha")}}})
	defer end()
	if !slices.Equal(cfg.HarnessEnv, env) {
		t.Errorf("a batch's environment = %q, want it unchanged: %q", cfg.HarnessEnv, env)
	}
	f.p.mu.Lock()
	holding := f.p.task != nil
	f.p.mu.Unlock()
	if holding {
		t.Error("the loopback holds a task for a batch")
	}
	cfg = Config{TaskID: "task-b", HarnessEnv: slices.Clone(env)}
	endSingle := w.beginKubeProxyTask(&cfg, &held{proxyToken: clusterCredential("alpha")})
	defer endSingle()
	f.p.mu.Lock()
	holding = f.p.task != nil
	f.p.mu.Unlock()
	if !holding {
		t.Error("the loopback holds no task for a single-cluster task")
	}
}

// A confirm whose member credentials don't fit the batch is refused before
// the script runs, and leaves no batch file or member token behind.
func TestABatchConfirmOutsideItsShapeIsRefusedAndLeavesNoFile(t *testing.T) {
	r := newBatchRig(t)
	other, _ := signingKey(t)
	members := batchMembers(3)
	good := func() []lib.DispatchProxyToken { return memberTokens(t, r.kp, members) }
	for name, tc := range map[string]struct {
		mutate func(h *held)
		want   string
	}{
		"a single credential beside them": {func(h *held) { h.proxyToken = mintMember(t, r.kp, members[0], "stall-watch") }, "both a single"},
		"a member that doesn't verify": {func(h *held) {
			h.proxyTokens[1].Token = mintMember(t, other, members[1], "stall-watch")
		}, "member 2: the task credential doesn't verify"},
		"a member naming another script": {func(h *held) {
			h.proxyTokens[2].Token = mintMember(t, r.kp, members[2], "drift-record")
		}, "member 3:"},
		"a member's credential for another cluster": {func(h *held) {
			h.proxyTokens[1].Token = mintMember(t, r.kp, members[2], "stall-watch")
		}, "member 2's task credential doesn't name its cluster"},
		"members out of order": {func(h *held) {
			h.proxyTokens[0], h.proxyTokens[1] = h.proxyTokens[1], h.proxyTokens[0]
		}, "member 1's credential is for"},
		"a member missing": {func(h *held) { h.proxyTokens = h.proxyTokens[:2] }, "2 member credentials for a task of 3"},
		"an extra member credential": {func(h *held) {
			h.proxyTokens = append(h.proxyTokens, h.proxyTokens[2])
		}, "4 member credentials for a task of 3"},
		"a member's credential naming no cluster": {func(h *held) {
			// A schedule's report credential: it names the script through
			// its trigger, and no target.
			h.proxyTokens[0].Token = mintProxy(t, r.kp, "t1", pwPod, "stall-watch", taskcred.AudienceCredentialProxy)
		}, "member 1's task credential doesn't name its cluster"},
		"a member's credential in another project": {func(h *held) {
			h.proxyTokens[0].Token = mintMemberTarget(t, r.kp, &taskcred.Target{Project: "proj-2", Location: "us-central1", Cluster: "prod-1"})
		}, "member 1's task credential doesn't name its cluster"},
		"a member's credential in another location": {func(h *held) {
			h.proxyTokens[0].Token = mintMemberTarget(t, r.kp, &taskcred.Target{Project: "proj-1", Location: "europe-west1", Cluster: "prod-1"})
		}, "member 1's task credential doesn't name its cluster"},
		"a member tagged with another project":  {func(h *held) { h.proxyTokens[0].Project = "proj-2" }, "member 1's credential is for proj-2/"},
		"a member tagged with another location": {func(h *held) { h.proxyTokens[0].Location = "europe-west1" }, "member 1's credential is for proj-1/europe-west1/"},
		"no task-token directory":               {func(h *held) {}, "no task-token directory"},
	} {
		t.Run(name, func(t *testing.T) {
			w := &profileWorker{cfg: r.w.cfg, pw: r.w.pw}
			if name == "no task-token directory" {
				w.pw.TaskTokenFile = ""
			}
			h := r.held(t, members, good())
			tc.mutate(h)
			sr, why := w.prepareScript(h, time.Minute)
			if sr != nil || !strings.Contains(why, tc.want) {
				t.Errorf("run %v, refusal %q; want a refusal naming %q", sr != nil, why, tc.want)
			}
			if left := batchFilesIn(t, r.tokenDir); len(left) != 0 {
				t.Errorf("a refused batch left %v", left)
			}
		})
	}
}

// verifyBatchTokens holds a batch to lib.BatchTargetsMax members and every
// member to a distinct cluster, whatever the task's own member list says.
func TestBatchTokensAreHeldToTheBoundAndDistinctMembers(t *testing.T) {
	kp, pub := signingKey(t)
	over := batchMembers(lib.BatchTargetsMax + 1)
	if err := verifyBatchTokens(memberTokens(t, kp, over), over, []string{pub}, time.Now(), "t1", pwPod, "stall-watch"); err == nil || !strings.Contains(err.Error(), "more than") {
		t.Errorf("%d members: %v; want refused at the bound", len(over), err)
	}
	full := batchMembers(lib.BatchTargetsMax)
	if err := verifyBatchTokens(memberTokens(t, kp, full), full, []string{pub}, time.Now(), "t1", pwPod, "stall-watch"); err != nil {
		t.Errorf("%d members: %v; want taken", len(full), err)
	}
	twice := []lib.TaskTarget{full[0], full[1], full[0]}
	if err := verifyBatchTokens(memberTokens(t, kp, twice), twice, []string{pub}, time.Now(), "t1", pwPod, "stall-watch"); err == nil || !strings.Contains(err.Error(), "repeats") {
		t.Errorf("a repeated member: %v; want refused", err)
	}
}

// A failed write of any member's token refuses the task, and what was
// written is removed: no partial batch is left to read.
func TestABatchWhoseTokensCantBeWrittenIsRefused(t *testing.T) {
	r := newBatchRig(t)
	members := batchMembers(3)
	// A directory where member 2's file goes makes its write fail.
	if err := os.Mkdir(filepath.Join(r.tokenDir, batchTokenFilePrefix+"2"), 0o700); err != nil {
		t.Fatal(err)
	}
	_, err := writeBatchFiles(r.tokenDir, memberTokens(t, r.kp, members), members)
	if err == nil || !strings.Contains(err.Error(), "member 2's token file") {
		t.Errorf("err %v; want member 2's write refused", err)
	}
	for _, name := range []string{batchTokenFilePrefix + "1", batchTargetsFileName} {
		if _, err := os.Stat(filepath.Join(r.tokenDir, name)); !os.IsNotExist(err) {
			t.Errorf("%s was left after a failed write: %v", name, err)
		}
	}
}

// The batch files are cleared when a task starts, so none from an earlier
// task is read, and again at its end, so none outlives it on a warm pod's
// tmpfs. Nothing else in the token directory is touched.
func TestBatchFilesAreClearedAtTheTasksStartAndEnd(t *testing.T) {
	r := newBatchRig(t)
	keep := []string{"token", writeRefusalFileName, ActiveSkillFileName}
	for _, name := range append([]string{batchTokenFilePrefix + "1", batchTokenFilePrefix + "7", batchTargetsFileName}, keep...) {
		if err := os.WriteFile(filepath.Join(r.tokenDir, name), []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	end := r.w.clearBatchFiles()
	if left := batchFilesIn(t, r.tokenDir); len(left) != 0 {
		t.Errorf("an earlier task's %v survived the start", left)
	}
	members := batchMembers(2)
	if _, err := writeBatchFiles(r.tokenDir, memberTokens(t, r.kp, members), members); err != nil {
		t.Fatal(err)
	}
	end()
	if left := batchFilesIn(t, r.tokenDir); len(left) != 0 {
		t.Errorf("the task's %v survived its end", left)
	}
	for _, name := range keep {
		if _, err := os.Stat(filepath.Join(r.tokenDir, name)); err != nil {
			t.Errorf("%s was removed: %v", name, err)
		}
	}
}

// End to end: a confirm carrying per-member credentials but no script never
// runs a model turn. Only a script reads a batch.
func TestABatchConfirmWithoutAScriptNeverRunsAModelTurn(t *testing.T) {
	kp, pub := signingKey(t)
	_, check := scriptRoot(t)
	ran := filepath.Join(t.TempDir(), "ran")
	harness := stub(t, "touch "+ran+"\nexit 7\n")
	url := startServer(t)
	d := newFakeDispatcher(t, url)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	startScriptWorker(t, ctx, profileWorkerConfig(t, url, harness), ProfileWorkerConfig{OneShot: true, TaskSigningKeys: pub, scriptCheck: check})
	task := "task-batch-1"
	origin := profileSubmission(t, task, "read the fleet", map[string]string{"cluster": "prod-1"})
	origin.Authority = []byte(`{"grants":{"capability":{"key":"cap-a","revision":1}}}`)
	d.offer(task, origin, 5)
	if a := d.nextAccept(5 * time.Second); !a.Accepted {
		t.Fatalf("answer %+v, want an accept", a)
	}
	m := batchMembers(1)[0]
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task,
		ProxyTokens: []lib.DispatchProxyToken{{Project: m.Project, Location: m.Location, Cluster: m.Cluster, Token: mintMember(t, kp, m, "stall-watch")}}})
	if _, final := drainLeases(d, task, 20*time.Second); !final {
		t.Fatal("no final renewal")
	}
	if got := foldTask(t, testClient(t, url), pwProfile, task); got.State != lib.StateRejected {
		t.Errorf("state %q, want rejected", got.State)
	}
	if msg := terminalText(t, url, pwProfile, task); !strings.Contains(msg, "script-refused") || !strings.Contains(msg, "per-member") {
		t.Errorf("terminal %q, want script-refused naming the per-member credentials", msg)
	}
	if _, err := os.Stat(ran); err == nil {
		t.Error("the harness ran a model turn for a batch confirm")
	}
}

// End to end on a one-shot worker: a batch confirm runs its script with
// each member's credential in that member's own file and no shared task
// token, and the files are gone once the task ends.
func TestABatchConfirmRunsItsScriptWithEachMembersFile(t *testing.T) {
	kp, pub := signingKey(t)
	root, check := scriptRoot(t)
	// Where the script copies what each member's file held as it ran: the
	// task's result is scrubbed of anything shaped like a credential.
	seen := t.TempDir()
	writeScript(t, filepath.Join(root, "watch.sh"), `#!/bin/sh
echo "shared=[${CREDENTIAL_PROXY_TASK_TOKEN_FILE:-}]"
cat "$KA_BATCH_TARGETS_FILE"; echo
for f in "$(dirname "$KA_BATCH_TARGETS_FILE")"/`+batchTokenFilePrefix+`*; do cp "$f" '`+seen+`'/; done
`, 0o755)
	harness := stub(t, "echo harness-ran >&2\nexit 7\n")
	tokenDir := t.TempDir()
	url := startServer(t)
	d := newFakeDispatcher(t, url)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	startScriptWorker(t, ctx, profileWorkerConfig(t, url, harness), ProfileWorkerConfig{
		OneShot: true, TaskSigningKeys: pub, scriptCheck: check, TaskTokenFile: filepath.Join(tokenDir, "token")})
	members := batchMembers(3)
	tokens := memberTokens(t, kp, members)
	d.offer("t1", batchSubmission(t, members), 5)
	if a := d.nextAccept(5 * time.Second); !a.Accepted {
		t.Fatalf("answer %+v, want an accept", a)
	}
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: "t1", ProxyTokens: tokens,
		Script: &lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "watch.sh", TimeoutSeconds: 30}})
	if _, final := drainLeases(d, "t1", 20*time.Second); !final {
		t.Fatal("no final renewal")
	}
	got := foldTask(t, testClient(t, url), pwProfile, "t1")
	if got.State != lib.StateCompleted {
		t.Fatalf("state %q, want completed: %s", got.State, terminalText(t, url, pwProfile, "t1"))
	}
	text := artifactText(got, lib.ArtifactResult)
	if !strings.HasPrefix(text, "shared=[]\n") {
		t.Errorf("the script saw a shared task token: %q", text)
	}
	for i, tok := range tokens {
		body, err := os.ReadFile(filepath.Join(seen, fmt.Sprintf("%s%d", batchTokenFilePrefix, i+1)))
		if err != nil || string(body) != tok.Token {
			t.Errorf("member %d's file didn't hold its own credential while the script ran (%v)", i+1, err)
		}
		if !strings.Contains(text, `"cluster":"`+tok.Cluster+`","token_file":"`+filepath.Join(tokenDir, fmt.Sprintf("%s%d", batchTokenFilePrefix, i+1))+`"`) {
			t.Errorf("the batch file doesn't map member %d to its own file: %q", i+1, text)
		}
	}
	if left := batchFilesIn(t, tokenDir); len(left) != 0 {
		t.Errorf("the batch's %v outlived the task", left)
	}
}

// A task naming a batch's members whose confirm carries one credential, as
// a dispatcher from before batches would send, is refused rather than run
// on its first member alone.
func TestABatchTaskWithOneCredentialIsRefused(t *testing.T) {
	r := newBatchRig(t)
	members := batchMembers(3)
	h := r.held(t, members, nil)
	h.proxyToken = mintMember(t, r.kp, members[0], "stall-watch")
	sr, why := r.w.prepareScript(h, time.Minute)
	if sr != nil || !strings.Contains(why, "no per-member credentials") {
		t.Errorf("run %v, refusal %q; want refused for its missing member credentials", sr != nil, why)
	}
}

// A member credential that names a project alone, with no cluster (#6667),
// is refused: a member reads exactly one cluster. Nothing mints such a
// credential for a child script yet, so the case is the shared fixtures'
// hand-signed one.
func TestABatchMemberCredentialNamingAProjectAloneIsRefused(t *testing.T) {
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
	for _, c := range file.Cases {
		if c.Name != "a project target, a builtin schedule trigger naming a script" {
			continue
		}
		now := time.Unix(c.Now, 0)
		claims, err := taskcred.Verify(c.Token, file.Trusted, taskcred.AudienceCredentialProxy, now, taskcred.DefaultMaxLifetime, taskcred.Skew)
		if err != nil || claims.Target == nil || claims.Target.IsCluster() {
			t.Fatalf("the fixture is not a project-target credential: %+v, %v", claims.Target, err)
		}
		member := lib.TaskTarget{Project: claims.Target.Project, Location: "us-central1", Cluster: "prod-1"}
		tokens := []lib.DispatchProxyToken{{Project: member.Project, Location: member.Location, Cluster: member.Cluster, Token: c.Token}}
		err = verifyBatchTokens(tokens, []lib.TaskTarget{member}, file.Trusted, now, "task-1", "auditor-read-x7k2p", "compliance-audit")
		if err == nil || !strings.Contains(err.Error(), "doesn't name its cluster") {
			t.Errorf("a project-target member credential: %v; want refused", err)
		}
		// The member list's own bounds rule out a member with no location
		// or cluster; held to one anyway, the credential's project target
		// is still not a cluster.
		bare := lib.TaskTarget{Project: claims.Target.Project}
		tokens = []lib.DispatchProxyToken{{Project: bare.Project, Token: c.Token}}
		err = verifyBatchTokens(tokens, []lib.TaskTarget{bare}, file.Trusted, now, "task-1", "auditor-read-x7k2p", "compliance-audit")
		if err == nil || !strings.Contains(err.Error(), "doesn't name its cluster") {
			t.Errorf("a project-target member credential for a member with no cluster: %v; want refused", err)
		}
		return
	}
	t.Fatal("the shared fixtures have no project-target case")
}

// A script task whose parameters can't be read is refused with the reason
// they can't, not as a batch.
func TestAScriptTaskWithUnreadableParametersIsRefusedWithTheirReason(t *testing.T) {
	r := newBatchRig(t)
	p1, err := lib.TaskParametersPart(lib.TaskParameters{Parameters: map[string]string{"cluster": "prod-1"}})
	if err != nil {
		t.Fatal(err)
	}
	h := &held{offer: lib.DispatchMessage{TaskID: "t1"}, origin: profileSubmissionWithParts(t, "t1", "x", p1, p1),
		proxyToken: mintMember(t, r.kp, batchMembers(1)[0], "stall-watch"),
		script:     &lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "watch.sh", TimeoutSeconds: 60}}
	sr, why := r.w.prepareScript(h, time.Minute)
	if sr != nil || !strings.Contains(why, "parameters can't be read") || strings.Contains(why, "batch") {
		t.Errorf("run %v, refusal %q; want refused naming the unreadable parameters", sr != nil, why)
	}
}

// End to end: a task naming a batch's members never runs as a model turn,
// even when its confirm carries one credential and no script, as a
// dispatcher from before batches would send it.
func TestABatchTaskNeverRunsAsAModelTurn(t *testing.T) {
	kp, pub := signingKey(t)
	_, check := scriptRoot(t)
	members := batchMembers(2)
	// A list that breaks its bounds still names a batch: a dispatcher
	// that predates batches would not have read it.
	twice := profileSubmissionWithParts(t, "t1", "x", lib.Part{Kind: "data",
		Data: json.RawMessage(`{"taskParameters":{"parameters":{"project":"proj-1","location":"us-central1","cluster":"prod-1"},"targets":[{"project":"proj-1","location":"us-central1","cluster":"prod-1"},{"project":"proj-1","location":"us-central1","cluster":"prod-1"}]}}`)})
	// The field's name read without regard to case, as the dispatcher and
	// the script path read it.
	capitalised := profileSubmissionWithParts(t, "t1", "x", lib.Part{Kind: "data",
		Data: json.RawMessage(`{"taskParameters":{"parameters":{"project":"proj-1","location":"us-central1","cluster":"prod-1"},"Targets":[{"project":"proj-1","location":"us-central1","cluster":"prod-1"},{"project":"proj-1","location":"us-central1","cluster":"prod-2"}]}}`)})
	for name, origin := range map[string]*lib.Envelope{
		"its members":                   batchSubmission(t, members),
		"members that break the bounds": twice,
		"a capitalised field name":      capitalised,
	} {
		t.Run(name, func(t *testing.T) {
			ran := filepath.Join(t.TempDir(), "ran")
			harness := stub(t, "touch "+ran+"\nexit 7\n")
			url := startServer(t)
			d := newFakeDispatcher(t, url)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			startScriptWorker(t, ctx, profileWorkerConfig(t, url, harness), ProfileWorkerConfig{OneShot: true, TaskSigningKeys: pub, scriptCheck: check})
			origin.Authority = []byte(`{"grants":{"capability":{"key":"cap-a","revision":1}}}`)
			d.offer("t1", origin, 5)
			if a := d.nextAccept(5 * time.Second); !a.Accepted {
				t.Fatalf("answer %+v, want an accept", a)
			}
			// A credential naming no script, so nothing but the members
			// marks the task a script's.
			d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: "t1", ProxyToken: mintMember(t, kp, members[0], "")})
			if _, final := drainLeases(d, "t1", 20*time.Second); !final {
				t.Fatal("no final renewal")
			}
			if got := foldTask(t, testClient(t, url), pwProfile, "t1"); got.State != lib.StateRejected {
				t.Errorf("state %q, want rejected", got.State)
			}
			if msg := terminalText(t, url, pwProfile, "t1"); !strings.Contains(msg, "script-refused") || !strings.Contains(msg, "batch's members") {
				t.Errorf("terminal %q, want script-refused naming the batch's members", msg)
			}
			if _, err := os.Stat(ran); err == nil {
				t.Error("the harness ran a model turn for a batch task")
			}
		})
	}
}

// A targets field that is null is no batch, as lib.TaskParametersOf reads
// it; one that is present, under any case of its name, is.
func TestNamesBatchTargetsReadsTheFieldAsTheLibraryDoes(t *testing.T) {
	part := func(body string) *lib.Envelope {
		return profileSubmissionWithParts(t, "t1", "x", lib.Part{Kind: "data", Data: json.RawMessage(`{"taskParameters":{"parameters":{"cluster":"prod-1"}` + body + `}}`)})
	}
	for name, tc := range map[string]struct {
		origin *lib.Envelope
		want   bool
	}{
		"no field":           {part(""), false},
		"null":               {part(`,"targets":null`), false},
		"a list":             {part(`,"targets":[{"project":"p","location":"l","cluster":"c"}]`), true},
		"a capitalised name": {part(`,"TARGETS":[{"project":"p","location":"l","cluster":"c"}]`), true},
		"an empty list":      {part(`,"targets":[]`), true},
		"no parameters part": {profileSubmission(t, "t1", "x", nil), false},
	} {
		if got := namesBatchTargets(tc.origin); got != tc.want {
			t.Errorf("%s: %v, want %v", name, got, tc.want)
		}
	}
}
