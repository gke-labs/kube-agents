package controller

import (
	"context"
	"slices"
	"testing"

	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	utilruntime "k8s.io/apimachinery/pkg/util/runtime"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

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

// The schedule tool's writer: the gateway's Role gains create, update and delete on
// AgentSchedules, never patch or the status, and only while it mints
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
				want = []string{"create", "delete", "update"}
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
	// Schedules off: no grant at all, run claims or not.
	t.Setenv(AgentSchedulesEnvVar, "false")
	if verbs := gatewayScheduleWriteVerbs(runClaimsTestAgent(ptr.To(true))); len(verbs) != 0 {
		t.Errorf("with AgentSchedules off the gateway still writes them: %v", verbs)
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

// The gateway is handed the live creator policy's uid, for the confirmed
// create's provenance, only while the schedule writer is rendered and the
// chart signalled the policy; with no policy to read it gets nothing, and
// refuses create and update.
func TestTheGatewayGetsTheCreatorPolicyUIDOnlyForTheWriter(t *testing.T) {
	runClaimsTestEnv(t, runClaimsTestOperator)
	t.Setenv(AgentSchedulesEnvVar, "true")
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	scheme := runtime.NewScheme()
	utilruntime.Must(clientgoscheme.AddToScheme(scheme))
	policy := &admissionregistrationv1.ValidatingAdmissionPolicy{ObjectMeta: metav1.ObjectMeta{Name: agentScheduleCreatorPolicyName, UID: "policy-uid-live"}}
	withPolicy := fake.NewClientBuilder().WithScheme(scheme).WithObjects(policy).Build()
	without := fake.NewClientBuilder().WithScheme(scheme).Build()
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
	for name, c := range map[string]struct {
		agent     *agentv1alpha1.PlatformAgent
		signalled string
		reader    client.Client
		want      string
	}{
		"writer, policy":        {runClaimsTestAgent(ptr.To(true)), "true", withPolicy, "policy-uid-live"},
		"writer, no policy":     {runClaimsTestAgent(ptr.To(true)), "true", without, ""},
		"writer, not signalled": {runClaimsTestAgent(ptr.To(true)), "", withPolicy, ""},
		"no writer":             {runClaimsTestAgent(nil), "true", withPolicy, ""},
	} {
		t.Run(name, func(t *testing.T) {
			t.Setenv(AgentScheduleCreatorPolicyEnvVar, c.signalled)
			r := &PlatformAgentReconciler{Client: c.reader, APIReader: c.reader}
			dep := buildA2AGatewayDeployment(c.agent)
			withA2AGatewayCreatorPolicyUID(c.agent, dep, r.agentScheduleCreatorPolicyUID(context.Background(), c.agent))
			if got := uidEnv(dep); got != c.want {
				t.Errorf("%s = %q, want %q", a2aGatewayCreatorPolicyUIDEnvVar, got, c.want)
			}
		})
	}
}
