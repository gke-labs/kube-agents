"""The declared-intent search, shared by the fleet-audit harness and the credential broker (#7950).

One source for reading a repository's declared-intent notes: which paths a
repository's `.kube-agents/intent.yaml` bounds the search to, which notes lie
under them, and the declarations each note carries, with their excerpts
redacted for publishing. `audit_report.py` imports it for `start`'s own
search and for `finish`'s checks, and the broker imports it to compute a run's
declared-intent record itself, so the two can never read a note differently.

Standard library only, plus PyYAML where a note's frontmatter is parsed and
`workspace_paths` (beside this file) where an intent path is checked; both are
imported where they're used, not at load.
"""

from __future__ import annotations

import os
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path, PurePosixPath


class ValidationError(ValueError):
    """A findings.json (or audit id) that the harness refuses to publish."""


# Where `log` writes. `audit_report.py` points it at its own `log`, so a test
# that patches that function sees this module's lines too.
_log_sink = None


def set_log(sink) -> None:
    """Send this module's log lines to `sink` (a one-argument callable)."""
    global _log_sink
    _log_sink = sink


def log(msg: str) -> None:
    if _log_sink is not None:
        _log_sink(msg)
        return
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [FLEET-AUDIT] {msg}", file=sys.stderr, flush=True)


# The checks each stream's declared-intent step may cite, by audit id: what
# `audit_report.AUDITS[...].declarable` holds (test_declared_intent_search.py
# holds the two equal), here so the broker needs no copy of the audit table.
DECLARABLE_BY_AUDIT: dict[str, frozenset[str]] = {
    "compliance-audit": frozenset({
        "default-sa-automount",
        "netpol-missing",
        "wi-gsa-iam-binding-unverifiable"
    }),
    "fleet-wide-cost-analysis": frozenset({
        "idle-address",
        "idle-namespace",
        "idle-nodepool",
        "idle-workload",
        "overrequest",
        "registry-no-cleanup",
        "unattached-disk",
        "unconsumed-pvc"
    }),
    "gce-compute-fleet-audit": frozenset({
        "orphaned-snapshots"
    }),
    "gcp-networking-fabric-audit": frozenset({
        "mtu-packet-fragmentation"
    }),
    "obtainability-audit": frozenset({
        "hpa-cannot-scale",
        "no-hpa",
        "no-pdb",
        "single-replica"
    }),
    "security-patch-orchestrator": frozenset({
        "blocking-exclusion",
        "no-autorepair",
        "no-autoupgrade",
        "no-channel",
        "no-maintenance-window",
        "no-notifications"
    }),
    "stockout-prevention": frozenset({
        "single-zone-nodepool"
    })
}


def declarable_checks(audit_id: str) -> frozenset[str]:
    """The checks `audit_id`'s declared-intent step may cite; empty for any other stream."""
    return DECLARABLE_BY_AUDIT.get(audit_id, frozenset())


# The suffix the operator names a built-in schedule's canary with
# (builtinCanarySuffix, platformagent_builtin_schedules.go; a test holds the two
# equal). A canary runs its audit as a shadow run under the stream
# `<audit>-canary`, and that stream is the one its trigger, and so its
# declared-intent record, is named for.
CANARY_STREAM_SUFFIX = "-canary"


def stream_audit_id(stream: str) -> str:
    """The audit a report stream's runs are of: a canary's stream names its audit with the suffix."""
    base = stream.removesuffix(CANARY_STREAM_SUFFIX)
    return base if base != stream and base in DECLARABLE_BY_AUDIT else stream


# Glob metacharacters git expands in a pathspec. `git --literal-pathspecs` is
# the real guard (see build_git_add_command); rejecting these at validation time
# means the refusal names the offending finding instead of silently staging the
# wrong files.
GLOB_METACHARACTERS = "*?[]"


# Stands in for an absent namespace, and for a value that sanitises to nothing.
# `_` and not `-`: it has to be a character `_id_segment` can never emit, or a
# cluster-scoped finding and one in a namespace named after its object would
# collide. This is also the spelling the live ledgers already carry, so
# derivation lands on them byte-identical and the first run after it reports no
# spurious delta.
ID_EMPTY_SEGMENT = "_"


# A fence opener. Fenced code blocks are stripped before command matching, so a
# `/remediate` quoted inside an evidence excerpt never fires; strip_fenced_blocks
# scans line by line rather than with one regex, because the regex form missed
# both an unterminated fence and a block closed by a longer run of backticks.
# CommonMark, and the indentation is load-bearing rather than cosmetic. A fence
# opener may be indented up to three spaces; at four it is an indented code
# block and not a fence at all, and a closer follows the same rule. Matching a
# stripped line instead treats `    ``` ` — which every Markdown renderer shows
# as literal text *inside* the surrounding block — as a real delimiter, which
# ends the block early and leaves the lines after it exposed. That is how a
# `/remediate` a reader quoted inside a code block gets read as a command.
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


# The free-text schema fields. Without these a schema-valid document can render
# one finding larger than the whole body budget, and since at least one finding
# always renders that overflows the body and publishes nothing at all.
MAX_TITLE_CHARS = 300


# Stockout 3.9 `single-zone-nodepool` names two arms under one slug and one
# object kind: the zone-locked arm is the posture a declaration may move (a
# pool kept in one zone on purpose), and the at-ceiling arm is the pool's live
# headroom, which no declaration excuses. Neither the slug nor the object
# tells them apart; the collector's excerpt does, and each arm's clause opens
# with its prefix (`ZONE_LOCKED_ARM_PREFIX` and `CEILING_ARM_PREFIX` in
# fleet_stockout.py, which `check_single_zone_nodepool` writes and
# `adopt_collector_evidence` copies onto the finding; a test pins these two
# copies to those). A declaration moves a finding whose excerpt carries the
# zone-locked prefix and not the ceiling one: a pool matching both arms stays
# a finding, and so does a hand-written excerpt that carries neither, since
# nothing then says which arm the worker saw. The withhold holds both arms, as
# it holds both `hpa-cannot-scale` shapes: it errs toward holding a finding
# back, the join toward not silencing one.
ZONE_ARM_CHECK = "single-zone-nodepool"


# Stockout checks filed on `NodePool/<pool>`: a pool is its own object, in no namespace.
GPU_POOL_TAINT_CHECK = "gpu-pool-missing-taint"
GPU_ZONAL_SKEW_CHECK = "gpu-zonal-capacity-skew"


# A roll-up names the scope it covers, not an object: the cost SOP's §5
# collapse gives one `Cluster/<name>` or `Namespace/<name>`, and its 3.5
# ten-address roll-up `Project/<id>`. The cost stream refuses them the way
# 2.7 refuses a non-workload with `SHARED_ACCOUNT_WORKLOAD_KINDS`: each of
# its declarable checks names objects of known kinds, folded as
# `_object_kind_segment` folds them, and anything else — a scope, or a short
# spelling like `ns/` a worker may give a §5 collapse — covers no object the
# check names and is refused on the join, the manifest route and the
# validator alike. Per check, so the patch stream's `Cluster/<name>`
# declarations are untouched. 3.1 and 3.13 name whatever controller kind owns
# the pod — a ReplicationController or a pod-owning custom resource as readily
# as a Deployment — so for those two only the scope spellings are refused.
COST_CONTROLLER_CHECKS = frozenset({"overrequest", "idle-workload"})


# A namespace owns no pods, so under the controller checks these spellings are
# a roll-up whatever the item says. `Cluster/` and `Project/` are a roll-up
# only in the roll-up's shape, an empty namespace: a controller always carries
# its namespace, and a pod-owning custom resource may be called `Cluster`
# (CloudNativePG's is), so the name alone cannot decide.
NAMESPACE_KIND_SPELLINGS = frozenset({"namespace", "namespaces", "ns"})


UNNAMESPACED_SCOPE_SPELLINGS = frozenset({"project", "projects", "cluster", "clusters"})


COST_DECLARABLE_OBJECT_KINDS: dict[str, frozenset[str]] = {
    "unconsumed-pvc": frozenset({"persistentvolumeclaim"}),
    "unattached-disk": frozenset({"disk"}),
    "idle-address": frozenset({"address"}),
    "idle-nodepool": frozenset({"nodepool"}),
    "idle-namespace": frozenset({"namespace"}),
    "registry-no-cleanup": frozenset({"artifactregistryrepository"}),
}


# The stockout stream's one declarable check names a node pool and nothing
# else: a `Cluster/` or a workload covers no pool's zone span. Folded as
# `_object_kind_segment` folds kinds, like the cost table above.
STOCKOUT_DECLARABLE_OBJECT_KINDS: dict[str, frozenset[str]] = {
    ZONE_ARM_CHECK: frozenset({"nodepool"}),
}


# The compute stream's one declarable check, 2.5 `orphaned-snapshots`, names
# the snapshot and nothing else: the collector files `Snapshot/<name>` (a
# global object, no zone segment), and a `Disk/` or a `Project/` covers no
# snapshot. One arm: the excerpt carries nothing live, so the join needs no
# arm rule and the plain `_declaration_covers` path moves it.
ORPHANED_SNAPSHOT_CHECK = "orphaned-snapshots"


COMPUTE_DECLARABLE_OBJECT_KINDS: dict[str, frozenset[str]] = {
    ORPHANED_SNAPSHOT_CHECK: frozenset({"snapshot"}),
}


# The networking stream's one declarable check, 2.4 `mtu-packet-fragmentation`,
# names the peering and nothing else: the collector files
# `NetworkPeering/<a>--<b>` (the two network names sorted), and a `Network/`
# or a `Project/` covers no pair. One arm: the excerpt carries nothing live,
# so the join needs no arm rule and the plain `_declaration_covers` path moves it.
MTU_PEERING_CHECK = "mtu-packet-fragmentation"


NETWORKING_DECLARABLE_OBJECT_KINDS: dict[str, frozenset[str]] = {
    MTU_PEERING_CHECK: frozenset({"networkpeering"}),
}


# Compliance 2.21 (`wi-gsa-iam-binding-unverifiable`) names the annotated
# ServiceAccount and nothing else: a `Namespace/` or `Cluster/` declaration
# cannot excuse an entire namespace or cluster of Workload Identity bindings.
COMPLIANCE_DECLARABLE_OBJECT_KINDS: dict[str, frozenset[str]] = {
    "wi-gsa-iam-binding-unverifiable": frozenset({"serviceaccount"}),
}


# Every declarable check with fixed object kinds, across streams, for the one
# lookup (`_rollup_scope_reason`) the validator, the join and the manifest
# route share. The cost table stays its own name because `_is_cost_declarable`
# reads it for the measured-size title, which a stockout, a compute or a networking row
# does not carry.
DECLARABLE_OBJECT_KINDS: dict[str, frozenset[str]] = {
    **COST_DECLARABLE_OBJECT_KINDS,
    **STOCKOUT_DECLARABLE_OBJECT_KINDS,
    **COMPUTE_DECLARABLE_OBJECT_KINDS,
    **NETWORKING_DECLARABLE_OBJECT_KINDS,
    **COMPLIANCE_DECLARABLE_OBJECT_KINDS,
}


# The cost checks whose collector candidate carries no `namespace`: 3.10
# names the namespace itself, 3.7 a node pool, and 3.4, 3.5 and 3.14 a
# project's disk, address and registry repository. A worker or a note author
# given a namespace may write it into the field, which would give the same
# object a second identity, so the validator empties it on these checks before
# the id is derived and the parser reads it as empty on a note item. Per check
# and not per object kind: the cost stream's 3.9 files its pile as
# `Namespace/<ns>` with the namespace set, and compliance 2.6 does too. The
# stockout pool check (`ZONE_ARM_CHECK`) joins the five for the same reason:
# its collector files `NodePool/<pool>` with no namespace, and a worker's
# namespace on the finding would give the pool an identity no declaration and
# no candidate matches. The stockout GPU pool checks (`GPU_POOL_TAINT_CHECK`
# and `GPU_ZONAL_SKEW_CHECK`) join them too: both file on `NodePool/<pool>`.
# So does the compute snapshot check
# (`ORPHANED_SNAPSHOT_CHECK`), filed on a `project/<id>` target with no
# namespace, and so does the networking peering check (`MTU_PEERING_CHECK`),
# filed the same way. Every slug here belongs to one stream, so no stream
# test is needed where it is consulted.
UNNAMESPACED_CHECKS = frozenset({"idle-namespace", "idle-nodepool", "unattached-disk", "idle-address", "registry-no-cleanup", ZONE_ARM_CHECK, GPU_POOL_TAINT_CHECK, GPU_ZONAL_SKEW_CHECK, ORPHANED_SNAPSHOT_CHECK, MTU_PEERING_CHECK})


# What `redact_secrets` writes in place of a credential. The route notes
# below use it too, so it is declared before them.
REDACTED = "[redacted by audit_report.py]"


FRONTMATTER_DELIMITER = "---"


# U+FEFF: what an editor that writes a UTF-8 byte-order mark puts before the
# first `---`. `str.strip()` does not remove it (it is not whitespace), so it
# is dropped by name before the delimiter check.
UTF8_BOM = "\ufeff"


FRONTMATTER_END_DELIMITERS = ("---", "...")


OKF_TYPE_KEY = "type"


OKF_TITLE_KEY = "title"


DECLARES_KEY = "declares"


DECLARATION_ITEM_FIELDS = ("check", "namespace", "object")


DECLARATION_CLUSTER_FIELD = "cluster"


# An optional `expires:` on a `declares:` item: the last UTC calendar day the
# declaration stands, as an ISO 8601 date. An acceptance with a date on it
# lapses instead of being forgotten: from the next day the item matches
# nothing, the posture publishes as a finding again, and the finding's block
# names the file and the date so the owner renews the date there or
# remediates. PyYAML reads a bare `2027-01-31` as a `date` and a quoted one
# as a string, and the owner should not have to know which, so both file the
# same entry; a time on the date, a day-first spelling, a short month or
# prose is the owner's typo and skips the one item, as a bad `cluster` does.
DECLARATION_EXPIRES_FIELD = "expires"


DECLARATION_EXPIRES_FORMAT = "%Y-%m-%d"


# How the format is named to an owner, in a warning or a validation error.
DECLARATION_EXPIRES_FORMAT_HINT = "YYYY-MM-DD"


NOTE_SUFFIX = ".md"


# Linear on purpose: `text` runs to the end of the line and the closing
# sequence (blanks and `#`) is trimmed afterwards. Giving the tail up lazily
# and letting a trailing `[ \t#]*` take it back costs the square of the
# line's length, and one heading line of a hundred thousand characters in one
# note held `start`, which has no timeout, for most of a minute; the notes
# come from repositories anyone with write access there can change.
HEADING_RE = re.compile(r"^#{1,6}[ \t]+(?P<text>\S.*)$", re.M)


HEADING_TRAILER_CHARS = " \t#"


# The per-repository search bound: one key, `paths`, a list of repo-relative
# prefixes held to the remediation-path rules (a trailing `/` allowed, because
# they are prefixes) and to the broker's own path validator, which a
# content-mode `clone --prefix` applies to each one. Absent or invalid reads
# as the whole tree, said on stderr, because a bound that fails closed would
# let a typo hide every declaration in the repository. A prefix with nothing behind it at the
# commit read — `knowlege/` for a tree whose notes live under `knowledge/`,
# or a directory renamed since the file was written — is the same typo in a
# well-formed path, and is treated the same way rather than credited as a
# search that found nothing.
INTENT_FILE = ".kube-agents/intent.yaml"


INTENT_PATHS_KEY = "paths"


# Never descended, in either mode: a `.git` is repository state, and a symlink
# is a path out of the copy the bound was checked against.
SKIPPED_TREE_DIRS = frozenset({".git"})


def normalise_newlines(text: str | None) -> str:
    """Fold CRLF and lone CR to LF before any line-anchored regex sees the text.

    Every marker pattern in this file ends `[ \\t]*$`, and `\\r` is neither a
    space nor a tab. GitHub's web comment box submits CRLF, so without this a
    `/remediate` typed in a browser is ignored, a body a human edited loses its
    delta block, and both comment-once guards fail open and comment again. This
    is the most reachable defect class in the harness: it fires on ordinary
    browser use, not on hostile input.
    """
    if not text:
        return ""
    return str(text).replace("\r\n", "\n").replace("\r", "\n")


# Every hidden marker this harness reads — the delta block, the id scheme, the
# finding markers, the held-section brackets — is an HTML comment, so a `<!--`
# arriving inside model- or fleet-authored free text is an attempt, deliberate
# or accidental, to write one of them. `publishable_text` spends the opener on
# the way out; `&lt;!--` renders as the four characters the author wrote
# everywhere except inside a fenced block, where the entity is shown literally
# and the author sees `&lt;!--` — the cost of the escape, paid where the text
# is already being displayed as raw output rather than read as prose.
COMMENT_OPENER = "<!--"


COMMENT_OPENER_ESCAPED = "&lt;!--"


# Field names whose value is a credential often enough that publishing it to a
# GitHub issue is never worth the convenience. Shared with the environment-pair
# scan below, which asks the same question of a name on a different line.
# The trailing `[A-Za-z0-9]+[_-]key` alternative is what catches a name whose
# last segment is a bare `KEY` — `MODEL_REGISTRY_KEY`, `INFERENCE_KEY`. The
# `ai-security-audit` stream hunts exactly that shape (its check 3.5 detector
# matches `(MODEL|REGISTRY|INFERENCE).*(TOKEN|KEY|SECRET|PASSWORD)`), so the
# backstop has to know it too. A prefix segment is *required* rather than
# listing bare `key`, because a `secretKeyRef` block's `key: token` names which
# entry of a Secret is mounted, and that is a fact the finding is about.
_SECRET_KEY_WORDS = r"""
    password|passwd|token|secret|api[_-]?key|access[_-]?key
    |auth|authorization|credentials?
    |private[_-]?key|privatekey|clientkey|clientcertificate
    |client-key-data|client-certificate-data|cluster-?ca-?certificate
    |access[_-]?token|refresh[_-]?token|id[_-]?token|session[_-]?key
    |[A-Za-z0-9]+[_-]key
"""


# Matched as a YAML/JSON key with a value on the same line, so
# `kubectl get secret -o jsonpath='{.data.token}'` in an evidence *command* is
# untouched — there is no value after the colon.
#
# `lead` swallows a separator-delimited prefix because the credential word is
# almost never the whole name in the wild: anchored on the bare word, this
# pattern blanked `api_key=` and published `HF_TOKEN=`, `OPENAI_API_KEY=` and
# `AWS_SECRET_ACCESS_KEY=` intact. Separator-delimited, so a camelCase tail like
# `topologyKey:` still does not match — that is a field name far more often than
# it is a credential.
_SECRET_KEY_RE = re.compile(
    rf"""(?ix)
    ^(?P<lead>[\s"'\-]*"?(?:[A-Za-z0-9]+[_.\-])*)
    (?P<key>{_SECRET_KEY_WORDS})
    (?P<sep>"?\s*[:=]\s*)
    (?P<value>\S.*?)
    (?P<trail>\s*,?)$
    """,
    re.M,
)


# The same key/value shape when it is *not* the first thing on its line.
#
# `^` alone published this verbatim, and it is the ordinary shape of the
# evidence these audits collect rather than an exotic one:
#
#     args: ["--model", "meta-llama/Llama-3-8B", "--api-key=Tr0ub4dor3xK9"]
#     masterAuth: {clusterCaCertificate: LS0tLS1CRUdJTi…}
#
# An excerpt is a `-o json` or argv fragment far more often than it is a tidy
# YAML document, and in both of those every credential after the first sits
# mid-line. `evidence.excerpt` is rendered into a *public* issue, so the miss
# is a published credential.
#
# The start condition is a delimiter rather than nothing, which is what keeps
# the conservatism the anchored pattern buys with its separator-delimited
# prefix: the credential word still has to begin its own token, so
# `imagePullSecret: hf-creds` and `topologyKey: …` stay untouched.
#
# The value stops at the next delimiter instead of at the end of the line.
# Mid-line there is almost always something after it worth keeping — the rest
# of an argv list, the next field of a JSON object — and swallowing it would
# make the excerpt unreadable rather than safe. The one exception is a
# `bearer`/`basic` prefix: stopping at the space after it would blank the
# scheme and publish the token, which is the opposite of the point.
_SECRET_KEY_INLINE_RE = re.compile(
    rf"""(?ix)
    (?<=[\s,;{{\[(?&])
    (?P<lead>["'\-]*"?(?:[A-Za-z0-9]+[_.\-])*)
    (?P<key>{_SECRET_KEY_WORDS})
    (?P<sep>"?\s*[:=]\s*"?)
    (?P<value>(?:(?:bearer|basic)\s+)?[^\s"',;}}\])&]+)
    (?P<trail>)
    """,
)


# Values no field name can make secret. A boolean or an enum literal carries
# nothing, and an absolute path is where a credential lives rather than the
# credential itself — blanking `GOOGLE_APPLICATION_CREDENTIALS` costs the reader
# the one fact the finding is about. Both shapes are everywhere in
# `gcloud container clusters describe` output, which the prefix above newly
# reaches: without this, `workload_identity_auth: enabled` disappears.
#
# Consulted only from `_blank_named_value`, i.e. only once the key has already
# been established as a credential word. Every exemption therefore has to be
# defensible for the input `<credential-word>: <value>` specifically, which is
# why two earlier ones are gone:
#
#   * `\d+` — nothing in the GKE describe surface emits a credential word
#     followed by a bare integer (`token_ttl:` and friends do not match, since
#     the credential word has to end the segment), and it was unbounded, so a
#     40-digit numeric token published verbatim.
#   * an unrooted path — `password: /9j/4AAQSkZJRgABAQAAAQABAAD` is base64,
#     not a path. Requiring a real filesystem root keeps the case the comment
#     above defends and drops the one it never meant to cover.
_NON_SECRET_VALUE_RE = re.compile(
    r"""(?ix)^["']?(?:
        true|false|yes|no|on|off|enabled|disabled|none|null|nil|unset
        |/(?:etc|var|opt|run|usr|srv|mnt|home|root|tmp|data|secrets?|workspace)
            (?:/[A-Za-z0-9._\-]+)+
    )["']?$"""
)


# `scheme://user:password@host`. No field name announces this one — it arrives
# inside a `--model-url=` argument or a connection string — so it is redacted
# on shape wherever it appears, like a self-identifying token. The host survives
# because it is the half of the finding worth reading. The match starts at the
# literal `://`, not at the scheme: a scheme start can sit at every word
# boundary of a long run, and each one read the rest of the run before failing,
# which made the search quadratic. The scheme is kept either way, and a
# credential after a missing or malformed scheme is redacted too.
_URL_CREDENTIAL_RE = re.compile(r"(://[^\s:/@]+:)[^\s@/]+(@)")


# Token shapes that identify themselves. Redacted anywhere they appear, because
# a bearer token in the middle of a log line is still a bearer token.
#
# The last three are the ones an AI workload carries: a Hugging Face token, an
# OpenAI or Anthropic key, an NVIDIA NGC key. Their lengths are set well above
# the real minimum so that a Kubernetes object named `sk-something` has to be
# implausibly long before it is mistaken for a key.
_TOKEN_SHAPES = (
    r"gh[pousr]_[A-Za-z0-9]{16,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"ya29\.[A-Za-z0-9._\-]{20,}",
    r"AIza[A-Za-z0-9_\-]{30,}",
    r"xox[baprs]-[A-Za-z0-9\-]{10,}",
    r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",
    r"hf_[A-Za-z0-9]{20,}",
    r"sk-[A-Za-z0-9_\-]{32,}",
    r"nvapi-[A-Za-z0-9_\-]{32,}",
)
_TOKEN_SHAPE_RE = re.compile("(?:" + "|".join(_TOKEN_SHAPES) + ")")
# The JWT shape is tried apart from the rest (`_redact_token_shapes`), so
# the pass is linear in the text (#8324). One search finds the leftmost of
# another shape's match and an `eyJ`; no other shape starts with `e`, so at
# any position at most one of the two can start, and the JWT is tried only
# where `eyJ` is leftmost, which is what the alternation's `sub` does.
_JWT_SHAPE_RE = re.compile(next(shape for shape in _TOKEN_SHAPES if shape.startswith("eyJ")))
_OTHER_SHAPE_OR_JWT_PREFIX_RE = re.compile(
    "(?:" + "|".join(shape for shape in _TOKEN_SHAPES if not shape.startswith("eyJ")) + ")|(?P<jwt>eyJ)"
)
# A JWT's first segment as _JWT_SHAPE_RE reads it, up to its first `.` or
# other character outside the segment's alphabet.
_JWT_FIRST_SEGMENT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]*")


def _redact_token_shapes(text: str) -> str:
    """`_TOKEN_SHAPE_RE.sub(REDACTED, text)`, in time linear in the text.

    The alternation's `sub` tries the JWT shape at every `eyJ`, and each try
    reads the rest of its run before it fails, so a long run of `eyJ-eyJ-...`
    with no `.` took quadratic time. Here a JWT that fails at an `eyJ` makes
    the later `eyJ`s in its first segment skip the try: each reaches the same
    `.` with a shorter first segment and the same segments after it, so it
    fails too. The other shapes are still found inside that segment, by the
    same single search, which reads each position once.
    """
    pieces: list[str] = []
    kept_from = position = 0
    # Where the first segment of the last JWT that failed ends.
    jwt_fails_until = 0
    while True:
        found = _OTHER_SHAPE_OR_JWT_PREFIX_RE.search(text, position)
        if found is None:
            break
        if found.group("jwt") is None:
            match = found
        elif found.start() < jwt_fails_until:
            position = found.start() + 1
            continue
        else:
            match = _JWT_SHAPE_RE.match(text, found.start())
            if match is None:
                jwt_fails_until = _JWT_FIRST_SEGMENT_RE.match(text, found.start()).end()
                position = found.start() + 1
                continue
        pieces.append(text[kept_from : match.start()])
        pieces.append(REDACTED)
        kept_from = position = match.end()
    if not pieces:
        return text
    pieces.append(text[kept_from:])
    return "".join(pieces)


# The body between a PEM header and its footer, header and footer preserved so
# the reader can still see *what* was redacted. The leading indentation is
# captured because the two line scans that run after this one key on it — see
# `_redact_pem`.
_PEM_RE = re.compile(
    r"(?P<indent>[ \t]*)(?P<begin>-----BEGIN [A-Z0-9 ]*-----)"
    r"(?P<body>.*?)(?P<end>-----END [A-Z0-9 ]*-----)",
    re.S,
)


def _redact_pem(match: re.Match[str]) -> str:
    """Blank a PEM body, at the indentation the block was written at.

    Emitting the marker at column zero made this the first redactor to run and
    the last one that mattered. `_redact_secret_blocks` and
    `_redact_env_value_pairs` are line scans that close a block the moment a
    non-blank line stops being indented past its opener, so an unindented
    `[redacted]` in the middle of a Secret's `data:` payload closed the payload
    early: every entry *after* the private key — the `.dockerconfigjson`, the
    `ca.crt`, whatever else that Secret carried — was then published into a
    public issue verbatim. Preserving the indentation keeps the invariant those
    scans depend on.
    """
    indent = match.group("indent")
    return (
        f"{indent}{match.group('begin')}\n"
        f"{indent}{REDACTED}\n"
        f"{indent}{match.group('end')}"
    )


_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+([A-Za-z0-9._\-+/=]{12,})")


# The opener of a Kubernetes Secret payload. Everything indented under it is a
# credential by definition, whatever the individual keys are called.
_SECRET_BLOCK_RE = re.compile(r"^(\s*)(data|stringData)\s*:\s*$")


_INDENTED_PAIR_RE = re.compile(r"^(\s*)([\w.\-/]+)\s*:\s*(\S.*)$")


def _redact_secret_blocks(text: str) -> str:
    """Blank every value indented under a `data:` / `stringData:` key.

    A Secret's payload is credential material regardless of what the individual
    keys are named, so the key-name heuristic below cannot see it. Indentation
    is the only structure available in an excerpt, which is why this is a line
    scan rather than a YAML parse — the excerpt is a fragment, not a document.
    """
    out: list[str] = []
    block_indent: int | None = None
    for line in text.split("\n"):
        opener = _SECRET_BLOCK_RE.match(line)
        if opener:
            block_indent = len(opener.group(1))
            out.append(line)
            continue
        if block_indent is not None:
            pair = _INDENTED_PAIR_RE.match(line)
            if pair and len(pair.group(1)) > block_indent:
                out.append(f"{pair.group(1)}{pair.group(2)}: {REDACTED}")
                continue
            if line.strip() and (len(line) - len(line.lstrip())) <= block_indent:
                block_indent = None
        out.append(line)
    return "\n".join(out)


# An environment variable splits itself in half: the credential-ness lives on
# the `name:` line and the credential on the `value:` line below it, so the
# key-name scan sees neither — `value` names nothing and `name` carries nothing.
# That two-line pair is the exact shape `model-credential-plaintext-env` exists
# to find, which makes it the one shape this backstop must not miss.
#
# The credential word has to END the variable's name. The AI security SOP draws
# the same line when it tells the model not to flag `HF_TOKEN_PATH` or
# `OPENAI_API_KEY_FILE`: a name whose last segment is `PATH` or `FILE` says
# where a credential is kept, and that is a fact worth publishing.
_CREDENTIAL_NAME_RE = re.compile(rf"(?ix)^(?:[A-Za-z0-9]+[_.\-])*(?:{_SECRET_KEY_WORDS})$")


_ENV_NAME_RE = re.compile(r"""^[\s\-]*"?name"?\s*:\s*"?([A-Za-z0-9_.\-]+)"?,?\s*$""")


_ENV_VALUE_RE = re.compile(
    r"""^(?P<head>[\s\-]*"?value"?\s*:\s*)(?P<value>\S.*?)(?P<trail>,?\s*)$"""
)


# A `value:` whose payload is a YAML block scalar — `|`, `>`, either with a
# chomping indicator and/or an explicit indentation indicator. kubectl emits
# this whenever an environment variable contains a newline, which is exactly
# what a JSON service-account blob or a multi-line registry credential is.
_BLOCK_SCALAR_RE = re.compile(r"^[|>][+\-]?\d*$|^[|>]\d*[+\-]?$")


# The same pair collapsed onto one line, which is what `-o json | jq -c` gives.
_ENV_PAIR_INLINE_RE = re.compile(
    rf"""(?ix)
    (?P<head>"name"\s*:\s*"(?:[A-Za-z0-9]+[_.\-])*(?:{_SECRET_KEY_WORDS})"
        \s*,\s*"value"\s*:\s*")
    [^"]*
    (?P<tail>")
    """
)


def _redact_env_value_pairs(text: str) -> str:
    """Blank a `value:` whose `name:` names a credential.

    A line scan rather than a YAML parse for the same reason as the block scan
    above: an excerpt is a fragment, not a document. `name:` both arms and
    disarms, so a `valueFrom.secretKeyRef` block's inner `name: hf-creds`
    disarms before any `value:` is reached, and an excerpt that begins partway
    through an item — no `name:` line at all — never arms.

    Indentation closes the pair, as it does for a `data:` block. An env
    variable's `value:` sits at or below its `name:`, so anything that
    outdents past the `name:` has left the item — which keeps a Secret
    *called* `hf-token` from arming some unrelated `value:` further down the
    excerpt.

    A block scalar is the one shape where the `value:` line does not carry the
    value: `value: |` is a header, and the credential is on the indented lines
    below it. Blanking the header alone left the payload published *and* the
    excerpt unparseable, so the header is kept and the body is what gets
    replaced.
    """
    out: list[str] = []
    armed_indent: int | None = None
    block_indent: int | None = None
    for line in text.split("\n"):
        indent = len(line) - len(line.lstrip())
        if block_indent is not None:
            # A block scalar runs until something indents no further than the
            # `value:` that opened it. Blank lines belong to the body.
            if not line.strip() or indent > block_indent:
                continue
            block_indent = None
        name = _ENV_NAME_RE.match(line)
        if name:
            armed_indent = indent if _CREDENTIAL_NAME_RE.match(name.group(1)) else None
            out.append(line)
            continue
        value = _ENV_VALUE_RE.match(line)
        if value:
            if armed_indent is not None and indent >= armed_indent:
                armed_indent = None
                if _BLOCK_SCALAR_RE.match(value.group("value").strip()):
                    out.append(line)
                    out.append(f"{' ' * (indent + 2)}{REDACTED}")
                    block_indent = indent
                else:
                    out.append(f"{value.group('head')}{REDACTED}{value.group('trail')}")
                continue
            armed_indent = None
        elif line.strip() and armed_indent is not None and indent <= armed_indent:
            armed_indent = None
        out.append(line)
    return "\n".join(out)


def _blank_named_value(match: re.Match[str]) -> str:
    """Replace a credential-named field's value, keeping the name visible.

    The name survives so the reader knows what was hidden — including the
    prefix, since `[redacted]` under a bare `TOKEN:` would misname the variable
    the finding is about.
    """
    if _NON_SECRET_VALUE_RE.match(match.group("value")):
        return match.group(0)
    lead, key, sep, trail = (match.group(g) for g in ("lead", "key", "sep", "trail"))
    return f"{lead}{key}{sep}{REDACTED}{trail}"


def redact_secrets(text: str | None) -> str:
    """Strip high-confidence credential shapes out of model-authored text.

    Every governance SOP tells the model never to paste a Secret's `data:`, a
    token, or a private key into evidence, and promises this backstop for when
    it does anyway. Six shapes: a PEM body, a `data:`/`stringData:` payload, an
    environment variable whose *name* is a credential, a *named* field with a
    value after it — at the start of its line or anywhere later on it — an
    `Authorization:` header, and a self-identifying token prefix.

    It is deliberately conservative — never bare base64, never a boolean, never
    an absolute path — because audit evidence legitimately contains base64 and
    long opaque identifiers, and over-redaction destroys the artifact's whole
    purpose.

    A backstop, not a licence. Anything that reaches here has already been
    written into a file on disk.
    """
    if not text:
        return ""
    out = _PEM_RE.sub(_redact_pem, str(text))
    out = _redact_secret_blocks(out)
    out = _redact_env_value_pairs(out)
    out = _ENV_PAIR_INLINE_RE.sub(rf"\g<head>{REDACTED}\g<tail>", out)
    # Mid-line first. The anchored pattern replaces its value to the end of the
    # line, so running it first would leave the marker as the only thing the
    # mid-line pattern could still find on that line and redact it twice.
    out = _SECRET_KEY_INLINE_RE.sub(_blank_named_value, out)
    out = _SECRET_KEY_RE.sub(_blank_named_value, out)
    out = _BEARER_RE.sub(rf"\1 {REDACTED}", out)
    out = _URL_CREDENTIAL_RE.sub(rf"\1{REDACTED}\2", out)
    return _redact_token_shapes(out)


def publishable_text(text: str | None) -> str:
    """Redact, then take the comment opener out of text bound for a published body.

    The one gate every piece of model- or fleet-authored text passes on its
    way into an issue body or a comment: titles and impacts through
    `clip_text`, table cells through `_cell`, identity rows through `_ident`,
    evidence through `trim_excerpt` and `trim_command`, and the coverage-gap
    sentences, which redact early because they leave by the run-summary JSON
    as well — that line is relayed into chat, which renders Markdown too, so
    the escape is right on both doors.

    Redaction alone was not enough once the held section existed. A hidden
    comment forged inside free text could at worst confuse one run's read of
    one body before; between the held-section brackets it becomes an id list
    that every later run carries forward and no later run can clear, because
    a run without a manifest has no evidence to contradict it with. Own-line
    marker matching in `_held_span` narrows that to a multi-line title
    carrying a whole begin/list/end trio; this closes it, and is why a title
    cannot spell `<!--` in the rendered body at all.
    """
    return redact_secrets(text).replace(COMMENT_OPENER, COMMENT_OPENER_ESCAPED)


def clip_text(text: str | None, limit: int) -> str:
    """Redact, then clip a free-text schema field to `limit` characters.

    Every free-text field is capped, not only the evidence: `title`, `impact`,
    the three `recommendation` sub-fields and `remediation.note` were uncapped,
    and since `split_findings_for_body` guarantees at least one finding always
    renders in full, a single oversized field could push the body past GitHub's
    limit and publish nothing at all.
    """
    value = publishable_text(text).strip()
    if len(value) <= limit:
        return value
    return value[:limit].rstrip() + " …(truncated)"


def _require_repo_relative(path: str, where: str) -> str:
    """A remediation path is staged with `git add` — keep it inside the repo.

    Returns the **normalised** path. Normalising here rather than at each call
    site is what makes `remediation_groups` correct: `a/b.yaml` and `./a/b.yaml`
    name one file, and a grouper that compares raw strings puts them in two
    groups, opens two pull requests against the same file, and the second one
    conflicts. Every downstream consumer — grouping, the branch digest, the
    `git add` pathspec, the existence check — sees the same spelling.
    """
    if not isinstance(path, str) or not path.strip():
        raise ValidationError(f"{where}: required, must be a non-empty path")
    if "\x00" in path:
        raise ValidationError(f"{where}: must not contain a NUL byte")
    if "\\" in path or path.startswith("/") or PurePosixPath(path).is_absolute():
        raise ValidationError(
            f"{where}: must be a POSIX path relative to the repository root, got {path!r}"
        )
    if path.startswith(":"):
        raise ValidationError(
            f"{where}: must not begin with ':' — git reads a leading colon as a "
            f"pathspec magic prefix, not a filename; got {path!r}"
        )
    found = [char for char in GLOB_METACHARACTERS if char in path]
    if found:
        raise ValidationError(
            f"{where}: must name one literal file, not a glob "
            f"(contains {', '.join(repr(c) for c in found)}), got {path!r}"
        )

    # Drop the no-op segments git itself would drop, then judge what remains.
    # Checking `..` before this would pass `a/./../../etc`, whose *parts* start
    # with a legitimate-looking `a`.
    parts = [p for p in PurePosixPath(path).parts if p not in ("", ".")]
    if ".." in parts:
        raise ValidationError(
            f"{where}: must not escape the repository root ('..' segment), got {path!r}"
        )
    if not parts:
        raise ValidationError(
            f"{where}: must name a file inside the repository, got {path!r}"
        )
    # Every part, case-folded — not just the first, and not case-sensitively.
    # `sub/.git/config` is a submodule's repository state and writing there
    # rewrites where that submodule points; `.GIT/config` is the same file as
    # `.git/config` on the case-insensitive filesystems this runs on
    # (macOS by default, and any repo checked out on one), so a case-sensitive
    # test is a guard the attacker picks the spelling around.
    for part in parts:
        if part.casefold() == ".git":
            raise ValidationError(
                f"{where}: must not write inside '.git' — that is a repository's "
                f"own state, not a manifest; got {path!r}"
            )
    if path.endswith("/"):
        raise ValidationError(
            f"{where}: must name one file, not a directory, got {path!r}"
        )
    return "/".join(parts)


def _id_segment(value: str) -> str:
    """One interpolated value, reduced to the id charset minus the separator.

    `.` is squeezed out along with everything else outside `[a-z0-9-]`, so a
    value can never manufacture a segment boundary. That is what makes
    `ID_SEGMENTS` a structural invariant rather than a hope: an object named
    `widgets.example.com` used to split a four-segment id into six, and no
    amount of counting dots could tell that apart from a legacy scheme.
    Squeezing runs of `-` keeps `Cluster//foo` and `Cluster/foo` from being two
    findings. An empty result becomes the same sentinel an absent value gets —
    every segment is non-empty, so `..` cannot occur and the `git
    check-ref-format` half of `validate_finding_id` is unreachable by
    construction.
    """
    out = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return out or ID_EMPTY_SEGMENT


def _split_note(text: str) -> tuple[str, str] | None:
    """`(frontmatter, body)` of a note that opens with `---`, or None when it does not.

    None for a file that does not open with the delimiter, or opens one and
    never closes it: neither is an OKF note, and neither declares anything.
    A leading UTF-8 byte-order mark is not part of the first line: without
    this a note saved by an editor that writes one would be read, counted
    as searched and declare nothing, with no warning anywhere.

    A delimiter starts at column 0. YAML's document markers do, and an
    indented `---` or `...` inside a block scalar (`notes: |` holding a
    horizontal rule) is content; closing the frontmatter there would hand
    PyYAML a truncated prefix and drop every `declares:` item after it,
    with the note read and the repository counted as searched.
    """
    lines = normalise_newlines(text).lstrip(UTF8_BOM).split("\n")
    if not lines or lines[0].rstrip() != FRONTMATTER_DELIMITER:
        return None
    for index in range(1, len(lines)):
        if lines[index].rstrip() in FRONTMATTER_END_DELIMITERS:
            return "\n".join(lines[1:index]), "\n".join(lines[index + 1 :])
    return None


def split_frontmatter(text: str) -> str | None:
    """The YAML between a leading `---` line and the next `---`/`...` line, or None."""
    split = _split_note(text)
    return split[0] if split is not None else None


def _note_excerpt(front: dict, text: str, path: str) -> str:
    """What the ledger's Declaration cell shows: the note's title, else its first heading, else its path."""
    title = front.get(OKF_TITLE_KEY)
    if isinstance(title, str) and title.strip():
        return clip_text(title, MAX_TITLE_CHARS)
    split = _split_note(text)
    body = split[1] if split is not None else text
    for heading in HEADING_RE.finditer(strip_fenced_blocks(body)):
        # A heading that is nothing but its closing sequence (`# ###`) is
        # empty once trimmed, and an empty excerpt names nothing.
        text = heading.group("text").rstrip(HEADING_TRAILER_CHARS)
        if text:
            return clip_text(text, MAX_TITLE_CHARS)
    return clip_text(path, MAX_TITLE_CHARS)


def _read_declares(text: str, *, where: str | None) -> tuple[dict | None, list | None, str | None]:
    """`(frontmatter, declares, reason)`: the note's `declares` list, or why there is none.

    The one ladder every reader of a note walks. `parse_declarations` walks it
    with `where` set and logs the two shapes the SOP promises a WARNING for
    (frontmatter that is not YAML, a `declares` that is not a list); the pool
    verifier walks it with `where` None to print the reason to an operator, so
    the explanation it gives is this function's and cannot drift from the
    parser's. `reason` is None when `declares` is a non-empty list, which may
    still yield nothing once each item is checked.
    """
    import yaml

    front_text = split_frontmatter(text)
    if front_text is None:
        return None, None, "it has no frontmatter: the first line must be `---` and a `---` or `...` line must close it"
    try:
        front = yaml.safe_load(front_text)
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        # The other two are PyYAML's own, raised outside the `YAMLError`
        # tree: an unquoted `2026-02-30` or `T25:00` is resolved as a
        # timestamp and built with `datetime`, which raises `ValueError`,
        # and the pure-Python loader composes nested flow collections
        # recursively, so a few hundred nested `[` raise `RecursionError`.
        # Left uncaught either would cost the repository its entry, not the
        # note its declaration.
        if where is not None:
            log(f"WARNING: {where}: frontmatter is not valid YAML ({exc}); no declaration read from it.")
        return None, None, f"its frontmatter is not valid YAML ({type(exc).__name__})"
    if not isinstance(front, dict):
        return None, None, f"its frontmatter is a YAML {type(front).__name__}, not a mapping, so it is not an OKF note"
    if OKF_TYPE_KEY not in front:
        return None, None, f"its frontmatter has no `{OKF_TYPE_KEY}`, so it is not an OKF note"
    declares = front.get(DECLARES_KEY)
    if declares is None:
        return front, None, f"its frontmatter has no `{DECLARES_KEY}` list"
    if not isinstance(declares, list):
        if where is not None:
            log(f"WARNING: {where}: `{DECLARES_KEY}` must be a list of items; none read.")
        return front, None, f"its `{DECLARES_KEY}` is not a list"
    if not declares:
        return front, [], f"its `{DECLARES_KEY}` list is empty"
    return front, declares, None


def parse_declarations(
    text: str, *, repo: str, path: str, declarable: frozenset[str]
) -> list[dict]:
    """The declarations one note carries, each as the entry `finish` joins on.

    A note counts when it is an OKF document — frontmatter carrying `type` —
    whose `declares` is a list. Each item needs `check` (a declarable slug),
    `namespace` (a string, empty for a cluster-scoped object) and `object` as
    `Kind/name`; `cluster` is optional and, when present, a non-empty string.
    An item that fails any of that is skipped with a warning naming the file
    and the item, and the rest of the note still counts: one typo silences one
    declaration, not the file.

    Frontmatter that PyYAML cannot parse yields nothing for the file, with a
    warning; a file with no frontmatter, no `type` or no `declares` yields
    nothing and says nothing, because most notes are not declarations.
    """
    where = f"{repo}:{path}"
    front, declares, _reason = _read_declares(text, where=where)
    if not declares:
        return []
    excerpt = _note_excerpt(front, text, path)
    out: list[dict] = []
    for index, item in enumerate(declares):
        item_where = f"{where} {DECLARES_KEY}[{index}]"
        if not isinstance(item, dict):
            log(f"WARNING: {item_where}: expected an object; skipped.")
            continue
        missing = [
            field
            for field in DECLARATION_ITEM_FIELDS
            if not isinstance(item.get(field), str)
        ]
        if missing:
            log(f"WARNING: {item_where}: missing or non-string {', '.join(missing)}; skipped.")
            continue
        check = item["check"].strip()
        if check not in declarable:
            if any(check in checks for checks in DECLARABLE_BY_AUDIT.values()):
                # Another stream's posture: the note is read by every stream
                # and each takes its own items, so this is not a malformed item.
                log(f"NOTE: {item_where}: {check!r} is another stream's posture; not this one's to move.")
            else:
                log(
                    f"WARNING: {item_where}: {check!r} is not a check a declaration may "
                    "justify; skipped."
                )
            continue
        raw_object = item["object"].strip()
        # Each side of the slash on its own: `Deployment / api` is a hand-typed
        # spelling of `Deployment/api`. The join would fold the spacing anyway,
        # since it reduces each field as the finding id does; stripping here
        # keeps the filed entry, and the `Kind/name` the ledger prints from it,
        # in the canonical spelling.
        kind, _, name = (part.strip() for part in raw_object.partition("/"))
        if not kind or not name or "/" in name:
            log(f"WARNING: {item_where}: object must be Kind/name, got {raw_object!r}; skipped.")
            continue
        obj = f"{kind}/{name}"
        scope_reason = _rollup_scope_reason(check, obj, item["namespace"])
        if scope_reason:
            # Said here, where every item passes: `finish` refuses the item
            # on the join too, but only where a finding meets its key, and
            # silently on the manifest route.
            log(f"WARNING: {item_where}: {obj!r} {scope_reason}; a declaration names one object, never a roll-up; skipped.")
            continue
        namespace = item["namespace"].strip()
        if namespace and check in UNNAMESPACED_CHECKS:
            # The finding for these checks carries no namespace (the
            # validator empties the worker's, `fold_unnamespaced_check`); an
            # owner who wrote one here meant the same object, and an item
            # filed as written would join nothing.
            log(
                f"NOTE: {item_where}: {check!r} names an object outside any namespace; "
                f"namespace {namespace!r} is read as empty."
            )
            namespace = ""
        entry = {
            "check": check,
            "namespace": namespace,
            "object": obj,
            "repo": repo,
            "path": path,
            "excerpt": excerpt,
        }
        if DECLARATION_CLUSTER_FIELD in item:
            cluster = item[DECLARATION_CLUSTER_FIELD]
            if not isinstance(cluster, str) or not cluster.strip():
                log(
                    f"WARNING: {item_where}: {DECLARATION_CLUSTER_FIELD} must be a "
                    "non-empty string when present, or omitted for a fleet-wide "
                    "declaration; skipped."
                )
                continue
            entry[DECLARATION_CLUSTER_FIELD] = cluster.strip()
        if DECLARATION_EXPIRES_FIELD in item:
            expires = parse_declaration_expiry(item[DECLARATION_EXPIRES_FIELD])
            if expires is None:
                log(
                    f"WARNING: {item_where}: {DECLARATION_EXPIRES_FIELD} must be one date as "
                    f"{DECLARATION_EXPIRES_FORMAT_HINT} (UTC) when present, got "
                    f"{item[DECLARATION_EXPIRES_FIELD]!r}; skipped."
                )
                continue
            # Filed as the date, not judged here: `finish` holds it to the
            # day the run started (`run_start_day`), the same day it holds a
            # hand-written entry to, so a file `start` wrote before midnight
            # is read the same way after it.
            entry[DECLARATION_EXPIRES_FIELD] = expires
        out.append(entry)
    return out


def parse_declaration_expiry(value: object) -> str | None:
    """`value` as the filed `expires` string, or None when it is not one calendar date.

    A `date` is what PyYAML builds from a bare `2027-01-31`; a `datetime` is
    what it builds from a bare timestamp, and is refused before the `date`
    test because it is a subclass of it. A string must round-trip through the
    format: `strptime` alone takes `2027-1-5`, and one spelling is the point.
    """
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value.strftime(DECLARATION_EXPIRES_FORMAT)
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        parsed = datetime.strptime(text, DECLARATION_EXPIRES_FORMAT)
    except ValueError:
        return None
    return text if parsed.strftime(DECLARATION_EXPIRES_FORMAT) == text else None


def _symlinked_component(tree: Path, relative: str) -> str | None:
    """The first component of `relative` under `tree` that is a symlink, or None.

    Repo-relative, for the warning that names it.
    """
    probe = Path(tree)
    for part in PurePosixPath(relative).parts:
        probe = probe / part
        if probe.is_symlink():
            return probe.relative_to(tree).as_posix()
    return None


def read_intent_paths(tree: Path, repo: str) -> list[str]:
    """The repo-relative prefixes `.kube-agents/intent.yaml` bounds the search to.

    An empty list means the whole tree, and stderr says why: the file (or its
    directory) is a symlink, is absent, is not YAML, has no `paths` list, or
    names a path the remediation-path rules or the broker's path validator
    refuse. Any one bad path discards the whole bound rather than the one
    path, because a bound that silently narrowed itself would read as the
    owner's choice.
    """
    import yaml

    # Lazy, as `gitops_workspace` is (the module comment on `sys.path`).
    import workspace_paths

    intent = tree / INTENT_FILE
    where = f"{repo}:{INTENT_FILE}"
    # Before `is_file`, which follows a link. A directory-mode tree is a real
    # clone and git materialises a committed symlink, so the one file that
    # sets the bound is held to the rule `note_paths` applies to every note:
    # a link is a path out of the copy the bound is checked against.
    linked = _symlinked_component(tree, INTENT_FILE)
    if linked is not None:
        log(
            f"WARNING: {where}: `{linked}` is a symbolic link, which is never "
            "followed; searching the whole tree."
        )
        return []
    if not intent.is_file():
        log(f"{where}: absent; searching the whole tree.")
        return []
    try:
        data = yaml.safe_load(intent.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError, RecursionError) as exc:
        # `ValueError`: an unquoted date PyYAML resolves and `datetime` refuses;
        # `RecursionError`: a flow collection nested past the recursion limit.
        # Both as in `parse_declarations`.
        log(f"WARNING: {where}: unreadable ({exc}); searching the whole tree.")
        return []
    paths = data.get(INTENT_PATHS_KEY) if isinstance(data, dict) else None
    if not isinstance(paths, list) or not paths:
        log(
            f"WARNING: {where}: `{INTENT_PATHS_KEY}` must be a non-empty list of "
            "repo-relative prefixes; searching the whole tree."
        )
        return []
    out: list[str] = []
    for index, raw in enumerate(paths):
        item = f"{INTENT_PATHS_KEY}[{index}]"
        try:
            if not isinstance(raw, str):
                raise ValidationError(f"{item}: expected a string")
            prefix = _require_repo_relative(raw.rstrip("/"), item)
            # The broker's validator, on the spelling the copy is asked for.
            # The remediation-path rules let surrounding whitespace (a quoted
            # `"knowledge/ "`) and a control character through; a content-mode
            # `clone --prefix` runs the prefix through `validate_path` and
            # exits non-zero on them, which would leave the repository
            # unsearched every run with the clone blamed, while directory
            # mode read the whole tree. Refused here, in both modes, the
            # bound falls to the whole tree with the reason named.
            try:
                workspace_paths.validate_path(prefix)
            except workspace_paths.WorkspaceError as exc:
                raise ValidationError(f"{item}: {exc}") from exc
            out.append(prefix)
        except ValidationError as exc:
            log(f"WARNING: {where}: {exc}; searching the whole tree.")
            return []
    return out


def _under_prefixes(path: str, prefixes: list[str]) -> bool:
    return not prefixes or any(path == p or path.startswith(p + "/") for p in prefixes)


def _unmatched_prefixes(tree: Path, prefixes: list[str], skipped: tuple[str, ...] = ()) -> list[str]:
    """The prefixes in `prefixes` with nothing behind them in the copy at `tree`.

    A prefix is matched when it names a file or directory in the copy — not
    through a symlink at any component of it, which the walk never follows —
    or when the broker reported skipping a file under it, which is a file
    the repository has even though the copy does not. Git tracks no empty
    directory, so a prefix that matches nothing names nothing at this commit.
    """
    out: list[str] = []
    for prefix in prefixes:
        # `Path.is_symlink` inspects the last component only; a prefix behind
        # a linked directory exists through the link and the walk, which
        # never enters one, would read nothing under it while the bound
        # stood, and the repository would be credited with a search.
        if _symlinked_component(tree, prefix) is not None or not (tree / prefix).exists():
            if not any(_under_prefixes(path, [prefix]) for path in skipped):
                out.append(prefix)
    return out


def _whole_tree_for_unmatched(repo: str, unmatched: list[str]) -> None:
    log(
        f"WARNING: {repo}:{INTENT_FILE}: {', '.join(f'`{p}`' for p in unmatched)} "
        "names nothing in the repository at this commit; searching the whole tree."
    )


def _bounds_searched_notes(rel: str, prefixes: list[str]) -> bool:
    """Whether a directory the walk could not enter may hold a searched note.

    True for the tree root, for a directory at or under a prefix, and for an
    ancestor of one; a directory the bound excludes cannot have held one.
    """
    if rel in ("", ".") or _under_prefixes(rel, prefixes):
        return True
    return any(prefix.startswith(rel + "/") for prefix in prefixes)


def note_paths(tree: Path, prefixes: list[str]) -> tuple[list[str], list[str]]:
    """`(notes, unlisted)`: every `.md` under `tree` within `prefixes`, and the directories the walk could not enter.

    Both repo-relative and sorted. `.git` is never entered and a symlink —
    file or directory — is never followed: the bound was checked against
    paths inside the copy, and a link is a path out of it. A directory
    `os.walk` could not list is reported when it lies where a searched note
    could be, because the notes under it were never seen and the repository
    must not be called read.
    """
    out: list[str] = []
    unlisted: list[str] = []

    def could_not_enter(exc: OSError) -> None:
        failed = Path(str(exc.filename or tree))
        try:
            rel = failed.relative_to(tree).as_posix()
        except ValueError:
            rel = failed.as_posix()
        if _bounds_searched_notes(rel, prefixes):
            unlisted.append(rel)

    for current, dirs, files in os.walk(tree, onerror=could_not_enter, followlinks=False):
        here = Path(current)
        dirs[:] = sorted(
            d for d in dirs if d not in SKIPPED_TREE_DIRS and not (here / d).is_symlink()
        )
        for name in sorted(files):
            if not name.endswith(NOTE_SUFFIX) or (here / name).is_symlink():
                continue
            rel = (here / name).relative_to(tree).as_posix()
            if _under_prefixes(rel, prefixes):
                out.append(rel)
    return out, sorted(unlisted)


def search_tree(
    tree: Path,
    *,
    repo: str,
    declarable: frozenset[str],
    prefixes: list[str] | None = None,
) -> tuple[list[dict], list[str], list[str]]:
    """Read one repository copy: `(declarations, prefixes applied, paths not read)`.

    `prefixes` is the bound when the caller already read the intent file (a
    content-mode copy fetched it first); None reads it from the tree. The
    third element names every note under the bound the harness could not read
    — not UTF-8, unreadable, or in a directory it could not list. It is the
    local twin of a note the broker withheld, and the caller treats it the
    same way: a repository with one is not searched, because a declaration in
    that note would go unhonoured while the record said the repository was
    read.
    """
    if prefixes is None:
        prefixes = read_intent_paths(tree, repo)
        # A content-mode copy checked this before it fetched; a whole tree
        # is checked here, against the same copy the walk will read.
        unmatched = _unmatched_prefixes(tree, prefixes)
        if unmatched:
            _whole_tree_for_unmatched(repo, unmatched)
            prefixes = []
    notes, unread = note_paths(tree, prefixes)
    found: list[dict] = []
    for rel in notes:
        try:
            text = (tree / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            log(f"WARNING: {repo}:{rel}: unreadable ({exc}).")
            unread.append(rel)
            continue
        found.extend(parse_declarations(text, repo=repo, path=rel, declarable=declarable))
    return found, prefixes, unread


def _object_kind_segment(obj: str) -> str:
    """The kind of `Kind/name`, folded as the join folds the whole object.

    `_id_segment` squeezes every run outside `[a-z0-9]` to one `-`, so
    `Namespace/x`, `Namespace x` and `namespace-x` are all `namespace-x` to
    the join; the kind is what stands before the first `-` of that.
    """
    return _id_segment(obj).partition("-")[0]


def _rollup_scope_reason(check: str, obj: str, namespace: str = "") -> str | None:
    """Why `obj` is not an object `check` names — a roll-up's scope, or a kind the check never files — or None.

    A check with fixed object kinds accepts only those
    (`DECLARABLE_OBJECT_KINDS`: the cost checks, the stockout pool check,
    the compute snapshot check, the networking peering check, and the
    compliance ServiceAccount check). The two
    controller checks file whatever
    kind owns the pod, so they refuse a namespace spelling always and a
    `Cluster/` or `Project/` only with an empty namespace, the roll-up's
    shape: a controller carries its namespace, a §5 collapse or the 3.5
    roll-up does not. A check in neither table is not judged here.
    """
    kind = _object_kind_segment(obj)
    if check in COST_CONTROLLER_CHECKS:
        if kind in NAMESPACE_KIND_SPELLINGS:
            return f"names a namespace (`{kind}/`), which owns no pod a {check} finding names"
        if kind in UNNAMESPACED_SCOPE_SPELLINGS and not str(namespace or "").strip():
            return f"names a roll-up's scope (`{kind}/` with no namespace), not a controller a {check} finding names"
        return None
    allowed = DECLARABLE_OBJECT_KINDS.get(check)
    if allowed is not None and kind not in allowed:
        return f"names a `{kind}/`, not one of the kinds a {check} finding names ({', '.join(sorted(allowed))})"
    return None


def strip_fenced_blocks(text: str) -> str:
    """Drop fenced code blocks so a `/remediate` quoted in evidence never fires.

    A non-greedy ```…``` regex is the obvious implementation and it is wrong in
    the direction that matters. Given three fences it pairs the first with the
    second and leaves the third dangling, so text between fence 2 and fence 3 —
    text that is *inside* a code block to every Markdown renderer, and to the
    human who wrote it — survives stripping and its `/remediate` fires. Quoting
    a command to discuss it is the single most likely thing to be written in
    one of these issues.

    So: CommonMark's actual rule. A fence opens on a run of three or more
    backticks or tildes, indented at most three spaces; it closes on a run of
    the same character, at least as long, indented at most three spaces, with
    nothing else on the line. An unterminated fence runs to the end.

    The indentation bound is the half that is easy to drop and expensive to
    lose. Strip each line first and `    ``` ` — four spaces, which CommonMark
    and GitHub both render as literal text inside the enclosing block — reads
    as a closer, the block ends four lines early, and the `/remediate` the
    author put inside it to talk *about* fires as a command.

    Stripped lines are replaced with blank lines rather than deleted, preserving
    line boundaries so that a code fence interrupts enclosing paragraphs and
    subsequent commands are not swallowed by upstream paragraph continuation.
    """
    if not text:
        return ""
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.split("\n"):
        if fence_char:
            closer = line.rstrip()
            if (
                len(closer) - len(closer.lstrip(" ")) <= 3
                and set(closer.lstrip(" ")) == {fence_char}
                and len(closer.lstrip(" ")) >= fence_len
            ):
                fence_char = ""
                fence_len = 0
            out.append("")
            continue
        match = FENCE_OPEN_RE.match(line)
        if match:
            fence_char = match.group(1)[0]
            fence_len = len(match.group(1))
            out.append("")
            continue
        out.append(line)
    return "\n".join(out)


# The credential broker's half (#7950): a run's declared-intent record, computed
# from one revision of the install's GitOps repository by the search above, so
# no task's words reach it. The record's keys are the ones the fleet-audit
# harness's `finish` reads back when it folds a delegated search (#7950).
RECORD_RUN_ID_KEY = "run_id"
RECORD_REPO_KEY = "repo"
RECORD_SEARCHED_KEY = "searched"
RECORD_DECLARATIONS_KEY = "declarations"
RECORD_PATHS_KEY = "paths"
RECORD_COMPUTED_BY_KEY = "computed_by"
RECORD_COMPUTED_BY_BROKER = "broker"
# A commit id, as `git rev-parse` prints it: SHA-1 or SHA-256.
_REVISION_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# What an archived symlink becomes in the copy: a link to a name that is in no
# repository, so it is still a link to every reader above (which never follows
# one) and names nothing if some later reader did. Its own target is never
# written, so no link in the copy points out of it.
INERT_LINK_TARGET = ".declared-intent-inert-link"


class UnsafeArchive(ValueError):
    """An archive member whose name would land outside the copy, or a type the copy refuses."""


def extract_archive(archive: bytes, into: Path) -> None:
    """Write a `git archive --format=tar` of one revision into the empty directory `into`.

    Regular files and directories as they are; a symlink as a link to
    INERT_LINK_TARGET, so the readers see a link where the checkout has one
    and nothing it pointed at is reachable. Any other member type, and any
    name that is absolute, holds `..` or an empty part, or passes through a
    link, raises UnsafeArchive: the record is then not computed at all.
    """
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        for member in tar:
            if member.type == tarfile.XGLTYPE or member.name == "pax_global_header":
                continue
            name = member.name.rstrip("/")
            # Split by hand: PurePosixPath drops "" and "." segments, which
            # are refused here, not normalised away.
            parts = tuple(name.split("/"))
            if not name or name.startswith("/") or any(part in ("", ".", "..") for part in parts):
                raise UnsafeArchive(f"archive member {member.name!r} is not a plain repository-relative name")
            dest = into.joinpath(*parts)
            if _symlinked_component(into, PurePosixPath(*parts[:-1]).as_posix() if len(parts) > 1 else "") is not None:
                raise UnsafeArchive(f"archive member {member.name!r} passes through a link")
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            if member.issym():
                os.symlink(INERT_LINK_TARGET, dest)
            elif member.isreg():
                source = tar.extractfile(member)
                if source is None:
                    raise UnsafeArchive(f"archive member {member.name!r} has no content")
                with source, open(dest, "xb") as out:
                    out.write(source.read())
            else:
                raise UnsafeArchive(f"archive member {member.name!r} is not a file, directory or link")


def unsearched_record(*, repo: str, run_id: str) -> dict:
    """A record that credits no search: `searched` and `declarations` empty."""
    return {
        RECORD_RUN_ID_KEY: run_id,
        RECORD_REPO_KEY: repo,
        RECORD_SEARCHED_KEY: [],
        RECORD_DECLARATIONS_KEY: [],
        RECORD_PATHS_KEY: [],
        RECORD_COMPUTED_BY_KEY: RECORD_COMPUTED_BY_BROKER,
    }


def broker_record(tree: Path, *, repo: str, revision: str, audit_id: str, run_id: str) -> dict:
    """The declared-intent record for `run_id`, from the copy of `repo` at `revision` in `tree`.

    The same search `start` runs on a checkout (`search_tree`), on the same
    rules: a stream with no declared-intent step searches nothing, and a copy
    with a note under the bound the search could not read is not searched.
    `searched` then holds nothing, `declarations` nothing, and `finish`
    withholds every declarable posture for the run, as it does when its own
    search fails.
    """
    record = unsearched_record(repo=repo, run_id=run_id)
    declarable = declarable_checks(audit_id)
    if not declarable:
        return record
    if not _REVISION_RE.fullmatch(revision or ""):
        log(f"WARNING: {repo}: no commit id for the copy; not searched.")
        return record
    found, prefixes, unread = search_tree(tree, repo=repo, declarable=declarable)
    if unread:
        log(
            f"WARNING: {repo}: {len(unread)} path(s) under the searched paths could not be read "
            f"({', '.join(unread[:5])}); not searched."
        )
        return record
    record[RECORD_SEARCHED_KEY] = [f"{repo}@{revision}"]
    record[RECORD_DECLARATIONS_KEY] = found
    record[RECORD_PATHS_KEY] = prefixes
    return record
