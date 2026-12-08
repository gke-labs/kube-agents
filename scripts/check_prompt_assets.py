#!/usr/bin/env python3
"""Verify that the agent's instructions point at assets that exist.

The Platform Agent is steered by Markdown and one JSON file: a persona, a set
of governance SOPs, thirty-odd skill bundles, and the cron prompts that start
the autonomous watchdogs. Those documents name other files -- ``read the SOP at
'governance/compliance_audit_sop.md'``, ``run ``scripts/audit_run.py```, ``defer
to the `gke-compute-classes` skill`` -- and nothing has ever checked that the
things they name are there.

That matters more here than a broken link in a document does, because nobody is
reading these at review time. A skill renamed in one directory and cited under
its old name somewhere else compiles, lints, formats and merges clean; the cost
lands at 06:20 the next morning, inside an agent that quietly cannot find what
it was told to open and carries on without it. The failure is a *worse* answer,
not an error, so it does not page anyone -- it just makes the fleet report
slightly less true, indefinitely.

Eight checks, all offline and standard library only:

``asset-path``
    Every path reference in an instruction file resolves to a real file.
``skill-ref``
    Every skill named in prose or in a cron job's ``skills`` array is a real
    skill directory with a ``SKILL.md``.
``skill-manifest``
    A ``SKILL.md``'s YAML frontmatter is valid (no duplicate top-level keys,
    no tab indentation or non-mapping lines, valid block-scalar and
    quoted-scalar grammar, no unquoted ``: ``/``:\t`` or reserved YAML
    indicator prefixes on scalar keys, no lists or non-string YAML literals on
    scalar keys), its ``name`` matches the directory it lives in, and its
    ``description`` is non-empty and at most ``MAX_SKILL_DESCRIPTION_BYTES``
    (1,024 UTF-8 bytes, matching ``a2a/lib/persona/load.go``; pre-existing
    exceptions are pinned in monotonic ratchet
    ``LEGACY_LONG_DESCRIPTION_SKILLS``). It reads every skill tree in
    ``MANIFEST_TREE_GLOBS``: the shipped trees and ``.agents/skills``.
``cluster-skill-kubeconfig``
    Every instruction file under ``agents/cluster/skills/`` relies on the
    cluster profile's pinned kubeconfig instead of instructing the agent to run
    ``gcloud container clusters get-credentials`` or
    ``gcloud container fleet memberships get-credentials`` (joining
    backslash-continued lines; explicit prohibition phrases sitting directly
    before ``gcloud`` outside code fences are allowed; pre-existing
    exceptions are pinned in monotonic ratchet
    ``LEGACY_CLUSTER_GET_CREDENTIALS_SKILLS``).
``cron-asset``
    Every cron prompt sends the worker to an SOP that exists.
``cron-deliver``
    Every cron job's ``deliver`` names somewhere a message can actually go.
``cron-risk``
    Every cron job declares a risk tier (``low`` or ``high``) the runtime
    approval gate can key its command policy off.
``cron-max-turns``
    Every model-run cron job declares a positive integer ``max_turns``, and
    no ``no_agent`` job carries one.

Scope is deliberately narrow, because a lint the team switches off protects
nothing:

* only the files the *agent* reads are checked -- personas, SOPs, skills, agent
  docs and cron prompts. Plugin and directory ``README``s are developer
  documentation about Hermes internals that do not ship in the profile, and
  their relative links are already covered by ``check_docs_links.py``;
* a token is treated as a path only if it has an asset extension *and* its
  first segment names a directory that actually exists under one of the roots
  that file resolves against. That is what keeps ``roles/container.admin``,
  ``kubernetes.io/ingress.global-static-ip-name`` and the illustrative
  ``manifests/vendor/x.yaml`` out of the report without an allowlist anyone has
  to maintain;
* ``/opt/data/**`` is runtime state that exists only in a live pod, and is
  skipped, except the platform profile home ``/opt/data/profiles/platform/``,
  which skills and SOPs name in full for a kanban worker and which is resolved
  against what that home is given (``PROFILE_HOME_ITEMS``). Any reference
  holding a shell variable or an obvious placeholder is skipped too;
* nothing resolves against the repository root. A checkout is not mounted into
  any agent, so ``agents/platform/skills/x/y.md`` -- which names a real file
  here, and survives every review a human gives it -- is a finding: that tree
  is COPYed to ``/opt/platform-template/skills``, so the profile home holds
  ``skills/``, never ``agents/``.

What this does *not* check is that a cron prompt's citation of its SOP's
line geography still matches the SOP. That is covered by
``test_cron_prompts_cite_the_real_sop_geography`` in
``agents/platform/skills/fleet-audit/scripts/test_audit_report.py``, which
re-derives the numbers from the SOP itself, and by
``scripts/generate_sop_geography.py --check`` under ``make docs-check``,
which is the script that rewrites them.

Findings print to stderr as ``path:line: [rule] message``, and under GitHub
Actions each one is also emitted as an ``::error`` annotation so it lands on the
offending line in the pull request's Files Changed view.

Usage::

    python3 scripts/check_prompt_assets.py
    python3 scripts/check_prompt_assets.py --annotate   # render CI's output
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import difflib
import json
import os
import re
import string
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

REPO = Path(__file__).resolve().parents[1]
# skill_documents.py lives in deploy/docker rather than here.
SKILL_DOCUMENTS_DIR = REPO / "deploy" / "docker"
sys.path.insert(0, str(SKILL_DOCUMENTS_DIR))

from skill_documents import SKILL_ROOT_GLOBS  # noqa: E402

# The skill trees the skill-manifest rule reads: every shipped tree, plus the
# repository's own skills, which do not ship but which coding agents choose by
# the same `name` and `description` frontmatter.
CONTRIBUTOR_SKILL_TREE = ".agents/skills"
MANIFEST_TREE_GLOBS = (*SKILL_ROOT_GLOBS, CONTRIBUTOR_SKILL_TREE)

# The profile source trees. `chat` is the Chat Agent (the `default` profile),
# `cluster` is the per-cluster template the Platform Agent scaffolds at runtime,
# and `tse` is the GKE Support Agent (Customer-Side Technical Solutions Engineer).
PROFILES = ("platform", "chat", "cluster", "tse")

# Extensions an asset reference can end in. Anything else -- `.admin`,
# `.global-static-ip-name`, `.conf` -- is a GCP role, an annotation key or an
# upstream file, not something this repository ships.
ASSET_SUFFIXES = frozenset({".md", ".py", ".sh", ".json", ".yaml", ".yml"})

# What `/opt/defaults` holds in the agent image, in the order that image layers
# it, from the COPY lines in the `agent-base` and `platform` stages of
# deploy/docker/Dockerfile. The credential-proxy stage has a /opt/defaults of
# its own holding only the credential runtime; it is a different image and has
# no profile homes, so its COPY lines are not part of this model.
#
# It reaches ONE profile home. docker-entrypoint.sh:253 does
# `cp -ru /opt/defaults/. "$TARGET_DIR/"`, and $TARGET_DIR is the *default*
# profile's home -- specialist profiles live at $TARGET_DIR/profiles/<name>,
# which that copy never touches. See PROFILE_HOME_ITEMS below for what does
# populate those.
#
# Each entry maps a path under /opt/defaults to the repository path that
# provides it. An empty prefix means the source directory is unpacked at the
# root. `test_opt_defaults_matches_the_dockerfile` re-derives this from the
# Dockerfile, so a new COPY that this table misses fails there rather than
# turning into false "missing asset" reports here.
OPT_DEFAULTS: tuple[tuple[str, str], ...] = (
    ("", "deploy/shared/defaults"),
    ("docs/glossary.md", "agents/platform/docs/glossary.md"),
    ("docs/gcp-console-links.md", "agents/platform/docs/gcp-console-links.md"),
    ("", "agents/chat/defaults"),
    ("SOUL.md", "agents/chat/SOUL.md"),
    ("AGENTS.md", "agents/chat/AGENTS.md"),
    ("scripts", "agents/chat/scripts"),
    ("scripts", "agents/platform/scripts"),
    ("scripts/shell_words.py", "bench/kube_agents_bench/shell_words.py"),
    ("scripts/profile_overlay.py", "deploy/shared/profile_overlay.py"),
    ("scripts/profile_plugins.py", "deploy/shared/profile_plugins.py"),
    ("scripts/otel_config.py", "deploy/shared/otel_config.py"),
    ("scripts/sandbox_mirror.py", "deploy/shared/sandbox_mirror.py"),
    ("scripts/sqlite_journal_migrate.py", "deploy/shared/sqlite_journal_migrate.py"),
    ("scripts/terminal_env_pin.py", "deploy/shared/terminal_env_pin.py"),
)

# What a specialist profile home actually contains, which is not the whole of
# its source tree and is not /opt/defaults either. Each is built from its
# template by an explicit item list: `profile_scaffold.py --items` in
# docker-entrypoint.sh for platform and tse, OVERLAY_ITEMS in
# cluster_agent_profile.py for a cluster. A path whose first segment is outside
# that list is absent at runtime however plainly it exists in the checkout.
#
# agents/platform/docs is the live case: the Dockerfile copies it to
# /opt/defaults/docs and nowhere else, so it reaches the default profile and no
# specialist. `scripts` is here because the entrypoint makes it the exception
# for platform and tse, symlinking $TARGET_DIR/scripts into profiles/platform
# and profiles/tse -- links they would not need if that layer reached those
# profiles on its own.
#
# `chat` is deliberately absent: it *is* the default profile, so its home is
# $TARGET_DIR and the /opt/defaults layer resolves there in full.
# `test_profile_home_items_match_the_entrypoint` re-derives all three lists.
PROFILE_HOME_ITEMS: dict[str, frozenset[str]] = {
    "platform": frozenset(
        {
            "config.yaml",
            "SOUL.md",
            "AGENTS.md",
            "CAPABILITIES.md",
            "cron",
            "skills",
            "governance",
            "hindsight",
            "scripts",
        }
    ),
    "cluster": frozenset(
        {"SOUL.md", "AGENTS.md", "CAPABILITIES.md", "config.yaml", "skills"}
    ),
    "tse": frozenset(
        {"SOUL.md", "AGENTS.md", "CAPABILITIES.md", "config.yaml", "skills", "scripts"}
    ),
}

# The platform profile's home in a running pod, and a file in the platform
# tree (relative to REPO, which the tests repoint) that selects that home's
# item list in `_resolves_in_home`.
PLATFORM_PROFILE_HOME = "/opt/data/profiles/platform/"
PLATFORM_HOME_ANCHOR = "agents/platform/SOUL.md"

# The profile templates the entrypoint scaffolds from. Unlike /opt/defaults
# these are plain directory copies, so the mapping is one line each.
OPT_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("/opt/platform-template/", "agents/platform"),
    ("/opt/cluster-template/", "agents/cluster"),
    ("/opt/chat-template/", "agents/chat"),
    ("/opt/tse-template/", "agents/tse"),
)

# Top-level repository directories. These make a token count as a *path* --
# they are not a place a path resolves. Nothing mounts the checkout into an
# agent, so a reference beginning with one of these is reported, including the
# `agents/<profile>/...` form that names a real file here and no file there.
REPO_ROOTS = frozenset(
    {
        "agents",
        "bench",
        "charts",
        "deploy",
        "docs",
        "examples",
        "hack",
        "k8s-operator",
        "scripts",
        "terraform",
    }
)

# A backticked token, which is how every reference in these documents is
# written. Paths in prose without backticks are not searched for: the false
# positive rate on bare prose is high enough to drown the real findings.
TOKEN = re.compile(r"`([^`\n]+)`")

# `the fleet-audit skill`, `` the `gke-compute-classes` skill ``. Two segments
# minimum, so ordinary prose ("this skill", "a skill") does not match.
SKILL_IN_PROSE = re.compile(r"`?\b([a-z][a-z0-9]*(?:-[a-z0-9]+)+)`?\s+skill\b")

# A path a cron prompt names. Any depth, not just `dir/file.ext`: the
# single-segment-then-file form left `agents/platform/governance/x_sop.md`
# unchecked, and that spelling is the one the asset-path rule reports as always
# wrong at runtime -- so the SOP was protected against it and the cron prompt
# that sends a worker to the SOP was not.
#
# Bounded by whitespace or a quote on each side, not by a quote pair around the
# whole span. Demanding the closing quote right after the extension skipped
# every reference with an argument after it or an interpreter before it -- a
# prompt that says `'skills/x/scripts/run.py <stream>'` or
# `'python3 skills/x/scripts/run.py'` -- so renaming the script behind such a
# reference left `make prompt-check` at exit 0. Pairing the quotes first and
# searching inside each pair had the opposite hole: `findall` pairs any quote
# with the next quote of any kind, so a contraction earlier in the prose
# (`Don't skip it. Read 'governance/x_sop.md'.`) consumed the path's own
# opening quote and the path was never seen. So the quotes are boundaries, not
# brackets, and a bare path in a prompt's prose is reported too; the extension
# list keeps this from the false-positive rate that rules bare prose out for
# the documents above.
#
# Clause punctuation on either side is a boundary too, so a path that ends a
# sentence (`Read governance/x_sop.md.`), sits before a comma, or is wrapped in
# parentheses is still a reference. The punctuation has to be followed by a
# boundary of its own: `x/y.md.bak` is one token, not `x/y.md` and a suffix.
#
# A leading `/` fails the first segment, so an absolute interpreter is not
# itself an asset -- `/opt/hermes/.venv/bin/python3` ships in the image, not
# the profile -- while the script after it is still found, because the space
# between them is a boundary.
CRON_PROMPT_PATH = re.compile(
    r"(?:\A|(?<=[\s'\"`(\[]))"
    r"([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.(?:md|json|py|sh))"
    r"(?=[.,;:!?)\]]*(?:\Z|[\s'\"`]))"
)

# Where a cron job may send its result. `deliver` is a comma-separated list of
# these, and the scheduler resolves each part at fire time.
#
# `all` is a routing token: it expands to every platform that has a home channel
# configured on *this* install, so a roster carrying it needs no edit when a
# channel is added. A bare platform name binds to that one platform's home
# channel and delivers nothing if it is unset. `origin` answers wherever the job
# was created from, and `local` is the explicit "keep it, send nothing".
#
# `chat` is this repository's own platform, not a synonym for Google Chat:
# `deploy/docker/plugins/chat/` relays the report to the Session KV server,
# which posts it as written. It is enabled
# only inside a cron child, because `profile_cron_tick.py` is the sole setter of
# its `CHAT_HOME_CHANNEL`, so probing for it anywhere else -- a `kubectl exec`,
# the gateway process -- finds it unset and reads like a dead value. It is not.
CRON_DELIVER_VALUES = frozenset(
    {"all", "chat", "origin", "local", "slack", "google_chat"}
)
# What the scheduler reads when a job names no `deliver` at all.
CRON_DELIVER_DEFAULT = "local"
# The two values the scheduler compares as spelled. `_resolve_single_delivery_target`
# tests `== "local"` and `== "origin"` before it lower-cases a platform name, and
# `_expand_routing_tokens` lower-cases only `all`, so `Origin` is a value it drops.
CRON_DELIVER_EXACT_CASE = frozenset({"local", "origin"})


# The same file kinds, spelled absolutely under the platform profile home. A
# cron run starts in a directory of its own (cron/runs/), so a prompt names
# its SOP and collector this way; the reference is kept whole and resolved
# against the platform profile (_cron_ref_resolves).
CRON_PROMPT_ABS_PATH = re.compile(
    "(" + re.escape(PLATFORM_PROFILE_HOME) + r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.(?:md|json|py|sh))"
    r"(?=[.,;:!?)\]]*(?:\Z|[\s'\"`]))"
)

FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
# Maximum normalized UTF-8 byte length of a skill's frontmatter `description`.
# Matches the 1,024-byte ceiling enforced by `a2a/lib/persona/load.go` and keeps
# the session-start skill catalog bounded across profiles with 50+ skills.
MAX_SKILL_DESCRIPTION_BYTES = 1024
FRONTMATTER_TOP_KEY = re.compile(r"^([A-Za-z0-9_-]+)[ \t]*:(?:[ \t]+(.*)|[ \t]*)$")
# YAML 1.2 block scalar header: `|` or `>`, optional indentation indicator
# (`1`-`9`) and chomping indicator (`-` or `+`) in either order, and optional
# trailing `# comment` preceded by whitespace.
YAML_BLOCK_SCALAR = re.compile(
    r"^[>|](?:(?P<indent_a>[1-9])[-+]?|[-+](?P<indent_b>[1-9])?)?(?:[ \t]+#.*)?$"
)
# Characters that cannot begin a plain scalar in YAML 1.2 (flow indicators,
# anchors/aliases, tags, block-scalar indicators, directives, reserved chars).
YAML_UNSAFE_PLAIN_LEADING = frozenset(
    {"{", "}", "[", "]", ",", "*", "&", "!", "|", ">", "%", "@", "`"}
)
# Block-structure indicators that cannot open a plain scalar when followed by
# whitespace or end-of-line (`- item`, `? key`, `: val`).
YAML_BLOCK_STRUCT_PREFIXES = frozenset({"-", "?", ":"})
YAML_INLINE_COMMENT = re.compile(r"[ \t]+#.*$")
# YAML 1.2 single-character double-quoted escapes (Production [42]–[61]).
YAML_DOUBLE_QUOTE_ESCAPES: dict[str, str] = {
    "0": "\0",
    "a": "\a",
    "b": "\b",
    "t": "\t",
    "\t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    '"': '"',
    "/": "/",
    "\\": "\\",
    "N": "\x85",
    "_": "\xa0",
    "L": "\u2028",
    "P": "\u2029",
}
# YAML 1.2 hexadecimal escape widths (`\xHH`, `\uHHHH`, `\UHHHHHHHH`) and valid
# Unicode scalar bounds (excluding UTF-16 surrogates, which are invalid in YAML
# 1.2 and UTF-8).
YAML_HEX_ESCAPE_WIDTHS: Mapping[str, int] = MappingProxyType({"x": 2, "u": 4, "U": 8})
UNICODE_MAX_CODEPOINT = 0x10FFFF
UNICODE_SURROGATE_MIN = 0xD800
UNICODE_SURROGATE_MAX = 0xDFFF
YAML_NULL_LITERALS = frozenset({"null", "Null", "NULL", "~"})
YAML_BOOL_LITERALS = frozenset({"true", "True", "TRUE", "false", "False", "FALSE"})
YAML_NUMBER_LITERAL = re.compile(
    r"^[+-]?(?:"
    r"0[xX][0-9a-fA-F]+"
    r"|0[oO][0-7]+"
    r"|[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
    r"|\.[0-9]+(?:[eE][+-]?[0-9]+)?"
    r"|\.(?:inf|Inf|INF|nan|NaN|NAN)"
    r")$"
)
# Top-level frontmatter keys whose values must be plain/quoted/block strings
# rather than YAML flow collections (e.g., `tags: [a, b]` or `metadata: {k: v}`).
SCALAR_FRONTMATTER_KEYS = frozenset({"name", "description"})

# Pre-existing skills on `main` whose frontmatter `description` exceeds
# `MAX_SKILL_DESCRIPTION_BYTES` (1,024 UTF-8 bytes), mapped to their exact
# current UTF-8 byte ceilings. Pinned here so offline CI blocks any new or
# expanded oversized description immediately without altering runtime prompts in
# this PR; follow-up PRs burn this map down to empty under seeded-fleet eval
# validation. Two-sided monotonic ratchet: expanding a pinned description above
# its ceiling fails CI, shrinking it below its ceiling requires lowering the
# ceiling, and shortening it to <= 1,024 bytes (or removing the file) fails CI
# until the stale entry is removed. All YAML syntax rules, matching `name`, and
# non-empty `description` checks remain enforced on every pinned file.
LEGACY_LONG_DESCRIPTION_SKILLS: Mapping[str, int] = MappingProxyType(
    {
        "agents/platform/skills/fleet-upgrade-verification/SKILL.md": 1192,
        "agents/platform/skills/gke-upgrades/SKILL.md": 1218,
    }
)

# Cluster Agent skills run with a kubeconfig pinned to their single cluster;
# instructing the agent to fetch credentials contradicts that contract.
CLUSTER_PROFILE = "cluster"
# Pre-existing Cluster Agent skills on `main` that still carry runnable
# `gcloud container ... get-credentials` commands, mapped to their exact current
# violation counts. Pinned here so offline CI blocks any new or reintroduced
# command across `agents/cluster/skills/` (including additions to pinned files)
# while follow-up PRs remove the legacy commands under seeded-fleet eval
# validation. Two-sided monotonic ratchet: adding a violation above the ceiling
# fails CI, reducing violations below the ceiling requires lowering the ceiling,
# and fixing all violations (or removing the file) fails CI until the stale
# entry is removed.
LEGACY_CLUSTER_GET_CREDENTIALS_SKILLS: Mapping[str, int] = MappingProxyType(
    {
        "agents/cluster/skills/gke-load-bearing-change/SKILL.md": 1,
        "agents/cluster/skills/gke-rightsizing-checks/SKILL.md": 1,
        "agents/cluster/skills/gke-stall-detection/SKILL.md": 1,
    }
)
# Match a single `gcloud ... container (clusters|fleet memberships) get-credentials`
# invocation without crossing another `gcloud` token, inline code backticks, or
# shell command separators (`;`, `|`, `&`).
CLUSTER_GET_CREDENTIALS = re.compile(
    r"\bgcloud\b(?:(?!\bgcloud\b)[^;\n`|&])*?\bcontainer\s+(?:clusters|fleet\s+memberships)\s+get-credentials\b"
)
CLUSTER_GET_CREDENTIALS_PROHIBITION = re.compile(
    r"\b(?:do\s+not|don't|never|must\s+not|should\s+not|shouldn't|avoid)\s+"
    r"(?:run|running|call|calling|use|using|invoke|invoking|execute|executing)"
    r"\s+`*$",
    re.IGNORECASE,
)
# Trailing unescaped shell line-continuation backslash with optional trailing
# horizontal whitespace. Matches an odd run of backslashes at end of line so an
# escaped literal `\\` does not falsely join the following line.
SHELL_LINE_CONTINUATION = re.compile(r"(?<!\\)(?:\\\\)*(\\[ \t]*)$")
MARKDOWN_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})")


def cron_prompt_refs(prompt: str) -> set[str]:
    """Every asset path a cron prompt names: profile-relative, or absolute under the platform home."""
    return set(CRON_PROMPT_PATH.findall(prompt)) | set(CRON_PROMPT_ABS_PATH.findall(prompt))


def _cron_ref_resolves(ref: str, roster: Path) -> bool:
    """A profile-relative ref against the roster's profile; an absolute one against the platform's."""
    if ref.startswith(PLATFORM_PROFILE_HOME):
        return _resolves_in_home(ref[len(PLATFORM_PROFILE_HOME):], REPO / PLATFORM_HOME_ANCHOR)
    return _resolves_in_home(ref, roster)


def _parse_quoted_scalar(key: str, text: str) -> tuple[str | None, str | None]:
    """Parse a YAML single- or double-quoted scalar with optional trailing comments.

    Returns ``(parsed_value, error_message)``. Rejects unterminated quotes,
    unknown YAML 1.2 escape sequences, and unexpected trailing tokens (such as
    composite ``"a" "b"`` strings) while accepting valid double-quoted escapes,
    doubled ``''`` escapes in single-quoted strings, and trailing ``# comment``
    text.
    """
    quote = text[0]
    chars: list[str] = []
    idx = 1
    closing_idx: int | None = None
    if quote == '"':
        while idx < len(text):
            ch = text[idx]
            if ch == "\\":
                if idx + 1 >= len(text):
                    return (
                        None,
                        f"frontmatter {key!r} has an unterminated double-quoted string",
                    )
                nxt = text[idx + 1]
                if nxt == "\n":
                    # YAML 1.2 escaped line break (`\` + newline + leading
                    # indentation on the continuation line is folded away).
                    idx += 2
                    while idx < len(text) and text[idx] in (" ", "\t"):
                        idx += 1
                elif nxt in YAML_DOUBLE_QUOTE_ESCAPES:
                    chars.append(YAML_DOUBLE_QUOTE_ESCAPES[nxt])
                    idx += 2
                elif nxt in YAML_HEX_ESCAPE_WIDTHS:
                    hex_len = YAML_HEX_ESCAPE_WIDTHS[nxt]
                    hex_digits = text[idx + 2 : idx + 2 + hex_len]
                    if len(hex_digits) != hex_len or not all(
                        c in string.hexdigits for c in hex_digits
                    ):
                        return (
                            None,
                            f"frontmatter {key!r} contains invalid '\\{nxt}' escape sequence",
                        )
                    codepoint = int(hex_digits, 16)
                    if (
                        codepoint > UNICODE_MAX_CODEPOINT
                        or UNICODE_SURROGATE_MIN <= codepoint <= UNICODE_SURROGATE_MAX
                    ):
                        return (
                            None,
                            f"frontmatter {key!r} contains invalid '\\{nxt}' Unicode scalar escape",
                        )
                    chars.append(chr(codepoint))
                    idx += 2 + hex_len
                else:
                    return (
                        None,
                        f"frontmatter {key!r} contains unknown escape sequence '\\{nxt}'",
                    )
            elif ch == '"':
                closing_idx = idx
                break
            elif ch == "\n":
                chars.append(" ")
                idx += 1
            else:
                chars.append(ch)
                idx += 1
    else:
        while idx < len(text):
            ch = text[idx]
            if ch == "'":
                if idx + 1 < len(text) and text[idx + 1] == "'":
                    chars.append("'")
                    idx += 2
                else:
                    closing_idx = idx
                    break
            elif ch == "\n":
                chars.append(" ")
                idx += 1
            else:
                chars.append(ch)
                idx += 1

    if closing_idx is None:
        kind = "double" if quote == '"' else "single"
        return None, f"frontmatter {key!r} has an unterminated {kind}-quoted string"

    rest = text[closing_idx + 1 :]
    if rest:
        rest_lines = rest.split("\n")
        same_line = rest_lines[0]
        if same_line.strip():
            if not (same_line[0] in (" ", "\t") and same_line.lstrip(" \t").startswith("#")):
                return (
                    None,
                    f"frontmatter {key!r} has unexpected trailing text after closing {quote!r}",
                )
        for trailing_line in rest_lines[1:]:
            stripped = trailing_line.strip()
            if stripped and not stripped.startswith("#"):
                return (
                    None,
                    f"frontmatter {key!r} has unexpected trailing text after closing {quote!r}",
                )

    return "".join(chars), None


def _check_plain_scalar(key: str, raw_lines: list[str]) -> tuple[str | None, str | None]:
    """Validate a plain YAML scalar across one or more lines.

    Returns ``(normalized_value, error_message)``.
    """
    content_lines: list[str] = []
    saw_comment = False
    for raw_line in raw_lines:
        if raw_line.startswith("#"):
            if content_lines:
                saw_comment = True
            continue
        if saw_comment:
            return (
                None,
                f"frontmatter {key!r} has continuation text after a '#' comment "
                "(use a folded '>-' block or quote the value)",
            )
        comment_match = YAML_INLINE_COMMENT.search(raw_line)
        if comment_match:
            cleaned = raw_line[: comment_match.start()].rstrip(" \t")
            saw_comment = True
        else:
            cleaned = raw_line.rstrip(" \t")
        if cleaned:
            content_lines.append(cleaned)

    if not content_lines:
        return None, None

    first = content_lines[0]
    if first[0] in YAML_UNSAFE_PLAIN_LEADING:
        return (
            None,
            f"frontmatter {key!r} opens with unquoted {first[0]!r} "
            "(quote the value or use a folded '>-' block)",
        )
    if first[0] in YAML_BLOCK_STRUCT_PREFIXES and (
        len(first) == 1 or first[1] in (" ", "\t")
    ):
        if first[0] == "-":
            return (
                None,
                f"frontmatter {key!r} must be a string, not a YAML list "
                "(unquoted '- ')",
            )
        return (
            None,
            f"frontmatter {key!r} opens with unquoted {first[0]!r} "
            "(quote the value or use a folded '>-' block)",
        )

    for line in content_lines:
        if ": " in line:
            return (
                None,
                f"frontmatter {key!r} contains an unquoted ': ' "
                "(use a folded '>-' block or quote the value)",
            )
        if ":\t" in line:
            return (
                None,
                f"frontmatter {key!r} contains an unquoted ':\\t' "
                "(use a folded '>-' block or quote the value)",
            )
        if line.endswith(":"):
            return (
                None,
                f"frontmatter {key!r} ends with an unquoted ':' "
                "(use a folded '>-' block or quote the value)",
            )

    normalized = " ".join(content_lines)
    if normalized in YAML_NULL_LITERALS:
        return (
            None,
            f"frontmatter {key!r} must be a string, not YAML null (quote the value)",
        )
    if normalized in YAML_BOOL_LITERALS:
        return (
            None,
            f"frontmatter {key!r} must be a string, not a YAML boolean (quote the value)",
        )
    if YAML_NUMBER_LITERAL.match(normalized):
        return (
            None,
            f"frontmatter {key!r} must be a string, not a YAML number (quote the value)",
        )

    return normalized, None


def _validate_frontmatter(
    frontmatter: str,
) -> tuple[list[str], str | None, bool, str | None, bool]:
    """Validate YAML frontmatter with stdlib only.

    Returns ``(errors, name, name_invalid, description, description_invalid)``.
    Strict YAML parsers (PyYAML, Go yaml.v3) reject duplicate top-level keys,
    tab indentation, non-mapping top-level lines, malformed quoted scalars,
    unknown escapes, unquoted ``: ``/``:\t``/trailing ``:`` inside plain
    scalars, non-string YAML literals (null/bool/number) on string keys,
    unquoted scalars opening with YAML indicator characters or block-list
    markers, and explicit block-scalar indentation mismatches. Scalar checks
    are scoped to string keys (``SCALAR_FRONTMATTER_KEYS``) so valid YAML flow
    collections such as ``tags: [gke]`` or ``metadata: {category: Containers}``
    remain valid.
    """
    errors: list[str] = []
    seen_keys: set[str] = set()
    name_val: str | None = None
    name_invalid = False
    description: str | None = None
    description_invalid = False
    lines = frontmatter.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if not line.strip():
            idx += 1
            continue
        if line[0] == "\t":
            errors.append("frontmatter uses tab indentation (YAML requires spaces)")
            idx += 1
            continue
        if line.lstrip(" ").startswith("#"):
            idx += 1
            continue
        if line[0] == " ":
            errors.append(
                f"frontmatter has unexpected indented top-level line {line.strip()!r}"
            )
            idx += 1
            continue
        match = FRONTMATTER_TOP_KEY.match(line)
        if match is None:
            errors.append(f"frontmatter has invalid YAML line {line.strip()!r}")
            idx += 1
            continue
        key = match.group(1)
        raw_val = (match.group(2) or "").strip()
        if key in seen_keys:
            errors.append(f"frontmatter has duplicate key {key!r}")
        seen_keys.add(key)

        # Collect any indented continuation lines belonging to this key (plus
        # zero-indented block sequence items when the key has an empty or
        # comment-only inline value, which YAML allows under a mapping key).
        cont_raw: list[str] = []
        cont_lines: list[str] = []
        idx += 1
        while idx < len(lines) and (
            not lines[idx].strip()
            or lines[idx][0] in (" ", "\t")
            or (
                (raw_val == "" or raw_val.startswith("#"))
                and lines[idx].startswith("-")
                and (len(lines[idx]) == 1 or lines[idx][1] in (" ", "\t"))
            )
        ):
            raw_cont = lines[idx]
            stripped = raw_cont.strip()
            if stripped:
                cont_raw.append(raw_cont)
                cont_lines.append(stripped)
            idx += 1

        block_match = (
            YAML_BLOCK_SCALAR.match(raw_val)
            if key in SCALAR_FRONTMATTER_KEYS
            else None
        )
        if block_match is not None:
            # Literal/folded block scalar: `: ` and leading indicators are legal
            # literal text, and the header itself is not part of the value.
            if not cont_raw:
                continue
            indent_str = block_match.group("indent_a") or block_match.group("indent_b")
            if indent_str is not None:
                min_indent = int(indent_str)
            else:
                min_indent = len(cont_raw[0]) - len(cont_raw[0].lstrip(" "))
                if min_indent == 0:
                    errors.append(
                        f"frontmatter {key!r} uses tab indentation (YAML requires spaces)"
                    )
                    if key == "name":
                        name_invalid = True
                    elif key == "description":
                        description_invalid = True
                    continue
            block_lines: list[str] = []
            ended_by_comment = False
            block_failed = False
            for raw_cont in cont_raw:
                leading_spaces = len(raw_cont) - len(raw_cont.lstrip(" "))
                if leading_spaces < min_indent:
                    if raw_cont[leading_spaces] == "\t":
                        errors.append(
                            f"frontmatter {key!r} uses tab indentation (YAML requires spaces)"
                        )
                        block_failed = True
                        break
                    if raw_cont.lstrip(" ").startswith("#"):
                        ended_by_comment = True
                        continue
                    errors.append(
                        f"frontmatter {key!r} block scalar line has fewer than "
                        f"{min_indent} leading spaces"
                    )
                    block_failed = True
                    break
                if ended_by_comment:
                    if raw_cont.lstrip(" \t").startswith("#"):
                        continue
                    errors.append(
                        f"frontmatter {key!r} block scalar has content after a "
                        "less-indented '#' comment"
                    )
                    block_failed = True
                    break
                block_lines.append(raw_cont.strip())
            if block_failed:
                if key == "name":
                    name_invalid = True
                elif key == "description":
                    description_invalid = True
            elif block_lines:
                if key == "name":
                    name_val = " ".join(block_lines)
                elif key == "description":
                    description = " ".join(block_lines)
            continue

        saw_tab_indent = any(
            "\t" in raw_cont[: len(raw_cont) - len(raw_cont.lstrip(" \t"))]
            and not raw_cont.lstrip(" \t").startswith("#")
            for raw_cont in cont_raw
        )
        if saw_tab_indent:
            errors.append(
                f"frontmatter {key!r} uses tab indentation (YAML requires spaces)"
            )
            if key == "name":
                name_invalid = True
            elif key == "description":
                description_invalid = True
            continue

        if key not in SCALAR_FRONTMATTER_KEYS:
            continue

        raw_lines = [raw_val, *cont_lines] if raw_val != "" else cont_lines
        while raw_lines and raw_lines[0].startswith("#"):
            raw_lines = raw_lines[1:]
        if not raw_lines:
            continue

        if raw_lines[0][0] in ('"', "'"):
            parsed, err = _parse_quoted_scalar(key, "\n".join(raw_lines))
        else:
            parsed, err = _check_plain_scalar(key, raw_lines)

        if err is not None:
            errors.append(err)
            if key == "name":
                name_invalid = True
            elif key == "description":
                description_invalid = True
            continue

        if key == "name":
            if parsed is not None and not parsed.strip():
                errors.append("frontmatter 'name' is empty")
                name_invalid = True
            else:
                name_val = parsed
        elif key == "description":
            if parsed is not None and not parsed.strip():
                errors.append("frontmatter 'description' is empty")
                description_invalid = True
            else:
                description = parsed

    return errors, name_val, name_invalid, description, description_invalid

# The valid risk tiers a cron job can declare (SKILL-002).
ALLOWED_CRON_RISK = frozenset({"low", "high"})
# The smallest iteration budget a model-run cron job may declare. Hermes'
# `resolve_turn_limit` reads 0, a negative number, a bool and a non-numeric
# string as unlimited; the image's scheduler patch ignores such a roster value
# and runs the job at the profile's budget instead, so a roster that carried
# one would say one thing and run another. A numeric string would parse, and
# is refused here only to keep the roster one type.
CRON_MAX_TURNS_MIN = 1


@dataclass(frozen=True)
class Finding:
    rule: str
    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.where}: [{self.rule}] {self.message}"

    def annotation(self) -> str:
        """This finding as a GitHub Actions workflow command.

        Printing these puts each finding on the line that holds it in the pull
        request's Files Changed view. Without them a broken reference is a red
        check and a collapsed log, which for a layer nobody reads at review
        time is most of the way to no check at all.

        `where` is `path:line` for the rules that can name a line and a bare
        path for the rest; `line=` is simply omitted for the latter, which
        anchors the annotation to the file.
        """
        path, _, line = self.where.partition(":")
        position = f",line={line}" if line.isdigit() else ""
        # A literal \n, %0A here, would start a second annotation, and a bare :
        # or , inside the message would be read as another property.
        escaped = (
            self.message.replace("%", "%25")
            .replace("\r", "%0D")
            .replace("\n", "%0A")
        )
        return f"::error file={path}{position},title=prompt {self.rule}::{escaped}"


def _is_placeholder(ref: str) -> bool:
    """True for references that name no fixed file and cannot be resolved.

    Runtime state under `/opt/data` is created by a running pod and is correctly
    absent from a checkout. The rest are references written as templates --
    `$HERMES_HOME/...`, `memory/YYYY-MM-DD.md`, `<cluster>/kustomization.yaml`.
    """
    if any(ch in ref for ch in "$<>{}*?"):
        return True
    if "..." in ref or "YYYY" in ref:
        return True
    if ref.startswith(PLATFORM_PROFILE_HOME):
        # The items the image gives that home are checked, and so is a path the
        # checkout has under agents/platform but does not ship (docs/); anything
        # else under it (SETTINGS.md, memories/) is runtime state, as the rest of
        # /opt/data is.
        rest = ref[len(PLATFORM_PROFILE_HOME) :]
        head = rest.split("/", 1)[0]
        if head in PROFILE_HOME_ITEMS["platform"]:
            return False
        return not (REPO / PLATFORM_HOME_ANCHOR).parent.joinpath(head).exists()
    if ref.startswith("/opt/data/"):
        return True
    # Absolute paths that are neither image layout nor repository content:
    # /var/run/docker.sock, /run/containerd/containerd.sock, /etc/...
    return ref.startswith("/") and not ref.startswith("/opt/")


def _resolve_opt(rel: str) -> Path | None:
    """Resolve a path under /opt/defaults back to the file that provides it."""
    for prefix, source in OPT_DEFAULTS:
        if not prefix:
            candidate = REPO / source / rel
        elif rel == prefix:
            candidate = REPO / source
        elif rel.startswith(prefix + "/"):
            candidate = REPO / source / rel[len(prefix) + 1 :]
        else:
            continue
        if candidate.exists():
            return candidate
    return None


def _profile_of(path: Path) -> str | None:
    parts = path.relative_to(REPO).parts
    if len(parts) >= 2 and parts[0] == "agents" and parts[1] in PROFILES:
        return parts[1]
    return None


def _skill_dir_of(path: Path) -> Path | None:
    """The skill bundle a file belongs to, if any: agents/<p>/skills/<name>/."""
    parts = path.relative_to(REPO).parts
    if len(parts) >= 4 and parts[0] == "agents" and parts[2] == "skills":
        return REPO / Path(*parts[:4])
    return None


def _roots_for(path: Path) -> list[Path]:
    """Where a reference in `path` is resolved from, in precedence order.

    A skill's own bundle first -- `references/` and `assets/` mean the skill's
    own, and two skills can hold a `references/` of the same name. Then the
    profile home, which is what `governance/...` and `docs/...` are relative to
    once the profile is unpacked on the PVC.
    """
    roots: list[Path] = []
    skill = _skill_dir_of(path)
    if skill is not None:
        roots.append(skill)
    profile = _profile_of(path)
    if profile is not None:
        roots.append(REPO / "agents" / profile)
    return roots


@lru_cache(maxsize=None)
def _known_first_segments(repo: Path, roots: tuple[Path, ...]) -> frozenset[str]:
    """Directory names that exist directly under any of `roots`.

    This is what separates a path from a string that merely contains a slash,
    and it is derived rather than listed so that a new asset directory is
    covered the day it is added. `manifests/vendor/x.yaml` in a sentence about
    a user's GitOps repository is not a reference to anything here, and no
    profile has a `manifests/`, so it is not treated as one.

    `repo` is passed rather than read off the module so that it is part of the
    cache key: the tests point REPO at a synthetic tree, and a cache keyed only
    on the roots would serve them this repository's answer.
    """
    segments: set[str] = set()
    for root in roots:
        if root.is_dir():
            segments |= {child.name for child in root.iterdir() if child.is_dir()}
    for prefix, source in OPT_DEFAULTS:
        if prefix:
            segments.add(prefix.split("/")[0])
        elif (repo / source).is_dir():
            segments |= {
                child.name for child in (repo / source).iterdir() if child.is_dir()
            }
    return frozenset(segments)


def _path_hint(ref: str, path: Path, roots: list[Path]) -> str:
    """Name the in-profile spelling when the reference is a checkout path.

    `agents/platform/skills/x/references/y.md` is the most useful thing this
    can say, because it is a file that plainly exists -- the author checked --
    and the reason it fails is a prefix the profile does not have. Saying only
    "does not resolve" invites the reader to conclude the checker is wrong.

    The rewrite is offered only for the citing file's *own* profile. Stripping
    `agents/chat/` off a path in a platform document and suggesting the
    remainder would name the platform file of that name, which is a different
    document -- a hint that turns a broken reference into a wrong one.
    """
    profile = _profile_of(path)
    if (
        profile in PROFILE_HOME_ITEMS
        and not ref.startswith(("/", "./", "../"))
        and _resolve_opt(ref) is not None
    ):
        return (
            f"; /opt/defaults/{ref} is copied to the default profile's home "
            f"and to no other, so the {profile} profile has no {ref.split('/')[0]!r} "
            f"-- write '/opt/defaults/{ref}'"
        )
    if not (REPO / ref).exists():
        return ""
    parts = ref.split("/")
    if len(parts) > 2 and parts[0] == "agents" and parts[1] in PROFILES:
        if parts[1] != _profile_of(path):
            return (
                f"; it belongs to the {parts[1]} profile, which is a separate "
                "home this agent cannot read"
            )
        inside = "/".join(parts[2:])
        if any((root / inside).exists() for root in roots):
            return (
                f"; that is its path in the checkout, not in the profile -- "
                f"write {inside!r}"
            )
    return (
        "; it exists in the checkout, but nothing copies it into this profile "
        "(see the COPY list in deploy/docker/Dockerfile)"
    )


def _looks_like_reference(ref: str, roots: list[Path]) -> bool:
    if "/" not in ref or ref.endswith("/"):
        return False
    if Path(ref).suffix not in ASSET_SUFFIXES:
        return False
    if ref.startswith(("./", "../", "/opt/")):
        return True
    head = ref.split("/", 1)[0]
    return head in REPO_ROOTS or head in _known_first_segments(REPO, tuple(roots))


def _resolves(ref: str, path: Path, roots: list[Path]) -> bool:
    if ref.startswith(PLATFORM_PROFILE_HOME):
        # Named in full for a kanban worker, which starts in its card's
        # workspace; judged against what the platform home is given.
        return _resolves_in_home(ref[len(PLATFORM_PROFILE_HOME) :], REPO / PLATFORM_HOME_ANCHOR)
    if ref.startswith("/opt/defaults/"):
        return _resolve_opt(ref[len("/opt/defaults/") :]) is not None
    for prefix, source in OPT_TEMPLATES:
        if ref.startswith(prefix):
            return (REPO / source / ref[len(prefix) :]).exists()
    if ref.startswith("/opt/"):
        # /opt/hermes and friends belong to the upstream framework image.
        return True
    if ref.startswith("../"):
        return (path.parent / ref).exists()
    if ref.startswith("./"):
        # `./` in these documents means "from where you are working", which is
        # the profile home for a persona or an SOP and the bundle for a skill --
        # not the directory the sentence happens to be written in. A skill's
        # reference page says `./assets/x.sh` for an asset one level up from
        # itself: right, and wrong if `./` is read literally.
        bare = ref[2:]
        if (path.parent / bare).exists():
            return True
        return _resolves_in_home(bare, path)
    return _resolves_in_home(ref, path)


def _resolves_in_home(ref: str, path: Path) -> bool:
    """A profile-relative path, against the home that profile is actually given.

    Two things are deliberately not roots here.

    The repository root: a checkout is not mounted into any agent, so
    `agents/platform/skills/x/y.md` names a real file here and no file there --
    that tree is COPYed to /opt/platform-template/skills, so the home holds
    `skills/`, never `agents/`. REPO_ROOTS still makes such a token count as a
    path, so it is reported rather than falling out of scope.

    And the whole of the profile's source tree, for a specialist. The home is
    built from a fixed item list (PROFILE_HOME_ITEMS); `docs/` is in neither
    list and in neither template, so a platform document citing
    `docs/glossary.md` is citing the copy at /opt/defaults/docs, which reaches
    the default profile alone. The absolute path is the spelling that works.
    """
    skill = _skill_dir_of(path)
    if skill is not None and (skill / ref).exists():
        return True
    profile = _profile_of(path)
    if profile is None:
        return False
    items = PROFILE_HOME_ITEMS.get(profile)
    if items is not None:
        if ref.split("/", 1)[0] not in items:
            return False
        if (REPO / "agents" / profile / ref).exists():
            return True
        # `scripts` is the symlinked exception, and its contents come from the
        # shared layer rather than this profile's own tree.
        return ref.startswith("scripts/") and _resolve_opt(ref) is not None
    # The default profile's home IS $TARGET_DIR, so the /opt/defaults layer the
    # entrypoint lays down there is a legitimate source for it.
    if (REPO / "agents" / profile / ref).exists():
        return True
    return _resolve_opt(ref) is not None


def instruction_files() -> list[Path]:
    """The Markdown the agent itself is given. Not developer documentation.

    Plugin and directory READMEs are excluded on purpose: they describe Hermes
    internals and this repository's own tooling, they are not copied into a
    profile, and no agent reads them at runtime. The design docs that sit in
    `agents/<profile>/docs/` alongside the baked runtime references are
    excluded for the same reason -- see the comment on the `docs` entries
    below for why the directory cannot simply be globbed.
    """
    found: list[Path] = []
    for profile in PROFILES:
        home = REPO / "agents" / profile
        if not home.is_dir():
            continue
        for name in ("SOUL.md", "AGENTS.md", "CAPABILITIES.md"):
            if (home / name).is_file():
                found.append(home / name)
        found.extend(sorted((home / "governance").glob("*.md")))
        # `docs` is not a profile-home item and the layer does not take the
        # directory: the Dockerfile bakes named files out of it into
        # /opt/defaults/docs and leaves the rest. Those others are design docs
        # whose only reader is a human in a checkout, where their
        # `agents/<profile>/...` citations resolve exactly as written. Globbing
        # the directory swept them in and demanded the in-profile spelling for
        # a profile they never reach, which rewrites a working citation into
        # one that resolves nowhere. OPT_DEFAULTS lists the baked ones and
        # `test_opt_defaults_matches_the_dockerfile` holds it to the COPYs, so
        # a third one starts being checked on its own.
        found.extend(
            REPO / src
            for _, src in OPT_DEFAULTS
            if src.startswith(f"agents/{profile}/docs/") and (REPO / src).is_file()
        )
        found.extend(
            md
            for md in sorted((home / "skills").rglob("*.md"))
            if md.name != "README.md"
        )
    return found


def cron_rosters() -> list[tuple[Path, list[dict]]]:
    """Every cron roster in the tree, found rather than listed.

    This was two hardcoded paths behind an `is_file()` guard, which is the
    silent-scope failure the bundle discovery already had: move a roster and
    both cron rules become no-ops while the run still prints OK. Globbing means
    a roster that moves within agents/ is still checked, and the count in the
    success line means one that moves out of it is visible in the log.

    Shape errors are raised here with the file named. `["jobs"]` on a roster
    that has no such key, and `["id"]` on a job that has no such key, both
    raised a bare `KeyError: 'jobs'` from inside a glob -- a traceback that
    tells a contributor which line of this script died and not which of their
    files is wrong. Globbing makes that worse, not better: the point of finding
    rosters rather than listing them is that a file this script has never seen
    can turn up, and the first thing it does with one is index into it.
    """
    rosters = []
    for path in sorted(REPO.glob("agents/*/cron/jobs.json")) + sorted(
        REPO.glob("agents/*/defaults/cron/jobs.json")
    ):
        rel = path.relative_to(REPO)
        document = json.loads(path.read_text(encoding="utf-8"))
        jobs = document.get("jobs") if isinstance(document, dict) else None
        if not isinstance(jobs, list):
            raise SystemExit(
                f"{rel}: cron roster has no top-level 'jobs' list -- "
                "the run stops here rather than grade a roster it cannot read"
            )
        for index, job in enumerate(jobs):
            if not isinstance(job, dict) or not str(job.get("id") or "").strip():
                raise SystemExit(
                    f"{rel}: job at index {index} has no 'id' -- the scheduler "
                    "keys every job by it, and so does every message below"
                )
        rosters.append((path, jobs))
    return rosters


def skill_directories() -> dict[str, dict[str, Path]]:
    """Every skill bundle, grouped by the profile that owns it.

    Keyed by profile and *then* by name, not by name alone. Six names exist in
    both agents/platform/skills and agents/cluster/skills -- gke-storage,
    gke-reliability and four more -- and a flat dict silently kept whichever
    profile was iterated last, dropping six bundles out of every rule that walks
    it. That is the same silent-skip failure this checker exists to catch.

    Grouping is also the correct model, not merely a fix for the collision. The
    Dockerfile gives each profile its own skills directory -- agents/platform to
    /opt/platform-template, agents/cluster to /opt/cluster-template -- and no
    skill travels through the /opt/defaults layer (`make validate` fails a skill
    placed under agents/*/defaults/skills). So a Cluster Agent document naming a
    platform-only skill is naming something that profile will never receive, and
    a flat namespace cannot see it.
    """
    skills: dict[str, dict[str, Path]] = {}
    for profile in PROFILES:
        home = REPO / "agents" / profile / "skills"
        if not home.is_dir():
            continue
        skills[profile] = {
            child.name: child for child in sorted(home.iterdir()) if child.is_dir()
        }
    return skills


def manifest_skill_directories() -> dict[str, dict[str, Path]]:
    """Every skill bundle the skill-manifest rule reads, grouped by its tree.

    Wider than skill_directories(), which holds only the profile trees the
    skill-ref rule resolves names in. Each tree is read one level deep, as
    `a2a/lib/persona/load.go` reads a persona's skills, so a directory without
    a SKILL.md is reported rather than skipped; that is why it does not use
    skill_documents.skill_dirs(), which finds a skill at any depth.
    """
    skills: dict[str, dict[str, Path]] = {}
    for pattern in MANIFEST_TREE_GLOBS:
        for home in sorted(REPO.glob(pattern)):
            if not home.is_dir():
                continue
            skills[home.relative_to(REPO).as_posix()] = {
                child.name: child for child in sorted(home.iterdir()) if child.is_dir()
            }
    return skills


def check_asset_paths(files: list[Path]) -> list[Finding]:
    findings = []
    for path in files:
        roots = _roots_for(path)
        rel = path.relative_to(REPO)
        for number, line in enumerate(
            path.read_text(encoding="utf-8", errors="replace").splitlines(), 1
        ):
            for match in TOKEN.finditer(line):
                ref = match.group(1).strip()
                if _is_placeholder(ref) or not _looks_like_reference(ref, roots):
                    continue
                if not _resolves(ref, path, roots):
                    findings.append(
                        Finding(
                            "asset-path",
                            f"{rel}:{number}",
                            f"{ref!r} does not resolve to a file the agent will "
                            f"have{_path_hint(ref, path, roots)}",
                        )
                    )
    return findings


def check_skill_refs(
    files: list[Path], skills: dict[str, dict[str, Path]]
) -> list[Finding]:
    """A skill named in a document has to exist in *that document's* profile.

    Not in some merged namespace: a bundle under agents/platform/skills is never
    delivered to a Cluster Agent, so a cluster document citing one is citing
    something that profile will not have -- indistinguishable at runtime from
    citing a skill that does not exist anywhere.
    """
    findings = []
    for path in files:
        rel = path.relative_to(REPO)
        profile = _profile_of(path)
        owned = skills.get(profile or "", {})
        for number, line in enumerate(
            path.read_text(encoding="utf-8", errors="replace").splitlines(), 1
        ):
            for match in SKILL_IN_PROSE.finditer(line):
                name = match.group(1)
                if name in owned:
                    continue
                findings.append(
                    Finding(
                        "skill-ref",
                        f"{rel}:{number}",
                        f"names the {name!r} skill, which the {profile} profile "
                        f"does not have{_hint(name, owned, skills)}",
                    )
                )
    for path, jobs in cron_rosters():
        rel = path.relative_to(REPO)
        profile = _profile_of(path)
        owned = skills.get(profile or "", {})
        for job in jobs:
            for name in job.get("skills", []):
                if name not in owned:
                    findings.append(
                        Finding(
                            "skill-ref",
                            f"{rel}",
                            f"job {job['id']!r} declares skill {name!r}, which the "
                            f"{profile} profile does not have"
                            f"{_hint(name, owned, skills)}",
                        )
                    )
    return findings


def check_skill_manifests(
    skills: dict[str, dict[str, Path]],
    legacy_long_descriptions: Mapping[str, int] | None = None,
) -> list[Finding]:
    """Every bundle in every tree, including same-named siblings.

    The pairs matter: agents/platform/skills/gke-storage and
    agents/cluster/skills/gke-storage are different bundles that drift
    independently -- as of writing one carries a one-line description and the
    other a folded block -- so both have to be opened.
    """
    if legacy_long_descriptions is None:
        legacy_long_descriptions = LEGACY_LONG_DESCRIPTION_SKILLS
    findings: list[Finding] = []
    seen_manifests: set[str] = set()
    for name, directory in (
        (name, directory)
        for tree in sorted(skills)
        for name, directory in sorted(skills[tree].items())
    ):
        manifest = directory / "SKILL.md"
        rel = manifest.relative_to(REPO)
        rel_str = rel.as_posix()
        if not manifest.is_file():
            findings.append(
                Finding("skill-manifest", str(directory.relative_to(REPO)), "has no SKILL.md")
            )
            continue
        seen_manifests.add(rel_str)
        matter = FRONTMATTER.match(manifest.read_text(encoding="utf-8"))
        if matter is None:
            findings.append(Finding("skill-manifest", rel_str, "has no YAML frontmatter"))
            continue
        (
            yaml_errors,
            declared_name,
            name_invalid,
            description,
            description_invalid,
        ) = _validate_frontmatter(matter.group(1))
        for error in yaml_errors:
            findings.append(Finding("skill-manifest", rel_str, error))
        if declared_name is None and not name_invalid:
            findings.append(Finding("skill-manifest", rel_str, "frontmatter has no 'name'"))
        elif declared_name is not None and declared_name != name:
            findings.append(
                Finding(
                    "skill-manifest",
                    rel_str,
                    f"frontmatter name is {declared_name!r} but the "
                    f"directory the agent loads it by is {name!r}",
                )
            )
        if description is None and not description_invalid:
            findings.append(
                Finding("skill-manifest", rel_str, "frontmatter has no 'description'")
            )
        elif description is not None:
            desc_bytes = len(description.encode("utf-8"))
            ceiling = legacy_long_descriptions.get(rel_str)
            if ceiling is not None:
                if desc_bytes <= MAX_SKILL_DESCRIPTION_BYTES:
                    findings.append(
                        Finding(
                            "skill-manifest",
                            rel_str,
                            f"is listed in LEGACY_LONG_DESCRIPTION_SKILLS but its "
                            f"frontmatter 'description' is now {desc_bytes} UTF-8 bytes "
                            f"(<= {MAX_SKILL_DESCRIPTION_BYTES}); remove it from "
                            "LEGACY_LONG_DESCRIPTION_SKILLS",
                        )
                    )
                elif desc_bytes > ceiling:
                    findings.append(
                        Finding(
                            "skill-manifest",
                            rel_str,
                            f"frontmatter 'description' grew to {desc_bytes} UTF-8 bytes "
                            f"(LEGACY_LONG_DESCRIPTION_SKILLS ceiling {ceiling}, "
                            f"max {MAX_SKILL_DESCRIPTION_BYTES})",
                        )
                    )
                elif desc_bytes < ceiling:
                    findings.append(
                        Finding(
                            "skill-manifest",
                            rel_str,
                            f"frontmatter 'description' shrank to {desc_bytes} UTF-8 bytes "
                            f"(LEGACY_LONG_DESCRIPTION_SKILLS ceiling {ceiling}); lower "
                            "its ceiling in LEGACY_LONG_DESCRIPTION_SKILLS",
                        )
                    )
            elif desc_bytes > MAX_SKILL_DESCRIPTION_BYTES:
                findings.append(
                    Finding(
                        "skill-manifest",
                        rel_str,
                        f"frontmatter 'description' is {desc_bytes} "
                        f"UTF-8 bytes (max {MAX_SKILL_DESCRIPTION_BYTES})",
                    )
                )
    for stale in sorted(set(legacy_long_descriptions) - seen_manifests):
        findings.append(
            Finding(
                "skill-manifest",
                stale,
                "is listed in LEGACY_LONG_DESCRIPTION_SKILLS but does not match "
                "any skill manifest; remove it from LEGACY_LONG_DESCRIPTION_SKILLS",
            )
        )
    return findings


def _iter_logical_lines(lines: list[str]) -> list[tuple[int, str, bool]]:
    """Scan Markdown lines into ``(start_line, text, in_fence)`` logical lines.

    Tracks CommonMark §4.5 fenced code blocks (ignoring inline ````cmd````
    backtick spans) and joins backslash-continued lines (trailing unescaped
    ``\\`` with optional horizontal whitespace) while keeping the 1-based line
    number of the first physical line in each continuation. Pending
    continuations are flushed before any fence boundary so a trailing ``\\`` at
    the end of a code block cannot swallow the closing fence.
    """
    result: list[tuple[int, str, bool]] = []
    fence_char: str | None = None
    fence_len = 0
    pending_parts: list[str] = []
    pending_start = 0

    def flush() -> None:
        nonlocal pending_start
        if pending_parts:
            result.append((pending_start, "".join(pending_parts), fence_char is not None))
            pending_parts.clear()
            pending_start = 0

    for number, line in enumerate(lines, 1):
        fence_match = MARKDOWN_FENCE.match(line)
        if fence_match is not None:
            marker = fence_match.group(1)
            tail = line[fence_match.end() :]
            if fence_char is None:
                # CommonMark §4.5: backtick code fence info strings cannot
                # contain backticks; a line like ```cmd``` is an inline
                # code span, not an opening fence.
                if marker[0] != "`" or "`" not in tail:
                    flush()
                    fence_char = marker[0]
                    fence_len = len(marker)
                    continue
            elif (
                marker[0] == fence_char
                and len(marker) >= fence_len
                and not tail.strip()
            ):
                flush()
                fence_char = None
                fence_len = 0
                continue

        cont_match = SHELL_LINE_CONTINUATION.search(line)
        if cont_match is not None:
            if not pending_parts:
                pending_start = number
            pending_parts.append(line[: cont_match.start(1)])
            continue

        if pending_parts:
            pending_parts.append(line)
            flush()
        else:
            result.append((number, line, fence_char is not None))

    flush()
    return result


def check_cluster_skill_kubeconfig(
    files: list[Path],
    legacy_get_credentials: Mapping[str, int] | None = None,
) -> list[Finding]:
    """Every Cluster Agent skill relies on its pinned kubeconfig.

    Cluster Agent skills run inside a profile whose kubeconfig is already pinned
    to its target cluster. Instructing the agent to run
    ``gcloud container clusters get-credentials`` or
    ``gcloud container fleet memberships get-credentials`` contradicts that
    contract. This checks every instruction file under ``agents/cluster/skills/``
    -- not only the subset mirrored into ``agents/cluster/persona/skills/`` --
    joining backslash-continued lines before matching. Explicit prohibition
    phrases sitting directly before ``gcloud`` outside fenced code blocks are
    allowed.
    """
    if legacy_get_credentials is None:
        legacy_get_credentials = LEGACY_CLUSTER_GET_CREDENTIALS_SKILLS
    findings: list[Finding] = []
    seen_cluster_files: set[str] = set()
    for path in files:
        if _profile_of(path) != CLUSTER_PROFILE or _skill_dir_of(path) is None:
            continue
        rel_str = path.relative_to(REPO).as_posix()
        seen_cluster_files.add(rel_str)
        file_findings: list[Finding] = []
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        for number, logical_line, in_fence in _iter_logical_lines(lines):
            for match in CLUSTER_GET_CREDENTIALS.finditer(logical_line):
                if not in_fence and CLUSTER_GET_CREDENTIALS_PROHIBITION.search(
                    logical_line[: match.start()]
                ):
                    continue
                command = " ".join(match.group(0).split())
                file_findings.append(
                    Finding(
                        "cluster-skill-kubeconfig",
                        f"{rel_str}:{number}",
                        f"instructs {command!r}; Cluster Agent skills already "
                        "have a pinned kubeconfig (remove the command or state "
                        "an explicit 'Do not run' rule)",
                    )
                )
        ceiling = legacy_get_credentials.get(rel_str)
        if ceiling is not None:
            count = len(file_findings)
            if count == 0:
                findings.append(
                    Finding(
                        "cluster-skill-kubeconfig",
                        rel_str,
                        "is listed in LEGACY_CLUSTER_GET_CREDENTIALS_SKILLS but "
                        "has no 'get-credentials' violation; remove it from "
                        "LEGACY_CLUSTER_GET_CREDENTIALS_SKILLS",
                    )
                )
            elif count > ceiling:
                findings.append(
                    Finding(
                        "cluster-skill-kubeconfig",
                        rel_str,
                        f"has {count} 'get-credentials' violations "
                        f"(LEGACY_CLUSTER_GET_CREDENTIALS_SKILLS ceiling {ceiling}); "
                        "remove the added command(s)",
                    )
                )
            elif count < ceiling:
                findings.append(
                    Finding(
                        "cluster-skill-kubeconfig",
                        rel_str,
                        f"has {count} 'get-credentials' violation(s) "
                        f"(LEGACY_CLUSTER_GET_CREDENTIALS_SKILLS ceiling {ceiling}); "
                        "lower its ceiling in LEGACY_CLUSTER_GET_CREDENTIALS_SKILLS",
                    )
                )
        else:
            findings.extend(file_findings)
    for stale in sorted(set(legacy_get_credentials) - seen_cluster_files):
        findings.append(
            Finding(
                "cluster-skill-kubeconfig",
                stale,
                "is listed in LEGACY_CLUSTER_GET_CREDENTIALS_SKILLS but does not "
                "match any instruction file under agents/cluster/skills/; remove "
                "it from LEGACY_CLUSTER_GET_CREDENTIALS_SKILLS",
            )
        )
    return findings


def check_cron_assets() -> list[Finding]:
    """Every SOP a cron prompt sends its worker to has to be there.

    Whether a prompt's line-count citation still matches its SOP is verified
    by `test_cron_prompts_cite_the_real_sop_geography` in the fleet-audit
    suite and by `scripts/generate_sop_geography.py --check`, both of which
    re-derive the numbers from the SOP itself. This only asks the
    cheaper question that test does not ask of every roster: does the file
    exist at all.
    """
    findings = []
    for path, jobs in cron_rosters():
        rel = path.relative_to(REPO)
        for job in jobs:
            for ref in cron_prompt_refs(job.get("prompt", "")):
                # The same profile-home model the asset-path rule uses. Resolving
                # against the whole of agents/<profile>/ instead was how this rule
                # came to accept `docs/glossary.md` from the platform roster --
                # the one class the message it prints claims to be about.
                if _cron_ref_resolves(ref, path):
                    continue
                findings.append(
                    Finding(
                        "cron-asset",
                        str(rel),
                        f"job {job['id']!r} sends the worker to {ref!r}, "
                        "which is not in its profile",
                    )
                )
    return findings



def check_cron_delivery() -> list[Finding]:
    """A `deliver` part the scheduler drops on the floor is the failure here.

    `_resolve_delivery_targets` skips a part it cannot resolve and keeps the
    rest. When every part drops, the scheduler records `no delivery target
    resolved` as `last_delivery_error` and `chat_delivery_watch.py` grades it
    within two runs. When one part resolves and another does not -- `all,gchat`,
    `chat,slack;x` -- the run posts to the good half, records `ok`, and nothing
    downstream ever sees the half that was silently dropped. That mixed shape is
    what only the roster can catch.

    Nothing offline can know which home channels a given install configures, so
    this does not try -- a value here can be spelled correctly and still deliver
    nowhere, and that is a deployment question. It asks the cheaper one: is this
    a value we have decided means something? Adding a platform is then a
    one-line edit to `CRON_DELIVER_VALUES`, which is the review moment the
    silent version never had.

    Deliberately not a check that every job reaches a *human*. `local` is a
    legitimate answer -- `agents/chat/defaults/cron/jobs.json` uses it on all
    four of its jobs -- and a checker that forbade it would be wrong about them.
    """
    findings = []
    for path, jobs in cron_rosters():
        rel = path.relative_to(REPO)
        for job in jobs:
            # `or`, not a `get` default: `_normalize_deliver_value` treats an
            # explicit JSON `null` the same as an absent key. Defaulting on
            # absence alone reported `"deliver": null` as a job delivering to
            # `'None'` and failed the roster over a shape the scheduler handles.
            deliver = job.get("deliver") or CRON_DELIVER_DEFAULT
            # The scheduler accepts a list and flattens it; so do we, rather
            # than reporting a shape it would have run happily.
            #
            # `,` and nothing else, case-folded below. The parser this guards
            # is `cron/scheduler_delivery.py::_resolve_delivery_targets` -- the code that
            # decides where a report actually goes -- and it splits on `,`
            # alone. This once also split on `;`, on the authority of the chat
            # relay's own token reader, which is not that parser: it decides
            # only what the relay *subtracts* from its own fan-out. Following it
            # made this gate looser than the delivering parser, so a roster
            # carrying `deliver: "chat,slack;x"` passed `make prompt-check`
            # while the scheduler resolved nothing from `slack;x` and posted
            # nowhere -- the precise "reports ok and posts nowhere" outcome in
            # this function's own docstring.
            #
            # Join *then* split, in that order, because that is the order the
            # runtime uses. Splitting only the string branch left a list entry
            # that itself carries a separator -- `["chat", "google_chat,slack"]`
            # -- checked whole, so the gate reported a target the relay resolves
            # into two working ones, and `make prompt-check` runs on every pull
            # request in the repository.
            joined = (
                ",".join(str(entry) for entry in deliver)
                if isinstance(deliver, (list, tuple))
                else str(deliver)
            )
            parts = joined.split(",")
            for part in (str(p).strip() for p in parts):
                # An empty part is `"chat,,slack"` -- a stray comma, which the
                # scheduler ignores and which costs no delivery. An empty
                # *prefix* is `":C123"`, which resolves to no platform and
                # drops silently, so the two cannot share a skip.
                if not part:
                    continue
                # `platform:chat_id[:thread]` names its target outright. The id
                # is install-specific and unknowable here, but the platform in
                # front of it is neither -- and a misspelled prefix drops
                # exactly as a misspelled bare value does, so it is checked the
                # same way. Skipping the whole part on sight of a colon let
                # `gchat:spaces/AAA` through, which is the silent shape. Platform
                # names and `all` are matched the way the scheduler matches them,
                # case-folded; `local` and `origin` only as spelled, because that
                # is the one comparison the scheduler makes before it folds.
                name = part.split(":", 1)[0].strip()
                if name in CRON_DELIVER_EXACT_CASE:
                    continue
                if name.lower() in CRON_DELIVER_VALUES - CRON_DELIVER_EXACT_CASE:
                    continue
                findings.append(
                    Finding(
                        "cron-deliver",
                        str(rel),
                        f"job {job['id']!r} delivers to {part!r}, which is not a "
                        f"known target ({', '.join(sorted(CRON_DELIVER_VALUES))} "
                        "or platform:chat_id) -- the scheduler drops the part, and "
                        "beside a part that resolves the run posts elsewhere and "
                        "reports ok",
                    )
                )
    return findings


def check_cron_risk() -> list[Finding]:
    """Every cron job must declare a valid risk tier (SKILL-002).

    A cron job with no declared risk runs at the global cron_mode with nothing
    keyed off it. The runtime approval gate requires a declared risk tier to
    determine whether to enforce the fail-closed read-only command policy.
    """
    findings = []
    for path, jobs in cron_rosters():
        rel = path.relative_to(REPO)
        for job in jobs:
            risk = job.get("risk")
            if risk not in ALLOWED_CRON_RISK:
                findings.append(
                    Finding(
                        "cron-risk",
                        str(rel),
                        f"job {job['id']!r} has risk={risk!r}; must be one of "
                        f"{sorted(ALLOWED_CRON_RISK)} — a cron job with no declared risk "
                        "runs at the global cron_mode with nothing keyed off it",
                    )
                )
    return findings


def check_cron_max_turns() -> list[Finding]:
    """Every model-run cron job declares its own iteration budget (#1947).

    The image's scheduler reads a roster entry's ``max_turns`` ahead of the
    profile's ``agent.max_turns`` (deploy/docker/patches/apply_cron_job_max_turns.py),
    so the fleet audits can carry the budget they need while the profile default
    bounds the kanban workers. An entry without one silently runs under the
    worker budget; one with 0, a negative number, a bool or a non-numeric string
    is a value Hermes would read as unlimited and the image's patch therefore
    ignores, so the entry would run at the profile's budget while saying
    otherwise; a numeric string is refused only to keep the roster one type. A ``no_agent`` job runs no model turn and must not carry one,
    or the roster reads as if the key bounded the script.
    """
    findings = []
    for path, jobs in cron_rosters():
        rel = path.relative_to(REPO)
        for job in jobs:
            declared = "max_turns" in job
            value = job.get("max_turns")
            if job.get("no_agent"):
                if declared:
                    findings.append(
                        Finding(
                            "cron-max-turns",
                            str(rel),
                            f"job {job['id']!r} is no_agent and carries max_turns={value!r}; "
                            "a script job runs no model turn, so the key bounds nothing",
                        )
                    )
                continue
            valid = (
                isinstance(value, int)
                and not isinstance(value, bool)
                and value >= CRON_MAX_TURNS_MIN
            )
            if not valid:
                findings.append(
                    Finding(
                        "cron-max-turns",
                        str(rel),
                        f"job {job['id']!r} has max_turns={value!r}; a model-run job must "
                        f"declare an integer of at least {CRON_MAX_TURNS_MIN} — an absent key "
                        "runs the job under the profile's worker budget, and 0, a negative "
                        "number, a bool or a non-numeric string is ignored by the scheduler "
                        "patch and runs it there too, while reading as something else",
                    )
                )
    return findings


def _nearest(name: str, owned: dict[str, Path]) -> str | None:
    """The closest real skill name, for the common single-character slips."""
    matches = difflib.get_close_matches(name, sorted(owned), n=1, cutoff=0.85)
    return matches[0] if matches else None


def _hint(
    name: str, owned: dict[str, Path], skills: dict[str, dict[str, Path]]
) -> str:
    """Why this name failed, when the answer is knowable.

    Two different mistakes reach here and they want different fixes. A slip of
    the keyboard wants the nearest real name in the same profile. A skill that
    exists, but in another profile, wants saying so outright -- otherwise the
    author reads "does not have" and goes looking for a bundle that is sitting
    right there in the tree, and concludes the checker is wrong.
    """
    elsewhere = sorted(other for other, bundles in skills.items() if name in bundles)
    if elsewhere:
        return (
            f"; it exists in {' and '.join(elsewhere)}, which this profile "
            "does not receive"
        )
    near = _nearest(name, owned)
    return f"; did you mean {near!r}?" if near else ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    annotate = parser.add_mutually_exclusive_group()
    # Default is to annotate whenever GitHub sets GITHUB_ACTIONS, so the CI job
    # is a plain `make prompt-check` with nothing to keep in sync. The flags are
    # for forcing either way -- --annotate to see what CI will render, --no-
    # annotate to keep a local run readable if the variable is already set.
    annotate.add_argument(
        "--annotate",
        dest="annotate",
        action="store_true",
        default=os.environ.get("GITHUB_ACTIONS") == "true",
        help="emit GitHub Actions error annotations (default: only under CI)",
    )
    annotate.add_argument(
        "--no-annotate", dest="annotate", action="store_false",
        help="suppress annotations even under CI",
    )
    options = parser.parse_args(argv)

    files = instruction_files()
    skills = skill_directories()
    manifests = manifest_skill_directories()
    findings = (
        check_asset_paths(files)
        + check_skill_refs(files, skills)
        + check_skill_manifests(manifests)
        + check_cluster_skill_kubeconfig(files)
        + check_cron_assets()
        + check_cron_delivery()
        + check_cron_risk()
        + check_cron_max_turns()
    )
    if findings:
        print(
            f"{len(findings)} broken reference(s) in the agent's instructions:\n",
            file=sys.stderr,
        )
        for finding in sorted(findings, key=lambda f: (f.rule, f.where)):
            print(f"  {finding}", file=sys.stderr)
        if options.annotate:
            # stdout, not stderr: GitHub reads workflow commands from both, but
            # interleaving them with the human-readable block above makes the
            # raw log unreadable.
            for finding in sorted(findings, key=lambda f: (f.rule, f.where)):
                print(finding.annotation())
        print(
            "\nThe agent follows these at runtime with no one watching. A "
            "reference it cannot open is silently skipped work.",
            file=sys.stderr,
        )
        return 1
    # The counts are here so that a scope which quietly narrows is visible in
    # the log. A rule that runs over nothing passes, and "OK" over an empty
    # roster list reads exactly like "OK" over a full one.
    rosters = cron_rosters()
    print(
        f"Prompt assets OK: {len(files)} instruction files, "
        f"{sum(len(b) for b in skills.values())} skill bundles "
        f"({', '.join(f'{p} {len(b)}' for p, b in sorted(skills.items()))}), "
        f"{sum(len(b) for b in manifests.values())} skill manifests in "
        f"{len(manifests)} trees, "
        f"{sum(len(jobs) for _, jobs in rosters)} cron jobs in {len(rosters)} "
        "rosters, all references resolve."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
