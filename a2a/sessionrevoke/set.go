// Package sessionrevoke keeps the session turn credentials whose turns have
// ended (#5624, Track 7) and answers the broker's question about one: may
// this credential still be honoured?
//
// The gateway publishes a turn's end on lib.SessionTurnEndSubject (core
// NATS). This package subscribes, remembers each ended credential's jti until
// the credential would have expired anyway, and serves the answer on a unix
// socket inside the credential-proxy container (Server). A credential is good
// only while the subscription is live, only if it was issued at or after the
// moment the subscription was last confirmed (anything earlier may have
// ended while nobody was listening), only if its jti is not remembered as
// ended, only while the gateway's heartbeat keeps arriving on the same
// subject, and only while nothing has been dropped for want of room.
//
// The dispatcher publishes the end of a task whose credential-proxy
// credential carries a write permit on lib.TaskCredentialEndSubject, with a
// heartbeat of its own. A second set (NewTaskSet) holds those under the same
// rules, and the check API answers for it under kind=task. The two sets
// share the connection, so a disconnect is a gap in both; a slow-consumer
// drop on one subscription, a missing or stale heartbeat, or a new
// publisher is a gap only in the set whose subject it is on.
package sessionrevoke

import (
	"fmt"
	"math"
	"strings"
	"sync"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

const (
	// turnEndsPerSecond is the sustained rate of session turn ends the set
	// is sized for. An entry lives at most the credential lifetime ceiling
	// plus twice the clock skew (Set.Add clamps it there), so the most
	// entries the set can need at that rate is the rate times that horizon:
	// 86,640 at the 6h default, a few MB of jti strings. One install's session
	// turns end far below 4 a second; a sustained rate above it is not a
	// workload this set should grow for.
	turnEndsPerSecond = 4

	// minCap and maxCap bound the derived cap: a short ceiling still holds
	// a burst, and the 7-day ceiling the lifetime parser allows does not
	// make a set that could hold tens of millions of entries.
	minCap = 1024
	maxCap = 1 << 20
)

// EnvMaxLifetime is the credential lifetime ceiling the broker holds a
// session credential to, as the operator renders it on the broker.
const EnvMaxLifetime = "A2A_TASK_CREDENTIAL_MAX_LIFETIME" // #nosec G101 -- an env var name, not a credential

// maxMaxLifetime is the ceiling on EnvMaxLifetime, authcallout's and the
// broker's (task_credential.MAX_MAX_LIFETIME_SECONDS).
const maxMaxLifetime = 7 * 24 * time.Hour

// ParseMaxLifetime reads EnvMaxLifetime as authcallout.ParseTaskCredentialMaxLifetime
// does: blank is (0, nil), the default; anything else must be a positive Go
// duration no greater than 7 days.
func ParseMaxLifetime(raw string) (time.Duration, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return 0, nil
	}
	d, err := time.ParseDuration(raw)
	if err != nil {
		return 0, fmt.Errorf("%s=%q is not a Go duration: %w", EnvMaxLifetime, raw, err)
	}
	if d <= 0 || d > maxMaxLifetime {
		return 0, fmt.Errorf("%s=%q is not positive or is above the %s ceiling", EnvMaxLifetime, raw, maxMaxLifetime)
	}
	return d, nil
}

// CapFor is the entry cap for a credential lifetime ceiling: turnEndsPerSecond
// times the longest an entry is kept (maxLifetime plus twice taskcred.Skew,
// Set.Add), within [minCap, maxCap].
func CapFor(maxLifetime time.Duration) int {
	if maxLifetime <= 0 {
		maxLifetime = taskcred.DefaultMaxLifetime
	}
	n := math.Ceil((maxLifetime + 2*taskcred.Skew).Seconds()) * turnEndsPerSecond
	switch {
	case n < minCap:
		return minCap
	case n > maxCap:
		return maxCap
	}
	return int(n)
}

// setKind names what a Set holds, in its errors and refusals.
type setKind struct {
	// ends is the subject's records ("session turn ends"), publisher the
	// one process that publishes them ("gateway"), credential what a
	// refusal refuses ("session credential"), and ended the reason an
	// ended jti is refused.
	ends, publisher, credential, ended string
}

var (
	sessionKind = setKind{
		ends:       "session turn ends",
		publisher:  "gateway",
		credential: "session credential",
		ended:      "its turn has ended",
	}
	taskKind = setKind{ // #nosec G101 -- log and refusal wording, not a credential
		ends:       "task credential ends",
		publisher:  "dispatcher",
		credential: "task credential",
		ended:      "its task has ended",
	}
)

// Set is the ended credentials and the subscription's state. Safe for
// concurrent use. NewSet holds session turn ends (lib.SessionTurnEndSubject),
// NewTaskSet task credential ends (lib.TaskCredentialEndSubject); the rules
// are the same for both, each set with its own heartbeat and its own
// confirmed-since time.
type Set struct {
	kind        setKind
	mu          sync.Mutex
	now         func() time.Time
	maxLifetime time.Duration
	cap         int

	// revoked maps an ended credential's jti to the Unix second after
	// which it is forgotten: its exp, clamped to now plus maxLifetime plus
	// taskcred.Skew when the record arrived (the broker takes an exp up to
	// iat plus the ceiling plus the skew), plus taskcred.Skew again, the
	// allowance the broker gives an expiry.
	revoked map[string]int64
	// overflowUntil is set when an end arrives with the set full and is
	// dropped: every credential is refused until this Unix second, the
	// latest forget time of anything dropped, since a dropped jti is one
	// the set can no longer refuse by name.
	overflowUntil int64

	connected      bool
	connectedSince time.Time
	// epoch counts disconnects, so a confirmation that started before one
	// cannot mark the subscription live after it (Confirm).
	epoch uint64

	// heartbeatSeen is whether a heartbeat has arrived since the
	// subscription was last confirmed, lastHeartbeat when the latest did
	// (this process's clock), and publisher the source and term it came
	// from (lib.SessionTurnEndHeartbeat.Publisher).
	heartbeatSeen bool
	lastHeartbeat time.Time
	publisher     string
}

// NewSet is an empty set, not connected, for credentials whose lifetime is
// at most maxLifetime (0 is taskcred.DefaultMaxLifetime). now is the clock (nil
// is time.Now).
func NewSet(maxLifetime time.Duration, now func() time.Time) *Set {
	if maxLifetime <= 0 {
		maxLifetime = taskcred.DefaultMaxLifetime
	}
	if now == nil {
		now = time.Now
	}
	return &Set{kind: sessionKind, now: now, maxLifetime: maxLifetime, cap: CapFor(maxLifetime), revoked: map[string]int64{}}
}

// NewTaskSet is NewSet for task credential ends: the ends of tasks whose
// credential-proxy credential carries a write permit, which the dispatcher
// publishes with its own heartbeat (lib.TaskCredentialEndSubject).
func NewTaskSet(maxLifetime time.Duration, now func() time.Time) *Set {
	s := NewSet(maxLifetime, now)
	s.kind = taskKind
	return s
}

// Cap is the set's entry cap.
func (s *Set) Cap() int { return s.cap }

// Len is how many ended credentials the set holds.
func (s *Set) Len() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.revoked)
}

// Add records a turn's end. An end whose credential is already past its
// expiry and the skew is not kept: the broker refuses that credential
// anyway. With the set full it prunes first, and an end that still does not
// fit is dropped and every credential refused until the dropped one would
// have expired (overflowUntil).
func (s *Set) Add(e lib.SessionTurnEnd) error {
	if err := e.Validate(); err != nil {
		return err
	}
	return s.add(e.JTI, e.Exp)
}

// AddTaskEnd is Add for a task credential's end.
func (s *Set) AddTaskEnd(e lib.TaskCredentialEnd) error {
	if err := e.Validate(); err != nil {
		return err
	}
	return s.add(e.JTI, e.Exp)
}

func (s *Set) add(jti string, exp int64) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := s.now()
	if limit := now.Add(s.maxLifetime + taskcred.Skew).Unix(); exp > limit {
		exp = limit
	}
	forget := exp + int64(taskcred.Skew/time.Second)
	if forget < now.Unix() {
		return nil
	}
	if old, ok := s.revoked[jti]; ok {
		if forget > old {
			s.revoked[jti] = forget
		}
		return nil
	}
	if len(s.revoked) >= s.cap {
		s.pruneLocked(now)
	}
	if len(s.revoked) >= s.cap {
		if forget > s.overflowUntil {
			s.overflowUntil = forget
		}
		return fmt.Errorf("the revocation set is full (%d entries): every %s is refused until %s",
			s.cap, s.kind.credential, time.Unix(s.overflowUntil, 0).UTC().Format(time.RFC3339))
	}
	s.revoked[jti] = forget
	return nil
}

// Prune forgets every end whose credential has expired, and returns how
// many it forgot.
func (s *Set) Prune() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.pruneLocked(s.now())
}

func (s *Set) pruneLocked(now time.Time) int {
	n := 0
	cutoff := now.Unix()
	for jti, forget := range s.revoked {
		if forget < cutoff {
			delete(s.revoked, jti)
			n++
		}
	}
	return n
}

// Disconnected marks the subscription down: every credential is refused
// until a confirmation after this one (Confirm). It returns the new epoch.
func (s *Set) Disconnected() uint64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.connected = false
	s.epoch++
	s.heartbeatSeen = false
	s.publisher = ""
	return s.epoch
}

// Epoch is the current disconnect count, which a confirmation captures
// before its round trip.
func (s *Set) Epoch() uint64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.epoch
}

// Confirm marks the subscription live from now, after a round trip that
// started in epoch proved the server holds it. A disconnect since then
// (another epoch) leaves it down, and false is returned.
func (s *Set) Confirm(epoch uint64) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if epoch != s.epoch {
		return false
	}
	s.connected = true
	s.connectedSince = s.now()
	s.heartbeatSeen = false
	s.publisher = ""
	return true
}

// Heartbeat records the gateway's heartbeat h. Heard while not subscribed it
// is ignored: it vouches for nothing until a confirmation. It is a gap
// (Gap), and true is returned, when it comes after a silence longer than
// lib.SessionTurnEndHeartbeatStale (since the last heartbeat, or since the
// confirmation if it is the first), since ends may have been lost in the
// silence; or when it comes from another publisher than the last one (a
// leader handover, a new term), since ends the old one sent may have been
// lost on its way out.
func (s *Set) Heartbeat(h lib.SessionTurnEndHeartbeat) bool {
	return s.heartbeat(h.Publisher())
}

// HeartbeatTask is Heartbeat for the dispatcher's heartbeat on the task
// credential end subject: the same rule, with the source its pod name and
// the term its process start, so a dispatcher restart is a gap.
func (s *Set) HeartbeatTask(h lib.TaskCredentialEndHeartbeat) bool {
	return s.heartbeat(h.Publisher())
}

func (s *Set) heartbeat(publisher string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.connected {
		return false
	}
	now := s.now()
	last := s.connectedSince
	if s.heartbeatSeen {
		last = s.lastHeartbeat
	}
	gap := now.Sub(last) > lib.SessionTurnEndHeartbeatStale ||
		(s.heartbeatSeen && publisher != s.publisher)
	if gap {
		s.connectedSince = now
	}
	s.heartbeatSeen = true
	s.lastHeartbeat = now
	s.publisher = publisher
	return gap
}

// Gap says ends may have been lost while connected (a slow-consumer drop, a
// record that did not parse): the subscription counts as confirmed from
// now, so every credential issued before now is refused.
func (s *Set) Gap() {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.connected {
		s.connectedSince = s.now()
	}
}

// Connected reports whether the subscription is live, and since when.
func (s *Set) Connected() (bool, time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.connected, s.connectedSince
}

// Check answers whether the credential jti, issued at iat (Unix seconds),
// may be honoured, and if not, why.
func (s *Set) Check(jti string, iat int64) (bool, string) {
	if jti == "" || len(jti) > lib.SessionTurnEndMaxJTI {
		return false, "the jti is empty or too long"
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	now := s.now()
	switch {
	case !s.connected:
		return false, "not subscribed to " + s.kind.ends
	case !s.heartbeatSeen:
		return false, "no heartbeat from the " + s.kind.publisher + " since subscribing to " + s.kind.ends
	case now.Sub(s.lastHeartbeat) > lib.SessionTurnEndHeartbeatStale:
		return false, fmt.Sprintf("no heartbeat from the %s for over %s", s.kind.publisher, lib.SessionTurnEndHeartbeatStale)
	case time.Unix(iat, 0).Before(s.connectedSince.Add(taskcred.Skew)):
		// iat is the gateway's clock and connectedSince this process's, so
		// the bar is taskcred.Skew past the confirmation: a gateway clock
		// ahead by up to the skew cannot pass a credential minted before
		// the subscription. The cost is that credentials minted in the skew
		// after a (re)subscription are refused until the next turn mints
		// one. iat is whole seconds, and refusing is the safe side of the
		// rounding.
		// For a task set the iat is the dispatcher's clock, and the bar is
		// the same.
		return false, "issued before the subscription to " + s.kind.ends + " was confirmed"
	case now.Unix() <= s.overflowUntil:
		return false, "the revocation set overflowed; every " + s.kind.credential + " is refused for now"
	}
	if _, ok := s.revoked[jti]; ok {
		return false, s.kind.ended
	}
	return true, ""
}
