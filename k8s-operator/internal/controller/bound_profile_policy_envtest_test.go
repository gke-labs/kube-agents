package controller

import (
	"context"
	"path/filepath"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// boundProfilePolicyRefusal is a part of the policy's message that no other
	// refusal of the API server has.
	boundProfilePolicyRefusal = "may write a profile with spec.targetShape"

	// The namespace controller of Kubernetes, which deletes each object of a
	// namespace that is deleted.
	boundProfilePolicyNamespaceController = "namespace-controller"
	// A ServiceAccount with the name of the chart's operator, and one with the
	// name of the pre-delete hook, in a namespace that is not the install's.
	boundProfilePolicyOperatorElsewhere = teamBindingPolicyOtherNamespace + "/" + teamBindingPolicyChartOperator
	boundProfilePolicyHookElsewhere     = teamBindingPolicyOtherNamespace + "/" + teamBindingPolicyHook
	// Two finalizers that are not the operator's.
	boundProfilePolicyOtherFinalizer = "example.com/held"
	boundProfilePolicyThirdFinalizer = "example.com/kept"
	// Two annotations that are not the end-tier-drain annotation.
	boundProfilePolicyOtherAnnotation = "example.com/note"
	boundProfilePolicyThirdAnnotation = "example.com/new"
)

var boundProfilePolicyFile = filepath.Join("..", "..", "config", "admission", "bound-profile-policy.yaml")

// boundProfilePolicyIdentities starts an API server and gives each identity of
// the tests a role for AgentProfiles and their status in each namespace, so
// that only the policy tells them apart. It returns the admin client (a member
// of system:masters) and one client for each ServiceAccount and each user. A
// user can have one more group: its name, teamBindingPolicyGroupMark, then the
// group.
func boundProfilePolicyIdentities(t *testing.T, users ...string) (context.Context, client.Client, map[string]client.Client) {
	t.Helper()
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	ns, other := teamBindingPolicyNamespace, teamBindingPolicyOtherNamespace
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}})
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: other}})
	clients := map[string]client.Client{}
	var subjects []rbacv1.Subject
	account := func(key, namespace, name string) {
		subjects = append(subjects, rbacv1.Subject{Kind: "ServiceAccount", Name: name, Namespace: namespace})
		clients[key] = impersonatedClientWith(t, cfg, scheme, namespace, name)
	}
	for _, sa := range []string{teamBindingPolicyChartOperator, teamBindingPolicyKustomizeOperator, teamBindingPolicyHook, teamBindingPolicyWriter} {
		account(sa, ns, sa)
	}
	account(boundProfilePolicyOperatorElsewhere, other, teamBindingPolicyChartOperator)
	account(boundProfilePolicyHookElsewhere, other, teamBindingPolicyHook)
	account(teamBindingPolicyCollector, teamBindingPolicyCollectorNamespace, teamBindingPolicyCollector)
	account(boundProfilePolicyNamespaceController, teamBindingPolicyCollectorNamespace, boundProfilePolicyNamespaceController)
	for _, user := range users {
		name, group, _ := strings.Cut(user, teamBindingPolicyGroupMark)
		subjects = append(subjects, rbacv1.Subject{APIGroup: rbacv1.GroupName, Kind: "User", Name: name})
		clients[user] = teamBindingPolicyUserClient(t, cfg, scheme, name, group)
	}
	mustCreate(ctx, t, admin, &rbacv1.ClusterRole{
		ObjectMeta: metav1.ObjectMeta{Name: "agentprofiles"},
		Rules: []rbacv1.PolicyRule{{
			APIGroups: []string{agentv1alpha1.GroupVersion.Group}, Resources: []string{"agentprofiles", "agentprofiles/status"},
			Verbs: []string{"get", "list", "create", "update", "patch", "delete", "deletecollection"},
		}},
	})
	mustCreate(ctx, t, admin, &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "agentprofiles"},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: "agentprofiles"},
		Subjects:   subjects,
	})
	return ctx, admin, clients
}

// applyBoundProfilePolicy applies the source file, with principals in place
// of its empty list as the chart's copy has them.
func applyBoundProfilePolicy(ctx context.Context, t *testing.T, admin client.Client, principals []string) {
	t.Helper()
	applyPolicyWithPrincipals(ctx, t, admin, boundProfilePolicyFile, principals)
}

// boundProfileForPolicy is a bound profile in the install's namespace, and
// plainProfileForPolicy is the same profile with no mark.
func boundProfileForPolicy(name string) *agentv1alpha1.AgentProfile {
	p := boundAgentProfile(name)
	p.Namespace = teamBindingPolicyNamespace
	return p
}

func plainProfileForPolicy(name string) *agentv1alpha1.AgentProfile {
	p := boundProfileForPolicy(name)
	p.Spec.TargetShape = ""
	return p
}

// awaitBoundProfilePolicy returns when the API server refuses a create of the
// probe client with the policy's message.
func awaitBoundProfilePolicy(ctx context.Context, t *testing.T, admin, probe client.Client) {
	t.Helper()
	deadline := time.Now().Add(teamBindingPolicyActivation)
	for {
		err := probe.Create(ctx, boundProfileForPolicy("probe"))
		if isBoundProfilePolicyRefusal(err) {
			return
		}
		if err == nil {
			_ = admin.Delete(ctx, boundProfileForPolicy("probe"))
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last create: %v)", teamBindingPolicyActivation, err)
		}
		time.Sleep(teamBindingPolicyPoll)
	}
}

func isBoundProfilePolicyRefusal(err error) bool {
	return err != nil && strings.Contains(err.Error(), boundProfilePolicyRefusal)
}

func getProfileForPolicy(ctx context.Context, t *testing.T, admin client.Client, name string) *agentv1alpha1.AgentProfile {
	t.Helper()
	var p agentv1alpha1.AgentProfile
	if err := admin.Get(ctx, client.ObjectKey{Namespace: teamBindingPolicyNamespace, Name: name}, &p); err != nil {
		t.Fatal(err)
	}
	return &p
}

// changeProfile reads the profile as the admin and writes it back as c with
// one change, as an update of the whole object.
func changeProfile(ctx context.Context, t *testing.T, admin, c client.Client, name string, change func(*agentv1alpha1.AgentProfile)) error {
	t.Helper()
	p := getProfileForPolicy(ctx, t, admin, name)
	change(p)
	return c.Update(ctx, p)
}

// patchProfile is changeProfile with a merge patch that has the resource
// version, the form of the operator's writes to a profile.
func patchProfile(ctx context.Context, t *testing.T, admin, c client.Client, name string, change func(*agentv1alpha1.AgentProfile)) error {
	t.Helper()
	p := getProfileForPolicy(ctx, t, admin, name)
	before := p.DeepCopy()
	change(p)
	return c.Patch(ctx, p, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{}))
}

// writeProfileStatus is changeProfile through the status subresource.
func writeProfileStatus(ctx context.Context, t *testing.T, admin, c client.Client, name string, change func(*agentv1alpha1.AgentProfile)) error {
	t.Helper()
	p := getProfileForPolicy(ctx, t, admin, name)
	change(p)
	return c.Status().Update(ctx, p)
}

func changeProfileSpec(p *agentv1alpha1.AgentProfile) { p.Spec.QueueTimeoutSeconds++ }

func labelProfile(p *agentv1alpha1.AgentProfile) { p.Labels = map[string]string{"team": "payments"} }

func takeTheMarkOff(p *agentv1alpha1.AgentProfile) { p.Spec.TargetShape = "" }

func setTheMark(p *agentv1alpha1.AgentProfile) {
	p.Spec.TargetShape = agentv1alpha1.AgentProfileTargetShapeNamespace
}

func addTheOperatorFinalizer(p *agentv1alpha1.AgentProfile) {
	controllerutil.AddFinalizer(p, agentProfileFinalizer)
}

func removeTheOperatorFinalizer(p *agentv1alpha1.AgentProfile) {
	controllerutil.RemoveFinalizer(p, agentProfileFinalizer)
}

func addAnotherFinalizer(p *agentv1alpha1.AgentProfile) {
	controllerutil.AddFinalizer(p, boundProfilePolicyOtherFinalizer)
}

// swapTheOtherFinalizer puts a third finalizer in the place of the other one,
// so the count of the finalizers that are not the operator's stays the same.
func swapTheOtherFinalizer(p *agentv1alpha1.AgentProfile) {
	controllerutil.RemoveFinalizer(p, boundProfilePolicyOtherFinalizer)
	controllerutil.AddFinalizer(p, boundProfilePolicyThirdFinalizer)
}

func removeEachFinalizer(p *agentv1alpha1.AgentProfile) { p.Finalizers = nil }

func setAnOwnerReference(p *agentv1alpha1.AgentProfile) {
	p.OwnerReferences = []metav1.OwnerReference{{APIVersion: "v1", Kind: "ConfigMap", Name: "owner", UID: "0b5f5c1e-0000-4000-8000-000000000001"}}
}

// requestTheEndOfATierDrain sets the annotation of the end-tier-drain lever
// for two tiers, beside one more annotation. shortenTheEndOfATierDrain takes
// one tier off it and consumeTheEndOfATierDrain removes it, the two forms of
// the operator's consumeEndTierDrain.
func requestTheEndOfATierDrain(p *agentv1alpha1.AgentProfile) {
	p.Annotations = map[string]string{endTierDrainAnnotation: "developer,read", boundProfilePolicyOtherAnnotation: "kept"}
}

func shortenTheEndOfATierDrain(p *agentv1alpha1.AgentProfile) {
	p.Annotations[endTierDrainAnnotation] = "read"
}

func consumeTheEndOfATierDrain(p *agentv1alpha1.AgentProfile) {
	delete(p.Annotations, endTierDrainAnnotation)
}

func changeTheOtherAnnotation(p *agentv1alpha1.AgentProfile) {
	p.Annotations[boundProfilePolicyOtherAnnotation] = "changed"
}

func removeTheOtherAnnotation(p *agentv1alpha1.AgentProfile) {
	delete(p.Annotations, boundProfilePolicyOtherAnnotation)
}

func setAThirdAnnotation(p *agentv1alpha1.AgentProfile) {
	if p.Annotations == nil {
		p.Annotations = map[string]string{}
	}
	p.Annotations[boundProfilePolicyThirdAnnotation] = "new"
}

func setProfileStatus(p *agentv1alpha1.AgentProfile) { p.Status.ObservedGeneration++ }

// TestTheBoundProfilePolicyWithNoPrincipalAdmitsOnlyTheOperatorsAndTheHooksWrites
// runs the shipped policy file, whose list of principals is empty, in a real
// API server. Each identity has a role for AgentProfiles and their status. The
// policy refuses each write to a bound profile of each of them but these: the
// operator's update of the status, the operator's update in which only its own
// finalizer and the end-tier-drain annotation change, and the delete of the
// pre-delete hook. A write to a profile with no mark before and after passes
// for a ServiceAccount with a role for the kind.
func TestTheBoundProfilePolicyWithNoPrincipalAdmitsOnlyTheOperatorsAndTheHooksWrites(t *testing.T) {
	ctx, admin, clients := boundProfilePolicyIdentities(t, teamBindingPolicyApplier)
	// Profiles from before the policy, for the changes. One has a finalizer
	// that is not the operator's.
	for _, name := range []string{"before", "for-the-hook", "draining"} {
		mustCreate(ctx, t, admin, boundProfileForPolicy(name))
	}
	held := boundProfileForPolicy("held")
	addAnotherFinalizer(held)
	mustCreate(ctx, t, admin, held)
	mustCreate(ctx, t, admin, plainProfileForPolicy("plain"))
	if err := changeProfile(ctx, t, admin, admin, "draining", requestTheEndOfATierDrain); err != nil {
		t.Fatal(err)
	}
	applyBoundProfilePolicy(ctx, t, admin, nil)
	awaitBoundProfilePolicy(ctx, t, admin, clients[teamBindingPolicyWriter])

	operators := map[string]bool{teamBindingPolicyChartOperator: true, teamBindingPolicyKustomizeOperator: true}
	clients[teamBindingPolicyAdmin] = admin
	for who, c := range clients {
		refused := func(err error, what string) {
			t.Helper()
			if !isBoundProfilePolicyRefusal(err) {
				t.Errorf("%s, %s: %v, want the policy's refusal", who, what, err)
			}
		}
		refused(c.Create(ctx, boundProfileForPolicy("new")), "a create")
		refused(c.Create(ctx, boundProfileForPolicy("new"), client.DryRunAll), "a create as a dry run")
		refused(changeProfile(ctx, t, admin, c, "before", changeProfileSpec), "a change of the spec")
		refused(changeProfile(ctx, t, admin, c, "before", labelProfile), "a change of a label only")
		refused(patchProfile(ctx, t, admin, c, "before", takeTheMarkOff), "a patch that takes the mark off")
		refused(changeProfile(ctx, t, admin, c, "plain", setTheMark), "a change that sets the mark on a plain profile")
		refused(patchProfile(ctx, t, admin, c, "before", addAnotherFinalizer), "a patch that adds a finalizer that is not the operator's")
		refused(patchProfile(ctx, t, admin, c, "before", setAThirdAnnotation), "a patch that sets an annotation")
		if !operators[who] {
			refused(writeProfileStatus(ctx, t, admin, c, "before", setProfileStatus), "an update of the status")
			refused(patchProfile(ctx, t, admin, c, "before", addTheOperatorFinalizer), "a patch that adds the operator's finalizer")
			refused(patchProfile(ctx, t, admin, c, "draining", consumeTheEndOfATierDrain), "a patch that removes the end-tier-drain annotation")
		}
		if who != teamBindingPolicyHook {
			refused(c.Delete(ctx, boundProfileForPolicy("before")), "a delete")
		}
	}

	// The operator of each install path writes the status
	// and its own finalizer, and no more in the same write.
	for who := range operators {
		c := clients[who]
		if err := writeProfileStatus(ctx, t, admin, c, "before", setProfileStatus); err != nil {
			t.Errorf("%s, an update of the status: %v, want it admitted", who, err)
		}
		// The API server keeps the stored spec for a write to the status, so
		// the mark stays.
		if err := writeProfileStatus(ctx, t, admin, c, "before", func(p *agentv1alpha1.AgentProfile) {
			setProfileStatus(p)
			takeTheMarkOff(p)
		}); err != nil {
			t.Errorf("%s, an update of the status whose body has no mark: %v, want it admitted", who, err)
		}
		if got := getProfileForPolicy(ctx, t, admin, "before").Spec.TargetShape; got != agentv1alpha1.AgentProfileTargetShapeNamespace {
			t.Errorf("%s, after an update of the status whose body has no mark: the mark is %q, want it kept", who, got)
		}
		if err := patchProfile(ctx, t, admin, c, "before", addTheOperatorFinalizer); err != nil {
			t.Errorf("%s, a patch that adds its finalizer: %v, want it admitted", who, err)
		}
		for what, change := range map[string]func(*agentv1alpha1.AgentProfile){
			"removes its finalizer and takes the mark off": func(p *agentv1alpha1.AgentProfile) {
				removeTheOperatorFinalizer(p)
				takeTheMarkOff(p)
			},
			"removes its finalizer and sets a label": func(p *agentv1alpha1.AgentProfile) {
				removeTheOperatorFinalizer(p)
				labelProfile(p)
			},
			"removes its finalizer and sets the end-tier-drain annotation on a profile that has none": func(p *agentv1alpha1.AgentProfile) {
				removeTheOperatorFinalizer(p)
				p.Annotations = map[string]string{endTierDrainAnnotation: "developer"}
			},
			"puts another finalizer in the place of its own": func(p *agentv1alpha1.AgentProfile) {
				removeTheOperatorFinalizer(p)
				addAnotherFinalizer(p)
			},
			"removes its finalizer and sets an owner reference": func(p *agentv1alpha1.AgentProfile) {
				removeTheOperatorFinalizer(p)
				setAnOwnerReference(p)
			},
		} {
			if err := patchProfile(ctx, t, admin, c, "before", change); !isBoundProfilePolicyRefusal(err) {
				t.Errorf("%s, a patch that %s: %v, want the policy's refusal", who, what, err)
			}
		}
		if err := patchProfile(ctx, t, admin, c, "before", removeTheOperatorFinalizer); err != nil {
			t.Errorf("%s, a patch that removes its finalizer: %v, want it admitted", who, err)
		}
		// A profile that another finalizer holds: the operator's finalizer
		// comes and goes beside it, and the other one stays as it is.
		if err := patchProfile(ctx, t, admin, c, "held", addTheOperatorFinalizer); err != nil {
			t.Errorf("%s, a patch that adds its finalizer beside another one: %v, want it admitted", who, err)
		}
		if err := patchProfile(ctx, t, admin, c, "held", func(p *agentv1alpha1.AgentProfile) {
			removeTheOperatorFinalizer(p)
			swapTheOtherFinalizer(p)
		}); !isBoundProfilePolicyRefusal(err) {
			t.Errorf("%s, a patch that removes its finalizer and puts a third finalizer in the place of the other one: %v, want the policy's refusal", who, err)
		}
		if err := patchProfile(ctx, t, admin, c, "held", removeTheOperatorFinalizer); err != nil {
			t.Errorf("%s, a patch that removes its finalizer beside another one: %v, want it admitted", who, err)
		}
	}

	// The operator's other write to a profile, consumeEndTierDrain: it takes a
	// tier off the end-tier-drain annotation, or removes the annotation. No
	// other annotation and no other part of the profile changes in that write.
	operator := clients[teamBindingPolicyChartOperator]
	for what, more := range map[string]func(*agentv1alpha1.AgentProfile){
		"takes the mark off":                   takeTheMarkOff,
		"sets a label":                         labelProfile,
		"changes another annotation":           changeTheOtherAnnotation,
		"removes another annotation":           removeTheOtherAnnotation,
		"sets a third annotation":              setAThirdAnnotation,
		"adds a finalizer that is not its own": addAnotherFinalizer,
		"sets an owner reference":              setAnOwnerReference,
	} {
		if err := patchProfile(ctx, t, admin, operator, "draining", func(p *agentv1alpha1.AgentProfile) {
			shortenTheEndOfATierDrain(p)
			more(p)
		}); !isBoundProfilePolicyRefusal(err) {
			t.Errorf("the operator takes a tier off the end-tier-drain annotation and %s: %v, want the policy's refusal", what, err)
		}
	}
	if err := patchProfile(ctx, t, admin, operator, "draining", shortenTheEndOfATierDrain); err != nil {
		t.Errorf("the operator takes a tier off the end-tier-drain annotation: %v, want it admitted", err)
	}
	if got := getProfileForPolicy(ctx, t, admin, "draining").Annotations; got[endTierDrainAnnotation] != "read" || got[boundProfilePolicyOtherAnnotation] != "kept" {
		t.Errorf("after the operator took a tier off the end-tier-drain annotation: annotations %v, want the one tier left and the other annotation kept", got)
	}
	// The rule compares no value of the annotation: a value with another tier
	// passes too. The operator's code writes only tiers of the value before.
	if err := patchProfile(ctx, t, admin, operator, "draining", func(p *agentv1alpha1.AgentProfile) {
		p.Annotations[endTierDrainAnnotation] = "read,operator"
	}); err != nil {
		t.Errorf("the operator puts another value into the end-tier-drain annotation: %v, want it admitted", err)
	}
	if err := patchProfile(ctx, t, admin, clients[teamBindingPolicyKustomizeOperator], "draining", consumeTheEndOfATierDrain); err != nil {
		t.Errorf("the operator removes the end-tier-drain annotation: %v, want it admitted", err)
	}
	if got := getProfileForPolicy(ctx, t, admin, "draining").Annotations; len(got) != 1 || got[boundProfilePolicyOtherAnnotation] != "kept" {
		t.Errorf("after the operator removed the end-tier-drain annotation: annotations %v, want only the other annotation", got)
	}

	// The hook's delete. The operator's finalizer holds
	// the profile, as in an install, and the operator's write that removes it
	// passes on a profile that is being deleted.
	if err := patchProfile(ctx, t, admin, operator, "for-the-hook", addTheOperatorFinalizer); err != nil {
		t.Fatalf("the operator adds its finalizer: %v, want it admitted", err)
	}
	if err := clients[teamBindingPolicyHook].Delete(ctx, boundProfileForPolicy("for-the-hook")); err != nil {
		t.Fatalf("the hook's delete: %v, want it admitted", err)
	}
	if held := getProfileForPolicy(ctx, t, admin, "for-the-hook"); held.DeletionTimestamp == nil {
		t.Fatal("after the hook's delete the profile has no deletionTimestamp")
	}
	if err := patchProfile(ctx, t, admin, operator, "for-the-hook", removeTheOperatorFinalizer); err != nil {
		t.Errorf("the operator removes its finalizer from a profile that is being deleted: %v, want it admitted", err)
	}
	var gone agentv1alpha1.AgentProfile
	if err := admin.Get(ctx, client.ObjectKey{Namespace: teamBindingPolicyNamespace, Name: "for-the-hook"}, &gone); !apierrors.IsNotFound(err) {
		t.Errorf("after the hook's delete and the operator's write: %v, want the profile gone", err)
	}

	// A profile with no mark before and after is not matched.
	writer := clients[teamBindingPolicyWriter]
	if err := writer.Create(ctx, plainProfileForPolicy("free")); err != nil {
		t.Errorf("a create of a plain profile: %v, want it admitted", err)
	}
	if err := changeProfile(ctx, t, admin, writer, "free", changeProfileSpec); err != nil {
		t.Errorf("a change of a plain profile: %v, want it admitted", err)
	}
	if err := writer.Delete(ctx, plainProfileForPolicy("free")); err != nil {
		t.Errorf("a delete of a plain profile: %v, want it admitted", err)
	}

	// The delete of each profile of a namespace, the namespace controller's
	// request for a namespace that is deleted: the policy refuses it for the
	// bound profiles.
	err := clients[boundProfilePolicyNamespaceController].DeleteAllOf(ctx, &agentv1alpha1.AgentProfile{}, client.InNamespace(teamBindingPolicyNamespace))
	if !isBoundProfilePolicyRefusal(err) {
		t.Errorf("the namespace controller deletes each profile of the namespace: %v, want the policy's refusal", err)
	}
	if left := getProfileForPolicy(ctx, t, admin, "before"); left.DeletionTimestamp != nil {
		t.Error("after the refused delete of each profile, the bound profile is being deleted")
	}
}

// TestTheBoundProfilePolicyAdmitsEachWriteOfANamedPrincipal runs the policy
// with a list of principals in the form of the chart's copy. A named user and
// a named ServiceAccount create a bound profile, change it, write its status,
// take the mark off and set it again. The named user also creates one in
// another namespace, and deletes one. Each other identity with a role for the
// kind is refused: the user that applies the chart when the list does not name
// it, a name that differs from a named one only in letter case, a name that
// starts with a named one, a user in a group with the name of a named user,
// and an admin (system:masters). The exceptions hold beside the list, and
// the hook's delete also in another namespace.
func TestTheBoundProfilePolicyAdmitsEachWriteOfANamedPrincipal(t *testing.T) {
	const (
		namedUser    = "ana@example.com"
		otherCase    = "Ana@example.com"
		longerName   = "ana@example.com.au"
		groupMember  = "bo@example.com" + teamBindingPolicyGroupMark + namedUser
		namedAccount = "system:serviceaccount:" + teamBindingPolicyNamespace + ":" + teamBindingPolicyWriter
	)
	ctx, admin, clients := boundProfilePolicyIdentities(t, namedUser, otherCase, longerName, groupMember, teamBindingPolicyApplier)
	applyBoundProfilePolicy(ctx, t, admin, []string{namedUser, namedAccount})
	awaitBoundProfilePolicy(ctx, t, admin, clients[teamBindingPolicyApplier])

	named := map[string]string{namedUser: "by-user", teamBindingPolicyWriter: "by-account"}
	for who, profile := range named {
		c := clients[who]
		if err := c.Create(ctx, boundProfileForPolicy(profile)); err != nil {
			t.Errorf("%s, a create: %v, want it admitted", who, err)
			continue
		}
		for _, write := range []struct {
			what string
			do   func() error
		}{
			{"a change of the spec", func() error { return changeProfile(ctx, t, admin, c, profile, changeProfileSpec) }},
			{"an update of the status", func() error { return writeProfileStatus(ctx, t, admin, c, profile, setProfileStatus) }},
			{"a patch that takes the mark off", func() error { return patchProfile(ctx, t, admin, c, profile, takeTheMarkOff) }},
			{"a change that sets the mark again", func() error { return changeProfile(ctx, t, admin, c, profile, setTheMark) }},
		} {
			if err := write.do(); err != nil {
				t.Errorf("%s, %s: %v, want it admitted", who, write.what, err)
			}
		}
	}
	elsewhere := boundProfileForPolicy("elsewhere")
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
			if !isBoundProfilePolicyRefusal(err) {
				t.Errorf("%s, %s: %v, want the policy's refusal", who, what, err)
			}
		}
		refused(c.Create(ctx, boundProfileForPolicy("not-named")), "a create")
		notNamedElsewhere := boundProfileForPolicy("not-named")
		notNamedElsewhere.Namespace = teamBindingPolicyOtherNamespace
		refused(c.Create(ctx, notNamedElsewhere), "a create in another namespace")
		if who != teamBindingPolicyHook {
			refused(c.Delete(ctx, elsewhere), "a delete in another namespace")
		}
		refused(changeProfile(ctx, t, admin, c, "by-user", labelProfile), "a change of a label only")
		refused(patchProfile(ctx, t, admin, c, "by-user", takeTheMarkOff), "a patch that takes the mark off")
	}

	// The exceptions hold beside the list.
	operator := clients[teamBindingPolicyChartOperator]
	if err := writeProfileStatus(ctx, t, admin, operator, "by-account", setProfileStatus); err != nil {
		t.Errorf("the operator's update of the status: %v, want it admitted", err)
	}
	if err := clients[teamBindingPolicyHook].Delete(ctx, boundProfileForPolicy("by-account")); err != nil {
		t.Errorf("the hook's delete: %v, want it admitted", err)
	}
	// The policy admits the hook's delete in each namespace. In an install,
	// the hook's Role holds the hook to the release's namespace; here each
	// identity has a role in each namespace.
	if err := clients[teamBindingPolicyHook].Delete(ctx, elsewhere); err != nil {
		t.Errorf("the hook's delete in another namespace: %v, want it admitted by the policy", err)
	}

	// A delete with foreground propagation by a named principal is admitted,
	// and the API server holds the profile with a finalizer. The update that
	// removes the finalizer is the garbage collector's in a cluster. The
	// policy refuses it as each other update, also for the operator, whose
	// exception is its own finalizer only. So the profile stays until a named
	// principal removes the finalizer.
	if err := clients[namedUser].Delete(ctx, boundProfileForPolicy("by-user"), client.PropagationPolicy(metav1.DeletePropagationForeground)); err != nil {
		t.Fatalf("a foreground delete by a named principal: %v, want it admitted", err)
	}
	held := getProfileForPolicy(ctx, t, admin, "by-user")
	if held.DeletionTimestamp == nil || len(held.Finalizers) != 1 || held.Finalizers[0] != metav1.FinalizerDeleteDependents {
		t.Fatalf("after the foreground delete: deletionTimestamp %v, finalizers %v, want the profile held by %s",
			held.DeletionTimestamp, held.Finalizers, metav1.FinalizerDeleteDependents)
	}
	for _, who := range []string{teamBindingPolicyCollector, teamBindingPolicyChartOperator} {
		if err := patchProfile(ctx, t, admin, clients[who], "by-user", removeEachFinalizer); !isBoundProfilePolicyRefusal(err) {
			t.Errorf("%s removes the finalizer of the foreground delete: %v, want the policy's refusal", who, err)
		}
	}
	if err := patchProfile(ctx, t, admin, clients[namedUser], "by-user", removeEachFinalizer); err != nil {
		t.Errorf("a named principal removes the finalizer: %v, want it admitted", err)
	}
	var gone agentv1alpha1.AgentProfile
	if err := admin.Get(ctx, client.ObjectKey{Namespace: teamBindingPolicyNamespace, Name: "by-user"}, &gone); !apierrors.IsNotFound(err) {
		t.Errorf("after the finalizer is removed: %v, want the profile gone", err)
	}
}
