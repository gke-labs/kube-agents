package workeradapter

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nuid"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Per-room persistent workspace hydrate/flush in the session worker adapter.
//
// When a turn's submission carries lib.RoomWorkspacePart(), the adapter
// hydrates the room's compressed archive from the gateway into
// Config.RoomWorkspaceDir (/scratch/room) after capability verification and
// before the harness starts, setting A2A_ROOM_DIR in the harness environment.
// After a clean harness exit and before publishing completion, it snapshots the
// directory, skips unchanged trees, and flushes changes with CAS revision
// checking. On conflict it performs up to roomWorkspaceRebaseRetries clean
// 3-way delta rebases against the latest room revision before falling back to
// one forced last-writer-wins Put.
const (
	// roomWorkspaceRPCWindow and roomWorkspaceRPCAttempt match
	// turnCredentialFetchWindow and turnCredentialFetchAttempt so cold starts
	// and gateway leadership transitions ride out cleanly within a tight bound.
	roomWorkspaceRPCWindow  = 10 * time.Second
	roomWorkspaceRPCAttempt = 2 * time.Second
	// roomWorkspaceFlushTimeout bounds the entire post-turn flush including
	// conflict rebase retries; roomWorkspaceEvictFlushTimeout bounds a
	// fallback flush on a delegated turn receiving SIGTERM during drain.
	roomWorkspaceFlushTimeout      = 30 * time.Second
	roomWorkspaceEvictFlushTimeout = 5 * time.Second
	roomWorkspaceRebaseRetries     = 3
	roomWorkspaceDirMode           = fs.FileMode(0o700)
	roomWorkspaceFileMode          = fs.FileMode(0o600)
	roomWorkspaceRebaseTmpPrefix   = "room-workspace-rebase-"
)

var (
	errRoomWorkspaceRefused = errors.New("the gateway refused the room workspace request")
	errRoomWorkspaceNoBus   = errors.New("no bus connection")
)

// roomWorkspaceClient is the transport seam for room workspace hydrate/flush.
type roomWorkspaceClient interface {
	Hydrate(ctx context.Context, task string) (data []byte, rev uint64, err error)
	Flush(ctx context.Context, task string, data []byte, expectedRev uint64, force bool) (newRev uint64, conflict bool, err error)
}

// natsRoomWorkspaceClient talks to the gateway on
// lib.RoomWorkspaceAskSubject(pod) and receives answers on
// lib.RoomWorkspaceReplySubject(pod, <nuid>).
type natsRoomWorkspaceClient struct {
	nc      *nats.Conn
	pod     string
	window  time.Duration
	attempt time.Duration
}

func (c natsRoomWorkspaceClient) Hydrate(ctx context.Context, task string) ([]byte, uint64, error) {
	msg, err := c.request(ctx, lib.RoomWorkspaceOpHydrate, task, 0, false, nil)
	if err != nil {
		return nil, 0, err
	}
	status := strings.TrimSpace(msg.Header.Get(lib.RoomWorkspaceHeaderStatus))
	switch status {
	case lib.RoomWorkspaceStatusEmpty:
		return nil, 0, nil
	case lib.RoomWorkspaceStatusOK:
		rev, err := parseRoomRev(msg.Header.Get(lib.RoomWorkspaceHeaderRev))
		if err != nil {
			return nil, 0, fmt.Errorf("room workspace hydrate rev: %w", err)
		}
		return msg.Data, rev, nil
	default:
		return nil, 0, fmt.Errorf("room workspace hydrate: unexpected status %q", status)
	}
}

func (c natsRoomWorkspaceClient) Flush(ctx context.Context, task string, data []byte, expectedRev uint64, force bool) (uint64, bool, error) {
	msg, err := c.request(ctx, lib.RoomWorkspaceOpFlush, task, expectedRev, force, data)
	if err != nil {
		return 0, false, err
	}
	status := strings.TrimSpace(msg.Header.Get(lib.RoomWorkspaceHeaderStatus))
	switch status {
	case lib.RoomWorkspaceStatusConflict:
		return 0, true, nil
	case lib.RoomWorkspaceStatusOK:
		rev, err := parseRoomRev(msg.Header.Get(lib.RoomWorkspaceHeaderRev))
		if err != nil {
			return 0, false, fmt.Errorf("room workspace flush rev: %w", err)
		}
		return rev, false, nil
	default:
		return 0, false, fmt.Errorf("room workspace flush: unexpected status %q", status)
	}
}

func (c natsRoomWorkspaceClient) request(ctx context.Context, op, task string, expectedRev uint64, force bool, data []byte) (*nats.Msg, error) {
	if c.nc == nil {
		return nil, errRoomWorkspaceNoBus
	}
	if !lib.ValidRoomWorkspaceTaskID(task) {
		return nil, fmt.Errorf("room workspace %s: invalid task id %q", op, task)
	}
	window, attempt := c.window, c.attempt
	if window <= 0 {
		window = roomWorkspaceRPCWindow
	}
	if attempt <= 0 {
		attempt = roomWorkspaceRPCAttempt
	}
	reply := lib.RoomWorkspaceReplySubject(c.pod, nuid.Next())
	sub, err := c.nc.SubscribeSync(reply)
	if err != nil {
		return nil, fmt.Errorf("subscribing to room workspace reply: %w", err)
	}
	defer func() { _ = sub.Unsubscribe() }()

	ctx, cancel := context.WithTimeout(ctx, window)
	defer cancel()

	var last error
	for {
		wait := attempt
		if dl, ok := ctx.Deadline(); ok && time.Until(dl) < wait {
			wait = time.Until(dl)
		}
		if wait <= 0 {
			if last != nil {
				return nil, last
			}
			return nil, context.DeadlineExceeded
		}
		req := nats.NewMsg(lib.RoomWorkspaceAskSubject(c.pod))
		req.Reply = reply
		req.Header.Set(lib.RoomWorkspaceHeaderOp, op)
		req.Header.Set(lib.RoomWorkspaceHeaderTask, task)
		if op == lib.RoomWorkspaceOpFlush {
			req.Header.Set(lib.RoomWorkspaceHeaderRev, strconv.FormatUint(expectedRev, 10))
			if force {
				req.Header.Set(lib.RoomWorkspaceHeaderForce, lib.RoomWorkspaceForceTrue)
			}
		}
		req.Data = data
		if err := c.nc.PublishMsg(req); err != nil {
			return nil, fmt.Errorf("sending room workspace %s: %w", op, err)
		}
		actx, acancel := context.WithTimeout(ctx, wait)
		msg, err := readRoomWorkspaceAnswers(actx, sub, &last)
		acancel()
		switch {
		case msg != nil:
			return msg, nil
		case err != nil:
			return nil, err
		case ctx.Err() != nil:
			if last != nil {
				return nil, last
			}
			return nil, ctx.Err()
		}
	}
}

func readRoomWorkspaceAnswers(actx context.Context, sub *nats.Subscription, last *error) (*nats.Msg, error) {
	for {
		m, err := sub.NextMsgWithContext(actx)
		if err != nil {
			return nil, nil
		}
		status := strings.TrimSpace(m.Header.Get(lib.RoomWorkspaceHeaderStatus))
		errText := strings.TrimSpace(m.Header.Get(lib.RoomWorkspaceHeaderError))
		switch status {
		case lib.RoomWorkspaceStatusOK, lib.RoomWorkspaceStatusEmpty, lib.RoomWorkspaceStatusConflict:
			return m, nil
		case lib.RoomWorkspaceStatusRetry:
			*last = fmt.Errorf("%w: %s", errRoomWorkspaceRefused, errText)
		case lib.RoomWorkspaceStatusError:
			return nil, fmt.Errorf("%w: %s", errRoomWorkspaceRefused, errText)
		default:
			return nil, fmt.Errorf("room workspace reply: unknown status %q", status)
		}
	}
}

func parseRoomRev(raw string) (uint64, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return 0, errors.New("missing revision header")
	}
	return strconv.ParseUint(raw, 10, 64)
}

type roomWorkspaceState struct {
	dir      string
	hydrated bool
	flushed  bool
	baseRev  uint64
	baseline lib.RoomSnapshot
}

func (a *adapter) roomWorkspaceClientFor() roomWorkspaceClient {
	if a.roomClient != nil {
		return a.roomClient
	}
	return natsRoomWorkspaceClient{nc: a.nc, pod: a.cfg.Addressee()}
}

func (a *adapter) resetRoomWorkspaceFlushed() {
	if a.roomWS != nil {
		a.roomWS.flushed = false
	}
}

// prepareRoomWorkspace cleans Config.RoomWorkspaceDir on session pods and
// hydrates the room's workspace archive before the harness starts when origin
// carries lib.RoomWorkspacePart(). Cleaning before Hydrate ensures a reused
// pod never exposes stale unflushed files from a prior failed or canceled turn
// if Hydrate fails transiently or room workspaces are toggled off. On any
// error it logs a warning, marks the workspace unhydrated (so flush is skipped
// and never clobbers the room), and returns "" so the turn proceeds without
// A2A_ROOM_DIR.
func (a *adapter) prepareRoomWorkspace(ctx context.Context, origin *lib.Envelope) string {
	a.roomWS = nil
	if a.cfg.ProfileExecutor || a.cfg.RoomWorkspaceDir == "" {
		return ""
	}
	dir := a.cfg.RoomWorkspaceDir
	if err := cleanRoomDir(dir); err != nil {
		a.log.Warn("room workspace directory could not be cleaned; skipping room workspace for this turn", "dir", dir, "err", err)
		return ""
	}
	if origin == nil {
		return ""
	}
	var m lib.Message
	if json.Unmarshal(origin.Payload, &m) != nil {
		return ""
	}
	has, err := lib.HasRoomWorkspacePart(m.Parts)
	if err != nil {
		a.log.Warn("room workspace marker could not be read; running without room workspace", "err", err)
		return ""
	}
	if !has {
		return ""
	}
	data, rev, err := a.roomWorkspaceClientFor().Hydrate(ctx, origin.TaskID)
	if err != nil {
		a.log.Warn("room workspace hydrate failed; skipping room workspace for this turn", "dir", dir, "err", err)
		return ""
	}
	if len(data) > 0 {
		if err := lib.UnpackRoomDir(data, dir, lib.RoomWorkspaceMaxUnpackedBytes, lib.RoomWorkspaceMaxFiles); err != nil {
			a.log.Warn("room workspace unpack failed; skipping room workspace for this turn", "dir", dir, "err", err)
			_ = cleanRoomDir(dir)
			return ""
		}
	}
	snap, err := lib.SnapshotRoomDir(dir)
	if err != nil {
		a.log.Warn("room workspace baseline snapshot failed; skipping room workspace for this turn", "dir", dir, "err", err)
		_ = cleanRoomDir(dir)
		return ""
	}
	a.roomWS = &roomWorkspaceState{
		dir:      dir,
		hydrated: true,
		baseRev:  rev,
		baseline: snap,
	}
	a.log.Info("room workspace hydrated", "dir", dir, "rev", rev, "files", len(snap.Files), "dirs", len(snap.Dirs))
	return dir
}

// flushRoomWorkspace snapshots the room directory after a clean harness exit
// (or before delegation handover), skips unchanged trees, and flushes changes
// back to the gateway using CAS. Conflicts trigger up to
// roomWorkspaceRebaseRetries clean 3-way delta rebases before one forced
// last-writer-wins fallback Put.
func (a *adapter) flushRoomWorkspace(ctx context.Context) {
	a.flushRoomWorkspaceBounded(ctx, roomWorkspaceFlushTimeout)
}

func (a *adapter) flushRoomWorkspaceBounded(ctx context.Context, timeout time.Duration) {
	ws := a.roomWS
	if ws == nil || !ws.hydrated || ws.flushed {
		return
	}
	fctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	current, err := lib.SnapshotRoomDir(ws.dir)
	if err != nil {
		a.log.Warn("room workspace snapshot failed; skipping flush", "dir", ws.dir, "err", err)
		return
	}
	if current.Digest == ws.baseline.Digest {
		ws.flushed = true
		return
	}

	packed, err := lib.PackRoomDir(ws.dir, lib.RoomWorkspaceMaxCompressedBytes, lib.RoomWorkspaceMaxUnpackedBytes, lib.RoomWorkspaceMaxFiles)
	if err != nil {
		a.log.Warn("room workspace pack failed; skipping flush", "dir", ws.dir, "err", err)
		return
	}

	delta := computeRoomDelta(ws.baseline, current)
	client := a.roomWorkspaceClientFor()

	newRev, conflict, err := client.Flush(fctx, a.taskID, packed, ws.baseRev, false)
	if err != nil {
		a.log.Warn("room workspace flush failed", "dir", ws.dir, "rev", ws.baseRev, "err", err)
		return
	}
	if !conflict {
		ws.baseRev = newRev
		ws.baseline = current
		ws.flushed = true
		a.log.Info("room workspace flushed", "dir", ws.dir, "rev", newRev, "bytes", len(packed))
		return
	}

	// Keep remoteRev local during rebase/forced fallback: ws.dir on disk
	// still holds the pre-rebase tree (without peer changes), so ws.baseRev
	// and ws.baseline must NOT advance here. If a rebased flush fails
	// transiently or resetRoomWorkspaceFlushed re-arms flushing after a failed
	// delegation handover, a subsequent flush still diffs from ws.baseline
	// and triggers CAS rebase rather than clobbering peer files.
	lastPacked := packed
	for attempt := 1; attempt <= roomWorkspaceRebaseRetries; attempt++ {
		remoteData, remoteRev, err := client.Hydrate(fctx, a.taskID)
		if err != nil {
			a.log.Warn("room workspace rebase hydrate failed; aborting flush", "attempt", attempt, "err", err)
			return
		}
		rebased, err := rebaseRoomArchive(remoteData, delta)
		if err != nil {
			a.log.Warn("room workspace rebase failed; aborting flush", "attempt", attempt, "err", err)
			return
		}
		lastPacked = rebased

		newRev, conflict, err := client.Flush(fctx, a.taskID, rebased, remoteRev, false)
		if err != nil {
			a.log.Warn("room workspace rebased flush failed", "attempt", attempt, "rev", remoteRev, "err", err)
			return
		}
		if !conflict {
			ws.flushed = true
			a.log.Info("room workspace flushed after rebase", "dir", ws.dir, "attempt", attempt, "rev", newRev, "bytes", len(rebased))
			return
		}
	}

	a.log.Warn("room workspace flush still conflicted after rebase retries; forcing last-writer-wins put",
		"dir", ws.dir, "retries", roomWorkspaceRebaseRetries)
	forcedRev, _, err := client.Flush(fctx, a.taskID, lastPacked, 0, true)
	if err != nil {
		a.log.Warn("room workspace forced flush failed", "dir", ws.dir, "err", err)
		return
	}
	ws.flushed = true
	a.log.Info("room workspace flushed via forced fallback", "dir", ws.dir, "rev", forcedRev, "bytes", len(lastPacked))
}

type roomDelta struct {
	written     map[string][]byte
	deleted     []string
	createdDirs []string
	deletedDirs []string
}

func computeRoomDelta(baseline, current lib.RoomSnapshot) roomDelta {
	d := roomDelta{written: make(map[string][]byte)}
	for rel, cur := range current.Files {
		base, existed := baseline.Files[rel]
		if !existed || !bytes.Equal(base, cur) {
			d.written[rel] = cur
		}
	}
	for rel := range baseline.Files {
		if _, ok := current.Files[rel]; !ok {
			d.deleted = append(d.deleted, rel)
		}
	}
	slices.Sort(d.deleted)

	baseDirs := make(map[string]bool, len(baseline.Dirs))
	for _, dir := range baseline.Dirs {
		baseDirs[dir] = true
	}
	curDirs := make(map[string]bool, len(current.Dirs))
	for _, dir := range current.Dirs {
		curDirs[dir] = true
		if !baseDirs[dir] {
			d.createdDirs = append(d.createdDirs, dir)
		}
	}
	for _, dir := range baseline.Dirs {
		if !curDirs[dir] {
			d.deletedDirs = append(d.deletedDirs, dir)
		}
	}
	slices.Sort(d.createdDirs)
	// Sort deleted directories deepest-first so nested empty dirs are removed
	// before their parents.
	slices.SortFunc(d.deletedDirs, func(a, b string) int {
		da := strings.Count(a, "/")
		db := strings.Count(b, "/")
		if da != db {
			return db - da
		}
		return strings.Compare(b, a)
	})
	return d
}

func rebaseRoomArchive(remoteData []byte, delta roomDelta) ([]byte, error) {
	tmpDir, err := os.MkdirTemp("", roomWorkspaceRebaseTmpPrefix)
	if err != nil {
		return nil, fmt.Errorf("create rebase temp dir: %w", err)
	}
	defer func() { _ = os.RemoveAll(tmpDir) }()

	if len(remoteData) > 0 {
		if err := lib.UnpackRoomDir(remoteData, tmpDir, lib.RoomWorkspaceMaxUnpackedBytes, lib.RoomWorkspaceMaxFiles); err != nil {
			return nil, fmt.Errorf("unpack latest revision: %w", err)
		}
	}
	if err := applyRoomDelta(tmpDir, delta); err != nil {
		return nil, fmt.Errorf("apply turn delta: %w", err)
	}
	packed, err := lib.PackRoomDir(tmpDir, lib.RoomWorkspaceMaxCompressedBytes, lib.RoomWorkspaceMaxUnpackedBytes, lib.RoomWorkspaceMaxFiles)
	if err != nil {
		return nil, fmt.Errorf("pack rebased workspace: %w", err)
	}
	return packed, nil
}

func applyRoomDelta(dir string, delta roomDelta) error {
	for _, rel := range delta.deleted {
		target := filepath.Join(dir, filepath.FromSlash(rel))
		fi, err := os.Lstat(target)
		if errors.Is(err, fs.ErrNotExist) || errors.Is(err, syscall.ENOTDIR) {
			continue
		}
		if err != nil {
			return err
		}
		if fi.Mode().IsRegular() {
			if err := os.Remove(target); err != nil && !errors.Is(err, fs.ErrNotExist) {
				return err
			}
		}
	}
	// Remove directories deleted by this turn only when empty: if another
	// thread added a file under a deleted directory, keep that directory and
	// the peer's file intact. ENOTDIR means a peer replaced an ancestor
	// directory with a regular file, so the deleted subtree is already gone.
	for _, rel := range delta.deletedDirs {
		target := filepath.Join(dir, filepath.FromSlash(rel))
		fi, err := os.Lstat(target)
		if errors.Is(err, fs.ErrNotExist) || errors.Is(err, syscall.ENOTDIR) {
			continue
		}
		if err != nil {
			return err
		}
		if fi.IsDir() {
			_ = os.Remove(target)
		}
	}
	for _, rel := range delta.createdDirs {
		if err := ensureDirPathReplacingFile(dir, rel); err != nil {
			return err
		}
	}
	writtenPaths := make([]string, 0, len(delta.written))
	for rel := range delta.written {
		writtenPaths = append(writtenPaths, rel)
	}
	slices.Sort(writtenPaths)
	for _, rel := range writtenPaths {
		if err := ensureParentDirsReplacingFile(dir, rel); err != nil {
			return err
		}
		target := filepath.Join(dir, filepath.FromSlash(rel))
		if fi, err := os.Lstat(target); err == nil && fi.IsDir() {
			if err := os.RemoveAll(target); err != nil {
				return err
			}
		}
		if err := os.WriteFile(target, delta.written[rel], roomWorkspaceFileMode); err != nil {
			return err
		}
	}
	return nil
}

func ensureParentDirsReplacingFile(baseDir, rel string) error {
	parent := path.Dir(rel)
	if parent == "." || parent == "" {
		return nil
	}
	return ensureDirPathReplacingFile(baseDir, parent)
}

func ensureDirPathReplacingFile(baseDir, rel string) error {
	cur := baseDir
	for _, seg := range strings.Split(rel, "/") {
		cur = filepath.Join(cur, seg)
		fi, err := os.Lstat(cur)
		if err == nil {
			if fi.IsDir() {
				continue
			}
			if err := os.Remove(cur); err != nil {
				return err
			}
		} else if !errors.Is(err, fs.ErrNotExist) {
			return err
		}
		if err := os.Mkdir(cur, roomWorkspaceDirMode); err != nil {
			return err
		}
	}
	return nil
}

// cleanRoomDir ensures dir exists as an empty directory without removing dir
// itself if it already exists as a directory.
func cleanRoomDir(dir string) error {
	fi, err := os.Lstat(dir)
	if errors.Is(err, fs.ErrNotExist) {
		return os.MkdirAll(dir, roomWorkspaceDirMode)
	}
	if err != nil {
		return err
	}
	if !fi.IsDir() {
		if err := os.RemoveAll(dir); err != nil {
			return err
		}
		return os.MkdirAll(dir, roomWorkspaceDirMode)
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	for _, e := range entries {
		if err := os.RemoveAll(filepath.Join(dir, e.Name())); err != nil {
			return err
		}
	}
	return nil
}
