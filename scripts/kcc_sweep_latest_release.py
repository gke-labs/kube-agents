#!/usr/bin/env python3
"""Re-run the Config Connector instance metadata sweep against the latest Config Connector release.

kube-proxy's and the broker's table of the Config Connector kinds that hold instance metadata
comes from one Config Connector commit's CRDs, recorded in
k8s-api-proxy/pkg/k8sapiproxy/testdata/kcc-instance-metadata.json.
docs/designs/config-connector-node-metadata.md says to re-run the sweep monthly and on every
Config Connector bump. `.github/workflows/kcc-instance-metadata-sweep.yml` runs this script
monthly, so that re-run doesn't depend on someone remembering it.

The script:

1. reads the latest release tag of GoogleCloudPlatform/k8s-config-connector and the commit it
   names, through the public GitHub API;
2. lists `config/crds/resources` at that commit through the git trees API, which returns the
   whole directory (the contents API stops at 1,000 entries);
3. downloads each CRD file at that commit into a temporary directory, from
   raw.githubusercontent.com;
4. runs `hack/kcc-instance-metadata-sweep.py <dir> --check <record>`, with no token in its
   environment.

The sweep prints one line per difference. The job fails only on a line where the release has
something the record doesn't account for: a candidate field, a name or a schema shape of one of
the record's kinds, or another kind of a covered group. Releases are cut from an older line than
the commit a record is usually taken from, so a release can lack kinds the record already has.
The two lines that say so ("shape: ... record has the kind, no CRD defines it" and
"uncovered_kinds: not in the CRDs ...") are counted in the log and fail nothing. The run also
prints whether the release is ahead of, behind or diverged from the record's commit.

The job reads releases only, not Config Connector's main branch: a kind on the main branch
reaches no customer until a release ships it.

With `--report`, a run with differences keeps one tracking issue current. If no open issue
carries the label and the marker, the run opens one. If one is open, the run leaves it alone when
it already holds this release's lines; otherwise it replaces the text, then comments. It never
closes the issue: the pull request that updates the record does. The marker holds the release
tag and a hash of the lines.

The sweep's lines come from upstream CRD text. In the issue they sit in a code fence longer than
any run of backticks in them, with control characters replaced, so they can't end the fence.

Exit codes: 0 when the sweep prints no line the job fails on, 1 when it does, 2 when the
release couldn't be read, the sweep failed (any exit other than 0 or 1, anything on its stderr,
or exit 1 with nothing printed) or the tracking issue couldn't be kept current. Every run that
reads the release prints the tag it swept. The CRD files are read as data and nothing in them
runs.

`--dry-run` prints what `--report` would write and writes nothing: the client then refuses
every request that isn't a GET. A run that writes refuses a ref that isn't main.

Run: GITHUB_TOKEN=... python3 scripts/kcc_sweep_latest_release.py [--report [--dry-run]]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from github_api import CONNECTION_ERRORS, TRANSPORT_ERRORS  # noqa: E402
from github_api import GitHubAPI as BaseGitHubAPI  # noqa: E402
from github_api import log  # noqa: E402

REPO_ROOT = _HERE.parent
SWEEP = REPO_ROOT / "hack" / "kcc-instance-metadata-sweep.py"
RECORD = REPO_ROOT / "k8s-api-proxy" / "pkg" / "k8sapiproxy" / "testdata" / "kcc-instance-metadata.json"
SWEEP_PATH = "hack/kcc-instance-metadata-sweep.py"
RECORD_PATH = "k8s-api-proxy/pkg/k8sapiproxy/testdata/kcc-instance-metadata.json"

SOURCE_REPO = "GoogleCloudPlatform/k8s-config-connector"
CRD_DIR = "config/crds/resources"
RAW_URL = "https://raw.githubusercontent.com/{repo}/{commit}/{dir}/{name}"
# A release tag as Config Connector names them (v1.163.0). Nothing else is accepted.
TAG_RE = re.compile(r"v[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
CRD_SUFFIX = ".yaml"
# A CRD file name of the directory: it goes into a URL path and a local path.
CRD_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,250}\.yaml")
BLOB = "blob"
# Bounds on what one run downloads. The directory held 879 files, 18.7 MB in all, at v1.163.0.
MAX_FILES = 5000
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
DOWNLOAD_WORKERS = 8
DOWNLOAD_TIMEOUT_SECONDS = 60
DOWNLOAD_ATTEMPTS = 3
DOWNLOAD_RETRY_SECONDS = 5
TOO_MANY_REQUESTS = 429
SERVER_ERROR_FLOOR = 500
NOT_FOUND = 404

# The sweep's two lines that say the record has something the release lacks
# (hack/kcc-instance-metadata-sweep.py: covered_shape_drift and main).
RECORD_AHEAD_PREFIX = "uncovered_kinds: not in the CRDs "
RECORD_AHEAD_SHAPE = re.compile(r"shape: [A-Za-z0-9]+\t[a-z0-9.-]+\t-\t-\trecord has the kind, no CRD defines it")
COMPARE_STATUSES = frozenset({"ahead", "behind", "diverged", "identical"})
COMPARE_UNKNOWN = "unknown"
SWEEP_CLEAN = 0
SWEEP_DIFFERENCES = 1
EXIT_CLEAN = 0
EXIT_DIFFERENCES = 1
EXIT_FAILED = 2
SWEEP_TIMEOUT_SECONDS = 600
# What the sweep's environment keeps: it reads files only.
SWEEP_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "PYTHONPATH", "TMPDIR", "SYSTEMROOT")

DEFAULT_REPO = "gke-labs/kube-agents"
REPO_ENV = "GITHUB_REPOSITORY"
REF_ENV = "GITHUB_REF"
TOKEN_ENVS = ("GITHUB_TOKEN", "GH_TOKEN")
MAIN_REF = "refs/heads/main"
USER_AGENT = "kube-agents-kcc-metadata-sweep"
HTTP_GET = "GET"
UNPROCESSABLE = 422

LABEL = "kcc:metadata-sweep"
LABEL_COLOR = "c5def5"
LABEL_DESCRIPTION = "The Config Connector instance metadata sweep reports differences"
EXTRA_LABELS = ("needs-triage",)
MARKER = "<!-- kcc-metadata-sweep tag={tag} output={digest} -->"
MARKER_RE = re.compile(r"^<!-- kcc-metadata-sweep tag=(v[0-9.]+) output=([0-9a-f]{16}) -->[ \t\r]*$", re.MULTILINE)
DIGEST_CHARS = 16
# GitHub refuses an issue body or comment over 65,536 characters; the lines are cut well below.
MAX_OUTPUT_CHARS = 50000
MAX_LINE_CHARS = 2000
MIN_FENCE = 3
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
BACKTICK_RUN = re.compile(r"`+")
ISSUE_TITLE = "Config Connector {tag}: the instance metadata sweep reports differences"
OPEN = "open"
UPDATE = "update"
NOTHING = "nothing"


class ReleaseError(Exception):
    """The release, its CRD listing, one of its files or the record couldn't be read as expected."""


class GitHubAPI(BaseGitHubAPI):
    """The shared client; in a dry run it refuses every request that isn't a GET."""

    def __init__(self, repo: str, token: str, dry_run: bool = False, **kwargs):
        super().__init__(repo, token, user_agent=USER_AGENT, **kwargs)
        self.dry_run = dry_run

    def request(self, method: str, path: str, payload=None, tolerate=()):
        if self.dry_run and method != HTTP_GET:
            raise RuntimeError(f"dry run: refused {method} {path}")
        return super().request(method, path, payload, tolerate)


def latest_release(api: GitHubAPI) -> tuple[str, str]:
    """The latest release tag of Config Connector and the commit it names."""
    release = api.get(f"/repos/{SOURCE_REPO}/releases/latest")
    tag = release.get("tag_name") if isinstance(release, dict) else None
    if not isinstance(tag, str) or not TAG_RE.fullmatch(tag):
        raise ReleaseError(f"the latest release's tag isn't a release tag: {tag!r}")
    commit = api.get(f"/repos/{SOURCE_REPO}/commits/{tag}")
    sha = commit.get("sha") if isinstance(commit, dict) else None
    if not isinstance(sha, str) or not COMMIT_RE.fullmatch(sha):
        raise ReleaseError(f"release {tag} names no commit")
    return tag, sha


def crd_names(api: GitHubAPI, commit: str) -> list[str]:
    """The CRD file names of the directory at commit, through the git trees API."""
    tree_ish = urllib.parse.quote(f"{commit}:{CRD_DIR}", safe="")
    tree = api.get(f"/repos/{SOURCE_REPO}/git/trees/{tree_ish}")
    if not isinstance(tree, dict) or not isinstance(tree.get("tree"), list):
        raise ReleaseError(f"{CRD_DIR} at {commit} isn't a directory")
    if tree.get("truncated"):
        raise ReleaseError(f"the listing of {CRD_DIR} at {commit} is truncated")
    names = []
    for entry in tree["tree"]:
        if not isinstance(entry, dict) or entry.get("type") != BLOB:
            continue
        name = entry.get("path")
        if not isinstance(name, str) or not name.endswith(CRD_SUFFIX):
            continue
        if not CRD_NAME_RE.fullmatch(name):
            raise ReleaseError(f"unexpected CRD file name in {CRD_DIR} at {commit}: {name!r}")
        names.append(name)
    if not names:
        raise ReleaseError(f"no CRD files in {CRD_DIR} at {commit}")
    if len(names) > MAX_FILES:
        raise ReleaseError(f"{len(names)} files in {CRD_DIR} at {commit}, more than {MAX_FILES}")
    return sorted(names)


def fetch(url: str, sleep=time.sleep) -> bytes:
    """One file, with bounded retries on a connection error, a server error or a 429."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    last: Exception | None = None
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        if attempt > 1:
            sleep(DOWNLOAD_RETRY_SECONDS * (attempt - 1))
        try:
            with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
                body = response.read(MAX_FILE_BYTES + 1)
        except urllib.error.HTTPError as error:
            if error.code != TOO_MANY_REQUESTS and error.code < SERVER_ERROR_FLOOR:
                raise ReleaseError(f"{url}: HTTP {error.code}") from error
            last = error
            continue
        except CONNECTION_ERRORS as error:
            last = error
            continue
        if len(body) > MAX_FILE_BYTES:
            raise ReleaseError(f"{url} is larger than {MAX_FILE_BYTES} bytes")
        return body
    raise ReleaseError(f"{url}: {last}")


def download(commit: str, names: list[str], into: Path, fetcher=fetch) -> int:
    """Write each CRD file at commit under into, as it arrives; returns the bytes written."""
    total = 0
    lock = threading.Lock()

    def one(name: str) -> None:
        nonlocal total
        body = fetcher(RAW_URL.format(repo=SOURCE_REPO, commit=commit, dir=CRD_DIR, name=name))
        with lock:
            total += len(body)
            if total > MAX_TOTAL_BYTES:
                raise ReleaseError(f"the CRD files at {commit} are larger than {MAX_TOTAL_BYTES} bytes in all")
        (into / name).write_bytes(body)

    with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
        for _ in pool.map(one, names):
            pass
    return total


def sweep_env() -> dict[str, str]:
    return {name: os.environ[name] for name in SWEEP_ENV_KEEP if name in os.environ}


def run_sweep(crd_dir: Path, record: Path = RECORD, sweep: Path = SWEEP) -> tuple[int, str, str]:
    """The sweep's exit code, stdout and stderr."""
    done = subprocess.run(
        [sys.executable, str(sweep), str(crd_dir), "--check", str(record)],
        capture_output=True,
        text=True,
        timeout=SWEEP_TIMEOUT_SECONDS,
        check=False,
        env=sweep_env(),
    )
    return done.returncode, done.stdout, done.stderr


def is_record_ahead(line: str) -> bool:
    return line.startswith(RECORD_AHEAD_PREFIX) or RECORD_AHEAD_SHAPE.fullmatch(line) is not None


def split_lines(output: str) -> tuple[list[str], list[str]]:
    """The sweep's lines the job fails on, and the lines that say the record is ahead of the release."""
    failing, record_ahead = [], []
    for line in output.splitlines():
        if line.strip():
            (record_ahead if is_record_ahead(line) else failing).append(line)
    return failing, record_ahead


def record_commit(record: Path = RECORD) -> str:
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ReleaseError(f"{RECORD_PATH} can't be read: {error}") from error
    sha = data.get("kcc_commit") if isinstance(data, dict) else None
    if not isinstance(sha, str) or not COMMIT_RE.fullmatch(sha):
        raise ReleaseError(f"{RECORD_PATH} names no kcc_commit")
    return sha


def compare_status(api: GitHubAPI, base: str, head: str) -> str:
    """Whether the release commit (head) is ahead of, behind or diverged from the record's (base).

    Informational: an answer GitHub can't give (a commit it doesn't have) reads as unknown."""
    answer = api.get(f"/repos/{SOURCE_REPO}/compare/{base}...{head}", tolerate=(NOT_FOUND, UNPROCESSABLE))
    status = answer.get("status") if isinstance(answer, dict) else None
    return status if status in COMPARE_STATUSES else COMPARE_UNKNOWN


def digest(output: str) -> str:
    return hashlib.sha256(output.encode("utf-8")).hexdigest()[:DIGEST_CHARS]


def clipped(output: str) -> str:
    """The lines, each cut to MAX_LINE_CHARS with control characters replaced, cut to MAX_OUTPUT_CHARS."""
    lines, size = [], 0
    all_lines = output.splitlines()
    for line in all_lines:
        line = CONTROL_CHARS.sub("?", line)
        if len(line) > MAX_LINE_CHARS:
            line = line[:MAX_LINE_CHARS] + " ..."
        if size + len(line) + 1 > MAX_OUTPUT_CHARS:
            break
        lines.append(line)
        size += len(line) + 1
    if len(lines) < len(all_lines):
        lines.append(f"... and {len(all_lines) - len(lines)} more lines; run the sweep locally for all of them")
    return "\n".join(lines)


def fenced(output: str) -> str:
    """The lines in a code fence that no run of backticks in them can end."""
    text = clipped(output)
    longest = max((len(run) for run in BACKTICK_RUN.findall(text)), default=0)
    fence = "`" * max(MIN_FENCE, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def issue_body(tag: str, commit: str, output: str, run_url: str, status: str = COMPARE_UNKNOWN) -> str:
    return "\n".join(
        [
            f"The Config Connector instance metadata sweep (`{SWEEP_PATH} --check {RECORD_PATH}`) "
            f"reports differences against Config Connector {tag} (commit `{commit}`). "
            f"Against the record's commit, the release is: {status}.",
            "",
            fenced(output),
            "",
            f"Judge each line as the docstring of `{SWEEP_PATH}` says, update the kinds table and the record, "
            "and close this issue from that pull request. Lines that only say the record has a kind this "
            "release lacks are left out.",
            "",
            f"Run: {run_url}",
            "",
            MARKER.format(tag=tag, digest=digest(output)),
        ]
    )


def comment_body(tag: str, run_url: str) -> str:
    return f"The sweep's lines changed, against Config Connector {tag}; the text above now holds them. Run: {run_url}"


def plan(open_issues: list[dict], tag: str, output: str) -> tuple[str, dict | None]:
    """What a run with differences does: open an issue, update the open one, or nothing."""
    ours = [issue for issue in open_issues if "pull_request" not in issue and MARKER_RE.search(issue.get("body") or "")]
    if len(ours) > 1:
        numbers = ", ".join(f"#{issue['number']}" for issue in ours)
        raise RuntimeError(f"more than one open issue carries the sweep's marker ({numbers}); close all but one")
    if not ours:
        return OPEN, None
    match = MARKER_RE.search(ours[0].get("body") or "")
    if match and match.group(1) == tag and match.group(2) == digest(output):
        return NOTHING, ours[0]
    return UPDATE, ours[0]


def report(api: GitHubAPI, repo: str, tag: str, commit: str, output: str, run_url: str, status: str = COMPARE_UNKNOWN) -> str:
    """Keep the tracking issue current with a run's lines; returns the action taken."""
    open_issues = api.get_all(f"/repos/{repo}/issues?state=open&labels={urllib.parse.quote(LABEL)}")
    action, issue = plan(open_issues, tag, output)
    body = issue_body(tag, commit, output, run_url, status)
    if action == NOTHING:
        log(f"#{issue['number']} already holds these lines against {tag}")
        return action
    if api.dry_run:
        target = "a new issue" if issue is None else f"#{issue['number']}"
        log(f"dry run: would {action} {target}:\n{body}")
        return action
    if action == OPEN:
        api.post(
            f"/repos/{repo}/labels",
            {"name": LABEL, "color": LABEL_COLOR, "description": LABEL_DESCRIPTION},
            tolerate=(UNPROCESSABLE,),
        )
        made = api.post(
            f"/repos/{repo}/issues",
            {"title": ISSUE_TITLE.format(tag=tag), "body": body, "labels": [LABEL, *EXTRA_LABELS]},
        )
        log(f"opened #{made['number']}")
        return action
    number = issue["number"]
    # The text first: once it holds the new marker, a later run that finds it does nothing, so a
    # comment that fails here is never posted twice.
    api.patch(f"/repos/{repo}/issues/{number}", {"title": ISSUE_TITLE.format(tag=tag), "body": body})
    api.post(f"/repos/{repo}/issues/{number}/comments", {"body": comment_body(tag, run_url)})
    log(f"replaced the text of #{number} and commented")
    return action


def token() -> str | None:
    for name in TOKEN_ENVS:
        value = os.environ.get(name)
        if value:
            return value
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--report", action="store_true", help="keep the tracking issue current")
    parser.add_argument("--dry-run", action="store_true", help="print what --report would write; write nothing")
    args = parser.parse_args(argv)
    repo = os.environ.get(REPO_ENV) or DEFAULT_REPO
    if args.report and not args.dry_run and os.environ.get(REF_ENV) != MAIN_REF:
        log(f"refusing to write from {os.environ.get(REF_ENV)!r}: only {MAIN_REF} writes")
        return EXIT_FAILED
    secret = token()
    if not secret:
        log(f"set one of {', '.join(TOKEN_ENVS)}: the GitHub API is read with a token")
        return EXIT_FAILED
    api = GitHubAPI(repo, secret, dry_run=args.dry_run)
    try:
        tag, commit = latest_release(api)
        print(f"Config Connector release swept: {tag} ({commit})")
        status = compare_status(api, record_commit(), commit)
        print(f"Against the record's commit, the release is: {status}")
        names = crd_names(api, commit)
        with tempfile.TemporaryDirectory(prefix="kcc-crds-") as scratch:
            size = download(commit, names, Path(scratch))
            log(f"{len(names)} CRD files, {size} bytes")
            code, stdout, stderr = run_sweep(Path(scratch))
    except (ReleaseError, *TRANSPORT_ERRORS) as error:
        log(f"couldn't read the latest Config Connector release: {error}")
        return EXIT_FAILED
    if stderr.strip() or code not in (SWEEP_CLEAN, SWEEP_DIFFERENCES) or (code == SWEEP_DIFFERENCES and not stdout.strip()):
        log(f"the sweep failed (exit {code}):\n{stderr.strip()}")
        return EXIT_FAILED
    failing, record_ahead = split_lines(stdout)
    print(f"Lines that say the record has a kind this release lacks: {len(record_ahead)}")
    if not failing:
        print(f"The record accounts for everything Config Connector {tag} ships.")
        return EXIT_CLEAN
    output = "\n".join(failing)
    print(output)
    if args.report:
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        run_id = os.environ.get("GITHUB_RUN_ID", "")
        run_url = f"{server}/{repo}/actions/runs/{run_id}" if run_id else "(local run)"
        try:
            report(api, repo, tag, commit, output, run_url, status)
        except (RuntimeError, *TRANSPORT_ERRORS) as error:
            log(f"couldn't keep the tracking issue current: {error}")
            return EXIT_FAILED
    return EXIT_DIFFERENCES


if __name__ == "__main__":
    sys.exit(main())
