#!/usr/bin/env python3
"""Report the third-party and build-time pins of images.json that are old.

For each `third-party` and `build-time` entry, the report shows:

- the age of the pin: the days since the last commit that changed its line, and
  whether that is more than the refresh cadence (MAX_AGE_DAYS);
- a newer patch release on the line of the pin (`v1.108.6` -> `v1.108.18`), and
  a newer line (`v1.112.1`), each read from the tag list of the registry;
- for a pin by digest, whether the tag has another digest now.

It is a report and not a gate. It changes no file, and an old pin does not
make it fail. A registry that does not answer, or that answers with something
else than the registry API, does not make it fail either: that pin shows as
"not checked" with the reason. The exit code is 0 unless the script cannot
read the inventory itself. The `first-party` entries are not in the report:
each release builds those images again.

The registry reads are a tag list (GET) and a manifest HEAD, with no login.
They go to the registry itself and not to mirror.gcr.io: the mirror can trail
the registry by days, so it cannot say what is new.

Run: python3 scripts/image_pin_report.py [--root DIR] [--max-age-days N]
"""

from __future__ import annotations

import argparse
import datetime
import html
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

INVENTORY = "images.json"
# The refresh cadence in days: a first value, which the owners of the image
# inventory set. docs/pull-request-workflow.md states the same number ("Refresh
# cadence"); scripts/test_image_pin_report.py holds the two in step.
MAX_AGE_DAYS = 30
REPORTED_ORIGINS = ("third-party", "build-time")
SUMMARY_ENV = "GITHUB_STEP_SUMMARY"
TIMEOUT_SECONDS = 30
SECONDS_PER_DAY = 86400
# A version tag names a patch release when it has this many numbers or more.
PATCH_NUMBER_COUNT = 3
# The page size of a tag list; the registry names the next page in a `Link` header.
TAG_PAGE_SIZE = 1000
# A tag list of more pages than this is a registry that names the same page
# again and again.
MAX_TAG_PAGES = 200
# Docker Hub serves the registry API on another host than the one in a reference.
REGISTRY_HOSTS = {"docker.io": "registry-1.docker.io"}
TAGS_URL = "https://{host}/v2/{path}/tags/list?n={size}"
MANIFEST_URL = "https://{host}/v2/{path}/manifests/{tag}"
MANIFEST_TYPES = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
HEAD = "HEAD"
HTTP_UNAUTHORIZED = 401
AUTH_SCHEME = "Bearer"
CHALLENGE_HEADER = "WWW-Authenticate"
AUTH_HEADER = "Authorization"
ACCEPT_HEADER = "Accept"
LINK_HEADER = "Link"
DIGEST_HEADER = "Docker-Content-Digest"
# The fields of a token challenge that go to the token endpoint.
TOKEN_QUERY_FIELDS = ("service", "scope")
# A version tag: an optional `v`, numbers with dots, and suffixes that start
# with a letter (`-alpine`, `-pg15`). A tag of another form (`nonroot`, `musl`,
# `1.2.3-rc1` beside a pin with no suffix) is not compared.
VERSION_RE = re.compile(r"^(?P<prefix>v?)(?P<numbers>\d+(?:\.\d+)*)(?P<suffix>(?:-[A-Za-z][A-Za-z0-9.]*)*)$")
NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
CHALLENGE_FIELD_RE = re.compile(r'(\w+)="([^"]*)"')
# The line of `git blame --porcelain` that holds the time of the commit.
BLAME_TIME_PREFIX = "committer-time "
NO_VALUE = "—"


class Registry:
    """Anonymous reads of the registry HTTP API. `opener` is the test seam."""

    def __init__(self, opener=urllib.request.urlopen):
        self._open = opener
        # One anonymous token for each repository, used again for each page.
        self._tokens = {}

    def _request(self, repository, url, method="GET", headers=None):
        headers = dict(headers or {})
        if repository in self._tokens:
            headers[AUTH_HEADER] = self._tokens[repository]
        try:
            return self._open(urllib.request.Request(url, method=method, headers=headers), timeout=TIMEOUT_SECONDS)
        except urllib.error.HTTPError as err:
            challenge = err.headers.get(CHALLENGE_HEADER, "")
            if err.code != HTTP_UNAUTHORIZED or not challenge.lower().startswith(AUTH_SCHEME.lower() + " "):
                raise
        # A public repository still asks for a token; the token needs no login.
        # A token that became too old gives the same challenge, and a new one.
        fields = dict(CHALLENGE_FIELD_RE.findall(challenge))
        query = urllib.parse.urlencode({k: fields[k] for k in TOKEN_QUERY_FIELDS if k in fields})
        with self._open(urllib.request.Request(f"{fields['realm']}?{query}"), timeout=TIMEOUT_SECONDS) as resp:
            body = json.load(resp)
        self._tokens[repository] = headers[AUTH_HEADER] = f"{AUTH_SCHEME} {body.get('token') or body.get('access_token')}"
        return self._open(urllib.request.Request(url, method=method, headers=headers), timeout=TIMEOUT_SECONDS)

    @staticmethod
    def _split(repository):
        host, _, path = repository.partition("/")
        return REGISTRY_HOSTS.get(host, host), path

    def tags(self, repository):
        host, path = self._split(repository)
        url = TAGS_URL.format(host=host, path=path, size=TAG_PAGE_SIZE)
        tags = []
        for _ in range(MAX_TAG_PAGES):
            with self._request(repository, url) as resp:
                tags += json.load(resp).get("tags") or []
                match = NEXT_LINK_RE.search(resp.headers.get(LINK_HEADER, ""))
            if not match:
                return tags
            url = urllib.parse.urljoin(url, match.group(1))
        raise ValueError(f"the tag list has more than {MAX_TAG_PAGES} pages")

    def digest(self, repository, tag):
        host, path = self._split(repository)
        url = MANIFEST_URL.format(host=host, path=path, tag=tag)
        with self._request(repository, url, method=HEAD, headers={ACCEPT_HEADER: MANIFEST_TYPES}) as resp:
            digest = resp.headers.get(DIGEST_HEADER)
        if not digest:
            raise ValueError(f"the answer has no {DIGEST_HEADER} header")
        return digest


def _line_number(lines, wanted, start=0):
    """The 1-based number of the first line from `start` that holds `wanted`; None if there is none."""
    return next((n + 1 for n in range(start, len(lines)) if wanted in lines[n]), None)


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
                "repository": image["repository"],
                "tag": tag,
                "digest": digest,
                "source": source,
                "line": line,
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


def assess(pin, age_days, registry, max_age_days):
    """One row of the report. A registry fault goes into the row and never out of this function."""
    row = {
        "name": pin["name"],
        "pin": pin["tag"],
        "digest_pinned": bool(pin["digest"]),
        "age_days": age_days,
        "over_cadence": age_days is not None and age_days > max_age_days,
        "newer_patch": None,
        "newer_line": None,
        # True or False after a read of the digest; None with no digest pin or no read.
        "digest_moved": None,
        "not_checked": [],
    }
    # Each read has its own guard, and it is wide on purpose: the answer of
    # another system (a closed connection, a body of another form, a tag that is
    # no text) must not end the run or hide the other read of this pin.
    if VERSION_RE.match(pin["tag"]):
        try:
            row["newer_patch"], row["newer_line"] = newer_tags(pin["tag"], registry.tags(pin["repository"]))
        except Exception as err:
            row["not_checked"].append(f"tags: {type(err).__name__}: {err}")
    if pin["digest"]:
        try:
            row["digest_moved"] = registry.digest(pin["repository"], pin["tag"]) != pin["digest"]
        except Exception as err:
            row["not_checked"].append(f"digest: {type(err).__name__}: {err}")
    return row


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
    # Age alone asks for no work: a pin with nothing newer upstream is current.
    due = [
        f"`{r['name']}`"
        for r in rows
        if r["over_cadence"] and (r["newer_patch"] or r["newer_line"] or r["digest_moved"])
    ]
    lines = [
        "## Image pin report",
        "",
        f"{len(rows)} third-party and build-time pins of `{INVENTORY}`: {counts}.",
        "",
        f"Due for a refresh (older than {max_age_days} days, with a newer version or digest upstream): "
        f"{', '.join(due) or 'none'}.",
        "",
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
    args = parser.parse_args(argv)
    registry = registry or Registry()
    now = now or datetime.datetime.now(datetime.timezone.utc)

    rows = [
        assess(pin, pin_age_days(args.root, pin, now, run), registry, args.max_age_days)
        for pin in load_pins(args.root)
    ]
    report = render(rows, args.max_age_days)
    sys.stdout.write(report)
    summary = os.environ.get(SUMMARY_ENV)
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
