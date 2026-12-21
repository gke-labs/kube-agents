package gateway

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"strconv"
	"strings"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Gateway-mediated per-room persistent workspace hydrate/flush over central
// JetStream KV (KV_ROOM_WORKSPACES).
//
// Session pods hold no direct access to KV_ROOM_WORKSPACES. Instead, the
// elected gateway subscribes to lib.RoomWorkspaceAskWildcard, verifies that
// the asking pod (taken from the attested subject token) owns the active
// non-terminal task named in X-KubeAgents-Task, derives the room key
// server-side from the conversation record, and performs the KV read/write
// against RoomWorkspaceStore.
const (
	roomKeyPrefix               = "room-"
	roomKeyHashBytes            = 8
	roomThreadSeparator         = "/"
	roomTeamsMsgInfix           = ";messageid="
	roomSlackDMTrailToken       = "dm"
	roomWorkspaceAskRetry       = 10 * time.Second
	roomWorkspaceAskTimeout     = 10 * time.Second
	roomWorkspaceAsksInFlight   = 32
	roomWorkspaceBucketTTL      = 30 * 24 * time.Hour
	roomWorkspaceTouchDivisor   = 2
	roomWorkspaceNotThisPods    = "the turn is not this pod's"
	roomWorkspaceReadFailed     = "the turn could not be read"
	roomWorkspaceNotEnabled     = "room workspace is not enabled"
	roomWorkspaceNotSurface     = "conversation has no room workspace"
	roomWorkspaceTurnEnded      = "the turn has ended"
	roomWorkspaceInvalidAsk     = "the workspace ask is not well formed"
	roomWorkspaceTooLarge       = "workspace archive exceeds maximum compressed size"
	roomWorkspaceInvalidArchive = "workspace archive is invalid"
	roomWorkspaceConflict       = "workspace was updated concurrently"
	roomWorkspaceStoreFailed    = "workspace store operation failed"
	roomWorkspaceRevZeroString  = "0"
)

var errRoomWorkspaceAskRefused = errors.New("the server refused the room workspace ask subscription (permissions violation)")

// RoomWorkspaceStore abstracts persistence of per-room workspace archives so
// the JetStream KV implementation can be swapped (for example, to object
// storage) without changing the RPC protocol or worker lifecycle.
type RoomWorkspaceStore interface {
	Get(ctx context.Context, key string) (data []byte, rev uint64, created time.Time, found bool, err error)
	Create(ctx context.Context, key string, data []byte) (uint64, error)
	Update(ctx context.Context, key string, data []byte, expectedRev uint64) (uint64, error)
	Put(ctx context.Context, key string, data []byte) (uint64, error)
}

// kvRoomWorkspaceStore backs RoomWorkspaceStore with JetStream KV
// (lib.RoomWorkspacesBucket). Each call fetches a fresh bucket handle from
// client so terminal connection rebuilds never pin a stale handle.
type kvRoomWorkspaceStore struct {
	client *lib.Client
}

func (s kvRoomWorkspaceStore) Get(ctx context.Context, key string) ([]byte, uint64, time.Time, bool, error) {
	kv, err := s.client.KV(ctx, lib.RoomWorkspacesBucket)
	if err != nil {
		return nil, 0, time.Time{}, false, err
	}
	entry, err := kv.Get(ctx, key)
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		return nil, 0, time.Time{}, false, nil
	}
	if err != nil {
		return nil, 0, time.Time{}, false, err
	}
	return entry.Value(), entry.Revision(), entry.Created(), true, nil
}

func (s kvRoomWorkspaceStore) Create(ctx context.Context, key string, data []byte) (uint64, error) {
	kv, err := s.client.KV(ctx, lib.RoomWorkspacesBucket)
	if err != nil {
		return 0, err
	}
	return kv.Create(ctx, key, data)
}

func (s kvRoomWorkspaceStore) Update(ctx context.Context, key string, data []byte, expectedRev uint64) (uint64, error) {
	kv, err := s.client.KV(ctx, lib.RoomWorkspacesBucket)
	if err != nil {
		return 0, err
	}
	return kv.Update(ctx, key, data, expectedRev)
}

func (s kvRoomWorkspaceStore) Put(ctx context.Context, key string, data []byte) (uint64, error) {
	kv, err := s.client.KV(ctx, lib.RoomWorkspacesBucket)
	if err != nil {
		return 0, err
	}
	return kv.Put(ctx, key, data)
}

// roomKeyForConversation maps a conversation key on a multi-thread room
// surface (Slack channels and DMs, Google Chat spaces/DMs, Microsoft Teams) to
// its canonical room key so every thread in the same room shares one workspace.
// Single-use surfaces (discord:, a2a:, console:, trigger:, inject:) and
// malformed or empty keys return ("", false).
func roomKeyForConversation(conv string) (string, bool) {
	if conv == "" {
		return "", false
	}
	if rest, ok := strings.CutPrefix(conv, slackDMPrefix); ok {
		ch, thread, threaded := strings.Cut(rest, roomThreadSeparator)
		if ch == "" || (threaded && (thread == "" || strings.Contains(thread, roomThreadSeparator))) {
			return "", false
		}
		return slackDMPrefix + ch, true
	}
	if rest, ok := strings.CutPrefix(conv, slackKeyPrefix); ok {
		ch, thread, threaded := strings.Cut(rest, roomThreadSeparator)
		if ch == "" || ch == roomSlackDMTrailToken || (threaded && (thread == "" || strings.Contains(thread, roomThreadSeparator))) {
			return "", false
		}
		return slackKeyPrefix + ch, true
	}
	if strings.HasPrefix(conv, gchatKeyPrefix) {
		if space, _, ok := gchatSpaceThread(conv); ok {
			return gchatKeyPrefix + space, true
		}
		// Bare gchat:spaces/<S> (without /threads/ or space/ prefix).
		if rest, ok := strings.CutPrefix(conv, gchatKeyPrefix); ok && gchatIsSpaceName(rest) {
			return gchatKeyPrefix + rest, true
		}
		return "", false
	}
	if rest, ok := strings.CutPrefix(conv, teamsKeyPrefix); ok {
		base, _, _ := strings.Cut(rest, roomTeamsMsgInfix)
		if base == "" {
			return "", false
		}
		return teamsKeyPrefix + base, true
	}
	return "", false
}

// roomWorkspaceKVKey hashes a canonical roomKey into a deterministic, valid
// NATS KV key matching [A-Za-z0-9_-].
func roomWorkspaceKVKey(roomKey string) string {
	sum := sha256.Sum256([]byte(roomKey))
	return roomKeyPrefix + hex.EncodeToString(sum[:roomKeyHashBytes])
}

func (g *Gateway) roomWorkspaceStore() RoomWorkspaceStore {
	if g.roomStore != nil {
		return g.roomStore
	}
	return kvRoomWorkspaceStore{client: g.client}
}

func (g *Gateway) roomClock() time.Time {
	if g.roomNow != nil {
		return g.roomNow()
	}
	return time.Now()
}

// startRoomWorkspaceAsks subscribes to every session pod's workspace ask on
// the elected gateway and answers each only on the asking pod's own reply
// namespace.
func (g *Gateway) startRoomWorkspaceAsks(ctx context.Context) {
	inFlight := newSessionCredentialAsks(roomWorkspaceAsksInFlight)
	denied := make(chan struct{}, 1)
	remove := g.client.OnAsyncError(func(err error) {
		if isRoomWorkspaceAskRefusal(err) {
			select {
			case denied <- struct{}{}:
			default:
			}
		}
	})
	go func() {
		defer remove()
		for {
			select {
			case <-denied:
			default:
			}
			sub, err := g.client.SubscribeCore(lib.RoomWorkspaceAskWildcard, func(m *nats.Msg) {
				pod, err := lib.ParseRoomWorkspaceAskSubject(m.Subject)
				if err != nil || !lib.ValidRoomWorkspaceReplySubject(pod, m.Reply) {
					g.log.Info("room workspace ask dropped: no reply subject in the pod's own namespace", "subject", m.Subject)
					return
				}
				if !inFlight.take(pod) {
					g.log.Info("room workspace ask dropped: the pod's last ask is still in hand, or the gateway is at its bound", "pod", pod)
					return
				}
				go func(m *nats.Msg) {
					defer inFlight.release(pod)
					reply := g.handleRoomWorkspaceAsk(ctx, pod, m)
					if reply == nil {
						return
					}
					if err := m.RespondMsg(reply); err != nil {
						g.log.Warn("room workspace answer failed", "pod", pod, "err", err)
					}
				}(m)
			})
			if err == nil {
				select {
				case <-ctx.Done():
					sub.Stop()
					return
				case <-denied:
					sub.Stop()
					err = errRoomWorkspaceAskRefused
				}
			}
			g.log.Warn("room workspace ask subscription failed; retrying", "err", err, "in", roomWorkspaceAskRetry)
			select {
			case <-ctx.Done():
				return
			case <-time.After(roomWorkspaceAskRetry):
			}
		}
	}()
}

func isRoomWorkspaceAskRefusal(err error) bool {
	if err == nil {
		return false
	}
	text := err.Error()
	return (errors.Is(err, nats.ErrPermissionViolation) || strings.Contains(text, "Permissions Violation")) &&
		strings.Contains(text, "Subscription to \""+lib.RoomWorkspaceAskWildcard+"\"")
}

func roomWorkspaceReply(status, rev, errText string, data []byte) *nats.Msg {
	resp := nats.NewMsg("")
	resp.Header.Set(lib.RoomWorkspaceHeaderStatus, status)
	if rev != "" {
		resp.Header.Set(lib.RoomWorkspaceHeaderRev, rev)
	}
	if errText != "" {
		resp.Header.Set(lib.RoomWorkspaceHeaderError, errText)
	}
	resp.Data = data
	return resp
}

// handleRoomWorkspaceAsk authenticates pod's workspace ask against the active
// task record, derives the room key server-side from the conversation, and
// serves hydrate or flush against RoomWorkspaceStore.
func (g *Gateway) handleRoomWorkspaceAsk(ctx context.Context, pod string, m *nats.Msg) *nats.Msg {
	if !g.cfg.RoomWorkspace {
		return roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceNotEnabled, nil)
	}
	if m == nil {
		return roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceInvalidAsk, nil)
	}
	op := strings.TrimSpace(m.Header.Get(lib.RoomWorkspaceHeaderOp))
	taskID := strings.TrimSpace(m.Header.Get(lib.RoomWorkspaceHeaderTask))
	if !lib.ValidRoomWorkspaceTaskID(taskID) {
		return roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceInvalidAsk, nil)
	}
	var expectedRev uint64
	var force bool
	switch op {
	case lib.RoomWorkspaceOpHydrate:
	case lib.RoomWorkspaceOpFlush:
		if len(m.Data) > lib.RoomWorkspaceMaxCompressedBytes {
			return roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceTooLarge, nil)
		}
		force = strings.TrimSpace(m.Header.Get(lib.RoomWorkspaceHeaderForce)) == lib.RoomWorkspaceForceTrue
		if revRaw := strings.TrimSpace(m.Header.Get(lib.RoomWorkspaceHeaderRev)); revRaw != "" {
			parsed, err := strconv.ParseUint(revRaw, 10, 64)
			if err != nil {
				return roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceInvalidAsk, nil)
			}
			expectedRev = parsed
		}
	default:
		return roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceInvalidAsk, nil)
	}

	ctx, cancel := context.WithTimeout(ctx, roomWorkspaceAskTimeout)
	defer cancel()

	roomKey, correlationID, failReply := g.verifyRoomWorkspaceCaller(ctx, pod, taskID, op)
	if failReply != nil {
		return failReply
	}

	kvKey := roomWorkspaceKVKey(roomKey)
	store := g.roomWorkspaceStore()

	switch op {
	case lib.RoomWorkspaceOpHydrate:
		data, rev, created, found, err := store.Get(ctx, kvKey)
		if err != nil {
			g.log.Warn("room workspace hydrate failed", lib.LogKeyTask, taskID, correlationAttr(correlationID), "pod", pod, "kvKey", kvKey, "err", err)
			return roomWorkspaceReply(lib.RoomWorkspaceStatusRetry, "", roomWorkspaceStoreFailed, nil)
		}
		if !found {
			return roomWorkspaceReply(lib.RoomWorkspaceStatusEmpty, roomWorkspaceRevZeroString, "", nil)
		}
		// Keep active read-only rooms from aging out past the 30d bucket TTL:
		// when an entry is past half its TTL, perform a best-effort CAS touch.
		if !created.IsZero() && g.roomClock().Sub(created) > roomWorkspaceBucketTTL/roomWorkspaceTouchDivisor {
			if touchedRev, terr := store.Update(ctx, kvKey, data, rev); terr == nil {
				rev = touchedRev
			} else {
				g.log.Debug("room workspace TTL refresh skipped", lib.LogKeyTask, taskID, correlationAttr(correlationID), "kvKey", kvKey, "err", terr)
			}
		}
		return roomWorkspaceReply(lib.RoomWorkspaceStatusOK, strconv.FormatUint(rev, 10), "", data)

	case lib.RoomWorkspaceOpFlush:
		if err := lib.ValidateRoomArchive(m.Data, lib.RoomWorkspaceMaxCompressedBytes, lib.RoomWorkspaceMaxUnpackedBytes, lib.RoomWorkspaceMaxFiles); err != nil {
			g.log.Warn("room workspace flush rejected: invalid archive", lib.LogKeyTask, taskID, correlationAttr(correlationID), "pod", pod, "err", err)
			return roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceInvalidArchive, nil)
		}
		var (
			newRev uint64
			err    error
		)
		switch {
		case force:
			newRev, err = store.Put(ctx, kvKey, m.Data)
		case expectedRev == 0:
			newRev, err = store.Create(ctx, kvKey, m.Data)
		default:
			newRev, err = store.Update(ctx, kvKey, m.Data, expectedRev)
		}
		if err != nil {
			if !force && isRevisionConflict(err) {
				return roomWorkspaceReply(lib.RoomWorkspaceStatusConflict, "", roomWorkspaceConflict, nil)
			}
			g.log.Warn("room workspace flush failed", lib.LogKeyTask, taskID, correlationAttr(correlationID), "pod", pod, "kvKey", kvKey, "force", force, "err", err)
			return roomWorkspaceReply(lib.RoomWorkspaceStatusRetry, "", roomWorkspaceStoreFailed, nil)
		}
		return roomWorkspaceReply(lib.RoomWorkspaceStatusOK, strconv.FormatUint(newRev, 10), "", nil)

	default:
		return roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceInvalidAsk, nil)
	}
}

func findTaskIndex(rec *SessionRecord, taskID string) int {
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == taskID {
			return i
		}
	}
	return -1
}

// isDelegatingParentRoomOp reports whether taskID is a non-terminal,
// non-canceled parent task on rec that was assigned to pod and has already
// minted child tasks, for either flush or rebase-hydrate. During delegation
// handover, rec.ActiveTask moves to the child (and a fast wake may rotate
// rec.PodName), while the parent pod may still be finishing its clean flush
// (or rebasing after a CAS conflict) before publishing its completed terminal.
func isDelegatingParentRoomOp(rec *SessionRecord, idx int, pod, op string) bool {
	if (op != lib.RoomWorkspaceOpFlush && op != lib.RoomWorkspaceOpHydrate) || idx < 0 || idx >= len(rec.Tasks) {
		return false
	}
	ref := rec.Tasks[idx]
	if ref.TerminalObserved || ref.Canceled || len(ref.Children) == 0 {
		return false
	}
	return ref.Addressee == pod || (ref.Addressee == "" && sessionTurnCredentialPod(rec, pod) == pod)
}

// verifyRoomWorkspaceCaller confirms that taskID is an active, non-terminal,
// non-detached task assigned to pod (or, for flush/rebase-hydrate, a
// non-terminal, non-canceled delegating parent task assigned to pod with minted
// children) and returns the server-derived room key and the task's correlation
// ID. The session lock is released before any ROOM_WORKSPACES KV I/O runs.
func (g *Gateway) verifyRoomWorkspaceCaller(ctx context.Context, pod, taskID, op string) (string, string, *nats.Msg) {
	key, err := g.lookupTaskSession(ctx, taskID)
	if err != nil {
		return "", "", roomWorkspaceReply(lib.RoomWorkspaceStatusRetry, "", roomWorkspaceReadFailed, nil)
	}
	if key == "" {
		return "", "", roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceNotThisPods, nil)
	}
	if pre, err := g.reg.Get(ctx, key); err == nil && pre != nil && pre.PodName != "" &&
		sessionTurnCredentialPod(pre, pod) != pod &&
		!isDelegatingParentRoomOp(pre, findTaskIndex(pre, taskID), pod, op) {
		return "", "", roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceNotThisPods, nil)
	}

	l := g.lockSession(key)
	l.Lock()
	defer l.Unlock()

	var rec *SessionRecord
	if err := withRetry(kvRetryAttempts, func() error {
		var e error
		rec, e = g.reg.Get(ctx, key)
		return e
	}); err != nil {
		g.log.Warn("room workspace ask refused: conversation could not be read", lib.LogKeyTask, taskID, "err", err)
		return "", "", roomWorkspaceReply(lib.RoomWorkspaceStatusRetry, "", roomWorkspaceReadFailed, nil)
	}
	if rec == nil {
		return "", "", roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceNotThisPods, nil)
	}
	idx := findTaskIndex(rec, taskID)
	delegatingOp := isDelegatingParentRoomOp(rec, idx, pod, op)
	if rec.PodName == "" && !delegatingOp {
		// Cold pod whose spawn has not finished storing PodName yet: retryable.
		return "", "", roomWorkspaceReply(lib.RoomWorkspaceStatusRetry, "", roomWorkspaceReadFailed, nil)
	}
	if sessionTurnCredentialPod(rec, pod) != pod && !delegatingOp {
		g.log.Warn("room workspace ask refused: pod does not run the task's conversation", lib.LogKeyTask, taskID, correlationAttr(rec.correlationFor(taskID)), "pod", pod)
		return "", "", roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceNotThisPods, nil)
	}
	if idx < 0 {
		return "", "", roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceNotThisPods, nil)
	}
	ref := rec.Tasks[idx]
	active := rec.ActiveTask != nil && rec.ActiveTask.TaskID == taskID && !rec.ActiveTask.Detached
	if ref.TerminalObserved || ref.Canceled || (!active && !delegatingOp) {
		return "", "", roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceTurnEnded, nil)
	}
	roomKey, ok := roomKeyForConversation(rec.Key)
	if !ok {
		return "", "", roomWorkspaceReply(lib.RoomWorkspaceStatusError, "", roomWorkspaceNotSurface, nil)
	}
	return roomKey, rec.correlationFor(taskID), nil
}
