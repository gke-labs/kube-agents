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
	coordinationv1 "k8s.io/api/coordination/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/labels"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// ManagerCacheOptions is the cache the manager is built with. It is a
// function rather than a literal in main.go so that what the operator holds
// in memory has somewhere to be documented and somewhere to be tested
// (manager_cache_test.go); that main.go passes it at all is pinned
// separately, in cmd's manager_wiring_test.go.
//
// Every informer this manager starts is cluster-wide, and that is a
// deliberate reading of the alternatives rather than an oversight (#3493):
//
//   - Scoping by namespace (cache.Options.DefaultNamespaces) is fixed at
//     process start, and a PlatformAgent is a namespaced CR an operator may
//     apply anywhere. The list would have to be configured, and an agent in a
//     namespace nobody added to it would never reconcile at all.
//   - Scoping by label (ByObject selectors) is worse than it looks here,
//     because two paths exist to notice an object the operator did NOT
//     create: the RoleBinding prune, which lists every RoleBinding in the
//     agent's namespace, and agentProfileServiceAccountIsForeign, which has
//     to see a foreign ServiceAccount under the operator's name. A selector
//     hides exactly those objects, and both paths then read "absent" and act
//     on it.
//
// What is left is to keep the kinds that grow with the cluster out of the
// cache entirely — Pods through ManagerClientOptions below, Secrets and the
// A2A bookkeeping objects through APIReader — and to hold less of what
// remains, below.
//
// Measured live-heap cost per 1,000 cached objects of the twelve
// cluster-scaling watched kinds (TestManagerCachePerObjectMemoryCost and
// TestSoak_ManagerCacheClusterScale in manager_cache_test.go):
//
//   - Deployment: ~8.5 MiB/1k (raw ~11.2 MiB/1k; without last-applied ~6.2 MiB/1k)
//   - StatefulSet: ~7.9 MiB/1k (raw ~9.5 MiB/1k; without last-applied ~6.2 MiB/1k)
//   - PersistentVolumeClaim: ~3.7 MiB/1k (raw ~4.6 MiB/1k; without last-applied ~3.0 MiB/1k)
//   - NetworkPolicy: ~3.5 MiB/1k (raw ~3.9 MiB/1k; without last-applied ~2.4 MiB/1k)
//   - ConfigMap (~0.6 KiB data): ~3.2 MiB/1k (raw ~3.6 MiB/1k; without last-applied ~1.9 MiB/1k)
//   - Service: ~3.0 MiB/1k (raw ~3.7 MiB/1k; without last-applied ~1.9 MiB/1k)
//   - ClusterRole: ~3.0 MiB/1k (raw ~3.4 MiB/1k; without last-applied ~2.0 MiB/1k)
//   - Role: ~2.9 MiB/1k (raw ~3.2 MiB/1k; without last-applied ~1.9 MiB/1k)
//   - PodDisruptionBudget: ~2.4 MiB/1k (raw ~3.3 MiB/1k; without last-applied ~1.5 MiB/1k)
//   - ClusterRoleBinding: ~2.0 MiB/1k (raw ~2.4 MiB/1k; without last-applied ~1.1 MiB/1k)
//   - RoleBinding: ~2.0 MiB/1k (raw ~2.4 MiB/1k; without last-applied ~1.1 MiB/1k)
//   - ServiceAccount: ~1.8 MiB/1k (raw ~2.2 MiB/1k; without last-applied ~1.3 MiB/1k)
//
// Across an even mix of all twelve kinds (~3.77 KiB/object, ~3.68 MiB per 1,000
// objects), stripping managedFields saves ~17.5% of raw live heap and retaining
// kubectl.kubernetes.io/last-applied-configuration accounts for ~29.9% of the
// remaining cache heap (~1.13 KiB/object). At the 512 MiB container floor
// (460.8 MiB Go soft memory limit at 0.9), once base runtime and reconcile peak
// overhead are reserved, raise operator.resources.limits.memory above 512 MiB
// when the cached kinds exceed roughly 180 MiB of steady-state live heap
// (about 50,000 watched objects in a balanced mix, or ~20,000 Deployments and
// StatefulSets).
func ManagerCacheOptions() cache.Options {
	return cache.Options{
		// managedFields is the largest part of most cached objects and
		// nothing in this operator reads it from the cache. The drift
		// detector (cmd/drift-detector) is a separate process with its own
		// live client, and the foreign pod-template field report
		// (foreign_template_fields.go) reads it only from the object an apply
		// returns and from the uncached reader, never from this store.
		// Stripping it on the way into the store is upstream's own
		// suggestion for this, and it is safe for the read-modify-write
		// paths here because ObjectMeta.ManagedFields is omitempty: a nil
		// slice is left out of the request body, and the server keeps its own
		// entries for a field the request does not carry. (It keeps them for
		// an explicit empty list too — clearing the field takes a list holding
		// one empty entry — so neither shape resets ownership from here.)
		// Annotations are left as they are for the opposite reason —
		// kubectl.kubernetes.io/last-applied-configuration is the other bulk
		// field, but an Update built from a cached copy without it would
		// delete it from the live object.
		DefaultTransform: cache.TransformStripManagedFields(),
		// Leases are watched for one object per agent, the A2A gateway's
		// election Lease (ensureA2AGatewayLease). Every node renews a
		// Lease of its own every ten seconds in kube-node-lease, and
		// controllers keep theirs, so an unscoped informer would cache and
		// wake on all of them. The gateway's Lease carries the label.
		ByObject: map[client.Object]cache.ByObject{
			&coordinationv1.Lease{}: {Label: labels.SelectorFromSet(labels.Set{a2aGatewayLeaseLabel: "true"})},
		},
	}
}

// ManagerClientOptions is the client the manager hands its reconcilers, and
// it is where "this operator does not cache Pods" stops being a convention.
//
// Nothing watches Pods, so the informer exists only if something reads one
// through the cache, and the four reads that do are written to go live
// (podReader, UsageCounterPoller.reader) with a test apiece. That pins the
// four; it does not pin the fifth. DisableFor makes the delegating client
// answer every Pod read from the API server whoever writes it, so a reader
// added later cannot start a cluster-wide Pod informer by accident, and
// podReader's fallback to the cached client — the shape tests supply — is
// live in this process too.
//
// It does not make the informer impossible: a Watches() or Owns() on Pods
// bypasses the client entirely and would start one. Nothing here does that,
// and the reason not to is in podReader's comment.
func ManagerClientOptions() client.Options {
	return client.Options{
		Cache: &client.CacheOptions{
			DisableFor: []client.Object{&corev1.Pod{}},
		},
	}
}
