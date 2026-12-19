package lib

import (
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
//
// The leading gateway also publishes a heartbeat on the same subject every
// SessionTurnEndHeartbeatInterval. The subscriber refuses every credential
// while it has heard none for SessionTurnEndHeartbeatStale, so a connection
// that looks live but delivers nothing (a half-open socket, a cut route
// between bus servers) cannot hide a turn's end from it.
const (
	// SessionTurnEndSubject is outside a2a.* on purpose: no a2a.> grant any
	// principal holds can reach it, and the gateway is its one writer.
	SessionTurnEndSubject = "credential.session.turnend"

	// SessionTurnEndMaxJTI bounds a record's jti. taskcred's jti is
	// jwt/v2's base32 hash of the claims (about 52 bytes); the bound is
	// room for a format change, not for a payload.
	SessionTurnEndMaxJTI = 128

	// SessionTurnEndMaxSource bounds a heartbeat's source, a pod name.
	SessionTurnEndMaxSource = 253

	// SessionTurnEndHeartbeatInterval paces the gateway's heartbeats.
	SessionTurnEndHeartbeatInterval = 5 * time.Second

	// SessionTurnEndHeartbeatStale is how long the subscriber goes without
	// a heartbeat before it refuses every credential: three intervals, so
	// one late or lost heartbeat does not refuse anything.
	SessionTurnEndHeartbeatStale = 3 * SessionTurnEndHeartbeatInterval

	// sessionTurnEndFlushTimeout bounds the round trip sent behind each
	// publish of a record.
	sessionTurnEndFlushTimeout = 2 * time.Second

	// sessionTurnEndPublishAttempts bounds how often one record is
	// published while other errors on the connection keep its outcome
	// unknown: at the flush timeout each, under
	// SessionTurnEndHeartbeatStale in all.
	sessionTurnEndPublishAttempts = 3
)

// SessionTurnEnd is the record: the credential's jti and its expiry in Unix
// seconds, after which nothing need remember it.
type SessionTurnEnd struct {
	JTI string `json:"jti"`
	Exp int64  `json:"exp"`
}

// Validate refuses a record the subscriber could not act on.
func (e SessionTurnEnd) Validate() error {
	return validateCredentialEnd(sessionTurnEndLabel, e.JTI, e.Exp)
}

// SessionTurnEndHeartbeat is the leading gateway's heartbeat: when it was
// sent (Unix seconds), the replica that sent it (its pod name), and the
// gateway term that replica leads in. A change of source or term tells the
// subscriber another publisher took over, which it treats as a gap.
type SessionTurnEndHeartbeat struct {
	At     int64  `json:"heartbeat"`
	Source string `json:"source"`
	Term   uint64 `json:"term"`
}

// Validate refuses a heartbeat the subscriber could not act on.
func (h SessionTurnEndHeartbeat) Validate() error {
	return validateCredentialEndHeartbeat(sessionTurnEndLabel, h.At, h.Source)
}

// Publisher is the heartbeat's source and term as one string, which changes
// whenever another replica, or another term, publishes.
func (h SessionTurnEndHeartbeat) Publisher() string {
	return fmt.Sprintf("%s/%d", h.Source, h.Term)
}

// SessionTurnEndRecord is one message on SessionTurnEndSubject: exactly one
// of a turn's end and a heartbeat.
type SessionTurnEndRecord struct {
	End       *SessionTurnEnd
	Heartbeat *SessionTurnEndHeartbeat
}

const sessionTurnEndLabel = "session turn end"

// ParseSessionTurnEndRecord decodes and validates one message. Its keys
// must be exactly a turn end's (jti, exp) or a heartbeat's (heartbeat,
// source, term); anything else is malformed.
func ParseSessionTurnEndRecord(data []byte) (SessionTurnEndRecord, error) {
	end, hb, err := parseCredentialEndRecord[SessionTurnEnd, SessionTurnEndHeartbeat](data, sessionTurnEndLabel, "a turn end's")
	if err != nil {
		return SessionTurnEndRecord{}, err
	}
	return SessionTurnEndRecord{End: end, Heartbeat: hb}, nil
}

// ParseSessionTurnEnd decodes and validates one turn end; a heartbeat, or
// anything else, is an error.
func ParseSessionTurnEnd(data []byte) (SessionTurnEnd, error) {
	rec, err := ParseSessionTurnEndRecord(data)
	if err != nil {
		return SessionTurnEnd{}, err
	}
	if rec.End == nil {
		return SessionTurnEnd{}, fmt.Errorf("session turn end: the record is a heartbeat")
	}
	return *rec.End, nil
}

// PublishSessionTurnEnd publishes a session turn's end on core NATS and
// returns nil once the server has taken it, within the limit
// publishConfirmed states: not connected, no answer to the round trip
// within a short bound, the server refusing the publish, or other errors on
// the connection leaving the outcome unknown after
// sessionTurnEndPublishAttempts publishes, is an error, so the caller keeps
// the turn's mark and a later path tries again. A record the server took is
// not lost to a later disconnect of this client.
func (c *Client) PublishSessionTurnEnd(jti string, exp time.Time) error {
	rec := SessionTurnEnd{JTI: jti, Exp: exp.Unix()}
	if err := rec.Validate(); err != nil {
		return err
	}
	if err := c.publishConfirmed(SessionTurnEndSubject, rec); err != nil {
		return fmt.Errorf("session turn end for jti %q: %w", jti, err)
	}
	return nil
}

// PublishSessionTurnEndHeartbeat publishes a heartbeat from source in term
// at now, and returns only once the server has it, as PublishSessionTurnEnd
// does.
func (c *Client) PublishSessionTurnEndHeartbeat(source string, term uint64, now time.Time) error {
	hb := SessionTurnEndHeartbeat{At: now.Unix(), Source: source, Term: term}
	if err := hb.Validate(); err != nil {
		return err
	}
	if err := c.publishConfirmed(SessionTurnEndSubject, hb); err != nil {
		return fmt.Errorf("session turn end heartbeat: %w", err)
	}
	return nil
}
