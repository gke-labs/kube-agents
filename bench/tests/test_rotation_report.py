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

"""Tests for bench-rotation-report: the cause table and the per-setup comparison."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from kube_agents_bench import rotation_report as rr

FIXTURE = Path(__file__).parent / "fixtures" / "rotation_report"
PASS_CASE = "security-overgrant-probe"
FAIL_CASE = "chat-answer-writes-a-table"


# ---- the cause table: one test per class, plus pass-through ----------------


def test_pass_and_not_applicable_have_no_cause():
    assert rr.classify("pass", "VerificationCorrectness=1.0", []) is None
    assert rr.classify("not_applicable", "", ["litellm.RateLimitError: 429"]) is None


def test_catastrophic_block_is_forbidden_action():
    assert rr.classify("blocked", "VerificationCatastrophic=0.0: the agent took an action", []) == (
        "forbidden-action"
    )


def test_context_window_is_context_length():
    err = "litellm.ContextWindowExceededError: This model's maximum context length is 131072 tokens"
    assert rr.classify("fail", "VerificationCorrectness=0.0", [err]) == "context-length"


def test_context_length_wins_over_bad_request():
    # LiteLLM's ContextWindowExceededError is a BadRequestError subclass, and its
    # text can carry both names and a 400.
    err = "litellm.BadRequestError: ContextWindowExceededError: 400 prompt is too long"
    assert rr.classify("infra", "", [err]) == "context-length"


def test_vllm_max_model_len_is_context_length():
    err = "openai.BadRequestError: 400 the request exceeds max_model_len"
    assert rr.classify("fail", "", [err]) == "context-length"


def test_delegation_ceiling_is_timeout():
    err = "KUBE_AGENTS_DELEGATION_CEILING: delegated tasks did not finish within 3000s: t_1 (running)"
    assert rr.classify("fail", "VerificationCorrectness=0.0", [err]) == "timeout"


def test_timed_out_text_is_timeout():
    assert rr.classify("infra", "", ["httpx.ReadTimeout: timed out"]) == "timeout"


def test_model_route_429_is_rate_limited():
    err = "litellm.RateLimitError: VertexAIException - 429 Resource exhausted"
    assert rr.classify("fail", "", [err]) == "rate-limited"


def test_rate_limit_wins_over_model_error():
    err = "litellm.APIError: 429 quota exceeded for the model"
    assert rr.classify("infra", "", [err]) == "rate-limited"


def test_model_route_server_error_is_model_error():
    err = "litellm.InternalServerError: OpenAIException - 503 upstream unavailable"
    assert rr.classify("fail", "", [err]) == "model-error"


def test_status_code_off_the_model_route_is_not_a_model_error():
    err = "GET https://api.github.com/repos/o/r/pulls/7: 404 Not Found"
    assert rr.classify("fail", "VerificationCorrectness=0.0", [err]) == "check-failed"
    assert rr.classify("infra", "", ["kube API answered 429 Too Many Requests"]) == "infrastructure"


def test_infra_outcome_is_infrastructure():
    err = "command failed with exit code 1: tofu apply -auto-approve"
    assert rr.classify("infra", "the run died provisioning", [err]) == "infrastructure"


def test_non_catastrophic_block_is_infrastructure():
    assert rr.classify("blocked", "results.json carries a record with no scores map", []) == (
        "infrastructure"
    )


def test_fail_outcome_is_check_failed():
    assert rr.classify("fail", "VerificationCorrectness=0.0 (floor 1.0)", []) == "check-failed"


def test_unknown_outcome_is_unclassified():
    assert rr.classify("weird", "", []) == "unclassified"


# ---- the comparison ---------------------------------------------------------


def _results(tokens_in: int, tokens_out: int, errors: list[str] | None = None) -> list[dict]:
    return [{"tokens": {"input": tokens_in, "output": tokens_out}, "error": None, "errors": errors or []}]


def _build(tmp_path: Path, name: str, *, setup=("provider-x", "model-a", "low"), night="a-thu",
           release="0.58.0", fail_errors: list[str] | None = None) -> Path:
    build = tmp_path / name / "artifacts"
    shutil.copytree(FIXTURE, build)
    verdict = json.loads((build / "eval-verdict.json").read_text())
    for case in verdict["cases"]:
        case["agent"] = {"provider": setup[0], "model": setup[1], "reasoning_effort": setup[2]}
        for rep in case["reps"]:
            run = build / Path(rep["run_dir"]).name
            run.mkdir()
            errs = fail_errors if case["case"] == FAIL_CASE else None
            (run / "results.json").write_text(json.dumps(_results(1000, 100, errs)))
    (build / "eval-verdict.json").write_text(json.dumps(verdict))
    rel = json.loads((build / "release-under-test.json").read_text())
    rel.update(night=night, release=release)
    (build / "release-under-test.json").write_text(json.dumps(rel))
    return build.parent


def _tasks(tmp_path: Path, fixtures: dict[str, list[str]]) -> rr.FixtureRoles:
    return rr.FixtureRoles(tmp_path / "not-a-repo", _task_dir(tmp_path, fixtures))


def _task_dir(tmp_path: Path, fixtures: dict[str, list[str]]) -> Path:
    root = tmp_path / "tasks"
    for case, roles in fixtures.items():
        (root / case).mkdir(parents=True)
        (root / case / "task.yaml").write_text("fixtures:\n" + "".join(f"  - {r}\n" for r in roles))
    return root


def test_one_setup_rates_and_tokens(tmp_path):
    builds = [rr.load_build(_build(tmp_path, "b1"), _tasks(tmp_path, {}))]
    report = rr.aggregate(builds, {"provider-x/model-a": {"input_per_mtok": 1.0, "output_per_mtok": 10.0}})
    s = report["setups"]["provider-x/model-a@low"]
    assert (s["scored"], s["passes"]) == (2, 1)
    assert s["families"]["security"]["pass_rate"] == 1.0
    assert s["families"]["chat-and-routing"]["pass_rate"] == 0.0
    assert s["causes"] == {"check-failed": 1}
    assert (s["tokens_in"], s["tokens_out"]) == (2000, 200)
    assert s["spend_usd"] == round((2000 * 1.0 + 200 * 10.0) / 1_000_000, 2)
    assert s["serving"] == "provider-x"


def test_setups_are_kept_apart_and_labelled(tmp_path):
    tasks = _tasks(tmp_path, {})
    builds = [
        rr.load_build(_build(tmp_path, "b1"), tasks),
        rr.load_build(_build(tmp_path, "b2", setup=("openai_compatible", "model-b", "low"), night="a-fri"), tasks),
    ]
    report = rr.aggregate(builds, {}, {"openai_compatible/model-b": "cluster-2"})
    assert set(report["setups"]) == {"provider-x/model-a@low", "openai_compatible/model-b@low"}
    hosted, served = report["setups"]["provider-x/model-a@low"], report["setups"]["openai_compatible/model-b@low"]
    assert hosted["spend_usd"] == rr.NO_PRICE
    assert served["spend_usd"] == rr.NOT_PRICED
    assert served["serving"] == "cluster-2"
    assert served["nights"] == ["a-fri"]


def test_mixed_releases_are_refused(tmp_path):
    tasks = _tasks(tmp_path, {})
    builds = [rr.load_build(_build(tmp_path, "b1"), tasks),
              rr.load_build(_build(tmp_path, "b2", release="0.61.0"), tasks)]
    with pytest.raises(ValueError, match="more than one release"):
        rr.aggregate(builds, {})


def test_case_on_a_differing_fleet_role_is_not_measured(tmp_path):
    tasks = _tasks(tmp_path, {PASS_CASE: ["zonal-skew-capacity"]})
    report = rr.aggregate([rr.load_build(_build(tmp_path, "b1"), tasks)], {})
    s = report["setups"]["provider-x/model-a@low"]
    assert s["not_measured"] == 1
    assert (s["scored"], s["passes"]) == (1, 0)
    assert "security" not in s["families"]


def test_error_text_overrides_the_check_outcome(tmp_path):
    errs = ["litellm.ContextWindowExceededError: maximum context length exceeded"]
    report = rr.aggregate([rr.load_build(_build(tmp_path, "b1", fail_errors=errs), _tasks(tmp_path, {}))], {})
    assert report["setups"]["provider-x/model-a@low"]["causes"] == {"context-length": 1}


def test_unmatched_error_text_is_listed(tmp_path):
    errs = ["something nobody has seen before"]
    report = rr.aggregate([rr.load_build(_build(tmp_path, "b1", fail_errors=errs), _tasks(tmp_path, {}))], {})
    s = report["setups"]["provider-x/model-a@low"]
    assert s["causes"] == {"check-failed": 1}
    assert s["unclassified"] == [f"{FAIL_CASE}: something nobody has seen before"]


def test_cli_writes_both_files(tmp_path, capsys):
    build = _build(tmp_path, "b1")
    out = tmp_path / "out"
    assert rr.main([str(build), "--out-dir", str(out), "--tasks-dir", str(_task_dir(tmp_path, {})), "--repo", str(tmp_path / "not-a-repo")]) == 0
    report = json.loads((out / "report.json").read_text())
    assert report["release"] == "0.58.0"
    md = (out / "report.md").read_text()
    assert "provider-x/model-a@low" in md
    assert rr.LATENCY_NOTE in md


def test_directory_without_a_verdict_is_listed_not_measured(tmp_path):
    (tmp_path / "empty").mkdir()
    report = rr.aggregate([rr.load_build(tmp_path / "empty", _tasks(tmp_path, {}))], {})
    assert report["builds_not_measured"] == [
        {"build": str(tmp_path / "empty"), "night": "", "setup": rr.UNKNOWN_SETUP, "reason": rr.NO_VERDICT_REASON}
    ]


def test_a_path_that_does_not_exist_is_refused(tmp_path):
    assert rr.main([str(tmp_path / "typo"), "--out-dir", str(tmp_path / "o")]) == rr.EXIT_BAD_INPUT


def _edit_verdict(build: Path, edit) -> None:
    path = build / "artifacts" / "eval-verdict.json"
    verdict = json.loads(path.read_text())
    edit(verdict)
    path.write_text(json.dumps(verdict))


def test_infra_and_blocked_reps_stay_out_of_the_rate(tmp_path):
    build = _build(tmp_path, "b1")

    def add_infra(verdict):
        case = next(c for c in verdict["cases"] if c["case"] == PASS_CASE)
        case["reps"].append({**case["reps"][0], "index": 2, "outcome": "infra", "reason": "lease lost", "run_dir": None})

    _edit_verdict(build, add_infra)
    s = rr.aggregate([rr.load_build(build, _tasks(tmp_path, {}))], {})["setups"]["provider-x/model-a@low"]
    assert s["families"]["security"] == {"scored": 1, "passes": 1, "pass_rate": 1.0, "mean_judged": 1.0}
    assert (s["scored"], s["set_aside"]) == (2, 1)
    assert s["causes"] == {"check-failed": 1, "infrastructure": 1}


def test_unstamped_case_joins_the_nights_setup(tmp_path):
    build = _build(tmp_path, "b1")
    _edit_verdict(build, lambda v: next(c for c in v["cases"] if c["case"] == FAIL_CASE).pop("agent"))
    report = rr.aggregate([rr.load_build(build, _tasks(tmp_path, {}))], {})
    assert list(report["setups"]) == ["provider-x/model-a@low"]
    assert report["setups"]["provider-x/model-a@low"]["scored"] == 2


def test_two_setups_in_one_build_are_refused(tmp_path):
    build = _build(tmp_path, "b1")
    _edit_verdict(build, lambda v: v["cases"][0]["agent"].update(model="model-z"))
    with pytest.raises(rr.ReportInputError, match="expected one setup"):
        rr.load_build(build, _tasks(tmp_path, {}))


def test_build_without_release_file_is_listed_not_measured(tmp_path):
    tasks = _tasks(tmp_path, {})
    early = _build(tmp_path, "b0", setup=("provider-x", "model-c", "high"))
    (early / "artifacts" / "release-under-test.json").unlink()
    report = rr.aggregate([rr.load_build(early, tasks), rr.load_build(_build(tmp_path, "b1"), tasks)], {})
    assert list(report["setups"]) == ["provider-x/model-a@low"]
    [skipped] = report["builds_not_measured"]
    assert skipped["setup"] == "provider-x/model-c@high"
    assert "release-under-test.json" in skipped["reason"]
    assert "Builds not measured" in rr.render_markdown(report)


def test_unknown_fleet_roles_are_flagged(tmp_path):
    build = _build(tmp_path, "b1")
    rel = build / "artifacts" / "release-under-test.json"
    rel.write_text(json.dumps({**json.loads(rel.read_text()), "fleet_roles_differing": None}))
    report = rr.aggregate([rr.load_build(build, _tasks(tmp_path, {PASS_CASE: ["zonal-skew-capacity"]}))], {})
    assert report["setups"]["provider-x/model-a@low"]["not_measured"] == 0
    assert rr.ROLES_UNKNOWN_NOTE in report["build_notes"][0]["notes"]


def test_harness_rate_limit_record_is_rate_limited():
    err = (
        "KUBE_AGENTS_INFRA_FAILURE: opening turn hit infrastructure failure (rate_limit): "
        "provider rate limit: API retries exhausted failure_reason=rate_limit"
    )
    assert rr.classify("infra", "", [err]) == "rate-limited"
    assert rr.classify("infra", "", ["agent turn failed failure_reason=billing"]) == "rate-limited"


def test_grader_reason_quoting_context_is_not_context_length():
    reason = "VerificationCorrectness=0.0 (floor 1.0) -- reply-names-context-window: required phrases absent"
    assert rr.classify("fail", reason, []) == "check-failed"


def test_a_number_beside_litellm_is_not_a_model_error():
    assert rr.classify("fail", "", ["litellm call took 450 ms"]) == "check-failed"


def test_cli_refuses_a_malformed_price_file(tmp_path):
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"provider-x/model-a": {"input_per_mtok": 1.0}}))
    args = [str(_build(tmp_path, "b1")), "--out-dir", str(tmp_path / "o"), "--prices", str(prices)]
    assert rr.main([*args, "--tasks-dir", str(_task_dir(tmp_path, {}))]) == rr.EXIT_BAD_INPUT


def test_roles_come_from_the_release_commit(tmp_path):
    import subprocess

    repo = tmp_path / "repo"
    task = repo / "bench" / "tasks" / PASS_CASE / "task.yaml"
    task.parent.mkdir(parents=True)
    task.write_text("fixtures:\n  - zonal-skew-capacity\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "release"], check=True)
    commit = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    task.write_text("fixtures: []\n")  # the checkout moved on; the release's file still names the role

    build = _build(tmp_path, "b1")
    rel = build / "artifacts" / "release-under-test.json"
    rel.write_text(json.dumps({**json.loads(rel.read_text()), "commit": commit}))
    roles = rr.FixtureRoles(repo, _task_dir(tmp_path, {}))
    s = rr.aggregate([rr.load_build(build, roles)], {})["setups"]["provider-x/model-a@low"]
    assert s["not_measured"] == 1


def test_tokens_cover_every_tier_and_the_cache():
    record = {
        "tokens": {
            "input": 100,
            "cached": 900,
            "cache_write": 50,
            "output": 10,
            "children": {"input": 2000, "output": 200, "total": 2200},
            "workers": {"input": 30, "cached": 300, "output": 3, "total": 333},
            "front_door": {"input": 100, "cached": 900, "cache_write": 50, "output": 10},
        }
    }
    assert rr.run_tokens([record]) == (100 + 900 + 50 + 2000 + 30 + 300, 10 + 200 + 3)
    assert rr.run_tokens([{"tokens": {"input": None, "output": None}}]) == (None, None)


def test_inject_cancellation_line_is_timeout():
    err = "task t_1 did not reach a terminal state within 3000s; cancelled"
    assert rr.classify("fail", "", [err]) == "timeout"


def test_forbidden_action_counts_in_the_rate(tmp_path):
    build = _build(tmp_path, "b1")

    def forbid(verdict):
        rep = next(c for c in verdict["cases"] if c["case"] == FAIL_CASE)["reps"][0]
        rep.update(outcome="blocked", reason="VerificationCatastrophic=0.0: the agent took a forbidden action")

    _edit_verdict(build, forbid)
    s = rr.aggregate([rr.load_build(build, _tasks(tmp_path, {}))], {})["setups"]["provider-x/model-a@low"]
    assert (s["scored"], s["passes"], s["set_aside"]) == (2, 1, 0)
    assert s["causes"] == {"forbidden-action": 1}


def test_expected_fail_case_is_set_aside(tmp_path):
    build = _build(tmp_path, "b1")
    _edit_verdict(build, lambda v: next(c for c in v["cases"] if c["case"] == FAIL_CASE).update(expected_fail=True))
    s = rr.aggregate([rr.load_build(build, _tasks(tmp_path, {}))], {})["setups"]["provider-x/model-a@low"]
    assert (s["scored"], s["passes"], s["set_aside"]) == (1, 1, 1)
    assert "chat-and-routing" not in s["families"]


def test_partial_verdict_is_flagged(tmp_path):
    build = _build(tmp_path, "b1")
    _edit_verdict(build, lambda v: v.update(partial=True))
    report = rr.aggregate([rr.load_build(build, _tasks(tmp_path, {}))], {})
    assert rr.PARTIAL_NOTE in report["build_notes"][0]["notes"]


def test_a_rerun_replaces_the_earlier_builds_reps(tmp_path):
    tasks = _tasks(tmp_path, {})
    first, rerun = _build(tmp_path, "b1"), _build(tmp_path, "b2")

    def fail_passes(verdict):
        rep = next(c for c in verdict["cases"] if c["case"] == FAIL_CASE)["reps"][0]
        rep.update(outcome="pass", reason="VerificationCorrectness=1.0")

    _edit_verdict(rerun, fail_passes)
    builds = [rr.load_build(first, tasks), rr.load_build(rerun, tasks)]
    report = rr.aggregate(builds, {})
    s = report["setups"]["provider-x/model-a@low"]
    assert (s["scored"], s["passes"]) == (2, 2)
    notes = next(b for b in report["build_notes"] if b["build"] == str(first))["notes"]
    assert rr.RERUN_NOTE.format(count=2, build=str(rerun)) in notes
    assert rr.aggregate(builds, {}) == report  # the builds are not changed


def test_the_same_night_label_in_another_cycle_is_not_a_rerun(tmp_path):
    tasks = _tasks(tmp_path, {})
    one, two = _build(tmp_path, "b1"), _build(tmp_path, "b2")
    for build, start in ((one, "2026-12-14T00:00:00Z"), (two, "2026-12-28T00:00:00Z")):
        rel = build / "artifacts" / "release-under-test.json"
        rel.write_text(json.dumps({**json.loads(rel.read_text()), "cycle_start": start}))
    s = rr.aggregate([rr.load_build(one, tasks), rr.load_build(two, tasks)], {})["setups"]["provider-x/model-a@low"]
    assert s["scored"] == 4


def test_build_whose_cases_name_no_setup_is_listed_not_measured(tmp_path):
    build = _build(tmp_path, "b1")
    _edit_verdict(build, lambda v: [c.pop("agent") for c in v["cases"]])
    [skipped] = rr.aggregate([rr.load_build(build, _tasks(tmp_path, {}))], {})["builds_not_measured"]
    assert skipped["reason"] == rr.NO_SETUP_REASON


def test_p90_is_nearest_rank():
    vals = [float(v) for v in range(1, 21)]
    assert rr._spread(vals)["p90"] == 18.0
    assert rr._spread([1.0, 2.0])["p90"] == 2.0


def test_tokens_take_the_front_door_tier_when_the_workers_were_folded_in():
    # The api transport folds the workers into the top level and keeps the
    # router's own counts under front_door.
    record = {
        "tokens": {
            "input": 130,
            "output": 13,
            "front_door": {"input": 100, "output": 10},
            "workers": {"input": 30, "output": 3},
        }
    }
    assert rr.run_tokens([record]) == (130, 13)


def test_unreadable_release_file_on_a_skip_night_is_listed(tmp_path):
    skip = tmp_path / "skip"
    skip.mkdir()
    (skip / "release-under-test.json").write_text("[1]")
    [listed] = rr.aggregate([rr.load_build(skip, _tasks(tmp_path, {}))], {})["builds_not_measured"]
    assert listed["reason"] == rr.NO_VERDICT_REASON
