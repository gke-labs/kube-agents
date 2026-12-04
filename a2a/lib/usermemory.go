package lib

import (
	"encoding/json"
	"errors"
	"fmt"
	"time"
)

// UserMemory is the userMemory data part: what the gateway recalled from
// the person's conversational memory for this turn, written by the gateway
// only. It rides the submission beside the text, never inside it, so
// recalled notes stay out of the stored request, the rehydration primer
// and status cards. A turn that may not read memory (a wake, a profile
// child) carries no part at all.
type UserMemory struct {
	// Version is UserMemoryVersion.
	Version int `json:"v"`
	// Status is what the recall found: UserMemoryFound, UserMemoryNoMatch
	// or UserMemoryUnreachable. The model is told which, so it never has
	// to guess whether "I don't remember" means memory is down.
	Status string `json:"status"`
	// Scope is what this turn may read, decided by the gateway and never
	// widened by the worker: UserMemoryScopePersonal (the person's notes
	// and the team's) or UserMemoryScopeShared (the team's only).
	Scope string `json:"scope"`
	// Items are the recalled notes, present only when Status is
	// UserMemoryFound.
	Items []UserMemoryItem `json:"items,omitempty"`
}

// UserMemoryItem is one recalled note.
type UserMemoryItem struct {
	// ID is a short id for the note, unique within the part.
	ID string `json:"id"`
	// Scope is UserMemoryItemYou for the person's own note and
	// UserMemoryItemTeam for a shared one.
	Scope string `json:"scope"`
	// Saved is the date the note was saved (YYYY-MM-DD), when known.
	Saved string `json:"saved,omitempty"`
	// Standing marks a note from the standing-profile query (preferences,
	// clusters, how the person likes answers) rather than one keyed to
	// this message.
	Standing bool `json:"standing,omitempty"`
	// Text is the note.
	Text string `json:"text"`
}

const (
	userMemoryKey = "userMemory"

	// UserMemoryVersion is the one version there is.
	UserMemoryVersion = 1

	UserMemoryFound       = "found"
	UserMemoryNoMatch     = "no_match"
	UserMemoryUnreachable = "unreachable"

	UserMemoryScopePersonal = "personal+shared"
	UserMemoryScopeShared   = "shared"

	UserMemoryItemYou  = "you"
	UserMemoryItemTeam = "team"

	// UserMemoryMaxItems bounds the notes on one part.
	UserMemoryMaxItems = 40
	// UserMemoryTextCap bounds all notes' text together, in bytes: the
	// design's 600-token standing plus 1000-token topical budget with
	// headroom.
	UserMemoryTextCap = 8192
	// UserMemoryItemTextCap bounds one note's text, in bytes: core-agent's
	// memory block cuts a fact at 1000 bytes, and the reader's "whose note,
	// saved when" prefix takes up to about 40 of them, so a note under this
	// cap reaches the model whole.
	UserMemoryItemTextCap = 900
	// UserMemoryItemIDMax bounds an item's id, which a reader writes into
	// its memory block as it is: letters, digits, '-' and '_' only.
	UserMemoryItemIDMax = 16
)

// ValidUserMemoryItemID says id is a short id a reader may write as it is.
func ValidUserMemoryItemID(id string) bool {
	if id == "" || len(id) > UserMemoryItemIDMax {
		return false
	}
	for _, c := range id {
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '-' || c == '_') {
			return false
		}
	}
	return true
}

// Validate refuses a part a reader must not act on.
func (m UserMemory) Validate() error {
	if m.Version != UserMemoryVersion {
		return fmt.Errorf("user memory: version %d, want %d", m.Version, UserMemoryVersion)
	}
	switch m.Scope {
	case UserMemoryScopePersonal, UserMemoryScopeShared:
	default:
		return fmt.Errorf("user memory: unknown scope %q", m.Scope)
	}
	switch m.Status {
	case UserMemoryFound:
		if len(m.Items) == 0 {
			return errors.New("user memory: found with no items")
		}
	case UserMemoryNoMatch, UserMemoryUnreachable:
		if len(m.Items) != 0 {
			return fmt.Errorf("user memory: %s with items", m.Status)
		}
	default:
		return fmt.Errorf("user memory: unknown status %q", m.Status)
	}
	if len(m.Items) > UserMemoryMaxItems {
		return fmt.Errorf("user memory: %d items, cap %d", len(m.Items), UserMemoryMaxItems)
	}
	seen := make(map[string]bool, len(m.Items))
	total := 0
	for _, it := range m.Items {
		if !ValidUserMemoryItemID(it.ID) || seen[it.ID] {
			return fmt.Errorf("user memory: missing, malformed or repeated item id %q", it.ID)
		}
		if it.Saved != "" {
			if _, err := time.Parse(time.DateOnly, it.Saved); err != nil {
				return fmt.Errorf("user memory: item %q saved %q is not a date", it.ID, it.Saved)
			}
		}
		seen[it.ID] = true
		switch it.Scope {
		case UserMemoryItemTeam:
		case UserMemoryItemYou:
			// A shared-scope turn never carries a personal note, whatever
			// wrote the part.
			if m.Scope != UserMemoryScopePersonal {
				return fmt.Errorf("user memory: personal item %q on a %s turn", it.ID, m.Scope)
			}
		default:
			return fmt.Errorf("user memory: item %q has unknown scope %q", it.ID, it.Scope)
		}
		if it.Text == "" || len(it.Text) > UserMemoryItemTextCap {
			return fmt.Errorf("user memory: item %q is empty or over %d bytes", it.ID, UserMemoryItemTextCap)
		}
		total += len(it.Text)
	}
	if total > UserMemoryTextCap {
		return fmt.Errorf("user memory: %d bytes of notes, cap %d", total, UserMemoryTextCap)
	}
	return nil
}

// UserMemoryPart is m as a data part, refused when it doesn't validate.
func UserMemoryPart(m UserMemory) (Part, error) {
	if err := m.Validate(); err != nil {
		return Part{}, err
	}
	data, err := json.Marshal(map[string]UserMemory{userMemoryKey: m})
	if err != nil {
		return Part{}, err
	}
	return Part{Kind: "data", Data: data}, nil
}

// UserMemoryOf finds the userMemory part among parts. A part that doesn't
// validate, or a second one, is an error, and the reader goes on as though
// the turn carried no memory.
func UserMemoryOf(parts []Part) (UserMemory, bool, error) {
	var found *UserMemory
	for _, p := range parts {
		raw, ok := wrappedData(p, userMemoryKey)
		if !ok {
			continue
		}
		if found != nil {
			return UserMemory{}, true, errors.New("user memory: more than one userMemory part")
		}
		var m UserMemory
		if err := json.Unmarshal(raw, &m); err != nil {
			return UserMemory{}, true, fmt.Errorf("user memory: %w", err)
		}
		if err := m.Validate(); err != nil {
			return UserMemory{}, true, err
		}
		found = &m
	}
	if found == nil {
		return UserMemory{}, false, nil
	}
	return *found, true, nil
}
