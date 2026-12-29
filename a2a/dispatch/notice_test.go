package dispatch

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/gateway"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The dispatcher's terminal is read by the gateway's relay and its tasks/get
// replay, both under the gateway's agreement policy, which refuses a
// `.supervisor` writer it does not name. The terminal as published must pass
// that policy, or the gateway drops it as a protocol error and the task never
// ends there.
func TestTheDispatchersTerminalPassesTheGatewaysAgreement(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	got := make(chan *nats.Msg, 4)
	sub, err := b.admin.ChanSubscribe("a2a.tasks.*.*."+lib.TaskClassSupervisor, got)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = sub.Unsubscribe() })
	b.runDispatcher(testConfig(), oneProfile("tse", 2, "tse-0"), &fakeVerifier{})
	b.submitWith("tse", "read", lib.SubmitKindTop, "task-refused", "", map[string]string{})
	select {
	case msg := <-got:
		env, err := lib.ParseEnvelope(msg.Data)
		if err != nil {
			t.Fatal(err)
		}
		if err := lib.CheckSubjectAgreement(msg.Subject, env, gateway.SupervisorAgreement(nil)); err != nil {
			t.Errorf("the gateway refuses the dispatcher's terminal: %v", err)
		}
	case <-time.After(15 * time.Second):
		t.Fatal("no terminal on .supervisor")
	}
}

// A task id is unique only within its (profile, tier, kind), and the TASKS
// stream deduplicates on the terminal's envelope id: two profiles refusing
// the same task id each store their terminal, since each loop draws its own
// id. A repeat under a new id (a retry after a send stored but whose ack was
// lost, or a new retry loop after a restart between the publish and the
// settle) stores a second identical final status, which readers fold past:
// the cost #6883 named, on the five-token form too.
func TestTwoProfilesSharingATaskIDEachStoreTheirTerminal(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0", "tse2-0")
	b.ensure("tse", 2, 0, "read")
	b.ensure("tse2", 2, 0, "read")
	ti := oneProfile("tse", 2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.Profiles = append(c.Profiles, testProfile("tse2", 2)) })
	ti.pool.Set("tse2", "read", "tse2-0")
	d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	// No capability key: each is refused at admission with a terminal.
	b.submitWith("tse", "read", lib.SubmitKindTop, "task-1", "", map[string]string{})
	b.submitWith("tse2", "read", lib.SubmitKindTop, "task-1", "", map[string]string{})
	stored := func(profile string) uint64 {
		t.Helper()
		info, err := b.js.Stream(b.ctx, "TASKS")
		if err != nil {
			t.Fatal(err)
		}
		si, err := info.Info(b.ctx, jetstream.WithSubjectFilter(lib.TaskSupervisorSubject(profile, "task-1")))
		if err != nil {
			t.Fatal(err)
		}
		return si.State.Subjects[lib.TaskSupervisorSubject(profile, "task-1")]
	}
	waitFor(t, 15*time.Second, "both profiles' terminals stored", func() bool { return stored("tse") == 1 && stored("tse2") == 1 })
	hk := holdKey{"tse", "read", lib.SubmitKindTop, "task-1"}
	sub := submissionEnv(t, "tse", "task-1", "", map[string]string{})
	if err := d.publishTerminal(b.ctx, nil, hk, sub, lib.StateRejected, ReasonVerifierRefused, ""); err != nil {
		t.Fatal(err)
	}
	if n := stored("tse"); n != 2 {
		t.Errorf("a repeat terminal from a new loop: %d stored, want 2 under their own ids", n)
	}
	if n := stored("tse2"); n != 1 {
		t.Errorf("the other profile's terminal: %d stored, want 1", n)
	}
}

// Under the operator's switch (DispatchConfig.ProfileSupervisorForm, #5301)
// the terminal goes on the profile's six-token supervisor subject, and the
// gateway's agreement still takes it; without the switch it stays on the
// five-token one.
func TestTheTerminalTakesTheConfiguredSupervisorForm(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		form, want string
	}{
		{"", lib.TaskSupervisorSubject("tse", "task-form")},
		{lib.ProfileSupervisorFormProfile, lib.ProfileSupervisorSubject("tse", "task-form")},
	} {
		t.Run("form="+tc.form, func(t *testing.T) {
			b := newBus(t, "tse-0")
			b.ensure("tse", 2, 0, "read")
			got := make(chan *nats.Msg, 4)
			sub, err := b.admin.ChanSubscribe("a2a.tasks.>", got)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = sub.Unsubscribe() })
			ti := oneProfile("tse", 2, "tse-0")
			ti.update(func(c *lib.DispatchConfig) { c.ProfileSupervisorForm = tc.form })
			b.runDispatcher(testConfig(), ti, &fakeVerifier{})
			b.submitWith("tse", "read", lib.SubmitKindTop, "task-form", "", map[string]string{})
			deadline := time.After(15 * time.Second)
			for {
				select {
				case msg := <-got:
					if !lib.IsTaskSupervisorSubject(msg.Subject, "tse", "task-form") {
						continue
					}
					if msg.Subject != tc.want {
						t.Fatalf("terminal on %q, want %q", msg.Subject, tc.want)
					}
					env, err := lib.ParseEnvelope(msg.Data)
					if err != nil {
						t.Fatal(err)
					}
					if err := lib.CheckSubjectAgreement(msg.Subject, env, gateway.SupervisorAgreement(nil)); err != nil {
						t.Errorf("the gateway refuses the dispatcher's terminal on %q: %v", msg.Subject, err)
					}
					return
				case <-deadline:
					t.Fatal("no terminal on a supervisor subject")
				}
			}
		})
	}
}

// noSixTokenUser is a dispatcher user refused the six-token supervisor form
// (a grant that hasn't reached its connection, #5301) and allowed the rest,
// the five-token form included.
func noSixTokenUser() []*natsserver.User {
	return []*natsserver.User{{Username: "disp-nosix", Password: dispPass, Permissions: &natsserver.Permissions{
		Publish: &natsserver.SubjectPermission{Allow: []string{">"}, Deny: []string{"a2a.tasks." + lib.TaskProfileSupervisorToken + ".>"}}}}}
}

// storedOn counts the TASKS messages on subject.
func (b *bus) storedOn(subject string) uint64 {
	b.t.Helper()
	info, err := b.js.Stream(b.ctx, "TASKS")
	if err != nil {
		b.t.Fatal(err)
	}
	si, err := info.Info(b.ctx, jetstream.WithSubjectFilter(subject))
	if err != nil {
		b.t.Fatal(err)
	}
	return si.State.Subjects[subject]
}

// A latched dispatcher (the six-token form) whose connection is refused that
// form never writes the terminal on the five-token one, which readers past
// the cutoff don't take as a profile task's (#5301). A refusal at admission
// (endUnstarted, which used to retry without end) retries until
// DroppedTerminalGiveUp, then settles without a terminal: the tombstone
// written, the submission terminated, the give-up counted.
func TestARefusedSixTokenTerminalIsBoundedAndNeverFallsBack(t *testing.T) {
	t.Parallel()
	b := newBusWith(t, noSixTokenUser(), "tse-0")
	b.ensure("tse", 2, 0, "read")
	var g grantSwitch
	g.set("disp-nosix")
	ti := oneProfile("tse", 2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.ProfileSupervisorForm = lib.ProfileSupervisorFormProfile })
	cfg := testConfig()
	cfg.DroppedTerminalGiveUp = time.Second
	d, _ := b.runPrepared(b.connectAs(&g), cfg, ti, &fakeVerifier{}, nil)
	// No capability key: refused at admission.
	b.submitWith("tse", "read", lib.SubmitKindTop, "task-refused", "", map[string]string{})
	durable := lib.ProfileDurableName("tse", "read", lib.SubmitKindTop)
	waitFor(t, 60*time.Second, "the refused task settled without a terminal", func() bool {
		ack, num := b.pending(durable)
		return d.Health().SupervisorGiveUps == 1 && ack == 0 && num == 0
	})
	if n := b.storedOn(lib.TaskSupervisorSubject("tse", "task-refused")); n != 0 {
		t.Errorf("%d terminals on the five-token subject, want none: the refusal fell back", n)
	}
	if ts := b.terminalsOf("task-refused"); len(ts) != 0 {
		t.Errorf("terminals %+v, want none", ts)
	}
	key := lib.ProfileLeaseKey("tse", "read", lib.ProfileLeaseRefusedPod, "task-refused")
	if rec, ok := b.tombstones()[key]; !ok || !rec.Finished() {
		t.Errorf("no tombstone under %s: %v", key, b.records())
	}
	// Given up on, the end is still the one the dispatcher decided.
	if n := endsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndRejected); n != 1 {
		t.Errorf("rejected ends = %v, want 1", n)
	}
}

// The held-task path (publishTerminalRetry) is bounded the same way on a
// latched install: a task whose worker is lost, with its six-token terminal
// refused, is settled after DroppedTerminalGiveUp: its slot freed, its
// tombstone written, the give-up counted, and nothing on either form.
func TestAHeldTasksRefusedTerminalSettlesAfterTheBound(t *testing.T) {
	t.Parallel()
	b := newBusWith(t, noSixTokenUser(), "tse-0")
	b.ensure("tse", 2, 0, "read")
	w := b.worker("tse", "read", "tse-0", answerAccept, time.Hour)
	var g grantSwitch
	g.set("disp-nosix")
	ti := oneProfile("tse", 2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.ProfileSupervisorForm = lib.ProfileSupervisorFormProfile })
	cfg := testConfig()
	cfg.DroppedTerminalGiveUp = time.Second
	d, _ := b.runPrepared(b.connectAs(&g), cfg, ti, &fakeVerifier{}, nil)
	b.submit("tse", "read", lib.SubmitKindTop, "task-held")
	waitFor(t, 10*time.Second, "the task running", func() bool { return d.Health().Running["tse"] == 1 })
	w.kill()
	waitFor(t, 60*time.Second, "the held task settled without a terminal", func() bool {
		return d.Health().SupervisorGiveUps == 1 && d.Health().Running["tse"] == 0 && len(b.leases()) == 0
	})
	// Given up on, the end is still the one the dispatcher decided
	// (publishTerminalRetry sets it on the give-up too).
	if n := endsOf(t, d.Metrics(), "tse", "read", lib.SubmitKindTop, EndFailedLease); n != 1 {
		t.Errorf("failed_lease ends = %v, want 1", n)
	}
	for _, subject := range []string{lib.TaskSupervisorSubject("tse", "task-held"), lib.ProfileSupervisorSubject("tse", "task-held")} {
		if n := b.storedOn(subject); n != 0 {
			t.Errorf("%d messages on %s, want none", n, subject)
		}
	}
	if len(b.tombstones()) != 1 {
		t.Errorf("tombstones %v, want the settled task's", b.tombstones())
	}
}

// refusedErr is a terminal publish the server refused for its permissions,
// as publishTerminal wraps one.
func refusedErr() error {
	return fmt.Errorf("%w: %w", errSupervisorPublishRefused, context.DeadlineExceeded)
}

// Only a latched install gives up: an unlatched one (the five-token form)
// keeps retrying a refused terminal for as long as it takes, as it did before
// the six-token form. Only a permission refusal counts: a timeout with no
// refusal heard is retried, latched or not.
func TestOnlyALatchedInstallGivesUpOnARefusedTerminal(t *testing.T) {
	t.Parallel()
	now := time.Now()
	for _, tc := range []struct {
		name string
		form string
		err  error
		want []bool // one decision per attempt, an hour apart
	}{
		{"unlatched", "", refusedErr(), []bool{false, false, false}},
		{"latched", lib.ProfileSupervisorFormProfile, refusedErr(), []bool{false, true}},
		{"latched, a timeout with no refusal", lib.ProfileSupervisorFormProfile, context.DeadlineExceeded, []bool{false, false, false}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := testDispatchConfig(6, testProfile("tse", 2))
			cfg.ProfileSupervisorForm = tc.form
			clock := now
			d := &Dispatcher{cfg: testConfig(), src: NewStaticSource(cfg), log: quietLog(), now: func() time.Time { return clock }}
			var r terminalRefusal
			for i, want := range tc.want {
				if got := d.terminalGivenUp(d.log, &r, tc.err, lib.StateFailed, ReasonNoWorker); got != want {
					t.Fatalf("attempt %d: gave up = %v, want %v", i, got, want)
				}
				clock = clock.Add(time.Hour)
			}
			wantGiveUps := int64(0)
			if tc.want[len(tc.want)-1] {
				wantGiveUps = 1
			}
			if n := d.supervisorGiveUps.Load(); n != wantGiveUps {
				t.Errorf("supervisorGiveUps = %d, want %d", n, wantGiveUps)
			}
		})
	}
}

// terminalIDs is the envelope ids of the messages stored on a
// supervisor subject, oldest first.
func (b *bus) terminalIDs(subject string) []string {
	b.t.Helper()
	cons, err := b.js.OrderedConsumer(b.ctx, "TASKS", jetstream.OrderedConsumerConfig{FilterSubjects: []string{subject}})
	if err != nil {
		b.t.Fatal(err)
	}
	var ids []string
	for range b.storedOn(subject) {
		m, err := cons.Next(jetstream.FetchMaxWait(5 * time.Second))
		if err != nil {
			b.t.Fatal(err)
		}
		ids = append(ids, m.Headers().Get(jetstream.MsgIDHeader))
	}
	return ids
}

// The TASKS duplicate window is keyed on the envelope id alone, whatever the
// subject. A message stored first under the old fixed id, on the five-token
// subject that readers past the cutoff don't take as a profile task's
// terminal, no longer swallows the real one: the six-token terminal goes out
// under a random id no other writer can predict, with no read-back (TASKS
// here has no direct gets) (#6883). No terminal id is derived from the hold
// key any more, on either form; the test keeps the old id so that one
// coming back fails here.
func TestAPlantedTerminalIDDoesNotSwallowTheSixTokenTerminal(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	ti := oneProfile("tse", 2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.ProfileSupervisorForm = lib.ProfileSupervisorFormProfile })
	d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	hk := holdKey{"tse", "read", lib.SubmitKindTop, "task-planted"}
	sub := submissionEnv(t, "tse", "task-planted", "", map[string]string{})
	plant := nats.NewMsg(lib.TaskSupervisorSubject("tse", "task-planted"))
	plant.Header.Set(jetstream.MsgIDHeader, derivedTerminalID(hk))
	plant.Data = []byte(`{}`)
	if _, err := b.js.PublishMsg(b.ctx, plant); err != nil {
		t.Fatal(err)
	}
	var r terminalRefusal
	if err := d.publishTerminal(b.ctx, &r, hk, sub, lib.StateRejected, ReasonVerifierRefused, ""); err != nil {
		t.Fatalf("the terminal after a planted id: %v", err)
	}
	six := lib.ProfileSupervisorSubject("tse", "task-planted")
	ids := b.terminalIDs(six)
	if len(ids) != 1 || ids[0] != r.id || ids[0] == derivedTerminalID(hk) || !strings.HasPrefix(ids[0], terminalEnvelopePrefix) {
		t.Fatalf("terminals on %s under %q, want the real one under the loop's random id %q", six, ids, r.id)
	}
}

// The six-token terminal's id is kept while sends succeed: a repeat after a
// send that landed is the stream's duplicate and stores nothing more, while
// a second loop (a dispatcher that restarted between the
// publish and the settle) stores a second identical final status under its
// own id, which readers fold past. That is the cost the random id carries.
func TestTheSixTokenTerminalIDIsOnePerRetryLoop(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	ti := oneProfile("tse", 2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.ProfileSupervisorForm = lib.ProfileSupervisorFormProfile })
	d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	hk := holdKey{"tse", "read", lib.SubmitKindTop, "task-repeat"}
	sub := submissionEnv(t, "tse", "task-repeat", "", map[string]string{})
	six := lib.ProfileSupervisorSubject("tse", "task-repeat")
	var r terminalRefusal
	for range 2 {
		if err := d.publishTerminal(b.ctx, &r, hk, sub, lib.StateRejected, ReasonVerifierRefused, ""); err != nil {
			t.Fatal(err)
		}
	}
	if n := b.storedOn(six); n != 1 {
		t.Fatalf("%d terminals after a repeat in one loop, want 1", n)
	}
	if err := d.publishTerminal(b.ctx, nil, hk, sub, lib.StateRejected, ReasonVerifierRefused, ""); err != nil {
		t.Fatal(err)
	}
	ids := b.terminalIDs(six)
	if len(ids) != 2 || ids[0] == ids[1] {
		t.Fatalf("terminals after a second loop under %q, want two under their own ids", ids)
	}
}

// The five-token terminal draws its id as the six-token one does (#6883):
// 128 random bits behind the prefix, kept while sends succeed, so a repeat
// in one retry loop is the stream's duplicate, while a second loop (a
// dispatcher that restarted between the publish and the settle) stores a
// second identical final status under its own id, which readers fold past.
func TestTheFiveTokenTerminalIDIsOnePerRetryLoop(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	ti := oneProfile("tse", 2, "tse-0")
	d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	hk := holdKey{"tse", "read", lib.SubmitKindTop, "task-five"}
	sub := submissionEnv(t, "tse", "task-five", "", map[string]string{})
	five := lib.TaskSupervisorSubject("tse", "task-five")
	var r terminalRefusal
	for range 2 {
		if err := d.publishTerminal(b.ctx, &r, hk, sub, lib.StateRejected, ReasonVerifierRefused, ""); err != nil {
			t.Fatal(err)
		}
	}
	if n := b.storedOn(five); n != 1 {
		t.Fatalf("%d five-token terminals after a repeat in one loop, want 1", n)
	}
	if err := d.publishTerminal(b.ctx, nil, hk, sub, lib.StateRejected, ReasonVerifierRefused, ""); err != nil {
		t.Fatal(err)
	}
	ids := b.terminalIDs(five)
	if len(ids) != 2 || ids[0] == ids[1] || ids[0] != r.id {
		t.Fatalf("five-token terminals after a second loop under %q, want two under their own ids, the first %q", ids, r.id)
	}
	for _, id := range ids {
		if !terminalIDForm.MatchString(id) {
			t.Errorf("five-token terminal id %q, want the prefix and 32 lowercase hex characters", id)
		}
	}
}

// derivedTerminalID is the id a terminal carried when it was derived from
// its hold key, before #6883 and this change drew it at random.
func derivedTerminalID(hk holdKey) string {
	return terminalEnvelopePrefix + hk.profile + "." + hk.tier + "." + hk.kind + "." + hk.taskID
}

// terminalIDForm is a dispatcher terminal's envelope id on either form.
var terminalIDForm = regexp.MustCompile(`^` + regexp.QuoteMeta(terminalEnvelopePrefix) + `[0-9a-f]{32}$`)

// An outage is never a refusal (#5301): a NATS or TASKS outage, a partition,
// a full stream or a leader loss fails every attempt for as long as it lasts,
// and none of that counts toward the bound. Twenty minutes of such failures,
// on the fake clock, past a 15-minute bound, never give up; and an outage
// between two runs of refusals starts the bound again.
func TestAnOutageNeverCountsTowardTheGiveUp(t *testing.T) {
	t.Parallel()
	outages := []error{
		nats.ErrDisconnected,
		nats.ErrConnectionClosed,
		nats.ErrNoResponders,
		jetstream.ErrNoStreamResponse,
		context.DeadlineExceeded,
		&jetstream.APIError{Code: 503, ErrorCode: jetstream.JSErrCodeJetStreamNotEnabled, Description: "JetStream system temporarily unavailable"},
		&jetstream.APIError{Code: 503, Description: "maximum messages exceeded"},
	}
	cfg := testDispatchConfig(6, testProfile("tse", 2))
	cfg.ProfileSupervisorForm = lib.ProfileSupervisorFormProfile
	clock := time.Now()
	d := &Dispatcher{cfg: testConfig(), src: NewStaticSource(cfg), log: quietLog(), now: func() time.Time { return clock }}
	if d.cfg.DroppedTerminalGiveUp != 15*time.Minute {
		t.Fatalf("the bound is %v, want the default 15m", d.cfg.DroppedTerminalGiveUp)
	}
	var r terminalRefusal
	for i := range 40 { // 20 minutes, an attempt each 30s
		err := outages[i%len(outages)]
		if d.terminalGivenUp(d.log, &r, err, lib.StateFailed, ReasonNoWorker) {
			t.Fatalf("gave up %v into an outage (%v)", time.Duration(i)*30*time.Second, err)
		}
		clock = clock.Add(30 * time.Second)
	}
	// Refusals for 10 minutes, an outage, then refusals again: the bound
	// counts from the second run, not the first.
	attempt := func(err error) bool {
		got := d.terminalGivenUp(d.log, &r, err, lib.StateFailed, ReasonNoWorker)
		clock = clock.Add(30 * time.Second)
		return got
	}
	for range 20 {
		if attempt(refusedErr()) {
			t.Fatal("gave up inside the bound")
		}
	}
	if attempt(nats.ErrNoResponders) {
		t.Fatal("gave up on an outage")
	}
	for range 30 { // the first refusal since the outage, and 14.5 minutes more
		if attempt(refusedErr()) {
			t.Fatal("an outage between refusals did not restart the bound")
		}
	}
	if !attempt(refusedErr()) {
		t.Error("15 minutes of refusals since the outage did not give up")
	}
	if n := d.supervisorGiveUps.Load(); n != 1 {
		t.Errorf("supervisorGiveUps = %d, want 1", n)
	}
}

// The server's refusal of a publish reaches nats.go as an async error naming
// the subject; that, and nothing else, is a refusal of the subject.
func TestOnlyAPublishPermissionViolationNamesARefusedSubject(t *testing.T) {
	t.Parallel()
	six := lib.ProfileSupervisorSubject("tse", "task-1")
	for _, tc := range []struct {
		err  error
		want string
	}{
		{fmt.Errorf("%w: %s", nats.ErrPermissionViolation, `Permissions Violation for Publish to "`+six+`"`), six},
		{fmt.Errorf("%w: %s", nats.ErrPermissionViolation, `Permissions Violation for Publish with Reply of "_INBOX.x"`), ""},
		{fmt.Errorf("%w: %s", nats.ErrPermissionViolation, `Permissions Violation for Subscription to "`+six+`"`), ""},
		{errors.New(`Permissions Violation for Publish to "` + six + `"`), ""},
		{nats.ErrNoResponders, ""},
	} {
		got, ok := refusedPublishSubject(tc.err)
		if got != tc.want || ok != (tc.want != "") {
			t.Errorf("refusedPublishSubject(%v) = %q, %v; want %q", tc.err, got, ok, tc.want)
		}
	}
}

// A TASKS outage longer than the bound, on a latched install, gives up
// nothing: the stream is gone (every publish answered with no responders, no
// permission refused) for several times DroppedTerminalGiveUp, and once it is
// back the refusal's terminal lands on the six-token subject and the
// submission settles, with no give-up counted.
func TestATasksOutageLongerThanTheBoundLandsTheTerminalAfterIt(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	tasks, err := b.js.Stream(b.ctx, "TASKS")
	if err != nil {
		t.Fatal(err)
	}
	tasksCfg := tasks.CachedInfo().Config
	ti := oneProfile("tse", 2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.ProfileSupervisorForm = lib.ProfileSupervisorFormProfile })
	cfg := testConfig()
	cfg.DroppedTerminalGiveUp = time.Second
	six := lib.ProfileSupervisorSubject("tse", "task-outage")
	tried := make(chan *nats.Msg, 64)
	watch, err := b.admin.ChanSubscribe(six, tried)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = watch.Unsubscribe() })
	d, _ := b.runDispatcher(cfg, ti, &fakeVerifier{})
	if err := b.js.DeleteStream(b.ctx, "TASKS"); err != nil {
		t.Fatal(err)
	}
	// No capability key: refused at admission, its terminal published into
	// the outage.
	b.submitWith("tse", "read", lib.SubmitKindTop, "task-outage", "", map[string]string{})
	select {
	case <-tried:
	case <-time.After(15 * time.Second):
		t.Fatal("the refusal's terminal was never tried")
	}
	// The watch answers as a responder (the first attempt times out with no
	// refusal); without it each attempt meets no responders at once.
	if err := watch.Unsubscribe(); err != nil {
		t.Fatal(err)
	}
	time.Sleep(kvOpTimeout + 4*cfg.DroppedTerminalGiveUp)
	if n := d.Health().SupervisorGiveUps; n != 0 {
		t.Fatalf("gave up %d terminals during an outage", n)
	}
	if _, err := b.js.CreateOrUpdateStream(b.ctx, tasksCfg); err != nil {
		t.Fatal(err)
	}
	durable := lib.ProfileDurableName("tse", "read", lib.SubmitKindTop)
	waitFor(t, 30*time.Second, "the terminal landed after the outage and the submission settled", func() bool {
		ack, num := b.pending(durable)
		return b.storedOn(six) == 1 && ack == 0 && num == 0
	})
	if n := d.Health().SupervisorGiveUps; n != 0 {
		t.Errorf("supervisorGiveUps = %d, want 0", n)
	}
}

// On a latched install, a profile that has left the install config keeps its
// own give-up: the dropped-profile log line, not terminalGivenUp's
// terminal-unpublished, even though its six-token terminal is refused too.
func TestADroppedProfileKeepsItsOwnGiveUpOnALatchedInstall(t *testing.T) {
	t.Parallel()
	b := newBusWith(t, noSixTokenUser(), "tse-0")
	var g grantSwitch
	g.set("disp-nosix")
	cfg := testConfig()
	cfg.DroppedTerminalGiveUp = time.Second
	dropped := oneProfile("tse", 2, "tse-0") // tse2 is not in the config
	dropped.update(func(c *lib.DispatchConfig) { c.ProfileSupervisorForm = lib.ProfileSupervisorFormProfile })
	logs := &lockedBuffer{}
	log := slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelError}))
	d, err := New(cfg, b.connectAs(&g), dropped.src, dropped.pool, &fakeVerifier{}, log)
	if err != nil {
		t.Fatal(err)
	}
	h := &holding{profile: "tse2", tier: "read", kind: lib.SubmitKindTop, taskID: "task-1"}
	del := &envDelivery{env: submissionEnv(t, "tse2", "task-1", "", map[string]string{})}
	ctx, cancel := context.WithTimeout(b.ctx, 60*time.Second)
	defer cancel()
	if !d.publishTerminalRetry(ctx, log, del, h, lib.StateFailed, ReasonLeaseExpired, "") {
		t.Fatal("a dropped profile's refused terminal was not given up on")
	}
	if n := d.Health().SupervisorGiveUps; n != 0 {
		t.Errorf("supervisorGiveUps = %d, want 0: the dropped profile was labelled %s", n, ReasonTerminalUnpublished)
	}
	out := logs.String()
	if !strings.Contains(out, "profile left the install config") || strings.Contains(out, ReasonTerminalUnpublished) {
		t.Errorf("the give-up's log is not the dropped profile's own:\n%s", out)
	}
}

// lockedBuffer is a log sink safe for the dispatcher's goroutines.
type lockedBuffer struct {
	mu sync.Mutex
	b  bytes.Buffer
}

func (l *lockedBuffer) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.Write(p)
}

func (l *lockedBuffer) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.String()
}

// The six-token subject carries no tier or kind, so two tasks sharing a task
// id under one profile (another tier, or the other kind) share it. Each
// terminal is its own message under its own random id: one tier's never
// stands in for the other's.
func TestAnotherTiersTerminalIsItsOwnMessage(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read", "write")
	ti := oneProfile("tse", 2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.ProfileSupervisorForm = lib.ProfileSupervisorFormProfile })
	d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	sub := submissionEnv(t, "tse", "task-shared", "", map[string]string{})
	for _, tier := range []string{"read", "write"} {
		if err := d.publishTerminal(b.ctx, nil, holdKey{"tse", tier, lib.SubmitKindTop, "task-shared"}, sub, lib.StateRejected, ReasonVerifierRefused, ""); err != nil {
			t.Fatal(err)
		}
	}
	if ids := b.terminalIDs(lib.ProfileSupervisorSubject("tse", "task-shared")); len(ids) != 2 || ids[0] == ids[1] {
		t.Fatalf("terminals under %q, want each tier's own", ids)
	}
}

// A six-token publish that fails is an ordinary retry, not a give-up, and the
// retry goes out under a new id: the failed send may have reached the
// subject's subscribers unstored, so its id is never reused. A failed send
// that was never stored leaves one terminal; one stored with its ack lost
// leaves a second identical one, which readers fold past. Neither gives up or
// logs at Error.
func TestAFailedPublishRetriesUnderANewID(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name   string
		stored bool // the failed publish was stored, its ack lost
		want   uint64
	}{{"not stored", false, 1}, {"ack lost", true, 2}} {
		t.Run(tc.name, func(t *testing.T) {
			b := newBus(t, "tse-0")
			b.ensure("tse", 2, 0, "read")
			ti := oneProfile("tse", 2, "tse-0")
			ti.update(func(c *lib.DispatchConfig) { c.ProfileSupervisorForm = lib.ProfileSupervisorFormProfile })
			logs := &lockedBuffer{}
			log := slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelError}))
			d, err := New(testConfig(), b.connect("dispatcher"), ti.src, ti.pool, &fakeVerifier{}, log)
			if err != nil {
				t.Fatal(err)
			}
			h := &holding{profile: "tse", tier: "read", kind: lib.SubmitKindTop, taskID: "task-flaky"}
			var mu sync.Mutex
			var ids []string
			d.publishAck = func(ctx context.Context, c *lib.Client, subject string, env *lib.Envelope) (uint64, bool, error) {
				mu.Lock()
				ids = append(ids, env.EnvelopeID)
				first := len(ids) == 1
				mu.Unlock()
				if first {
					if tc.stored {
						if _, _, err := c.PublishAck(ctx, subject, env); err != nil {
							return 0, false, err
						}
					}
					return 0, false, nats.ErrTimeout
				}
				return c.PublishAck(ctx, subject, env)
			}
			del := &envDelivery{env: submissionEnv(t, "tse", "task-flaky", "", map[string]string{})}
			ctx, cancel := context.WithTimeout(b.ctx, 30*time.Second)
			defer cancel()
			if !d.publishTerminalRetry(ctx, log, del, h, lib.StateFailed, ReasonLeaseExpired, "") {
				t.Fatal("the terminal never landed")
			}
			if n := b.storedOn(lib.ProfileSupervisorSubject("tse", "task-flaky")); n != tc.want {
				t.Errorf("%d terminals on the six-token subject, want %d", n, tc.want)
			}
			if n := d.Health().SupervisorGiveUps; n != 0 {
				t.Errorf("supervisorGiveUps = %d, want 0", n)
			}
			if out := logs.String(); out != "" {
				t.Errorf("Error logs on a failed publish:\n%s", out)
			}
			mu.Lock()
			defer mu.Unlock()
			if len(ids) != 2 || ids[0] == ids[1] {
				t.Errorf("publish ids %v, want a new id on the retry", ids)
			}
		})
	}
}

// A send that reached the subject's subscribers but wasn't stored shows its
// id to anyone listening, who could store a message under it on another
// subject before the retry. The retry's new id isn't that one, so the real
// terminal still lands.
func TestAnIDSeenOnAnUnstoredSendDoesNotSwallowTheRetry(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	b.ensure("tse", 2, 0, "read")
	ti := oneProfile("tse", 2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.ProfileSupervisorForm = lib.ProfileSupervisorFormProfile })
	d, _ := b.runDispatcher(testConfig(), ti, &fakeVerifier{})
	h := &holding{profile: "tse", tier: "read", kind: lib.SubmitKindTop, taskID: "task-seen"}
	calls := 0
	d.publishAck = func(ctx context.Context, c *lib.Client, subject string, env *lib.Envelope) (uint64, bool, error) {
		calls++
		if calls == 1 {
			// The send went out unstored; a listener plants its id.
			plant := nats.NewMsg(lib.TaskSupervisorSubject("tse", "task-seen"))
			plant.Header.Set(jetstream.MsgIDHeader, env.EnvelopeID)
			plant.Data = []byte(`{}`)
			if _, err := b.js.PublishMsg(ctx, plant); err != nil {
				t.Error(err)
			}
			return 0, false, nats.ErrTimeout
		}
		return c.PublishAck(ctx, subject, env)
	}
	del := &envDelivery{env: submissionEnv(t, "tse", "task-seen", "", map[string]string{})}
	ctx, cancel := context.WithTimeout(b.ctx, 30*time.Second)
	defer cancel()
	if !d.publishTerminalRetry(ctx, quietLog(), del, h, lib.StateFailed, ReasonLeaseExpired, "") {
		t.Fatal("the terminal never landed")
	}
	if n := b.storedOn(lib.ProfileSupervisorSubject("tse", "task-seen")); n != 1 {
		t.Fatalf("%d terminals on the six-token subject, want the real one", n)
	}
}

// A give-up is an install fault with no other carrier (#6884): it logs one
// Error line starting with the fixed ALERT prefix a log-based alert matches,
// naming the profile, tier and task and the terminal-unpublished settle. The
// prefix is pinned literally: the docs' log filter quotes it.
func TestAGiveUpLogsTheAlertLineANamedFilterMatches(t *testing.T) {
	t.Parallel()
	var buf lockedBuffer
	base := slog.New(slog.NewJSONHandler(&buf, &slog.HandlerOptions{Level: slog.LevelInfo}))
	cfg := testDispatchConfig(6, testProfile("tse", 2))
	cfg.ProfileSupervisorForm = lib.ProfileSupervisorFormProfile
	clock := time.Now()
	d := &Dispatcher{cfg: testConfig(), src: NewStaticSource(cfg), log: base, now: func() time.Time { return clock }}
	log := base.With("profile", "tse", "tier", "read", "kind", lib.SubmitKindTop, "task", "task-alert")
	var r terminalRefusal
	for range 2 {
		d.terminalGivenUp(log, &r, refusedErr(), lib.StateFailed, ReasonLeaseExpired)
		clock = clock.Add(time.Hour)
	}
	var alerts []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(buf.String()), "\n") {
		var rec map[string]any
		if json.Unmarshal([]byte(line), &rec) != nil {
			continue
		}
		if msg, _ := rec["msg"].(string); strings.HasPrefix(msg, "ALERT dispatcher_terminal_unpublished") {
			alerts = append(alerts, rec)
		}
	}
	if len(alerts) != 1 {
		t.Fatalf("%d alert lines, want one for the give-up:\n%s", len(alerts), buf.String())
	}
	a := alerts[0]
	if a["level"] != "ERROR" || a["profile"] != "tse" || a["tier"] != "read" || a["task"] != "task-alert" || a["settle"] != ReasonTerminalUnpublished {
		t.Errorf("alert line = %v, want an Error naming the profile, tier, task and the terminal-unpublished settle", a)
	}
}
