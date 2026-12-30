package gateway

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// scheduleViewOf reads a migrated schedule's provenance off the AgentSchedule
// itself (#9880): Migrated only with both marks, and Accepted only with the
// Accepted condition's status True. Everything else reads as no.
func TestTheScheduleViewReadsTheMigrationMarksAndAccepted(t *testing.T) {
	spec := map[string]any{"schedule": "0 3 * * *", "profileRef": map[string]any{"name": "fleet-audit"}, "prompt": "Run."}
	build := func(label, jobID string, accepted any) scheduleView {
		t.Helper()
		labels := map[string]any{}
		if label != "" {
			labels[agentScheduleMigratedFromLabel] = label
		}
		u := agentScheduleUnstructured("nightly-digest", labels, nil, spec)
		if jobID != "" {
			u.SetAnnotations(map[string]string{agentScheduleMigratedJobIDAnnotation: jobID})
		}
		if accepted != nil {
			u.Object["status"] = map[string]any{"conditions": []any{
				map[string]any{"type": "Ready", "status": "True"},
				map[string]any{"type": agentScheduleAcceptedCondition, "status": accepted, "reason": "ScheduleValid"},
			}}
		}
		v, ok := scheduleViewOf(u)
		if !ok {
			t.Fatal("scheduleViewOf refused a well-formed AgentSchedule")
		}
		return v
	}
	if v := build("hermes-cron", "job-1", "True"); !v.Migrated || !v.Accepted || v.Builtin {
		t.Fatalf("both marks and Accepted True: %+v", v)
	}
	for name, c := range map[string]struct {
		label, jobID           string
		accepted               any
		migrated, wantAccepted bool
	}{
		"no label":           {"", "job-1", "True", false, true},
		"no job id":          {"hermes-cron", "", "True", false, true},
		"no marks":           {"", "", "True", false, true},
		"Accepted False":     {"hermes-cron", "job-1", "False", true, false},
		"Accepted Unknown":   {"hermes-cron", "job-1", "Unknown", true, false},
		"Accepted lowercase": {"hermes-cron", "job-1", "true", true, false},
		"no Accepted":        {"hermes-cron", "job-1", nil, true, false},
	} {
		if v := build(c.label, c.jobID, c.accepted); v.Migrated != c.migrated || v.Accepted != c.wantAccepted {
			t.Errorf("%s: migrated %v accepted %v; want %v %v", name, v.Migrated, v.Accepted, c.migrated, c.wantAccepted)
		}
	}
}

// The mark names are the operator's own (k8s-operator/internal/controller,
// the provenance policy, which cronmigrate also uses),
// restated here since the gateway doesn't import the operator.
func TestTheMigrationMarksAreTheOperators(t *testing.T) {
	src, err := os.ReadFile(filepath.Join("..", "..", "k8s-operator", "internal", "controller", "agentschedule_provenance_policy.go"))
	if err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]string{
		"MigratedFromLabel":       agentScheduleMigratedFromLabel,
		"MigratedJobIDAnnotation": agentScheduleMigratedJobIDAnnotation,
	} {
		found := false
		for _, line := range strings.Split(string(src), "\n") {
			fields := strings.Fields(line)
			if len(fields) >= 3 && fields[0] == name && fields[1] == "=" && fields[2] == `"`+want+`"` {
				found = true
			}
		}
		if !found {
			t.Errorf("controller.%s is not %q", name, want)
		}
	}
}
