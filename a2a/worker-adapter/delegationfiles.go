package workeradapter

// Delegated results as files (#8359). A parent that hands a child's record
// to a collector would otherwise retype it from the delivery turn, and a
// model can't retype kilobytes of opaque text verbatim. So when the wait
// settles, each child's text, exactly as the delivery quotes it (cut to
// lib.ChildResultTextCap and scrubbed), is also written to
// <dir>/<child task id>.txt, and the delivery names the path under the
// report's header. The file adds no authority: it holds what the model
// already reads. The collectors still check each record's seal.
//
// The filename is the gateway-issued child task id, held to
// delegationFileID; anything else gets no file. The directory is created
// private, and one that is a symlink or not a directory is refused. Each file
// is created fresh (O_EXCL), without following a symlink, read-only. The
// profile worker's after-task reset empties the scratch mount, files
// included. A report with no file gets no path line, which is also what a
// worker without this change gives: the prompts read a missing line as a
// report they can't pass on.

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"syscall"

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
)

// delegationFileID is the only shape a child task id may have to name a
// file: the gateway's "task-" and lowercase hex (lib.NewTaskID and the
// gateway's own minting). No separator, dot or other character passes.
var delegationFileID = regexp.MustCompile(`^task-[0-9a-f]{8,64}$`)

// delegationDir makes sure dir is a real directory the adapter can write
// into: created private when absent, refused when it is a symlink or
// anything but a directory.
func delegationDir(dir string) error {
	info, err := os.Lstat(dir)
	if errors.Is(err, fs.ErrNotExist) {
		if err := os.Mkdir(dir, delegationDirMode); err != nil {
			return err
		}
		info, err = os.Lstat(dir)
	}
	if err != nil {
		return err
	}
	if !info.IsDir() {
		return fmt.Errorf("%s is not a directory", dir)
	}
	return nil
}

// writeDelegationFile writes text to a fresh file for child under dir and
// returns its path. It refuses a child id outside delegationFileID, a file
// that already exists, and a symlink in the file's place.
func writeDelegationFile(dir, child, text string) (string, error) {
	if !delegationFileID.MatchString(child) {
		return "", fmt.Errorf("child task id %q can't name a file", child)
	}
	path := filepath.Join(dir, child+delegationFileSuffix)
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL|syscall.O_NOFOLLOW, delegationFileMode) // #nosec G304 -- path is dir and a child id held to delegationFileID
	if err != nil {
		return "", err
	}
	if _, err := f.WriteString(text); err != nil {
		_ = f.Close()
		_ = os.Remove(path)
		return "", err
	}
	if err := f.Close(); err != nil {
		_ = os.Remove(path)
		return "", err
	}
	return path, nil
}

// saveResults writes each counted end that has a child task id and no file
// yet to dir, as the delivery quotes it (truncate, then scrub). A child
// written once isn't written again, so a delivery built twice writes once.
// Empty dir writes nothing. It returns the failures, for the log; a failed
// child just gets no path line.
func (w *childWait) saveResults(dir string, scrub func(string) string) []error {
	if dir == "" || len(w.got) == 0 {
		return nil
	}
	if w.files == nil {
		w.files = map[string]string{}
	}
	if err := delegationDir(dir); err != nil {
		return []error{err}
	}
	var errs []error
	for _, c := range w.got {
		if c.ChildTaskID == "" {
			continue
		}
		if _, done := w.files[c.ChildTaskID]; done {
			continue
		}
		path, err := writeDelegationFile(dir, c.ChildTaskID, scrub(truncate(c.Text, lib.ChildResultTextCap)))
		if err != nil {
			errs = append(errs, err)
			w.files[c.ChildTaskID] = ""
			continue
		}
		w.files[c.ChildTaskID] = path
	}
	return errs
}
