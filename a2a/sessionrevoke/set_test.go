package sessionrevoke

import (
	"fmt"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// clock is a settable test clock.
type clock struct {
	mu sync.Mutex
	t  time.Time
}

func newClock() *clock { return &clock{t: time.Unix(1_800_000_000, 0)} }

func (c *clock) now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.t
}

func (c *clock) advance(d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.t = c.t.Add(d)
}

// testBeat is the heartbeat the tests' gateway sends.
var testBeat = lib.SessionTurnEndHeartbeat{At: 1, Source: "gateway-0", Term: 1}

// beating advances the clock by d with the gateway's heartbeat arriving on
// its interval, so the set never goes stale and never sees a gap.
func (c *clock) beating(s *Set, d time.Duration) {
	for d > 0 {
		step := min(d, lib.SessionTurnEndHeartbeatInterval)
		c.advance(step)
		s.Heartbeat(testBeat)
		d -= step
	}
}

// connectedSet is a set confirmed at the clock's now, which the clock then
// passes by the skew and a second with the heartbeat arriving, so a
// credential issued "now" clears the bar (Check).
func connectedSet(t *testing.T, c *clock, maxLifetime time.Duration) *Set {
	t.Helper()
	s := NewSet(maxLifetime, c.now)
	if !s.Confirm(s.Epoch()) {
		t.Fatal("confirm refused")
	}
	c.beating(s, taskcred.Skew+time.Second)
	return s
}

func mustCheck(t *testing.T, s *Set, jti string, iat int64, want bool) string {
	t.Helper()
	ok, reason := s.Check(jti, iat)
	if ok != want {
		t.Fatalf("Check(%q, %d) = %v (%s), want %v", jti, iat, ok, reason, want)
	}
	return reason
}

// An ended credential is refused, and forgotten once its expiry and the skew
// have passed.
func TestPruneForgetsAnEndOnceItsCredentialExpires(t *testing.T) {
	c := newClock()
	s := connectedSet(t, c, time.Hour)
	iat := c.now().Unix()
	exp := c.now().Add(10 * time.Minute).Unix()
	if err := s.Add(lib.SessionTurnEnd{JTI: "j1", Exp: exp}); err != nil {
		t.Fatal(err)
	}
	mustCheck(t, s, "j1", iat, false)
	mustCheck(t, s, "j2", iat, true)

	c.advance(10 * time.Minute) // at exp: still within the skew
	if n := s.Prune(); n != 0 || s.Len() != 1 {
		t.Fatalf("pruned %d at exp, %d left; the skew keeps it", n, s.Len())
	}
	c.advance(taskcred.Skew + time.Second)
	if n := s.Prune(); n != 1 || s.Len() != 0 {
		t.Fatalf("pruned %d past exp and skew, %d left", n, s.Len())
	}
}

// An end for a credential already past its expiry and skew is not kept.
func TestAnAlreadyExpiredEndIsNotKept(t *testing.T) {
	c := newClock()
	s := connectedSet(t, c, time.Hour)
	if err := s.Add(lib.SessionTurnEnd{JTI: "old", Exp: c.now().Add(-time.Hour).Unix()}); err != nil {
		t.Fatal(err)
	}
	if s.Len() != 0 {
		t.Fatalf("an expired end was kept: %d", s.Len())
	}
}

// An expiry past the lifetime ceiling is held at now plus the ceiling plus
// the skew (the latest exp the broker takes), so a far-future exp cannot pin
// an entry, and then kept a skew past that, as any expiry is.
func TestExpIsClampedToTheLifetimeCeiling(t *testing.T) {
	c := newClock()
	s := connectedSet(t, c, time.Hour)
	if err := s.Add(lib.SessionTurnEnd{JTI: "far", Exp: c.now().Add(365 * 24 * time.Hour).Unix()}); err != nil {
		t.Fatal(err)
	}
	c.advance(time.Hour + 2*taskcred.Skew)
	if n := s.Prune(); n != 0 {
		t.Fatalf("pruned %d at the ceiling plus twice the skew; it is kept through that second", n)
	}
	c.advance(time.Second)
	if n := s.Prune(); n != 1 || s.Len() != 0 {
		t.Fatalf("pruned %d past the ceiling plus twice the skew, %d left; the exp was not clamped", n, s.Len())
	}
}

// An end whose exp is the latest the broker would take (iat plus the
// ceiling plus the skew, with iat now) is not forgotten while the broker
// still takes the credential: through exp plus the skew.
func TestAnEndAtTheLatestAcceptableExpIsKeptWhileAcceptable(t *testing.T) {
	c := newClock()
	s := connectedSet(t, c, time.Hour)
	exp := c.now().Add(time.Hour + taskcred.Skew)
	if err := s.Add(lib.SessionTurnEnd{JTI: "edge", Exp: exp.Unix()}); err != nil {
		t.Fatal(err)
	}
	c.advance(exp.Add(taskcred.Skew).Sub(c.now()))
	if n := s.Prune(); n != 0 || s.Len() != 1 {
		t.Fatalf("pruned %d while the broker still takes the credential", n)
	}
}

// The cap is the rate times the horizon, within its bounds.
func TestCapIsDerivedFromTheLifetime(t *testing.T) {
	for _, tc := range []struct {
		life time.Duration
		want int
	}{
		{taskcred.DefaultMaxLifetime, int((taskcred.DefaultMaxLifetime + 2*taskcred.Skew).Seconds()) * turnEndsPerSecond},
		{0, int((taskcred.DefaultMaxLifetime + 2*taskcred.Skew).Seconds()) * turnEndsPerSecond},
		{time.Minute, minCap},
		{7 * 24 * time.Hour, maxCap},
	} {
		if got := CapFor(tc.life); got != tc.want {
			t.Errorf("CapFor(%s) = %d, want %d", tc.life, got, tc.want)
		}
	}
	if CapFor(taskcred.DefaultMaxLifetime) != 86640 {
		t.Errorf("the default cap moved: %d", CapFor(taskcred.DefaultMaxLifetime))
	}
}

// Past the cap an end is dropped and every credential refused, fresh ones
// included, until the dropped end's credential would have expired; then
// the set answers again.
func TestPastTheCapEveryCredentialIsRefusedUntilTheDroppedOneExpires(t *testing.T) {
	c := newClock()
	s := connectedSet(t, c, 2*time.Minute) // cap minCap
	exp := c.now().Add(time.Minute).Unix()
	for i := range s.Cap() {
		if err := s.Add(lib.SessionTurnEnd{JTI: fmt.Sprintf("j%d", i), Exp: exp}); err != nil {
			t.Fatalf("end %d: %v", i, err)
		}
	}
	mustCheck(t, s, "fresh", c.now().Unix(), true)
	if err := s.Add(lib.SessionTurnEnd{JTI: "over", Exp: exp + 30}); err == nil {
		t.Fatal("an end past the cap was accepted")
	}
	if s.Len() != s.Cap() {
		t.Fatalf("the set holds %d, past its cap %d", s.Len(), s.Cap())
	}
	if reason := mustCheck(t, s, "fresh", c.now().Unix(), false); reason == "" {
		t.Fatal("no reason")
	}
	// The first batch expires and is pruned, but the dropped end's
	// credential is still live: refused still.
	c.beating(s, time.Minute+taskcred.Skew+time.Second)
	s.Prune()
	if s.Len() != 0 {
		t.Fatalf("%d left after the batch expired", s.Len())
	}
	mustCheck(t, s, "over", c.now().Unix(), false)
	c.beating(s, 30*time.Second)
	mustCheck(t, s, "fresh2", c.now().Unix(), true)
	mustCheck(t, s, "over", c.now().Unix(), true) // expired anyway; the broker refuses it on exp
}

// A burst of ends many times the cap never grows the set past it.
func TestABurstOfEndsKeepsTheSetBounded(t *testing.T) {
	c := newClock()
	s := connectedSet(t, c, time.Minute)
	n := 20 * s.Cap()
	for i := range n {
		_ = s.Add(lib.SessionTurnEnd{JTI: fmt.Sprintf("burst-%d", i), Exp: c.now().Add(time.Minute).Unix()})
		if i%97 == 0 {
			c.advance(time.Second)
		}
		if s.Len() > s.Cap() {
			t.Fatalf("after %d ends the set holds %d, past its cap %d", i+1, s.Len(), s.Cap())
		}
	}
}

// Not yet confirmed, or disconnected: every credential is refused.
func TestDisconnectedRefusesEverything(t *testing.T) {
	c := newClock()
	s := NewSet(time.Hour, c.now)
	mustCheck(t, s, "j", c.now().Unix(), false)
	s.Confirm(s.Epoch())
	c.beating(s, taskcred.Skew+time.Second)
	mustCheck(t, s, "j", c.now().Unix(), true)
	s.Disconnected()
	mustCheck(t, s, "j", c.now().Unix(), false)
}

// A credential issued before the subscription was confirmed, or within the
// skew after it (the gateway's clock may run ahead), is refused; one issued
// at or past the skew passes. A reconnect moves the mark.
func TestIssuedBeforeTheSubscriptionIsRefusedAndAReconnectResetsIt(t *testing.T) {
	c := newClock()
	s := NewSet(time.Hour, c.now)
	before := c.now().Add(-time.Second).Unix()
	s.Confirm(s.Epoch())
	s.Heartbeat(testBeat)
	mustCheck(t, s, "a", before, false)
	mustCheck(t, s, "a2", c.now().Unix(), false)
	mustCheck(t, s, "a3", c.now().Add(taskcred.Skew-time.Second).Unix(), false)
	mustCheck(t, s, "b", c.now().Add(taskcred.Skew).Unix(), true)

	c.beating(s, time.Minute)
	issued := c.now().Unix()
	mustCheck(t, s, "c", issued, true)
	epoch := s.Disconnected()
	c.advance(time.Second)
	if !s.Confirm(epoch) {
		t.Fatal("confirm after the disconnect refused")
	}
	s.Heartbeat(testBeat)
	if reason := mustCheck(t, s, "c", issued, false); reason == "" {
		t.Fatal("no reason")
	}
	mustCheck(t, s, "d", c.now().Unix(), false)
	mustCheck(t, s, "e", c.now().Add(taskcred.Skew).Unix(), true)
}

// A confirmation whose round trip straddled a disconnect does not mark the
// subscription live.
func TestAConfirmationFromBeforeADisconnectIsIgnored(t *testing.T) {
	c := newClock()
	s := NewSet(time.Hour, c.now)
	epoch := s.Epoch()
	s.Disconnected()
	if s.Confirm(epoch) {
		t.Fatal("a stale confirmation was taken")
	}
	mustCheck(t, s, "j", c.now().Unix(), false)
}

// A gap (dropped or unreadable ends) refuses what was issued before it.
func TestAGapRefusesWhatWasIssuedBeforeIt(t *testing.T) {
	c := newClock()
	s := connectedSet(t, c, time.Hour)
	issued := c.now().Unix()
	mustCheck(t, s, "j", issued, true)
	c.advance(time.Second)
	s.Gap()
	mustCheck(t, s, "j", issued, false)
	c.beating(s, taskcred.Skew+time.Second)
	mustCheck(t, s, "k", c.now().Unix(), true)
}

// A malformed jti is refused without looking further.
func TestCheckRefusesAMalformedJTI(t *testing.T) {
	c := newClock()
	s := connectedSet(t, c, time.Hour)
	mustCheck(t, s, "", c.now().Unix(), false)
	long := make([]byte, lib.SessionTurnEndMaxJTI+1)
	for i := range long {
		long[i] = 'a'
	}
	mustCheck(t, s, string(long), c.now().Unix(), false)
}

// The ceiling parses as the callout's does.
func TestParseMaxLifetime(t *testing.T) {
	for raw, want := range map[string]time.Duration{"": 0, " ": 0, "6h0m0s": 6 * time.Hour, "30m\n": 30 * time.Minute} {
		if got, err := ParseMaxLifetime(raw); err != nil || got != want {
			t.Errorf("ParseMaxLifetime(%q) = %s, %v; want %s", raw, got, err, want)
		}
	}
	for _, raw := range []string{"x", "-1h", "0s", "169h"} {
		if _, err := ParseMaxLifetime(raw); err == nil {
			t.Errorf("ParseMaxLifetime(%q) accepted", raw)
		}
	}
}

// Subscribed but with no heartbeat yet, every credential is refused; the
// first heartbeat within the stale bound of the confirmation lets them
// through without moving the mark.
func TestNoHeartbeatYetRefusesEverything(t *testing.T) {
	c := newClock()
	s := NewSet(time.Hour, c.now)
	s.Confirm(s.Epoch())
	_, since := s.Connected()
	c.advance(lib.SessionTurnEndHeartbeatInterval)
	iat := since.Add(taskcred.Skew).Unix()
	if reason := mustCheck(t, s, "j", iat, false); reason == "" {
		t.Fatal("no reason")
	}
	if s.Heartbeat(testBeat) {
		t.Fatal("the first heartbeat on time was taken for a gap")
	}
	if _, after := s.Connected(); !after.Equal(since) {
		t.Fatalf("the mark moved from %s to %s", since, after)
	}
	mustCheck(t, s, "j", iat, true)
}

// Silent past the stale bound, every credential is refused, and the
// heartbeat that ends the silence moves the mark, so what was issued during
// it stays refused.
func TestAStaleHeartbeatRefusesAndItsResumptionIsAGap(t *testing.T) {
	c := newClock()
	s := connectedSet(t, c, time.Hour)
	issued := c.now().Unix()
	mustCheck(t, s, "j", issued, true)

	c.advance(lib.SessionTurnEndHeartbeatStale) // at the bound: still fresh
	mustCheck(t, s, "j", issued, true)
	c.advance(time.Second)
	if reason := mustCheck(t, s, "j", issued, false); reason == "" {
		t.Fatal("no reason")
	}
	duringSilence := c.now().Unix()

	c.advance(time.Minute)
	if !s.Heartbeat(testBeat) {
		t.Fatal("a heartbeat after a stale silence was not a gap")
	}
	if _, since := s.Connected(); !since.Equal(c.now()) {
		t.Fatalf("the mark is %s, want now %s", since, c.now())
	}
	mustCheck(t, s, "j", issued, false)
	mustCheck(t, s, "k", duringSilence, false)
	mustCheck(t, s, "l", c.now().Add(taskcred.Skew).Unix(), true)
}

// The first heartbeat after a confirmation that comes later than the stale
// bound is a gap too.
func TestALateFirstHeartbeatIsAGap(t *testing.T) {
	c := newClock()
	s := NewSet(time.Hour, c.now)
	s.Confirm(s.Epoch())
	c.advance(lib.SessionTurnEndHeartbeatStale + time.Second)
	if !s.Heartbeat(testBeat) {
		t.Fatal("a late first heartbeat was not a gap")
	}
	if _, since := s.Connected(); !since.Equal(c.now()) {
		t.Fatalf("the mark is %s, want now %s", since, c.now())
	}
}

// A heartbeat from another replica, or the same replica in a new term, is a
// gap: a credential issued before the handover plus the skew is refused.
func TestAHeartbeatFromAnotherPublisherIsAGap(t *testing.T) {
	for name, next := range map[string]lib.SessionTurnEndHeartbeat{
		"another replica": {At: 1, Source: "gateway-1", Term: 2},
		"a new term":      {At: 1, Source: testBeat.Source, Term: testBeat.Term + 1},
	} {
		t.Run(name, func(t *testing.T) {
			c := newClock()
			s := connectedSet(t, c, time.Hour)
			issued := c.now().Unix()
			mustCheck(t, s, "j", issued, true)
			c.advance(time.Second)
			if !s.Heartbeat(next) {
				t.Fatal("a heartbeat from another publisher was not a gap")
			}
			mustCheck(t, s, "j", issued, false)
			mustCheck(t, s, "k", c.now().Add(taskcred.Skew-time.Second).Unix(), false)
			mustCheck(t, s, "l", c.now().Add(taskcred.Skew).Unix(), true)
			c.advance(time.Second)
			if s.Heartbeat(next) {
				t.Fatal("the new publisher's second heartbeat was a gap")
			}
		})
	}
}

// A heartbeat heard while not subscribed counts for nothing, and a
// reconnect needs a fresh one.
func TestAHeartbeatWhileDisconnectedIsIgnored(t *testing.T) {
	c := newClock()
	s := NewSet(time.Hour, c.now)
	if s.Heartbeat(testBeat) {
		t.Fatal("a heartbeat before the subscription was a gap")
	}
	s.Confirm(s.Epoch())
	c.advance(taskcred.Skew + time.Second)
	mustCheck(t, s, "j", c.now().Unix(), false)

	c2 := newClock()
	s2 := connectedSet(t, c2, time.Hour)
	epoch := s2.Disconnected()
	s2.Heartbeat(testBeat)
	s2.Confirm(epoch)
	mustCheck(t, s2, "j", c2.now().Add(taskcred.Skew).Unix(), false)
	s2.Heartbeat(testBeat)
	mustCheck(t, s2, "j", c2.now().Add(taskcred.Skew).Unix(), true)
}
