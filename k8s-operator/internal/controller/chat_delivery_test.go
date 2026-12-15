package controller

import (
	"context"
	"fmt"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// chatSchedule is a schedule in ns whose recent runs ended with deliveries,
// newest first; mode "" is the chat default.
func chatSchedule(ns, name, mode string, deliveries ...string) agentv1alpha1.AgentSchedule {
	s := agentv1alpha1.AgentSchedule{ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: name}}
	s.Spec.Delivery.Mode = mode
	for i, d := range deliveries {
		run := agentv1alpha1.AgentScheduleRun{TaskID: fmt.Sprintf("%s-%d", name, i), Delivery: d}
		if d == agentv1alpha1.AgentScheduleReportPostFailed || d == agentv1alpha1.AgentScheduleReportPostUnknown {
			run.DeliveryReason = "platform_unavailable"
		}
		s.Status.RecentRuns = append(s.Status.RecentRuns, run)
	}
	return s
}

const (
	posted  = agentv1alpha1.AgentScheduleReportPosted
	failed  = agentv1alpha1.AgentScheduleReportPostFailed
	unknown = agentv1alpha1.AgentScheduleReportPostUnknown
	silent  = agentv1alpha1.AgentScheduleReportSilent
	local   = agentv1alpha1.AgentScheduleReportLocal
)

func TestChatDeliveryCondition(t *testing.T) {
	for _, tc := range []struct {
		name      string
		schedules []agentv1alpha1.AgentSchedule
		status    metav1.ConditionStatus // "" means no condition
		reason    string
		names     []string // schedules the message names
		notNamed  []string
	}{
		{name: "no schedules", schedules: nil},
		{name: "only local schedules", schedules: []agentv1alpha1.AgentSchedule{chatSchedule("ns", "kept", agentv1alpha1.AgentScheduleDeliveryLocal, failed, failed)}},
		{
			name:      "a chat schedule that posts",
			schedules: []agentv1alpha1.AgentSchedule{chatSchedule("ns", "audit", "", posted, posted)},
			status:    metav1.ConditionTrue, reason: chatDeliveryReasonDelivered,
		},
		{
			name:      "a chat schedule with no finished run yet",
			schedules: []agentv1alpha1.AgentSchedule{chatSchedule("ns", "audit", "")},
			status:    metav1.ConditionTrue, reason: chatDeliveryReasonDelivered,
		},
		{
			name:      "two failed posts in a row",
			schedules: []agentv1alpha1.AgentSchedule{chatSchedule("ns", "audit", "", failed, failed, posted), chatSchedule("ns", "ok", "", posted)},
			status:    metav1.ConditionFalse, reason: chatDeliveryReasonNotDelivered,
			names: []string{"audit", "platform_unavailable"}, notNamed: []string{"ok"},
		},
		{
			name:      "one failed post is not yet a streak",
			schedules: []agentv1alpha1.AgentSchedule{chatSchedule("ns", "audit", chatDeliveryModeChat, failed, posted)},
			status:    metav1.ConditionTrue, reason: chatDeliveryReasonDelivered,
		},
		{
			name:      "silent and local runs between failures are no evidence",
			schedules: []agentv1alpha1.AgentSchedule{chatSchedule("ns", "audit", "", failed, silent, local, failed, posted)},
			status:    metav1.ConditionFalse, reason: chatDeliveryReasonNotDelivered, names: []string{"audit"},
		},
		{
			name:      "an unconfirmed post between failures is no evidence",
			schedules: []agentv1alpha1.AgentSchedule{chatSchedule("ns", "audit", "", failed, unknown, failed)},
			status:    metav1.ConditionFalse, reason: chatDeliveryReasonNotDelivered, names: []string{"audit"},
		},
		{
			name:      "a post after the failures is a recovery",
			schedules: []agentv1alpha1.AgentSchedule{chatSchedule("ns", "audit", "", posted, failed, failed)},
			status:    metav1.ConditionTrue, reason: chatDeliveryReasonDelivered,
		},
		{
			name:      "five unconfirmed posts in a row",
			schedules: []agentv1alpha1.AgentSchedule{chatSchedule("ns", "audit", "", unknown, silent, unknown, unknown, unknown, unknown)},
			status:    metav1.ConditionTrue, reason: chatDeliveryReasonUnconfirmed, names: []string{"audit"},
		},
		{
			name:      "four unconfirmed posts are not yet stuck",
			schedules: []agentv1alpha1.AgentSchedule{chatSchedule("ns", "audit", "", unknown, unknown, unknown, unknown, posted)},
			status:    metav1.ConditionTrue, reason: chatDeliveryReasonDelivered,
		},
		{
			name: "a failing schedule outranks an unconfirmed one",
			schedules: []agentv1alpha1.AgentSchedule{
				chatSchedule("ns", "stuck", "", unknown, unknown, unknown, unknown, unknown),
				chatSchedule("ns", "audit", "", failed, failed),
			},
			status: metav1.ConditionFalse, reason: chatDeliveryReasonNotDelivered, names: []string{"audit"}, notNamed: []string{"stuck"},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cond := chatDeliveryCondition(tc.schedules)
			if tc.status == "" {
				if cond != nil {
					t.Fatalf("want no condition, got %+v", cond)
				}
				return
			}
			if cond == nil {
				t.Fatalf("want %s/%s, got no condition", tc.status, tc.reason)
			}
			if cond.Type != chatDeliveryConditionType || cond.Status != tc.status || cond.Reason != tc.reason {
				t.Fatalf("got %s=%s/%s, want %s/%s (%s)", cond.Type, cond.Status, cond.Reason, tc.status, tc.reason, cond.Message)
			}
			for _, n := range tc.names {
				if !strings.Contains(cond.Message, n) {
					t.Errorf("message %q doesn't name %q", cond.Message, n)
				}
			}
			for _, n := range tc.notNamed {
				if strings.Contains(cond.Message, n) {
					t.Errorf("message %q names %q", cond.Message, n)
				}
			}
		})
	}
}

// The message names a bounded number of schedules, and says how many more.
func TestChatDeliveryConditionNamesABoundedNumberOfSchedules(t *testing.T) {
	var schedules []agentv1alpha1.AgentSchedule
	for i := range chatDeliveryMaxNamed + 3 {
		schedules = append(schedules, chatSchedule("ns", fmt.Sprintf("audit-%02d", i), "", failed, failed))
	}
	cond := chatDeliveryCondition(schedules)
	if cond == nil || cond.Status != metav1.ConditionFalse {
		t.Fatalf("got %+v", cond)
	}
	if strings.Contains(cond.Message, fmt.Sprintf("audit-%02d", chatDeliveryMaxNamed)) || !strings.Contains(cond.Message, "and 3 more") {
		t.Fatalf("message %q should name %d schedules and count the rest", cond.Message, chatDeliveryMaxNamed)
	}
}

type chatDeliveryHarness struct {
	t        *testing.T
	cl       client.Client
	recorder *record.FakeRecorder
	p        *ChatDeliveryPoller
	agent    *agentv1alpha1.PlatformAgent
}

func newChatDeliveryHarness(t *testing.T, schedules ...agentv1alpha1.AgentSchedule) *chatDeliveryHarness {
	t.Helper()
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Namespace: "ns", Name: "agent"}}
	objs := []client.Object{agent}
	for i := range schedules {
		objs = append(objs, &schedules[i])
	}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).WithStatusSubresource(agent).Build()
	recorder := record.NewFakeRecorder(16)
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: recorder}
	return &chatDeliveryHarness{t: t, cl: cl, recorder: recorder, p: NewChatDeliveryPoller(r), agent: agent}
}

func (h *chatDeliveryHarness) condition() *metav1.Condition {
	h.t.Helper()
	var got agentv1alpha1.PlatformAgent
	if err := h.cl.Get(context.Background(), client.ObjectKeyFromObject(h.agent), &got); err != nil {
		h.t.Fatal(err)
	}
	return meta.FindStatusCondition(got.Status.Conditions, chatDeliveryConditionType)
}

func (h *chatDeliveryHarness) setRuns(name string, deliveries ...string) {
	h.t.Helper()
	var s agentv1alpha1.AgentSchedule
	if err := h.cl.Get(context.Background(), client.ObjectKey{Namespace: "ns", Name: name}, &s); err != nil {
		h.t.Fatal(err)
	}
	s.Status = chatSchedule("ns", name, "", deliveries...).Status
	if err := h.cl.Update(context.Background(), &s); err != nil {
		h.t.Fatal(err)
	}
}

func (h *chatDeliveryHarness) events() []string {
	var out []string
	for {
		select {
		case e := <-h.recorder.Events:
			out = append(out, e)
		default:
			return out
		}
	}
}

// A poll writes the condition from the namespace's schedules, warns once when
// it turns False, and says so once when it recovers.
func TestChatDeliveryPollerWritesTheConditionAndEventsOnTransitions(t *testing.T) {
	h := newChatDeliveryHarness(t, chatSchedule("ns", "audit", "", posted))
	ctx := context.Background()

	h.p.pollOnce(ctx)
	if c := h.condition(); c == nil || c.Status != metav1.ConditionTrue {
		t.Fatalf("after a clean run: %+v", c)
	}
	if ev := h.events(); len(ev) != 0 {
		t.Fatalf("a first True condition emitted %v", ev)
	}

	h.setRuns("audit", failed, failed, posted)
	h.p.pollOnce(ctx)
	if c := h.condition(); c == nil || c.Status != metav1.ConditionFalse {
		t.Fatalf("after two failed posts: %+v", c)
	}
	ev := h.events()
	if len(ev) != 1 || !strings.HasPrefix(ev[0], corev1.EventTypeWarning+" "+chatDeliveryReasonNotDelivered) {
		t.Fatalf("want one Warning on the turn to False, got %v", ev)
	}

	h.p.pollOnce(ctx)
	if ev := h.events(); len(ev) != 0 {
		t.Fatalf("a poll with no change emitted %v", ev)
	}

	h.setRuns("audit", posted, failed, failed)
	h.p.pollOnce(ctx)
	if c := h.condition(); c == nil || c.Status != metav1.ConditionTrue {
		t.Fatalf("after a post: %+v", c)
	}
	ev = h.events()
	if len(ev) != 1 || !strings.HasPrefix(ev[0], corev1.EventTypeNormal+" "+chatDeliveryReasonDelivered) {
		t.Fatalf("want one Normal on recovery, got %v", ev)
	}
}

// With no chat schedule left, the condition goes, and nothing is announced.
func TestChatDeliveryPollerRemovesTheConditionWithNoChatSchedule(t *testing.T) {
	h := newChatDeliveryHarness(t, chatSchedule("ns", "audit", "", posted))
	ctx := context.Background()
	h.p.pollOnce(ctx)
	if h.condition() == nil {
		t.Fatal("no condition with a chat schedule")
	}
	var s agentv1alpha1.AgentSchedule
	if err := h.cl.Get(ctx, client.ObjectKey{Namespace: "ns", Name: "audit"}, &s); err != nil {
		t.Fatal(err)
	}
	if err := h.cl.Delete(ctx, &s); err != nil {
		t.Fatal(err)
	}
	h.events()
	h.p.pollOnce(ctx)
	if c := h.condition(); c != nil {
		t.Fatalf("condition left with no chat schedule: %+v", c)
	}
	if ev := h.events(); len(ev) != 0 {
		t.Fatalf("removing the condition emitted %v", ev)
	}
}

// Another namespace's schedules are not this agent's.
func TestChatDeliveryPollerReadsOnlyItsNamespace(t *testing.T) {
	h := newChatDeliveryHarness(t, chatSchedule("ns", "audit", "", posted), chatSchedule("other", "audit", "", failed, failed))
	h.p.pollOnce(context.Background())
	if c := h.condition(); c == nil || c.Status != metav1.ConditionTrue {
		t.Fatalf("another namespace's failures reached this agent: %+v", c)
	}
}

// The Warning is for the turn to False only: a False condition whose
// message changes (another schedule starts failing) is rewritten, but not
// announced again.
func TestChatDeliveryPollerWarnsOnlyOnTheTurnToFalse(t *testing.T) {
	h := newChatDeliveryHarness(t, chatSchedule("ns", "audit", "", failed, failed), chatSchedule("ns", "cost", "", posted))
	ctx := context.Background()
	h.p.pollOnce(ctx)
	if ev := h.events(); len(ev) != 1 {
		t.Fatalf("want one Warning on the first False, got %v", ev)
	}
	h.setRuns("cost", failed, failed)
	h.p.pollOnce(ctx)
	if c := h.condition(); c == nil || !strings.Contains(c.Message, "cost") {
		t.Fatalf("the second failing schedule isn't named: %+v", c)
	}
	if ev := h.events(); len(ev) != 0 {
		t.Fatalf("a False condition that stayed False was announced again: %v", ev)
	}
}

// One writer per cluster: the manager runs the poller on the leader only.
func TestChatDeliveryPollerRunsOnTheLeaderOnly(t *testing.T) {
	if !NewChatDeliveryPoller(&PlatformAgentReconciler{}).NeedLeaderElection() {
		t.Fatal("the chat delivery poller would run on every replica")
	}
}
