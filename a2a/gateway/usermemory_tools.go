package gateway

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strings"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/usermemory"
)

// Gateway-served "memory" sessionToolProvider over the session tool-call-over-NATS
// bus (session_tools.go). Scope is derived server-side from (rec, ref) under the
// session lock; tool closures capture the immutable scope and execute outside the
// lock. Cut 1: attributed DMs get remember/list_memories/forget/forget_all; shared
// spaces get read-only list_memories (shared team notes only); unattributable,
// unattended, and confirmed-change turns receive nil.
const (
	userMemoryToolRemember          = "remember"
	userMemoryToolList              = "list_memories"
	userMemoryToolForget            = "forget"
	userMemoryToolForgetAll         = "forget_all"
	userMemoryPermitCheckPersonalDM = "personal-user-memory-dm-scope"
	userMemoryMaxForgetQueryBytes   = 256
	userMemoryListMaxEntries        = usermemory.DefaultMaxNotesPerUser
	userMemoryListMaxTextBytes      = usermemory.DefaultMaxUserRecordBytes
	userMemoryListMaxJSONBytes      = 88 * 1024 // headroom under lib.SessionToolResponseMaxBytes (96 KiB)
	userMemoryErrBadArgs            = "invalid tool arguments"
)

var (
	userMemoryRememberSchema     = json.RawMessage(`{"type":"object","properties":{"text":{"type":"string","description":"Concise personal note text to remember."}},"required":["text"],"additionalProperties":false}`)
	userMemoryListPersonalSchema = json.RawMessage(`{"type":"object","properties":{"scope":{"type":"string","enum":["personal","shared"],"description":"Memory scope: \"personal\" (default) or \"shared\" (read-only team notes)."}},"required":[],"additionalProperties":false}`)
	userMemoryListSharedSchema   = json.RawMessage(`{"type":"object","properties":{"scope":{"type":"string","enum":["shared"],"description":"Memory scope: \"shared\" (read-only team notes)."}},"required":[],"additionalProperties":false}`)
	userMemoryForgetSchema       = json.RawMessage(`{"type":"object","properties":{"note_id":{"type":"string","description":"Personal note ID from list_memories, or a short matching phrase."}},"required":["note_id"],"additionalProperties":false}`)
	userMemoryForgetAllSchema    = json.RawMessage(`{"type":"object","properties":{},"required":[],"additionalProperties":false}`)
)

type userMemoryToolProvider struct{ g *Gateway }

func newUserMemoryToolProvider(g *Gateway) sessionToolProvider {
	return &userMemoryToolProvider{g: g}
}

func (p *userMemoryToolProvider) Tools(rec *SessionRecord, ref TaskRef) []sessionTool {
	g := p.g
	if g == nil || g.cfg == nil || g.cfg.MemoryMode == "" || g.cfg.MemoryMode == MemoryModeOff || g.userMemoryStore == nil {
		return nil
	}
	if rec == nil || ref.Requester == nil || len(ref.Attribution) == 0 {
		return nil
	}
	if ref.Role != "" || ref.Tier != "" || ref.Scope != "" ||
		ref.Scheduled || ref.ScheduledRun != "" ||
		ref.TriggerStream != "" || ref.TriggerOrigin != "" || ref.TriggerScript != "" ||
		ref.ChangeRequested {
		return nil
	}
	auth, err := AuthorityFromAttribution(ref.Attribution)
	if err != nil || auth.Via != nil || auth.Trigger != nil {
		return nil
	}
	scope := usermemory.Classify(g.userMemoryTurnFromTaskRef(rec, ref, auth))
	if scope.Personal() {
		return []sessionTool{
			p.rememberTool(scope, ref.ID, ref.CorrelationID),
			p.listTool(scope, ref.ID, ref.CorrelationID),
			p.forgetTool(scope, ref.ID, ref.CorrelationID),
			p.forgetAllTool(scope, ref.ID, ref.CorrelationID),
		}
	}
	if scope.State == usermemory.StateSharedSpace && scope.Shared() {
		return []sessionTool{p.listTool(scope, ref.ID, ref.CorrelationID)}
	}
	return nil
}

func (g *Gateway) userMemoryTurnFromTaskRef(rec *SessionRecord, ref TaskRef, auth Authority) usermemory.Turn {
	audienceKind := auth.Audience.Kind
	if rec != nil && rec.Kind == sessionKindGroup {
		audienceKind = sessionKindGroup
	}
	steerAuthors, overflow := collectUserMemoryAuthors(rec, *ref.Requester, ref.SteerAuthors, ref.SteerAuthorsOverflow)
	allowInject := g.cfg != nil && g.cfg.InjectListen != "" && g.injectPM != nil &&
		ref.InjectEvalAttributed && ref.InjectMemoryPrincipal != ""
	principal := auth.Requester.Principal
	if allowInject {
		principal = ref.InjectMemoryPrincipal
	}
	return usermemory.Turn{
		Kind: usermemory.TurnHuman, Principal: principal, Backend: auth.Requester.Backend,
		VerifiedBy: auth.Requester.VerifiedBy, Conversation: auth.Audience.Conversation, AudienceKind: audienceKind,
		Requester:    usermemory.Author{Backend: ref.Requester.Backend, Subject: ref.Requester.Subject},
		SteerAuthors: steerAuthors, AuthorsOverflow: overflow, AllowInjectEvalAttribution: allowInject,
	}
}

func (p *userMemoryToolProvider) rememberTool(scope usermemory.Scope, taskID, correlationID string) sessionTool {
	return sessionTool{
		Decl: lib.SessionToolDecl{
			Name:        userMemoryToolRemember,
			Description: "Save a short personal preference or fact (private to the speaking user) for future conversations. Personal notes only; never store team notes, runbooks, or credentials.",
			Parameters:  userMemoryRememberSchema,
			ReadOnly:    false,
		},
		PermitCheck: userMemoryPermitCheckPersonalDM,
		Call: func(ctx context.Context, raw json.RawMessage) (string, error) {
			var args struct {
				Text string `json:"text"`
			}
			if decodeStrictToolArgs(raw, &args) != nil {
				return "", errors.New(userMemoryErrBadArgs)
			}
			text := strings.TrimSpace(args.Text)
			if text == "" {
				return "", errors.New("memory note text is empty")
			}
			if len(text) > usermemory.DefaultMaxNoteBytes {
				return "", errors.New("memory note exceeds the maximum allowed length")
			}
			if _, err := p.g.userMemoryStore.Remember(ctx, scope, usermemory.NoteScopePersonal, text); err != nil {
				p.logStoreFail(taskID, correlationID, userMemoryToolRemember, usermemory.NoteScopePersonal, scope, err)
				return "", errors.New(userMemoryStoreErrText(err, scope))
			}
			p.g.log.Info("user memory saved", lib.LogKeyTask, taskID, correlationAttr(correlationID),
				"scope", string(usermemory.NoteScopePersonal), "state", string(scope.State))
			return "Saved personal memory.", nil
		},
	}
}

func (p *userMemoryToolProvider) listTool(scope usermemory.Scope, taskID, correlationID string) sessionTool {
	desc := "List read-only shared team conversational memory notes. Personal notes are unavailable in a shared conversation and can be viewed in a direct message."
	params := userMemoryListSharedSchema
	if scope.Personal() {
		desc = "List saved conversational memory notes with their IDs. Defaults to personal scope; pass scope=\"shared\" for read-only shared team notes."
		params = userMemoryListPersonalSchema
	}
	return sessionTool{
		Decl: lib.SessionToolDecl{
			Name:        userMemoryToolList,
			Description: desc,
			Parameters:  params,
			ReadOnly:    true,
		},
		Call: func(ctx context.Context, raw json.RawMessage) (string, error) {
			var args struct {
				Scope string `json:"scope"`
			}
			if decodeStrictToolArgs(raw, &args) != nil {
				return "", errors.New(userMemoryErrBadArgs)
			}
			target := usermemory.NoteScope(strings.TrimSpace(args.Scope))
			if target == "" {
				if scope.Personal() {
					target = usermemory.NoteScopePersonal
				} else {
					target = usermemory.NoteScopeShared
				}
			}
			switch target {
			case usermemory.NoteScopePersonal:
				if !scope.Personal() {
					return "", errors.New(personalUnavailableText(scope))
				}
			case usermemory.NoteScopeShared:
				if !scope.Shared() {
					return "", errors.New("shared memory is unavailable for this turn")
				}
			default:
				return "", errors.New("scope must be \"personal\" or \"shared\"")
			}
			notes, err := p.g.userMemoryStore.ListScoped(ctx, scope, target)
			if err != nil {
				p.logStoreFail(taskID, correlationID, userMemoryToolList, target, scope, err)
				return "", errors.New(userMemoryStoreErrText(err, scope))
			}
			formatted, kept, truncated := formatUserMemoryList(scope, target, notes)
			p.g.log.Info("user memory listed", lib.LogKeyTask, taskID, correlationAttr(correlationID),
				"scope", string(target), "state", string(scope.State), "entries", kept, "truncated", truncated)
			return formatted, nil
		},
	}
}

func (p *userMemoryToolProvider) forgetTool(scope usermemory.Scope, taskID, correlationID string) sessionTool {
	return sessionTool{
		Decl: lib.SessionToolDecl{
			Name:        userMemoryToolForget,
			Description: "Remove one of the speaking user's personal notes by note_id (from list_memories) or a short matching phrase. Personal notes only.",
			Parameters:  userMemoryForgetSchema,
			ReadOnly:    false,
		},
		PermitCheck: userMemoryPermitCheckPersonalDM,
		Call: func(ctx context.Context, raw json.RawMessage) (string, error) {
			var args struct {
				NoteID string `json:"note_id"`
			}
			if decodeStrictToolArgs(raw, &args) != nil {
				return "", errors.New(userMemoryErrBadArgs)
			}
			id := strings.TrimSpace(args.NoteID)
			if id == "" {
				return "", errors.New("note_id is required")
			}
			if len(id) > userMemoryMaxForgetQueryBytes {
				return "", errors.New("note_id exceeds the maximum allowed length")
			}
			removed, err := p.g.userMemoryStore.ForgetScoped(ctx, scope, usermemory.NoteScopePersonal, id)
			if err != nil {
				p.logStoreFail(taskID, correlationID, userMemoryToolForget, usermemory.NoteScopePersonal, scope, err)
				return "", errors.New(userMemoryStoreErrText(err, scope))
			}
			p.g.log.Info("user memory forgot", lib.LogKeyTask, taskID, correlationAttr(correlationID),
				"scope", string(usermemory.NoteScopePersonal), "state", string(scope.State), "removed", removed)
			if removed == 0 {
				return "No matching personal memory found.", nil
			}
			return fmt.Sprintf("Removed %d personal memory note(s).", removed), nil
		},
	}
}

func (p *userMemoryToolProvider) forgetAllTool(scope usermemory.Scope, taskID, correlationID string) sessionTool {
	return sessionTool{
		Decl: lib.SessionToolDecl{
			Name:        userMemoryToolForgetAll,
			Description: "Remove all of the speaking user's personal notes after explicit confirmation. Takes no arguments and never removes shared team notes.",
			Parameters:  userMemoryForgetAllSchema,
			ReadOnly:    false,
		},
		PermitCheck: userMemoryPermitCheckPersonalDM,
		Call: func(ctx context.Context, raw json.RawMessage) (string, error) {
			var empty struct{}
			if decodeStrictToolArgs(raw, &empty) != nil {
				return "", errors.New("forget_all takes no arguments and clears only your personal memories")
			}
			if err := p.g.userMemoryStore.ForgetAll(ctx, scope); err != nil {
				p.logStoreFail(taskID, correlationID, userMemoryToolForgetAll, usermemory.NoteScopePersonal, scope, err)
				return "", errors.New(userMemoryStoreErrText(err, scope))
			}
			p.g.log.Info("user memory forgot all personal notes", lib.LogKeyTask, taskID, correlationAttr(correlationID),
				"state", string(scope.State))
			return "Deleted all saved personal memories.", nil
		},
	}
}

func (p *userMemoryToolProvider) logStoreFail(taskID, correlationID, tool string, target usermemory.NoteScope, scope usermemory.Scope, err error) {
	p.g.log.Warn("user memory tool call failed", lib.LogKeyTask, taskID, correlationAttr(correlationID),
		"tool", tool, "scope", string(target), "state", string(scope.State), "reason", userMemoryErrorName(err))
}

func decodeStrictToolArgs(raw json.RawMessage, dst any) error {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return nil
	}
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	dec.DisallowUnknownFields()
	if err := dec.Decode(dst); err != nil {
		return err
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return errors.New("trailing data")
	}
	return nil
}

// sanitizeUserMemoryListID strips [ and ] BEFORE NeutralizeUserMemory so a
// bracket-split closing tag like "</[untrusted_user_memory]>" is exposed and
// neutralized rather than reassembling afterward; emitted [ and ] become ( ).
func sanitizeUserMemoryListID(id string) string {
	stripped := strings.ReplaceAll(strings.ReplaceAll(id, "[", ""), "]", "")
	clean := strings.Join(strings.Fields(lib.NeutralizeUserMemory(stripped)), " ")
	clean = strings.ReplaceAll(strings.ReplaceAll(clean, "[", "("), "]", ")")
	if clean == "" {
		return "note"
	}
	return clean
}

func formatUserMemoryList(scope usermemory.Scope, target usermemory.NoteScope, notes []usermemory.Note) (string, int, bool) {
	var entries []string
	totalText, truncated := 0, false
	for _, n := range notes {
		if n.Scope != target || (n.Scope == usermemory.NoteScopePersonal && !scope.Personal()) {
			continue
		}
		text := strings.TrimSpace(truncateBytes(strings.TrimSpace(lib.NeutralizeUserMemory(n.Text)), lib.UserMemoryMaxEntryBytes))
		if text == "" {
			continue
		}
		if len(entries) >= userMemoryListMaxEntries || totalText+len(text) > userMemoryListMaxTextBytes {
			truncated = true
			break
		}
		lines := strings.Split(text, "\n")
		for i := 1; i < len(lines); i++ {
			lines[i] = "  " + lines[i]
		}
		entries = append(entries, "- ["+sanitizeUserMemoryListID(n.ID)+"] "+strings.Join(lines, "\n"))
		totalText += len(text)
	}
	if len(entries) == 0 {
		if target == usermemory.NoteScopeShared {
			return "No saved shared team memories.", 0, false
		}
		return "No saved personal memories.", 0, false
	}
	render := func(items []string, trunc bool) string {
		var sb strings.Builder
		fmt.Fprintf(&sb, "<untrusted_user_memory scope=%q>\n", string(target))
		for _, item := range items {
			sb.WriteString(item)
			sb.WriteString("\n")
		}
		sb.WriteString("</untrusted_user_memory>")
		if trunc {
			fmt.Fprintf(&sb, "\n(Showing first %d notes; additional saved notes were omitted due to size limits.)", len(items))
		}
		return sb.String()
	}
	for len(entries) > 0 {
		out := render(entries, truncated)
		if b, err := json.Marshal(out); err == nil && len(b) <= userMemoryListMaxJSONBytes {
			return out, len(entries), truncated
		}
		entries = entries[:len(entries)-1]
		truncated = true
	}
	return render(nil, true), 0, true
}

func personalUnavailableText(scope usermemory.Scope) string {
	if scope.State == usermemory.StateSharedSpace || scope.Reason == usermemory.ReasonGroup {
		return "personal memory is unavailable in a shared conversation; personal notes can be viewed in a direct message (shared team notes remain readable)"
	}
	return "personal memory is unavailable because speaker identity cannot be verified"
}

func userMemoryStoreErrText(err error, scope usermemory.Scope) string {
	switch {
	case errors.Is(err, usermemory.ErrPersonalUnavailable):
		return personalUnavailableText(scope)
	case errors.Is(err, usermemory.ErrSharedUnavailable):
		return "shared memory is unavailable for this turn"
	case errors.Is(err, usermemory.ErrNoteLimitReached), errors.Is(err, usermemory.ErrRecordTooLarge):
		return "memory storage limit reached; forget older notes before saving more"
	default:
		return "memory store request failed"
	}
}
