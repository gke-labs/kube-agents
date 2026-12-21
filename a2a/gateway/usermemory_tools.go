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
// unattended, confirmed-change, and tainted turns receive nil.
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

	userMemoryListOpenFmt     = "<untrusted_user_memory scope=%q>\n"
	userMemoryListClose       = "</untrusted_user_memory>"
	userMemoryListEntryPrefix = "- ["
	userMemoryListEntryMid    = "] "
	userMemoryListIndent      = "  "
	userMemoryListNewline     = "\n"
	userMemoryFallbackID      = "note"
	userMemoryListTruncFmt    = "\n(Showing first %d notes; additional saved notes were omitted due to size limits.)"

	userMemoryDescRemember      = "Save a short personal preference or fact (private to the speaking user) for future conversations. Personal notes only; never store team notes, runbooks, or credentials."
	userMemoryDescListPersonal  = "List saved conversational memory notes with their IDs. Defaults to personal scope; pass scope=\"shared\" for read-only shared team notes."
	userMemoryDescListShared    = "List read-only shared team conversational memory notes. Personal notes are unavailable in a shared conversation and can be viewed in a direct message."
	userMemoryDescForget        = "Remove one of the speaking user's personal notes by note_id (from list_memories) or a short matching phrase. Personal notes only."
	userMemoryDescForgetAll     = "Remove all of the speaking user's personal notes after explicit confirmation. Takes no arguments and never removes shared team notes."
	userMemoryParamTextDesc     = "Concise personal note text to remember."
	userMemoryParamScopeDesc    = "Memory scope: \"personal\" (default) or \"shared\" (read-only team notes)."
	userMemoryParamSharedDesc   = "Memory scope: \"shared\" (read-only team notes)."
	userMemoryParamNoteIDDesc   = "Personal note ID from list_memories, or a short matching phrase."
	userMemoryMsgSaved          = "Saved personal memory."
	userMemoryMsgNonePersonal   = "No saved personal memories."
	userMemoryMsgNoneShared     = "No saved shared team memories."
	userMemoryMsgForgetNone     = "No matching personal memory found."
	userMemoryMsgForgetFmt      = "Removed %d personal memory note(s)."
	userMemoryMsgForgotAll      = "Deleted all saved personal memories."
	userMemoryErrBadArgs        = "invalid tool arguments"
	userMemoryErrTrailing       = "trailing data"
	userMemoryErrTextEmpty      = "memory note text is empty"
	userMemoryErrTextTooLong    = "memory note exceeds the maximum allowed length"
	userMemoryErrNoteIDEmpty    = "note_id is required"
	userMemoryErrNoteIDTooLong  = "note_id exceeds the maximum allowed length"
	userMemoryErrForgetAllArgs  = "forget_all takes no arguments and clears only your personal memories"
	userMemoryErrInvalidScope   = "scope must be \"personal\" or \"shared\""
	userMemoryErrPersonalGroup  = "personal memory is unavailable in a shared conversation; personal notes can be viewed in a direct message (shared team notes remain readable)"
	userMemoryErrPersonalUnattr = "personal memory is unavailable because speaker identity cannot be verified"
	userMemoryErrSharedUnavail  = "shared memory is unavailable for this turn"
	userMemoryErrLimitReached   = "memory note limit reached; forget older notes before saving more"
	userMemoryErrRecordTooLarge = "memory storage limit reached; forget older notes before saving more"
	userMemoryErrStoreFailed    = "memory store request failed"

	userMemoryToolLogTool      = "tool"
	userMemoryToolLogScope     = "scope"
	userMemoryToolLogRemoved   = "removed"
	userMemoryToolLogTruncated = "truncated"
	userMemoryToolLogSaved     = "user memory saved"
	userMemoryToolLogListed    = "user memory listed"
	userMemoryToolLogForgot    = "user memory forgot"
	userMemoryToolLogForgotAll = "user memory forgot all personal notes"
	userMemoryToolLogFailed    = "user memory tool call failed"

	userMemorySchemaType   = "type"
	userMemorySchemaObject = "object"
	userMemorySchemaString = "string"
	userMemorySchemaProps  = "properties"
	userMemorySchemaReq    = "required"
	userMemorySchemaAddl   = "additionalProperties"
	userMemorySchemaDesc   = "description"
	userMemorySchemaEnum   = "enum"
	userMemoryArgText      = "text"
	userMemoryArgScope     = "scope"
	userMemoryArgNoteID    = "note_id"
	userMemoryJSONNull     = "null"
	userMemoryBracketOpen  = "["
	userMemoryBracketClose = "]"
	userMemoryParenOpen    = "("
	userMemoryParenClose   = ")"
	userMemorySingleSpace  = " "
)

var (
	userMemoryRememberSchema = userMemoryObjSchema(map[string]any{
		userMemoryArgText: map[string]any{userMemorySchemaType: userMemorySchemaString, userMemorySchemaDesc: userMemoryParamTextDesc},
	}, userMemoryArgText)
	userMemoryListPersonalSchema = userMemoryObjSchema(map[string]any{
		userMemoryArgScope: map[string]any{
			userMemorySchemaType: userMemorySchemaString,
			userMemorySchemaEnum: []string{lib.UserMemoryScopePersonal, lib.UserMemoryScopeShared},
			userMemorySchemaDesc: userMemoryParamScopeDesc,
		},
	})
	userMemoryListSharedSchema = userMemoryObjSchema(map[string]any{
		userMemoryArgScope: map[string]any{
			userMemorySchemaType: userMemorySchemaString,
			userMemorySchemaEnum: []string{lib.UserMemoryScopeShared},
			userMemorySchemaDesc: userMemoryParamSharedDesc,
		},
	})
	userMemoryForgetSchema = userMemoryObjSchema(map[string]any{
		userMemoryArgNoteID: map[string]any{userMemorySchemaType: userMemorySchemaString, userMemorySchemaDesc: userMemoryParamNoteIDDesc},
	}, userMemoryArgNoteID)
	userMemoryForgetAllSchema = userMemoryObjSchema(map[string]any{})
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
		ref.TriggerStream != "" || ref.TriggerOrigin != "" || ref.TriggerScript != "" {
		return nil
	}
	if turnHasWritePermit(ref.ChangeRequested) || ref.MemoryWritesBlocked || incarnationMemoryWritesBlocked(rec) {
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

func userMemoryObjSchema(props map[string]any, req ...string) json.RawMessage {
	if req == nil {
		req = []string{}
	}
	b, err := json.Marshal(map[string]any{
		userMemorySchemaType:  userMemorySchemaObject,
		userMemorySchemaProps: props,
		userMemorySchemaReq:   req,
		userMemorySchemaAddl:  false,
	})
	if err != nil {
		panic(err)
	}
	return b
}

func (p *userMemoryToolProvider) rememberTool(scope usermemory.Scope, taskID, correlationID string) sessionTool {
	return sessionTool{
		Decl: lib.SessionToolDecl{
			Name:        userMemoryToolRemember,
			Description: userMemoryDescRemember,
			Parameters:  userMemoryRememberSchema,
			ReadOnly:    false,
		},
		PermitCheck: userMemoryPermitCheckPersonalDM,
		Call: func(ctx context.Context, raw json.RawMessage) (string, error) {
			if !scope.Personal() {
				return "", errors.New(personalUnavailableText(scope))
			}
			var args struct {
				Text string `json:"text"`
			}
			if decodeStrictToolArgs(raw, &args) != nil {
				return "", errors.New(userMemoryErrBadArgs)
			}
			text := strings.TrimSpace(args.Text)
			if text == "" {
				return "", errors.New(userMemoryErrTextEmpty)
			}
			if len(text) > usermemory.DefaultMaxNoteBytes {
				return "", errors.New(userMemoryErrTextTooLong)
			}
			if _, err := p.g.userMemoryStore.Remember(ctx, scope, usermemory.NoteScopePersonal, text); err != nil {
				p.logStoreFail(taskID, correlationID, userMemoryToolRemember, usermemory.NoteScopePersonal, scope, err)
				return "", errors.New(userMemoryStoreErrText(err, scope))
			}
			p.g.log.Info(userMemoryToolLogSaved, lib.LogKeyTask, taskID, correlationAttr(correlationID),
				userMemoryToolLogScope, string(usermemory.NoteScopePersonal), userMemoryLogState, string(scope.State))
			return userMemoryMsgSaved, nil
		},
	}
}

func (p *userMemoryToolProvider) listTool(scope usermemory.Scope, taskID, correlationID string) sessionTool {
	desc, params := userMemoryDescListShared, userMemoryListSharedSchema
	if scope.Personal() {
		desc, params = userMemoryDescListPersonal, userMemoryListPersonalSchema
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
					return "", errors.New(userMemoryErrSharedUnavail)
				}
			default:
				return "", errors.New(userMemoryErrInvalidScope)
			}
			notes, err := p.g.userMemoryStore.ListScoped(ctx, scope, target)
			if err != nil {
				p.logStoreFail(taskID, correlationID, userMemoryToolList, target, scope, err)
				return "", errors.New(userMemoryStoreErrText(err, scope))
			}
			formatted, kept, truncated := formatUserMemoryList(scope, target, notes)
			p.g.log.Info(userMemoryToolLogListed, lib.LogKeyTask, taskID, correlationAttr(correlationID),
				userMemoryToolLogScope, string(target), userMemoryLogState, string(scope.State),
				userMemoryLogEntries, kept, userMemoryToolLogTruncated, truncated)
			return formatted, nil
		},
	}
}

func (p *userMemoryToolProvider) forgetTool(scope usermemory.Scope, taskID, correlationID string) sessionTool {
	return sessionTool{
		Decl: lib.SessionToolDecl{
			Name:        userMemoryToolForget,
			Description: userMemoryDescForget,
			Parameters:  userMemoryForgetSchema,
			ReadOnly:    false,
		},
		PermitCheck: userMemoryPermitCheckPersonalDM,
		Call: func(ctx context.Context, raw json.RawMessage) (string, error) {
			if !scope.Personal() {
				return "", errors.New(personalUnavailableText(scope))
			}
			var args struct {
				NoteID string `json:"note_id"`
			}
			if decodeStrictToolArgs(raw, &args) != nil {
				return "", errors.New(userMemoryErrBadArgs)
			}
			id := strings.TrimSpace(args.NoteID)
			if id == "" {
				return "", errors.New(userMemoryErrNoteIDEmpty)
			}
			if len(id) > userMemoryMaxForgetQueryBytes {
				return "", errors.New(userMemoryErrNoteIDTooLong)
			}
			removed, err := p.g.userMemoryStore.ForgetScoped(ctx, scope, usermemory.NoteScopePersonal, id)
			if err != nil {
				p.logStoreFail(taskID, correlationID, userMemoryToolForget, usermemory.NoteScopePersonal, scope, err)
				return "", errors.New(userMemoryStoreErrText(err, scope))
			}
			p.g.log.Info(userMemoryToolLogForgot, lib.LogKeyTask, taskID, correlationAttr(correlationID),
				userMemoryToolLogScope, string(usermemory.NoteScopePersonal), userMemoryLogState, string(scope.State),
				userMemoryToolLogRemoved, removed)
			if removed == 0 {
				return userMemoryMsgForgetNone, nil
			}
			return fmt.Sprintf(userMemoryMsgForgetFmt, removed), nil
		},
	}
}

func (p *userMemoryToolProvider) forgetAllTool(scope usermemory.Scope, taskID, correlationID string) sessionTool {
	return sessionTool{
		Decl: lib.SessionToolDecl{
			Name:        userMemoryToolForgetAll,
			Description: userMemoryDescForgetAll,
			Parameters:  userMemoryForgetAllSchema,
			ReadOnly:    false,
		},
		PermitCheck: userMemoryPermitCheckPersonalDM,
		Call: func(ctx context.Context, raw json.RawMessage) (string, error) {
			if !scope.Personal() {
				return "", errors.New(personalUnavailableText(scope))
			}
			var empty struct{}
			if decodeStrictToolArgs(raw, &empty) != nil {
				return "", errors.New(userMemoryErrForgetAllArgs)
			}
			if err := p.g.userMemoryStore.ForgetAll(ctx, scope); err != nil {
				p.logStoreFail(taskID, correlationID, userMemoryToolForgetAll, usermemory.NoteScopePersonal, scope, err)
				return "", errors.New(userMemoryStoreErrText(err, scope))
			}
			p.g.log.Info(userMemoryToolLogForgotAll, lib.LogKeyTask, taskID, correlationAttr(correlationID),
				userMemoryLogState, string(scope.State))
			return userMemoryMsgForgotAll, nil
		},
	}
}

func (p *userMemoryToolProvider) logStoreFail(taskID, correlationID, tool string, target usermemory.NoteScope, scope usermemory.Scope, err error) {
	p.g.log.Warn(userMemoryToolLogFailed, lib.LogKeyTask, taskID, correlationAttr(correlationID),
		userMemoryToolLogTool, tool, userMemoryToolLogScope, string(target), userMemoryLogState, string(scope.State),
		userMemoryLogReason, userMemoryErrorName(err))
}

func decodeStrictToolArgs(raw json.RawMessage, dst any) error {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte(userMemoryJSONNull)) {
		return nil
	}
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	dec.DisallowUnknownFields()
	if err := dec.Decode(dst); err != nil {
		return err
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return errors.New(userMemoryErrTrailing)
	}
	return nil
}

// sanitizeUserMemoryListID strips [ and ] BEFORE NeutralizeUserMemory so a
// bracket-split closing tag like "</[untrusted_user_memory]>" is exposed and
// neutralized rather than reassembling afterward; emitted [ and ] become ( ).
func sanitizeUserMemoryListID(id string) string {
	stripped := strings.ReplaceAll(strings.ReplaceAll(id, userMemoryBracketOpen, ""), userMemoryBracketClose, "")
	clean := strings.Join(strings.Fields(lib.NeutralizeUserMemory(stripped)), userMemorySingleSpace)
	clean = strings.ReplaceAll(strings.ReplaceAll(clean, userMemoryBracketOpen, userMemoryParenOpen), userMemoryBracketClose, userMemoryParenClose)
	if clean == "" {
		return userMemoryFallbackID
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
		lines := strings.Split(text, userMemoryListNewline)
		for i := 1; i < len(lines); i++ {
			lines[i] = userMemoryListIndent + lines[i]
		}
		entries = append(entries, userMemoryListEntryPrefix+sanitizeUserMemoryListID(n.ID)+userMemoryListEntryMid+strings.Join(lines, userMemoryListNewline))
		totalText += len(text)
	}
	if len(entries) == 0 {
		if target == usermemory.NoteScopeShared {
			return userMemoryMsgNoneShared, 0, false
		}
		return userMemoryMsgNonePersonal, 0, false
	}
	render := func(items []string, trunc bool) string {
		var sb strings.Builder
		fmt.Fprintf(&sb, userMemoryListOpenFmt, string(target))
		for _, item := range items {
			sb.WriteString(item)
			sb.WriteString(userMemoryListNewline)
		}
		sb.WriteString(userMemoryListClose)
		if trunc {
			fmt.Fprintf(&sb, userMemoryListTruncFmt, len(items))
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
		return userMemoryErrPersonalGroup
	}
	return userMemoryErrPersonalUnattr
}

func userMemoryStoreErrText(err error, scope usermemory.Scope) string {
	switch {
	case errors.Is(err, usermemory.ErrPersonalUnavailable):
		return personalUnavailableText(scope)
	case errors.Is(err, usermemory.ErrSharedUnavailable):
		return userMemoryErrSharedUnavail
	case errors.Is(err, usermemory.ErrInvalidScope):
		return userMemoryErrInvalidScope
	case errors.Is(err, usermemory.ErrEmptyNote):
		return userMemoryErrTextEmpty
	case errors.Is(err, usermemory.ErrEmptyQuery):
		return userMemoryErrNoteIDEmpty
	case errors.Is(err, usermemory.ErrNoteTooLarge):
		return userMemoryErrTextTooLong
	case errors.Is(err, usermemory.ErrNoteLimitReached):
		return userMemoryErrLimitReached
	case errors.Is(err, usermemory.ErrRecordTooLarge):
		return userMemoryErrRecordTooLarge
	default:
		return userMemoryErrStoreFailed
	}
}
