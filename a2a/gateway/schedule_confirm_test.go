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

	"github.com/gke-labs/kube-agents/a2a/lib"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
)

const testCreatorPolicyUID = "policy-uid-live"

// startConfirmScheduleRig is a schedule rig whose gateway knows the creator
// policy's uid and has the schedule kind registered, as the elected gateway
// does while it serves the asks.
func startConfirmScheduleRig(t *testing.T, key, pod string, items ...*unstructured.Unstructured) *scheduleRig {
	t.Helper()
	r := startScheduleRig(t, key, pod, items...)
	r.g.cfg.CreatorPolicyUID = testCreatorPolicyUID
	ctx, cancel := context.WithCancel(context.Background())
	done := r.g.registerScheduleProposals(ctx)
	t.Cleanup(func() {
		cancel()
		waitScheduleUnregister(t, done)
	})
	return r
}

func waitScheduleUnregister(t *testing.T, done <-chan struct{}) {
	t.Helper()
	timer := time.NewTimer(pollUntilTimeoutFor())
	defer timer.Stop()
	select {
	case <-done:
	case <-timer.C:
		t.Fatal("schedule-proposal unregister goroutine did not finish")
	}
}

func (r *scheduleRig) callWith(t *testing.T, action string, args map[string]any) lib.ScheduleAnswer {
	t.Helper()
	raw, _ := json.Marshal(args)
	data, err := json.Marshal(lib.ScheduleAsk{Credential: r.token, Action: action, Arguments: raw})
	if err != nil {
		t.Fatal(err)
	}
	return r.g.handleScheduleAsk(context.Background(), r.pod, data)
}

func (r *scheduleRig) openProposal(t *testing.T) Proposal {
	t.Helper()
	kv, err := r.g.proposalStore(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	p, _, err := readProposal(context.Background(), kv, proposalKey(ProposalSchedule, r.key))
	if err != nil || p == nil {
		t.Fatalf("no proposal recorded for %s: %v", r.key, err)
	}
	return *p
}

func newScheduleArgs(name string) map[string]any {
	return map[string]any{
		"name": name, "schedule": "0 9 * * 1", "prompt": "Check the fleet\r\nfor drift.  ",
		"profileRef": map[string]any{"name": "fleet-audit"},
		"parameters": map[string]any{"cluster": "prod"},
		"skills":     []any{"drift"},
		"delivery":   map[string]any{"mode": "chat"},
	}
}

func ownedAnnotations(u *unstructured.Unstructured) (string, string, string) {
	a := u.GetAnnotations()
	return a[agentScheduleCreatedByBackendAnnotation], a[agentScheduleCreatedBySubjectAnnotation], a[agentScheduleCreatedUnderPolicyAnnotation]
}

// Create proposes and writes nothing; the confirmed proposal creates the
// schedule, stamped from the record's requester with the live policy's uid.
func TestScheduleCreate_ProposesThenTheConfirmCreatesItStampedFromTheRecord(t *testing.T) {
	t.Parallel()
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-create", "chat-otter-0301")
	args := newScheduleArgs("weekly-drift")
	// A field naming a creator is not an argument the tool reads.
	args["createdBySubject"] = otherScheduleRequester.Subject
	ans := r.callWith(t, "create", args)
	if ans.Code != lib.ScheduleCodeOK || ans.Text != scheduleProposedText {
		t.Fatalf("create = %+v, want the proposed answer", ans)
	}
	if w := r.store.written(); len(w) != 0 {
		t.Fatalf("create wrote %v before any confirm", w)
	}
	p := r.openProposal(t)
	form, err := parseScheduleCanonical(p.Canonical)
	if err != nil {
		t.Fatal(err)
	}
	if form.Spec.Prompt != "Check the fleet\nfor drift." {
		t.Errorf("the prompt wasn't normalized: %q", form.Spec.Prompt)
	}
	out := r.g.commitScheduleProposal(context.Background(), p)
	if !out.Done || out.Line != "✅ Created schedule weekly-drift." {
		t.Fatalf("commit = %+v", out)
	}
	u, err := r.store.Get(context.Background(), "weekly-drift")
	if err != nil {
		t.Fatal(err)
	}
	b, s, uid := ownedAnnotations(u)
	if b != rigRequester.Backend || s != rigRequester.Subject || uid != testCreatorPolicyUID {
		t.Fatalf("stamped %s/%s under %s, want the record's requester under the live uid", b, s, uid)
	}
	if got, _, _ := unstructured.NestedString(u.Object, "spec", "schedule"); got != "0 9 * * 1" {
		t.Errorf("schedule = %q", got)
	}
}

// The commit stamps the requester the record names: a record whose
// requester is another person stamps that person, subject and backend both.
func TestScheduleCommit_StampsTheRequesterTheRecordNames(t *testing.T) {
	t.Parallel()
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-record", "chat-otter-0302")
	c := applyScheduleArguments(scheduleContent{Name: "theirs-new"}, scheduleWriteArguments{
		Schedule: strPtr("0 6 * * *"), Prompt: strPtr("p"), ProfileRef: &struct {
			Name string `json:"name"`
		}{Name: "fleet-audit"},
	})
	canonical, err := canonicalSchedule(scheduleActionCreate, c, 0, "")
	if err != nil {
		t.Fatal(err)
	}
	out := r.g.commitScheduleProposal(context.Background(), Proposal{ID: "schedule-x", Canonical: canonical, Requester: otherScheduleRequester})
	if !out.Done {
		t.Fatalf("commit = %+v", out)
	}
	u, _ := r.store.Get(context.Background(), "theirs-new")
	if b, s, _ := ownedAnnotations(u); b != otherScheduleRequester.Backend || s != otherScheduleRequester.Subject {
		t.Fatalf("stamped %s/%s, want the record's requester", b, s)
	}
}

func strPtr(s string) *string { return &s }

// Create is create-only: a name taken between the proposal and the confirm
// isn't overwritten.
func TestScheduleCommit_CreateNeverOverwrites(t *testing.T) {
	t.Parallel()
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-taken", "chat-otter-0303")
	if ans := r.callWith(t, "create", newScheduleArgs("taken")); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("create = %+v", ans)
	}
	p := r.openProposal(t)
	_ = r.store.Create(context.Background(), schedule("taken", &otherScheduleRequester, false))
	out := r.g.commitScheduleProposal(context.Background(), p)
	if out.Done || !strings.HasPrefix(out.Line, "Not created: ") {
		t.Fatalf("commit over a taken name = %+v, want not created", out)
	}
	u, _ := r.store.Get(context.Background(), "taken")
	if _, s, _ := ownedAnnotations(u); s != otherScheduleRequester.Subject {
		t.Fatal("the commit overwrote another person's schedule")
	}
}

// The cap is held at the proposal and again at the commit.
func TestScheduleCreate_TheCapHoldsAtProposalAndAtCommit(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	var items []*unstructured.Unstructured
	for i := 0; i < ScheduleCapPerRequester-1; i++ {
		items = append(items, schedule("mine-"+string(rune('a'+i)), &mine, false))
	}
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-cap", "chat-otter-0304", items...)
	if ans := r.callWith(t, "create", newScheduleArgs("one-more")); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("create under the cap = %+v", ans)
	}
	p := r.openProposal(t)
	_ = r.store.Create(context.Background(), schedule("mine-z", &mine, false))
	if out := r.g.commitScheduleProposal(context.Background(), p); out.Done {
		t.Fatalf("a commit past the cap = %+v, want refused", out)
	}
	if ans := r.callWith(t, "create", newScheduleArgs("two-more")); ans.Code != lib.ScheduleCodeRefused {
		t.Fatalf("create at the cap = %+v, want refused", ans)
	}
}

// Update proposes the whole resulting content at the version it read; the
// commit keeps the creator and provenance, and refuses a schedule that moved.
func TestScheduleUpdate_KeepsTheCreatorAndHoldsTheVersion(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	own := schedule("mine", &mine, false)
	a := own.GetAnnotations()
	a[agentScheduleCreatedUnderPolicyAnnotation] = testCreatorPolicyUID
	own.SetAnnotations(a)
	_ = unstructured.SetNestedField(own.Object, "job-key-kept", "spec", "delivery", "jobKey")
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-update", "chat-otter-0305", own)
	if ans := r.callWith(t, "update", map[string]any{"name": "mine", "prompt": "a new prompt"}); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("update = %+v", ans)
	}
	p := r.openProposal(t)
	form, _ := parseScheduleCanonical(p.Canonical)
	if form.Metadata.Generation != 1 || form.Spec.Schedule != "0 9 * * *" || form.Spec.Prompt != "a new prompt" {
		t.Fatalf("the update's canonical = %+v, want the whole content at generation 1", form)
	}
	// A status write meanwhile moves the resourceVersion, not the generation:
	// the confirm still applies.
	cur, _ := r.store.Get(context.Background(), "mine")
	cur.SetResourceVersion("7")
	r.store.mu.Lock()
	r.store.items["mine"] = cur
	r.store.mu.Unlock()
	if out := r.g.commitScheduleProposal(context.Background(), p); !out.Done {
		t.Fatalf("commit = %+v", out)
	}
	u, _ := r.store.Get(context.Background(), "mine")
	if b, s, uid := ownedAnnotations(u); b != mine.Backend || s != mine.Subject || uid != testCreatorPolicyUID {
		t.Fatalf("the update changed the creator: %s/%s %s", b, s, uid)
	}
	if k, _, _ := unstructured.NestedString(u.Object, "spec", "delivery", "jobKey"); k != "job-key-kept" {
		t.Error("the update dropped a spec field the person doesn't set")
	}
	// The same proposal again: the spec is at a newer generation now.
	if out := r.g.commitScheduleProposal(context.Background(), p); out.Done || !strings.Contains(out.Line, "changed after it was proposed") {
		t.Fatalf("a stale commit = %+v, want refused", out)
	}
}

// A person's schedule stamped under an earlier policy reads NeedsAdoption,
// and the gateway can't adopt it: update is refused, with a line saying so.
func TestScheduleUpdate_RefusesAScheduleUnderAnEarlierPolicy(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	stale := schedule("stale", &mine, false)
	a := stale.GetAnnotations()
	a[agentScheduleCreatedUnderPolicyAnnotation] = "policy-uid-earlier"
	stale.SetAnnotations(a)
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-stale", "chat-otter-0306", stale)
	ans := r.callWith(t, "update", map[string]any{"name": "stale", "prompt": "x"})
	if ans.Code != lib.ScheduleCodeRefused || !strings.Contains(ans.Text, "delete it and create it again") {
		t.Fatalf("update of a stale schedule = %+v", ans)
	}
}

// Without the policy's uid, or with the kind not registered, create and
// update stay refused as before, and nothing is proposed.
func TestScheduleCreate_StaysRefusedWithoutThePolicyUID(t *testing.T) {
	t.Parallel()
	r := startScheduleRig(t, "discord:g1/t-confirm-nouid", "chat-otter-0307")
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := r.g.registerScheduleProposals(ctx)
	waitScheduleUnregister(t, done)
	ans := r.callWith(t, "create", newScheduleArgs("x"))
	if ans.Code != lib.ScheduleCodeConfirmNotAvailable {
		t.Fatalf("create with no policy uid = %+v, want the confirm refusal", ans)
	}
	r.g.cfg.CreatorPolicyUID = testCreatorPolicyUID
	if ans := r.callWith(t, "create", newScheduleArgs("x")); ans.Code != lib.ScheduleCodeConfirmNotAvailable {
		t.Fatalf("create with the kind unregistered = %+v, want the confirm refusal", ans)
	}
}

// The kind is the elected gateway's alone: it goes when the lease does.
func TestScheduleProposals_UnregisterWhenTheLeaseEnds(t *testing.T) {
	t.Parallel()
	r := startScheduleRig(t, "discord:g1/t-confirm-lease", "chat-otter-0308")
	r.g.cfg.CreatorPolicyUID = testCreatorPolicyUID
	ctx, cancel := context.WithCancel(context.Background())
	done := r.g.registerScheduleProposals(ctx)
	if !r.g.scheduleConfirmReady() {
		t.Fatal("the kind isn't registered while the lease is held")
	}
	cancel()
	waitScheduleUnregister(t, done)
	if r.g.scheduleConfirmReady() {
		t.Fatal("the kind outlived the lease")
	}
}

// The canonicalizer: normalization, and the refusals a card can't show.
func TestScheduleContent_NormalizesAndRefuses(t *testing.T) {
	t.Parallel()
	if got := normalizeScheduleText("a\u00a0b\u00ad c  \r\nd\t\r\n "); got != "a b c\nd" {
		t.Errorf("normalize = %q", got)
	}
	ok := scheduleContent{Name: "n", Schedule: "0 9 * * *", Prompt: "p", Profile: "fleet-audit"}
	if r := scheduleContentRefusal(ok); r != "" {
		t.Fatalf("a valid schedule refused: %s", r)
	}
	for name, change := range map[string]func(*scheduleContent){
		"no name":         func(c *scheduleContent) { c.Name = "" },
		"bad name":        func(c *scheduleContent) { c.Name = "Bad_Name" },
		"four fields":     func(c *scheduleContent) { c.Schedule = "0 9 * *" },
		"no prompt":       func(c *scheduleContent) { c.Prompt = "" },
		"no profile":      func(c *scheduleContent) { c.Profile = "" },
		"bad delivery":    func(c *scheduleContent) { c.DeliveryMode = "email" },
		"dotted param":    func(c *scheduleContent) { c.Parameters = map[string]string{"a.b": "x"} },
		"empty param":     func(c *scheduleContent) { c.Parameters = map[string]string{"a": ""} },
		"duplicate skill": func(c *scheduleContent) { c.Skills = []string{"s", "s"} },
		"stream param":    func(c *scheduleContent) { c.Parameters = map[string]string{"stream": "AUDIT"} },
		// What the operator or the CRD would refuse after the confirm.
		"cron out of range": func(c *scheduleContent) { c.Schedule = "99 99 99 99 99" },
		"cron words":        func(c *scheduleContent) { c.Schedule = "every monday at nine am" },
		"no date matches":   func(c *scheduleContent) { c.Schedule = "0 0 30 2 *" },
		"time zone prefix":  func(c *scheduleContent) { c.Schedule = "TZ=UTC 0 * * *" },
		"schedule too long": func(c *scheduleContent) { c.Schedule = "0 9 * * " + strings.Repeat("1,", 60) + "1" },
		"prompt too long":   func(c *scheduleContent) { c.Prompt = strings.Repeat("é", scheduleMaxPromptLen+1) },
		"profile too long":  func(c *scheduleContent) { c.Profile = strings.Repeat("a", 64) },
		"too many params":   func(c *scheduleContent) { c.Parameters = manyParameters(scheduleMaxParameters + 1) },
		"too many skills":   func(c *scheduleContent) { c.Skills = manySkills(scheduleMaxSkills + 1) },
	} {
		c := ok
		change(&c)
		if scheduleContentRefusal(c) == "" {
			t.Errorf("%s: accepted", name)
		}
	}
	// At the CRD's limits, not past them.
	edge := ok
	edge.Schedule = "0 9 * * " + strings.Repeat("1,", 58) + "1"
	edge.Prompt = strings.Repeat("é", scheduleMaxPromptLen)
	edge.Profile = strings.Repeat("a", 63)
	edge.Parameters = manyParameters(scheduleMaxParameters)
	edge.Skills = manySkills(scheduleMaxSkills)
	if len(edge.Schedule) != scheduleMaxScheduleLen-3 {
		t.Fatalf("the edge schedule is %d bytes", len(edge.Schedule))
	}
	if r := scheduleContentRefusal(edge); r != "" {
		t.Fatalf("a schedule at the limits refused: %s", r)
	}
	a, _ := canonicalSchedule(scheduleActionCreate, scheduleContent{Name: "n", Schedule: "0 9 * * *", Prompt: "p", Profile: "x",
		Parameters: map[string]string{"b": "2", "a": "1"}}, 0, "")
	b, _ := canonicalSchedule(scheduleActionCreate, scheduleContent{Name: "n", Schedule: "0 9 * * *", Prompt: "p", Profile: "x",
		Parameters: map[string]string{"a": "1", "b": "2"}}, 0, "")
	if string(a) != string(b) {
		t.Error("the same content gave two canonical forms")
	}
	if _, err := parseScheduleCanonical([]byte(`{"version":2,"action":"create","metadata":{"name":"n"},"spec":{"schedule":"s","prompt":"p","profileRef":{"name":"x"}}}`)); err == nil {
		t.Error("a later form was read")
	}
	if _, err := parseScheduleCanonical([]byte(`{"version":1,"action":"update","metadata":{"name":"n"},"spec":{"schedule":"s","prompt":"p","profileRef":{"name":"x"}}}`)); err == nil {
		t.Error("an update with no version was read")
	}
	if _, err := parseScheduleCanonical([]byte(`{"version":1,"action":"update","metadata":{"name":"n","generation":1},"spec":{"schedule":"s","prompt":"p","profileRef":{"name":"x"}}}`)); err == nil {
		t.Error("an update with no schedule ID was read")
	}
	labels := scheduleProposalLabels(a)
	if labels.Keys["spec.parameters.a"] == "" || labels.Keys["spec.parameters.b"] == "" {
		t.Error("a parameter has no label, so its card would be refused")
	}
}

// End to end: the tool's create proposes, the person's own press on the card
// commits, and the schedule exists stamped from the record. Another person's
// press commits nothing.
func TestScheduleCreate_ThePersonsPressCreatesIt(t *testing.T) {
	t.Parallel()
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-press", "chat-otter-0309")
	if ans := r.callWith(t, "create", newScheduleArgs("pressed")); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("create = %+v", ans)
	}
	p := r.openProposal(t)
	press := func(author, messageID string) {
		r.adapter.inbox <- InboundMessage{Conversation: r.key, Kind: "group", AuthorID: author, MessageID: messageID,
			Text: proposalConfirmPrefix + p.ID, Click: true, Viewer: "viewer-" + author, GatewayPressOn: p.MessageID}
	}
	press("1002", "press-other")
	waitFor(t, "the bystander told privately the press isn't theirs", func() bool {
		for _, m := range r.adapter.privatePosts() {
			if m.Text == proposalNotYoursNotice {
				return true
			}
		}
		return false
	})
	if w := r.store.written(); len(w) != 0 {
		t.Fatalf("another person's press wrote %v", w)
	}
	press("1001", "press-mine")
	waitFor(t, "the confirmed schedule", func() bool {
		u, err := r.store.Get(context.Background(), "pressed")
		return err == nil && u != nil
	})
	u, _ := r.store.Get(context.Background(), "pressed")
	if b, s, uid := ownedAnnotations(u); b != rigRequester.Backend || s != rigRequester.Subject || uid != testCreatorPolicyUID {
		t.Fatalf("stamped %s/%s under %s", b, s, uid)
	}
}

// Confirms in different conversations, at once, can't take a person past
// the cap: the count and the create are one step per requester.
func TestScheduleCommit_ConcurrentCreatesHoldTheCap(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	var items []*unstructured.Unstructured
	for i := 0; i < ScheduleCapPerRequester-1; i++ {
		items = append(items, schedule(fmt.Sprintf("mine-%02d", i), &mine, false))
	}
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-race", "chat-otter-0310", items...)
	var proposals []Proposal
	for i := 0; i < 3; i++ {
		c := applyScheduleArguments(scheduleContent{Name: fmt.Sprintf("race-%d", i)}, scheduleWriteArguments{
			Schedule: strPtr("0 6 * * *"), Prompt: strPtr("p"), ProfileRef: &struct {
				Name string `json:"name"`
			}{Name: "fleet-audit"},
		})
		canonical, err := canonicalSchedule(scheduleActionCreate, c, 0, "")
		if err != nil {
			t.Fatal(err)
		}
		proposals = append(proposals, Proposal{ID: fmt.Sprintf("schedule-race-%d", i), Canonical: canonical, Requester: mine})
	}
	r.store.listDelay = 50 * time.Millisecond
	var wg sync.WaitGroup
	for _, p := range proposals {
		wg.Add(1)
		go func(p Proposal) {
			defer wg.Done()
			r.g.commitScheduleProposal(context.Background(), p)
		}(p)
	}
	wg.Wait()
	all, _ := r.store.List(context.Background())
	n := 0
	for i := range all {
		if scheduleOwnedBy(&all[i], mine) {
			n++
		}
	}
	if n != ScheduleCapPerRequester {
		t.Fatalf("%d schedules after three concurrent confirms, want the cap, %d", n, ScheduleCapPerRequester)
	}
}

// An update proposal is pinned to the schedule it was read from: a schedule
// deleted and created again under the name, even at the same generation and
// with the same creator, doesn't take the old confirm.
func TestScheduleUpdate_ARecreatedScheduleDoesntTakeAnOldConfirm(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	own := liveOwnSchedule("mine", mine)
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-recreate", "chat-otter-0311", own)
	if ans := r.callWith(t, "update", map[string]any{"name": "mine", "prompt": "new"}); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("update = %+v", ans)
	}
	p := r.openProposal(t)
	again := liveOwnSchedule("mine", mine)
	again.SetUID("uid-mine-recreated")
	r.store.mu.Lock()
	r.store.items["mine"] = again
	r.store.mu.Unlock()
	if out := r.g.commitScheduleProposal(context.Background(), p); out.Done || !strings.Contains(out.Line, "deleted and created again") {
		t.Fatalf("commit over a recreated schedule = %+v, want refused", out)
	}
}

// An update whose schedule stopped being the person's between the proposal
// and the confirm is refused.
func TestScheduleUpdate_OwnershipLostBeforeTheConfirmIsRefused(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-lost", "chat-otter-0312", liveOwnSchedule("mine", mine))
	if ans := r.callWith(t, "update", map[string]any{"name": "mine", "prompt": "new"}); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("update = %+v", ans)
	}
	p := r.openProposal(t)
	r.store.mu.Lock()
	cur := r.store.items["mine"]
	a := cur.GetAnnotations()
	a[agentScheduleCreatedBySubjectAnnotation] = otherScheduleRequester.Subject
	cur.SetAnnotations(a)
	r.store.mu.Unlock()
	if out := r.g.commitScheduleProposal(context.Background(), p); out.Done {
		t.Fatalf("commit after ownership moved = %+v, want refused", out)
	}
	if w := r.store.written(); len(w) != 0 {
		t.Fatalf("a refused commit wrote %v", w)
	}
}

// An update error says which kind it was: a conflict asks again, a refusal
// says the cluster refused it.
func TestScheduleUpdate_AnUpdateErrorSaysWhichKind(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-errkind", "chat-otter-0313", liveOwnSchedule("mine", mine))
	if ans := r.callWith(t, "update", map[string]any{"name": "mine", "prompt": "new"}); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("update = %+v", ans)
	}
	p := r.openProposal(t)
	r.store.updateErr = apierrors.NewForbidden(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, "mine", errors.New("denied by policy"))
	if out := r.g.commitScheduleProposal(context.Background(), p); out.Done || !strings.Contains(out.Line, "the cluster refused") {
		t.Fatalf("a refused update = %+v", out)
	}
	r.store.updateErr = errConflict
	if out := r.g.commitScheduleProposal(context.Background(), p); out.Done || !strings.Contains(out.Line, "changed after it was proposed") {
		t.Fatalf("a conflicting update = %+v", out)
	}
}

// liveOwnSchedule is name, the person's own, stamped under the live policy.
func liveOwnSchedule(name string, owner TaskRequester) *unstructured.Unstructured {
	u := schedule(name, &owner, false)
	a := u.GetAnnotations()
	a[agentScheduleCreatedUnderPolicyAnnotation] = testCreatorPolicyUID
	u.SetAnnotations(a)
	return u
}

// A re-election that registers again before the earlier lease's end is
// seen keeps the kind: only the registration still current is removed.
func TestScheduleProposals_AQuickReelectionKeepsTheKind(t *testing.T) {
	t.Parallel()
	r := startScheduleRig(t, "discord:g1/t-confirm-reelect", "chat-otter-0314")
	r.g.cfg.CreatorPolicyUID = testCreatorPolicyUID
	first, cancelFirst := context.WithCancel(context.Background())
	firstDone := r.g.registerScheduleProposals(first)
	second, cancelSecond := context.WithCancel(context.Background())
	secondDone := r.g.registerScheduleProposals(second)
	t.Cleanup(func() {
		cancelSecond()
		waitScheduleUnregister(t, secondDone)
	})
	cancelFirst()
	waitScheduleUnregister(t, firstDone)
	if !r.g.scheduleConfirmReady() {
		t.Fatal("the earlier lease's end removed the current registration")
	}
}

// scheduleConfirmAllowedOn holds the one choice of where a schedule may be
// confirmed. Today every conversation may, the A2A door's included; this
// test names the function so a change there is a change here.
func TestScheduleConfirmAllowedOn_EveryConversationToday(t *testing.T) {
	t.Parallel()
	for _, conversation := range []string{"discord:g1/t", "slack:C1/1.2", "a2a:caller/ctx-1", "inject:i-1"} {
		if ok, line := scheduleConfirmAllowedOn(conversation); !ok || line != "" {
			t.Errorf("scheduleConfirmAllowedOn(%q) = %v, %q; today every conversation may confirm", conversation, ok, line)
		}
	}
}

// The API server defaults what it stores (an empty delivery object, say):
// a confirmed update over such a schedule still applies, and writes only the
// fields the person set.
func TestScheduleUpdate_AppliesOverAServerDefaultedSchedule(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	own := liveOwnSchedule("mine", mine)
	_ = unstructured.SetNestedMap(own.Object, map[string]any{}, "spec", "delivery")
	_ = unstructured.SetNestedField(own.Object, "Forbid", "spec", "concurrencyPolicy")
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-defaulted", "chat-otter-0315", own)
	if ans := r.callWith(t, "update", map[string]any{"name": "mine", "prompt": "new"}); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("update = %+v", ans)
	}
	if out := r.g.commitScheduleProposal(context.Background(), r.openProposal(t)); !out.Done {
		t.Fatalf("commit over a defaulted schedule = %+v", out)
	}
	u, _ := r.store.Get(context.Background(), "mine")
	if p, _, _ := unstructured.NestedString(u.Object, "spec", "concurrencyPolicy"); p != "Forbid" {
		t.Error("the update dropped a field the person doesn't set")
	}
	if got, _, _ := unstructured.NestedString(u.Object, "spec", "prompt"); got != "new" {
		t.Errorf("prompt = %q", got)
	}
}

// A confirmed create carries no label and no annotation but the three creator
// keys, and a confirmed update keeps every label and annotation the schedule
// had: so the migration's provenance keys (kubeagents.x-k8s.io/migrated-from,
// kubeagents.x-k8s.io/migrated-job-id) and run-now never come from a caller.
func TestScheduleCommit_WritesNoMetadataOfTheCallers(t *testing.T) {
	t.Parallel()
	requester := TaskRequester{Backend: "discord", Subject: "hmac:" + strings.Repeat("a", 32)}
	c := scheduleContent{Name: "nightly", Schedule: "0 2 * * *", Prompt: "check", Profile: "fleet-audit", DeliveryMode: "chat"}
	created := newUserSchedule(c, requester, "policy-uid")
	if l := created.GetLabels(); len(l) != 0 {
		t.Fatalf("create set labels %v", l)
	}
	want := map[string]string{
		agentScheduleCreatedByBackendAnnotation:   requester.Backend,
		agentScheduleCreatedBySubjectAnnotation:   requester.Subject,
		agentScheduleCreatedUnderPolicyAnnotation: "policy-uid",
	}
	if got := created.GetAnnotations(); !equality.Semantic.DeepEqual(got, want) {
		t.Fatalf("create set annotations %v, want exactly %v", got, want)
	}

	existing := created.DeepCopy()
	labels := map[string]string{"kubeagents.x-k8s.io/migrated-from": "hermes-cron", "team": "sre"}
	ann := existing.GetAnnotations()
	ann["kubeagents.x-k8s.io/migrated-job-id"] = "job-7"
	ann["kubeagents.x-k8s.io/run-now"] = "token-1"
	existing.SetLabels(labels)
	existing.SetAnnotations(ann)
	beforeLabels, beforeAnn := existing.GetLabels(), existing.GetAnnotations()
	c.Prompt = "check again"
	setScheduleContent(existing, c)
	if !equality.Semantic.DeepEqual(existing.GetLabels(), beforeLabels) {
		t.Fatalf("update changed labels: %v, was %v", existing.GetLabels(), beforeLabels)
	}
	if !equality.Semantic.DeepEqual(existing.GetAnnotations(), beforeAnn) {
		t.Fatalf("update changed annotations: %v, was %v", existing.GetAnnotations(), beforeAnn)
	}
}

func manyParameters(n int) map[string]string {
	p := make(map[string]string, n)
	for i := 0; i < n; i++ {
		p[fmt.Sprintf("p%d", i)] = "v"
	}
	return p
}

func manySkills(n int) []string {
	s := make([]string, n)
	for i := range s {
		s[i] = fmt.Sprintf("skill-%d", i)
	}
	return s
}

// Two parameter names that are one once normalized refuse the call: which
// value the merge would keep is random, so neither is dropped silently.
func TestScheduleCreate_ParameterNamesThatNormalizeAlikeAreRefused(t *testing.T) {
	t.Parallel()
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-paramdup", "chat-otter-0320")
	for _, other := range []string{"cluster ", "cluster\u00ad", "cluster\u00a0"} {
		ans := r.callWith(t, "create", map[string]any{
			"name": "dup", "schedule": "0 9 * * *", "prompt": "p", "profileRef": map[string]any{"name": "fleet-audit"},
			"parameters": map[string]any{"cluster": "a", other: "b"},
		})
		if ans.Code != lib.ScheduleCodeInvalid || !strings.Contains(ans.Text, "same name") {
			t.Errorf("parameters cluster and %q = %+v, want invalid", other, ans)
		}
	}
	if ans := r.callWith(t, "create", map[string]any{
		"name": "one", "schedule": "0 9 * * *", "prompt": "p", "profileRef": map[string]any{"name": "fleet-audit"},
		"parameters": map[string]any{"cluster ": "a"},
	}); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("one parameter with trailing space = %+v, want proposed", ans)
	}
}

// An update proposal reads only the schedule it names, never every
// schedule, so a failing List doesn't refuse it.
func TestScheduleUpdate_AProposalDoesntListEverySchedule(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-nolist", "chat-otter-0314", liveOwnSchedule("mine", mine))
	r.store.listErr = errors.New("list-denied-403")
	if ans := r.callWith(t, "update", map[string]any{"name": "mine", "prompt": "new"}); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("update with a failing List = %+v, want proposed", ans)
	}
	r.store.mu.Lock()
	n := r.store.nlists
	r.store.mu.Unlock()
	if n != 0 {
		t.Fatalf("an update proposal listed every schedule %d time(s)", n)
	}
}

// A failed store read on the confirm path is logged with the action, the
// schedule and the error, and a failed Get says the schedule could not be
// read rather than that no schedule of the person's has that name.
func TestScheduleConfirm_StoreReadErrorsAreLoggedAndToldApart(t *testing.T) {
	t.Parallel()
	mine := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	r := startConfirmScheduleRig(t, "discord:g1/t-confirm-readerr", "chat-otter-0315", liveOwnSchedule("mine", mine))

	// Proposing an update over an unreadable schedule.
	r.store.mu.Lock()
	r.store.failGet = true
	r.store.mu.Unlock()
	if ans := r.callWith(t, "update", map[string]any{"name": "mine", "prompt": "new"}); ans.Code != lib.ScheduleCodeNotAvailable || !strings.Contains(ans.Text, "could not be read") {
		t.Fatalf("update proposal over an unreadable schedule = %+v, want not available, could not be read", ans)
	}
	waitFor(t, "the proposal's read failure", loggedContaining(r.rig, "schedule read failed", "action=update", "unreadable"))

	// Committing an update whose schedule can't be read at commit.
	r.store.mu.Lock()
	r.store.failGet = false
	r.store.mu.Unlock()
	if ans := r.callWith(t, "update", map[string]any{"name": "mine", "prompt": "newer"}); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("update = %+v", ans)
	}
	p := r.openProposal(t)
	r.store.mu.Lock()
	r.store.failGet = true
	r.store.mu.Unlock()
	if out := r.g.commitScheduleProposal(context.Background(), p); out.Done || !strings.Contains(out.Line, "could not be read") || strings.Contains(out.Line, "no schedule of yours") {
		t.Fatalf("commit over an unreadable schedule = %+v, want could not be read", out)
	}
	waitFor(t, "the commit's read failure", loggedContaining(r.rig, "schedule read failed", "proposal="+p.ID, "unreadable"))

	// Proposing and committing a create while every schedule is unreadable.
	r.store.mu.Lock()
	r.store.failGet = false
	r.store.mu.Unlock()
	if ans := r.callWith(t, "create", newScheduleArgs("fresh")); ans.Code != lib.ScheduleCodeOK {
		t.Fatalf("create = %+v", ans)
	}
	cp := r.openProposal(t)
	r.store.mu.Lock()
	r.store.listErr = errors.New("list-denied-403")
	r.store.mu.Unlock()
	if out := r.g.commitScheduleProposal(context.Background(), cp); out.Done {
		t.Fatalf("create commit with a failing List = %+v, want refused", out)
	}
	waitFor(t, "the create commit's list failure", loggedContaining(r.rig, "schedule list failed", "proposal="+cp.ID, "list-denied-403"))
	if ans := r.callWith(t, "create", newScheduleArgs("fresher")); ans.Code != lib.ScheduleCodeNotAvailable {
		t.Fatalf("create proposal with a failing List = %+v, want not available", ans)
	}
	waitFor(t, "the create proposal's list failure", loggedContaining(r.rig, "schedule list failed", "action=create", "list-denied-403"))
}
