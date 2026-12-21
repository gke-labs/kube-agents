package testing

import (
	"context"
	"os"
	"path/filepath"
	"sort"
	"testing"

	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/controller"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/testing/testutil"
)

// What the reconcile leaves of the findings listener, read from every object
// of the fake cluster: the containers (init containers too) of each
// Deployment and StatefulSet, each NetworkPolicy and the listener's Service.
type findingsListenerObjects struct {
	// "<workload>/<container>" of each container that carries the switch,
	// declares the port, or mounts a token of the listener's audience.
	switches, ports, tokenMounts []string
	// "<workload>" of each pod template with a volume of that audience.
	tokenVolumes []string
	// The name of each NetworkPolicy with an ingress rule that names the port.
	policies []string
	service  *corev1.Service
}

func readFindingsListenerObjects(t *testing.T, c client.Client, agent *agentv1alpha1.PlatformAgent) findingsListenerObjects {
	t.Helper()
	const (
		switchName = "FINDINGS_LISTENER_ENABLED"
		audience   = "kubeagents-findings-listener"
		port       = int32(8701)
	)
	var got findingsListenerObjects
	for workload, template := range podTemplates(t, c) {
		tokenVolumes := map[string]bool{}
		for _, v := range template.Spec.Volumes {
			if v.Projected == nil {
				continue
			}
			for _, src := range v.Projected.Sources {
				if src.ServiceAccountToken != nil && src.ServiceAccountToken.Audience == audience {
					tokenVolumes[v.Name] = true
					got.tokenVolumes = append(got.tokenVolumes, workload)
				}
			}
		}
		containers := append(append([]corev1.Container{}, template.Spec.InitContainers...), template.Spec.Containers...)
		for _, container := range containers {
			name := workload + "/" + container.Name
			for _, e := range container.Env {
				if e.Name == switchName {
					got.switches = append(got.switches, name)
				}
			}
			for _, p := range container.Ports {
				if p.ContainerPort == port {
					got.ports = append(got.ports, name)
				}
			}
			for _, m := range container.VolumeMounts {
				if tokenVolumes[m.Name] {
					got.tokenMounts = append(got.tokenMounts, name)
				}
			}
		}
	}
	var policies networkingv1.NetworkPolicyList
	if err := c.List(context.Background(), &policies); err != nil {
		t.Fatal(err)
	}
	for _, policy := range policies.Items {
		for _, rule := range policy.Spec.Ingress {
			for _, p := range rule.Ports {
				if p.Port != nil && *p.Port == intstr.FromInt32(port) {
					got.policies = append(got.policies, policy.Name)
				}
			}
		}
	}
	svc := &corev1.Service{}
	err := c.Get(context.Background(), types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name + "-findings"}, svc)
	switch {
	case err == nil:
		got.service = svc
	case !apierrors.IsNotFound(err):
		t.Fatal(err)
	}
	for _, list := range [][]string{got.switches, got.ports, got.tokenMounts, got.tokenVolumes, got.policies} {
		sort.Strings(list)
	}
	return got
}

// The whole reconcile, not one builder: with the read allowlist naming a
// pair the cluster holds the listener's switch and port on agent-api-auth
// alone, the token on the broker alone, the rule in the gateway policy alone
// and the Service; with the setting taken back it holds none of them.
func TestTheReconcileRendersTheFindingsListenerOnlyWithAPair(t *testing.T) {
	const setting = "A2A_FINDINGS_READ_PAIRS"
	data, err := os.ReadFile(filepath.Join("..", "..", "examples", "platformagent.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	agent := &agentv1alpha1.PlatformAgent{}
	if err := yaml.Unmarshal(data, agent); err != nil {
		t.Fatal(err)
	}
	scheme := newTestScheme()
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithStatusSubresource(agent).Build()
	r := &controller.PlatformAgentReconciler{Client: testutil.NewTrackingClient(c, scheme, agent), Scheme: scheme, OperatorNamespace: goldenOperatorNamespace}
	key := types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}
	reconcileAll := func() {
		t.Helper()
		for i := 0; i < 5; i++ {
			if _, err := r.Reconcile(context.Background(), reconcile.Request{NamespacedName: key}); err != nil {
				t.Fatal(err)
			}
		}
	}
	assertNone := func(when string) {
		t.Helper()
		got := readFindingsListenerObjects(t, c, agent)
		if len(got.switches)+len(got.ports)+len(got.tokenMounts)+len(got.tokenVolumes)+len(got.policies) != 0 || got.service != nil {
			t.Errorf("%s: the cluster holds a part of the listener: %+v", when, got)
		}
	}

	t.Setenv(setting, "")
	reconcileAll()
	assertNone("with no setting")

	t.Setenv(setting, "fleet-audit:weekly-brief")
	reconcileAll()
	got := readFindingsListenerObjects(t, c, agent)
	gateway, broker := "Deployment/"+agent.Name+"-gateway", "Deployment/"+agent.Name+"-credential-proxy"
	for what, list := range map[string][]string{"the switch": got.switches, "the port": got.ports} {
		if len(list) != 1 || list[0] != gateway+"/agent-api-auth" {
			t.Errorf("%s is on %q, want agent-api-auth of the gateway pod alone", what, list)
		}
	}
	if len(got.tokenVolumes) != 1 || got.tokenVolumes[0] != broker {
		t.Errorf("the token volume is in %q, want the broker alone", got.tokenVolumes)
	}
	if len(got.tokenMounts) != 1 || got.tokenMounts[0] != broker+"/envoy-credential-proxy" {
		t.Errorf("the token is mounted on %q, want the broker's container alone", got.tokenMounts)
	}
	if len(got.policies) != 1 || got.policies[0] != agent.Name+"-gateway-netpol" {
		t.Errorf("the port is named by a rule of %q, want one rule of the gateway policy", got.policies)
	}
	if got.service == nil {
		t.Fatal("the reconcile applied no Service for the listener")
	}
	if !metav1.IsControlledBy(got.service, agent) {
		t.Error("the Service is not controlled by the agent")
	}
	if got.service.Spec.Type != corev1.ServiceTypeClusterIP {
		t.Errorf("the Service has the type %q, want ClusterIP", got.service.Spec.Type)
	}

	t.Setenv(setting, "")
	reconcileAll()
	assertNone("with the setting taken back")
}
