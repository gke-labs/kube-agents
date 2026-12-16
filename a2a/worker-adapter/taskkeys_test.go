package workeradapter

import (
	"context"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io"
	"log/slog"
	"maps"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// logBackstop bounds a wait for a log line or for the worker's end. It is a
// backstop for a hang, far above the time a run takes.
const logBackstop = 60 * time.Second

// lineKeys reads one JSON log line and returns its keys with their values.
// It fails the test when the line holds a key two times: encoding/json keeps
// the last value of a repeated key, so a plain Unmarshal cannot see one.
func lineKeys(t *testing.T, line string) map[string]any {
	t.Helper()
	dec := json.NewDecoder(strings.NewReader(line))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		t.Fatalf("not a JSON object: %q", line)
	}
	keys := map[string]any{}
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			t.Fatalf("read a key of %q: %v", line, err)
		}
		key := tok.(string)
		var value any
		if err := dec.Decode(&value); err != nil {
			t.Fatalf("read the value of %q in %q: %v", key, line, err)
		}
		if _, twice := keys[key]; twice {
			t.Errorf("the key %q is on the line two times: %s", key, line)
		}
		keys[key] = value
	}
	return keys
}

// jsonLogLines is a JSON log, one line each, with no empty line.
func jsonLogLines(log string) []string {
	var lines []string
	for _, line := range strings.Split(log, "\n") {
		if line != "" {
			lines = append(lines, line)
		}
	}
	return lines
}

// profileTaskRun is one task that a profile worker ran: the lines that the
// worker wrote from the confirm to the end of the task (the after-task reset
// of the workspace), the worker's whole log, and the bus.
type profileTaskRun struct {
	taskLines []string
	log       string
	url       string
}

// runProfileTask runs one task on a profile worker whose harness writes
// stream, with the worker's log at the debug level.
func runProfileTask(t *testing.T, task string, submission *lib.Envelope, stream []string) profileTaskRun {
	t.Helper()
	useRespawnScope(t)
	url := startServer(t)
	d := newFakeDispatcher(t, url)
	file := filepath.Join(t.TempDir(), "stream.jsonl")
	if err := os.WriteFile(file, []byte(strings.Join(stream, "\n")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	harness := stub(t, fmt.Sprintf("read first || exit 1\ncat %s\n", file))
	cfg := profileWorkerConfig(t, url, harness)
	cfg.Driver = NewCoreAgentDriver(coreagentwire.Policy{}, nil)
	var logBuf syncBuffer
	cfg.Logger = slog.New(slog.NewJSONHandler(&logBuf, &slog.HandlerOptions{Level: slog.LevelDebug}))
	ln, addr := readyListener(t)
	ctx, cancel := context.WithCancel(context.Background())
	ended := make(chan struct{})
	go func() {
		defer close(ended)
		_ = RunProfileWorker(ctx, cfg, ProfileWorkerConfig{
			Tier: pwTier, ReadyAddr: addr, readyListener: ln, deadlineMargin: time.Second,
			PersonaDir: fleetAuditPersona, Harness: persona.CoreAgent, Workdir: "/scratch",
			// With a reset path, the after-task reset writes the task's last line.
			ResetPaths: []string{t.TempDir()},
		})
	}()
	t.Cleanup(func() {
		cancel()
		select {
		case <-ended:
		case <-time.After(logBackstop):
			t.Error("the profile worker did not end")
		}
	})
	waitReady(t, addr)

	// The worker's accept window: far above the time to the confirm.
	const acceptSeconds = 30
	d.offer(task, submission, acceptSeconds)
	d.nextAccept(logBackstop)
	confirmAt := len(logBuf.String())
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task})
	if _, final := drainLeases(d, task, logBackstop); !final {
		t.Fatal("no final renewal")
	}
	const lastLine = `"msg":"workspace reset"`
	deadline := time.Now().Add(logBackstop)
	for !strings.Contains(logBuf.String()[confirmAt:], lastLine) {
		if time.Now().After(deadline) {
			t.Fatalf("no after-task reset line in the worker's log:\n%s", logBuf.String())
		}
		time.Sleep(20 * time.Millisecond)
	}
	log := logBuf.String()
	run := profileTaskRun{log: log, url: url}
	for _, line := range jsonLogLines(log[confirmAt:]) {
		run.taskLines = append(run.taskLines, line)
		if strings.Contains(line, lastLine) {
			break
		}
	}
	return run
}

// Each line that a profile worker writes for a task, from the confirm to the
// end of the task, carries the task id, the correlationId, the profile and
// the tier, each one time. A task that a trigger started also carries the
// trigger's name and origin. No line has the key taskId.
func TestEachLineOfAProfileTaskCarriesTheTaskKeysOneTime(t *testing.T) {
	const (
		triggerName   = "schedule/compliance-audit-canary"
		triggerOrigin = "builtin"
	)
	for _, tc := range []struct {
		name, task, authority string
	}{
		{"a task with no trigger", "task-keys-plain", ""},
		{"a task that a trigger started", "task-keys-trigger",
			`{"trigger":{"name":"` + triggerName + `","origin":"` + triggerOrigin + `","stream":"compliance-audit-canary"}}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			submission := profileSubmission(t, tc.task, "do the thing", nil)
			if tc.authority != "" {
				submission = withAuthority(t, submission, tc.authority)
			}
			run := runProfileTask(t, tc.task, submission, []string{
				`{"type":"init","session":"s-keys","model":"m"}`,
				`{"type":"tool_call","id":"call_keys","tool":"load_skill","input":{"name":"fleet-audit"}}`,
				`{"type":"tool_result","id":"call_keys","tool":"load_skill","text":"ok"}`,
				`{"type":"result","text":"done"}`,
			})
			want := map[string]any{
				lib.LogKeyTask: tc.task, lib.LogKeyCorrelationID: "corr-" + tc.task,
				lib.LogKeyProfile: pwProfile, lib.LogKeyTier: pwTier,
			}
			seen := map[string]bool{}
			for _, line := range run.taskLines {
				keys := lineKeys(t, line)
				msg, _ := keys["msg"].(string)
				seen[msg] = true
				for key, value := range want {
					if keys[key] != value {
						t.Errorf("%q: %s = %v, want %v: %s", msg, key, keys[key], value, line)
					}
				}
				name, origin := keys[lib.LogKeyTrigger], keys[lib.LogKeyTriggerOrigin]
				switch {
				case tc.authority == "" && (name != nil || origin != nil):
					t.Errorf("%q: trigger keys %v, %v on a task with no trigger", msg, name, origin)
				case tc.authority != "" && (name != triggerName || origin != triggerOrigin):
					t.Errorf("%q: trigger %v, origin %v; want %q, %q", msg, name, origin, triggerName, triggerOrigin)
				}
			}
			// The lines of the task's start, of its tool call, of its
			// terminal and of its end are among them.
			for _, msg := range []string{"harness session started", toolCallStartedMsg, toolCallEndedMsg, "terminal published", "workspace reset"} {
				if !seen[msg] {
					t.Errorf("no line %q between the confirm and the end of the task:\n%s", msg, strings.Join(run.taskLines, "\n"))
				}
			}
			// No line of the worker, of a task or not, has a key two times
			// or the key taskId.
			for _, line := range jsonLogLines(run.log) {
				if _, has := lineKeys(t, line)["taskId"]; has {
					t.Errorf("a line has the key taskId: %s", line)
				}
			}
		})
	}
}

// The adapter copies no activity entry to stderr: a tool call's activity
// entry goes to the bus, and the worker's log has the two per-tool lines of
// the call and nothing of the entry's title.
func TestTheAdapterCopiesNoActivityEntryToItsLog(t *testing.T) {
	const (
		task   = "task-activity-log"
		marker = "TITLE-MARKER"
		call   = "call_activity"
	)
	run := runProfileTask(t, task, profileSubmission(t, task, "do the thing", nil), []string{
		`{"type":"init","session":"s-activity","model":"m"}`,
		`{"type":"tool_call","id":"` + call + `","tool":"read_file","input":{"path":"/scratch/` + marker + `.yaml"}}`,
		`{"type":"tool_result","id":"` + call + `","tool":"read_file","text":"ok"}`,
		`{"type":"result","text":"done"}`,
	})

	// The entry is on the bus, and its title holds the marker.
	activity := foldTask(t, testClient(t, run.url), pwProfile, task).Artifact(lib.ArtifactActivity)
	if activity == nil || len(activity.Parts) != 1 {
		t.Fatalf("the activity artifact is %+v, want one entry", activity)
	}
	var entry struct {
		Title string `json:"title"`
	}
	if err := json.Unmarshal(activity.Parts[0].Data, &entry); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(entry.Title, marker) {
		t.Fatalf("the activity entry's title is %q, want it to hold %q", entry.Title, marker)
	}

	// The log has the call's two lines, and no line holds the marker.
	var statuses []any
	for _, line := range jsonLogLines(run.log) {
		if strings.Contains(line, marker) {
			t.Errorf("a line of the worker's log holds the activity entry's title: %s", line)
		}
		if keys := lineKeys(t, line); keys[toolLineCallKey] == call {
			statuses = append(statuses, keys[toolLineStatusKey])
			if msg := keys["msg"]; msg != toolCallStartedMsg && msg != toolCallEndedMsg {
				t.Errorf("a line that is not a per-tool line names the call: %s", line)
			}
		}
	}
	if !slices.Equal(statuses, []any{toolStatusStarted, toolStatusOK}) {
		t.Errorf("the lines of the call have the statuses %v, want one start line and one end line:\n%s", statuses, run.log)
	}
}

// A session pod makes a new logger for each task from the pod's logger: a
// line of a task has that task's correlationId and no key of the task
// before it, and a line of no task has no key of a task. The first task's
// logger is made before its envelope is in hand, so a line from before the
// fetch has the task id only. A session pod has no tier.
func TestEachTaskOfASessionPodHasItsOwnTaskKeys(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const session = "chat-otter-k3y5"
	first, second := "task-k-1", "task-k-2"
	submit(t, c, session, first, "first")
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var logBuf syncBuffer
	cfg := reuseConfig(url, first, session, recordingStub(t, t.TempDir(), ""))
	cfg.Logger = slog.New(slog.NewJSONHandler(&logBuf, &slog.HandlerOptions{Level: slog.LevelDebug}))
	// The fetch then says that it scans, before the envelope is in hand.
	cfg.OriginSeqStated = true
	done := runAdapter(ctx, cfg)
	waitState(t, c, session, first, lib.StateCompleted)
	submit(t, c, session, second, "second")
	waitState(t, c, session, second, lib.StateCompleted)
	cancel()
	waitOutcome(t, done, logBackstop)

	const (
		beforeFetch = "the spawner could not name this task's submission; falling back to scanning the in subject, which cannot tell an evicted submission from a steer"
		taken       = "next task taken from the session's own subjects"
		terminal    = "terminal published"
	)
	// seen is the tasks whose lines have each message.
	seen := map[string][]any{}
	for _, line := range jsonLogLines(logBuf.String()) {
		keys := lineKeys(t, line)
		msg, _ := keys["msg"].(string)
		task, correlation := keys[lib.LogKeyTask], keys[lib.LogKeyCorrelationID]
		seen[msg] = append(seen[msg], task)
		for _, key := range []string{lib.LogKeyTier, "taskId"} {
			if _, has := keys[key]; has {
				t.Errorf("a line of a session pod has the key %s: %s", key, line)
			}
		}
		switch {
		case task == nil && correlation != nil:
			t.Errorf("a line of no task has a correlationId: %s", line)
		case task == first && msg == beforeFetch && correlation != nil:
			t.Errorf("the line from before the fetch has a correlationId: %s", line)
		case task == first && msg != beforeFetch && correlation != "corr-"+first:
			t.Errorf("a line of the first task has the correlationId %v: %s", correlation, line)
		case task == second && correlation != "corr-"+second:
			t.Errorf("a line of the second task has the correlationId %v: %s", correlation, line)
		case task != nil && task != first && task != second:
			t.Errorf("a line names the task %v: %s", task, line)
		}
	}
	for msg, want := range map[string][]any{
		beforeFetch: {first},
		taken:       {second},
		terminal:    {first, second},
	} {
		if !slices.Equal(seen[msg], want) {
			t.Errorf("the lines %q are of the tasks %v, want %v:\n%s", msg, seen[msg], want, logBuf.String())
		}
	}
}

// The task watcher of a session pod writes a line for a message that it
// skips. The line has the id of the task that the message's subject names,
// one time. A submission whose envelope names another task keeps that id as
// otherTask and has no key of the envelope. A submission for another session
// has the correlationId of its envelope. Bytes that are no envelope, for a
// task that the pod has run, have no key of an envelope.
func TestALineOfAMessageThatTheTaskWatcherSkipsCarriesTheSubjectsTask(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const (
		session      = "chat-otter-w4tc"
		otherSession = "chat-heron-0000"
		first        = "task-w-1"
		named        = "task-w-2"
		otherTask    = "task-w-2-other"
		misdirected  = "task-w-3"
		last         = "task-w-4"
	)
	submit(t, c, session, first, "first")
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var logBuf syncBuffer
	cfg := reuseConfig(url, first, session, recordingStub(t, t.TempDir(), ""))
	cfg.Logger = slog.New(slog.NewJSONHandler(&logBuf, nil))
	done := runAdapter(ctx, cfg)
	waitState(t, c, session, first, lib.StateCompleted)

	// envelope is the bytes of a submission of the gateway for task,
	// addressed to the session to.
	envelope := func(task, to string) []byte {
		payload, err := json.Marshal(lib.Message{Role: "user", Parts: []lib.Part{{Kind: "text", Text: "x"}},
			MessageID: "msg-" + task, TaskID: task, ContextID: "ctx-" + task})
		if err != nil {
			t.Fatal(err)
		}
		env, err := lib.NewMessageEnvelope(gatewayParty, task, "ctx-"+task, "corr-"+task, payload,
			lib.WithTo(lib.Party{Session: to}))
		if err != nil {
			t.Fatal(err)
		}
		raw, err := json.Marshal(env)
		if err != nil {
			t.Fatal(err)
		}
		return raw
	}
	// The messages go on the bus as bytes: the client's Publish refuses an
	// envelope that disagrees with its subject.
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	pubCtx, pubCancel := context.WithTimeout(ctx, logBackstop)
	defer pubCancel()
	for _, message := range []struct {
		subject string
		data    []byte
	}{
		{lib.TaskInSubject(session, named), envelope(otherTask, session)},
		{lib.TaskInSubject(session, misdirected), envelope(misdirected, otherSession)},
		{lib.TaskInSubject(session, first), []byte("not an envelope")},
	} {
		if _, err := js.Publish(pubCtx, message.subject, message.data); err != nil {
			t.Fatal(err)
		}
	}
	// The watcher reads the session's subjects in stream order, so it has
	// passed the three messages when it takes the last task.
	submit(t, c, session, last, "last")
	waitState(t, c, session, last, lib.StateCompleted)
	cancel()
	waitOutcome(t, done, logBackstop)

	const (
		disagrees  = "task watcher skipping a submission whose task id disagrees with its subject"
		mismatch   = "task watcher skipping a to/addressee mismatch"
		unreadable = "task watcher skipping an unparseable envelope for a task it has run"
	)
	// want is, for each line, its task, its correlationId and its otherTask
	// (nil for a key that the line does not have).
	want := map[string][3]any{
		disagrees:  {named, nil, otherTask},
		mismatch:   {misdirected, "corr-" + misdirected, nil},
		unreadable: {first, nil, nil},
	}
	seen := map[string]int{}
	for _, line := range jsonLogLines(logBuf.String()) {
		keys := lineKeys(t, line)
		msg, _ := keys["msg"].(string)
		wanted, ok := want[msg]
		if !ok {
			continue
		}
		seen[msg]++
		got := [3]any{keys[lib.LogKeyTask], keys[lib.LogKeyCorrelationID], keys[logKeyOtherTask]}
		if got != wanted {
			t.Errorf("%q has the task, correlationId and otherTask %v, want %v: %s", msg, got, wanted, line)
		}
	}
	for msg := range want {
		if seen[msg] != 1 {
			t.Errorf("the log has the line %q %d times, want 1:\n%s", msg, seen[msg], logBuf.String())
		}
	}
}

// adapterSourceDirs are the folders of the adapter's non-test source.
var adapterSourceDirs = []string{".", filepath.Join("..", "cmd", "worker-adapter")}

// eachAdapterNode calls visit for each node of the adapter's non-test
// source, with the constants of its file's package level that hold a string
// literal, and with the name of the function that the node is in ("" outside
// a function).
func eachAdapterNode(t *testing.T, visit func(fset *token.FileSet, consts map[string]string, fn string, n ast.Node)) {
	t.Helper()
	fset := token.NewFileSet()
	for _, dir := range adapterSourceDirs {
		entries, err := os.ReadDir(dir)
		if err != nil {
			t.Fatal(err)
		}
		var files []*ast.File
		consts := map[string]string{}
		for _, entry := range entries {
			name := entry.Name()
			if !strings.HasSuffix(name, ".go") || strings.HasSuffix(name, "_test.go") {
				continue
			}
			file, err := parser.ParseFile(fset, filepath.Join(dir, name), nil, 0)
			if err != nil {
				t.Fatal(err)
			}
			files = append(files, file)
			for _, decl := range file.Decls {
				gen, ok := decl.(*ast.GenDecl)
				if !ok || gen.Tok != token.CONST {
					continue
				}
				for _, spec := range gen.Specs {
					value := spec.(*ast.ValueSpec)
					for i, v := range value.Values {
						if lit, ok := v.(*ast.BasicLit); ok && lit.Kind == token.STRING && i < len(value.Names) {
							text, _ := strconv.Unquote(lit.Value)
							consts[value.Names[i].Name] = text
						}
					}
				}
			}
		}
		if len(files) == 0 {
			t.Fatalf("no source file in %s", dir)
		}
		for _, file := range files {
			for _, decl := range file.Decls {
				fn := ""
				if f, ok := decl.(*ast.FuncDecl); ok {
					fn = f.Name.Name
				}
				ast.Inspect(decl, func(n ast.Node) bool {
					if n != nil {
						visit(fset, consts, fn, n)
					}
					return true
				})
			}
		}
	}
}

// onWorkersLogger reports whether call writes a line directly on a logger
// of the pod, the profile worker's (w.cfg.Logger) or a pod-level proxy's
// (p.log), and gives the line's message.
func onWorkersLogger(call *ast.CallExpr) (string, bool) {
	method, ok := call.Fun.(*ast.SelectorExpr)
	if !ok || !slices.Contains([]string{"Debug", "Info", "Warn", "Error"}, method.Sel.Name) {
		return "", false
	}
	logger, ok := method.X.(*ast.SelectorExpr)
	if !ok {
		return "", false
	}
	switch owner := logger.X.(type) {
	case *ast.Ident: // p.log
		if owner.Name != "p" || logger.Sel.Name != "log" {
			return "", false
		}
	case *ast.SelectorExpr: // w.cfg.Logger
		w, ok := owner.X.(*ast.Ident)
		if !ok || w.Name != "w" || owner.Sel.Name != "cfg" || logger.Sel.Name != "Logger" {
			return "", false
		}
	default:
		return "", false
	}
	msg := ""
	if len(call.Args) > 0 {
		if lit, ok := call.Args[0].(*ast.BasicLit); ok && lit.Kind == token.STRING {
			msg, _ = strconv.Unquote(lit.Value)
		}
	}
	return msg, true
}

// libKey reports whether e is lib.<name>.
func libKey(e ast.Expr, name string) bool {
	sel, ok := e.(*ast.SelectorExpr)
	if !ok {
		return false
	}
	pkg, ok := sel.X.(*ast.Ident)
	return ok && pkg.Name == "lib" && sel.Sel.Name == name
}

// taskKey reports whether e is the task key as a string literal, "task" or
// "taskId", or a constant of its file's package that holds one of these
// values as a string literal.
func taskKey(consts map[string]string, e ast.Expr) bool {
	text := ""
	switch v := e.(type) {
	case *ast.BasicLit:
		if v.Kind == token.STRING {
			text, _ = strconv.Unquote(v.Value)
		}
	case *ast.Ident:
		text = consts[v.Name]
	}
	return text == "task" || text == "taskId"
}

// keyListItems gives the items that n puts into a list of log keys and
// values: the elements of a slice literal of any, and the items that an
// append call adds. A list that is built in a variable before its call, and
// a list for a function that is no method of a logger, is one of the two.
func keyListItems(n ast.Node) []ast.Expr {
	switch v := n.(type) {
	case *ast.CompositeLit:
		list, ok := v.Type.(*ast.ArrayType)
		if !ok || list.Len != nil {
			return nil
		}
		switch elt := list.Elt.(type) {
		case *ast.Ident:
			if elt.Name != "any" {
				return nil
			}
		case *ast.InterfaceType:
			if elt.Methods != nil && len(elt.Methods.List) > 0 {
				return nil
			}
		default:
			return nil
		}
		return v.Elts
	case *ast.CallExpr:
		if fn, ok := v.Fun.(*ast.Ident); ok && fn.Name == "append" && len(v.Args) > 1 {
			return v.Args[1:]
		}
	}
	return nil
}

// taskKeyInList reports whether n puts the task key into a key list: as a
// literal or a constant of the package with its value (literal), or as
// lib.LogKeyTask (named).
func taskKeyInList(consts map[string]string, n ast.Node) (literal, named bool) {
	for _, item := range keyListItems(n) {
		literal = literal || taskKey(consts, item)
		named = named || libKey(item, "LogKeyTask")
	}
	return literal, named
}

// No log call of the adapter passes the task key as a literal, as "task" or
// as "taskId", and none passes a constant of its own package with one of
// these values: a line on the task's logger would then have the key two
// times, and a line on another logger passes lib.LogKeyTask, which the
// closed list below holds. No key list has it either, also a list that is
// built before its call or that goes to a function that is no logger method.
func TestNoLogCallPassesTheTaskKeyAsALiteral(t *testing.T) {
	// The methods of a logger that take keys, and the method that makes a
	// logger with keys.
	logMethods := map[string]bool{
		"Debug": true, "Info": true, "Warn": true, "Error": true, "Log": true, "With": true,
		"DebugContext": true, "InfoContext": true, "WarnContext": true, "ErrorContext": true,
	}
	calls := 0
	eachAdapterNode(t, func(fset *token.FileSet, consts map[string]string, fn string, n ast.Node) {
		if literal, _ := taskKeyInList(consts, n); literal {
			t.Errorf("%s: a key list in %s has the task key as a literal", fset.Position(n.Pos()), fn)
		}
		call, ok := n.(*ast.CallExpr)
		if !ok {
			return
		}
		sel, ok := call.Fun.(*ast.SelectorExpr)
		if !ok {
			return
		}
		pkg, _ := sel.X.(*ast.Ident)
		if !logMethods[sel.Sel.Name] && (pkg == nil || pkg.Name != "slog") {
			return
		}
		calls++
		for _, arg := range call.Args {
			// A key list that a call passes as a slice.
			if list, ok := arg.(*ast.CompositeLit); ok {
				if slices.ContainsFunc(list.Elts, func(e ast.Expr) bool { return taskKey(consts, e) }) {
					t.Errorf("%s: a log call in %s passes the task key as a literal in a list", fset.Position(call.Pos()), fn)
				}
			}
			if taskKey(consts, arg) {
				t.Errorf("%s: a log call in %s passes the task key as a literal", fset.Position(call.Pos()), fn)
			}
		}
	})
	// The check read the log calls: the adapter has far more than this.
	if calls < 100 {
		t.Errorf("the check read %d log calls, want each log call of the adapter", calls)
	}
}

// The lines that pass the task key themselves are a closed list: the lines
// that have a task id and no logger of that task. A new line of a task
// belongs on the task's logger (tasklog.go), which has the correlationId; a
// line that cannot be there is added here with its reason. The functions
// that make a logger with the task key are a closed list too.
func TestTheLinesThatPassTheTaskKeyThemselvesAreAClosedList(t *testing.T) {
	// Lines that pass lib.LogKeyTask themselves, by message.
	wantLines := []string{
		// profileWorker.loop: a confirm for a task that the worker does not
		// hold. The id is the confirm's; the worker has no logger for it.
		"a confirm for a task this pod isn't waiting on; ignoring it",
		// sessionLoop: lines between two tasks, after the task that they
		// name ended. The loop has the outcome of that task and the pod's
		// logger.
		"no turn of the task was kept, and this harness keeps only completed turns; the next run starts from the conversation as it was",
		"the turn was stopped before the harness reported its session; keeping the one it was resuming",
		"the harness reported no session to resume; exiting so the next turn starts cold with the conversation so far",
		"the turn was refused before its harness ran; exiting so the next turn starts on a fresh pod",
		// main: the run of a session pod failed. main has the pod's logger
		// and the id that the pod started with.
		"adapter run failed",
	}
	// Functions that make a logger with lib.LogKeyTask.
	wantLoggers := []string{
		// main: the lines that it writes before Run in a pod that starts
		// with a task. main has the id that the pod started with and no
		// envelope.
		"startLogger",
		// The one place of the package that adds the task id to a logger
		// (tasklog.go).
		"withTaskKey",
	}
	// Functions that make the logger of a task.
	wantTaskLoggers := []string{
		// A one-task pod and the first task of a session pod: before the
		// fetch of the envelope.
		"Run",
		// A profile worker: where it has the offer and its envelope.
		"hold",
		// A profile worker: an offer that it declines (busy, or one that did
		// not pass admitOffer, whose envelope may not parse). The logger has
		// the offer's id and no key of an envelope.
		"loop",
		// The first task of a warm pod.
		"runWarm",
		// Each later task of a session pod.
		"sessionLoop",
		// The task watcher of a session pod: a message that it skips, on a
		// subject that names a task. The logger has the subject's id.
		"subjectLog",
	}

	// Lines that are written directly on a logger of the pod (the profile
	// worker's w.cfg.Logger, a pod-level proxy's p.log), as "function:
	// message". A line of a task is on the task's logger; a line here has
	// no task key.
	wantWorkerLines := []string{
		// The readiness listener is the pod's.
		"serveReadiness: readiness listener stopped",
	}

	// Functions that make a task logger with no key of the envelope.
	wantBareTaskLoggers := []string{
		// Before the fetch of the envelope; its keys join after the fetch.
		"Run",
		// A declined offer: no envelope that the worker read.
		"loop",
		// A message that the task watcher skips: it holds no envelope that
		// it can trust. One caller adds the keys of an envelope that parsed.
		"subjectLog",
	}

	gotLines, gotLoggers, gotTaskLoggers, gotWorkerLines := map[string]bool{}, map[string]bool{}, map[string]bool{}, map[string]bool{}
	gotBareTaskLoggers, withEnvelope := map[string]bool{}, map[*ast.CallExpr]bool{}
	eachAdapterNode(t, func(fset *token.FileSet, _ map[string]string, fn string, n ast.Node) {
		// A key list with the task key, also one that is built before its
		// call: a line that takes it has the key a second time, and the
		// lists below do not see it.
		if _, named := taskKeyInList(nil, n); named {
			t.Errorf("%s: a key list in %s has the task key", fset.Position(n.Pos()), fn)
		}
		call, ok := n.(*ast.CallExpr)
		if !ok {
			return
		}
		if name, ok := call.Fun.(*ast.Ident); ok && name.Name == "withTaskKey" {
			gotTaskLoggers[fn] = true
			if !withEnvelope[call] {
				gotBareTaskLoggers[fn] = true
			}
		}
		// ast.Inspect visits a call before its arguments: the withTaskKey
		// call inside withEnvelopeKeys(withTaskKey(...), origin) is marked
		// before it is read.
		if name, ok := call.Fun.(*ast.Ident); ok && name.Name == "withEnvelopeKeys" && len(call.Args) > 0 {
			if inner, ok := call.Args[0].(*ast.CallExpr); ok {
				withEnvelope[inner] = true
			}
		}
		// A key list (a slice) with the task key: a line that takes it has
		// the key a second time, and the lists below do not see it.
		for _, arg := range call.Args {
			if list, ok := arg.(*ast.CompositeLit); ok && slices.ContainsFunc(list.Elts, func(e ast.Expr) bool { return libKey(e, "LogKeyTask") }) {
				t.Errorf("%s: a call in %s passes the task key in a list", fset.Position(call.Pos()), fn)
			}
		}
		if msg, ok := onWorkersLogger(call); ok {
			gotWorkerLines[fn+": "+msg] = true
		}
		if !slices.ContainsFunc(call.Args, func(arg ast.Expr) bool { return libKey(arg, "LogKeyTask") }) {
			return
		}
		if sel, ok := call.Fun.(*ast.SelectorExpr); ok && sel.Sel.Name == "With" {
			gotLoggers[fn] = true
			return
		}
		lit, ok := call.Args[0].(*ast.BasicLit)
		if !ok || lit.Kind != token.STRING {
			t.Errorf("%s: a call in %s passes the task key and its message is no literal", fset.Position(call.Pos()), fn)
			return
		}
		msg, _ := strconv.Unquote(lit.Value)
		gotLines[msg] = true
	})
	for _, list := range []struct {
		what      string
		got, want []string
	}{
		{"lines that pass the task key themselves", slices.Sorted(maps.Keys(gotLines)), slices.Sorted(slices.Values(wantLines))},
		{"functions that make a logger with the task key", slices.Sorted(maps.Keys(gotLoggers)), slices.Sorted(slices.Values(wantLoggers))},
		{"functions that make the logger of a task", slices.Sorted(maps.Keys(gotTaskLoggers)), slices.Sorted(slices.Values(wantTaskLoggers))},
		{"lines written directly on a logger of the pod", slices.Sorted(maps.Keys(gotWorkerLines)), slices.Sorted(slices.Values(wantWorkerLines))},
		{"functions that make a task logger with no envelope keys", slices.Sorted(maps.Keys(gotBareTaskLoggers)), slices.Sorted(slices.Values(wantBareTaskLoggers))},
	} {
		if !slices.Equal(list.got, list.want) {
			t.Errorf("%s:\n got %q\nwant %q", list.what, list.got, list.want)
		}
	}
}

// The key list check sees the task key in each form of a list: a slice
// literal of any, also one that is built before its call or that goes to a
// function that is no logger method, and the items of an append call. It
// does not take another use of the word for a key.
func TestTheKeyListCheckSeesAListThatIsBuiltBeforeItsCall(t *testing.T) {
	consts := map[string]string{"ownKey": "task"}
	for _, tc := range []struct {
		name, body     string
		literal, named bool
	}{
		{"a list for a function that is no logger method, with the literal", `taskguard.Guard(a.log, "x", []any{"task", id}, func() {})`, true, false},
		{"a list for a function that is no logger method, with the lib key", `taskguard.Guard(a.log, "x", []any{lib.LogKeyTask, id}, func() {})`, false, true},
		{"a list in a variable, with the lib key", "attrs := []any{lib.LogKeyTask, id}\na.log.Info(\"msg\", attrs...)", false, true},
		{"a list in a variable, with the old key", "attrs := []any{\"taskId\", id}\na.log.Info(\"msg\", attrs...)", true, false},
		{"a list of interface{}", `attrs := []interface{}{"task", id}`, true, false},
		{"a list with a constant of the package", `attrs := []any{ownKey, id}`, true, false},
		{"append with the literal", `attrs = append(attrs, "task", id)`, true, false},
		{"append with the lib key", `attrs = append(attrs, "call", call, lib.LogKeyTask, id)`, false, true},
		{"the name of a guarded step", `taskguard.Guard(a.log, "task", nil, func() {})`, false, false},
		{"a text that starts with the word", `fields = append(fields, "task "+id)`, false, false},
		{"a list with other keys", `attrs := []any{"tool", tool, "call", id}`, false, false},
		{"a map", `m := map[string]any{"task": id}`, false, false},
		{"a list of strings", `names := []string{"task", "entry"}`, false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			file, err := parser.ParseFile(token.NewFileSet(), "case.go", "package p\nfunc f() {\n"+tc.body+"\n}\n", 0)
			if err != nil {
				t.Fatal(err)
			}
			var literal, named bool
			ast.Inspect(file, func(n ast.Node) bool {
				if n != nil {
					l, m := taskKeyInList(consts, n)
					literal, named = literal || l, named || m
				}
				return true
			})
			if literal != tc.literal || named != tc.named {
				t.Errorf("the check gave literal %v and named %v, want %v and %v", literal, named, tc.literal, tc.named)
			}
		})
	}
}

// No envelope adds no key: the logger keeps its task id, and the call does
// not stop the worker.
func TestWithEnvelopeKeysTakesNoEnvelope(t *testing.T) {
	var out strings.Builder
	log := withEnvelopeKeys(withTaskKey(slog.New(slog.NewJSONHandler(&out, nil)), "task-x"), nil)
	log.Info("a line")
	keys := lineKeys(t, strings.TrimSpace(out.String()))
	if keys[lib.LogKeyTask] != "task-x" {
		t.Errorf("the line's task is %v, want task-x: %s", keys[lib.LogKeyTask], out.String())
	}
	if _, has := keys[lib.LogKeyCorrelationID]; has {
		t.Errorf("a logger with no envelope has a correlationId: %s", out.String())
	}
}

// A request that the kube-proxy loopback admitted under a task writes its
// two failure lines on that task's logger: the pod's token that can't be
// read (a local 503), and the request to kube-proxy that failed (a 502).
// Each line has the task id one time, and the loopback's own logger has
// neither line.
func TestTheFailureLinesOfATasksKubeProxyRequestAreOnTheTasksLogger(t *testing.T) {
	const (
		task       = "task-a"
		noToken    = "kube-proxy loopback: the pod's token can't be read"
		noUpstream = "kube-proxy loopback: the request to kube-proxy failed"
	)
	f := startKubeLoopback(t)
	var taskLog syncBuffer
	_, end := f.p.BeginTask(withTaskKey(slog.New(slog.NewJSONHandler(&taskLog, nil)), task), task, clusterCredential("alpha"))
	defer end()

	if err := os.Remove(f.tokenFile); err != nil {
		t.Fatal(err)
	}
	if status, _, _ := f.get(t, kubeTestEchoPath); status != http.StatusServiceUnavailable {
		t.Fatalf("status %d with no token file, want 503", status)
	}
	if err := os.WriteFile(f.tokenFile, []byte("pod-token-1\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	// kube-proxy is gone: the request has nowhere to go.
	f.up.srv.Close()
	if status, _, _ := f.get(t, kubeTestEchoPath); status != http.StatusBadGateway {
		t.Fatalf("status %d with no upstream, want 502", status)
	}

	var got []string
	for _, line := range jsonLogLines(taskLog.String()) {
		keys := lineKeys(t, line)
		msg, _ := keys["msg"].(string)
		got = append(got, msg)
		if keys[lib.LogKeyTask] != task {
			t.Errorf("%q: task = %v, want %s: %s", msg, keys[lib.LogKeyTask], task, line)
		}
	}
	if !slices.Equal(got, []string{noToken, noUpstream}) {
		t.Errorf("the task's logger has the lines %q, want the token line and the upstream line:\n%s", got, taskLog.String())
	}
	for _, msg := range []string{noToken, noUpstream} {
		if own := f.logs.String(); strings.Contains(own, msg) {
			t.Errorf("the loopback's own logger has the line %q:\n%s", msg, own)
		}
	}
}

// The HTTP library writes a line of its own when the read of an answer of
// kube-proxy fails in the middle. The request was admitted under a task, so
// that line is on the task's logger too, with its task, and the loopback's
// own logger does not have it.
func TestTheLibrarysLineOfATasksKubeProxyRequestIsOnTheTasksLogger(t *testing.T) {
	const task = "task-watch"
	f := startKubeLoopback(t)
	var taskLog syncBuffer
	_, end := f.p.BeginTask(withTaskKey(slog.New(slog.NewJSONHandler(&taskLog, nil)), task), task, clusterCredential("alpha"))
	defer end()
	resp, err := f.client.Get(f.p.URL + kubeTestWatchPath)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	await(t, f.up.started, "the watch at kube-proxy")
	// kube-proxy breaks the stream in the middle of the answer.
	f.up.srv.CloseClientConnections()
	_, _ = io.ReadAll(resp.Body)
	line := proxyLibraryLine(t, &taskLog, proxyLibraryReadErrorMark)
	if line[lib.LogKeyTask] != task {
		t.Errorf("the library's line has the task %v, want %s: %v", line[lib.LogKeyTask], task, line)
	}
	if own := f.logs.String(); strings.Contains(own, proxyLibraryReadErrorMark) {
		t.Errorf("the loopback's own logger has the library's line of a task's request:\n%s", own)
	}
}

// A caller that gives BeginTask no logger gets the loopback's own: the
// loopback's line about the task is written, and the call does not stop the
// worker.
func TestBeginTaskWithNoLoggerWritesOnTheLoopbacksOwn(t *testing.T) {
	f := startKubeLoopback(t)
	var out strings.Builder
	f.p.log = slog.New(slog.NewJSONHandler(&out, nil))
	_, end := f.p.BeginTask(nil, "task-x", "not a credential")
	defer end()
	if !strings.Contains(out.String(), "the task's cluster credential isn't shaped like one") {
		t.Errorf("the loopback's own logger has no line for the misshapen credential: %q", out.String())
	}
}
