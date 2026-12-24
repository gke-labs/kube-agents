package gateway

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	k8stesting "k8s.io/client-go/testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

const (
	// scheduleProbeTimeout bounds one readiness probe attempt in tests waiting
	// for startScheduleAsks to subscribe.
	scheduleProbeTimeout = time.Second
	// scheduleReplyTimeout bounds waiting for an expected schedule reply over
	// local NATS.
	scheduleReplyTimeout = 10 * time.Second
	// scheduleSequentialAsks is the number of back-to-back asks sent in
	// TestScheduleAsk_SequentialAsksAfterReplyAreNotRejectedAsBusy.
	scheduleSequentialAsks = 50
)

// fakeScheduleStore is scheduleStore in memory, recording every write.
type fakeScheduleStore struct {
	mu        sync.Mutex
	items     map[string]*unstructured.Unstructured
	writes    []string
	nreads    int
	failGet   bool
	updateErr error
	listErr   error
	deleteErr error
	nlists    int
	// listDelay slows List, as a real read is slow, so a race between two
	// commits' count and write shows.
	listDelay time.Duration
	// listGate, when set, holds every List until it is closed, so a test can
	// keep one ask in hand while it sends another.
	listGate chan struct{}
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
	var out []unstructured.Unstructured
	for _, u := range s.items {
		out = append(out, *u.DeepCopy())
	}
	s.nlists++
	delay, err, gate := s.listDelay, s.listErr, s.listGate
	s.mu.Unlock()
	if gate != nil {
		<-gate
	}
	if err != nil {
		return nil, err
	}
	// The answer is read, then delivered late: what it counts may be stale
	// by the time the caller acts on it.
	time.Sleep(delay)
	return out, nil
}

func (s *fakeScheduleStore) Get(_ context.Context, name string) (*unstructured.Unstructured, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.nreads++
	if s.failGet {
		return nil, errors.New("unreadable")
	}
	u, ok := s.items[name]
	if !ok {
		return nil, apierrors.NewNotFound(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, name)
	}
	return u.DeepCopy(), nil
}

// errConflict is the API server's answer to a stale resourceVersion or a
// UID that no longer names the object.
var errConflict = apierrors.NewConflict(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, "", errors.New("the object has been modified"))

// Update holds u's resourceVersion against the stored one, as the API
// server does, and bumps it on success.
func (s *fakeScheduleStore) Update(_ context.Context, u *unstructured.Unstructured) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.updateErr != nil {
		return s.updateErr
	}
	cur, ok := s.items[u.GetName()]
	if !ok || u.GetResourceVersion() == "" || u.GetResourceVersion() != cur.GetResourceVersion() {
		return errConflict
	}
	next := u.DeepCopy()
	next.SetResourceVersion(bumpVersion(cur.GetResourceVersion()))
	// The API server moves the generation only when the spec changes.
	if !equality.Semantic.DeepEqual(cur.Object["spec"], u.Object["spec"]) {
		next.SetGeneration(cur.GetGeneration() + 1)
	}
	s.items[u.GetName()] = next
	s.writes = append(s.writes, "update "+u.GetName())
	return nil
}

// Create refuses a taken name, as the API server does.
func (s *fakeScheduleStore) Create(_ context.Context, u *unstructured.Unstructured) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.items[u.GetName()]; ok {
		return apierrors.NewAlreadyExists(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, u.GetName())
	}
	next := u.DeepCopy()
	next.SetResourceVersion("1")
	next.SetGeneration(1)
	next.SetUID(types.UID("uid-" + u.GetName()))
	s.items[u.GetName()] = next
	s.writes = append(s.writes, "create "+u.GetName())
	return nil
}

// Delete holds the preconditions: a uid or resourceVersion that isn't the
// stored one is a conflict, and an empty one is refused here so a caller
// that drops its preconditions fails a test.
func (s *fakeScheduleStore) Delete(_ context.Context, name string, uid types.UID, resourceVersion string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.deleteErr != nil {
		return s.deleteErr
	}
	cur, ok := s.items[name]
	if !ok || uid == "" || resourceVersion == "" || uid != cur.GetUID() || resourceVersion != cur.GetResourceVersion() {
		return errConflict
	}
	delete(s.items, name)
	s.writes = append(s.writes, "delete "+name)
	return nil
}

func (s *fakeScheduleStore) reads() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.nreads
}

func bumpVersion(v string) string {
	n := 0
	_, _ = fmt.Sscan(v, &n)
	return fmt.Sprint(n + 1)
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
		"metadata": map[string]any{"name": name, "namespace": "ns", "uid": "uid-" + name, "resourceVersion": "1", "generation": int64(1)},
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

var otherScheduleRequester = TaskRequester{Backend: "discord", Subject: "hmac:ffffffffffffffffffffffffffffffff"}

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
		schedule("mine", &mine, false), schedule("theirs", &otherScheduleRequester, false),
		schedule("builtin", &mine, true), schedule("nobodys", nil, false))

	if ans := r.call(t, r.pod, "list", ""); ans.Code != lib.ScheduleCodeOK || !strings.Contains(string(ans.Result), `"mine"`) ||
		strings.Contains(string(ans.Result), "theirs") || strings.Contains(string(ans.Result), "builtin") || strings.Contains(string(ans.Result), "nobodys") {
		t.Fatalf("list = %+v (%s), want only mine", ans, ans.Result)
	}
	for _, action := range []string{"get", "history", "pause", "resume"} {
		if ans := r.call(t, r.pod, action, "mine"); ans.Code != lib.ScheduleCodeOK {
			t.Errorf("%s mine = %+v, want ok", action, ans)
		}
	}
	got, _ := r.store.Get(context.Background(), "mine")
	if tok := got.GetAnnotations()[agentScheduleRunNowAnnotation]; tok != "" {
		t.Error("a served action set a run-now token")
	}
	if suspend, _, _ := unstructured.NestedBool(got.Object, "spec", "suspend"); suspend {
		t.Error("resume left the schedule suspended")
	}
	if got.GetAnnotations()[agentScheduleCreatedBySubjectAnnotation] != mine.Subject {
		t.Error("a write changed the creator annotation")
	}
	for _, name := range []string{"theirs", "builtin", "nobodys", "missing"} {
		for _, action := range []string{"get", "history", "pause", "resume", "delete"} {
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

// Create and update are refused, and write nothing, while this gateway
// can't put a change to the person to confirm (the rig registers no
// schedule proposals and knows no creator policy uid).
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
					rec.Tasks[i].Requester = &otherScheduleRequester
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
	items = append(items, *schedule("theirs", &otherScheduleRequester, false), *schedule("builtin", &mine, true))
	if r := scheduleCapRefusal(items, mine); r != "" {
		t.Fatalf("one under the cap = %q", r)
	}
	items = append(items, *schedule("last", &mine, false))
	r := scheduleCapRefusal(items, mine)
	if !strings.Contains(r, fmt.Sprint(ScheduleCapPerRequester)) {
		t.Fatalf("at the cap = %q, want the limit named", r)
	}
}

// waitForScheduleAskReady probes the gateway's schedule ask subscription until
// it answers an ask with ScheduleCodeOK. Each attempt uses a unique reply
// subject so a delayed answer from an earlier probe cannot satisfy a later
// attempt while that earlier probe's slot is still held.
func waitForScheduleAskReady(t *testing.T, nc *nats.Conn, pod string, ask []byte) {
	t.Helper()
	var lastAns lib.ScheduleAnswer
	var lastErr error
	attempt := 0
	if !pollUntil(func() bool {
		attempt++
		reply := lib.ScheduleReplySubject(fmt.Sprintf("ready-%d", attempt))
		sub, err := nc.SubscribeSync(reply)
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = sub.Unsubscribe() }()
		if err := nc.PublishRequest(lib.ScheduleAskSubject(pod), reply, ask); err != nil {
			lastErr = err
			return false
		}
		m, err := sub.NextMsg(scheduleProbeTimeout)
		if err != nil {
			lastErr = err
			return false
		}
		var ans lib.ScheduleAnswer
		if err := json.Unmarshal(m.Data, &ans); err != nil {
			lastErr = err
			return false
		}
		lastAns, lastErr = ans, nil
		return ans.Code == lib.ScheduleCodeOK
	}) {
		t.Fatalf("timed out waiting for the gateway's schedule ask subscription (attempts=%d, last answer=%+v, last err=%v)", attempt, lastAns, lastErr)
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
	waitForScheduleAskReady(t, nc, r.pod, ask)
}

// An ask from a pod whose last ask is still being handled is answered at
// once, as not available with a line saying so, never dropped: nothing on
// the schedule path asks again, so a dropped ask would hang its caller for
// the relay's whole timeout.
func TestScheduleAsk_ASecondAskWhileTheFirstIsInHandIsAnsweredNotDropped(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-busy", "chat-otter-0217", schedule("mine", &mine, false))
	nc, err := nats.Connect(r.url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	ask, _ := json.Marshal(lib.ScheduleAsk{Credential: r.token, Action: "list"})
	answerOn := func(reply string) *nats.Subscription {
		sub, err := nc.SubscribeSync(reply)
		if err != nil {
			t.Fatal(err)
		}
		return sub
	}
	waitForScheduleAskReady(t, nc, r.pod, ask)

	gate := make(chan struct{})
	r.store.mu.Lock()
	r.store.listGate = gate
	before := r.store.nlists
	r.store.mu.Unlock()
	first, second := answerOn(lib.ScheduleReplySubject("first")), answerOn(lib.ScheduleReplySubject("second"))
	if err := nc.PublishRequest(lib.ScheduleAskSubject(r.pod), lib.ScheduleReplySubject("first"), ask); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the first ask in hand", func() bool {
		r.store.mu.Lock()
		defer r.store.mu.Unlock()
		return r.store.nlists > before
	})
	if err := nc.PublishRequest(lib.ScheduleAskSubject(r.pod), lib.ScheduleReplySubject("second"), ask); err != nil {
		t.Fatal(err)
	}
	m, err := second.NextMsg(10 * time.Second)
	if err != nil {
		t.Fatalf("the second ask got no answer while the first was in hand: %v", err)
	}
	var ans lib.ScheduleAnswer
	if err := json.Unmarshal(m.Data, &ans); err != nil || ans.Code != lib.ScheduleCodeNotAvailable || ans.Text != scheduleAskBusyText {
		t.Fatalf("second ask = %+v (%v), want not available, %q", ans, err, scheduleAskBusyText)
	}
	close(gate)
	m, err = first.NextMsg(10 * time.Second)
	if err != nil {
		t.Fatalf("the first ask got no answer: %v", err)
	}
	if err := json.Unmarshal(m.Data, &ans); err != nil || ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("first ask = %+v (%v), want ok", ans, err)
	}
}

// respondScheduleAsk releases the pod's in-flight slot before invoking respond,
// and its deferred fallback does not release a second time or steal a slot
// re-acquired while respond is running.
func TestScheduleAsk_SlotIsReleasedBeforeRespondPublishes(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-release", "chat-otter-0219", schedule("mine", &mine, false))
	ask, err := json.Marshal(lib.ScheduleAsk{Credential: r.token, Action: "list"})
	if err != nil {
		t.Fatal(err)
	}

	inFlight := newSessionCredentialAsks(1)
	if !inFlight.take(r.pod) {
		t.Fatal("initial slot acquisition failed")
	}

	responded := false
	r.g.respondScheduleAsk(inFlight, r.pod, func() lib.ScheduleAnswer {
		return r.g.handleScheduleAsk(context.Background(), r.pod, ask)
	}, func(data []byte) error {
		responded = true
		var ans lib.ScheduleAnswer
		if err := json.Unmarshal(data, &ans); err != nil || ans.Code != lib.ScheduleCodeOK {
			t.Fatalf("respond payload = %+v (%v), want ok", ans, err)
		}
		// Simulate a second ask arriving as soon as respond publishes: the slot
		// must already be free here. Keep it held across return to verify defer
		// release() does not steal it.
		if !inFlight.take(r.pod) {
			t.Fatal("slot was still held when respond ran")
		}
		return nil
	})
	if !responded {
		t.Fatal("respond callback was not called")
	}
	if inFlight.take(r.pod) {
		t.Fatal("defer release() stole the slot re-acquired during respond")
	}
	inFlight.release(r.pod)
	if !inFlight.take(r.pod) {
		t.Fatal("slot was not reusable after releasing the re-acquired slot")
	}
	inFlight.release(r.pod)
}

// Sequential asks from the same pod sent immediately after reading each reply
// are never turned away as busy: the gateway releases the pod's in-flight slot
// before publishing the reply.
func TestScheduleAsk_SequentialAsksAfterReplyAreNotRejectedAsBusy(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-seq", "chat-otter-0218", schedule("mine", &mine, false))
	nc, err := nats.Connect(r.url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	ask, err := json.Marshal(lib.ScheduleAsk{Credential: r.token, Action: "list"})
	if err != nil {
		t.Fatal(err)
	}
	waitForScheduleAskReady(t, nc, r.pod, ask)

	reply := lib.ScheduleReplySubject("seq")
	sub, err := nc.SubscribeSync(reply)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	for i := range scheduleSequentialAsks {
		if err := nc.PublishRequest(lib.ScheduleAskSubject(r.pod), reply, ask); err != nil {
			t.Fatal(err)
		}
		m, err := sub.NextMsg(scheduleReplyTimeout)
		if err != nil {
			t.Fatalf("sequential ask %d got no answer: %v", i, err)
		}
		var ans lib.ScheduleAnswer
		if err := json.Unmarshal(m.Data, &ans); err != nil || ans.Code != lib.ScheduleCodeOK {
			t.Fatalf("sequential ask %d = %+v (%v), want ok", i, ans, err)
		}
	}
}

// Run asks for one run now: on the person's own schedule it writes the
// run-now annotation alone (the change the creator policy admits from the
// listed gateway), over the resourceVersion it read. Another person's
// schedule, a built-in and a missing name all answer the one not-yours line
// and write nothing.
func TestScheduleAsk_RunWritesTheRunNowAnnotationAlone(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	theirs := TaskRequester{Backend: "discord", Subject: "hmac:" + strings.Repeat("e", 32)}
	own := firing(liveOwnSchedule("mine", mine))
	own.SetLabels(map[string]string{"keep": "label"})
	ann := own.GetAnnotations()
	ann["keep"] = "annotation"
	own.SetAnnotations(ann)
	r := startScheduleRig(t, "discord:g1/t-sched-run", "chat-otter-0208", own, schedule("theirs", &theirs, false), schedule("builtin", &mine, true))
	r.g.cfg.CreatorPolicyUID = testCreatorPolicyUID
	before := r.store.items["mine"].DeepCopy()

	ans := r.call(t, r.pod, "run", "mine")
	if ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("run mine = %+v, want ok", ans)
	}
	after := r.store.items["mine"]
	token := after.GetAnnotations()[agentScheduleRunNowAnnotation]
	if !strings.HasPrefix(token, "chat-") {
		t.Fatalf("run-now = %q, want a fresh chat- token", token)
	}
	// Everything but the run-now annotation is as it was.
	gotAnn := after.GetAnnotations()
	delete(gotAnn, agentScheduleRunNowAnnotation)
	if !equality.Semantic.DeepEqual(gotAnn, before.GetAnnotations()) {
		t.Fatalf("run changed other annotations: %v, was %v", gotAnn, before.GetAnnotations())
	}
	if !equality.Semantic.DeepEqual(after.GetLabels(), before.GetLabels()) {
		t.Fatalf("run changed labels: %v, was %v", after.GetLabels(), before.GetLabels())
	}
	if !equality.Semantic.DeepEqual(after.Object["spec"], before.Object["spec"]) {
		t.Fatalf("run changed the spec: %v, was %v", after.Object["spec"], before.Object["spec"])
	}
	// A second run asks for a second run: a different token.
	if ans := r.call(t, r.pod, "run", "mine"); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("second run = %+v", ans)
	}
	if next := r.store.items["mine"].GetAnnotations()[agentScheduleRunNowAnnotation]; next == token {
		t.Fatalf("the second run repeated the token %q", token)
	}
	writes := len(r.store.written())
	for _, name := range []string{"theirs", "builtin", "missing"} {
		if ans := r.call(t, r.pod, "run", name); ans.Code != lib.ScheduleCodeNotFound || ans.Text != scheduleNotYoursText {
			t.Fatalf("run %q = %+v, want not yours", name, ans)
		}
	}
	if got := len(r.store.written()); got != writes {
		t.Fatalf("run on another's, a built-in or a missing schedule wrote %v", r.store.written()[writes:])
	}
}

// A run still in flight, inside its deadline plus the operator's grace
// before it settles the run Lost, is answered with the run's start and task,
// and nothing is written; once past both, run asks for a new one.
func TestScheduleAsk_RunWhileARunIsInFlightWritesNothing(t *testing.T) {
	now := time.Date(2026, 12, 16, 10, 0, 0, 0, time.UTC)
	prev := scheduleNow
	scheduleNow = func() time.Time { return now }
	t.Cleanup(func() { scheduleNow = prev })

	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	busy := liveOwnSchedule("busy", mine)
	busy.Object["status"] = map[string]any{
		"activeTaskID":              "task-123",
		"activeTaskStartedAt":       now.Add(-10 * time.Minute).Format(time.RFC3339),
		"activeTaskDeadlineSeconds": int64(3600),
	}
	// Past its deadline, inside the grace: the operator still holds it in
	// activeTaskID and would swallow a run-now.
	graced := liveOwnSchedule("graced", mine)
	graced.Object["status"] = map[string]any{
		"activeTaskID":              "task-graced",
		"activeTaskStartedAt":       now.Add(-time.Hour - scheduleRunLostGrace + time.Minute).Format(time.RFC3339),
		"activeTaskDeadlineSeconds": int64(3600),
	}
	stale := liveOwnSchedule("stale", mine)
	stale.Object["status"] = map[string]any{
		"activeTaskID":              "task-old",
		"activeTaskStartedAt":       now.Add(-time.Hour - scheduleRunLostGrace - time.Minute).Format(time.RFC3339),
		"activeTaskDeadlineSeconds": int64(3600),
	}
	r := startScheduleRig(t, "discord:g1/t-sched-run-busy", "chat-otter-0209", firing(busy), firing(graced), firing(stale))
	r.g.cfg.CreatorPolicyUID = testCreatorPolicyUID

	ans := r.call(t, r.pod, "run", "busy")
	want := scheduleRunActiveText("busy", "task-123", now.Add(-10*time.Minute))
	if ans.Code != lib.ScheduleCodeRefused || ans.Text != want {
		t.Fatalf("run busy = %+v, want %q", ans, want)
	}
	if !strings.Contains(ans.Text, "task-123") || !strings.Contains(ans.Text, "already going") {
		t.Fatalf("the answer doesn't name the run in flight: %q", ans.Text)
	}
	if w := r.store.written(); len(w) != 0 {
		t.Fatalf("run while a run is in flight wrote %v", w)
	}
	if ans := r.call(t, r.pod, "run", "graced"); ans.Code != lib.ScheduleCodeRefused || !strings.Contains(ans.Text, "task-graced") {
		t.Fatalf("run past the deadline but inside the operator's grace = %+v, want the run in flight", ans)
	}
	if w := r.store.written(); len(w) != 0 {
		t.Fatalf("run inside the grace wrote %v", w)
	}
	if ans := r.call(t, r.pod, "run", "stale"); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("run past the deadline and the grace = %+v, want ok", ans)
	}
}

// acceptedCondition sets u's Accepted condition as the operator writes it.
func acceptedCondition(u *unstructured.Unstructured, reason string, observedGeneration int64) {
	u.Object["status"] = map[string]any{"conditions": []any{map[string]any{
		"type": scheduleConditionAccepted, "status": "False", "reason": reason, "observedGeneration": observedGeneration,
	}}}
}

// firing marks u as a schedule the operator fires on a run-now: Accepted
// True at its current generation, as an operator that runs user schedules
// (#5624's fire path) would write. Other status fields stay.
func firing(u *unstructured.Unstructured) *unstructured.Unstructured {
	status, _ := u.Object["status"].(map[string]any)
	if status == nil {
		status = map[string]any{}
	}
	status["conditions"] = []any{map[string]any{
		"type": scheduleConditionAccepted, "status": "True", "reason": "Accepted", "observedGeneration": u.GetGeneration(),
	}}
	u.Object["status"] = status
	return u
}

// Run on a schedule the operator wouldn't fire on is refused with why and
// what to do, and writes nothing: the operator would record the run-now as
// handled and start no run. That covers a schedule it doesn't admit, one it
// admits while this release fires no user schedule (UserSchedulesDeferred),
// and one it hasn't read as it is yet. Only Accepted True at the current
// spec is asked for.
func TestScheduleAsk_RunOnAScheduleTheOperatorDoesNotAdmitWritesNothing(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	unstamped := schedule("unstamped", &mine, false) // no created-under-policy
	refused := map[string]string{
		"adopt":   scheduleReasonNeedsAdoption,
		"noprof":  scheduleReasonProfileNotFound,
		"limit":   scheduleReasonUserLimitExceeded,
		"nopol":   scheduleReasonPolicyMissing,
		"badcron": "InvalidSchedule",
	}
	items := []*unstructured.Unstructured{unstamped}
	for name, reason := range refused {
		u := liveOwnSchedule(name, mine)
		acceptedCondition(u, reason, 1)
		items = append(items, u)
	}
	// Admitted by this release's operator, which fires no user schedule
	// until #5624's fire path: the operator would record the run-now as
	// handled and start nothing.
	deferred := liveOwnSchedule("deferred", mine)
	acceptedCondition(deferred, scheduleReasonUserAdmitted, 1)
	unread := liveOwnSchedule("unread", mine) // no status yet
	earlier := liveOwnSchedule("earlier", mine)
	earlier.SetGeneration(2)
	firing(earlier)
	earlier.Object["status"].(map[string]any)["conditions"].([]any)[0].(map[string]any)["observedGeneration"] = int64(1) // read at an earlier spec
	fires := firing(liveOwnSchedule("fires", mine))
	items = append(items, deferred, unread, earlier, fires)
	r := startScheduleRig(t, "discord:g1/t-sched-run-admit", "chat-otter-0212", items...)

	// Without the creator policy's uid nothing can be judged.
	if ans := r.call(t, r.pod, "run", "fires"); ans.Code != lib.ScheduleCodeNotAvailable {
		t.Fatalf("run with no creator policy uid = %+v, want not available", ans)
	}
	r.g.cfg.CreatorPolicyUID = testCreatorPolicyUID
	if ans := r.call(t, r.pod, "run", "unstamped"); ans.Code != lib.ScheduleCodeRefused || !strings.Contains(ans.Text, "delete it and create it again") {
		t.Fatalf("run on a schedule stamped under no live policy = %+v, want refused", ans)
	}
	for name, reason := range refused {
		ans := r.call(t, r.pod, "run", name)
		if ans.Code != lib.ScheduleCodeRefused || !strings.Contains(ans.Text, "ask for a run") && !strings.Contains(ans.Text, "administrator") {
			t.Errorf("run on a schedule reading %s = %+v, want refused with what to do", reason, ans)
		}
	}
	if ans := r.call(t, r.pod, "run", "deferred"); ans.Code != lib.ScheduleCodeRefused || !strings.Contains(ans.Text, "don't run yet in this release") {
		t.Errorf("run on an admitted user schedule this release doesn't fire = %+v, want refused", ans)
	}
	for _, name := range []string{"unread", "earlier"} {
		if ans := r.call(t, r.pod, "run", name); ans.Code != lib.ScheduleCodeRefused || ans.Text != scheduleRunUnreadText {
			t.Errorf("run %s, which the operator hasn't read as it is = %+v, want refused", name, ans)
		}
	}
	if w := r.store.written(); len(w) != 0 {
		t.Fatalf("run on a schedule the operator wouldn't fire wrote %v", w)
	}
	if ans := r.call(t, r.pod, "run", "fires"); ans.Code != lib.ScheduleCodeOK {
		t.Errorf("run on a schedule the operator fires = %+v, want ok", ans)
	}
}

// A failed store call is logged with the action, the schedule and the
// error, so an RBAC refusal, an admission refusal and a conflict can be
// told apart; the person still gets the one not-available line.
func TestScheduleAsk_StoreErrorsAreLogged(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-errlog", "chat-otter-0213", firing(liveOwnSchedule("mine", mine)))
	r.g.cfg.CreatorPolicyUID = testCreatorPolicyUID
	r.store.listErr = errors.New("list-denied-403")
	r.store.deleteErr = errors.New("delete-denied-vap")
	r.store.updateErr = errors.New("update-conflict-409")
	cases := []struct{ action, line, err string }{
		{"list", "schedule list failed", "list-denied-403"},
		{"delete", "schedule delete failed", "delete-denied-vap"},
		{"run", "schedule run-now write failed", "update-conflict-409"},
		{"pause", "schedule suspend write failed", "update-conflict-409"},
		{"resume", "schedule suspend write failed", "update-conflict-409"},
	}
	for _, c := range cases {
		if ans := r.call(t, r.pod, c.action, "mine"); ans.Code != lib.ScheduleCodeNotAvailable {
			t.Fatalf("%s with a failing store = %+v, want not available", c.action, ans)
		}
		waitFor(t, c.action+"'s log line", loggedContaining(r.rig, c.line, "action="+c.action, c.err))
	}
}

// A failed read of the named schedule is logged and answered as unreadable
// for every action that reads one, not as a schedule that isn't the
// person's; a missing schedule still gets the not-yours answer.
func TestScheduleAsk_AFailedReadIsLoggedAndToldApartFromAMissingSchedule(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-readerr", "chat-otter-0216", firing(liveOwnSchedule("mine", mine)))
	r.g.cfg.CreatorPolicyUID = testCreatorPolicyUID
	if ans := r.call(t, r.pod, "get", "nobody-has-this"); ans.Code != lib.ScheduleCodeNotFound || ans.Text != scheduleNotYoursText {
		t.Fatalf("get of a missing schedule = %+v, want the not-yours answer", ans)
	}
	r.store.mu.Lock()
	r.store.failGet = true
	r.store.mu.Unlock()
	for _, action := range []string{"get", "history", "run", "pause", "resume", "delete"} {
		ans := r.call(t, r.pod, action, "mine")
		if ans.Code != lib.ScheduleCodeNotAvailable || !strings.Contains(ans.Text, "could not be read") || ans.Text == scheduleNotYoursText {
			t.Fatalf("%s over an unreadable schedule = %+v, want not available, could not be read", action, ans)
		}
		waitFor(t, action+"'s read failure", loggedContaining(r.rig, "schedule read failed", "action="+action, "unreadable"))
	}
}

// An unusable credential lifetime ceiling refuses every schedule ask, as
// the session credential mint does, rather than verifying against the
// default.
func TestScheduleAsk_AnUnusableLifetimeCeilingRefusesEveryCredential(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-ceiling", "chat-otter-0214", liveOwnSchedule("mine", mine))
	if ans := r.call(t, r.pod, "list", ""); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("list with a usable ceiling = %+v", ans)
	}
	r.g.cfg.TaskCredentialMaxLifetimeInvalid = errors.New("bad ceiling")
	if ans := r.call(t, r.pod, "list", ""); ans.Code != lib.ScheduleCodeRefused {
		t.Fatalf("list with an unusable ceiling = %+v, want refused", ans)
	}
	waitFor(t, "the log line", loggedContaining(r.rig, "credential doesn't verify", "bad ceiling"))
	r.g.cfg.TaskCredentialMaxLifetimeInvalid = nil
	r.g.cfg.TaskCredentialMaxLifetime = -time.Hour
	if ans := r.call(t, r.pod, "list", ""); ans.Code != lib.ScheduleCodeRefused {
		t.Fatalf("list with a negative ceiling = %+v, want refused", ans)
	}
}

// taskCredRig is a gateway trusting a task-signing key, with a person's live
// task on pod (the registry holds it with its requester), and a claims-only
// task credential for it as the dispatcher mints one.
type taskCredRig struct {
	*scheduleRig
	signer taskcred.Claims
	kp     interface {
		PublicKey() (string, error)
	}
	mint func(t *testing.T, c taskcred.Claims) string
}

func startTaskCredScheduleRig(t *testing.T, key, pod string, items ...*unstructured.Unstructured) *taskCredRig {
	t.Helper()
	kp, err := taskcred.NewSigningKey()
	if err != nil {
		t.Fatal(err)
	}
	pub, err := kp.PublicKey()
	if err != nil {
		t.Fatal(err)
	}
	c := startCredRig(t, func(cfg *Config) { cfg.TaskSigningPublicKeys = []string{pub} })
	rec := c.liveSessionRecord(t, key, pod)
	taskID, _ := c.submitTurn(t, rec, humanSessionTurn())
	store := newFakeScheduleStore(items...)
	c.g.scheduleStore = store
	claims := taskcred.Claims{
		Task: taskID, Profile: "chat", Tier: "read", Pod: pod, PodUID: credPodUID,
		Audience: taskcred.AudienceCredentialProxy, Expires: time.Now().Add(10 * time.Minute),
		Requester: &taskcred.Requester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}, Interactive: true,
	}
	mint := func(t *testing.T, c taskcred.Claims) string {
		t.Helper()
		tok, err := taskcred.Mint(kp, c)
		if err != nil {
			t.Fatalf("Mint: %v", err)
		}
		return tok
	}
	r := &scheduleRig{credRig: c, key: key, pod: pod, task: taskID, claims: claims, store: store}
	r.token = mint(t, claims)
	return &taskCredRig{scheduleRig: r, signer: claims, kp: kp, mint: mint}
}

// A dispatcher's claims-only task credential is served only while its task
// is live in the gateway's own records, for its own requester and pod.
func TestScheduleAsk_ATaskCredentialIsServedOnlyForItsLiveTask(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startTaskCredScheduleRig(t, "discord:g1/t-sched-task-live", "chat-otter-0301", schedule("mine", &mine, false))
	if ans := r.call(t, r.pod, "pause", "mine"); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("a live task's credential = %+v, want ok", ans)
	}

	for _, c := range []struct {
		name   string
		change func(*SessionRecord, string)
	}{
		{"terminal", func(rec *SessionRecord, task string) {
			for i := range rec.Tasks {
				if rec.Tasks[i].ID == task {
					rec.Tasks[i].TerminalObserved = true
				}
			}
		}},
		{"canceled", func(rec *SessionRecord, task string) {
			for i := range rec.Tasks {
				if rec.Tasks[i].ID == task {
					rec.Tasks[i].Canceled = true
				}
			}
		}},
		{"another requester", func(rec *SessionRecord, task string) {
			for i := range rec.Tasks {
				if rec.Tasks[i].ID == task {
					rec.Tasks[i].Requester = &otherScheduleRequester
				}
			}
		}},
	} {
		t.Run(c.name, func(t *testing.T) {
			t.Parallel()
			r := startTaskCredScheduleRig(t, "discord:g1/t-sched-task-"+strings.ReplaceAll(c.name, " ", "-"), "chat-otter-0302", schedule("mine", &mine, false))
			rec, err := r.g.reg.Get(context.Background(), r.key)
			if err != nil || rec == nil {
				t.Fatalf("record %+v %v", rec, err)
			}
			c.change(rec, r.task)
			if err := r.g.reg.Put(context.Background(), rec); err != nil {
				t.Fatal(err)
			}
			if ans := r.call(t, r.pod, "pause", "mine"); ans.Code != lib.ScheduleCodeRefused {
				t.Fatalf("= %+v, want refused", ans)
			}
			if w := r.store.written(); len(w) != 0 {
				t.Fatalf("a refused ask wrote %v", w)
			}
		})
	}

	t.Run("unknown task", func(t *testing.T) {
		t.Parallel()
		r := startTaskCredScheduleRig(t, "discord:g1/t-sched-task-unknown", "chat-otter-0303", schedule("mine", &mine, false))
		c := r.signer
		c.Task = "task-nobody-knows"
		r.token = r.mint(t, c)
		if ans := r.call(t, r.pod, "pause", "mine"); ans.Code != lib.ScheduleCodeRefused {
			t.Fatalf("= %+v, want refused", ans)
		}
	})
	t.Run("another pod", func(t *testing.T) {
		t.Parallel()
		r := startTaskCredScheduleRig(t, "discord:g1/t-sched-task-pod", "chat-otter-0304", schedule("mine", &mine, false))
		if ans := r.call(t, "chat-otter-9998", "pause", "mine"); ans.Code != lib.ScheduleCodeRefused {
			t.Fatalf("= %+v, want refused", ans)
		}
	})
	t.Run("signed by a key the gateway doesn't trust", func(t *testing.T) {
		t.Parallel()
		r := startTaskCredScheduleRig(t, "discord:g1/t-sched-task-key", "chat-otter-0305", schedule("mine", &mine, false))
		other, err := taskcred.NewSigningKey()
		if err != nil {
			t.Fatal(err)
		}
		tok, err := taskcred.Mint(other, r.signer)
		if err != nil {
			t.Fatal(err)
		}
		r.token = tok
		if ans := r.call(t, r.pod, "pause", "mine"); ans.Code != lib.ScheduleCodeRefused {
			t.Fatalf("= %+v, want refused", ans)
		}
	})
	t.Run("the session key presented as a task key", func(t *testing.T) {
		t.Parallel()
		r := startTaskCredScheduleRig(t, "discord:g1/t-sched-task-sesskey", "chat-otter-0306", schedule("mine", &mine, false))
		seed, err := os.ReadFile(r.seed)
		if err != nil {
			t.Fatal(err)
		}
		skp, err := taskcred.ParseSigningKey(bytes.TrimSpace(seed))
		if err != nil {
			t.Fatal(err)
		}
		if tok, err := taskcred.Mint(skp, r.signer); err == nil {
			r.token = tok
			if ans := r.call(t, r.pod, "pause", "mine"); ans.Code == lib.ScheduleCodeOK {
				t.Fatalf("a task-shaped credential signed with the session key was served: %+v", ans)
			}
		}
	})
}

// With the run claims' switch off the gateway serves nothing, whatever the
// credential.
func TestScheduleAsk_TheRunClaimsSwitchOffServesNothing(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-switch", "chat-otter-0209", schedule("mine", &mine, false))
	r.g.cfg.MintRunClaims = false
	if ans := r.call(t, r.pod, "pause", "mine"); ans.Code != lib.ScheduleCodeNotAvailable {
		t.Fatalf("switch off = %+v, want not available", ans)
	}
	if w := r.store.written(); len(w) != 0 {
		t.Fatalf("switch off wrote %v", w)
	}
}

// A session credential is served only for the record's active turn and its
// own session pod.
func TestScheduleAsk_ASessionCredentialNeedsItsActiveTurnAndItsPod(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	for name, change := range map[string]func(*SessionRecord){
		"another active turn": func(rec *SessionRecord) { rec.ActiveTask.TaskID = "task-another-turn" },
		"another session pod": func(rec *SessionRecord) { rec.PodName = "chat-otter-0888" },
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			r := startScheduleRig(t, "discord:g1/t-sched-active-"+strings.ReplaceAll(name, " ", "-"), "chat-otter-0210", schedule("mine", &mine, false))
			rec, err := r.g.reg.Get(context.Background(), r.key)
			if err != nil || rec == nil || rec.ActiveTask == nil {
				t.Fatalf("record %+v %v", rec, err)
			}
			change(rec)
			if err := r.g.reg.Put(context.Background(), rec); err != nil {
				t.Fatal(err)
			}
			if ans := r.call(t, r.pod, "pause", "mine"); ans.Code != lib.ScheduleCodeRefused {
				t.Fatalf("= %+v, want refused", ans)
			}
		})
	}
}

// Either built-in mark alone keeps a schedule out of a person's reach.
func TestScheduleIsBuiltin_EitherMarkAlone(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	labelOnly := schedule("label-only", &mine, false)
	labelOnly.SetLabels(map[string]string{agentScheduleOriginLabel: lib.TriggerOriginBuiltin})
	ownerOnly := schedule("owner-only", &mine, false)
	ctrl := true
	ownerOnly.SetOwnerReferences([]metav1.OwnerReference{{APIVersion: agentScheduleOwnerAPIGroup + "/v1alpha1", Kind: agentScheduleOwnerKind, Name: "pa", UID: "pa", Controller: &ctrl}})
	for _, u := range []*unstructured.Unstructured{labelOnly, ownerOnly} {
		if !scheduleIsBuiltin(u) {
			t.Errorf("%s isn't read as built-in", u.GetName())
		}
		if scheduleOwnedBy(u, mine) {
			t.Errorf("%s is read as the person's own", u.GetName())
		}
	}
	if scheduleIsBuiltin(schedule("user", &mine, false)) {
		t.Error("a plain user schedule is read as built-in")
	}
}

// Pause and delete carry the schedule as read: a change in between (a newer
// resourceVersion, or a schedule deleted and created again under the name)
// makes the write fail rather than land on the newer object.
func TestScheduleAsk_AWriteOnAScheduleThatChangedFails(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startScheduleRig(t, "discord:g1/t-sched-stale", "chat-otter-0211", schedule("mine", &mine, false))
	ctx := context.Background()

	// The store answers Get with the schedule as read, then a writer bumps it.
	store := &raceStore{fakeScheduleStore: r.store}
	r.g.scheduleStore = store
	for _, action := range []string{"pause", "delete"} {
		store.bumpAfterGet = true
		if ans := r.call(t, r.pod, action, "mine"); ans.Code == lib.ScheduleCodeOK {
			t.Errorf("%s on a schedule that changed after it was read = %+v, want refused", action, ans)
		}
	}
	// Recreated under the same name: another uid.
	store.bumpAfterGet = false
	store.recreateAfterGet = true
	if ans := r.call(t, r.pod, "delete", "mine"); ans.Code == lib.ScheduleCodeOK {
		t.Errorf("delete of a schedule recreated after it was read = %+v, want refused", ans)
	}
	if u, _ := r.store.Get(ctx, "mine"); u == nil {
		t.Fatal("the newer schedule was deleted")
	}
}

// raceStore changes the stored schedule right after a Get returns it.
type raceStore struct {
	*fakeScheduleStore
	bumpAfterGet, recreateAfterGet bool
}

func (s *raceStore) Get(ctx context.Context, name string) (*unstructured.Unstructured, error) {
	u, err := s.fakeScheduleStore.Get(ctx, name)
	if err != nil {
		return nil, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	cur := s.items[name]
	switch {
	case s.bumpAfterGet:
		cur.SetResourceVersion(bumpVersion(cur.GetResourceVersion()))
	case s.recreateAfterGet:
		cur.SetUID(types.UID(string(cur.GetUID()) + "-again"))
	}
	return u, nil
}

// The store the gateway writes through deletes with both preconditions, so
// the API server refuses a delete of a schedule that changed after it was read.
func TestDynamicScheduleStore_DeleteCarriesUIDAndResourceVersion(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	u := schedule("mine", &mine, false)
	scheme := runtime.NewScheme()
	client := dynamicfake.NewSimpleDynamicClientWithCustomListKinds(scheme,
		map[schema.GroupVersionResource]string{agentScheduleGVR: "AgentScheduleList"}, u)
	store := newDynamicScheduleStore(client, "ns")
	if err := store.Delete(context.Background(), "mine", "uid-mine", "1"); err != nil {
		t.Fatal(err)
	}
	var del k8stesting.DeleteActionImpl
	found := false
	for _, a := range client.Actions() {
		if d, ok := a.(k8stesting.DeleteActionImpl); ok {
			del, found = d, true
		}
	}
	if !found {
		t.Fatal("no delete was sent")
	}
	p := del.GetDeleteOptions().Preconditions
	if p == nil || p.UID == nil || *p.UID != "uid-mine" || p.ResourceVersion == nil || *p.ResourceVersion != "1" {
		t.Fatalf("delete preconditions = %+v, want the uid and resourceVersion as read", p)
	}
}

// The session-signing public key is derived once per version of the seed
// file, and again after the file is swapped.
func TestSessionPubCache_DerivesOncePerSeedVersion(t *testing.T) {
	t.Parallel()
	path := filepath.Join(t.TempDir(), "seed")
	first := writeSessionSeed(t, path)
	var c sessionPubCache
	for i := 0; i < 3; i++ {
		got, err := c.get(path)
		if err != nil || got != first {
			t.Fatalf("get = %q, %v; want %q", got, err, first)
		}
	}
	// A rotated seed (a new file, a later modification time) gives the new key.
	cachedMod := c.modTime
	second := writeSessionSeed(t, path)
	if err := os.Chtimes(path, cachedMod.Add(time.Second), cachedMod.Add(time.Second)); err != nil {
		t.Fatal(err)
	}
	if got, err := c.get(path); err != nil || got != second {
		t.Fatalf("after a rotation get = %q, %v; want the new key %q", got, err, second)
	}
}

// TestUnparsedTaskSigningKeysAreLoggedWithoutTheirValue: a set but unusable
// A2A_TASK_SIGNING_PUBLIC_KEYS loses the task-credential path (it fails
// closed), so the writer says so when it starts serving schedule asks. The
// parse error quotes the value, so the line names the variable alone.
func TestUnparsedTaskSigningKeysAreLoggedWithoutTheirValue(t *testing.T) {
	const value = "CNOTAKEYVALUE"
	c := startCredRig(t, func(cfg *Config) {
		cfg.TaskSigningPublicKeysInvalid = errors.New(`"` + value + `" is not a task-signing public key (C...)`)
	})
	waitFor(t, "the log line", loggedContaining(c.rig, "task-signing public keys didn't parse", EnvTaskSigningPublicKeys))
	if strings.Contains(c.rig.logs.String(), value) {
		t.Fatal("the log quotes the variable's value")
	}
}

// TestParsedTaskSigningKeysLogNothing: with keys that parse, or none set,
// the writer logs no such line.
func TestParsedTaskSigningKeysLogNothing(t *testing.T) {
	c := startCredRig(t, nil)
	c.g.warnTaskSigningKeysInvalid()
	if strings.Contains(c.rig.logs.String(), "task-signing public keys didn't parse") {
		t.Fatal("a gateway with no unparsed keys logged that they didn't parse")
	}
}
