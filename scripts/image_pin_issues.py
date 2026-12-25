#!/usr/bin/env python3
"""File one issue for each base image pin of images.json whose tag has a new digest.

`scripts/image_pin_report.py --moves-output` finds the moves: a pin that can move
(`can_move` there: a `build-time` pin by digest of `images.json`, with no release tag and
no hold) whose tag stays and has a new digest. This script gets that list in the
environment variable of DATA_ENV: the step output `moves` of the report. For each pin that
can move it reads the issues with the label and the marker, and applies the first row that
fits:

    1  an open issue whose pin is the pin of images.json    comment, close as completed, then
       in the checkout, and no file holds the digest of     the rows below
       the old pin of its text
    2  an open issue whose pin is the pin of images.json    nothing; the summary lists the issue
       in the checkout, and a file still holds that         with those files
       digest
    3  an open issue of the pin has an assignee, or the     nothing; the summary lists the issue
       label needs-human
    4  an open issue of the pin holds the move of this      nothing
       run
    5  an open issue of the pin holds another change        read the issue again; with an assignee
                                                            or needs-human now, nothing; else
                                                            comment, close as not planned, then
                                                            rows 6 and 7
    6  no open issue of the pin, and a closed issue         nothing: that move had its issue
       holds the move of this run
    7  no open issue of the pin, no such closed issue,      open one issue
       and the report finds a move

One move is one text in many files: each copy of a pin holds the whole text
`<tag>@<digest>`. So the text of an issue lists each file that holds the old pin, and the
move is that text replaced in each of them. The script searches the commit of the checkout
(`git grep` on that commit, not on the work tree), so the list is of the commit that the
text names. `make images-check` does not compare each copy, so rows 1 and 2 read the files
and not only `images.json`: an issue is done when no file holds the digest of its old pin.
Row 1 is first on purpose: such an issue is done, also when it has an assignee or the
label needs-human. A run that writes refuses a ref that is not main, so its checkout is
main when the caller gives the ref of the checkout; a dry run compares with the checkout
that it gets. An issue of row 2 is a bump that is not complete: it stays for the
contributor or a person, and rows 3 to 7 do nothing for that pin in that run. An issue
whose pin is the pin of `images.json` and whose text names no old pin (a person changed
the text) stays in the same way: the run cannot search for its digest. "Another change" in
row 5 is one of these: the tag has another new digest, the pin of `images.json` moved to
another value, or the tag has no new digest now. A pin whose digest the report did not
compare in this run gets rows 1 to 3 only: the report cannot say if it is a move.

Row 7 opens no issue for three moves, and the summary names each with the reason. The
first is a move whose new digest the build mirror did not give in the run of the report:
the presubmit image build takes such a base from the mirror by digest, so a pull request
with that digest fails until the mirror serves it; a later run opens the issue. The second
is a move with a file below WORKFLOWS_DIR in its list: `.github/risk-rules.yml` puts each
change of a workflow file into its high tier, so that move is for a person and not for a
contributor that finds the issue by its label. The third is a move with a file that holds
the old digest more times than the whole old pin (a copy by digest alone, a copy with
another tag): the replace of the issue does not reach that copy, so that move is for a
person.

The identity of an issue is the label and a hidden marker on the first line of its text.
The marker holds the name of the entry and the new pin: that pair is the change of the
issue. The script writes the title and the text one time. After that it changes only the
state and adds a comment. It never sets an assignee, never changes a text, never touches
an issue without the marker, and never opens more than one issue for one pin in one run.
The request that opens an issue is sent one time only: after a server error or a lost
answer the run stops, and the next run reads the issues. A rate limit is different: GitHub
did nothing, and the shared client sends the request again. An answer of the issue list
that is no list of issues also stops the run: it never reads as "no issue". An open issue
with the marker of an entry whose pin cannot move now (the entry got a hold or a release
tag, or left the inventory) is not read: the summary names it, and a person closes it.

Five limits. The list of files in an issue is of the commit that the text names: a file
that gets the old pin later is not in it, and rows 1 and 2 find it. Row 6 does not read
who closed an issue or why: a move whose issue is closed (as not planned by this script,
or as completed before a revert on main) gets no new issue when the report finds that
move again, and a person opens it by hand. The issue list of GitHub can be behind a write
for some time: a second run that writes shortly after the first can open a second issue
for the same move, and the script then leaves both open. The report gives a pin that is
the digest of one platform as a move when its reads of the platforms fail: the new pin of
that issue is the digest of the tag, and the reviewer of the pull request sees the change
of form. And the sum over the pins does not hold what makes a pin one that can move (the
hold, the origin): if the tree of the report and this checkout differ only in that, the
data passes, a pin that the report did not have in its scope reads as a pin with no new
digest, and row 5 can close its open issue as not planned.

The data comes from another job, so the script checks it before the first request. Each
value has the form that the report writes. Each old pin is the pin of this checkout, and
the sum over the pins is the sum that the report made, so data of a tree with other pins
writes nothing. Data that is older than DATA_MAX_AGE_HOURS writes nothing, so a second
attempt of only the job that writes, days after the report, cannot close an issue of a
newer report. If git cannot answer a search, or writes an error text, the run stops and
never reads that as "no file".

`--dry-run` prints each action and each text and writes nothing: in a dry run the client
refuses each request that is not a GET.

Run: GITHUB_TOKEN=... IMAGE_PIN_ISSUES_DATA=... python3 scripts/image_pin_issues.py --dry-run
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import image_pin_report as report  # noqa: E402
import image_pin_tracking as tracking  # noqa: E402
from github_api import PER_PAGE, TRANSPORT_ERRORS, log  # noqa: E402

# The data of the report job: the step output `moves` of image_pin_report.py.
DATA_ENV = "IMAGE_PIN_ISSUES_DATA"
SUMMARY_ENV = "GITHUB_STEP_SUMMARY"
USER_AGENT = "kube-agents-image-pin-issues"
MAIN_BRANCH = tracking.MAIN_BRANCH

# A contributor finds an issue by this label, and claims it as agents/contributor/AGENTS.md
# says: it assigns itself. The script sets no other label and no assignee.
LABEL = "ci:image-pin"
LABEL_COLOR = "0e8a16"
LABEL_DESCRIPTION = "A base image pin of images.json can move to the new digest of its tag"
# An issue with this label is for a person: rows 3 and 5 leave it as it is. Row 1 still
# closes it when it is done.
NEEDS_HUMAN_LABEL = "needs-human"

# The name and the repository of an entry and a pin by digest, as the marker and the text
# of an issue hold them. A pin is `<tag>@<digest>` (report.PIN_FORM), and a tag has the
# characters that a registry permits.
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
REPOSITORY_RE = re.compile(r"[a-z0-9][a-z0-9._/:-]*")
PIN_RE = re.compile(r"(?P<tag>[A-Za-z0-9_][A-Za-z0-9._-]{0,127})@(?P<digest>sha256:[0-9a-f]{64})")
# The first line of the text of an issue, which GitHub does not show.
MARKER = "<!-- image-pin-issue name={name} pin={pin} -->"
# A body that a client saved with CRLF line ends has `\r` before the line end.
MARKER_RE = re.compile(
    r"<!-- image-pin-issue name=(" + NAME_RE.pattern + r") pin=(" + PIN_RE.pattern + r") -->[ \t\r]*(?:\n|$)"
)
# The line of the text of an issue that holds the old pin.
OLD_PIN_LINE = "- The old pin: `{pin}`"
OLD_PIN_RE = re.compile(r"^- The old pin: `(" + PIN_RE.pattern + r")`[ \t\r]*$", re.MULTILINE)
# A file name as the text of an issue can hold it between two backticks.
PATH_RE = re.compile(r"[A-Za-z0-9._/+@-]+")
# A move with a file below this folder gets no issue: the folder of the rule
# `workflows-are-supply-chain` of .github/risk-rules.yml.
WORKFLOWS_DIR = ".github/workflows/"
# The three words of the report on the build mirror for the new digest of a move.
MIRROR_WORDS = (report.MIRROR_SERVED, report.MIRROR_NOT_SERVED, report.MIRROR_NONE)

# The exit code of `git grep` when no file holds the text.
GIT_GREP_NO_MATCH = 1
# `git grep -o -z` on a commit gives one line for each time that a file holds the text:
# the commit, the name of the file, then the text. What is before and behind each name:
GIT_GREP_NAME_PREFIX = "{commit}:"
GIT_GREP_NAME_END = "\0{text}\n"
# How many characters of the commit of the checkout the text of an issue shows.
SHORT_COMMIT_CHARS = 9
COMMIT_RE = re.compile(r"[0-9a-f]{40,64}")

ISSUE_OPEN = tracking.ISSUE_OPEN
ISSUE_CLOSED = tracking.ISSUE_CLOSED
CLOSE_COMPLETED = tracking.CLOSE_COMPLETED
CLOSE_NOT_PLANNED = "not_planned"

EXIT_OK = 0
EXIT_FAILURE = 1
# The job of the report has a limit of 60 minutes, and the job that writes starts behind
# it. Data that is older than this is of an earlier report: a second attempt of this job alone.
DATA_MAX_AGE_HOURS = tracking.DATA_MAX_AGE_HOURS
# How far the clock of the report job can be ahead of the clock of this job.
DATA_CLOCK_SKEW_MINUTES = tracking.DATA_CLOCK_SKEW_MINUTES
# The host of the contributor that reads the issue cuts a text at this many characters
# (`MAX_ISSUE_BODY_CHARS` in scripts/open_python_test_durations_issue.sh). The text stays below it.
MAX_BODY_CHARS = 8192

TITLE = "build(images): move the pin of {name} to the new digest of {tag}"
FILES_HEAD = "The {count} files that hold the old pin on `" + MAIN_BRANCH + "` at `{commit}`:"
ONE_FILE_HEAD = "The one file that holds the old pin on `" + MAIN_BRANCH + "` at `{commit}`:"
FILE_LINE = "- `{path}`"
SOURCE = "`crane digest {repository}:{tag}` gave the new digest on {date}."
SOURCE_MIRROR = " The build mirror gave the manifest of that digest in the same run."
BODY = """\
{marker}
Move the `{name}` pin of `{inventory}` to the new digest of its tag `{tag}`. The tag stays.

## The change

Each file of the list holds the old pin as one whole text. Replace it with the new pin.

{old_line}
- The new pin: `{new}`

{files_head}

{files}

Then run these two commands:

```
make docs-generate
make images-check
```

Where the values come from: {source}

## Done when

- [ ] A pull request puts the new pin into each listed file. No file of the tree holds the old pin, and no other line changes.
- [ ] `make images-check` and `make docs-check` pass.
"""
DONE_COMMENT = (
    "The `{name}` pin of `{inventory}` on `" + MAIN_BRANCH + "` is `{pin}`, and no file of the tree holds the old "
    "pin of this issue. The workflow closes this issue as completed."
)
OTHER_CHANGE_COMMENT = (
    "This issue holds the move of `{name}` to `{held}`. The report of {date} finds {found}, and the `{name}` pin "
    "of `{inventory}` on `" + MAIN_BRANCH + "` is `{pin}`. The workflow closes this issue as not planned."
)
FOUND_OTHER = "a move to `{new}`"
FOUND_NONE = "no new digest of the tag"
NO_ISSUE_MIRROR = (
    "the build mirror gave no manifest of the new digest in the run of the report; this run opens no issue for it"
)
NO_ISSUE_WORKFLOW = "a file with the old pin is below `" + WORKFLOWS_DIR + "` ({files}); the move is for a person"
NO_ISSUE_OTHER_FORM = "a file holds the old digest outside the whole old pin ({files}); the move is for a person"
SUMMARY_HEAD = "## Image pin issues"
DRY_RUN_NOTE = "Dry run: nothing written."
DONE_NOTE = "Done."


class BadData(ValueError):
    """The data of the report job, or the checkout, is not what this script expects."""


class BadAnswer(RuntimeError):
    """An answer of GitHub to a read does not have the form of an issue or of a list of issues."""


def _is_issue(value):
    return isinstance(value, dict) and isinstance(value.get("number"), int) and isinstance(value.get("state"), str)


class GitHubAPI(tracking.GitHubAPI):
    """The client of the tracking script, with the label of this script: a dry run refuses
    each request that is not a GET, and the request that opens an issue is sent one time."""

    user_agent = USER_AGENT

    def labelled_issues(self):
        """Each issue with the label, open and closed, on all pages. The list endpoint also
        returns pull requests; they are not issues of this script.

        A page that is no list of issues raises. `get_all` of the shared client ends the
        list there with no error, and a list that is too short reads as "no issue": the
        run would then open an issue that exists."""
        query = urllib.parse.urlencode({"labels": LABEL, "state": tracking.ISSUE_STATE_ALL, "per_page": PER_PAGE})
        issues, page = [], 1
        while True:
            batch = self.get(f"/repos/{self.repo}/issues?{query}&page={page}")
            if not isinstance(batch, list) or not all(_is_issue(issue) for issue in batch):
                raise BadAnswer(f"page {page} of the issue list of GitHub is no list of issues")
            issues.extend(issue for issue in batch if tracking.PULL_REQUEST_KEY not in issue)
            if len(batch) < PER_PAGE:
                return issues
            page += 1

    def issue(self, number):
        issue = self.get(f"/repos/{self.repo}/issues/{number}")
        if not _is_issue(issue):
            raise BadAnswer(f"the answer of GitHub for #{number} is no issue")
        return issue

    def ensure_label(self):
        self.post(
            f"/repos/{self.repo}/labels",
            {"name": LABEL, "color": LABEL_COLOR, "description": LABEL_DESCRIPTION},
            tolerate=(tracking.UNPROCESSABLE,),
        )

    def create_issue(self, title, body):
        """Open one issue with the label and no assignee.

        After a server error or a lost answer, GitHub possibly made the issue, and a second
        request can open a second issue. So this request is sent one time only: the error
        ends the run, and the next run reads the issues. A rate limit is different: GitHub
        did nothing, and the shared client sends the request again."""
        self._no_resend = True
        try:
            return self.post(f"/repos/{self.repo}/issues", {"title": title, "body": body, "labels": [LABEL]})
        except tracking.Unanswered as error:
            raise error.cause from None
        finally:
            self._no_resend = False


def pin_text(pin):
    """The whole pin of an entry of `report.load_pins`, as images.json holds it."""
    return report.PIN_FORM.format(tag=pin["tag"], digest=pin["digest"])


def movable_pins(pins):
    """The entries of `report.load_pins` whose pin can move, by name, in the order of the
    inventory. BadData for a name, a repository or a pin that the text of an issue cannot hold."""
    found = {}
    for pin in pins:
        if not report.can_move(pin):
            continue
        fits = NAME_RE.fullmatch(pin["name"]) and REPOSITORY_RE.fullmatch(pin["repository"]) and PIN_RE.fullmatch(pin_text(pin))
        if not fits:
            raise BadData(
                f"{report.INVENTORY}: the name, the repository or the pin of an entry that can move does not fit the "
                "text of an issue"
            )
        found[pin["name"]] = pin
    return found


def _git(root, run, *args):
    return run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)


def head_commit(root, run=subprocess.run):
    """The commit of the checkout `root`. BadData if git cannot say."""
    result = _git(root, run, "rev-parse", "HEAD")
    commit = result.stdout.strip()
    if result.returncode != 0 or not COMMIT_RE.fullmatch(commit):
        raise BadData(f"git gave no commit for the checkout (exit code {result.returncode})")
    return commit


def matches(root, text, commit, run=subprocess.run):
    """How many times each file of the commit `commit` of the checkout `root` holds `text`,
    by the name of the file, in the order of git.

    The search reads the commit and not the work tree, so it also finds a file that the
    work tree does not hold. BadData if git cannot answer or writes an error text: a
    search that failed never reads as "no file". `-e` keeps the text from the options of
    git, `-z` gives each name as it is, `-o` gives one line for each time, and `-a` reads
    a binary file as each other file."""
    result = _git(root, run, "grep", "-o", "-a", "-z", "-F", "-e", text, commit)
    found = result.returncode == 0
    if result.stderr or result.returncode not in (0, GIT_GREP_NO_MATCH) or found != bool(result.stdout):
        raise BadData(f"git could not search the checkout for a pin (exit code {result.returncode})")
    # Each name has the commit before it and its form, and nothing is behind the last line.
    before = GIT_GREP_NAME_PREFIX.format(commit=commit)
    *names, rest = result.stdout.split(GIT_GREP_NAME_END.format(text=text))
    if rest or not all(name.startswith(before) and PATH_RE.fullmatch(name[len(before) :]) for name in names):
        raise BadData("the answer of git to a search is of another form, or it has a file name that the text of an issue cannot hold")
    counts = {}
    for name in names:
        path = name[len(before) :]
        counts[path] = counts.get(path, 0) + 1
    return counts


def files_with(root, text, commit, run=subprocess.run):
    """Each file of the commit `commit` of the checkout `root` that holds `text`: the names of `matches`."""
    return list(matches(root, text, commit, run))


def _made_at(value):
    """The time of the report in the data, or None if the value does not have its form."""
    if not isinstance(value, str):
        return None
    try:
        made = datetime.datetime.strptime(value, report.TRACKING_TIME_FORMAT)
    except ValueError:
        return None
    return made.replace(tzinfo=datetime.timezone.utc)


def _has_keys(value, keys):
    return isinstance(value, dict) and sorted(value) == sorted(keys)


def read_move(record, scope):
    """One move of the data, checked against this checkout. BadData if a value does not
    have its form or is not what this checkout gives. No text of the data is in an error
    text before it is a name of this checkout."""
    if not _has_keys(record, report.MOVE_KEYS):
        raise BadData(f"a move of the data does not have the keys {', '.join(report.MOVE_KEYS)}")
    name = record["name"]
    if not isinstance(name, str) or name not in scope:
        raise BadData("a move of the data is no entry whose pin can move")
    pin = scope[name]
    if record["repository"] != pin["repository"] or record["tag"] != pin["tag"]:
        raise BadData(f"{name}: the repository or the tag of the data is not the one of this checkout")
    if record["old"] != pin_text(pin):
        raise BadData(f"{name}: the old pin of the data is not the pin of this checkout")
    new = PIN_RE.fullmatch(record["new"]) if isinstance(record["new"], str) else None
    if new is None or new["tag"] != pin["tag"] or new["digest"] == pin["digest"]:
        raise BadData(f"{name}: the new pin of the data is not the tag of the pin with another digest")
    mirror = record["mirror"]
    if mirror not in MIRROR_WORDS:
        raise BadData(f"{name}: the word of the data on the build mirror is none of the three words")
    # The report makes no read of the mirror for exactly the repositories that no build takes from it.
    if (mirror == report.MIRROR_NONE) != (report.mirror_reference(pin["repository"], new["digest"]) is None):
        raise BadData(f"{name}: the word of the data on the build mirror does not fit the repository")
    return record


def read_data(text, pins, scope, now):
    """(the time of the report, the move of each pin that has one by name, the names of the
    pins whose digest the report did not compare).

    `pins` is `report.load_pins` of this checkout and `scope` is `movable_pins(pins)`.
    The data crossed a job border, so each value has the type and the form that the
    report writes, each old pin is a pin of `scope`, the sum over the pins is the sum of
    this checkout, and the data is not older than DATA_MAX_AGE_HOURS. BadData if not."""
    try:
        data = json.loads(text)
    except ValueError as error:
        raise BadData(f"the data is not JSON ({error})") from error
    if not _has_keys(data, report.MOVES_DATA_KEYS):
        raise BadData(f"the data does not have the keys {', '.join(report.MOVES_DATA_KEYS)}")
    made = _made_at(data["made_at"])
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
            f"the pins of this checkout are not the pins that the report read: {report.INVENTORY} changed between "
            "the two jobs, or the report read another tree. Start a new run"
        )
    not_checked, records = data["not_checked"], data["moves"]
    if not isinstance(not_checked, list) or not all(isinstance(name, str) and name in scope for name in not_checked):
        raise BadData("not_checked is not a list of entries whose pin can move")
    if not isinstance(records, list):
        raise BadData("moves is not a list")
    moves = {}
    for record in records:
        move = read_move(record, scope)
        if move["name"] in moves or move["name"] in not_checked:
            raise BadData(f"{move['name']}: the entry is in the data two times, or it is also not checked")
        moves[move["name"]] = move
    return made, moves, set(not_checked)


def issue_text(move, files, commit, date):
    """(the title, the text) of the issue of one move. `files` is each file that holds the
    old pin, `commit` the commit of the checkout, `date` the day of the report. BadData
    for a text that the contributor's host would cut."""
    name, repository, tag, old, new, mirror = (move[key] for key in report.MOVE_KEYS)
    head = FILES_HEAD if len(files) != 1 else ONE_FILE_HEAD
    source = SOURCE.format(repository=repository, tag=tag, date=date)
    if mirror == report.MIRROR_SERVED:
        source += SOURCE_MIRROR
    body = BODY.format(
        marker=MARKER.format(name=name, pin=new),
        name=name,
        inventory=report.INVENTORY,
        tag=tag,
        old_line=OLD_PIN_LINE.format(pin=old),
        new=new,
        files_head=head.format(count=len(files), commit=commit[:SHORT_COMMIT_CHARS]),
        files="\n".join(FILE_LINE.format(path=path) for path in files),
        source=source,
    )
    if len(body) >= MAX_BODY_CHARS:
        raise BadData(f"{name}: the text of the issue does not stay below {MAX_BODY_CHARS} characters")
    return TITLE.format(name=name, tag=tag), body


def issue_plan(move, files, other_form, commit, date):
    """((the title, the text), None) for a move that gets an issue; (None, the reason) for
    a move that gets none. `files` is each file that holds the old pin; `other_form` is
    each file that holds the old digest more times than the old pin."""
    if move["mirror"] == report.MIRROR_NOT_SERVED:
        return None, NO_ISSUE_MIRROR
    for_person = [path for path in files if path.startswith(WORKFLOWS_DIR)]
    if for_person:
        return None, NO_ISSUE_WORKFLOW.format(files=", ".join(for_person))
    if other_form:
        return None, NO_ISSUE_OTHER_FORM.format(files=", ".join(other_form))
    return issue_text(move, files, commit, date), None


def marker_change(body):
    """(the name, the new pin) in the marker on the first line of an issue text. None if
    the text does not start with a marker."""
    found = MARKER_RE.match(body or "")
    return (found[1], found[2]) if found else None


def old_digest(body):
    """The digest of the old pin that the text of an issue names; None if the text has no
    such line."""
    found = OLD_PIN_RE.search(body or "")
    return found["digest"] if found else None


def marked_issues(api, scope, say):
    """The issues with the label and the marker of an entry of `scope`, by the name of the
    entry, the oldest first. Each entry is (the issue, the pin of its marker). An issue
    with no marker, or with the marker of another entry, is not read."""
    by_name = {name: [] for name in scope}
    for issue in sorted(api.labelled_issues(), key=lambda issue: issue["number"]):
        held = marker_change(issue.get("body"))
        if held is None:
            say(f"note     #{issue['number']} has the label {LABEL} and no marker of this script; not read")
        elif held[0] in scope:
            by_name[held[0]].append((issue, held[1]))
        elif issue["state"] == ISSUE_OPEN:
            say(
                f"note     #{issue['number']} is open with the marker of {held[0]}, which is no entry whose pin can "
                "move now; not read: a person closes it"
            )
    return by_name


def is_claimed(issue):
    """The issue has an assignee, or the label that gives it to a person."""
    labels = [label["name"] if isinstance(label, dict) else label for label in issue.get("labels") or []]
    return bool(issue.get("assignees") or issue.get("assignee")) or NEEDS_HUMAN_LABEL in labels


class Run:
    """One run over the pins: the client, the search of the checkout for a text, the day of
    the report, and the lines of the summary."""

    def __init__(self, api, files, date, dry_run):
        self.api, self.files, self.date, self.dry_run = api, files, date, dry_run
        self.lines = []
        self._label_made = False

    def say(self, line):
        self.lines.append(line)
        print(line)

    def close(self, issue, comment, reason):
        """A comment, then the state. The comment goes first: a comment that fails after
        the close is never sent again, because the next run finds the issue closed. If the
        change of the state fails after the comment, the next run sends the comment again:
        an issue can have the comment two times, and never a close with no comment."""
        number = issue["number"]
        if self.dry_run:
            print(f"The comment on #{number}:\n{comment}")
            return
        self.api.comment(number, comment)
        self.api.set_state(number, ISSUE_CLOSED, reason)

    def open(self, title, body):
        if self.dry_run:
            print(f"The title: {title}\nThe text:\n{body}")
            return
        if not self._label_made:
            self.api.ensure_label()
            self._label_made = True
        self.api.create_issue(title, body)

    def pin(self, pin, move, checked, issues, plan):
        """Apply the first row of the table of the module text that fits, for one pin.
        `move` is the move of this run, or None; `checked` is False for a pin whose digest
        the report did not compare; `plan` is `issue_plan` of `move`."""
        name, current = pin["name"], pin_text(pin)
        open_issues, done, not_complete = [], False, False
        for issue, held in issues:
            if issue["state"] != ISSUE_OPEN:
                continue
            if held != current:
                open_issues.append((issue, held))
                continue
            old = old_digest(issue.get("body"))
            left = self.files(old) if old else None
            if left is None:
                not_complete = True
                self.say(
                    f"keep     #{issue['number']} ({name}: {report.INVENTORY} holds its pin, and its text names no "
                    f"old pin that the run can search; nothing for {name})"
                )
            elif left:
                not_complete = True
                self.say(
                    f"keep     #{issue['number']} ({name}: {report.INVENTORY} holds its pin, and these files still "
                    f"hold its old digest: {', '.join(left)}; nothing for {name})"
                )
            else:
                done = True
                self.say(f"close    #{issue['number']} as completed ({name}: no file holds its old digest on {MAIN_BRANCH})")
                comment = DONE_COMMENT.format(name=name, inventory=report.INVENTORY, pin=current)
                self.close(issue, comment, CLOSE_COMPLETED)
        if not_complete:
            return

        claimed = [issue for issue, _ in open_issues if is_claimed(issue)]
        for issue in claimed:
            self.say(f"keep     #{issue['number']} ({name}: it has an assignee or the label {NEEDS_HUMAN_LABEL}; nothing for {name})")
        if claimed:
            return
        if not checked:
            self.say(f"nothing  {name}: the report did not compare its digest in this run")
            return

        wanted = move["new"] if move else None
        same = [issue for issue, held in open_issues if held == wanted]
        if same:
            self.say(f"keep     #{same[0]['number']} ({name}: it holds the move of this run)")
            return

        found = FOUND_OTHER.format(new=wanted) if move else FOUND_NONE
        kept = False
        for issue, held in open_issues:
            # A contributor can claim the issue, or a person can close it, after the list was read.
            fresh = self.api.issue(issue["number"])
            if is_claimed(fresh):
                self.say(f"keep     #{issue['number']} ({name}: it has an assignee or the label {NEEDS_HUMAN_LABEL} now; nothing for {name})")
                kept = True
            elif fresh["state"] == ISSUE_OPEN:
                self.say(f"close    #{issue['number']} as not planned ({name}: the report finds {found})")
                comment = OTHER_CHANGE_COMMENT.format(
                    name=name, held=held, date=self.date, found=found, inventory=report.INVENTORY, pin=current
                )
                self.close(issue, comment, CLOSE_NOT_PLANNED)
            else:
                self.say(f"nothing  #{issue['number']} ({name}: it was closed after the run read the list)")
        if kept:
            return
        if not move:
            if not open_issues and not done:
                self.say(f"nothing  {name}: its tag has no new digest, and no issue is open")
            return

        closed = [issue for issue, held in issues if issue["state"] != ISSUE_OPEN and held == wanted]
        if closed:
            self.say(f"nothing  {name}: #{closed[-1]['number']} is closed and holds this move")
            return
        text, reason = plan
        if text is None:
            self.say(f"nothing  {name}: {reason}")
            return
        self.say(f"open     an issue for {name}")
        self.open(*text)


def write_summary(lines, dry_run):
    summary = os.environ.get(SUMMARY_ENV)
    if not summary:
        return
    text = [SUMMARY_HEAD, "", *(f"- {line}" for line in lines)]
    if dry_run:
        text += ["", DRY_RUN_NOTE]
    with open(summary, "a", encoding="utf-8") as handle:
        handle.write("\n".join(text) + "\n")


def file_issues(api, scope, files, date, moves, not_checked, plans, dry_run):
    """Read the issues, and print and do the action for each pin. Returns the exit code."""
    run = Run(api, files, date, dry_run)
    try:
        issues = marked_issues(api, scope, run.say)
        for name, pin in scope.items():
            run.pin(pin, moves.get(name), name not in not_checked, issues[name], plans.get(name))
    finally:
        # Also after a request that failed: the summary holds what the run did before it.
        write_summary(run.lines, dry_run)
    print(DRY_RUN_NOTE if dry_run else DONE_NOTE)
    return EXIT_OK


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--repo",
        default=os.environ.get(tracking.REPO_ENV, tracking.DEFAULT_REPO),
        help=f"owner/name (default: ${tracking.REPO_ENV})",
    )
    parser.add_argument(
        "--ref", default=os.environ.get(tracking.REF_ENV, ""), help=f"the ref of the checkout (default: ${tracking.REF_ENV})"
    )
    parser.add_argument("--root", type=Path, default=_HERE.parent, help=f"the checkout that holds {report.INVENTORY}")
    parser.add_argument("--dry-run", action="store_true", help="print each action and each text, and write nothing")
    return parser.parse_args(argv)


def main(argv=None, opener=urllib.request.urlopen, now=None, sleep=None, run=subprocess.run):
    args = parse_args(argv)
    if not args.dry_run and args.ref != tracking.MAIN_REF:
        log(f"a run that writes needs the ref {tracking.MAIN_REF}; this ref is `{args.ref}`. Use --dry-run on a different ref.")
        return EXIT_FAILURE
    token = next((os.environ[name] for name in tracking.TOKEN_ENVS if os.environ.get(name)), None)
    if not token:
        log(f"{' or '.join(tracking.TOKEN_ENVS)} is not set")
        return EXIT_FAILURE
    data_text = os.environ.get(DATA_ENV)
    if not data_text:
        log(f"{DATA_ENV} is not set: the report job gave no data")
        return EXIT_FAILURE
    now = now or datetime.datetime.now(datetime.timezone.utc)
    # Each check of the data and each text is made before the first request.
    try:
        pins = report.load_pins(args.root)
        scope = movable_pins(pins)
        made, moves, not_checked = read_data(data_text, pins, scope, now)
        commit, date, plans = head_commit(args.root, run), made.strftime(tracking.DATE_FORMAT), {}

        def files(text):
            return files_with(args.root, text, commit, run)

        for name, move in moves.items():
            whole = matches(args.root, move["old"], commit, run)
            if report.INVENTORY not in whole:
                raise BadData(f"{name}: git does not find the pin in {report.INVENTORY} of the checkout")
            digests = matches(args.root, scope[name]["digest"], commit, run)
            other_form = [path for path, count in digests.items() if count != whole.get(path, 0)]
            plans[name] = issue_plan(move, list(whole), other_form, commit, date)
    except (OSError, ValueError) as error:
        log(f"the run stopped, nothing written: {error}")
        return EXIT_FAILURE
    api = GitHubAPI(args.repo, token, dry_run=args.dry_run, opener=opener, sleep=sleep)
    try:
        return file_issues(api, scope, files, date, moves, not_checked, plans, args.dry_run)
    except (*TRANSPORT_ERRORS, tracking.DryRunWrite, BadAnswer, ValueError) as error:
        # ValueError: an answer of GitHub that is no JSON, or a search of the checkout that failed.
        log(f"the run stopped: {error}")
        return EXIT_FAILURE


if __name__ == "__main__":
    sys.exit(main())
