package controller

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	teamBindingTestNamespace = "teambinding-crd-rules"
	// teamBindingRefusedNamespaceMessage is the message of the CRD rule that
	// refuses the default namespace and the three kube- system namespaces.
	teamBindingRefusedNamespaceMessage = "a binding can't list the default, kube-system, kube-public or kube-node-lease namespace"
	teamBindingCRDFile                 = "kubeagents.x-k8s.io_teambindings.yaml"
	teamBindingCRDName                 = "teambindings.kubeagents.x-k8s.io"
	// teamBindingMemberUserWords must be in a refusal of the pattern of the
	// user of a member.
	teamBindingMemberUserWords = "should match"
	// The pattern of the user of a member in this release's CRD, and the
	// pattern that the field had before it.
	teamBindingMemberUserPattern        = `^[^,=\s\v\x85\p{Z}]+$`
	teamBindingMemberUserEarlierPattern = `^[^,=\s]+$`
)

// validTeamBinding is a binding the CRD accepts: one member, and one cluster
// with one namespace. Each refused case below changes one thing of it.
func validTeamBinding(name string) *agentv1alpha1.TeamBinding {
	return &agentv1alpha1.TeamBinding{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: teamBindingTestNamespace},
		Spec: agentv1alpha1.TeamBindingSpec{
			Members: []agentv1alpha1.TeamBindingMember{{Backend: "slack", User: "U0ABC123"}},
			Clusters: []agentv1alpha1.TeamBindingCluster{{
				Name:       "prod",
				Cluster:    agentv1alpha1.ScopeClusterRef{ProjectID: "team-project", Location: "us-central1", ClusterName: "prod-cluster"},
				Namespaces: []agentv1alpha1.TeamBindingNamespace{"payments"},
			}},
		},
	}
}

func teamBindingMembers(n int) []agentv1alpha1.TeamBindingMember {
	members := make([]agentv1alpha1.TeamBindingMember, 0, n)
	for i := range n {
		members = append(members, agentv1alpha1.TeamBindingMember{Backend: "slack", User: fmt.Sprintf("U%04d", i)})
	}
	return members
}

func teamBindingClusters(n int) []agentv1alpha1.TeamBindingCluster {
	clusters := make([]agentv1alpha1.TeamBindingCluster, 0, n)
	for i := range n {
		clusters = append(clusters, agentv1alpha1.TeamBindingCluster{
			Name:       fmt.Sprintf("cluster-%d", i),
			Cluster:    agentv1alpha1.ScopeClusterRef{ProjectID: "team-project", Location: "us-central1", ClusterName: fmt.Sprintf("cluster-%d", i)},
			Namespaces: []agentv1alpha1.TeamBindingNamespace{"payments"},
		})
	}
	return clusters
}

func teamBindingNamespaces(n int) []agentv1alpha1.TeamBindingNamespace {
	namespaces := make([]agentv1alpha1.TeamBindingNamespace, 0, n)
	for i := range n {
		namespaces = append(namespaces, agentv1alpha1.TeamBindingNamespace(fmt.Sprintf("team-%d", i)))
	}
	return namespaces
}

// The API server holds each rule of the TeamBinding CRD: it accepts a binding
// at each limit, and it refuses each case below at the field the rule is on,
// with the words of that rule. A refusal for another reason fails the case.
func TestTheTeamBindingCRDRules(t *testing.T) {
	c, _ := startEnvtest(t)
	ctx := context.Background()
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: teamBindingTestNamespace}}); err != nil {
		t.Fatalf("namespace: %v", err)
	}

	accepted := []struct {
		name   string
		change func(*agentv1alpha1.TeamBinding)
	}{
		{"one member, one cluster and one namespace", func(*agentv1alpha1.TeamBinding) {}},
		{"200 members", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members = teamBindingMembers(200) }},
		{"8 clusters", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters = teamBindingClusters(8) }},
		{"32 namespaces", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Namespaces = teamBindingNamespaces(32) }},
		{"a user of 128 characters", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = strings.Repeat("u", 128) }},
		{"a user with a letter that is not ASCII", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "zo\u00eb@example.com" }},
		{"one member on each backend of the list", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Members = nil
			for _, backend := range []string{"gchat", "slack", "teams", "discord", "a2a-google", "a2a-entra"} {
				b.Spec.Members = append(b.Spec.Members, agentv1alpha1.TeamBindingMember{Backend: backend, User: "ana"})
			}
		}},
		{"one person on two backends", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Members = []agentv1alpha1.TeamBindingMember{{Backend: "slack", User: "ana"}, {Backend: "gchat", User: "ana"}}
		}},
		{"a namespace and a cluster name of 63 characters", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Clusters[0].Name = strings.Repeat("a", 63)
			b.Spec.Clusters[0].Namespaces = []agentv1alpha1.TeamBindingNamespace{agentv1alpha1.TeamBindingNamespace(strings.Repeat("n", 63))}
		}},
		{"a namespace whose name only starts with a refused name", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Clusters[0].Namespaces = []agentv1alpha1.TeamBindingNamespace{"default-team", "kube-system-2"}
		}},
		// The three cases below hold what the CRD does today, so that a
		// change of it shows here. The API server compares the two keys of a
		// member as text: two ids that differ only in case are two members.
		// The lists of clusters and of namespaces are atomic, and no rule
		// compares their items.
		{"two members whose ids differ only in case", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Members = []agentv1alpha1.TeamBindingMember{{Backend: "gchat", User: "Ana@example.com"}, {Backend: "gchat", User: "ana@example.com"}}
		}},
		{"one namespace two times in one cluster", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Clusters[0].Namespaces = []agentv1alpha1.TeamBindingNamespace{"payments", "payments"}
		}},
		{"two clusters with one name", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Clusters = teamBindingClusters(2)
			b.Spec.Clusters[1].Name = b.Spec.Clusters[0].Name
		}},
	}
	for i, tc := range accepted {
		t.Run("accepted: "+tc.name, func(t *testing.T) {
			b := validTeamBinding(fmt.Sprintf("accepted-%d", i))
			tc.change(b)
			if err := c.Create(ctx, b); err != nil {
				t.Fatalf("the API server refused it: %v", err)
			}
		})
	}

	refused := []struct {
		name   string
		change func(*agentv1alpha1.TeamBinding)
		// field and words must both be in the refusal.
		field, words string
	}{
		{"no member", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members = []agentv1alpha1.TeamBindingMember{} },
			"spec.members", "at least 1 items"},
		{"201 members", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members = teamBindingMembers(201) },
			"spec.members", "at most 200 items"},
		{"a backend that is not on the list", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].Backend = "email" },
			"spec.members[0].backend", "Unsupported value"},
		{"a member with no user", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "" },
			"spec.members[0].user", "at least 1 chars long"},
		{"a user of 129 characters", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = strings.Repeat("u", 129) },
			"spec.members[0].user", "Too long"},
		{"a user with a comma", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana,ben" },
			"spec.members[0].user", "should match"},
		{"a user with an equals sign", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana=ben" },
			"spec.members[0].user", "should match"},
		{"a user with a space", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana ben" },
			"spec.members[0].user", "should match"},
		{"a user with a tab", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana\tben" },
			"spec.members[0].user", "should match"},
		{"a user with a newline", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana\nben" },
			"spec.members[0].user", "should match"},
		{"a user with a carriage return", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana\rben" },
			"spec.members[0].user", "should match"},
		{"a user with a form feed", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana\fben" },
			"spec.members[0].user", "should match"},
		{"a user with a vertical tab", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana\vben" },
			"spec.members[0].user", "should match"},
		{"a user with a next line character", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana\u0085ben" },
			"spec.members[0].user", "should match"},
		{"a user with a no-break space", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana\u00a0ben" },
			"spec.members[0].user", "should match"},
		{"a user that is one no-break space", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "\u00a0" },
			"spec.members[0].user", "should match"},
		{"a user with an em space", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana\u2003ben" },
			"spec.members[0].user", "should match"},
		{"a user with a line separator", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana\u2028ben" },
			"spec.members[0].user", "should match"},
		{"a user with a paragraph separator", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana\u2029ben" },
			"spec.members[0].user", "should match"},
		{"a user with an ideographic space", func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].User = "ana\u3000ben" },
			"spec.members[0].user", "should match"},
		{"one person two times", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Members = []agentv1alpha1.TeamBindingMember{{Backend: "slack", User: "ana"}, {Backend: "slack", User: "ana"}}
		}, "spec.members[1]", "Duplicate value"},
		{"no cluster", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters = []agentv1alpha1.TeamBindingCluster{} },
			"spec.clusters", "at least 1 items"},
		{"9 clusters", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters = teamBindingClusters(9) },
			"spec.clusters", "at most 8 items"},
		{"a cluster with no name", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Name = "" },
			"spec.clusters[0].name", "at least 1 chars long"},
		{"a cluster name of 64 characters", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Name = strings.Repeat("a", 64) },
			"spec.clusters[0].name", "Too long"},
		{"a cluster name with an upper case letter", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Name = "Prod" },
			"spec.clusters[0].name", "should match"},
		{"a cluster name with an underscore", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Name = "prod_1" },
			"spec.clusters[0].name", "should match"},
		{"a cluster name that starts with a hyphen", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Name = "-prod" },
			"spec.clusters[0].name", "should match"},
		{"a cluster name that ends with a hyphen", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Name = "prod-" },
			"spec.clusters[0].name", "should match"},
		{"a project id that is no project id", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Cluster.ProjectID = "Team Project" },
			"spec.clusters[0].cluster.projectId", "should match"},
		{"a location that is no location", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Cluster.Location = "US/central" },
			"spec.clusters[0].cluster.location", "should match"},
		{"a cluster name of the cluster that is no name", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Cluster.ClusterName = "prod.cluster" },
			"spec.clusters[0].cluster.clusterName", "should match"},
		{"a project id of 64 characters", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Cluster.ProjectID = strings.Repeat("p", 64) },
			"spec.clusters[0].cluster.projectId", "Too long"},
		{"a location of 64 characters", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Cluster.Location = strings.Repeat("l", 64) },
			"spec.clusters[0].cluster.location", "Too long"},
		{"a cluster name of the cluster of 64 characters", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Cluster.ClusterName = strings.Repeat("c", 64) },
			"spec.clusters[0].cluster.clusterName", "Too long"},
		{"no namespace", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Clusters[0].Namespaces = []agentv1alpha1.TeamBindingNamespace{}
		},
			"spec.clusters[0].namespaces", "at least 1 items"},
		{"33 namespaces", func(b *agentv1alpha1.TeamBinding) { b.Spec.Clusters[0].Namespaces = teamBindingNamespaces(33) },
			"spec.clusters[0].namespaces", "at most 32 items"},
		{"an empty namespace name", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Clusters[0].Namespaces = []agentv1alpha1.TeamBindingNamespace{""}
		},
			"spec.clusters[0].namespaces[0]", "at least 1 chars long"},
		{"a namespace name of 64 characters", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Clusters[0].Namespaces = []agentv1alpha1.TeamBindingNamespace{agentv1alpha1.TeamBindingNamespace(strings.Repeat("n", 64))}
		}, "spec.clusters[0].namespaces[0]", "Too long"},
		{"a namespace name with an upper case letter", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Clusters[0].Namespaces = []agentv1alpha1.TeamBindingNamespace{"Payments"}
		},
			"spec.clusters[0].namespaces[0]", "should match"},
		{"a namespace name with a dot", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Clusters[0].Namespaces = []agentv1alpha1.TeamBindingNamespace{"pay.ments"}
		},
			"spec.clusters[0].namespaces[0]", "should match"},
		{"a namespace name that starts with a hyphen", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Clusters[0].Namespaces = []agentv1alpha1.TeamBindingNamespace{"-payments"}
		},
			"spec.clusters[0].namespaces[0]", "should match"},
		{"a namespace name that ends with a hyphen", func(b *agentv1alpha1.TeamBinding) {
			b.Spec.Clusters[0].Namespaces = []agentv1alpha1.TeamBindingNamespace{"payments-"}
		},
			"spec.clusters[0].namespaces[0]", "should match"},
	}
	for _, name := range []string{"default", "kube-system", "kube-public", "kube-node-lease"} {
		refused = append(refused, struct {
			name         string
			change       func(*agentv1alpha1.TeamBinding)
			field, words string
		}{"the namespace " + name, func(b *agentv1alpha1.TeamBinding) {
			// The refused name is the second item, so the rule is seen on each item of the list.
			b.Spec.Clusters[0].Namespaces = []agentv1alpha1.TeamBindingNamespace{"payments", agentv1alpha1.TeamBindingNamespace(name)}
		}, "spec.clusters[0].namespaces[1]", teamBindingRefusedNamespaceMessage})
	}
	// Backends the enum does not list, and a listed one in another letter
	// case. A backend below that is added to the enum makes its case fail.
	for _, backend := range []string{"a2a", "console", "Teams", "inject", "trigger", "Slack"} {
		refused = append(refused, struct {
			name         string
			change       func(*agentv1alpha1.TeamBinding)
			field, words string
		}{"the backend " + backend, func(b *agentv1alpha1.TeamBinding) { b.Spec.Members[0].Backend = backend },
			"spec.members[0].backend", "Unsupported value"})
	}
	// The pattern of each field below refuses a dot and an upper case letter
	// at the start, in the middle and at the end of the value. Each value has
	// one flaw.
	type patternField struct {
		name, field string
		set         func(*agentv1alpha1.TeamBinding, string)
	}
	patternFields := []patternField{
		{"a cluster name", "spec.clusters[0].name",
			func(b *agentv1alpha1.TeamBinding, v string) { b.Spec.Clusters[0].Name = v }},
		{"a namespace name", "spec.clusters[0].namespaces[0]",
			func(b *agentv1alpha1.TeamBinding, v string) {
				b.Spec.Clusters[0].Namespaces = []agentv1alpha1.TeamBindingNamespace{agentv1alpha1.TeamBindingNamespace(v)}
			}},
		{"a project id", "spec.clusters[0].cluster.projectId",
			func(b *agentv1alpha1.TeamBinding, v string) { b.Spec.Clusters[0].Cluster.ProjectID = v }},
		{"a location", "spec.clusters[0].cluster.location",
			func(b *agentv1alpha1.TeamBinding, v string) { b.Spec.Clusters[0].Cluster.Location = v }},
		{"a cluster name of the cluster", "spec.clusters[0].cluster.clusterName",
			func(b *agentv1alpha1.TeamBinding, v string) { b.Spec.Clusters[0].Cluster.ClusterName = v }},
	}
	patternForms := []struct{ name, value string }{
		{"a dot at the start", ".team-one"},
		{"an upper case letter at the start", "Team-one"},
		{"a dot in the middle", "team.one"},
		{"a dot at the end", "team-one."},
		{"an upper case letter in the middle", "teAm-one"},
		{"an upper case letter at the end", "team-onE"},
	}
	for _, f := range patternFields {
		for _, form := range patternForms {
			refused = append(refused, struct {
				name         string
				change       func(*agentv1alpha1.TeamBinding)
				field, words string
			}{f.name + " with " + form.name, func(b *agentv1alpha1.TeamBinding) { f.set(b, form.value) },
				f.field, "should match"})
		}
	}
	for i, tc := range refused {
		t.Run("refused: "+tc.name, func(t *testing.T) {
			b := validTeamBinding(fmt.Sprintf("refused-%d", i))
			tc.change(b)
			err := c.Create(ctx, b)
			if err == nil {
				t.Fatal("the API server accepted it")
			}
			if !apierrors.IsInvalid(err) {
				t.Fatalf("the refusal is not an Invalid error: %v", err)
			}
			if !strings.Contains(err.Error(), tc.field) || !strings.Contains(err.Error(), tc.words) {
				t.Fatalf("the refusal does not name %q with the words %q: %v", tc.field, tc.words, err)
			}
		})
	}

	// Each key of the kind is required. These cases have a key that is
	// absent, which a typed object cannot say. The two keys of a member have
	// no case: they are the keys of the list map, and the API server refuses
	// a CRD whose list map key is not required.
	absent := []struct {
		name  string
		spec  map[string]any
		field string
	}{
		{"no spec", nil, "spec"},
		{"no members key", map[string]any{"clusters": validTeamBindingClustersJSON()}, "spec.members"},
		{"no clusters key", map[string]any{"members": validTeamBindingMembersJSON()}, "spec.clusters"},
		{"a cluster with no cluster key", map[string]any{"members": validTeamBindingMembersJSON(),
			"clusters": []any{map[string]any{"name": "prod", "namespaces": []any{"payments"}}}}, "spec.clusters[0].cluster"},
		{"a cluster with no name key", map[string]any{"members": validTeamBindingMembersJSON(),
			"clusters": []any{map[string]any{"namespaces": []any{"payments"},
				"cluster": map[string]any{"projectId": "team-project", "location": "us-central1", "clusterName": "prod-cluster"}}}}, "spec.clusters[0].name"},
		{"a cluster with no namespaces key", map[string]any{"members": validTeamBindingMembersJSON(),
			"clusters": []any{map[string]any{"name": "prod",
				"cluster": map[string]any{"projectId": "team-project", "location": "us-central1", "clusterName": "prod-cluster"}}}}, "spec.clusters[0].namespaces"},
		{"a cluster with no location", map[string]any{"members": validTeamBindingMembersJSON(),
			"clusters": []any{map[string]any{"name": "prod", "namespaces": []any{"payments"},
				"cluster": map[string]any{"projectId": "team-project", "clusterName": "prod-cluster"}}}}, "spec.clusters[0].cluster.location"},
		{"a cluster with no cluster name", map[string]any{"members": validTeamBindingMembersJSON(),
			"clusters": []any{map[string]any{"name": "prod", "namespaces": []any{"payments"},
				"cluster": map[string]any{"projectId": "team-project", "location": "us-central1"}}}}, "spec.clusters[0].cluster.clusterName"},
		{"a cluster with no project id", map[string]any{"members": validTeamBindingMembersJSON(),
			"clusters": []any{map[string]any{"name": "prod", "namespaces": []any{"payments"},
				"cluster": map[string]any{"location": "us-central1", "clusterName": "prod-cluster"}}}}, "spec.clusters[0].cluster.projectId"},
	}
	for i, tc := range absent {
		t.Run("refused: "+tc.name, func(t *testing.T) {
			u := &unstructured.Unstructured{Object: map[string]any{}}
			u.SetGroupVersionKind(schema.GroupVersionKind{Group: agentv1alpha1.GroupVersion.Group, Version: agentv1alpha1.GroupVersion.Version, Kind: "TeamBinding"})
			u.SetNamespace(teamBindingTestNamespace)
			u.SetName(fmt.Sprintf("absent-%d", i))
			if tc.spec != nil {
				u.Object["spec"] = tc.spec
			}
			err := c.Create(ctx, u)
			if err == nil {
				t.Fatal("the API server accepted it")
			}
			if !apierrors.IsInvalid(err) {
				t.Fatalf("the refusal is not an Invalid error: %v", err)
			}
			if !strings.Contains(err.Error(), tc.field+": Required value") {
				t.Fatalf("the refusal does not say that %q is required: %v", tc.field, err)
			}
		})
	}

	// The kind is namespaced. Each create above sets a namespace, so no case
	// there fails if the CRD becomes cluster-scoped; this one does.
	t.Run("the kind is namespaced", func(t *testing.T) {
		namespaced, err := c.IsObjectNamespaced(&agentv1alpha1.TeamBinding{})
		if err != nil {
			t.Fatalf("the scope of the kind: %v", err)
		}
		if !namespaced {
			t.Fatal("the API server serves TeamBinding as a cluster-scoped kind")
		}
	})

	// A binding has no status: the CRD has no status subresource, so a
	// status write has no endpoint.
	t.Run("no status subresource", func(t *testing.T) {
		b := validTeamBinding("no-status")
		if err := c.Create(ctx, b); err != nil {
			t.Fatalf("create: %v", err)
		}
		if err := c.Status().Update(ctx, b); !apierrors.IsNotFound(err) {
			t.Fatalf("a status update is not refused as not found: %v", err)
		}
	})
}

func validTeamBindingMembersJSON() []any {
	return []any{map[string]any{"backend": "slack", "user": "U0ABC123"}}
}

func validTeamBindingClustersJSON() []any {
	return []any{map[string]any{
		"name":       "prod",
		"cluster":    map[string]any{"projectId": "team-project", "location": "us-central1", "clusterName": "prod-cluster"},
		"namespaces": []any{"payments"},
	}}
}

// refusedByTheTeamBindingMemberUserPattern says if err is the API server's
// refusal of the user of a member for its pattern.
func refusedByTheTeamBindingMemberUserPattern(err error) bool {
	return apierrors.IsInvalid(err) && strings.Contains(err.Error(), ".user") && strings.Contains(err.Error(), teamBindingMemberUserWords)
}

// teamBindingCRDWithTheEarlierUserPattern is this release's TeamBinding CRD
// with the pattern of the user of a member swapped for the earlier one, so a
// test can create what an install of an earlier release can hold, then move
// the CRD to this release's under it.
func teamBindingCRDWithTheEarlierUserPattern(t *testing.T) (earlier []byte, full map[string]any) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(envtestCRDDir, teamBindingCRDFile))
	if err != nil {
		t.Fatalf("reading the CRD: %v", err)
	}
	if err := yaml.Unmarshal(raw, &full); err != nil {
		t.Fatalf("parsing the CRD: %v", err)
	}
	line := "pattern: " + teamBindingMemberUserPattern + "\n"
	if got := strings.Count(string(raw), line); got != 1 {
		t.Fatalf("the CRD file has the pattern of the user of a member %d times, want 1; the fixture would not be an upgrade", got)
	}
	return []byte(strings.Replace(string(raw), line, "pattern: "+teamBindingMemberUserEarlierPattern+"\n", 1)), full
}

// A TeamBinding that holds a member under the earlier pattern stays writable
// after the CRD moves to this release's pattern: the API server does not
// check a stored member that an update leaves as it is. The pattern holds for
// each new member: a new TeamBinding with such a user is refused, and so is
// an update that adds such a member.
func TestAStoredTeamBindingMemberStaysWritableAfterTheCRDGetsTheUserPattern(t *testing.T) {
	earlier, full := teamBindingCRDWithTheEarlierUserPattern(t)
	crdDir := t.TempDir()
	if err := os.WriteFile(filepath.Join(crdDir, teamBindingCRDFile), earlier, 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, scheme := startEnvtestConfigWithCRDs(t, crdDir)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const ns = "teambinding-crd-upgrade"
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}}); err != nil {
		t.Fatal(err)
	}
	binding := func(name, user string) *agentv1alpha1.TeamBinding {
		b := validTeamBinding(name)
		b.Namespace = ns
		b.Spec.Members[0].User = user
		return b
	}
	// A user id with a no-break space after it, as a paste can leave it.
	const stored = "U0ABC123\u00a0"
	if err := c.Create(ctx, binding("stored", stored)); err != nil {
		t.Fatalf("creating the TeamBinding under the earlier CRD: %v", err)
	}

	live := &unstructured.Unstructured{}
	live.SetGroupVersionKind(schema.GroupVersionKind{Group: "apiextensions.k8s.io", Version: "v1", Kind: "CustomResourceDefinition"})
	if err := c.Get(ctx, client.ObjectKey{Name: teamBindingCRDName}, live); err != nil {
		t.Fatalf("reading the served CRD: %v", err)
	}
	live.Object["spec"] = full["spec"]
	if err := c.Update(ctx, live); err != nil {
		t.Fatalf("moving the CRD to this release's: %v", err)
	}

	// The pattern is in force once a new TeamBinding with such a user is
	// refused. Until the server takes the new CRD such a create is still
	// admitted, so each try has its own name and an admitted one is deleted.
	deadline := time.Now().Add(crdSettleTimeout)
	for i := 0; ; i++ {
		probe := binding(fmt.Sprintf("new-%03d", i), stored)
		err := c.Create(ctx, probe)
		if refusedByTheTeamBindingMemberUserPattern(err) {
			break
		}
		if err != nil {
			t.Fatalf("a new TeamBinding with such a user: %v", err)
		}
		if err := c.Delete(ctx, probe); err != nil {
			t.Fatalf("deleting a TeamBinding admitted under the earlier CRD: %v", err)
		}
		if time.Now().After(deadline) {
			t.Fatalf("the pattern was not in force after %s", crdSettleTimeout)
		}
		time.Sleep(crdSettlePoll)
	}

	get := func() *agentv1alpha1.TeamBinding {
		t.Helper()
		var b agentv1alpha1.TeamBinding
		if err := c.Get(ctx, client.ObjectKey{Namespace: ns, Name: "stored"}, &b); err != nil {
			t.Fatalf("get: %v", err)
		}
		return &b
	}

	b := get()
	b.Spec.Clusters[0].Namespaces = append(b.Spec.Clusters[0].Namespaces, "billing")
	if err := c.Update(ctx, b); err != nil {
		t.Errorf("an update of another field, with the stored member as it is: %v", err)
	}

	b = get()
	b.Finalizers = append(b.Finalizers, "teambinding-member.test/finalizer")
	if err := c.Update(ctx, b); err != nil {
		t.Errorf("an update that adds a finalizer: %v", err)
	}

	b = get()
	b.Spec.Members = append(b.Spec.Members, agentv1alpha1.TeamBindingMember{Backend: "slack", User: "U0DEF456"})
	if err := c.Update(ctx, b); err != nil {
		t.Errorf("an update that adds a member the pattern takes: %v", err)
	}

	b = get()
	b.Spec.Members = append(b.Spec.Members, agentv1alpha1.TeamBindingMember{Backend: "slack", User: "U0GHI789\u00a0"})
	if err := c.Update(ctx, b); !refusedByTheTeamBindingMemberUserPattern(err) {
		t.Errorf("an update that adds a member with such a user: %v, want the refusal of the pattern", err)
	}

	b = get()
	if got := b.Spec.Members[0].User; got != stored {
		t.Errorf("the stored member's user is %q, want it as it was stored", got)
	}
	b.Finalizers = nil
	if err := c.Update(ctx, b); err != nil {
		t.Errorf("an update that removes the finalizer: %v", err)
	}
	if err := c.Delete(ctx, b); err != nil {
		t.Errorf("the delete of the TeamBinding: %v", err)
	}
}
