#!/usr/bin/env python3
"""Keep one tracking issue current with the image pins that are due for a refresh.

`scripts/image_pin_report.py` reads the registries and names the pins of images.json that
are due: older than the refresh cadence, with a newer version or digest upstream, or at
any age a `build-time` pin whose tag has another digest. This
script gets that list from the report job and makes one issue agree with it:

    pins that are due   tracking issue   action
    one or more         none             open the issue
    one or more         open             replace the text; comment when a pin is new in the list
    one or more         closed           comment, open the issue again, replace the text
    none                open             comment, then close as completed
    none                closed or none   nothing

The report cannot say whether some pins are due: a pin that is older than the cadence and
whose registry read failed or whose pin is a platform digest, a `build-time` pin by digest
whose digest the report could not compare (the read failed, or the pin is a platform
digest), and a pin whose age git did not give. Such a pin is in the
text as "not checked". Alone it opens no issue, and it keeps an open issue open: the
report cannot say that the pin is current.

The identity of the tracking issue is a label and a hidden marker on the last line of its
text. The marker also holds the names of the pins that are due, so the next run knows
which pin is new. While the issue is open, the script replaces the whole text in each
run; a person writes in comments. The request that opens the issue is sent one time only:
after a server error or a lost answer the run stops, and the next run reads the issues. If
two issues with the marker are open, the run names them and fails until a person closes
one.

The data comes from another job, so the script checks it before use. Each value has the
type and the form that the report writes. Each name and pin is one of this checkout, and
the sum over the pins is the sum that the report made, so data of a tree with other pins
writes nothing. The data also holds the time of the report: data that is older than
DATA_MAX_AGE_HOURS writes nothing, so a second attempt of only the job that writes, days
after the report, cannot put old registry reads into the issue.

`.github/workflows/image-pin-report.yml` runs it. `--dry-run` prints the action and writes
nothing: in a dry run the client refuses each request that is not a GET. A run that writes
refuses a ref that is not main.

Run: GITHUB_TOKEN=... IMAGE_PIN_TRACKING_DATA=... python3 scripts/image_pin_tracking.py --dry-run
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import image_pin_report as report  # noqa: E402
from github_api import CONNECTION_ERRORS, SERVER_ERROR_FLOOR, TRANSPORT_ERRORS  # noqa: E402
from github_api import GitHubAPI as BaseGitHubAPI  # noqa: E402
from github_api import log  # noqa: E402

DEFAULT_REPO = "gke-labs/kube-agents"
REPO_ENV = "GITHUB_REPOSITORY"
REF_ENV = "GITHUB_REF"
TOKEN_ENVS = ("GITHUB_TOKEN", "GH_TOKEN")
# The data of the report job: the step output `tracking` of image_pin_report.py.
DATA_ENV = "IMAGE_PIN_TRACKING_DATA"
MAIN_BRANCH = "main"
MAIN_REF = f"refs/heads/{MAIN_BRANCH}"
SITE_ROOT = "https://github.com"
FILE_URL = SITE_ROOT + "/{repo}/blob/" + MAIN_BRANCH + "/{path}"
USER_AGENT = "kube-agents-image-pin-tracking"
WORKFLOW_PATH = ".github/workflows/image-pin-report.yml"
RUNS_URL = SITE_ROOT + "/{repo}/actions/workflows/image-pin-report.yml"
REFRESH_DOC = "docs/pull-request-workflow.md"

LABEL = "images:pin-refresh"
LABEL_COLOR = "0e8a16"
LABEL_DESCRIPTION = "Image pins of images.json are due for a refresh"
# needs-human: the owners of the image inventory do a refresh, and agents skip an issue with this label.
# priority:p3: without a priority label, the daily triage sweep adds needs-triage.
EXTRA_LABELS = ("needs-human", "priority:p3")

# The assignee is the primary owner of this area in docs/ownership.md.
OWNERSHIP_FILE = ("docs", "ownership.md")
OWNERSHIP_AREA = "Container images and runtime assets"
OWNERSHIP_AREA_CELL = 1
OWNERSHIP_PRIMARY_CELL = 3
# What docs/ownership.md writes in the Primary cell of an area that has no owner yet. It has the form of a login.
OWNERSHIP_NO_OWNER = "unowned"
TABLE_CELL_SEPARATOR = "|"
LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")

# The name of an image in the marker. The test file holds that each reported name of images.json has this form.
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
NAME_SEPARATOR = ","
MARKER = "<!-- image-pin-tracking due={names} -->"
# A body that a client saved with CRLF line ends has `\r` before the line end.
MARKER_RE = re.compile(r"^<!-- image-pin-tracking due=([A-Za-z0-9._,-]*) -->[ \t\r]*$", re.MULTILINE)

ISSUE_OPEN = "open"
ISSUE_CLOSED = "closed"
ISSUE_STATE_ALL = "all"
CLOSE_COMPLETED = "completed"
PULL_REQUEST_KEY = "pull_request"
HTTP_GET = "GET"
# GitHub answers 422 for a label that exists, and for an assignee that it refuses.
UNPROCESSABLE = 422

OPEN = "open"
UPDATE = "update"
REOPEN = "reopen"
CLOSE = "close"
NONE = "none"
DOUBLE = "double"

EXIT_OK = 0
EXIT_FAILURE = 1
NO_ASSIGNEE = "none"
NO_VALUE = "—"
# The age cell of a due pin whose age git did not give.
NO_AGE = "not known"
DATE_FORMAT = "%Y-%m-%d"
# The keys of one pin in the data, as image_pin_report.tracking_data writes them.
PIN_KEYS = ("name", "pin", "age_days", "newer_patch", "newer_line", "digest_moved", "not_checked")
DATA_KEYS = ("made_at", "max_age_days", "pins_sha256", "pins")
# The report job has a limit of 60 minutes, and the job that writes starts behind it. Data
# that is older than this is of an earlier report: a second attempt of this job alone.
DATA_MAX_AGE_HOURS = 6
# How far the clock of the report job can be ahead of the clock of this job.
DATA_CLOCK_SKEW_MINUTES = 5
# The most characters of a tag (the limit of a registry) and the most days of an age in the data.
TAG_MAX_CHARS = 128
AGE_MAX_DAYS = 36500
NEW_DIGEST = "**new digest**"
NO_PIN_DUE = "No pin is due in this run."

TITLE = "images: refresh the pins of images.json that are due"
BODY = """\
The weekly image pin report finds pins of `images.json` that are due for a refresh: older than {max_age_days} days, with a newer version or digest upstream, or at any age a {at_once} pin whose tag has a new digest.

{table}
{release_tags}{not_checked}
## Steps

The refresh cadence and the steps of a refresh are in [`{refresh_doc}`]({refresh_doc_url}) (Image pins). The report of each week, with each pin, is the job summary of a run of [`image-pin-report.yml`]({runs_url}).

## Done when

- The report finds no pin that is due: each pin above moved, or upstream has nothing newer for it.

Do not close this issue by hand. The workflow closes it when the report finds no pin that is due and none that is not checked. If a person closes it while a pin is due, the workflow opens it again.
Write in comments only: the workflow replaces this text in each run. This text is the state of {date}.

The workflow [`image-pin-report.yml`]({workflow_url}) opens, updates and closes this issue.

{marker}
"""
TABLE_HEAD = (
    "| Image | Pin | Age in days | Newer patch | Newer line | Digest of the tag |",
    "| --- | --- | --- | --- | --- | --- |",
)
NOT_CHECKED = (
    "\nNot checked in this run: {names}. For each, the pin is older than {max_age_days} days and a registry read failed "
    "or the pin is a platform digest, the report could not compare the digest of a {at_once} pin, or git gave no age. "
    "The report cannot say whether these pins are due, so the issue "
    "stays open while one is in this line.\n"
)
NEW_COMMENT = "The report of {date} adds to the pins that are due: {names}."
REOPEN_COMMENT = "The report of {date} finds pins that are due: {names}. The workflow opens this issue again."
CLOSE_COMMENT = (
    "The report of {date} finds no pin that is due. The workflow closes this issue as completed, "
    "and opens it again when a pin is due."
)


class DryRunWrite(RuntimeError):
    """A dry run tried a request that is not a GET."""


class BadData(ValueError):
    """The data of the report job is not what this checkout expects."""


class Unanswered(Exception):
    """A request got a server error or no answer, so GitHub possibly did it. `cause` is the error."""

    def __init__(self, cause):
        super().__init__(str(cause))
        self.cause = cause


class GitHubAPI(BaseGitHubAPI):
    def __init__(self, repo, token, dry_run=False, opener=urllib.request.urlopen, sleep=None):
        extra = {} if sleep is None else {"sleep": sleep}
        super().__init__(repo=repo, token=token, user_agent=USER_AGENT, opener=self._open, **extra)
        self.dry_run = dry_run
        self._send = opener
        self._no_resend = False

    def _open(self, request):
        """Send one request and read its body inside the `_no_resend` guard.

        While `_no_resend` is set, a server error or a lost answer (at `urlopen`
        or during `response.read()`) ends the request: the shared client does
        not send it again by itself."""
        try:
            with self._send(request) as response:
                raw = response.read()
            return contextlib.nullcontext(io.BytesIO(raw))
        except urllib.error.HTTPError as error:
            if self._no_resend and error.code >= SERVER_ERROR_FLOOR:
                raise Unanswered(error) from error
            raise
        except CONNECTION_ERRORS as error:
            if self._no_resend:
                raise Unanswered(error) from error
            raise

    def request(self, method, path, payload=None, tolerate=()):
        if self.dry_run and method != HTTP_GET:
            raise DryRunWrite(f"a dry run does not send {method} {path}")
        return super().request(method, path, payload, tolerate=tolerate)

    def labelled_issues(self):
        """Each issue with the label, open and closed, on all pages. The list endpoint also
        returns pull requests; they are not tracking issues."""
        query = urllib.parse.urlencode({"labels": LABEL, "state": ISSUE_STATE_ALL})
        return [issue for issue in self.get_all(f"/repos/{self.repo}/issues?{query}") if PULL_REQUEST_KEY not in issue]

    def ensure_label(self):
        self.post(
            f"/repos/{self.repo}/labels",
            {"name": LABEL, "color": LABEL_COLOR, "description": LABEL_DESCRIPTION},
            tolerate=(UNPROCESSABLE,),
        )

    def create_issue(self, title, body, assignee):
        """Open the tracking issue. If GitHub refuses the assignee, the issue has none.

        After a server error or a lost answer, GitHub possibly made the issue, and a second
        request can open a second issue. So this request is sent one time only: the error
        ends the run, and the next run reads the issues. A rate limit is different: GitHub
        did nothing, and the shared client sends the request again.
        """
        path = f"/repos/{self.repo}/issues"
        payload = {"title": title, "body": body, "labels": [LABEL, *EXTRA_LABELS]}
        self._no_resend = True
        try:
            if assignee:
                try:
                    return self.post(path, {**payload, "assignees": [assignee]})
                except urllib.error.HTTPError as error:
                    if error.code != UNPROCESSABLE:
                        raise
                    log(f"GitHub refused the issue with the assignee {assignee}; the script sends it with no assignee")
            return self.post(path, payload)
        except Unanswered as error:
            raise error.cause from None
        finally:
            self._no_resend = False

    def comment(self, number, body):
        return self.post(f"/repos/{self.repo}/issues/{number}/comments", {"body": body})

    def set_body(self, number, body):
        return self.patch(f"/repos/{self.repo}/issues/{number}", {"body": body})

    def set_state(self, number, state, reason=None):
        fields = {"state": state}
        if reason:
            fields["state_reason"] = reason
        return self.patch(f"/repos/{self.repo}/issues/{number}", fields)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _made_at(value):
    """The time of the report in the data, or None if the value does not have its form."""
    if not isinstance(value, str):
        return None
    try:
        made = datetime.datetime.strptime(value, report.TRACKING_TIME_FORMAT)
    except ValueError:
        return None
    return made.replace(tzinfo=datetime.timezone.utc)


def _is_tag(value):
    return isinstance(value, str) and len(value) <= TAG_MAX_CHARS and report.VERSION_RE.fullmatch(value) is not None


def read_data(text, pins, now):
    """(max_age_days, the pins that are due, the pins that are not checked), each list by name.

    `pins` is `image_pin_report.load_pins` of this checkout. The data crossed a job border,
    so each value has the type and the form that the report writes, each name and pin is
    one of `pins`, the sum over the pins is the sum of this checkout, and the report is not
    older than DATA_MAX_AGE_HOURS. BadData if not.
    """
    try:
        data = json.loads(text)
    except ValueError as error:
        raise BadData(f"the data is not JSON ({error})") from error
    if not isinstance(data, dict) or sorted(data) != sorted(DATA_KEYS):
        raise BadData(f"the data does not have the keys {', '.join(DATA_KEYS)}")
    max_age_days, rows, made = data["max_age_days"], data["pins"], _made_at(data["made_at"])
    if not _is_int(max_age_days) or not 1 <= max_age_days <= AGE_MAX_DAYS or not isinstance(rows, list):
        raise BadData("max_age_days is not a number of days, or pins is not a list")
    if made is None:
        raise BadData("made_at is not the time of a report")
    age = now - made
    if age > datetime.timedelta(hours=DATA_MAX_AGE_HOURS) or age < -datetime.timedelta(minutes=DATA_CLOCK_SKEW_MINUTES):
        raise BadData(
            f"the report is of {data['made_at']}: it is older than {DATA_MAX_AGE_HOURS} hours, or its time is "
            "ahead of this job. This is a second attempt of this job alone, with the data of an earlier report. "
            "Start a new run"
        )
    if data["pins_sha256"] != report.pins_sha256(pins):
        raise BadData(
            f"the pins of this checkout are not the pins that the report read: {report.INVENTORY} changed "
            "between the two jobs, or the report read another tree. Start a new run"
        )
    tag_of = {pin["name"]: pin["tag"] for pin in pins}
    origin_of = {pin["name"]: pin["origin"] for pin in pins}
    due, not_checked, seen = [], [], set()
    for row in rows:
        if not isinstance(row, dict) or sorted(row) != sorted(PIN_KEYS):
            raise BadData(f"a pin does not have the keys {', '.join(PIN_KEYS)}")
        name = row["name"]
        # `name not in tag_of` first: a name of no image has no pin to compare, and the name of the data is
        # in no text of this script before it is a name of this checkout.
        if not isinstance(name, str) or name not in tag_of or tag_of[name] != row["pin"] or name in seen:
            raise BadData("a pin of the data is not a pin of this checkout, or it is there two times")
        if not NAME_RE.fullmatch(name):
            # The next run could not read this name back from the marker, and would open a second issue.
            raise BadData(f"the name `{name}` of {report.INVENTORY} cannot be in the marker of the issue")
        seen.add(name)
        newer, moved, age_days = [row["newer_patch"], row["newer_line"]], row["digest_moved"], row["age_days"]
        if not all(tag is None or _is_tag(tag) for tag in newer):
            raise BadData(f"{name}: a newer tag does not have the form of a version tag")
        if not (moved is None or isinstance(moved, bool)) or not isinstance(row["not_checked"], bool):
            raise BadData(f"{name}: digest_moved or not_checked is not a flag")
        # The origin is the one of this checkout, not a value of the data. A pin of such an origin
        # is in the data at any age: due for a new digest, or not checked for a digest that the report could not compare.
        at_once = report.due_at_once(origin_of[name])
        # Inside the cadence the report writes two forms only: due (a new digest, checked) and not
        # checked (the digest read failed, or the pin is a platform digest).
        young_form = (moved is True and not row["not_checked"]) or (moved is None and row["not_checked"])
        min_age_days = 0 if at_once and young_form else max_age_days + 1
        if not (age_days is None or (_is_int(age_days) and min_age_days <= age_days <= AGE_MAX_DAYS)):
            raise BadData(f"{name}: the age is not more than the cadence of {max_age_days} days")
        # Due: an age above the cadence and something newer upstream, or a new digest on a pin
        # that is due at once. Each other pin of the data must be one of which the report
        # cannot say (`not_checked`).
        newer_upstream = age_days is not None and (any(newer) or moved is True)
        if (newer_upstream or (at_once and moved is True)) and not row["not_checked"]:
            due.append(row)
        elif row["not_checked"]:
            not_checked.append(row)
        else:
            raise BadData(f"{name}: the pin is not due and not unchecked")
    by_name = lambda row: row["name"]  # noqa: E731
    return max_age_days, sorted(due, key=by_name), sorted(not_checked, key=by_name)


def marker_names(body):
    """The names in the marker of an issue text. None if the text has no marker."""
    found = MARKER_RE.findall(body or "")
    if not found:
        return None
    return [name for name in found[-1].split(NAME_SEPARATOR) if name]


def tracking_issues(api, notes):
    """Each issue with the label and the marker, the oldest first."""
    issues = []
    for issue in api.labelled_issues():
        if marker_names(issue.get("body")) is None:
            notes.append(f"#{issue['number']} has the label {LABEL} and no marker; not read")
        else:
            issues.append(issue)
    return sorted(issues, key=lambda issue: issue["number"])


def decide(due, not_checked, issues):
    """(the action, its issue). For DOUBLE the second value is the list of the open issues.

    Only a pin that is due opens the issue or opens it again. A pin that is not checked
    keeps an open issue open."""
    open_issues = [issue for issue in issues if issue["state"] == ISSUE_OPEN]
    if len(open_issues) > 1:
        return DOUBLE, open_issues
    if open_issues:
        return (UPDATE if due or not_checked else CLOSE), open_issues[0]
    if not due:
        return NONE, None
    # The newest closed issue opens again, so that the repository keeps one issue for the subject.
    return (REOPEN, issues[-1]) if issues else (OPEN, None)


def _code(value):
    return f"`{value}`" if value else NO_VALUE


def _names(rows):
    return ", ".join(f"`{row['name']}`" for row in rows)


def render_body(repo, max_age_days, due, not_checked, now):
    rows = list(TABLE_HEAD)
    for row in due:
        digest = NEW_DIGEST if row["digest_moved"] else NO_VALUE
        age = NO_AGE if row["age_days"] is None else str(row["age_days"])
        cells = [_code(row["name"]), _code(row["pin"]), age, _code(row["newer_patch"]), _code(row["newer_line"]), digest]
        rows.append("| " + " | ".join(cells) + " |")
    table = "\n".join(rows) if due else NO_PIN_DUE
    return BODY.format(
        max_age_days=max_age_days,
        at_once=report.DUE_AT_ONCE_TEXT,
        table=table,
        # `pin` is the tag of this checkout: read_data refuses a row with another one.
        release_tags="".join(
            f"\n{line}\n" if line else ""
            for line in report.release_tag_lines(
                _code(row["name"]) for row in due if row["digest_moved"] and report.is_release_tag(row["pin"])
            )
        ),
        not_checked=(
            NOT_CHECKED.format(names=_names(not_checked), max_age_days=max_age_days, at_once=report.DUE_AT_ONCE_TEXT)
            if not_checked
            else ""
        ),
        refresh_doc=REFRESH_DOC,
        refresh_doc_url=FILE_URL.format(repo=repo, path=REFRESH_DOC),
        runs_url=RUNS_URL.format(repo=repo),
        workflow_url=FILE_URL.format(repo=repo, path=WORKFLOW_PATH),
        date=now.strftime(DATE_FORMAT),
        # The names of the due pins only: a pin that goes from "not checked" to due is new, and gets its comment.
        marker=MARKER.format(names=NAME_SEPARATOR.join(row["name"] for row in due)),
    )


def area_owner(root):
    """The primary owner of the image area in docs/ownership.md. None if the row has no one login or no owner yet."""
    table = root.joinpath(*OWNERSHIP_FILE)
    if not table.is_file():
        return None
    for line in table.read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in line.split(TABLE_CELL_SEPARATOR)]
        if len(cells) > OWNERSHIP_PRIMARY_CELL and cells[OWNERSHIP_AREA_CELL] == OWNERSHIP_AREA:
            primary = cells[OWNERSHIP_PRIMARY_CELL]
            return primary if primary != OWNERSHIP_NO_OWNER and LOGIN_RE.fullmatch(primary) else None
    return None


def describe(action, issue, due, not_checked, assignee):
    counts = f"{len(due)} due, {len(not_checked)} not checked"
    if action == OPEN:
        return f"open     the tracking issue ({counts}, assignee {assignee or NO_ASSIGNEE})"
    if action == UPDATE:
        return f"update   #{issue['number']} ({counts})"
    if action == REOPEN:
        return f"reopen   #{issue['number']} ({counts})"
    if action == CLOSE:
        return f"close    #{issue['number']} (no pin is due)"
    return f"nothing  (no pin is due, and no tracking issue is open; {counts})"


def apply(api, action, issue, body, due, now, assignee):
    """Do the action. A comment goes before the change of the issue: a comment that fails
    after the change is never sent again, because the next run finds the issue correct."""
    date = now.strftime(DATE_FORMAT)
    if action == NONE:
        return
    if action == OPEN:
        api.ensure_label()
        api.create_issue(TITLE, body, assignee)
        return
    number = issue["number"]
    if action == UPDATE:
        known = set(marker_names(issue.get("body")) or [])
        new = [row for row in due if row["name"] not in known]
        if new:
            api.comment(number, NEW_COMMENT.format(date=date, names=_names(new)))
        if body != issue.get("body"):
            api.set_body(number, body)
    elif action == REOPEN:
        api.comment(number, REOPEN_COMMENT.format(date=date, names=_names(due)))
        api.set_state(number, ISSUE_OPEN)
        api.set_body(number, body)
    elif action == CLOSE:
        api.comment(number, CLOSE_COMMENT.format(date=date))
        api.set_state(number, ISSUE_CLOSED, CLOSE_COMPLETED)


def track(api, repo, root, data_text, now, dry_run):
    """Read the data and the issues, print the action, and do it. Returns the exit code."""
    max_age_days, due, not_checked = read_data(data_text, report.load_pins(root), now)
    notes = []
    issues = tracking_issues(api, notes)
    for note in notes:
        print(f"note     {note}")
    action, issue = decide(due, not_checked, issues)
    if action == DOUBLE:
        numbers = " and ".join(f"#{each['number']}" for each in issue)
        log(f"{numbers} are open with the marker; close all but one by hand. Nothing written.")
        return EXIT_FAILURE
    assignee = area_owner(root) if action == OPEN else None
    print(describe(action, issue, due, not_checked, assignee))
    body = render_body(repo, max_age_days, due, not_checked, now)
    if dry_run:
        if action in (OPEN, UPDATE, REOPEN):
            print(f"The title: {TITLE}\nThe text:\n{body}")
        print("Dry run: nothing written.")
        return EXIT_OK
    apply(api, action, issue, body, due, now, assignee)
    print("Done.")
    return EXIT_OK


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=os.environ.get(REPO_ENV, DEFAULT_REPO), help=f"owner/name (default: ${REPO_ENV})")
    parser.add_argument("--ref", default=os.environ.get(REF_ENV, ""), help=f"the ref of the checkout (default: ${REF_ENV})")
    parser.add_argument("--root", type=Path, default=_HERE.parent, help="the checkout that holds images.json")
    parser.add_argument("--dry-run", action="store_true", help="print the action and write nothing")
    return parser.parse_args(argv)


def main(argv=None, opener=urllib.request.urlopen, now=None, sleep=None):
    args = parse_args(argv)
    if not args.dry_run and args.ref != MAIN_REF:
        log(f"a run that writes needs the ref {MAIN_REF}; this ref is `{args.ref}`. Use --dry-run on a different ref.")
        return EXIT_FAILURE
    token = next((os.environ[name] for name in TOKEN_ENVS if os.environ.get(name)), None)
    if not token:
        log(f"{' or '.join(TOKEN_ENVS)} is not set")
        return EXIT_FAILURE
    data_text = os.environ.get(DATA_ENV)
    if not data_text:
        log(f"{DATA_ENV} is not set: the report job gave no data")
        return EXIT_FAILURE
    api = GitHubAPI(args.repo, token, dry_run=args.dry_run, opener=opener, sleep=sleep)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        return track(api, args.repo, args.root, data_text, now, args.dry_run)
    except BadData as error:
        log(f"the run stopped, nothing written: {error}")
        return EXIT_FAILURE
    except (*TRANSPORT_ERRORS, DryRunWrite) as error:
        log(f"the run stopped: {error}")
        return EXIT_FAILURE


if __name__ == "__main__":
    sys.exit(main())
