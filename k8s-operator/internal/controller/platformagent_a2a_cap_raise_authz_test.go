/*
Copyright 2026 Google LLC.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/busmigrate"
)

// a2aCapRaiseStandInPW is the password of the static stand-in for a raise
// run's principal, which authenticates through the auth callout an embedded
// server can't run: the same grants, by password (a2aProvisionStandInPW's
// reason).
const a2aCapRaiseStandInPW = "pw-cap-raise-stand-in"

// TestTheCapRaiseRaisesTheAgeOnARealServer runs the raise as a run's
// principal against the operator's nats.conf on an embedded server, the
// streams provisioned as the script provisions them (the cap bucket with no
// age, as one created before the bound existed). The raise sets the age,
// changes nothing else, never lowers it, and trips no violation: its grants,
// the bucket's info and update plus its own inbox, are enough. Everything
// else it tries is refused.
func TestTheCapRaiseRaisesTheAgeOnARealServer(t *testing.T) {
	agent := a2aTestAgent()
	run := capRaiseAttempt{RunID: "20261210-120000", At: time.Now(), TargetSeconds: int64(10 * 24 * time.Hour / time.Second)}
	id := capRaiseIdentity(agent, run)
	creds := a2aFullCreds("a", "1")
	conf := a2aWithProvisionStandIn(t, string(buildA2ANATSConfigSecret(agent, creds, a2aTestCalloutKeys(t), nil).Data["nats.conf"]))
	conf = a2aWithStaticTrustedUser(t, conf, id, a2aCapRaiseStandInPW)
	s, log := a2aStartRenderedServer(t, conf)
	a2aProvisionLikeTheScript(t, s.ClientURL(), string(creds.Data["seed-password"]))
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()

	seed, _ := a2aConnectAs(t, s.ClientURL(), "seed", string(creds.Data["seed-password"]))
	seedJS, err := seed.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	config := func() nats.StreamConfig {
		t.Helper()
		info, err := seedJS.StreamInfo(busmigrate.CapRaiseStream)
		if err != nil {
			t.Fatal(err)
		}
		return info.Config
	}
	before := config()
	if before.MaxAge != 0 {
		t.Fatalf("the provisioned cap bucket has max age %s, want none for this test", before.MaxAge)
	}

	raiser, _ := a2aConnectAs(t, s.ClientURL(), id.user, a2aCapRaiseStandInPW)
	target := time.Duration(run.TargetSeconds) * time.Second
	report, err := busmigrate.RaiseCapBucketAge(ctx, raiser, target)
	if err != nil {
		t.Fatalf("the raise: %v\nserver log: %q", err, log.publishViolations(id.user))
	}
	if !report.Raised || report.FromSeconds != 0 || report.ToSeconds != run.TargetSeconds {
		t.Errorf("report %+v, want raised from 0 to %d", report, run.TargetSeconds)
	}
	after := config()
	want := before
	want.MaxAge = target
	if after.MaxAge != target {
		t.Errorf("max age after the raise %s, want %s", after.MaxAge, target)
	}
	after.Metadata, want.Metadata = nil, nil
	if !reflect.DeepEqual(after, want) {
		t.Errorf("the raise changed more than max_age:\n got %+v\nwant %+v", after, want)
	}

	// Again, and with a lower target: nothing changes.
	for _, target := range []time.Duration{target, busmigrate.CapRaiseMinAge} {
		report, err := busmigrate.RaiseCapBucketAge(ctx, raiser, target)
		if err != nil || report.Raised || report.ToSeconds != run.TargetSeconds {
			t.Errorf("a raise to %s over %ds: %+v, %v; want no change", target, run.TargetSeconds, report, err)
		}
	}
	if got := config().MaxAge; got != time.Duration(run.TargetSeconds)*time.Second {
		t.Errorf("max age %s after a lower target, want it kept", got)
	}

	// The subcommand the Job runs, over TLS, with its own flags and inbox
	// prefix. The stand-in's password stands in for the projected token.
	tokenFile := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenFile, []byte(a2aCapRaiseStandInPW+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	report2 := filepath.Join(t.TempDir(), "report")
	tlsDir, _ := a2aTestTLSMaterial(t)
	url := strings.Replace(s.ClientURL(), "127.0.0.1", a2aTestServerName, 1)
	var errOut bytes.Buffer
	if code := busmigrate.CapRaiseMain(ctx, []string{"--server", url, "--ca-file", filepath.Join(tlsDir, a2aNATSTLSCAKey),
		"--user", id.user, "--token-file", tokenFile, "--max-age-seconds", "1000000", "--termination-log", report2}, &errOut); code != 0 {
		t.Fatalf("cap-raise exited %d: %s\nserver log: %q", code, errOut.String(), log.publishViolations(id.user))
	}
	if got := config().MaxAge; got != 1000000*time.Second {
		t.Errorf("max age after the subcommand %s, want 1000000s", got)
	}
	if body, err := os.ReadFile(report2); err != nil || !strings.Contains(string(body), `"raised":true`) {
		t.Errorf("the subcommand's report: %s, %v", body, err)
	}

	if v := log.publishViolations(id.user); len(v) != 0 {
		t.Errorf("the raise tripped %d publish violations; each is a grant it is missing:\n%s", len(v), strings.Join(v, "\n"))
	}
	if v := log.subscriptionViolations(id.user); len(v) != 0 {
		t.Errorf("the raise tripped %d subscription violations:\n%s", len(v), strings.Join(v, "\n"))
	}

	// The refusals: no read of an entry, no other change to the bucket, no
	// other stream, no write onto the bucket's subjects.
	for _, subj := range []string{
		"$JS.API.DIRECT.GET.KV_cap",
		"$JS.API.STREAM.MSG.GET.KV_cap",
		"$JS.API.STREAM.DELETE.KV_cap",
		"$JS.API.STREAM.PURGE.KV_cap",
		"$JS.API.STREAM.SNAPSHOT.KV_cap",
		"$JS.API.CONSUMER.CREATE.KV_cap",
		"$JS.API.STREAM.UPDATE." + a2aTasksStream,
		"$JS.API.STREAM.INFO." + a2aTasksStream,
		"$JS.API.STREAM.CREATE.OTHER",
		"$KV.cap.root.x",
	} {
		msg, err := raiser.Request(subj, nil, 250*time.Millisecond)
		if err == nil {
			t.Errorf("%s ALLOWED: %s", subj, msg.Data)
			continue
		}
		if !log.refusedPublish(id.user, subj) {
			t.Errorf("%s: no reply (%v), but the server logged no publish violation for it", subj, err)
		}
	}
}
