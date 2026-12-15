#!/usr/bin/env python3
"""Report the third-party and build-time pins of images.json that are old.

For each `third-party` and `build-time` entry, the report shows:

- the age of the pin: the days since the last commit that changed its line, and
  whether that is more than the refresh cadence (MAX_AGE_DAYS);
- a newer patch release on the line of the pin (`v1.108.6` -> `v1.108.18`), and
  a newer line (`v1.112.1`), each read from the tag list of the registry; an
  entry that states a hold (LINE_HELD_KEY) holds its line, so it gets no newer
  line;
- for a pin by digest, whether the tag has another digest now. A release tag
  (`v1.39.6`: a patch number and no suffix) with another digest gets its own
  line in the report, at any age: upstream changed a published release. A pin
  that is the manifest of one platform in the index of its tag shows as "not
  checked", because it never equals the digest of the tag. If the reads for
  that fail, the pin shows a new digest.

A pin is due for a refresh when it is older than the cadence and upstream has a
newer version or digest. A `build-time` pin (DUE_AT_ONCE_ORIGINS) whose tag has
another digest is due at any age: upstream built the base again, and no image
build gets that build until the pin moves.

It is a report and not a gate. It changes no file of the repository, and an
old pin does not make it fail. A registry read that fails does not make it fail either: a
tag list or a digest that the script cannot read shows as "not checked" with the reason. The exit code is 0 unless the
script cannot read the inventory itself. The `first-party` entries are not in
the report: each release builds those images again.

The registry reads go through `crane`: `crane ls` for the tag list,
`crane digest` for the digest of a tag, and `crane manifest` for the entries of
a tag whose digest is not the pin, and of that pin. The workflow has no login step, so the
reads are anonymous there. They go to the registry itself and not to
mirror.gcr.io: the mirror can trail the registry by days, so it cannot say what
is new.

`--tracking-output FILE` appends the pins that are due to FILE as one line of
JSON, the step output `tracking`. `scripts/image_pin_tracking.py` keeps one
tracking issue current from that line; this script sends nothing to GitHub.

Run: python3 scripts/image_pin_report.py [--root DIR] [--max-age-days N] [--tracking-output FILE]
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import html
import json
import os
import re
import subprocess
import sys
from pathlib import Path

INVENTORY = "images.json"
# The refresh cadence in days: a first value, which the owners of the image
# inventory set. docs/pull-request-workflow.md states the same number ("Refresh
# cadence"); scripts/test_image_pin_report.py holds the two in step.
MAX_AGE_DAYS = 30
REPORTED_ORIGINS = ("third-party", "build-time")
# The origins whose pin is due as soon as its tag has another digest, with no
# wait for the cadence. A build-time entry is a base or a builder of the images
# this repository builds: upstream builds its tag again for fixes of its
# packages, and the digest pin holds each image build to the old build.
DUE_AT_ONCE_ORIGINS = ("build-time",)
# Those origins as they stand in the text of the report.
DUE_AT_ONCE_TEXT = " or ".join(f"`{origin}`" for origin in DUE_AT_ONCE_ORIGINS)
# The key with which an entry of images.json states a hold: the owners keep its
# pin on its release line on purpose, and the value is the reason as a text. A
# refresh may take a newer patch or digest but never a newer line. The newer
# line of such an entry is not read, so it never makes the pin due. The NATS hop
# entries state one: each pins a version a bus upgrade steps through.
LINE_HELD_KEY = "lineHeld"
SUMMARY_ENV = "GITHUB_STEP_SUMMARY"
# The name of the step output that holds the data for the tracking issue;
# image-pin-report.yml gives it to scripts/image_pin_tracking.py.
TRACKING_OUTPUT = "tracking"
# The form of the time of the report in that data (UTC).
TRACKING_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
SECONDS_PER_DAY = 86400
# A version tag names a patch release when it has this many numbers or more.
PATCH_NUMBER_COUNT = 3
# The command that reads the registries; image-pin-report.yml installs it.
CRANE = "crane"
# The time limit of one `crane` call. Most reads take seconds; the tag list of
# a repository with very many tags takes some minutes.
CRANE_TIMEOUT_SECONDS = 300
# What `crane digest` prints for a tag.
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
# How much of the error text of a failed `crane` command goes into the report.
CRANE_ERROR_CHARS = 300
# A version tag: an optional `v`, numbers with dots, and suffixes that start
# with a letter (`-alpine`, `-pg15`). A tag of another form (`nonroot`, `musl`,
# `1.2.3-rc1` beside a pin with no suffix) is not compared.
VERSION_RE = re.compile(r"^(?P<prefix>v?)(?P<numbers>\d+(?:\.\d+)*)(?P<suffix>(?:-[A-Za-z][A-Za-z0-9.]*)*)$")
# The line of `git blame --porcelain` that holds the time of the commit.
BLAME_TIME_PREFIX = "committer-time "
NO_VALUE = "—"
# The key of the platform manifests in an image index, and the key of the digest of each.
INDEX_MANIFESTS_KEY = "manifests"
MANIFEST_DIGEST_KEY = "digest"
# How `crane` names a manifest by tag and by digest, behind the repository.
TAG_REFERENCE = ":{}"
DIGEST_REFERENCE = "@{}"
# The fault of a pin that is the digest of one platform of its tag.
PLATFORM_PIN_FAULT = (
    "digest: the pin is the digest of one platform of the tag and not of its index; the report cannot compare it"
)
# The line for a release tag that has a new digest. The report has it for each such pin; the
# tracking issue has it for the pins that are due, the only pins of its table.
RELEASE_TAG_MOVED = (
    "A release tag has a new digest: {names}. A release tag names one release, and upstream does not "
    "usually build it again. Examine the new image and the reason for the change before you move the pin. "
    "Do not accept the new digest without that check."
)


class Crane:
    """Registry reads through the `crane` command. `run` is the test seam."""

    def __init__(self, run=subprocess.run):
        self._run = run

    def _read(self, *args):
        # An argument list and no shell. A missing `crane` and a time limit raise
        # by themselves; a command that fails raises here with its error text.
        result = self._run(
            [CRANE, *args], capture_output=True, text=True, check=False, timeout=CRANE_TIMEOUT_SECONDS
        )
        if result.returncode != 0:
            error = " ".join(result.stderr.split())[-CRANE_ERROR_CHARS:]
            raise RuntimeError(f"`{CRANE} {' '.join(args)}` failed with exit code {result.returncode}: {error}")
        return result.stdout

    # `--` ends the options of `crane`, so a name is never read as an option.
    def tags(self, repository):
        return self._read("ls", "--", repository).split()

    def digest(self, repository, tag):
        digest = self._read("digest", "--", f"{repository}:{tag}").strip()
        if not DIGEST_RE.match(digest):
            raise ValueError(f"`{CRANE} digest` gave no digest")
        return digest

    def entry_digests(self, repository, reference):
        """The digest of each entry of the index that `reference` names (TAG_REFERENCE or
        DIGEST_REFERENCE); empty for the manifest of one image."""
        manifest = json.loads(self._read("manifest", "--", f"{repository}{reference}"))
        return [entry[MANIFEST_DIGEST_KEY] for entry in manifest.get(INDEX_MANIFESTS_KEY) or []]


def _line_number(lines, wanted, start=0):
    """The 1-based number of the first line from `start` that holds `wanted`; None if there is none."""
    return next((n + 1 for n in range(start, len(lines)) if wanted in lines[n]), None)


def line_held(image):
    """The entry states a hold of its release line: LINE_HELD_KEY with the reason as its text.
    A hold with no reason is a fault of the inventory, as an entry with no pin is."""
    if LINE_HELD_KEY not in image:
        return False
    reason = image[LINE_HELD_KEY]
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError(f"{INVENTORY}: `{LINE_HELD_KEY}` of `{image['name']}` must be a text with the reason of the hold")
    return True


def load_pins(root):
    """The reported entries, each with its pin and the file and line that hold it."""
    inventory_text = (root / INVENTORY).read_text(encoding="utf-8")
    inventory_lines = inventory_text.splitlines()
    pins = []
    for image in json.loads(inventory_text)["images"]:
        if image["origin"] not in REPORTED_ORIGINS:
            continue
        if "tagFrom" in image:
            source, key = image["tagFrom"]["file"], image["tagFrom"]["key"]
            lines = (root / source).read_text(encoding="utf-8").splitlines()
            line = next((n + 1 for n, text in enumerate(lines) if text.startswith(f"{key}=")), None)
            pin = lines[line - 1].split("=", 1)[1] if line else ""
        else:
            source, pin = INVENTORY, image["tag"]
            # The pin line of this entry: the first one after its name line. Two
            # entries can hold the same pin, so the text alone does not find it.
            name_line = _line_number(inventory_lines, json.dumps(image["name"]))
            line = _line_number(inventory_lines, f'"tag": {json.dumps(pin)}', name_line or 0) if name_line else None
        tag, _, digest = pin.partition("@")
        pins.append(
            {
                "name": image["name"],
                "origin": image["origin"],
                "repository": image["repository"],
                "tag": tag,
                "digest": digest,
                "source": source,
                "line": line,
                "line_held": line_held(image),
            }
        )
    return pins


def pin_age_days(root, pin, now, run=subprocess.run):
    """Days since the last commit that changed the line of the pin; None if git cannot say."""
    if not pin["line"]:
        return None
    result = run(
        ["git", "-C", str(root), "blame", "--porcelain", "-L", f"{pin['line']},{pin['line']}", "--", pin["source"]],
        capture_output=True,
        text=True,
        check=False,
    )
    stamp = next((ln[len(BLAME_TIME_PREFIX) :] for ln in result.stdout.splitlines() if ln.startswith(BLAME_TIME_PREFIX)), "")
    if result.returncode != 0 or not stamp.isdigit():
        return None
    return max(0, int((now.timestamp() - int(stamp)) // SECONDS_PER_DAY))


def newer_tags(pin_tag, tags):
    """(newer patch on the line of the pin, newest tag on a newer line); None where there is none."""
    pin = VERSION_RE.match(pin_tag)
    if not pin:
        return None, None
    pin_key = tuple(int(n) for n in pin["numbers"].split("."))
    patch = line = None
    for tag in tags:
        match = VERSION_RE.match(tag)
        if not match or (match["prefix"], match["suffix"]) != (pin["prefix"], pin["suffix"]):
            continue
        key = tuple(int(n) for n in match["numbers"].split("."))
        if len(key) != len(pin_key) or key <= pin_key:
            continue
        # The line of a pin is each number but the last: `1.108` for `v1.108.6`.
        # A tag with fewer numbers (`3.14-slim`, `24-slim`) names a line itself.
        if len(pin_key) >= PATCH_NUMBER_COUNT and key[:-1] == pin_key[:-1]:
            if patch is None or key > patch[0]:
                patch = (key, tag)
        elif line is None or key > line[0]:
            line = (key, tag)
    return (patch[1] if patch else None), (line[1] if line else None)


def is_release_tag(tag):
    """A tag that names one release: a version with a patch number and no suffix (`v1.39.6`).
    Upstream builds a tag with a suffix (`1.27.5-alpine`), a line (`3.14-slim`) or a name
    (`nonroot`) again on a newer base; a new digest of a release tag is not such a build."""
    version = VERSION_RE.match(tag or "")
    return bool(
        version and not version["suffix"] and len(version["numbers"].split(".")) >= PATCH_NUMBER_COUNT
    )


def pin_is_platform_digest(pin, registry):
    """The pin is the manifest of one image, and the index that the tag has now holds it.
    The second read is of the pin itself, which the registry cannot change: an index that
    names an older index as its entry does not make that older index a platform. A read
    that fails says no, and its fault is not in the row: the row keeps its new digest,
    which a person examines."""
    try:
        repository, digest = pin["repository"], pin["digest"]
        return digest in registry.entry_digests(
            repository, TAG_REFERENCE.format(pin["tag"])
        ) and not registry.entry_digests(repository, DIGEST_REFERENCE.format(digest))
    except Exception:
        return False


def assess(pin, age_days, registry, max_age_days):
    """One row of the report. A fault of the tag list or of the digest read goes into the row
    and never out of this function; pin_is_platform_digest keeps the fault of its reads."""
    row = {
        "name": pin["name"],
        "origin": pin.get("origin"),
        "pin": pin["tag"],
        "digest_pinned": bool(pin["digest"]),
        "release_tag": is_release_tag(pin["tag"]),
        "age_days": age_days,
        "over_cadence": age_days is not None and age_days > max_age_days,
        "newer_patch": None,
        "newer_line": None,
        # True or False after a read of the digest; None with no digest pin or no read.
        "digest_moved": None,
        "not_checked": [],
    }
    # Each read has its own guard, and it is wide on purpose: a read that fails
    # (a registry that does not answer, a time limit, a missing `crane`) must not
    # end the run or hide the other read of this pin.
    if VERSION_RE.match(pin["tag"]):
        try:
            row["newer_patch"], row["newer_line"] = newer_tags(pin["tag"], registry.tags(pin["repository"]))
            if pin.get("line_held"):
                row["newer_line"] = None
        except Exception as err:
            row["not_checked"].append(f"tags: {type(err).__name__}: {err}")
    if pin["digest"]:
        try:
            row["digest_moved"] = registry.digest(pin["repository"], pin["tag"]) != pin["digest"]
        except Exception as err:
            row["not_checked"].append(f"digest: {type(err).__name__}: {err}")
        # A pin that someone made from a platform digest never equals the digest of the tag.
        # It is a fault of the pin and not a new build, so it is not checked and not due.
        if row["digest_moved"] and pin_is_platform_digest(pin, registry):
            row["digest_moved"] = None
            row["not_checked"].append(PLATFORM_PIN_FAULT)
    return row


def due_at_once(origin):
    """A new digest of the tag makes a pin of this origin due at any age."""
    return origin in DUE_AT_ONCE_ORIGINS


def is_due(row):
    """Due for a refresh: older than the cadence, with a newer version or digest upstream,
    or at any age a pin of DUE_AT_ONCE_ORIGINS whose tag has another digest.
    Age alone asks for no work: a pin with nothing newer upstream is current."""
    if due_at_once(row["origin"]) and row["digest_moved"]:
        return True
    return bool(row["over_cadence"] and (row["newer_patch"] or row["newer_line"] or row["digest_moved"]))


def cannot_say(row):
    """The report cannot say whether the pin is due: git gave no age and something is newer
    upstream or a read failed, the pin is older than the cadence and a read failed, or the
    report could not compare the digest of a pin by digest of DUE_AT_ONCE_ORIGINS (the read
    failed, or the pin is a platform digest)."""
    if is_due(row):
        return False
    if due_at_once(row["origin"]) and row["digest_pinned"] and row["digest_moved"] is None:
        return True
    if row["age_days"] is None:
        return bool(row["newer_patch"] or row["newer_line"] or row["digest_moved"] or row["not_checked"])
    return bool(row["over_cadence"] and row["not_checked"])


def pins_sha256(pins):
    """One sum over the name, the repository and the pin of each reported entry, in the
    order of the inventory. The tracking script compares it with the pins of its own
    checkout before it writes, so data of a tree with other pins is refused."""
    text = json.dumps([[pin["name"], pin["repository"], pin["tag"], pin["digest"]] for pin in pins])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def tracking_data(pins, rows, max_age_days, now):
    """What the tracking issue needs: each pin that is due, each pin of which the report
    cannot say whether it is due (`not_checked`), and the time of the report, so that the
    tracking script refuses old data. The error text of a failed read stays out: only the
    fact goes to the job that writes."""
    listed = [
        {
            "name": r["name"],
            "pin": r["pin"],
            "age_days": r["age_days"],
            "newer_patch": r["newer_patch"],
            "newer_line": r["newer_line"],
            "digest_moved": r["digest_moved"],
            "not_checked": cannot_say(r),
        }
        for r in rows
        if is_due(r) or cannot_say(r)
    ]
    return {
        "made_at": now.astimezone(datetime.timezone.utc).strftime(TRACKING_TIME_FORMAT),
        "max_age_days": max_age_days,
        "pins_sha256": pins_sha256(pins),
        "pins": listed,
    }


def release_tag_lines(names):
    """The lines that name the release tags with a new digest; none when there is no such tag."""
    names = ", ".join(names)
    return [RELEASE_TAG_MOVED.format(names=names), ""] if names else []


def _cell_text(text):
    """A fault text as a table cell: no markup, no cell end, one line."""
    return html.escape(" ".join(text.split()), quote=False).replace("|", "\\|")


def render(rows, max_age_days):
    """The report as Markdown: the counts, the pins that are due, and one table row for each pin."""
    counts = (
        f"{sum(r['over_cadence'] for r in rows)} older than {max_age_days} days, "
        f"{sum(bool(r['newer_patch'] or r['newer_line']) for r in rows)} with a newer version upstream, "
        f"{sum(bool(r['digest_moved']) for r in rows)} with a tag that has a new digest, "
        f"{sum(bool(r['not_checked']) for r in rows)} not checked"
    )
    due = [f"`{r['name']}`" for r in rows if is_due(r)]
    lines = [
        "## Image pin report",
        "",
        f"{len(rows)} third-party and build-time pins of `{INVENTORY}`: {counts}.",
        "",
        f"Due for a refresh (a {DUE_AT_ONCE_TEXT} pin whose tag has a new digest, at any age; a pin older than "
        f"{max_age_days} days, with a newer version or digest upstream): {', '.join(due) or 'none'}.",
        "",
        *release_tag_lines(f"`{r['name']}`" for r in rows if r["digest_moved"] and r["release_tag"]),
        "This report changes no pin. It does not read the release date of a tag, so it also shows a "
        "release that is only some days old. The refresh cadence and the steps of a refresh are in "
        "`docs/pull-request-workflow.md` (Image pins).",
        "",
        "| Image | Pin | Age in days | Newer patch | Newer line | Digest of the tag | Not checked |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        age = "not known" if r["age_days"] is None else str(r["age_days"])
        if r["over_cadence"]:
            age = f"**{age}** (more than {max_age_days})"
        if not r["digest_pinned"]:
            digest = "no digest pin"
        elif r["digest_moved"] is None:
            digest = NO_VALUE
        else:
            digest = "**new digest**" if r["digest_moved"] else "same"
        cells = [
            f"`{r['name']}`",
            f"`{r['pin']}`",
            age,
            f"`{r['newer_patch']}`" if r["newer_patch"] else NO_VALUE,
            f"`{r['newer_line']}`" if r["newer_line"] else NO_VALUE,
            digest,
            _cell_text("; ".join(r["not_checked"])) if r["not_checked"] else NO_VALUE,
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def main(argv=None, registry=None, now=None, run=subprocess.run):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--max-age-days", type=int, default=MAX_AGE_DAYS)
    parser.add_argument(
        "--tracking-output",
        type=Path,
        help=f"append the data for the tracking issue to this file, as the step output `{TRACKING_OUTPUT}`",
    )
    args = parser.parse_args(argv)
    registry = registry or Crane()
    now = now or datetime.datetime.now(datetime.timezone.utc)

    pins = load_pins(args.root)
    rows = [assess(pin, pin_age_days(args.root, pin, now, run), registry, args.max_age_days) for pin in pins]
    report = render(rows, args.max_age_days)
    sys.stdout.write(report)
    summary = os.environ.get(SUMMARY_ENV)
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(report)
    if args.tracking_output:
        # One line `name=value`: JSON with ASCII only has no line end in it.
        with open(args.tracking_output, "a", encoding="utf-8") as handle:
            handle.write(f"{TRACKING_OUTPUT}={json.dumps(tracking_data(pins, rows, args.max_age_days, now))}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
