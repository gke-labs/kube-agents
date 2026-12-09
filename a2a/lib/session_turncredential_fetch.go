package lib

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
)

// A session turn whose pod is started after its submission is on the bus has
// no pod UID to bind a session turn credential to when the gateway builds the
// submission (#7878). The gateway marks such a turn with the
// sessionTurnCredentialDue part instead, and the session worker, once its pod
// runs, asks the gateway for the turn's credential on
// SessionTurnCredentialAskSubject(pod), expecting the answer on
// SessionTurnCredentialReplySubject(pod, id). The gateway mints it against the
// running pod with the code that mints every other turn's.
//
// Both subjects are outside a2a.*, as SessionTurnEndSubject is: the answer
// carries a credential, and no a2a.> grant any principal holds (web and
// console subscribe to a2a.>) can reach them. The caller's pod is a subject
// token, so the bus grants a session its own ask and reply subjects alone, as
// it grants a2a.cap.verify.<pod> and a2a.cap.reply.<pod>.>. The reply is a
// namespace of its own, not the caller's _INBOX, so the gateway's grant to
// answer reaches no JetStream reply.
//
// Skew fails closed both ways: an older gateway sends no due part, so a
// newer worker never asks; an older worker ignores the part, so it runs
// without a credential, as every such turn did before.
const (
	SessionTurnCredentialAskPrefix   = "credential.session.turn."      // #nosec G101 -- a subject, not a credential
	SessionTurnCredentialReplyPrefix = "credential.session.turnreply." // #nosec G101 -- a subject, not a credential
)

// SessionTurnCredentialAskSubject is where pod asks for its turn's credential.
func SessionTurnCredentialAskSubject(pod string) string {
	return SessionTurnCredentialAskPrefix + pod
}

// SessionTurnCredentialAskWildcard is the gateway's subscription to every pod's ask.
const SessionTurnCredentialAskWildcard = SessionTurnCredentialAskPrefix + "*"

// SessionTurnCredentialReplySubject is where pod's ask id is answered.
func SessionTurnCredentialReplySubject(pod, id string) string {
	return SessionTurnCredentialReplyPrefix + pod + "." + id
}

// SessionTurnCredentialReplyWildcard is the gateway's grant to answer every pod.
const SessionTurnCredentialReplyWildcard = SessionTurnCredentialReplyPrefix + ">"

func oneToken(s string) bool {
	return s != "" && !strings.ContainsAny(s, ".*> \t\r\n")
}

// ParseSessionTurnCredentialAskSubject returns the pod of
// credential.session.turn.<pod>.
func ParseSessionTurnCredentialAskSubject(subject string) (string, error) {
	pod, ok := strings.CutPrefix(subject, SessionTurnCredentialAskPrefix)
	if !ok || !oneToken(pod) {
		return "", fmt.Errorf("%q is not %s<pod>", subject, SessionTurnCredentialAskPrefix)
	}
	return pod, nil
}

// ValidSessionTurnCredentialReplySubject reports whether reply is
// credential.session.turnreply.<pod>.<id>, with id one subject token.
func ValidSessionTurnCredentialReplySubject(pod, reply string) bool {
	id, ok := strings.CutPrefix(reply, SessionTurnCredentialReplyPrefix+pod+".")
	return ok && oneToken(pod) && oneToken(id)
}

// SessionTurnCredentialDue is the sessionTurnCredentialDue data part: the
// gateway would have minted this turn a session turn credential, but its pod
// did not run yet. Its presence is the whole signal; it carries nothing.
type SessionTurnCredentialDue struct{}

const sessionTurnCredentialDueKey = "sessionTurnCredentialDue"

// SessionTurnCredentialDuePart is the part.
func SessionTurnCredentialDuePart() Part {
	data, _ := json.Marshal(map[string]SessionTurnCredentialDue{sessionTurnCredentialDueKey: {}})
	return Part{Kind: "data", Data: data}
}

// SessionTurnCredentialDueOf reports whether parts carry the due part. It
// decodes strictly, as SessionTurnCredentialOf does: the part's object
// carries only the key and the key an empty object, and there is one such
// part. Anything else is an error, which the reader treats as no part.
func SessionTurnCredentialDueOf(parts []Part) (bool, error) {
	found := false
	for _, p := range parts {
		raw, ok := wrappedData(p, sessionTurnCredentialDueKey)
		if !ok {
			continue
		}
		if found {
			return false, errors.New("session turn credential due: more than one sessionTurnCredentialDue part")
		}
		var wrap map[string]json.RawMessage
		if err := json.Unmarshal(p.Data, &wrap); err != nil || len(wrap) != 1 {
			return false, errors.New("session turn credential due: the part carries more than the marker")
		}
		var d SessionTurnCredentialDue
		dec := json.NewDecoder(bytes.NewReader(raw))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&d); err != nil {
			return false, fmt.Errorf("session turn credential due: %w", err)
		}
		if dec.More() {
			return false, errors.New("session turn credential due: trailing data")
		}
		found = true
	}
	return found, nil
}

// ValidateSessionTurnCredentialToken holds a fetched token to
// SessionTurnCredentialPart's bounds: present, at most
// SessionTurnCredentialMaxBytes, and one compact JWT.
func ValidateSessionTurnCredentialToken(token string) error {
	return validateSessionTurnCredential(SessionTurnCredential{Token: token})
}

// SessionTurnCredentialAsk is a pod's ask: the task its current turn runs.
type SessionTurnCredentialAsk struct {
	Task string `json:"task"`
}

// SessionTurnCredentialAskMaxBytes bounds an ask on the wire.
const SessionTurnCredentialAskMaxBytes = 1024

// SessionTurnCredentialAnswer is the gateway's answer: the credential, or why
// there is none. Exactly one of Token and Refused is set. Retry marks a
// refusal that left the turn due, such as a pod the API does not show
// running yet: the worker asks again within its window. A refusal without it
// is final.
type SessionTurnCredentialAnswer struct {
	Token   string `json:"token,omitempty"`
	Refused string `json:"refused,omitempty"`
	Retry   bool   `json:"retry,omitempty"`
}

// SessionTurnCredentialRefusedMaxBytes bounds a refusal's reason.
const SessionTurnCredentialRefusedMaxBytes = 512

// sessionTurnCredentialAnswerFraming is the room an answer's JSON keys,
// quotes and retry flag take around the token or the reason.
const sessionTurnCredentialAnswerFraming = 64

// MarshalSessionTurnCredentialAsk encodes a, refusing an empty or odd task id.
func MarshalSessionTurnCredentialAsk(a SessionTurnCredentialAsk) ([]byte, error) {
	if !oneToken(a.Task) {
		return nil, fmt.Errorf("session turn credential ask: task %q is not one subject token", a.Task)
	}
	return json.Marshal(a)
}

// ParseSessionTurnCredentialAsk decodes an ask strictly.
func ParseSessionTurnCredentialAsk(data []byte) (SessionTurnCredentialAsk, error) {
	if len(data) > SessionTurnCredentialAskMaxBytes {
		return SessionTurnCredentialAsk{}, fmt.Errorf("session turn credential ask: %d bytes, at most %d", len(data), SessionTurnCredentialAskMaxBytes)
	}
	var a SessionTurnCredentialAsk
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&a); err != nil {
		return SessionTurnCredentialAsk{}, fmt.Errorf("session turn credential ask: %w", err)
	}
	if dec.More() {
		return SessionTurnCredentialAsk{}, errors.New("session turn credential ask: trailing data")
	}
	if !oneToken(a.Task) {
		return SessionTurnCredentialAsk{}, fmt.Errorf("session turn credential ask: task %q is not one subject token", a.Task)
	}
	return a, nil
}

// MarshalSessionTurnCredentialAnswer encodes an answer: a token that holds to
// SessionTurnCredentialPart's bounds, or a bounded refusal, never both.
func MarshalSessionTurnCredentialAnswer(a SessionTurnCredentialAnswer) ([]byte, error) {
	if err := validateSessionTurnCredentialAnswer(a); err != nil {
		return nil, err
	}
	return json.Marshal(a)
}

// ParseSessionTurnCredentialAnswer decodes an answer strictly.
func ParseSessionTurnCredentialAnswer(data []byte) (SessionTurnCredentialAnswer, error) {
	if len(data) > SessionTurnCredentialMaxBytes+SessionTurnCredentialRefusedMaxBytes+sessionTurnCredentialAnswerFraming {
		return SessionTurnCredentialAnswer{}, errors.New("session turn credential answer: too large")
	}
	var a SessionTurnCredentialAnswer
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&a); err != nil {
		return SessionTurnCredentialAnswer{}, fmt.Errorf("session turn credential answer: %w", err)
	}
	if dec.More() {
		return SessionTurnCredentialAnswer{}, errors.New("session turn credential answer: trailing data")
	}
	if err := validateSessionTurnCredentialAnswer(a); err != nil {
		return SessionTurnCredentialAnswer{}, err
	}
	return a, nil
}

func validateSessionTurnCredentialAnswer(a SessionTurnCredentialAnswer) error {
	switch {
	case a.Token != "" && a.Refused != "":
		return errors.New("session turn credential answer: both a token and a refusal")
	case a.Token == "" && a.Refused == "":
		return errors.New("session turn credential answer: neither a token nor a refusal")
	case a.Retry && a.Refused == "":
		return errors.New("session turn credential answer: a retry marks a refusal only")
	case a.Token != "":
		return validateSessionTurnCredential(SessionTurnCredential{Token: a.Token})
	case len(a.Refused) > SessionTurnCredentialRefusedMaxBytes:
		return fmt.Errorf("session turn credential answer: refusal of %d bytes, at most %d", len(a.Refused), SessionTurnCredentialRefusedMaxBytes)
	}
	return nil
}
