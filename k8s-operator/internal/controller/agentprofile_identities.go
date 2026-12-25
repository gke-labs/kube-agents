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
	"fmt"
	"os"
	"regexp"
	"sort"
	"strconv"
	"strings"

	"k8s.io/apimachinery/pkg/util/validation"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The bus identities AgentProfiles add to the map, and the operator's own.
//
// "Profile" in this file is the AgentProfile resource (the A2A side's profile),
// never a Hermes profile directory.
//
// A profile's entry is not a static grant set. Every pod of a profile publishes
// as the profile, but each needs its own consumers and inbox, so the entry
// narrows on "profile": it carries the profile name and the profile's topics,
// and the callout derives the subjects from those plus the attested pod name
// (a2a/authcallout/profile_narrowing.go). The map therefore holds no subject a
// profile pod can reach, exactly as for the session entry.
//
// The operator's entry IS static: publish on the directory, read the
// directory, append missing rendered subjects to TOPICS-STATE on upgrade
// (STREAM.INFO and STREAM.UPDATE on TOPICS-STATE), and its own inbox. It
// exists to publish profile cards and their tombstones, which the spec gives
// to the operator because a card is presence derived from desired state, and
// the operator is the one component that holds the desired state, and to
// converge TOPICS-STATE's rendered subject list while provision remains
// create-only. At the NATS layer, STREAM.UPDATE.TOPICS-STATE is not narrow: it
// permits changing any TOPICS-STATE config field (including limits, retention,
// subject removal, and RePublish onto a2a.tasks.>), and only
// StreamPolicy.CheckSubjectAppend in our code holds the update to added
// subjects (accepted on the operator because it already renders the callout
// identity map).

const (
	// a2aNarrowingProfile is the callout's NarrowingProfile, duplicated here
	// because the modules cannot import each other; the fixture contract test
	// holds the two spellings equal.
	a2aNarrowingProfile = "profile"

	// agentProfileServiceAccountPrefix names the ServiceAccount the operator
	// creates for a profile with no spec.identity. The prefix keeps the name
	// out of the space the PlatformAgent's own ServiceAccounts use
	// (<agent>-…), so a profile name cannot collide with one by construction.
	agentProfileServiceAccountPrefix = "agentprofile-"

	// agentProfileMapUserPrefix names a profile's entry in the map. The user
	// a pod is minted as is its pod name; this is only the entry's label, and
	// it must be unique in the map.
	agentProfileMapUserPrefix = "profile-"

	// agentProfileNameMax keeps a profile's map user at the default tier,
	// agentProfileMapUserPrefix plus the name plus "-read", within one
	// 63-character DNS-1123 label. A profile that allows unattended has six
	// characters fewer; the CRD's length rule says both numbers.
	agentProfileNameMax = 63 - len(agentProfileMapUserPrefix) - len("-"+agentv1alpha1.AgentProfileTierRead)

	// operatorNamespaceEnvVar and operatorServiceAccountEnvVar are the
	// manager's own namespace and ServiceAccount, by the downward API. Both
	// are needed to key the operator's map entry; with either unset the
	// operator renders no entry for itself and publishes no cards, and the
	// AgentProfile's CardPublished condition says so.
	operatorNamespaceEnvVar      = OperatorNamespaceEnv
	operatorServiceAccountEnvVar = "OPERATOR_SERVICE_ACCOUNT"

	// a2aOperatorBusClientLabel marks the manager's pod as a bus client, so
	// the NATS fence can admit it from the operator's namespace. The chart
	// and the kustomize manager both stamp it.
	a2aOperatorBusClientLabel      = "kubeagents.x-k8s.io/a2a-bus-client"
	a2aOperatorBusClientLabelValue = "operator"

	// optionalHermesProfileTSE is the built-in optional GKE Support Agent
	// Hermes specialist template baked into the platform-agent image (/opt/tse-template).
	optionalHermesProfileTSE = "tse"
)

// agentProfileTopicRE is the CRD's topic-grant pattern, rechecked when the map
// is rendered: a CRD older than the operator, or one edited on the cluster, is
// not where the map's safety should rest.
var agentProfileTopicRE = regexp.MustCompile(agentv1alpha1.AgentProfileTopicPattern)

// isDNS1123LabelToken is the subject-token rule: a DNS-1123 label, which is
// dot-free by definition.
func isDNS1123LabelToken(s string) bool {
	return len(validation.IsDNS1123Label(s)) == 0
}

// operatorBusPrincipal is the manager's own ServiceAccount, as the downward API
// reports it. ok is false when the manager was deployed without the two
// variables, which is an install older than profiles, and when either is not
// the shape the downward API yields (a DNS-1123 label namespace and a
// DNS-1123 subdomain ServiceAccount). The pair keys a map entry and a fence
// selector shared by every PlatformAgent, so a hand-edited value that is
// neither renders no operator principal instead of failing every render.
func operatorBusPrincipal() (namespace, serviceAccount string, ok bool) {
	namespace = os.Getenv(operatorNamespaceEnvVar)
	serviceAccount = os.Getenv(operatorServiceAccountEnvVar)
	ok = isDNS1123LabelToken(namespace) && len(validation.IsDNS1123Subdomain(serviceAccount)) == 0
	return namespace, serviceAccount, ok
}

// agentProfileServiceAccountName is the ServiceAccount a profile's pods run as
// at one tier, in the profile namespace (#3655): the one spec.identity names,
// which the CRD allows only for a profile with one tier, or the one the
// operator creates per tier.
func agentProfileServiceAccountName(p *agentv1alpha1.AgentProfile, tier string) string {
	if p.Spec.Identity.ServiceAccountName != "" {
		return p.Spec.Identity.ServiceAccountName
	}
	return agentProfileServiceAccountPrefix + p.Name + "-" + tier
}

// agentProfileMapUser is a (profile, tier)'s map entry user: its label in
// the map, which must be unique and one DNS-1123 label.
func agentProfileMapUser(p *agentv1alpha1.AgentProfile, tier string) string {
	return agentProfileMapUserPrefix + p.Name + "-" + tier
}

// agentProfileTierIdentity is one (profile, tier)'s ServiceAccount.
type agentProfileTierIdentity struct {
	tier           string
	serviceAccount string
}

// reservedProfileServiceAccounts are the ServiceAccounts a profile may not run
// as. Each is an identity the operator already renders for something else, and
// two failure modes make naming one a refusal rather than a choice:
//
//   - The map is keyed on the ServiceAccount, and a duplicate key makes the
//     callout refuse the whole map (and keep serving the previous one), so
//     one profile naming the session SA would freeze every identity change
//     behind it.
//   - The ones not in the map carry real authority: the agent's own
//     ServiceAccount, the callout's (TokenReview), the gateway's (pod create).
//     A profile is not the route to borrowing them.
//
// Each is reserved whether or not this agent renders it now (the session
// account only on next, the MCP account only while A2A_MCP_DOOR is not false, the scope
// publisher's only while a publisher may run, the dispatcher's only while it
// is switched on): a flip or a flag turned on
// later must not find a profile or an override already holding the name.
//
// `default` is reserved because every pod in the namespace that names no
// ServiceAccount runs as it, so a profile on `default` would hand its bus
// identity to all of them.
func reservedProfileServiceAccounts(agent *agentv1alpha1.PlatformAgent) map[string]string {
	return map[string]string{
		"default":                             "the namespace's default ServiceAccount, which every pod naming none runs as",
		agentServiceAccountName(agent):        "the credential broker's ServiceAccount, which carries the cloud binding",
		gatewayServiceAccountName(agent):      "the platform agent gateway's own ServiceAccount",
		a2aSessionServiceAccountName(agent):   "the gateway's session pods' ServiceAccount",
		a2aProvisionServiceAccountName(agent): "the bus provisioner's ServiceAccount",
		a2aKVCompactServiceAccountName(agent): "the session-state compact Job's ServiceAccount, which carries its bus principal",
		a2aGatewayName(agent):                 "the A2A gateway's ServiceAccount",
		a2aVerifierName(agent):                "the capability verifier's ServiceAccount",
		a2aCalloutName(agent):                 "the auth callout's ServiceAccount",
		shellSandboxServiceAccountName(agent): "the shell sandbox's ServiceAccount",
		a2aMCPServiceAccountName(agent):       "the A2A MCP server's ServiceAccount, the broker's mcp caller",
		a2aCuratorName(agent):                 "the OKF memory curator's ServiceAccount",
		scopePublisherName(agent):             "the scope publisher's ServiceAccount, the broker's scope caller",
		a2aDispatcherName(agent):              "the profile dispatcher's ServiceAccount, which carries its bus principal and Jobs RBAC",
		teamsInboundName(agent):               "the Teams inbound receiver's ServiceAccount, the broker's teams-inbound caller",
		webConsoleServiceAccountName(agent):   "the web console's ServiceAccount, which carries its bus principal",
	}
}

// agentProfileResolution is what the operator decided about one profile's
// identity: the ServiceAccount it runs as, or why it renders nothing.
type agentProfileResolution struct {
	// identities are the profile's (tier, ServiceAccount) pairs, one per
	// allowed tier, in allowedTiers order.
	identities []agentProfileTierIdentity
	refused    error
	// reason is the IdentityReady condition reason for a refusal: the
	// profile itself is malformed, or its ServiceAccount is not usable.
	reason string
}

// resolveAgentProfileIdentities decides every profile's ServiceAccount at once,
// because two of the refusals are relative: two profiles naming one
// ServiceAccount would be two map entries under one key, so the second by name
// is refused and the first keeps it. Profiles are taken oldest first (name
// breaks ties), so an incumbent keeps its claim and the answer does not depend
// on list order. A terminating profile still holds its
// identity: its pods may still be running, and the finalizer removes the entry
// only after its card is tombstoned.
func resolveAgentProfileIdentities(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) map[string]agentProfileResolution {
	reserved := reservedProfileServiceAccounts(agent)
	// Every key the PlatformAgent's own principals already hold in the map,
	// the operator's among them when it runs in the agent's namespace. A
	// profile on one of these would be a duplicate key, which fails the
	// whole map, so the check is against the rendered set rather than a
	// list someone has to remember to extend.
	mapKeys := map[string]string{}
	for _, id := range mappedIdentities(agent) {
		// A ServiceAccount with an entry for an extra audience also holds
		// one for the bus audience (triageWatchersIdentity beside
		// agentIdentity), the key a profile would collide on, so the first
		// entry's user is the one a refusal names.
		if _, held := mapKeys[id.serviceAccount]; !held {
			mapKeys[id.serviceAccount] = id.user
		}
	}
	// Oldest first, so an incumbent keeps a contested ServiceAccount and a
	// newcomer naming it is the one refused; name breaks ties, so the answer
	// never depends on list order.
	sorted := sortedOldestFirst(profiles)

	out := make(map[string]agentProfileResolution, len(sorted))
	claimedBy := map[string]string{}
	profilesNS := profileNamespaceName(agent)
	for i := range sorted {
		p := &sorted[i]
		out[p.Name] = resolveOneAgentProfile(p, agent, reserved, mapKeys, claimedBy, profilesNS)
	}
	// While the dispatcher runs, only as many profiles as its identity can
	// carry are bound, oldest first (gke-labs/kube-agents#5381).
	if a2aDispatcherEnabled() {
		refuseOverDispatcherCeiling(agent, sorted, out)
	}
	return out
}

// sortedOldestFirst is profiles by creation time, name breaking ties, so an
// answer that depends on order never depends on list order.
func sortedOldestFirst(profiles []agentv1alpha1.AgentProfile) []agentv1alpha1.AgentProfile {
	sorted := append([]agentv1alpha1.AgentProfile(nil), profiles...)
	sort.Slice(sorted, func(i, j int) bool {
		ti, tj := sorted[i].CreationTimestamp, sorted[j].CreationTimestamp
		if !ti.Equal(&tj) {
			return ti.Before(&tj)
		}
		return sorted[i].Name < sorted[j].Name
	})
	return sorted
}

// boundProfileUnattendedTier is the first tier of the unattended mode that p,
// a narrowed copy with spec.targetShape, lists; "" for a profile with no mark
// or with no such tier. It reads each listed tier, not only the one that
// renders: decideTiers leaves out two such tiers that conflict, and the
// profile that lists them is refused all the same.
func boundProfileUnattendedTier(p *agentv1alpha1.AgentProfile) string {
	if p.Spec.TargetShape == "" {
		return ""
	}
	tier, _, _ := strings.Cut(p.Annotations[listedUnattendedTiersAnnotation], ",")
	return tier
}

// boundProfileTierRefusal refuses a profile with spec.targetShape that lists
// tier, a tier of the unattended mode.
func boundProfileTierRefusal(tier string) agentProfileResolution {
	return agentProfileResolution{refused: fmt.Errorf("spec.targetShape is set, and allowedTiers lists %q, a tier of the unattended mode: a profile with spec.targetShape takes no unattended-mode tier", tier), reason: reasonAgentProfileInvalid}
}

// helperProfileModelChildren says why p, a narrowed copy, would take a
// scheduled run's model children when p is a helper profile (helpers or
// helpers-cluster) without spec.scriptsOnly, "" when it wouldn't. A helper
// profile takes scheduled work only as scripts. The CRD holds a helper
// profile listing the built-in tier name unattended to scriptsOnly, but it
// reads the name only, so two ways past it are refused here: a Tier of the
// unattended mode under another name, which the gateway also hands a
// scheduled run's children (#9769), and spec.scheduledChildren Accept, which
// takes them with no unattended tier at all (#9485). The built-in name is
// left to the CRD and its ratchet, which keeps a helper profile an earlier
// chart rendered without scriptsOnly serving until the chart's next apply.
func helperProfileModelChildren(p *agentv1alpha1.AgentProfile) string {
	if (p.Name != "helpers" && p.Name != "helpers-cluster") || p.Spec.ScriptsOnly {
		return ""
	}
	for _, tier := range strings.Split(p.Annotations[listedUnattendedTiersAnnotation], ",") {
		if tier != "" && tier != agentv1alpha1.AgentProfileTierUnattended {
			return fmt.Sprintf("allowedTiers lists %q, a tier of the unattended mode", tier)
		}
	}
	if p.Spec.ScheduledChildren == agentv1alpha1.AgentProfileScheduledChildrenAccept {
		return "spec.scheduledChildren is Accept"
	}
	return ""
}

// helperProfileRefusal refuses a helper profile without spec.scriptsOnly that
// would take a scheduled run's model children, for the reason why.
func helperProfileRefusal(why string) agentProfileResolution {
	return agentProfileResolution{refused: fmt.Errorf("%s, and spec.scriptsOnly is not set: a helper profile takes scheduled work only as scripts", why), reason: reasonAgentProfileInvalid}
}

// resolveOneAgentProfile decides one profile's identities, recording each
// ServiceAccount it claims in claimedBy, so a later profile naming one is
// refused. A profile is refused whole: one tier it can't render leaves the
// profile without identities rather than half-rendered.
func resolveOneAgentProfile(p *agentv1alpha1.AgentProfile, agent *agentv1alpha1.PlatformAgent, reserved, mapKeys, claimedBy map[string]string, profilesNS string) agentProfileResolution {
	named := p.Spec.Identity.ServiceAccountName
	tiers := p.AllowedTierList()
	switch {
	case !isDNS1123LabelToken(p.Name):
		// The CRD refuses these too. Refused here as well so that a
		// profile admitted by an older or edited CRD drops out of the map
		// instead of failing the whole render.
		return agentProfileResolution{refused: fmt.Errorf("profile name %q is not a dot-free DNS-1123 label", p.Name), reason: reasonAgentProfileInvalid}
	case !agentProfileHarnessSupported(p.Spec.Harness.Type):
		// No worker for a harness the worker image can't run: with none
		// available (renderableHarness), every profile is refused here and
		// dispatch has nothing to send it.
		return agentProfileResolution{refused: agentProfileHarnessRefusal(p.Spec.Harness.Type), reason: reasonAgentProfileHarnessNotSupported}
	case boundProfileUnattendedTier(p) != "":
		// The CRD refuses the tier name unattended for a profile with
		// spec.targetShape. It reads the name only, so a Tier of the
		// unattended mode under another name is refused here, and so is the
		// built-in name that an edited CRD admitted
		// (docs/designs/profile-namespace-bound.md, "The profile and the
		// binding").
		return boundProfileTierRefusal(boundProfileUnattendedTier(p))
	case helperProfileModelChildren(p) != "":
		return helperProfileRefusal(helperProfileModelChildren(p))
	case malformedTopicGrant(p) != "":
		return agentProfileResolution{refused: fmt.Errorf("topic grant %q is not shared.{topic} or agent.{agent}.{topic}", malformedTopicGrant(p)), reason: reasonAgentProfileInvalid}
	case foreignPublishTopic(p) != "":
		return agentProfileResolution{refused: fmt.Errorf("publish topic %q is another agent's: an agent-scoped topic has one writer, the agent it names, so a profile publishes only agent.%s.<topic>", foreignPublishTopic(p), p.Name), reason: reasonAgentProfileInvalid}
	case a2aDispatcherEnabled() && a2aDispatcherBucketedGrants() && isDispatcherBucketUser(p.Name):
		// With bucketed grants, the dispatcher's bucket users are names no
		// profile may hold (validateA2AAuthMapIdentities' set rule): one
		// profile named for one would fail the whole map. Refused here so
		// it is isolated with a condition instead (#5553, round 1).
		return agentProfileResolution{refused: fmt.Errorf("profile name %q is one of the dispatcher's bucket users (%s-b0 to %s-b%d)", p.Name, a2aDispatcherUser, a2aDispatcherUser, a2aDispatcherBuckets-1), reason: reasonAgentProfileInvalid}
	case p.Name == a2aBridgeAddressee:
		// The CRD refuses this name too; the operator does not rely on
		// admission alone, because CRD validation can be bypassed by an
		// older CRD left on the cluster.
		//
		// `session` (agentv1alpha1.DefaultRouteSession, the gateway's session
		// route) is reserved too, but deliberately not refused here. The
		// CRD refuses a new profile of that name at create only, so a
		// profile created under the name before the rule existed keeps its
		// identity across the upgrade; refusing it here would drop that
		// profile from the identity map on the first pass after the upgrade.
		return agentProfileResolution{refused: fmt.Errorf("profile name %q is the Hermes bridge's addressee", p.Name), reason: reasonAgentProfileInvalid}
	case named != "" && len(tiers) > 1:
		// The CRD refuses this too: one named ServiceAccount can't be the
		// identity of more than one tier.
		return agentProfileResolution{refused: fmt.Errorf("spec.identity.serviceAccountName names one ServiceAccount, so it can't serve the %d tiers allowedTiers lists; leave it unset or allow one tier", len(tiers)), reason: reasonAgentProfileRefused}
	case named != "" && len(validation.IsDNS1123Subdomain(named)) > 0:
		// The CRD's pattern refuses this too; rechecked for the same reason
		// as the name, since a malformed name makes a map key the whole
		// render refuses.
		return agentProfileResolution{refused: fmt.Errorf("serviceAccountName %q is not a DNS-1123 subdomain", named), reason: reasonAgentProfileRefused}
	case named != "" && strings.HasPrefix(named, agentProfileServiceAccountPrefix):
		// The operator-created ServiceAccounts belong to the profile they
		// are named for. Without this a profile that sorts first could name
		// another's and take its map entry over.
		return agentProfileResolution{refused: fmt.Errorf("serviceAccountName %q is an operator-created AgentProfile ServiceAccount", named), reason: reasonAgentProfileRefused}
	}
	var ids []agentProfileTierIdentity
	for _, tier := range tiers {
		sa := agentProfileServiceAccountName(p, tier)
		key := a2aServiceAccountName(profilesNS, sa)
		switch {
		case !isDNS1123LabelToken(agentProfileMapUser(p, tier)):
			// The map entry's user is the prefix, the name and the tier,
			// and the callout refuses a user that is not one DNS-1123
			// label, so a name too long for one of its tiers would fail
			// the whole map.
			return agentProfileResolution{refused: fmt.Errorf("profile name %q is too long for tier %s: its bus identity %q would not be a DNS-1123 label (at most 63 characters)", p.Name, tier, agentProfileMapUser(p, tier)), reason: reasonAgentProfileInvalid}
		case reserved[sa] != "":
			return agentProfileResolution{refused: fmt.Errorf("serviceAccountName %q is %s", sa, reserved[sa]), reason: reasonAgentProfileRefused}
		case mapKeys[key] != "":
			return agentProfileResolution{refused: fmt.Errorf("serviceAccountName %q is the bus principal %q's", sa, mapKeys[key]), reason: reasonAgentProfileRefused}
		case claimedBy[sa] != "":
			return agentProfileResolution{refused: fmt.Errorf("serviceAccountName %q is already AgentProfile %q's", sa, claimedBy[sa]), reason: reasonAgentProfileRefused}
		}
		ids = append(ids, agentProfileTierIdentity{tier: tier, serviceAccount: sa})
	}
	for _, id := range ids {
		claimedBy[id.serviceAccount] = p.Name
	}
	return agentProfileResolution{identities: ids}
}

// serviceAccountList is a resolution's ServiceAccounts, for status and
// messages: "a, b" in tier order.
func (r agentProfileResolution) serviceAccountList() string {
	names := make([]string, 0, len(r.identities))
	for _, id := range r.identities {
		names = append(names, id.serviceAccount)
	}
	return strings.Join(names, ", ")
}

// malformedTopicGrant returns the first topic grant the CRD's pattern refuses,
// or "".
func malformedTopicGrant(p *agentv1alpha1.AgentProfile) string {
	for _, t := range append(append([]string(nil), p.Spec.Bus.PublishTopics...), p.Spec.Bus.SubscribeTopics...) {
		if !agentProfileTopicRE.MatchString(t) {
			return t
		}
	}
	return ""
}

// foreignPublishTopic returns the first agent-scoped publish topic that is not
// the profile's own, or "".
func foreignPublishTopic(p *agentv1alpha1.AgentProfile) string {
	for _, t := range p.Spec.Bus.PublishTopics {
		if !ownsAgentTopic(p.Name, t) {
			return t
		}
	}
	return ""
}

// ownsAgentTopic reports whether a publish topic is the profile's to write: a
// shared topic, or agent.<profile>.<topic>. The callout applies the same rule
// at parse and at mint. The CRD does not: a root-level CEL rule comparing each
// topic with metadata.name exceeds the API server's rule cost budget, so the
// CRD would not install. An offending profile is admitted and then refused
// here, with a condition.
func ownsAgentTopic(profile, topic string) bool {
	return !strings.HasPrefix(topic, "agent.") || strings.HasPrefix(topic, "agent."+profile+".")
}

// agentProfileMapEntries renders one narrowed map entry per (profile, tier)
// that resolved, in name then tier order, keyed on the ServiceAccount in the
// profile namespace. Refused profiles are left out, never rendered with a
// fault: one bad profile must not fail the map for every other principal.
func agentProfileMapEntries(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) []a2aAuthMapIdentity {
	resolved := resolveAgentProfileIdentities(agent, profiles)
	sorted := append([]agentv1alpha1.AgentProfile(nil), profiles...)
	sort.Slice(sorted, func(i, j int) bool { return sorted[i].Name < sorted[j].Name })

	var out []a2aAuthMapIdentity
	for i := range sorted {
		p := &sorted[i]
		r := resolved[p.Name]
		if r.refused != nil {
			continue
		}
		for _, id := range r.identities {
			entry := a2aAuthMapIdentity{
				ServiceAccount: a2aServiceAccountName(profileNamespaceName(agent), id.serviceAccount),
				User:           agentProfileMapUser(p, id.tier),
				Account:        a2aAccountApp,
				Narrowing:      a2aNarrowingProfile,
				Profile:        p.Name,
				Tier:           id.tier,
			}
			if len(p.Spec.Bus.PublishTopics) > 0 || len(p.Spec.Bus.SubscribeTopics) > 0 {
				entry.Topics = &a2aAuthMapTopics{
					Publish:   append([]string(nil), p.Spec.Bus.PublishTopics...),
					Subscribe: append([]string(nil), p.Spec.Bus.SubscribeTopics...),
				}
			}
			out = append(out, entry)
		}
	}
	return out
}

// isOptionalHermesProfileName reports whether name matches a built-in optional
// Hermes specialist template baked into the platform-agent image (/opt/<name>-template).
// Ordinary AgentProfiles (such as `chat` or custom A2A bus profiles like `auditor`)
// describe A2A bus identities only and do not scaffold a Hermes profile on the
// gateway pod, so creating or deleting them does not mutate KUBE_AGENTS_ENABLED_PROFILES
// or restart the gateway Deployment.
func isOptionalHermesProfileName(name string) bool {
	return name == optionalHermesProfileTSE
}

// enabledAgentProfileNames returns the sorted names of bound, non-terminating
// AgentProfiles whose identity resolution succeeded and whose name matches a
// built-in optional Hermes specialist template (currently `tse`). These are
// passed to the gateway pod via KUBE_AGENTS_ENABLED_PROFILES in `mode: next`
// so the entrypoint scaffolds and syncs their Hermes profile directories.
func enabledAgentProfileNames(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) []string {
	if len(profiles) == 0 {
		return nil
	}
	resolutions := resolveAgentProfileIdentities(agent, profiles)
	var names []string
	for i := range profiles {
		p := &profiles[i]
		if !p.DeletionTimestamp.IsZero() || !isOptionalHermesProfileName(p.Name) {
			continue
		}
		if res, ok := resolutions[p.Name]; ok && res.refused == nil {
			names = append(names, p.Name)
		}
	}
	sort.Strings(names)
	return names
}

// ReservedServiceAccountOverride returns a refusal message when
// spec.security.serviceAccountName names a ServiceAccount the operator creates
// for another of this agent's workloads, or "" when it does not. The broker
// runs as that name with its Workload Identity binding, so a collision would
// hand the other workload (the gateway above all) the broker's cloud identity,
// and two reconcilers would fight over one ServiceAccount. The webhook refuses
// it at admission; the controller refuses it too, before any ServiceAccount is
// written, because the chart ships the webhook off and it fails open.
func ReservedServiceAccountOverride(agent *agentv1alpha1.PlatformAgent) string {
	if agent.Spec.Security == nil || agent.Spec.Security.ServiceAccountName == "" {
		return ""
	}
	sa := agent.Spec.Security.ServiceAccountName
	for _, minted := range operatorServiceAccountNames(agent) {
		if sa == minted {
			return fmt.Sprintf("%q is a ServiceAccount the operator creates for another of this agent's workloads; the broker's identity needs a name of its own", sa)
		}
	}
	return ""
}

// restrictedServiceAccountNames are ServiceAccount names the broker may not
// run as: the names of the cluster's own highest-privilege identities.
var restrictedServiceAccountNames = map[string]bool{
	"cluster-admin": true,
	"system:admin":  true,
}

// RestrictedServiceAccountName reports whether spec.security.serviceAccountName
// may not be name. One rule for both: the webhook refuses such a name at
// admission, and RestrictedServiceAccountOverride parks the reconcile before
// any ServiceAccount is written, as ReservedServiceAccountOverride does. It is
// a name check, not RBAC enforcement.
func RestrictedServiceAccountName(name string) bool {
	return restrictedServiceAccountNames[name]
}

// RestrictedServiceAccountMessage is the refusal for a restricted name, the
// same text from the webhook and the controller.
func RestrictedServiceAccountMessage(name string) string {
	return fmt.Sprintf("binding to privileged service account %q is forbidden", name)
}

// RestrictedServiceAccountOverride returns why spec.security.serviceAccountName
// names a ServiceAccount the broker may not run as (RestrictedServiceAccountName),
// or "" when it does not.
func RestrictedServiceAccountOverride(agent *agentv1alpha1.PlatformAgent) string {
	if agent.Spec.Security == nil || !RestrictedServiceAccountName(agent.Spec.Security.ServiceAccountName) {
		return ""
	}
	return RestrictedServiceAccountMessage(agent.Spec.Security.ServiceAccountName)
}

// operatorServiceAccountNames are the ServiceAccounts the operator mints for its
// own workloads, other than the credential broker's. spec.security.serviceAccountName
// names the broker's identity, and naming one of these instead would put the
// broker (and its cloud binding) on another workload's ServiceAccount;
// ReservedServiceAccountOverride refuses it.
func operatorServiceAccountNames(agent *agentv1alpha1.PlatformAgent) []string {
	// Computed with the override cleared: the broker's own name is the one the
	// caller is checking, and leaving it set would take it out of the list.
	plain := agent.DeepCopy()
	if plain.Spec.Security != nil {
		plain.Spec.Security.ServiceAccountName = ""
	}
	names := []string{}
	for name := range reservedProfileServiceAccounts(plain) {
		if name != agentServiceAccountName(plain) && name != "default" {
			names = append(names, name)
		}
	}
	sort.Strings(names)
	return names
}

// isDispatcherBucketUser reports whether name is one of the dispatcher's
// bucket users, <a2aDispatcherUser>-b<n> for n below a2aDispatcherBuckets.
func isDispatcherBucketUser(name string) bool {
	rest, ok := strings.CutPrefix(name, a2aDispatcherUser+"-b")
	if !ok || rest == "" || (len(rest) > 1 && rest[0] == '0') {
		return false
	}
	n, err := strconv.Atoi(rest)
	return err == nil && n >= 0 && n < a2aDispatcherBuckets
}

// renderableHarness is the harness the worker image runs for a profile that
// names none, and the only one the operator renders workers for: core-agent.
var renderableHarness = agentv1alpha1.AgentProfileHarnessCoreAgent

// agentProfileHarnessRefusal is the refusal for a profile whose harness the
// worker image can't run.
func agentProfileHarnessRefusal(t string) error {
	// renderableHarness is core-agent today, so this can't fire: it guards a
	// future build whose worker image carries no harness.
	if renderableHarness == "" {
		return fmt.Errorf("no harness is available for profile workers: the worker image carries none until another harness is available (spec.harness.type %q)", t)
	}
	return fmt.Errorf("spec.harness.type %q is not a harness this operator renders (supported: %s)", t, renderableHarness)
}

// agentProfileHarnessSupported is whether the operator renders workers for a
// profile's spec.harness.type: absent, meaning the install's default harness,
// or that harness by name, and only when there is one (renderableHarness).
// claude-code, the prototype harness removed from the worker image, is
// refused like any other type the image can't run.
func agentProfileHarnessSupported(t string) bool {
	return renderableHarness != "" && agentProfileEffectiveHarness(t) == renderableHarness
}

// agentProfileEffectiveHarness is the harness a profile's worker runs for
// its spec.harness.type: the type it names, or for none the default the
// worker image runs (renderableHarness). Every decision that follows the
// harness (whether it renders, its persona render and mount) reads it, so
// an unset type and the default named explicitly can't render differently.
func agentProfileEffectiveHarness(t string) string {
	if t == "" {
		return renderableHarness
	}
	return t
}
