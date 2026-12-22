package controller

import (
	"slices"
	"strings"
	"testing"
)

// The gateway publishes on one trigger submit subject, the triage source's,
// and only with the watchers' submit switch on (#10779): never the wildcard,
// never another source's, and it subscribes no trigger reply namespace.
func TestTheGatewaysTriageSubmitGrantIsOneSubjectBehindTheSwitch(t *testing.T) {
	for _, on := range []bool{false, true} {
		agent := a2aTestAgent()
		withTriageWatcherSubmit(agent, on)
		id := gatewayIdentity(agent, "kubeagents-system")
		var submits []string
		for _, p := range id.publish {
			if strings.HasPrefix(p, "a2a.trigger.") && strings.HasSuffix(p, ".submit") {
				submits = append(submits, p)
			}
		}
		want := []string(nil)
		if on {
			want = []string{a2aTriggerTriageSubmit}
		}
		if !slices.Equal(submits, want) {
			t.Errorf("switch %t: the gateway publishes trigger submits %v, want %v", on, submits, want)
		}
		if a2aTriggerTriageSubmit != "a2a.trigger.triage.submit" {
			t.Errorf("the triage submit subject is %q", a2aTriggerTriageSubmit)
		}
		for _, s := range id.subscribe {
			if strings.HasPrefix(s, "a2a.trigger.reply.") {
				t.Errorf("switch %t: the gateway subscribes trigger replies on %q", on, s)
			}
		}
	}
}

// The operator still holds the schedule source's submit alone: the
// gateway's grant adds the triage source and takes nothing from the
// operator's.
func TestTheOperatorKeepsTheScheduleSubmitWithTheGatewaysTriageGrant(t *testing.T) {
	agent := a2aTestAgent()
	withTriageWatcherSubmit(agent, true)
	for _, id := range a2aIdentities(agent) {
		for _, p := range id.publish {
			switch {
			case p == a2aTriggerSubmitWildcard:
				t.Errorf("%s publishes the trigger submit wildcard", id.user)
			case p == a2aTriggerScheduleSubmit && id.user == a2aGatewayUser:
				t.Errorf("the gateway publishes the schedule source's submit")
			case p == a2aTriggerTriageSubmit && id.user != a2aGatewayUser:
				t.Errorf("%s publishes the triage source's submit", id.user)
			}
		}
	}
}
