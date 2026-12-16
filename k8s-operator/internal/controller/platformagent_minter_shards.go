/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

	http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"context"
	"crypto/sha256"
	"encoding/binary"
	"fmt"
	"strings"

	"github.com/go-logr/logr"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	apivalidation "k8s.io/apimachinery/pkg/api/validation"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The minter's policies are spread over nine ConfigMaps (#9647), read by the
// minter Deployment through one projected volume at /etc/minty/<org>:
//
//   - Shard 0, github-token-minter-config (chart-owned, holds default.yaml),
//     is the view a release before the shards wrote: planMinterPolicySync
//     runs on it unchanged, so a rollback to such a release finds exactly
//     what that release would have written, and withholds where it would.
//   - Shards 1 to 8, github-token-minter-config-<n> (chart-rendered empty,
//     operator-filled, never created by the operator and not owned, so
//     deleting the PlatformAgent removes no file the minter still serves),
//     hold every active repository's policy at the shard its name
//     hashes to (minterPolicyShardOf). A key never moves while the count is
//     fixed, and a full shard withholds its new keys rather than spill.
//
// Where shard 0 and a hashed shard both hold a key, they hold the same bytes:
// a hashed shard takes shard 0's copy where shard 0 has one, and drops its
// own copy where it cannot be rewritten to match. Which source the kubelet
// lays down last for a duplicate path then never matters.
const (
	// minterPolicyShardCount is how many hashed shards there are. Fixed: the
	// chart's and the kustomize template's projected sources spell the same
	// names (a test holds them to minterPolicyShardNames), and a count that
	// could change would move keys between shards.
	minterPolicyShardCount = 8
	// minterPolicyShardLabel names a hashed shard's number, for readers that
	// list the shards rather than spell their names.
	minterPolicyShardLabel = "kubeagents.x-k8s.io/minter-policy-shard"
	// minterDeploymentName and minterConfigVolumeName are the minter
	// Deployment the chart and the kustomize template render, and its policy
	// volume.
	minterDeploymentName   = "github-token-minter"
	minterConfigVolumeName = "config-volume"
)

// minterPolicyShardName is hashed shard n's ConfigMap name, n from 1.
func minterPolicyShardName(n int) string {
	return fmt.Sprintf("%s-%d", minterConfigMapName, n)
}

// minterPolicyShardNames is every policy ConfigMap, shard 0 first, in the
// order the minter's projected volume lists them.
func minterPolicyShardNames() []string {
	names := []string{minterConfigMapName}
	for n := 1; n <= minterPolicyShardCount; n++ {
		names = append(names, minterPolicyShardName(n))
	}
	return names
}

// minterPolicyShardOf is the hashed shard (1 to minterPolicyShardCount) a
// policy key lives on: the first four bytes of the SHA-256 of the repository
// name in lower case, so two spellings that differ only in case land on the
// same shard and one shard's prune sees both. Not fnv32a: its low bits depend
// only on each byte's low bits, so a count of 8 would ignore case and most of
// each character. The placement is fixed once written: changing it moves keys.
func minterPolicyShardOf(key string) int {
	sum := sha256.Sum256([]byte(strings.ToLower(strings.TrimSuffix(key, minterPolicyKeySuffix))))
	return 1 + int(binary.BigEndian.Uint32(sum[:4])%minterPolicyShardCount)
}

// minterShardsPlan is what one sync writes to all nine ConfigMaps.
type minterShardsPlan struct {
	// shards[0] is shard 0's plan, planMinterPolicySync's; shards[n] is
	// hashed shard n's.
	shards [minterPolicyShardCount + 1]minterPolicyPlan
	// exists[n] is whether shard n's ConfigMap exists now.
	exists [minterPolicyShardCount + 1]bool
	// repositories is how many active repositories should have a policy.
	repositories int
	// served is how many of them the minter will read a policy for after the
	// sync: on shard 0, or on its hashed shard where that shard exists and
	// the live minter Deployment projects the hashed shards.
	served int
	// readerProjects is whether the live minter Deployment reads the hashed
	// shards (minterReaderProjectsShards).
	readerProjects bool
	// absent[n] is how many repositories only hashed shard n would serve
	// that get no policy because shard n's ConfigMap does not exist.
	absent [minterPolicyShardCount + 1]int
}

// planMinterPolicyShards works out the sync across all nine ConfigMaps
// without writing it. stored[n] is shard n's ConfigMap, nil where it does not
// exist; stored[0] must not be nil. ok is false where the sync does not run,
// as planMinterPolicySync's.
func planMinterPolicyShards(logger logr.Logger, agent *agentv1alpha1.PlatformAgent, stored [minterPolicyShardCount + 1]*corev1.ConfigMap, readerProjects bool, managedReposStr, contextReposStr, projectReposStr string) (minterShardsPlan, bool) {
	shard0 := stored[0]
	tracked := false
	for _, cm := range stored {
		if cm != nil && cm.Annotations != nil && len(parseManagedKeysAnnotation(cm.Annotations[AnnotationManagedMinterKeys])) > 0 {
			tracked = true
		}
	}
	expected, unreadable, ok := minterExpectedPolicies(logger, agent, shard0, tracked, managedReposStr, contextReposStr, projectReposStr)
	if !ok {
		return minterShardsPlan{}, false
	}
	plan := minterShardsPlan{repositories: len(expected), readerProjects: readerProjects}
	plan.shards[0] = planMinterPolicyObject(logger, shard0, expected, unreadable)
	plan.exists[0] = true
	after0 := plan.shards[0].object
	if after0 == nil {
		after0 = shard0
	}

	// Each hashed shard's keys, with shard 0's bytes where shard 0 keeps the
	// key (its prune-only tier can keep older bytes than expected), so the
	// two copies never differ.
	var perShard [minterPolicyShardCount + 1]map[string]string
	for n := 1; n <= minterPolicyShardCount; n++ {
		perShard[n] = map[string]string{}
	}
	for key, content := range expected {
		if kept, ok := after0.Data[key]; ok {
			content = kept
		}
		perShard[minterPolicyShardOf(key)][key] = content
	}
	for n := 1; n <= minterPolicyShardCount; n++ {
		cm := stored[n]
		plan.exists[n] = cm != nil
		if cm == nil {
			cm = newMinterPolicyShard(agent.Namespace, n)
		}
		p := planMinterPolicyObject(logger, cm, perShard[n], unreadable)
		if p.object != nil {
			// Only the operator writes a hashed shard. A key it does not track
			// there (default.yaml, or one added by hand) would be projected over
			// shard 0's, so it goes, held prunes or not.
			tracked := parseManagedKeysAnnotation(p.object.Annotations[AnnotationManagedMinterKeys])
			for key := range p.object.Data {
				if _, ok := tracked[key]; !ok {
					delete(p.object.Data, key)
					p.updated = true
				}
			}
			// A copy this shard could not rewrite to match shard 0's goes:
			// shard 0 still serves the key, and the two never differ.
			for key, content := range p.object.Data {
				if kept, ok := after0.Data[key]; ok && kept != content {
					delete(p.object.Data, key)
					if p.object.Annotations == nil {
						p.object.Annotations = map[string]string{}
					}
					keys := parseManagedKeysAnnotation(p.object.Annotations[AnnotationManagedMinterKeys])
					delete(keys, key)
					p.object.Annotations[AnnotationManagedMinterKeys] = serializeManagedKeysAnnotation(keys)
					p.updated = true
				}
			}
		}
		p.name = minterPolicyShardName(n)
		plan.shards[n] = p
	}
	plan.shards[0].name = minterConfigMapName

	for key := range expected {
		if _, ok := after0.Data[key]; ok {
			plan.served++
			continue
		}
		if !readerProjects {
			continue
		}
		home := minterPolicyShardOf(key)
		if !plan.exists[home] {
			plan.absent[home]++
			continue
		}
		hashed := plan.shards[home].object
		if hashed == nil {
			hashed = stored[home]
		}
		if hashed != nil {
			if _, ok := hashed.Data[key]; ok {
				plan.served++
			}
		}
	}
	return plan, true
}

// newMinterPolicyShard is an empty hashed shard, as the chart renders it: the
// plan for a shard that does not exist, which the sync never writes.
func newMinterPolicyShard(namespace string, n int) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:      minterPolicyShardName(n),
			Namespace: namespace,
			Labels:    map[string]string{minterPolicyShardLabel: fmt.Sprint(n)},
		},
		Data: map[string]string{},
	}
}

// summary is the plan the status pass reads: the sizes and name of the
// ConfigMap whose limit bounds what the minter can serve, every repository,
// and as withheld those the minter will read no policy for. While the minter
// reads only shard 0, that is shard 0, as before the hashed shards. Once it
// reads them all, it is the fullest hashed shard (by its larger share of
// either limit): shard 0 then fills by design, and a full shard 0 withholds
// nothing a hashed shard holds.
func (p minterShardsPlan) summary() minterPolicyPlan {
	worst := 0
	share := func(pl minterPolicyPlan) float64 {
		d := float64(pl.dataBytes) / float64(corev1.MaxSecretSize)
		a := float64(pl.annotationBytes) / float64(apivalidation.TotalAnnotationSizeLimitB)
		if a > d {
			return a
		}
		return d
	}
	if p.readerProjects {
		worst = 1
		for n := 2; n <= minterPolicyShardCount; n++ {
			if share(p.shards[n]) > share(p.shards[worst]) {
				worst = n
			}
		}
	}
	// A shard whose held policies keep their bytes (rewrites held) is the
	// one the message is about, shard 0 first: it holds the most.
	for n := 0; n <= minterPolicyShardCount; n++ {
		if p.shards[n].rewritesHeld {
			worst = n
			break
		}
	}
	out := p.shards[worst]
	out.repositories = p.repositories
	out.withheld = p.repositories - p.served
	out.rewritesHeld = false
	for _, s := range p.shards {
		out.rewritesHeld = out.rewritesHeld || s.rewritesHeld
	}
	for n := 1; n <= minterPolicyShardCount; n++ {
		if p.absent[n] > 0 {
			out.missing += p.absent[n]
			if out.missingShard == "" {
				out.missingShard = minterPolicyShardName(n)
			}
		}
	}
	return out
}

// minterReaderProjectsShards reports whether the live minter Deployment
// reads every hashed shard: its policy volume is a projected volume naming
// all nine ConfigMaps, and its rollout is complete. Until then a policy only a
// hashed shard holds is not served, and counts as withheld.
func minterReaderProjectsShards(d *appsv1.Deployment) bool {
	if d == nil {
		return false
	}
	var sources []string
	for _, v := range d.Spec.Template.Spec.Volumes {
		if v.Name != minterConfigVolumeName || v.Projected == nil {
			continue
		}
		for _, s := range v.Projected.Sources {
			if s.ConfigMap != nil {
				sources = append(sources, s.ConfigMap.Name)
			}
		}
	}
	for _, name := range minterPolicyShardNames() {
		found := false
		for _, s := range sources {
			found = found || s == name
		}
		if !found {
			return false
		}
	}
	replicas := int32(1)
	if d.Spec.Replicas != nil {
		replicas = *d.Spec.Replicas
	}
	return d.Status.ObservedGeneration >= d.Generation &&
		d.Status.UpdatedReplicas == replicas && d.Status.Replicas == replicas
}

// readMinterPolicyShards reads all nine ConfigMaps. ok is false where shard
// 0 does not exist (the minter is not installed); a read error is returned.
func (r *PlatformAgentReconciler) readMinterPolicyShards(ctx context.Context, namespace string) ([minterPolicyShardCount + 1]*corev1.ConfigMap, bool, error) {
	var stored [minterPolicyShardCount + 1]*corev1.ConfigMap
	for n, name := range minterPolicyShardNames() {
		cm := &corev1.ConfigMap{}
		if err := r.Get(ctx, client.ObjectKey{Name: name, Namespace: namespace}, cm); err != nil {
			if errors.IsNotFound(err) {
				if n == 0 {
					return stored, false, nil
				}
				continue
			}
			return stored, false, err
		}
		stored[n] = cm
	}
	return stored, true, nil
}

// readMinterDeployment is the live minter Deployment, nil where it does not
// exist or cannot be read: either way the hashed shards count as unread.
func (r *PlatformAgentReconciler) readMinterDeployment(ctx context.Context, namespace string) *appsv1.Deployment {
	d := &appsv1.Deployment{}
	if err := r.Get(ctx, client.ObjectKey{Name: minterDeploymentName, Namespace: namespace}, d); err != nil {
		return nil
	}
	return d
}

// applyMinterPolicyShards writes the plan: every hashed shard first, then
// shard 0, so shard 0 never holds bytes its hashed copy has not been given.
// A pass that fails part way leaves both copies valid: the next pass plans
// from what is stored.
func (r *PlatformAgentReconciler) applyMinterPolicyShards(ctx context.Context, plan minterShardsPlan) error {
	for _, n := range append(shardOrderHashedFirst(), 0) {
		p := plan.shards[n]
		if !p.updated || p.object == nil {
			continue
		}
		if !plan.exists[n] {
			// Never created here: the chart (or the Kustomize manifests)
			// renders the hashed shards, and a rollback deletes them so no copy
			// outlives the operator that keeps it in step. An operator that
			// recreated one, in a rollback's window or after a hand delete,
			// would leave a copy the next upgrade's minter reads before this
			// operator's first pass. A minter that reads the hashed shards
			// comes with the chart that renders them, so an absent shard's
			// repositories count as withheld until it exists.
			continue
		}
		if err := r.Update(ctx, p.object); err != nil {
			return err
		}
	}
	return nil
}

func shardOrderHashedFirst() []int {
	order := make([]int, 0, minterPolicyShardCount)
	for n := 1; n <= minterPolicyShardCount; n++ {
		order = append(order, n)
	}
	return order
}

// logMinterShardsWithheld logs a sync that withholds anything.
func logMinterShardsWithheld(ctx context.Context, plan minterShardsPlan) {
	s := plan.summary()
	if s.missing > 0 {
		logf.FromContext(ctx).Info("withholding minter policies: a hashed policy ConfigMap the minter reads does not exist, and the operator never creates one",
			"configMap", s.missingShard, "repositories", s.repositories, "withheld", s.missing)
	}
	if s.withheld == s.missing && !s.rewritesHeld {
		return
	}
	logf.FromContext(ctx).Info("withholding minter policy writes: a policy ConfigMap would pass the API server's size limits",
		"configMap", s.name, "dataBytes", s.dataBytes, "annotationBytes", s.annotationBytes,
		"repositories", s.repositories, "withheld", s.withheld, "rewritesHeld", s.rewritesHeld,
		"readerProjectsShards", plan.readerProjects)
}
