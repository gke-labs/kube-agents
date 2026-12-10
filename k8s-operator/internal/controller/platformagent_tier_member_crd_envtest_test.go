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
	tierMemberTestNamespace = "tier-member-crd-rules"
	// tierMemberUserField and tierMemberUserWords must both be in a refusal
	// of the pattern of the user of the first tier member.
	tierMemberUserField = "spec.tiers.membership[0].user"
	tierMemberUserWords = "should match"
	// The pattern of the user of a tier member in this release's CRD, and
	// the pattern that the field had before it.
	tierMemberUserPattern        = `^[^,=\s\v\x85\p{Z}]+$`
	tierMemberUserEarlierPattern = `^[^,=\s]+$`
)

// platformAgentWithTierMember is a PlatformAgent the CRD accepts, with one
// tier member whose user is the given value.
func platformAgentWithTierMember(namespace, name, user string) *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   envtestHarnessProject,
				Location:    envtestHarnessLocation,
				ClusterName: envtestHarnessCluster,
			},
			Tiers: &agentv1alpha1.PlatformAgentTiersSpec{
				Membership: []agentv1alpha1.TierMember{{Backend: "slack", User: user, Tier: "write"}},
			},
		},
	}
}

// refusedByTheTierMemberUserPattern says if err is the API server's refusal
// of the user of a tier member for its pattern.
func refusedByTheTierMemberUserPattern(err error) bool {
	return apierrors.IsInvalid(err) && strings.Contains(err.Error(), ".user") && strings.Contains(err.Error(), tierMemberUserWords)
}

// The API server holds the pattern of the user of a tier member: it accepts
// each user of the first list, and it refuses each user of the second list at
// that field, with the words of the pattern rule. A refusal for another
// reason fails the case.
func TestThePlatformAgentCRDHoldsTheUserPatternOfATierMember(t *testing.T) {
	c, _ := startEnvtest(t)
	ctx := context.Background()
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: tierMemberTestNamespace}}); err != nil {
		t.Fatalf("namespace: %v", err)
	}

	accepted := []struct{ name, user string }{
		{"a Slack user id", "U0ABC123"},
		{"an email address", "ana@example.com"},
		{"an id with a dot, a hyphen, an underscore and a plus sign", "a.b-c_d+e"},
		{"a user with a letter that is not ASCII", "zo\u00eb@example.com"},
		{"a user of 128 characters", strings.Repeat("u", 128)},
	}
	for i, tc := range accepted {
		t.Run("accepted: "+tc.name, func(t *testing.T) {
			agent := platformAgentWithTierMember(tierMemberTestNamespace, fmt.Sprintf("accepted-%d", i), tc.user)
			if err := c.Create(ctx, agent); err != nil {
				t.Fatalf("the API server refused it: %v", err)
			}
		})
	}

	refused := []struct{ name, user string }{
		{"a user with a comma", "ana,ben"},
		{"a user with an equals sign", "ana=ben"},
		{"a user with a space", "ana ben"},
		{"a user with a tab", "ana\tben"},
		{"a user with a newline", "ana\nben"},
		{"a user with a form feed", "ana\fben"},
		{"a user with a carriage return", "ana\rben"},
		{"a user with a vertical tab", "ana\vben"},
		{"a user with a next line character", "ana\u0085ben"},
		{"a user with a no-break space", "ana\u00a0ben"},
		{"a user that is one no-break space", "\u00a0"},
		{"a user with an em space", "ana\u2003ben"},
		{"a user with a line separator", "ana\u2028ben"},
		{"a user with a paragraph separator", "ana\u2029ben"},
		{"a user with an ideographic space", "ana\u3000ben"},
	}
	for i, tc := range refused {
		t.Run("refused: "+tc.name, func(t *testing.T) {
			err := c.Create(ctx, platformAgentWithTierMember(tierMemberTestNamespace, fmt.Sprintf("refused-%d", i), tc.user))
			if err == nil {
				t.Fatal("the API server accepted it")
			}
			if !apierrors.IsInvalid(err) {
				t.Fatalf("the refusal is not an Invalid error: %v", err)
			}
			if !strings.Contains(err.Error(), tierMemberUserField) || !strings.Contains(err.Error(), tierMemberUserWords) {
				t.Fatalf("the refusal does not name %q with the words %q: %v", tierMemberUserField, tierMemberUserWords, err)
			}
		})
	}
}

// platformAgentCRDWithTheEarlierUserPattern is this release's PlatformAgent
// CRD with the pattern of the user of a tier member swapped for the earlier
// one, so a test can create what an install of an earlier release can hold,
// then move the CRD to this release's under it.
func platformAgentCRDWithTheEarlierUserPattern(t *testing.T) (earlier []byte, full map[string]any) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(envtestCRDDir, platformAgentCRDFile))
	if err != nil {
		t.Fatalf("reading the CRD: %v", err)
	}
	if err := yaml.Unmarshal(raw, &full); err != nil {
		t.Fatalf("parsing the CRD: %v", err)
	}
	line := "pattern: " + tierMemberUserPattern + "\n"
	if got := strings.Count(string(raw), line); got != 1 {
		t.Fatalf("the CRD file has the pattern of the user of a tier member %d times, want 1; the fixture would not be an upgrade", got)
	}
	return []byte(strings.Replace(string(raw), line, "pattern: "+tierMemberUserEarlierPattern+"\n", 1)), full
}

// A PlatformAgent that holds a tier member under the earlier pattern stays
// writable after the CRD moves to this release's pattern: the API server
// does not check a stored member that an update leaves as it is. The pattern
// holds for each new member: a new PlatformAgent with such a user is
// refused, and so is an update that adds such a member.
func TestAStoredTierMemberStaysWritableAfterTheCRDGetsTheUserPattern(t *testing.T) {
	earlier, full := platformAgentCRDWithTheEarlierUserPattern(t)
	crdDir := t.TempDir()
	if err := os.WriteFile(filepath.Join(crdDir, platformAgentCRDFile), earlier, 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, scheme := startEnvtestConfigWithCRDs(t, crdDir)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	const ns = "tier-member-crd-upgrade"
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}}); err != nil {
		t.Fatal(err)
	}
	// A user id with a no-break space after it, as a paste can leave it.
	const stored = "U0ABC123\u00a0"
	if err := c.Create(ctx, platformAgentWithTierMember(ns, "stored", stored)); err != nil {
		t.Fatalf("creating the PlatformAgent under the earlier CRD: %v", err)
	}

	live := &unstructured.Unstructured{}
	live.SetGroupVersionKind(schema.GroupVersionKind{Group: "apiextensions.k8s.io", Version: "v1", Kind: "CustomResourceDefinition"})
	if err := c.Get(ctx, client.ObjectKey{Name: platformAgentCRDName}, live); err != nil {
		t.Fatalf("reading the served CRD: %v", err)
	}
	live.Object["spec"] = full["spec"]
	if err := c.Update(ctx, live); err != nil {
		t.Fatalf("moving the CRD to this release's: %v", err)
	}

	// The pattern is in force once a new PlatformAgent with such a user is
	// refused. Until the server takes the new CRD such a create is still
	// admitted, so each try has its own name and an admitted one is deleted.
	deadline := time.Now().Add(crdSettleTimeout)
	for i := 0; ; i++ {
		probe := platformAgentWithTierMember(ns, fmt.Sprintf("new-%03d", i), stored)
		err := c.Create(ctx, probe)
		if refusedByTheTierMemberUserPattern(err) {
			break
		}
		if err != nil {
			t.Fatalf("a new PlatformAgent with such a user: %v", err)
		}
		if err := c.Delete(ctx, probe); err != nil {
			t.Fatalf("deleting a PlatformAgent admitted under the earlier CRD: %v", err)
		}
		if time.Now().After(deadline) {
			t.Fatalf("the pattern was not in force after %s", crdSettleTimeout)
		}
		time.Sleep(crdSettlePoll)
	}

	get := func() *agentv1alpha1.PlatformAgent {
		t.Helper()
		var agent agentv1alpha1.PlatformAgent
		if err := c.Get(ctx, client.ObjectKey{Namespace: ns, Name: "stored"}, &agent); err != nil {
			t.Fatalf("get: %v", err)
		}
		return &agent
	}

	agent := get()
	agent.Spec.Harness.Location = "another-location"
	if err := c.Update(ctx, agent); err != nil {
		t.Errorf("an update of another field, with the stored member as it is: %v", err)
	}

	agent = get()
	agent.Finalizers = append(agent.Finalizers, "tier-member.test/finalizer")
	if err := c.Update(ctx, agent); err != nil {
		t.Errorf("an update that adds a finalizer: %v", err)
	}

	agent = get()
	agent.Spec.Tiers.Membership = append(agent.Spec.Tiers.Membership, agentv1alpha1.TierMember{Backend: "slack", User: "U0DEF456", Tier: "write"})
	if err := c.Update(ctx, agent); err != nil {
		t.Errorf("an update that adds a member the pattern takes: %v", err)
	}

	agent = get()
	agent.Spec.Tiers.Membership = append(agent.Spec.Tiers.Membership, agentv1alpha1.TierMember{Backend: "slack", User: "U0GHI789\u00a0", Tier: "write"})
	if err := c.Update(ctx, agent); !refusedByTheTierMemberUserPattern(err) {
		t.Errorf("an update that adds a member with such a user: %v, want the refusal of the pattern", err)
	}

	agent = get()
	if got := agent.Spec.Tiers.Membership[0].User; got != stored {
		t.Errorf("the stored member's user is %q, want it as it was stored", got)
	}
	agent.Finalizers = nil
	if err := c.Update(ctx, agent); err != nil {
		t.Errorf("an update that removes the finalizer: %v", err)
	}
	if err := c.Delete(ctx, agent); err != nil {
		t.Errorf("the delete of the PlatformAgent: %v", err)
	}
}
