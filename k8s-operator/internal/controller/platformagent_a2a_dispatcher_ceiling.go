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
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"sync"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Two budgets bound the profiles the dispatcher serves: its identity-map
// entry's and its dispatch config's. With bucketed grants (#5381, on unless
// A2A_DISPATCHER_BUCKETED_GRANTS is "false"), the entry narrows on
// "dispatcher" and is a fixed size whatever the profile count (apart from
// the draining and held profiles' names, a few bytes each), so only the
// dispatch config, which grows by about 207 B a profile (#5479), cuts. With
// bucketed grants off, the entry names every profile durable it reads, so it
// grows with the profile count, and one entry can't be split across shards:
// past a shard's budget its ConfigMap is one the API server refuses. Either
// way the operator binds profiles oldest first only while both fit
// (refuseOverDispatcherCeiling), refuses the newer ones, and reports where
// they stand. Past either budget anyway, which only the draining profiles
// can do (their config entries, and with bucketed grants off their grants
// too), it runs no dispatcher rather than write a map or a config it can't
// apply.
const (
	dispatcherCeilingCondition = "DispatcherCeiling"

	dispatcherCeilingReasonWithin  = "WithinBudget"
	dispatcherCeilingReasonNear    = "NearBudget"
	dispatcherCeilingReasonRefused = "ProfilesRefused"
	dispatcherCeilingReasonOver    = "OverBudget"

	// dispatcherCeilingIssue is the change that lifted the identity ceiling
	// (bucketed grants). With them off, the identity limit's messages and
	// refusals name it.
	dispatcherCeilingIssue = "gke-labs/kube-agents#5381"
	// dispatchConfigCeilingIssue is the change that lifts the dispatch
	// config's.
	dispatchConfigCeilingIssue = "gke-labs/kube-agents#5479"
)

// a2aDispatcherCeilingBytes is the most the dispatcher's entry may add to a
// shard: the shard budget less the envelope every shard carries.
const a2aDispatcherCeilingBytes = a2aAuthMapShardByteBudget - a2aAuthMapShardEnvelopeBytes

// dispatcherCeilingWarnPercent is how full either budget gets before the
// condition warns.
const dispatcherCeilingWarnPercent = 80

// a2aDispatcherWarnBytes is that share of the identity's ceiling.
const a2aDispatcherWarnBytes = a2aDispatcherCeilingBytes * dispatcherCeilingWarnPercent / 100

// a2aDispatcherDrainingReserve is what the profile cut leaves, in each of the
// two budgets, for profiles that have left and still drain. In the identity
// entry, with bucketed grants off, each takes two subjects and a stop
// subscription, about 250 bytes, so room for some 130 at once; with them on,
// only its name. The dispatch config holds back the same reserve for the
// draining profiles' entries (a2aDispatchConfigProfileBudget). Past it either
// can still overflow: the map's own check catches the entry, and
// a2aDispatcherCeiling's measure of the config catches the config.
const a2aDispatcherDrainingReserve = 32 * 1024

// a2aDispatcherProfileBudget is what the live profiles' share may come to.
const a2aDispatcherProfileBudget = a2aDispatcherCeilingBytes - a2aDispatcherDrainingReserve

// a2aDispatchConfigLimitBytes is the most a ConfigMap's data may hold; the
// dispatch config is one key in one ConfigMap (gke-labs/kube-agents#5479).
const a2aDispatchConfigLimitBytes = 1 << 20

// a2aDispatchConfigEnvelopeBytes is left over for the ConfigMap's key and
// the slack between a profile's measured share and its place in the array.
const a2aDispatchConfigEnvelopeBytes = 4 * 1024

// a2aDispatchConfigProfileBudget is what the live profiles' entries may come
// to: the limit, less the envelope and the same reserve for the draining
// profiles' entries, which are smaller than their identity grants.
const a2aDispatchConfigProfileBudget = a2aDispatchConfigLimitBytes - a2aDispatchConfigEnvelopeBytes - a2aDispatcherDrainingReserve

// The two limits a profile can be cut at.
const (
	dispatcherCeilingLimitIdentity = "identity"
	dispatcherCeilingLimitConfig   = "config"
)

// dispatcherCeilingRemoved is the verdict that takes the condition away: the
// dispatcher switched off, or the A2A stack gone.
var dispatcherCeilingRemoved = &metav1.Condition{}

// a2aDispatcherMapEntry is the dispatcher's identity-map entry for these
// profiles, as renderA2AAuthMapDraining writes it.
func a2aDispatcherMapEntry(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, draining []a2aDispatchProfile) (entry a2aAuthMapIdentity, profileCount int) {
	names, durables := dispatcherGrantNames(agent, profiles, draining)
	id := dispatcherIdentity(agent, agent.Namespace, names, durables)
	return a2aAuthMapIdentity{
		ServiceAccount: id.serviceAccount,
		User:           id.user,
		Account:        id.account,
		Grants:         a2aAuthMapGrants{Publish: id.publish, Subscribe: id.subscribe},
	}, len(names)
}

// a2aDispatcherProfileShares is the dispatcher entry's size with no profiles,
// and the bytes each of these profiles adds to it: its durables' grants and its
// supervisor and stop subjects, as dispatcherIdentity writes them for it. The
// entry's arrays never empty, so a profile's lines add exactly, and the entry
// for any set of them is base plus their shares.
func a2aDispatcherProfileShares(agent *agentv1alpha1.PlatformAgent, profiles []*agentv1alpha1.AgentProfile) (base int, shares []int, err error) {
	if base, err = dispatcherIdentityBytes(agent, nil, nil); err != nil {
		return 0, nil, err
	}
	for _, p := range profiles {
		n, err := dispatcherIdentityShare(agent, base, p)
		if err != nil {
			return 0, nil, err
		}
		shares = append(shares, n)
	}
	return base, shares, nil
}

func dispatcherIdentityBytes(agent *agentv1alpha1.PlatformAgent, names, durables []string) (int, error) {
	id := dispatcherIdentity(agent, agent.Namespace, names, durables)
	return a2aAuthMapEntryBytes(a2aAuthMapIdentity{
		ServiceAccount: id.serviceAccount, User: id.user, Account: id.account,
		Grants: a2aAuthMapGrants{Publish: id.publish, Subscribe: id.subscribe},
	})
}

// dispatcherIdentityShare is the bytes p adds to the dispatcher's identity
// entry over base, its size with no profiles.
func dispatcherIdentityShare(agent *agentv1alpha1.PlatformAgent, base int, p *agentv1alpha1.AgentProfile) (int, error) {
	var durables []string
	for _, tier := range p.AllowedTierList() {
		for _, kind := range a2aSubmitKinds {
			durables = append(durables, profileDurableName(p.Name, tier, kind))
		}
	}
	n, err := dispatcherIdentityBytes(agent, []string{p.Name}, durables)
	return n - base, err
}

// a2aDispatchConfigShares is the dispatch config's size with no profiles,
// and the bytes each of these profiles' entries adds to it, as
// buildA2ADispatchConfigMapWith writes it (compact JSON): no durables and a
// Job template referenced by its hash alone, which the dispatcher resolves
// (#5479). Under Job mode every profile carries that reference (its
// templates are per tier, #5646), whose hash is fixed-width, so which rendering the cluster
// takes doesn't change its size. Each share is measured alone and charged
// one more byte for the comma it takes in the array: exact for every entry
// after the first, one over for the first, never under.
func a2aDispatchConfigShares(agent *agentv1alpha1.PlatformAgent, profiles []*agentv1alpha1.AgentProfile) (base int, shares []int, err error) {
	m := newDispatchConfigMeasure(agent, profiles)
	if base, err = m.bytes(nil); err != nil {
		return 0, nil, err
	}
	for _, p := range profiles {
		n, err := m.share(base, p)
		if err != nil {
			return 0, nil, err
		}
		shares = append(shares, n)
	}
	return base, shares, nil
}

// dispatchConfigMeasure measures dispatch configs for one agent: the header
// every config carries, and whether its profiles carry Job templates.
type dispatchConfigMeasure struct {
	agent   *agentv1alpha1.PlatformAgent
	header  a2aDispatchConfig
	jobMode bool
}

func newDispatchConfigMeasure(agent *agentv1alpha1.PlatformAgent, profiles []*agentv1alpha1.AgentProfile) dispatchConfigMeasure {
	m := dispatchConfigMeasure{agent: agent, header: dispatchConfigHeader(agent), jobMode: dispatcherJobPolicyRendered()}
	// The Version is a fixed-width hex digest (desiredDispatchConfigWith).
	m.header.Version = strings.Repeat("0", 2*dispatchConfigVersionBytes)
	if m.jobMode {
		m.header.JobLabels = dispatchJobLabels(agent)
	}
	// The script share (#9351), resolved as the written config resolves it.
	// The config is written for these profiles or fewer, so a share
	// defaulted from a profile's spec.scripts is never counted short.
	m.header.ScriptReserve = resolveProfileScriptReserve(agent, derefProfiles(profiles))
	return m
}

// derefProfiles is profiles by value, as resolveProfileScriptReserve takes
// them.
func derefProfiles(profiles []*agentv1alpha1.AgentProfile) []agentv1alpha1.AgentProfile {
	out := make([]agentv1alpha1.AgentProfile, 0, len(profiles))
	for _, p := range profiles {
		out = append(out, *p)
	}
	return out
}

// bytes is the config's size with these entries.
func (m dispatchConfigMeasure) bytes(entries []a2aDispatchProfile) (int, error) {
	cfg := m.header
	cfg.Profiles = entries
	if cfg.Profiles == nil {
		cfg.Profiles = []a2aDispatchProfile{}
	}
	body, err := json.Marshal(cfg)
	return len(body), err
}

// share is the bytes p's entry adds over base, with its comma. Under Job
// mode every profile takes a Job template reference (dispatchJobTemplates
// renders one per live tier, #5646), one hash however many tiers. Only the
// reference's hash is written, so a placeholder of the same width measures
// it without rendering the templates.
func (m dispatchConfigMeasure) share(base int, p *agentv1alpha1.AgentProfile) (int, error) {
	entry := dispatchProfileEntry(m.agent, p, nil)
	if m.jobMode {
		entry.JobTemplateRef = &a2aDispatchJobTemplateRef{Hash: strings.Repeat("0", dispatchJobTemplateHashLength), PerTier: true}
	}
	n, err := m.bytes([]a2aDispatchProfile{entry})
	return n - base + 1, err
}

func jsonLen(v any) int {
	b, _ := json.Marshal(v)
	return len(b)
}

// dispatcherCut is where the cut falls: how many of the bound profiles fit,
// which limit stopped it ("" when all fit), and the dispatch config's size for
// the ones that fit.
type dispatcherCut struct {
	fit         int
	limit       string
	configBytes int
}

// dispatcherCutCache holds recent cuts by their inputs' fingerprint. Every
// identity resolution makes the cut, and callers resolve many times a
// reconcile, so without it each would marshal every profile's entry and
// grants again.
var dispatcherCutCache = struct {
	sync.Mutex
	cuts map[string]dispatcherCut
}{cuts: map[string]dispatcherCut{}}

// dispatcherCutCacheSize bounds the cache; past it, it starts over.
const dispatcherCutCacheSize = 64

// dispatcherCutKey fingerprints what decides a cut: the agent's spec, place
// and live submit retention (which sizes the config's header), each bound
// profile's name, creation time and spec, in order, and the operator's
// environment, which picks the images and Job mode.
func dispatcherCutKey(agent *agentv1alpha1.PlatformAgent, bound []*agentv1alpha1.AgentProfile) string {
	h := sha256.New()
	enc := json.NewEncoder(h)
	_ = enc.Encode([]any{agent.Namespace, agent.Name, agent.Spec, agent.Status.ProfileSubmitMaxAgeSeconds, os.Environ()})
	for _, p := range bound {
		_ = enc.Encode([]any{p.Name, p.CreationTimestamp, p.Spec})
	}
	return hex.EncodeToString(h.Sum(nil))
}

// dispatcherCeilingCut is how many of bound, oldest first, fit under both the
// dispatcher's identity budget and the dispatch config's. Once one doesn't
// fit, every newer one is cut too, even a smaller one that would: a later
// profile never jumps an earlier. Shares are measured as the walk goes, so
// nothing past the cut is measured.
func dispatcherCeilingCut(agent *agentv1alpha1.PlatformAgent, bound []*agentv1alpha1.AgentProfile) (dispatcherCut, error) {
	key := dispatcherCutKey(agent, bound)
	dispatcherCutCache.Lock()
	cut, ok := dispatcherCutCache.cuts[key]
	dispatcherCutCache.Unlock()
	if ok {
		return cut, nil
	}
	idUsed, err := dispatcherIdentityBytes(agent, nil, nil)
	if err != nil {
		return dispatcherCut{}, err
	}
	idBase := idUsed
	m := newDispatchConfigMeasure(agent, bound)
	cfgUsed, err := m.bytes(nil)
	if err != nil {
		return dispatcherCut{}, err
	}
	cfgBase := cfgUsed
	cut = dispatcherCut{fit: len(bound)}
	for i, p := range bound {
		// With bucketed grants the entry is its fixed size, whatever the
		// profile count (dispatcherMapEntry, #5381), so only the config's
		// budget cuts, and the identity share isn't measured.
		idShare := 0
		if !a2aDispatcherBucketedGrants() {
			if idShare, err = dispatcherIdentityShare(agent, idBase, p); err != nil {
				return dispatcherCut{}, err
			}
		}
		if idUsed+idShare > a2aDispatcherProfileBudget {
			cut.fit, cut.limit = i, dispatcherCeilingLimitIdentity
			break
		}
		cfgShare, err := m.share(cfgBase, p)
		if err != nil {
			return dispatcherCut{}, err
		}
		if cfgUsed+cfgShare > a2aDispatchConfigProfileBudget {
			cut.fit, cut.limit = i, dispatcherCeilingLimitConfig
			break
		}
		idUsed += idShare
		cfgUsed += cfgShare
	}
	cut.configBytes = cfgUsed
	dispatcherCutCache.Lock()
	if len(dispatcherCutCache.cuts) >= dispatcherCutCacheSize {
		dispatcherCutCache.cuts = map[string]dispatcherCut{}
	}
	dispatcherCutCache.cuts[key] = cut
	dispatcherCutCache.Unlock()
	return cut, nil
}

// dispatcherCeilingLimitPhrase says, in a message, what a cut at limit ran into.
func dispatcherCeilingLimitPhrase(limit string) string {
	if limit == dispatcherCeilingLimitConfig {
		return "before its dispatch config outgrows one ConfigMap"
	}
	return "before its bus identity outgrows one identity-map shard"
}

// refuseOverDispatcherCeiling refuses, in out, every bound profile past the
// point where the dispatcher's entry or its dispatch config would outgrow its
// budget.
// sorted is oldest first (name breaks ties), so the profiles already bound
// keep dispatch and the newest are the ones refused, and the same profiles
// always give the same cut. Once one doesn't fit, every newer one is refused
// too, even a smaller one that would: a later profile never jumps an earlier.
func refuseOverDispatcherCeiling(agent *agentv1alpha1.PlatformAgent, sorted []agentv1alpha1.AgentProfile, out map[string]agentProfileResolution) {
	var bound []*agentv1alpha1.AgentProfile
	for i := range sorted {
		if out[sorted[i].Name].refused == nil {
			bound = append(bound, &sorted[i])
		}
	}
	cut, err := dispatcherCeilingCut(agent, bound)
	if err != nil {
		return // the map's and the apply's own checks refuse what can't be measured
	}
	fit, limit := cut.fit, cut.limit
	for _, p := range bound[fit:] {
		out[p.Name] = agentProfileResolution{
			refused: fmt.Errorf("the profile dispatcher serves the %d oldest profiles %s, "+
				"and this one is newer, so it isn't bound; remove an older profile, or see %s for lifting the ceiling", fit, dispatcherCeilingLimitPhrase(limit), dispatcherCeilingIssueFor(limit)),
			reason: reasonAgentProfileDispatcherCeiling,
		}
	}
}

// dispatcherCeilingIssueFor is the change that lifts the limit a cut ran into.
func dispatcherCeilingIssueFor(limit string) string {
	if limit == dispatcherCeilingLimitConfig {
		return dispatchConfigCeilingIssue
	}
	return dispatcherCeilingIssue
}

// a2aDispatcherCeilingRefused is the profiles refuseOverDispatcherCeiling
// refuses, oldest first.
func a2aDispatcherCeilingRefused(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) []string {
	resolved := resolveAgentProfileIdentities(agent, profiles)
	var out []string
	for _, p := range sortedOldestFirst(profiles) {
		if resolved[p.Name].reason == reasonAgentProfileDispatcherCeiling {
			out = append(out, p.Name)
		}
	}
	return out
}

// dispatcherCeilingStanding is where the bound profiles stand against the
// cut: how many fit, which limit stopped the cut, and the dispatch config's
// size for the ones that fit.
func dispatcherCeilingStanding(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) (fit int, limit string, configBytes int, err error) {
	resolved := resolveAgentProfileIdentities(agent, profiles)
	sorted := sortedOldestFirst(profiles)
	var bound []*agentv1alpha1.AgentProfile
	for i := range sorted {
		if r := resolved[sorted[i].Name]; r.refused == nil || r.reason == reasonAgentProfileDispatcherCeiling {
			bound = append(bound, &sorted[i])
		}
	}
	cut, err := dispatcherCeilingCut(agent, bound)
	if err != nil {
		return 0, "", 0, err
	}
	return cut.fit, cut.limit, cut.configBytes, nil
}

// a2aDispatcherCeiling measures the dispatcher's entry as a shard carries it
// and its dispatch config, and returns the condition that says where they
// stand, and whether either is past its budget, in which case the dispatcher
// isn't run. Only meaningful
// while the dispatcher is switched on.
func a2aDispatcherCeiling(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, draining []a2aDispatchProfile) (condition metav1.Condition, over bool, err error) {
	// The entry the map carries: with bucketed grants, its fixed size, and
	// the profile count taken without building the unbucketed grant list
	// that bucketing exists to avoid.
	var entry a2aAuthMapIdentity
	var n int
	if a2aDispatcherBucketedGrants() {
		// Held names are left out of the measure: a profile is held only
		// until the bus loads its config, a few bytes each.
		entry, n = dispatcherMapEntry(agent, profiles, draining, nil), len(profiles)+len(draining)
	} else {
		entry, n = a2aDispatcherMapEntry(agent, profiles, draining)
	}
	size, err := a2aAuthMapEntryBytes(entry)
	if err != nil {
		return metav1.Condition{}, false, fmt.Errorf("measuring the dispatcher's identity entry: %w", err)
	}
	condition = metav1.Condition{Type: dispatcherCeilingCondition, ObservedGeneration: agent.Generation}
	pct := size * 100 / a2aDispatcherCeilingBytes
	refused := a2aDispatcherCeilingRefused(agent, profiles)
	fit, limit, configBytes, err := dispatcherCeilingStanding(agent, profiles)
	if err != nil {
		return metav1.Condition{}, false, fmt.Errorf("measuring the dispatch config: %w", err)
	}
	configPct := configBytes * 100 / a2aDispatchConfigLimitBytes
	// The draining profiles' entries go into the config as well as their
	// grants into the identity, and the cut leaves them only a reserve.
	withDraining := configBytes
	for _, d := range draining {
		withDraining += jsonLen(d) + 1
	}
	switch {
	case size > a2aDispatcherCeilingBytes:
		over = true
		condition.Status = metav1.ConditionFalse
		condition.Reason = dispatcherCeilingReasonOver
		condition.Message = fmt.Sprintf("the profile dispatcher's identity entry for %d profiles, %d of them draining, is %d bytes, over the %d bytes one identity-map shard can carry, "+
			"so the operator runs no dispatcher, and profile tasks aren't dispatched, until those drains run out. Lifting the ceiling is %s",
			n, len(draining), size, a2aDispatcherCeilingBytes, dispatcherCeilingIssue)
	case withDraining > a2aDispatchConfigLimitBytes-a2aDispatchConfigEnvelopeBytes:
		over = true
		condition.Status = metav1.ConditionFalse
		condition.Reason = dispatcherCeilingReasonOver
		condition.Message = fmt.Sprintf("the profile dispatcher's config for %d profiles and %d draining ones is %d bytes, over the %d bytes one ConfigMap can hold less its envelope, "+
			"so the operator runs no dispatcher, and profile tasks aren't dispatched, until those drains run out. Lifting the ceiling is %s",
			fit, len(draining), withDraining, a2aDispatchConfigLimitBytes-a2aDispatchConfigEnvelopeBytes, dispatchConfigCeilingIssue)
	case len(refused) > 0:
		condition.Status = metav1.ConditionFalse
		condition.Reason = dispatcherCeilingReasonRefused
		condition.Message = fmt.Sprintf("the profile dispatcher serves %d profiles %s; "+
			"the %d newer ones aren't bound (the newest refused: %s), and the dispatcher serves the rest. Lifting the ceiling is %s",
			fit, dispatcherCeilingLimitPhrase(limit), len(refused), refused[len(refused)-1], dispatcherCeilingIssueFor(limit))
	case configPct >= dispatcherCeilingWarnPercent && configPct >= pct:
		condition.Status = metav1.ConditionTrue
		condition.Reason = dispatcherCeilingReasonNear
		condition.Message = fmt.Sprintf("the profile dispatcher's config for %d profiles is %d bytes, %d%% of the %d bytes one ConfigMap can hold; "+
			"past it the operator binds no newer profiles. Lifting the ceiling is %s",
			fit, configBytes, configPct, a2aDispatchConfigLimitBytes, dispatchConfigCeilingIssue)
	case size >= a2aDispatcherWarnBytes:
		condition.Status = metav1.ConditionTrue
		condition.Reason = dispatcherCeilingReasonNear
		condition.Message = fmt.Sprintf("the profile dispatcher's identity entry for %d profiles is %d bytes, %d%% of the %d bytes one identity-map shard can carry; "+
			"past it the operator binds no newer profiles (about 650 profiles at two tiers). Lifting the ceiling is %s", n, size, pct, a2aDispatcherCeilingBytes, dispatcherCeilingIssue)
	default:
		condition.Status = metav1.ConditionTrue
		condition.Reason = dispatcherCeilingReasonWithin
		condition.Message = fmt.Sprintf("the profile dispatcher's identity entry for %d profiles is %d bytes, %d%% of the %d bytes one identity-map shard can carry; its config is %d bytes, %d%% of one ConfigMap",
			n, size, pct, a2aDispatcherCeilingBytes, configBytes, configPct)
	}
	return condition, over, nil
}

// syncDispatcherCeiling writes the DispatcherCeiling condition on the
// way out of Reconcile, as syncDispatcherJobMode does and for its reasons:
// nil leaves it as it was, dispatcherCeilingRemoved takes it away, anything
// else is its new value. A move into NearBudget, ProfilesRefused or
// OverBudget is also a Warning event, once per transition, once stored.
func (r *PlatformAgentReconciler) syncDispatcherCeiling(ctx context.Context, agent *agentv1alpha1.PlatformAgent, verdict *metav1.Condition) error {
	switch verdict {
	case nil:
		return nil
	case dispatcherCeilingRemoved:
		before := agent.Status.DeepCopy()
		if meta.RemoveStatusCondition(&agent.Status.Conditions, dispatcherCeilingCondition) {
			if err := r.Status().Update(ctx, agent); err != nil {
				agent.Status = *before
				return err
			}
		}
		return nil
	}
	condition := *verdict
	condition.LastTransitionTime = metav1.Now()
	// The reason read before the write: SetStatusCondition updates the
	// existing element in place, so a pointer to it would read the new one.
	priorReason := ""
	if prior := meta.FindStatusCondition(agent.Status.Conditions, dispatcherCeilingCondition); prior != nil {
		priorReason = prior.Reason
	}
	before := agent.Status.DeepCopy()
	if !meta.SetStatusCondition(&agent.Status.Conditions, condition) {
		return nil
	}
	// The event only once the condition is stored, as in syncSessionHarness:
	// a write that conflicts leaves the condition unstored, so the next pass
	// would read the old priorReason and warn again. Restoring agent.Status
	// on error (as reconcileProvenancePolicy does) also prevents a trailing
	// deferred writer from persisting the unwarned mutation after a transient
	// non-conflict failure.
	if err := r.Status().Update(ctx, agent); err != nil {
		agent.Status = *before
		return err
	}
	if condition.Reason != dispatcherCeilingReasonWithin && priorReason != condition.Reason {
		r.recordEvent(agent, "Warning", "Dispatcher"+condition.Reason, condition.Message)
	}
	return nil
}

// a2aTaskSigningKeyPlaceholder stands in for the task-signing public key
// where a Job template is measured rather than applied: an nkey public key
// is 56 characters.
var a2aTaskSigningKeyPlaceholder = strings.Repeat("C", 56)
