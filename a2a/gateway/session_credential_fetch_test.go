package gateway

import (
	"context"
	"errors"
	"net"
	"net/url"
	"os"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// coldTurn submits a person's own first turn on a conversation whose pod is
// spawned after the submission, then makes the pod's UID readable, as it is
// once the pod runs. It returns the task, the submission's parts and the pod.
func (c *credRig) coldTurn(t *testing.T, key, pod string) (string, []lib.Part) {
	t.Helper()
	rec := &SessionRecord{Key: key, ContextID: "ctx-" + pod, Kind: "group", Profile: sessionProfile,
		SessionRouted: true, BusSession: pod, Addressee: pod}
	taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
	c.spawn.setUID(pod, credPodUID)
	waitFor(t, "the conversation to record its pod", func() bool {
		got, err := c.g.reg.Get(context.Background(), key)
		return err == nil && got != nil && got.PodName == pod
	})
	return taskID, parts
}

func (c *credRig) ask(t *testing.T, pod, taskID string) lib.SessionTurnCredentialAnswer {
	t.Helper()
	data, err := lib.MarshalSessionTurnCredentialAsk(lib.SessionTurnCredentialAsk{Task: taskID})
	if err != nil {
		t.Fatal(err)
	}
	return c.g.handleSessionCredentialAsk(context.Background(), pod, data)
}

func (c *credRig) taskRef(t *testing.T, key, taskID string) TaskRef {
	t.Helper()
	rec, err := c.g.reg.Get(context.Background(), key)
	if err != nil || rec == nil {
		t.Fatalf("reading %s: %v", key, err)
	}
	ref, ok := rec.TaskRefFor(taskID)
	if !ok {
		t.Fatalf("%s holds no task %s", key, taskID)
	}
	return ref
}

// A cold pod's first turn carries the due marker and no credential, and its
// entry says it is due; a turn that got its credential carries no marker.
func TestSessionCredentialDue_ACodePodsFirstTurnCarriesTheMarker(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	key, pod := "discord:g1/t-due-cold", "chat-otter-0101"
	taskID, parts := c.coldTurn(t, key, pod)
	if hasSessionCredential(t, parts) {
		t.Fatal("a cold pod's first turn carried a credential")
	}
	if due, err := lib.SessionTurnCredentialDueOf(parts); err != nil || !due {
		t.Fatalf("due = %v, %v; want the marker", due, err)
	}
	if ref := c.taskRef(t, key, taskID); !ref.SessionCredentialDue || ref.SessionCredential != nil {
		t.Fatalf("entry due=%v credential=%v; want due and none yet", ref.SessionCredentialDue, ref.SessionCredential)
	}

	live := c.liveSessionRecord(t, "discord:g1/t-due-live", "chat-otter-0102")
	_, liveParts := c.submitTurn(t, live, humanSessionTurn())
	if due, _ := lib.SessionTurnCredentialDueOf(liveParts); due {
		t.Fatal("a turn that carried its credential also carried the due marker")
	}
}

// A turn whose mint failed for any reason but a cold pod gets no marker: the
// pod's ask could not fix an unreadable seed.
func TestSessionCredentialDue_AnotherMintFailureCarriesNoMarker(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	if err := os.Remove(c.seed); err != nil {
		t.Fatal(err)
	}
	rec := c.liveSessionRecord(t, "discord:g1/t-due-noseed", "chat-otter-0103")
	_, parts := c.submitTurn(t, rec, humanSessionTurn())
	if due, _ := lib.SessionTurnCredentialDueOf(parts); due {
		t.Fatal("a live pod's turn whose mint failed carried the due marker")
	}
}

// A turn that does not qualify for a credential gets no marker either.
func TestSessionCredentialDue_ATurnThatDoesNotQualifyCarriesNoMarker(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, func(cfg *Config) { cfg.MintRunClaims = false })
	_, parts := c.coldTurn(t, "discord:g1/t-due-off", "chat-otter-0104")
	if due, _ := lib.SessionTurnCredentialDueOf(parts); due {
		t.Fatal("a turn with the mint off carried the due marker")
	}
}

// The pod's ask mints the turn's credential, bound to the pod that asked and
// its UID, records it on the entry before answering (so the turn's end
// revokes it) and clears the mark; a second ask is refused.
func TestSessionCredentialAsk_MintsOnceForThePodThatAsked(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	key, pod := "discord:g1/t-ask-ok", "chat-otter-0111"
	taskID, _ := c.coldTurn(t, key, pod)

	ans := c.ask(t, pod, taskID)
	if ans.Token == "" {
		t.Fatalf("the ask was refused: %q", ans.Refused)
	}
	keys, err := taskcred.ParseSessionKeys(c.pub)
	if err != nil {
		t.Fatal(err)
	}
	claims, err := taskcred.VerifySession(ans.Token, keys, time.Now(), taskcred.DefaultMaxLifetime, taskcred.Skew)
	if err != nil {
		t.Fatalf("VerifySession: %v", err)
	}
	if claims.Pod != pod || claims.PodUID != credPodUID || claims.Task != taskID || !claims.Interactive {
		t.Fatalf("claims pod=%q uid=%q task=%q interactive=%v", claims.Pod, claims.PodUID, claims.Task, claims.Interactive)
	}
	if claims.Requester == nil || claims.Requester.Subject != rigRequester.Subject {
		t.Fatalf("claims requester %+v, want the turn's", claims.Requester)
	}
	ref := c.taskRef(t, key, taskID)
	if ref.SessionCredential == nil || ref.SessionCredential.ID != claims.ID || ref.SessionCredentialDue {
		t.Fatalf("entry credential=%+v due=%v; want the minted jti recorded and the mark cleared", ref.SessionCredential, ref.SessionCredentialDue)
	}
	if again := c.ask(t, pod, taskID); again.Token != "" {
		t.Fatal("a second ask minted a second credential")
	}
}

// Every refusal leaves the turn without a credential and mints nothing.
func TestSessionCredentialAsk_RefusesEveryOtherCase(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)

	t.Run("another pod's ask", func(t *testing.T) {
		key := "discord:g1/t-ask-other"
		taskID, _ := c.coldTurn(t, key, "chat-otter-0121")
		c.spawn.setUID("chat-otter-0999", credPodUID)
		if ans := c.ask(t, "chat-otter-0999", taskID); ans.Token != "" || ans.Refused != askNotThisPods || ans.Retry {
			t.Fatalf("answer %+v; want the final not-this-pod's refusal", ans)
		}
		if ref := c.taskRef(t, key, taskID); ref.SessionCredential != nil || !ref.SessionCredentialDue {
			t.Fatal("a refused ask changed the entry")
		}
	})
	t.Run("an unknown task", func(t *testing.T) {
		// The same reason as another conversation's task: which it was
		// tells a pod nothing.
		if ans := c.ask(t, "chat-otter-0121", "task-nobody-holds"); ans.Token != "" || ans.Refused != askNotThisPods || ans.Retry {
			t.Fatalf("answer %+v; want the final not-this-pod's refusal", ans)
		}
	})
	t.Run("a turn not due one", func(t *testing.T) {
		rec := c.liveSessionRecord(t, "discord:g1/t-ask-live", "chat-otter-0122")
		taskID, _ := c.submitTurn(t, rec, humanSessionTurn())
		if ans := c.ask(t, "chat-otter-0122", taskID); ans.Token != "" {
			t.Fatal("a turn that carried its credential got a second one")
		}
	})
	t.Run("a turn not due one and carrying none", func(t *testing.T) {
		// Its own rig: submitted with the mint off, so not due, then switched on.
		late := startCredRig(t, func(cfg *Config) { cfg.MintRunClaims = false })
		key, pod := "discord:g1/t-ask-notdue", "chat-otter-0126"
		taskID, _ := late.coldTurn(t, key, pod)
		late.g.cfg.MintRunClaims = true
		if ans := late.ask(t, pod, taskID); ans.Token != "" || ans.Refused != "the turn is not due a credential" {
			t.Fatalf("answer %+v; want the not-due refusal", ans)
		}
	})
	t.Run("a turn due one that already has one", func(t *testing.T) {
		// Only a mix of gateway versions writes this; the ask still mints once.
		key, pod := "discord:g1/t-ask-both", "chat-otter-0127"
		taskID, _ := c.coldTurn(t, key, pod)
		rec, _ := c.g.reg.Get(context.Background(), key)
		for i := range rec.Tasks {
			if rec.Tasks[i].ID == taskID {
				rec.Tasks[i].SessionCredential = &SessionCredentialRef{ID: "jti-earlier", Expires: time.Now().Add(time.Hour).Unix()}
			}
		}
		if err := c.g.reg.Put(context.Background(), rec); err != nil {
			t.Fatal(err)
		}
		if ans := c.ask(t, pod, taskID); ans.Token != "" || ans.Refused != "the turn's credential was already minted" {
			t.Fatalf("answer %+v; want the already-minted refusal", ans)
		}
	})
	t.Run("an ended turn", func(t *testing.T) {
		key, pod := "discord:g1/t-ask-ended", "chat-otter-0123"
		taskID, _ := c.coldTurn(t, key, pod)
		rec, _ := c.g.reg.Get(context.Background(), key)
		rec.MarkTerminalObserved(taskID)
		if err := c.g.reg.Put(context.Background(), rec); err != nil {
			t.Fatal(err)
		}
		if ans := c.ask(t, pod, taskID); ans.Token != "" {
			t.Fatal("an ended turn got a credential")
		}
	})
	t.Run("a pod UID read that fails for good", func(t *testing.T) {
		// A pod the API says is gone won't run later: the refusal is
		// final, so the turn doesn't wait out the window. (The pods a
		// read finds not live are classified in
		// TestSessionPodUIDTransient_OnlyAPodThatWillNeverRunIsFinal.)
		key, pod := "discord:g1/t-ask-gone", "chat-otter-0129"
		taskID, _ := c.coldTurn(t, key, pod)
		c.spawn.mu.Lock()
		c.spawn.uidErr = apierrors.NewNotFound(schema.GroupResource{Resource: "pods"}, pod)
		c.spawn.mu.Unlock()
		defer func() { c.spawn.mu.Lock(); c.spawn.uidErr = nil; c.spawn.mu.Unlock() }()
		if ans := c.ask(t, pod, taskID); ans.Token != "" || ans.Refused == "" || ans.Retry {
			t.Fatalf("answer %+v; want a final refusal", ans)
		}
	})
	t.Run("a turn a stop detached", func(t *testing.T) {
		// stoptree detaches a stopped turn without always marking it
		// canceled; detached is ended.
		key, pod := "discord:g1/t-ask-detached", "chat-otter-0128"
		taskID, _ := c.coldTurn(t, key, pod)
		rec, _ := c.g.reg.Get(context.Background(), key)
		rec.ActiveTask.Detached = true
		if err := c.g.reg.Put(context.Background(), rec); err != nil {
			t.Fatal(err)
		}
		if ans := c.ask(t, pod, taskID); ans.Token != "" || ans.Refused != "the turn has ended" {
			t.Fatalf("answer %+v; want the ended-turn refusal", ans)
		}
	})
	t.Run("an ask that is not well formed", func(t *testing.T) {
		if ans := c.g.handleSessionCredentialAsk(context.Background(), "chat-otter-0121", []byte(`{"task":"a.b"}`)); ans.Token != "" {
			t.Fatal("a malformed ask got a credential")
		}
	})
	t.Run("the mint turned off since the submission", func(t *testing.T) {
		// Its own rig: the switch is flipped on this gateway alone.
		off := startCredRig(t, nil)
		key, pod := "discord:g1/t-ask-off", "chat-otter-0124"
		taskID, _ := off.coldTurn(t, key, pod)
		off.g.cfg.MintRunClaims = false
		if ans := off.ask(t, pod, taskID); ans.Token != "" {
			t.Fatal("a gateway with the mint off minted on an ask")
		}
	})
	t.Run("a pod UID that can't be read", func(t *testing.T) {
		key, pod := "discord:g1/t-ask-nouid", "chat-otter-0125"
		taskID, _ := c.coldTurn(t, key, pod)
		c.spawn.mu.Lock()
		c.spawn.uidErr = context.DeadlineExceeded
		c.spawn.mu.Unlock()
		defer func() { c.spawn.mu.Lock(); c.spawn.uidErr = nil; c.spawn.mu.Unlock() }()
		// The pod not Running in the API yet reads the same way: the turn
		// stays due, so the worker is told to ask again.
		if ans := c.ask(t, pod, taskID); ans.Token != "" || !ans.Retry {
			t.Fatalf("answer %+v; want a refusal to ask again", ans)
		}
		if ref := c.taskRef(t, key, taskID); ref.SessionCredential != nil || !ref.SessionCredentialDue {
			t.Fatalf("a failed mint changed the entry: credential=%+v due=%v", ref.SessionCredential, ref.SessionCredentialDue)
		}
	})
}

func mustAsk(t *testing.T, taskID string) []byte {
	t.Helper()
	data, err := lib.MarshalSessionTurnCredentialAsk(lib.SessionTurnCredentialAsk{Task: taskID})
	if err != nil {
		t.Fatal(err)
	}
	return data
}

// Over the bus: the gateway answers an ask on the pod's own reply namespace,
// and drops one that names any other reply subject.
func TestSessionCredentialAsk_AnsweredOnThePodsOwnReplySubjectAlone(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	key, pod := "discord:g1/t-ask-bus", "chat-otter-0131"
	taskID, _ := c.coldTurn(t, key, pod)
	nc, err := nats.Connect(c.url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()

	// Another pod's reply namespace: no answer.
	other := lib.SessionTurnCredentialReplySubject("chat-otter-0999", "r1")
	otherSub, err := nc.SubscribeSync(other)
	if err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the gateway's ask subscription", func() bool {
		_ = nc.PublishRequest(lib.SessionTurnCredentialAskSubject(pod), other, mustAsk(t, taskID))
		_ = nc.Flush()
		return true
	})
	if m, err := otherSub.NextMsg(1500 * time.Millisecond); err == nil {
		t.Fatalf("the gateway answered on another pod's namespace: %s", m.Data)
	}
	if ref := c.taskRef(t, key, taskID); ref.SessionCredential != nil {
		t.Fatal("an ask with a foreign reply subject minted a credential")
	}

	// Its own: the credential.
	reply := lib.SessionTurnCredentialReplySubject(pod, "r2")
	sub, err := nc.SubscribeSync(reply)
	if err != nil {
		t.Fatal(err)
	}
	var ans lib.SessionTurnCredentialAnswer
	waitFor(t, "the gateway's answer", func() bool {
		if err := nc.PublishRequest(lib.SessionTurnCredentialAskSubject(pod), reply, mustAsk(t, taskID)); err != nil {
			return false
		}
		m, err := sub.NextMsg(time.Second)
		if err != nil {
			return false
		}
		ans, err = lib.ParseSessionTurnCredentialAnswer(m.Data)
		return err == nil
	})
	if ans.Token == "" {
		t.Fatalf("the gateway refused the pod's own ask: %q", ans.Refused)
	}
}

// A turn the relay has ended is refused, even to an ask whose route lookup
// resolved before the end (the review's race: the task index read happens
// outside the session lock), and its end clears the due mark, so nothing is
// minted after the turn-end revocation ran.
func TestSessionCredentialAsk_ATurnTheRelayEndedIsRefused(t *testing.T) {
	t.Parallel()
	for _, state := range []lib.TaskState{lib.StateCompleted, lib.StateFailed} {
		t.Run(string(state), func(t *testing.T) {
			t.Parallel()
			c := startCredRig(t, nil)
			key, pod := "discord:g1/t-ask-relayend-"+string(state), "chat-otter-0141"
			taskID, _ := c.coldTurn(t, key, pod)
			exec := c.execFor(t, c.submission(t, pod, taskID), pod)
			if err := exec.PublishStatus(context.Background(), state, true); err != nil {
				t.Fatal(err)
			}
			waitFor(t, "the relay to end the turn", func() bool {
				rec, err := c.g.reg.Get(context.Background(), key)
				return err == nil && rec != nil && (rec.ActiveTask == nil || rec.ActiveTask.TaskID != taskID)
			})
			if ref := c.taskRef(t, key, taskID); ref.SessionCredentialDue {
				t.Fatal("the turn's end left it due a credential")
			}
			// The lookup that resolved before the end, put back.
			c.g.mu.Lock()
			c.g.taskSessions[taskID] = key
			c.g.mu.Unlock()
			if ans := c.ask(t, pod, taskID); ans.Token != "" || ans.Refused != "the turn has ended" {
				t.Fatalf("answer %+v; want the ended-turn refusal", ans)
			}
			if ref := c.taskRef(t, key, taskID); ref.SessionCredential != nil {
				t.Fatal("an ended turn was minted a credential")
			}
		})
	}
}

// A live turn's ask is still answered: the active-task rule refuses only what
// has ended or isn't running here.
func TestSessionCredentialAsk_TheActiveTurnIsAnswered(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	key, pod := "discord:g1/t-ask-active", "chat-otter-0142"
	taskID, _ := c.coldTurn(t, key, pod)
	rec, _ := c.g.reg.Get(context.Background(), key)
	if rec.ActiveTask == nil || rec.ActiveTask.TaskID != taskID {
		t.Fatalf("the cold turn is not the active task: %+v", rec.ActiveTask)
	}
	if ans := c.ask(t, pod, taskID); ans.Token == "" {
		t.Fatalf("the active turn's ask was refused: %q", ans.Refused)
	}
}

// The credential expires at the turn's own deadline, counted from its start,
// not from the ask: a slow pod start doesn't lengthen it.
func TestSessionCredentialAsk_TheExpiryRunsFromTheTurnsStart(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	key, pod := "discord:g1/t-ask-expiry", "chat-otter-0143"
	taskID, _ := c.coldTurn(t, key, pod)
	started := time.Now().Add(-10 * time.Minute).UTC()
	rec, _ := c.g.reg.Get(context.Background(), key)
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == taskID {
			rec.Tasks[i].StartedAt = started
		}
	}
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	ans := c.ask(t, pod, taskID)
	if ans.Token == "" {
		t.Fatalf("refused: %q", ans.Refused)
	}
	keys, _ := taskcred.ParseSessionKeys(c.pub)
	claims, err := taskcred.VerifySession(ans.Token, keys, time.Now(), taskcred.DefaultMaxLifetime, taskcred.Skew)
	if err != nil {
		t.Fatalf("VerifySession: %v", err)
	}
	want := started.Add(c.g.cfg.TaskDeadline).Add(taskcred.Skew)
	if d := claims.Expires.Sub(want); d > time.Second || d < -time.Second {
		t.Fatalf("expires %v, want the turn's start plus its deadline and skew, %v", claims.Expires, want)
	}
}

// The in-flight bound: one ask per pod at a time, and no more than the cap
// across pods; a released slot is reusable.
func TestSessionCredentialAsks_BoundsAsksPerPodAndOverall(t *testing.T) {
	s := newSessionCredentialAsks(2)
	if !s.take("pod-a") {
		t.Fatal("a first ask was refused a slot")
	}
	if s.take("pod-a") {
		t.Fatal("a second ask from the same pod got a slot while its first was in hand")
	}
	if !s.take("pod-b") {
		t.Fatal("another pod's ask was refused a free slot")
	}
	if s.take("pod-c") {
		t.Fatal("an ask past the bound got a slot")
	}
	s.release("pod-a")
	if !s.take("pod-c") || !func() bool { s.release("pod-c"); return s.take("pod-a") }() {
		t.Fatal("a released slot was not reusable")
	}
}

// The credential is recorded before it is answered: a record that can't be
// written is a refusal to ask again and never the token, and a write a newer
// gateway term fenced answers nothing, since that term answers.
func TestSessionCredentialAsk_AnUnrecordedCredentialIsNeverAnswered(t *testing.T) {
	t.Parallel()
	for name, putErr := range map[string]error{"a failed write": errors.New("kv unavailable"), "a fenced write": ErrFenced} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			c := startCredRig(t, nil)
			key, pod := "discord:g1/t-ask-unrecorded", "chat-otter-0151"
			taskID, _ := c.coldTurn(t, key, pod)
			var puts atomic.Int32
			c.g.reg.beforePut = func(*SessionRecord) error {
				puts.Add(1)
				return putErr
			}
			ans := c.ask(t, pod, taskID)
			c.g.reg.beforePut = nil
			if puts.Load() == 0 {
				t.Fatal("the ask never tried to record the credential")
			}
			if ans.Token != "" {
				t.Fatal("a credential no record holds was answered")
			}
			if errors.Is(putErr, ErrFenced) {
				if ans != (lib.SessionTurnCredentialAnswer{}) {
					t.Fatalf("answer %+v; want none from a fenced term", ans)
				}
			} else if ans.Refused == "" || !ans.Retry {
				t.Fatalf("answer %+v; want a refusal to ask again", ans)
			}
			if ref := c.taskRef(t, key, taskID); ref.SessionCredential != nil || !ref.SessionCredentialDue {
				t.Fatalf("entry credential=%+v due=%v; want it untouched and still due", ref.SessionCredential, ref.SessionCredentialDue)
			}
		})
	}
}

// A credential minted on an ask is revoked at the turn's end, as one its
// submission carried would be: its jti and expiry go out on the turn-end
// subject.
func TestSessionCredentialAsk_TheTurnsEndRevokesTheFetchedCredential(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	ends := watchTurnEnds(t, c.url)
	key, pod := "discord:g1/t-ask-revoked", "chat-otter-0152"
	taskID, _ := c.coldTurn(t, key, pod)
	ans := c.ask(t, pod, taskID)
	if ans.Token == "" {
		t.Fatalf("the ask was refused: %q", ans.Refused)
	}
	minted := c.taskRef(t, key, taskID).SessionCredential
	if minted == nil {
		t.Fatal("the minted credential was not recorded")
	}
	exec := c.execFor(t, c.submission(t, pod, taskID), pod)
	if err := exec.PublishStatus(context.Background(), lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the turn's end to revoke the fetched credential", func() bool {
		recs, _ := ends.all()
		for _, r := range recs {
			if r.JTI == minted.ID && r.Exp == minted.Expires {
				return true
			}
		}
		return false
	})
}

// A read that fails, of the task index or of the conversation, says nothing
// about whose the turn is: the worker is told to ask again, and the turn
// stays due.
func TestSessionCredentialAsk_AFailedReadIsAskedAgain(t *testing.T) {
	t.Parallel()
	for _, what := range []string{"task", "get"} {
		t.Run(what, func(t *testing.T) {
			t.Parallel()
			c := startCredRig(t, nil)
			key, pod := "discord:g1/t-ask-read-"+what, "chat-otter-0153"
			taskID, _ := c.coldTurn(t, key, pod)
			if what == "task" {
				// The in-memory index a new gateway term starts without.
				c.g.mu.Lock()
				delete(c.g.taskSessions, taskID)
				c.g.mu.Unlock()
			}
			var reads atomic.Int32
			c.g.reg.beforeRead = func(w string) error {
				if w != what {
					return nil
				}
				reads.Add(1)
				return errors.New("kv unavailable")
			}
			ans := c.ask(t, pod, taskID)
			c.g.reg.beforeRead = nil
			if reads.Load() == 0 {
				t.Fatalf("the ask never read the %s", what)
			}
			if ans.Token != "" || ans.Refused == "" || !ans.Retry {
				t.Fatalf("answer %+v; want a refusal to ask again", ans)
			}
			if ref := c.taskRef(t, key, taskID); ref.SessionCredential != nil || !ref.SessionCredentialDue {
				t.Fatal("a failed read changed the entry")
			}
			if again := c.ask(t, pod, taskID); again.Token == "" {
				t.Fatalf("the next ask, with the reads back, was refused: %+v", again)
			}
		})
	}
}

// A pod still Pending, or not yet given a UID, may run: its UID read is
// transient. A finished or deleted pod is not.
func TestSessionPodUID_APendingPodIsNotRunningYet(t *testing.T) {
	pod := func(phase corev1.PodPhase, uid string, deleting bool) *corev1.Pod {
		p := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "chat-otter-0154", UID: types.UID(uid), Labels: map[string]string{labelRole: sessionRole}},
			Status: corev1.PodStatus{Phase: phase}}
		if deleting {
			now := metav1.Now()
			p.DeletionTimestamp = &now
		}
		return p
	}
	for name, tc := range map[string]struct {
		pod       *corev1.Pod
		transient bool
	}{
		"pending":       {pod(corev1.PodPending, "u1", false), true},
		"no phase yet":  {pod("", "u1", false), true},
		"no uid yet":    {pod(corev1.PodRunning, "", false), true},
		"succeeded":     {pod(corev1.PodSucceeded, "u1", false), false},
		"failed":        {pod(corev1.PodFailed, "u1", false), false},
		"being deleted": {pod(corev1.PodPending, "u1", true), false},
	} {
		t.Run(name, func(t *testing.T) {
			_, err := sessionPodUID(tc.pod)
			if err == nil || sessionPodUIDTransient(err) != tc.transient {
				t.Fatalf("err %v, transient %v; want transient %v", err, sessionPodUIDTransient(err), tc.transient)
			}
		})
	}
}

// The pod check under the lock is the one the mint is decided on: with the
// plain read before it failing, another pod's ask is still refused.
func TestSessionCredentialAsk_TheLockedPodCheckRefusesAnotherPodAlone(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	key, pod := "discord:g1/t-ask-locked", "chat-otter-0155"
	taskID, _ := c.coldTurn(t, key, pod)
	c.spawn.setUID("chat-otter-0998", credPodUID)
	var gets atomic.Int32
	c.g.reg.beforeRead = func(w string) error {
		if w == "get" && gets.Add(1) == 1 {
			return errors.New("kv unavailable") // the plain read before the lock
		}
		return nil
	}
	ans := c.ask(t, "chat-otter-0998", taskID)
	c.g.reg.beforeRead = nil
	if gets.Load() < 2 {
		t.Fatalf("%d record reads; want the plain read and the locked one", gets.Load())
	}
	if ans.Token != "" || ans.Refused != askNotThisPods || ans.Retry {
		t.Fatalf("answer %+v; want the final not-this-pod's refusal", ans)
	}
	if ref := c.taskRef(t, key, taskID); ref.SessionCredential != nil || !ref.SessionCredentialDue {
		t.Fatal("a refused ask changed the entry")
	}
}

// A failed pod read is asked again unless the pod will never run: the API
// says it is gone or forbidden, or it is not a live session pod. A refused
// or reset connection while the API server restarts, a throttle or a server
// error may pass.
func TestSessionPodUIDTransient_OnlyAPodThatWillNeverRunIsFinal(t *testing.T) {
	pods := schema.GroupResource{Resource: "pods"}
	refused := &url.Error{Op: "Get", URL: "https://10.0.0.1/api/v1/pods/x", Err: &net.OpError{Op: "dial", Net: "tcp", Err: syscall.ECONNREFUSED}}
	for name, tc := range map[string]struct {
		err       error
		transient bool
	}{
		"not running yet":    {errSessionPodNotYet, true},
		"connection refused": {refused, true},
		"deadline":           {context.DeadlineExceeded, true},
		"throttled":          {apierrors.NewTooManyRequests("slow down", 1), true},
		"unavailable":        {apierrors.NewServiceUnavailable("restarting"), true},
		"server error":       {apierrors.NewInternalError(errors.New("etcd")), true},
		"server timeout":     {apierrors.NewTimeoutError("busy", 1), true},
		"not found":          {apierrors.NewNotFound(pods, "x"), false},
		"forbidden":          {apierrors.NewForbidden(pods, "x", errors.New("rbac")), false},
		"not a session pod":  {sessionPodUIDErr(t, func(p *corev1.Pod) { p.Labels = nil }), false},
		"finished":           {sessionPodUIDErr(t, func(p *corev1.Pod) { p.Status.Phase = corev1.PodSucceeded }), false},
		"being deleted":      {sessionPodUIDErr(t, func(p *corev1.Pod) { now := metav1.Now(); p.DeletionTimestamp = &now }), false},
	} {
		t.Run(name, func(t *testing.T) {
			if got := sessionPodUIDTransient(tc.err); got != tc.transient {
				t.Fatalf("sessionPodUIDTransient(%v) = %v, want %v", tc.err, got, tc.transient)
			}
		})
	}
}

func sessionPodUIDErr(t *testing.T, change func(*corev1.Pod)) error {
	t.Helper()
	p := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "chat-otter-0156", UID: "u1", Labels: map[string]string{labelRole: sessionRole}},
		Status: corev1.PodStatus{Phase: corev1.PodRunning}}
	change(p)
	_, err := sessionPodUID(p)
	if err == nil {
		t.Fatal("the pod was judged live")
	}
	return err
}

// A cold conversation's record reaches the store before its pod's name does:
// the spawn writes the name later, under the session lock. A pod that asks in
// between is told to ask again, not refused, and gets its credential once the
// name lands.
func TestSessionCredentialAsk_APodAskingBeforeItsNameIsStoredAsksAgain(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	key, pod := "discord:g1/t-ask-early", "chat-otter-0157"
	taskID, _ := c.coldTurn(t, key, pod)
	rec, _ := c.g.reg.Get(context.Background(), key)
	rec.PodName = "" // the record as the spawn first wrote it
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	if ans := c.ask(t, pod, taskID); ans.Token != "" || ans.Refused != askReadFailed || !ans.Retry {
		t.Fatalf("answer %+v; want a refusal to ask again", ans)
	}
	rec, _ = c.g.reg.Get(context.Background(), key)
	rec.PodName = pod
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	if ans := c.ask(t, pod, taskID); ans.Token == "" {
		t.Fatalf("the ask after the pod's name landed was refused: %+v", ans)
	}
}
