package controller

import "testing"

// The door's named eval callers count as people for memory only on an eval
// install: the door armed AND the inject backend's switch, the eval-install
// marker nothing sets by default. A door armed on a real install, without
// the eval marker, never gets the switch, so its callers (and every other
// shared door) stay without an identity (@bnaylor's decision of 2026-12-03
// on the memory evals' identities: never on production installs).
func TestTheEvalMemoryCallersSwitchRendersOnlyOnAnEvalInstallWithTheDoor(t *testing.T) {
	for _, tc := range []struct {
		name   string
		door   string
		inject string
		want   bool
	}{
		{"neither (every default install)", "", "", false},
		{"the door on a real install, no eval marker", "true", "", false},
		{"the eval marker without the door", "", "true", false},
		{"the door with an eval-marker typo", "true", "True", false},
		{"the door and the eval marker", "true", "true", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(a2aAgentDoorEnvVar, tc.door)
			t.Setenv(a2aInjectBackendEnvVar, tc.inject)
			env := buildA2AGatewayDeployment(a2aTestAgent()).Spec.Template.Spec.Containers[0].Env
			got, n := envValueCount(env, a2aEvalMemoryCallersEnvVar)
			switch {
			case tc.want && (n != 1 || got != "true"):
				t.Fatalf("%s = %q (%d times), want \"true\" once", a2aEvalMemoryCallersEnvVar, got, n)
			case !tc.want && n != 0:
				t.Fatalf("%s = %q rendered off an eval install", a2aEvalMemoryCallersEnvVar, got)
			}
		})
	}
}
