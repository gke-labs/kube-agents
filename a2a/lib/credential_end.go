package lib

import (
	"bytes"
	"encoding/json"
	"fmt"
	"slices"

	"github.com/nats-io/nats.go"
)

// The shared shape of the credential end subjects (SessionTurnEndSubject,
// TaskCredentialEndSubject): each message is exactly one of an end {jti, exp}
// and a heartbeat {heartbeat, source, term}, parsed strictly, published on
// core NATS and confirmed by a round trip. label names the subject's records
// in every error ("session turn end", "task credential end").

var (
	credentialEndKeys          = []string{"exp", "jti"}
	credentialEndHeartbeatKeys = []string{"heartbeat", "source", "term"}
)

// validateCredentialEnd refuses an end with an empty or oversized jti or an
// exp that is not a Unix time.
func validateCredentialEnd(label, jti string, exp int64) error {
	if jti == "" || len(jti) > SessionTurnEndMaxJTI {
		return fmt.Errorf("%s: jti is empty or longer than %d bytes", label, SessionTurnEndMaxJTI)
	}
	if exp <= 0 {
		return fmt.Errorf("%s for jti %q: exp %d is not a Unix time", label, jti, exp)
	}
	return nil
}

// validateCredentialEndHeartbeat refuses a heartbeat whose time is not a
// Unix time or whose source is empty or oversized.
func validateCredentialEndHeartbeat(label string, at int64, source string) error {
	if at <= 0 {
		return fmt.Errorf("%s heartbeat: %d is not a Unix time", label, at)
	}
	if source == "" || len(source) > SessionTurnEndMaxSource {
		return fmt.Errorf("%s heartbeat: source is empty or longer than %d bytes", label, SessionTurnEndMaxSource)
	}
	return nil
}

type validator interface{ Validate() error }

// parseCredentialEndRecord decodes and validates one message as an end E or
// a heartbeat H, exactly one of which it returns. Its keys must be exactly
// an end's (jti, exp) or a heartbeat's (heartbeat, source, term); anything
// else is malformed. endNoun names an end in the error for other keys.
func parseCredentialEndRecord[E validator, H validator](data []byte, label, endNoun string) (*E, *H, error) {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(data, &fields); err != nil {
		return nil, nil, fmt.Errorf("%s: %w", label, err)
	}
	keys := make([]string, 0, len(fields))
	for k := range fields {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	switch {
	case slices.Equal(keys, credentialEndKeys):
		var e E
		if err := decodeStrict(data, &e); err != nil {
			return nil, nil, fmt.Errorf("%s: %w", label, err)
		}
		if err := e.Validate(); err != nil {
			return nil, nil, err
		}
		return &e, nil, nil
	case slices.Equal(keys, credentialEndHeartbeatKeys):
		var h H
		if err := decodeStrict(data, &h); err != nil {
			return nil, nil, fmt.Errorf("%s heartbeat: %w", label, err)
		}
		if err := h.Validate(); err != nil {
			return nil, nil, err
		}
		return nil, &h, nil
	}
	return nil, nil, fmt.Errorf("%s: keys %v are neither %s %v nor a heartbeat's %v",
		label, keys, endNoun, credentialEndKeys, credentialEndHeartbeatKeys)
}

func decodeStrict(data []byte, v any) error {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	return dec.Decode(v)
}

// publishConfirmed publishes rec on subject and waits for the server to
// answer a round trip sent behind it, which it answers only after it has
// processed the publish.
func (c *Client) publishConfirmed(subject string, rec any) error {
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
	if err := nc.Publish(subject, body); err != nil {
		return err
	}
	if err := nc.FlushTimeout(sessionTurnEndFlushTimeout); err != nil {
		return fmt.Errorf("not confirmed by the server: %w", err)
	}
	return nil
}
