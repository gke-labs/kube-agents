package controller

import (
	"context"
	"fmt"
	"os"
	"reflect"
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
//   - the gate's five variables, which are the broker's (credentialProxyProfileEnv),
//     and the identity map's Secret they name (profile_identities_secret.go);
//   - an ingress peer for the profile namespace on kube-proxy's fence;
//   - `get` on pods in the profile namespace, for the pod check every
//     TokenReview caller is held to;
//   - the CA bundle's copy in the profile namespace, for a worker to verify
//     kube-proxy with.
//
// The peer and the profile namespace's objects wait for that namespace's
// fence. Nothing renders without a profile identity.
//
// The workers' side follows from what a pass rendered there, as one of three
// answers (kubeProxyProfileState.route): on, off, or keep.
//
//   - On: the pass rendered the gate, kube-proxy's policy saw the profile
//     fence, the pod read and the CA copy were applied in the profile
//     namespace, and kube-proxy's Deployment has rolled out with the gate.
//   - Off: the profile configuration was read and renders no gate (no
//     profile identity, or a withheld gate), so kube-proxy admits no worker.
//   - Keep: anything not settled or transient (an unreadable profile
//     configuration, no fence yet, a failed write in the profile namespace,
//     kube-proxy still rolling (on a change to the gate's settings, or on any
//     map change in rollout fallback), a replica not yet reporting the map,
//     or a pass that never reached kube-proxy). Each object keeps what its live
//     copy has, so a fault neither rolls the warm pools nor closes the path.
//
// A routed worker pod gets KUBE_PROXY_URL, the CA copy's mount and the
// proxy's mode (withProfileWorkerKubeProxy); worker-adapter then serves the
// harness's kubectl from a loopback that attaches the pod's token and the
// task credential (a2a/worker-adapter/kubeproxy.go). The operator's
// A2A_PROFILE_KUBE_PROXY turns that off for the pools and the Job templates
// alone. The profile fence's egress to kube-proxy (withProfileKubeProxyEgress)
// follows whether kube-proxy admits workers, not the switch: a worker that
// still holds the variables finishes its task, and kube-proxy's gate and its
// own ingress policy remain the control. An unrouted worker's kubectl goes to
// the broker, whose profile role still admits it.
const (
	// a2aProfileKubeProxyEnvVar is the operator-level rollback switch for the
	// workers' route: unset (or empty) or "true", a worker's kubectl goes
	// through kube-proxy once kube-proxy admits workers; "false" renders the
	// pools and the Job templates without it, so kubectl goes to the broker.
	// Any other value is off too, as for A2A_SESSION_CLUSTER_VIEW
	// (a2aSessionClusterViewEnabled): a typo never moves workers onto the
	// wider read path.
	a2aProfileKubeProxyEnvVar = "A2A_PROFILE_KUBE_PROXY"
	a2aProfileKubeProxyOn     = "true"

	// The variables a worker pod is pointed at kube-proxy by. worker-adapter
	// reads the first two (EnvKubeProxyURL, EnvKubeProxyCAFile) and the
	// kubectl wrapper the third (deploy/sandbox/session-kubectl.sh).
	kubeProxyURLEnv    = "KUBE_PROXY_URL"
	kubeProxyCAFileEnv = "KUBE_PROXY_CA_FILE"
	kubeProxyModeEnv   = "KUBE_PROXY_MODE"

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

	// reasonKubeProxyProfileRouteWaiting is the Normal Event on the
	// PlatformAgent while everything a worker's route needs is in place but
	// kube-proxy's Deployment has not rolled out (kubeProxyGateRolledOut). A
	// roll that never ends (a Pending replica, a crash-looping one, a paused
	// Deployment) would otherwise keep workers where they are with no sign.
	// The message is fixed, so the recorder folds the repeats into one Event.
	reasonKubeProxyProfileRouteWaiting  = "KubeProxyProfileRouteWaiting"
	kubeProxyProfileRouteWaitingMessage = "kube-proxy has not finished rolling out with its task credential gate, so AgentProfile workers' kubectl stays as it is (through kube-proxy where it already is, through the credential broker otherwise) until every kube-proxy replica is updated and available"

	// kubeProxyTaskLifetimeCeiling is the longest lifetime ceiling the
	// kube-proxy binary starts with: taskgate's maxLifetimeCeiling.
	kubeProxyTaskLifetimeCeiling = 7 * 24 * time.Hour

	// kubeProxyContainerName is the kube-proxy Deployment's one container.
	kubeProxyContainerName = "kube-proxy"
)

// kubeProxyGateEnvVars are the variables the kube-proxy binary's task
// credential gate reads (kube-proxy/taskgate), which are the ones
// credentialProxyProfileEnv renders. The platform namespace, which the gate's
// log read rule also reads, is not one of them: every render sets it itself
// (kubeProxyPlatformNamespaceEnv), so a pass that carries these over from the
// live Deployment carries no second copy of it.
//
// The environment's map is kept on the list, though no longer rendered, so a
// pass whose profile read fails after an upgrade carries a Deployment that
// still has it.
var kubeProxyGateEnvVars = []string{
	credentialProxyProfileAudienceEnvVar,
	credentialProxyProfileIdentitiesEnvVar,
	credentialProxyProfileIdentitiesFileEnvVar,
	credentialProxyProfileIdentitiesSHA256EnvVar,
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
// was in place when kube-proxy's policy was rendered. objects says the pass
// applied kube-proxy's objects in the profile namespace, the CA copy a worker
// mounts among them (reconcileKubeProxyProfileObjects), and rolledOut that
// kube-proxy's Deployment runs the gate on every replica
// (kubeProxyGateRolledOut) and every replica holds the map the pass wrote
// (kubeProxyHoldsProfileMap), whose answer is mapHeld when it was asked.
type kubeProxyProfileState struct {
	gate      credentialProxyProfileConfig
	read      bool
	fenced    bool
	objects   bool
	rolledOut bool
	mapHeld   *proxyProfileMapHeld
}

// profileKubeProxyRoute is one answer to "is this routed through kube-proxy":
// keep (the zero value, so a pass with no answer keeps), on or off.
type profileKubeProxyRoute int

const (
	profileKubeProxyKeep profileKubeProxyRoute = iota
	profileKubeProxyOn
	profileKubeProxyOff
)

// routed resolves the answer for one object: live is what its applied copy
// has, which keep returns.
func (p profileKubeProxyRoute) routed(live bool) bool {
	switch p {
	case profileKubeProxyOn:
		return true
	case profileKubeProxyOff:
		return false
	default:
		return live
	}
}

// profileKubeProxyReading is a pass's answers: workers for the warm pools and
// the Job templates, egress for the profile fence.
type profileKubeProxyReading struct {
	workers profileKubeProxyRoute
	egress  profileKubeProxyRoute
}

// profileKubeProxySwitchOn reads the operator's rollback switch
// (a2aProfileKubeProxyEnvVar).
func profileKubeProxySwitchOn() bool {
	switch os.Getenv(a2aProfileKubeProxyEnvVar) {
	case "", a2aProfileKubeProxyOn:
		return true
	default:
		return false
	}
}

// admitsWorkers is whether kube-proxy admits AgentProfile workers after this
// pass. Off is definitive: the profile configuration was read and renders no
// gate, so a worker's token is refused at authentication. On needs all of it
// settled: the gate, kube-proxy's policy admitting the profile namespace, the
// pod read and the CA copy applied there (a pod that mounts a missing
// ConfigMap never starts), and every kube-proxy replica running the gate.
// Anything else is keep.
func (s kubeProxyProfileState) admitsWorkers() profileKubeProxyRoute {
	switch {
	case !s.read:
		return profileKubeProxyKeep
	case !s.gate.enabled():
		return profileKubeProxyOff
	case !s.fenced || !s.objects || !s.rolledOut:
		return profileKubeProxyKeep
	default:
		return profileKubeProxyOn
	}
}

// route is the pass's reading. The switch turns the workers off and leaves
// the egress to admitsWorkers: closing it would cut kubectl under workers
// that still hold the variables, and it opens nothing kube-proxy refuses.
func (s kubeProxyProfileState) route() profileKubeProxyReading {
	reading := profileKubeProxyReading{workers: s.admitsWorkers(), egress: s.admitsWorkers()}
	if !profileKubeProxySwitchOn() {
		reading.workers = profileKubeProxyOff
	}
	return reading
}

// profileKubeProxyRouteKey carries a pass's reading on its context, as
// inferenceKeyCallersKey carries the inference keys: the warm pools, the Job
// templates and the profile fence render deep inside the A2A stack.
type profileKubeProxyRouteKey struct{}

func withProfileKubeProxyRoute(ctx context.Context, reading profileKubeProxyReading) context.Context {
	return context.WithValue(ctx, profileKubeProxyRouteKey{}, reading)
}

// profileKubeProxyRouteFrom is the pass's reading; keep for both on a context
// without one, which is a pass that reaches the profile fence ahead of
// kube-proxy's step (a refusal that reconciles the guardrails alone,
// reconcileAgentNetworkGuardrails).
func profileKubeProxyRouteFrom(ctx context.Context) profileKubeProxyReading {
	reading, _ := ctx.Value(profileKubeProxyRouteKey{}).(profileKubeProxyReading)
	return reading
}

// kubeProxyDeploymentRolledOut reports whether every replica of a kube-proxy
// Deployment runs its current template, and that template carries the gate.
func kubeProxyDeploymentRolledOut(dep *appsv1.Deployment) bool {
	want := int32(1)
	if dep.Spec.Replicas != nil {
		want = *dep.Spec.Replicas
	}
	status := dep.Status
	return want > 0 && len(kubeProxyLiveGateEnv(dep)) > 0 && status.ObservedGeneration == dep.Generation &&
		status.Replicas == want && status.UpdatedReplicas == want && status.AvailableReplicas == want
}

// kubeProxyGateRolledOut reads kube-proxy's Deployment, uncached, after the
// pass applied it. A gate change rolls it, one replica at a time, so until
// the roll ends a replica without the gate may answer a worker; a failed read
// is not rolled out. The Deployment is owned, so the pass after the roll ends
// follows from its status change. Not rolled out is logged and written as an
// Event (reasonKubeProxyProfileRouteWaiting).
func (r *PlatformAgentReconciler) kubeProxyGateRolledOut(ctx context.Context, agent *agentv1alpha1.PlatformAgent) bool {
	log := logf.FromContext(ctx)
	live := &appsv1.Deployment{}
	if err := r.a2aReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: kubeProxyName(agent)}, live); err != nil {
		log.Info("kube-proxy's Deployment could not be read back; the workers' kube-proxy route is kept as it is",
			"name", agent.Name, "namespace", agent.Namespace, "error", err.Error())
		return false
	}
	if !kubeProxyDeploymentRolledOut(live) {
		log.Info(kubeProxyProfileRouteWaitingMessage, "name", agent.Name, "namespace", agent.Namespace,
			"generation", live.Generation, "observedGeneration", live.Status.ObservedGeneration,
			"replicas", live.Status.Replicas, "updatedReplicas", live.Status.UpdatedReplicas, "availableReplicas", live.Status.AvailableReplicas)
		r.recordEvent(agent, corev1.EventTypeNormal, reasonKubeProxyProfileRouteWaiting, kubeProxyProfileRouteWaitingMessage)
		return false
	}
	return true
}

// profileWorkerPodRouted reports whether a worker pod carries what
// withProfileWorkerKubeProxy adds.
func profileWorkerPodRouted(spec *corev1.PodSpec) bool {
	for _, c := range spec.Containers {
		if c.Name != profileWorkerContainer {
			continue
		}
		for _, env := range c.Env {
			if env.Name == kubeProxyURLEnv {
				return true
			}
		}
	}
	return false
}

// liveProfilePoolsRouted is, by name, whether each applied warm pool of this
// agent's is routed, for a pass that keeps. Read uncached, so a pool the pass
// before applied is seen as applied.
func (r *PlatformAgentReconciler) liveProfilePoolsRouted(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (map[string]bool, error) {
	pools := &appsv1.DeploymentList{}
	if err := r.a2aReader().List(ctx, pools, client.InNamespace(profileNamespaceName(agent)),
		client.MatchingLabels{a2aComponentLabel: agentProfileWorkerComponent}); err != nil {
		return nil, fmt.Errorf("listing the warm pools to keep their kube-proxy route: %w", err)
	}
	routed := map[string]bool{}
	for i := range pools.Items {
		routed[pools.Items[i].Name] = profileWorkerPodRouted(&pools.Items[i].Spec.Template.Spec)
	}
	return routed, nil
}

// liveDispatchJobParamsRouted is the same for the Job templates the admission
// policy's params hold.
func (r *PlatformAgentReconciler) liveDispatchJobParamsRouted(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (map[string]bool, error) {
	var params agentv1alpha1.DispatchJobTemplateList
	if err := r.a2aReader().List(ctx, &params, client.InNamespace(profileNamespaceName(agent)), client.MatchingLabels(dispatchJobParamLabels(agent))); err != nil {
		return nil, fmt.Errorf("listing the dispatcher's Job templates to keep their kube-proxy route: %w", err)
	}
	routed := map[string]bool{}
	for i := range params.Items {
		if held, ok := dispatchJobParamTemplate(&params.Items[i]); ok {
			routed[params.Items[i].Name] = profileWorkerPodRouted(&held.Spec)
		}
	}
	return routed, nil
}

// routeDispatchJobTemplates applies the pass's reading to the Job templates
// (withProfileJobTemplatesKubeProxy), reading the live params only on keep.
// A failed read leaves the templates unrouted and returns the error: the
// caller publishes none of them that pass.
func (r *PlatformAgentReconciler) routeDispatchJobTemplates(ctx context.Context, agent *agentv1alpha1.PlatformAgent, templates map[string]profileJobTemplates) error {
	route := profileKubeProxyRouteFrom(ctx).workers
	var live map[string]bool
	if route == profileKubeProxyKeep && len(templates) > 0 {
		var err error
		if live, err = r.liveDispatchJobParamsRouted(ctx, agent); err != nil {
			return err
		}
	}
	withProfileJobTemplatesKubeProxy(templates, agent, route, live)
	return nil
}

// withProfileWorkerKubeProxy points a worker pod's kubectl at kube-proxy when
// routed: KUBE_PROXY_URL and KUBE_PROXY_CA_FILE, which start worker-adapter's
// loopback, KUBE_PROXY_MODE for the kubectl wrapper, SANDBOX_MEMORY_LIMIT_BYTES
// for its admission, and the CA copy in the
// profile namespace mounted read-only, so it is outside the per-task reset
// (profileWorkerResetPaths). Applied to the rendered pod, as
// withInferenceKeyEnv is, by the warm pools and the Job templates alike.
func withProfileWorkerKubeProxy(spec *corev1.PodSpec, agent *agentv1alpha1.PlatformAgent, routed bool) {
	if !routed {
		return
	}
	for i := range spec.Containers {
		c := &spec.Containers[i]
		if c.Name != profileWorkerContainer {
			continue
		}
		c.Env = append(c.Env,
			corev1.EnvVar{Name: kubeProxyURLEnv, Value: kubeProxyURL(agent)},
			corev1.EnvVar{Name: kubeProxyCAFileEnv, Value: kubeProxyCACertFile},
			corev1.EnvVar{Name: kubeProxyModeEnv, Value: kubeProxyMode},
			// The container's own memory limit, for the kubectl admission
			// the wrapper runs on this path (#8100): under gVisor the guard
			// can't read it from the cgroup, and without it the admission
			// holds every read to a fail-closed figure.
			corev1.EnvVar{Name: shellSandboxMemoryLimitEnvVar, ValueFrom: &corev1.EnvVarSource{
				ResourceFieldRef: &corev1.ResourceFieldSelector{ContainerName: c.Name, Resource: containerMemoryLimitResource},
			}},
		)
		c.VolumeMounts = append(c.VolumeMounts, corev1.VolumeMount{Name: kubeProxyCAVolumeName, MountPath: kubeProxyCAMountPath, ReadOnly: true})
	}
	spec.Volumes = append(spec.Volumes, corev1.Volume{
		Name: kubeProxyCAVolumeName,
		VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
			LocalObjectReference: corev1.LocalObjectReference{Name: kubeProxyCABundleName(agent)},
		}},
	})
}

// withProfileJobTemplatesKubeProxy is withProfileWorkerKubeProxy over every
// Job template, in the one rendering the dispatch config and the Job
// admission policy's params both take (withTierInferenceKeys). live is, by
// param name, what each applied template has, which keep returns.
func withProfileJobTemplatesKubeProxy(templates map[string]profileJobTemplates, agent *agentv1alpha1.PlatformAgent, route profileKubeProxyRoute, live map[string]bool) {
	for _, set := range templates {
		for name, tmpl := range set {
			withProfileWorkerKubeProxy(&tmpl.Spec, agent, route.routed(live[name]))
		}
	}
}

// profileKubeProxyEgressPeer is kube-proxy's pods in the agent's namespace.
func profileKubeProxyEgressPeer(agent *agentv1alpha1.PlatformAgent) networkingv1.NetworkPolicyPeer {
	return namespacedPodPeer(agent.Namespace, kubeProxySelector(agent))
}

// withProfileKubeProxyEgress opens the profile namespace's fence to
// kube-proxy's port when routed (profileFenceKubeProxyEgress).
func withProfileKubeProxyEgress(np *networkingv1.NetworkPolicy, agent *agentv1alpha1.PlatformAgent, routed bool) *networkingv1.NetworkPolicy {
	if routed {
		np.Spec.Egress = append(np.Spec.Egress, networkingv1.NetworkPolicyEgressRule{
			Ports: []networkingv1.NetworkPolicyPort{tcpPort(kubeProxyPort)},
			To:    []networkingv1.NetworkPolicyPeer{profileKubeProxyEgressPeer(agent)},
		})
	}
	return np
}

// profileFenceOpensKubeProxy reports whether a profile fence carries the
// rule withProfileKubeProxyEgress adds.
func profileFenceOpensKubeProxy(np *networkingv1.NetworkPolicy, agent *agentv1alpha1.PlatformAgent) bool {
	want := kubeProxySelector(agent)
	for _, rule := range np.Spec.Egress {
		for _, to := range rule.To {
			if to.PodSelector != nil && reflect.DeepEqual(to.PodSelector.MatchLabels, want) {
				return true
			}
		}
	}
	return false
}

// profileFenceKubeProxyEgress is whether the profile fence this pass applies
// opens egress to kube-proxy: the pass's egress reading, and on keep the rule
// the applied fence has, as kube-proxy keeps its gate over a failed read. So
// a refusal that reconciles only the guardrails, a transient fault or a
// kube-proxy mid-roll never closes the path under workers pointed at
// kube-proxy, and opens none on a fence without it. Read uncached: the
// cached fence can trail the pass that opened it.
func (r *PlatformAgentReconciler) profileFenceKubeProxyEgress(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	route := profileKubeProxyRouteFrom(ctx).egress
	if route != profileKubeProxyKeep {
		return route.routed(false), nil
	}
	var live networkingv1.NetworkPolicy
	if err := r.a2aReader().Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profileNetpolName(agent)}, &live); err != nil {
		if apierrors.IsNotFound(err) {
			return false, nil
		}
		return false, fmt.Errorf("read the profile NetworkPolicy to keep its kube-proxy egress: %w", err)
	}
	return renderedByAgent(&live, agent, profileNetpolComponent) && profileFenceOpensKubeProxy(&live, agent), nil
}

// kubeProxyProfileEnv is the task credential gate's environment on kube-proxy:
// the broker's profile-role variables, unchanged. The binary reads those five
// and the identity map's file they name, and no other, for the gate, and takes
// the profile audience's callers from the map's keys, so the workers go on no
// caller list here. The gate's log read rule also reads the platform namespace,
// which every kube-proxy render carries (kubeProxyPlatformNamespaceEnv).
func kubeProxyProfileEnv(gate credentialProxyProfileConfig) []corev1.EnvVar {
	return profileRoleEnv(gate, gate.Rollout[proxyNameKubeProxy])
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
// pass. The profile namespace's own fence opens egress to kube-proxy only once
// kube-proxy admits workers (withProfileKubeProxyEgress), so where
// NetworkPolicy is enforced the peer admits nothing before that.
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
// namespace only. A routed worker mounts it (withProfileWorkerKubeProxy), so
// it stays while the gate is off: the bundle is public, and a pod that mounts
// a missing ConfigMap never starts.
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
//     withheld gate): the pod read is removed, so it doesn't outlive the
//     workers it was for, and the passes after don't look again
//     (kubeProxyProfileObjectsAbsent). The CA copy stays until the
//     PlatformAgent is deleted: a worker pod or a Job made from an earlier
//     template may still mount it, the bundle is public, and the next gate
//     applies the current one before any worker is routed;
//   - the profile configuration unreadable: left as they are, as the gate is.
//
// A failure is the profile namespace's: logged, written as an Event, and no
// cost to the agent's own namespace (profileNamespaceFailure). It reports
// whether this pass applied them, which a worker's route through kube-proxy
// waits on (kubeProxyProfileState.admitsWorkers).
func (r *PlatformAgentReconciler) reconcileKubeProxyProfileObjects(ctx context.Context, agent *agentv1alpha1.PlatformAgent, state kubeProxyProfileState) bool {
	key := client.ObjectKeyFromObject(agent)
	switch {
	case !state.read:
	case !state.gate.enabled():
		if _, absent := r.kubeProxyProfileObjectsAbsent.Load(key); absent {
			return false
		}
		if err := r.deleteKubeProxyProfileNamespace(ctx, agent, false); err != nil {
			r.profileNamespaceFailure(ctx, agent, "delete kube-proxy's pod-read Role", err)
			return false
		}
		r.kubeProxyProfileObjectsAbsent.Store(key, true)
	case state.fenced:
		r.kubeProxyProfileObjectsAbsent.Delete(key)
		if err := r.reconcileKubeProxyProfileNamespace(ctx, agent); err != nil {
			r.profileNamespaceFailure(ctx, agent, "apply kube-proxy's pod-read Role or CA bundle copy", err)
			return false
		}
		return true
	}
	return false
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
// binding from the profile namespace, and with caBundle its CA bundle copy,
// each only if it carries this agent's labels. On PlatformAgent deletion,
// with the copy, as the broker's pod-read pair goes
// (deleteCredentialBrokerProfilePodRead), and without it when the gate goes
// off (reconcileKubeProxyProfileObjects): nothing owns them. Read uncached:
// Role is a kind this controller doesn't watch.
func (r *PlatformAgentReconciler) deleteKubeProxyProfileNamespace(ctx context.Context, agent *agentv1alpha1.PlatformAgent, caBundle bool) error {
	namespace := profileNamespaceName(agent)
	type ownedObject struct {
		obj       client.Object
		name      string
		component string
	}
	objects := []ownedObject{
		{&rbacv1.RoleBinding{}, kubeProxyPodReadName(agent), kubeProxyProfilePodReadComponent},
		{&rbacv1.Role{}, kubeProxyPodReadName(agent), kubeProxyProfilePodReadComponent},
	}
	if caBundle {
		objects = append(objects, ownedObject{&corev1.ConfigMap{}, kubeProxyCABundleName(agent), kubeProxyProfileCABundleComponent})
	}
	for _, owned := range objects {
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
