#!/usr/bin/env python3
"""The credential proxy's verifier for task credentials (#3889).

The dispatcher signs one credential per task with the task-signing key, in the
format ``a2a/taskcred`` defines (``Mint``, ``Verify``). The auth callout verifies
the ``nats`` audience in Go; this module verifies the ``credential-proxy``
audience in Python, for the broker, which is a Python process and cannot
import the Go package. So this is a second implementation of
``taskcred.Verify``, and the rule for it is parity or stricter, never laxer:

  * Every input ``taskcred.Verify`` refuses, this refuses. The golden fixtures
    in ``a2a/taskcred/testdata/credential_proxy_fixtures.json`` are minted and
    verified by the Go package (``go test ./taskcred -run
    TestCredentialProxyFixtures -update-proxy-fixtures`` regenerates them) and
    verified again here by ``test_task_credential.py``, so the two verifiers
    are held to one verdict per token.
  * ``target`` is ``{project, location, cluster}`` or ``{project}`` (#6667),
    and is required except on a report credential, a claims-only one, a
    repository-read one and an audit-report-read one (a proxy credential with
    no target confines nothing; see ``TaskClaims.report_only``,
    ``TaskClaims.claims_only``, ``TaskClaims.repo_read_only`` and
    ``TaskClaims.audit_report_read_only``), and Go holds the same rule, so the
    dispatcher never mints one this refuses.
  * A report credential is at a tier whose mode is unattended, and no other
    targetless shape, interactive claim or scheduled run is (``unattended``).
    The mode is the tiers file's (``tier_modes``), which Go's minter reads
    from its own config. With no file, only the built-in ``unattended`` tier
    is in that mode, which is the golden fixtures' setting.
  * Where this is stricter it says so: base64url must be canonical, the header
    must carry exactly ``typ`` and ``alg``, and a JSON ``null`` is refused where
    Go would read the zero value (a null target included). Each of those is a
    fixture with ``go_ok`` and ``proxy_ok`` apart. A trusted key is an Ed25519
    cluster key only, where Go (nkeys v0.5) also takes an ML-DSA cluster key; a
    test on each side holds that.

The credential authenticates nothing by itself. The broker binds it to the pod
the API server attested by TokenReview (pod name and UID) and to that pod's
ServiceAccount's (profile, tier) entry in the operator-rendered identity map;
``bind`` is that check. Nothing here logs the token; callers log its ``jti``.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field as dataclass_field
from typing import Any, Iterable, Mapping

# The Ed25519 primitive. The credential-proxy image installs `cryptography`
# from deploy/docker/credential-proxy-requirements.in, which names it for this
# module; requirements-test.txt names it for the test sweep.
# Imported at module scope on purpose: credential_proxy imports this module
# only when the profile role is configured (build_authenticator,
# build_profile_gate and ProfileTaskGate), so a broker
# without that role never needs the package, and one with it fails at start
# rather than refusing every task credential with an ImportError.
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

import tier_modes

# The audience this verifier is for. taskcred.AudienceCredentialProxy.
AUDIENCE = "credential-proxy"

# taskcred.TokenType: the nats.type claim that says the JWT was minted as a
# task credential rather than as any other jwt/v2 claim set.
TOKEN_TYPE = "kube-agents-task"

# jwt/v2's own nats.version, which GenericClaims.Encode writes into every
# credential (taskcred's jwtClaimsVersion).
JWT_CLAIMS_VERSION = 2

# The v2 header jwt/v2 writes. The v1 algorithm, "ed25519", signs the payload
# segment alone; taskcred refuses it and so does this.
HEADER_ALGORITHM = "ed25519-nkey"
HEADER_TYPE = "JWT"

# taskcred.MaxTrustedKeys: the current key and the one it replaces.
MAX_TRUSTED_KEYS = 2

# The clock skew allowed against the minter, the callout's
# taskCredentialSkew. One value for both verifiers, so a credential the
# callout accepts at one instant the proxy accepts too.
SKEW_SECONDS = 30

# The callout's defaultTaskCredentialMaxLifetime and its ceiling
# (maxTaskCredentialMaxLifetime). A2A_TASK_CREDENTIAL_MAX_LIFETIME is parsed
# exactly as ParseTaskCredentialMaxLifetime parses it.
DEFAULT_MAX_LIFETIME_SECONDS = 6 * 60 * 60
MAX_MAX_LIFETIME_SECONDS = 7 * 24 * 60 * 60

# A bound on what is decoded at all. A minted credential is well under 1 KiB;
# this is the header value's ceiling, checked before any base64.
MAX_TOKEN_BYTES = 8192

# taskcred's shape bounds: maxPodUID, maxTargetField, and lib.ValidSubjectToken's
# 63-byte DNS-1123 label.
MAX_POD_UID = 64
MAX_TARGET_FIELD = 128
MAX_LABEL = 63

# The nkey public-key encoding (github.com/nats-io/nkeys): base32 (standard
# alphabet, no padding) of a prefix byte, the 32-byte Ed25519 key, and a CRC-16
# (XMODEM) of those 33 bytes, little-endian. The task-signing key is a cluster
# key, prefix byte 2<<3, which encodes as a leading "C".
NKEY_PREFIX_CLUSTER = 2 << 3
NKEY_PUBLIC_LENGTH = 56
NKEY_RAW_LENGTH = 35
ED25519_PUBLIC_LENGTH = 32
ED25519_SIGNATURE_LENGTH = 64

# The claim keys a credential may carry, exactly as spelled, at each level:
# taskcred's topLevelClaims, natsClaims, targetClaims and triggerClaims. A key outside the set
# is refused at every level (taskcred refuses an unknown nats or target key in
# decodePayload, and a case variant of an allowed one in checkStrictClaims).
TOP_LEVEL_CLAIMS = frozenset({"jti", "iat", "iss", "name", "sub", "aud", "exp", "nbf", "nats"})
NATS_CLAIMS = frozenset({
    "type", "version", "task", "profile", "tier", "pod", "pod_uid", "target", "trigger", "permits",
    "requester", "interactive", "scheduled_run", "child_script", "repo_read", "audit_report_read",
})
# Every nats key but target, trigger, permits and the run claims is required. Permits is
# taskcred's Permits, which Mint omits when there is none (#3993). Target may be
# absent only on a report credential (below), a claims-only one
# (``TaskClaims.claims_only``), a repository-read one
# (``TaskClaims.repo_read_only``) or an audit-report-read one
# (``TaskClaims.audit_report_read_only``), in Go as here. Trigger is optional
# in both, except beside PERMIT_VCS_UNATTENDED_WRITE.
NATS_REQUIRED = frozenset({"type", "version", "task", "profile", "tier", "pod", "pod_uid"})
# A report credential (#5619): a proxy credential with no target, which only an
# unattended task started by a builtin trigger may carry; a migrated schedule's
# run (#9880) always names a target. A fleet audit names no
# cluster, so it confines nothing; the broker admits it to the audit-report
# routes alone (credential_proxy.REPORT_CREDENTIAL_ROUTES) and refuses it on
# every other route, /v1/exec and the relays included. It is at a tier whose
# mode is unattended (``unattended``): the built-in one, REPORT_TIER
# (capability.TierUnattended), or one the tiers file defines in that mode. A
# claims-only credential (#5624), the other shape with no target, is never at
# such a tier.
REPORT_TIER = "unattended"
TARGET_CLAIMS = frozenset({"project", "location", "cluster"})
# The keys a target must carry: a project target is {project} alone (#6667).
# The release before required every key of TARGET_CLAIMS.
TARGET_REQUIRED = ("project",)
TRIGGER_CLAIMS = frozenset({"name", "origin", "stream", "script"})
TRIGGER_REQUIRED = frozenset({"name", "origin"})
# taskcred.TriggerOriginBuiltin and TriggerOriginMigrated: the origins a trigger
# may name (#4685, #9880). A migrated schedule's trigger is schedule/<name>, binds
# no stream and no script, and is carried at REPORT_TIER (unattended) only; it
# never makes a report credential or carries the unattended write permit.
TRIGGER_ORIGIN_BUILTIN = "builtin"
TRIGGER_ORIGIN_MIGRATED = "migrated"
TRIGGER_ORIGINS = frozenset({TRIGGER_ORIGIN_BUILTIN, TRIGGER_ORIGIN_MIGRATED})
# The one source whose triggers may bind a report stream, and only their own:
# lib.ValidateTrigger's schedule/<stream> rule.
TRIGGER_SCHEDULE_SOURCE = "schedule"
# The run claims (#4685, Track 7), taskcred's Requester, Interactive and
# ScheduledRun: optional, and minted only once the gateway's default-off
# A2A_MINT_RUN_CLAIMS is set. requester is the verified
# human who started the task chain, as a gateway backend token and the sender's
# install-salted pseudonym (lib.ValidateRequester); interactive is true on a
# human turn's own root task alone (never on a task below it, which carries the
# requester without it), and present only when true; scheduled_run
# is the user schedule a run belongs to (lib.ValidateScheduledRun).
REQUESTER_CLAIMS = frozenset({"backend", "subject"})
SCHEDULED_RUN_CLAIMS = frozenset({"origin", "schedule"})
SCHEDULED_RUN_ORIGIN_USER = "user"
# The child script (#8282), taskcred's ChildScript: the one profile script a
# script child may run, the name of an entry in its profile's spec.scripts
# (lib.ValidateChildScript), a dot-free DNS-1123 label. Only on this audience,
# only at CHILD_SCRIPT_TIER, never beside a trigger or interactive, and never
# present and empty. Read here before anything mints it, since a reader
# refuses a nats key it doesn't know.
CHILD_SCRIPT_TIER = "read"
# The repository-read claim (#8290), taskcred's RepoRead: true or absent. A
# proxy credential that claims it names no target, permit, trigger,
# interactive or scheduled run, and is never at an unattended-mode tier; a
# requester may come with it. The broker admits it to the version-control read
# verbs alone (credential_proxy.REPO_READ_CREDENTIAL_ROUTES). Read here before
# anything mints it, since a reader refuses a nats key it doesn't know.
#
# The audit-report-read claim (docs/designs/platform-as-profile-persona.md row
# 12), taskcred's AuditReportRead: true or absent. A proxy credential that
# claims it names no target, permit, trigger, interactive, scheduled run,
# child script or repo_read, and is at AUDIT_REPORT_READ_TIER only
# (taskcred.AuditReportReadTier, capability.TierRead); a requester may come
# with it. The broker admits it to the read routes of the audit-report store
# alone (credential_proxy.AUDIT_REPORT_READ_CREDENTIAL_ROUTES). Read here one
# release before anything mints it, since a reader refuses a nats key it
# doesn't know.
AUDIT_REPORT_READ_TIER = "read"
HEADER_KEYS = frozenset({"typ", "alg"})

# taskcred.PermitVCSProposalCreate: what a profile worker's credential carries
# when its submission asked for a change, and what the broker's version-control
# write verbs require of a profile caller.
PERMIT_VCS_PROPOSAL_CREATE = "vcs:proposal-create"

# taskcred.PermitVCSUnattendedWrite: the write permit of a run that a built-in
# schedule started (docs/designs/unattended-write-permit.md, rows 1 and 2).
# Accepted only beside a trigger _unattended_write_trigger accepts, and never
# beside PERMIT_VCS_PROPOSAL_CREATE. Nothing mints it yet. The broker admits
# no write with it, and only holds a credential carrying it to a live pod
# (credential_proxy's PodAddressBinding.check_live).
PERMIT_VCS_UNATTENDED_WRITE = "vcs:unattended-write"

# Every permit taskcred mints and verifies. Closed: a credential naming any
# other is refused, not read as carrying fewer permits.
KNOWN_PERMITS = frozenset({PERMIT_VCS_PROPOSAL_CREATE, PERMIT_VCS_UNATTENDED_WRITE})

# int64, the width of jwt/v2's time claims. A JSON integer outside it fails
# Go's decode; Python would read it as a bignum.
_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1

_BASE64URL = re.compile(r"\A[A-Za-z0-9_-]*\Z")
_BASE32 = re.compile(r"\A[A-Z2-7]*\Z")
_LABEL = re.compile(r"\A[a-z0-9]([a-z0-9-]*[a-z0-9])?\Z")
_POD_UID = re.compile(r"\A[a-z0-9-]+\Z")
# The gateway's Pseudonymizer: "hmac:" and 32 lowercase hex digits.
_PSEUDONYM = re.compile(r"\Ahmac:[0-9a-f]{32}\Z")
# Go's time.ParseDuration grammar: an optional sign, then one or more decimal
# numbers each with a unit. "µs" is spelled both ways Go accepts.
_GO_DURATION_PART = re.compile(r"([0-9]*(?:\.[0-9]*)?)(ns|us|µs|μs|ms|s|m|h)")
_GO_DURATION_UNITS = {
    "ns": 1e-9, "us": 1e-6, "µs": 1e-6, "μs": 1e-6, "ms": 1e-3, "s": 1.0, "m": 60.0, "h": 3600.0,
}


class TaskCredentialError(ValueError):
    """A task credential, or the verifier's configuration, is refused.

    The message never quotes the token. It may name a claim key or a claim
    value the verifier already decoded, which is what makes a refusal
    diagnosable from the broker's log.
    """


def unattended(tier: Any) -> bool:
    """Whether a credential's tier is known to run in unattended mode.

    The one definition of the report credential's tier, read by its positive
    check (``TaskClaims.report_only``) and by every negative guard: the
    claims-only and repository-read shapes, and interactive or a scheduled run.
    A tier with no known mode (``tier_modes.tier_mode`` None: not in the tiers
    file, or no usable file) is not unattended here: the report credential
    refuses it, and the guards let it through as they let any custom tier
    through before the mode was read.
    """
    return tier_modes.tier_mode(tier) == tier_modes.MODE_UNATTENDED


@dataclass(frozen=True)
class TaskTarget:
    """What a credential confines its task to (taskcred.Target): a cluster
    with its project and location, or a project alone (#6667), whose location
    and cluster are empty. ``namespace`` is the namespace a cluster target is
    held to (docs/designs/profile-namespace-bound.md), or None when the target
    has no ``namespace`` key. This verifier refuses that key, so it fills
    None; the broker reads the field (credential_proxy.ProfileTaskGate)."""

    project: str
    location: str
    cluster: str
    namespace: str | None = None

    @property
    def is_project(self) -> bool:
        """Whether it names a project and no cluster (taskcred.Target.IsProject)."""
        return bool(self.project) and not self.location and not self.cluster

    @property
    def is_cluster(self) -> bool:
        """Whether it names a cluster: a location and a cluster beside its
        project (taskcred.Target.IsCluster). A consumer asks this rather than
        reading a target as a cluster, so a project target reaches none."""
        return bool(self.location) and bool(self.cluster)


@dataclass(frozen=True)
class TaskTrigger:
    """The unattended trigger the grant binds (taskcred.Trigger).

    ``name`` is ``schedule/<name>`` or a bare source, ``origin`` is
    ``builtin``, and ``stream`` is the report stream the grant binds, which can
    only be the schedule's own name, "" when it binds none.
    """

    name: str
    origin: str
    stream: str = ""
    # The profile script a built-in schedule's run executes (taskcred.Trigger's
    # script, #5622); empty on every other trigger.
    script: str = ""


@dataclass(frozen=True)
class TaskRequester:
    """The verified human who started the task chain (taskcred.Requester)."""

    backend: str
    subject: str


@dataclass(frozen=True)
class TaskScheduledRun:
    """The user schedule a run belongs to (taskcred.ScheduledRun).

    ``origin`` is ``user`` and ``schedule`` is ``<namespace>/<name>``.
    """

    origin: str
    schedule: str


@dataclass(frozen=True)
class TaskClaims:
    """A verified credential's content (taskcred.Claims)."""

    task: str
    profile: str
    tier: str
    pod: str
    pod_uid: str
    expires: int
    issued_at: int
    jti: str
    issuer: str
    # None only on a report, claims-only, repository-read or audit-report-read
    # credential: see ``report_only``, ``claims_only``, ``repo_read_only`` and
    # ``audit_report_read_only``.
    target: TaskTarget | None
    # The unattended trigger that started the task, when one did (#4685).
    trigger: TaskTrigger | None = None
    # The permits the credential carries (taskcred.Claims.Permits), empty
    # when it carries none.
    permits: frozenset[str] = frozenset()
    # The run claims (#4685, Track 7), each None or False when absent.
    # requester and interactive are independent: a user schedule's run
    # carries its creator as requester with scheduled_run and no interactive.
    requester: TaskRequester | None = None
    interactive: bool = False
    scheduled_run: TaskScheduledRun | None = None
    # The child script (#8282), "" when absent.
    child_script: str = ""
    # The repository-read claim (#8290), False when absent.
    repo_read: bool = False
    # The audit-report-read claim, False when absent.
    audit_report_read: bool = False
    # Whether the tier runs in unattended mode (``unattended``), read once
    # when the claims are built, so every check in one request sees the same
    # answer even if the tiers file changes mid-request. Not an init field:
    # ``dataclasses.replace`` with another tier works it out again.
    tier_unattended: bool = dataclass_field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tier_unattended", unattended(self.tier))

    @property
    def report_only(self) -> bool:
        """True for a report credential (#5619, taskcred's ReportOnly).

        No target, at a tier whose mode is unattended (``unattended``),
        started by a builtin trigger: it confines no cluster, and the broker
        holds it to the audit-report routes. A tier with no known mode is no
        such tier. A migrated schedule's run (#9880) binds no report stream,
        so it is none.
        """
        return (
            self.target is None
            and self.tier_unattended
            and self.trigger is not None
            and self.trigger.origin == TRIGGER_ORIGIN_BUILTIN
            and not self.repo_read
            and not self.audit_report_read
        )

    @property
    def claims_only(self) -> bool:
        """True for a claims-only credential (#5624, taskcred's ClaimsOnly).

        No target, a requester and interactive, and no permit, trigger or
        scheduled run, at any tier not known to be unattended: a person's own turn's run
        claims and nothing else. It confines no cluster and grants nothing;
        the broker treats its holder as a pod with no task, bound to its pod,
        UID, profile and tier. Stated in full, as in Go, so a later change to
        the run-claims rules cannot widen what may omit a target.
        """
        return (
            self.target is None
            and self.requester is not None
            and self.interactive
            and not self.permits
            and self.trigger is None
            and self.scheduled_run is None
            and not self.child_script
            and not self.repo_read
            and not self.audit_report_read
            and not self.tier_unattended
        )

    @property
    def repo_read_only(self) -> bool:
        """True for a repository-read credential (#8290, taskcred's RepoReadOnly).

        No target, repo_read, and no permit, trigger, interactive or scheduled
        run, at any tier not known to be unattended; a requester may come
        with it. It confines no cluster, and the broker holds it to the
        version-control read verbs (REPO_READ_CREDENTIAL_ROUTES). Stated in
        full, as in Go, so a later change to _repo_read_claim cannot widen it.
        """
        return (
            self.target is None
            and self.repo_read
            and not self.permits
            and self.trigger is None
            and not self.interactive
            and self.scheduled_run is None
            and not self.child_script
            and not self.audit_report_read
            and not self.tier_unattended
        )

    @property
    def audit_report_read_only(self) -> bool:
        """True for an audit-report-read credential (taskcred's AuditReportReadOnly).

        No target, audit_report_read, and no permit, trigger, interactive,
        scheduled run, child script or repo_read, at AUDIT_REPORT_READ_TIER; a
        requester may come with it. It confines no cluster, and the broker
        holds it to the read routes of the audit-report store
        (AUDIT_REPORT_READ_CREDENTIAL_ROUTES). Stated in full, as in Go, so a
        later change to _audit_report_read_claim cannot widen it.
        """
        return (
            self.target is None
            and self.audit_report_read
            and not self.permits
            and self.trigger is None
            and not self.interactive
            and self.scheduled_run is None
            and not self.child_script
            and not self.repo_read
            and self.tier == AUDIT_REPORT_READ_TIER
        )


# ---------------------------------------------------------------------------
# Configuration: the trusted keys and the lifetime ceiling.
# ---------------------------------------------------------------------------


def _crc16_xmodem(data: bytes) -> int:
    """nkeys' crc16: polynomial 0x1021, initial value 0, no reflection."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def decode_cluster_public_key(public: str) -> bytes:
    """The 32-byte Ed25519 key a task-signing public key (C...) encodes.

    Stricter than taskcred.ValidPublicKey (nkeys.IsValidPublicClusterKey),
    which since nkeys v0.5 also accepts an ML-DSA cluster key: exactly 56 base32
    characters, so exactly the 35 bytes of prefix, key and checksum of an
    Ed25519 key.
    """
    if not isinstance(public, str) or len(public) != NKEY_PUBLIC_LENGTH or not _BASE32.match(public):
        raise TaskCredentialError("not a task-signing public key: wrong length or alphabet")
    try:
        raw = base64.b32decode(public)
    except (binascii.Error, ValueError) as exc:
        raise TaskCredentialError("not a task-signing public key: not base32") from exc
    if len(raw) != NKEY_RAW_LENGTH:
        raise TaskCredentialError("not a task-signing public key: wrong length")
    body, checksum = raw[:-2], raw[-2:]
    if int.from_bytes(checksum, "little") != _crc16_xmodem(body):
        raise TaskCredentialError("not a task-signing public key: checksum mismatch")
    if body[0] != NKEY_PREFIX_CLUSTER:
        raise TaskCredentialError("not a task-signing public key: not a cluster key (C...)")
    return bytes(body[1:])


def parse_trusted_keys(raw: str) -> tuple[str, ...]:
    """A2A_TASK_SIGNING_PUBLIC_KEYS, read as authcallout.ParseTaskSigningKeys reads it.

    Comma separated, whitespace trimmed. Empty means none, and then no task
    credential verifies. An empty element, a key that is not a task-signing
    public key, a repeat, or more than MAX_TRUSTED_KEYS is refused.
    """
    if not raw or not raw.strip():
        return ()
    keys: list[str] = []
    for field in raw.split(","):
        key = field.strip()
        if not key:
            raise TaskCredentialError("the task-signing key list has an empty element")
        decode_cluster_public_key(key)
        if key in keys:
            raise TaskCredentialError("the task-signing key list names one key twice")
        keys.append(key)
    if len(keys) > MAX_TRUSTED_KEYS:
        raise TaskCredentialError(
            f"{len(keys)} task-signing keys; at most {MAX_TRUSTED_KEYS} (the current one and the one it replaces)"
        )
    return tuple(keys)


def parse_go_duration(raw: str) -> float:
    """Seconds in a Go duration string (time.ParseDuration), e.g. "6h0m0s"."""
    text = raw.strip()
    if not text:
        raise TaskCredentialError("an empty duration")
    sign = 1.0
    if text[0] in "+-":
        sign = -1.0 if text[0] == "-" else 1.0
        text = text[1:]
    if text == "0":
        return 0.0
    total = 0.0
    position = 0
    while position < len(text):
        match = _GO_DURATION_PART.match(text, position)
        if match is None or match.group(1) in ("", "."):
            raise TaskCredentialError(f"{raw!r} is not a Go duration")
        total += float(match.group(1)) * _GO_DURATION_UNITS[match.group(2)]
        position = match.end()
    return sign * total


def max_lifetime_from_env(raw: str | None) -> float:
    """A2A_TASK_CREDENTIAL_MAX_LIFETIME, as authcallout.ParseTaskCredentialMaxLifetime.

    Unset or blank is the default. Anything else must be a positive Go duration
    no greater than the ceiling, or it is an error: the caller refuses every
    task credential rather than falling back, because a cap someone set and got
    wrong is not the default cap.
    """
    if raw is None or not raw.strip():
        return float(DEFAULT_MAX_LIFETIME_SECONDS)
    try:
        seconds = parse_go_duration(raw)
    except TaskCredentialError as exc:
        raise TaskCredentialError(f"A2A_TASK_CREDENTIAL_MAX_LIFETIME: {exc}") from exc
    if seconds <= 0:
        raise TaskCredentialError(f"A2A_TASK_CREDENTIAL_MAX_LIFETIME={raw!r} is not positive")
    if seconds > MAX_MAX_LIFETIME_SECONDS:
        raise TaskCredentialError(f"A2A_TASK_CREDENTIAL_MAX_LIFETIME={raw!r} is above the 7-day ceiling")
    return seconds


# ---------------------------------------------------------------------------
# Strict decoding.
# ---------------------------------------------------------------------------


def _b64url(segment: str, what: str) -> bytes:
    """Raw base64url, canonical: no padding, no whitespace, no stray bits.

    Go's RawURLEncoding refuses padding and foreign characters but skips CR and
    LF and accepts non-zero trailing bits; this refuses both, so one credential
    has one spelling.
    """
    if not _BASE64URL.match(segment) or len(segment) % 4 == 1:
        raise TaskCredentialError(f"task credential {what} is not base64url")
    try:
        decoded = base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    except (binascii.Error, ValueError) as exc:
        raise TaskCredentialError(f"task credential {what} is not base64url") from exc
    if base64.urlsafe_b64encode(decoded).rstrip(b"=").decode("ascii") != segment:
        raise TaskCredentialError(f"task credential {what} is not canonical base64url")
    return decoded


def _refuse_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """object_pairs_hook: a key twice at any level is refused, not last-wins."""
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise TaskCredentialError(f"task credential key {key!r} appears twice")
        out[key] = value
    return out


def _refuse_constant(name: str) -> Any:
    """parse_constant: NaN and Infinity are not JSON, and Go refuses them."""
    raise TaskCredentialError(f"task credential carries the non-JSON constant {name}")


def _strict_json(raw: bytes, what: str) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8")
        value = json.loads(text, object_pairs_hook=_refuse_duplicates, parse_constant=_refuse_constant)
    except TaskCredentialError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise TaskCredentialError(f"task credential {what} is not JSON") from exc
    if not isinstance(value, dict):
        raise TaskCredentialError(f"task credential {what} is not a JSON object")
    return value


def _exact_keys(obj: Mapping[str, Any], allowed: frozenset[str], required: Iterable[str], where: str) -> None:
    unknown = sorted(set(obj) - allowed)
    if unknown:
        raise TaskCredentialError(f"task credential {where} carries an unknown key {unknown[0]!r}")
    missing = sorted(set(required) - set(obj))
    if missing:
        raise TaskCredentialError(f"task credential {where} has no {missing[0]!r}")


def _string(obj: Mapping[str, Any], key: str, where: str) -> str:
    value = obj[key]
    if type(value) is not str:
        raise TaskCredentialError(f"task credential {where}.{key} is not a string")
    return value


def _integer(obj: Mapping[str, Any], key: str, where: str) -> int:
    # `type(...) is int`, not isinstance: a JSON true is a Python bool, which
    # is an int subclass, and Go refuses a bool where an integer goes.
    value = obj[key]
    if type(value) is not int or not _INT64_MIN <= value <= _INT64_MAX:
        raise TaskCredentialError(f"task credential {where}.{key} is not an integer")
    return value


def _label(value: str, name: str) -> str:
    if len(value) > MAX_LABEL or not _LABEL.match(value):
        raise TaskCredentialError(
            f"task credential {name} {value[:MAX_LABEL]!r} is not a single subject token (a dot-free DNS-1123 label)"
        )
    return value


def _is_label(value: str) -> bool:
    """_label's test without the refusal: taskcred's lib.ValidSubjectToken."""
    return len(value) <= MAX_LABEL and bool(_LABEL.match(value))


def _target(claim: Mapping[str, Any]) -> TaskTarget:
    """A cluster target, or a project target when the claim carries no
    location and no cluster key (#6667). A key that is present must hold a
    valid value, so an empty location or cluster is refused, not read as a
    project target."""
    project = _target_field(_string(claim, "project", "nats.target"), "project")
    if "location" not in claim:
        return TaskTarget(project=project, location="", cluster="")
    return TaskTarget(
        project=project,
        location=_target_field(_string(claim, "location", "nats.target"), "location"),
        cluster=_target_field(_string(claim, "cluster", "nats.target"), "cluster"),
    )


def _target_field(value: str, name: str) -> str:
    if not value or len(value) > MAX_TARGET_FIELD or any(not ("!" <= c <= "~") for c in value):
        raise TaskCredentialError(f"task credential target {name} is empty, too long or not printable")
    return value


def _permits(nats: Mapping[str, Any]) -> frozenset[str]:
    """The permits claim: absent, or a non-empty list of known permits, none twice.

    taskcred's validate, plus what this verifier refuses on its own account: a
    null or empty list (Mint omits the claim when there is no permit, so a
    present-but-empty one was not minted there).
    """
    if "permits" not in nats:
        return frozenset()
    value = nats["permits"]
    if type(value) is not list or not value:
        raise TaskCredentialError("task credential permits is not a non-empty list")
    seen: set[str] = set()
    for permit in value:
        if type(permit) is not str:
            raise TaskCredentialError("task credential permits holds a value that is not a string")
        if permit not in KNOWN_PERMITS:
            raise TaskCredentialError(f"task credential permit {permit[:MAX_LABEL]!r} is not one this verifier knows")
        if permit in seen:
            raise TaskCredentialError(f"task credential permit {permit!r} appears twice")
        seen.add(permit)
    return frozenset(seen)


# ---------------------------------------------------------------------------
# Verify.
# ---------------------------------------------------------------------------


def verify(
    token: str,
    trusted: tuple[str, ...] | list[str],
    now: float,
    max_lifetime: float,
    skew: float = SKEW_SECONDS,
) -> TaskClaims:
    """Check a credential-proxy task credential and return its claims.

    taskcred.Verify with aud=AudienceCredentialProxy, check for check; see that
    function for why each one exists. Every failure raises TaskCredentialError
    and returns nothing, and nothing is clamped: a credential asking for more
    than the ceiling is refused, not shortened.

    ``trusted`` is the task-signing keys, a tuple or list. SessionKeys is
    refused here, so the session-signing keys are trusted only by
    verify_session.
    """
    if not isinstance(trusted, (tuple, list)):
        raise TaskCredentialError("the trusted keys are not a task-signing key list")
    if not trusted:
        raise TaskCredentialError("no task-signing key is trusted")
    if len(trusted) > MAX_TRUSTED_KEYS:
        raise TaskCredentialError(f"{len(trusted)} task-signing keys are trusted; at most {MAX_TRUSTED_KEYS}")
    keys = {key: decode_cluster_public_key(key) for key in trusted}
    if not max_lifetime > 0 or skew < 0:
        raise TaskCredentialError("a verifier needs a positive maximum lifetime and a non-negative skew")

    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_BYTES or not token.isascii():
        raise TaskCredentialError("task credential is empty, too long or not ASCII")
    parts = token.split(".")
    if len(parts) != 3:
        raise TaskCredentialError("task credential is not a JWT")
    head_segment, payload_segment, signature_segment = parts

    header = _strict_json(_b64url(head_segment, "header"), "header")
    _exact_keys(header, HEADER_KEYS, HEADER_KEYS, "header")
    alg, typ = header["alg"], header["typ"]
    if type(alg) is not str or type(typ) is not str or alg != HEADER_ALGORITHM or typ.upper() != HEADER_TYPE:
        raise TaskCredentialError(f"task credential header is not {HEADER_TYPE}/{HEADER_ALGORITHM}")

    claims = _strict_json(_b64url(payload_segment, "payload"), "payload")
    _exact_keys(claims, TOP_LEVEL_CLAIMS, ("jti", "iat", "iss", "sub", "aud", "exp", "nats"), "payload")

    # The issuer before the signature: the signature is checked against the
    # key the issuer names, so only a trusted issuer makes it mean anything.
    issuer = _string(claims, "iss", "payload")
    public = keys.get(issuer)
    if public is None:
        raise TaskCredentialError("task credential is signed by a key that is not a trusted task-signing key")
    signature = _b64url(signature_segment, "signature")
    if len(signature) != ED25519_SIGNATURE_LENGTH:
        raise TaskCredentialError("task credential signature has the wrong length")
    try:
        Ed25519PublicKey.from_public_bytes(public).verify(
            signature, f"{head_segment}.{payload_segment}".encode("ascii")
        )
    except InvalidSignature as exc:
        raise TaskCredentialError("task credential signature does not verify") from exc

    nats = claims["nats"]
    if not isinstance(nats, dict):
        raise TaskCredentialError("task credential nats claim is not an object")
    _exact_keys(nats, NATS_CLAIMS, NATS_REQUIRED, "nats")
    if _string(nats, "type", "nats") != TOKEN_TYPE:
        raise TaskCredentialError("task credential type is not a task credential")
    if _integer(nats, "version", "nats") != JWT_CLAIMS_VERSION:
        raise TaskCredentialError(f"task credential claims version is not {JWT_CLAIMS_VERSION}")
    target_claim = None
    if "target" in nats:
        # Present means an object: a JSON null is refused, not read as absent.
        target_claim = nats["target"]
        if not isinstance(target_claim, dict):
            raise TaskCredentialError("task credential target is not an object")
        # Two key sets (#6667): {project, location, cluster} or {project}.
        # taskcred's checkTargetKeys; the values are checked below.
        _exact_keys(target_claim, TARGET_CLAIMS, TARGET_REQUIRED, "nats.target")
        if ("location" in target_claim) != ("cluster" in target_claim):
            raise TaskCredentialError(
                "task credential target carries one of location and cluster; a target names both or neither"
            )
    trigger = _trigger(nats["trigger"]) if "trigger" in nats else None
    # taskcred's rule: a migrated schedule's trigger is carried at REPORT_TIER
    # (unattended) only, as the capability grant that binds it is (#9880).
    if trigger is not None and trigger.origin == TRIGGER_ORIGIN_MIGRATED and nats.get("tier") != REPORT_TIER:
        raise TaskCredentialError(f"task credential migrated trigger is not at tier {REPORT_TIER!r}")

    audience = claims["aud"]
    # taskcred's rule for permits, stated here although the audience check
    # below refuses every other audience anyway: a permit is a grant only this
    # audience enforces, so a credential for any other carrying one is refused
    # for that, whatever else this verifier comes to accept.
    if "permits" in nats and audience != AUDIENCE:
        raise TaskCredentialError(f"task credential permits may appear only on a {AUDIENCE!r} credential")
    permits = _permits(nats)
    if PERMIT_VCS_UNATTENDED_WRITE in permits:
        if PERMIT_VCS_PROPOSAL_CREATE in permits:
            raise TaskCredentialError(
                f"task credential may not carry both {PERMIT_VCS_UNATTENDED_WRITE!r} and {PERMIT_VCS_PROPOSAL_CREATE!r}"
            )
        if not _unattended_write_trigger(trigger):
            raise TaskCredentialError(
                f"task credential permit {PERMIT_VCS_UNATTENDED_WRITE!r} needs a builtin schedule trigger that binds its stream"
            )
    # taskcred's rule for the run claims, as for permits: only this
    # audience carries them.
    if any(key in nats for key in ("requester", "interactive", "scheduled_run", "repo_read")) and audience != AUDIENCE:
        raise TaskCredentialError(
            "task credential requester, interactive, scheduled_run and repo_read may appear only on a "
            f"{AUDIENCE!r} credential"
        )
    # And for audit_report_read, taskcred's rule too.
    if "audit_report_read" in nats and audience != AUDIENCE:
        raise TaskCredentialError(f"task credential audit_report_read may appear only on a {AUDIENCE!r} credential")
    requester, interactive, scheduled_run = _run_claims(nats, trigger)
    if "child_script" in nats and audience != AUDIENCE:
        raise TaskCredentialError(f"task credential child_script may appear only on a {AUDIENCE!r} credential")
    child_script = _child_script_claim(nats, trigger, interactive)
    repo_read = _repo_read_claim(nats, target_claim, permits, trigger, interactive, scheduled_run)
    audit_report_read = _audit_report_read_claim(nats, target_claim, permits, trigger, interactive, scheduled_run)
    if type(audience) is not str or audience != AUDIENCE:
        raise TaskCredentialError(f"task credential is not for {AUDIENCE!r}")

    if "name" in claims:
        _string(claims, "name", "payload")
    jti = _string(claims, "jti", "payload")
    subject = _string(claims, "sub", "payload")
    exp = _integer(claims, "exp", "payload")
    iat = _integer(claims, "iat", "payload")
    nbf = _integer(claims, "nbf", "payload") if "nbf" in claims else 0

    # Go reads an absent time claim as 0, so 0 is "absent" for both.
    if exp == 0:
        raise TaskCredentialError("task credential has no expiry")
    if not exp > now - skew:
        raise TaskCredentialError("task credential has expired")
    if exp - now > max_lifetime + skew:
        raise TaskCredentialError("task credential expires past the ceiling; refused rather than shortened")
    if iat == 0:
        raise TaskCredentialError("task credential has no issue time")
    if iat > now + skew or iat > exp:
        raise TaskCredentialError("task credential was issued after now or after its expiry")
    if exp - iat > max_lifetime + skew:
        raise TaskCredentialError("task credential spans past the ceiling; refused rather than shortened")
    if nbf != 0 and nbf > now + skew:
        raise TaskCredentialError("task credential is not valid yet")
    if not jti or not subject:
        raise TaskCredentialError("task credential has no jti or no subject")

    pod_uid = _string(nats, "pod_uid", "nats")
    if len(pod_uid) > MAX_POD_UID or not _POD_UID.match(pod_uid):
        raise TaskCredentialError("task credential pod_uid is not a UID")
    claims = TaskClaims(
        task=_label(_string(nats, "task", "nats"), "task"),
        profile=_label(_string(nats, "profile", "nats"), "profile"),
        tier=_label(_string(nats, "tier", "nats"), "tier"),
        pod=_label(_string(nats, "pod", "nats"), "pod"),
        pod_uid=pod_uid,
        expires=exp,
        issued_at=iat,
        jti=jti,
        issuer=issuer,
        target=None if target_claim is None else _target(target_claim),
        permits=permits,
        trigger=trigger,
        requester=requester,
        interactive=interactive,
        scheduled_run=scheduled_run,
        child_script=child_script,
        repo_read=repo_read,
        audit_report_read=audit_report_read,
    )
    # A permit is a write grant, and a project task writes nothing but its
    # report stream (#7260 row 2); taskcred's validate holds the same rule.
    if claims.target is not None and claims.target.is_project and claims.permits:
        raise TaskCredentialError("task credential with a project target may not carry permits")
    # Only four shapes omit the target, taskcred's ReportOnly, ClaimsOnly,
    # RepoReadOnly and AuditReportReadOnly: a report credential (an unattended
    # task that a builtin trigger started, at an unattended-mode tier), a
    # claims-only one (a requester, interactive, and nothing else, at any
    # other tier), a repository-read one (repo_read, no permit, trigger,
    # interactive or run claim, at any other tier) and an audit-report-read
    # one (audit_report_read, no permit, trigger, interactive, scheduled run,
    # child script or repo_read, at AUDIT_REPORT_READ_TIER). The properties
    # state each shape whole, so this check stands without _run_claims,
    # _repo_read_claim or _audit_report_read_claim refusing first. Anything
    # else with no target is refused as before.
    if (
        claims.target is None
        and not claims.report_only
        and not claims.claims_only
        and not claims.repo_read_only
        and not claims.audit_report_read_only
    ):
        raise TaskCredentialError(
            "task credential names no target; only an unattended task started by a builtin trigger, "
            "an interactive one naming its requester and nothing else, a repository-read one or an "
            "audit-report-read one may omit it"
        )
    return claims


# ---------------------------------------------------------------------------
# The session-signing key (#5624, Track 7).
# ---------------------------------------------------------------------------

# taskcred.SessionSigningKeysEnv: the session-signing public keys, in
# A2A_TASK_SIGNING_PUBLIC_KEYS's format.
SESSION_SIGNING_KEYS_ENV = "A2A_SESSION_SIGNING_PUBLIC_KEYS"


@dataclass(frozen=True)
class SessionKeys:
    """The trusted session-signing public keys (taskcred.SessionKeys).

    A separate keypair from the task-signing key, in the same format. It signs
    one shape, the claims-only credential for a person's own turn on a session
    pod, and only verify_session trusts it: verify refuses this type, and
    verify_session takes nothing else, so neither key set verifies the
    other's credentials.
    """

    keys: tuple[str, ...] = ()

    def overlaps(self, task_keys: Iterable[str]) -> bool:
        """Whether a session-signing key is also a trusted task-signing key."""
        return any(key in self.keys for key in task_keys)


def parse_session_keys(raw: str | None) -> SessionKeys:
    """A2A_SESSION_SIGNING_PUBLIC_KEYS, read as parse_trusted_keys reads its list."""
    try:
        return SessionKeys(keys=parse_trusted_keys(raw or ""))
    except TaskCredentialError as exc:
        raise TaskCredentialError(f"session-signing keys: {exc}") from exc


def verify_session(
    token: str,
    trusted: SessionKeys,
    now: float,
    max_lifetime: float,
    skew: float = SKEW_SECONDS,
) -> TaskClaims:
    """Check a session credential and return its claims (taskcred.VerifySession).

    verify against the session-signing keys alone, then the claims-only shape
    and nothing else: a credential with a target, a permit, a trigger or a
    scheduled run is refused whatever key signed it. Binding it to the caller
    is bind_session's.
    """
    if not isinstance(trusted, SessionKeys):
        raise TaskCredentialError("the trusted keys are not session-signing keys")
    if not trusted.keys:
        raise TaskCredentialError("no session-signing key is trusted")
    try:
        claims = verify(token, trusted.keys, now, max_lifetime, skew)
    except TaskCredentialError as exc:
        raise TaskCredentialError(f"session credential: {exc}") from exc
    if not claims.claims_only:
        raise TaskCredentialError(
            "a session credential must be claims-only: a requester and interactive, "
            "with no target, permit, trigger or scheduled run"
        )
    return claims


def bind_session(claims: TaskClaims, *, pod: str, pod_uid: str, profile: str) -> None:
    """Refuse a verified session credential that is not this caller's.

    ``pod`` and ``pod_uid`` come from the TokenReview of the caller's projected
    token, never from the request, as bind's do. ``profile`` is the session
    profile the gateway runs every session turn as. The tier is the
    requester's at turn start, which the broker has no record of to compare;
    verify has held it to a label not known to be unattended.
    """
    if not pod or claims.pod != pod:
        raise TaskCredentialError("session credential is for another pod")
    if not pod_uid or claims.pod_uid != pod_uid:
        raise TaskCredentialError("session credential is for another pod UID")
    if claims.profile != profile:
        raise TaskCredentialError("session credential is for another profile")


def _run_claims(
    nats: Mapping[str, Any], trigger: TaskTrigger | None
) -> tuple[TaskRequester | None, bool, TaskScheduledRun | None]:
    """The run claims, shape-checked and combined as taskcred's validateRunClaims.

    Stricter than Go where this verifier always is: a null requester or
    scheduled_run is refused, not read as absent. interactive, when present,
    must be ``true`` (taskcred's Mint omits it when false). Requester never
    implies interactive, and interactive is never inferred.
    """
    requester = _requester(nats["requester"]) if "requester" in nats else None
    scheduled_run = _scheduled_run(nats["scheduled_run"]) if "scheduled_run" in nats else None
    interactive = False
    if "interactive" in nats:
        if nats["interactive"] is not True:
            raise TaskCredentialError("task credential interactive is present and not true")
        interactive = True
    if interactive and requester is None:
        raise TaskCredentialError("task credential is interactive and names no requester")
    if interactive and trigger is not None:
        raise TaskCredentialError("task credential is interactive and names a trigger")
    if interactive and scheduled_run is not None:
        raise TaskCredentialError("task credential is interactive and names a scheduled run")
    if scheduled_run is not None and trigger is not None:
        raise TaskCredentialError("task credential names both a scheduled run and a trigger")
    if requester is not None and trigger is not None and trigger.origin == TRIGGER_ORIGIN_MIGRATED:
        # A migrated schedule's run carries no run claims (#9880).
        raise TaskCredentialError("task credential names a requester beside a migrated trigger")
    if (interactive or scheduled_run is not None) and unattended(nats.get("tier")):
        raise TaskCredentialError(
            f"task credential is interactive or names a scheduled run at tier {nats.get('tier')!r}, an unattended-mode tier"
        )
    return requester, interactive, scheduled_run


def _requester(claim: Any) -> TaskRequester:
    """The nats.requester claim, lib.ValidateRequester's shape."""
    if not isinstance(claim, dict):
        raise TaskCredentialError("task credential requester is not an object")
    _exact_keys(claim, REQUESTER_CLAIMS, REQUESTER_CLAIMS, "nats.requester")
    backend = _string(claim, "backend", "nats.requester")
    if not _is_label(backend):
        raise TaskCredentialError("task credential requester backend is not a dot-free DNS-1123 label")
    subject = _string(claim, "subject", "nats.requester")
    if not _PSEUDONYM.match(subject):
        raise TaskCredentialError("task credential requester subject is not hmac: plus 32 lowercase hex digits")
    return TaskRequester(backend=backend, subject=subject)


def _scheduled_run(claim: Any) -> TaskScheduledRun:
    """The nats.scheduled_run claim, lib.ValidateScheduledRun's shape."""
    if not isinstance(claim, dict):
        raise TaskCredentialError("task credential scheduled_run is not an object")
    _exact_keys(claim, SCHEDULED_RUN_CLAIMS, SCHEDULED_RUN_CLAIMS, "nats.scheduled_run")
    origin = _string(claim, "origin", "nats.scheduled_run")
    if origin != SCHEDULED_RUN_ORIGIN_USER:
        raise TaskCredentialError("task credential scheduled_run origin is not user")
    schedule = _string(claim, "schedule", "nats.scheduled_run")
    namespace, slash, name = schedule.partition("/")
    if not slash or not _is_label(namespace) or not _is_label(name):
        raise TaskCredentialError(
            "task credential scheduled_run schedule is not <namespace>/<name> of dot-free DNS-1123 labels"
        )
    return TaskScheduledRun(origin=origin, schedule=schedule)


def _child_script_claim(nats: Mapping[str, Any], trigger: TaskTrigger | None, interactive: bool) -> str:
    """The nats.child_script claim, checked as taskcred's validateChildScript.

    A null, an empty string or anything but a string is refused, not read as
    absent: Mint omits the key when there is no script.
    """
    if "child_script" not in nats:
        return ""
    script = nats["child_script"]
    if type(script) is not str or not script:
        raise TaskCredentialError("task credential child_script is present but empty or not a string")
    if nats.get("tier") != CHILD_SCRIPT_TIER:
        raise TaskCredentialError(f"task credential names a child script at a tier that is not {CHILD_SCRIPT_TIER!r}")
    if trigger is not None:
        raise TaskCredentialError("task credential names both a child script and a trigger")
    if interactive:
        raise TaskCredentialError("task credential is interactive and names a child script")
    if "repo_read" in nats:
        # Refused here as well as in _repo_read_claim, so neither check alone decides it.
        raise TaskCredentialError("task credential names both a child script and repo_read")
    if "audit_report_read" in nats:
        # And here as well as in _audit_report_read_claim.
        raise TaskCredentialError("task credential names both a child script and audit_report_read")
    if not _is_label(script):
        raise TaskCredentialError("task credential child script is not a dot-free DNS-1123 label")
    return script


def _repo_read_claim(
    nats: Mapping[str, Any],
    target_claim: Any,
    permits: frozenset[str],
    trigger: TaskTrigger | None,
    interactive: bool,
    scheduled_run: TaskScheduledRun | None,
) -> bool:
    """The nats.repo_read claim, checked as taskcred's validateRepoRead.

    True or absent: anything else, null included, is refused. A credential
    that claims it names no target and carries no permit (it never writes),
    trigger, interactive or scheduled run, and is never at an
    unattended-mode tier.
    """
    if "repo_read" not in nats:
        return False
    if nats["repo_read"] is not True:
        raise TaskCredentialError("task credential repo_read is present and not true")
    if target_claim is not None:
        raise TaskCredentialError("a repository-read task credential names a target")
    if permits:
        raise TaskCredentialError("a repository-read task credential carries a permit")
    if trigger is not None:
        raise TaskCredentialError("a repository-read task credential names a trigger")
    if interactive or scheduled_run is not None:
        raise TaskCredentialError("a repository-read task credential is interactive or names a scheduled run")
    if unattended(nats.get("tier")):
        raise TaskCredentialError(
            f"a repository-read task credential is at tier {nats.get('tier')!r}, an unattended-mode tier"
        )
    if "child_script" in nats:
        # A script child is held to its cluster; a repository-read credential names none.
        raise TaskCredentialError("a repository-read task credential names a child script")
    return True


def _audit_report_read_claim(
    nats: Mapping[str, Any],
    target_claim: Any,
    permits: frozenset[str],
    trigger: TaskTrigger | None,
    interactive: bool,
    scheduled_run: TaskScheduledRun | None,
) -> bool:
    """The nats.audit_report_read claim, checked as taskcred's validateAuditReportRead.

    True or absent: anything else, null included, is refused. A credential
    that claims it names no target and carries no permit (it never writes),
    no trigger and no scheduled run (a task that a schedule started), no
    interactive, no child script and no repo_read, and is at
    AUDIT_REPORT_READ_TIER only. The shape does not say that its task is a
    top-level task: the credential has no claim for that, and the minter is
    what must hold it.
    """
    if "audit_report_read" not in nats:
        return False
    if nats["audit_report_read"] is not True:
        raise TaskCredentialError("task credential audit_report_read is present and not true")
    if target_claim is not None:
        raise TaskCredentialError("an audit-report-read task credential names a target")
    if permits:
        raise TaskCredentialError("an audit-report-read task credential carries a permit")
    if trigger is not None:
        raise TaskCredentialError("an audit-report-read task credential names a trigger")
    if interactive or scheduled_run is not None:
        raise TaskCredentialError("an audit-report-read task credential is interactive or names a scheduled run")
    if "child_script" in nats:
        raise TaskCredentialError("an audit-report-read task credential names a child script")
    if "repo_read" in nats:
        raise TaskCredentialError("an audit-report-read task credential claims repo_read")
    if nats.get("tier") != AUDIT_REPORT_READ_TIER:
        raise TaskCredentialError(f"an audit-report-read task credential is not at tier {AUDIT_REPORT_READ_TIER!r}")
    return True


def _trigger(claim: Any) -> TaskTrigger:
    """The nats.trigger claim, shape-checked as taskcred's Trigger.validate."""
    if not isinstance(claim, dict):
        raise TaskCredentialError("task credential trigger is not an object")
    _exact_keys(claim, TRIGGER_CLAIMS, TRIGGER_REQUIRED, "nats.trigger")
    name = _string(claim, "name", "nats.trigger")
    source, slash, rest = name.partition("/")
    if not _is_label(source) or (slash and not _is_label(rest)):
        raise TaskCredentialError("task credential trigger name is not <source> or <source>/<name> of labels")
    origin = _string(claim, "origin", "nats.trigger")
    if origin not in TRIGGER_ORIGINS:
        raise TaskCredentialError("task credential trigger origin is not builtin or migrated")
    stream = _string(claim, "stream", "nats.trigger") if "stream" in claim else ""
    # A stream is only ever the trigger's own schedule name, compared whole: no
    # prefix stripping, so nothing but schedule/<stream> can bind <stream>.
    if stream and (source != TRIGGER_SCHEDULE_SOURCE or rest != stream):
        raise TaskCredentialError("task credential trigger stream is not the trigger's own schedule name")
    script = _string(claim, "script", "nats.trigger") if "script" in claim else ""
    if script and not _is_label(script):
        raise TaskCredentialError("task credential trigger script is not a DNS-1123 label")
    # As with stream: only one schedule's trigger, schedule/<name>, names a
    # script; a bare schedule doesn't.
    if script and (source != TRIGGER_SCHEDULE_SOURCE or not slash):
        raise TaskCredentialError("task credential trigger script is not on a schedule's trigger")
    if origin == TRIGGER_ORIGIN_MIGRATED:
        if source != TRIGGER_SCHEDULE_SOURCE or not slash:
            raise TaskCredentialError("task credential migrated trigger is not schedule/<name>")
        if stream or script:
            raise TaskCredentialError("task credential migrated trigger binds a stream or a script")
    return TaskTrigger(name=name, origin=origin, stream=stream, script=script)


def _unattended_write_trigger(trigger: TaskTrigger | None) -> bool:
    """Whether a credential may carry PERMIT_VCS_UNATTENDED_WRITE beside ``trigger``.

    taskcred's unattendedWriteTrigger: origin builtin, a stream that is not
    empty, and the name schedule/<stream>. _trigger already holds a stream to
    that name and the origin to builtin; this states the permit's own rule
    whole, so a trigger shape admitted later does not widen it.
    """
    return (
        trigger is not None
        and trigger.origin == TRIGGER_ORIGIN_BUILTIN
        and bool(trigger.stream)
        and trigger.name == f"{TRIGGER_SCHEDULE_SOURCE}/{trigger.stream}"
    )


# ---------------------------------------------------------------------------
# The identity map and the binding.
# ---------------------------------------------------------------------------

# The TokenReview username of a ServiceAccount, the identity map's key.
_SERVICE_ACCOUNT_USER = re.compile(r"\Asystem:serviceaccount:[a-z0-9]([a-z0-9-]*[a-z0-9])?:[a-z0-9]([a-z0-9.-]*[a-z0-9])?\Z")


@dataclass(frozen=True)
class ProfileIdentity:
    """A profile worker ServiceAccount's (profile, tier), as the operator rendered it."""

    profile: str
    tier: str


def parse_identity_map(raw: str | None) -> dict[str, ProfileIdentity]:
    """CREDENTIAL_PROXY_PROFILE_IDENTITIES: ServiceAccount user to (profile, tier).

    The operator renders it from the AgentProfiles' per-tier ServiceAccounts
    (agentProfileMapEntries), because a ServiceAccount name can be user-set and
    is not something to parse a profile out of. Read strictly, like a
    credential: an object of objects, each with exactly "profile" and "tier",
    both DNS-1123 labels, keyed by a ServiceAccount user. Unset or blank is an
    empty map, which confers the profile role on nobody.
    """
    if raw is None or not raw.strip():
        return {}
    document = _strict_json(raw.encode("utf-8"), "identity map")
    out: dict[str, ProfileIdentity] = {}
    for user, entry in document.items():
        if not _SERVICE_ACCOUNT_USER.match(user):
            raise TaskCredentialError(f"identity map key {user[:128]!r} is not a ServiceAccount user")
        if not isinstance(entry, dict):
            raise TaskCredentialError(f"identity map entry for {user!r} is not an object")
        _exact_keys(entry, frozenset({"profile", "tier"}), ("profile", "tier"), f"identity map entry {user!r}")
        out[user] = ProfileIdentity(
            profile=_label(_string(entry, "profile", user), "identity map profile"),
            tier=_label(_string(entry, "tier", user), "identity map tier"),
        )
    return out


def bind(claims: TaskClaims, *, workload: str, pod: str, pod_uid: str, identities: Mapping[str, ProfileIdentity]) -> None:
    """Refuse a verified credential that is not this caller's.

    ``workload``, ``pod`` and ``pod_uid`` come from the TokenReview, never from
    the request: the ServiceAccount the projected token authenticated, and the
    pod name and UID the API server says it is bound to. A copied credential
    is useless without the pod's own ServiceAccount token, and one minted for
    another profile or tier does not match this ServiceAccount's entry.
    """
    identity = identities.get(workload)
    if identity is None:
        raise TaskCredentialError("the caller's ServiceAccount has no profile identity")
    if not pod or claims.pod != pod:
        raise TaskCredentialError("task credential is for another pod")
    if not pod_uid or claims.pod_uid != pod_uid:
        raise TaskCredentialError("task credential is for another pod UID")
    if claims.profile != identity.profile:
        raise TaskCredentialError("task credential is for another profile")
    if claims.tier != identity.tier:
        raise TaskCredentialError("task credential is for another tier")
