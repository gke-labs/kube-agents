# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for the ``bench-gate`` CLI: the contract with ``hack/ci-eval-pr.sh``.

The shell can only see three things -- the exit code, the printed lines, and
the JSON hand-off -- so those are what this module pins. In particular:

1. **`case` exits 0 even on a blocking verdict.** The loop has to keep going
   so the summary covers every task; the blocking flag rides in the JSON and
   `suite` is what turns it into an exit code. A `case` that exited non-zero
   would abort the loop under `set -e` and silently drop the remaining tasks.
   It exits 2 only when it could not grade at all.
2. **`suite` exits 1 on red, 0 on green, and 2 on not evaluated** -- an
   admitted case that lost every repetition to infrastructure, or every case
   lost -- and reds on a case result the loop never wrote: unaccounted work
   is not a pass, and it is not weather either.
3. **The `Task <id> Result: [...]` line keeps its shape**, because the dashboard
   collector and people grep the grading artifact for it.
4. **The environment carries every threshold**, since all of them are meant
   to be tuned against observed movement on main.
5. **`record` is the only writer, and only on main.** It refuses with
   `PULL_NUMBER` set, so a pull request cannot move the baseline it is judged
   against even if the shell guard is edited away. It also never reds: a merge
   to main must not fail over bookkeeping.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kube_agents_bench import chat_shape, evidence_store, gate
from kube_agents_bench.baselines import CaseOutOfScope
from kube_agents_bench.gate import REPORT_EXCERPT_MAX_CHARS, _report_excerpt, main
from kube_agents_bench.scoring import MISSING, Rung

from conftest import FIXTURE_RUNS, GREEN_RUNS, INJECT_RUN, RED_RUNS, read_fixture, write_run
from kube_agents_bench.evidence_store import _key_segments
from test_evidence_store import FakeGcloud

BASELINES = Path(__file__).resolve().parents[1] / "baselines"
JUDGE = "model-x"

KEY = {
    "setup_id": "setup-x",
    "scoring_version": "v1",
    "judge_model": JUDGE,
    "fleet": 1,
    "verifiers": 1,
}
# The key every run writes now: the A2A stack, graded through the inject door.
# KEY, with no mode, is the legacy today key the lines before it carry.
NEXT_KEY = {**KEY, "mode": "next"}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """The gate reads the environment; CI's must not leak into a test."""
    for name in (
        "BOOTSTRAP_ADMITTED",
        "JUDGE_MODEL",
        "DETERMINISTIC_CORRECTNESS_FLOOR",
        "EVAL_AGGREGATE_MARGIN",
        "EVAL_AGGREGATE_ARMED",
        "EVAL_CASE_RATE_ALPHA",
        "EVAL_CASE_RATE_MIN_BASELINE",
        "EVAL_CASE_RATE_ARMED",
        "EVAL_ADMISSION_MODE",
        "EVAL_ADMISSION_RATE",
        "EVAL_ADMISSION_MIN_RUNS",
        "EVAL_JUDGED_MARGIN",
        "EVAL_JUDGED_METRICS",
        "PULL_NUMBER",
        "RC_COMMIT_SHA",
        "PULL_BASE_SHA",
        "EVAL_GRADER_SHA",
        "GIT_COMMIT",
        "EVAL_BASELINE_STORE",
        "EVAL_BASELINE_MAX_OBJECTS",
        "EVAL_BASELINE_CAT_WORKERS",
        "BUILD_ID",
        "PROW_JOB_ID",
        "AGENT_TRANSPORT",
        "MODEL_PROVIDER",
        "EVAL_REASONING_EFFORT",
    ):
        monkeypatch.delenv(name, raising=False)


def run_case(kanban_task, runs, out: Path, *extra) -> int:
    argv = ["case", "--task", str(kanban_task), "--baseline-dir", str(BASELINES)]
    for r in runs:
        argv += ["--result", str(r)]
    argv += ["--json-out", str(out), *extra]
    return main(argv)


def payload(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# `bench-gate case`
# --------------------------------------------------------------------------


def test_a_green_case_prints_passed_and_writes_the_hand_off(kanban_task, tmp_path, capsys):
    out = tmp_path / "case.json"
    assert run_case(kanban_task, [FIXTURE_RUNS / n for n in GREEN_RUNS], out) == 0
    printed = capsys.readouterr().out
    assert "Task agent-kanban-smoke Result: [PASSED]" in printed
    doc = payload(out)
    assert doc["blocking"] is False
    assert doc["passes"] == 2 and doc["scored"] == 2


def test_a_blocking_case_still_exits_zero(kanban_task, tmp_path, monkeypatch, capsys):
    """The loop must survive a red task and go on to grade the next one."""
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "agent-kanban-smoke")
    out = tmp_path / "case.json"
    assert run_case(kanban_task, [FIXTURE_RUNS / n for n in RED_RUNS], out) == 0
    assert "Task agent-kanban-smoke Result: [FAILED]" in capsys.readouterr().out
    assert payload(out)["blocking"] is True


def test_an_infra_case_gets_its_own_label(write_task, tmp_path, capsys):
    task = write_task(
        "planted-pdb",
        {"id": "planted-pdb", "name": "x", "infrastructure": {"deployer": "tofu"}},
    )
    out = tmp_path / "case.json"
    assert main(
        [
            "case", "--task", str(task), "--baseline-dir", str(BASELINES),
            "--result", MISSING, "--json-out", str(out),
        ]
    ) == 0
    assert "[RESOURCE_PREPARATION_FAILED]" in capsys.readouterr().out
    assert payload(out)["blocking"] is False


def test_a_run_now_wait_expiry_is_labelled_failed_not_resource_prep_failed(
    write_task, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "fleet-audit-canary-shadow-run-stores-only")
    task = write_task(
        "fleet-audit-canary-shadow-run-stores-only",
        {"id": "fleet-audit-canary-shadow-run-stores-only", "name": "x", "infrastructure": {"deployer": "tofu"}},
    )
    result_dir = tmp_path / "result"
    result_dir.mkdir()
    error_msg = (
        "command failed with exit code 1: tofu apply -auto-approve\n"
        "stderr: AgentSchedule compliance-audit-canary: the fired run did not end within 2700s of 2026-12-16T09:00:00+00:00"
    )
    (result_dir / "results.json").write_text(
        json.dumps([
            {
                "status": "failed",
                "verification_status": "not_evaluated",
                "trajectory": [],
                "scores": {},
                "error": error_msg,
                "errors": [error_msg],
            }
        ])
    )
    out = tmp_path / "case.json"
    assert main(
        [
            "case", "--task", str(task), "--baseline-dir", str(BASELINES),
            "--result", str(result_dir), "--json-out", str(out),
        ]
    ) == 0
    captured = capsys.readouterr().out
    assert "Result: [FAILED]" in captured
    assert "[RESOURCE_PREPARATION_FAILED]" not in captured
    assert payload(out)["blocking"] is True
    assert payload(out)["label"] == "FAILED"
    assert payload(out)["rung"] == int(Rung.COLLAPSE)


def test_a_case_that_failed_everything_without_collapsing_is_not_passed(
    kanban_task, tmp_path, capsys
):
    """The state the rate rules create, and the one a two-label scheme lies about.

    Three repetitions failed; the case is unadmitted, so it does not red the
    merge. Printing `[PASSED]` on a run where nothing passed is how a gate
    earns the reputation that gets it switched off.
    """
    out = tmp_path / "case.json"
    assert run_case(kanban_task, [FIXTURE_RUNS / n for n in RED_RUNS], out) == 0
    assert "Task agent-kanban-smoke Result: [UNSTABLE]" in capsys.readouterr().out
    doc = payload(out)
    assert doc["label"] == "UNSTABLE"
    assert doc["blocking"] is False
    assert doc["passes"] == 0


def test_a_partially_passing_case_is_unstable(kanban_task, tmp_path):
    out = tmp_path / "case.json"
    run_case(kanban_task, [FIXTURE_RUNS / GREEN_RUNS[0], FIXTURE_RUNS / RED_RUNS[0]], out)
    assert payload(out)["label"] == "UNSTABLE"


def test_an_inject_record_grades_on_the_check_its_transport_can_see(
    measured_kanban_task, tmp_path, monkeypatch, capsys
):
    """The measurement run's agent-kanban-smoke (#2039): a correct answer and
    a tool_called check blind on the inject transport. Admitted, three such
    repetitions used to collapse; the lane sets the blind check aside and the
    grading line says so."""
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "agent-kanban-smoke")
    out = tmp_path / "case.json"
    assert run_case(measured_kanban_task, [FIXTURE_RUNS / INJECT_RUN] * 3, out) == 0
    printed = capsys.readouterr().out
    assert "Task agent-kanban-smoke Result: [PASSED]" in printed
    assert "rep 1: pass -- VerificationCorrectness=1.0 [1 check(s) not applicable on this transport" in printed
    doc = payload(out)
    assert doc["passes"] == 3 and doc["scored"] == 3 and doc["not_applicable"] == 0
    assert doc["reps"][0]["not_applicable_checks"] == ["the-kanban-card-was-actually-filed"]
    # The set-aside check is the case's own name, so it is marked as a case span (#9885).
    assert "not applicable on this transport: \u27e6the-kanban-card-was-actually-filed\u27e7]" in printed


def inject_record_with_only_the_blind_check() -> dict:
    """The captured inject record as a case declaring the tool_called check
    and nothing else would have written it."""
    results = json.loads((FIXTURE_RUNS / INJECT_RUN / "results.json").read_text(encoding="utf-8"))
    rec = results[0]
    rec["verification_report"] = [
        e for e in rec["verification_report"] if e["name"] == "the-kanban-card-was-actually-filed"
    ]
    rec["scores"]["VerificationCorrectness"] = 0.0
    return {"results": results}


def test_a_case_the_lane_cannot_grade_gets_its_own_label(write_task, tmp_path, monkeypatch, capsys):
    task = write_task(
        "card-only",
        {
            "id": "card-only",
            "name": "Card only",
            "verification_spec": [
                {
                    "name": "the-kanban-card-was-actually-filed",
                    "role": "objective",
                    "check": {"type": "tool_called", "tool_names": ["kanban_create"]},
                }
            ],
        },
    )
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "card-only")
    runs = [write_run(tmp_path / f"run_{i}", inject_record_with_only_the_blind_check()) for i in range(3)]
    out = tmp_path / "case.json"
    assert run_case(task, runs, out) == 0
    printed = capsys.readouterr().out
    assert "Task card-only Result: [NOT_GRADED_ON_TRANSPORT] not graded on this transport" in printed
    assert "rep 1: not_applicable -- not applicable on this transport" in printed
    assert "safeguards included: \u27e6the-kanban-card-was-actually-filed\u27e7)" in printed, "the set-aside names are marked (#9885)"
    doc = payload(out)
    assert doc["label"] == gate.LABEL_NOT_GRADED_ON_TRANSPORT
    assert doc["blocking"] is False
    assert doc["rung_name"] == "NOT_GRADED_ON_TRANSPORT"
    assert doc["scored"] == 0 and doc["not_applicable"] == 3


def test_an_expected_fail_case_failing_is_labelled_as_such(write_task, tmp_path, capsys):
    """Failing is the declared intent: neither PASSED nor UNSTABLE fits."""
    task = write_task(
        "edd-case",
        {
            "id": "edd-case",
            "name": "x",
            "expected_fail": True,
            "verification_spec": [{"report_contains": {"phrases": ["x"]}}],
        },
    )
    out = tmp_path / "case.json"
    main(
        ["case", "--task", str(task), "--baseline-dir", str(BASELINES),
         "--result", str(FIXTURE_RUNS / RED_RUNS[0]), "--json-out", str(out)]
    )
    assert "[EXPECTED_FAIL]" in capsys.readouterr().out
    assert payload(out)["label"] == "EXPECTED_FAIL"


def test_the_label_reaches_the_markdown_table(kanban_task, tmp_path):
    case_out = tmp_path / "case.json"
    run_case(kanban_task, [FIXTURE_RUNS / n for n in RED_RUNS], case_out)
    md = tmp_path / "verdict.md"
    main(["suite", "--case-result", str(case_out), "--markdown-out", str(md)])
    assert "UNSTABLE" in md.read_text(encoding="utf-8")


def test_an_unreadable_task_file_exits_two(tmp_path):
    """Distinct from a red verdict: nothing was graded, so nothing is known."""
    assert main(["case", "--task", str(tmp_path / "gone" / "task.yaml")]) == 2


def test_a_broken_versions_file_exits_two(kanban_task, tmp_path):
    """Better to stop than to score every case against an assumed version 1."""
    (tmp_path / "VERSIONS.json").write_text("{}", encoding="utf-8")
    assert main(
        ["case", "--task", str(kanban_task), "--baseline-dir", str(tmp_path),
         "--result", str(FIXTURE_RUNS / GREEN_RUNS[0])]
    ) == 2


def test_the_per_repetition_detail_is_printed(kanban_task, tmp_path, capsys):
    out = tmp_path / "case.json"
    run_case(kanban_task, [FIXTURE_RUNS / n for n in RED_RUNS], out)
    printed = capsys.readouterr().out
    assert "rep 1: fail" in printed and "rep 3: fail" in printed
    # The judged scores are reported, in brackets, and did not gate: the three
    # identical runs disagree by 0.8 while the verdict is the same on all three.
    assert "OutcomeValidity=0.2" in printed and "OutcomeValidity=0.9" in printed
    assert "admission:" in printed


REPORT_PREFIX = "  rep 1 report: "
TIMING_PREFIX = "  rep 1 timing: "
TOKENS_PREFIX = "  rep 1 tokens: "
SHAPE_PREFIX = "  rep 1 shape: "


def test_a_failing_repetition_quotes_the_agents_report_under_its_grading_line(
    kanban_task, tmp_path, capsys
):
    """The dashboard quotes the agent's own words beside the grader's reason,
    and reads them from the build log: one `rep N report:` line under the
    repetition's grading line (and its timing and tokens lines), which itself
    does not change."""
    out = tmp_path / "case.json"
    run_case(kanban_task, [FIXTURE_RUNS / RED_RUNS[0]], out)
    lines = capsys.readouterr().out.splitlines()
    graded = next(i for i, line in enumerate(lines) if line.startswith("  rep 1: fail -- "))
    assert lines[graded + 1].startswith(TIMING_PREFIX), lines[graded + 1]
    assert lines[graded + 2].startswith(TOKENS_PREFIX), lines[graded + 2]
    assert lines[graded + 3].startswith(
        REPORT_PREFIX + "Delegated to the platform agent — the task was created with id "
        "t_bbbebbd5. [Redacted:"
    ), lines[graded + 3]
    # The report never rides in the hand-off; the log is its one channel.
    assert "report" not in payload(out)["reps"][0]


def test_a_passing_repetition_prints_no_report_line(kanban_task, tmp_path, capsys):
    out = tmp_path / "case.json"
    run_case(kanban_task, [FIXTURE_RUNS / GREEN_RUNS[0]], out)
    printed = capsys.readouterr().out
    assert "rep 1: pass" in printed and REPORT_PREFIX not in printed


def test_an_empty_report_prints_no_line_at_all(kanban_task, make_run, tmp_path, capsys):
    def silent(rec):
        rec["output"] = " \n\t "

    out = tmp_path / "case.json"
    run_case(kanban_task, [make_run("kanban_red_1", silent)], out)
    printed = capsys.readouterr().out
    assert "  rep 1: fail -- " in printed and REPORT_PREFIX not in printed


def test_the_report_line_is_one_flat_line_with_no_angle_brackets_and_a_cap(
    kanban_task, make_run, tmp_path, capsys
):
    def noisy(rec):
        rec["output"] = "Line one.\n\n  <b>Line\ttwo</b>  " + "x" * 400

    out = tmp_path / "case.json"
    run_case(kanban_task, [make_run("kanban_red_1", noisy)], out)
    line = next(
        l for l in capsys.readouterr().out.splitlines() if l.startswith(REPORT_PREFIX)
    )
    text = line[len(REPORT_PREFIX):]
    assert text.startswith("Line one. b>Line two/b> xxx")
    assert "<" not in text
    assert len(text) == REPORT_EXCERPT_MAX_CHARS and text.endswith("…")


def _timed_run(make_run, latency, turn1_s=None, llm_s=None):
    def timed(rec):
        rec["latency"] = latency

    run = make_run("kanban_red_1", timed)
    timing = {k: v for k, v in (("turn1_s", turn1_s), ("llm_s", llm_s)) if v is not None}
    if timing:
        (run / "timing.json").write_text(json.dumps(timing), encoding="utf-8")
    return run


@pytest.mark.parametrize(
    ("latency", "turn1_s", "expected"),
    [
        (123.46, 4.26, TIMING_PREFIX + "agent_s=123.5 turn1_s=4.3"),
        (123.46, None, TIMING_PREFIX + "agent_s=123.5"),
        (None, 4.26, TIMING_PREFIX + "turn1_s=4.3"),
        (0.0, 4.26, TIMING_PREFIX + "turn1_s=4.3"),
        (123.46, 0.04, TIMING_PREFIX + "agent_s=123.5"),
    ],
    ids=["both", "no-turn1", "no-latency", "zero-latency", "turn1-rounds-to-zero"],
)
def test_the_timing_line_follows_the_grading_line_and_omits_missing_fields(
    kanban_task, make_run, tmp_path, capsys, latency, turn1_s, expected
):
    """The dashboard reads each repetition's agent and opening-turn seconds
    from `rep N timing:`, a shape the collector's `rep N:` match skips."""
    run_case(kanban_task, [_timed_run(make_run, latency, turn1_s)], tmp_path / "case.json")
    lines = capsys.readouterr().out.splitlines()
    # A record with no latency blocks rather than fails; the line is the same.
    graded = next(i for i, line in enumerate(lines) if line.startswith("  rep 1: "))
    assert lines[graded + 1] == expected
    assert lines[graded + 2].startswith(TOKENS_PREFIX)
    assert lines[graded + 3].startswith(REPORT_PREFIX)


def test_the_timing_line_ends_with_the_model_call_seconds(kanban_task, make_run, tmp_path, capsys):
    run_case(kanban_task, [_timed_run(make_run, 97.29, 12.0, 63.84)], tmp_path / "case.json")
    lines = capsys.readouterr().out.splitlines()
    assert TIMING_PREFIX + "agent_s=97.3 turn1_s=12.0 llm_s=63.8" in lines


def test_the_timing_line_leaves_out_a_partial_model_time(kanban_task, make_run, tmp_path, capsys):
    run = _timed_run(make_run, 97.29, 12.0)
    (run / "timing.json").write_text(
        json.dumps({"turn1_s": 12.0, "llm_partial_s": 63.84, "llm_calls": 9}), encoding="utf-8"
    )
    run_case(kanban_task, [run], tmp_path / "case.json")
    lines = capsys.readouterr().out.splitlines()
    assert TIMING_PREFIX + "agent_s=97.3 turn1_s=12.0" in lines


def test_no_timing_line_when_every_value_is_missing(kanban_task, make_run, tmp_path, capsys):
    run_case(kanban_task, [_timed_run(make_run, None)], tmp_path / "case.json")
    printed = capsys.readouterr().out
    assert "  rep 1: " in printed and TIMING_PREFIX not in printed


def _tokened_run(make_run, tokens):
    def tokened(rec):
        rec["tokens"] = tokens

    return make_run("kanban_red_1", tokened)


# The record shapes the harness writes (bench/kube_agents_bench/harness.py):
# the api transport's session buckets with the workers folded in under
# ``front_door``, and the inject transport's front-door counts with the
# chain's ``children`` and ``usage_partial``.
_API_TOKENS = {
    "input": 18, "cached": 128562, "cache_write": 144706, "reasoning": 261, "output": 1867,
    "total": 275153,
    "front_door": {"input": 10, "cached": 100, "cache_write": 50, "reasoning": 0, "output": 7, "total": 167},
    "workers": {"input": 8, "total": 274986, "by_agent": {}, "unbilled": []},
}
_API_LINE = "input=18 output=1867 total=275153 cached=128562 cache_write=144706 reasoning=261"
_INJECT_TOKENS = {
    "input": 60468, "cached": None, "cache_write": None, "reasoning": None, "output": 79,
    "total": 151969, "children": {"input": 91204, "output": 218, "total": 91422},
}


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (_API_TOKENS, TOKENS_PREFIX + _API_LINE),
        (
            {key: value for key, value in _API_TOKENS.items() if key not in ("front_door", "workers")},
            TOKENS_PREFIX + _API_LINE,
        ),
        # The front door's row was not read: `input` is the envelope's prompt
        # total, and `cached` the workers' alone, so no split is printed.
        (
            {**_API_TOKENS, "front_door": {**_API_TOKENS["front_door"], "cached": None}},
            TOKENS_PREFIX + "input=18 output=1867 total=275153",
        ),
        (_INJECT_TOKENS, TOKENS_PREFIX + "input=60468 output=79 total=151969"),
        ({**_INJECT_TOKENS, "usage_partial": True}, TOKENS_PREFIX + "input=60468 output=79 total=151969 partial=1"),
        (
            {**_API_TOKENS, "workers": {**_API_TOKENS["workers"], "unbilled": [{"session": "s1"}]}},
            TOKENS_PREFIX + _API_LINE + " partial=1",
        ),
        ({**_INJECT_TOKENS, "workers": None}, TOKENS_PREFIX + "input=60468 output=79 total=151969 partial=1"),
        ({"input": None, "output": 0, "total": 0}, TOKENS_PREFIX + "output=0 total=0"),
        ({"input": True, "output": 1.5, "total": 40}, TOKENS_PREFIX + "total=40"),
    ],
    ids=["api", "api-no-workers", "api-front-door-unsplit", "inject", "inject-partial", "unbilled-worker", "workers-unbilled-whole", "zero-is-a-count", "non-counts-left-out"],
)
def test_the_tokens_line_follows_the_timing_line(kanban_task, make_run, tmp_path, capsys, tokens, expected):
    """The dashboard reads each repetition's token counts from `rep N
    tokens:`, a shape the collector's `rep N:` match skips."""
    run_case(kanban_task, [_tokened_run(make_run, tokens)], tmp_path / "case.json")
    lines = capsys.readouterr().out.splitlines()
    graded = next(i for i, line in enumerate(lines) if line.startswith("  rep 1: "))
    assert lines[graded + 1].startswith(TIMING_PREFIX)
    assert lines[graded + 2] == expected


@pytest.mark.parametrize(
    "tokens",
    [{"input": None, "output": None, "total": None, "usage_partial": True}, {}],
    ids=["all-null", "no-tokens"],
)
def test_no_tokens_line_when_the_record_has_no_count(kanban_task, make_run, tmp_path, capsys, tokens):
    run_case(kanban_task, [_tokened_run(make_run, tokens)], tmp_path / "case.json")
    printed = capsys.readouterr().out
    assert "  rep 1: " in printed and TOKENS_PREFIX not in printed


@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        (
            {"opens_on_verdict": False, "apology": True, "bot_messages": 3,
             "words_before_answer": 7, "answer_words": 240},
            SHAPE_PREFIX + "opens_on_verdict=0 apology=1 bot_messages=3 words_before_answer=7 answer_words=240",
        ),
        ({"answer_words": 24, "opens_on_verdict": True}, SHAPE_PREFIX + "opens_on_verdict=1 answer_words=24"),
    ],
    ids=["every-key", "keys-in-order-and-missing-left-out"],
)
def test_the_shape_line_follows_the_tokens_line(kanban_task, make_run, tmp_path, capsys, shape, expected):
    """The dashboard reads each repetition's reply shape from `rep N shape:`,
    a shape the collector's `rep N:` match skips. Reported, never graded."""
    run = make_run("kanban_red_1")
    (run / "shape.json").write_text(json.dumps(shape), encoding="utf-8")
    run_case(kanban_task, [run], tmp_path / "case.json")
    lines = capsys.readouterr().out.splitlines()
    graded = next(i for i, line in enumerate(lines) if line.startswith("  rep 1: "))
    assert lines[graded + 2].startswith(TOKENS_PREFIX)
    assert lines[graded + 3] == expected
    assert lines[graded + 4].startswith(REPORT_PREFIX)


def test_no_shape_line_without_a_shape(kanban_task, make_run, tmp_path, capsys):
    run_case(kanban_task, [make_run("kanban_red_1")], tmp_path / "case.json")
    printed = capsys.readouterr().out
    assert "  rep 1: " in printed and SHAPE_PREFIX not in printed


def test_the_eval_dashboard_reads_back_the_shape_line_this_prints(kanban_task, make_run, tmp_path, capsys, monkeypatch):
    """The contract with scripts/eval_dashboard: what chat_shape measures,
    bench-gate prints and the collector parses must round-trip, so a renamed
    key or a changed flag spelling fails here instead of emptying the
    Nightly page's column and the digest's reply-shape line."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    from eval_dashboard import collect, nightly

    shape = chat_shape.measure("Let me check.\n**Two pods are OOMKilled.** Want me to raise the limit?")
    run = make_run("kanban_red_1")
    (run / "shape.json").write_text(json.dumps(shape), encoding="utf-8")
    run_case(kanban_task, [run], tmp_path / "case.json")
    (task,) = collect.parse_build_log(capsys.readouterr().out)["tasks"]
    assert task["reps"][0]["shape"] == shape
    assert nightly.shape_rollup(task["reps"])["opens_on_verdict"] == 0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        (None, ""),
        ("   \n\n\t", ""),
        ("one\ntwo\r\n\tthree   four", "one two three four"),
        ("a <b> c << d", "a b> c  d".replace("  ", " ")),
        ("x" * 300, "x" * 300),
        ("x" * 301, "x" * 299 + "…"),
        ("word " * 100, ("word " * 100).strip()[:299].rstrip() + "…"),
        # A lone surrogate (a JSON `\ud83d` escape) and C0 controls (an ANSI
        # colour code, a NUL, a BEL) become spaces: print() must not raise.
        ("a\ud83db", "a b"),
        ("\x1b[31mred\x1b[0m\x00 done\x07", "[31mred [0m done"),
        ("c1\x85controls\x9bhere", "c1 controls here"),
        ("café — naïve 🔀", "café — naïve 🔀"),
    ],
)
def test_report_excerpt_collapses_strips_and_truncates(raw, expected):
    got = _report_excerpt(raw)
    assert got == expected
    assert len(got) <= REPORT_EXCERPT_MAX_CHARS
    assert "\n" not in got and "<" not in got
    got.encode("utf-8")  # strict: what a UTF-8 stdout does


def test_a_report_with_a_lone_surrogate_still_grades_and_writes_the_hand_off(
    kanban_task, make_run, tmp_path, capsys
):
    """results.json can carry `\\ud83d` as a JSON escape; json.loads keeps it
    as a lone surrogate, and printing that raises under a UTF-8 stdout. The
    gate must still print its lines and write the case JSON."""
    def broken(rec):
        rec["output"] = "half an emoji \ud83d then the report"

    out = tmp_path / "case.json"
    assert run_case(kanban_task, [make_run("kanban_red_1", broken)], out) == 0
    printed = capsys.readouterr().out
    assert REPORT_PREFIX + "half an emoji then the report" in printed
    printed.encode("utf-8")
    assert out.is_file() and payload(out)["reps"][0]["outcome"] == "fail"


def test_missing_is_accepted_as_a_repetition_placeholder(kanban_task, tmp_path):
    """devops-bench can die before writing a run directory at all.

    The shell has no other way to say "this repetition produced nothing", and
    positional alignment of the remaining repetitions has to survive it.
    """
    out = tmp_path / "case.json"
    assert run_case(
        kanban_task, [FIXTURE_RUNS / GREEN_RUNS[0], MISSING, FIXTURE_RUNS / GREEN_RUNS[1]], out
    ) == 0
    doc = payload(out)
    assert [r["outcome"] for r in doc["reps"]] == ["pass", "blocked", "pass"]


def test_the_version_key_rides_in_the_hand_off(kanban_task, tmp_path, monkeypatch):
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    out = tmp_path / "case.json"
    run_case(kanban_task, [FIXTURE_RUNS / GREEN_RUNS[0]], out)
    assert payload(out)["version_key"] == NEXT_KEY


def test_a_session_front_door_run_keys_apart_from_next(kanban_task, tmp_path, monkeypatch):
    """A run that deployed the default session as its front door
    (EVAL_FRONT_DOOR=session, #6539) files under next-session, so a
    front-door A/B run never moves the main nightly's bar."""
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    monkeypatch.setenv("EVAL_FRONT_DOOR", "session")
    out = tmp_path / "case.json"
    run_case(kanban_task, [FIXTURE_RUNS / GREEN_RUNS[0]], out)
    assert payload(out)["version_key"] == {**NEXT_KEY, "mode": "next-session"}


def test_no_judge_model_means_no_key(kanban_task, tmp_path):
    """`JUDGE_MODEL` unset is not a key of four components; it is no key.

    Comparing against a baseline without knowing which judge produced this
    run is the drift the key exists to catch.
    """
    out = tmp_path / "case.json"
    run_case(kanban_task, [FIXTURE_RUNS / GREEN_RUNS[0]], out)
    doc = payload(out)
    assert doc["version_key"] is None
    assert "no version key" in doc["admission_reason"]


def test_the_key_survives_a_lead_off_infra_repetition(kanban_task, tmp_path, monkeypatch):
    """All repetitions of one case run on the same software.

    Taking the key off the first READABLE record, rather than the first,
    means one dead repetition does not cost the case its baseline match.
    """
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    out = tmp_path / "case.json"
    run_case(kanban_task, [MISSING, FIXTURE_RUNS / GREEN_RUNS[0]], out)
    assert payload(out)["version_key"] == NEXT_KEY


def test_an_empty_record_does_not_supply_the_key(kanban_task, tmp_path, monkeypatch):
    """The empty-list record has a manifest but evaluated nothing.

    Its `setupId` is written before the run, so it survives a resource
    preparation failure and would key the case against a baseline for work
    that never happened. The manifest below is deliberately branded so a
    regression here is visible rather than coincidentally right.
    """
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    doc = read_fixture(GREEN_RUNS[0])
    doc["results"] = []
    doc["manifest"]["setupId"] = "died-before-the-agent-ran"
    empty = write_run(tmp_path / "empty", doc)
    out = tmp_path / "case.json"
    run_case(kanban_task, [empty, FIXTURE_RUNS / GREEN_RUNS[0]], out)
    assert payload(out)["version_key"] == NEXT_KEY


def test_bootstrap_admission_reaches_the_verdict(kanban_task, tmp_path, monkeypatch):
    """Named in the environment, the case collapses; unnamed, it does not."""
    out = tmp_path / "case.json"
    reds = [FIXTURE_RUNS / n for n in RED_RUNS]

    run_case(kanban_task, reds, out)
    assert payload(out)["blocking"] is False

    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "gpu-stress-test-diagnosis,agent-kanban-smoke")
    run_case(kanban_task, reds, out)
    doc = payload(out)
    assert doc["blocking"] is True
    assert doc["rung_name"] == "COLLAPSE"


def test_the_correctness_floor_comes_from_the_environment(kanban_task, tmp_path, monkeypatch):
    monkeypatch.setenv("DETERMINISTIC_CORRECTNESS_FLOOR", "0.5")
    out = tmp_path / "case.json"
    run_case(kanban_task, [FIXTURE_RUNS / RED_RUNS[0]], out)
    assert payload(out)["passes"] == 1


def test_the_deployer_flag_overrides_the_task_file(write_task, tmp_path, capsys):
    """The shell echoes a deployer too; a local variant run may differ."""
    task = write_task(
        "planted-pdb",
        {"id": "planted-pdb", "name": "x", "infrastructure": {"deployer": "tofu"}},
    )
    out = tmp_path / "case.json"
    main(
        ["case", "--task", str(task), "--baseline-dir", str(BASELINES),
         "--deployer", "noop", "--result", MISSING, "--json-out", str(out)]
    )
    # A noop task has no infrastructure to blame, so the same missing record
    # is now a block rather than resource preparation.
    assert payload(out)["blocking"] is True
    assert "provisions nothing" in capsys.readouterr().out


# --------------------------------------------------------------------------
# `bench-gate suite`
# --------------------------------------------------------------------------


def case_file(tmp_path: Path, name: str, **fields) -> Path:
    doc = {
        "case": name, "name": name, "domain": "obtainability",
        "rung": 7, "rung_name": "GREEN", "blocking": False, "reason": "passed",
        "admitted": True, "expected_fail": False,
        "passes": 3, "scored": 3, "pass_rate": 1.0, "reps": [],
    }
    doc.update(fields)
    path = tmp_path / f"case-{name}.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def test_a_green_suite_exits_zero(tmp_path, capsys):
    rc = main(["suite", "--case-result", str(case_file(tmp_path, "a"))])
    assert rc == 0
    assert "**GREEN**" in capsys.readouterr().out


def not_graded_case_file(tmp_path: Path, name: str, **fields) -> Path:
    """A hand-off for a case the inject lane could not grade (#2039)."""
    doc = {
        "rung": 98,
        "rung_name": "NOT_GRADED_ON_TRANSPORT",
        "reason": "not graded on this transport: every objective check (x) is not applicable on this transport",
        "passes": 0,
        "scored": 0,
        "not_applicable": 3,
        "pass_rate": None,
    }
    doc.update(fields)
    return case_file(tmp_path, name, **doc)


def test_a_not_graded_case_beside_a_green_one_is_green_and_named(tmp_path, capsys):
    md = tmp_path / "verdict.md"
    js = tmp_path / "verdict.json"
    rc = main(
        [
            "suite",
            "--case-result", str(case_file(tmp_path, "a")),
            "--case-result", str(not_graded_case_file(tmp_path, "b")),
            "--markdown-out", str(md), "--json-out", str(js),
        ]
    )
    assert rc == 0
    text = md.read_text(encoding="utf-8")
    assert "**GREEN**" in text
    assert "_1 case(s) not graded on this transport" in text
    assert "### Why" not in text, "a not-graded case is not a reason against green"
    assert "| `b` | obtainability | NOT_GRADED_ON_TRANSPORT (rung 98) | 0/0 |" in text
    doc = json.loads(js.read_text(encoding="utf-8"))
    assert doc["not_graded"] == ["b"] and doc["not_evaluated"] == []


def test_a_suite_of_only_not_graded_cases_exits_two_with_the_transport_banner(tmp_path, capsys):
    rc = main(["suite", "--case-result", str(not_graded_case_file(tmp_path, "a"))])
    assert rc == gate.SUITE_EXIT_NOT_EVALUATED
    printed = capsys.readouterr().out
    assert "**NOT EVALUATED**" in printed
    assert "nothing on this transport could be graded" in printed
    assert "rerun when the environment is healthy" not in printed


def test_a_red_suite_exits_one(tmp_path, capsys):
    path = case_file(
        tmp_path, "a", blocking=True, rung=4, rung_name="COLLAPSE", reason="failed 3/3"
    )
    assert main(["suite", "--case-result", str(path)]) == 1
    printed = capsys.readouterr().out
    assert "**RED**" in printed and "### Why it is red" in printed


def test_a_missing_case_result_reds_the_suite(tmp_path, capsys):
    """The loop died partway. Unaccounted work is louder than a blank row."""
    assert main(["suite", "--case-result", str(tmp_path / "never-written.json")]) == 1
    assert "missing case result" in capsys.readouterr().err


def test_an_unreadable_case_result_reds_the_suite(tmp_path, capsys):
    path = tmp_path / "case-a.json"
    path.write_text("{ truncated", encoding="utf-8")
    assert main(["suite", "--case-result", str(path)]) == 1
    assert "unreadable case result" in capsys.readouterr().err


def wiped_case_file(tmp_path: Path, name: str, **fields) -> Path:
    """What `case` writes for a case whose every repetition hit infrastructure."""
    return case_file(
        tmp_path, name, rung=99, rung_name="INFRA", passes=0, scored=0,
        pass_rate=None, label="RESOURCE_PREPARATION_FAILED",
        reason="all 3 repetition(s) failed on infrastructure before the case could be evaluated",
        **fields,
    )


def test_a_not_evaluated_suite_exits_two_and_says_rerun(tmp_path, capsys):
    """The contract the shell branches on: exit 2, `outcome` in the JSON, and
    a banner that tells the author what to do instead of a red to debug."""
    out = tmp_path / "verdict.json"
    rc = main([
        "suite",
        "--case-result", str(case_file(tmp_path, "a")),
        "--case-result", str(wiped_case_file(tmp_path, "b")),
        "--json-out", str(out),
    ])
    assert rc == 2
    printed = capsys.readouterr().out
    assert "**NOT EVALUATED**" in printed
    assert "**RED**" not in printed and "**GREEN**" not in printed
    assert "rerun when the environment is healthy" in printed
    assert "`b`" in printed and "do not debug the change" in printed
    assert "### Why it cannot report green" in printed
    assert "### Why it is red" not in printed
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["green"] is False
    assert doc["outcome"] == "not_evaluated"
    assert doc["not_evaluated"] == ["b"]


def test_a_wiped_unadmitted_case_leaves_the_suite_green(tmp_path, capsys):
    rc = main([
        "suite",
        "--case-result", str(case_file(tmp_path, "a")),
        "--case-result", str(wiped_case_file(tmp_path, "b", admitted=False)),
    ])
    assert rc == 0
    assert "**GREEN**" in capsys.readouterr().out


def test_a_blocking_case_beside_a_wiped_one_exits_one(tmp_path, capsys):
    """Red outranks not-evaluated: the collapse is the finding to act on."""
    rc = main([
        "suite",
        "--case-result", str(case_file(
            tmp_path, "a", blocking=True, rung=4, rung_name="COLLAPSE", reason="failed 3/3"
        )),
        "--case-result", str(wiped_case_file(tmp_path, "b")),
    ])
    assert rc == 1
    printed = capsys.readouterr().out
    assert "**RED**" in printed and "### Why it is red" in printed
    assert "NOT EVALUATED" not in printed


def test_the_markdown_escapes_a_pipe_in_a_reason(tmp_path):
    """A verifier reason can hold a kubectl selector or a phrase list.

    An unescaped pipe silently splits the table cell and shifts every column
    after it, which reads as a different case having failed.
    """
    path = case_file(tmp_path, "a", blocking=True, reason="required: a|b|c")
    md = tmp_path / "verdict.md"
    main(["suite", "--case-result", str(path), "--markdown-out", str(md)])
    row = [ln for ln in md.read_text(encoding="utf-8").splitlines() if ln.startswith("| `a`")][0]
    assert r"a\|b\|c" in row
    assert row.count("|") - row.count(r"\|") == 6


def test_the_suite_json_records_the_aggregate(tmp_path, monkeypatch):
    monkeypatch.setenv("EVAL_AGGREGATE_ARMED", "1")
    out = tmp_path / "suite.json"
    main(
        ["suite", "--case-result", str(case_file(tmp_path, "a", passes=1, scored=4)),
         "--baseline-rate", "0.9", "--min-scored", "1", "--json-out", str(out)]
    )
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["green"] is False
    assert doc["pass_rate"] == 0.25 and doc["baseline_rate"] == 0.9


GRADER_SHA = "0123456789abcdef0123456789abcdef01234567"


def test_the_verdict_names_the_grader_sha(tmp_path):
    """A pull request is graded by main's bench/ (hack/ci-eval-pr.sh, section 6),
    so the verdict says which commit that was, in both files."""
    md, out = tmp_path / "verdict.md", tmp_path / "suite.json"
    main(["suite", "--case-result", str(case_file(tmp_path, "a")),
          "--grader-sha", GRADER_SHA, "--markdown-out", str(md), "--json-out", str(out)])
    assert f"Graded by `bench/` at `{GRADER_SHA}`" in md.read_text(encoding="utf-8").splitlines()
    assert json.loads(out.read_text(encoding="utf-8"))["grader_sha"] == GRADER_SHA


def test_the_grader_sha_comes_from_the_environment(tmp_path, monkeypatch):
    """The shell exports EVAL_GRADER_SHA rather than passing the flag, so a
    grader from before the flag still runs; the flag wins over it."""
    monkeypatch.setenv("EVAL_GRADER_SHA", GRADER_SHA)
    out = tmp_path / "suite.json"
    main(["suite", "--case-result", str(case_file(tmp_path, "a")), "--json-out", str(out)])
    assert json.loads(out.read_text(encoding="utf-8"))["grader_sha"] == GRADER_SHA
    main(["suite", "--case-result", str(case_file(tmp_path, "a")), "--grader-sha", "f" * 40,
          "--json-out", str(out)])
    assert json.loads(out.read_text(encoding="utf-8"))["grader_sha"] == "f" * 40


def test_without_a_grader_sha_the_verdict_says_nothing_of_one(tmp_path):
    md, out = tmp_path / "verdict.md", tmp_path / "suite.json"
    main(["suite", "--case-result", str(case_file(tmp_path, "a")),
          "--markdown-out", str(md), "--json-out", str(out)])
    assert "Graded by" not in md.read_text(encoding="utf-8")
    assert "grader_sha" not in json.loads(out.read_text(encoding="utf-8"))


def test_the_aggregate_margin_comes_from_the_environment(tmp_path, monkeypatch):
    """0.25 against a 0.9 baseline: red at the default margin, green at 0.9."""
    monkeypatch.setenv("EVAL_AGGREGATE_ARMED", "1")
    path = case_file(tmp_path, "a", passes=1, scored=4)
    args = ["suite", "--case-result", str(path), "--baseline-rate", "0.9", "--min-scored", "1"]
    assert main(args) == 1
    monkeypatch.setenv("EVAL_AGGREGATE_MARGIN", "0.9")
    assert main(args) == 0


def test_the_aggregate_is_advisory_until_the_environment_arms_it(
    tmp_path, monkeypatch, capsys
):
    """Same input as above, nothing armed: the finding is printed, the job is green.

    The margin has never been measured against how much an unchanged pull
    request moves the aggregate on main, so the rule ships reporting rather
    than blocking. Only the documented spellings arm it; "0" does not.
    """
    path = case_file(tmp_path, "a", passes=1, scored=4)
    args = ["suite", "--case-result", str(path), "--baseline-rate", "0.9", "--min-scored", "1"]
    assert main(args) == 0
    printed = capsys.readouterr().out
    assert "**GREEN**" in printed
    assert "below main's 0.900" in printed
    assert "not armed" in printed and "EVAL_AGGREGATE_ARMED" in printed

    monkeypatch.setenv("EVAL_AGGREGATE_ARMED", "0")
    assert main(args) == 0
    for spelling in ("1", "true", "YES"):
        monkeypatch.setenv("EVAL_AGGREGATE_ARMED", spelling)
        assert main(args) == 1, spelling


def test_the_default_margin_holds_the_worst_measured_green_run(tmp_path, monkeypatch, capsys):
    """Armed, no EVAL_AGGREGATE_MARGIN in the environment: the CLI's default
    is the measured 0.10. 31 of 36 against main at 0.924 -- the worst green
    presubmit run in the 2026-09-29 sample -- stays green; 29 of 36 (the
    seventh failed repetition at that window) reds, and the verdict prints
    the margin it applied."""
    monkeypatch.delenv("EVAL_AGGREGATE_MARGIN", raising=False)
    monkeypatch.setenv("EVAL_AGGREGATE_ARMED", "1")
    worst = case_file(tmp_path, "worst", passes=31, scored=36)
    assert main(["suite", "--case-result", str(worst), "--baseline-rate", "0.924"]) == 0
    assert "Admitted-case pass rate: 86.1% (main: 92.4%, margin 10.0%)" in capsys.readouterr().out
    seven_lost = case_file(tmp_path, "seven-lost", passes=29, scored=36)
    assert main(["suite", "--case-result", str(seven_lost), "--baseline-rate", "0.924"]) == 1
    printed = capsys.readouterr().out
    assert "Admitted-case pass rate: 80.6% (main: 92.4%, margin 10.0%)" in printed
    assert "### Why it is red" in printed
    assert "below main's 0.924 by more than the 0.100 margin (over 36 scored repetitions)" in printed


def test_the_verdict_is_advisory_with_no_baseline(tmp_path, capsys):
    """The state this ships in, and it must say so rather than imply a pass."""
    assert main(["suite", "--case-result", str(case_file(tmp_path, "a", passes=0, scored=3))]) == 0
    assert "advisory" in capsys.readouterr().out


def test_case_and_suite_compose_over_the_real_fixtures(kanban_task, tmp_path, monkeypatch):
    """End to end, exactly as the shell will call it.

    Three captured red repetitions of an admitted case red the job; the two
    captured green ones do not.
    """
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "agent-kanban-smoke")
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)

    red = tmp_path / "case-red.json"
    run_case(kanban_task, [FIXTURE_RUNS / n for n in RED_RUNS], red)
    assert main(["suite", "--case-result", str(red)]) == 1

    green = tmp_path / "case-green.json"
    run_case(kanban_task, [FIXTURE_RUNS / n for n in GREEN_RUNS], green)
    assert main(["suite", "--case-result", str(green)]) == 0


# --------------------------------------------------------------------------
# `bench-gate record` -- the producer. Everything the gate compares against
# comes from lines this wrote, so without it the store is empty forever.
# --------------------------------------------------------------------------


def store_with(tmp_path: Path, *lines: dict) -> Path:
    """A baseline store directory, seeded with whole JSONL lines."""
    root = tmp_path / "baselines"
    root.mkdir(parents=True, exist_ok=True)
    (root / "VERSIONS.json").write_text(
        json.dumps({"fleet": 1, "verifiers": 1}), encoding="utf-8"
    )
    for line in lines:
        path = root / f"{line['case']}.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")
    return root


def baseline_line(case: str, *, runs: int, passes: int, judged=None, at="2026-08-01T00:00:00Z", key=None):
    doc = {"case": case, "recorded_at": at, "key": key or NEXT_KEY, "runs": runs, "passes": passes}
    if judged:
        doc["judged"] = judged
    return doc


def run_record(store: Path, *case_files: Path, extra=()) -> int:
    argv = ["record", "--baseline-dir", str(store)]
    for f in case_files:
        argv += ["--case-result", str(f)]
    return main([*argv, *extra])


def graded_case(kanban_task, runs, out: Path, store: Path, *extra) -> dict:
    """Grade a real case against a real store, the way the shell does."""
    argv = ["case", "--task", str(kanban_task), "--baseline-dir", str(store)]
    for r in runs:
        argv += ["--result", str(r)]
    assert main([*argv, "--json-out", str(out), *extra]) == 0
    return payload(out)


def test_record_appends_a_line_the_store_can_read_back(
    kanban_task, tmp_path, monkeypatch
):
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    store = store_with(tmp_path)
    out = tmp_path / "case.json"
    graded_case(kanban_task, [FIXTURE_RUNS / n for n in GREEN_RUNS], out, store)

    assert run_record(store, out) == 0
    line = json.loads((store / "agent-kanban-smoke.jsonl").read_text().strip())
    assert line["case"] == "agent-kanban-smoke"
    assert (line["runs"], line["passes"]) == (2, 2)
    assert line["key"] == NEXT_KEY
    assert line["judged"]["OutcomeValidity"] == {"mean": 1.0, "n": 2}


def test_record_writes_what_a_red_run_found(kanban_task, tmp_path, monkeypatch):
    """Unconditional on the verdict, and this is the important half.

    A red run on main is exactly the evidence that de-admits a case that has
    stopped working. A store that only ever recorded good days would drift its
    bar upward until nothing could clear it and nothing could fall below it.
    """
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    store = store_with(tmp_path)
    out = tmp_path / "case.json"
    graded_case(kanban_task, [FIXTURE_RUNS / n for n in RED_RUNS], out, store)

    assert run_record(store, out) == 0
    line = json.loads((store / "agent-kanban-smoke.jsonl").read_text().strip())
    assert (line["runs"], line["passes"]) == (3, 0)


def test_record_refuses_to_run_on_a_pull_request(tmp_path, monkeypatch, capsys):
    """The invariant, enforced where one line of shell cannot undo it: a pull
    request reads the baseline it is judged against and never moves it."""
    monkeypatch.setenv("PULL_NUMBER", "925")
    store = store_with(tmp_path)
    assert run_record(store, case_file(tmp_path, "a")) == 2
    assert "only runs on main" in capsys.readouterr().err
    assert list(store.glob("*.jsonl")) == []


def test_record_refuses_to_run_on_a_release_candidate(tmp_path, monkeypatch, capsys):
    """The other way into the same invariant. An RC eval is a periodic with no
    PULL_NUMBER, so the check above lets it through — and a record written from
    one cannot be told apart later, because VersionKey carries no field naming
    the build a sample came from."""
    monkeypatch.setenv("RC_COMMIT_SHA", "b4ee5f3eb9c2aceb7f03460d2e573278ab9483fe")
    store = store_with(tmp_path)
    assert run_record(store, case_file(tmp_path, "a")) == 2
    assert "release candidate is measured against" in capsys.readouterr().err
    assert list(store.glob("*.jsonl")) == []


def test_force_is_the_escape_hatch_for_local_screening(tmp_path, monkeypatch):
    monkeypatch.setenv("PULL_NUMBER", "925")
    store = store_with(tmp_path)
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, reps=[{"outcome": "pass"}])
    assert run_record(store, doc, extra=["--force"]) == 0
    assert (store / "a.jsonl").is_file()


def test_record_skips_a_case_with_no_version_key(tmp_path, capsys):
    """No readable record in any repetition. Filing it under a partial key
    would create a bucket no real run can ever match."""
    store = store_with(tmp_path)
    assert run_record(store, case_file(tmp_path, "a", reps=[{"outcome": "pass"}])) == 0
    assert "no version key" in capsys.readouterr().out
    assert list(store.glob("*.jsonl")) == []


def test_record_skips_a_case_that_produced_no_pass_or_fail(tmp_path, capsys):
    store = store_with(tmp_path)
    doc = case_file(
        tmp_path, "a", version_key=NEXT_KEY,
        reps=[{"outcome": "infra"}, {"outcome": "blocked"}],
    )
    assert run_record(store, doc) == 0
    assert "no repetition produced a pass or a fail" in capsys.readouterr().out
    assert list(store.glob("*.jsonl")) == []


def test_record_files_a_set_aside_check_under_the_next_key(tmp_path):
    """The set-aside check is the window's own shape: every run goes through
    the same door, so the graded repetitions are recorded, under the mode."""
    store = store_with(tmp_path)
    doc = case_file(
        tmp_path, "a", version_key=NEXT_KEY,
        reps=[{"outcome": "pass", "not_applicable_checks": ["the-kanban-card-was-actually-filed"]}] * 3,
    )
    assert run_record(store, doc) == 0
    line = json.loads((store / "a.jsonl").read_text().strip())
    assert line["key"] == NEXT_KEY and line["key"]["mode"] == "next"
    assert (line["runs"], line["passes"]) == (3, 3)


def test_record_counts_a_whole_set_aside_repetition_as_neither_at_the_next_key(tmp_path, capsys):
    """A repetition set aside whole has no pass or fail to count, whatever the
    key; with nothing else graded there is nothing to file."""
    store = store_with(tmp_path)
    doc = case_file(
        tmp_path, "a", version_key=NEXT_KEY, scored=0, passes=0,
        reps=[{"outcome": "not_applicable", "not_applicable_checks": ["card"]}] * 3,
    )
    assert run_record(store, doc) == 0
    printed = capsys.readouterr().out
    assert "no repetition produced a pass or a fail (3 not applicable on this transport)" in printed
    assert "blocked or hit infrastructure" not in printed
    assert list(store.glob("*.jsonl")) == []

    mixed = case_file(
        tmp_path, "b", version_key=NEXT_KEY,
        reps=[{"outcome": "not_applicable", "not_applicable_checks": ["card"]}, {"outcome": "fail"}, {"outcome": "pass"}],
    )
    assert run_record(store, mixed) == 0
    line = json.loads((store / "b.jsonl").read_text().strip())
    assert (line["runs"], line["passes"]) == (2, 1)


def test_record_keeps_blocked_and_infra_out_of_the_rate_but_in_the_line(tmp_path):
    """Dropping them silently would make a case that half-crashes look
    perfectly reliable in its own history."""
    store = store_with(tmp_path)
    doc = case_file(
        tmp_path, "a", version_key=NEXT_KEY,
        reps=[{"outcome": "pass"}, {"outcome": "blocked"}, {"outcome": "infra"}],
    )
    assert run_record(store, doc) == 0
    line = json.loads((store / "a.jsonl").read_text().strip())
    assert (line["runs"], line["passes"]) == (1, 1)
    assert (line["blocked"], line["infra"]) == (1, 1)


def test_record_stamps_the_commit_from_prow(tmp_path, monkeypatch):
    monkeypatch.setenv("PULL_BASE_SHA", "deadbee")
    store = store_with(tmp_path)
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, reps=[{"outcome": "pass"}])
    assert run_record(store, doc) == 0
    assert json.loads((store / "a.jsonl").read_text().strip())["commit"] == "deadbee"


def test_record_copies_its_lines_somewhere_prow_can_collect_them(tmp_path):
    """The store lives in git and the job cannot push, so the appended file
    dies with the workspace. The artefact is how the evidence survives."""
    store = store_with(tmp_path)
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, reps=[{"outcome": "pass"}])
    lines_out = tmp_path / "artifacts" / "baseline-append.jsonl"
    assert run_record(store, doc, extra=["--lines-out", str(lines_out)]) == 0
    assert json.loads(lines_out.read_text().strip())["case"] == "a"


def test_record_says_so_when_a_run_produced_nothing_worth_keeping(tmp_path, capsys):
    store = store_with(tmp_path)
    assert run_record(store) == 0
    assert "produced no evidence" in capsys.readouterr().out


# One run, several calls (module docstring of gate.py): the shell records each
# case inside its fan-out as soon as the case is graded, then once more after
# the fan-out for whatever it left. The manifest is what keeps that from
# appending a case twice; --lines-out appends so the artefact is the whole run.


def _store_lines(store: Path, case: str) -> list[dict]:
    return [json.loads(l) for l in (store / f"{case}.jsonl").read_text().splitlines() if l.strip()]


def test_a_manifest_makes_a_second_call_for_the_same_case_a_no_op(tmp_path, capsys):
    store = store_with(tmp_path)
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, reps=[{"outcome": "pass"}])
    manifest = tmp_path / "artifacts" / "baseline-recorded.jsonl"
    extra = ["--recorded-manifest", str(manifest)]
    assert run_record(store, doc, extra=extra) == 0
    assert run_record(store, doc, extra=extra) == 0
    assert len(_store_lines(store, "a")) == 1
    out = capsys.readouterr().out
    assert out.count("  recorded a: 1/1") == 1
    assert "already recorded a this run" in out
    (entry,) = [json.loads(l) for l in manifest.read_text().splitlines()]
    assert entry["case"] == "a" and entry["key"] == NEXT_KEY
    assert entry["written_to"].endswith("a.jsonl")


def test_the_manifest_is_keyed_on_the_case_and_its_version_key(tmp_path):
    """The same case measured at another key is other evidence, not a repeat."""
    store = store_with(tmp_path)
    manifest = tmp_path / "baseline-recorded.jsonl"
    extra = ["--recorded-manifest", str(manifest)]
    assert run_record(store, case_file(tmp_path, "a", version_key=NEXT_KEY, reps=[{"outcome": "pass"}]), extra=extra) == 0
    bumped = dict(KEY, scoring_version="v2")
    assert run_record(store, case_file(tmp_path, "a", version_key=bumped, reps=[{"outcome": "fail"}]), extra=extra) == 0
    assert [l["key"]["scoring_version"] for l in _store_lines(store, "a")] == ["v1", "v2"]
    assert len(manifest.read_text().splitlines()) == 2


def test_without_a_manifest_every_call_is_the_only_call(tmp_path):
    """The flag is opt-in; a caller that never passes it keeps appending."""
    store = store_with(tmp_path)
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, reps=[{"outcome": "pass"}])
    assert run_record(store, doc) == 0
    assert run_record(store, doc) == 0
    assert len(_store_lines(store, "a")) == 2


def test_a_half_written_manifest_line_costs_at_most_one_duplicate(tmp_path, capsys):
    store = store_with(tmp_path)
    manifest = tmp_path / "baseline-recorded.jsonl"
    manifest.write_text('{"case": "a", "key": ' + json.dumps(NEXT_KEY) + ', "written_to": "x"}\n{"case": "b", "ke', encoding="utf-8")
    docs = [
        case_file(tmp_path, "a", version_key=NEXT_KEY, reps=[{"outcome": "pass"}]),
        case_file(tmp_path, "b", version_key=NEXT_KEY, reps=[{"outcome": "pass"}]),
    ]
    assert run_record(store, *docs, extra=["--recorded-manifest", str(manifest)]) == 0
    out = capsys.readouterr().out
    assert "already recorded a this run -> x" in out
    assert "  recorded b: 1/1" in out
    assert not (store / "a.jsonl").exists() and len(_store_lines(store, "b")) == 1


def test_lines_out_accumulates_across_the_runs_calls(tmp_path):
    store = store_with(tmp_path)
    lines_out = tmp_path / "artifacts" / "baseline-append.jsonl"
    for name in ("a", "b"):
        doc = case_file(tmp_path, name, version_key=NEXT_KEY, reps=[{"outcome": "pass"}])
        assert run_record(store, doc, extra=["--lines-out", str(lines_out)]) == 0
    assert [json.loads(l)["case"] for l in lines_out.read_text().splitlines()] == ["a", "b"]


# --------------------------------------------------------------------------
# `bench-gate suite --partial`: the table the shell's EXIT trap writes for a
# run the deadline ended before its suite step. Not the run's verdict.
# --------------------------------------------------------------------------


def test_a_partial_suite_says_so_first_in_the_markdown_and_in_the_json(tmp_path, capsys):
    md = tmp_path / "eval-verdict.md"
    js = tmp_path / "eval-verdict.json"
    note = "this run ended before its verdict; 2 of 41 cases had every repetition graded by then"
    rc = main([
        "suite", "--case-result", str(case_file(tmp_path, "a")),
        "--partial", note, "--markdown-out", str(md), "--json-out", str(js),
    ])
    assert rc == 0, "the status of the cases it does cover; the trap warns only when no table landed"
    text = md.read_text(encoding="utf-8")
    assert text.startswith("> **PARTIAL — not this run's verdict.** " + note + ". Only the cases graded before the run ended")
    assert "this table gates nothing" in text
    assert "**GREEN**" in text
    assert "PARTIAL" in capsys.readouterr().out
    doc = json.loads(js.read_text(encoding="utf-8"))
    assert doc["partial"] is True and doc["partial_note"] == note
    assert doc["green"] is True


def test_a_suite_without_the_flag_carries_no_partial_marker(tmp_path):
    js = tmp_path / "eval-verdict.json"
    main(["suite", "--case-result", str(case_file(tmp_path, "a")), "--json-out", str(js)])
    doc = json.loads(js.read_text(encoding="utf-8"))
    assert "partial" not in doc and "partial_note" not in doc


# --------------------------------------------------------------------------
# The loop closing: collect, then compare.
# --------------------------------------------------------------------------


def test_an_empty_store_collects_and_then_admits(kanban_task, tmp_path, monkeypatch):
    """The requirement, end to end through the CLI.

    Nothing here is a deliberate screening campaign -- it is seven ordinary
    recorder runs at the default three repetitions. If pooling were removed
    this test hangs at "collecting" forever, which is the state the store
    would really have shipped in.

    Record mode: under the default roster mode the record would say the same
    at each step but decide nothing (test_admission_sources.py covers that).
    """
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    monkeypatch.setenv("EVAL_ADMISSION_MODE", "record")
    store = store_with(tmp_path)
    out = tmp_path / "case.json"
    greens = [FIXTURE_RUNS / n for n in (GREEN_RUNS + GREEN_RUNS[:1])]

    doc = graded_case(kanban_task, greens, out, store)
    assert doc["admitted"] is False
    assert "no screening evidence" in doc["admission_reason"]

    for i in range(6):
        assert run_record(store, out, extra=["--recorded-at", f"2026-08-0{i + 1}T00:00:00Z"]) == 0
        doc = graded_case(kanban_task, greens, out, store)
        assert doc["admitted"] is False, f"admitted after only {i + 1} run(s)"
        assert "collecting" in doc["admission_reason"]

    assert run_record(store, out, extra=["--recorded-at", "2026-08-07T00:00:00Z"]) == 0
    doc = graded_case(kanban_task, greens, out, store)
    assert doc["admitted"] is True
    assert "21/21" in doc["admission_reason"]


def test_the_suite_aggregate_comes_from_the_store_not_a_flag(
    kanban_task, tmp_path, monkeypatch, capsys
):
    """The rule was built and never armed: `--baseline-rate` was a flag the
    shell did not pass, so main's side of the comparison was always None.

    Record mode, so the 21/21 window admits the case with no list; the
    aggregate itself is mode-blind and pools whatever is admitted."""
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    monkeypatch.setenv("EVAL_ADMISSION_MODE", "record")
    store = store_with(
        tmp_path, *[
            baseline_line("agent-kanban-smoke", runs=3, passes=3, at=f"2026-08-0{i + 1}T00:00:00Z")
            for i in range(7)
        ]
    )
    out = tmp_path / "case.json"
    graded_case(kanban_task, [FIXTURE_RUNS / n for n in GREEN_RUNS], out, store)

    assert main([
        "suite", "--case-result", str(out), "--baseline-dir", str(store),
        "--min-scored", "1",
    ]) == 0
    printed = capsys.readouterr().out
    assert "main: 100.0%" in printed
    assert "advisory" not in printed


def test_the_baseline_leaves_out_a_case_the_lane_did_not_grade(tmp_path, capsys):
    """An admitted case the inject lane could not grade is on neither side
    of the aggregate: its `scored` is 0 on the run, and main's evidence for
    it must not be pooled
    against a run that graded nothing of it. Here `a` is 14/21 on main and
    `c` 21/21; pooled the baseline would read 83.3%, and the run's 2/3 on
    `a` alone would sit below the margin for nothing."""
    store = store_with(
        tmp_path,
        *[baseline_line("a", runs=3, passes=2, at=f"2026-08-0{i + 1}T00:00:00Z") for i in range(7)],
        *[baseline_line("c", runs=3, passes=3, at=f"2026-08-0{i + 1}T00:00:00Z") for i in range(7)],
    )
    a = case_file(tmp_path, "a", version_key=NEXT_KEY, passes=2, scored=3, pass_rate=2 / 3)
    c = not_graded_case_file(tmp_path, "c", version_key=NEXT_KEY)
    assert main([
        "suite", "--case-result", str(a), "--case-result", str(c),
        "--baseline-dir", str(store), "--min-scored", "1",
    ]) == 0
    printed = capsys.readouterr().out
    assert "main: 66.7%" in printed
    assert "BELOW the margin" not in printed


def test_the_aggregate_reds_when_the_store_says_main_did_better(tmp_path, monkeypatch):
    monkeypatch.setenv("EVAL_AGGREGATE_ARMED", "1")
    store = store_with(
        tmp_path, baseline_line("a", runs=20, passes=20)
    )
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, passes=1, scored=4)
    assert main([
        "suite", "--case-result", str(doc), "--baseline-dir", str(store),
        "--min-scored", "1",
    ]) == 1


def test_the_shipped_sample_floor_keeps_a_small_run_from_redding(tmp_path, capsys):
    """The same input as above, at the default floor: reported, not blocking.

    Four scored repetitions cannot say whether a pull request regressed a
    suite, and the previous behaviour was to red it anyway.
    """
    store = store_with(tmp_path, baseline_line("a", runs=20, passes=20))
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, passes=1, scored=4)
    assert main(["suite", "--case-result", str(doc), "--baseline-dir", str(store)]) == 0
    printed = capsys.readouterr().out
    assert "advisory only" in printed
    assert "BELOW the margin" in printed


def test_the_sample_floor_comes_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("EVAL_AGGREGATE_ARMED", "1")
    store = store_with(tmp_path, baseline_line("a", runs=20, passes=20))
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, passes=1, scored=4)
    monkeypatch.setenv("EVAL_AGGREGATE_MIN_SCORED", "2")
    assert main(["suite", "--case-result", str(doc), "--baseline-dir", str(store)]) == 1


def test_a_bootstrap_admitted_name_matching_no_graded_case_is_reported(
    tmp_path, monkeypatch, capsys
):
    """A typo there un-arms the case it was written to keep blocking.

    Nothing else would notice: the name simply never matches, admission is
    unchanged, and the run is green.
    """
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "crashloop-debug a")
    doc = case_file(tmp_path, "a", passes=4, scored=4)
    assert main(["suite", "--case-result", str(doc)]) == 0
    captured = capsys.readouterr()
    assert "crashloop-debug" in captured.out
    assert "names no graded case" in captured.out
    assert "names no graded case" in captured.err
    # The name that DID match is not reported as unknown.
    assert "`a`" not in captured.out.split("names no graded case")[1].split("\n")[0]


def test_a_fully_matching_bootstrap_admitted_says_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "a")
    doc = case_file(tmp_path, "a", passes=4, scored=4)
    assert main(["suite", "--case-result", str(doc)]) == 0
    assert "names no graded case" not in capsys.readouterr().out


def test_a_judged_metric_matching_nothing_is_reported_by_the_case_command(
    kanban_task, tmp_path, monkeypatch, capsys
):
    """The twin of the BOOTSTRAP_ADMITTED typo, and just as quiet.

    `OutcomValidity` matches no score the run emitted and nothing the baseline
    carries, so rung 6's loop skips it without a word: the judged comparison
    gates nothing while EVAL_JUDGED_METRICS reads as though it gates a metric.
    """
    monkeypatch.setenv("EVAL_JUDGED_METRICS", "OutcomValidity")
    out = tmp_path / "case.json"
    assert run_case(kanban_task, [FIXTURE_RUNS / GREEN_RUNS[0]], out) == 0
    # stderr, so it survives a reader who only greps stdout for "Result:".
    assert "OutcomValidity" in capsys.readouterr().err
    assert any("OutcomValidity" in n for n in payload(out)["notes"])


def test_a_correctly_spelled_judged_metric_says_nothing(
    kanban_task, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("EVAL_JUDGED_METRICS", "OutcomeValidity")
    assert run_case(kanban_task, [FIXTURE_RUNS / GREEN_RUNS[0]], tmp_path / "c.json") == 0
    assert "matched nothing" not in capsys.readouterr().err


def test_the_suite_banners_a_judged_metric_that_matched_nothing_once(tmp_path, capsys):
    """One configuration mistake, reported once.

    It is per-case in the ladder because that is where the evidence is, but it
    is one typo in one environment variable -- repeating it fourteen times in
    the banner is how a reader learns to skip banners.
    """
    note = (
        "judged metric(s) named in EVAL_JUDGED_METRICS matched nothing this run "
        "scored and nothing the baseline carries: OutcomValidity. Rung 6 is not "
        "gating on them."
    )
    docs = [case_file(tmp_path, n, notes=[note]) for n in ("a", "b")]
    assert main(["suite", *sum((["--case-result", str(d)] for d in docs), [])]) == 0
    captured = capsys.readouterr()
    assert captured.out.count("OutcomValidity") == 1
    assert "judged rung degraded" in captured.out
    assert captured.err.count("OutcomValidity") == 1


def test_a_suite_of_cases_without_notes_is_unchanged(tmp_path, capsys):
    """Older case files predate the field. Absent must read as empty, not
    crash the suite that consumes them."""
    doc = case_file(tmp_path, "a")
    assert "notes" not in payload(doc)
    assert main(["suite", "--case-result", str(doc)]) == 0
    assert "judged rung degraded" not in capsys.readouterr().out


def test_an_explicit_baseline_rate_still_overrides_the_store(tmp_path):
    store = store_with(tmp_path, baseline_line("a", runs=20, passes=20))
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, passes=1, scored=4)
    assert main([
        "suite", "--case-result", str(doc), "--baseline-dir", str(store),
        "--baseline-rate", "0.1",
    ]) == 0


def test_the_aggregate_reads_same_mode_history_only(tmp_path, capsys):
    """The aggregate reads the window at the run's own key, never the legacy
    today lines beside it, and names no fallback."""
    store = store_with(
        tmp_path,
        baseline_line("a", runs=20, passes=20, key=KEY),
        baseline_line("a", runs=4, passes=1, at="2026-08-02T00:00:00Z"),
    )
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, passes=3, scored=3)
    out = tmp_path / "suite.json"
    assert main([
        "suite", "--case-result", str(doc), "--baseline-dir", str(store),
        "--json-out", str(out),
    ]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["baseline_rate"] == 0.25
    assert "today-mode history" not in capsys.readouterr().out


def test_a_case_with_only_legacy_today_lines_contributes_nothing_to_mains_side(tmp_path, capsys):
    """A key with no mode is the legacy today window; a run, which grades
    next, is never compared with it, so main's side has no rate."""
    store = store_with(tmp_path, baseline_line("a", runs=20, passes=20, key=KEY))
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, passes=3, scored=3)
    out = tmp_path / "suite.json"
    assert main([
        "suite", "--case-result", str(doc), "--baseline-dir", str(store),
        "--json-out", str(out),
    ]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["baseline_rate"] is None
    assert "today-mode history" not in capsys.readouterr().out


def test_an_a2a_door_run_files_under_the_one_key(kanban_task, tmp_path, monkeypatch, make_run):
    """A card-wait stopped ask goes through the A2A door and carries no inject
    task marker; the gate keys it `next` all the same, the one key every run
    files under now that the mode is not read off the trajectory."""
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)

    def through_the_door(rec):
        rec.setdefault("trajectory", []).append({"name": "a2a_door.send", "args": {"task": "t-1"}})

    doc = graded_case(kanban_task, [make_run(mutate=through_the_door)], tmp_path / "case.json", store_with(tmp_path / "empty"))
    assert doc["version_key"] == NEXT_KEY


def test_an_unadmitted_case_contributes_nothing_to_either_side(tmp_path):
    """It failed everything and main passed everything, and the suite is still
    green: an unscreened case's rate is not yet a number worth comparing, and
    that has to hold on BOTH sides or the comparison is between two different
    populations of cases.
    """
    store = store_with(tmp_path, baseline_line("a", runs=20, passes=20))
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, admitted=False, passes=0, scored=4)
    out = tmp_path / "suite.json"
    assert main([
        "suite", "--case-result", str(doc), "--baseline-dir", str(store),
        "--json-out", str(out),
    ]) == 0
    verdict = json.loads(out.read_text(encoding="utf-8"))
    assert verdict["pass_rate"] is None and verdict["baseline_rate"] is None


def test_a_bootstrap_admitted_case_has_no_baseline_to_compare_against(
    tmp_path, capsys
):
    """Admitted by fiat, not by evidence. It arms rung 4 and contributes
    nothing to main's side of the aggregate -- the fix is to screen it."""
    store = store_with(tmp_path)
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, passes=0, scored=3)
    assert main(["suite", "--case-result", str(doc), "--baseline-dir", str(store)]) == 0
    assert "advisory" in capsys.readouterr().out


def test_rung_6_arms_itself_once_the_store_has_judged_evidence(
    kanban_task, tmp_path, monkeypatch, make_run
):
    """The comparator wires all the way through the CLI, and is quiet until
    there is something to compare against."""
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "agent-kanban-smoke")

    def sour(rec):
        rec["scores"]["OutcomeValidity"]["score"] = 0.1

    runs = [make_run(mutate=sour) for _ in range(3)]
    out = tmp_path / "case.json"

    empty = store_with(tmp_path / "empty")
    assert graded_case(kanban_task, runs, out, empty)["blocking"] is False

    seeded = store_with(
        tmp_path / "seeded",
        *[
            baseline_line(
                "agent-kanban-smoke", runs=3, passes=3,
                judged={"OutcomeValidity": {"mean": 1.0, "n": 3}},
                at=f"2026-08-0{i + 1}T00:00:00Z",
            )
            for i in range(7)
        ],
    )
    doc = graded_case(kanban_task, runs, out, seeded)
    assert doc["rung"] == 6 and doc["blocking"] is True
    assert doc["baseline_judged"]["OutcomeValidity"] == 1.0


def _sour(rec):
    rec["scores"]["OutcomeValidity"]["score"] = 0.1


def _judged_history(tmp_path, key=None, nights=7):
    """Main's record of agent-kanban-smoke judged at 1.0, at ``key``."""
    return store_with(
        tmp_path,
        *[
            baseline_line(
                "agent-kanban-smoke", runs=3, passes=3,
                judged={"OutcomeValidity": {"mean": 1.0, "n": 3}},
                at=f"2026-08-0{i + 1}T00:00:00Z", key=key,
            )
            for i in range(nights)
        ],
    )


def test_a_run_is_not_compared_with_todays_history(kanban_task, tmp_path, monkeypatch, make_run):
    """The 2026-10-17 shape: main's judged record is the legacy today window,
    and the run grades next. The run's key carries mode next, the today window
    does not match it, and the same sour runs that red on rung 6 against their
    own mode's history do not red here: an empty window is the quiet one."""
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "agent-kanban-smoke")
    runs = [make_run(mutate=_sour) for _ in range(3)]
    doc = graded_case(kanban_task, runs, tmp_path / "case.json", _judged_history(tmp_path / "today", key=KEY))
    assert doc["version_key"] == NEXT_KEY
    assert doc["rung"] != 6 and doc["blocking"] is False
    assert doc["baseline_judged"] is None and doc["baseline_runs"] == 0
    assert doc["record_verdict"] == "stale"


def test_rung_6_compares_a_run_with_next_history(kanban_task, tmp_path, monkeypatch, make_run):
    """Once a same-mode window exists the same
    sour runs red on rung 6 against main's next-mode record, and only that
    record is read (a better legacy today record beside it changes nothing)."""
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "agent-kanban-smoke")
    runs = [make_run(mutate=_sour) for _ in range(3)]
    store = _judged_history(tmp_path / "next", key=NEXT_KEY)
    with (store / "agent-kanban-smoke.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(baseline_line(
            "agent-kanban-smoke", runs=3, passes=3,
            judged={"OutcomeValidity": {"mean": 0.05, "n": 3}}, at="2026-08-09T00:00:00Z", key=KEY,
        )) + "\n")
    doc = graded_case(kanban_task, runs, tmp_path / "case.json", store)
    assert doc["rung"] == 6 and doc["blocking"] is True
    assert doc["baseline_judged"]["OutcomeValidity"] == 1.0
    assert doc["baseline_runs"] == 21


def test_rung_6_compares_a_run_with_a_thin_next_window(kanban_task, tmp_path, monkeypatch, make_run):
    """The thin-window rule: a partial
    window (one night, three runs) is measured on main and is compared."""
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "agent-kanban-smoke")
    runs = [make_run(mutate=_sour) for _ in range(3)]
    doc = graded_case(kanban_task, runs, tmp_path / "case.json", _judged_history(tmp_path / "thin", key=NEXT_KEY, nights=1))
    assert doc["record_verdict"] == "collecting"
    assert doc["rung"] == 6 and doc["baseline_runs"] == 3


def test_a_corrupt_store_is_never_read_as_an_empty_one(kanban_task, tmp_path, capsys):
    """Empty means "nothing admitted, aggregate advisory", which is a
    legitimate green. A corrupt file reaching that state would disarm the gate
    on the day somebody fat-fingers a line."""
    store = store_with(tmp_path)
    (store / "agent-kanban-smoke.jsonl").write_text("{ not json\n", encoding="utf-8")
    out = tmp_path / "case.json"
    assert run_case(kanban_task, [FIXTURE_RUNS / GREEN_RUNS[0]], out) == 0  # shipped store
    assert main([
        "case", "--task", str(kanban_task), "--baseline-dir", str(store),
        "--result", str(FIXTURE_RUNS / GREEN_RUNS[0]),
    ]) == 2
    assert main(["suite", "--case-result", str(out), "--baseline-dir", str(store)]) == 1


# --------------------------------------------------------------------------
# Where the evidence lives. The gate's logic is backend-blind by construction:
# everything below exercises the same ladder against `gs://` instead of a
# directory, and the only thing that changes is the banner when a read is
# degraded or capped.
# --------------------------------------------------------------------------


@pytest.fixture
def gcloud(monkeypatch):
    """A `gcloud storage` that talks to a dict instead of the network."""
    fake = FakeGcloud()
    monkeypatch.setattr(evidence_store.subprocess, "run", fake)
    return fake


def seed_gcs(fake: FakeGcloud, *lines: dict, prefix: str = "gs://b/evidence") -> str:
    """Seed the bucket the way `bench-gate record` would: nested under the key."""
    for i, line in enumerate(lines, start=1):
        stamp = line["recorded_at"].replace(":", "-")
        key_dir = "/".join(_key_segments(line.get("key")))
        fake.objects[f"{prefix}/{line['case']}/{key_dir}/{stamp}-{i}.jsonl"] = (
            json.dumps(line) + "\n"
        )
    return prefix


def test_the_environment_can_move_the_evidence_off_disk(
    kanban_task, tmp_path, monkeypatch, gcloud
):
    """`EVAL_BASELINE_STORE` selects the store; `--baseline-dir` keeps holding
    VERSIONS.json. That split is the point: the fleet and verifiers integers
    are reviewed configuration, not measured data."""
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "agent-kanban-smoke")
    seed_gcs(
        gcloud,
        *[
            baseline_line(
                "agent-kanban-smoke", runs=3, passes=3,
                judged={"OutcomeValidity": {"mean": 1.0, "n": 3}},
                at=f"2026-08-0{i + 1}T00:00:00Z",
            )
            for i in range(7)
        ],
    )
    monkeypatch.setenv("EVAL_BASELINE_STORE", "gs://b/evidence")

    out = tmp_path / "case.json"
    doc = graded_case(kanban_task, [FIXTURE_RUNS / n for n in RED_RUNS], out, store_with(tmp_path))
    # 21 runs of screening evidence at the current key, all passing: admitted
    # from GCS exactly as it would have been from a directory, and collapsed.
    assert doc["admitted"] is True and doc["rung"] == 4


def test_the_flag_beats_the_environment(kanban_task, tmp_path, monkeypatch, gcloud):
    monkeypatch.setenv("EVAL_BASELINE_STORE", "gs://b/wrong")
    store = store_with(tmp_path)
    out = tmp_path / "case.json"
    assert run_case(
        kanban_task, [FIXTURE_RUNS / GREEN_RUNS[0]], out,
        "--baseline-store", str(store),
    ) == 0
    assert gcloud.calls == []  # never went near GCS


def test_record_writes_an_object_the_gate_reads_back(kanban_task, tmp_path, monkeypatch, gcloud):
    """The loop closes over GCS too, which is the only reason the backend
    exists: on main the recorder has no push credential, so a checked-in
    store has no writer."""
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    monkeypatch.setenv("EVAL_BASELINE_STORE", "gs://b/evidence")
    versions = store_with(tmp_path)
    out = tmp_path / "case.json"
    graded_case(kanban_task, [FIXTURE_RUNS / n for n in GREEN_RUNS], out, versions)

    assert run_record(versions, out) == 0
    (url,) = list(gcloud.objects)
    assert url.startswith("gs://b/evidence/agent-kanban-smoke/")
    written = json.loads(gcloud.objects[url])
    assert (written["runs"], written["passes"]) == (2, 2)


def test_an_unreachable_store_degrades_rather_than_reds(
    kanban_task, tmp_path, monkeypatch, gcloud, capsys
):
    """A blip must not red every pull request in the repo. That failure mode
    is what gets a gate switched off, which costs more than the coverage the
    gate was buying."""
    gcloud.fail = "ERROR: (gcloud.storage.ls) 503 Backend Error"
    monkeypatch.setenv("EVAL_BASELINE_STORE", "gs://b/evidence")
    out = tmp_path / "case.json"
    assert run_case(kanban_task, [FIXTURE_RUNS / n for n in GREEN_RUNS], out) == 0
    err = capsys.readouterr().err
    assert "baseline store gs://b/evidence unreachable" in err
    assert "nothing can be admitted" in err
    assert payload(out)["admitted"] is False


def test_the_degraded_read_is_written_into_the_verdict_not_only_the_log(
    tmp_path, monkeypatch, gcloud
):
    """A green nobody knows was measured against nothing is the one outcome
    worse than a red."""
    gcloud.fail = "ERROR: (gcloud.storage.ls) 503 Backend Error"
    monkeypatch.setenv("EVAL_BASELINE_STORE", "gs://b/evidence")
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, passes=3, scored=3)
    md = tmp_path / "verdict.md"
    assert main(["suite", "--case-result", str(doc), "--markdown-out", str(md)]) == 0
    text = md.read_text(encoding="utf-8")
    assert "WARNING — baseline unavailable" in text
    assert "weaker than a normal one" in text


def test_a_corrupt_object_is_still_fatal(kanban_task, tmp_path, monkeypatch, gcloud):
    """Unreachable degrades; bytes that arrived and will not parse do not.
    Reading a corrupt store as an empty one silently disarms the gate."""
    gcloud.objects["gs://b/evidence/agent-kanban-smoke/2026-08-01T00-00-00Z-1.jsonl"] = (
        "{ not json\n"
    )
    monkeypatch.setenv("EVAL_BASELINE_STORE", "gs://b/evidence")
    assert main([
        "case", "--task", str(kanban_task), "--baseline-dir", str(store_with(tmp_path)),
        "--result", str(FIXTURE_RUNS / GREEN_RUNS[0]),
    ]) == 2


def test_a_capped_read_says_so_in_the_verdict(tmp_path, monkeypatch, gcloud):
    """The cap never binds at realistic history depths, but a cap that is
    silent reads as "I considered everything" when it did not."""
    monkeypatch.setenv("EVAL_BASELINE_STORE", "gs://b/evidence")
    monkeypatch.setenv("EVAL_BASELINE_MAX_OBJECTS", "2")
    seed_gcs(
        gcloud,
        *[
            baseline_line("a", runs=3, passes=3, at=f"2026-08-0{i + 1}T00:00:00Z")
            for i in range(5)
        ],
    )
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, passes=3, scored=3)
    md = tmp_path / "verdict.md"
    assert main(["suite", "--case-result", str(doc), "--markdown-out", str(md)]) == 0
    text = md.read_text(encoding="utf-8")
    assert "NOTE — truncated read" in text
    assert "`a`: the 3 oldest" in text


# --------------------------------------------------------------------------
# gcs: reading only the cases being graded
# --------------------------------------------------------------------------


def test_grading_one_case_reads_one_case(kanban_task, tmp_path, monkeypatch, gcloud):
    """The gate runs `case` once per task and each one read the whole store.

    Eighteen tasks against thirty-eight case prefixes is thirty-seven wasted
    reads per task, and the verdict never depended on one of them.
    """
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "agent-kanban-smoke")
    monkeypatch.setenv("EVAL_BASELINE_STORE", "gs://b/evidence")
    seed_gcs(
        gcloud,
        *[
            baseline_line(
                "agent-kanban-smoke", runs=3, passes=3,
                judged={"OutcomeValidity": {"mean": 1.0, "n": 3}},
                at=f"2026-08-0{i + 1}T00:00:00Z",
            )
            for i in range(7)
        ],
        *[baseline_line(f"other-{i}", runs=3, passes=3) for i in range(5)],
    )

    out = tmp_path / "case.json"
    doc = graded_case(
        kanban_task, [FIXTURE_RUNS / n for n in RED_RUNS], out, store_with(tmp_path)
    )
    # Unchanged by the narrowing: same 21/21 window, same admission, same rung.
    assert doc["admitted"] is True and doc["rung"] == 4

    (listed,) = [c for c in gcloud.calls if c[2] == "ls"]
    assert listed[3] == "gs://b/evidence/agent-kanban-smoke/**"
    read = [u for c in gcloud.calls if c[2] == "cat" for u in c[3:]]
    assert read and not [u for u in read if "/other-" in u]


def test_the_suite_reads_the_cases_it_graded_and_no_others(tmp_path, monkeypatch, gcloud):
    """`suite` pools a baseline rate over the cases in its own inputs, so a
    case absent from this run can never enter the number."""
    monkeypatch.setenv("EVAL_AGGREGATE_ARMED", "1")
    monkeypatch.setenv("EVAL_BASELINE_STORE", "gs://b/evidence")
    seed_gcs(
        gcloud,
        baseline_line("a", runs=20, passes=20),
        *[baseline_line(f"other-{i}", runs=20, passes=0) for i in range(5)],
    )
    doc = case_file(tmp_path, "a", version_key=NEXT_KEY, passes=1, scored=4)

    # Reds on main's 100% against this run's 25% -- the ungraded cases' 0/20
    # would have dragged the comparator down had they been pooled in.
    assert main([
        "suite", "--case-result", str(doc), "--baseline-dir", str(store_with(tmp_path)),
        "--min-scored", "1",
    ]) == 1
    read = [u for c in gcloud.calls if c[2] == "cat" for u in c[3:]]
    assert read and not [u for u in read if "/other-" in u]


def test_a_case_outside_the_scope_raises_instead_of_reading_as_unscreened(tmp_path):
    """The guard that makes the narrowing safe, reached through the gate.

    A scoped store asked about a case it never read would otherwise answer
    "no evidence", which de-admits a passing case and reds nothing.
    """
    store, fatal, degraded = gate._load_store(str(store_with(tmp_path)), only={"a"})
    assert (fatal, degraded) == (None, None)
    with pytest.raises(CaseOutOfScope):
        store.history_for("b")


def test_an_unreachable_store_keeps_its_scope(tmp_path, monkeypatch, gcloud):
    """The degraded path returns an empty store, and it is scoped like the
    successful one -- otherwise an outage would be the one way a caller bug
    slipped through."""
    gcloud.fail = "ERROR: (gcloud.storage.ls) 503 Backend Error"
    store, fatal, degraded = gate._load_store("gs://b/evidence", only={"a"})
    assert fatal is None and degraded is not None
    assert store.history_for("a") == []
    with pytest.raises(CaseOutOfScope):
        store.history_for("b")


def test_per_case_rate_rule_in_cli_is_advisory_until_armed(tmp_path, monkeypatch, capsys):
    path = case_file(tmp_path, "stable", passes=1, scored=3, baseline_runs=21, baseline_passes=21)
    args = ["suite", "--case-result", str(path)]

    assert main(args) == 0
    out = capsys.readouterr().out
    assert "**GREEN**" in out
    assert "per-case rate advisory" in out and "EVAL_CASE_RATE_ARMED" in out

    monkeypatch.setenv("EVAL_CASE_RATE_ARMED", "0")
    assert main(args) == 0
    for spelling in ("1", "true", "YES"):
        monkeypatch.setenv("EVAL_CASE_RATE_ARMED", spelling)
        assert main(args) == 1, spelling

    # Tightening alpha below p=0.0109 lets the same case stay green.
    monkeypatch.setenv("EVAL_CASE_RATE_ALPHA", "0.005")
    assert main(args) == 0


def test_per_case_rate_rule_composes_end_to_end_with_store(kanban_task, tmp_path, monkeypatch):
    """`bench-gate case` records baseline_runs/baseline_passes from the store,
    and `bench-gate suite` reads them for the per-case rate rule."""
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "agent-kanban-smoke")
    monkeypatch.setenv("EVAL_CASE_RATE_ARMED", "1")
    store = store_with(tmp_path, baseline_line("agent-kanban-smoke", runs=21, passes=21))
    out = tmp_path / "case.json"
    # 1 pass + 2 fails (does not collapse on rung 4, passes 1/3).
    runs = [FIXTURE_RUNS / GREEN_RUNS[0], FIXTURE_RUNS / RED_RUNS[0], FIXTURE_RUNS / RED_RUNS[1]]
    doc = graded_case(kanban_task, runs, out, store)
    assert doc["admitted"] is True
    assert doc["rung_name"] == "GREEN" and not doc["blocking"]
    assert (doc["baseline_runs"], doc["baseline_passes"]) == (21, 21)

    assert main(["suite", "--case-result", str(out), "--baseline-dir", str(store)]) == 1


@pytest.mark.parametrize(
    ("admission_min_runs", "case_rate_min_baseline", "store_lines", "expected_runs"),
    [
        # Raising case-rate floor above the admission window (20 -> 30).
        ("20", "30", 10, 30),
        # Lowering admission window below the default case-rate floor (10 < 20).
        ("10", "20", 7, 21),
    ],
)
def test_per_case_rate_rule_snapshots_wider_baseline_at_case_time_before_record(
    kanban_task,
    tmp_path,
    monkeypatch,
    admission_min_runs,
    case_rate_min_baseline,
    store_lines,
    expected_runs,
):
    """`bench-gate case` snapshots baseline_runs/baseline_passes at
    `max(EVAL_ADMISSION_MIN_RUNS, EVAL_CASE_RATE_MIN_BASELINE)` before
    `bench-gate record` appends the current run, so the CI order
    (`case` -> `record` -> `suite`) never contaminates a run's own baseline."""
    monkeypatch.delenv("PULL_NUMBER", raising=False)
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "agent-kanban-smoke")
    monkeypatch.setenv("EVAL_ADMISSION_MIN_RUNS", admission_min_runs)
    monkeypatch.setenv("EVAL_CASE_RATE_MIN_BASELINE", case_rate_min_baseline)
    monkeypatch.setenv("EVAL_CASE_RATE_ARMED", "1")
    lines = [
        baseline_line(
            "agent-kanban-smoke",
            runs=3,
            passes=3,
            at=f"2026-08-{i + 1:02d}T00:00:00Z",
        )
        for i in range(store_lines)
    ]
    store = store_with(tmp_path, *lines)
    out = tmp_path / "case.json"
    runs = [FIXTURE_RUNS / GREEN_RUNS[0], FIXTURE_RUNS / RED_RUNS[0], FIXTURE_RUNS / RED_RUNS[1]]
    doc = graded_case(kanban_task, runs, out, store)
    assert (doc["baseline_runs"], doc["baseline_passes"]) == (expected_runs, expected_runs)

    # Record the current 1/3 run before running suite (the exact main/nightly CI order).
    assert main(["record", "--case-result", str(out), "--baseline-dir", str(store)]) == 0
    recorded_lines = (store / "agent-kanban-smoke.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(recorded_lines) == store_lines + 1

    # Suite uses the pre-record snapshot (0/30 or 0/21 failures), not the post-record store (2/30 or 2/21).
    assert main(["suite", "--case-result", str(out), "--baseline-dir", str(store)]) == 1


def test_wider_case_rate_baseline_does_not_widen_rung_6_judged_window(
    kanban_task, tmp_path, monkeypatch
):
    """Raising `EVAL_CASE_RATE_MIN_BASELINE` above `EVAL_ADMISSION_MIN_RUNS`
    widens `baseline_runs`/`baseline_passes` without altering `baseline_judged`."""
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    monkeypatch.setenv("BOOTSTRAP_ADMITTED", "agent-kanban-smoke")
    monkeypatch.setenv("EVAL_ADMISSION_MIN_RUNS", "20")
    monkeypatch.setenv("EVAL_CASE_RATE_MIN_BASELINE", "30")
    older = [
        baseline_line(
            "agent-kanban-smoke",
            runs=3,
            passes=3,
            judged={"OutcomeValidity": {"mean": 0.0, "n": 3}},
            at=f"2026-08-{i + 1:02d}T00:00:00Z",
        )
        for i in range(3)
    ]
    recent = [
        baseline_line(
            "agent-kanban-smoke",
            runs=3,
            passes=3,
            judged={"OutcomeValidity": {"mean": 1.0, "n": 3}},
            at=f"2026-08-{i + 4:02d}T00:00:00Z",
        )
        for i in range(7)
    ]
    store = store_with(tmp_path, *older, *recent)
    out = tmp_path / "case.json"
    runs = [FIXTURE_RUNS / GREEN_RUNS[0], FIXTURE_RUNS / GREEN_RUNS[0], FIXTURE_RUNS / GREEN_RUNS[0]]
    doc = graded_case(kanban_task, runs, out, store)
    assert (doc["baseline_runs"], doc["baseline_passes"]) == (30, 30)
    assert doc["baseline_judged"]["OutcomeValidity"] == 1.0

