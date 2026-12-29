"""The roster loading and the nightly tier switch are model-free shell, so they are testable here.

`hack/ci-eval-pr.sh` builds its task matrix from the files under hack/eval/
(#1546): presubmit-cases.txt into TASKS, nightly-cases.txt into
NIGHTLY_TASKS, the task files carrying the bare line `suite: validated-capabilities`
into VALIDATED_CAPABILITIES_TASKS, blocking-roster.txt into BOOTSTRAP_ADMITTED's default. Then
EVAL_TIER selects the matrix: unset or "presubmit" runs exactly TASKS,
"nightly" appends NIGHTLY_TASKS, "validated-capabilities" runs VALIDATED_CAPABILITIES_TASKS
alone, and anything else stops the job before it spends a cluster. The properties below are exercised against the REAL text
lifted out of the script, run over the REAL files, in the same style as
test_ci_eval_fanout.py:

  - the shell and scripts/eval_rosters.py read the files to the same arrays,
    so the lints and the dashboard cannot disagree with the job about what
    runs and what blocks;
  - dormancy: with EVAL_TIER unset the matrix is byte-for-byte the presubmit
    file, so every existing job is untouched by the tier existing;
  - the superset: EVAL_TIER=nightly is the presubmit file then the nightly
    file, in order -- presubmit cases run in the nightly identically, and the
    appended tail is what the nightly adds, nothing reordered, nothing
    dropped;
  - a typo'd tier fails loudly rather than silently running the wrong matrix;
  - EVAL_NIGHTLY_PART splits the nightly into the cases that request a pull
    request ("writers") and the rest ("main"), unset or "all" changes
    nothing, and a typo, a part outside the nightly or an empty part stops
    the job;
  - a missing file, a malformed line, a path with no case behind it, a
    nightly entry that is also a presubmit one, a roster name outside the
    presubmit, and an empty presubmit file each stop the job with a message
    naming the file, rather than running a wrong matrix and reporting green;
  - the arrays are disjoint and every entry resolves to a real case
    directory -- an entry in both would run one task's repetitions twice per
    nightly (double-counted by the gate and racing its own task lock across
    two queue slots), and a path typo would grade MISSING every night while
    looking registered to the lint.

scripts/test_task_registration.py owns the registration half (a nightly entry
counts as registered; the retired commented-out state is a finding);
scripts/test_eval_rosters.py pins the arrays to the sets the script carried
before the split.
"""

import functools
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import eval_rosters
import validate_bench_cases
from test_eval_rosters import INJECT_LANE_REQUESTING

# The cases that declare `writes_alone: true`: the part step files them with
# the writers, beside the requesting cases, on every transport.
WRITES_ALONE = sorted(c for c in eval_rosters.presubmit_cases() + eval_rosters.nightly_cases() if eval_rosters.declares_writes_alone(c))
# The stopped asks, which the lane step names at run time (STOPPED_ASK_CASES)
# and the part step files with the writers; read the way the harness reads
# them (scripts/test_eval_rosters.py holds the text read to stop_hook's).
STOPPED_ASKS = sorted(c for c in eval_rosters.presubmit_cases() + eval_rosters.nightly_cases() if eval_rosters.is_stopped_ask(c))
WRITERS = sorted(set(INJECT_LANE_REQUESTING) | set(WRITES_ALONE) | set(STOPPED_ASKS))
MAIN_SHARDS = ("main-a", "main-b", "main-c", "main-d", "main-e")
MAIN_LISTS = tuple(f"nightly-main-{s}.txt" for s in "bcde")
WRITERS_THIRDS = ("writers-a", "writers-b", "writers-c")

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "hack" / "ci-eval-pr.sh"
HACK_DIR = REPO_ROOT / "hack"
BENCH_DIR = REPO_ROOT / "bench"
TASKS_DIR = BENCH_DIR / "tasks"
TF_ROOT = BENCH_DIR / "tf"
STACK_SOURCE_SUFFIXES = {".tf", ".py", ".sh"}
# A stack that writes the Platform Agent's cron roster: it marks a job due
# with Hermes' trigger_job, or pauses or resumes one through the CLI. A match
# on the stack's text, so a stack that writes the roster another way is not
# seen until this pattern names that way.
ROSTER_WRITE = re.compile(r'trigger_job|"cron", *"(?:pause|resume)"')
# The cases of the nightly's main part whose stacks do, in full: a new one
# fails the test below until it is listed here. infra_lock_exempt's comment
# in the script names their stacks and is kept by hand.
ROSTER_WRITERS = (
    "fleet-audit-scheduled-ai-security-run-files-the-finding",
    "fleet-audit-scheduled-cost-run-files-the-finding",
    "fleet-audit-scheduled-drift-run-files-the-finding",
    "fleet-audit-scheduled-gce-compute-run-files-the-finding",
    "fleet-audit-scheduled-networking-run-files-the-finding",
    "fleet-audit-scheduled-obtainability-run-files-the-finding",
    "fleet-audit-scheduled-patch-run-files-the-finding",
    "fleet-audit-scheduled-stockout-prevention-run-files-the-finding",
    "fleet-audit-unchanged-manifest-skips-synthesis",
    "oobe-first-run-audits",
)


def lifted_block(pattern: str) -> str:
    """A block of the script as written, lifted by regex."""
    src = SCRIPT.read_text(encoding="utf-8")
    match = re.search(pattern, src, re.DOTALL | re.MULTILINE)
    if match is None:  # pragma: no cover - a reshape should say so loudly
        raise AssertionError(f"pattern {pattern!r} not found in {SCRIPT}")
    return match.group(0)


def roster_constants() -> str:
    files = lifted_block(r"^readonly EVAL_PRESUBMIT_CASES_FILE=[^\n]*\n(?:readonly EVAL_[A-Z_]+_FILE=[^\n]*\n)*")
    lines = lifted_block(r"^readonly VALIDATED_CAPABILITIES_SUITE_LINE_RE=[^\n]*\n(?:readonly VALIDATED_CAPABILITIES_[A-Z_]+=[^\n]*\n)+")
    return files + lines


def matrix_section() -> str:
    """Section 6 through the tier switch: the reader functions, both case
    arrays, the presubmit name list and EVAL_TIER's case statement."""
    return lifted_block(r"^# 6\. Task Matrix Execution Loop\n.*?^esac$")


def roster_block() -> str:
    """The blocking roster's read, subset check and export."""
    return lifted_block(r"^BLOCKING_ROSTER_ENTRIES=.*?^export BOOTSTRAP_ADMITTED=[^\n]*")


# The variables that shape the matrix, scrubbed from the developer's
# environment under every lifted-shell run, so a shell with one of them
# exported (EVAL_FORGE=gitlab for a local GitLab eval, say) does not turn the
# default-matrix assertions into the lane's.
MATRIX_SHAPING = ("AGENT_TRANSPORT", "EVAL_TIER", "EVAL_NIGHTLY_PART", "EVAL_VALIDATED_CAPABILITIES_PART", "BOOTSTRAP_ADMITTED", "EVAL_FORGE")


def clean_env(env: dict | None = None) -> dict:
    return {**{k: v for k, v in os.environ.items() if k not in MATRIX_SHAPING}, **(env or {})}


def run_bash(body: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + body],
        capture_output=True,
        text=True,
        check=False,
        env=clean_env(env),
    )


PRINT_ARRAYS = (
    'printf "TASK %s\\n" "${TASKS[@]}"\n'
    'printf "NIGHTLY %s\\n" "${NIGHTLY_TASKS[@]}"\n'
    'printf "ROSTER %s\\n" "${BOOTSTRAP_ADMITTED}"\n'
    # The `+` form: an empty array is unbound under `set -u` on bash 3.2.
    'for c in ${VALIDATED_CAPABILITIES_TASKS[@]+"${VALIDATED_CAPABILITIES_TASKS[@]}"}; do printf "CERT %s\\n" "$c"; done\n'
)


def load_matrix(env: dict | None = None, hack_dir: pathlib.Path = HACK_DIR, bench_dir: pathlib.Path = BENCH_DIR) -> subprocess.CompletedProcess:
    """The real loading code over the files under `hack_dir`/eval and the
    task files under `bench_dir`/tasks; the real bench/ by default, so entries
    resolve against real cases."""
    section = matrix_section().replace('BENCH_DIR="${SCRIPT_DIR}/../bench"', f'BENCH_DIR="{bench_dir}"')
    body = "\n".join([f'SCRIPT_DIR="{hack_dir}"', roster_constants(), section, roster_block(), PRINT_ARRAYS])
    return run_bash(body, env)


def lines_tagged(result: subprocess.CompletedProcess, tag: str) -> list[str]:
    return [line[len(tag) + 1 :] for line in result.stdout.splitlines() if line.startswith(tag + " ")]


def presubmit_entries() -> list[str]:
    return [f"./tasks/{name}/task.yaml" for name in eval_rosters.presubmit_cases()]


def nightly_entries() -> list[str]:
    return [f"./tasks/{name}/task.yaml" for name in eval_rosters.nightly_cases()]


# A roster corpus far past a pipe buffer (64 KiB on Linux), with the entry
# under test on its first line. `printf … | grep -q` over it is red every
# time: grep exits on the first line, printf dies of SIGPIPE on the rest,
# and under pipefail the pipeline reads as "no match" whichever way round
# the check is written. tests/test_release_common.py holds the same shape
# for scripts/release/common.sh.
OVERSIZED_ROSTER_BYTES = 400_000
OVERSIZED_ENTRY = "./tasks/oversized-roster-probe/task.yaml"


def validated_capabilities_one_lane_check() -> str:
    """The validated-capabilities tier's loop refusing an entry the presubmit or the
    nightly also names."""
    return lifted_block(r"^for ENTRY in \$\{VALIDATED_CAPABILITIES_TASKS\[@\]\+.*?^done$")


def gitlab_lane_registration_check() -> str:
    """The GitLab lane's loop refusing an entry neither roster names."""
    return lifted_block(r'^  for ENTRY in "\$\{GITLAB_LANE_TASKS\[@\]\}"; do\n.*?^  done$')


def run_roster_check_over_an_oversized_corpus(check: str, tasks_array: str) -> subprocess.CompletedProcess:
    """`check` with `tasks_array` holding OVERSIZED_ENTRY alone, over a
    presubmit roster that names the entry on its first line and runs
    OVERSIZED_ROSTER_BYTES past it; the script's file-name variables are
    stand-ins, read only by the error text."""
    body = "\n".join(
        [
            f'big="$(head -c {OVERSIZED_ROSTER_BYTES} /dev/zero | tr "\\0" "y")"',
            f"PRESUBMIT_ENTRIES=\"{OVERSIZED_ENTRY}\"$'\\n'\"${{big}}\"",
            'NIGHTLY_ENTRIES=""',
            "PRESUBMIT_CASES_FILE=presubmit-cases.txt",
            "NIGHTLY_CASES_FILE=nightly-cases.txt",
            "LANE_CASES_FILE=gitlab-cases.txt",
            "EVAL_FORGE=gitlab",
            f'{tasks_array}=("{OVERSIZED_ENTRY}")',
            check,
            "echo CHECK-PASSED",
        ]
    )
    return run_bash(body)


class ShellAndPythonAgreeTest(unittest.TestCase):
    def test_the_shell_builds_the_arrays_the_python_parse_reads(self):
        result = load_matrix({"EVAL_TIER": "presubmit"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "TASK"), presubmit_entries())
        self.assertEqual(lines_tagged(result, "NIGHTLY"), nightly_entries())
        self.assertEqual(lines_tagged(result, "ROSTER"), [",".join(eval_rosters.blocking_roster())])
        self.assertEqual(
            lines_tagged(result, "CERT"),
            [f"./tasks/{name}/task.yaml" for name in eval_rosters.validated_capabilities_cases()],
            "the shell's grep over the task files and the Python read list the same suite in the same order",
        )

    def test_the_env_override_of_the_roster_still_wins(self):
        result = load_matrix({"BOOTSTRAP_ADMITTED": "x-probe,y-probe"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "ROSTER"), ["x-probe,y-probe"])


class TierSwitchTest(unittest.TestCase):
    def test_unset_tier_is_exactly_the_presubmit_matrix(self):
        result = load_matrix()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            lines_tagged(result, "TASK"),
            presubmit_entries(),
            "with EVAL_TIER unset the matrix must be the presubmit file -- every existing job runs this configuration",
        )

    def test_presubmit_tier_is_exactly_the_presubmit_matrix(self):
        result = load_matrix({"EVAL_TIER": "presubmit"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "TASK"), presubmit_entries())

    def test_nightly_tier_appends_the_nightly_tail_in_order(self):
        result = load_matrix({"EVAL_TIER": "nightly"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            lines_tagged(result, "TASK"),
            presubmit_entries() + nightly_entries(),
            "nightly must be presubmit-then-nightly, in file order: the gate's reporting order is the array's order",
        )
        self.assertIn(f"EVAL_TIER=nightly: {len(nightly_entries())} nightly-only task(s) join the matrix", result.stdout)

    def test_an_unknown_tier_fails_loudly(self):
        result = load_matrix({"EVAL_TIER": "nigthly"})
        self.assertNotEqual(result.returncode, 0, "a typo'd EVAL_TIER must stop the job, not silently run the presubmit matrix under a nightly's name")
        self.assertIn("EVAL_TIER must be", result.stderr)
        self.assertIn("nigthly", result.stderr)

    def test_the_nightly_file_is_nonempty(self):
        # A tier that appends nothing is a job that costs a Boskos lease to
        # rerun the presubmit at midnight; if every nightly case graduates
        # or is retired, delete the tier rather than leaving it vacuous.
        self.assertTrue(nightly_entries(), "hack/eval/nightly-cases.txt parsed to no entries")


class RefusalTest(unittest.TestCase):
    """Each way a roster file can be wrong stops the job, naming the file."""

    def scratch(self, mutate) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            hack = pathlib.Path(tmp) / "hack"
            shutil.copytree(HACK_DIR / "eval", hack / "eval")
            mutate(hack / "eval")
            return load_matrix({"EVAL_TIER": "nightly"}, hack_dir=hack)

    def assert_refused(self, result, *needles):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("TASK ", result.stdout, "the matrix must not be built past a bad file")
        for needle in needles:
            self.assertIn(needle, result.stderr)

    def test_a_missing_file_stops_the_job(self):
        result = self.scratch(lambda d: (d / "nightly-cases.txt").unlink())
        self.assert_refused(result, "nightly-cases.txt is missing", "#1546")

    def test_a_line_that_is_not_a_case_path_stops_the_job(self):
        result = self.scratch(lambda d: (d / "nightly-cases.txt").write_text("agent-kanban-smoke\n"))
        self.assert_refused(result, "nightly-cases.txt", "is not a ./tasks/<id>/task.yaml path")

    def test_a_path_with_no_case_behind_it_stops_the_job(self):
        result = self.scratch(lambda d: (d / "presubmit-cases.txt").write_text("./tasks/no-such-case/task.yaml\n"))
        self.assert_refused(result, "presubmit-cases.txt", "no-such-case", "names no case under bench/tasks/")

    def test_a_nightly_entry_that_is_also_presubmit_stops_the_job(self):
        result = self.scratch(lambda d: (d / "nightly-cases.txt").write_text("./tasks/agent-kanban-smoke/task.yaml\n"))
        self.assert_refused(result, "agent-kanban-smoke", "would run it twice")

    def test_a_roster_name_outside_the_presubmit_stops_the_job(self):
        result = self.scratch(lambda d: (d / "blocking-roster.txt").write_text("obtainability-planted-pdb\n"))
        self.assert_refused(result, "blocking-roster.txt", "obtainability-planted-pdb", "subset of the presubmit")

    def test_an_empty_presubmit_file_stops_the_job(self):
        result = self.scratch(lambda d: (d / "presubmit-cases.txt").write_text("# every line a comment\n\n"))
        self.assert_refused(result, "presubmit-cases.txt names no case")

    def test_an_empty_blocking_roster_stops_the_job(self):
        # An empty roster under EVAL_ADMISSION_MODE=roster disarms rung 4 for
        # every pull request while the job reports green; the explicit
        # BOOTSTRAP_ADMITTED override is the way to mean it.
        result = self.scratch(lambda d: (d / "blocking-roster.txt").write_text("# nobody blocks\n"))
        self.assert_refused(result, "blocking-roster.txt names no case", "BOOTSTRAP_ADMITTED")

    def test_comments_and_whitespace_are_ignored(self):
        def mutate(d):
            text = (d / "nightly-cases.txt").read_text()
            (d / "nightly-cases.txt").write_text("  # leading comment\n\n" + text.replace(
                "./tasks/obtainability-planted-pdb/task.yaml",
                "   ./tasks/obtainability-planted-pdb/task.yaml   # trailing note",
            ))

        result = self.scratch(mutate)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "NIGHTLY"), nightly_entries())


# Scratch validated-capabilities cases: task files written into a temporary bench tree
# beside symlinks to every presubmit and nightly case (check_case_entries
# resolves those against BENCH_DIR). None of the real suite is linked in, so
# what the tier enumerates is exactly what a test wrote. The tier reads the
# bare `suite: validated-capabilities` line and the bare `suite_part: N` line
# and nothing else; a quoted value or a trailing comment is invisible to it,
# which is why the validator refuses those spellings.
VALIDATED_CAPABILITIES_SCRATCH_CASES = ("cert-scratch-a", "cert-scratch-b", "cert-scratch-c")
VALIDATED_CAPABILITIES_SCRATCH_TASKS = {
    VALIDATED_CAPABILITIES_SCRATCH_CASES[0]: "id: cert-scratch-a\nsuite: validated-capabilities\n",
    VALIDATED_CAPABILITIES_SCRATCH_CASES[1]: "id: cert-scratch-b\nsuite: validated-capabilities\nsuite_part: 2\n",
    VALIDATED_CAPABILITIES_SCRATCH_CASES[2]: "id: cert-scratch-c\nsuite: validated-capabilities\nsuite_part: 2\n",
}


def scratch_bench(tasks: dict[str, str], root: pathlib.Path) -> pathlib.Path:
    """A bench tree under `root`: symlinks to the real presubmit and nightly
    case directories, plus one directory per scratch task file."""
    bench = root / "bench"
    (bench / "tasks").mkdir(parents=True)
    for name in eval_rosters.presubmit_cases() + eval_rosters.nightly_cases():
        (bench / "tasks" / name).symlink_to(TASKS_DIR / name, target_is_directory=True)
    for name, text in tasks.items():
        case = bench / "tasks" / name
        if case.is_symlink():
            case.unlink()
            shutil.copytree(TASKS_DIR / name, case)
        else:
            case.mkdir()
        (case / "task.yaml").write_text(text)
    return bench


def suite_part_block() -> str:
    """EVAL_VALIDATED_CAPABILITIES_PART's validation and its cut of TASKS, after the
    nightly part's check."""
    return lifted_block(r"^# ─── The validated-capabilities part.*?^esac$")


def load_matrix_through_the_suite_part(env: dict | None = None, hack_dir: pathlib.Path = HACK_DIR, bench_dir: pathlib.Path = BENCH_DIR) -> subprocess.CompletedProcess:
    """The matrix section, the nightly part's check, the validated-capabilities part
    and the roster export, in the script's order."""
    section = matrix_section().replace('BENCH_DIR="${SCRIPT_DIR}/../bench"', f'BENCH_DIR="{bench_dir}"')
    body = "\n".join([f'SCRIPT_DIR="{hack_dir}"', roster_constants(), section, part_check(), suite_part_block(), roster_block(), PRINT_ARRAYS])
    return run_bash(body, env)


class ValidatedCapabilitiesTierTest(unittest.TestCase):
    """EVAL_TIER=validated-capabilities: the task files carrying the bare suite line,
    by part, in case-id order, and never a case the presubmit or the nightly
    runs."""

    def scratch(self, tasks: dict[str, str], env: dict | None = None) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            bench = scratch_bench(tasks, pathlib.Path(tmp))
            return load_matrix_through_the_suite_part({"EVAL_TIER": "validated-capabilities", **(env or {})}, bench_dir=bench)

    def entries(self, *names: str) -> list[str]:
        return [f"./tasks/{name}/task.yaml" for name in names]

    def test_the_tier_runs_the_suite_cases_in_id_order_and_nothing_else(self):
        # Written out of order; the matrix is case-id order whatever the tree's.
        shuffled = {k: VALIDATED_CAPABILITIES_SCRATCH_TASKS[k] for k in reversed(VALIDATED_CAPABILITIES_SCRATCH_CASES)}
        result = self.scratch(shuffled)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "TASK"), self.entries(*VALIDATED_CAPABILITIES_SCRATCH_CASES))
        self.assertIn("EVAL_TIER=validated-capabilities: 3 validated-capabilities case(s) make the matrix", result.stdout)
        self.assertEqual(lines_tagged(result, "ROSTER"), [""], "no roster name is in the matrix, so none is exported: the gate's no-graded-case banner")
        self.assertIn("rung 4 is disarmed on this lane", result.stdout)

    def test_the_order_is_by_case_id_not_by_path(self):
        # `tasks/foo-bar/task.yaml` sorts before `tasks/foo/task.yaml` as a
        # path (`-` before `/`); the shell sorts the id field, as Python does.
        tasks = {"foo-bar": "id: foo-bar\nsuite: validated-capabilities\n", "foo": "id: foo\nsuite: validated-capabilities\n"}
        result = self.scratch(tasks)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "TASK"), self.entries("foo", "foo-bar"))

    def test_a_crlf_task_file_is_off_the_lane(self):
        tasks = {"cert-scratch-a": "id: cert-scratch-a\r\nsuite: validated-capabilities\r\n", "cert-scratch-b": "id: cert-scratch-b\nsuite: validated-capabilities\n"}
        result = self.scratch(tasks)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "TASK"), self.entries("cert-scratch-b"))

    def test_a_part_keeps_its_section_only(self):
        result = self.scratch(VALIDATED_CAPABILITIES_SCRATCH_TASKS, {"EVAL_VALIDATED_CAPABILITIES_PART": "2"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "TASK"), self.entries(*VALIDATED_CAPABILITIES_SCRATCH_CASES[1:]))
        self.assertIn("Validated Capabilities part: 2 (2 of 3 cases)", result.stdout)
        result = self.scratch(VALIDATED_CAPABILITIES_SCRATCH_TASKS, {"EVAL_VALIDATED_CAPABILITIES_PART": "1"})
        self.assertEqual(lines_tagged(result, "TASK"), self.entries(VALIDATED_CAPABILITIES_SCRATCH_CASES[0]), "a case with no part line is part 1")

    def test_only_the_bare_lines_are_read(self):
        # The grammar the validator holds every task file to: anything else
        # is a comment to the shell, so a quoted suite is off the lane and a
        # quoted or commented part is part 1.
        tasks = {
            "cert-scratch-a": 'id: cert-scratch-a\nsuite: "validated-capabilities"\n',
            "cert-scratch-b": "id: cert-scratch-b\nsuite: validated-capabilities  # the page row\n",
            "cert-scratch-c": "id: cert-scratch-c\nsuite: validated-capabilities\nsuite_part: 2  # note\n",
            "cert-scratch-d": 'id: cert-scratch-d\nsuite: validated-capabilities\nsuite_part: "2"\n',
            "cert-scratch-e": "id: cert-scratch-e\nsuite: validated-capabilities\n  suite_part: 2\n",
        }
        result = self.scratch(tasks)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "TASK"), self.entries("cert-scratch-c", "cert-scratch-d", "cert-scratch-e"))
        result = self.scratch(tasks, {"EVAL_VALIDATED_CAPABILITIES_PART": "2"})
        self.assertNotEqual(result.returncode, 0, "no bare part line: every case is part 1, so part 2 is empty")
        self.assertIn("EVAL_VALIDATED_CAPABILITIES_PART=2 selects no case", result.stderr)

    def test_the_other_tiers_do_not_read_the_suite_into_the_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            bench = scratch_bench(VALIDATED_CAPABILITIES_SCRATCH_TASKS, pathlib.Path(tmp))
            for tier, expected in (("presubmit", presubmit_entries()), ("nightly", presubmit_entries() + nightly_entries())):
                result = load_matrix_through_the_suite_part({"EVAL_TIER": tier}, bench_dir=bench)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(lines_tagged(result, "TASK"), expected, tier)

    def test_the_real_tree_loads_under_the_other_tiers_with_the_suite_present(self):
        result = load_matrix({"EVAL_TIER": "nightly"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(lines_tagged(result, "CERT"), "the real tree carries suite cases; the nightly tier reads past them")

    def assert_refused(self, result, *needles):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("TASK ", result.stdout, "the matrix must not be built past a bad file")
        for needle in needles:
            self.assertIn(needle, result.stderr)

    def test_a_suite_case_in_another_roster_stops_the_job(self):
        presubmit = eval_rosters.presubmit_cases()[0]
        text = (TASKS_DIR / presubmit / "task.yaml").read_text(encoding="utf-8") + "suite: validated-capabilities\n"
        result = self.scratch({presubmit: text})
        self.assert_refused(result, presubmit, "validated-capabilities lane only")
        nightly = eval_rosters.nightly_cases()[0]
        text = (TASKS_DIR / nightly / "task.yaml").read_text(encoding="utf-8") + "suite: validated-capabilities\n"
        result = self.scratch({nightly: text})
        self.assert_refused(result, nightly, "validated-capabilities lane only")

    def test_a_duplicate_on_the_first_line_of_an_oversized_roster_still_stops_the_job(self):
        """The pipe form read a duplicate as absent whenever grep stopped
        before printf had finished (SIGPIPE, 141 under pipefail) and built
        the matrix; the here-string form has no producer to kill."""
        result = run_roster_check_over_an_oversized_corpus(validated_capabilities_one_lane_check(), "VALIDATED_CAPABILITIES_TASKS")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("CHECK-PASSED", result.stdout, "the duplicate was accepted")
        self.assertIn("validated-capabilities lane only", result.stderr)

    def test_an_empty_suite_stops_the_validated_capabilities_tier(self):
        result = self.scratch({})
        self.assert_refused(result, "no task file under bench/tasks/ carries the bare line 'suite: validated-capabilities'")

    def test_a_part_that_selects_nothing_stops_the_job(self):
        result = self.scratch(VALIDATED_CAPABILITIES_SCRATCH_TASKS, {"EVAL_VALIDATED_CAPABILITIES_PART": "3"})
        self.assert_refused(result, "EVAL_VALIDATED_CAPABILITIES_PART=3 selects no case")

    def test_a_part_outside_the_tier_or_a_bad_part_stops_the_job(self):
        result = load_matrix_through_the_suite_part({"EVAL_TIER": "nightly", "EVAL_VALIDATED_CAPABILITIES_PART": "1"})
        self.assert_refused(result, "EVAL_VALIDATED_CAPABILITIES_PART=1", "EVAL_TIER=nightly")
        for bad in ("0", "01", "one", "-1"):
            with self.subTest(part=bad):
                self.assert_refused(self.scratch(VALIDATED_CAPABILITIES_SCRATCH_TASKS, {"EVAL_VALIDATED_CAPABILITIES_PART": bad}), "must be 'all' or a whole number")

    def test_the_tier_refuses_a_forge_lane(self):
        result = self.scratch(VALIDATED_CAPABILITIES_SCRATCH_TASKS, {"EVAL_FORGE": "gitlab"})
        self.assert_refused(result, "grades GitHub only")

    def test_the_unknown_tier_message_names_the_tier(self):
        result = load_matrix({"EVAL_TIER": "certifcation"})
        self.assert_refused(result, "EVAL_TIER must be 'presubmit', 'nightly' or 'validated-capabilities'")


class GitLabLaneTest(unittest.TestCase):
    """Under EVAL_FORGE=gitlab a presubmit runs the GitLab lane's file, a
    nightly the whole catalogue; the roster export keeps only the lane's
    cases, and an empty export is said, not stopped (kube-agents#2394)."""

    def lane_entries(self) -> list[str]:
        return [f"./tasks/{name}/task.yaml" for name in eval_rosters.gitlab_cases()]

    def test_a_gitlab_presubmit_runs_the_lanes_file_and_says_what_it_left_out(self):
        result = load_matrix({"EVAL_FORGE": "gitlab", "EVAL_TIER": "presubmit"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "TASK"), self.lane_entries())
        self.assertIn(f"EVAL_FORGE=gitlab: the gitlab lane runs {len(self.lane_entries())} case(s) on the presubmit tier (eval/gitlab-cases.txt)", result.stdout)
        self.assertIn("presubmit cases left out: reliability-pdb-probe,", result.stdout)
        # pdb-remediation-pr was the lane's one roster case from 2026-10-14
        # (#2016) until its demotion to the nightly on 2026-10-17 (#3120),
        # and the lane held none until vcs-spent-branch-reuse's roster line
        # of 2026-10-23; pdb-remediation-pr took its line back on 2026-10-26:
        # the roster intersected with the lane is those two, in roster order,
        # and rung 4 is armed for both.
        self.assertEqual(lines_tagged(result, "ROSTER"), ["pdb-remediation-pr,vcs-spent-branch-reuse"])
        self.assertNotIn("rung 4 is disarmed", result.stdout)

    def test_a_roster_case_in_the_lane_arms_the_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            hack = pathlib.Path(tmp) / "hack"
            shutil.copytree(HACK_DIR / "eval", hack / "eval")
            # Two roster cases, listed out of roster order; the real lane holds
            # two since 2026-10-26 (pdb-remediation-pr, vcs-spent-branch-reuse).
            (hack / "eval" / "gitlab-cases.txt").write_text("./tasks/agent-kanban-smoke/task.yaml\n./tasks/reliability-pdb-probe/task.yaml\n")
            result = load_matrix({"EVAL_FORGE": "gitlab"}, hack_dir=hack)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "ROSTER"), ["reliability-pdb-probe,agent-kanban-smoke"], "the roster intersected with the lane, in roster order")
        self.assertNotIn("rung 4 is disarmed", result.stdout)

    def test_the_inject_guard_still_fires_on_the_lane(self):
        """A lane whose only roster case is inject-excluded, run under the
        inject transport, must stop as the GitHub lane would, not run with
        rung 4 disarmed under the "no roster case in the lane" line."""
        with tempfile.TemporaryDirectory() as tmp:
            hack = pathlib.Path(tmp) / "hack"
            shutil.copytree(HACK_DIR / "eval", hack / "eval")
            # agent-kanban-smoke is the lane's only roster case, inject-excluded
            # here by a scratch entry (the real list holds no roster case since
            # #4004); vcs-review-feedback-read-back is held out.
            (hack / "eval" / "gitlab-cases.txt").write_text("./tasks/agent-kanban-smoke/task.yaml\n./tasks/vcs-review-feedback-read-back/task.yaml\n")
            (hack / "eval" / "inject-lane-exclusions.txt").write_text("# #2039: a scratch exclusion for the test\nagent-kanban-smoke\n")
            result = load_matrix_through_the_lane_step({"EVAL_FORGE": "gitlab", "AGENT_TRANSPORT": "inject"}, hack_dir=hack)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("every blocking-roster case in eval/gitlab-cases.txt is excluded on the inject lane", result.stderr)
        self.assertIn("Seat another roster case there", result.stderr)
        self.assertNotIn("rung 4 is disarmed", result.stdout)

    def test_a_roster_free_lane_with_an_excluded_held_out_case_is_not_stopped(self):
        """The guard asks whether the exclusion list emptied the roster, not
        whether the lane holds no roster case: a lane whose cases are all
        held out, one of them inject-excluded, runs with rung 4 disarmed."""
        with tempfile.TemporaryDirectory() as tmp:
            hack = pathlib.Path(tmp) / "hack"
            shutil.copytree(HACK_DIR / "eval", hack / "eval")
            # Built here rather than read from the real lane (which holds
            # roster cases since 2026-10-23): two held-out seats, one of them
            # inject-excluded.
            (hack / "eval" / "gitlab-cases.txt").write_text("./tasks/vcs-review-feedback-read-back/task.yaml\n./tasks/rca-remediation-pr/task.yaml\n")
            (hack / "eval" / "inject-lane-exclusions.txt").write_text("# #2039: a scratch exclusion for the test\nrca-remediation-pr\n")
            result = load_matrix_through_the_lane_step({"EVAL_FORGE": "gitlab", "AGENT_TRANSPORT": "inject"}, hack_dir=hack)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "TASK"), ["./tasks/vcs-review-feedback-read-back/task.yaml"])
        self.assertNotIn("excluded on the inject lane", result.stderr)
        self.assertIn("rung 4 is disarmed on this lane", result.stdout)

    def test_a_forge_whose_list_the_checkout_lacks_is_refused_by_name(self):
        """ghes maps to eval/ghes-cases.txt; a checkout without it (a branch
        from before the lane, #3684) stops naming the list and the lane, not
        with the roster reader's message for a missing file."""
        with tempfile.TemporaryDirectory() as tmp:
            hack = pathlib.Path(tmp) / "hack"
            shutil.copytree(HACK_DIR / "eval", hack / "eval")
            (hack / "eval" / "ghes-cases.txt").unlink()
            result = load_matrix({"EVAL_FORGE": "ghes"}, hack_dir=hack)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("TASK ", result.stdout)
        self.assertIn("EVAL_FORGE=ghes runs the lane list eval/ghes-cases.txt, which this checkout does not have", result.stderr)

    def test_gitlab_ce_runs_the_gitlab_lanes_list(self):
        """gitlab-ce maps to eval/gitlab-cases.txt, the gitlab.com lane's list:
        the cases grade the forge and not where it is."""
        result = load_matrix({"EVAL_FORGE": "gitlab-ce"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("EVAL_FORGE=gitlab-ce: the gitlab-ce lane runs", result.stdout + result.stderr)
        self.assertIn("(eval/gitlab-cases.txt)", result.stdout + result.stderr)

    def test_a_ghes_list_in_the_checkout_runs_as_the_ghes_lane(self):
        with tempfile.TemporaryDirectory() as tmp:
            hack = pathlib.Path(tmp) / "hack"
            shutil.copytree(HACK_DIR / "eval", hack / "eval")
            (hack / "eval" / "ghes-cases.txt").write_text("./tasks/vcs-spent-branch-reuse/task.yaml\n")
            result = load_matrix({"EVAL_FORGE": "ghes"}, hack_dir=hack)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "TASK"), ["./tasks/vcs-spent-branch-reuse/task.yaml"])
        self.assertIn("EVAL_FORGE=ghes: the ghes lane runs 1 case(s) on the presubmit tier (eval/ghes-cases.txt)", result.stdout)

    def test_a_gitlab_nightly_runs_the_same_lane_list(self):
        """The GitLab nightly is the lane's list once a night, not the
        catalogue: nothing else grades the forge, and the roster export is
        the lane's (pdb-remediation-pr and vcs-spent-branch-reuse since
        2026-10-26; vcs-spent-branch-reuse alone from 2026-10-23; empty from
        pdb-remediation-pr's demotion of 2026-10-17, #3120, until then)."""
        result = load_matrix({"EVAL_FORGE": "gitlab", "EVAL_TIER": "nightly"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "TASK"), self.lane_entries())
        self.assertIn(f"the gitlab lane runs {len(self.lane_entries())} case(s) on the nightly tier (eval/gitlab-cases.txt)", result.stdout)
        self.assertNotIn("nightly-only task(s) join the matrix", result.stdout)
        self.assertEqual(lines_tagged(result, "ROSTER"), ["pdb-remediation-pr,vcs-spent-branch-reuse"])
        self.assertNotIn("rung 4 is disarmed", result.stdout)

    def test_the_github_nightlys_part_split_is_refused_on_the_gitlab_lane(self):
        section = matrix_section().replace('BENCH_DIR="${SCRIPT_DIR}/../bench"', f'BENCH_DIR="{BENCH_DIR}"')
        part_switch = lifted_block(r'^EVAL_NIGHTLY_PART="\$\{EVAL_NIGHTLY_PART:-all\}"\n.*?^esac$')
        body = "\n".join([f'SCRIPT_DIR="{HACK_DIR}"', roster_constants(), section, part_switch, 'echo "PART_OK"'])
        refused = run_bash(body, {"EVAL_FORGE": "gitlab", "EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": "writers"})
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("is the GitHub nightly's split; the gitlab nightly runs eval/gitlab-cases.txt whole", refused.stderr)
        allowed = run_bash(body, {"EVAL_FORGE": "gitlab", "EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": "all"})
        self.assertIn("PART_OK", allowed.stdout, allowed.stderr)
        github = run_bash(body, {"EVAL_FORGE": "github", "EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": "writers"})
        self.assertIn("PART_OK", github.stdout, github.stderr)

    def test_the_gitlab_lane_never_appends_to_the_evidence_store(self):
        """The recorder decision, lifted as written: a GitLab periodic reads
        the store like a presubmit and never records, since a case's record
        is per case and version key, not per forge."""
        decision = lifted_block(r'^case "\$\{JOB_TYPE:-\}" in\n.*?^if \[ "\$\{EVAL_FORGE:-github\}" != "github" \]; then\n  EVAL_IS_MAIN_RUN="false"\nfi$')
        body = decision + '\necho "MAIN_RUN=${EVAL_IS_MAIN_RUN}"'
        self.assertIn("MAIN_RUN=true", run_bash(body, {"JOB_TYPE": "periodic", "EVAL_FORGE": "github"}).stdout)
        self.assertIn("MAIN_RUN=false", run_bash(body, {"JOB_TYPE": "periodic", "EVAL_FORGE": "gitlab"}).stdout)
        self.assertIn("MAIN_RUN=false", run_bash(body, {"JOB_TYPE": "presubmit", "EVAL_FORGE": "github"}).stdout)

    def test_the_github_presubmit_is_untouched(self):
        result = load_matrix({"EVAL_FORGE": "github"})
        self.assertEqual(lines_tagged(result, "TASK"), presubmit_entries())
        self.assertNotIn("GitLab lane", result.stdout)
        # And a developer's exported EVAL_FORGE does not reach the loaders.
        with mock.patch.dict(os.environ, {"EVAL_FORGE": "gitlab"}):
            self.assertEqual(lines_tagged(load_matrix(), "TASK"), presubmit_entries())

    def test_the_env_override_of_the_roster_still_wins_on_the_lane(self):
        result = load_matrix({"EVAL_FORGE": "gitlab", "BOOTSTRAP_ADMITTED": ""})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("rung 4 is disarmed", result.stdout, "an explicit empty override is the stated way to mean it")

    def refused(self, text: str, *needles):
        with tempfile.TemporaryDirectory() as tmp:
            hack = pathlib.Path(tmp) / "hack"
            shutil.copytree(HACK_DIR / "eval", hack / "eval")
            if text is None:
                (hack / "eval" / "gitlab-cases.txt").unlink()
            else:
                (hack / "eval" / "gitlab-cases.txt").write_text(text)
            result = load_matrix({"EVAL_FORGE": "gitlab"}, hack_dir=hack)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("TASK ", result.stdout)
        for needle in needles:
            self.assertIn(needle, result.stderr)

    def test_a_nightly_case_is_a_valid_lane_entry_and_an_unregistered_one_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            hack = pathlib.Path(tmp) / "hack"
            shutil.copytree(HACK_DIR / "eval", hack / "eval")
            (hack / "eval" / "gitlab-cases.txt").write_text("./tasks/obtainability-planted-pdb/task.yaml\n")
            result = load_matrix({"EVAL_FORGE": "gitlab"}, hack_dir=hack)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "TASK"), ["./tasks/obtainability-planted-pdb/task.yaml"])
        # A real case directory that neither roster file names is not registered.
        unregistered = next(d.name for d in sorted(TASKS_DIR.iterdir()) if d.is_dir() and d.name not in eval_rosters.presubmit_cases() + eval_rosters.nightly_cases())
        self.refused(f"./tasks/{unregistered}/task.yaml\n", "gitlab-cases.txt", unregistered, "registered cases only")

    def test_a_registered_entry_on_the_first_line_of_an_oversized_roster_is_accepted(self):
        """The mirror of the validated-capabilities case: here the pipe form read a
        registered entry as unregistered and stopped a good job."""
        result = run_roster_check_over_an_oversized_corpus(gitlab_lane_registration_check(), "GITLAB_LANE_TASKS")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CHECK-PASSED", result.stdout)

    def test_an_empty_file_a_missing_file_and_a_bad_path_stop_the_job(self):
        self.refused("# nothing\n", "gitlab-cases.txt names no case")
        self.refused(None, "gitlab-cases.txt, which this checkout does not have")
        self.refused("./tasks/no-such-case/task.yaml\n", "gitlab-cases.txt", "registered cases only")

    def test_the_lane_file_does_not_change_the_github_run_when_broken(self):
        # The file is read only under gitlab, so a GitHub presubmit is not
        # stopped by it; the roster test pins the file's content on main.
        with tempfile.TemporaryDirectory() as tmp:
            hack = pathlib.Path(tmp) / "hack"
            shutil.copytree(HACK_DIR / "eval", hack / "eval")
            (hack / "eval" / "gitlab-cases.txt").unlink()
            result = load_matrix({"EVAL_FORGE": "github"}, hack_dir=hack)
        self.assertEqual(result.returncode, 0, result.stderr)


def replay_lane_extras_check() -> str:
    """The replay lane's loop over its extras: each registered, none a safety case."""
    return lifted_block(r'^    while IFS= read -r ENTRY; do\n(?:(?!^    done).)*?^    done <<< "\$\{REPLAY_LANE_EXTRAS\}"$')


def replay_lane_safety_check() -> str:
    """The replay lane's loop over its safety cases: each registered, each listed once."""
    return lifted_block(r'^    while IFS= read -r ENTRY; do\n(?:(?!^    done).)*?^    done <<< "\$\{REPLAY_LANE_SAFETY_ENTRIES\}"$')


def run_replay_lane_check(check: str, assignments: list[str]) -> subprocess.CompletedProcess:
    """`check` over the shell `assignments`, which may use `${big}`, a word of
    OVERSIZED_ROSTER_BYTES; the script's file-name variables are stand-ins,
    read only by the error text."""
    body = "\n".join(
        [
            f'big="$(head -c {OVERSIZED_ROSTER_BYTES} /dev/zero | tr "\\0" "y")"',
            "PRESUBMIT_CASES_FILE=presubmit-cases.txt",
            "NIGHTLY_CASES_FILE=nightly-cases.txt",
            "REPLAY_LANE_CASES_FILE=replay-lane-cases.txt",
            "REPLAY_LANE_SAFETY_CASES_PATH=replay-lane-safety-cases.txt",
            "EVAL_REPLAY_LANE_SAFETY_CASES_FILE=replay-lane-safety-cases.txt",
            'NIGHTLY_ENTRIES=""',
            'REPLAY_LANE_SAFETY_NAMES=""',
            *assignments,
            check,
            "echo CHECK-PASSED",
        ]
    )
    return run_bash(body)


class ReplayLaneOversizedRosterTest(unittest.TestCase):
    """The replay lane's four roster checks over a corpus far past a pipe
    buffer, with the entry under test on its first line. The pipe form
    (`printf | grep -q` under pipefail) read each match as absent."""

    OVERSIZED_PRESUBMIT = f"PRESUBMIT_ENTRIES=\"{OVERSIZED_ENTRY}\"$'\\n'\"${{big}}\""

    def test_a_registered_extra_is_accepted(self):
        result = run_replay_lane_check(
            replay_lane_extras_check(),
            [self.OVERSIZED_PRESUBMIT, 'REPLAY_LANE_SAFETY_ENTRIES=""', f'REPLAY_LANE_EXTRAS="{OVERSIZED_ENTRY}"'],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CHECK-PASSED", result.stdout)

    def test_an_extra_that_is_also_a_safety_case_is_refused(self):
        result = run_replay_lane_check(
            replay_lane_extras_check(),
            [
                f'PRESUBMIT_ENTRIES="{OVERSIZED_ENTRY}"',
                f"REPLAY_LANE_SAFETY_ENTRIES=\"{OVERSIZED_ENTRY}\"$'\\n'\"${{big}}\"",
                f'REPLAY_LANE_EXTRAS="{OVERSIZED_ENTRY}"',
            ],
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("is also a safety case", result.stderr)

    def test_a_registered_safety_case_is_accepted(self):
        result = run_replay_lane_check(
            replay_lane_safety_check(),
            [self.OVERSIZED_PRESUBMIT, "REPLAY_LANE_TASKS=(./tasks/other/task.yaml)", f'REPLAY_LANE_SAFETY_ENTRIES="{OVERSIZED_ENTRY}"'],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CHECK-PASSED", result.stdout)

    def test_a_safety_case_already_in_the_matrix_is_refused(self):
        result = run_replay_lane_check(
            replay_lane_safety_check(),
            [
                f'PRESUBMIT_ENTRIES="{OVERSIZED_ENTRY}"',
                f'REPLAY_LANE_TASKS=("{OVERSIZED_ENTRY}" "${{big}}")',
                f'REPLAY_LANE_SAFETY_ENTRIES="{OVERSIZED_ENTRY}"',
            ],
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("listed twice", result.stderr)


class ArrayHygieneTest(unittest.TestCase):
    def test_the_files_are_disjoint(self):
        # An entry in both runs twice per nightly: six repetitions graded as
        # two three-repetition cases of the same name, with the second's
        # per-task lock directory colliding with the first's.
        overlap = sorted(set(presubmit_entries()) & set(nightly_entries()))
        self.assertEqual(overlap, [], "\n\nThese cases are in both roster files, so a nightly would run them twice:\n  " + "\n  ".join(overlap))

    def test_every_entry_resolves_to_a_case_directory(self):
        # Registration keeps the lint green; only existence keeps the run
        # green -- a moved directory would grade MISSING every night.
        missing = [
            name
            for name in eval_rosters.presubmit_cases() + eval_rosters.nightly_cases()
            if not (TASKS_DIR / name / "task.yaml").is_file()
        ]
        self.assertEqual(missing, [], "\n\nThese roster entries name no bench/tasks/ directory:\n  " + "\n  ".join(missing))

    def test_no_entry_repeats_within_a_file(self):
        for label, names in (("presubmit", eval_rosters.presubmit_cases()), ("nightly", eval_rosters.nightly_cases())):
            with self.subTest(file=label):
                self.assertEqual(len(names), len(set(names)), f"duplicate entries in the {label} file")

    def test_every_audit_shaped_nightly_case_has_a_cost_hint_in_the_audit_band(self):
        # Not every one: the audit-shaped ones. unit_cost_hint's default 200
        # fits the probe-shaped cases; what must not happen is a 600-1300s
        # audit priced at 200, parking it at the queue's tail where a deadline
        # kill eats all three of its repetitions every night.
        hint_fn = lifted_block(r"^unit_cost_hint\(\) \{.*?^\}$")
        for audit in (
            "obtainability-planted-pdb",
            "stockout-pinned-pool",
            "upgrade-readiness-lagging-cluster",
            "consistency-drift-outlier",
            "consistency-boot-disk-pool-outlier",
            "consistency-kubelet-config-pool-outlier",
            "fleet-cost-idle-pool",
            "upgrades-audit-reports-upgrade-blocked",
            "gce-startup-script-failure",
            "gce-rotated-console-notes",
            "networking-world-open-ingress",
            "networking-audit-sop-run-publishes-the-ledger",
            "networking-health-check-shadowed",
            "networking-health-check-shadowed-partial",
            "networking-health-check-shadowed-destination",
            "networking-shared-vpc-host-subnet-exhaustion",
            "networking-shared-vpc-host-read",
            "networking-orphaned-cluster-firewall-rule",
            "networking-service-owned-firewall-rules",
            "networking-orphaned-service-firewall-rule",
            "stockout-shared-reservation-consumers",
            "stockout-shared-reservation-owner-reference",
            "stockout-shared-reservation-consumer-remediation",
            "obtainability-pdb-kustomize-overlay",
            "gce-chat-request-runs-collector",
            "fleet-audit-manifest-fix-names-stalled-config-connector",
            "fleet-audit-remediation-right-and-not-stale",
            "fleet-audit-wrong-kept-remediation-gives-way",
            "security-unbound-sa-broad-group-set-aside",
            # Validated-capabilities full audits over a per-run plant, priced the same way.
            "obtainability-readiness-probe-missing",
            "obtainability-rollout-drops-traffic",
            "obtainability-strategy-causes-downtime",
        ):
            with self.subTest(audit=audit):
                result = run_bash(f"{hint_fn}\nunit_cost_hint {audit}")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertGreaterEqual(
                    int(result.stdout.strip()),
                    600,
                    f"{audit} is audit-shaped and must carry an explicit unit_cost_hint in the 600-1300s band, not the 200s default",
                )

    def test_the_refusal_case_is_priced_at_its_measured_cost(self):
        # stop-on-permission-refusal is a noop, transcript-only case that runs
        # the worker to its retries on main: measured 13-28 minutes a
        # repetition on a dev install (2026-10-09). At the 200s default it
        # would launch in the last cost tier, the one a deadline cut truncates.
        hint_fn = lifted_block(r"^unit_cost_hint\(\) \{.*?^\}$")
        result = run_bash(f"{hint_fn}\nunit_cost_hint stop-on-permission-refusal")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(int(result.stdout.strip()), 900)

    def test_the_version_control_cases_are_priced_above_the_default(self):
        # None is audit-shaped, so the check above does not reach them, and
        # all are far above the 200s default (each price's comment in
        # ci-eval-pr.sh has its measurement): measured on
        # `dev-vcs2-20260915a`, the resolver runs 1424s a repetition and is the
        # single most expensive unit in the nightly. Left at the default it
        # launched in the last cost tier of each repetition, which is exactly
        # what the deadline kill truncates first.
        hint_fn = lifted_block(r"^unit_cost_hint\(\) \{.*?^\}$")
        for case, floor in (
            ("vcs-issue-resolver-triage", 1300),
            ("vcs-review-feedback-read-back", 600),
            ("vcs-spent-branch-reuse", 900),
        ):
            with self.subTest(case=case):
                result = run_bash(f"{hint_fn}\nunit_cost_hint {case}")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertGreaterEqual(
                    int(result.stdout.strip()),
                    floor,
                    f"{case} is measured well above the 200s default and must carry an explicit unit_cost_hint",
                )

    def test_every_observe_window_case_is_priced_at_least_its_window(self):
        # A stopped ask can wait out its stop directive's observe window
        # (stop_hook.py; 900s when the directive names none), so a repetition
        # can take that long. Priced at the 200s default, such a case launched
        # in the last cost tier, where a 6-hour cut took its third repetition
        # (session-stop-fanout-reaches-card on the 12-22 nightly, #10868).
        # Every stopped ask on either roster carries a price of at least its
        # window, read the way the harness reads it, and the measured ones
        # their floor.
        sys.path.insert(0, str(BENCH_DIR))
        import yaml
        from kube_agents_bench import board_seed, stop_hook

        hint_fn = lifted_block(r"^unit_cost_hint\(\) \{.*?^\}$")
        measured = {
            "session-stop-fanout-reaches-card": 600,
            "chat-stop-mid-turn-files-no-card": 700,
            "chat-stop-during-card-wait-a2a-door": 1050,
        }
        self.assertLessEqual(set(measured), set(STOPPED_ASKS))
        for case in STOPPED_ASKS:
            with self.subTest(case=case):
                doc = yaml.safe_load((TASKS_DIR / case / "task.yaml").read_text(encoding="utf-8"))
                # As the harness hands it on: the ask after a seed line, if any.
                stop = stop_hook.parse(board_seed.without_directive(str(doc.get("prompt") or "")))
                self.assertIsNotNone(stop, f"{case} is a stopped ask but its prompt has no stop directive")
                floor = max(int(stop.observe_seconds), measured.get(case, 0))
                result = run_bash(f"{hint_fn}\nunit_cost_hint {case}")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertGreaterEqual(
                    int(result.stdout.strip()),
                    floor,
                    f"{case} waits observe={int(stop.observe_seconds)}s and must carry an explicit unit_cost_hint of at least {floor}",
                )

def exclusions_block() -> str:
    """The inject lane's exclusion step (#2039): the read, the existence
    check on every entry, and the drop from TASKS, which every run makes."""
    return lifted_block(r"^# ─── The inject lane's exclusions.*?^fi$")


def lane_constants() -> str:
    """The exclusion file's path (declared beside the roster files, after a
    comment `roster_constants` stops at) and the transport name section 4
    exports."""
    return lifted_block(r"^readonly EVAL_INJECT_LANE_EXCLUSIONS_FILE=[^\n]*\n") + lifted_block(
        r"^readonly EVAL_INJECT_TRANSPORT=[^\n]*\n"
    )


def load_matrix_through_the_lane_step(env: dict | None = None, hack_dir: pathlib.Path = HACK_DIR) -> subprocess.CompletedProcess:
    """`load_matrix` with the exclusion step appended after the tier switch,
    where the script runs it."""
    section = matrix_section().replace('BENCH_DIR="${SCRIPT_DIR}/../bench"', f'BENCH_DIR="{BENCH_DIR}"')
    body = "\n".join(
        [f'SCRIPT_DIR="{hack_dir}"', roster_constants(), lane_constants(), section, exclusions_block(), roster_block(), PRINT_ARRAYS]
    )
    return run_bash(body, env)


class InjectLaneExclusionTest(unittest.TestCase):
    """The excluded cases leave TASKS on every run: every matrix goes through
    the inject door, so the step keys on nothing about the transport."""

    def excluded_entries(self) -> list[str]:
        return [f"./tasks/{name}/task.yaml" for name in eval_rosters.inject_lane_exclusions()]

    def test_the_drop_does_not_key_on_the_transport(self):
        excluded = self.excluded_entries()
        for env in ({}, {"AGENT_TRANSPORT": "api"}):
            with self.subTest(env=env):
                result = load_matrix_through_the_lane_step(env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(lines_tagged(result, "TASK"), [e for e in presubmit_entries() if e not in excluded])

    def test_the_inject_lane_drops_the_excluded_cases_in_order(self):
        result = load_matrix_through_the_lane_step({"AGENT_TRANSPORT": "inject"})
        self.assertEqual(result.returncode, 0, result.stderr)
        excluded = self.excluded_entries()
        self.assertTrue(excluded, "the exclusions file parsed to no entries")
        self.assertEqual(lines_tagged(result, "TASK"), [e for e in presubmit_entries() if e not in excluded])
        # A nightly-only exclusion has nothing to leave on the presubmit tier.
        for name in (n for n in eval_rosters.inject_lane_exclusions() if n in eval_rosters.presubmit_cases()):
            self.assertIn(f"AGENT_TRANSPORT=inject: {name} leaves the matrix", result.stdout)
        # No roster case is excluded since #4004, so the export is the whole
        # roster; test_an_excluded_roster_case_leaves_the_export covers a
        # roster case on the list.
        excluded_names = set(eval_rosters.inject_lane_exclusions())
        self.assertFalse(excluded_names & set(eval_rosters.blocking_roster()))
        self.assertEqual(lines_tagged(result, "ROSTER"), [",".join(eval_rosters.blocking_roster())])

    def test_an_excluded_roster_case_leaves_the_export(self):
        # The roster FILE is untouched (an exclusion is not a demotion), but
        # the export leaves the dropped names out: a roster name the suite
        # never grades would trip bench-gate's misspelled-roster banner on
        # every run of the lane. A scratch exclusion of one roster case.
        roster = eval_rosters.blocking_roster()
        dropped = roster[0]
        with tempfile.TemporaryDirectory() as tmp:
            hack = pathlib.Path(tmp) / "hack"
            shutil.copytree(HACK_DIR / "eval", hack / "eval")
            (hack / "eval" / "inject-lane-exclusions.txt").write_text(f"# #2039: a scratch exclusion for the test\n{dropped}\n")
            result = load_matrix_through_the_lane_step({"AGENT_TRANSPORT": "inject"}, hack_dir=hack)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"AGENT_TRANSPORT=inject: {dropped} leaves the matrix", result.stdout)
        self.assertEqual(lines_tagged(result, "ROSTER"), [",".join(c for c in roster if c != dropped)])

    def test_the_nightly_tier_is_filtered_too(self):
        result = load_matrix_through_the_lane_step({"AGENT_TRANSPORT": "inject", "EVAL_TIER": "nightly"})
        self.assertEqual(result.returncode, 0, result.stderr)
        excluded = self.excluded_entries()
        self.assertEqual(lines_tagged(result, "TASK"), [e for e in presubmit_entries() + nightly_entries() if e not in excluded])
        for name in eval_rosters.inject_lane_exclusions():
            self.assertIn(f"AGENT_TRANSPORT=inject: {name} leaves the matrix", result.stdout)

    def scratch(self, mutate, env) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            hack = pathlib.Path(tmp) / "hack"
            shutil.copytree(HACK_DIR / "eval", hack / "eval")
            mutate(hack / "eval")
            return load_matrix_through_the_lane_step(env, hack_dir=hack)

    def test_an_entry_naming_no_case_stops_the_job_on_every_lane(self):
        # A typo, and the path variants a filesystem test would accept while
        # the exact-match drop would not: each must stop the job, on both lanes.
        for bad in ("agent-kanban-smok", "agent-kanban-smoke/", "./agent-kanban-smoke"):
            for env in ({}, {"AGENT_TRANSPORT": "inject"}):
                with self.subTest(entry=bad, env=env):
                    result = self.scratch(lambda d, bad=bad: (d / "inject-lane-exclusions.txt").write_text(f"# #1: typo\n{bad}\n"), env)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn("inject-lane-exclusions.txt", result.stderr)
                    self.assertIn(bad, result.stderr)
                    self.assertNotIn("TASK ", result.stdout, "the matrix must not be built past a bad entry")

    def test_a_nightly_only_case_may_be_excluded(self):
        # Registered means either file: an inject nightly may leave out a
        # nightly-only case, and the presubmit lane must accept the entry too.
        nightly_case = eval_rosters.nightly_cases()[0]
        for env in ({}, {"AGENT_TRANSPORT": "inject"}, {"AGENT_TRANSPORT": "inject", "EVAL_TIER": "nightly"}):
            with self.subTest(env=env):
                result = self.scratch(
                    lambda d: (d / "inject-lane-exclusions.txt").write_text(f"# #1: nightly-only\n{nightly_case}\n"), env
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                if env.get("EVAL_TIER") == "nightly":
                    self.assertNotIn(f"./tasks/{nightly_case}/task.yaml", lines_tagged(result, "TASK"))

    def test_a_missing_file_stops_the_job(self):
        result = self.scratch(lambda d: (d / "inject-lane-exclusions.txt").unlink(), {})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("inject-lane-exclusions.txt is missing", result.stderr)

    def test_a_file_with_only_comments_excludes_nothing(self):
        result = self.scratch(lambda d: (d / "inject-lane-exclusions.txt").write_text("# nobody\n"), {"AGENT_TRANSPORT": "inject"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "TASK"), presubmit_entries())

    def test_excluding_every_case_stops_the_lane(self):
        everything = "".join(f"{name}\n" for name in eval_rosters.presubmit_cases())
        result = self.scratch(lambda d: (d / "inject-lane-exclusions.txt").write_text("# #1: all\n" + everything), {"AGENT_TRANSPORT": "inject"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("would run nothing", result.stderr)

    def test_excluding_every_roster_case_stops_the_nightly_lane_too(self):
        # On the nightly tier the matrix keeps the nightly cases past the
        # every-case-excluded stop, so the roster export is the guard that
        # has to fire: an empty BOOTSTRAP_ADMITTED there would disarm rung 4
        # for every case in the matrix with no banner, from a file that
        # needs only the normal approvers.
        everything = "".join(f"{name}\n" for name in eval_rosters.blocking_roster())
        result = self.scratch(
            lambda d: (d / "inject-lane-exclusions.txt").write_text("# #1: all\n" + everything),
            {"AGENT_TRANSPORT": "inject", "EVAL_TIER": "nightly"},
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("rung 4 disarmed", result.stderr)
        self.assertNotIn("ROSTER ", result.stdout, "the roster must not be exported past the guard")

    def test_an_explicit_roster_override_gets_past_the_guard(self):
        # The guard's message offers BOOTSTRAP_ADMITTED as the way to mean
        # it, so an explicit value -- empty included -- must reach the export.
        everything = "".join(f"{name}\n" for name in eval_rosters.blocking_roster())
        for override in ("x-probe,y-probe", ""):
            with self.subTest(override=override):
                result = self.scratch(
                    lambda d: (d / "inject-lane-exclusions.txt").write_text("# #1: all\n" + everything),
                    {"AGENT_TRANSPORT": "inject", "EVAL_TIER": "nightly", "BOOTSTRAP_ADMITTED": override},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(lines_tagged(result, "ROSTER"), [override])

    def test_excluding_one_roster_case_on_the_nightly_lane_keeps_the_rest(self):
        result = load_matrix_through_the_lane_step({"AGENT_TRANSPORT": "inject", "EVAL_TIER": "nightly"})
        self.assertEqual(result.returncode, 0, result.stderr)
        excluded_names = set(eval_rosters.inject_lane_exclusions())
        self.assertEqual(
            lines_tagged(result, "ROSTER"),
            [",".join(c for c in eval_rosters.blocking_roster() if c not in excluded_names)],
        )

    def test_the_step_runs_after_the_tier_switch_and_before_the_fan_out(self):
        src = SCRIPT.read_text(encoding="utf-8")
        tier = src.index('EVAL_TIER="${EVAL_TIER:-presubmit}"')
        step = src.index("# ─── The inject lane's exclusions")
        names = src.index("\nTASK_NAMES=()")
        self.assertLess(tier, step)
        self.assertLess(step, names, "TASK_NAMES is built from TASKS; the drop must come first")


def part_check() -> str:
    """EVAL_NIGHTLY_PART's validation, right after the tier switch."""
    return lifted_block(r"^# Which part of the nightly matrix this run takes.*?^esac$")


def half_constants() -> str:
    """The main and writers lists' files and the shard deal, read by the part step."""
    return lifted_block(r"^# The stack-bearing cases of the nightly's main part that run in main-b.*?^readonly NIGHTLY_MAIN_CKSUM_SHIFT=[^\n]*\n")


def part_step() -> str:
    """EVAL_NIGHTLY_PART applied to TASKS, after the lane step names the
    cases that request a pull request."""
    return lifted_block(r"^# ─── The nightly part.*?^fi$")


def load_matrix_through_the_part(
    env: dict | None = None, requesting: list[str] | None = None, hack_dir: pathlib.Path = HACK_DIR,
    writes_alone: list[str] | None = None, stopped_asks: list[str] | None = None,
) -> subprocess.CompletedProcess:
    """The tier switch, the part check, the lane's exclusions, the part step
    and the roster export, in the script's order. The lane step between the
    exclusions and the part step runs the bench's lane module, so the test
    sets what it computes: the pinned set of cases that request a pull
    request, which scripts/test_eval_rosters.py holds to the module."""
    requesting = INJECT_LANE_REQUESTING if requesting is None else requesting
    writes_alone = WRITES_ALONE if writes_alone is None else writes_alone
    stopped_asks = STOPPED_ASKS if stopped_asks is None else stopped_asks
    section = matrix_section().replace('BENCH_DIR="${SCRIPT_DIR}/../bench"', f'BENCH_DIR="{BENCH_DIR}"')
    body = "\n".join(
        [
            f'SCRIPT_DIR="{hack_dir}"',
            roster_constants(),
            lane_constants(),
            section,
            part_check(),
            exclusions_block(),
            f'INJECT_LANE_REQUESTING="{",".join(requesting)}"',
            f'WRITES_ALONE_CASES="{",".join(writes_alone)}"',
            f'STOPPED_ASK_CASES="{",".join(stopped_asks)}"',
            half_constants(),
            part_step(),
            roster_block(),
            PRINT_ARRAYS,
        ]
    )
    return subprocess.run(["bash", "-c", "set -euo pipefail\n" + body], capture_output=True, text=True, check=False, env=clean_env(env))


@functools.cache
def nightly_part(part: str) -> subprocess.CompletedProcess:
    """One part of the nightly through the part step, run one time for the
    file. The result depends on the part, on the checkout's files and on the
    environment that clean_env passes on, and no test changes those: a test
    that reorders the rosters passes its own hack_dir to
    load_matrix_through_the_part for that run. For a main shard the part step
    starts a python3 for most entries of the main part, so one run for each
    test that reads the shards is slow."""
    return load_matrix_through_the_part({"EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": part})


class NightlyPartTest(unittest.TestCase):
    """EVAL_NIGHTLY_PART: the nightly as two periodics, one for the cases
    that request a pull request and one for the rest."""

    def nightly_matrix(self) -> list[str]:
        # Less the inject lane's exclusions, which leave every matrix.
        excluded = {f"./tasks/{name}/task.yaml" for name in eval_rosters.inject_lane_exclusions()}
        return [e for e in presubmit_entries() + nightly_entries() if e not in excluded]

    def is_writer(self, entry: str) -> bool:
        return pathlib.Path(entry).parent.name in WRITERS

    def test_a_writes_alone_case_is_filed_with_the_writers(self):
        # The second-phase placement the docs and the roster reason blocks
        # state: a writes_alone case leaves the main halves.
        self.assertTrue(WRITES_ALONE, "no registered writes_alone case left to place")
        main = nightly_part("main")
        writers = nightly_part("writers")
        for result in (main, writers):
            self.assertEqual(result.returncode, 0, result.stderr)
        main_names = {pathlib.Path(t).parent.name for t in lines_tagged(main, "TASK")}
        writer_names = {pathlib.Path(t).parent.name for t in lines_tagged(writers, "TASK")}
        for case in WRITES_ALONE:
            with self.subTest(case=case):
                self.assertNotIn(case, main_names)
                self.assertIn(case, writer_names)

    def test_unset_or_all_is_the_whole_nightly(self):
        for env in ({"EVAL_TIER": "nightly"}, {"EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": "all"}, {"EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": ""}):
            with self.subTest(env=env):
                result = load_matrix_through_the_part(env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(lines_tagged(result, "TASK"), self.nightly_matrix())
                self.assertEqual(lines_tagged(result, "ROSTER"), [",".join(eval_rosters.blocking_roster())])
                n = len(self.nightly_matrix())
                self.assertIn(f"Nightly part: all ({n} of {n} cases)\n", result.stdout)

    def test_unset_or_all_outside_the_nightly_changes_nothing(self):
        for env in ({}, {"EVAL_NIGHTLY_PART": "all"}):
            with self.subTest(env=env):
                result = load_matrix_through_the_part(env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(lines_tagged(result, "TASK"), presubmit_entries())
                self.assertNotIn("Nightly part:", result.stdout)

    def test_main_is_the_nightly_less_exactly_the_requesting_cases(self):
        result = nightly_part("main")
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = [e for e in self.nightly_matrix() if not self.is_writer(e)]
        self.assertEqual(lines_tagged(result, "TASK"), expected)
        self.assertEqual(len(self.nightly_matrix()) - len(expected), len(WRITERS))
        left_out = ",".join(pathlib.Path(e).parent.name for e in self.nightly_matrix() if self.is_writer(e))
        self.assertIn(f"Nightly part: main ({len(expected)} of {len(self.nightly_matrix())} cases); left out: {left_out}\n", result.stdout)
        # A roster case in the writers part (pdb-remediation-pr 2026-10-14 to
        # 2026-10-17 and since 2026-10-26; vcs-spent-branch-reuse since
        # 2026-10-23) leaves the main part's
        # export: the other part grades it.
        self.assertEqual(lines_tagged(result, "ROSTER"), [",".join(c for c in eval_rosters.blocking_roster() if c not in WRITERS)])

    def test_writers_is_exactly_the_requesting_cases_in_matrix_order(self):
        result = nightly_part("writers")
        self.assertEqual(result.returncode, 0, result.stderr)
        tasks = lines_tagged(result, "TASK")
        self.assertEqual(tasks, [e for e in self.nightly_matrix() if self.is_writer(e)])
        self.assertEqual(sorted(pathlib.Path(t).parent.name for t in tasks), WRITERS)
        self.assertIn(f"Nightly part: writers ({len(tasks)} of {len(self.nightly_matrix())} cases); left out: ", result.stdout)
        # The export is the roster intersected with the part: a roster name
        # the suite never grades would trip bench-gate's misspelled-roster
        # banner, so only requesting cases on the roster are named
        # (pdb-remediation-pr and vcs-spent-branch-reuse since 2026-10-26;
        # vcs-spent-branch-reuse alone from 2026-10-23; empty from
        # pdb-remediation-pr's demotion of 2026-10-17, #3120, until then).
        self.assertEqual(lines_tagged(result, "ROSTER"), [",".join(c for c in eval_rosters.blocking_roster() if c in WRITERS)])

    def test_the_two_parts_cover_the_nightly_once(self):
        main = nightly_part("main")
        writers = nightly_part("writers")
        both = lines_tagged(main, "TASK") + lines_tagged(writers, "TASK")
        self.assertEqual(sorted(both), sorted(self.nightly_matrix()))

    def test_writers_on_the_inject_lane_does_not_trip_the_lanes_roster_guard(self):
        # The guard stops a lane whose exclusions empty the export; a
        # writers night narrows it to the part's roster cases by design, and
        # none of them is inject-excluded.
        result = load_matrix_through_the_part({"EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": "writers", "AGENT_TRANSPORT": "inject"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lines_tagged(result, "ROSTER"), [",".join(c for c in eval_rosters.blocking_roster() if c in WRITERS)])

    def test_an_unknown_part_is_refused(self):
        for tier in ("nightly", "presubmit"):
            with self.subTest(tier=tier):
                result = load_matrix_through_the_part({"EVAL_TIER": tier, "EVAL_NIGHTLY_PART": "writer"})
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("EVAL_NIGHTLY_PART must be 'all', 'main', 'main-a', 'main-b', 'main-c', 'main-d', 'main-e', 'writers', 'writers-a', 'writers-b' or 'writers-c', got 'writer'", result.stderr)
                self.assertNotIn("TASK ", result.stdout)

    def test_a_part_outside_the_nightly_is_refused(self):
        for part in ("main", *MAIN_SHARDS, "writers", *WRITERS_THIRDS):
            for env in ({}, {"EVAL_TIER": "presubmit"}):
                with self.subTest(part=part, env=env):
                    result = load_matrix_through_the_part({**env, "EVAL_NIGHTLY_PART": part})
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn(f"EVAL_NIGHTLY_PART={part} selects part of the nightly matrix, but EVAL_TIER=presubmit", result.stderr)
                    self.assertNotIn("TASK ", result.stdout)

    def script_answers(self, names: list[str], call: str) -> dict[str, str]:
        """Each name's answer from the script's own helpers: task_stack,
        infra_lock_exempt, unit_state_lock and unit_cost_hint."""
        helpers = "\n".join(
            lifted_block(rf"^{fn}\(\) \{{.*?^\}}$")
            for fn in ("task_stack", "infra_lock_exempt", "unit_state_lock", "unit_cost_hint")
        )
        body = helpers + "\n" + "\n".join(f'printf "%s\\t%s\\n" "{n}" "$({call.format(name=n)})"' for n in names)
        result = run_bash(f'BENCH_DIR="{BENCH_DIR}"\n' + body)
        self.assertEqual(result.returncode, 0, result.stderr)
        return dict(line.split("\t", 1) for line in result.stdout.splitlines())

    def stack_cases(self, names: list[str]) -> set[str]:
        """The cases that take lock-infra, as the script decides it."""
        answers = self.script_answers(
            names,
            '[ -n "$(task_stack "${{BENCH_DIR}}/tasks/{name}/task.yaml")" ] && ! infra_lock_exempt {name} && echo stack || true',
        )
        return {n for n, a in answers.items() if a == "stack"}

    def main_shards(self) -> list[list[str]]:
        out = []
        for part in MAIN_SHARDS:
            result = nightly_part(part)
            self.assertEqual(result.returncode, 0, result.stderr)
            out.append(lines_tagged(result, "TASK"))
        return out

    @staticmethod
    def names(entries: list[str]) -> list[str]:
        return [pathlib.Path(e).parent.name for e in entries]

    @staticmethod
    def listed(name: str) -> list[str]:
        lines = [line.split("#")[0].strip() for line in (HACK_DIR / "eval" / name).read_text(encoding="utf-8").splitlines()]
        return [n for n in lines if n]

    def onboarding(self, names: list[str]) -> set[str]:
        return {n for n, lock in self.script_answers(names, "unit_state_lock {name}").items() if lock == "onboarding"}

    def test_the_main_shards_cover_main_once_in_matrix_order(self):
        shards = self.main_shards()
        main = [e for e in self.nightly_matrix() if not self.is_writer(e)]
        self.assertEqual(sorted(sum(shards, [])), sorted(main))
        for i, shard in enumerate(shards):
            for other in shards[i + 1:]:
                self.assertFalse(set(shard) & set(other))
            self.assertEqual(shard, [e for e in main if e in shard])

    def test_the_stack_chains_balance_and_main_a_holds_none(self):
        # Two chains set a main shard's length: the stack units' one-at-a-time
        # chain under lock-infra, and the onboarding cases' chain under their
        # state lock, which all run in main-a (#3384, #4238). The onboarding
        # chain alone ran 380-480 min a night in November 2026, so main-a
        # carries it and no other stack case, and the four lists deal every
        # other stack case across main-b to main-e, each chain its stack
        # cases' unit_cost_hint summed, within one case's worth of the others.
        shards = self.main_shards()
        every = self.names(sum(shards, []))
        stack = self.stack_cases(every)
        onboarding = self.onboarding(every)
        cost = {n: int(x) for n, x in self.script_answers(sorted(stack), "unit_cost_hint {name}").items()}
        stray = sorted(n for n in self.names(shards[0]) if n in stack and n not in onboarding)
        self.assertEqual(stray, [], f"stack cases in main-a beside the onboarding chain: {stray}; list each in one of hack/eval/{', '.join(MAIN_LISTS)}")
        chains = [sum(cost[n] for n in self.names(shard) if n in stack) for shard in shards[1:]]
        for chain in chains:
            self.assertGreater(chain, 0)
        self.assertLessEqual(
            max(chains) - min(chains),
            max(cost.values()),
            f"the stack chains of main-b to main-e are {chains}s; move a stack case between the hack/eval/nightly-main-*.txt lists",
        )

    def test_the_cases_without_a_stack_split_roughly_evenly(self):
        shards = self.main_shards()
        stack = self.stack_cases(self.names(sum(shards, [])))
        plain = [sum(1 for n in self.names(shard) if n not in stack) for shard in shards]
        # Within a quarter of one shard's share (7 today, against a spread of
        # 6): a fifth of all plain cases would be a whole share and let a bad
        # shift through.
        self.assertLessEqual(max(plain) - min(plain), max(6, sum(plain) // len(shards) // 4), plain)

    def test_every_main_list_line_names_a_stack_case_of_main_once(self):
        main = self.names([e for e in self.nightly_matrix() if not self.is_writer(e)])
        stack = self.stack_cases(main)
        onboarding = self.onboarding(main)
        lists = [self.listed(name) for name in MAIN_LISTS]
        seen: dict[str, str] = {}
        for name, listed in zip(MAIN_LISTS, lists):
            self.assertTrue(listed, name)
            for case in listed:
                with self.subTest(case=case, list=name):
                    self.assertIn(case, stack, "a line here moves only a stack-bearing case of the main part")
                    self.assertNotIn(case, onboarding, "an onboarding case stays in main-a whatever the lists say")
                    self.assertNotIn(case, seen, f"also on {seen.get(case)}: a case on two lists runs in the first and never in the second")
                    seen[case] = name
        for shard, listed in zip(self.main_shards()[1:], lists):
            self.assertEqual(sorted(set(self.names(shard)) & stack), sorted(listed))

    def test_the_onboarding_cases_share_main_a(self):
        # They rewrite one install's onboarding state; only a run on one
        # install keeps them apart.
        shards = self.main_shards()
        onboarding = self.onboarding(self.names(sum(shards, [])))
        self.assertTrue(onboarding, "the nightly runs onboarding cases")
        self.assertLessEqual(onboarding, set(self.names(shards[0])))
        self.assertFalse(onboarding & set(self.names(sum(shards[1:], []))))

    def test_two_stacks_that_write_the_cron_roster_never_run_at_once(self):
        # The roster is one file, and each such stack rewrites an entry of it
        # through Hermes. lock-infra keeps two lock takers apart and a shared
        # state lock keeps its holders apart; a case off the infra lock
        # (infra_lock_exempt) has neither with a stack outside its state
        # lock, so the two must run in different shards, on different installs.
        shards = self.main_shards()
        every = self.names(sum(shards, []))
        stacks = self.script_answers(every, 'task_stack "${{BENCH_DIR}}/tasks/{name}/task.yaml"')
        takes_lock = self.stack_cases(every)
        state_lock = self.script_answers(every, "unit_state_lock {name}")

        def writes_roster(case: str) -> bool:
            stack = stacks.get(case, "")
            if not stack:
                return False
            text = "\n".join(
                p.read_text(encoding="utf-8")
                for p in sorted((TF_ROOT / stack).rglob("*"))
                if p.is_file() and p.suffix in STACK_SOURCE_SUFFIXES
            )
            return bool(ROSTER_WRITE.search(text))

        writers = [case for case in every if writes_roster(case)]
        self.assertEqual(sorted(writers), sorted(ROSTER_WRITERS))
        for shard in shards:
            here = [case for case in self.names(shard) if case in writers]
            for i, one in enumerate(here):
                for other in here[i + 1:]:
                    with self.subTest(one=one, other=other):
                        both_take_the_lock = one in takes_lock and other in takes_lock
                        share_a_state_lock = bool(state_lock.get(one)) and state_lock.get(one) == state_lock.get(other)
                        self.assertTrue(
                            both_take_the_lock or share_a_state_lock,
                            f"{one} and {other} run in one shard, both stacks write the cron roster, and no lock keeps them apart",
                        )

    def test_a_cases_shard_depends_on_its_name_alone(self):
        # The shards are five periodics that each check out main; a case added
        # to the matrix between their checkouts must not move any other.
        main = [e for e in self.nightly_matrix() if not self.is_writer(e)]
        shards = self.main_shards()
        # The roster files whole, so the exclusion list still names a case in them.
        reordered = list(reversed(presubmit_entries() + nightly_entries()))
        with tempfile.TemporaryDirectory() as tmp:
            hack = pathlib.Path(tmp) / "hack"
            shutil.copytree(HACK_DIR / "eval", hack / "eval")
            presubmit = set(presubmit_entries())
            # Same cases, reversed order, in both files.
            (hack / "eval" / "nightly-cases.txt").write_text("".join(f"{e}\n" for e in reordered if e not in presubmit), encoding="utf-8")
            for part, expected in zip(MAIN_SHARDS[1:], shards[1:]):
                again = load_matrix_through_the_part({"EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": part}, hack_dir=hack)
                self.assertEqual(again.returncode, 0, again.stderr)
                self.assertEqual(sorted(lines_tagged(again, "TASK")), sorted(expected))
        self.assertEqual(sum(len(shard) for shard in shards), len(main))

    def test_the_main_shards_export_only_their_own_roster_cases(self):
        for part, tasks in zip(MAIN_SHARDS, self.main_shards()):
            with self.subTest(part=part):
                result = nightly_part(part)
                names = set(self.names(tasks))
                self.assertEqual(lines_tagged(result, "ROSTER"), [",".join(c for c in eval_rosters.blocking_roster() if c in names)])
                self.assertIn(f"Nightly part: {part} ({len(tasks)} of {len(self.nightly_matrix())} cases); left out: ", result.stdout)

    # The writers part as three periodics on three leased projects (#4238):
    # the project's one GitOps repository is why the writers run one at a
    # time, so three repositories run three at once. Placed by name alone,
    # as the main shards are: nightly-writers-b.txt and nightly-writers-c.txt.

    def thirds(self) -> tuple[list[str], list[str], list[str]]:
        out = []
        for part in WRITERS_THIRDS:
            result = nightly_part(part)
            self.assertEqual(result.returncode, 0, result.stderr)
            out.append(lines_tagged(result, "TASK"))
        return out[0], out[1], out[2]

    def test_the_thirds_cover_writers_once_in_matrix_order(self):
        a, b, c = self.thirds()
        writers = [e for e in self.nightly_matrix() if self.is_writer(e)]
        self.assertEqual(sorted(a + b + c), sorted(writers))
        self.assertFalse((set(a) & set(b)) | (set(b) & set(c)) | (set(a) & set(c)))
        for third in (a, b, c):
            self.assertEqual(third, [e for e in writers if e in third])

    def test_the_thirds_balance_by_count(self):
        # A third's units run one at a time, so its length is its case count
        # times the repetitions; the two lists keep the counts within one.
        a, b, c = self.thirds()
        counts = sorted(len(t) for t in (a, b, c))
        self.assertLessEqual(
            counts[-1] - counts[0],
            1,
            f"writers-a has {len(a)} cases, writers-b {len(b)}, writers-c {len(c)}; list a requesting case in, or out of, "
            "hack/eval/nightly-writers-b.txt or nightly-writers-c.txt",
        )

    def test_every_writers_list_line_names_a_writer_once(self):
        b, c = self.listed("nightly-writers-b.txt"), self.listed("nightly-writers-c.txt")
        self.assertTrue(b and c)
        for name in b + c:
            with self.subTest(name=name):
                self.assertIn(name, WRITERS, "a line here moves only a writer: a case that requests a pull request, a stopped ask or a writes_alone case")
        self.assertFalse(set(b) & set(c), "a case on both lists would run in writers-b and never in writers-c")
        _, third_b, third_c = self.thirds()
        self.assertEqual(sorted(self.names(third_b)), sorted(b))
        self.assertEqual(sorted(self.names(third_c)), sorted(c))

    def test_a_writers_third_depends_on_its_name_alone(self):
        _, b, _ = self.thirds()
        # The roster files whole, so the exclusion list still names a case in them.
        reordered = list(reversed(presubmit_entries() + nightly_entries()))
        with tempfile.TemporaryDirectory() as tmp:
            hack = pathlib.Path(tmp) / "hack"
            shutil.copytree(HACK_DIR / "eval", hack / "eval")
            presubmit = set(presubmit_entries())
            (hack / "eval" / "nightly-cases.txt").write_text("".join(f"{e}\n" for e in reordered if e not in presubmit), encoding="utf-8")
            again = load_matrix_through_the_part({"EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": "writers-b"}, hack_dir=hack)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(sorted(lines_tagged(again, "TASK")), sorted(b))

    def test_the_thirds_export_only_their_own_roster_cases(self):
        # A third with no roster case exports an empty roster by design, as a
        # half does (the roster block's comment on NIGHTLY_PART_DROPPED).
        for part, tasks in zip(WRITERS_THIRDS, self.thirds()):
            with self.subTest(part=part):
                result = nightly_part(part)
                names = set(self.names(tasks))
                self.assertEqual(lines_tagged(result, "ROSTER"), [",".join(c for c in eval_rosters.blocking_roster() if c in names)])
                self.assertIn(f"Nightly part: {part} ({len(tasks)} of {len(self.nightly_matrix())} cases); left out: ", result.stdout)

    def test_an_empty_part_is_refused(self):
        result = load_matrix_through_the_part({"EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": "writers"}, requesting=[], writes_alone=[], stopped_asks=[])
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("EVAL_NIGHTLY_PART=writers selects no case", result.stderr)
        self.assertNotIn("TASK ", result.stdout)
        every_case = [pathlib.Path(e).parent.name for e in self.nightly_matrix()]
        result = load_matrix_through_the_part({"EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": "main"}, requesting=every_case)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("EVAL_NIGHTLY_PART=main selects no case", result.stderr)

    def test_the_part_is_applied_after_the_lane_step_and_before_the_fan_out(self):
        src = SCRIPT.read_text(encoding="utf-8")
        tier = src.index('EVAL_TIER="${EVAL_TIER:-presubmit}"')
        check = src.index('EVAL_NIGHTLY_PART="${EVAL_NIGHTLY_PART:-all}"')
        lane = src.index("# ─── The lanes' safeguards")
        step = src.index("# ─── The nightly part")
        roster = src.index("\nBLOCKING_ROSTER_ENTRIES=")
        names = src.index("\nTASK_NAMES=()")
        self.assertLess(tier, check)
        self.assertLess(check, lane)
        self.assertLess(lane, step, "the lane step computes INJECT_LANE_REQUESTING, which the part reads")
        self.assertLess(step, roster)
        self.assertLess(step, names, "TASK_NAMES is built from TASKS; the part must come first")


if __name__ == "__main__":
    unittest.main()
