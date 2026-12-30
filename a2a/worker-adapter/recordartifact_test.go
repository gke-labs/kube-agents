package workeradapter

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The record artifact (#9795): after the seal, the worker attaches the whole
// record the seal wrote to its fixed file, when the file hashes to the
// digest that call's own stdout printed.

const (
	testRecordFile  = "/tmp/fleet-audit-record.json"
	testFileDigest  = "FLEET_AUDIT_RECORD_FILE sha256:"
	testFullRecord  = testAuditPrefix + `{"audit":"compliance-audit","findings":["every one"],"digest":"0456"}`
	testTextRecord  = testAuditPrefix + `{"audit":"compliance-audit","findings":["the first"],"digest":"0123"}`
	testRecordFile2 = "/tmp/fleet-audit-record-2.json"
)

// recordCapture is a capture of the shipped allowlist whose entry's file is
// under a test directory, and that directory.
func recordCapture(t *testing.T) (*verbatimCapture, string) {
	t.Helper()
	root := t.TempDir()
	if err := os.Mkdir(filepath.Join(root, "tmp"), 0o700); err != nil {
		t.Fatal(err)
	}
	c := newVerbatimCapture(shippedVerbatim(t))
	c.fileRoot = root
	return c, root
}

func digestOf(b []byte) string {
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

// writeRecordFile writes the seal's file as the seal does, and returns its bytes.
func writeRecordFile(t *testing.T, root, body string) []byte {
	t.Helper()
	b := []byte(body + "\n")
	if err := os.WriteFile(filepath.Join(root, testRecordFile), b, 0o600); err != nil {
		t.Fatal(err)
	}
	return b
}

// runSeal runs the collecting seal through c with stdout.
func runSeal(t *testing.T, c *verbatimCapture, id, stdout string) {
	t.Helper()
	c.started(bashCall(t, id, auditCollectCmd))
	c.ended(bashResult(t, id, 0, stdout))
}

func TestTheSealsFileIsAttachedWhenItHashesToTheDigestTheSealPrinted(t *testing.T) {
	c, root := recordCapture(t)
	file := writeRecordFile(t, root, testFullRecord)
	runSeal(t, c, "c1", testTextRecord+"\n"+testFileDigest+digestOf(file)+"\n")
	if got := string(c.recordArtifact()); got != string(file) {
		t.Fatalf("artifact = %q, want the file", got)
	}
	if got := c.compose("Done."); !strings.HasPrefix(got, testTextRecord+"\n") {
		t.Errorf("the result's head = %q, want the printed record", got)
	}
}

// The bytes attached are the bytes hashed: the file read once when the call
// ended, so a file changed afterwards changes nothing attached.
func TestTheAttachedBytesAreTheBytesHashedNotARereadFile(t *testing.T) {
	c, root := recordCapture(t)
	file := writeRecordFile(t, root, testFullRecord)
	runSeal(t, c, "c1", testTextRecord+"\n"+testFileDigest+digestOf(file)+"\n")
	writeRecordFile(t, root, testAuditPrefix+`{"swapped":true}`)
	got := c.recordArtifact()
	if string(got) != string(file) || digestOf(got) != digestOf(file) {
		t.Fatalf("artifact = %q, want the bytes that matched the digest", got)
	}
}

func TestNoFileIsAttachedForAStaleOrMismatchedFile(t *testing.T) {
	for name, tc := range map[string]struct {
		stdout func(file []byte) string
		setup  func(t *testing.T, root string)
	}{
		"no digest line (an older seal)": {stdout: func([]byte) string { return testTextRecord + "\n" }},
		"another file's digest": {stdout: func([]byte) string {
			return testTextRecord + "\n" + testFileDigest + digestOf([]byte("other\n")) + "\n"
		}},
		"two digest lines": {stdout: func(f []byte) string {
			return testTextRecord + "\n" + testFileDigest + digestOf(f) + "\n" + testFileDigest + digestOf(f) + "\n"
		}},
		"a digest line left open": {stdout: func(f []byte) string { return testTextRecord + "\n" + testFileDigest + digestOf(f) }},
		"a malformed digest":      {stdout: func(f []byte) string { return testTextRecord + "\n" + testFileDigest + digestOf(f)[:63] + "\n" }},
		"a file with a second link": {
			stdout: func(f []byte) string { return testTextRecord + "\n" + testFileDigest + digestOf(f) + "\n" },
			setup: func(t *testing.T, root string) {
				if err := os.Link(filepath.Join(root, testRecordFile), filepath.Join(root, testRecordFile2)); err != nil {
					t.Fatal(err)
				}
			},
		},
		"a symlink to the file": {
			stdout: func(f []byte) string { return testTextRecord + "\n" + testFileDigest + digestOf(f) + "\n" },
			setup: func(t *testing.T, root string) {
				p := filepath.Join(root, testRecordFile)
				if err := os.Rename(p, filepath.Join(root, testRecordFile2)); err != nil {
					t.Fatal(err)
				}
				if err := os.Symlink(filepath.Join(root, testRecordFile2), p); err != nil {
					t.Fatal(err)
				}
			},
		},
		"no file": {
			stdout: func(f []byte) string { return testTextRecord + "\n" + testFileDigest + digestOf(f) + "\n" },
			setup: func(t *testing.T, root string) {
				if err := os.Remove(filepath.Join(root, testRecordFile)); err != nil {
					t.Fatal(err)
				}
			},
		},
	} {
		t.Run(name, func(t *testing.T) {
			c, root := recordCapture(t)
			file := writeRecordFile(t, root, testFullRecord)
			if tc.setup != nil {
				tc.setup(t, root)
			}
			c.started(bashCall(t, "c1", auditCollectCmd))
			c.ended(bashResult(t, "c1", 0, tc.stdout(file)))
			if got := c.recordArtifact(); got != nil {
				t.Errorf("artifact = %q, want none", got)
			}
			if got := c.compose("Done."); !strings.HasPrefix(got, testTextRecord+"\n") {
				t.Errorf("the result's head = %q, want the printed record still", got)
			}
		})
	}
}

// The digest is taken from the seal call's own stdout only: a matching line
// another call printed, beside a file placed at the path, attaches nothing.
func TestADigestLineFromAnotherCallAttachesNothing(t *testing.T) {
	c, root := recordCapture(t)
	file := writeRecordFile(t, root, testFullRecord)
	echo := "echo '" + testFileDigest + digestOf(file) + "'"
	c.started(bashCall(t, "c0", echo))
	c.ended(bashResult(t, "c0", 0, testFileDigest+digestOf(file)+"\n"))
	runSeal(t, c, "c1", testTextRecord+"\n")
	if got := c.recordArtifact(); got != nil {
		t.Fatalf("artifact = %q, want none", got)
	}
}

// The last allowlisted run decides, the artifact as the record.
func TestTheLastSealDecidesTheArtifact(t *testing.T) {
	c, root := recordCapture(t)
	file := writeRecordFile(t, root, testFullRecord)
	runSeal(t, c, "c1", testTextRecord+"\n"+testFileDigest+digestOf(file)+"\n")
	runSeal(t, c, "c2", testTextRecord+"\n")
	if got := c.recordArtifact(); got != nil {
		t.Fatalf("artifact = %q, want none after a run that printed no digest", got)
	}
}

// An entry with no file (an older allowlist) attaches nothing, and the
// seal's digest line is not a record.
func TestAnEntryWithNoFileAttachesNothing(t *testing.T) {
	c := newVerbatimCapture(&VerbatimResults{commands: []VerbatimCommand{{Script: testAuditScript, Flag: "--seal", Prefix: testAuditPrefix}}})
	c.started(bashCall(t, "c1", auditCollectCmd))
	c.ended(bashResult(t, "c1", 0, testTextRecord+"\n"+testFileDigest+digestOf([]byte("x"))+"\n"))
	if got := c.recordArtifact(); got != nil {
		t.Fatalf("artifact = %q, want none", got)
	}
	if c.record != testTextRecord {
		t.Errorf("record = %q, want the printed record", c.record)
	}
}

func TestAnEntrysFileMustBeOneTmpNameItsArgsPatternNames(t *testing.T) {
	entry := func(file, args string) string {
		return `{"commands":[{"script":"` + testAuditScript + `","flag":"--seal","prefix":"FLEET_AUDIT_RECORD ","file":"` + file + `","args":"` + args + `"}]}`
	}
	const args = `record --file /tmp/fleet-audit-record\\.json --seal`
	if _, err := parseVerbatimResults("t", []byte(entry(testRecordFile, args))); err != nil {
		t.Fatalf("a file its args name: %v", err)
	}
	for name, body := range map[string]string{
		"args without the path": entry(testRecordFile, `record --file /tmp/other\\.json --seal`),
		"no args":               `{"commands":[{"script":"` + testAuditScript + `","flag":"--seal","prefix":"FLEET_AUDIT_RECORD ","file":"` + testRecordFile + `"}]}`,
		"not under /tmp":        entry("/home/agent/record.json", `record --file /home/agent/record\\.json --seal`),
		"a nested path":         entry("/tmp/a/record.json", `record --file /tmp/a/record\\.json --seal`),
		"a relative path":       entry("record.json", `record --file record\\.json --seal`),
		"a dot-dot path":        entry("/tmp/../etc/x", `record --file /tmp/\\.\\./etc/x --seal`),
	} {
		if _, err := parseVerbatimResults("t", []byte(body)); err == nil {
			t.Errorf("%s: loaded, want refused", name)
		}
	}
}

func TestTheRecordArtifactPartRoundTripsAndIsCapped(t *testing.T) {
	rec := []byte(testFullRecord + "\n")
	part, err := lib.RecordArtifactPart(rec)
	if err != nil {
		t.Fatal(err)
	}
	if got, ok := lib.RecordArtifactOf([]lib.Part{part}); !ok || string(got) != string(rec) {
		t.Fatalf("round trip = %q %v", got, ok)
	}
	if _, err := lib.RecordArtifactPart(make([]byte, lib.ChildRecordCap+1)); err == nil {
		t.Error("a record over the cap made a part")
	}
}

// adapterRecordRun runs a child whose seal printed record and wrote file
// (when file is set) to an allowlisted path of its own, and returns the
// folded task.
func adapterRecordRun(t *testing.T, taskID, record, file string, digest bool) *lib.Task {
	t.Helper()
	line := func(v any) string {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	f, err := os.CreateTemp("/tmp", "ka-record-artifact-*.json")
	if err != nil {
		t.Fatal(err)
	}
	path := f.Name()
	_ = f.Close()
	t.Cleanup(func() { _ = os.Remove(path) })
	if err := os.WriteFile(path, []byte(file), 0o600); err != nil {
		t.Fatal(err)
	}
	cmd := "python3 " + testAuditScript + " record --file " + path + " --seal"
	allow, err := parseVerbatimResults("t", []byte(`{"commands":[{"script":"`+testAuditScript+`","flag":"--seal","prefix":"FLEET_AUDIT_RECORD ","file":"`+path+`","args":"record --file `+strings.ReplaceAll(regexp.QuoteMeta(path), `\`, `\\`)+` --seal"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	stdout := record + "\n"
	if digest {
		stdout += testFileDigest + digestOf([]byte(file)) + "\n"
	}
	lines := []string{
		line(map[string]any{"type": "init", "session": "s-" + taskID, "model": "model-default"}),
		line(map[string]any{"type": "tool_call", "id": "c1", "tool": "bash", "input": map[string]any{"command": cmd}}),
		line(map[string]any{"type": "tool_result", "id": "c1", "tool": "bash", "text": line(map[string]any{"exit_code": 0, "stderr": "", "stdout": stdout})}),
		line(map[string]any{"type": "result", "text": "Done."}),
	}
	out := filepath.Join(t.TempDir(), "out.jsonl")
	if err := os.WriteFile(out, []byte(strings.Join(lines, "\n")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	session := "chat-" + taskID
	url := startServer(t)
	c := testClient(t, url)
	submit(t, c, session, taskID, "review cluster c1")
	cfg := adapterConfig(url, taskID, session, stub(t, fmt.Sprintf("read first || exit 1\ncat %q\n", out)))
	cfg.Driver = countingDriver{coreAgentDriver: newCoreAgentDriver(), onStart: func() {}}
	cfg.VerbatimResults = allow
	res := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	task := foldTask(t, c, session, taskID)
	if res.err != nil || res.res.State != lib.StateCompleted {
		t.Fatalf("state=%q err=%v final=%+v", res.res.State, res.err, task.FinalMessage)
	}
	return task
}

func recordArtifactOf(t *testing.T, task *lib.Task) ([]byte, bool) {
	t.Helper()
	art := task.Artifact(lib.ArtifactRecord)
	if art == nil {
		return nil, false
	}
	return lib.RecordArtifactOf(art.Parts)
}

func TestAChildPublishesItsSealsFileAsTheRecordArtifact(t *testing.T) {
	file := testFullRecord + "\n"
	task := adapterRecordRun(t, "task-record-1", testTextRecord, file, true)
	got, ok := recordArtifactOf(t, task)
	if !ok || string(got) != file {
		t.Fatalf("record artifact = %q %v, want the file", got, ok)
	}
	if res := artifactText(task, lib.ArtifactResult); !strings.HasPrefix(res, testTextRecord+"\n") {
		t.Errorf("result = %q, want the printed record at its head", res)
	}
}

func TestAChildWhoseSealPrintedNoDigestPublishesNoRecordArtifact(t *testing.T) {
	task := adapterRecordRun(t, "task-record-2", testTextRecord, testFullRecord+"\n", false)
	if got, ok := recordArtifactOf(t, task); ok || task.Artifact(lib.ArtifactRecord) != nil {
		t.Fatalf("record artifact = %q, want none", got)
	}
	if res := artifactText(task, lib.ArtifactResult); !strings.HasPrefix(res, testTextRecord+"\n") {
		t.Errorf("result = %q, want the printed record at its head", res)
	}
}

// A record the scrub would change is not published: the worker sends the
// part saying it refused it, naming nothing of what the scrub found, and the
// parent reads the result's capped record.
func TestARecordTheScrubWouldChangeIsRefusedNotPublished(t *testing.T) {
	const token = "ghp_SYNTHETIC0000000000000000"
	file := testAuditPrefix + `{"audit":"compliance-audit","findings":[{"evidence":{"excerpt":"env TOKEN=` + token + `"}}],"digest":"0456"}` + "\n"
	task := adapterRecordRun(t, "task-record-3", testTextRecord, file, true)
	art := task.Artifact(lib.ArtifactRecord)
	if art == nil || !lib.RecordRefusedOf(art.Parts) {
		t.Fatalf("record artifact = %+v, want the refusal", art)
	}
	if got, ok := lib.RecordArtifactOf(art.Parts); ok {
		t.Errorf("a record was published beside the refusal: %q", got)
	}
	for _, p := range art.Parts {
		if strings.Contains(string(p.Data), token) || strings.Contains(string(p.Data), "TOKEN") {
			t.Errorf("the refusal carries what the scrub found: %s", p.Data)
		}
	}
}

// The parent's worker saves a child's record artifact beside its result:
// <id>.record as it came, or <id>.record-refused naming why when the gateway
// refused it or the worker's own scrub would change it. An end with neither
// (an older child or gateway) gets only its <id>.txt.
func TestTheParentSavesTheRecordArtifactOrItsRefusalBesideTheResult(t *testing.T) {
	scrub := func(s string) string { return strings.ReplaceAll(s, "TOKEN", "[redacted]") }
	for name, tc := range map[string]struct {
		end             lib.ChildResult
		record, refused string
	}{
		"a record":                    {end: lib.ChildResult{Record: []byte(testFullRecord + "\n")}, record: testFullRecord + "\n"},
		"refused at the gateway":      {end: lib.ChildResult{RecordRefused: "the gateway's secret scrub changed it"}, refused: "the gateway's secret scrub changed it\n"},
		"changed by the parent scrub": {end: lib.ChildResult{Record: []byte("FLEET_AUDIT_RECORD TOKEN\n")}, refused: recordRefusedByParentScrub + "\n"},
		"none":                        {},
	} {
		t.Run(name, func(t *testing.T) {
			dir := tempDir(t)
			end := tc.end
			end.ChildTaskID, end.Addressee, end.State, end.Text = childIDA, "cluster", lib.StateCompleted, testTextRecord
			w := newChildWait(lib.DelegateRequest{Addressee: "cluster", Text: "x"}, 1)
			w.add(end)
			if errs := w.saveResults(dir, scrub); len(errs) != 0 {
				t.Fatalf("saveResults: %v", errs)
			}
			if got := readFile(t, filepath.Join(dir, childIDA+delegationFileSuffix)); got != testTextRecord {
				t.Errorf("the result file = %q", got)
			}
			for suffix, want := range map[string]string{delegationRecordSuffix: tc.record, delegationRecordRefusedSuffix: tc.refused} {
				path := filepath.Join(dir, childIDA+suffix)
				fi, err := os.Lstat(path)
				if want == "" {
					if !os.IsNotExist(err) {
						t.Errorf("%s written: %v", suffix, err)
					}
					continue
				}
				if err != nil || fi.Mode().Perm() != 0o400 || !fi.Mode().IsRegular() {
					t.Fatalf("%s: %v %v", suffix, fi, err)
				}
				if got := readFile(t, path); got != want {
					t.Errorf("%s = %q, want %q", suffix, got, want)
				}
			}
		})
	}
}

// An end carrying a record only on a completed end, within the cap, and
// never with a refusal beside it; a parent that doesn't know the fields
// reads the end's text as before.
func TestAChildResultCarriesARecordOnlyOnACompletedEnd(t *testing.T) {
	base := lib.ChildResult{ChildTaskID: childIDA, Addressee: "cluster", State: lib.StateCompleted, Text: "t", Record: []byte("r")}
	part, err := lib.ChildResultPart(base)
	if err != nil {
		t.Fatal(err)
	}
	var old struct {
		ChildResult struct {
			Text string `json:"text"`
		} `json:"childResult"`
	}
	if err := json.Unmarshal(part.Data, &old); err != nil || old.ChildResult.Text != "t" {
		t.Errorf("an older reader: %+v %v", old, err)
	}
	// Skew, new gateway and old parent: an end carrying the refusal reads as
	// its text alone, the text route.
	refused := base
	refused.Record, refused.RecordRefused = nil, "the worker's secret scrub changed it"
	part, err = lib.ChildResultPart(refused)
	if err != nil {
		t.Fatal(err)
	}
	old.ChildResult.Text = ""
	if err := json.Unmarshal(part.Data, &old); err != nil || old.ChildResult.Text != "t" {
		t.Errorf("an older reader of a refusal: %+v %v", old, err)
	}
	for name, c := range map[string]lib.ChildResult{
		"failed with a record":     {ChildTaskID: childIDA, State: lib.StateFailed, Text: "t", Record: []byte("r")},
		"a record and a refusal":   {ChildTaskID: childIDA, State: lib.StateCompleted, Record: []byte("r"), RecordRefused: "x"},
		"a record over the cap":    {ChildTaskID: childIDA, State: lib.StateCompleted, Record: make([]byte, lib.ChildRecordCap+1)},
		"a refusal over its bound": {ChildTaskID: childIDA, State: lib.StateCompleted, RecordRefused: strings.Repeat("x", 2000)},
	} {
		if _, err := lib.ChildResultPart(c); err == nil {
			t.Errorf("%s: made a part", name)
		}
	}
}
