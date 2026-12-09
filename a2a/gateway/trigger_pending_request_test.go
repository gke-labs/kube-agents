package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

const pendingRequestRecKey = "trigger:schedule/kubeagents-system/compliance-audit"

// clusterProfileRig is a trigger rig whose fleet-cluster profile takes a
// cluster target, and the first submission of a run of it at cluster a.
func clusterProfileRig(t *testing.T) (*triggerRig, lib.TriggerSubmit) {
	t.Helper()
	tr := startTriggerRig(t, nil)
	tr.g.profiles.put("fleet-cluster", &lib.AgentCard{Name: "fleet-cluster", Tiers: []string{"read", "unattended"}, Delegates: true,
		Parameters: []lib.ProfileParameter{{Name: "project"}, {Name: "location"}, {Name: "cluster"}}})
	s := goodScheduleSubmit()
	s.Profile = "fleet-cluster"
	s.Parameters = map[string]string{"project": "p1", "location": "us-east1", "cluster": "a"}
	return tr, s
}

// asStillPending leaves r, a run published from s, as a run whose publish
// failed: unmarked, and holding the request its mint pinned, which publishing
// drops. The pinned route is the one s resolves to at the run's tier.
func asStillPending(t *testing.T, g *Gateway, r *TriggerRun, s lib.TriggerSubmit) {
	t.Helper()
	tier := capability.TierUnattended
	if r.Tier != "" {
		tier = capability.Tier(r.Tier)
	}
	script := s.Trigger.Script
	if r.Trigger != nil {
		script = r.Trigger.Script
	}
	route, err := g.scriptRouteFor(s.Profile, s.Parameters, tier, lib.SubmitKindTop, script, routeAuthors{})
	if err != nil {
		t.Fatal(err)
	}
	r.Published = false
	r.Request = triggerRunRequest(s, route)
}

// submitThenPending submits s, waits for its publish, and leaves its run as
// a failed publish does: recorded, unmarked, with the request pinned at mint,
// its task entry and active task put back. edit, when set, changes the recorded run.
func submitThenPending(t *testing.T, tr *triggerRig, s lib.TriggerSubmit, edit func(*TriggerRun)) lib.TriggerSubmitReply {
	t.Helper()
	first := tr.submit(t, "schedule", s)
	if first.Refused != nil || first.TaskID == "" {
		t.Fatalf("first reply = %+v, want a task", first)
	}
	waitFor(t, "the first publish", func() bool { return len(tr.submissions()) == 1 })
	ctx := context.Background()
	rec, err := tr.g.reg.Get(ctx, pendingRequestRecKey)
	if err != nil || rec == nil || len(rec.TriggerRuns) != 1 {
		t.Fatalf("record: %+v, %v", rec, err)
	}
	asStillPending(t, tr.g, &rec.TriggerRuns[0], s)
	rec.Tasks = slices.DeleteFunc(rec.Tasks, func(r TaskRef) bool { return r.ID == first.TaskID })
	rec.ActiveTask = nil
	if edit != nil {
		edit(&rec.TriggerRuns[0])
	}
	if err := tr.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	return first
}

// TestAPendingRunIsPublishedWithItsFirstRequestAndRoute: a pending run's
// retry that names another target, prompt and turn cap publishes the run as
// its first submission asked, and the task's record names the profile and
// scope its grant was minted for.
func TestAPendingRunIsPublishedWithItsFirstRequestAndRoute(t *testing.T) {
	tr, s := clusterProfileRig(t)
	s.MaxTurns = 7
	first := submitThenPending(t, tr, s, nil)

	retry := s
	retry.Parameters = map[string]string{"project": "p1", "location": "us-central1", "cluster": "b"}
	retry.Prompt = "Run something else."
	retry.MaxTurns = 30
	again := tr.submit(t, "schedule", retry)
	if again.Refused != nil || again.TaskID != first.TaskID {
		t.Fatalf("the pending run's retry = %+v, want task %s", again, first.TaskID)
	}
	waitFor(t, "the run published again", func() bool { return len(tr.submissions()) == 2 })

	var env lib.Envelope
	if err := json.Unmarshal(tr.submissions()[1].Data, &env); err != nil {
		t.Fatal(err)
	}
	if body := string(env.Payload); !strings.Contains(body, s.Prompt) || strings.Contains(body, retry.Prompt) {
		t.Errorf("the republished task asks %s, want the first submission's prompt %q", body, s.Prompt)
	}
	ref, _, err := capability.RefFromAuthority(env.Authority)
	if err != nil {
		t.Fatal(err)
	}
	grant := readCapEntry(t, tr.url, ref)
	rec, err := tr.g.reg.Get(context.Background(), pendingRequestRecKey)
	if err != nil || rec == nil {
		t.Fatalf("record: %v", err)
	}
	entry, ok := rec.TaskRefFor(first.TaskID)
	if !ok {
		t.Fatal("the republished run has no task entry")
	}
	if entry.Addressee != grant.Profile || entry.Scope != string(grant.Scope) {
		t.Errorf("the task entry routes to %s at %s; its grant was minted for %s at %s", entry.Addressee, entry.Scope, grant.Profile, grant.Scope)
	}
	if !strings.HasSuffix(entry.Scope, "/cluster/a") {
		t.Errorf("the task entry's scope = %s, want the first submission's cluster a", entry.Scope)
	}
	if !strings.Contains(string(env.Payload), `"maxTurns":7`) || strings.Contains(string(env.Payload), `"maxTurns":30`) {
		t.Errorf("the republished task carries %s, want the first submission's turn cap 7", env.Payload)
	}
	// Published now, so its pinned request is no longer kept.
	if run := rec.triggerRun(s.IdempotencyKey); run == nil || !run.Published || run.Request != nil {
		t.Errorf("the recorded run = %+v, want it published with no request kept", run)
	}
}

// TestOnlyAnUnpublishedRunKeepsItsRequest: a run's pinned request is dropped
// once it is published, whose retry is answered with its task, so a
// schedule's record holds at most the unpublished runs' requests. With the
// longest prompt a submission may carry, every kept run's request would
// outgrow the bus's message size well before the record's run cap.
func TestOnlyAnUnpublishedRunKeepsItsRequest(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) { c.TriggerRatePerHour = 1000 })
	s := goodScheduleSubmit()
	s.Prompt = strings.Repeat("審", lib.TriggerSubmitPromptMaxLen)
	runs := triggerRunsKept + 10
	for i := range runs {
		s.IdempotencyKey = fmt.Sprintf("schedule/kubeagents-system/compliance-audit/%d", 1763100000+60*i)
		if reply := tr.submit(t, "schedule", s); reply.Refused != nil || reply.TaskID == "" {
			t.Fatalf("run %d of %d: reply %+v, want a task", i+1, runs, reply)
		}
	}
	rec, err := tr.g.reg.Get(context.Background(), pendingRequestRecKey)
	if err != nil || rec == nil {
		t.Fatalf("record: %v", err)
	}
	for _, r := range rec.TriggerRuns {
		if r.Published && r.Request != nil {
			t.Errorf("published run %s keeps its request", r.Key)
		}
	}
}

// TestAPendingRunsRetryIsRefusedUnlessItCanBeSentAsMinted: a pending run is
// not published again for a retry naming another profile, when
// its pinned route no longer resolves to the one its grant was minted for,
// or when it was recorded before its request was pinned.
func TestAPendingRunsRetryIsRefusedUnlessItCanBeSentAsMinted(t *testing.T) {
	for _, tc := range []struct {
		name   string
		edit   func(*TriggerRun)
		retry  func(lib.TriggerSubmit) lib.TriggerSubmit
		detail string // a phrase the refusal's detail must carry
	}{
		{"a retry naming another profile", nil, func(s lib.TriggerSubmit) lib.TriggerSubmit {
			s.Profile, s.Parameters = "fleet-audit", nil
			return s
		}, "minted for another profile"},
		{"a pinned scope that no longer resolves", func(r *TriggerRun) {
			r.Request.Scope = "project/p1/location/us-east1/cluster/z"
		}, nil, "no longer routes to the profile and scope its grant was minted for"},
		// Not retried under the same key (invalid): the reconciler drops the
		// slot and the next one runs under its own key.
		{"a run recorded before its request was pinned", func(r *TriggerRun) { r.Request = nil }, nil, "resubmit under a new idempotency key"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tr, s := clusterProfileRig(t)
			submitThenPending(t, tr, s, tc.edit)
			retry := s
			if tc.retry != nil {
				retry = tc.retry(s)
			}
			again := tr.submit(t, "schedule", retry)
			if again.Refused == nil || again.Refused.Reason != lib.TriggerRefusedInvalid || again.TaskID != "" {
				t.Fatalf("the retry = %+v, want it refused %s", again, lib.TriggerRefusedInvalid)
			}
			if !strings.Contains(again.Refused.Detail, tc.detail) {
				t.Errorf("the refusal's detail = %q, want it to say %q", again.Refused.Detail, tc.detail)
			}
			time.Sleep(100 * time.Millisecond)
			if n := len(tr.submissions()); n != 1 {
				t.Fatalf("%d submissions, want the first alone", n)
			}
		})
	}
}

// TestAPendingRunIsRefusedWhenItsScheduleChangedSince: with the schedule
// check on, a pending run whose schedule was edited after it was minted is
// refused, not published with what the schedule no longer says. The
// operator's retry carries the edited schedule, which the check passes; the
// pinned request is what fails it.
func TestAPendingRunIsRefusedWhenItsScheduleChangedSince(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) { c.ScheduleCheck = true })
	src := settledSource()
	src.schedules["compliance-audit"] = complianceSchedule()
	tr.g.schedules = src
	s := goodScheduleSubmit()
	submitThenPending(t, tr, s, nil)

	edited := complianceSchedule()
	edited.Prompt = "Run the compliance audit, and the cost one."
	src.schedules["compliance-audit"] = edited
	retry := s
	retry.Prompt = edited.Prompt
	again := tr.submit(t, "schedule", retry)
	if again.Refused == nil || again.TaskID != "" || !strings.Contains(again.Refused.Detail, "no longer matches its schedule") {
		t.Fatalf("the retry after the schedule was edited = %+v, want it refused", again)
	}
	time.Sleep(100 * time.Millisecond)
	if n := len(tr.submissions()); n != 1 {
		t.Fatalf("%d submissions, want the first alone", n)
	}

	// The schedule as it was minted: the retry is published.
	src.schedules["compliance-audit"] = complianceSchedule()
	if again := tr.submit(t, "schedule", s); again.Refused != nil || again.TaskID == "" {
		t.Fatalf("the retry with the schedule unchanged = %+v, want its task", again)
	}
	waitFor(t, "the run published again", func() bool { return len(tr.submissions()) == 2 })
}
