package controller

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/kvcompact"
)

// a2aKVCompactStandInPW is the password of the static stand-in for the
// kv-compact principal, which authenticates through the auth callout an
// embedded server can't run: the same grants, by password
// (a2aProvisionStandInPW's reason).
const a2aKVCompactStandInPW = "pw-kv-compact-stand-in"

// a2aWithKVCompactStandIn returns conf with the kv-compact stand-in added to
// the TRUSTED account's users.
func a2aWithKVCompactStandIn(t *testing.T, conf string) string {
	t.Helper()
	return a2aWithStaticTrustedUser(t, conf, kvCompactIdentity(a2aTestAgent(), a2aTestAgent().Namespace), a2aKVCompactStandInPW)
}

// a2aKVCompactTestMarkers is how many delete markers the gateway leaves in
// session-state before the compact runs: enough that the purge's ordered
// consumer has to answer push flow control, so a missing $JS.FC grant shows
// up here as a stalled watch and a violation rather than on a full bucket.
const a2aKVCompactTestMarkers = 8000

// a2aKVCompactTestPublishBatch markers (two publishes each) go out before the
// setup waits for them, well under the client's default of 4000 pending, so a
// publish never waits on a full backlog.
const a2aKVCompactTestPublishBatch = 500

// TestKVCompactCompactsSessionStateOnARealServer is the measurement behind
// the kv-compact principal's grants (kvCompactIdentity).
// The operator's nats.conf, run by an embedded server, the streams
// provisioned as the script provisions them; the gateway puts and deletes
// session-state keys the way it does in production, leaving a delete marker
// per deleted key; then provision runs what `nats kv compact session-state
// -f` runs (natscli v0.1.5 wraps the legacy nats.KeyValue.PurgeDeletes) as
// kv-compact, on a connection with the Job's inbox prefix.
//
// Twice. First at the library's default threshold, which is the one natscli
// passes: every marker is younger than thirty minutes, so every one survives
// and the live keys are untouched. Then with the threshold off, which purges
// every marker. Zero publish or subscription violations for kv-compact across
// both is the grant list being complete.
//
// The refusal half is read from the server's log: kv-compact may purge
// session-state and no other stream and may publish no topic, and neither
// provision nor the gateway may purge session-state.
func TestKVCompactCompactsSessionStateOnARealServer(t *testing.T) {
	creds := a2aFullCreds("a", "1")
	conf := a2aWithKVCompactStandIn(t, a2aWithProvisionStandIn(t, string(buildA2ANATSConfigSecret(a2aTestAgent(), creds, a2aTestCalloutKeys(t), nil).Data["nats.conf"])))
	s, log := a2aStartRenderedServer(t, conf)
	a2aProvisionLikeTheScript(t, s.ClientURL(), string(creds.Data["seed-password"]))

	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()

	gateway, gwJS := a2aConnectAs(t, s.ClientURL(), "gateway", string(creds.Data["gateway-password"]))
	gwKV, err := gwJS.KeyValue(ctx, a2aSessionStateBucket)
	if err != nil {
		t.Fatalf("gateway binds session-state: %v", err)
	}
	live := []string{"sessions.alive-1", "tasks.alive-2", "warm.pod-3"}
	for _, key := range live {
		if _, err := gwKV.Put(ctx, key, []byte("live")); err != nil {
			t.Fatalf("gateway put %s: %v", key, err)
		}
	}
	// The markers, as the gateway's deletes leave them: put, then delete,
	// each a publish on $KV.session-state.<key>. Async, or the setup is
	// most of the test's time. Drained every batch: on a loaded machine a
	// backlog the server hasn't caught up with stalls the next publish.
	drain := func() {
		select {
		case <-gwJS.PublishAsyncComplete():
		case <-ctx.Done():
			t.Fatal("the gateway's puts and deletes did not complete")
		}
	}
	for i := 0; i < a2aKVCompactTestMarkers; i++ {
		if i > 0 && i%a2aKVCompactTestPublishBatch == 0 {
			drain()
		}
		key := fmt.Sprintf("tasks.done-%d", i)
		if _, err := gwJS.PublishAsync("$KV."+a2aSessionStateBucket+"."+key, []byte("gone")); err != nil {
			t.Fatal(err)
		}
		del := nats.NewMsg("$KV." + a2aSessionStateBucket + "." + key)
		del.Header.Set("KV-Operation", "DEL")
		if _, err := gwJS.PublishMsgAsync(del); err != nil {
			t.Fatal(err)
		}
	}
	drain()
	if err := gwKV.Delete(ctx, "sessions.gone-by-api"); err != nil {
		t.Fatalf("gateway delete: %v", err)
	}
	markers := a2aKVCompactTestMarkers + 1

	msgs := func() uint64 {
		t.Helper()
		info, err := gwJS.Stream(ctx, a2aKVStreamPrefix+a2aSessionStateBucket)
		if err != nil {
			t.Fatal(err)
		}
		return info.CachedInfo().State.Msgs
	}
	if got, want := msgs(), uint64(len(live)+markers); got != want {
		t.Fatalf("session-state holds %d messages before the compact, want %d (live keys plus one marker per delete)", got, want)
	}

	// kv-compact, as the Job connects: its own inbox prefix, the legacy
	// JetStream context kvcompact builds on.
	compact, _ := a2aConnectAs(t, s.ClientURL(), a2aKVCompactUser, a2aKVCompactStandInPW)
	legacy, err := compact.JetStream(nats.Context(ctx))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := legacy.KeyValue(a2aSessionStateBucket); err != nil {
		t.Fatalf("kv-compact binds session-state (STREAM.INFO): %v\nserver log: %q", err, log.publishViolations(a2aKVCompactUser))
	}

	// The default threshold, as the Job runs it.
	if _, _, err := kvcompact.Compact(ctx, legacy, a2aSessionStateBucket, kvcompact.DefaultOlderThan, time.Now()); err != nil {
		t.Fatalf("kv-compact at the default threshold: %v\nserver log: %q", err, log.publishViolations(a2aKVCompactUser))
	}
	if got, want := msgs(), uint64(len(live)+markers); got != want {
		t.Errorf("after a default-threshold compact session-state holds %d messages, want %d: markers younger than thirty minutes are kept", got, want)
	}

	// Every marker, whatever its age, through the subcommand the Job runs:
	// its own flags, connection and inbox prefix. The stand-in's password
	// stands in for the projected bus token.
	tokenFile := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenFile, []byte(a2aKVCompactStandInPW+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	tlsDir, _ := a2aTestTLSMaterial(t)
	caFile := filepath.Join(tlsDir, a2aNATSTLSCAKey)
	// The server's certificate names a2aTestServerName, so dial it by that.
	url := strings.Replace(s.ClientURL(), "127.0.0.1", a2aTestServerName, 1)
	var out, errOut bytes.Buffer
	if code := kvcompact.Main(ctx, []string{"--server", url, "--ca-file", caFile, "--user", a2aKVCompactUser, "--token-file", tokenFile,
		"--bucket", a2aSessionStateBucket, "--older-than", "-1ns"}, &out, &errOut); code != 0 {
		t.Fatalf("kv-compact exited %d: %s\nserver log: %q", code, errOut.String(), log.publishViolations(a2aKVCompactUser))
	}
	if want := fmt.Sprintf("purged %d of %d markers", markers, markers); !strings.Contains(out.String(), want) {
		t.Errorf("kv-compact said %q, want %q", out.String(), want)
	}
	if got, want := msgs(), uint64(len(live)); got != want {
		t.Errorf("after compacting every marker session-state holds %d messages, want %d (the live keys alone)", got, want)
	}
	for _, key := range live {
		entry, err := gwKV.Get(ctx, key)
		if err != nil || string(entry.Value()) != "live" {
			t.Errorf("live key %s after the compact: %v %v", key, entry, err)
		}
	}
	if _, err := gwKV.Get(ctx, "tasks.done-0"); err != jetstream.ErrKeyNotFound {
		t.Errorf("a compacted key reads %v, want not found", err)
	}

	if v := log.publishViolations(a2aKVCompactUser); len(v) != 0 {
		t.Errorf("the compact tripped %d publish violations for kv-compact; each is a grant it is missing:\n%s", len(v), strings.Join(v, "\n"))
	}
	if v := log.subscriptionViolations(a2aKVCompactUser); len(v) != 0 {
		t.Errorf("the compact tripped %d subscription violations for kv-compact:\n%s", len(v), strings.Join(v, "\n"))
	}

	// The refusals. kv-compact purges session-state and nothing else, and
	// publishes no topic; provision, which creates the bucket, and the
	// gateway, which writes it, cannot purge it.
	provision, _ := a2aConnectAs(t, s.ClientURL(), "provision", a2aProvisionStandInPW)
	for _, c := range []struct {
		user string
		conn *nats.Conn
		subj string
	}{
		{a2aKVCompactUser, compact, "$JS.API.STREAM.PURGE." + a2aTasksStream},
		{a2aKVCompactUser, compact, "$JS.API.STREAM.PURGE.DIRECTORY"},
		{a2aKVCompactUser, compact, "$JS.API.STREAM.PURGE." + a2aKVStreamPrefix + "cap"},
		{a2aKVCompactUser, compact, "$JS.API.STREAM.PURGE." + a2aKVStreamPrefix + a2aRuntimeStateBucket},
		{a2aKVCompactUser, compact, "$JS.API.STREAM.DELETE." + a2aKVStreamPrefix + a2aSessionStateBucket},
		{a2aKVCompactUser, compact, "$JS.API.STREAM.INFO." + a2aTasksStream},
		{a2aKVCompactUser, compact, "$JS.API.CONSUMER.CREATE." + a2aTasksStream + ".peek." + "a2a.tasks.>"},
		{a2aKVCompactUser, compact, "$JS.API.INFO"},
		{a2aKVCompactUser, compact, a2aSharedBlueprintSubject},
		{a2aKVCompactUser, compact, a2aUpgradeReadinessSubject},
		{a2aKVCompactUser, compact, "a2a.topics.shared.annotations"},
		{"provision", provision, "$JS.API.STREAM.PURGE." + a2aKVStreamPrefix + a2aSessionStateBucket},
		{"gateway", gateway, "$JS.API.STREAM.PURGE." + a2aKVStreamPrefix + a2aSessionStateBucket},
	} {
		msg, err := c.conn.Request(c.subj, nil, 250*time.Millisecond)
		if err == nil {
			t.Errorf("%s %-64s ALLOWED: %s", c.user, c.subj, msg.Data)
			continue
		}
		if !log.refusedPublish(c.user, c.subj) {
			t.Errorf("%s %-64s no reply (%v), but the server logged no publish violation for it", c.user, c.subj, err)
			continue
		}
		t.Logf("%s %-64s refused (server: Publish Violation)", c.user, c.subj)
	}
}

// TestKVCompactKeepsAKeyRecreatedDuringThePurge is the race a reviewer
// found: the compact lists the markers, the gateway writes a key whose marker
// was listed, and the purge runs. A purge bounded by each marker's own
// sequence removes the marker and keeps the new value; an unbounded per-key
// purge (keep 0, no sequence) took the live value with it.
func TestKVCompactKeepsAKeyRecreatedDuringThePurge(t *testing.T) {
	creds := a2aFullCreds("a", "1")
	conf := a2aWithKVCompactStandIn(t, a2aWithProvisionStandIn(t, string(buildA2ANATSConfigSecret(a2aTestAgent(), creds, a2aTestCalloutKeys(t), nil).Data["nats.conf"])))
	s, log := a2aStartRenderedServer(t, conf)
	a2aProvisionLikeTheScript(t, s.ClientURL(), string(creds.Data["seed-password"]))
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()

	_, gwJS := a2aConnectAs(t, s.ClientURL(), "gateway", string(creds.Data["gateway-password"]))
	gwKV, err := gwJS.KeyValue(ctx, a2aSessionStateBucket)
	if err != nil {
		t.Fatal(err)
	}
	const returning = "sessions.returning-thread"
	for _, key := range []string{returning, "tasks.done-a", "tasks.done-b"} {
		if _, err := gwKV.Put(ctx, key, []byte("first")); err != nil {
			t.Fatal(err)
		}
		if err := gwKV.Delete(ctx, key); err != nil {
			t.Fatal(err)
		}
	}

	compact, _ := a2aConnectAs(t, s.ClientURL(), a2aKVCompactUser, a2aKVCompactStandInPW)
	js, err := compact.JetStream(nats.Context(ctx))
	if err != nil {
		t.Fatal(err)
	}
	kv, err := js.KeyValue(a2aSessionStateBucket)
	if err != nil {
		t.Fatalf("kv-compact binds session-state: %v", err)
	}
	markers, err := kvcompact.List(ctx, kv, kvcompact.Every, time.Now())
	if err != nil {
		t.Fatalf("listing the markers: %v\nserver log: %q", err, log.publishViolations(a2aKVCompactUser))
	}
	if len(markers) != 3 {
		t.Fatalf("listed %d markers, want 3: %+v", len(markers), markers)
	}

	// The conversation comes back between the listing and the purge.
	if _, err := gwKV.Put(ctx, returning, []byte("second")); err != nil {
		t.Fatal(err)
	}

	purged, err := kvcompact.Purge(ctx, js, a2aSessionStateBucket, markers)
	if err != nil {
		t.Fatalf("purging: %v\nserver log: %q", err, log.publishViolations(a2aKVCompactUser))
	}
	if purged != 3 {
		t.Errorf("purged %d markers, want 3", purged)
	}
	entry, err := gwKV.Get(ctx, returning)
	if err != nil || string(entry.Value()) != "second" {
		t.Fatalf("the key re-created after the listing reads %v (%v), want its new value: the purge took a live write", entry, err)
	}
	for _, key := range []string{"tasks.done-a", "tasks.done-b"} {
		if _, err := gwKV.Get(ctx, key); err != jetstream.ErrKeyNotFound {
			t.Errorf("%s after the purge: %v, want not found", key, err)
		}
	}
	info, err := gwJS.Stream(ctx, a2aKVStreamPrefix+a2aSessionStateBucket)
	if err != nil {
		t.Fatal(err)
	}
	if got := info.CachedInfo().State.Msgs; got != 1 {
		t.Errorf("session-state holds %d messages after the purge, want 1 (the re-created key alone)", got)
	}
	if v := log.publishViolations(a2aKVCompactUser); len(v) != 0 {
		t.Errorf("kv-compact tripped publish violations:\n%s", strings.Join(v, "\n"))
	}
}
