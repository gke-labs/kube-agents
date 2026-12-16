package dispatch

import (
	"context"
	"encoding/json"
	"go/ast"
	"go/parser"
	"go/token"
	"log/slog"
	"maps"
	"os"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// stopStreamFailedMsg is the line of a failed read of the stop stream
// (stopStreamFailed), written one time for each connection slot until a
// read on that slot passes.
const stopStreamFailedMsg = "cannot read the stop stream; queued tasks are taken as not stopped, and a stop is honoured only if heard live"

// taskLines runs one task for profile tse at tier on a keyed dispatcher with
// a worker that accepts, from a submission that claims trigger ("" for
// none), and returns the dispatcher's log, one JSON line each.
func taskLines(t *testing.T, tier, trigger string) []string {
	t.Helper()
	b := newBus(t, "tse-1")
	tiers := []string{"read", "unattended"}
	b.ensure("tse", 2, 0, tiers...)
	// The worker sends no plain renewal, only its final one: a plain renewal
	// that lands after the final one is a line of renewOrphan, which carries
	// no correlationId, and when it lands is the clock's choice.
	w := b.worker("tse", tier, "tse-1", answerAccept, 200*time.Millisecond)
	w.noRenew = true
	ti := oneProfile("tse", 2)
	ti.update(func(c *lib.DispatchConfig) { c.Profiles[0] = testProfile("tse", 2, tiers...) })
	ti.pool.Set("tse", tier, "tse-1")
	ti.pool.SetUID("tse", tier, "tse-1", "uid-tse-1")
	kp, _ := signingKey(t)
	logs := &syncBuffer{}
	b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) {
		d.log = slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug}))
	})
	env := submissionEnv(t, "tse", "task-1", "cap-ok", nil)
	if trigger != "" {
		env = triggeredEnv(t, "tse", "task-1", "cap-ok", trigger, nil)
	}
	if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("tse", tier, lib.SubmitKindTop, "task-1"), env); err != nil {
		t.Fatal(err)
	}
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	// The line of the task's end comes after its terminal.
	waitFor(t, 10*time.Second, "the task's end line", func() bool {
		return strings.Contains(logs.String(), `"msg":"task finished"`)
	})
	return strings.Split(strings.TrimSpace(logs.String()), "\n")
}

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

// Each line that the dispatcher writes in a task's submission carries the
// task id, the correlationId, the profile, the tier and the kind, each one
// time; a task that a trigger started also carries the trigger's name and
// origin from its admission on; the mint line carries the credential's jti.
// The test bus has no stop stream, and the first read of it is the read of
// the task's admission: the line of that failed read is on the submission's
// logger too, before the trigger's keys join.
func TestEachLineOfATaskCarriesTheTaskKeysOneTime(t *testing.T) {
	for _, tc := range []struct {
		name, tier, trigger string
	}{
		{"a task with no trigger", "read", ""},
		{"a task that a trigger started", "unattended", scheduleTriggerJSON},
	} {
		t.Run(tc.name, func(t *testing.T) {
			want := map[string]any{
				lib.LogKeyTask: "task-1", lib.LogKeyCorrelationID: "corr-task-1",
				lib.LogKeyProfile: "tse", lib.LogKeyTier: tc.tier, logKeyKind: lib.SubmitKindTop,
			}
			seen := map[string]bool{}
			for _, line := range taskLines(t, tc.tier, tc.trigger) {
				keys := lineKeys(t, line)
				// A line of the submission is on the logger of handle, the
				// one logger with the kind. A line for the task outside a
				// submission (a late accept or renewal: the closed list of
				// the source test) has no correlationId, and whether the
				// run writes one is the clock's choice.
				if _, ofSubmission := keys[logKeyKind]; !ofSubmission {
					continue
				}
				msg, _ := keys["msg"].(string)
				seen[msg] = true
				for key, value := range want {
					if keys[key] != value {
						t.Errorf("%q: %s = %v, want %v", msg, key, keys[key], value)
					}
				}
				name, origin := keys[lib.LogKeyTrigger], keys[lib.LogKeyTriggerOrigin]
				switch {
				case msg == stopStreamFailedMsg:
					// Written inside admission, before the trigger is read.
				case tc.trigger == "" && (name != nil || origin != nil):
					t.Errorf("%q: trigger keys %v, %v on a task with no trigger", msg, name, origin)
				case tc.trigger != "" && (name != scheduleTrigger.Name || origin != scheduleTrigger.Origin):
					t.Errorf("%q: trigger %v, origin %v; want %q, %q", msg, name, origin, scheduleTrigger.Name, scheduleTrigger.Origin)
				}
				if msg == "task credential minted" {
					if jti, _ := keys[lib.LogKeyJTI].(string); jti == "" {
						t.Errorf("the mint line has no %s: %s", lib.LogKeyJTI, line)
					}
				}
			}
			for _, msg := range []string{stopStreamFailedMsg, "task credential minted", "task confirmed to a worker", "task finished"} {
				if !seen[msg] {
					t.Errorf("no line %q with the task keys in the run's log", msg)
				}
			}
		})
	}
}

// The dispatcher reads the stop stream again for each task that it holds
// (recheckStops). That read is for one task: its line carries the task id,
// the profile and the tier of the holding, each one time, and the
// correlationId that the holding keeps. A holding with no correlationId (a
// new one, before handle writes it) gives a line with none. The line has no
// kind: it is not on the logger of the submission.
func TestTheStopRecheckOfAHeldTaskCarriesItsTaskKeys(t *testing.T) {
	b := newBus(t, "tse-1")
	b.ensure("tse", 2, 0, "read")
	// The worker holds the task until the test lets it go.
	release := make(chan struct{})
	w := b.worker("tse", "read", "tse-1", answerAccept, 0)
	w.run = func(ctx context.Context, _ lib.DispatchMessage) {
		select {
		case <-release:
		case <-ctx.Done():
		}
	}
	ti := oneProfile("tse", 2)
	ti.update(func(c *lib.DispatchConfig) { c.Profiles[0] = testProfile("tse", 2, "read") })
	ti.pool.Set("tse", "read", "tse-1")
	ti.pool.SetUID("tse", "read", "tse-1", "uid-tse-1")
	kp, _ := signingKey(t)
	logs := &syncBuffer{}
	d, _, _ := b.runKeyedWith(ti, kp, 0, &fakeVerifier{}, func(d *Dispatcher) {
		d.log = slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug}))
		// No recheck of the dispatcher's own loop in the time of the test:
		// the two lines below are of the two rechecks that the test makes.
		d.cfg.RefreshInterval = time.Hour
	})
	if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("tse", "read", lib.SubmitKindTop, "task-1"), submissionEnv(t, "tse", "task-1", "cap-ok", nil)); err != nil {
		t.Fatal(err)
	}
	waitFor(t, 10*time.Second, "the confirm line", func() bool {
		return strings.Contains(logs.String(), `"msg":"task confirmed to a worker"`)
	})
	// The bus has no stop stream, so the read of the task's admission failed
	// and wrote its line. recheck forgets that failure, so the next failed
	// read writes the line again, and reads for the task that the
	// dispatcher now holds.
	recheck := func() {
		d.mu.Lock()
		d.stopStreamErr, d.stopReadRetry = nil, nil
		d.mu.Unlock()
		d.recheckStops(b.ctx)
	}
	recheck()
	// A holding with no correlationId, as a new one between its insert in
	// reserve and the write in handle.
	d.mu.Lock()
	for _, h := range d.active {
		h.correlation = ""
	}
	d.mu.Unlock()
	recheck()
	close(release)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}

	// correlations is the correlationId of each line of a recheck, nil for
	// a line with none.
	var correlations []any
	for _, line := range strings.Split(strings.TrimSpace(logs.String()), "\n") {
		keys := lineKeys(t, line)
		// The line of the admission's read is on the submission's logger, the
		// one logger with the kind.
		if _, ofSubmission := keys[logKeyKind]; keys["msg"] != stopStreamFailedMsg || ofSubmission {
			continue
		}
		correlations = append(correlations, keys[lib.LogKeyCorrelationID])
		for key, want := range map[string]any{lib.LogKeyTask: "task-1", lib.LogKeyProfile: "tse", lib.LogKeyTier: "read"} {
			if keys[key] != want {
				t.Errorf("the line of the recheck has %s = %v, want %v: %s", key, keys[key], want, line)
			}
		}
	}
	if want := []any{"corr-task-1", nil}; !slices.Equal(correlations, want) {
		t.Errorf("the lines of the two rechecks have the correlationIds %v, want %v:\n%s", correlations, want, logs.String())
	}
}

// A dispatcher that starts while a task runs adopts the task from its lease
// record (adopt). The holding gets the correlationId of the submission that
// came back, so the line of a stop recheck of the adopted task carries it.
func TestTheStopRecheckOfAnAdoptedTaskCarriesItsCorrelationID(t *testing.T) {
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	// The worker holds the task until the test lets it go.
	release := make(chan struct{})
	w := b.worker("tse", "read", "tse-0", answerAccept, 0)
	w.run = func(ctx context.Context, _ lib.DispatchMessage) {
		select {
		case <-release:
		case <-ctx.Done():
		}
	}
	ti := oneProfile("tse", 2, "tse-0")
	_, stop1 := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	waitFor(t, 10*time.Second, "the lease record", func() bool { return len(b.leases()) == 1 })
	stop1()

	logs := &syncBuffer{}
	d, _ := b.runDispatcherOpt(testConfig(), ti, &fakeVerifier{}, func(d *Dispatcher) {
		d.log = slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug}))
		// No recheck of the dispatcher's own loop in the time of the test.
		d.cfg.RefreshInterval = time.Hour
	})
	// The bus has no stop stream, so each read fails. adopt writes its line
	// and then reads the stop stream for the task; that read records its
	// failure and then writes the line of the failure, on the submission's
	// logger. The test waits for that line, so no read of the adoption is
	// still open when the recheck starts.
	waitFor(t, 10*time.Second, "the failed stop read of the adoption", func() bool {
		return strings.Contains(logs.String(), `"msg":"re-adopted a started task"`) &&
			strings.Contains(logs.String(), `"msg":"`+stopStreamFailedMsg+`"`)
	})
	// The recheck forgets that failure, so its own read writes the line.
	d.mu.Lock()
	d.stopStreamErr, d.stopReadRetry = nil, nil
	d.mu.Unlock()
	d.recheckStops(b.ctx)
	close(release)
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}

	var rechecks int
	for _, line := range strings.Split(strings.TrimSpace(logs.String()), "\n") {
		keys := lineKeys(t, line)
		// The line of the adoption's read is on the submission's logger, the
		// one logger with the kind.
		if _, ofSubmission := keys[logKeyKind]; keys["msg"] != stopStreamFailedMsg || ofSubmission {
			continue
		}
		rechecks++
		for key, want := range map[string]any{lib.LogKeyTask: "task-1", lib.LogKeyProfile: "tse", lib.LogKeyTier: "read", lib.LogKeyCorrelationID: "corr-task-1"} {
			if keys[key] != want {
				t.Errorf("the line of the recheck has %s = %v, want %v: %s", key, keys[key], want, line)
			}
		}
	}
	if rechecks != 1 {
		t.Errorf("%d lines of the recheck, want 1:\n%s", rechecks, logs.String())
	}
}

// logCall is one call of a log method in the package's source: a line
// (Info, Warn, Error, Debug) or a logger made with With.
type logCall struct {
	fn     string // the function the call is in
	method string
	onLog  bool   // the receiver is a variable named log: a logger handed down, not d.log
	msg    string // a line's message, "" when it is not a string literal
	keys   []string
	pos    string
}

// has reports whether the call passes key.
func (c logCall) has(key string) bool { return slices.Contains(c.keys, key) }

// logCalls reads the package's non-test source and returns its log calls. A
// key is named as the source names it: lib.LogKeyTask, logKeyKind, or a
// string literal with its quotes.
func logCalls(t *testing.T) []logCall {
	t.Helper()
	entries, err := os.ReadDir(".")
	if err != nil {
		t.Fatal(err)
	}
	keyName := func(arg ast.Expr) string {
		switch k := arg.(type) {
		case *ast.BasicLit:
			return k.Value
		case *ast.Ident:
			return k.Name
		case *ast.SelectorExpr:
			if pkg, ok := k.X.(*ast.Ident); ok {
				return pkg.Name + "." + k.Sel.Name
			}
		}
		return ""
	}
	fset := token.NewFileSet()
	var calls []logCall
	for _, entry := range entries {
		name := entry.Name()
		if !strings.HasSuffix(name, ".go") || strings.HasSuffix(name, "_test.go") {
			continue
		}
		file, err := parser.ParseFile(fset, name, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		for _, decl := range file.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if !ok {
				continue
			}
			ast.Inspect(fn, func(n ast.Node) bool {
				call, ok := n.(*ast.CallExpr)
				if !ok {
					return true
				}
				sel, ok := call.Fun.(*ast.SelectorExpr)
				if !ok {
					return true
				}
				c := logCall{fn: fn.Name.Name, method: sel.Sel.Name, pos: fset.Position(call.Pos()).String()}
				firstKey := 0
				switch c.method {
				case "Info", "Warn", "Error", "Debug":
					if len(call.Args) == 0 {
						return true
					}
					if lit, ok := call.Args[0].(*ast.BasicLit); ok && lit.Kind == token.STRING {
						c.msg, _ = strconv.Unquote(lit.Value)
					}
					firstKey = 1
				case "With":
				default:
					return true
				}
				if recv, ok := sel.X.(*ast.Ident); ok && recv.Name == "log" {
					c.onLog = true
				}
				for i := firstKey; i < len(call.Args); i += 2 {
					c.keys = append(c.keys, keyName(call.Args[i]))
				}
				calls = append(calls, c)
				return true
			})
		}
	}
	return calls
}

// The task keys reach a line from a logger, one time, and under one name:
//
//   - no log call names the task id or the correlationId by a string
//     literal, so the lists below see each one;
//   - a line on a logger handed down (the task's, which handle makes,
//     renewOrphan's or recheckStops's) passes no task key itself: the logger
//     has it, and the JSON handler would write it a second time;
//   - the lines of a task that can carry no correlationId are a closed list:
//     the lines written outside a submission, where the dispatcher has a
//     subject, a payload, a lease key or a holding, and no envelope. Each
//     carries the task id, the profile and the tier. A new line of a task
//     belongs on the logger that handle makes; a line that cannot is added
//     here with its reason.
func TestTheTaskKeysOfALineComeFromItsLoggerOrAClosedList(t *testing.T) {
	const task, profile, tier, correlation = "lib.LogKeyTask", "lib.LogKeyProfile", "lib.LogKeyTier", "lib.LogKeyCorrelationID"
	// The keys of the task's logger, by constant and by the literal a line
	// could pass in its place.
	ofTheLogger := []string{task, profile, tier, correlation, "lib.LogKeyTrigger", "lib.LogKeyTriggerOrigin", "logKeyKind",
		`"profile"`, `"tier"`, `"kind"`, `"trigger"`, `"triggerOrigin"`}
	// Lines that pass the task key themselves, as "function: message".
	wantLines := []string{
		// An accept that no offer waits on; the subject and the payload.
		"onAccept: abandoning an accept no live offer waits on",
		// A renewal for a task held on another pod; the subject and the payload.
		"onRenewal: ignored a renewal for a task not confirmed to this pod",
		// A lease record of a task nothing holds; the lease key.
		"sweep: lease sweep: record moved meanwhile",
		"sweep: lease sweep: tombstone moved meanwhile",
		"sweep: swept a lease record nothing holds",
		"sweep: swept a tombstone past the submit stream's retention",
	}
	// Functions that make a logger with the task key and no correlationId.
	wantLoggers := []string{
		// A read of the stop stream for a task that this process holds. The
		// logger gets the correlationId that the holding keeps; a new
		// holding has none until handle writes it.
		"recheckStops",
		// A renewal for a task that this process does not hold; the subject and the payload.
		"renewOrphan",
	}

	gotLines, gotLoggers := map[string]bool{}, map[string]bool{}
	for _, c := range logCalls(t) {
		for _, literal := range []string{`"task"`, `"taskId"`, `"correlationId"`} {
			if c.has(literal) {
				t.Errorf("%s: %s passes the key %s as a string literal; use the constant of lib", c.pos, c.method, literal)
			}
		}
		if c.method != "With" && c.onLog {
			for _, key := range ofTheLogger {
				if c.has(key) {
					t.Errorf("%s: the line %q passes %s on a logger handed down, which has the key", c.pos, c.msg, key)
				}
			}
		}
		if !c.has(task) || c.has(correlation) {
			continue
		}
		if !c.has(profile) || !c.has(tier) {
			t.Errorf("%s: %s passes the task id with no correlationId, and not the profile and the tier beside it", c.pos, c.method)
		}
		switch {
		case c.method == "With":
			gotLoggers[c.fn] = true
		case c.msg == "":
			t.Errorf("%s: a line that passes the task id has a message that is not a string literal; the closed list cannot name it", c.pos)
		default:
			gotLines[c.fn+": "+c.msg] = true
		}
	}
	if got := slices.Sorted(maps.Keys(gotLines)); !slices.Equal(got, wantLines) {
		t.Errorf("lines that pass the task key with no correlationId:\n got %q\nwant %q", got, wantLines)
	}
	if got := slices.Sorted(maps.Keys(gotLoggers)); !slices.Equal(got, wantLoggers) {
		t.Errorf("functions that make a task logger with no correlationId: got %q, want %q", got, wantLoggers)
	}
}
