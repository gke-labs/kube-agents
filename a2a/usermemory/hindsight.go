package usermemory

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/gke-labs/kube-agents/a2a/memory"
)

const (
	// DefaultHindsightBankID is the single conversational memory bank shared
	// with the Hermes kube_agents_memory provider (config_schema.py
	// DEFAULT_BANK_ID); every user and shared note is separated by scope tags.
	DefaultHindsightBankID = "kube-agents-memory"

	// hindsightTagsMatchAnyStrict matches memories carrying any requested tag
	// and excludes untagged memories.
	hindsightTagsMatchAnyStrict = "any_strict"
	hindsightRecallBudget       = "low"
	hindsightRecallMaxTokens    = 2048

	// Document ID prefixes keep each user's notes and shared notes in disjoint
	// document ID namespaces so identical note text saved by two people never
	// overwrites the other's document under update_mode=replace.
	hindsightDocPrefixPersonal = "um:u:"
	hindsightDocPrefixShared   = "um:shared:"
	hindsightDocSep            = ":"

	// Retain strategies matching agents/chat/plugins/memory/kube_agents_memory/config_schema.py
	// (pinned to testdata/hindsight_bank_config.json by Go and Python parity tests).
	hindsightStrategyPersonal          = "personal"
	hindsightStrategyShared            = "shared"
	hindsightStrategyCheckpoint        = "checkpoint"
	hindsightExtractionModeChunks      = "chunks"
	hindsightFieldRetainMission        = "retain_mission"
	hindsightFieldRetainExtractionMode = "retain_extraction_mode"

	// Document metadata keys stored alongside explicit user-memory notes so
	// ListScoped and ForgetScoped resolve note IDs, scopes, text, and
	// timestamps directly from ListDocumentsTagged.
	hindsightMetaNoteID    = "note_id"
	hindsightMetaNoteScope = "note_scope"
	hindsightMetaNoteText  = "note_text"
	hindsightMetaCreatedAt = "note_created_at"
	hindsightMetaUpdatedAt = "note_updated_at"

	hindsightNoteContextPersonal = "explicit personal user memory note"
	hindsightNoteContextShared   = "explicit shared team memory note"

	hindsightBankMission = "The working memory of a Kubernetes platform team's assistant. It holds two " +
		"kinds of knowledge, separated by tag. Shared knowledge is true for " +
		"everybody: standard operating procedures, platform conventions and " +
		"defaults, on-call and timezone facts, cluster and environment inventory, " +
		"and the history of releases and infrastructure changes. Personal knowledge " +
		"is about one individual: where they work and in which timezone, which " +
		"clusters, projects and environments are theirs, how they prefer work to be " +
		"done, and what they are responsible for. " +
		"When answering, cite the specific procedure, version or dated change that " +
		"supports the answer, and say plainly when the record does not cover the " +
		"question rather than generalising from adjacent facts."

	hindsightPersonalRetainMission = "Extract only durable facts about this person. Keep their location, " +
		"timezone, role and responsibilities; the clusters, projects and " +
		"environments they call their own; and the working preferences they state. " +
		"Phrase each fact to stand alone and name the person rather than saying " +
		"'the user'. " +
		"Drop the state of individual tasks and tickets, decisions scoped to one " +
		"piece of work, and anything the assistant itself did — that is a record of " +
		"a conversation, not a fact about a person, and it stops being true once " +
		"the work closes. Drop anything that holds for the whole team; that is " +
		"shared knowledge, not personal."

	hindsightSharedRetainMission = "Extract durable, self-contained operational facts. Each fact must stand " +
		"alone without the surrounding document: name the cluster, environment, " +
		"component, version or date it is about rather than saying 'this' or " +
		"'the above'. Keep procedures, thresholds, ownership, defaults, and dated " +
		"changes. Preserve exact identifiers, versions and dates verbatim. Drop " +
		"narrative framing, TODOs, unresolved proposals, and anything true only " +
		"while a document was being written."
)

// ErrNilHindsightClient is returned when a HindsightStore has no client configured.
var ErrNilHindsightClient = errors.New("hindsight client is not configured")

var hindsightRecallTypes = []string{"world", "experience", "observation"}

func hindsightRetainStrategies() map[string]any {
	return map[string]any{
		hindsightStrategyPersonal:   map[string]any{hindsightFieldRetainMission: hindsightPersonalRetainMission},
		hindsightStrategyShared:     map[string]any{hindsightFieldRetainMission: hindsightSharedRetainMission},
		hindsightStrategyCheckpoint: map[string]any{hindsightFieldRetainExtractionMode: hindsightExtractionModeChunks},
	}
}

// HindsightStoreOption configures a HindsightStore.
type HindsightStoreOption func(*HindsightStore)

// WithHindsightBankID overrides the Hindsight bank ID (defaults to
// DefaultHindsightBankID). Blank values are ignored.
func WithHindsightBankID(bankID string) HindsightStoreOption {
	return func(s *HindsightStore) {
		if b := strings.TrimSpace(bankID); b != "" {
			s.bankID = b
		}
	}
}

// WithHindsightMaxNotes sets the per-scope explicit note count cap.
// Non-positive values are ignored.
func WithHindsightMaxNotes(n int) HindsightStoreOption {
	return func(s *HindsightStore) {
		if n > 0 {
			s.maxNotes = n
		}
	}
}

// WithHindsightMaxNoteBytes sets the maximum UTF-8 byte length of one note.
// Non-positive values are ignored.
func WithHindsightMaxNoteBytes(n int) HindsightStoreOption {
	return func(s *HindsightStore) {
		if n > 0 {
			s.maxNoteBytes = n
		}
	}
}

// WithHindsightClock overrides the UTC clock used for CreatedAt and UpdatedAt.
func WithHindsightClock(fn func() time.Time) HindsightStoreOption {
	return func(s *HindsightStore) {
		if fn != nil {
			s.now = fn
		}
	}
}

type ensureCall struct {
	done          chan struct{}
	err           error
	leaderCtxDone bool
}

// HindsightStore implements Store on top of Hindsight's scoped REST API
// (a2a/memory.HindsightClient), storing explicit user-memory notes verbatim
// under the checkpoint (chunks) strategy with per-user or shared scope tags
// and document IDs so they are immediately searchable and deterministically
// listable and deletable.
type HindsightStore struct {
	client       *memory.HindsightClient
	bankID       string
	maxNotes     int
	maxNoteBytes int
	now          func() time.Time

	ensureMu        sync.Mutex
	bankProvisioned bool
	ensureInFlight  *ensureCall
	onEnsureWait    func()                          // test hook invoked after releasing ensureMu when joining an in-flight ensureBank call
	ensureBankFn    func(ctx context.Context) error // optional test override for the leader's EnsureBankConfig call
}

var _ Store = (*HindsightStore)(nil)

// NewHindsightStore returns a HindsightStore backed by client on
// DefaultHindsightBankID unless overridden via WithHindsightBankID.
func NewHindsightStore(client *memory.HindsightClient, opts ...HindsightStoreOption) *HindsightStore {
	s := &HindsightStore{
		client:       client,
		bankID:       DefaultHindsightBankID,
		maxNotes:     DefaultMaxNotesPerUser,
		maxNoteBytes: DefaultMaxNoteBytes,
		now:          func() time.Time { return time.Now().UTC() },
	}
	for _, opt := range opts {
		if opt != nil {
			opt(s)
		}
	}
	return s
}

func (s *HindsightStore) requireClient() (*memory.HindsightClient, error) {
	if s == nil || s.client == nil {
		return nil, ErrNilHindsightClient
	}
	return s.client, nil
}

func (s *HindsightStore) resetBankProvisioned() {
	s.ensureMu.Lock()
	s.bankProvisioned = false
	s.ensureMu.Unlock()
}

func (s *HindsightStore) ensureBank(ctx context.Context) error {
	for {
		s.ensureMu.Lock()
		if s.bankProvisioned {
			s.ensureMu.Unlock()
			return nil
		}
		if call := s.ensureInFlight; call != nil {
			waitHook := s.onEnsureWait
			s.ensureMu.Unlock()
			if waitHook != nil {
				waitHook()
			}
			select {
			case <-call.done:
				if call.err == nil {
					return nil
				}
				if call.leaderCtxDone && (errors.Is(call.err, context.Canceled) || errors.Is(call.err, context.DeadlineExceeded)) {
					continue
				}
				return call.err
			case <-ctx.Done():
				return ctx.Err()
			}
		}
		call := &ensureCall{done: make(chan struct{})}
		s.ensureInFlight = call
		s.ensureMu.Unlock()

		return s.runEnsureBankLeader(ctx, call)
	}
}

func (s *HindsightStore) runEnsureBankLeader(ctx context.Context, call *ensureCall) (err error) {
	defer func() {
		s.ensureMu.Lock()
		if r := recover(); r != nil {
			call.err = fmt.Errorf("ensure bank panic: %v", r)
			s.ensureInFlight = nil
			close(call.done)
			s.ensureMu.Unlock()
			panic(r)
		}
		call.err = err
		call.leaderCtxDone = ctx.Err() != nil
		if err == nil {
			s.bankProvisioned = true
		}
		s.ensureInFlight = nil
		close(call.done)
		s.ensureMu.Unlock()
	}()

	if s.ensureBankFn != nil {
		return s.ensureBankFn(ctx)
	}
	c, err := s.requireClient()
	if err != nil {
		return err
	}
	return c.EnsureBankConfig(ctx, s.bankID, hindsightBankMission, hindsightRetainStrategies(), hindsightStrategyPersonal)
}

func resolveHindsightTarget(scope Scope, target NoteScope) (tag, docPrefix string, resolved NoteScope, err error) {
	if target == "" {
		target = NoteScopePersonal
	}
	switch target {
	case NoteScopePersonal:
		if _, err := personalKey(scope); err != nil {
			return "", "", "", err
		}
		sanitized := strings.TrimPrefix(scope.UserTag, UserTagPrefix)
		return scope.UserTag, hindsightDocPrefixPersonal + sanitized + hindsightDocSep, NoteScopePersonal, nil
	case NoteScopeShared:
		if !canWriteShared(scope) {
			return "", "", "", ErrSharedUnavailable
		}
		return SharedTag, hindsightDocPrefixShared, NoteScopeShared, nil
	default:
		return "", "", "", fmt.Errorf("%w: %q", ErrInvalidScope, target)
	}
}

func docMatchesTarget(doc memory.HindsightDocument, target NoteScope, userTag string) bool {
	switch target {
	case NoteScopePersonal:
		if userTag == "" || !slices.Contains(doc.Tags, userTag) {
			return false
		}
		for _, t := range doc.Tags {
			if t == SharedTag {
				return false
			}
			if strings.HasPrefix(t, UserTagPrefix) && t != userTag {
				return false
			}
		}
		return true
	case NoteScopeShared:
		if !slices.Contains(doc.Tags, SharedTag) {
			return false
		}
		for _, t := range doc.Tags {
			if strings.HasPrefix(t, UserTagPrefix) {
				return false
			}
		}
		return true
	default:
		return false
	}
}

func docNoteID(doc memory.HindsightDocument, docPrefix string) string {
	if id := strings.TrimSpace(doc.DocumentMetadata[hindsightMetaNoteID]); id != "" {
		return id
	}
	if docPrefix != "" && strings.HasPrefix(doc.ID, docPrefix) {
		return strings.TrimPrefix(doc.ID, docPrefix)
	}
	return doc.ID
}

func docToNote(doc memory.HindsightDocument, target NoteScope, userTag, docPrefix string) (Note, bool) {
	if !docMatchesTarget(doc, target, userTag) {
		return Note{}, false
	}
	text := strings.TrimSpace(doc.DocumentMetadata[hindsightMetaNoteText])
	if text == "" {
		return Note{}, false
	}
	createdAt, _ := parseHindsightTimestamp(doc.DocumentMetadata[hindsightMetaCreatedAt])
	updatedAt, _ := parseHindsightTimestamp(doc.DocumentMetadata[hindsightMetaUpdatedAt])
	if updatedAt.IsZero() {
		updatedAt = createdAt
	}
	return Note{
		ID:        docNoteID(doc, docPrefix),
		Scope:     target,
		Text:      text,
		CreatedAt: createdAt,
		UpdatedAt: updatedAt,
	}, true
}

func parseHindsightTimestamp(raw string) (time.Time, bool) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return time.Time{}, false
	}
	if ts, err := time.Parse(time.RFC3339Nano, s); err == nil {
		return ts.UTC(), true
	}
	if ts, err := time.Parse(time.RFC3339, s); err == nil {
		return ts.UTC(), true
	}
	return time.Time{}, false
}

func extractNoteIDFromDocumentID(docID, fallbackID string) string {
	if strings.HasPrefix(docID, hindsightDocPrefixShared) {
		if id := strings.TrimPrefix(docID, hindsightDocPrefixShared); id != "" {
			return id
		}
	}
	if rest, ok := strings.CutPrefix(docID, hindsightDocPrefixPersonal); ok {
		if _, id, ok := strings.Cut(rest, hindsightDocSep); ok && id != "" {
			return id
		}
	}
	if docID != "" {
		return docID
	}
	return fallbackID
}

func recallHitToNote(hit memory.HindsightRecallResult, scope Scope) (Note, bool) {
	text := strings.TrimSpace(hit.Text)
	if text == "" {
		return Note{}, false
	}
	hasPersonalTag := false
	hasSharedTag := false
	for _, t := range hit.Tags {
		switch {
		case strings.HasPrefix(t, UserTagPrefix):
			if !scope.Personal() || t != scope.UserTag {
				// Fail closed: never surface a memory carrying another user's
				// tag or any personal tag on a non-attributed turn.
				return Note{}, false
			}
			hasPersonalTag = true
		case t == SharedTag:
			hasSharedTag = true
		}
	}
	var noteScope NoteScope
	switch {
	case hasPersonalTag && !hasSharedTag:
		noteScope = NoteScopePersonal
	case hasSharedTag && !hasPersonalTag:
		noteScope = NoteScopeShared
	default:
		return Note{}, false
	}
	ts, _ := parseHindsightTimestamp(hit.MentionedAt)
	return Note{
		ID:        extractNoteIDFromDocumentID(hit.DocumentID, hit.ID),
		Scope:     noteScope,
		Text:      text,
		UpdatedAt: ts,
	}, true
}

func sortNotesChronologically(notes []Note) {
	slices.SortStableFunc(notes, func(a, b Note) int {
		if !a.CreatedAt.Equal(b.CreatedAt) {
			if a.CreatedAt.Before(b.CreatedAt) {
				return -1
			}
			return 1
		}
		return strings.Compare(a.ID, b.ID)
	})
}

// Recall retrieves conversational memories permitted for scope from Hindsight.
// With a non-empty query it runs semantic+BM25 RecallScoped; with an empty
// query it lists explicit stored notes for the scope's permitted tags.
func (s *HindsightStore) Recall(ctx context.Context, scope Scope, query string) (RecallResult, error) {
	result := RecallResult{State: scope.State}
	var tags []string
	switch scope.State {
	case StateAttributed:
		if _, err := personalKey(scope); err != nil {
			return result, err
		}
		tags = []string{scope.UserTag, SharedTag}
	case StateSharedSpace, StateUnattributable, StateUnattended:
		tags = []string{SharedTag}
	default:
		return result, nil
	}

	c, err := s.requireClient()
	if err != nil {
		return result, err
	}

	trimmed := strings.TrimSpace(query)
	if trimmed == "" {
		return s.recallAllDocuments(ctx, scope)
	}

	hits, err := c.RecallScoped(ctx, s.bankID, memory.RecallQuery{
		Query:     trimmed,
		Tags:      tags,
		TagsMatch: hindsightTagsMatchAnyStrict,
		Types:     hindsightRecallTypes,
		Budget:    hindsightRecallBudget,
		MaxTokens: hindsightRecallMaxTokens,
	})
	if err != nil {
		if memory.IsHindsightNotFound(err) {
			return result, nil
		}
		return result, err
	}

	type dedupeKey struct {
		scope NoteScope
		text  string
	}
	seen := make(map[dedupeKey]bool, len(hits))
	notes := make([]Note, 0, len(hits))
	for _, hit := range hits {
		n, ok := recallHitToNote(hit, scope)
		if !ok {
			continue
		}
		dk := dedupeKey{scope: n.Scope, text: n.Text}
		if seen[dk] {
			continue
		}
		seen[dk] = true
		notes = append(notes, n)
	}
	result.Notes = notes
	return result, nil
}

func (s *HindsightStore) recallAllDocuments(ctx context.Context, scope Scope) (RecallResult, error) {
	result := RecallResult{State: scope.State}
	var notes []Note
	if scope.State == StateAttributed {
		personal, err := s.ListScoped(ctx, scope, NoteScopePersonal)
		if err != nil {
			return result, err
		}
		notes = append(notes, personal...)
	}
	shared, err := s.ListScoped(ctx, scope, NoteScopeShared)
	if err != nil {
		return result, err
	}
	notes = append(notes, shared...)
	result.Notes = notes
	return result, nil
}

// Remember persists text verbatim in Hindsight under the caller's personal or
// shared scope tag with a deterministic scoped document_id.
func (s *HindsightStore) Remember(ctx context.Context, scope Scope, target NoteScope, text string) (Note, error) {
	tag, docPrefix, resolved, err := resolveHindsightTarget(scope, target)
	if err != nil {
		return Note{}, err
	}
	cleaned := strings.TrimSpace(text)
	if cleaned == "" {
		return Note{}, ErrEmptyNote
	}
	c, err := s.requireClient()
	if err != nil {
		return Note{}, err
	}
	if len(cleaned) > s.maxNoteBytes {
		return Note{}, fmt.Errorf("%w (%d > %d)", ErrNoteTooLarge, len(cleaned), s.maxNoteBytes)
	}
	if err := s.ensureBank(ctx); err != nil {
		return Note{}, err
	}

	id := noteID(resolved, cleaned)
	docID := docPrefix + id
	ts := s.now().UTC()
	createdAt := ts

	docs, err := c.ListDocumentsTagged(ctx, s.bankID, []string{tag})
	if err != nil {
		if !memory.IsHindsightNotFound(err) {
			return Note{}, err
		}
		// Bank may have been deleted or reset after initial provisioning.
		s.resetBankProvisioned()
		if err := s.ensureBank(ctx); err != nil {
			return Note{}, err
		}
		docs, err = c.ListDocumentsTagged(ctx, s.bankID, []string{tag})
		if err != nil && !memory.IsHindsightNotFound(err) {
			return Note{}, err
		}
	}
	existingCount := 0
	foundExisting := false
	for _, doc := range docs {
		n, ok := docToNote(doc, resolved, scope.UserTag, docPrefix)
		if !ok {
			continue
		}
		existingCount++
		if doc.ID == docID || n.Text == cleaned {
			foundExisting = true
			id = n.ID
			docID = doc.ID
			if !n.CreatedAt.IsZero() {
				createdAt = n.CreatedAt
			}
		}
	}
	if !foundExisting && existingCount >= s.maxNotes {
		return Note{}, fmt.Errorf("%w (%d)", ErrNoteLimitReached, s.maxNotes)
	}

	ctxLabel := hindsightNoteContextPersonal
	if resolved == NoteScopeShared {
		ctxLabel = hindsightNoteContextShared
	}
	item := memory.RetainItem{
		Content:           cleaned,
		DocumentID:        docID,
		Context:           ctxLabel,
		Tags:              []string{tag},
		ObservationScopes: [][]string{{tag}},
		Strategy:          hindsightStrategyCheckpoint,
		Metadata: map[string]string{
			hindsightMetaNoteID:    id,
			hindsightMetaNoteScope: string(resolved),
			hindsightMetaNoteText:  cleaned,
			hindsightMetaCreatedAt: createdAt.Format(time.RFC3339Nano),
			hindsightMetaUpdatedAt: ts.Format(time.RFC3339Nano),
		},
		Timestamp: ts.Format(time.RFC3339),
	}
	if err := c.RetainItems(ctx, s.bankID, []memory.RetainItem{item}, false); err != nil {
		if !memory.IsHindsightNotFound(err) {
			return Note{}, err
		}
		s.resetBankProvisioned()
		if err := s.ensureBank(ctx); err != nil {
			return Note{}, err
		}
		if err := c.RetainItems(ctx, s.bankID, []memory.RetainItem{item}, false); err != nil {
			return Note{}, err
		}
	}
	return Note{
		ID:        id,
		Scope:     resolved,
		Text:      cleaned,
		CreatedAt: createdAt,
		UpdatedAt: ts,
	}, nil
}

// List returns all explicit personal notes stored for scope.
func (s *HindsightStore) List(ctx context.Context, scope Scope) ([]Note, error) {
	return s.ListScoped(ctx, scope, NoteScopePersonal)
}

// ListScoped returns all explicit notes stored in target (defaulting empty to
// NoteScopePersonal) for scope.
func (s *HindsightStore) ListScoped(ctx context.Context, scope Scope, target NoteScope) ([]Note, error) {
	tag, docPrefix, resolved, err := resolveHindsightTarget(scope, target)
	if err != nil {
		return nil, err
	}
	c, err := s.requireClient()
	if err != nil {
		return nil, err
	}
	docs, err := c.ListDocumentsTagged(ctx, s.bankID, []string{tag})
	if err != nil {
		if memory.IsHindsightNotFound(err) {
			return nil, nil
		}
		return nil, err
	}
	notes := make([]Note, 0, len(docs))
	for _, doc := range docs {
		if n, ok := docToNote(doc, resolved, scope.UserTag, docPrefix); ok {
			notes = append(notes, n)
		}
	}
	sortNotesChronologically(notes)
	return notes, nil
}

// Forget removes personal notes for scope matching queryOrID by exact ID or
// case-insensitive substring.
func (s *HindsightStore) Forget(ctx context.Context, scope Scope, queryOrID string) (int, error) {
	return s.ForgetScoped(ctx, scope, NoteScopePersonal, queryOrID)
}

// ForgetScoped removes notes in target (defaulting empty to NoteScopePersonal)
// matching queryOrID by exact ID (preferred) or case-insensitive substring.
func (s *HindsightStore) ForgetScoped(ctx context.Context, scope Scope, target NoteScope, queryOrID string) (int, error) {
	tag, docPrefix, resolved, err := resolveHindsightTarget(scope, target)
	if err != nil {
		return 0, err
	}
	needle := strings.TrimSpace(queryOrID)
	if needle == "" {
		return 0, ErrEmptyQuery
	}
	c, err := s.requireClient()
	if err != nil {
		return 0, err
	}
	docs, err := c.ListDocumentsTagged(ctx, s.bankID, []string{tag})
	if err != nil {
		if memory.IsHindsightNotFound(err) {
			return 0, nil
		}
		return 0, err
	}

	type candidate struct {
		docID string
		note  Note
	}
	var owned []candidate
	var exact []string
	for _, doc := range docs {
		n, ok := docToNote(doc, resolved, scope.UserTag, docPrefix)
		if !ok {
			continue
		}
		owned = append(owned, candidate{docID: doc.ID, note: n})
		if n.ID == needle || doc.ID == needle {
			exact = append(exact, doc.ID)
		}
	}
	toDelete := exact
	if len(toDelete) == 0 {
		lowerNeedle := strings.ToLower(needle)
		for _, cand := range owned {
			if strings.Contains(strings.ToLower(cand.note.Text), lowerNeedle) {
				toDelete = append(toDelete, cand.docID)
			}
		}
	}
	removed := 0
	for _, docID := range toDelete {
		if err := c.DeleteDocumentInBank(ctx, s.bankID, docID); err != nil {
			if memory.IsHindsightNotFound(err) {
				continue
			}
			return removed, err
		}
		removed++
	}
	return removed, nil
}

// ForgetAll deletes every personal document tagged strictly for scope's user
// without touching shared notes or any other user's documents.
func (s *HindsightStore) ForgetAll(ctx context.Context, scope Scope) error {
	if _, err := personalKey(scope); err != nil {
		return err
	}
	c, err := s.requireClient()
	if err != nil {
		return err
	}
	docs, err := c.ListDocumentsTagged(ctx, s.bankID, []string{scope.UserTag})
	if err != nil {
		if memory.IsHindsightNotFound(err) {
			return nil
		}
		return err
	}
	for _, doc := range docs {
		if !docMatchesTarget(doc, NoteScopePersonal, scope.UserTag) {
			continue
		}
		if err := c.DeleteDocumentInBank(ctx, s.bankID, doc.ID); err != nil && !memory.IsHindsightNotFound(err) {
			return err
		}
	}
	return nil
}
