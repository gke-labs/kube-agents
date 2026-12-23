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
	// DefaultHindsightBankID is the conversational memory bank shared with the
	// Hermes kube_agents_memory provider (config_schema.py DEFAULT_BANK_ID).
	DefaultHindsightBankID = "kube-agents-memory"

	hindsightTagsMatchAnyStrict = "any_strict"
	hindsightRecallBudget       = "low"
	hindsightRecallMaxTokens    = 2048

	// Disjoint document ID prefixes keep each user's notes and shared notes
	// separate so identical text saved by two people never collides.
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

	hindsightMetaNoteID    = "note_id"
	hindsightMetaNoteScope = "note_scope"
	hindsightMetaNoteText  = "note_text"
	hindsightMetaCreatedAt = "note_created_at"
	hindsightMetaUpdatedAt = "note_updated_at"

	hindsightNoteContextPersonal = "explicit personal user memory note"
	hindsightNoteContextShared   = "explicit shared team memory note"

	hindsightBankMission = "The working memory of a Kubernetes platform team's assistant. It holds two kinds of knowledge, separated by tag. " +
		"Shared knowledge is true for everybody: standard operating procedures, platform conventions and defaults, on-call and timezone facts, " +
		"cluster and environment inventory, and the history of releases and infrastructure changes. " +
		"Personal knowledge is about one individual: where they work and in which timezone, which clusters, projects and environments are theirs, " +
		"how they prefer work to be done, and what they are responsible for. " +
		"When answering, cite the specific procedure, version or dated change that supports the answer, " +
		"and say plainly when the record does not cover the question rather than generalising from adjacent facts."

	hindsightPersonalRetainMission = "Extract only durable facts about this person. Keep their location, timezone, role and responsibilities; " +
		"the clusters, projects and environments they call their own; and the working preferences they state. " +
		"Phrase each fact to stand alone and name the person rather than saying 'the user'. " +
		"Drop the state of individual tasks and tickets, decisions scoped to one piece of work, and anything the assistant itself did — " +
		"that is a record of a conversation, not a fact about a person, and it stops being true once the work closes. " +
		"Drop anything that holds for the whole team; that is shared knowledge, not personal."

	hindsightSharedRetainMission = "Extract durable, self-contained operational facts. Each fact must stand alone without the surrounding document: " +
		"name the cluster, environment, component, version or date it is about rather than saying 'this' or 'the above'. " +
		"Keep procedures, thresholds, ownership, defaults, and dated changes. Preserve exact identifiers, versions and dates verbatim. " +
		"Drop narrative framing, TODOs, unresolved proposals, and anything true only while a document was being written."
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

// HindsightStore implements Store on top of a2a/memory.HindsightClient,
// storing explicit notes verbatim under the checkpoint (chunks) strategy with
// per-user or shared scope tags and deterministic document IDs.
type HindsightStore struct {
	client       *memory.HindsightClient
	bankID       string
	maxNotes     int
	maxNoteBytes int
	now          func() time.Time

	ensureMu        sync.Mutex
	bankProvisioned bool
}

var _ Store = (*HindsightStore)(nil)

// NewHindsightStore returns a HindsightStore backed by client on DefaultHindsightBankID.
func NewHindsightStore(client *memory.HindsightClient) *HindsightStore {
	return &HindsightStore{
		client:       client,
		bankID:       DefaultHindsightBankID,
		maxNotes:     DefaultMaxNotesPerUser,
		maxNoteBytes: DefaultMaxNoteBytes,
		now:          func() time.Time { return time.Now().UTC() },
	}
}

func (s *HindsightStore) requireClient() (*memory.HindsightClient, error) {
	if s == nil || s.client == nil {
		return nil, ErrNilHindsightClient
	}
	return s.client, nil
}

func (s *HindsightStore) ensureBank(ctx context.Context) error {
	s.ensureMu.Lock()
	provisioned := s.bankProvisioned
	s.ensureMu.Unlock()
	if provisioned {
		return nil
	}
	c, err := s.requireClient()
	if err != nil {
		return err
	}
	if err := c.EnsureBankConfig(ctx, s.bankID, hindsightBankMission, hindsightRetainStrategies(), hindsightStrategyPersonal); err != nil {
		return err
	}
	s.ensureMu.Lock()
	s.bankProvisioned = true
	s.ensureMu.Unlock()
	return nil
}

func (s *HindsightStore) withReprovision(ctx context.Context, fn func() error) error {
	err := fn()
	if err != nil && memory.IsHindsightNotFound(err) {
		s.ensureMu.Lock()
		s.bankProvisioned = false
		s.ensureMu.Unlock()
		if rerr := s.ensureBank(ctx); rerr != nil {
			return rerr
		}
		err = fn()
	}
	return err
}

func resolveHindsightTarget(scope Scope, target NoteScope) (tag, docPrefix string, resolved NoteScope, err error) {
	switch target {
	case NoteScopePersonal:
		if _, err := personalKey(scope); err != nil {
			return "", "", "", err
		}
		return scope.UserTag, hindsightDocPrefixPersonal + strings.TrimPrefix(scope.UserTag, UserTagPrefix) + hindsightDocSep, NoteScopePersonal, nil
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
			if t == SharedTag || (strings.HasPrefix(t, UserTagPrefix) && t != userTag) {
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

func docToNote(doc memory.HindsightDocument, target NoteScope, userTag, docPrefix string) (Note, bool) {
	if !docMatchesTarget(doc, target, userTag) {
		return Note{}, false
	}
	text := strings.TrimSpace(doc.DocumentMetadata[hindsightMetaNoteText])
	if text == "" {
		return Note{}, false
	}
	id := strings.TrimSpace(doc.DocumentMetadata[hindsightMetaNoteID])
	if id == "" {
		id = strings.TrimPrefix(doc.ID, docPrefix)
	}
	createdAt := parseHindsightTimestamp(doc.DocumentMetadata[hindsightMetaCreatedAt])
	updatedAt := parseHindsightTimestamp(doc.DocumentMetadata[hindsightMetaUpdatedAt])
	if updatedAt.IsZero() {
		updatedAt = createdAt
	}
	return Note{ID: id, Scope: target, Text: text, CreatedAt: createdAt, UpdatedAt: updatedAt}, true
}

func parseHindsightTimestamp(raw string) time.Time {
	s := strings.TrimSpace(raw)
	for _, layout := range []string{time.RFC3339Nano, time.RFC3339} {
		if ts, err := time.Parse(layout, s); err == nil {
			return ts.UTC()
		}
	}
	return time.Time{}
}

func extractNoteIDFromDocumentID(docID, fallbackID string) string {
	if id, ok := strings.CutPrefix(docID, hindsightDocPrefixShared); ok && id != "" {
		return id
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
	hasPersonal, hasShared := false, false
	for _, t := range hit.Tags {
		switch {
		case strings.HasPrefix(t, UserTagPrefix):
			// Fail closed: never surface another user's tag or any personal tag on a non-attributed turn.
			if !scope.Personal() || t != scope.UserTag {
				return Note{}, false
			}
			hasPersonal = true
		case t == SharedTag:
			hasShared = true
		}
	}
	if hasPersonal == hasShared {
		return Note{}, false
	}
	noteScope := NoteScopeShared
	if hasPersonal {
		noteScope = NoteScopePersonal
	}
	return Note{
		ID:        extractNoteIDFromDocumentID(hit.DocumentID, hit.ID),
		Scope:     noteScope,
		Text:      text,
		UpdatedAt: parseHindsightTimestamp(hit.MentionedAt),
	}, true
}

// Recall retrieves conversational memories permitted for scope from Hindsight.
// A non-empty query runs RecallScoped; an empty query lists permitted notes.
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
		if scope.State == StateAttributed {
			personal, err := s.ListScoped(ctx, scope, NoteScopePersonal)
			if err != nil {
				return result, err
			}
			result.Notes = append(result.Notes, personal...)
		}
		shared, err := s.ListScoped(ctx, scope, NoteScopeShared)
		if err != nil {
			return result, err
		}
		result.Notes = append(result.Notes, shared...)
		return result, nil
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
	for _, hit := range hits {
		n, ok := recallHitToNote(hit, scope)
		if !ok {
			continue
		}
		dk := dedupeKey{scope: n.Scope, text: n.Text}
		if !seen[dk] {
			seen[dk] = true
			result.Notes = append(result.Notes, n)
		}
	}
	return result, nil
}

// Remember persists text verbatim in Hindsight under target (NoteScopePersonal
// or NoteScopeShared; otherwise ErrInvalidScope) with a deterministic scoped
// document_id.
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

	var docs []memory.HindsightDocument
	if err := s.withReprovision(ctx, func() error {
		var lerr error
		docs, lerr = c.ListDocumentsTagged(ctx, s.bankID, []string{tag})
		return lerr
	}); err != nil && !memory.IsHindsightNotFound(err) {
		return Note{}, err
	}

	id := noteID(resolved, cleaned)
	docID := docPrefix + id
	ts := s.now().UTC()
	createdAt := ts
	existingCount, foundExisting := 0, false
	for _, doc := range docs {
		n, ok := docToNote(doc, resolved, scope.UserTag, docPrefix)
		if !ok {
			continue
		}
		existingCount++
		if doc.ID == docID || n.Text == cleaned {
			foundExisting = true
			id, docID = n.ID, doc.ID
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
	if err := s.withReprovision(ctx, func() error {
		return c.RetainItems(ctx, s.bankID, []memory.RetainItem{item}, false)
	}); err != nil {
		return Note{}, err
	}
	return Note{ID: id, Scope: resolved, Text: cleaned, CreatedAt: createdAt, UpdatedAt: ts}, nil
}

// List returns all explicit personal notes stored for scope.
func (s *HindsightStore) List(ctx context.Context, scope Scope) ([]Note, error) {
	return s.ListScoped(ctx, scope, NoteScopePersonal)
}

// ListScoped returns all explicit notes stored in target (NoteScopePersonal or
// NoteScopeShared; otherwise ErrInvalidScope) for scope.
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
	slices.SortStableFunc(notes, func(a, b Note) int {
		if cmp := a.CreatedAt.Compare(b.CreatedAt); cmp != 0 {
			return cmp
		}
		return strings.Compare(a.ID, b.ID)
	})
	return notes, nil
}

// Forget removes personal notes for scope matching queryOrID by exact ID or
// case-insensitive substring.
func (s *HindsightStore) Forget(ctx context.Context, scope Scope, queryOrID string) (int, error) {
	return s.ForgetScoped(ctx, scope, NoteScopePersonal, queryOrID)
}

// ForgetScoped removes notes in target (NoteScopePersonal or NoteScopeShared;
// otherwise ErrInvalidScope) matching queryOrID by exact ID (preferred) or
// case-insensitive substring.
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

	var exact, substr []string
	lowerNeedle := strings.ToLower(needle)
	for _, doc := range docs {
		n, ok := docToNote(doc, resolved, scope.UserTag, docPrefix)
		if !ok {
			continue
		}
		if n.ID == needle || doc.ID == needle {
			exact = append(exact, doc.ID)
		} else if strings.Contains(strings.ToLower(n.Text), lowerNeedle) {
			substr = append(substr, doc.ID)
		}
	}
	toDelete := exact
	if len(toDelete) == 0 {
		toDelete = substr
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
