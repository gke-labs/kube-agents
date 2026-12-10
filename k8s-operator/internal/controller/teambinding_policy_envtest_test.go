package controller

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// teamBindingPolicyNamespace is the install's namespace in these tests,
	// and teamBindingPolicyOtherNamespace is a namespace that is not it.
	teamBindingPolicyNamespace      = "kubeagents-system"
	teamBindingPolicyOtherNamespace = "other-team"
	// teamBindingPolicyRefusal is a part of the policy's message that no other
	// refusal of the API server has.
	teamBindingPolicyRefusal = "may create or change a TeamBinding"
	// teamBindingPolicyEmptyList is the line of the source file that holds its
	// empty list of principals. hack/sync-chart-manifests.sh replaces the same
	// line in the chart's copy.
	teamBindingPolicyEmptyList = `      expression: "[]"`
	// teamBindingPolicyListPrefix starts the line that takes its place here.
	teamBindingPolicyListPrefix = "      expression: "
	// The policy takes a moment to be enforced after it's stored. The limit is
	// a far backstop for a policy that is never enforced, not a measure.
	teamBindingPolicyActivation = 30 * time.Second
	teamBindingPolicyPoll       = 250 * time.Millisecond

	// The chart's operator, the kustomize path's operator and the chart's
	// pre-delete hook: the three ServiceAccounts of an install that the policy
	// must refuse on a binding.
	teamBindingPolicyChartOperator     = "kube-agents-operator-sa"
	teamBindingPolicyKustomizeOperator = "kubeagents-controller"
	teamBindingPolicyHook              = "kube-agents-cr-cleanup"
	// teamBindingPolicyWriter is a ServiceAccount with a role for the kind,
	// and teamBindingPolicyApplier is the user that applies the chart.
	teamBindingPolicyWriter  = "binding-writer"
	teamBindingPolicyApplier = "deployer@example.com"
	// The garbage collector of Kubernetes, which removes the finalizer of a
	// foreground or an orphan delete.
	teamBindingPolicyCollectorNamespace = "kube-system"
	teamBindingPolicyCollector          = "generic-garbage-collector"
	teamBindingPolicyAdmin              = "an admin (system:masters)"
	// teamBindingPolicyGroupMark separates a user name from one more group of
	// the user in the list of teamBindingPolicyIdentities.
	teamBindingPolicyGroupMark = " in the group "
)

var teamBindingPolicyFile = filepath.Join("..", "..", "config", "admission", "teambinding-policy.yaml")

// teamBindingPolicyIdentities starts an API server and gives each identity of
// the tests a role for the kind in each namespace, so that only the policy
// tells them apart. It returns the admin client (a member of system:masters)
// and one client for each ServiceAccount and each user. A user can have one
// more group: its name, teamBindingPolicyGroupMark, then the group.
func teamBindingPolicyIdentities(t *testing.T, users ...string) (context.Context, client.Client, map[string]client.Client) {
	t.Helper()
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	ns := teamBindingPolicyNamespace
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}})
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: teamBindingPolicyOtherNamespace}})
	accounts := []string{teamBindingPolicyChartOperator, teamBindingPolicyKustomizeOperator, teamBindingPolicyHook, teamBindingPolicyWriter}
	clients := map[string]client.Client{}
	var subjects []rbacv1.Subject
	for _, sa := range accounts {
		mustCreate(ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: sa, Namespace: ns}})
		subjects = append(subjects, rbacv1.Subject{Kind: "ServiceAccount", Name: sa, Namespace: ns})
		clients[sa] = impersonatedClientWith(t, cfg, scheme, ns, sa)
	}
	subjects = append(subjects, rbacv1.Subject{Kind: "ServiceAccount", Name: teamBindingPolicyCollector, Namespace: teamBindingPolicyCollectorNamespace})
	clients[teamBindingPolicyCollector] = impersonatedClientWith(t, cfg, scheme, teamBindingPolicyCollectorNamespace, teamBindingPolicyCollector)
	for _, user := range users {
		name, groups, _ := strings.Cut(user, teamBindingPolicyGroupMark)
		subjects = append(subjects, rbacv1.Subject{APIGroup: rbacv1.GroupName, Kind: "User", Name: name})
		clients[user] = teamBindingPolicyUserClient(t, cfg, scheme, name, groups)
	}
	mustCreate(ctx, t, admin, &rbacv1.ClusterRole{
		ObjectMeta: metav1.ObjectMeta{Name: "teambindings"},
		Rules: []rbacv1.PolicyRule{{
			APIGroups: []string{agentv1alpha1.GroupVersion.Group}, Resources: []string{"teambindings"},
			Verbs: []string{"get", "create", "update", "patch", "delete"},
		}},
	})
	mustCreate(ctx, t, admin, &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "teambindings"},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: "teambindings"},
		Subjects:   subjects,
	})
	return ctx, admin, clients
}

// teamBindingPolicyUserClient is a client that the API server sees as the user
// name, in system:authenticated and, when group is set, in that group.
func teamBindingPolicyUserClient(t *testing.T, cfg *rest.Config, scheme *runtime.Scheme, name, group string) client.Client {
	t.Helper()
	as := rest.CopyConfig(cfg)
	as.Impersonate = rest.ImpersonationConfig{UserName: name, Groups: []string{"system:authenticated"}}
	if group != "" {
		as.Impersonate.Groups = append(as.Impersonate.Groups, group)
	}
	c, err := client.New(as, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	return c
}

// applyTeamBindingPolicy applies the source file of the TeamBinding policy.
func applyTeamBindingPolicy(ctx context.Context, t *testing.T, admin client.Client, principals []string) {
	t.Helper()
	applyPolicyWithPrincipals(ctx, t, admin, teamBindingPolicyFile, principals)
}

// applyPolicyWithPrincipals applies a policy source file that has a list of
// principals. With principals it first puts them in place of the file's empty
// list, in the form of the chart's copy: a JSON list of strings in a quoted
// YAML scalar (toJson, then quote).
func applyPolicyWithPrincipals(ctx context.Context, t *testing.T, admin client.Client, file string, principals []string) {
	t.Helper()
	path := file
	if principals != nil {
		raw, err := os.ReadFile(file)
		if err != nil {
			t.Fatal(err)
		}
		if n := strings.Count(string(raw), teamBindingPolicyEmptyList+"\n"); n != 1 {
			t.Fatalf("%s has the empty list of principals on %d lines, want 1", file, n)
		}
		list, err := json.Marshal(principals)
		if err != nil {
			t.Fatal(err)
		}
		line := teamBindingPolicyListPrefix + strconv.Quote(string(list))
		path = filepath.Join(t.TempDir(), filepath.Base(file))
		if err := os.WriteFile(path, []byte(strings.Replace(string(raw), teamBindingPolicyEmptyList, line, 1)), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	applyAdmissionPolicyFile(ctx, t, admin, path)
}

func teamBindingForPolicy(name string) *agentv1alpha1.TeamBinding {
	b := validTeamBinding(name)
	b.Namespace = teamBindingPolicyNamespace
	return b
}

// awaitTeamBindingPolicy returns when the API server refuses a create of the
// probe client with the policy's message.
func awaitTeamBindingPolicy(ctx context.Context, t *testing.T, admin, probe client.Client) {
	t.Helper()
	deadline := time.Now().Add(teamBindingPolicyActivation)
	for {
		err := probe.Create(ctx, teamBindingForPolicy("probe"))
		if err != nil && strings.Contains(err.Error(), teamBindingPolicyRefusal) {
			return
		}
		if err == nil {
			_ = admin.Delete(ctx, teamBindingForPolicy("probe"))
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last create: %v)", teamBindingPolicyActivation, err)
		}
		time.Sleep(teamBindingPolicyPoll)
	}
}

func getTeamBinding(ctx context.Context, t *testing.T, admin client.Client, name string) *agentv1alpha1.TeamBinding {
	t.Helper()
	var b agentv1alpha1.TeamBinding
	if err := admin.Get(ctx, client.ObjectKey{Namespace: teamBindingPolicyNamespace, Name: name}, &b); err != nil {
		t.Fatal(err)
	}
	return &b
}

// changeTeamBinding reads the binding as the admin and writes it back as c
// with one change, as an update of the whole object.
func changeTeamBinding(ctx context.Context, t *testing.T, admin, c client.Client, name string, change func(*agentv1alpha1.TeamBinding)) error {
	t.Helper()
	b := getTeamBinding(ctx, t, admin, name)
	change(b)
	return c.Update(ctx, b)
}

// patchTeamBinding is changeTeamBinding with a merge patch.
func patchTeamBinding(ctx context.Context, t *testing.T, admin, c client.Client, name string, change func(*agentv1alpha1.TeamBinding)) error {
	t.Helper()
	b := getTeamBinding(ctx, t, admin, name)
	before := b.DeepCopy()
	change(b)
	return c.Patch(ctx, b, client.MergeFrom(before))
}

func addTeamBindingMember(b *agentv1alpha1.TeamBinding) {
	b.Spec.Members = append(b.Spec.Members, agentv1alpha1.TeamBindingMember{Backend: "gchat", User: "new@example.com"})
}

func addTeamBindingNamespace(b *agentv1alpha1.TeamBinding) {
	b.Spec.Clusters[0].Namespaces = append(b.Spec.Clusters[0].Namespaces, "billing")
}

func labelTeamBinding(b *agentv1alpha1.TeamBinding) {
	b.Labels = map[string]string{"team": "payments"}
}

func removeTeamBindingFinalizers(b *agentv1alpha1.TeamBinding) {
	b.Finalizers = nil
}

func isTeamBindingPolicyRefusal(err error) bool {
	return err != nil && strings.Contains(err.Error(), teamBindingPolicyRefusal)
}

// TestTheTeamBindingPolicyWithNoPrincipalRefusesEachCreateAndEachChange runs
// the shipped policy file, whose list of principals is empty, in a real API
// server. Each identity has a role for the kind. The policy refuses each
// create and each change of each of them: a ServiceAccount with the role, the
// user that applies the chart, the operator's ServiceAccount of each install
// path, the chart's pre-delete hook, the garbage collector, and an admin
// (system:masters). A delete is not matched, so it passes.
func TestTheTeamBindingPolicyWithNoPrincipalRefusesEachCreateAndEachChange(t *testing.T) {
	ctx, admin, clients := teamBindingPolicyIdentities(t, teamBindingPolicyApplier)
	// A binding from before the policy, for the changes.
	mustCreate(ctx, t, admin, teamBindingForPolicy("before"))
	applyTeamBindingPolicy(ctx, t, admin, nil)
	awaitTeamBindingPolicy(ctx, t, admin, clients[teamBindingPolicyWriter])

	clients[teamBindingPolicyAdmin] = admin
	for who, c := range clients {
		refused := func(err error, what string) {
			t.Helper()
			if !isTeamBindingPolicyRefusal(err) {
				t.Errorf("%s, %s: %v, want the policy's refusal", who, what, err)
			}
		}
		refused(c.Create(ctx, teamBindingForPolicy("new")), "a create")
		refused(changeTeamBinding(ctx, t, admin, c, "before", addTeamBindingMember), "a change of the members")
		refused(changeTeamBinding(ctx, t, admin, c, "before", labelTeamBinding), "a change of a label only")
	}
	if err := clients[teamBindingPolicyWriter].Delete(ctx, teamBindingForPolicy("before")); err != nil {
		t.Errorf("a delete by a principal that is not named: %v, want it admitted (the policy does not match DELETE)", err)
	}
}

// TestTheTeamBindingPolicyAdmitsOnlyTheNamedPrincipals runs the policy with a
// list of principals in the form of the chart's copy. A named user and a named
// ServiceAccount create and change a binding, in the install's namespace and
// in another one, also a user whose name has a backslash, a quote or an angle
// bracket. Each other identity with a role for the kind is refused, for an
// update, a patch, a dry run and a write in another namespace: the user that
// applies the chart when the list does not name it, a name that differs from a
// named one only in letter case, a name that starts with a named one, a user
// in a group with the name of a named user, the operator's ServiceAccount of
// each install path, the chart's pre-delete hook, the garbage collector, and
// an admin (system:masters).
func TestTheTeamBindingPolicyAdmitsOnlyTheNamedPrincipals(t *testing.T) {
	const (
		namedUser     = "ana@example.com"
		otherCase     = "Ana@example.com"
		longerName    = "ana@example.com.au"
		groupMember   = "bo@example.com" + teamBindingPolicyGroupMark + namedUser
		backslashUser = `CORP\ana`
		quotedUser    = `o'brien "ops" <x&y>`
		namedAccount  = "system:serviceaccount:" + teamBindingPolicyNamespace + ":" + teamBindingPolicyWriter
	)
	users := []string{namedUser, otherCase, longerName, groupMember, backslashUser, quotedUser, teamBindingPolicyApplier}
	ctx, admin, clients := teamBindingPolicyIdentities(t, users...)
	applyTeamBindingPolicy(ctx, t, admin, []string{namedUser, namedAccount, backslashUser, quotedUser})
	awaitTeamBindingPolicy(ctx, t, admin, clients[teamBindingPolicyApplier])

	named := map[string]string{
		namedUser:               "by-user",
		teamBindingPolicyWriter: "by-account",
		backslashUser:           "by-backslash",
		quotedUser:              "by-quoted",
	}
	for who, binding := range named {
		if err := clients[who].Create(ctx, teamBindingForPolicy(binding)); err != nil {
			t.Errorf("%s, a create: %v, want it admitted", who, err)
			continue
		}
		if err := changeTeamBinding(ctx, t, admin, clients[who], binding, addTeamBindingMember); err != nil {
			t.Errorf("%s, a change of the members: %v, want it admitted", who, err)
		}
	}
	elsewhere := teamBindingForPolicy("elsewhere")
	elsewhere.Namespace = teamBindingPolicyOtherNamespace
	if err := clients[namedUser].Create(ctx, elsewhere); err != nil {
		t.Errorf("%s, a create in another namespace: %v, want it admitted", namedUser, err)
	}

	clients[teamBindingPolicyAdmin] = admin
	for who, c := range clients {
		if _, ok := named[who]; ok {
			continue
		}
		refused := func(err error, what string) {
			t.Helper()
			if !isTeamBindingPolicyRefusal(err) {
				t.Errorf("%s, %s: %v, want the policy's refusal", who, what, err)
			}
		}
		refused(c.Create(ctx, teamBindingForPolicy("not-named")), "a create")
		refused(c.Create(ctx, teamBindingForPolicy("not-named"), client.DryRunAll), "a create as a dry run")
		notNamedElsewhere := teamBindingForPolicy("not-named")
		notNamedElsewhere.Namespace = teamBindingPolicyOtherNamespace
		refused(c.Create(ctx, notNamedElsewhere), "a create in another namespace")
		refused(changeTeamBinding(ctx, t, admin, c, "by-user", labelTeamBinding), "a change of a label only")
		refused(patchTeamBinding(ctx, t, admin, c, "by-user", addTeamBindingNamespace), "a patch of the namespaces")
	}

	// A delete with foreground propagation is admitted for each identity, and
	// the API server holds the binding with a finalizer. The update that
	// removes the finalizer is the garbage collector's in a cluster. The
	// policy refuses it as each other update, so the binding stays until a
	// named principal removes the finalizer.
	if err := clients[teamBindingPolicyApplier].Delete(ctx, teamBindingForPolicy("by-user"), client.PropagationPolicy(metav1.DeletePropagationForeground)); err != nil {
		t.Fatalf("a foreground delete by a principal that is not named: %v, want it admitted", err)
	}
	held := getTeamBinding(ctx, t, admin, "by-user")
	if held.DeletionTimestamp == nil || len(held.Finalizers) != 1 || held.Finalizers[0] != metav1.FinalizerDeleteDependents {
		t.Fatalf("after the foreground delete: deletionTimestamp %v, finalizers %v, want the binding held by %s",
			held.DeletionTimestamp, held.Finalizers, metav1.FinalizerDeleteDependents)
	}
	if err := patchTeamBinding(ctx, t, admin, clients[teamBindingPolicyCollector], "by-user", removeTeamBindingFinalizers); !isTeamBindingPolicyRefusal(err) {
		t.Errorf("the garbage collector removes the finalizer: %v, want the policy's refusal", err)
	}
	if err := patchTeamBinding(ctx, t, admin, clients[namedUser], "by-user", removeTeamBindingFinalizers); err != nil {
		t.Errorf("a named principal removes the finalizer: %v, want it admitted", err)
	}
	var gone agentv1alpha1.TeamBinding
	if err := admin.Get(ctx, client.ObjectKey{Namespace: teamBindingPolicyNamespace, Name: "by-user"}, &gone); !apierrors.IsNotFound(err) {
		t.Errorf("after the finalizer is removed: %v, want the binding gone", err)
	}
}
