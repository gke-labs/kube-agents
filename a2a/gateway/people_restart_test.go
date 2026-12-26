package gateway

import (
	"context"
	"log/slog"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/internal/bustest"
)

// peopleRestartPutTimeout bounds each put the test makes while the gateway's
// client may still be reconnecting.
const peopleRestartPutTimeout = 2 * time.Second

// peopleRestartCatchUp bounds how long the desk's watch gets to deliver the
// put made after the restart. It takes about 20s: nats.go's ordered consumer
// finds its server-side consumer gone only on its heartbeat activity check.
// Don't tighten it toward that.
const peopleRestartCatchUp = 60 * time.Second

// The people desk follows its bucket with a KV watch (kv.WatchAll). A server
// restart drops the watch's connection; when the client is back, a person
// written after the restart reaches the desk's map, and one written before
// is still in it. How a watch rides a restart is up to the server's
// consumer and direct-get handling, which moved between the shipped
// versions, so this runs through bustest on the pin and each upgrade hop.
func TestThePeopleMapFollowsTheBucketAcrossAServerRestart(t *testing.T) {
	// A port below the ephemeral range, so no outgoing socket takes it
	// while the server is down.
	o := bustest.Options{Name: "people", StoreDir: t.TempDir(), Port: bustest.FreePorts(t, 1)[0]}
	s := bustest.Start(t, o)
	logs := &lockedBuffer{}
	r := startRigOn(t, s.ClientURL(), withPeopleBucket(t, peopleTestTTL), slog.New(slog.NewTextHandler(logs, nil)))
	r.logs = logs
	waitPeopleLoaded(t, r)
	kv := peopleKV(t, r)
	stamp := time.Now().UTC().Format(time.RFC3339)
	if _, err := kv.PutString(context.Background(), "people.before", stamp); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the person written before the restart in the map", func() bool {
		_, ok := r.g.people.Load().seenAt("people.before")
		return ok
	})

	bustest.Restart(t, o, s)

	// The put itself waits out the client's reconnect.
	waitFor(t, "a put after the restart", func() bool {
		ctx, cancel := context.WithTimeout(context.Background(), peopleRestartPutTimeout)
		defer cancel()
		_, err := kv.PutString(ctx, "people.after", stamp)
		return err == nil
	})
	// The watch isn't closed by the restart: nats.go's ordered consumer
	// notices the lost server-side consumer only when its activity check
	// finds no heartbeat, every 10s, and then recreates it from the next
	// sequence. That takes 10 to 20s here, too close to waitFor's 30s on a
	// loaded runner, so this wait has its own bound.
	deadline := time.Now().Add(peopleRestartCatchUp)
	for {
		d := r.g.people.Load()
		_, before := d.seenAt("people.before")
		_, after := d.seenAt("people.after")
		if before && after {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("%s after the restart: written before in the map %v, written after %v\ngateway log:\n%s", peopleRestartCatchUp, before, after, logs.String())
		}
		time.Sleep(100 * time.Millisecond)
	}
}
