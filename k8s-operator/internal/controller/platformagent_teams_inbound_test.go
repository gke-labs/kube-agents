package controller

import (
	"context"
	"reflect"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	teamsInboundTestTenant = "759d68f0-65ed-44cd-8487-ce6221b72b2a"
	teamsInboundTestSecret = "custom-teams-secret"
)

// teamsInboundTestAgent is a next-mode agent with Teams on, a tenant, and
// the inbound receiver enabled.
func teamsInboundTestAgent() *agentv1alpha1.PlatformAgent {
	return withTeamsInboundOn(a2aTestAgent())
}

// withTeamsInboundOn is a copy of base with Teams, its tenant and the
// inbound receiver switched on, for walks over every rendered pod.
func withTeamsInboundOn(base *agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
	agent := base.DeepCopy()
	if agent.Spec.Integration == nil {
		agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{}
	}
	agent.Spec.Integration.Teams = &agentv1alpha1.TeamsSpec{
		Enabled: ptr.To(true),
		AppIdSecretRef: &corev1.SecretKeySelector{
			LocalObjectReference: corev1.LocalObjectReference{Name: teamsInboundTestSecret},
			Key:                  "teams-app-id",
		},
		AppPasswordSecretRef: &corev1.SecretKeySelector{
			LocalObjectReference: corev1.LocalObjectReference{Name: teamsInboundTestSecret},
			Key:                  "teams-app-pwd",
		},
		TenantId: teamsInboundTestTenant,
		Inbound:  &agentv1alpha1.TeamsInboundSpec{Enabled: ptr.To(true)},
	}
	return agent
}

func TestTheReceiverRendersOnlyWithTeamsOnAnInboundSwitchAndATenant(t *testing.T) {
	if !teamsInboundEnabled(teamsInboundTestAgent()) {
		t.Fatal("the full fixture should enable the receiver")
	}
	for name, mutate := range map[string]func(*agentv1alpha1.PlatformAgent){
		"no integration":    func(a *agentv1alpha1.PlatformAgent) { a.Spec.Integration = nil },
		"teams off":         func(a *agentv1alpha1.PlatformAgent) { a.Spec.Integration.Teams.Enabled = ptr.To(false) },
		"no inbound":        func(a *agentv1alpha1.PlatformAgent) { a.Spec.Integration.Teams.Inbound = nil },
		"inbound off":       func(a *agentv1alpha1.PlatformAgent) { a.Spec.Integration.Teams.Inbound.Enabled = ptr.To(false) },
		"no tenant":         func(a *agentv1alpha1.PlatformAgent) { a.Spec.Integration.Teams.TenantId = "" },
		"tenant not a GUID": func(a *agentv1alpha1.PlatformAgent) { a.Spec.Integration.Teams.TenantId = "contoso.onmicrosoft.com" },
	} {
		t.Run(name, func(t *testing.T) {
			agent := teamsInboundTestAgent()
			mutate(agent)
			if teamsInboundEnabled(agent) {
				t.Fatal("the receiver should be off")
			}
			if teamsInboundBrokerEnv(agent) != nil || teamsInboundBrokerPeers(agent) != nil {
				t.Fatal("the broker should carry nothing for a receiver that is off")
			}
			if strings.Contains(allowedBrokerCallers(agent, allBrokerCallersOwned), teamsInboundNameSuffix) {
				t.Fatal("the receiver should not be an allowed caller while off")
			}
		})
	}
}

func TestBuildTeamsInboundDeployment(t *testing.T) {
	agent := teamsInboundTestAgent()
	dep := buildA2ATeamsInboundDeployment(agent)
	if dep.Name != "test-agent-teams-inbound" || dep.Namespace != "test-ns" {
		t.Fatalf("name/namespace = %s/%s", dep.Name, dep.Namespace)
	}
	pod := dep.Spec.Template.Spec
	if pod.ServiceAccountName != "test-agent-teams-inbound" || ptr.Deref(pod.AutomountServiceAccountToken, true) {
		t.Fatalf("the receiver must run as its own ServiceAccount with no API server token mounted: %+v", pod.ServiceAccountName)
	}
	if len(pod.Containers) != 1 {
		t.Fatalf("containers = %d", len(pod.Containers))
	}
	c := pod.Containers[0]
	if !strings.HasSuffix(strings.Split(c.Image, ":")[0], "/"+a2aTeamsInboundImageName) {
		t.Fatalf("image = %s, want the %s image", c.Image, a2aTeamsInboundImageName)
	}
	env := map[string]corev1.EnvVar{}
	for _, e := range c.Env {
		env[e.Name] = e
	}
	if env[teamsInboundEnvListen].Value != ":8100" || env[teamsInboundEnvStatusListen].Value != ":9094" {
		t.Fatalf("listen env: %+v / %+v", env[teamsInboundEnvListen], env[teamsInboundEnvStatusListen])
	}
	if ref := env[teamsInboundEnvAppID].ValueFrom.SecretKeyRef; ref.Name != teamsInboundTestSecret || ref.Key != "teams-app-id" {
		t.Fatalf("the app id must come from the Teams Secret the broker reads: %+v", ref)
	}
	if env[teamsInboundEnvTenantID].Value != teamsInboundTestTenant {
		t.Fatalf("tenant env = %q", env[teamsInboundEnvTenantID].Value)
	}
	if env[teamsInboundEnvRelayURL].Value != credentialProxyBaseURL(agent) {
		t.Fatalf("relay env = %q", env[teamsInboundEnvRelayURL].Value)
	}
	if env[teamsInboundEnvTokenPath].Value != teamsInboundTokenDir+"/"+teamsInboundTokenKey {
		t.Fatalf("token path env = %q", env[teamsInboundEnvTokenPath].Value)
	}
	for _, name := range []string{"TEAMS_APP_PASSWORD", "NATS_URL", "NATS_PASSWORD"} {
		if _, ok := env[name]; ok {
			t.Fatalf("the receiver must hold no %s", name)
		}
	}
	ports := map[string]int32{}
	for _, p := range c.Ports {
		ports[p.Name] = p.ContainerPort
	}
	if ports[teamsInboundPortName] != teamsInboundPort || ports[teamsInboundStatusPortName] != teamsInboundStatusPort {
		t.Fatalf("ports = %v", ports)
	}
	if c.ReadinessProbe.HTTPGet.Path != teamsInboundReadyzPath || c.ReadinessProbe.HTTPGet.Port.IntVal != teamsInboundStatusPort {
		t.Fatalf("readiness probe = %+v", c.ReadinessProbe.HTTPGet)
	}
	if sc := c.SecurityContext; !ptr.Deref(sc.ReadOnlyRootFilesystem, false) || ptr.Deref(sc.AllowPrivilegeEscalation, true) {
		t.Fatalf("container security context = %+v", sc)
	}
	if !ptr.Deref(pod.SecurityContext.RunAsNonRoot, false) || ptr.Deref(pod.SecurityContext.RunAsUser, 0) != teamsInboundRunAsUser {
		t.Fatalf("pod security context = %+v", pod.SecurityContext)
	}
	if len(pod.Volumes) != 1 || pod.Volumes[0].Projected == nil {
		t.Fatalf("volumes = %+v, want the one projected token", pod.Volumes)
	}
	tok := pod.Volumes[0].Projected.Sources[0].ServiceAccountToken
	if tok.Audience != credentialProxyTeamsInboundAudience || tok.Path != teamsInboundTokenKey {
		t.Fatalf("projected token = %+v", tok)
	}
	if ptr.Deref(dep.Spec.Replicas, 0) != 1 {
		t.Fatalf("replicas = %d", ptr.Deref(dep.Spec.Replicas, 0))
	}
	if dep.Spec.Strategy.Type != "Recreate" {
		t.Fatalf("strategy = %q, want Recreate: the quota budgets no surge pod for the receiver", dep.Spec.Strategy.Type)
	}
	if c.WorkingDir != "/" {
		t.Fatalf("working dir = %q, want / on the distroless nonroot image under uid 1000", c.WorkingDir)
	}
	if pod.DNSConfig == nil || len(pod.DNSConfig.Options) == 0 || pod.DNSConfig.Options[0].Name != "ndots" {
		t.Fatalf("the receiver dials the broker and Microsoft by name and must carry the broker callers' ndots: %+v", pod.DNSConfig)
	}
	if _, reserved := reservedProfileServiceAccounts(agent)[teamsInboundName(agent)]; !reserved {
		t.Fatal("the receiver's ServiceAccount must be reserved against profiles and spec.security.serviceAccountName")
	}
}

func TestTheReceiverImageCanBeOverridden(t *testing.T) {
	t.Setenv(a2aTeamsInboundImageEnvVar, "registry.example/teams-inbound:dev")
	if got := buildA2ATeamsInboundDeployment(teamsInboundTestAgent()).Spec.Template.Spec.Containers[0].Image; got != "registry.example/teams-inbound:dev" {
		t.Fatalf("image = %s", got)
	}
}

func TestBuildTeamsInboundServiceAndNetworkPolicy(t *testing.T) {
	agent := teamsInboundTestAgent()
	svc := buildTeamsInboundService(agent)
	if svc.Spec.Type != corev1.ServiceTypeClusterIP || len(svc.Spec.Ports) != 1 || svc.Spec.Ports[0].Port != teamsInboundPort {
		t.Fatalf("service = %+v", svc.Spec)
	}
	if svc.Spec.Selector["app"] != "test-agent-teams-inbound" {
		t.Fatalf("selector = %v", svc.Spec.Selector)
	}
	np := buildTeamsInboundNetworkPolicy(agent, []string{"10.0.0.10"})
	if np.Name != "test-agent-teams-inbound-netpol" {
		t.Fatalf("netpol name = %s", np.Name)
	}
	if len(np.Spec.PolicyTypes) != 2 {
		t.Fatalf("the fence must govern ingress and egress: %v", np.Spec.PolicyTypes)
	}
	if len(np.Spec.Ingress) != 2 || len(np.Spec.Ingress[0].From) != 0 || np.Spec.Ingress[0].Ports[0].Port.IntVal != teamsInboundPort {
		t.Fatalf("the public port must admit any source and nothing else must: %+v", np.Spec.Ingress)
	}
	if np.Spec.Ingress[1].Ports[0].Port.IntVal != teamsInboundStatusPort || np.Spec.Ingress[1].From[0].NamespaceSelector.MatchLabels[labelMetadataName] != gmpNamespace {
		t.Fatalf("the status port must admit the collector's namespace alone: %+v", np.Spec.Ingress[1])
	}
	var brokerRule, internetRule, dnsRule bool
	for _, rule := range np.Spec.Egress {
		for _, port := range rule.Ports {
			switch port.Port.IntVal {
			case credentialProxyPort:
				brokerRule = len(rule.To) == 1 && rule.To[0].PodSelector != nil
			case teamsInboundHTTPSPort:
				internetRule = len(rule.To) == 1 && rule.To[0].IPBlock != nil && rule.To[0].IPBlock.CIDR == teamsInboundAnyIPv4 && len(rule.To[0].IPBlock.Except) == 5 && rule.To[0].IPBlock.Except[0] == "10.0.0.0/8"
			case a2aDNSPort:
				dnsRule = len(rule.To) > 0
			}
		}
	}
	if !brokerRule || !internetRule || !dnsRule {
		t.Fatalf("egress must be DNS, the broker and 443 to the internet less the private ranges: broker=%v internet=%v dns=%v", brokerRule, internetRule, dnsRule)
	}
	for _, rule := range np.Spec.Egress {
		for _, to := range rule.To {
			if to.PodSelector != nil && to.PodSelector.MatchLabels["app"] == a2aGatewayName(agent) {
				t.Fatal("the receiver must not reach the gateway")
			}
		}
	}
}

func TestTheBrokerAdmitsTheReceiverOnItsOwnAudienceWhileItRuns(t *testing.T) {
	agent := teamsInboundTestAgent()
	callers := allowedBrokerCallers(agent, allBrokerCallersOwned)
	if !strings.Contains(callers, "system:serviceaccount:test-ns:test-agent-teams-inbound") {
		t.Fatalf("allowed callers = %s", callers)
	}
	env := map[string]string{}
	for _, e := range buildCredentialProxyContainer(agent).Env {
		env[e.Name] = e.Value
	}
	if env[credentialProxyTeamsInboundAudienceEnvVar] != credentialProxyTeamsInboundAudience {
		t.Fatalf("audience env = %q", env[credentialProxyTeamsInboundAudienceEnvVar])
	}
	if env[credentialProxyTeamsInboundCallersEnvVar] != "system:serviceaccount:test-ns:test-agent-teams-inbound" {
		t.Fatalf("callers env = %q", env[credentialProxyTeamsInboundCallersEnvVar])
	}
	var admitted bool
	for _, peer := range buildCredentialProxyNetworkPolicy(agent).Spec.Ingress[0].From {
		if peer.PodSelector != nil && peer.PodSelector.MatchLabels["app"] == "test-agent-teams-inbound" {
			admitted = true
		}
	}
	if !admitted {
		t.Fatal("the broker's fence must admit the receiver pod")
	}
	// Off, every one of those is gone.
	agent.Spec.Integration.Teams.Inbound = nil
	for _, e := range buildCredentialProxyContainer(agent).Env {
		if e.Name == credentialProxyTeamsInboundAudienceEnvVar || e.Name == credentialProxyTeamsInboundCallersEnvVar {
			t.Fatalf("%s rendered while the receiver is off", e.Name)
		}
	}
	for _, peer := range buildCredentialProxyNetworkPolicy(agent).Spec.Ingress[0].From {
		if peer.PodSelector != nil && peer.PodSelector.MatchLabels["app"] == "test-agent-teams-inbound" {
			t.Fatal("the broker's fence admits a receiver that is off")
		}
	}
}

func TestTheReceiverFenceRidesWithTheOthersOnlyWhileItRuns(t *testing.T) {
	// The fence is appended in reconcileA2ANetworkFences under the same
	// switch as the objects; the teardown list names it last so a
	// terminating pod is never unfenced.
	r := &PlatformAgentReconciler{}
	objs := r.teamsInboundObjects(teamsInboundTestAgent())
	if _, ok := objs[teamsInboundFenceIndex].obj.(*networkingv1.NetworkPolicy); !ok || len(objs) != teamsInboundFenceIndex+1 {
		t.Fatalf("the fence must be the last teardown entry: %T", objs[len(objs)-1].obj)
	}
	meta := objs[teamsInboundFenceIndex].obj.(metav1.Object)
	if meta.GetName() != "test-agent-teams-inbound-netpol" {
		t.Fatalf("fence name = %s", meta.GetName())
	}
}

// withTeamsInboundDelivery is the full fixture with delivery set.
func withTeamsInboundDelivery(delivery string) *agentv1alpha1.PlatformAgent {
	agent := teamsInboundTestAgent()
	agent.Spec.Integration.Teams.Inbound.Delivery = delivery
	return agent
}

func teamsInboundEnvNames(dep *appsv1.Deployment) []string {
	var names []string
	for _, e := range dep.Spec.Template.Spec.Containers[0].Env {
		names = append(names, e.Name)
	}
	return names
}

// An install from before the field carries no delivery; the schema default
// then writes "https". Both render what the receiver rendered before the
// field existed: no delivery variable, the Service's port admitted, so an
// upgrade leaves the receiver's pod template as it is.
func TestAnAbsentDeliveryIsHTTPSAndRendersWhatItDidBefore(t *testing.T) {
	absent := teamsInboundTestAgent()
	wantEnv := []string{
		teamsInboundEnvListen, teamsInboundEnvStatusListen, teamsInboundEnvAppID,
		teamsInboundEnvTenantID, teamsInboundEnvRelayURL, teamsInboundEnvTokenPath,
	}
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"absent": absent,
		"https":  withTeamsInboundDelivery(agentv1alpha1.TeamsInboundDeliveryHTTPS),
		// A value written past the schema's enum is not socket mode.
		"unknown": withTeamsInboundDelivery("websocket"),
	} {
		t.Run(name, func(t *testing.T) {
			if teamsInboundSocketDelivery(agent) {
				t.Fatal("the receiver should deliver over https")
			}
			dep := buildA2ATeamsInboundDeployment(agent)
			if got := teamsInboundEnvNames(dep); !reflect.DeepEqual(got, wantEnv) {
				t.Fatalf("env = %v, want %v: any other variable rolls the receiver of an install that never set delivery", got, wantEnv)
			}
			if !reflect.DeepEqual(dep, buildA2ATeamsInboundDeployment(absent)) {
				t.Fatal("the Deployment differs from the one an absent delivery renders")
			}
			if !reflect.DeepEqual(buildTeamsInboundNetworkPolicy(agent, []string{"10.0.0.10"}), buildTeamsInboundNetworkPolicy(absent, []string{"10.0.0.10"})) {
				t.Fatal("the fence differs from the one an absent delivery renders")
			}
		})
	}
	// Socket delivery belongs to a receiver that runs.
	off := withTeamsInboundDelivery(agentv1alpha1.TeamsInboundDeliverySocket)
	off.Spec.Integration.Teams.Inbound.Enabled = ptr.To(false)
	if teamsInboundSocketDelivery(off) || teamsInboundDeliveryEnv(off) != nil {
		t.Fatal("a receiver that is off has no delivery method")
	}
}

// In socket mode the receiver is told so, and nothing else about its
// Deployment moves: the same image, ports, probes, token and ServiceAccount.
func TestSocketDeliveryIsNamedToTheReceiverAndChangesNothingElseOfIt(t *testing.T) {
	socket := buildA2ATeamsInboundDeployment(withTeamsInboundDelivery(agentv1alpha1.TeamsInboundDeliverySocket))
	c := &socket.Spec.Template.Spec.Containers[0]
	var rest []corev1.EnvVar
	var delivery []string
	for _, e := range c.Env {
		if e.Name == "TEAMS_INBOUND_DELIVERY" {
			delivery = append(delivery, e.Value)
			continue
		}
		rest = append(rest, e)
	}
	if len(delivery) != 1 || delivery[0] != "socket" {
		t.Fatalf("TEAMS_INBOUND_DELIVERY = %v, want one entry, socket", delivery)
	}
	c.Env = rest
	if !reflect.DeepEqual(socket, buildA2ATeamsInboundDeployment(teamsInboundTestAgent())) {
		t.Fatal("socket delivery changed more of the Deployment than the one variable")
	}
	// The proxy variables still come last, after the receiver's own.
	withProxyEnv := teamsInboundEnvNames(buildA2ATeamsInboundDeployment(withProxy(withTeamsInboundDelivery(agentv1alpha1.TeamsInboundDeliverySocket))))
	if len(withProxyEnv) < 8 || withProxyEnv[6] != teamsInboundEnvDelivery {
		t.Fatalf("env = %v, want the delivery variable seventh, ahead of the proxy's", withProxyEnv)
	}
}

// Nothing connects to a socket-mode receiver but the collector: the fence
// loses the public port's rule, keeps the status port's, and its egress is
// what https delivery has.
func TestSocketDeliveryDropsThePublicIngressRuleAndKeepsTheRestOfTheFence(t *testing.T) {
	dns := []string{"10.0.0.10"}
	https := buildTeamsInboundNetworkPolicy(teamsInboundTestAgent(), dns)
	socket := buildTeamsInboundNetworkPolicy(withTeamsInboundDelivery(agentv1alpha1.TeamsInboundDeliverySocket), dns)
	if len(https.Spec.Ingress) != 2 || https.Spec.Ingress[0].Ports[0].Port.IntVal != teamsInboundPort {
		t.Fatalf("https ingress = %+v, want the public port's rule and the status port's", https.Spec.Ingress)
	}
	if len(socket.Spec.Ingress) != 1 {
		t.Fatalf("socket ingress = %+v, want the status port's rule alone", socket.Spec.Ingress)
	}
	for _, rule := range socket.Spec.Ingress {
		for _, port := range rule.Ports {
			if port.Port.IntVal == teamsInboundPort {
				t.Fatalf("the public port is admitted in socket mode: %+v", rule)
			}
		}
	}
	if !reflect.DeepEqual(socket.Spec.Ingress[0], https.Spec.Ingress[1]) {
		t.Fatalf("the status port's rule changed: %+v, want %+v", socket.Spec.Ingress[0], https.Spec.Ingress[1])
	}
	if !reflect.DeepEqual(socket.Spec.Egress, https.Spec.Egress) {
		t.Fatal("socket delivery changed the egress rules")
	}
	if !reflect.DeepEqual(socket.Spec.PolicyTypes, https.Spec.PolicyTypes) || !reflect.DeepEqual(socket.Spec.PodSelector, https.Spec.PodSelector) {
		t.Fatal("socket delivery changed what the fence governs")
	}
}

// The Service is the address https delivery publishes. A switch to socket
// removes it while the receiver keeps running, and a switch back restores
// it.
func TestTheReceiverServiceFollowsTheDeliveryMethod(t *testing.T) {
	ctx := context.Background()
	r, cl := mcpTestReconciler(t)
	name := types.NamespacedName{Name: "test-agent-teams-inbound", Namespace: "test-ns"}
	present := func(obj client.Object) bool {
		t.Helper()
		err := cl.Get(ctx, name, obj)
		if err != nil && !apierrors.IsNotFound(err) {
			t.Fatal(err)
		}
		return err == nil
	}
	deliveryEnv := func() string {
		t.Helper()
		dep := &appsv1.Deployment{}
		if err := cl.Get(ctx, name, dep); err != nil {
			t.Fatal(err)
		}
		for _, e := range dep.Spec.Template.Spec.Containers[0].Env {
			if e.Name == "TEAMS_INBOUND_DELIVERY" {
				return e.Value
			}
		}
		return ""
	}
	for _, step := range []struct {
		delivery    string
		wantService bool
		wantEnv     string
	}{
		{"", true, ""},
		{"socket", false, "socket"},
		// A second pass in socket mode finds no Service and is not an error.
		{"socket", false, "socket"},
		{"https", true, ""},
	} {
		if err := r.reconcileTeamsInbound(ctx, withTeamsInboundDelivery(step.delivery)); err != nil {
			t.Fatalf("delivery %q: %v", step.delivery, err)
		}
		if got := present(&corev1.Service{}); got != step.wantService {
			t.Fatalf("delivery %q: Service present = %v, want %v", step.delivery, got, step.wantService)
		}
		if !present(&appsv1.Deployment{}) || !present(&corev1.ServiceAccount{}) {
			t.Fatalf("delivery %q: the receiver and its ServiceAccount must stay", step.delivery)
		}
		if got := deliveryEnv(); got != step.wantEnv {
			t.Fatalf("delivery %q: TEAMS_INBOUND_DELIVERY = %q, want %q", step.delivery, got, step.wantEnv)
		}
	}
}

// A Service under the receiver's name that this agent does not own is not
// the receiver's: socket mode leaves it standing, as the removal of a
// disabled receiver does.
func TestSocketDeliveryLeavesAnUnownedServiceAlone(t *testing.T) {
	ctx := context.Background()
	agent := withTeamsInboundDelivery(agentv1alpha1.TeamsInboundDeliverySocket)
	squatter := &corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: teamsInboundName(agent), Namespace: agent.Namespace}}
	r, cl := mcpTestReconciler(t, squatter)
	if err := r.reconcileTeamsInbound(ctx, agent); err != nil {
		t.Fatalf("an unowned Service under the receiver's name stopped the reconcile: %v", err)
	}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(squatter), &corev1.Service{}); err != nil {
		t.Fatalf("the unowned Service was touched: %v", err)
	}
}
