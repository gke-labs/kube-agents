package workeradapter

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// A batch script child (#9950) reads up to lib.BatchTargetsMax clusters in
// one task. The dispatcher's confirm carries one single-cluster credential
// proxy token per member (lib.DispatchMessage.ProxyTokens) and no
// ProxyToken. The worker verifies each, writes each to a file of its own
// beside TaskTokenFile, and hands the script one file naming every member
// and its token file (EnvBatchTargetsFile). The script hands each member's
// reads that member's token file alone. The script gets no
// CREDENTIAL_PROXY_TASK_TOKEN_FILE: a read that names no member carries no
// task token, and the broker gives it no cluster.
//
// A script reads through the credential proxy's shims, never through the
// kube-proxy loopback, and its reads carry no session key (scriptHandoffEnv
// passes neither KUBE_PROXY_URL nor a HERMES_* id). A batch takes no
// loopback task and no delegate socket.
const (
	// EnvBatchTargetsFile names the batch file to the script.
	EnvBatchTargetsFile = "KA_BATCH_TARGETS_FILE"
	// batchTargetsFileName and batchTokenFilePrefix are the batch file and
	// the members' token files (batch-token-1 to batch-token-k), beside
	// TaskTokenFile on its tmpfs.
	batchTargetsFileName = "batch-targets.json"
	batchTokenFilePrefix = "batch-token-"
	// batchFileMode is each batch file's mode: the worker's user reads it,
	// and nothing writes it once it is written.
	batchFileMode = 0o400
	// batchTargetsVersion is the batch file's shape version.
	batchTargetsVersion = 1
	// taskParametersPartKey is the data part's key a task's parameters
	// ride under (lib.TaskParametersPart).
	taskParametersPartKey = "taskParameters"
)

// batchTargetsDoc is the batch file: the members in the order sent.
type batchTargetsDoc struct {
	V       int               `json:"v"`
	Targets []batchTargetLine `json:"targets"`
}

// batchTargetLine is one member: its cluster, its token file, and where a
// resumed read starts, when it does.
type batchTargetLine struct {
	Project        string `json:"project"`
	Location       string `json:"location"`
	Cluster        string `json:"cluster"`
	TokenFile      string `json:"token_file"`
	StartNamespace string `json:"start_namespace,omitempty"`
}

// batchDir is the directory the batch files go in, "" when the worker has
// no task-token file.
func (w *profileWorker) batchDir() string {
	if w.pw.TaskTokenFile == "" {
		return ""
	}
	return filepath.Dir(w.pw.TaskTokenFile)
}

// clearBatchFiles removes any batch file and member token file in the
// token directory now, and returns what removes them again at the task's
// end, so none outlives its task on a warm pod's tmpfs, and none from an
// earlier task is ever read.
func (w *profileWorker) clearBatchFiles() func() {
	dir := w.batchDir()
	if dir == "" {
		return func() {}
	}
	clear := func() { removeBatchFiles(dir) }
	clear()
	return clear
}

// removeBatchFiles removes dir's batch file and every member token file in
// it, and nothing else.
func removeBatchFiles(dir string) {
	_ = os.Remove(filepath.Join(dir, batchTargetsFileName))
	entries, err := os.ReadDir(dir)
	if err != nil {
		return
	}
	for _, e := range entries {
		if strings.HasPrefix(e.Name(), batchTokenFilePrefix) {
			_ = os.Remove(filepath.Join(dir, e.Name()))
		}
	}
}

// taskTargets is the task parameters' member list, nil for a task with none.
func taskTargets(origin *lib.Envelope) ([]lib.TaskTarget, error) {
	if origin == nil {
		return nil, nil
	}
	var msg lib.Message
	if err := json.Unmarshal(origin.Payload, &msg); err != nil {
		return nil, nil
	}
	params, ok, err := lib.TaskParametersOf(msg.Parts)
	if err != nil || !ok {
		return nil, err
	}
	return params.Targets, nil
}

// namesBatchTargets reports whether any taskParameters part in the task's
// submission carries a non-null targets field, read or not: a batch's
// members, which only a script child reads, even when the part breaks its
// bounds.
func namesBatchTargets(origin *lib.Envelope) bool {
	if origin == nil {
		return false
	}
	var msg lib.Message
	if err := json.Unmarshal(origin.Payload, &msg); err != nil {
		return false
	}
	for _, p := range msg.Parts {
		if p.Kind != "data" || len(p.Data) == 0 {
			continue
		}
		var wrap map[string]json.RawMessage
		if json.Unmarshal(p.Data, &wrap) != nil {
			continue
		}
		raw, ok := wrap[taskParametersPartKey]
		if !ok {
			continue
		}
		// Read as lib.TaskParametersOf reads it: encoding/json matches the
		// field's name without regard to case, and null is no batch.
		var tp struct {
			Targets json.RawMessage `json:"targets"`
		}
		if json.Unmarshal(raw, &tp) != nil {
			continue
		}
		if len(tp.Targets) > 0 && string(tp.Targets) != "null" {
			return true
		}
	}
	return false
}

// verifyBatchTokens checks each member token as a single script child's
// credential is checked (verifyScriptCredential), and that it names
// exactly its member's cluster. The tokens must be the task parameters'
// members, in their order. The bound and the repeat check also hold at the
// confirm's validation (lib.DispatchMessage.Validate), which drops a
// confirm that breaks them before it reaches here; they are kept so this
// check stands alone.
func verifyBatchTokens(tokens []lib.DispatchProxyToken, targets []lib.TaskTarget, keys []string, now time.Time, task, pod, script string) error {
	if len(tokens) > lib.BatchTargetsMax {
		return fmt.Errorf("the confirm carries %d member credentials, more than %d", len(tokens), lib.BatchTargetsMax)
	}
	if len(targets) != len(tokens) {
		return fmt.Errorf("the confirm carries %d member credentials for a task of %d members", len(tokens), len(targets))
	}
	seen := map[string]bool{}
	for i, tok := range tokens {
		member := i + 1
		t := targets[i]
		if tok.Project != t.Project || tok.Location != t.Location || tok.Cluster != t.Cluster {
			return fmt.Errorf("member %d's credential is for %s/%s/%s, not the task's member %s/%s/%s", member, tok.Project, tok.Location, tok.Cluster, t.Project, t.Location, t.Cluster)
		}
		key := tok.Project + "/" + tok.Location + "/" + tok.Cluster
		if seen[key] {
			return fmt.Errorf("member %d repeats cluster %s", member, key)
		}
		seen[key] = true
		c, err := verifiedScriptClaims(tok.Token, keys, now, task, pod, script)
		if err != nil {
			return fmt.Errorf("member %d: %w", member, err)
		}
		if c.Target == nil || !c.Target.IsCluster() || c.Target.Project != tok.Project || c.Target.Location != tok.Location || c.Target.Cluster != tok.Cluster {
			return fmt.Errorf("member %d's task credential doesn't name its cluster %s", member, key)
		}
	}
	return nil
}

// writeBatchFiles writes each member's token to its own file and the batch
// file naming them, and returns the batch file's path. On an error what it
// wrote is removed, so no partial batch is left to read.
func writeBatchFiles(dir string, tokens []lib.DispatchProxyToken, targets []lib.TaskTarget) (_ string, err error) {
	defer func() {
		if err != nil {
			removeBatchFiles(dir)
		}
	}()
	doc := batchTargetsDoc{V: batchTargetsVersion, Targets: make([]batchTargetLine, 0, len(tokens))}
	for i, tok := range tokens {
		path := filepath.Join(dir, batchTokenFilePrefix+strconv.Itoa(i+1))
		if err := writeBatchFile(path, []byte(tok.Token)); err != nil {
			return "", fmt.Errorf("member %d's token file: %w", i+1, err)
		}
		doc.Targets = append(doc.Targets, batchTargetLine{
			Project: tok.Project, Location: tok.Location, Cluster: tok.Cluster,
			TokenFile: path, StartNamespace: targets[i].StartNamespace,
		})
	}
	body, err := json.Marshal(doc)
	if err != nil {
		return "", err
	}
	path := filepath.Join(dir, batchTargetsFileName)
	if err := writeBatchFile(path, body); err != nil {
		return "", fmt.Errorf("the batch file: %w", err)
	}
	return path, nil
}

// writeBatchFile creates path afresh (never through a file already there)
// with body, at batchFileMode.
func writeBatchFile(path string, body []byte) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, batchFileMode) // #nosec G304 -- the worker's own per-task file in its token directory
	if err != nil {
		return err
	}
	_, werr := f.Write(body)
	cerr := f.Close()
	return errors.Join(werr, cerr)
}

// batchScriptEnv is a batch script's environment: env without the single
// task token's variable, and with the batch file.
func batchScriptEnv(env []string, batchFile string) []string {
	out := slices.DeleteFunc(slices.Clone(env), func(kv string) bool {
		return strings.HasPrefix(kv, EnvCredentialProxyTaskToken+"=")
	})
	return append(out, EnvBatchTargetsFile+"="+batchFile)
}

// prepareBatch clears a batch script child to run: the confirm's shape,
// every member's credential, and the files. It returns the batch file's
// path, or why the task is refused.
func (w *profileWorker) prepareBatch(h *held, keys []string, now time.Time) (string, string) {
	if h.proxyToken != "" {
		// The confirm's validation drops such a confirm first; kept so
		// this check stands alone.
		return "", "the confirm carries both a single cluster credential and per-member ones"
	}
	dir := w.batchDir()
	if dir == "" {
		return "", "this worker has no task-token directory, so a batch's member credentials can't be handed to its script"
	}
	targets, err := taskTargets(h.origin)
	if err != nil {
		return "", "the task's members can't be read: " + err.Error()
	}
	if err := verifyBatchTokens(h.proxyTokens, targets, keys, now, h.offer.TaskID, w.cfg.PodName, h.script.Name); err != nil {
		return "", err.Error()
	}
	path, err := writeBatchFiles(dir, h.proxyTokens, targets)
	if err != nil {
		return "", "the batch's member credentials couldn't be written: " + err.Error()
	}
	return path, ""
}

// verifiedScriptClaims is verifyScriptCredential's checks, returning the
// verified claims.
func verifiedScriptClaims(token string, keys []string, now time.Time, task, pod, script string) (taskcred.Claims, error) {
	if len(keys) == 0 {
		return taskcred.Claims{}, errors.New("no task-signing key is configured on this worker, so its credential can't be verified")
	}
	if token == "" {
		return taskcred.Claims{}, errors.New("the confirm carries no task credential to verify")
	}
	c, err := taskcred.Verify(token, keys, taskcred.AudienceCredentialProxy, now, taskcred.DefaultMaxLifetime, taskcred.Skew)
	if err != nil {
		return taskcred.Claims{}, fmt.Errorf("the task credential doesn't verify: %w", err)
	}
	// The credential names its script one way: a built-in schedule's run
	// through its trigger, a script child through its child-script claim
	// (#8282). taskcred refuses a credential carrying both.
	named := c.ChildScript
	if c.Trigger != nil {
		named = c.Trigger.Script
	}
	switch {
	case c.Task != task || c.Pod != pod:
		return taskcred.Claims{}, fmt.Errorf("the task credential is for task %s on pod %s, not %s on %s", c.Task, c.Pod, task, pod)
	case named == "":
		return taskcred.Claims{}, errors.New("the task credential names no script")
	case named != script:
		return taskcred.Claims{}, fmt.Errorf("the confirm names script %q, the task credential %q", script, named)
	}
	return c, nil
}
