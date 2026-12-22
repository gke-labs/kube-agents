package main

import "time"

// harnessSpec is the worker's harness policy for one argv, in terms a
// harnessBuilder renders as its harness's flags.
type harnessSpec struct {
	path, model string
	extra       []string
	// turnBudget is the task deadline less the kill grace. The adapter
	// sends SIGTERM at the deadline and SIGKILL a kill grace later, so this
	// keeps a harness's own wall-clock bound clear of both: the harness
	// ends the turn with a result rather than being stopped (agyBuilder).
	// The budget is fixed once at startup and becomes agy's --print-timeout,
	// so it is not recomputed from the time left on the task deadline.
	turnBudget time.Duration
	// routeProvider and routeModel are the provider and the model behind
	// model when model is the install's alias (defaultModel) and the
	// operator stated both (routeProviderEnv, routeModelEnv); both empty
	// otherwise. core-agent's builder passes them on; the harness sends web
	// search under the alias only on a route it knows to offer it.
	routeProvider, routeModel string
}

// harnessBuilder renders a harnessSpec as one harness's argv, and the pod's
// environment as that harness's. The stream contract is the matching
// workeradapter.Driver's.
type harnessBuilder interface {
	command(harnessSpec) []string
	// env is the harness's environment from base, the pod environment minus
	// the bus credential.
	env(base []string) []string
	// userSettings is the settings file the harness reads for its user
	// source, or "".
	userSettings(getenv func(string) string) string
	defaultPath() string
	// configDir is the directory holding the harness's shipped persona, which
	// the session check reads, or "" when it isn't known; personaCovers says
	// which paths under it are the persona's.
	configDir(getenv func(string) string) string
	personaCovers(rel string) bool
}

// activeHarness is the pod's harness builder, chosen once by selectHarness
// before anything is built from it. The worker never runs with it unset:
// configFromEnv refuses to start when selectHarness finds no harness. The
// initial value, the default harness, serves only tests that build an argv
// directly.
var activeHarness harnessBuilder = coreAgentBuilder{}
