package lib

import (
	"bytes"
	"encoding/json"
	"go/ast"
	"go/parser"
	"go/token"
	"io"
	"log/slog"
	"os"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
)

// The nine log lines of the client that have the id of a task in hand pass
// it through taskAttr, and the one of them that holds an envelope of its own
// process also passes the correlation id, through correlationAttr
// (docs/designs/profile-pod-telemetry.md, "The task keys"). The two
// functions write no key on a client with the logger of a task
// (WithTaskLogger). One of the nine lines that loses a key, that passes the
// correlation id of a stored or a delivered envelope, or that passes one of
// the two keys itself and not through the two functions, fails the test. The
// test reads which keys a line passes and not their values. It holds these
// lines by name and keeps no list of the other lines of the client.
func TestTheTaskLinesOfTheClientPassTheirKeys(t *testing.T) {
	// The task id and the correlation id: the envelope is this process's own.
	wantBoth := []string{
		"client.go: a2a publish disagrees with its subject (advisory)",
	}
	// The task id and no correlationId.
	wantTaskOnly := []string{
		// tasksGet and its screen get the task id from the caller. The
		// correlation id of a stored envelope is its writer's word.
		"fold.go: a2a events after final dropped from fold",
		"fold.go: a2a task replayed without its submitted event",
		"fold.go: a2a five-token supervisor message on a profile task, stored after the cutoff, left out of the fold",
		// replay gets the task id from the caller, and reads stored envelopes.
		"fold.go: a2a replay skipping unparseable event",
		"fold.go: a2a replay skipping envelope that disagrees with its subject",
		"fold.go: a2a replay folding envelope whose writer disagrees with its subject (advisory)",
		// A stored or delivered envelope that agrees with its subject on the
		// task id (the advisory check is on the writer alone).
		"fold.go: a2a newest-message read returning envelope whose writer disagrees with its subject (advisory)",
		"client.go: a2a envelope disagrees with its subject (advisory)",
	}

	entries, err := os.ReadDir(".")
	if err != nil {
		t.Fatal(err)
	}
	// called reports whether expr is a call of the method name.
	called := func(expr ast.Expr, name string) bool {
		call, ok := expr.(*ast.CallExpr)
		if !ok {
			return false
		}
		sel, ok := call.Fun.(*ast.SelectorExpr)
		return ok && sel.Sel.Name == name
	}
	// keyName reports whether n names one of the two keys: the constant or
	// its text.
	keyName := func(n ast.Node) bool {
		switch n := n.(type) {
		case *ast.Ident:
			return n.Name == "LogKeyTask" || n.Name == "LogKeyCorrelationID"
		case *ast.BasicLit:
			text, _ := strconv.Unquote(n.Value)
			return n.Kind == token.STRING && (text == LogKeyTask || text == LogKeyCorrelationID)
		}
		return false
	}
	// lineKeys is the keys that one line of the client passes: through the
	// two functions, and bare, in an argument that is no call of them.
	type lineKeys struct{ task, correlation, bare bool }
	// got is each line of the client with a literal message, by its name,
	// "<file>: <message>".
	got := map[string][]lineKeys{}
	fset := token.NewFileSet()
	for _, entry := range entries {
		name := entry.Name()
		if entry.IsDir() || !strings.HasSuffix(name, ".go") || strings.HasSuffix(name, "_test.go") {
			continue
		}
		file, err := parser.ParseFile(fset, name, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		ast.Inspect(file, func(n ast.Node) bool {
			call, ok := n.(*ast.CallExpr)
			if !ok {
				return true
			}
			sel, ok := call.Fun.(*ast.SelectorExpr)
			if !ok || !slices.Contains([]string{"Info", "Warn", "Error", "Debug"}, sel.Sel.Name) {
				return true
			}
			// A line of the client: the receiver is its logger, c.log or s.c.log.
			if recv, ok := sel.X.(*ast.SelectorExpr); !ok || recv.Sel.Name != "log" {
				return true
			}
			lit, ok := call.Args[0].(*ast.BasicLit)
			if !ok || lit.Kind != token.STRING {
				return true
			}
			msg, _ := strconv.Unquote(lit.Value)
			var keys lineKeys
			for _, arg := range call.Args[1:] {
				switch {
				case called(arg, "taskAttr"):
					keys.task = true
				case called(arg, "correlationAttr"):
					keys.correlation = true
				default:
					ast.Inspect(arg, func(n ast.Node) bool {
						keys.bare = keys.bare || keyName(n)
						return true
					})
				}
			}
			got[name+": "+msg] = append(got[name+": "+msg], keys)
			return true
		})
	}
	for _, line := range wantBoth {
		if keys := got[line]; len(keys) != 1 || !keys[0].task || !keys[0].correlation || keys[0].bare {
			t.Errorf("%q: %+v, want one line that passes taskAttr and correlationAttr, and no bare key", line, keys)
		}
	}
	for _, line := range wantTaskOnly {
		if keys := got[line]; len(keys) != 1 || !keys[0].task || keys[0].correlation || keys[0].bare {
			t.Errorf("%q: %+v, want one line that passes taskAttr, no correlationAttr and no bare key", line, keys)
		}
	}
}

// lockedLog is a log sink that the client's goroutines and the test share.
type lockedLog struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (l *lockedLog) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.Write(p)
}

// linesOf returns the JSON log lines with the message msg, each as its keys.
// It fails the test when a line holds a key two times: encoding/json keeps
// the last one, so the line is read token by token.
func (l *lockedLog) linesOf(t *testing.T, msg string) []map[string]any {
	t.Helper()
	l.mu.Lock()
	text := l.buf.String()
	l.mu.Unlock()
	var out []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(text), "\n") {
		if line == "" {
			continue
		}
		keys := map[string]any{}
		dec := json.NewDecoder(strings.NewReader(line))
		if _, err := dec.Token(); err != nil {
			t.Fatalf("log line %q: %v", line, err)
		}
		for dec.More() {
			key, err := dec.Token()
			if err != nil {
				t.Fatalf("log line %q: %v", line, err)
			}
			var value any
			if err := dec.Decode(&value); err != nil {
				t.Fatalf("log line %q: %v", line, err)
			}
			if _, twice := keys[key.(string)]; twice {
				t.Errorf("log line %q holds the key %q two times", line, key)
			}
			keys[key.(string)] = value
		}
		if keys["msg"] == msg {
			out = append(out, keys)
		}
	}
	return out
}

// A line of the client for a task carries the task id one time: from the
// line itself on a logger with no task key, and from the logger alone on the
// logger of a task (WithTaskLogger). The publish line carries the
// correlation id of the envelope that the client's process made; a line of
// the replay of stored envelopes carries none.
func TestTheClientsLinesForATaskCarryTheTaskIDOneTime(t *testing.T) {
	t.Parallel()
	const (
		taskID     = "task-client-keys"
		published  = "a2a publish disagrees with its subject (advisory)"
		folded     = "a2a replay folding envelope whose writer disagrees with its subject (advisory)"
		skipped    = "a2a replay skipping envelope that disagrees with its subject"
		ownerOfLog = "the-logger"
	)
	addressee := replayAddressee(taskID)
	events := TaskEventsSubject(addressee, taskID)
	// An envelope with the task's id whose writer disagrees with the events
	// subject: the one disagreement that the client counts and lets through.
	forged := forgedSupervisorTerminal(t, taskID)
	s := startServer(t)
	provisionTasksStream(t, clientURL(s))
	ctx := testCtx(t)
	// The stream holds the task's states and the forged envelope before the
	// cases, so each case also passes alone. A case that publishes the
	// envelope again gets the ack of a duplicate.
	seed := replayFixture(t, clientURL(s), taskID, []TaskState{StateSubmitted, StateWorking})
	if err := seed.Publish(ctx, events, forged); err != nil {
		t.Fatalf("publish: %v", err)
	}

	t.Run("a logger with no task key", func(t *testing.T) {
		logs := &lockedLog{}
		c, err := Connect(ctx, clientURL(s), WithName("plain-logger-keys"),
			WithLogger(slog.New(slog.NewJSONHandler(logs, nil))))
		if err != nil {
			t.Fatal(err)
		}
		defer c.Close()
		if err := c.Publish(ctx, events, forged); err != nil {
			t.Fatalf("publish: %v", err)
		}
		lines := logs.linesOf(t, published)
		if len(lines) != 1 || lines[0][LogKeyTask] != taskID || lines[0][LogKeyCorrelationID] != forged.CorrelationID {
			t.Errorf("%q lines = %v, want one with %s = %s and %s = %s", published, lines, LogKeyTask, taskID, LogKeyCorrelationID, forged.CorrelationID)
		}
		if _, err := c.TasksGet(ctx, addressee, taskID); err != nil {
			t.Fatalf("TasksGet: %v", err)
		}
		lines = logs.linesOf(t, folded)
		if len(lines) != 1 || lines[0][LogKeyTask] != taskID {
			t.Errorf("%q lines = %v, want one with %s = %s", folded, lines, LogKeyTask, taskID)
		} else if correlation, has := lines[0][LogKeyCorrelationID]; has {
			t.Errorf("%q: %s = %v, want none: the envelope is a stored one", folded, LogKeyCorrelationID, correlation)
		}
	})

	t.Run("a strict reader", func(t *testing.T) {
		logs := &lockedLog{}
		strict, err := Connect(ctx, clientURL(s), WithName("strict-keys"),
			WithLogger(slog.New(slog.NewJSONHandler(logs, nil))),
			WithAgreementPolicy(AgreementPolicy{StrictEventsWriter: true}))
		if err != nil {
			t.Fatal(err)
		}
		defer strict.Close()
		if _, err := strict.TasksGet(ctx, addressee, taskID); err != nil {
			t.Fatalf("strict TasksGet: %v", err)
		}
		lines := logs.linesOf(t, skipped)
		if len(lines) != 1 || lines[0][LogKeyTask] != taskID {
			t.Errorf("%q lines = %v, want one with %s = %s", skipped, lines, LogKeyTask, taskID)
		}
	})

	t.Run("the logger of a task", func(t *testing.T) {
		logs := &lockedLog{}
		// The logger carries the task key, as a worker's task connection
		// has it, and a key that only this logger has.
		log := slog.New(slog.NewJSONHandler(logs, nil)).With(LogKeyTask, taskID, "owner", ownerOfLog)
		c, err := Connect(ctx, clientURL(s), WithName("task-logger-keys"), WithTaskLogger(log))
		if err != nil {
			t.Fatal(err)
		}
		defer c.Close()
		if err := c.Publish(ctx, events, forged); err != nil {
			t.Fatalf("publish: %v", err)
		}
		// linesOf fails the test for a key that is on the line two times.
		lines := logs.linesOf(t, published)
		if len(lines) != 1 || lines[0][LogKeyTask] != taskID || lines[0]["owner"] != ownerOfLog {
			t.Errorf("%q lines = %v, want one on the logger of the task with %s = %s", published, lines, LogKeyTask, taskID)
		} else if correlation, has := lines[0][LogKeyCorrelationID]; has {
			t.Errorf("%q: %s = %v, want none: the keys of the line are the logger's", published, LogKeyCorrelationID, correlation)
		}
	})
}

// The last logger option of a client wins: WithLogger after WithTaskLogger
// gives a plain logger, whose lines pass their own keys.
func TestTheLastLoggerOptionOfTheClientWins(t *testing.T) {
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	for _, tc := range []struct {
		name   string
		opts   []ClientOption
		ofTask bool
	}{
		{"WithTaskLogger last", []ClientOption{WithLogger(log), WithTaskLogger(log)}, true},
		{"WithLogger last", []ClientOption{WithTaskLogger(log), WithLogger(log)}, false},
	} {
		var o clientOptions
		for _, opt := range tc.opts {
			opt(&o)
		}
		if o.loggerOfTask != tc.ofTask {
			t.Errorf("%s: the logger of a task = %v, want %v", tc.name, o.loggerOfTask, tc.ofTask)
		}
	}
}
