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
	"context"
	"fmt"
	"go/ast"
	"go/constant"
	"go/parser"
	"go/token"
	"go/types"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	batchv1 "k8s.io/api/batch/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// capBucketVerifierSource is the capability verifier's config check, which
// the operator's setting list is held to.
const capBucketVerifierSource = "../../../a2a/cmd/verifier/capbucket.go"

// capBucketRouteSettings are the verifier's settings that are routes, which
// capBucketRoutes names rather than capBucketSettingDrift.
var capBucketRouteSettings = []string{"subject_transform", "republish", "sources", "mirror"}

// capBucketProvisionedSettings are the settings the provision Job gives the
// bucket.
func capBucketProvisionedSettings() *a2aBusStreamSettings {
	return &a2aBusStreamSettings{DenyDelete: true, Discard: "new", Subjects: []string{"$KV.cap.>"}, MaxMsgsPerSubject: 1, MaxBytes: 256 << 20}
}

// capBucketVerifierChecks reads the verifier's capBucketDrift: the setting
// names it appends, in order, and its byte floor.
func capBucketVerifierChecks(t *testing.T) ([]string, int64) {
	t.Helper()
	fset := token.NewFileSet()
	f, err := parser.ParseFile(fset, capBucketVerifierSource, nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	var minBytes int64
	for _, d := range f.Decls {
		switch d := d.(type) {
		case *ast.FuncDecl:
			if d.Name.Name != "capBucketDrift" {
				continue
			}
			ast.Inspect(d.Body, func(n ast.Node) bool {
				call, ok := n.(*ast.CallExpr)
				if !ok || len(call.Args) != 2 {
					return true
				}
				if id, ok := call.Fun.(*ast.Ident); !ok || id.Name != "append" {
					return true
				}
				lit, ok := call.Args[1].(*ast.BasicLit)
				if !ok || lit.Kind != token.STRING {
					t.Fatalf("capBucketDrift appends a non-literal at %s", fset.Position(call.Pos()))
				}
				s, err := strconv.Unquote(lit.Value)
				if err != nil {
					t.Fatal(err)
				}
				names = append(names, s)
				return true
			})
		case *ast.GenDecl:
			for _, spec := range d.Specs {
				vs, ok := spec.(*ast.ValueSpec)
				if !ok {
					continue
				}
				for i, n := range vs.Names {
					if n.Name != "capBucketMinBytes" || i >= len(vs.Values) {
						continue
					}
					tv, err := types.Eval(token.NewFileSet(), nil, token.NoPos, types.ExprString(vs.Values[i]))
					if err != nil {
						t.Fatalf("capBucketMinBytes: %v", err)
					}
					v, ok := constant.Int64Val(tv.Value)
					if !ok {
						t.Fatalf("capBucketMinBytes = %v", tv.Value)
					}
					minBytes = v
				}
			}
		}
	}
	if len(names) == 0 || minBytes == 0 {
		t.Fatalf("found no checks (%q) or no byte floor (%d) in %s", names, minBytes, capBucketVerifierSource)
	}
	return names, minBytes
}

// The operator's setting list is the verifier's, less its routes, in the
// verifier's order, and the byte floor is the same: a setting the verifier
// gains or drops fails here until capBucketSettingDrift follows.
func TestTheCapBucketSettingsAreTheVerifiers(t *testing.T) {
	verifier, minBytes := capBucketVerifierChecks(t)
	for _, r := range capBucketRouteSettings {
		if !slices.Contains(verifier, r) {
			t.Errorf("route setting %q is no longer one of the verifier's (%q)", r, verifier)
		}
	}
	var want []string
	for _, n := range verifier {
		if !slices.Contains(capBucketRouteSettings, n) {
			want = append(want, n)
		}
	}
	all := &a2aBusStreamSettings{Discard: "old", Subjects: []string{">"}, MaxMsgsPerSubject: 5, MaxBytes: 1, Sealed: true}
	if got := capBucketSettingDrift(a2aBusStream{Settings: all}, minBytes); !slices.Equal(got, want) {
		t.Fatalf("every setting lost:\n got %q\nwant %q (the verifier's, less its routes)", got, want)
	}
	agent := &agentv1alpha1.PlatformAgent{}
	if r := capBucketRenderedMaxBytes(agent); r != minBytes {
		t.Fatalf("the render's byte limit %d, the verifier's floor %d", r, minBytes)
	}
}

func TestTheCapBucketsSettingDrift(t *testing.T) {
	const floor = 256 << 20
	if d := capBucketSettingDrift(a2aBusStream{Settings: capBucketProvisionedSettings()}, floor); d != nil {
		t.Fatalf("the provisioned settings drift: %q", d)
	}
	if d := capBucketSettingDrift(a2aBusStream{}, floor); d != nil {
		t.Fatalf("no config reported, yet drift %q", d)
	}
	for _, c := range []struct {
		name   string
		change func(*a2aBusStreamSettings)
		want   []string
	}{
		{"deletes allowed", func(s *a2aBusStreamSettings) { s.DenyDelete = false }, []string{"deny_delete"}},
		{"old dropped", func(s *a2aBusStreamSettings) { s.Discard = "old" }, []string{"discard"}},
		{"no discard reported", func(s *a2aBusStreamSettings) { s.Discard = "" }, []string{"discard"}},
		{"a wider subject", func(s *a2aBusStreamSettings) { s.Subjects = []string{"$KV.>"} }, []string{"subjects"}},
		{"a second subject", func(s *a2aBusStreamSettings) { s.Subjects = append(s.Subjects, "x.>") }, []string{"subjects"}},
		{"no subject", func(s *a2aBusStreamSettings) { s.Subjects = nil }, []string{"subjects"}},
		{"two values a key", func(s *a2aBusStreamSettings) { s.MaxMsgsPerSubject = 2 }, []string{"max_msgs_per_subject"}},
		{"no value limit", func(s *a2aBusStreamSettings) { s.MaxMsgsPerSubject = -1 }, []string{"max_msgs_per_subject"}},
		{"a lower byte limit", func(s *a2aBusStreamSettings) { s.MaxBytes = floor - 1 }, []string{"max_bytes"}},
		{"no byte limit", func(s *a2aBusStreamSettings) { s.MaxBytes = -1 }, nil},
		{"a higher byte limit", func(s *a2aBusStreamSettings) { s.MaxBytes = floor + 1 }, nil},
		{"sealed", func(s *a2aBusStreamSettings) { s.Sealed = true }, []string{"sealed"}},
		{"two lost", func(s *a2aBusStreamSettings) { s.Sealed, s.DenyDelete = true, false }, []string{"deny_delete", "sealed"}},
	} {
		s := capBucketProvisionedSettings()
		c.change(s)
		if got := capBucketSettingDrift(a2aBusStream{Settings: s}, floor); !slices.Equal(got, c.want) {
			t.Errorf("%s: drift %q, want %q", c.name, got, c.want)
		}
	}
}

// The settings, read from a real server's /jsz rather than a hand-written
// body, so the field names are the server's.
func TestTheJszReportDecodesTheCapBucketsSettings(t *testing.T) {
	s, err := natsserver.NewServer(&natsserver.Options{Host: "127.0.0.1", Port: -1, HTTPHost: "127.0.0.1", HTTPPort: -1,
		JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true})
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(s.Shutdown)
	nc, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	cfg := &nats.StreamConfig{Name: "KV_" + a2aCapBucket, Subjects: []string{"$KV.cap.>"}, MaxBytes: 256 << 20, Discard: nats.DiscardNew,
		MaxMsgsPerSubject: 1, DenyDelete: true, AllowRollup: true}
	if _, err := js.AddStream(cfg); err != nil {
		t.Fatal(err)
	}
	read := func() a2aBusStream {
		t.Helper()
		resp, err := http.Get(fmt.Sprintf("http://%s:%d%s", "127.0.0.1", s.MonitorAddr().Port, a2aBusJszStreamsPath))
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = resp.Body.Close() }()
		got, err := decodeA2AJsz("jsz", resp.Body)
		if err != nil {
			t.Fatal(err)
		}
		return got["KV_"+a2aCapBucket]
	}
	b := read()
	if b.Settings == nil {
		t.Fatal("no settings decoded from a report with the config")
	}
	if want := capBucketProvisionedSettings(); b.Settings.DenyDelete != want.DenyDelete || b.Settings.Discard != want.Discard ||
		!slices.Equal(b.Settings.Subjects, want.Subjects) || b.Settings.MaxMsgsPerSubject != want.MaxMsgsPerSubject ||
		b.Settings.MaxBytes != want.MaxBytes || b.Settings.Sealed {
		t.Fatalf("decoded %+v, want %+v", *b.Settings, *want)
	}
	if d := capBucketSettingDrift(b, 256<<20); d != nil {
		t.Fatalf("the provisioned bucket drifts: %q", d)
	}
	cfg.Discard, cfg.MaxMsgsPerSubject, cfg.MaxBytes = nats.DiscardOld, 5, 1<<20
	if _, err := js.UpdateStream(cfg); err != nil {
		t.Fatal(err)
	}
	if d, want := capBucketSettingDrift(read(), 256<<20), []string{"discard", "max_msgs_per_subject", "max_bytes"}; !slices.Equal(d, want) {
		t.Fatalf("after an edit: drift %q, want %q", d, want)
	}
	cfg.Sealed = true
	if _, err := js.UpdateStream(cfg); err != nil {
		t.Fatal(err)
	}
	if d := capBucketSettingDrift(read(), 256<<20); !slices.Contains(d, "sealed") {
		t.Fatalf("after sealing: drift %q, want sealed among it", d)
	}
}

// A route comes before a lost setting, and a lost setting before the fill.
func TestThePollOrdersTheCapBucketsReasons(t *testing.T) {
	agent := busStreamsAgent(1)
	rig := newBusStreamsRig(t, 1, busStreamsJob(agent, busStreamsTestNow.Add(-time.Hour), batchv1.JobComplete))
	capBucket := a2aBusStream{MaxAge: a2aCapBucketMinAge, Settings: capBucketProvisionedSettings()}
	rig.poller.r.busStreamState = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
		cb := capBucket
		s := *capBucket.Settings
		cb.Settings = &s
		return map[string]a2aBusStream{"KV_" + a2aCapBucket: cb}, nil
	}
	rig.serve(1, a2aProvisionedStreams...)
	base := rig.source.bodies[busStreamsAddr(0)]
	fill := func(used int) {
		rig.source.bodies[busStreamsAddr(0)] = base + fmt.Sprintf("jetstream_stream_total_bytes{stream_name=\"KV_cap\"} %d\njetstream_stream_limit_bytes{stream_name=\"KV_cap\"} %d\n", used<<20, 100<<20)
	}
	cond := func() *metav1.Condition {
		return meta.FindStatusCondition(rig.agent().Status.Conditions, capBucketConditionType)
	}
	expect := func(step, reason, says string) {
		t.Helper()
		rig.poll()
		c := cond()
		if c == nil || c.Reason != reason || !strings.Contains(c.Message, says) {
			t.Fatalf("%s: %+v, want %s saying %q", step, c, reason, says)
		}
		if reason != capBucketReasonHealthy && c.Status != metav1.ConditionFalse {
			t.Fatalf("%s: status %s, want False", step, c.Status)
		}
	}
	fill(10)
	expect("provisioned", capBucketReasonHealthy, "")
	fill(90)
	expect("full", capBucketReasonNearFull, "")
	capBucket.Settings.Sealed, capBucket.Settings.Discard = true, "old"
	expect("full and lost settings", capBucketReasonSettingDrift, "lost settings the provision Job gives it: discard, sealed.")
	capBucket.Mirror = true
	expect("full, lost settings and a route", capBucketReasonUnprovisionedRoute, "KV_cap mirrors another stream")
	capBucket.Mirror = false
	expect("route removed", capBucketReasonSettingDrift, "discard, sealed")
	capBucket.Settings.Sealed, capBucket.Settings.Discard = false, "new"
	expect("settings back", capBucketReasonNearFull, "")
	capBucket.Settings.MaxBytes = 128 << 20
	expect("a byte limit below the render's", capBucketReasonSettingDrift, "gives it: max_bytes.")
	capBucket.Settings.MaxBytes = 256 << 20
	expect("byte limit back", capBucketReasonNearFull, "")
	fill(10)
	expect("room again", capBucketReasonHealthy, "")
}

// A report without the stream's config leaves its settings unread, so the
// bucket is not judged to have lost them all.
func TestAReportWithoutConfigLeavesTheSettingsUnread(t *testing.T) {
	got, err := decodeA2AJsz("jsz", strings.NewReader(`{"account_details":[{"stream_detail":[{"name":"KV_cap","state":{"bytes":1,"messages":1}}]}]}`))
	if err != nil {
		t.Fatal(err)
	}
	b, ok := got["KV_"+a2aCapBucket]
	if !ok {
		t.Fatalf("KV_cap not decoded: %+v", got)
	}
	if b.Settings != nil {
		t.Fatalf("settings decoded from a report without config: %+v", *b.Settings)
	}
	if d := capBucketSettingDrift(b, 256<<20); d != nil {
		t.Fatalf("drift %q from a report without config", d)
	}
}

// A sealed stream can't be unsealed, so a message naming sealed says to
// recreate the bucket instead of setting the settings back; one without
// sealed says to set them back. Each ends with the bucket's ages.
func TestASealedCapBucketsMessageNamesANewBucket(t *testing.T) {
	ages := capBucketAges(a2aCapBucketMinAge, a2aCapBucketMinAge, "")
	const setBack, recreate = "Set them back on the KV_cap stream.", "delete the KV_cap stream and let provisioning recreate the bucket"
	for _, c := range []struct {
		drift      []string
		says, not_ string
	}{
		{[]string{"discard"}, setBack, recreate},
		{[]string{"deny_delete", "subjects"}, setBack, recreate},
		{[]string{"sealed"}, recreate, setBack},
		{[]string{"discard", "sealed"}, recreate, setBack},
	} {
		m := capBucketSettingDriftCondition(c.drift, ages).Message
		if !strings.Contains(m, c.says) || strings.Contains(m, c.not_) {
			t.Errorf("drift %q: %q, want it to say %q and not %q", c.drift, m, c.says, c.not_)
		}
		if !strings.Contains(m, "lost settings the provision Job gives it: "+strings.Join(c.drift, ", ")+".") {
			t.Errorf("drift %q: %q does not name the settings", c.drift, m)
		}
		if !strings.HasSuffix(m, " "+ages) {
			t.Errorf("drift %q: %q, want it to end with the ages %q", c.drift, m, ages)
		}
	}
}

// capBucketJszServer starts a JetStream server and returns its JetStream
// context and a read of the cap bucket from its /jsz report.
func capBucketJszServer(t *testing.T) (nats.JetStreamContext, func() a2aBusStream) {
	t.Helper()
	s, err := natsserver.NewServer(&natsserver.Options{Host: "127.0.0.1", Port: -1, HTTPHost: "127.0.0.1", HTTPPort: -1,
		JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true})
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(s.Shutdown)
	nc, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	return js, func() a2aBusStream {
		t.Helper()
		resp, err := http.Get(fmt.Sprintf("http://%s:%d%s", "127.0.0.1", s.MonitorAddr().Port, a2aBusJszStreamsPath))
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = resp.Body.Close() }()
		got, err := decodeA2AJsz("jsz", resp.Body)
		if err != nil {
			t.Fatal(err)
		}
		return got["KV_"+a2aCapBucket]
	}
}

// capBucketProvisionedConfig is the stream config the provision Job's
// `kv add cap` gives the bucket, in the parts capBucketSettingDrift reads.
func capBucketProvisionedConfig() *nats.StreamConfig {
	return &nats.StreamConfig{Name: "KV_" + a2aCapBucket, Subjects: []string{"$KV.cap.>"}, MaxBytes: 256 << 20, Discard: nats.DiscardNew,
		MaxMsgsPerSubject: 1, DenyDelete: true, AllowRollup: true}
}

// A bucket created without deletes denied, and one whose subject was
// widened, read from a real server's report: each names that one setting.
// And a sealed bucket can't be unsealed, while another change still goes
// through and leaves it sealed, which is why its message names a new bucket.
func TestTheJszReportShowsALostDenyDeleteAWiderSubjectAndASealedBucket(t *testing.T) {
	t.Run("deletes allowed", func(t *testing.T) {
		js, read := capBucketJszServer(t)
		cfg := capBucketProvisionedConfig()
		cfg.DenyDelete = false
		if _, err := js.AddStream(cfg); err != nil {
			t.Fatal(err)
		}
		if d, want := capBucketSettingDrift(read(), 256<<20), []string{"deny_delete"}; !slices.Equal(d, want) {
			t.Fatalf("drift %q, want %q", d, want)
		}
	})
	t.Run("a wider subject", func(t *testing.T) {
		js, read := capBucketJszServer(t)
		cfg := capBucketProvisionedConfig()
		if _, err := js.AddStream(cfg); err != nil {
			t.Fatal(err)
		}
		cfg.Subjects = []string{"$KV.>"}
		if _, err := js.UpdateStream(cfg); err != nil {
			t.Fatal(err)
		}
		if d, want := capBucketSettingDrift(read(), 256<<20), []string{"subjects"}; !slices.Equal(d, want) {
			t.Fatalf("drift %q, want %q", d, want)
		}
	})
	t.Run("sealed", func(t *testing.T) {
		js, read := capBucketJszServer(t)
		cfg := capBucketProvisionedConfig()
		if _, err := js.AddStream(cfg); err != nil {
			t.Fatal(err)
		}
		cfg.Sealed = true
		if _, err := js.UpdateStream(cfg); err != nil {
			t.Fatal(err)
		}
		if d, want := capBucketSettingDrift(read(), 256<<20), []string{"sealed"}; !slices.Equal(d, want) {
			t.Fatalf("drift %q, want %q", d, want)
		}
		cfg.Sealed = false
		if _, err := js.UpdateStream(cfg); err == nil {
			t.Fatal("a sealed stream was unsealed; its message must not name a new bucket as the only way back")
		}
		// Another change, made from the sealed stream's own config, goes
		// through, and the bucket is still sealed.
		info, err := js.StreamInfo("KV_" + a2aCapBucket)
		if err != nil {
			t.Fatal(err)
		}
		next := info.Config
		next.MaxBytes = 512 << 20
		if _, err := js.UpdateStream(&next); err != nil {
			t.Fatalf("a change other than unsealing, from the sealed stream's own config: %v", err)
		}
		b := read()
		if b.Settings.MaxBytes != 512<<20 {
			t.Fatalf("max_bytes %d after the change, want %d", b.Settings.MaxBytes, 512<<20)
		}
		if d, want := capBucketSettingDrift(b, 256<<20), []string{"sealed"}; !slices.Equal(d, want) {
			t.Fatalf("after the change: drift %q, want %q", d, want)
		}
	})
}

// A setting the operator can't decode, a field one stream's config reports
// with another type, leaves that stream's settings unread and nothing else:
// the report still decodes, the other readers (the session cap's
// max_consumers, the bucket's max_age, its bytes) read it, and another
// stream's settings are still read.
func TestAWrongTypedSettingLeavesTheOtherReadersWorking(t *testing.T) {
	const body = `{"account_details":[{"stream_detail":[
		{"name":"TASKS","config":{"name":"TASKS","max_consumers":7},"state":{"bytes":3,"messages":1}},
		{"name":"KV_cap","config":{"name":"KV_cap","max_age":604800000000000,"deny_delete":"yes","discard":"new","subjects":["$KV.cap.>"],"max_msgs_per_subject":1,"max_bytes":268435456},"state":{"bytes":5,"messages":2}},
		{"name":"KV_feedback","config":{"name":"KV_feedback","deny_delete":true,"discard":"new","subjects":["$KV.feedback.>"],"max_msgs_per_subject":1,"max_bytes":67108864},"state":{"bytes":1,"messages":1}}
	]}]}`
	got, err := decodeA2AJsz("jsz", strings.NewReader(body))
	if err != nil {
		t.Fatalf("a wrong-typed setting failed the whole report: %v", err)
	}
	if got["TASKS"].MaxConsumers != 7 {
		t.Errorf("TASKS max_consumers %d, want 7", got["TASKS"].MaxConsumers)
	}
	capB := got["KV_"+a2aCapBucket]
	if capB.MaxAge != 7*24*time.Hour || capB.Bytes != 5 {
		t.Errorf("KV_cap max_age %s bytes %d, want 168h and 5", capB.MaxAge, capB.Bytes)
	}
	if capB.Settings != nil {
		t.Errorf("KV_cap settings read from a wrong-typed field: %+v", *capB.Settings)
	}
	if d := capBucketSettingDrift(capB, 256<<20); d != nil {
		t.Errorf("drift %q from settings it couldn't read", d)
	}
	if f := got["KV_feedback"].Settings; f == nil || !f.DenyDelete || f.MaxBytes != 67108864 {
		t.Errorf("KV_feedback settings %+v, want them read", f)
	}
}

// A poll that can't read the cap bucket's settings (the server reported a
// config the operator couldn't decode) leaves A2ACapBucketHealthy as it
// stands, as a poll with no reading of the fill does. A SettingDrift the bucket
// already has is not overwritten with Healthy or NearFull, since the settings
// it names were never read. A route, which the main decode reads, is still
// judged.
func TestUnreadableCapBucketSettingsLeaveTheReasonAsItStands(t *testing.T) {
	agent := busStreamsAgent(1)
	rig := newBusStreamsRig(t, 1, busStreamsJob(agent, busStreamsTestNow.Add(-time.Hour), batchv1.JobComplete))
	capBucket := a2aBusStream{MaxAge: a2aCapBucketMinAge, Settings: capBucketProvisionedSettings()}
	rig.poller.r.busStreamState = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
		cb := capBucket
		if capBucket.Settings != nil {
			s := *capBucket.Settings
			cb.Settings = &s
		}
		return map[string]a2aBusStream{"KV_" + a2aCapBucket: cb}, nil
	}
	rig.serve(1, a2aProvisionedStreams...)
	base := rig.source.bodies[busStreamsAddr(0)]
	fill := func(used int) {
		rig.source.bodies[busStreamsAddr(0)] = base + fmt.Sprintf("jetstream_stream_total_bytes{stream_name=\"KV_cap\"} %d\njetstream_stream_limit_bytes{stream_name=\"KV_cap\"} %d\n", used<<20, 100<<20)
	}
	poll := func() metav1.Condition {
		t.Helper()
		rig.poll()
		c := meta.FindStatusCondition(rig.agent().Status.Conditions, capBucketConditionType)
		if c == nil {
			t.Fatal("no A2ACapBucketHealthy")
		}
		return *c
	}
	fill(10)
	capBucket.Settings.DenyDelete = false
	drifted := poll()
	if drifted.Reason != capBucketReasonSettingDrift {
		t.Fatalf("lost deny_delete: %+v, want SettingDrift", drifted)
	}
	capBucket.Settings, capBucket.SettingsUnread = nil, true
	for _, used := range []int{10, 90} {
		fill(used)
		if got := poll(); got.Reason != drifted.Reason || got.Message != drifted.Message || got.Status != drifted.Status {
			t.Fatalf("settings unreadable at %d%% full: %+v, want the SettingDrift as it stood: %+v", used, got, drifted)
		}
	}
	capBucket.Mirror = true
	if got := poll(); got.Reason != capBucketReasonUnprovisionedRoute {
		t.Fatalf("a route with the settings unreadable: %+v, want UnprovisionedRoute", got)
	}
}

// The decode marks a stream whose reported config it couldn't read, and only
// that one: a stream reported without a config has no settings and no mark.
func TestTheDecodeMarksOnlyAnUnreadableConfig(t *testing.T) {
	got, err := decodeA2AJsz("jsz", strings.NewReader(`{"account_details":[{"stream_detail":[`+
		`{"name":"KV_cap","config":{"name":"KV_cap","deny_delete":"yes"},"state":{"bytes":1}},`+
		`{"name":"TASKS","state":{"bytes":1}},`+
		`{"name":"EVENTS","config":{"name":"EVENTS","deny_delete":true},"state":{"bytes":1}}]}]}`))
	if err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]bool{"KV_cap": true, "TASKS": false, "EVENTS": false} {
		if got[name].SettingsUnread != want {
			t.Errorf("%s: SettingsUnread %v, want %v", name, got[name].SettingsUnread, want)
		}
	}
	if got["EVENTS"].Settings == nil || got["KV_cap"].Settings != nil || got["TASKS"].Settings != nil {
		t.Fatalf("settings: KV_cap %v, TASKS %v, EVENTS %v", got["KV_cap"].Settings, got["TASKS"].Settings, got["EVENTS"].Settings)
	}
}
