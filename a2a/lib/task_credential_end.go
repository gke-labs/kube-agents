package lib

import (
	"fmt"
	"time"
)

// The end of a task whose credential-proxy credential carries a write permit
// (taskcred.PermitVCSUnattendedWrite, taskcred.PermitVCSProposalCreate). The
// dispatcher publishes one record per such task on TaskCredentialEndSubject
// when it ends the task, and the broker's revocation process (a2a
// session-revocations) refuses that credential from then on, though it has
// not expired and its pod may still run.
//
// The shape is the session turn end's (SessionTurnEnd): core NATS, an end
// {jti, exp} or a heartbeat {heartbeat, source, term}, parsed strictly. The
// dispatcher publishes the heartbeat every SessionTurnEndHeartbeatInterval,
// with its pod name as the source and its process start time as the term.
const (
	// TaskCredentialEndSubject is outside a2a.* on purpose: no a2a.> grant
	// any principal holds can reach it, and the dispatcher is its one
	// writer.
	TaskCredentialEndSubject = "credential.task.end" // #nosec G101 -- a subject name, not a credential

	taskCredentialEndLabel = "task credential end" // #nosec G101 -- an error-message label, not a credential
)

// TaskCredentialEnd is the record: the credential's jti and its expiry in
// Unix seconds, after which nothing need remember it.
type TaskCredentialEnd struct {
	JTI string `json:"jti"`
	Exp int64  `json:"exp"`
}

// Validate refuses a record the subscriber could not act on.
func (e TaskCredentialEnd) Validate() error {
	return validateCredentialEnd(taskCredentialEndLabel, e.JTI, e.Exp)
}

// TaskCredentialEndHeartbeat is the dispatcher's heartbeat: when it was sent
// (Unix seconds), the replica that sent it (its pod name), and its term (the
// process start time in Unix nanoseconds). A change of source or term tells
// the subscriber another process publishes now, which it treats as a gap.
type TaskCredentialEndHeartbeat struct {
	At     int64  `json:"heartbeat"`
	Source string `json:"source"`
	Term   uint64 `json:"term"`
}

// Validate refuses a heartbeat the subscriber could not act on.
func (h TaskCredentialEndHeartbeat) Validate() error {
	return validateCredentialEndHeartbeat(taskCredentialEndLabel, h.At, h.Source)
}

// Publisher is the heartbeat's source and term as one string.
func (h TaskCredentialEndHeartbeat) Publisher() string {
	return fmt.Sprintf("%s/%d", h.Source, h.Term)
}

// TaskCredentialEndRecord is one message on TaskCredentialEndSubject:
// exactly one of a task's end and a heartbeat.
type TaskCredentialEndRecord struct {
	End       *TaskCredentialEnd
	Heartbeat *TaskCredentialEndHeartbeat
}

// ParseTaskCredentialEndRecord decodes and validates one message. Its keys
// must be exactly an end's (jti, exp) or a heartbeat's (heartbeat, source,
// term); anything else is malformed.
func ParseTaskCredentialEndRecord(data []byte) (TaskCredentialEndRecord, error) {
	end, hb, err := parseCredentialEndRecord[TaskCredentialEnd, TaskCredentialEndHeartbeat](data, taskCredentialEndLabel, "a task end's")
	if err != nil {
		return TaskCredentialEndRecord{}, err
	}
	return TaskCredentialEndRecord{End: end, Heartbeat: hb}, nil
}

// PublishTaskCredentialEnd publishes a task credential's end on core NATS
// and returns only once the server has it, as PublishSessionTurnEnd does.
func (c *Client) PublishTaskCredentialEnd(jti string, exp time.Time) error {
	rec := TaskCredentialEnd{JTI: jti, Exp: exp.Unix()}
	if err := rec.Validate(); err != nil {
		return err
	}
	if err := c.publishConfirmed(TaskCredentialEndSubject, rec); err != nil {
		return fmt.Errorf("task credential end for jti %q: %w", jti, err)
	}
	return nil
}

// PublishTaskCredentialEndHeartbeat publishes a heartbeat from source in
// term at now, and returns only once the server has it.
func (c *Client) PublishTaskCredentialEndHeartbeat(source string, term uint64, now time.Time) error {
	hb := TaskCredentialEndHeartbeat{At: now.Unix(), Source: source, Term: term}
	if err := hb.Validate(); err != nil {
		return err
	}
	if err := c.publishConfirmed(TaskCredentialEndSubject, hb); err != nil {
		return fmt.Errorf("task credential end heartbeat: %w", err)
	}
	return nil
}
