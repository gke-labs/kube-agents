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
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The AgentProfile reconciler ("profile" is the A2A AgentProfile resource, not a
// Hermes profile directory). Per profile it renders two of the three things the
// spec says must agree: the ServiceAccount the profile's pods run as, and the
// agent card on the directory. The third, the callout identity entry, is the
// PlatformAgent reconciler's (agentprofile_platformagent.go), because it lives
// in the one identity map that reconciler already owns.
//
// Everything is dark unless a PlatformAgent is bound in the profile's
// namespace: without one the reconciler removes what it rendered and renders
// nothing.
//
// Deletion is finalizer-ordered: the tombstone is published before the
// finalizer comes off, so a profile never disappears from the cluster while its
// card still routes traffic to it. The card is level-triggered: every reconcile
// reads the directory and republishes when the entry is missing, tombstoned or
// stale, and a periodic resync covers a directory that lost the entry with no
// Kubernetes event to say so.

const (
	// agentProfileFinalizer holds a profile until its tombstone is published.
	agentProfileFinalizer = "kubeagents.x-k8s.io/agentprofile-finalizer"

	// agentProfileComponent labels what the operator renders for a profile.
	agentProfileComponent = "agentprofile"

	// agentProfileNameLabel names the profile on what it renders.
	agentProfileNameLabel = "kubeagents.x-k8s.io/agentprofile"

	// agentProfileTierLabel is the tier an operator-created ServiceAccount in
	// the profile namespace is for.
	agentProfileTierLabel = "kubeagents.x-k8s.io/agentprofile-tier"

	// agentProfileTierModeLabel is the mode of the tier an operator-created
	// ServiceAccount is for, as the operator rendered it. A tier whose Tier
	// was deleted drains at this mode (agentprofile_tier_drain.go): the
	// ServiceAccount is the profile's own (agentProfileOwnsServiceAccount),
	// so the mode isn't read back from anything a user writes.
	agentProfileTierModeLabel = "kubeagents.x-k8s.io/agentprofile-tier-mode"

	// agentProfileUIDAnnotation marks an operator-created ServiceAccount in
	// the profile namespace with its profile's UID, the ownership test that
	// stands in for an owner reference across namespaces
	// (agentProfileOwnsServiceAccount).
	agentProfileUIDAnnotation = "kubeagents.x-k8s.io/agentprofile-uid"

	// agentProfileResync re-reads the directory for live profiles.
	agentProfileResync = 5 * time.Minute

	// agentProfileBusRetry is the requeue after a bus error.
	agentProfileBusRetry = 30 * time.Second
)

// Condition reasons.
const (
	reasonAgentProfileRendered   = "Rendered"
	reasonAgentProfileNoAgent    = "NoPlatformAgent"
	reasonAgentProfileRefused    = "ServiceAccountRefused"
	reasonAgentProfileInvalid    = "InvalidProfile"
	reasonAgentProfileSANotFound = "ServiceAccountNotFound"
	reasonAgentProfilePublished  = "Published"
	// reasonAgentProfileDurableRecheck: the card is published and a
	// durable that existed answered "not found"; the operator looks again
	// a bus retry later before re-creating it (#6283).
	reasonAgentProfileDurableRecheck  = "DurableRecheck"
	reasonAgentProfileBusUnconfigured = "OperatorBusIdentityUnconfigured"
	reasonAgentProfileBusError        = "BusUnavailable"
	reasonAgentProfileIdentityMissing = "IdentityNotRendered"
	reasonAgentProfileNamespaceAbsent = "ProfileNamespaceAbsent"
	// reasonAgentProfileDispatcherCeiling: the profile is newer than the ones
	// the dispatcher's identity can carry (refuseOverDispatcherCeiling).
	reasonAgentProfileDispatcherCeiling = "DispatcherCeiling"
	// reasonAgentProfileHarnessNotSupported: spec.harness.type names a
	// harness this operator doesn't render (an older or edited CRD let it
	// in). The profile is refused whole, as for an invalid one.
	reasonAgentProfileHarnessNotSupported = "HarnessNotSupported"
)

// AgentProfileReconciler reconciles AgentProfile objects.
type AgentProfileReconciler struct {
	client.Client
	Scheme *runtime.Scheme
	// APIReader reads Namespaces uncached: a cached read would start a
	// cluster-wide Namespace informer. Nil falls back to the client (tests).
	APIReader client.Reader
	// Cards is the directory. Nil means the default NATS publisher.
	Cards cardPublisher
	// TiersUnreadable is set when the role can't read Tiers: the tier
	// catalog is then the built-ins alone (agentprofile_tiers.go).
	TiersUnreadable bool
	// Recorder records the end-tier-drain lever's events on the profile
	// (consumeEndTierDrain). Nil records none (tests).
	Recorder record.EventRecorder
}

// Every verb has a caller (tests/test_operator_secrets_grant.py names them): the reads are the
// For() informer, the identity map's List and r.Get; `patch` is patchFinalizers' merge patch
// and consumeEndTierDrain's, the writes to the profile itself (an Update would drop spec
// fields a newer CRD added, which is why there is no `update` here); the status is written with Status().Update. There
// is no `agentprofiles/finalizers` verb: nothing the operator renders carries an owner
// reference to a profile (the profile's ServiceAccounts carry labels only and outlive it), so
// owner-references admission never asks for it, and the finalizer itself is a field of the
// main resource, written by the merge patch above. The one `get` on the
// bus StatefulSet's ControllerRevisions reads which profiles every server has
// loaded (a2aRevisionLoadedProfiles).
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=agentprofiles,verbs=get;list;watch;patch
// +kubebuilder:rbac:groups=kubeagents.x-k8s.io,resources=agentprofiles/status,verbs=get;update
// +kubebuilder:rbac:groups=apps,resources=controllerrevisions,verbs=get

// profilePass is what one pass learns that decides when the next one runs.
type profilePass struct {
	// drainEnd is the earliest end of a tier this profile drains; zero for
	// none.
	drainEnd time.Time
	// leverPending is set when the end-tier-drain annotation outlived the
	// pass's consumeEndTierDrain: the applied dispatch config doesn't carry
	// the end yet, or the patch lost a conflict.
	leverPending bool
}

// Reconcile renders one profile.
func (r *AgentProfileReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var pass profilePass
	res, err := r.reconcile(ctx, req, &pass)
	if err != nil {
		return res, err
	}
	// A tier this profile drains is torn down (its ServiceAccounts and
	// durables) by the first pass after its end, and nothing watched moves
	// when the end passes: come back just after it (#3659, #5850).
	if !pass.drainEnd.IsZero() {
		wait := max(time.Until(pass.drainEnd)+time.Second, time.Second)
		if res.RequeueAfter == 0 || res.RequeueAfter > wait {
			res.RequeueAfter = wait
		}
	}
	// The end-tier-drain lever is consumed once the applied dispatch config
	// carries it (consumeEndTierDrain), and nothing this controller watches
	// moves when that config is written. Come back soon while it is pending,
	// so the entry is consumed within the drain's grace rather than at the
	// next resync, after the tier has gone (#5850). A pass that never reached
	// the consume (an unbound profile, a finalizer pass) doesn't poll.
	if pass.leverPending {
		if res.RequeueAfter == 0 || res.RequeueAfter > endTierDrainRecheck {
			res.RequeueAfter = endTierDrainRecheck
		}
	}
	return res, nil
}

func (r *AgentProfileReconciler) reconcile(ctx context.Context, req ctrl.Request, pass *profilePass) (ctrl.Result, error) {
	log := logf.FromContext(ctx)

	// The namespace-only request SetupWithManager sends when a PlatformAgent
	// changes and no profile is left to reconcile: drop the bus connection
	// held for that namespace, which nothing else would reach.
	if req.Name == "" {
		r.forgetBus(req.Namespace)
		return ctrl.Result{}, nil
	}

	var profile agentv1alpha1.AgentProfile
	if err := r.Get(ctx, req.NamespacedName, &profile); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}

	agent, reason, msg, err := r.boundAgent(ctx, profile.Namespace)
	if err != nil {
		return ctrl.Result{}, err
	}
	if agent == nil {
		// No bus to talk to: drop any connection held for this namespace's
		// agent rather than let it reconnect to a dead Service forever.
		r.forgetBus(profile.Namespace)
		return ctrl.Result{}, r.renderNothing(ctx, &profile, agent, reason, msg)
	}

	if !profile.DeletionTimestamp.IsZero() {
		return r.finalize(ctx, &profile, agent)
	}
	if added, err := r.patchFinalizers(ctx, &profile, func(o client.Object) bool {
		return controllerutil.AddFinalizer(o, agentProfileFinalizer)
	}); err != nil || added {
		return ctrl.Result{Requeue: added}, err
	}

	var all agentv1alpha1.AgentProfileList
	if err := r.List(ctx, &all, client.InNamespace(profile.Namespace)); err != nil {
		return ctrl.Result{}, err
	}
	// The single ServiceAccount #2469 created in the agent's namespace,
	// before per-tier identities moved to the profile namespace.
	if err := r.deleteOwnServiceAccount(ctx, &profile); err != nil {
		return ctrl.Result{}, err
	}
	// Each profile narrowed to the tiers it renders (agentprofile_tiers.go),
	// then resolved over the same set the PlatformAgent renders from, so the
	// two controllers cut at the same profile. This profile, if foreign,
	// isn't in it and gets its refusal just below.
	renderable, verdicts, err := renderableAgentProfiles(ctx, r.Client, agent, all.Items, r.TiersUnreadable)
	if err != nil {
		return ctrl.Result{}, err
	}
	verdict := verdicts[profile.Name]
	for _, until := range verdict.draining {
		if pass.drainEnd.IsZero() || until.Before(pass.drainEnd) {
			pass.drainEnd = until
		}
	}
	// The end-tier-drain lever, consumed once the applied dispatch config
	// carries it (agentprofile_tier_drain.go, #5850).
	if err := r.consumeEndTierDrain(ctx, &profile, verdict); err != nil {
		return ctrl.Result{}, err
	}
	pass.leverPending = len(endTierDrainRequested(&profile)) > 0
	bound, err := withoutForeignServiceAccounts(ctx, r.Client, renderable)
	if err != nil {
		return ctrl.Result{}, err
	}
	resolution := resolveAgentProfileIdentities(agent, bound)[profile.Name]
	if len(verdict.renderable) == 0 {
		resolution = agentProfileResolution{refused: errors.New(verdict.message()), reason: verdict.reason()}
		// A profile with spec.targetShape that lists only tiers of the
		// unattended mode in conflict is not among the renderable profiles,
		// and gets the refusal of resolveOneAgentProfile here.
		if tier := boundProfileUnattendedTier(narrowedCopy(&profile, verdict)); tier != "" {
			resolution = boundProfileTierRefusal(tier)
		} else if tier := helperProfileModeTier(narrowedCopy(&profile, verdict)); tier != "" {
			resolution = helperProfileTierRefusal(tier)
		}
	}
	profilesNS := profileNamespaceOf(&profile)
	if resolution.refused == nil {
		// Checked on the tiers that render: a refused or unknown tier gets
		// no ServiceAccount, so a hand-made one under its name collides
		// with nothing until the tier renders, when the next pass checks it.
		checked := narrowedCopy(&profile, verdict)
		foreign, err := agentProfileServiceAccountIsForeign(ctx, r.Client, checked)
		if err != nil {
			return ctrl.Result{}, err
		}
		if foreign != "" {
			resolution = agentProfileResolution{refused: fmt.Errorf("ServiceAccount %s/%s already exists and is not this profile's; the operator does not adopt it", profilesNS, foreign), reason: reasonAgentProfileRefused}
		}
	}

	if resolution.refused != nil {
		if err := r.deleteProfileServiceAccounts(ctx, &profile, profilesNS, nil); err != nil {
			return ctrl.Result{}, err
		}
		cardReason, cardMsg, busErr := r.withdrawCard(ctx, agent, &profile)
		if err := r.writeStatus(ctx, &profile, agent, &verdict, "", resolution.reason, resolution.refused.Error(), cardReason, cardMsg, false); err != nil {
			return ctrl.Result{}, err
		}
		return r.busResult(busErr)
	}

	// The profile namespace is the chart's (agentprofile_namespace.go). Until
	// it exists, carrying the chart's markers, there is nowhere to render the
	// ServiceAccounts, so the profile has no identity and no card.
	ready, err := profileNamespaceReady(ctx, r.apiReader(), agent)
	if err != nil {
		return ctrl.Result{}, err
	}
	if !ready {
		cardReason, cardMsg, busErr := r.withdrawCard(ctx, agent, &profile)
		msg := "the profile namespace " + profilesNS + " does not exist or lacks the chart's markers; the chart creates it on every install"
		if err := r.writeStatus(ctx, &profile, agent, &verdict, "", reasonAgentProfileNamespaceAbsent, msg, cardReason, cardMsg, false); err != nil {
			return ctrl.Result{}, err
		}
		return r.busResult(busErr)
	}

	idReason, idMsg := reasonAgentProfileRendered, "ServiceAccounts "+resolution.serviceAccountList()+" in "+profilesNS+" and their bus identities are rendered"
	if profile.Spec.Identity.ServiceAccountName == "" {
		keep := map[string]bool{}
		for _, id := range resolution.identities {
			keep[id.serviceAccount] = true
			err := r.ensureServiceAccount(ctx, &profile, profilesNS, id, verdict.modes[id.tier])
			if errors.Is(err, errForeignServiceAccount) {
				cardReason, cardMsg, busErr := r.withdrawCard(ctx, agent, &profile)
				if err := r.writeStatus(ctx, &profile, agent, &verdict, "", reasonAgentProfileRefused, err.Error(), cardReason, cardMsg, false); err != nil {
					return ctrl.Result{}, err
				}
				return r.busResult(busErr)
			}
			if err != nil {
				return ctrl.Result{}, err
			}
		}
		// A tier the profile no longer renders or drains loses its
		// ServiceAccount: a dropped tier once its drain ends.
		if err := r.deleteProfileServiceAccounts(ctx, &profile, profilesNS, keep); err != nil {
			return ctrl.Result{}, err
		}
	} else {
		if err := r.deleteProfileServiceAccounts(ctx, &profile, profilesNS, nil); err != nil {
			return ctrl.Result{}, err
		}
		var sa corev1.ServiceAccount
		named := profile.Spec.Identity.ServiceAccountName
		err := r.Get(ctx, types.NamespacedName{Namespace: profilesNS, Name: named}, &sa)
		switch {
		case apierrors.IsNotFound(err):
			idReason, idMsg = reasonAgentProfileSANotFound, "spec.identity.serviceAccountName "+named+" does not exist in "+profilesNS+"; the bus identity is rendered and no pod can present a token for it until it does"
		case err != nil:
			return ctrl.Result{}, err
		}
	}

	// A newly bound profile's card waits until every bus server has loaded
	// its config entry and every proxy replica its identities, as the
	// dispatcher's config does (platformagent_a2a_profile_hold.go): the
	// gateway routes by the card.
	held, err := r.agentProfileCardHeld(ctx, agent, &profile)
	if err != nil {
		return ctrl.Result{}, err
	}
	if held {
		msg := "the A2A bus servers and the kube-proxy and credential-proxy replicas are loading this profile's config; the card is published once every one has (the PlatformAgent's ProxyProfileMapLoaded condition names a proxy replica still loading)"
		if err := r.writeStatus(ctx, &profile, agent, &verdict, resolution.serviceAccountList(), idReason, idMsg, reasonAgentProfileBusConfigPending, msg, idReason == reasonAgentProfileRendered); err != nil {
			return ctrl.Result{}, err
		}
		return ctrl.Result{RequeueAfter: a2aBusReloadRecheck}, nil
	}

	// The card and the durables follow the narrowed copy, never the raw
	// spec: a tier that renders nothing must not be advertised or queued.
	narrowed := &profile
	for i := range renderable {
		if renderable[i].Name == profile.Name {
			narrowed = &renderable[i]
		}
	}
	cardReason, cardMsg, busErr := r.publishCard(ctx, agent, narrowed)
	if busErr != nil {
		log.Info("could not reconcile the agent card", "profile", profile.Name, "error", busErr.Error())
	}
	if err := r.writeStatus(ctx, &profile, agent, &verdict, resolution.serviceAccountList(), idReason, idMsg, cardReason, cardMsg, idReason == reasonAgentProfileRendered); err != nil {
		return ctrl.Result{}, err
	}
	if busErr != nil {
		return r.busResult(busErr)
	}
	return ctrl.Result{RequeueAfter: agentProfileResync}, nil
}

// busResult turns a bus failure into a timed retry rather than an error: the
// bus being down is a state to wait out, not a reconcile bug, and an error
// would back off exponentially past the point the bus came back.
func (r *AgentProfileReconciler) busResult(busErr error) (ctrl.Result, error) {
	if busErr != nil {
		return ctrl.Result{RequeueAfter: agentProfileBusRetry}, nil
	}
	return ctrl.Result{RequeueAfter: agentProfileResync}, nil
}

// boundAgent finds the profile's PlatformAgent: the cluster's active one, when
// it is in this namespace (activeAgent). A newer agent, in this namespace or
// another, is parked and never binds a profile, so its existence changes
// nothing here.
func (r *AgentProfileReconciler) boundAgent(ctx context.Context, namespace string) (*agentv1alpha1.PlatformAgent, string, string, error) {
	active, err := activeAgent(ctx, r, namespace)
	if err != nil {
		return nil, "", "", err
	}
	if active == nil {
		return nil, reasonAgentProfileNoAgent, "no active PlatformAgent in namespace " + namespace + ": there is none, or the one there is parked behind the cluster's active agent; an AgentProfile binds to the active one in its namespace", nil
	}
	return active, "", "", nil
}

// renderNothing is the path with no bound PlatformAgent: remove what this
// reconciler rendered and release the finalizer. There is no bus to tombstone
// on.
func (r *AgentProfileReconciler) renderNothing(ctx context.Context, p *agentv1alpha1.AgentProfile, agent *agentv1alpha1.PlatformAgent, reason, msg string) error {
	if err := r.deleteOwnServiceAccount(ctx, p); err != nil {
		return err
	}
	// With or without a bound agent: a profile deleted after its agent still
	// has ServiceAccounts in the profile namespace, which outlives the agent.
	if err := r.deleteProfileServiceAccounts(ctx, p, profileNamespaceOf(p), nil); err != nil {
		return err
	}
	if !p.DeletionTimestamp.IsZero() {
		_, err := r.patchFinalizers(ctx, p, func(o client.Object) bool {
			return controllerutil.RemoveFinalizer(o, agentProfileFinalizer)
		})
		return err
	}
	return r.writeStatus(ctx, p, agent, nil, "", reason, msg, reason, msg, false)
}

// finalize publishes the tombstone, then releases the finalizer. A bus that
// cannot take the tombstone holds the finalizer and retries: releasing it
// would leave a card routing traffic to a profile that no longer exists. With
// no operator bus identity configured the operator never published a card, so
// there is nothing to withdraw.
func (r *AgentProfileReconciler) finalize(ctx context.Context, p *agentv1alpha1.AgentProfile, agent *agentv1alpha1.PlatformAgent) (ctrl.Result, error) {
	if !controllerutil.ContainsFinalizer(p, agentProfileFinalizer) {
		return ctrl.Result{}, nil
	}
	if _, _, ok := operatorBusPrincipal(); ok {
		if _, msg, busErr := r.withdrawCard(ctx, agent, p); busErr != nil {
			logf.FromContext(ctx).Info("holding the AgentProfile finalizer until its tombstone is published", "profile", p.Name, "reason", msg)
			return ctrl.Result{RequeueAfter: agentProfileBusRetry}, nil
		}
	}
	// The ServiceAccounts in the profile namespace carry no owner reference,
	// so the garbage collector won't remove them with the profile.
	if err := r.deleteProfileServiceAccounts(ctx, p, profileNamespaceOf(p), nil); err != nil {
		return ctrl.Result{}, err
	}
	_, err := r.patchFinalizers(ctx, p, func(o client.Object) bool {
		return controllerutil.RemoveFinalizer(o, agentProfileFinalizer)
	})
	return ctrl.Result{}, err
}

// patchFinalizers applies change to p's finalizers and, when it changed them,
// writes them alone as a merge patch. An Update would send back the whole
// object as this operator's Go type knows it, and so drop any spec field a
// newer CRD added: an older operator adding its finalizer to a profile created
// in the same upgrade stripped yieldToPinned that way (#5435). The optimistic
// lock keeps Update's conflict on a stale read.
func (r *AgentProfileReconciler) patchFinalizers(ctx context.Context, p *agentv1alpha1.AgentProfile, change func(client.Object) bool) (bool, error) {
	before := p.DeepCopy()
	if !change(p) {
		return false, nil
	}
	return true, r.Patch(ctx, p, client.MergeFromWithOptions(before, client.MergeFromWithOptimisticLock{}))
}

func (r *AgentProfileReconciler) cards() cardPublisher {
	if r.Cards == nil {
		r.Cards = newNATSCardPublisher(r.Client)
	}
	return r.Cards
}

// publishCard makes the directory entry the card the profile renders, writing
// only when the entry is missing, a tombstone, or a different card, a card
// with a key this operator doesn't render included (directoryEntry.current).
func (r *AgentProfileReconciler) publishCard(ctx context.Context, agent *agentv1alpha1.PlatformAgent, p *agentv1alpha1.AgentProfile) (string, string, error) {
	if !isDNS1123LabelToken(p.Name) {
		return reasonAgentProfileIdentityMissing, "the profile's name is not a subject token, so it has no directory entry", nil
	}
	if _, _, ok := operatorBusPrincipal(); !ok {
		return reasonAgentProfileBusUnconfigured, "the operator's " + operatorNamespaceEnvVar + " and " + operatorServiceAccountEnvVar + " are unset or are not a namespace and ServiceAccount name, so it has no bus identity to publish cards with", nil
	}
	want := desiredAgentCard(p)
	entry, err := r.cards().Read(ctx, agent, p.Name)
	if err != nil {
		return reasonAgentProfileBusError, err.Error(), err
	}
	if !entry.current(want) {
		if err := r.cards().Publish(ctx, agent, p.Name, &want); err != nil {
			return reasonAgentProfileBusError, err.Error(), err
		}
	}
	// The profile's durables, once the dispatcher that reads them exists:
	// one per (rendered or draining tier, kind), and a dropped tier's
	// deleted once its drain ends.
	if a2aDispatcherEnabled() {
		probe, err := r.durableProbeTiers(ctx, agent, p)
		if err != nil {
			return reasonAgentProfileBusError, "the agent card is published, but its durables are not: " + err.Error(), err
		}
		if err := r.cards().SyncDurables(ctx, agent, p.Name, desiredProfileDurables(p), probe); err != nil {
			if errors.Is(err, errDurableAwaitingRecheck) {
				// Not the connection's fault: the bus answered. The bus
				// retry comes back and re-creates the durable if it is
				// still missing (#6283).
				return reasonAgentProfileDurableRecheck, "the agent card is published; a durable is being re-checked before it is re-created: " + err.Error(), err
			}
			// Drop the connection: callout grants are fixed when it opens,
			// and one opened before the callout served the map that grants
			// the operator its durables would be refused forever. The retry
			// reconnects under the map the callout serves now.
			r.forgetBus(agent.Namespace)
			return reasonAgentProfileBusError, "the agent card is published, but its durables are not: " + err.Error(), err
		}
	}
	return reasonAgentProfilePublished, "the agent card is on " + agentCardSubject(p.Name), nil
}

// withdrawCard makes the directory entry a tombstone if anything but a
// tombstone is there: a card, or an entry that does not decode. An absent entry
// stays absent: a tombstone for a card nobody published says nothing. A profile
// whose name is not a subject token has no directory subject at all, so there
// is nothing to read or withdraw (and the operator's grant could not reach it).
func (r *AgentProfileReconciler) withdrawCard(ctx context.Context, agent *agentv1alpha1.PlatformAgent, p *agentv1alpha1.AgentProfile) (string, string, error) {
	if !isDNS1123LabelToken(p.Name) {
		return reasonAgentProfileIdentityMissing, "the profile's name is not a subject token, so it has no directory entry", nil
	}
	if _, _, ok := operatorBusPrincipal(); !ok {
		return reasonAgentProfileBusUnconfigured, "the operator has no bus identity; it published no card to withdraw", nil
	}
	entry, err := r.cards().Read(ctx, agent, p.Name)
	if err != nil {
		return reasonAgentProfileBusError, err.Error(), err
	}
	if entry.present && entry.kind != a2aKindAgentClosed {
		if err := r.cards().Publish(ctx, agent, p.Name, nil); err != nil {
			return reasonAgentProfileBusError, err.Error(), err
		}
	}
	// A profile with no identity has no queue: its durables go with its
	// card, held submissions and all. Only the ones this operator made.
	if a2aDispatcherEnabled() {
		probe, err := r.durableProbeTiers(ctx, agent, p)
		if err != nil {
			return reasonAgentProfileBusError, "the card is withdrawn, but the durables are not deleted: " + err.Error(), err
		}
		if err := r.cards().SyncDurables(ctx, agent, p.Name, nil, probe); err != nil {
			r.forgetBus(agent.Namespace) // as in publishCard
			return reasonAgentProfileBusError, "the card is withdrawn, but the durables are not deleted: " + err.Error(), err
		}
	}
	return reasonAgentProfileIdentityMissing, "no card is published while the profile's identity is not rendered", nil
}

// durableProbeTiers is every tier p could still have a durable at, so a
// dropped tier's durables are found by name (profileDurableNamesFor): the
// built-ins, what p lists, what it was last rendered for (status), the tiers
// it still has its own ServiceAccounts for, every Tier in the catalog, and
// every tier the applied dispatch config lists for it, live or draining,
// ended or not, so a tier whose drain has just ended, Tier deleted and
// ServiceAccount gone with it, still has its durables found.
// A tier that is in none of these (its Tier deleted and the profile's status
// lost) leaves an inert durable behind: nothing routes to a tier no card
// advertises.
func (r *AgentProfileReconciler) durableProbeTiers(ctx context.Context, agent *agentv1alpha1.PlatformAgent, p *agentv1alpha1.AgentProfile) ([]string, error) {
	cat, err := loadTierCatalog(ctx, r.Client, agent.Namespace, r.TiersUnreadable)
	if err != nil {
		return nil, err
	}
	owned, err := ownedTierServiceAccounts(ctx, r.Client, p)
	if err != nil {
		return nil, err
	}
	tiers := append(append([]string(nil), p.AllowedTierList()...), p.Spec.AllowedTiers...)
	tiers = append(tiers, p.Status.RenderedTiers...)
	for tier := range owned {
		tiers = append(tiers, tier)
	}
	for tier := range cat {
		tiers = append(tiers, tier)
	}
	applied, err := appliedDispatchProfiles(ctx, r.Client, agent)
	if err != nil {
		return nil, err
	}
	if prev, ok := applied[p.Name]; ok {
		tiers = append(tiers, prev.Tiers...)
		for _, d := range prev.DrainingTiers {
			tiers = append(tiers, d.Tier)
		}
	}
	slices.Sort(tiers)
	return slices.Compact(tiers), nil
}

// errForeignServiceAccount is ensureServiceAccount's refusal: a ServiceAccount
// under the operator-created name exists and is not this profile's.
var errForeignServiceAccount = errors.New("a ServiceAccount under the operator-created name already exists and is not this profile's; the operator does not adopt it")

// ensureServiceAccount renders the operator-created ServiceAccount: owned by
// the profile, no token automount, and no RoleBinding anywhere. Its token
// exists to authenticate to the bus, through a projected volume the pod names.
//
// It creates rather than applies. Server-side apply onto an existing object
// merges, so an apply would adopt a ServiceAccount someone created by hand
// (with whatever RoleBindings they gave it) whenever it landed between the
// foreignness check and the write. Create refuses that case outright with
// AlreadyExists, and an existing ServiceAccount is only ever updated when the
// profile already controls it.
func (r *AgentProfileReconciler) ensureServiceAccount(ctx context.Context, p *agentv1alpha1.AgentProfile, ns string, id agentProfileTierIdentity, mode string) error {
	sa := &corev1.ServiceAccount{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ServiceAccount"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      id.serviceAccount,
			Namespace: ns,
			Labels: map[string]string{
				labelPartOf:           a2aPartOf,
				a2aComponentLabel:     agentProfileComponent,
				agentProfileNameLabel: p.Name,
				agentProfileTierLabel: id.tier,
			},
			Annotations: map[string]string{agentProfileUIDAnnotation: string(p.UID)},
		},
		AutomountServiceAccountToken: ptr.To(false),
	}
	if mode != "" {
		sa.Labels[agentProfileTierModeLabel] = mode
	}
	var existing corev1.ServiceAccount
	err := r.Get(ctx, types.NamespacedName{Namespace: ns, Name: id.serviceAccount}, &existing)
	if apierrors.IsNotFound(err) {
		err = r.Create(ctx, sa)
		if apierrors.IsAlreadyExists(err) {
			// A cached NotFound can trail this reconciler's own create (the
			// status write requeues at once), so ask the API server whose
			// it is before calling it foreign.
			if err := r.apiReader().Get(ctx, types.NamespacedName{Namespace: ns, Name: id.serviceAccount}, &existing); err != nil {
				return err
			}
			if !agentProfileOwnsServiceAccount(&existing, p) {
				return errForeignServiceAccount
			}
			return nil
		}
		return err
	}
	if err != nil {
		return err
	}
	if !agentProfileOwnsServiceAccount(&existing, p) {
		return errForeignServiceAccount
	}
	// Ours: keep it as rendered, forced, so a hand edit is put back rather
	// than conflicting on every reconcile. The same accepted risk as before
	// (decided on gke-labs#2469): the apply goes by name after a cached
	// ownership check, so a ServiceAccount deleted and re-created under this
	// name inside the informer lag could be adopted; doing that already takes
	// ServiceAccount create in the namespace.
	return r.Patch(ctx, sa, client.Apply, client.FieldOwner(agentProfileComponent), client.ForceOwnership)
}

// deleteProfileServiceAccounts removes this profile's ServiceAccounts in the
// profile namespace except the ones keep names, and only ones it owns
// (agentProfileOwnsServiceAccount): a ServiceAccount spec.identity names, or
// one someone else created, is left alone. Each delete is held to the UID it
// checked, so one re-created inside the informer lag is not removed.
func (r *AgentProfileReconciler) deleteProfileServiceAccounts(ctx context.Context, p *agentv1alpha1.AgentProfile, ns string, keep map[string]bool) error {
	var list corev1.ServiceAccountList
	if err := r.List(ctx, &list, client.InNamespace(ns), client.MatchingLabels{agentProfileNameLabel: p.Name}); err != nil {
		return err
	}
	for i := range list.Items {
		sa := &list.Items[i]
		if keep[sa.Name] || !agentProfileOwnsServiceAccount(sa, p) {
			continue
		}
		if err := client.IgnoreNotFound(r.Delete(ctx, sa, client.Preconditions{UID: &sa.UID})); err != nil {
			return err
		}
	}
	return nil
}

// profileServiceAccountRequests is what a ServiceAccount event in a profile
// namespace re-reconciles. One named like a profile's (the per-tier prefix)
// may be one a profile would land on and doesn't own, whatever its labels say
// (agentProfileServiceAccountIsForeign checks the name label and the UID
// annotation), and that refuses the profile and so moves the dispatcher
// ceiling's cut for every newer one: it re-reconciles every profile in the
// agent's namespace, as the PlatformAgent's watch re-reconciles its agent.
// Any other name maps to its labelled profile, if any.
func profileServiceAccountRequests(ctx context.Context, c client.Reader, obj client.Object) []reconcile.Request {
	if strings.HasPrefix(obj.GetName(), agentProfileServiceAccountPrefix) {
		if agentNS, ok := agentNamespaceOfProfileServiceAccount(obj.GetNamespace()); ok {
			return agentProfileRequestsIn(ctx, c, agentNS)
		}
		return nil
	}
	return profileServiceAccountRequest(obj)
}

// profileServiceAccountRequest maps a ServiceAccount in a profile namespace,
// labelled with a profile's name, to that profile in the agent's namespace.
// Anything else maps to nothing. A label someone copied only costs a
// reconcile, which checks ownership by UID.
func profileServiceAccountRequest(obj client.Object) []reconcile.Request {
	name := obj.GetLabels()[agentProfileNameLabel]
	agentNS, ok := agentNamespaceOfProfileServiceAccount(obj.GetNamespace())
	if name == "" || !ok {
		return nil
	}
	return []reconcile.Request{{NamespacedName: types.NamespacedName{Namespace: agentNS, Name: name}}}
}

func (r *AgentProfileReconciler) apiReader() client.Reader {
	if r.APIReader != nil {
		return r.APIReader
	}
	return r.Client
}

// forgetBus drops the bus connection held for an agent in namespace, if the
// directory is the NATS publisher (tests substitute their own).
func (r *AgentProfileReconciler) forgetBus(namespace string) {
	if f, ok := r.Cards.(interface{ forget(namespace string) }); ok {
		f.forget(namespace)
	}
}

// deleteOwnServiceAccount removes the ServiceAccount #2469 created for this
// profile in the agent's namespace, before per-tier identities in the profile
// namespace replaced it, and only that: a ServiceAccount not controlled by the profile is
// someone else's, including one spec.identity names.
func (r *AgentProfileReconciler) deleteOwnServiceAccount(ctx context.Context, p *agentv1alpha1.AgentProfile) error {
	var sa corev1.ServiceAccount
	err := r.Get(ctx, types.NamespacedName{Namespace: p.Namespace, Name: agentProfileServiceAccountPrefix + p.Name}, &sa)
	if apierrors.IsNotFound(err) {
		return nil
	}
	if err != nil {
		return err
	}
	if !metav1.IsControlledBy(&sa, p) {
		return nil
	}
	// The ownership verdict is on the cached copy, so the delete is held to
	// that copy's UID: a ServiceAccount deleted and re-created under the same
	// name inside the informer lag is someone else's, and the precondition
	// fails rather than deleting it. The next pass reads the new one, which
	// is not controlled by the profile, and leaves it.
	return client.IgnoreNotFound(r.Delete(ctx, &sa, client.Preconditions{UID: &sa.UID}))
}

// writeStatus records the three conditions: IdentityReady, CardPublished and
// JobResourcesFit.
func (r *AgentProfileReconciler) writeStatus(ctx context.Context, p *agentv1alpha1.AgentProfile, agent *agentv1alpha1.PlatformAgent, verdict *tierVerdict, sa, idReason, idMsg, cardReason, cardMsg string, identityReady bool) error {
	before := p.Status.DeepCopy()
	// The tiers: what the last pass that rendered rendered, and why any
	// listed tier wasn't. A pass whose identities aren't ready (a transient
	// refusal) leaves renderedTiers as it was, so the incumbent unattended
	// tier survives it: renderedTiers only picks among listed, known tiers
	// (decideTiers). A pass that never decided the tiers (an early return)
	// leaves both as they were.
	if verdict != nil {
		if identityReady {
			p.Status.RenderedTiers = append([]string(nil), verdict.renderable...)
		}
		meta.SetStatusCondition(&p.Status.Conditions, metav1.Condition{
			Type:               agentv1alpha1.AgentProfileConditionTiersRendered,
			Status:             conditionStatus(len(verdict.unknown) == 0 && len(verdict.conflict) == 0),
			Reason:             verdict.reason(),
			Message:            verdict.message(),
			ObservedGeneration: p.Generation,
		})
	}
	p.Status.ObservedGeneration = p.Generation
	p.Status.ServiceAccountName = sa
	p.Status.AgentRef = ""
	if agent != nil {
		p.Status.AgentRef = agent.Name
	}
	meta.SetStatusCondition(&p.Status.Conditions, metav1.Condition{
		Type:               agentv1alpha1.AgentProfileConditionIdentityReady,
		Status:             conditionStatus(identityReady),
		Reason:             idReason,
		Message:            idMsg,
		ObservedGeneration: p.Generation,
	})
	// The durables' tiers: written only by a pass whose durable sync
	// succeeded (the card reads Published with the dispatcher on), so a pass
	// the bus refused, as during a bus migration's write freeze, leaves the
	// record of durables that existed in place (#6283).
	if verdict != nil && cardReason == reasonAgentProfilePublished && a2aDispatcherEnabled() {
		p.Status.DurableTiers = durableTiersOf(*verdict)
	}
	// A withdrawn card (IdentityNotRendered, from withdrawCard) deleted the
	// profile's durables, so none existed any more: when the profile
	// recovers, its durables are made at once, not after a re-check.
	if cardReason == reasonAgentProfileIdentityMissing && a2aDispatcherEnabled() {
		p.Status.DurableTiers = nil
	}
	meta.SetStatusCondition(&p.Status.Conditions, metav1.Condition{
		Type:               agentv1alpha1.AgentProfileConditionCardPublished,
		Status:             conditionStatus(cardReason == reasonAgentProfilePublished),
		Reason:             cardReason,
		Message:            cardMsg,
		ObservedGeneration: p.Generation,
	})
	fitReason, fitMsg := reasonAgentProfileJobResourcesFit, "the profile's resource requests meet GKE Autopilot's cpu-to-memory ratio, or it runs no Jobs"
	// Judged on the tiers that render, with their modes, so a Tier resource
	// of unattended mode counts as running Jobs.
	fitOn := p
	if verdict != nil {
		fitOn = narrowedCopy(p, *verdict)
	} else if len(p.Annotations) > 0 {
		// The modes and draining annotations are narrowedCopy's; one on
		// the stored object is the user's and says nothing.
		fitOn = p.DeepCopy()
		delete(fitOn.Annotations, renderedTierModesAnnotation)
		delete(fitOn.Annotations, drainingTiersAnnotation)
		delete(fitOn.Annotations, endingTiersAnnotation)
	}
	if problem := autopilotRatioProblem(fitOn); problem != "" {
		fitReason, fitMsg = reasonAgentProfileOutsideAutopilotRatio, problem
	}
	meta.SetStatusCondition(&p.Status.Conditions, metav1.Condition{
		Type:               agentv1alpha1.AgentProfileConditionJobResourcesFit,
		Status:             conditionStatus(fitReason == reasonAgentProfileJobResourcesFit),
		Reason:             fitReason,
		Message:            fitMsg,
		ObservedGeneration: p.Generation,
	})
	if equalAgentProfileStatus(before, &p.Status) {
		return nil
	}
	return r.Status().Update(ctx, p)
}

func conditionStatus(ok bool) metav1.ConditionStatus {
	if ok {
		return metav1.ConditionTrue
	}
	return metav1.ConditionFalse
}

// equalAgentProfileStatus compares two statuses ignoring condition transition
// times, which SetStatusCondition preserves when nothing else changed.
func equalAgentProfileStatus(a, b *agentv1alpha1.AgentProfileStatus) bool {
	if a.ObservedGeneration != b.ObservedGeneration || a.AgentRef != b.AgentRef || a.ServiceAccountName != b.ServiceAccountName ||
		!slices.Equal(a.RenderedTiers, b.RenderedTiers) || !slices.Equal(a.DurableTiers, b.DurableTiers) ||
		len(a.Conditions) != len(b.Conditions) {
		return false
	}
	for _, c := range b.Conditions {
		old := meta.FindStatusCondition(a.Conditions, c.Type)
		if old == nil || old.Status != c.Status || old.Reason != c.Reason || old.Message != c.Message || old.ObservedGeneration != c.ObservedGeneration {
			return false
		}
	}
	return true
}

// agentProfileRequestsIn is what a PlatformAgent or AgentProfile event in a
// namespace enqueues: every profile there, or, with none left, the
// namespace-only request that tells Reconcile to drop the namespace's bus
// connection.
func agentProfileRequestsIn(ctx context.Context, c client.Reader, namespace string) []reconcile.Request {
	var list agentv1alpha1.AgentProfileList
	if err := c.List(ctx, &list, client.InNamespace(namespace)); err != nil {
		return nil
	}
	if len(list.Items) == 0 {
		return []reconcile.Request{{NamespacedName: types.NamespacedName{Namespace: namespace}}}
	}
	reqs := make([]reconcile.Request, 0, len(list.Items))
	for _, p := range list.Items {
		reqs = append(reqs, reconcile.Request{NamespacedName: types.NamespacedName{Namespace: p.Namespace, Name: p.Name}})
	}
	return reqs
}

// SetupWithManager registers the reconciler. A PlatformAgent change (a mode
// flip above all) re-reconciles every profile in its namespace, and so does any
// profile change, because two profiles naming one ServiceAccount resolve
// relative to each other.
func (r *AgentProfileReconciler) SetupWithManager(mgr ctrl.Manager) error {
	enqueueProfilesIn := func(ctx context.Context, namespace string) []reconcile.Request {
		return agentProfileRequestsIn(ctx, mgr.GetClient(), namespace)
	}
	bld := ctrl.NewControllerManagedBy(mgr).
		For(&agentv1alpha1.AgentProfile{}).
		// The legacy agent-namespace ServiceAccount (deleteOwnServiceAccount).
		Owns(&corev1.ServiceAccount{}).
		// The per-tier ServiceAccounts carry no owner reference, so they map
		// back to their profile by namespace; one named like a profile's may be
		// a foreign one that refuses a profile and moves the dispatcher
		// ceiling's cut, so it re-reconciles every profile in the namespace
		// (profileServiceAccountRequests).
		Watches(
			&corev1.ServiceAccount{},
			handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
				return profileServiceAccountRequests(ctx, mgr.GetClient(), obj)
			}),
		).
		// Any PlatformAgent's create or delete can move the cluster's active
		// agent to another namespace (activeAgent), so it re-queues the
		// profiles of every namespace holding one.
		Watches(
			&agentv1alpha1.PlatformAgent{},
			handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
				var reqs []reconcile.Request
				for _, ns := range platformAgentNamespaces(ctx, mgr.GetClient(), obj.GetNamespace()) {
					reqs = append(reqs, enqueueProfilesIn(ctx, ns)...)
				}
				return reqs
			}),
			builder.WithPredicates(predicate.GenerationChangedPredicate{}),
		).
		Watches(
			&agentv1alpha1.AgentProfile{},
			handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
				return enqueueProfilesIn(ctx, obj.GetNamespace())
			}),
			builder.WithPredicates(predicate.GenerationChangedPredicate{}),
		)
	// A Tier created, edited or deleted changes which listed tiers render
	// (decideTiers), so it re-reconciles the profiles in its namespace, as
	// the PlatformAgent controller re-renders the map for it. Registered
	// under the same conditions as that watch: the role can read Tiers and
	// the CRD is served.
	tierGVK := agentv1alpha1.GroupVersion.WithKind("Tier")
	if !r.TiersUnreadable && mgr.GetRESTMapper() != nil {
		if _, err := mgr.GetRESTMapper().RESTMapping(tierGVK.GroupKind(), tierGVK.Version); err == nil {
			bld = bld.Watches(
				&agentv1alpha1.Tier{},
				handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
					return enqueueProfilesIn(ctx, obj.GetNamespace())
				}),
				builder.WithPredicates(predicate.GenerationChangedPredicate{}),
			)
		}
	}
	return bld.Named("agentprofile").Complete(r)
}
