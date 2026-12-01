package controller

// The AgentProfile workers (#3655, PR 5b): one builder for the worker pod,
// which the warm pools here and PR 6's Jobs both render, and the warm pool
// itself, a Deployment per (profile, interactive tier) in the profile
// namespace. The pod's shape is contract addendum 10 on #3655, and the worker
// it runs is the adapter's profile mode (a2a/worker-adapter/profile.go).

import (
	"context"
	"encoding/json"
	goerrors "errors"
	"fmt"
	"strconv"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/profilepod"
)

// profileWorkerMode is how a worker pod runs: a warm pool's pods serve task
// after task, a Job's pod serves one (PROFILE_WORKER_ONE_SHOT).
type profileWorkerMode int

const (
	profileWorkerPool profileWorkerMode = iota
	profileWorkerOneShot
)

const (
	profileWorkerContainer = "worker"
	// profileWorkerResetPathsEnv is lib.EnvProfileResetPaths: the
	// directories the worker empties after every task.
	profileWorkerResetPathsEnv = "A2A_PROFILE_RESET_PATHS"
	// profileWorkerUID is the worker image's user (a2a-worker, the node base image's
	// node user), and its FSGroup.
	profileWorkerUID = 1000
	// profileWorkerStatusPort is lib.ProfileWorkerStatusPort: /readyz and
	// /healthz, pod-local.
	profileWorkerStatusPort = 8080

	// fleetAuditScratchDirEnv is the fleet-audit scripts' working directory
	// (agents/platform/skills/fleet-audit/scripts/audit_report.py).
	fleetAuditScratchDirEnv = "FLEET_AUDIT_SCRATCH_DIR"
	// kubeconfigDirEnv is the directory the fleet-audit collectors and the
	// credential-proxy shim keep per-cluster kubeconfigs in
	// (credential_proxy_client.kubeconfig_dir), in place of
	// $HERMES_HOME/.kubeconfigs, which a profile worker can't create.
	kubeconfigDirEnv = "KUBE_AGENTS_KUBECONFIG_DIR"
	// profileWorkerKubeconfigDir is on the scratch mount; see its env entry.
	profileWorkerKubeconfigDir = profileWorkerScratchPath + "/.kubeconfigs"

	profileWorkerScratchVolume = "scratch"
	profileWorkerScratchPath   = "/scratch"
	// 2Gi: the session worker, the same image and harness, left its 1Gi
	// scratch at 4 KiB over a week of dev-lane sessions (a2a/gateway/
	// spawn.go). A persona's version-control skill keeps its working copies
	// here too (KUBE_AGENTS_VCS_ROOT in a2a/Dockerfile.worker); the broker
	// refuses a clone over 256 MiB by default. Twice that floor keeps
	// the worker's whole ephemeral request inside Autopilot's 10Gi per pod
	// with up to profileWorkerAutopilotToolLimit tools.
	profileWorkerScratchSizeLimit = "2Gi"
	// profileWorkerAutopilotToolLimit is how many tools a profile can carry
	// before the worker's ephemeral-storage request passes Autopilot's 10Gi
	// per-pod ceiling, with image volumes off (Autopilot's case), where each
	// tool is staged into its own emptyDir (profilepod's toolStagingSizeLimit).
	profileWorkerAutopilotToolLimit = 10

	// The root filesystem is read-only, so what the harness and its tools
	// write outside the volumes above needs a volume of its own: $HOME (the
	// image user's, for tool caches and config) and /tmp.
	profileWorkerHomeVolume       = "home"
	profileWorkerHomePath         = "/home/node"
	profileWorkerTmpVolume        = "tmp"
	profileWorkerTmpPath          = "/tmp"
	profileWorkerHomeTmpSizeLimit = "1Gi"

	// The harness's per-task config directories (its CLAUDE_CONFIG_DIR):
	// an emptyDir of their own, apart from the working directory, which the
	// worker renders the persona into read-only (lib.ProfileConfigRoot).
	profileWorkerConfigVolume = "harness-config"
	profileWorkerConfigPath   = "/var/run/kube-agents/harness-config"

	// The proxy token the confirm carries (addendum 8), written by the
	// worker for the task's lifetime. Memory-backed, so it never lands on a
	// node disk.
	profileWorkerTaskTokenVolume = "task-token"
	profileWorkerTaskTokenPath   = "/var/run/kube-agents/task-token" // #nosec G101 -- Mount path, not a credential

	// The worker's broker token: a projected ServiceAccount token for the
	// broker's profile audience (#4257).
	profileWorkerBrokerTokenVolume = "credential-proxy-token"            // #nosec G101 -- Volume name, not a credential
	profileWorkerBrokerTokenPath   = "/var/run/secrets/credential-proxy" // #nosec G101 -- Mount path, not a credential
	profileWorkerBrokerTokenFile   = "token"
	profileWorkerBrokerTokenExpiry = 3600

	// profileWorkerImagePath is the worker image's PATH, which the tools'
	// bin directories go in front of.
	// /opt/credential-proxy/bin comes first (gcloud shim), followed by
	// /usr/local/bin/kubectl (a2a/Dockerfile.worker), which routes through
	// <agent>-kube-proxy when KUBE_PROXY_URL is set and delegates to
	// credential-proxy-exec kubectl on AgentProfile workers where it is unset.
	profileWorkerImagePath = "/opt/credential-proxy/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)

// profileWorkerLabels are a worker pod's labels: the agent's, the worker
// component, and the profile and tier the dispatcher's pool selects on
// (lib.ProfilePoolSelector).
func profileWorkerLabels(agent *agentv1alpha1.PlatformAgent, profile, tier string) map[string]string {
	labels := a2aLabels(agent, agentProfileWorkerComponent)
	labels[agentProfileNameLabel] = profile
	labels[agentProfileTierLabel] = tier
	return labels
}

// profileWorkerGitopsStateEnv names the keys of the agent's gitops-state
// ConfigMap a profile worker gets as environment, and the variable each
// becomes (gke-labs/kube-agents#7632). The worker has no state mount (the
// ConfigMap is in the agent's namespace, the worker in the profile
// namespace) and its task credential is refused the kubectl read, yet the
// fleet-audit scripts' --store-only steps resolve the report store key from
// these keys (audit_report.shadow_store_repo, through
// gitops_workspace.get_managed_repos, get_gitops_repo and github_host), and
// the broker checks the write against the same keys from its own mount
// (credential_proxy.report_write_permitted). Only those three: managed_repos
// is the list, gitops_repo chooses among several, and github_host decides
// which GitHub entries count and how they are named. context_repos changes
// neither the count nor the store key, so it stays off. gitops_workspace.py's
// STATE_ENV_NAMES is the reader's copy of this table, and a2a/worker-adapter's
// tool-child allowlist passes the names on.
var profileWorkerGitopsStateEnvNames = []struct{ key, env string }{
	{gitopsStateManagedReposKey, "GITOPS_STATE_MANAGED_REPOS"},
	{gitopsStateGitOpsRepoKey, "GITOPS_STATE_GITOPS_REPO"},
	{gitopsStateGitHubHostKey, "GITOPS_STATE_GITHUB_HOST"},
}

// profileWorkerGitopsStateEnv is the worker's environment for gitopsState,
// the live gitops-state ConfigMap's data (profileWorkerGitopsState): one
// variable per key in profileWorkerGitopsStateEnvNames that holds a value,
// in that order. A key absent or blank renders nothing, so an install
// whose ConfigMap holds none of them (no repository registered: the
// operator then writes no managed_repos key at all) renders the pod as
// before. The reader takes a set variable as the key's value and an unset
// one, beside a set one, as a key the ConfigMap doesn't hold.
func profileWorkerGitopsStateEnv(gitopsState map[string]string) []corev1.EnvVar {
	var env []corev1.EnvVar
	for _, k := range profileWorkerGitopsStateEnvNames {
		v := gitopsState[k.key]
		switch {
		case strings.TrimSpace(v) != "":
			env = append(env, corev1.EnvVar{Name: k.env, Value: v})
		case gitopsState != nil && k.key == gitopsStateManagedReposKey:
			// The live ConfigMap exists and registers no repository (an
			// install with no forge leaves the key out): rendered empty,
			// which the reader takes as a known-empty list (no forge),
			// rather than left unset, which would send it to the kubectl
			// read a profile task can't make.
			env = append(env, corev1.EnvVar{Name: k.env, Value: ""})
		}
	}
	return env
}

// profileWorkerGitopsState is the data of the agent's live gitops-state
// ConfigMap, the keys profileWorkerGitopsStateEnv renders, for the profile
// worker pods: the live object rather than the spec seed, because the
// reconcile merges repositories registered since (reconcileGitopsStateConfigMap)
// and the broker checks a report write against the live list. Read through
// the reconciler's client: the operator already watches ConfigMaps (it owns
// this one) and may read them, so this needs no new RBAC. nil when the
// ConfigMap doesn't exist yet.
func (r *PlatformAgentReconciler) profileWorkerGitopsState(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (map[string]string, error) {
	cm := &corev1.ConfigMap{}
	if err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: agent.Name + gitopsStateConfigMapSuffix}, cm); err != nil {
		if apierrors.IsNotFound(err) {
			return nil, nil
		}
		return nil, err
	}
	out := map[string]string{}
	for _, k := range profileWorkerGitopsStateEnvNames {
		v, ok := cm.Data[k.key]
		if !ok {
			continue
		}
		switch k.key {
		case gitopsStateManagedReposKey:
			clean, ok := profileWorkerManagedRepos(v)
			if !ok {
				// A list the operator can't use (one that doesn't parse, which
				// the agent also reports as CorruptManagedRepos, or one with
				// no usable entry or an entry it can't rebuild) could carry
				// anything, so it isn't copied into a pod spec. A marker that
				// parses as no list stands in for it: the worker's reader then
				// fails the way it does on the mount ("holds a value this
				// image cannot use") rather than reading no forge.
				out[k.key] = profileWorkerUnusableRepos
				continue
			}
			out[k.key] = clean
		case gitopsStateGitOpsRepoKey:
			if clean, ok := profileWorkerGitOpsRepo(v); ok {
				out[k.key] = clean
			}
		default:
			out[k.key] = v
		}
	}
	return out, nil
}

// profileWorkerManagedRepos is a managed_repos value as the profile worker
// pods get it: each entry's URL rebuilt from its parsed host and path, so
// userinfo an administrator pasted into the ConfigMap (a token in a clone
// URL) never reaches a pod spec in the profile namespace, where more readers
// see it than the ConfigMap in the agent's. false when the list doesn't
// parse.
func profileWorkerManagedRepos(raw string) (string, bool) {
	entries, err := parseManagedRepoEntries(raw)
	if err != nil {
		return "", false
	}
	if len(entries) == 0 {
		// An empty list registers no repository (no forge). A list with
		// entries of which none is usable (a blank type or url, a null) is
		// not empty: the mount's reader refuses it, so the worker gets the
		// marker, never the no-forge answer.
		var items []json.RawMessage
		if err := json.Unmarshal([]byte(strings.TrimSpace(raw)), &items); err == nil && len(items) > 0 {
			return "", false
		}
		return "", true
	}
	clean := make([]agentv1alpha1.ManagedRepoEntry, 0, len(entries))
	for _, e := range entries {
		u, ok := profileWorkerRepoValue(e.URL)
		if !ok {
			// One entry the operator can't rebuild makes the list unusable
			// rather than shorter: a list that silently lost a repository
			// would resolve another store key, or none, where the mount's
			// reader would refuse it.
			return "", false
		}
		clean = append(clean, agentv1alpha1.ManagedRepoEntry{Type: e.Type, URL: u})
	}
	out, err := json.Marshal(clean)
	if err != nil {
		return "", false
	}
	return string(out), true
}

// profileWorkerGitOpsRepo is a gitops_repo value as the profile worker pods
// get it: the {type, url} entry the operator writes, its URL rebuilt as in
// profileWorkerManagedRepos, or a plain repository value with its userinfo
// dropped. false when it doesn't parse.
func profileWorkerGitOpsRepo(raw string) (string, bool) {
	text := strings.TrimSpace(raw)
	if strings.HasPrefix(text, "{") {
		var e agentv1alpha1.ManagedRepoEntry
		if err := json.Unmarshal([]byte(text), &e); err != nil {
			return "", false
		}
		u, ok := profileWorkerRepoValue(e.URL)
		if !ok {
			return "", false
		}
		out, err := json.Marshal(agentv1alpha1.ManagedRepoEntry{Type: e.Type, URL: u})
		if err != nil {
			return "", false
		}
		return string(out), true
	}
	return profileWorkerRepoValue(text)
}

// profileWorkerUnusableRepos stands in for a managed_repos value the operator
// can't use: text that parses as no list, so the worker's reader refuses it as
// it refuses an unusable value on the mount.
const profileWorkerUnusableRepos = "unusable: the operator could not use managed_repos from the gitops-state ConfigMap"

// profileWorkerRepoValue is one repository value with any userinfo dropped: a
// value naming a host (a URL, an scp remote) rebuilt as https://host/path,
// which every reader parses with its host, whatever the forge; a bare path as
// itself. false when it doesn't parse.
func profileWorkerRepoValue(v string) (string, bool) {
	ref, err := agentv1alpha1.ParseRepoRef(v)
	if err != nil {
		return "", false
	}
	if ref.Host != "" {
		return ref.URL(), true
	}
	return ref.String(), true
}

// buildProfileWorkerPodSpec is the worker pod for one (profile, tier), as a
// warm pool or a Job renders it. serviceAccount is the (profile, tier)'s,
// from the identity resolution. imageVolumes says whether the persona and
// tools mount as image volumes or are staged by init containers
// (profilepod.RenderPersonaAndTools). gitopsState is the live gitops-state
// ConfigMap's data (profileWorkerGitopsState), rendered as environment by
// profileWorkerGitopsStateEnv; nil renders none.
func buildProfileWorkerPodSpec(agent *agentv1alpha1.PlatformAgent, profile *agentv1alpha1.AgentProfile, tier, serviceAccount string, mode profileWorkerMode, imageVolumes bool, gitopsState map[string]string) corev1.PodSpec {
	rendered := profilepod.RenderPersonaAndTools(profile, imageVolumes)
	env := []corev1.EnvVar{
		{Name: "PROFILE", Value: profile.Name},
		{Name: "NATS_URL", Value: a2aNATSClientURL(agent)},
		a2aNATSCAFileEnvVar(),
		{Name: "A2A_POD_NAME", ValueFrom: &corev1.EnvVarSource{FieldRef: &corev1.ObjectFieldSelector{FieldPath: "metadata.name"}}},
		{Name: "POD_NAMESPACE", ValueFrom: &corev1.EnvVarSource{FieldRef: &corev1.ObjectFieldSelector{FieldPath: "metadata.namespace"}}},
		{Name: "A2A_PROFILE_EXECUTOR", Value: "true"},
		{Name: "A2A_PROFILE_WORKER", Value: "true"},
		{Name: "A2A_PROFILE_TIER", Value: tier},
		{Name: "A2A_WORKDIR", Value: profileWorkerScratchPath},
		{Name: "HOME", Value: profileWorkerHomePath},
		{Name: "A2A_PROFILE_CONFIG_ROOT", Value: profileWorkerConfigPath},
		// The fleet-audit scripts keep a run's working files (findings,
		// manifest, the run record) under FLEET_AUDIT_SCRATCH_DIR, whose
		// default /opt/data/scratch is on the read-only root here. The scratch
		// mount itself, not a directory under it: the worker empties the mount
		// after every task, which would remove a subdirectory too, and not
		// every script path creates the directory before using it.
		{Name: fleetAuditScratchDirEnv, Value: profileWorkerScratchPath},
		// The per-cluster kubeconfigs the fleet-audit collectors fetch, whose
		// default $HERMES_HOME/.kubeconfigs (/opt/data with HERMES_HOME
		// unset) is on the read-only root here. A directory on the scratch
		// mount, the one writable mount the worker empties after every task
		// (resetWorkspace in a2a/worker-adapter/profile.go removes the
		// mount's entries): the scripts recreate it, 0700, at each task, and
		// no kubeconfig outlives the task that fetched it.
		{Name: kubeconfigDirEnv, Value: profileWorkerKubeconfigDir},
		// Children of a profile task go through the gateway, which a later
		// change wires; until then the worker has no delegate tool.
		{Name: "A2A_DELEGATE_TOOL", Value: "off"},
		// The install's inference gateway, by its full name: the worker runs
		// in the profile namespace, where the session worker's short default
		// doesn't resolve. Set whether or not the worker sends its tier's
		// key: worker-adapter's default base URL applies only while
		// ANTHROPIC_API_KEY is unset too (harnessEnv), and the key is added
		// by the reconcile step, once the gateway serves it
		// (withInferenceKeyEnv), as a Secret reference. Never set a literal
		// ANTHROPIC_API_KEY here: the AI workload audit flags a literal model
		// key in a pod spec (check 3.5, model-credential-plaintext-env), also
		// a placeholder. worker-adapter adds the placeholder to the harness
		// env while the pod sets none.
		{Name: "ANTHROPIC_BASE_URL", Value: fmt.Sprintf("http://%s.%s.svc.cluster.local", inferenceGatewayServiceName, agent.Namespace)},
		{Name: "CREDENTIAL_PROXY_URL", Value: credentialProxyURL(agent)},
		{Name: "CREDENTIAL_PROXY_TOKEN_FILE", Value: profileWorkerBrokerTokenPath + "/" + profileWorkerBrokerTokenFile},
		{Name: "CREDENTIAL_PROXY_TASK_TOKEN_FILE", Value: profileWorkerTaskTokenPath + "/token"},
	}
	env = append(env, profileWorkerGitopsStateEnv(gitopsState)...)
	// The exec tier, while it renders, as for the sandbox: read at start, so a
	// change between 0 and a positive count rolls the warm pools.
	if credentialProxyExecTierEnabled(agent) {
		env = append(env, corev1.EnvVar{Name: credentialProxyExecURLEnv, Value: credentialProxyExecTierURL(agent)})
	}
	if universe := effectiveUniverseDomain(agent); isCustomUniverseDomain(universe) {
		env = append(env, corev1.EnvVar{Name: agentv1alpha1.GoogleCloudUniverseDomainEnv, Value: universe})
	}
	if m := profile.Spec.Harness.Model; m != "" {
		env = append(env, corev1.EnvVar{Name: "A2A_MODEL", Value: m})
	}
	if n := profile.Spec.Harness.MaxTurns; n > 0 {
		env = append(env, corev1.EnvVar{Name: "A2A_MAX_TURNS", Value: strconv.Itoa(int(n))})
	}
	// Only when set: a profile without a type renders as before the field
	// existed, so an operator upgrade rolls no warm pool. The worker reads
	// unset as Claude Code. Beside it, A2A_HARNESS_UNISOLATED rendered empty:
	// it is the worker adapter's waiver for running a harness without its
	// isolation, and pod env overrides the image's ENV, so a worker image
	// can't set it for a type the profile names. It goes when that isolation
	// lands (#6710).
	if h := profile.Spec.Harness.Type; h != "" {
		env = append(env,
			corev1.EnvVar{Name: "A2A_HARNESS", Value: h},
			corev1.EnvVar{Name: "A2A_HARNESS_UNISOLATED", Value: ""},
		)
	}
	if rendered.PathPrefix != "" {
		env = append(env, corev1.EnvVar{Name: "PATH", Value: rendered.PathPrefix + ":" + profileWorkerImagePath})
	}
	restart := corev1.RestartPolicyAlways
	if mode == profileWorkerOneShot {
		env = append(env, corev1.EnvVar{Name: "PROFILE_WORKER_ONE_SHOT", Value: "1"})
		restart = corev1.RestartPolicyNever
	}

	mounts := []corev1.VolumeMount{
		{Name: profileWorkerScratchVolume, MountPath: profileWorkerScratchPath},
		{Name: profileWorkerHomeVolume, MountPath: profileWorkerHomePath},
		{Name: profileWorkerTmpVolume, MountPath: profileWorkerTmpPath},
		{Name: profileWorkerConfigVolume, MountPath: profileWorkerConfigPath},
		{Name: profileWorkerTaskTokenVolume, MountPath: profileWorkerTaskTokenPath},
		a2aBusTokenVolumeMount(),
		{Name: profileWorkerBrokerTokenVolume, MountPath: profileWorkerBrokerTokenPath, ReadOnly: true},
		a2aNATSCABundleMount(),
	}
	mounts = append(mounts, rendered.Mounts...)
	volumes := []corev1.Volume{
		{Name: profileWorkerScratchVolume, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{
			SizeLimit: ptr.To(resource.MustParse(profileWorkerScratchSizeLimit)),
		}}},
		{Name: profileWorkerHomeVolume, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{
			SizeLimit: ptr.To(resource.MustParse(profileWorkerHomeTmpSizeLimit)),
		}}},
		{Name: profileWorkerTmpVolume, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{
			SizeLimit: ptr.To(resource.MustParse(profileWorkerHomeTmpSizeLimit)),
		}}},
		{Name: profileWorkerConfigVolume, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{
			SizeLimit: ptr.To(resource.MustParse("256Mi")),
		}}},
		{Name: profileWorkerTaskTokenVolume, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{
			Medium: corev1.StorageMediumMemory, SizeLimit: ptr.To(resource.MustParse("1Mi")),
		}}},
		a2aBusTokenVolumeSource(),
		{Name: profileWorkerBrokerTokenVolume, VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{
			Sources: []corev1.VolumeProjection{{ServiceAccountToken: &corev1.ServiceAccountTokenProjection{
				Audience:          credentialProxyProfileAudience,
				ExpirationSeconds: ptr.To(int64(profileWorkerBrokerTokenExpiry)),
				Path:              profileWorkerBrokerTokenFile,
			}}},
		}}},
		a2aNATSCABundleVolume(agent),
	}
	volumes = append(volumes, rendered.Volumes...)
	initContainers := rendered.InitContainers
	if profile.Spec.Harness.Type == coreAgentHarnessType {
		// The persona is rendered and sealed before the worker starts, by a
		// user the harness doesn't run as, and the worker reads it through a
		// read-only mount, which is what keeps the harness from changing it.
		// A read-only mount is also outside the per-task reset below.
		volumes = append(volumes, corev1.Volume{Name: profileWorkerAgentPersonaVolume, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{
			SizeLimit: ptr.To(resource.MustParse(profileWorkerAgentPersonaSizeLimit)),
		}}})
		mounts = append(mounts, corev1.VolumeMount{
			Name: profileWorkerAgentPersonaVolume, MountPath: coreAgentPersonaPath, SubPath: coreAgentPersonaSubPath, ReadOnly: true,
		})
		env = append(env, corev1.EnvVar{Name: coreAgentPersonaRequiredEnv, Value: "true"})
		initContainers = append(append([]corev1.Container(nil), initContainers...), coreAgentPersonaRenderContainer(agent, profile, rendered))
	}
	// Every writable mount is emptied by the worker after each task, so one
	// task's files never reach the next on a warm pod. The list is derived
	// from the mounts, so a writable mount added later is on it too.
	env = append(env, corev1.EnvVar{Name: profileWorkerResetPathsEnv, Value: strings.Join(profileWorkerResetPaths(mounts, volumes), ":")})

	res := profile.Spec.Resources
	ephemeral := profileWorkerEphemeralStorage(volumes)
	return corev1.PodSpec{
		ServiceAccountName:           serviceAccount,
		AutomountServiceAccountToken: ptr.To(false),
		RestartPolicy:                restart,
		// ndots:3, see brokerCallerPodDNSConfig: the Job template and the
		// warm pool both use this pod spec.
		DNSConfig:        brokerCallerPodDNSConfig(),
		RuntimeClassName: shellSandboxRuntimeClassName(agent),
		SecurityContext: &corev1.PodSecurityContext{
			RunAsNonRoot:   ptr.To(true),
			RunAsUser:      ptr.To(int64(profileWorkerUID)),
			FSGroup:        ptr.To(int64(profileWorkerUID)),
			SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
		},
		Volumes:        volumes,
		InitContainers: initContainers,
		Containers: []corev1.Container{{
			Name:         profileWorkerContainer,
			Image:        profile.Spec.Harness.Image,
			Env:          withToolWithheldList(env),
			VolumeMounts: mounts,
			Ports:        []corev1.ContainerPort{{Name: "status", ContainerPort: profileWorkerStatusPort}},
			// Ready only once the worker is listening on its dispatch
			// subject, so the dispatcher never offers into a pod that would
			// drop the offer.
			ReadinessProbe: &corev1.Probe{
				ProbeHandler:  corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{Path: "/readyz", Port: intstr.FromInt32(profileWorkerStatusPort)}},
				PeriodSeconds: 2,
			},
			LivenessProbe: &corev1.Probe{
				ProbeHandler:  corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{Path: "/healthz", Port: intstr.FromInt32(profileWorkerStatusPort)}},
				PeriodSeconds: 20, FailureThreshold: 3,
			},
			Resources: corev1.ResourceRequirements{
				Requests: corev1.ResourceList{corev1.ResourceCPU: res.Requests.CPU, corev1.ResourceMemory: res.Requests.Memory, corev1.ResourceEphemeralStorage: ephemeral},
				Limits:   corev1.ResourceList{corev1.ResourceCPU: res.Limits.CPU, corev1.ResourceMemory: res.Limits.Memory, corev1.ResourceEphemeralStorage: ephemeral},
			},
			SecurityContext: &corev1.SecurityContext{
				AllowPrivilegeEscalation: ptr.To(false),
				Capabilities:             &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}},
				SeccompProfile:           &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
				ReadOnlyRootFilesystem:   ptr.To(true),
			},
		}},
	}
}

// profileWorkerEphemeralStorage is the worker's ephemeral-storage request and
// limit: the sizeLimits of every disk-backed emptyDir in the pod, which the
// pod's usage is charged against while it runs (the staged persona and tools
// included), plus emptyDirLogsAllowance, as emptydir_limits.go has it for
// every writing container. Without it Autopilot defaults the container to
// 1Gi, well under the volumes it mounts.
func profileWorkerEphemeralStorage(volumes []corev1.Volume) resource.Quantity {
	total := resource.MustParse(emptyDirLogsAllowance)
	for _, v := range volumes {
		if v.EmptyDir != nil && v.EmptyDir.Medium != corev1.StorageMediumMemory && v.EmptyDir.SizeLimit != nil {
			total.Add(*v.EmptyDir.SizeLimit)
		}
	}
	return total
}

// profileWorkerResetPaths is every mount of the worker that is writable and
// backed by an emptyDir: what a task can leave behind for the next. A mount
// marked read-only, or of any other kind of volume, holds nothing a task
// wrote.
func profileWorkerResetPaths(mounts []corev1.VolumeMount, volumes []corev1.Volume) []string {
	emptyDirs := map[string]bool{}
	for _, v := range volumes {
		if v.EmptyDir != nil {
			emptyDirs[v.Name] = true
		}
	}
	var paths []string
	for _, m := range mounts {
		if !m.ReadOnly && emptyDirs[m.Name] {
			paths = append(paths, m.MountPath)
		}
	}
	return paths
}

// profileWorkerToolsProblem says why a profile's worker pod, a pool's or a
// Job's, would never schedule, or "": past profileWorkerAutopilotToolLimit
// tools with image volumes off, its ephemeral request passes Autopilot's 10Gi.
func profileWorkerToolsProblem(p *agentv1alpha1.AgentProfile, imageVolumes bool) string {
	if n := len(p.Spec.Tools); !imageVolumes && n > profileWorkerAutopilotToolLimit {
		return fmt.Sprintf("AgentProfile %s has %d tools; without image volumes a worker fits Autopilot's 10Gi of ephemeral storage with at most %d",
			p.Name, n, profileWorkerAutopilotToolLimit)
	}
	return ""
}

// profilePoolName is the warm pool Deployment for one (profile, tier).
func profilePoolName(profile, tier string) string {
	return "agentprofile-" + profile + "-" + tier
}

// buildProfilePool is one (profile, interactive tier)'s warm pool:
// resolveProfileWarmReplicas pods of the worker, in the profile namespace. It has no owner reference,
// since an owner can't be in another namespace, so the operator removes it by
// its labels (deleteProfilePools).
func buildProfilePool(agent *agentv1alpha1.PlatformAgent, profile *agentv1alpha1.AgentProfile, tier, serviceAccount string, imageVolumes bool, gitopsState map[string]string) *appsv1.Deployment {
	labels := profileWorkerLabels(agent, profile.Name, tier)
	return &appsv1.Deployment{
		TypeMeta: metav1.TypeMeta{APIVersion: "apps/v1", Kind: "Deployment"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      profilePoolName(profile.Name, tier),
			Namespace: profileNamespaceName(agent),
			Labels:    labels,
		},
		Spec: appsv1.DeploymentSpec{
			Replicas: ptr.To(int32(resolveProfileWarmReplicas(agent, profile))), // #nosec G115 -- held to 0-100 (the CRD bounds warmReplicas; the default is held to MaxProfileWarmReplicas)
			Selector: &metav1.LabelSelector{MatchLabels: map[string]string{
				a2aComponentLabel:     agentProfileWorkerComponent,
				agentProfileNameLabel: profile.Name,
				agentProfileTierLabel: tier,
			}},
			// One surge pod per pool, which the profile quota budgets for
			// (profileQuotaHard), and no pod taken down before its
			// replacement is Ready, so a rollout never leaves the pool empty.
			Strategy: appsv1.DeploymentStrategy{
				Type: appsv1.RollingUpdateDeploymentStrategyType,
				RollingUpdate: &appsv1.RollingUpdateDeployment{
					MaxSurge:       ptr.To(intstr.FromInt32(1)),
					MaxUnavailable: ptr.To(intstr.FromInt32(0)),
				},
			},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: labels},
				Spec:       buildProfileWorkerPodSpec(agent, profile, tier, serviceAccount, profileWorkerPool, imageVolumes, gitopsState),
			},
		},
	}
}

// interactiveTier reports whether a profile's tier runs on a warm pool: one
// whose mode is interactive (read, or a Tier resource of that mode, #3659).
// An unattended-mode tier runs as a Job per task (PR 6).
func interactiveTier(p *agentv1alpha1.AgentProfile, tier string) bool {
	return tierModeOf(p, tier) == tierModeInteractive
}

// profileCABundleComponent labels the NATS CA bundle's copy in the profile
// namespace.
const profileCABundleComponent = "profile-nats-ca-bundle"

// buildProfileCABundle is the agent namespace's NATS CA bundle, copied into
// the profile namespace: a pod mounts a ConfigMap from its own namespace
// only.
func buildProfileCABundle(agent *agentv1alpha1.PlatformAgent, data map[string]string) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aNATSCABundleName(agent),
			Namespace: profileNamespaceName(agent),
			Labels:    a2aLabels(agent, profileCABundleComponent),
		},
		Data: data,
	}
}

// reconcileProfilePools renders a warm pool for every admitted profile's
// interactive tiers, with the CA bundle they mount, and removes this agent's
// pools that no longer have a profile or tier. Only with the dispatcher, which
// is the pools' only source of work. keepBundle says dispatcher Jobs may still
// mount the bundle (Job mode signalled, even if revoked, since a revoke leaves
// running Jobs to finish; or a gate-off sweep that didn't finish): it is then
// kept even with no pool. bundleCopied says the caller copied the bundle this
// pass (before publishing Job templates), so it isn't copied again.
func (r *PlatformAgentReconciler) reconcileProfilePools(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, resolved map[string]agentProfileResolution, bundleCopied, keepBundle bool, gitopsState map[string]string) error {
	imageVolumes := r.imageVolumeSupported(agent)
	callers := inferenceKeyCallersFrom(ctx)
	var pools []*appsv1.Deployment
	var errs []error
	want := map[string]bool{}
	for i := range profiles {
		res := resolved[profiles[i].Name]
		if res.refused != nil {
			continue
		}
		for _, id := range res.identities {
			if !interactiveTier(&profiles[i], id.tier) {
				continue
			}
			pool := buildProfilePool(agent, &profiles[i], id.tier, id.serviceAccount, imageVolumes, gitopsState)
			// The tier's inference gateway key, once the gateway serves it
			// (inference_key_callers.go), from its Secret in the profile
			// namespace, where the pool runs.
			withInferenceKeyEnv(&pool.Spec.Template.Spec, profileWorkerContainer, callers, tierInferenceKeyClassName(id.tier), workerInferenceKeyEnv)
			want[pool.Name] = true
			// Past the tool limit with image volumes off, the worker's
			// ephemeral request passes Autopilot's 10Gi and its pods would
			// never schedule. The pool isn't applied, and the error names the
			// profile, like a pool the API server refuses (which stays
			// wanted too, so an earlier pool isn't swept).
			if problem := profileWorkerToolsProblem(&profiles[i], imageVolumes); problem != "" {
				errs = append(errs, fmt.Errorf("the warm pool %s: %s", pool.Name, problem))
				continue
			}
			pools = append(pools, pool)
		}
	}
	if len(want) == 0 {
		if keepBundle {
			return r.deleteProfilePoolsExcept(ctx, agent, nil)
		}
		// Nothing left to mount the bundle copy either.
		return goerrors.Join(r.deleteProfilePoolsExcept(ctx, agent, nil), r.deleteProfileCABundle(ctx, agent))
	}
	// The CA bundle the pools mount, copied before the pools that need it.
	// A copy that fails skips the pool applies (they would mount nothing)
	// but not the sweep, which needs nothing from it.
	var copyErr error
	if !bundleCopied {
		copyErr = r.copyProfileCABundle(ctx, agent)
	}
	if copyErr != nil {
		errs = append(errs, copyErr)
	} else {
		// One pool the API server refuses (a profile whose requests exceed
		// its limits, a webhook) doesn't hold up the others or the sweep: a
		// pool it failed to apply is still wanted, so the sweep leaves it.
		for _, pool := range pools {
			if err := r.applyManaged(ctx, agent, pool); err != nil {
				errs = append(errs, fmt.Errorf("the warm pool %s: %w", pool.Name, err))
			}
		}
	}
	errs = append(errs, r.deleteProfilePoolsExcept(ctx, agent, want))
	return goerrors.Join(errs...)
}

// deleteProfilePoolsExcept deletes this agent's warm pools in the profile
// namespace whose names aren't in keep. A pool without this agent's labels is
// someone else's and stays. Read uncached: the profile namespace's
// Deployments aren't in the manager's cache.
// copyProfileCABundle copies the agent's NATS CA bundle into the profile
// namespace, where the pools' pods can mount it.
func (r *PlatformAgentReconciler) copyProfileCABundle(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	src := &corev1.ConfigMap{}
	if err := r.a2aReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aNATSCABundleName(agent)}, src); err != nil {
		return fmt.Errorf("reading the NATS CA bundle to copy into the profile namespace: %w", err)
	}
	if err := r.applyManaged(ctx, agent, buildProfileCABundle(agent, src.Data)); err != nil {
		return fmt.Errorf("the profile namespace's NATS CA bundle: %w", err)
	}
	return nil
}

func (r *PlatformAgentReconciler) deleteProfilePoolsExcept(ctx context.Context, agent *agentv1alpha1.PlatformAgent, keep map[string]bool) error {
	pools := &appsv1.DeploymentList{}
	if err := r.a2aReader().List(ctx, pools, client.InNamespace(profileNamespaceName(agent)),
		client.MatchingLabels{a2aComponentLabel: agentProfileWorkerComponent}); err != nil {
		return fmt.Errorf("listing the warm pools: %w", err)
	}
	// Every unwanted pool is tried: one delete that's refused doesn't keep
	// the ones after it running.
	var errs []error
	for i := range pools.Items {
		pool := &pools.Items[i]
		if keep[pool.Name] || !agentLabelsMarkComponent(pool, agent, agentProfileWorkerComponent) {
			continue
		}
		if err := client.IgnoreNotFound(r.Delete(ctx, pool, client.PropagationPolicy(metav1.DeletePropagationBackground))); err != nil {
			errs = append(errs, fmt.Errorf("deleting the warm pool %s: %w", pool.Name, err))
		}
	}
	return goerrors.Join(errs...)
}

// deleteProfilePools removes every warm pool of this agent's, and the CA
// bundle's copy, from the profile namespace: the gate turned off, and
// PlatformAgent deletion (through deleteDispatcherPodsRBAC).
func (r *PlatformAgentReconciler) deleteProfilePools(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	return goerrors.Join(r.deleteProfilePoolsExcept(ctx, agent, nil), r.deleteProfileCABundle(ctx, agent))
}

// deleteProfileCABundle removes the CA bundle's copy from the profile
// namespace, if this agent made it.
func (r *PlatformAgentReconciler) deleteProfileCABundle(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	bundle := &corev1.ConfigMap{}
	key := types.NamespacedName{Namespace: profileNamespaceName(agent), Name: a2aNATSCABundleName(agent)}
	if err := r.a2aReader().Get(ctx, key, bundle); err != nil {
		return client.IgnoreNotFound(err)
	}
	if !agentLabelsMarkComponent(bundle, agent, profileCABundleComponent) {
		return nil
	}
	return client.IgnoreNotFound(r.Delete(ctx, bundle))
}

// The core-agent persona render (#6713): an init container renders the
// profile's persona with the worker image's own `worker-adapter
// render-persona`, as coreAgentPersonaRenderUID, into the subdirectory of an
// emptyDir that the worker mounts read-only at coreAgentPersonaPath, where
// the harness reads it (its --persona-dir), and the worker is told the
// persona is required, so a pod whose render didn't land runs no turn.
const (
	coreAgentHarnessType               = "core-agent"
	profileWorkerAgentPersonaVolume    = "agent-persona"
	profileWorkerAgentPersonaSizeLimit = "64Mi"
	coreAgentPersonaPath               = "/var/lib/agent-persona"
	coreAgentPersonaSubPath            = "persona"
	coreAgentPersonaRenderPath         = "/var/lib/agent-persona-render"
	coreAgentPersonaRequiredEnv        = "A2A_CORE_AGENT_PERSONA_REQUIRED"
	coreAgentPersonaRenderName         = "persona-render"
	// coreAgentPersonaRenderUID is not profileWorkerUID: the files it writes
	// aren't the worker's.
	coreAgentPersonaRenderUID = 1001
)

// coreAgentPersonaRenderContainer renders and seals the persona. It gets only
// the broker's address, so the render accepts the MCP servers the persona
// grants (it refuses one with no relay); the files it writes carry no MCP
// configuration, and no credential, token or bus configuration reaches it.
func coreAgentPersonaRenderContainer(agent *agentv1alpha1.PlatformAgent, profile *agentv1alpha1.AgentProfile, rendered profilepod.Rendered) corev1.Container {
	// The worker's own persona mount, so the render reads the persona the
	// way the worker does (with the payload subPath under image volumes).
	persona, ok := rendered.PersonaMount()
	if !ok {
		// Every profile has a persona image; this is the same mount anyway.
		persona = corev1.VolumeMount{Name: "persona", MountPath: profilepod.PersonaMountPath}
	}
	persona.ReadOnly = true
	return corev1.Container{
		Name:  coreAgentPersonaRenderName,
		Image: profile.Spec.Harness.Image,
		Command: []string{
			"/usr/local/bin/worker-adapter", "render-persona", "--harness", coreAgentHarnessType,
			"--in", profilepod.PersonaMountPath, "--out", coreAgentPersonaRenderPath + "/" + coreAgentPersonaSubPath,
		},
		Env: []corev1.EnvVar{{Name: "CREDENTIAL_PROXY_URL", Value: credentialProxyURL(agent)}},
		VolumeMounts: []corev1.VolumeMount{
			persona,
			{Name: profileWorkerAgentPersonaVolume, MountPath: coreAgentPersonaRenderPath},
		},
		Resources: profilepod.HelperResources(),
		SecurityContext: &corev1.SecurityContext{
			RunAsUser:                ptr.To(int64(coreAgentPersonaRenderUID)),
			RunAsNonRoot:             ptr.To(true),
			AllowPrivilegeEscalation: ptr.To(false),
			ReadOnlyRootFilesystem:   ptr.To(true),
			Capabilities:             &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}},
		},
	}
}

// envToolWithheld is the worker adapter's lib.EnvToolWithheld: the worker
// withholds each variable it names from the processes a turn's tools start.
const envToolWithheld = "A2A_TOOL_WITHHELD_ENV"

// withToolWithheldList is env with envToolWithheld naming every entry sourced
// from a Secret (secretKeyRef); env as it was when there is none. A worker
// container takes no envFrom Secret: its keys aren't known here.
func withToolWithheldList(env []corev1.EnvVar) []corev1.EnvVar {
	var names []string
	for _, e := range env {
		if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil {
			names = append(names, e.Name)
		}
	}
	if len(names) == 0 {
		return env
	}
	return append(env, corev1.EnvVar{Name: envToolWithheld, Value: strings.Join(names, ",")})
}
