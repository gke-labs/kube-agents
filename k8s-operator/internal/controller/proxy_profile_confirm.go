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
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	policyv1 "k8s.io/api/policy/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Confirming the profile identity map (#8155, step 5b). Each kube-proxy,
// broker and exec-tier replica reports the generation of the map it has
// loaded (proxy_profile_generations.go). The map is confirmed when every
// running replica reports the hash of the map the operator wrote. A replica
// that answers without the gauge runs an image older than the readers, or
// takes its map from somewhere other than the mounted file: it can never
// confirm, and that proxy falls back to the Deployment's rollout: the
// operator records it on the identities Secret
// (profileIdentitiesRolloutAnnotation), and from the next pass its template
// carries the map's hash, so each new map rolls it and a replica started
// after the write mounted the current map. Every other proxy's template
// carries no hash, so a binding rolls nothing there: each replica re-reads the
// mounted file when the kubelet syncs the Secret. A replica that still reports
// an older map past proxyProfileMapBound is restarted onto the current one,
// one pod at a time (proxyProfileMapStraggler).
//
// What every replica is known to hold is recorded on the identities Secret
// once confirmed (profileIdentitiesConfirmedAnnotation): each profile with a
// digest of its entries. A profile counts as loaded while its digest there
// matches the current map's, so a profile already loaded stays loaded while
// a later binding of another one waits. Each write of a new map cuts the
// record to the profiles whose entries the new map leaves unchanged
// (pruneProfileIdentitiesRecord), in the same write: a profile unbound and
// bound again, or whose tier changes and changes back, while a replica still
// holds the map in between, is confirmed afresh rather than matching a record
// from before.

const (
	// profileIdentitiesConfirmedAnnotation is on the identities Secret: the
	// profiles of the last map every replica of both proxies confirmed, each
	// as name=digest (profileIdentityDigests), sorted and comma-separated.
	// The proxies mount only the identities key, so they never see it.
	profileIdentitiesConfirmedAnnotation = "kubeagents.x-k8s.io/profile-identities-confirmed"
	// profileIdentitiesConfirmedMapAnnotation is on the identities Secret
	// beside the record: the hash of the map the record was stamped for. Each
	// write of a new map removes it, so a map that only drops a profile, which
	// leaves the record equal to the new map's digests, is still read from
	// the replicas before it counts as settled.
	profileIdentitiesConfirmedMapAnnotation = "kubeagents.x-k8s.io/profile-identities-confirmed-map"
	// profileIdentitiesRolloutAnnotation is on the identities Secret: the
	// proxies in rollout fallback (proxyNameKubeProxy, and
	// proxyNameCredentialProxy for the broker with its exec tier), sorted and
	// comma-separated. Only their templates carry the map's hash.
	profileIdentitiesRolloutAnnotation = "kubeagents.x-k8s.io/profile-identities-rollout"

	proxyNameKubeProxy       = "kube-proxy"
	proxyNameCredentialProxy = "credential-proxy" // #nosec G101 -- Container name, not a credential
	proxyNameExecTier        = "credential-proxy-exec"

	// podEvictionSubresource is the pod subresource a restart posts its
	// Eviction to (restartProxyProfileMapStraggler): the API server deletes
	// the pod only if the proxy's PodDisruptionBudget allows it.
	podEvictionSubresource = "eviction"
	// proxyEvictionTimeout bounds one restart's eviction call. A budget whose
	// status lags its spec answers 429 with a Retry-After of 10 seconds, which
	// client-go waits out before it retries, up to ten times, and the
	// reconcile runs one worker. The bound lets the first retry land and stops
	// the rest. A call it stops counts as not done, and a later pass tries
	// again.
	proxyEvictionTimeout = 15 * time.Second
	// proxyReplicaNotOwned is the verdict's reason for a straggler that the
	// restart leaves alone.
	proxyReplicaNotOwned = "no ReplicaSet of its Deployment controls it, so it is left alone"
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

// profileIdentitiesRollout is the proxies secret records in rollout
// fallback. A name it doesn't know is kept, and renders nothing.
func profileIdentitiesRollout(secret *corev1.Secret) map[string]bool {
	out := map[string]bool{}
	if secret == nil {
		return out
	}
	for _, name := range strings.Split(secret.Annotations[profileIdentitiesRolloutAnnotation], ",") {
		if name != "" {
			out[name] = true
		}
	}
	return out
}

// encodeProfileIdentitiesRollout is the annotation value for rollout.
func encodeProfileIdentitiesRollout(rollout map[string]bool) string {
	var names []string
	for name, on := range rollout {
		if on {
			names = append(names, name)
		}
	}
	slices.Sort(names)
	return strings.Join(names, ",")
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
	name       string
	deployment string
	selector   map[string]string
	port       int32
	family     string
	// rollout is the name its rollout fallback is recorded under: the exec
	// tier's template is the broker's, so the two fall back together.
	rollout string
}

// proxyProfileTargets are the Deployments that mount the identities Secret:
// kube-proxy, the broker, and the broker's exec tier when it runs.
func proxyProfileTargets(agent *agentv1alpha1.PlatformAgent) []proxyProfileTarget {
	targets := []proxyProfileTarget{
		{proxyNameKubeProxy, kubeProxyName(agent), kubeProxySelector(agent), kubeProxyMetricsPort, kubeProxyProfileGateInfoMetric, proxyNameKubeProxy},
		{proxyNameCredentialProxy, credentialProxyName(agent), credentialProxySelector(agent), credentialProxyMetricsPort, credentialProxyProfileGateInfoMetric, proxyNameCredentialProxy},
	}
	if credentialProxyExecTierEnabled(agent) {
		targets = append(targets, proxyProfileTarget{proxyNameExecTier, credentialProxyExecTierName(agent), credentialProxyExecTierSelector(agent), credentialProxyMetricsPort, credentialProxyProfileGateInfoMetric, proxyNameCredentialProxy})
	}
	return targets
}

// proxyReplicaPending is a replica not yet on the wanted map.
type proxyReplicaPending struct {
	Proxy string
	Pod   string
	// Seen is the generation it reports, or the read's error.
	Seen string
	// Reported: Seen is a generation the replica reported, so it runs and
	// answers, on another map. Otherwise it couldn't be read, or isn't
	// running.
	Reported bool
	// pod is the replica, for a restart (proxyProfileMapStraggler).
	pod *corev1.Pod
	// noneRunning: the proxy has pods but none running, and pod is one of
	// them. Nothing is restarted or rolled for it: the proxy waits for a
	// replica to run.
	noneRunning bool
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
	// pods are the proxy's pods that aren't finished, terminating and not
	// yet running ones included, for a restart's check that every other one
	// is up (proxyProfileMapStraggler).
	pods []*corev1.Pod
	// allReported: at least one replica runs, and every running replica
	// was read and reported the wanted map. Only that takes a proxy off the
	// rollout record (proxyProfileMapRollout); a replica that can't be read
	// confirms nothing about the proxy's reports.
	allReported bool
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
// between the two sees neither. A proxy with pods but none running (the
// broker's Recreate roll, between the old pod terminating and the new one
// starting) confirms nothing: no replica holds any map yet. One with no pod at
// all, or only failed and finished ones (scaled to zero, or not created yet),
// has nothing out of date.
func (r *PlatformAgentReconciler) confirmProxyProfileMap(ctx context.Context, agent *agentv1alpha1.PlatformAgent, target proxyProfileTarget, want string, writtenAt time.Time, known bool) (proxyProfileConfirmation, error) {
	out := proxyProfileConfirmation{Proxy: target.name}
	pods := &corev1.PodList{}
	if err := r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels(target.selector)); err != nil {
		return out, fmt.Errorf("listing %s pods: %w", target.name, err)
	}
	read := r.proxyGenerationReader()
	running, reported := 0, 0
	var idle *corev1.Pod
	for i := range pods.Items {
		pod := &pods.Items[i]
		if pod.Status.Phase == corev1.PodFailed || pod.Status.Phase == corev1.PodSucceeded {
			// Takes no new connection, and can outlast its replacement and
			// even a scale to zero, so it says nothing of a roll under way.
			continue
		}
		out.pods = append(out.pods, pod)
		switch {
		case pod.DeletionTimestamp != nil:
			// Takes no new connection.
			if idle == nil {
				idle = pod
			}
			continue
		case pod.Status.Phase != corev1.PodRunning:
			// Not started yet: one created after the write mounts the map,
			// one from before may have mounted the older one, and is read
			// once it runs.
			if idle == nil {
				idle = pod
			}
			if !a2aBusCreatedAfter(pod, writtenAt, known) {
				out.Pending = append(out.Pending, proxyReplicaPending{Proxy: target.name, Pod: pod.Name, Seen: "not running yet", pod: pod})
			}
			continue
		}
		running++
		reading, err := read(ctx, pod, target.port, target.family)
		if err == nil && !reading.Reports {
			reading, err = read(ctx, pod, target.port, target.family)
		}
		switch {
		case err != nil:
			if a2aBusCreatedAfter(pod, writtenAt, known) {
				continue
			}
			out.Pending = append(out.Pending, proxyReplicaPending{Proxy: target.name, Pod: pod.Name, Seen: err.Error(), pod: pod})
		case !reading.Reports:
			if out.Fallback == "" {
				out.Fallback = pod.Name
			}
		case reading.Generation != want:
			out.Pending = append(out.Pending, proxyReplicaPending{Proxy: target.name, Pod: pod.Name, Seen: reading.Generation, Reported: true, pod: pod})
		default:
			reported++
		}
	}
	if running == 0 && idle != nil && len(out.Pending) == 0 {
		out.Pending = append(out.Pending, proxyReplicaPending{Proxy: target.name, Pod: idle.Name, Seen: "no replica running yet", pod: idle, noneRunning: true})
	}
	out.allReported = running > 0 && reported == running
	// By name, so the replica the condition names doesn't move with the
	// list order and rewrite the status every pass.
	slices.SortFunc(out.Pending, func(a, b proxyReplicaPending) int { return strings.Compare(a.Pod, b.Pod) })
	out.Confirmed = len(out.Pending) == 0 && out.Fallback == ""
	return out, nil
}

const (
	// proxyProfileMapLoadedCondition reports whether every kube-proxy,
	// broker and exec-tier replica holds the profile identity map the
	// operator wrote. Written on the way out of a pass that read the profile
	// configuration, and removed when no profile role is rendered.
	proxyProfileMapLoadedCondition = "ProxyProfileMapLoaded"

	reasonProxyProfileMapAllReplicas = "AllReplicas"
	// reasonProxyProfileMapPending: a replica has not reported the map yet,
	// within proxyProfileMapBound of the write.
	reasonProxyProfileMapPending = "ReplicaPending"
	// reasonProxyProfileMapNotConfirmed: a replica still hasn't, past the
	// bound. One that reports an older map is restarted onto the current one
	// (proxyProfileMapStraggler); for one that can't be read, its proxy falls
	// back to its rollout.
	reasonProxyProfileMapNotConfirmed = "ReplicaNotConfirmed"
	// reasonProxyProfileMapFallback: a proxy can't report generations at all
	// (an image older than the readers, or no operator peer on its metrics
	// port), or a replica couldn't be read within the bound, so the map is
	// taken as loaded once its rollout completes.
	reasonProxyProfileMapFallback = "RolloutFallback"
	// reasonProxyProfileMapRestarted is the Warning Event for a replica
	// restarted onto the current map (restartProxyProfileMapStraggler).
	reasonProxyProfileMapRestarted = "ProxyReplicaRestarted"

	// proxyProfileMapBound is how long a replica may take to report a new
	// map before it is restarted, or its proxy falls back to its rollout: the
	// bus reload's bound (a2aBusReloadBound). A replica re-reads the mounted
	// file when the kubelet syncs the Secret, typically within a minute.
	proxyProfileMapBound = a2aBusReloadBound
	// proxyProfileMapRecheck is the requeue while a replica is pending.
	proxyProfileMapRecheck = a2aBusReloadRecheck
)

// proxyProfileMapWrittenAt is when the operator last wrote the identities
// Secret (a2aBusConfigWrittenAt, which reads its own field manager's entry).
func (r *PlatformAgentReconciler) proxyProfileMapWrittenAt(live *corev1.Secret) (time.Time, bool) {
	if r.profileIdentitiesWrittenAt != nil {
		return r.profileIdentitiesWrittenAt(live)
	}
	return a2aBusConfigWrittenAt(live)
}

// proxyProfileMapClock reads the live identities Secret and when it was
// written. No Secret (nil, nil), or none this operator's field manager wrote,
// leaves known false: no pod counts as started after the write, and there is
// no bound to wait out.
func (r *PlatformAgentReconciler) proxyProfileMapClock(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*corev1.Secret, time.Time, bool, error) {
	live := &corev1.Secret{}
	if err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: profileIdentitiesSecretName(agent)}, live); err != nil {
		return nil, time.Time{}, false, client.IgnoreNotFound(err)
	}
	at, known := r.proxyProfileMapWrittenAt(live)
	return live, at, known, nil
}

// proxyProfileMapUnreadable reports why the operator can't read target's
// replicas at all, or "": with no operator peer on the metrics port
// (operatorMetricsIngressRule renders none) a read would only time out where
// NetworkPolicy is enforced.
func (r *PlatformAgentReconciler) proxyProfileMapUnreadable(target proxyProfileTarget) string {
	if _, ok := operatorMetricsIngressRule(r.OperatorNamespace, target.port); !ok {
		return "the operator's namespace is unknown, so " + target.name + "'s policy admits no read of its metrics port"
	}
	return ""
}

// proxyProfileMapHeld is one proxy's answer for the holds: whether every
// replica holds want, by its own report or, failing that, by its rollout.
type proxyProfileMapHeld struct {
	target       proxyProfileTarget
	confirmation proxyProfileConfirmation
	// holds: the route and the holds may take the map as loaded here.
	holds bool
	// fallback says why the rollout decided, or "". The proxy's template
	// carries the map's hash from the next pass (profileIdentitiesRollout).
	fallback string
	// restart is the replica to restart this pass: past the bound, it still
	// reports an older map.
	restart *proxyReplicaPending
	// waiting says why no replica is restarted yet past the bound, or "".
	waiting string
}

// proxyProfileMapHolds decides target's answer. Confirmed by every replica is
// loaded. Otherwise the proxy falls back to its rollout (the map's hash on the
// template, every replica on the template) when it can't report: a replica
// without the gauge, or no read possible. Within the bound a replica on
// another map holds it. Past the bound (proxyProfileMapPastBound):
//   - one that can't be read, or isn't running yet, falls the proxy back to
//     its rollout;
//   - one that reports an older map falls it back too when a restart can't
//     help: the proxy is already in rollout fallback (pinned), where its
//     rollout decides, or the pod started after the write and so mounted
//     the current map already;
//   - otherwise it is restarted, one at a time (proxyProfileMapStraggler).
//
// A proxy with pods but none running waits for one, however long: no restart
// or rollout brings up a replica sooner.
func (r *PlatformAgentReconciler) proxyProfileMapHolds(ctx context.Context, agent *agentv1alpha1.PlatformAgent, target proxyProfileTarget, want string, writtenAt time.Time, known, pinned bool, now time.Time) (proxyProfileMapHeld, error) {
	log := logf.FromContext(ctx)
	held := proxyProfileMapHeld{target: target, confirmation: proxyProfileConfirmation{Proxy: target.name}}
	dep := &appsv1.Deployment{}
	readDeployment := func() (bool, error) {
		if err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: target.deployment}, dep); err != nil {
			return false, client.IgnoreNotFound(err)
		}
		return true, nil
	}
	if why := r.proxyProfileMapUnreadable(target); why != "" {
		held.fallback = why
	} else {
		confirmation, err := r.confirmProxyProfileMap(ctx, agent, target, want, writtenAt, known)
		if err != nil {
			return held, err
		}
		held.confirmation = confirmation
		switch {
		case confirmation.Confirmed:
			held.holds = true
			return held, nil
		case confirmation.Fallback != "":
			held.fallback = "replica " + confirmation.Fallback + " reports no profile map generation (an image older than the readers)"
		default:
			var late []proxyReplicaPending
			for _, p := range confirmation.Pending {
				switch {
				case p.noneRunning || !proxyProfileMapPastBound(p.pod, writtenAt, known, now):
				case !p.Reported:
					held.fallback = fmt.Sprintf("replica %s has not reported the map within %s (%s)", p.Pod, proxyProfileMapBound, p.Seen)
				case pinned:
					held.fallback = fmt.Sprintf("replica %s still reports another map past %s, and %s is in rollout fallback, so its rollout decides", p.Pod, proxyProfileMapBound, target.name)
				case known && a2aBusCreatedAfter(p.pod, writtenAt, known):
					held.fallback = fmt.Sprintf("replica %s started after the map's write and still reports another map past %s, so a restart would not help", p.Pod, proxyProfileMapBound)
				default:
					late = append(late, p)
				}
				if held.fallback != "" {
					break
				}
			}
			if held.fallback == "" {
				if len(late) > 0 {
					found, err := readDeployment()
					if err != nil {
						return held, err
					}
					held.restart, held.waiting = proxyProfileMapStraggler(late, confirmation.pods, found && deploymentSettled(dep), now)
				}
				return held, nil
			}
		}
	}
	if found, err := readDeployment(); err != nil || !found {
		return held, err
	}
	held.holds = deploymentRolledOutOnProfileMap(dep, want)
	log.Info("a proxy's loaded profile map can't be confirmed from its replicas; falling back to its rollout",
		"name", agent.Name, "namespace", agent.Namespace, "proxy", target.name, "why", held.fallback, "rolledOut", held.holds)
	return held, nil
}

// deploymentSettled reports whether dep has finished rolling: its current
// generation observed, and every replica updated and available.
func deploymentSettled(dep *appsv1.Deployment) bool {
	replicas := int32(1)
	if dep.Spec.Replicas != nil {
		replicas = *dep.Spec.Replicas
	}
	s := dep.Status
	return s.ObservedGeneration == dep.Generation && s.UpdatedReplicas == replicas && s.AvailableReplicas >= replicas && s.Replicas == replicas
}

// proxyProfileMapPastBound reports whether pod has had proxyProfileMapBound
// to take the map: from the write, or from its own creation when that came
// later (a replacement still starting) or the write time is unknown.
func proxyProfileMapPastBound(pod *corev1.Pod, writtenAt time.Time, known bool, now time.Time) bool {
	since := pod.CreationTimestamp.Time
	if known && writtenAt.After(since) {
		since = writtenAt
	}
	return now.Sub(since) >= proxyProfileMapBound
}

// proxyProfileMapStraggler picks the replica to restart: the first of late,
// each past the bound on an older map. It restarts only while the proxy's
// Deployment has settled (settled) and every other pod of the proxy is
// running, not terminating, and has been Ready for a2aBusReadyBeforeRestart:
// one restart at a time, and none while another replica is down, starting,
// terminating or just back, or while a roll is under way. Otherwise it says
// why it waits. The restart is an eviction, which the proxy's
// PodDisruptionBudget can still refuse (restartProxyProfileMapStraggler).
func proxyProfileMapStraggler(late []proxyReplicaPending, pods []*corev1.Pod, settled bool, now time.Time) (*proxyReplicaPending, string) {
	p := late[0]
	if !settled {
		return nil, "restarting it once its Deployment has every replica updated and available"
	}
	for _, o := range pods {
		if o.Name == p.Pod {
			continue
		}
		if o.DeletionTimestamp != nil || o.Status.Phase != corev1.PodRunning || !a2aBusReadyFor(o, a2aBusReadyBeforeRestart, now) {
			return nil, fmt.Sprintf("restarting it once replica %s has been Ready for %s", o.Name, a2aBusReadyBeforeRestart)
		}
	}
	return &p, ""
}

// deploymentRolledOutOnProfileMap reports whether every replica of dep runs
// its current template and that template carries want as the map's hash
// (credentialProxyProfileIdentitiesSHA256EnvVar): a replica started from it
// mounted that map, and one with that pin loads no broader one.
func deploymentRolledOutOnProfileMap(dep *appsv1.Deployment, want string) bool {
	pinned := false
	for _, c := range dep.Spec.Template.Spec.Containers {
		for _, env := range c.Env {
			if env.Name == credentialProxyProfileIdentitiesSHA256EnvVar && env.Value == want {
				pinned = true
			}
		}
	}
	replicas := int32(1)
	if dep.Spec.Replicas != nil {
		replicas = *dep.Spec.Replicas
	}
	s := dep.Status
	return pinned && s.ObservedGeneration == dep.Generation &&
		s.UpdatedReplicas == replicas && s.AvailableReplicas >= replicas && s.Replicas == replicas
}

// proxyProfileMapConfirmManager is the field manager the record is written
// under. Not fieldOwner: the write clock (proxyProfileMapWrittenAt) reads
// fieldOwner's entry, and stamping the record must not restart it.
const proxyProfileMapConfirmManager = fieldOwner + "-proxy-confirm"

// proxyProfileMapTornDown is the verdict that removes the condition: the
// profile configuration was read and confers the role on nobody.
var proxyProfileMapTornDown = &metav1.Condition{Type: proxyProfileMapLoadedCondition}

// proxyProfileMapPass is what one pass decided: the condition to write on the
// way out (nil leaves it), and how soon to look again (0: no need).
type proxyProfileMapPass struct {
	verdict *metav1.Condition
	requeue time.Duration
}

// kubeProxyHoldsProfileMap is kube-proxy's answer for the route, from the
// pass's own read of the profile configuration; held is false whenever it
// can't tell, which keeps the route as it is.
func (r *PlatformAgentReconciler) kubeProxyHoldsProfileMap(ctx context.Context, agent *agentv1alpha1.PlatformAgent, read credentialProxyProfileRead, now time.Time) (proxyProfileMapHeld, error) {
	live, writtenAt, known, err := r.proxyProfileMapClock(ctx, agent)
	if err != nil {
		return proxyProfileMapHeld{}, err
	}
	if proxyProfileMapSettled(live, read.config) {
		return proxyProfileMapHeld{target: proxyProfileTargets(agent)[0], holds: true, confirmation: proxyProfileConfirmation{Proxy: proxyNameKubeProxy, Confirmed: true}}, nil
	}
	target := proxyProfileTargets(agent)[0]
	return r.proxyProfileMapHolds(ctx, agent, target, profileIdentitiesSHA256(read.config), writtenAt, known, profileIdentitiesRollout(live)[target.rollout], now)
}

// reconcileProxyProfileMap decides the pass's verdict once both proxies have
// reconciled. kube-proxy counts only where it renders the gate (a kube-proxy
// without one serves no profile worker), and its answer is the one
// reconcileKubeProxy reached when it asked, or is asked here. The broker and
// the exec tier are asked here. When every proxy holds the map it records
// each profile's digest as confirmed (profileIdentitiesConfirmedAnnotation),
// which releases a newly bound profile to dispatch and its card.
func (r *PlatformAgentReconciler) reconcileProxyProfileMap(ctx context.Context, agent *agentv1alpha1.PlatformAgent, read credentialProxyProfileRead, kubeProxy kubeProxyProfileState, now time.Time) (proxyProfileMapPass, error) {
	if read.err != nil {
		return proxyProfileMapPass{}, nil
	}
	if !read.config.enabled() {
		return proxyProfileMapPass{verdict: proxyProfileMapTornDown}, nil
	}
	live, writtenAt, known, err := r.proxyProfileMapClock(ctx, agent)
	if err != nil || live == nil {
		return proxyProfileMapPass{}, err
	}
	if proxyProfileMapSettled(live, read.config) {
		// Confirmed by an earlier pass. Its condition write can have failed
		// after the record landed, so a condition still not True is set
		// here, with no replica read.
		if c := meta.FindStatusCondition(agent.Status.Conditions, proxyProfileMapLoadedCondition); c == nil || c.Status != metav1.ConditionTrue {
			return proxyProfileMapPass{verdict: &metav1.Condition{Type: proxyProfileMapLoadedCondition, Status: metav1.ConditionTrue,
				Reason: reasonProxyProfileMapAllReplicas, Message: "every kube-proxy and broker replica holds the recorded map"}}, nil
		}
		return proxyProfileMapPass{}, nil
	}
	want := profileIdentitiesSHA256(read.config)
	targets := proxyProfileTargets(agent)
	rollout := profileIdentitiesRollout(live)
	var answers []proxyProfileMapHeld
	switch {
	case !kubeProxy.gate.enabled():
	case kubeProxy.mapHeld != nil:
		answers = append(answers, *kubeProxy.mapHeld)
	default:
		held, err := r.proxyProfileMapHolds(ctx, agent, targets[0], want, writtenAt, known, rollout[targets[0].rollout], now)
		if err != nil {
			return proxyProfileMapPass{}, err
		}
		answers = append(answers, held)
	}
	for _, target := range targets[1:] {
		held, err := r.proxyProfileMapHolds(ctx, agent, target, want, writtenAt, known, rollout[target.rollout], now)
		if err != nil {
			return proxyProfileMapPass{}, err
		}
		answers = append(answers, held)
	}
	pass := proxyProfileMapPass{verdict: proxyProfileMapVerdict(answers, want, nil)}
	confirmed := pass.verdict.Status == metav1.ConditionTrue
	if !confirmed {
		pass.requeue = proxyProfileMapRecheck
	}
	if err := r.stampProxyProfileMap(ctx, live, read.config, confirmed, proxyProfileMapRollout(rollout, answers)); err != nil {
		return pass, err
	}
	notRestarted := map[string]string{}
	for _, a := range answers {
		if a.restart != nil {
			why, err := r.restartProxyProfileMapStraggler(ctx, agent, a.target, *a.restart, want)
			if err != nil {
				return pass, err
			}
			if why != "" {
				notRestarted[a.restart.Pod] = why
			}
		}
	}
	if len(notRestarted) > 0 {
		// The verdict was read before the restarts: it says why a replica it
		// names as restarting is not.
		pass.verdict = proxyProfileMapVerdict(answers, want, notRestarted)
	}
	// After the restarts, so that the Event carries the verdict's last message.
	if c := meta.FindStatusCondition(agent.Status.Conditions, proxyProfileMapLoadedCondition); pass.verdict.Reason == reasonProxyProfileMapNotConfirmed &&
		(c == nil || c.Reason != reasonProxyProfileMapNotConfirmed) {
		r.recordEvent(agent, corev1.EventTypeWarning, reasonProxyProfileMapNotConfirmed, pass.verdict.Message)
	}
	return pass, nil
}

// proxyProfileMapRollout is the rollout fallback record after a pass's
// answers: a proxy one of whose Deployments fell back is on it, and one whose
// every Deployment had every running replica read and report the map comes
// off (allReported; a replica that can't be read proves nothing). Its template drops
// the map's hash, a roll of its own, after which a binding rolls it no more).
// A proxy still pending, or not asked, keeps what it had.
func proxyProfileMapRollout(was map[string]bool, answers []proxyProfileMapHeld) map[string]bool {
	out := map[string]bool{}
	for name, on := range was {
		out[name] = on
	}
	fell, confirmed := map[string]bool{}, map[string]bool{}
	for _, a := range answers {
		name := a.target.rollout
		if _, seen := confirmed[name]; !seen {
			confirmed[name] = true
		}
		if a.fallback != "" {
			fell[name] = true
		}
		if !a.confirmation.allReported {
			confirmed[name] = false
		}
	}
	for name, ok := range confirmed {
		switch {
		case fell[name]:
			out[name] = true
		case ok:
			delete(out, name)
		}
	}
	return out
}

// Restart: a proxy replica still on an older profile map past the bound, through its
// PodDisruptionBudget (restartProxyProfileMapStraggler evicts it). Namespaced, like every
// write on a namespaced kind other than the custom resources'.
// +kubebuilder:rbac:groups="",resources=pods/eviction,verbs=create,namespace=kubeagents-system

// restartProxyProfileMapStraggler evicts the replica p of target, which past
// the bound still reports an older map: its Deployment recreates it, and the
// new pod mounts the current map. The eviction goes through the proxy's
// PodDisruptionBudget. Only a pod a ReplicaSet of the live Deployment controls
// is evicted, by its UID, so a pod replaced or adopted in the meantime is left
// alone. An eviction that does not go through is logged. Either way the reason
// is returned for the verdict's message: the pass keeps its verdict, and a
// later pass looks again.
func (r *PlatformAgentReconciler) restartProxyProfileMapStraggler(ctx context.Context, agent *agentv1alpha1.PlatformAgent, target proxyProfileTarget, p proxyReplicaPending, want string) (string, error) {
	dep := &appsv1.Deployment{}
	if err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: target.deployment}, dep); err != nil {
		return "", client.IgnoreNotFound(err)
	}
	owner := metav1.GetControllerOf(p.pod)
	if owner == nil || owner.Kind != "ReplicaSet" {
		return proxyReplicaNotOwned, nil
	}
	rs := &appsv1.ReplicaSet{}
	if err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: owner.Name}, rs); err != nil {
		return "", client.IgnoreNotFound(err)
	}
	if rs.UID != owner.UID || !metav1.IsControlledBy(rs, dep) {
		return proxyReplicaNotOwned, nil
	}
	uid := p.pod.UID
	eviction := &policyv1.Eviction{
		ObjectMeta:    metav1.ObjectMeta{Name: p.pod.Name, Namespace: p.pod.Namespace},
		DeleteOptions: &metav1.DeleteOptions{Preconditions: &metav1.Preconditions{UID: &uid}},
	}
	evictCtx, cancel := context.WithTimeout(ctx, proxyEvictionTimeout)
	defer cancel()
	if err := r.SubResource(podEvictionSubresource).Create(evictCtx, p.pod, eviction); err != nil {
		if apierrors.IsNotFound(err) || apierrors.IsConflict(err) {
			return "", nil
		}
		// A refusal (the budget's 429, a 403 under RBAC older than this image, a 500 for a
		// pod two budgets select) keeps this pass's verdict: an error here would make
		// Reconcile drop it (step 11a). A later pass tries again.
		logf.FromContext(ctx).Info("could not evict a proxy replica onto the current profile map; trying again on a later pass",
			"name", agent.Name, "namespace", agent.Namespace, "proxy", target.name, "pod", p.Pod, "error", err.Error())
		return proxyEvictionRefusal(err, errors.Is(err, context.DeadlineExceeded) || errors.Is(evictCtx.Err(), context.DeadlineExceeded)), nil
	}
	short := want
	if len(short) > 12 {
		short = short[:12]
	}
	logf.FromContext(ctx).Info("restarted a proxy replica that didn't load the profile map in time",
		"name", agent.Name, "namespace", agent.Namespace, "proxy", target.name, "pod", p.Pod, "reports", p.Seen, "want", want)
	r.recordEvent(agent, corev1.EventTypeWarning, reasonProxyProfileMapRestarted,
		fmt.Sprintf("Restarted %s pod %s: it still reported another profile map %s after the write, so it restarts onto map %s.", target.name, p.Pod, proxyProfileMapBound, short))
	return "", nil
}

// proxyEvictionRefusal says, for the condition's message, why a restart's
// eviction did not go through, and that a later pass tries again: the API
// server's answer, the error that ended the call, or, for a call that ran out
// of time, the bound. That error is not quoted: client-go words it differently
// from one call to the next, and a message that changes rewrites the condition.
func proxyEvictionRefusal(err error, timedOut bool) string {
	switch why := strings.TrimSuffix(err.Error(), "."); {
	case timedOut:
		return fmt.Sprintf("its eviction did not complete within %s; trying again", proxyEvictionTimeout)
	case apierrors.ReasonForError(err) == metav1.StatusReasonUnknown:
		return fmt.Sprintf("its eviction did not complete (%s); trying again", why)
	default:
		return fmt.Sprintf("its eviction is refused (%s); trying again", why)
	}
}

// proxyProfileMapVerdict is the condition for the proxies' answers. True
// when every proxy holds the map, by its replicas' reports (AllReplicas) or
// by a rollout fallback (RolloutFallback, saying why). Otherwise False,
// naming the first replica holding it up: ReplicaPending within the bound,
// ReplicaNotConfirmed once its proxy has fallen back to a rollout that hasn't
// finished. notRestarted names, by pod, a straggler this pass did not
// restart, and why.
func proxyProfileMapVerdict(answers []proxyProfileMapHeld, want string, notRestarted map[string]string) *metav1.Condition {
	short := want
	if len(short) > 12 {
		short = short[:12]
	}
	var fallbacks []string
	for _, a := range answers {
		if a.holds {
			if a.fallback != "" {
				fallbacks = append(fallbacks, a.confirmation.Proxy+": "+a.fallback)
			}
			continue
		}
		if a.fallback != "" {
			return &metav1.Condition{Type: proxyProfileMapLoadedCondition, Status: metav1.ConditionFalse, Reason: reasonProxyProfileMapNotConfirmed,
				Message: fmt.Sprintf("%s: %s; waiting for its rollout onto map %s", a.confirmation.Proxy, a.fallback, short)}
		}
		describe := func(p proxyReplicaPending) string {
			seen := p.Seen
			if len(seen) > 12 && !strings.Contains(seen, " ") {
				seen = seen[:12]
			}
			return fmt.Sprintf("replica %s of %s reports %q, want map %s", p.Pod, a.confirmation.Proxy, seen, short)
		}
		switch {
		case a.restart != nil:
			why := "restarting it"
			if w := notRestarted[a.restart.Pod]; w != "" {
				why = w
			}
			return &metav1.Condition{Type: proxyProfileMapLoadedCondition, Status: metav1.ConditionFalse, Reason: reasonProxyProfileMapNotConfirmed,
				Message: fmt.Sprintf("%s past %s: %s", describe(*a.restart), proxyProfileMapBound, why)}
		case a.waiting != "" && len(a.confirmation.Pending) > 0:
			return &metav1.Condition{Type: proxyProfileMapLoadedCondition, Status: metav1.ConditionFalse, Reason: reasonProxyProfileMapNotConfirmed,
				Message: fmt.Sprintf("%s past %s: %s", describe(a.confirmation.Pending[0]), proxyProfileMapBound, a.waiting)}
		}
		message := fmt.Sprintf("%s has not confirmed map %s", a.confirmation.Proxy, short)
		if len(a.confirmation.Pending) > 0 {
			message = describe(a.confirmation.Pending[0])
		}
		return &metav1.Condition{Type: proxyProfileMapLoadedCondition, Status: metav1.ConditionFalse, Reason: reasonProxyProfileMapPending, Message: message}
	}
	if len(fallbacks) > 0 {
		return &metav1.Condition{Type: proxyProfileMapLoadedCondition, Status: metav1.ConditionTrue, Reason: reasonProxyProfileMapFallback,
			Message: fmt.Sprintf("map %s, taken from rollouts: %s", short, strings.Join(fallbacks, "; "))}
	}
	return &metav1.Condition{Type: proxyProfileMapLoadedCondition, Status: metav1.ConditionTrue, Reason: reasonProxyProfileMapAllReplicas,
		Message: fmt.Sprintf("every kube-proxy and broker replica reports map %s", short)}
}

// stampProxyProfileMap writes a pass's record on the live identities Secret,
// under its own field manager: with confirmed, c's digests and its hash as
// the confirmed map; and the proxies in rollout fallback.
func (r *PlatformAgentReconciler) stampProxyProfileMap(ctx context.Context, live *corev1.Secret, c credentialProxyProfileConfig, confirmed bool, rollout map[string]bool) error {
	want := map[string]string{profileIdentitiesRolloutAnnotation: encodeProfileIdentitiesRollout(rollout)}
	if confirmed {
		want[profileIdentitiesConfirmedAnnotation] = encodeProfileIdentityDigests(profileIdentityDigests(c))
		want[profileIdentitiesConfirmedMapAnnotation] = profileIdentitiesSHA256(c)
	}
	base := live.DeepCopy()
	changed := false
	for key, value := range want {
		current, ok := live.Annotations[key]
		switch {
		case value == "" && ok:
			delete(live.Annotations, key)
			changed = true
		case value != "" && current != value:
			if live.Annotations == nil {
				live.Annotations = map[string]string{}
			}
			live.Annotations[key] = value
			changed = true
		}
	}
	if !changed {
		return nil
	}
	return r.Patch(ctx, live, client.MergeFromWithOptions(base, client.MergeFromWithOptimisticLock{}), client.FieldOwner(proxyProfileMapConfirmManager))
}

// syncProxyProfileMapLoaded writes the pass's verdict, the way
// syncDispatcherJobMode does.
func (r *PlatformAgentReconciler) syncProxyProfileMapLoaded(ctx context.Context, agent *agentv1alpha1.PlatformAgent, verdict *metav1.Condition) error {
	switch verdict {
	case nil:
		return nil
	case proxyProfileMapTornDown:
		if meta.RemoveStatusCondition(&agent.Status.Conditions, proxyProfileMapLoadedCondition) {
			return r.Status().Update(ctx, agent)
		}
		return nil
	}
	condition := *verdict
	condition.LastTransitionTime = metav1.Now()
	if !meta.SetStatusCondition(&agent.Status.Conditions, condition) {
		return nil
	}
	return r.Status().Update(ctx, agent)
}

// profileIdentitiesFromSecret reads the map back from the Secret's data, as
// the proxies do; false when there is none or it doesn't decode.
func profileIdentitiesFromSecret(secret *corev1.Secret) (credentialProxyProfileConfig, bool) {
	var m map[string]struct {
		Profile string `json:"profile"`
		Tier    string `json:"tier"`
	}
	if err := json.Unmarshal(secret.Data[profileIdentitiesKey], &m); err != nil {
		return credentialProxyProfileConfig{}, false
	}
	var c credentialProxyProfileConfig
	for sa, e := range m {
		c.Identities = append(c.Identities, credentialProxyProfileIdentity{ServiceAccount: sa, Profile: e.Profile, Tier: e.Tier})
	}
	return c, true
}

// proxyHeldProfiles is the profiles in the current map that no proxy pass
// has confirmed at their current identities: a newly bound profile, or one
// whose tier changed, until every replica holds the map. A profile not in
// the map is never held here, and neither is any profile when there is no
// Secret yet. A map that doesn't decode holds every profile.
func proxyHeldProfiles(ctx context.Context, reader client.Reader, agent *agentv1alpha1.PlatformAgent, profiles []string) (map[string]bool, error) {
	secret := &corev1.Secret{}
	if err := reader.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: profileIdentitiesSecretName(agent)}, secret); err != nil {
		if apierrors.IsNotFound(err) {
			return map[string]bool{}, nil
		}
		return nil, fmt.Errorf("reading the profile identity Secret for the proxies' confirmation: %w", err)
	}
	held := map[string]bool{}
	c, ok := profileIdentitiesFromSecret(secret)
	if !ok {
		for _, p := range profiles {
			held[p] = true
		}
		return held, nil
	}
	confirmed := confirmedProfiles(secret, c)
	for p := range profileIdentityDigests(c) {
		if !confirmed[p] {
			held[p] = true
		}
	}
	return held, nil
}

// proxyProfileMapSettled reports whether a pass has already recorded every
// proxy holding c: the record is c's, entry for entry. A replica started
// since mounts the same map, so nothing is read again until the map changes;
// a pass on a settled map reads no replica.
func proxyProfileMapSettled(live *corev1.Secret, c credentialProxyProfileConfig) bool {
	if live == nil {
		return false
	}
	record, ok := live.Annotations[profileIdentitiesConfirmedAnnotation]
	return ok && record == encodeProfileIdentityDigests(profileIdentityDigests(c)) &&
		live.Annotations[profileIdentitiesConfirmedMapAnnotation] == profileIdentitiesSHA256(c)
}

// pruneProfileIdentitiesRecord cuts the record on secret to the profiles
// whose digest in c, the map about to be written, is the one recorded, and
// drops the annotation when none is left.
func pruneProfileIdentitiesRecord(secret *corev1.Secret, c credentialProxyProfileConfig) {
	delete(secret.Annotations, profileIdentitiesConfirmedMapAnnotation)
	record, ok := secret.Annotations[profileIdentitiesConfirmedAnnotation]
	if !ok {
		return
	}
	kept := map[string]string{}
	current := profileIdentityDigests(c)
	for profile, digest := range decodeProfileIdentityDigests(record) {
		if current[profile] == digest {
			kept[profile] = digest
		}
	}
	if len(kept) == 0 {
		delete(secret.Annotations, profileIdentitiesConfirmedAnnotation)
		return
	}
	secret.Annotations[profileIdentitiesConfirmedAnnotation] = encodeProfileIdentityDigests(kept)
}
