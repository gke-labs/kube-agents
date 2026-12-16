package lib

import (
	"encoding/json"
	"strings"
	"testing"
)

const testCredentialToken = "aaa.bbb.ccc"

func TestTheCredentialAskAndReplySubjectsNameThePod(t *testing.T) {
	t.Parallel()
	if got := SessionTurnCredentialAskSubject("sess-1"); got != "credential.session.turn.sess-1" {
		t.Fatalf("ask subject %q", got)
	}
	if got := SessionTurnCredentialReplySubject("sess-1", "r1"); got != "credential.session.turnreply.sess-1.r1" {
		t.Fatalf("reply subject %q", got)
	}
	pod, err := ParseSessionTurnCredentialAskSubject("credential.session.turn.sess-1")
	if err != nil || pod != "sess-1" {
		t.Fatalf("parse = %q, %v", pod, err)
	}
	for _, bad := range []string{"credential.session.turn.", "credential.session.turn.a.b", "credential.session.turn.*",
		"credential.session.turn.>", "a2a.session.turn.sess-1", "credential.session.turnend"} {
		if _, err := ParseSessionTurnCredentialAskSubject(bad); err == nil {
			t.Errorf("parse(%q) accepted", bad)
		}
	}
}

func TestTheSubjectsAreOutsideA2A(t *testing.T) {
	t.Parallel()
	// web and console subscribe to a2a.>: an answer there could reach them.
	for _, s := range []string{SessionTurnCredentialAskWildcard, SessionTurnCredentialReplyWildcard,
		SessionTurnCredentialAskSubject("p"), SessionTurnCredentialReplySubject("p", "i")} {
		if strings.HasPrefix(s, "a2a.") || strings.HasPrefix(s, "_INBOX.") {
			t.Errorf("%q is under a2a.> or _INBOX", s)
		}
	}
}

func TestAReplySubjectIsTheAskersOwn(t *testing.T) {
	t.Parallel()
	if !ValidSessionTurnCredentialReplySubject("sess-1", "credential.session.turnreply.sess-1.r1") {
		t.Fatal("the asker's own reply subject was refused")
	}
	for _, bad := range []string{
		"credential.session.turnreply.sess-2.r1",    // another pod's
		"credential.session.turnreply.sess-1.",      // no id
		"credential.session.turnreply.sess-1.r1.r2", // two tokens
		"credential.session.turnreply.sess-1.*",
		"_INBOX.sess-1.r1",
		"a2a.cap.reply.sess-1.r1",
		"",
	} {
		if ValidSessionTurnCredentialReplySubject("sess-1", bad) {
			t.Errorf("reply %q accepted for sess-1", bad)
		}
	}
	if ValidSessionTurnCredentialReplySubject("a.b", "credential.session.turnreply.a.b.r1") {
		t.Error("a pod name of two tokens was accepted")
	}
}

func TestTheDuePartIsFoundAndDecodedStrictly(t *testing.T) {
	t.Parallel()
	due, err := SessionTurnCredentialDueOf([]Part{{Kind: "text", Text: "hi"}, SessionTurnCredentialDuePart()})
	if err != nil || !due {
		t.Fatalf("due = %v, %v", due, err)
	}
	due, err = SessionTurnCredentialDueOf([]Part{{Kind: "text", Text: "hi"}})
	if err != nil || due {
		t.Fatalf("no part: due = %v, %v", due, err)
	}
	for name, parts := range map[string][]Part{
		"two":        {SessionTurnCredentialDuePart(), SessionTurnCredentialDuePart()},
		"extra key":  {{Kind: "data", Data: json.RawMessage(`{"sessionTurnCredentialDue":{},"x":1}`)}},
		"a field":    {{Kind: "data", Data: json.RawMessage(`{"sessionTurnCredentialDue":{"token":"a.b.c"}}`)}},
		"not object": {{Kind: "data", Data: json.RawMessage(`{"sessionTurnCredentialDue":true}`)}},
	} {
		if due, err := SessionTurnCredentialDueOf(parts); err == nil || due {
			t.Errorf("%s: due = %v, err = %v; want an error and no due", name, due, err)
		}
	}
}

func TestTheDuePartIsNotACredential(t *testing.T) {
	t.Parallel()
	// An older worker reads only its own key: the marker must never pass for a credential.
	if _, found, _ := SessionTurnCredentialOf([]Part{SessionTurnCredentialDuePart()}); found {
		t.Fatal("the due part read as a credential")
	}
}

func TestAnAskRoundTripsAndRefusesAnOddTask(t *testing.T) {
	t.Parallel()
	data, err := MarshalSessionTurnCredentialAsk(SessionTurnCredentialAsk{Task: "task-1"})
	if err != nil {
		t.Fatal(err)
	}
	a, err := ParseSessionTurnCredentialAsk(data)
	if err != nil || a.Task != "task-1" {
		t.Fatalf("round trip = %+v, %v", a, err)
	}
	for _, bad := range []string{``, `{}`, `{"task":""}`, `{"task":"a.b"}`, `{"task":"t","pod":"x"}`, `{"task":"t"}{}`,
		`{"task":"` + strings.Repeat("x", SessionTurnCredentialAskMaxBytes) + `"}`} {
		if _, err := ParseSessionTurnCredentialAsk([]byte(bad)); err == nil {
			t.Errorf("ask %q accepted", bad)
		}
	}
	if _, err := MarshalSessionTurnCredentialAsk(SessionTurnCredentialAsk{Task: "a b"}); err == nil {
		t.Error("an ask with an odd task marshalled")
	}
}

func TestAnAnswerIsATokenOrARefusalNeverBoth(t *testing.T) {
	t.Parallel()
	for _, good := range []SessionTurnCredentialAnswer{{Token: testCredentialToken}, {Refused: "no pod"}, {Refused: "not running yet", Retry: true}} {
		data, err := MarshalSessionTurnCredentialAnswer(good)
		if err != nil {
			t.Fatalf("%+v: %v", good, err)
		}
		got, err := ParseSessionTurnCredentialAnswer(data)
		if err != nil || got != good {
			t.Fatalf("round trip %+v = %+v, %v", good, got, err)
		}
	}
	for name, bad := range map[string]string{
		"both":        `{"token":"aaa.bbb.ccc","refused":"x"}`,
		"neither":     `{}`,
		"not a jwt":   `{"token":"not-a-jwt"}`,
		"unknown":     `{"token":"aaa.bbb.ccc","x":1}`,
		"trailing":    `{"refused":"x"}{}`,
		"retry alone": `{"retry":true}`,
		"retry token": `{"token":"aaa.bbb.ccc","retry":true}`,
		"long reason": `{"refused":"` + strings.Repeat("r", SessionTurnCredentialRefusedMaxBytes+1) + `"}`,
	} {
		if _, err := ParseSessionTurnCredentialAnswer([]byte(bad)); err == nil {
			t.Errorf("%s: answer accepted", name)
		}
	}
}
