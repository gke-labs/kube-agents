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
	}
}

func evalDoorTurn() Turn {
	caller := Author{Backend: "a2a", Subject: "external-agent-hash"}
	return Turn{
		Kind:         TurnHuman,
		Principal:    "hmac:fedcba9876543210fedcba9876543210",
		Backend:      "a2a",
		VerifiedBy:   "a2a-bearer",
		Conversation: "a2a:external-agent:ctx-1",
		AudienceKind: "dm",
		Requester:    caller,
		SteerAuthors: []Author{caller},
	}
}

// On an eval install the door's named eval callers count as distinct
// people for memory; everywhere else, and for every other shared door,
// they and their kind stay without an identity (@bnaylor's decision of
// 2026-12-03 on the memory evals' identities).
func TestEvalCallersAreAPersonOnlyWhereTheEvalSwitchSaysSo(t *testing.T) {
	evalTag := UserTag("hmac:fedcba9876543210fedcba9876543210")
	bob := Author{Backend: "a2a", Subject: "other-hash"}
	for _, tc := range []struct {
		name   string
		edit   func(*Turn)
		state  State
		reason Reason
	}{
		{"without the switch: no identity (never on production)", func(*Turn) {}, StateUnattributable, ReasonSharedCredential},
		{"with the switch: a person", func(t *Turn) { t.EvalCaller = true }, StateAttributed, ReasonNone},
		{"with the switch, in a group: shared only", func(t *Turn) { t.EvalCaller = true; t.AudienceKind = "group" }, StateSharedSpace, ReasonGroup},
		{"with the switch, a second caller steered", func(t *Turn) { t.EvalCaller = true; t.SteerAuthors = append(t.SteerAuthors, bob) }, StateUnattributable, ReasonMultipleAuthors},
		{"with the switch, no principal", func(t *Turn) { t.EvalCaller = true; t.Principal = "" }, StateUnattributable, ReasonNoIdentity},
		{"the switch on a console turn", func(t *Turn) {
			t.EvalCaller = true
			t.Backend, t.VerifiedBy, t.Conversation = "console", "nats-grant", "console:abc"
		}, StateUnattributable, ReasonSharedCredential},
		{"the switch on an inject turn", func(t *Turn) {
			t.EvalCaller = true
			t.Backend, t.VerifiedBy, t.Conversation = "inject", "inject-bearer", "inject:eval-1"
		}, StateUnattributable, ReasonSharedCredential},
		{"the switch with the door's backend but another verifier", func(t *Turn) { t.EvalCaller = true; t.VerifiedBy = "nats-grant" }, StateUnattributable, ReasonSharedCredential},
		{"the switch with the door's verifier on another backend", func(t *Turn) { t.EvalCaller = true; t.Backend = "inject" }, StateUnattributable, ReasonSharedCredential},
		{"the switch on a console-keyed conversation", func(t *Turn) { t.EvalCaller = true; t.Conversation = "console:abc" }, StateUnattributable, ReasonSharedCredential},
		{"the switch on a wake", func(t *Turn) { t.EvalCaller = true; t.Kind = TurnWake }, StateWake, ReasonNoPerson},
	} {
		t.Run(tc.name, func(t *testing.T) {
			turn := evalDoorTurn()
			tc.edit(&turn)
			got := Classify(turn)
			if got.State != tc.state || got.Reason != tc.reason {
				t.Fatalf("Classify = %+v, want state %s reason %q", got, tc.state, tc.reason)
			}
			if got.State == StateAttributed && got.UserTag != evalTag {
				t.Fatalf("tag %q, want %q", got.UserTag, evalTag)
			}
		})
	}
	// Two eval callers are two people.
	a, b := evalDoorTurn(), evalDoorTurn()
	a.EvalCaller, b.EvalCaller = true, true
	b.Principal = "hmac:00000000000000000000000000000001"
	if ta, tb := Classify(a).UserTag, Classify(b).UserTag; ta == "" || ta == tb {
		t.Fatalf("two eval callers share tag %q / %q", ta, tb)
	}
}
