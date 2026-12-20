package lib

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// Room workspace persistence over JetStream KV (ROOM_WORKSPACES) mediated by
// the gateway on behalf of attested session pods.
//
// Each session pod holds a narrow core-NATS ask subject
// (workspace.session.ask.<pod>) and its own reply namespace
// (workspace.session.reply.<pod>.>), both outside a2a.* so no principal
// subscribing to a2a.> (web, console) can observe workspace payloads. The pod
// never touches KV_ROOM_WORKSPACES directly; the gateway verifies that the
// attested pod owns the active task named in the request header and derives
// the room key server-side from the conversation record.
const (
	// RoomWorkspacesBucket is the JetStream KV bucket holding compressed
	// per-room workspace archives. Only the gateway reads and writes it.
	RoomWorkspacesBucket = "ROOM_WORKSPACES"

	// RoomWorkspaceAskPrefix is the subject prefix for session pod workspace
	// asks (hydrate/flush); the pod name is the trailing token.
	RoomWorkspaceAskPrefix = "workspace.session.ask."
	// RoomWorkspaceAskWildcard is the gateway's subscription covering every
	// session pod's workspace ask.
	RoomWorkspaceAskWildcard = RoomWorkspaceAskPrefix + "*"

	// RoomWorkspaceReplyPrefix is the reply namespace for workspace answers;
	// each session pod subscribes only to workspace.session.reply.<pod>.>.
	RoomWorkspaceReplyPrefix = "workspace.session.reply."
	// RoomWorkspaceReplyWildcard is the gateway's publish grant covering every
	// session pod's workspace reply namespace.
	RoomWorkspaceReplyWildcard = RoomWorkspaceReplyPrefix + ">"

	// NATS header names for workspace RPC requests and replies.
	RoomWorkspaceHeaderOp     = "X-KubeAgents-Op"
	RoomWorkspaceHeaderTask   = "X-KubeAgents-Task"
	RoomWorkspaceHeaderRev    = "X-KubeAgents-Rev"
	RoomWorkspaceHeaderForce  = "X-KubeAgents-Force"
	RoomWorkspaceHeaderStatus = "X-KubeAgents-Status"
	RoomWorkspaceHeaderError  = "X-KubeAgents-Error"

	// Workspace RPC operations carried in RoomWorkspaceHeaderOp.
	RoomWorkspaceOpHydrate = "hydrate"
	RoomWorkspaceOpFlush   = "flush"

	// Workspace RPC reply statuses carried in RoomWorkspaceHeaderStatus.
	RoomWorkspaceStatusOK       = "ok"
	RoomWorkspaceStatusEmpty    = "empty"
	RoomWorkspaceStatusConflict = "conflict"
	RoomWorkspaceStatusRetry    = "retry"
	RoomWorkspaceStatusError    = "error"

	// RoomWorkspaceForceTrue is the header value that requests an
	// unconditional last-writer-wins Put after rebase retries are exhausted.
	RoomWorkspaceForceTrue = "true"

	// Size and file caps for room workspace archives. Compressed cap (768 KiB)
	// matches the KV bucket's --max-value-size and leaves headroom under NATS'
	// 1 MiB max_payload for headers and framing.
	RoomWorkspaceMaxCompressedBytes = 768 * 1024
	RoomWorkspaceMaxUnpackedBytes   = 16 * 1024 * 1024
	RoomWorkspaceMaxFiles           = 512

	// RoomWorkspaceDirRel is the subdirectory inside the session pod's scratch
	// emptyDir where the room workspace is hydrated.
	RoomWorkspaceDirRel = "room"
	// RoomWorkspaceDefaultDir is the default on-disk path for the room
	// workspace inside a session pod (/scratch/room).
	RoomWorkspaceDefaultDir = "/scratch/room"
	// EnvRoomDir is the environment variable handed to the harness naming the
	// hydrated room workspace directory.
	EnvRoomDir = "A2A_ROOM_DIR"

	roomWorkspacePartKey             = "roomWorkspace"
	roomWorkspaceFileMode            = fs.FileMode(0o644)
	roomWorkspaceDirMode             = fs.FileMode(0o755)
	roomWorkspaceGzipOSUnknown       = byte(255)
	roomWorkspaceTarOverheadPerEntry = 4096
	roomWorkspaceTarTrailerBytes     = 2048
	roomWorkspaceTarEntryMultiplier  = 2
	roomWorkspaceDigestFieldSep      = "\x00"
	roomWorkspaceDigestEntrySep      = "\n"
	roomWorkspaceDigestFileTag       = "F"
	roomWorkspaceDigestDirTag        = "D"
	roomWorkspaceMaxNlink            = 1
)

// roomWorkspaceEpoch is Unix epoch 0 in UTC, used as the deterministic tar
// header timestamp so identical trees produce identical compressed bytes.
var roomWorkspaceEpoch = time.Unix(0, 0).UTC()

// RoomWorkspaceAskSubject returns the subject where pod sends workspace asks.
func RoomWorkspaceAskSubject(pod string) string {
	return RoomWorkspaceAskPrefix + pod
}

// RoomWorkspaceReplySubject returns the reply subject for pod's ask id.
func RoomWorkspaceReplySubject(pod, id string) string {
	return RoomWorkspaceReplyPrefix + pod + "." + id
}

// ParseRoomWorkspaceAskSubject returns the pod name from
// workspace.session.ask.<pod>.
func ParseRoomWorkspaceAskSubject(subject string) (string, error) {
	pod, ok := strings.CutPrefix(subject, RoomWorkspaceAskPrefix)
	if !ok || !oneToken(pod) {
		return "", fmt.Errorf("%q is not %s<pod>", subject, RoomWorkspaceAskPrefix)
	}
	return pod, nil
}

// ValidRoomWorkspaceReplySubject reports whether reply is
// workspace.session.reply.<pod>.<id> with pod and id each one subject token.
func ValidRoomWorkspaceReplySubject(pod, reply string) bool {
	id, ok := strings.CutPrefix(reply, RoomWorkspaceReplyPrefix+pod+".")
	return ok && oneToken(pod) && oneToken(id)
}

// ValidRoomWorkspaceTaskID reports whether task is a valid single-token task
// identifier for workspace asks.
func ValidRoomWorkspaceTaskID(task string) bool {
	return oneToken(task)
}

// RoomWorkspace is the roomWorkspace data part attached by the gateway to a
// turn's submission when room workspaces are enabled for the conversation.
// Its presence is the whole signal; it carries no fields.
type RoomWorkspace struct{}

// RoomWorkspacePart returns the submission data part signaling that the turn
// participates in a per-room workspace.
func RoomWorkspacePart() Part {
	data, _ := json.Marshal(map[string]RoomWorkspace{roomWorkspacePartKey: {}})
	return Part{Kind: "data", Data: data}
}

// HasRoomWorkspacePart reports whether parts carry a valid roomWorkspace
// marker. It decodes strictly: one marker part, no sibling wrapper keys, no
// unknown fields, and no trailing data.
func HasRoomWorkspacePart(parts []Part) (bool, error) {
	found := false
	for _, p := range parts {
		raw, ok := wrappedData(p, roomWorkspacePartKey)
		if !ok {
			continue
		}
		if found {
			return false, errors.New("room workspace: more than one roomWorkspace part")
		}
		var wrap map[string]json.RawMessage
		if err := json.Unmarshal(p.Data, &wrap); err != nil || len(wrap) != 1 {
			return false, errors.New("room workspace: the part carries more than the marker")
		}
		var marker RoomWorkspace
		dec := json.NewDecoder(bytes.NewReader(raw))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&marker); err != nil {
			return false, fmt.Errorf("room workspace: %w", err)
		}
		if dec.More() {
			return false, errors.New("room workspace: trailing data")
		}
		found = true
	}
	return found, nil
}

// RoomSnapshot holds the normalized regular-file contents, sorted clean
// relative directory paths, and deterministic SHA-256 digest of a room
// workspace tree. Tracking directories ensures empty-directory additions and
// deletions mark the workspace dirty and survive 3-way conflict rebases.
type RoomSnapshot struct {
	Files  map[string][]byte
	Dirs   []string
	Digest [32]byte
}

type roomTreeEntry struct {
	rel   string
	isDir bool
	data  []byte
}

// PackRoomDir packs dir into a deterministic gzipped tar archive containing
// only regular files (with link count 1) and directories with normalized
// permissions (0644/0755) and zeroed timestamps. Symlinks, hardlinks, FIFOs,
// devices, sockets, and trees exceeding maxFiles, maxUnpacked, or
// maxCompressed are rejected.
func PackRoomDir(dir string, maxCompressed, maxUnpacked, maxFiles int) ([]byte, error) {
	if maxCompressed <= 0 {
		return nil, fmt.Errorf("pack room dir: maxCompressed %d must be positive", maxCompressed)
	}
	if maxUnpacked < 0 {
		return nil, fmt.Errorf("pack room dir: maxUnpacked %d must be non-negative", maxUnpacked)
	}
	if maxFiles < 0 {
		return nil, fmt.Errorf("pack room dir: maxFiles %d must be non-negative", maxFiles)
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return nil, fmt.Errorf("pack room dir: %w", err)
	}
	defer func() { _ = root.Close() }()

	entries, err := walkRoomTree(root, maxUnpacked, maxFiles, true)
	if err != nil {
		return nil, fmt.Errorf("pack room dir: %w", err)
	}
	slices.SortFunc(entries, func(a, b roomTreeEntry) int {
		return strings.Compare(a.rel, b.rel)
	})

	var buf bytes.Buffer
	gw := gzip.NewWriter(&buf)
	gw.Header.ModTime = time.Time{}
	gw.Header.OS = roomWorkspaceGzipOSUnknown
	tw := tar.NewWriter(gw)

	for _, e := range entries {
		hdr := &tar.Header{
			Name:    e.rel,
			ModTime: roomWorkspaceEpoch,
		}
		if e.isDir {
			hdr.Typeflag = tar.TypeDir
			hdr.Mode = int64(roomWorkspaceDirMode)
		} else {
			hdr.Typeflag = tar.TypeReg
			hdr.Mode = int64(roomWorkspaceFileMode)
			hdr.Size = int64(len(e.data))
		}
		if err := tw.WriteHeader(hdr); err != nil {
			_ = tw.Close()
			_ = gw.Close()
			return nil, fmt.Errorf("pack room dir: write tar header %q: %w", e.rel, err)
		}
		if !e.isDir && len(e.data) > 0 {
			if _, err := tw.Write(e.data); err != nil {
				_ = tw.Close()
				_ = gw.Close()
				return nil, fmt.Errorf("pack room dir: write tar body %q: %w", e.rel, err)
			}
		}
	}
	if err := tw.Close(); err != nil {
		_ = gw.Close()
		return nil, fmt.Errorf("pack room dir: close tar: %w", err)
	}
	if err := gw.Close(); err != nil {
		return nil, fmt.Errorf("pack room dir: close gzip: %w", err)
	}
	if buf.Len() > maxCompressed {
		return nil, fmt.Errorf("pack room dir: compressed size %d exceeds limit %d", buf.Len(), maxCompressed)
	}
	return buf.Bytes(), nil
}

// ValidateRoomArchive parses a compressed room workspace archive entirely in
// memory (writing nothing to disk) and enforces the same compressed-size,
// unpacked-size, file/directory count (including implicit intermediate
// directories), entry-type, path-safety, single-stream, and gzip CRC32/ISIZE
// trailer checks as UnpackRoomDir. Empty data is valid (an empty workspace).
func ValidateRoomArchive(data []byte, maxCompressed, maxUnpacked, maxFiles int) error {
	if maxCompressed <= 0 {
		return fmt.Errorf("validate room archive: maxCompressed %d must be positive", maxCompressed)
	}
	if maxUnpacked < 0 {
		return fmt.Errorf("validate room archive: maxUnpacked %d must be non-negative", maxUnpacked)
	}
	if maxFiles < 0 {
		return fmt.Errorf("validate room archive: maxFiles %d must be non-negative", maxFiles)
	}
	if len(data) > maxCompressed {
		return fmt.Errorf("validate room archive: compressed size %d exceeds limit %d", len(data), maxCompressed)
	}
	if len(data) == 0 {
		return nil
	}
	if err := parseRoomArchive(data, nil, maxUnpacked, maxFiles); err != nil {
		return fmt.Errorf("validate room archive: %w", err)
	}
	return nil
}

// UnpackRoomDir unpacks a gzipped tar archive into dir, accepting only regular
// files and directories with safe clean relative paths, normalizing permissions
// to 0644/0755, and enforcing maxUnpacked and maxFiles (including implicit
// intermediate directories) during extraction. Empty data is treated as an
// empty workspace.
func UnpackRoomDir(data []byte, dir string, maxUnpacked, maxFiles int) error {
	if maxUnpacked < 0 {
		return fmt.Errorf("unpack room dir: maxUnpacked %d must be non-negative", maxUnpacked)
	}
	if maxFiles < 0 {
		return fmt.Errorf("unpack room dir: maxFiles %d must be non-negative", maxFiles)
	}
	if err := os.MkdirAll(dir, roomWorkspaceDirMode); err != nil {
		return fmt.Errorf("unpack room dir: mkdir %q: %w", dir, err)
	}
	if len(data) == 0 {
		return nil
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return fmt.Errorf("unpack room dir: open root %q: %w", dir, err)
	}
	defer func() { _ = root.Close() }()

	if err := parseRoomArchive(data, root, maxUnpacked, maxFiles); err != nil {
		return fmt.Errorf("unpack room dir: %w", err)
	}
	return nil
}

// parseRoomArchive validates a gzipped tar archive and, when root is non-nil,
// unpacks it into root.
func parseRoomArchive(data []byte, root *os.Root, maxUnpacked, maxFiles int) error {
	br := bytes.NewReader(data)
	gz, err := gzip.NewReader(br)
	if err != nil {
		return fmt.Errorf("gzip reader: %w", err)
	}
	gz.Multistream(false)
	defer func() { _ = gz.Close() }()

	// Cap the total decompressed tar stream to block gzip/tar bombs made of
	// padding or huge headers before tar parsing consumes unbounded CPU/memory.
	streamCap := int64(maxUnpacked) + int64(maxFiles)*int64(roomWorkspaceTarEntryMultiplier)*int64(roomWorkspaceTarOverheadPerEntry) + int64(roomWorkspaceTarTrailerBytes)
	lr := &io.LimitedReader{R: gz, N: streamCap + 1}
	tr := tar.NewReader(lr)

	seenEntries := make(map[string]bool)
	seenFiles := make(map[string]bool)
	seenDirs := make(map[string]bool)
	var fileCount int
	var unpackedBytes int64

	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			if lr.N <= 0 {
				return fmt.Errorf("decompressed stream exceeds cap %d", streamCap)
			}
			return fmt.Errorf("read tar header: %w", err)
		}
		if lr.N <= 0 {
			return fmt.Errorf("decompressed stream exceeds cap %d", streamCap)
		}

		switch hdr.Typeflag {
		case tar.TypeDir:
			rel, skip, err := validateRoomEntryPath(hdr.Name, true)
			if err != nil {
				return err
			}
			if skip {
				continue
			}
			if seenEntries[rel] {
				return fmt.Errorf("duplicate path %q", rel)
			}
			seenEntries[rel] = true
			if err := recordRoomDirs(rel, seenDirs, seenFiles, maxFiles); err != nil {
				return err
			}
			if root != nil {
				if err := mkdirAllInRoot(root, rel); err != nil {
					return fmt.Errorf("mkdir %q: %w", rel, err)
				}
			}

		case tar.TypeReg:
			rel, _, err := validateRoomEntryPath(hdr.Name, false)
			if err != nil {
				return err
			}
			if seenEntries[rel] || seenDirs[rel] {
				return fmt.Errorf("duplicate path %q", rel)
			}
			seenEntries[rel] = true
			seenFiles[rel] = true
			fileCount++
			if fileCount > maxFiles {
				return fmt.Errorf("file count exceeds limit %d", maxFiles)
			}
			if hdr.Size < 0 {
				return fmt.Errorf("negative file size %d for %q", hdr.Size, rel)
			}
			remaining := int64(maxUnpacked) - unpackedBytes
			if hdr.Size > remaining {
				return fmt.Errorf("unpacked size exceeds limit %d", maxUnpacked)
			}
			if parent := path.Dir(rel); parent != "." {
				if err := recordRoomDirs(parent, seenDirs, seenFiles, maxFiles); err != nil {
					return err
				}
				if root != nil {
					if err := mkdirAllInRoot(root, parent); err != nil {
						return fmt.Errorf("mkdir parent %q: %w", parent, err)
					}
				}
			}
			var n int64
			if root != nil {
				f, err := root.OpenFile(rel, os.O_WRONLY|os.O_CREATE|os.O_EXCL, roomWorkspaceFileMode)
				if err != nil {
					return fmt.Errorf("create %q: %w", rel, err)
				}
				var copyErr error
				n, copyErr = io.Copy(f, io.LimitReader(tr, remaining+1))
				closeErr := f.Close()
				if copyErr != nil {
					return fmt.Errorf("write %q: %w", rel, copyErr)
				}
				if closeErr != nil {
					return fmt.Errorf("close %q: %w", rel, closeErr)
				}
			} else {
				var copyErr error
				n, copyErr = io.Copy(io.Discard, io.LimitReader(tr, remaining+1))
				if copyErr != nil {
					return fmt.Errorf("read %q: %w", rel, copyErr)
				}
			}
			if n > remaining {
				return fmt.Errorf("unpacked size exceeds limit %d", maxUnpacked)
			}
			if n != hdr.Size {
				return fmt.Errorf("short write for %q: got %d, want %d", rel, n, hdr.Size)
			}
			unpackedBytes += n

		default:
			return fmt.Errorf("unsupported tar entry type %q for %q", string(hdr.Typeflag), hdr.Name)
		}
	}

	// Drain any remaining tar zero-padding blocks through the limited reader so
	// gzip reads to EOF and verifies its CRC32/ISIZE trailer.
	if _, err := io.Copy(io.Discard, lr); err != nil {
		return fmt.Errorf("verify gzip stream: %w", err)
	}
	if lr.N <= 0 {
		return fmt.Errorf("decompressed stream exceeds cap %d", streamCap)
	}
	if err := gz.Close(); err != nil {
		return fmt.Errorf("verify gzip stream: %w", err)
	}
	if br.Len() != 0 {
		return fmt.Errorf("unexpected trailing %d bytes after gzip stream", br.Len())
	}
	return nil
}

// recordRoomDirs records every directory component in rel against seenDirs,
// enforcing maxFiles across both explicit and implicit intermediate
// directories and rejecting collisions with existing regular files.
func recordRoomDirs(rel string, seenDirs, seenFiles map[string]bool, maxFiles int) error {
	cur := ""
	for _, seg := range strings.Split(rel, "/") {
		if cur == "" {
			cur = seg
		} else {
			cur = cur + "/" + seg
		}
		if seenFiles[cur] {
			return fmt.Errorf("%q exists as both file and directory", cur)
		}
		if seenDirs[cur] {
			continue
		}
		seenDirs[cur] = true
		if len(seenDirs) > maxFiles {
			return fmt.Errorf("directory count exceeds limit %d", maxFiles)
		}
	}
	return nil
}

// SnapshotRoomDir walks dir (without following symlinks) and returns a
// RoomSnapshot containing clean relative file contents, sorted directory paths,
// and a deterministic SHA-256 digest over both files and directories. A
// non-existent directory returns an empty snapshot and the empty-tree digest.
// Symlinks, hardlinks (nlink > 1), FIFOs, devices, sockets, and trees
// exceeding RoomWorkspaceMaxUnpackedBytes or RoomWorkspaceMaxFiles are rejected.
func SnapshotRoomDir(dir string) (RoomSnapshot, error) {
	root, err := os.OpenRoot(dir)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return RoomSnapshot{Files: map[string][]byte{}, Digest: sha256.Sum256(nil)}, nil
		}
		return RoomSnapshot{}, fmt.Errorf("snapshot room dir: %w", err)
	}
	defer func() { _ = root.Close() }()

	entries, err := walkRoomTree(root, RoomWorkspaceMaxUnpackedBytes, RoomWorkspaceMaxFiles, true)
	if err != nil {
		return RoomSnapshot{}, fmt.Errorf("snapshot room dir: %w", err)
	}
	slices.SortFunc(entries, func(a, b roomTreeEntry) int {
		return strings.Compare(a.rel, b.rel)
	})

	snap := RoomSnapshot{Files: make(map[string][]byte)}
	h := sha256.New()
	for _, e := range entries {
		if e.isDir {
			snap.Dirs = append(snap.Dirs, e.rel)
			_, _ = h.Write([]byte(roomWorkspaceDigestDirTag))
			_, _ = h.Write([]byte(roomWorkspaceDigestFieldSep))
			_, _ = h.Write([]byte(e.rel))
			_, _ = h.Write([]byte(roomWorkspaceDigestEntrySep))
			continue
		}
		snap.Files[e.rel] = e.data
		fileSum := sha256.Sum256(e.data)
		_, _ = h.Write([]byte(roomWorkspaceDigestFileTag))
		_, _ = h.Write([]byte(roomWorkspaceDigestFieldSep))
		_, _ = h.Write([]byte(e.rel))
		_, _ = h.Write([]byte(roomWorkspaceDigestFieldSep))
		_, _ = h.Write([]byte(strconv.Itoa(len(e.data))))
		_, _ = h.Write([]byte(roomWorkspaceDigestFieldSep))
		_, _ = h.Write(fileSum[:])
		_, _ = h.Write([]byte(roomWorkspaceDigestEntrySep))
	}
	copy(snap.Digest[:], h.Sum(nil))
	return snap, nil
}

func isHardlinkedFile(fi fs.FileInfo) bool {
	if st, ok := fi.Sys().(*syscall.Stat_t); ok && st.Nlink > roomWorkspaceMaxNlink {
		return true
	}
	return false
}

func walkRoomTree(root *os.Root, maxUnpacked, maxFiles int, includeDirs bool) ([]roomTreeEntry, error) {
	var out []roomTreeEntry
	var fileCount, dirCount int
	var unpackedBytes int64

	var walk func(relDir string) error
	walk = func(relDir string) error {
		d, err := root.Open(relDir)
		if err != nil {
			return err
		}
		names, err := d.Readdirnames(-1)
		closeErr := d.Close()
		if err != nil {
			return err
		}
		if closeErr != nil {
			return closeErr
		}
		slices.Sort(names)

		for _, name := range names {
			rel := name
			if relDir != "." {
				rel = relDir + "/" + name
			}
			fi, err := root.Lstat(rel)
			if err != nil {
				return err
			}
			mode := fi.Mode()
			switch {
			case mode.IsDir():
				dirCount++
				if dirCount > maxFiles {
					return fmt.Errorf("directory count exceeds limit %d", maxFiles)
				}
				if includeDirs {
					out = append(out, roomTreeEntry{rel: rel, isDir: true})
				}
				if err := walk(rel); err != nil {
					return err
				}
			case mode.IsRegular():
				if isHardlinkedFile(fi) {
					return fmt.Errorf("hardlink rejected at %q", rel)
				}
				fileCount++
				if fileCount > maxFiles {
					return fmt.Errorf("file count exceeds limit %d", maxFiles)
				}
				remaining := int64(maxUnpacked) - unpackedBytes
				if fi.Size() > remaining {
					return fmt.Errorf("unpacked size exceeds limit %d", maxUnpacked)
				}
				data, err := readRootFileBounded(root, rel, remaining)
				if err != nil {
					return err
				}
				unpackedBytes += int64(len(data))
				out = append(out, roomTreeEntry{rel: rel, data: data})
			default:
				return fmt.Errorf("unsupported file type %s at %q", mode.Type(), rel)
			}
		}
		return nil
	}

	if err := walk("."); err != nil {
		return nil, err
	}
	return out, nil
}

func readRootFileBounded(root *os.Root, rel string, remaining int64) ([]byte, error) {
	f, err := root.Open(rel)
	if err != nil {
		return nil, err
	}
	defer func() { _ = f.Close() }()
	// Re-check file type on the opened descriptor so a race replacing a
	// regular file with a FIFO/device cannot bypass Lstat.
	fi, err := f.Stat()
	if err != nil {
		return nil, err
	}
	if !fi.Mode().IsRegular() {
		return nil, fmt.Errorf("unsupported file type %s at %q", fi.Mode().Type(), rel)
	}
	if isHardlinkedFile(fi) {
		return nil, fmt.Errorf("hardlink rejected at %q", rel)
	}
	data, err := io.ReadAll(io.LimitReader(f, remaining+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > remaining {
		return nil, fmt.Errorf("unpacked size exceeds limit while reading %q", rel)
	}
	return data, nil
}

func validateRoomEntryPath(name string, isDir bool) (string, bool, error) {
	if name == "" {
		return "", false, errors.New("empty tar entry path")
	}
	if strings.ContainsRune(name, '\x00') {
		return "", false, fmt.Errorf("tar entry path %q contains NUL byte", name)
	}
	if strings.ContainsRune(name, '\\') {
		return "", false, fmt.Errorf("tar entry path %q contains backslash", name)
	}
	if strings.HasPrefix(name, "/") {
		return "", false, fmt.Errorf("tar entry path %q is absolute", name)
	}
	trimmed := name
	if isDir {
		trimmed = strings.TrimSuffix(trimmed, "/")
		if trimmed == "." {
			return "", true, nil
		}
	}
	if trimmed == "" || strings.HasSuffix(trimmed, "/") {
		return "", false, fmt.Errorf("tar entry path %q is not clean", name)
	}
	for _, seg := range strings.Split(trimmed, "/") {
		if seg == "" || seg == "." || seg == ".." {
			return "", false, fmt.Errorf("tar entry path %q contains invalid segment %q", name, seg)
		}
	}
	cleaned := path.Clean(trimmed)
	if cleaned != trimmed || path.IsAbs(cleaned) || cleaned == "." || cleaned == ".." || strings.HasPrefix(cleaned, "../") {
		return "", false, fmt.Errorf("tar entry path %q is not clean", name)
	}
	return cleaned, false, nil
}

func mkdirAllInRoot(root *os.Root, rel string) error {
	parts := strings.Split(rel, "/")
	cur := ""
	for _, seg := range parts {
		if cur == "" {
			cur = seg
		} else {
			cur = cur + "/" + seg
		}
		fi, err := root.Lstat(cur)
		if err == nil {
			if !fi.Mode().IsDir() {
				return fmt.Errorf("%q exists and is not a directory", cur)
			}
			continue
		}
		if !errors.Is(err, fs.ErrNotExist) {
			return err
		}
		if err := root.Mkdir(cur, roomWorkspaceDirMode); err != nil {
			return err
		}
	}
	return nil
}
