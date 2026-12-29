package lib

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/nats-io/nats.go"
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

	// sessionTurnEndRefusal is how the server's permissions violation names
	// a refused publish on the subject.
	sessionTurnEndRefusal = `Publish to "` + SessionTurnEndSubject + `"`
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
	if h.At <= 0 {
		return fmt.Errorf("session turn end heartbeat: %d is not a Unix time", h.At)
	}
	if h.Source == "" || len(h.Source) > SessionTurnEndMaxSource {
		return fmt.Errorf("session turn end heartbeat: source is empty or longer than %d bytes", SessionTurnEndMaxSource)
	}
	return nil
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

var (
	sessionTurnEndKeys          = []string{"exp", "jti"}
	sessionTurnEndHeartbeatKeys = []string{"heartbeat", "source", "term"}
)

// ParseSessionTurnEndRecord decodes and validates one message. Its keys
// must be exactly a turn end's (jti, exp) or a heartbeat's (heartbeat,
// source, term); anything else is malformed.
func ParseSessionTurnEndRecord(data []byte) (SessionTurnEndRecord, error) {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(data, &fields); err != nil {
		return SessionTurnEndRecord{}, fmt.Errorf("session turn end: %w", err)
	}
	keys := make([]string, 0, len(fields))
	for k := range fields {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	switch {
	case slices.Equal(keys, sessionTurnEndKeys):
		var e SessionTurnEnd
		if err := decodeStrict(data, &e); err != nil {
			return SessionTurnEndRecord{}, fmt.Errorf("session turn end: %w", err)
		}
		if err := e.Validate(); err != nil {
			return SessionTurnEndRecord{}, err
		}
		return SessionTurnEndRecord{End: &e}, nil
	case slices.Equal(keys, sessionTurnEndHeartbeatKeys):
		var h SessionTurnEndHeartbeat
		if err := decodeStrict(data, &h); err != nil {
			return SessionTurnEndRecord{}, fmt.Errorf("session turn end heartbeat: %w", err)
		}
		if err := h.Validate(); err != nil {
			return SessionTurnEndRecord{}, err
		}
		return SessionTurnEndRecord{Heartbeat: &h}, nil
	}
	return SessionTurnEndRecord{}, fmt.Errorf("session turn end: keys %v are neither a turn end's %v nor a heartbeat's %v",
		keys, sessionTurnEndKeys, sessionTurnEndHeartbeatKeys)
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

func decodeStrict(data []byte, v any) error {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	return dec.Decode(v)
}

// PublishSessionTurnEnd publishes a session turn's end on core NATS and
// returns nil once the server has taken it, within the limit
// publishSessionTurnEndSubject states: not connected, no answer to the
// round trip within a short bound, the server refusing the publish, or
// other errors on the connection leaving the outcome unknown after
// sessionTurnEndPublishAttempts publishes, is an error, so the caller keeps
// the turn's mark and a later path tries again. A record the server took is
// not lost to a later disconnect of this client.
func (c *Client) PublishSessionTurnEnd(jti string, exp time.Time) error {
	rec := SessionTurnEnd{JTI: jti, Exp: exp.Unix()}
	if err := rec.Validate(); err != nil {
		return err
	}
	if err := c.publishSessionTurnEndSubject(rec); err != nil {
		return fmt.Errorf("session turn end for jti %q: %w", jti, err)
	}
	return nil
}

// PublishSessionTurnEndHeartbeat publishes a heartbeat from source in term
// at now, and returns nil once the server has taken it, as
// PublishSessionTurnEnd does.
func (c *Client) PublishSessionTurnEndHeartbeat(source string, term uint64, now time.Time) error {
	hb := SessionTurnEndHeartbeat{At: now.Unix(), Source: source, Term: term}
	if err := hb.Validate(); err != nil {
		return err
	}
	if err := c.publishSessionTurnEndSubject(hb); err != nil {
		return fmt.Errorf("session turn end heartbeat: %w", err)
	}
	return nil
}

// publishSessionTurnEndSubject publishes rec on SessionTurnEndSubject and
// waits for the server to answer a round trip sent behind it. The server
// answers the round trip whether it took the publish or refused it, and
// sends a refusal first, so the connection's last error is read once the
// answer is in.
//
// The connection holds one last error, and it stays set until the
// connection reconnects. One unchanged since before the publish says
// nothing of it: an older refusal does not outlive a grant the server has
// since reloaded. A new one that names this subject is the refusal (each
// is a new error value). Any other new one may have replaced a refusal of
// this publish, so the record is published again, up to
// sessionTurnEndPublishAttempts times; a record the subscriber hears twice
// is taken as it took the first. An error nats.go records as one shared
// value (a slow consumer, maximum subscriptions exceeded, a bad header on a
// received message) reads as unchanged when it recurs, so a refusal it
// replaced is not seen.
func (c *Client) publishSessionTurnEndSubject(rec any) error {
	body, err := json.Marshal(rec)
	if err != nil {
		return err
	}
	nc, _ := c.conn()
	if nc == nil || nc.Status() != nats.CONNECTED {
		// A publish now would sit in the reconnect buffer, and the caller
		// would take it for sent.
		return fmt.Errorf("not connected to the bus")
	}
	var last error
	for attempt := 0; attempt < sessionTurnEndPublishAttempts; attempt++ {
		before := nc.LastError()
		if err := nc.Publish(SessionTurnEndSubject, body); err != nil {
			return err
		}
		if err := nc.FlushTimeout(sessionTurnEndFlushTimeout); err != nil {
			return fmt.Errorf("not confirmed by the server: %w", err)
		}
		last = nc.LastError()
		if last == nil || last == before {
			return nil
		}
		if errors.Is(last, nats.ErrPermissionViolation) && strings.Contains(last.Error(), sessionTurnEndRefusal) {
			return fmt.Errorf("the bus refused the publish on %s: %w", SessionTurnEndSubject, last)
		}
	}
	return fmt.Errorf("the publish on %s could not be confirmed in %d attempts: another error reached the connection behind each, last: %v",
		SessionTurnEndSubject, sessionTurnEndPublishAttempts, last)
}
