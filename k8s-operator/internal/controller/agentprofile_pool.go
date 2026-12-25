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
	"net/url"
	"regexp"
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
	// profileWorkerMCPServersOffEnv is lib.EnvProfileMCPServersOff: the
	// broker MCP servers that are off for the profile, comma-separated.
	profileWorkerMCPServersOffEnv = "A2A_PROFILE_MCP_SERVERS_OFF"
	// profileWorkerDelegateToolEnv and profileWorkerDelegateToolOff are
	// lib.EnvDelegateTool turned off, on the worker of a profile that
	// doesn't delegate; profileWorkerDelegatesEnv is lib.EnvProfileDelegates,
	// in its place on the worker of one that does (spec.delegates).
	profileWorkerDelegateToolEnv = "A2A_DELEGATE_TOOL"
	profileWorkerDelegateToolOff = "off"
	profileWorkerDelegatesEnv    = "A2A_PROFILE_DELEGATES"
	// profileWorkerScriptsOnlyEnv and profileWorkerScriptsOnlyOn are
	// lib.EnvProfileScriptsOnly and its one "on" value in a2a (the modules
	// share no constant; a2a/worker-adapter's
	// TestTheOperatorRendersTheWorkersScriptsOnlyEntry holds the two
	// spellings together). Rendered on every worker pod, "true" for a
	// scriptsOnly profile and empty for every other, as the worker's gate on a
	// script run's delegate socket.
	profileWorkerScriptsOnlyEnv = "A2A_PROFILE_SCRIPTS_ONLY"
	profileWorkerScriptsOnlyOn  = "true"
	// profileWorkerRestartAfterTaskEnv and profileWorkerRestartAfterTaskOn
	// are the worker adapter's EnvProfileRestartAfterTask turned on: a
	// worker that reads the entry ends after each task that reached its
	// start, and the kubelet starts its container again. Only on the warm
	// pool of a profile with the mark (spec.targetShape: namespace).
	profileWorkerRestartAfterTaskEnv = "A2A_PROFILE_RESTART_AFTER_TASK"
	profileWorkerRestartAfterTaskOn  = "true"
	// profileWorkerUID is the worker image's user (a2a-worker, the node user
	// a2a/Dockerfile.worker creates), and its FSGroup.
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
	// profileWorkerRouteProviderEnv and profileWorkerRouteModelEnv state the
	// provider and the model behind the install's default model route to a
	// profile worker (a2a/cmd/worker-adapter, routeProviderEnv and
	// routeModelEnv); see profileWorkerRouteEnv.
	profileWorkerRouteProviderEnv = "A2A_ROUTE_PROVIDER"
	profileWorkerRouteModelEnv    = "A2A_ROUTE_MODEL"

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
	// bin directories go behind.
	// /opt/credential-proxy/bin comes first (gcloud shim), followed by
	// /usr/local/bin/kubectl (a2a/Dockerfile.worker), which routes through
	// <agent>-kube-proxy when KUBE_PROXY_URL is set (withProfileWorkerKubeProxy)
	// and delegates to credential-proxy-exec kubectl where it is unset.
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

// The gitops state a profile worker reads (gke-labs/kube-agents#7632): the
// fleet-audit scripts' --store-only steps resolve the report store key from
// the agent's gitops-state ConfigMap (audit_report.shadow_store_repo, through
// gitops_workspace.get_managed_repos, get_gitops_repo and github_host), and
// the broker checks the write against the same keys from its own mount
// (credential_proxy.report_write_permitted). That ConfigMap is in the agent's
// namespace and the worker's task credential is refused the kubectl read, so
// the operator keeps one copy of it in the profile namespace, which every
// worker pod mounts read-only at gitopsStateDir: the path the scripts' reader
// already takes as the state's only source. One copy rather than a value in
// each pod spec, so a pod spec's size doesn't grow with the repository list
// and an edit of the list reaches running pods through the kubelet's
// ConfigMap sync without rolling a pool.
//
// The copy holds only the keys the scripts read, each cleaned as
// profileWorkerGitopsStateData says: managed_repos is the list the store key
// is resolved from, gitops_repo chooses among several, github_host decides
// which GitHub entries count and how they are named, and context_repos is
// where fleet-audit's start looks for declared intent (a key left out would
// read as an empty list, silently, where a platform pod reads the source's).
// Anything else the source holds stays out.
var profileGitopsStateKeys = []string{gitopsStateManagedReposKey, gitopsStateContextReposKey, gitopsStateGitOpsRepoKey, gitopsStateGitHubHostKey}

const (
	// profileGitopsStateComponent labels the copy, for renderedByAgent.
	profileGitopsStateComponent = "profile-gitops-state"
	// profileWorkerGitopsStateVolume mounts the copy in the worker container.
	profileWorkerGitopsStateVolume = "gitops-state"
)

// profileGitopsStateName is the copy's name in the profile namespace: the
// source's own name.
func profileGitopsStateName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + gitopsStateConfigMapSuffix
}

// profileWorkerGitopsStateData is the copy's data for src, the agent's live
// gitops-state ConfigMap's data: the keys in profileGitopsStateKeys that src
// holds, each cleaned so that userinfo an administrator pasted into the
// source (a token in a clone URL) never reaches the profile namespace, where
// more readers see it than the ConfigMap in the agent's, and otherwise kept
// as written, so the reader on a worker resolves what it does on a platform
// pod. A key src doesn't hold is left out, as a missing file under the mount
// reads as the key not being set. A list that doesn't parse could carry
// anything, so it isn't copied: profileWorkerUnusableRepos stands in for it,
// which the reader refuses ("holds a value this image cannot use") as it
// refuses the source's value, rather than reading no forge. A github_host
// that isn't a hostname, which the reader ignores, is left out.
func profileWorkerGitopsStateData(src map[string]string) map[string]string {
	out := map[string]string{}
	// project_repos is never copied, and neither is an entry of the other
	// lists that names a project repository (one an administrator moved to
	// the project role: seeding only adds, so the old entry stays). A
	// project_repos that doesn't parse could name any of them, so both lists
	// are unusable then.
	hidden, projectReadable := profileWorkerProjectURLs(src[gitopsStateProjectReposKey])
	for _, key := range profileGitopsStateKeys {
		v, ok := src[key]
		if !ok {
			continue
		}
		switch key {
		case gitopsStateManagedReposKey, gitopsStateContextReposKey:
			clean, ok := profileWorkerRepoList(v, hidden)
			if !ok || !projectReadable {
				clean = profileWorkerUnusableRepos
			}
			out[key] = clean
		case gitopsStateGitOpsRepoKey:
			// The source keeps an old value while the declaration doesn't
			// resolve, and an administrator can edit it, so it may name a
			// repository since moved to the project role. Left out then, and
			// whenever project_repos can't be read.
			clean, ok := profileWorkerGitOpsRepo(v)
			if ok && projectReadable && !hidden[profileWorkerRepoKey(profileWorkerGitOpsRepoURL(clean))] {
				out[key] = clean
			}
		case gitopsStateGitHubHostKey:
			// Tested as the reader tests it, lowercased; copied as written,
			// since the reader lowercases it itself.
			if h := strings.ToLower(strings.TrimSpace(v)); h == "" || profileWorkerGitHubHostRE.MatchString(h) {
				out[key] = v
			}
		}
	}
	return out
}

// copyProfileGitopsState writes the copy from the live source, the object
// rather than the spec seed, because the reconcile merges repositories
// registered since (reconcileGitopsStateConfigMap) and the broker checks a
// report write against the live list. With no source yet the copy is written
// empty, which the reader takes as no repository registered, as a platform
// pod does with no source. The operator already reads ConfigMaps and writes
// them in the profile namespace, so this needs no new RBAC.
func (r *PlatformAgentReconciler) copyProfileGitopsState(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	src := &corev1.ConfigMap{}
	err := r.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: agent.Name + gitopsStateConfigMapSuffix}, src)
	if err != nil && !apierrors.IsNotFound(err) {
		return fmt.Errorf("reading the gitops state to copy into the profile namespace: %w", err)
	}
	if err := r.applyManaged(ctx, agent, buildProfileGitopsState(agent, profileWorkerGitopsStateData(src.Data))); err != nil {
		return fmt.Errorf("the profile namespace's gitops state: %w", err)
	}
	return nil
}

func buildProfileGitopsState(agent *agentv1alpha1.PlatformAgent, data map[string]string) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      profileGitopsStateName(agent),
			Namespace: profileNamespaceName(agent),
			Labels:    a2aLabels(agent, profileGitopsStateComponent),
		},
		Data: data,
	}
}

// deleteProfileGitopsState removes the copy, if this agent made it.
func (r *PlatformAgentReconciler) deleteProfileGitopsState(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	return r.deleteProfileObject(ctx, agent, &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: profileGitopsStateName(agent), Namespace: profileNamespaceName(agent)}}, r.a2aReader(), profileGitopsStateComponent)
}

// profileWorkerRepoList is a repository list (managed_repos, context_repos)
// as the copy holds it: each object entry keeps its type, url and ref, the
// fields the scripts' reader takes from an entry, with any userinfo cut out
// of the url and the rest of it kept as written, so the reader on a worker
// names and skips the entries it does on a platform pod. An entry that isn't
// an object is left out, as the reader skips it on the source too. One whose
// url can't be cleaned with certainty (profileWorkerStripUserinfo) makes the
// list unusable. An
// entry the reader can't use (no type, a url it doesn't parse) is kept, so
// the reader refuses or skips it as it does on the source. false when the
// value doesn't parse as a list, or when it has entries and none survives:
// the caller then copies profileWorkerUnusableRepos, which the reader
// refuses as it refuses the source's value, rather than an empty list it
// would read as none.
func profileWorkerRepoList(raw string, hidden map[string]bool) (string, bool) {
	text := strings.TrimSpace(raw)
	if text == "" {
		return "", true
	}
	// A list starts with "[", as parseManagedRepoEntriesAt requires: JSON's
	// null would otherwise unmarshal to no entries and copy as an empty list,
	// which the reader takes as none where it refuses the source's value.
	if !strings.HasPrefix(text, "[") {
		return "", false
	}
	var items []json.RawMessage
	if err := json.Unmarshal([]byte(text), &items); err != nil {
		return "", false
	}
	out := make([]map[string]string, 0, len(items))
	dropped := 0
	for _, item := range items {
		var obj map[string]json.RawMessage
		if err := json.Unmarshal(item, &obj); err != nil || obj == nil {
			// Not an object: the reader skips it on the source too.
			continue
		}
		e, ok := profileWorkerRepoEntry(item)
		if !ok {
			// A url that can't be cleaned with certainty: the list is
			// unusable rather than copied with it, or shorter.
			return "", false
		}
		if hidden[profileWorkerRepoKey(e["url"])] {
			dropped++
			continue
		}
		out = append(out, e)
	}
	if len(items) > 0 && len(out)+dropped == 0 {
		return "", false
	}
	b, err := json.Marshal(out)
	if err != nil {
		return "", false
	}
	return string(b), true
}

// profileWorkerProjectURLs reads project_repos as the worker copy's filter:
// the comparison key of each entry's url, and false when the list exists but
// can't be read.
func profileWorkerProjectURLs(raw string) (map[string]bool, bool) {
	clean, ok := profileWorkerRepoList(raw, nil)
	if !ok {
		return nil, false
	}
	hidden := map[string]bool{}
	if clean == "" {
		return hidden, true
	}
	var entries []map[string]string
	if err := json.Unmarshal([]byte(clean), &entries); err != nil {
		return nil, false
	}
	for _, e := range entries {
		if k := profileWorkerRepoKey(e["url"]); k != "" {
			hidden[k] = true
		}
	}
	return hidden, true
}

// profileWorkerRepoKey reduces a repository's url to host/path, lowercased,
// so the spellings a reader resolves to one repository compare equal: any
// scheme, userinfo, an scp remote's ":", a www. prefix, runs of "/", a
// trailing "/" or ".git", and a bare owner/name, which names github.com.
func profileWorkerRepoKey(url string) string {
	k := strings.ToLower(strings.TrimSpace(url))
	scheme := false
	if i := strings.Index(k, "://"); i >= 0 {
		k, scheme = k[i+3:], true
	}
	if at, slash := strings.Index(k, "@"), strings.Index(k, "/"); at >= 0 && (slash < 0 || at < slash) {
		k = k[at+1:]
	}
	if colon, slash := strings.Index(k, ":"), strings.Index(k, "/"); colon >= 0 && (slash < 0 || colon < slash) {
		// With a scheme, host:digits is a port, and it is dropped: one
		// repository on another port is the same repository to hide, and
		// over-matching only hides more. Without one it is an scp remote
		// (host:owner/name), whatever the owner starts with: GitHub, GitLab
		// and Bitbucket all allow an owner that starts with a digit.
		end := len(k)
		if slash >= 0 {
			end = slash
		}
		if port := k[colon+1 : end]; scheme && port != "" && strings.Trim(port, "0123456789") == "" {
			k = k[:colon] + k[end:]
		} else {
			k = k[:colon] + "/" + k[colon+1:]
		}
	}
	parts := strings.FieldsFunc(k, func(r rune) bool { return r == '/' })
	if len(parts) == 0 {
		return ""
	}
	parts[len(parts)-1] = strings.TrimSuffix(parts[len(parts)-1], ".git")
	if len(parts) == 2 && !strings.Contains(parts[0], ".") {
		parts = append([]string{"github.com"}, parts...)
	}
	// Over-matching only hides more from a worker, so github.com's other
	// names count as github.com.
	parts[0] = strings.TrimPrefix(parts[0], "www.")
	if parts[0] == "ssh.github.com" {
		parts[0] = "github.com"
	}
	return strings.Join(parts, "/")
}

// profileWorkerRepoEntry is one {type, url, ref} entry with its url's
// userinfo cut out; false when the entry isn't an object or its url can't be
// cleaned (profileWorkerStripUserinfo).
func profileWorkerRepoEntry(raw json.RawMessage) (map[string]string, bool) {
	var obj map[string]json.RawMessage
	if err := json.Unmarshal(raw, &obj); err != nil || obj == nil {
		return nil, false
	}
	e := map[string]string{}
	for _, k := range []string{"type", "url", "ref"} {
		var v string
		if r, ok := obj[k]; ok && json.Unmarshal(r, &v) == nil {
			e[k] = v
		}
	}
	if _, ok := obj["ref"]; ok {
		if _, isString := e["ref"]; !isString {
			// A ref that isn't a string (123, false, {}) is one the reader
			// refuses, and the declared-intent search then skips the
			// repository. Left out, it would read as no pin and the worker
			// would search the default branch; "" is refused the same way.
			e["ref"] = ""
		}
	}
	if u, ok := e["url"]; ok {
		clean, ok := profileWorkerStripUserinfo(u)
		if !ok {
			return nil, false
		}
		e["url"] = clean
	}
	return e, true
}

// profileWorkerGitOpsRepo is a gitops_repo value as the copy holds it: the
// {type, url} entry the operator writes, cleaned as a list entry is, or a
// plain repository value with its userinfo cut out. false when it can't be
// cleaned, and the key is then left out.
func profileWorkerGitOpsRepo(raw string) (string, bool) {
	text := strings.TrimSpace(raw)
	if strings.HasPrefix(text, "{") {
		e, ok := profileWorkerRepoEntry(json.RawMessage(text))
		if !ok {
			return "", false
		}
		b, err := json.Marshal(e)
		if err != nil {
			return "", false
		}
		return string(b), true
	}
	return profileWorkerStripUserinfo(text)
}

// profileWorkerGitOpsRepoURL is the url a cleaned gitops_repo value names:
// its entry's url when it is an object, else the value itself.
func profileWorkerGitOpsRepoURL(clean string) string {
	if strings.HasPrefix(clean, "{") {
		var e map[string]string
		if err := json.Unmarshal([]byte(clean), &e); err == nil {
			return e["url"]
		}
		return ""
	}
	return clean
}

// profileWorkerUnusableRepos stands in for a repository list the operator
// can't use: text that parses as no list, so the worker's reader refuses it
// as it refuses the source's value on a platform pod.
const profileWorkerUnusableRepos = "unusable: the operator could not copy this list from the gitops-state ConfigMap"

// profileWorkerGitHubHostRE is the scripts' HOSTNAME_RE (gitops_workspace.py):
// a github_host the reader would ignore is left out of the copy rather than
// copied verbatim.
var profileWorkerGitHubHostRE = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$`)

// profileWorkerSchemeRE is a URL's scheme prefix: a value is read as a URL
// only when it starts with one, never because "://" appears somewhere in it.
var profileWorkerSchemeRE = regexp.MustCompile(`^[a-zA-Z][a-zA-Z0-9+.-]*://`)

// profileWorkerStripUserinfo is a repository value with its userinfo cut out
// and the rest kept as written (scheme, host, port, path), so the readers
// name it as they name the source's. false, which makes the whole list
// unusable, when the value can't be cleaned with certainty: a URL that
// doesn't parse or is opaque, any query or fragment (either can carry a
// token), or an scp remote whose login isn't "git" (a token passed as the
// login is not told apart from a name). A URL's user and password both go;
// an scp remote keeps a "git" login, as the readers parse it.
func profileWorkerStripUserinfo(v string) (string, bool) {
	// Trimmed first, as the readers trim it, so the value classified here
	// is the one they parse.
	v = strings.TrimSpace(v)
	if strings.ContainsAny(v, "?# \t\r\n") {
		return "", false
	}
	if profileWorkerSchemeRE.MatchString(v) {
		u, err := url.Parse(v)
		if err != nil || u.Opaque != "" {
			return "", false
		}
		if u.User == nil {
			return v, true
		}
		u.User = nil
		return u.String(), true
	}
	if !strings.Contains(v, "@") {
		return v, true
	}
	// Past a scheme URL, an "@" is accepted only as an scp remote's "git"
	// login; any other is refused rather than told apart from a credential.
	if profileWorkerGitSCPRE.MatchString(v) {
		return v, true
	}
	return "", false
}

// profileWorkerGitSCPRE is an scp remote with the "git" login, the one "@" a
// schemeless repository value may carry.
var profileWorkerGitSCPRE = regexp.MustCompile(`^git@[^/:@\s]+:[^@\s]+$`)

// profileWorkerRouteEnv states what stands behind the install's default model
// route, the alias a profile's model defaults to: the provider and the model
// of the PlatformAgent's status.inference, as the install's LiteLLM config
// states them. The worker passes them to its harness only when its model is
// that alias, and the harness sends web search under the alias only on a
// route it knows to offer it. Both values or neither: a status that names
// no default model states nothing, and the worker then runs as it did
// before. Both variables render on every pod, empty when nothing is stated:
// pod env overrides the image's ENV, so a worker image can't state a route.
// A pod reads its environment at its start, and both values are in the pod
// template the PlatformAgent's reconcile renders: a change of either
// changes the template, which rolls the warm pools.
func profileWorkerRouteEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	var provider, model string
	if inference := agent.Status.Inference; inference != nil && inference.Provider != "" && inference.Model != "" {
		provider, model = inference.Provider, inference.Model
	}
	return []corev1.EnvVar{
		{Name: profileWorkerRouteProviderEnv, Value: provider},
		{Name: profileWorkerRouteModelEnv, Value: model},
	}
}

// buildProfileWorkerPodSpec is the worker pod for one (profile, tier), as a
// warm pool or a Job renders it. serviceAccount is the (profile, tier)'s,
// from the identity resolution. imageVolumes says whether the persona and
// tools mount as image volumes or are staged by init containers
// (profilepod.RenderPersonaAndTools).
func buildProfileWorkerPodSpec(agent *agentv1alpha1.PlatformAgent, profile *agentv1alpha1.AgentProfile, tier, serviceAccount string, mode profileWorkerMode, imageVolumes bool) corev1.PodSpec {
	rendered := profilepod.RenderPersonaAndTools(profile, imageVolumes, stagerImageRef())
	// The delegate tool is the profile's opt-in (spec.delegates): its worker
	// renders the tool and its tasks wait on their children. The entry stays
	// in the same place either way, so a profile that doesn't delegate keeps
	// the pod spec it had.
	delegateTool := corev1.EnvVar{Name: profileWorkerDelegateToolEnv, Value: profileWorkerDelegateToolOff}
	if profile.Spec.Delegates {
		delegateTool = corev1.EnvVar{Name: profileWorkerDelegatesEnv, Value: "true"}
	}
	env := []corev1.EnvVar{
		{Name: "PROFILE", Value: profile.Name},
		{Name: "NATS_URL", Value: a2aNATSClientURL(agent)},
		a2aNATSCAFileEnvVar(),
		{Name: "A2A_POD_NAME", ValueFrom: &corev1.EnvVarSource{FieldRef: &corev1.ObjectFieldSelector{FieldPath: "metadata.name"}}},
		{Name: "POD_NAMESPACE", ValueFrom: &corev1.EnvVarSource{FieldRef: &corev1.ObjectFieldSelector{FieldPath: "metadata.namespace"}}},
		{Name: "A2A_PROFILE_EXECUTOR", Value: "true"},
		{Name: "A2A_PROFILE_WORKER", Value: "true"},
		// A profile task takes its project from the task and has no
		// fleet_scope tool, so a fleet collector run here without scope flags
		// refuses rather than falling back to its own project discovery
		// (fleet_scope_args.SCOPE_DECLARED_PROFILE_TASK).
		{Name: envScopeDeclared, Value: profileWorkerScopeDeclared},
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
		delegateTool,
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
		// The fleet-audit scripts keep their reports in the broker store: the
		// pod has no volume of its own to keep them on.
		{Name: fleetAuditReportStoreEnv, Value: fleetAuditReportStoreBroker},
	}
	// The exec tier, while it renders, as for the sandbox: read at start, so a
	// change between 0 and a positive count rolls the warm pools.
	if credentialProxyExecTierEnabled(agent) {
		env = append(env, corev1.EnvVar{Name: credentialProxyExecURLEnv, Value: credentialProxyExecTierURL(agent)})
	}
	if universe := effectiveUniverseDomain(agent); isCustomUniverseDomain(universe) {
		env = append(env, corev1.EnvVar{Name: agentv1alpha1.GoogleCloudUniverseDomainEnv, Value: universe})
	}
	env = append(env, profileWorkerRouteEnv(agent)...)
	if m := profile.Spec.Harness.Model; m != "" {
		env = append(env, corev1.EnvVar{Name: "A2A_MODEL", Value: m})
	}
	if n := profile.Spec.Harness.MaxTurns; n > 0 {
		env = append(env, corev1.EnvVar{Name: "A2A_MAX_TURNS", Value: strconv.Itoa(int(n))})
	}
	// Only when set: the worker reads an unset A2A_HARNESS as its default,
	// core-agent, the same harness agentProfileEffectiveHarness names for a
	// profile without a type; the persona render below follows that effective
	// harness, not this variable. Beside it, A2A_HARNESS_UNISOLATED rendered empty:
	// it is the worker adapter's waiver for running a harness without its
	// isolation, and pod env overrides the image's ENV, so a worker image
	// can't set it for a type the profile names. core-agent needs no waiver
	// since #6710; it stays empty so an image can't waive Antigravity's.
	if h := profile.Spec.Harness.Type; h != "" {
		env = append(env,
			corev1.EnvVar{Name: "A2A_HARNESS", Value: h},
			corev1.EnvVar{Name: "A2A_HARNESS_UNISOLATED", Value: ""},
		)
	}
	if rendered.PathSuffix != "" {
		env = append(env, corev1.EnvVar{Name: "PATH", Value: profileWorkerImagePath + ":" + rendered.PathSuffix})
	}
	restart := corev1.RestartPolicyAlways
	if mode == profileWorkerOneShot {
		env = append(env, corev1.EnvVar{Name: "PROFILE_WORKER_ONE_SHOT", Value: "1"})
		restart = corev1.RestartPolicyNever
	}
	// The warm pool of a profile with the mark: a worker that reads the entry
	// ends after each task that reached its start, and the kubelet starts the
	// container again (restartPolicy Always). The worker empties its reset
	// paths (the writable emptyDir mounts, below) after the task and again at
	// its start, and each process of the container ends with the container.
	// A Job's worker ends after its one task. The pool of a profile with no
	// mark has no such entry.
	if mode == profileWorkerPool && profile.Spec.TargetShape == agentv1alpha1.AgentProfileTargetShapeNamespace {
		env = append(env, corev1.EnvVar{Name: profileWorkerRestartAfterTaskEnv, Value: profileWorkerRestartAfterTaskOn})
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
		{Name: profileWorkerGitopsStateVolume, MountPath: gitopsStateDir, ReadOnly: true},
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
		// Optional, so a pod scheduled before the first copy still starts;
		// the reader then finds the state directory empty and reports no
		// repository registered.
		{Name: profileWorkerGitopsStateVolume, VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
			LocalObjectReference: corev1.LocalObjectReference{Name: profileGitopsStateName(agent)},
			Optional:             ptr.To(true),
		}}},
	}
	volumes = append(volumes, rendered.Volumes...)
	initContainers := rendered.InitContainers
	if agentProfileEffectiveHarness(profile.Spec.Harness.Type) == coreAgentHarnessType {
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
	// The worker leaves a persona's server with one of these brokers out of
	// its turns, so no bridge starts for a server that is off for the
	// profile. No item of spec.integration.mcpServers names a profile, so
	// each code entry is off for each profile, also an entry that an item
	// turns on for the broker.
	env = append(env, corev1.EnvVar{Name: profileWorkerMCPServersOffEnv, Value: strings.Join(agentv1alpha1.ExternalMCPServerNames(), ",")})
	// Every writable mount is emptied by the worker after each task, so one
	// task's files never reach the next on a warm pod. The list is derived
	// from the mounts, so a writable mount added later is on it too.
	env = append(env, corev1.EnvVar{Name: profileWorkerResetPathsEnv, Value: strings.Join(profileWorkerResetPaths(mounts, volumes), ":")})
	// Whether the profile is scriptsOnly, which the worker reads as one of
	// the gates on a script run's delegate socket (the env check is the
	// gate; a script running only in a one-shot Job is the backstop under
	// it). On every pod, empty for any other profile, so an image's ENV can't
	// set it, as with A2A_HARNESS_UNISOLATED above; and after every entry
	// built from the profile's own fields (PATH, A2A_MODEL, A2A_HARNESS), so
	// the operator's value is the one that holds. The container takes no
	// envFrom.
	scriptsOnly := ""
	if profile.Spec.ScriptsOnly {
		scriptsOnly = profileWorkerScriptsOnlyOn
	}
	env = append(env, corev1.EnvVar{Name: profileWorkerScriptsOnlyEnv, Value: scriptsOnly})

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
func buildProfilePool(agent *agentv1alpha1.PlatformAgent, profile *agentv1alpha1.AgentProfile, tier, serviceAccount string, imageVolumes bool) *appsv1.Deployment {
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
				Spec:       buildProfileWorkerPodSpec(agent, profile, tier, serviceAccount, profileWorkerPool, imageVolumes),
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

// warmPoolTier reports whether the operator renders a warm pool for a
// profile's tier: an interactive tier of a profile that takes model turns. A
// scriptsOnly profile gets none (#5622): the gateway refuses it every
// submission but a script run, and a script runs only in a Job, a fresh pod
// per task, never on a pool pod that takes the next task after it. Its pool
// would sit idle and count against the namespace's quota.
func warmPoolTier(p *agentv1alpha1.AgentProfile, tier string) bool {
	return !p.Spec.ScriptsOnly && interactiveTier(p, tier)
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
func (r *PlatformAgentReconciler) reconcileProfilePools(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, resolved map[string]agentProfileResolution, bundleCopied, keepBundle bool) error {
	imageVolumes := r.imageVolumeSupported(agent)
	callers := inferenceKeyCallersFrom(ctx)
	var pools []*appsv1.Deployment
	var errs []error
	// Whether this pass points the workers' kubectl at kube-proxy
	// (kube_proxy_profiles.go); the Job templates take the same reading. On
	// keep each pool keeps what its applied Deployment has, and a failed read
	// of those applies no pool, so none rolls on a guess.
	kubeProxyRoute := profileKubeProxyRouteFrom(ctx).workers
	var kubeProxyLive map[string]bool
	var kubeProxyLiveErr error
	if kubeProxyRoute == profileKubeProxyKeep {
		if kubeProxyLive, kubeProxyLiveErr = r.liveProfilePoolsRouted(ctx, agent); kubeProxyLiveErr != nil {
			errs = append(errs, kubeProxyLiveErr)
		}
	}
	want := map[string]bool{}
	for i := range profiles {
		res := resolved[profiles[i].Name]
		if res.refused != nil {
			continue
		}
		for _, id := range res.identities {
			if !warmPoolTier(&profiles[i], id.tier) {
				continue
			}
			pool := buildProfilePool(agent, &profiles[i], id.tier, id.serviceAccount, imageVolumes)
			// The tier's inference gateway key, once the gateway serves it
			// (inference_key_callers.go), from its Secret in the profile
			// namespace, where the pool runs.
			withInferenceKeyEnv(&pool.Spec.Template.Spec, profileWorkerContainer, callers, tierInferenceKeyClassName(id.tier), workerInferenceKeyEnv)
			withProfileWorkerKubeProxy(&pool.Spec.Template.Spec, agent, kubeProxyRoute.routed(kubeProxyLive[pool.Name]))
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
	} else if kubeProxyLiveErr == nil {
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
// copyProfileCABundle copies the agent's NATS CA bundle, and its gitops
// state (copyProfileGitopsState), into the profile namespace, where the
// worker pods mount them.
func (r *PlatformAgentReconciler) copyProfileCABundle(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	src := &corev1.ConfigMap{}
	if err := r.a2aReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aNATSCABundleName(agent)}, src); err != nil {
		return fmt.Errorf("reading the NATS CA bundle to copy into the profile namespace: %w", err)
	}
	if err := r.applyManaged(ctx, agent, buildProfileCABundle(agent, src.Data)); err != nil {
		return fmt.Errorf("the profile namespace's NATS CA bundle: %w", err)
	}
	// The gitops state's copy goes with the bundle: every worker pod mounts
	// both, pools and Jobs alike.
	return r.copyProfileGitopsState(ctx, agent)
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

// deleteProfileCABundle removes the CA bundle's copy, and the gitops state's,
// from the profile namespace, if this agent made them.
func (r *PlatformAgentReconciler) deleteProfileCABundle(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	return goerrors.Join(r.deleteProfileCABundleOnly(ctx, agent), r.deleteProfileGitopsState(ctx, agent))
}

func (r *PlatformAgentReconciler) deleteProfileCABundleOnly(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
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
