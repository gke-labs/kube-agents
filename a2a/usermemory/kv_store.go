package usermemory

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/nats-io/nats.go/jetstream"
)

const (
	// userKeyPrefix scopes every per-user KV entry under its own namespace,
	// disjoint from sharedKey. NATS KV keys allow [a-zA-Z0-9._-] (no colons),
	// so UserTag's "user:" prefix is replaced with "u." on the wire.
	userKeyPrefix = "u."
	// sharedKey holds the shared organizational notes readable by all
	// non-wake, non-profile-child turns.
	sharedKey = "shared"

	// DefaultMaxNotesPerUser caps how many notes one user (or the shared
	// key) may hold so file-mode recall stays bounded in prompt context.
	DefaultMaxNotesPerUser = 100
	// DefaultMaxNoteBytes caps one note's UTF-8 text length in bytes.
	DefaultMaxNoteBytes = 2000
	// DefaultMaxUserRecordBytes caps the serialized JSON record for one KV
	// entry, leaving headroom below lib.UserMemoryMaxValueBytes (64KiB) for
	// NATS headers.
	DefaultMaxUserRecordBytes = 60 * 1024

	// maxPersonalKeyIDLen bounds the sanitized ID portion of a KV key.
	maxPersonalKeyIDLen = 512

	// noteIDPrefix, noteIDSep and noteIDHexLen format deterministic note IDs
	// ("n-<16 hex chars>").
	noteIDPrefix = "n-"
	noteIDSep    = "\x00"
	noteIDHexLen = 16

	// maxCASAttempts bounds optimistic concurrency retries on KV
	// Create/Update/Purge races before returning ErrContended.
	maxCASAttempts = 32

	// recordSchemaVersion tags the JSON envelope persisted in KV.
	recordSchemaVersion = 1
)

var (
	// validSanitizedIDRe matches the exact character set SanitizeUserID emits:
	// ASCII alphanumerics, dashes, and underscores — no dots, colons, slashes,
	// spaces, or NATS wildcards.
	validSanitizedIDRe = regexp.MustCompile(`^[A-Za-z0-9_-]+$`)

	// defaultSanitizedUserID is SanitizeUserID(defaultIdentity), rejected
	// alongside raw defaultIdentity so a caller bypassing Classify cannot
	// read or write a shared "default" bucket.
	defaultSanitizedUserID = SanitizeUserID(defaultIdentity)
)

// BucketOpener returns a JetStream KeyValue handle for the user-memory bucket
// on the client's current connection (lib.Client.KV). Fetching per operation
// lets callers survive terminal connection rebuilds without caching a stale
// handle.
type BucketOpener func(ctx context.Context) (jetstream.KeyValue, error)

// KVStoreOption configures a KVStore.
type KVStoreOption func(*KVStore)

// WithMaxNotes sets the per-key note count cap. Non-positive values are ignored.
func WithMaxNotes(n int) KVStoreOption {
	return func(s *KVStore) {
		if n > 0 {
			s.maxNotes = n
		}
	}
}

// WithMaxNoteBytes sets the maximum UTF-8 byte length of one note. Non-positive
// values are ignored.
func WithMaxNoteBytes(n int) KVStoreOption {
	return func(s *KVStore) {
		if n > 0 {
			s.maxNoteBytes = n
		}
	}
}

// WithMaxRecordBytes sets the maximum serialized JSON byte size for one KV
// entry. Non-positive values are ignored.
func WithMaxRecordBytes(n int) KVStoreOption {
	return func(s *KVStore) {
		if n > 0 {
			s.maxRecordBytes = n
		}
	}
}

// WithClock overrides the UTC clock used for CreatedAt and UpdatedAt timestamps.
func WithClock(fn func() time.Time) KVStoreOption {
	return func(s *KVStore) {
		if fn != nil {
			s.now = fn
		}
	}
}

type kvRecord struct {
	Version int    `json:"version"`
	Notes   []Note `json:"notes"`
}

// KVStore implements Store on top of a gateway-only NATS JetStream KeyValue
// bucket (lib.UserMemoryBucket).
type KVStore struct {
	open           BucketOpener
	maxNotes       int
	maxNoteBytes   int
	maxRecordBytes int
	now            func() time.Time
}

var _ Store = (*KVStore)(nil)

// NewKVStore returns a KVStore backed by a fixed jetstream.KeyValue handle.
func NewKVStore(kv jetstream.KeyValue, opts ...KVStoreOption) *KVStore {
	var opener BucketOpener
	if kv != nil {
		opener = func(context.Context) (jetstream.KeyValue, error) {
			return kv, nil
		}
	}
	return NewKVStoreFromOpener(opener, opts...)
}

// NewKVStoreFromOpener returns a KVStore that fetches its bucket handle via
// open on each operation.
func NewKVStoreFromOpener(open BucketOpener, opts ...KVStoreOption) *KVStore {
	s := &KVStore{
		open:           open,
		maxNotes:       DefaultMaxNotesPerUser,
		maxNoteBytes:   DefaultMaxNoteBytes,
		maxRecordBytes: DefaultMaxUserRecordBytes,
		now:            func() time.Time { return time.Now().UTC() },
	}
	for _, opt := range opts {
		if opt != nil {
			opt(s)
		}
	}
	return s
}

func (s *KVStore) bucket(ctx context.Context) (jetstream.KeyValue, error) {
	if s == nil || s.open == nil {
		return nil, ErrNilBucket
	}
	kv, err := s.open(ctx)
	if err != nil {
		return nil, err
	}
	if kv == nil {
		return nil, ErrNilBucket
	}
	return kv, nil
}

// personalKey derives the NATS KV key for scope's private memory entry,
// failing closed if scope is not attributed to one valid, non-default person.
func personalKey(scope Scope) (string, error) {
	if !scope.Personal() {
		return "", ErrPersonalUnavailable
	}
	if !strings.HasPrefix(scope.UserTag, UserTagPrefix) {
		return "", ErrPersonalUnavailable
	}
	id := strings.TrimPrefix(scope.UserTag, UserTagPrefix)
	if id == "" || id == defaultIdentity || id == defaultSanitizedUserID {
		return "", ErrPersonalUnavailable
	}
	if len(id) > maxPersonalKeyIDLen || !validSanitizedIDRe.MatchString(id) {
		return "", ErrPersonalUnavailable
	}
	return userKeyPrefix + id, nil
}

// canWriteShared reports whether scope is allowed to write shared notes.
// Mirrors Scope.RecallTags: attributed (with a valid personal key),
// shared-space, unattributable, and unattended turns may write shared notes;
// wakes, profile children, and unknown or malformed scopes may not.
func canWriteShared(scope Scope) bool {
	switch scope.State {
	case StateAttributed:
		_, err := personalKey(scope)
		return err == nil
	case StateSharedSpace, StateUnattributable, StateUnattended:
		return true
	default:
		return false
	}
}

func noteID(target NoteScope, text string) string {
	sum := sha256.Sum256([]byte(string(target) + noteIDSep + text))
	return noteIDPrefix + hex.EncodeToString(sum[:])[:noteIDHexLen]
}

// Recall returns the notes permitted for scope. Personal notes are read only
// when scope is StateAttributed with a valid UserTag; non-personal interactive
// or scheduled states read only the shared key; wakes, profile children, and
// unknown states read nothing at all.
func (s *KVStore) Recall(ctx context.Context, scope Scope, query string) (RecallResult, error) {
	result := RecallResult{State: scope.State}
	switch scope.State {
	case StateAttributed:
		pKey, err := personalKey(scope)
		if err != nil {
			return result, err
		}
		kv, err := s.bucket(ctx)
		if err != nil {
			return result, err
		}
		pRec, _, err := readRecord(ctx, kv, pKey)
		if err != nil {
			return result, err
		}
		sRec, _, err := readRecord(ctx, kv, sharedKey)
		if err != nil {
			return result, err
		}
		combined := make([]Note, 0, len(pRec.Notes)+len(sRec.Notes))
		combined = append(combined, pRec.Notes...)
		combined = append(combined, sRec.Notes...)
		result.Notes = prioritizeByQuery(combined, query)
		return result, nil

	case StateSharedSpace, StateUnattributable, StateUnattended:
		kv, err := s.bucket(ctx)
		if err != nil {
			return result, err
		}
		sRec, _, err := readRecord(ctx, kv, sharedKey)
		if err != nil {
			return result, err
		}
		result.Notes = prioritizeByQuery(slices.Clone(sRec.Notes), query)
		return result, nil

	default:
		return result, nil
	}
}

// Remember persists text in target (defaulting empty target to
// NoteScopePersonal) under optimistic concurrency control.
func (s *KVStore) Remember(ctx context.Context, scope Scope, target NoteScope, text string) (Note, error) {
	if target == "" {
		target = NoteScopePersonal
	}
	var key string
	switch target {
	case NoteScopePersonal:
		var err error
		key, err = personalKey(scope)
		if err != nil {
			return Note{}, err
		}
	case NoteScopeShared:
		if !canWriteShared(scope) {
			return Note{}, ErrSharedUnavailable
		}
		key = sharedKey
	default:
		return Note{}, fmt.Errorf("%w: %q", ErrInvalidScope, target)
	}

	cleaned := strings.TrimSpace(text)
	if cleaned == "" {
		return Note{}, ErrEmptyNote
	}

	kv, err := s.bucket(ctx)
	if err != nil {
		return Note{}, err
	}
	if len(cleaned) > s.maxNoteBytes {
		return Note{}, fmt.Errorf("%w (%d > %d)", ErrNoteTooLarge, len(cleaned), s.maxNoteBytes)
	}

	baseID := noteID(target, cleaned)
	for range maxCASAttempts {
		if err := ctx.Err(); err != nil {
			return Note{}, err
		}
		rec, rev, err := readRecord(ctx, kv, key)
		if err != nil {
			return Note{}, err
		}
		ts := s.now().UTC()
		saved, err := upsertNote(&rec, baseID, target, cleaned, ts, s.maxNotes)
		if err != nil {
			return Note{}, err
		}
		rec.Version = recordSchemaVersion
		raw, err := json.Marshal(rec)
		if err != nil {
			return Note{}, fmt.Errorf("marshal user memory %s: %w", key, err)
		}
		if len(raw) > s.maxRecordBytes {
			return Note{}, fmt.Errorf("%w (%d > %d)", ErrRecordTooLarge, len(raw), s.maxRecordBytes)
		}
		if rev == 0 {
			_, err = kv.Create(ctx, key, raw)
		} else {
			_, err = kv.Update(ctx, key, raw, rev)
		}
		if err == nil {
			return saved, nil
		}
		if isCASConflict(err) {
			continue
		}
		return Note{}, fmt.Errorf("write user memory %s: %w", key, err)
	}
	return Note{}, fmt.Errorf("write user memory %s: %w", key, ErrContended)
}

func upsertNote(rec *kvRecord, baseID string, target NoteScope, text string, ts time.Time, maxNotes int) (Note, error) {
	for i := range rec.Notes {
		if rec.Notes[i].Text == text && rec.Notes[i].Scope == target {
			rec.Notes[i].UpdatedAt = ts
			return rec.Notes[i], nil
		}
	}
	if len(rec.Notes) >= maxNotes {
		return Note{}, fmt.Errorf("%w (%d)", ErrNoteLimitReached, maxNotes)
	}
	id := baseID
	for suffix := 1; hasNoteID(rec.Notes, id); suffix++ {
		id = fmt.Sprintf("%s-%d", baseID, suffix)
	}
	n := Note{
		ID:        id,
		Scope:     target,
		Text:      text,
		CreatedAt: ts,
		UpdatedAt: ts,
	}
	rec.Notes = append(rec.Notes, n)
	return n, nil
}

func hasNoteID(notes []Note, id string) bool {
	for _, n := range notes {
		if n.ID == id {
			return true
		}
	}
	return false
}

// Forget removes personal notes matching queryOrID by exact ID (preferred when
// an exact ID matches) or case-insensitive substring match against note text.
func (s *KVStore) Forget(ctx context.Context, scope Scope, queryOrID string) (int, error) {
	return s.ForgetScoped(ctx, scope, NoteScopePersonal, queryOrID)
}

// ForgetScoped removes notes in target (defaulting empty to NoteScopePersonal)
// matching queryOrID by exact ID (preferred when an exact ID matches) or
// case-insensitive substring match against note text.
func (s *KVStore) ForgetScoped(ctx context.Context, scope Scope, target NoteScope, queryOrID string) (int, error) {
	key, err := resolveTargetKey(scope, target)
	if err != nil {
		return 0, err
	}
	needle := strings.TrimSpace(queryOrID)
	if needle == "" {
		return 0, ErrEmptyQuery
	}
	kv, err := s.bucket(ctx)
	if err != nil {
		return 0, err
	}

	lowerNeedle := strings.ToLower(needle)
	for range maxCASAttempts {
		if err := ctx.Err(); err != nil {
			return 0, err
		}
		rec, rev, err := readRecord(ctx, kv, key)
		if err != nil {
			return 0, err
		}
		if rev == 0 || len(rec.Notes) == 0 {
			return 0, nil
		}
		kept, removed := filterOutNotes(rec.Notes, needle, lowerNeedle)
		if removed == 0 {
			return 0, nil
		}
		if len(kept) == 0 {
			err = kv.Purge(ctx, key, jetstream.LastRevision(rev))
		} else {
			rec.Version = recordSchemaVersion
			rec.Notes = kept
			raw, mErr := json.Marshal(rec)
			if mErr != nil {
				return 0, fmt.Errorf("marshal user memory %s: %w", key, mErr)
			}
			_, err = kv.Update(ctx, key, raw, rev)
		}
		if err == nil {
			return removed, nil
		}
		if isCASConflict(err) {
			continue
		}
		return 0, fmt.Errorf("forget user memory %s: %w", key, err)
	}
	return 0, fmt.Errorf("forget user memory %s: %w", key, ErrContended)
}

func filterOutNotes(notes []Note, exactID, lowerNeedle string) ([]Note, int) {
	exactMatch := false
	for _, n := range notes {
		if n.ID == exactID {
			exactMatch = true
			break
		}
	}
	kept := make([]Note, 0, len(notes))
	removed := 0
	for _, n := range notes {
		if exactMatch {
			if n.ID == exactID {
				removed++
				continue
			}
		} else if strings.Contains(strings.ToLower(n.Text), lowerNeedle) {
			removed++
			continue
		}
		kept = append(kept, n)
	}
	return kept, removed
}

// ForgetAll purges the user's personal memory entry in full.
func (s *KVStore) ForgetAll(ctx context.Context, scope Scope) error {
	key, err := personalKey(scope)
	if err != nil {
		return err
	}
	kv, err := s.bucket(ctx)
	if err != nil {
		return err
	}
	if _, err := kv.Get(ctx, key); err != nil {
		if errors.Is(err, jetstream.ErrKeyNotFound) {
			return nil
		}
		return fmt.Errorf("read user memory %s: %w", key, err)
	}
	if err := kv.Purge(ctx, key); err != nil {
		return fmt.Errorf("purge user memory %s: %w", key, err)
	}
	return nil
}

// List returns all personal notes stored for scope.
func (s *KVStore) List(ctx context.Context, scope Scope) ([]Note, error) {
	return s.ListScoped(ctx, scope, NoteScopePersonal)
}

// ListScoped returns all notes stored in target (defaulting empty to
// NoteScopePersonal) for scope.
func (s *KVStore) ListScoped(ctx context.Context, scope Scope, target NoteScope) ([]Note, error) {
	key, err := resolveTargetKey(scope, target)
	if err != nil {
		return nil, err
	}
	kv, err := s.bucket(ctx)
	if err != nil {
		return nil, err
	}
	rec, _, err := readRecord(ctx, kv, key)
	if err != nil {
		return nil, err
	}
	return slices.Clone(rec.Notes), nil
}

func resolveTargetKey(scope Scope, target NoteScope) (string, error) {
	if target == "" {
		target = NoteScopePersonal
	}
	switch target {
	case NoteScopePersonal:
		return personalKey(scope)
	case NoteScopeShared:
		if !canWriteShared(scope) {
			return "", ErrSharedUnavailable
		}
		return sharedKey, nil
	default:
		return "", fmt.Errorf("%w: %q", ErrInvalidScope, target)
	}
}

func readRecord(ctx context.Context, kv jetstream.KeyValue, key string) (kvRecord, uint64, error) {
	entry, err := kv.Get(ctx, key)
	if err != nil {
		if errors.Is(err, jetstream.ErrKeyNotFound) {
			return kvRecord{Version: recordSchemaVersion}, 0, nil
		}
		return kvRecord{}, 0, fmt.Errorf("read user memory %s: %w", key, err)
	}
	var rec kvRecord
	if err := json.Unmarshal(entry.Value(), &rec); err != nil {
		return kvRecord{}, 0, fmt.Errorf("decode user memory %s: %w", key, err)
	}
	return rec, entry.Revision(), nil
}

func isCASConflict(err error) bool {
	if errors.Is(err, jetstream.ErrKeyExists) || errors.Is(err, jetstream.ErrKeyRevisionMismatch) {
		return true
	}
	var apiErr *jetstream.APIError
	return errors.As(err, &apiErr) && apiErr.ErrorCode == jetstream.JSErrCodeStreamWrongLastSequence
}

func prioritizeByQuery(notes []Note, query string) []Note {
	trimmed := strings.TrimSpace(query)
	if trimmed == "" || len(notes) <= 1 {
		return notes
	}
	lowerQuery := strings.ToLower(trimmed)
	terms := strings.Fields(lowerQuery)
	type scoredNote struct {
		note  Note
		score int
	}
	scored := make([]scoredNote, len(notes))
	for i, n := range notes {
		lower := strings.ToLower(n.Text)
		hits := 0
		if strings.Contains(lower, lowerQuery) {
			hits += len(terms) + 1
		}
		for _, term := range terms {
			if strings.Contains(lower, term) {
				hits++
			}
		}
		scored[i] = scoredNote{note: n, score: hits}
	}
	slices.SortStableFunc(scored, func(a, b scoredNote) int {
		if a.score == b.score {
			return 0
		}
		if a.score > b.score {
			return -1
		}
		return 1
	})
	for i, s := range scored {
		notes[i] = s.note
	}
	return notes
}
