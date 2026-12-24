package controller

import (
	"context"
	"errors"
	"fmt"
	"os"
	"testing"
	"time"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// TestMain clears the operator-level feature flags before any test runs, so a
// developer's shell that exports A2A_INJECT_BACKEND, A2A_AGENT_DOOR,
// A2A_SESSION_CLUSTER_VIEW, A2A_MCP_DOOR, A2A_PROFILE_DISPATCHER,
// A2A_AGENT_SCHEDULES or
// A2A_DISPATCHER_JOB_POLICY (how the flags are set on a locally
// run operator) cannot turn an exact-count render test, or a test of which
// doors the gateway renders, into its opposite. Tests that want a flag on set it with
// t.Setenv, which restores this cleared state when they finish.
func TestMain(m *testing.M) {
	for _, name := range []string{a2aInjectBackendEnvVar, a2aAgentDoorEnvVar, a2aSessionClusterViewEnvVar, a2aMCPDoorEnvVar, a2aDispatcherImageEnvVar, a2aProfileDispatcherEnvVar, AgentSchedulesEnvVar, a2aDispatcherJobPolicyEnvVar, a2aCuratorEnvVar, a2aGatewayElectionEnvVar, a2aBridgeImageEnvVar, a2aBridgeConcurrencyOperatorEnvVar, a2aBridgeExecutorOperatorEnvVar, a2aBridgeResourcesOperatorEnvVar, a2aProfileKubeProxyEnvVar, operatorNamespaceEnvVar, operatorServiceAccountEnvVar} {
		_ = os.Unsetenv(name)
	}
	// No test runs a bus monitoring endpoint. A reconciler built without a
	// stream seam reads a bus whose TASKS has no consumer limit, so the
	// session cap is maxSessions; tests of the cap set busStreamState.
	a2aBusStreamStateDefault = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
		return map[string]a2aBusStream{a2aTasksStream: {MaxConsumers: -1}}, nil
	}
	// The compact's hour is fixed just past an hour, so its requeue (about
	// an hour away) never undercuts the steady requeue the tests assert;
	// a test about the compact's own clock sets it.
	a2aKVCompactClock = func() time.Time { return time.Date(2026, 12, 1, 14, 0, 30, 0, time.UTC) }
	// The chart's pin document with admission policies off
	// (pinDocumentWithoutPolicies): a test of the pins sets its own.
	_ = os.Setenv(profilePinsEnv, pinDocumentWithoutPolicies)
	code := m.Run()
	// The envtest pool's servers and the shared envtest server outlive the
	// tests that used them; stop and wait for them here. One that failed to
	// stop fails the run, as it did when each test stopped its own.
	if err := errors.Join(envtestPool.shutdown(), sharedEnvtest.shutdown()); err != nil {
		fmt.Fprintf(os.Stderr, "envtest stop: %v\n", err)
		if code == 0 {
			code = 1
		}
	}
	os.Exit(code)
}
