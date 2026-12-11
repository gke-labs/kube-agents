package workeradapter

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/internal/busproxy"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// placeTriesPerServer is how many consecutive attempts placeWatcher makes on
// each server before moving to the next. The bus places the consumer's one
// replica on a random caught-up peer (nats-server's createGroupForConsumer
// shuffles the active peers), so each try lands on the pod's own server with
// a chance of about one in three, and all 3*placeTriesPerServer tries miss
// that server with probability (2/3)^(3*placeTriesPerServer).
const placeTriesPerServer = 10

// placedWatcher is a task watcher started on one server of a three-server
// bus, with its consumer's pull pending on the server named holder.
type placedWatcher struct {
	podOn, holder *server.Server
	done          chan shutdownWatchResult
	log           *lockedLog
}

type shutdownWatchResult struct {
	env *lib.Envelope
	err error
}

// placeWatcher starts a watcher for session on each server in turn, trying
// each server placeTriesPerServer consecutive times, until its consumer,
// which has one replica placed by the bus, lands on the pod's own server
// (own) or on another one (!own), and returns once the watcher's pull is
// pending there: the server sends its shutdown notice to pending pulls only.
func placeWatcher(t *testing.T, servers []*server.Server, session string, own bool) placedWatcher {
	t.Helper()
	name := lib.SessionConsumerName(session, lib.SessionConsumerOrigin)
	var tries []*server.Server
	for _, s := range servers {
		for range placeTriesPerServer {
			tries = append(tries, s)
		}
	}
	for _, s := range tries {
		nc, err := nats.Connect(s.ClientURL(), nats.MaxReconnects(-1))
		if err != nil {
			t.Fatalf("raw connect: %v", err)
		}
		t.Cleanup(nc.Close)
		js, err := jetstream.New(nc)
		if err != nil {
			t.Fatal(err)
		}
		logs := &lockedLog{}
		w := &taskWatcher{nc: nc, js: js, log: slog.New(slog.NewTextHandler(logs, nil)), stem: session, addr: session, next: 1, handled: map[string]bool{}}
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
		t.Cleanup(cancel)
		done := make(chan shutdownWatchResult, 1)
		go func() {
			env, _, err := w.nextTask(ctx)
			done <- shutdownWatchResult{env, err}
		}()
		var leader string
		awaitResend(t, "the watcher's pull to be waiting on its consumer", func() bool {
			cctx, ccancel := context.WithTimeout(ctx, time.Second)
			defer ccancel()
			cons, err := js.Consumer(cctx, lib.TasksStream, name)
			if err != nil {
				return false
			}
			info := cons.CachedInfo()
			if info.Cluster == nil || info.NumWaiting == 0 {
				return false
			}
			leader = info.Cluster.Leader
			return leader != ""
		})
		if (leader == s.Name()) == own {
			for _, h := range servers {
				if h.Name() == leader {
					return placedWatcher{podOn: s, holder: h, done: done, log: logs}
				}
			}
		}
		cancel()
		<-done
		// Gone before the next watcher starts, so the wait above cannot
		// read this one's placement for the next one's.
		awaitResend(t, "the last watcher's consumer to be deleted", func() bool {
			cctx, ccancel := context.WithTimeout(context.Background(), time.Second)
			defer ccancel()
			err := js.DeleteConsumer(cctx, lib.TasksStream, name)
			return errors.Is(err, jetstream.ErrConsumerNotFound)
		})
	}
	t.Fatalf("the watcher's consumer never landed where the test needs it (own server: %v) in %d tries", own, len(tries))
	return placedWatcher{}
}

// raiseShutdownDropWait sets shutdownDropWait to a minute and cuts the
// recreate backoff for one test, so a wait for a drop that never comes
// cannot pass for a slow recovery, and a recovery is not slowed by the
// backoff.
func raiseShutdownDropWait(t *testing.T) {
	t.Helper()
	old := shutdownDropWait
	shutdownDropWait = time.Minute
	t.Cleanup(func() { shutdownDropWait = old })
	scaleWatcher(t, watchRecreateAttempts, 100*time.Millisecond)
}

// On a bus of three servers, the server that holds the watcher's consumer can
// shut down while the pod is connected to another one. The pod's connection
// stays up, so there is no drop to wait for: the watcher recreates its
// consumer at once and takes a task sent meanwhile, rather than waiting out
// shutdownDropWait. The bound is well under the watcher's 30s pull, so a
// notice that never arrived cannot pass by the pull expiring, and the log
// shows the notice was read.
func TestAShutdownNoticeFromAnotherServerDoesNotWaitForTheConnectionToDrop(t *testing.T) {
	raiseShutdownDropWait(t)
	const within = 10 * time.Second
	servers := busproxy.StartReplicatedBusServers(t)
	const session, taskID = "chat-wren-s3h4", "t1"
	pw := placeWatcher(t, servers, session, false)

	start := time.Now()
	pw.holder.Shutdown()
	time.Sleep(300 * time.Millisecond)
	pub, err := nats.Connect(pw.podOn.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer pub.Close()
	pubJS, err := jetstream.New(pub)
	if err != nil {
		t.Fatal(err)
	}
	pctx, pcancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer pcancel()
	raw, msgID := taskSubmission(t, taskID, "after the shutdown")
	awaitResend(t, "the task to be stored on the two servers left", func() bool {
		actx, acancel := context.WithTimeout(pctx, 2*time.Second)
		defer acancel()
		_, err := pubJS.Publish(actx, lib.TaskInSubject(session, taskID), raw, jetstream.WithMsgID(msgID))
		return err == nil
	})

	select {
	case res := <-pw.done:
		if res.err != nil {
			t.Fatalf("nextTask returned %v after %s", res.err, time.Since(start))
		}
		if res.env == nil || res.env.TaskID != taskID {
			t.Fatalf("nextTask returned %+v, want task %s", res.env, taskID)
		}
		t.Logf("took task %s %s after the consumer's server shut down", taskID, time.Since(start))
	case <-time.After(within):
		t.Fatalf("no task %s within %s of the consumer's server shutting down: the watcher is waiting for its own connection to drop\n%s", taskID, within, pw.log.String())
	}
	if !strings.Contains(pw.log.String(), "server shutdown") {
		t.Fatalf("the watcher took the task without reading the shutdown notice, so this did not test the notice:\n%s", pw.log.String())
	}
}

// When the server shutting down is the pod's own, on a bus of three servers,
// the watcher still waits for its connection to drop before its next
// attempt, so that attempt waits for the bus rather than meeting the server
// mid-shutdown: the watcher logs the lost bus, never a lost consumer it
// tried to recreate on the server going away. The pod's connection names
// only its own server, so it stays down once that server is gone.
func TestAShutdownNoticeFromThePodsOwnServerStillWaitsForTheConnectionToDrop(t *testing.T) {
	raiseShutdownDropWait(t)
	servers := busproxy.StartReplicatedBusServers(t)
	pw := placeWatcher(t, servers, "chat-finch-o5w6", true)

	pw.holder.Shutdown()
	awaitResend(t, "the watcher to log the lost bus or a lost consumer", func() bool {
		logs := pw.log.String()
		return strings.Contains(logs, "lost the bus") || strings.Contains(logs, "lost its consumer")
	})
	logs := pw.log.String()
	if !strings.Contains(logs, "server shutdown") {
		t.Fatalf("the watcher did not read the shutdown notice, so this did not test it:\n%s", logs)
	}
	if strings.Contains(logs, "lost its consumer") {
		t.Fatalf("the watcher went on from its own server's shutdown notice without waiting for the drop:\n%s", logs)
	}
}

// taskSubmission is a task's first message as publishMessage builds it, under
// taskID, and the envelope id to send as its message id, so a publish
// repeated after a lost ack is stored once.
func taskSubmission(t *testing.T, taskID, text string) ([]byte, string) {
	t.Helper()
	payload, err := json.Marshal(map[string]any{
		"role":      "user",
		"messageId": text,
		"parts":     []map[string]string{{"kind": "text", "text": text}},
	})
	if err != nil {
		t.Fatalf("payload: %v", err)
	}
	env, err := lib.NewMessageEnvelope(
		lib.Party{Session: "requester", AgentType: "agent"}, taskID, "ctx-1", "corr-1", payload)
	if err != nil {
		t.Fatalf("envelope: %v", err)
	}
	raw, err := json.Marshal(env)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	return raw, env.EnvelopeID
}

// fixedInfoConsumer is a consumer whose CachedInfo is fixed, for
// shutdownIsOwnServer.
type fixedInfoConsumer struct {
	jetstream.Consumer
	info *jetstream.ConsumerInfo
}

func (c fixedInfoConsumer) CachedInfo() *jetstream.ConsumerInfo { return c.info }

// The own-server test rests on the watcher's consumer having one replica:
// nats-server sends its shutdown notice only to pulls on one-replica
// consumers. A consumer with more replicas, if the watcher's ever had them,
// counts as the pod's own server's, so the watcher waits for the drop as it
// does on a bus of one server, rather than go on from a notice whose sender
// the leader no longer names. The watcher's own consumer is pinned to one
// replica here too.
func TestAShutdownNoticeOnAReplicatedConsumerIsTakenAsThePodsOwnServers(t *testing.T) {
	if got := sessionConsumerConfig("n", "f", jetstream.ConsumerConfig{}).Replicas; got != 1 {
		t.Fatalf("the watcher's consumer has %d replicas, want 1: shutdownIsOwnServer reads its leader as the notice's sender", got)
	}
	nc, err := nats.Connect(startServer(t))
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	other := &jetstream.ClusterInfo{Leader: "some-other-server"}
	if shutdownIsOwnServer(fixedInfoConsumer{info: &jetstream.ConsumerInfo{Cluster: other, Config: jetstream.ConsumerConfig{Replicas: 1}}}, nc) {
		t.Fatal("a one-replica consumer led by another server was taken as the pod's own server's")
	}
	if !shutdownIsOwnServer(fixedInfoConsumer{info: &jetstream.ConsumerInfo{Cluster: other, Config: jetstream.ConsumerConfig{Replicas: 3}}}, nc) {
		t.Fatal("a three-replica consumer led by another server was not taken as the pod's own server's")
	}
}
