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
	"fmt"
	"slices"
	"strings"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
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
// confirm, and that proxy falls back to the Deployment's rollout as today
// (the map's hash on the template rolls it, and a replica started after the
// write mounted the current map).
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

	proxyNameKubeProxy       = "kube-proxy"
	proxyNameCredentialProxy = "credential-proxy" // #nosec G101 -- Container name, not a credential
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
	name       string
	deployment string
	selector   map[string]string
	port       int32
	family     string
}

// proxyProfileTargets are the Deployments that mount the identities Secret:
// kube-proxy, the broker, and the broker's exec tier when it runs.
func proxyProfileTargets(agent *agentv1alpha1.PlatformAgent) []proxyProfileTarget {
	targets := []proxyProfileTarget{
		{proxyNameKubeProxy, kubeProxyName(agent), kubeProxySelector(agent), kubeProxyMetricsPort, kubeProxyProfileGateInfoMetric},
		{proxyNameCredentialProxy, credentialProxyName(agent), credentialProxySelector(agent), credentialProxyMetricsPort, credentialProxyProfileGateInfoMetric},
	}
	if credentialProxyExecTierEnabled(agent) {
		targets = append(targets, proxyProfileTarget{proxyNameExecTier, credentialProxyExecTierName(agent), credentialProxyExecTierSelector(agent), credentialProxyMetricsPort, credentialProxyProfileGateInfoMetric})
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
		switch {
		case pod.DeletionTimestamp != nil, pod.Status.Phase == corev1.PodFailed, pod.Status.Phase == corev1.PodSucceeded:
			// Takes no new connection.
			continue
		case pod.Status.Phase != corev1.PodRunning:
			// Not started yet: one created after the write mounts the map,
			// one from before may have mounted the older one, and is read
			// once it runs.
			if !a2aBusCreatedAfter(pod, writtenAt, known) {
				out.Pending = append(out.Pending, proxyReplicaPending{Proxy: target.name, Pod: pod.Name, Seen: "not running yet"})
			}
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
	// bound. Its proxy falls back to its rollout, so nothing waits on it.
	reasonProxyProfileMapNotConfirmed = "ReplicaNotConfirmed"
	// reasonProxyProfileMapFallback: a proxy can't report generations at all
	// (an image older than the readers, or no operator peer on its metrics
	// port), so the map is taken as loaded once its rollout completes.
	reasonProxyProfileMapFallback = "RolloutFallback"

	// proxyProfileMapBound is how long a replica may take to report a new
	// map before its proxy falls back to its rollout: the bus reload's bound
	// (a2aBusReloadBound). A replica re-reads the mounted file when the
	// kubelet syncs the Secret, typically within a minute.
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
	confirmation proxyProfileConfirmation
	// holds: the route and the holds may take the map as loaded here.
	holds bool
	// fallback says why the rollout decided, or "".
	fallback string
}

// proxyProfileMapHolds decides target's answer. Confirmed by every replica is
// loaded. Otherwise the proxy falls back to its rollout (today's roll: the
// map's hash on the template, every replica on the template) when it can't
// report (a replica without the gauge, or no read possible) or when the
// bound has passed since the write, or the write time is unknown. Within the
// bound, a replica on another map holds it.
func (r *PlatformAgentReconciler) proxyProfileMapHolds(ctx context.Context, agent *agentv1alpha1.PlatformAgent, target proxyProfileTarget, want string, writtenAt time.Time, known bool, now time.Time) (proxyProfileMapHeld, error) {
	log := logf.FromContext(ctx)
	held := proxyProfileMapHeld{confirmation: proxyProfileConfirmation{Proxy: target.name}}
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
		case !known:
			// No write of this operator's on record (a Secret an older
			// operator wrote, before the first change since the upgrade):
			// nothing to measure a bound from, so none is waited out.
			held.fallback = fmt.Sprintf("replica %s has not reported the map, and the map's write time is unknown", confirmation.Pending[0].Pod)
		case now.Sub(writtenAt) >= proxyProfileMapBound:
			held.fallback = fmt.Sprintf("replica %s has not reported the map within %s of the write", confirmation.Pending[0].Pod, proxyProfileMapBound)
		default:
			return held, nil
		}
	}
	dep := &appsv1.Deployment{}
	if err := r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: target.deployment}, dep); err != nil {
		return held, client.IgnoreNotFound(err)
	}
	held.holds = deploymentRolledOutOnProfileMap(dep, want)
	log.Info("a proxy's loaded profile map can't be confirmed from its replicas; falling back to its rollout",
		"name", agent.Name, "namespace", agent.Namespace, "proxy", target.name, "why", held.fallback, "rolledOut", held.holds)
	return held, nil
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
		return proxyProfileMapHeld{holds: true, confirmation: proxyProfileConfirmation{Proxy: proxyNameKubeProxy, Confirmed: true}}, nil
	}
	return r.proxyProfileMapHolds(ctx, agent, proxyProfileTargets(agent)[0], profileIdentitiesSHA256(read.config), writtenAt, known, now)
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
	var answers []proxyProfileMapHeld
	switch {
	case !kubeProxy.gate.enabled():
	case kubeProxy.mapHeld != nil:
		answers = append(answers, *kubeProxy.mapHeld)
	default:
		held, err := r.proxyProfileMapHolds(ctx, agent, targets[0], want, writtenAt, known, now)
		if err != nil {
			return proxyProfileMapPass{}, err
		}
		answers = append(answers, held)
	}
	for _, target := range targets[1:] {
		held, err := r.proxyProfileMapHolds(ctx, agent, target, want, writtenAt, known, now)
		if err != nil {
			return proxyProfileMapPass{}, err
		}
		answers = append(answers, held)
	}
	pass := proxyProfileMapPass{verdict: proxyProfileMapVerdict(answers, want)}
	if pass.verdict.Status != metav1.ConditionTrue {
		pass.requeue = proxyProfileMapRecheck
		if c := meta.FindStatusCondition(agent.Status.Conditions, proxyProfileMapLoadedCondition); pass.verdict.Reason == reasonProxyProfileMapNotConfirmed &&
			(c == nil || c.Reason != reasonProxyProfileMapNotConfirmed) {
			r.recordEvent(agent, corev1.EventTypeWarning, reasonProxyProfileMapNotConfirmed, pass.verdict.Message)
		}
		return pass, nil
	}
	return pass, r.stampProxyProfileMapConfirmed(ctx, live, read.config)
}

// proxyProfileMapVerdict is the condition for the proxies' answers. True
// when every proxy holds the map, by its replicas' reports (AllReplicas) or
// by a rollout fallback (RolloutFallback, saying why). Otherwise False,
// naming the first replica holding it up: ReplicaPending within the bound,
// ReplicaNotConfirmed once its proxy has fallen back to a rollout that hasn't
// finished.
func proxyProfileMapVerdict(answers []proxyProfileMapHeld, want string) *metav1.Condition {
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
		message := fmt.Sprintf("%s has not confirmed map %s", a.confirmation.Proxy, short)
		if len(a.confirmation.Pending) > 0 {
			p := a.confirmation.Pending[0]
			seen := p.Seen
			if len(seen) > 12 && !strings.Contains(seen, " ") {
				seen = seen[:12]
			}
			message = fmt.Sprintf("replica %s of %s reports %q, want map %s", p.Pod, a.confirmation.Proxy, seen, short)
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

// stampProxyProfileMapConfirmed records c's digests as confirmed on the live
// identities Secret, under its own field manager.
func (r *PlatformAgentReconciler) stampProxyProfileMapConfirmed(ctx context.Context, live *corev1.Secret, c credentialProxyProfileConfig) error {
	record := encodeProfileIdentityDigests(profileIdentityDigests(c))
	if live.Annotations[profileIdentitiesConfirmedAnnotation] == record {
		return nil
	}
	base := live.DeepCopy()
	if live.Annotations == nil {
		live.Annotations = map[string]string{}
	}
	live.Annotations[profileIdentitiesConfirmedAnnotation] = record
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
	return ok && record == encodeProfileIdentityDigests(profileIdentityDigests(c))
}

// pruneProfileIdentitiesRecord cuts the record on secret to the profiles
// whose digest in c, the map about to be written, is the one recorded, and
// drops the annotation when none is left.
func pruneProfileIdentitiesRecord(secret *corev1.Secret, c credentialProxyProfileConfig) {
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
