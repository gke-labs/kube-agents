#!/usr/bin/env python3
"""File one issue for each tool pin of the image Dockerfiles that can move.

`scripts/tool_pin_report.py` finds, for helm, yq, tofu and gh, the newest patch release
that the pin can move to, and computes the new value of each `ARG` line. This script gets
that list from the report job. It files issues for helm, yq and gh. A tool of
NO_ISSUE_TOOLS (tofu) gets no issue: the script checks its data as the data of each tool,
then opens and closes nothing for it, and the summary names the tool with the reason. For
each other tool it reads the issues with the label and the marker, and applies the first
row that fits:

    1  an open issue of the tool, and each pin of it has    comment, close as completed, then
       its new value in the checkout                        the rows below
    2  an open issue of the tool has an assignee, or the    nothing; the summary lists the issue
       label needs-human
    3  an open issue of the tool holds the change of        nothing
       this run
    4  an open issue of the tool holds another change       read the issue again; with an assignee
                                                            or needs-human now, nothing; else
                                                            comment, close as not planned, then
                                                            rows 5 and 6
    5  no open issue of the tool, and a closed issue        nothing: that change had its issue
       holds the change of this run
    6  no open issue of the tool, no such closed issue,     open one issue
       and the pin can move

Row 1 is first on purpose: an issue whose values are in the checkout is done, also when
it has an assignee or the label needs-human. The checkout is main for a run that writes; a
dry run compares with the ref that it started from. "Another change" in row 4 is one of
these: a newer release can move, the pin moved to another value, or no pin of the tool can
move now. A tool that the report did not check in this run (a read failed) gets rows 1 and
2 only: the report cannot say what its change is. After a close by row 1 or by row 4 the
tool has no open issue, so a newer release gets its issue in the same run.

The identity of an issue is the label and a hidden marker on the first line of its text.
The marker holds the tool and the new version: that pair is the change of the issue. The
script writes the title and the text one time. After that it changes only the state and
adds a comment. It never sets an assignee, never changes a text, never touches an issue
without the marker, and never opens more than one issue for one tool in one run. The
request that opens an issue is sent one time only: after a server error or a lost answer
the run stops, and the next run reads the issues. An answer of the issue list that is no
list of issues also stops the run: it never reads as "no issue".

Three limits. The old values are not part of the identity: if a person moves the pin on
main to a version below the version of an open issue, row 3 applies, and the `-` lines of
that issue stay as they were. Row 5 does not read who closed an issue: a change whose
issue this script closed as not planned gets no new issue when the report finds that
change again, and a person opens it by hand. And the issue list of GitHub can be behind a
write for some time: a second run that writes shortly after the first can open a second
issue for the same change, and the script then leaves both open. So do not start a
dispatch with `write` close to the weekly run.

The data comes from another job, so the script checks it before the first request. Each
value has the form that the report writes. Each old value is the pin of this checkout, and
the sum over the pins is the sum that the report made, so data of a tree with other pins
writes nothing. The words on the source of the values are the words that this checkout
makes from the checked values. Data of a run with the cooldown off writes nothing: an
issue is only for a release that kept the cooldown. Data that is older than
DATA_MAX_AGE_HOURS writes nothing, so a second attempt of only the job that writes, days
after the report, cannot close an issue of a newer report.

`.github/workflows/image-pin-report.yml` runs it. `--dry-run` prints each action and each
text and writes nothing: in a dry run the client refuses each request that is not a GET.
A run that writes refuses a ref that is not main.

Run: GITHUB_TOKEN=... TOOL_PIN_ISSUES_DATA=... python3 scripts/tool_pin_issues.py --dry-run
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import image_pin_tracking as tracking  # noqa: E402
import tool_pin_report as report  # noqa: E402
from github_api import PER_PAGE, TRANSPORT_ERRORS, log  # noqa: E402

# The data of the report job: the step output `issues` of tool_pin_report.py.
DATA_ENV = "TOOL_PIN_ISSUES_DATA"
SUMMARY_ENV = "GITHUB_STEP_SUMMARY"
USER_AGENT = "kube-agents-tool-pin-issues"
MAIN_BRANCH = "main"

# The tools of the patch that get no issue, each with the reason as the summary prints it.
# The text of an issue says "those lines, and no other line of the tree". That is true only
# for a tool whose pin has no second copy that a test holds equal.
NO_ISSUE_TOOLS = {
    "tofu": (
        "`hack/install-opentofu.sh` holds a second copy of its version, with two sums of the release "
        "archives that the report does not compute"
    ),
}

# A contributor finds an issue by this label, and claims it as agents/contributor/AGENTS.md
# says: it assigns itself. The script sets no other label and no assignee.
LABEL = "ci:tool-pin"
LABEL_COLOR = "0e8a16"
LABEL_DESCRIPTION = "A tool pin of an image Dockerfile can move to a newer patch release"
# An issue with this label is for a person: the script leaves it as it is.
NEEDS_HUMAN_LABEL = "needs-human"

# The first line of the text of an issue, which GitHub does not show.
MARKER = "<!-- tool-pin-issue tool={tool} version={version} -->"
# A body that a client saved with CRLF line ends has `\r` before the line end.
MARKER_RE = re.compile(
    r"<!-- tool-pin-issue tool=([a-z0-9-]+) version=(" + report.VERSION_RE.pattern + r") -->[ \t\r]*(?:\n|$)"
)
# One line of the diff block of an issue that holds a new value.
ADDED_LINE_RE = re.compile(r"^\+ARG ([A-Z0-9_]+)=(\S+)[ \t\r]*$", re.MULTILINE)

ISSUE_OPEN = "open"
ISSUE_CLOSED = "closed"
ISSUE_STATE_ALL = "all"
CLOSE_COMPLETED = "completed"
CLOSE_NOT_PLANNED = "not_planned"
PULL_REQUEST_KEY = "pull_request"

EXIT_OK = 0
EXIT_FAILURE = 1
# The keys of the data, of one tool in it and of one ARG line of a tool, as
# tool_pin_report.issue_data writes them.
DATA_KEYS = ("made_at", "skip_cooldown", "pins_sha256", "not_checked", "tools")
RECORD_KEYS = ("tool", "dockerfile", "version", "tag", "published", "args", "source")
ARG_KEYS = ("name", "old", "new")
# The job of the report has a limit of 30 minutes, and the job that writes starts behind
# it. Data that is older than this is of an earlier report: a second attempt of this job alone.
DATA_MAX_AGE_HOURS = 6
# How far the clock of the report job can be ahead of the clock of this job.
DATA_CLOCK_SKEW_MINUTES = 5
# The host of the contributor that reads the issue cuts a text at this many characters
# (`MAX_ISSUE_BODY_CHARS` in scripts/open_python_test_durations_issue.sh). The text stays below it.
MAX_BODY_CHARS = 8192

TITLE = "build(images): bump {tool} to {version} in {dockerfile}"
REMOVED_LINE = "-ARG {name}={value}"
ADDED_LINE = "+ARG {name}={value}"
BODY = """\
{marker}
Bump the `{tool}` pin of `{dockerfile}` from `{old}` to `{version}`.

## The change

Exactly these lines of `{dockerfile}`:

```diff
{removed}
{added}
```

Where the values come from: {source}

## Done when

- [ ] A pull request changes those lines, and no other line of the tree.
- [ ] The image build passes. It checks each download against its sum.
"""
DONE_COMMENT = (
    "The `{tool}` pin of `{dockerfile}` on `" + MAIN_BRANCH + "` is `{version}`, and each line of this issue has "
    "its new value. The workflow closes this issue as completed."
)
OTHER_CHANGE_COMMENT = (
    "This issue holds the bump of `{tool}` to `{held}`. The report of {date} finds {found}, and the `{tool}` pin "
    "on `" + MAIN_BRANCH + "` is `{pin}`. The workflow closes this issue as not planned."
)
FOUND_OTHER = "a bump to `{version}`"
FOUND_NONE = "no release that the pin can move to"
SUMMARY_HEAD = "## Tool pin issues"
DRY_RUN_NOTE = "Dry run: nothing written."


class BadData(ValueError):
    """The data of the report job is not what this checkout expects."""


class BadAnswer(RuntimeError):
    """An answer of GitHub to a read does not have the form of an issue or of a list of issues."""


def _is_issue(value):
    return isinstance(value, dict) and isinstance(value.get("number"), int) and isinstance(value.get("state"), str)


class GitHubAPI(tracking.GitHubAPI):
    """The client of the tracking script, with the label of this script: a dry run refuses
    each request that is not a GET, and the request that opens an issue is sent one time."""

    def __init__(self, repo, token, dry_run=False, opener=urllib.request.urlopen, sleep=None):
        super().__init__(repo, token, dry_run=dry_run, opener=opener, sleep=sleep)
        self.user_agent = USER_AGENT

    def labelled_issues(self):
        """Each issue with the label, open and closed, on all pages. The list endpoint also
        returns pull requests; they are not issues of this script.

        A page that is no list of issues raises. `get_all` of the shared client ends the
        list there with no error, and a list that is too short reads as "no issue": the
        run would then open an issue that exists."""
        query = urllib.parse.urlencode({"labels": LABEL, "state": ISSUE_STATE_ALL, "per_page": PER_PAGE})
        issues, page = [], 1
        while True:
            batch = self.get(f"/repos/{self.repo}/issues?{query}&page={page}")
            if not isinstance(batch, list) or not all(_is_issue(issue) for issue in batch):
                raise BadAnswer(f"page {page} of the issue list of GitHub is no list of issues")
            issues.extend(issue for issue in batch if PULL_REQUEST_KEY not in issue)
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
        ends the run, and the next run reads the issues."""
        self._no_resend = True
        try:
            return self.post(f"/repos/{self.repo}/issues", {"title": title, "body": body, "labels": [LABEL]})
        except tracking.Unanswered as error:
            raise error.cause from None
        finally:
            self._no_resend = False


def patch_tools():
    """The tools of the patch of the report, by name, in the order of the report. The data
    can hold each of them."""
    return {tool["name"]: tool for tool in report.TOOLS if report.in_patch(tool)}


def issue_tools():
    """The tools that get an issue: the tools of the patch but the ones of NO_ISSUE_TOOLS."""
    return {name: tool for name, tool in patch_tools().items() if name not in NO_ISSUE_TOOLS}


def value_pattern(tool, name):
    """The form of the value of one ARG line of a tool: a version, a module sum or a sha256."""
    if name == report.VERSION_ARG.format(arg=tool["arg"]):
        return report.VERSION_RE
    if name == report.MODULE_SUM_ARG.format(arg=tool["arg"]):
        return report.MODULE_SUM_RE
    return report.SHA256_RE


def load_pins(root):
    """The value of each ARG line of each tool in the checkout `root`."""
    paths = dict.fromkeys(tool["dockerfile"] for tool in report.TOOLS)
    return report.load_pin_values({path: (root / path).read_text(encoding="utf-8") for path in paths})


def _made_at(value):
    """The time of the report in the data, or None if the value does not have its form."""
    if not isinstance(value, str):
        return None
    try:
        made = datetime.datetime.strptime(value, report.ISSUES_TIME_FORMAT)
    except ValueError:
        return None
    return made.replace(tzinfo=datetime.timezone.utc)


def _is_day(value):
    if not isinstance(value, str):
        return False
    try:
        return datetime.datetime.strptime(value, report.DAY_FORMAT).strftime(report.DAY_FORMAT) == value
    except ValueError:
        return False


def _has_keys(value, keys):
    return isinstance(value, dict) and sorted(value) == sorted(keys)


def read_record(record, tools, pins):
    """One tool of the data, checked against this checkout. BadData if a value does not
    have its form or is not what this checkout gives. No text of the data is in an error
    text before it is a name of this checkout."""
    if not _has_keys(record, RECORD_KEYS):
        raise BadData(f"a tool of the data does not have the keys {', '.join(RECORD_KEYS)}")
    name = record["tool"]
    if not isinstance(name, str) or name not in tools:
        raise BadData("a tool of the data is no tool whose pin an issue can move")
    tool, current = tools[name], pins[name]
    if record["dockerfile"] != tool["dockerfile"]:
        raise BadData(f"{name}: the Dockerfile of the data is not the Dockerfile of the tool")
    args = record["args"]
    if not isinstance(args, list) or not all(_has_keys(arg, ARG_KEYS) for arg in args):
        raise BadData(f"{name}: an ARG line of the data does not have the keys {', '.join(ARG_KEYS)}")
    if [arg["name"] for arg in args] != list(current):
        raise BadData(f"{name}: the ARG names of the data are not the ARG lines of this checkout, in the order of the file")
    for arg in args:
        if arg["old"] != current[arg["name"]]:
            raise BadData(f"{name}: the old value of {arg['name']} is not the pin of this checkout")
        if not isinstance(arg["new"], str) or not value_pattern(tool, arg["name"]).fullmatch(arg["new"]):
            raise BadData(f"{name}: the new value of {arg['name']} does not have its form")
    version_arg = report.arg_names(tool)[0]
    version, old_version = record["version"], current[version_arg]
    if version != next(arg["new"] for arg in args if arg["name"] == version_arg):
        raise BadData(f"{name}: the version of the data is not the new value of {version_arg}")
    if not report.VERSION_RE.fullmatch(old_version):
        raise BadData(f"{name}: the pin of this checkout is no version")
    old_key, new_key = report.version_key(old_version), report.version_key(version)
    if len(new_key) != len(old_key) or new_key[:-1] != old_key[:-1] or new_key <= old_key:
        raise BadData(f"{name}: the new version is no newer release on the line of the pin")
    if record["tag"] != report.RELEASE_TAG.format(version=version):
        raise BadData(f"{name}: the tag is not the tag of the version")
    # The words below are made from this value, so the check of the words cannot find a bad day.
    if not _is_day(record["published"]):
        raise BadData(f"{name}: the publish day is no day")
    license_name = report.license_arg(tool)
    license_moves = any(arg["name"] == license_name and arg["old"] != arg["new"] for arg in args)
    if record["source"] != report.source_words(tool, version, record["published"], license_moves):
        raise BadData(f"{name}: the words on the source of the values are not the words of this checkout")
    return record


def read_data(text, pins, now):
    """(the time of the report, the change of each tool whose pin can move by name, the names
    of the tools that the report did not check).

    `pins` is `load_pins` of this checkout. The data crossed a job border, so each value
    has the type and the form that the report writes, each old value is a pin of `pins`,
    the sum over the pins is the sum of this checkout, the report kept the cooldown, and
    it is not older than DATA_MAX_AGE_HOURS. BadData if not."""
    try:
        data = json.loads(text)
    except ValueError as error:
        raise BadData(f"the data is not JSON ({error})") from error
    if not _has_keys(data, DATA_KEYS):
        raise BadData(f"the data does not have the keys {', '.join(DATA_KEYS)}")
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
    if data["skip_cooldown"] is not False:
        raise BadData(
            "the report ran with the cooldown off, or its flag is no flag: an issue is only for a release "
            f"that is {report.COOLDOWN_DAYS} days old or more"
        )
    if data["pins_sha256"] != report.pins_sha256(pins):
        raise BadData(
            "the pins of this checkout are not the pins that the report read: a Dockerfile changed between "
            "the two jobs, or the report read another tree. Start a new run"
        )
    tools = patch_tools()
    not_checked, records = data["not_checked"], data["tools"]
    if not isinstance(not_checked, list) or not all(isinstance(name, str) and name in tools for name in not_checked):
        raise BadData("not_checked is not a list of tools whose pin an issue can move")
    if not isinstance(records, list):
        raise BadData("tools is not a list")
    changes = {}
    for record in records:
        change = read_record(record, tools, pins)
        if change["tool"] in changes or change["tool"] in not_checked:
            raise BadData(f"{change['tool']}: the tool is in the data two times, or it is also not checked")
        changes[change["tool"]] = change
    return made, changes, set(not_checked)


def issue_text(tool, change):
    """(the title, the text) of the issue of one change of `tool`. The diff block holds each
    ARG line whose value changes. BadData for a text that the contributor's host would cut."""
    version_arg = report.arg_names(tool)[0]
    moved = [arg for arg in change["args"] if arg["old"] != arg["new"]]
    body = BODY.format(
        marker=MARKER.format(tool=change["tool"], version=change["version"]),
        tool=change["tool"],
        dockerfile=change["dockerfile"],
        old=next(arg["old"] for arg in change["args"] if arg["name"] == version_arg),
        version=change["version"],
        removed="\n".join(REMOVED_LINE.format(name=arg["name"], value=arg["old"]) for arg in moved),
        added="\n".join(ADDED_LINE.format(name=arg["name"], value=arg["new"]) for arg in moved),
        source=change["source"],
    )
    if len(body) >= MAX_BODY_CHARS:
        raise BadData(f"{change['tool']}: the text of the issue does not stay below {MAX_BODY_CHARS} characters")
    return TITLE.format(tool=change["tool"], version=change["version"], dockerfile=change["dockerfile"]), body


def marker_change(body):
    """(the tool, the new version) in the marker on the first line of an issue text. None
    if the text does not start with a marker."""
    found = MARKER_RE.match(body or "")
    return (found[1], found[2]) if found else None


def marked_issues(api, tools, say):
    """The issues with the label and the marker of a tool of `tools`, by the name of the
    tool, the oldest first. Each entry is (the issue, the version of its marker). An issue
    with the marker of another tool (a tool of NO_ISSUE_TOOLS, a tool by hand) is not read."""
    by_tool = {name: [] for name in tools}
    for issue in sorted(api.labelled_issues(), key=lambda issue: issue["number"]):
        held = marker_change(issue.get("body"))
        if held is None or held[0] not in tools:
            say(f"note     #{issue['number']} has the label {LABEL} and no marker of a tool of this script; not read")
        else:
            by_tool[held[0]].append((issue, held[1]))
    return by_tool


def is_claimed(issue):
    """The issue has an assignee, or the label that gives it to a person."""
    labels = [label["name"] if isinstance(label, dict) else label for label in issue.get("labels") or []]
    return bool(issue.get("assignees") or issue.get("assignee")) or NEEDS_HUMAN_LABEL in labels


def is_done(tool, held, body, current):
    """Each pin of the issue has its new value in the checkout: the version of the marker,
    and each new value of an ARG line of the tool in the diff block of the text."""
    wanted = {name: value for name, value in ADDED_LINE_RE.findall(body or "") if name in current}
    wanted[report.arg_names(tool)[0]] = held
    return all(current[name] == value for name, value in wanted.items())


class Run:
    """One run over the tools: the client, the pins of the checkout, the day of the report,
    and the lines of the summary."""

    def __init__(self, api, pins, date, dry_run):
        self.api, self.pins, self.date, self.dry_run = api, pins, date, dry_run
        self.lines = []
        self._label_made = False

    def say(self, line):
        self.lines.append(line)
        print(line)

    def close(self, issue, comment, reason):
        """A comment, then the state. The comment goes first: a comment that fails after
        the close is never sent again, because the next run finds the issue closed."""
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

    def tool(self, tool, change, checked, issues, text):
        """Apply the first row of the table of the module text that fits, for one tool.
        `change` is the change of this run, or None; `checked` is False for a tool that the
        report did not check; `text` is (the title, the text) of the issue of `change`."""
        name, current = tool["name"], self.pins[tool["name"]]
        open_issues, done = [], False
        for issue, held in issues:
            if issue["state"] != ISSUE_OPEN:
                continue
            if not is_done(tool, held, issue.get("body"), current):
                open_issues.append((issue, held))
                continue
            done = True
            self.say(f"close    #{issue['number']} as completed ({name} {held}: each pin of it has its new value on {MAIN_BRANCH})")
            comment = DONE_COMMENT.format(tool=name, dockerfile=tool["dockerfile"], version=held)
            self.close(issue, comment, CLOSE_COMPLETED)

        claimed = [issue for issue, _ in open_issues if is_claimed(issue)]
        for issue in claimed:
            self.say(f"keep     #{issue['number']} ({name}: it has an assignee or the label {NEEDS_HUMAN_LABEL}; nothing for {name})")
        if claimed:
            return
        if not checked:
            self.say(f"nothing  {name}: the report did not check it in this run")
            return

        wanted = change["version"] if change else None
        same = [issue for issue, held in open_issues if held == wanted]
        if same:
            self.say(f"keep     #{same[0]['number']} ({name} {wanted}: it holds the change of this run)")
            return

        found = FOUND_OTHER.format(version=wanted) if change else FOUND_NONE
        kept = False
        for issue, held in open_issues:
            # A contributor can claim the issue, or a person can close it, after the list was read.
            fresh = self.api.issue(issue["number"])
            if is_claimed(fresh):
                self.say(f"keep     #{issue['number']} ({name}: it has an assignee or the label {NEEDS_HUMAN_LABEL} now; nothing for {name})")
                kept = True
            elif fresh["state"] == ISSUE_OPEN:
                self.say(f"close    #{issue['number']} as not planned ({name} {held}: the report finds {found})")
                comment = OTHER_CHANGE_COMMENT.format(
                    tool=name, held=held, date=self.date, found=found, pin=current[report.arg_names(tool)[0]]
                )
                self.close(issue, comment, CLOSE_NOT_PLANNED)
        if kept:
            return
        if not change:
            if not open_issues and not done:
                self.say(f"nothing  {name}: no pin can move, and no issue is open")
            return

        closed = [issue for issue, held in issues if issue["state"] != ISSUE_OPEN and held == wanted]
        if closed:
            self.say(f"nothing  {name} {wanted}: #{closed[-1]['number']} is closed and holds this change")
            return
        self.say(f"open     an issue for {name} {wanted}")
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


def file_issues(api, pins, made, changes, not_checked, texts, dry_run):
    """Read the issues, and print and do the action for each tool. Returns the exit code."""
    run = Run(api, pins, made.strftime(report.DAY_FORMAT), dry_run)
    try:
        issues = marked_issues(api, issue_tools(), run.say)
        for name, tool in patch_tools().items():
            if name in NO_ISSUE_TOOLS:
                run.say(f"nothing  {name}: this script files no issue for it ({NO_ISSUE_TOOLS[name]})")
            else:
                run.tool(tool, changes.get(name), name not in not_checked, issues[name], texts.get(name))
    finally:
        # Also after a request that failed: the summary holds what the run did before it.
        write_summary(run.lines, dry_run)
    print(DRY_RUN_NOTE if dry_run else "Done.")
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
    parser.add_argument("--root", type=Path, default=_HERE.parent, help="the checkout that holds the Dockerfiles")
    parser.add_argument("--dry-run", action="store_true", help="print each action and each text, and write nothing")
    return parser.parse_args(argv)


def main(argv=None, opener=urllib.request.urlopen, now=None, sleep=None):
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
        pins = load_pins(args.root)
        made, changes, not_checked = read_data(data_text, pins, now)
        tools = issue_tools()
        texts = {name: issue_text(tools[name], change) for name, change in changes.items() if name in tools}
    except (OSError, ValueError) as error:
        log(f"the run stopped, nothing written: {error}")
        return EXIT_FAILURE
    api = GitHubAPI(args.repo, token, dry_run=args.dry_run, opener=opener, sleep=sleep)
    try:
        return file_issues(api, pins, made, changes, not_checked, texts, args.dry_run)
    except (*TRANSPORT_ERRORS, tracking.DryRunWrite, BadAnswer, ValueError) as error:
        # ValueError: an answer of GitHub that is no JSON.
        log(f"the run stopped: {error}")
        return EXIT_FAILURE


if __name__ == "__main__":
    sys.exit(main())
