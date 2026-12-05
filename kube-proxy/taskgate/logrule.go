package taskgate

import (
	"regexp"
	"strings"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
)

const (
	// PlatformNamespaceEnv names the platform namespace, the one the operator renders the
	// agent in: the broker's PLATFORM_NAMESPACE_ENV. Read only when the identity map names
	// a worker. Unset, blank or not a namespace name, the gate cannot name the platform
	// namespace and refuses every worker log read, as the broker does.
	PlatformNamespaceEnv = "KUBE_DEFAULT_NAMESPACE"

	// ReasonProfileLogRead is the audit reason of a worker's container log read that the
	// log read rule refuses. It is the broker's rule id (RULE_PROFILE_LOG_READ).
	ReasonProfileLogRead k8sapiproxy.RejectionReason = "caller.profile-log-read"

	// messageLogNamespace and messageLogNamespacesUnknown are what the caller reads: the
	// broker's two refusals of a `kubectl logs`, for a request at the proxy.
	messageLogNamespace         = "kube-proxy: a container log read in the profile namespace or the platform namespace is refused for a profile task."
	messageLogNamespacesUnknown = "kube-proxy: a profile task's container log read leaves out the profile namespace and the platform namespace, and the proxy can't name those namespaces on this install."

	// A container log is read through the log subresource of pods, in the core API group.
	coreAPIGroup   = ""
	podsResource   = "pods"
	logSubresource = "log"

	// A ServiceAccount username is system:serviceaccount:<namespace>:<name>.
	serviceAccountUserSeparator = ":"
	serviceAccountUserParts     = 4
	serviceAccountNamespacePart = 2

	// noPlatformNamespaceWarning is logged once at startup when the identity map names
	// workers and the platform namespace is not set.
	noPlatformNamespaceWarning = "the profile identity map names workers but the platform namespace is not set; every worker log read is refused"
)

// namespaceName matches a namespace name as the broker reads one (credential_proxy.py's
// NAMESPACE_NAME_RE): a DNS-1123 label.
var namespaceName = regexp.MustCompile(`\A[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\z`)

// ParsePlatformNamespace reads the platform namespace: raw without surrounding space when
// it is a namespace name, and "" otherwise.
func ParsePlatformNamespace(raw string) string {
	return namespaceOrNone(strings.TrimSpace(raw))
}

// namespaceOrNone is name when it is a namespace name, and "" otherwise.
func namespaceOrNone(name string) string {
	if !namespaceName.MatchString(name) {
		return ""
	}
	return name
}

// workerNamespace is the profile namespace of a worker: the namespace of its
// ServiceAccount username, or "" when username is not a ServiceAccount's or names no
// namespace.
func workerNamespace(username string) string {
	if !serviceAccountUser.MatchString(username) {
		return ""
	}
	parts := strings.Split(username, serviceAccountUserSeparator)
	if len(parts) != serviceAccountUserParts {
		return ""
	}
	return namespaceOrNone(parts[serviceAccountNamespacePart])
}

// refuseLogRead builds the log read rule's refusal. detail goes to the audit record.
func refuseLogRead(message, detail string) error {
	return &refusal{
		authz:  &k8sapiproxy.AuthorizeError{Reason: ReasonProfileLogRead, Message: message},
		detail: bound(detail),
	}
}

// checkLogRead holds a worker's request to the log read rule: a log read by the profile
// role does not return the container logs of the profile namespace or of the platform
// namespace. The broker holds a worker's `kubectl logs` to the same rule
// (task_confinement.py's check_log_namespaces); here the read is a request for the log
// subresource of pods. The resource and the subresource are compared without case.
//
// The profile namespace is the namespace of the worker's ServiceAccount, and the platform
// namespace is platform. When the gate cannot name both, it refuses each log read. A log
// request whose namespace is empty or not a namespace name is refused, as the broker
// refuses --all-namespaces. Each other request passes.
func checkLogRead(attrs k8sapiproxy.AuthorizeAttributes, platform string) error {
	info := attrs.RequestInfo
	if info == nil {
		return refuseLogRead(messageLogNamespacesUnknown, "the request has no API classification, so the log read rule cannot read it")
	}
	if !info.IsResourceRequest || info.APIGroup != coreAPIGroup ||
		!strings.EqualFold(info.Resource, podsResource) || !strings.EqualFold(info.Subresource, logSubresource) {
		return nil
	}
	profile := workerNamespace(attrs.Caller.Username)
	if profile == "" || platform == "" {
		return refuseLogRead(messageLogNamespacesUnknown, "a log read, and this proxy cannot name the profile namespace and the platform namespace")
	}
	if !namespaceName.MatchString(info.Namespace) {
		return refuseLogRead(messageLogNamespace, "a log read whose namespace is empty or not a namespace name")
	}
	if info.Namespace == profile || info.Namespace == platform {
		return refuseLogRead(messageLogNamespace, "a log read in the profile namespace or the platform namespace")
	}
	return nil
}
