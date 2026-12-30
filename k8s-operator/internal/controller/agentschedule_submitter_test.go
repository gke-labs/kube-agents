package controller

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// triggerSubmitFixturePath is where the operator's submission bytes go for
// a2a/lib's contract test (TestTheOperatorsTriggerSubmissionIsALibTriggerSubmit).
const triggerSubmitFixturePath = "../../../a2a/lib/testdata/rendered-trigger-submit.json"

// triggerSubmitScriptFixturePath is the same for a built-in schedule's
// script run.
const triggerSubmitScriptFixturePath = "../../../a2a/lib/testdata/rendered-trigger-submit-script.json"

// triggerSubmitUserFixturePath is the same for a user schedule's run
// (#5624), which names its creator.
const triggerSubmitUserFixturePath = "../../../a2a/lib/testdata/rendered-trigger-submit-user.json"

// triggerSubmitMigratedFixturePath is the same for a migrated schedule's run
// (#9880): its origin must be the one a2a/lib reads as migrated
// (lib.TriggerOriginMigrated), which a2a/lib's
// TestTheOperatorsMigratedSubmissionCarriesTheLibsOrigin checks.
const triggerSubmitMigratedFixturePath = "../../../a2a/lib/testdata/rendered-trigger-submit-migrated.json"

// migratedSubmission is a migrated schedule's run: the migrated origin, the
// operator's trigger name, and no creator.
func migratedSubmission() ScheduleSubmission {
	sched := submitterSchedule()
	sched.Name = "ops-nightly-report"
	sched.Labels = map[string]string{MigratedFromLabel: MigratedFromHermesCron}
	sched.Annotations = map[string]string{MigratedJobIDAnnotation: "a1b2c3d4e5f6"}
	return ScheduleSubmission{
		IdempotencyKey: "schedule/kubeagents-system/ops-nightly-report/1763100000",
		TriggerName:    "schedule/ops-nightly-report",
		Origin:         scheduleTriggerOriginMigrated,
		SlotTime:       time.Unix(1763100000, 0),
		Schedule:       sched,
	}
}

// TestTheMigratedTriggerSubmitFixtureIsWhatTheOperatorSends writes the bytes
// the operator sends for a migrated schedule's run, for a2a/lib to decode
// strictly and read the migrated origin from.
func TestTheMigratedTriggerSubmitFixtureIsWhatTheOperatorSends(t *testing.T) {
	body, err := json.MarshalIndent(triggerSubmitFor(migratedSubmission()), "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	checkFixture(t, triggerSubmitMigratedFixturePath, string(body)+"\n")
}

// userSubmission is a user schedule's run: no builtin origin, the operator's
// trigger name, and a creator in the gateway's form.
func userSubmission() ScheduleSubmission {
	sched := submitterSchedule()
	sched.Name = "morning-check"
	sched.Annotations = map[string]string{
		agentv1alpha1.AgentScheduleCreatedByBackendAnnotation: "gchat",
		agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation: "hmac:0123456789abcdef0123456789abcdef",
	}
	return ScheduleSubmission{
		IdempotencyKey: "schedule/kubeagents-system/morning-check/1763100000",
		TriggerName:    "schedule/morning-check",
		Origin:         agentv1alpha1.AgentScheduleOriginUser,
		SlotTime:       time.Unix(1763100000, 0),
		Schedule:       sched,
	}
}

// The AgentSchedule each submission fixture was rendered from, as the API
// server serves it to the gateway's watch, for the gateway's schedule check
// to hold the submission to (a2a/gateway TestTheOperatorsSubmissionsPassTheScheduleCheck).
// A built-in carries the origin label and the PlatformAgent as controller,
// as the PlatformAgent reconciler renders it.
const (
	triggerScheduleFixturePath       = "../../../a2a/lib/testdata/rendered-trigger-schedule.json"
	triggerScheduleScriptFixturePath = "../../../a2a/lib/testdata/rendered-trigger-schedule-script.json"
	triggerScheduleUserFixturePath   = "../../../a2a/lib/testdata/rendered-trigger-schedule-user.json"
)

func TestTheTriggerScheduleFixturesAreTheSubmissionsSchedules(t *testing.T) {
	builtin := func(sched *agentv1alpha1.AgentSchedule) *agentv1alpha1.AgentSchedule {
		sched.Labels = map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginBuiltin}
		sched.OwnerReferences = []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent",
			Name: "platform-agent", UID: "00000000-0000-0000-0000-000000000001", Controller: ptr.To(true)}}
		return sched
	}
	user := userSubmission().Schedule
	user.Labels = map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginUser}
	// A user schedule the operator submits is one it accepted at its current
	// generation (accept writes the condition's observedGeneration from the
	// schedule's), which the gateway's check reads (#11140).
	user.Generation = 2
	meta.SetStatusCondition(&user.Status.Conditions, metav1.Condition{
		Type: agentv1alpha1.AgentScheduleConditionAccepted, Status: metav1.ConditionTrue, Reason: agentScheduleReasonValid,
		ObservedGeneration: user.Generation, LastTransitionTime: metav1.Unix(1763000000, 0),
	})
	for path, sched := range map[string]*agentv1alpha1.AgentSchedule{
		triggerScheduleFixturePath:       builtin(submitterSubmission().Schedule),
		triggerScheduleScriptFixturePath: builtin(scriptSubmission().Schedule),
		triggerScheduleUserFixturePath:   user,
	} {
		sched.TypeMeta = metav1.TypeMeta{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "AgentSchedule"}
		body, err := json.MarshalIndent(sched, "", "  ")
		if err != nil {
			t.Fatal(err)
		}
		checkFixture(t, path, string(body)+"\n")
	}
}

// TestTheUserTriggerSubmitFixtureIsWhatTheOperatorSends writes the bytes the
// operator sends for a user schedule's run, for a2a/lib to decode strictly
// and validate as a user schedule's submission.
func TestTheUserTriggerSubmitFixtureIsWhatTheOperatorSends(t *testing.T) {
	body, err := json.MarshalIndent(triggerSubmitFor(userSubmission()), "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	checkFixture(t, triggerSubmitUserFixturePath, string(body)+"\n")
}

// A user schedule's submission names its creator from the annotations, and a
// built-in one's names none; nor does a user schedule with no creator in the
// gateway's form, which the reconciler never submits.
func TestOnlyAUserSchedulesSubmissionNamesItsCreator(t *testing.T) {
	w := triggerSubmitFor(userSubmission())
	if w.Creator == nil || *w.Creator != (triggerCreatorWire{Backend: "gchat", Subject: "hmac:0123456789abcdef0123456789abcdef"}) {
		t.Fatalf("a user schedule's creator = %+v", w.Creator)
	}
	if w.Trigger.Origin != agentv1alpha1.AgentScheduleOriginUser || w.Trigger.Stream != "" {
		t.Errorf("a user schedule's trigger = %+v", w.Trigger)
	}
	builtin := userSubmission()
	builtin.Origin = agentv1alpha1.AgentScheduleOriginBuiltin
	if got := triggerSubmitFor(builtin).Creator; got != nil {
		t.Errorf("a built-in schedule's submission names creator %+v", got)
	}
	bad := userSubmission()
	bad.Schedule.Annotations[agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation] = "U012ABC"
	if got := triggerSubmitFor(bad).Creator; got != nil {
		t.Errorf("a malformed creator was sent: %+v", got)
	}
}

// scriptSubmission is submitterSubmission's schedule turned into a script
// run: a script in place of its prompt, and no skills or maxTurns, which
// shape a model run (the CRD refuses them beside a script).
func scriptSubmission() ScheduleSubmission {
	sub := submitterSubmission()
	sub.Schedule.Spec.Prompt = ""
	sub.Schedule.Spec.Script = "compliance-audit"
	sub.Schedule.Spec.Skills = nil
	sub.Schedule.Spec.MaxTurns = nil
	return sub
}

func submitterSchedule() *agentv1alpha1.AgentSchedule {
	return &agentv1alpha1.AgentSchedule{
		ObjectMeta: metav1.ObjectMeta{Namespace: "kubeagents-system", Name: "compliance-audit"},
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:              "20 6 * * *",
			ProfileRef:            agentv1alpha1.AgentScheduleProfileRef{Name: "fleet-audit"},
			Prompt:                "Run the compliance audit.",
			Skills:                []string{"fleet-audit"},
			Parameters:            map[string]string{"schedule_mode": "scheduled"},
			ActiveDeadlineSeconds: ptr.To[int64](3600),
			MaxTurns:              ptr.To[int32](250),
			Delivery:              agentv1alpha1.AgentScheduleDelivery{SilentWhenClean: true},
		},
	}
}

func submitterSubmission() ScheduleSubmission {
	return ScheduleSubmission{
		IdempotencyKey: "schedule/kubeagents-system/compliance-audit/1763100000",
		TriggerName:    "schedule/compliance-audit",
		Origin:         agentv1alpha1.AgentScheduleOriginBuiltin,
		SlotTime:       time.Unix(1763100000, 0),
		Schedule:       submitterSchedule(),
	}
}

// TestTheTriggerSubmitFixtureIsWhatTheOperatorSends writes the bytes the
// operator sends for a built-in schedule's run, for a2a/lib to decode
// strictly into lib.TriggerSubmit and validate.
func TestTheTriggerSubmitFixtureIsWhatTheOperatorSends(t *testing.T) {
	body, err := json.MarshalIndent(triggerSubmitFor(submitterSubmission()), "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	checkFixture(t, triggerSubmitFixturePath, string(body)+"\n")
}

// TestTheScriptTriggerSubmitFixtureIsWhatTheOperatorSends is the fixture
// for a built-in schedule's script run, which a2a/lib decodes and validates
// as it does the prompt run's.
func TestTheScriptTriggerSubmitFixtureIsWhatTheOperatorSends(t *testing.T) {
	body, err := json.MarshalIndent(triggerSubmitFor(scriptSubmission()), "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	checkFixture(t, triggerSubmitScriptFixturePath, string(body)+"\n")
}

// A built-in schedule's script rides on its trigger, beside its stream, with
// a task text the gateway requires and no model reads. A user schedule's
// submission never carries one, even if one reached it.
func TestAScriptRunsSubmissionCarriesItsScriptOnTheTrigger(t *testing.T) {
	w := triggerSubmitFor(scriptSubmission())
	if w.Trigger != (triggerClaimWire{Name: "schedule/compliance-audit", Origin: "builtin", Stream: "compliance-audit", Script: "compliance-audit"}) {
		t.Errorf("trigger = %+v, want the script beside the stream", w.Trigger)
	}
	if w.Prompt != "Scheduled script run: compliance-audit (no model turn)." {
		t.Errorf("task text = %q", w.Prompt)
	}
	// A schedule stored without the CRD's rule may still carry skills and
	// maxTurns beside its script: they stay off the wire.
	stray := scriptSubmission()
	stray.Schedule.Spec.Skills = []string{"fleet-audit"}
	stray.Schedule.Spec.MaxTurns = ptr.To[int32](250)
	body, err := json.Marshal(triggerSubmitFor(stray))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(body), `"skills"`) || strings.Contains(string(body), `"maxTurns"`) {
		t.Errorf("a script run's submission carries skills or maxTurns: %s", body)
	}
	user := scriptSubmission()
	user.Origin = agentv1alpha1.AgentScheduleOriginUser
	if got := triggerSubmitFor(user); got.Trigger.Script != "" || got.Prompt != "" {
		t.Errorf("a user schedule's submission carries script %q and task text %q", got.Trigger.Script, got.Prompt)
	}
}

// With no script, the submission is what it was before spec.script existed,
// byte for byte: the script field is omitted, not sent empty.
func TestAPromptRunsSubmissionHasNoScriptField(t *testing.T) {
	body, err := json.Marshal(triggerSubmitFor(submitterSubmission()))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(body), `"script"`) {
		t.Errorf("a prompt run's submission names a script field: %s", body)
	}
}

func TestAScheduleRunsSubmissionCarriesItsTriggerAndDefaults(t *testing.T) {
	w := triggerSubmitFor(submitterSubmission())
	if w.Trigger != (triggerClaimWire{Name: "schedule/compliance-audit", Origin: "builtin", Stream: "compliance-audit"}) {
		t.Errorf("trigger = %+v", w.Trigger)
	}
	if w.Delivery != (scheduleDeliveryWire{Mode: "chat", SilentWhenClean: true, JobKey: "compliance-audit"}) {
		t.Errorf("delivery = %+v, want chat and the name as the job key", w.Delivery)
	}
	if w.ActiveDeadlineSeconds != 3600 || w.MaxTurns != 250 || w.Profile != "fleet-audit" {
		t.Errorf("bounds or profile = %+v", w)
	}
	user := submitterSubmission()
	user.Origin = agentv1alpha1.AgentScheduleOriginUser
	if got := triggerSubmitFor(user).Trigger.Stream; got != "" {
		t.Errorf("a user schedule's submission binds stream %q", got)
	}
}

// submitterNoAnswer, returned by a submitterRig's answer, has the stub
// gateway take the request and send nothing back.
type submitterNoAnswer struct{}

// submitterRig is the operator's submitter on an embedded server, its
// connection seeded so no bus TLS is needed, and a stub gateway answering
// on the trigger subjects with answer.
// submitterReplies is the reply subjects the rig's gateway saw. The gateway's
// handler appends on its connection's goroutine and the test reads on its own,
// so both hold the lock.
type submitterReplies struct {
	mu       sync.Mutex
	subjects []string
}

func (r *submitterReplies) add(subject string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.subjects = append(r.subjects, subject)
}

func (r *submitterReplies) list() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return slices.Clone(r.subjects)
}

func submitterRig(t *testing.T, answer func(subject string, data []byte) any) (*natsScheduleSubmitter, *submitterReplies) {
	t.Helper()
	s, err := natsserver.NewServer(&natsserver.Options{Port: -1})
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(s.Shutdown)
	operator, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(operator.Close)
	gateway, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(gateway.Close)
	replies := &submitterReplies{}
	for _, subject := range []string{triggerSubmitSubject, triggerStatusSubject} {
		if _, err := gateway.Subscribe(subject, func(m *nats.Msg) {
			replies.add(m.Reply)
			a := answer(m.Subject, m.Data)
			if _, ok := a.(submitterNoAnswer); ok {
				return
			}
			data, _ := json.Marshal(a)
			_ = m.Respond(data)
		}); err != nil {
			t.Fatal(err)
		}
	}
	if err := gateway.Flush(); err != nil {
		t.Fatal(err)
	}
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Namespace: "kubeagents-system", Name: "platform-agent"}}
	reader := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent).Build()
	bus := newNATSCardPublisher(reader)
	bus.conns["kubeagents-system/platform-agent"] = operator
	sub := newNATSScheduleSubmitter(bus, reader)
	sub.now = func() time.Time { return time.Unix(1763100500, 0) }
	return sub, replies
}

func TestTheSubmitterMapsTheGatewaysAnswers(t *testing.T) {
	for _, tc := range []struct {
		name   string
		answer triggerSubmitReplyWire
		want   error
		task   string
	}{
		{"a task", triggerSubmitReplyWire{TaskID: "task-1"}, nil, "task-1"},
		{"rate limited", triggerSubmitReplyWire{Refused: &triggerRefusalWire{Reason: "rate_limited"}}, ErrScheduleRateLimited, ""},
		{"unavailable", triggerSubmitReplyWire{Refused: &triggerRefusalWire{Reason: "unavailable"}}, ErrScheduleGatewayUnavailable, ""},
		{"invalid", triggerSubmitReplyWire{Refused: &triggerRefusalWire{Reason: "invalid"}}, errTriggerRefused, ""},
		{"creator unauthorized", triggerSubmitReplyWire{Refused: &triggerRefusalWire{Reason: "creator_unauthorized"}}, ErrScheduleCreatorUnauthorized, ""},
		{"run claims off", triggerSubmitReplyWire{Refused: &triggerRefusalWire{Reason: "run_claims_off"}}, ErrScheduleRunClaimsOff, ""},
		{"no task id", triggerSubmitReplyWire{}, ErrScheduleGatewayUnavailable, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			sub, replies := submitterRig(t, func(string, []byte) any { return tc.answer })
			task, err := sub.Submit(context.Background(), submitterSubmission())
			if !errors.Is(err, tc.want) && (tc.want != nil || err != nil) {
				t.Fatalf("err = %v, want %v", err, tc.want)
			}
			if task != tc.task {
				t.Errorf("task = %q, want %q", task, tc.task)
			}
			if got := replies.list(); len(got) != 1 || !strings.HasPrefix(got[0], "a2a.trigger.reply.schedule.") {
				t.Errorf("reply subjects = %v, want one in the source's reply namespace", got)
			}
		})
	}
}

// A submission the gateway takes and doesn't answer, or answers with what
// doesn't decode, is one whose outcome is unknown, retried as unavailable;
// one that never reached the bus is unavailable alone.
//
// The deadline only ends a hang. "no answer" ends the wait once the gateway has
// the submission, so the result never depends on how fast the bus delivers.
// A not_accepted refusal of a run whose schedule the operator's own copy
// reads Accepted at its generation is the gateway's watch lagging the
// operator's stored verdict (#11140): retried as unavailable. With the copy
// not accepted at its generation, the refusal stands.
func TestTheSubmitterRetriesANotAcceptedRefusalItsOwnVerdictContradicts(t *testing.T) {
	refused := func(string, []byte) any {
		return triggerSubmitReplyWire{Refused: &triggerRefusalWire{Reason: "not_accepted", Detail: "AgentSchedule x isn't Accepted at its current generation"}}
	}
	for name, c := range map[string]struct {
		edit func(*agentv1alpha1.AgentSchedule)
		want error
	}{
		"accepted at its generation": {func(s *agentv1alpha1.AgentSchedule) {
			s.Generation = 4
			meta.SetStatusCondition(&s.Status.Conditions, metav1.Condition{Type: agentv1alpha1.AgentScheduleConditionAccepted, Status: metav1.ConditionTrue, Reason: agentScheduleReasonValid, ObservedGeneration: 4})
		}, ErrScheduleGatewayUnavailable},
		"accepted at an older generation": {func(s *agentv1alpha1.AgentSchedule) {
			s.Generation = 4
			meta.SetStatusCondition(&s.Status.Conditions, metav1.Condition{Type: agentv1alpha1.AgentScheduleConditionAccepted, Status: metav1.ConditionTrue, Reason: agentScheduleReasonValid, ObservedGeneration: 3})
		}, errTriggerRefused},
		"not accepted": {func(s *agentv1alpha1.AgentSchedule) {
			s.Generation = 4
			meta.SetStatusCondition(&s.Status.Conditions, metav1.Condition{Type: agentv1alpha1.AgentScheduleConditionAccepted, Status: metav1.ConditionFalse, Reason: agentScheduleReasonInvalidSchedule, ObservedGeneration: 4})
		}, errTriggerRefused},
	} {
		t.Run(name, func(t *testing.T) {
			sub, _ := submitterRig(t, refused)
			s := userSubmission()
			c.edit(s.Schedule)
			_, err := sub.Submit(context.Background(), s)
			if !errors.Is(err, c.want) {
				t.Fatalf("err = %v, want %v", err, c.want)
			}
			if c.want == errTriggerRefused && errors.Is(err, ErrScheduleGatewayUnavailable) {
				t.Fatalf("err = %v retries a refusal the operator's own copy agrees with", err)
			}
		})
	}
}

func TestTheSubmitterSaysWhenASubmissionsOutcomeIsUnknown(t *testing.T) {
	for name, silent := range map[string]bool{"no answer": true, "an undecodable one": false} {
		t.Run(name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
			defer cancel()
			sub, replies := submitterRig(t, func(string, []byte) any {
				if silent {
					cancel()
					return submitterNoAnswer{}
				}
				return "not an object"
			})
			_, err := sub.Submit(ctx, submitterSubmission())
			if !errors.Is(err, ErrScheduleSubmitOutcomeUnknown) || !errors.Is(err, ErrScheduleGatewayUnavailable) {
				t.Fatalf("err = %v, want both %v and %v", err, ErrScheduleSubmitOutcomeUnknown, ErrScheduleGatewayUnavailable)
			}
			// The branch that answered: a silent gateway's wait ends with no
			// answer, an undecodable answer fails to decode.
			if want := map[bool]string{true: "no answer on", false: "doesn't decode"}[silent]; !strings.Contains(err.Error(), want) {
				t.Errorf("err = %v, want it to say %q", err, want)
			}
			if got := replies.list(); len(got) != 1 {
				t.Errorf("the gateway took %d submissions, want 1", len(got))
			}
		})
	}
	reader := fake.NewClientBuilder().WithScheme(setupScheme()).Build()
	_, err := newNATSScheduleSubmitter(newNATSCardPublisher(reader), reader).Submit(context.Background(), submitterSubmission())
	if !errors.Is(err, ErrScheduleGatewayUnavailable) || errors.Is(err, ErrScheduleSubmitOutcomeUnknown) {
		t.Fatalf("never sent: err = %v, want %v alone", err, ErrScheduleGatewayUnavailable)
	}
}

func TestTheTrackerReadsARunsEndFromTheGateway(t *testing.T) {
	sched := submitterSchedule()
	for _, tc := range []struct {
		name   string
		answer triggerStatusReplyWire
		want   ScheduleTaskState
	}{
		{"running", triggerStatusReplyWire{Found: true, State: "working"}, ScheduleTaskState{Found: true}},
		{"completed", triggerStatusReplyWire{Found: true, State: "completed", Terminal: true},
			ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded, CompletedAt: time.Unix(1763100500, 0)}},
		{"canceled", triggerStatusReplyWire{Found: true, State: "canceled", Terminal: true},
			ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeCancelled, CompletedAt: time.Unix(1763100500, 0)}},
		{"failed", triggerStatusReplyWire{Found: true, State: "failed", Terminal: true},
			ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeFailed, CompletedAt: time.Unix(1763100500, 0)}},
		{"gone", triggerStatusReplyWire{Found: false}, ScheduleTaskState{Found: false}},
		{"delivered", triggerStatusReplyWire{Found: true, State: "completed", Terminal: true, Delivery: "posted"},
			ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeSucceeded, CompletedAt: time.Unix(1763100500, 0), Delivery: "posted"}},
		{"failed with a reason", triggerStatusReplyWire{Found: true, State: "failed", Terminal: true, Reason: "deadline-exceeded"},
			ScheduleTaskState{Found: true, Terminal: true, Outcome: agentv1alpha1.AgentScheduleOutcomeFailed, CompletedAt: time.Unix(1763100500, 0), Reason: "deadline-exceeded"}},
		{"a reason before the end is not read", triggerStatusReplyWire{Found: true, State: "working", Reason: "deadline-exceeded"}, ScheduleTaskState{Found: true}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var asked triggerStatusWire
			sub, _ := submitterRig(t, func(_ string, data []byte) any {
				_ = json.Unmarshal(data, &asked)
				return tc.answer
			})
			got, err := sub.State(context.Background(), sched, "task-1")
			if err != nil {
				t.Fatal(err)
			}
			if !got.CompletedAt.Equal(tc.want.CompletedAt) {
				t.Errorf("completed at = %v, want %v", got.CompletedAt, tc.want.CompletedAt)
			}
			got.CompletedAt, tc.want.CompletedAt = time.Time{}, time.Time{}
			if got != tc.want {
				t.Errorf("state = %+v, want %+v", got, tc.want)
			}
			if asked != (triggerStatusWire{Schedule: scheduleRefWire{Namespace: "kubeagents-system", Name: "compliance-audit"}, TaskID: "task-1"}) {
				t.Errorf("asked %+v", asked)
			}
		})
	}
}

func TestTheSubmitterNeedsExactlyOnePlatformAgent(t *testing.T) {
	reader := fake.NewClientBuilder().WithScheme(setupScheme()).Build()
	sub := newNATSScheduleSubmitter(newNATSCardPublisher(reader), reader)
	if _, err := sub.Submit(context.Background(), submitterSubmission()); !errors.Is(err, ErrScheduleGatewayUnavailable) {
		t.Fatalf("err = %v, want gateway unavailable with no PlatformAgent", err)
	}
}

// The schedule source's grants (#5617, six approved): with schedules on, the
// operator publishes the schedule source's submit and status subjects and
// reads its reply namespace; the gateway reads every source's two subjects
// and answers in the reply namespace. With schedules off
// (A2A_AGENT_SCHEDULES=false) the operator holds none of them; unset, the
// default, is on.
func TestTheTriggerGrantsFollowTheScheduleSwitch(t *testing.T) {
	withOperatorBusPrincipal(t)
	for _, off := range []string{"false", "FALSE", " false "} {
		t.Setenv(AgentSchedulesEnvVar, off)
		id, ok := operatorIdentity()
		if !ok {
			t.Fatal("no operator identity")
		}
		for _, g := range append(append([]string(nil), id.publish...), id.subscribe...) {
			if strings.HasPrefix(g, "a2a.trigger.") {
				t.Errorf("with A2A_AGENT_SCHEDULES=%q the operator holds %q", off, g)
			}
		}
	}
	for _, on := range []string{"", "true", "yes"} {
		t.Setenv(AgentSchedulesEnvVar, on)
		id, _ := operatorIdentity()
		for _, want := range []string{triggerSubmitSubject, triggerStatusSubject, triggerStopSubject} {
			if !slices.Contains(id.publish, want) {
				t.Errorf("with A2A_AGENT_SCHEDULES=%q operator publish lacks %q", on, want)
			}
		}
		if !slices.Contains(id.subscribe, triggerReplyPrefix+">") {
			t.Errorf("with A2A_AGENT_SCHEDULES=%q operator subscribe lacks %q", on, triggerReplyPrefix+">")
		}
	}
	gw := gatewayIdentity(a2aTestAgent(), "kubeagents-system")
	for _, want := range []string{"a2a.trigger.*.submit", "a2a.trigger.*.status", "a2a.trigger.*.stop"} {
		if !slices.Contains(gw.subscribe, want) {
			t.Errorf("gateway subscribe lacks %q", want)
		}
	}
	if !slices.Contains(gw.publish, "a2a.trigger.reply.>") {
		t.Error("gateway publish lacks a2a.trigger.reply.>")
	}
}

// Under the rendered grants of both sides, on a real server: the operator's
// submitter round-trips a submission and a status query with a gateway, and
// may not publish another source's subjects or read another source's
// replies.
func TestTheSubmitterWorksUnderTheRenderedGrants(t *testing.T) {
	withOperatorBusPrincipal(t)
	t.Setenv(AgentSchedulesEnvVar, "true")
	op, _ := operatorIdentity()
	gw := gatewayIdentity(a2aTestAgent(), "kubeagents-system")
	s, err := natsserver.NewServer(&natsserver.Options{Port: -1, Users: []*natsserver.User{
		{Username: "operator", Password: "operator", Permissions: &natsserver.Permissions{
			Publish:   &natsserver.SubjectPermission{Allow: op.publish},
			Subscribe: &natsserver.SubjectPermission{Allow: op.subscribe},
		}},
		{Username: "gateway", Password: "gateway", Permissions: &natsserver.Permissions{
			Publish:   &natsserver.SubjectPermission{Allow: gw.publish, Deny: gw.denyPublish},
			Subscribe: &natsserver.SubjectPermission{Allow: gw.subscribe, Deny: gw.denySubscribe},
		}},
	}})
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(s.Shutdown)

	var mu sync.Mutex
	var violations []string
	operator, err := nats.Connect(s.ClientURL(), nats.UserInfo("operator", "operator"), nats.CustomInboxPrefix("_INBOX."+a2aOperatorBusUser),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) {
			mu.Lock()
			violations = append(violations, err.Error())
			mu.Unlock()
		}))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(operator.Close)
	gateway, err := nats.Connect(s.ClientURL(), nats.UserInfo("gateway", "gateway"), nats.CustomInboxPrefix("_INBOX.gateway"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(gateway.Close)
	answer := func(m *nats.Msg) {
		var data []byte
		switch m.Subject {
		case triggerSubmitSubject:
			data, _ = json.Marshal(triggerSubmitReplyWire{TaskID: "task-1"})
		case triggerStopSubject:
			data, _ = json.Marshal(triggerStopReplyWire{Result: triggerStopStopped})
		default:
			data, _ = json.Marshal(triggerStatusReplyWire{Found: true, State: "working"})
		}
		_ = m.Respond(data)
	}
	for _, subject := range []string{"a2a.trigger.*.submit", "a2a.trigger.*.status", "a2a.trigger.*.stop"} {
		if _, err := gateway.Subscribe(subject, answer); err != nil {
			t.Fatal(err)
		}
	}
	if err := gateway.Flush(); err != nil {
		t.Fatal(err)
	}

	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Namespace: "kubeagents-system", Name: "platform-agent"}}
	reader := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent).Build()
	bus := newNATSCardPublisher(reader)
	bus.conns["kubeagents-system/platform-agent"] = operator
	sub := newNATSScheduleSubmitter(bus, reader)
	if task, err := sub.Submit(context.Background(), submitterSubmission()); err != nil || task != "task-1" {
		t.Fatalf("submit under the rendered grants: task %q, %v", task, err)
	}
	if st, err := sub.State(context.Background(), submitterSchedule(), "task-1"); err != nil || !st.Found {
		t.Fatalf("status under the rendered grants: %+v, %v", st, err)
	}
	if res, err := sub.Stop(context.Background(), submitterSchedule(), "task-1"); err != nil || res != triggerStopStopped {
		t.Fatalf("stop under the rendered grants: %q, %v", res, err)
	}

	_ = operator.Publish("a2a.trigger.drift-detector.submit", []byte("{}"))
	_ = operator.Publish("a2a.trigger.drift-detector.stop", []byte("{}"))
	if _, err := operator.SubscribeSync("a2a.trigger.reply.drift-detector.>"); err != nil {
		t.Fatal(err)
	}
	_ = operator.FlushTimeout(2 * time.Second)
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		mu.Lock()
		n := len(violations)
		mu.Unlock()
		if n >= 3 {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	mu.Lock()
	defer mu.Unlock()
	joined := strings.Join(violations, "\n")
	for _, s := range []string{"a2a.trigger.drift-detector.submit", "a2a.trigger.drift-detector.stop", "a2a.trigger.reply.drift-detector.>"} {
		if !strings.Contains(joined, s) {
			t.Errorf("the operator was not refused on %q; got:\n%s", s, joined)
		}
	}
}

// A namespace whose PlatformAgent is gone has its bus connection closed when
// its last schedule goes, rather than reconnecting forever.
func TestTheSubmittersConnectionClosesWithItsPlatformAgent(t *testing.T) {
	sub, _ := submitterRig(t, func(string, []byte) any { return triggerSubmitReplyWire{TaskID: "task-1"} })
	nc := sub.bus.conns["kubeagents-system/platform-agent"]
	r := &AgentScheduleReconciler{Client: fake.NewClientBuilder().WithScheme(setupScheme()).Build(), Submitter: sub}
	if _, err := r.Reconcile(context.Background(), ctrl.Request{NamespacedName: types.NamespacedName{Namespace: "kubeagents-system", Name: "gone"}}); err != nil {
		t.Fatal(err)
	}
	if !nc.IsClosed() || len(sub.bus.conns) != 0 {
		t.Fatalf("closed %v, conns %v; want the agent's connection closed and dropped", nc.IsClosed(), sub.bus.conns)
	}
}
