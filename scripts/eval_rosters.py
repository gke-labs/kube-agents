"""The eval rosters under hack/eval/, read the way hack/ci-eval-pr.sh reads them.

The files under hack/eval/ hold what the eval gate runs and what blocks (#1546, 2026-09-15):

- ``hack/eval/presubmit-cases.txt`` -- the presubmit matrix, one
  ``./tasks/<id>/task.yaml`` path per line (the script's ``TASKS``);
- ``hack/eval/gitlab-cases.txt`` -- what the GitLab lane runs in
  its place under ``EVAL_FORGE=gitlab`` (kube-agents#2394), registered cases;
- ``hack/eval/nightly-cases.txt`` -- what ``EVAL_TIER=nightly`` appends
  (``NIGHTLY_TASKS``);
- ``hack/eval/blocking-roster.txt`` -- one case id per line, the default of
  ``BOOTSTRAP_ADMITTED``;
- the validated-capabilities suite has no file: ``EVAL_TIER=validated-capabilities`` runs every
  task file under ``bench/tasks/`` carrying the bare line ``suite: validated-capabilities``,
  in sections by its ``suite_part: N`` line, which ``EVAL_VALIDATED_CAPABILITIES_PART`` can select;
- ``hack/eval/replay-lane-cases.txt`` -- the registered cases ``EVAL_REPLAY_LANE=true``
  replays beyond the presubmit's, which it always replays, gating nothing;
- ``hack/eval/replay-presubmit-cases.txt`` -- one case id per line, the presubmit
  cases ``EVAL_REPLAY_PRESUBMIT=true`` replays; ``hack/ci-env.sh`` reads it from the
  pull request's base commit, and every entry is a presubmit case;
- ``hack/eval/fleet-audit-lane-cases.txt`` -- what ``EVAL_FLEET_AUDIT_LANE=true`` adds
  to the nightly's main-c shard (#7832): the scheduled-audit canaries, which
  need the install only that shard has, so they are in no other file.

In every file ``#`` starts a comment and blank lines are skipped, which is
exactly the ``sed | grep`` the script applies; this module is the Python copy
of that parse so the registration lint, the domain-coverage test and the eval
dashboard read the files the shell does and cannot disagree with it about
what is registered. It is stdlib-only on purpose: the dashboard's collector
runs in a workflow with no third-party imports.

The files replaced three bash arrays in the script. ``parse_script_roster``
reads the old ``BOOTSTRAP_ADMITTED="${BOOTSTRAP_ADMITTED:-a,b}"`` default line
out of the text of ``hack/ci-eval-pr.sh`` from a commit before the move
(``git show <commit>:hack/ci-eval-pr.sh``, for roster history). It is a
separate function from ``parse_blocking_roster`` on purpose: a reader always
knows which shape it holds, and a parser that guessed would take a comment in
the roster file that quotes the override syntax for the roster itself.

``presubmit_wall_estimate`` prices the presubmit from ``unit_cost_hint`` and
the fan-out's two phases in ``hack/ci-eval-pr.sh``, read out of the script's
text; ``--summary`` prints it beside ``PRESUBMIT_WALL_BUDGET_MINUTES``, and
``scripts/test_eval_rosters.py`` fails a roster that goes over (#3968, rule 5e).
"""

from __future__ import annotations

import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
EVAL_DIR = REPO_ROOT / "hack" / "eval"
PRESUBMIT_CASES_FILE = EVAL_DIR / "presubmit-cases.txt"
NIGHTLY_CASES_FILE = EVAL_DIR / "nightly-cases.txt"
BLOCKING_ROSTER_FILE = EVAL_DIR / "blocking-roster.txt"
# The GitLab lane's presubmit matrix (kube-agents#2394): what EVAL_FORGE=gitlab
# runs on a pull request, a subset of presubmit-cases.txt.
GITLAB_CASES_FILE = EVAL_DIR / "gitlab-cases.txt"
# The GHES lane's matrix (kube-agents#3684): what EVAL_FORGE=ghes runs, the
# same rules as the GitLab lane's.
GHES_CASES_FILE = EVAL_DIR / "ghes-cases.txt"
# The validated-capabilities suite has no roster file: a case is on its lane when its
# task file carries the bare line `suite: validated-capabilities`, and in section N
# (selectable with EVAL_VALIDATED_CAPABILITIES_PART; the lane's jobs all run every
# section) when it carries `suite_part: N`; no line is part 1. The two patterns are the
# whole grammar, the twins of VALIDATED_CAPABILITIES_SUITE_LINE_RE and
# VALIDATED_CAPABILITIES_PART_LINE_RE in hack/ci-eval-pr.sh; the validator refuses a
# task file whose YAML says the suite or the part in any other spelling, so
# what this module lists is what the shell runs.
VALIDATED_CAPABILITIES_SUITE = "validated-capabilities"
# The replay lane's extras (examples/inference-replay/eval-design.md, Rollout
# step 2): registered cases it replays beyond the presubmit's, and its safety
# cases, run live and then replayed, which leave its main matrix.
REPLAY_LANE_CASES_FILE = EVAL_DIR / "replay-lane-cases.txt"
REPLAY_LANE_SAFETY_CASES_FILE = EVAL_DIR / "replay-lane-safety-cases.txt"
# The presubmit cases a pull request's eval replays under EVAL_REPLAY_PRESUBMIT=true
# (hack/replay-proxy/README.md, "Replay in presubmits"): one case id per line, in
# the shape the replay proxy takes in REPLAY_SERVE_CASES. hack/ci-env.sh reads it
# from PULL_BASE_SHA, so a pull request cannot add itself.
REPLAY_PRESUBMIT_CASES_FILE = EVAL_DIR / "replay-presubmit-cases.txt"
REPLAY_PRESUBMIT_CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
# The fleet-audit lane's cases (#7832): what EVAL_FLEET_AUDIT_LANE=true adds to
# the nightly's main-c shard, the scheduled-audit canaries. A case here is in
# no other roster file; the script refuses one that is.
FLEET_AUDIT_LANE_CASES_FILE = EVAL_DIR / "fleet-audit-lane-cases.txt"
VALIDATED_CAPABILITIES_SUITE_LINE_RE = re.compile(r"^suite: validated-capabilities$", re.M)
VALIDATED_CAPABILITIES_PART_KEY = "suite_part"
VALIDATED_CAPABILITIES_PART_LINE_RE = re.compile(r"^suite_part: ([1-9][0-9]*)$", re.M)
VALIDATED_CAPABILITIES_DEFAULT_PART = 1
# The inject lane's exclusions (#2039): case ids the script drops from TASKS,
# each with its reason as the comment block directly above it; every matrix
# goes through the inject door, so a listed case runs on no lane.
INJECT_LANE_EXCLUSIONS_FILE = EVAL_DIR / "inject-lane-exclusions.txt"
# The lane safeguards (#2079): the verification_spec entries the script
# appends to every case it runs (#2611;
# the file keeps the inject lane's name). YAML, so this
# stdlib-only module names the path and bench/kube_agents_bench/lane.py
# reads it; scripts/test_eval_rosters.py pins its shape.
INJECT_LANE_SAFEGUARDS_FILE = EVAL_DIR / "inject-lane-safeguards.yaml"
# An issue reference a reason must carry, so every exclusion names what
# decides when it goes.
ISSUE_REFERENCE_RE = re.compile(r"#\d+")

# One case-file entry: the path the script hands to devops-bench, relative to
# bench/. Anchored, so a commented-out copy is not an entry.
CASE_ENTRY_RE = re.compile(r"^\./tasks/([A-Za-z0-9_-]+)/task\.yaml$")
# A case path anywhere on a line, comment or not: how the validator finds a
# commented-out registration, the parking state that is retired.
CASE_PATH_ANYWHERE_RE = re.compile(r"tasks/([A-Za-z0-9_-]+)/task\.yaml")
# The old script's default line, for text from before the split.
SCRIPT_ROSTER_RE = re.compile(r'BOOTSTRAP_ADMITTED="\$\{BOOTSTRAP_ADMITTED:-([^}]*)\}"')
# bench-gate accepts comma- or whitespace-separated ids in the variable.
ROSTER_SEPARATORS_RE = re.compile(r"[,\s]+")
# hack/ci-eval-pr.sh's stack_creates_cluster, read the same way: a task's
# `stack:` line, and in that stack's .tf files a google_container_cluster
# resource on a line of its own or a source of the shared modules/cluster
# module (STACK_CLUSTER_RESOURCE_RE and STACK_CLUSTER_MODULE_RE there;
# scripts/test_ci_eval_cluster_stacks.py holds the two to the same answer).
TF_ROOT = REPO_ROOT / "bench" / "tf"
TASK_STACK_RE = re.compile(r"^\s*stack:\s*[\"']?([^\"'\s]+)", re.M)
STACK_CLUSTER_RESOURCE_RE = re.compile(r'^resource\s+"google_container_cluster"', re.M)
STACK_CLUSTER_MODULE_RE = re.compile(r'^\s*source\s*=\s*"(\.\./)+modules/cluster"', re.M)


def entries(text: str) -> list[str]:
    """The non-comment, non-blank lines of one roster file, trimmed, in order."""
    out = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def read_entries(path: pathlib.Path) -> list[str]:
    return entries(path.read_text(encoding="utf-8"))


def case_names(text: str) -> list[str]:
    """The case ids of a case file's entries, in file order.

    Raises ValueError on an entry that is not a ``./tasks/<id>/task.yaml``
    path, which is what the script does too: a malformed line is a job that
    stops before it spends a cluster, not a case silently skipped.
    """
    names = []
    for entry in entries(text):
        match = CASE_ENTRY_RE.match(entry)
        if match is None:
            raise ValueError(f"{entry!r} is not a ./tasks/<id>/task.yaml path")
        names.append(match.group(1))
    return names


def commented_out_cases(text: str) -> list[str]:
    """Case ids that appear only inside comments: the retired parking state."""
    live = set(case_names(text))
    found = []
    for raw in text.splitlines():
        if "#" not in raw:
            continue
        comment = raw.split("#", 1)[1]
        for name in CASE_PATH_ANYWHERE_RE.findall(comment):
            if name not in live and name not in found:
                found.append(name)
    return found


def parse_blocking_roster(text: str) -> list[str]:
    """Case ids of the blocking roster file: one id per line, ``#`` comments.

    Comments are stripped before anything is read, so a comment that quotes
    the ``BOOTSTRAP_ADMITTED`` override syntax cannot become the roster.
    """
    return entries(text)


def parse_script_roster(text: str) -> list[str]:
    """Case ids of the ``BOOTSTRAP_ADMITTED`` default line in pre-split script text.

    For ``hack/ci-eval-pr.sh`` as it stood before 2026-09-15, where the
    roster was the variable's default. Split the way bench-gate splits the
    variable (comma or whitespace). Raises ValueError when the text carries no
    such line, so a caller that hands it a roster file by mistake hears about
    it rather than getting an empty roster.
    """
    match = SCRIPT_ROSTER_RE.search(text)
    if match is None:
        raise ValueError("no BOOTSTRAP_ADMITTED default line in the text")
    return [name for name in ROSTER_SEPARATORS_RE.split(match.group(1)) if name]


def presubmit_cases(path: pathlib.Path = PRESUBMIT_CASES_FILE) -> list[str]:
    return case_names(path.read_text(encoding="utf-8"))


def nightly_cases(path: pathlib.Path = NIGHTLY_CASES_FILE) -> list[str]:
    return case_names(path.read_text(encoding="utf-8"))


def blocking_roster(path: pathlib.Path = BLOCKING_ROSTER_FILE) -> list[str]:
    return parse_blocking_roster(path.read_text(encoding="utf-8"))


def gitlab_cases(path: pathlib.Path = GITLAB_CASES_FILE) -> list[str]:
    return case_names(path.read_text(encoding="utf-8"))


def ghes_cases(path: pathlib.Path = GHES_CASES_FILE) -> list[str]:
    return case_names(path.read_text(encoding="utf-8"))


def fleet_audit_lane_cases(path: pathlib.Path = FLEET_AUDIT_LANE_CASES_FILE) -> list[str]:
    return case_names(path.read_text(encoding="utf-8"))


def replay_presubmit_cases(path: pathlib.Path = REPLAY_PRESUBMIT_CASES_FILE) -> list[str]:
    """Case ids of the presubmit replay list, in file order.

    Raises ValueError on an entry that is not a case id, as hack/ci-env.sh's
    resolve_replay_presubmit_cases refuses it.
    """
    names = entries(path.read_text(encoding="utf-8"))
    for name in names:
        if not REPLAY_PRESUBMIT_CASE_ID_RE.match(name):
            raise ValueError(f"{name!r} is not a case id")
    return names


def suite_part(text: str) -> int:
    """The part a task file's text puts its case in: the N of its bare
    ``suite_part: N`` line, VALIDATED_CAPABILITIES_DEFAULT_PART without one."""
    match = VALIDATED_CAPABILITIES_PART_LINE_RE.search(text)
    return int(match.group(1)) if match else VALIDATED_CAPABILITIES_DEFAULT_PART


def replay_lane_cases(
    presubmit: pathlib.Path = PRESUBMIT_CASES_FILE,
    extras: pathlib.Path = REPLAY_LANE_CASES_FILE,
    safety: pathlib.Path = REPLAY_LANE_SAFETY_CASES_FILE,
) -> list[str]:
    """The replay lane's matrix before its safety cases, as the script's
    ``replay_lane_matrix`` derives it: the presubmit's cases, then the extras',
    less the safety list's (absent file: none), each once, in that order."""
    skip = set(case_names(safety.read_text(encoding="utf-8"))) if safety.is_file() else set()
    out = []
    for path in (presubmit, extras):
        for name in case_names(path.read_text(encoding="utf-8")):
            if name not in skip and name not in out:
                out.append(name)
    return out


def validated_capabilities_cases(tasks_dir: pathlib.Path | None = None) -> list[str]:
    """Case ids whose task file carries the bare suite line, in case-id order
    (the order the shell's ``LC_ALL=C sort`` gives the same names). A task
    file that cannot be read is left out here; the validator reports it."""
    tasks_dir = TASKS_DIR if tasks_dir is None else tasks_dir
    names = []
    # Sorted by case id, the shell's `sort -t/ -k2,2`: sorting the paths
    # would put `foo-bar` before `foo` (`-` sorts before `/`), the shell's
    # field sort and this key agree. The text is read with newline="" so a
    # CRLF file keeps its `\r` and the bare-line regex does not match it,
    # as grep does not; the validator reports the spelling.
    for task in sorted(tasks_dir.glob("*/task.yaml"), key=lambda path: path.parent.name):
        text = _task_text(task)
        if text is not None and VALIDATED_CAPABILITIES_SUITE_LINE_RE.search(text):
            names.append(task.parent.name)
    return names


def _task_text(task: pathlib.Path) -> str | None:
    """A task file's text as the shell sees it (line endings kept); None when
    it cannot be read, which the validator reports on its own."""
    try:
        with task.open(encoding="utf-8", newline="") as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError):
        return None


def suite_parts(tasks_dir: pathlib.Path | None = None) -> dict[int, list[str]]:
    """Case ids of the suite by part, each list in case-id order; a part
    nobody names is absent, since the script refuses to run it."""
    tasks_dir = TASKS_DIR if tasks_dir is None else tasks_dir
    parts: dict[int, list[str]] = {}
    for name in validated_capabilities_cases(tasks_dir):
        part = suite_part(_task_text(tasks_dir / name / "task.yaml") or "")
        parts.setdefault(part, []).append(name)
    return parts


def parse_lane_exclusions(text: str) -> dict[str, str]:
    """Case ids of a lane-exclusion file, each with the reason above it.

    The shape is the blocking roster's -- one id per line, ``#`` comments --
    plus a convention the reason test enforces: the comment lines directly
    above an entry (up to the previous blank line or entry) are its reason.
    A header comment separated from the first entry by a blank line is not a
    reason. The shell reads only the ids, exactly as ``entries`` does; this
    parser exists so the roster test can hold every exclusion to a reason.
    """
    reasons: dict[str, str] = {}
    pending: list[str] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            pending = []
            continue
        if stripped.startswith("#"):
            # One marker only: a reason that opens with an issue number
            # (`# #2039: ...`, or `##2039` by mistake) keeps its `#`.
            pending.append(stripped[1:].strip())
            continue
        case = stripped.split("#", 1)[0].strip()
        reasons[case] = " ".join(part for part in pending if part)
        pending = []
    return reasons


def inject_lane_exclusions(path: pathlib.Path = INJECT_LANE_EXCLUSIONS_FILE) -> dict[str, str]:
    return parse_lane_exclusions(path.read_text(encoding="utf-8"))


# The nightly file's last section opens with this line (#3495). Entries above
# it are frozen in the order they landed; entries below it are kept in case-id
# order, each with its reason as the comment lines directly above it, so two
# pull requests that each add a case land on different lines.
NIGHTLY_SORTED_SECTION_MARKER = "# ── New cases, sorted by case id"


def split_nightly(text: str) -> tuple[list[str], list[str], str]:
    """The nightly file's case ids above and below the sorted-section marker,
    and the text from the marker on.

    Raises ValueError when the marker is missing or appears twice, because the
    roster test's two halves (an exact pin above, order and reasons below)
    only mean something with exactly one boundary.
    """
    lines = text.splitlines(keepends=True)
    at = [i for i, line in enumerate(lines) if line.startswith(NIGHTLY_SORTED_SECTION_MARKER)]
    if len(at) != 1:
        raise ValueError(
            f"expected one {NIGHTLY_SORTED_SECTION_MARKER!r} line in the nightly file, found {len(at)}")
    head, tail = "".join(lines[:at[0]]), "".join(lines[at[0]:])
    return case_names(head), case_names(tail), tail


# ─── The presubmit's wall time, estimated (#3968, rule 5e) ──────────────────
# The fan-out in hack/ci-eval-pr.sh, priced from the script's own numbers so
# the two cannot disagree: unit_cost_hint's per-case seconds, the default
# EVAL_TASK_PARALLELISM and the GitHub-write settle. Read out of the script's
# text, the way parse_script_roster reads the old roster line.
CI_EVAL_SCRIPT = REPO_ROOT / "hack" / "ci-eval-pr.sh"
TASKS_DIR = REPO_ROOT / "bench" / "tasks"
COST_HINT_FUNCTION_RE = re.compile(r"^unit_cost_hint\(\) \{\n(.*?)^\}$", re.MULTILINE | re.DOTALL)
COST_HINT_ARM_RE = re.compile(r"^\s*([A-Za-z0-9_*|\s-]+?)\)\s*echo\s+(\d+)\s*;;", re.MULTILINE)
DEFAULT_ARM = "*"
# hack/ci-eval-pr.sh's deferred_case_rep_seconds: the cases the fan-out runs outside its lanes
# once the install's own first-run stage is done, each with its seconds per repetition then.
DEFERRED_FUNCTION_RE = re.compile(r"^deferred_case_rep_seconds\(\) \{[^\n]*\n(.*?)^\}$", re.MULTILINE | re.DOTALL)
# hack/ci-eval-pr.sh's unit_state_lock: which cases share a state lock. A deferred case that
# shares one with another case in the matrix is not deferred (deferred_cases_for_matrix).
STATE_LOCK_FUNCTION_RE = re.compile(r"^unit_state_lock\(\) \{[^\n]*\n(.*?)^\}$", re.MULTILINE | re.DOTALL)
STATE_LOCK_ARM_RE = re.compile(r'^\s*([A-Za-z0-9_|\s-]+?)\)\s*echo\s+"([A-Za-z0-9_-]+)"\s*;;', re.MULTILINE)
# When a deferred case can start: the latest the install's own first-run chain ended after the
# fan-out began on the 2026-11-10 presubmits (52-115 minutes, median 69; #5570), the figure
# oobe-first-run-audits' stack sizes its own wait from.
DEFERRED_READY_SECONDS = 115 * 60
PARALLELISM_RE = re.compile(r'^EVAL_TASK_PARALLELISM="\$\{EVAL_TASK_PARALLELISM:-(\d+)\}"', re.MULTILINE)
SETTLE_RE = re.compile(r"^readonly EVAL_GITHUB_WRITE_SETTLE_SECONDS=(\d+)$", re.MULTILINE)
REPETITIONS_RE = re.compile(r'^EVAL_REPETITIONS="\$\{EVAL_REPETITIONS:-(\d+)\}"', re.MULTILINE)
# The check types that request a pull request, as
# bench/kube_agents_bench/lane.py's REQUESTING_CHECK_TYPES names them. A
# case with such a leaf, or with a `requested_pull_requests:` key of its own,
# runs in the fan-out's serial second phase.
# scripts/test_eval_rosters.py holds this text read to lane.py's YAML one.
REQUESTING_CHECK_RE = re.compile(r"\btype:\s*[\"']?(pull_request_opened|pull_request_diff_contains)\b")
# Build, deploy and lease, outside the fan-out: "~15min of build and deploy
# outside it" in hack/ci-eval-pr.sh's 2026-09-22 note on the green presubmits.
PRESUBMIT_FIXED_OVERHEAD_SECONDS = 15 * 60
# The ceiling on the estimate below, in minutes. A roster edit that pushes the
# estimate past it fails scripts/test_eval_rosters.py, and the pull request
# either re-measures the hints it relies on or raises this number on purpose.
# docs/eval-gate-roster.md, "The five rules a seat meets", rule (e), says why
# it is 200. Priced at the script's default EVAL_REPETITIONS, the presubmit's.
PRESUBMIT_WALL_BUDGET_MINUTES = 210  # TEMPORARY (200 before merge): one held-out seat for #10643's eval evidence


def parse_cost_hints(script_text: str) -> tuple[dict[str, int], int]:
    """unit_cost_hint's case arms as {case id: seconds}, and its default."""
    m = COST_HINT_FUNCTION_RE.search(script_text)
    if not m:
        raise ValueError("no unit_cost_hint() function in the script")
    body = "\n".join(line for line in m.group(1).splitlines() if not line.lstrip().startswith("#"))
    hints: dict[str, int] = {}
    default = None
    for arm in COST_HINT_ARM_RE.finditer(body):
        for name in (part.strip() for part in arm.group(1).split("|")):
            if name == DEFAULT_ARM:
                default = int(arm.group(2))
            elif name:
                hints.setdefault(name, int(arm.group(2)))  # first arm wins, as in `case`
    if default is None:
        raise ValueError("unit_cost_hint() has no default arm")
    return hints, default


def _function_arms(function_re: re.Pattern, arm_re: re.Pattern, script_text: str, what: str) -> dict[str, str]:
    """A shell function's `case` arms as {case id: echoed value}, comments skipped; the first
    arm naming a case wins, as in `case`."""
    m = function_re.search(script_text)
    if not m:
        raise ValueError(f"no {what}() function in the script")
    body = "\n".join(line for line in m.group(1).splitlines() if not line.lstrip().startswith("#"))
    arms: dict[str, str] = {}
    for arm in arm_re.finditer(body):
        for name in (part.strip() for part in arm.group(1).split("|")):
            if name:
                arms.setdefault(name, arm.group(2))
    return arms


def parse_deferred_cases(script_text: str) -> dict[str, int]:
    """deferred_case_rep_seconds's case arms as {case id: seconds per repetition}."""
    arms = _function_arms(DEFERRED_FUNCTION_RE, COST_HINT_ARM_RE, script_text, "deferred_case_rep_seconds")
    return {name: int(seconds) for name, seconds in arms.items()}


def parse_state_locks(script_text: str) -> dict[str, str]:
    """unit_state_lock's case arms as {case id: lock name}."""
    return _function_arms(STATE_LOCK_FUNCTION_RE, STATE_LOCK_ARM_RE, script_text, "unit_state_lock")


def deferred_in(cases: list[str], script_text: str) -> dict[str, int]:
    """The cases of a matrix the fan-out defers, as hack/ci-eval-pr.sh's
    deferred_cases_for_matrix picks them from the matrix's own cases, with their seconds per
    repetition: a case deferred_case_rep_seconds names, unless another case in the matrix
    shares its state lock. (The script also keeps a second-phase case and a replay-lane safety
    case in its phase; neither is a deferred case today, and test_eval_rosters holds that.)"""
    rep_seconds, locks = parse_deferred_cases(script_text), parse_state_locks(script_text)
    deferred = {}
    for case in cases:
        if case not in rep_seconds:
            continue
        lock = locks.get(case)
        if lock and any(other != case and locks.get(other) == lock for other in cases):
            continue
        deferred[case] = rep_seconds[case]
    return deferred


def _script_number(pattern: re.Pattern, script_text: str, what: str) -> int:
    m = pattern.search(script_text)
    if not m:
        raise ValueError(f"no {what} in the script")
    return int(m.group(1))


# The first prompt lines that make a case a stopped ask
# (bench/kube_agents_bench/stop_hook.py, STOP_DIRECTIVE, MID_TURN_DIRECTIVE
# and CARD_WAIT_DIRECTIVE). hack/ci-eval-pr.sh's unit_phase runs a stopped ask in
# the serial second phase beside the requesting cases;
# scripts/test_eval_rosters.py holds this text read to
# stop_hook.is_stopped_ask.
STOP_DIRECTIVE = "[bench:stop-after-first-card]"
MID_TURN_DIRECTIVE = "[bench:stop-mid-turn]"
CARD_WAIT_DIRECTIVE = "[bench:stop-in-card-wait]"


def is_stopped_ask(case: str, tasks_dir: pathlib.Path = TASKS_DIR) -> bool:
    """Whether the case's task.yaml carries a stop directive outside a comment."""
    text = (tasks_dir / case / "task.yaml").read_text(encoding="utf-8")
    return any(
        directive in line.split("#", 1)[0]
        for line in text.splitlines()
        for directive in (STOP_DIRECTIVE, MID_TURN_DIRECTIVE, CARD_WAIT_DIRECTIVE)
    )


# A case that declares `writes_alone: true` at its top level runs in the
# serial second phase as well (bench/kube_agents_bench/lane.py, WRITES_ALONE_KEY;
# unit_phase reads it through STOPPED_ASK_CASES); scripts/test_eval_rosters.py
# holds this text read to lane.runs_alone.
WRITES_ALONE_RE = re.compile(r"^writes_alone:\s*true\s*$")
# The task's own total of requested pull requests (bench/kube_agents_bench/lane.py's
# REQUESTED_KEY), for a case that opens more than its checks grade.
REQUESTED_PULL_REQUESTS_RE = re.compile(r"^requested_pull_requests:\s*(0|[1-9][0-9]*)\s*$")


def declares_writes_alone(case: str, tasks_dir: pathlib.Path = TASKS_DIR) -> bool:
    """Whether the case's task.yaml declares ``writes_alone: true`` at its top level."""
    text = (tasks_dir / case / "task.yaml").read_text(encoding="utf-8")
    return any(WRITES_ALONE_RE.match(line.split("#", 1)[0].rstrip()) for line in text.splitlines())


def runs_alone(case: str, tasks_dir: pathlib.Path = TASKS_DIR) -> bool:
    """Whether the case runs in the serial phase without requesting a pull
    request: a stopped ask, or a ``writes_alone`` case (lane.runs_alone)."""
    return is_stopped_ask(case, tasks_dir) or declares_writes_alone(case, tasks_dir)


def declared_pull_requests_in(text: str) -> int:
    """The count a task file's text declares under ``requested_pull_requests``
    on a top-level line; 0 when no such line."""
    for line in text.splitlines():
        m = REQUESTED_PULL_REQUESTS_RE.match(line.split("#", 1)[0].rstrip())
        if m:
            return int(m.group(1))
    return 0


def declared_pull_requests(case: str, tasks_dir: pathlib.Path = TASKS_DIR) -> int:
    """The count the case's task.yaml declares under ``requested_pull_requests``; 0 when absent."""
    return declared_pull_requests_in((tasks_dir / case / "task.yaml").read_text(encoding="utf-8"))


def requests_a_pull_request(case: str, tasks_dir: pathlib.Path = TASKS_DIR) -> bool:
    """Whether the case requests a pull request: its own checks, or its own
    ``requested_pull_requests`` key."""
    if declared_pull_requests(case, tasks_dir) > 0:
        return True
    text = (tasks_dir / case / "task.yaml").read_text(encoding="utf-8")
    return any(REQUESTING_CHECK_RE.search(line.split("#", 1)[0]) for line in text.splitlines())


def task_stack(case: str, tasks_dir: pathlib.Path = TASKS_DIR) -> str:
    """The stack the case's task.yaml names, relative to bench/tf; empty for none."""
    match = TASK_STACK_RE.search((tasks_dir / case / "task.yaml").read_text(encoding="utf-8"))
    return match.group(1) if match else ""


def stack_creates_cluster(stack: str, reuse: bool = False, tf_root: pathlib.Path = TF_ROOT) -> bool:
    """Whether the stack creates a GKE cluster: the script's stack_creates_cluster.
    ``reuse`` is a run that points the shared module at a seeded cluster."""
    if not stack:
        return False
    text = "".join(p.read_text(encoding="utf-8") for p in sorted((tf_root / stack).glob("*.tf")))
    return bool(STACK_CLUSTER_RESOURCE_RE.search(text)) or (not reuse and bool(STACK_CLUSTER_MODULE_RE.search(text)))


def creates_cluster(case: str, tasks_dir: pathlib.Path = TASKS_DIR, tf_root: pathlib.Path = TF_ROOT) -> bool:
    """Whether the case's stack can create a cluster on some run (no seeded
    reuse), which puts it in the fan-out's last phase (unit_phase 3)."""
    return stack_creates_cluster(task_stack(case, tasks_dir), reuse=False, tf_root=tf_root)


def presubmit_wall_estimate() -> dict[str, object]:
    """The presubmit's wall time from the hints, in seconds, by phase.

    Phase one runs every unit of a case that requests nothing, EVAL_TASK_PARALLELISM
    at a time, and a case's own repetitions one after another on its task
    lock: it takes the longer of the lane time spread over the lanes and the
    longest case's chain. Phase two runs the units of the cases that request a
    pull request, of the stopped asks and of the ``writes_alone`` cases
    (unit_phase in the script), one at a
    time after phase one has drained, each after the settle, so it adds
    straight onto the job. Every presubmit case counts, held-out seats too,
    because they run, and the inject lane's exclusions are not taken off.
    Not modelled: the launch stagger, a unit holding a lane while it waits on
    its task lock, and locks shared across cases (the infra lock a stack case
    takes, an audit stream's lock); a seat with a stack would cost more than
    this says. A hint is a launch-order price, not a measurement, so this is
    the hints' answer, not a prediction of any one run. Priced at the
    script's default EVAL_REPETITIONS, whatever ``--repetitions`` says, since
    that is what the presubmit runs and what the budget is set against.

    A deferred case (``deferred_in``) takes no lane: it starts once the install's own first-run
    chain is done, DEFERRED_READY_SECONDS into the fan-out at the latest measured, and runs its
    repetitions one after another at its own per-repetition price, beside both phases. It adds
    only what of that runs past the end of phase two (``deferred tail``), nothing while the
    phases outlast it.
    """
    script = CI_EVAL_SCRIPT.read_text(encoding="utf-8")
    repetitions = _script_number(REPETITIONS_RE, script, "EVAL_REPETITIONS default")
    hints, default = parse_cost_hints(script)
    parallelism = _script_number(PARALLELISM_RE, script, "EVAL_TASK_PARALLELISM default")
    settle = _script_number(SETTLE_RE, script, "EVAL_GITHUB_WRITE_SETTLE_SECONDS")
    deferred = deferred_in(presubmit_cases(), script)
    first, second = [], []
    for case in presubmit_cases():
        if case in deferred:
            continue
        serial = requests_a_pull_request(case) or runs_alone(case)
        (second if serial else first).append(case)
    chain = {case: hints.get(case, default) * repetitions for case in presubmit_cases()}
    phase_one = max(-(-sum(chain[c] for c in first) // parallelism), max((chain[c] for c in first), default=0))
    phase_two = sum(chain[c] + settle * repetitions for c in second)
    deferred_end = DEFERRED_READY_SECONDS + sum(seconds * repetitions for seconds in deferred.values()) if deferred else 0
    deferred_tail = max(0, deferred_end - (phase_one + phase_two))
    return {
        "phase one": phase_one,
        "phase two": phase_two,
        "deferred tail": deferred_tail,
        "overhead": PRESUBMIT_FIXED_OVERHEAD_SECONDS,
        "total": phase_one + phase_two + deferred_tail + PRESUBMIT_FIXED_OVERHEAD_SECONDS,
        "deferred": sorted(deferred),
        "requesting": second,
        "parallelism": parallelism,
        "repetitions": repetitions,
    }


def summary(repetitions: int = 3) -> dict[str, int]:
    """Each roster file's size and the nightly matrix's, computed from the
    files: the totals the lists' comments used to carry by hand (#3495); and
    the presubmit's estimated wall time against its budget (#3968)."""
    presubmit, nightly = presubmit_cases(), nightly_cases()
    wall = presubmit_wall_estimate()
    return {
        "presubmit cases": len(presubmit),
        "blocking roster": len(blocking_roster()),
        "nightly-only cases": len(nightly),
        "nightly matrix cases": len(presubmit) + len(nightly),
        "nightly matrix units": (len(presubmit) + len(nightly)) * repetitions,
        "presubmit units": len(presubmit) * repetitions,
        "gitlab lane cases": len(gitlab_cases()),
        "ghes lane cases": len(ghes_cases()),
        "replay lane cases, before safety cases": len(replay_lane_cases()),
        "fleet-audit lane cases": len(fleet_audit_lane_cases()),
        "inject lane exclusions": len(inject_lane_exclusions()),
        "presubmit serial-phase cases": len(wall["requesting"]),
        "presubmit wall estimate, minutes": -(-wall["total"] // 60),
        "presubmit wall budget, minutes": PRESUBMIT_WALL_BUDGET_MINUTES,
        "validated-capabilities cases": len(validated_capabilities_cases()),
        "validated-capabilities parts": len(suite_parts()),
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--summary", action="store_true",
                        help="print each roster's case count, the matrix sizes and the presubmit's estimated "
                             "wall time against its budget")
    def positive(value: str) -> int:
        if not value.isdigit() or int(value) < 1:
            raise argparse.ArgumentTypeError(f"must be a positive integer, got {value!r}")
        return int(value)

    parser.add_argument("--repetitions", type=positive, default=3,
                        help="repetitions a unit count assumes (EVAL_REPETITIONS, default 3). The matrix "
                             "is the default lane's whole nightly, before inject-lane exclusions or "
                             "EVAL_NIGHTLY_PART. The presubmit wall estimate ignores it: it is priced "
                             "at the script's default, which the presubmit runs")
    args = parser.parse_args(argv)
    if not args.summary:
        parser.print_help()
        return 2
    for name, value in summary(args.repetitions).items():
        print(f"{name}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
