package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime/schema"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// fakeScheduleStore is scheduleStore in memory, recording every write.
type fakeScheduleStore struct {
	mu        sync.Mutex
	items     map[string]*unstructured.Unstructured
	writes    []string
	failGet   bool
	updateErr error
}

func newFakeScheduleStore(items ...*unstructured.Unstructured) *fakeScheduleStore {
	s := &fakeScheduleStore{items: map[string]*unstructured.Unstructured{}}
	for _, u := range items {
		s.items[u.GetName()] = u
	}
	return s
}

func (s *fakeScheduleStore) List(context.Context) ([]unstructured.Unstructured, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out []unstructured.Unstructured
	for _, u := range s.items {
		out = append(out, *u.DeepCopy())
	}
	return out, nil
}

func (s *fakeScheduleStore) Get(_ context.Context, name string) (*unstructured.Unstructured, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.failGet {
		return nil, errors.New("unreadable")
	}
	u, ok := s.items[name]
	if !ok {
		return nil, errors.New("not found")
	}
	return u.DeepCopy(), nil
}

func (s *fakeScheduleStore) Update(_ context.Context, u *unstructured.Unstructured) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.updateErr != nil {
		return s.updateErr
	}
	s.items[u.GetName()] = u.DeepCopy()
	s.writes = append(s.writes, "update "+u.GetName())
	return nil
}

func (s *fakeScheduleStore) Delete(_ context.Context, name string, _ types.UID, _ string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.items, name)
	s.writes = append(s.writes, "delete "+name)
	return nil
}

func (s *fakeScheduleStore) written() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.writes...)
}

// schedule is a user schedule named name whose creator is creator (nil: none).
func schedule(name string, creator *TaskRequester, builtin bool) *unstructured.Unstructured {
	u := &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": "kubeagents.x-k8s.io/v1alpha1", "kind": "AgentSchedule",
		"metadata": map[string]any{"name": name, "namespace": "ns", "uid": "uid-" + name, "resourceVersion": "1"},
		"spec":     map[string]any{"schedule": "0 9 * * *", "profileRef": map[string]any{"name": "fleet-audit"}, "prompt": "p"},
	}}
	if creator != nil {
		u.SetAnnotations(map[string]string{
			agentScheduleCreatedByBackendAnnotation: creator.Backend,
			agentScheduleCreatedBySubjectAnnotation: creator.Subject,
		})
	}
	if builtin {
		u.SetLabels(map[string]string{agentScheduleOriginLabel: lib.TriggerOriginBuiltin})
		ctrl := true
		u.SetOwnerReferences([]metav1.OwnerReference{{APIVersion: agentScheduleOwnerAPIGroup + "/v1alpha1", Kind: agentScheduleOwnerKind, Name: "pa", UID: "pa", Controller: &ctrl}})
	}
	return u
}

// scheduleRig is a gateway with a person's live turn on pod, its credential,
// and a schedule store.
type scheduleRig struct {
	*credRig
	key, pod, task, token string
	claims                taskcred.Claims
	store                 *fakeScheduleStore
}

var otherRequester = TaskRequester{Backend: "discord", Subject: "hmac:ffffffffffffffffffffffffffffffff"}

func startScheduleRig(t *testing.T, key, pod string, items ...*unstructured.Unstructured) *scheduleRig {
	t.Helper()
	c := startCredRig(t, nil)
	rec := c.liveSessionRecord(t, key, pod)
	taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
	token, claims := c.verifySession(t, parts, c.pub)
	store := newFakeScheduleStore(items...)
	c.g.scheduleStore = store
	return &scheduleRig{credRig: c, key: key, pod: pod, task: taskID, token: token, claims: claims, store: store}
}

func (r *scheduleRig) call(t *testing.T, pod, action, name string) lib.ScheduleAnswer {
	t.Helper()
	args, _ := json.Marshal(map[string]string{"name": name})
	data, err := json.Marshal(lib.ScheduleAsk{Credential: r.token, Action: action, Arguments: args})
	if err != nil {
		t.Fatal(err)
	}
	return r.g.handleScheduleAsk(context.Background(), pod, data)
}

func TestScheduleAsk_ActsOnTheRequestersOwnScheduleAlone(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-own", "chat-otter-0201",
		schedule("mine", &mine, false), schedule("theirs", &otherRequester, false),
		schedule("builtin", &mine, true), schedule("nobodys", nil, false))

	if ans := r.call(t, r.pod, "list", ""); ans.Code != lib.ScheduleCodeOK || !strings.Contains(string(ans.Result), `"mine"`) ||
		strings.Contains(string(ans.Result), "theirs") || strings.Contains(string(ans.Result), "builtin") || strings.Contains(string(ans.Result), "nobodys") {
		t.Fatalf("list = %+v (%s), want only mine", ans, ans.Result)
	}
	for _, action := range []string{"get", "history", "pause", "resume", "run"} {
		if ans := r.call(t, r.pod, action, "mine"); ans.Code != lib.ScheduleCodeOK {
			t.Errorf("%s mine = %+v, want ok", action, ans)
		}
	}
	got, _ := r.store.Get(context.Background(), "mine")
	if tok := got.GetAnnotations()[agentScheduleRunNowAnnotation]; tok == "" {
		t.Error("run set no run-now token")
	}
	if suspend, _, _ := unstructured.NestedBool(got.Object, "spec", "suspend"); suspend {
		t.Error("resume left the schedule suspended")
	}
	if got.GetAnnotations()[agentScheduleCreatedBySubjectAnnotation] != mine.Subject {
		t.Error("a write changed the creator annotation")
	}
	for _, name := range []string{"theirs", "builtin", "nobodys", "missing"} {
		for _, action := range []string{"get", "history", "pause", "resume", "run", "delete"} {
			if ans := r.call(t, r.pod, action, name); ans.Code != lib.ScheduleCodeNotFound || ans.Text != scheduleNotYoursText {
				t.Errorf("%s %s = %+v, want the one not-yours answer", action, name, ans)
			}
		}
	}
	if ans := r.call(t, r.pod, "delete", "mine"); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("delete mine = %+v", ans)
	}
	for _, w := range r.store.written() {
		if !strings.HasSuffix(w, " mine") {
			t.Errorf("a write touched another schedule: %s", w)
		}
	}
}

// Create and update are refused until the confirm lands, and write nothing.
func TestScheduleAsk_CreateAndUpdateAreRefusedAndWriteNothing(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-create", "chat-otter-0202", schedule("mine", &mine, false))
	for _, action := range []string{"create", "update"} {
		ans := r.call(t, r.pod, action, "mine")
		if ans.Code != lib.ScheduleCodeConfirmNotAvailable || !strings.Contains(ans.Text, "confirm") {
			t.Errorf("%s = %+v, want the confirm refusal", action, ans)
		}
	}
	if w := r.store.written(); len(w) != 0 {
		t.Fatalf("create or update wrote %v", w)
	}
}

// An ask from another pod than the credential's is refused, whatever it names.
func TestScheduleAsk_AnotherPodsCredentialIsRefused(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-pod", "chat-otter-0203", schedule("mine", &mine, false))
	if ans := r.call(t, "chat-otter-9999", "pause", "mine"); ans.Code != lib.ScheduleCodeRefused {
		t.Fatalf("an ask from another pod = %+v, want refused", ans)
	}
	if w := r.store.written(); len(w) != 0 {
		t.Fatalf("a refused ask wrote %v", w)
	}
}

// A turn that has ended, a revoked credential and an unknown task are refused.
func TestScheduleAsk_ATurnThatIsNotLiveIsRefused(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	for _, c := range []struct {
		name   string
		change func(*SessionRecord, string)
		reason string
	}{
		{"ended", func(rec *SessionRecord, task string) {
			for i := range rec.Tasks {
				if rec.Tasks[i].ID == task {
					rec.Tasks[i].TerminalObserved = true
				}
			}
		}, "isn't live"},
		{"canceled", func(rec *SessionRecord, task string) {
			for i := range rec.Tasks {
				if rec.Tasks[i].ID == task {
					rec.Tasks[i].Canceled = true
				}
			}
		}, "isn't live"},
		{"detached", func(rec *SessionRecord, _ string) { rec.ActiveTask.Detached = true }, "isn't live"},
		{"revoked", func(rec *SessionRecord, task string) {
			for i := range rec.Tasks {
				if rec.Tasks[i].ID == task {
					rec.Tasks[i].SessionCredential = nil
				}
			}
		}, "revoked"},
		{"another credential", func(rec *SessionRecord, task string) {
			for i := range rec.Tasks {
				if rec.Tasks[i].ID == task {
					rec.Tasks[i].SessionCredential = &SessionCredentialRef{ID: "another", Expires: time.Now().Add(time.Hour).Unix()}
				}
			}
		}, "revoked"},
		{"another requester", func(rec *SessionRecord, task string) {
			for i := range rec.Tasks {
				if rec.Tasks[i].ID == task {
					rec.Tasks[i].Requester = &otherRequester
				}
			}
		}, "isn't live"},
	} {
		t.Run(c.name, func(t *testing.T) {
			t.Parallel()
			r := startScheduleRig(t, "discord:g1/t-sched-live-"+strings.ReplaceAll(c.name, " ", "-"), "chat-otter-0204", schedule("mine", &mine, false))
			rec, err := r.g.reg.Get(context.Background(), r.key)
			if err != nil || rec == nil || rec.ActiveTask == nil {
				t.Fatalf("record %+v %v", rec, err)
			}
			c.change(rec, r.task)
			if err := r.g.reg.Put(context.Background(), rec); err != nil {
				t.Fatal(err)
			}
			ans := r.call(t, r.pod, "pause", "mine")
			if ans.Code != lib.ScheduleCodeRefused || !strings.Contains(ans.Text, c.reason) {
				t.Fatalf("= %+v, want refused (%s)", ans, c.reason)
			}
			if w := r.store.written(); len(w) != 0 {
				t.Fatalf("a refused ask wrote %v", w)
			}
		})
	}
}

func TestScheduleAsk_ACredentialThatDoesntVerifyIsRefused(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-forged", "chat-otter-0205", schedule("mine", &mine, false))
	for _, token := range []string{"x.y.z", r.token + "x", ""} {
		data, _ := json.Marshal(lib.ScheduleAsk{Credential: token, Action: "pause", Arguments: json.RawMessage(`{"name":"mine"}`)})
		ans := r.g.handleScheduleAsk(context.Background(), r.pod, data)
		if ans.Code == lib.ScheduleCodeOK {
			t.Errorf("token %q was answered ok", token)
		}
	}
	if w := r.store.written(); len(w) != 0 {
		t.Fatalf("a refused ask wrote %v", w)
	}
}

func TestScheduleAsk_NotServedIsNotAvailable(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-off", "chat-otter-0206", schedule("mine", &mine, false))
	r.g.scheduleStore = nil
	if ans := r.call(t, r.pod, "list", ""); ans.Code != lib.ScheduleCodeNotAvailable {
		t.Fatalf("no store = %+v, want not available", ans)
	}
}

func TestScheduleCallerRefusal_OnlyAPersonsOwnClaimsOnlyCredential(t *testing.T) {
	t.Parallel()
	req := &taskcred.Requester{Backend: "discord", Subject: "hmac:00000000000000000000000000000000"}
	ok := taskcred.Claims{Audience: taskcred.AudienceCredentialProxy, Requester: req, Interactive: true, Pod: "p", Tier: "read"}
	if r := scheduleCallerRefusal(ok, "p"); r != "" {
		t.Fatalf("claims-only = %q, want accepted", r)
	}
	for name, c := range map[string]taskcred.Claims{
		"not interactive": {Audience: taskcred.AudienceCredentialProxy, Requester: req, Pod: "p", Tier: "read"},
		"no requester":    {Audience: taskcred.AudienceCredentialProxy, Interactive: true, Pod: "p", Tier: "read"},
		"targeted":        {Audience: taskcred.AudienceCredentialProxy, Requester: req, Interactive: true, Pod: "p", Tier: "read", Target: &taskcred.Target{Project: "p", Location: "l", Cluster: "c"}},
		"a trigger":       {Audience: taskcred.AudienceCredentialProxy, Requester: req, Interactive: true, Pod: "p", Tier: "read", Trigger: &taskcred.Trigger{Name: "schedule/x", Origin: "builtin"}},
		"repo read":       {Audience: taskcred.AudienceCredentialProxy, Requester: req, Interactive: true, Pod: "p", Tier: "read", RepoRead: true},
		"another pod":     {Audience: taskcred.AudienceCredentialProxy, Requester: req, Interactive: true, Pod: "q", Tier: "read"},
	} {
		if r := scheduleCallerRefusal(c, "p"); r == "" {
			t.Errorf("%s was accepted", name)
		}
	}
}

func TestScheduleCapRefusal_NamesTheLimit(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	var items []unstructured.Unstructured
	for i := 0; i < ScheduleCapPerRequester-1; i++ {
		items = append(items, *schedule(fmt.Sprintf("s%d", i), &mine, false))
	}
	items = append(items, *schedule("theirs", &otherRequester, false), *schedule("builtin", &mine, true))
	if r := scheduleCapRefusal(items, mine); r != "" {
		t.Fatalf("one under the cap = %q", r)
	}
	items = append(items, *schedule("last", &mine, false))
	r := scheduleCapRefusal(items, mine)
	if !strings.Contains(r, fmt.Sprint(ScheduleCapPerRequester)) {
		t.Fatalf("at the cap = %q, want the limit named", r)
	}
}

// The gateway answers an ask only on a reply subject in the schedule reply
// namespace: one naming any other subject is dropped unanswered.
func TestScheduleAsk_AnsweredOnAScheduleReplySubjectAlone(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-bus", "chat-otter-0207", schedule("mine", &mine, false))
	nc, err := nats.Connect(r.url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	ask, _ := json.Marshal(lib.ScheduleAsk{Credential: r.token, Action: "list"})

	for _, other := range []string{lib.SessionTurnCredentialReplySubject(r.pod, "r1"), "_INBOX.x.y", "a2a.tasks.t.c.supervisor"} {
		sub, err := nc.SubscribeSync(other)
		if err != nil {
			t.Fatal(err)
		}
		_ = nc.PublishRequest(lib.ScheduleAskSubject(r.pod), other, ask)
		_ = nc.Flush()
		if m, err := sub.NextMsg(1500 * time.Millisecond); err == nil {
			t.Fatalf("the gateway answered on %s: %s", other, m.Data)
		}
		_ = sub.Unsubscribe()
	}
	reply := lib.ScheduleReplySubject("r2")
	sub, err := nc.SubscribeSync(reply)
	if err != nil {
		t.Fatal(err)
	}
	var ans lib.ScheduleAnswer
	waitFor(t, "the gateway's answer", func() bool {
		if err := nc.PublishRequest(lib.ScheduleAskSubject(r.pod), reply, ask); err != nil {
			return false
		}
		m, err := sub.NextMsg(time.Second)
		if err != nil {
			return false
		}
		return json.Unmarshal(m.Data, &ans) == nil
	})
	if ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("own reply subject answered %+v", ans)
	}
}

// The creator admission policy refuses the writer a run-now on a schedule
// that names a creator; the answer says run isn't enabled yet.
func TestScheduleAsk_ARunAdmissionRefusesSaysRunIsNotEnabled(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-run-denied", "chat-otter-0208", schedule("mine", &mine, false))
	r.store.updateErr = apierrors.NewForbidden(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, "mine", errors.New("denied by the creator policy"))
	ans := r.call(t, r.pod, "run", "mine")
	if ans.Code != lib.ScheduleCodeNotAvailable || ans.Text != scheduleRunNotEnabledText {
		t.Fatalf("= %+v, want run not enabled", ans)
	}
}
