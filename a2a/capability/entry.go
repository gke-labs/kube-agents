// Package capability implements the attenuating capability envelope of
// docs/architecture/09-capability-envelope.md.
//
// There is no token format here, and no key sits at any hop. A capability
// lives in the NATS KV bucket `cap`; a message carries a lookup id and the
// revision the write returned, never the capability itself. Integrity comes
// from two places and neither is cryptography: the server's subject
// permissions, fixed when a client authenticates, decide who could have
// written a key; and every reference pins a revision, so an entry rewritten
// after it was resolved no longer resolves. The gateway also signs the entries
// it mints, and the verifier checks a signature when an entry carries one
// (signing.go); an unsigned entry is still accepted, below the signed-since
// gate (gate.go).
//
// The package holds the data shapes and the rules. The chain walk is in
// verify.go and is the verification service's alone — 09 §4 is explicit that no
// broker may read the bucket, and a broker that imports this package gets the
// shapes and the writer side, not a reader.
package capability

import (
	"fmt"
	"strconv"
	"strings"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	// scopeNamespaceKind is the kind of the Scope pair that names a
	// namespace, as in `.../cluster/<c>/namespace/<n>`.
	scopeNamespaceKind = "namespace"
	// scopePairLen is the count of segments of one kind/name pair of a Scope.
	scopePairLen = 2
)

// Tier is the authority tier an entry carries. platform, cluster-admin and
// developer-team are 02-agent-personas §6.1's controller label
// `kube-agents/tier`, and they nest, platform ⊃ cluster-admin ⊃
// developer-team. read and unattended are the profile tiers (below), which nest
// with nothing. What a tier permits is its verb set in tierVerbs (verb.go): the
// sets, not an order, are the rule.
type Tier string

const (
	TierPlatform      Tier = "platform"
	TierClusterAdmin  Tier = "cluster-admin"
	TierDeveloperTeam Tier = "developer-team"

	// TierRead and TierUnattended are the profile tiers (#3659; the
	// design is #3660's "Tiers and identity").
	// A grant at one of them is a root the gateway mints for a profile
	// task, and it always names its profile. They do not nest with the
	// three above or with each other: a profile tier narrows only to
	// itself, so a hop can never relabel a human's read grant as a
	// trigger's unattended one (see Narrows). A child task gets its own
	// root from the gateway rather than a hop, which is how fan-out crosses
	// profiles.
	TierRead       Tier = "read"
	TierUnattended Tier = "unattended"
)

// profileTiers are the tiers a grant must name a profile at, and the only
// tiers that may. Unattended's verb set happens to sit inside read's, so the
// subset rule alone would let read narrow to unattended; Narrows refuses any
// change of tier into or out of this set.
var profileTiers = map[Tier]bool{TierRead: true, TierUnattended: true}

// Scope is a `/`-segmented resource path, and containment is segment prefix:
//
//	project/P
//	project/P/cluster/C
//	project/P/cluster/C/ns/N
//	project/P/location/L/cluster/C   (a profile task's target, #3659)
//	project/P/location/L/cluster/C/namespace/N   (a namespace of that cluster, #3009)
//
// 09 §3's example narrows `scope: project-P` to `scope: cluster-C` with nothing
// linking the two, which cannot be checked — a cluster named in isolation could
// belong to any project. The path form is the amendment 09 is owed; it is also
// what makes "narrower" decidable without a registry lookup on the request
// path.
type Scope string

// Ref pins one entry: the key AND the revision the write returned. Nothing in
// this package ever refers to an entry by key alone. A KV put on an existing
// key is an update rather than an error and a KV delete is itself a publish to
// the key's own subject, so the one permission that lets a broker create a link
// also lets it rewrite that link after the link was resolved and acted on. The
// pin is what closes both: an overwrite moves the entry to a new revision and a
// delete-and-recreate lands at a fresh sequence, so either way the pin dangles.
type Ref struct {
	Key      string `json:"key"`
	Revision uint64 `json:"revision"`
}

func (r Ref) String() string { return r.Key + " @" + strconv.FormatUint(r.Revision, 10) }

// Entry is 09 §3's shape: tier, scope and delegate, an optional profile for a
// profile task (#3659), and the pinned link to the parent it descends from. A
// root has no parent.
//
// There is deliberately no action list. A4 owes 09 that amendment along with
// the per-call lookup, and adding one here would ship a schema A4 immediately
// amends. What a verb is permitted against is the tier — see Permits.
type Entry struct {
	// Tier and Scope are the authority. Both may only narrow along the chain.
	Tier  Tier  `json:"tier"`
	Scope Scope `json:"scope"`

	// Delegate is the single principal permitted to write children of this
	// entry, and the single principal permitted to resolve it. One field,
	// two jobs, one level apart: the writer of an entry must be the
	// delegate its *parent* names, and the resolver of an entry must be the
	// delegate *it* names. Both are the party that was handed the id, which
	// is the point — request ids are not secrets, so naming one is no
	// barrier and the prefix alone proves nothing about entitlement.
	//
	// It holds a session's principal, not an agent id: per request when a
	// session pod served one task, per conversation now that one pod serves
	// every turn of it (#2825; 09 §4 states what that coarsens). 09 §5 says a
	// per-request caller compared against a per-agent delegate field "buys
	// nothing", and it is right; both sides move. The session pod name is
	// the principal, the gateway allocates it and the taskId in the same
	// breath at spawn, and the auth callout derives that pod's grants from
	// the API server's attestation. So the name is predictable by the
	// parent before the credential exists, which is what 09 §5 asks for.
	Delegate string `json:"delegate"`

	// Profile is the AgentProfile the gateway minted this grant for. It is
	// set exactly when the tier is a profile tier (read, unattended), and
	// empty otherwise. profile.run is refused unless the request names
	// this profile, so a grant minted for one profile cannot run another.
	// A hop (a child entry a broker writes) carries its parent's profile
	// unchanged, so no broker chooses which profile its chain runs. A profile
	// task's child task does not hop: the gateway mints it a fresh root,
	// naming the child's own profile at the parent's tier.
	Profile string `json:"profile,omitempty"`

	// Trigger is the unattended trigger the gateway minted this grant for
	// (#4685, Track 2). It is set only at a tier of the unattended mode (the
	// built-in unattended or a Tier resource of that mode, #9769), and only on
	// a grant a trigger's submission started. profile.run is refused unless
	// the request names this same trigger, or none when this is nil, so the
	// trigger the dispatcher puts in the task credential is the grant's. A
	// hop carries its parent's trigger unchanged, as it does Profile.
	Trigger *Trigger `json:"trigger,omitempty"`

	// ChildScript names the one profile script a script child may run
	// (#8282): the name of an entry in the child profile's spec.scripts. It
	// is set only at the read tier, on a profile grant, never beside a
	// Trigger or Interactive. profile.run is refused unless the request names
	// this same script, or none when this is empty. A hop carries it
	// unchanged, as it does Trigger. A delegation never inherits it: a child
	// task's grant is a fresh root, and its ChildScript, if any, comes from
	// that child's own request. Readers ship a release before anything
	// mints it.
	ChildScript string `json:"childScript,omitempty"`

	// Requester, Interactive and ScheduledRun are the run claims (#4685,
	// Track 7), bound as Trigger is: profile.run is refused unless the
	// request names each of them equal to the grant's, and a hop carries
	// Requester and ScheduledRun unchanged and never carries Interactive,
	// which is a root grant's alone (the human's own turn). Requester is the
	// verified human who started the chain; Interactive says this grant is
	// that human's own turn; and
	// ScheduledRun names the user schedule a run belongs to. Requester and
	// Interactive are independent: a user schedule's run carries its
	// creator as Requester with ScheduledRun and without Interactive.
	// The gateway mints them behind its default-off A2A_MINT_RUN_CLAIMS
	// (gateway.runClaimsFor): Requester and Interactive for a human turn,
	// and Requester and ScheduledRun for a user schedule's run (#5624).
	Requester    *Requester    `json:"requester,omitempty"`
	Interactive  bool          `json:"interactive,omitempty"`
	ScheduledRun *ScheduledRun `json:"scheduledRun,omitempty"`

	// Parent pins the entry this one descends from. Nil for a root.
	Parent *Ref `json:"parent,omitempty"`
}

// Key prefixes. A bucket key does not live at its bare name: bucket `cap` is
// stream `KV_cap` on `$KV.cap.>`, and the key is appended to that prefix. These
// are the key names; the subject permissions that make them mean anything are
// rendered by the operator and asserted by the conformance suite.
//
// The bucket's own name is deliberately NOT repeated here. 09 spells the key
// `cap.root.<request-id>` in its worked example and the permission
// `$KV.cap.root.*` in §4, and those two cannot both be true: a key of
// `cap.root.x` in bucket `cap` is the subject `$KV.cap.cap.root.x`, which that
// permission does not match. §4 is the half that is load-bearing — it is the
// security control — so the key drops the bucket name and the subject comes out
// exactly as §4 writes it. The conformance suite in a2a/authcallout is what
// found this, by minting through a real permission set; every test in this
// package passed with the stutter in place, because none of them crossed a
// server. 09 §3's worked example is amended to match.
const (
	// RootPrefix is the gateway's namespace and only the gateway's. On the
	// wire: `$KV.cap.root.<request-id>`.
	RootPrefix = "root."
	// HopPrefix is followed by the writing principal's own name. On the
	// wire: `$KV.cap.hop.<principal>.<n>`.
	HopPrefix = "hop."
)

// MaxDepth bounds the chain walk. The bound is not a performance cushion: a
// broker holds publish across `$KV.cap.hop.<its-own-name>.*`, so it can write two
// entries in its own namespace naming each other as parent, each naming itself
// as delegate, with identical payloads. Every other rule holds — both writes
// are inside its permitted subject, each entry's parent names it as delegate,
// and equality satisfies narrowing — and the walk never reaches a terminal.
// One broker, using only the permissions this design grants it, would hang the
// single service on the request path.
const MaxDepth = 8

// checkToken guards one token of a KV key. Keys are dotted, so a name
// containing a dot would silently restructure the key and change who the prefix
// says wrote it. Session pod names are DNS-1123 labels and taskIds are `task-` plus hex,
// so nothing legitimate is rejected here.
func checkToken(what, s string) error {
	switch {
	case s == "":
		return refuse("%s is empty", what)
	case strings.ContainsAny(s, ".*> \t"):
		return refuse("%s contains a character that is not legal in a key token", what)
	}
	return nil
}

// RootKey is where the gateway mints. The request id is the taskId, which the
// gateway allocates.
func RootKey(requestID string) (string, error) {
	if err := checkToken("request id", requestID); err != nil {
		return "", err
	}
	return RootPrefix + requestID, nil
}

// HopKey is where a broker writes a child. The principal token must be the
// writer's own name — the server enforces that, and this only spells it.
func HopKey(principal string, n int) (string, error) {
	if err := checkToken("principal", principal); err != nil {
		return "", err
	}
	if n < 0 {
		return "", refuse("hop index is negative")
	}
	return HopPrefix + principal + "." + strconv.Itoa(n), nil
}

// writerOf says which principal the key's own shape proves wrote it. This is
// the whole of "who wrote this link" — the subject prefix proves it, because
// forging a write under another principal's prefix means publishing on a
// subject the server refuses you.
//
// A root's writer is the gateway, structurally: `$KV.cap.root.*` is the
// gateway's namespace and nobody else's, and the key does not name it.
func writerOf(key string) (principal string, isRoot bool, err error) {
	switch {
	case strings.HasPrefix(key, RootPrefix):
		rest := strings.TrimPrefix(key, RootPrefix)
		if rest == "" || strings.Contains(rest, ".") {
			return "", false, refuse("root key is not `root.<request-id>`")
		}
		return "", true, nil
	case strings.HasPrefix(key, HopPrefix):
		rest := strings.TrimPrefix(key, HopPrefix)
		name, idx, ok := strings.Cut(rest, ".")
		if !ok || name == "" || idx == "" || strings.Contains(idx, ".") {
			return "", false, refuse("hop key is not `hop.<principal>.<n>`")
		}
		return name, false, nil
	default:
		return "", false, refuse("key is in neither the root nor the hop namespace")
	}
}

// Validate checks an entry is well formed before any rule is applied to it. An
// entry that fails here is refused rather than interpreted: an unknown tier
// has no verb set, and treating that as an empty set would make it a subset of
// every parent's.
func (e Entry) Validate() error {
	t := tiers()
	if _, ok := t.verbs[e.Tier]; !ok {
		return refuse("entry carries a tier that is not a known tier")
	}
	if err := e.Scope.validate(); err != nil {
		return err
	}
	if err := checkToken("delegate", e.Delegate); err != nil {
		return err
	}
	switch {
	case t.profile[e.Tier] && e.Profile == "":
		// Without this a read root with no profile would let the first
		// hop choose any profile its chain may run.
		return refuse("entry at a profile tier names no profile")
	case !t.profile[e.Tier] && e.Profile != "":
		return refuse("entry names a profile at a tier that is not a profile tier")
	case e.Profile != "" && !validProfileName(e.Profile):
		return refuse("entry carries a profile name that is not a DNS label")
	// The run claims' combinations come before the trigger's tier rule, so
	// each is checked by its own name even where the tier rule would refuse
	// the same entry (a trigger is unattended-only, and neither interactive
	// nor a scheduled run may be unattended).
	case e.Interactive && e.Requester == nil:
		return refuse("entry is interactive and names no requester")
	case e.Interactive && e.Trigger != nil:
		return refuse("entry is interactive and names a trigger")
	case e.Interactive && e.ScheduledRun != nil:
		return refuse("entry is interactive and names a scheduled run")
	// By verb set, not name: an unattended-mode tier is the one without
	// task.execute, whatever an install named it (IsInteractiveProfileTier).
	case e.Interactive && !t.verbs[e.Tier].has(VerbTaskExecute):
		return refuse("entry is interactive at the unattended tier")
	case e.ScheduledRun != nil && e.Trigger != nil:
		return refuse("entry names both a scheduled run and a trigger")
	// A migrated schedule's run carries no run claims at all (#9880).
	case e.Requester != nil && e.Trigger != nil && e.Trigger.Origin == lib.TriggerOriginMigrated:
		return refuse("entry names a requester beside a migrated trigger")
	case e.ScheduledRun != nil && !t.verbs[e.Tier].has(VerbTaskExecute):
		return refuse("entry names a scheduled run at the unattended tier")
	case e.Requester != nil && e.Requester.validate() != nil:
		return refuse("entry carries a requester whose shape is not valid")
	case e.ScheduledRun != nil && e.ScheduledRun.validate() != nil:
		return refuse("entry carries a scheduled run whose shape is not valid")
	// By verb set too (#9769): a trigger runs at the unattended-mode tier its
	// profile lists, the built-in unattended or a Tier resource of that mode.
	case e.Trigger != nil && !t.unattendedProfile(e.Tier):
		return refuse("entry names a trigger at a tier that is not of the unattended mode")
	// A migrated schedule's run (#9880) is held to the built-in unattended
	// tier, the only tier its credential is carried at (taskcred), not to a
	// Tier resource of that mode.
	case e.Trigger != nil && e.Trigger.Origin == lib.TriggerOriginMigrated && e.Tier != TierUnattended:
		return refuse("entry names a migrated trigger at a tier other than the built-in unattended")
	case e.Trigger != nil && e.Trigger.validate() != nil:
		return refuse("entry carries a trigger whose shape is not valid")
	// The child-script claim (#8282): read tier only, on a profile grant,
	// alone. The profile rule above already refuses one at a tier with no
	// profile; these name its own rules.
	case e.ChildScript != "" && e.Tier != TierRead:
		return refuse("entry names a child script at a tier that is not read")
	case e.ChildScript != "" && e.Trigger != nil:
		return refuse("entry names both a child script and a trigger")
	case e.ChildScript != "" && e.Interactive:
		return refuse("entry is interactive and names a child script")
	case e.ChildScript != "" && lib.ValidateChildScript(e.ChildScript) != nil:
		return refuse("entry carries a child script whose name is not valid")
	}
	if e.Parent != nil {
		if e.Parent.Key == "" {
			return refuse("parent reference has no key")
		}
		if e.Parent.Revision == 0 {
			// A revision of zero is what an unpinned reference looks
			// like after a round trip through JSON, and it is the one
			// value the KV API reads as "latest". Refusing it here is
			// what keeps an unpinned chain from resolving at all.
			return refuse("parent reference is not pinned to a revision")
		}
	}
	return nil
}

// Validate is scope well-formedness, exported so a program that takes a scope
// from its environment can refuse a bad one at boot rather than at every task.
// The gateway does this through Entry.Validate on its ceiling; the two
// executors take A2A_AUTHORITY_SCOPE directly and have no Entry to run, and
// without this the failure mode is a process that starts cleanly and then
// refuses every submission with "the resource is not a well-formed scope" and
// nothing at startup saying why.
//
// The error is a *Refusal, so Reason reads the rule out of it.
func (s Scope) Validate() error { return s.validate() }

func (s Scope) validate() error {
	if s == "" {
		return refuse("entry carries an empty scope")
	}
	segs := strings.Split(string(s), "/")
	if len(segs)%2 != 0 {
		return refuse("scope is not a sequence of kind/name segments")
	}
	for _, seg := range segs {
		if seg == "" {
			return refuse("scope has an empty segment")
		}
	}
	return nil
}

// IsProject reports whether s is a project's scope, `project/<id>` and
// nothing below it (#6667, docs/designs/profile-reads-with-no-cluster.md row
// 3): the scope of a task whose target names a project and no cluster.
func (s Scope) IsProject() bool {
	segs := strings.Split(string(s), "/")
	return len(segs) == 2 && segs[0] == "project" && segs[1] != ""
}

// HasNamespace reports whether s names a namespace below another resource: a
// `namespace/<n>` pair after its first pair, as in
// `project/<p>/location/<l>/cluster/<c>/namespace/<n>` (#3009,
// docs/designs/profile-namespace-bound.md row 2). The install's own scope,
// `namespace/<ns>` (NamespaceScope), is one pair and is not one.
func (s Scope) HasNamespace() bool {
	segs := strings.Split(string(s), "/")
	for i := scopePairLen; i+1 < len(segs); i += scopePairLen {
		if segs[i] == scopeNamespaceKind {
			return true
		}
	}
	return false
}

// Contains reports whether s contains other: every segment of s is a prefix of
// other's, segment-wise. A scope contains itself.
func (s Scope) Contains(other Scope) bool {
	if s == other {
		return true
	}
	a, b := strings.Split(string(s), "/"), strings.Split(string(other), "/")
	if len(a) > len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

// Narrows reports whether child is no wider than parent on either axis.
// Equality is narrowing: a hop that forwards what it received is within the
// rules, and 09 §5 is honest that stopping it is not something a KV scheme can
// do. What this rule buys is the bound that makes that survivable — a hop
// cannot exceed what it was delegated.
func Narrows(parent, child Entry) error {
	t := tiers()
	ps, ok := t.verbs[parent.Tier]
	if !ok {
		return refuse("parent carries a tier that is not a known tier")
	}
	cs, ok := t.verbs[child.Tier]
	if !ok {
		return refuse("child carries a tier that is not a known tier")
	}
	if !cs.subsetOf(ps) {
		return refuse("child widens the tier: its verb set is not inside the parent's")
	}
	if (t.profile[parent.Tier] || t.profile[child.Tier]) && child.Tier != parent.Tier {
		return refuse("child widens the tier: a profile tier narrows only to itself")
	}
	if child.Profile != parent.Profile {
		return refuse("child changes or drops the parent's profile")
	}
	if !child.Trigger.equal(parent.Trigger) {
		return refuse("child changes or drops the parent's trigger")
	}
	// A hop is the same chain (Profile, above), so it runs the same script:
	// it carries the child-script claim unchanged and never adds, drops or
	// changes it (#8282).
	if child.ChildScript != parent.ChildScript {
		return refuse("child changes, adds or drops the parent's child script")
	}
	// interactive is only ever a root grant's: the human's own turn
	// (bnaylor on #5624, q3 A, 2026-11-28). No hop carries it, so a task
	// below the human's turn never reads as that turn.
	if child.Interactive {
		return refuse("child is interactive; only a root grant may be")
	}
	if !child.Requester.equal(parent.Requester) {
		return refuse("child changes or drops the parent's requester")
	}
	if !child.ScheduledRun.equal(parent.ScheduledRun) {
		return refuse("child changes or drops the parent's scheduled run")
	}
	if !parent.Scope.Contains(child.Scope) {
		return refuse("child widens the scope")
	}
	return nil
}

// NamespaceScope is the scope a component defaults to when nothing told it a
// better one: its own namespace, which is the narrowest thing certainly true
// of it. The gateway mints under it and the executor checks against it, so
// they have to spell it the same way — hence one function rather than two
// string concatenations that agree until somebody edits one.
//
// An empty namespace yields "namespace/-". "-" is a legal scope segment and
// is not a legal DNS-1123 namespace name, so no rendered namespace is ever
// inside it and no rendered namespace ever contains it: against a real scope
// the placeholder mismatches in both directions, which is what makes an
// unrendered half of the pair fail closed.
//
// It is a mismatch marker and not a deny-all, and the difference matters.
// Contains treats equality as containment, so a capability minted at
// "namespace/-" does permit a request at "namespace/-" — the pairing two
// components that defaulted *together* produce. On a rendered install neither
// half defaults: Config.FromEnv reads POD_NAMESPACE with "kubeagents-system"
// as its fallback, and the spawner writes the gateway's resolved scope onto
// the session pod as A2A_AUTHORITY_SCOPE. A Config built without Namespace —
// tests, and embedders that bypass FromEnv — is the case that reaches the
// tautology, and what it waives is this axis alone; the delegate check still
// binds. Pinned by TestTheNamespacePlaceholderIsAMismatchMarkerNotADenyAll.
func NamespaceScope(namespace string) Scope {
	if namespace == "" {
		return Scope("namespace/-")
	}
	return Scope("namespace/" + namespace)
}

// ValidateNamespace refuses a namespace that cannot make the one-pair scope
// NamespaceScope claims to build. Every component that defaults its ceiling
// from its own namespace calls this before NamespaceScope, so the rule exists
// once rather than once per binary: the gateway (config.go), the bridge and
// the session executor all read the same POD_NAMESPACE and all three used to
// disagree about whether it needed checking.
//
// The test is on the namespace rather than on the scope it builds, and the
// difference is the whole point. A Scope is kind/name pairs, so a namespace
// with an ODD number of separators ("team/x") makes "namespace/team/x" --
// three segments, which Scope.Validate refuses, so validating the scope
// catches it. But an EVEN number ("a/b/c") makes "namespace/a/b/c", four
// segments, which Scope.Validate ACCEPTS: it reads as namespace=a plus a
// second pair b/c. A caller that validated only the scope would refuse the
// first and boot on the second with a ceiling that is not the one it meant,
// and nothing downstream would ever say so. A namespace name is a DNS-1123
// label and cannot contain a separator, so the namespace is the thing to ask.
//
// Empty is not an error here. It is a real state with a per-caller answer --
// the gateway falls back to a default name, the bridge reports that it could
// resolve no namespace and refuses tasks for want of a scope, and a Config
// built without one gets the "namespace/-" mismatch marker -- so collapsing
// those into one error message would lose what each of them says.
func ValidateNamespace(namespace string) error {
	if strings.Contains(namespace, "/") {
		return fmt.Errorf("namespace %q contains %q: a namespace is a DNS-1123 label, and the scope this "+
			"would build is a different ceiling than the one intended", namespace, "/")
	}
	return nil
}

// validProfileName is a DNS-1123 label, the form an AgentProfile's name takes:
// lowercase alphanumerics and '-', starting and ending alphanumeric, at most 63
// bytes. Tier names take the same form, so both are also valid subject tokens.
func validProfileName(s string) bool {
	if len(s) == 0 || len(s) > 63 {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		switch {
		case c >= 'a' && c <= 'z', c >= '0' && c <= '9':
		case c == '-' && i > 0 && i < len(s)-1:
		default:
			return false
		}
	}
	return true
}
