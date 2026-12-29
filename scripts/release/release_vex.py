#!/usr/bin/env python3
"""Validates the assessed-vulnerability statements and renders a release's OpenVEX outputs.

`scripts/release/openvex_statements.json` is the one source: each entry is a
maintainer's assessment of one vulnerability in one or more release images.
From it this script renders, for one release:

- the OpenVEX v0.2.0 document attached to the GitHub Release (`document`), and
- the `## Known Issues & Security` section of the release notes (`notes`),
  which reads the document `document` wrote, so the two cannot disagree.

`validate` checks the source alone, `images` prints the release images the
source names, which is the set whose digests the caller has to resolve, and
`asset-name` prints the document's file name, which only this script holds.

A statement applies to a release only when the release commit's own copy of
the source carries it too (`--release-commit`): the checkout can be ahead of
the commit the images were built from.

Standard library only: the release job runs it on the runner's own Python.
"""

import argparse
import datetime
import json
import pathlib
import re
import subprocess
import sys

# The OpenVEX version the document declares, and the revision of the document.
# A release's document is written once, so its revision is always the first.
OPENVEX_CONTEXT = "https://openvex.dev/ns/v0.2.0"
OPENVEX_DOCUMENT_VERSION = 1
VEX_AUTHOR = "kube-agents maintainers"
VEX_AUTHOR_ROLE = "Project maintainers"
VEX_TOOLING = "scripts/release/release_vex.py"

# Where the source lives in the tree: how the copy a release commit carries is
# read (`git show <commit>:<path>`).
SOURCE_REPOSITORY_PATH = "scripts/release/openvex_statements.json"
GIT_SHOW_COMMAND = ("git", "show")
# The only key of the source file, and the keys an entry may carry.
SOURCE_STATEMENTS_KEY = "statements"
KEY_VULNERABILITY = "vulnerability"
KEY_IMAGES = "images"
KEY_STATUS = "status"
KEY_JUSTIFICATION = "justification"
KEY_IMPACT_STATEMENT = "impact_statement"
KEY_ACTION_STATEMENT = "action_statement"
KEY_STATUS_NOTES = "status_notes"
KEY_SUBCOMPONENTS = "subcomponents"
KEY_ASSESSED = "assessed"
# The first release the statement is true for, inclusive, and an optional
# exclusive upper bound (`applies_before`) for statements superseded by a later
# release (for example a base-image change) while staying valid for older
# lines and republishes. The source is read from main for every release, so
# without `applies_from` an assessment made against main would apply to an older
# patch, and without `applies_before` dropping an assessment on main for a new
# release would strip it from an active older release line too.
KEY_APPLIES_FROM = "applies_from"
KEY_APPLIES_BEFORE = "applies_before"

# The two statuses a release discloses: an image the vulnerability cannot
# reach, and an image that is affected while no upstream fix exists.
STATUS_NOT_AFFECTED = "not_affected"
STATUS_AFFECTED = "affected"
# OpenVEX's status justifications, the only values `justification` takes.
JUSTIFICATIONS = (
    "component_not_present",
    "vulnerable_code_not_present",
    "vulnerable_code_not_in_execute_path",
    "vulnerable_code_cannot_be_controlled_by_adversary",
    "inline_mitigations_already_exist",
)
# Per status: the keys an entry must carry beside the common ones, and the
# optional ones. Any other key is refused, so a misspelt key is not ignored.
COMMON_REQUIRED_KEYS = (KEY_VULNERABILITY, KEY_IMAGES, KEY_STATUS, KEY_ASSESSED, KEY_APPLIES_FROM)
COMMON_OPTIONAL_KEYS = (KEY_STATUS_NOTES, KEY_SUBCOMPONENTS, KEY_APPLIES_BEFORE)
STATUS_REQUIRED_KEYS = {
    STATUS_NOT_AFFECTED: (KEY_JUSTIFICATION, KEY_IMPACT_STATEMENT),
    STATUS_AFFECTED: (KEY_ACTION_STATEMENT,),
}
TEXT_KEYS = (KEY_IMPACT_STATEMENT, KEY_ACTION_STATEMENT, KEY_STATUS_NOTES)

# A CVE or GitHub advisory identifier, the names scanners report.
VULNERABILITY_ID_RE = re.compile(r"^(CVE-[0-9]{4}-[0-9]{4,}|GHSA(-[23456789cfghjmpqrvwx]{4}){3})$")
# A release image name as `REQUIRED_RELEASE_IMAGES` in common.sh spells it.
IMAGE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
ASSESSED_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
RELEASE_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
TIMESTAMP_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
PURL_PREFIX = "pkg:"
# One line of release notes holds a statement's text, so the text is one line
# of bounded length.
MAX_TEXT_LENGTH = 500
# The notes put identifiers in a Markdown code span, which this character ends.
CODE_SPAN_DELIMITER = "`"
SUBPARAGRAPH_INDENT = "  "
# Escapes applied to free-text statement explanations so they render as normal
# prose in an indented sub-paragraph without triggering GitHub @mentions,
# #issue links, HTML comments/tags, or inline Markdown formatting.
MARKDOWN_TEXT_ESCAPES = {
    "\\": "\\\\",
    "`": "\\`",
    "*": "\\*",
    "_": "\\_",
    "~": "\\~",
    "[": "\\[",
    "]": "\\]",
    "<": "&lt;",
    ">": "&gt;",
    "&": "&amp;",
    "@": "&#64;",
    "#": "&#35;",
}
LEADING_BLOCK_PREFIXES = ("-", "+")
LEADING_ORDERED_LIST_RE = re.compile(r"^(\d+)([.)])(?=\s|$)")
VERSION_SEPARATOR = "."
# The time of day an assessment date becomes in a statement's timestamp.
ASSESSED_TIME_SUFFIX = "T00:00:00Z"

# An image reference by digest, `<registry>/<path>/<name>@sha256:<hex>`.
IMAGE_REF_RE = re.compile(r"^(?P<repository>[a-z0-9][a-z0-9._:/-]*)@sha256:(?P<hex>[0-9a-f]{64})$")
OCI_PURL_TEMPLATE = "pkg:oci/{name}@sha256%3A{hex}?repository_url={repository}"
OCI_PURL_RE = re.compile(r"^pkg:oci/(?P<name>[^@]+)@")

# Release asset names and the URLs the notes link.
VEX_ASSET_TEMPLATE = "kube-agents-{version}.openvex.json"
# What Cosign's bundle adds to the name of the file it signs.
COSIGN_BUNDLE_SUFFIX = ".bundle"
CHECKSUMS_ASSET = "checksums.txt"
CHECKSUMS_BUNDLE_ASSET = "checksums.txt.bundle"
SBOM_ASSET_SUFFIXES = (".spdx.json", ".cdx.json")
ASSET_URL_TEMPLATE = "https://github.com/{repo}/releases/download/{version}/{asset}"
SECURITY_POLICY_URL_TEMPLATE = "https://github.com/{repo}/blob/main/SECURITY.md"

NOTES_HEADING = "## Known Issues & Security"
NOTES_SECURITY_HEADING = "### Security"
NOTES_KNOWN_ISSUES_HEADING = "### Known Issues"
NOTES_STATUS_LABELS = {
    STATUS_NOT_AFFECTED: "not affected",
    STATUS_AFFECTED: "affected, no upstream fix",
}

JSON_INDENT = 2
EXIT_INVALID = 1


class VexError(Exception):
    """A source, an argument or a document this script refuses, with every reason."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


def _check_text(where, key, value, problems):
    if not isinstance(value, str) or not value:
        problems.append(f"{where}: '{key}' must be a non-empty string")
    elif value != value.strip() or any(not ch.isprintable() for ch in value):
        problems.append(f"{where}: '{key}' must be one line with no leading or trailing space")
    elif len(value) > MAX_TEXT_LENGTH:
        problems.append(f"{where}: '{key}' is longer than {MAX_TEXT_LENGTH} characters")
    elif CODE_SPAN_DELIMITER in value:
        problems.append(f"{where}: '{key}' must not contain a backtick")


def _check_unique_strings(where, key, value, pattern, shape, problems):
    """Whether `value` is a non-empty list of distinct strings matching `pattern`."""
    if not isinstance(value, list) or not value:
        problems.append(f"{where}: '{key}' must be a non-empty list")
        return False
    ok = True
    for item in value:
        if not isinstance(item, str) or not pattern(item):
            problems.append(f"{where}: '{key}' entry {item!r} is not {shape}")
            ok = False
    if ok and len(set(value)) != len(value):
        problems.append(f"{where}: '{key}' names an entry twice")
        ok = False
    return ok


def _check_entry(where, entry, known_images, problems):
    """Appends every problem of one source entry; returns whether its identity keys are usable."""
    if not isinstance(entry, dict):
        problems.append(f"{where}: must be an object")
        return False

    status = entry.get(KEY_STATUS)
    # A list or an object here is unhashable, so the type is checked before the lookup.
    if not isinstance(status, str) or status not in STATUS_REQUIRED_KEYS:
        problems.append(f"{where}: '{KEY_STATUS}' must be one of {', '.join(sorted(STATUS_REQUIRED_KEYS))}")
        required = COMMON_REQUIRED_KEYS
        allowed = set(COMMON_REQUIRED_KEYS + COMMON_OPTIONAL_KEYS)
        for keys in STATUS_REQUIRED_KEYS.values():
            allowed.update(keys)
    else:
        required = COMMON_REQUIRED_KEYS + STATUS_REQUIRED_KEYS[status]
        allowed = set(required + COMMON_OPTIONAL_KEYS)
    for key in required:
        if key not in entry:
            problems.append(f"{where}: missing '{key}'")
    for key in sorted(set(entry) - allowed):
        problems.append(f"{where}: '{key}' is not a key a {status!r} statement takes")

    vulnerability = entry.get(KEY_VULNERABILITY)
    vulnerability_ok = isinstance(vulnerability, str) and bool(VULNERABILITY_ID_RE.fullmatch(vulnerability))
    if KEY_VULNERABILITY in entry and not vulnerability_ok:
        problems.append(f"{where}: '{KEY_VULNERABILITY}' {vulnerability!r} is not a CVE or GHSA identifier")

    images_ok = False
    if KEY_IMAGES in entry:
        images_ok = _check_unique_strings(
            where, KEY_IMAGES, entry[KEY_IMAGES], IMAGE_NAME_RE.fullmatch, "a release image name", problems
        )
        if images_ok and known_images is not None:
            for image in entry[KEY_IMAGES]:
                if image not in known_images:
                    problems.append(f"{where}: '{image}' is not a release image")

    if KEY_JUSTIFICATION in entry and KEY_JUSTIFICATION in allowed and entry[KEY_JUSTIFICATION] not in JUSTIFICATIONS:
        problems.append(f"{where}: '{KEY_JUSTIFICATION}' must be one of {', '.join(JUSTIFICATIONS)}")
    for key in TEXT_KEYS:
        if key in entry and key in allowed:
            _check_text(where, key, entry[key], problems)
    if KEY_SUBCOMPONENTS in entry:
        _check_unique_strings(
            where,
            KEY_SUBCOMPONENTS,
            entry[KEY_SUBCOMPONENTS],
            lambda item: item.startswith(PURL_PREFIX) and item.isprintable() and " " not in item,
            "a package URL",
            problems,
        )
    if KEY_ASSESSED in entry:
        assessed = entry[KEY_ASSESSED]
        valid = isinstance(assessed, str) and bool(ASSESSED_DATE_RE.fullmatch(assessed))
        if valid:
            try:
                datetime.date.fromisoformat(assessed)
            except ValueError:
                valid = False
        if not valid:
            problems.append(f"{where}: '{KEY_ASSESSED}' must be a date as YYYY-MM-DD")
    bounds_ok = True
    for bound_key in (KEY_APPLIES_FROM, KEY_APPLIES_BEFORE):
        if bound_key in entry:
            bound = entry[bound_key]
            if not isinstance(bound, str) or not RELEASE_VERSION_RE.fullmatch(bound):
                problems.append(f"{where}: '{bound_key}' must be a release version as X.Y.Z")
                bounds_ok = False
    if bounds_ok and KEY_APPLIES_FROM in entry and KEY_APPLIES_BEFORE in entry:
        if version_key(entry[KEY_APPLIES_BEFORE]) <= version_key(entry[KEY_APPLIES_FROM]):
            problems.append(f"{where}: '{KEY_APPLIES_BEFORE}' must be later than '{KEY_APPLIES_FROM}'")
            bounds_ok = False
    return vulnerability_ok and images_ok and bounds_ok and KEY_APPLIES_FROM in entry


def validate_source(source, known_images=None):
    """Returns the source's entries, or raises VexError naming every problem.

    `known_images`, when given, is the set every entry's images must come from:
    the pull-request check passes this checkout's release images, so a misspelt
    name is refused before a release reads the file.
    """
    if not isinstance(source, dict) or set(source) != {SOURCE_STATEMENTS_KEY}:
        raise VexError([f"the source must be an object with the one key '{SOURCE_STATEMENTS_KEY}'"])
    entries = source[SOURCE_STATEMENTS_KEY]
    if not isinstance(entries, list):
        raise VexError([f"'{SOURCE_STATEMENTS_KEY}' must be a list"])

    problems = []
    seen = {}
    for index, entry in enumerate(entries):
        where = f"{SOURCE_STATEMENTS_KEY}[{index}]"
        if not _check_entry(where, entry, known_images, problems):
            continue
        start = version_key(entry[KEY_APPLIES_FROM])
        end = version_key(entry[KEY_APPLIES_BEFORE]) if KEY_APPLIES_BEFORE in entry else None
        for image in entry[KEY_IMAGES]:
            pair = (entry[KEY_VULNERABILITY], image)
            prior = next(
                (
                    prev_where
                    for prev_start, prev_end, prev_where in seen.get(pair, ())
                    if (end is None or prev_start < end) and (prev_end is None or start < prev_end)
                ),
                None,
            )
            if prior is not None:
                problems.append(f"{where}: {pair[0]} is already assessed for '{image}' in {prior}")
            else:
                seen.setdefault(pair, []).append((start, end, where))
    if problems:
        raise VexError(problems)
    return entries


def _object_without_duplicate_keys(pairs):
    """`json.loads` keeps the last value of a key that occurs twice; this refuses the object."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"the key {key!r} occurs twice in one object")
        result[key] = value
    return result


def parse_json(text):
    return json.loads(text, object_pairs_hook=_object_without_duplicate_keys)


def load_source(path, known_images=None):
    try:
        source = parse_json(pathlib.Path(path).read_text(encoding="utf-8"))
    except OSError as err:
        raise VexError([f"cannot read {path}: {err}"]) from err
    except ValueError as err:
        raise VexError([f"{path} is not valid JSON: {err}"]) from err
    return validate_source(source, known_images)


def version_key(version):
    """A release version as a tuple of numbers, so 0.10.0 sorts above 0.9.0."""
    return tuple(int(part) for part in version.split(VERSION_SEPARATOR))


def _optional_version_key(entry, key):
    value = entry.get(key)
    if isinstance(value, str) and RELEASE_VERSION_RE.fullmatch(value):
        return version_key(value)
    return None


def statement_windows(source):
    """The (vulnerability, image) -> [(start, end), ...] windows a parsed source states, read leniently.

    This reads the copy of the source a release commit carries, which may be
    of an older shape than this script validates. Anything that is not an entry
    with a vulnerability and a list of images is passed over, and missing or
    unrecognised bounds become None.
    """
    windows = {}
    entries = source.get(SOURCE_STATEMENTS_KEY) if isinstance(source, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        vulnerability, images = entry.get(KEY_VULNERABILITY), entry.get(KEY_IMAGES)
        if isinstance(vulnerability, str) and isinstance(images, list):
            window = (_optional_version_key(entry, KEY_APPLIES_FROM), _optional_version_key(entry, KEY_APPLIES_BEFORE))
            for image in images:
                if isinstance(image, str):
                    windows.setdefault((vulnerability, image), []).append(window)
    return windows


def release_commit_windows(commit, git_show=None):
    """The (vulnerability, image) -> [(start, end), ...] windows stated at the release commit.

    The images of a release are built from its own commit, and the checkout
    this script runs from can be ahead of it. A statement the release commit
    does not carry may depend on a change that commit does not have, so it is
    not made for that release. A commit with no source, an unreadable one, or
    no commit at all, states nothing: an older line gets no statement, and the
    release does not fail.
    """
    if not commit:
        print("NOTE: no release commit named; no statement is confirmed for this release.", file=sys.stderr)
        return {}
    if git_show is None:
        git_show = _git_show
    text = git_show(commit, SOURCE_REPOSITORY_PATH)
    if text is None:
        print(f"NOTE: {SOURCE_REPOSITORY_PATH} is not readable at {commit}; it states nothing.", file=sys.stderr)
        return {}
    try:
        return statement_windows(parse_json(text))
    except ValueError as err:
        print(f"NOTE: {SOURCE_REPOSITORY_PATH} at {commit} is not valid JSON ({err}); it states nothing.", file=sys.stderr)
        return {}


def _git_show(commit, path):
    """The text of `path` at `commit` in the current repository, or None."""
    try:
        done = subprocess.run(
            [*GIT_SHOW_COMMAND, f"{commit}:{path}"], capture_output=True, text=True, check=False
        )
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def _commit_confirms(entry, image, release, release_windows, multi_window):
    pair = (entry[KEY_VULNERABILITY], image)
    entry_start = version_key(entry[KEY_APPLIES_FROM])
    for start, end in release_windows.get(pair, ()):
        if start is not None and (release < start or start < entry_start):
            continue
        if end is not None and release >= end:
            continue
        if multi_window and start is None:
            continue
        return True
    return False


def select_for_release(entries, release_images, version, release_windows):
    """The entries that apply to release `version`, cut to the images it ships.

    Four conditions, all required. The entry is in `entries`, the checkout's
    source, so a removal there takes effect at once, and its text is the
    checkout's. The release is within `[applies_from, applies_before)` when
    `applies_before` is given. And the release commit's own source confirms
    the statement for the image (`release_windows`), so a statement is not
    made for a commit that predates it or its active window. A release line
    cut before an image existed ships no such image, so an entry for it says
    nothing about that release. Sorted, so the document does not depend on
    the order of the source file.
    """
    release_images = set(release_images)
    release = version_key(version)
    pair_counts = {}
    for entry in entries:
        for image in entry[KEY_IMAGES]:
            pair = (entry[KEY_VULNERABILITY], image)
            pair_counts[pair] = pair_counts.get(pair, 0) + 1
    selected = []
    for entry in entries:
        if release < version_key(entry[KEY_APPLIES_FROM]):
            continue
        if KEY_APPLIES_BEFORE in entry and release >= version_key(entry[KEY_APPLIES_BEFORE]):
            continue
        images = sorted(
            image
            for image in entry[KEY_IMAGES]
            if image in release_images
            and _commit_confirms(entry, image, release, release_windows, pair_counts[(entry[KEY_VULNERABILITY], image)] > 1)
        )
        if images:
            selected.append({**entry, KEY_IMAGES: images})
    return sorted(selected, key=lambda entry: (entry[KEY_VULNERABILITY], entry[KEY_IMAGES]))


def affected_images(entries):
    return sorted({image for entry in entries for image in entry[KEY_IMAGES]})


def parse_image_refs(pairs):
    """`name=<repository>@sha256:<hex>` arguments as {name: [package URL, ...]}, in argument order."""
    problems = []
    purls = {}
    for pair in pairs:
        name, sep, ref = pair.partition("=")
        match = IMAGE_REF_RE.fullmatch(ref)
        if not sep or not IMAGE_NAME_RE.fullmatch(name) or not match:
            problems.append(f"image reference {pair!r} is not <image>=<repository>@sha256:<64 hex digits>")
            continue
        purl = OCI_PURL_TEMPLATE.format(name=name, hex=match["hex"], repository=match["repository"])
        if purl not in purls.setdefault(name, []):
            purls[name].append(purl)
    if problems:
        raise VexError(problems)
    return purls


def _product(purl, subcomponents):
    product = {"@id": purl, "identifiers": {"purl": purl}}
    if subcomponents:
        product["subcomponents"] = [{"@id": sub, "identifiers": {"purl": sub}} for sub in subcomponents]
    return product


def build_document(entries, version, repo, timestamp, image_purls):
    """The release's OpenVEX document, or None when no entry applies to it.

    OpenVEX requires at least one statement, so a release with nothing to state
    has no document; the release notes say so instead.
    """
    if not entries:
        return None
    missing = [image for image in affected_images(entries) if not image_purls.get(image)]
    if missing:
        raise VexError([f"no image reference by digest for '{image}'" for image in missing])

    statements = []
    for entry in entries:
        statement = {
            "vulnerability": {"name": entry[KEY_VULNERABILITY]},
            "timestamp": entry[KEY_ASSESSED] + ASSESSED_TIME_SUFFIX,
            "products": [
                _product(purl, entry.get(KEY_SUBCOMPONENTS))
                for image in entry[KEY_IMAGES]
                for purl in image_purls[image]
            ],
            "status": entry[KEY_STATUS],
        }
        for key in (KEY_STATUS_NOTES, KEY_JUSTIFICATION, KEY_IMPACT_STATEMENT, KEY_ACTION_STATEMENT):
            if key in entry:
                statement[key] = entry[key]
        statements.append(statement)

    asset = VEX_ASSET_TEMPLATE.format(version=version)
    return {
        "@context": OPENVEX_CONTEXT,
        "@id": ASSET_URL_TEMPLATE.format(repo=repo, version=version, asset=asset),
        "author": VEX_AUTHOR,
        "role": VEX_AUTHOR_ROLE,
        "timestamp": timestamp,
        "version": OPENVEX_DOCUMENT_VERSION,
        "tooling": VEX_TOOLING,
        "statements": statements,
    }


def render_document(document):
    return json.dumps(document, indent=JSON_INDENT, ensure_ascii=False) + "\n"


def _link(repo, version, asset):
    return f"[`{asset}`]({ASSET_URL_TEMPLATE.format(repo=repo, version=version, asset=asset)})"


def _code(text):
    """`text` as a Markdown code span, used for CVE IDs, image names, and justification codes."""
    text = " ".join(str(text).split())
    longest = run = 0
    for ch in text:
        run = run + 1 if ch == CODE_SPAN_DELIMITER else 0
        longest = max(longest, run)
    fence = CODE_SPAN_DELIMITER * (longest + 1)
    pad = " " if text.startswith(CODE_SPAN_DELIMITER) or text.endswith(CODE_SPAN_DELIMITER) else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _escape_markdown(text):
    """Render free text as plain Markdown prose without triggering mentions, links, or HTML."""
    normalized = " ".join(str(text).split())
    escaped = "".join(MARKDOWN_TEXT_ESCAPES.get(ch, ch) for ch in normalized)
    if escaped.startswith(LEADING_BLOCK_PREFIXES):
        return "\\" + escaped
    return LEADING_ORDERED_LIST_RE.sub(r"\1\\\2", escaped, count=1)


def _count(number, noun):
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _statement_line(statement):
    """One release-notes entry (bullet plus indented prose sub-paragraph) for one statement."""
    images = []
    for product in statement["products"]:
        match = OCI_PURL_RE.match(product["@id"])
        name = match["name"] if match else product["@id"]
        if name not in images:
            images.append(name)
    status = statement["status"]
    label = NOTES_STATUS_LABELS.get(status, status)
    if KEY_JUSTIFICATION in statement:
        label += f" ({_code(statement[KEY_JUSTIFICATION])})"
    text = statement.get(KEY_ACTION_STATEMENT) or statement.get(KEY_IMPACT_STATEMENT)
    names = ", ".join(_code(image) for image in images)
    line = f"- {_code(statement['vulnerability']['name'])} in {names}: {label}."
    return f"{line}\n\n{SUBPARAGRAPH_INDENT}{_escape_markdown(text)}" if text else line


def render_notes(version, repo, document, asset_names):
    """The `## Known Issues & Security` section for a release.

    `document` is the OpenVEX document the release attaches, or None when it
    attaches none; `asset_names` are the files the release attaches, and only
    those are linked.
    """
    assets = set(asset_names)
    policy = SECURITY_POLICY_URL_TEMPLATE.format(repo=repo)
    lines = [NOTES_HEADING, "", NOTES_SECURITY_HEADING, ""]

    if document is None:
        lines += [
            "No OpenVEX statement applies to the images of this release, and the release attaches no "
            "OpenVEX document.",
        ]
    else:
        statements = document["statements"]
        count = _count(len(statements), "statement")
        vex_asset = VEX_ASSET_TEMPLATE.format(version=version)
        vex_bundle = vex_asset + COSIGN_BUNDLE_SUFFIX
        signature = f" {_link(repo, version, vex_bundle)} is its Cosign signature." if vex_bundle in assets else ""
        lines += [
            f"{_link(repo, version, vex_asset)} is the OpenVEX document of this release.{signature} "
            f"The document has {count} about vulnerabilities that the maintainers assessed in the "
            "release images:",
            "",
        ]
        lines += [_statement_line(statement) for statement in statements]
    lines += [
        "",
        f"The [security policy]({policy}) has the remediation targets and the steps to verify and use these files.",
        "",
    ]

    sboms = sorted(name for name in assets if name.endswith(SBOM_ASSET_SUFFIXES))
    if sboms:
        lines += [
            "<details>",
            f"<summary>Software bills of materials (Syft): {_count(len(sboms), 'file')}</summary>",
            "",
        ]
        lines += [f"- {_link(repo, version, name)}" for name in sboms]
        lines += ["", "</details>", ""]
    else:
        lines += ["This release attaches no software bill of materials.", ""]

    if CHECKSUMS_ASSET in assets and CHECKSUMS_BUNDLE_ASSET in assets:
        lines += [
            f"{_link(repo, version, CHECKSUMS_ASSET)} holds the SHA-256 of each file of the release that is "
            f"not a Cosign signature, and {_link(repo, version, CHECKSUMS_BUNDLE_ASSET)} is its Cosign signature.",
            "",
        ]

    lines += [
        NOTES_KNOWN_ISSUES_HEADING,
        "",
        "None at release time. Maintainers add a functional or operational regression found after the release "
        "to this section; CVEs are not listed here.",
        "",
    ]
    return "\n".join(lines)


def load_document(path):
    try:
        document = parse_json(pathlib.Path(path).read_text(encoding="utf-8"))
        statements = document["statements"]
        for statement in statements:
            _ = statement["vulnerability"]["name"], statement["status"]
            for product in statement["products"]:
                _ = product["@id"]
    except (OSError, ValueError, KeyError, TypeError) as err:
        raise VexError([f"{path} is not a readable OpenVEX document: {err!r}"]) from err
    if not statements:
        raise VexError([f"{path} has no statement"])
    return document


def _require(pattern, value, what):
    if not pattern.fullmatch(value):
        raise VexError([f"{what} {value!r} is not valid"])


def _cmd_validate(args):
    entries = load_source(args.statements, set(args.known_image) if args.known_image else None)
    print(f"{args.statements}: {len(entries)} statement(s), valid.")


def _cmd_asset_name(args):
    _require(RELEASE_VERSION_RE, args.version, "release version")
    print(VEX_ASSET_TEMPLATE.format(version=args.version))


def _selected(args):
    return select_for_release(
        load_source(args.statements), args.release_image, args.version, release_commit_windows(args.release_commit)
    )


def _cmd_images(args):
    _require(RELEASE_VERSION_RE, args.version, "release version")
    entries = _selected(args)
    for image in affected_images(entries):
        print(image)


def _cmd_document(args):
    _require(RELEASE_VERSION_RE, args.version, "release version")
    _require(TIMESTAMP_RE, args.timestamp, "timestamp")
    entries = _selected(args)
    document = build_document(entries, args.version, args.repo, args.timestamp, parse_image_refs(args.image_ref))
    output = pathlib.Path(args.dist_dir) / VEX_ASSET_TEMPLATE.format(version=args.version)
    if document is None:
        # A document an earlier run left would otherwise be attached as this release's.
        output.unlink(missing_ok=True)
        print(f"No statement applies to release {args.version}; no OpenVEX document written.")
        return
    output.write_text(render_document(document), encoding="utf-8")
    print(f"Wrote {output} with {len(document['statements'])} statement(s).")


def _cmd_notes(args):
    _require(RELEASE_VERSION_RE, args.version, "release version")
    dist_dir = pathlib.Path(args.dist_dir)
    asset_names = sorted(path.name for path in dist_dir.iterdir() if path.is_file()) if dist_dir.is_dir() else []
    document_path = dist_dir / VEX_ASSET_TEMPLATE.format(version=args.version)
    entries = _selected(args)
    if document_path.is_file():
        if not entries:
            # A document an earlier run left in the directory: no statement
            # applies to this release, so this file is not this release's.
            raise VexError([f"no statement applies to release {args.version} but {document_path} exists"])
        document = load_document(document_path)
        bundle_name = document_path.name + COSIGN_BUNDLE_SUFFIX
        if args.require_signature and bundle_name not in asset_names:
            # The notes would otherwise publish beside a document nobody signed.
            raise VexError([f"{document_path} exists but its Cosign signature {bundle_name} does not"])
    elif entries:
        # Saying "no statement applies" here would be false: the source has
        # statements for this release and the document that carries them is missing.
        raise VexError(
            [f"{len(entries)} statement(s) apply to release {args.version} but {document_path} does not exist"]
        )
    else:
        document = None
    sys.stdout.write(render_notes(args.version, args.repo, document, asset_names))


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, handler, help_text):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--statements", required=True, help="the statements source file")
        command.set_defaults(handler=handler)
        return command

    def add_release(command):
        command.add_argument("--release-image", action="append", default=[], help="an image the release ships")
        command.add_argument(
            "--release-commit",
            required=True,
            help="the release's commit; only statements its own copy of the source carries apply (empty: none)",
        )

    validate = add("validate", _cmd_validate, "check the statements source")
    validate.add_argument("--known-image", action="append", default=[], help="an image a statement may name")

    asset_name = commands.add_parser("asset-name", help="print the file name of a release's OpenVEX document")
    asset_name.add_argument("--version", required=True)
    asset_name.set_defaults(handler=_cmd_asset_name)

    images = add("images", _cmd_images, "print the release images the statements name")
    add_release(images)
    images.add_argument("--version", required=True)

    document = add("document", _cmd_document, "write the release's OpenVEX document")
    add_release(document)
    document.add_argument("--version", required=True)
    document.add_argument("--repo", required=True, help="owner/name of the releasing repository")
    document.add_argument("--timestamp", required=True, help="the document's time, YYYY-MM-DDTHH:MM:SSZ")
    document.add_argument("--image-ref", action="append", default=[], help="<image>=<repository>@sha256:<hex>")
    document.add_argument("--dist-dir", required=True, help="the directory the document is written to")

    notes = add("notes", _cmd_notes, "print the release notes section")
    add_release(notes)
    notes.add_argument("--version", required=True)
    notes.add_argument("--repo", required=True, help="owner/name of the releasing repository")
    notes.add_argument("--dist-dir", required=True, help="the directory of the release's assets")
    notes.add_argument(
        "--require-signature",
        action="store_true",
        help="fail when the OpenVEX document is in the directory and its Cosign bundle is not",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        args.handler(args)
    except VexError as err:
        for problem in err.problems:
            print(f"ERROR: {problem}", file=sys.stderr)
        return EXIT_INVALID
    return 0


if __name__ == "__main__":
    sys.exit(main())
