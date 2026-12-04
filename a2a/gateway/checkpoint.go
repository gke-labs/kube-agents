package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A context checkpoint is a session's own summary of its conversation so
// far, kept so that a fresh pod after a reap starts from the summary plus
// the turns after it, rather than from whatever transcript turns fit
// primerCap. The worker publishes it as lib.ArtifactContextCheckpoint; the
// gateway keeps the newest one per conversation under one key in
// session-state and deletes it with the record.
//
// One live key, overwritten in place, is safe under the bucket's hourly
// compaction (kv-compact purges delete markers older than its horizon and
// never touches a live key). Nothing here reads history or a deleted key.

// checkpointKeyPrefix keys a conversation's checkpoint: ctx.<token>, where
// the token is the conversation's record token (kvKey), so the two can't
// collide and the "sessions.>" listing never sees a checkpoint.
const checkpointKeyPrefix = "ctx."

// checkpointSweepBatch bounds the checkpoints one sweep visits, so a pass
// stays inside the reap pass's budget on a bucket with many of them; the
// next pass carries on from its cursor.
const checkpointSweepBatch = 200

// checkpointKey maps a session key onto its checkpoint's KV key.
func checkpointKey(sessionKey string) string {
	return checkpointKeyPrefix + strings.TrimPrefix(kvKey(sessionKey), sessionKeyPrefix)
}

// sessionKeyPrefix is the record listing's prefix kvKey writes.
const sessionKeyPrefix = "sessions."

// ContextCheckpoint is one conversation's stored checkpoint.
type ContextCheckpoint struct {
	// SessionKey and ContextID name the conversation it was written for. A
	// record re-created under the same key is a different conversation and
	// doesn't read it (applies).
	SessionKey string `json:"sessionKey"`
	ContextID  string `json:"contextId"`
	// Text is the summary, scrubbed when written, at most
	// lib.ContextCheckpointTextCap bytes.
	Text string `json:"text"`
	// Through is the task whose turn produced it: the summary covers the
	// conversation's turns before that one, so a primer replays that task's
	// turn and the ones after it verbatim.
	Through string `json:"through"`
	// WrittenAt is when the gateway stored it.
	WrittenAt time.Time `json:"writtenAt"`
	// Authors are the people whose words the summary carries: the writing
	// incarnation's author set (SessionRecord.SessionAuthors) at the time.
	// A pod that reads the summary is checked against them on delegation,
	// as a pod that reads transcript turns is checked against theirs.
	// AuthorsUnknown marks a set that didn't list everyone, and
	// AuthorsSince is when its oldest entry was added, for the record only.
	// These ids live as long as the checkpoint (checkpointAuthorsLive).
	Authors        []TaskRequester `json:"authors,omitempty"`
	AuthorsUnknown bool            `json:"authorsUnknown,omitempty"`
	AuthorsSince   time.Time       `json:"authorsSince,omitzero"`
}

// applies reports whether cp may stand in for rec's turns up to its
// Through task: written for this conversation, within the size bound, and
// naming a task still in rec's history. It returns the index of that task in
// rec.Tasks.
func (cp *ContextCheckpoint) applies(rec *SessionRecord) (int, bool) {
	if cp == nil || cp.SessionKey != rec.Key || cp.ContextID != rec.ContextID || cp.Through == "" {
		return 0, false
	}
	if strings.TrimSpace(cp.Text) == "" || len(cp.Text) > lib.ContextCheckpointTextCap || !utf8.ValidString(cp.Text) {
		return 0, false
	}
	for i, ref := range rec.Tasks {
		if ref.ID == cp.Through {
			return i, true
		}
	}
	return 0, false
}

// checkpointAuthorsLive is the one place that decides how long a
// checkpoint's author set may be used. The hashed ids tied to a checkpoint
// live as long as its text: until the checkpoint is deleted with its record
// at SessionTTL, by the orphan sweep, or by forget_all. A
// delegation from a resumed conversation is therefore checked against
// everyone it summarizes, whatever the day. Only these ids outlive AskTTL.
// The incarnation's live author set and the request text keep that bound:
// the primer seeds the live set with a fresh age (buildRehydrationPrimer),
// so the ask bound still clears it a day after the copy was made, and the
// next rehydration copies the ids in again from the checkpoint. A
// checkpoint with no set on record names nobody to check a delegation
// against, so it isn't replayed.
func checkpointAuthorsLive(cp *ContextCheckpoint) bool {
	return len(cp.Authors) > 0 || cp.AuthorsUnknown
}

// GetCheckpoint returns the conversation's checkpoint, or nil if it has none.
// A value that doesn't decode is reported as none: it's a cache, and the
// transcript primer is the fallback.
func (r *Registry) GetCheckpoint(ctx context.Context, sessionKey string) (*ContextCheckpoint, error) {
	kv, err := r.kv(ctx)
	if err != nil {
		return nil, err
	}
	entry, err := kv.Get(ctx, checkpointKey(sessionKey))
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("checkpoint for session %s: %w", sessionKey, err)
	}
	var cp ContextCheckpoint
	if json.Unmarshal(entry.Value(), &cp) != nil {
		return nil, nil
	}
	return &cp, nil
}

// PutCheckpoint stores cp as its conversation's checkpoint, replacing any
// earlier one. Fenced by the conversation's record, as IndexTask is: a
// gateway a later term has deposed doesn't write one.
func (r *Registry) PutCheckpoint(ctx context.Context, cp *ContextCheckpoint) error {
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	if mine := r.epoch.Load(); mine != 0 {
		if _, err := r.fencedRecord(ctx, kv, cp.SessionKey, mine); err != nil {
			return err
		}
	}
	data, err := json.Marshal(cp)
	if err != nil {
		return err
	}
	if _, err := kv.Put(ctx, checkpointKey(cp.SessionKey), data); err != nil {
		return fmt.Errorf("checkpoint for session %s: %w", cp.SessionKey, err)
	}
	return nil
}

// DeleteCheckpoint removes the conversation's checkpoint, if any. Not
// fenced: deleting one only ever sends the next primer down the transcript
// path, whoever does it. It reads first, because a KV delete of a key that
// was never written still lays a delete marker, and most conversations
// never have a checkpoint: every record the reap deletes would leave two
// markers rather than one.
func (r *Registry) DeleteCheckpoint(ctx context.Context, sessionKey string) error {
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	key := checkpointKey(sessionKey)
	entry, err := kv.Get(ctx, key)
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("checkpoint %s: %w", key, err)
	}
	if err := kv.Delete(ctx, key, jetstream.LastRevision(entry.Revision())); err != nil && !errors.Is(err, jetstream.ErrKeyNotFound) {
		return fmt.Errorf("checkpoint %s: %w", key, err)
	}
	return nil
}

func (r *Registry) deleteCheckpointKey(ctx context.Context, key string) error {
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	if err := kv.Delete(ctx, key); err != nil && !errors.Is(err, jetstream.ErrKeyNotFound) {
		return fmt.Errorf("checkpoint %s: %w", key, err)
	}
	return nil
}

// checkpointEntries visits stored checkpoints in key order, after cursor
// ("" is the start), at most limit of them (0: all). cb gets each key and
// its decoded value (nil when it doesn't decode). It returns the last key
// visited and whether the listing ran out.
func (r *Registry) checkpointEntries(ctx context.Context, cursor string, limit int, cb func(key string, cp *ContextCheckpoint) error) (last string, done bool, err error) {
	kv, err := r.kv(ctx)
	if err != nil {
		return "", false, err
	}
	lister, err := kv.ListKeysFiltered(ctx, checkpointKeyPrefix+">")
	if err != nil {
		return "", false, err
	}
	var keys []string
	for key := range lister.Keys() {
		if key > cursor {
			keys = append(keys, key)
		}
	}
	_ = lister.Stop()
	if ctx.Err() != nil {
		return "", false, ctx.Err()
	}
	slices.Sort(keys)
	done = true
	if limit > 0 && len(keys) > limit {
		keys, done = keys[:limit], false
	}
	for _, key := range keys {
		entry, err := kv.Get(ctx, key)
		if errors.Is(err, jetstream.ErrKeyNotFound) {
			last = key
			continue
		}
		if err != nil {
			return last, false, err
		}
		var cp ContextCheckpoint
		var decoded *ContextCheckpoint
		if json.Unmarshal(entry.Value(), &cp) == nil {
			decoded = &cp
		}
		if err := cb(key, decoded); err != nil {
			return last, false, err
		}
		last = key
	}
	return last, done, nil
}

// DeleteCheckpointsBy deletes every checkpoint whose summary may carry
// who's words: those whose author set lists them, and those whose set is
// marked as not listing everyone, since they can't be ruled out. It's
// forget_all's reach into preserved context. The other people in such a
// conversation lose nothing they can't get back: their next primer is the
// transcript one. It returns how many it deleted.
func (r *Registry) DeleteCheckpointsBy(ctx context.Context, who TaskRequester) (int, error) {
	n := 0
	_, _, err := r.checkpointEntries(ctx, "", 0, func(key string, cp *ContextCheckpoint) error {
		if cp != nil && !cp.AuthorsUnknown && !containsRequester(cp.Authors, who) {
			return nil
		}
		// One that doesn't decode can't be ruled out either.
		if err := r.deleteCheckpointKey(ctx, key); err != nil {
			return err
		}
		n++
		return nil
	})
	return n, err
}

func containsRequester(set []TaskRequester, who TaskRequester) bool {
	for _, a := range set {
		if a == who {
			return true
		}
	}
	return false
}

// sweepCheckpoints deletes checkpoints whose conversation is gone: a
// record delete whose checkpoint delete failed, or one stored by a newer
// gateway before a rollback to one that didn't delete them. It visits at
// most checkpointSweepBatch per call and resumes from the gateway's cursor.
// A checkpoint whose record exists for a different conversation (the key
// re-used after SessionTTL) goes too.
func (g *Gateway) sweepCheckpoints(ctx context.Context) {
	if !g.reg.StillLeading(ctx) {
		return
	}
	g.mu.Lock()
	cursor := g.checkpointCursor
	g.mu.Unlock()
	swept := 0
	last, done, err := g.reg.checkpointEntries(ctx, cursor, checkpointSweepBatch, func(key string, cp *ContextCheckpoint) error {
		if cp != nil {
			rec, err := g.reg.Get(ctx, cp.SessionKey)
			if err != nil {
				return nil // unsettled: the next pass looks again
			}
			if rec != nil && rec.ContextID == cp.ContextID && checkpointKey(cp.SessionKey) == key {
				return nil
			}
		}
		if err := g.reg.deleteCheckpointKey(ctx, key); err != nil {
			return err
		}
		swept++
		return nil
	})
	if err != nil && !errors.Is(err, context.DeadlineExceeded) && !errors.Is(err, context.Canceled) {
		g.log.Warn("checkpoint sweep failed", "err", err)
	}
	if swept > 0 {
		g.log.Info("swept checkpoints with no conversation", "count", swept)
	}
	g.mu.Lock()
	switch {
	case done:
		g.checkpointCursor = ""
	case last != "":
		g.checkpointCursor = last
	}
	g.mu.Unlock()
}
