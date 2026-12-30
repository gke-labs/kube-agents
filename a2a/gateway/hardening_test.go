package gateway

// The tests here pin the fixes from the upstream cut's adversarial pass:
// the spawn-failure supervisor terminal, the route-conditioned steer
// acknowledgement, the stop guards, the detached-task status matcher, the
// pre-delete replay guard, the healed-terminal card, and the session pod's
// seccomp profile.

import (
	"context"
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	k8sfake "k8s.io/client-go/kubernetes/fake"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// TestSpawnFailureClosesTheTaskAsItsSupervisor: the task publish precedes
// the spawn attempt, so a refused pod create (a quota, an API error) used
// to strand the task on the stream with no executor, no pod for Sweep to
// see, and a rolling line stuck at "submitted…" — non-terminal for the
// whole retention window. The supervisor rule applies at creation exactly
// as at deletion: the terminal goes on the stream, the relay renders it,
// and the conversation is free for the next ask.
func TestSpawnFailureClosesTheTaskAsItsSupervisor(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawner(t)
	spawn.failSpawns(errors.New(`pods "chat-x" is forbidden: exceeded quota`))
	conv := "discord:g1/thread-spawnfail"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "sf-1", Text: "Delegate: doomed work"}

	var ref TaskRef
	waitFor(t, "task recorded", func() bool {
		rec, err := r.g.reg.Get(context.Background(), conv)
		if err != nil || rec == nil || len(rec.Tasks) == 0 {
			return false
		}
		ref = rec.Tasks[0]
		return true
	})
	waitFor(t, "supervisor terminal `failed` on the stream", func() bool {
		finals, err := finalsFor(r.url, ref.Addressee, ref.ID)
		return err == nil && len(finals) == 1 && finals[0].Status.State == lib.StateFailed
	})
	// The relay renders the terminal onto the rolling line — the user sees
	// the failure, not an eternal placeholder.
	waitFor(t, "failure rendered to chat", func() bool {
		for _, e := range r.adapter.editTexts() {
			if strings.Contains(e, "failed") {
				return true
			}
		}
		return false
	})
	// Not wedged: the next plain ask starts a fresh task.
	spawn.failSpawns(nil)
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "sf-2", Text: "try again please"}
	waitFor(t, "next task after the failure", func() bool {
		rec, err := r.g.reg.Get(context.Background(), conv)
		return err == nil && rec != nil && len(rec.Tasks) == 2
	})
}

// TestSteerAckIsRouteConditioned: the spec's gateway-authored-posts rule —
// the acknowledgement depends on what the executor will do with the steer:
// the fixed route's executor queues it and answers it next, a session
// worker absorbs it at its next turn boundary if the task is still running.
// Each task has its first event on the stream before the steer: a task with
// none gets a line that promises nothing
// (TestSteerIntoTaskWithNoFirstEventPromisesNoReply).
func TestSteerAckIsRouteConditioned(t *testing.T) {
	t.Parallel()
	t.Run("fixed route says it takes it next", func(t *testing.T) {
		r := startRig(t)
		conv := "discord:g1/thread-ackfixed"
		r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
			AuthorID: "1001", MessageID: "af-1", Text: "check the fleet"}
		origin := r.awaitTask(t, "platform")
		if err := r.execFor(t, origin, "platform").PublishStatus(context.Background(), lib.StateSubmitted, false); err != nil {
			t.Fatal(err)
		}
		r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
			AuthorID: "1001", MessageID: "af-2", Text: "actually only prod"}
		waitFor(t, "fixed-route steer ack", func() bool {
			for _, p := range r.adapter.postTexts() {
				if strings.Contains(p, ackSteerQueued) {
					return true
				}
			}
			return false
		})
	})
	t.Run("session route says the worker absorbs if still running", func(t *testing.T) {
		r, _ := startRigWithSpawnerRoute(t, RouteSession)
		conv := "discord:g1/thread-acksession"
		r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
			AuthorID: "1001", MessageID: "as-1", Text: "check the fleet"}
		var addressee string
		waitFor(t, "session task recorded", func() bool {
			rec, err := r.g.reg.Get(context.Background(), conv)
			if err == nil && rec != nil && rec.ActiveTask != nil {
				addressee = rec.Addressee
				return true
			}
			return false
		})
		origin := r.awaitTask(t, addressee)
		if err := r.execFor(t, origin, addressee).PublishStatus(context.Background(), lib.StateSubmitted, false); err != nil {
			t.Fatal(err)
		}
		r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
			AuthorID: "1001", MessageID: "as-2", Text: "actually only prod"}
		waitFor(t, "session-route steer ack", func() bool {
			for _, p := range r.adapter.postTexts() {
				if strings.Contains(p, ackSteerSession) {
					return true
				}
			}
			return false
		})
	})
}

// TestStopWithNothingToStopStartsNoTask: a stop word with nothing running —
// first contact, or the impatient second "stop" while a cancel awaits its
// terminal — must be answered deterministically, never published as a task
// that literally reads "stop".
func TestStopWithNothingToStopStartsNoTask(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:g1/thread-stopguard"

	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "sg-1", Text: "stop"}
	waitFor(t, "bare stop answered", func() bool {
		for _, p := range r.adapter.postTexts() {
			// The plain reply: a conversation that never ran a task has
			// no card of its own to mention (gke-labs#3263).
			if p == nothingRunningNotice {
				return true
			}
		}
		return false
	})
	rec, err := r.g.reg.Get(context.Background(), conv)
	if err != nil {
		t.Fatal(err)
	}
	if rec != nil && (rec.ActiveTask != nil || len(rec.Tasks) != 0) {
		t.Fatalf("bare stop started a task: %+v", rec)
	}

	// A real task, a real stop, then the impatient second stop.
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "sg-2", Text: "run the audit"}
	r.awaitTask(t, "platform")
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "sg-3", Text: "stop"}
	waitFor(t, "task detached", func() bool {
		rec, err := r.g.reg.Get(context.Background(), conv)
		return err == nil && rec != nil && rec.ActiveTask != nil && rec.ActiveTask.Detached
	})
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "sg-4", Text: "stop"}
	waitFor(t, "second stop answered", func() bool {
		for _, p := range r.adapter.postTexts() {
			if strings.Contains(p, "cancel already sent") {
				return true
			}
		}
		return false
	})
	rec, err = r.g.reg.Get(context.Background(), conv)
	if err != nil {
		t.Fatal(err)
	}
	if len(rec.Tasks) != 1 {
		t.Fatalf("second stop started a task: %d tasks recorded", len(rec.Tasks))
	}
}

// The wide matcher an addressee that refuses follow-ups earns (gh#2723
// items 5 and 16) stays off for a detached task: after a stop, "any update
// on the rollout" is a NEW task even on such an addressee, never a replay
// of the dead one.
func TestAfterAStopTheWideMatcherStaysOffForANoResumeAddressee(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	r.g.mu.Lock()
	r.g.steersRefusedBy["platform"] = true
	r.g.mu.Unlock()
	conv := "discord:g1/thread-detachwide-noresume"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "dn-1", Text: "run the audit"}
	r.awaitTask(t, "platform")
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "dn-2", Text: "stop"}
	waitFor(t, "task detached", func() bool {
		rec, err := r.g.reg.Get(context.Background(), conv)
		return err == nil && rec != nil && rec.ActiveTask != nil && rec.ActiveTask.Detached
	})
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "dn-3", Text: "any update on the rollout"}
	waitFor(t, "new task started", func() bool {
		rec, err := r.g.reg.Get(context.Background(), conv)
		return err == nil && rec != nil && len(rec.Tasks) == 2 &&
			rec.ActiveTask != nil && rec.ActiveTask.Ask == "any update on the rollout"
	})
	for _, p := range r.adapter.postTexts() {
		if strings.Contains(p, "🔎 task") {
			t.Fatalf("a detached task's status was replayed: %q", p)
		}
	}
}

// TestAfterAStopANonExactStatusAskIsANewTask: a detached task gets the exact
// phrase set only, so after a stop a status-shaped but
// non-exact ask is a NEW task, not a replay of the dead one — while the
// exact phrases still answer status.
func TestAfterAStopANonExactStatusAskIsANewTask(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:g1/thread-detachwide"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "dw-1", Text: "run the audit"}
	r.awaitTask(t, "platform")
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "dw-2", Text: "stop"}
	waitFor(t, "task detached", func() bool {
		rec, err := r.g.reg.Get(context.Background(), conv)
		return err == nil && rec != nil && rec.ActiveTask != nil && rec.ActiveTask.Detached
	})
	// Status-shaped but not an exact phrase: a new ask, not a status poke.
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "dw-3", Text: "any update on the rollout"}
	waitFor(t, "new task started", func() bool {
		rec, err := r.g.reg.Get(context.Background(), conv)
		return err == nil && rec != nil && len(rec.Tasks) == 2 &&
			rec.ActiveTask != nil && rec.ActiveTask.Ask == "any update on the rollout"
	})
}

// On the fixed route an interrogative that is not an exact phrase is a
// steer, published to the running task, not answered by replay, while the
// addressee has sent no no-resume refusal (steersRefusedBy; the wide rule
// for an executor that refuses follow-ups is
// TestNoResumeAddresseeGetsTheWideStatusMatcher).
func TestFixedRouteWideAskIsASteer(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:g1/thread-wide"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "w-1", Text: "check the fleet"}
	origin := r.awaitTask(t, "platform")
	_ = r.execFor(t, origin, "platform").PublishStatus(context.Background(), lib.StateWorking, false)
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "w-2", Text: "what is the agent doing"}
	waitFor(t, "steer on the in subject", func() bool { return len(inSubjectEnvelopes(t, r.url, "platform")) == 2 })
	waitFor(t, "ack", postedContaining(r, ackSteerQueued))
	for _, p := range r.adapter.postTexts() {
		if strings.Contains(p, "🔎 task") {
			t.Fatalf("answered by replay: %q", p)
		}
	}
}

// TestPreDeleteGuardKeepsPodWhenReplayFails: a replay failure means an
// existing final could not be ruled out, so the pre-delete path must keep
// the pod and publish nothing — proceeding would risk the second
// `final: true` assertion 10 forbids. TaskNotFound (a real "no events"
// answer) still proceeds; that case is covered by the supervisor tests.
func TestPreDeleteGuardKeepsPodWhenReplayFails(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	rec := &SessionRecord{Key: "discord:g1/thread-guard", ContextID: "ctx-guard",
		BusSession: "chat-guard-0001", Addressee: "chat-guard-0001", PodName: "chat-guard-0001",
		ActiveTask: &ActiveTask{TaskID: "task-guard", CorrelationID: "corr-guard", Detached: true},
		Tasks:      []TaskRef{{ID: "task-guard", Addressee: "chat-guard-0001"}},
	}
	cctx, cancel := context.WithCancel(context.Background())
	cancel() // every TasksGet under this context fails as transport, not TaskNotFound
	if r.g.closeDetachedBeforeDelete(cctx, rec) {
		t.Fatal("closeDetachedBeforeDelete proceeded although replay could not rule out an existing final")
	}
	finals, err := finalsFor(r.url, "chat-guard-0001", "task-guard")
	if err != nil {
		t.Fatal(err)
	}
	if len(finals) != 0 {
		t.Fatalf("a terminal was published despite the replay failure: %+v", finals)
	}
}

// TestHealPostsTheLostTerminal: healing a stale ActiveTask means the render
// was lost (an acked event is never redelivered), so the heal posts the
// replayed status card instead of clearing silently.
func TestHealPostsTheLostTerminal(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:g1/thread-heal"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "h-1", Text: "summarize the fleet"}
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	if err := exec.PublishStatus(ctx, lib.StateSubmitted, false); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	// Wait for the normal retire, then re-inject the stale record the
	// lost-render crash would have left behind.
	waitFor(t, "normal retire", func() bool {
		rec, err := r.g.reg.Get(ctx, conv)
		return err == nil && rec != nil && rec.ActiveTask == nil
	})
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil {
		t.Fatal(err)
	}
	rec.ActiveTask = &ActiveTask{TaskID: origin.TaskID, CorrelationID: origin.CorrelationID,
		Ask: "summarize the fleet", SubmittedAt: time.Now()}
	if err := r.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "h-2", Text: "hello again"}
	waitFor(t, "healed terminal card posted", func() bool {
		for _, p := range r.adapter.postTexts() {
			if strings.Contains(p, origin.TaskID) && strings.Contains(p, string(lib.StateCompleted)) {
				return true
			}
		}
		return false
	})
}

// TestCompletedResultRendersExactlyOnce: the worker adapter has no explicit
// progress tool — assistant text becomes `progress` and the final text
// becomes `result`, so on a single-turn task the SAME text arrives as both
// (W4's documented deviation). The rolling line must therefore drop its
// progress tail at `completed`, where the result is posted separately, or
// the room sees the answer twice — observed live in Discord, 9/3. The
// other terminals post no result, so their tail is genuine context and
// stays.
func TestCompletedResultRendersExactlyOnce(t *testing.T) {
	t.Parallel()
	const answer = "There once was a pod in a queue"
	r := startRig(t)
	conv := "discord:g1/thread-double"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "dr-1", Text: "write me a limerick"}
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	if err := exec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactProgress,
		Parts: []lib.Part{{Kind: "text", Text: answer}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult,
		Parts: []lib.Part{{Kind: "text", Text: answer}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "result posted", func() bool {
		for _, p := range r.adapter.postTexts() {
			if strings.Contains(p, answer) {
				return true
			}
		}
		return false
	})
	waitFor(t, "terminal rolling line", func() bool {
		edits := r.adapter.editTexts()
		return len(edits) > 0 && strings.Contains(edits[len(edits)-1], string(lib.StateCompleted))
	})
	// What the user is left looking at: the posts, plus the FINAL state of
	// the rolling line (intermediate edits are overwritten in place).
	// The answer appears exactly once.
	seen := 0
	for _, p := range r.adapter.postTexts() {
		seen += strings.Count(p, answer)
	}
	edits := r.adapter.editTexts()
	finalLine := edits[len(edits)-1]
	seen += strings.Count(finalLine, answer)
	if seen != 1 {
		t.Fatalf("the answer renders %d times (final line %q, posts %q); want exactly once",
			seen, finalLine, r.adapter.postTexts())
	}
}

// TestNonCompletedTerminalKeepsTheNarrationTail: failed/canceled/rejected
// post no result, so the last narration on the rolling line is genuine
// context there and must survive the completed-tail fix.
func TestNonCompletedTerminalKeepsTheNarrationTail(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:g1/thread-failtail"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "ft-1", Text: "check node pressure"}
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	if err := exec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactProgress,
		Parts: []lib.Part{{Kind: "text", Text: "was checking node pressure"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateFailed, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "failed rolling line keeps the narration", func() bool {
		edits := r.adapter.editTexts()
		if len(edits) == 0 {
			return false
		}
		last := edits[len(edits)-1]
		return strings.Contains(last, string(lib.StateFailed)) &&
			strings.Contains(last, "was checking node pressure")
	})
}

// TestSpawnSetsSeccompRuntimeDefault: the operator's own workloads pin
// seccompProfile RuntimeDefault; a session pod without it is rejected
// outright in a namespace enforcing restricted pod security — which would
// land every spawn in the failure path above.
func TestSpawnSetsSeccompRuntimeDefault(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
		TaskDeadline: 15 * time.Minute}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-1",
		BusSession: "chat-otter-seccomp", Addressee: "chat-otter-seccomp"}
	if _, err := s.Spawn(context.Background(), rec, "task-1", "", 1, false); err != nil {
		t.Fatal(err)
	}
	pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-seccomp", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	psc := pod.Spec.SecurityContext
	if psc == nil || psc.SeccompProfile == nil || psc.SeccompProfile.Type != corev1.SeccompProfileTypeRuntimeDefault {
		t.Fatalf("pod securityContext missing seccompProfile RuntimeDefault: %+v", psc)
	}
	csc := pod.Spec.Containers[0].SecurityContext
	if csc == nil || csc.SeccompProfile == nil || csc.SeccompProfile.Type != corev1.SeccompProfileTypeRuntimeDefault {
		t.Fatalf("container securityContext missing seccompProfile RuntimeDefault: %+v", csc)
	}
}

// A session pod trusts the bus the way the gateway does: the same CA bundle,
// from the same ConfigMap, at the same path, named by NATS_CA_FILE. And it is
// stamped with the transport it was given, the stamp reuse checks.
func TestSpawnHandsTheSessionThePodTheBusCA(t *testing.T) {
	caFile := filepath.Join(t.TempDir(), "ca.crt")
	if err := os.WriteFile(caFile, []byte("ca-one"), 0o600); err != nil {
		t.Fatal(err)
	}
	cs := k8sfake.NewSimpleClientset()
	cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
		TaskDeadline: 15 * time.Minute, NATSURL: "tls://agent-a2a-nats.test-ns.svc:4222",
		NATSCAFile: caFile, NATSCAConfigMap: "agent-a2a-nats-ca-bundle"}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-1",
		BusSession: "chat-otter-tls", Addressee: "chat-otter-tls"}
	if _, err := s.Spawn(context.Background(), rec, "task-1", "", 1, false); err != nil {
		t.Fatal(err)
	}
	pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-tls", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	c := pod.Spec.Containers[0]
	var envCA string
	for _, e := range c.Env {
		if e.Name == lib.EnvNATSCAFile {
			envCA = e.Value
		}
	}
	if envCA != caFile {
		t.Errorf("%s = %q, want %q", lib.EnvNATSCAFile, envCA, caFile)
	}
	var mounted bool
	for _, m := range c.VolumeMounts {
		if m.Name == natsCAVolume && m.MountPath == filepath.Dir(caFile) && m.ReadOnly {
			mounted = true
		}
	}
	if !mounted {
		t.Errorf("no read-only %s mount at %s: %+v", natsCAVolume, filepath.Dir(caFile), c.VolumeMounts)
	}
	var fromConfigMap bool
	for _, v := range pod.Spec.Volumes {
		if v.Name == natsCAVolume && v.ConfigMap != nil && v.ConfigMap.Name == "agent-a2a-nats-ca-bundle" {
			fromConfigMap = true
		}
	}
	if !fromConfigMap {
		t.Errorf("the %s volume does not come from the bundle ConfigMap: %+v", natsCAVolume, pod.Spec.Volumes)
	}
	stamp := pod.Annotations[annoBusTransport]
	if stamp == "" || stamp != s.busTransport() {
		t.Fatalf("bus-transport stamp = %q, want the spawner's %q", stamp, s.busTransport())
	}
	// A CA the kubelet rewrote in place does not move the stamp: the pod
	// reads the bundle on each handshake and heals on its own. A pod spawned
	// with the plaintext URL and no CA has another stamp, and is not reused.
	if err := os.WriteFile(caFile, []byte("ca-two"), 0o600); err != nil {
		t.Fatal(err)
	}
	if s.busTransport() != stamp {
		t.Error("the stamp moved when only the CA bundle's bytes changed")
	}
	plain := &podSpawner{cfg: &Config{NATSURL: "nats://agent-a2a-nats.test-ns.svc:4222"}}
	if plain.busTransport() == stamp {
		t.Error("a plaintext spawner stamps its pods the same as a TLS one")
	}
}

// A session pod handed the exec tier's address is not reused by a gateway that
// hands another one, or none; a gateway that hands none keeps the old stamp.
func TestTheBusTransportStampFollowsTheExecTierAddress(t *testing.T) {
	const execURL = "http://agent-credential-proxy-exec-tier.test-ns.svc.cluster.local:8765"
	base := Config{NATSURL: "tls://agent-a2a-nats.test-ns.svc:4222", NATSCAFile: "/etc/nats-ca/ca.crt"}
	stamp := func(mutate func(*Config)) string {
		cfg := base
		mutate(&cfg)
		return (&podSpawner{cfg: &cfg}).busTransport()
	}
	off := stamp(func(*Config) {})
	viewOff := stamp(func(c *Config) { c.SessionClusterView = true })
	on := stamp(func(c *Config) { c.SessionClusterView = true; c.CredentialProxyExecURL = execURL })
	other := stamp(func(c *Config) { c.SessionClusterView = true; c.CredentialProxyExecURL = execURL + "0" })
	noView := stamp(func(c *Config) { c.CredentialProxyExecURL = execURL })
	if off != viewOff || off != noView {
		t.Errorf("a spawner that hands no exec URL moved the stamp: %s, %s, %s", off, viewOff, noView)
	}
	if on == off || on == other {
		t.Errorf("the stamp does not follow the exec URL a pod is handed: off %s, on %s, other %s", off, on, other)
	}
}

// TestEverySecretSourcedSessionVariableIsNamedForTheWorker: a session pod's
// container takes no envFrom Secret, and every env entry it takes from a
// Secret is named in lib.EnvToolWithheld, so the worker withholds it from
// its tools.
func TestEverySecretSourcedSessionVariableIsNamedForTheWorker(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	cfg := &Config{Namespace: "test-ns", WorkerImage: "img", SessionServiceAccount: "agent-a2a-session",
		TaskDeadline: 15 * time.Minute, KubeProxyURL: "https://kp", UniverseDomain: "example.com"}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
	rec := &SessionRecord{Key: "discord:g1/t", ContextID: "ctx-1", BusSession: "chat-otter-secrets", Addressee: "chat-otter-secrets"}
	if _, err := s.Spawn(context.Background(), rec, "task-1", "", 1, false); err != nil {
		t.Fatal(err)
	}
	pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-otter-secrets", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range append(append([]corev1.Container{}, pod.Spec.InitContainers...), pod.Spec.Containers...) {
		for _, from := range c.EnvFrom {
			if from.SecretRef != nil {
				t.Errorf("container %s takes envFrom Secret %s, whose keys the worker can't be told", c.Name, from.SecretRef.Name)
			}
		}
		listed := map[string]bool{}
		for _, e := range c.Env {
			if e.Name == lib.EnvToolWithheld {
				for _, n := range strings.Split(e.Value, ",") {
					listed[n] = true
				}
			}
		}
		for _, e := range c.Env {
			if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil && !listed[e.Name] {
				t.Errorf("container %s takes %s from a Secret without naming it in %s", c.Name, e.Name, lib.EnvToolWithheld)
			}
		}
	}
	env := withToolWithheldList([]corev1.EnvVar{{Name: "PLAIN", Value: "x"}, {Name: "ACME_DSN", ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{Key: "dsn"}}}})
	if last := env[len(env)-1]; last.Name != lib.EnvToolWithheld || last.Value != "ACME_DSN" {
		t.Errorf("rendered %+v; want %s=ACME_DSN", last, lib.EnvToolWithheld)
	}
}
