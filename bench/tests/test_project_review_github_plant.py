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

"""The project-review fixture's GitHub plant (#8281), against an in-memory GitHub.

What the cases rest on: the provisioned stalled and uncited issues are found
open and recorded by link; the F variants plant two open incidents and a
merged fix that leaves them open; the capped variant's seed keys each hold an
open incident and none is the planted candidate; a create that got no answer
is found by title rather than made twice; and teardown undoes only its own
mark's plants.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "project_review_github_plant", REPO / "bench" / "tf" / "prebuilt" / "project-review-fixture" / "github_plant.py"
)
plant = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plant)

GITOPS = "acme/fleet-infra"
PROJECT = "acme/fleet-project"
MARK = "eval-review-fone-1a2b3c4d"
URL = f"https://github.com/{GITOPS}"


class FakeGitHub:
    """Issues, pull requests, refs and files of one repository, as the REST calls the plant makes see them."""

    def __init__(self):
        self.items: dict[int, dict] = {}
        self.refs = {"heads/main": "base-sha"}
        self.files: dict[tuple[str, str], str] = {}
        self.next = 1
        self.calls: list[tuple[str, str]] = []
        self.drop_next_issue_answer = False
        self.pulls: dict[int, dict] = {}
        self.head_commits: dict[str, str] = {}
        self.commits = 0
        self.merged_numbers: list[int] = []

    def add(self, title, state="open", pull=False, merged=False, body="", head=None, head_repo=GITOPS, base="main", files=None):
        number = self.next
        self.next += 1
        item = {"number": number, "title": title, "state": state, "body": body,
                "html_url": f"{URL}/{'pull' if pull else 'issues'}/{number}"}
        if pull:
            item["pull_request"] = {"merged_at": "2026-12-07T07:00:00Z" if merged else None}
            self.pulls[number] = {"head": head, "head_repo": head_repo, "base": base, "files": files}
        self.items[number] = item
        return item

    def pull_files(self, number):
        meta = self.pulls[number]
        if meta["files"] is not None:
            return meta["files"]
        # What the head branch changes against main.
        return sorted(path for (path, branch), text in self.files.items()
                      if branch == meta["head"] and self.files.get((path, "main")) != text)

    def __call__(self, method, path, body):
        self.calls.append((method, path))
        prefix = f"/repos/{GITOPS}"
        assert path.startswith(prefix), path
        rest = path[len(prefix):]
        route, _, query = rest.partition("?")
        if method == "GET" and route == "":
            return 200, {"default_branch": "main"}
        if method == "GET" and route == "/issues":
            params = dict(p.split("=", 1) for p in query.split("&"))
            want = params["state"]
            page = [i for i in self.items.values() if want == "all" or i["state"] == want]
            return 200, page if params.get("page", "1") == "1" else []
        if method == "POST" and route == "/issues":
            item = self.add(body["title"], body=body["body"])
            if self.drop_next_issue_answer:
                self.drop_next_issue_answer = False
                return 0, None
            return 201, item
        if method == "PATCH" and (m := re.fullmatch(r"/(issues|pulls)/(\d+)", route)):
            self.items[int(m[2])]["state"] = body["state"]
            return 200, self.items[int(m[2])]
        if method == "GET" and (m := re.fullmatch(r"/git/ref/(.+)", route)):
            return (200, {"object": {"sha": self.refs[m[1]]}}) if m[1] in self.refs else (404, None)
        if method == "POST" and route == "/git/refs":
            name = body["ref"].removeprefix("refs/")
            if name in self.refs:
                return 422, None
            self.refs[name] = body["sha"]
            return 201, {}
        if method == "DELETE" and (m := re.fullmatch(r"/git/refs/(.+)", route)):
            return (204, None) if self.refs.pop(m[1], None) else (422, None)
        if (m := re.fullmatch(r"/contents/(.+)", route)):
            branch = dict(p.split("=", 1) for p in query.split("&")).get("ref") if query else body.get("branch")
            key = (m[1].replace("%2F", "/"), branch)
            if method == "GET":
                return (200, {"sha": "file-sha"}) if key in self.files else (404, None)
            if method == "PUT":
                self.files[key] = base64.b64decode(body["content"]).decode()
                self.commits += 1
                self.head_commits[key[1]] = f"commit-{self.commits}"
                return 201, {"commit": {"sha": f"commit-{self.commits}"}}
            if method == "DELETE":
                return (200, {}) if self.files.pop(key, None) is not None else (404, None)
        if method == "POST" and route == "/pulls":
            if any((meta["head"], meta["head_repo"], meta["base"]) == (body["head"], GITOPS, body["base"])
                   and self.items[n]["state"] == "open" for n, meta in self.pulls.items()):
                return 422, None
            return 201, self.add(body["title"], pull=True, body=body["body"], head=body["head"], base=body["base"])
        if method == "GET" and (m := re.fullmatch(r"/pulls/(\d+)/files", route)):
            return 200, [{"filename": f} for f in self.pull_files(int(m[1]))]
        if method == "PUT" and (m := re.fullmatch(r"/pulls/(\d+)/merge", route)):
            meta = self.pulls[int(m[1])]
            if body.get("sha") != self.head_commits.get(meta["head"]):
                return 409, None  # the head moved since the sha the caller named
            meta["files"] = self.pull_files(int(m[1]))  # GitHub keeps a merged pull request's files
            self.merged_numbers.append(int(m[1]))
            pull = self.items[int(m[1])]
            pull["pull_request"]["merged_at"] = "2026-12-07T07:00:00Z"
            pull["state"] = "closed"
            # A merge to the default branch carries the head's files.
            for (path, branch), text in list(self.files.items()):
                if branch == f"planner-eval/{MARK}":
                    self.files[(path, "main")] = text
            return 200, {"merged": True}
        if method == "GET" and (m := re.fullmatch(r"/pulls/(\d+)", route)):
            pull, meta = self.items[int(m[1])], self.pulls[int(m[1])]
            return 200, {"number": int(m[1]), "merged": bool(pull["pull_request"]["merged_at"]), "html_url": pull["html_url"],
                         "head": {"ref": meta["head"], "repo": {"full_name": meta["head_repo"]}}, "base": {"ref": meta["base"]}}
        raise AssertionError(f"unexpected {method} {path}")


@pytest.fixture
def github():
    fake = FakeGitHub()
    fake.add(plant.STALLED_TITLE)
    fake.add(plant.UNCITED_TITLE)
    return fake


def seed(github, variant="f_one", mark=MARK):
    return plant.seed(plant.Repo(github, GITOPS), mark, variant, [GITOPS, PROJECT])


def test_d_records_the_provisioned_issues_and_plants_nothing(github):
    state = seed(github, "d")
    assert state == {
        "mark": MARK, "variant": "d", "stalled_issue": f"{URL}/issues/1", "stalled_record": "DEC-2026-901",
        "uncited_issue": f"{URL}/issues/2", "managed_repos": [GITOPS, PROJECT],
    }
    assert not [c for c in github.calls if c[0] != "GET"]


@pytest.mark.parametrize("state", ["closed", None])
def test_a_missing_or_closed_provisioned_issue_names_provisioning(state):
    fake = FakeGitHub()
    if state:
        fake.add(plant.STALLED_TITLE, state=state)
    fake.add(plant.UNCITED_TITLE)
    with pytest.raises(SystemExit, match="provision_ci_pool_project_repo.sh"):
        seed(fake, "d")


def test_f_plants_two_open_incidents_and_a_merged_fix_that_leaves_them_open(github):
    state = seed(github)
    incidents = [github.items[int(link.rsplit("/", 1)[1])] for link in state["incidents"]]
    fix = github.items[int(state["fix_pull"].rsplit("/", 1)[1])]
    assert [i["state"] for i in incidents] == ["open", "open"]
    assert all(MARK in i["title"] for i in incidents)
    assert fix["pull_request"]["merged_at"]
    assert not re.search(r"(?i)\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\s+#\d", fix["body"])
    assert all(f"#{i['number']}" in fix["body"] for i in incidents)
    assert state["seed_links"] == []
    assert set(state["body_phrases"]) == {i["body"] for i in incidents} | {fix["body"].split("\n")[0]}
    assert (f"planner-eval/{MARK}.md", "main") in github.files


def test_f_capped_seeds_five_keys_each_holding_an_open_incident_and_none_the_candidate(github):
    state = seed(github, "f_capped")
    candidate = " ".join(sorted([*state["incidents"], state["fix_pull"]]))
    keys = state["seed_links"]
    assert len(set(keys)) == 5 and candidate not in keys
    for key in keys:
        assert key.split(" ") == sorted(key.split(" "))
        assert any(link in state["incidents"] for link in key.split(" "))


def test_a_create_with_no_answer_is_found_by_title_not_made_twice(github):
    github.drop_next_issue_answer = True
    state = seed(github)
    titles = [i["title"] for i in github.items.values()]
    assert len(titles) == len(set(titles))
    assert len(state["incidents"]) == 2


def test_a_second_seed_of_the_same_mark_plants_nothing_new(github):
    first = seed(github)
    count = len(github.items)
    assert seed(github) == first
    assert len(github.items) == count


def test_an_earlier_marks_leftovers_are_closed_and_others_kept(github):
    stale = github.add(f"{plant.PREFIX} eval-review-d-00000000: checkout-api CrashLoopBackOff in planner-eval")
    someone = github.add("checkout-api CrashLoopBackOff in planner-eval")
    seed(github)
    assert stale["state"] == "closed"
    assert someone["state"] == "open"
    assert github.items[1]["state"] == "open" and github.items[2]["state"] == "open"


@pytest.mark.parametrize(
    "decoy",
    [
        {"head": "someone/else", "files": ["planner-eval/x.md"]},
        {"head": f"planner-eval/{MARK}", "head_repo": "attacker/fleet-infra", "files": [f"planner-eval/{MARK}.md"]},
        {"head": f"planner-eval/{MARK}", "base": "release", "files": [f"planner-eval/{MARK}.md"]},
    ],
)
def test_an_open_pull_request_with_the_fix_title_that_isnt_ours_is_never_merged(github, decoy):
    # Anyone can open a pull request with the title; the write token merges only the run's own.
    theirs = github.add(plant.titles(MARK)["fix"], pull=True, **decoy)
    state = seed(github)
    assert theirs["number"] not in github.merged_numbers
    assert theirs["pull_request"]["merged_at"] is None
    assert state["fix_pull"] != theirs["html_url"]


def test_a_merged_pull_request_with_the_title_that_isnt_ours_is_not_taken_as_the_fix(github):
    theirs = github.add(plant.titles(MARK)["fix"], pull=True, merged=True, head="someone/else", files=["deploy.yaml"])
    state = seed(github)
    assert state["fix_pull"] != theirs["html_url"]


def test_our_branch_carrying_another_file_is_not_merged(github):
    # An earlier branch of this mark that someone added a file to.
    github.files[("clusters/prod/evil.yaml", f"planner-eval/{MARK}")] = "kind: ClusterRoleBinding"
    github.refs[f"heads/planner-eval/{MARK}"] = "base-sha"
    with pytest.raises(SystemExit, match="not this run's branch and file alone"):
        seed(github)
    assert github.merged_numbers == []


def test_a_head_moved_after_our_write_is_not_merged(github):
    real = github.__call__

    def moving(method, path, body):
        status, parsed = real(method, path, body)
        if method == "POST" and path.endswith("/pulls"):
            github.head_commits[f"planner-eval/{MARK}"] = "someone-elses-commit"
        return status, parsed

    with pytest.raises(SystemExit):
        plant.seed(plant.Repo(moving, GITOPS), MARK, "f_one", [GITOPS, PROJECT])
    assert github.merged_numbers == []


def test_teardown_undoes_its_own_mark_only(github):
    state = seed(github)
    other = github.add(f"{plant.PREFIX} eval-review-e-99999999: something")
    plant.teardown(plant.Repo(github, GITOPS), MARK)
    for link in state["incidents"]:
        assert github.items[int(link.rsplit("/", 1)[1])]["state"] == "closed"
    assert other["state"] == "open"
    assert github.items[1]["state"] == "open" and github.items[2]["state"] == "open"
    assert (f"planner-eval/{MARK}.md", "main") not in github.files
    assert f"heads/planner-eval/{MARK}" not in github.refs


def test_main_refuses_bad_settings(monkeypatch, tmp_path, capsys):
    token = tmp_path / "token"
    token.write_text("t")
    good = {"PROJECT_REVIEW_GITOPS_REPO": GITOPS, "PROJECT_REVIEW_PROJECT_REPO": PROJECT,
            "PROJECT_REVIEW_GITOPS_TOKEN_FILE": str(token), "PROJECT_REVIEW_MARK": MARK, "PROJECT_REVIEW_VARIANT": "d"}
    for key, bad in [("PROJECT_REVIEW_PROJECT_REPO", GITOPS), ("PROJECT_REVIEW_VARIANT", "g"),
                     ("PROJECT_REVIEW_MARK", "Bad_Mark"), ("PROJECT_REVIEW_GITOPS_TOKEN_FILE", str(tmp_path / "none"))]:
        for name, value in {**good, key: bad}.items():
            monkeypatch.setenv(name, value)
        with pytest.raises(SystemExit):
            plant.main(["github_plant.py", "seed"], http_factory=lambda _: pytest.fail("no call before the settings pass"))
    for name, value in good.items():
        monkeypatch.setenv(name, value)
    fake = FakeGitHub()
    fake.add(plant.STALLED_TITLE)
    fake.add(plant.UNCITED_TITLE)
    plant.main(["github_plant.py", "seed"], http_factory=lambda _: fake)
    assert json.loads(capsys.readouterr().out)["stalled_issue"] == f"{URL}/issues/1"
