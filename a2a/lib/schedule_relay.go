package lib

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"strings"
)

// The schedule tool's relay (cron epic #4685, piece 4). The credential broker
// relays a schedule tool call to the gateway as a core NATS request on
// ScheduleAskPrefix plus the calling worker's pod, with a reply subject under
// ScheduleReplyPrefix, and the gateway answers there. The broker asks as its
// one bus identity, "broker".
//
// A reply namespace of its own, not the broker's inbox, for the reason the
// turn credential's answer has one (SessionTurnCredentialReplyPrefix): no
// principal names another's inbox. Only the broker reads the namespace, and
// only the gateway writes it, so no pod reads an answer. NATS doesn't check
// a request's reply-to against the asker's grants, so the gateway's handler
// answers only a reply subject ValidScheduleReplySubject accepts, and refuses
// the ask otherwise. That way an ask can't steer the gateway's answer onto a
// subject its wider grants reach.
//
// Outside a2a.* on purpose, like SessionTurnEndSubject: no a2a.> grant any
// principal holds can reach either subject. The broker is the asks' one writer
// and the gateway their one reader.
const (
	// ScheduleAskPrefix is the asks' subject before the calling pod.
	ScheduleAskPrefix = "credential.schedule.ask."

	// ScheduleAskWildcard is every ask: the gateway's subscription and the
	// broker's publish grant.
	ScheduleAskWildcard = ScheduleAskPrefix + "*"

	// ScheduleReplyPrefix is the answers' namespace; the broker names one
	// subject under it per ask.
	ScheduleReplyPrefix = "credential.schedule.reply."

	// ScheduleReplyWildcard is every answer: the broker's subscription and
	// the gateway's publish grant.
	ScheduleReplyWildcard = ScheduleReplyPrefix + ">"
)

// ScheduleAskSubject is where the broker relays pod's call.
func ScheduleAskSubject(pod string) string {
	return ScheduleAskPrefix + pod
}

// ScheduleReplySubject is where the gateway answers the ask with id, which
// the broker names per ask.
func ScheduleReplySubject(id string) string {
	return ScheduleReplyPrefix + id
}

// ParseScheduleAskSubject returns the pod of credential.schedule.ask.<pod>.
func ParseScheduleAskSubject(subject string) (string, error) {
	pod, ok := strings.CutPrefix(subject, ScheduleAskPrefix)
	if !ok || !oneToken(pod) {
		return "", fmt.Errorf("%q is not %s<pod>", subject, ScheduleAskPrefix)
	}
	return pod, nil
}

// ValidScheduleReplySubject reports whether reply is
// credential.schedule.reply.<id>, with id one subject token: the only reply
// subject the gateway answers a schedule ask on.
func ValidScheduleReplySubject(reply string) bool {
	id, ok := strings.CutPrefix(reply, ScheduleReplyPrefix)
	return ok && oneToken(id)
}

// ScheduleAsk is one relayed schedule tool call: the caller's credential as
// the broker received it, and the call's action and arguments. The gateway
// verifies the credential itself; the broker's word on it counts for nothing.
type ScheduleAsk struct {
	Credential string          `json:"credential"`
	Action     string          `json:"action"`
	Arguments  json.RawMessage `json:"arguments,omitempty"`
}

// ScheduleAnswer is the gateway's answer to a ScheduleAsk: a Code from the
// list below, a plain Text the tool shows the agent, and on success the
// action's Result.
type ScheduleAnswer struct {
	Code   string          `json:"code"`
	Text   string          `json:"text"`
	Result json.RawMessage `json:"result,omitempty"`
}

// The answer codes. Every code but ScheduleCodeOK is a refusal, and the tool
// answers it as an error result.
const (
	ScheduleCodeOK                  = "ok"
	ScheduleCodeNotAvailable        = "not_available"
	ScheduleCodeConfirmNotAvailable = "confirm_not_available"
	ScheduleCodeRefused             = "refused"
	ScheduleCodeNotFound            = "not_found"
	ScheduleCodeInvalid             = "invalid"
)

// MaxScheduleAskBytes bounds one ask on the bus, the broker's request size
// limit's order.
const MaxScheduleAskBytes = 64 << 10

// ParseScheduleAsk reads an ask, refusing anything over MaxScheduleAskBytes,
// unknown fields, anything after the one JSON value, or an empty credential
// or action.
func ParseScheduleAsk(data []byte) (ScheduleAsk, error) {
	var ask ScheduleAsk
	if len(data) > MaxScheduleAskBytes {
		return ask, fmt.Errorf("the ask is %d bytes, over %d", len(data), MaxScheduleAskBytes)
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&ask); err != nil {
		return ScheduleAsk{}, fmt.Errorf("the ask: %w", err)
	}
	if _, err := dec.Token(); err != io.EOF {
		return ScheduleAsk{}, fmt.Errorf("the ask has data after its one JSON value")
	}
	if ask.Credential == "" || ask.Action == "" {
		return ScheduleAsk{}, fmt.Errorf("the ask needs a credential and an action")
	}
	return ask, nil
}
