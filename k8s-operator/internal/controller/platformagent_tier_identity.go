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
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The per-tier identity switch (#9522, design #9489): spec.security.tierIdentity,
// the TierIdentityReady condition, status.tierIdentity, and A2A_TIER_IDENTITY
// on the gateway, the broker and kube-proxy.
//
// Two gates keep Enabled from ever being a half-switch. This release's: every
// entry of tierIdentityPrerequisites is in it. This install's: the broker's own
// tier-identity probe has passed for every in-scope cluster and tier. Enabled
// renders the env only after both, the first time; then it stays on, and a
// cluster or tier that stops passing has its commands refused by the broker
// and kube-proxy, never sent on the shared identity.
const (
	tierIdentityReadyConditionType = "TierIdentityReady"

	// tierIdentityEnvVar is the one switch every component reads: "true" is
	// on, anything else (unset included) is off.
	tierIdentityEnvVar  = "A2A_TIER_IDENTITY"
	tierIdentityEnvOn   = "true"
	tierIdentityEnabled = "Enabled"

	reasonTierIdentityPrerequisitesMissing    = "PrerequisitesMissing"
	reasonTierIdentityTiersWithoutPermissions = "TiersWithoutPermissions"
	reasonTierIdentityProbeUnavailable        = "ProbeUnavailable"
	reasonTierIdentityProbeStale              = "ProbeStale"
	reasonTierIdentityNoClusters              = "NoClustersProbed"
	reasonTierIdentityClustersNotReady        = "ClustersNotReady"
	reasonTierIdentityReadyNotEnabled         = "ReadyNotEnabled"
	reasonTierIdentityReady                   = "Ready"

	// tierIdentityResultsPath is where the broker serves its last probe run,
	// read-only, on its metrics listener behind its control credential
	// (#9520). A read never mints.
	tierIdentityResultsPath = "/tier-identity"

	// tierIdentityProbeInterval is how often the broker runs its probe; a
	// run older than two intervals is stale.
	tierIdentityProbeInterval = 10 * time.Minute

	// tierIdentityClockSkew is how far ahead of the operator's clock a
	// reported run may be before it counts as wrong.
	tierIdentityClockSkew = 2 * time.Minute

	// tierIdentityActivatedAnnotation keeps the activation on the object's
	// metadata as well as in status.tierIdentity: an older operator's typed
	// status write drops a status field it doesn't know, but leaves an
	// annotation, so a rollback and roll forward doesn't lose it.
	tierIdentityActivatedAnnotation = "kubeagents.x-k8s.io/tier-identity-activated-generation"

	// tierIdentityMaxFailuresNamed bounds how many failing cluster and tier
	// pairs the condition's message names before it counts the rest.
	tierIdentityMaxFailuresNamed = 5

	// tierIdentityMaxMessageChars caps the condition's message (the API
	// server allows 32768; this keeps it readable in kubectl).
	tierIdentityMaxMessageChars = 1024

	// tierIdentityScopeFileEnvVar names the resolved-scope document the
	// broker's probe and kube-proxy's rounds read their in-scope clusters from
	// (#9520, #9521); without it they cover the host cluster only.
	tierIdentityScopeFileEnvVar = "A2A_TIER_IDENTITY_SCOPE_FILE"

	// tierIdentityReadEvery bounds how often a reconcile reads the broker's
	// results: the broker reruns its probe every tierIdentityProbeInterval, so
	// a pass inside this window reuses the last read.
	tierIdentityReadEvery = time.Minute

	// tierIdentityScopeFileMode is the resolved-scope volume's file mode.
	tierIdentityScopeFileMode = int32(0o444)
)

// tierIdentityPrerequisite is a piece tier identity needs that ships in a
// release of its own. Each one's pull request sets InRelease in the same
// change, with a test, so the table is all true exactly when this release can
// run tier identity.
type tierIdentityPrerequisite struct {
	Issue     string
	What      string
	InRelease bool
}

// #9521's entry covers kube-proxy's own readiness report too: its pull
// request adds reading it to reconcileTierIdentity, beside the broker's.
var tierIdentityPrerequisites = []tierIdentityPrerequisite{
	{Issue: "#9520", What: "the broker's per-tier token mint", InRelease: false},
	{Issue: "#9521", What: "kube-proxy's per-tier token mint and its readiness report", InRelease: false},
	{Issue: "#9693", What: "a fresh session pod when a thread's tier changes", InRelease: false},
}

// missingTierIdentityPrerequisites returns the prerequisites this release
// lacks.
func missingTierIdentityPrerequisites() []tierIdentityPrerequisite {
	var missing []tierIdentityPrerequisite
	for _, p := range tierIdentityPrerequisites {
		if !p.InRelease {
			missing = append(missing, p)
		}
	}
	return missing
}

// tierIdentitySetting is spec.security.tierIdentity, "" when unset.
func tierIdentitySetting(agent *agentv1alpha1.PlatformAgent) string {
	if agent == nil || agent.Spec.Security == nil {
		return ""
	}
	return agent.Spec.Security.TierIdentity
}

// tierIdentityActive reports whether the components run with tier identity
// on: Enabled, this release carries every prerequisite, and the switch has
// taken effect (status.tierIdentity.activatedGeneration).
func tierIdentityActive(agent *agentv1alpha1.PlatformAgent) bool {
	return tierIdentitySetting(agent) == tierIdentityEnabled &&
		len(missingTierIdentityPrerequisites()) == 0 &&
		tierIdentityActivatedGeneration(agent) > 0
}

// tierIdentityActivatedGeneration is the generation the switch took effect at:
// status.tierIdentity's, or the annotation's when an older operator dropped
// the status field.
func tierIdentityActivatedGeneration(agent *agentv1alpha1.PlatformAgent) int64 {
	if st := agent.Status.TierIdentity; st != nil && st.ActivatedGeneration > 0 {
		return st.ActivatedGeneration
	}
	if g, err := strconv.ParseInt(agent.Annotations[tierIdentityActivatedAnnotation], 10, 64); err == nil && g > 0 {
		return g
	}
	return 0
}

// tierIdentityEnv is the env the gateway, the broker and kube-proxy carry for
// the switch: A2A_TIER_IDENTITY=true while it is active, nothing otherwise.
func tierIdentityEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if !tierIdentityActive(agent) {
		return nil
	}
	return []corev1.EnvVar{{Name: tierIdentityEnvVar, Value: tierIdentityEnvOn}}
}

// credentialProxyControlMounted reports whether the broker mounts its control
// credential: for standby's handoff, and whenever the tier-identity switch is
// set, so the operator can read the probe's results before the switch is on.
func credentialProxyControlMounted(agent *agentv1alpha1.PlatformAgent) bool {
	return credentialProxyActiveStandby(agent) || tierIdentitySetting(agent) != ""
}

// credentialProxyControlSecretWanted reports whether the operator ensures the
// broker's control Secret: wherever the broker mounts it
// (credentialProxyControlMounted) and the operator can reach the broker. An
// operator that can't (an off-cluster run) strips the mount from the broker
// (disableCredentialProxyStandby), so it creates no Secret either; it can't
// read the tier-identity results then, and TierIdentityReady says the broker
// serves none.
func credentialProxyControlSecretWanted(agent *agentv1alpha1.PlatformAgent, canControl bool) bool {
	return credentialProxyControlMounted(agent) && canControl
}

// tierIdentityScopeEnv, tierIdentityScopeVolumes and tierIdentityScopeMounts
// give the broker's probe and kube-proxy's readiness rounds the resolved
// scope's cluster list while the switch is set and the scope publisher runs.
func tierIdentityScopeEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if tierIdentitySetting(agent) == "" || !scopePublisherRendered(agent) {
		return nil
	}
	return []corev1.EnvVar{{Name: tierIdentityScopeFileEnvVar, Value: resolvedScopeDir + "/" + scopeResolvedDataKey}}
}

func tierIdentityScopeVolumes(agent *agentv1alpha1.PlatformAgent) []corev1.Volume {
	if tierIdentitySetting(agent) == "" || !scopePublisherRendered(agent) {
		return nil
	}
	return []corev1.Volume{{
		Name: resolvedScopeVolumeName,
		VolumeSource: corev1.VolumeSource{
			ConfigMap: &corev1.ConfigMapVolumeSource{
				LocalObjectReference: corev1.LocalObjectReference{Name: scopeResolvedConfigMapName(agent)},
				Items:                []corev1.KeyToPath{{Key: scopeResolvedDataKey, Path: scopeResolvedDataKey}},
				// The publisher writes it after the broker starts.
				Optional:    ptr.To(true),
				DefaultMode: ptr.To(tierIdentityScopeFileMode),
			},
		},
	}}
}

func tierIdentityScopeMounts(agent *agentv1alpha1.PlatformAgent) []corev1.VolumeMount {
	if tierIdentitySetting(agent) == "" || !scopePublisherRendered(agent) {
		return nil
	}
	return []corev1.VolumeMount{{Name: resolvedScopeVolumeName, MountPath: resolvedScopeDir, ReadOnly: true}}
}

// tierIdentityResults is the broker's last tier-identity probe run, grouped by
// cluster.
type tierIdentityResults struct {
	// ProbedAt is when the run finished.
	ProbedAt time.Time
	// ServiceAccountUniqueID is the broker Google service account's numeric
	// unique ID, "" when the broker couldn't read it.
	ServiceAccountUniqueID string
	// Ready is the broker's own verdict on the run.
	Ready bool
	// Note is set when the broker's run probed nothing: it couldn't read its
	// cluster list, or no tier sets permissions.
	Note string
	// Clusters is every in-scope cluster the run reached.
	Clusters []tierIdentityClusterResult
}

type tierIdentityClusterResult struct {
	// Cluster is project/location/name.
	Cluster string
	Tiers   []tierIdentityTierResult
}

type tierIdentityTierResult struct {
	Tier string
	// Mint and Read are "ok", or why the mint of the tier's ServiceAccount
	// token, or the read its rules allow, failed.
	Mint string
	Read string
}

// brokerTierIdentityReport is the broker's JSON at tierIdentityResultsPath
// (#9520, agents/platform/scripts/tier_identity.py): one row per cluster and
// tier.
type brokerTierIdentityReport struct {
	RanAt    float64 `json:"ranAt"`
	Ready    bool    `json:"ready"`
	Note     string  `json:"note,omitempty"`
	UniqueID string  `json:"brokerServiceAccountUniqueId,omitempty"`
	Results  []struct {
		Project  string                    `json:"project"`
		Location string                    `json:"location"`
		Name     string                    `json:"name"`
		Cluster  string                    `json:"cluster"`
		Tier     string                    `json:"tier"`
		Mint     brokerTierIdentityOutcome `json:"mint"`
		Read     brokerTierIdentityOutcome `json:"read"`
	} `json:"results"`
}

type brokerTierIdentityOutcome struct {
	OK     bool   `json:"ok"`
	Reason string `json:"reason,omitempty"`
}

func (o brokerTierIdentityOutcome) String() string {
	if o.OK {
		return "ok"
	}
	if o.Reason == "" {
		return "failed"
	}
	return o.Reason
}

// results groups the report's rows by cluster, in the order the broker gave
// them.
func (rep brokerTierIdentityReport) results() *tierIdentityResults {
	sec, frac := math.Modf(rep.RanAt)
	res := &tierIdentityResults{
		ProbedAt:               time.Unix(int64(sec), int64(frac*1e9)).UTC(),
		ServiceAccountUniqueID: rep.UniqueID,
		Ready:                  rep.Ready,
		Note:                   rep.Note,
	}
	at := map[string]int{}
	for _, row := range rep.Results {
		key := row.Cluster
		if row.Project != "" && row.Location != "" && row.Name != "" {
			key = row.Project + "/" + row.Location + "/" + row.Name
		}
		i, ok := at[key]
		if !ok {
			i = len(res.Clusters)
			at[key] = i
			res.Clusters = append(res.Clusters, tierIdentityClusterResult{Cluster: key})
		}
		res.Clusters[i].Tiers = append(res.Clusters[i].Tiers, tierIdentityTierResult{Tier: row.Tier, Mint: row.Mint.String(), Read: row.Read.String()})
	}
	return res
}

// tierIdentityResultsSource reads the broker's last probe run. unavailable is
// set, and results nil, when no broker serves one; it says why.
type tierIdentityResultsSource interface {
	Read(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (results *tierIdentityResults, unavailable string, err error)
}

// brokerTierIdentityResults reads the results from the broker's pods, by pod
// IP, with the control credential. A pod is asked only if it is Ready, off
// the host network, controlled by a ReplicaSet the broker Deployment controls
// (gatewayOwnsPod's check), and on the Deployment's current pod template.
// That is a filter, not proof of identity: whoever can create pods in the
// agent's namespace can copy those fields. So every pod that answers counts,
// merged by mergeTierIdentityResults: a cluster and tier passes only where
// every answering pod says it does, and a pod that answers alone is the
// broker the operator rendered unless that namespace's pod writers say
// otherwise.
type brokerTierIdentityResults struct{ r *PlatformAgentReconciler }

func (b brokerTierIdentityResults) Read(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*tierIdentityResults, string, error) {
	bearer, ok, err := b.r.readCredentialProxyControlBearer(ctx, agent)
	if err != nil {
		return nil, "", err
	}
	if !ok {
		return nil, "the broker has no control credential yet", nil
	}
	dep := &appsv1.Deployment{}
	switch err := b.r.a2aReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: credentialProxyName(agent)}, dep); {
	case apierrors.IsNotFound(err):
		return nil, "the broker Deployment doesn't exist yet", nil
	case err != nil:
		return nil, "", err
	}
	pods := &corev1.PodList{}
	if err := b.r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels(credentialProxySelector(agent))); err != nil {
		return nil, "", err
	}
	replicaSets := map[string]*appsv1.ReplicaSet{}
	var answers []*tierIdentityResults
	var why []string
	for i := range pods.Items {
		pod := &pods.Items[i]
		if !isPodReady(pod) || pod.Status.PodIP == "" || pod.DeletionTimestamp != nil || !matchesProxyPodTemplate(pod, dep) {
			continue
		}
		owned, err := b.r.gatewayOwnsPod(ctx, dep, pod, replicaSets)
		if err != nil {
			return nil, "", err
		}
		if !owned {
			continue
		}
		res, reason := b.readPod(ctx, pod.Status.PodIP, bearer)
		if res == nil {
			why = append(why, fmt.Sprintf("pod %s %s", pod.Name, reason))
			continue
		}
		answers = append(answers, res)
	}
	if len(answers) > 0 {
		return mergeTierIdentityResults(answers), "", nil
	}
	if len(why) == 0 {
		return nil, "no Ready broker pod on the current template", nil
	}
	return nil, strings.Join(why, "; "), nil
}

// mergeTierIdentityResults combines the reports of every broker pod that
// answered: the oldest run's time, every pod's note, and per cluster and tier
// a pass only where every pod reported one. A pair one pod reported and
// another didn't fails, as not probed by that pod; a pod reporting not ready
// makes the merge not ready.
func mergeTierIdentityResults(answers []*tierIdentityResults) *tierIdentityResults {
	if len(answers) == 1 {
		return answers[0]
	}
	out := &tierIdentityResults{ProbedAt: answers[0].ProbedAt, Ready: true}
	var notes []string
	type cell struct{ mint, read string }
	cells := map[string]map[string]cell{}
	var order []string
	seenTier := map[string][]string{}
	for _, a := range answers {
		if a.ProbedAt.Before(out.ProbedAt) {
			out.ProbedAt = a.ProbedAt
		}
		if out.ServiceAccountUniqueID == "" {
			out.ServiceAccountUniqueID = a.ServiceAccountUniqueID
		}
		if a.Note != "" && !slices.Contains(notes, a.Note) {
			notes = append(notes, a.Note)
		}
		out.Ready = out.Ready && a.Ready
		for _, c := range a.Clusters {
			if cells[c.Cluster] == nil {
				cells[c.Cluster] = map[string]cell{}
				order = append(order, c.Cluster)
			}
			for _, t := range c.Tiers {
				if _, ok := cells[c.Cluster][t.Tier]; !ok {
					seenTier[c.Cluster] = append(seenTier[c.Cluster], t.Tier)
					cells[c.Cluster][t.Tier] = cell{mint: "ok", read: "ok"}
				}
				cur := cells[c.Cluster][t.Tier]
				if t.Mint != "ok" && cur.mint == "ok" {
					cur.mint = t.Mint
				}
				if t.Read != "ok" && cur.read == "ok" {
					cur.read = t.Read
				}
				cells[c.Cluster][t.Tier] = cur
			}
		}
	}
	for _, cl := range order {
		for _, tier := range seenTier[cl] {
			for _, a := range answers {
				if !a.reports(cl, tier) {
					cur := cells[cl][tier]
					if cur.mint == "ok" {
						cur.mint = "not probed by every broker pod"
					}
					cells[cl][tier] = cur
				}
			}
		}
	}
	out.Note = strings.Join(notes, "; ")
	for _, cl := range order {
		c := tierIdentityClusterResult{Cluster: cl}
		for _, tier := range seenTier[cl] {
			v := cells[cl][tier]
			c.Tiers = append(c.Tiers, tierIdentityTierResult{Tier: tier, Mint: v.mint, Read: v.read})
		}
		out.Clusters = append(out.Clusters, c)
	}
	return out
}

func (r *tierIdentityResults) reports(cluster, tier string) bool {
	for _, c := range r.Clusters {
		if c.Cluster != cluster {
			continue
		}
		for _, t := range c.Tiers {
			if t.Tier == tier {
				return true
			}
		}
	}
	return false
}

func (b brokerTierIdentityResults) readPod(ctx context.Context, podIP, bearer string) (*tierIdentityResults, string) {
	url := fmt.Sprintf("%s://%s%s", credentialProxyControlScheme, net.JoinHostPort(podIP, strconv.Itoa(int(credentialProxyMetricsPort))), tierIdentityResultsPath)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, "can't be asked: " + err.Error()
	}
	req.Header.Set("Authorization", credentialProxyControlBearerPrefix+bearer)
	resp, err := b.r.brokerControlHTTPClient().Do(req)
	if err != nil {
		return nil, "didn't answer: " + err.Error()
	}
	defer func() { _ = resp.Body.Close() }()
	body, err := io.ReadAll(io.LimitReader(resp.Body, credentialProxyControlMaxBodyBytes))
	if err != nil {
		return nil, "answered unreadably: " + err.Error()
	}
	switch resp.StatusCode {
	case http.StatusOK:
	case http.StatusNotFound:
		return nil, "doesn't serve " + tierIdentityResultsPath + ": its image predates #9520, or it has no control credential"
	case http.StatusUnauthorized:
		return nil, "refused the control credential"
	default:
		return nil, "answered " + strconv.Itoa(resp.StatusCode)
	}
	var rep brokerTierIdentityReport
	if err := json.Unmarshal(body, &rep); err != nil {
		return nil, "served results that don't parse: " + err.Error()
	}
	if rep.RanAt <= 0 {
		return nil, "has not finished a probe run yet"
	}
	return rep.results(), ""
}

func (r *PlatformAgentReconciler) tierIdentityResultsSource() tierIdentityResultsSource {
	if r.TierIdentityResults != nil {
		return r.TierIdentityResults
	}
	return brokerTierIdentityResults{r: r}
}

type tierIdentityCachedRead struct {
	at          time.Time
	generation  int64
	results     *tierIdentityResults
	unavailable string
}

// tierIdentityCache keeps each agent's last read of the broker's results.
type tierIdentityCache struct {
	mu    sync.Mutex
	reads map[types.UID]tierIdentityCachedRead
}

// readTierIdentityResults reads the broker's results, reusing a read of the
// same generation made within tierIdentityReadEvery.
func (r *PlatformAgentReconciler) readTierIdentityResults(ctx context.Context, agent *agentv1alpha1.PlatformAgent, now time.Time) (*tierIdentityResults, string, error) {
	c := &r.tierIdentityReads
	c.mu.Lock()
	last, ok := c.reads[agent.UID]
	c.mu.Unlock()
	if ok && last.generation == agent.Generation && now.Sub(last.at) < tierIdentityReadEvery {
		return last.results, last.unavailable, nil
	}
	results, unavailable, err := r.tierIdentityResultsSource().Read(ctx, agent)
	if err != nil {
		return nil, "", err
	}
	c.mu.Lock()
	if c.reads == nil {
		c.reads = map[types.UID]tierIdentityCachedRead{}
	}
	c.reads[agent.UID] = tierIdentityCachedRead{at: now, generation: agent.Generation, results: results, unavailable: unavailable}
	c.mu.Unlock()
	return results, unavailable, nil
}

// tierIdentityVerdict is TierIdentityReady's status, reason and message.
type tierIdentityVerdict struct {
	Status  metav1.ConditionStatus
	Reason  string
	Message string
}

// evaluateTierIdentity decides TierIdentityReady from the release's
// prerequisites, the Tiers, and the broker's last probe run. recorded says
// whether an activation is on record (Enabled, and activatedGeneration or the
// annotation set): in a release with every prerequisite the switch is then
// on, and a failing verdict says it stays on; in one without, the switch is
// off and the verdict says commands are back on the shared identity.
func evaluateTierIdentity(setting string, recorded bool, tiers []agentv1alpha1.Tier, results *tierIdentityResults, unavailable string, now time.Time) tierIdentityVerdict {
	notReady := func(reason, msg string) tierIdentityVerdict {
		if recorded {
			msg += "; tier identity stays on: commands on the clusters and tiers named are refused until they pass"
		}
		return tierIdentityVerdict{Status: metav1.ConditionFalse, Reason: reason, Message: msg}
	}
	if missing := missingTierIdentityPrerequisites(); len(missing) > 0 {
		parts := make([]string, len(missing))
		for i, p := range missing {
			parts[i] = fmt.Sprintf("%s (%s)", p.What, p.Issue)
		}
		if recorded {
			return tierIdentityVerdict{Status: metav1.ConditionFalse, Reason: reasonTierIdentityPrerequisitesMissing,
				Message: "tier identity was on, and this release can't run it: it needs " + strings.Join(parts, ", ") + "; commands use the shared identity until a release that carries them runs"}
		}
		return tierIdentityVerdict{Status: metav1.ConditionFalse, Reason: reasonTierIdentityPrerequisitesMissing,
			Message: "tier identity can't take effect in this release: it needs " + strings.Join(parts, ", ") + "; the per-tier mint stays off, and the built-in tiers' read rules already apply"}
	}
	var bare []string
	for i := range tiers {
		t := &tiers[i]
		if t.DeletionTimestamp != nil {
			continue
		}
		if t.Spec.Permissions == nil {
			bare = append(bare, t.Name)
		}
	}
	sort.Strings(bare)
	if len(bare) > 0 {
		return notReady(reasonTierIdentityTiersWithoutPermissions,
			fmt.Sprintf("tiers %s have no spec.permissions; with tier identity on they are refused", strings.Join(bare, ", ")))
	}
	if results == nil {
		return notReady(reasonTierIdentityProbeUnavailable, unavailable)
	}
	if results.ProbedAt.After(now.Add(tierIdentityClockSkew)) {
		return notReady(reasonTierIdentityProbeStale,
			fmt.Sprintf("the broker reports a tier-identity run at %s, which is in the future", results.ProbedAt.UTC().Format(time.RFC3339)))
	}
	if age := now.Sub(results.ProbedAt); age > 2*tierIdentityProbeInterval {
		return notReady(reasonTierIdentityProbeStale,
			fmt.Sprintf("the broker's last tier-identity run was at %s, %s ago", results.ProbedAt.UTC().Format(time.RFC3339), age.Round(time.Minute)))
	}
	if len(results.Clusters) == 0 {
		if results.Note != "" {
			return notReady(reasonTierIdentityNoClusters, "the broker's last tier-identity run probed nothing: "+results.Note)
		}
		return notReady(reasonTierIdentityNoClusters, "the broker's last tier-identity run reached no in-scope cluster")
	}
	// Every Tier with permissions has to have been probed on every cluster:
	// a Tier made after the broker's last run hasn't been.
	var want []string
	for i := range tiers {
		if tiers[i].DeletionTimestamp == nil && tiers[i].Spec.Permissions != nil {
			want = append(want, tiers[i].Name)
		}
	}
	sort.Strings(want)
	var failing []string
	failedClusters, tierNames := 0, map[string]bool{}
	for _, c := range results.Clusters {
		bad := false
		probed := map[string]bool{}
		for _, t := range c.Tiers {
			probed[t.Tier] = true
		}
		for _, w := range want {
			if !probed[w] {
				failing = append(failing, fmt.Sprintf("%s tier %s: not probed yet", c.Cluster, w))
				bad = true
			}
		}
		for _, t := range c.Tiers {
			tierNames[t.Tier] = true
			switch {
			case t.Mint != "ok":
				failing = append(failing, fmt.Sprintf("%s tier %s: mint: %s", c.Cluster, t.Tier, t.Mint))
				bad = true
			case t.Read != "ok":
				failing = append(failing, fmt.Sprintf("%s tier %s: read: %s", c.Cluster, t.Tier, t.Read))
				bad = true
			}
		}
		if len(c.Tiers) == 0 {
			failing = append(failing, c.Cluster+": no tier probed")
			bad = true
		}
		if bad {
			failedClusters++
		}
	}
	if len(failing) > 0 {
		named := failing
		more := ""
		if len(named) > tierIdentityMaxFailuresNamed {
			named = named[:tierIdentityMaxFailuresNamed]
			more = fmt.Sprintf("; %d more", len(failing)-tierIdentityMaxFailuresNamed)
		}
		return notReady(reasonTierIdentityClustersNotReady,
			fmt.Sprintf("%d of %d clusters not ready: %s%s", failedClusters, len(results.Clusters), strings.Join(named, "; "), more))
	}
	if !results.Ready || results.Note != "" {
		msg := "the broker reports its last tier-identity run not ready"
		if results.Note != "" {
			msg += ": " + results.Note
		}
		return notReady(reasonTierIdentityClustersNotReady, msg)
	}
	summary := fmt.Sprintf("every tier minted and read on %d clusters (%d tiers)", len(results.Clusters), len(tierNames))
	if setting != tierIdentityEnabled {
		return tierIdentityVerdict{Status: metav1.ConditionTrue, Reason: reasonTierIdentityReadyNotEnabled,
			Message: summary + "; set spec.security.tierIdentity: Enabled to turn it on"}
	}
	return tierIdentityVerdict{Status: metav1.ConditionTrue, Reason: reasonTierIdentityReady, Message: summary}
}

// reconcileTierIdentity observes the switch and writes TierIdentityReady and
// status.tierIdentity onto agent, persisting them only when they changed.
// It runs before the render copy is taken, so the gateway, broker and
// kube-proxy builders read the activation it records.
//
// It never fails the reconcile: a read it can't make is reported in the
// condition; a status write it can't make leaves agent as it was (so a new
// activation isn't rendered unrecorded) and is retried on the next pass.
func (r *PlatformAgentReconciler) reconcileTierIdentity(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	log := logf.FromContext(ctx)
	before := agent.Status.DeepCopy()
	setting := tierIdentitySetting(agent)
	wasActivated := tierIdentityActivatedGeneration(agent)
	activated := int64(0)
	if setting == "" {
		apimeta.RemoveStatusCondition(&agent.Status.Conditions, tierIdentityReadyConditionType)
		agent.Status.TierIdentity = nil
	} else {
		now := time.Now()
		tiers := &agentv1alpha1.TierList{}
		var results *tierIdentityResults
		unavailable := ""
		if err := r.a2aReader().List(ctx, tiers, client.InNamespace(agent.Namespace)); err != nil && !apimeta.IsNoMatchError(err) {
			unavailable = "the operator can't list Tiers: " + err.Error()
		} else if len(missingTierIdentityPrerequisites()) == 0 {
			res, why, err := r.readTierIdentityResults(ctx, agent, now)
			switch {
			case err != nil:
				unavailable = "the operator can't read the broker: " + err.Error()
			case res == nil:
				unavailable = "the broker serves no tier-identity results: " + why
			default:
				results = res
			}
		}
		st := agent.Status.TierIdentity
		if st == nil {
			st = &agentv1alpha1.TierIdentityStatus{}
		}
		st.ActivatedGeneration = 0
		if setting == tierIdentityEnabled {
			st.ActivatedGeneration = wasActivated
		}
		recorded := setting == tierIdentityEnabled && wasActivated > 0
		v := evaluateTierIdentity(setting, recorded, tiers.Items, results, unavailable, now)
		if setting == tierIdentityEnabled && st.ActivatedGeneration == 0 && v.Status == metav1.ConditionTrue {
			st.ActivatedGeneration = agent.Generation
		}
		activated = st.ActivatedGeneration
		if results != nil {
			st.BrokerServiceAccountUniqueID = results.ServiceAccountUniqueID
			// Whole seconds, as the API server stores the time, so a pass
			// that changes nothing compares equal and writes nothing.
			probed := metav1.NewTime(results.ProbedAt.Truncate(time.Second))
			st.LastProbeTime = &probed
		}
		if st.ActivatedGeneration > 0 && len(missingTierIdentityPrerequisites()) == 0 {
			v.Message = fmt.Sprintf("active since generation %d; %s", st.ActivatedGeneration, v.Message)
		}
		agent.Status.TierIdentity = st
		apimeta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
			Type:               tierIdentityReadyConditionType,
			Status:             v.Status,
			Reason:             v.Reason,
			Message:            truncateForCondition(v.Message, tierIdentityMaxMessageChars),
			ObservedGeneration: agent.Generation,
		})
	}
	// The status first: it is the record the builders read, and a write that
	// fails leaves agent as it was, so no new activation is rendered this pass.
	if !tierIdentityStatusEqual(before, &agent.Status) {
		if err := r.Status().Update(ctx, agent); err != nil {
			log.Error(err, "tier identity: can't write TierIdentityReady; leaving the status as it was")
			agent.Status = *before
			return nil
		}
	}
	// Then the annotation, the copy an older operator's status write leaves
	// alone. A patch that fails keeps the status written above, and is retried
	// on the next pass.
	if err := r.syncTierIdentityAnnotation(ctx, agent, activated); err != nil {
		log.Error(err, "tier identity: can't record the activation on the PlatformAgent's annotation")
	}
	return nil
}

// syncTierIdentityAnnotation sets tierIdentityActivatedAnnotation to
// activated, or removes it at zero, with a merge patch of the annotation
// alone.
func (r *PlatformAgentReconciler) syncTierIdentityAnnotation(ctx context.Context, agent *agentv1alpha1.PlatformAgent, activated int64) error {
	want := ""
	if activated > 0 {
		want = strconv.FormatInt(activated, 10)
	}
	if agent.Annotations[tierIdentityActivatedAnnotation] == want {
		return nil
	}
	var value any
	if want != "" {
		value = want
	}
	patch, err := json.Marshal(map[string]any{"metadata": map[string]any{"annotations": map[string]any{tierIdentityActivatedAnnotation: value}}})
	if err != nil {
		return err
	}
	if err := r.Patch(ctx, agent, client.RawPatch(types.MergePatchType, patch)); err != nil {
		return err
	}
	return nil
}

// tierIdentityStatusEqual compares the parts of two statuses the switch
// writes: its condition (time aside) and status.tierIdentity.
func tierIdentityStatusEqual(a, b *agentv1alpha1.AgentStatus) bool {
	ca := apimeta.FindStatusCondition(a.Conditions, tierIdentityReadyConditionType)
	cb := apimeta.FindStatusCondition(b.Conditions, tierIdentityReadyConditionType)
	if (ca == nil) != (cb == nil) {
		return false
	}
	if ca != nil && (ca.Status != cb.Status || ca.Reason != cb.Reason || ca.Message != cb.Message || ca.ObservedGeneration != cb.ObservedGeneration) {
		return false
	}
	ta, tb := a.TierIdentity, b.TierIdentity
	if (ta == nil) != (tb == nil) {
		return false
	}
	if ta == nil {
		return true
	}
	return ta.ActivatedGeneration == tb.ActivatedGeneration &&
		ta.BrokerServiceAccountUniqueID == tb.BrokerServiceAccountUniqueID &&
		ta.LastProbeTime.Equal(tb.LastProbeTime)
}
