package workeradapter

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	childIDA = "task-0123456789abcdef"
	childIDB = "task-fedcba98"
)

// twoEntryWait is a settled batch of two entries, each with its end.
func twoEntryWait(t *testing.T, a, b lib.ChildResult) *childWait {
	t.Helper()
	w := newChildWait(lib.DelegateRequest{Tasks: []lib.DelegateTask{clusterEntry("a"), clusterEntry("b")}}, 1)
	a.Entry, b.Entry = 1, 2
	if !w.add(a) || !w.add(b) {
		t.Fatal("an end wasn't counted")
	}
	return w
}

// tempDir is t.TempDir, private, with its symlinks resolved: the delegation directory
// is reached without following any (on macOS /var is one).
func tempDir(t *testing.T) string {
	t.Helper()
	d, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	// Private, as the worker's own delegation directory must be.
	if err := os.Chmod(d, 0o700); err != nil {
		t.Fatal(err)
	}
	return d
}

func readFile(t *testing.T, path string) string {
	t.Helper()
	b, err := os.ReadFile(path) // #nosec G304 -- a test's own temp path
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

// Each child's text is written, as the delivery quotes it (scrubbed), to a
// fresh read-only file named by its task id, in a private directory the
// adapter creates; the delivery names the path under the report's header,
// entry and all.
func TestEachDelegatedResultIsSavedAsTheDeliveryQuotesItAndNamed(t *testing.T) {
	dir := filepath.Join(tempDir(t), "delegations")
	w := twoEntryWait(t,
		lib.ChildResult{ChildTaskID: childIDA, Addressee: "cluster", State: lib.StateCompleted, Text: "record one\nsealed"},
		lib.ChildResult{ChildTaskID: childIDB, Addressee: "cluster", State: lib.StateFailed, Text: "it failed"},
	)
	if errs := w.saveResults(dir, strings.ToUpper); len(errs) != 0 {
		t.Fatalf("saveResults: %v", errs)
	}
	info, err := os.Lstat(dir)
	if err != nil || !info.IsDir() || info.Mode().Perm() != 0o700 {
		t.Fatalf("the directory: %v %v", info, err)
	}
	for id, want := range map[string]string{childIDA: "RECORD ONE\nSEALED", childIDB: "IT FAILED"} {
		path := filepath.Join(dir, id+delegationFileSuffix)
		if got := readFile(t, path); got != want {
			t.Errorf("%s = %q, want %q", path, got, want)
		}
		if fi, err := os.Lstat(path); err != nil || fi.Mode().Perm() != 0o400 || !fi.Mode().IsRegular() {
			t.Errorf("%s mode: %v %v", path, fi, err)
		}
	}
	got := w.childDelivery(strings.ToUpper, 0)
	for _, want := range []string{
		"Report 1 of 2 (entry 1, task " + childIDA + ", from cluster, state completed):\nSaved verbatim to " + filepath.Join(dir, childIDA+".txt") + "\n> RECORD ONE\n> SEALED",
		"Report 2 of 2 (entry 2, task " + childIDB + ", from cluster, state failed):\nSaved verbatim to " + filepath.Join(dir, childIDB+".txt") + "\n> IT FAILED",
	} {
		if !strings.Contains(got, want) {
			t.Errorf("the delivery lacks %q:\n%s", want, got)
		}
	}
}

// A file holds no more than the turn: the child-result cap cuts it as it
// cuts the quote.
func TestASavedResultIsCutToTheChildResultCap(t *testing.T) {
	dir := tempDir(t)
	long := strings.Repeat("a", lib.ChildResultTextCap+100)
	w := newChildWait(lib.DelegateRequest{Addressee: "cluster", Text: "x"}, 1)
	w.add(lib.ChildResult{ChildTaskID: childIDA, Addressee: "cluster", State: lib.StateCompleted, Text: long})
	if errs := w.saveResults(dir, func(s string) string { return s }); len(errs) != 0 {
		t.Fatal(errs)
	}
	got := readFile(t, filepath.Join(dir, childIDA+".txt"))
	if want := truncate(long, lib.ChildResultTextCap); got != want || len(got) >= len(long) {
		t.Errorf("file is %d bytes, want the turn's cut text (%d bytes)", len(got), len(want))
	}
}

// Only a gateway task id names a file: anything else, a separator, a dot,
// upper case or another prefix included, gets no file and no path line, and
// nothing is written outside the directory.
func TestAChildIDOutsideTheCharsetNamesNoFile(t *testing.T) {
	for _, id := range []string{
		"child-1", "task-", "task-0123456", "task-../../etc/x", "task-0123456789abcdef/x", "task-0123456789ABCDEF",
		"task-0123456789abcdef.txt", "../task-0123456789abcdef", "task-0123456789abcdef\n", " task-0123456789abcdef",
		"task-" + strings.Repeat("a", 65),
	} {
		t.Run(id, func(t *testing.T) {
			root := tempDir(t)
			dir := filepath.Join(root, "delegations")
			w := newChildWait(lib.DelegateRequest{Addressee: "cluster", Text: "x"}, 1)
			w.add(lib.ChildResult{ChildTaskID: id, Addressee: "cluster", State: lib.StateCompleted, Text: "record"})
			if errs := w.saveResults(dir, func(s string) string { return s }); len(errs) != 1 {
				t.Errorf("errs = %v, want one refusal", errs)
			}
			if got := w.childDelivery(func(s string) string { return s }, 0); strings.Contains(got, "Saved verbatim") {
				t.Errorf("a path line for %q:\n%s", id, got)
			}
			var files []string
			_ = filepath.Walk(root, func(p string, info os.FileInfo, err error) error {
				if err == nil && !info.IsDir() {
					files = append(files, p)
				}
				return nil
			})
			if len(files) != 0 {
				t.Errorf("files written: %v", files)
			}
		})
	}
}

// A file already in a result's place, or a symlink there, is never written
// through: the result goes without a path line, and the existing file and
// the symlink's target are left as they were.
func TestAnExistingFileOrSymlinkIsNotWrittenThrough(t *testing.T) {
	dir := tempDir(t)
	target := filepath.Join(tempDir(t), "elsewhere")
	if err := os.WriteFile(target, []byte("untouched"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(target, filepath.Join(dir, childIDA+".txt")); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, childIDB+".txt"), []byte("planted"), 0o600); err != nil {
		t.Fatal(err)
	}
	w := twoEntryWait(t,
		lib.ChildResult{ChildTaskID: childIDA, Addressee: "cluster", State: lib.StateCompleted, Text: "real a"},
		lib.ChildResult{ChildTaskID: childIDB, Addressee: "cluster", State: lib.StateCompleted, Text: "real b"},
	)
	if errs := w.saveResults(dir, func(s string) string { return s }); len(errs) != 2 {
		t.Errorf("errs = %v, want two", errs)
	}
	if got := readFile(t, target); got != "untouched" {
		t.Errorf("the symlink's target = %q", got)
	}
	if got := readFile(t, filepath.Join(dir, childIDB+".txt")); got != "planted" {
		t.Errorf("the existing file = %q", got)
	}
	if got := w.childDelivery(func(s string) string { return s }, 0); strings.Contains(got, "Saved verbatim") {
		t.Errorf("a path line for a result not written:\n%s", got)
	}
}

// A directory that is a symlink or a file is refused whole.
func TestADelegationDirThatIsNotARealDirectoryIsRefused(t *testing.T) {
	root := tempDir(t)
	realDir := filepath.Join(root, "real")
	if err := os.Mkdir(realDir, 0o700); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(root, "link")
	if err := os.Symlink(realDir, link); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(root, "file")
	if err := os.WriteFile(file, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	for _, dir := range []string{link, file} {
		w := newChildWait(lib.DelegateRequest{Addressee: "cluster", Text: "x"}, 1)
		w.add(lib.ChildResult{ChildTaskID: childIDA, Addressee: "cluster", State: lib.StateCompleted, Text: "record"})
		if errs := w.saveResults(dir, func(s string) string { return s }); len(errs) != 1 {
			t.Errorf("%s: errs = %v, want the directory refused", dir, errs)
		}
		if got := w.childDelivery(func(s string) string { return s }, 0); strings.Contains(got, "Saved verbatim") {
			t.Errorf("%s: a path line:\n%s", dir, got)
		}
	}
	if entries, _ := os.ReadDir(realDir); len(entries) != 0 {
		t.Errorf("written through the symlinked directory: %v", entries)
	}
}

// A delivery built twice writes each file once, and names it both times; no
// directory writes nothing and names nothing; a not-started child has no id
// and so no file.
func TestSavingTwiceWritesOnceAndNoDirWritesNothing(t *testing.T) {
	dir := tempDir(t)
	w := newChildWait(lib.DelegateRequest{Tasks: []lib.DelegateTask{clusterEntry("a"), clusterEntry("b")}}, 1)
	w.add(lib.ChildResult{ChildTaskID: childIDA, Addressee: "cluster", State: lib.StateCompleted, Text: "a", Entry: 1})
	w.add(lib.ChildResult{Addressee: "cluster", State: lib.StateFailed, Text: "not started", Entry: 2})
	id := func(s string) string { return s }
	for range 2 {
		if errs := w.saveResults(dir, id); len(errs) != 0 {
			t.Fatalf("saveResults: %v", errs)
		}
		if got := w.childDelivery(id, 0); strings.Count(got, "Saved verbatim to ") != 1 {
			t.Errorf("want one path line:\n%s", got)
		}
	}
	if entries, _ := os.ReadDir(dir); len(entries) != 1 {
		t.Errorf("entries = %v, want the one started child", entries)
	}

	none := newChildWait(lib.DelegateRequest{Addressee: "cluster", Text: "x"}, 1)
	none.add(lib.ChildResult{ChildTaskID: childIDA, Addressee: "cluster", State: lib.StateCompleted, Text: "a"})
	if errs := none.saveResults("", id); errs != nil {
		t.Errorf("no dir: %v", errs)
	}
	if got := none.childDelivery(id, 0); strings.Contains(got, "Saved verbatim") {
		t.Errorf("no dir, but a path line:\n%s", got)
	}
}

// End to end: a dispatched parent with a delegation directory gets its
// child's result as a file named in the delivery turn.
func TestADispatchedParentGetsItsChildsResultAsAFile(t *testing.T) {
	url := startServer(t)
	c := testClient(t, url)
	const addressee, taskID = "auditor-file", "task-file-1"
	submit(t, c, addressee, taskID, "audit prod")
	p := newParentStub(t, nil, resultLine(t, "Audit: done."))
	cfg := parentConfig(url, taskID, addressee, p)
	cfg.DelegationResultDir = filepath.Join(tempDir(t), "delegations")
	done := runDispatched(context.Background(), cfg)
	p.armed(t)
	if reply := askDelegate(t, p.sock(), lib.DelegateRequest{Addressee: "cluster", Text: "audit prod"}); !reply.OK {
		t.Fatalf("delegate reply = %+v", reply)
	}
	p.delegated(t)
	const record = `{"record":"H4sIAAAAAAAA/6tWyk0tLk5MT1WyUlAqS8wpTVWqBQBXrJ1dGQAAAA=="}`
	sendChildEnd(t, c, addressee, taskID, childPart(t, lib.ChildResult{
		ChildTaskID: childIDA, Addressee: "cluster", State: lib.StateCompleted, Text: record,
	}))
	if out := waitOutcome(t, done, 45*time.Second); out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
	}
	path := filepath.Join(cfg.DelegationResultDir, childIDA+".txt")
	if got := readFile(t, path); got != record {
		t.Errorf("file = %q, want the child's text verbatim", got)
	}
	if got := p.delivery(t); !strings.Contains(got, "(task "+childIDA+", from cluster, state completed):\nSaved verbatim to "+path+"\n> "+record) {
		t.Errorf("the delivery doesn't name the file:\n%s", got)
	}
}

// A symlink anywhere on the directory's path is refused, a parent included:
// nothing is written where it points.
func TestASymlinkedParentOfTheDelegationDirIsRefused(t *testing.T) {
	root := tempDir(t)
	elsewhere := filepath.Join(root, "elsewhere")
	if err := os.Mkdir(elsewhere, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(elsewhere, filepath.Join(root, "scratch")); err != nil {
		t.Fatal(err)
	}
	w := newChildWait(lib.DelegateRequest{Addressee: "cluster", Text: "x"}, 1)
	w.add(lib.ChildResult{ChildTaskID: childIDA, Addressee: "cluster", State: lib.StateCompleted, Text: "record"})
	if errs := w.saveResults(filepath.Join(root, "scratch", "delegations"), func(s string) string { return s }); len(errs) != 1 {
		t.Errorf("errs = %v, want the path refused", errs)
	}
	if entries, _ := os.ReadDir(elsewhere); len(entries) != 0 {
		t.Errorf("written through the symlinked parent: %v", entries)
	}
	if got := w.childDelivery(func(s string) string { return s }, 0); strings.Contains(got, "Saved verbatim") {
		t.Errorf("a path line:\n%s", got)
	}
}

// An existing directory that grants group or others anything is refused, and
// so is a path that isn't clean and absolute.
func TestADelegationDirThatIsNotPrivateOrNotCleanIsRefused(t *testing.T) {
	root := tempDir(t)
	open := filepath.Join(root, "open")
	if err := os.Mkdir(open, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(open, 0o777); err != nil { // #nosec G302 -- the case under test
		t.Fatal(err)
	}
	for _, dir := range []string{open, "relative/delegations", root + "/./delegations", root + "/delegations\nx"} {
		w := newChildWait(lib.DelegateRequest{Addressee: "cluster", Text: "x"}, 1)
		w.add(lib.ChildResult{ChildTaskID: childIDA, Addressee: "cluster", State: lib.StateCompleted, Text: "record"})
		if errs := w.saveResults(dir, func(s string) string { return s }); len(errs) != 1 {
			t.Errorf("%q: errs = %v, want it refused", dir, errs)
		}
		if got := w.childDelivery(func(s string) string { return s }, 0); strings.Contains(got, "Saved verbatim") {
			t.Errorf("%q: a path line:\n%s", dir, got)
		}
	}
	if entries, _ := os.ReadDir(open); len(entries) != 0 {
		t.Errorf("written into the open directory: %v", entries)
	}
}

// Two ends naming one child get one file, the first's; the second report has
// no path line, so no line names bytes its own report doesn't carry.
func TestASecondEndNamingTheSameChildGetsNoPathLine(t *testing.T) {
	dir := tempDir(t)
	w := twoEntryWait(t,
		lib.ChildResult{ChildTaskID: childIDA, Addressee: "cluster", State: lib.StateCompleted, Text: "FIRST"},
		lib.ChildResult{ChildTaskID: childIDA, Addressee: "cluster", State: lib.StateCompleted, Text: "SECOND"},
	)
	if errs := w.saveResults(dir, func(s string) string { return s }); len(errs) != 1 {
		t.Errorf("errs = %v, want the second refused", errs)
	}
	got := w.childDelivery(func(s string) string { return s }, 0)
	if strings.Count(got, "Saved verbatim to ") != 1 || !strings.Contains(got, "Saved verbatim to "+filepath.Join(dir, childIDA+".txt")+"\n> FIRST") {
		t.Errorf("want one path line, on the first report:\n%s", got)
	}
	if f := readFile(t, filepath.Join(dir, childIDA+".txt")); f != "FIRST" {
		t.Errorf("file = %q", f)
	}
}

// The file is cut before it is scrubbed, as the turn is: a scrub that grows
// the text still writes the turn's bytes.
func TestASavedResultIsCutThenScrubbedAsTheTurnIs(t *testing.T) {
	dir := tempDir(t)
	long := strings.Repeat("a", lib.ChildResultTextCap+100)
	grow := func(s string) string { return strings.ReplaceAll(s, "a", "aa") }
	w := newChildWait(lib.DelegateRequest{Addressee: "cluster", Text: "x"}, 1)
	w.add(lib.ChildResult{ChildTaskID: childIDA, Addressee: "cluster", State: lib.StateCompleted, Text: long})
	if errs := w.saveResults(dir, grow); len(errs) != 0 {
		t.Fatal(errs)
	}
	if got, want := readFile(t, filepath.Join(dir, childIDA+".txt")), grow(truncate(long, lib.ChildResultTextCap)); got != want {
		t.Errorf("file is %d bytes, want the turn's %d", len(got), len(want))
	}
}
