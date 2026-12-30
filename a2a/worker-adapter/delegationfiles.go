package workeradapter

// Delegated results as files (#8359). A parent that hands a child's record
// to a collector would otherwise retype it from the delivery turn, and a
// model can't retype kilobytes of opaque text verbatim. So when the wait
// settles, each child's text as the delivery quotes it, before the "> "
// prefixes (cut to lib.ChildResultTextCap, then scrubbed), is also written to
// <dir>/<child task id>.txt, and the delivery names the path under the
// report's header. The file adds no authority: it holds what the model
// already reads. The collectors still check each record's seal.
//
// An end carrying the child's whole record (lib.ChildResult.Record, #9795)
// also gets <id>.record beside it, written first: more than the turn shows,
// since the turn quotes the text's capped record, but only what the child's
// worker and the gateway relayed unchanged by their scrubs, and this
// worker's scrub would not change. A refused record gets <id>.record-refused
// with the reason instead (saveRecord).
//
// The filename is the gateway-issued child task id, held to
// delegationFileID; anything else gets no file. The directory is reached
// without following a symlink at any component, created private when
// absent, and refused unless it is the worker's own and private. Each file
// is created fresh through the directory's descriptor (O_EXCL), read-only. The
// profile worker's after-task reset empties the scratch mount, files
// included. A report with no file gets no path line, which is also what a
// worker without this change gives: the prompts read a missing line as a
// report they can't pass on.

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"unicode"

	"golang.org/x/sys/unix"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	// EnvDelegationResultDir overrides where a profile worker writes its
	// delegated results; DefaultDelegationResultDir is the default, on the
	// scratch mount the worker empties after every task.
	EnvDelegationResultDir     = "A2A_DELEGATION_RESULT_DIR"
	DefaultDelegationResultDir = "/scratch/delegations"

	// delegationFileMode is a written result's mode: read-only, the
	// worker's own.
	delegationFileMode = 0o400
	// delegationDirMode is the directory's mode when the adapter creates it.
	delegationDirMode = 0o700
	// delegationFileSuffix ends each result's filename.
	delegationFileSuffix = ".txt"

	// childReportFile is the line under a report's header naming its file.
	// The path is the directory and a task id held to delegationFileID, so
	// it carries no line of its own.
	childReportFile = "Saved verbatim to %s"
	// childReportNotSaved is the line under a report's header when the text
	// the delivery quotes is not the child's, so no file is written: a
	// "Saved verbatim" line would be false, and a sealed record in it would
	// not verify. It names why and carries none of the text.
	childReportNotSaved = "Not saved to a file: %s, so this is not the child's exact text"
	// unsavedCut and unsavedScrubbed are childReportNotSaved's reasons.
	unsavedCut      = "it was cut at the result size cap"
	unsavedScrubbed = "the secret scrub replaced part of it"
)

// delegationFileID is the only shape a child task id may have to name a
// file: the gateway's "task-" and lowercase hex (lib.NewTaskID and the
// gateway's own minting). No separator, dot or other character passes.
var delegationFileID = regexp.MustCompile(`^task-[0-9a-f]{8,64}$`)

// openDelegationDir opens dir, which must be a clean absolute path, without
// following a symlink at any component: each is opened from its parent's
// descriptor with O_NOFOLLOW, so a symlinked /scratch, a symlinked
// directory, or a swap between the check and the write is never followed.
// The last component is created private when absent. The directory must be
// the worker's own and grant nothing to group or others. The returned
// descriptor is what the files are created through.
func openDelegationDir(dir string) (int, error) {
	return openPrivateDir(dir, true)
}

// openPrivateDir opens dir as openDelegationDir describes, creating the last
// component only when create is set: a reader (readDelegateTaskFile) never
// makes the directory it reads from.
func openPrivateDir(dir string, create bool) (int, error) {
	if !filepath.IsAbs(dir) || filepath.Clean(dir) != dir || strings.ContainsFunc(dir, unicode.IsControl) {
		return -1, fmt.Errorf("delegation directory %q is not a clean absolute path", dir)
	}
	const flags = unix.O_RDONLY | unix.O_DIRECTORY | unix.O_NOFOLLOW | unix.O_CLOEXEC
	fd, err := unix.Open("/", flags, 0)
	if err != nil {
		return -1, err
	}
	parts := strings.Split(strings.TrimPrefix(dir, "/"), "/")
	for i, name := range parts {
		next, err := unix.Openat(fd, name, flags, 0)
		if create && errors.Is(err, unix.ENOENT) && i == len(parts)-1 {
			if err = unix.Mkdirat(fd, name, delegationDirMode); err == nil {
				next, err = unix.Openat(fd, name, flags, 0)
			}
		}
		_ = unix.Close(fd)
		if err != nil {
			return -1, fmt.Errorf("delegation directory %s: %w", dir, err)
		}
		fd = next
	}
	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		_ = unix.Close(fd)
		return -1, err
	}
	if int(st.Uid) != os.Geteuid() || st.Mode&0o077 != 0 {
		_ = unix.Close(fd)
		return -1, fmt.Errorf("delegation directory %s is not the worker's own private directory", dir)
	}
	return fd, nil
}

// writeDelegationFile writes text to a fresh file for child in the directory
// dirfd names, and returns the file's path under dir. It refuses a child id
// outside delegationFileID and any name that already exists, a symlink
// included (O_EXCL, and O_NOFOLLOW besides).
func writeDelegationFile(dirfd int, dir, child, text string) (string, error) {
	return writeDelegationFileAs(dirfd, dir, child, delegationFileSuffix, text)
}

// writeDelegationFileAs is writeDelegationFile with the name's suffix.
func writeDelegationFileAs(dirfd int, dir, child, suffix, text string) (string, error) {
	if !delegationFileID.MatchString(child) {
		return "", fmt.Errorf("child task id %q can't name a file", child)
	}
	name := child + suffix
	fd, err := unix.Openat(dirfd, name, unix.O_WRONLY|unix.O_CREAT|unix.O_EXCL|unix.O_NOFOLLOW|unix.O_CLOEXEC, delegationFileMode)
	if err != nil {
		return "", fmt.Errorf("%s: %w", name, err)
	}
	f := os.NewFile(uintptr(fd), name) // #nosec G115 -- a descriptor Openat just returned
	_, werr := f.WriteString(text)
	cerr := f.Close()
	if err := errors.Join(werr, cerr); err != nil {
		_ = unix.Unlinkat(dirfd, name, 0)
		return "", err
	}
	return filepath.Join(dir, name), nil
}

// saveResults writes each counted end that has a child task id and no file
// yet, as the delivery quotes it (cut, then scrubbed), when that is the
// child's text byte for byte. An end the cap cut or the scrub changed gets no
// file and a reason in unsaved, and an error naming the child and the reason
// (never the text) for the log. Each end is keyed on
// its entry and child, so a delivery built twice writes once, and a second
// end naming a child already written gets no file of its own (O_EXCL): no
// path line ever names bytes another end's report carries. Empty dir writes
// nothing. It returns the failures, for the log; an end that fails just gets
// no path line. Each end's record file, or its refusal, is written before its
// result file (saveRecord).
func (w *childWait) saveResults(dir string, scrub func(string) string) []error {
	if dir == "" || len(w.got) == 0 {
		return nil
	}
	if w.files == nil {
		w.files = map[fileKey]string{}
	}
	if w.unsaved == nil {
		w.unsaved = map[fileKey]string{}
	}
	var todo []lib.ChildResult
	for _, c := range w.got {
		if _, done := w.files[fileKeyOf(c)]; !done && c.ChildTaskID != "" {
			todo = append(todo, c)
		}
	}
	if len(todo) == 0 {
		return nil
	}
	dirfd, err := openDelegationDir(dir)
	if err != nil {
		for _, c := range todo {
			w.files[fileKeyOf(c)] = ""
		}
		return []error{err}
	}
	defer func() { _ = unix.Close(dirfd) }()
	var errs []error
	for _, c := range todo {
		cut := truncate(c.Text, lib.ChildResultTextCap)
		text := scrub(cut)
		why := ""
		switch {
		case cut != c.Text:
			why = unsavedCut
		case text != cut:
			why = unsavedScrubbed
		}
		if why != "" {
			w.files[fileKeyOf(c)] = ""
			w.unsaved[fileKeyOf(c)] = why
			errs = append(errs, fmt.Errorf("child %s: %s", c.ChildTaskID, why))
			continue
		}
		// The record artifact first: a refusal that can't be saved leaves
		// the end no file at all, never one read as the text route without
		// the refusal's limitation.
		if refusing, err := saveRecord(dirfd, dir, c, scrub); err != nil {
			errs = append(errs, err)
			if refusing {
				w.files[fileKeyOf(c)] = ""
				continue
			}
		}
		path, err := writeDelegationFile(dirfd, dir, c.ChildTaskID, text)
		if err != nil {
			errs = append(errs, err)
		}
		w.files[fileKeyOf(c)] = path
	}
	return errs
}

// The record artifact's files beside a child's <id>.txt (#9795): the
// record, or why it was refused. The fleet-audit assemble reads the record
// in place of the text's capped copy, and on a refusal reads the text's
// capped record with a fixed limitation saying the whole record was refused.
const (
	delegationRecordSuffix        = ".record"
	delegationRecordRefusedSuffix = ".record-refused"
	recordRefusedByParentScrub    = "the parent worker's secret scrub changed it"
)

// saveRecord writes end c's record artifact beside its result, at the same
// mode and with the same checks: <id>.record when the scrub leaves it as it
// is, else <id>.record-refused naming why, as also when the gateway refused
// it (ChildResult.RecordRefused). An end with neither writes nothing. It
// reports whether it was writing a refusal.
func saveRecord(dirfd int, dir string, c lib.ChildResult, scrub func(string) string) (bool, error) {
	why := c.RecordRefused
	if why == "" && len(c.Record) > 0 && scrub(string(c.Record)) != string(c.Record) {
		why = recordRefusedByParentScrub
	}
	var err error
	switch {
	case why != "":
		_, err = writeDelegationFileAs(dirfd, dir, c.ChildTaskID, delegationRecordRefusedSuffix, scrub(why)+"\n")
	case len(c.Record) > 0:
		_, err = writeDelegationFileAs(dirfd, dir, c.ChildTaskID, delegationRecordSuffix, string(c.Record))
	}
	return why != "", err
}

// fileKey is one end's key in childWait.files: its entry and its child.
type fileKey struct {
	entry int
	child string
}

func fileKeyOf(c lib.ChildResult) fileKey { return fileKey{c.Entry, c.ChildTaskID} }

// fileOf is the path written for end c, or "" when none was.
func (w *childWait) fileOf(c lib.ChildResult) string { return w.files[fileKeyOf(c)] }
