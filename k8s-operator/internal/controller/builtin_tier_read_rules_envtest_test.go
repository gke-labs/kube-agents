package controller

import (
	"context"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/discovery"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// builtinTierReadRulesFile is the read rules the chart's built-in read and
// unattended Tiers carry with platformAgent.security.tierIdentity Enabled
// (#9517).
var builtinTierReadRulesFile = filepath.Join("..", "..", "..", "charts", "kube-agents", "files", "builtin-tier-read-rules.yaml")

// builtinTierReadsBeyondDiscovery are the resources the rules name that the
// envtest API server doesn't serve: metrics.k8s.io, an aggregated API that
// `kubectl top` reads, and the GitOps resources the operator's minimal reader
// ClusterRole grants (buildMinimalPlatformRole) for the GitOps skills.
var builtinTierReadsBeyondDiscovery = map[string]bool{
	"metrics.k8s.io/nodes":                       true,
	"metrics.k8s.io/pods":                        true,
	"argoproj.io/applications":                   true,
	"kustomize.toolkit.fluxcd.io/kustomizations": true,
	"source.toolkit.fluxcd.io/gitrepositories":   true,
	"source.toolkit.fluxcd.io/ocirepositories":   true,
	"configsync.gke.io/rootsyncs":                true,
	"configsync.gke.io/reposyncs":                true,
}

func loadBuiltinTierReadRules(t *testing.T) []agentv1alpha1.TierRule {
	t.Helper()
	raw, err := os.ReadFile(builtinTierReadRulesFile)
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Rules []agentv1alpha1.TierRule `json:"rules"`
	}
	if err := yaml.UnmarshalStrict(raw, &f); err != nil {
		t.Fatalf("%s: %v", builtinTierReadRulesFile, err)
	}
	if len(f.Rules) == 0 {
		t.Fatalf("%s holds no rules", builtinTierReadRulesFile)
	}
	return f.Rules
}

// tierRuleRefuses says whether the Tier CRD refuses a rule naming resource
// in group: the limits #9393 put in its validation.
func tierRuleRefuses(group, resource string) bool {
	for _, s := range []string{"/proxy", "/exec", "/attach", "/portforward"} {
		if strings.HasSuffix(resource, s) {
			return true
		}
	}
	return strings.HasPrefix(resource, "nodes/") ||
		group == "" && (resource == "secrets" || strings.HasPrefix(resource, "secrets/"))
}

// The built-in tiers' read rules are every resource the API server serves a
// read verb on, less what a Tier may not name, and nothing it doesn't serve
// but builtinTierReadsBeyondDiscovery. A Kubernetes bump that adds a resource fails here until
// the file names it, so with tier identity on the built-in tiers read what the
// broker reads today, CustomResourceDefinitions aside (#9517).
func TestTheBuiltinTierReadRulesMatchDiscovery(t *testing.T) {
	rules := loadBuiltinTierReadRules(t)
	cfg, _ := startEnvtestConfig(t)
	_, lists, err := discovery.NewDiscoveryClientForConfigOrDie(cfg).ServerGroupsAndResources()
	if err != nil {
		t.Fatal(err)
	}
	served := map[string]bool{}
	for _, l := range lists {
		group := ""
		if i := strings.Index(l.GroupVersion, "/"); i >= 0 {
			group = l.GroupVersion[:i]
		}
		for _, r := range l.APIResources {
			read := false
			for _, v := range r.Verbs {
				read = read || v == "get" || v == "list" || v == "watch"
			}
			if read && !tierRuleRefuses(group, r.Name) {
				served[group+"/"+r.Name] = true
			}
		}
	}
	named := map[string]bool{}
	for i, r := range rules {
		if got := strings.Join(r.Verbs, ","); got != "get,list,watch" {
			t.Errorf("rule %d verbs = %s, want get,list,watch", i, got)
		}
		if len(r.ResourceNames) != 0 {
			t.Errorf("rule %d names resources: the built-in tiers read every object", i)
		}
		for _, g := range r.APIGroups {
			for _, res := range r.Resources {
				k := g + "/" + res
				if named[k] {
					t.Errorf("%s is named twice", k)
				}
				named[k] = true
			}
		}
	}
	var missing, unknown, refused []string
	for k := range served {
		if !named[k] {
			missing = append(missing, k)
		}
	}
	for k := range named {
		g, res, _ := strings.Cut(k, "/")
		switch {
		case tierRuleRefuses(g, res):
			refused = append(refused, k)
		case !served[k] && !builtinTierReadsBeyondDiscovery[k]:
			unknown = append(unknown, k)
		}
	}
	sort.Strings(refused)
	if len(refused) > 0 {
		t.Errorf("%s names %v, which a Tier may not name", builtinTierReadRulesFile, refused)
	}
	sort.Strings(missing)
	sort.Strings(unknown)
	if len(missing) > 0 {
		t.Errorf("the API server serves reads on %v, which %s doesn't name: add them, or with tier identity on the built-in tiers read less than the broker does today", missing, builtinTierReadRulesFile)
	}
	if len(unknown) > 0 {
		t.Errorf("%s names %v, which the API server doesn't serve", builtinTierReadRulesFile, unknown)
	}
}

// The Tier CRD accepts both built-in tiers with the rules written out: within
// its limits on rules and lengths, and none it refuses.
func TestTheBuiltinTierReadRulesPassTheTierCRD(t *testing.T) {
	rules := loadBuiltinTierReadRules(t)
	cfg, scheme := startEnvtestConfig(t)
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	mustCreate(ctx, t, c, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: tierPermissionsNamespace}})
	for _, mode := range []string{agentv1alpha1.TierModeInteractive, agentv1alpha1.TierModeUnattended} {
		tier := tierWithRules("builtin-"+mode, rules...)
		tier.Spec.Mode = mode
		if err := c.Create(ctx, tier); err != nil {
			t.Errorf("the %s built-in tier with its read rules: %v", mode, err)
		}
	}
}
