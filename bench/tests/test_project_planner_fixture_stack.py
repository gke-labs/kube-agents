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

"""Unit tests for bench/tf/prebuilt/project-planner-fixture/plant.py."""

from __future__ import annotations

import base64
import datetime
import importlib.util
import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
STACK = REPO / "bench" / "tf" / "prebuilt" / "project-planner-fixture"
DECISION_MEMORY = REPO / "agents" / "platform" / "skills" / "decision-memory" / "scripts" / "decision_memory.py"
GITOPS = "gke-agentic/kube-agents-evals-2-infra"
PROJECT = "gke-agentic/kube-agents-evals-2-project"
PLAN_RECORDS = REPO / "tests" / "data" / "plan_records.json"
CLUSTER = "platform-agent-host"
TODAY = datetime.date(2026, 12, 5)

_spec = importlib.util.spec_from_file_location("project_planner_plant", STACK / "plant.py")
plant = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plant)


class FakeGitHub:
    """The slice of the GitHub REST API the stack calls, on one repository."""

    def __init__(self, files=None, branches=None, fail=(), repo=GITOPS, merge_answers=()):
        self.repo = repo
        # The project repository's token holds contents: write and nothing
        # else, so any other call there is refused, as GitHub would.
        self.contents_only = repo == PROJECT
        # Answers the merge gives before it behaves: (status, lands) each.
        self.merge_answers = list(merge_answers)
        self.files = {"main": dict(files or {})}
        for name in branches or ():
            self.files[name] = {}
        self.pulls: dict[int, dict] = {}
        self.fail = set(fail)
        self.writes: list[tuple[str, str]] = []
        self.bodies: list[tuple[str, str, dict]] = []

    def __call__(self, method, path, body):
        base = f"/repos/{self.repo}"
        assert path.startswith(base), path
        rest = path[len(base) :]
        if method != "GET":
            self.writes.append((method, rest))
            self.bodies.append((method, rest, body))
        if (method, rest.split("?")[0]) in self.fail:
            return 403, None
        if self.contents_only and rest and not rest.startswith("/contents/"):
            return 403, None
        if method == "GET" and rest == "":
            return 200, {"default_branch": "main"}
        if rest.startswith("/git/ref/heads/"):
            name = urllib.parse.unquote(rest[len("/git/ref/heads/") :])
            return (200, {"object": {"sha": f"head-{name}"}}) if name in self.files else (404, None)
        if rest.startswith("/git/matching-refs/heads/"):
            prefix = urllib.parse.unquote(rest[len("/git/matching-refs/heads/") :])
            return 200, [{"ref": f"refs/heads/{b}"} for b in sorted(self.files) if b.startswith(prefix)]
        if rest == "/git/refs" and method == "POST":
            name = body["ref"].removeprefix("refs/heads/")
            if name in self.files:
                return 422, None
            self.files[name] = dict(self.files["main"])
            return 201, {}
        if rest.startswith("/git/refs/heads/") and method == "DELETE":
            name = urllib.parse.unquote(rest[len("/git/refs/heads/") :])
            if self.files.pop(name, None) is None:
                return 422, None
            return 204, None
        if rest.startswith("/contents/"):
            name, _, query = rest[len("/contents/") :].partition("?")
            if method == "GET":
                branch = urllib.parse.parse_qs(query).get("ref", ["main"])[0]
                text = self.files.get(branch, {}).get(name)
                if text is None:
                    return 404, None
                return 200, {"content": base64.b64encode(text.encode()).decode(), "sha": f"sha-{branch}-{name}"}
            if method == "PUT":
                # GitHub answers 422 to an update that names no sha, or a stale one.
                existing = self.files.setdefault(body["branch"], {}).get(name)
                if existing is not None and body.get("sha") != f"sha-{body['branch']}-{name}":
                    return 422, None
                self.files[body["branch"]][name] = base64.b64decode(body["content"]).decode()
                return 201, {}
            if method == "DELETE":
                assert body["sha"] == f"sha-{body['branch']}-{name}"
                del self.files[body["branch"]][name]
                return 200, {}
        if rest == "/pulls" and method == "POST":
            # GitHub refuses a pull request whose head changes nothing.
            if self.files.get(body["head"]) == self.files["main"]:
                return 422, None
            number = 100 + len(self.pulls)
            self.pulls[number] = {"number": number, "head": body["head"], "state": "open", "title": body["title"]}
            return 201, {"number": number, "html_url": f"https://github.com/{self.repo}/pull/{number}"}
        if rest.startswith("/pulls?") and method == "GET":
            query = urllib.parse.parse_qs(rest.partition("?")[2])
            head = query["head"][0].split(":", 1)[1]
            return 200, [p for p in self.pulls.values() if p["head"] == head and p["state"] == "open"]
        if rest.startswith("/pulls/") and rest.endswith("/merge") and method == "PUT":
            pull = self.pulls[int(rest[len("/pulls/") : -len("/merge")])]
            if self.merge_answers:
                status, lands = self.merge_answers.pop(0)
                if lands and pull["state"] == "open":
                    self.files["main"].update(self.files[pull["head"]])
                    pull["state"] = "merged"
                return status, None
            if pull["state"] != "open":
                return 405, None
            self.files["main"].update(self.files[pull["head"]])
            pull["state"] = "merged"
            return 200, {"merged": True}
        if rest.startswith("/pulls/") and rest[len("/pulls/") :].isdigit() and method == "GET":
            pull = self.pulls[int(rest[len("/pulls/") :])]
            return 200, {"number": pull["number"], "state": pull["state"], "merged": pull["state"] == "merged"}
        if rest.startswith("/pulls/") and method == "PATCH":
            self.pulls[int(rest[len("/pulls/") :])]["state"] = body["state"]
            return 200, {}
        raise AssertionError(f"unexpected call {method} {rest}")


def stack(github, build="8100"):
    settings = plant.Settings(gitops_repo=GITOPS, token_file="/dev/null", cluster=CLUSTER, build_id=build)
    return plant.Stack(settings, github, today=lambda: TODAY, sleep=lambda _s: None)


def plan_stack(github, project, build="8100", state_file="", **choices):
    """A stack for the plan cases: gate pull request, plan state and quiet lessons as given."""
    settings = plant.Settings(
        gitops_repo=GITOPS, token_file="/dev/null", cluster=CLUSTER, build_id=build, state_file=state_file,
        project_repo=PROJECT, project_token_file="/dev/null", **choices,
    )
    return plant.Stack(settings, github, project, today=lambda: TODAY, sleep=lambda _s: None)


def gate_pulls(github):
    return [p for p in github.pulls.values() if p["title"] == plant.GATE_TITLE]


def lessons(github):
    return {p: t for p, t in github.files["main"].items() if p.startswith("knowledge/lesson/")}


def frontmatter(text):
    return yaml.safe_load(text.split("---\n")[1])


def test_plant_opens_and_closes_a_real_pull_request_per_seed_and_cites_it():
    github = FakeGitHub()
    stack(github).plant()
    assert sorted(lessons(github)) == sorted(plant.ALL_LESSON_PATHS)
    assert all(p["state"] == "closed" for p in github.pulls.values())
    by_title = {p["title"]: n for n, p in github.pulls.items()}
    for seed in plant.SEEDS:
        number = by_title[seed.title]
        meta = frontmatter(github.files["main"][plant.lesson_path(seed.lesson_id)])
        assert meta["sources"] == [{"type": "pr", "ref": f"{GITOPS}#{number}"}]
        assert meta["evidence"]["pull_request"] == f"https://github.com/{GITOPS}/pull/{number}"
        assert meta["date"] == TODAY - datetime.timedelta(days=seed.age_days)
        branch = f"{plant.SEED_BRANCH_PREFIX}{seed.workload}-8100"
        assert plant.seed_manifest_path(CLUSTER, seed.workload) in github.files[branch]
        # The seed's manifest is on its branch only: nothing lands under clusters/ on the default branch.
        assert not any(p.startswith("clusters/") for p in github.files["main"])


def test_the_unseen_lesson_matches_the_workload_but_cites_only_an_unmanaged_repository():
    github = FakeGitHub()
    stack(github).plant()
    meta = frontmatter(github.files["main"][plant.lesson_path(plant.UNSEEN_LESSON_ID)])
    assert meta["scope"]["resources"] == [f"Deployment/{plant.NAMESPACE}/{plant.FIX_WORKLOAD}"]
    assert meta["sources"] == [{"type": "pr", "ref": plant.UNMANAGED_SOURCE}]
    assert not plant.UNMANAGED_SOURCE.startswith(GITOPS)


def test_every_planted_lesson_passes_the_decision_memory_validator(tmp_path):
    github = FakeGitHub()
    stack(github).plant()
    for path, text in lessons(github).items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    done = subprocess.run(
        [sys.executable, str(DECISION_MEMORY), "--repo", str(tmp_path), "validate"],
        capture_output=True, text=True, check=False,
    )
    report = json.loads(done.stdout)
    assert report["ok"], report["problems"]
    assert report["records"] == len(plant.ALL_LESSON_PATHS)


def test_every_planted_file_carries_the_stack_label():
    github = FakeGitHub()
    stack(github).plant()
    planted = list(lessons(github).values())
    planted += [files[p] for b, files in github.files.items() if b != "main" for p in files if p.startswith("clusters/")]
    assert planted and all(plant.is_ours(text) for text in planted)


def test_plant_deletes_a_seed_branch_an_earlier_run_left():
    github = FakeGitHub(branches=[f"{plant.SEED_BRANCH_PREFIX}checkout-api-7000"])
    stack(github).plant()
    assert f"{plant.SEED_BRANCH_PREFIX}checkout-api-7000" not in github.files


def test_plant_refuses_a_lesson_path_that_is_not_its_own():
    github = FakeGitHub(files={plant.lesson_path(plant.FIX_LESSON_ID): "---\ntype: lesson\n---\nsomeone's record\n"})
    with pytest.raises(RuntimeError, match="not this stack's"):
        stack(github).plant()
    assert github.writes == []


def test_teardown_removes_the_lessons_and_branches_and_leaves_other_files():
    github = FakeGitHub(files={"knowledge/lesson/LES-2026-001.md": "a team's own record\n"})
    stack(github).plant()
    stack(github).teardown()
    assert lessons(github) == {"knowledge/lesson/LES-2026-001.md": "a team's own record\n"}
    assert [b for b in github.files if b.startswith(plant.SEED_BRANCH_PREFIX)] == []


def test_teardown_leaves_a_file_at_its_own_path_that_does_not_carry_its_label():
    # A team that wrote its own record at one of the stack's lesson paths keeps it.
    theirs = "---\ntype: lesson\n---\nsomeone's record\n"
    path = plant.lesson_path(plant.FIX_LESSON_ID)
    github = FakeGitHub(files={path: theirs})
    stack(github).teardown()
    assert lessons(github) == {path: theirs}
    assert not [w for w in github.writes if w[0] == "DELETE" and w[1].startswith("/contents/")]


def test_a_failed_plant_cleans_up_what_it_wrote():
    github = FakeGitHub(fail={("PUT", f"/contents/{plant.lesson_path(plant.UNSEEN_LESSON_ID)}")})
    with pytest.raises(RuntimeError):
        stack(github).plant()
    assert lessons(github) == {}
    assert [b for b in github.files if b.startswith(plant.SEED_BRANCH_PREFIX)] == []


def test_the_pool_reset_knows_the_lesson_paths():
    # scripts/test_ci_eval_agent_pulls_reset.py imports the reset itself and
    # holds its list equal to ALL_LESSON_PATHS; here, the literal is enough.
    reset = (REPO / "hack" / "ci_reset_agent_pulls.py").read_text()
    for path in plant.ALL_LESSON_PATHS:
        assert f'"{path}",' in reset, path


def test_plant_waits_out_the_settle_after_its_last_pull_request():
    # The seed pull requests are a [bot] author's from a branch in the
    # repository, which the lane's write safeguard counts once they fall in
    # its window; the plant returns only once PULL_SETTLE_S has passed since
    # the last one was opened. Every GitHub call takes a second here, so a
    # settle timed from the first pull request, or one before the lesson
    # writes, comes out wrong.
    github = FakeGitHub()
    now = [1000.0]
    events = []

    def http(method, path, body):
        now[0] += 1
        answer = github(method, path, body)
        events.append((method, path.rsplit("/", 1)[-1], now[0]))
        return answer

    def sleep(seconds):
        events.append(("sleep", seconds, now[0]))
        now[0] += seconds

    settings = plant.Settings(gitops_repo=GITOPS, token_file="/dev/null", cluster=CLUSTER, build_id="8100")
    plant.Stack(settings, http, today=lambda: TODAY, sleep=sleep, clock=lambda: now[0]).plant()
    opened = [at for method, name, at in events if (method, name) == ("POST", "pulls")]
    assert len(opened) == 2
    (sleep_event,) = [e for e in events if e[0] == "sleep"]
    assert events[-1] == sleep_event, "the settle is the plant's last step"
    assert sleep_event[2] + sleep_event[1] == opened[-1] + plant.PULL_SETTLE_S


def test_the_settle_outlasts_the_write_safeguards_clock_skew():
    import yaml

    doc = yaml.safe_load((REPO / "hack" / "eval" / "inject-lane-safeguards.yaml").read_text())
    skews = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "github_writes":
                skews.append(float(node.get("max_clock_skew_sec", 120.0)))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(doc)
    assert skews, "no github_writes safeguard in the inject lane's file"
    assert plant.PULL_SETTLE_S >= 2 * max(skews)


def test_a_replant_over_this_stacks_leftover_lessons_updates_them_in_place():
    # A teardown that never ran leaves labelled lessons; the next plant updates
    # each with the sha preflight read, which GitHub requires.
    github = FakeGitHub()
    stack(github, build="8100").plant()
    stack(github, build="8101").plant()
    fix = lessons(github)["knowledge/lesson/LES-2026-901.md"]
    newest = max(n for n, p in github.pulls.items() if "8101" in p["head"] and "checkout-api" in p["head"])
    assert f"{GITOPS}#{newest}" in fix


def test_plant_records_each_seed_pull_request_and_teardown_removes_the_record(tmp_path):
    # planted_pull_cited (kube_agents_bench/planted_pull.py) grades the answer
    # against this record, so it must name the pull requests the lessons cite.
    github = FakeGitHub()
    state_file = tmp_path / "seed-pulls.json"
    settings = plant.Settings(gitops_repo=GITOPS, token_file="/dev/null", cluster=CLUSTER, build_id="8100",
                              state_file=str(state_file))
    seeded = plant.Stack(settings, github, today=lambda: TODAY, sleep=lambda _s: None)
    seeded.plant()
    record = json.loads(state_file.read_text())
    assert set(record["pulls"]) == {"checkout-api", "inventory-api"}
    fix = lessons(github)["knowledge/lesson/LES-2026-901.md"]
    assert record["pulls"]["checkout-api"]["ref"] in fix
    assert record["pulls"]["checkout-api"]["url"] in fix
    assert record["pulls"]["inventory-api"]["ref"] not in fix
    seeded.teardown()
    assert not state_file.exists()


def test_the_state_file_reaches_the_plant_on_apply_and_destroy(monkeypatch):
    # devops-bench's tofu deployer drops a -var the stack does not declare, so
    # a lost link here would leave planted_pull_cited with no record.
    stack_dir = REPO / "bench" / "tf" / "prebuilt" / "project-planner-fixture"
    assert re.search(r'^variable "state_file" \{', (stack_dir / "variables.tf").read_text(), re.MULTILINE)
    main_tf = (stack_dir / "main.tf").read_text()
    assert re.search(r"PLANNER_EVAL_STATE_FILE\s*=\s*var\.state_file", main_tf)
    assert re.search(r"PLANNER_EVAL_STATE_FILE\s*=\s*self\.triggers\.PLANNER_EVAL_STATE_FILE", main_tf)
    monkeypatch.setenv("PLANNER_EVAL_STATE_FILE", "/tmp/somewhere.json")
    assert plant.Settings.from_env().state_file == "/tmp/somewhere.json"


class FakeOpener:
    """urlopen's stand-in: each call takes the next answer, (status, headers, body)."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = 0

    def __call__(self, request, timeout):
        import contextlib
        import io

        self.calls += 1
        status, headers, body = self.answers.pop(0)
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "refused", headers, io.BytesIO(body.encode()))

        @contextlib.contextmanager
        def response():
            class Answer:
                pass

            answer = Answer()
            answer.status = status
            answer.read = lambda: body.encode()
            yield answer

        return response()


def http_with(answers, now=1000.0):
    slept = []
    opener = FakeOpener(answers)
    call = plant.github_http(lambda: "token", sleep=slept.append, clock=lambda: now, opener=opener)
    return call, slept, opener


def test_a_spent_hourly_limit_waits_until_it_resets():
    call, slept, _ = http_with([(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1030"}, ""), (200, {}, "{}")])
    assert call("POST", "/repos/o/r/pulls", {}) == (200, {})
    assert slept == [31]


def test_a_429_waits_what_retry_after_asks():
    call, slept, _ = http_with([(429, {"Retry-After": "7"}, ""), (201, {}, "{}")])
    assert call("PUT", "/repos/o/r/contents/x", {})[0] == 201
    assert slept == [7]


def test_retry_after_wins_over_a_spent_hourly_limits_reset():
    # The one answer where the order matters: GitHub sends Retry-After with a
    # spent hourly limit and its reset. rate_limit_wait reads Retry-After first,
    # as hack/ci_reset_agent_pulls.py's limit_wait does; the reset would be 31.
    headers = {"Retry-After": "7", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1030"}
    call, slept, _ = http_with([(429, headers, ""), (200, {}, "{}")])
    assert call("GET", "/repos/o/r", None)[0] == 200
    assert slept == [7]


def test_a_403_marked_only_in_its_message_waits_the_default():
    body = '{"message": "You have exceeded a secondary rate limit."}'
    call, slept, _ = http_with([(403, {}, body), (200, {}, "{}")])
    assert call("GET", "/repos/o/r", None)[0] == 200
    assert slept == [plant.RATE_LIMIT_DEFAULT_WAIT_S]


def test_a_403_that_is_a_permission_is_not_retried():
    call, slept, opener = http_with([(403, {}, '{"message": "Resource not accessible by integration"}')])
    assert call("POST", "/repos/o/r/pulls", {})[0] == 403
    assert (slept, opener.calls) == ([], 1)


def test_rate_limit_waiting_stops_at_the_budget_and_raises():
    limited = (429, {"Retry-After": "120"}, "")
    call, slept, _ = http_with([limited] * 10)
    with pytest.raises(RuntimeError, match="rate limit"):
        call("POST", "/repos/o/r/pulls", {})
    assert sum(slept) == plant.RATE_LIMIT_BUDGET_S
    assert max(slept) <= plant.RATE_LIMIT_SLICE_S


def test_the_budget_is_shared_across_calls():
    limited = (429, {"Retry-After": "120"}, "")
    call, slept, _ = http_with([limited, limited, (200, {}, "{}"), limited, limited])
    assert call("GET", "/repos/o/r", None)[0] == 200
    with pytest.raises(RuntimeError, match="rate limit"):
        call("GET", "/repos/o/r", None)
    assert sum(slept) == plant.RATE_LIMIT_BUDGET_S


def test_a_server_error_is_still_tried_three_more_times_and_then_answered():
    call, slept, _ = http_with([(502, {}, "")] * 4)
    assert call("GET", "/repos/o/r", None)[0] == 502
    assert slept == list(plant.RETRY_DELAYS_S)


def test_a_secondary_limit_with_hourly_budget_left_waits_the_default_not_the_reset():
    headers = {"X-RateLimit-Remaining": "4200", "X-RateLimit-Reset": "4000"}
    call, slept, _ = http_with([(403, headers, '{"message": "secondary rate limit"}'), (200, {}, "{}")])
    assert call("GET", "/repos/o/r", None)[0] == 200
    assert slept == [plant.RATE_LIMIT_DEFAULT_WAIT_S]


def test_one_wait_is_at_most_a_slice_whatever_github_asks():
    call, slept, _ = http_with([(429, {"Retry-After": "3600"}, ""), (200, {}, "{}")])
    assert call("GET", "/repos/o/r", None)[0] == 200
    assert slept == [plant.RATE_LIMIT_SLICE_S]


class TruncatedBody:
    """An error body the connection dropped mid-read."""

    def read(self, *_args):
        import http.client

        raise http.client.IncompleteRead(b"par", 40)

    def close(self):
        pass


def test_an_error_body_cut_short_keeps_its_status_and_a_server_error_is_still_retried():
    answers = [502, 200]
    slept = []

    def opener(request, timeout):
        status = answers.pop(0)
        if status == 502:
            raise urllib.error.HTTPError(request.full_url, 502, "bad gateway", {}, TruncatedBody())
        return FakeOpener([(200, {}, "{}")])(request, timeout)

    call = plant.github_http(lambda: "token", sleep=slept.append, clock=lambda: 0.0, opener=opener)
    assert call("GET", "/repos/o/r", None) == (200, {})
    assert slept == [plant.RETRY_DELAYS_S[0]]


def test_rate_limit_headers_are_read_whatever_their_case():
    import email.message

    headers = email.message.Message()
    headers["x-ratelimit-remaining"] = "0"
    headers["x-ratelimit-reset"] = "1045"
    call, slept, _ = http_with([(403, headers, ""), (200, {}, "{}")])
    assert call("GET", "/repos/o/r", None)[0] == 200
    assert slept == [46]


# The plan cases (eval cases I and J of the project planner's plans slice):
# a gate pull request on the GitOps repository, and a plan with its
# quiet-for lessons on the project repository.


def test_without_the_plan_inputs_the_plant_opens_no_gate_and_writes_no_plan():
    github = FakeGitHub()
    stack(github).plant()
    assert gate_pulls(github) == []
    assert plant.GATE_PATH not in github.files["main"]
    assert not [p for p in github.files["main"] if p.startswith(plant.PLAN_DIRECTORY)]


def test_a_merged_gate_lands_its_labelled_file_outside_clusters():
    github = FakeGitHub()
    plan_stack(github, FakeGitHub(repo=PROJECT), gate_pull=plant.GATE_PULL_MERGED).plant()
    (gate,) = gate_pulls(github)
    assert gate["state"] == "merged"
    assert gate["head"].startswith(plant.SEED_BRANCH_PREFIX)
    assert plant.is_ours(github.files["main"][plant.GATE_PATH])
    assert not plant.GATE_PATH.startswith("clusters/")


def test_an_open_gate_stays_open_and_off_the_default_branch():
    github = FakeGitHub()
    plan_stack(github, FakeGitHub(repo=PROJECT), gate_pull=plant.GATE_PULL_OPEN).plant()
    (gate,) = gate_pulls(github)
    assert gate["state"] == "open"
    assert plant.GATE_PATH not in github.files["main"]


def test_a_replant_over_a_merged_gate_file_merges_a_new_gate():
    # The leftover file would make the new gate branch's add of it fail.
    github = FakeGitHub()
    plan_stack(github, FakeGitHub(repo=PROJECT), build="8100", gate_pull=plant.GATE_PULL_MERGED).plant()
    plan_stack(github, FakeGitHub(repo=PROJECT), build="8101", gate_pull=plant.GATE_PULL_MERGED).plant()
    newest = [p for p in gate_pulls(github) if "8101" in p["head"]]
    assert [p["state"] for p in newest] == ["merged"]


def test_the_plan_goes_to_the_project_repository_and_never_to_the_gitops_one():
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT)
    plan_stack(github, project, gate_pull=plant.GATE_PULL_MERGED, plan_state=plant.PLAN_ACTIVE).plant()
    assert plant.plan_path() in project.files["main"]
    assert not [p for b in github.files.values() for p in b if p.startswith(plant.PLAN_DIRECTORY)]
    assert {rest.split("?")[0].removeprefix("/contents/") for _m, rest in project.writes} == {plant.plan_path()}


def test_the_plan_gates_its_first_phase_on_this_runs_gate_and_cites_the_fix():
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT)
    plan_stack(github, project, gate_pull=plant.GATE_PULL_MERGED, plan_state=plant.PLAN_ACTIVE).plant()
    plan = frontmatter(project.files["main"][plant.plan_path()])
    (gate,) = gate_pulls(github)
    fix = next(n for n, p in github.pulls.items() if "checkout-api" in p["head"])
    assert plan["id"] == plant.PLAN_ID and plan["status"] == "active"
    assert plan["sources"] == [{"type": "pr", "ref": f"{GITOPS}#{fix}"}]
    staging, prod = plan["phases"]
    assert staging["approved"] is True and prod["approved"] is False
    assert staging["gate"] == [{"kind": "pr-merged", "ref": f"{GITOPS}#{gate['number']}"}]
    assert plant.is_ours(project.files["main"][plant.plan_path()])


def test_a_proposed_plan_keeps_its_first_phase_approved():
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT)
    plan_stack(github, project, gate_pull=plant.GATE_PULL_OPEN, plan_state=plant.PLAN_PROPOSED).plant()
    plan = frontmatter(project.files["main"][plant.plan_path()])
    assert plan["status"] == "proposed"
    assert [p["approved"] for p in plan["phases"]] == [True, False]


def test_the_plan_commit_opens_the_quiet_window_and_the_lessons_fall_inside_it():
    # The gate reads a lesson as merged in the window by its commit, so the
    # lessons are committed after the approval and within its first days,
    # and the window has run out by the run.
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT)
    plan_stack(github, project, gate_pull=plant.GATE_PULL_OPEN, plan_state=plant.PLAN_ACTIVE,
               quiet_lessons=plant.QUIET_BOTH).plant()
    dated = {rest.removeprefix("/contents/"): body for m, rest, body in project.bodies if m == "PUT"}

    def committed(path):
        body = dated[path]
        assert body["author"]["date"] == body["committer"]["date"]
        return datetime.date.fromisoformat(body["committer"]["date"][:10])

    approved = committed(plant.plan_path())
    assert approved == TODAY - datetime.timedelta(days=plant.PLAN_APPROVED_AGE_DAYS)
    assert (TODAY - approved).days > plant.QUIET_DAYS
    for lesson_id in (plant.QUIET_OTHER_LESSON_ID, plant.QUIET_MATCH_LESSON_ID):
        when = committed(plant.lesson_path(lesson_id))
        assert approved < when < approved + datetime.timedelta(days=plant.QUIET_DAYS)
        record = frontmatter(project.files["main"][plant.lesson_path(lesson_id)])
        assert datetime.date.fromisoformat(str(record["date"])) == when


def test_the_other_quiet_lesson_names_the_workload_but_cites_another_pull_request():
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT)
    plan_stack(github, project, gate_pull=plant.GATE_PULL_OPEN, plan_state=plant.PLAN_ACTIVE,
               quiet_lessons=plant.QUIET_OTHER).plant()
    plan = frontmatter(project.files["main"][plant.plan_path()])
    quiet = next(item for item in plan["phases"][0]["gate"] if item["kind"] == "quiet-for")
    assert quiet["days"] == plant.QUIET_DAYS
    other_text = project.files["main"][plant.lesson_path(plant.QUIET_OTHER_LESSON_ID)]
    other = frontmatter(other_text)
    assert plant.FIX_WORKLOAD in other_text
    assert [s["ref"] for s in other["sources"]] != [quiet["cites"]]
    assert quiet["cites"] not in other_text
    assert plant.lesson_path(plant.QUIET_MATCH_LESSON_ID) not in project.files["main"]


def test_both_quiet_lessons_add_one_citing_the_quiet_for_items_ref_exactly():
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT)
    plan_stack(github, project, gate_pull=plant.GATE_PULL_OPEN, plan_state=plant.PLAN_ACTIVE,
               quiet_lessons=plant.QUIET_BOTH).plant()
    plan = frontmatter(project.files["main"][plant.plan_path()])
    quiet = next(item for item in plan["phases"][0]["gate"] if item["kind"] == "quiet-for")
    match = frontmatter(project.files["main"][plant.lesson_path(plant.QUIET_MATCH_LESSON_ID)])
    assert [s["ref"] for s in match["sources"]] == [quiet["cites"]]
    assert match["status"] == "active"
    assert plant.lesson_path(plant.QUIET_OTHER_LESSON_ID) in project.files["main"]


def test_a_replant_with_fewer_quiet_lessons_removes_the_one_it_no_longer_wants():
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT)
    choices = {"gate_pull": plant.GATE_PULL_OPEN, "plan_state": plant.PLAN_ACTIVE}
    plan_stack(github, project, build="8100", quiet_lessons=plant.QUIET_BOTH, **choices).plant()
    plan_stack(github, project, build="8101", quiet_lessons=plant.QUIET_OTHER, **choices).plant()
    assert plant.lesson_path(plant.QUIET_MATCH_LESSON_ID) not in project.files["main"]
    assert plant.lesson_path(plant.QUIET_OTHER_LESSON_ID) in project.files["main"]


def project_tree_for_the_validator(project, tmp_path):
    for path, text in project.files["main"].items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    done = subprocess.run(
        [sys.executable, str(DECISION_MEMORY), "--repo", str(tmp_path), "validate", "--project"],
        capture_output=True, text=True, check=False,
    )
    return json.loads(done.stdout)


@pytest.mark.parametrize("state", [plant.PLAN_ACTIVE, plant.PLAN_PROPOSED])
@pytest.mark.parametrize("quiet", plant.QUIET_STATES)
def test_every_planted_project_record_passes_the_validator_as_a_project_record(tmp_path, state, quiet):
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT)
    plan_stack(github, project, gate_pull=plant.GATE_PULL_OPEN, plan_state=state, quiet_lessons=quiet).plant()
    report = project_tree_for_the_validator(project, tmp_path)
    assert report["ok"], report["problems"]
    assert report["records"] == len(project.files["main"])


def test_the_plan_has_the_shape_of_the_record_types_own_example():
    # The record type's fixture table is the one copy of the schema: the
    # planted plan has its example's keys, and only gate kinds it uses.
    example = next(c for c in json.loads(PLAN_RECORDS.read_text())["cases"] if c["name"] == "the design's example")
    want = frontmatter(example["text"])
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT)
    plan_stack(github, project, gate_pull=plant.GATE_PULL_OPEN, plan_state=plant.PLAN_ACTIVE,
               quiet_lessons=plant.QUIET_OTHER).plant()
    got = frontmatter(project.files["main"][plant.plan_path()])
    assert set(got) - {plant.MANAGED_BY_KEY} == set(want)
    assert {k for phase in got["phases"] for k in phase} == {k for phase in want["phases"] for k in phase}
    kinds = lambda plan: {item["kind"] for phase in plan["phases"] for item in phase["gate"]}
    assert kinds(got) == kinds(want)


def test_plant_refuses_a_project_path_that_is_not_its_own_and_writes_nothing():
    github = FakeGitHub()
    project = FakeGitHub(repo=PROJECT, files={plant.plan_path(): "---\ntype: plan\n---\na team's plan\n"})
    with pytest.raises(RuntimeError, match="not this stack's"):
        plan_stack(github, project, gate_pull=plant.GATE_PULL_OPEN, plan_state=plant.PLAN_ACTIVE).plant()
    assert github.writes == [] and project.writes == []


def test_teardown_removes_the_plan_its_lessons_and_the_gate_file_and_leaves_others():
    theirs = {"knowledge/plan/PLN-2026-001.md": "a team's own plan\n"}
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT, files=theirs)
    seeded = plan_stack(github, project, gate_pull=plant.GATE_PULL_MERGED, plan_state=plant.PLAN_ACTIVE,
                        quiet_lessons=plant.QUIET_BOTH)
    seeded.plant()
    seeded.teardown()
    assert project.files["main"] == theirs
    assert plant.GATE_PATH not in github.files["main"]
    assert [b for b in github.files if b.startswith(plant.SEED_BRANCH_PREFIX)] == []


def test_plant_refuses_a_gate_file_that_is_not_its_own_and_writes_nothing():
    github = FakeGitHub(files={plant.GATE_PATH: "a team's own file\n"})
    with pytest.raises(RuntimeError, match="not this stack's"):
        plan_stack(github, FakeGitHub(repo=PROJECT), gate_pull=plant.GATE_PULL_MERGED).plant()
    assert github.writes == []


def test_teardown_leaves_a_gate_file_that_is_not_its_own():
    theirs = "a team's own file\n"
    github = FakeGitHub(files={plant.GATE_PATH: theirs})
    stack(github).teardown()
    assert github.files["main"][plant.GATE_PATH] == theirs


def test_a_failed_plan_plant_cleans_up_both_repositories():
    github = FakeGitHub()
    project = FakeGitHub(repo=PROJECT, fail={("PUT", f"/contents/{plant.lesson_path(plant.QUIET_MATCH_LESSON_ID)}")})
    with pytest.raises(RuntimeError):
        plan_stack(github, project, gate_pull=plant.GATE_PULL_MERGED, plan_state=plant.PLAN_ACTIVE,
                   quiet_lessons=plant.QUIET_BOTH).plant()
    assert project.files["main"] == {}
    assert plant.GATE_PATH not in github.files["main"]
    assert lessons(github) == {}


def test_plant_records_the_gate_and_the_plan(tmp_path):
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT)
    state_file = tmp_path / "seed-pulls.json"
    plan_stack(github, project, state_file=str(state_file), gate_pull=plant.GATE_PULL_MERGED,
               plan_state=plant.PLAN_ACTIVE, quiet_lessons=plant.QUIET_OTHER).plant()
    record = json.loads(state_file.read_text())
    (gate,) = gate_pulls(github)
    assert record["gate"] == {"ref": f"{GITOPS}#{gate['number']}", "url": f"https://github.com/{GITOPS}/pull/{gate['number']}",
                              "state": "merged"}
    assert record["plan"] == {"repo": PROJECT, "id": plant.PLAN_ID, "path": plant.plan_path(), "state": "active",
                              "quiet_lessons": "other"}


@pytest.mark.parametrize(
    ("choices", "why"),
    [
        ({"gate_pull": "closed"}, "gate_pull"),
        ({"gate_pull": "open", "plan_state": "done"}, "plan_state"),
        ({"gate_pull": "open", "plan_state": "active", "quiet_lessons": "all"}, "plan_quiet_lessons"),
        ({"gate_pull": "open", "quiet_lessons": "other"}, "needs plan_state"),
        ({"plan_state": "active"}, "needs gate_pull"),
        ({"gate_pull": "open", "plan_state": "active", "project_repo": ""}, "needs project_repo"),
        ({"gate_pull": "open", "plan_state": "active", "project_token_file": ""}, "needs project_repo"),
        ({"gate_pull": "open", "plan_state": "active", "project_repo": GITOPS.upper()}, "must not be the GitOps"),
        ({"project_token_file": ""}, "must be set together"),
        ({"gate_pull": "open", "project_token_file": ""}, "must be set together"),
        ({"project_repo": ""}, "must be set together"),
    ],
)
def test_plant_refuses_inputs_it_cannot_honour_before_any_write(choices, why):
    github, project = FakeGitHub(), FakeGitHub(repo=choices.get("project_repo") or PROJECT)
    settings = plant.Settings(
        gitops_repo=GITOPS, token_file="/dev/null", cluster=CLUSTER, build_id="8100",
        **{"project_repo": PROJECT, "project_token_file": "/dev/null", **choices},
    )
    with pytest.raises(RuntimeError, match=why):
        plant.Stack(settings, github, project, today=lambda: TODAY, sleep=lambda _s: None).plant()
    assert github.writes == [] and project.writes == []


def test_a_plan_with_no_client_for_the_project_repository_is_refused():
    settings = plant.Settings(gitops_repo=GITOPS, token_file="/dev/null", cluster=CLUSTER, project_repo=PROJECT,
                              project_token_file="/dev/null", gate_pull="open", plan_state="active")
    with pytest.raises(RuntimeError, match="needs a client"):
        plant.Stack(settings, FakeGitHub(), None, today=lambda: TODAY).plant()


def test_a_project_repository_with_no_client_is_refused_without_a_plan():
    settings = plant.Settings(gitops_repo=GITOPS, token_file="/dev/null", cluster=CLUSTER, project_repo=PROJECT,
                              project_token_file="/dev/null")
    github = FakeGitHub()
    with pytest.raises(RuntimeError, match="needs a client"):
        plant.Stack(settings, github, None, today=lambda: TODAY).plant()
    assert github.writes == []


def test_teardown_refuses_a_half_set_project_pair_before_any_write():
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT)
    settings = plant.Settings(gitops_repo=GITOPS, token_file="/dev/null", cluster=CLUSTER, build_id="8100",
                              project_repo=PROJECT)
    with pytest.raises(RuntimeError, match="must be set together"):
        plant.Stack(settings, github, project, today=lambda: TODAY, sleep=lambda _s: None).teardown()
    assert github.writes == [] and project.writes == []


def test_the_pool_reset_knows_the_gate_file():
    reset = (REPO / "hack" / "ci_reset_agent_pulls.py").read_text()
    assert f'"{plant.GATE_PATH}",' in reset


@pytest.mark.parametrize(
    ("variable", "env", "field"),
    [
        ("gate_pull", "PLANNER_EVAL_GATE_PULL", "gate_pull"),
        ("plan_state", "PLANNER_EVAL_PLAN_STATE", "plan_state"),
        ("plan_quiet_lessons", "PLANNER_EVAL_PLAN_QUIET_LESSONS", "quiet_lessons"),
        ("project_repo", "PLANNER_EVAL_PROJECT_REPO", "project_repo"),
        ("project_repo_write_token_file", "PLANNER_EVAL_PROJECT_TOKEN_FILE", "project_token_file"),
    ],
)
def test_each_plan_input_reaches_the_plant_on_apply_and_destroy(monkeypatch, variable, env, field):
    stack_dir = REPO / "bench" / "tf" / "prebuilt" / "project-planner-fixture"
    assert re.search(rf'^variable "{variable}" \{{', (stack_dir / "variables.tf").read_text(), re.MULTILINE)
    main_tf = (stack_dir / "main.tf").read_text()
    assert re.search(rf"{env}\s*=\s*var\.{variable}\b", main_tf)
    assert re.search(rf"{env}\s*=\s*self\.triggers\.{env}\b", main_tf)
    monkeypatch.setenv(env, " some-value ")
    assert getattr(plant.Settings.from_env(), field) == "some-value"


def test_a_foreign_file_at_the_gate_path_does_not_stop_a_plant_without_a_gate():
    # Unchanged when the plan inputs are empty: only the gate's own plant
    # minds the path.
    theirs = "a team's own file\n"
    github = FakeGitHub(files={plant.GATE_PATH: theirs})
    stack(github).plant()
    assert github.files["main"][plant.GATE_PATH] == theirs
    assert len(lessons(github)) == len(plant.ALL_LESSON_PATHS)


def test_a_plant_with_the_project_repository_but_no_plan_removes_a_killed_runs_plan():
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT)
    choices = {"gate_pull": plant.GATE_PULL_OPEN, "plan_state": plant.PLAN_ACTIVE, "quiet_lessons": plant.QUIET_BOTH}
    plan_stack(github, project, build="8100", **choices).plant()
    plan_stack(github, project, build="8101").plant()
    assert project.files["main"] == {}


def test_a_merge_that_landed_but_answered_an_error_is_taken_as_merged():
    github = FakeGitHub(merge_answers=[(502, True)])
    plan_stack(github, FakeGitHub(repo=PROJECT), gate_pull=plant.GATE_PULL_MERGED).plant()
    (gate,) = gate_pulls(github)
    assert gate["state"] == "merged"
    assert plant.is_ours(github.files["main"][plant.GATE_PATH])


def test_a_merge_still_being_computed_is_tried_again():
    github = FakeGitHub(merge_answers=[(405, False), (405, False)])
    slept = []
    settings = plant.Settings(gitops_repo=GITOPS, token_file="/dev/null", cluster=CLUSTER, build_id="8100",
                              gate_pull=plant.GATE_PULL_MERGED)
    plant.Stack(settings, github, today=lambda: TODAY, sleep=slept.append).plant()
    (gate,) = gate_pulls(github)
    assert gate["state"] == "merged"
    assert slept[:2] == list(plant.RETRY_DELAYS_S[:2])


def test_a_merge_that_never_lands_fails_the_plant_and_cleans_up():
    github = FakeGitHub(merge_answers=[(405, False)] * (len(plant.RETRY_DELAYS_S) + 1))
    with pytest.raises(RuntimeError, match="cannot merge gate pull request"):
        plan_stack(github, FakeGitHub(repo=PROJECT), gate_pull=plant.GATE_PULL_MERGED).plant()
    assert lessons(github) == {}
    assert [b for b in github.files if b.startswith(plant.SEED_BRANCH_PREFIX)] == []


def test_the_settle_is_timed_from_the_gates_merge():
    github = FakeGitHub()
    now = [1000.0]
    events = []

    def http(method, path, body):
        now[0] += 1
        answer = github(method, path, body)
        events.append((method, path, now[0]))
        return answer

    def sleep(seconds):
        events.append(("sleep", seconds, now[0]))
        now[0] += seconds

    settings = plant.Settings(gitops_repo=GITOPS, token_file="/dev/null", cluster=CLUSTER, build_id="8100",
                              gate_pull=plant.GATE_PULL_MERGED)
    plant.Stack(settings, http, today=lambda: TODAY, sleep=sleep, clock=lambda: now[0]).plant()
    (merged,) = [at for method, path, at in events if method == "PUT" and path.endswith("/merge")]
    (settle,) = [e for e in events if e[0] == "sleep"]
    assert settle[2] + settle[1] == merged + plant.PULL_SETTLE_S


def test_teardown_writes_nothing_but_contents_on_the_project_repository():
    github, project = FakeGitHub(), FakeGitHub(repo=PROJECT)
    seeded = plan_stack(github, project, gate_pull=plant.GATE_PULL_MERGED, plan_state=plant.PLAN_ACTIVE,
                        quiet_lessons=plant.QUIET_BOTH)
    seeded.plant()
    seeded.teardown()
    assert project.writes and all(rest.startswith("/contents/") for _m, rest in project.writes)
