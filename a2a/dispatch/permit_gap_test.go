package dispatch

import (
	"context"
	"math/rand/v2"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/sessionrevoke"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// The jitter the gap property holds across: how late a tick fires, how long
// a publish takes to be confirmed (or to fail), how far the broker's clock
// is from the dispatcher's, and how long after its confirm a heartbeat
// reaches the revocation process.
//
// These are the hold's bound, and the bound is what this tests: each
// heartbeat arrives within permitHoldMargin, less a second for iat's whole
// seconds, less the broker's clock offset ahead, of its confirm (the anchor
// is the confirm, and the mark is the arrival on the broker's clock); and
// the delays from send to arrival of two consecutive heartbeats differ by
// less than permitHoldMargin (the silence is measured between sends here,
// between arrivals there). Here the send-to-arrival delay is under
// maxFlush + maxAfterConfirm = permitHoldMargin, so any two differ by less.
// Past the bound the revocation process can gap where the dispatcher
// doesn't hold, and a permit credential minted then is refused for its
// life: it fails closed, never passing a credential that should be refused.
const (
	maxTickLate     = 300 * time.Millisecond
	maxFlush        = 2 * time.Second
	maxBrokerAhead  = time.Second
	maxAfterConfirm = permitHoldMargin - time.Second - maxBrokerAhead
)

// gapRun is one simulated run of the dispatcher's heartbeat loop: each
// heartbeat's send, confirm (zero if the publish failed) and arrival at the
// revocation process (zero if it never arrives).
type gapBeat struct {
	sent, confirmed, arrived time.Time
}

// simulateBeats runs the heartbeat loop's timing for n ticks from t0: a
// ticker every interval that keeps one tick while a publish blocks, outages
// of one to four failed ticks, and a failed publish that may still have been
// stored and delivered (its ack lost). Each arrival is the publish's return
// (its confirm, or its failure) plus a delay, which may be negative down to
// the send: the revocation process can hear a heartbeat before the server's
// confirm reaches the dispatcher, and at most maxAfterConfirm after it.
func simulateBeats(rng *rand.Rand, t0 time.Time, n int) []gapBeat {
	dur := func(max time.Duration) time.Duration { return time.Duration(rng.Int64N(int64(max))) }
	var beats []gapBeat
	grid := func(i int) time.Time { return t0.Add(time.Duration(i) * lib.SessionTurnEndHeartbeatInterval) }
	free := t0
	outage, idx := 0, 0
	for range n {
		sent := grid(idx).Add(dur(maxTickLate))
		if sent.Before(free) {
			sent = free
		}
		if outage == 0 && rng.IntN(100) < 15 {
			outage = 1 + rng.IntN(4)
		}
		failed := outage > 0
		if outage > 0 {
			outage--
		}
		done := sent.Add(dur(maxFlush))
		b := gapBeat{sent: sent}
		if !failed {
			b.confirmed = done
		}
		if !failed || rng.IntN(100) < 30 {
			flush := done.Sub(sent)
			b.arrived = done.Add(dur(flush+maxAfterConfirm) - flush)
		}
		beats = append(beats, b)
		free = done
		// The ticker keeps one tick that fires while the publish blocks
		// (taken at once when it returns) and drops the rest.
		if idx++; !grid(idx).After(free) {
			idx = int(free.Sub(t0) / lib.SessionTurnEndHeartbeatInterval)
		}
	}
	return beats
}

// Across jitter, the dispatcher takes a heartbeat silence as a gap whenever
// the revocation process does, and holds permit credentials through every
// mark the revocation process sets: no credential the dispatcher would mint
// has an iat (whole seconds, rounded down) under a mark plus the skew. The
// revocation process's side is its own code (sessionrevoke.Set, the task
// set, on a clock the run drives, offset from the dispatcher's by up to
// maxBrokerAhead either way), fed each heartbeat at its arrival. The jitter
// stays inside the hold's bound (see maxAfterConfirm).
func TestTheDispatcherGapsWheneverTheRevocationProcessWould(t *testing.T) {
	t.Parallel()
	const runs, ticks = 3000, 40
	readerGaps := 0
	for seed := range uint64(runs) {
		rng := rand.New(rand.NewPCG(seed, 0x6a70))
		t0 := time.Unix(1_800_000_000, 0)
		beats := simulateBeats(rng, t0, ticks)

		// The revocation process, confirmed just before the first beat, its
		// clock offset from the dispatcher's.
		offset := time.Duration(rng.Int64N(int64(2*maxBrokerAhead))) - maxBrokerAhead
		rnow := t0.Add(offset - time.Second)
		set := sessionrevoke.NewTaskSet(time.Hour, func() time.Time { return rnow })
		set.Confirm(set.Epoch())
		arrivals := slices.DeleteFunc(slices.Clone(beats), func(b gapBeat) bool { return b.arrived.IsZero() })
		slices.SortStableFunc(arrivals, func(a, b gapBeat) int { return a.arrived.Compare(b.arrived) })
		// Each mark: the arrival, on the dispatcher's clock, and the mark,
		// on the broker's.
		type gapMark struct{ arrived, mark time.Time }
		var marks []gapMark
		gapOn := map[time.Time]bool{}
		for _, b := range arrivals {
			rnow = b.arrived.Add(offset)
			if set.HeartbeatTask(lib.TaskCredentialEndHeartbeat{At: rnow.Unix(), Source: "dispatcher-0", Term: 1}) {
				marks = append(marks, gapMark{arrived: b.arrived, mark: rnow})
				gapOn[b.sent] = true
			}
		}
		readerGaps += len(marks)

		// The dispatcher, its beats noted as their confirms come in, probed
		// every 50ms.
		d := &Dispatcher{mint: func(taskcred.Claims, taskcred.UnattendedMode) (string, error) { return "", nil }}
		confirmed := slices.DeleteFunc(slices.Clone(beats), func(b gapBeat) bool { return b.confirmed.IsZero() })
		end := beats[len(beats)-1].sent.Add(time.Minute)
		i := 0
		for at := t0; at.Before(end); at = at.Add(50 * time.Millisecond) {
			for ; i < len(confirmed) && !confirmed[i].confirmed.After(at); i++ {
				b := confirmed[i]
				before := d.firstBeat.Load()
				d.noteBeat(b.sent, b.confirmed)
				if gapOn[b.sent] && before != 0 && d.firstBeat.Load() == before {
					t.Fatalf("seed %d: the revocation process gapped on the beat sent at %s, the dispatcher didn't", seed, b.sent.Sub(t0))
				}
			}
			// A credential minted at at has iat at, in whole seconds, on
			// the dispatcher's clock, refused under the mark plus the skew.
			for _, m := range marks {
				if !at.Before(m.arrived) && at.Before(m.mark.Add(taskcred.Skew+time.Second)) && !d.permitHeld(true, at) {
					t.Fatalf("seed %d: a permit credential mintable at %s, under the mark at %s (broker clock %+v) plus the skew",
						seed, at.Sub(t0), m.arrived.Sub(t0), offset)
				}
			}
		}
	}
	// The runs exercise the property: the revocation process gaps often.
	if readerGaps < runs/4 {
		t.Fatalf("only %d gaps across %d runs", readerGaps, runs)
	}
}

// The heartbeat loop measures the silence from each beat's send, taken
// before the publish, not from its confirm.
func TestTheHeartbeatLoopNotesTheSendTime(t *testing.T) {
	t.Parallel()
	start := time.Unix(1_800_000_000, 0)
	var mu sync.Mutex
	clock := start
	now := func() time.Time {
		mu.Lock()
		defer mu.Unlock()
		return clock
	}
	d := &Dispatcher{log: quietLog(), now: now, taskEndHeartbeatEvery: time.Hour}
	d.publishTaskEndHeartbeat = func(string, uint64, time.Time) error {
		mu.Lock()
		defer mu.Unlock()
		clock = start.Add(4 * time.Second) // a slow confirm
		return nil
	}
	d.publishTaskEnd = func(string, time.Time) error { return nil }
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); d.taskEndHeartbeatLoop(ctx) }()
	waitFor(t, 5*time.Second, "the first heartbeat", func() bool { return d.firstBeat.Load() != 0 })
	cancel()
	<-done
	if got := d.lastBeatSent(); !got.Equal(start) {
		t.Errorf("the silence runs from %s, want the send at %s", got, start)
	}
	if got := time.Unix(0, d.firstBeat.Load()); !got.Equal(start.Add(4 * time.Second)) {
		t.Errorf("the hold is anchored at %s, want the confirm at %s", got, start.Add(4*time.Second))
	}
}
