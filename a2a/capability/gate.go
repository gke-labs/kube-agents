package capability

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"sync"
	"time"
	"unicode/utf8"
)

// The signed-since gate (#9150 step 2). Above a recorded sequence of the cap
// bucket, an entry with no signature is refused; at or below it, an unsigned
// entry is accepted as before and ages out with the bucket's max age. A bad
// signature is refused whatever the gate (signing.go).
//
// The operator records the gate in a ConfigMap and mounts it into the
// verifier as a file (EnvCapGateFile). The verifier re-reads it every
// gatePollInterval, so a new gate or a drop reaches it without a roll. The
// rules, stated once:
//
//   - A drop is an explicit record ({"dropped": true, "reason": "..."}),
//     never a missing file.
//   - A verifier that has read a valid file keeps what it read when the file
//     goes missing, empty or unreadable, and alerts on every re-read that
//     fails (ALERT verifier_cap_gate_unreadable, and the file-missing gauge
//     at 1). Only a valid file changes the gate: a new gate, or a drop.
//   - A verifier that has never read a valid file has no gate (fail-open):
//     an install whose operator records none, or a process started while
//     the file is missing. What a verifier has read lives in the process, so
//     a pod restarted while the file is missing starts open.
//   - The gate holds only within the bucket it was recorded for: while its
//     bucketCreated equals the created time the bucket's config check last
//     read, to the second (an RFC 3339 time of any precision; the bus
//     reports nanoseconds and a Kubernetes time keeps seconds). A recreated
//     bucket voids it at once. One recreated within the same second keeps
//     it, which can only accept an unsigned entry, never refuse a signed
//     one: the new bucket's sequences start again at 1.
//
// With no file at all, the verifier behaves exactly as before.

// EnvCapGateFile names the env var carrying the gate file's path. The
// operator sets it on the verifier beside the mount; unset means no gate.
const EnvCapGateFile = "A2A_CAP_GATE_FILE"

// RuleUnsignedAboveGate is the refusal of an unsigned entry written after
// the gate's sequence.
const RuleUnsignedAboveGate = "the entry is unsigned and was written after the bucket's signed-since sequence"

// gatePollInterval is how often the gate file is re-read: the kubelet itself
// takes up to a minute to update a ConfigMap mount, as for the tiers file.
const gatePollInterval = 30 * time.Second

// gateReasonMax bounds a drop's reason on its way into the log.
const gateReasonMax = 200

// GateRecord is one valid gate file: either a gate (Sequence above zero,
// within the bucket created at BucketCreated) or a drop.
type GateRecord struct {
	Dropped         bool
	Reason          string
	BucketCreated   time.Time
	Sequence        uint64
	GatewayTemplate string
}

// ParseGateFile parses the gate file: one JSON object, no unknown members,
// nothing after it. A gate names a sequence above zero and the bucket's
// created time; a drop sets dropped and names nothing else but a reason.
func ParseGateFile(raw []byte) (GateRecord, error) {
	var f struct {
		BucketCreated   *time.Time `json:"bucketCreated"`
		Sequence        uint64     `json:"sequence"`
		GatewayTemplate string     `json:"gatewayTemplate"`
		Dropped         bool       `json:"dropped"`
		Reason          string     `json:"reason"`
	}
	if err := gateKeysExact(raw); err != nil {
		return GateRecord{}, err
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&f); err != nil {
		return GateRecord{}, fmt.Errorf("gate file: %w", err)
	}
	if err := dec.Decode(&struct{}{}); !errors.Is(err, io.EOF) {
		return GateRecord{}, errors.New("gate file: data after the gate object")
	}
	if f.Dropped {
		if f.Sequence != 0 || f.BucketCreated != nil || f.GatewayTemplate != "" {
			return GateRecord{}, errors.New("gate file: a drop that also names a gate")
		}
		return GateRecord{Dropped: true, Reason: f.Reason}, nil
	}
	if f.Sequence == 0 {
		return GateRecord{}, errors.New("gate file: no sequence")
	}
	if f.BucketCreated == nil || f.BucketCreated.IsZero() {
		return GateRecord{}, errors.New("gate file: no bucketCreated")
	}
	if f.Reason != "" {
		return GateRecord{}, errors.New("gate file: a gate with a drop's reason")
	}
	return GateRecord{BucketCreated: *f.BucketCreated, Sequence: f.Sequence, GatewayTemplate: f.GatewayTemplate}, nil
}

// gateMembers are the gate file's members, spelled exactly.
var gateMembers = map[string]bool{"bucketCreated": true, "sequence": true, "gatewayTemplate": true, "dropped": true, "reason": true}

// gateKeysExact refuses a top-level member that isn't one of gateMembers
// in its exact spelling, or that appears twice: json.Unmarshal would match
// a member case-insensitively and let the last of two win, so a file could
// mean something other than it reads.
func gateKeysExact(raw []byte) error {
	var members map[string]json.RawMessage
	if err := json.Unmarshal(raw, &members); err != nil {
		return fmt.Errorf("gate file: %w", err)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	if _, err := dec.Token(); err != nil {
		return fmt.Errorf("gate file: %w", err)
	}
	seen := map[string]bool{}
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return fmt.Errorf("gate file: %w", err)
		}
		name, _ := tok.(string)
		if !gateMembers[name] {
			return fmt.Errorf("gate file: unknown member %q", name)
		}
		if seen[name] {
			return fmt.Errorf("gate file: member %q twice", name)
		}
		seen[name] = true
		var skip json.RawMessage
		if err := dec.Decode(&skip); err != nil {
			return fmt.Errorf("gate file: %w", err)
		}
		if string(bytes.TrimSpace(skip)) == "null" {
			return fmt.Errorf("gate file: member %q is null", name)
		}
	}
	return nil
}

// SignedSinceGate is the verifier's gate: the last valid record it read, and
// whether the file is readable now. The zero value, and a nil one, hold no
// gate.
type SignedSinceGate struct {
	// BucketCreated returns the cap bucket's created time as the bucket's
	// config check last read it, zero when unknown. A gate recorded for any
	// other time is void. Nil voids every gate.
	BucketCreated func() time.Time

	mu      sync.Mutex
	seen    bool
	rec     GateRecord
	missing bool
	// logged is the effective state last logged, and changed when it last
	// changed.
	logged  gateState
	changed time.Time
	// badErr is the last read error logged for a file never read, so a
	// bad file at start is logged once, not every read.
	badErr string
}

// gateState is what the gate means at one moment, for the log and the
// change time.
type gateState struct {
	sequence uint64 // 0 when no gate holds
	dropped  bool
	reason   string
	voided   bool
	created  time.Time // the bucket's, when voided
}

// sameSecond compares two created times to the second.
func sameSecond(a, b time.Time) bool {
	return a.Truncate(time.Second).Equal(b.Truncate(time.Second))
}

// effective is the gate in force: its sequence, or 0 with why not.
func (g *SignedSinceGate) effective() gateState {
	if !g.seen {
		return gateState{}
	}
	if g.rec.Dropped {
		return gateState{dropped: true, reason: g.rec.Reason}
	}
	var created time.Time
	if g.BucketCreated != nil {
		created = g.BucketCreated()
	}
	if created.IsZero() || !sameSecond(created, g.rec.BucketCreated) {
		return gateState{voided: true, created: created}
	}
	return gateState{sequence: g.rec.Sequence}
}

// RefusesUnsigned reports whether an unsigned entry at revision is refused:
// a gate holds and revision is above its sequence.
func (g *SignedSinceGate) RefusesUnsigned(revision uint64) bool {
	if g == nil {
		return false
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	s := g.effective()
	return s.sequence != 0 && revision > s.sequence
}

// Sequence is the gate in force, 0 when none.
func (g *SignedSinceGate) Sequence() uint64 {
	if g == nil {
		return 0
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.effective().sequence
}

// FileMissing reports whether the last read of a file once read found it
// missing, empty or unreadable.
func (g *SignedSinceGate) FileMissing() bool {
	if g == nil {
		return false
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.missing
}

// ChangedAt is when the gate in force last changed, zero if never.
func (g *SignedSinceGate) ChangedAt() time.Time {
	if g == nil {
		return time.Time{}
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.changed
}

// Read reads the file at path once and applies it under the rules above,
// then logs the gate in force if it changed. now stamps a change.
func (g *SignedSinceGate) Read(path string, now time.Time, log *slog.Logger) {
	raw, err := os.ReadFile(path) // #nosec G304 -- the operator-rendered gate mount
	var rec GateRecord
	if err == nil {
		if len(bytes.TrimSpace(raw)) == 0 {
			err = errors.New("gate file: empty")
		} else {
			rec, err = ParseGateFile(raw)
		}
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if err != nil {
		switch {
		case g.seen && g.effective().sequence != 0:
			g.missing = true
			log.Error("ALERT verifier_cap_gate_unreadable: the signed-since gate file is missing, empty or unreadable; "+
				"keeping the gate last read. Only the operator writes it, and it never deletes it: check the ConfigMap and the operator",
				"path", path, "err", err, "sequence", g.effective().sequence)
		case g.seen:
			// What is kept holds no gate (a drop, or one void), so
			// nothing is enforced on a stale record: a warning, not an
			// alert.
			g.missing = true
			log.Warn("the signed-since gate file is missing, empty or unreadable; keeping the last record read, which holds no gate",
				"path", path, "err", err)
		case !errors.Is(err, os.ErrNotExist) && err.Error() != g.badErr:
			// A file present but never valid: no gate holds, as with
			// none, but say so once, or a bad record looks like no record.
			g.badErr = err.Error()
			log.Warn("the signed-since gate file is present but not a valid record; no gate holds until it is",
				"path", path, "err", err)
		}
		g.logChange(now, log)
		return
	}
	first := !g.seen
	g.seen, g.rec, g.missing, g.badErr = true, rec, false, ""
	if first && rec.Dropped {
		// A drop already on disk when the process starts is not news.
		g.logged, g.changed = g.effective(), now
		log.Info("the signed-since gate file records a drop; no gate holds", "reason", clipReason(rec.Reason))
		return
	}
	g.logChange(now, log)
}

// logChange logs the gate in force when it differs from the one last
// logged, and stamps the change. Called with mu held.
func (g *SignedSinceGate) logChange(now time.Time, log *slog.Logger) {
	s := g.effective()
	if s == g.logged {
		return
	}
	prev := g.logged
	g.logged, g.changed = s, now
	switch {
	case s.sequence != 0 && prev.sequence == 0:
		log.Info("the signed-since gate is set: unsigned capability entries written after it are refused",
			"sequence", s.sequence, "at", now)
	case s.sequence != 0:
		log.Info("the signed-since gate moved", "sequence", s.sequence, "previous", prev.sequence, "at", now)
	case s.dropped:
		log.Warn("the signed-since gate is dropped: unsigned capability entries are accepted again",
			"reason", clipReason(s.reason), "previous", prev.sequence, "at", now)
	case s.voided:
		log.Warn("the signed-since gate is void: the cap bucket's created time is not the one it was recorded for (recreated since, or not yet read); unsigned entries are accepted until a new gate is recorded",
			"previous", prev.sequence, "recorded_for", g.rec.BucketCreated, "bucket_created", s.created, "at", now)
	}
}

func clipReason(s string) string {
	if len(s) <= gateReasonMax {
		return s
	}
	cut := gateReasonMax
	for cut > 0 && !utf8.RuneStart(s[cut]) {
		cut--
	}
	return s[:cut]
}

// Watch re-reads path every interval until ctx ends. Each read also
// re-checks the gate in force for the log and the change time: a recreated
// bucket voids the gate at once for refusals and the sequence gauge, and in
// the log and the change time at the next read.
func (g *SignedSinceGate) Watch(ctx context.Context, path string, interval time.Duration, log *slog.Logger) {
	t := time.NewTicker(interval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case now := <-t.C:
			g.Read(path, now, log)
		}
	}
}

// StartGateFile reads the gate file named by EnvCapGateFile, synchronously
// so the first request sees it, then watches it until ctx ends. Unset, no
// gate is ever read.
func (g *SignedSinceGate) StartGateFile(ctx context.Context, getenv func(string) string, log *slog.Logger) {
	path := getenv(EnvCapGateFile)
	if path == "" {
		return
	}
	g.Read(path, time.Now(), log)
	go g.Watch(ctx, path, gatePollInterval, log)
}
