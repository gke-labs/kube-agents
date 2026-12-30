// Package taskcred is the task credential: a short-lived token the dispatcher
// signs for one task, bound to the one pod it handed that task to (#3889).
//
// The auth callout mints a profile worker's grants from what the cluster
// attests about the connecting pod, and the task is nowhere in that. A
// credential from the dispatcher, the one component that checks the grant and
// picks the pod, is how the task gets into the decision. Verifiers are told
// apart by audience. The callout reads AudienceNATS and narrows a worker's
// second bus connection to that task's subjects. AudienceCredentialProxy is for
// the credential proxy, which confines a task's kubectl and gcloud to the
// cluster and project its target names, and admits a task's version-control
// writes only under the permit the credential carries; that verifier is Python
// (agents/platform/scripts/task_credential.py), held to this one by the
// fixtures in proxy_fixtures_test.go. A token minted for one audience is
// refused by the other.
//
// The credential authenticates nothing by itself. Its pod and pod UID must
// match a pod the cluster attests on the same connection, and its profile and
// tier must match that pod's identity-map entry, so a copied credential is
// useless without the pod's own ServiceAccount token. What a stolen signing key
// adds is bounded by those checks, which live in the verifiers, not here; see
// the plan's addendum 1 on #3889.
//
// This package holds the format, Mint and Verify, and nothing about any
// verifier, so the dispatcher can import the minter without the callout.
package taskcred

import (
	"bytes"
	"crypto/rand"
	"encoding/base32"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
	"time"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nkeys"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Audience is which verifier a credential is for.
type Audience string

const (
	// AudienceNATS is the callout's: a worker's task connection.
	AudienceNATS Audience = "nats"

	// AudienceCredentialProxy is the credential proxy's: what a task's tool
	// calls may reach. Only this audience may carry a Target or Permits.
	AudienceCredentialProxy Audience = "credential-proxy" // #nosec G101 -- an audience name, not a credential
)

// Permit is one thing a credential-proxy credential lets its task do beyond
// what its role does without one. The set is closed: Verify refuses a
// credential naming a permit outside it rather than ignoring the name, since
// a permit a verifier skips is one someone believes is granted (#3993).
type Permit string

const (
	// PermitVCSProposalCreate lets a profile worker reach the broker's
	// version-control write verbs that publish a change: publish,
	// proposal-create and proposal-update. The dispatcher grants it only to a
	// task whose submission says the requester asked for a change
	// (lib.TaskParameters.ChangeRequested), which only a structured confirm
	// sets.
	PermitVCSProposalCreate Permit = "vcs:proposal-create"

	// PermitVCSUnattendedWrite is the write permit of a run that a built-in
	// schedule started with no person to confirm it
	// (docs/designs/unattended-write-permit.md, rows 1 and 2). A credential
	// carries it only beside a trigger unattendedWriteTrigger accepts, and
	// never beside PermitVCSProposalCreate. The verifiers know the name one
	// release before anything mints it: no caller of Mint passes it yet, and
	// the broker's gate does not read it.
	PermitVCSUnattendedWrite Permit = "vcs:unattended-write"
)

// known reports whether p is a permit this package mints and verifies.
func (p Permit) known() bool {
	return p == PermitVCSProposalCreate || p == PermitVCSUnattendedWrite
}

// unattendedWriteTrigger reports whether t is a trigger a credential may
// carry PermitVCSUnattendedWrite beside: origin builtin, a stream that is not
// empty, and the name schedule/<stream>. Trigger.validate already holds a
// stream to that name and the origin to builtin or migrated; this checks
// builtin itself, so a migrated trigger never carries the permit, and states
// the permit's own rule whole, so a trigger shape admitted later does not
// widen it.
func unattendedWriteTrigger(t *Trigger) bool {
	return t != nil && t.Origin == TriggerOriginBuiltin && t.Stream != "" && t.Name == lib.TriggerSourceSchedule+"/"+t.Stream
}

// known reports whether a is an audience this package mints and verifies.
// Verify refuses any other, on either side of the comparison.
func (a Audience) known() bool {
	return a == AudienceNATS || a == AudienceCredentialProxy
}

const (
	// TokenType is the nats.type claim. jwt/v2 decodes any well-signed JWT as
	// a GenericClaims, a user or account JWT included, so the type is what
	// says this one was minted as a task credential.
	TokenType = "kube-agents-task" // #nosec G101 -- a token type label, not a credential

	// MaxTrustedKeys is how many public keys a verifier may trust at once:
	// the current key and the one it replaces, for one deadline ceiling
	// during a rotation.
	MaxTrustedKeys = 2

	// Skew is the clock skew a credential's expiry and issue time are
	// allowed against a verifier's clock: the dispatcher that signed it runs
	// on another node, and adds the same allowance to a task's deadline when
	// it mints. DefaultMaxLifetime bounds how far out an expiry may be where
	// no lower ceiling is configured. The callout, the dispatcher and the
	// worker share both.
	Skew               = 30 * time.Second
	DefaultMaxLifetime = 6 * time.Hour

	// trustedKeySeparator separates the keys in a trusted-key list
	// (A2A_TASK_SIGNING_PUBLIC_KEYS).
	trustedKeySeparator = ","

	// maxPodUID and maxTargetField bound the claims that aren't subject
	// tokens. A Kubernetes UID is 36 bytes; a GCP project id is at most 30
	// and a cluster name 40.
	maxPodUID      = 64
	maxTargetField = 128

	// jwtClaimsVersion is the nats.version jwt/v2 writes into every claim it
	// encodes (its unexported libVersion, 2 for the v2 library). A credential
	// minted by Mint always carries it; one without it, or with another
	// value, wasn't.
	jwtClaimsVersion = 2

	// nonceBytes is the randomness in each credential's subject; see Mint.
	nonceBytes = 16
)

// The signing key is an nkey with the CLUSTER prefix (seed SC..., public
// C...), and the choice is about what else would accept it.
//
// nkeys has no prefix of our own, so the question is which existing one no
// verifier on this bus trusts for anything. Not an account key: the callout's
// issuer is one, an account key signs user JWTs and authorization responses,
// and a task key pasted into auth_callout.issuer would be trusted with every
// grant on the bus. Not an operator key: in operator mode it signs accounts.
// Not a user key: the server authenticates nkey users by their U... public
// key. Not a server key: it signs the authorization requests the callout
// decodes. Not a curve key: it can't sign. jwt/v2 expects a cluster issuer on
// no claim type, and nats-server reads a cluster nkey nowhere, so a C... key
// signs one thing in this deployment, and a seed leaked from the dispatcher
// can't be mistaken for, or configured as, anything with more reach.
const keyPrefix = nkeys.PrefixByteCluster

// ParseTrustedKeys reads a comma-separated list of task-signing public keys,
// as A2A_TASK_SIGNING_PUBLIC_KEYS carries it: empty is none, and an empty
// element, a malformed key or more than MaxTrustedKeys is an error.
func ParseTrustedKeys(raw string) ([]string, error) {
	if strings.TrimSpace(raw) == "" {
		return nil, nil
	}
	var keys []string
	for _, field := range strings.Split(raw, trustedKeySeparator) {
		key := strings.TrimSpace(field)
		if key == "" {
			return nil, fmt.Errorf("the task-signing key list %q has an empty element", raw)
		}
		if !ValidPublicKey(key) {
			return nil, fmt.Errorf("%q is not a task-signing public key (C...)", key)
		}
		keys = append(keys, key)
	}
	if len(keys) > MaxTrustedKeys {
		return nil, fmt.Errorf("%d task-signing keys; at most %d (the current one and the one it replaces)", len(keys), MaxTrustedKeys)
	}
	return keys, nil
}

// UnverifiedTrigger is the trigger a credential's claims name, read without
// checking its signature, nil when they name none. It is for refusing
// only: a worker that can't run a task as a model turn when its credential
// names a script asks it, and an unsigned or forged claim can only make it
// refuse more. Nothing may grant on what it returns.
func UnverifiedTrigger(token string) (*Trigger, error) {
	var claims struct {
		Nats struct {
			Trigger *Trigger `json:"trigger"`
		} `json:"nats"`
	}
	if err := unverifiedClaims(token, &claims); err != nil {
		return nil, err
	}
	return claims.Nats.Trigger, nil
}

// UnverifiedChildScript is the child script (#8282) a credential's claims
// name, read without checking its signature, "" for none. Like
// UnverifiedTrigger it marks a task as a script task, which only ever
// refuses more; it never clears a script to run.
func UnverifiedChildScript(token string) (string, error) {
	var claims struct {
		Nats struct {
			ChildScript string `json:"child_script"`
		} `json:"nats"`
	}
	if err := unverifiedClaims(token, &claims); err != nil {
		return "", err
	}
	return claims.Nats.ChildScript, nil
}

// unverifiedClaims decodes a credential's claims into v without checking
// its signature.
func unverifiedClaims(token string, v any) error {
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return errors.New("a task credential is three dot-separated parts")
	}
	raw, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return fmt.Errorf("the task credential's claims aren't base64url: %w", err)
	}
	if err := json.Unmarshal(raw, v); err != nil {
		return fmt.Errorf("the task credential's claims aren't JSON: %w", err)
	}
	return nil
}

// UnverifiedTarget is the target a credential's claims name, read without
// checking its signature, nil when they name none (a report or a claims-only
// credential). A project target (#6667) is non-nil and names no cluster
// (IsCluster). It
// is for routing and for messages only: a worker asks it which cluster a
// task's kubectl should be pointed at and held to on the worker's own side,
// where a forged claim can only send a request the verifier then refuses.
// Nothing may authorise on what it returns; Verify is what does.
func UnverifiedTarget(token string) (*Target, error) {
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return nil, errors.New("a task credential is three dot-separated parts")
	}
	raw, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return nil, fmt.Errorf("the task credential's claims aren't base64url: %w", err)
	}
	var claims struct {
		Nats struct {
			Target *Target `json:"target"`
		} `json:"nats"`
	}
	if err := json.Unmarshal(raw, &claims); err != nil {
		return nil, fmt.Errorf("the task credential's claims aren't JSON: %w", err)
	}
	return claims.Nats.Target, nil
}

// NewSigningKey generates a task-signing keypair.
func NewSigningKey() (nkeys.KeyPair, error) {
	return nkeys.CreateCluster()
}

// ParseSigningKey loads a task-signing seed, refusing a seed of any other key
// type.
func ParseSigningKey(seed []byte) (nkeys.KeyPair, error) {
	prefix, _, err := nkeys.DecodeSeed(seed)
	if err != nil {
		return nil, fmt.Errorf("task-signing seed: %w", err)
	}
	if prefix != keyPrefix {
		return nil, fmt.Errorf("task-signing seed is not a cluster seed (SC...)")
	}
	return nkeys.FromSeed(seed)
}

// ConsumerStem is the stem of a task connection's consumer names and inbox:
// "<pod>_<task>". The worker names its three consumers
// <stem>-origin, <stem>-in and <stem>-events, and its inbox prefix is
// _INBOX.<stem>; the callout grants exactly those.
//
// The task is in the stem because a consumer's INFO, MSG.NEXT and DELETE
// subjects carry only its name, not its filter (only CREATE pins one): with a
// pod-only stem, task B's connection on a warm pod could pull from, or keep
// alive, the consumer task A's connection made. The separator is "_" because
// neither a pod name nor a task id (both DNS-1123 labels) can contain one, so
// no other (pod, task), and no pod's own pod-connection names
// (<pod>-<role>), can produce the same stem. Both halves are at most 63 bytes,
// so a stem is at most 127 and a consumer name at most 134, inside
// nats-server's 255 (JSMaxNameLen). It is not a lib.ValidSubjectToken (that
// is a DNS-1123 label): it is a legal NATS consumer name and subject token,
// with no ".", "*", ">" or whitespace.
func ConsumerStem(pod, task string) string {
	return pod + "_" + task
}

// ValidPublicKey reports whether pub is a task-signing public key.
//
// It is wider than what signs. Since nkeys v0.5 it also accepts an ML-DSA
// cluster public key, and ParseSigningKey loads an Ed25519 seed only, so no
// binary of this repository mints with such a key. The Python verifier
// (task_credential.py, decode_cluster_public_key) accepts an Ed25519 key only
// and refuses a key list that holds another one.
func ValidPublicKey(pub string) bool {
	return nkeys.IsValidPublicClusterKey(pub)
}

// Target is what a credential-proxy credential confines a task to, the one
// the dispatcher checked the grant against: a cluster with its project and
// location, or a project alone (#6667). Those are the only two shapes. A
// project target is written {"project": ...} with no location or cluster key,
// and Verify refuses a credential that writes either key empty. Mint writes a
// project target only under a built-in schedule's trigger (row 4).
type Target struct {
	Project  string `json:"project"`
	Location string `json:"location,omitempty"`
	Cluster  string `json:"cluster,omitempty"`
}

// IsCluster reports whether t names a cluster: a location and a cluster
// beside its project. A consumer that routes to a cluster asks this rather
// than reading a non-nil Target as one, so a project target reaches no
// cluster there.
func (t Target) IsCluster() bool {
	return t.Location != "" && t.Cluster != ""
}

// IsProject reports whether t names a project and no cluster (#6667): no
// location and no cluster beside its project.
func (t Target) IsProject() bool {
	return t.Project != "" && t.Location == "" && t.Cluster == ""
}

// Trigger is the unattended trigger that started a task, as the grant the
// verifier checked binds it (#4685): Name is "schedule/<name>" or a bare
// source ("stall-watch"), Origin is "builtin", and Stream is the report
// stream the grant binds (only ever the schedule's own name), empty when it
// binds none. The broker reads it to decide which audit stream a task may
// write (the broker's reader comes in a later #4685 change). Only
// AudienceCredentialProxy carries one.
type Trigger struct {
	Name   string `json:"name"`
	Origin string `json:"origin"`
	Stream string `json:"stream,omitempty"`
	// Script is the profile script a built-in schedule's run executes
	// (capability.Trigger.Script, #5622); empty on every other trigger.
	Script string `json:"script,omitempty"`
}

// Requester is the verified human who started the task chain (#4685, Track
// 7), as the grant the verifier checked binds it (capability.Requester):
// Backend is a gateway backend token and Subject the sender's install-salted
// pseudonym ("hmac:" plus 32 lowercase hex digits). Only
// AudienceCredentialProxy carries one.
type Requester struct {
	Backend string `json:"backend"`
	Subject string `json:"subject"`
}

// ScheduledRun is the user schedule a run belongs to (#4685, Track 7), as the
// grant binds it (capability.ScheduledRun): Origin is "user" and Schedule is
// "<namespace>/<name>". Only AudienceCredentialProxy carries one.
type ScheduledRun struct {
	Origin   string `json:"origin"`
	Schedule string `json:"schedule"`
}

// TriggerOriginBuiltin and TriggerOriginMigrated are the trigger origins a
// credential may name, lib's. Only a builtin trigger makes a report credential
// (ReportOnly) or carries PermitVCSUnattendedWrite.
const (
	TriggerOriginBuiltin  = lib.TriggerOriginBuiltin
	TriggerOriginMigrated = lib.TriggerOriginMigrated
)

// ReportTier is the tier of a report credential (#5619, ReportOnly): an
// AudienceCredentialProxy credential with no Target and a builtin Trigger,
// what an unattended task a built-in trigger started gets when it names no
// cluster. It is also the only tier a migrated trigger is carried at (#9880),
// always beside a Target. It
// confines nothing, so the broker holds it to the audit-report routes, the
// version-control read verbs for a schedule it lists, the findings read
// routes, and each helper script's own reads (sa-role-watch, the
// upgrade-readiness watch, the listing-none watch and the weekday recap), each
// for a built-in run of that one script on the helpers profile.
// A claims-only credential (ClaimsOnly), the other shape with no Target, is
// never at this tier.
// It is capability.TierUnattended and the Python verifier's REPORT_TIER: the
// built-in tier in unattended mode, and the one UnattendedMode's default
// knows. A minter with a tier table passes its own UnattendedMode, under
// which a custom tier in unattended mode carries a report credential too.
const ReportTier = "unattended"

// UnattendedMode reports whether a tier runs in unattended mode, as the
// minter's own tier table says. It decides the report credential's tier
// (ReportOnly) and every shape kept off such a tier (RepoReadOnly,
// ClaimsOnly, interactive and a scheduled run), so all of them read one
// definition. It is never a claim: the broker reads the same tiers file
// itself (agents/platform/scripts/tier_modes.py), and the worker's script-run
// check reads its own tier's mode from the operator-rendered Job template
// (#9887). taskcred has no tier table, so a nil UnattendedMode knows
// ReportTier alone.
type UnattendedMode func(tier string) bool

// unattended is m's answer for tier, or the literal ReportTier when m is nil.
func (m UnattendedMode) unattended(tier string) bool {
	if m == nil {
		return tier == ReportTier
	}
	return m(tier)
}

// ChildScriptTier is the one tier a credential's child script may appear at
// (#8282): capability.TierRead, the script child's tier.
const ChildScriptTier = "read"

// AuditReportReadTier is the one tier of an audit-report-read credential
// (AuditReportReadOnly): capability.TierRead.
const AuditReportReadTier = "read"

// Claims is a task credential's content.
type Claims struct {
	// Task is the task id: a2a.tasks.<Profile>.<Task>.… on the bus.
	Task string
	// Profile and Tier are the AgentProfile and the tier the task runs at,
	// which the verifier matches against the pod's identity.
	Profile string
	Tier    string
	// Pod and PodUID are the pod the dispatcher handed the task to, which
	// the verifier matches against the pod the cluster attests.
	Pod    string
	PodUID string

	Audience Audience
	Expires  time.Time

	// Target is for AudienceCredentialProxy only, and required there except
	// on a report credential (ReportOnly), a claims-only one (ClaimsOnly), a
	// repository-read one (RepoReadOnly) and an audit-report-read one
	// (AuditReportReadOnly).
	// It names a cluster or a project alone (#6667); see Target.
	Target *Target

	// Permits is for AudienceCredentialProxy only: each a known Permit, none
	// twice. Mint omits the claim when Permits is empty, so a credential
	// without one is the same bytes it was before the claim existed, and
	// Verify refuses the claim present but empty.
	Permits []Permit
	// Trigger is for AudienceCredentialProxy only, and optional there except
	// beside PermitVCSUnattendedWrite: set when an unattended trigger
	// started the task.
	Trigger *Trigger
	// Requester, Interactive and ScheduledRun are the run claims (#4685,
	// Track 7), for AudienceCredentialProxy only and optional there: what
	// the grant the verifier checked binds. Requester and Interactive are
	// independent; Interactive needs a Requester, and neither Interactive
	// nor ScheduledRun appears beside a Trigger or with each other. Mint
	// omits Interactive when false, so a credential has one spelling and
	// Verify refuses the claim present and anything but true. The
	// dispatcher mints them only as the verifier checked them, from what the
	// gateway claims behind its default-off A2A_MINT_RUN_CLAIMS.
	Requester    *Requester
	Interactive  bool
	ScheduledRun *ScheduledRun
	// ChildScript is for AudienceCredentialProxy only, and optional there:
	// the one profile script a script child may run (#8282), the name of an
	// entry in its profile's spec.scripts. Only at ChildScriptTier, and never
	// beside a Trigger or Interactive. Mint omits it when empty, so a
	// credential without it is the same bytes as before, and Verify refuses
	// it present and empty. The dispatcher mints it on a script child's
	// credential, from the script the gateway wrote to the child's authority
	// block, once the verifier has checked it.
	ChildScript string
	// RepoRead marks a repository-read credential (RepoReadOnly): an
	// AudienceCredentialProxy credential with no Target that the broker
	// admits on its version-control read verbs alone. It never carries
	// Permits, a Trigger, Interactive or a ScheduledRun, and is
	// never at a tier in unattended mode; a Requester may come with it. Mint writes the claim
	// only when true, and Verify refuses it present and anything but true.
	// The dispatcher mints it for a read-tier task naming no cluster of a
	// profile that set spec.repositoryReads.
	RepoRead bool
	// AuditReportRead marks an audit-report-read credential
	// (AuditReportReadOnly, docs/designs/platform-as-profile-persona.md row
	// 12): an AudienceCredentialProxy credential with no Target, at
	// AuditReportReadTier, that the broker admits on the read routes of the
	// audit-report store alone. It never carries Permits, a Trigger,
	// Interactive, a ScheduledRun, a ChildScript or RepoRead; a Requester may
	// come with it. Verify refuses the claim present and anything but true.
	// The verifiers know it one release before anything mints it: Mint
	// refuses it.
	AuditReportRead bool

	// IssuedAt, ID (the jti) and Issuer are set by Mint and read back by
	// Verify; Mint ignores what a caller puts in them.
	IssuedAt time.Time
	ID       string
	Issuer   string
}

// payload is the nats claim block, the JWT's private claims. Verify decodes it
// strictly: an unknown field is refused rather than ignored, since a field a
// verifier skips is a constraint someone believes is enforced.
type payload struct {
	Type string `json:"type"`
	// Version is jwt/v2's own: GenericClaims.Encode writes nats.version as
	// the library's JWT version (updateVersion), so every credential Mint
	// produces carries it, and Verify requires exactly that value.
	Version int      `json:"version"`
	Task    string   `json:"task"`
	Profile string   `json:"profile"`
	Tier    string   `json:"tier"`
	Pod     string   `json:"pod"`
	PodUID  string   `json:"pod_uid"`
	Target  *Target  `json:"target,omitempty"`
	Permits []Permit `json:"permits,omitempty"`
	Trigger *Trigger `json:"trigger,omitempty"`

	Requester    *Requester    `json:"requester,omitempty"`
	Interactive  bool          `json:"interactive,omitempty"`
	ScheduledRun *ScheduledRun `json:"scheduled_run,omitempty"`
	ChildScript  string        `json:"child_script,omitempty"`
	RepoRead     bool          `json:"repo_read,omitempty"`

	AuditReportRead bool `json:"audit_report_read,omitempty"`
}

// Mint signs a credential with a task-signing key.
//
// The jti is not ours to set: jwt/v2 overwrites it with a hash of the standard
// claims at encode, and sets iat to the wall clock. So the subject is a fresh
// random nonce, which makes that hash, and so the jti, unique per mint; two
// credentials minted in the same second for the same pod and deadline would
// otherwise share one.
func Mint(kp nkeys.KeyPair, c Claims) (string, error) {
	return MintWith(kp, c, nil)
}

// MintWith is Mint, with the minter's UnattendedMode for the tier rules
// (nil: ReportTier alone is in unattended mode, Mint's rule).
func MintWith(kp nkeys.KeyPair, c Claims, unattended UnattendedMode) (string, error) {
	if kp == nil {
		return "", fmt.Errorf("no task-signing key")
	}
	pub, err := kp.PublicKey()
	if err != nil {
		return "", fmt.Errorf("task-signing key: %w", err)
	}
	if !ValidPublicKey(pub) {
		return "", fmt.Errorf("task-signing key is not a cluster key (C...)")
	}
	if !c.Audience.known() {
		return "", fmt.Errorf("audience %q is not one this package mints", c.Audience)
	}
	if err := c.validate(unattended); err != nil {
		return "", err
	}
	// A project target (#6667, docs/designs/profile-reads-with-no-cluster.md
	// rows 3, 4 and 10) is minted only for a built-in schedule's own run: the
	// task carries that schedule's builtin trigger (row 4 also gives a child
	// below such a run one; this release mints the top task's alone, and a
	// child's follows). validate already refuses it with a permit; Mint also
	// refuses it under any other trigger, or none,
	// whatever its caller checked, so a child, a person's turn, a user
	// schedule's run or an event trigger never gets one from here. The
	// verifiers have read the shape since the release before this one (row
	// 19), so they are unchanged.
	if c.Target != nil && c.Target.IsProject() {
		if c.Trigger == nil || c.Trigger.Origin != TriggerOriginBuiltin || !strings.HasPrefix(c.Trigger.Name, lib.TriggerSourceSchedule+"/") {
			return "", fmt.Errorf("a project target is minted only for a built-in schedule's own run")
		}
	}
	// An audit-report-read credential is verified in this release and minted
	// in none: the broker side ships a release before anything mints it. So
	// Mint refuses the claim, whatever its caller checked, and writes no
	// audit_report_read below.
	if c.AuditReportRead {
		return "", fmt.Errorf("an audit-report-read task credential is not minted in this release")
	}
	if c.Expires.IsZero() {
		return "", fmt.Errorf("a task credential needs an expiry")
	}

	nonce := make([]byte, nonceBytes)
	if _, err := rand.Read(nonce); err != nil {
		return "", fmt.Errorf("task credential nonce: %w", err)
	}
	gc := jwt.NewGenericClaims(strings.ToLower(base32.StdEncoding.WithPadding(base32.NoPadding).EncodeToString(nonce)))
	gc.Audience = string(c.Audience)
	gc.Expires = c.Expires.Unix()
	gc.Data = map[string]interface{}{
		"type":    TokenType,
		"task":    c.Task,
		"profile": c.Profile,
		"tier":    c.Tier,
		"pod":     c.Pod,
		"pod_uid": c.PodUID,
	}
	if c.Target != nil {
		gc.Data["target"] = *c.Target
	}
	if len(c.Permits) > 0 {
		gc.Data["permits"] = slices.Clone(c.Permits)
	}
	if c.Trigger != nil {
		gc.Data["trigger"] = *c.Trigger
	}
	if c.Requester != nil {
		gc.Data["requester"] = *c.Requester
	}
	if c.Interactive {
		gc.Data["interactive"] = true
	}
	if c.ScheduledRun != nil {
		gc.Data["scheduled_run"] = *c.ScheduledRun
	}
	if c.ChildScript != "" {
		gc.Data["child_script"] = c.ChildScript
	}
	if c.RepoRead {
		gc.Data["repo_read"] = true
	}
	return gc.Encode(kp)
}

// Verify checks a credential and returns its claims. Every failure is an error
// with no claims, and the checks refuse rather than clamp: a credential that
// asks for more than the verifier allows is not trimmed to fit.
//
//   - trusted holds the public keys the verifier trusts, at most
//     MaxTrustedKeys, each a task-signing key. The issuer must be one of them;
//     jwt/v2 checks the signature against whatever issuer the token names, so
//     the issuer check is what makes the signature mean anything.
//   - aud must be a known audience, and the credential's must equal it.
//   - exp must be after now-skew, and no further than maxLifetime+skew past
//     now. A credential minted for longer than the verifier's ceiling is
//     refused, not shortened.
//   - iat may not be after now+skew or after exp, and exp-iat, the
//     credential's own span, is held to maxLifetime+skew as well.
//   - task, profile, tier and pod must be single subject tokens (dot-free
//     DNS-1123 labels: no ".", "*", ">" or whitespace, at most 63 bytes), and
//     pod_uid a bounded UID.
//   - target, permits and trigger may appear only under
//     AudienceCredentialProxy; permits, when present, is a non-empty list of
//     known permits, none twice; and an AudienceCredentialProxy credential
//     with no target must be a report credential (ReportOnly: a tier in
//     unattended mode and a builtin trigger), a claims-only one (ClaimsOnly: a
//     requester and interactive, no permit, trigger or scheduled run, at
//     any other tier), a repository-read one (RepoReadOnly) or an
//     audit-report-read one (AuditReportReadOnly).
//   - PermitVCSUnattendedWrite needs a builtin schedule/<name> trigger that
//     binds its stream, and never appears beside PermitVCSProposalCreate.
//   - a migrated trigger (#9880) is schedule/<name> with no stream or
//     script, only at ReportTier, never beside a requester, and with no
//     target it is refused, since it is no report credential.
//   - requester, interactive and scheduled_run, like trigger, may appear
//     only under AudienceCredentialProxy; interactive, when present, is true
//     and needs a requester; neither interactive nor scheduled_run appears
//     beside a trigger, with each other, or at a tier in unattended mode.
//   - child_script, likewise only under AudienceCredentialProxy, is a valid
//     script name, only at ChildScriptTier, never beside trigger or
//     interactive, and never present and empty.
//   - repo_read, when present, is true, under AudienceCredentialProxy, with
//     no target, permit, trigger, interactive or scheduled_run,
//     and never at a tier in unattended mode.
//   - audit_report_read, when present, is true, under
//     AudienceCredentialProxy, at AuditReportReadTier, with no target,
//     permit, trigger, interactive, scheduled_run, child_script or
//     repo_read.
//
// A tier is in unattended mode when it is ReportTier: Verify has no tier
// table. VerifyWith takes one.
func Verify(token string, trusted []string, aud Audience, now time.Time, maxLifetime, skew time.Duration) (Claims, error) {
	return VerifyWith(token, trusted, aud, now, maxLifetime, skew, nil)
}

// VerifyWith is Verify, with the verifier's UnattendedMode for the tier rules
// (nil: ReportTier alone is in unattended mode, Verify's rule). A minter that
// reads back what it minted with MintWith passes the same one.
func VerifyWith(token string, trusted []string, aud Audience, now time.Time, maxLifetime, skew time.Duration, unattended UnattendedMode) (Claims, error) {
	if !aud.known() {
		return Claims{}, fmt.Errorf("audience %q is not one this package verifies", aud)
	}
	if len(trusted) == 0 {
		return Claims{}, fmt.Errorf("no task-signing key is trusted")
	}
	if len(trusted) > MaxTrustedKeys {
		return Claims{}, fmt.Errorf("%d task-signing keys are trusted; at most %d (the current one and the one it replaces)", len(trusted), MaxTrustedKeys)
	}
	for _, k := range trusted {
		if !ValidPublicKey(k) {
			return Claims{}, fmt.Errorf("trusted key %q is not a task-signing public key (C...)", k)
		}
	}
	if maxLifetime <= 0 || skew < 0 {
		return Claims{}, fmt.Errorf("a verifier needs a positive maximum lifetime and a non-negative skew")
	}

	if err := checkHeader(token); err != nil {
		return Claims{}, err
	}
	gc, err := jwt.DecodeGeneric(token)
	if err != nil {
		return Claims{}, fmt.Errorf("task credential: %w", err)
	}
	if !ValidPublicKey(gc.Issuer) || !slices.Contains(trusted, gc.Issuer) {
		return Claims{}, fmt.Errorf("task credential is signed by %q, which is not a trusted task-signing key", gc.Issuer)
	}
	if err := checkStrictClaims(token); err != nil {
		return Claims{}, err
	}

	p, err := decodePayload(gc.Data)
	if err != nil {
		return Claims{}, err
	}
	if err := checkTargetKeys(gc.Data); err != nil {
		return Claims{}, err
	}
	// Mint omits an empty permits claim, so one that is present and empty
	// (or null) wasn't minted here: one credential has one spelling.
	if _, present := gc.Data["permits"]; present && len(p.Permits) == 0 {
		return Claims{}, fmt.Errorf("task credential permits is present but empty")
	}
	// The same for child_script: Mint writes it only when set.
	if _, present := gc.Data["child_script"]; present && p.ChildScript == "" {
		return Claims{}, fmt.Errorf("task credential child_script is present but empty")
	}
	// The same for interactive: Mint writes it only when true.
	if v, present := gc.Data["interactive"]; present && v != true {
		return Claims{}, fmt.Errorf("task credential interactive is present and not true")
	}
	// And for repo_read.
	if v, present := gc.Data["repo_read"]; present && v != true {
		return Claims{}, fmt.Errorf("task credential repo_read is present and not true")
	}
	// And for audit_report_read.
	if v, present := gc.Data["audit_report_read"]; present && v != true {
		return Claims{}, fmt.Errorf("task credential audit_report_read is present and not true")
	}
	if p.Type != TokenType {
		return Claims{}, fmt.Errorf("token type %q is not a task credential", p.Type)
	}
	if p.Version != jwtClaimsVersion {
		return Claims{}, fmt.Errorf("task credential claims version %d, want %d (jwt/v2's)", p.Version, jwtClaimsVersion)
	}

	// aud is known (checked first thing), so equality also refuses a
	// credential naming an unknown audience.
	got := Audience(gc.Audience)
	if got != aud {
		return Claims{}, fmt.Errorf("task credential is for %q, not %q", got, aud)
	}

	if gc.Expires == 0 {
		return Claims{}, fmt.Errorf("task credential has no expiry")
	}
	exp := time.Unix(gc.Expires, 0)
	if !exp.After(now.Add(-skew)) {
		return Claims{}, fmt.Errorf("task credential expired at %s", exp.UTC().Format(time.RFC3339))
	}
	if exp.Sub(now) > maxLifetime+skew {
		return Claims{}, fmt.Errorf("task credential expires %s from now, past the %s ceiling; refused rather than shortened", exp.Sub(now).Round(time.Second), maxLifetime)
	}
	if gc.IssuedAt == 0 {
		return Claims{}, fmt.Errorf("task credential has no issue time")
	}
	iat := time.Unix(gc.IssuedAt, 0)
	if iat.After(now.Add(skew)) || iat.After(exp) {
		return Claims{}, fmt.Errorf("task credential was issued at %s, after now or after its expiry", iat.UTC().Format(time.RFC3339))
	}
	// The credential's own span, as well as what is left of it: a credential
	// minted for longer than the ceiling is refused even once enough of it
	// has passed that exp-now fits. The same skew as above, so a minter whose
	// clock is ahead by less than the skew isn't refused for it.
	if exp.Sub(iat) > maxLifetime+skew {
		return Claims{}, fmt.Errorf("task credential spans %s from issue to expiry, past the %s ceiling; refused rather than shortened", exp.Sub(iat).Round(time.Second), maxLifetime)
	}
	if gc.NotBefore != 0 && time.Unix(gc.NotBefore, 0).After(now.Add(skew)) {
		return Claims{}, fmt.Errorf("task credential is not valid yet")
	}
	if gc.ID == "" || gc.Subject == "" {
		return Claims{}, fmt.Errorf("task credential has no jti or no subject")
	}

	c := Claims{
		Task:         p.Task,
		Profile:      p.Profile,
		Tier:         p.Tier,
		Pod:          p.Pod,
		PodUID:       p.PodUID,
		Audience:     got,
		Expires:      exp,
		Target:       p.Target,
		Permits:      p.Permits,
		Trigger:      p.Trigger,
		Requester:    p.Requester,
		Interactive:  p.Interactive,
		ScheduledRun: p.ScheduledRun,
		ChildScript:  p.ChildScript,
		RepoRead:     p.RepoRead,
		IssuedAt:     iat,
		ID:           gc.ID,
		Issuer:       gc.Issuer,

		AuditReportRead: p.AuditReportRead,
	}
	if err := c.validate(unattended); err != nil {
		return Claims{}, err
	}
	return c, nil
}

// validate is the shape check Mint and Verify share, with the tier rules
// read through unattended.
func (c Claims) validate(unattended UnattendedMode) error {
	for _, f := range []struct{ name, value string }{
		{"task", c.Task},
		{"profile", c.Profile},
		{"tier", c.Tier},
		{"pod", c.Pod},
	} {
		if !lib.ValidSubjectToken(f.value) {
			return fmt.Errorf("task credential %s %q is not a single subject token (a dot-free DNS-1123 label)", f.name, f.value)
		}
	}
	if !validUID(c.PodUID) {
		return fmt.Errorf("task credential pod_uid %q is not a UID", c.PodUID)
	}
	if c.Target != nil {
		if c.Audience != AudienceCredentialProxy {
			return fmt.Errorf("a %q task credential may not carry a target; only %q confines one", c.Audience, AudienceCredentialProxy)
		}
		// Two shapes (#6667): {project, location, cluster} or {project}. A
		// target with only one of location and cluster is neither, so both
		// are checked unless both are empty.
		fields := []struct{ name, value string }{{"project", c.Target.Project}}
		if !c.Target.IsProject() {
			fields = append(fields, struct{ name, value string }{"location", c.Target.Location}, struct{ name, value string }{"cluster", c.Target.Cluster})
		}
		for _, f := range fields {
			if !validTargetField(f.value) {
				return fmt.Errorf("task credential target %s %q is empty, too long or not printable", f.name, f.value)
			}
		}
		// A permit is a write grant, and a project task writes nothing but
		// its report stream, which needs no permit (#7260 row 2). The rule
		// is new: no other permit depends on the target.
		if c.Target.IsProject() && len(c.Permits) > 0 {
			return fmt.Errorf("a task credential with a project target may not carry permits")
		}
	}
	if len(c.Permits) > 0 {
		// The same rule as Target: the callout enforces no permit, so a nats
		// credential carrying one would be a claim nobody checks.
		if c.Audience != AudienceCredentialProxy {
			return fmt.Errorf("a %q task credential may not carry permits; only %q enforces them", c.Audience, AudienceCredentialProxy)
		}
		seen := map[Permit]bool{}
		for _, p := range c.Permits {
			if !p.known() {
				return fmt.Errorf("task credential permit %q is not one this package knows", p)
			}
			if seen[p] {
				return fmt.Errorf("task credential permit %q appears twice", p)
			}
			seen[p] = true
		}
	}
	if c.Trigger != nil {
		if c.Audience != AudienceCredentialProxy {
			return fmt.Errorf("a %q task credential may not carry a trigger; only %q does", c.Audience, AudienceCredentialProxy)
		}
		if err := c.Trigger.validate(); err != nil {
			return err
		}
		// A migrated schedule's trigger (#9880) is minted at the unattended
		// tier only, as the capability grant that binds it is. Its shape (no
		// stream, no script) is Trigger.validate's.
		if c.Trigger.Origin == TriggerOriginMigrated && c.Tier != ReportTier {
			return fmt.Errorf("a %q trigger is carried at tier %q only, not %q", TriggerOriginMigrated, ReportTier, c.Tier)
		}
	}
	if err := c.validateRunClaims(unattended); err != nil {
		return err
	}
	if err := c.validateChildScript(); err != nil {
		return err
	}
	if err := c.validateRepoRead(unattended); err != nil {
		return err
	}
	if err := c.validateAuditReportRead(); err != nil {
		return err
	}
	if slices.Contains(c.Permits, PermitVCSUnattendedWrite) {
		if slices.Contains(c.Permits, PermitVCSProposalCreate) {
			return fmt.Errorf("a task credential may not carry both %q and %q", PermitVCSUnattendedWrite, PermitVCSProposalCreate)
		}
		if !unattendedWriteTrigger(c.Trigger) {
			return fmt.Errorf("task credential permit %q needs a builtin %s/<name> trigger that binds its stream", PermitVCSUnattendedWrite, lib.TriggerSourceSchedule)
		}
	}
	// A proxy credential with no target confines nothing, so only four
	// shapes may omit it: a report credential, a claims-only credential, a
	// repository-read credential and an audit-report-read credential. The
	// Python verifier's rule, held here too so Mint never makes a shape the
	// broker refuses (#5619, #5624, #8290).
	if c.Audience == AudienceCredentialProxy && c.Target == nil && !c.ReportOnly(unattended) && !c.ClaimsOnly(unattended) && !c.RepoReadOnly(unattended) && !c.AuditReportReadOnly() {
		return fmt.Errorf("a %q task credential names no target; only a task at an unattended-mode tier started by a builtin trigger, an interactive one naming its requester and nothing else, a repository-read one or an audit-report-read one may omit it", AudienceCredentialProxy)
	}
	return nil
}

// validateAuditReportRead holds audit_report_read to its one shape
// (AuditReportReadOnly), so Verify never takes a credential that claims it
// beside anything that would widen what the broker admits it to: a target, a
// permit (the credential never writes), a trigger or a scheduled run (a task
// that a schedule started), a child script, interactive, repo_read, or any
// tier but AuditReportReadTier. A requester may come with it. The shape does
// not say that its task is a top-level task: the credential has no claim for
// that, and the minter is what must hold it.
func (c Claims) validateAuditReportRead() error {
	if !c.AuditReportRead {
		return nil
	}
	switch {
	case c.Audience != AudienceCredentialProxy:
		return fmt.Errorf("a %q task credential may not carry audit_report_read; only %q does", c.Audience, AudienceCredentialProxy)
	case c.Target != nil:
		return fmt.Errorf("an audit-report-read task credential names a target")
	case len(c.Permits) > 0:
		return fmt.Errorf("an audit-report-read task credential carries a permit")
	case c.Trigger != nil:
		return fmt.Errorf("an audit-report-read task credential names a trigger")
	case c.Interactive || c.ScheduledRun != nil:
		return fmt.Errorf("an audit-report-read task credential is interactive or names a scheduled run")
	case c.ChildScript != "":
		return fmt.Errorf("an audit-report-read task credential names a child script")
	case c.RepoRead:
		return fmt.Errorf("an audit-report-read task credential claims repo_read")
	case c.Tier != AuditReportReadTier:
		return fmt.Errorf("an audit-report-read task credential is at tier %q, not %q", c.Tier, AuditReportReadTier)
	}
	return nil
}

// AuditReportReadOnly reports whether c is an audit-report-read credential
// (docs/designs/platform-as-profile-persona.md row 12): a proxy credential
// with no target that claims audit_report_read and carries no permit,
// trigger, interactive, scheduled run, child script or repo_read, at
// AuditReportReadTier. It confines no cluster; the broker admits it on the
// read routes of the audit-report store alone and on no other route. Stated
// in full, as RepoReadOnly is, so a later change to validateAuditReportRead
// cannot widen it.
func (c Claims) AuditReportReadOnly() bool {
	return c.Audience == AudienceCredentialProxy && c.Target == nil && c.AuditReportRead &&
		len(c.Permits) == 0 && c.Trigger == nil && !c.Interactive && c.ScheduledRun == nil &&
		c.ChildScript == "" && !c.RepoRead && c.Tier == AuditReportReadTier
}

// validateRepoRead holds repo_read to its one shape (RepoReadOnly), so Mint
// never makes, and Verify never takes, a credential that claims it beside
// anything that would widen what the broker admits it to: a target, a permit
// (a repository-read credential never writes), a trigger, interactive, a
// scheduled run, or a tier in unattended mode. A requester may come with it:
// a task below a person's turn carries one.
func (c Claims) validateRepoRead(unattended UnattendedMode) error {
	if !c.RepoRead {
		return nil
	}
	switch {
	case c.Audience != AudienceCredentialProxy:
		return fmt.Errorf("a %q task credential may not carry repo_read; only %q does", c.Audience, AudienceCredentialProxy)
	case c.Target != nil:
		return fmt.Errorf("a repository-read task credential names a target")
	case len(c.Permits) > 0:
		return fmt.Errorf("a repository-read task credential carries a permit")
	case c.Trigger != nil:
		return fmt.Errorf("a repository-read task credential names a trigger")
	case c.Interactive || c.ScheduledRun != nil:
		return fmt.Errorf("a repository-read task credential is interactive or names a scheduled run")
	case unattended.unattended(c.Tier):
		return fmt.Errorf("a repository-read task credential is at tier %q, an unattended-mode tier", c.Tier)
	case c.ChildScript != "":
		// A script child is held to its cluster (validateChildScript); a
		// repository-read credential names none.
		return fmt.Errorf("a repository-read task credential names a child script")
	}
	return nil
}

// ReportOnly reports whether c is a report credential (#5619): a proxy
// credential with no target, at a tier in unattended mode (unattended; nil:
// ReportTier), that a builtin trigger started (a migrated schedule's run,
// #9880, binds no report stream, so it is none). It confines no cluster, and
// the broker holds it to the audit-report routes, the version-control read
// verbs for a schedule it lists, the findings read routes, the two findings
// write routes, and each helper script's own reads (sa-role-watch, the
// upgrade-readiness watch, the listing-none watch and the weekday recap),
// each for a built-in run of that one script on the helpers profile.
func (c Claims) ReportOnly(unattended UnattendedMode) bool {
	return c.Audience == AudienceCredentialProxy && c.Target == nil && unattended.unattended(c.Tier) && c.Trigger != nil && c.Trigger.Origin == TriggerOriginBuiltin && !c.RepoRead && !c.AuditReportRead
}

// RepoReadOnly reports whether c is a repository-read credential (#8290): a
// proxy credential with no target that claims repo_read and carries no
// permit, trigger, interactive, scheduled run or child script, at any tier not
// in unattended mode (unattended; nil: ReportTier). It confines no cluster; the broker admits it on its
// version-control read verbs alone and on no other route. Stated in full, as
// ClaimsOnly is, so a later change to validateRepoRead cannot widen it.
func (c Claims) RepoReadOnly(unattended UnattendedMode) bool {
	return c.Audience == AudienceCredentialProxy && c.Target == nil && c.RepoRead &&
		len(c.Permits) == 0 && c.Trigger == nil && !c.Interactive && c.ScheduledRun == nil &&
		c.ChildScript == "" && !c.AuditReportRead && !unattended.unattended(c.Tier)
}

// ClaimsOnly reports whether c is a claims-only credential (#5624, Track 7):
// a proxy credential with no target that carries a person's own turn's run
// claims and nothing else. It names its Requester and is Interactive, and
// carries no Permits, no Trigger, no ScheduledRun and no ChildScript, at any tier not
// in unattended mode (unattended; nil: ReportTier). It confines no cluster and grants nothing: every reader treats
// its holder as a pod with no task, bound to its pod, UID, profile and tier.
// The checks are stated here in full, not left to validateRunClaims, so a
// later change there cannot widen what may omit a target.
func (c Claims) ClaimsOnly(unattended UnattendedMode) bool {
	return c.Audience == AudienceCredentialProxy && c.Target == nil &&
		c.Requester != nil && c.Interactive &&
		len(c.Permits) == 0 && c.Trigger == nil && c.ScheduledRun == nil && c.ChildScript == "" &&
		!c.RepoRead && !c.AuditReportRead && !unattended.unattended(c.Tier)
}

// validateRunClaims holds the run claims (#4685, Track 7) to the rules the
// grant that binds them holds (capability.Entry.Validate), so Mint never
// makes, and Verify never takes, a credential no grant could have permitted:
// only AudienceCredentialProxy carries them, as with trigger; each is in its
// shape; interactive needs a requester and comes with no trigger and no
// scheduled run; a scheduled run comes with no trigger; and neither is at a
// tier in unattended mode (unattended; nil: ReportTier, capability.TierUnattended).
// Requester alone, or beside a scheduled run, is fine: it never implies interactive.
func (c Claims) validateRunClaims(unattended UnattendedMode) error {
	if c.Requester == nil && !c.Interactive && c.ScheduledRun == nil {
		return nil
	}
	if c.Audience != AudienceCredentialProxy {
		return fmt.Errorf("a %q task credential may not carry a requester, interactive or a scheduled run; only %q does", c.Audience, AudienceCredentialProxy)
	}
	switch {
	case c.Interactive && c.Requester == nil:
		return fmt.Errorf("task credential is interactive and names no requester")
	case c.Interactive && c.Trigger != nil:
		return fmt.Errorf("task credential is interactive and names a trigger")
	case c.Interactive && c.ScheduledRun != nil:
		return fmt.Errorf("task credential is interactive and names a scheduled run")
	case c.ScheduledRun != nil && c.Trigger != nil:
		return fmt.Errorf("task credential names both a scheduled run and a trigger")
	case c.Requester != nil && c.Trigger != nil && c.Trigger.Origin == TriggerOriginMigrated:
		// A migrated schedule's run carries no run claims (#9880).
		return fmt.Errorf("task credential names a requester beside a %q trigger", TriggerOriginMigrated)
	case (c.Interactive || c.ScheduledRun != nil) && unattended.unattended(c.Tier):
		return fmt.Errorf("task credential is interactive or names a scheduled run at tier %q, an unattended-mode tier", c.Tier)
	}
	if c.Requester != nil {
		if err := lib.ValidateRequester(c.Requester.Backend, c.Requester.Subject); err != nil {
			return fmt.Errorf("task credential %w", err)
		}
	}
	if c.ScheduledRun != nil {
		if err := lib.ValidateScheduledRun(c.ScheduledRun.Origin, c.ScheduledRun.Schedule); err != nil {
			return fmt.Errorf("task credential %w", err)
		}
	}
	return nil
}

// validateChildScript is the child-script claim's rule (#8282): only
// AudienceCredentialProxy carries one, at ChildScriptTier, never beside a
// trigger or interactive, and in lib.ValidateChildScript's shape.
func (c Claims) validateChildScript() error {
	if c.ChildScript == "" {
		return nil
	}
	switch {
	case c.Audience != AudienceCredentialProxy:
		return fmt.Errorf("a %q task credential may not carry a child script; only %q does", c.Audience, AudienceCredentialProxy)
	case c.Tier != ChildScriptTier:
		return fmt.Errorf("task credential names a child script at a tier that is not %q", ChildScriptTier)
	case c.Trigger != nil:
		return fmt.Errorf("task credential names both a child script and a trigger")
	case c.Interactive:
		return fmt.Errorf("task credential is interactive and names a child script")
	case c.RepoRead:
		// Refused here as well as in validateRepoRead, so neither check
		// alone decides it.
		return fmt.Errorf("task credential names both a child script and repo_read")
	}
	if err := lib.ValidateChildScript(c.ChildScript); err != nil {
		return fmt.Errorf("task credential %w", err)
	}
	return nil
}

// validate is a trigger's shape check, lib.ValidateTrigger's.
func (t Trigger) validate() error {
	if err := lib.ValidateTrigger(t.Name, t.Origin, t.Stream, t.Script); err != nil {
		return fmt.Errorf("task credential %w", err)
	}
	return nil
}

// checkHeader refuses anything but the v2 nkey algorithm. jwt/v2 also decodes
// the v1 "ed25519" header, which signs only the payload; a task credential has
// only ever been v2, so accepting v1 would be a second signing input for no
// reason.
func checkHeader(token string) error {
	head, _, ok := strings.Cut(token, ".")
	if !ok {
		return fmt.Errorf("task credential is not a JWT")
	}
	raw, err := base64.RawURLEncoding.DecodeString(head)
	if err != nil {
		return fmt.Errorf("task credential header: %w", err)
	}
	var h jwt.Header
	if err := json.Unmarshal(raw, &h); err != nil {
		return fmt.Errorf("task credential header: %w", err)
	}
	if h.Algorithm != jwt.AlgorithmNkey || strings.ToUpper(h.Type) != jwt.TokenTypeJwt {
		return fmt.Errorf("task credential header names %q/%q, want %q/%q", h.Type, h.Algorithm, jwt.TokenTypeJwt, jwt.AlgorithmNkey)
	}
	return nil
}

// The claim keys a credential may carry, exactly as spelled: the standard
// claims jwt/v2's ClaimsData emits, the nats block's fields, the target's,
// the trigger's, the requester's and the scheduled run's. permits is a list of strings, so it has no keys of its own.
var (
	topLevelClaims = map[string]bool{"jti": true, "iat": true, "iss": true, "name": true, "sub": true, "aud": true, "exp": true, "nbf": true, "nats": true}
	natsClaims     = map[string]bool{"type": true, "version": true, "task": true, "profile": true, "tier": true, "pod": true, "pod_uid": true, "target": true, "permits": true, "trigger": true,
		"requester": true, "interactive": true, "scheduled_run": true, "child_script": true, "repo_read": true, "audit_report_read": true}
	targetClaims       = map[string]bool{"project": true, "location": true, "cluster": true}
	triggerClaims      = map[string]bool{"name": true, "origin": true, "stream": true, "script": true}
	requesterClaims    = map[string]bool{"backend": true, "subject": true}
	scheduledRunClaims = map[string]bool{"origin": true, "schedule": true}
)

// checkStrictClaims re-reads the raw payload segment before anything trusts
// the decoded claims. encoding/json matches keys case-insensitively and lets
// the last of two equal keys win, and jwt/v2 ignores keys it doesn't know, so
// {"aud":"credential-proxy","AUD":"nats"} would decode as a nats credential
// here while a verifier reading exact keys (the credential proxy's) read it as
// a proxy one. So, at every level: no key twice, no key that is an allowed key
// in another case; and at the top level no key outside the standard claims and
// nats. Unknown keys inside nats are refused by decodePayload.
func checkStrictClaims(token string) error {
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return fmt.Errorf("task credential is not a JWT")
	}
	raw, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return fmt.Errorf("task credential payload: %w", err)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	if err := strictValue(dec, ""); err != nil {
		return fmt.Errorf("task credential payload: %w", err)
	}
	if _, err := dec.Token(); err != io.EOF {
		return fmt.Errorf("task credential payload: trailing data")
	}
	return nil
}

// strictValue walks one JSON value; path names the object it is in ("" for
// the top level, "nats", "nats.target").
func strictValue(dec *json.Decoder, path string) error {
	tok, err := dec.Token()
	if err != nil {
		return err
	}
	switch tok {
	case json.Delim('{'):
		allowed := map[string]map[string]bool{"": topLevelClaims, "nats": natsClaims, "nats.target": targetClaims, "nats.trigger": triggerClaims,
			"nats.requester": requesterClaims, "nats.scheduled_run": scheduledRunClaims}[path]
		seen := map[string]bool{}
		for dec.More() {
			kt, err := dec.Token()
			if err != nil {
				return err
			}
			key := kt.(string)
			if seen[key] {
				return fmt.Errorf("key %q appears twice", key)
			}
			seen[key] = true
			if allowed != nil && !allowed[key] {
				if foldsTo(allowed, key) {
					return fmt.Errorf("key %q is an allowed key in the wrong case", key)
				}
				if path == "" {
					return fmt.Errorf("unknown top-level claim %q", key)
				}
			}
			child := key
			if path != "" {
				child = path + "." + key
			}
			if err := strictValue(dec, child); err != nil {
				return err
			}
		}
		_, err := dec.Token()
		return err
	case json.Delim('['):
		for dec.More() {
			if err := strictValue(dec, path+"[]"); err != nil {
				return err
			}
		}
		_, err := dec.Token()
		return err
	}
	return nil
}

// checkTargetKeys holds the raw target claim to one of its two key sets
// (#6667): {project, location, cluster} or {project}. Decoding reads an
// absent key and an empty one alike, so without this a target written
// {"project": "p", "location": "", "cluster": ""} would read as a project
// target. Mint writes neither key empty, so one credential has one spelling.
// The value checks are validate's.
func checkTargetKeys(nats map[string]interface{}) error {
	raw, present := nats["target"]
	if !present {
		return nil
	}
	t, ok := raw.(map[string]interface{})
	if !ok {
		// decodePayload refused every other non-null value already; a null
		// decodes as no target, as before.
		return nil
	}
	_, hasLocation := t["location"]
	_, hasCluster := t["cluster"]
	_, hasProject := t["project"]
	switch {
	case !hasProject:
		return fmt.Errorf("task credential target names no project")
	case hasLocation != hasCluster:
		return fmt.Errorf("task credential target carries one of location and cluster; a target names both or neither")
	case hasLocation:
		for _, k := range []string{"location", "cluster"} {
			if v, _ := t[k].(string); v == "" {
				return fmt.Errorf("task credential target %s is present but empty", k)
			}
		}
	}
	return nil
}

// foldsTo reports whether key equals an allowed key under case folding.
func foldsTo(allowed map[string]bool, key string) bool {
	for k := range allowed {
		if strings.EqualFold(k, key) {
			return true
		}
	}
	return false
}

// decodePayload reads the nats claim block into payload, refusing unknown
// fields.
func decodePayload(data map[string]interface{}) (payload, error) {
	raw, err := json.Marshal(data)
	if err != nil {
		return payload{}, fmt.Errorf("task credential claims: %w", err)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	var p payload
	if err := dec.Decode(&p); err != nil {
		return payload{}, fmt.Errorf("task credential claims: %w", err)
	}
	return p, nil
}

// validUID accepts lowercase alphanumerics and dashes. Kubernetes UIDs are
// lowercase hex and dashes, a subset; the check is the wider set because it is
// a shape bound, not a UID parser, and the callout compares the claim to the
// attested UID byte for byte anyway.
func validUID(s string) bool {
	if s == "" || len(s) > maxPodUID {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !(c >= 'a' && c <= 'z' || c >= '0' && c <= '9' || c == '-') {
			return false
		}
	}
	return true
}

// validTargetField accepts a bounded, non-empty, printable value with no
// whitespace: project ids, locations and cluster names, which the proxy
// compares byte for byte.
func validTargetField(s string) bool {
	if s == "" || len(s) > maxTargetField {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] <= ' ' || s[i] > '~' {
			return false
		}
	}
	return true
}
