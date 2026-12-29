package usermemory

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

const goldenTags = "testdata/user_tags.json"

// The tag is the whole isolation boundary in the memory bank, and memories
// already there were filed under the Hermes provider's sanitize_user_id.
// testdata/user_tags.json is that function's output (tests/memory/
// test_user_tag_isolation.py holds the Python side to the same file), so a
// drift on either side fails a test instead of splitting or merging people.
func TestTheUserTagMatchesTheHermesProviderByteForByte(t *testing.T) {
	raw, err := os.ReadFile(goldenTags)
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Input     string `json:"input"`
		Sanitized string `json:"sanitized"`
		Tag       string `json:"tag"`
	}
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases) == 0 {
		t.Fatal("no golden cases")
	}
	for _, c := range cases {
		if got := SanitizeUserID(c.Input); got != c.Sanitized {
			t.Errorf("SanitizeUserID(%q) = %q, want %q", c.Input, got, c.Sanitized)
		}
		if got := UserTag(c.Input); got != c.Tag {
			t.Errorf("UserTag(%q) = %q, want %q", c.Input, got, c.Tag)
		}
	}
}

func dmTurn() Turn {
	alice := Author{Backend: "slack", Subject: "alice-hash"}
	return Turn{
		Kind:         TurnHuman,
		Principal:    "hmac:0123456789abcdef0123456789abcdef",
		Backend:      "slack",
		VerifiedBy:   "slack-socket-mode+principal-map",
		Conversation: "slack:T1/D1",
		AudienceKind: "dm",
		Requester:    alice,
		SteerAuthors: []Author{alice},
	}
}

func TestClassify(t *testing.T) {
	aliceTag := UserTag("hmac:0123456789abcdef0123456789abcdef")
	bob := Author{Backend: "slack", Subject: "bob-hash"}
	tests := []struct {
		name   string
		edit   func(*Turn)
		state  State
		reason Reason
	}{
		{"a verified person in a DM", func(*Turn) {}, StateAttributed, ReasonNone},
		{"a DM with no steer authors", func(t *Turn) { t.SteerAuthors = nil }, StateAttributed, ReasonNone},
		{"a door caller signed in with Google", func(t *Turn) {
			t.Backend, t.VerifiedBy, t.Conversation = "a2a-google", "a2a-google-token", "a2a::google:alice@corp.example:ctx-1"
		}, StateAttributed, ReasonNone},
		{"a group space", func(t *Turn) { t.AudienceKind = "group" }, StateSharedSpace, ReasonGroup},
		{"a group space with one speaker still a group", func(t *Turn) { t.AudienceKind = "group"; t.SteerAuthors = nil }, StateSharedSpace, ReasonGroup},
		{"the console door", func(t *Turn) { t.Backend, t.VerifiedBy, t.Conversation = "console", "nats-grant", "console:abc" }, StateUnattributable, ReasonSharedCredential},
		{"a console-keyed conversation alone", func(t *Turn) { t.Conversation = "console:abc" }, StateUnattributable, ReasonSharedCredential},
		{"the inject door", func(t *Turn) { t.Backend, t.VerifiedBy, t.Conversation = "inject", "inject-bearer", "inject:eval-1" }, StateUnattributable, ReasonSharedCredential},
		{"an inject-keyed conversation alone", func(t *Turn) { t.Conversation = "inject:eval-1" }, StateUnattributable, ReasonSharedCredential},
		{"the static-bearer A2A door (eval class)", func(t *Turn) {
			t.Backend, t.VerifiedBy, t.Conversation = "a2a", "a2a-bearer", "a2a:external-agent:ctx-1"
		}, StateUnattributable, ReasonSharedCredential},
		{"a shared verifier on another backend", func(t *Turn) { t.VerifiedBy = "a2a-bearer" }, StateUnattributable, ReasonSharedCredential},
		{"a shared backend with a per-person verifier", func(t *Turn) { t.Backend = "inject" }, StateUnattributable, ReasonSharedCredential},
		{"the console backend alone", func(t *Turn) { t.Backend = "console" }, StateUnattributable, ReasonSharedCredential},
		{"the static-bearer backend alone", func(t *Turn) { t.Backend = "a2a" }, StateUnattributable, ReasonSharedCredential},
		{"each shared verifier alone", func(t *Turn) { t.VerifiedBy = "nats-grant" }, StateUnattributable, ReasonSharedCredential},
		{"the inject verifier alone", func(t *Turn) { t.VerifiedBy = "inject-bearer" }, StateUnattributable, ReasonSharedCredential},
		{"a padded DM audience", func(t *Turn) { t.AudienceKind = " dm " }, StateAttributed, ReasonNone},
		{"a padded group audience", func(t *Turn) { t.AudienceKind = " group" }, StateSharedSpace, ReasonGroup},
		{"the provider's placeholder identity", func(t *Turn) { t.Principal = "default" }, StateUnattributable, ReasonNoIdentity},
		{"no conversation", func(t *Turn) { t.Conversation = "" }, StateUnattributable, ReasonNoIdentity},
		{"no principal", func(t *Turn) { t.Principal = "" }, StateUnattributable, ReasonNoIdentity},
		{"a blank principal", func(t *Turn) { t.Principal = "  " }, StateUnattributable, ReasonNoIdentity},
		{"no audience kind", func(t *Turn) { t.AudienceKind = "" }, StateUnattributable, ReasonAudience},
		{"an audience kind it doesn't know", func(t *Turn) { t.AudienceKind = "channel" }, StateUnattributable, ReasonAudience},
		{"a second person steered the turn", func(t *Turn) { t.SteerAuthors = append(t.SteerAuthors, bob) }, StateUnattributable, ReasonMultipleAuthors},
		{"the same subject on another backend", func(t *Turn) {
			t.SteerAuthors = []Author{{Backend: "gchat", Subject: "alice-hash"}}
		}, StateUnattributable, ReasonMultipleAuthors},
		{"steer authors past the record", func(t *Turn) { t.AuthorsOverflow = true }, StateUnattributable, ReasonMultipleAuthors},
		{"a wake", func(t *Turn) { t.Kind = TurnWake }, StateWake, ReasonNoPerson},
		{"a profile child", func(t *Turn) { t.Kind = TurnChild }, StateProfileChild, ReasonNoPerson},
		{"a scheduled run", func(t *Turn) { t.Kind = TurnScheduled }, StateUnattended, ReasonNoPerson},
		{"a turn kind it doesn't know", func(t *Turn) { t.Kind = TurnKind(99) }, StateProfileChild, ReasonNoPerson},
		{"a turn built without a kind", func(t *Turn) { t.Kind = TurnKind(0) }, StateProfileChild, ReasonNoPerson},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			turn := dmTurn()
			tc.edit(&turn)
			got := Classify(turn)
			if got.State != tc.state || got.Reason != tc.reason {
				t.Fatalf("Classify = %+v, want state %s reason %q", got, tc.state, tc.reason)
			}
			if got.State == StateAttributed {
				if got.UserTag != aliceTag || !got.Personal() {
					t.Fatalf("attributed scope has tag %q (personal %v), want %q", got.UserTag, got.Personal(), aliceTag)
				}
			} else if got.UserTag != "" || got.Personal() {
				t.Fatalf("state %s carries a personal tag %q", got.State, got.UserTag)
			}
		})
	}
}

// No state but attributed ever reads a personal tag, and nothing falls back
// to a default person: the states with no person read shared memory or
// nothing.
func TestRecallTagsNeverReachAPersonOutsideAttributed(t *testing.T) {
	aliceTag := UserTag("hmac:0123456789abcdef0123456789abcdef")
	tests := []struct {
		scope Scope
		want  []string
	}{
		{Scope{State: StateAttributed, UserTag: aliceTag}, []string{aliceTag, SharedTag}},
		{Scope{State: StateAttributed}, nil},
		{Scope{State: StateSharedSpace, Reason: ReasonGroup}, []string{SharedTag}},
		{Scope{State: StateUnattributable, Reason: ReasonNoIdentity}, []string{SharedTag}},
		{Scope{State: StateUnattended, Reason: ReasonNoPerson}, []string{SharedTag}},
		{Scope{State: StateWake, Reason: ReasonNoPerson}, nil},
		{Scope{State: StateProfileChild, Reason: ReasonNoPerson}, nil},
	}
	for _, tc := range tests {
		if got := tc.scope.RecallTags(); !reflect.DeepEqual(got, tc.want) {
			t.Errorf("%s RecallTags = %v, want %v", tc.scope.State, got, tc.want)
		}
		wantShared := len(tc.want) > 0
		if got := tc.scope.Shared(); got != wantShared {
			t.Errorf("%s Shared() = %v, want %v", tc.scope.State, got, wantShared)
		}
	}
}

func TestScopeSharedRejectsMalformedAttributedTags(t *testing.T) {
	malformed := []struct {
		name string
		tag  string
	}{
		{"empty", ""},
		{"whitespace", "   "},
		{"not prefixed", "not-prefixed"},
		{"literal default", "user:default"},
		{"sanitized default", UserTag("default")},
		{"path traversal", "user:../shared"},
		{"slash", "user:alice/bob"},
		{"dot", "user:alice.bob"},
	}
	for _, tc := range malformed {
		t.Run(tc.name, func(t *testing.T) {
			s := Scope{State: StateAttributed, UserTag: tc.tag}
			if s.Shared() {
				t.Errorf("Scope{State: StateAttributed, UserTag: %q}.Shared() = true, want false", tc.tag)
			}
		})
	}
}

func TestClassifyInjectEvalAttribution(t *testing.T) {
	evalATag := UserTag("hmac:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
	evalBTag := UserTag("hmac:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
	if evalATag == evalBTag {
		t.Fatal("distinct eval principals produced colliding user tags")
	}

	injectTurn := func(principal string, allow bool) Turn {
		req := Author{Backend: "inject", Subject: principal}
		return Turn{
			Kind:                       TurnHuman,
			Principal:                  principal,
			Backend:                    "inject",
			VerifiedBy:                 "inject-bearer",
			Conversation:               "inject:eval-conv-1",
			AudienceKind:               "dm",
			Requester:                  req,
			SteerAuthors:               []Author{req},
			AllowInjectEvalAttribution: allow,
		}
	}

	// Default (AllowInjectEvalAttribution == false) MUST stay fail-closed (#8087).
	if got := Classify(injectTurn("hmac:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", false)); got.State != StateUnattributable || got.Reason != ReasonSharedCredential {
		t.Fatalf("inject with opt-in off = %+v, want unattributable/shared-credential", got)
	}

	// With opt-in enabled on a verified inject DM, distinct eval principals get
	// distinct attributed UserTags.
	gotA := Classify(injectTurn("hmac:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", true))
	gotB := Classify(injectTurn("hmac:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", true))
	if !gotA.Personal() || gotA.UserTag != evalATag {
		t.Fatalf("eval-a = %+v, want attributed tag %q", gotA, evalATag)
	}
	if !gotB.Personal() || gotB.UserTag != evalBTag {
		t.Fatalf("eval-b = %+v, want attributed tag %q", gotB, evalBTag)
	}

	// Even with AllowInjectEvalAttribution == true, non-inject shared doors,
	// mixed signals, group conversations, missing/default principals, and
	// multi-author turns MUST still fail closed.
	failClosed := []struct {
		name   string
		edit   func(*Turn)
		state  State
		reason Reason
	}{
		{"console door", func(t *Turn) { t.Backend, t.VerifiedBy, t.Conversation = "console", "nats-grant", "console:c1" }, StateUnattributable, ReasonSharedCredential},
		{"a2a static bearer", func(t *Turn) { t.Backend, t.VerifiedBy, t.Conversation = "a2a", "a2a-bearer", "a2a:ext:c1" }, StateUnattributable, ReasonSharedCredential},
		{"console conversation with inject backend", func(t *Turn) { t.Conversation = "console:c1" }, StateUnattributable, ReasonSharedCredential},
		{"bare inject conversation prefix", func(t *Turn) { t.Conversation = "inject:" }, StateUnattributable, ReasonSharedCredential},
		{"whitespace-only inject conversation suffix", func(t *Turn) { t.Conversation = "inject:   " }, StateUnattributable, ReasonSharedCredential},
		{"wrong verifier on inject", func(t *Turn) { t.VerifiedBy = "a2a-bearer" }, StateUnattributable, ReasonSharedCredential},
		{"group audience", func(t *Turn) { t.AudienceKind = "group" }, StateSharedSpace, ReasonGroup},
		{"blank principal", func(t *Turn) { t.Principal = "" }, StateUnattributable, ReasonNoIdentity},
		{"default principal", func(t *Turn) { t.Principal = "default" }, StateUnattributable, ReasonNoIdentity},
		{"multi-author steer", func(t *Turn) {
			t.SteerAuthors = append(t.SteerAuthors, Author{Backend: "inject", Subject: "hmac:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"})
		}, StateUnattributable, ReasonMultipleAuthors},
		{"wake", func(t *Turn) { t.Kind = TurnWake }, StateWake, ReasonNoPerson},
		{"profile child", func(t *Turn) { t.Kind = TurnChild }, StateProfileChild, ReasonNoPerson},
	}
	for _, tc := range failClosed {
		t.Run(tc.name, func(t *testing.T) {
			turn := injectTurn("hmac:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", true)
			tc.edit(&turn)
			got := Classify(turn)
			if got.State != tc.state || got.Reason != tc.reason || got.Personal() {
				t.Fatalf("Classify = %+v, want state %s reason %q (non-personal)", got, tc.state, tc.reason)
			}
		})
	}
}
