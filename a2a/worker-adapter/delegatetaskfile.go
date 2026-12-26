package workeradapter

// A delegated task's text from a file (#8843, #9058). A parent that hands each
// child a long opaque text (the upgrade retrospective's per-cluster state
// slice, up to 12 KiB) would otherwise generate it token by token inside one
// function call. On the worker's model route a function call's arguments
// arrive whole, so nothing streams while the model writes them, and a call
// carrying several slices can outlast the gateway proxy's idle bound. It also
// asks the model to copy kilobytes of opaque text exactly, which #8365 stopped
// asking on the other hop. So a collector writes each child's task text to a
// file in one directory, and the call names the file (text_file) instead of
// carrying the text. This process reads the file once, when the call arrives,
// and forwards the text in the entry's place. The request the adapter
// validates and publishes, the gateway and the child are unchanged: the child
// gets the text it would have got inline.
//
// The file adds no authority: it holds text the model could have put in the
// call. What it must not become is a way to forward some other file the pod
// can read, such as a mounted credential. So only a file directly inside the
// one task directory is read. The path must be that directory joined with a
// plain name; the directory is reached without following a symlink at any
// component and must be the worker's own and private; the file is opened
// with O_NOFOLLOW, must be a regular file the worker owns, and is read up to
// lib.DelegateTextCap and no further. Anything else refuses the call, and a
// refused call forwards nothing, so nothing is published.

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"

	"golang.org/x/sys/unix"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	// EnvDelegateTaskDir overrides the one directory a delegate call's
	// text_file may name; DefaultDelegateTaskDir is the default, on the
	// scratch mount the worker empties after every task. The adapter names
	// it to a delegating turn's tool children (withDelegateTaskDirEnv), and
	// the fleet-audit collectors write there when it is set
	// (upgrade_retrospective.py, DELEGATE_TASK_DIR_ENV).
	EnvDelegateTaskDir     = "A2A_DELEGATE_TASK_DIR"
	DefaultDelegateTaskDir = "/scratch/delegate-tasks"
)

// delegateTaskFileName is the only shape a task file's name may have: a
// plain name ending .task, with no separator, so it can name nothing outside
// the directory.
var delegateTaskFileName = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.task$`)

// The refusals of a text_file. Each names what was wrong, never the file's
// contents.
const (
	refuseTextAndFile    = "send either text or text_file, not both"
	refuseTaskFilePath   = "text_file must name a .task file directly in %s"
	refuseTaskFileOpen   = "text_file %s can't be read: %v"
	refuseTaskFileKind   = "text_file %s is not a regular file of this worker's"
	refuseTaskFileSize   = "text_file %s is over %d bytes, too long for a delegation"
	refuseTaskFileText   = "text_file %s is not text"
	refuseTaskFileDirMsg = "the task directory can't be used: %v"
	refuseBatchTooLong   = "a batch of %d tasks is over the most a delegation takes, %d"
)

// withDelegateTaskDirEnv is env with the task directory named, for a turn
// whose delegate tool takes text_file. The name is the capability: a
// collector writes task files only when it is set (upgrade_retrospective.py,
// DELEGATE_TASK_DIR_ENV), and the worker adapter that sets it ships in the
// same image as the collector, so a collector never names a form the tool
// doesn't read, whatever operator rendered the prompt. An older adapter sets
// nothing, and the same collector prints its task text inline.
//
// A pod with no place for the directory (no scratch mount: only a profile
// worker has one) is told nothing, so its collectors print inline rather
// than fail to write.
func withDelegateTaskDirEnv(env []string, dir string) []string {
	env = withoutDelegateTaskDirEnv(env)
	if fi, err := os.Stat(filepath.Dir(dir)); err != nil || !fi.IsDir() {
		return env
	}
	return append(slices.Clone(env), EnvDelegateTaskDir+"="+dir)
}

// withoutDelegateTaskDirEnv is env with no task directory named, for a
// turn whose tool children must not write task files.
func withoutDelegateTaskDirEnv(env []string) []string {
	if env == nil {
		env = os.Environ()
	}
	return slices.DeleteFunc(slices.Clone(env), func(kv string) bool {
		return strings.HasPrefix(kv, EnvDelegateTaskDir+"=")
	})
}

// turnDelegateTaskDir is the task directory for one delegating turn. A pod
// that runs one task gets delegateTaskDir(), emptied with the scratch mount
// after the task. A reused pod runs every turn of its conversation, and two
// turns can have different requesters, so each turn gets a directory of its
// own beside that one, its name with a random suffix, the way its delegate
// socket does (taskDelegateSocket): a task file an earlier turn's collector
// wrote is not in the directory this turn's tool reads.
func turnDelegateTaskDir(reused bool) (string, error) {
	base := delegateTaskDir()
	if !reused {
		return base, nil
	}
	suffix := make([]byte, taskSocketSuffixBytes)
	if _, err := rand.Read(suffix); err != nil {
		return "", fmt.Errorf("delegate task directory name: %w", err)
	}
	return base + "-" + hex.EncodeToString(suffix), nil
}

// delegateTaskDir is the directory a text_file may name.
func delegateTaskDir() string {
	if d := os.Getenv(EnvDelegateTaskDir); d != "" {
		return d
	}
	return DefaultDelegateTaskDir
}

// delegateCall is a delegate tool call as the model sends it: the request's
// fields, with text_file beside text in the single shape and in each entry.
// It never leaves this process; expandDelegateCall turns it into the
// lib.DelegateRequest the adapter reads.
type delegateCall struct {
	Addressee  string             `json:"addressee,omitempty"`
	Text       string             `json:"text,omitempty"`
	TextFile   string             `json:"text_file,omitempty"`
	Script     string             `json:"script,omitempty"`
	Parameters map[string]string  `json:"parameters,omitempty"`
	Tasks      []delegateCallTask `json:"tasks,omitempty"`
}

type delegateCallTask struct {
	Addressee  string            `json:"addressee"`
	Text       string            `json:"text"`
	TextFile   string            `json:"text_file,omitempty"`
	Script     string            `json:"script,omitempty"`
	Parameters map[string]string `json:"parameters,omitempty"`
}

// expandedFile is one text_file read, for the log: the file's name and size,
// never its text.
type expandedFile struct {
	Name  string
	Bytes int
}

// expandDelegateCall is the request the call asks for, each text_file read
// in its entry's text. Any refusal returns an error and no request.
func expandDelegateCall(call delegateCall, dir string) (lib.DelegateRequest, []expandedFile, error) {
	var read []expandedFile
	text := func(inline, file string) (string, error) {
		if file == "" {
			return inline, nil
		}
		if inline != "" {
			return "", errors.New(refuseTextAndFile)
		}
		t, err := readDelegateTaskFile(dir, file)
		if err != nil {
			return "", err
		}
		read = append(read, expandedFile{Name: filepath.Base(file), Bytes: len(t)})
		return t, nil
	}
	// A batch longer than any reader takes is refused downstream; read none
	// of its files, nor the single shape's, first.
	if len(call.Tasks) > lib.DelegateBatchReadMax {
		return lib.DelegateRequest{}, nil, fmt.Errorf(refuseBatchTooLong, len(call.Tasks), lib.DelegateBatchReadMax)
	}
	// A script is carried as sent, so the adapter refuses it on the model's
	// path (validateDelegate) as it would the same call inline.
	req := lib.DelegateRequest{Addressee: call.Addressee, Script: call.Script, Parameters: call.Parameters}
	t, err := text(call.Text, call.TextFile)
	if err != nil {
		return lib.DelegateRequest{}, nil, err
	}
	req.Text = t
	if call.Tasks != nil {
		req.Tasks = make([]lib.DelegateTask, 0, len(call.Tasks))
		for i, e := range call.Tasks {
			t, err := text(e.Text, e.TextFile)
			if err != nil {
				return lib.DelegateRequest{}, nil, fmt.Errorf(batchEntryRefusal, i+1, err.Error())
			}
			req.Tasks = append(req.Tasks, lib.DelegateTask{Addressee: e.Addressee, Text: t, Script: e.Script, Parameters: e.Parameters})
		}
	}
	return req, read, nil
}

// readDelegateTaskFile is the text of the task file path names, read once.
// path must be dir joined with a name delegateTaskFileName admits; dir is
// opened without following a symlink and must be the worker's own private
// directory; the file is opened without following a symlink or blocking, and
// must be a regular file the worker owns, of at most lib.DelegateTextCap
// bytes of UTF-8.
func readDelegateTaskFile(dir, path string) (string, error) {
	name := filepath.Base(path)
	if !filepath.IsAbs(path) || filepath.Clean(path) != path || filepath.Dir(path) != dir || !delegateTaskFileName.MatchString(name) {
		return "", fmt.Errorf(refuseTaskFilePath, dir)
	}
	dirfd, err := openPrivateDir(dir, false)
	if err != nil {
		return "", fmt.Errorf(refuseTaskFileDirMsg, err)
	}
	defer unix.Close(dirfd)
	fd, err := unix.Openat(dirfd, name, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK|unix.O_CLOEXEC, 0)
	if err != nil {
		return "", fmt.Errorf(refuseTaskFileOpen, name, err)
	}
	f := os.NewFile(uintptr(fd), path)
	defer f.Close()
	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		return "", fmt.Errorf(refuseTaskFileOpen, name, err)
	}
	// One link: a hard link the turn made to some other file of the
	// worker's on this mount, such as a child's result, is refused rather
	// than forwarded as a task. A file the turn moved in with rename keeps
	// its one link and is read: it is still the worker's own regular file on
	// this mount, read up to lib.DelegateTextCap of UTF-8, which is text the
	// turn could have put in the call itself. A credential mounted from a
	// Secret is on a mount of its own, which neither a link nor a rename
	// crosses.
	if st.Mode&unix.S_IFMT != unix.S_IFREG || int(st.Uid) != os.Geteuid() || st.Nlink != 1 {
		return "", fmt.Errorf(refuseTaskFileKind, name)
	}
	data, over, err := readTaskText(f)
	if err != nil {
		return "", fmt.Errorf(refuseTaskFileOpen, name, err)
	}
	if over {
		return "", fmt.Errorf(refuseTaskFileSize, name, lib.DelegateTextCap)
	}
	if !utf8.Valid(data) || strings.ContainsRune(string(data), 0) {
		return "", fmt.Errorf(refuseTaskFileText, name)
	}
	return string(data), nil
}

// readTaskText reads r up to lib.DelegateTextCap bytes and one more, and
// reports a longer text as over: the cap holds on what is read, never on a
// size the file could outgrow, and a file far over it costs one byte past
// the cap to refuse, not its whole length in memory.
func readTaskText(r io.Reader) ([]byte, bool, error) {
	data, err := io.ReadAll(io.LimitReader(r, lib.DelegateTextCap+1))
	if err != nil {
		return nil, false, err
	}
	return data, len(data) > lib.DelegateTextCap, nil
}
