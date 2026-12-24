// Package auditexport exports NATS JetStream TASKS messages as structured
// JSONL audit records to close the stream's 72-hour retention window
// (docs/designs/spec-mode-switch.md and docs/designs/spec-nats-deployment.md).
//
// Each record captures immutable bus metadata (timestamp, stream sequence,
// subject, task/conversation/correlation IDs, addressee/profile, pseudonymized
// requester/actor metadata, event kind/state, and payload byte size + SHA-256)
// without ever emitting raw prompts, model outputs, tool bodies, raw audience
// conversation strings (which can embed Google emails or Entra OIDs), or
// secrets.
package auditexport

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

const (
	// EventType is the structured audit event_type stamped on every record so
	// Cloud Logging and SIEM filters match TASKS records without regexes.
	EventType = "a2a.tasks.audit"

	// SeverityInfo matches Cloud Logging's INFO level and the platform audit
	// schema in agents/chat/defaults/plugins/common/audit_schema.py.
	SeverityInfo = "INFO"

	// DefaultStream is the JetStream stream holding task traffic.
	DefaultStream = lib.TasksStream

	// DefaultFilterSubject selects every task subject on DefaultStream.
	DefaultFilterSubject = "a2a.tasks.>"

	// DefaultDurable is the reserved durable consumer name from
	// docs/designs/spec-nats-deployment.md ("Observability and audit") and
	// k8s-operator's a2aTasksAuditDurableHeadroom budget.
	DefaultDurable = "audit"

	// kindInvalid marks a wire message that failed envelope parsing. The
	// record still captures sequence, subject, size, and SHA-256 so malformed
	// traffic cannot create a blind spot in the audit trail.
	kindInvalid = "invalid"

	// Bounded parse_error codes emitted instead of raw ParseEnvelope error
	// strings so untrusted wire values (such as PII in malformed protocol or
	// taskId fields) can never leak through error formatting.
	parseErrEmptyPayload  = "empty_payload"
	parseErrInvalidJSON   = "invalid_json"
	parseErrProtocolError = "protocol_error"
	parseErrUnknown       = "parse_error"

	// Bounded agreement_error codes emitted instead of raw AgreementError text.
	agreementErrAdvisory  = "agreement_advisory"
	agreementErrViolation = "agreement_violation"

	// Bounded authority_error codes emitted when the authority block or one of
	// its sub-blocks fails to decode.
	authorityErrInvalidObject      = "invalid_authority"
	authorityErrInvalidRequester   = "invalid_requester"
	authorityErrInvalidAudience    = "invalid_audience"
	authorityErrInvalidVia         = "invalid_via"
	authorityErrInvalidTrigger     = "invalid_trigger"
	authorityErrInvalidGrants      = "invalid_grants"
	authorityErrInvalidChildScript = "invalid_child_script"
	authorityErrInvalidDepth       = "invalid_depth"
	authorityErrSeparator          = ","

	// Authority JSON object field names decoded independently so one malformed
	// sub-block never drops sibling attribution fields.
	authFieldRequester   = "requester"
	authFieldAudience    = "audience"
	authFieldVia         = "via"
	authFieldTrigger     = "trigger"
	authFieldGrants      = "grants"
	authFieldChildScript = "childScript"
	authFieldDepth       = "depth"

	// maxFieldBytes caps every extracted metadata string so a hostile
	// publisher cannot bloat a single JSONL audit line.
	maxFieldBytes = 256

	// maxProfileChainEntries bounds the delegation chain entries copied from
	// authority.via.profileChain.
	maxProfileChainEntries = 16

	// subjectSep and profileSupervisorPrefix identify the six-token profile
	// supervisor subject a2a.tasks.p.<profile>.<taskId>.supervisor so Profile
	// is populated even when from.profile is omitted.
	subjectSep              = "."
	profileSupervisorPrefix = "a2a.tasks." + lib.TaskProfileSupervisorToken + subjectSep
	profileSupervisorTokens = 6

	// textPartKind matches lib.Part.Kind for text parts in status messages.
	textPartKind = "text"

	// asciiSpace and asciiDEL bound printable ASCII characters when stripping
	// control bytes from extracted metadata fields.
	asciiSpace = 0x20
	asciiDEL   = 0x7f

	// artifactTaskPrefix, taskIDPrefix, taskIDMaskPrefixFmt, and boundary
	// bytes identify canonical A2A task IDs (`task-<hex>`, `root.task-<hex>`,
	// `artifact-task-<hex>`) so sanitizeTaskField can mask `task-` to a
	// collision-free, non-`sk-` prefix during a single whole-string scrub pass.
	artifactTaskPrefix  = "artifact-"
	taskIDPrefix        = "task-"
	taskIDMaskPrefixFmt = "tid%d-"
	taskIDBoundaryDash  = '-'
	taskIDBoundaryDot   = '.'
)

var (
	jsonNullLiteral  = []byte("null")
	taskHexIDPattern = regexp.MustCompile(`task-[0-9a-f]{16,64}`)
)

// Actor captures the pseudonymized requester identity from an envelope's
// authority block when present. On a2a.tasks.*.*.in the gateway is the sole
// writer; on other subject classes the fields are still recorded alongside
// subject_class so auditors know the publisher boundary.
type Actor struct {
	Principal  string `json:"principal,omitempty"`
	Backend    string `json:"backend,omitempty"`
	Subject    string `json:"subject,omitempty"`
	VerifiedBy string `json:"verified_by,omitempty"`
}

// AudienceSummary captures non-content room metadata from authority.audience.
// The raw backend conversation identifier (which for A2A doors embeds raw
// Google emails or Entra OIDs) is never emitted verbatim; ConversationSHA256
// carries its SHA-256 hex digest for correlation without PII exposure.
type AudienceSummary struct {
	ConversationSHA256 string `json:"conversation_sha256,omitempty"`
	Kind               string `json:"kind,omitempty"`
	RosterCount        int    `json:"roster_count,omitempty"`
	RosterComplete     *bool  `json:"roster_complete,omitempty"`
}

// ViaSummary captures delegation provenance from authority.via.
type ViaSummary struct {
	TaskID       string   `json:"task_id,omitempty"`
	Session      string   `json:"session,omitempty"`
	ProfileChain []string `json:"profile_chain,omitempty"`
	Scope        string   `json:"scope,omitempty"`
}

// TriggerSummary captures unattended trigger metadata from authority.trigger.
type TriggerSummary struct {
	Name   string `json:"name,omitempty"`
	Origin string `json:"origin,omitempty"`
	Stream string `json:"stream,omitempty"`
	Script string `json:"script,omitempty"`
}

// CapabilitySummary captures the opaque capability reference pointer from
// authority.grants.capability without dereferencing or resolving it.
type CapabilitySummary struct {
	Ref      string `json:"ref,omitempty"`
	Revision uint64 `json:"revision,omitempty"`
}

// Record is one immutable JSONL audit record for a single message on TASKS.
// Raw prompt text, model outputs, tool bodies, thinking artifacts, raw
// audience conversation strings, and free-text status details are deliberately
// omitted; payload_bytes and payload_sha256 provide tamper-evident linkage
// back to the bus message.
type Record struct {
	EventType       string             `json:"event_type"`
	Severity        string             `json:"severity"`
	Timestamp       time.Time          `json:"timestamp"`
	ExportedAt      time.Time          `json:"exported_at"`
	EnvelopeTS      *time.Time         `json:"envelope_ts,omitempty"`
	Stream          string             `json:"stream"`
	Sequence        uint64             `json:"sequence"`
	Delivered       uint64             `json:"delivered,omitempty"`
	Subject         string             `json:"subject"`
	SubjectClass    string             `json:"subject_class,omitempty"`
	Protocol        string             `json:"protocol,omitempty"`
	EnvelopeID      string             `json:"envelope_id,omitempty"`
	CorrelationID   string             `json:"correlation_id,omitempty"`
	Traceparent     string             `json:"traceparent,omitempty"`
	TaskID          string             `json:"task_id,omitempty"`
	ConversationID  string             `json:"conversation_id,omitempty"`
	Addressee       string             `json:"addressee,omitempty"`
	Profile         string             `json:"profile,omitempty"`
	FromSession     string             `json:"from_session,omitempty"`
	FromAgentType   string             `json:"from_agent_type,omitempty"`
	ToSession       string             `json:"to_session,omitempty"`
	Requester       *Actor             `json:"requester,omitempty"`
	Audience        *AudienceSummary   `json:"audience,omitempty"`
	Via             *ViaSummary        `json:"via,omitempty"`
	Trigger         *TriggerSummary    `json:"trigger,omitempty"`
	Capability      *CapabilitySummary `json:"capability,omitempty"`
	ChildScript     string             `json:"child_script,omitempty"`
	DelegationDepth int                `json:"delegation_depth,omitempty"`
	Kind            string             `json:"kind"`
	State           string             `json:"state,omitempty"`
	Final           *bool              `json:"final,omitempty"`
	Reason          string             `json:"reason,omitempty"`
	MessageRole     string             `json:"message_role,omitempty"`
	ArtifactName    string             `json:"artifact_name,omitempty"`
	ArtifactID      string             `json:"artifact_id,omitempty"`
	PartCount       int                `json:"part_count,omitempty"`
	PayloadBytes    int                `json:"payload_bytes"`
	PayloadSHA256   string             `json:"payload_sha256"`
	WireBytes       int                `json:"wire_bytes"`
	WireSHA256      string             `json:"wire_sha256"`
	ParseError      string             `json:"parse_error,omitempty"`
	AuthorityError  string             `json:"authority_error,omitempty"`
	AgreementError  string             `json:"agreement_error,omitempty"`
}

type wireActor struct {
	Principal  string `json:"principal"`
	Backend    string `json:"backend"`
	Subject    string `json:"subject"`
	VerifiedBy string `json:"verifiedBy"`
}

type wireAudience struct {
	Conversation   string   `json:"conversation"`
	Kind           string   `json:"kind"`
	Roster         []string `json:"roster"`
	RosterComplete *bool    `json:"rosterComplete"`
}

type wireVia struct {
	TaskID       string   `json:"taskId"`
	Session      string   `json:"session"`
	ProfileChain []string `json:"profileChain"`
	Scope        string   `json:"scope"`
}

type wireTrigger struct {
	Name   string `json:"name"`
	Origin string `json:"origin"`
	Stream string `json:"stream"`
	Script string `json:"script"`
}

type wireGrants struct {
	Capability *wireCapabilityRef `json:"capability"`
}

type wireCapabilityRef struct {
	RefID    string `json:"key"`
	Revision uint64 `json:"revision"`
}

// BuildRecord constructs a structured audit Record from a raw JetStream
// message without exposing raw prompt, output, tool, PII, or credential
// content.
func BuildRecord(stream, subject string, seq uint64, storedAt time.Time, delivered uint64, raw []byte, exportedAt time.Time) Record {
	now := exportedAt.UTC()
	if now.IsZero() {
		now = time.Now().UTC()
	}
	ts := storedAt.UTC()
	if ts.IsZero() {
		ts = now
	}
	wireDigest := sha256Hex(raw)
	rec := Record{
		EventType:  EventType,
		Severity:   SeverityInfo,
		Timestamp:  ts,
		ExportedAt: now,
		Stream:     sanitizeField(stream, maxFieldBytes),
		Sequence:   seq,
		Delivered:  delivered,
		Subject:    sanitizeTaskField(subject, maxFieldBytes),
		WireBytes:  len(raw),
		WireSHA256: wireDigest,
	}

	if addressee, taskID, class, ok := lib.ParseTaskSubject(subject); ok {
		rec.Addressee = sanitizeField(addressee, maxFieldBytes)
		rec.TaskID = sanitizeTaskField(taskID, maxFieldBytes)
		rec.SubjectClass = class
		if isProfileSupervisorSubject(subject, class) {
			rec.Profile = rec.Addressee
		}
	}

	env, err := lib.ParseEnvelope(raw)
	if err != nil {
		rec.Kind = kindInvalid
		rec.PayloadBytes = len(raw)
		rec.PayloadSHA256 = wireDigest
		rec.ParseError = classifyParseError(raw, err)
		return rec
	}

	rec.Protocol = sanitizeField(env.Protocol, maxFieldBytes)
	rec.EnvelopeID = sanitizeField(env.EnvelopeID, maxFieldBytes)
	rec.CorrelationID = sanitizeField(env.CorrelationID, maxFieldBytes)
	rec.Traceparent = sanitizeField(env.Traceparent, maxFieldBytes)
	rec.ConversationID = sanitizeField(env.ContextID, maxFieldBytes)
	if rec.TaskID == "" && env.TaskID != "" {
		rec.TaskID = sanitizeTaskField(env.TaskID, maxFieldBytes)
	}
	if !env.TS.IsZero() {
		ets := env.TS.UTC()
		rec.EnvelopeTS = &ets
	}
	rec.FromSession = sanitizeField(env.From.Session, maxFieldBytes)
	rec.FromAgentType = sanitizeField(env.From.AgentType, maxFieldBytes)
	if env.From.Profile != "" {
		rec.Profile = sanitizeField(env.From.Profile, maxFieldBytes)
	}
	if env.To != nil {
		rec.ToSession = sanitizeField(env.To.Session, maxFieldBytes)
	}
	rec.Kind = sanitizeField(string(env.Kind), maxFieldBytes)
	rec.PayloadBytes = len(env.Payload)
	rec.PayloadSHA256 = sha256Hex(env.Payload)

	if err := lib.CheckSubjectAgreement(subject, env, lib.AgreementPolicy{}); err != nil {
		if lib.IsAdvisoryDisagreement(err) {
			rec.AgreementError = agreementErrAdvisory
		} else {
			rec.AgreementError = agreementErrViolation
		}
	}

	populateAuthority(&rec, env.Authority)
	populatePayloadSummary(&rec, env.Kind, env.Payload)
	return rec
}

// classifyParseError maps ParseEnvelope failures to a closed set of bounded
// error codes so untrusted wire values interpolated in error strings never
// enter the audit log.
func classifyParseError(raw []byte, err error) string {
	if len(bytes.TrimSpace(raw)) == 0 {
		return parseErrEmptyPayload
	}
	if !json.Valid(raw) {
		return parseErrInvalidJSON
	}
	var obj map[string]json.RawMessage
	if json.Unmarshal(raw, &obj) != nil {
		return parseErrInvalidJSON
	}
	var protoErr *lib.ProtocolError
	if errors.As(err, &protoErr) {
		return parseErrProtocolError
	}
	return parseErrUnknown
}

func isProfileSupervisorSubject(subject, class string) bool {
	if class != lib.TaskClassSupervisor || !strings.HasPrefix(subject, profileSupervisorPrefix) {
		return false
	}
	return strings.Count(subject, subjectSep)+1 == profileSupervisorTokens
}

func isRawJSONNull(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	return len(trimmed) == 0 || bytes.Equal(trimmed, jsonNullLiteral)
}

// populateAuthority decodes each known sub-block of Envelope.Authority
// independently so one malformed sub-block never drops sibling attribution
// fields. Malformed sub-blocks are reported via bounded codes in
// Record.AuthorityError.
func populateAuthority(rec *Record, raw json.RawMessage) {
	if isRawJSONNull(raw) {
		return
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		rec.AuthorityError = authorityErrInvalidObject
		return
	}

	var authErrs []string

	if sub, ok := fields[authFieldRequester]; ok && !isRawJSONNull(sub) {
		var req wireActor
		if err := json.Unmarshal(sub, &req); err != nil {
			authErrs = append(authErrs, authorityErrInvalidRequester)
		} else {
			actor := &Actor{
				Principal:  sanitizeField(req.Principal, maxFieldBytes),
				Backend:    sanitizeField(req.Backend, maxFieldBytes),
				Subject:    sanitizeField(req.Subject, maxFieldBytes),
				VerifiedBy: sanitizeField(req.VerifiedBy, maxFieldBytes),
			}
			if *actor != (Actor{}) {
				rec.Requester = actor
			}
		}
	}

	if sub, ok := fields[authFieldAudience]; ok && !isRawJSONNull(sub) {
		var audWire wireAudience
		if err := json.Unmarshal(sub, &audWire); err != nil {
			authErrs = append(authErrs, authorityErrInvalidAudience)
		} else {
			aud := &AudienceSummary{
				Kind:           sanitizeField(audWire.Kind, maxFieldBytes),
				RosterCount:    len(audWire.Roster),
				RosterComplete: audWire.RosterComplete,
			}
			if conv := strings.TrimSpace(audWire.Conversation); conv != "" {
				aud.ConversationSHA256 = sha256Hex([]byte(conv))
			}
			if aud.ConversationSHA256 != "" || aud.Kind != "" || aud.RosterCount > 0 || aud.RosterComplete != nil {
				rec.Audience = aud
			}
		}
	}

	if sub, ok := fields[authFieldVia]; ok && !isRawJSONNull(sub) {
		var viaWire wireVia
		if err := json.Unmarshal(sub, &viaWire); err != nil {
			authErrs = append(authErrs, authorityErrInvalidVia)
		} else {
			via := &ViaSummary{
				TaskID:  sanitizeTaskField(viaWire.TaskID, maxFieldBytes),
				Session: sanitizeField(viaWire.Session, maxFieldBytes),
				Scope:   sanitizeField(viaWire.Scope, maxFieldBytes),
			}
			for i, entry := range viaWire.ProfileChain {
				if i >= maxProfileChainEntries {
					break
				}
				if cleaned := sanitizeField(entry, maxFieldBytes); cleaned != "" {
					via.ProfileChain = append(via.ProfileChain, cleaned)
				}
			}
			if via.TaskID != "" || via.Session != "" || via.Scope != "" || len(via.ProfileChain) > 0 {
				rec.Via = via
			}
		}
	}

	if sub, ok := fields[authFieldTrigger]; ok && !isRawJSONNull(sub) {
		var trigWire wireTrigger
		if err := json.Unmarshal(sub, &trigWire); err != nil {
			authErrs = append(authErrs, authorityErrInvalidTrigger)
		} else {
			trig := &TriggerSummary{
				Name:   sanitizeField(trigWire.Name, maxFieldBytes),
				Origin: sanitizeField(trigWire.Origin, maxFieldBytes),
				Stream: sanitizeField(trigWire.Stream, maxFieldBytes),
				Script: sanitizeField(trigWire.Script, maxFieldBytes),
			}
			if *trig != (TriggerSummary{}) {
				rec.Trigger = trig
			}
		}
	}

	if sub, ok := fields[authFieldGrants]; ok && !isRawJSONNull(sub) {
		var grantsWire wireGrants
		if err := json.Unmarshal(sub, &grantsWire); err != nil {
			authErrs = append(authErrs, authorityErrInvalidGrants)
		} else if grantsWire.Capability != nil {
			capSummary := &CapabilitySummary{
				Ref:      sanitizeTaskField(grantsWire.Capability.RefID, maxFieldBytes),
				Revision: grantsWire.Capability.Revision,
			}
			if capSummary.Ref != "" || capSummary.Revision > 0 {
				rec.Capability = capSummary
			}
		}
	}

	if sub, ok := fields[authFieldChildScript]; ok && !isRawJSONNull(sub) {
		var cs string
		if err := json.Unmarshal(sub, &cs); err != nil {
			authErrs = append(authErrs, authorityErrInvalidChildScript)
		} else if cs != "" {
			rec.ChildScript = sanitizeField(cs, maxFieldBytes)
		}
	}

	if sub, ok := fields[authFieldDepth]; ok && !isRawJSONNull(sub) {
		var depth int
		if err := json.Unmarshal(sub, &depth); err != nil {
			authErrs = append(authErrs, authorityErrInvalidDepth)
		} else if depth > 0 {
			rec.DelegationDepth = depth
		}
	}

	if len(authErrs) > 0 {
		rec.AuthorityError = strings.Join(authErrs, authorityErrSeparator)
	}
}

func populatePayloadSummary(rec *Record, kind lib.Kind, payload json.RawMessage) {
	switch kind {
	case lib.KindMessage:
		var msg lib.Message
		if err := json.Unmarshal(payload, &msg); err != nil {
			return
		}
		rec.MessageRole = sanitizeField(msg.Role, maxFieldBytes)
		rec.PartCount = len(msg.Parts)
	case lib.KindStatusUpdate:
		var upd lib.StatusUpdate
		if err := json.Unmarshal(payload, &upd); err != nil {
			return
		}
		rec.State = sanitizeField(string(upd.Status.State), maxFieldBytes)
		finalFlag := upd.Final
		rec.Final = &finalFlag
		if upd.Status.Message != nil {
			rec.Reason = extractReasonToken(upd.Status.Message)
		}
	case lib.KindArtifactUpdate:
		var art lib.ArtifactUpdate
		if err := json.Unmarshal(payload, &art); err != nil {
			return
		}
		rec.ArtifactName = sanitizeField(art.Artifact.Name, maxFieldBytes)
		rec.ArtifactID = sanitizeTaskField(art.Artifact.ArtifactID, maxFieldBytes)
		rec.PartCount = len(art.Artifact.Parts)
	}
}

// extractReasonToken reads the bounded executor reason token from the status
// message's first non-empty text part using the shared lib.ReasonToken parser,
// then scrubs credential-shaped tokens via sanitizeField so a compromised
// executor cannot exfiltrate a secret through a legal [A-Za-z0-9._-] reason
// token.
func extractReasonToken(msg *lib.Message) string {
	for _, part := range msg.Parts {
		if part.Kind != textPartKind || part.Text == "" {
			continue
		}
		tok := lib.ReasonToken(part.Text)
		if tok == "" {
			return ""
		}
		return sanitizeField(tok, maxFieldBytes)
	}
	return ""
}

// sanitizeTaskField applies sanitizeField while preserving canonical
// lowercase-hex A2A task IDs (`task-[0-9a-f]{16,64}`) in task-ID-bearing
// fields (`subject`, `task_id`, `via.task_id`, `artifact_id`,
// `capability.ref` / `grants.capability.key`). Because `task-` ends in `sk-`,
// passing a 16+ hex-char task ID straight to answerscrub.ScrubInline trips the
// glued OpenAI `sk-...` pattern and turns every real task ID into
// `ta[redacted]`.
//
// To avoid splitting multi-part credentials across a `.task-<hex>` token
// (URL passwords, `Bearer` tokens, 3-segment JWTs), each qualifying match's
// `task-` prefix is swapped to a collision-free `tid<n>-` prefix of the same
// `[0-9a-z-]` character class, `answerscrub.ScrubInline` runs ONCE over the
// whole string, and only placeholder prefixes that survive scrubbing intact
// are restored back to `task-`.
func sanitizeTaskField(s string, maxBytes int) string {
	cleaned := stripControlAndTrim(s)
	if cleaned == "" {
		return ""
	}
	matches := taskHexIDPattern.FindAllStringIndex(cleaned, -1)
	if len(matches) == 0 {
		return truncateUTF8(answerscrub.ScrubInline(cleaned), maxBytes)
	}
	maskPrefix := unusedTaskMaskPrefix(cleaned)
	var masked strings.Builder
	masked.Grow(len(cleaned) + len(matches))
	pos := 0
	replaced := false
	for _, m := range matches {
		start, end := m[0], m[1]
		if !isCanonicalTaskIDBoundary(cleaned, start, end) {
			continue
		}
		masked.WriteString(cleaned[pos:start])
		masked.WriteString(maskPrefix)
		masked.WriteString(cleaned[start+len(taskIDPrefix) : end])
		pos = end
		replaced = true
	}
	if !replaced {
		return truncateUTF8(answerscrub.ScrubInline(cleaned), maxBytes)
	}
	masked.WriteString(cleaned[pos:])
	scrubbed := answerscrub.ScrubInline(masked.String())
	restored := strings.ReplaceAll(scrubbed, maskPrefix, taskIDPrefix)
	return truncateUTF8(restored, maxBytes)
}

func unusedTaskMaskPrefix(s string) string {
	for n := 0; ; n++ {
		candidate := fmt.Sprintf(taskIDMaskPrefixFmt, n)
		if !strings.Contains(s, candidate) {
			return candidate
		}
	}
}

func isCanonicalTaskIDBoundary(s string, start, end int) bool {
	leadOK := start == 0 || s[start-1] == taskIDBoundaryDot || s[:start] == artifactTaskPrefix
	if !leadOK {
		return false
	}
	return end == len(s) || s[end] == taskIDBoundaryDot || s[end] == taskIDBoundaryDash
}

func stripControlAndTrim(s string) string {
	if s == "" {
		return ""
	}
	cleaned := strings.Map(func(r rune) rune {
		if r < asciiSpace || r == asciiDEL {
			return rune(asciiSpace)
		}
		return r
	}, s)
	return strings.TrimSpace(cleaned)
}

// sanitizeField strips ASCII control characters, scrubs credential-shaped
// substrings via answerscrub.ScrubInline, and truncates on a UTF-8 rune
// boundary to at most maxBytes.
func sanitizeField(s string, maxBytes int) string {
	cleaned := stripControlAndTrim(s)
	if cleaned == "" {
		return ""
	}
	cleaned = answerscrub.ScrubInline(cleaned)
	return truncateUTF8(cleaned, maxBytes)
}

func truncateUTF8(s string, maxBytes int) string {
	if len(s) <= maxBytes {
		return s
	}
	n := maxBytes
	for n > 0 && !utf8.RuneStart(s[n]) {
		n--
	}
	return s[:n]
}

func sha256Hex(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}
