package controller

import (
	"context"
	"slices"
	"testing"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	utilruntime "k8s.io/apimachinery/pkg/util/runtime"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// gatewayScheduleWriteVerbs are the AgentSchedule verbs the gateway's Role
// grants beyond its reads.
func gatewayScheduleWriteVerbs(agent *agentv1alpha1.PlatformAgent) []string {
	var verbs []string
	for _, r := range buildA2AGatewayRole(agent).Rules {
		if slices.Contains(r.Resources, "agentschedules") {
			for _, v := range r.Verbs {
				if v != "get" && v != "list" && v != "watch" {
					verbs = append(verbs, v)
				}
			}
		}
	}
	slices.Sort(verbs)
	return verbs
}

// scheduleWriterOnAgent is base with run claims on, under the session pods'
// cluster view and with AgentSchedules on, so the schedule writer renders
// (scheduleWriterRendered). It fails the test unless the gateway's Role, with
// the creator policy's uid, then carries create, update and delete on
// AgentSchedules: a policy check over that Role would otherwise check a Role
// without the writer's rules and prove nothing about them.
func scheduleWriterOnAgent(t *testing.T, base *agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
	t.Helper()
	runClaimsTestEnv(t, runClaimsTestOperator)
	t.Setenv(AgentSchedulesEnvVar, "true")
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	agent := base.DeepCopy()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: ptr.To(true)}}
	var verbs []string
	for _, r := range withA2AGatewayScheduleCreate(agent, buildA2AGatewayRole(agent), "creator-policy-uid").Rules {
		if slices.Contains(r.Resources, "agentschedules") {
			verbs = append(verbs, r.Verbs...)
		}
	}
	for _, want := range []string{"create", "update", "delete"} {
		if !slices.Contains(verbs, want) {
			t.Fatalf("the gateway Role with the schedule writer on grants AgentSchedules %v, missing %q", verbs, want)
		}
	}
	return agent
}

// The schedule tool's writer: the gateway's Role gains update and delete on
// AgentSchedules (create rides on the creator policy's uid, below), never
// patch or the status, and only while it mints
// run claims; the broker gets the tool's switch under the same verdict; and
// the gateway gets the task-signing public key under it too.
func TestTheScheduleWriterRendersOnlyWithRunClaims(t *testing.T) {
	runClaimsTestEnv(t, runClaimsTestOperator)
	t.Setenv(AgentSchedulesEnvVar, "true")
	// The gateway's writes and key need a broker that can relay a call: run
	// claims on and the session pods' cluster view (scheduleWriterRendered).
	for name, c := range map[string]struct {
		agent       *agentv1alpha1.PlatformAgent
		clusterView string
		claims, on  bool
	}{
		"off":                {runClaimsTestAgent(nil), "true", false, false},
		"false":              {runClaimsTestAgent(ptr.To(false)), "true", false, false},
		"on":                 {runClaimsTestAgent(ptr.To(true)), "true", true, true},
		"on, no clusterview": {runClaimsTestAgent(ptr.To(true)), "false", true, false},
	} {
		t.Run(name, func(t *testing.T) {
			t.Setenv(a2aSessionClusterViewEnvVar, c.clusterView)
			verbs := gatewayScheduleWriteVerbs(c.agent)
			want := []string(nil)
			if c.on {
				want = []string{"delete", "update"}
			}
			if !slices.Equal(verbs, want) {
				t.Errorf("gateway AgentSchedule write verbs %v, want %v", verbs, want)
			}
			// The broker renders its revocation env only under the cluster
			// view; within it, the switch follows run claims.
			v, n := envValueCount(credentialProxySessionRevocationsEnv(c.agent), a2aMintRunClaimsEnvVar)
			if c.claims != (n == 1 && v == "true") || n > 1 {
				t.Errorf("broker %s %q x%d, want on=%v", a2aMintRunClaimsEnvVar, v, n, c.claims)
			}
			dep := buildA2AGatewayDeployment(c.agent)
			withA2AGatewayTaskSigningKeys(c.agent, dep, "PUBKEY")
			v, n = envValueCount(gatewayContainer(t, dep).Env, a2aCalloutTaskSigningKeysEnvVar)
			if c.on != (n == 1 && v == "PUBKEY") || n > 1 {
				t.Errorf("gateway %s %q x%d, want on=%v", a2aCalloutTaskSigningKeysEnvVar, v, n, c.on)
			}
			dep = buildA2AGatewayDeployment(c.agent)
			withA2AGatewayTaskSigningKeys(c.agent, dep, "")
			if _, n := envValueCount(gatewayContainer(t, dep).Env, a2aCalloutTaskSigningKeysEnvVar); n != 0 {
				t.Errorf("no key rendered %s anyway", a2aCalloutTaskSigningKeysEnvVar)
			}
		})
	}
	// Schedules off: no grant at all, run claims or not. The cluster view
	// is on, so the writer would render (it does with schedules on, just
	// above) and only the schedules switch takes the grant away.
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	if verbs := gatewayScheduleWriteVerbs(runClaimsTestAgent(ptr.To(true))); len(verbs) == 0 {
		t.Fatal("with schedules on and the cluster view on the gateway writes no schedules; the check below would prove nothing")
	}
	on := runClaimsTestAgent(ptr.To(true))
	if _, n := envValueCount(credentialProxySessionRevocationsEnv(on), a2aMintRunClaimsEnvVar); n != 1 {
		t.Fatal("with schedules on the broker has no schedule switch; the check below would prove nothing")
	}
	keyed := buildA2AGatewayDeployment(on)
	withA2AGatewayTaskSigningKeys(on, keyed, "PUBKEY")
	if _, n := envValueCount(gatewayContainer(t, keyed).Env, a2aCalloutTaskSigningKeysEnvVar); n != 1 {
		t.Fatal("with schedules on the gateway has no task-signing key; the check below would prove nothing")
	}
	t.Setenv(AgentSchedulesEnvVar, "false")
	if verbs := gatewayScheduleWriteVerbs(on); len(verbs) != 0 {
		t.Errorf("with AgentSchedules off the gateway still writes them: %v", verbs)
	}
	// Nor does the broker offer the tool, or the gateway get the key it
	// verifies the tool's calls with: the gateway would answer every call
	// not_available (#10950).
	if v, n := envValueCount(credentialProxySessionRevocationsEnv(on), a2aMintRunClaimsEnvVar); n != 0 {
		t.Errorf("with AgentSchedules off the broker still renders %s %q", a2aMintRunClaimsEnvVar, v)
	}
	dep := buildA2AGatewayDeployment(on)
	withA2AGatewayTaskSigningKeys(on, dep, "PUBKEY")
	if v, n := envValueCount(gatewayContainer(t, dep).Env, a2aCalloutTaskSigningKeysEnvVar); n != 0 {
		t.Errorf("with AgentSchedules off the gateway still gets %s %q", a2aCalloutTaskSigningKeysEnvVar, v)
	}
}

func gatewayContainer(t *testing.T, dep *appsv1.Deployment) *corev1.Container {
	t.Helper()
	for i := range dep.Spec.Template.Spec.Containers {
		if dep.Spec.Template.Spec.Containers[i].Name == a2aGatewayContainerName {
			return &dep.Spec.Template.Spec.Containers[i]
		}
	}
	t.Fatal("no gateway container")
	return nil
}

// A CR can't set the broker's schedule switch: mergeCredentialProxyEnv
// reserves it, so a custom value is dropped and the operator's value, when
// it renders one, is the one that stands.
func TestACRCannotSetTheBrokersScheduleSwitch(t *testing.T) {
	custom := []corev1.EnvVar{{Name: a2aMintRunClaimsEnvVar, Value: "true"}, {Name: "SOME_PLUGIN_SETTING", Value: "x"}}
	got := mergeCredentialProxyEnv(nil, custom)
	if _, n := envValueCount(got, a2aMintRunClaimsEnvVar); n != 0 {
		t.Fatalf("a CR's %s survived the merge: %+v", a2aMintRunClaimsEnvVar, got)
	}
	if _, n := envValueCount(got, "SOME_PLUGIN_SETTING"); n != 1 {
		t.Fatalf("an ordinary setting was dropped too: %+v", got)
	}
}

// The exec tier, built from a broker that carries the schedule switch, drops
// it: its calls relay through the revocation process, which an exec pod
// doesn't run.
func TestTheExecTierDropsTheBrokersScheduleSwitch(t *testing.T) {
	agent, dep := brokerWithSessionCredentials(t, "UPUBLICKEY")
	c := &dep.Spec.Template.Spec.Containers[0]
	if _, n := envValueCount(c.Env, a2aMintRunClaimsEnvVar); n == 0 {
		c.Env = append(c.Env, corev1.EnvVar{Name: a2aMintRunClaimsEnvVar, Value: "true"})
	}
	exec := buildCredentialProxyExecTierDeployment(agent, dep.DeepCopy()).Spec.Template.Spec
	for _, ec := range exec.Containers {
		if _, n := envValueCount(ec.Env, a2aMintRunClaimsEnvVar); n != 0 {
			t.Errorf("the exec tier's %s keeps %s", ec.Name, a2aMintRunClaimsEnvVar)
		}
	}
}

// creatorPolicyFixture is the creator policy and binding as the chart
// renders them in the runners shape, and the namespace's list naming the A2A
// gateway, as the API server stores them; paramless renders the shape
// without the param instead.
func creatorPolicyFixture(t *testing.T, agent *agentv1alpha1.PlatformAgent, paramless bool) []client.Object {
	t.Helper()
	file := agentScheduleCreatorPolicyFile
	if paramless {
		file = agentScheduleCreatorPolicyFallbackFile
	}
	policy, binding := creatorPolicyFromFile(t, file)
	policy.UID = "policy-uid-live"
	objs := []client.Object{policy, binding}
	if !paramless {
		// The list counts only a live agent's rendered gateway.
		objs = append(objs, agent.DeepCopy())
		objs = append(objs, renderedGateway(agent)...)
		objs = append(objs, &agentv1alpha1.ScheduleRunners{
			ObjectMeta: metav1.ObjectMeta{Name: agentv1alpha1.ScheduleRunnersName, Namespace: agent.Namespace},
			Spec:       agentv1alpha1.ScheduleRunnersSpec{Usernames: []string{scheduleRunnersUsername(agent)}},
		})
	}
	return objs
}

// The gateway is handed the live creator policy's uid, and its Role the
// create verb, only while the schedule writer is rendered and the creator
// policy is in place in the runners shape with this namespace's list. A
// read that fails other than absent or forbidden fails the pass instead, so
// a blip never drops the uid.
func TestTheGatewayGetsTheCreatorPolicyUIDAndCreateOnlyWithTheRunnersPolicy(t *testing.T) {
	runClaimsTestEnv(t, runClaimsTestOperator)
	t.Setenv(AgentSchedulesEnvVar, "true")
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	t.Setenv(AgentScheduleCreatorPolicyEnvVar, "true")
	scheme := runtime.NewScheme()
	utilruntime.Must(clientgoscheme.AddToScheme(scheme))
	utilruntime.Must(agentv1alpha1.AddToScheme(scheme))
	writer := runClaimsTestAgent(ptr.To(true))
	writer.UID = "agent-uid"
	uidEnv := func(dep *appsv1.Deployment) string {
		for _, c := range dep.Spec.Template.Spec.Containers {
			if c.Name != a2aGatewayContainerName {
				continue
			}
			for _, e := range c.Env {
				if e.Name == a2aGatewayCreatorPolicyUIDEnvVar {
					return e.Value
				}
			}
		}
		return ""
	}
	hasCreate := func(role *rbacv1.Role) bool {
		for _, r := range role.Rules {
			if slices.Contains(r.Resources, "agentschedules") && slices.Contains(r.Verbs, "create") {
				return true
			}
		}
		return false
	}
	self := func(context.Context) (string, error) { return testOperatorUsername, nil }
	for name, c := range map[string]struct {
		agent *agentv1alpha1.PlatformAgent
		objs  []client.Object
		want  string
	}{
		"runners policy and list": {writer, creatorPolicyFixture(t, writer, false), "policy-uid-live"},
		"paramless policy":        {writer, creatorPolicyFixture(t, writer, true), ""},
		"no list":                 {writer, creatorPolicyFixture(t, writer, false)[:5], ""},
		"no policy":               {writer, nil, ""},
		"no writer":               {runClaimsTestAgent(nil), creatorPolicyFixture(t, writer, false), ""},
	} {
		t.Run(name, func(t *testing.T) {
			cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(c.objs...).Build()
			r := &PlatformAgentReconciler{Client: cl, APIReader: cl, OperatorUsername: self}
			uid, err := r.agentScheduleCreatorPolicyUID(context.Background(), c.agent)
			if err != nil {
				t.Fatal(err)
			}
			dep := buildA2AGatewayDeployment(c.agent)
			withA2AGatewayCreatorPolicyUID(c.agent, dep, uid)
			if got := uidEnv(dep); got != c.want {
				t.Errorf("%s = %q, want %q", a2aGatewayCreatorPolicyUIDEnvVar, got, c.want)
			}
			if got := hasCreate(withA2AGatewayScheduleCreate(c.agent, buildA2AGatewayRole(c.agent), uid)); got != (c.want != "") {
				t.Errorf("the Role grants create = %v, want %v", got, c.want != "")
			}
		})
	}
	t.Run("a transient read error fails the pass", func(t *testing.T) {
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(creatorPolicyFixture(t, writer, false)...).
			WithInterceptorFuncs(interceptor.Funcs{Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
				if _, ok := obj.(*admissionregistrationv1.ValidatingAdmissionPolicy); ok {
					return apierrors.NewServiceUnavailable("etcd blip")
				}
				return c.Get(ctx, key, obj, opts...)
			}}).Build()
		r := &PlatformAgentReconciler{Client: cl, APIReader: cl, OperatorUsername: self}
		if uid, err := r.agentScheduleCreatorPolicyUID(context.Background(), writer); err == nil {
			t.Fatalf("a transient error read as %q, want an error so the pass requeues and the rendered env stays", uid)
		}
	})
}
