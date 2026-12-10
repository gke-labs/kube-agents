// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package controller

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"slices"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Confirming the profile identity map (#8155, step 5b). Each kube-proxy,
// broker and exec-tier replica reports the generation of the map it has
// loaded (proxy_profile_generations.go). The map is confirmed when every
// running replica reports the hash of the map the operator wrote. A replica
// that answers without the gauge runs an image older than the readers, or
// takes its map from somewhere other than the mounted file: it can never
// confirm, and that proxy falls back to the Deployment's rollout as today
// (the map's hash on the template rolls it, and a replica started after the
// write mounted the current map).
//
// What every replica is known to hold is recorded on the identities Secret
// once confirmed (profileIdentitiesConfirmedAnnotation): each profile with a
// digest of its entries. A profile counts as loaded while its digest there
// matches the current map's, so a profile already loaded stays loaded while
// a later binding of another one waits. Every replica holds either the
// recorded map or the current one, since a replica started later mounts the
// current one.

const (
	// profileIdentitiesConfirmedAnnotation is on the identities Secret: the
	// profiles of the last map every replica of both proxies confirmed, each
	// as name=digest (profileIdentityDigests), sorted and comma-separated.
	// The proxies mount only the identities key, so they never see it.
	profileIdentitiesConfirmedAnnotation = "kubeagents.x-k8s.io/profile-identities-confirmed"

	proxyNameKubeProxy       = "kube-proxy"
	proxyNameCredentialProxy = "credential-proxy"
	proxyNameExecTier        = "credential-proxy-exec"
)

// profileIdentityDigests is a digest per profile of its entries in the map:
// each worker ServiceAccount with its tier, sorted. A tier change or a worker
// added to the profile changes its digest, so it is not taken as loaded until
// a replica reports the map carrying the change.
func profileIdentityDigests(c credentialProxyProfileConfig) map[string]string {
	entries := map[string][]string{}
	for _, id := range c.Identities {
		entries[id.Profile] = append(entries[id.Profile], id.ServiceAccount+":"+id.Tier)
	}
	out := make(map[string]string, len(entries))
	for profile, list := range entries {
		slices.Sort(list)
		sum := sha256.Sum256([]byte(strings.Join(list, "\n")))
		out[profile] = hex.EncodeToString(sum[:8])
	}
	return out
}

// encodeProfileIdentityDigests is the annotation value for digests.
func encodeProfileIdentityDigests(digests map[string]string) string {
	pairs := make([]string, 0, len(digests))
	for profile, digest := range digests {
		pairs = append(pairs, profile+"="+digest)
	}
	slices.Sort(pairs)
	return strings.Join(pairs, ",")
}

// decodeProfileIdentityDigests reads the annotation value. A pair it can't
// read is dropped, which only ever holds that profile back.
func decodeProfileIdentityDigests(value string) map[string]string {
	out := map[string]string{}
	for _, pair := range strings.Split(value, ",") {
		profile, digest, ok := strings.Cut(pair, "=")
		if ok && profile != "" && digest != "" {
			out[profile] = digest
		}
	}
	return out
}

// confirmedProfiles is the set of profiles every proxy replica holds as the
// current map has them: the record's digest matches the current one. With no
// record (an install from before the record, or a map never confirmed) the
// set is empty, and only profiles already live elsewhere pass the holds.
func confirmedProfiles(secret *corev1.Secret, c credentialProxyProfileConfig) map[string]bool {
	out := map[string]bool{}
	if secret == nil {
		return out
	}
	record, ok := secret.Annotations[profileIdentitiesConfirmedAnnotation]
	if !ok {
		return out
	}
	recorded := decodeProfileIdentityDigests(record)
	for profile, digest := range profileIdentityDigests(c) {
		if recorded[profile] == digest {
			out[profile] = true
		}
	}
	return out
}

// proxyProfileTarget is one Deployment whose replicas load the map.
type proxyProfileTarget struct {
	name     string
	selector map[string]string
	port     int32
	family   string
}

// proxyProfileTargets are the Deployments that mount the identities Secret:
// kube-proxy, the broker, and the broker's exec tier when it runs.
func proxyProfileTargets(agent *agentv1alpha1.PlatformAgent) []proxyProfileTarget {
	targets := []proxyProfileTarget{
		{proxyNameKubeProxy, kubeProxySelector(agent), kubeProxyMetricsPort, kubeProxyProfileGateInfoMetric},
		{proxyNameCredentialProxy, credentialProxySelector(agent), credentialProxyMetricsPort, credentialProxyProfileGateInfoMetric},
	}
	if credentialProxyExecTierReplicas(agent) > 0 {
		targets = append(targets, proxyProfileTarget{proxyNameExecTier, credentialProxyExecTierSelector(agent), credentialProxyMetricsPort, credentialProxyProfileGateInfoMetric})
	}
	return targets
}

// proxyReplicaPending is a replica not yet on the wanted map.
type proxyReplicaPending struct {
	Proxy string
	Pod   string
	// Seen is the generation it reports, or the read's error.
	Seen string
}

// proxyProfileConfirmation is one proxy's verdict for a pass.
type proxyProfileConfirmation struct {
	Proxy string
	// Confirmed: every running replica reports the wanted map.
	Confirmed bool
	// Fallback names a replica that answered without the gauge, twice. The
	// proxy can't confirm and falls back to its rollout.
	Fallback string
	// Pending are the replicas holding confirmation up.
	Pending []proxyReplicaPending
}

// proxyGenerationReader reads one pod; r.proxyGeneration replaces it in tests.
type proxyGenerationReader func(ctx context.Context, pod *corev1.Pod, port int32, family string) (proxyGenerationReading, error)

func (r *PlatformAgentReconciler) proxyGenerationReader() proxyGenerationReader {
	if r.proxyGeneration != nil {
		return r.proxyGeneration
	}
	return readProxyGeneration
}

// confirmProxyProfileMap reads every running replica of target and reports
// whether all of them hold want. A terminating pod is not counted: it takes
// no new connections. A pod that can't be read counts as holding want only if
// it was created after writtenAt, so it mounted the current map at start
// (a2aBusCreatedAfter); otherwise it holds confirmation up. A pod answering
// without the gauge is read once more, since kube-proxy replaces its series
// by deleting the old generation before setting the new one, and a scrape
// between the two sees neither.
func (r *PlatformAgentReconciler) confirmProxyProfileMap(ctx context.Context, agent *agentv1alpha1.PlatformAgent, target proxyProfileTarget, want string, writtenAt time.Time, known bool) (proxyProfileConfirmation, error) {
	out := proxyProfileConfirmation{Proxy: target.name}
	pods := &corev1.PodList{}
	if err := r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels(target.selector)); err != nil {
		return out, fmt.Errorf("listing %s pods: %w", target.name, err)
	}
	read := r.proxyGenerationReader()
	for i := range pods.Items {
		pod := &pods.Items[i]
		if pod.DeletionTimestamp != nil || pod.Status.Phase != corev1.PodRunning {
			continue
		}
		reading, err := read(ctx, pod, target.port, target.family)
		if err == nil && !reading.Reports {
			reading, err = read(ctx, pod, target.port, target.family)
		}
		switch {
		case err != nil:
			if a2aBusCreatedAfter(pod, writtenAt, known) {
				continue
			}
			out.Pending = append(out.Pending, proxyReplicaPending{Proxy: target.name, Pod: pod.Name, Seen: err.Error()})
		case !reading.Reports:
			if out.Fallback == "" {
				out.Fallback = pod.Name
			}
		case reading.Generation != want:
			out.Pending = append(out.Pending, proxyReplicaPending{Proxy: target.name, Pod: pod.Name, Seen: reading.Generation})
		}
	}
	out.Confirmed = len(out.Pending) == 0 && out.Fallback == ""
	return out, nil
}
