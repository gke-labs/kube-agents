package controller

import "testing"

// The door's named eval callers count as people for memory only on an
// install deployed with the A2A door's eval flag: without it the gateway
// never gets the switch, so a production install's door callers (and every
// other shared door) stay without an identity (@bnaylor's decision of
// 2026-12-03 on the memory evals' identities).
func TestTheEvalMemoryCallersSwitchRendersOnlyUnderTheDoorsEvalFlag(t *testing.T) {
	for _, tc := range []struct {
		name string
		door string
		want bool
	}{
		{"no door flag (every production install)", "", false},
		{"a door flag typo", "True", false},
		{"the door's eval flag", "true", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(a2aAgentDoorEnvVar, tc.door)
			env := buildA2AGatewayDeployment(a2aTestAgent()).Spec.Template.Spec.Containers[0].Env
			got, n := envValueCount(env, a2aEvalMemoryCallersEnvVar)
			switch {
			case tc.want && (n != 1 || got != "true"):
				t.Fatalf("%s = %q (%d times), want \"true\" once", a2aEvalMemoryCallersEnvVar, got, n)
			case !tc.want && n != 0:
				t.Fatalf("%s = %q rendered without the door's eval flag", a2aEvalMemoryCallersEnvVar, got)
			}
		})
	}
}
