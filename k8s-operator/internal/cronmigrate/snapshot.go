package cronmigrate

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"sort"
	"strings"
	"unicode/utf8"
)

// The import runs in two halves (#9880 PR 2). The Job, which mounts the
// agent's volume read-only and has no API access, reads every profile's
// cron/jobs.json and time zone and prints them as one Snapshot. The operator
// reads that from the Job's log, bounded by SnapshotCap, decodes it strictly
// (ReadSnapshot), plans the import itself and applies it (Apply). So
// everything written to the cluster is the operator's: the Job decides
// nothing, and a Snapshot carries only bytes the operator plans from, as it
// would from the volume.

// SnapshotVersion is the Snapshot format. A reader refuses any other: the
// Job and the operator run the same image, so a mismatch is a bug.
const SnapshotVersion = 1

// The Job's reader enforces these, and SnapshotCap is computed from them, so
// a Snapshot from a correct Job always fits.
const (
	// snapshotMaxProfiles is how many profile directories are read: twice
	// the kept bound, so the import's own bound (MaxKeptRecords) decides
	// what an install with many unreadable profiles keeps, not this one.
	// Past it, a profile is listed with why it wasn't read, so nothing is
	// dropped unseen.
	snapshotMaxProfiles = 2 * MaxKeptRecords
	// snapshotListMax is how many profiles are listed at all, read or not:
	// past it only a count is kept (Snapshot.Unlisted).
	snapshotListMax = 2 * snapshotMaxProfiles
	// snapshotTotalMax bounds the jobs.json bytes read across profiles
	// (each is also within fileMaxBytes). Past it, a profile is listed
	// unread, as above.
	snapshotTotalMax = 8 << 20
	// snapshotNameMax is the longest profile name read (a Linux file name
	// is at most 255 bytes).
	snapshotNameMax = 255
	// snapshotTimezoneMax and snapshotErrMax bound a profile's time zone
	// and the reason it wasn't read.
	snapshotTimezoneMax = 128
	snapshotErrMax      = 256
	// snapshotDirErrMax bounds why the profiles directory couldn't be read.
	snapshotDirErrMax = 512
)

// Snapshot is what the Job read: every profile directory, in name order,
// with its jobs.json or why it couldn't be read, and its time zone.
type Snapshot struct {
	Version int `json:"version"`
	// DirErr is why the profiles directory itself couldn't be read: the
	// import's one refusal (ProfilesDirFix). Profiles is then empty.
	DirErr   string            `json:"dirErr,omitempty"`
	Profiles []SnapshotProfile `json:"profiles"`
	// Unlisted counts profile directories not listed: a name that isn't
	// UTF-8 or isn't a plain name (it can't name an AgentProfile), or one
	// past snapshotListMax. Apply logs it and puts it in the Result.
	Unlisted int `json:"unlisted,omitempty"`
}

// SnapshotProfile is one profile: its jobs.json, or why not.
type SnapshotProfile struct {
	Name string `json:"name"`
	Jobs []byte `json:"jobs,omitempty"`
	Err  string `json:"err,omitempty"`
	// Timezone is the profile's config.yaml `timezone`, or "". The
	// operator applies the agent's default where it's empty.
	Timezone string `json:"timezone,omitempty"`
}

// SnapshotCap is the most bytes a Snapshot from a correct Job takes, newline
// included: a header, each profile's fixed overhead with its strings at their
// longest and every byte escaped (JSON writes a control byte as six), and the
// jobs.json bytes at their total, base64-encoded. The operator reads one byte
// more, and refuses the import whole past it.
func SnapshotCap() int {
	quoted := func(n int) int { return 2 + 6*n }
	header := len(`{"version":,"dirErr":,"profiles":[],"unlisted":}`) + 2*20 + quoted(snapshotDirErrMax) + 1
	perProfile := len(`{"name":,"jobs":,"err":,"timezone":},`) + quoted(snapshotNameMax) + quoted(snapshotErrMax) + quoted(snapshotTimezoneMax) + 2
	return header + snapshotListMax*perProfile + base64.StdEncoding.EncodedLen(snapshotTotalMax)
}

// ErrSnapshotTooLarge is a Snapshot past SnapshotCap. It names the bytes
// read, never their content.
type ErrSnapshotTooLarge struct{ Read, Cap int }

func (e ErrSnapshotTooLarge) Error() string {
	return fmt.Sprintf("the Job's output is over %d bytes (read %d), so the import is refused whole", e.Cap, e.Read)
}

// ErrSnapshotInvalid is a Snapshot that doesn't decode, or breaks a bound
// the Job's reader keeps. Its message names the rule, never the content.
var ErrSnapshotInvalid = errors.New("the Job's snapshot is not valid")

// ReadSnapshot reads one Snapshot from r, at most SnapshotCap bytes. It
// refuses an unknown field, another version, trailing data, and anything a
// correct Job can't have written: too many profiles, a name that isn't a
// plain directory name or repeats, files or strings past their bounds, both
// a file and an error. Each refusal is the whole Snapshot.
func ReadSnapshot(r io.Reader) (Snapshot, error) {
	limit := SnapshotCap()
	data, err := io.ReadAll(io.LimitReader(r, int64(limit)+1))
	if err != nil {
		return Snapshot{}, err
	}
	if len(data) > limit {
		return Snapshot{}, ErrSnapshotTooLarge{Read: len(data), Cap: limit}
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	var s Snapshot
	if err := dec.Decode(&s); err != nil {
		return Snapshot{}, fmt.Errorf("%w: it doesn't decode", ErrSnapshotInvalid)
	}
	if _, err := dec.Token(); err != io.EOF {
		return Snapshot{}, fmt.Errorf("%w: it has data after the snapshot", ErrSnapshotInvalid)
	}
	invalid := func(why string, a ...any) (Snapshot, error) {
		return Snapshot{}, fmt.Errorf("%w: "+why, append([]any{ErrSnapshotInvalid}, a...)...)
	}
	switch {
	case s.Version != SnapshotVersion:
		return invalid("version %d, not %d", s.Version, SnapshotVersion)
	case len(s.DirErr) > snapshotDirErrMax:
		return invalid("the directory error is over %d bytes", snapshotDirErrMax)
	case s.DirErr != "" && len(s.Profiles) > 0:
		return invalid("profiles with a directory error")
	case len(s.Profiles) > snapshotListMax:
		return invalid("over %d profiles listed", snapshotListMax)
	case s.Unlisted < 0:
		return invalid("a negative unlisted count")
	}
	seen := map[string]bool{}
	total, read := 0, 0
	for i, p := range s.Profiles {
		switch {
		case !plainName(p.Name):
			return invalid("profile %d's name isn't a plain directory name", i)
		case seen[p.Name]:
			return invalid("profile %d's name repeats", i)
		case i > 0 && p.Name < s.Profiles[i-1].Name:
			return invalid("profiles out of name order at %d", i)
		case len(p.Jobs) > fileMaxBytes:
			return invalid("profile %d's jobs.json is over %d bytes", i, fileMaxBytes)
		case p.Err != "" && len(p.Jobs) > 0:
			return invalid("profile %d has both a file and an error", i)
		case len(p.Err) > snapshotErrMax:
			return invalid("profile %d's error is over %d bytes", i, snapshotErrMax)
		case len(p.Timezone) > snapshotTimezoneMax:
			return invalid("profile %d's time zone is over %d bytes", i, snapshotTimezoneMax)
		}
		seen[p.Name] = true
		total += len(p.Jobs)
		if p.Err == "" {
			read++
		}
	}
	if total > snapshotTotalMax {
		return invalid("its files total over %d bytes", snapshotTotalMax)
	}
	if read > snapshotMaxProfiles {
		return invalid("over %d profiles read", snapshotMaxProfiles)
	}
	return s, nil
}

// plainName is a name a profile directory can have: UTF-8, bounded, not
// empty, `.` or `..`, with no slash or NUL.
func plainName(n string) bool {
	return n != "" && n != "." && n != ".." && len(n) <= snapshotNameMax && utf8.ValidString(n) && !strings.ContainsAny(n, "/\x00")
}

// clipText bounds s to n bytes on a rune boundary.
func clipText(s string, n int) string {
	if len(s) <= n {
		return s
	}
	for n > 0 && !utf8.RuneStart(s[n]) {
		n--
	}
	return s[:n]
}

// TakeSnapshot is the Job's half: it reads dir as ReadProfiles does (every
// read inside an os.Root, regular files only, bounded) and lists each profile
// directory in name order, within the bounds SnapshotCap is computed from.
// A profile past them is listed with why it wasn't read.
func TakeSnapshot(dir string) Snapshot {
	s := Snapshot{Version: SnapshotVersion, Profiles: []SnapshotProfile{}}
	root, err := os.OpenRoot(dir)
	if err != nil {
		s.DirErr = clipText(strings.ToValidUTF8(err.Error(), "?"), snapshotDirErrMax)
		return s
	}
	defer root.Close()
	entries, err := fs.ReadDir(root.FS(), ".")
	if err != nil {
		s.DirErr = clipText(strings.ToValidUTF8(err.Error(), "?"), snapshotDirErrMax)
		return s
	}
	sort.Slice(entries, func(i, j int) bool { return entries[i].Name() < entries[j].Name() })
	total, read := 0, 0
	for _, e := range entries {
		if !e.IsDir() {
			continue
		}
		name := e.Name()
		if !plainName(name) || len(s.Profiles) >= snapshotListMax {
			// Only a count, so the listing stays within SnapshotCap.
			s.Unlisted++
			continue
		}
		p := SnapshotProfile{Name: name}
		if read >= snapshotMaxProfiles {
			if _, err := root.Lstat(path.Join(name, jobsFile)); errors.Is(err, fs.ErrNotExist) {
				continue // no jobs file: nothing to list
			}
			p.Err = fmt.Sprintf("not read: the import reads at most %d profiles", snapshotMaxProfiles)
			s.Profiles = append(s.Profiles, p)
			continue
		}
		data, err := readBounded(root, path.Join(name, jobsFile), fileMaxBytes)
		switch {
		case errors.Is(err, fs.ErrNotExist):
			continue
		case err != nil:
			p.Err = clipText(strings.ToValidUTF8(err.Error(), "?"), snapshotErrMax)
		case total+len(data) > snapshotTotalMax:
			p.Err = fmt.Sprintf("not read: the import reads at most %d bytes of jobs.json across profiles", snapshotTotalMax)
		default:
			total += len(data)
			p.Jobs = data
			p.Timezone = clipText(strings.ToValidUTF8(profileTimezone(root, name), "?"), snapshotTimezoneMax)
		}
		if p.Err == "" {
			read++
		}
		s.Profiles = append(s.Profiles, p)
	}
	return s
}

// WriteSnapshot prints s as one line.
func WriteSnapshot(w io.Writer, s Snapshot) error {
	b, err := json.Marshal(s)
	if err != nil {
		return err
	}
	_, err = w.Write(append(b, '\n'))
	return err
}

// files is the Snapshot as Plan reads it, with defaultTZ where a profile
// names none.
func (s Snapshot) files(defaultTZ string) ([]File, map[string]string) {
	var files []File
	timezones := map[string]string{}
	for _, p := range s.Profiles {
		if p.Err != "" {
			files = append(files, File{Profile: p.Name, Err: errors.New(p.Err)})
			continue
		}
		files = append(files, File{Profile: p.Name, Data: p.Jobs})
		if p.Timezone != "" {
			timezones[p.Name] = p.Timezone
		} else if defaultTZ != "" {
			timezones[p.Name] = defaultTZ
		}
	}
	return files, timezones
}
