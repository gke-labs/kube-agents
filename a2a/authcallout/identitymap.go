// Package authcallout implements the NATS auth callout service the deployment
// spec specifies: it validates a client's Kubernetes ServiceAccount token
// against the cluster and answers with the account and permission set that
// identity is mapped to.
//
// The property it exists to preserve is the deployment spec's, unchanged: the
// bus decides who may say what before a message is read. What changes is where
// the permission set comes from. Statically rendered users put one password per
// role in a Secret, so every workload sharing a role shares a credential and
// the grant list can only be as fine as the roles someone thought to write. The
// callout resolves an identity the cluster already issues and vouches for, so
// the grant list can be as fine as the identities are.
//
// The agents never read the map. The constrained party does not see its own
// ceiling; it just hits it.
package authcallout

import (
	"encoding/json"
	"fmt"
	"slices"
	"sort"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// AccountControl and AccountApp are the two NATS accounts the callout will
// issue a user into: control-plane writers in TRUSTED and runtime workloads in
// APP. Session and profile workers' narrowed identities are minted only into
// AccountApp, and the dispatcher's (NarrowingDispatcher) only into
// AccountControl.
const (
	AccountControl = "TRUSTED"
	AccountApp     = "APP"
)

// mintableAccounts is every NATS account the callout will issue a user into.
//
// Anything outside this list - $SYS above all - is refused at parse time.
var mintableAccounts = []string{AccountControl, AccountApp}

const (
	// ServiceAccountPrefix is how the Kubernetes TokenReview API spells a
	// ServiceAccount in the username it returns:
	// system:serviceaccount:<namespace>:<name>. Entries are keyed by that
	// exact string so the lookup compares against what the API server said
	// rather than against something reassembled from parts.
	ServiceAccountPrefix = "system:serviceaccount:"

	// serviceAccountFields is the token count of a well-formed
	// ServiceAccount username once split on ":" — system, serviceaccount,
	// namespace, name.
	serviceAccountFields = 4
)

// Grants is one identity's subject permissions. The lists are exact rather
// than namespace wildcards wherever the deployment spec requires it.
//
// Deny-by-default holds per side and only while that side has entries in it: a
// subject absent from a NON-EMPTY list is refused by the server, but a side
// with no entries at all is read by nats-server as "unrestricted" rather than
// as "nothing", and the two sides are independent. So an entry granting one
// subscribe and no publishes is a client that may publish anywhere. Neither
// list may be empty; validate refuses that, and Service.authorize refuses it
// again at the mint for grant sets that never came from a map.
type Grants struct {
	Publish   []string `json:"publish"`
	Subscribe []string `json:"subscribe"`
	// DenyPublish and DenySubscribe subtract from the allows on their side:
	// the server enforces a subject only if an allow matches it and no deny
	// does. They only narrow. An entry still needs a non-empty allow on both
	// sides (validate), so a deny never stands for "everything but", and an
	// entry whose grants are derived (a narrowed one) carries none.
	DenyPublish   []string `json:"denyPublish,omitempty"`
	DenySubscribe []string `json:"denySubscribe,omitempty"`
	// AllowResponses lets the user answer requests it received: the server
	// lets it publish to each request's reply subject, at most MaxMsgs
	// times and within ExpiresSeconds, and nowhere else it isn't granted.
	// That is how a service in APP answers a request imported from another
	// account, whose reply subject the server mints (_R_.<random>) and no
	// publish allow can name in advance. Only an un-narrowed entry in APP
	// may carry it, with MaxMsgs exactly 1 and a short expiry (validate).
	AllowResponses *ResponseGrant `json:"allowResponses,omitempty"`
}

// ResponseGrant is an entry's allow-responses permission (Grants.AllowResponses).
type ResponseGrant struct {
	MaxMsgs        int `json:"maxMsgs"`
	ExpiresSeconds int `json:"expiresSeconds"`
}

// MaxResponseExpirySeconds caps ResponseGrant.ExpiresSeconds: a reply
// permission that outlives the request it answers is a publish grant on a
// subject the requester may have moved on from.
const MaxResponseExpirySeconds = 60

// hasAny reports whether g names any subject, allow or deny, or a response
// permission.
func (g Grants) hasAny() bool {
	return len(g.Publish) > 0 || len(g.Subscribe) > 0 || len(g.DenyPublish) > 0 || len(g.DenySubscribe) > 0 ||
		g.AllowResponses != nil
}

// Identity is one entry in the map: a Kubernetes ServiceAccount, the NATS user
// it authenticates as, and what that user may do.
type Identity struct {
	// ServiceAccount is the full TokenReview username this entry matches.
	ServiceAccount string `json:"serviceAccount"`

	// User is the NATS user name issued for this identity. It is not
	// decoration: the grant lists carry a per-user inbox prefix
	// (_INBOX.<user>.>), and a client must set a matching custom inbox
	// prefix or every reply it waits on times out. The operator renders
	// this name and the client's own copy of it from one source for that
	// reason.
	User string `json:"user"`

	// Account is the NATS account the issued user lands in. The account is
	// the tenant boundary and the blast-radius container.
	Account string `json:"account"`

	Grants Grants `json:"grants"`

	// Narrowing, when set, means this entry's grants are not in the map at
	// all: they are derived at mint time from a claim the API server
	// attested about the particular workload connecting: NarrowingPod or
	// NarrowingProfile. Such an entry MUST carry no
	// grants, and the map is refused if it does — see session.go for why an
	// entry that could hold real grants AND be narrowed is one skipped code
	// path away from handing every session everything. NarrowingDispatcher
	// is the exception: its grants are its control connection's and are
	// required on both sides, and only its bucket connections' per-profile
	// grants are derived (dispatcher_narrowing.go).
	Narrowing string `json:"narrowing,omitempty"`

	// Profile is the AgentProfile a NarrowingProfile entry executes for: the
	// addressee token on the task subjects its pods publish. Set only with
	// that narrowing.
	Profile string `json:"profile,omitempty"`

	// Topics are a NarrowingProfile entry's blackboard grants in the
	// profile's own spelling; the callout composes the subjects (see
	// profile_narrowing.go). Set only with that narrowing.
	Topics *TopicGrants `json:"topics,omitempty"`

	// Tier is the tier a NarrowingProfile entry's pods run at (#3655): the
	// operator renders one ServiceAccount and one entry per (profile, tier),
	// so a pod's tier is its identity's. Set only with that narrowing.
	// Optional while an operator from before per-tier identities can still
	// render the map; when set it must be a known tier.
	Tier string `json:"tier,omitempty"`

	// Draining names the profiles a NarrowingDispatcher entry still holds
	// grants for after they left the map: removed or refused profiles whose
	// tasks are still being drained. They have no profile entry to derive
	// from, so the operator lists them here, by name only. A draining
	// profile has no durables left, so a tier would select nothing. Set only
	// with that narrowing.
	Draining []string `json:"draining,omitempty"`
	// NotAfter, when set, is the instant this entry stops authenticating
	// anything, and every JWT minted from it expires by then: the server
	// closes a connection when its JWT expires, so a connection made just
	// before NotAfter does not outlive it. The operator sets it on the bus
	// migration's per-run principals at the run's deadline, so a run that
	// overstays it, or an operator that never removes the entry, leaves no
	// working credential behind. Only on an entry that names its grants: a
	// narrowed entry's lifetime is its pod's and its task credential's.
	NotAfter *time.Time `json:"notAfter,omitempty"`

	// Held names the profiles a NarrowingDispatcher entry must not be
	// granted yet: bound, with their own entries in the map, but held until
	// every bus server has loaded their config (the operator's profile hold,
	// #5580). A bucket's grants are derived from the profile entries, so
	// without this a held profile's bucket would be granted its subjects
	// before the hold lifts (#5935). Set only with that narrowing.
	Held []string `json:"held,omitempty"`
}

// IdentityMap is what the operator renders and the callout serves. Version is
// the operator's content hash of the entries; the callout reports the version
// it is serving so "the map says X" is checkable against the running system
// rather than against the rendered object.
//
// The operator cuts a map into numbered ConfigMaps when it would not fit one
// (the API server refuses an object past 1 MiB), so a parsed document is one
// shard: Shard of Shards, carrying the version of the whole map. The callout
// is told the count and watches each name, and AssembleIdentityMap joins the
// shards of one version back into the map it serves. A map that fits is shard
// 0 of 1.
type IdentityMap struct {
	Version    string     `json:"version"`
	Shard      int        `json:"shard"`
	Shards     int        `json:"shards"`
	Identities []Identity `json:"identities"`

	// users is the set of names Users returns, built by ParseIdentityMap.
	// It lives on the map rather than beside it so the Store's one pointer
	// swap installs the map and its reserved names together: a connection
	// that resolved its identity against this map is checked against this
	// map's users, never an older map's (see Service.reservedAs).
	users map[string]struct{}
}

// ParseIdentityMap decodes a rendered map and rejects one it cannot serve
// safely. Rejecting here rather than at lookup time is deliberate: a malformed
// entry that surfaces only when its identity happens to connect is a refusal
// for one legitimate workload at an arbitrary later moment, which is the
// failure mode the BusCredentialsReady ordering exists to prevent.
func ParseIdentityMap(raw []byte) (*IdentityMap, error) {
	var m IdentityMap
	dec := json.NewDecoder(strings.NewReader(string(raw)))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&m); err != nil {
		return nil, fmt.Errorf("decoding identity map: %w", err)
	}
	if err := m.validate(); err != nil {
		return nil, err
	}
	m.users = servedUsers(&m)
	return &m, nil
}

func (m *IdentityMap) validate() error {
	if m.Version == "" {
		return fmt.Errorf("identity map has no version")
	}
	// The stamps. A document from before sharding carries none, which
	// decodes as 0 of 0 and is accepted here as a whole map; whether the
	// store takes it depends on how many shards it was told to expect
	// (Store.UpdateShard). A stamped document names its place in a count.
	if m.Shard < 0 || m.Shards < 0 || (m.Shards == 0 && m.Shard != 0) || (m.Shards > 0 && m.Shard >= m.Shards) {
		return fmt.Errorf("identity map is stamped shard %d of %d, which is not a place in a count", m.Shard, m.Shards)
	}
	// An empty map is never intentional. The operator always renders at
	// least the provisioner and the session principal, so zero entries
	// means the render
	// produced nothing — and serving it would refuse every
	// connection on a callout that reports itself perfectly healthy. Refuse
	// it here so the previous map keeps serving and the reason is logged.
	// A shard is never empty either: the operator cuts by size and puts at
	// least one identity in each.
	if len(m.Identities) == 0 {
		return fmt.Errorf("identity map serves no identities; every connection would be refused")
	}
	return validateIdentities(m.Identities)
}

// validateIdentities checks every entry and the set: once per shard at parse,
// and once more over the joined shards at assembly, since two shards can each
// be sound and still name one ServiceAccount between them.
func validateIdentities(identities []Identity) error {
	seenSA := make(map[string]bool, len(identities))
	seenUser := make(map[string]bool, len(identities))
	for i, id := range identities {
		if err := id.validate(); err != nil {
			return fmt.Errorf("identity %d: %w", i, err)
		}
		// Two entries for one ServiceAccount would make the grant set a
		// function of map order, and two ServiceAccounts sharing a NATS
		// user would silently re-create the shared-credential problem
		// the callout exists to end — the second one also collides on
		// the first one's inbox prefix.
		if seenSA[id.ServiceAccount] {
			return fmt.Errorf("identity %d: duplicate serviceAccount %q", i, id.ServiceAccount)
		}
		if seenUser[id.User] {
			return fmt.Errorf("identity %d: duplicate user %q", i, id.User)
		}
		seenSA[id.ServiceAccount] = true
		seenUser[id.User] = true
	}
	// A dispatcher's bucket connections take the users <user>-b<n>, each with
	// its own inbox. No entry may hold one of those names, and nor may a
	// profile, whose addressee a bucket user would then share. One
	// dispatcher entry per map: two would split one profile's grants
	// between two principals.
	dispatchers := 0
	for i, id := range identities {
		if id.Narrowing != NarrowingDispatcher {
			continue
		}
		if dispatchers++; dispatchers > 1 {
			return fmt.Errorf("identity %d: a second entry narrows on %q", i, NarrowingDispatcher)
		}
		for _, u := range dispatcherBucketUsers(id.User) {
			if seenUser[u] {
				return fmt.Errorf("identity %d: user %q is one of dispatcher %q's bucket users", i, u, id.User)
			}
		}
	}
	if dispatchers == 1 {
		buckets := map[string]bool{}
		for _, id := range identities {
			if id.Narrowing == NarrowingDispatcher {
				for _, u := range dispatcherBucketUsers(id.User) {
					buckets[u] = true
				}
			}
		}
		for i, id := range identities {
			if id.Narrowing == NarrowingProfile && buckets[id.Profile] {
				return fmt.Errorf("identity %d: profile %q is the name of a dispatcher bucket user", i, id.Profile)
			}
		}
	}
	return nil
}

func (id Identity) validate() error {
	if !strings.HasPrefix(id.ServiceAccount, ServiceAccountPrefix) ||
		len(strings.Split(id.ServiceAccount, ":")) != serviceAccountFields {
		return fmt.Errorf("serviceAccount %q is not %s<namespace>:<name>", id.ServiceAccount, ServiceAccountPrefix)
	}
	if id.User == "" {
		return fmt.Errorf("serviceAccount %q has no user", id.ServiceAccount)
	}
	// The user becomes the `_INBOX.<user>.>` prefix, and reservedAs compares
	// pod names against it byte for byte. A dotted user `a.b` would sit inside
	// the inbox of a pod named `a` without matching it, so the user must be
	// the same single lowercase label a pod name is.
	if !lib.ValidSubjectToken(id.User) {
		return fmt.Errorf("user %q must be a single lowercase DNS-1123 label, because it becomes the _INBOX.<user>.> prefix", id.User)
	}
	if id.Account == "" {
		return fmt.Errorf("user %q has no account", id.User)
	}
	// Allowlisted, not merely non-empty. The account name in a map entry
	// becomes the audience of the user JWT this callout signs, which is what
	// decides the account a connection lands in - so an entry naming SYS would
	// mint a system-account user with whatever grants it also names. Writing
	// the map is already a privileged act, but the callout is the enforcement
	// point and has no reason to honour an account the deployment never
	// renders.
	if !slices.Contains(mintableAccounts, id.Account) {
		return fmt.Errorf("user %q names account %q, which this callout will not mint into (allowed: %v)",
			id.User, id.Account, mintableAccounts)
	}
	// Narrowed entries land in APP, except the dispatcher's, which is a
	// control-plane principal and lands in TRUSTED, exactly (#5381).
	if id.Narrowing == NarrowingDispatcher {
		if id.Account != AccountControl {
			return fmt.Errorf("user %q narrows on %q and must land in account %q, not %q",
				id.User, id.Narrowing, AccountControl, id.Account)
		}
	} else if id.Narrowing != "" && id.Account != AccountApp {
		return fmt.Errorf("user %q narrows on %q and must land in account %q, not %q",
			id.User, id.Narrowing, AccountApp, id.Account)
	}
	if id.Narrowing != NarrowingDispatcher && len(id.Draining) > 0 {
		return fmt.Errorf("user %q lists draining profiles but narrows on %q; only %q reads them", id.User, id.Narrowing, NarrowingDispatcher)
	}
	if id.Narrowing != NarrowingDispatcher && len(id.Held) > 0 {
		return fmt.Errorf("user %q lists held profiles but narrows on %q; only %q reads them", id.User, id.Narrowing, NarrowingDispatcher)
	}
	// Deny entries count: a narrowed entry carrying only a deny would still
	// be a grant someone wrote into the map.
	hasGrants := id.Grants.hasAny()
	// The profile fields mean something only under NarrowingProfile. On any
	// other entry they would be read by nothing, and a field the callout
	// silently ignores is a grant someone believes exists.
	if id.Narrowing != NarrowingProfile && (id.Profile != "" || id.Topics != nil || id.Tier != "") {
		return fmt.Errorf("user %q carries profile or topics but narrows on %q; only %q reads them", id.User, id.Narrowing, NarrowingProfile)
	}
	if id.NotAfter != nil && id.Narrowing != "" {
		return fmt.Errorf("user %q carries notAfter but narrows on %q; only an entry that names its grants expires that way", id.User, id.Narrowing)
	}
	// A response permission is for a named service, as written: never on a
	// narrowed entry (whose grants the map must not carry at all, refused
	// below as a grant), only in APP, where the services an export answers
	// live, for exactly one reply, and briefly.
	if r := id.Grants.AllowResponses; r != nil {
		if id.Narrowing != "" {
			return fmt.Errorf("user %q narrows on %q and may not carry allowResponses", id.User, id.Narrowing)
		}
		if id.Account != AccountApp {
			return fmt.Errorf("user %q carries allowResponses in account %q; only an entry in %q may answer imported requests", id.User, id.Account, AccountApp)
		}
		if r.MaxMsgs != 1 {
			return fmt.Errorf("user %q allows %d responses per request; exactly 1 is allowed", id.User, r.MaxMsgs)
		}
		if r.ExpiresSeconds < 1 || r.ExpiresSeconds > MaxResponseExpirySeconds {
			return fmt.Errorf("user %q allows responses for %d seconds; between 1 and %d is allowed", id.User, r.ExpiresSeconds, MaxResponseExpirySeconds)
		}
	}
	switch id.Narrowing {
	case "":
		// An entry with an empty side is almost certainly a render bug,
		// and serving it is not the harmless failure it looks like: an
		// empty list is the server's spelling of "unrestricted", not of
		// "nothing", and the sides are independent. A render that dropped
		// the publish list would hand this principal the whole subject
		// space to publish on — $JS.API.STREAM.DELETE.TASKS included —
		// while its subscribes stayed correctly narrow, which is the
		// version of this bug nobody would notice. Refuse the map instead.
		//
		// This is checked per side rather than across both because the
		// server is per side. There is deliberately no way to spell "may
		// publish nothing" here: the deny lists only subtract from a
		// non-empty allow, so a principal that must not publish cannot be
		// expressed as an empty allow list, with or without a deny, and has
		// to be refused rather than silently widened.
		if len(id.Grants.Publish) == 0 || len(id.Grants.Subscribe) == 0 {
			return fmt.Errorf("user %q has %d publish and %d subscribe grants; an empty side is minted as unrestricted on that side, not as closed",
				id.User, len(id.Grants.Publish), len(id.Grants.Subscribe))
		}
	case NarrowingPod:
		// The fail-closed shape, and the reason narrowing is a field
		// rather than a convention. If a narrowed entry could also carry
		// grants, then one map edit — or one code path that forgot to
		// narrow — would hand every session pod whatever was written
		// there, which is the shared `worker` credential reborn under a
		// new name. An entry that is unusable without its claim cannot be
		// widened by editing the map alone.
		if hasGrants {
			return fmt.Errorf("user %q narrows on %q, so its grants are derived from the attested claim and the map must carry none; it carries %d publish, %d subscribe, %d publish-deny and %d subscribe-deny",
				id.User, id.Narrowing, len(id.Grants.Publish), len(id.Grants.Subscribe), len(id.Grants.DenyPublish), len(id.Grants.DenySubscribe))
		}
	case NarrowingProfile:
		// The same fail-closed shape as NarrowingPod: the map carries the
		// profile and its topics, never subjects.
		if hasGrants {
			return fmt.Errorf("user %q narrows on %q, so its grants are derived from the profile and the attested pod and the map must carry none; it carries %d publish, %d subscribe, %d publish-deny and %d subscribe-deny",
				id.User, id.Narrowing, len(id.Grants.Publish), len(id.Grants.Subscribe), len(id.Grants.DenyPublish), len(id.Grants.DenySubscribe))
		}
		if err := validateProfileEntry(id); err != nil {
			return err
		}
	case NarrowingDispatcher:
		// The entry's grants are the control connection's, and are served
		// as written, so they get the un-narrowed entry's both-sides check.
		// No per-profile subject is in the map: a bucket connection's grants
		// come from the profile entries and the draining names. The
		// draining names are checked here for shape. The callout checks
		// them against its reserved names at the mint, since the map can't
		// see those.
		if len(id.Grants.Publish) == 0 || len(id.Grants.Subscribe) == 0 {
			return fmt.Errorf("user %q has %d publish and %d subscribe grants; an empty side is minted as unrestricted on that side, not as closed",
				id.User, len(id.Grants.Publish), len(id.Grants.Subscribe))
		}
		// No deny on the dispatcher's entry for now: its grants are also the
		// base a bucket connection's are built from, and a deny there would
		// need its own reasoning about what reaches each bucket.
		if len(id.Grants.DenyPublish) > 0 || len(id.Grants.DenySubscribe) > 0 {
			return fmt.Errorf("user %q narrows on %q and may not carry deny lists", id.User, id.Narrowing)
		}
		if err := validateDispatcherEntry(id); err != nil {
			return err
		}
	default:
		return fmt.Errorf("user %q names narrowing %q, which this callout does not implement", id.User, id.Narrowing)
	}
	return nil
}

// AssembleIdentityMap joins the shards of one render into the map the callout
// serves: every shard present, in index order, each stamped with its index and
// the count, all carrying one version. The joined entries are validated as a
// set, because a duplicate across two shards is invisible to either shard's
// parse. The result is stamped as the whole, 0 of 1, since that is what it is.
func AssembleIdentityMap(shards []*IdentityMap) (*IdentityMap, error) {
	if len(shards) == 0 {
		return nil, fmt.Errorf("no identity map shards to assemble")
	}
	version := ""
	var identities []Identity
	for i, shard := range shards {
		if shard == nil {
			return nil, fmt.Errorf("identity map shard %d of %d has not arrived", i, len(shards))
		}
		if shard.Shards != len(shards) || shard.Shard != i {
			return nil, fmt.Errorf("identity map shard %d of %d is stamped shard %d of %d", i, len(shards), shard.Shard, shard.Shards)
		}
		if version == "" {
			version = shard.Version
		} else if shard.Version != version {
			return nil, fmt.Errorf("identity map shard %d carries version %s where shard 0 carries %s", i, shard.Version, version)
		}
		identities = append(identities, shard.Identities...)
	}
	if err := validateIdentities(identities); err != nil {
		return nil, fmt.Errorf("the assembled identity map: %w", err)
	}
	m := &IdentityMap{Version: version, Shard: 0, Shards: 1, Identities: identities}
	m.users = servedUsers(m)
	return m, nil
}

// Lookup returns the identity mapped to a TokenReview username. The bool
// result distinguishes an unmapped identity — which the callout refuses
// outright — from a mapped one, and callers must not treat a zero Identity as
// a usable grant set.
func (m *IdentityMap) Lookup(serviceAccount string) (Identity, bool) {
	for _, id := range m.Identities {
		if id.ServiceAccount == serviceAccount {
			return id, true
		}
	}
	return Identity{}, false
}

// Profiles returns the AgentProfile names the map's profile entries execute
// for: addressees no narrowed pod may be named after.
func (m *IdentityMap) Profiles() []string {
	var profiles []string
	for _, id := range m.Identities {
		if id.Narrowing == NarrowingProfile {
			profiles = append(profiles, id.Profile)
		}
	}
	return profiles
}

// Users returns the NATS user names the map serves, sorted. The operator reads
// this back when deciding whether the callout is serving the identity a
// workload is about to need.
func (m *IdentityMap) Users() []string {
	users := make([]string, 0, len(m.Identities))
	for _, id := range m.Identities {
		users = append(users, id.User)
	}
	sort.Strings(users)
	return users
}

// servedUsers is the set servesUser answers from: every entry's user, and a
// dispatcher entry's bucket users, whose inboxes no narrowed pod may take.
func servedUsers(m *IdentityMap) map[string]struct{} {
	users := make(map[string]struct{}, len(m.Identities))
	for _, u := range m.Users() {
		users[u] = struct{}{}
	}
	for _, id := range m.Identities {
		if id.Narrowing == NarrowingDispatcher {
			for _, u := range dispatcherBucketUsers(id.User) {
				users[u] = struct{}{}
			}
		}
	}
	return users
}

// servesUser reports whether name is a user of one of this map's entries, or
// one of a dispatcher entry's bucket users.
// ParseIdentityMap builds the set, and Store.Update installs nothing else, but
// a map built any other way (a test writing the store directly) has no set; it
// falls back to scanning the entries rather than reporting no users, so the
// refusal fails closed.
func (m *IdentityMap) servesUser(name string) bool {
	users := m.users
	if users == nil {
		users = servedUsers(m)
	}
	_, ok := users[name]
	return ok
}
