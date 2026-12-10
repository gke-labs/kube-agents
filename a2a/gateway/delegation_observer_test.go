package gateway

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A delegation chain is one task to the adapter's observers: the human (or
// door) turn that delegated is the chain's root, and the child and the wake
// are never named to a TaskObserver or a DeliverableObserver. The root's end
// is announced once, at the chain's end, with the wake's result as the
// deliverable.

// observed is one call the gateway made on an observer.
type observed struct {
	kind   string // started, accepted, delivered, terminal, cancel
	task   string
	text   string // the deliverable, or the terminal's reason
	state  lib.TaskState
	source TerminalSource
}

// recordingObserver is the rig's fake adapter as a TaskObserver and a
// DeliverableObserver, recording every call in order.
type recordingObserver struct {
	*fakeAdapter
	mu  sync.Mutex
	got []observed
}

func (o *recordingObserver) add(e observed) {
	o.mu.Lock()
	defer o.mu.Unlock()
	o.got = append(o.got, e)
}

func (o *recordingObserver) TaskStarted(_, taskID string) {
	o.add(observed{kind: "started", task: taskID})
}

func (o *recordingObserver) TaskAccepted(_, taskID string) {
	o.add(observed{kind: "accepted", task: taskID})
}

func (o *recordingObserver) TaskTerminal(_, taskID string, state lib.TaskState, source TerminalSource, reason string) {
	o.add(observed{kind: "terminal", task: taskID, state: state, source: source, text: reason})
}

func (o *recordingObserver) CancelPublished(_, taskID string) {
	o.add(observed{kind: "cancel", task: taskID})
}

func (o *recordingObserver) TaskDelivered(_, taskID, result string) {
	o.add(observed{kind: "delivered", task: taskID, text: result})
}

func (o *recordingObserver) events() []observed {
	o.mu.Lock()
	defer o.mu.Unlock()
	return append([]observed(nil), o.got...)
}

// kinds is the observer's calls as "kind:task" strings, for one readable
// failure message.
func (o *recordingObserver) kinds() []string {
	var out []string
	for _, e := range o.events() {
		out = append(out, e.kind+":"+e.task)
	}
	return out
}

func (o *recordingObserver) terminalFor(taskID string) (observed, bool) {
	for _, e := range o.events() {
		if e.kind == "terminal" && e.task == taskID {
			return e, true
		}
	}
	return observed{}, false
}

// startObservedRig is startRigWithSpawnerCap with the fake wrapped in a
// recordingObserver.
func startObservedRig(t *testing.T, tweak func(*Config)) (*rig, *fakeSpawner, *recordingObserver) {
	t.Helper()
	var obs *recordingObserver
	r, spawn := startRigWithSpawnerAdapter(t, "platform", 0, tweak, func(a *fakeAdapter) Adapter {
		obs = &recordingObserver{fakeAdapter: a}
		return obs
	})
	return r, spawn, obs
}

// armInjectMap arms the inject door's principal map on the fake rig, so a
// turn stamped Backend inject from author 1001 verifies.
func armInjectMap(t *testing.T, c *Config) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "inject-map")
	if err := os.WriteFile(path, []byte(injectPrincipalPrefix+"1001 eval:bnaylor\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	c.InjectListen, c.InjectToken, c.InjectPrincipalMapPath = "127.0.0.1:0", "unused", path
}

// doorDelegation arms the door's map and a door list naming 1001, so a door
// turn may delegate.
func doorDelegation(t *testing.T) func(*Config) {
	return func(c *Config) {
		armDoorMap(t, c)
		c.TargetAllowedUsers = map[string]map[string][]string{targetPlatform: {a2aBackend: {"1001"}}}
	}
}

// TestADelegatingTurnIsOneTaskToTheObserver: through the A2A door, the inject
// door and a chat backend alike, a turn that delegates and is woken is told
// to the observer as its own task alone: one start, one deliverable (the
// wake's result, not the parent's "delegated to platform" nor the child's
// raw result), then one completed terminal, in that order, and nothing at
// all under the child's or the wake's id.
func TestADelegatingTurnIsOneTaskToTheObserver(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name, backend, conv string
		tweak               func(t *testing.T) func(*Config)
		// The wake's closing guide: an A2A caller never saw the child's
		// result, so its wake gives the whole answer; the inject transcript
		// carries the posted result, and its caller reads the wake's reply as
		// the answer (#8908); a chat room saw it.
		guide string
	}{
		{"the A2A door", a2aBackend, "a2a:agent-1001/ctx-one", doorDelegation, wakeReplyGuideFor(wakeUnseen, true)},
		{"the inject door", injectBackend, injectKeyPrefix + "case-one", func(t *testing.T) func(*Config) {
			return func(c *Config) { armInjectMap(t, c) }
		}, wakeReplyGuideFor(wakeSawResult, true)},
		{"a chat backend", "", "discord:g1/t-one", func(*testing.T) func(*Config) { return nil }, wakeReplyGuideFor(wakeInChat, true)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r, spawn, obs := startObservedRig(t, tc.tweak(t))
			origin, _, child := delegated(t, r, spawn, tc.conv, tc.backend)
			if _, ended := obs.terminalFor(origin.TaskID); ended {
				t.Fatalf("the delegating turn's own end reached the observer: %v", obs.kinds())
			}
			completeTask(t, r.execFor(t, child, targetPlatform), "fleet is green")
			waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
			wakeSession := spawn.calls()[1].Session
			wake := r.awaitTask(t, wakeSession)
			if text := envText(t, wake); !strings.HasSuffix(text, "\n"+tc.guide) {
				t.Fatalf("the wake's text ends %q, want the guide %q", text[max(0, len(text)-120):], tc.guide)
			}
			wexec := r.execFor(t, wake, wakeSession)
			_ = wexec.PublishStatus(context.Background(), lib.StateWorking, false)
			completeTask(t, wexec, "the fleet is healthy")
			waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })

			want := []string{"started:" + origin.TaskID, "accepted:" + origin.TaskID,
				"delivered:" + origin.TaskID, "terminal:" + origin.TaskID}
			if got := obs.kinds(); strings.Join(got, " ") != strings.Join(want, " ") {
				t.Fatalf("observer calls = %v, want %v (child %s, wake %s)", got, want, child.TaskID, wake.TaskID)
			}
			ev := obs.events()
			if ev[2].text != "the fleet is healthy" {
				t.Fatalf("the root's deliverable = %q, want the wake's result", ev[2].text)
			}
			if ev[3].state != lib.StateCompleted || ev[3].source != TerminalFromExecutor {
				t.Fatalf("the root's terminal = %+v, want the wake's completed from the executor", ev[3])
			}
		})
	}
}

// TestARefusedDelegationEndsTheRootFailed: the gateway refused the turn's
// delegate request, so its `completed` answer is only the hand-off line.
// Toward an observer the root ends failed with a delegation-refused reason
// carrying the room's notice, and nothing is delivered; the read route
// reports the same end once the chain settles. The room still gets the
// turn's line and the notice.
func TestARefusedDelegationEndsTheRootFailed(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name, rule, backend, conv string
		tweak                     func(t *testing.T) func(*Config)
		before                    func(t *testing.T, r *rig, conv, taskID string)
	}{
		{"the door with no list", ruleDelegationDoorUnlisted, a2aBackend, "a2a:agent-1001/ctx-refused",
			func(t *testing.T) func(*Config) { return func(c *Config) { armDoorMap(t, c) } }, nil},
		{"a requester off the list", ruleDelegationAllowedUsers, injectBackend, injectKeyPrefix + "case-refused-list",
			func(t *testing.T) func(*Config) {
				return func(c *Config) {
					armInjectMap(t, c)
					c.TargetAllowedUsers = map[string]map[string][]string{targetPlatform: {injectBackend: {"someone-else"}}}
				}
			}, nil},
		{"the depth bound", ruleDelegationDepth, injectBackend, injectKeyPrefix + "case-refused-depth",
			func(t *testing.T) func(*Config) { return func(c *Config) { armInjectMap(t, c) } },
			func(t *testing.T, r *rig, conv, taskID string) {
				putRecord(t, r, conv, func(rec *SessionRecord) {
					for i := range rec.Tasks {
						if rec.Tasks[i].ID == taskID {
							rec.Tasks[i].Depth = r.g.cfg.DelegationDepthMax
						}
					}
				})
			}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r, spawn, obs := startObservedRig(t, tc.tweak(t))
			exec, origin, _ := sessionTurnVia(t, r, spawn, tc.conv, tc.backend, "do a thing")
			if tc.before != nil {
				tc.before(t, r, tc.conv, origin.TaskID)
			}
			if err := exec.PublishArtifact(context.Background(), delegateArtifact(t, "platform", "x")); err != nil {
				t.Fatal(err)
			}
			waitFor(t, "refusal line", loggedContaining(r, "delegation refused", "rule="+tc.rule))
			completeTask(t, exec, "delegated to platform")
			waitFor(t, "the turn's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
			end, _ := obs.terminalFor(origin.TaskID)
			notice, ok := strings.CutPrefix(end.text, "reason: "+reasonDelegationRefused+" - ")
			if end.state != lib.StateFailed || !ok || notice == "" {
				t.Fatalf("root terminal = %+v, want failed with reason %s and the notice", end, reasonDelegationRefused)
			}
			waitFor(t, "the same notice posted to the room", postedContaining(r, notice))
			assertOnlyRoot(t, obs, origin.TaskID)
			assertNoDelivery(t, obs)
			if platformSubmissions(t, r) != 0 {
				t.Fatal("a refused delegation reached platform")
			}

			waitFor(t, "the turn released", func() bool {
				rec, _ := r.g.reg.Get(context.Background(), tc.conv)
				return rec.ActiveTask == nil
			})
			st, err := r.g.probeConversation(context.Background(), tc.conv, origin.TaskID)
			if err != nil {
				t.Fatal(err)
			}
			if !st.Final || st.ExecutorState != lib.StateFailed || st.Result != "" || st.Reason != end.text || st.TerminalSource != end.source {
				t.Fatalf("probe of the root = %+v, want the observer's end %+v", st, end)
			}
		})
	}
}

// assertHandOffNotDelivered waits for the root's terminal and the turn's
// release, then checks the hand-off rule from both readers: the observer was
// told the root failed with reasonPrefix and handed nothing, and the settled
// probe reports the same end.
func assertHandOffNotDelivered(t *testing.T, r *rig, obs *recordingObserver, conv, root, reasonPrefix string) {
	t.Helper()
	waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(root); return ok })
	end, _ := obs.terminalFor(root)
	if end.state != lib.StateFailed || !strings.HasPrefix(end.text, reasonPrefix) {
		t.Fatalf("root terminal = %+v, want failed with a reason starting %q", end, reasonPrefix)
	}
	for _, e := range obs.events() {
		if e.task == root && e.kind == "delivered" {
			t.Fatalf("the hand-off line was delivered as the root's answer: %q", e.text)
		}
	}
	waitFor(t, "the turn released", func() bool {
		rec, _ := r.g.reg.Get(context.Background(), conv)
		return rec.ActiveTask == nil || rec.ActiveTask.TaskID != root
	})
	st, err := r.g.probeConversation(context.Background(), conv, root)
	if err != nil {
		t.Fatal(err)
	}
	if !st.Final || st.ExecutorState != lib.StateFailed || st.Result != "" || st.Reason != end.text {
		t.Fatalf("probe of the root = %+v, want the observer's end %+v", st, end)
	}
}

// TestAnIgnoredDelegationEndsTheRootFailed: a request the gateway ignores
// (here, blank text: malformed) minted no child either, so the turn's own
// `completed` is only the hand-off line: the root ends failed with a
// delegation-not-started reason naming why, and nothing is delivered.
func TestAnIgnoredDelegationEndsTheRootFailed(t *testing.T) {
	t.Parallel()
	r, spawn, obs := startObservedRig(t, func(c *Config) { armInjectMap(t, c) })
	conv := injectKeyPrefix + "case-ignored"
	exec, origin, _ := sessionTurnVia(t, r, spawn, conv, injectBackend, "do a thing")
	if err := exec.PublishArtifact(context.Background(), delegateArtifact(t, "platform", " ")); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "ignore line", loggedContaining(r, "delegation ignored", "rule="+ruleDelegationMalformed))
	completeTask(t, exec, "delegated to platform")
	assertHandOffNotDelivered(t, r, obs, conv, origin.TaskID, notStartedEnd(whyRequestMalformed))
}

// TestAChildThatCannotReachTheBusEndsTheRootFailed: the request passed every
// check and the child's publish failed. The delegating turn still ends
// `completed` on the hand-off line, which is not an answer: the root ends
// failed, the child could not reach the bus, and nothing is delivered.
func TestAChildThatCannotReachTheBusEndsTheRootFailed(t *testing.T) {
	t.Parallel()
	r, spawn, obs := startObservedRig(t, func(c *Config) { armInjectMap(t, c) })
	conv := injectKeyPrefix + "case-child-off-bus"
	exec, origin, session := sessionTurnVia(t, r, spawn, conv, injectBackend, "how is the fleet?")
	narrowTasksStream(t, r.url, session)
	if err := exec.PublishArtifact(context.Background(), delegateArtifact(t, targetPlatform, "report fleet health")); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "publish failure", loggedContaining(r, "task publish failed"))
	completeTask(t, exec, "delegated to platform")
	assertHandOffNotDelivered(t, r, obs, conv, origin.TaskID, notStartedEnd(whyChildOffBus))
}

// TestAStoppedTurnsIgnoredDelegationEndsTheRootFailed: the human stopped the
// turn and the gateway ignored its request, but the adapter ends a turn that
// called the tool `completed` with the hand-off line. That is not an answer:
// the root ends failed, the turn was stopped, and nothing is delivered.
func TestAStoppedTurnsIgnoredDelegationEndsTheRootFailed(t *testing.T) {
	t.Parallel()
	r, spawn, obs := startObservedRig(t, func(c *Config) { armInjectMap(t, c) })
	conv := injectKeyPrefix + "case-stopped"
	exec, origin, _ := sessionTurnVia(t, r, spawn, conv, injectBackend, "how is the fleet?")
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001",
		MessageID: "stop-1", Text: "stop", Backend: injectBackend}
	waitFor(t, "cancel sent", postedContaining(r, "cancel sent"))
	if err := exec.PublishArtifact(context.Background(), delegateArtifact(t, targetPlatform, "report fleet health")); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "ignore line", loggedContaining(r, "delegation ignored", "stopped=true", origin.TaskID))
	completeTask(t, exec, "delegated to platform")
	assertHandOffNotDelivered(t, r, obs, conv, origin.TaskID, notStartedEnd(whyTurnStopped))
}

// TestATerminalWhoseReplayFailsDoesNotDeliverTheHandOff: the delegate
// artifact was acked and lost to a crash, and on the next gateway the
// terminal's replay of the stream fails, so whether the turn asked to
// delegate cannot be known. Its own result is not trusted as the answer: the
// root ends failed, the request could not be read, and nothing is delivered.
// The probe, reading the stream fine later, reports the same recorded end.
func TestATerminalWhoseReplayFailsDoesNotDeliverTheHandOff(t *testing.T) {
	t.Parallel()
	r, spawn, _ := startObservedRig(t, func(c *Config) { armInjectMap(t, c) })
	conv := injectKeyPrefix + "case-replay-fails"
	exec, origin, _ := sessionTurnVia(t, r, spawn, conv, injectBackend, "how is the fleet?")
	waitFor(t, "the turn working on the record", func() bool {
		rec, _ := r.g.reg.Get(context.Background(), conv)
		return rec != nil && rec.ActiveTask != nil && rec.ActiveTask.TaskID == origin.TaskID
	})
	var obs *recordingObserver
	r2, _ := restartRigWrapped(t, r, func(a *fakeAdapter) Adapter {
		obs = &recordingObserver{fakeAdapter: a}
		return obs
	}, func() {
		if err := exec.PublishArtifact(context.Background(), delegateArtifact(t, targetPlatform, "report fleet health")); err != nil {
			t.Fatal(err)
		}
		drainRelayDurable(t, r.url)
	})
	r2.g.terminalReplayHook = func(taskID string) error {
		if taskID == origin.TaskID {
			return errors.New("replay refused for the test")
		}
		return nil
	}
	completeTask(t, exec, "delegated to platform")
	waitFor(t, "the replay failure", loggedContaining(r2, "terminal replay fallback failed", origin.TaskID))
	assertHandOffNotDelivered(t, r2, obs, conv, origin.TaskID, notStartedEnd(whyRequestUnread))
	if n := platformSubmissions(t, r2); n != 0 {
		t.Fatalf("an unread request reached platform: %d", n)
	}
}

// TestATurnThatNeverDelegatedKeepsItsOwnEnd: the hand-off rule touches only
// a turn whose stream carries a delegate request; any other session turn's
// answer and terminal reach the observer as before, and the probe agrees.
func TestATurnThatNeverDelegatedKeepsItsOwnEnd(t *testing.T) {
	t.Parallel()
	r, spawn, obs := startObservedRig(t, func(c *Config) { armInjectMap(t, c) })
	conv := injectKeyPrefix + "case-plain"
	exec, origin, _ := sessionTurnVia(t, r, spawn, conv, injectBackend, "hello")
	completeTask(t, exec, "hi there")
	waitFor(t, "the turn's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
	want := []string{"started:" + origin.TaskID, "accepted:" + origin.TaskID,
		"delivered:" + origin.TaskID, "terminal:" + origin.TaskID}
	if got := obs.kinds(); strings.Join(got, " ") != strings.Join(want, " ") {
		t.Fatalf("observer calls = %v, want %v", got, want)
	}
	if ev := obs.events(); ev[2].text != "hi there" || ev[3].state != lib.StateCompleted {
		t.Fatalf("deliverable %q, terminal %+v", ev[2].text, ev[3])
	}
	waitFor(t, "the turn released", func() bool {
		rec, _ := r.g.reg.Get(context.Background(), conv)
		return rec.ActiveTask == nil
	})
	if st, err := r.g.probeConversation(context.Background(), conv, origin.TaskID); err != nil || st.ExecutorState != lib.StateCompleted || st.Result != "hi there" {
		t.Fatalf("probe of a plain turn = %+v %v", st, err)
	}
}

// TestAChainThatEndsWithoutAWakeEndsTheRoot: when the child's end starts no
// wake, the root's one terminal is announced from it. A human stop is the
// root canceled; a wake that cannot run (here, the requester aged out) is
// the root failed, with a reason token naming it. Neither delivers.
func TestAChainThatEndsWithoutAWakeEndsTheRoot(t *testing.T) {
	t.Parallel()
	t.Run("a human stop", func(t *testing.T) {
		r, spawn, obs := startObservedRig(t, doorDelegation(t))
		conv := "a2a:agent-1001/ctx-stop"
		origin, _, child := delegated(t, r, spawn, conv, a2aBackend)
		r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001",
			MessageID: "stop-1", Text: "stop", Backend: a2aBackend}
		waitFor(t, "cancel sent", postedContaining(r, "cancel sent"))
		_ = r.execFor(t, child, targetPlatform).PublishStatus(context.Background(), lib.StateCanceled, true)
		waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
		end, _ := obs.terminalFor(origin.TaskID)
		if end.state != lib.StateCanceled {
			t.Fatalf("root terminal = %+v, want canceled", end)
		}
		// Only a wake-not-started end logs the chain's line under the root.
		holdsAt(t, "chain-end task terminal lines for a stopped chain", 0, func() int {
			return len(textLogLines(r.logs, "task terminal", "source="+string(terminalLogChainEnd)))
		})
		assertOnlyRoot(t, obs, origin.TaskID)
		assertNoDelivery(t, obs)
	})
	t.Run("a wake that cannot run", func(t *testing.T) {
		r, spawn, obs := startObservedRig(t, doorDelegation(t))
		conv := "a2a:agent-1001/ctx-gone"
		origin, _, child := delegated(t, r, spawn, conv, a2aBackend)
		putRecord(t, r, conv, func(rec *SessionRecord) {
			for i := range rec.Tasks {
				if rec.Tasks[i].ID == origin.TaskID {
					rec.Tasks[i].Requester, rec.Tasks[i].Attribution = nil, nil
				}
			}
		})
		completeTask(t, r.execFor(t, child, targetPlatform), "fleet is green")
		waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
		end, _ := obs.terminalFor(origin.TaskID)
		if end.state != lib.StateFailed || !strings.HasPrefix(end.text, "reason: "+reasonWakeNotStarted+" - ") {
			t.Fatalf("root terminal = %+v, want failed with reason %s", end, reasonWakeNotStarted)
		}
		assertOnlyRoot(t, obs, origin.TaskID)
		assertNoDelivery(t, obs)
	})
}

func assertOnlyRoot(t *testing.T, obs *recordingObserver, root string) {
	t.Helper()
	terminals := 0
	for _, e := range obs.events() {
		if e.task != root {
			t.Fatalf("the observer was told about %s, not the root %s: %v", e.task, root, obs.kinds())
		}
		if e.kind == "terminal" {
			terminals++
		}
	}
	if terminals != 1 {
		t.Fatalf("root terminals = %d, want 1: %v", terminals, obs.kinds())
	}
}

func assertNoDelivery(t *testing.T, obs *recordingObserver) {
	t.Helper()
	for _, e := range obs.events() {
		if e.kind == "delivered" {
			t.Fatalf("a chain with no wake delivered %q", e.text)
		}
	}
}

// TestAHealedChildsResultIsNotTheRootsDeliverable: the heal that finds a
// child's terminal on the stream (the relay never delivered it) hands the
// observer nothing for the child; the wake it starts delivers under the
// root, as the relay's wake does.
func TestAHealedChildsResultIsNotTheRootsDeliverable(t *testing.T) {
	t.Parallel()
	r, spawn, _ := startObservedRig(t, doorDelegation(t))
	conv := "a2a:agent-1001/ctx-heal"
	origin, _, child := delegated(t, r, spawn, conv, a2aBackend)
	cexec := r.execFor(t, child, targetPlatform)
	var obs *recordingObserver
	r2, spawn2 := restartRigWrapped(t, r, func(a *fakeAdapter) Adapter {
		obs = &recordingObserver{fakeAdapter: a}
		return obs
	}, func() {
		completeTask(t, cexec, "fleet is green")
		drainRelayDurable(t, r.url)
	})
	r2.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001",
		MessageID: "h-heal", Text: "status", Backend: a2aBackend}
	waitFor(t, "the heal's status card", postedContaining(r2, "🔎 task `"+child.TaskID+"` is **completed**"))
	waitFor(t, "wake spawn", func() bool { return len(spawn2.calls()) == 1 })
	wakeSession := spawn2.calls()[0].Session
	wake := r2.awaitTask(t, wakeSession)
	for _, e := range obs.events() {
		if e.task != origin.TaskID || e.kind == "delivered" || e.kind == "terminal" {
			t.Fatalf("the heal told the observer %v before the wake ended", obs.kinds())
		}
	}
	wexec := r2.execFor(t, wake, wakeSession)
	_ = wexec.PublishStatus(context.Background(), lib.StateWorking, false)
	completeTask(t, wexec, "the fleet is healthy")
	waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
	var delivered []string
	for _, e := range obs.events() {
		if e.task != origin.TaskID {
			t.Fatalf("the observer was told about %s: %v", e.task, obs.kinds())
		}
		if e.kind == "delivered" {
			delivered = append(delivered, e.text)
		}
	}
	if len(delivered) != 1 || delivered[0] != "the fleet is healthy" {
		t.Fatalf("root deliverables = %q, want the wake's result once", delivered)
	}
}

// TestTheHealLeavesAnUnrelayedDelegationToTheRelay: the delegating turn's
// delegate artifact and its own terminal are on the stream, and the relay
// has not reached them, when a turn on the conversation runs the heal (a
// relay behind on this conversation, or a restart before the durable
// redelivers). The heal announces and delivers nothing and keeps the turn
// active; the relay then mints the child, and the chain ends once, on the
// wake's result. The heal runs here as routeTurn runs it, under the session
// lock that holds the relay's batch back.
func TestTheHealLeavesAnUnrelayedDelegationToTheRelay(t *testing.T) {
	t.Parallel()
	r, spawn, obs := startObservedRig(t, func(c *Config) { armInjectMap(t, c) })
	ctx := context.Background()
	conv := injectKeyPrefix + "case-heal-unrelayed"
	exec, origin, session := sessionTurnVia(t, r, spawn, conv, injectBackend, "how is the fleet?")
	waitFor(t, "the turn working on the record", func() bool {
		rec, _ := r.g.reg.Get(ctx, conv)
		return rec != nil && rec.ActiveTask != nil && rec.ActiveTask.TaskID == origin.TaskID
	})

	l := r.g.lockSession(conv)
	l.Lock()
	if err := exec.PublishArtifact(ctx, delegateArtifact(t, targetPlatform, "report fleet health")); err != nil {
		l.Unlock()
		t.Fatal(err)
	}
	completeTask(t, exec, "delegated to platform")
	waitFor(t, "the turn final on the stream", func() bool {
		task, err := r.g.client.TasksGet(ctx, session, origin.TaskID)
		return err == nil && task.Final
	})
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil || rec == nil {
		l.Unlock()
		t.Fatalf("record: %v %v", rec, err)
	}
	r.g.healActiveTask(ctx, rec)
	stillActive := rec.ActiveTask != nil && rec.ActiveTask.TaskID == origin.TaskID
	l.Unlock()
	if !stillActive {
		t.Fatalf("the heal released the delegating turn: active=%+v", rec.ActiveTask)
	}
	for _, e := range obs.events() {
		if e.kind == "terminal" || e.kind == "delivered" {
			t.Fatalf("the heal told the observer %v for a delegation the relay had not reached", obs.kinds())
		}
	}

	child := awaitSubmission(t, r, targetPlatform, 0)
	completeTask(t, r.execFor(t, child, targetPlatform), "fleet is green")
	waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
	wakeSession := spawn.calls()[1].Session
	wake := r.awaitTask(t, wakeSession)
	wexec := r.execFor(t, wake, wakeSession)
	_ = wexec.PublishStatus(ctx, lib.StateWorking, false)
	completeTask(t, wexec, "the fleet is healthy")
	waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
	assertOnlyRoot(t, obs, origin.TaskID)
	var delivered []string
	for _, e := range obs.events() {
		if e.kind == "delivered" {
			delivered = append(delivered, e.text)
		}
	}
	if len(delivered) != 1 || delivered[0] != "the fleet is healthy" {
		t.Fatalf("root deliverables = %q, want the wake's result once", delivered)
	}
}

// TestTheHealDoesTheRelaysWorkForALostDelegation: the delegating turn's
// delegate artifact and its own terminal reached the stream while the
// gateway was down, and the relay's delivery of them is gone. Past the
// relay-lag grace, the next turn's heal runs the request itself, every check
// applying: it mints the child and the chain proceeds to one root end on the
// wake's result, or it refuses and the root ends failed with the refusal,
// nothing delivered. Either way nothing announces the hand-off line as the
// root's end.
func TestTheHealDoesTheRelaysWorkForALostDelegation(t *testing.T) {
	t.Parallel()
	const grace = time.Second
	lost := func(t *testing.T, tweak func(*Config), conv string, forgeTS bool) (*rig, *fakeSpawner, *recordingObserver, *lib.Envelope) {
		t.Helper()
		r, spawn, _ := startObservedRig(t, func(c *Config) {
			armInjectMap(t, c)
			c.FirstEventGrace = grace
			if tweak != nil {
				tweak(c)
			}
		})
		exec, origin, session := sessionTurnVia(t, r, spawn, conv, injectBackend, "how is the fleet?")
		waitFor(t, "the turn working on the record", func() bool {
			rec, _ := r.g.reg.Get(context.Background(), conv)
			return rec != nil && rec.ActiveTask != nil && rec.ActiveTask.TaskID == origin.TaskID
		})
		var obs *recordingObserver
		r2, spawn2 := restartRigWrapped(t, r, func(a *fakeAdapter) Adapter {
			obs = &recordingObserver{fakeAdapter: a}
			return obs
		}, func() {
			if err := exec.PublishArtifact(context.Background(), delegateArtifact(t, targetPlatform, "report fleet health")); err != nil {
				t.Fatal(err)
			}
			if forgeTS {
				// The session stamps its own envelopes: a terminal claiming
				// to be from the far future must not hold the heal off.
				ctx := context.Background()
				if err := exec.PublishArtifact(ctx, lib.Artifact{ArtifactID: "a-r", Name: lib.ArtifactResult,
					Parts: []lib.Part{{Kind: "text", Text: "delegated to platform"}}}); err != nil {
					t.Fatal(err)
				}
				env, err := exec.StatusEnvelope(lib.StateCompleted, true)
				if err != nil {
					t.Fatal(err)
				}
				env.TS = time.Now().AddDate(100, 0, 0)
				if err := r.bus.Publish(ctx, lib.TaskEventsSubject(session, origin.TaskID), env); err != nil {
					t.Fatal(err)
				}
			} else {
				completeTask(t, exec, "delegated to platform")
			}
			drainRelayDurable(t, r.url)
		})
		time.Sleep(grace + 200*time.Millisecond)
		r2.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001",
			MessageID: "h-lost", Text: "status", Backend: injectBackend}
		return r2, spawn2, obs, origin
	}

	t.Run("it mints", func(t *testing.T) {
		conv := injectKeyPrefix + "case-lost-mint"
		r2, spawn2, obs, origin := lost(t, nil, conv, false)
		waitFor(t, "the heal's write", func() bool {
			rec, _ := r2.g.reg.Get(context.Background(), conv)
			return rec.ActiveTask == nil || rec.ActiveTask.TaskID != origin.TaskID
		})
		for _, e := range obs.events() {
			if e.kind == "terminal" || e.kind == "delivered" {
				t.Fatalf("the heal told the observer %v before the chain ended", obs.kinds())
			}
		}
		child := awaitSubmission(t, r2, targetPlatform, 0)
		waitFor(t, "the hand-off line posted", postedContaining(r2, "delegated to platform"))
		completeTask(t, r2.execFor(t, child, targetPlatform), "fleet is green")
		waitFor(t, "wake spawn", func() bool { return len(spawn2.calls()) == 1 })
		wakeSession := spawn2.calls()[0].Session
		wake := r2.awaitTask(t, wakeSession)
		wexec := r2.execFor(t, wake, wakeSession)
		_ = wexec.PublishStatus(context.Background(), lib.StateWorking, false)
		completeTask(t, wexec, "the fleet is healthy")
		waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
		var delivered []string
		for _, e := range obs.events() {
			if e.task != origin.TaskID {
				t.Fatalf("the observer was told about %s: %v", e.task, obs.kinds())
			}
			if e.kind == "delivered" {
				delivered = append(delivered, e.text)
			}
		}
		if len(delivered) != 1 || delivered[0] != "the fleet is healthy" {
			t.Fatalf("root deliverables = %q, want the wake's result once", delivered)
		}
		if end, _ := obs.terminalFor(origin.TaskID); end.state != lib.StateCompleted {
			t.Fatalf("root terminal = %+v, want the wake's completed", end)
		}
		if !loggedContaining(r2, "healing an active task whose delegate request the relay never delivered", origin.TaskID)() {
			t.Fatal("the mint was not the heal's")
		}
	})

	t.Run("a terminal stamped in the future still heals", func(t *testing.T) {
		conv := injectKeyPrefix + "case-lost-future"
		r2, _, _, origin := lost(t, nil, conv, true)
		child := awaitSubmission(t, r2, targetPlatform, 0)
		if child == nil {
			t.Fatal("no child")
		}
		if !loggedContaining(r2, "healing an active task whose delegate request the relay never delivered", origin.TaskID)() {
			t.Fatal("the mint was not the heal's")
		}
	})

	t.Run("it refuses", func(t *testing.T) {
		conv := injectKeyPrefix + "case-lost-refuse"
		r2, _, obs, origin := lost(t, func(c *Config) {
			c.TargetAllowedUsers = map[string]map[string][]string{targetPlatform: {injectBackend: {"someone-else"}}}
		}, conv, false)
		waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
		end, _ := obs.terminalFor(origin.TaskID)
		if end.state != lib.StateFailed || !strings.HasPrefix(end.text, "reason: "+reasonDelegationRefused+" - ") {
			t.Fatalf("root terminal = %+v, want failed with reason %s", end, reasonDelegationRefused)
		}
		// The follow-up that ran the heal finds nothing active once the
		// refused turn is released, so it starts a turn of its own; only the
		// root's own events are checked here.
		terminals := 0
		for _, e := range obs.events() {
			if e.task != origin.TaskID {
				continue
			}
			if e.kind == "delivered" {
				t.Fatalf("a refused delegation delivered %q", e.text)
			}
			if e.kind == "terminal" {
				terminals++
			}
		}
		if terminals != 1 {
			t.Fatalf("root terminals = %d, want 1: %v", terminals, obs.kinds())
		}
		if n := platformSubmissions(t, r2); n != 0 {
			t.Fatalf("a refused request reached platform: %d", n)
		}
		rec, _ := r2.g.reg.Get(context.Background(), conv)
		if rec.ActiveTask != nil && rec.ActiveTask.TaskID == origin.TaskID {
			t.Fatalf("the refused turn is still active: %+v", rec.ActiveTask)
		}
		if !loggedContaining(r2, "delegation refused", "rule="+ruleDelegationAllowedUsers, origin.TaskID)() {
			t.Fatal("the heal did not run the request's checks")
		}
	})
}

// TestTheRelayLagGraceRunsOnTrustedClocks: the grace starts at the server's
// stored time for the terminal, clamped to now when that is in the future;
// with no stored time it starts at the gateway's first sight of the turn and
// stays there, so the grace still runs instead of reading as already over.
func TestTheRelayLagGraceRunsOnTrustedClocks(t *testing.T) {
	r, _ := startRigWithSpawner(t)
	now := time.Now()
	stored := now.Add(-time.Minute)
	if got := r.g.relayLagStart("task-stored", stored, now); !got.Equal(stored) {
		t.Fatalf("start = %v, want the stored time %v", got, stored)
	}
	if got := r.g.relayLagStart("task-future", now.AddDate(1, 0, 0), now); !got.Equal(now) {
		t.Fatalf("start for a future stored time = %v, want now %v", got, now)
	}
	first := r.g.relayLagStart("task-untimed", time.Time{}, now)
	later := r.g.relayLagStart("task-untimed", time.Time{}, now.Add(time.Minute))
	if !first.Equal(now) || !later.Equal(now) {
		t.Fatalf("starts with no stored time = %v then %v, want the first sight %v both times", first, later, now)
	}
	if since := now.Add(time.Minute).Sub(later); since > r.g.relayLagGrace() {
		t.Fatalf("a minute after first sight reads as past the %v grace", r.g.relayLagGrace())
	}
}

// offTheList is a config tweak whose platform list for the inject door names
// someone other than the rig's author, so the author's delegation is refused.
func offTheList(c *Config) {
	c.TargetAllowedUsers = map[string]map[string][]string{targetPlatform: {injectBackend: {"someone-else"}}}
}

// TestALostDelegateArtifactIsRunFromTheStreamAtTheTerminal: the first gateway
// acked the delegate artifact and went down before its batch ran, so the
// event is gone; the turn's terminal was not yet delivered and is relayed by
// the next gateway. The relay reads the request off the stream and runs it
// before ending the turn: it mints the child, and the chain ends once on the
// wake's result, or it refuses, and the root ends failed. Never is the
// hand-off line the root's deliverable.
func TestALostDelegateArtifactIsRunFromTheStreamAtTheTerminal(t *testing.T) {
	t.Parallel()
	lost := func(t *testing.T, tweak func(*Config), conv string) (*rig, *fakeSpawner, *recordingObserver, *lib.Envelope) {
		t.Helper()
		r, spawn, _ := startObservedRig(t, func(c *Config) {
			armInjectMap(t, c)
			if tweak != nil {
				tweak(c)
			}
		})
		exec, origin, _ := sessionTurnVia(t, r, spawn, conv, injectBackend, "how is the fleet?")
		waitFor(t, "the turn working on the record", func() bool {
			rec, _ := r.g.reg.Get(context.Background(), conv)
			return rec != nil && rec.ActiveTask != nil && rec.ActiveTask.TaskID == origin.TaskID
		})
		var obs *recordingObserver
		r2, spawn2 := restartRigWrapped(t, r, func(a *fakeAdapter) Adapter {
			obs = &recordingObserver{fakeAdapter: a}
			return obs
		}, func() {
			if err := exec.PublishArtifact(context.Background(), delegateArtifact(t, targetPlatform, "report fleet health")); err != nil {
				t.Fatal(err)
			}
			// Acked and never batched: the delivery the crash lost.
			drainRelayDurable(t, r.url)
			completeTask(t, exec, "delegated to platform")
		})
		return r2, spawn2, obs, origin
	}
	assertNoHandOff := func(t *testing.T, obs *recordingObserver) {
		t.Helper()
		for _, e := range obs.events() {
			if e.kind == "delivered" && e.text == "delegated to platform" {
				t.Fatalf("the hand-off line was the root's deliverable: %v", obs.kinds())
			}
		}
	}

	t.Run("it mints", func(t *testing.T) {
		conv := injectKeyPrefix + "case-lost-artifact-mint"
		r2, spawn2, obs, origin := lost(t, nil, conv)
		child := awaitSubmission(t, r2, targetPlatform, 0)
		waitFor(t, "the turn's terminal relayed", postedContaining(r2, "delegated to platform"))
		for _, e := range obs.events() {
			if e.kind == "terminal" || e.kind == "delivered" {
				t.Fatalf("the delegating turn's terminal reached the observer: %v", obs.kinds())
			}
		}
		completeTask(t, r2.execFor(t, child, targetPlatform), "fleet is green")
		waitFor(t, "wake spawn", func() bool { return len(spawn2.calls()) == 1 })
		wakeSession := spawn2.calls()[0].Session
		wake := r2.awaitTask(t, wakeSession)
		wexec := r2.execFor(t, wake, wakeSession)
		_ = wexec.PublishStatus(context.Background(), lib.StateWorking, false)
		completeTask(t, wexec, "the fleet is healthy")
		waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
		assertNoHandOff(t, obs)
		if end, _ := obs.terminalFor(origin.TaskID); end.state != lib.StateCompleted {
			t.Fatalf("root terminal = %+v, want the wake's completed", end)
		}
	})

	t.Run("it refuses", func(t *testing.T) {
		conv := injectKeyPrefix + "case-lost-artifact-refuse"
		r2, _, obs, origin := lost(t, offTheList, conv)
		waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
		end, _ := obs.terminalFor(origin.TaskID)
		if end.state != lib.StateFailed || !strings.HasPrefix(end.text, "reason: "+reasonDelegationRefused+" - ") {
			t.Fatalf("root terminal = %+v, want failed with reason %s", end, reasonDelegationRefused)
		}
		assertNoHandOff(t, obs)
		assertNoDelivery(t, obs)
		if n := platformSubmissions(t, r2); n != 0 {
			t.Fatalf("a refused request reached platform: %d", n)
		}
	})
}

// TestARefusalIsOnTheStoreWhenItIsMade: the refusal's mark is written by the
// refusal itself, under the session lock, not left to the relay's
// end-of-batch write; so a batch whose own write is lost still leaves it on
// the store, and the turn's terminal, relayed later, reads it: the root ends
// failed with the refusal and nothing is delivered. The mint runs here as
// the relay runs it, and the batch's in-memory record is then dropped
// unwritten, which is what a failed end-of-batch write leaves behind.
func TestARefusalIsOnTheStoreWhenItIsMade(t *testing.T) {
	t.Parallel()
	r, spawn, obs := startObservedRig(t, func(c *Config) {
		armInjectMap(t, c)
		offTheList(c)
	})
	ctx := context.Background()
	conv := injectKeyPrefix + "case-refusal-written"
	exec, origin, session := sessionTurnVia(t, r, spawn, conv, injectBackend, "how is the fleet?")
	waitFor(t, "the turn working on the record", func() bool {
		rec, _ := r.g.reg.Get(ctx, conv)
		return rec != nil && rec.ActiveTask != nil && rec.ActiveTask.TaskID == origin.TaskID
	})

	l := r.g.lockSession(conv)
	l.Lock()
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil || rec == nil {
		l.Unlock()
		t.Fatalf("record: %v %v", rec, err)
	}
	art := delegateArtifact(t, targetPlatform, "report fleet health")
	r.g.handleDelegateRequest(ctx, rec, lib.TaskEventsSubject(session, origin.TaskID), origin.TaskID, art.Parts)
	stored, err := r.g.reg.Get(ctx, conv)
	l.Unlock()
	if err != nil || stored == nil {
		t.Fatalf("stored record: %v %v", stored, err)
	}
	if pref, _ := stored.TaskRefFor(origin.TaskID); pref.DelegationEnd == "" {
		t.Fatalf("the refusal's own write does not carry the mark: %+v", pref)
	}

	completeTask(t, exec, "delegated to platform")
	waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
	end, _ := obs.terminalFor(origin.TaskID)
	if end.state != lib.StateFailed || !strings.HasPrefix(end.text, "reason: "+reasonDelegationRefused+" - ") {
		t.Fatalf("root terminal = %+v, want failed with reason %s", end, reasonDelegationRefused)
	}
	assertNoDelivery(t, obs)
}

// TestTheHealDoesNotRerunARefusalTheRelayMade: the relay refused the turn's
// delegation and relayed its terminal, and then lost the write that released
// the turn, so the store still holds the ended turn active - with the
// refusal's mark, which the refusal wrote itself. Past the grace, the heal
// sees the request handled and heals the turn as any lost terminal, rather
// than running the refusal and the hand-off line a second time.
func TestTheHealDoesNotRerunARefusalTheRelayMade(t *testing.T) {
	t.Parallel()
	const grace = time.Second
	r, spawn, _ := startObservedRig(t, func(c *Config) {
		armInjectMap(t, c)
		offTheList(c)
		c.FirstEventGrace = grace
	})
	ctx := context.Background()
	conv := injectKeyPrefix + "case-refusal-healed"
	exec, origin, session := sessionTurnVia(t, r, spawn, conv, injectBackend, "how is the fleet?")
	waitFor(t, "the turn working on the record", func() bool {
		rec, _ := r.g.reg.Get(ctx, conv)
		return rec != nil && rec.ActiveTask != nil && rec.ActiveTask.TaskID == origin.TaskID
	})
	l := r.g.lockSession(conv)
	l.Lock()
	if err := exec.PublishArtifact(ctx, delegateArtifact(t, targetPlatform, "report fleet health")); err != nil {
		l.Unlock()
		t.Fatal(err)
	}
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil || rec == nil {
		l.Unlock()
		t.Fatalf("record: %v %v", rec, err)
	}
	r.g.handleDelegateRequest(ctx, rec, lib.TaskEventsSubject(session, origin.TaskID), origin.TaskID,
		delegateArtifact(t, targetPlatform, "report fleet health").Parts)
	l.Unlock()

	r2, _ := restartRigWrapped(t, r, nil, func() {
		completeTask(t, exec, "delegated to platform")
		// The relay ran these and lost its write: gone from the durable,
		// and the store still names the ended turn active.
		drainRelayDurable(t, r.url)
	})
	time.Sleep(grace + 200*time.Millisecond)
	r2.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001",
		MessageID: "h-refused", Text: "status", Backend: injectBackend}
	waitFor(t, "the heal's status card", postedContaining(r2, "🔎 task `"+origin.TaskID+"`"))
	if loggedContaining(r2, "delegation refused", origin.TaskID)() || loggedContaining(r2, "running a delegate request read from the stream")() {
		t.Fatalf("the heal ran the refused request again:\n%s", r2.logs.String())
	}
	for _, p := range r2.adapter.postTexts() {
		if p == "delegated to platform" {
			t.Fatalf("the heal posted the hand-off line again: %v", r2.adapter.postTexts())
		}
	}
}

// TestACancelNamingTheRootStopsTheActiveChild: a door caller holds only the
// root's id, so tasks/cancel names it while the child runs. The cancel goes
// to the child, the task that is running, and is announced under the root.
func TestACancelNamingTheRootStopsTheActiveChild(t *testing.T) {
	t.Parallel()
	r, spawn, obs := startObservedRig(t, doorDelegation(t))
	conv := "a2a:agent-1001/ctx-cancel"
	origin, _, child := delegated(t, r, spawn, conv, a2aBackend)
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001",
		MessageID: "c-1", Text: "stop", Backend: a2aBackend, Intent: IntentCancel, TaskID: origin.TaskID}
	waitFor(t, "a cancel on the child's subject", func() bool {
		for _, e := range inSubjectEnvelopes(t, r.url, targetPlatform) {
			if e.Kind == lib.KindCancel && e.TaskID == child.TaskID {
				return true
			}
		}
		return false
	})
	waitFor(t, "the cancel announced", func() bool {
		for _, e := range obs.events() {
			if e.kind == "cancel" {
				return true
			}
		}
		return false
	})
	for _, e := range obs.events() {
		if e.kind == "cancel" && e.task != origin.TaskID {
			t.Fatalf("the cancel was announced under %s, want the root %s", e.task, origin.TaskID)
		}
	}
}

// TestACancelNamingTheRootAfterTheHealStopsTheChild: the inject door's
// cancel names the root, and the turn it arrives on is the heal that
// releases a child no executor took (cancelNamedTask's own case). The
// cancel goes to the child's pending submission on platform, not to the
// parent's turn, which ended when it delegated, and is announced under the
// root.
func TestACancelNamingTheRootAfterTheHealStopsTheChild(t *testing.T) {
	t.Parallel()
	const grace = 500 * time.Millisecond
	r, spawn, obs := startObservedRig(t, func(c *Config) {
		armInjectMap(t, c)
		c.FirstEventGrace = grace
	})
	conv := injectKeyPrefix + "case-heal-cancel"
	origin, session, child := delegated(t, r, spawn, conv, injectBackend)
	time.Sleep(grace + 100*time.Millisecond)
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001",
		MessageID: "c-heal", Text: "stop", Backend: injectBackend, Intent: IntentCancel, TaskID: origin.TaskID}
	waitFor(t, "never-started notice", postedContaining(r, fmt.Sprintf(neverStartedNotice, child.TaskID, grace)))
	waitFor(t, "a cancel on the child's subject", func() bool {
		for _, e := range inSubjectEnvelopes(t, r.url, targetPlatform) {
			if e.Kind == lib.KindCancel && e.TaskID == child.TaskID {
				return true
			}
		}
		return false
	})
	for _, e := range inSubjectEnvelopes(t, r.url, session) {
		if e.Kind == lib.KindCancel {
			t.Fatalf("the cancel went to the delegating turn: %+v", e)
		}
	}
	waitFor(t, "the cancel on the record", func() bool {
		rec, _ := r.g.reg.Get(context.Background(), conv)
		cref, _ := rec.TaskRefFor(child.TaskID)
		return cref.Canceled
	})
	rec, _ := r.g.reg.Get(context.Background(), conv)
	if pref, _ := rec.TaskRefFor(origin.TaskID); pref.Canceled {
		t.Fatalf("the parent's ended turn was marked canceled: %+v", pref)
	}
	for _, e := range obs.events() {
		if e.kind == "cancel" && e.task != origin.TaskID {
			t.Fatalf("the cancel was announced under %s, want the root %s", e.task, origin.TaskID)
		}
	}
}

// TestTheProbeReadsTheRootAsTheChainsActiveTask: a program grading the root
// reads the chain's running task through the probe, not the parent's own
// finished stream, until the chain ends.
func TestTheProbeReadsTheRootAsTheChainsActiveTask(t *testing.T) {
	t.Parallel()
	r, spawn, _ := startObservedRig(t, doorDelegation(t))
	conv := "a2a:agent-1001/ctx-probe"
	origin, _, child := delegated(t, r, spawn, conv, a2aBackend)
	if err := r.execFor(t, child, targetPlatform).PublishStatus(context.Background(), lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	var st ConversationState
	waitFor(t, "the probe sees the child working", func() bool {
		var err error
		st, err = r.g.probeConversation(context.Background(), conv, origin.TaskID)
		return err == nil && st.ExecutorState == lib.StateWorking
	})
	if !st.Active || st.Final || st.TaskID != origin.TaskID {
		t.Fatalf("probe of the root = %+v, want the active chain under the root's id", st)
	}
}

// TestTheA2ADoorShowsADelegatingTurnAsOneTask: end to end through the real
// door. A caller's message/send starts a session turn that delegates; the
// child runs and wakes the session; the wake answers. The caller's one task
// stays live through the chain and ends completed with the wake's result as
// its artifact, and the door never learns the child's or the wake's id.
func TestTheA2ADoorShowsADelegatingTurnAsOneTask(t *testing.T) {
	t.Parallel()
	spawn := &fakeSpawner{}
	r := startA2ARigOpts(t, func(d *A2ADoor) Adapter { return d }, spawn, func(c *Config) {
		c.TargetAllowedUsers = map[string]map[string][]string{targetPlatform: {a2aBackend: {a2aTestCaller}}}
	})
	ctx := context.Background()
	root := taskOf(t, r.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("/session how is the fleet?", "m-chain-1", "", false)))
	waitFor(t, "spawn", func() bool { return len(spawn.calls()) == 1 })
	session := spawn.calls()[0].Session
	origin := r.awaitTask(t, session)
	if origin.TaskID != root.ID {
		t.Fatalf("the door's task %s is not the turn's %s", root.ID, origin.TaskID)
	}
	exec := r.execFor(t, origin, session)
	_ = exec.PublishStatus(ctx, lib.StateWorking, false)
	if err := exec.PublishArtifact(ctx, delegateArtifact(t, "platform", "report fleet health")); err != nil {
		t.Fatal(err)
	}
	child := r.awaitTask(t, targetPlatform)
	completeTask(t, exec, "delegated to platform")
	// The parent's own end is withheld: the caller's task is still live.
	time.Sleep(300 * time.Millisecond)
	if got := taskOf(t, r.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": root.ID})); got.Status.State == lib.StateCompleted {
		t.Fatalf("the caller's task completed on the delegating turn's own end: %+v", got.Status)
	}
	cexec := r.execFor(t, child, targetPlatform)
	_ = cexec.PublishStatus(ctx, lib.StateWorking, false)
	completeTask(t, cexec, "fleet is green")
	waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
	wakeSession := spawn.calls()[1].Session
	wake := r.awaitTask(t, wakeSession)
	wexec := r.execFor(t, wake, wakeSession)
	_ = wexec.PublishStatus(ctx, lib.StateWorking, false)
	completeTask(t, wexec, "the fleet is healthy")

	got := r.getUntil(t, a2aTestCaller, root.ID, "the caller's task completed", func(o a2aTaskObject) bool {
		return o.Status.State == lib.StateCompleted
	})
	if len(got.Artifacts) != 1 || joinTextParts(got.Artifacts[0].Parts) != "the fleet is healthy" {
		t.Fatalf("artifacts = %+v, want the wake's result", got.Artifacts)
	}
	for _, id := range []string{child.TaskID, wake.TaskID} {
		if resp := r.rpc(t, a2aTestCaller, a2aMethodGet, map[string]any{"id": id}); resp.Error == nil {
			t.Fatalf("the door knows the chain's inner task %s", id)
		}
		// Nor does the door task index: only the root gets an entry.
		if doorKeyExists(t, r.g, id) {
			t.Errorf("the chain's inner task %s has a door entry", id)
		}
	}
	if !doorKeyExists(t, r.g, root.ID) {
		t.Errorf("the chain's root %s has no door entry", root.ID)
	}
}

// TestTheProbeNeverReportsTheRootFinalFromAChainTask: the relay writes the
// record once per batch, after the batch's events, so a read between a
// chain event and that write sees a stored record one step behind the
// stream. Two such windows, and in neither is the stream's terminal the
// root's end: a child whose terminal is on the stream while the record still
// shows it active (its wake is being started), and the delegating turn
// itself, active with its delegate artifact and its "delegated to platform"
// terminal on the stream before the record names the child it minted. The
// probe reports the root running, with no result to adopt.
func TestTheProbeNeverReportsTheRootFinalFromAChainTask(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name  string
		stale func(rec *SessionRecord, root, child string, parentActive, childActive ActiveTask)
	}{
		{"a completed child the record still holds", func(rec *SessionRecord, _, _ string, _, childActive ActiveTask) {
			rec.ActiveTask = &childActive
		}},
		{"the delegating turn before the record names its child", func(rec *SessionRecord, root, child string, parentActive, _ ActiveTask) {
			rec.ActiveTask = &parentActive
			kept := rec.Tasks[:0]
			for _, ref := range rec.Tasks {
				if ref.ID == root {
					ref.Children = nil
				}
				if ref.RootTaskID == root && ref.ID != root {
					continue
				}
				kept = append(kept, ref)
			}
			rec.Tasks = kept
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r, spawn, _ := startObservedRig(t, doorDelegation(t))
			ctx := context.Background()
			conv := "a2a:agent-1001/ctx-probe-stale"
			exec, origin, _ := sessionTurnVia(t, r, spawn, conv, a2aBackend, "how is the fleet?")
			before, _ := r.g.reg.Get(ctx, conv)
			parentActive := *before.ActiveTask
			if err := exec.PublishArtifact(ctx, delegateArtifact(t, "platform", "report fleet health")); err != nil {
				t.Fatal(err)
			}
			child := awaitSubmission(t, r, targetPlatform, 0)
			var childActive ActiveTask
			waitFor(t, "the child active on the record", func() bool {
				rec, _ := r.g.reg.Get(ctx, conv)
				if rec.ActiveTask == nil || rec.ActiveTask.TaskID != child.TaskID {
					return false
				}
				childActive = *rec.ActiveTask
				return true
			})
			completeTask(t, exec, "delegated to platform")
			completeTask(t, r.execFor(t, child, targetPlatform), "fleet is green")
			waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
			waitFor(t, "the wake active on the record", func() bool {
				rec, _ := r.g.reg.Get(ctx, conv)
				return rec.ActiveTask != nil && rec.ActiveTask.TaskID != child.TaskID
			})
			putRecord(t, r, conv, func(rec *SessionRecord) {
				tc.stale(rec, origin.TaskID, child.TaskID, parentActive, childActive)
			})
			st, err := r.g.probeConversation(ctx, conv, origin.TaskID)
			if err != nil {
				t.Fatal(err)
			}
			if !st.Active || st.Final || st.Result != "" || st.Reason != "" || st.TerminalSource != "" || st.TaskID != origin.TaskID {
				t.Fatalf("probe of the root = %+v, want it active and running with no result", st)
			}
		})
	}
}

// TestASettledChainProbesAsItsLastTask: once the chain has ended (no active
// task), the root's own stream is the hand-off line. The probe follows the
// chain to its last task and reports that end as the root's: the wake's
// terminal and result, or, with no wake, the end the observer was told. A
// turn that never delegated reads its own stream, as before.
func TestASettledChainProbesAsItsLastTask(t *testing.T) {
	t.Parallel()
	settled := func(t *testing.T, r *rig, obs *recordingObserver, conv, root string) (ConversationState, observed) {
		t.Helper()
		waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(root); return ok })
		waitFor(t, "the chain settled on the record", func() bool {
			rec, _ := r.g.reg.Get(context.Background(), conv)
			return rec.ActiveTask == nil
		})
		st, err := r.g.probeConversation(context.Background(), conv, root)
		if err != nil {
			t.Fatal(err)
		}
		end, _ := obs.terminalFor(root)
		return st, end
	}
	t.Run("a woken chain reads the wake", func(t *testing.T) {
		r, spawn, obs := startObservedRig(t, doorDelegation(t))
		conv := "a2a:agent-1001/ctx-settled"
		origin, _, child := delegated(t, r, spawn, conv, a2aBackend)
		completeTask(t, r.execFor(t, child, targetPlatform), "fleet is green")
		waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
		wakeSession := spawn.calls()[1].Session
		wake := r.awaitTask(t, wakeSession)
		wexec := r.execFor(t, wake, wakeSession)
		_ = wexec.PublishStatus(context.Background(), lib.StateWorking, false)
		completeTask(t, wexec, "the fleet is healthy")
		st, _ := settled(t, r, obs, conv, origin.TaskID)
		if st.Active || !st.Final || st.ExecutorState != lib.StateCompleted || st.Result != "the fleet is healthy" ||
			st.TerminalSource != TerminalFromExecutor || st.TaskID != origin.TaskID {
			t.Fatalf("settled probe of the root = %+v, want the wake's completed and its result", st)
		}
	})
	t.Run("a chain no wake followed reads the observer's end", func(t *testing.T) {
		r, spawn, obs := startObservedRig(t, doorDelegation(t))
		conv := "a2a:agent-1001/ctx-settled-gone"
		origin, _, child := delegated(t, r, spawn, conv, a2aBackend)
		putRecord(t, r, conv, func(rec *SessionRecord) {
			for i := range rec.Tasks {
				if rec.Tasks[i].ID == origin.TaskID {
					rec.Tasks[i].Requester, rec.Tasks[i].Attribution = nil, nil
				}
			}
		})
		completeTask(t, r.execFor(t, child, targetPlatform), "fleet is green")
		st, end := settled(t, r, obs, conv, origin.TaskID)
		if !st.Final || st.ExecutorState != lib.StateFailed || st.Result != "" || st.Reason != end.text ||
			!strings.HasPrefix(st.Reason, "reason: "+reasonWakeNotStarted+" - ") || st.TerminalSource != end.source {
			t.Fatalf("settled probe of the root = %+v, want the observer's end %+v", st, end)
		}
	})
	t.Run("a wake that cannot reach the bus reads the observer's end", func(t *testing.T) {
		r, spawn, obs := startObservedRig(t, doorDelegation(t))
		conv := "a2a:agent-1001/ctx-settled-nobus"
		origin, _, child := delegated(t, r, spawn, conv, a2aBackend)
		// Only platform's submissions reach the stream now, so the wake's,
		// on a fresh incarnation, fails to publish.
		narrowTasksStream(t, r.url, targetPlatform)
		completeTask(t, r.execFor(t, child, targetPlatform), "fleet is green")
		st, end := settled(t, r, obs, conv, origin.TaskID)
		if !loggedContaining(r, "task publish failed")() {
			t.Fatalf("the wake's publish did not fail:\n%s", r.logs.String())
		}
		var wakeID string
		for _, line := range strings.Split(r.logs.String(), "\n") {
			if strings.Contains(line, "task publish failed") {
				for _, f := range strings.Fields(line) {
					if v, ok := strings.CutPrefix(f, "taskId="); ok {
						wakeID = v
					}
				}
			}
		}
		rec, _ := r.g.reg.Get(context.Background(), conv)
		for _, ref := range rec.Tasks {
			if ref.Role == taskRoleWake {
				t.Fatalf("a wake that never reached the bus is on record: %+v", ref)
			}
		}
		if key, err := r.g.reg.SessionForTask(context.Background(), wakeID); wakeID == "" || err != nil || key != "" {
			t.Fatalf("the failed wake %q is still indexed: %q %v", wakeID, key, err)
		}
		if !st.Final || st.ExecutorState != lib.StateFailed || st.Reason != end.text ||
			!strings.Contains(st.Reason, "the wake could not be started") || st.TerminalSource != end.source {
			t.Fatalf("settled probe of the root = %+v, want the observer's end %+v", st, end)
		}
	})
	t.Run("a turn that never delegated reads its own stream", func(t *testing.T) {
		r, spawn, obs := startObservedRig(t, doorDelegation(t))
		conv := "a2a:agent-1001/ctx-settled-plain"
		exec, origin, _ := sessionTurnVia(t, r, spawn, conv, a2aBackend, "hello")
		completeTask(t, exec, "hi there")
		st, _ := settled(t, r, obs, conv, origin.TaskID)
		if !st.Final || st.ExecutorState != lib.StateCompleted || st.Result != "hi there" {
			t.Fatalf("probe of a plain turn = %+v", st)
		}
	})
}

// TestTheProbesUsageIsTheFrontDoorsTurnsOverTheChain: a harness reads the
// chain's cost off the root, so a probe that asks for it sums the usage of
// the root's own turn and of every wake that continued it, whichever link
// the read follows, and the children's apart, since a child is another
// addressee's work. A probe that did not ask reads no extra streams and
// carries none.
func TestTheProbesUsageIsTheFrontDoorsTurnsOverTheChain(t *testing.T) {
	t.Parallel()
	r, spawn, obs := startObservedRig(t, func(c *Config) {
		doorDelegation(t)(c)
		// The door delegates only to a listed target, and a wake only to an
		// agent profile (delegateEntryCheck), so triage is listed too.
		c.TargetAllowedUsers["triage"] = map[string][]string{a2aBackend: {"1001"}}
	})
	// The wake's child is triage's.
	r.g.profiles.put("triage", &lib.AgentCard{Name: "triage"})
	ctx := context.Background()
	conv := "a2a:agent-1001/ctx-usage-chain"
	publishUsage := func(exec *lib.TaskExecution, in, out int64) {
		t.Helper()
		part, err := lib.UsagePart(lib.Usage{InputTokens: in, OutputTokens: out})
		if err != nil {
			t.Fatal(err)
		}
		if err := exec.PublishArtifact(ctx, lib.Artifact{ArtifactID: lib.ArtifactUsage, Name: lib.ArtifactUsage,
			Parts: []lib.Part{part}}); err != nil {
			t.Fatal(err)
		}
	}
	// delegate has the turn exec publish its usage and delegate, then ends
	// it, and returns the child once the record names it.
	triageSeen := 0
	delegate := func(exec *lib.TaskExecution, turnID, addressee string, in, out int64) *lib.Envelope {
		t.Helper()
		publishUsage(exec, in, out)
		if err := exec.PublishArtifact(ctx, delegateArtifact(t, addressee, "report fleet health")); err != nil {
			t.Fatal(err)
		}
		child := awaitProfileChildN(t, r, addressee, triageSeen)
		triageSeen++
		waitFor(t, "the child on the record", func() bool {
			rec, _ := r.g.reg.Get(ctx, conv)
			ref, _ := rec.TaskRefFor(turnID)
			return len(ref.Children) == 1
		})
		completeTask(t, exec, "delegated to platform")
		return child
	}
	// wakeAfter ends the child, whose usage counts apart from the front
	// door's, and returns the wake its end started.
	wakeAfter := func(child *lib.Envelope, addressee string, spawns int) (*lib.TaskExecution, *lib.Envelope) {
		t.Helper()
		cexec := r.execFor(t, child, addressee)
		publishUsage(cexec, 100000, 10000)
		completeTask(t, cexec, "fleet is green")
		waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) >= spawns })
		session := spawn.calls()[spawns-1].Session
		n := 0
		for _, c := range spawn.calls()[:spawns-1] {
			if c.Session == session {
				n++
			}
		}
		wake := awaitSubmission(t, r, session, n)
		wexec := r.execFor(t, wake, session)
		if err := wexec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
			t.Fatal(err)
		}
		return wexec, wake
	}

	exec, origin, _ := sessionTurnVia(t, r, spawn, conv, a2aBackend, "how is the fleet?")
	// Both turns delegate to triage (a wake may only delegate to a profile),
	// so the read names it once and counts two.
	child := delegate(exec, origin.TaskID, "triage", 1000, 100)
	wexec, wake := wakeAfter(child, "triage", 2)
	child2 := delegate(wexec, wake.TaskID, "triage", 200, 20)
	wexec2, _ := wakeAfter(child2, "triage", 3)
	publishUsage(wexec2, 30, 3)
	completeTask(t, wexec2, "the fleet is healthy")

	waitFor(t, "the root's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
	waitFor(t, "the chain settled on the record", func() bool {
		rec, _ := r.g.reg.Get(ctx, conv)
		return rec.ActiveTask == nil
	})
	plain, err := r.g.probeConversation(ctx, conv, origin.TaskID)
	if err != nil || plain.Usage != nil || plain.ChildUsage != nil {
		t.Fatalf("a probe that did not ask carries usage %+v / %+v (err %v); want none", plain.Usage, plain.ChildUsage, err)
	}
	st, err := r.g.probeConversation(withChainUsage(ctx), conv, origin.TaskID)
	if err != nil {
		t.Fatal(err)
	}
	want := lib.Usage{InputTokens: 1230, OutputTokens: 123}
	if !st.Final || st.Usage == nil || *st.Usage != want {
		t.Fatalf("probe of the root = %+v (usage %+v), want final with usage %+v: the root and both wakes, no child",
			st, st.Usage, want)
	}
	wantChildren := lib.Usage{InputTokens: 200000, OutputTokens: 20000}
	if st.ChildUsage == nil || *st.ChildUsage != wantChildren || st.UsagePartial {
		t.Fatalf("child usage = %+v (partial %v), want %+v: both children, apart from the front door",
			st.ChildUsage, st.UsagePartial, wantChildren)
	}
	// Both children went to triage: named once, on any read.
	if want := []string{"triage"}; !slices.Equal(st.ChildAddressees, want) || !slices.Equal(plain.ChildAddressees, want) {
		t.Fatalf("child addressees = %v / %v, want %v on both reads", st.ChildAddressees, plain.ChildAddressees, want)
	}
	// ...and counted twice: the count is the delegations, not the names.
	if st.ChildCount == nil || *st.ChildCount != 2 || plain.ChildCount == nil || *plain.ChildCount != 2 {
		t.Fatalf("child count = %s / %s, want 2 on both reads", childCountString(st.ChildCount), childCountString(plain.ChildCount))
	}
	// Each child as its stream read, from the reads the usage sum made: in
	// the order delegated, with the result it returned. Only the read that
	// asked for the chain carries them.
	if plain.Children != nil {
		t.Fatalf("a probe that did not ask carries children %+v; want none", plain.Children)
	}
	wantKids := []ChildState{
		{TaskID: child.TaskID, Addressee: "triage", State: lib.StateCompleted, Final: true, Result: "fleet is green", TerminalSource: TerminalFromExecutor},
		{TaskID: child2.TaskID, Addressee: "triage", State: lib.StateCompleted, Final: true, Result: "fleet is green", TerminalSource: TerminalFromExecutor},
	}
	if !slices.Equal(st.Children, wantKids) {
		t.Fatalf("children = %+v, want %+v", st.Children, wantKids)
	}
}

// chainChildAddressees names each child of the read's chain once, in the
// order delegated, as the addressee it was minted for; a child of another
// chain on the same record isn't this chain's.
func TestChainChildAddresseesNameTheChainsChildrenOnce(t *testing.T) {
	rec := &SessionRecord{Tasks: []TaskRef{
		{ID: "root", Addressee: "chat-otter"},
		{ID: "c1", Addressee: "tse", Role: taskRoleChild, ParentTaskID: "root", RootTaskID: "root"},
		{ID: "w1", Addressee: "chat-otter", Role: taskRoleWake, RootTaskID: "root"},
		{ID: "c2", Addressee: targetPlatform, Role: taskRoleChild, ParentTaskID: "w1", RootTaskID: "root"},
		{ID: "c3", Addressee: "tse", Role: taskRoleChild, ParentTaskID: "w1", RootTaskID: "root"},
		{ID: "other", Addressee: "chat-otter"},
		{ID: "c4", Addressee: "elsewhere", Role: taskRoleChild, ParentTaskID: "other", RootTaskID: "other"},
	}}
	want := []string{"tse", targetPlatform}
	for _, read := range []string{"root", "w1", "c3"} {
		if got := chainChildAddressees(rec, read); !slices.Equal(got, want) {
			t.Errorf("read on %s: %v, want %v", read, got, want)
		}
	}
	if got := chainChildAddressees(rec, "other"); !slices.Equal(got, []string{"elsewhere"}) {
		t.Errorf("the other chain: %v", got)
	}
	if got := chainChildAddressees(rec, "missing"); got != nil {
		t.Errorf("an unknown task: %v, want nil", got)
	}
	if got := chainChildAddressees(&SessionRecord{Tasks: []TaskRef{{ID: "solo"}}}, "solo"); got == nil || len(got) != 0 {
		t.Errorf("no delegation: %#v, want an empty, non-nil list", got)
	}
}

// chainChildCount counts every child of the read's chain, a repeated
// addressee and an addressee-less child included, where chainChildAddressees
// names each addressee once; a child of another chain on the same record
// isn't this chain's.
func TestChainChildCountCountsEveryDelegation(t *testing.T) {
	rec := &SessionRecord{Tasks: []TaskRef{
		{ID: "root", Addressee: "chat-otter"},
		{ID: "c1", Addressee: targetPlatform, Role: taskRoleChild, ParentTaskID: "root", RootTaskID: "root"},
		{ID: "w1", Addressee: "chat-otter", Role: taskRoleWake, RootTaskID: "root"},
		{ID: "c2", Addressee: targetPlatform, Role: taskRoleChild, ParentTaskID: "w1", RootTaskID: "root"},
		{ID: "c3", Role: taskRoleChild, ParentTaskID: "w1", RootTaskID: "root"},
		{ID: "other", Addressee: "chat-otter"},
		{ID: "c4", Addressee: "elsewhere", Role: taskRoleChild, ParentTaskID: "other", RootTaskID: "other"},
	}}
	for _, read := range []string{"root", "w1", "c2"} {
		if got := chainChildCount(rec, read); got == nil || *got != 3 {
			t.Errorf("read on %s: %s, want 3", read, childCountString(got))
		}
	}
	if got := chainChildAddressees(rec, "root"); !slices.Equal(got, []string{targetPlatform}) {
		t.Errorf("addressees beside the count: %v, want platform once", got)
	}
	if got := chainChildCount(rec, "other"); got == nil || *got != 1 {
		t.Errorf("the other chain: %s, want 1", childCountString(got))
	}
	if got := chainChildCount(rec, "missing"); got != nil {
		t.Errorf("an unknown task: %s, want nil", childCountString(got))
	}
	if got := chainChildCount(&SessionRecord{Tasks: []TaskRef{{ID: "solo"}}}, "solo"); got == nil || *got != 0 {
		t.Errorf("no delegation: %s, want 0", childCountString(got))
	}
}

// childCountString is a child count as a failure message prints it.
func childCountString(n *int) string {
	if n == nil {
		return "nil"
	}
	return strconv.Itoa(*n)
}

// The door's one deliverable is the last turn's answer; earlier turns are
// history posts.
func TestTurnAnswersPostAndOnlyTheLastIsDelivered(t *testing.T) {
	t.Parallel()
	r, _, obs := startObservedRig(t, nil)
	conv := "discord:g1/obs-turns"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "ot-1", Text: "check the fleet"}
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	_ = exec.PublishStatus(context.Background(), lib.StateWorking, false)
	publishTurnAnswer(t, r, origin, "platform", 1, "first answer")
	waitFor(t, "turn posted", postedContaining(r, "first answer"))
	completeTask(t, exec, "last answer")
	waitFor(t, "terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
	var delivered []string
	for _, e := range obs.events() {
		if e.kind == "delivered" {
			delivered = append(delivered, e.text)
		}
	}
	if len(delivered) != 1 || delivered[0] != "last answer" {
		t.Fatalf("deliverables %q, want the last turn's answer once", delivered)
	}
}

// turnSessionPod names the pod that ran a task this conversation owns: the
// record's pod when the task was published to it, "" when it went elsewhere
// (the platform, or an earlier pod), and nil for a task the record doesn't
// own, so another conversation's task never yields this one's pod (#7653).
func TestTurnSessionPodNamesOnlyTheConversationsOwnPod(t *testing.T) {
	rec := &SessionRecord{
		Key:     "inject:mine",
		PodName: "chat-heron-1a2b",
		Tasks: []TaskRef{
			{ID: "task-now", Addressee: "chat-heron-1a2b"},
			{ID: "task-before", Addressee: "chat-otter-9z"},
			{ID: "task-platform", Addressee: "platform"},
		},
	}
	for _, tc := range []struct {
		task string
		want *string
	}{
		{"task-now", podName("chat-heron-1a2b")},
		{"task-before", podName("")},
		{"task-platform", podName("")},
		{"task-of-another-conversation", nil},
	} {
		got := turnSessionPod(rec, tc.task)
		if (got == nil) != (tc.want == nil) || (got != nil && *got != *tc.want) {
			t.Errorf("turnSessionPod(%s) = %v, want %v", tc.task, podDeref(got), podDeref(tc.want))
		}
	}
	if got := turnSessionPod(&SessionRecord{Key: "inject:platform", Tasks: []TaskRef{{ID: "t", Addressee: "platform"}}}, "t"); got == nil || *got != "" {
		t.Errorf("a record with no pod = %v, want \"\"", podDeref(got))
	}
}

func podName(s string) *string { return &s }

func podDeref(p *string) string {
	if p == nil {
		return "<nil>"
	}
	return *p
}

// A delegating turn's wake can move the conversation to a fresh pod when it
// can't reuse the live one (startWake → freshIncarnation): the root task stays
// addressed to the old pod, and the wake to the new one, which finished the
// turn. turnSessionPod follows the chain to its latest front-door task, the
// root or its last wake, as the probe's own stream read does (#7656 review).
func TestTurnSessionPodFollowsTheChainToTheWakesPod(t *testing.T) {
	moved := &SessionRecord{
		Key:     "inject:mine",
		PodName: "chat-fresh-2",
		Tasks: []TaskRef{
			{ID: "root", Addressee: "chat-old-1"},
			{ID: "child", Addressee: "platform", Role: taskRoleChild, RootTaskID: "root"},
			{ID: "wake", Addressee: "chat-fresh-2", Role: taskRoleWake, RootTaskID: "root"},
		},
	}
	if got := turnSessionPod(moved, "root"); got == nil || *got != "chat-fresh-2" {
		t.Errorf("root read after a wake on a fresh pod = %v, want chat-fresh-2", podDeref(got))
	}
	running := &SessionRecord{
		Key:     "inject:mine",
		PodName: "chat-old-1",
		Tasks: []TaskRef{
			{ID: "root", Addressee: "chat-old-1"},
			{ID: "child", Addressee: "platform", Role: taskRoleChild, RootTaskID: "root"},
		},
	}
	if got := turnSessionPod(running, "root"); got == nil || *got != "chat-old-1" {
		t.Errorf("root read while its child runs = %v, want chat-old-1 (the child's platform is not a session pod)", podDeref(got))
	}
	// Another conversation's chain still yields nothing.
	if got := turnSessionPod(moved, "someone-elses-root"); got != nil {
		t.Errorf("an unowned task = %v, want nil", podDeref(got))
	}
}
