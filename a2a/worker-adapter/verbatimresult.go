package workeradapter

// Verbatim collector records (#5620). A fleet-audit child runs one collector
// command and returns the record line it prints, a sealed record its parent
// merges (the fleet-audit seal also prints its record file's digest line). Its model relays that line in its own reply, and a model can't
// retype kilobytes of opaque text verbatim: live runs saw the line dropped,
// and changed inside so it no longer decoded. The parent's worker already
// saves each child's end as it arrives (delegationfiles.go); this is the
// child's half. When a delegated child's harness runs a command on the
// allowlist, the worker takes the record line from that call's own stdout and
// returns it at the head of the child's result, with the model's text after
// it. Every record-shaped line in a child's model text is replaced, whether or
// not an allowlisted command ran (#10252), so the model's relay can't drop or
// change the line on its way to the parent, nor stand in for it.
//
// The allowlist is a file in the worker image, beside the collector scripts
// (DefaultVerbatimResultsFile): root-owned under lib.ScriptRoot, held to the
// script mode's file check, so neither the task's prompt nor the agent can
// add a command to it. Each entry names a script, the flag that makes it print
// a record, the record line's prefix and, optionally, an args pattern its
// arguments must match whole; no two entries share a prefix. A command
// qualifies only when it is
// `python3 <script> <args...>`, the flag among the args, every arg a plain
// token with no quote, expansion, redirect or separator, and nothing after it
// but, optionally, one quoted-delimiter heredoc that feeds its stdin. Any
// other command, a prompt naming another script included, returns no record:
// the child's result is the model's text with its record-shaped lines
// replaced.
//
// An entry may also name the fixed file its command writes the whole record
// to (VerbatimCommand.File, #9795), for a record over what the result's text
// carries. After a qualifying call whose stdout printed the record and the
// file's digest line, the worker reads that one file once, with the checks
// recordFile lists, and keeps it only when those bytes hash to the digest;
// the adapter publishes it as the record artifact (lib.ArtifactRecord) when
// the scrub would leave it as it is, and a content-free refusal part in its
// place when it wouldn't (publishRecord). That guards against a stale or
// mismatched file. Any other outcome attaches nothing, and the parent reads
// the result's capped record as before.
//
// This guards against relay corruption, not a hostile agent: the agent runs
// in the same pod with a writable home, and could make an allowlisted command
// print what it likes, as it could always write any line in its own reply.
// The collector's seal is a digest, not a signature, either way.
//
// The result's record is text the child's own tool printed and the model
// already read. The result still goes through the child's scrub
// (publishResult), and the parent's delivery still cuts it at
// lib.ChildResultTextCap and scrubs it before it saves the file or shows it
// (childwait.go, delegationfiles.go). The record artifact carries more, up
// to lib.ChildRecordCap, from a file the model may not have read whole, and
// is not cut: it reaches the parent only when neither the child's worker's
// scrub, nor the gateway's, nor the parent's would change it. The collectors
// still check each record's seal, slice and cluster.

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"

	"golang.org/x/sys/unix"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	// EnvVerbatimResultsFile overrides where a profile worker reads its
	// verbatim-record allowlist; DefaultVerbatimResultsFile is the image's.
	EnvVerbatimResultsFile     = "A2A_VERBATIM_RESULTS_FILE"
	DefaultVerbatimResultsFile = lib.ScriptRoot + "fleet-audit/verbatim-results.json"

	// verbatimResultsMaxBytes bounds the allowlist file.
	verbatimResultsMaxBytes = 16 << 10
	// verbatimMaxEntries bounds its entries.
	verbatimMaxEntries = 32

	// verbatimBashTool is core-agent's shell tool, the one a collector runs
	// through.
	verbatimBashTool = "bash"
	// verbatimTruncatedMark is in the marker core-agent writes into a tool
	// output it cut: appended after a kept head (pkg/tools.Truncate), or,
	// for bash since core-agent v3.3.1, as the first line before a kept
	// tail (pkg/tools.truncateTail). It is a line of its own in both forms,
	// so it is matched only at the start of stdout or after a newline: a
	// record that quotes the text inside its JSON is not a cut output. A cut
	// stdout's record is not the collector's whole line.
	verbatimTruncatedMark = "... [truncated by core-agent:"

	// verbatimNote follows the record the worker returns.
	verbatimNote = "The line above is the collector's record as its command printed it, returned by the worker. The model's own reply follows."
	// verbatimNone is the result's head when an allowlisted command ran but
	// its last run gave no record to return.
	verbatimNone = "No record: the collector command's last run printed no single whole record line, so the worker returned none. The model's own reply follows."
	// verbatimDropped replaces a record-shaped line in the model's reply.
	verbatimDropped = "[a record line in the model's reply, dropped: only the worker returns a record]"

	// verbatimFileDigestSuffix makes an entry's file digest line prefix from
	// its record prefix's word: FLEET_AUDIT_RECORD_FILE sha256:<hex> (#9795).
	verbatimFileDigestSuffix = "_FILE sha256:"
)

var (
	// verbatimFlag and verbatimPrefix are an entry's shapes.
	verbatimFlag   = regexp.MustCompile(`^--[a-z][a-z0-9-]*$`)
	verbatimPrefix = regexp.MustCompile(`^[A-Z][A-Z0-9_]{3,63} $`)
	// verbatimToken is an argument that the shell takes as itself: no quote,
	// expansion, glob, redirect, separator or escape.
	verbatimToken = regexp.MustCompile(`^[A-Za-z0-9_./=:,@%+-]+$`)
	// verbatimHeredoc is a quoted-delimiter heredoc's opener as the last
	// argument: its body is taken literally.
	verbatimHeredoc = regexp.MustCompile(`^<<'([A-Z][A-Z0-9_]{0,31})'$`)
	// verbatimFile is an entry's record file: one fixed name in /tmp.
	verbatimFile = regexp.MustCompile(`^/tmp/[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$`)
	// verbatimDigest is a file digest line's hex.
	verbatimDigest = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

// VerbatimCommand is one allowlist entry. Args, when set, is a regular
// expression the command's arguments after the script, joined by single
// spaces, must match whole: an entry with it qualifies one exact command
// form, so an appended argument takes a command off the allowlist.
//
// File, when set, is the fixed path the command writes its whole record to
// (#9795), which Args must name: after a qualifying call that printed a
// record and the file's digest line, the worker reads that one path and
// attaches it as the record artifact (recordFile). The path is the
// allowlist's, never the command's, so nothing the model writes names
// which file is read.
type VerbatimCommand struct {
	Script string `json:"script"`
	Flag   string `json:"flag"`
	Prefix string `json:"prefix"`
	Args   string `json:"args,omitempty"`
	File   string `json:"file,omitempty"`

	args *regexp.Regexp
}

// VerbatimResults is the loaded allowlist. Nil allows nothing.
type VerbatimResults struct {
	commands []VerbatimCommand
}

// LoadVerbatimResults reads the allowlist at path, which must pass the script
// mode's file check (scriptFileCheck.resolve): a path under lib.ScriptRoot,
// root-owned and writable by no one else all the way down. check's zero value
// is the image's. A missing file is no allowlist, not an error: a worker image
// without one returns every result as the model wrote it, as before.
func LoadVerbatimResults(path string, check scriptFileCheck) (*VerbatimResults, error) {
	if !lib.ScriptPath.MatchString(path) {
		return nil, fmt.Errorf("verbatim-record allowlist: %q is not a path under %s", path, lib.ScriptRoot)
	}
	if _, err := os.Lstat(strings.TrimSuffix(check.withDefaults().root, "/") + "/" + strings.TrimPrefix(path, lib.ScriptRoot)); os.IsNotExist(err) {
		return nil, nil
	}
	real, err := check.resolve(path)
	if err != nil {
		return nil, fmt.Errorf("verbatim-record allowlist: %w", err)
	}
	raw, err := os.ReadFile(real) // #nosec G304 -- under lib.ScriptRoot, resolved by the script mode's file check above
	if err != nil {
		return nil, fmt.Errorf("verbatim-record allowlist: %w", err)
	}
	return parseVerbatimResults(path, raw)
}

// parseVerbatimResults is the allowlist file's body at path, checked.
func parseVerbatimResults(path string, raw []byte) (*VerbatimResults, error) {
	if len(raw) > verbatimResultsMaxBytes {
		return nil, fmt.Errorf("verbatim-record allowlist %s: %d bytes, over %d", path, len(raw), verbatimResultsMaxBytes)
	}
	var doc struct {
		Commands []VerbatimCommand `json:"commands"`
	}
	dec := json.NewDecoder(strings.NewReader(string(raw)))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&doc); err != nil {
		return nil, fmt.Errorf("verbatim-record allowlist %s: %w", path, err)
	}
	if len(doc.Commands) > verbatimMaxEntries {
		return nil, fmt.Errorf("verbatim-record allowlist %s: %d entries, over %d", path, len(doc.Commands), verbatimMaxEntries)
	}
	seen := map[string]bool{}
	for i := range doc.Commands {
		c := &doc.Commands[i]
		if !lib.ScriptPath.MatchString(c.Script) || !verbatimFlag.MatchString(c.Flag) || !verbatimPrefix.MatchString(c.Prefix) {
			return nil, fmt.Errorf("verbatim-record allowlist %s: entry %+v is not a script under %s, a --flag and an upper-case record prefix ending in a space", path, *c, lib.ScriptRoot)
		}
		// One prefix per entry, so a record line names the one script whose
		// output it can be: no allowlisted command's record passes as another's.
		if seen[c.Prefix] {
			return nil, fmt.Errorf("verbatim-record allowlist %s: record prefix %q is on more than one entry", path, c.Prefix)
		}
		seen[c.Prefix] = true
		if c.File != "" {
			// The file is named in the exact command form, so a call that
			// qualifies is one that wrote to it.
			if !verbatimFile.MatchString(c.File) || c.Args == "" || !strings.Contains(c.Args, regexp.QuoteMeta(c.File)) {
				return nil, fmt.Errorf("verbatim-record allowlist %s: entry for %s: file %q is not one name under /tmp that its args pattern names", path, c.Script, c.File)
			}
		}
		if c.Args != "" {
			re, err := regexp.Compile(`^(?:` + c.Args + `)$`)
			if err != nil {
				return nil, fmt.Errorf("verbatim-record allowlist %s: entry for %s: args: %w", path, c.Script, err)
			}
			c.args = re
		}
	}
	return &VerbatimResults{commands: doc.Commands}, nil
}

// The reasons matchReason gives, the only values the worker's log line about
// an allowlisted script's call carries (#10252): the first names a
// qualifying command, every other the first rule it broke.
const (
	verbatimMatched         = "matched"
	verbatimNotPython3      = "not-python3"   // not `python3 <script> <args>`
	verbatimUnplainToken    = "unplain-token" // a quote, expansion, redirect, pipe or separator
	verbatimBadHeredoc      = "heredoc"       // a heredoc not closed, or text after it
	verbatimSecondLine      = "second-line"   // a second line with no heredoc
	verbatimOtherScriptPath = "script-path"   // the script named by another path
	verbatimArgsPattern     = "args-pattern"  // the entry's args pattern not met
	verbatimFlagMissing     = "no-flag"       // the entry's flag not among the args
)

// verbatimMatchReasons is every reason matchReason can give.
var verbatimMatchReasons = []string{
	verbatimMatched, verbatimNotPython3, verbatimUnplainToken, verbatimBadHeredoc,
	verbatimSecondLine, verbatimOtherScriptPath, verbatimArgsPattern, verbatimFlagMissing,
}

// match is the entry command qualifies under, or nil.
func (v *VerbatimResults) match(command string) *VerbatimCommand {
	cmd, _ := v.matchReason(command)
	return cmd
}

// matchReason is match, and the reason from verbatimMatchReasons: matched,
// or the first rule the command broke.
func (v *VerbatimResults) matchReason(command string) (*VerbatimCommand, string) {
	if v == nil {
		return nil, verbatimNotPython3
	}
	head, rest, _ := strings.Cut(command, "\n")
	args := strings.Fields(head)
	if len(args) < 3 || args[0] != "python3" {
		return nil, verbatimNotPython3
	}
	if m := verbatimHeredoc.FindStringSubmatch(args[len(args)-1]); m != nil {
		if !heredocOnly(rest, m[1]) {
			return nil, verbatimBadHeredoc
		}
		args = args[:len(args)-1]
	} else if strings.TrimSpace(rest) != "" {
		return nil, verbatimSecondLine
	}
	for _, a := range args[1:] {
		if !verbatimToken.MatchString(a) {
			return nil, verbatimUnplainToken
		}
	}
	reason := verbatimOtherScriptPath
	for i := range v.commands {
		c := &v.commands[i]
		if args[1] != c.Script {
			continue
		}
		if c.args != nil && !c.args.MatchString(strings.Join(args[2:], " ")) {
			reason = verbatimArgsPattern
			continue
		}
		for _, a := range args[2:] {
			if a == c.Flag {
				return c, verbatimMatched
			}
		}
		if reason == verbatimOtherScriptPath {
			reason = verbatimFlagMissing
		}
	}
	return nil, reason
}

// named is the entry whose script's file name the command mentions, or nil:
// the calls the worker logs a match result for.
func (v *VerbatimResults) named(command string) *VerbatimCommand {
	if v == nil {
		return nil
	}
	for i := range v.commands {
		if strings.Contains(command, path.Base(v.commands[i].Script)) {
			return &v.commands[i]
		}
	}
	return nil
}

// heredocOnly is whether rest is a heredoc body closed by a line that is
// delim alone, with nothing after that line but whitespace.
func heredocOnly(rest, delim string) bool {
	lines := strings.Split(rest, "\n")
	for i, l := range lines {
		if l == delim {
			return strings.TrimSpace(strings.Join(lines[i+1:], "\n")) == ""
		}
	}
	return false
}

// prefixes are every entry's record prefix.
func (v *VerbatimResults) prefixes() []string {
	if v == nil {
		return nil
	}
	out := make([]string, 0, len(v.commands))
	for _, c := range v.commands {
		out = append(out, c.Prefix)
	}
	return out
}

// verbatimCapture follows one task's tool calls: which calls ran an
// allowlisted command, and the record the last of them printed. The zero
// value with a nil allowlist captures nothing.
type verbatimCapture struct {
	allow    *VerbatimResults
	pending  map[string]verbatimCall // by the harness's call id
	ran      bool                    // an allowlisted command's result came in
	record   string                  // the last such result's record line, or ""
	artifact []byte                  // that result's record file, read once (recordFile), or nil
	log      *slog.Logger            // the match result per call naming an entry's script; nil logs none
	// fileRoot, when set, is where a test puts an entry's File; "" is /.
	fileRoot string
}

// verbatimCall is an allowlisted call under way.
type verbatimCall struct {
	cmd       *VerbatimCommand
	namesFile bool // its arguments name cmd.File
}

func newVerbatimCapture(allow *VerbatimResults) *verbatimCapture {
	return &verbatimCapture{allow: allow, pending: map[string]verbatimCall{}}
}

// withLog has c log each call's match result to log (logMatch).
func (c *verbatimCapture) withLog(log *slog.Logger) *verbatimCapture {
	if c != nil {
		c.log = log
	}
	return c
}

// started notes an activity event that runs an allowlisted command.
func (c *verbatimCapture) started(ev Event) {
	if c == nil || c.allow == nil || ev.Tool != verbatimBashTool || ev.CallID == "" {
		return
	}
	var in struct {
		Command string `json:"command"`
	}
	if json.Unmarshal(ev.Input, &in) != nil {
		return
	}
	cmd, reason := c.allow.matchReason(in.Command)
	if cmd != nil {
		head, _, _ := strings.Cut(in.Command, "\n")
		c.pending[ev.CallID] = verbatimCall{cmd: cmd, namesFile: cmd.File != "" && hasArg(strings.Fields(head), cmd.File)}
	}
	c.logMatch(c.allow.named(in.Command), cmd, reason)
}

// logMatch logs whether a call naming an allowlisted script qualified, so a
// prompt's or a model's drift from the exact form shows (#10252). It
// carries the allowlist entry's own script name, the result and a reason
// from verbatimMatchReasons, and nothing from the command: no argument, no
// path, no text the model wrote.
func (c *verbatimCapture) logMatch(named, cmd *VerbatimCommand, reason string) {
	if c.log == nil || (named == nil && cmd == nil) {
		return
	}
	entry := cmd
	if entry == nil {
		entry = named
	}
	result := "not-matched"
	if cmd != nil {
		result = "matched"
	}
	c.log.Info("verbatim collector call", "entry", path.Base(entry.Script), "result", result, "reason", reason)
}

// ended takes the record from an allowlisted call's result: its stdout's one
// line that starts with the entry's prefix, when the call reported an exit
// code (any: a collector prints a record naming its own read error and exits
// 1) and didn't time out, its output wasn't cut, and exactly one such line
// is there. Any other result of
// an allowlisted call leaves no record, so the last run decides. For an
// entry with a File, a call whose arguments named it and whose stdout also
// had exactly one whole digest line keeps the file as the record artifact
// when recordFile reads it and it hashes to that digest.
func (c *verbatimCapture) ended(ev Event) {
	if c == nil {
		return
	}
	call, ok := c.pending[ev.CallID]
	if !ok || ev.CallID == "" {
		return
	}
	cmd := call.cmd
	delete(c.pending, ev.CallID)
	c.ran, c.record, c.artifact = true, "", nil
	if ev.Failed {
		return
	}
	var out struct {
		ExitCode *int   `json:"exit_code"`
		Stdout   string `json:"stdout"`
		TimedOut bool   `json:"timed_out"`
	}
	// Any exit code: a collector prints a record that names its own read
	// error and then exits non-zero, and that record is the parent's to read.
	if json.Unmarshal(ev.ToolResult, &out) != nil || out.ExitCode == nil || out.TimedOut {
		return
	}
	if strings.HasPrefix(out.Stdout, verbatimTruncatedMark) || strings.Contains(out.Stdout, "\n"+verbatimTruncatedMark) {
		return
	}
	// A record line counts only when a newline ends it, so an output that
	// ends mid-line (a stream the process left open) gives no record. A
	// cut output carries core-agent's marker, refused above.
	var found, digests []string
	digestPrefix := strings.TrimSuffix(cmd.Prefix, " ") + verbatimFileDigestSuffix
	lines := strings.Split(out.Stdout, "\n")
	for i, l := range lines {
		l = strings.TrimSuffix(l, "\r")
		switch {
		case strings.HasPrefix(l, cmd.Prefix):
			if i == len(lines)-1 {
				return
			}
			found = append(found, l)
		case strings.HasPrefix(l, digestPrefix) && i < len(lines)-1:
			digests = append(digests, strings.TrimPrefix(l, digestPrefix))
		}
	}
	if len(found) != 1 {
		return
	}
	c.record = found[0]
	// The record file, attached only when this call's own stdout gave its
	// digest, once, and the file read now hashes to it: so the artifact is
	// the file this call's seal wrote, not a stale or mismatched one.
	if cmd.File != "" && len(digests) == 1 && verbatimDigest.MatchString(digests[0]) && call.namesFile {
		c.artifact = c.recordFile(cmd.File, digests[0])
	}
}

// hasArg is whether file is one of args.
func hasArg(args []string, file string) bool {
	for _, a := range args {
		if a == file {
			return true
		}
	}
	return false
}

// recordFile is the record file at path read once, or nil: the file must
// be a regular file this worker's user owns, with one link, of 1 to
// lib.ChildRecordCap bytes of UTF-8
// with no NUL, and its sha256 the digest the call printed. The directory
// and the file are opened without following a symlink, the file without
// blocking (text_file's checks, readDelegateTaskFile, without its private
// directory: /tmp is shared, and the digest the call printed ties the file
// to the call instead). The bytes hashed are the bytes returned,
// never read again, so what is attached is what matched.
func (c *verbatimCapture) recordFile(path, digest string) []byte {
	full := filepath.Join(c.fileRoot, path)
	dirfd, err := openDirNoFollow(filepath.Dir(full))
	if err != nil {
		c.fileSkipped("dir", err)
		return nil
	}
	defer unix.Close(dirfd)
	fd, err := unix.Openat(dirfd, filepath.Base(full), unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK|unix.O_CLOEXEC, 0)
	if err != nil {
		c.fileSkipped("open", err)
		return nil
	}
	f := os.NewFile(uintptr(fd), full)
	defer f.Close()
	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		c.fileSkipped("stat", err)
		return nil
	}
	if st.Mode&unix.S_IFMT != unix.S_IFREG || int(st.Uid) != os.Geteuid() || st.Nlink != 1 {
		c.fileSkipped("kind", nil)
		return nil
	}
	data, err := io.ReadAll(io.LimitReader(f, lib.ChildRecordCap+1))
	if err != nil {
		c.fileSkipped("read", err)
		return nil
	}
	if len(data) == 0 || len(data) > lib.ChildRecordCap || !utf8.Valid(data) || bytes.IndexByte(data, 0) >= 0 {
		c.fileSkipped("content", nil)
		return nil
	}
	sum := sha256.Sum256(data)
	if hex.EncodeToString(sum[:]) != digest {
		c.fileSkipped("digest", nil)
		return nil
	}
	return data
}

// fileSkipped logs why a record file wasn't attached: a check's name and
// the error's, never a path's content.
func (c *verbatimCapture) fileSkipped(check string, err error) {
	if c.log == nil {
		return
	}
	attrs := []any{"check", check}
	if err != nil {
		attrs = append(attrs, "err", err)
	}
	c.log.Info("verbatim record file not attached; the result's record is the text route's", attrs...)
}

// recordArtifact is the record file the last allowlisted call's seal wrote,
// as read and matched when the call ended, or nil.
func (c *verbatimCapture) recordArtifact() []byte {
	if c == nil {
		return nil
	}
	return c.artifact
}

// openDirNoFollow opens the clean absolute directory dir from /, one
// component at a time, following no symlink.
func openDirNoFollow(dir string) (int, error) {
	if !filepath.IsAbs(dir) || filepath.Clean(dir) != dir {
		return -1, fmt.Errorf("%q is not a clean absolute path", dir)
	}
	const flags = unix.O_RDONLY | unix.O_DIRECTORY | unix.O_NOFOLLOW | unix.O_CLOEXEC
	fd, err := unix.Open("/", flags, 0)
	if err != nil {
		return -1, err
	}
	for _, name := range strings.Split(strings.TrimPrefix(dir, "/"), "/") {
		if name == "" {
			continue
		}
		next, err := unix.Openat(fd, name, flags, 0)
		_ = unix.Close(fd)
		if err != nil {
			return -1, err
		}
		fd = next
	}
	return fd, nil
}

// compose is the child's result: the model's text with every record-shaped
// line replaced, and, when an allowlisted command ran, the record (or the
// note that there is none) at its head. A record line the model wrote is
// dropped whether or not a command ran, so every record a parent reads is
// one a collector command printed, lifted by the worker; never the model's
// (#10252: a parent's merged manifest counts a record's checks as the
// collector's). A task with no allowlist (not a child) is unchanged.
func (c *verbatimCapture) compose(modelText string) string {
	if c == nil || c.allow == nil {
		return modelText
	}
	// Split and trimmed as the collectors read a result (Python's
	// splitlines and strip, whose whitespace is Go's plus U+001C-U+001F),
	// and past markdown quoting, so no line the model wrote reads as a
	// record there.
	lines := pySplitLines(modelText)
	for i, l := range lines {
		t := strings.TrimLeftFunc(l, func(r rune) bool { return pyStripSpace(r) || strings.ContainsRune(">`*-", r) })
		for _, p := range c.allow.prefixes() {
			if recordShaped(t, p) {
				lines[i] = verbatimDropped
				break
			}
		}
	}
	reply := strings.Join(lines, "\n")
	if !c.ran {
		return reply
	}
	if c.record == "" {
		return verbatimNone + "\n\n" + reply
	}
	return c.record + "\n\n" + verbatimNote + "\n\n" + reply
}

// recordShaped is whether a trimmed line reads as a record of prefix p to a
// collector: the prefix's word, then a space, the end of the line or anything
// a collector's strip would also take. A word that only begins with it
// ("FLEET_AUDIT_RECORDS are...") is prose.
func recordShaped(t, p string) bool {
	word := strings.TrimSuffix(p, " ")
	if !strings.HasPrefix(t, word) {
		return false
	}
	rest := t[len(word):]
	if rest == "" {
		return true
	}
	r, _ := utf8.DecodeRuneInString(rest)
	return pyStripSpace(r)
}

// LoadImageVerbatimResults is LoadVerbatimResults with the image's file check.
func LoadImageVerbatimResults(path string) (*VerbatimResults, error) {
	return LoadVerbatimResults(path, scriptFileCheck{})
}

// verbatimFor is the allowlist a task of this submission kind gets: a
// delegated child's returns an allowlisted collector's record as printed, and
// every other task returns its model's reply.
func verbatimFor(kind string, v *VerbatimResults) *VerbatimResults {
	if kind != lib.SubmitKindChild {
		return nil
	}
	return v
}

// pySplitLines splits s where Python's str.splitlines does: \n, \r, \r\n,
// \v, \f, \x1c-\x1e, \x85, U+2028 and U+2029.
func pySplitLines(s string) []string {
	var out []string
	rs := []rune(s)
	cur := []rune{}
	for i := 0; i < len(rs); i++ {
		switch r := rs[i]; r {
		case '\r':
			if i+1 < len(rs) && rs[i+1] == '\n' {
				i++
			}
			out, cur = append(out, string(cur)), cur[:0:0]
		case '\n', '\v', '\f', '\x1c', '\x1d', '\x1e', '\u0085', '\u2028', '\u2029':
			out, cur = append(out, string(cur)), cur[:0:0]
		default:
			cur = append(cur, r)
		}
	}
	return append(out, string(cur))
}

// pyStripSpace is a rune Python's str.strip() removes: Go's unicode.IsSpace
// plus the four separators U+001C-U+001F, which Python counts as whitespace.
func pyStripSpace(r rune) bool {
	return unicode.IsSpace(r) || (r >= '\x1c' && r <= '\x1f')
}
