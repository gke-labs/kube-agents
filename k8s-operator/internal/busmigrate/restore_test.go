package busmigrate

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/bustest"
)

// One to three, end to end on embedded servers: snapshot every stream off a
// standalone server, restart its store in a three-server cluster (which
// deletes the standalone streams as orphans), restore each from bytes whose
// digest matches with the operator's config at R1, raise it to R3, and read
// everything back through another server. A snapshot changed after hashing is
// refused before the restore's final message, and no stream is created.
func TestOneToThreeKeepsTheBus(t *testing.T) {
	ctx := context.Background()
	base := t.TempDir()
	d0 := filepath.Join(base, "0")
	streams := []string{"TASKS", "KV_cap"}

	alone := startServer(t, "a2a-nats-0", d0, 0)
	seedBus(t, alone.ClientURL(), 1)
	rendered := streamConfigs(t, alone.ClientURL(), streams...) // the operator's policy, in this test
	nc, err := nats.Connect(alone.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	data, metas, digests := map[string][]byte{}, map[string]*Metadata{}, map[string]string{}
	for _, n := range streams {
		var buf bytes.Buffer
		meta, err := Snapshot(ctx, nc, n, &buf)
		if err != nil {
			t.Fatalf("snapshot %s: %v", n, err)
		}
		data[n], metas[n], digests[n] = buf.Bytes(), meta, Digest(buf.Bytes())
	}
	nc.Close()
	shutdown(alone)

	s0 := startServer(t, "a2a-nats-0", d0, 16251)
	s1 := startServer(t, "a2a-nats-1", filepath.Join(base, "1"), 16252)
	s2 := startServer(t, "a2a-nats-2", filepath.Join(base, "2"), 16253)
	defer shutdown(s2, s1, s0)
	nc, err = nats.Connect(s1.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	// The conversion empties the bus: wait for the orphan cleanup.
	for _, n := range streams {
		for i := 0; ; i++ {
			_, err := streamInfo(ctx, nc, n)
			if err != nil && strings.Contains(err.Error(), "not found") {
				break
			}
			if i > 60 {
				t.Fatalf("%s still there after the conversion: %v", n, err)
			}
			time.Sleep(time.Second)
		}
	}

	tampered := append([]byte(nil), data["TASKS"]...)
	tampered[len(tampered)/2] ^= 0xff
	if err := RestoreVerified(ctx, nc, metas["TASKS"].Config, metas["TASKS"].State, metas["TASKS"].TakenAt, opener(tampered), digests["TASKS"], policyOf(withReplicas(rendered["TASKS"], 1))); !errors.Is(err, ErrDigestMismatch) {
		t.Fatalf("a snapshot changed after hashing: %v, want ErrDigestMismatch", err)
	}
	if _, err := streamInfo(ctx, nc, "TASKS"); err == nil {
		t.Fatal("a refused snapshot still created TASKS")
	}

	// A snapshot that changes after the pre-pass (a second open returns other
	// bytes) is caught as it is sent: no stream, and the name is free again.
	opens := 0
	late := func() (io.ReadCloser, error) {
		opens++
		if opens == 1 {
			return io.NopCloser(bytes.NewReader(data["TASKS"])), nil
		}
		return io.NopCloser(bytes.NewReader(tampered)), nil
	}
	for i := 0; ; i++ {
		err := RestoreVerified(ctx, nc, metas["TASKS"].Config, metas["TASKS"].State, metas["TASKS"].TakenAt, late, digests["TASKS"], policyOf(withReplicas(rendered["TASKS"], 1)))
		if errors.Is(err, ErrDigestMismatch) {
			break
		}
		if i > 30 {
			t.Fatalf("a snapshot changed after the pre-pass: %v, want ErrDigestMismatch", err)
		}
		t.Logf("late-tampered restore attempt %d: %v", i, err)
		// An attempt that failed some other way (a chunk with no responder
		// under load) leaves the name reserved on a clustered server, and
		// every later attempt is refused 10130 until it is freed (#8621). As
		// the migration Job does (cli.go's restoreAllDirected): free the name
		// on 10130, and after any failed attempt wait out the abandoned
		// restore, whose cleanup would otherwise remove the next attempt.
		if isRestoreNameInUse(err) {
			if derr := request(ctx, nc, fmt.Sprintf(streamDeleteSubject, "TASKS"), nil, nil); derr != nil && !isStreamNotFound(derr) {
				t.Logf("late-tampered restore: freeing the name: %v", derr)
			}
		}
		if werr := waitOutAbandonedRestore(ctx); werr != nil {
			t.Fatal(werr)
		}
		opens = 0
	}
	if _, err := streamInfo(ctx, nc, "TASKS"); err == nil {
		t.Fatal("a late-tampered snapshot created TASKS")
	}

	for _, n := range streams {
		var err error
		var restored int
		for i := 0; i < 30; i++ {
			if restored, err = RestoreVerifiedCounting(ctx, nc, metas[n].Config, metas[n].State, metas[n].TakenAt, opener(data[n]), digests[n], policyOf(withReplicas(rendered[n], 1))); err == nil {
				break
			}
			t.Logf("restore %s attempt %d: %v", n, i, err)
			// As the migration Job does (cli.go): a restore that stalled
			// mid-stream (a chunk with no responder) leaves its name held,
			// and every later attempt is refused 10130 until it is freed;
			// wait out the abandoned restore before reusing the name.
			if isRestoreNameInUse(err) {
				if derr := request(ctx, nc, fmt.Sprintf(streamDeleteSubject, n), nil, nil); derr != nil && !isStreamNotFound(derr) {
					t.Logf("restore %s: freeing the name: %v", n, derr)
				}
			}
			if werr := waitOutAbandonedRestore(ctx); werr != nil {
				t.Fatal(werr)
			}
		}
		if err != nil {
			t.Fatalf("restore %s: %v", n, err)
		}
		// As the restore pod does (cli.go's restoreAll): the server assigns
		// the consumers a restore brought back only after it answers the
		// restore, and a raise sent before then can bring a consumer up on
		// the new replicas without its restored state (ack floor 0, every
		// message pending; #6643). So wait for the assignments, then raise.
		actx, cancel := context.WithTimeout(ctx, restoreAssignTimeout)
		_, err = AssignedDurables(actx, nc, n, restored, metas[n].Config, 3)
		cancel()
		if err != nil {
			t.Fatalf("%s: waiting for its restored consumers' assignments: %v", n, err)
		}
		if err := RaiseReplicas(ctx, nc, n, 3); err != nil {
			t.Fatalf("%s to R3: %v", n, err)
		}
	}
	rc, err := nats.Connect(s2.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer rc.Close()
	js, _ := rc.JetStream()
	// RaiseReplicas only updates the stream's config: the new replicas catch
	// up, and the restored consumer reappears on its new leader, some time
	// after. On a CI runner a fixed 2s read found the consumer missing (#6174),
	// and then, with only the stream and the consumer's presence waited for,
	// present but answering from a group not yet settled (0 pending). So wait
	// for both streams at three replicas with their followers current, for the
	// consumer's own group (a leader, both replicas current, and the restored
	// state), and for the KV key to read back at its restored revision.
	// How long it took is logged as a diagnostic: it prints with -v, and on a
	// failing run; CI's go test runs without -v, so a passing run there
	// doesn't keep it.
	allCurrent := func(peers []*nats.PeerInfo) bool {
		for _, p := range peers {
			if p == nil || !p.Current {
				return false
			}
		}
		return true
	}
	waitStart := time.Now()
	deadline := waitStart.Add(30 * time.Second)
	for {
		short := ""
		si, serr := js.StreamInfo("TASKS")
		ci, cerr := js.ConsumerInfo("TASKS", "worker")
		kvi, kverr := js.StreamInfo("KV_cap")
		switch {
		case serr != nil:
			short = "stream: " + serr.Error()
		case si.Config.Replicas != 3 || si.Cluster == nil || si.Cluster.Leader == "" || len(si.Cluster.Replicas) != 2 || !allCurrent(si.Cluster.Replicas):
			short = "stream not at three replicas with its followers current"
		case cerr != nil:
			short = "consumer: " + cerr.Error()
		case ci.Cluster == nil || ci.Cluster.Leader == "" || len(ci.Cluster.Replicas) != 2 || !allCurrent(ci.Cluster.Replicas):
			short = "consumer's group not settled (leader, two replicas current)"
		case ci.AckFloor.Stream != 2 || ci.NumPending != 3:
			short = fmt.Sprintf("consumer's state not restored yet (ack floor %d, %d pending)", ci.AckFloor.Stream, ci.NumPending)
		case kverr != nil:
			short = "kv stream: " + kverr.Error()
		case kvi.Config.Replicas != 3 || kvi.Cluster == nil || kvi.Cluster.Leader == "" || len(kvi.Cluster.Replicas) != 2 || !allCurrent(kvi.Cluster.Replicas):
			short = "kv stream not at three replicas with its followers current"
		default:
			if kv, err := js.KeyValue("cap"); err != nil {
				short = "kv: " + err.Error()
			} else if e, err := kv.Get("k"); err != nil {
				short = "kv get: " + err.Error()
			} else if string(e.Value()) != "3" || e.Revision() != 3 {
				short = fmt.Sprintf("kv cap/k not restored yet (%q at revision %d)", string(e.Value()), e.Revision())
			}
		}
		if short == "" {
			t.Logf("restore-window: consumer settled after %s (stream R3, consumer group current, state restored)", time.Since(waitStart).Round(time.Millisecond))
			break
		}
		if time.Now().After(deadline) {
			t.Logf("restore-window: not settled after %s: %s", time.Since(waitStart).Round(time.Millisecond), short)
			break
		}
		time.Sleep(100 * time.Millisecond)
	}
	si, err := js.StreamInfo("TASKS")
	if err != nil || si.State.Msgs != 5 || si.State.FirstSeq != 1 || si.State.LastSeq != 5 || si.Config.Replicas != 3 {
		t.Fatalf("TASKS after the restore: %+v, err %v; want 5 msgs at 1-5, R3", si, err)
	}
	ci, err := js.ConsumerInfo("TASKS", "worker")
	if err != nil || ci.AckFloor.Stream != 2 || ci.NumPending != 3 {
		t.Errorf("worker after the restore: %+v, err %v; want ack floor 2 and 3 pending", ci, err)
	}
	kv, err := js.KeyValue("cap")
	if err != nil {
		t.Fatal(err)
	}
	e, err := kv.Get("k")
	if err != nil || string(e.Value()) != "3" || e.Revision() != 3 {
		t.Errorf("cap/k after the restore: %v, err %v; want 3 at revision 3", e, err)
	}
}

func opener(b []byte) Opener {
	return func() (io.ReadCloser, error) { return io.NopCloser(bytes.NewReader(b)), nil }
}

func withReplicas(cfg nats.StreamConfig, n int) nats.StreamConfig {
	cfg.Replicas = n
	return cfg
}

// A restored stream whose config reads back outside its policy is deleted:
// here a stream capturing another subject.
func TestARestoredStreamOutsideItsPolicyIsDeleted(t *testing.T) {
	ctx := context.Background()
	s := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	defer shutdown(s)
	nc, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, _ := nc.JetStream()
	// A second stream keeps the server's cleanup out of this test's re-add:
	// when a delete removes an account's last stream, nats-server removes
	// the account's then empty streams directory in a goroutine it does not
	// wait for, and an add that lands in that removal fails with "error
	// creating store for stream". The test adds TASKS again straight after
	// its delete. The restore adds nothing after this delete, and after its
	// one other delete it adds again only inside its retry loop (cli.go's
	// restoreAllDirected).
	if _, err := js.AddStream(&nats.StreamConfig{Name: "KEPT", Subjects: []string{"kept.>"}}); err != nil {
		t.Fatal(err)
	}
	if _, err := js.AddStream(&nats.StreamConfig{Name: "TASKS", Subjects: []string{"other.>"}}); err != nil {
		t.Fatal(err)
	}
	want := nats.StreamConfig{Name: "TASKS", Subjects: []string{"a2a.tasks.>"}, Replicas: 1}
	si, _ := js.StreamInfo("TASKS")
	policy := policyOf(withReplicas(si.Config, 1))
	policy.Subjects = want.Subjects
	if err := verifyOrDelete(ctx, nc, policy); err == nil || !strings.Contains(err.Error(), "deleted") || !errors.Is(err, ErrOutsidePolicy) {
		t.Fatalf("verifyOrDelete: %v, want the mismatch deleted as ErrOutsidePolicy, which the restore never retries", err)
	}
	if _, err := js.StreamInfo("TASKS"); err == nil {
		t.Fatal("the mismatched stream is still there")
	}
	// And a matching one stands.
	if _, err := js.AddStream(&want); err != nil {
		t.Fatal(err)
	}
	if err := verifyOrDelete(ctx, nc, policy); err != nil {
		t.Fatalf("a stream inside its policy: %v", err)
	}
}

// A snapshot config outside the policy sends nothing: no RESTORE, so no
// stream and no held name, and the right snapshot restores straight after.
func TestASnapshotConfigOutsideThePolicySendsNothing(t *testing.T) {
	ctx := context.Background()
	src := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	seedBus(t, src.ClientURL(), 1)
	nc, err := nats.Connect(src.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	var buf bytes.Buffer
	meta, err := Snapshot(ctx, nc, "TASKS", &buf)
	if err != nil {
		t.Fatal(err)
	}
	nc.Close()
	shutdown(src)
	policy := policyOf(meta.Config)

	dst := startServer(t, "a2a-nats-0", t.TempDir(), 0)
	defer shutdown(dst)
	nc, err = nats.Connect(dst.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	sent := 0
	sub, err := nc.Subscribe("$JS.API.STREAM.RESTORE.>", func(*nats.Msg) { sent++ })
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Unsubscribe()
	widened := meta.Config
	widened.Subjects = []string{"a2a.>"}
	if err := RestoreVerified(ctx, nc, widened, meta.State, meta.TakenAt, opener(buf.Bytes()), Digest(buf.Bytes()), policy); !errors.Is(err, ErrOutsidePolicy) {
		t.Fatalf("a widened snapshot config: %v, want ErrOutsidePolicy", err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	if sent != 0 {
		t.Errorf("%d RESTORE requests sent for a config outside the policy", sent)
	}
	if err := RestoreVerified(ctx, nc, meta.Config, meta.State, meta.TakenAt, opener(buf.Bytes()), Digest(buf.Bytes()), policy); err != nil {
		t.Fatalf("the snapshot's own config, inside the policy: %v", err)
	}
}

// A restored stream keeps its max_msg_size: withRenderedLimits starts from the
// snapshot's own config and replaces only the limits a StreamPolicy renders
// (max_bytes, max_age, max_consumers). The gateway's KV buckets cap a value
// with --max-value-size (SCHEDULED_REPORTS at 256KiB, #5618), and StreamPolicy
// has no field for it, so a migration must carry it over from the snapshot.
func TestARestoredBucketKeepsItsValueCap(t *testing.T) {
	snapshot := nats.StreamConfig{Name: "KV_SCHEDULED_REPORTS", MaxMsgSize: 262144, MaxBytes: 1, MaxAge: time.Hour}
	policy := StreamPolicy{Name: "KV_SCHEDULED_REPORTS", MaxBytes: 268435456, MaxAge: 90 * 24 * time.Hour}
	got := withRenderedLimits(snapshot, policy)
	if got.MaxMsgSize != 262144 {
		t.Fatalf("restored max_msg_size %d, want the snapshot's 262144", got.MaxMsgSize)
	}
	if got.MaxBytes != policy.MaxBytes || got.MaxAge != policy.MaxAge {
		t.Fatalf("restored limits %d/%s, want the policy's %d/%s", got.MaxBytes, got.MaxAge, policy.MaxBytes, policy.MaxAge)
	}
}

// A late digest mismatch in restoreChecked always waits out
// abandonedRestoreWait after sending STREAM.DELETE, even when STREAM.DELETE
// returns 10059 (stream not found, treated as an already-freed name) or
// another error.
func TestRestoreCheckedWaitsOutAbandonedRestoreOnLateMismatch(t *testing.T) {
	wait := abandonedRestoreWait
	abandonedRestoreWait = 300 * time.Millisecond
	t.Cleanup(func() { abandonedRestoreWait = wait })

	good := []byte("snapshot-data")
	bad := []byte("tampered-data")
	cfg := nats.StreamConfig{Name: "TASKS", Subjects: []string{"a2a.tasks.>"}, Replicas: 1}
	policy := policyOf(cfg)

	for _, tc := range []struct {
		name       string
		deleteCode int
		wantInErr  string
	}{
		{"stream not found (10059)", jsStreamNotFound, ""},
		{"other delete error", 10008, "freeing its name failed"},
	} {
		s, err := server.NewServer(&server.Options{Host: "127.0.0.1", Port: -1, NoSigs: true, NoLog: true})
		if err != nil {
			t.Fatal(err)
		}
		go s.Start()
		if !s.ReadyForConnections(10 * time.Second) {
			t.Fatal("server not ready")
		}
		t.Cleanup(func() { shutdown(bustest.Embedded{Server: s}) })
		nc, err := nats.Connect(s.ClientURL())
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(nc.Close)

		chunkSubj := "$JS.SNAPSHOT.RESTORE.TASKS.1"
		restoreResp, _ := json.Marshal(map[string]any{"deliver_subject": chunkSubj})
		if _, err := nc.Subscribe("$JS.API.STREAM.RESTORE.TASKS", func(m *nats.Msg) { _ = m.Respond(restoreResp) }); err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe(chunkSubj, func(m *nats.Msg) { _ = m.Respond(nil) }); err != nil {
			t.Fatal(err)
		}
		delResp, _ := json.Marshal(map[string]any{
			"error": map[string]any{"code": 500, "err_code": tc.deleteCode, "description": "delete error"},
		})
		if _, err := nc.Subscribe("$JS.API.STREAM.DELETE.TASKS", func(m *nats.Msg) { _ = m.Respond(delResp) }); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}

		opens := 0
		late := func() (io.ReadCloser, error) {
			opens++
			if opens == 1 {
				return io.NopCloser(bytes.NewReader(good)), nil
			}
			return io.NopCloser(bytes.NewReader(bad)), nil
		}
		start := time.Now()
		err = RestoreVerified(context.Background(), nc, cfg, nats.StreamState{}, time.Time{}, late, Digest(good), policy)
		took := time.Since(start)
		if !errors.Is(err, ErrDigestMismatch) {
			t.Fatalf("%s: err = %v, want ErrDigestMismatch", tc.name, err)
		}
		if took < abandonedRestoreWait {
			t.Errorf("%s: returned after %s, want at least abandonedRestoreWait (%s)", tc.name, took, abandonedRestoreWait)
		}
		if tc.wantInErr == "" && strings.Contains(err.Error(), "freeing its name failed") {
			t.Errorf("%s: err = %v, want stream-not-found treated as already freed", tc.name, err)
		}
		if tc.wantInErr != "" && !strings.Contains(err.Error(), tc.wantInErr) {
			t.Errorf("%s: err = %v, want %q", tc.name, err, tc.wantInErr)
		}
	}
}
