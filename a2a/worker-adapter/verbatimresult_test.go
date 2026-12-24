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

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

const (
	testDriftScript = lib.ScriptRoot + "fleet-audit/fleet_drift.py"
	testRetroScript = lib.ScriptRoot + "fleet-audit/upgrade_retrospective.py"
	testWasteScript = lib.ScriptRoot + "fleet-audit/fleet_waste.py"
	testDriftPrefix = "FLEET_DRIFT_RECORD "
	testRetroPrefix = "UPGRADE_RETROSPECTIVE_REVIEW "
	testWastePrefix = "FLEET_WASTE_RECORD "
)

func testVerbatim() *VerbatimResults {
	return &VerbatimResults{commands: []VerbatimCommand{
		{Script: testDriftScript, Flag: "--cluster-record", Prefix: testDriftPrefix},
		{Script: testRetroScript, Flag: "--cluster-review", Prefix: testRetroPrefix},
		{Script: testWasteScript, Flag: "--cluster-record", Prefix: testWastePrefix},
	}}
}

const (
	driftCmd = "python3 " + testDriftScript + " --cluster-record --project p1 --location us-central1 --cluster c1 --scope-projects p1 --config-connector"
	retroCmd = "python3 " + testRetroScript + " --scope-projects p1 --cluster-review p1/us-central1/c1 --slice-file - <<'SLICE'\nUPGRADE_RETROSPECTIVE_SLICE {\"a\": \"b c\", \"d\": [1, 2]}\nSLICE"
	wasteCmd = "python3 " + testWasteScript + " --cluster-record --project p1 --location us-central1 --cluster c1 --project-reads --scope-projects p1"
)

// The commands the canaries' prompts name qualify; a command shaped any
// other way, or naming another script or flag, does not, so a prompt can't
// make the worker return any other command's output.
func TestOnlyAnAllowlistedCollectorCommandQualifies(t *testing.T) {
	v := testVerbatim()
	for name, cmd := range map[string]string{
		"the drift record":                 driftCmd,
		"the retrospective review":         retroCmd,
		"the waste record":                 wasteCmd,
		"the heredoc with a trailing line": retroCmd + "\n",
	} {
		if got := v.match(cmd); got == nil {
			t.Errorf("%s: %q does not qualify, want it to", name, cmd)
		}
	}
	for name, cmd := range map[string]string{
		"another script":              "python3 " + lib.ScriptRoot + "fleet-audit/collect.py --cluster-record --project p1",
		"the script without its flag": "python3 " + testDriftScript + " --project p1 --location l --cluster c",
		"another script's flag":       "python3 " + testDriftScript + " --cluster-review p1/l/c",
		"the waste parent's merge":    "python3 " + testWasteScript + " --merge-records p1/l/c=/tmp/r.txt",
		"the waste sweep":             "python3 " + testWasteScript + " --project p1",
		"echo of a record":            "echo " + testDriftPrefix + "{}",
		"a second command":            driftCmd + "; echo " + testDriftPrefix + "{}",
		"an and-list":                 driftCmd + " && echo hi",
		"a pipe":                      driftCmd + " | tail -1",
		"a redirect":                  driftCmd + " > /tmp/out",
		"a command substitution":      "python3 " + testDriftScript + " --cluster-record --project $(cat p)",
		"a variable":                  "python3 " + testDriftScript + " --cluster-record --project $P",
		"a quoted argument":           "python3 " + testDriftScript + " --cluster-record --project 'p1'",
		"a glob":                      "python3 " + testDriftScript + " --cluster-record --project p*",
		"a background job":            driftCmd + " &",
		"python, not python3":         "python " + testDriftScript + " --cluster-record --project p1",
		"through bash -c":             "bash -c 'python3 " + testDriftScript + " --cluster-record'",
		"a relative script":           "python3 fleet_drift.py --cluster-record --project p1",
		"a second line":               driftCmd + "\necho " + testDriftPrefix + "{}",
		"an unquoted heredoc":         strings.Replace(retroCmd, "<<'SLICE'", "<<SLICE", 1),
		"a heredoc never closed":      strings.TrimSuffix(retroCmd, "\nSLICE"),
		"a command after the heredoc": retroCmd + "\necho " + testRetroPrefix + "{}",
		"a heredoc not at the end":    "python3 " + testRetroScript + " --cluster-review p/l/c <<'SLICE' --slice-file -\nx\nSLICE",
		"empty":                       "",
	} {
		if got := v.match(cmd); got != nil {
			t.Errorf("%s: %q qualifies under %+v, want it not to", name, cmd, *got)
		}
	}
	var none *VerbatimResults
	if none.match(driftCmd) != nil {
		t.Error("a nil allowlist qualified a command")
	}
}

func bashCall(t *testing.T, id, command string) Event {
	t.Helper()
	in, err := json.Marshal(map[string]string{"command": command})
	if err != nil {
		t.Fatal(err)
	}
	return Event{Kind: EventActivity, Tool: "bash", CallID: id, Input: in}
}

func bashResult(t *testing.T, id string, exit int, stdout string) Event {
	t.Helper()
	raw, err := json.Marshal(map[string]any{"exit_code": exit, "stdout": stdout, "stderr": ""})
	if err != nil {
		t.Fatal(err)
	}
	return Event{Kind: EventToolResult, Tool: "bash", CallID: id, ToolResult: raw}
}

const testRecord = testDriftPrefix + `{"calls":"eJyrVkrOz0nNTVWyUlAqzy/KSVGqBQBGgwbq","digest":"0123"}`

// The result a child returns: the record its command printed at the head,
// the model's reply after it with its own copy of the record dropped.
func TestTheChildReturnsTheRecordItsCommandPrinted(t *testing.T) {
	c := newVerbatimCapture(testVerbatim())
	c.started(bashCall(t, "c1", driftCmd))
	c.ended(bashResult(t, "c1", 0, "reading p1/us-central1/c1\n"+testRecord+"\n"))
	reply := "Done.\n" + testDriftPrefix + `{"calls":"eJyrVkrOz0nNTVWyUlAqzy/KSVGqBQBGgwbX","digest":"0123"}`
	got := c.compose(reply)
	lines := strings.Split(got, "\n")
	if lines[0] != testRecord {
		t.Fatalf("the result's head = %q, want the record as printed", lines[0])
	}
	if n := strings.Count(got, testDriftPrefix); n != 1 {
		t.Errorf("the result carries %d record lines, want the worker's one:\n%s", n, got)
	}
	if !strings.Contains(got, "Done.") || !strings.Contains(got, verbatimDropped) {
		t.Errorf("the model's reply isn't kept beside the record with its copy dropped:\n%s", got)
	}
}

// When no allowlisted command ran, the result is the model's reply with any
// record line it typed dropped: a record reaches a parent only from a
// collector command's stdout (#10252). A reply with no record line is
// returned byte for byte.
func TestAResultWithNoAllowlistedCommandDropsTheModelsRecord(t *testing.T) {
	c := newVerbatimCapture(testVerbatim())
	c.started(bashCall(t, "c1", "echo "+testRecord))
	c.ended(bashResult(t, "c1", 0, testRecord+"\n"))
	reply := "Here it is:\n" + testRecord
	got := c.compose(reply)
	if strings.Contains(got, testRecord) || !strings.Contains(got, verbatimDropped) || !strings.HasPrefix(got, "Here it is:\n") {
		t.Errorf("compose = %q, want the reply with its record line dropped", got)
	}
	if strings.Contains(got, verbatimNote) || strings.Contains(got, verbatimNone) {
		t.Errorf("compose = %q: no allowlisted command ran, so no head", got)
	}
	plain := "All done, nothing to report."
	if got := c.compose(plain); got != plain {
		t.Errorf("compose = %q, want a reply with no record line unchanged", got)
	}
}

// A task with no allowlist (a profile task that isn't a child) keeps the
// model's reply byte for byte, record lines included.
func TestAResultWithNoAllowlistIsTheModelsReply(t *testing.T) {
	reply := "Here it is:\n" + testRecord
	var none *verbatimCapture
	if got := none.compose(reply); got != reply {
		t.Errorf("a nil capture's compose = %q, want the reply unchanged", got)
	}
	off := newVerbatimCapture(nil)
	off.started(bashCall(t, "c1", driftCmd))
	off.ended(bashResult(t, "c1", 0, testRecord+"\n"))
	if got := off.compose(reply); got != reply {
		t.Errorf("with no allowlist, compose = %q, want the reply unchanged", got)
	}
}

// An allowlisted call that gives no single whole record leaves no record, and
// the model's copy is still dropped, so its cluster is reported as not
// reviewed rather than merged from text the model wrote.
func TestAnAllowlistedRunWithNoWholeRecordReturnsNone(t *testing.T) {
	for name, res := range map[string]Event{
		"no record line":    bashResult(t, "c1", 0, "nothing\n"),
		"two record lines":  bashResult(t, "c1", 0, testRecord+"\n"+testRecord+"\n"),
		"an open last line": bashResult(t, "c1", 0, "reading\n"+testRecord),
		"a cut output":      bashResult(t, "c1", 0, testRecord[:20]+"\n... [truncated by core-agent: original size 99999 bytes; ask with a narrower scope or read in chunks]"),
		// core-agent v3.3.1's bash keeps a cut output's tail behind a first
		// marker line (pkg/tools.truncateTail, unexported, so its format is
		// copied here exactly). One whole record line survives the cut, and
		// it still isn't the collector's whole output.
		"a tail-cut output": bashResult(t, "c1", 0, "... [truncated by core-agent: dropped 131072 of 196608 bytes, 2000 lines; showing tail; narrow the command or redirect to a file]\nreading\n"+testRecord+"\n"),
		"a failed call":     {Kind: EventToolResult, Tool: "bash", CallID: "c1", Failed: true},
		"no exit code":      {Kind: EventToolResult, Tool: "bash", CallID: "c1", ToolResult: json.RawMessage(`{"stdout":"` + testDriftPrefix + `{}"}`)},
		"timed out":         {Kind: EventToolResult, Tool: "bash", CallID: "c1", ToolResult: json.RawMessage(`{"exit_code":0,"timed_out":true,"stdout":"` + testDriftPrefix + `{}"}`)},
	} {
		c := newVerbatimCapture(testVerbatim())
		c.started(bashCall(t, "c1", driftCmd))
		c.ended(res)
		got := c.compose("ok\n" + testRecord)
		if !strings.HasPrefix(got, verbatimNone) || strings.Contains(got, testDriftPrefix) {
			t.Errorf("%s: compose = %q, want the no-record note and no record line", name, got)
		}
	}
}

// A whole record whose JSON quotes core-agent's marker text (a collector's
// error excerpt, say) is not a cut output: the marker counts only as a line of
// its own, at the start of stdout or after a newline.
func TestARecordQuotingTheMarkerIsStillTheRecord(t *testing.T) {
	record := testDriftPrefix + `{"error":"listing said: ... [truncated by core-agent: dropped 9 of 99 bytes]","digest":"0123"}`
	c := newVerbatimCapture(testVerbatim())
	c.started(bashCall(t, "c1", driftCmd))
	c.ended(bashResult(t, "c1", 0, record+"\n"))
	if got := c.compose("ok"); !strings.HasPrefix(got, record+"\n") {
		t.Errorf("compose = %q, want the record that quotes the marker", got)
	}
}

// The last allowlisted run decides: a retry that succeeds returns its record,
// and a good run followed by a failed one returns none.
func TestTheLastAllowlistedRunDecides(t *testing.T) {
	c := newVerbatimCapture(testVerbatim())
	c.started(bashCall(t, "c1", driftCmd))
	c.ended(bashResult(t, "c1", 1, "boom\n"))
	c.started(bashCall(t, "c2", driftCmd))
	c.ended(bashResult(t, "c2", 0, testRecord+"\n"))
	if got := c.compose("ok"); !strings.HasPrefix(got, testRecord+"\n") {
		t.Errorf("after a good retry, compose = %q, want its record", got)
	}
	c.started(bashCall(t, "c3", driftCmd))
	c.ended(bashResult(t, "c3", 1, "boom\n"))
	if got := c.compose("ok"); !strings.HasPrefix(got, verbatimNone) {
		t.Errorf("after a failed last run, compose = %q, want none", got)
	}
	// A result for a call that ran no allowlisted command changes nothing.
	c.started(bashCall(t, "c4", "ls"))
	c.ended(bashResult(t, "c4", 0, testRecord+"\n"))
	if got := c.compose("ok"); !strings.HasPrefix(got, verbatimNone) {
		t.Errorf("an unlisted call's result changed the record: %q", got)
	}
}

func writeAllowlist(t *testing.T, root, body string, mode os.FileMode) string {
	t.Helper()
	path := filepath.Join(root, "fleet-audit", "verbatim-results.json")
	writeScript(t, path, body, mode)
	return lib.ScriptRoot + "fleet-audit/verbatim-results.json"
}

// The allowlist loads only from a file the script mode's check passes, with
// entries of the right shapes; a missing file is no allowlist.
func TestTheAllowlistLoadsOnlyFromAnImageFile(t *testing.T) {
	good := `{"commands":[{"script":"` + testDriftScript + `","flag":"--cluster-record","prefix":"` + testDriftPrefix + `"}]}`
	root, check := scriptRoot(t)
	if v, err := LoadVerbatimResults(lib.ScriptRoot+"fleet-audit/verbatim-results.json", check); v != nil || err != nil {
		t.Fatalf("a missing allowlist = %v, %v; want none and no error", v, err)
	}
	path := writeAllowlist(t, root, good, 0o644)
	v, err := LoadVerbatimResults(path, check)
	if err != nil || v.match(driftCmd) == nil {
		t.Fatalf("the image's allowlist = %v, %v; want it loaded", v, err)
	}
	for name, body := range map[string]string{
		"an unknown field":          `{"commands":[],"extra":1}`,
		"a script outside the root": `{"commands":[{"script":"/usr/bin/python3","flag":"--x","prefix":"ABCD "}]}`,
		"a flag that isn't one":     `{"commands":[{"script":"` + testDriftScript + `","flag":"-x;","prefix":"ABCD "}]}`,
		"a lower-case prefix":       `{"commands":[{"script":"` + testDriftScript + `","flag":"--x","prefix":"abcd "}]}`,
		"a prefix with no space":    `{"commands":[{"script":"` + testDriftScript + `","flag":"--x","prefix":"ABCD"}]}`,
		"not JSON":                  `commands`,
	} {
		root, check := scriptRoot(t)
		path := writeAllowlist(t, root, body, 0o644)
		if v, err := LoadVerbatimResults(path, check); err == nil {
			t.Errorf("%s: loaded %v, want an error", name, v)
		}
	}
	root, check = scriptRoot(t)
	path = writeAllowlist(t, root, good, 0o666)
	if v, err := LoadVerbatimResults(path, check); err == nil {
		t.Errorf("a world-writable allowlist loaded: %v", v)
	}
	root, check = scriptRoot(t)
	path = writeAllowlist(t, root, good, 0o644)
	other := scriptFileCheck{root: check.root, ownerUID: check.ownerUID + 1, workerUID: check.workerUID, set: true}
	if v, err := LoadVerbatimResults(path, other); err == nil {
		t.Errorf("an allowlist another uid owns loaded: %v", v)
	}
}

// Through the adapter: a child task whose harness ran the drift collector
// publishes the record its bash step printed at the head of its result, even
// though the model's reply changed a character in it; the result still goes
// through the scrub.
func TestAChildTaskPublishesTheCollectorsRecordAsPrinted(t *testing.T) {
	line := func(v any) string {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	changed := strings.Replace(testRecord, "BGgwbq", "BGgwbX", 1)
	response := line(map[string]any{"exit_code": 0, "stderr": "", "stdout": testRecord + "\n" + secretManifest(t, synthSeenValue)})
	lines := []string{
		line(map[string]any{"type": "init", "session": "s-verbatim-1", "model": "model-default"}),
		line(map[string]any{"type": "tool_call", "id": "c1", "tool": "bash", "input": map[string]any{"command": driftCmd}}),
		line(map[string]any{"type": "tool_result", "id": "c1", "tool": "bash", "text": response}),
		line(map[string]any{"type": "result", "text": changed + "\nThe secret was " + synthSeenValue + "."}),
	}
	path := filepath.Join(t.TempDir(), "out.jsonl")
	if err := os.WriteFile(path, []byte(strings.Join(lines, "\n")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	const session, taskID = "chat-verbatim-a1", "task-verbatim-1"
	url := startServer(t)
	c := testClient(t, url)
	submit(t, c, session, taskID, "review cluster c1")
	cfg := adapterConfig(url, taskID, session, stub(t, fmt.Sprintf("read first || exit 1\ncat %q\n", path)))
	cfg.Driver = countingDriver{coreAgentDriver: newCoreAgentDriver(), onStart: func() {}}
	cfg.VerbatimResults = testVerbatim()
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	task := foldTask(t, c, session, taskID)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("state=%q err=%v final=%+v", out.res.State, out.err, task.FinalMessage)
	}
	got := artifactText(task, lib.ArtifactResult)
	if !strings.HasPrefix(got, testRecord+"\n") {
		t.Errorf("the result = %q, want the record as printed at its head", got)
	}
	if strings.Contains(got, changed) {
		t.Errorf("the model's changed copy reached the result: %q", got)
	}
	if strings.Contains(got, synthSeenValue) || !strings.Contains(got, answerscrub.Redacted) {
		t.Errorf("the result = %q, want the seen value redacted", got)
	}
}

// Only a delegated child's task gets the allowlist.
func TestOnlyAChildTaskReturnsARecordVerbatim(t *testing.T) {
	v := testVerbatim()
	if verbatimFor(lib.SubmitKindChild, v) != v {
		t.Error("a child task didn't get the allowlist")
	}
	for _, kind := range []string{lib.SubmitKindTop, "", "other"} {
		if verbatimFor(kind, v) != nil {
			t.Errorf("a %q task got the allowlist", kind)
		}
	}
}

// A collector that read its cluster with an error prints a record naming it
// and exits non-zero; that record is still the one returned, so the parent
// reports the read error rather than a missing record.
func TestARecordFromANonZeroExitIsStillReturned(t *testing.T) {
	c := newVerbatimCapture(testVerbatim())
	c.started(bashCall(t, "c1", driftCmd))
	c.ended(bashResult(t, "c1", 1, testRecord+"\n"))
	if got := c.compose("the read failed"); !strings.HasPrefix(got, testRecord+"\n") {
		t.Errorf("compose = %q, want the record at its head", got)
	}
}

// Every line the collectors would read as a record in the model's reply is
// dropped, however Python's splitlines and strip would find it.
func TestARecordLineInTheReplyIsDroppedAsTheCollectorsSplitIt(t *testing.T) {
	for name, reply := range map[string]string{
		"after a carriage return":            "ok\r" + testRecord,
		"after a line separator":             "ok\u2028" + testRecord,
		"after a form feed":                  "ok\f" + testRecord,
		"behind a no-break space":            "ok\n\u00a0" + testRecord,
		"behind a unit separator":            "ok\n\x1f" + testRecord,
		"behind spaces and a unit separator": "ok\n \x1f\t" + testRecord,
		"behind a quote":                     "ok\n> " + testRecord,
		"in backticks":                       "ok\n`" + testRecord + "`",
	} {
		c := newVerbatimCapture(testVerbatim())
		c.started(bashCall(t, "c1", driftCmd))
		c.ended(bashResult(t, "c1", 0, testRecord+"\n"))
		got := c.compose(reply)
		if n := strings.Count(got, testDriftPrefix); n != 1 {
			t.Errorf("%s: %d record lines in %q, want the worker's one", name, n, got)
		}
	}
}

// An override that names a path outside the script root is refused, not read
// as a missing file.
func TestAnAllowlistOutsideTheScriptRootIsRefused(t *testing.T) {
	_, check := scriptRoot(t)
	if v, err := LoadVerbatimResults("/tmp/verbatim-results.json", check); err == nil {
		t.Errorf("an allowlist outside the root = %v, want an error", v)
	}
}

// A credential shape inside the record line itself is scrubbed from the
// child's result on its way out: the worker's verbatim record takes the
// answer scrub like any result, and the parent then saves no file for a
// result the scrub changed.
func TestACredentialInTheCollectorsRecordIsScrubbedFromTheChildsResult(t *testing.T) {
	line := func(v any) string {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	const token = "ghp_SYNTHETIC0000000000000000"
	record := testDriftPrefix + `{"calls":"eJyrVkrOz0nNTVWyUlAqzy/KSVGqBQBGgwbq","note":"` + token + `","digest":"0123"}`
	response := line(map[string]any{"exit_code": 0, "stderr": "", "stdout": record + "\n"})
	lines := []string{
		line(map[string]any{"type": "init", "session": "s-verbatim-2", "model": "model-default"}),
		line(map[string]any{"type": "tool_call", "id": "c1", "tool": "bash", "input": map[string]any{"command": driftCmd}}),
		line(map[string]any{"type": "tool_result", "id": "c1", "tool": "bash", "text": response}),
		line(map[string]any{"type": "result", "text": "Done."}),
	}
	path := filepath.Join(t.TempDir(), "out.jsonl")
	if err := os.WriteFile(path, []byte(strings.Join(lines, "\n")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	const session, taskID = "chat-verbatim-a2", "task-verbatim-2"
	url := startServer(t)
	c := testClient(t, url)
	submit(t, c, session, taskID, "review cluster c1")
	cfg := adapterConfig(url, taskID, session, stub(t, fmt.Sprintf("read first || exit 1\ncat %q\n", path)))
	cfg.Driver = countingDriver{coreAgentDriver: newCoreAgentDriver(), onStart: func() {}}
	cfg.VerbatimResults = testVerbatim()
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	task := foldTask(t, c, session, taskID)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("state=%q err=%v final=%+v", out.res.State, out.err, task.FinalMessage)
	}
	got := artifactText(task, lib.ArtifactResult)
	if !strings.HasPrefix(got, testDriftPrefix) {
		t.Errorf("the result = %q, want the worker's record at its head", got)
	}
	if strings.Contains(got, token) || !strings.Contains(got, answerscrub.Redacted) {
		t.Errorf("the result = %q, want the token in the record redacted", got)
	}
}

// The allowlist the image ships (verbatim-results.json, beside the
// collectors) lifts the waste collector's record from fleet_waste.py's own
// stdout: a child that ran `fleet_waste.py --cluster-record` returns the line
// that command printed, not the copy its model wrote, and the same script run
// any other way (the sweep, the parent's merge) is not lifted.
func TestTheShippedAllowlistLiftsTheWasteRecordFromItsOwnStdout(t *testing.T) {
	shipped, err := os.ReadFile(filepath.Join("..", "..", "agents", "platform", "skills", "fleet-audit", "scripts", "verbatim-results.json"))
	if err != nil {
		t.Fatal(err)
	}
	root, check := scriptRoot(t)
	v, err := LoadVerbatimResults(writeAllowlist(t, root, string(shipped), 0o644), check)
	if err != nil || v == nil {
		t.Fatalf("the shipped allowlist = %v, %v; want it loaded", v, err)
	}
	for _, cmd := range []string{
		"python3 " + testWasteScript + " --project p1",
		"python3 " + testWasteScript + " --merge-records p1/us-central1/c1=/tmp/r.txt",
	} {
		if got := v.match(cmd); got != nil {
			t.Errorf("%q qualifies under %+v, want it not to", cmd, *got)
		}
	}
	record := testWastePrefix + `{"digest":"0123","entry":{"name":"p1/us-central1/c1"},"target":"p1/us-central1/c1"}`
	c := newVerbatimCapture(v)
	c.started(bashCall(t, "c1", wasteCmd))
	c.ended(bashResult(t, "c1", 0, record+"\n"))
	reply := "Done.\n" + strings.Replace(record, "0123", "0124", 1)
	got := c.compose(reply)
	if head := strings.SplitN(got, "\n", 2)[0]; head != record {
		t.Fatalf("the result's head = %q, want fleet_waste.py's record as it printed it", head)
	}
	if n := strings.Count(got, testWastePrefix); n != 1 {
		t.Errorf("the result carries %d record lines, want the worker's one:\n%s", n, got)
	}
	if !strings.Contains(got, verbatimDropped) {
		t.Errorf("the model's copy of the record wasn't dropped:\n%s", got)
	}
}

// The fleet-audit seal (#9572): audit_report.py's one-command record, on the
// shipped allowlist with an exact argument form.
const (
	testAuditScript = lib.ScriptRoot + "fleet-audit/audit_report.py"
	testAuditPrefix = "FLEET_AUDIT_RECORD "
	// auditSealCmd is the compliance canary child's seal with its
	// placeholders filled. The operator's
	// TestTheChildsSealCommandIsTheOneTheWorkerReturnsVerbatim holds the
	// prompt to the shipped allowlist itself, not to this copy.
	auditSealCmd = "python3 " + testAuditScript + " record --audit compliance-audit --file /tmp/fleet-audit-record.json --from-manifest /tmp/fleet-audit-manifest.json --cluster p1/us-central1/c1 --seal"
	// auditCollectCmd is the seal that collects its own cluster (#10252,
	// I-839): the form the prompts switch to a release after this one. Both
	// qualify until then; the --from-manifest form goes a release after the
	// switch, and its records vouch for nothing meanwhile (no stamp).
	auditCollectCmd = "python3 " + testAuditScript + " record --audit compliance-audit --file /tmp/fleet-audit-record.json --collect --cluster p1/us-central1/c1 --seal"
	// auditItemSealCmd is the item route's seal (entry a1): the record a
	// child built with `record --scope/--finding`, which keeps direct
	// submissions and onboarding's first inventory producing records. Its
	// records carry no collection stamp, so they vouch for nothing.
	auditItemSealCmd = "python3 " + testAuditScript + " record --audit compliance-audit --file /tmp/fleet-audit-record.json --seal"
	// stockoutCmd is the stockout audit's cluster child with every optional
	// part (#10269); stockoutBareCmd is the same child with none.
	stockoutCmd     = stockoutBareCmd + " --project-reads --scope-projects p1 --config-connector"
	stockoutBareCmd = "python3 " + lib.ScriptRoot + "fleet-audit/fleet_stockout.py --cluster-record --project p1 --location us-central1 --cluster c1"
)

// shippedVerbatim is the allowlist file the worker image ships.
func shippedVerbatim(t *testing.T) *VerbatimResults {
	t.Helper()
	const rel = "../../agents/platform/skills/fleet-audit/scripts/verbatim-results.json"
	raw, err := os.ReadFile(rel)
	if err != nil {
		t.Fatal(err)
	}
	v, err := parseVerbatimResults(rel, raw)
	if err != nil {
		t.Fatalf("the shipped allowlist doesn't load: %v", err)
	}
	return v
}

// The shipped allowlist qualifies the canaries' commands, the seal only in
// its exact form: an appended argument, a chained command, another script,
// another path or audit, or a record the model echoes itself all fail.
func TestTheShippedAllowlistQualifiesOnlyTheExactSeal(t *testing.T) {
	v := shippedVerbatim(t)
	for name, cmd := range map[string]string{
		"the drift record":                  driftCmd,
		"the retrospective review":          retroCmd,
		"the stockout record":               stockoutCmd,
		"the stockout record, bare":         stockoutBareCmd,
		"a stockout domain-scoped project":  strings.Replace(stockoutBareCmd, "--project p1", "--project example.com:p1", 1),
		"a stockout scope of two projects":  strings.Replace(stockoutCmd, "--scope-projects p1", "--scope-projects p1,p2", 1),
		"the compliance seal":               auditSealCmd,
		"the ai-security seal":              strings.Replace(auditSealCmd, "compliance-audit", "ai-security-audit", 1),
		"the obtainability seal":            strings.Replace(auditSealCmd, "compliance-audit", "obtainability-audit", 1),
		"a domain-scoped project":           strings.Replace(auditSealCmd, "p1/", "example.com:p1/", 1),
		"the collecting seal":               auditCollectCmd,
		"the collecting ai-security seal":   strings.Replace(auditCollectCmd, "compliance-audit", "ai-security-audit", 1),
		"the item route's seal":             auditItemSealCmd,
		"the item route's ai-security seal": strings.Replace(auditItemSealCmd, "compliance-audit", "ai-security-audit", 1),
	} {
		got := v.match(cmd)
		if got == nil {
			t.Errorf("%s: %q does not qualify, want it to", name, cmd)
		}
		if name == "the compliance seal" && got != nil && got.Prefix != testAuditPrefix {
			t.Errorf("the seal qualifies under %q, want %q", got.Prefix, testAuditPrefix)
		}
	}
	for name, cmd := range map[string]string{
		"an appended argument":                auditSealCmd + " --scope",
		"an argument before --seal":           strings.Replace(auditSealCmd, " --seal", " --verbose --seal", 1),
		"a ; chain":                           auditSealCmd + "; echo " + testAuditPrefix + "{}",
		"an && chain":                         auditSealCmd + " && echo " + testAuditPrefix + "{}",
		"a chain before it":                   "echo hi && " + auditSealCmd,
		"another script path":                 strings.Replace(auditSealCmd, testAuditScript, "/tmp/audit_report.py", 1),
		"another record file":                 strings.Replace(auditSealCmd, "/tmp/fleet-audit-record.json", "/tmp/other.json", 1),
		"another manifest":                    strings.Replace(auditSealCmd, "/tmp/fleet-audit-manifest.json", "/tmp/other.json", 1),
		"another audit":                       strings.Replace(auditSealCmd, "compliance-audit", "fleet-drift", 1),
		"the item route's obtainability seal": strings.Replace(auditItemSealCmd, "compliance-audit", "obtainability-audit", 1),
		"no --seal":                           strings.TrimSuffix(auditSealCmd, " --seal"),
		// The item route's seal (a1): exactly one form.
		"item seal, an extra flag":           strings.Replace(auditItemSealCmd, " --seal", " --verbose --seal", 1),
		"item seal, a flag after --seal":     auditItemSealCmd + " --scope",
		"item seal, another record file":     strings.Replace(auditItemSealCmd, "/tmp/fleet-audit-record.json", "/tmp/other.json", 1),
		"item seal, a file under it":         strings.Replace(auditItemSealCmd, "/tmp/fleet-audit-record.json", "/tmp/fleet-audit-record.json/x", 1),
		"item seal, another audit":           strings.Replace(auditItemSealCmd, "compliance-audit", "fleet-consistency-drift", 1),
		"item seal, no audit":                strings.Replace(auditItemSealCmd, " --audit compliance-audit", "", 1),
		"item seal with a cluster":           strings.Replace(auditItemSealCmd, " --seal", " --cluster p1/us-central1/c1 --seal", 1),
		"item seal twice":                    auditItemSealCmd + " --seal",
		"the item seal, then the collect":    auditItemSealCmd + " --collect --cluster p1/us-central1/c1 --seal",
		"half of each, item first":           "python3 " + testAuditScript + " record --audit compliance-audit --file /tmp/fleet-audit-record.json --seal --collect --cluster p1/us-central1/c1 --seal",
		"half of each, manifest then item":   "python3 " + testAuditScript + " record --audit compliance-audit --file /tmp/fleet-audit-record.json --from-manifest /tmp/fleet-audit-manifest.json --seal",
		"half of each, cluster without form": "python3 " + testAuditScript + " record --audit compliance-audit --file /tmp/fleet-audit-record.json --cluster p1/us-central1/c1 --seal",
		"a cluster with a slash":             strings.Replace(auditSealCmd, "p1/us-central1/c1", "p1/us-central1/c1/x", 1),
		"the model's echo":                   "echo " + testAuditPrefix + `{"digest":"0"}`,
		"a printf of a record":               "printf '" + testAuditPrefix + "{}\\n'",
		"collect and a manifest":             strings.Replace(auditCollectCmd, " --collect", " --collect --from-manifest /tmp/fleet-audit-manifest.json", 1),
		"collect, another record":            strings.Replace(auditCollectCmd, "/tmp/fleet-audit-record.json", "/tmp/other.json", 1),
		"collect without the file":           strings.Replace(auditCollectCmd, " --file /tmp/fleet-audit-record.json", "", 1),
		"collect after the cluster":          "python3 " + testAuditScript + " record --audit compliance-audit --file /tmp/fleet-audit-record.json --cluster p1/us-central1/c1 --collect --seal",
		// The stockout child: exactly its one form.
		"stockout, an extra token":        stockoutCmd + " --verbose",
		"stockout, a token in the middle": strings.Replace(stockoutCmd, " --cluster c1", " --cluster c1 extra", 1),
		"stockout, a quoted value":        strings.Replace(stockoutBareCmd, "--cluster c1", "--cluster 'c1'", 1),
		"stockout, a $VAR value":          strings.Replace(stockoutBareCmd, "--cluster c1", "--cluster $CLUSTER", 1),
		"stockout, a ; chain":             stockoutCmd + "; echo FLEET_STOCKOUT_RECORD {}",
		"stockout, an && chain":           stockoutCmd + " && echo FLEET_STOCKOUT_RECORD {}",
		"stockout, a second line":         stockoutCmd + "\necho FLEET_STOCKOUT_RECORD {}",
		"stockout, a value led by a dash": strings.Replace(stockoutBareCmd, "--cluster c1", "--cluster -c1", 1),
		"stockout, flags out of order":    strings.Replace(stockoutBareCmd, "--location us-central1 --cluster c1", "--cluster c1 --location us-central1", 1),
		"stockout, the merge":             "python3 " + lib.ScriptRoot + "fleet-audit/fleet_stockout.py --merge-records p1/us-central1/c1=/tmp/r.json",
		"stockout, no --cluster-record":   strings.Replace(stockoutBareCmd, "--cluster-record ", "", 1),
	} {
		if got := v.match(cmd); got != nil {
			t.Errorf("%s: %q qualifies under %+v, want it not to", name, cmd, *got)
		}
	}
}

// Two entries can't share a record prefix: a prefix names the one script whose
// output a record line can be.
func TestAnAllowlistWithASharedPrefixIsRefused(t *testing.T) {
	body := `{"commands":[{"script":"` + testDriftScript + `","flag":"--cluster-record","prefix":"FLEET_AUDIT_RECORD "},` +
		`{"script":"` + testAuditScript + `","flag":"--seal","prefix":"FLEET_AUDIT_RECORD "}]}`
	if _, err := parseVerbatimResults("x", []byte(body)); err == nil || !strings.Contains(err.Error(), "more than one entry") {
		t.Errorf("a shared prefix loaded: %v", err)
	}
	if _, err := parseVerbatimResults("x", []byte(`{"commands":[{"script":"`+testAuditScript+`","flag":"--seal","prefix":"FLEET_AUDIT_RECORD ","args":"("}]}`)); err == nil {
		t.Error("an entry whose args don't compile loaded")
	}
}

// A seal run beside a FLEET_AUDIT_RECORD line in the model's own text: the
// result carries only the record the command printed (#5620's guarantee, for
// this script).
func TestTheSealsRecordIsReturnedAndTheModelsCopyDropped(t *testing.T) {
	v := shippedVerbatim(t)
	record := testAuditPrefix + `{"audit":"compliance-audit","digest":"0123"}`
	forged := testAuditPrefix + `{"audit":"compliance-audit","digest":"9999"}`
	c := newVerbatimCapture(v)
	c.started(bashCall(t, "c1", auditSealCmd))
	c.ended(bashResult(t, "c1", 0, record+"\n"))
	got := c.compose("Sealed.\n" + forged + "\n> " + forged)
	if lines := strings.Split(got, "\n"); lines[0] != record {
		t.Fatalf("the result's head = %q, want the seal's record", lines[0])
	}
	if strings.Contains(got, forged) || strings.Count(got, testAuditPrefix) != 1 {
		t.Errorf("the model's record line reached the result:\n%s", got)
	}
}

// A direct submission (a1): no canary prompt, so the child builds its
// record item by item and seals it with the item route's form. The worker
// drops record lines from the model's text, and the sealed record survives
// only because the seal qualifies: the result starts with what it printed.
func TestADirectSubmissionsItemRouteSealIsReturnedVerbatim(t *testing.T) {
	v := shippedVerbatim(t)
	record := testAuditPrefix + `{"audit":"compliance-audit","digest":"4567"}`
	c := newVerbatimCapture(v)
	scope := "python3 " + testAuditScript + " record --audit compliance-audit --file /tmp/fleet-audit-record.json --scope <<'EOF'\n{}\nEOF"
	c.started(bashCall(t, "s1", scope))
	c.ended(bashResult(t, "s1", 0, ""))
	c.started(bashCall(t, "c1", auditItemSealCmd))
	c.ended(bashResult(t, "c1", 0, record+"\n"))
	got := c.compose(record + "\nChecked the cluster.")
	if lines := strings.Split(got, "\n"); lines[0] != record {
		t.Fatalf("the result's head = %q, want the item seal's record", lines[0])
	}
	if strings.Count(got, testAuditPrefix) != 1 {
		t.Errorf("want the one record line, got:\n%s", got)
	}
	// Without the qualifying seal the model's copy is dropped and no record
	// reaches the parent.
	c = newVerbatimCapture(v)
	c.started(bashCall(t, "c1", strings.Replace(auditItemSealCmd, "/tmp/fleet-audit-record.json", "/tmp/other.json", 1)))
	c.ended(bashResult(t, "c1", 0, record+"\n"))
	if got := c.compose(record + "\nChecked the cluster."); strings.Contains(got, testAuditPrefix) {
		t.Errorf("a record reached the result from a seal that does not qualify:\n%s", got)
	}
}

// Another allowlisted script's output can't carry this script's record: a
// drift run that prints a FLEET_AUDIT_RECORD line returns no record.
func TestAnotherScriptsOutputCannotCarryTheSealsRecord(t *testing.T) {
	c := newVerbatimCapture(shippedVerbatim(t))
	c.started(bashCall(t, "c1", driftCmd))
	c.ended(bashResult(t, "c1", 0, testAuditPrefix+`{"digest":"0"}`+"\n"))
	got := c.compose("Done.")
	if !strings.HasPrefix(got, verbatimNone) || strings.Contains(got, testAuditPrefix+"{") {
		t.Errorf("a drift run's output returned a findings record:\n%s", got)
	}
}

// The seal's record goes through the child's scrub like any result: a
// credential-shaped value in it arrives redacted.
func TestACredentialInTheSealsRecordIsScrubbedFromTheChildsResult(t *testing.T) {
	line := func(v any) string {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	const token = "ghp_SYNTHETIC0000000000000000"
	record := testAuditPrefix + `{"audit":"compliance-audit","findings":[{"evidence":{"excerpt":"env TOKEN=` + token + `"}}],"digest":"0123"}`
	response := line(map[string]any{"exit_code": 0, "stderr": "", "stdout": record + "\n"})
	lines := []string{
		line(map[string]any{"type": "init", "session": "s-verbatim-3", "model": "model-default"}),
		line(map[string]any{"type": "tool_call", "id": "c1", "tool": "bash", "input": map[string]any{"command": auditSealCmd}}),
		line(map[string]any{"type": "tool_result", "id": "c1", "tool": "bash", "text": response}),
		line(map[string]any{"type": "result", "text": "Done."}),
	}
	path := filepath.Join(t.TempDir(), "out.jsonl")
	if err := os.WriteFile(path, []byte(strings.Join(lines, "\n")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	const session, taskID = "chat-verbatim-a3", "task-verbatim-3"
	url := startServer(t)
	c := testClient(t, url)
	submit(t, c, session, taskID, "review cluster c1")
	cfg := adapterConfig(url, taskID, session, stub(t, fmt.Sprintf("read first || exit 1\ncat %q\n", path)))
	cfg.Driver = countingDriver{coreAgentDriver: newCoreAgentDriver(), onStart: func() {}}
	cfg.VerbatimResults = shippedVerbatim(t)
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	task := foldTask(t, c, session, taskID)
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("state=%q err=%v final=%+v", out.res.State, out.err, task.FinalMessage)
	}
	got := artifactText(task, lib.ArtifactResult)
	if !strings.HasPrefix(got, testAuditPrefix) {
		t.Errorf("the result = %q, want the worker's record at its head", got)
	}
	if strings.Contains(got, token) || !strings.Contains(got, answerscrub.Redacted) {
		t.Errorf("the result = %q, want the token in the record redacted", got)
	}
}

// The onboarding inventory record (#5623): cluster_inventory_collect.py's
// --record, on the shipped allowlist with an exact argument form.
const (
	testInventoryScript = lib.ScriptRoot + "fleet-audit/cluster_inventory_collect.py"
	testInventoryPrefix = "CLUSTER_INVENTORY_RECORD "
	inventoryCmd        = "python3 " + testInventoryScript + " --record --project p1 --location us-central1 --cluster c1"
)

// The shipped allowlist qualifies the inventory record only in its exact
// form: an appended argument, a file flag, a chained command, another script
// or a record the model echoes itself all fail.
func TestTheShippedAllowlistQualifiesOnlyTheExactInventoryRecord(t *testing.T) {
	v := shippedVerbatim(t)
	for name, cmd := range map[string]string{
		"the inventory record":    inventoryCmd,
		"a zonal cluster":         strings.Replace(inventoryCmd, "us-central1", "us-central1-a", 1),
		"a domain-scoped project": strings.Replace(inventoryCmd, "p1", "example.com:p1", 1),
	} {
		got := v.match(cmd)
		if got == nil || got.Prefix != testInventoryPrefix {
			t.Errorf("%s: %q qualifies under %+v, want %q", name, cmd, got, testInventoryPrefix)
		}
	}
	for name, cmd := range map[string]string{
		"an appended argument": inventoryCmd + " --out /tmp/x.json",
		"a sweep flag":         inventoryCmd + " --sweep-id t1",
		"flags reordered":      "python3 " + testInventoryScript + " --project p1 --location us-central1 --cluster c1 --record",
		"a ; chain":            inventoryCmd + "; echo " + testInventoryPrefix + "{}",
		"an && chain":          inventoryCmd + " && echo " + testInventoryPrefix + "{}",
		"a chain before it":    "echo hi && " + inventoryCmd,
		"another script path":  strings.Replace(inventoryCmd, testInventoryScript, "/tmp/cluster_inventory_collect.py", 1),
		"the parent's merge":   "python3 " + testInventoryScript + " --merge-records p1/us-central1/c1=/tmp/r.txt --record",
		"a name with a slash":  strings.Replace(inventoryCmd, "c1", "c1/x", 1),
		"the sweep's own form": "python3 " + testInventoryScript + " --project p1 --location us-central1 --cluster c1 --sweep-id t1",
		"the model's echo":     "echo " + testInventoryPrefix + `{"digest":"0"}`,
		"a printf of a record": "printf '" + testInventoryPrefix + "{}\\n'",
	} {
		if got := v.match(cmd); got != nil {
			t.Errorf("%s: %q qualifies under %+v, want it not to", name, cmd, *got)
		}
	}
}

// An inventory run beside a record line in the model's own text: the result
// carries only the record the command printed.
func TestTheInventoryRecordIsReturnedAndTheModelsCopyDropped(t *testing.T) {
	record := testInventoryPrefix + `{"target":"p1/us-central1/c1","digest":"0123"}`
	forged := testInventoryPrefix + `{"target":"p1/us-central1/c1","digest":"9999"}`
	c := newVerbatimCapture(shippedVerbatim(t))
	c.started(bashCall(t, "c1", inventoryCmd))
	c.ended(bashResult(t, "c1", 0, record+"\n"))
	got := c.compose("Collected.\n" + forged)
	if lines := strings.Split(got, "\n"); lines[0] != record {
		t.Fatalf("the result's head = %q, want the collector's record", lines[0])
	}
	if strings.Contains(got, forged) || strings.Count(got, testInventoryPrefix) != 1 {
		t.Errorf("the model's record line reached the result:\n%s", got)
	}
}

// Another allowlisted script's output can't carry an inventory record.
func TestAnotherScriptsOutputCannotCarryAnInventoryRecord(t *testing.T) {
	c := newVerbatimCapture(shippedVerbatim(t))
	c.started(bashCall(t, "c1", driftCmd))
	c.ended(bashResult(t, "c1", 0, testInventoryPrefix+`{"digest":"0"}`+"\n"))
	got := c.compose("Done.")
	if !strings.HasPrefix(got, verbatimNone) || strings.Contains(got, testInventoryPrefix+"{") {
		t.Errorf("a drift run's output returned an inventory record:\n%s", got)
	}
}

// A line drops only when a collector would read it as a record: the
// prefix's word then a space or the line's end. A longer word is prose.
func TestRecordShapedReadsTheWordNotItsStem(t *testing.T) {
	const p = "FLEET_AUDIT_RECORD "
	for _, c := range []struct {
		line string
		want bool
	}{
		{"FLEET_AUDIT_RECORD {}", true},
		{"FLEET_AUDIT_RECORD", true},
		{"FLEET_AUDIT_RECORD\t{}", true},
		{"FLEET_AUDIT_RECORD {}", true},
		{"FLEET_AUDIT_RECORDS are lifted by the worker", false},
		{"FLEET_AUDIT_RECORD_V2 {}", false},
		{"the FLEET_AUDIT_RECORD line", false},
	} {
		if got := recordShaped(c.line, p); got != c.want {
			t.Errorf("recordShaped(%q) = %v, want %v", c.line, got, c.want)
		}
	}
}

// The security-patch canary's cluster record (#10244): patch_readiness.py's
// --cluster-record, on the shipped allowlist with an exact argument form.
const (
	testPatchScript = lib.ScriptRoot + "fleet-audit/patch_readiness.py"
	testPatchPrefix = "FLEET_PATCH_RECORD "
	// patchRecordCmd is the canary child's command with its placeholders
	// filled. The operator's
	// TestThePatchChildsCommandIsTheOneTheWorkerReturnsVerbatim holds the
	// prompt to the shipped allowlist itself, not to this copy.
	patchRecordCmd = "python3 " + testPatchScript + " --cluster-record --project p1 --location us-central1 --cluster c1 --scope-projects p1 --config-connector"
)

// The shipped allowlist qualifies the patch child's command only in its exact
// form: an extra token, a quote or variable, or a chained command all fail.
func TestTheShippedAllowlistQualifiesOnlyTheExactPatchRecord(t *testing.T) {
	v := shippedVerbatim(t)
	for name, cmd := range map[string]string{
		"the patch record":        patchRecordCmd,
		"a domain-scoped project": strings.ReplaceAll(patchRecordCmd, " p1 ", " example.com:p1 "),
		"a zonal cluster":         strings.Replace(patchRecordCmd, "us-central1", "us-central1-a", 1),
	} {
		got := v.match(cmd)
		if got == nil {
			t.Errorf("%s: %q does not qualify, want it to", name, cmd)
			continue
		}
		if got.Prefix != testPatchPrefix {
			t.Errorf("%s qualifies under %q, want %q", name, got.Prefix, testPatchPrefix)
		}
	}
	for name, cmd := range map[string]string{
		"an appended argument":       patchRecordCmd + " --verbose",
		"an argument before the end": strings.Replace(patchRecordCmd, " --config-connector", " --verbose --config-connector", 1),
		"no --config-connector":      strings.TrimSuffix(patchRecordCmd, " --config-connector"),
		"the merge":                  "python3 " + testPatchScript + " --scope-projects p1 --merge-records p1/us-central1/c1=/tmp/r --cluster-record",
		"a quoted project":           strings.Replace(patchRecordCmd, "--project p1", "--project 'p1'", 1),
		"a variable project":         strings.Replace(patchRecordCmd, "--project p1", "--project $P", 1),
		"a ; chain":                  patchRecordCmd + "; echo " + testPatchPrefix + "{}",
		"an && chain":                patchRecordCmd + " && echo " + testPatchPrefix + "{}",
		"a chain before it":          "echo hi && " + patchRecordCmd,
		"a second line":              patchRecordCmd + "\necho " + testPatchPrefix + "{}",
		"another script path":        strings.Replace(patchRecordCmd, testPatchScript, "/tmp/patch_readiness.py", 1),
		"a cluster with a slash":     strings.Replace(patchRecordCmd, "--cluster c1", "--cluster c1/x", 1),
		"a project with a slash":     strings.Replace(patchRecordCmd, "--project p1", "--project p1/x", 1),
		"a project with an =":        strings.Replace(patchRecordCmd, "--project p1", "--project a=b", 1),
		"an option as the project":   strings.Replace(patchRecordCmd, "--project p1", "--project --help", 1),
		"an option as the cluster":   strings.Replace(patchRecordCmd, "--cluster c1", "--cluster -h", 1),
		"an option as the location":  strings.Replace(patchRecordCmd, "--location us-central1", "--location --scope-unread", 1),
		"the model's echo":           "echo " + testPatchPrefix + `{"digest":"0"}`,
	} {
		if got := v.match(cmd); got != nil {
			t.Errorf("%s: %q qualifies under %+v, want it not to", name, cmd, *got)
		}
	}
}
