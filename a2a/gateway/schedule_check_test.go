package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	dynamicfake "k8s.io/client-go/dynamic/fake"
)

// fakeScheduleSource is a scheduleSource the test holds: synced or not, the
// schedules it has, and which names have settled.
type fakeScheduleSource struct {
	isSynced  bool
	schedules map[string]scheduleView
	fresh     map[string]bool // names whose view is within the grace
}

func (f *fakeScheduleSource) synced() bool { return f.isSynced }
func (f *fakeScheduleSource) get(name string) (scheduleView, bool) {
	s, ok := f.schedules[name]
	return s, ok
}
func (f *fakeScheduleSource) settled(name, _ string, _ time.Time) bool { return !f.fresh[name] }

// compliance is the built-in the trigger rig's goodScheduleSubmit names.
func complianceSchedule() scheduleView {
	return scheduleView{Name: "compliance-audit", Builtin: true, Profile: "fleet-audit",
		Prompt: "Run the compliance audit.", Skills: []string{"fleet-audit"},
		Delivery: lib.ScheduleDelivery{SilentWhenClean: true}}
}

// userSchedule is a user schedule its creator made, and userSubmit is the
// operator's submission for it.
func userSchedule() scheduleView {
	v := complianceSchedule()
	v.Name, v.Builtin = "morning-check", false
	v.CreatedByBackend, v.CreatedBySubject = "gchat", "hmac:0123456789abcdef0123456789abcdef"
	v.Accepted, v.AcceptedAtGeneration = true, true
	return v
}

func userSubmit() lib.TriggerSubmit {
	s := goodScheduleSubmit()
	s.Trigger = lib.TriggerClaim{Name: "schedule/morning-check", Origin: lib.TriggerOriginUser}
	s.IdempotencyKey = "schedule/kubeagents-system/morning-check/1763100000"
	s.Schedule.Name = "morning-check"
	s.Delivery.JobKey = "morning-check"
	s.Creator = &lib.TriggerCreator{Backend: "gchat", Subject: "hmac:0123456789abcdef0123456789abcdef"}
	return s
}

func settledSource(views ...scheduleView) *fakeScheduleSource {
	f := &fakeScheduleSource{isSynced: true, schedules: map[string]scheduleView{}, fresh: map[string]bool{}}
	for _, v := range views {
		f.schedules[v.Name] = v
	}
	return f
}

// Each rule: a submission the schedule describes goes on; everything else is
// refused, unavailable while the watch may lag and invalid once it can't.
func TestTheScheduleCheckHoldsASubmissionToItsSchedule(t *testing.T) {
	script := scheduleView{Name: "compliance-audit", Builtin: true, Profile: "fleet-audit", Script: "compliance-audit",
		Delivery: lib.ScheduleDelivery{SilentWhenClean: true}}
	withTurns := func(v scheduleView) scheduleView { v.MaxTurns, v.ActiveDeadlineSeconds = 250, 3600; return v }
	asUser := func(edit func(*lib.TriggerSubmit)) func(*lib.TriggerSubmit) {
		return func(s *lib.TriggerSubmit) {
			*s = userSubmit()
			if edit != nil {
				edit(s)
			}
		}
	}
	cases := []struct {
		name   string
		src    *fakeScheduleSource
		edit   func(*lib.TriggerSubmit)
		reason string // "" for allowed
		says   string
	}{
		{name: "the schedule's own run", src: settledSource(complianceSchedule())},
		{name: "parameters and skills in any order, absent equal to empty",
			src: settledSource(func() scheduleView {
				v := complianceSchedule()
				v.Skills, v.Parameters = []string{"b", "a"}, map[string]string{}
				return v
			}()),
			edit: func(s *lib.TriggerSubmit) { s.Skills, s.Parameters = []string{"a", "b"}, nil }},
		{name: "a script run, with the operator's text for its prompt", src: settledSource(script),
			edit: func(s *lib.TriggerSubmit) {
				s.Trigger.Script, s.Prompt, s.Skills = "compliance-audit", "Scheduled script run: compliance-audit (no model turn).", nil
			}},
		{name: "a deadline and a turn cap the schedule sets", src: settledSource(withTurns(complianceSchedule())),
			edit: func(s *lib.TriggerSubmit) { s.MaxTurns, s.ActiveDeadlineSeconds = 250, 3600 }},
		{name: "a script run carries no turn cap, whatever the schedule holds", src: settledSource(withTurns(script)),
			edit: func(s *lib.TriggerSubmit) {
				s.Trigger.Script, s.Prompt, s.Skills = "compliance-audit", "Scheduled script run: compliance-audit (no model turn).", nil
				s.ActiveDeadlineSeconds = 3600
			}},
		{name: "a delivery the schedule spells out", src: settledSource(func() scheduleView {
			v := complianceSchedule()
			v.Delivery = lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryLocal, JobKey: "audit"}
			return v
		}()),
			edit: func(s *lib.TriggerSubmit) {
				s.Delivery = lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryLocal, JobKey: "audit"}
			}},
		{name: "a user schedule's run, from its creator", src: settledSource(userSchedule()), edit: asUser(nil)},
		{name: "a run-now of a suspended schedule",
			src: settledSource(func() scheduleView {
				v := complianceSchedule()
				v.Suspend, v.RunNowTokens = true, []string{"tok"}
				return v
			}()),
			edit: func(s *lib.TriggerSubmit) {
				s.IdempotencyKey = "run-now/kubeagents-system/compliance-audit/tok"
			}},
		{name: "a pending run-now of a suspended schedule whose annotation moved on",
			src: settledSource(func() scheduleView {
				v := complianceSchedule()
				v.Suspend, v.RunNowTokens = true, []string{"newer", "tok"}
				return v
			}()),
			edit: func(s *lib.TriggerSubmit) {
				s.IdempotencyKey = "run-now/kubeagents-system/compliance-audit/tok"
			}},
		{name: "a run-now key the suspended schedule didn't ask for",
			src: settledSource(func() scheduleView {
				v := complianceSchedule()
				v.Suspend, v.RunNowTokens = true, []string{"tok"}
				return v
			}()),
			edit: func(s *lib.TriggerSubmit) {
				s.IdempotencyKey = "run-now/kubeagents-system/compliance-audit/other"
			},
			reason: lib.TriggerRefusedInvalid, says: "suspended"},
		{name: "a run-now key for the suspended schedule with no run-now asked",
			src:    settledSource(func() scheduleView { v := complianceSchedule(); v.Suspend = true; return v }()),
			edit:   func(s *lib.TriggerSubmit) { s.IdempotencyKey = "run-now/kubeagents-system/compliance-audit/tok" },
			reason: lib.TriggerRefusedInvalid, says: "suspended"},

		{name: "no watch yet", src: &fakeScheduleSource{}, reason: lib.TriggerRefusedUnavailable, says: "hasn't read"},
		{name: "no such schedule", src: settledSource(), reason: lib.TriggerRefusedInvalid, says: "no AgentSchedule kubeagents-system/compliance-audit"},
		{name: "no such schedule yet, within the grace",
			src:    func() *fakeScheduleSource { f := settledSource(); f.fresh["compliance-audit"] = true; return f }(),
			reason: lib.TriggerRefusedUnavailable, says: "may not be current"},
		{name: "a builtin submission for a schedule that isn't one",
			src:    settledSource(func() scheduleView { v := complianceSchedule(); v.Builtin = false; return v }()),
			reason: lib.TriggerRefusedInvalid, says: "not a built-in"},
		{name: "a user submission for a built-in", src: settledSource(complianceSchedule()),
			edit:   func(s *lib.TriggerSubmit) { s.Trigger.Origin, s.Trigger.Stream = lib.TriggerOriginUser, "" },
			reason: lib.TriggerRefusedInvalid, says: "is a built-in"},
		{name: "a user submission for a built-in, within the grace (a relabel the watch hasn't delivered)",
			src: func() *fakeScheduleSource {
				f := settledSource(complianceSchedule())
				f.fresh["compliance-audit"] = true
				return f
			}(),
			edit:   func(s *lib.TriggerSubmit) { s.Trigger.Origin, s.Trigger.Stream = lib.TriggerOriginUser, "" },
			reason: lib.TriggerRefusedUnavailable, says: "is a built-in"},
		{name: "another trigger name", src: settledSource(complianceSchedule()),
			edit:   func(s *lib.TriggerSubmit) { s.Trigger.Name = "schedule/other" },
			reason: lib.TriggerRefusedInvalid, says: "not the schedule's"},
		{name: "another profile", src: settledSource(complianceSchedule()),
			edit:   func(s *lib.TriggerSubmit) { s.Profile = "cluster" },
			reason: lib.TriggerRefusedInvalid, says: "profile"},
		{name: "a script the schedule doesn't name", src: settledSource(complianceSchedule()),
			edit:   func(s *lib.TriggerSubmit) { s.Trigger.Script = "compliance-audit" },
			reason: lib.TriggerRefusedInvalid, says: "script"},
		{name: "another prompt", src: settledSource(complianceSchedule()),
			edit:   func(s *lib.TriggerSubmit) { s.Prompt = "Do something else." },
			reason: lib.TriggerRefusedInvalid, says: "prompt"},
		{name: "a script run's prompt that isn't the operator's text", src: settledSource(script),
			edit: func(s *lib.TriggerSubmit) {
				s.Trigger.Script, s.Prompt, s.Skills = "compliance-audit", "Do anything.", nil
			},
			reason: lib.TriggerRefusedInvalid, says: "prompt"},
		{name: "other skills", src: settledSource(complianceSchedule()),
			edit:   func(s *lib.TriggerSubmit) { s.Skills = []string{"cluster"} },
			reason: lib.TriggerRefusedInvalid, says: "skills"},
		{name: "other parameters", src: settledSource(complianceSchedule()),
			edit:   func(s *lib.TriggerSubmit) { s.Parameters = map[string]string{"project": "p1"} },
			reason: lib.TriggerRefusedInvalid, says: "parameters"},
		{name: "another delivery mode", src: settledSource(complianceSchedule()),
			edit:   func(s *lib.TriggerSubmit) { s.Delivery.Mode = lib.ScheduleDeliveryLocal },
			reason: lib.TriggerRefusedInvalid, says: "delivery"},
		{name: "another job key", src: settledSource(complianceSchedule()),
			edit:   func(s *lib.TriggerSubmit) { s.Delivery.JobKey = "other" },
			reason: lib.TriggerRefusedInvalid, says: "delivery"},
		{name: "silent when the schedule isn't", src: settledSource(complianceSchedule()),
			edit:   func(s *lib.TriggerSubmit) { s.Delivery.SilentWhenClean = false },
			reason: lib.TriggerRefusedInvalid, says: "delivery"},
		{name: "another deadline", src: settledSource(withTurns(complianceSchedule())),
			edit:   func(s *lib.TriggerSubmit) { s.MaxTurns, s.ActiveDeadlineSeconds = 250, 86400 },
			reason: lib.TriggerRefusedInvalid, says: "activeDeadlineSeconds"},
		{name: "another turn cap", src: settledSource(withTurns(complianceSchedule())),
			edit:   func(s *lib.TriggerSubmit) { s.MaxTurns, s.ActiveDeadlineSeconds = 1000, 3600 },
			reason: lib.TriggerRefusedInvalid, says: "maxTurns"},
		{name: "a turn cap on a script run", src: settledSource(withTurns(script)),
			edit: func(s *lib.TriggerSubmit) {
				s.Trigger.Script, s.Prompt, s.Skills = "compliance-audit", "Scheduled script run: compliance-audit (no model turn).", nil
				s.MaxTurns, s.ActiveDeadlineSeconds = 250, 3600
			},
			reason: lib.TriggerRefusedInvalid, says: "maxTurns"},
		{name: "a user schedule's run for someone else", src: settledSource(userSchedule()),
			edit:   asUser(func(s *lib.TriggerSubmit) { s.Creator.Subject = "hmac:ffffffffffffffffffffffffffffffff" }),
			reason: lib.TriggerRefusedInvalid, says: "creator"},
		{name: "a user schedule's run on another backend", src: settledSource(userSchedule()),
			edit:   asUser(func(s *lib.TriggerSubmit) { s.Creator.Backend = "slack" }),
			reason: lib.TriggerRefusedInvalid, says: "creator"},
		{name: "a user schedule's run naming no creator", src: settledSource(userSchedule()),
			edit:   asUser(func(s *lib.TriggerSubmit) { s.Creator = nil }),
			reason: lib.TriggerRefusedInvalid, says: "creator"},
		{name: "a user schedule with no creator annotations", src: settledSource(func() scheduleView {
			v := userSchedule()
			v.CreatedByBackend, v.CreatedBySubject = "", ""
			return v
		}()),
			edit:   asUser(func(s *lib.TriggerSubmit) { s.Creator = &lib.TriggerCreator{} }),
			reason: lib.TriggerRefusedInvalid, says: "creator"},
		{name: "a mismatch within the grace (an edit the watch hasn't delivered)",
			src: func() *fakeScheduleSource {
				f := settledSource(complianceSchedule())
				f.fresh["compliance-audit"] = true
				return f
			}(),
			edit:   func(s *lib.TriggerSubmit) { s.Profile = "cluster" },
			reason: lib.TriggerRefusedUnavailable, says: "profile"},
		{name: "a slot of a suspended schedule",
			src:    settledSource(func() scheduleView { v := complianceSchedule(); v.Suspend = true; return v }()),
			reason: lib.TriggerRefusedInvalid, says: "suspended"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			s := goodScheduleSubmit()
			if tc.edit != nil {
				tc.edit(&s)
			}
			reason, detail := scheduleCheck(tc.src, s, time.Now())
			if reason != tc.reason || !strings.Contains(detail, tc.says) {
				t.Fatalf("reason %q detail %q; want %q naming %q", reason, detail, tc.reason, tc.says)
			}
		})
	}
	if reason, _ := scheduleCheck(nil, goodScheduleSubmit(), time.Now()); reason != lib.TriggerRefusedUnavailable {
		t.Errorf("no source at all: reason %q; want unavailable, never open", reason)
	}
}

func agentScheduleUnstructured(name string, labels map[string]any, owners []any, spec map[string]any) *unstructured.Unstructured {
	meta := map[string]any{"name": name, "namespace": "kubeagents-system"}
	if labels != nil {
		meta["labels"] = labels
	}
	if owners != nil {
		meta["ownerReferences"] = owners
	}
	return &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": "kubeagents.x-k8s.io/v1alpha1", "kind": "AgentSchedule", "metadata": meta, "spec": spec,
	}}
}

func platformAgentOwner(controller bool) []any {
	return []any{map[string]any{"apiVersion": "kubeagents.x-k8s.io/v1alpha1", "kind": "PlatformAgent", "name": "platform-agent", "uid": "u1", "controller": controller}}
}

// The watch reads the namespace's AgentSchedules: built-in only with the
// label and a PlatformAgent as controller, nothing from another namespace,
// and nothing settles until the grace has passed since the sync or since the
// schedule's last event.
func TestTheInformerScheduleSourceReadsTheNamespacesSchedules(t *testing.T) {
	spec := map[string]any{"schedule": "0 * * * *", "profileRef": map[string]any{"name": "fleet-audit"},
		"prompt": "Run.", "skills": []any{"fleet-audit"}, "parameters": map[string]any{"dry_run": "true"}, "suspend": true,
		"delivery":              map[string]any{"mode": "local", "silentWhenClean": true, "jobKey": "audit"},
		"activeDeadlineSeconds": int64(3600), "maxTurns": int64(250)}
	builtin := map[string]any{agentScheduleOriginLabel: "builtin"}
	objs := []runtime.Object{
		agentScheduleUnstructured("real", builtin, platformAgentOwner(true), spec),
		agentScheduleUnstructured("labelled-not-owned", builtin, nil, spec),
		agentScheduleUnstructured("owned-not-controller", builtin, platformAgentOwner(false), spec),
		agentScheduleUnstructured("user", map[string]any{agentScheduleOriginLabel: "user"}, nil, spec),
	}
	objs[0].(*unstructured.Unstructured).SetAnnotations(map[string]string{agentScheduleRunNowAnnotation: "tok"})
	objs[0].(*unstructured.Unstructured).Object["status"] = map[string]any{"pendingSlot": map[string]any{"runNow": "older"}}
	objs[3].(*unstructured.Unstructured).SetAnnotations(map[string]string{
		agentScheduleCreatedByBackendAnnotation: "gchat", agentScheduleCreatedBySubjectAnnotation: "hmac:00"})
	other := agentScheduleUnstructured("elsewhere", builtin, platformAgentOwner(true), spec)
	other.SetNamespace("other-ns")
	objs = append(objs, other)
	scheme := runtime.NewScheme()
	client := dynamicfake.NewSimpleDynamicClientWithCustomListKinds(scheme,
		map[schema.GroupVersionResource]string{agentScheduleGVR: "AgentScheduleList"}, objs...)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	src := newInformerScheduleSource(ctx, client, "kubeagents-system", func(string, ...any) {})
	// clock is read under the lock that every stamp takes, so a stamp made
	// before it is no later than clock and every one after it is clock.
	src.mu.Lock()
	clock := time.Now()
	src.now = func() time.Time { return clock }
	src.mu.Unlock()
	waitFor(t, "the watch to sync", src.synced)
	// The sync and event clocks are what this test reads, so every settled
	// call below names a key whose first miss is long past.
	const oldKey = "schedule/kubeagents-system/real/0"
	src.mu.Lock()
	src.misses[oldKey] = clock.Add(-time.Hour)
	src.mu.Unlock()

	got, ok := src.get("real")
	if !ok || !got.Builtin || got.Profile != "fleet-audit" || got.Prompt != "Run." || !got.Suspend ||
		len(got.Skills) != 1 || got.Parameters["dry_run"] != "true" ||
		got.Delivery != (lib.ScheduleDelivery{Mode: "local", SilentWhenClean: true, JobKey: "audit"}) ||
		got.ActiveDeadlineSeconds != 3600 || got.MaxTurns != 250 || got.CreatedByBackend != "" ||
		!slices.Equal(got.RunNowTokens, []string{"tok", "older"}) {
		t.Fatalf("real = %+v, %v", got, ok)
	}
	if u, _ := src.get("user"); u.CreatedByBackend != "gchat" || u.CreatedBySubject != "hmac:00" {
		t.Errorf("user's creator = %q %q; want the annotations", u.CreatedByBackend, u.CreatedBySubject)
	}
	for _, name := range []string{"labelled-not-owned", "owned-not-controller", "user"} {
		if v, ok := src.get(name); !ok || v.Builtin {
			t.Errorf("%s = %+v, %v; want present and not built-in", name, v, ok)
		}
	}
	if _, ok := src.get("elsewhere"); ok {
		t.Error("a schedule in another namespace was read")
	}
	if src.settled("real", oldKey, clock) {
		t.Error("settled at the sync itself; want only after the grace")
	}
	if !src.settled("real", oldKey, clock.Add(scheduleCheckGrace)) || !src.settled("absent", oldKey, clock.Add(scheduleCheckGrace)) {
		t.Error("not settled once the grace has passed since the sync")
	}

	// A status write leaves the view, so the grace isn't restarted; an edit
	// to what the check reads restarts it, and by the time get returns the
	// edited view, settled already says it is fresh.
	later := clock.Add(scheduleCheckGrace)
	src.mu.Lock()
	src.now = func() time.Time { return later }
	src.mu.Unlock()
	res := client.Resource(agentScheduleGVR).Namespace("kubeagents-system")
	cur, err := res.Get(ctx, "real", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if err := unstructured.SetNestedField(cur.Object, "Succeeded", "status", "lastOutcome"); err != nil {
		t.Fatal(err)
	}
	if _, err := res.UpdateStatus(ctx, cur, metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the status write to reach the cache", func() bool {
		obj, ok, _ := src.informer.GetStore().GetByKey("kubeagents-system/real")
		if !ok {
			return false
		}
		got, _, _ := unstructured.NestedString(obj.(*unstructured.Unstructured).Object, "status", "lastOutcome")
		return got == "Succeeded"
	})
	if !src.settled("real", oldKey, later) {
		t.Error("a status write restarted the grace")
	}
	cur, err = res.Get(ctx, "real", metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if err := unstructured.SetNestedField(cur.Object, "Run something else.", "spec", "prompt"); err != nil {
		t.Fatal(err)
	}
	if _, err := res.Update(ctx, cur, metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	for deadline := time.Now().Add(30 * time.Second); ; {
		if time.Now().After(deadline) {
			t.Fatal("the edit never reached the cache")
		}
		v, _ := src.get("real")
		fresh := !src.settled("real", oldKey, later)
		if v.Prompt == "Run something else." {
			if !fresh {
				t.Fatal("get returned the edited view while settled still read the old one")
			}
			break
		}
		time.Sleep(time.Millisecond)
	}
	if !src.settled("real", oldKey, later.Add(scheduleCheckGrace)) {
		t.Error("not settled once the grace has passed since the edit")
	}
}

// The operator can act on a change before this watch delivers it: a run-now
// annotation on a schedule this watch last saw change long ago, or a new
// schedule. No event of this watch dates that change, so a refused key's own
// first miss starts a grace too: the key is unavailable until the grace has
// passed since then, and the operator's retries with it run the slot once the
// watch catches up. Past twice the grace a key is forgotten, and a key past
// the bound is never recorded, so it stays unavailable.
func TestAKeysFirstMissStartsItsOwnGrace(t *testing.T) {
	clock := time.Now()
	src := &informerScheduleSource{now: time.Now, events: map[string]time.Time{}, views: map[string]string{},
		misses: map[string]time.Time{}, syncedAt: clock.Add(-time.Hour)}
	src.events["quiet"] = clock.Add(-time.Hour)
	const key = "run-now/kubeagents-system/quiet/tok"
	if src.settled("quiet", key, clock) {
		t.Fatal("a key's first miss read as settled: the watch's lag would be answered invalid")
	}
	if src.settled("quiet", key, clock.Add(scheduleCheckGrace-time.Second)) {
		t.Error("settled within the grace of the key's first miss")
	}
	if !src.settled("quiet", key, clock.Add(scheduleCheckGrace)) {
		t.Error("not settled once the grace has passed since the key's first miss")
	}
	// Another key forgets one past twice the grace.
	if src.settled("quiet", "other", clock.Add(2*scheduleCheckGrace+time.Second)) {
		t.Error("a new key's first miss read as settled")
	}
	if _, kept := src.misses[key]; kept {
		t.Error("a key past twice the grace was kept")
	}
	// At the bound a new key isn't recorded, and stays unavailable.
	full := &informerScheduleSource{now: time.Now, events: map[string]time.Time{}, views: map[string]string{},
		misses: map[string]time.Time{}, syncedAt: clock.Add(-time.Hour)}
	for i := 0; i < scheduleMissesMax; i++ {
		full.misses[fmt.Sprintf("k%d", i)] = clock
	}
	for _, at := range []time.Time{clock, clock.Add(scheduleCheckGrace)} {
		if full.settled("quiet", "past-the-bound", at) {
			t.Errorf("a key past the bound read as settled at %v", at.Sub(clock))
		}
	}
	if len(full.misses) != scheduleMissesMax {
		t.Errorf("misses = %d, want the bound %d", len(full.misses), scheduleMissesMax)
	}
}

// Wired into the ingress, with the check on: a schedule the watch doesn't
// hold is refused before anything is recorded or minted, the schedule's own
// run goes on, and a run already published is answered with its task even
// after its schedule is gone.
func TestTheTriggerIngressRunsTheScheduleCheck(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) { c.ScheduleCheck = true })
	src := settledSource()
	tr.g.schedules = src
	s := goodScheduleSubmit()
	reply := tr.submit(t, "schedule", s)
	if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedInvalid || !strings.Contains(reply.Refused.Detail, "no AgentSchedule") {
		t.Fatalf("a schedule the watch doesn't hold: reply %+v", reply)
	}
	if n := len(tr.submissions()); n != 0 {
		t.Fatalf("a refused run published %d submission(s)", n)
	}
	if rec, _ := tr.g.reg.Get(context.Background(), "trigger:schedule/kubeagents-system/compliance-audit"); rec != nil && len(rec.TriggerPending) > 0 {
		t.Fatalf("a refused run left a pending attempt: %+v", rec.TriggerPending)
	}

	src.schedules["compliance-audit"] = complianceSchedule()
	first := tr.submit(t, "schedule", s)
	if first.Refused != nil || first.TaskID == "" {
		t.Fatalf("the schedule's own run: reply %+v", first)
	}
	delete(src.schedules, "compliance-audit")
	if again := tr.submit(t, "schedule", s); again.Refused != nil || again.TaskID != first.TaskID {
		t.Fatalf("a published run's retry after its schedule went: reply %+v; want task %s", again, first.TaskID)
	}

	// The check off (an operator that predates it): as before.
	off := startTriggerRig(t, nil)
	off.g.schedules = settledSource()
	if reply := off.submit(t, "schedule", goodScheduleSubmit()); reply.Refused != nil {
		t.Fatalf("with the check off: reply %+v", reply)
	}
}

// The operator's own submissions (a2a/lib's fixtures, which the operator's
// tests write) pass the check against the AgentSchedules they were rendered
// from, as the watch reads them: a field the operator sends in another
// spelling than the check compares would refuse every real run.
func TestTheOperatorsSubmissionsPassTheScheduleCheck(t *testing.T) {
	for sched, sub := range map[string]string{
		"../lib/testdata/rendered-trigger-schedule.json":        "../lib/testdata/rendered-trigger-submit.json",
		"../lib/testdata/rendered-trigger-schedule-script.json": "../lib/testdata/rendered-trigger-submit-script.json",
		"../lib/testdata/rendered-trigger-schedule-user.json":   "../lib/testdata/rendered-trigger-submit-user.json",
	} {
		raw, err := os.ReadFile(sched)
		if err != nil {
			t.Fatalf("%v\nRegenerate with: go test ./internal/controller/ -run 'Fixture' -update (in k8s-operator)", err)
		}
		u := &unstructured.Unstructured{}
		if err := u.UnmarshalJSON(raw); err != nil {
			t.Fatalf("%s: %v", sched, err)
		}
		view, ok := scheduleViewOf(u)
		if !ok {
			t.Fatalf("%s doesn't read as a schedule", sched)
		}
		body, err := os.ReadFile(sub)
		if err != nil {
			t.Fatal(err)
		}
		var s lib.TriggerSubmit
		if err := json.Unmarshal(body, &s); err != nil {
			t.Fatalf("%s: %v", sub, err)
		}
		if reason, detail := scheduleCheck(settledSource(view), s, time.Now()); reason != "" {
			t.Errorf("%s against %s: refused %s (%s)", sub, sched, reason, detail)
		}
	}
}

// An origin the schedule check has no provenance rule for fails closed.
func TestTheScheduleCheckRefusesAnOriginItHasNoRuleFor(t *testing.T) {
	src := settledSource(complianceSchedule())
	s := goodScheduleSubmit()
	s.Trigger.Origin = "imported"
	if reason, detail := scheduleCheck(src, s, time.Now()); reason != lib.TriggerRefusedInvalid || !strings.Contains(detail, "no rule") {
		t.Fatalf("an origin with no rule: %q %q; want invalid", reason, detail)
	}
}

// A user schedule's run needs the schedule Accepted at its current
// generation (#11140): not accepted, accepted for an older generation, or no
// verdict at all runs nothing, under its own reason once the view has
// settled and unavailable while it may lag. Built-in runs don't read it.
func TestAUserSchedulesRunNeedsItAcceptedAtItsGeneration(t *testing.T) {
	notAccepted := func(edit func(*scheduleView)) scheduleView {
		v := userSchedule()
		edit(&v)
		return v
	}
	for name, v := range map[string]scheduleView{
		"refused":                         notAccepted(func(v *scheduleView) { v.Accepted, v.AcceptedAtGeneration = false, false }),
		"accepted at an older generation": notAccepted(func(v *scheduleView) { v.AcceptedAtGeneration = false }),
	} {
		t.Run(name, func(t *testing.T) {
			reason, detail := scheduleCheck(settledSource(v), userSubmit(), time.Now())
			if reason != lib.TriggerRefusedNotAccepted || !strings.Contains(detail, "isn't Accepted at its current generation") {
				t.Fatalf("settled: %q %q", reason, detail)
			}
			fresh := settledSource(v)
			fresh.fresh[v.Name] = true
			if reason, _ := scheduleCheck(fresh, userSubmit(), time.Now()); reason != lib.TriggerRefusedUnavailable {
				t.Fatalf("lagging view: %q, want unavailable", reason)
			}
		})
	}
	if reason, detail := scheduleCheck(settledSource(userSchedule()), userSubmit(), time.Now()); reason != "" {
		t.Fatalf("an accepted user schedule's run: %q %q", reason, detail)
	}
	builtin := complianceSchedule()
	if reason, detail := scheduleCheck(settledSource(builtin), goodScheduleSubmit(), time.Now()); reason != "" {
		t.Fatalf("a built-in run with no Accepted verdict in the view: %q %q", reason, detail)
	}
}

// The view reads Accepted at the generation from the object: True with the
// object's generation as its observedGeneration, and nothing else.
func TestTheScheduleViewReadsAcceptedAtItsGeneration(t *testing.T) {
	for name, c := range map[string]struct {
		cond map[string]any
		want bool
	}{
		"true at the generation":      {map[string]any{"type": "Accepted", "status": "True", "observedGeneration": int64(3)}, true},
		"true at an older generation": {map[string]any{"type": "Accepted", "status": "True", "observedGeneration": int64(2)}, false},
		"true with no generation":     {map[string]any{"type": "Accepted", "status": "True"}, false},
		"false at the generation":     {map[string]any{"type": "Accepted", "status": "False", "observedGeneration": int64(3)}, false},
		"no Accepted condition":       {map[string]any{"type": "Submitted", "status": "True", "observedGeneration": int64(3)}, false},
	} {
		t.Run(name, func(t *testing.T) {
			u := agentScheduleUnstructured("user", map[string]any{agentScheduleOriginLabel: "user"}, nil,
				map[string]any{"schedule": "0 * * * *", "profileRef": map[string]any{"name": "fleet-audit"}, "prompt": "Run."})
			u.SetGeneration(3)
			u.Object["status"] = map[string]any{"conditions": []any{c.cond}}
			v, ok := scheduleViewOf(u)
			if !ok || v.AcceptedAtGeneration != c.want {
				t.Fatalf("ok %v, AcceptedAtGeneration %v, want %v", ok, v.AcceptedAtGeneration, c.want)
			}
		})
	}
}
