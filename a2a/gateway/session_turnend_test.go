package gateway

import (
	"context"
	"encoding/json"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A session turn's end (lib.SessionTurnEnd): when a turn whose submission
// carried a session turn credential reaches a terminal state, the gateway
// publishes the credential's jti and expiry on lib.SessionTurnEndSubject, so
// the broker refuses it from then on.

// turnEnds subscribes to the turn-end subject on the rig's server and
// collects what arrives.
type turnEnds struct {
	mu   sync.Mutex
	recs []lib.SessionTurnEnd
	raw  [][]byte
}

func watchTurnEnds(t *testing.T, url string) *turnEnds {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	w := &turnEnds{}
	if _, err := nc.Subscribe(lib.SessionTurnEndSubject, func(m *nats.Msg) {
		w.mu.Lock()
		defer w.mu.Unlock()
		w.raw = append(w.raw, m.Data)
		if rec, err := lib.ParseSessionTurnEnd(m.Data); err == nil {
			w.recs = append(w.recs, rec)
		}
	}); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	return w
}

func (w *turnEnds) all() ([]lib.SessionTurnEnd, int) {
	w.mu.Lock()
	defer w.mu.Unlock()
	return append([]lib.SessionTurnEnd(nil), w.recs...), len(w.raw)
}

// submission is the turn's submission envelope on the bus.
func (c *credRig) submission(t *testing.T, addressee, taskID string) *lib.Envelope {
	t.Helper()
	for _, e := range streamEnvelopes(t, c.url, lib.TaskInSubject(addressee, taskID)) {
		if e.env.Kind == lib.KindMessage {
			return e.env
		}
	}
	t.Fatalf("no submission for %s", taskID)
	return nil
}

// A credentialed turn that ends, completed or failed, publishes its
// credential's jti and expiry once, and its entry no longer carries the
// credential once it has.
func TestSessionTurnEnd_ACredentialedTurnsEndIsPublished(t *testing.T) {
	t.Parallel()
	for _, state := range []lib.TaskState{lib.StateCompleted, lib.StateFailed} {
		t.Run(string(state), func(t *testing.T) {
			t.Parallel()
			c := startCredRig(t, nil)
			ends := watchTurnEnds(t, c.url)
			pod := "chat-otter-0001"
			rec := c.liveSessionRecord(t, "discord:g1/t-end-"+string(state), pod)
			taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
			_, claims := c.verifySession(t, parts, c.pub)

			got, _ := c.g.reg.Get(context.Background(), rec.Key)
			if ref, ok := got.TaskRefFor(taskID); !ok || ref.SessionCredential == nil ||
				ref.SessionCredential.ID != claims.ID || ref.SessionCredential.Expires != claims.Expires.Unix() {
				t.Fatalf("the turn's entry %+v does not carry its credential's jti %s and exp %d", ref.SessionCredential, claims.ID, claims.Expires.Unix())
			}
			if recs, n := ends.all(); n != 0 {
				t.Fatalf("a turn end %+v was published before the turn ended", recs)
			}

			exec := c.execFor(t, c.submission(t, pod, taskID), pod)
			if err := exec.PublishStatus(context.Background(), state, true); err != nil {
				t.Fatal(err)
			}
			waitFor(t, "the turn end", func() bool {
				_, n := ends.all()
				return n > 0
			})
			recs, n := ends.all()
			if n != 1 || len(recs) != 1 || recs[0].JTI != claims.ID || recs[0].Exp != claims.Expires.Unix() {
				t.Fatalf("turn ends %+v (%d raw), want one for jti %s exp %d", recs, n, claims.ID, claims.Expires.Unix())
			}
			waitFor(t, "the entry's credential cleared", func() bool {
				got, err := c.g.reg.Get(context.Background(), rec.Key)
				if err != nil {
					return false
				}
				ref, ok := got.TaskRefFor(taskID)
				return ok && ref.SessionCredential == nil
			})
		})
	}
}

// A turn that carried no credential publishes nothing when it ends.
func TestSessionTurnEnd_AnUncredentialedTurnPublishesNothing(t *testing.T) {
	t.Parallel()
	// No seed, so the gateway mints nothing for the turn.
	c := startCredRig(t, func(cfg *Config) { cfg.SessionSigningSeedFile = "" })
	ends := watchTurnEnds(t, c.url)
	pod := "chat-otter-0002"
	rec := c.liveSessionRecord(t, "discord:g1/t-end-none", pod)
	taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
	if hasSessionCredential(t, parts) {
		t.Fatal("the turn carries a credential with no seed")
	}
	exec := c.execFor(t, c.submission(t, pod, taskID), pod)
	if err := exec.PublishStatus(context.Background(), lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the terminal line", terminalEdited(c.rig, lib.StateCompleted))
	// The terminal is handled; give a publish that should not exist a
	// moment to arrive.
	time.Sleep(200 * time.Millisecond)
	if recs, n := ends.all(); n != 0 {
		t.Fatalf("an uncredentialed turn published %+v", recs)
	}
}

// The record on the wire is exactly the two fields.
func TestSessionTurnEnd_TheRecordIsTheJTIAndTheExpiry(t *testing.T) {
	t.Parallel()
	body, err := json.Marshal(lib.SessionTurnEnd{JTI: "ABC", Exp: 1700000000})
	if err != nil {
		t.Fatal(err)
	}
	if string(body) != `{"jti":"ABC","exp":1700000000}` {
		t.Fatalf("record %s", body)
	}
	for _, bad := range []string{`{"jti":"","exp":1}`, `{"jti":"a","exp":0}`, `not json`} {
		if _, err := lib.ParseSessionTurnEnd([]byte(bad)); err == nil {
			t.Errorf("%s parsed", bad)
		}
	}
}

// An entry trimHistory drops while it still holds an unpublished credential
// publishes that credential's end; a dropped entry without one, and a held
// one that was not dropped, publish nothing.
func TestSessionTurnEnd_ATrimmedCredentialedEntryIsPublished(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	ends := watchTurnEnds(t, c.url)
	exp := time.Now().Add(time.Hour).Unix()
	rec := &SessionRecord{Tasks: []TaskRef{
		{ID: "dropped-held", SessionCredential: &SessionCredentialRef{ID: "jti-dropped", Expires: exp}},
		{ID: "dropped-none"},
		{ID: "kept-held", SessionCredential: &SessionCredentialRef{ID: "jti-kept", Expires: exp}},
	}}
	held := sessionCredentialsHeld(rec)
	if len(held) != 2 {
		t.Fatalf("held %+v, want the two credentialed entries", held)
	}
	c.g.publishTrimmedSessionTurnEnds(held, []string{"dropped-held", "dropped-none"})
	waitFor(t, "the trimmed turn end", func() bool {
		_, n := ends.all()
		return n > 0
	})
	time.Sleep(200 * time.Millisecond)
	recs, n := ends.all()
	if n != 1 || len(recs) != 1 || recs[0].JTI != "jti-dropped" || recs[0].Exp != exp {
		t.Fatalf("turn ends %+v (%d raw), want one for jti-dropped", recs, n)
	}
}

// A record with no credentialed entry holds nothing.
func TestSessionTurnEnd_NoCredentialHeldIsNil(t *testing.T) {
	t.Parallel()
	if held := sessionCredentialsHeld(&SessionRecord{Tasks: []TaskRef{{ID: "a"}}}); held != nil {
		t.Fatalf("held %+v, want nil", held)
	}
}
