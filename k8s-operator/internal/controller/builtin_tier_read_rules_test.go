package controller

import (
	"reflect"
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The operator's tiers file reads a Tier's name and mode only, so the
// built-in tiers render the same file with their read rules as without them:
// with tier identity off, giving them rules changes no operator output
// (#9517).
func TestTheTiersFileIgnoresATiersPermissions(t *testing.T) {
	builtin := func(rules []agentv1alpha1.TierRule) []agentv1alpha1.Tier {
		var tiers []agentv1alpha1.Tier
		for name, mode := range map[string]string{"read": agentv1alpha1.TierModeInteractive, "unattended": agentv1alpha1.TierModeUnattended} {
			tier := agentv1alpha1.Tier{
				ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "kubeagents-system"},
				Spec:       agentv1alpha1.TierSpec{Mode: mode, WriteMode: agentv1alpha1.TierWriteModePropose},
			}
			if rules != nil {
				tier.Spec.Permissions = &agentv1alpha1.TierPermissions{Kubernetes: &agentv1alpha1.TierKubernetesPermissions{Rules: rules}}
			}
			tiers = append(tiers, tier)
		}
		return tiers
	}
	without, err := buildA2ATiersConfigMap(a2aTestAgent(), builtin(nil))
	if err != nil {
		t.Fatal(err)
	}
	with, err := buildA2ATiersConfigMap(a2aTestAgent(), builtin(loadBuiltinTierReadRules(t)))
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(without, with) {
		t.Errorf("the tiers file changed with the built-in tiers' read rules:\n without %v\n with    %v", without.Data, with.Data)
	}
}
