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

	"github.com/gke-labs/kube-agents/k8s-operator/internal/tasksraise"
)

// a2aTasksRaiseStandInPW is the password of the static stand-in for the
// tasks-raise principal, which authenticates through the auth callout an
// embedded server can't run: the same grants, by password
// (a2aProvisionStandInPW's reason).
const a2aTasksRaiseStandInPW = "pw-tasks-raise-stand-in"

// TestTasksRaiseRaisesTasksOnARealServer is the measurement behind the
// tasks-raise principal's grants (tasksRaiseIdentity). The operator's
// nats.conf, run by an embedded server (nats-server 2.15, past the 2.12 that
// first applies a max_consumers change to a live stream), the streams
// provisioned as the script provisions them; then the tasks-raise subcommand
// the Job runs, as tasks-raise, raises TASKS. Zero publish or subscription
// violations for tasks-raise is the grant list being complete, and TASKS's
// config read back by another principal differs from the one before only in
// max_consumers.
//
// The refusal half is read from the server's log: tasks-raise reads and
// updates TASKS and nothing else, and provision still can't update TASKS.
func TestTasksRaiseRaisesTasksOnARealServer(t *testing.T) {
	agent := a2aTestAgent()
	creds := a2aFullCreds("a", "1")
	conf := a2aWithStaticTrustedUser(t,
		a2aWithProvisionStandIn(t, string(buildA2ANATSConfigSecret(agent, creds, a2aTestCalloutKeys(t), nil).Data["nats.conf"])),
		tasksRaiseIdentity(agent, agent.Namespace), a2aTasksRaiseStandInPW)
	s, log := a2aStartRenderedServer(t, conf)
	a2aProvisionLikeTheScript(t, s.ClientURL(), string(creds.Data["seed-password"]))

	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()

	_, seedJS := a2aConnectAs(t, s.ClientURL(), "seed", string(creds.Data["seed-password"]))
	config := func() jetstream.StreamConfig {
		t.Helper()
		stream, err := seedJS.Stream(ctx, a2aTasksStream)
		if err != nil {
			t.Fatal(err)
		}
		return stream.CachedInfo().Config
	}
	before := config()
	want := before.MaxConsumers + 36
	if before.MaxConsumers < 1 {
		t.Fatalf("TASKS provisioned with max_consumers %d, want a limit to raise", before.MaxConsumers)
	}

	// The subcommand the Job runs: its own flags, connection and inbox
	// prefix. The stand-in's password stands in for the projected bus token.
	tokenFile := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenFile, []byte(a2aTasksRaiseStandInPW+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	tlsDir, _ := a2aTestTLSMaterial(t)
	caFile := filepath.Join(tlsDir, a2aNATSTLSCAKey)
	url := strings.Replace(s.ClientURL(), "127.0.0.1", a2aTestServerName, 1)
	args := []string{"--server", url, "--ca-file", caFile, "--user", a2aTasksRaiseUser, "--token-file", tokenFile,
		"--stream", a2aTasksStream, "--max-consumers", fmt.Sprint(want)}
	var out, errOut bytes.Buffer
	if code := tasksraise.Main(ctx, args, &out, &errOut); code != 0 {
		t.Fatalf("tasks-raise exited %d: %s\nserver log: %q", code, errOut.String(), log.publishViolations(a2aTasksRaiseUser))
	}
	if w := fmt.Sprintf("max_consumers %d -> %d", before.MaxConsumers, want); !strings.Contains(out.String(), w) {
		t.Errorf("tasks-raise said %q, want %q", out.String(), w)
	}

	after := config()
	if after.MaxConsumers != want {
		t.Errorf("TASKS reads max_consumers %d after the raise, want %d", after.MaxConsumers, want)
	}
	expect := before
	expect.MaxConsumers = want
	expect.Metadata, after.Metadata = nil, nil
	if fmt.Sprintf("%+v", expect) != fmt.Sprintf("%+v", after) {
		t.Errorf("TASKS's config changed beyond max_consumers:\nbefore (max_consumers set to %d): %+v\nafter:  %+v", want, expect, after)
	}

	// Run again: TASKS already holds the target, so nothing is sent.
	out.Reset()
	if code := tasksraise.Main(ctx, args, &out, &errOut); code != 0 || !strings.Contains(out.String(), "already holds") {
		t.Errorf("a second run exited %d saying %q, want 0 and nothing to do", code, out.String())
	}

	if v := log.publishViolations(a2aTasksRaiseUser); len(v) != 0 {
		t.Errorf("the raise tripped %d publish violations for tasks-raise; each is a grant it is missing:\n%s", len(v), strings.Join(v, "\n"))
	}
	if v := log.subscriptionViolations(a2aTasksRaiseUser); len(v) != 0 {
		t.Errorf("the raise tripped %d subscription violations for tasks-raise:\n%s", len(v), strings.Join(v, "\n"))
	}

	// The refusals. tasks-raise updates TASKS and nothing else; provision,
	// which creates TASKS, still can't update it.
	raise, _ := a2aConnectAs(t, s.ClientURL(), a2aTasksRaiseUser, a2aTasksRaiseStandInPW)
	provision, _ := a2aConnectAs(t, s.ClientURL(), "provision", a2aProvisionStandInPW)
	for _, c := range []struct {
		user string
		conn *nats.Conn
		subj string
	}{
		{a2aTasksRaiseUser, raise, "$JS.API.STREAM.UPDATE.DIRECTORY"},
		{a2aTasksRaiseUser, raise, "$JS.API.STREAM.UPDATE." + a2aKVStreamPrefix + a2aSessionStateBucket},
		{a2aTasksRaiseUser, raise, "$JS.API.STREAM.INFO.DIRECTORY"},
		{a2aTasksRaiseUser, raise, "$JS.API.STREAM.CREATE." + a2aTasksStream},
		{a2aTasksRaiseUser, raise, "$JS.API.STREAM.DELETE." + a2aTasksStream},
		{a2aTasksRaiseUser, raise, "$JS.API.STREAM.PURGE." + a2aTasksStream},
		{a2aTasksRaiseUser, raise, "$JS.API.STREAM.MSG.GET." + a2aTasksStream},
		{a2aTasksRaiseUser, raise, "$JS.API.CONSUMER.CREATE." + a2aTasksStream + ".peek.a2a.tasks.>"},
		{a2aTasksRaiseUser, raise, "$JS.API.STREAM.NAMES"},
		{a2aTasksRaiseUser, raise, "$JS.API.INFO"},
		{a2aTasksRaiseUser, raise, "a2a.tasks.x.y.submit"},
		{"provision", provision, "$JS.API.STREAM.UPDATE." + a2aTasksStream},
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
