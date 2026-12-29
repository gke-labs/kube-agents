package gateway

import (
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// triageSubmit is an event submission from source with kind, to profile.
func triageSubmit(source, kind, token, profile string) lib.TriggerSubmit {
	return lib.TriggerSubmit{
		Trigger:        lib.TriggerClaim{Name: source + "/" + kind, Origin: lib.TriggerOriginBuiltin},
		IdempotencyKey: source + "/" + kind + "/" + token,
		Profile:        profile,
		Prompt:         "Triage the event.",
		Parameters:     map[string]string{"project": "p1", "location": "us-central1", "cluster": "c1"},
		Delivery:       lib.ScheduleDelivery{Mode: lib.ScheduleDeliveryChat, JobKey: kind},
	}
}

// startTriageRig is a trigger rig that admits the watchers' three kinds, the
// gateway's own triage/stall-watch, cross-source kinds from the watchers'
// sources (the stall watch's kind among them), and an alert route's, and
// knows the triage profile as the chart renders it: the unattended tier
// alone, and the cluster persona's parameters.
func startTriageRig(t *testing.T) *triggerRig {
	t.Helper()
	tr := startTriggerRig(t, func(c *Config) {
		c.TriggerEventKinds = []string{
			"event-watcher/k8s-event", "event-watcher/ccc-stockout", "drift-detector/gitops-drift", "triage/stall-watch",
			"event-watcher/gitops-drift", "drift-detector/ccc-stockout", "event-watcher/stall-watch", "alert-webhook/pager",
		}
	})
	tr.g.profiles.put(triageProfileName, &lib.AgentCard{Name: triageProfileName, Tiers: []string{"unattended"}, Parameters: clusterParams})
	return tr
}

// The triage profile takes a run from the event watcher's k8s-event and
// ccc-stockout triggers and the drift detector's gitops-drift trigger, each
// at unattended. The gateway's own triage/stall-watch trigger is taken only
// for the scheduled script run it names (trigger_triage_ingress_test.go).
func TestTheTriageProfileTakesTheWatchersOwnTriggers(t *testing.T) {
	tr := startTriageRig(t)
	for i, s := range []lib.TriggerSubmit{
		triageSubmit("event-watcher", "k8s-event", "e1", triageProfileName),
		triageSubmit("event-watcher", "ccc-stockout", "c1", triageProfileName),
		triageSubmit("drift-detector", "gitops-drift", "d1", triageProfileName),
	} {
		source, _, _ := strings.Cut(s.Trigger.Name, "/")
		reply := tr.submit(t, source, s)
		if reply.Refused != nil || reply.TaskID != triggerTaskID(s.IdempotencyKey, 0) {
			t.Fatalf("%s: reply = %+v", s.Trigger.Name, reply)
		}
		waitFor(t, "the submission", func() bool { return len(tr.submissions()) == i+1 })
		if want := lib.TaskSubmitSubject(triageProfileName, "unattended", lib.SubmitKindTop, reply.TaskID); tr.submissions()[i].Subject != want {
			t.Fatalf("%s: published on %s, want %s", s.Trigger.Name, tr.submissions()[i].Subject, want)
		}
	}
}

// Any other trigger naming the triage profile is refused before anything
// starts, though the card lists unattended and the install admits the kind:
// a schedule, an alert route, a watcher's source with the other watcher's
// kind, and the stall watch's kind from a source other than the gateway's
// own triage source. The same alert route's run on another profile is taken, so
// the rule is the triage profile's alone.
func TestTheTriageProfileRefusesEveryOtherTrigger(t *testing.T) {
	tr := startTriageRig(t)
	schedule := goodScheduleSubmit()
	schedule.Profile = triageProfileName
	schedule.Skills = nil
	schedule.Parameters = map[string]string{"project": "p1", "location": "us-central1", "cluster": "c1"}
	for _, c := range []struct {
		source string
		s      lib.TriggerSubmit
	}{
		{"schedule", schedule},
		{"alert-webhook", triageSubmit("alert-webhook", "pager", "a1", triageProfileName)},
		{"event-watcher", triageSubmit("event-watcher", "gitops-drift", "x1", triageProfileName)},
		{"drift-detector", triageSubmit("drift-detector", "ccc-stockout", "x2", triageProfileName)},
		{"event-watcher", triageSubmit("event-watcher", "stall-watch", "x3", triageProfileName)},
	} {
		reply := tr.submit(t, c.source, c.s)
		if reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedInvalid || reply.TaskID != "" {
			t.Fatalf("%s: reply = %+v, want invalid", c.s.Trigger.Name, reply)
		}
		// The refusal names what it refused and the comma-separated
		// allowed triggers, so a misrouted run is diagnosable from the
		// reply alone.
		wantAllowed := strings.Join(triageProfileTriggers, ", ")
		if d := reply.Refused.Detail; !strings.Contains(d, strconv.Quote(c.s.Trigger.Name)) || !strings.Contains(d, strconv.Quote(c.source)) || !strings.Contains(d, triageProfileName) || !strings.Contains(d, wantAllowed) {
			t.Errorf("%s: detail %q does not name the refused trigger, its source, the profile, and allowed list %q", c.s.Trigger.Name, d, wantAllowed)
		}
	}
	time.Sleep(200 * time.Millisecond)
	if n := len(tr.submissions()); n != 0 {
		t.Fatalf("%d submissions published", n)
	}
	if reply := tr.submit(t, "alert-webhook", triageSubmit("alert-webhook", "pager", "a2", "cluster")); reply.Refused != nil {
		t.Fatalf("the alert route's run on cluster refused: %+v", reply.Refused)
	}
}

// A triage profile made by hand, without the chart value that turns the
// watchers' submissions on, fails closed: the install admits none of the
// watchers' kinds, so the watchers' runs are refused, and the profile's own
// rule still refuses a schedule's.
func TestAHandMadeTriageProfileWithoutTheSwitchTakesNoRun(t *testing.T) {
	tr := startTriggerRig(t, func(c *Config) { c.TriggerEventKinds = nil })
	tr.g.profiles.put(triageProfileName, &lib.AgentCard{Name: triageProfileName, Tiers: []string{"unattended"}, Parameters: clusterParams})
	schedule := goodScheduleSubmit()
	schedule.Profile = triageProfileName
	schedule.Skills = nil
	schedule.Parameters = map[string]string{"project": "p1", "location": "us-central1", "cluster": "c1"}
	for _, c := range []struct {
		source string
		s      lib.TriggerSubmit
	}{
		{"event-watcher", triageSubmit("event-watcher", "k8s-event", "h1", triageProfileName)},
		{"event-watcher", triageSubmit("event-watcher", "ccc-stockout", "h3", triageProfileName)},
		{"drift-detector", triageSubmit("drift-detector", "gitops-drift", "h2", triageProfileName)},
		{"schedule", schedule},
	} {
		if reply := tr.submit(t, c.source, c.s); reply.Refused == nil || reply.TaskID != "" {
			t.Fatalf("%s: reply = %+v, want refused", c.s.Trigger.Name, reply)
		}
	}
	time.Sleep(200 * time.Millisecond)
	if n := len(tr.submissions()); n != 0 {
		t.Fatalf("%d submissions published", n)
	}
}

// The gateway's triage/stall-watch name is bound to the triage source: the
// same name submitted on any other source's subject is refused as invalid
// before the profile rule is reached, so the triage profile takes the stall
// watch's kind from the gateway's own source alone.
func TestTheStallWatchTriageTriggerIsTakenOnlyOnTheTriageSource(t *testing.T) {
	tr := startTriageRig(t)
	for _, source := range []string{"event-watcher", "drift-detector", "alert-webhook"} {
		s := triageSubmit("triage", "stall-watch", "o-"+source, triageProfileName)
		if reply := tr.submit(t, source, s); reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedInvalid || reply.TaskID != "" {
			t.Fatalf("triage/stall-watch on %s: reply = %+v, want invalid", source, reply)
		}
	}
	time.Sleep(200 * time.Millisecond)
	if n := len(tr.submissions()); n != 0 {
		t.Fatalf("%d submissions published", n)
	}
}
