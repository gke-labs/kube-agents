package auditexport

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

func mustMarshal(t *testing.T, v any) []byte {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("json.Marshal: %v", err)
	}
	return b
}

func sha256String(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

func TestBuildRecordMessageWithAuthority(t *testing.T) {
	t.Parallel()

	promptText := "please restart deployment payments-api with private details"
	rawAudienceConv := "spaces/AAA/threads/BBB"
	payload := mustMarshal(t, lib.Message{
		Role:      "user",
		MessageID: "msg-1",
		TaskID:    "task-77c0",
		ContextID: "ctx-51ee",
		Parts:     []lib.Part{{Kind: "text", Text: promptText}},
	})
	authority := json.RawMessage(`{
		"requester": {
			"principal": "hmac:0123456789abcdef0123456789abcdef",
			"backend": "gchat",
			"subject": "hmac:fedcba9876543210fedcba9876543210",
			"verifiedBy": "workspace-email"
		},
		"audience": {
			"conversation": "` + rawAudienceConv + `",
			"kind": "group",
			"roster": ["hmac:aaaa1111bbbb2222cccc3333dddd4444", "hmac:eeee5555ffff66660000111122223333"],
			"rosterComplete": true
		},
		"via": {
			"taskId": "task-parent",
			"session": "chat-otter-1a2b",
			"profileChain": ["platform", "cluster"],
			"scope": "cluster/prod-us-central1"
		},
		"trigger": {
			"name": "schedule/compliance-audit",
			"origin": "builtin",
			"stream": "compliance-audit",
			"script": "collect"
		},
		"childScript": "collect",
		"depth": 2,
		"grants": {
			"capability": {"key": "root.task-77c0", "revision": 412}
		}
	}`)
	env, err := lib.NewMessageEnvelope(
		lib.Party{Session: "chatops", AgentType: "gateway"},
		"task-77c0",
		"ctx-51ee",
		"corr-2b91",
		payload,
		lib.WithTo(lib.Party{Session: "platform"}),
		lib.WithTraceparent("00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"),
		lib.WithAuthority(authority),
	)
	if err != nil {
		t.Fatalf("NewMessageEnvelope: %v", err)
	}
	raw := mustMarshal(t, env)
	storedAt := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	exportedAt := time.Date(2026, 12, 23, 18, 0, 1, 0, time.UTC)

	rec := BuildRecord(DefaultStream, lib.TaskInSubject("platform", "task-77c0"), 42, storedAt, 1, raw, exportedAt)
	encoded := mustMarshal(t, rec)

	if strings.Contains(string(encoded), promptText) {
		t.Fatalf("audit record leaked raw prompt text: %s", encoded)
	}
	if strings.Contains(string(encoded), rawAudienceConv) {
		t.Fatalf("audit record leaked raw audience conversation string: %s", encoded)
	}
	if strings.Contains(string(encoded), "hmac:aaaa1111bbbb2222cccc3333dddd4444") {
		t.Fatalf("audit record dumped raw roster entries instead of count: %s", encoded)
	}
	if rec.EventType != EventType || rec.Severity != SeverityInfo {
		t.Fatalf("event envelope = (%q, %q), want (%q, %q)", rec.EventType, rec.Severity, EventType, SeverityInfo)
	}
	if !rec.Timestamp.Equal(storedAt) || !rec.ExportedAt.Equal(exportedAt) {
		t.Fatalf("timestamps = (%v, %v), want (%v, %v)", rec.Timestamp, rec.ExportedAt, storedAt, exportedAt)
	}
	if rec.Sequence != 42 || rec.Delivered != 1 {
		t.Fatalf("sequence/delivered = (%d, %d), want (42, 1)", rec.Sequence, rec.Delivered)
	}
	if rec.SubjectClass != lib.TaskClassIn || rec.Addressee != "platform" || rec.TaskID != "task-77c0" {
		t.Fatalf("subject parse = (%q, %q, %q)", rec.SubjectClass, rec.Addressee, rec.TaskID)
	}
	if rec.ConversationID != "ctx-51ee" || rec.CorrelationID != "corr-2b91" || rec.EnvelopeID != env.EnvelopeID {
		t.Fatalf("ids = (conv=%q corr=%q env=%q)", rec.ConversationID, rec.CorrelationID, rec.EnvelopeID)
	}
	if rec.Traceparent != "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01" {
		t.Fatalf("traceparent = %q", rec.Traceparent)
	}
	if rec.FromSession != "chatops" || rec.FromAgentType != "gateway" || rec.ToSession != "platform" {
		t.Fatalf("parties = (from=%q/%q to=%q)", rec.FromSession, rec.FromAgentType, rec.ToSession)
	}
	if rec.Requester == nil || rec.Requester.Principal != "hmac:0123456789abcdef0123456789abcdef" ||
		rec.Requester.Backend != "gchat" || rec.Requester.Subject != "hmac:fedcba9876543210fedcba9876543210" ||
		rec.Requester.VerifiedBy != "workspace-email" {
		t.Fatalf("requester = %+v", rec.Requester)
	}
	if rec.Audience == nil || rec.Audience.ConversationSHA256 != sha256String([]byte(rawAudienceConv)) || rec.Audience.Kind != "group" ||
		rec.Audience.RosterCount != 2 || rec.Audience.RosterComplete == nil || !*rec.Audience.RosterComplete {
		t.Fatalf("audience = %+v", rec.Audience)
	}
	if rec.Via == nil || rec.Via.TaskID != "task-parent" || rec.Via.Session != "chat-otter-1a2b" ||
		len(rec.Via.ProfileChain) != 2 || rec.Via.Scope != "cluster/prod-us-central1" {
		t.Fatalf("via = %+v", rec.Via)
	}
	if rec.Trigger == nil || rec.Trigger.Name != "schedule/compliance-audit" || rec.Trigger.Origin != "builtin" ||
		rec.Trigger.Stream != "compliance-audit" || rec.Trigger.Script != "collect" {
		t.Fatalf("trigger = %+v", rec.Trigger)
	}
	if rec.Capability == nil || rec.Capability.Ref != "root.task-77c0" || rec.Capability.Revision != 412 {
		t.Fatalf("capability = %+v", rec.Capability)
	}
	if rec.ChildScript != "collect" || rec.DelegationDepth != 2 {
		t.Fatalf("childScript/depth = (%q, %d)", rec.ChildScript, rec.DelegationDepth)
	}
	if rec.Kind != string(lib.KindMessage) || rec.MessageRole != "user" || rec.PartCount != 1 {
		t.Fatalf("message summary = (kind=%q role=%q parts=%d)", rec.Kind, rec.MessageRole, rec.PartCount)
	}
	if rec.PayloadBytes != len(env.Payload) || rec.PayloadSHA256 != sha256String(env.Payload) {
		t.Fatalf("payload digest = (%d, %q), want (%d, %q)", rec.PayloadBytes, rec.PayloadSHA256, len(env.Payload), sha256String(env.Payload))
	}
	if rec.WireBytes != len(raw) || rec.WireSHA256 != sha256String(raw) {
		t.Fatalf("wire digest = (%d, %q), want (%d, %q)", rec.WireBytes, rec.WireSHA256, len(raw), sha256String(raw))
	}
	if rec.ParseError != "" || rec.AuthorityError != "" || rec.AgreementError != "" {
		t.Fatalf("unexpected errors: parse=%q authority=%q agreement=%q", rec.ParseError, rec.AuthorityError, rec.AgreementError)
	}
}

func TestBuildRecordHashesAudienceConversationWithoutLeakingEmailOrEntraOID(t *testing.T) {
	t.Parallel()

	cases := []struct {
		name         string
		rawConv      string
		forbiddenSub []string
	}{
		{
			name:         "Google A2A door conversation with email",
			rawConv:      "a2a::google:alice@example.com:ctx-google-door-99",
			forbiddenSub: []string{"alice@example.com", "ctx-google-door-99", "a2a::google:"},
		},
		{
			name:         "Entra A2A door conversation with object id",
			rawConv:      "a2a::entra:11111111-2222-3333-4444-555555555555:ctx-entra-door-77",
			forbiddenSub: []string{"11111111-2222-3333-4444-555555555555", "ctx-entra-door-77", "a2a::entra:"},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			payload := mustMarshal(t, lib.Message{
				Role:      "user",
				MessageID: "msg-pii",
				TaskID:    "task-pii",
				ContextID: "ctx-envelope-opaque",
				Parts:     []lib.Part{{Kind: "text", Text: "check cluster"}},
			})
			authority := json.RawMessage(`{
				"requester": {"principal": "hmac:0123456789abcdef0123456789abcdef", "backend": "a2a", "subject": "hmac:fedcba9876543210fedcba9876543210", "verifiedBy": "google-oauth"},
				"audience": {"conversation": "` + tc.rawConv + `", "kind": "dm", "roster": ["hmac:0123456789abcdef0123456789abcdef"], "rosterComplete": true}
			}`)
			env, err := lib.NewMessageEnvelope(
				lib.Party{Session: "chatops"},
				"task-pii",
				"ctx-envelope-opaque",
				"corr-pii",
				payload,
				lib.WithAuthority(authority),
			)
			if err != nil {
				t.Fatalf("NewMessageEnvelope: %v", err)
			}
			rec := BuildRecord(DefaultStream, lib.TaskInSubject("platform", "task-pii"), 1, time.Now().UTC(), 1, mustMarshal(t, env), time.Now().UTC())
			out := string(mustMarshal(t, rec))

			if rec.Audience == nil || rec.Audience.ConversationSHA256 != sha256String([]byte(tc.rawConv)) {
				t.Fatalf("audience = %+v, want conversation_sha256=%q", rec.Audience, sha256String([]byte(tc.rawConv)))
			}
			for _, bad := range tc.forbiddenSub {
				if strings.Contains(out, bad) {
					t.Errorf("audit JSONL leaked %q from authority.audience.conversation: %s", bad, out)
				}
			}
		})
	}
}

func TestBuildRecordAuthorityPartialDecodePreservesValidSubBlocks(t *testing.T) {
	t.Parallel()

	payload := mustMarshal(t, lib.Message{
		Role:      "user",
		MessageID: "msg-partial",
		TaskID:    "task-partial",
		ContextID: "ctx-partial",
		Parts:     []lib.Part{{Kind: "text", Text: "hello"}},
	})
	// `via` and `depth` have wrong JSON types; requester, audience, trigger,
	// and grants.capability are valid and must all still be extracted.
	authority := json.RawMessage(`{
		"requester": {"principal": "hmac:aaaa1111bbbb2222cccc3333dddd4444", "backend": "slack"},
		"audience": {"conversation": "slack:C123:1.2", "kind": "group", "roster": ["hmac:1111"]},
		"via": "corrupt-via-value-alice@example.com",
		"trigger": {"name": "schedule/daily", "origin": "builtin"},
		"grants": {"capability": {"key": "root.task-partial", "revision": 7}},
		"depth": "two"
	}`)
	env, err := lib.NewMessageEnvelope(
		lib.Party{Session: "chatops"},
		"task-partial",
		"ctx-partial",
		"corr-partial",
		payload,
		lib.WithAuthority(authority),
	)
	if err != nil {
		t.Fatalf("NewMessageEnvelope: %v", err)
	}
	rec := BuildRecord(DefaultStream, lib.TaskInSubject("platform", "task-partial"), 3, time.Now().UTC(), 1, mustMarshal(t, env), time.Now().UTC())
	out := string(mustMarshal(t, rec))

	if rec.Requester == nil || rec.Requester.Principal != "hmac:aaaa1111bbbb2222cccc3333dddd4444" {
		t.Fatalf("requester dropped on partial authority decode: %+v", rec.Requester)
	}
	if rec.Audience == nil || rec.Audience.ConversationSHA256 != sha256String([]byte("slack:C123:1.2")) {
		t.Fatalf("audience dropped on partial authority decode: %+v", rec.Audience)
	}
	if rec.Trigger == nil || rec.Trigger.Name != "schedule/daily" {
		t.Fatalf("trigger dropped on partial authority decode: %+v", rec.Trigger)
	}
	if rec.Capability == nil || rec.Capability.Ref != "root.task-partial" || rec.Capability.Revision != 7 {
		t.Fatalf("capability dropped on partial authority decode: %+v", rec.Capability)
	}
	wantErr := authorityErrInvalidVia + authorityErrSeparator + authorityErrInvalidDepth
	if rec.AuthorityError != wantErr {
		t.Fatalf("authority_error = %q, want %q", rec.AuthorityError, wantErr)
	}
	if strings.Contains(out, "alice@example.com") {
		t.Fatalf("malformed authority field echoed into record: %s", out)
	}

	// Non-object authority block reports bounded invalid_authority code.
	env2, err := lib.NewMessageEnvelope(
		lib.Party{Session: "chatops"},
		"task-partial",
		"ctx-partial",
		"corr-partial",
		payload,
		lib.WithAuthority(json.RawMessage(`["not","an","object"]`)),
	)
	if err != nil {
		t.Fatalf("NewMessageEnvelope 2: %v", err)
	}
	rec2 := BuildRecord(DefaultStream, lib.TaskInSubject("platform", "task-partial"), 4, time.Now().UTC(), 1, mustMarshal(t, env2), time.Now().UTC())
	if rec2.AuthorityError != authorityErrInvalidObject {
		t.Fatalf("non-object authority_error = %q, want %q", rec2.AuthorityError, authorityErrInvalidObject)
	}
}

func TestBuildRecordStatusUpdateAndSupervisorProfileForm(t *testing.T) {
	t.Parallel()

	cases := []struct {
		name        string
		subject     string
		from        lib.Party
		state       lib.TaskState
		final       bool
		statusText  string
		wantProfile string
		wantReason  string
	}{
		{
			name:        "executor failed with reason code and stderr detail",
			subject:     lib.TaskEventsSubject("platform", "task-1"),
			from:        lib.Party{Session: "platform-bridge", Profile: "platform"},
			state:       lib.StateFailed,
			final:       true,
			statusText:  "reason: capability-refused - stderr contains sensitive tool output",
			wantProfile: "platform",
			wantReason:  "capability-refused",
		},
		{
			name:        "six-token profile supervisor subject sets profile",
			subject:     lib.ProfileSupervisorSubject("cluster", "task-2"),
			from:        lib.Party{Session: lib.DispatcherSession},
			state:       lib.StateRejected,
			final:       true,
			statusText:  "reason: queue-timeout - waited 10m",
			wantProfile: "cluster",
			wantReason:  "queue-timeout",
		},
		{
			name:       "plain supervisor text without reason prefix exports empty reason",
			subject:    lib.TaskSupervisorSubject("chat-otter-1a2b", "task-3"),
			from:       lib.Party{Session: "chatops"},
			state:      lib.StateFailed,
			final:      true,
			statusText: "session pod exited without a terminal event",
			wantReason: "",
		},
		{
			name:        "malformed reason code is normalized",
			subject:     lib.TaskEventsSubject("platform", "task-4"),
			from:        lib.Party{Session: "platform-bridge", Profile: "platform"},
			state:       lib.StateFailed,
			final:       true,
			statusText:  "reason: bad/token!with$chars - detail",
			wantProfile: "platform",
			wantReason:  lib.ReasonTokenMalformed,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			_, taskID, _, _ := lib.ParseTaskSubject(tc.subject)
			payload := mustMarshal(t, lib.StatusUpdate{
				TaskID:    taskID,
				ContextID: "ctx-status",
				Final:     tc.final,
				Status: lib.TaskStatus{
					State: tc.state,
					Message: &lib.Message{
						Role:      "agent",
						MessageID: "m-1",
						Parts:     []lib.Part{{Kind: "text", Text: tc.statusText}},
					},
				},
			})
			env, err := lib.NewStatusUpdateEnvelope(tc.from, taskID, "ctx-status", "corr-1", payload)
			if err != nil {
				t.Fatalf("NewStatusUpdateEnvelope: %v", err)
			}
			raw := mustMarshal(t, env)
			rec := BuildRecord(DefaultStream, tc.subject, 7, time.Now().UTC(), 1, raw, time.Now().UTC())
			encoded := string(mustMarshal(t, rec))

			if rec.State != string(tc.state) {
				t.Errorf("state = %q, want %q", rec.State, tc.state)
			}
			if rec.Final == nil || *rec.Final != tc.final {
				t.Errorf("final = %v, want %v", rec.Final, tc.final)
			}
			if rec.Profile != tc.wantProfile {
				t.Errorf("profile = %q, want %q", rec.Profile, tc.wantProfile)
			}
			if rec.Reason != tc.wantReason {
				t.Errorf("reason = %q, want %q", rec.Reason, tc.wantReason)
			}
			if strings.Contains(encoded, "sensitive tool output") || strings.Contains(encoded, "waited 10m") || strings.Contains(encoded, "exited without a terminal event") {
				t.Errorf("free-text status message detail leaked into audit record: %s", encoded)
			}
			if rec.AgreementError != "" {
				t.Errorf("unexpected agreement error: %q", rec.AgreementError)
			}
		})
	}
}

func TestBuildRecordArtifactUpdateAndCancel(t *testing.T) {
	t.Parallel()

	toolOutput := "kubectl get secret prod-db -o yaml -> super-sensitive-tool-body"
	artPayload := mustMarshal(t, lib.ArtifactUpdate{
		TaskID:    "task-art",
		ContextID: "ctx-art",
		Artifact: lib.Artifact{
			ArtifactID: "art-9",
			Name:       lib.ArtifactResult,
			Parts: []lib.Part{
				{Kind: "text", Text: toolOutput},
				{Kind: "data", Data: json.RawMessage(`{"stdout":"raw-tool-json-body"}`)},
			},
		},
	})
	artEnv, err := lib.NewArtifactUpdateEnvelope(
		lib.Party{Session: "chat-otter-1a2b"},
		"task-art",
		"ctx-art",
		"corr-art",
		artPayload,
	)
	if err != nil {
		t.Fatalf("NewArtifactUpdateEnvelope: %v", err)
	}
	artRec := BuildRecord(DefaultStream, lib.TaskEventsSubject("chat-otter-1a2b", "task-art"), 9, time.Now().UTC(), 1, mustMarshal(t, artEnv), time.Now().UTC())
	artJSON := string(mustMarshal(t, artRec))

	if artRec.Kind != string(lib.KindArtifactUpdate) || artRec.ArtifactName != lib.ArtifactResult || artRec.ArtifactID != "art-9" || artRec.PartCount != 2 {
		t.Fatalf("artifact summary = (kind=%q name=%q id=%q parts=%d)", artRec.Kind, artRec.ArtifactName, artRec.ArtifactID, artRec.PartCount)
	}
	if strings.Contains(artJSON, "super-sensitive-tool-body") || strings.Contains(artJSON, "raw-tool-json-body") {
		t.Fatalf("artifact body leaked into audit record: %s", artJSON)
	}

	cancelEnv, err := lib.NewCancelEnvelope(lib.Party{Session: "chatops"}, "task-art", "ctx-art", "corr-art")
	if err != nil {
		t.Fatalf("NewCancelEnvelope: %v", err)
	}
	cancelRec := BuildRecord(DefaultStream, lib.TaskInSubject("chat-otter-1a2b", "task-art"), 10, time.Now().UTC(), 1, mustMarshal(t, cancelEnv), time.Now().UTC())
	if cancelRec.Kind != string(lib.KindCancel) || cancelRec.SubjectClass != lib.TaskClassIn || cancelRec.AgreementError != "" {
		t.Fatalf("cancel record = %+v", cancelRec)
	}
}

func TestBuildRecordNeverLeaksSecretsAcrossPayloadAndMetadata(t *testing.T) {
	t.Parallel()

	// Synthetic credential shapes used purely to verify redaction and omission.
	synthGH := "ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
	synthAWS := "AKIAIOSFODNN7EXAMPLE99"
	synthBearer := "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
	synthKV := "db_password=hunter2supersecretvalue"
	synthPEM := "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw\n-----END PRIVATE KEY-----"

	// 1. Valid envelope carrying secrets in both payload AND metadata fields.
	payload := mustMarshal(t, lib.ArtifactUpdate{
		TaskID:    "task-sec",
		ContextID: "ctx-sec",
		Artifact: lib.Artifact{
			ArtifactID: "art-" + synthGH,
			Name:       "note " + synthKV,
			Parts: []lib.Part{
				{Kind: "text", Text: synthGH + " " + synthAWS + " " + synthBearer + " " + synthPEM},
			},
		},
	})
	authority := json.RawMessage(`{"requester":{"principal":"` + synthAWS + `","backend":"gchat"},"audience":{"conversation":"` + synthBearer + `"}}`)
	env, err := lib.NewArtifactUpdateEnvelope(
		lib.Party{Session: "chat-otter-1a2b"},
		"task-sec",
		"ctx-sec",
		"corr-sec",
		payload,
		lib.WithAuthority(authority),
	)
	if err != nil {
		t.Fatalf("NewArtifactUpdateEnvelope: %v", err)
	}
	rec := BuildRecord(DefaultStream, lib.TaskEventsSubject("chat-otter-1a2b", "task-sec"), 11, time.Now().UTC(), 1, mustMarshal(t, env), time.Now().UTC())
	out := string(mustMarshal(t, rec))

	for _, marker := range []string{synthGH, synthAWS, "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", "hunter2supersecretvalue", "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw"} {
		if strings.Contains(out, marker) {
			t.Errorf("valid-envelope audit record leaked synthetic credential %q: %s", marker, out)
		}
	}
	if !strings.Contains(rec.ArtifactID, answerscrub.Redacted) {
		t.Errorf("artifact_id = %q, want %q marker", rec.ArtifactID, answerscrub.Redacted)
	}

	// 2. Malformed wire envelope whose protocol field embeds a synthetic secret.
	badRaw := []byte(`{"protocol":"` + synthGH + `","envelopeId":"e1","correlationId":"c1","ts":"2026-12-23T00:00:00Z","from":{"session":"x"},"kind":"cancel","taskId":"task-sec","contextId":"ctx-sec","payload":{}}`)
	badRec := BuildRecord(DefaultStream, lib.TaskEventsSubject("chat-otter-1a2b", "task-sec"), 12, time.Now().UTC(), 1, badRaw, time.Now().UTC())
	badOut := string(mustMarshal(t, badRec))

	if badRec.Kind != kindInvalid || badRec.ParseError != parseErrProtocolError {
		t.Fatalf("malformed record = (kind=%q parse_error=%q), want (%q, %q)", badRec.Kind, badRec.ParseError, kindInvalid, parseErrProtocolError)
	}
	if strings.Contains(badOut, synthGH) {
		t.Fatalf("malformed-envelope audit record leaked synthetic credential via parse_error: %s", badOut)
	}
	if badRec.WireBytes != len(badRaw) || badRec.WireSHA256 != sha256String(badRaw) {
		t.Fatalf("malformed record digest mismatch: got (%d, %q)", badRec.WireBytes, badRec.WireSHA256)
	}
}

func TestBuildRecordParseErrorBoundedAndNeverEchoesUntrustedPII(t *testing.T) {
	t.Parallel()

	piiEmail := "alice@example.com"
	piiTask := "bob@example.com"

	cases := []struct {
		name      string
		raw       []byte
		wantCode  string
		forbidden []string
	}{
		{
			name:     "empty payload",
			raw:      []byte("   "),
			wantCode: parseErrEmptyPayload,
		},
		{
			name:      "invalid json carrying email",
			raw:       []byte("not-json " + piiEmail),
			wantCode:  parseErrInvalidJSON,
			forbidden: []string{piiEmail},
		},
		{
			name:      "malformed protocol carrying email",
			raw:       []byte(`{"protocol":"` + piiEmail + `","envelopeId":"e1","correlationId":"c1","ts":"2026-12-23T00:00:00Z","from":{"session":"x"},"kind":"cancel","taskId":"task-1","contextId":"ctx-1","payload":{}}`),
			wantCode:  parseErrProtocolError,
			forbidden: []string{piiEmail},
		},
		{
			name:      "malformed taskId carrying email",
			raw:       []byte(`{"protocol":"` + lib.Protocol + `","envelopeId":"e1","correlationId":"c1","ts":"2026-12-23T00:00:00Z","from":{"session":"x"},"kind":"cancel","taskId":"` + piiTask + `","contextId":"ctx-1","payload":{}}`),
			wantCode:  parseErrProtocolError,
			forbidden: []string{piiTask},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			rec := BuildRecord(DefaultStream, lib.TaskInSubject("platform", "task-1"), 20, time.Now().UTC(), 1, tc.raw, time.Now().UTC())
			out := string(mustMarshal(t, rec))
			if rec.Kind != kindInvalid || rec.ParseError != tc.wantCode {
				t.Fatalf("got (kind=%q parse_error=%q), want (%q, %q)", rec.Kind, rec.ParseError, kindInvalid, tc.wantCode)
			}
			for _, bad := range tc.forbidden {
				if strings.Contains(out, bad) {
					t.Errorf("parse_error record leaked %q: %s", bad, out)
				}
			}
		})
	}
}

func TestBuildRecordSubjectAgreementViolationRecorded(t *testing.T) {
	t.Parallel()

	// Executor publishing on its own supervisor subject violates agreement;
	// auditexport must still emit the record and flag a bounded agreement_error.
	payload := mustMarshal(t, lib.StatusUpdate{
		TaskID:    "task-forged",
		ContextID: "ctx-1",
		Final:     true,
		Status:    lib.TaskStatus{State: lib.StateCompleted},
	})
	env, err := lib.NewStatusUpdateEnvelope(lib.Party{Session: "chat-otter-1a2b"}, "task-forged", "ctx-1", "corr-1", payload)
	if err != nil {
		t.Fatalf("NewStatusUpdateEnvelope: %v", err)
	}
	rec := BuildRecord(DefaultStream, lib.TaskSupervisorSubject("chat-otter-1a2b", "task-forged"), 15, time.Now().UTC(), 1, mustMarshal(t, env), time.Now().UTC())
	if rec.AgreementError != agreementErrViolation {
		t.Fatalf("agreement_error = %q, want %q", rec.AgreementError, agreementErrViolation)
	}
	if rec.TaskID != "task-forged" || rec.State != string(lib.StateCompleted) {
		t.Fatalf("expected metadata to remain populated despite agreement error: %+v", rec)
	}
}

func TestBuildRecordScrubsCredentialShapedReasonTokens(t *testing.T) {
	t.Parallel()

	// lib.ReasonToken accepts up to 64 bytes of [A-Za-z0-9._-], which fits
	// raw GitHub PATs and AWS access key IDs verbatim. Record.Reason must be
	// scrubbed while valid reason tokens and (malformed) stay intact.
	const (
		ghFixture  = "ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
		awsFixture = "AKIAIOSFODNN7EXAMPLE"
	)

	cases := []struct {
		name      string
		text      string
		wantExact string
		forbidden string
	}{
		{
			name:      "github pat in reason token is scrubbed",
			text:      "reason: " + ghFixture + " - trailing stderr",
			forbidden: ghFixture,
		},
		{
			name:      "aws access key id in reason token is scrubbed",
			text:      "reason: " + awsFixture,
			forbidden: awsFixture,
		},
		{
			name:      "valid reason token passes through unchanged",
			text:      "reason: permission-denied - stderr tail",
			wantExact: "permission-denied",
		},
		{
			name:      "malformed marker passes through unchanged",
			text:      "reason: bad/token",
			wantExact: lib.ReasonTokenMalformed,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			payload := mustMarshal(t, lib.StatusUpdate{
				TaskID:    "task-reason-scrub",
				ContextID: "ctx-1",
				Final:     true,
				Status: lib.TaskStatus{
					State: lib.StateFailed,
					Message: &lib.Message{
						Role:  "agent",
						Parts: []lib.Part{{Kind: "text", Text: tc.text}},
					},
				},
			})
			env, err := lib.NewStatusUpdateEnvelope(lib.Party{Session: "platform", Profile: "platform"}, "task-reason-scrub", "ctx-1", "corr-1", payload)
			if err != nil {
				t.Fatalf("NewStatusUpdateEnvelope: %v", err)
			}
			rec := BuildRecord(DefaultStream, lib.TaskEventsSubject("platform", "task-reason-scrub"), 30, time.Now().UTC(), 1, mustMarshal(t, env), time.Now().UTC())
			out := string(mustMarshal(t, rec))
			if tc.forbidden != "" {
				if strings.Contains(out, tc.forbidden) {
					t.Errorf("JSONL output leaked credential-shaped reason %q: %s", tc.forbidden, out)
				}
				if rec.Reason == tc.forbidden {
					t.Errorf("rec.Reason was not scrubbed: %q", rec.Reason)
				}
			}
			if tc.wantExact != "" && rec.Reason != tc.wantExact {
				t.Errorf("rec.Reason = %q, want %q", rec.Reason, tc.wantExact)
			}
		})
	}
}

func TestBuildRecordPreservesCanonicalHexTaskIDsWhileScrubbingSecrets(t *testing.T) {
	t.Parallel()

	// Real A2A task IDs ("task-" + 24 lowercase hex chars) contain the
	// substring "sk-<hex>" which trips answerscrub's glued OpenAI sk- rule
	// unless canonical hex task IDs are preserved in task-ID-bearing fields.
	const (
		taskID      = "task-0123456789abcdef01234567"
		parentID    = "task-fedcba9876543210fedcba98"
		capKey      = "root." + taskID
		artifactID  = "artifact-" + taskID + "-steps"
		ghFixture   = "ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
		openAIFake  = "sk-SYNTHETIC0123456789abcdef"
		slackSmuggl = "xoxb-1234-" + taskID
	)

	artPayload := mustMarshal(t, lib.ArtifactUpdate{
		TaskID:    taskID,
		ContextID: "ctx-0123456789abcdef01234567",
		Artifact: lib.Artifact{
			ArtifactID: artifactID,
			Name:       "steps",
			Parts:      []lib.Part{{Kind: "text", Text: "secret body never exported"}},
		},
	})
	env, err := lib.NewArtifactUpdateEnvelope(lib.Party{Session: "platform-bridge", Profile: "platform"}, taskID, "ctx-0123456789abcdef01234567", "corr-0123456789abcdef01234567", artPayload)
	if err != nil {
		t.Fatalf("NewArtifactUpdateEnvelope: %v", err)
	}
	env.Authority = json.RawMessage(`{"via":{"taskId":"` + parentID + `","session":"chat-1"},"grants":{"capability":{"key":"` + capKey + `","revision":4}}}`)

	subject := lib.TaskEventsSubject("platform", taskID)
	rec := BuildRecord(DefaultStream, subject, 40, time.Now().UTC(), 1, mustMarshal(t, env), time.Now().UTC())
	if rec.TaskID != taskID {
		t.Errorf("task_id = %q, want %q", rec.TaskID, taskID)
	}
	if rec.Subject != subject {
		t.Errorf("subject = %q, want %q", rec.Subject, subject)
	}
	if rec.ArtifactID != artifactID {
		t.Errorf("artifact_id = %q, want %q", rec.ArtifactID, artifactID)
	}
	if rec.Via == nil || rec.Via.TaskID != parentID {
		t.Errorf("via.task_id = %+v, want %q", rec.Via, parentID)
	}
	if rec.Capability == nil || rec.Capability.Ref != capKey {
		t.Errorf("capability.ref = %+v, want %q", rec.Capability, capKey)
	}

	// Secrets adjacent to, disguised with, or spanning across a canonical task
	// ID must still be scrubbed in a single whole-string pass.
	if got := sanitizeTaskField("artifact-"+taskID+"-"+ghFixture, maxFieldBytes); strings.Contains(got, ghFixture) || !strings.Contains(got, taskID) {
		t.Errorf("adjacent secret in artifact_id = %q, want taskID preserved and ghFixture scrubbed", got)
	}
	if got := sanitizeTaskField("task-"+openAIFake, maxFieldBytes); strings.Contains(got, openAIFake) {
		t.Errorf("embedded sk- secret in task field leaked: %q", got)
	}
	if got := sanitizeTaskField(slackSmuggl, maxFieldBytes); strings.Contains(got, "xoxb-1234") {
		t.Errorf("slack token prefixed to task ID must not split past scrubber: %q", got)
	}
	if got := sanitizeTaskField("postgres://u:p."+taskID+"-secretpass@db.example/prod", maxFieldBytes); strings.Contains(got, "secretpass") || strings.Contains(got, "u:p.") {
		t.Errorf("URL password spanning .task-<hex> leaked: %q", got)
	}
	if got := sanitizeTaskField("Bearer ."+taskID+"-supersecrettoken", maxFieldBytes); strings.Contains(got, "supersecrettoken") {
		t.Errorf("Bearer credential spanning .task-<hex> leaked: %q", got)
	}
	const jwtHeaderPayload = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0"
	if got := sanitizeTaskField(jwtHeaderPayload+"."+taskID, maxFieldBytes); strings.Contains(got, "eyJhbGciOiJIUzI1NiI") {
		t.Errorf("JWT spanning .task-<hex> leaked: %q", got)
	}
	// Existing literal "tid0-" in the input must not be rewritten to "task-".
	if got := sanitizeTaskField("tid0-keep."+taskID, maxFieldBytes); got != "tid0-keep."+taskID {
		t.Errorf("mask prefix collision rewrote literal tid0-: got %q", got)
	}
}
