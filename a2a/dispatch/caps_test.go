package dispatch

import (
	"fmt"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func bareDispatcher() *Dispatcher {
	return &Dispatcher{cfg: testConfig(), now: time.Now, active: map[holdKey]*holding{}, waiting: map[holdKey]waiting{},
		lastAdmit: map[string]time.Time{}, released: map[string]releasedFinal{}, verified: map[holdKey]permit{}}
}

func capsSnapshot(ceiling int) lib.DispatchConfig {
	return testDispatchConfig(ceiling, testProfile("chat", 100, "read", "unattended"), testProfile("tse", 2))
}

// fill reserves n tasks of one shape, failing if any is refused. A child is
// an interactive chain's.
func fill(t *testing.T, d *Dispatcher, snap lib.DispatchConfig, profile, tier, kind string, n int) {
	t.Helper()
	fillChain(t, d, snap, profile, tier, kind, false, n)
}

// fillChain is fill, saying whether a child is an unattended chain's (#8864);
// a child is at depth 1.
func fillChain(t *testing.T, d *Dispatcher, snap lib.DispatchConfig, profile, tier, kind string, unattendedChain bool, n int) {
	t.Helper()
	fillDepth(t, d, snap, profile, tier, kind, unattendedChain, 1, n)
}

// fillDepth is fillChain at a given delegation depth (#9355).
func fillDepth(t *testing.T, d *Dispatcher, snap lib.DispatchConfig, profile, tier, kind string, unattendedChain bool, depth, n int) {
	t.Helper()
	p, _ := profileOf(snap, profile)
	for i := 0; i < n; i++ {
		if h, why := d.reserve(snap, p, tier, kind, fmt.Sprintf("%s-%s-%s-%d-%d", profile, tier, kind, i, len(d.active)), false, unattendedChain, false, depth); h == nil {
			t.Fatalf("reserve %s/%s/%s #%d refused: %s", profile, tier, kind, i, why)
		}
	}
}

func refused(d *Dispatcher, snap lib.DispatchConfig, profile, tier, kind string) string {
	return refusedChain(d, snap, profile, tier, kind, false)
}

func refusedChain(d *Dispatcher, snap lib.DispatchConfig, profile, tier, kind string, unattendedChain bool) string {
	return refusedDepth(d, snap, profile, tier, kind, unattendedChain, 1)
}

// refusedDepth is refusedChain at a given delegation depth (#9355).
func refusedDepth(d *Dispatcher, snap lib.DispatchConfig, profile, tier, kind string, unattendedChain bool, depth int) string {
	p, _ := profileOf(snap, profile)
	h, why := d.reserve(snap, p, tier, kind, "probe", false, unattendedChain, false, depth)
	if h != nil {
		d.release(h, false)
		return ""
	}
	return why
}

func TestTheTestReservesMatchTheOperatorsExamples(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct{ ceiling, child, interactive int }{{1, 0, 0}, {2, 1, 0}, {3, 1, 1}, {6, 2, 2}, {7, 3, 2}, {10, 4, 3}} {
		c := capsSnapshot(tc.ceiling)
		if c.ChildReserve != tc.child || c.InteractiveReserve != tc.interactive {
			t.Errorf("ceiling %d: child %d interactive %d, want %d and %d", tc.ceiling, c.ChildReserve, c.InteractiveReserve, tc.child, tc.interactive)
		}
		if err := c.Validate(); err != nil {
			t.Errorf("ceiling %d: %v", tc.ceiling, err)
		}
	}
}

// Ceiling 6 (child 2, interactive 2, shared 2). Unattended work gets the 2
// shared slots and no more; interactive work still gets its 2 reserved, and
// children their 2.
func TestCeilingSixKeepsEachReserve(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	snap := capsSnapshot(6)
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 2)
	if why := refused(d, snap, "chat", "unattended", lib.SubmitKindTop); why == "" {
		t.Fatal("a third unattended top-level task took a reserved slot")
	}
	fill(t, d, snap, "chat", "read", lib.SubmitKindTop, 2)
	if why := refused(d, snap, "chat", "read", lib.SubmitKindTop); why == "" {
		t.Fatal("a third interactive top-level task took the child reserve")
	}
	fill(t, d, snap, "chat", "read", lib.SubmitKindChild, 2)
	if why := refused(d, snap, "chat", "read", lib.SubmitKindChild); why != "install ceiling" {
		t.Errorf("a child past the ceiling: %q", why)
	}
}

// Ceiling 6, an unattended chain's children first: they fill the child
// reserve, then the shared slots but the last (#9355), and never the
// interactive reserve. The last shared slot stays for a top-level run.
func TestUnattendedChainChildrenOverflowIntoSharedNotInteractive(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	snap := capsSnapshot(6)
	fillChain(t, d, snap, "chat", "read", lib.SubmitKindChild, true, 3)
	if why := refusedChain(d, snap, "chat", "read", lib.SubmitKindChild, true); why != "the free slots are reserved for other kinds" {
		t.Fatalf("a fourth unattended chain's child took the last shared slot or the interactive reserve: %q", why)
	}
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 1)
	if why := refused(d, snap, "chat", "unattended", lib.SubmitKindTop); why == "" {
		t.Fatal("unattended work found a shared slot past the ceiling's share")
	}
	fill(t, d, snap, "chat", "read", lib.SubmitKindTop, 2)
}

// One scheduled run fanning out (#9355), ceiling 6 (child 2, interactive 2,
// shared 2): the run takes a shared slot, its first two children the child
// reserve, and its third waits rather than take the last shared slot, which
// another scheduled run then gets. At shared 1 the children never take the
// shared slot; at shared 3 they take all but one.
func TestOneFanOutLeavesASharedSlotForAnotherScheduledRun(t *testing.T) {
	d := bareDispatcher()
	snap := capsSnapshot(6)
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 1)
	fillChain(t, d, snap, "chat", "read", lib.SubmitKindChild, true, 2)
	if why := refusedChain(d, snap, "chat", "read", lib.SubmitKindChild, true); why == "" {
		t.Fatal("a third child took the last shared slot")
	}
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 1)

	for _, tc := range []struct{ ceiling, children int }{{3, 1}, {9, 3 + 2}} {
		d := bareDispatcher()
		snap := capsSnapshot(tc.ceiling)
		shared := snap.Ceiling - snap.ChildReserve - snap.InteractiveReserve
		fillChain(t, d, snap, "chat", "read", lib.SubmitKindChild, true, tc.children)
		if got := tc.children - snap.ChildReserve; got != max(0, shared-1) {
			t.Fatalf("ceiling %d: the fan-out holds %d shared slots, want %d", tc.ceiling, got, max(0, shared-1))
		}
		if why := refusedChain(d, snap, "chat", "read", lib.SubmitKindChild, true); why == "" {
			t.Fatalf("ceiling %d: a child took the last shared slot", tc.ceiling)
		}
		fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 1)
	}
}

// A depth-2 scheduled chain at ceiling 6 (#9355) completes. The run holds a
// shared slot and fans out three children: two in the child reserve, and the
// third queues, since a child never takes the last shared slot. Each child
// then delegates one grandchild, which may take that slot, so the chain
// drains one grandchild at a time instead of waiting out the queue timeout.
func TestADepthTwoScheduledChainAtCeilingSixDoesNotWedge(t *testing.T) {
	d := bareDispatcher()
	snap := capsSnapshot(6)
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 1)
	fillChain(t, d, snap, "chat", "read", lib.SubmitKindChild, true, 2)
	if why := refusedChain(d, snap, "chat", "read", lib.SubmitKindChild, true); why == "" {
		t.Fatal("a third child took the last shared slot")
	}
	p, _ := profileOf(snap, "chat")
	for i := range 2 {
		g, why := d.reserve(snap, p, "read", lib.SubmitKindChild, fmt.Sprintf("grandchild-%d", i), false, true, false, 2)
		if g == nil {
			t.Fatalf("grandchild %d waits behind its own parent: %s", i, why)
		}
		if why := refusedDepth(d, snap, "chat", "read", lib.SubmitKindChild, true, 2); why == "" {
			t.Fatalf("grandchild %d: a second grandchild fit past the ceiling's shares", i)
		}
		d.release(g, true)
	}
}

// Rule A stands for a depth-1 child, and for a child whose submission names
// no depth, which reads as 1 (an older gateway's, #9355): neither takes the
// last shared slot. Only a stamped depth of 2 or more does, and never past
// the shared slots or the ceiling.
func TestOnlyAGrandchildTakesTheLastSharedSlot(t *testing.T) {
	for _, tc := range []struct {
		name  string
		depth int
		fits  bool
	}{{"depth 1", 1, false}, {"no depth (older gateway)", chainDepth(&lib.Envelope{Authority: []byte(`{"requester":{"backend":"trigger"}}`)}), false},
		{"depth 2", 2, true}, {"depth 3", 3, true}} {
		t.Run(tc.name, func(t *testing.T) {
			d := bareDispatcher()
			snap := capsSnapshot(6)
			fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 1)
			fillChain(t, d, snap, "chat", "read", lib.SubmitKindChild, true, 2)
			why := refusedDepth(d, snap, "chat", "read", lib.SubmitKindChild, true, tc.depth)
			if (why == "") != tc.fits {
				t.Fatalf("the last shared slot: refusal %q, want fits=%v", why, tc.fits)
			}
			fillDepth(t, d, snap, "chat", "unattended", lib.SubmitKindTop, false, 1, 1)
			if why := refusedDepth(d, snap, "chat", "read", lib.SubmitKindChild, true, 5); why == "" {
				t.Fatal("a grandchild took a slot past the shared ones")
			}
		})
	}
}

// The CUJ demo (#8864), ceiling 6: a scheduled run's children hold the
// child reserve and a shared slot, another scheduled run the last shared
// slot (#9355); a person's session then delegates a child, which takes the
// interactive reserve rather than waiting for them.
func TestAnInteractiveChainsChildIsNotStarvedByAScheduledChain(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	snap := capsSnapshot(6)
	fillChain(t, d, snap, "chat", "read", lib.SubmitKindChild, true, 3)
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 1)
	fill(t, d, snap, "tse", "read", lib.SubmitKindChild, 1)
	// A second person's top-level ask still finds the interactive reserve's other slot.
	fill(t, d, snap, "chat", "read", lib.SubmitKindTop, 1)
	if why := refused(d, snap, "chat", "read", lib.SubmitKindTop); why != "install ceiling" {
		t.Errorf("past the ceiling: %q", why)
	}
}

// An interactive chain's children fill the child reserve, then the
// interactive reserve, then the shared slots, as a person's top-level work
// does; unattended work never takes what they leave in the interactive
// reserve.
func TestInteractiveChainChildrenUseTheInteractiveReserve(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	snap := capsSnapshot(6)
	fill(t, d, snap, "chat", "read", lib.SubmitKindChild, 3)
	if why := refusedChain(d, snap, "chat", "read", lib.SubmitKindChild, true); why != "" {
		t.Fatalf("an unattended chain's child found no shared slot: %q", why)
	}
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 2)
	if why := refused(d, snap, "chat", "unattended", lib.SubmitKindTop); why == "" {
		t.Fatal("unattended work took the interactive reserve's last slot")
	}
	fill(t, d, snap, "chat", "read", lib.SubmitKindChild, 1)
}

// Counting the reserves, an unattended chain's children sit in the child
// reserve first: an interactive chain's child overflowing it is charged to
// the interactive reserve, not to the shared slots an unattended child
// would otherwise have had to take.
func TestUnattendedChainChildrenAreCountedInTheChildReserveFirst(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	snap := capsSnapshot(6)
	fill(t, d, snap, "chat", "read", lib.SubmitKindChild, 2)
	fillChain(t, d, snap, "chat", "read", lib.SubmitKindChild, true, 2)
	// Child reserve: the 2 unattended. Interactive reserve: the 2 interactive. Shared: free.
	fill(t, d, snap, "chat", "unattended", lib.SubmitKindTop, 2)
	if why := refused(d, snap, "chat", "read", lib.SubmitKindTop); why != "install ceiling" {
		t.Errorf("past the ceiling: %q", why)
	}
}

// Ceiling 2 (child 1, interactive 0, shared 1): one top-level task of
// either side, and its child still runs.
func TestCeilingTwoLeavesAChildSlot(t *testing.T) {
	t.Parallel()
	for _, tier := range []string{"read", "unattended"} {
		d := bareDispatcher()
		snap := capsSnapshot(2)
		fill(t, d, snap, "chat", tier, lib.SubmitKindTop, 1)
		if why := refused(d, snap, "chat", "read", lib.SubmitKindTop); why == "" {
			t.Fatalf("%s: a second top-level task took the child reserve", tier)
		}
		fill(t, d, snap, "chat", "read", lib.SubmitKindChild, 1)
	}
}

// Ceiling 1 (no reserves, one shared slot): one task of any kind, so a
// parent there can't start a child.
func TestCeilingOneRunsOneTaskOfAnyKind(t *testing.T) {
	t.Parallel()
	for _, tier := range []string{"read", "unattended"} {
		d := bareDispatcher()
		snap := capsSnapshot(1)
		fill(t, d, snap, "chat", tier, lib.SubmitKindTop, 1)
		if why := refused(d, snap, "chat", "read", lib.SubmitKindChild); why != "install ceiling" {
			t.Errorf("%s: a child beside the one task: %q", tier, why)
		}
	}
	d := bareDispatcher()
	fill(t, d, capsSnapshot(1), "chat", "read", lib.SubmitKindChild, 1)
}

// A profile's concurrency caps its top-level tasks and, separately, its
// children.
func TestProfileConcurrencyCapsEachKind(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	snap := capsSnapshot(20)
	fill(t, d, snap, "tse", "read", lib.SubmitKindTop, 2)
	if why := refused(d, snap, "tse", "read", lib.SubmitKindTop); why != "profile concurrency" {
		t.Errorf("tse's third top-level task: %q", why)
	}
	fill(t, d, snap, "tse", "read", lib.SubmitKindChild, 2)
	if why := refused(d, snap, "tse", "read", lib.SubmitKindChild); why != "profile concurrency" {
		t.Errorf("tse's third child: %q", why)
	}
}

// Caps follow the config per decision: raising the ceiling admits at once.
func TestCapsFollowTheConfig(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	snap := capsSnapshot(3)
	fill(t, d, snap, "chat", "read", lib.SubmitKindTop, 2)
	if refused(d, snap, "chat", "read", lib.SubmitKindTop) == "" {
		t.Fatal("ceiling 3 admitted a third top-level task into the child reserve")
	}
	if why := refused(d, capsSnapshot(30), "chat", "read", lib.SubmitKindTop); why != "" {
		t.Errorf("after the ceiling rose: refused for %q", why)
	}
}

// Over a cap the task waits: no terminal, not offered, still queued; it runs
// when a slot frees. Never failed for the cap.
func TestOverCapStaysQueuedAndRunsLater(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0", "tse-1")
	b.ensure("tse", 4, 0, "read")
	w0 := b.worker("tse", "read", "tse-0", answerAccept, 3*time.Second)
	w1 := b.worker("tse", "read", "tse-1", answerAccept, 3*time.Second)
	d, _ := b.runDispatcher(testConfig(), oneProfile("tse", 1, "tse-0", "tse-1"), &fakeVerifier{})

	b.submit("tse", "read", lib.SubmitKindTop, "task-1")
	waitFor(t, 10*time.Second, "the first offer", func() bool { return w0.offerCount()+w1.offerCount() == 1 })
	b.submit("tse", "read", lib.SubmitKindTop, "task-2")
	time.Sleep(1500 * time.Millisecond)
	if n := w0.offerCount() + w1.offerCount(); n != 1 {
		t.Fatalf("%d offers with concurrency 1", n)
	}
	if ts := b.terminalsOf("task-2"); len(ts) != 0 {
		t.Fatalf("the over-cap task got a terminal: %+v", ts)
	}
	if h := d.Health(); h.Waiting[lib.ProfileDurableName("tse", "read", lib.SubmitKindTop)] != 1 {
		t.Errorf("health %+v, want task-2 waiting", h)
	}
	for _, id := range []string{"task-1", "task-2"} {
		if ts := b.waitTerminal(id, 15*time.Second); ts.state != lib.StateCompleted {
			t.Errorf("%s: %+v, want completed", id, ts)
		}
	}
}

// The health line's waiting entries are keyed like the rest of the
// in-flight state, by (profile, tier, kind, task): two durables waiting on
// the same task id are two entries, each under its own durable with its own
// reason, and clearing or offering one leaves the other.
func TestWaitingIsKeptPerDurableForASharedTaskID(t *testing.T) {
	t.Parallel()
	d := bareDispatcher()
	a := holdKey{"tse", "read", lib.SubmitKindTop, "task-1"}
	b := holdKey{"tse2", "read", lib.SubmitKindTop, "task-1"}
	durA := lib.ProfileDurableName(a.profile, a.tier, a.kind)
	durB := lib.ProfileDurableName(b.profile, b.tier, b.kind)
	check := func(step string, wantA, wantB, wantNoWorkerB int) {
		t.Helper()
		h := d.Health()
		if h.Waiting[durA] != wantA || h.Waiting[durB] != wantB || h.NoWorker[durA] != 0 || h.NoWorker[durB] != wantNoWorkerB {
			t.Errorf("%s: waiting %v noWorker %v, want %s=%d %s=%d (no worker %d)", step, h.Waiting, h.NoWorker, durA, wantA, durB, wantB, wantNoWorkerB)
		}
	}
	d.noteWaiting(a, time.Now(), "profile concurrency")
	d.noteWaiting(b, time.Now(), ReasonNoWorker)
	check("both noted", 1, 1, 1)
	// a's offer round ends its wait over a cap; b's no-worker wait is its own.
	d.offeringWaiting(a)
	check("a offered", 0, 1, 1)
	d.noteWaiting(a, time.Now(), "profile concurrency")
	d.clearWaiting(a)
	check("a cleared", 0, 1, 1)
	d.noteWaiting(a, time.Now(), "profile concurrency")
	d.clearWaiting(b)
	check("b cleared", 1, 0, 0)
}
