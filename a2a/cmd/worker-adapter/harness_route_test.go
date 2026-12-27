package main

import (
	"slices"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The operator states the provider and the model behind the install's
// default route on a profile worker pod. The harness argv passes them on
// only when the pod's model is the alias that route serves and both are
// stated: a profile that names another model has another route, and half a
// statement is none.
func TestTheHarnessArgvStatesTheRouteOnlyForTheAlias(t *testing.T) {
	keepActiveHarness(t)
	activeHarness = coreAgentBuilder{}
	t.Setenv("A2A_HARNESS_CMD", "")
	t.Setenv("A2A_HARNESS_PATH", "")
	t.Setenv("A2A_HARNESS_EXTRA_ARGS", "")
	t.Setenv(lib.EnvProfileWorker, "true")
	route := []string{"--route-provider", "vertex_ai", "--route-model", "gemini-3.1-pro-preview"}
	for _, c := range []struct {
		name, model, provider, routeModel string
		want                              []string
	}{
		{"no model named: the alias", "", "vertex_ai", "gemini-3.1-pro-preview", route},
		{"the alias named", defaultModel, "vertex_ai", "gemini-3.1-pro-preview", route},
		{"another model named", "gemini-3-flash", "vertex_ai", "gemini-3.1-pro-preview", nil},
		{"only the provider stated", "", "vertex_ai", "", nil},
		{"only the model stated", "", "", "gemini-3.1-pro-preview", nil},
		{"nothing stated", "", "", "", nil},
	} {
		t.Run(c.name, func(t *testing.T) {
			t.Setenv("A2A_MODEL", c.model)
			t.Setenv(routeProviderEnv, c.provider)
			t.Setenv(routeModelEnv, c.routeModel)
			model := c.model
			if model == "" {
				model = defaultModel
			}
			want := append([]string{coreAgentHarnessPath, "--model", model, "--persona-dir", coreAgentProfilePersonaDir, "--persona-required"}, c.want...)
			if got := profileHarnessCommand(); !slices.Equal(got, want) {
				t.Errorf("argv %q, want %q", got, want)
			}
		})
	}
}
