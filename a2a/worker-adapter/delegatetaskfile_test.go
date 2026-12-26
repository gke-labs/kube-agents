package workeradapter

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// taskDir is a private task directory for one test, as the collector makes
// it, set as the delegate tool's (EnvDelegateTaskDir).
func taskDir(t *testing.T) string {
	t.Helper()
	dir := filepath.Join(t.TempDir(), "delegate-tasks")
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv(EnvDelegateTaskDir, dir)
	return dir
}

func writeTask(t *testing.T, dir, name, text string) string {
	t.Helper()
	p := filepath.Join(dir, name)
	if err := os.WriteFile(p, []byte(text), 0o400); err != nil {
		t.Fatal(err)
	}
	return p
}

// callTool sends one delegate call through the MCP server and returns the
// tool result and what the adapter received.
func callTool(t *testing.T, args string, log *slog.Logger) (map[string]any, []lib.DelegateRequest) {
	t.Helper()
	sock, got := fakeAdapterSocket(t, delegateReply{OK: true, Message: "delegated"})
	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	if log == nil {
		log = slog.Default()
	}
	go func() { _ = ServeDelegateMCP(ctx, inR, outW, sock, nil, log) }()
	call := rpc(t, inW, bufio.NewReader(outR), `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"delegate","arguments":`+args+`}}`)
	return call["result"].(map[string]any), got()
}

func resultText(res map[string]any) string {
	return res["content"].([]any)[0].(map[string]any)["text"].(string)
}

// A slice-sized task text, as the retrospective collector writes one.
var taskText = "Run this command:\n\npython3 collector.py --cluster-review p/l/c --slice-file - <<'SLICE'\nUPGRADE_RETROSPECTIVE_SLICE " + strings.Repeat("eJzLSM3JyVcozy/KSQEAGgQEXQ", 400) + "\nSLICE\n\nReturn the line it prints."

// A text_file is sent as its entry's text: the adapter receives exactly the
// request the same text inline would make, with no text_file on it, in the
// single shape and in a batch mixing the two.
func TestATextFileIsSentAsTheTextInlineWouldBe(t *testing.T) {
	dir := taskDir(t)
	path := writeTask(t, dir, "p_l_c-0a1b2c3d.task", taskText)
	params := `{"project":"p","location":"l","cluster":"c"}`
	inline, _ := json.Marshal(taskText)
	cases := map[string][2]string{
		"single": {
			`{"addressee":"cluster","text_file":"` + path + `","parameters":` + params + `}`,
			`{"addressee":"cluster","text":` + string(inline) + `,"parameters":` + params + `}`,
		},
		"batch": {
			`{"tasks":[{"addressee":"cluster","text_file":"` + path + `","parameters":` + params + `},{"addressee":"cluster","text":"b"}]}`,
			`{"tasks":[{"addressee":"cluster","text":` + string(inline) + `,"parameters":` + params + `},{"addressee":"cluster","text":"b"}]}`,
		},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			res, byFile := callTool(t, c[0], nil)
			if res["isError"] == true {
				t.Fatalf("by file refused: %s", resultText(res))
			}
			_, byText := callTool(t, c[1], nil)
			if len(byFile) != 1 || !reflect.DeepEqual(byFile, byText) {
				t.Fatalf("by file the adapter got %+v, inline %+v", byFile, byText)
			}
			wire, _ := json.Marshal(byFile[0])
			if bytes.Contains(wire, []byte("text_file")) {
				t.Errorf("text_file reached the adapter: %s", wire)
			}
		})
	}
}

// Every refusal is the call's error, and nothing is forwarded, so nothing
// is published.
func TestATextFileTheToolMayNotReadRefusesTheCallAndForwardsNothing(t *testing.T) {
	dir := taskDir(t)
	good := writeTask(t, dir, "good.task", "a task")
	outside := t.TempDir()
	if err := os.Chmod(outside, 0o700); err != nil {
		t.Fatal(err)
	}
	outsideFile := writeTask(t, outside, "x.task", "outside")
	if err := os.Symlink(outsideFile, filepath.Join(dir, "link.task")); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(dir, "sub.task"), 0o700); err != nil {
		t.Fatal(err)
	}
	writeTask(t, filepath.Join(dir, "sub.task"), "y.task", "nested")
	if err := syscall.Mkfifo(filepath.Join(dir, "fifo.task"), 0o600); err != nil {
		t.Fatal(err)
	}
	writeTask(t, dir, "big.task", strings.Repeat("x", lib.DelegateTextCap+1))
	writeTask(t, dir, "cap.task", strings.Repeat("x", lib.DelegateTextCap))
	writeTask(t, dir, "binary.task", "\xff\xfe")
	writeTask(t, dir, "nul.task", "a\x00b")

	cases := map[string]struct{ args, want string }{
		"another directory":       {`{"addressee":"cluster","text_file":"` + outsideFile + `"}`, "directly in " + dir},
		"a relative path":         {`{"addressee":"cluster","text_file":"good.task"}`, "directly in"},
		"a dot-dot path":          {`{"addressee":"cluster","text_file":"` + dir + `/../delegate-tasks/good.task"}`, "directly in"},
		"a subdirectory":          {`{"addressee":"cluster","text_file":"` + dir + `/sub.task/y.task"}`, "directly in"},
		"a name not ending .task": {`{"addressee":"cluster","text_file":"` + dir + `/good"}`, "directly in"},
		"a hidden name":           {`{"addressee":"cluster","text_file":"` + dir + `/.task"}`, "directly in"},
		"a symlink":               {`{"addressee":"cluster","text_file":"` + dir + `/link.task"}`, "can't be read"},
		"a directory":             {`{"addressee":"cluster","text_file":"` + dir + `/sub.task"}`, "not a regular file"},
		"a fifo":                  {`{"addressee":"cluster","text_file":"` + dir + `/fifo.task"}`, "not a regular file"},
		"a missing file":          {`{"addressee":"cluster","text_file":"` + dir + `/gone.task"}`, "can't be read"},
		"over the cap":            {`{"addressee":"cluster","text_file":"` + dir + `/big.task"}`, "too long"},
		"not UTF-8":               {`{"addressee":"cluster","text_file":"` + dir + `/binary.task"}`, "not text"},
		"a NUL":                   {`{"addressee":"cluster","text_file":"` + dir + `/nul.task"}`, "not text"},
		"text and text_file":      {`{"addressee":"cluster","text":"x","text_file":"` + good + `"}`, "not both"},
		"both in a batch entry":   {`{"tasks":[{"addressee":"a","text":"ok"},{"addressee":"cluster","text":"x","text_file":"` + good + `"}]}`, "task 2: send either text or text_file, not both"},
		"a bad file in a batch":   {`{"tasks":[{"addressee":"a","text_file":"` + good + `"},{"addressee":"cluster","text_file":"` + dir + `/link.task"}]}`, "task 2: text_file link.task"},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			res, got := callTool(t, c.args, nil)
			if res["isError"] != true || !strings.Contains(resultText(res), c.want) {
				t.Fatalf("want a refusal naming %q, got %v", c.want, res)
			}
			if len(got) != 0 {
				t.Fatalf("a refused call reached the adapter: %+v", got)
			}
			if strings.Contains(resultText(res), "outside") || strings.Contains(resultText(res), "nested") {
				t.Errorf("the refusal quotes a file's contents: %s", resultText(res))
			}
		})
	}
	t.Run("at the cap", func(t *testing.T) {
		res, got := callTool(t, `{"addressee":"cluster","text_file":"`+dir+`/cap.task"}`, nil)
		if res["isError"] == true || len(got) != 1 || len(got[0].Text) != lib.DelegateTextCap {
			t.Fatalf("a file at the cap: %v, adapter got %d request(s)", res, len(got))
		}
	})
}

// The directory is reached without following a symlink at any component,
// must be the worker's own and private, and is never created by a reader.
func TestTheTaskDirectoryMustBePrivateAndReachedWithoutASymlink(t *testing.T) {
	base := t.TempDir()
	real := filepath.Join(base, "real")
	if err := os.Mkdir(real, 0o700); err != nil {
		t.Fatal(err)
	}
	writeTask(t, real, "t.task", "a task")
	if err := os.Symlink(real, filepath.Join(base, "link")); err != nil {
		t.Fatal(err)
	}
	shared := filepath.Join(base, "shared")
	if err := os.Mkdir(shared, 0o700); err != nil {
		t.Fatal(err)
	}
	writeTask(t, shared, "t.task", "a task")
	if err := os.Chmod(shared, 0o750); err != nil {
		t.Fatal(err)
	}
	// base/up/real is base/real through a symlinked parent.
	if err := os.Symlink(base, filepath.Join(base, "up")); err != nil {
		t.Fatal(err)
	}
	cases := map[string]string{
		"a symlinked directory":        filepath.Join(base, "link"),
		"a group-readable directory":   shared,
		"a missing directory":          filepath.Join(base, "absent"),
		"a symlink higher in the path": filepath.Join(base, "up", "real"),
	}
	for name, dir := range cases {
		t.Run(name, func(t *testing.T) {
			t.Setenv(EnvDelegateTaskDir, dir)
			res, got := callTool(t, `{"addressee":"cluster","text_file":"`+filepath.Join(dir, "t.task")+`"}`, nil)
			if res["isError"] != true || !strings.Contains(resultText(res), "the task directory can't be used") || len(got) != 0 {
				t.Fatalf("want the directory refused, got %v and %d forwarded", res, len(got))
			}
		})
	}
	if _, err := os.Stat(filepath.Join(base, "absent")); !os.IsNotExist(err) {
		t.Errorf("reading made the task directory: %v", err)
	}
	t.Run("the real directory", func(t *testing.T) {
		t.Setenv(EnvDelegateTaskDir, real)
		if res, got := callTool(t, `{"addressee":"cluster","text_file":"`+filepath.Join(real, "t.task")+`"}`, nil); res["isError"] == true || len(got) != 1 {
			t.Fatalf("the private directory refused: %v", res)
		}
	})
}

// The file is read once, when the call arrives: a change after it is not
// what is sent, and the log names the file and its size, never its text.
func TestATextFileIsReadOnceAndLoggedBySizeAndName(t *testing.T) {
	dir := taskDir(t)
	path := writeTask(t, dir, "p_l_c-00000001.task", "SECRET-LOOKING-TEXT the task")
	var buf bytes.Buffer
	log := slog.New(slog.NewTextHandler(&buf, nil))
	res, got := callTool(t, `{"addressee":"cluster","text_file":"`+path+`"}`, log)
	if res["isError"] == true || len(got) != 1 || got[0].Text != "SECRET-LOOKING-TEXT the task" {
		t.Fatalf("got %v, %+v", res, got)
	}
	if err := os.Chmod(path, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("changed"), 0o600); err != nil {
		t.Fatal(err)
	}
	if got[0].Text != "SECRET-LOOKING-TEXT the task" {
		t.Fatalf("the sent text changed with the file")
	}
	line := buf.String()
	if !strings.Contains(line, "file=p_l_c-00000001.task") || !strings.Contains(line, "bytes=28") {
		t.Errorf("the log doesn't name the file and its size: %q", line)
	}
	if strings.Contains(line, "SECRET-LOOKING-TEXT") || strings.Contains(line, dir) {
		t.Errorf("the log carries the text or the directory: %q", line)
	}
}

// A call with no text_file is forwarded as before: decoding through the
// call's own type changes nothing about it.
func TestACallWithoutATextFileIsForwardedUnchanged(t *testing.T) {
	taskDir(t)
	for _, args := range []string{
		`{"addressee":"platform","text":"how is the fleet?"}`,
		`{"addressee":"cluster","text":"x","parameters":{"cluster":"dev"}}`,
		`{"tasks":[{"addressee":"cluster","text":"a"},{"addressee":"cluster","text":""}]}`,
		`{"addressee":"platform"}`,
		`{"tasks":[]}`,
	} {
		var want lib.DelegateRequest
		if err := json.Unmarshal([]byte(args), &want); err != nil {
			t.Fatal(err)
		}
		_, got := callTool(t, args, nil)
		if len(got) != 1 {
			t.Fatalf("%s: forwarded %d", args, len(got))
		}
		wantWire, _ := json.Marshal(want)
		gotWire, _ := json.Marshal(got[0])
		if !bytes.Equal(wantWire, gotWire) {
			t.Errorf("%s: forwarded %s, want %s", args, gotWire, wantWire)
		}
	}
}

func TestTheTaskDirectoryDefaultsAndRespectsEnv(t *testing.T) {
	t.Setenv(EnvDelegateTaskDir, "")
	if got := delegateTaskDir(); got != DefaultDelegateTaskDir {
		t.Errorf("default = %q", got)
	}
	t.Setenv(EnvDelegateTaskDir, "/x/y")
	if got := delegateTaskDir(); got != "/x/y" {
		t.Errorf("env = %q", got)
	}
}

// countingReader is an endless stream of one byte that counts what it gives.
type countingReader struct{ n int }

func (c *countingReader) Read(p []byte) (int, error) {
	for i := range p {
		p[i] = 'x'
	}
	c.n += len(p)
	return len(p), nil
}

// A text past the cap is refused after one byte more than the cap is read,
// however long the file: the read is bounded, not checked after the fact.
func TestATaskTextFarOverTheCapIsRefusedWithABoundedRead(t *testing.T) {
	r := &countingReader{}
	data, over, err := readTaskText(r)
	if err != nil || !over {
		t.Fatalf("an endless text: over=%v err=%v", over, err)
	}
	if r.n > lib.DelegateTextCap+1 || len(data) > lib.DelegateTextCap+1 {
		t.Errorf("read %d bytes of an endless text, want at most %d", r.n, lib.DelegateTextCap+1)
	}
	dir := taskDir(t)
	f, err := os.OpenFile(filepath.Join(dir, "huge.task"), os.O_CREATE|os.O_WRONLY, 0o400)
	if err != nil {
		t.Fatal(err)
	}
	// A sparse file of a gibibyte: no disk, and a read of it whole would
	// show as the test's memory.
	if err := f.Truncate(1 << 30); err != nil {
		t.Fatal(err)
	}
	f.Close()
	for _, name := range []string{"big.task", "huge.task"} {
		if name == "big.task" {
			writeTask(t, dir, name, strings.Repeat("x", lib.DelegateTextCap+1))
		}
		res, got := callTool(t, `{"addressee":"cluster","text_file":"`+filepath.Join(dir, name)+`"}`, nil)
		if res["isError"] != true || !strings.Contains(resultText(res), "too long") || len(got) != 0 {
			t.Errorf("%s: want a refusal and nothing forwarded, got %v and %d", name, res, len(got))
		}
	}
}

// A batch as long as a reader takes, past the widest a writer offers, has
// every file read and goes to the adapter whole, whose check holds it to the
// width the turn was offered.
func TestABatchAtTheReadersMaximumIsReadWhole(t *testing.T) {
	dir := taskDir(t)
	path := writeTask(t, dir, "t.task", "a task")
	entries := make([]string, lib.DelegateBatchReadMax)
	for i := range entries {
		entries[i] = `{"addressee":"cluster","text_file":"` + path + `"}`
	}
	res, got := callTool(t, `{"tasks":[`+strings.Join(entries, ",")+`]}`, nil)
	if res["isError"] == true || len(got) != 1 || len(got[0].Tasks) != lib.DelegateBatchReadMax {
		t.Fatalf("want the batch forwarded whole, got %v and %+v", res, got)
	}
	for i, e := range got[0].Tasks {
		if e.Text != "a task" {
			t.Fatalf("task %d: text %q, want the file's", i+1, e.Text)
		}
	}
}

// A batch longer than any reader takes reads none of its files.
func TestABatchOverTheMaximumReadsNoFile(t *testing.T) {
	dir := taskDir(t)
	path := writeTask(t, dir, "t.task", "a task")
	entries := make([]string, lib.DelegateBatchReadMax+1)
	for i := range entries {
		entries[i] = `{"addressee":"cluster","text_file":"` + path + `"}`
	}
	var buf bytes.Buffer
	// The single shape's text_file beside the batch is not read either.
	res, got := callTool(t, `{"text_file":"`+path+`","tasks":[`+strings.Join(entries, ",")+`]}`, slog.New(slog.NewTextHandler(&buf, nil)))
	if res["isError"] != true || !strings.Contains(resultText(res), "over the most a delegation takes") || len(got) != 0 {
		t.Fatalf("want the batch refused before any read, got %v and %d", res, len(got))
	}
	if strings.Contains(buf.String(), "read from its file") {
		t.Errorf("a file was read for a refused batch: %q", buf.String())
	}
}

// The reader and the writer get the directory from one value: the delegate
// server's env names what a delegating turn's tool children are told, and a
// pod with no place for the directory tells its tool children nothing.
func TestTheDelegateServerAndTheToolChildrenAgreeOnTheTaskDirectory(t *testing.T) {
	base := t.TempDir()
	conf := filepath.Join(base, "delegate-tasks")
	t.Setenv(EnvDelegateTaskDir, conf)
	tmpl := &persona.MCPServer{Name: "a2a", Command: "x"}
	for _, reused := range []bool{false, true} {
		dir, err := turnDelegateTaskDir(reused)
		if err != nil {
			t.Fatal(err)
		}
		s := turnDelegateServer(tmpl, true, "/run/t.sock", dir, &lib.Envelope{})
		env := withDelegateTaskDirEnv([]string{"PATH=/bin"}, dir)
		if want := EnvDelegateTaskDir + "=" + dir; s.Env[EnvDelegateTaskDir] != dir || env[len(env)-1] != want {
			t.Fatalf("reused=%v: the server reads %q, the tool children are told %v", reused, s.Env[EnvDelegateTaskDir], env)
		}
	}
	t.Setenv(EnvDelegateTaskDir, filepath.Join(base, "absent", "delegate-tasks"))
	if env := withDelegateTaskDirEnv([]string{"PATH=/bin"}, delegateTaskDir()); len(env) != 1 {
		t.Errorf("a directory with no parent was named to the tool children: %v", env)
	}
}

// A pod that runs one task reads the configured directory. A reused pod's
// turns, which can have different requesters, each get a fresh directory
// beside it, so no turn's tool reads a task file an earlier turn wrote.
func TestEachTurnOfAReusedPodGetsATaskDirectoryOfItsOwn(t *testing.T) {
	conf := filepath.Join(t.TempDir(), "delegate-tasks")
	t.Setenv(EnvDelegateTaskDir, conf)
	if dir, err := turnDelegateTaskDir(false); err != nil || dir != conf {
		t.Fatalf("one task: %q %v, want %q", dir, err, conf)
	}
	a, errA := turnDelegateTaskDir(true)
	b, errB := turnDelegateTaskDir(true)
	if errA != nil || errB != nil || a == b || a == conf {
		t.Fatalf("two reused turns got %q and %q (%v %v), want two fresh directories", a, b, errA, errB)
	}
	for _, d := range []string{a, b} {
		if filepath.Dir(d) != filepath.Dir(conf) || !strings.HasPrefix(filepath.Base(d), filepath.Base(conf)+"-") {
			t.Errorf("%q is not beside %q", d, conf)
		}
	}
	// A file the first turn's collector wrote is not the second turn's to send.
	for _, d := range []string{a, b} {
		if err := os.Mkdir(d, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	path := writeTask(t, a, "left.task", "an earlier turn's task")
	t.Setenv(EnvDelegateTaskDir, b)
	res, got := callTool(t, `{"addressee":"cluster","text_file":"`+path+`"}`, nil)
	if res["isError"] != true || len(got) != 0 {
		t.Errorf("an earlier turn's file was sent: %v, %d forwarded", res, len(got))
	}
}

// A script the model names reaches the adapter as sent, beside a text_file
// or not, so the adapter's refusal of a script on the model's path holds.
func TestAScriptInTheCallIsCarriedToTheAdaptersCheck(t *testing.T) {
	dir := taskDir(t)
	path := writeTask(t, dir, "s.task", "a task")
	single, _, err := expandDelegateCall(delegateCall{Addressee: "cluster", TextFile: path, Script: "x.py"}, dir)
	if err != nil || single.Script != "x.py" || single.Text != "a task" {
		t.Fatalf("single shape: %+v %v", single, err)
	}
	if validateDelegate(single) == "" {
		t.Errorf("the adapter's check took a call naming a script")
	}
	batch, _, err := expandDelegateCall(delegateCall{Tasks: []delegateCallTask{{Addressee: "cluster", TextFile: path, Script: "y.py"}, {Addressee: "cluster", Text: "b"}}}, dir)
	if err != nil || len(batch.Tasks) != 2 || batch.Tasks[0].Script != "y.py" || batch.Tasks[1].Script != "" {
		t.Fatalf("batch: %+v %v", batch, err)
	}
}

// A hard link to some other file of the worker's is refused, not forwarded.
func TestAHardLinkedTaskFileIsRefused(t *testing.T) {
	dir := taskDir(t)
	other := filepath.Join(t.TempDir(), "result.txt")
	if err := os.WriteFile(other, []byte("a child's result"), 0o400); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(dir, "linked.task")
	if err := os.Link(other, link); err != nil {
		t.Skipf("no hard link here: %v", err)
	}
	res, got := callTool(t, `{"addressee":"cluster","text_file":"`+link+`"}`, nil)
	if res["isError"] != true || !strings.Contains(resultText(res), "not a regular file") || len(got) != 0 {
		t.Errorf("want a refusal and nothing forwarded, got %v and %d", res, len(got))
	}
}
