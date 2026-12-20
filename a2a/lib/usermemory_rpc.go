package lib

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strings"
	"time"
)

// Attested-pod RPC for session conversational memory tools (#8073).
//
// A session pod never holds a NATS KV or Hindsight grant and never supplies a
// user identity. Instead, on human turns where conversational memory is
// enabled (advertised via UserMemoryEnabledPart), the session worker sends
// {op, task, text, id, scope} to UserMemoryAskSubject(pod) and reads the
// gateway's answer on UserMemoryReplySubject(pod, id).
//
// Both subjects live outside a2a.*, beyond every a2a.> grant (web and console
// hold one), mirroring credential.session.turn.<pod> / turnreply.<pod>.>. The
// auth callout binds each session pod to its exact ask subject and reply
// prefix from the Kubernetes API server's attested pod name, so no pod can
// ask in another pod's name or read another pod's memory answers.
const (
	UserMemoryAskPrefix     = "memory.session.ask."
	UserMemoryAskWildcard   = UserMemoryAskPrefix + "*"
	UserMemoryReplyPrefix   = "memory.session.reply."
	UserMemoryReplyWildcard = UserMemoryReplyPrefix + ">"

	// UserMemoryOp* are the four narrow conversational memory RPC operations.
	UserMemoryOpRemember  = "remember"
	UserMemoryOpForget    = "forget"
	UserMemoryOpForgetAll = "forget_all"
	UserMemoryOpList      = "list_memories"

	// Wire bounds for memory RPC asks, answers, and forget queries.
	// UserMemoryAnswerMaxEntries and UserMemoryAnswerMaxTotalBytes match
	// usermemory.DefaultMaxNotesPerUser and DefaultMaxUserRecordBytes (pinned
	// by usermemory.TestLibUserMemoryConstantParity) so list_memories answers
	// are not capped at the smaller pre-turn recall prompt budget
	// (UserMemoryMaxEntries / UserMemoryMaxTotalBytes).
	UserMemoryAskMaxBytes         = 16 * 1024
	UserMemoryAnswerMaxEntries    = 100
	UserMemoryAnswerMaxTotalBytes = 60 * 1024
	UserMemoryAnswerMaxBytes      = 96 * 1024
	UserMemoryErrorMaxBytes       = 512
	UserMemoryForgetQueryMaxBytes = 512

	userMemoryEnabledKey = "userMemoryEnabled"
	userMemorySubjectDot = "."
)

// UserMemoryAskSubject is where pod sends a conversational memory RPC ask.
func UserMemoryAskSubject(pod string) string {
	return UserMemoryAskPrefix + pod
}

// ParseUserMemoryAskSubject extracts the attested pod name from
// memory.session.ask.<pod>.
func ParseUserMemoryAskSubject(subject string) (string, error) {
	pod, ok := strings.CutPrefix(subject, UserMemoryAskPrefix)
	if !ok || !oneToken(pod) {
		return "", fmt.Errorf("%q is not %s<pod>", subject, UserMemoryAskPrefix)
	}
	return pod, nil
}

// UserMemoryReplySubject is where pod's memory RPC ask id is answered.
func UserMemoryReplySubject(pod, id string) string {
	return UserMemoryReplyPrefix + pod + userMemorySubjectDot + id
}

// ValidUserMemoryReplySubject reports whether reply is
// memory.session.reply.<pod>.<id> with pod and id each one subject token.
func ValidUserMemoryReplySubject(pod, reply string) bool {
	id, ok := strings.CutPrefix(reply, UserMemoryReplyPrefix+pod+userMemorySubjectDot)
	return ok && oneToken(pod) && oneToken(id)
}

// UserMemoryEnabled is the userMemoryEnabled data part attached by the gateway
// on human session turns when conversational memory tools are armed. Carrying
// it as an explicit part lets the session worker withhold memory tools when
// A2A_MEMORY_MODE=off, on wakes/children, or behind an older gateway.
type UserMemoryEnabled struct {
	State string `json:"state"`
}

func validUserMemoryEnabledState(state string) bool {
	switch state {
	case UserMemoryStateAttributed, UserMemoryStateSharedSpace, UserMemoryStateUnattributable, UserMemoryStateUnattended:
		return true
	}
	return false
}

// UserMemoryEnabledPart encodes cfg as a validated userMemoryEnabled data part.
func UserMemoryEnabledPart(cfg UserMemoryEnabled) (Part, error) {
	if !validUserMemoryEnabledState(cfg.State) {
		return Part{}, fmt.Errorf("user memory enabled: invalid state %q", cfg.State)
	}
	data, err := json.Marshal(map[string]UserMemoryEnabled{userMemoryEnabledKey: cfg})
	if err != nil {
		return Part{}, err
	}
	return Part{Kind: userMemoryPartKind, Data: data}, nil
}

// UserMemoryEnabledOf finds and strictly validates the userMemoryEnabled part
// among parts.
func UserMemoryEnabledOf(parts []Part) (UserMemoryEnabled, bool, error) {
	var found *UserMemoryEnabled
	for _, p := range parts {
		raw, ok := wrappedData(p, userMemoryEnabledKey)
		if !ok {
			continue
		}
		if found != nil {
			return UserMemoryEnabled{}, true, errors.New("user memory enabled: more than one userMemoryEnabled part")
		}
		var wrap map[string]json.RawMessage
		if err := json.Unmarshal(p.Data, &wrap); err != nil || len(wrap) != 1 {
			return UserMemoryEnabled{}, true, errors.New("user memory enabled: the part carries more than the marker")
		}
		var cfg UserMemoryEnabled
		dec := json.NewDecoder(bytes.NewReader(raw))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&cfg); err != nil {
			return UserMemoryEnabled{}, true, fmt.Errorf("user memory enabled: %w", err)
		}
		if _, err := dec.Token(); !errors.Is(err, io.EOF) {
			return UserMemoryEnabled{}, true, errors.New("user memory enabled: trailing data")
		}
		if !validUserMemoryEnabledState(cfg.State) {
			return UserMemoryEnabled{}, true, fmt.Errorf("user memory enabled: invalid state %q", cfg.State)
		}
		found = &cfg
	}
	if found == nil {
		return UserMemoryEnabled{}, false, nil
	}
	return *found, true, nil
}

// ExtractUserMemoryEnabled decodes an A2A Message payload and extracts its
// validated userMemoryEnabled data part, if present.
func ExtractUserMemoryEnabled(payload []byte) (*UserMemoryEnabled, bool, error) {
	var m Message
	if err := json.Unmarshal(payload, &m); err != nil {
		return nil, false, fmt.Errorf("user memory enabled: %w", err)
	}
	cfg, found, err := UserMemoryEnabledOf(m.Parts)
	if err != nil {
		return nil, found, err
	}
	if !found {
		return nil, false, nil
	}
	return &cfg, true, nil
}

// UserMemoryAsk is a session pod's memory RPC request. The pod never supplies
// a user ID or principal tag; the gateway derives the caller's scope from the
// attested pod name and active task record.
type UserMemoryAsk struct {
	Op    string `json:"op"`
	Task  string `json:"task"`
	Text  string `json:"text,omitempty"`
	ID    string `json:"id,omitempty"`
	Scope string `json:"scope,omitempty"`
}

// UserMemoryAnswer is the gateway's reply to a UserMemoryAsk. Exactly one of
// OK or Error is set. Truncated is true when Entries was capped by answer
// count or size limits and additional notes were omitted.
type UserMemoryAnswer struct {
	OK        bool              `json:"ok,omitempty"`
	Error     string            `json:"error,omitempty"`
	Note      *UserMemoryEntry  `json:"note,omitempty"`
	Entries   []UserMemoryEntry `json:"entries,omitempty"`
	Removed   int               `json:"removed,omitempty"`
	Truncated bool              `json:"truncated,omitempty"`
}

// MarshalUserMemoryAsk validates and encodes a UserMemoryAsk.
func MarshalUserMemoryAsk(a UserMemoryAsk) ([]byte, error) {
	if err := validateUserMemoryAsk(a); err != nil {
		return nil, err
	}
	raw, err := json.Marshal(a)
	if err != nil {
		return nil, err
	}
	if len(raw) > UserMemoryAskMaxBytes {
		return nil, fmt.Errorf("user memory ask: %d bytes, at most %d", len(raw), UserMemoryAskMaxBytes)
	}
	return raw, nil
}

// ParseUserMemoryAsk strictly decodes and validates a UserMemoryAsk.
func ParseUserMemoryAsk(data []byte) (UserMemoryAsk, error) {
	if len(data) > UserMemoryAskMaxBytes {
		return UserMemoryAsk{}, fmt.Errorf("user memory ask: %d bytes, at most %d", len(data), UserMemoryAskMaxBytes)
	}
	var a UserMemoryAsk
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&a); err != nil {
		return UserMemoryAsk{}, fmt.Errorf("user memory ask: %w", err)
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return UserMemoryAsk{}, errors.New("user memory ask: trailing data")
	}
	if err := validateUserMemoryAsk(a); err != nil {
		return UserMemoryAsk{}, err
	}
	return a, nil
}

func validateUserMemoryAsk(a UserMemoryAsk) error {
	if !oneToken(a.Task) {
		return fmt.Errorf("user memory ask: task %q is not one subject token", a.Task)
	}
	if a.Scope != "" && a.Scope != UserMemoryScopePersonal && a.Scope != UserMemoryScopeShared {
		return fmt.Errorf("user memory ask: invalid scope %q", a.Scope)
	}
	switch a.Op {
	case UserMemoryOpRemember:
		if strings.TrimSpace(a.Text) == "" {
			return errors.New("user memory ask: remember requires non-empty text")
		}
		if len(a.Text) > UserMemoryMaxEntryBytes {
			return fmt.Errorf("user memory ask: text is %d bytes, at most %d", len(a.Text), UserMemoryMaxEntryBytes)
		}
		if a.ID != "" {
			return errors.New("user memory ask: remember does not take id")
		}
	case UserMemoryOpForget:
		if strings.TrimSpace(a.ID) == "" {
			return errors.New("user memory ask: forget requires non-empty id")
		}
		if len(a.ID) > UserMemoryForgetQueryMaxBytes {
			return fmt.Errorf("user memory ask: id is %d bytes, at most %d", len(a.ID), UserMemoryForgetQueryMaxBytes)
		}
		if a.Text != "" {
			return errors.New("user memory ask: forget does not take text")
		}
	case UserMemoryOpForgetAll:
		if a.Scope == UserMemoryScopeShared {
			return errors.New("user memory ask: forget_all only supports personal scope")
		}
		if a.Text != "" || a.ID != "" {
			return errors.New("user memory ask: forget_all takes neither text nor id")
		}
	case UserMemoryOpList:
		if a.Text != "" || a.ID != "" {
			return errors.New("user memory ask: list_memories takes neither text nor id")
		}
	default:
		return fmt.Errorf("user memory ask: unknown op %q", a.Op)
	}
	return nil
}

// MarshalUserMemoryAnswer validates and encodes a UserMemoryAnswer.
func MarshalUserMemoryAnswer(a UserMemoryAnswer) ([]byte, error) {
	if err := validateUserMemoryAnswer(a); err != nil {
		return nil, err
	}
	raw, err := json.Marshal(a)
	if err != nil {
		return nil, err
	}
	if len(raw) > UserMemoryAnswerMaxBytes {
		return nil, fmt.Errorf("user memory answer: %d bytes, at most %d", len(raw), UserMemoryAnswerMaxBytes)
	}
	return raw, nil
}

// ParseUserMemoryAnswer strictly decodes and validates a UserMemoryAnswer.
func ParseUserMemoryAnswer(data []byte) (UserMemoryAnswer, error) {
	if len(data) > UserMemoryAnswerMaxBytes {
		return UserMemoryAnswer{}, fmt.Errorf("user memory answer: %d bytes, at most %d", len(data), UserMemoryAnswerMaxBytes)
	}
	var a UserMemoryAnswer
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&a); err != nil {
		return UserMemoryAnswer{}, fmt.Errorf("user memory answer: %w", err)
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return UserMemoryAnswer{}, errors.New("user memory answer: trailing data")
	}
	if err := validateUserMemoryAnswer(a); err != nil {
		return UserMemoryAnswer{}, err
	}
	return a, nil
}

func validateUserMemoryEntry(e UserMemoryEntry) error {
	if e.Scope != UserMemoryScopePersonal && e.Scope != UserMemoryScopeShared {
		return fmt.Errorf("invalid scope %q", e.Scope)
	}
	if strings.TrimSpace(e.Text) == "" {
		return errors.New("empty text")
	}
	if len(e.Text) > UserMemoryMaxEntryBytes {
		return fmt.Errorf("text is %d bytes, at most %d", len(e.Text), UserMemoryMaxEntryBytes)
	}
	if e.ID != "" && !validUserMemoryID(e.ID) {
		return errors.New("invalid id")
	}
	if e.UpdatedAt != "" {
		if _, err := time.Parse(time.RFC3339, e.UpdatedAt); err != nil {
			return fmt.Errorf("invalid updatedAt %q", e.UpdatedAt)
		}
	}
	return nil
}

func validateUserMemoryAnswer(a UserMemoryAnswer) error {
	switch {
	case a.OK && a.Error != "":
		return errors.New("user memory answer: both ok and error set")
	case !a.OK && a.Error == "":
		return errors.New("user memory answer: neither ok nor error set")
	case !a.OK:
		if len(a.Error) > UserMemoryErrorMaxBytes {
			return fmt.Errorf("user memory answer: error is %d bytes, at most %d", len(a.Error), UserMemoryErrorMaxBytes)
		}
		if a.Note != nil || len(a.Entries) > 0 || a.Removed != 0 || a.Truncated {
			return errors.New("user memory answer: error response cannot carry payload")
		}
		return nil
	}
	if a.Removed < 0 {
		return errors.New("user memory answer: negative removed count")
	}
	if a.Note != nil {
		if err := validateUserMemoryEntry(*a.Note); err != nil {
			return fmt.Errorf("user memory answer: note: %w", err)
		}
	}
	if len(a.Entries) > UserMemoryAnswerMaxEntries {
		return fmt.Errorf("user memory answer: %d entries, at most %d", len(a.Entries), UserMemoryAnswerMaxEntries)
	}
	totalBytes := 0
	for i, e := range a.Entries {
		if err := validateUserMemoryEntry(e); err != nil {
			return fmt.Errorf("user memory answer: entry %d: %w", i, err)
		}
		totalBytes += len(e.Text)
		if totalBytes > UserMemoryAnswerMaxTotalBytes {
			return fmt.Errorf("user memory answer: total text %d bytes exceeds %d", totalBytes, UserMemoryAnswerMaxTotalBytes)
		}
	}
	return nil
}
