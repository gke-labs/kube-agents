package taskgate

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
)

const (
	// testTaskNamespace is the namespace of the task in these tests.
	testTaskNamespace = "team-a"

	// The reason and the two texts are written out here, so that a change of a constant
	// of the rule makes a test fail.
	testReasonTaskNamespace  = "caller.task-namespace"
	testTaskNamespaceMessage = `kube-proxy: this task can only get, list and watch namespaced resources in the namespace "team-a", and read the API discovery paths.`
	testNoNamespaceMessage   = "kube-proxy: the task credential names no valid namespace, so each request of this task is refused."

	testTeamPods       = "/api/v1/namespaces/team-a/pods"
	testTeamPod        = "/api/v1/namespaces/team-a/pods/web-0"
	testTeamConfigMaps = "/api/v1/namespaces/team-a/configmaps"
	testTeamConfigMap  = "/api/v1/namespaces/team-a/configmaps/settings"
	testTeamNamespace  = "/api/v1/namespaces/team-a"
	testNodes          = "/api/v1/nodes"
	testDryRunAll      = "?dryRun=All"
)

// namespaceRuleRequest is one request of a table: an HTTP method and an API path.
type namespaceRuleRequest struct {
	method string
	path   string
}

// namespaceRuleAttrs is a request with the method and the API path apiPath, classified as
// the proxy's handler classifies it.
func namespaceRuleAttrs(t *testing.T, method, apiPath string) k8sapiproxy.AuthorizeAttributes {
	t.Helper()
	info, err := k8sapiproxy.NewRequestInfoFactory().NewRequestInfo(httptest.NewRequest(method, apiPath, nil))
	if err != nil {
		t.Fatalf("the classifier refuses %s %s: %v", method, apiPath, err)
	}
	return k8sapiproxy.AuthorizeAttributes{
		Request:     httptest.NewRequest(method, "/clusters/"+testClusterID+apiPath, nil),
		Caller:      &k8sapiproxy.CallerIdentity{Username: testWorker, Extra: testExtra()},
		ClusterID:   testClusterID,
		RequestInfo: info,
	}
}

// assertNamespaceRefused checks that err is the request rule's refusal with the message
// message, and that the line of the rule with the audit detail detail refused it.
func assertNamespaceRefused(t *testing.T, err error, message, detail string) {
	t.Helper()
	var authz *k8sapiproxy.AuthorizeError
	if !errors.As(err, &authz) || authz == nil {
		t.Fatalf("err = %v, want a refusal wrapping an AuthorizeError", err)
	}
	if authz.Reason != testReasonTaskNamespace || authz.Message != message {
		t.Errorf("refusal = (%q, %q), want (%q, %q)", authz.Reason, authz.Message, testReasonTaskNamespace, message)
	}
	if err.Error() != detail {
		t.Errorf("detail = %q, want %q", err.Error(), detail)
	}
	if len(err.Error()) > detailLimit {
		t.Errorf("detail is %d bytes, want at most %d", len(err.Error()), detailLimit)
	}
}

// Row 1 of the rule's table. This catches a rule that refuses a read that the design
// admits: a rule with a list of resources or of API groups, a rule that refuses HEAD or a
// watch, and a rule that refuses each subresource, also the log subresource of pods.
func TestNamespaceRuleAdmitsAReadInTheTaskNamespace(t *testing.T) {
	for name, c := range map[string]namespaceRuleRequest{
		"a pod list":                           {http.MethodGet, testTeamPods},
		"a pod read":                           {http.MethodGet, testTeamPod},
		"a HEAD of a pod, which is a get":      {http.MethodHead, testTeamPod},
		"a HEAD of a list":                     {http.MethodHead, testTeamPods},
		"a list with a selector":               {http.MethodGet, testTeamPods + "?labelSelector=app%3Dweb&limit=500"},
		"a watch by the query":                 {http.MethodGet, testTeamPods + "?watch=true"},
		"a watch by the path":                  {http.MethodGet, "/api/v1/watch/namespaces/team-a/pods"},
		"a ConfigMap read":                     {http.MethodGet, testTeamConfigMap},
		"a Secret list":                        {http.MethodGet, "/api/v1/namespaces/team-a/secrets"},
		"an event list":                        {http.MethodGet, "/apis/events.k8s.io/v1/namespaces/team-a/events"},
		"a Deployment read":                    {http.MethodGet, "/apis/apps/v1/namespaces/team-a/deployments/web"},
		"a custom kind":                        {http.MethodGet, "/apis/example.com/v1alpha1/namespaces/team-a/widgets"},
		"the pod metrics of the namespace":     {http.MethodGet, "/apis/metrics.k8s.io/v1beta1/namespaces/team-a/pods"},
		"a log read":                           {http.MethodGet, testTeamPod + "/log"},
		"a log follow":                         {http.MethodGet, testTeamPod + "/log?follow=true"},
		"the status subresource of a pod":      {http.MethodGet, testTeamPod + "/status"},
		"the scale subresource":                {http.MethodGet, "/apis/apps/v1/namespaces/team-a/deployments/web/scale"},
		"a pod with the name of a subresource": {http.MethodGet, testTeamPods + "/exec"},
	} {
		t.Run(name, func(t *testing.T) {
			attrs := namespaceRuleAttrs(t, c.method, c.path)
			if info := attrs.RequestInfo; !info.IsResourceRequest || info.Namespace != testTaskNamespace {
				t.Fatalf("the classifier gives resource=%v namespace=%q, want a resource request in %q", info.IsResourceRequest, info.Namespace, testTaskNamespace)
			}
			if err := checkNamespaceRequest(attrs, testTaskNamespace); err != nil {
				t.Errorf("refused: %v", err)
			}
		})
	}
}

// Row 2 of the rule's table. This catches a rule with no compare of the namespace, a
// compare without case, and a compare of a prefix or of a part of the name.
func TestNamespaceRuleRefusesAnotherNamespace(t *testing.T) {
	for name, c := range map[string]namespaceRuleRequest{
		"another namespace":                        {http.MethodGet, "/api/v1/namespaces/team-b/pods"},
		"the platform namespace":                   {http.MethodGet, "/api/v1/namespaces/kubeagents-system/pods"},
		"a Secret of kube-system":                  {http.MethodGet, "/api/v1/namespaces/kube-system/secrets/sa-key"},
		"a name that starts with the task's":       {http.MethodGet, "/api/v1/namespaces/team-a-2/pods"},
		"a name that the task's starts with":       {http.MethodGet, "/api/v1/namespaces/team/pods"},
		"a name that ends with the task's":         {http.MethodGet, "/api/v1/namespaces/x-team-a/pods"},
		"a name that differs only by case":         {http.MethodGet, "/api/v1/namespaces/Team-A/pods"},
		"a log read in another namespace":          {http.MethodGet, "/api/v1/namespaces/team-b/pods/web-0/log"},
		"a watch by the path in another namespace": {http.MethodGet, "/api/v1/watch/namespaces/team-b/pods"},
		"a custom kind in another namespace":       {http.MethodGet, "/apis/example.com/v1alpha1/namespaces/team-b/widgets"},
		"the task's namespace as a pod name":       {http.MethodGet, "/api/v1/namespaces/team-b/pods/team-a"},
		"another namespace object":                 {http.MethodGet, "/api/v1/namespaces/team-b"},
	} {
		t.Run(name, func(t *testing.T) {
			attrs := namespaceRuleAttrs(t, c.method, c.path)
			if info := attrs.RequestInfo; !info.IsResourceRequest || info.Namespace == "" {
				t.Fatalf("the classifier gives resource=%v namespace=%q, want a resource request with a namespace", info.IsResourceRequest, info.Namespace)
			}
			assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailNamespace)
		})
	}
}

// Row 3 of the rule's table. Each of these classifies as a resource request with an empty
// namespace: a list across namespaces, and a read of a cluster-scoped kind. This catches a
// rule that compares the namespace only when the request has one.
func TestNamespaceRuleRefusesARequestWithNoNamespace(t *testing.T) {
	for name, c := range map[string]namespaceRuleRequest{
		"a pod list across namespaces":            {http.MethodGet, "/api/v1/pods"},
		"a Deployment list across namespaces":     {http.MethodGet, "/apis/apps/v1/deployments"},
		"a Secret list across namespaces":         {http.MethodGet, "/api/v1/secrets"},
		"a watch by the path across namespaces":   {http.MethodGet, "/api/v1/watch/pods"},
		"the node list":                           {http.MethodGet, testNodes},
		"a node read":                             {http.MethodGet, testNodes + "/node-1"},
		"a node with the task's namespace name":   {http.MethodGet, testNodes + "/team-a"},
		"the list of namespaces":                  {http.MethodGet, "/api/v1/namespaces"},
		"the list of namespaces, with a slash":    {http.MethodGet, "/api/v1/namespaces/"},
		"a watch of the namespaces":               {http.MethodGet, "/api/v1/namespaces?watch=true"},
		"a HEAD of the list of namespaces":        {http.MethodHead, "/api/v1/namespaces"},
		"the ClusterRole list":                    {http.MethodGet, "/apis/rbac.authorization.k8s.io/v1/clusterroles"},
		"a custom cluster-scoped kind":            {http.MethodGet, "/apis/example.com/v1alpha1/fleets/team-a"},
		"the node metrics":                        {http.MethodGet, "/apis/metrics.k8s.io/v1beta1/nodes"},
		"the segment namespaces in another case":  {http.MethodGet, "/api/v1/Namespaces/team-a/pods"},
		"a path with dot segments to the metrics": {http.MethodGet, "/api/v1/../../metrics"},
	} {
		t.Run(name, func(t *testing.T) {
			attrs := namespaceRuleAttrs(t, c.method, c.path)
			if info := attrs.RequestInfo; !info.IsResourceRequest || info.Namespace != "" {
				t.Fatalf("the classifier gives resource=%v namespace=%q, want a resource request with no namespace", info.IsResourceRequest, info.Namespace)
			}
			assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailNamespace)
		})
	}
}

// The point that the design leaves to the build: a read of the namespace object. For its
// path the classifier gives the name of the object as the namespace of the request. This
// catches a rule that only compares the namespace: that rule admits a read of the task's
// own namespace object, and a read of a cluster-scoped custom kind with the plural
// namespaces.
func TestNamespaceRuleRefusesTheNamespaceObject(t *testing.T) {
	for name, c := range map[string]namespaceRuleRequest{
		"the task's namespace object":                 {http.MethodGet, testTeamNamespace},
		"a HEAD of it":                                {http.MethodHead, testTeamNamespace},
		"the same with a slash at the end":            {http.MethodGet, testTeamNamespace + "/"},
		"its status subresource":                      {http.MethodGet, testTeamNamespace + "/status"},
		"its finalize subresource":                    {http.MethodGet, testTeamNamespace + "/finalize"},
		"a watch of it by the path":                   {http.MethodGet, "/api/v1/watch/namespaces/team-a"},
		"a custom kind with the plural namespaces":    {http.MethodGet, "/apis/example.com/v1alpha1/namespaces/team-a"},
		"the resource namespaces in the namespace":    {http.MethodGet, testTeamNamespace + "/namespaces"},
		"the resource namespaces, and a name":         {http.MethodGet, testTeamNamespace + "/namespaces/team-b"},
		"the resource namespaces in another case":     {http.MethodGet, testTeamNamespace + "/Namespaces/team-b"},
		"the resource namespaces, with a subresource": {http.MethodGet, testTeamNamespace + "/namespaces/team-b/status"},
	} {
		t.Run(name, func(t *testing.T) {
			attrs := namespaceRuleAttrs(t, c.method, c.path)
			info := attrs.RequestInfo
			if !info.IsResourceRequest || info.Namespace != testTaskNamespace || !strings.EqualFold(info.Resource, "namespaces") {
				t.Fatalf("the classifier gives resource=%v namespace=%q resource name=%q, want the resource namespaces with the namespace %q",
					info.IsResourceRequest, info.Namespace, info.Resource, testTaskNamespace)
			}
			assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailNamespaceObject)
		})
	}
}

// Row 4 of the rule's table: each verb but get, list and watch is refused in the task's
// namespace, also a write with a dry run. verb is what the classifier gives. This catches a
// rule that admits a verb outside the three, and a rule that reads the dry run of the
// query, as the proxy's mode does.
func TestNamespaceRuleRefusesEachVerbButGetListAndWatch(t *testing.T) {
	for name, c := range map[string]struct {
		request namespaceRuleRequest
		verb    string
	}{
		"create":                           {namespaceRuleRequest{http.MethodPost, testTeamConfigMaps}, "create"},
		"update":                           {namespaceRuleRequest{http.MethodPut, testTeamConfigMap}, "update"},
		"patch":                            {namespaceRuleRequest{http.MethodPatch, testTeamConfigMap}, "patch"},
		"delete":                           {namespaceRuleRequest{http.MethodDelete, testTeamConfigMap}, "delete"},
		"deletecollection":                 {namespaceRuleRequest{http.MethodDelete, testTeamConfigMaps}, "deletecollection"},
		"create with a dry run":            {namespaceRuleRequest{http.MethodPost, testTeamConfigMaps + testDryRunAll}, "create"},
		"update with a dry run":            {namespaceRuleRequest{http.MethodPut, testTeamConfigMap + testDryRunAll}, "update"},
		"patch with a dry run":             {namespaceRuleRequest{http.MethodPatch, testTeamConfigMap + testDryRunAll}, "patch"},
		"delete with a dry run":            {namespaceRuleRequest{http.MethodDelete, testTeamConfigMap + testDryRunAll}, "delete"},
		"deletecollection with a dry run":  {namespaceRuleRequest{http.MethodDelete, testTeamConfigMaps + testDryRunAll}, "deletecollection"},
		"a create of the exec subresource": {namespaceRuleRequest{http.MethodPost, testTeamPod + "/exec?command=id"}, "create"},
		"a create of an eviction":          {namespaceRuleRequest{http.MethodPost, testTeamPod + "/eviction"}, "create"},
		"the proxy verb of the path":       {namespaceRuleRequest{http.MethodGet, "/api/v1/proxy/namespaces/team-a/pods/web-0"}, "proxy"},
		"a method with no verb":            {namespaceRuleRequest{http.MethodOptions, testTeamPods}, ""},
	} {
		t.Run(name, func(t *testing.T) {
			attrs := namespaceRuleAttrs(t, c.request.method, c.request.path)
			if info := attrs.RequestInfo; !info.IsResourceRequest || info.Namespace != testTaskNamespace || info.Verb != c.verb {
				t.Fatalf("the classifier gives resource=%v namespace=%q verb=%q, want the verb %q in %q",
					info.IsResourceRequest, info.Namespace, info.Verb, c.verb, testTaskNamespace)
			}
			assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailVerb)
		})
	}
}

// The verb is compared exactly. The classifier gives a verb in lower case with no space.
// This catches a rule that trims the verb or compares it without case, for a resource
// request and for a discovery path.
func TestNamespaceRuleRefusesAVerbInAnotherForm(t *testing.T) {
	for _, verb := range []string{"GET", "Get", "LIST", "Watch", " get", "get ", " list ", "get\n", "get,create", ""} {
		attrs := namespaceRuleAttrs(t, http.MethodGet, testTeamPods)
		attrs.RequestInfo.Verb = verb
		assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailVerb)
	}
	for _, verb := range []string{"GET", "HEAD", "Head", " get", "head ", "list", "watch", ""} {
		attrs := namespaceRuleAttrs(t, http.MethodGet, "/api")
		attrs.RequestInfo.Verb = verb
		assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailNotDiscovery)
	}
}

// The second point that the design leaves to the build: the subresources. A GET of exec,
// attach, portforward or proxy classifies with the verb get, in the task's namespace. This
// catches a rule that passes them to the proxy's policy, which refuses them only in some
// of its modes, and a compare with case.
func TestNamespaceRuleRefusesTheUpgradeSubresources(t *testing.T) {
	for name, c := range map[string]namespaceRuleRequest{
		"exec":                        {http.MethodGet, testTeamPod + "/exec?command=id&stdout=true"},
		"attach":                      {http.MethodGet, testTeamPod + "/attach"},
		"portforward":                 {http.MethodGet, testTeamPod + "/portforward"},
		"the proxy of a pod":          {http.MethodGet, testTeamPod + "/proxy"},
		"a path below a pod's proxy":  {http.MethodGet, testTeamPod + "/proxy/metrics"},
		"the proxy of a service":      {http.MethodGet, "/api/v1/namespaces/team-a/services/web:80/proxy/admin"},
		"a HEAD of a service's proxy": {http.MethodHead, "/api/v1/namespaces/team-a/services/web/proxy"},
		"exec in another case":        {http.MethodGet, testTeamPod + "/Exec"},
		"proxy in upper case":         {http.MethodGet, testTeamPod + "/PROXY"},
		"exec of a custom kind":       {http.MethodGet, "/apis/example.com/v1alpha1/namespaces/team-a/widgets/w/exec"},
	} {
		t.Run(name, func(t *testing.T) {
			attrs := namespaceRuleAttrs(t, c.method, c.path)
			if info := attrs.RequestInfo; !info.IsResourceRequest || info.Namespace != testTaskNamespace || info.Verb != "get" || info.Subresource == "" {
				t.Fatalf("the classifier gives resource=%v namespace=%q verb=%q subresource=%q, want a get of a subresource in %q",
					info.IsResourceRequest, info.Namespace, info.Verb, info.Subresource, testTaskNamespace)
			}
			assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailUpgradeSubresource)
		})
	}
}

// Row 5 of the rule's table, the part that passes: GET and HEAD on each discovery path of
// the table. Each classifies as a path that is no resource. This catches a list that has
// lost a path that kubectl needs, and a rule that admits a method other than GET and HEAD
// on a discovery path.
func TestNamespaceRuleAdmitsOnlyGetAndHeadOnTheDiscoveryPaths(t *testing.T) {
	for _, path := range []string{
		"/api",
		"/api/v1",
		"/apis",
		"/apis/apps",
		"/apis/apps/v1",
		"/apis/apiextensions.k8s.io",
		"/apis/apiextensions.k8s.io/v1",
		"/apis/metrics.k8s.io/v1beta1",
		"/version",
		"/openapi/v2",
		"/openapi/v3",
		"/openapi/v3/api",
		"/openapi/v3/api/v1",
		"/openapi/v3/apis/apps/v1",
		"/openapi/v3/apis/example.com/v1alpha1",
		"/api?timeout=32s",
		"/openapi/v3/apis/apps/v1?hash=0123ABCD&timeout=32s",
	} {
		for _, method := range []string{http.MethodGet, http.MethodHead} {
			attrs := namespaceRuleAttrs(t, method, path)
			if attrs.RequestInfo.IsResourceRequest {
				t.Fatalf("the classifier gives a resource request for %s", path)
			}
			if err := checkNamespaceRequest(attrs, testTaskNamespace); err != nil {
				t.Errorf("%s %s is refused: %v", method, path, err)
			}
		}
		for _, method := range []string{http.MethodPost, http.MethodPut, http.MethodPatch, http.MethodDelete, http.MethodOptions} {
			attrs := namespaceRuleAttrs(t, method, path)
			if attrs.RequestInfo.IsResourceRequest {
				t.Fatalf("the classifier gives a resource request for %s", path)
			}
			assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailNotDiscovery)
		}
	}
}

// Row 5 of the rule's table, the part that is refused: each other path that is no
// resource, with GET and with HEAD. This catches a list that has a health path or the
// metrics path, as the list of the proxy's policy has, a match of a prefix, a match with
// no anchor at the end, and a segment pattern that matches a dot segment or an empty
// segment.
func TestNamespaceRuleRefusesEachOtherPathThatIsNoResource(t *testing.T) {
	for name, path := range map[string]string{
		"the metrics":                              "/metrics",
		"the health":                               "/healthz",
		"the liveness":                             "/livez",
		"the readiness":                            "/readyz",
		"one health check":                         "/healthz/etcd",
		"one liveness check":                       "/livez/ping",
		"the readiness with a query":               "/readyz?verbose",
		"the root":                                 "/",
		"the logs":                                 "/logs",
		"the profiler":                             "/debug/pprof",
		"the keys of the issuer":                   "/openid/v1/jwks",
		"the issuer's configuration":               "/.well-known/openid-configuration",
		"the core API with a slash at the end":     "/api/",
		"a version with a slash at the end":        "/api/v1/",
		"a group version with a slash at the end":  "/apis/apps/v1/",
		"a dot segment after apis":                 "/apis/..",
		"a dot segment and a slash after apis":     "/apis/../",
		"two dot segments after apis":              "/apis/../..",
		"a dot segment as the version":             "/apis/apps/.",
		"a group in upper case":                    "/apis/Apps",
		"the core API in upper case":               "/API",
		"the version path in upper case":           "/Version",
		"a path below the version":                 "/version/x",
		"a path that starts with the version":      "/versionx",
		"a path that starts with apis":             "/apisx",
		"the OpenAPI root":                         "/openapi",
		"an OpenAPI version that is not listed":    "/openapi/v1",
		"a path below OpenAPI v2":                  "/openapi/v2/api",
		"a path that starts with OpenAPI v3":       "/openapi/v3x",
		"OpenAPI v3 with a slash at the end":       "/openapi/v3/",
		"a slash at the end below OpenAPI v3":      "/openapi/v3/apis/apps/v1/",
		"dot segments below OpenAPI v3":            "/openapi/v3/../../api/v1/nodes",
		"one dot segment below OpenAPI v3":         "/openapi/v3/./api",
		"a segment with a leading dot below it":    "/openapi/v3/.well-known/openid-configuration",
		"a segment in upper case below OpenAPI v3": "/openapi/v3/APIS",
		"a discovery path below another path":      "/x/api/v1",
	} {
		t.Run(name, func(t *testing.T) {
			for _, method := range []string{http.MethodGet, http.MethodHead} {
				attrs := namespaceRuleAttrs(t, method, path)
				if attrs.RequestInfo.IsResourceRequest {
					t.Fatalf("the classifier gives a resource request for %s", path)
				}
				assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailNotDiscovery)
			}
		})
	}
}

// A request with no API classification is refused, as checkLogRead refuses it. This
// catches a rule that passes a request that it cannot read, and a rule that reads a nil
// classification.
func TestNamespaceRuleRefusesARequestWithNoClassification(t *testing.T) {
	attrs := namespaceRuleAttrs(t, http.MethodGet, testTeamPods)
	attrs.RequestInfo = nil
	assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailNoClassification)
	assertNamespaceRefused(t, checkNamespaceRequest(k8sapiproxy.AuthorizeAttributes{}, testTaskNamespace), testTaskNamespaceMessage, detailNoClassification)
}

// A task namespace that is empty or not a namespace name refuses each request. This
// catches a rule that compares an empty task namespace with the empty namespace of a
// cluster-scoped request and admits it, a rule that trims the task namespace, and a rule
// that passes discovery before it reads the task namespace. The message does not show the
// value.
func TestNamespaceRuleRefusesEachRequestWithoutANamespaceName(t *testing.T) {
	requests := map[string]namespaceRuleRequest{
		"a pod list in the task's namespace": {http.MethodGet, testTeamPods},
		"a cluster-scoped list":              {http.MethodGet, testNodes},
		"a list across namespaces":           {http.MethodGet, "/api/v1/pods"},
		"a discovery path":                   {http.MethodGet, "/api"},
		"a write":                            {http.MethodPost, testTeamConfigMaps},
		"a health path":                      {http.MethodGet, "/healthz"},
	}
	for _, namespace := range []string{
		"", " ", testTaskNamespace + " ", " " + testTaskNamespace, testTaskNamespace + "\n", "Team-A", "TEAM-A", "team_a", "team.a",
		"-team-a", "team-a-", "team-a,team-b", "team-a/pods", "*", strings.Repeat("a", 64),
	} {
		for name, c := range requests {
			err := checkNamespaceRequest(namespaceRuleAttrs(t, c.method, c.path), namespace)
			assertNamespaceRefused(t, err, testNoNamespaceMessage, detailNamespaceUnknown)
			if t.Failed() {
				t.Fatalf("the task namespace %q, %s", namespace, name)
			}
		}
		// A request whose namespace is the same text as the task namespace is refused too.
		attrs := namespaceRuleAttrs(t, http.MethodGet, testTeamPods)
		attrs.RequestInfo.Namespace = namespace
		assertNamespaceRefused(t, checkNamespaceRequest(attrs, namespace), testNoNamespaceMessage, detailNamespaceUnknown)
		attrs.RequestInfo = nil
		assertNamespaceRefused(t, checkNamespaceRequest(attrs, namespace), testNoNamespaceMessage, detailNamespaceUnknown)
	}
}

// The text of a refusal: the rule id, and one message that names the task's namespace and
// holds no text of the request. This catches a message with a fixed namespace, a message
// with the namespace or the path of the request, and a rule that refuses a namespace name
// of the longest length or of one character.
func TestNamespaceRuleRefusalNamesTheTaskNamespace(t *testing.T) {
	longest := strings.Repeat("a", 63)
	for namespace, message := range map[string]string{
		testTaskNamespace: testTaskNamespaceMessage,
		"payments":        `kube-proxy: this task can only get, list and watch namespaced resources in the namespace "payments", and read the API discovery paths.`,
		"0":               `kube-proxy: this task can only get, list and watch namespaced resources in the namespace "0", and read the API discovery paths.`,
		longest:           `kube-proxy: this task can only get, list and watch namespaced resources in the namespace "` + longest + `", and read the API discovery paths.`,
	} {
		err := checkNamespaceRequest(namespaceRuleAttrs(t, http.MethodGet, "/api/v1/namespaces/kube-system/secrets/sa-key"), namespace)
		assertNamespaceRefused(t, err, message, detailNamespace)
		var authz *k8sapiproxy.AuthorizeError
		if !errors.As(err, &authz) {
			t.Fatalf("err = %v, want one wrapping an AuthorizeError", err)
		}
		for _, text := range []string{authz.Message, err.Error()} {
			if strings.Contains(text, "kube-system") || strings.Contains(text, "sa-key") {
				t.Errorf("the refusal %q holds text of the request", text)
			}
		}
		if err := checkNamespaceRequest(namespaceRuleAttrs(t, http.MethodGet, "/api/v1/namespaces/"+namespace+"/pods"), namespace); err != nil {
			t.Errorf("a pod list in the task namespace %q is refused: %v", namespace, err)
		}
	}
}

// The classifier gives the verb watch for each method on a path with the watch prefix.
// So the verb line alone admits a DELETE of such a path in the task's namespace. This
// catches a rule that reads the verb and not the method.
func TestNamespaceRuleRefusesAWriteMethodOnAWatchPath(t *testing.T) {
	const watchTeamPods = "/api/v1/watch/namespaces/team-a/pods"
	for _, method := range []string{http.MethodDelete, http.MethodPost, http.MethodPut, http.MethodPatch, http.MethodOptions} {
		t.Run(method, func(t *testing.T) {
			attrs := namespaceRuleAttrs(t, method, watchTeamPods)
			if info := attrs.RequestInfo; !info.IsResourceRequest || info.Namespace != testTaskNamespace || info.Verb != "watch" {
				t.Fatalf("the classifier gives resource=%v namespace=%q verb=%q, want the verb watch in %q",
					info.IsResourceRequest, info.Namespace, info.Verb, testTaskNamespace)
			}
			assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailMethod)
		})
	}
	// Control: the GET of the same path is a watch, and the rule admits it.
	if err := checkNamespaceRequest(namespaceRuleAttrs(t, http.MethodGet, watchTeamPods), testTaskNamespace); err != nil {
		t.Errorf("a GET of the watch path in the task namespace is refused: %v", err)
	}
}

// The method is compared exactly, and a request with no method is refused. This catches a
// rule that takes the method from the classifier, which gives it in lower case, and a
// rule that admits attributes with no request.
func TestNamespaceRuleRefusesAMethodInAnotherFormAndNoRequest(t *testing.T) {
	for _, method := range []string{"get", "Get", "head", "hEAD"} {
		t.Run("a discovery path with the method "+method, func(t *testing.T) {
			attrs := namespaceRuleAttrs(t, method, "/api")
			assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailNotDiscovery)
		})
	}
	t.Run("a resource request with no request", func(t *testing.T) {
		attrs := namespaceRuleAttrs(t, http.MethodGet, testTeamPods)
		attrs.Request = nil
		assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailMethod)
	})
	t.Run("a discovery path with no request", func(t *testing.T) {
		attrs := namespaceRuleAttrs(t, http.MethodGet, "/api")
		attrs.Request = nil
		assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailNotDiscovery)
	})
}

// The classifier does not clean a path. It gives the namespace of the first segments, and
// it reads a dot segment or an empty segment as a name. This catches a rule that admits a
// path that starts in the task's namespace and then leaves it. The proxy's handler
// refuses such a path before the gate, and the rule does not depend on that.
func TestNamespaceRuleRefusesAPathThatLeavesTheTaskNamespace(t *testing.T) {
	for name, path := range map[string]string{
		"dot segments after a resource":      "/api/v1/namespaces/team-a/pods/../../kube-system/secrets",
		"a dot segment after the namespace":  "/api/v1/namespaces/team-a/../kube-system/secrets",
		"dot segments up to a cluster kind":  "/api/v1/namespaces/team-a/pods/../../../nodes",
		"an empty segment":                   "/api/v1/namespaces/team-a//pods",
		"an encoded slash and a dot segment": "/api/v1/namespaces/team-a%2F..%2Fkube-system/pods",
		"a current-directory segment":        "/api/v1/namespaces/team-a/./pods",
		"a dot segment as the name":          "/api/v1/namespaces/team-a/pods/..",
		"the namespace with no resource":     "/api/v1/namespaces/team-a/",
	} {
		t.Run(name, func(t *testing.T) {
			attrs := namespaceRuleAttrs(t, http.MethodGet, path)
			err := checkNamespaceRequest(attrs, testTaskNamespace)
			if err == nil {
				t.Fatalf("GET %s is admitted; the classifier gives namespace=%q resource=%q parts=%q",
					path, attrs.RequestInfo.Namespace, attrs.RequestInfo.Resource, attrs.RequestInfo.Parts)
			}
			var authz *k8sapiproxy.AuthorizeError
			if !errors.As(err, &authz) || authz.Reason != testReasonTaskNamespace || authz.Message != testTaskNamespaceMessage {
				t.Errorf("GET %s: refusal = %v, want the request rule's refusal with the task message", path, err)
			}
		})
	}
	// The rows that the classifier puts in the task's namespace are refused by the path
	// line, and not by another line.
	for _, path := range []string{
		"/api/v1/namespaces/team-a/pods/../../kube-system/secrets",
		"/api/v1/namespaces/team-a/../kube-system/secrets",
		"/api/v1/namespaces/team-a//pods",
		"/api/v1/namespaces/team-a/pods//log",
	} {
		attrs := namespaceRuleAttrs(t, http.MethodGet, path)
		if attrs.RequestInfo.Namespace != testTaskNamespace {
			t.Fatalf("the classifier gives the namespace %q for %s, want %q", attrs.RequestInfo.Namespace, path, testTaskNamespace)
		}
		assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailPathPart)
	}
}

// The rule gives the decoded path of a request to the proxy's path check and refuses what
// that check refuses. The proxy's handler makes the same check before the gate, and the
// rule does not depend on that.
func TestNamespaceRuleRefusesAPathThatTheProxysPathCheckRefuses(t *testing.T) {
	for name, path := range map[string]string{
		"an empty API group":            "/apis//v1/namespaces/team-a/pods",
		"a dot segment as the group":    "/apis/./v1/namespaces/team-a/pods",
		"two dots as the group":         "/apis/../v1/namespaces/team-a/pods",
		"an empty version":              "/apis/apps//namespaces/team-a/deployments",
		"a dot segment as the version":  "/apis/apps/./namespaces/team-a/deployments",
		"two dots as the version":       "/apis/apps/../namespaces/team-a/deployments",
		"an empty core version":         "/api//namespaces/team-a/pods",
		"a dot segment as core version": "/api/./namespaces/team-a/pods",
		"two dots as the core version":  "/api/../namespaces/team-a/pods",
		"an empty first segment":        "//api/v1/namespaces/team-a/pods",
	} {
		t.Run(name, func(t *testing.T) {
			attrs := namespaceRuleAttrs(t, http.MethodGet, path)
			info := attrs.RequestInfo
			if !info.IsResourceRequest || info.Namespace != testTaskNamespace || info.Resource == "" || slices.ContainsFunc(info.Parts, leavesItsPath) {
				t.Fatalf("the classifier gives resource=%v namespace=%q resource=%q parts=%q for %s; want a resource of the task's namespace with clean parts",
					info.IsResourceRequest, info.Namespace, info.Resource, info.Parts, path)
			}
			if k8sapiproxy.ValidateURLPath(info.Path, "") == nil {
				t.Fatalf("the proxy's path check admits %s, so the row tests nothing", path)
			}
			assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailPathPart)
		})
	}
	// The control: the path check admits each read that the first row of the table admits.
	for _, path := range []string{testTeamPods, testTeamPod, "/apis/apps/v1/namespaces/team-a/deployments/web", "/api/v1/watch/namespaces/team-a/pods"} {
		if err := checkNamespaceRequest(namespaceRuleAttrs(t, http.MethodGet, path), testTaskNamespace); err != nil {
			t.Errorf("GET %s is refused: %v", path, err)
		}
	}
}

// A write outside the task's namespace is refused: in another namespace, for a
// cluster-scoped kind, and with a dry run. The verb line refuses it before the namespace
// line. This catches a rule that reads the verb only for a request in the task's
// namespace.
func TestNamespaceRuleRefusesAWriteOutsideTheTaskNamespace(t *testing.T) {
	for name, request := range map[string]namespaceRuleRequest{
		"a create in another namespace":                {http.MethodPost, "/api/v1/namespaces/team-b/configmaps"},
		"a create in another namespace with a dry run": {http.MethodPost, "/api/v1/namespaces/team-b/configmaps" + testDryRunAll},
		"a delete in the system namespace":             {http.MethodDelete, "/api/v1/namespaces/kube-system/pods/x"},
		"a delete of a node":                           {http.MethodDelete, testNodes + "/node-1"},
		"a create of a namespace":                      {http.MethodPost, "/api/v1/namespaces"},
		"a create of a cluster role binding":           {http.MethodPost, "/apis/rbac.authorization.k8s.io/v1/clusterrolebindings"},
		"a delete of each pod of each namespace":       {http.MethodDelete, "/api/v1/pods"},
		"a patch of the task's own namespace object":   {http.MethodPatch, testTeamNamespace},
		"an update of the status of another namespace": {http.MethodPut, "/api/v1/namespaces/team-b/status"},
		"a create of a token for a service account":    {http.MethodPost, "/api/v1/namespaces/kube-system/serviceaccounts/default/token"},
	} {
		t.Run(name, func(t *testing.T) {
			attrs := namespaceRuleAttrs(t, request.method, request.path)
			if !attrs.RequestInfo.IsResourceRequest {
				t.Fatalf("the classifier does not read %s %s as a resource request", request.method, request.path)
			}
			assertNamespaceRefused(t, checkNamespaceRequest(attrs, testTaskNamespace), testTaskNamespaceMessage, detailVerb)
		})
	}
}
