package taskgate

import (
	"fmt"
	"net/http"
	"regexp"
	"slices"
	"strings"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
)

const (
	// ReasonTaskNamespace is the audit reason of a request that the request rule of a
	// namespace target refuses.
	ReasonTaskNamespace k8sapiproxy.RejectionReason = "caller.task-namespace"

	// messageTaskNamespaceFormat is what the caller reads. Its one value is the namespace
	// of the task, so that the model can correct the call. It holds no text of the request.
	messageTaskNamespaceFormat = "kube-proxy: this task can only get, list and watch namespaced resources in the namespace %q, and read the API discovery paths."
	// messageTaskNamespaceUnknown is what the caller reads when the rule gets no namespace
	// name. It does not show the value that the rule got.
	messageTaskNamespaceUnknown = "kube-proxy: the task credential names no valid namespace, so each request of this task is refused."

	// The details go to the audit record only. Each one names the line of the rule that
	// refused the request.
	detailNamespaceUnknown   = "the task's namespace is empty or not a namespace name, so the request rule refuses each request"
	detailNoClassification   = "the request has no API classification, so the request rule cannot read it"
	detailNotDiscovery       = "a path that is no resource, and is not a GET or a HEAD of a discovery path"
	detailVerb               = "a resource request with a verb that is not get, list or watch"
	detailMethod             = "a resource request with a method that is not GET or HEAD"
	detailNamespace          = "a resource request with another namespace than the task's, or with no namespace"
	detailPathPart           = "a resource request with no resource, or with a path that the path check refuses, such as an empty part or a dot segment"
	detailNamespaceObject    = "a request for the namespace object itself, or for a resource with the name namespaces"
	detailUpgradeSubresource = "a request for the exec, attach, portforward or proxy subresource"

	// The verbs of the classifier that the rule admits. For a path that is no resource,
	// the classifier gives the HTTP method in lower case.
	verbGet   = "get"
	verbList  = "list"
	verbWatch = "watch"
	verbHead  = "head"

	// namespacesResource is the resource of the namespace object. The classifier reads
	// the path segment after it as the namespace of the request.
	namespacesResource = "namespaces"

	// The dot segments of a path. The classifier does not clean a path: it keeps the
	// namespace of the first segments and reads a dot segment as a name.
	pathPartCurrent = "."
	pathPartParent  = ".."

	// The subresources that the proxy's policy names upgradeSubresources: they stream
	// over a protocol upgrade, or reach a pod or a service directly.
	subresourceExec        = "exec"
	subresourceAttach      = "attach"
	subresourcePortForward = "portforward"
	subresourceProxy       = "proxy"

	// discoverySegmentPattern is an API group name or an API version name, in the form
	// of the proxy's policy (discoverySegment in k8sapiproxy). It matches no empty
	// segment and no dot segment.
	discoverySegmentPattern = `[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?`
)

var (
	// resourceReadVerbs are the verbs of a resource request that the rule admits.
	resourceReadVerbs = []string{verbGet, verbList, verbWatch}
	// discoveryReadVerbs are the methods that the rule admits on a discovery path.
	discoveryReadVerbs = []string{verbGet, verbHead}
	// readMethods are the HTTP methods that the rule admits. The classifier gives the
	// verb watch for each method on a path with the watch prefix, and it gives a verb in
	// lower case for a method in another case. So the rule also reads the method.
	readMethods = []string{http.MethodGet, http.MethodHead}
	// upgradeSubresources are the subresources that the rule refuses in each namespace.
	upgradeSubresources = []string{subresourceExec, subresourceAttach, subresourcePortForward, subresourceProxy}

	// discoveryPath matches the closed list of the discovery paths that the rule admits.
	// The list has no health path and no metrics path, which the proxy's policy admits.
	// The policy's matcher is not exported, so the rule has its own list. Each form
	// matches the whole path.
	discoveryPath = regexp.MustCompile(`\A(?:` + strings.Join([]string{
		`/api`,
		`/api/` + discoverySegmentPattern,
		`/apis`,
		`/apis/` + discoverySegmentPattern,
		`/apis/` + discoverySegmentPattern + `/` + discoverySegmentPattern,
		`/version`,
		`/openapi/v2`,
		`/openapi/v3`,
		`/openapi/v3(?:/` + discoverySegmentPattern + `)+`,
	}, `|`) + `)\z`)
)

// leavesItsPath says if part is a path part that can leave the namespace of a request: an
// empty part or a dot segment.
func leavesItsPath(part string) bool {
	return part == "" || part == pathPartCurrent || part == pathPartParent
}

// refuseNamespaceRequest builds the request rule's refusal. detail goes to the audit record.
func refuseNamespaceRequest(message, detail string) error {
	return &refusal{
		authz:  &k8sapiproxy.AuthorizeError{Reason: ReasonTaskNamespace, Message: message},
		detail: bound(detail),
	}
}

// checkNamespaceRequest holds a request to the request rule of a namespace target: row 4
// of docs/designs/profile-namespace-bound.md, section "The request rule". namespace is the
// namespace of the task. The gate calls it for a credential whose target has a namespace,
// after the checks of the credential and of the cluster.
//
// A resource request passes only with the verb get, list or watch and with exactly the
// namespace of the task. So a request with another namespace or with no namespace is
// refused, and each write is refused, also a write with a dry run. The rule has no list
// of resources. A path that is no resource passes only as a GET or a HEAD of a path in
// discoveryPath.
//
// The rule refuses five things that the compare of the namespace does not catch:
//   - A request with no resource, or with an empty part or a dot segment after its
//     namespace. The classifier gives the namespace of the first segments for a path
//     such as /api/v1/namespaces/<namespace>/pods/../../<other>/secrets. The proxy's
//     handler refuses such a path before the gate; the rule does not depend on that.
//     For the same reason the rule gives the decoded path of the request to the
//     proxy's path check (k8sapiproxy.ValidateURLPath) and refuses what it refuses.
//   - A request with no API classification, and each request when namespace is empty or
//     not a namespace name.
//   - A request with a method that is not GET or HEAD, or with no request. The classifier
//     gives the verb watch for a DELETE of a path with the watch prefix.
//   - A request for the resource namespaces, in each API group, compared without case.
//     For the path of a namespace object, the classifier gives the name of the object as
//     the namespace, so the compare alone admits a read of the task's own namespace
//     object.
//   - A request for the exec, attach, portforward or proxy subresource, compared without
//     case. The classifier gives the verb get for a GET of one. The proxy's policy
//     admits them in one configuration of its read-write mode.
//
// Each other subresource passes as a read, also the log subresource of pods.
func checkNamespaceRequest(attrs k8sapiproxy.AuthorizeAttributes, namespace string) error {
	if !namespaceName.MatchString(namespace) {
		return refuseNamespaceRequest(messageTaskNamespaceUnknown, detailNamespaceUnknown)
	}
	message := fmt.Sprintf(messageTaskNamespaceFormat, namespace)
	info := attrs.RequestInfo
	if info == nil {
		return refuseNamespaceRequest(message, detailNoClassification)
	}
	readMethod := attrs.Request != nil && slices.Contains(readMethods, attrs.Request.Method)
	if !info.IsResourceRequest {
		if !slices.Contains(discoveryReadVerbs, info.Verb) || !readMethod || !discoveryPath.MatchString(info.Path) {
			return refuseNamespaceRequest(message, detailNotDiscovery)
		}
		return nil
	}
	if !slices.Contains(resourceReadVerbs, info.Verb) {
		return refuseNamespaceRequest(message, detailVerb)
	}
	if !readMethod {
		return refuseNamespaceRequest(message, detailMethod)
	}
	if info.Namespace != namespace {
		return refuseNamespaceRequest(message, detailNamespace)
	}
	if info.Resource == "" || slices.ContainsFunc(info.Parts, leavesItsPath) || k8sapiproxy.ValidateURLPath(info.Path, "") != nil {
		return refuseNamespaceRequest(message, detailPathPart)
	}
	if strings.EqualFold(info.Resource, namespacesResource) {
		return refuseNamespaceRequest(message, detailNamespaceObject)
	}
	if slices.Contains(upgradeSubresources, strings.ToLower(info.Subresource)) {
		return refuseNamespaceRequest(message, detailUpgradeSubresource)
	}
	return nil
}
