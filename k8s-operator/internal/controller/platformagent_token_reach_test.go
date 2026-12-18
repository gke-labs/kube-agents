package controller

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	rbacv1 "k8s.io/api/rbac/v1"
)

// The Go half of C1's "no rendered identity can reach a ServiceAccount
// token" (tests/conformance/test_C_enforcement.py). The conformance row reads
// the default renders, which hold no AgentProfile, so the Roles only a
// profile install renders (the dispatcher's Jobs and pod-read Roles, the kube
// proxy's profile pod-read Role) and the scope publisher's never reach it.
// This sweep runs the same reach rule over every builder on
// everyRenderedRole, which TestEveryRenderedRoleIsOnThisList keeps complete.

var (
	tokenReachWriteVerbs        = []string{"create", "update", "patch", "*"}
	tokenReachWorkloadResources = []string{
		"pods", "pods/ephemeralcontainers", "deployments", "statefulsets",
		"daemonsets", "replicasets", "replicationcontrollers", "jobs", "cronjobs",
	}
	tokenReachExecResources     = []string{"pods/exec", "pods/attach", "nodes/proxy"}
	tokenReachRBACResources     = []string{"roles", "rolebindings", "clusterroles", "clusterrolebindings"}
	tokenReachIdentityResources = []string{"serviceaccounts", "users", "groups"}
	tokenReachGroups            = []string{"", "apps", "batch", "rbac.authorization.k8s.io", "*"}
)

// tokenReach is what one rule grants that could mint a token, run beside
// one, or rewrite a pod that holds one: the conformance row's _token_reach,
// rule for rule.
func tokenReach(rule rbacv1.PolicyRule) []string {
	if !slices.ContainsFunc(rule.APIGroups, func(g string) bool { return slices.Contains(tokenReachGroups, g) }) {
		return nil
	}
	resources := slices.Clone(rule.Resources)
	if slices.ContainsFunc(resources, func(r string) bool { return strings.Contains(r, "*") }) {
		resources = append(resources, tokenReachWorkloadResources...)
		resources = append(resources, tokenReachExecResources...)
		resources = append(resources, tokenReachRBACResources...)
		resources = append(resources, tokenReachIdentityResources...)
		resources = append(resources, "serviceaccounts/token")
	}
	has := func(verbs ...string) bool {
		return slices.ContainsFunc(rule.Verbs, func(v string) bool { return slices.Contains(verbs, v) })
	}
	writes := has(tokenReachWriteVerbs...)
	var reach []string
	add := func(set []string, when bool) {
		if !when {
			return
		}
		for _, r := range resources {
			if slices.Contains(set, r) && !slices.Contains(reach, r) {
				reach = append(reach, r)
			}
		}
	}
	add([]string{"serviceaccounts/token"}, writes)
	add(tokenReachWorkloadResources, writes)
	add(tokenReachExecResources, len(rule.Verbs) > 0)
	add(tokenReachRBACResources, writes || has("bind", "escalate"))
	add(tokenReachIdentityResources, has("impersonate", "*"))
	slices.Sort(reach)
	return reach
}

// tokenReachExemptions is every grant the sweep lets through, by builder and
// resource, each with what holds it. A new grant is a failure until it is
// argued here.
var tokenReachExemptions = map[string][]string{
	// The A2A gateway creates session pods; the chart's admission policy
	// holds such a pod to the session ServiceAccount and the session's
	// audiences. The conformance row pins that policy.
	"buildA2AGatewayRole": {"pods"},
	// The dispatcher creates a profile task's Job, in the profile namespace
	// only: a Job runs as a ServiceAccount of its own namespace, and none in
	// the profile namespace carries an audience reserved in the agent's. The
	// chart's Job admission policy also holds each Job to its rendered
	// template. Both are pinned below.
	"buildA2ADispatcherJobsRole": {"jobs"},
}

const dispatcherJobPolicy = "charts/kube-agents/templates/a2a-dispatcher-job-admission-policy.yaml"

var dispatcherJobPolicyPins = []string{
	"variables.isIndex || variables.account != variables.templateAccount || variables.pod == params.spec.template.spec",
	`validationActions: ["Deny"]`,
}

func TestNoRenderedRoleReachesAServiceAccountToken(t *testing.T) {
	agent := a2aTestAgent()
	for _, r := range everyRenderedRole(agent) {
		allowed := tokenReachExemptions[r.from]
		for i, rule := range r.rules {
			for _, res := range tokenReach(rule) {
				if slices.Contains(allowed, res) && !slices.ContainsFunc(rule.Verbs, func(v string) bool {
					return slices.Contains([]string{"update", "patch", "*"}, v)
				}) {
					continue
				}
				t.Errorf("%s rule %d grants %q (%v on %v in %v), a route to a token another container holds",
					r.from, i, res, rule.Verbs, rule.Resources, rule.APIGroups)
			}
		}
	}

	// The dispatcher's exemption is its namespace and the policy, so both
	// are held.
	jobs := buildA2ADispatcherJobsRole(agent)
	if jobs.Namespace != profileNamespaceName(agent) || jobs.Namespace == agent.Namespace {
		t.Errorf("the dispatcher's Jobs Role is in %q; its exemption holds only in the profile namespace %q, apart from the agent's %q",
			jobs.Namespace, profileNamespaceName(agent), agent.Namespace)
	}
	policy, err := os.ReadFile(filepath.Join("..", "..", "..", dispatcherJobPolicy))
	if err != nil {
		t.Fatalf("reading the Job admission policy: %v", err)
	}
	for _, pin := range dispatcherJobPolicyPins {
		if !strings.Contains(string(policy), pin) {
			t.Errorf("%s no longer holds %q; the dispatcher's jobs create is exempt only under it", dispatcherJobPolicy, pin)
		}
	}
}

// The rule itself, against the shapes it exists to catch, so a sweep that
// passes is a sweep that could have failed.
func TestTokenReachFindsEachRoute(t *testing.T) {
	for name, tc := range map[string]struct {
		rule rbacv1.PolicyRule
		want []string
	}{
		"token create":        {rbacv1.PolicyRule{APIGroups: []string{""}, Resources: []string{"serviceaccounts/token"}, Verbs: []string{"create"}}, []string{"serviceaccounts/token"}},
		"deployment patch":    {rbacv1.PolicyRule{APIGroups: []string{"apps"}, Resources: []string{"deployments"}, Verbs: []string{"patch"}}, []string{"deployments"}},
		"exec, any verb":      {rbacv1.PolicyRule{APIGroups: []string{""}, Resources: []string{"pods/exec"}, Verbs: []string{"get"}}, []string{"pods/exec"}},
		"role bind":           {rbacv1.PolicyRule{APIGroups: []string{"rbac.authorization.k8s.io"}, Resources: []string{"roles"}, Verbs: []string{"bind"}}, []string{"roles"}},
		"impersonate":         {rbacv1.PolicyRule{APIGroups: []string{""}, Resources: []string{"serviceaccounts"}, Verbs: []string{"impersonate"}}, []string{"serviceaccounts"}},
		"wildcard resources":  {rbacv1.PolicyRule{APIGroups: []string{""}, Resources: []string{"*"}, Verbs: []string{"get"}}, []string{"nodes/proxy", "pods/attach", "pods/exec"}},
		"pod read is nothing": {rbacv1.PolicyRule{APIGroups: []string{""}, Resources: []string{"pods"}, Verbs: []string{"get", "list", "watch"}}, nil},
		"another group":       {rbacv1.PolicyRule{APIGroups: []string{"kubeagents.x-k8s.io"}, Resources: []string{"*"}, Verbs: []string{"*"}}, nil},
	} {
		t.Run(name, func(t *testing.T) {
			if got := tokenReach(tc.rule); !slices.Equal(got, tc.want) {
				t.Errorf("tokenReach = %v, want %v", got, tc.want)
			}
		})
	}
}
