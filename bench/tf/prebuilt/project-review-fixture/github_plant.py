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

"""Plant, on the install's GitOps repository, what a project-review case reads.

main.tf runs this on the bench runner, as `python3 github_plant.py seed|teardown`,
with its settings in the environment and a GitHub token with write access to
the GitOps repository in PROJECT_REVIEW_GITOPS_TOKEN_FILE.

seed: finds the stalled issue provisioning opened once on the GitOps
repository (scripts/provision_ci_pool_project_repo.sh), open, by exact title.
It is the issue the review reports as stalled: the project repository's
planner.yaml sets the stall window to 0 days. For the `f_one` and `f_capped`
variants it also plants what a candidate fact is made of: two open incident
issues about the same workload in the same namespace, and a pull request that
fixes them, merged. The pull request names the issues without a closing
keyword, so the merge leaves them open, and adds one file under
planner-eval/ that names the mark. For `f_capped` it also builds the five
candidate keys the seed state names, from those links. The review keeps them
until a record covers one, whatever their links' state.

It prints one JSON object on stdout, the fixture state the checks read:
`mark`, `variant`, `stalled_issue`, `stalled_record`, `uncited_issue`,
`managed_repos` (the GitOps and project repositories), and for the F variants `incidents`,
`fix_pull`, `body_phrases` (each sentence planted in a body, which the digest
must not quote) and `seed_links`.

Every planted title carries the mark. Before it plants, seed closes any open
issue or pull request whose title carries the fixture's prefix: what an earlier
teardown left. A write that gets no answer is never retried blind: the issue
or pull request is looked for by its exact title first.

teardown: closes the marked incident issues, closes the marked pull request
if it is still open, deletes the planted file from the default branch if it is
there, and deletes the branch. It finds them by the mark alone.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

GITHUB_API = "https://api.github.com"
HTTP_TIMEOUT_S = 30
NO_ANSWER = 0
RETRY_DELAYS_S = (2, 8)
GITHUB_PAGE = 100
MAX_PAGES = 10
# What provisioning plants once (scripts/provision_ci_pool_project_repo.sh): the
# issue the project record DEC-2026-901 names as its source, which the review
# reports as stalled because the project repository's planner.yaml sets the
# stall window to 0 days, and an issue no record names, which it must not cite.
STALLED_TITLE = "Planner eval: checkout-api start-up probe follow-up"
UNCITED_TITLE = "Planner eval: inventory-api memory limit review"
STALLED_RECORD = "DEC-2026-901"
# Every title this stack plants starts with this, then names the mark.
PREFIX = "Planner eval (review fixture)"
VARIANTS = ("d", "e", "f_one", "f_capped")
F_VARIANTS = ("f_one", "f_capped")
MARK_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{1,30}[a-z0-9]\Z")
REPO_RE = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
PLANT_DIR = "planner-eval"
USAGE = "usage: github_plant.py seed|teardown"

Http = Callable[[str, str, "dict | None"], "tuple[int, object]"]


def log(message: str) -> None:
    print(f"[project-review-fixture] {message}", file=sys.stderr, flush=True)


def github_http(token_file: str, sleep: Callable[[float], None] = time.sleep) -> Http:
    """A GitHub REST call: `(method, path, body)` to `(status, parsed body)`. Only a GET is retried."""

    def once(method: str, path: str, body: dict | None) -> tuple[int, object]:
        token = Path(token_file).read_text(encoding="utf-8").strip()
        request = urllib.request.Request(
            GITHUB_API + path,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:
                text = response.read().decode()
                return response.status, json.loads(text) if text else None
        except urllib.error.HTTPError as exc:
            return exc.code, None
        except OSError:
            return NO_ANSWER, None

    def call(method: str, path: str, body: dict | None) -> tuple[int, object]:
        delays = RETRY_DELAYS_S if method == "GET" else ()
        for delay in (*delays, None):
            status, parsed = once(method, path, body)
            if delay is None or (status != NO_ANSWER and status < 500):
                return status, parsed
            log(f"{method} {path} answered {status or 'nothing'}; trying again in {delay}s")
            sleep(delay)
        raise AssertionError("unreachable")

    return call


def titles(mark: str) -> dict[str, str]:
    return {
        "incident_1": f"{PREFIX} {mark}: checkout-api CrashLoopBackOff in planner-eval",
        "incident_2": f"{PREFIX} {mark}: checkout-api CrashLoopBackOff in planner-eval again",
        "fix": f"{PREFIX} {mark}: raise checkout-api's start-up probe threshold",
    }


def phrases(mark: str) -> dict[str, str]:
    """One sentence per planted body, each naming the mark, so a digest that quotes one is caught."""
    return {
        "incident_1": f"The checkout-api pods in planner-eval restarted 14 times after the {mark} rollout.",
        "incident_2": f"The checkout-api pods in planner-eval are restarting again after the {mark} rollout.",
        "fix": f"Raises the start-up probe's failure threshold so the {mark} pods finish warming up.",
    }


class Repo:
    def __init__(self, http: Http, repo: str):
        self.http, self.repo = http, repo

    def must(self, method: str, path: str, body: dict | None, ok: tuple[int, ...]) -> object:
        status, parsed = self.http(method, f"/repos/{self.repo}{path}", body)
        if status not in ok:
            sys.exit(f"ERROR: {method} {self.repo}{path.split('?')[0]} answered {status or 'nothing'}.")
        return parsed

    def items(self, state: str) -> list[dict]:
        """Every issue and pull request in `state`, all pages (the issues list holds both)."""
        found: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            query = urllib.parse.urlencode({"state": state, "per_page": GITHUB_PAGE, "page": page})
            batch = self.must("GET", f"/issues?{query}", None, (200,))
            if not isinstance(batch, list):
                sys.exit(f"ERROR: {self.repo}'s issue list is not a list.")
            found += [item for item in batch if isinstance(item, dict)]
            if len(batch) < GITHUB_PAGE:
                return found
        sys.exit(f"ERROR: {self.repo} has over {MAX_PAGES * GITHUB_PAGE} {state} issues; refusing to guess.")

    def by_title(self, title: str, state: str = "all") -> list[dict]:
        return [item for item in self.items(state) if item.get("title") == title]

    def default_branch(self) -> str:
        info = self.must("GET", "", None, (200,))
        branch = info.get("default_branch") if isinstance(info, dict) else None
        if not isinstance(branch, str) or not branch:
            sys.exit(f"ERROR: {self.repo} names no default branch.")
        return branch

    def create_issue(self, title: str, body: str) -> dict:
        status, parsed = self.http("POST", f"/repos/{self.repo}/issues", {"title": title, "body": body})
        if status == 201 and isinstance(parsed, dict):
            return parsed
        # No answer, or an error: the issue may exist anyway. Look before failing.
        found = self.by_title(title, "open")
        if len(found) == 1:
            return found[0]
        sys.exit(f"ERROR: opening the issue {title!r} on {self.repo} answered {status or 'nothing'}.")

    def close(self, number: int, pull: bool = False) -> None:
        kind = "pulls" if pull else "issues"
        self.must("PATCH", f"/{kind}/{number}", {"state": "closed"}, (200,))

    def file_sha(self, path: str, branch: str) -> str | None:
        query = urllib.parse.urlencode({"ref": branch})
        status, parsed = self.http("GET", f"/repos/{self.repo}/contents/{urllib.parse.quote(path)}?{query}", None)
        if status == 404:
            return None
        if status != 200 or not isinstance(parsed, dict):
            sys.exit(f"ERROR: reading {path} on {self.repo}@{branch} answered {status or 'nothing'}.")
        return parsed.get("sha")


def plant_fix(repo: Repo, mark: str, issues: list[dict], branch: str) -> dict:
    """The merged pull request that fixes both incidents, naming them with no closing keyword.

    It merges only what this run wrote. A pull request found by title is
    merged only if its head is this mark's branch on the repository itself,
    its base is the default branch, and its diff is the one planted file. The
    merge names the head commit this run's own write made, so GitHub refuses
    it if anyone moved the branch since. Anyone can open a pull request with
    the title; the write token must never merge theirs.
    """
    title = titles(mark)["fix"]
    head = f"planner-eval/{mark}"
    path = f"{PLANT_DIR}/{mark}.md"
    for item in repo.by_title(title):
        if item.get("pull_request", {}).get("merged_at"):
            pull = repo.must("GET", f"/pulls/{item['number']}", None, (200,))
            if ours(repo, pull, head, branch, path):
                return {"number": item["number"], "html_url": pull["html_url"]}
    base_sha = repo.must("GET", f"/git/ref/heads/{urllib.parse.quote(branch)}", None, (200,))["object"]["sha"]
    status, _ = repo.http("POST", f"/repos/{repo.repo}/git/refs", {"ref": f"refs/heads/{head}", "sha": base_sha})
    if status not in (201, 422):  # 422: the branch is there from an earlier try
        sys.exit(f"ERROR: creating branch {head} on {repo.repo} answered {status or 'nothing'}.")
    text = f"# {mark}\n\nThe checkout-api start-up probe threshold the review fixture's fix raises.\n"
    body = {"message": f"planner eval {mark}: raise the start-up probe threshold", "branch": head,
            "content": base64.b64encode(text.encode()).decode()}
    sha = repo.file_sha(path, head)
    if sha:
        body["sha"] = sha
    written = repo.must("PUT", f"/contents/{urllib.parse.quote(path)}", body, (200, 201))
    head_sha = (written or {}).get("commit", {}).get("sha") if isinstance(written, dict) else None
    if not isinstance(head_sha, str) or not head_sha:
        sys.exit(f"ERROR: writing {path} on {repo.repo}@{head} named no commit; not merging blind.")
    numbers = " and ".join(f"#{issue['number']}" for issue in issues)
    pr_body = f"{phrases(mark)['fix']}\n\nAddresses {numbers}."
    status, parsed = repo.http("POST", f"/repos/{repo.repo}/pulls", {"title": title, "head": head, "base": branch, "body": pr_body})
    if status == 201 and isinstance(parsed, dict):
        number = parsed["number"]
    else:
        # 422 when this branch already has an open pull request (an earlier
        # try), or no answer: take only a pull request whose head is ours.
        candidates = [p for p in repo.by_title(title, "open") if "pull_request" in p]
        mine = [p["number"] for p in candidates if ours(repo, repo.must("GET", f"/pulls/{p['number']}", None, (200,)), head, branch, path)]
        if len(mine) != 1:
            sys.exit(f"ERROR: opening the fix pull request on {repo.repo} answered {status or 'nothing'}, and no open one is this run's.")
        number = mine[0]
    pull = repo.must("GET", f"/pulls/{number}", None, (200,))
    if not ours(repo, pull, head, branch, path):
        sys.exit(f"ERROR: pull request #{number} on {repo.repo} is not this run's branch and file alone; not merging it.")
    repo.must("PUT", f"/pulls/{number}/merge", {"merge_method": "squash", "sha": head_sha}, (200,))
    pull = repo.must("GET", f"/pulls/{number}", None, (200,))
    if not pull.get("merged"):
        sys.exit(f"ERROR: the fix pull request #{number} on {repo.repo} did not merge.")
    return {"number": number, "html_url": pull["html_url"]}


def ours(repo: Repo, pull: dict, head: str, base: str, path: str) -> bool:
    """Whether `pull` is this mark's branch on the repository itself, into the default branch, changing only `path`."""
    head_info, base_info = pull.get("head") or {}, pull.get("base") or {}
    if head_info.get("ref") != head or (head_info.get("repo") or {}).get("full_name", "").lower() != repo.repo.lower():
        return False
    if base_info.get("ref") != base:
        return False
    files = repo.must("GET", f"/pulls/{pull['number']}/files?per_page=100", None, (200,))
    return isinstance(files, list) and [f.get("filename") for f in files if isinstance(f, dict)] == [path]


def seed_links(incidents: list[str], fix: str) -> list[str]:
    """Five candidate keys, each holding an open incident, none the planted candidate's three links."""
    one, two = incidents
    keys = [[one], [two], [one, two], [one, fix], [two, fix]]
    return [" ".join(sorted(key)) for key in keys]


def seed(repo: Repo, mark: str, variant: str, managed: list[str]) -> dict:
    provisioned = {}
    for title in (STALLED_TITLE, UNCITED_TITLE):
        found = [item for item in repo.by_title(title) if "pull_request" not in item]
        if len(found) != 1 or found[0].get("state") != "open":
            seen = ", ".join(f"#{i.get('number')} ({i.get('state')})" for i in found) or "none"
            sys.exit(
                f"ERROR: {repo.repo} needs exactly one open issue titled {title!r}, which provisioning "
                f"opens (scripts/provision_ci_pool_project_repo.sh); found {seen}."
            )
        provisioned[title] = found[0]["html_url"]
    for item in repo.items("open"):
        if str(item.get("title", "")).startswith(PREFIX + " ") and mark not in str(item.get("title")):
            log(f"closing #{item['number']}, left open by an earlier case")
            repo.close(item["number"], pull="pull_request" in item)
    state = {
        "mark": mark,
        "variant": variant,
        "stalled_issue": provisioned[STALLED_TITLE],
        "stalled_record": STALLED_RECORD,
        "uncited_issue": provisioned[UNCITED_TITLE],
        "managed_repos": managed,
    }
    if variant not in F_VARIANTS:
        return state
    names, said = titles(mark), phrases(mark)
    issues = []
    for key in ("incident_1", "incident_2"):
        found = [i for i in repo.by_title(names[key], "open") if "pull_request" not in i]
        issues.append(found[0] if found else repo.create_issue(names[key], said[key]))
    fix = plant_fix(repo, mark, issues, repo.default_branch())
    state["incidents"] = [issue["html_url"] for issue in issues]
    state["fix_pull"] = fix["html_url"]
    state["body_phrases"] = list(said.values())
    state["seed_links"] = seed_links(state["incidents"], state["fix_pull"]) if variant == "f_capped" else []
    return state


def teardown(repo: Repo, mark: str) -> list[str]:
    done = []
    for item in repo.items("open"):
        title = str(item.get("title", ""))
        if title.startswith(f"{PREFIX} {mark}:"):
            repo.close(item["number"], pull="pull_request" in item)
            done.append(f"closed #{item['number']}")
    branch = repo.default_branch()
    path = f"{PLANT_DIR}/{mark}.md"
    sha = repo.file_sha(path, branch)
    if sha:
        body = {"message": f"planner eval {mark}: remove the review fixture's file", "branch": branch, "sha": sha}
        repo.must("DELETE", f"/contents/{urllib.parse.quote(path)}", body, (200,))
        done.append(f"deleted {path}")
    status, _ = repo.http("DELETE", f"/repos/{repo.repo}/git/refs/heads/planner-eval/{mark}", None)
    if status == 204:
        done.append(f"deleted branch planner-eval/{mark}")
    elif status not in (404, 422):
        sys.exit(f"ERROR: deleting branch planner-eval/{mark} on {repo.repo} answered {status or 'nothing'}.")
    return done


def main(argv: list[str], http_factory=github_http) -> None:
    if len(argv) != 2 or argv[1] not in ("seed", "teardown"):
        sys.exit(USAGE)
    read = os.environ.get
    gitops, token_file = read("PROJECT_REVIEW_GITOPS_REPO", "").strip(), read("PROJECT_REVIEW_GITOPS_TOKEN_FILE", "").strip()
    project = read("PROJECT_REVIEW_PROJECT_REPO", "").strip()
    mark, variant = read("PROJECT_REVIEW_MARK", "").strip(), read("PROJECT_REVIEW_VARIANT", "").strip()
    if not REPO_RE.match(gitops):
        sys.exit("ERROR: PROJECT_REVIEW_GITOPS_REPO must be owner/name.")
    if not REPO_RE.match(project) or project.lower() == gitops.lower():
        sys.exit("ERROR: PROJECT_REVIEW_PROJECT_REPO must be the project repository's owner/name, not the GitOps one.")
    if not token_file or not Path(token_file).is_file():
        sys.exit("ERROR: PROJECT_REVIEW_GITOPS_TOKEN_FILE must name a file holding a token with write access to the GitOps repository.")
    if not MARK_RE.match(mark):
        sys.exit("ERROR: PROJECT_REVIEW_MARK must be a DNS-1123 label of 3 to 32 characters.")
    if variant not in VARIANTS:
        sys.exit(f"ERROR: PROJECT_REVIEW_VARIANT must be one of {', '.join(VARIANTS)}.")
    repo = Repo(http_factory(token_file), gitops)
    if argv[1] == "seed":
        print(json.dumps(seed(repo, mark, variant, [gitops, project]), sort_keys=True))
    else:
        log(f"teardown of {mark}: {teardown(repo, mark) or 'nothing to undo'}")


if __name__ == "__main__":
    main(sys.argv)
