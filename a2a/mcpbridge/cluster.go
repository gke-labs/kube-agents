package mcpbridge

import (
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"sort"
	"strings"
	"time"
)

const (
	// EnvIgnoredContexts is a comma- or whitespace-separated list of kubeconfig
	// context names to skip during unfiltered discovery scans and automatic
	// current-context probing.
	EnvIgnoredContexts        = "KUBE_AGENTS_IGNORED_CONTEXTS"
	maxGroupedFailureLines    = 6
	maxSampledFailureContexts = 3
)

// ClusterAccess is the Kubernetes-facing part of the bridge: kubeconfig
// discovery, credential lookup, and the port-forward to the in-cluster a2a-mcp
// listener. It is implemented by package kube (k8s.io/client-go) and injected
// through ServerOptions and RunCLI so this package carries no Kubernetes
// dependency and distributions can supply their own implementation.
type ClusterAccess interface {
	// DiscoverDeployments scans the kubeconfig contexts (or the single filtered
	// context) for kube-agents PlatformAgents and returns their profiles.
	//
	// DiscoverDeployments is metadata-only and never reads cluster Secrets.
	//
	// A context that was scanned and holds no PlatformAgent contributes nothing.
	// A context that could not be scanned (unreachable API server, expired or
	// missing credentials, RBAC denial) contributes a ContextProbeFailure entry
	// instead, so callers can tell "none installed" from "could not look": the
	// store keeps that context's saved profiles rather than pruning them and
	// the tool output names the failure. The error is non-nil only when the
	// kubeconfig itself cannot be loaded or no context at all could be scanned.
	DiscoverDeployments(ctx context.Context, kubeContextFilter string) ([]DeploymentProfile, error)
	// PopulateDeploymentCredentials fills the in-memory MCP Bearer token of prof
	// from the deployment's <agent>-a2a-mcp-token Secret
	// when connecting to that deployment.
	PopulateDeploymentCredentials(ctx context.Context, prof *DeploymentProfile) error
	// StartGatewayPortForward opens a port-forward to the deployment's
	// in-cluster a2a-mcp listener.
	StartGatewayPortForward(ctx context.Context, prof DeploymentProfile) (Tunnel, error)
}

// KubeContextLister is implemented by a ClusterAccess that can name the kubeconfig's
// contexts, as the kube package's does. connect_deployment resolves a partial kube_context
// override against them; without it the override is used as given.
type KubeContextLister interface {
	KubeContexts() ([]string, error)
}

// CurrentContextProvider is implemented by a ClusterAccess that can report the
// kubeconfig's active current-context name. ensureConnected and connect_deployment
// probe that context first before falling back to scanning every kubeconfig context.
type CurrentContextProvider interface {
	CurrentContext() (string, error)
}

// ExactContextDiscoverer is optionally implemented by a ClusterAccess that can
// probe one exact kubeconfig context name without substring matching.
type ExactContextDiscoverer interface {
	DiscoverExactContext(ctx context.Context, kubeContext string) ([]DeploymentProfile, error)
}

// IgnoredContextAwareDiscoverer is optionally implemented by a ClusterAccess
// that skips caller-supplied ignored kubeconfig context names during unfiltered
// discovery scans.
type IgnoredContextAwareDiscoverer interface {
	DiscoverDeploymentsExcluding(ctx context.Context, kubeContextFilter string, ignoredContexts []string) ([]DeploymentProfile, error)
}

// IgnoredContextsFromEnv parses EnvIgnoredContexts into a set of trimmed
// kubeconfig context names.
func IgnoredContextsFromEnv() map[string]bool {
	raw := strings.TrimSpace(os.Getenv(EnvIgnoredContexts))
	if raw == "" {
		return nil
	}
	ignored := make(map[string]bool)
	for _, field := range strings.FieldsFunc(raw, func(r rune) bool {
		return r == ',' || r == ';' || r == ' ' || r == '\t' || r == '\n'
	}) {
		if trimmed := strings.TrimSpace(field); trimmed != "" {
			ignored[trimmed] = true
		}
	}
	return ignored
}

// MatchKubeContexts is the kubeconfig contexts a kube_context filter selects, sorted: every
// name that contains it, case-insensitively, or all of them for an empty filter. Discovery's
// filter and connect_deployment's override both select with it.
func MatchKubeContexts(names []string, filter string) []string {
	lowerFilter := strings.ToLower(strings.TrimSpace(filter))
	var out []string
	for _, name := range names {
		c := strings.TrimSpace(name)
		if c == "" {
			continue
		}
		if lowerFilter == "" || strings.Contains(strings.ToLower(c), lowerFilter) {
			out = append(out, c)
		}
	}
	sort.Strings(out)
	return out
}

// Tunnel is a port-forward to the in-cluster a2a-mcp listener.
type Tunnel interface {
	// MCPURL returns the base URL requests through the tunnel use.
	MCPURL() string
	// Restart tears down the forward so the next connection re-establishes it.
	Restart()
	// Close stops the forward.
	Close()
}

// StreamTunnel is a Tunnel that carries each HTTP connection itself (the kube package's
// port-forward streams through the API server) instead of through a local listener. The
// bridge dials every request to it with DialContext, so its bearer token never crosses a local
// port another process could hold; MCPURL's host is then only a placeholder.
type StreamTunnel interface {
	Tunnel
	DialContext(ctx context.Context, network, addr string) (net.Conn, error)
}

// ErrNoClusterAccess is returned when a Kubernetes-backed operation is requested
// but the bridge was started without a ClusterAccess implementation.
var ErrNoClusterAccess = errors.New("kube-agents-mcp: no Kubernetes cluster access configured")

// noClusterAccess is the ClusterAccess used when none is injected: every
// Kubernetes-backed operation fails with ErrNoClusterAccess, while direct
// MCP URLs and all host-local state keep working.
type noClusterAccess struct{}

func (noClusterAccess) DiscoverDeployments(context.Context, string) ([]DeploymentProfile, error) {
	return nil, ErrNoClusterAccess
}

func (noClusterAccess) PopulateDeploymentCredentials(context.Context, *DeploymentProfile) error {
	return ErrNoClusterAccess
}

func (noClusterAccess) StartGatewayPortForward(context.Context, DeploymentProfile) (Tunnel, error) {
	return nil, ErrNoClusterAccess
}

// ContextProbeFailure is the entry DiscoverDeployments reports for a kubeconfig
// context it could not scan. It describes the context, not a deployment: it
// carries no Name, so UpsertDeployments never saves it, and its StatusMessage
// holds the failure. SyncDiscoveredDeployments keeps (and marks Not Ready) the
// saved profiles of such a context instead of pruning them, and
// FormatDeploymentsMarkdown lists the failure next to the deployment table.
func ContextProbeFailure(kubeContext string, err error) DeploymentProfile {
	return DeploymentProfile{
		KubeContext:      strings.TrimSpace(kubeContext),
		StatusMessage:    strings.TrimSpace(fmt.Sprint(err)),
		LastDiscoveredAt: time.Now().UTC(),
	}
}

// IsContextProbeFailure reports whether p was produced by ContextProbeFailure
// rather than discovered as a deployment.
func (p DeploymentProfile) IsContextProbeFailure() bool {
	return p.Name == "" && p.KubeContext != ""
}

// Deployments returns the non-ContextProbeFailure deployment entries of a
// DiscoverDeployments result.
func Deployments(profiles []DeploymentProfile) []DeploymentProfile {
	var out []DeploymentProfile
	for _, p := range profiles {
		if !p.IsContextProbeFailure() {
			out = append(out, p)
		}
	}
	return out
}

// ProbeFailures returns the ContextProbeFailure entries of a DiscoverDeployments result.
func ProbeFailures(profiles []DeploymentProfile) []DeploymentProfile {
	var failures []DeploymentProfile
	for _, p := range profiles {
		if p.IsContextProbeFailure() {
			failures = append(failures, p)
		}
	}
	return failures
}

// NewDiscoveryError is the error DiscoverDeployments returns when no kubeconfig
// context could be scanned, grouping repeated failure reasons cleanly when many
// contexts fail with the same cause.
func NewDiscoveryError(failures []DeploymentProfile) error {
	if len(failures) == 0 {
		return nil
	}
	if len(failures) == 1 {
		return fmt.Errorf("could not scan any kubeconfig context: %s: %s", failures[0].KubeContext, failures[0].StatusMessage)
	}
	return fmt.Errorf("could not scan any kubeconfig context (%d failed):\n%s", len(failures), formatGroupedProbeFailures(failures))
}

// NewPartialDiscoveryError is the error for a scan in which some kubeconfig contexts were
// scanned cleanly and held no kube-agents deployment, and the others (failures) could not be
// scanned.
func NewPartialDiscoveryError(failures []DeploymentProfile) error {
	if len(failures) == 0 {
		return nil
	}
	if len(failures) == 1 {
		return fmt.Errorf("no kube-agents deployment found in the kubeconfig contexts that were scanned; could not scan %s: %s", failures[0].KubeContext, failures[0].StatusMessage)
	}
	return fmt.Errorf("no kube-agents deployment found in the kubeconfig contexts that were scanned; could not scan %d context(s):\n%s", len(failures), formatGroupedProbeFailures(failures))
}

func formatGroupedProbeFailures(failures []DeploymentProfile) string {
	type group struct {
		reason   string
		contexts []string
	}
	byReason := make(map[string]*group, len(failures))
	var order []*group
	for _, f := range failures {
		reason := strings.TrimSpace(f.StatusMessage)
		if reason == "" {
			reason = "unknown error"
		}
		g, ok := byReason[reason]
		if !ok {
			g = &group{reason: reason}
			byReason[reason] = g
			order = append(order, g)
		}
		g.contexts = append(g.contexts, strings.TrimSpace(f.KubeContext))
	}
	sort.Slice(order, func(i, j int) bool {
		if len(order[i].contexts) != len(order[j].contexts) {
			return len(order[i].contexts) > len(order[j].contexts)
		}
		return order[i].contexts[0] < order[j].contexts[0]
	})
	var lines []string
	shownContexts := 0
	for i, g := range order {
		if i >= maxGroupedFailureLines {
			remaining := len(failures) - shownContexts
			lines = append(lines, fmt.Sprintf("- ... and %d more context(s) across %d additional error group(s)", remaining, len(order)-i))
			break
		}
		shownContexts += len(g.contexts)
		if len(g.contexts) == 1 {
			lines = append(lines, fmt.Sprintf("- %s: %s", g.contexts[0], g.reason))
			continue
		}
		sample := g.contexts
		more := 0
		if len(sample) > maxSampledFailureContexts {
			more = len(sample) - maxSampledFailureContexts
			sample = sample[:maxSampledFailureContexts]
		}
		ctxSummary := strings.Join(sample, ", ")
		if more > 0 {
			ctxSummary += fmt.Sprintf(", +%d more", more)
		}
		lines = append(lines, fmt.Sprintf("- %d contexts (%s): %s", len(g.contexts), ctxSummary, g.reason))
	}
	return strings.Join(lines, "\n")
}
