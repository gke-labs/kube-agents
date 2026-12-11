package controller

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"slices"
	"sort"

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The install's tier table as a file (#3659, Tier PR 2a). The operator renders
// every Tier resource in the agent's namespace into one ConfigMap,
// <agent>-a2a-tiers, key tiers.json, and mounts it into the three components
// that check a grant's tier: the capability verifier, the gateway (its mint
// validates every grant) and the auth callout (a profile entry may name any
// profile tier). Each reads it with capability.StartTierFile and re-reads it on
// change. It's also mounted, the same way, into the credential broker and the
// dispatcher (#6091), which will key the report credential on a tier's mode
// rather than its name. The file can only add profile tiers at one of the two
// built-in verb sets: the built-in and legacy tiers are compiled in and can't
// be redefined, and a missing or bad file serves the compiled-in table.
//
// Who can change it: the ConfigMap is the operator's, rendered only from the
// Tier resources, and it sits in the install's namespace. Anyone who can edit
// objects in that namespace already controls the install, so the file adds
// no trust beyond what writing a Tier resource takes.
const (
	a2aTiersKey       = "tiers.json"
	a2aTiersVolume    = "a2a-tiers"
	a2aTiersMountPath = "/etc/a2a-tiers"
	// a2aTiersFileEnvVar is capability.TiersFileEnv; this module can't import
	// the a2a module.
	a2aTiersFileEnvVar = "A2A_TIERS_FILE"
)

func a2aTiersName(agent *agentv1alpha1.PlatformAgent) string { return agent.Name + "-a2a-tiers" }

// The tiers' permission sets (#9329, #9366). They go into a key of their own,
// tier-permissions.json, beside tiers.json in the same ConfigMap, and never
// into tiers.json: capability.ParseTierFile reads tiers.json with unknown
// fields refused, so a verifier, gateway or callout that hasn't rolled yet
// would reject the whole file and drop every custom tier. The broker reads
// the new key (#9367). The key is written only when some tier sets
// permissions, so an install that sets none renders exactly as before.
//
// The same rules go, one ClusterRole per tier, into the <agent>-tier-rbac
// ConfigMap, for the customer's per-cluster provisioning to apply. The
// operator never writes a ClusterRole with a tier's rules itself, and phase
// one renders no binding: a binding needs the per-cluster tier
// ServiceAccount, which isn't designed yet, and a binding to a guessed name
// would hand the rules to whoever creates that account first.
const (
	a2aTierPermissionsKey = "tier-permissions.json"
	// tierPermissionsHashAnnotation is on each rendered ClusterRole: the
	// hash of the rules it was rendered from, which the broker compares
	// against tier-permissions.json once the tier's ServiceAccount exists.
	tierPermissionsHashAnnotation = "kubeagents.x-k8s.io/tier-permissions-hash"
	tierPermissionsTierLabel      = "kubeagents.x-k8s.io/tier"
	tierRBACClusterRolePrefix     = "kubeagents-tier-"
)

func tierRBACName(agent *agentv1alpha1.PlatformAgent) string { return agent.Name + "-tier-rbac" }

// a2aTierPermissionsFile is tier-permissions.json: each tier that sets
// permissions, sorted by name, with its rules in canonical order and their
// hash.
type a2aTierPermissionsFile struct {
	Tiers []a2aTierPermissionsEntry `json:"tiers"`
}

type a2aTierPermissionsEntry struct {
	Name       string                 `json:"name"`
	Hash       string                 `json:"hash"`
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

// tierRulesHash is "sha256:" and the hex digest of the canonical rules'
// JSON, {"rules":[...]}.
func tierRulesHash(rules []a2aTierRule) string {
	raw, _ := json.Marshal(a2aTierKubernetesRules{Rules: rules})
	sum := sha256.Sum256(raw)
	return "sha256:" + hex.EncodeToString(sum[:])
}

// tierPermissionsEntries are the tiers that set permissions, not being
// deleted, sorted by name. A tier deleted while a profile drains it has no
// entry: its narrowing ends with it, and the broker applies the default
// policy to the tasks still draining at it.
func tierPermissionsEntries(tiers []agentv1alpha1.Tier) []a2aTierPermissionsEntry {
	var out []a2aTierPermissionsEntry
	for _, t := range tiers {
		if t.DeletionTimestamp != nil || t.Spec.Permissions == nil || t.Spec.Permissions.Kubernetes == nil {
			continue
		}
		rules := canonicalTierRules(t.Spec.Permissions.Kubernetes.Rules)
		out = append(out, a2aTierPermissionsEntry{Name: t.Name, Hash: tierRulesHash(rules), Kubernetes: a2aTierKubernetesRules{Rules: rules}})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	return out
}

// tierClusterRole is a tier's rendered ClusterRole: its canonical rules,
// with their hash as an annotation.
func tierClusterRole(e a2aTierPermissionsEntry) *rbacv1.ClusterRole {
	rules := make([]rbacv1.PolicyRule, 0, len(e.Kubernetes.Rules))
	for _, r := range e.Kubernetes.Rules {
		rules = append(rules, rbacv1.PolicyRule{
			APIGroups: r.APIGroups, Resources: r.Resources, ResourceNames: r.ResourceNames, Verbs: r.Verbs,
		})
	}
	return &rbacv1.ClusterRole{
		TypeMeta: metav1.TypeMeta{APIVersion: rbacv1.SchemeGroupVersion.String(), Kind: "ClusterRole"},
		ObjectMeta: metav1.ObjectMeta{
			Name:        tierRBACClusterRolePrefix + e.Name,
			Labels:      map[string]string{"app.kubernetes.io/part-of": "kube-agents", tierPermissionsTierLabel: e.Name},
			Annotations: map[string]string{tierPermissionsHashAnnotation: e.Hash},
		},
		Rules: rules,
	}
}

// buildTierRBACConfigMap renders each tier that sets permissions into
// <agent>-tier-rbac, one key per tier (<tier>.yaml, its ClusterRole), or
// returns nil when no tier sets any.
func buildTierRBACConfigMap(agent *agentv1alpha1.PlatformAgent, entries []a2aTierPermissionsEntry) (*corev1.ConfigMap, error) {
	if len(entries) == 0 {
		return nil, nil
	}
	data := map[string]string{}
	for _, e := range entries {
		raw, err := yaml.Marshal(tierClusterRole(e))
		if err != nil {
			return nil, err
		}
		data[e.Name+".yaml"] = string(raw)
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

// a2aTiersFile is the file's shape, which capability.ParseTierFile reads.
type a2aTiersFile struct {
	Tiers []a2aTierEntry `json:"tiers"`
}

type a2aTierEntry struct {
	Name string `json:"name"`
	Mode string `json:"mode"`
}

// buildA2ATiersConfigMap renders tiers, sorted by name, into the ConfigMap.
// A tier being deleted is left out.
//
// kept are tiers a profile still references in the applied dispatch config
// (keptDrainingTiers): a Tier deleted while a profile drains it stays in the
// file, at the mode it had, until the drain ends, so the verifier and the
// auth callout keep judging the tasks still running at it (#3659, 2b-ii).
func buildA2ATiersConfigMap(agent *agentv1alpha1.PlatformAgent, tiers []agentv1alpha1.Tier, kept ...a2aTierEntry) (*corev1.ConfigMap, error) {
	f := a2aTiersFile{Tiers: []a2aTierEntry{}}
	seen := map[string]bool{}
	for _, t := range tiers {
		if t.DeletionTimestamp != nil {
			continue
		}
		seen[t.Name] = true
		f.Tiers = append(f.Tiers, a2aTierEntry{Name: t.Name, Mode: string(t.Spec.Mode)})
	}
	for _, k := range kept {
		if !seen[k.Name] {
			seen[k.Name] = true
			f.Tiers = append(f.Tiers, k)
		}
	}
	sort.Slice(f.Tiers, func(i, j int) bool { return f.Tiers[i].Name < f.Tiers[j].Name })
	raw, err := json.MarshalIndent(f, "", "  ")
	if err != nil {
		return nil, err
	}
	data := map[string]string{a2aTiersKey: string(raw) + "\n"}
	if entries := tierPermissionsEntries(tiers); len(entries) > 0 {
		perms, err := json.MarshalIndent(a2aTierPermissionsFile{Tiers: entries}, "", "  ")
		if err != nil {
			return nil, err
		}
		data[a2aTierPermissionsKey] = string(perms) + "\n"
	}
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      a2aTiersName(agent),
			Namespace: agent.Namespace,
			Labels:    a2aLabels(agent, "tiers"),
		},
		Data: data,
	}, nil
}

// applyA2ATiers renders the Tier resources in the agent's namespace into the
// tiers ConfigMap. With the Tier CRD not installed, or unreadable, it renders
// an empty list, which serves the compiled-in tiers.
// profiles are the bound profiles reconcileA2AStack already resolved and
// narrowed (nil when AgentProfiles are unreadable): their draining tiers are
// the ones a deleted Tier keeps in the file. Passed in rather than listed
// again, so the map and the file read one drain decision, and so a role that
// can't list AgentProfiles is never made to (#1009's case).
func (r *PlatformAgentReconciler) applyA2ATiers(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) error {
	var list agentv1alpha1.TierList
	// A role that can't read Tiers lists nothing: a cached List would start
	// an informer that never syncs and hold the reconcile (#1009's case).
	if !r.tiersUnreadable {
		if err := r.List(ctx, &list, client.InNamespace(agent.Namespace)); err != nil && !isCRDNotInstalledError(err) {
			return fmt.Errorf("failed to list Tiers: %w", err)
		}
	}
	var kept []a2aTierEntry
	if !r.tiersUnreadable {
		kept = keptDrainingTiers(profiles)
	}
	cm, err := buildA2ATiersConfigMap(agent, list.Items, kept...)
	if err != nil {
		return err
	}
	if err := ctrl.SetControllerReference(agent, cm, r.Scheme); err != nil {
		return err
	}
	if err := r.applyManaged(ctx, agent, cm); err != nil {
		return fmt.Errorf("failed to apply the tiers ConfigMap: %w", err)
	}
	return r.applyTierRBAC(ctx, agent, list.Items)
}

// applyTierRBAC applies the <agent>-tier-rbac ConfigMap, or deletes it once
// no tier sets permissions.
func (r *PlatformAgentReconciler) applyTierRBAC(ctx context.Context, agent *agentv1alpha1.PlatformAgent, tiers []agentv1alpha1.Tier) error {
	cm, err := buildTierRBACConfigMap(agent, tierPermissionsEntries(tiers))
	if err != nil {
		return err
	}
	if cm == nil {
		// ConfigMaps are cached (the reconciler owns them), so the common
		// case, an install where no tier ever set permissions, costs no API
		// call.
		stale := &corev1.ConfigMap{}
		err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: tierRBACName(agent)}, stale)
		if apierrors.IsNotFound(err) {
			return nil
		}
		if err != nil {
			return fmt.Errorf("failed to read the tier RBAC ConfigMap: %w", err)
		}
		if err := r.Delete(ctx, stale); err != nil && !apierrors.IsNotFound(err) {
			return fmt.Errorf("failed to delete the tier RBAC ConfigMap: %w", err)
		}
		return nil
	}
	if err := ctrl.SetControllerReference(agent, cm, r.Scheme); err != nil {
		return err
	}
	if err := r.applyManaged(ctx, agent, cm); err != nil {
		return fmt.Errorf("failed to apply the tier RBAC ConfigMap: %w", err)
	}
	return nil
}

// a2aTiersVolumeAndMount is the tiers file's volume and mount. The volume is
// optional, so a pod that starts before the ConfigMap exists runs on the
// compiled-in tiers and picks the file up when it appears, and the mount is
// the whole directory (no subPath), so an edit reaches the file without a
// restart.
func a2aTiersVolumeAndMount(agent *agentv1alpha1.PlatformAgent) (corev1.Volume, corev1.VolumeMount, corev1.EnvVar) {
	return corev1.Volume{
			Name: a2aTiersVolume,
			VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
				LocalObjectReference: corev1.LocalObjectReference{Name: a2aTiersName(agent)},
				Optional:             ptr.To(true),
			}},
		},
		corev1.VolumeMount{Name: a2aTiersVolume, MountPath: a2aTiersMountPath, ReadOnly: true},
		corev1.EnvVar{Name: a2aTiersFileEnvVar, Value: a2aTiersMountPath + "/" + a2aTiersKey}
}

// withA2ATiersFile mounts the tiers file into the named container of spec
// and points its A2A_TIERS_FILE at it.
func withA2ATiersFile(agent *agentv1alpha1.PlatformAgent, spec *corev1.PodSpec, container string) {
	vol, mount, env := a2aTiersVolumeAndMount(agent)
	for i := range spec.Containers {
		if spec.Containers[i].Name != container {
			continue
		}
		spec.Containers[i].VolumeMounts = append(spec.Containers[i].VolumeMounts, mount)
		spec.Containers[i].Env = append(spec.Containers[i].Env, env)
		spec.Volumes = append(spec.Volumes, vol)
		return
	}
}

// keptDrainingTiers are the custom tiers the profiles drain, with the mode
// each drains at: the ones a deleted Tier must not take out of the tiers file
// yet. They come from the drain decisions (decideDrains, on profiles narrowed
// by boundAgentProfiles), which take a tier's mode from the catalog or the
// profile's own ServiceAccount, never from the applied config. The built-ins
// are compiled in and never listed.
func keptDrainingTiers(profiles []agentv1alpha1.AgentProfile) []a2aTierEntry {
	builtin := builtinTierCatalog()
	modes := map[string]string{}
	for i := range profiles {
		p := &profiles[i]
		for tier := range drainingTiersOf(p) {
			if _, ok := builtin[tier]; ok {
				continue
			}
			if _, ok := modes[tier]; !ok {
				modes[tier] = tierModeOf(p, tier)
			}
		}
	}
	out := make([]a2aTierEntry, 0, len(modes))
	for name, mode := range modes {
		out = append(out, a2aTierEntry{Name: name, Mode: mode})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	return out
}
