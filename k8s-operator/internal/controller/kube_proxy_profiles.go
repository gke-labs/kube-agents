package controller

import (
	"context"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/nats-io/nkeys"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// AgentProfile workers as kube-proxy callers, the proxy's side. kube-proxy's
// task credential gate (kube-proxy/taskgate) holds a worker's requests to the
// cluster its task credential names, and the binary admits the profile
// audience from exactly the ServiceAccounts in the gate's identity map.
//
// What kube-proxy needs from the operator, all rendered from the value the
// broker's profile role renders from (credentialProxyProfileConfig), read once
// a pass, so the two name the same workers and trust the same key:
//
//   - the gate's four variables, which are the broker's (credentialProxyProfileEnv);
//   - an ingress peer for the profile namespace on kube-proxy's fence;
//   - `get` on pods in the profile namespace, for the pod check every
//     TokenReview caller is held to;
//   - the CA bundle's copy in the profile namespace, for a worker to verify
//     kube-proxy with.
//
// The peer and the profile namespace's objects wait for that namespace's
// fence. Worker pods get no KUBE_PROXY_URL and the profile namespace's fence
// opens no egress to kube-proxy, so no worker calls it. Nothing renders
// without a profile identity.
const (
	// kubeProxyProfilePodReadComponent and kubeProxyProfileCABundleComponent
	// are the a2a component labels on kube-proxy's objects in the profile
	// namespace, which carry no owner reference and are known as this
	// agent's by their labels.
	kubeProxyProfilePodReadComponent  = "kube-proxy-pod-read"
	kubeProxyProfileCABundleComponent = "profile-kube-proxy-ca-bundle"

	// reasonKubeProxyProfileGateWithheld is the Warning Event on the
	// PlatformAgent when the gate is left off kube-proxy
	// (kubeProxyProfileGateProblem).
	reasonKubeProxyProfileGateWithheld = "KubeProxyProfileGateWithheld"

	// kubeProxyTaskLifetimeCeiling is the longest lifetime ceiling the
	// kube-proxy binary starts with: taskgate's maxLifetimeCeiling.
	kubeProxyTaskLifetimeCeiling = 7 * 24 * time.Hour

	// kubeProxyContainerName is the kube-proxy Deployment's one container.
	kubeProxyContainerName = "kube-proxy"
)

// kubeProxyGateEnvVars are the variables the kube-proxy binary's task
// credential gate reads (kube-proxy/taskgate), which are the ones
// credentialProxyProfileEnv renders.
var kubeProxyGateEnvVars = []string{
	credentialProxyProfileAudienceEnvVar,
	credentialProxyProfileIdentitiesEnvVar,
	credentialProxyTaskSigningKeysEnvVar,
	credentialProxyTaskCredentialMaxLifetimeEnvVar,
}

// kubeProxyWorkerUser matches an identity map key the kube-proxy binary
// accepts: taskgate's serviceAccountUser.
var kubeProxyWorkerUser = regexp.MustCompile(`\Asystem:serviceaccount:[a-z0-9]([a-z0-9-]*[a-z0-9])?:[a-z0-9]([a-z0-9.-]*[a-z0-9])?\z`)

// kubeProxyProfileState is what one pass of reconcileKubeProxy rendered for
// profiles: the gate it rendered from (the zero value when it rendered none,
// or carried the live Deployment's over a failed read), whether the profile
// configuration was read at all, and whether the profile namespace's fence
// was in place when kube-proxy's policy was rendered.
type kubeProxyProfileState struct {
	gate   credentialProxyProfileConfig
	read   bool
	fenced bool
}

// kubeProxyProfileEnv is the task credential gate's environment on kube-proxy:
// the broker's profile-role variables, unchanged. The binary reads those four
// and no other for the gate, and takes the profile audience's callers from the
// identity map's keys, so the workers go on no caller list here.
func kubeProxyProfileEnv(gate credentialProxyProfileConfig) []corev1.EnvVar {
	return credentialProxyProfileEnv(gate)
}

// kubeProxyProfileGateProblem says why the kube-proxy binary would refuse to
// start on c, or "" when it starts. Each case is one of the binary's startup
// errors (taskgate.LoadConfig, proxyserver's AudienceCallers checks), none of
// which the operator's own renders reach today: a worker ServiceAccount lives
// in the profile namespace and kube-proxy's own callers in the agent's, the
// profile name and tier are validated labels, the lifetime is bounded by the
// CRD and the key is derived from a validated seed. They are checked because
// a kube-proxy that cannot start takes every agent kubectl in the install
// with it, and a CRD edited or older than this operator can admit what the
// current one refuses.
func kubeProxyProfileGateProblem(agent *agentv1alpha1.PlatformAgent, c credentialProxyProfileConfig) string {
	own := map[string]string{kubeProxyAllowedCaller(agent): "CREDENTIAL_PROXY_ALLOWED_CALLERS"}
	// The session callers reach the binary only under the session pods'
	// cluster view (buildKubeProxyDeploymentWithGateEnv); without it the
	// session ServiceAccount is no caller of kube-proxy's to collide with.
	if a2aSessionClusterViewEnabled(agent) {
		own[a2aSessionBrokerCaller(agent)] = "CREDENTIAL_PROXY_SESSION_CALLERS"
	}
	for _, id := range c.Identities {
		if list, taken := own[id.ServiceAccount]; taken {
			return fmt.Sprintf("worker ServiceAccount %q is also on kube-proxy's %s; a caller is admitted for one audience", id.ServiceAccount, list)
		}
		if !kubeProxyWorkerUser.MatchString(id.ServiceAccount) {
			return fmt.Sprintf("identity map key %q is not a ServiceAccount user", id.ServiceAccount)
		}
		if !isDNS1123LabelToken(id.Profile) || !isDNS1123LabelToken(id.Tier) {
			return fmt.Sprintf("identity %q names profile %q and tier %q, which are not both dot-free DNS-1123 labels", id.ServiceAccount, id.Profile, id.Tier)
		}
	}
	if c.TaskSigningPublic != "" && !nkeys.IsValidPublicClusterKey(c.TaskSigningPublic) {
		return "the task-signing public key is not a cluster public key (C...)"
	}
	// As taskgate.ParseMaxLifetime reads it: surrounding space is trimmed, and
	// blank is the binary's default.
	if value := strings.TrimSpace(c.MaxLifetime.Value); c.MaxLifetime.Name != "" && value != "" {
		lifetime, err := time.ParseDuration(value)
		if err != nil || lifetime <= 0 || lifetime > kubeProxyTaskLifetimeCeiling {
			return fmt.Sprintf("%s=%q is not a duration above zero and at most %s", c.MaxLifetime.Name, c.MaxLifetime.Value, kubeProxyTaskLifetimeCeiling)
		}
	}
	return ""
}

// kubeProxyProfileGate is what kube-proxy's profile wiring renders from: c
// itself, or the zero value and the reason when the binary would not start on
// it. Withheld, kube-proxy runs as it does without profiles: it accepts no
// profile audience, so a worker's token is refused at authentication.
func kubeProxyProfileGate(agent *agentv1alpha1.PlatformAgent, c credentialProxyProfileConfig) (credentialProxyProfileConfig, string) {
	if !c.enabled() {
		return credentialProxyProfileConfig{}, ""
	}
	if problem := kubeProxyProfileGateProblem(agent, c); problem != "" {
		return credentialProxyProfileConfig{}, problem
	}
	return c, ""
}

// kubeProxyProfileGateFor is kubeProxyProfileGate, with a withheld gate logged
// and written as a Warning Event on the PlatformAgent.
func (r *PlatformAgentReconciler) kubeProxyProfileGateFor(ctx context.Context, agent *agentv1alpha1.PlatformAgent, c credentialProxyProfileConfig) credentialProxyProfileConfig {
	gate, problem := kubeProxyProfileGate(agent, c)
	if problem != "" {
		msg := "kube-proxy's task credential gate is not rendered, so it admits no AgentProfile worker: " + problem
		logf.FromContext(ctx).Info(msg, "name", agent.Name, "namespace", agent.Namespace)
		r.recordEvent(agent, corev1.EventTypeWarning, reasonKubeProxyProfileGateWithheld, msg)
	}
	return gate
}

// kubeProxyGateEnvFor is the gate this pass renders from and its environment.
// With the profile configuration read, both come from it
// (kubeProxyProfileGateFor). With the read failed, the environment is the
// gate variables the live Deployment carries, unchanged and in its order, and
// the gate is the zero value: the pod template stays as it is, so a fault in
// reading profiles neither turns the gate off nor rolls kube-proxy, and the
// rest of kube-proxy (its certificate, CA bundle, image, scope) reconciles as
// on any pass. No Deployment yet renders no gate. The Deployment is read
// uncached, so a gate the pass before applied is never missed.
func (r *PlatformAgentReconciler) kubeProxyGateEnvFor(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profileRead credentialProxyProfileRead) (credentialProxyProfileConfig, []corev1.EnvVar, error) {
	if profileRead.err == nil {
		gate := r.kubeProxyProfileGateFor(ctx, agent, profileRead.config)
		return gate, kubeProxyProfileEnv(gate), nil
	}
	live := &appsv1.Deployment{}
	if err := r.a2aReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: kubeProxyName(agent)}, live); err != nil {
		if apierrors.IsNotFound(err) {
			return credentialProxyProfileConfig{}, nil, nil
		}
		return credentialProxyProfileConfig{}, nil, fmt.Errorf("failed to read kube-proxy's Deployment to keep its task credential gate while the profile configuration is unreadable: %w", err)
	}
	carried := kubeProxyLiveGateEnv(live)
	logf.FromContext(ctx).Info("the profile configuration could not be read; kube-proxy keeps the task credential gate it runs with",
		"name", agent.Name, "namespace", agent.Namespace, "gateVariables", len(carried), "error", profileRead.err.Error())
	return credentialProxyProfileConfig{}, carried, nil
}

// kubeProxyLiveGateEnv is the gate's variables on a kube-proxy Deployment, in
// the order it carries them.
func kubeProxyLiveGateEnv(dep *appsv1.Deployment) []corev1.EnvVar {
	var out []corev1.EnvVar
	for _, c := range dep.Spec.Template.Spec.Containers {
		if c.Name != kubeProxyContainerName {
			continue
		}
		for _, env := range c.Env {
			if slices.Contains(kubeProxyGateEnvVars, env.Name) {
				out = append(out, env)
			}
		}
	}
	return out
}

// kubeProxyProfilePeerFenced reports whether the profile namespace's fence is
// in place, which kube-proxy's peer for it waits on, as the bus's and
// LiteLLM's do: a policy admitting profile pods is not applied over pods
// their own fence doesn't yet confine. A read failure withholds the peer and
// stops nothing else (profileNamespaceFailure). kube-proxy renders ahead of
// the step that applies the fence, so the peer follows it by one pass.
func (r *PlatformAgentReconciler) kubeProxyProfilePeerFenced(ctx context.Context, agent *agentv1alpha1.PlatformAgent) bool {
	fenced, err := r.profileFenced(ctx, agent)
	if err != nil {
		r.profileNamespaceFailure(ctx, agent, "read for kube-proxy's policy", err)
	}
	return fenced
}

// withKubeProxyProfilePeer adds the profile namespace to kube-proxy's ingress
// fence, on the proxy port, when admit says the gate renders and the profile
// namespace is fenced (kubeProxyProfilePeerFenced). Namespace-wide, as the
// broker admits it (credentialProxyProfilePeer): TokenReview, the profile
// audience, the identity map and the task credential are what a peer has to
// pass. The profile namespace's own fence opens no egress to kube-proxy, so
// where NetworkPolicy is enforced the peer admits nothing until that rule
// lands with the workers' switch.
func withKubeProxyProfilePeer(np *networkingv1.NetworkPolicy, agent *agentv1alpha1.PlatformAgent, admit bool) *networkingv1.NetworkPolicy {
	if admit && len(np.Spec.Ingress) > 0 {
		np.Spec.Ingress[0].From = append(np.Spec.Ingress[0].From, profileNamespacePeer(agent))
	}
	return np
}

// buildKubeProxyProfilePodReadRole is buildKubeProxyPodReadRole in the profile
// namespace, where AgentProfile workers run: the same `get` on pods, for the
// same check, and the same backstop to the minimal ClusterRole's pod read. It
// carries this agent's labels rather than an owner reference, which can't
// cross namespaces.
func buildKubeProxyProfilePodReadRole(agent *agentv1alpha1.PlatformAgent) *rbacv1.Role {
	role := buildKubeProxyPodReadRole(agent)
	role.Namespace = profileNamespaceName(agent)
	role.Labels = a2aLabels(agent, kubeProxyProfilePodReadComponent)
	return role
}

// buildKubeProxyProfilePodReadRoleBinding binds that Role to kube-proxy's
// ServiceAccount, which lives in the agent's namespace.
func buildKubeProxyProfilePodReadRoleBinding(agent *agentv1alpha1.PlatformAgent) *rbacv1.RoleBinding {
	binding := buildKubeProxyPodReadRoleBinding(agent)
	binding.Namespace = profileNamespaceName(agent)
	binding.Labels = a2aLabels(agent, kubeProxyProfilePodReadComponent)
	return binding
}

// buildKubeProxyProfileCABundle is the agent namespace's kube-proxy CA bundle,
// copied into the profile namespace: a pod mounts a ConfigMap from its own
// namespace only. No worker mounts it yet.
func buildKubeProxyProfileCABundle(agent *agentv1alpha1.PlatformAgent, data map[string]string) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      kubeProxyCABundleName(agent),
			Namespace: profileNamespaceName(agent),
			Labels:    a2aLabels(agent, kubeProxyProfileCABundleComponent),
		},
		Data: data,
	}
}

// reconcileKubeProxyProfileObjects keeps kube-proxy's objects in the profile
// namespace in step with state, what reconcileKubeProxy rendered this pass.
// reconcileKubeProxy calls it once its own objects are applied, so it runs on
// every pass that reconciles kube-proxy, whatever the pass does afterwards. It
// needs nothing the rest of the pass creates: a gate implies the profile
// namespace existed when the profile configuration was read, the fence is the
// reading kube-proxy's policy took, and a namespace that is missing has
// nothing to remove.
//
//   - a gate and the fence: applied, the rule the broker's pod read there
//     follows (reconcileCredentialBrokerProfilePodRead);
//   - a gate before the fence: left as they are;
//   - the profile configuration read and no gate (no profile identity, or a
//     withheld gate): removed, so no pod read outlives the workers it was for
//     and no CA copy sits there going stale. Once they are gone the passes
//     after don't look again (kubeProxyProfileObjectsAbsent);
//   - the profile configuration unreadable: left as they are, as the gate is.
//
// A failure is the profile namespace's: logged, written as an Event, and no
// cost to the agent's own namespace (profileNamespaceFailure).
func (r *PlatformAgentReconciler) reconcileKubeProxyProfileObjects(ctx context.Context, agent *agentv1alpha1.PlatformAgent, state kubeProxyProfileState) {
	key := client.ObjectKeyFromObject(agent)
	switch {
	case !state.read:
	case !state.gate.enabled():
		if _, absent := r.kubeProxyProfileObjectsAbsent.Load(key); absent {
			return
		}
		if err := r.deleteKubeProxyProfileNamespace(ctx, agent); err != nil {
			r.profileNamespaceFailure(ctx, agent, "delete kube-proxy's pod-read Role or CA bundle copy", err)
			return
		}
		r.kubeProxyProfileObjectsAbsent.Store(key, true)
	case state.fenced:
		r.kubeProxyProfileObjectsAbsent.Delete(key)
		if err := r.reconcileKubeProxyProfileNamespace(ctx, agent); err != nil {
			r.profileNamespaceFailure(ctx, agent, "apply kube-proxy's pod-read Role or CA bundle copy", err)
		}
	}
}

// reconcileKubeProxyProfileNamespace applies kube-proxy's objects in the
// profile namespace: the pod-read Role and binding, and the CA bundle's copy.
// It runs every pass kube-proxy reconciles with a gate and the fence, after
// ensureKubeProxyCABundle has applied the bundle it copies, so a rotated CA
// reaches the copy in the pass that rotates it. The bundle is read uncached,
// as copyProfileCABundle reads the bus's.
func (r *PlatformAgentReconciler) reconcileKubeProxyProfileNamespace(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	namespace := profileNamespaceName(agent)
	for _, obj := range []client.Object{
		buildKubeProxyProfilePodReadRole(agent),
		buildKubeProxyProfilePodReadRoleBinding(agent),
	} {
		if err := r.applyManaged(ctx, agent, obj); err != nil {
			return fmt.Errorf("kube-proxy's pod-read %T in %s: %w", obj, namespace, err)
		}
	}
	src := &corev1.ConfigMap{}
	if err := r.a2aReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: kubeProxyCABundleName(agent)}, src); err != nil {
		return fmt.Errorf("reading kube-proxy's CA bundle to copy into %s: %w", namespace, err)
	}
	if err := r.applyManaged(ctx, agent, buildKubeProxyProfileCABundle(agent, src.Data)); err != nil {
		return fmt.Errorf("kube-proxy's CA bundle copy in %s: %w", namespace, err)
	}
	return nil
}

// deleteKubeProxyProfileNamespace removes kube-proxy's pod-read Role and
// binding and its CA bundle copy from the profile namespace, each only if it
// carries this agent's labels. On PlatformAgent deletion, as the broker's
// pod-read pair goes (deleteCredentialBrokerProfilePodRead), and when the
// gate goes off (reconcileKubeProxyProfileObjects): nothing owns them. Read
// uncached: Role is a kind this controller doesn't watch.
func (r *PlatformAgentReconciler) deleteKubeProxyProfileNamespace(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	namespace := profileNamespaceName(agent)
	for _, owned := range []struct {
		obj       client.Object
		name      string
		component string
	}{
		{&rbacv1.RoleBinding{}, kubeProxyPodReadName(agent), kubeProxyProfilePodReadComponent},
		{&rbacv1.Role{}, kubeProxyPodReadName(agent), kubeProxyProfilePodReadComponent},
		{&corev1.ConfigMap{}, kubeProxyCABundleName(agent), kubeProxyProfileCABundleComponent},
	} {
		if err := r.a2aReader().Get(ctx, types.NamespacedName{Namespace: namespace, Name: owned.name}, owned.obj); err != nil {
			if apierrors.IsNotFound(err) {
				continue
			}
			return fmt.Errorf("kube-proxy's %T in %s: %w", owned.obj, namespace, err)
		}
		if !agentLabelsMarkComponent(owned.obj, agent, owned.component) {
			continue
		}
		if err := client.IgnoreNotFound(r.Delete(ctx, owned.obj)); err != nil {
			return fmt.Errorf("deleting kube-proxy's %T in %s: %w", owned.obj, namespace, err)
		}
	}
	return nil
}
