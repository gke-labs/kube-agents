#!/usr/bin/env python3
"""Compute a newer day for the Debian snapshot pin of the agent image, and say if a move is worth it.

`deploy/docker/Dockerfile` upgrades the Debian packages of the agent image to one day of the
Debian snapshot archive: the line `ARG DEBIAN_SNAPSHOT=<day>`. This script reads that line and
the archive, and answers four questions:

- The new day. It is the day before the run, at NEW_DAY_TIME. When that day is not later than
  the pin, the result is "no move" and the script reads nothing from the archive.
- Is the new day final? The archive answers for each time, also a time in the future, with the
  newest state that it has. So a day is final only when the archive has a later import. The
  script requires an import after the new day in each archive of ARCHIVES. One read gives the
  import times (TIMESTAMPS_URL), and that answer has a list of its own for each archive: the
  script reads the list of each archive apart. An import at exactly the new day is not later.
- Did a package change? For each suite of SUITES and each arch of ARCHES, the script reads the
  sha256 that the `InRelease` file states for the package index of `main`, on the pin and on
  the new day. The `Date` line of an `InRelease` file changes with each signing, so the sums
  of the indexes are the signal. All sums equal: "no move", because no package changed.
- Which packages changed? For each suite and arch whose sum differs, the script downloads the
  two package indexes, requires for each the sum that its `InRelease` file states, and finds
  the binary packages whose versions differ. It lists them by source package: one row for a
  source package, with the versions of those binary packages on the two days and their count.
  The list is by source package because a list of binary packages is too long to read:
  between `20261209T120000Z` and `20261215T120000Z`, `trixie-security` had 331 binary
  packages of 22 source packages with other versions. The list is of the archive, not of the
  image: the image build upgrades only the packages that the image has, and its log, which
  names binary packages, is the proof of that. The data holds each source package; only the
  report is cut, at MAX_REPORT_ROWS of a suite, with the count of all.

It is a computation and not a gate. It changes no file, opens no pull request, and gets no
credential: each read is an anonymous https GET. It does not verify the signature of an
`InRelease` file, so the comparison trusts the host and the https transport; `apt` verifies the
signature when the image build reads the archive of the new day. A read that fails does not make
it fail: the result is "not checked" with the reason, and no move. The exit code is 0 unless
the script cannot read the Dockerfile or cannot find the one `ARG DEBIAN_SNAPSHOT` line.

The result is one word of RESULTS. The report goes to the standard output; `--json-output FILE`
writes the same result as one JSON object.

Run: python3 scripts/debian_snapshot_day.py [--json-output FILE] [--root DIR]
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import lzma
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import tool_pin_report as report  # noqa: E402

# The Dockerfile that holds the pin, and the name of its `ARG` line.
DOCKERFILE = "deploy/docker/Dockerfile"
PIN_ARG = "DEBIAN_SNAPSHOT"
# The form of a day, as the Hermes stages of the Dockerfile require it.
DAY_RE = re.compile(r"[0-9]{8}T[0-9]{6}Z")
DAY_FORMAT = "%Y%m%dT%H%M%SZ"
# The new day is the day before the run, at this time: the hour of the pins so far.
NEW_DAY_DATE_FORMAT = "%Y%m%d"
NEW_DAY_TIME = "T120000Z"
NEW_DAY_AGE = datetime.timedelta(days=1)

# The archive: the default of `DEBIAN_SNAPSHOT_URL` in the Dockerfile is SNAPSHOT_ROOT + ARCHIVE_PATH.
SNAPSHOT_ROOT = "https://snapshot.debian.org"
ARCHIVE_PATH = "/archive"
# The import times of each archive, as one JSON object: {"result": {"<archive>": ["<day>", ...]}}.
TIMESTAMPS_URL = SNAPSHOT_ROOT + "/mr/timestamp/"
TIMESTAMPS_KEY = "result"
# The suites that the sources of the Hermes stages name, each with its archive.
SUITES = (
    ("debian", "trixie"),
    ("debian", "trixie-updates"),
    ("debian-security", "trixie-security"),
)
ARCHIVES = tuple(dict.fromkeys(archive for archive, _suite in SUITES))
# The arches that the image is built for.
ARCHES = ("amd64", "arm64")
INRELEASE_URL = SNAPSHOT_ROOT + ARCHIVE_PATH + "/{archive}/{day}/dists/{suite}/InRelease"
# The package index of the component `main`, as an `InRelease` file names it.
INDEX_NAME = "main/binary-{arch}/Packages.xz"
INDEX_URL = SNAPSHOT_ROOT + ARCHIVE_PATH + "/{archive}/{day}/dists/{suite}/" + INDEX_NAME
# A line of the SHA256 block of an `InRelease` file: a blank, the sum, the size, the name.
INRELEASE_SUM_LINE = r"^ ([0-9a-f]{{64}}) +[0-9]+ {name}$"
# The fields of a stanza of a package index that the list reads. The value of the source field is
# the name of the source package, or the name, a blank and its version in brackets.
PACKAGE_FIELD = "Package: "
VERSION_FIELD = "Version: "
SOURCE_FIELD = "Source: "
SOURCE_VERSION_SEPARATOR = " "
STANZA_SEPARATOR = "\n\n"
# Between the versions of one cell, when an index holds more than one version of a package.
VERSION_JOIN = ", "
# How many source packages of one suite the report shows; the data holds each one.
MAX_REPORT_ROWS = 100
# The version of a package that one of the two indexes does not hold.
NO_VERSION = None
# How much of the text of a fault the result keeps.
FAULT_CHARS = 300

# The result words.
MOVE = "move"
NOT_NEWER = "not-newer"
NOT_FINAL = "not-final"
NO_CHANGE = "no-change"
NOT_CHECKED = "not-checked"
RESULTS = (MOVE, NOT_NEWER, NOT_FINAL, NO_CHANGE, NOT_CHECKED)

REASON_NOT_NEWER = "the new day is not later than the pin"
REASON_NOT_FINAL = "the archive `{archive}` lists no import after the new day, so the day is not final"
REASON_NO_CHANGE = "no package changed: each package index has the same sum on the two days"
REASON_MOVE = "a package index differs between the two days"


class SnapshotFault(ValueError):
    """A read of the archive that does not have the form that the script needs."""


def read_pin(text):
    """The day of the one `ARG DEBIAN_SNAPSHOT` line of the Dockerfile text."""
    values = re.findall(rf"^ARG {PIN_ARG}=(.*)$", text, flags=re.MULTILINE)
    if len(values) != 1:
        raise ValueError(f"{DOCKERFILE} has {len(values)} `ARG {PIN_ARG}=` lines, not 1")
    if not DAY_RE.fullmatch(values[0]):
        raise ValueError(f"the value of `ARG {PIN_ARG}` is not a day: {values[0]!r}")
    return values[0]


def new_day(now):
    """The day before `now` (a time in UTC), at NEW_DAY_TIME."""
    return (now - NEW_DAY_AGE).strftime(NEW_DAY_DATE_FORMAT) + NEW_DAY_TIME


def _day_time(day):
    return datetime.datetime.strptime(day, DAY_FORMAT)


def archive_without_later_import(day, fetch):
    """The first archive of ARCHIVES that lists no import after `day`, or None when each has one."""
    try:
        listed = json.loads(fetch(TIMESTAMPS_URL))[TIMESTAMPS_KEY]
        for archive in ARCHIVES:
            if not any(_day_time(stamp) > _day_time(day) for stamp in listed[archive]):
                return archive
    except (KeyError, TypeError, ValueError) as err:
        raise SnapshotFault(f"the list of import times does not have the expected form: {err!r}") from err
    return None


def index_sums(archive, suite, day, fetch):
    """For each arch, the sha256 that the `InRelease` file of the suite on `day` states for the index."""
    text = fetch(INRELEASE_URL.format(archive=archive, day=day, suite=suite)).decode("utf-8", "replace")
    sums = {}
    for arch in ARCHES:
        name = INDEX_NAME.format(arch=arch)
        found = set(re.findall(INRELEASE_SUM_LINE.format(name=re.escape(name)), text, flags=re.MULTILINE))
        if len(found) != 1:
            raise SnapshotFault(f"`InRelease` of {suite} on {day} states {len(found)} sha256 sums for {name}, not 1")
        sums[arch] = found.pop()
    return sums


def _fields(stanza, field):
    return [line[len(field) :] for line in stanza.splitlines() if line.startswith(field)]


def index_packages(archive, suite, day, arch, sha256, fetch):
    """The binary packages of the index of the suite on `day`, which must have the sum `sha256`:
    for each package, its source package and the set of its versions."""
    data = fetch(INDEX_URL.format(archive=archive, day=day, suite=suite, arch=arch))
    if hashlib.sha256(data).hexdigest() != sha256:
        raise SnapshotFault(f"the package index of {suite} for {arch} on {day} does not have the sum that its `InRelease` states")
    try:
        text = lzma.decompress(data).decode("utf-8", "replace")
    except lzma.LZMAError as err:
        raise SnapshotFault(f"the package index of {suite} for {arch} on {day} is not an xz file: {err}") from err
    packages = {}
    for stanza in text.split(STANZA_SEPARATOR):
        package, version, source = (_fields(stanza, field) for field in (PACKAGE_FIELD, VERSION_FIELD, SOURCE_FIELD))
        if not package and not version:
            continue
        if len(package) != 1 or len(version) != 1 or len(source) > 1:
            raise SnapshotFault(f"a stanza of the package index of {suite} for {arch} on {day} does not have one package, one version and at most one source")
        # A stanza names its source package only when the name differs from its own, and adds the
        # version of the source in brackets only when that differs too.
        name = source[0].split(SOURCE_VERSION_SEPARATOR)[0] if source else package[0]
        packages.setdefault(package[0], (name, set()))[1].add(version[0])
    return packages


def changed_sources(old, new):
    """The source packages with a binary package whose versions differ between two indexes:
    {source: (the old versions, the new versions, the names of those binary packages)}."""
    sources = {}
    for package in set(old) | set(new):
        old_versions = old[package][1] if package in old else set()
        new_versions = new[package][1] if package in new else set()
        if old_versions == new_versions:
            continue
        source = (new.get(package) or old[package])[0]
        entry = sources.setdefault(source, (set(), set(), set()))
        entry[0].update(old_versions)
        entry[1].update(new_versions)
        entry[2].add(package)
    return sources


def _versions_text(versions):
    return VERSION_JOIN.join(sorted(versions)) if versions else NO_VERSION


def suite_changes(archive, suite, pin, day, fetch):
    """The changes of one suite between `pin` and `day`, or None when each index has the same sum."""
    old_sums = index_sums(archive, suite, pin, fetch)
    new_sums = index_sums(archive, suite, day, fetch)
    if old_sums == new_sums:
        return None
    rows = {}
    for arch in ARCHES:
        if old_sums[arch] == new_sums[arch]:
            continue
        old = index_packages(archive, suite, pin, arch, old_sums[arch], fetch)
        new = index_packages(archive, suite, day, arch, new_sums[arch], fetch)
        for source, (old_versions, new_versions, packages) in changed_sources(old, new).items():
            # One row for the arches that show the same change of a source package.
            row = rows.setdefault((source, _versions_text(old_versions), _versions_text(new_versions)), ([], set()))
            row[0].append(arch)
            row[1].update(packages)
    sources = [
        {"source": source, "old": old, "new": new, "packages": len(rows[(source, old, new)][1]), "arches": rows[(source, old, new)][0]}
        for source, old, new in sorted(rows, key=lambda key: (key[0], key[1] or "", key[2] or ""))
    ]
    return {"suite": suite, "count": len(sources), "sources": sources}


def assess(pin, now, fetch):
    """The result for the pin at the time `now`: the word, the two days, the reason and the changes."""
    day = new_day(now)
    result = {"result": NOT_NEWER, "pin": pin, "new_day": day, "reason": REASON_NOT_NEWER, "suites": []}
    if _day_time(day) <= _day_time(pin):
        return result
    try:
        archive = archive_without_later_import(day, fetch)
        if archive is not None:
            return {**result, "result": NOT_FINAL, "reason": REASON_NOT_FINAL.format(archive=archive)}
        changes = [suite_changes(archive, suite, pin, day, fetch) for archive, suite in SUITES]
    except Exception as err:  # noqa: BLE001 - a read that fails is "not checked", whatever the fault is
        return {**result, "result": NOT_CHECKED, "reason": f"{type(err).__name__}: {err}"[:FAULT_CHARS]}
    changes = [change for change in changes if change is not None]
    if not changes:
        return {**result, "result": NO_CHANGE, "reason": REASON_NO_CHANGE}
    return {**result, "result": MOVE, "reason": REASON_MOVE, "suites": changes}


def render(result):
    """The report of one result, as Markdown."""
    lines = [
        "## Debian snapshot day",
        "",
        f"- The pin: `{result['pin']}` (`ARG {PIN_ARG}` of `{DOCKERFILE}`).",
        f"- The new day: `{result['new_day']}`.",
        f"- The result: **{result['result']}**: {result['reason']}.",
    ]
    for suite in result["suites"]:
        shown = suite["sources"][:MAX_REPORT_ROWS]
        cut = f", the first {len(shown)} of them below" if len(shown) < suite["count"] else ""
        lines += ["", f"### `{suite['suite']}`: {suite['count']} source package(s) with other versions{cut}", ""]
        if shown:
            lines += ["| Source package | On the pin | On the new day | Binary packages | Arch |", "| --- | --- | --- | --- | --- |"]
        for change in shown:
            old, new = (report.NO_VALUE if version is NO_VERSION else f"`{version}`" for version in (change["old"], change["new"]))
            lines.append(f"| `{change['source']}` | {old} | {new} | {change['packages']} | {', '.join(change['arches'])} |")
    return "\n".join(lines) + "\n"


def main(argv=None, fetch=None, now=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=_HERE.parent)
    parser.add_argument("--json-output", type=Path, help="write the result to this file, as one JSON object")
    args = parser.parse_args(argv)
    fetch = fetch or report.fetch_https
    now = now or datetime.datetime.now(datetime.timezone.utc)

    try:
        pin = read_pin((args.root / DOCKERFILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        print(f"debian snapshot day: cannot read the pin: {err}", file=sys.stderr)
        return 1
    result = assess(pin, now, fetch)
    sys.stdout.write(render(result))
    if args.json_output:
        args.json_output.write_text(json.dumps(result) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
