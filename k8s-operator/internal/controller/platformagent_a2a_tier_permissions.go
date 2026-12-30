package controller

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"slices"
	"sort"
	"strings"

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The tiers' permission sets (#9329, #9366), rendered from each Tier's
// spec.permissions into two ConfigMaps of their own:
//
//   - <agent>-a2a-tier-permissions, key tier-permissions.json: each tier that
//     sets permissions, with its rules in a fixed order and their hash.
//     kube-proxy and the broker read it (#9367). It's never part of tiers.json:
//     capability.ParseTierFile reads that with unknown fields refused, so a
//     verifier, gateway or callout that hasn't rolled yet would drop the whole
//     file. It isn't in tiers.json's ConfigMap either, so a large set can't
//     stop tiers.json being applied.
//   - <agent>-tier-rbac: one ClusterRole per tier (<tier>.yaml), for the
//     customer's per-cluster provisioning to apply. The operator never writes
//     a ClusterRole with a tier's rules itself. Phase one renders no binding:
//     a binding needs the per-cluster tier ServiceAccount, which isn't
//     designed yet, and a binding to a guessed name would hand the rules to
//     whoever creates that account first.
//
// Both are rendered only while some tier sets permissions, so an install that
// sets none renders exactly as before.
//
// Size: a ConfigMap holds 1 MiB, and one Tier at the CRD's limits renders to
// more than that. Tiers are taken in name order until tierPermissionsBudget
// is spent; each one after that renders deny-all (no rules, and an error),
// which kube-proxy refuses every request, and its ClusterRole in the bundle
// has no rules. The TierPermissionsRendered condition names them.
const (
	a2aTierPermissionsKey = "tier-permissions.json"
	// tierPermissionsHashAnnotation is on each rendered ClusterRole: the
	// hash of the rules it was rendered from. A reader compares it as an
	// opaque string with the hash in tier-permissions.json.
	tierPermissionsHashAnnotation = "kubeagents.x-k8s.io/tier-permissions-hash"
	tierPermissionsTierLabel      = "kubeagents.x-k8s.io/tier"
	// tierRBACClusterRolePrefix starts each ClusterRole's name, which is
	// kubeagents-tier.<agent namespace>.<tier>: ClusterRoles are cluster-
	// scoped and tiers are per install, and neither name can hold a dot.
	tierRBACClusterRolePrefix    = "kubeagents-tier."
	tierRBACClusterRoleSeparator = "."
	tierClusterRoleKind          = "ClusterRole"
	// tierPermissionsBudget is what the rendered tiers may take of each
	// ConfigMap: each tier costs the larger of its JSON entry and its
	// ClusterRole YAML. Well under 1 MiB, leaving room for the keys and the
	// deny-all entries past it.
	tierPermissionsBudget = 700 * 1024
	// tierPermissionsFileCap is the most tier-permissions.json may take with
	// the deny-all entries past the budget, which the budget doesn't count.
	// Past it the render fails with an error naming the count (RenderFailed), rather than at
	// the ConfigMap's own 1 MiB limit with an opaque apply error.
	tierPermissionsFileCap = 960 * 1024

	tierPermissionsRenderedCondition  = "TierPermissionsRendered"
	tierPermissionsAllRendered        = "AllRendered"
	tierPermissionsOverBudget         = "OverBudget"
	tierPermissionsRenderFailed       = "RenderFailed"
	tierPermissionsAllRenderedFormat  = "%d tier(s) with permissions rendered"
	tierPermissionsRenderFailedFormat = "tier permissions not rendered, so the last rendered files stay in place: %v"
	// tierPermissionsMessageLimit keeps a failure's message well inside a
	// condition message's 32768 characters.
	tierPermissionsMessageLimit     = 1024
	tierPermissionsOverBudgetFormat = "tier(s) %s render deny-all: their rules don't fit the space left for tier permissions (about %d KiB), so they render with no rules; shorten those tiers' rules"
)

func a2aTierPermissionsName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-tier-permissions"
}

func tierRBACName(agent *agentv1alpha1.PlatformAgent) string { return agent.Name + "-tier-rbac" }

// The tier permissions file's mount in kube-proxy, whose task credential gate
// holds a profile worker's requests to its tier's rules (#9367), and in the
// credential broker, which refuses a narrowed tier's kubectl when it can't
// go through kube-proxy. The volume is optional: the ConfigMap exists only
// while some tier sets permissions, and a missing file narrows no tier. It's
// mounted as a whole directory (no subPath), so an edit reaches the file
// without a restart.
const (
	tierPermissionsVolume    = "a2a-tier-permissions"
	tierPermissionsMountPath = "/etc/a2a-tier-permissions"
	// kubeProxyTierPermissionsFileEnv is taskgate.TierPermissionsFileEnv.
	kubeProxyTierPermissionsFileEnv = "KUBE_PROXY_TIER_PERMISSIONS_FILE"
	// brokerTierPermissionsFileEnv is credential_proxy.py's
	// TIER_PERMISSIONS_FILE_ENV.
	brokerTierPermissionsFileEnv = "CREDENTIAL_PROXY_TIER_PERMISSIONS_FILE"
)

// tierPermissionsFilePath is where the file is read in either container.
func tierPermissionsFilePath() string {
	return tierPermissionsMountPath + "/" + a2aTierPermissionsKey
}

func tierPermissionsVolumeSource(agent *agentv1alpha1.PlatformAgent) corev1.Volume {
	return corev1.Volume{
		Name: tierPermissionsVolume,
		VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
			LocalObjectReference: corev1.LocalObjectReference{Name: a2aTierPermissionsName(agent)},
			Optional:             ptr.To(true),
		}},
	}
}

func tierPermissionsMount() corev1.VolumeMount {
	return corev1.VolumeMount{Name: tierPermissionsVolume, MountPath: tierPermissionsMountPath, ReadOnly: true}
}

// a2aTierPermissionsFile is tier-permissions.json: each tier that sets
// permissions, sorted by name.
type a2aTierPermissionsFile struct {
	Tiers []a2aTierPermissionsEntry `json:"tiers"`
}

// a2aTierPermissionsEntry is one tier. With Error set its rules are empty:
// the tier renders deny-all.
type a2aTierPermissionsEntry struct {
	Name       string                 `json:"name"`
	Hash       string                 `json:"hash"`
	Error      string                 `json:"error,omitempty"`
	Kubernetes a2aTierKubernetesRules `json:"kubernetes"`
}

type a2aTierKubernetesRules struct {
	Rules []a2aTierRule `json:"rules"`
}

// a2aTierRule is one canonical rule: every list sorted and without repeats.
type a2aTierRule struct {
	APIGroups     []string `json:"apiGroups"`
	Resources     []string `json:"resources"`
	ResourceNames []string `json:"resourceNames,omitempty"`
	Verbs         []string `json:"verbs"`
}

// canonicalTierRules puts rules in one order whatever order they were
// written in, so the same set always hashes the same: each list sorted and
// deduplicated, then the rules sorted by their JSON and deduplicated.
func canonicalTierRules(rules []agentv1alpha1.TierRule) []a2aTierRule {
	norm := func(in []string) []string {
		out := slices.Clone(in)
		sort.Strings(out)
		return slices.Compact(out)
	}
	type keyed struct {
		key  string
		rule a2aTierRule
	}
	var ks []keyed
	for _, r := range rules {
		c := a2aTierRule{APIGroups: norm(r.APIGroups), Resources: norm(r.Resources), Verbs: norm(r.Verbs)}
		if len(r.ResourceNames) > 0 {
			c.ResourceNames = norm(r.ResourceNames)
		}
		raw, _ := json.Marshal(c)
		ks = append(ks, keyed{string(raw), c})
	}
	sort.Slice(ks, func(i, j int) bool { return ks[i].key < ks[j].key })
	out := make([]a2aTierRule, 0, len(ks))
	for i, k := range ks {
		if i > 0 && k.key == ks[i-1].key {
			continue
		}
		out = append(out, k.rule)
	}
	return out
}

// tierRulesHash is "sha256:" and the hex digest of the canonical rules' JSON
// as Go encodes it. Readers treat it as opaque and only compare it.
func tierRulesHash(rules []a2aTierRule) string {
	raw, _ := json.Marshal(a2aTierKubernetesRules{Rules: rules})
	sum := sha256.Sum256(raw)
	return "sha256:" + hex.EncodeToString(sum[:])
}

// tierClusterRole is a tier's rendered ClusterRole: its canonical rules,
// with their hash as an annotation.
func tierClusterRole(namespace string, e a2aTierPermissionsEntry) *rbacv1.ClusterRole {
	rules := make([]rbacv1.PolicyRule, 0, len(e.Kubernetes.Rules))
	for _, r := range e.Kubernetes.Rules {
		rules = append(rules, rbacv1.PolicyRule{
			APIGroups: r.APIGroups, Resources: r.Resources, ResourceNames: r.ResourceNames, Verbs: r.Verbs,
		})
	}
	return &rbacv1.ClusterRole{
		TypeMeta: metav1.TypeMeta{APIVersion: rbacv1.SchemeGroupVersion.String(), Kind: tierClusterRoleKind},
		ObjectMeta: metav1.ObjectMeta{
			Name:        tierRBACClusterRolePrefix + namespace + tierRBACClusterRoleSeparator + e.Name,
			Labels:      map[string]string{labelPartOf: partOfKubeAgents, tierPermissionsTierLabel: e.Name},
			Annotations: map[string]string{tierPermissionsHashAnnotation: e.Hash},
		},
		Rules: rules,
	}
}

// tierPermissionsEntries are the tiers that set permissions, not being
// deleted, sorted by name, each costed against tierPermissionsBudget in that
// order. A tier past the budget renders deny-all. It returns the entries and
// the names of the tiers rendered deny-all.
//
// A tier deleted while a profile drains it has no entry: its narrowing ends
// with it, and kube-proxy applies the default policy to the tasks still
// draining at it. Deleting a tier that has permissions takes the same
// escalate check as removing them (the kube-agents-tier-permissions policy).
func tierPermissionsEntries(namespace string, tiers []agentv1alpha1.Tier) ([]a2aTierPermissionsEntry, []string) {
	var out []a2aTierPermissionsEntry
	for _, t := range tiers {
		if t.DeletionTimestamp != nil || t.Spec.Permissions == nil || t.Spec.Permissions.Kubernetes == nil {
			continue
		}
		// A Tier every other reader skips (a legacy name, a built-in name at
		// the wrong mode: tierSkipReason) is skipped here too: it would
		// narrow a built-in tier from a resource reported as skipped, and
		// take budget from the tiers that count.
		if tierSkipReason(t.Name, string(t.Spec.Mode)) != "" {
			continue
		}
		rules := canonicalTierRules(t.Spec.Permissions.Kubernetes.Rules)
		out = append(out, a2aTierPermissionsEntry{Name: t.Name, Hash: tierRulesHash(rules), Kubernetes: a2aTierKubernetesRules{Rules: rules}})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	var denied []string
	used := 0
	for i, e := range out {
		cost := tierPermissionsCost(namespace, e)
		if used+cost <= tierPermissionsBudget {
			used += cost
			continue
		}
		denied = append(denied, e.Name)
		out[i] = a2aTierPermissionsEntry{
			Name:       e.Name,
			Hash:       tierRulesHash([]a2aTierRule{}),
			Error:      fmt.Sprintf("its rules (%d bytes rendered) don't fit the space left for tier permissions, so it renders with none", cost),
			Kubernetes: a2aTierKubernetesRules{Rules: []a2aTierRule{}},
		}
	}
	return out, denied
}

// tierPermissionsCost is the larger of the tier's JSON entry and its
// ClusterRole YAML, the two places it's rendered.
func tierPermissionsCost(namespace string, e a2aTierPermissionsEntry) int {
	j, _ := json.MarshalIndent(e, "    ", "  ")
	y, _ := yaml.Marshal(tierClusterRole(namespace, e))
	return max(len(j), len(y))
}

// buildA2ATierPermissionsConfigMap renders tier-permissions.json, or returns
// nil when no tier sets permissions.
func buildA2ATierPermissionsConfigMap(agent *agentv1alpha1.PlatformAgent, entries []a2aTierPermissionsEntry) (*corev1.ConfigMap, error) {
	if len(entries) == 0 {
		return nil, nil
	}
	raw, err := json.MarshalIndent(a2aTierPermissionsFile{Tiers: entries}, "", "  ")
	if err != nil {
		return nil, err
	}
	if len(raw) > tierPermissionsFileCap {
		return nil, fmt.Errorf("%d tiers set permissions, and %s would take %d bytes, over the %d the operator allows: reduce the number of tiers that set permissions", len(entries), a2aTierPermissionsKey, len(raw), tierPermissionsFileCap)
	}
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aTierPermissionsName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "tier-permissions"),
		},
		Data: map[string]string{a2aTierPermissionsKey: string(raw) + "\n"},
	}, nil
}

// buildTierRBACConfigMap renders each tier that sets permissions into
// <agent>-tier-rbac, one key per tier (<tier>.yaml, its ClusterRole). A
// deny-all tier keeps its key, as a ClusterRole with no rules under the same
// name: a consumer that applies the bundle without pruning then overwrites a
// role it applied earlier, rather than keeping its old rules. (A deleted
// Tier's key is gone, so removing its role takes a pruning consumer.) It
// returns nil when no tier sets permissions.
func buildTierRBACConfigMap(agent *agentv1alpha1.PlatformAgent, entries []a2aTierPermissionsEntry) (*corev1.ConfigMap, error) {
	data := map[string]string{}
	for _, e := range entries {
		raw, err := yaml.Marshal(tierClusterRole(agent.Namespace, e))
		if err != nil {
			return nil, err
		}
		data[e.Name+".yaml"] = string(raw)
	}
	if len(data) == 0 {
		return nil, nil
	}
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      tierRBACName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "tier-rbac"),
		},
		Data: data,
	}, nil
}

// applyTierPermissions applies both ConfigMaps from tiers, or deletes each
// once it has nothing to hold, and sets TierPermissionsRendered. Called only
// when the Tiers were read.
// It returns the TierPermissionsRendered condition the status writers carry
// (nil to remove it). It doesn't set the condition itself: the status
// writers decide whether a pass writes status at all, so a condition set
// here alone would never be written on a pass nothing else dirtied.
func (r *PlatformAgentReconciler) applyTierPermissions(ctx context.Context, agent *agentv1alpha1.PlatformAgent, tiers []agentv1alpha1.Tier) (*metav1.Condition, error) {
	entries, denied := tierPermissionsEntries(agent.Namespace, tiers)
	perms, err := buildA2ATierPermissionsConfigMap(agent, entries)
	if err != nil {
		return nil, err
	}
	if err := r.applyOrDeleteOwnedConfigMap(ctx, agent, a2aTierPermissionsName(agent), perms); err != nil {
		return nil, fmt.Errorf("tier permissions: %w", err)
	}
	bundle, err := buildTierRBACConfigMap(agent, entries)
	if err != nil {
		return nil, err
	}
	if err := r.applyOrDeleteOwnedConfigMap(ctx, agent, tierRBACName(agent), bundle); err != nil {
		return nil, fmt.Errorf("tier RBAC: %w", err)
	}
	return wantTierPermissionsCondition(agent, len(entries), denied), nil
}

// applyOrDeleteOwnedConfigMap applies cm, or with cm nil deletes the
// ConfigMap called name if the agent owns it. ConfigMaps are cached (the
// reconciler owns them), so an install that never had one costs no API
// call.
func (r *PlatformAgentReconciler) applyOrDeleteOwnedConfigMap(ctx context.Context, agent *agentv1alpha1.PlatformAgent, name string, cm *corev1.ConfigMap) error {
	if cm != nil {
		if err := ctrl.SetControllerReference(agent, cm, r.Scheme); err != nil {
			return err
		}
		return r.applyManaged(ctx, agent, cm)
	}
	return r.deleteIfControlled(ctx, agent, &corev1.ConfigMap{}, types.NamespacedName{Namespace: agent.Namespace, Name: name})
}

// wantTierPermissionsCondition is the TierPermissionsRendered condition for
// a render: whether every tier that sets permissions was rendered, naming
// the ones rendered deny-all, or nil (removed) when no tier sets any.
func wantTierPermissionsCondition(agent *agentv1alpha1.PlatformAgent, rendered int, denied []string) *metav1.Condition {
	if rendered == 0 {
		return nil
	}
	c := &metav1.Condition{
		Type:               tierPermissionsRenderedCondition,
		Status:             metav1.ConditionTrue,
		Reason:             tierPermissionsAllRendered,
		Message:            fmt.Sprintf(tierPermissionsAllRenderedFormat, rendered),
		ObservedGeneration: agent.Generation,
	}
	if len(denied) > 0 {
		c.Status = metav1.ConditionFalse
		c.Reason = tierPermissionsOverBudget
		c.Message = fmt.Sprintf(tierPermissionsOverBudgetFormat, strings.Join(denied, ", "), tierPermissionsBudget/1024)
	}
	return c
}

// tierPermissionsFailedCondition is the condition for a pass whose render
// failed (the file over its cap, a ConfigMap write refused): the last files
// rendered stay in place.
func tierPermissionsFailedCondition(agent *agentv1alpha1.PlatformAgent, err error) *metav1.Condition {
	msg := fmt.Sprintf(tierPermissionsRenderFailedFormat, err)
	if len(msg) > tierPermissionsMessageLimit {
		msg = strings.ToValidUTF8(msg[:tierPermissionsMessageLimit], "")
	}
	return &metav1.Condition{
		Type:               tierPermissionsRenderedCondition,
		Status:             metav1.ConditionFalse,
		Reason:             tierPermissionsRenderFailed,
		Message:            msg,
		ObservedGeneration: agent.Generation,
	}
}

// tierPermissionsOutcome is what a pass decided about TierPermissionsRendered.
// decided is false when the pass couldn't read Tiers: the condition then
// stays as it is, as the two ConfigMaps do.
type tierPermissionsOutcome struct {
	condition *metav1.Condition
	decided   bool
}

// tierPermissionsConditionCurrent reports whether status already holds what
// the pass decided, for the status writers' early return.
func tierPermissionsConditionCurrent(agent *agentv1alpha1.PlatformAgent, want tierPermissionsOutcome) bool {
	if !want.decided {
		return true
	}
	existing := meta.FindStatusCondition(agent.Status.Conditions, tierPermissionsRenderedCondition)
	if want.condition == nil {
		return existing == nil
	}
	return existing != nil && existing.Status == want.condition.Status && existing.Reason == want.condition.Reason &&
		existing.Message == want.condition.Message && existing.ObservedGeneration == want.condition.ObservedGeneration
}

// setTierPermissionsCondition writes what the pass decided into status.
func setTierPermissionsCondition(agent *agentv1alpha1.PlatformAgent, want tierPermissionsOutcome, now metav1.Time) {
	if !want.decided {
		return
	}
	if want.condition == nil {
		meta.RemoveStatusCondition(&agent.Status.Conditions, tierPermissionsRenderedCondition)
		return
	}
	c := *want.condition
	c.LastTransitionTime = now
	meta.SetStatusCondition(&agent.Status.Conditions, c)
}
