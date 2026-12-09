package workeradapter

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/internal/busproxy"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// On a bus of three servers, the server that holds the watcher's consumer can
// shut down while the pod is connected to another one. The pod's connection
// stays up, so there is no drop to wait for: the watcher recreates its
// consumer at once and takes a task sent meanwhile, rather than waiting out
// shutdownDropWait. The test raises shutdownDropWait to a minute and cuts the
// recreate backoff, so waiting for a drop that never comes cannot pass for a
// slow recovery, and a recovery is not slowed by the backoff.
func TestAShutdownNoticeFromAnotherServerDoesNotWaitForTheConnectionToDrop(t *testing.T) {
	old := shutdownDropWait
	shutdownDropWait = time.Minute
	t.Cleanup(func() { shutdownDropWait = old })
	scaleWatcher(t, watchRecreateAttempts, 100*time.Millisecond)
	const within = 30 * time.Second
	servers := busproxy.StartReplicatedBusServers(t)
	const session, taskID = "chat-wren-s3h4", "t1"
	name := lib.SessionConsumerName(session, lib.SessionConsumerOrigin)

	// The consumer has one replica, placed by the bus; start the watcher on
	// each server in turn until its consumer lands on another one.
	type nextResult struct {
		env *lib.Envelope
		err error
	}
	var (
		done   chan nextResult
		cancel context.CancelFunc
		podOn  *server.Server
		holder *server.Server
	)
	for _, s := range append(append([]*server.Server{}, servers...), servers...) {
		nc, err := nats.Connect(s.ClientURL(), nats.MaxReconnects(-1))
		if err != nil {
			t.Fatalf("raw connect: %v", err)
		}
		t.Cleanup(nc.Close)
		js, err := jetstream.New(nc)
		if err != nil {
			t.Fatal(err)
		}
		w := &taskWatcher{nc: nc, js: js, log: slog.Default(), stem: session, addr: session, next: 1, handled: map[string]bool{}}
		var ctx context.Context
		ctx, cancel = context.WithTimeout(context.Background(), 2*time.Minute)
		t.Cleanup(cancel)
		done = make(chan nextResult, 1)
		go func() {
			env, _, err := w.nextTask(ctx)
			done <- nextResult{env, err}
		}()
		// Waiting for the watcher's pull to be pending on the consumer: the
		// server sends its shutdown notice to pending pulls only.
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
		if leader != s.Name() {
			podOn = s
			for _, h := range servers {
				if h.Name() == leader {
					holder = h
				}
			}
			break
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
	if holder == nil {
		t.Fatalf("the watcher's consumer was on the pod's own server each of %d times", 2*len(servers))
	}

	start := time.Now()
	holder.Shutdown()
	time.Sleep(300 * time.Millisecond)
	pub, err := nats.Connect(podOn.ClientURL())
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
	case res := <-done:
		if res.err != nil {
			t.Fatalf("nextTask returned %v after %s", res.err, time.Since(start))
		}
		if res.env == nil || res.env.TaskID != taskID {
			t.Fatalf("nextTask returned %+v, want task %s", res.env, taskID)
		}
		t.Logf("took task %s %s after the consumer's server shut down", taskID, time.Since(start))
	case <-time.After(within):
		t.Fatalf("no task %s within %s of the consumer's server shutting down: the watcher is waiting for its own connection to drop", taskID, within)
	}
	cancel()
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
