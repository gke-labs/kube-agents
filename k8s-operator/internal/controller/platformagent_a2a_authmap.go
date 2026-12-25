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
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The identity-to-permissions map: what the operator renders and the auth
// callout serves.
//
// It is read through an API informer rather than a volume mount, which is why
// the object being a ConfigMap costs nothing. The deployment spec's reason for
// forbidding the mount is kubelet ConfigMap sync to a VOLUME, which lags up to
// a minute — long enough that a workload spawned seconds after its entry lands
// hits an Authorization Violation while holding a perfectly good token. An
// informer sees the write on the watch stream, so the lag is gone and the
// object stays the plain, diffable, non-secret thing it should be.
//
// It holds no secret. Under the callout a principal's credential is a token the
// cluster mints, so the map carries only ServiceAccount names and subject
// lists, and the passwords that remain live where they always did.
//
// It is sharded. One ConfigMap holds at most a2aAuthMapShardByteBudget of map,
// and the identities are cut into as many numbered objects as that takes,
// <agent>-a2a-authmap-0 through -<n-1>; a map that fits is one shard, shard 0
// of 1. Every shard carries the version of the WHOLE map and its own
// shard/shards stamps, in the document and as annotations, and the callout
// serves nothing new until it holds every shard of one version with agreeing
// stamps. The ConfigMap API refuses an object past 1 MiB, and the unsharded
// map crossed it near 640 bound AgentProfiles; from there no profile could
// be onboarded, and no identity could change.

const (
	// a2aAuthMapKey is the ConfigMap key holding the rendered map. The
	// callout reads this key by name.
	a2aAuthMapKey = "identities.json"

	// a2aAuthMapShardByteBudget is the most rendered map one shard's data
	// carries, as the indented JSON the ConfigMap holds. Three quarters of
	// the API server's 1 MiB ConfigMap limit, which bounds the object's
	// data as a whole: the quarter left is for the metadata, the
	// managedFields the apply writes, and the JSON envelope around the
	// identities, none of which this budget counts. At about half a
	// kilobyte per profile entry a shard holds some 1,500 of them.
	a2aAuthMapShardByteBudget = 768 * 1024

	// a2aAuthMapShardEnvelopeBytes is the allowance the partition keeps for
	// the bytes of a shard document that are not identities: the braces,
	// the version, the two stamps and the key names. Measured under 100
	// bytes; rounded up so a stamp growing a digit changes nothing.
	a2aAuthMapShardEnvelopeBytes = 256

	// a2aAuthMapIndent is the indentation step of the rendered document.
	// Indented on purpose: this object is read by people during an incident
	// at least as often as by the callout, and "which grants does the bus
	// think this workload has" should be answerable with kubectl get -o
	// yaml rather than by piping through a formatter. The partition
	// measures each identity at the depth it is rendered at,
	// a2aAuthMapIdentityDepth steps in (inside the document, inside the
	// identities array), so the budget it keeps is the budget on the file.
	a2aAuthMapIndent        = "  "
	a2aAuthMapIdentityDepth = 2

	// a2aAuthMapShardAnnotation and a2aAuthMapShardsAnnotation carry the
	// shard's index and the shard count on the object, as the document
	// carries them inside, so `kubectl get cm` answers "is this set
	// complete" without parsing the payload.
	a2aAuthMapShardAnnotation  = "kubeagents.x-k8s.io/a2a-authmap-shard"
	a2aAuthMapShardsAnnotation = "kubeagents.x-k8s.io/a2a-authmap-shards"

	// a2aAuthMapComponent is the a2aLabels component every identity-map
	// object carries, shard or legacy, which is how the prune finds them
	// whatever their names (deleteA2AAuthMapObjects).
	a2aAuthMapComponent = "authmap"

	// a2aAuthMapVersionLength is how much of the content digest becomes the
	// version. Sixteen hex characters matches the config hash the NATS
	// StatefulSet already rides and is far past collision concerns for a
	// value whose whole job is "did this change".
	a2aAuthMapVersionLength = 16

	// a2aAuthMapVersionAnnotation carries the rendered version on the
	// ConfigMap.
	a2aAuthMapVersionAnnotation = "kubeagents.x-k8s.io/a2a-authmap-version"

	// a2aAuthMapVersionUnknown is what the condition reports when the
	// ConfigMap cannot be read or carries no version. A placeholder rather
	// than an empty string, because a message ending in "serving identity
	// map " reads as a truncated log line rather than as a thing that was
	// looked for and not found.
	a2aAuthMapVersionUnknown = "(unknown)"

	// The shape of a ServiceAccount username as the Kubernetes TokenReview
	// API returns it, and as the callout keys its map on:
	// system:serviceaccount:<namespace>:<name>. Duplicated from the callout
	// (a2a/authcallout/identitymap.go) because the modules cannot import
	// each other; see validateA2AAuthMapIdentities.
	a2aServiceAccountPrefix = "system:serviceaccount:"
	a2aServiceAccountFields = 4
)

// a2aAuthMapName is the stem every shard's name is built from. The callout
// receives it as A2A_AUTHMAP_NAME and appends the index itself, so the two
// sides spell the shard names from one string. It is also the name of the
// single, unsharded object releases before sharding rendered, which the
// reconcile deletes (pruneA2AAuthMapShards) and nothing watches any more.
func a2aAuthMapName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-a2a-authmap"
}

// a2aAuthMapShardName is the ConfigMap holding shard i of the identity map.
func a2aAuthMapShardName(agent *agentv1alpha1.PlatformAgent, i int) string {
	return a2aAuthMapName(agent) + "-" + strconv.Itoa(i)
}

// a2aAuthMapShardNames is every shard's name, in index order: what the
// callout Role's resourceNames lists and what the callout watches.
func a2aAuthMapShardNames(agent *agentv1alpha1.PlatformAgent, shards int) []string {
	names := make([]string, 0, shards)
	for i := 0; i < shards; i++ {
		names = append(names, a2aAuthMapShardName(agent, i))
	}
	return names
}

// The wire shape of the map. This mirrors the types in the a2a module's
// authcallout package, which is the consumer; the two modules cannot import
// each other, so the contract is the JSON and a shared fixture keeps the two
// sides honest (see TestRenderedAuthMapMatchesTheCalloutFixture).
//
// Field names and tags are the contract. Changing one here without changing it
// there produces a callout that refuses the map at startup — noisily, and
// before it serves anything, which is the failure mode to prefer.
type a2aAuthMapGrants struct {
	Publish   []string `json:"publish"`
	Subscribe []string `json:"subscribe"`

	// DenyPublish and DenySubscribe subtract from the allows on their side
	// (#5301), for a principal whose allow is a wildcard with named
	// exceptions. Only the gateway's entry carries them; omitted elsewhere,
	// so adding them changed no other entry's bytes.
	DenyPublish   []string `json:"denyPublish,omitempty"`
	DenySubscribe []string `json:"denySubscribe,omitempty"`
}

type a2aAuthMapIdentity struct {
	ServiceAccount string `json:"serviceAccount"`

	// Audience is set only on an entry for an extra token audience (the
	// agent-api-auth container's, triageWatchersIdentity, or the broker's task
	// credential end reader, brokerTaskEndsIdentity): the callout keys
	// its map on (serviceAccount, audience), and an entry without one
	// matches the bus audience. Omitted elsewhere, so adding it changed no
	// other entry's bytes.
	Audience string `json:"audience,omitempty"`

	User    string           `json:"user"`
	Account string           `json:"account"`
	Grants  a2aAuthMapGrants `json:"grants"`

	// Narrowing is omitted for the ordinary principals, so adding it changed
	// no existing entry's bytes and therefore no existing version. Where it
	// is set, the callout ignores Grants entirely and derives them from the
	// claim it attested — and refuses the map if Grants is not empty. The
	// exception is "dispatcher" (#5381): its Grants are served as written to
	// its control connection, and its per-profile grants are derived.
	Narrowing string `json:"narrowing,omitempty"`

	// Profile and Topics are set only on an AgentProfile's entry, which
	// narrows on "profile": the callout derives the task subjects from
	// Profile and the topic subjects from Topics (written the way the
	// profile writes them, without the a2a.topics. prefix), and the
	// consumer names and inbox from the attested pod. Omitted elsewhere, so
	// adding them changed no other entry's bytes.
	Profile string            `json:"profile,omitempty"`
	Topics  *a2aAuthMapTopics `json:"topics,omitempty"`

	// Tier is the tier a profile entry's pods run at (#3655): one entry, and
	// one ServiceAccount, per tier the profile allows. Omitted elsewhere.
	Tier string `json:"tier,omitempty"`

	// Draining is set only on the dispatcher's entry when it narrows on
	// "dispatcher" (#5381): the profiles it still drains, by name, which have
	// no profile entry for the callout to derive their grants from. Omitted
	// elsewhere.
	Draining []string `json:"draining,omitempty"`
	// NotAfter is set only on the bus migration's per-run principals, at
	// the run's deadline: the callout refuses the entry from then on and
	// caps every JWT it mints for it there. Omitted elsewhere.
	NotAfter *time.Time `json:"notAfter,omitempty"`

	// Held is set only on the dispatcher's entry when it narrows on
	// "dispatcher": the bound profiles the profile hold keeps out of the
	// dispatcher (platformagent_a2a_profile_hold.go). The callout derives a
	// bucket's grants from the profile entries, so it skips these until the
	// hold lifts (#5935). Omitted elsewhere.
	Held []string `json:"held,omitempty"`
}

// a2aAuthMapTopics mirrors the callout's TopicGrants.
type a2aAuthMapTopics struct {
	Publish   []string `json:"publish,omitempty"`
	Subscribe []string `json:"subscribe,omitempty"`
}

type a2aAuthMapDocument struct {
	// Version names the content of the whole map, not of this shard: every
	// shard of one render carries the same one, and the callout serves a
	// set only when they agree.
	Version string `json:"version"`

	// Shard and Shards are the stamps: this document's index and the count
	// it is one of. The callout is told the count (A2A_AUTHMAP_SHARDS) and
	// watches each name, and refuses a document whose stamps disagree with
	// what it was told or with the name it arrived under. Plain ints
	// rather than omitted at zero, so shard 0 of 1 carries the keys too
	// and the schema is one shape (a2aIdentityMapSchema, since schema 5).
	Shard  int `json:"shard"`
	Shards int `json:"shards"`

	Identities []a2aAuthMapIdentity `json:"identities"`
}

// renderA2AAuthMap builds the map document and its version.
//
// The version is a digest of the identities alone, computed before it is
// stamped in, so it names the content rather than itself. It is what
// BusCredentialsReady is asserted against: the operator knows which version it
// rendered, the callout reports which version it is serving, and the condition
// is the two agreeing. Without a version the ordering question — "is the
// callout serving the entry this workload is about to need?" — has no
// answerable form, and the alternative is the race the spec set out to remove.
//
// profiles are the AgentProfiles bound to this agent. Their entries follow the
// PlatformAgent's own, in name order, and a profile the operator refuses is
// left out rather than failing the render (agentProfileMapEntries).
func renderA2AAuthMap(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) (a2aAuthMapDocument, error) {
	return renderA2AAuthMapDraining(agent, profiles, nil)
}

// renderA2AAuthMapDraining is renderA2AAuthMap with the profiles still
// draining (drainingDispatchProfiles): the dispatcher keeps their names, so
// their .supervisor and stop-record grants, and none of their durables.
func renderA2AAuthMapDraining(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, draining []a2aDispatchProfile) (a2aAuthMapDocument, error) {
	return renderA2AAuthMapHeld(agent, profiles, profiles, draining, nil)
}

// renderA2AAuthMapHeld is renderA2AAuthMapDraining with the dispatcher's
// grant built from dispatchable alone, and with extra, the entries read from
// state outside the PlatformAgent (the cap bucket's raise run,
// capRaiseIdentities), after the agent's own.
func renderA2AAuthMapHeld(agent *agentv1alpha1.PlatformAgent, profiles, dispatchable []agentv1alpha1.AgentProfile, draining []a2aDispatchProfile, extra []a2aIdentity) (a2aAuthMapDocument, error) {
	identities := make([]a2aAuthMapIdentity, 0)
	ids := append(mappedIdentities(agent), extra...)
	if busMigrationFreezeActive(agent) {
		// The write freeze: the migration's principals and the run's
		// sentinel, and nothing else, so no other workload authenticates
		// (busMigrationFrozenIdentities). No profiles, no dispatcher, and
		// no gateway token entry.
		ids, profiles = busMigrationFrozenIdentities(agent), nil
	}
	gatewayDenyProfiles, _ := dispatcherGrantNames(agent, profiles, draining)
	profileEntries := len(agentProfileMapEntries(agent, profiles)) > 0
	sessionView := a2aSessionClusterViewEnabled(agent)
	if profileEntries && !sessionView {
		// The task credential end reader's own entry, beside the broker's,
		// on the broker's ServiceAccount and its own audience.
		if id, ok := brokerTaskEndsIdentityFor(agent, agent.Namespace); ok {
			ids = append(ids, id)
		}
	}
	for _, id := range ids {
		id = withBrokerTaskEnds(id, profileEntries && sessionView)
		if id.user == a2aGatewayUser {
			// nats.conf's per-profile supervisor deny, from the same
			// names (gatewayCalloutEntry).
			id = withGatewayProfileDeny(id, gatewayDenyProfiles)
		}
		identities = append(identities, a2aAuthMapIdentity{
			ServiceAccount: id.serviceAccount,
			Audience:       id.audience,
			User:           id.user,
			Account:        id.account,
			Grants: a2aAuthMapGrants{
				Publish:       id.publish,
				Subscribe:     id.subscribe,
				DenyPublish:   id.denyPublish,
				DenySubscribe: id.denySubscribe,
			},
			Narrowing: id.narrowing,
			NotAfter:  id.notAfter,
		})
	}
	identities = append(identities, agentProfileMapEntries(agent, profiles)...)
	// The dispatcher, unless it is switched off. Its grants name each
	// durable the operator creates, so it is built here, from the same
	// profiles (platformagent_a2a_dispatcher.go). Past the ceiling one shard
	// can carry it is left out, and the operator runs no dispatcher
	// (a2aDispatcherCeiling, gke-labs/kube-agents#5381). A bus migration's
	// freeze admits only its own principals, so it is left out then too.
	if a2aDispatcherEnabled() && !busMigrationFreezeActive(agent) {
		_, over, err := a2aDispatcherCeiling(agent, dispatchable, draining)
		if err != nil {
			return a2aAuthMapDocument{}, err
		}
		if !over {
			// Bucketed or not (dispatcherMapEntry); unbucketed, it is
			// a2aDispatcherMapEntry's entry, which the ceiling measured.
			identities = append(identities, dispatcherMapEntry(agent, dispatchable, draining, a2aHeldProfileNames(identities, dispatchable)))
		}
	}
	if a2aCuratorEnabled() {
		for i := range identities {
			if identities[i].User == a2aAgentBusUser {
				identities[i].Grants.Publish = append(identities[i].Grants.Publish, a2aCuratorOutcomesSubject, a2aMemoryQuerySubject)
				identities[i].Grants.Subscribe = append(identities[i].Grants.Subscribe, a2aMemoryReplyAgentSubjects)
				break
			}
		}
		id := curatorIdentity(agent, agent.Namespace)
		identities = append(identities, a2aAuthMapIdentity{
			ServiceAccount: id.serviceAccount,
			User:           id.user,
			Account:        id.account,
			Grants:         a2aAuthMapGrants{Publish: id.publish, Subscribe: id.subscribe},
		})
	}

	// Refuse here what the callout would refuse there.
	//
	// Without this the operator is the one component that cannot tell it
	// failed. The callout rejects a bad map at parse and KEEPS SERVING THE
	// PREVIOUS ONE — deliberately, so a bad edit does not black out the bus —
	// and its readiness probe stays green because it is still serving
	// something. The Deployment therefore stays fully Ready, and
	// setBusCredentialsReady, which reads replica counts, sets
	// BusCredentialsReady=True with the version THIS reconcile rendered. The
	// operator then reports it is serving a map the callout threw away, and
	// keeps reporting it, for as long as the bad entry is in the CRD. Every
	// other identity change queued behind it is silently dropped too, because
	// the callout refuses the map whole.
	//
	// So the invariant is enforced at both ends. The callout's copy is the
	// enforcement point and cannot be removed; this one exists so the failure
	// surfaces as a reconcile error naming the offending entry, at the moment
	// it is introduced, instead of as a condition that quietly lies.
	if err := validateA2AAuthMapIdentities(identities, a2aDrainingNameExclusions(agent)...); err != nil {
		return a2aAuthMapDocument{}, err
	}

	// Digest the identities in render order. a2aIdentities() is a fixed
	// slice rather than a map, so the same inputs always produce the same
	// bytes and an unchanged deployment never churns the version.
	body, err := encodeA2AJSON(identities, "")
	if err != nil {
		return a2aAuthMapDocument{}, fmt.Errorf("digesting the identity map: %w", err)
	}
	sum := sha256.Sum256(body)

	// The whole map in one document: shard 0 of 1 until
	// shardA2AAuthMap cuts it.
	return a2aAuthMapDocument{
		Version:    hex.EncodeToString(sum[:])[:a2aAuthMapVersionLength],
		Shard:      0,
		Shards:     1,
		Identities: identities,
	}, nil
}

// shardA2AAuthMap cuts the whole map into the documents the ConfigMaps carry:
// identities in render order, each shard filled to a2aAuthMapShardByteBudget
// and no further, every shard stamped with its index and the count and
// carrying the whole map's version. Always at least one shard, and an identity
// larger than the budget on its own is still rendered, alone in its shard,
// rather than dropped: the budget keeps a shard under the API server's limit,
// and the limit is what refuses an object that cannot be kept under it.
//
// Greedy and in order, so the same identities always cut the same way and an
// unchanged map never moves an entry between shards.
func shardA2AAuthMap(doc a2aAuthMapDocument) ([]a2aAuthMapDocument, error) {
	entryBytes := a2aAuthMapEntryBytes

	var cuts [][]a2aAuthMapIdentity
	var current []a2aAuthMapIdentity
	used := a2aAuthMapShardEnvelopeBytes
	for _, id := range doc.Identities {
		size, err := entryBytes(id)
		if err != nil {
			return nil, fmt.Errorf("measuring identity %q for the shard budget: %w", id.User, err)
		}
		if len(current) > 0 && used+size > a2aAuthMapShardByteBudget {
			cuts = append(cuts, current)
			current = nil
			used = a2aAuthMapShardEnvelopeBytes
		}
		current = append(current, id)
		used += size
	}
	cuts = append(cuts, current)

	shards := make([]a2aAuthMapDocument, 0, len(cuts))
	for i, ids := range cuts {
		if ids == nil {
			ids = make([]a2aAuthMapIdentity, 0)
		}
		shards = append(shards, a2aAuthMapDocument{
			Version:    doc.Version,
			Shard:      i,
			Shards:     len(cuts),
			Identities: ids,
		})
	}
	return shards, nil
}

// buildA2AAuthMapConfigMaps renders the map into the shards the callout
// watches, in index order, and returns the version it rendered.
// a2aAuthMapEntryBytes is the bytes one identity adds to a shard's body: its
// indented encoding at the depth it is rendered, the indent before its first
// line, and the separator after it. The shard partition and the dispatcher's
// ceiling (a2aDispatcherCeiling) measure with it.
func a2aAuthMapEntryBytes(id a2aAuthMapIdentity) (int, error) {
	prefix := strings.Repeat(a2aAuthMapIndent, a2aAuthMapIdentityDepth)
	body, err := encodeA2AJSONPrefixed(id, prefix, a2aAuthMapIndent)
	if err != nil {
		return 0, err
	}
	return len(prefix) + len(body) + len(",\n"), nil
}

func buildA2AAuthMapConfigMaps(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, draining []a2aDispatchProfile) ([]*corev1.ConfigMap, string, error) {
	return buildA2AAuthMapConfigMapsHeld(agent, profiles, profiles, draining, nil)
}

// buildA2AAuthMapConfigMapsHeld is buildA2AAuthMapConfigMaps with the
// dispatcher's grant built from dispatchable, the profiles every bus server
// has loaded (a2aDispatchableProfiles), while every bound profile keeps its
// own identities, and with extra as renderA2AAuthMapHeld takes it.
func buildA2AAuthMapConfigMapsHeld(agent *agentv1alpha1.PlatformAgent, profiles, dispatchable []agentv1alpha1.AgentProfile, draining []a2aDispatchProfile, extra []a2aIdentity) ([]*corev1.ConfigMap, string, error) {
	doc, err := renderA2AAuthMapHeld(agent, profiles, dispatchable, draining, extra)
	if err != nil {
		return nil, "", err
	}
	shards, err := shardA2AAuthMap(doc)
	if err != nil {
		return nil, "", fmt.Errorf("sharding the identity map: %w", err)
	}

	cms := make([]*corev1.ConfigMap, 0, len(shards))
	for _, shard := range shards {
		body, err := encodeA2AJSON(shard, a2aAuthMapIndent)
		if err != nil {
			return nil, "", fmt.Errorf("rendering identity map shard %d: %w", shard.Shard, err)
		}
		cms = append(cms, &corev1.ConfigMap{
			TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
			ObjectMeta: metav1.ObjectMeta{
				Name:      a2aAuthMapShardName(agent, shard.Shard),
				Namespace: agent.Namespace,
				Labels:    a2aLabels(agent, a2aAuthMapComponent),
				Annotations: map[string]string{
					// The version and the stamps on the object as well as
					// inside it, so an operator can compare what was
					// rendered against what the callout reports without
					// parsing the payload.
					a2aAuthMapVersionAnnotation: shard.Version,
					a2aAuthMapShardAnnotation:   strconv.Itoa(shard.Shard),
					a2aAuthMapShardsAnnotation:  strconv.Itoa(shard.Shards),
				},
			},
			Data: map[string]string{a2aAuthMapKey: string(body) + "\n"},
		})
	}
	return cms, doc.Version, nil
}

// encodeA2AJSON marshals with HTML escaping off and no trailing newline.
//
// Go's default encoder rewrites the three HTML-significant characters as
// numeric escapes, and one of them is the NATS wildcard. Nearly every subject
// in this map ends in that wildcard, so the default turns the one object an
// operator reads during an incident into a wall of escapes — valid JSON that
// decodes correctly and cannot be skimmed. Escaping also has to be off for the
// digest, or the version would depend on an encoder setting rather than on the
// grants.
func encodeA2AJSON(v any, indent string) ([]byte, error) {
	return encodeA2AJSONPrefixed(v, "", indent)
}

// encodeA2AJSONPrefixed is encodeA2AJSON with every line after the first
// prefixed, which is how an element inside an indented array is laid out; the
// shard partition measures identities with it.
func encodeA2AJSONPrefixed(v any, prefix, indent string) ([]byte, error) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if indent != "" || prefix != "" {
		enc.SetIndent(prefix, indent)
	}
	if err := enc.Encode(v); err != nil {
		return nil, err
	}
	// Encode appends a newline; the callers that need one add it where the
	// value is used, so strip it here to keep the digest and the file body
	// deciding their own trailing bytes.
	return bytes.TrimRight(buf.Bytes(), "\n"), nil
}

// validateA2AAuthMapIdentities is the operator's copy of the callout's
// ParseIdentityMap checks (a2a/authcallout/identitymap.go, Identity.validate
// and IdentityMap.validate). The two modules cannot import each other, so this
// is a duplicate by necessity; TestTheRenderedMapSatisfiesTheCalloutsOwnRules
// and the shared fixture are what keep it from drifting.
//
// Each rule is the callout's, with the callout's reason:
//
//   - An empty map would refuse every connection on a callout that reports
//     itself perfectly healthy.
//   - A narrowed entry MUST carry no grants, except a `dispatcher` entry,
//     whose grants are its control connection's and must be non-empty on
//     both sides (#5381). If any other could carry both, one map
//     edit -- or one code path that forgot to narrow -- would hand every
//     session pod whatever was written there, which is the shared `worker`
//     credential reborn. This is the rule most likely to be tripped by an
//     ordinary-looking edit to sessionIdentity, and the reason this function
//     exists.
//   - A non-narrowed entry MUST carry grants on BOTH sides. An empty allow
//     list is nats-server's spelling of "unrestricted", not of "nothing", and
//     the two sides are decided separately, so an entry that lost just its
//     publish list is a principal that may publish to every subject on the bus
//     while its subscribes stay correctly narrow. That is the hardest failure
//     in this system to read from the outside, because the connection behaves
//     normally in every other respect.
//   - The account becomes the audience of the user JWT the callout signs, so
//     it decides which account a connection lands in. Only APP, TRUSTED and
//     CONSOLE are mintable, a narrowed entry only into APP (a `dispatcher` entry
//     only into TRUSTED); SYS above all is not.
//   - Duplicate (ServiceAccount, audience) keys make the grant set a function of map order,
//     and duplicate users re-create the shared-credential problem and collide
//     on each other's inbox prefix.
//
// principals are the names a draining profile may not take
// (a2aDrainingNameExclusions).
func validateA2AAuthMapIdentities(identities []a2aAuthMapIdentity, principals ...string) error {
	if len(identities) == 0 {
		return fmt.Errorf("the rendered identity map serves no identities; the callout would refuse it and every bus connection with it")
	}
	// Keyed on (ServiceAccount, audience), as the callout keys its map: one
	// ServiceAccount may hold an entry for the bus audience and one for each
	// extra audience.
	type saAudience struct{ serviceAccount, audience string }
	seenSA := make(map[saAudience]bool, len(identities))
	seenUser := make(map[string]bool, len(identities))
	for i, id := range identities {
		if !strings.HasPrefix(id.ServiceAccount, a2aServiceAccountPrefix) ||
			len(strings.Split(id.ServiceAccount, ":")) != a2aServiceAccountFields {
			return fmt.Errorf("identity %d: serviceAccount %q is not %s<namespace>:<name>", i, id.ServiceAccount, a2aServiceAccountPrefix)
		}
		if id.User == "" {
			return fmt.Errorf("identity %d: serviceAccount %q has no user", i, id.ServiceAccount)
		}
		// The callout's rule: the user becomes the _INBOX.<user>.> prefix,
		// so it is one lowercase DNS-1123 label.
		if !isDNS1123LabelToken(id.User) {
			return fmt.Errorf("identity %d: user %q must be a single lowercase DNS-1123 label, because it becomes the _INBOX.<user>.> prefix", i, id.User)
		}
		if id.Account != a2aAccountApp && id.Account != a2aAccountControl && id.Account != a2aAccountConsole {
			return fmt.Errorf("identity %d: user %q names account %q, which the callout will not mint into (allowed: [%s %s %s])", i, id.User, id.Account, a2aAccountControl, a2aAccountApp, a2aAccountConsole)
		}
		if id.Narrowing == a2aNarrowingDispatcher {
			if id.Account != a2aAccountControl {
				return fmt.Errorf("identity %d: user %q narrows on %q and must land in account %q, not %q", i, id.User, id.Narrowing, a2aAccountControl, id.Account)
			}
		} else if id.Narrowing != "" && id.Account != a2aAccountApp {
			return fmt.Errorf("identity %d: user %q narrows on %q and must land in account %q, not %q", i, id.User, id.Narrowing, a2aAccountApp, id.Account)
		}
		if id.Narrowing != a2aNarrowingDispatcher && len(id.Held) > 0 {
			return fmt.Errorf("identity %d: user %q lists held profiles but narrows on %q; only %q reads them", i, id.User, id.Narrowing, a2aNarrowingDispatcher)
		}
		if id.Narrowing != a2aNarrowingDispatcher && len(id.Draining) > 0 {
			return fmt.Errorf("identity %d: user %q lists draining profiles but narrows on %q; only %q reads them", i, id.User, id.Narrowing, a2aNarrowingDispatcher)
		}
		// A deny counts as a grant: a narrowed entry carries none of
		// either kind, so one map edit can't hand every session a
		// deny-shaped grant (the callout's Grants.hasAny).
		hasDeny := len(id.Grants.DenyPublish) > 0 || len(id.Grants.DenySubscribe) > 0
		hasGrants := len(id.Grants.Publish) > 0 || len(id.Grants.Subscribe) > 0 || hasDeny
		if id.NotAfter != nil && id.Narrowing != "" {
			return fmt.Errorf("identity %d: user %q carries notAfter but narrows on %q; only an entry that names its grants expires that way", i, id.User, id.Narrowing)
		}
		if id.Narrowing != a2aNarrowingProfile && (id.Profile != "" || id.Topics != nil) {
			return fmt.Errorf("identity %d: user %q carries profile or topics but narrows on %q; only %q reads them", i, id.User, id.Narrowing, a2aNarrowingProfile)
		}
		switch id.Narrowing {
		case "":
			// Per side, because nats-server is per side. An empty allow
			// list is its spelling of "unrestricted", not of "nothing",
			// so a render that dropped one side would hand this
			// principal the whole subject space on that side while the
			// other stayed correctly narrow. The callout refuses this
			// (ParseIdentityMap, and again at the mint); refusing it
			// here too is what keeps the two ends from disagreeing,
			// which is the whole point of this function.
			if len(id.Grants.Publish) == 0 || len(id.Grants.Subscribe) == 0 {
				return fmt.Errorf("identity %d: user %q has %d publish and %d subscribe grants and does not narrow; an empty side is minted as unrestricted on that side, not as closed",
					i, id.User, len(id.Grants.Publish), len(id.Grants.Subscribe))
			}
		case a2aNarrowingPod:
			if hasGrants {
				return fmt.Errorf("identity %d: user %q narrows on %q, so its grants are derived from the attested claim and the map must carry none; it carries %d publish, %d subscribe, %d publish-deny and %d subscribe-deny",
					i, id.User, id.Narrowing, len(id.Grants.Publish), len(id.Grants.Subscribe), len(id.Grants.DenyPublish), len(id.Grants.DenySubscribe))
			}
		case a2aNarrowingProfile:
			if hasGrants {
				return fmt.Errorf("identity %d: user %q narrows on %q, so its grants are derived from the profile and the attested pod and the map must carry none; it carries %d publish, %d subscribe, %d publish-deny and %d subscribe-deny",
					i, id.User, id.Narrowing, len(id.Grants.Publish), len(id.Grants.Subscribe), len(id.Grants.DenyPublish), len(id.Grants.DenySubscribe))
			}
			if !isDNS1123LabelToken(id.Profile) {
				return fmt.Errorf("identity %d: user %q narrows on %q but names profile %q, which is not a dot-free DNS-1123 label", i, id.User, id.Narrowing, id.Profile)
			}
			if id.Topics != nil {
				for _, t := range append(append([]string(nil), id.Topics.Publish...), id.Topics.Subscribe...) {
					if !agentProfileTopicRE.MatchString(t) {
						return fmt.Errorf("identity %d: user %q: topic grant %q is not shared.{topic} or agent.{agent}.{topic}", i, id.User, t)
					}
				}
				for _, t := range id.Topics.Publish {
					if !ownsAgentTopic(id.Profile, t) {
						return fmt.Errorf("identity %d: user %q may not publish %q: an agent-scoped topic has one writer, the agent it names", i, id.User, t)
					}
				}
			}
		case a2aNarrowingDispatcher:
			// The entry's grants are its control connection's, served as
			// written, so both sides must be non-empty (the "" case's rule).
			// Its per-profile grants are the callout's to derive.
			if len(id.Grants.Publish) == 0 || len(id.Grants.Subscribe) == 0 {
				return fmt.Errorf("identity %d: user %q has %d publish and %d subscribe grants; an empty side is minted as unrestricted on that side, not as closed",
					i, id.User, len(id.Grants.Publish), len(id.Grants.Subscribe))
			}
			if hasDeny {
				return fmt.Errorf("identity %d: user %q narrows on %q and may not carry deny lists", i, id.User, id.Narrowing)
			}
			seenDraining := map[string]bool{}
			for _, p := range id.Draining {
				// a2aCanDrainAs alone, the one predicate drainingDispatchProfiles
				// also applies, so a name carried into draining is never
				// refused here (#5553, rounds 1-3). A profile entry's user
				// (profile-<p>-<t>) isn't an addressee, so a draining
				// profile that happens to share one collides with nothing,
				// and the callout doesn't check it either.
				if !isDNS1123LabelToken(p) || seenDraining[p] || !a2aCanDrainAs(p, principals) {
					return fmt.Errorf("identity %d: user %q lists draining profile %q, which is not a dot-free DNS-1123 label, is listed twice, or is a reserved addressee, a principal's or map user's name, or a dispatcher bucket user", i, id.User, p)
				}
				seenDraining[p] = true
			}
			// The callout's checks on held names (validateDispatcherEntry):
			// one subject token each, none twice.
			seenHeld := map[string]bool{}
			for _, p := range id.Held {
				if !isDNS1123LabelToken(p) || seenHeld[p] {
					return fmt.Errorf("identity %d: user %q lists held profile %q, which is not a dot-free DNS-1123 label, or is listed twice", i, id.User, p)
				}
				seenHeld[p] = true
			}
		default:
			return fmt.Errorf("identity %d: user %q names narrowing %q, which the callout does not implement", i, id.User, id.Narrowing)
		}
		// The callout's rules on an extra audience's entry
		// (Identity.validate): unpadded, and narrowing on nothing, since
		// narrowing derives the user from the pod or the task, which the
		// pod's bus-audience entry already does.
		if id.Audience != "" {
			if strings.TrimSpace(id.Audience) != id.Audience {
				return fmt.Errorf("identity %d: serviceAccount %q names audience %q, which is padded", i, id.ServiceAccount, id.Audience)
			}
			if id.Narrowing != "" {
				return fmt.Errorf("identity %d: serviceAccount %q names audience %q and narrowing %q; an extra audience's entry narrows on nothing", i, id.ServiceAccount, id.Audience, id.Narrowing)
			}
		}
		key := saAudience{id.ServiceAccount, id.Audience}
		if seenSA[key] {
			if id.Audience != "" {
				return fmt.Errorf("identity %d: duplicate serviceAccount %q for audience %q", i, id.ServiceAccount, id.Audience)
			}
			return fmt.Errorf("identity %d: duplicate serviceAccount %q", i, id.ServiceAccount)
		}
		if seenUser[id.User] {
			return fmt.Errorf("identity %d: duplicate user %q", i, id.User)
		}
		seenSA[key] = true
		seenUser[id.User] = true
	}
	// The callout's set rules for the dispatcher's entry: one per map, and
	// its bucket users (<user>-b<n>) are names no entry or profile may hold.
	dispatchers := 0
	for i, id := range identities {
		if id.Narrowing != a2aNarrowingDispatcher {
			continue
		}
		if dispatchers++; dispatchers > 1 {
			return fmt.Errorf("identity %d: a second entry narrows on %q", i, a2aNarrowingDispatcher)
		}
		for b := 0; b < a2aDispatcherBuckets; b++ {
			u := fmt.Sprintf("%s-b%d", id.User, b)
			if !isDNS1123LabelToken(u) {
				return fmt.Errorf("identity %d: user %q is too long for its bucket user %q", i, id.User, u)
			}
			for j, other := range identities {
				if other.User == u || (other.Narrowing == a2aNarrowingProfile && other.Profile == u) {
					return fmt.Errorf("identity %d: %q is dispatcher %q's bucket user", j, u, id.User)
				}
			}
		}
	}
	return nil
}
