package testing

import (
	"flag"
	"path/filepath"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	coordinationv1 "k8s.io/api/coordination/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	policyv1 "k8s.io/api/policy/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/controller"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/testing/testutil"
)

var update = flag.Bool("update", false, "update golden files")

// goldenOperatorNamespace stands in for POD_NAMESPACE, which main.go reads
// off the cluster: the gateway and broker policies admit the operator's pods
// in it on the metrics ports, and a fixed value keeps the rendered rule
// deterministic.
const goldenOperatorNamespace = "kubeagents-system"

// newTestScheme builds a Scheme for one subtest. Per-subtest and not a shared
// package-level var, because a Scheme is not safe to hand to concurrent fake
// clients: controller-runtime's fake client lazily registers types it has not
// seen (fake.(*fakeClient).addToSchemeIfUnknownAndUnstructuredOrPartial calls
// Scheme.AddKnownTypeWithName). That function does take c.schemeLock, which is
// why this looks safe at a glance -- but schemeLock is a field on the client,
// so it orders writes within one fake client and nothing at all across the
// three siblings here that were handed the same Scheme.
//
// The readers are wider than the writers. Every SSA Create rebuilds a
// RESTMapper over the Scheme (testrestmapper.TestOnlyStaticRESTMapper ->
// Scheme.PrioritizedVersionsForGroup), so a single lazy write races the whole
// of every sibling's reconcile, not just their own lazy writes. Measured on the
// parent commit: 23 of 25 race-detector runs report it, and 7 of 40 plain runs
// die outright with `fatal error: concurrent map writes`.
//
// A fatal error is not a recoverable panic: it killed the whole binary and
// printed whichever goroutine happened to be mid-reconcile, so it read as a
// defect in whatever the reader had just touched rather than as test-harness
// contention (#918).
//
// Registering more types up front is the tempting narrower fix, and for today's
// code it does work -- FQDNNetworkPolicy is the only type the golden path
// reaches lazily, and pre-registering it takes the race to 0 of 25. It is not
// the fix taken, because it holds only until the next unregistered type, and
// the lazy path fires precisely on the types nobody thought to register.
// Isolation does not depend on that guess: a Scheme reachable from one
// goroutine cannot be raced on.
func newTestScheme() *runtime.Scheme {
	s := runtime.NewScheme()
	_ = agentv1alpha1.AddToScheme(s)
	_ = corev1.AddToScheme(s)
	_ = appsv1.AddToScheme(s)
	// batchv1: the A2A render lists its provision Jobs on every reconcile.
	_ = batchv1.AddToScheme(s)
	// The gateway's election Lease, on by default.
	_ = coordinationv1.AddToScheme(s)
	_ = networkingv1.AddToScheme(s)
	_ = policyv1.AddToScheme(s)
	_ = rbacv1.AddToScheme(s)
	return s
}

func TestAgentsGolden(t *testing.T) {
	t.Parallel()

	tests := []struct {
		name          string
		inputPath     string
		expectedPath  string
		newAgent      func() client.Object
		newReconciler func(client.Client, *runtime.Scheme) reconcile.Reconciler
		settled       bool
	}{
		{
			name:         "PlatformAgent",
			inputPath:    filepath.Join("..", "..", "examples", "platformagent.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			name:         "PlatformAgentTaggedImage",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-tagged.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-tagged.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			name:         "PlatformAgentCustomCollector",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-telemetry.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-telemetry.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			// The scoped service account pool on. Diff this against
			// platformagent-tagged.yaml and the whole of what
			// spec.security.scopedServiceAccountPool renders is a ConfigMap key,
			// a SubPath mount and two environment variables — which is the
			// point of the fixture. The exit criterion for that work is that
			// the project-to-account mapping is readable off a manifest rather
			// than inferred from what the broker does at runtime, and a golden
			// file is the only artifact that can hold that claim honestly.
			name:         "PlatformAgentScopedServiceAccounts",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-scoped-sa.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-scoped-sa.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			// The session route as the default, so the session pods' cluster
			// view is on: diff against platformagent-tagged.yaml for what the
			// view renders, the broker's session role and session-signing
			// public key among it.
			name:         "PlatformAgentSessionView",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-session-view.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-session-view.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			// The credential broker's exec tier at 1 replica: the tier's
			// objects beside platformagent-tagged.yaml's, and nothing else.
			name:         "PlatformAgentExecTierOneReplica",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-exec-1.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-exec-1.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			// One external MCP server on, beside platformagent-exec-1.yaml's
			// exec tier: the server's list, variable and Secret are on the
			// stateful broker and on no other object. The conformance suite
			// reads this render, and so does the relay's test of the credential
			// path (test_mcp_external_transport.py): the list and the mount.
			name:         "PlatformAgentExternalMCPServer",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-external-mcp.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-external-mcp.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			// The credential broker's exec tier at 2 replicas: the tier's
			// objects beside platformagent-tagged.yaml's, and nothing else.
			name:         "PlatformAgentExecTierTwoReplicas",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-exec-2.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-exec-2.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			// A spec.scope block. Diff this against platformagent-tagged.yaml and the
			// whole of what phases 1 to 3 of docs/designs/multi-project-scope.md render is
			// one ConfigMap key, scope.json, sorted regardless of declaration order (projects, folders, organisations, Shared VPC hosts, Metrics Scopes, exclusions);
			// the optional volume, its mount and KUBEAGENTS_SCOPE_FILE are in every
			// expected output because they do not depend on the field being set.
			name:         "PlatformAgentScope",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-scope.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-scope.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			// availability.replicas: 3, which the operator caps at one
			// replica. The expected output is identical to
			// platformagent-tagged.yaml's, so the cap is visible as the
			// absence of every multi-replica object; see the fixture's
			// header for why the gateway is capped.
			name:         "PlatformAgentHighAvailability",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-ha.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-ha.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			// spec.deployment.credentialProxy.resources.limits.ephemeral-storage
			// raised from the 8Gi default to 10Gi, the most a pod may request on
			// Autopilot. The proxy's state emptyDir grows by the headroom (5Gi +
			// 2Gi) and its /tmp keeps 2Gi, which
			// tests/test_manifest_resource_parity.py reads to check the grown
			// volumes still fit under the raised limit; the fixture's header
			// says why 10Gi.
			name:         "PlatformAgentCredentialProxyResources",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-credential-proxy-resources.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-credential-proxy-resources.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			// The egress policy on. Diff this against
			// platformagent-tagged.yaml and the whole of what
			// spec.security.egressPolicy renders is one NetworkPolicy —
			// which is the object that has to be read carefully, since an
			// egress allowlist that is subtly wrong either breaks the agent
			// or protects nothing.
			name:         "PlatformAgentEgressAllowlist",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-egress-allowlist.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-egress-allowlist.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			// The default example CR reconciled until settled, so the golden
			// carries what later passes add (the A2A gateway, once the callout
			// serves); the chart's footprint.yaml sums the A2A stack from this
			// golden. Its gateway pod template equals the first pass's
			// (TestAFreshInstallRendersTheGatewayItSettlesOn).
			name:         "PlatformAgentSettled",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-settled.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-settled.yaml"),
			settled:      true,
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			// A shellSandbox.resources override that raises the memory pair.
			// Diff this against platformagent-tagged.yaml and the whole of what
			// the field renders is the shell container's requests.memory and
			// limits.memory on the sandbox StatefulSet, the CPU defaults kept.
			name:         "PlatformAgentShellSandboxResources",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-sandbox-resources.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-sandbox-resources.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			// spec.deployment.sizingProfile medium. Diff this against
			// platformagent-tagged.yaml and the whole of what the field renders
			// is the credential-proxy container's requests and limits on the
			// proxy Deployment and the agent-api-auth sidecar's memory limit on
			// the gateway pod; the shell keeps the small row, which has no
			// medium figure. The default golden stays byte-identical, which is
			// what holds an install that never set the field where it was.
			name:         "PlatformAgentSizingMedium",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-sizing-medium.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-sizing-medium.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
		{
			// spec.harness.tuning.triage.watcherSubmit on. Diff this against
			// platformagent-tagged.yaml and the whole of what the field renders
			// is the agent-api-auth container's bus token, CA and env on the
			// gateway pod, the triage-watchers and alert-webhook identity map
			// entries, the callout's two extra audiences, nats.conf's six
			// stream crossings between APP and TRUSTED for the two principals'
			// submit and reply subjects (the two watchers' sources and
			// alert-webhook), and
			// those subjects on the web user's deny list (the
			// A2A gateway's two trigger lists
			// are not in a first-pass render). Off, every other golden stays
			// byte-identical but for the callout's identity-map schema.
			name:         "PlatformAgentTriageWatchers",
			inputPath:    filepath.Join("testdata", "platform", "platformagent-triage-watchers.yaml"),
			expectedPath: filepath.Join("testdata", "platform", "expected", "platformagent-triage-watchers.yaml"),
			newAgent:     func() client.Object { return &agentv1alpha1.PlatformAgent{} },
			newReconciler: func(c client.Client, s *runtime.Scheme) reconcile.Reconciler {
				return &controller.PlatformAgentReconciler{Client: c, Scheme: s, OperatorNamespace: goldenOperatorNamespace}
			},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			run := testutil.RunGoldenTest
			if tt.settled {
				run = testutil.RunSettledGoldenTest
			}
			run(
				t,
				tt.inputPath,
				tt.expectedPath,
				*update,
				newTestScheme(),
				tt.newAgent,
				tt.newReconciler,
			)
		})
	}
}
