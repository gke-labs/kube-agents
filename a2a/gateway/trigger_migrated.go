package gateway

import (
	"context"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The PlatformAgent condition the operator sets while the provenance policy
// that holds a migrated schedule's marks and spec to the operator (#9910) is
// in place, exactly as shipped (#9880).
const (
	provenancePolicyCondition = "ProvenancePolicy"
	conditionStatusTrue       = "True"
)

// migratedRunRefusal says why a migrated schedule's run may not go at
// unattended now, or "" (#9880). The schedule check must be on, since it is
// what holds the run to an accepted, creatorless schedule with both provenance
// marks; and the install's PlatformAgent must report ProvenancePolicy True. A
// PlatformAgent the gateway can't read is unavailable, which the operator
// retries at a later slot; every other answer but True refuses. Nothing falls
// back to another tier.
func (g *Gateway) migratedRunRefusal(ctx context.Context) (reason, detail string) {
	if !g.cfg.ScheduleCheck {
		return lib.TriggerRefusedTierNotAllowed, "a migrated schedule's run goes at unattended only while the gateway checks schedules (A2A_SCHEDULE_CHECK), and it doesn't"
	}
	if g.usage == nil {
		// No reader at all is a misconfiguration (no PLATFORM_AGENT_NAME or
		// owner Deployment, or no in-cluster config), not a passing outage:
		// refused, not retried.
		return lib.TriggerRefusedTierNotAllowed, "the gateway has no PlatformAgent reader (set PLATFORM_AGENT_NAME or A2A_OWNER_DEPLOYMENT), so it can't tell whether the provenance policy is in place"
	}
	cr, err := g.usage.PlatformAgent(ctx)
	if err != nil {
		return lib.TriggerRefusedUnavailable, "the gateway couldn't read its PlatformAgent to see whether the provenance policy is in place"
	}
	if !platformAgentConditionTrue(cr, provenancePolicyCondition) {
		return lib.TriggerRefusedTierNotAllowed, "the PlatformAgent doesn't report the provenance policy in place (" + provenancePolicyCondition + " is not True), so a migrated schedule's run can't go at unattended"
	}
	return "", ""
}

// platformAgentConditionTrue reports whether the PlatformAgent's status lists
// the condition with status True. Anything malformed or missing is false.
func platformAgentConditionTrue(cr map[string]any, condition string) bool {
	status, _ := cr["status"].(map[string]any)
	conditions, _ := status["conditions"].([]any)
	for _, c := range conditions {
		m, _ := c.(map[string]any)
		if t, _ := m["type"].(string); t == condition {
			s, _ := m["status"].(string)
			return s == conditionStatusTrue
		}
	}
	return false
}
