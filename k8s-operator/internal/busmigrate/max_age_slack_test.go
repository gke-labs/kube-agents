package busmigrate

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"fmt"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// A stream the server keeps at its max_age fits the restore's age check:
// nats-server trims a message a little after its max_age, so a stream with
// steady writes always holds an oldest message a moment past it, and the
// check allows MaxAgeSlack for that (gke-labs/kube-agents#8938). Without the
// slack most readings were refused, on the shipped server and each upgrade
// hop. Runs against the real binaries in the bus version workflow.
func TestTheAgeCheckAdmitsAStreamTheServerTrimsToItsMaxAge(t *testing.T) {
	t.Parallel()
	srv := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	defer shutdown(srv)
	nc, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	const maxAge = time.Second
	if _, err := js.AddStream(&nats.StreamConfig{Name: "AGED", Subjects: []string{"aged.>"}, MaxAge: maxAge, Storage: nats.FileStorage}); err != nil {
		t.Fatal(err)
	}
	stop := make(chan struct{})
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		tick := time.NewTicker(20 * time.Millisecond)
		defer tick.Stop()
		for {
			select {
			case <-stop:
				return
			case <-tick.C:
				_, _ = js.Publish("aged.x", []byte("x"))
			}
		}
	}()
	defer func() { close(stop); wg.Wait() }()

	policy := StreamPolicy{Name: "AGED", MaxAge: maxAge}
	// Past one max_age the server is trimming, and the stream holds a full
	// max_age of messages from then on.
	time.Sleep(maxAge + 500*time.Millisecond)
	var samples, past int
	var latest time.Duration
	for deadline := time.Now().Add(4 * time.Second); time.Now().Before(deadline); time.Sleep(5 * time.Millisecond) {
		info, err := js.StreamInfo("AGED")
		now := time.Now()
		if err != nil {
			t.Fatal(err)
		}
		if info.State.Msgs == 0 {
			continue
		}
		samples++
		if late := now.Sub(info.State.FirstTime) - maxAge; late > 0 {
			past++
			latest = max(latest, late)
		}
		if err := fitsRenderedLimits("AGED", info.State, policy, now); err != nil {
			t.Fatalf("a stream the server trims to its max_age: %v (sample %d)", err, samples)
		}
	}
	if samples == 0 {
		t.Fatal("no reading of the stream held a message")
	}
	t.Logf("%d of %d readings held an oldest message past max_age, at most %s past (slack %s)", past, samples, latest, MaxAgeSlack)
}

// A snapshot's metadata, the state the restore measures the oldest message's
// age from, arrives before its data moves: TakenAt, stamped when the request
// returns, is late by one round trip whatever the stream's size, never by the
// transfer. The subscriber here acks no chunk, so a stream larger than the
// server's flow-control window (8MiB) cannot finish, and the answer must come
// anyway. Runs against the real binaries in the bus version workflow.
func TestASnapshotAnswersBeforeItsDataMoves(t *testing.T) {
	t.Parallel()
	// 24MiB that doesn't compress: three windows' worth.
	const msgs, size = 6144, 4096
	srv := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	defer shutdown(srv)
	nc, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	// Room for the whole seed in flight, so a slow disk can't stall a
	// publish past its wait.
	js, err := nc.JetStream(nats.PublishAsyncMaxPending(msgs))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := js.AddStream(&nats.StreamConfig{Name: "LARGE", Subjects: []string{"large.>"}, Storage: nats.FileStorage}); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < msgs; i++ {
		payload := make([]byte, size)
		if _, err := rand.Read(payload); err != nil {
			t.Fatal(err)
		}
		if _, err := js.PublishAsync("large.x", payload); err != nil {
			t.Fatal(err)
		}
	}
	select {
	case <-js.PublishAsyncComplete():
	case <-time.After(30 * time.Second):
		t.Fatal("the seed did not finish")
	}

	inbox := nc.NewRespInbox()
	var mu sync.Mutex
	var received int
	finished := false
	sub, err := nc.Subscribe(inbox, func(m *nats.Msg) {
		mu.Lock()
		defer mu.Unlock()
		if len(m.Data) == 0 {
			// The end of the data is an empty message with no status. One
			// with a status (408 No Flow Response) is the server giving up
			// on the unacked transfer: 2s on 2.11, 5s from 2.12. Still
			// not finished.
			if m.Header.Get("Status") == "" {
				finished = true
			}
			return
		}
		received += len(m.Data) // and no ack: the transfer stalls at the window
	})
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	body, err := json.Marshal(map[string]any{"deliver_subject": inbox, "no_consumers": false, "chunk_size": snapshotChunkSize})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	var meta Metadata
	if err := request(ctx, nc, fmt.Sprintf(streamSnapshotSubject, "LARGE"), body, &meta); err != nil {
		t.Fatalf("the snapshot request, with its data unacked: %v", err)
	}
	if meta.State.Msgs != msgs {
		t.Fatalf("the answer's state holds %d messages, want %d", meta.State.Msgs, msgs)
	}
	// The data is held at the window: none of it was needed for the answer.
	time.Sleep(300 * time.Millisecond)
	mu.Lock()
	defer mu.Unlock()
	if finished || received >= msgs*size {
		t.Fatalf("the transfer finished (%d bytes, done %v) with no chunk acked; the test cannot tell the answer from the transfer", received, finished)
	}
	t.Logf("answered with %d messages while %d of %d bytes had moved", meta.State.Msgs, received, msgs*size)
}

// The age check holds at both ends of the range time.Time.Sub saturates to:
// an oldest message centuries before now is over any max age, and one
// centuries after now (a corrupted timestamp or a badly wrong clock) is
// over none. Subtracting the slack from the saturated age wrapped the second
// to the largest age.
func TestTheAgeCheckHoldsWhereTheMeasuredAgeSaturates(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 11, 0, 0, 0, 0, time.UTC)
	const maxAge = time.Hour
	for _, tc := range []struct {
		name  string
		first time.Time
		older bool
	}{
		{"three centuries before now", now.AddDate(-300, 0, 0), true},
		{"three centuries after now", now.AddDate(300, 0, 0), false},
		{"just inside the slack", now.Add(-(maxAge + MaxAgeSlack)), false},
		{"just past the slack", now.Add(-(maxAge + MaxAgeSlack + time.Nanosecond)), true},
		{"a moment after now", now.Add(time.Second), false},
	} {
		if got := OlderThanMaxAge(tc.first, now, maxAge); got != tc.older {
			t.Errorf("%s: OlderThanMaxAge = %v, want %v", tc.name, got, tc.older)
		}
	}
}
