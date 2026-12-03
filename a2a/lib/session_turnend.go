package lib

import (
	"encoding/json"
	"fmt"
	"time"
)

// The end of a session turn that carried a session turn credential (#5624,
// Track 7). The gateway publishes one record per turn on SessionTurnEndSubject
// when the turn reaches a terminal state, and the broker's revocation process
// (a2a session-revocations) refuses that credential from then on, though it
// has not expired.
//
// Core NATS, not a stream: the subscriber keeps what it heard in memory and
// refuses every credential issued before its subscription was last confirmed,
// so a record it missed while away costs that turn's credential, not a
// replay.
const (
	// SessionTurnEndSubject is outside a2a.* on purpose: no a2a.> grant any
	// principal holds can reach it, and the gateway is its one writer.
	SessionTurnEndSubject = "credential.session.turnend"

	// SessionTurnEndMaxJTI bounds a record's jti. taskcred's jti is
	// jwt/v2's base32 hash of the claims (about 52 bytes); the bound is
	// room for a format change, not for a payload.
	SessionTurnEndMaxJTI = 128
)

// SessionTurnEnd is the record: the credential's jti and its expiry in Unix
// seconds, after which nothing need remember it.
type SessionTurnEnd struct {
	JTI string `json:"jti"`
	Exp int64  `json:"exp"`
}

// Validate refuses a record the subscriber could not act on.
func (e SessionTurnEnd) Validate() error {
	if e.JTI == "" || len(e.JTI) > SessionTurnEndMaxJTI {
		return fmt.Errorf("session turn end: jti is empty or longer than %d bytes", SessionTurnEndMaxJTI)
	}
	if e.Exp <= 0 {
		return fmt.Errorf("session turn end for jti %q: exp %d is not a Unix time", e.JTI, e.Exp)
	}
	return nil
}

// ParseSessionTurnEnd decodes and validates one record.
func ParseSessionTurnEnd(data []byte) (SessionTurnEnd, error) {
	var e SessionTurnEnd
	if err := json.Unmarshal(data, &e); err != nil {
		return SessionTurnEnd{}, fmt.Errorf("session turn end: %w", err)
	}
	return e, e.Validate()
}

// PublishSessionTurnEnd publishes a session turn's end on core NATS. It does
// not wait for the server: the publish is buffered, and through a reconnect
// too, so a caller on the relay path is never held by it.
func (c *Client) PublishSessionTurnEnd(jti string, exp time.Time) error {
	rec := SessionTurnEnd{JTI: jti, Exp: exp.Unix()}
	if err := rec.Validate(); err != nil {
		return err
	}
	body, err := json.Marshal(rec)
	if err != nil {
		return err
	}
	nc, _ := c.conn()
	if nc == nil {
		return fmt.Errorf("session turn end for jti %q: not connected", jti)
	}
	if err := nc.Publish(SessionTurnEndSubject, body); err != nil {
		return fmt.Errorf("session turn end for jti %q: %w", jti, err)
	}
	return nil
}
