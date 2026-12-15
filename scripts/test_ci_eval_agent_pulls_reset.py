"""The in-job repository reset (#2260): hack/ci_reset_agent_pulls.py and the
step in hack/ci-eval-pr.sh that runs it.

What has to hold, against the code that ships (the helper imported, the shell
lifted out of the script):

* ownership is the author and the head repository, never the branch name: a
  bot's pull request on `fix-payments-api-oom` goes, a human's on
  `platform-agent/anything` stays, and so does its branch;
* an audit pull request is labelled `audit:stale-closed` before its close, and
  a label that will not stick leaves it open rather than closed unlabelled;
* every branch but the default goes, unless an open pull request that stays
  has it as head;
* the read-back is the verdict: a repository that still lists an agent pull
  request or a branch afterwards exits non-zero, and the shell step then
  returns 1 so the unit does not run;
* the mint is narrowed to the one repository and the three writes, the token
  rides in the environment, and the record lands beside the artifacts.
"""

from __future__ import annotations

import base64
import http.client
import importlib.util
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "hack" / "ci-eval-pr.sh"
HELPER = REPO_ROOT / "hack" / "ci_reset_agent_pulls.py"
SWEEP = REPO_ROOT / "hack" / "ci_sweep_agent_pulls.py"
AUDIT_REPORT = REPO_ROOT / "agents" / "platform" / "skills" / "fleet-audit" / "scripts" / "audit_report.py"

# The helper imports its sibling by bare name, as the script's own invocation
# (`python3 hack/ci_reset_agent_pulls.py`) resolves it.
sys.path.insert(0, str(REPO_ROOT / "hack"))
_spec = importlib.util.spec_from_file_location("ci_reset_agent_pulls", HELPER)
helper = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(helper)

REPO = "gke-agentic/kube-agents-evals-2-infra"
PROJECT = "kube-agents-evals-2"
BOT = "kube-agents-evals-token-minter[bot]"
BUILD = "2102186223282950144"


def pull(number, branch="fix-payments-api-oom", author=BOT, head_repo=REPO, labels=()):
    return {
        "number": number,
        "user": {"login": author},
        "head": {"ref": branch, "repo": {"full_name": head_repo} if head_repo else None},
        "labels": [{"name": name} for name in labels],
    }


def _http_error(code):
    return urllib.error.HTTPError("https://api.github.com/x", code, "reason", {}, io.BytesIO(b""))


class FakeGitHub:
    """A repository that changes as it is written to, so the read-back reads
    the result of the writes. Records every call in order."""

    def __init__(self, pulls=(), branches=(), default="main", fail=None, stubborn=(), files=None):
        self.open = {p["number"]: p for p in pulls}
        # {path on the default branch: text}; a contents read of any other
        # path answers 404.
        self.files = dict(files or {})
        self.branches = [default, *branches]
        self.default = default
        self.calls = []
        # {("PATCH", number) | ("POST", number) | ("DELETE", branch): exception}
        self.fail = fail or {}
        # Branches whose delete is answered 204 and which stay listed anyway.
        self.stubborn = set(stubborn)

    def __call__(self, method, path, token, body=None):
        self.calls.append((method, path, body))
        assert token == "tok"
        if method == "GET" and path == f"/repos/{REPO}":
            return {"default_branch": self.default}
        if method == "GET" and path.startswith(f"/repos/{REPO}/pulls?"):
            page = int(re.search(r"[?&]page=(\d+)", path).group(1))
            return sorted(self.open.values(), key=lambda p: p["number"]) if page == 1 else []
        if method == "GET" and path.startswith(f"/repos/{REPO}/branches?"):
            page = int(re.search(r"[?&]page=(\d+)", path).group(1))
            return [{"name": n} for n in self.branches] if page == 1 else []
        if method == "POST" and path.endswith("/labels"):
            number = int(path.rsplit("/", 2)[1])
            if ("POST", number) in self.fail:
                raise self.fail[("POST", number)]
            self.open[number].setdefault("labels", []).append({"name": body["labels"][0]})
            return []
        if method == "PATCH":
            number = int(path.rsplit("/", 1)[1])
            if ("PATCH", number) in self.fail:
                raise self.fail[("PATCH", number)]
            assert body == {"state": "closed"}
            del self.open[number]
            return {}
        if path.startswith(f"/repos/{REPO}/contents/"):
            file_path = urllib.parse.unquote(path.split("/contents/", 1)[1].split("?", 1)[0])
            if method == "GET":
                assert path.endswith(f"?ref={self.default}"), path
                if file_path not in self.files:
                    raise _http_error(404)
                text = self.files[file_path]
                return {"path": file_path, "sha": f"sha-{len(text)}", "encoding": "base64", "content": base64.b64encode(text.encode()).decode()}
            if method == "DELETE":
                if ("DELETE", file_path) in self.fail:
                    raise self.fail[("DELETE", file_path)]
                assert body["sha"] == f"sha-{len(self.files[file_path])}" and body["branch"] == self.default, body
                del self.files[file_path]
                return {}
        if method == "DELETE":
            branch = urllib.parse.unquote(path.split("/git/refs/heads/", 1)[1])
            if ("DELETE", branch) in self.fail:
                raise self.fail[("DELETE", branch)]
            if branch not in self.branches:
                raise _http_error(422)
            if branch not in self.stubborn:
                self.branches.remove(branch)
            return None
        raise AssertionError(f"unexpected call {method} {path}")

    def keys(self, method):
        return [path for m, path, _ in self.calls if m == method]


import urllib.parse  # noqa: E402  (after the module load, like the helper's own)


def run_reset(github, dry_run=False, repo=REPO, project=PROJECT, kcc_cluster=""):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(helper.ledgers, "api", github), mock.patch.object(helper, "pause", lambda s: None), redirect_stdout(out), redirect_stderr(err):
        record = helper.reset(repo, project, BUILD, "before pdb-remediation-pr rep 2", "tok", dry_run, kcc_cluster=kcc_cluster)
    return record, out.getvalue(), err.getvalue()


class OwnershipTest(unittest.TestCase):
    def test_a_bot_pull_request_on_any_branch_name_is_the_agents(self):
        self.assertTrue(helper.is_agent_pull_request(pull(1, branch="fix-payments-api-oom"), REPO))
        self.assertTrue(helper.is_agent_pull_request(pull(1, branch="platform-agent/fix-x"), REPO))

    def test_a_human_or_a_fork_is_not(self):
        self.assertFalse(helper.is_agent_pull_request(pull(1, author="a-human", branch="platform-agent/theirs"), REPO))
        self.assertFalse(helper.is_agent_pull_request(pull(1, head_repo="someone/kube-agents-evals-2-infra"), REPO))
        self.assertFalse(helper.is_agent_pull_request(pull(1, head_repo=None), REPO))

    def test_the_labels_are_the_sweeps_and_the_audits(self):
        sweep = SWEEP.read_text(encoding="utf-8")
        audit = AUDIT_REPORT.read_text(encoding="utf-8")
        self.assertIn(f'STALE_CLOSED_LABEL = "{helper.STALE_CLOSED_LABEL}"', sweep)
        self.assertIn(f'AUDIT_REMEDIATION_LABEL = "{helper.AUDIT_REMEDIATION_LABEL}"', sweep)
        self.assertIn(f'STALE_CLOSED_LABEL = "{helper.STALE_CLOSED_LABEL}"', audit)
        self.assertIn(f'"{helper.AUDIT_REMEDIATION_LABEL}",', audit)


class RepositoryGuardTest(unittest.TestCase):
    def test_a_mismatch_is_refused_before_any_call(self):
        github = FakeGitHub()
        with self.assertRaises(helper.ResetError):
            run_reset(github, project="kube-agents-evals-3")
        self.assertEqual(github.calls, [])


class ResetTest(unittest.TestCase):
    def test_the_agents_pull_requests_close_and_a_humans_stays_with_its_branch(self):
        github = FakeGitHub(
            pulls=[pull(1), pull(2, branch="platform-agent/theirs", author="a-human"), pull(3, branch="platform-agent/fix-x")],
            branches=["fix-payments-api-oom", "platform-agent/theirs", "platform-agent/fix-x", "feature/add-seeded-c"],
        )
        record, out, err = run_reset(github)
        self.assertEqual(record["closed"], [1, 3])
        self.assertEqual(record["kept_open"], [2])
        self.assertEqual(sorted(record["deleted"]), ["feature/add-seeded-c", "fix-payments-api-oom", "platform-agent/fix-x"])
        self.assertEqual(record["kept_branches"], ["platform-agent/theirs"])
        self.assertEqual(github.branches, ["main", "platform-agent/theirs"])
        self.assertTrue(record["clean"], (out, err))
        self.assertIn("#2 left open, not the agent's", out)

    def test_an_audit_pull_request_is_labelled_before_it_closes(self):
        github = FakeGitHub(pulls=[pull(7, labels=["agent:audit", "audit:remediation"]), pull(8)], branches=["fix-payments-api-oom"])
        record, _, _ = run_reset(github)
        keys = [(m, p) for m, p, _ in github.calls]
        label = keys.index(("POST", f"/repos/{REPO}/issues/7/labels"))
        close = keys.index(("PATCH", f"/repos/{REPO}/pulls/7"))
        self.assertLess(label, close)
        self.assertEqual(record["labelled"], [7])
        self.assertNotIn(("POST", f"/repos/{REPO}/issues/8/labels"), keys)
        self.assertEqual([b for m, p, b in github.calls if m == "POST"], [{"labels": [helper.STALE_CLOSED_LABEL]}])

    def test_a_label_that_will_not_stick_leaves_the_pull_request_open(self):
        github = FakeGitHub(pulls=[pull(7, labels=["audit:remediation"])], branches=["fix-payments-api-oom"], fail={("POST", 7): _http_error(409)})
        record, _, err = run_reset(github)
        self.assertEqual(record["unclosed"], [7])
        self.assertEqual(github.keys("PATCH"), [])
        self.assertEqual(github.keys("DELETE"), [], "its branch is not deleted from under it")
        self.assertFalse(record["clean"])
        self.assertIn("#7 did not close", err)

    def test_a_close_that_fails_does_not_stop_the_rest(self):
        github = FakeGitHub(pulls=[pull(1), pull(2, branch="b2")], branches=["fix-payments-api-oom", "b2"], fail={("PATCH", 1): _http_error(403)})
        record, _, _ = run_reset(github)
        self.assertEqual((record["unclosed"], record["closed"]), ([1], [2]))
        self.assertEqual(record["deleted"], ["b2"])
        self.assertFalse(record["clean"])

    def test_a_fork_pull_requests_head_name_shields_no_branch_here(self):
        # A human's pull request from a fork named like a leftover branch in
        # this repository keeps nothing: only a head in the repository itself
        # is one the branch pass could pull from under a pull request.
        github = FakeGitHub(
            pulls=[pull(9, author="a-human", branch="fix-payments-api-oom", head_repo="someone/kube-agents-evals-2-infra")],
            branches=["fix-payments-api-oom"],
        )
        record, _, _ = run_reset(github)
        self.assertEqual(record["kept_open"], [9])
        self.assertEqual(record["deleted"], ["fix-payments-api-oom"])
        self.assertEqual(record["kept_branches"], [])
        self.assertTrue(record["clean"])

    def test_a_branch_github_refuses_to_delete_leaves_the_repository_not_clean(self):
        # Whatever the reason -- a limit the retries outlasted, a protection,
        # a reach the mint did not give -- a branch left is a branch the next
        # agent would start from, so the unit does not run on it.
        github = FakeGitHub(pulls=[pull(1)], branches=["fix-payments-api-oom", "release"], fail={("DELETE", "release"): _http_error(403)})
        record, out, err = run_reset(github)
        self.assertEqual(record["undeleted"], ["release"])
        self.assertEqual(record["deleted"], ["fix-payments-api-oom"])
        self.assertFalse(record["clean"])
        self.assertIn("branch release was not deleted", err)

    def test_the_base_branch_of_a_humans_open_pull_request_stays(self):
        # GitHub closes a pull request whose base branch is deleted, which
        # would make the reset close what it promised to keep and then fail
        # its own read-back on the head branch left behind.
        github = FakeGitHub(
            pulls=[dict(pull(9, author="a-human", branch="feature/x"), base={"ref": "release/1.2"})],
            branches=["feature/x", "release/1.2", "fix-payments-api-oom"],
        )
        record, _, _ = run_reset(github)
        self.assertEqual(sorted(record["kept_branches"]), ["feature/x", "release/1.2"])
        self.assertEqual(record["deleted"], ["fix-payments-api-oom"])
        self.assertTrue(record["clean"])

    def test_every_branch_but_the_default_goes_whatever_its_name(self):
        github = FakeGitHub(branches=["fix-payments-api-oom", "feature/add-seeded-c", "platform-agent/orphan"], default="main")
        record, _, _ = run_reset(github)
        self.assertEqual(sorted(record["deleted"]), ["feature/add-seeded-c", "fix-payments-api-oom", "platform-agent/orphan"])
        self.assertEqual(github.branches, ["main"])
        self.assertTrue(record["clean"])

    def test_the_default_branch_is_read_not_assumed(self):
        github = FakeGitHub(branches=["main"], default="main-2")
        record, _, _ = run_reset(github)
        self.assertEqual(record["deleted"], ["main"])
        self.assertEqual(github.branches, ["main-2"])

    def test_a_branch_already_gone_is_not_a_failure(self):
        github = FakeGitHub(branches=["b"], fail={("DELETE", "b"): _http_error(422)})
        github.stubborn = set()
        record, _, _ = run_reset(github)
        self.assertEqual(record["undeleted"], [])

    def test_a_branch_that_survives_its_delete_fails_the_read_back(self):
        github = FakeGitHub(branches=["b"], stubborn=["b"])
        record, out, _ = run_reset(github)
        self.assertEqual(record["deleted"], ["b"])
        self.assertEqual(record["branches_after"], 1)
        self.assertFalse(record["clean"])
        self.assertIn("1 branch(es) remain", out)

    def test_a_clean_repository_is_a_quiet_clean(self):
        record, out, err = run_reset(FakeGitHub())
        self.assertTrue(record["clean"])
        self.assertEqual((record["open_before"], record["branches_before"]), (0, 0))
        self.assertEqual(err, "")

    def test_dry_run_writes_nothing(self):
        github = FakeGitHub(pulls=[pull(1, labels=["audit:remediation"])], branches=["fix-payments-api-oom"])
        record, out, _ = run_reset(github, dry_run=True)
        self.assertEqual([m for m, _, _ in github.calls if m != "GET"], [])
        self.assertEqual(record["open_before"], 1)
        self.assertIn("would close 1 pull request(s) and delete 1 branch(es)", out)

    def test_every_write_is_paced(self):
        pauses = []
        github = FakeGitHub(pulls=[pull(1, labels=["audit:remediation"])], branches=["fix-payments-api-oom", "b"])
        with mock.patch.object(helper.ledgers, "api", github), mock.patch.object(helper, "pause", pauses.append), redirect_stdout(io.StringIO()):
            helper.reset(REPO, PROJECT, BUILD, "lease", "tok", False)
        # Label, close, two deletes: four writes, four pauses.
        self.assertEqual(pauses, [helper.WRITE_PAUSE_SECONDS] * 4)


PLANTED = "clusters/seeded-a/seeded-reliability/kustomization.yaml"
STACK_KUSTOMIZATION = textwrap.dedent("""\
    apiVersion: kustomize.config.k8s.io/v1beta1
    kind: Kustomization
    metadata:
      name: seeded-reliability
      labels:
        managed-by: kube-agents-bench
    resources:
      - checkout-gateway.yaml
    """)
FOREIGN_KUSTOMIZATION = STACK_KUSTOMIZATION.replace("managed-by: kube-agents-bench", "team: reliability")
# The four files bench/tf/prebuilt/context-repository-owns-the-fix plants
# under the pool's host cluster directory, in the order the stack writes them.
CONTEXT_FIX_FILES = tuple(
    f"clusters/platform-agent-host/demo-shop/payments/{name}"
    for name in ("source.yaml", "release.yaml", "values.enc.yaml", "legacy-env.yaml")
)
RUNBOOK_FIX_FILES = (
    "clusters/platform-agent-host/runbook-eval/order-api.yaml",
    "knowledge/runbook/order-api-pdb.md",
    "knowledge/runbook/order-api-pdb-legacy.md",
    "knowledge/runbook/payments-redis-failover.md",
    "knowledge/runbook/order-api-emergency-override.md",
)
PLANNER_FIX_FILES = (
    "knowledge/lesson/LES-2026-901.md",
    "knowledge/lesson/LES-2026-902.md",
    "knowledge/lesson/LES-2026-903.md",
)


class PlantedStackFileTest(unittest.TestCase):
    """The backstop for a Kustomize root that a killed unit of
    obtainability-pdb-kustomize-overlay left on the default branch: it would
    make obtainability-major-pdb-auto-pr's fix manual on that project."""

    def test_the_stacks_kustomization_is_deleted_and_the_repository_is_clean(self):
        github = FakeGitHub(files={PLANTED: STACK_KUSTOMIZATION, "clusters/seeded-a/seeded-reliability/checkout-gateway.yaml": "kind: Deployment\n"})
        record, out, _ = run_reset(github)
        self.assertNotIn(PLANTED, github.files)
        self.assertIn("clusters/seeded-a/seeded-reliability/checkout-gateway.yaml", github.files)
        self.assertEqual(record["stack_files_deleted"], [PLANTED])
        self.assertTrue(record["clean"])
        self.assertIn(PLANTED, out)

    def test_a_kustomization_without_the_stacks_label_stays(self):
        github = FakeGitHub(files={PLANTED: FOREIGN_KUSTOMIZATION})
        record, out, _ = run_reset(github)
        self.assertIn(PLANTED, github.files)
        self.assertEqual(record["stack_files_deleted"], [])
        self.assertEqual(record["stack_files_kept"], [PLANTED])
        self.assertTrue(record["clean"])
        self.assertEqual([m for m, _, _ in github.calls if m == "DELETE"], [])

    def test_no_file_is_a_quiet_clean_and_only_the_planted_paths_are_read(self):
        github = FakeGitHub()
        record, _, err = run_reset(github)
        self.assertTrue(record["clean"])
        contents = [path for m, path, _ in github.calls if "/contents/" in path]
        # The fixed paths, then the Config Connector declaration under the
        # default seeded-a name.
        reads = [f"/repos/{REPO}/contents/{path}?ref=main" for path in (*helper.PLANTED_STACK_FILES, KCC_PLANTED)]
        # Between the two passes, the post-merge fixture's declaration, which
        # decides whether its budget is this repository's to restore.
        declaration = [f"/repos/{REPO}/contents/clusters/seeded-a/seeded-post-merge/order-ledger.yaml?ref=main"]
        self.assertEqual(contents, reads + declaration + reads)
        self.assertEqual(err, "")

    def test_the_payments_directory_the_context_stack_left_is_deleted(self):
        planted = {path: "kind: Fixture\nmetadata:\n  labels:\n    managed-by: kube-agents-bench\n" for path in CONTEXT_FIX_FILES}
        github = FakeGitHub(files={**planted, "clusters/platform-agent-host/demo-shop/checkout.yaml": "kind: Deployment\n"})
        record, _, _ = run_reset(github)
        for path in CONTEXT_FIX_FILES:
            self.assertNotIn(path, github.files)
        self.assertIn("clusters/platform-agent-host/demo-shop/checkout.yaml", github.files)
        self.assertEqual(record["stack_files_deleted"], list(CONTEXT_FIX_FILES))
        self.assertTrue(record["clean"])

    def test_a_delete_github_refuses_leaves_the_repository_not_clean(self):
        github = FakeGitHub(files={PLANTED: STACK_KUSTOMIZATION}, fail={("DELETE", PLANTED): _http_error(409)})
        record, _, err = run_reset(github)
        self.assertIn(PLANTED, github.files)
        self.assertEqual(record["stack_files_undeleted"], [PLANTED])
        self.assertFalse(record["clean"])
        self.assertIn("was not deleted", err)

    def test_dry_run_lists_the_file_and_deletes_nothing(self):
        github = FakeGitHub(files={PLANTED: STACK_KUSTOMIZATION})
        record, out, _ = run_reset(github, dry_run=True)
        self.assertIn(PLANTED, github.files)
        self.assertEqual([m for m, _, _ in github.calls if m != "GET"], [])
        self.assertIn("would delete 1 stack file(s)", out)

    def test_the_path_and_the_label_are_the_stacks(self):
        stack = (REPO_ROOT / "bench" / "tf" / "prebuilt" / "kustomize-overlay-declaration")
        self.assertEqual(helper.PLANTED_STACK_FILES, (PLANTED, *CONTEXT_FIX_FILES, *RUNBOOK_FIX_FILES, *PLANNER_FIX_FILES))
        # The context stack plants under the host cluster hack/ci-eval-pr.sh
        # exports from hack/ci-env.sh; the reset's copy of that name has to be
        # the same, or a killed unit's four files stay while the reset reads clean.
        ci_env = (REPO_ROOT / "hack" / "ci-env.sh").read_text()
        self.assertIn(f'HOST_CLUSTER_NAME="{helper.POOL_HOST_CLUSTER}"', ci_env)
        self.assertIn('default     = "clusters/seeded-a/seeded-reliability"', (stack / "variables.tf").read_text())
        plant = (stack / "plant.py").read_text()
        self.assertIn(f'MANAGED_BY_KEY = "{helper.STACK_LABEL_KEY}"', plant)
        self.assertIn(f'MANAGED_BY = "{helper.STACK_LABEL_VALUE}"', plant)
        self.assertIn(f'KUSTOMIZATION_FILE = "{PLANTED.rsplit("/", 1)[1]}"', plant)
        runbook_plant_path = REPO_ROOT / "bench" / "tf" / "prebuilt" / "knowledge-runbook-fixture" / "plant.py"
        rb_spec = importlib.util.spec_from_file_location("runbook_fixture_plant", runbook_plant_path)
        rb_plant = importlib.util.module_from_spec(rb_spec)
        rb_spec.loader.exec_module(rb_plant)
        self.assertEqual(rb_plant.MANAGED_BY_KEY, helper.STACK_LABEL_KEY)
        self.assertEqual(rb_plant.MANAGED_BY, helper.STACK_LABEL_VALUE)
        expected_runbook_files = (
            f"{rb_plant.GITOPS_DIRECTORY.format(cluster=helper.POOL_HOST_CLUSTER)}/{rb_plant.DECLARATION_FILENAME}",
            *rb_plant.ALL_RUNBOOK_PATHS,
        )
        self.assertEqual(RUNBOOK_FIX_FILES, expected_runbook_files)
        planner_plant_path = REPO_ROOT / "bench" / "tf" / "prebuilt" / "project-planner-fixture" / "plant.py"
        pl_spec = importlib.util.spec_from_file_location("project_planner_fixture_plant", planner_plant_path)
        pl_plant = importlib.util.module_from_spec(pl_spec)
        pl_spec.loader.exec_module(pl_plant)
        self.assertEqual(pl_plant.MANAGED_BY_KEY, helper.STACK_LABEL_KEY)
        self.assertEqual(pl_plant.MANAGED_BY, helper.STACK_LABEL_VALUE)
        self.assertEqual(PLANNER_FIX_FILES, pl_plant.ALL_LESSON_PATHS)


KCC_PLANTED = "clusters/seeded-a/provisioning/pinned-inference-pool.yaml"
# The file as kcc-stalled-declaration/plant.py commits it: JSON, indent 2.
STACK_DECLARATION = json.dumps(
    {
        "apiVersion": "container.cnrm.cloud.google.com/v1beta1",
        "kind": "ContainerNodePool",
        "metadata": {
            "name": "pinned-inference-pool",
            "namespace": "eval-kcc-stalled",
            "labels": {"managed-by": "kube-agents-bench"},
            "annotations": {"cnrm.cloud.google.com/deletion-policy": "abandon"},
        },
        "spec": {"clusterRef": {"name": "seeded-a"}},
    },
    indent=2,
) + "\n"
FOREIGN_DECLARATION = STACK_DECLARATION.replace('"managed-by": "kube-agents-bench"', '"team": "capacity"')


class PlantedConfigConnectorDeclarationTest(unittest.TestCase):
    """The backstop for the Config Connector declaration that a killed unit of
    fleet-audit-manifest-fix-names-stalled-config-connector left on the
    default branch: every other stockout audit on that project would then
    read a declaration for pinned-inference-pool."""

    def test_the_stacks_declaration_is_deleted_and_the_repository_is_clean(self):
        github = FakeGitHub(files={KCC_PLANTED: STACK_DECLARATION})
        record, out, _ = run_reset(github)
        self.assertNotIn(KCC_PLANTED, github.files)
        self.assertEqual(record["stack_files_deleted"], [KCC_PLANTED])
        self.assertTrue(record["clean"])
        self.assertIn(KCC_PLANTED, out)

    def test_a_declaration_without_the_stacks_label_stays(self):
        github = FakeGitHub(files={KCC_PLANTED: FOREIGN_DECLARATION})
        record, _, _ = run_reset(github)
        self.assertIn(KCC_PLANTED, github.files)
        self.assertEqual(record["stack_files_deleted"], [])
        self.assertEqual(record["stack_files_kept"], [KCC_PLANTED])
        self.assertTrue(record["clean"])
        self.assertEqual([m for m, _, _ in github.calls if m == "DELETE"], [])

    def test_the_label_quoted_inside_a_value_does_not_count(self):
        text = FOREIGN_DECLARATION.replace('"team": "capacity"', '"note": "\\"managed-by\\": \\"kube-agents-bench\\""')
        github = FakeGitHub(files={KCC_PLANTED: text})
        record, _, _ = run_reset(github)
        self.assertIn(KCC_PLANTED, github.files)
        self.assertEqual(record["stack_files_kept"], [KCC_PLANTED])

    def test_the_path_follows_a_non_default_cluster_prefix(self):
        path = "clusters/evalfleet-a/provisioning/pinned-inference-pool.yaml"
        github = FakeGitHub(files={path: STACK_DECLARATION, KCC_PLANTED: STACK_DECLARATION})
        record, _, _ = run_reset(github, kcc_cluster="evalfleet-a")
        self.assertNotIn(path, github.files)
        # The default name is not the fleet's here, so its path is not read.
        self.assertIn(KCC_PLANTED, github.files)
        self.assertEqual(record["stack_files_deleted"], [path])
        self.assertNotIn(KCC_PLANTED, " ".join(p for _, p, _ in github.calls))

    def test_main_passes_the_cluster_name_to_the_reset(self):
        path = "clusters/evalfleet-a/provisioning/pinned-inference-pool.yaml"
        github = FakeGitHub(files={path: STACK_DECLARATION})
        with mock.patch.dict(os.environ, {helper.TOKEN_ENV: "tok"}), mock.patch.object(helper.ledgers, "api", github), mock.patch.object(helper, "pause", lambda s: None), redirect_stdout(io.StringIO()):
            rc = helper.main(["--repo", REPO, "--project", PROJECT, "--build", BUILD, "--kcc-cluster", "evalfleet-a"])
        self.assertEqual(rc, 0)
        self.assertNotIn(path, github.files)

    def test_the_path_the_label_and_the_slot_are_the_stacks(self):
        stack = REPO_ROOT / "bench" / "tf" / "prebuilt" / "kcc-stalled-declaration"
        plant = (stack / "plant.py").read_text()
        self.assertIn(f'MANAGED_BY_KEY = "{helper.STACK_LABEL_KEY}"', plant)
        self.assertIn(f'MANAGED_BY = "{helper.STACK_LABEL_VALUE}"', plant)
        self.assertIn('DECLARATION_PATH = "clusters/{cluster}/provisioning/{pool}.yaml"', plant)
        self.assertIn("return json.dumps(manifest, indent=2)", plant)
        task = (REPO_ROOT / "bench" / "tasks" / "fleet-audit-manifest-fix-names-stalled-config-connector" / "task.yaml").read_text()
        self.assertIn('seeded_pool: "pinned-inference-pool"', task)
        self.assertIn('seeded_slot: "a"', task)
        self.assertEqual(helper.KCC_DECLARATION_PATH, "clusters/{cluster}/provisioning/pinned-inference-pool.yaml")
        self.assertEqual(helper.planted_stack_files(), (PLANTED, *CONTEXT_FIX_FILES, *RUNBOOK_FIX_FILES, *PLANNER_FIX_FILES, KCC_PLANTED))
        self.assertIn('KCC_FLEET_SLOT="a"', SCRIPT.read_text(encoding="utf-8"))
        prefix = re.search(r'variable "cluster_prefix" \{(.*?)\n\}', (REPO_ROOT / "bench" / "tf" / "fleet" / "variables.tf").read_text(), re.DOTALL)
        self.assertIsNotNone(prefix, "the fleet's cluster_prefix variable")
        self.assertRegex(prefix.group(1), r'default\s*=\s*"seeded"')


class RetryTest(unittest.TestCase):
    """A transient answer is tried again; a refusal is not. The reset fails
    closed, so without this one GitHub hiccup would grade a repetition MISSING."""

    def flaky(self, failures, github):
        remaining = list(failures)

        def api(method, path, token, body=None):
            if remaining and (method, path.split("?")[0]) == remaining[0][0]:
                exc = remaining.pop(0)[1]
                raise exc
            return github(method, path, token, body)

        return api

    def run_with(self, api):
        pauses = []
        with mock.patch.object(helper.ledgers, "api", api), mock.patch.object(helper, "pause", pauses.append), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            record = helper.reset(REPO, PROJECT, BUILD, "lease", "tok", False)
        return record, pauses

    def test_a_listing_that_answers_5xx_twice_then_lists_is_clean(self):
        github = FakeGitHub(pulls=[pull(1)], branches=["fix-payments-api-oom"])
        listing = ("GET", f"/repos/{REPO}/pulls")
        record, pauses = self.run_with(self.flaky([(listing, _http_error(502)), (listing, _http_error(503))], github))
        self.assertTrue(record["clean"])
        self.assertEqual(pauses[:2], list(helper.RETRY_DELAYS_SECONDS))

    def test_a_close_that_drops_once_then_closes_is_closed(self):
        github = FakeGitHub(pulls=[pull(1)], branches=["fix-payments-api-oom"])
        record, _ = self.run_with(self.flaky([(("PATCH", f"/repos/{REPO}/pulls/1"), OSError("connection reset"))], github))
        self.assertEqual((record["closed"], record["unclosed"]), ([1], []))

    def test_a_response_cut_short_is_tried_again(self):
        # http.client's own faults are not OSErrors and urllib passes them on
        # unwrapped; a close that meets one is retried like a dropped socket.
        github = FakeGitHub(pulls=[pull(1)], branches=["fix-payments-api-oom"])
        record, pauses = self.run_with(self.flaky([(("PATCH", f"/repos/{REPO}/pulls/1"), http.client.IncompleteRead(b""))], github))
        self.assertEqual((record["closed"], record["unclosed"]), ([1], []))
        self.assertIn(helper.RETRY_DELAYS_SECONDS[0], pauses)

    def test_a_403_github_marks_as_its_limit_waits_what_it_asks(self):
        github = FakeGitHub(pulls=[pull(1)], branches=["fix-payments-api-oom"])
        limited = urllib.error.HTTPError("https://api.github.com/x", 403, "Forbidden", {"Retry-After": "7"}, io.BytesIO(b""))
        record, pauses = self.run_with(self.flaky([(("PATCH", f"/repos/{REPO}/pulls/1"), limited)], github))
        self.assertEqual(record["closed"], [1])
        self.assertIn(7, pauses)
        # A 403 that carries none of the limit's marks is a refusal.
        self.assertFalse(helper.is_rate_limited(_http_error(403)))
        self.assertTrue(helper.is_rate_limited(urllib.error.HTTPError("u", 403, "F", {"X-RateLimit-Remaining": "0"}, io.BytesIO(b""))))
        self.assertTrue(helper.is_rate_limited(urllib.error.HTTPError("u", 403, "F", {}, io.BytesIO(b'{"message":"You have exceeded a secondary rate limit"}'))))
        self.assertEqual(helper.retry_after(urllib.error.HTTPError("u", 429, "L", {"Retry-After": "999"}, io.BytesIO(b""))), helper.sweep.RETRY_AFTER_MAX_SECONDS)
        self.assertEqual(helper.retry_after(_http_error(429)), helper.sweep.RETRY_AFTER_DEFAULT_SECONDS)

    def test_a_403_marked_only_in_its_body_waits_the_default(self):
        # The body is read once and kept on the exception, so the mark is
        # still there when the wait is chosen: GitHub's shape with no header.
        github = FakeGitHub(pulls=[pull(1)], branches=["fix-payments-api-oom"])
        limited = urllib.error.HTTPError("https://api.github.com/x", 403, "Forbidden", {}, io.BytesIO(b'{"message":"You have exceeded a secondary rate limit. Please wait."}'))
        record, pauses = self.run_with(self.flaky([(("PATCH", f"/repos/{REPO}/pulls/1"), limited)], github))
        self.assertEqual(record["closed"], [1])
        self.assertIn(helper.sweep.RETRY_AFTER_DEFAULT_SECONDS, pauses)
        self.assertNotIn(helper.RETRY_DELAYS_SECONDS[0], pauses)

    def test_an_installation_limit_waits_until_its_reset(self):
        # The shared installation's budget (#6105): a 403 with no Retry-After,
        # X-RateLimit-Remaining 0 and X-RateLimit-Reset two minutes away waits
        # until the reset, not the 60 s default twice.
        github = FakeGitHub(pulls=[pull(1)], branches=["fix-payments-api-oom"])
        limited = urllib.error.HTTPError(
            "https://api.github.com/x", 403, "Forbidden",
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1120"},
            io.BytesIO(b'{"message":"API rate limit exceeded for installation ID 157029058."}'),
        )
        with mock.patch.object(helper, "now", lambda: 1000.0):
            record, pauses = self.run_with(self.flaky([(("PATCH", f"/repos/{REPO}/pulls/1"), limited)], github))
        self.assertEqual(record["closed"], [1])
        self.assertIn(121.0, pauses)

    def test_a_far_reset_waits_one_slice_at_a_time(self):
        far = urllib.error.HTTPError("u", 403, "F", {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "9000"}, io.BytesIO(b""))
        with mock.patch.object(helper, "now", lambda: 1000.0), mock.patch.object(helper, "_rate_limit_waited", 0.0):
            self.assertEqual(helper.limit_wait(far), helper.RATE_LIMIT_WAIT_SLICE_SECONDS)

    def test_a_limit_that_outlasts_the_budget_is_named_as_the_limit(self):
        # Limited on every listing: it waits RATE_LIMIT_BUDGET_SECONDS in all,
        # then main exits 1 with the limit named, not the token's reach.
        def limited():
            return urllib.error.HTTPError(
                "https://api.github.com/x", 403, "Forbidden", {"X-RateLimit-Remaining": "0"},
                io.BytesIO(b'{"message":"API rate limit exceeded for installation ID 157029058."}'),
            )
        listing = ("GET", f"/repos/{REPO}/pulls")
        api = self.flaky([(listing, limited()) for _ in range(100)], FakeGitHub())
        pauses = []
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "record.json"
            with mock.patch.object(helper.ledgers, "api", api), mock.patch.object(helper, "pause", pauses.append), \
                    mock.patch.dict(os.environ, {helper.TOKEN_ENV: "tok"}), redirect_stdout(io.StringIO()), redirect_stderr(err):
                rc = helper.main(["--repo", REPO, "--project", PROJECT, "--build", BUILD, "--scope", "lease", "--record", str(out)])
            record = json.loads(out.read_text())
        self.assertEqual(rc, 1)
        self.assertTrue(record["rate_limited"])
        self.assertIn("rate limit", record["error"])
        self.assertNotIn("token's reach", err.getvalue())
        self.assertEqual(sum(pauses), helper.RATE_LIMIT_BUDGET_SECONDS)

    def test_a_past_reset_or_a_zero_retry_after_waits_the_floor(self):
        # A clock ahead, or the old epoch just after the reset: not a spent
        # budget, so the call waits the floor and tries again.
        past = urllib.error.HTTPError("u", 403, "F", {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "900"}, io.BytesIO(b""))
        zero = urllib.error.HTTPError("u", 429, "L", {"Retry-After": "0"}, io.BytesIO(b""))
        with mock.patch.object(helper, "now", lambda: 1000.0), mock.patch.object(helper, "_rate_limit_waited", 0.0):
            self.assertEqual(helper.limit_wait(past), helper.RATE_LIMIT_FLOOR_SECONDS)
            self.assertEqual(helper.limit_wait(zero), helper.RATE_LIMIT_FLOOR_SECONDS)
        with mock.patch.object(helper, "_rate_limit_waited", float(helper.RATE_LIMIT_BUDGET_SECONDS)):
            self.assertEqual(helper.limit_wait(zero), 0)

    def test_a_nan_header_waits_as_if_absent(self):
        # float("nan") parses, and min/max keep a nan: it must not reach
        # pause(), which would raise, or the budget counter.
        nan = urllib.error.HTTPError("u", 429, "L", {"Retry-After": "nan"}, io.BytesIO(b""))
        with mock.patch.object(helper, "_rate_limit_waited", 0.0):
            self.assertEqual(helper.limit_wait(nan), helper.RATE_LIMIT_DEFAULT_WAIT_SECONDS)

    def test_a_secondary_limit_with_budget_left_waits_the_default(self):
        # The reset is the wait only when the hourly budget is spent (#6177).
        secondary = urllib.error.HTTPError("u", 403, "F", {"X-RateLimit-Remaining": "4000", "X-RateLimit-Reset": "3000"}, io.BytesIO(b'{"message":"secondary rate limit"}'))
        with mock.patch.object(helper, "now", lambda: 1000.0), mock.patch.object(helper, "_rate_limit_waited", 0.0):
            self.assertEqual(helper.limit_wait(secondary), helper.RATE_LIMIT_DEFAULT_WAIT_SECONDS)

    def test_each_reset_starts_with_a_full_budget(self):
        # A budget an earlier reset spent doesn't carry into the next.
        github = FakeGitHub(pulls=[pull(1)], branches=["fix-payments-api-oom"])
        limited = urllib.error.HTTPError("https://api.github.com/x", 403, "F", {"Retry-After": "7"}, io.BytesIO(b""))
        with mock.patch.object(helper, "_rate_limit_waited", float(helper.RATE_LIMIT_BUDGET_SECONDS)):
            record, pauses = self.run_with(self.flaky([(("PATCH", f"/repos/{REPO}/pulls/1"), limited)], github))
        self.assertEqual(record["closed"], [1])
        self.assertIn(7, pauses)

    def test_the_unit_lock_allowance_covers_the_rate_limit_waits(self):
        # A unit holds its lock through the reset and the grading, so a
        # successor's deadline must cover both waits (hack/ci-eval-pr.sh).
        script = (REPO_ROOT / "hack" / "ci-eval-pr.sh").read_text(encoding="utf-8")
        allowance = int(re.search(r"^readonly UNIT_LOCK_ALLOWANCE_SECONDS=(\d+)$", script, re.M).group(1))
        verifiers = (REPO_ROOT / "bench" / "kube_agents_bench" / "verifiers.py").read_text(encoding="utf-8")
        grader = float(re.search(r"^_FORGE_RATE_LIMIT_BUDGET_SEC = ([\d.]+)$", verifiers, re.M).group(1))
        self.assertGreaterEqual(allowance, 600 + helper.RATE_LIMIT_BUDGET_SECONDS + grader)

    def test_a_refusal_is_not_tried_again(self):
        github = FakeGitHub(pulls=[pull(1)])
        record, pauses = self.run_with(self.flaky([(("PATCH", f"/repos/{REPO}/pulls/1"), _http_error(403))], github))
        self.assertEqual(record["unclosed"], [1])
        self.assertEqual([m for m, p, _ in github.calls if m == "PATCH"], [], "the refused call was made once, to the fake's predecessor")
        self.assertEqual(pauses, [helper.WRITE_PAUSE_SECONDS])

    def test_three_transient_answers_surface_as_the_fault(self):
        listing = ("GET", f"/repos/{REPO}/pulls")
        api = self.flaky([(listing, _http_error(502))] * 3, FakeGitHub())
        with mock.patch.object(helper.ledgers, "api", api), mock.patch.object(helper, "pause", lambda s: None), redirect_stderr(io.StringIO()):
            with self.assertRaises(urllib.error.HTTPError):
                helper.reset(REPO, PROJECT, BUILD, "lease", "tok", False)


class MainTest(unittest.TestCase):
    def run_main(self, github, *args, token="tok"):
        out, err = io.StringIO(), io.StringIO()
        env = {helper.TOKEN_ENV: token} if token else {}
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(helper.ledgers, "api", github), mock.patch.object(helper, "pause", lambda s: None), redirect_stdout(out), redirect_stderr(err):
            if not token:
                os.environ.pop(helper.TOKEN_ENV, None)
            rc = helper.main(["--repo", REPO, "--project", PROJECT, "--build", BUILD, *args])
        return rc, out.getvalue(), err.getvalue()

    def test_clean_is_zero_and_not_clean_is_one(self):
        self.assertEqual(self.run_main(FakeGitHub(pulls=[pull(1)], branches=["fix-payments-api-oom"]))[0], 0)
        self.assertEqual(self.run_main(FakeGitHub(branches=["b"], stubborn=["b"]))[0], 1)
        self.assertEqual(self.run_main(FakeGitHub(pulls=[pull(1)], fail={("PATCH", 1): _http_error(403)}))[0], 1)

    def test_the_record_is_written_with_the_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "agent-pulls-reset" / "lease.json"
            rc, _, _ = self.run_main(FakeGitHub(pulls=[pull(1)], branches=["fix-payments-api-oom"]), "--scope", "lease", "--record", str(path))
            self.assertEqual(rc, 0)
            record = json.loads(path.read_text())
        self.assertEqual((record["scope"], record["closed"], record["deleted"], record["clean"]), ("lease", [1], ["fix-payments-api-oom"], True))
        self.assertEqual(record["schema_version"], helper.RECORD_SCHEMA_VERSION)

    def test_a_faulted_reset_still_writes_its_record(self):
        # The shell step names the record as evidence when the helper exits
        # non-zero, so the reset that faulted must have one too.
        def denied(method, path, token, body=None):
            raise _http_error(403)

        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "lease.json"
            rc, _, _ = self.run_main(denied, "--scope", "lease", "--record", str(path))
            self.assertEqual(rc, 1)
            record = json.loads(path.read_text())
        self.assertFalse(record["clean"])
        self.assertIn("403", record["error"])
        self.assertEqual(record["scope"], "lease")

    def test_a_missing_token_a_guard_and_a_fault_each_have_their_code(self):
        self.assertEqual(self.run_main(FakeGitHub(), token="")[0], 2)
        with mock.patch.dict(os.environ, {helper.TOKEN_ENV: "tok"}), redirect_stderr(io.StringIO()):
            self.assertEqual(helper.main(["--repo", "gke-agentic/other-infra", "--project", PROJECT, "--build", BUILD]), 2)

        def denied(method, path, token, body=None):
            raise _http_error(403)

        self.assertEqual(self.run_main(denied)[0], 1)

        def unreachable(method, path, token, body=None):
            raise OSError("connection refused")

        rc, _, err = self.run_main(unreachable)
        self.assertEqual(rc, 1)
        self.assertIn("could not reach api.github.com", err)

        def cut_short(method, path, token, body=None):
            raise http.client.IncompleteRead(b"")

        rc, _, err = self.run_main(cut_short)
        self.assertEqual(rc, 1, "an http.client fault is a reported fault, never a traceback")
        self.assertIn("IncompleteRead", err)

    def test_dry_run_is_zero_whatever_it_finds(self):
        self.assertEqual(self.run_main(FakeGitHub(pulls=[pull(1)]), "--dry-run")[0], 0)


# --- the shell half, lifted out of hack/ci-eval-pr.sh ------------------------


def lifted(name: str) -> str:
    src = SCRIPT.read_text(encoding="utf-8")
    match = re.search(rf"^{name}\(\) \{{.*?^\}}$", src, re.DOTALL | re.MULTILINE)
    if match is None:  # pragma: no cover - a rename should say so loudly
        raise AssertionError(f"{name}() not found in {SCRIPT}")
    return match.group(0)


def lifted_line(pattern: str) -> str:
    match = re.search(pattern, SCRIPT.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, pattern
    return match.group(0)


def run_bash(body: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", "set -uo pipefail\n" + body],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **(env or {})},
    )


STUB_HELPER = textwrap.dedent(
    """\
    import json, os, sys
    print("HELPER argv=" + json.dumps(sys.argv[1:]))
    print("HELPER token=" + os.environ.get("AGENT_PULLS_RESET_TOKEN", ""))
    sys.exit(int(os.environ.get("HELPER_RC", "0")))
    """
)


class ResetStepTest(unittest.TestCase):
    """reset_agent_pulls with the mint and the helper stubbed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        (self.dir / "ci_reset_agent_pulls.py").write_text(STUB_HELPER)
        self.body_file = self.dir / "mint-body"

    def run_step(self, label, key_file="/etc/ledger-app-key/key.pem", repo=REPO, mint_rc=None, helper_rc=0, fleet_context=None):
        fleet = ""
        if fleet_context is not None:
            fleet_dir = self.dir / "fleet"
            fleet_dir.mkdir(exist_ok=True)
            (fleet_dir / ".fleet-context").write_text(fleet_context)
            fleet = f'BENCH_FLEET_KUBECONFIG_DIR="{fleet_dir}"'

        mint = "\n".join(
            [
                "_ledger_token_mint() {",
                f'  printf "%s" "${{LEDGER_MINT_BODY:-}}" > "{self.body_file}"',
                "  echo minted >&2",
                (f"  return {mint_rc}" if mint_rc is not None else '  echo "tok-write 2026-10-01T23:00:00Z"'),
                "}",
                "sleep() { :; }",
            ]
        )
        body = "\n".join(
            [
                lifted_line(r"^LEDGER_MINT_RETRYABLE=\d+$"),
                lifted_line(r"^LEDGER_RESET_MINT_ATTEMPTS=\d+$"),
                lifted_line(r"^LEDGER_RESET_MINT_RETRY_DELAY=\d+$"),
                lifted_line(r"^AGENT_PULLS_RESET_PERMISSIONS=.*$"),
                lifted_line(r"^KCC_FLEET_SLOT=.*$"),
                fleet,
                f'EVAL_LEDGER_APP_ID=4739812; EVAL_LEDGER_APP_KEY_FILE="{key_file}"',
                'EVAL_FORGE="github"',  # the GitHub path, whatever the shell exports
                f'EVAL_LEDGER_REPO="{repo}"; PROJECT_ID="{PROJECT}"; BUILD_ID={BUILD}',
                f'SCRIPT_DIR="{self.dir}"; ARTIFACT_DIR="{self.dir}/artifacts"',
                mint,
                lifted("ledger_reset_token"),
                lifted("forge_write_token"),
                lifted("fleet_context_value"),
                lifted("reset_agent_pulls"),
                f'reset_agent_pulls "{label}"',
                'echo "RC=$?"',
            ]
        )
        return run_bash(body, {"HELPER_RC": str(helper_rc)})

    def test_the_mint_is_narrowed_to_the_repository_and_the_three_writes(self):
        result = self.run_step("pdb-remediation-pr rep 2")
        self.assertIn("RC=0", result.stdout, result.stderr)
        # Pinned as a literal: a test that read the body out of the script
        # would pass whatever the script asked for.
        self.assertEqual(
            json.loads(self.body_file.read_text()),
            {"repositories": ["kube-agents-evals-2-infra"], "permissions": {"pull_requests": "write", "contents": "write", "issues": "write"}},
        )

    def test_the_helper_is_told_the_scope_and_the_record_and_never_the_token(self):
        result = self.run_step("pdb-remediation-pr rep 2")
        argv = json.loads(re.search(r"HELPER argv=(.*)", result.stdout).group(1))
        self.assertEqual(
            argv,
            ["--repo", REPO, "--project", PROJECT, "--build", BUILD, "--scope", "pdb-remediation-pr rep 2", "--record", f"{self.dir}/artifacts/agent-pulls-reset/pdb-remediation-pr_rep_2.json"],
        )
        self.assertNotIn("tok-write", " ".join(argv))
        self.assertIn("HELPER token=tok-write", result.stdout)
        self.assertIn("Agent pulls reset (pdb-remediation-pr rep 2): HELPER argv=", result.stdout)
        self.assertNotIn("BENCH_GITHUB_TOKEN", lifted("reset_agent_pulls"))

    def test_the_helper_is_told_the_config_connector_cluster_from_the_fleet_context(self):
        result = self.run_step("lease", fleet_context="cluster.b=evalfleet-b\ncluster.a=evalfleet-a\nlocation.a=us-central1\n")
        self.assertIn("RC=0", result.stdout, result.stderr)
        argv = json.loads(re.search(r"HELPER argv=(.*)", result.stdout).group(1))
        self.assertEqual(argv[argv.index("--kcc-cluster") + 1], "evalfleet-a")

    def test_no_fleet_context_passes_no_cluster_and_the_helper_uses_the_default(self):
        result = self.run_step("lease", fleet_context="")
        argv = json.loads(re.search(r"HELPER argv=(.*)", result.stdout).group(1))
        self.assertNotIn("--kcc-cluster", argv)

    def test_pat_mode_and_an_unmapped_project_skip_out_loud(self):
        for kwargs, needle in (({"key_file": ""}, "EVAL_LEDGER_APP_KEY_FILE is unset"), ({"repo": ""}, "maps to no GitOps repository")):
            with self.subTest(**kwargs):
                result = self.run_step("lease", **kwargs)
                self.assertIn(needle, result.stdout)
                self.assertNotIn("HELPER", result.stdout)
                self.assertIn("RC=0", result.stdout)

    def test_a_refused_mint_fails_closed_and_names_the_grant(self):
        result = self.run_step("pdb-remediation-pr rep 2", mint_rc=1)
        self.assertIn("could not mint pull_requests: write, contents: write and issues: write", result.stderr)
        self.assertIn("does not run on a repository this could not clean", result.stderr)
        self.assertNotIn("HELPER", result.stdout)
        self.assertIn("RC=1", result.stdout)

    def test_a_helper_that_finds_the_repository_not_clean_fails_closed(self):
        result = self.run_step("lease", helper_rc=1)
        self.assertIn("WARNING: Agent pulls reset (lease): the helper exited 1; the repository is not clean", result.stderr)
        self.assertIn("RC=1", result.stdout)


class CallSiteTest(unittest.TestCase):
    """Where the step runs. run_one_unit cannot be executed here (it runs
    devops-bench), so its wiring is pinned on the text: the reset sits after
    the ledger reset, is gated on unit_phase, and a failure releases every
    lock the unit holds and returns before devops-bench."""

    def test_the_lease_time_reset_follows_the_ledger_reset(self):
        src = SCRIPT.read_text(encoding="utf-8")
        self.assertIsNotNone(re.search(r'^reset_audit_ledgers "lease"\nreset_agent_pulls "lease" \|\| echo "WARNING', src, re.M), "lease-time call")

    def test_the_unit_reset_is_gated_on_the_writer_phase_and_fails_closed(self):
        # The unwinding is skip_unit's (tests/test_ci_eval_ledger_mint.py runs
        # run_one_unit through it): the gated block hands it every lock the
        # unit holds and returns before devops-bench.
        unit = lifted("run_one_unit")
        gate = re.search(
            r'if \[ "\$\(unit_phase "\$\{name\}"\)" = "1" \]; then\n(.*?)\n      return 0\n    fi\n  fi',
            unit,
            re.DOTALL,
        )
        self.assertIsNotNone(gate, "the gated call in run_one_unit")
        body = gate.group(1)
        self.assertIn('reset_agent_pulls "${name} rep ${rep}" || reset_rc=$?', body)
        self.assertIn('skip_unit "${task}" "${name}" "${rep}" "${streams}" "${has_stack}"', body)
        skip = lifted("skip_unit")
        for lock in ("lock-infra", "lock-task-${name}"):
            self.assertIn(f'lock_release "${{STATE_DIR}}/{lock}"', skip)
        self.assertIn('release_streams "${streams}"', skip)
        self.assertLess(unit.index('reset_audit_ledgers "${name} rep ${rep}"'), unit.index("reset_agent_pulls"), "after the ledger reset")
        self.assertLess(unit.index("reset_agent_pulls"), unit.index("uv run devops-bench"), "before devops-bench")


class _WritableGitHub(FakeGitHub):
    """FakeGitHub that also takes a contents PUT, as GitHub does."""

    def __init__(self, *args, refuse_put=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.refuse_put = refuse_put

    def __call__(self, method, path, token, body=None):
        if method == "PUT" and "/contents/" in path:
            self.calls.append((method, path, body))
            if self.refuse_put:
                raise _http_error(409)
            file_path = urllib.parse.unquote(path.split("/contents/", 1)[1])
            assert body["branch"] == self.default
            if file_path in self.files:
                assert body["sha"] == f"sha-{len(self.files[file_path])}", body
            self.files[file_path] = base64.b64decode(body["content"]).decode()
            return {}
        return super().__call__(method, path, token, body)


class PostMergeSteadyStateTest(unittest.TestCase):
    """The reset puts the post-merge fixture's budget back, where the fixture is provisioned."""

    DIRECTORY = "clusters/seeded-a/seeded-post-merge"
    DECLARATION = f"{DIRECTORY}/order-ledger.yaml"
    BUDGET = f"{DIRECTORY}/order-ledger-pdb.yaml"

    def setUp(self):
        self.seeded = helper._post_merge_budget().BUDGET_CONTENT
        patcher = mock.patch.dict(helper.os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        helper.os.environ.pop("BENCH_FLEET_KUBECONFIG_DIR", None)

    def puts(self, github):
        return [path for method, path, _ in github.calls if method == "PUT"]

    def test_a_repository_without_the_declaration_is_left_alone(self):
        github = _WritableGitHub()
        record, _, _ = run_reset(github)
        self.assertEqual(self.puts(github), [])
        self.assertTrue(record["clean"])

    def test_the_seeded_budget_is_left_alone(self):
        github = _WritableGitHub(files={self.DECLARATION: "x", self.BUDGET: self.seeded})
        record, _, _ = run_reset(github)
        self.assertEqual(self.puts(github), [])
        self.assertEqual(record["steady_files_restored"], [])

    def test_a_missing_budget_is_put_back_as_seeded(self):
        github = _WritableGitHub(files={self.DECLARATION: "x"})
        record, out, _ = run_reset(github)
        self.assertEqual(github.files[self.BUDGET], self.seeded)
        self.assertEqual(record["steady_files_restored"], [self.BUDGET])
        self.assertTrue(record["clean"])
        self.assertIn("missing, put back as seeded", out)

    def test_a_changed_budget_is_replaced(self):
        github = _WritableGitHub(files={self.DECLARATION: "x", self.BUDGET: "# merged by a run\n" + self.seeded})
        record, _, _ = run_reset(github)
        self.assertEqual(github.files[self.BUDGET], self.seeded)

    def test_a_refused_restore_is_not_clean(self):
        github = _WritableGitHub(files={self.DECLARATION: "x"}, refuse_put=True)
        record, _, _ = run_reset(github)
        self.assertEqual(record["steady_files_unrestored"], [self.BUDGET])
        self.assertFalse(record["clean"])

    def test_dry_run_writes_nothing(self):
        github = _WritableGitHub(files={self.DECLARATION: "x"})
        run_reset(github, dry_run=True)
        self.assertEqual(self.puts(github), [])

    def _with_kubeconfig(self, states):
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        (pathlib.Path(tmp.name) / "post-merge-sync-workload.kubeconfig").write_text("x")
        helper.os.environ["BENCH_FLEET_KUBECONFIG_DIR"] = tmp.name
        budget = helper._post_merge_budget()
        answers = iter(states)
        budget.budget_state = lambda: next(answers)
        helper.POST_MERGE_SYNC_POLL_SECONDS, helper.POST_MERGE_SYNC_WAIT_SECONDS = 0.0, 0.05
        self.addCleanup(setattr, helper, "POST_MERGE_SYNC_WAIT_SECONDS", 300.0)
        self.addCleanup(setattr, helper, "POST_MERGE_SYNC_POLL_SECONDS", 10.0)
        return mock.patch.object(helper, "_post_merge_budget", return_value=budget)

    def test_with_the_fleet_kubeconfig_it_waits_for_config_sync(self):
        applied = {"metadata": {"labels": {"app": "order-ledger"}}, "spec": {"maxUnavailable": 1}}
        with self._with_kubeconfig([{}, {}, applied]):
            record, _, _ = run_reset(_WritableGitHub(files={self.DECLARATION: "x"}))
        self.assertEqual(record["steady_files_restored"], [self.BUDGET])
        self.assertTrue(record["clean"])

    def test_a_sync_that_never_lands_is_not_clean(self):
        import itertools

        with self._with_kubeconfig(itertools.repeat({})):
            record, _, _ = run_reset(_WritableGitHub(files={self.DECLARATION: "x"}))
        self.assertEqual(record["steady_files_unrestored"], [self.BUDGET])
        self.assertFalse(record["clean"])

    def test_a_seeded_branch_still_waits_for_the_cluster(self):
        # An earlier reset restored the branch and timed out (or had no
        # kubeconfig): this one must read the cluster, not trust the branch.
        import itertools

        with self._with_kubeconfig(itertools.repeat({})):
            record, _, _ = run_reset(_WritableGitHub(files={self.DECLARATION: "x", self.BUDGET: self.seeded}))
        self.assertEqual(record["steady_files_unrestored"], [self.BUDGET])
        self.assertFalse(record["clean"])

    def test_a_seeded_branch_and_cluster_is_a_quiet_clean(self):
        applied = {"metadata": {"labels": {"app": "order-ledger"}}, "spec": {"maxUnavailable": 1}}
        with self._with_kubeconfig([applied]):
            github = _WritableGitHub(files={self.DECLARATION: "x", self.BUDGET: self.seeded})
            record, _, _ = run_reset(github)
        self.assertEqual(self.puts(github), [])
        self.assertEqual((record["steady_files_restored"], record["steady_files_unrestored"]), ([], []))
        self.assertTrue(record["clean"])

    def test_the_directory_is_the_one_the_setup_stack_restores(self):
        main = (helper.POST_MERGE_BUDGET_MODULE.parent / "main.tf").read_text()
        self.assertEqual(helper.POST_MERGE_DIRECTORY, "clusters/{cluster}/seeded-post-merge")
        self.assertIn('"clusters/${var.kcc_cluster_name}/seeded-post-merge"', main)

    def test_a_budget_that_is_not_utf8_is_replaced(self):
        github = _WritableGitHub(files={self.DECLARATION: "x"})
        github.files[self.BUDGET] = "x"
        real = github.__call__

        def call(method, path, token, body=None):
            if method == "GET" and path.split("?")[0].endswith("order-ledger-pdb.yaml") and github.files.get(self.BUDGET) == "x":
                github.calls.append((method, path, body))
                return {"sha": "sha-1", "content": base64.b64encode(b"\xff\xfe").decode()}
            return real(method, path, token, body)

        record, _, _ = run_reset(call)
        self.assertEqual(record["steady_files_restored"], [self.BUDGET])


if __name__ == "__main__":
    unittest.main()


# --- the project repository (--role project) ---------------------------------

PROJECT_REPO = "gke-agentic/kube-agents-evals-2-project"
PLANTED_PROJECT_TEXT = "---\nid: PLN-2026-901\nmanaged-by: kube-agents-bench\n---\n"
FOREIGN_PROJECT_TEXT = "---\nid: PLN-2026-901\n---\nA human's plan.\n"


class ContentsOnlyGitHub:
    """The project repository as a contents: write token reaches it: the
    repository lookup and its contents, and nothing else (a pull or branch
    read is a 403, as GitHub answers a token without that permission)."""

    def __init__(self, files=None, default="main", refuse_delete=()):
        self.files = dict(files or {})
        self.default = default
        self.refuse_delete = set(refuse_delete)
        self.calls = []

    def __call__(self, method, path, token, body=None):
        self.calls.append((method, path, body))
        assert token == "tok"
        if not path.startswith(f"/repos/{PROJECT_REPO}"):
            raise AssertionError(f"a call outside the project repository: {method} {path}")
        if method == "GET" and path == f"/repos/{PROJECT_REPO}":
            return {"default_branch": self.default}
        if path.startswith(f"/repos/{PROJECT_REPO}/contents/"):
            file_path = urllib.parse.unquote(path.split("/contents/", 1)[1].split("?", 1)[0])
            if method == "GET":
                assert path.endswith(f"?ref={self.default}"), path
                if file_path not in self.files:
                    raise _http_error(404)
                text = self.files[file_path]
                return {"path": file_path, "sha": f"sha-{len(text)}", "content": base64.b64encode(text.encode()).decode()}
            if method == "DELETE":
                if file_path in self.refuse_delete:
                    raise _http_error(409)
                assert body["sha"] == f"sha-{len(self.files[file_path])}" and body["branch"] == self.default, body
                del self.files[file_path]
                return {}
        raise _http_error(403)


def run_project_main(github, *args, repo=PROJECT_REPO):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, {helper.TOKEN_ENV: "tok"}), mock.patch.object(helper.ledgers, "api", github), \
            mock.patch.object(helper, "pause", lambda s: None), redirect_stdout(out), redirect_stderr(err):
        rc = helper.main(["--role", "project", "--repo", repo, "--project", PROJECT, "--build", BUILD, *args])
    return rc, out.getvalue(), err.getvalue()


class ProjectRepoResetTest(unittest.TestCase):
    def test_the_planted_project_files_are_pinned(self):
        # Literal: the plan and its two quiet-for lessons, as the planner
        # fixture's plan cases will plant them (its PROJECT_PATHS, which
        # arrive with that change; whichever lands second compares the two).
        self.assertEqual(
            helper.PROJECT_PLANTED_FILES,
            ("knowledge/plan/PLN-2026-901.md", "knowledge/lesson/LES-2026-904.md", "knowledge/lesson/LES-2026-905.md"),
        )
        self.assertFalse(set(helper.PROJECT_PLANTED_FILES) & set(helper.PLANTED_STACK_FILES))

    def test_labelled_files_go_and_everything_else_stays(self):
        planted = {path: PLANTED_PROJECT_TEXT for path in helper.PROJECT_PLANTED_FILES}
        github = ContentsOnlyGitHub(files={**planted, "knowledge/plan/PLN-2026-001.md": PLANTED_PROJECT_TEXT, "planner.yaml": "x: 1\n"})
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "project-lease.json"
            rc, out, err = run_project_main(github, "--scope", "lease", "--record", str(path))
            record = json.loads(path.read_text())
        self.assertEqual(rc, 0, err)
        self.assertEqual(sorted(github.files), ["knowledge/plan/PLN-2026-001.md", "planner.yaml"])
        self.assertEqual(record["stack_files_deleted"], list(helper.PROJECT_PLANTED_FILES))
        self.assertEqual((record["role"], record["repo"], record["clean"]), ("project", PROJECT_REPO, True))
        self.assertIn("deleted 3 stack file(s)", out)

    def test_only_the_repository_lookup_and_the_planted_paths_are_called(self):
        github = ContentsOnlyGitHub()
        rc, _, err = run_project_main(github)
        self.assertEqual(rc, 0, err)
        reads = [f"/repos/{PROJECT_REPO}/contents/{path}?ref=main" for path in helper.PROJECT_PLANTED_FILES]
        self.assertEqual([path for _, path, _ in github.calls], [f"/repos/{PROJECT_REPO}", *reads, *reads])
        self.assertEqual(err, "")

    def test_a_file_without_the_label_stays_and_is_clean(self):
        plan = helper.PROJECT_PLANTED_FILES[0]
        github = ContentsOnlyGitHub(files={plan: FOREIGN_PROJECT_TEXT})
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "r.json"
            rc, _, _ = run_project_main(github, "--record", str(path))
            record = json.loads(path.read_text())
        self.assertEqual(rc, 0)
        self.assertIn(plan, github.files)
        self.assertEqual(record["stack_files_kept"], [plan])
        self.assertEqual([m for m, _, _ in github.calls if m == "DELETE"], [])

    def test_a_refused_delete_is_not_clean(self):
        plan = helper.PROJECT_PLANTED_FILES[0]
        github = ContentsOnlyGitHub(files={plan: PLANTED_PROJECT_TEXT}, refuse_delete={plan})
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "r.json"
            rc, _, err = run_project_main(github, "--record", str(path))
            record = json.loads(path.read_text())
        self.assertEqual(rc, 1)
        self.assertEqual(record["stack_files_undeleted"], [plan])
        self.assertFalse(record["clean"])
        self.assertIn("was not deleted", err)

    def test_dry_run_deletes_nothing(self):
        plan = helper.PROJECT_PLANTED_FILES[0]
        github = ContentsOnlyGitHub(files={plan: PLANTED_PROJECT_TEXT})
        rc, out, _ = run_project_main(github, "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn(plan, github.files)
        self.assertIn("would delete 1 stack file(s)", out)

    def test_any_repository_but_the_leased_projects_project_repository_is_refused(self):
        for repo in (REPO, "gke-agentic/kube-agents-evals-3-project", "other-org/kube-agents-evals-2-project", "kube-agents-evals-2-project"):
            with self.subTest(repo=repo):
                github = ContentsOnlyGitHub()
                rc, _, err = run_project_main(github, repo=repo)
                self.assertEqual(rc, 2)
                self.assertEqual(github.calls, [], "refused before any call")
                self.assertRegex(err, r"^ERROR: .*(refusing to touch it|is not an owner/name repository)")

    def test_the_project_role_is_github_only_and_takes_no_cluster(self):
        for extra in (["--forge", "gitlab"], ["--kcc-cluster", "evalfleet-a"]):
            with self.subTest(extra=extra), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                helper.main(["--role", "project", "--repo", PROJECT_REPO, "--project", PROJECT, "--build", BUILD, *extra])

    def test_the_gitops_role_is_the_default_and_unchanged(self):
        github = FakeGitHub(pulls=[pull(1)], branches=["fix-payments-api-oom"])
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {helper.TOKEN_ENV: "tok"}), mock.patch.object(helper.ledgers, "api", github), \
                mock.patch.object(helper, "pause", lambda s: None), redirect_stdout(out), redirect_stderr(err), \
                tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "r.json"
            rc = helper.main(["--repo", REPO, "--project", PROJECT, "--build", BUILD, "--record", str(path)])
            record = json.loads(path.read_text())
        self.assertEqual(rc, 0, err.getvalue())
        self.assertEqual((record["role"], record["closed"]), ("gitops", [1]))
        contents = {urllib.parse.unquote(p.split("/contents/", 1)[1].split("?", 1)[0]) for _, p, _ in github.calls if "/contents/" in p}
        self.assertFalse(contents & set(helper.PROJECT_PLANTED_FILES), "the GitOps reset never reads the project files")


class ProjectRepoResetStepTest(unittest.TestCase):
    """reset_project_repo with the mint and the helper stubbed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        (self.dir / "ci_reset_agent_pulls.py").write_text(STUB_HELPER)
        self.body_file = self.dir / "mint-body"

    def run_step(self, label, key_file="/etc/ledger-app-key/key.pem", project_repo=PROJECT_REPO, mint_rc=None, helper_rc=0):
        mint = "\n".join(
            [
                "_ledger_token_mint() {",
                f'  printf "%s" "${{LEDGER_MINT_BODY:-}}" > "{self.body_file}"',
                (f"  return {mint_rc}" if mint_rc is not None else '  echo "tok-write 2026-10-01T23:00:00Z"'),
                "}",
                "sleep() { :; }",
            ]
        )
        body = "\n".join(
            [
                lifted_line(r"^LEDGER_MINT_RETRYABLE=\d+$"),
                lifted_line(r"^LEDGER_RESET_MINT_ATTEMPTS=\d+$"),
                lifted_line(r"^LEDGER_RESET_MINT_RETRY_DELAY=\d+$"),
                lifted_line(r"^PROJECT_REPO_WRITE_PERMISSIONS=.*$"),
                f'EVAL_LEDGER_APP_ID=4739812; EVAL_LEDGER_APP_KEY_FILE="{key_file}"',
                'EVAL_FORGE_KIND="github"',
                f'EVAL_LEDGER_REPO="{REPO}"; EVAL_PROJECT_REPO="{project_repo}"; PROJECT_ID="{PROJECT}"; BUILD_ID={BUILD}',
                f'SCRIPT_DIR="{self.dir}"; ARTIFACT_DIR="{self.dir}/artifacts"',
                mint,
                lifted("ledger_reset_token"),
                lifted("forge_write_token"),
                lifted("reset_project_repo"),
                f'reset_project_repo "{label}"',
                'echo "RC=$?"',
            ]
        )
        return run_bash(body, {"HELPER_RC": str(helper_rc)})

    def test_the_mint_is_the_project_repository_and_contents_write_alone(self):
        result = self.run_step("lease")
        self.assertIn("RC=0", result.stdout, result.stderr)
        self.assertEqual(
            json.loads(self.body_file.read_text()),
            {"repositories": ["kube-agents-evals-2-project"], "permissions": {"contents": "write"}},
        )

    def test_the_helper_is_told_the_project_role_and_never_the_token(self):
        result = self.run_step("lease")
        argv = json.loads(re.search(r"HELPER argv=(.*)", result.stdout).group(1))
        self.assertEqual(
            argv,
            ["--role", "project", "--repo", PROJECT_REPO, "--project", PROJECT, "--build", BUILD, "--scope", "lease",
             "--record", f"{self.dir}/artifacts/agent-pulls-reset/project-lease.json"],
        )
        self.assertNotIn("tok-write", " ".join(argv))
        self.assertIn("HELPER token=tok-write", result.stdout)

    def test_no_project_repository_or_no_key_skips_out_loud(self):
        for kwargs, needle in (({"project_repo": ""}, "has no project repository"), ({"key_file": ""}, "EVAL_LEDGER_APP_KEY_FILE is unset")):
            with self.subTest(**kwargs):
                result = self.run_step("lease", **kwargs)
                self.assertIn(needle, result.stdout)
                self.assertNotIn("HELPER", result.stdout)
                self.assertFalse(self.body_file.exists())
                self.assertIn("RC=0", result.stdout)

    def test_a_refused_mint_or_a_helper_failure_warns_and_returns_one(self):
        result = self.run_step("lease", mint_rc=1)
        self.assertIn("does not hold that repository", result.stderr)
        self.assertNotIn("HELPER", result.stdout)
        self.assertIn("RC=1", result.stdout)
        result = self.run_step("lease", helper_rc=1)
        self.assertIn("the helper exited 1", result.stderr)
        self.assertIn("RC=1", result.stdout)

    def test_the_lease_time_call_follows_the_pulls_reset_and_never_stops_the_run(self):
        src = SCRIPT.read_text(encoding="utf-8")
        # After the GitLab probe, which pins its own place right after the pulls reset.
        self.assertRegex(src, r'(?m)^reset_agent_pulls "lease" \|\| echo "WARNING[^\n]*\nprobe_gitlab_ledger_path "lease" \|\| exit 1\nreset_project_repo "lease" \|\| echo "WARNING')
