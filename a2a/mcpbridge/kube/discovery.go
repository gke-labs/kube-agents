package kube

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/clientcmd"
	clientcmdapi "k8s.io/client-go/tools/clientcmd/api"

	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
	"github.com/gke-labs/kube-agents/a2a/mcpbridge"

	// Register client-go auth plugins (gcp, oidc, exec) for kubeconfig authentication.
	_ "k8s.io/client-go/plugin/pkg/client/auth"
)

const (
	contextProbeTimeout    = 10 * time.Second
	discoveryDialTimeout   = 4 * time.Second
	discoveryKeepAlive     = 30 * time.Second
	credsFetchTimeout      = 10 * time.Second
	execDiagTimeout        = 3 * time.Second
	execDiagWaitDelay      = 500 * time.Millisecond
	maxExecDiagStderrBytes = 4096
	maxExecDiagSnippetLen  = 240
	execDiagEllipsis       = "..."
	defaultExecAPIVersion  = "client.authentication.k8s.io/v1beta1"
	k8sConditionReady      = "Ready"
	// k8sReasonParked and k8sReasonParkedInCluster are Ready's reasons on a
	// PlatformAgent the operator parked: an older one shares its namespace, or
	// is the cluster's active agent in another namespace (one PlatformAgent
	// per cluster). A parked agent runs nothing, so it is not a deployment to
	// route to.
	k8sReasonParked          = "AnotherPlatformAgentInNamespace"
	k8sReasonParkedInCluster = "AnotherPlatformAgentInCluster"
	k8sStatusTrue            = "True"
	maxDiscoveryWorkers      = 16
	envIgnoredContexts       = mcpbridge.EnvIgnoredContexts
	execInfoEnvVar           = "KUBERNETES_EXEC_INFO"
	crdAbsPathPlatformAgents = "/apis/kubeagents.x-k8s.io/v1alpha1/platformagents"
	crdAbsPathAgentProfiles  = "/apis/kubeagents.x-k8s.io/v1alpha1/agentprofiles"
)

var errEmptyMCPToken = errors.New("empty token in Secret")

func currentKubeContext() (string, error) {
	loadingRules := clientcmd.NewDefaultClientConfigLoadingRules()
	rawCfg, err := loadingRules.Load()
	if err != nil {
		return "", fmt.Errorf("loading kubeconfig current-context: %w", err)
	}
	return strings.TrimSpace(rawCfg.CurrentContext), nil
}

type k8sPlatformAgentList struct {
	Items []k8sPlatformAgentItem `json:"items"`
}

type k8sPlatformAgentItem struct {
	Metadata struct {
		Name      string            `json:"name"`
		Namespace string            `json:"namespace"`
		Labels    map[string]string `json:"labels"`
	} `json:"metadata"`
	Spec struct {
		Mode       string `json:"mode"`
		Deployment struct {
			Tag string `json:"tag"`
		} `json:"deployment"`
		Harness struct {
			ProjectID   string `json:"projectId"`
			ClusterName string `json:"clusterName"`
			Location    string `json:"location"`
		} `json:"harness"`
		Integration struct {
			GitHub struct {
				GitRepo string `json:"gitRepo"`
			} `json:"github"`
			GoogleChat map[string]any `json:"googleChat"`
			Slack      map[string]any `json:"slack"`
			Teams      map[string]any `json:"teams"`
		} `json:"integration"`
	} `json:"spec"`
	Status struct {
		Conditions []struct {
			Type    string `json:"type"`
			Status  string `json:"status"`
			Reason  string `json:"reason"`
			Message string `json:"message"`
		} `json:"conditions"`
		Usage struct {
			ClustersMonitored         int `json:"clustersMonitored"`
			ToolExecutionsTotal       int `json:"toolExecutionsTotal"`
			RemediationsProposedTotal int `json:"remediationsProposedTotal"`
			RemediationsMergedTotal   int `json:"remediationsMergedTotal"`
		} `json:"usage"`
	} `json:"status"`
}

type k8sAgentProfileList struct {
	Items []struct {
		Metadata struct {
			Name      string `json:"name"`
			Namespace string `json:"namespace"`
		} `json:"metadata"`
		Spec struct {
			ClusterRef *struct {
				Cluster   string `json:"cluster"`
				Location  string `json:"location"`
				ProjectID string `json:"projectId"`
			} `json:"clusterRef,omitempty"`
		} `json:"spec"`
	} `json:"items"`
}

func restConfigForKubeContext(kubeCtx string) (*rest.Config, error) {
	loadingRules := clientcmd.NewDefaultClientConfigLoadingRules()
	overrides := &clientcmd.ConfigOverrides{CurrentContext: strings.TrimSpace(kubeCtx)}
	clientCfg := clientcmd.NewNonInteractiveDeferredLoadingClientConfig(loadingRules, overrides)
	return clientCfg.ClientConfig()
}

func listKubeContextsClientGo(trimmedFilter string) ([]string, error) {
	loadingRules := clientcmd.NewDefaultClientConfigLoadingRules()
	rawCfg, err := loadingRules.Load()
	if err == nil && trimmedFilter == "" {
		// client-go skips a kubeconfig file that does not exist and loads an empty config
		// without an error. A full scan must not read that as "no contexts": the caller prunes
		// every saved kube profile on a clean empty scan.
		err = noKubeconfigFileError(loadingRules.GetLoadingPrecedence())
	}
	if err != nil {
		if trimmedFilter != "" {
			return []string{trimmedFilter}, nil
		}
		return nil, fmt.Errorf("loading kubeconfig contexts: %w", err)
	}
	names := make([]string, 0, len(rawCfg.Contexts))
	for name := range rawCfg.Contexts {
		names = append(names, name)
	}
	contexts := mcpbridge.MatchKubeContexts(names, trimmedFilter)
	if len(contexts) == 0 && trimmedFilter != "" {
		contexts = []string{trimmedFilter}
	}
	return contexts, nil
}

// noKubeconfigFileError reports that none of the kubeconfig files the loading rules look at
// (KUBECONFIG's list, or ~/.kube/config) exists, or nil when one does.
func noKubeconfigFileError(precedence []string) error {
	var looked []string
	for _, path := range precedence {
		if strings.TrimSpace(path) == "" {
			continue
		}
		if _, err := os.Stat(path); err == nil || !errors.Is(err, fs.ErrNotExist) {
			return nil
		}
		looked = append(looked, path)
	}
	if len(looked) == 0 {
		return errors.New("no kubeconfig file is configured (KUBECONFIG and HOME are unset)")
	}
	return fmt.Errorf("no kubeconfig file found (looked for %s)", strings.Join(looked, ", "))
}

// DiscoverDeployments scans Kubernetes contexts (or a single filtered context) in parallel
// for PlatformAgent resources and returns discovered DeploymentProfiles. Discovery is
// metadata-only and never reads cluster Secrets.
func DiscoverDeployments(ctx context.Context, kubeContextFilter string) ([]mcpbridge.DeploymentProfile, error) {
	return DiscoverDeploymentsExcluding(ctx, kubeContextFilter, nil)
}

// DiscoverExactContext probes exactly one named kubeconfig context without
// substring matching against other contexts in the kubeconfig.
func DiscoverExactContext(ctx context.Context, kubeContext string) ([]mcpbridge.DeploymentProfile, error) {
	trimmed := strings.TrimSpace(kubeContext)
	if trimmed == "" {
		return nil, nil
	}
	return discoverContexts(ctx, []string{trimmed})
}

// DiscoverDeploymentsExcluding scans Kubernetes contexts in parallel while
// omitting ignoredContexts (plus any contexts in KUBE_AGENTS_IGNORED_CONTEXTS)
// during unfiltered scans. An explicit kubeContextFilter still probes ignored contexts.
func DiscoverDeploymentsExcluding(ctx context.Context, kubeContextFilter string, ignoredContexts []string) ([]mcpbridge.DeploymentProfile, error) {
	trimmedFilter := strings.TrimSpace(kubeContextFilter)
	contexts, err := listKubeContextsClientGo(trimmedFilter)
	if err != nil {
		return nil, err
	}
	if trimmedFilter == "" {
		ignored := mcpbridge.IgnoredContextsFromEnv()
		for _, name := range ignoredContexts {
			if trimmed := strings.TrimSpace(name); trimmed != "" {
				if ignored == nil {
					ignored = make(map[string]bool)
				}
				ignored[trimmed] = true
			}
		}
		if len(ignored) > 0 {
			filtered := make([]string, 0, len(contexts))
			for _, name := range contexts {
				if !ignored[name] {
					filtered = append(filtered, name)
				}
			}
			contexts = filtered
		}
	}
	return discoverContexts(ctx, contexts)
}

func discoverContexts(ctx context.Context, contexts []string) ([]mcpbridge.DeploymentProfile, error) {
	if len(contexts) == 0 {
		return nil, nil
	}

	// Probe the active kubeconfig context first so latency-sensitive scans reach
	// the user's current cluster immediately instead of waiting behind stale ones.
	if cur, curErr := currentKubeContext(); curErr == nil && cur != "" {
		for i, name := range contexts {
			if name == cur && i > 0 {
				copy(contexts[1:i+1], contexts[0:i])
				contexts[0] = cur
				break
			}
		}
	}

	type result struct {
		kubeCtx  string
		profiles []mcpbridge.DeploymentProfile
		err      error
	}
	results := make([]result, len(contexts))
	diagCache := newExecDiagCache()
	sem := make(chan struct{}, maxDiscoveryWorkers)
	var wg sync.WaitGroup

	for i, kctx := range contexts {
		wg.Add(1)
		go func(idx int, kubeCtx string) {
			defer wg.Done()
			if err := ctx.Err(); err != nil {
				results[idx] = result{kubeCtx: kubeCtx, err: err}
				return
			}
			select {
			case sem <- struct{}{}:
			case <-ctx.Done():
				results[idx] = result{kubeCtx: kubeCtx, err: ctx.Err()}
				return
			}
			defer func() { <-sem }()

			profiles, probeErr := probeKubeContextWithDiag(ctx, kubeCtx, diagCache)
			results[idx] = result{kubeCtx: kubeCtx, profiles: profiles, err: probeErr}
		}(i, kctx)
	}
	wg.Wait()

	var all []mcpbridge.DeploymentProfile
	var failures []mcpbridge.DeploymentProfile
	for _, r := range results {
		if r.err != nil {
			failures = append(failures, mcpbridge.ContextProbeFailure(r.kubeCtx, r.err))
			continue
		}
		all = append(all, r.profiles...)
	}
	sort.Slice(all, func(i, j int) bool {
		if all[i].Ready != all[j].Ready {
			return all[i].Ready
		}
		if all[i].Name != all[j].Name {
			return all[i].Name < all[j].Name
		}
		return all[i].KubeContext < all[j].KubeContext
	})
	all = append(all, failures...)
	if len(failures) == len(contexts) {
		return all, mcpbridge.NewDiscoveryError(failures)
	}
	return all, nil
}

func probeKubeContext(ctx context.Context, kubeCtx string) ([]mcpbridge.DeploymentProfile, error) {
	return probeKubeContextWithDiag(ctx, kubeCtx, nil)
}

func probeKubeContextWithDiag(ctx context.Context, kubeCtx string, diagCache *execDiagCache) ([]mcpbridge.DeploymentProfile, error) {
	probeCtx, cancel := context.WithTimeout(ctx, contextProbeTimeout)
	defer cancel()

	restCfg, err := restConfigForKubeContext(kubeCtx)
	if err != nil {
		return nil, fmt.Errorf("loading kubeconfig: %w", err)
	}
	restCfg.Timeout = contextProbeTimeout
	if restCfg.Dial == nil {
		restCfg.Dial = (&net.Dialer{
			Timeout:   discoveryDialTimeout,
			KeepAlive: discoveryKeepAlive,
		}).DialContext
	}
	clientset, err := kubernetes.NewForConfig(restCfg)
	if err != nil {
		return nil, fmt.Errorf("creating client: %w", err)
	}
	out, err := clientset.Discovery().RESTClient().Get().AbsPath(crdAbsPathPlatformAgents).DoRaw(probeCtx)
	if err != nil {
		if apierrors.IsNotFound(err) {
			return nil, nil
		}
		return nil, enrichExecAuthError(ctx, restCfg.ExecProvider, fmt.Errorf("listing PlatformAgents: %s", describeAPIError(err, out)), diagCache)
	}
	var paList k8sPlatformAgentList
	if err := json.Unmarshal(out, &paList); err != nil {
		return nil, fmt.Errorf("decoding PlatformAgent list: %w", err)
	}
	routable := paList.Items[:0]
	for _, item := range paList.Items {
		if !platformAgentParked(item) {
			routable = append(routable, item)
		}
	}
	paList.Items = routable
	if len(paList.Items) == 0 {
		return nil, nil
	}

	// Only a context with a PlatformAgent pays for the AgentProfile list, which gets its own
	// deadline rather than what the PlatformAgent list left.
	profCtx, profCancel := context.WithTimeout(ctx, contextProbeTimeout)
	defer profCancel()
	profOut, profErr := clientset.Discovery().RESTClient().Get().AbsPath(crdAbsPathAgentProfiles).DoRaw(profCtx)
	profilesUnknown := profErr != nil && !apierrors.IsNotFound(profErr)

	profilesByNS := make(map[string][]string)
	if profErr == nil && len(profOut) > 0 {
		var apList k8sAgentProfileList
		if json.Unmarshal(profOut, &apList) != nil {
			profilesUnknown = true
		} else {
			for _, item := range apList.Items {
				if item.Spec.ClusterRef != nil {
					continue
				}
				profilesByNS[item.Metadata.Namespace] = append(profilesByNS[item.Metadata.Namespace], item.Metadata.Name)
			}
		}
	}

	aliasCounts := make(map[string]int, len(paList.Items))
	for _, item := range paList.Items {
		alias := item.Spec.Harness.ClusterName
		if alias == "" {
			alias = item.Metadata.Name
		}
		aliasCounts[alias]++
	}

	now := time.Now().UTC()
	var discovered []mcpbridge.DeploymentProfile
	for _, item := range paList.Items {
		ns := item.Metadata.Namespace
		paName := item.Metadata.Name
		alias := item.Spec.Harness.ClusterName
		if alias == "" {
			alias = paName
		}
		if aliasCounts[alias] > 1 && ns != "" {
			alias = ns + "/" + alias
		}
		ready := false
		statusMsg := ""
		for _, cond := range item.Status.Conditions {
			if cond.Type == k8sConditionReady {
				ready = (cond.Status == k8sStatusTrue)
				statusMsg = cond.Message
				break
			}
		}
		chatPlat := mcpbridge.ChatPlatformConsoleOnly
		switch {
		case len(item.Spec.Integration.GoogleChat) > 0:
			chatPlat = mcpbridge.ChatPlatformGChat
		case len(item.Spec.Integration.Slack) > 0:
			chatPlat = mcpbridge.ChatPlatformSlack
		case len(item.Spec.Integration.Teams) > 0:
			chatPlat = mcpbridge.ChatPlatformTeams
		}
		version := item.Spec.Deployment.Tag
		helmChart := ""
		if item.Metadata.Labels != nil {
			helmChart = strings.TrimSpace(item.Metadata.Labels["helm.sh/chart"])
		}

		prof := mcpbridge.DeploymentProfile{
			Name:                 alias,
			KubeContext:          kubeCtx,
			Namespace:            ns,
			PlatformAgentName:    paName,
			Mode:                 item.Spec.Mode,
			Version:              version,
			HelmChartVersion:     helmChart,
			ProjectID:            item.Spec.Harness.ProjectID,
			ClusterName:          item.Spec.Harness.ClusterName,
			Location:             item.Spec.Harness.Location,
			GitHubRepo:           item.Spec.Integration.GitHub.GitRepo,
			ChatPlatform:         chatPlat,
			MCPService:           paName + mcpbridge.MCPServiceSuffix,
			MCPPort:              mcpbridge.DefaultMCPPort,
			TokenSecretName:      paName + mcpbridge.MCPTokenSecretSuffix,
			Ready:                ready,
			StatusMessage:        statusMsg,
			AgentProfiles:        profilesByNS[ns],
			AgentProfilesUnknown: profilesUnknown,
			ClustersMonitored:    item.Status.Usage.ClustersMonitored,
			ToolExecutionsTotal:  item.Status.Usage.ToolExecutionsTotal,
			RemediationsProposed: item.Status.Usage.RemediationsProposedTotal,
			RemediationsMerged:   item.Status.Usage.RemediationsMergedTotal,
			LastDiscoveredAt:     now,
		}
		discovered = append(discovered, prof)
	}
	return discovered, nil
}

func describeAPIError(err error, body []byte) string {
	var st metav1.Status
	if len(body) > 0 && json.Unmarshal(body, &st) == nil && strings.TrimSpace(st.Message) != "" {
		return strings.TrimSpace(st.Message)
	}
	return err.Error()
}

// PopulateDeploymentCredentials reads the in-cluster a2a-mcp bearer token from the
// deployment's <agent>-a2a-mcp-token Secret (key "token") into prof.MCPToken (held in
// memory only). It does not read KUBE_AGENTS_MCP_TOKEN: the bridge applies that override,
// through mcpbridge.EnvMCPTokenFor, before it asks for the Secret.
func PopulateDeploymentCredentials(ctx context.Context, prof *mcpbridge.DeploymentProfile) error {
	if prof == nil {
		return nil
	}
	if prof.KubeContext == "" || prof.Namespace == "" {
		return nil
	}
	secretName := strings.TrimSpace(prof.TokenSecretName)
	if secretName == "" && prof.PlatformAgentName != "" {
		secretName = prof.PlatformAgentName + mcpbridge.MCPTokenSecretSuffix
	}
	if secretName == "" {
		return nil
	}
	fetchCtx, cancel := context.WithTimeout(ctx, credsFetchTimeout)
	defer cancel()

	restCfg, err := restConfigForKubeContext(prof.KubeContext)
	if err != nil {
		return fmt.Errorf("loading kubeconfig for %s: %w", prof.KubeContext, err)
	}
	restCfg.Timeout = credsFetchTimeout
	clientset, err := kubernetes.NewForConfig(restCfg)
	if err != nil {
		return fmt.Errorf("creating k8s client for %s: %w", prof.KubeContext, err)
	}
	secret, err := clientset.CoreV1().Secrets(prof.Namespace).Get(fetchCtx, secretName, metav1.GetOptions{})
	if err != nil {
		if apierrors.IsNotFound(err) {
			return fmt.Errorf(
				"fetching MCP token Secret %s/%s: %w (the in-cluster a2a-mcp listener may be disabled or pre-v0.25.0; upgrade kube-agents or enable operator.mcpServer.enabled=true / set A2A_MCP_DOOR=true on deployment/kube-agents-controller-manager)",
				prof.Namespace, secretName, err,
			)
		}
		return enrichExecAuthError(ctx, restCfg.ExecProvider, fmt.Errorf("fetching MCP token Secret %s/%s: %w", prof.Namespace, secretName, err), nil)
	}
	raw, ok := secret.Data[mcpbridge.MCPTokenSecretKey]
	if !ok {
		return fmt.Errorf("MCP token Secret %s/%s missing %q key: %w", prof.Namespace, secretName, mcpbridge.MCPTokenSecretKey, errEmptyMCPToken)
	}
	token := strings.TrimSpace(string(raw))
	if token == "" {
		return fmt.Errorf("MCP token Secret %s/%s has empty %q: %w", prof.Namespace, secretName, mcpbridge.MCPTokenSecretKey, errEmptyMCPToken)
	}
	prof.MCPToken = token
	return nil
}

// parkedReasons is every Ready reason that marks a parked PlatformAgent: a
// copy of the operator's agentv1alpha1.PlatformAgentParkedReasons()
// (k8s-operator/api/v1alpha1/platformagent_park_reasons.go), which this module
// cannot import. TestParkedReasonsMatchTheOperators fails when the two differ,
// so a park reason added to the operator alone fails CI instead of listing
// the parked agent here as a deployment.
var parkedReasons = map[string]bool{
	k8sReasonParked:          true,
	k8sReasonParkedInCluster: true,
}

// platformAgentParked reports whether item's Ready condition says the
// operator parked it (any of parkedReasons).
func platformAgentParked(item k8sPlatformAgentItem) bool {
	for _, cond := range item.Status.Conditions {
		if cond.Type == k8sConditionReady {
			return parkedReasons[cond.Reason]
		}
	}
	return false
}

type execDiagEntry struct {
	once   sync.Once
	detail string
}

type execDiagCache struct {
	mu      sync.Mutex
	entries map[string]*execDiagEntry
	diagFn  func(context.Context, *clientcmdapi.ExecConfig) string
}

func newExecDiagCache() *execDiagCache {
	return &execDiagCache{
		entries: make(map[string]*execDiagEntry),
		diagFn:  runExecAuthDiag,
	}
}

func (c *execDiagCache) capture(ctx context.Context, ep *clientcmdapi.ExecConfig) string {
	if ep == nil || strings.TrimSpace(ep.Command) == "" {
		return ""
	}
	if c == nil {
		return runExecAuthDiag(ctx, ep)
	}
	fn := c.diagFn
	if fn == nil {
		fn = runExecAuthDiag
	}
	key := execDiagKey(ep)
	c.mu.Lock()
	entry, ok := c.entries[key]
	if !ok {
		entry = &execDiagEntry{}
		c.entries[key] = entry
	}
	c.mu.Unlock()
	entry.once.Do(func() {
		entry.detail = fn(ctx, ep)
	})
	return entry.detail
}

func execDiagKey(ep *clientcmdapi.ExecConfig) string {
	var b strings.Builder
	b.WriteString(strings.TrimSpace(ep.Command))
	for _, arg := range ep.Args {
		b.WriteByte(0)
		b.WriteString(arg)
	}
	if len(ep.Env) > 0 {
		envs := make([]string, 0, len(ep.Env))
		for _, e := range ep.Env {
			envs = append(envs, e.Name+"="+e.Value)
		}
		sort.Strings(envs)
		for _, e := range envs {
			b.WriteByte(1)
			b.WriteString(e)
		}
	}
	return b.String()
}

func enrichExecAuthError(ctx context.Context, ep *clientcmdapi.ExecConfig, err error, cache *execDiagCache) error {
	if err == nil {
		return nil
	}
	msg := err.Error()
	if strings.Contains(msg, "exec: executable ") && strings.Contains(msg, "not found") {
		cmdName := ""
		if ep != nil {
			cmdName = ep.Command
		}
		if hint := execAuthNotFoundHint(cmdName, msg); hint != "" {
			return fmt.Errorf("%w (%s)", err, hint)
		}
		return err
	}
	if ep == nil || !strings.Contains(msg, "exec: executable ") || !strings.Contains(msg, "failed with exit code") {
		return err
	}
	stderrSnippet := sanitizeExecStderr(cache.capture(ctx, ep))
	hint := execAuthRemediationHint(ep.Command, stderrSnippet)
	switch {
	case stderrSnippet != "" && hint != "":
		return fmt.Errorf("%w (stderr: %s; %s)", err, stderrSnippet, hint)
	case stderrSnippet != "":
		return fmt.Errorf("%w (stderr: %s)", err, stderrSnippet)
	case hint != "":
		return fmt.Errorf("%w (%s)", err, hint)
	default:
		return err
	}
}

type cappedBuffer struct {
	buf bytes.Buffer
	max int
}

func (b *cappedBuffer) Write(p []byte) (int, error) {
	remaining := b.max - b.buf.Len()
	if remaining > 0 {
		if len(p) > remaining {
			_, _ = b.buf.Write(p[:remaining])
		} else {
			_, _ = b.buf.Write(p)
		}
	}
	return len(p), nil
}

func mergeEnvVars(base []string, overrides map[string]string) []string {
	out := make([]string, 0, len(base))
	for _, entry := range base {
		k, _, ok := strings.Cut(entry, "=")
		if ok {
			if _, replaced := overrides[k]; replaced {
				continue
			}
		}
		out = append(out, entry)
	}
	keys := make([]string, 0, len(overrides))
	for k := range overrides {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		out = append(out, k+"="+overrides[k])
	}
	return out
}

func runExecAuthDiag(ctx context.Context, ep *clientcmdapi.ExecConfig) string {
	if ep == nil || strings.TrimSpace(ep.Command) == "" {
		return ""
	}
	diagCtx, cancel := context.WithTimeout(ctx, execDiagTimeout)
	defer cancel()

	cmd := exec.CommandContext(diagCtx, ep.Command, ep.Args...) // #nosec G204 -- executes the user's configured kubeconfig exec credential plugin (same binary client-go already invoked) to surface redacted stderr on failure
	cmd.WaitDelay = execDiagWaitDelay
	overrides := make(map[string]string)
	for _, e := range ep.Env {
		if name := strings.TrimSpace(e.Name); name != "" {
			overrides[name] = e.Value
		}
	}
	apiVersion := strings.TrimSpace(ep.APIVersion)
	if apiVersion == "" {
		apiVersion = defaultExecAPIVersion
	}
	execInfo, _ := json.Marshal(map[string]any{
		"kind":       "ExecCredential",
		"apiVersion": apiVersion,
		"spec":       map[string]any{"interactive": false},
	})
	overrides[execInfoEnvVar] = string(execInfo)
	cmd.Env = mergeEnvVars(os.Environ(), overrides)
	// Never read stdout so credentials printed on an unexpected success are discarded.
	cmd.Stdout = io.Discard
	stderr := &cappedBuffer{max: maxExecDiagStderrBytes}
	cmd.Stderr = stderr
	_ = cmd.Run()
	return stderr.buf.String()
}

func sanitizeExecStderr(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return ""
	}
	redacted := answerscrub.ScrubInline(trimmed)
	fields := strings.Fields(redacted)
	collapsed := strings.Join(fields, " ")
	if len(collapsed) > maxExecDiagSnippetLen {
		cut := maxExecDiagSnippetLen - len(execDiagEllipsis)
		for cut > 0 && !utf8.RuneStart(collapsed[cut]) {
			cut--
		}
		return collapsed[:cut] + execDiagEllipsis
	}
	return collapsed
}

func execAuthNotFoundHint(command, errMsg string) string {
	base := strings.ToLower(filepath.Base(strings.TrimSpace(command)))
	lower := strings.ToLower(errMsg)
	if strings.Contains(base, "gke-gcloud-auth-plugin") || strings.Contains(lower, "gke-gcloud-auth-plugin") {
		return "install gke-gcloud-auth-plugin ('gcloud components install gke-gcloud-auth-plugin') and retry"
	}
	return ""
}

func execAuthRemediationHint(command, stderr string) string {
	base := strings.ToLower(filepath.Base(strings.TrimSpace(command)))
	lower := strings.ToLower(stderr)
	switch {
	case strings.Contains(lower, "gcert") || strings.Contains(lower, "loas") || strings.Contains(lower, "uberproxy"):
		return "run 'gcert' to refresh corp credentials and retry"
	case strings.Contains(base, "gke-gcloud-auth-plugin") || strings.Contains(lower, "gke-gcloud-auth-plugin"):
		return "run 'gcloud auth login' (or 'gcloud auth application-default login') and retry"
	case strings.Contains(lower, "reauthentication") || strings.Contains(lower, "invalid_grant") || strings.Contains(lower, "expired") || strings.Contains(lower, "gcloud auth"):
		return "refresh credentials (e.g. 'gcloud auth login' or 'gcert') and retry"
	default:
		return ""
	}
}
