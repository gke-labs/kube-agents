package controller

import (
	"slices"
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// spec.schedules suspends a roster job and the built-in row that replaces it
// by the same name, so once a job's row is live the operator applies the
// suspension itself, with no Hermes cron tick running (#10784). For every job
// a row is to replace (a replaced gate; a job that retires with Hermes gets
// no row): an override suspends its replacing row and unsuspends it again,
// suspendAll suspends it, and an override saying false outranks suspendAll.
// The rig is the operator's renderer alone: no agent pod, so no tick.
func TestASuspensionReachesTheRowThatReplacesItsJob(t *testing.T) {
	replaced := 0
	for _, id := range hermesCronShippedRoster {
		if !hermesCronGates[id].replaced {
			continue
		}
		replaced++
		row := builtinTestRow(id, func(r *builtinSchedule) { r.ReplacesHermes = true })
		agent := builtinTestAgent(agentv1alpha1.AgentScheduleOverride{Name: id, Suspend: true})
		g := newBuiltinRig(t, agent, []builtinSchedule{row})
		g.pass(t)
		if s, _ := g.get(t, id); !s.Spec.Suspend {
			t.Fatalf("%s: an override suspending the job left its replacing row running", id)
		}
		agent.Spec.Schedules.Overrides[0].Suspend = false
		g.pass(t)
		if s, _ := g.get(t, id); s.Spec.Suspend {
			t.Fatalf("%s: an override saying false left its replacing row suspended", id)
		}
		agent.Spec.Schedules.Overrides = nil
		agent.Spec.Schedules.SuspendAll = true
		g.pass(t)
		if s, _ := g.get(t, id); !s.Spec.Suspend {
			t.Fatalf("%s: suspendAll left its replacing row running", id)
		}
		agent.Spec.Schedules.Overrides = []agentv1alpha1.AgentScheduleOverride{{Name: id, Suspend: false}}
		g.pass(t)
		if s, _ := g.get(t, id); s.Spec.Suspend {
			t.Fatalf("%s: suspendAll outranked an override saying false", id)
		}
	}
	if replaced == 0 {
		t.Fatal("no replaced gate: the test checked nothing")
	}
}

// A row that sets ReplacesHermes must carry the name of a job the roster
// ships, the name an override suspends both by; one named for no shipped job
// is a problem the shipped table can't have.
func TestAReplacingRowIsNamedForAShippedJob(t *testing.T) {
	for _, id := range imageCronJobIDs {
		if !slices.Contains(hermesCronShippedRoster, id) {
			t.Fatalf("%s is in the image's roster but not hermesCronShippedRoster", id)
		}
	}
	bad := builtinTestRow("compliance-audit-v2", func(r *builtinSchedule) { r.ReplacesHermes = true })
	if got := strings.Join(hermesCronLiveRowProblems([]builtinSchedule{bad}), "; "); !strings.Contains(got, "ships no Hermes cron job of that name") {
		t.Fatalf("a replacing row named for no shipped job: problems %q", got)
	}
	for _, row := range builtinSchedules(&agentv1alpha1.PlatformAgent{}) {
		if row.ReplacesHermes && !slices.Contains(hermesCronShippedRoster, row.Name) {
			t.Errorf("shipped row %s replaces a Hermes job the roster doesn't ship", row.Name)
		}
	}
}
