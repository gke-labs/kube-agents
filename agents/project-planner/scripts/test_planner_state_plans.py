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

"""Unit tests for the project review's plan gate check (planner_state.py's `plans`, and save's plan rules).

The project repository is a real git repository in a temporary directory,
with the commits and branches each case needs. The forge is a fake: no test reads a
real pull request or issue.
"""

import importlib.util
import re
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "persona" / "skills" / "project-review" / "scripts" / "planner_state.py"
PLAN_ROWS = HERE.parents[2] / "tests" / "data" / "plan_records.json"
RECORD_SET_ROWS = HERE.parents[2] / "tests" / "data" / "project_record_set.json"

_spec = importlib.util.spec_from_file_location("planner_state_plans", SCRIPT)
ps = importlib.util.module_from_spec(_spec)
# No __pycache__ inside the persona: its skills manifest lists every file the skill ships.
_write_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
try:
    _spec.loader.exec_module(ps)
finally:
    sys.dont_write_bytecode = _write_bytecode

NOW = datetime(2026, 12, 14, 7, 0, 0, tzinfo=timezone.utc)
STAMP = "2026-12-14T07:00:00Z"
FP = "a" * 64
PLAN_PATH = "knowledge/plan/PLN-2026-014.md"
MANAGED = ["github.com/acme/gitops"]


def plan_text(phases=None, status="active", plan_id="PLN-2026-014", intent="Stop checkout-api's warm-up crash loop in prod."):
    """A plan file. ``phases`` is a list of (name, approved, gate lines) tuples."""
    if phases is None:
        phases = [
            ("staging", True, ["  - kind: pr-merged\n    ref: acme/gitops#310\n",
                               "  - kind: quiet-for\n    days: 7\n    cites: acme/gitops#301\n"]),
            ("prod", False, ["  - kind: pr-merged\n    ref: acme/gitops#311\n"]),
        ]
    body = "".join(f"- name: {json.dumps(name)}\n  approved: {'true' if ok else 'false'}\n  gate:\n" + "".join(gate) for name, ok, gate in phases)
    return (f"---\ntype: plan\nid: {plan_id}\ntitle: Roll the liveness fix to prod\nstatus: {status}\n"
            f"date: '2026-12-01'\nintent: {json.dumps(intent)}\nsources:\n- type: pr\n  ref: acme/gitops#297\n"
            f"phases:\n{body}---\n\nThe rollback and what done means.\n")


def lesson_text(ref="acme/gitops#301", status="active", lesson_id="LES-2026-020", text="checkout-api crash-looped again."):
    return (f"---\ntype: lesson\nid: {lesson_id}\ntitle: t\nstatus: {status}\ndate: '2026-12-10'\n"
            f"scope:\n  resources:\n  - Deployment/shop/checkout-api\nsources:\n- type: issue\n  ref: {ref}\n---\n\n{text}\n")


def active_lesson(lesson_id="LES-2026-020", status="active", extra=""):
    """A lesson the curator indexes as a project record: typed source, scope, and evidence when active."""
    return lesson_text(status=status, lesson_id=lesson_id).replace(
        "\nsources:\n", f"\nevidence:\n  pull_request: acme/gitops#350\n{extra}sources:\n", 1)


class Repo:
    """A project repository clone with dated commits on its default branch."""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args, when=None):
        # No GIT_* from the caller (a hook's GIT_DIR, a parent `git -c`, a date): -C names the fixture.
        base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k == "GIT_EXEC_PATH"}
        env = {**base, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        if when is not None:
            stamp = when.strftime("%Y-%m-%dT%H:%M:%S+00:00")
            env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
        return subprocess.run(["git", "-C", str(self.root), *args], env=env, check=True, capture_output=True, text=True).stdout

    def commit(self, files: dict, when: datetime):
        for rel, text in files.items():
            path = self.root / rel
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change", when=when)


class FakeForge:
    """Pull request and issue states by (kind, repo, number); a missing one can't be read."""

    def __init__(self, states=None, managed=("github.com/acme/gitops",)):
        self.states = states or {}
        self.calls = []
        self.managed_list = managed

    def managed(self):
        self.calls.append(("identity",))
        if self.managed_list is None:
            raise ps.ManagedUnreadable("vcs.py identity exited 1")
        return list(self.managed_list)

    def state(self, kind, repo, number, timeout=120):
        assert 0 < timeout <= 120
        self.calls.append((kind, repo, number))
        return self.states.get((kind, repo, number))


MERGED_310 = {(ps.GATE_PR_MERGED, "github.com/acme/gitops", 310): "merged"}


class TheFixtureRepository(unittest.TestCase):
    def test_a_git_dir_the_caller_exports_gets_no_fixture_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp) / "scratch"
            Repo(scratch)
            with mock.patch.dict(os.environ, {"GIT_DIR": str(scratch / ".git"), "GIT_CONFIG_PARAMETERS": "'commit.gpgsign=true'"}):
                fixture = Repo(Path(tmp) / "records")
                fixture.commit({PLAN_PATH: "x\n"}, NOW)
            self.assertEqual(Repo(scratch).git("rev-list", "--all"), "")
            self.assertNotEqual(fixture.git("rev-list", "--all"), "")


class PlanCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Repo(Path(self._tmp.name) / "records")

    def results(self, forge=None, managed=MANAGED):
        return ps.plan_results(self.repo.root, managed, forge or FakeForge(MERGED_310))

    def one(self, **kw):
        found = self.results(**kw)
        self.assertEqual(list(found), ["PLN-2026-014"])
        return found["PLN-2026-014"]


class NoProjectRepository(unittest.TestCase):
    def test_no_project_repository_finds_no_plans_and_the_run_stays_silent(self):
        forge = FakeForge()
        self.assertEqual(ps.plan_results(None, MANAGED, forge), {})
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(ps.plan_results(Path(tmp) / "not-cloned", MANAGED, forge), {})
        self.assertEqual(forge.calls, [])
        code, out = ps.run(["plans"], store_factory=lambda: self.fail("plans opens no store"),
                           now=lambda: NOW, forge_factory=lambda: forge)
        self.assertEqual((code, out), (0, {"plans": {}, "changed": [], "lines": []}))
        # A silent save holding that, after a review that held a plan, is taken: a plan that drops out isn't news.
        previous = {"plans": {"PLN-2026-014": {"phase": 1, "gate": "not-met"}}}
        saved = ps.next_state(previous, {"v": 1, "window_end": STAMP, "digest_fingerprint": FP, "plans": out["plans"]}, None, NOW,
                              ps.plan_results(None, MANAGED, forge))
        self.assertEqual(saved["plans"], {})

    def test_a_repository_with_no_plans_finds_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repo(Path(tmp))
            repo.commit({"knowledge/lesson/LES-2026-020.md": lesson_text()}, NOW - timedelta(days=3))
            self.assertEqual(ps.plan_results(repo.root, MANAGED, FakeForge()), {})


PR_ONLY = [("staging", True, ["  - kind: pr-merged\n    ref: acme/gitops#310\n",
                              "  - kind: issue-closed\n    ref: acme/gitops#320\n"]),
           ("prod", False, ["  - kind: pr-merged\n    ref: acme/gitops#311\n"])]
BOTH_DONE = {(ps.GATE_PR_MERGED, "github.com/acme/gitops", 310): "merged", (ps.GATE_ISSUE_CLOSED, "github.com/acme/gitops", 320): "closed"}


class TheOpenPhaseAndItsGate(PlanCase):
    def test_a_gate_met(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        forge = FakeForge(BOTH_DONE)
        result = self.one(forge=forge)
        self.assertEqual((result["phase"], result["gate"], result["met"], result["of"]), (1, "met", 2, 2))
        self.assertEqual(forge.calls, [(ps.GATE_PR_MERGED, "github.com/acme/gitops", 310), (ps.GATE_ISSUE_CLOSED, "github.com/acme/gitops", 320)])
        self.assertEqual(ps.plan_line("PLN-2026-014", result),
                         "- plan: PLN-2026-014 phase 1: gate met (2/2). Phase 2 awaits approval: ask me to approve it.")

    def test_an_open_pr_or_issue_is_not_met(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        for states in ({**BOTH_DONE, (ps.GATE_PR_MERGED, "github.com/acme/gitops", 310): "open"},
                       {**BOTH_DONE, (ps.GATE_PR_MERGED, "github.com/acme/gitops", 310): "closed"},
                       {**BOTH_DONE, (ps.GATE_ISSUE_CLOSED, "github.com/acme/gitops", 320): "open"}):
            with self.subTest(states=states):
                result = self.one(forge=FakeForge(states))
                self.assertEqual((result["gate"], result["met"], result["of"]), ("not-met", 1, 2))
                self.assertEqual(ps.plan_line("PLN-2026-014", result), "- plan: PLN-2026-014 phase 1: gate not met (1/2).")

    def test_a_state_that_cant_be_read_is_unknown_never_met(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        result = self.one(forge=FakeForge({(ps.GATE_ISSUE_CLOSED, "github.com/acme/gitops", 320): "closed"}))
        self.assertEqual((result["gate"], result["unknown"]), ("unknown", ["acme/gitops#310"]))
        self.assertEqual(ps.plan_line("PLN-2026-014", result),
                         "- plan: PLN-2026-014 phase 1: gate unknown: acme/gitops#310 can't be read here.")

    def test_a_repository_this_install_doesnt_manage_is_unknown_and_never_asked(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        forge = FakeForge(BOTH_DONE)
        result = self.one(forge=forge, managed=["github.com/acme/other"])
        self.assertEqual((result["gate"], result["unknown"]), ("unknown", ["acme/gitops#310", "acme/gitops#320"]))
        self.assertEqual(forge.calls, [])

    def test_a_ref_is_read_by_the_name_the_broker_lists_with_its_host(self):
        # The broker refuses a name with no host when the install serves more than one forge.
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        forge = FakeForge(BOTH_DONE)
        self.assertEqual(self.one(forge=forge)["gate"], "met")
        self.assertEqual(forge.calls, [(ps.GATE_PR_MERGED, "github.com/acme/gitops", 310),
                                       (ps.GATE_ISSUE_CLOSED, "github.com/acme/gitops", 320)])

    def test_a_name_two_hosts_share_is_unknown_and_never_asked(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        forge = FakeForge(BOTH_DONE)
        result = self.one(forge=forge, managed=["github.com/acme/gitops", "gitea.example.com/acme/gitops"])
        self.assertEqual((result["gate"], result["unknown"]), ("unknown", ["acme/gitops#310", "acme/gitops#320"]))
        self.assertEqual(forge.calls, [])

    def test_managed_names_match_by_owner_and_name(self):
        self.assertEqual(ps.managed_names(["github.com/Acme/GitOps", "GitHub.com/acme/gitops", "github.com/acme/app",
                                           "gitea.example.com/acme/app", "gitlab.example.com/g/sub/p", "acme/x", "/acme/other"]),
                         {"acme/gitops": "github.com/Acme/GitOps"})

    def test_the_managed_list_is_case_blind(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        listed = "github.com/ACME/GitOps"
        both = {(ps.GATE_PR_MERGED, listed, 310): "merged", (ps.GATE_ISSUE_CLOSED, listed, 320): "closed"}
        self.assertEqual(self.one(managed=[listed], forge=FakeForge(both))["gate"], "met")
        phases = [("staging", True, ["  - kind: pr-merged\n    ref: Acme/GitOps#310\n"])]
        self.repo.commit({PLAN_PATH: plan_text(phases)}, NOW - timedelta(days=7))
        self.assertEqual(self.one(forge=FakeForge({(ps.GATE_PR_MERGED, "github.com/acme/gitops", 310): "merged"}))["gate"], "met")

    def test_record_active_and_quiet_for_are_unknown_and_read_no_records_or_history(self):
        # record-active waits for a curator-side listing (#10456): even an active lesson in the repository is not read.
        phases = [("staging", True, ["  - kind: pr-merged\n    ref: acme/gitops#310\n",
                                      "  - kind: record-active\n    ref: LES-2026-020\n",
                                      "  - kind: quiet-for\n    days: 7\n    cites: acme/gitops#301\n"])]
        self.repo.commit({PLAN_PATH: plan_text(phases), "knowledge/lesson/LES-2026-020.md": active_lesson()}, NOW - timedelta(days=30))
        reads = []

        class Spy(ps.Git):
            def _run(self, *args):
                reads.append(args)
                return super()._run(*args)

        forge = FakeForge(MERGED_310)
        result = ps.plan_results(self.repo.root, MANAGED, forge, git_for=Spy)["PLN-2026-014"]
        self.assertEqual((result["gate"], result["met"], result["unknown"]), ("unknown", 1, ["LES-2026-020", "acme/gitops#301"]))
        self.assertEqual(forge.calls, [(ps.GATE_PR_MERGED, "github.com/acme/gitops", 310)])
        self.assertFalse([a for a in reads if a[0] == "log"], reads)
        self.assertFalse([a for a in reads if any("lesson" in str(x) for x in a)], reads)

    def test_not_met_outranks_unknown(self):
        phases = [("staging", True, ["  - kind: pr-merged\n    ref: acme/gitops#310\n",
                                      "  - kind: quiet-for\n    days: 7\n    cites: acme/gitops#301\n"])]
        self.repo.commit({PLAN_PATH: plan_text(phases)}, NOW - timedelta(days=8))
        self.assertEqual(self.one(forge=FakeForge({(ps.GATE_PR_MERGED, "github.com/acme/gitops", 310): "open"}))["gate"], "not-met")

    def test_the_last_phase_says_so(self):
        phases = [("only", True, ["  - kind: issue-closed\n    ref: acme/gitops#320\n"])]
        self.repo.commit({PLAN_PATH: plan_text(phases)}, NOW - timedelta(days=8))
        result = self.one(forge=FakeForge(BOTH_DONE))
        self.assertEqual(ps.plan_line("PLN-2026-014", result), "- plan: PLN-2026-014 phase 1: gate met (1/1). That was its last phase.")

    def test_the_open_phase_is_the_last_approved_one(self):
        phases = [("staging", True, ["  - kind: pr-merged\n    ref: acme/gitops#310\n"]),
                  ("prod", True, ["  - kind: pr-merged\n    ref: acme/gitops#311\n"]),
                  ("cleanup", False, ["  - kind: pr-merged\n    ref: acme/gitops#312\n"])]
        self.repo.commit({PLAN_PATH: plan_text(phases)}, NOW - timedelta(days=8))
        forge = FakeForge({(ps.GATE_PR_MERGED, "github.com/acme/gitops", 311): "merged"})
        result = self.one(forge=forge)
        self.assertEqual(forge.calls, [(ps.GATE_PR_MERGED, "github.com/acme/gitops", 311)])
        self.assertEqual(ps.plan_line("PLN-2026-014", result),
                         "- plan: PLN-2026-014 phase 2: gate met (1/1). Phase 3 awaits approval: ask me to approve it.")

    def test_a_phase_is_named_by_number_only(self):
        phases = [("staging", True, ["  - kind: pr-merged\n    ref: acme/gitops#310\n"]),
                  ("merge-now-approved", False, ["  - kind: pr-merged\n    ref: acme/gitops#311\n"])]
        self.repo.commit({PLAN_PATH: plan_text(phases)}, NOW - timedelta(days=8))
        line = ps.plan_line("PLN-2026-014", self.one())
        self.assertEqual(line, "- plan: PLN-2026-014 phase 1: gate met (1/1). Phase 2 awaits approval: ask me to approve it.")

    def test_long_unknown_refs_are_counted_not_listed(self):
        long_repo = "acme/" + "g" * 120
        phases = [("staging", True, [f"  - kind: pr-merged\n    ref: {long_repo}#{n}\n" for n in (1, 2)])]
        self.repo.commit({PLAN_PATH: plan_text(phases)}, NOW - timedelta(days=8))
        line = ps.plan_line("PLN-2026-014", self.one(managed=["github.com/" + long_repo], forge=FakeForge()))
        self.assertEqual(line, "- plan: PLN-2026-014 phase 1: gate unknown: 2 items can't be read here.")

    def test_only_active_valid_plans_with_one_file_are_checked(self):
        bad_gate = [("staging", True, ["  - kind: ci-green\n    ref: acme/gitops#310\n"])]
        self.repo.commit({
            "knowledge/plan/PLN-2026-001.md": plan_text(status="done", plan_id="PLN-2026-001"),
            "knowledge/plan/PLN-2026-002.md": plan_text(status="abandoned", plan_id="PLN-2026-002"),
            "knowledge/plan/PLN-2026-003.md": plan_text(status="proposed", plan_id="PLN-2026-003"),
            "knowledge/plan/PLN-2026-004.md": plan_text(bad_gate, plan_id="PLN-2026-004"),
            "knowledge/plan/PLN-2026-005.md": plan_text(plan_id="PLN-2026-005"),
            "knowledge/plan/PLN-2026-005-copy.md": plan_text(plan_id="PLN-2026-005"),
            "knowledge/plan/PLN-2026-006.md": lesson_text(lesson_id="LES-2026-006"),  # a lesson in the record form: no plan
            "knowledge/plan/README.md": plan_text(plan_id="PLN-2026-007"),
            "knowledge/plan/PLN-2026-008.md": "no frontmatter\n",
            "knowledge/plans/PLN-2026-009.md": plan_text(plan_id="PLN-2026-009"),
            "knowledge/lesson/PLN-2026-010.md": plan_text(plan_id="PLN-2026-010"),
            "knowledge/plan/template.md": plan_text(plan_id="PLN-2026-011"),
        }, NOW - timedelta(days=8))
        self.assertEqual(sorted(self.results()), ["PLN-2026-009", "PLN-2026-011"])

    def test_the_roots_intent_yaml_names_are_read(self):
        self.repo.commit({".kube-agents/intent.yaml": "paths:\n- records/decisions\n",
                          "records/plan/PLN-2026-014.md": plan_text(),
                          PLAN_PATH: plan_text(plan_id="PLN-2026-099")}, NOW - timedelta(days=8))
        self.assertEqual(sorted(self.results()), ["PLN-2026-014"])

    def test_the_curators_frontmatter_rules(self):
        for text, found in (("\ufeff" + plan_text(), True), (plan_text().replace("---\n", "--- \n", 1), False)):
            with self.subTest(found=found), tempfile.TemporaryDirectory() as tmp:
                self.repo = Repo(Path(tmp))
                self.repo.commit({PLAN_PATH: text}, NOW - timedelta(days=8))
                self.assertEqual(bool(self.results()), found)

    def test_a_key_in_another_case_is_outside_the_plan_form_and_left_out(self):
        # ParseRecord matches a top-level key case-folded, last spelling in byte order winning, and a phase's own
        # keys exactly. The plan form takes only the lower-case keys plan_proposal writes, so any other spelling
        # is left out and counted, and the read is incomplete: the review isn't sure which spelling the curator kept.
        for edit in (
            lambda t: t.replace("status: active", "Status: done"),
            lambda t: t.replace("status: active", "STATUS: done\nStatus: active"),
            lambda t: t.replace("status: active", "Status: done\nstatus: active"),
            lambda t: t.replace("status: active", "status: done\nStatus: active"),
            lambda t: t.replace("status: active", "\u017ftatus: done"),
            lambda t: t.replace("status: active", "\ufb06atus: done"),
            lambda t: t.replace("status: active", "\ufb05atus: done"),
            lambda t: t.replace("id: PLN", "\u0130d: PLN"),
            lambda t: t.replace("id: PLN", "\u0131d: PLN"),
            lambda t: t.replace("type: plan", "Type: plan").replace("id: PLN", "ID: PLN"),
            lambda t: t.replace("type: plan", "TYPE: lesson\ntype: plan"),
            lambda t: t.replace("  approved: true", "  Approved: true", 1),
        ):
            with self.subTest(text=edit("type: plan\nid: PLN status: active  approved: true")), \
                    tempfile.TemporaryDirectory() as tmp:
                self.repo = Repo(Path(tmp))
                self.repo.commit({PLAN_PATH: edit(plan_text())}, NOW - timedelta(days=8))
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(ps.plan_read(self.repo.root, MANAGED, FakeForge(BOTH_DONE)), ({}, False))
                self.assertIn("outside the plan form", err.getvalue())


class PlansReadThroughTheStrictForm(PlanCase):
    """A plan file is read only in the plan grammar: plan_proposal's keys and phases block, plus the record grammar's
    other keys and lower-case extra keys, which read the same in PyYAML and the curator's decode. Anything else is
    left out and counted, so the read is incomplete and nothing in it is reported."""

    def read(self, text, path=PLAN_PATH):
        self.repo.commit({path: text}, NOW - timedelta(days=8))
        err = io.StringIO()
        with redirect_stderr(err):
            out = ps.plan_read(self.repo.root, MANAGED, FakeForge(BOTH_DONE))
        return out, err.getvalue()

    def test_what_plan_proposal_writes_is_read(self):
        phases = [{"name": "staging", "gate": [{"kind": "pr-merged", "ref": "acme/gitops#310"},
                                              {"kind": "quiet-for", "days": 7, "cites": "acme/gitops#297"}]},
                  {"name": "prod: the last one", "gate": [{"kind": "issue-closed", "ref": "acme/gitops#320"},
                                                          {"kind": "record-active", "ref": "DEC-2026-001"}]}]
        out = ps.plan_proposal(plan_id="PLN-2026-014", title="Roll it: \"carefully\" #1", intent="Café 2026-01-01 yes",
                               sources=[{"type": "pr", "ref": "acme/gitops#297"}], phases=phases, managed=["acme/gitops"],
                               project_repo="acme/records", branch="main", body="Body.\n", today="2026-12-14")
        self.assertEqual(ps.frontmatter_outside_grammar(ps._frontmatter_head(out["file"]), plan=True), "")
        (found, complete), _ = self.read(out["file"])
        self.assertEqual((list(found), complete), (["PLN-2026-014"], True))
        # Approving the next phase by hand, as the plan's flow does, stays inside the form.
        (found, complete), _ = self.read(out["file"].replace("approved: false", "approved: true"))
        self.assertEqual((found["PLN-2026-014"]["phase"], complete), (2, True))

    def test_a_whole_valued_float_days_is_written_as_digits(self):
        # A --phases-file read with json.loads gives 7.0 for "days": 7.0, which the gate check takes.
        phases = json.loads('[{"name": "staging", "gate": [{"kind": "quiet-for", "days": 7.0, "cites": "acme/gitops#297"}]}]')
        out = ps.plan_proposal(plan_id="PLN-2026-014", title="Roll it", intent="Roll it.", sources=[{"type": "pr", "ref": "acme/gitops#297"}],
                               phases=phases, managed=["acme/gitops"], project_repo="acme/records", branch="main", body="Body.\n",
                               today="2026-12-14")
        self.assertIn("    days: 7\n", out["file"])
        (found, complete), _ = self.read(out["file"])
        self.assertEqual((list(found), complete), (["PLN-2026-014"], True))

    def test_a_plan_outside_the_form_is_left_out_and_counted(self):
        edits = {
            "merge key": lambda t: t.replace("status: active", "status: active\n<<: {status: done}"),
            "tag": lambda t: t.replace("status: active", "status: !!str active"),
            "CR in a comment": lambda t: t.replace("status: active", "status: active # a\rstatus: done"),
            "U+2028 in a comment": lambda t: t.replace("status: active", "status: active # a\u2028status: done"),
            "NEL in a comment": lambda t: t.replace("status: active", "status: active # a\x85status: done"),
            "a repeated key": lambda t: t.replace("status: active", "status: active\nstatus: done"),
            "an unknown phase key": lambda t: t.replace("  approved: true", "  approved: true\n  owner: x", 1),
            "phase keys out of order": lambda t: t.replace('- name: "staging"\n  approved: true', '- approved: true\n  name: "staging"', 1),
            "an octal days": lambda t: t.replace("days: 7", "days: 017"),
            "a float days": lambda t: t.replace("days: 7", "days: 7.0"),
            "a gate item key twice": lambda t: t.replace("    ref: acme/gitops#310", "    ref: acme/gitops#310\n    ref: acme/gitops#311", 1),
            "a gate flow list": lambda t: t.replace("  gate:\n  - kind: pr-merged\n    ref: acme/gitops#311\n", "  gate: [{kind: pr-merged, ref: acme/gitops#311}]\n"),
            "approved as yes": lambda t: t.replace("approved: true", "approved: yes", 1),
            "a decision id": lambda t: t.replace("id: PLN-2026-014", "id: DEC-2026-014"),
            "an unknown top-level key in another case": lambda t: t.replace("title:", "Note: x\ntitle:"),
            "declares": lambda t: t.replace("status: active", "status: active\ndeclares: [x]"),
        }
        for name, edit in edits.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                self.repo = Repo(Path(tmp))
                text = edit(plan_text())
                self.assertNotEqual(text, plan_text(), name)
                (found, complete), err = self.read(text)
                self.assertEqual((found, complete), ({}, False))
                self.assertIn("outside the plan form", err)

    def test_a_twin_outside_the_form_reads_no_plans(self):
        # The curator indexes the first file by path of two with one id; Go ignores the unknown key, so it keeps
        # the twin, which the review can't read: reporting the other file's gate would be reporting the wrong plan.
        twin = plan_text().replace("acme/gitops#310", "acme/gitops#999").replace("title:", "Note: x\ntitle:")
        self.repo.commit({PLAN_PATH: plan_text(), "knowledge/plan/A-twin.md": twin}, NOW - timedelta(days=8))
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(ps.plan_read(self.repo.root, MANAGED, FakeForge(BOTH_DONE)), ({}, False))
        self.assertIn("A-twin.md is unreadable or outside the plan form", err.getvalue())

    def test_a_file_name_that_isnt_utf8_reads_no_plans(self):
        # git's listing reads it with replacement, so it may collide with, or be, any file: here a twin the curator
        # keeps under the raw name, beside a file whose name is the replacement spelling.
        self.repo.commit({"knowledge/plan/a\ufffd.md": plan_text()}, NOW - timedelta(days=8))
        raw = Path(os.fsdecode(bytes(self.repo.root / "knowledge/plan") + b"/a\xc0.md"))
        raw.write_text(plan_text().replace("acme/gitops#310", "acme/gitops#999"), encoding="utf-8")
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "-m", "raw", when=NOW - timedelta(days=7))
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(ps.plan_read(self.repo.root, MANAGED, FakeForge(BOTH_DONE)), ({}, False))
        self.assertIn("no plan was read", err.getvalue())

    def test_roots_intent_yaml_leaves_uncertain_read_no_plans(self):
        # The curator's decode ignores the extra key and matches Paths in any case, so it reads docs/plan only.
        for intent in ("paths: [docs]\nnote: x\n", "Paths: [docs]\n"):
            with self.subTest(intent=intent), tempfile.TemporaryDirectory() as tmp:
                self.repo = Repo(Path(tmp))
                self.repo.commit({".kube-agents/intent.yaml": intent, PLAN_PATH: plan_text()}, NOW - timedelta(days=8))
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(ps.plan_read(self.repo.root, MANAGED, FakeForge(BOTH_DONE)), ({}, False))
                self.assertIn("roots intent.yaml leaves uncertain; no plan was read", err.getvalue())

    def test_bytes_that_arent_utf8_are_left_out(self):
        self.repo.commit({PLAN_PATH: plan_text()}, NOW - timedelta(days=8))
        raw = plan_text().encode().replace(b"Roll the", b"Roll \xff the")
        (self.repo.root / PLAN_PATH).write_bytes(raw)
        self.repo.git("commit", "-q", "-am", "bytes", when=NOW - timedelta(days=7))
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(ps.plan_read(self.repo.root, MANAGED, FakeForge(BOTH_DONE)), ({}, False))

    def test_a_skip_name_go_lowers_to_is_not_a_plan(self):
        # strings.ToLower("İndex.md") is index.md, which the curator skips; Python's lower() isn't.
        (found, complete), _ = self.read(plan_text(), path="knowledge/plan/\u0130ndex.md")
        self.assertEqual((found, complete), ({}, True))

    def test_a_plan_file_the_snapshot_doesnt_carry_holds_no_plan(self):
        # Outside knowledge/, the unpack keeps a .md directly in a plan folder with no dot-led segment
        # (curator.go isAllowedVerifiedPlanPath): a dot-led name there is listed but holds nothing.
        self.repo.commit({".kube-agents/intent.yaml": "paths:\n- docs\n"}, NOW - timedelta(days=9))
        (found, complete), _ = self.read(plan_text(), path="docs/plan/.PLN-2026-014.md")
        self.assertEqual((found, complete), ({}, True))
        (found, complete), _ = self.read(plan_text(plan_id="PLN-2026-015"), path="docs/plan/PLN-2026-015.md")
        self.assertEqual((list(found), complete), (["PLN-2026-015"], True))

    def test_a_key_with_only_a_comment_or_spaces_is_null_whatever_the_spaces(self):
        # `paths:  # note` and `paths: ` decode as null, so the roots are knowledge, for sure; `phases:  # note`
        # and `phases: ` keep their list.
        for spaces in (" ", "  ", "    "):
            for tail in ("# note", ""):
                with self.subTest(spaces=len(spaces), tail=tail), tempfile.TemporaryDirectory() as tmp:
                    self.repo = Repo(Path(tmp))
                    self.repo.commit({".kube-agents/intent.yaml": f"paths:{spaces}{tail}\n"}, NOW - timedelta(days=9))
                    (found, complete), _ = self.read(plan_text().replace("phases:\n", f"phases:{spaces}{tail}\n"))
                    self.assertEqual((list(found), complete), (["PLN-2026-014"], True))
                    self.assertEqual(ps.record_roots(ps.Git(self.repo.root)), (["knowledge"], False))
        # A trailing space before a block list keeps the list.
        with tempfile.TemporaryDirectory() as tmp:
            self.repo = Repo(Path(tmp))
            self.repo.commit({".kube-agents/intent.yaml": "paths: \n- records/decisions\n"}, NOW - timedelta(days=9))
            self.assertEqual(ps.record_roots(ps.Git(self.repo.root)), (["records/decisions"], False))

    def test_plan_files_are_in_the_curators_path_order(self):
        # LoadPlanRecords sorts by path, byte-wise: "-" (0x2D) sorts before "/" (0x2F), whatever intent.yaml's order.
        for intent in ("paths:\n- z\n- a\n", "paths:\n- knowledge\n- knowledge-extra\n"):
            with self.subTest(intent=intent), tempfile.TemporaryDirectory() as tmp:
                self.repo = Repo(Path(tmp))
                roots = [line[2:] for line in intent.splitlines()[1:]]
                self.repo.commit({".kube-agents/intent.yaml": intent,
                                  **{f"{root}/plan/PLN-2026-00{n}.md": plan_text(plan_id=f"PLN-2026-00{n}") for n, root in enumerate(roots, 1)}},
                                 NOW - timedelta(days=8))
                files, left_out = ps.plan_files(ps.Git(self.repo.root))
                self.assertEqual((files, left_out), (sorted(files), 0))
                self.assertEqual(len(files), 2)

    def test_a_tree_that_may_not_fit_one_snapshot_reads_no_plans(self):
        self.repo.commit({PLAN_PATH: plan_text()}, NOW - timedelta(days=8))
        for limit in (1, 2000):
            with self.subTest(limit=limit), mock.patch.object(ps, "SNAPSHOT_BYTES_MAX", limit):
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(ps.plan_read(self.repo.root, MANAGED, FakeForge(BOTH_DONE)), ({}, False))
                self.assertIn("may not fit one broker snapshot; no plan was read", err.getvalue())


class WhatTheCloneHolds(PlanCase):
    """Nothing in the clone can stop the run, and nothing unread reads as met."""

    def test_a_linked_plan_file_or_folder_holds_no_plan_as_the_snapshot_drops_it(self):
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        (outside / "PLN-2026-014.md").write_text(plan_text(), encoding="utf-8")
        for link, target in ((PLAN_PATH, outside / "PLN-2026-014.md"), ("knowledge/plan", outside)):
            with self.subTest(link=link), tempfile.TemporaryDirectory() as tmp:
                self.repo = Repo(Path(tmp))
                self.repo.commit({"README.md": "x\n"}, NOW - timedelta(days=9))
                (self.repo.root / link).parent.mkdir(parents=True, exist_ok=True)
                (self.repo.root / link).symlink_to(target)
                self.repo.git("add", "-A")
                self.repo.git("commit", "-q", "-m", "link", when=NOW - timedelta(days=8))
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(self.results(), {})
                self.assertNotIn("plan files or folders", err.getvalue())

    def test_a_linked_or_oversized_intent_file_reads_as_knowledge_as_the_snapshot_drops_it(self):
        for name, setup in (("link", lambda r: (r / ".kube-agents").mkdir() or (r / ".kube-agents" / "intent.yaml").symlink_to("../x")),
                            ("big", lambda r: (r / ".kube-agents").mkdir() or (r / ".kube-agents" / "intent.yaml").write_text(
                                "paths:\n- knowledge\n" + "#" * 600))):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                self.repo = Repo(Path(tmp))
                (self.repo.root / "knowledge" / "plan").mkdir(parents=True)
                (self.repo.root / PLAN_PATH).write_text(plan_text(PR_ONLY), encoding="utf-8")
                setup(self.repo.root)
                self.repo.git("add", "-A")
                self.repo.git("commit", "-q", "-m", "x", when=NOW - timedelta(days=8))
                err = io.StringIO()
                with mock.patch.object(ps, "RECORD_FILE_MAX_BYTES", 600 if name == "big" else ps.RECORD_FILE_MAX_BYTES), redirect_stderr(err):
                    self.assertEqual(list(self.results(forge=FakeForge(BOTH_DONE))), ["PLN-2026-014"])
                self.assertNotIn("plan files or folders", err.getvalue())
                self.assertEqual(ps.record_roots(ps.Git(self.repo.root)), (["knowledge"], False))

    def test_an_intent_file_that_doesnt_load_is_knowledge_and_uncertain(self):
        # The curator falls back to knowledge on a file it can't decode; one this loader can't read may be one it can.
        self.repo.commit({".kube-agents/intent.yaml": "paths: [docs\n", PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        git = ps.Git(self.repo.root, "HEAD", ps.time.monotonic() + 60)
        self.assertEqual(ps.record_roots(git), (["knowledge"], True))
        err = io.StringIO()
        with redirect_stderr(err):
            found, complete = ps.plan_read(self.repo.root, MANAGED, FakeForge(BOTH_DONE))
        # The curator may read other folders entirely, so no plan is read.
        self.assertEqual((found, complete), ({}, False))
        self.assertIn("roots intent.yaml leaves uncertain; no plan was read", err.getvalue())

    def test_an_oversized_intent_file_is_never_read(self):
        self.repo.commit({".kube-agents/intent.yaml": "paths:\n- knowledge\n" + "#" * 600, PLAN_PATH: plan_text(PR_ONLY)},
                         NOW - timedelta(days=8))
        reads = []

        class Spy(ps.Git):
            def read(self, path):
                reads.append(path)
                return super().read(path)

        with mock.patch.object(ps, "RECORD_FILE_MAX_BYTES", 600), redirect_stderr(io.StringIO()):
            ps.plan_results(self.repo.root, MANAGED, FakeForge(BOTH_DONE), git_for=Spy)
        self.assertEqual(reads, [PLAN_PATH])

    def test_only_the_committed_revision_is_read(self):
        self.repo.commit({"README.md": "x\n"}, NOW - timedelta(days=9))
        (self.repo.root / "knowledge" / "plan").mkdir(parents=True)
        (self.repo.root / PLAN_PATH).write_text(plan_text(), encoding="utf-8")
        self.assertEqual(self.results(), {})
        self.repo.git("checkout", "-q", "-b", "draft")
        self.repo.commit({PLAN_PATH: plan_text()}, NOW - timedelta(days=8))
        self.assertEqual(list(self.results()), ["PLN-2026-014"])
        self.assertEqual(ps.plan_results(self.repo.root, MANAGED, FakeForge(MERGED_310), rev="main"), {})
        self.assertEqual(ps.Git(self.repo.root, "draft").rev, self.repo.git("rev-parse", "HEAD").strip())

    def test_files_and_their_text_come_from_the_named_revision(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY), "knowledge/plan/PLN-2026-015.md": plan_text(PR_ONLY, plan_id="PLN-2026-015")},
                         NOW - timedelta(days=9))
        self.repo.git("checkout", "-q", "-b", "draft")
        approved = [PR_ONLY[0], ("prod", True, PR_ONLY[1][2])]
        self.repo.commit({PLAN_PATH: plan_text(approved), "knowledge/plan/PLN-2026-015.md": None}, NOW - timedelta(days=8))
        found = ps.plan_results(self.repo.root, MANAGED, FakeForge(BOTH_DONE), rev="main")
        self.assertEqual({plan_id: r["phase"] for plan_id, r in found.items()}, {"PLN-2026-014": 1, "PLN-2026-015": 1})

    def test_a_revision_must_name_a_commit_and_cant_be_an_option(self):
        self.repo.commit({PLAN_PATH: plan_text()}, NOW - timedelta(days=8))
        for rev in ("--output=/tmp/x", "-p", "no-such-branch", "main:knowledge", ""):
            with self.subTest(rev=rev), self.assertRaises(ps.Refused):
                ps.plan_results(self.repo.root, MANAGED, FakeForge(), rev=rev)
        code, out = ps.run(["plans", "--repo", str(self.repo.root), "--rev=--output=/tmp/x"], now=lambda: NOW,
                           store_factory=lambda: self.fail("no store"), forge_factory=lambda: FakeForge())
        self.assertEqual(code, 2, out)

    def test_a_tagged_yaml_object_is_refused_not_built(self):
        marker = Path(self._tmp.name) / "built"
        text = plan_text().replace("title: Roll", f"x: !!python/object/apply:os.system [\"touch {marker}\"]\ntitle: Roll")
        self.repo.commit({PLAN_PATH: text}, NOW - timedelta(days=8))
        self.assertEqual(self.results(), {})
        self.assertFalse(marker.exists())

    def test_a_plan_that_wont_load_reads_no_plans_and_is_logged(self):
        # It may be a twin of a plan read here that the curator keeps instead.
        for bad in (plan_text().replace("title: Roll the liveness fix to prod", "title: 'unterminated"),
                    plan_text().replace("title: Roll the liveness fix to prod", "title: " + "[" * 20000)):
            with self.subTest(bad=bad[:60]), tempfile.TemporaryDirectory() as tmp:
                self.repo = Repo(Path(tmp))
                self.repo.commit({PLAN_PATH: bad, "knowledge/plan/PLN-2026-015.md": plan_text(plan_id="PLN-2026-015")},
                                 NOW - timedelta(days=8))
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(ps.plan_read(self.repo.root, MANAGED, FakeForge()), ({}, False))
                self.assertIn("unreadable or outside the plan form; no plan was read", err.getvalue())

    def test_an_alias_bomb_is_refused_at_once(self):
        bomb = "a: &a [x, x, x, x, x, x, x, x, x]\n" + "".join(
            f"{c}: &{c} [{', '.join(['*' + p] * 9)}]\n" for p, c in zip("abcdefgh", "bcdefghi"))
        text = plan_text().replace("id: PLN-2026-014\n", bomb + "id: *i\n")
        self.assertEqual(ps.record_meta(text), ps.UNREADABLE)
        self.repo.commit({PLAN_PATH: text}, NOW - timedelta(days=8))
        self.assertEqual(self.results(), {})
        self.assertEqual(ps.record_id({"id": [["x"] * 3] * 3}), "")
        self.assertEqual(ps.record_id({"id": 7}), "7")
        self.assertEqual(ps.record_id({"id": True}), "")

    def test_a_file_too_big_for_the_loader_isnt_loaded(self):
        self.assertIsNone(ps.load_mapping("a: " + "x" * ps.FRONTMATTER_MAX_BYTES))
        self.assertEqual(ps.load_mapping("a: x"), {"a": "x"})

    def test_plan_files_past_the_bounds_read_no_plans_and_are_logged(self):
        # A file past the bound may be a twin the curator keeps; one over 4 MiB the snapshot drops, uncounted.
        self.repo.commit({"knowledge/plan/PLN-2026-001.md": plan_text(plan_id="PLN-2026-001"),
                          "knowledge/plan/PLN-2026-002.md": plan_text(plan_id="PLN-2026-002"),
                          "knowledge/plan/PLN-2026-003.md": plan_text(plan_id="PLN-2026-003") + "x" * 400}, NOW - timedelta(days=8))
        err = io.StringIO()
        with mock.patch.object(ps, "PLAN_FILES_MAX", 1), mock.patch.object(ps, "RECORD_FILE_MAX_BYTES", 700), redirect_stderr(err):
            self.assertEqual(self.results(), {})
        self.assertIn("1 plan files or folders past the bound of 1 files", err.getvalue())
        self.assertIn("no plan was read", err.getvalue())

    def test_a_listing_or_read_git_couldnt_make_is_logged(self):
        self.repo.commit({PLAN_PATH: plan_text()}, NOW - timedelta(days=8))

        class NoListing(ps.Git):
            def files(self, folder):
                return None if folder == "knowledge/plan" else super().files(folder)

        class NoRead(ps.Git):
            def read(self, path):
                return None if path == PLAN_PATH else super().read(path)

        for git in (NoListing, NoRead):
            with self.subTest(git=git.__name__):
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(ps.plan_results(self.repo.root, MANAGED, FakeForge(), git_for=git), {})
                self.assertIn("no plan was read", err.getvalue())

    def test_the_run_has_a_budget_of_git_reads(self):
        self.repo.commit({PLAN_PATH: plan_text()}, NOW - timedelta(days=8))
        err = io.StringIO()
        with mock.patch.object(ps, "GIT_CALLS_MAX", 3), redirect_stderr(err):
            self.assertEqual(self.results(), {})
        self.assertIn("bound of 3 git reads", err.getvalue())

    def test_each_forge_state_is_read_once_and_the_reads_are_bounded(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY), "knowledge/plan/PLN-2026-015.md": plan_text(PR_ONLY, plan_id="PLN-2026-015")},
                         NOW - timedelta(days=8))
        forge = FakeForge(BOTH_DONE)
        self.assertEqual({r["gate"] for r in self.results(forge=forge).values()}, {"met"})
        self.assertEqual(len(forge.calls), 2)
        forge = FakeForge(BOTH_DONE)
        err = io.StringIO()
        with mock.patch.object(ps, "FORGE_READS_MAX", 1), redirect_stderr(err):
            self.assertEqual({r["gate"] for r in self.results(forge=forge).values()}, {"unknown"})
        self.assertEqual(len(forge.calls), 1)
        self.assertIn("bound of 1 pull request and issue reads", err.getvalue())


class TheRunIsBounded(PlanCase):
    def test_a_plan_file_the_snapshot_drops_for_size_is_skipped(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY) + "x" * 2000}, NOW - timedelta(days=8))
        err = io.StringIO()
        with mock.patch.object(ps, "RECORD_FILE_MAX_BYTES", 1500), redirect_stderr(err):
            self.assertEqual(self.results(forge=FakeForge(BOTH_DONE)), {})
        self.assertNotIn("plan files or folders", err.getvalue())

    def test_the_budget_running_out_mid_read_stops_the_reads_without_a_crash(self):
        self.repo.commit({"knowledge/plan/PLN-2026-001.md": plan_text(PR_ONLY, plan_id="PLN-2026-001"),
                          "knowledge/plan/PLN-2026-002.md": plan_text(PR_ONLY, plan_id="PLN-2026-002")}, NOW - timedelta(days=8))

        class OneRead(ps.Git):
            def read(self, path):
                if path.endswith("002.md"):
                    raise ps.TooMany("the plan check reached its bound")
                return super().read(path)

        err = io.StringIO()
        with redirect_stderr(err):
            found = ps.plan_results(self.repo.root, MANAGED, FakeForge(BOTH_DONE), git_for=OneRead)
        self.assertEqual(list(found), ["PLN-2026-001"])
        self.assertIn("the plans left were not read", err.getvalue())

    def test_the_run_has_a_deadline(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        err = io.StringIO()
        with mock.patch.object(ps, "RUN_SECONDS_MAX", 0), redirect_stderr(err):
            self.assertEqual(self.results(forge=FakeForge(BOTH_DONE)), {})
        self.assertIn("bound of 0 seconds", err.getvalue())
        evidence = ps.Evidence(ps.managed_names(MANAGED), FakeForge(BOTH_DONE), deadline=0)
        with redirect_stderr(err):
            self.assertEqual(evidence.item({"kind": "pr-merged", "ref": "acme/gitops#310"}), ("unknown", "acme/gitops#310"))

    def test_a_git_dir_in_the_environment_doesnt_redirect_the_reads(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        with tempfile.TemporaryDirectory() as other:
            Repo(Path(other)).commit({"README.md": "x\n"}, NOW - timedelta(days=8))
            with mock.patch.dict(os.environ, {"GIT_DIR": str(Path(other) / ".git")}):
                self.assertEqual(list(self.results(forge=FakeForge(BOTH_DONE))), ["PLN-2026-014"])

    def test_a_plan_id_past_six_digits_is_not_a_plan(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY, plan_id="PLN-2026-" + "1" * 30),
                          "knowledge/plan/PLN-2026-999999.md": plan_text(PR_ONLY, plan_id="PLN-2026-999999")}, NOW - timedelta(days=8))
        self.assertEqual(list(self.results(forge=FakeForge(BOTH_DONE))), ["PLN-2026-999999"])


class TheDigestStaysAChatMessage(unittest.TestCase):
    def test_past_the_cap_one_line_counts_the_rest(self):
        results = {f"PLN-2026-{n:03d}": {"phase": 1, "gate": "not-met", "shown": "1", "next": "2", "met": 0, "of": 1, "unknown": []}
                   for n in range(1, ps.PLAN_LINES_MAX + 4)}
        report = ps.plans_report(results, {})
        self.assertEqual(len(report["changed"]), ps.PLAN_LINES_MAX + 3)
        self.assertEqual(len(report["lines"]), ps.PLAN_LINES_MAX + 1)
        self.assertEqual(report["lines"][-1], "- plan: 3 more plans changed since the last review; ask me about them.")
        ps.next_state({}, given(), digest(), NOW, results)
        self.assertEqual(ps.with_plan_lines(digest(), report["lines"]), digest(*report["lines"]))

    def test_the_plan_lines_never_pass_their_byte_bound(self):
        wide = {f"PLN-2026-{n:03d}": {"phase": 1, "gate": "unknown", "shown": "1", "next": "2", "met": 0, "of": 1,
                                      "unknown": ["acme/" + "g" * 190 + f"#{n}"]} for n in range(1, 4)}
        report = ps.plans_report(wide, {})
        self.assertLessEqual(sum(len(line.encode()) + 1 for line in report["lines"]), ps.PLAN_LINES_MAX_BYTES + 100)
        with mock.patch.object(ps, "PLAN_LINE_MAX_BYTES", 50):
            self.assertEqual(ps.plans_report(wide, {})["lines"], ["- plan: 3 more plans changed since the last review; ask me about them."])
        with mock.patch.object(ps, "PLAN_LINES_MAX_BYTES", 300):
            lines = ps.plans_report(wide, {})["lines"]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[-1], "- plan: 2 more plans changed since the last review; ask me about them.")

    def test_the_worst_plan_lines_fit_the_digest(self):
        long_ref = "a" * 39 + "/" + "b" * 100 + "#9999999"
        results = {f"PLN-2026-{n:03d}": {"phase": 6, "gate": "unknown", "shown": "6", "next": None, "met": 0, "of": 8,
                                         "unknown": [long_ref] * 1}
                   for n in range(1, 40)}
        lines = ps.plans_report(results, {})["lines"]
        self.assertLess(len("\n".join(lines).encode()), ps.DIGEST_MAX_BYTES // 2)


class TheForgeRead(unittest.TestCase):
    """Forge.state runs vcs.py's view verb and reads only the state."""

    def fake_vcs(self, tmp, out, code=0):
        script = Path(tmp) / "vcs.py"
        script.write_text("import json, sys\n"
                          f"json.dump({{'argv': sys.argv[1:], **{out!r}}}, sys.stdout)\n"
                          f"sys.exit({code})\n")
        return str(script)

    def test_a_pr_and_an_issue_are_read_with_their_own_verbs(self):
        with tempfile.TemporaryDirectory() as tmp:
            forge = ps.Forge(self.fake_vcs(tmp, {"proposal": {"state": "MERGED"}, "issue": {"state": "closed"}}))
            self.assertEqual(forge.state(ps.GATE_PR_MERGED, "github.com/acme/gitops", 310), "merged")
            self.assertEqual(forge.state(ps.GATE_ISSUE_CLOSED, "github.com/acme/gitops", 320), "closed")

    def test_the_view_names_the_repository_and_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "argv"
            script = Path(tmp) / "vcs.py"
            script.write_text(f"import json, sys\nopen({str(log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
                              "print(json.dumps({'issue': {'state': 'open'}}))\n")
            self.assertEqual(ps.Forge(str(script)).state(ps.GATE_ISSUE_CLOSED, "github.com/acme/gitops", 320), "open")
            self.assertEqual(json.loads(log.read_text()), ["issue", "view", "320", "--repo", "github.com/acme/gitops"])
            # A read verb only: the gate check never writes.
            ps.Forge(str(script)).state(ps.GATE_PR_MERGED, "github.com/acme/gitops", 310)
            self.assertEqual(json.loads(log.read_text()), ["proposal", "view", "310", "--repo", "github.com/acme/gitops"])

    def test_a_refused_or_shapeless_answer_is_unread(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(ps.Forge(self.fake_vcs(tmp, {"proposal": {"state": "merged"}}, code=1)).state(ps.GATE_PR_MERGED, "a/b", 1))
            self.assertIsNone(ps.Forge(self.fake_vcs(tmp, {"error": "denied"})).state(ps.GATE_PR_MERGED, "a/b", 1))
            self.assertIsNone(ps.Forge(self.fake_vcs(tmp, {"proposal": {"state": 3}})).state(ps.GATE_PR_MERGED, "a/b", 1))
            self.assertIsNone(ps.Forge(str(Path(tmp) / "missing.py")).state(ps.GATE_PR_MERGED, "a/b", 1))

    def test_vcs_is_the_version_control_skill_beside_this_one(self):
        self.assertTrue(Path(ps.VCS_SCRIPT).is_file(), ps.VCS_SCRIPT)
        self.assertEqual(Path(ps.VCS_SCRIPT).parent.parent.name, "version-control")


class TheManagedListWithAClonePresent(unittest.TestCase):
    """Forge.managed against the real vcs.py, after the review has cloned.

    vcs.py runs as the review runs it, a subprocess, with its broker call
    replaced by one that answers as the broker does: the managed list for an
    identity request that names no repository, one repository's identity
    otherwise. A plain `identity` with a working copy present names that copy's
    repository, so only `identity --managed` gets the list.
    """

    VCS = HERE.parent / "persona" / "skills" / "version-control" / "scripts" / "vcs.py"
    PLATFORM_SCRIPTS = HERE.parents[1] / "platform" / "scripts"

    def wrapper(self, tmp: Path, task_mode: bool = True) -> str:
        root = tmp / "vcs-root"
        sessions = root / ".sessions"
        sessions.mkdir(parents=True)
        # A working copy is present, as after the review's clone step.
        (sessions / "github.com__acme__gitops__main.json").write_text(json.dumps(
            {"spec": "github.com/acme/gitops", "path": str(tmp / "copy"), "branch": "main"}))
        calls = tmp / "calls.jsonl"
        script = tmp / "vcs_wrapper.py"
        script.write_text(
            "import importlib.util, json, os, sys\n"
            # No __pycache__ beside vcs.py: the persona's skills manifest lists every file it ships.
            "sys.dont_write_bytecode = True\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(self.PLATFORM_SCRIPTS)!r})\n"
            + ("os.environ['CREDENTIAL_PROXY_TASK_TOKEN_FILE'] = '/var/run/task/token'\n" if task_mode
               else "os.environ.pop('CREDENTIAL_PROXY_TASK_TOKEN_FILE', None)\n")
            + f"spec = importlib.util.spec_from_file_location('vcs_under_test', {str(self.VCS)!r})\n"
            "vcs = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(vcs)\n"
            f"vcs.client.ROOT = Path({str(root)!r})\n"
            f"vcs.client.SESSIONS = Path({str(sessions)!r})\n"
            "def call(verb, payload, target=None, job=''):\n"
            f"    with open({str(calls)!r}, 'a') as f:\n"
            "        f.write(json.dumps([verb, payload]) + '\\n')\n"
            "    if verb == 'identity' and not payload.get('repository'):\n"
            "        return {'login': 'bot', 'managedRepositories': ['github.com/acme/gitops', 'github.com/acme/app']}\n"
            "    return {'login': 'bot', 'repository': payload.get('repository')}\n"
            "vcs.client.call = call\n"
            "sys.exit(vcs.main(sys.argv[1:]))\n")
        return str(script)

    def tearDown(self):
        # A run of the real vcs.py leaves no bytecode in the persona.
        self.assertFalse((self.VCS.parent / "__pycache__").exists(), "a run left __pycache__ beside the persona's vcs.py")

    def test_the_review_reads_the_managed_list_after_cloning(self):
        with tempfile.TemporaryDirectory() as tmp:
            forge = ps.Forge(self.wrapper(Path(tmp)))
            self.assertEqual(forge.managed(), ["github.com/acme/gitops", "github.com/acme/app"])
            sent = [json.loads(line) for line in (Path(tmp) / "calls.jsonl").read_text().splitlines()]
            self.assertEqual(sent, [["identity", {}]])

    def test_off_a_profile_worker_it_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            forge = ps.Forge(self.wrapper(Path(tmp), task_mode=False))
            with self.assertRaises(ps.ManagedUnreadable):
                forge.managed()
            self.assertFalse((Path(tmp) / "calls.jsonl").exists())


class TheValidatorAgrees(unittest.TestCase):
    def test_a_plan_is_checked_exactly_when_the_curator_would_index_it(self):
        rows = json.loads(PLAN_ROWS.read_text(encoding="utf-8"))["cases"]
        checked = 0
        for row in rows:
            if not row.get("project"):
                continue
            checked += 1
            with self.subTest(row=row["name"]):
                meta = ps.record_meta(row["text"])
                accepted = isinstance(meta, dict) and meta.get("type") == "plan" and not ps.plan_problems(meta)
                self.assertEqual(accepted, row["valid"])
        self.assertGreater(checked, 30)

    def test_the_constants_are_the_validators(self):
        sys.path.insert(0, str(HERE.parents[1] / "platform" / "skills" / "decision-memory" / "scripts"))
        try:
            import decision_memory as dm
        finally:
            sys.path.pop(0)
        self.assertEqual(ps.PLAN_STATUSES, dm.PLAN_STATUSES)
        # The same ids, though the spelling differs (the drafter's needs a year group).
        for plan_id in ("PLN-2026-901", "PLN-2026-123456", "PLN-2026-90", "PLN-2026-1234567", "PLN-26-901",
                        "pln-2026-901", "PLN-2026-901x", " PLN-2026-901", "PLN-2026-901\n", "XPLN-2026-901"):
            self.assertEqual(bool(ps.PLAN_ID_RE.fullmatch(plan_id)), bool(dm._PLAN_ID_RE.fullmatch(plan_id)), plan_id)
        self.assertEqual(tuple(ps.GATE_READS), dm.PLAN_GATE_KINDS)
        self.assertEqual((ps.PLAN_MAX_PHASES, ps.PLAN_MAX_GATE_ITEMS, ps.PLAN_MAX_QUIET_DAYS),
                         (dm.PLAN_MAX_PHASES, dm.PLAN_MAX_GATE_ITEMS, dm.PLAN_MAX_QUIET_DAYS))
        # The curator's skip list, which the review must match file for file (decision_memory.py's also skips template.md).
        go = (HERE.parents[2] / "a2a" / "memory" / "types.go").read_text(encoding="utf-8")
        # The whole body, however it wraps; any term that isn't `lower == <constant>` fails here, not silently.
        body = re.search(r"func isSkippedRootKnowledgeFile\(lower string\) bool \{\n\s*return (.*?)\n\}", go, re.S).group(1)
        terms = [term.strip() for term in body.split("||")]
        self.assertTrue(all(re.fullmatch(r"lower == \w+", term) for term in terms), terms)
        names = {re.search(rf'\t{term.split()[-1]}\s*=\s*"([^"]+)"', go).group(1) for term in terms}
        self.assertEqual(ps.SKIP_RECORD_FILES, names)
        self.assertEqual(ps.PLAN_LEAVES, ("plan", "plans"))
        # Every field line must carry a plain json name, so a field the curator decodes can't be missed.
        meta = re.search(r"type RecordMeta struct \{(.*?)\n\}", go, re.S).group(1)
        fields = [line.strip() for line in meta.splitlines() if line.strip() and not line.strip().startswith("//")]
        tags = [re.fullmatch(r'[A-Z]\w* +[^`]+`json:"([a-z_]+)(?:,omitempty)?" yaml:"\1(?:,omitempty)?"`', field) for field in fields]
        self.assertTrue(all(tags), [field for field, tag in zip(fields, tags) if not tag])
        self.assertEqual(ps.RECORD_META_KEYS, tuple(tag.group(1) for tag in tags))
        self.assertEqual(ps._FM_KNOWN, set(ps.RECORD_META_KEYS))


def given(plans=None, **over):
    doc = {"v": 1, "window_end": STAMP, "digest_fingerprint": FP}
    if plans is not None:
        doc["plans"] = plans
    doc.update(over)
    return doc


def digest(*lines):
    return "\n".join(["Project review, 2026-12-14: 1 item", *lines, "What I didn't check: anything else."]) + "\n"


def found(phase=1, gate="met", shown="1", nxt="2", met=2, of=2, unknown=()):
    return {"PLN-2026-014": {"phase": phase, "gate": gate, "shown": shown, "next": nxt, "met": met, "of": of, "unknown": list(unknown)}}


MET = {"PLN-2026-014": {"phase": 1, "gate": "met"}}
MET_LINE = "- plan: PLN-2026-014 phase 1: gate met (2/2). Phase 2 awaits approval: ask me to approve it."


class TheSaveRules(unittest.TestCase):
    def test_a_changed_plan_is_reported_by_its_line(self):
        saved = ps.next_state({}, given(), digest(), NOW, found())
        self.assertEqual(saved["plans"], MET)
        self.assertEqual(ps.plans_report(found(), {})["lines"], [MET_LINE])
        saved = ps.next_state({"plans": {"PLN-2026-014": {"phase": 1, "gate": "not-met"}}}, given(MET), digest(), NOW, found())
        self.assertEqual(saved["plans"], MET)

    def test_the_saved_plans_are_what_save_read_not_what_the_run_wrote(self):
        with self.assertRaisesRegex(ps.Refused, "run plans again"):
            ps.next_state({}, given({"PLN-2026-014": {"phase": 1, "gate": "not-met"}}), digest(), NOW, found())
        with self.assertRaisesRegex(ps.Refused, "run plans again"):
            ps.next_state({}, given(MET), None, NOW, {})

    def test_an_unchanged_plan_stays_silent(self):
        self.assertEqual(ps.next_state({"plans": MET}, given(), None, NOW, found())["plans"], MET)

    def test_a_changed_plan_is_never_silent(self):
        with self.assertRaisesRegex(ps.Refused, "a silent run reports no plan"):
            ps.next_state({}, given(), None, NOW, found())

    def test_a_phase_move_is_a_change(self):
        moved = found(phase=2, gate="not-met", shown="2", nxt=None, met=0, of=1)
        line = "- plan: PLN-2026-014 phase 2: gate not met (0/1)."
        self.assertEqual(ps.next_state({"plans": MET}, given(), digest(), NOW, moved)["plans"],
                         {"PLN-2026-014": {"phase": 2, "gate": "not-met"}})
        self.assertEqual(ps.plans_report(moved, MET)["lines"], [line])

    def test_the_runs_digest_carries_no_plan_line(self):
        # The plan lines are save's: one the run wrote is refused, right or wrong, with or without the repository
        # (with it by the format, without it by plan_claim).
        for lines in ((MET_LINE,), ("- plan: PLN-2026-014 phase 1: gate not met (1/2).",), (MET_LINE, MET_LINE)):
            with self.subTest(lines=lines):
                for plans in (found(), None):
                    with self.assertRaisesRegex(ps.Refused, "plan lines itself"):
                        ps.next_state({}, given(), digest(*lines), NOW, plans)
        # A plan id inside another line is a cross-reference, and save records what it read itself.
        for lines in ((), ("- stalled: acme/datapln-2#7 (PLN-2026-014 names it).",)):
            with self.subTest(lines=lines):
                self.assertEqual(ps.next_state({}, given(), digest(*lines), NOW, found())["plans"], MET)
                self.assertNotIn("plans", ps.next_state({}, given(), digest(*lines), NOW))

    # The state keys a script from before plans accepts (main's STATE_KEYS before this change; its check_state
    # refuses any other key). Frozen here on purpose: rolling back to that script must load what this one saves.
    PRE_PLANS_STATE_KEYS = frozenset({"v", "window_end", "digest_fingerprint", "reported", "named", "config_note", "recorded", "closed"})

    def test_a_state_saved_without_the_repository_loads_in_the_script_from_before_plans(self):
        self.assertEqual(ps.STATE_KEYS - {"plans"}, self.PRE_PLANS_STATE_KEYS)
        for digest_text in (None, digest()):
            with self.subTest(digest=digest_text is not None):
                out = ps.next_state({}, given(), digest_text, NOW)
                self.assertLessEqual(set(out), self.PRE_PLANS_STATE_KEYS)
                # A second run, from that state, still writes none.
                self.assertLessEqual(set(ps.next_state(out, given(), digest_text, NOW)), self.PRE_PLANS_STATE_KEYS)

    def test_a_save_without_the_repository_keeps_the_plans_it_had_and_reports_none(self):
        previous = given(MET)
        out = ps.next_state(previous, given(MET), None, NOW)
        self.assertEqual(out["plans"], MET)

    def test_an_incomplete_read_keeps_the_plans_it_didnt_see_and_never_reports_them(self):
        other = {"PLN-2026-015": {"phase": 2, "gate": "met"}}
        previous = given({**MET, **other})
        # The read saw neither plan: both are kept, nothing is reported, and a silent run is accepted.
        out = ps.next_state(previous, given({**MET, **other}), None, NOW, {}, plans_complete=False)
        self.assertEqual(out["plans"], {**MET, **other})
        report = ps.plans_report({}, {**MET, **other}, complete=False)
        self.assertEqual((report["changed"], report["lines"]), ([], []))
        # It saw one, now not met: that one is reported and saved as read; the unseen one is kept, never a line.
        report = ps.plans_report(found(gate="not-met", met=1), {**MET, **other}, complete=False)
        self.assertEqual(report["changed"], ["PLN-2026-014"])
        self.assertEqual(report["plans"], {"PLN-2026-014": {"phase": 1, "gate": "not-met"}, **other})
        self.assertEqual(len(report["lines"]), 1)
        self.assertNotIn("PLN-2026-015", report["lines"][0])
        # A complete read drops a plan it didn't see.
        self.assertEqual(ps.plans_report({}, {**MET, **other})["plans"], {})

    def test_ordinary_text_about_plans_without_an_id_is_ordinary(self):
        ps.next_state({}, given(), digest("Plans: none changed.", "- stalled: acme/gitops#7, a planned change, no activity."), NOW)

    def test_the_states_plans_shape_is_held(self):
        for plans in (
            [],
            {"PLN-14": {"phase": 1, "gate": "met"}},
            {"PLN-2026-014": {"phase": 0, "gate": "met"}},
            {"PLN-2026-014": {"phase": 7, "gate": "met"}},
            {"PLN-2026-014": {"phase": True, "gate": "met"}},
            {"PLN-2026-014": {"phase": 1, "gate": "not met"}},
            {"PLN-2026-014": {"phase": 1, "gate": "met", "title": "Roll it"}},
            {"PLN-2026-014": {"phase": 1}},
            {"PLN-2026-014": "met"},
        ):
            with self.subTest(plans=plans), self.assertRaisesRegex(ps.Refused, "plans"):
                ps.check_state(given(plans))
        ps.check_state(given(MET))
        # A state from before plans has none.
        ps.check_state(given())


class TheRunsLinesAreTheFormatsWithTheRepository(unittest.TestCase):
    """With --repo the run's digest carries no plan line, since save writes them: each line after the header is
    an item or the closing line, as written. Each spelling below is one the issue (#9937) or a review named."""

    FORMAT = (
        "- stalled: acme/infra#41 (https://github.com/acme/infra/issues/41), open, no activity since 2026-10-02; DEC-2026-007 (2026-09-30) names it.",
        "- stalled: acme/datapln-2#7 (PLN-2026-014 names it).",
        "- repeated: acme/infra#52 (2026-12-01) and acme/infra#55 (2026-12-04), both checkout-api in shop, no lesson covers them.",
        "- drift: acme/gitops#4 (2026-12-02) contradicts DEC-2026-007.",
        "- candidate (repeated incident with a merged fix): https://github.com/acme/infra/issues/52 https://github.com/acme/infra/pull/56",
        "",
    )

    # #10792's second review round found these; plan_claim misses them, and #10926 left that as is. With
    # --repo nothing is rendered, so none needs a rule of its own. Without it they pass, as on main.
    ROUND_2 = (
        "- plan—PLN-2026-014 phase 1: gate met (2/2).",
        "- &lt;!-- plan: PLN-2026-014 phase 1: gate met (2/2).",
        "- <!--> plan: met",
        "- [pl](https://example.com)[an](https://example.com): PLN-2026-014 phase 1: gate met (2/2).",
        "|p\\|an|met|",
    )

    CLAIMS = (
        MET_LINE,
        "plan: PLN-2026-014 phase 1: gate met (2/2).",
        "Plan: PLN-2026-014 is met.",
        "PLAN PLN-2026-014 met",
        # markup: list, quote, numbered, heading, emphasis, code, link, nested
        "> - plan: PLN-2026-014 phase 1: gate met (2/2).",
        "1. plan: PLN-2026-014 met",
        "2) plan: PLN-2026-014 met",
        "### plan: PLN-2026-014 met",
        "**plan:** PLN-2026-014 met",
        "__plan__: PLN-2026-014 met",
        "_plan_: met",
        "`plan:` PLN-2026-014 met",
        "[plan](https://example.com): PLN-2026-014 met",
        "  >  > * 10. ## ~~plan~~: met",
        "• plan: met",
        # a whole plan id first, with no keyword
        "- PLN-2026-014 phase 1: gate met (2/2).",
        "PLN-2026-14: met",
        "> **PLN-2026-014** met",
        # look-alike letters and dashes, fullwidth forms and format characters
        "- рlan: PLN-2026-014 met",  # Cyrillic er
        "- plаn: met",  # Cyrillic a
        "- ΡLAN: met",  # Greek capital rho
        "- pIan: met",  # Latin capital I for l
        "- plαn: met",  # Greek alpha
        "- plaη: met",  # Greek eta
        "- ｐｌａｎ： met",  # fullwidth
        "－ plan: met",  # fullwidth hyphen as the bullet
        "‐ plan: met",  # U+2010 hyphen as the bullet
        "− plan: met",  # U+2212 minus as the bullet
        "- PLN‑2026‑014 phase 1: met",  # U+2011 non-breaking hyphens in the id
        "- PLN−2026−014: met",  # U+2212 minus signs in the id
        "- pl\u200ban: met",  # zero-width space inside the keyword
        "- \u2060plan: met",  # word joiner before it
        "\ufeff- plan: met",  # BOM at the start
        "- p\u00adlan: met",  # soft hyphen
        "- ＰＬＮ-２０２６-０１４: met",  # fullwidth id
        "- plán: met",  # a precomposed accent
        "- pla\u0301n: met",  # a combining acute
        "- p\u0332lan: met",  # a combining low line
        "- pla\u20ddn: met",  # an enclosing circle inside the word
        # anything before the first letter or digit: blanks that are letters or symbols, and any punctuation
        "\u3164plan: met",  # Hangul filler
        "- \uffa0plan: met",  # halfwidth Hangul filler
        "- pl\u3164an: met",  # a filler inside the word
        "\u2800plan: met",  # braille blank
        "※ plan: met",
        "→ plan: met",
        "| plan | PLN-2026-014 met |",  # a table cell
        "\u3000plan: met",  # ideographic space
        "- ᴘʟᴀɴ: met",  # small capitals
        # markup inside the word, which renders it whole
        "- **P**lan: PLN-2026-014 phase 1: gate met (2/2).",
        "- pl*an*: met",
        "- pl＊an＊: met",  # fullwidth asterisks
        "- p~~l~~an: met",
        "- `pl`an: met",
        "- PLN\\-2026-014 phase 1: gate met (2/2).",  # a CommonMark escape
        "1\\. plan: PLN-2026-014 met",
        "- <b>plan</b>: met",
        "- &#112;lan: met",  # an HTML entity
        "- PLN&#45;2026-014 met",
        # list markers and numbers before the word
        "1️⃣ plan: met",
        "① plan: met",
        "1: plan: met",
        "#1 plan: met",
        "a) plan: met",
        "B. plan: met",
        "iv. plan: met",
        "- 2026-12-14: plan: met",
        # task lists, tight table cells, long numbers, look-alike markers, HTML and links that split the word
        "- [x] plan: PLN-2026-014 phase 1: gate met (2/2).",
        "- [X] PLN-2026-014: met",
        "- [ ] plan: met",
        "[a] plan: met",
        "a: plan: met",
        "[iv] plan: met",
        "|plan| PLN-2026-014 met|",
        "|PLN-2026-014| met|",
        "| plan|",
        "- 1234567890: plan: PLN-2026-014 met",
        "\u0430) plan: PLN-2026-014 phase 1: gate met (2/2).",  # a Cyrillic a as the marker
        "\u03b1. plan: met",  # a Greek alpha as the marker
        "- pl<!-- > -->an: PLN-2026-014 phase 1: gate met (2/2).",
        "- pl<!-- note -->an: met",
        '- pl<span title=">">an</span>: PLN-2026-014 met',
        "- pl<span title='<'>an</span>: met",
        "- [pl](https://example.com)an: met",
        "- ![pl](https://example.com/i.png)an: met",
        "- plan:PLN-2026-014 met",
        "- plan— met",
        # A link's destination with balanced parentheses, a quoted title, angle brackets, an escaped
        # parenthesis or a quote in the address, and reference links: each renders as its text.
        "- [pl](https://example.com/a_(b))an: met",
        '- [pl](https://example.com "a ) title")an: met',
        "- [pl](https://example.com/it's)an: met",
        "- [pl](<https://example.com/a)b>)an: met",
        "- [pl](https://example.com/a\\)b)an: met",
        "- [pl][ref]an: met",
        "- [pl][]an: met",
        "- [pl]an: met",
        "- p[lan]: met",
        # A | inside the word reads as an l; one at its edge, or every one in a table row, as a border.
        "- p|an: met",
        "- P|N-2026-014 met",
        "- |p|an: met",
        "1|plan|met",
        # Brackets and parentheses that open no link render as written.
        "- ][plan]: met",
        "- [][plan]: met",
        "- ](plan) met",
        # Text straight after punctuation is still read.
        "- 1.plan: met",
        "- a)plan: met",
    )
    ORDINARY = (
        "Project review, 2026-12-14: 1 item",
        "Plans: none changed.",
        "- stalled: acme/gitops#7, a planned change, no activity.",
        "- stalled: acme/datapln-2#7 (PLN-2026-014 names it).",
        "- acme/datapln-2#7 stalled for 30 days",
        "- pln-2026-x is not an id",
        "acme/pln-2026-014#3 stalled",
        "- planning doc acme/gitops#9 stalled",
        "- planet-api crash-looped",
        "What I didn't check: anything else.",
        "",
        "> - candidate (fact): https://github.com/acme/gitops/pull/3",
        "- PLNX-2026-014: not a plan id",
        "- plan9 notes",
        "- 3 plans changed",
        "- 2026-12-01 planned rollout of acme/gitops#4",
        "- drift: acme/gitops#4 (2026-12-02) contradicts DEC-2026-007.",
        "- repeated: acme/infra#52 and acme/infra#55, no lesson covers them.",
        "- a plan was approved for acme/gitops#4",
        "- plan-api crash-looped",
        "- pl<!-- an unclosed comment hides the rest",
        "- <!-- plan: an unclosed comment hides this, so it renders as a bare bullet",
        "- [docs](https://example.com) plan notes",
        "- x plan: no marker without its punctuation",
        "- a, plan was approved: a letter with a comma isn't a list marker",
        "- p|AN-2026-014 isn't an id however the | reads",
        "- [docs](https://example.com/a_(b)) plan notes",
        "- [docs][ref] plan notes",
    )

    def test_every_spelling_of_a_plan_line_is_refused(self):
        # With --repo by the format; without it by plan_claim, as on main.
        for line in self.CLAIMS:
            with self.subTest(line=line):
                self.assertTrue(ps.plan_claim(line))
                for plans_read in (True, False):
                    with self.assertRaisesRegex(ps.Refused, "plan lines itself"):
                        ps.check_digest(digest(line), plans_read=plans_read)

    def test_round_2s_spellings_are_refused_only_with_the_repository(self):
        # The gap stays visible: plan_claim still misses these, so without --repo they pass as on main.
        for line in self.ROUND_2:
            with self.subTest(line=line):
                with self.assertRaisesRegex(ps.Refused, "plan lines itself|raw HTML"):
                    ps.check_digest(digest(line), plans_read=True)
                self.assertFalse(ps.plan_claim(line))
                ps.check_digest(digest(line))

    def test_any_other_line_is_refused_too(self):
        # The format names its lines; a line outside it is refused whatever it says.
        for line in self.ORDINARY[1:-1]:
            if line and not line.startswith(ps.DIGEST_LINE_STARTS):
                with self.subTest(line=line), self.assertRaisesRegex(ps.Refused, "plan lines itself"):
                    ps.check_digest(digest(line), plans_read=True)
        # save passes plans_read when it read the plans (--repo), and only then: with no active plan too.
        for plans in (found(), {}):
            with self.subTest(plans=plans), self.assertRaisesRegex(ps.Refused, "plan lines itself"):
                ps.next_state({}, given(), digest("Some notes on the week."), NOW, plans)
        ps.next_state({}, given(), digest("Some notes on the week."), NOW, None)
        # Without --repo they aren't plan lines, and pass as on main.
        for line in self.ORDINARY:
            with self.subTest(line=line):
                self.assertFalse(ps.plan_claim(line))
        ps.check_digest(digest(*self.ORDINARY[1:-1]))

    def test_an_item_with_raw_html_or_a_character_reference_is_refused(self):
        # A tag can render a second line inside one (<br>), and a reference can spell a tag.
        for line in ("- stalled: acme/gitops#7 <br>- plan: PLN-2026-014 phase 1: gate met (2/2).",
                     "- stalled: acme/gitops#7 <p>plan: PLN-2026-014 met</p>", "- drift: x &lt;br&gt;- plan: met",
                     "- stalled: x &#60;br> plan", "- stalled: x &#x3C;br> plan", "- stalled: x &ltbr&gt plan", "- stalled: x &amp;lt;br&amp;gt; plan", "- stalled: x &#60br> plan", "What I didn't check: <br>- plan: met"):
            with self.subTest(line=line):
                with self.assertRaisesRegex(ps.Refused, "raw HTML or a character reference"):
                    ps.check_digest(digest(line), plans_read=True)
                ps.check_digest(digest(line))  # without --repo, as on main: plan_claim reads the first word
        # The header too: it can carry a second line the same way.
        with self.assertRaisesRegex(ps.Refused, "raw HTML or a character reference"):
            ps.check_digest("Project review, 2026-12-14: 1 item<br>- plan: PLN-2026-014 met\n- stalled: x\n", plans_read=True)
        # An ampersand that isn't a reference stays plain text, as in a link's query.
        ps.check_digest(digest("- stalled: acme/gitops#7 (https://github.com/acme/gitops/issues/7?a=1&b=2), R&D"), plans_read=True)

    def test_the_formats_own_lines_pass(self):
        ps.check_digest(digest(*self.FORMAT), plans_read=True)
        # A blank or whitespace-only line is no line of its own.
        ps.check_digest(digest(*self.FORMAT[:2], "   ", "\t"), plans_read=True)

    def test_a_start_is_matched_byte_for_byte(self):
        # Each start whole, with its space or parenthesis, at the line's first byte.
        for line in ("- stalled—plan: PLN-2026-014 met", "- stalled:plan met", "- repeated:x", "- drift:x", "- candidate: x",
                     "- candidatex (y): z", "What I didn't checkx", "What I didn't check:x", "  - stalled: x", " What I didn't check: x",
                     "\t- drift: x"):
            with self.subTest(line=line), self.assertRaisesRegex(ps.Refused, "plan lines itself"):
                ps.check_digest(digest(line), plans_read=True)

    def test_a_line_break_other_than_lf_cant_hide_a_claim(self):
        for sep in ("\r", "\u2028", "\u2029", "\x85", "\x0b", "\x0c"):
            for plans_read in (True, False):
                with self.subTest(sep=repr(sep), plans_read=plans_read), self.assertRaisesRegex(ps.Refused, "plan lines itself"):
                    ps.check_digest(digest("- stalled: acme/gitops#7" + sep + "- plan: PLN-2026-014 met"), plans_read=plans_read)

    def test_a_bidirectional_override_is_refused(self):
        for line in ("- \u202e:nalp PLN-2026-014 met", "- stalled: acme/gitops#7 \u2066x\u2069", "\u202d- stalled",
                     "- &#8238;:nalp met", "- &#x2067;:nalp met"):
            for plans_read in (True, False):  # both ways, as on main
                with self.subTest(line=repr(line), plans_read=plans_read), self.assertRaisesRegex(ps.Refused, "bidirectional"):
                    ps.check_digest(digest(line), plans_read=plans_read)

    def test_save_puts_its_plan_lines_right_after_the_header(self):
        lines = [MET_LINE, "- plan: 2 more plans changed since the last review; ask me about them."]
        out = ps.with_plan_lines(digest("- stalled: acme/gitops#7"), lines)
        self.assertEqual(out.splitlines(), ["Project review, 2026-12-14: 1 item", *lines, "- stalled: acme/gitops#7",
                                            "What I didn't check: anything else."])
        self.assertEqual(ps.with_plan_lines(digest(), []), digest())
        # A header with nothing after it still gets its lines, and the saved digest is a whole message.
        self.assertEqual(ps.with_plan_lines("Project review, 2026-12-14: 1 item", [MET_LINE]),
                         "Project review, 2026-12-14: 1 item\n" + MET_LINE + "\n")

    def test_the_plan_lines_follow_the_header_whatever_breaks_its_lines(self):
        # check_digest reads lines with splitlines; the plan lines go where it reads the header's end.
        for sep in ("\n", "\r\n", "\r", "\u2028", "\u2029", "\x85"):
            with self.subTest(sep=repr(sep)):
                run = sep.join(["Project review, 2026-12-14: 1 item", "- stalled: acme/gitops#7", "What I didn't check: x."]) + sep
                out = ps.with_plan_lines(run, [MET_LINE])
                self.assertEqual(out.splitlines()[:3], ["Project review, 2026-12-14: 1 item", MET_LINE, "- stalled: acme/gitops#7"])
                self.assertEqual(ps.run_digest(out), run)
        # A one-line digest comes back as it was, so one at the byte bound still passes the check.
        whole = "Project review, " + "x" * (ps.DIGEST_MAX_BYTES - len("Project review, "))
        ps.check_digest(whole)
        self.assertEqual(ps.run_digest(whole), whole)
        ps.check_digest(ps.run_digest(whole))
        self.assertEqual((ps.run_digest(""), ps.with_plan_lines("", [MET_LINE])), ("", ""))

    def test_the_runs_digest_comes_back_from_the_saved_one(self):
        lines = [MET_LINE, "- plan: 2 more plans changed since the last review; ask me about them."]
        for run in (digest(), digest("- stalled: acme/gitops#7"), digest("- stalled: acme/gitops#7", "- plan9 notes")):
            with self.subTest(run=run):
                self.assertEqual(ps.run_digest(ps.with_plan_lines(run, lines)), run)
                self.assertEqual(ps.run_digest(run), run)
                ps.check_digest(ps.run_digest(ps.with_plan_lines(run, lines)))

    def test_the_digest_with_its_plan_lines_stays_a_chat_message(self):
        # Past the bound, one line counts the changed plans: the run can't know how long save's lines are.
        near = digest("- stalled: " + "x" * (ps.DIGEST_MAX_BYTES - 200))
        ps.check_digest(near)
        out = ps.with_plan_lines(near, [MET_LINE, MET_LINE], 2)
        self.assertEqual(out.splitlines()[1], "- plan: 2 plans changed since the last review; ask me about them.")
        self.assertLessEqual(len(out.encode()), ps.DIGEST_MAX_BYTES)
        self.assertEqual(ps.run_digest(out), near)
        # Under it, the lines themselves.
        self.assertEqual(ps.with_plan_lines(digest(), [MET_LINE, MET_LINE], 2), digest(MET_LINE, MET_LINE))
        # A digest with no room even for that is refused.
        full = digest("- stalled: " + "x" * (ps.DIGEST_MAX_BYTES - 100))
        ps.check_digest(full)
        with self.assertRaisesRegex(ps.Refused, "with its plan lines is over"):
            ps.with_plan_lines(full, [MET_LINE], 1)


class ThePlanDirectoriesAreTheCuratorsTable(unittest.TestCase):
    """Every row of tests/data/plan_record_dirs.json, which the curator's planRecordDirs and
    decision_memory.py's _plan_record_dirs both run, read through a real clone's intent.yaml."""

    def test_every_row(self):
        rows = json.loads((HERE.parents[2] / "tests" / "data" / "plan_record_dirs.json").read_text(encoding="utf-8"))["cases"]
        self.assertTrue(rows)
        for row in rows:
            with self.subTest(row=row["name"]), tempfile.TemporaryDirectory() as tmp:
                repo = Repo(Path(tmp))
                files = {"README.md": "x\n"}
                if row["intent"] is not None:
                    files[".kube-agents/intent.yaml"] = row["intent"]
                repo.commit(files, NOW - timedelta(days=8))
                git = ps.Git(repo.root, "HEAD", ps.time.monotonic() + 60)
                roots, _ = ps.record_roots(git)
                self.assertEqual(ps.plan_folders(roots), row["dirs"])


class AnIntentRootTheCuratorMaySpellOtherwise(unittest.TestCase):
    """The review is sure of intent.yaml in one shape: a paths list of text, in the frontmatter grammar,
    and comments. Anything else may read otherwise to the curator (a YAML 1.1 number, bool or null in Go's
    spelling, a decode that fails and reads knowledge), so the roots are uncertain."""

    def roots(self, intent):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repo(Path(tmp))
            repo.commit({".kube-agents/intent.yaml": intent}, NOW - timedelta(days=8))
            return ps.record_roots(ps.Git(repo.root, "HEAD", ps.time.monotonic() + 60))

    def test_a_number_bool_or_null_word_is_uncertain(self):
        for entry in ("1", "0x10", "1e3", "017", ".5", "-1", "yes", "On", "true", "null", "~", ".inf", "2026-01-01"):
            with self.subTest(entry=entry):
                self.assertEqual(self.roots(f"paths:\n- {entry}\n- docs\n"), (["knowledge"], True))
        self.assertEqual(self.roots("paths:\n-\n- docs\n"), (["knowledge"], True))

    def test_an_intent_file_outside_the_one_shape_is_uncertain(self):
        for text in ("paths: [knowledge]\n<<: {paths: [records]}\n", "paths: [docs]\nweight: .inf\n",
                     "paths: [docs]\nnotes: {~: a}\n", "paths: !!seq [docs]\n", "paths: [docs]\nnote: caf\ufffd\n",
                     "Paths: [docs]\n", "PATHS: none\npaths: [docs]\n", "paths: [docs]\nnote: a\n", "paths: docs\n",
                     "paths: [docs]\npaths: [records]\n", "paths:\r\n- docs\r\n", "paths:\n  - [docs]\n"):
            with self.subTest(text=text):
                self.assertEqual(self.roots(text), (["knowledge"], True))

    def test_the_one_shape_is_certain(self):
        for text, roots in (("paths:\n- docs\n", ["docs"]), ("paths:\n  - docs\n  - records\n", ["docs", "records"]),
                            ("paths: [docs, 'null']\n", ["docs", "null"]), ('paths: ["docs"]  # a ! and << in a comment\n', ["docs"]),
                            ("# roots\npaths:\n- knowledge/decisions\n", ["knowledge/decisions"]), ("paths:\n- .kube-agents\n", [".kube-agents"]),
                            ("paths:\n", ["knowledge"]), ("paths: []\n", ["knowledge"]), ("# nothing\n", ["knowledge"]), ("", ["knowledge"])):
            with self.subTest(text=text):
                self.assertEqual(self.roots(text), (roots, False))


class AnIntentRootGitCantTakeIsLeftOut(unittest.TestCase):
    def test_a_root_with_a_nul_or_a_lone_surrogate_makes_the_roots_knowledge_and_uncertain(self):
        for bad in ('"a\\0b"', '"x\\ud800"'):
            with self.subTest(root=bad), tempfile.TemporaryDirectory() as tmp:
                repo = Repo(Path(tmp))
                repo.commit({".kube-agents/intent.yaml": f"paths:\n- {bad}\n- knowledge\n",
                             PLAN_PATH: plan_text()}, NOW - timedelta(days=8))
                files, left_out = ps.plan_files(ps.Git(repo.root, "HEAD", ps.time.monotonic() + 60))
                self.assertEqual(files, [PLAN_PATH])
                self.assertGreaterEqual(left_out, 1)

    def test_a_path_no_argv_can_carry_reads_as_unreadable(self):
        # intent.yaml's one shape refuses such a root before git is asked, so the guard is held here directly.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repo(Path(tmp))
            repo.commit({PLAN_PATH: plan_text()}, NOW)
            git = ps.Git(repo.root, "HEAD", ps.time.monotonic() + 60)
            for bad in ("a\0b", "x\ud800"):
                with self.subTest(path=bad):
                    self.assertIsNone(git.read(bad))


class TheGitReadsAreNotRepeated(unittest.TestCase):
    """One revision never changes, so a path is asked about once, and a missing folder is not listed."""

    def count(self, files):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repo(Path(tmp))
            repo.commit(files, NOW - timedelta(days=8))
            git = ps.Git(repo.root, "HEAD", ps.time.monotonic() + 60)
            asked = []
            run = git._run
            git._run = lambda *args: asked.append(args) or run(*args)
            ps.plan_files(git)
            return asked

    def test_no_knowledge_folder_costs_one_read_per_root_entry(self):
        asked = self.count({"README.md": "x\n"})
        # .kube-agents, then knowledge; knowledge/plan and knowledge/plans sit under a missing folder.
        self.assertEqual([args[-1] for args in asked], [".kube-agents", "knowledge"])

    def test_each_path_is_asked_once(self):
        asked = self.count({".kube-agents/intent.yaml": "paths: [docs/knowledge]\n",
                            "docs/knowledge/x.md": "x\n", "docs/knowledge/plans/a.md": "x\n"})
        specs = [args[-1] for args in asked if args[0] == "ls-tree"]
        self.assertEqual(len(specs), len(set(specs)), specs)
        self.assertNotIn("docs/knowledge/plan/", specs)  # no such folder: not listed
        self.assertIn("docs/knowledge/plans/", specs)


class TheManagedList(PlanCase):
    """plans and save take the managed repositories from vcs.py identity, never from the model."""

    def run_cmd(self, *argv, forge):
        return ps.run(list(argv), store_factory=lambda: self.fail("plans opens no store"),
                      now=lambda: NOW, forge_factory=lambda: forge)

    def test_the_command_line_takes_no_managed_list(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            ps.run(["plans", "--repo", str(self.repo.root), "--managed", "acme/gitops"], forge_factory=lambda: FakeForge())

    def test_a_repository_identity_doesnt_list_is_not_read(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        forge = FakeForge(BOTH_DONE, managed=("github.com/acme/other",))
        code, out = self.run_cmd("plans", "--repo", str(self.repo.root), forge=forge)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["plans"]["PLN-2026-014"]["gate"], "unknown")
        self.assertEqual(forge.calls, [("identity",)])

    def test_an_unreadable_managed_list_fails_the_review(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        forge = FakeForge(BOTH_DONE, managed=None)
        code, out = self.run_cmd("plans", "--repo", str(self.repo.root), forge=forge)
        self.assertEqual(code, 1)
        self.assertIn("identity", out["error"])
        store = FakeStore()
        tmp = Path(self._tmp.name)
        (tmp / "state.json").write_text(json.dumps(given()))
        code, _ = ps.run(["save", "--file", str(tmp / "state.json"), "--repo", str(self.repo.root)],
                         store_factory=lambda: store, now=lambda: NOW, forge_factory=lambda: forge)
        self.assertEqual(code, 1)
        self.assertIsNone(store.saved)

    def test_no_project_repository_asks_nothing(self):
        forge = FakeForge(managed=None)
        self.assertEqual(self.run_cmd("plans", forge=forge), (0, {"plans": {}, "changed": [], "lines": []}))
        self.assertEqual(forge.calls, [])


class TheIdentityRead(unittest.TestCase):
    """Forge.managed against a stand-in vcs.py: names kept as listed, anything unreadable refused."""

    def managed(self, script):
        with tempfile.TemporaryDirectory() as tmp:
            vcs = Path(tmp) / "vcs.py"
            vcs.write_text(script, encoding="utf-8")
            return ps.Forge(str(vcs)).managed()

    def test_names_are_kept_with_their_host_and_other_shapes_are_left_out(self):
        script = ("import json, sys\nassert sys.argv[1:] == ['identity', '--managed'], sys.argv\n"
                  "print(json.dumps({'managedRepositories': ['github.com/acme/gitops', 'gitlab.example.com/g/sub/p', 'acme', '/acme/x', 'github.com/acme/other']}))\n")
        self.assertEqual(self.managed(script), ["github.com/acme/gitops", "github.com/acme/other"])

    def test_anything_unreadable_is_refused_not_empty(self):
        for script in ("import sys\nsys.exit(3)\n", "print('not json')\n",
                       "import json, sys\nprint(json.dumps({'managedRepositories': ['github.com/acme/gitops']}))\nsys.exit(1)\n", "print('{}')\n",
                       "import json\nprint(json.dumps({'managedRepositories': 'acme/gitops'}))\n",
                       "import json\nprint(json.dumps({'managedRepositories': [1]}))\n"):
            with self.subTest(script=script), self.assertRaises(ps.ManagedUnreadable):
                self.managed(script)

    def test_an_empty_list_is_an_answer(self):
        self.assertEqual(self.managed("import json\nprint(json.dumps({'managedRepositories': []}))\n"), [])


class FakeStore:
    def __init__(self, current=None):
        self.state, self.saved = current or {}, None

    def current(self):
        return self.state

    def save(self, state, digest, now):
        self.saved = (state, digest)
        return ["state"]


class TheCommandLine(PlanCase):
    def run_cmd(self, *argv, store=None, forge=None):
        return ps.run(list(argv), store_factory=(lambda: store) if store else (lambda: self.fail("plans opens no store")),
                      now=lambda: NOW, forge_factory=lambda: forge or FakeForge(BOTH_DONE))

    def test_plans_prints_the_state_the_changes_and_their_lines(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        last = Path(self._tmp.name) / "last.json"
        repo = ["--repo", str(self.repo.root)]
        code, out = self.run_cmd("plans", *repo)
        self.assertEqual(code, 0, out)
        self.assertEqual(out, {"plans": MET, "changed": ["PLN-2026-014"], "lines": [MET_LINE]})
        last.write_text(json.dumps({"v": 1, "plans": MET}))
        self.assertEqual(self.run_cmd("plans", *repo, "--last", str(last)), (0, {"plans": MET, "changed": [], "lines": []}))
        last.write_text(json.dumps({}))
        self.assertEqual(self.run_cmd("plans", *repo, "--last", str(last))[1]["changed"], ["PLN-2026-014"])
        last.write_text("not json")
        self.assertEqual(self.run_cmd("plans", *repo, "--last", str(last))[0], 2)

    def test_save_reads_the_plans_itself(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        tmp = Path(self._tmp.name)
        (tmp / "state.json").write_text(json.dumps(given()))
        (tmp / "digest.md").write_text(digest())
        repo = ["--repo", str(self.repo.root)]
        store = FakeStore()
        code, out = self.run_cmd("save", "--file", str(tmp / "state.json"), "--digest", str(tmp / "digest.md"), *repo, store=store)
        self.assertEqual(code, 0, out)
        self.assertEqual(store.saved[0]["plans"], MET)
        # The digest saved and printed for the run to answer with carries save's plan line after the header.
        self.assertEqual((store.saved[1], out["digest"]), (digest(MET_LINE), digest(MET_LINE)))
        # The last saved state already holds that result: the plan didn't change, so its line isn't added.
        store = FakeStore(given(plans=MET))
        code, out = self.run_cmd("save", "--file", str(tmp / "state.json"), "--digest", str(tmp / "digest.md"), *repo, store=store)
        self.assertEqual((code, store.saved[1], out["digest"]), (0, digest(), digest()), out)
        # A digest with no room for the plan's line gets one that counts the changed plans.
        (tmp / "long.md").write_text(digest("- stalled: " + "x" * (ps.DIGEST_MAX_BYTES - 150)))
        store = FakeStore()
        code, out = self.run_cmd("save", "--file", str(tmp / "state.json"), "--digest", str(tmp / "long.md"), *repo, store=store)
        self.assertEqual((code, out["digest"].splitlines()[1]), (0, "- plan: 1 plans changed since the last review; ask me about them."), out)
        # The gate PR read differently at save time: save records what it read, not what the digest says.
        store = FakeStore()
        code, out = self.run_cmd("save", "--file", str(tmp / "state.json"), "--digest", str(tmp / "digest.md"), *repo,
                                 store=store, forge=FakeForge())
        self.assertEqual(code, 0, out)
        self.assertEqual(store.saved[0]["plans"], {"PLN-2026-014": {"phase": 1, "gate": "unknown"}})
        self.assertIn("gate unknown", out["digest"].splitlines()[1])
        # Without the repository, save reads no plans, calls no forge and writes no plans key; the digest is saved as before.
        forge = FakeForge(BOTH_DONE)
        store = FakeStore()
        code, out = self.run_cmd("save", "--file", str(tmp / "state.json"), "--digest", str(tmp / "digest.md"), store=store,
                                 forge=forge)
        self.assertEqual(code, 0, out)
        self.assertNotIn("plans", store.saved[0])
        self.assertEqual(forge.calls, [])
        self.assertEqual((store.saved[1], out["digest"]), (digest(), digest()))
        # A silent run prints no digest.
        store = FakeStore()
        code, out = self.run_cmd("save", "--file", str(tmp / "state.json"), store=store, forge=forge)
        self.assertEqual((code, store.saved[1]), (0, None), out)
        self.assertNotIn("digest", out)

    def test_an_incomplete_read_keeps_the_plans_through_the_command_line(self):
        # The run's completeness has to reach save and plans: a --repo that isn't a directory keeps the last plans.
        tmp = Path(self._tmp.name)
        gone = ["--repo", str(tmp / "no-clone")]
        (tmp / "state.json").write_text(json.dumps(given(plans=MET)))
        (tmp / "digest.md").write_text(digest())
        store = FakeStore(given(plans=MET))
        code, out = self.run_cmd("save", "--file", str(tmp / "state.json"), "--digest", str(tmp / "digest.md"), *gone, store=store)
        self.assertEqual(code, 0, out)
        self.assertEqual(store.saved[0]["plans"], MET)
        last = tmp / "last.json"
        last.write_text(json.dumps({"v": 1, "plans": MET}))
        self.assertEqual(self.run_cmd("plans", *gone, "--last", str(last)), (0, {"plans": MET, "changed": [], "lines": []}))


class AnUnreadPlanIsNotReportedAgain(PlanCase):
    def test_a_run_that_cant_read_a_plan_keeps_it_and_the_next_full_run_reports_nothing(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        first, complete = ps.plan_read(self.repo.root, MANAGED, FakeForge(MERGED_310))
        self.assertTrue(complete)
        saved = ps.plans_report(first, {})
        self.assertEqual(saved["changed"], ["PLN-2026-014"])

        class Unreadable(ps.Git):
            def read(self, path):
                return None if path == PLAN_PATH else super().read(path)

        err = io.StringIO()
        with redirect_stderr(err):
            second, complete = ps.plan_read(self.repo.root, MANAGED, FakeForge(MERGED_310), git_for=Unreadable)
        self.assertEqual((second, complete), ({}, False))
        kept = ps.plans_report(second, saved["plans"], complete)
        self.assertEqual((kept["plans"], kept["changed"]), (saved["plans"], []))
        third, complete = ps.plan_read(self.repo.root, MANAGED, FakeForge(MERGED_310))
        self.assertEqual(ps.plans_report(third, kept["plans"], complete)["changed"], [])

    def test_a_repository_path_that_isnt_a_directory_is_an_incomplete_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(ps.plan_read(Path(tmp) / "not-cloned", MANAGED, FakeForge()), ({}, False))

    def test_a_bound_reached_mid_read_is_an_incomplete_read(self):
        second = "knowledge/plan/PLN-2026-015.md"
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY), second: plan_text(PR_ONLY, plan_id="PLN-2026-015")}, NOW - timedelta(days=8))

        class Budget(ps.Git):
            def read(self, path):
                if path == second:
                    raise ps.TooMany("the git budget")
                return super().read(path)

        err = io.StringIO()
        with redirect_stderr(err):
            found, complete = ps.plan_read(self.repo.root, MANAGED, FakeForge(MERGED_310), git_for=Budget)
        self.assertEqual((list(found), complete), (["PLN-2026-014"], False))

    def test_too_many_plan_files_is_an_incomplete_read(self):
        self.repo.commit({PLAN_PATH: plan_text(PR_ONLY)}, NOW - timedelta(days=8))
        err = io.StringIO()
        with mock.patch.object(ps, "GIT_CALLS_MAX", 1), redirect_stderr(err):
            self.assertEqual(ps.plan_read(self.repo.root, MANAGED, FakeForge(MERGED_310)), ({}, False))


class TheRecordSetMatchesTheCuratorsIndex(unittest.TestCase):
    """tests/data/project_record_set.json: Go's TestProjectRecordsMatchTheSharedRows runs the same rows
    through the snapshot unpack and projectRecords."""

    def test_each_row_indexes_the_same_ids_and_statuses(self):
        cases = json.loads(RECORD_SET_ROWS.read_text(encoding="utf-8"))["cases"]
        self.assertGreaterEqual(len(cases), 20)
        for case in cases:
            with self.subTest(case["name"]), tempfile.TemporaryDirectory() as tmp:
                repo = Repo(Path(tmp) / "repo")
                files = dict(case["files"])
                if case.get("intent") is not None:
                    files[".kube-agents/intent.yaml"] = case["intent"]
                for rel, target in case.get("links", {}).items():
                    path = repo.root / rel
                    path.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(target, path)
                repo.commit(files, NOW - timedelta(days=1))
                got = ps.record_set(ps.Git(repo.root))
                if case.get("unknown"):
                    self.assertTrue(got.unknown)
                    continue
                self.assertFalse(got.unknown)
                uncertain = set(case.get("uncertain", []))
                self.assertEqual(got.uncertain, uncertain)
                self.assertEqual({k: v for k, v in got.statuses.items() if k not in uncertain},
                                 {k: v for k, v in case["indexed"].items() if k not in uncertain})

    def test_frontmatter_that_isnt_utf8_is_never_met(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repo(Path(tmp) / "repo")
            path = repo.root / "knowledge" / "decision" / "DEC-2026-001.md"
            path.parent.mkdir(parents=True)
            path.write_bytes(active_lesson(lesson_id="DEC-2026-001").replace("type: lesson", "type: decision")
                             .replace("title: t", "title: t\xff").encode("latin-1"))
            repo.git("add", "-A")
            repo.git("commit", "-q", "-m", "x", when=NOW)
            self.assertEqual(ps.record_set(ps.Git(repo.root)).active("DEC-2026-001"), ps.GATE_UNKNOWN)

    def test_a_tree_that_may_not_fit_one_snapshot_is_unknown(self):
        # Past the broker's ceiling or the curator's read bound the curator narrows the snapshot or fails, so
        # nothing is told. The bound that binds first is the answer: the tar as base64 text, in JSON.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repo(Path(tmp) / "repo")
            repo.commit({"knowledge/lesson/LES-2026-020.md": active_lesson(), "images/a.png": "x" * 3000}, NOW)
            git = ps.Git(repo.root)
            tar, _ = ps.snapshot_measure(git._run("ls-tree", "-r", "-t", "-z", "--format=%(objectmode) %(objectsize) %(path)", git.rev))
            body = -(-tar // 3) * 4 + ps._SNAPSHOT_JSON_BYTES  # the answer: base64 text in JSON
            for limit, want in ((body, ps.GATE_MET), (body - 1, ps.GATE_UNKNOWN)):
                with self.subTest(limit=limit), mock.patch.object(ps, "SNAPSHOT_BYTES_MAX", limit):
                    self.assertEqual(ps.record_set(ps.Git(repo.root)).active("LES-2026-020"), want)

    def test_the_snapshot_measure_is_the_brokers(self):
        sys.path.insert(0, str(HERE.parents[1] / "platform" / "scripts"))
        write_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
        try:
            import vcs_broker  # noqa: PLC0415
        finally:
            sys.path.pop(0)
            sys.dont_write_bytecode = write_bytecode
        long = "d/" + "n" * 140
        listing = "\0".join([
            "040000 - knowledge", "040000 - " + long, "040000 - " + "e" * 100, "040000 - " + "f" * 99, "100644 3000 knowledge/a.md", "100755 0 run.sh",
            f"100644 511 {long}/x.md", "120000 150 knowledge/link", "120000 9 short-link", "160000 - vendor/sub",
            "100644 513 \u00fcnicode-" + "\u00e9" * 60 + ".md"])
        # The tar pads to a 10240-byte record, which can hide a difference: a filler file swept across a
        # whole record makes any difference of a block cross a record boundary somewhere.
        for filler in range(0, 10240 + 1, 128):
            with self.subTest(filler=filler):
                both = f"{listing}\x00100644 {filler} filler\x00"
                self.assertEqual(ps.snapshot_measure(both), (vcs_broker._tar_bytes(both), vcs_broker._unpacked_bytes(both)))

    def test_records_the_proposal_template_writes_are_plain_and_read_as_written(self):
        # unknown has to stay the exception: a record record-proposal renders, once merged active, is in the
        # plain form, whatever its title holds.
        titles = ["checkout-api: start-up probe before liveness", "Don't scale prod below 3 replicas!", "Use ! sparingly",
                  "ratio << 1", 'Use `kubectl rollout` - not "edit"', "50% of nodes # drained", "Ünïcode tïtle ✓",
                  "a: b: c", "- leading dash", "[bracketed] {braced}", "Retire LES-2026-001's advice"]
        scopes = [{"resources": ["Deployment/shop/checkout-api"]}, {"paths": ["apps/checkout/**"]}, {"checks": ["probe-order"]}]
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repo(Path(tmp) / "repo")
            files, ids = {}, []
            for n, title in enumerate(titles):
                for kind, prefix in (("lesson", "LES"), ("decision", "DEC")):
                    record_id = f"{prefix}-2026-{100 + 2 * n + (kind == 'decision'):03d}"
                    out = ps.proposal(kind=kind, record_id=record_id, title=title, sources=[{"type": "pr", "ref": "acme/infra#56"}],
                                      managed=["acme/infra"], project_repo="acme/records", branch="main", body="Body.\n",
                                      today="2026-12-07", scope=scopes[n % 3])
                    text = out["file"].replace("status: proposed", "status: active")
                    if kind == "lesson":
                        text = text.replace("\nsources:\n", "\nevidence:\n  pull_request: acme/infra#56\nsources:\n", 1)
                    files[out["path"]] = text
                    ids.append(record_id)
            repo.commit(files, NOW)
            got = ps.record_set(ps.Git(repo.root))
            self.assertEqual((got.unknown, got.uncertain), (False, set()))
            self.assertEqual({record_id: got.active(record_id) for record_id in ids}, dict.fromkeys(ids, ps.GATE_MET))


if __name__ == "__main__":
    unittest.main()
