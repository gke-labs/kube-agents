package controller

import (
	"os"
	"slices"
	"strings"
	"testing"

	rbacv1 "k8s.io/api/rbac/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Preconditions the per-session credential design (round_2/a2-decision.md)
// stands on. Each one is a property of the whole render rather than of any one
// object, so each is checked by walking every Role and ClusterRole this
// operator produces instead of by reading the one that seemed relevant.
//
// These are not tests of new code. They are tests that the ground the new code
// is built on has not moved — the failure they exist to catch is someone
// adding a plausible-looking grant months from now and nothing objecting.

// renderedRole is one rendered RBAC object and where it came from, so a
// failure names the builder rather than an index.
type renderedRole struct {
	from  string
	rules []rbacv1.PolicyRule
}

// everyRenderedRole is every Role and ClusterRole the operator renders for a
// PlatformAgent. The count is asserted by TestEveryRenderedRoleIsOnThisList so
// a new builder cannot quietly escape the sweeps below.
func everyRenderedRole(agent *agentv1alpha1.PlatformAgent) []renderedRole {
	return []renderedRole{
		{"buildA2ACalloutRole", buildA2ACalloutRole(agent, 1).Rules},
		{"buildA2ACalloutWorkerKeyRole", buildA2ACalloutWorkerKeyRole(agent).Rules},
		{"buildA2AGatewayRole", buildA2AGatewayRole(agent).Rules},
		{"buildA2ADispatcherConfigRole", buildA2ADispatcherConfigRole(agent).Rules},
		{"buildA2ADispatcherPodsRole", buildA2ADispatcherPodsRole(agent).Rules},
		{"buildA2ADispatcherJobsRole", buildA2ADispatcherJobsRole(agent).Rules},
		{"buildCredentialBrokerTokenReviewRole", buildCredentialBrokerTokenReviewRole(agent).Rules},
		{"buildCredentialBrokerPodReadRole", buildCredentialBrokerPodReadRole(agent, agent.Namespace).Rules},
		{"buildKubeProxyPodReadRole", buildKubeProxyPodReadRole(agent).Rules},
		{"buildKubeProxyProfilePodReadRole", buildKubeProxyProfilePodReadRole(agent).Rules},
		{"buildMinimalPlatformRole", buildMinimalPlatformRole(agent).Rules},
		{"buildMinimalPlatformRoleWithSecrets", buildMinimalPlatformRoleWithSecrets(agent, true).Rules},
		{"buildPlatformLocalRole", buildPlatformLocalRole(agent).Rules},
		{"buildPlatformLeaderRole", buildPlatformLeaderRole(agent).Rules},
		{"buildScopePublisherRole", buildScopePublisherRole(agent).Rules},
	}
}

// ruleReaches answers whether one PolicyRule permits verb on group/resource,
// wildcards included.
//
// The wildcards are the point. A sweep that compared resource strings for
// equality would report a clean bill of health against a rule granting `*` on
// `*`, which is precisely the rule most worth finding. `resources: ["*"]` also
// covers subresources, so a rule holding it reaches serviceaccounts/token
// whether or not anyone typed those words.
func ruleReaches(rule rbacv1.PolicyRule, group, resource, verb string) bool {
	matches := func(list []string, want string) bool {
		return slices.Contains(list, "*") || slices.Contains(list, want)
	}
	if !matches(rule.APIGroups, group) || !matches(rule.Verbs, verb) {
		return false
	}
	if matches(rule.Resources, resource) {
		return true
	}
	// `pods` does not imply `pods/exec`, but `*` implies both, and that is
	// already handled above. Nothing else in RBAC widens a resource name.
	return false
}

// operatorClusterRole is the operator's own RBAC as it ships -- the ClusterRole
// and the namespaced Role role.yaml carries beside it -- parsed rather than
// grepped so a wildcard rule is seen for what it is. Both documents are
// swept: a grant that arrives through the Role installs as readily.
func operatorClusterRole(t *testing.T) renderedRole {
	t.Helper()
	roles := loadGeneratedRoles(t)
	rules := append([]rbacv1.PolicyRule(nil), roles.clusterRole.Rules...)
	for _, role := range roles.roles {
		rules = append(rules, role.Rules...)
	}
	return renderedRole{generatedRolePath, rules}
}

// Nothing this deployment renders may mint a ServiceAccount token.
//
// A session pod's credential is a projected token the kubelet mints, bound to
// that pod, and the callout builds its grants from the pod the API server
// attests. `create` on `serviceaccounts/token` is the API that breaks that
// chain: the holder asks the API server for a token for any ServiceAccount it
// can name, with any audience and any bound object it likes — or none, in
// which case nothing ties the token to a pod at all. One such grant anywhere
// in the namespace turns per-session credentials back into a shared one, and
// it does it without touching a line of the callout.
//
// The operator's own ClusterRole is swept too. It is the most privileged thing
// here and the easiest place for the grant to arrive by way of a kubebuilder
// marker someone added for an unrelated reason.
func TestNothingRenderedCanMintServiceAccountTokens(t *testing.T) {
	roles := append(everyRenderedRole(a2aTestAgent()), operatorClusterRole(t))
	for _, r := range roles {
		for i, rule := range r.rules {
			if ruleReaches(rule, "", "serviceaccounts/token", "create") {
				t.Errorf("%s rule %d can mint ServiceAccount tokens (%v on %v in %v); "+
					"a token minted this way need not be bound to any pod, which is the whole basis of per-session grants",
					r.from, i, rule.Verbs, rule.Resources, rule.APIGroups)
			}
		}
	}
}

// Creating a pod is creating a bus principal, so the list of things that can
// do it is short and deliberate.
//
// Under claim narrowing a session pod's grants are derived from its own name,
// which the gateway chooses. Anything that can create a pod in this namespace
// with the session ServiceAccount and a name of its choosing can therefore
// mint itself a session identity — and, because the name is the whole
// derivation, a name colliding with a live session's. The gateway is the one
// component whose job that is. The operator holds it because it manages the
// namespace's workloads. Nothing else does.
func TestPodsCreateIsTheGatewayAndTheOperatorOnly(t *testing.T) {
	const allowed = "buildA2AGatewayRole"
	for _, r := range everyRenderedRole(a2aTestAgent()) {
		for i, rule := range r.rules {
			if !ruleReaches(rule, "", "pods", "create") {
				continue
			}
			if r.from != allowed {
				t.Errorf("%s rule %d can create pods (%v on %v); only %s and the operator may, "+
					"because a pod running as the session ServiceAccount IS a bus principal named by whoever created it",
					r.from, i, rule.Verbs, rule.Resources, allowed)
			}
		}
	}
	// The positive half, so this test fails if the gateway loses the grant
	// rather than passing on an empty world.
	gw := buildA2AGatewayRole(a2aTestAgent())
	found := false
	for _, rule := range gw.Rules {
		if ruleReaches(rule, "", "pods", "create") {
			found = true
		}
	}
	if !found {
		t.Error("the gateway cannot create pods; either the grant moved or this sweep is now checking nothing")
	}
	op := operatorClusterRole(t)
	found = false
	for _, rule := range op.rules {
		if ruleReaches(rule, "", "pods", "create") {
			found = true
		}
	}
	if !found {
		t.Errorf("%s cannot create pods; the exemption this test grants it is now unused and should go", op.from)
	}
}

// The agent's cluster-wide audit ClusterRole only reads. Its write grants are
// namespaced Roles in the install's own namespace. This checks the role, not
// every binding the agent's ServiceAccount holds, nor GKE IAM.
//
// Evals lean on this: bench/tf/prebuilt/triage-start-burst records the pods it
// plants in a ConfigMap beside them, and the triage_starts check grades from
// that record, so an agent able to write there could rewrite what it is graded
// against; this role is the grant that reaches that namespace.
func TestTheAgentsClusterRoleOnlyReads(t *testing.T) {
	read := []string{"get", "list", "watch"}
	agent := a2aTestAgent()
	roles := []renderedRole{
		{"buildMinimalPlatformRoleWithSecrets(true)", buildMinimalPlatformRoleWithSecrets(agent, true).Rules},
		{"buildMinimalPlatformRoleWithSecrets(false)", buildMinimalPlatformRoleWithSecrets(agent, false).Rules},
	}
	for _, r := range roles {
		if len(r.rules) == 0 {
			t.Fatalf("%s renders no rules; this sweep would check nothing", r.from)
		}
		for i, rule := range r.rules {
			for _, verb := range rule.Verbs {
				if !slices.Contains(read, verb) {
					t.Errorf("%s rule %d grants %q on %v in %v; the agent's cluster-wide role must only read",
						r.from, i, verb, rule.Resources, rule.APIGroups)
				}
			}
		}
	}
}

// The sweeps above are only as good as their list. This is the tripwire: it
// reads the package's own source for role builders and fails when one exists
// that everyRenderedRole does not name.
//
// A test that enumerates by hand and never notices an addition is worse than
// no test, because it reports a property of six objects as a property of the
// render.
func TestEveryRenderedRoleIsOnThisList(t *testing.T) {
	entries, err := os.ReadDir(".")
	if err != nil {
		t.Fatal(err)
	}
	listed := make(map[string]bool)
	for _, r := range everyRenderedRole(a2aTestAgent()) {
		listed[r.from] = true
	}
	for _, e := range entries {
		name := e.Name()
		if e.IsDir() || !strings.HasSuffix(name, ".go") || strings.HasSuffix(name, "_test.go") {
			continue
		}
		src, err := os.ReadFile(name)
		if err != nil {
			t.Fatal(err)
		}
		for _, line := range strings.Split(string(src), "\n") {
			if !strings.HasPrefix(line, "func build") {
				continue
			}
			// A builder of an RBAC subject holder, not of a binding: the
			// return type is what decides, because "Role" appears in
			// RoleBinding too.
			if !strings.Contains(line, "*rbacv1.Role {") && !strings.Contains(line, "*rbacv1.ClusterRole {") {
				continue
			}
			fn := strings.TrimSuffix(strings.SplitN(strings.TrimPrefix(line, "func "), "(", 2)[0], " ")
			if !listed[fn] {
				t.Errorf("%s renders RBAC (%s) and everyRenderedRole does not list it, so the precondition sweeps in this file never saw it", fn, name)
			}
		}
	}
}

// TestTheGatewayReadsItsOwnPlatformAgentAndNothingElseOfTheKind: the
// "/feedback summary" read (a2a/gateway/feedback_summary.go) is a get on the
// one named PlatformAgent, and no rule of the gateway Role, this one or any
// added beside it, reaches list, watch or a write on the kind.
func TestTheGatewayReadsItsOwnPlatformAgentAndNothingElseOfTheKind(t *testing.T) {
	agent := a2aTestAgent()
	gw := buildA2AGatewayRole(agent)
	var reads int
	for _, rule := range gw.Rules {
		// Every rule, not only the one that reads: a list or a write added
		// beside the pinned get is the widening this test exists to refuse.
		for _, verb := range []string{"list", "watch", "create", "update", "patch", "delete"} {
			if ruleReaches(rule, agentv1alpha1.GroupVersion.Group, "platformagents", verb) {
				t.Errorf("the gateway may only get its PlatformAgent, not %s", verb)
			}
		}
		if !ruleReaches(rule, agentv1alpha1.GroupVersion.Group, "platformagents", "get") {
			continue
		}
		reads++
		if len(rule.ResourceNames) != 1 || rule.ResourceNames[0] != agent.Name {
			t.Errorf("the PlatformAgent read must be pinned to %q by resourceNames, got %v", agent.Name, rule.ResourceNames)
		}
	}
	if reads != 1 {
		t.Fatalf("the gateway Role should carry exactly one PlatformAgent read, found %d", reads)
	}
}

// The dispatcher Job admission policy's params are DispatchJobTemplates in
// the profile namespace, so whoever can write one there can widen what the
// dispatcher's Jobs may be. The operator is the sole writer (approved on that
// condition, #3655 PR 6): its ClusterRole holds the verbs, and no Role or
// ClusterRole it renders for anyone else reaches a write on the kind, nor
// does the one built-in ClusterRole it binds (the callout's
// system:auth-delegator, which is tokenreviews and subjectaccessreviews).
// The operator's podtemplates grant is create alone, for the dry run that
// defaults a template; nothing it renders reaches a podtemplate write.
// everyRenderedRole is held complete by TestEveryRenderedRoleIsOnThisList, so
// a new builder can't escape this.
func TestOnlyTheOperatorWritesPodTemplates(t *testing.T) {
	writes := []string{"create", "update", "patch", "delete", "deletecollection"}
	op := operatorClusterRole(t)
	reaches := func(rules []rbacv1.PolicyRule, group, resource, verb string) bool {
		return slices.ContainsFunc(rules, func(r rbacv1.PolicyRule) bool { return ruleReaches(r, group, resource, verb) })
	}
	for _, verb := range []string{"get", "list", "create", "update", "patch", "delete"} {
		if !reaches(op.rules, "kubeagents.x-k8s.io", "dispatchjobtemplates", verb) {
			t.Errorf("the operator's ClusterRole can't %s dispatchjobtemplates; it writes the Job policy's params", verb)
		}
	}
	if !reaches(op.rules, "", "podtemplates", "create") {
		t.Error("the operator's ClusterRole can't create podtemplates; it dry-runs one to default a Job template")
	}
	for _, verb := range []string{"get", "list", "watch", "update", "patch", "delete"} {
		if reaches(op.rules, "", "podtemplates", verb) {
			t.Errorf("the operator's ClusterRole can %s podtemplates; it needs create alone, for the dry run", verb)
		}
	}
	for _, role := range everyRenderedRole(a2aTestAgent()) {
		for _, verb := range writes {
			if reaches(role.rules, "kubeagents.x-k8s.io", "dispatchjobtemplates", verb) {
				t.Errorf("%s grants %s on dispatchjobtemplates: only the operator may write the Job policy's params", role.from, verb)
			}
			if reaches(role.rules, "", "podtemplates", verb) {
				t.Errorf("%s grants %s on podtemplates", role.from, verb)
			}
		}
	}
	if a2aAuthDelegatorRole != "system:auth-delegator" {
		t.Errorf("the callout is bound to the built-in ClusterRole %q; check it grants no write on these kinds, then update this test", a2aAuthDelegatorRole)
	}
}
