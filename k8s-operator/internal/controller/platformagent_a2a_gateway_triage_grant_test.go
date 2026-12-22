package controller

import (
	"slices"
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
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

// With the watchers' submit switch off, and on an install that never set it,
// the gateway-submitted triage path is off end to end: no triage submit
// grant, and no triage/stall-watch in the gateway's admitted event kinds, so
// its ingress refuses a triage submission (gateway's
// TestATriageSubmissionIsHeldToTheAdmittedEventKinds). With it on, both are
// there (I-1133: the path rides the existing opt-in).
func TestTheGatewaySubmittedTriagePathIsOffWithTheSwitch(t *testing.T) {
	stall := triageGatewaySource + "/" + triageStallWatchKind
	for _, c := range []struct {
		name string
		set  func(*agentv1alpha1.PlatformAgent)
		on   bool
	}{
		{"never set", func(*agentv1alpha1.PlatformAgent) {}, false},
		{"off", func(a *agentv1alpha1.PlatformAgent) { withTriageWatcherSubmit(a, false) }, false},
		{"on", func(a *agentv1alpha1.PlatformAgent) { withTriageWatcherSubmit(a, true) }, true},
	} {
		agent := a2aTestAgent()
		c.set(agent)
		granted := slices.Contains(gatewayIdentity(agent, "kubeagents-system").publish, a2aTriggerTriageSubmit)
		admitted := false
		for _, e := range triageWatchersGatewayEnv(agent) {
			if e.Name == a2aTriggerEventKindsEnvVar && slices.Contains(strings.Split(e.Value, a2aTriggerListSeparator), stall) {
				admitted = true
			}
		}
		if granted != c.on || admitted != c.on {
			t.Errorf("switch %s: triage submit grant %t, %s admitted %t; want both %t", c.name, granted, stall, admitted, c.on)
		}
	}
}
