package gateway

import (
	"context"
	"encoding/json"
	"slices"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// triageOffers is a triage report that offers options (lib.ActionableReport).
const triageOffers = "## What's wrong\nOOMKilled at 64Mi.\n\n## What to do\n- **Option A (Raise the limit):** edit it.\n"

// triageRig is a threadRig whose install takes a thread delivery from the
// sources named.
func triageRig(t *testing.T, sources ...string) (*rig, *threadedReporter, *incidentRecorder) {
	t.Helper()
	r := startRigWith(t, func(c *Config) { c.TriggerThreadSources = sources })
	home := &threadedReporter{}
	incidents := &incidentRecorder{}
	r.g.setHomeReporters(home)
	r.g.scheduleClock = (&testClock{at: time.Date(2026, 11, 16, 9, 0, 0, 0, time.UTC)}).now
	r.g.reportIncidents = incidents
	return r, home, incidents
}

// deliverTriage delivers one finished run of trigger, a thread delivery
// under a2a-triage, that ended in state with result.
func deliverTriage(t *testing.T, r *rig, taskID, trigger string, state lib.TaskState, result string) {
	t.Helper()
	d := threadDelivery()
	d.IncidentSource = lib.IncidentSourceTriage
	rec, ref, s := threadRun(taskID, d)
	rec.Key = triggerConversationPrefix + trigger + "/" + taskID
	ref.Requester.Subject = trigger
	s.Status.State = state
	r.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, result, terminalTry{redeliverable: false, delivery: 1})
}

// TestATriageReportIsKeptOnlyWhenTheRunCompletedAndOffersOptions: under
// a2a-triage, held to an apply source's standard, a completed run's report that offers
// options is kept and relayed under it. A report that offers nothing and a
// run that did not complete are posted as before, but keep no row and are
// relayed as any other report, so a failure notice is never one to apply.
func TestATriageReportIsKeptOnlyWhenTheRunCompletedAndOffersOptions(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name   string
		state  lib.TaskState
		result string
		kept   bool
	}{
		{"completed, offers options", lib.StateCompleted, triageOffers, true},
		{"completed, offers nothing", lib.StateCompleted, "## What's wrong\nNothing broke.\n\n## What to do\n- Wait for the rollout.\n", false},
		{"completed, no format", lib.StateCompleted, "Triage: the pod is out of memory.", false},
		{"failed", lib.StateFailed, triageOffers, false},
		{"canceled", lib.StateCanceled, triageOffers, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			r, home, incidents := triageRig(t, "event-watcher")
			deliverTriage(t, r, "task-000000000000a001", "event-watcher/k8s-event", tc.state, tc.result)
			if posts := home.all(); len(posts) != 1 || posts[0].thread != alertThreadTS {
				t.Fatalf("posts = %+v, want the report posted in the alert's thread either way", posts)
			}
			wantRelay, wantSources := "", []string(nil)
			if tc.kept {
				wantRelay, wantSources = lib.IncidentSourceTriage, []string{lib.IncidentSourceTriage}
			}
			if got := incidents.keptSources(); !slices.Equal(got, wantSources) {
				t.Errorf("kept under %v, want %v", got, wantSources)
			}
			if got := home.relayedSources(); len(got) != 1 || got[0] != wantRelay {
				t.Errorf("relayed under %q, want %q", got, wantRelay)
			}
		})
	}
}

// TestAFailedTriageRunWhoseNoticeOffersOptionsIsNotKept: a run that did
// not complete is refused on its state alone. A failed run's notice carries
// its reason, here a report that offers options, so the posted text passes
// the report check and only the state keeps it off a2a-triage. (A cancel's
// notice never carries a report: it is bare or a fixed sentence.)
func TestAFailedTriageRunWhoseNoticeOffersOptionsIsNotKept(t *testing.T) {
	t.Parallel()
	r, home, incidents := triageRig(t, "event-watcher")
	d := threadDelivery()
	d.IncidentSource = lib.IncidentSourceTriage
	const taskID, trigger = "task-000000000000a006", "event-watcher/k8s-event"
	rec, ref, s := threadRun(taskID, d)
	rec.Key = triggerConversationPrefix + trigger + "/" + taskID
	ref.Requester.Subject = trigger
	s.Status.State = lib.StateFailed
	s.Status.Message = &lib.Message{Role: "agent", MessageID: "m-" + taskID, Parts: []lib.Part{{Kind: "text", Text: triageOffers}}}
	r.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, triageOffers, terminalTry{redeliverable: false, delivery: 1})
	posts := home.all()
	if len(posts) != 1 {
		t.Fatalf("posts = %+v, want the notice posted in the alert's thread", posts)
	}
	if !lib.ActionableReport(posts[0].text) {
		t.Fatalf("the posted notice %q offers no options; the test does not isolate the state check", posts[0].text)
	}
	if got := incidents.keptSources(); len(got) != 0 {
		t.Errorf("kept under %v, want none", got)
	}
	if got := home.relayedSources(); len(got) != 1 || got[0] != "" {
		t.Errorf("relayed under %q, want none", got)
	}
}

// TestATriageReportOfAnotherTriggerIsNotKept: a2a-triage is kept only for a
// triage trigger from a source the install takes a thread delivery from,
// read where the row is written: a source dropped from
// A2A_TRIGGER_THREAD_SOURCES since the submission, or a trigger that is not
// a triage one, keeps no row and is relayed as any other report.
func TestATriageReportOfAnotherTriggerIsNotKept(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name, trigger string
		sources       []string
	}{
		{"a source off A2A_TRIGGER_THREAD_SOURCES", "event-watcher/k8s-event", []string{"drift-detector"}},
		{"no thread source at all", "event-watcher/k8s-event", nil},
		{"a schedule's trigger", "schedule/compliance-audit", []string{"schedule"}},
		{"another kind on a triage source", "event-watcher/gitops-drift", []string{"event-watcher"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			r, home, incidents := triageRig(t, tc.sources...)
			deliverTriage(t, r, "task-000000000000a002", tc.trigger, lib.StateCompleted, triageOffers)
			if got := incidents.keptSources(); len(got) != 0 {
				t.Errorf("kept under %v, want none", got)
			}
			if got := home.relayedSources(); len(got) != 1 || got[0] != "" {
				t.Errorf("relayed under %q, want none", got)
			}
		})
	}
}

// TestEachTriageTriggerIsKept: the conformance rows, one per trigger on the
// list (lib.TriageIncidentTrigger), the stall watch's triage/stall-watch
// among them, each kept under a2a-triage with its source on
// A2A_TRIGGER_THREAD_SOURCES.
func TestEachTriageTriggerIsKept(t *testing.T) {
	t.Parallel()
	for _, trigger := range []string{"event-watcher/k8s-event", "drift-detector/gitops-drift", "triage/stall-watch"} {
		t.Run(trigger, func(t *testing.T) {
			t.Parallel()
			r, home, incidents := triageRig(t, "event-watcher", "drift-detector", "triage")
			deliverTriage(t, r, "task-000000000000a003", trigger, lib.StateCompleted, triageOffers)
			if got := incidents.keptSources(); len(got) != 1 || got[0] != lib.IncidentSourceTriage {
				t.Errorf("kept under %v, want [%s]", got, lib.IncidentSourceTriage)
			}
			if got := home.relayedSources(); len(got) != 1 || got[0] != lib.IncidentSourceTriage {
				t.Errorf("relayed under %q, want %s", got, lib.IncidentSourceTriage)
			}
		})
	}
}

// TestAnotherThreadSourceIsKeptAsBefore: a thread delivery under any source
// but a2a-triage is kept and relayed as before the triage gate, a failure
// notice included.
func TestAnotherThreadSourceIsKeptAsBefore(t *testing.T) {
	t.Parallel()
	r, home, incidents := triageRig(t, "event-watcher")
	d := threadDelivery()
	const taskID = "task-000000000000a004"
	rec, ref, s := threadRun(taskID, d)
	ref.Requester.Subject = "event-watcher/k8s-event"
	s.Status.State = lib.StateFailed
	r.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, "", terminalTry{redeliverable: false, delivery: 1})
	if got := incidents.keptSources(); len(got) != 1 || got[0] != threadDelivSrc {
		t.Errorf("kept under %v, want [%s]", got, threadDelivSrc)
	}
	if got := home.relayedSources(); len(got) != 1 || got[0] != "" {
		t.Errorf("relayed under %q, want none", got)
	}
}

// TestATriageSourceIsRefusedAtIngressOffATriageTrigger: a submission naming
// a2a-triage is refused unless its trigger is a triage trigger and its
// source one the install takes a thread delivery from; a triage trigger's
// is taken.
func TestATriageSourceIsRefusedAtIngressOffATriageTrigger(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) {
		c.TriggerEventKinds = []string{"event-watcher/k8s-event", "drift-detector/gitops-drift", "watcher/k8s-event"}
		c.TriggerThreadSources = []string{"schedule", "event-watcher", "watcher"}
	})
	tr.g.setHomeReporters(&threadedReporter{})
	recordAlertThread(t, tr.g, threadedHomeID, alertThreadTS)
	triage := func(s lib.TriggerSubmit) lib.TriggerSubmit {
		s.Delivery = threadDelivery()
		s.Delivery.IncidentSource = lib.IncidentSourceTriage
		return s
	}
	event := func(source, kind, token string) lib.TriggerSubmit {
		s := goodEventSubmit(kind, token)
		s.Trigger.Name = source + "/" + kind
		s.IdempotencyKey = source + "/" + kind + "/" + token
		return triage(s)
	}
	for _, tc := range []struct {
		name, source string
		body         lib.TriggerSubmit
	}{
		{"a schedule's trigger, its source trusted for threads", "schedule", triage(goodScheduleSubmit())},
		{"an event source trusted for threads, not a triage trigger", "watcher", event("watcher", "k8s-event", "w-1")},
		{"a triage trigger whose source is off A2A_TRIGGER_THREAD_SOURCES", "drift-detector", event("drift-detector", "gitops-drift", "d-1")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			before := len(tr.submissions())
			reply := tr.submit(t, tc.source, tc.body)
			if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedInvalid || reply.TaskID != "" {
				t.Fatalf("reply = %+v, want invalid", reply)
			}
			time.Sleep(100 * time.Millisecond)
			if n := len(tr.submissions()); n != before {
				t.Fatalf("%d submissions published by the refusal", n-before)
			}
		})
	}
	reply := tr.submit(t, "event-watcher", event("event-watcher", "k8s-event", "e-1"))
	if reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("a triage trigger's submission: reply = %+v, want a task", reply)
	}
}

// TestTheTriageGateReadsTheRunsState: the gate refuses a run that did not
// complete even when its text offers options, so a run that failed after
// writing a report is never kept under a2a-triage.
func TestTheTriageGateReadsTheRunsState(t *testing.T) {
	t.Parallel()
	r, _, _ := triageRig(t, "event-watcher")
	report := ScheduledReport{TriggerName: "event-watcher/k8s-event", State: lib.StateCompleted, Text: triageOffers}
	if why := r.g.triageIncidentRefusal(report); why != "" {
		t.Fatalf("a completed run's report refused: %s", why)
	}
	report.State = lib.StateFailed
	if why := r.g.triageIncidentRefusal(report); why == "" {
		t.Fatal("a failed run's report taken")
	}
}

// teamsThreadedReporter is a threadedReporter on Teams, whose posts the
// bridge keeps no incident row for (incidentKeptOn).
type teamsThreadedReporter struct{ threadedReporter }

func (f *teamsThreadedReporter) homeChannel() string { return teamsHomeID }

func (f *teamsThreadedReporter) Backend() string { return lib.NotifyPlatformTeams }

func (f *teamsThreadedReporter) postHomeReport(ctx context.Context, home, thread, text string, chat json.RawMessage, incidentSource string) (homePost, error) {
	post, err := f.threadedReporter.postHomeReport(ctx, home, thread, text, chat, incidentSource)
	post.Platform = lib.NotifyPlatformTeams
	return post, err
}

// TestATeamsTriageReportIsNotRelayedUnderTheTriageSource: the bridge keeps
// no Teams incident row, so a triage report posted into a Teams thread,
// though it passes the gate, is relayed with no source: an apply under it
// is never framed as one with a row to act on.
func TestATeamsTriageReportIsNotRelayedUnderTheTriageSource(t *testing.T) {
	t.Parallel()
	r, _, incidents := triageRig(t, "event-watcher")
	home := &teamsThreadedReporter{}
	d := threadDelivery()
	d.Platform, d.ChatID, d.ThreadID = lib.NotifyPlatformTeams, teamsHomeID, teamsAlertThread
	d.IncidentSource = lib.IncidentSourceTriage
	report := ScheduledReport{Text: triageOffers, TriggerName: "event-watcher/k8s-event", State: lib.StateCompleted, JobKey: "job", TaskID: "task-000000000000a005"}
	if why := r.g.triageIncidentRefusal(report); why != "" {
		t.Fatalf("the report does not pass the gate: %s", why)
	}
	if _, err := r.g.postThreadDelivery(context.Background(), home, teamsHomeID, d, report, "corr-1"); err != nil {
		t.Fatal(err)
	}
	if got := home.relayedSources(); len(got) != 1 || got[0] != "" {
		t.Errorf("relayed under %q, want none", got)
	}
	if got := incidents.keptSources(); len(got) != 0 {
		t.Errorf("kept under %v, want none", got)
	}
}
