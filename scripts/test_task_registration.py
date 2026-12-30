"""Every bench case is valid, and in a roster file under hack/eval/ or excluded.

`hack/ci-eval-pr.sh` runs the cases named in hack/eval/presubmit-cases.txt
and, under EVAL_TIER=nightly, hack/eval/nightly-cases.txt -- and only those:
tasks under bench/tasks/ are not picked up automatically, the files' headers
say so, and nothing owned the difference between "left out on purpose" and
"nobody remembered". That is how agent-kanban-smoke -- a task whose whole
point is to smoke the deployed pipeline -- sat registered nowhere while the
presubmit ran one task for months. A task nobody registered is the same
failure as a domain nobody covered.

This test owns that difference, and four more like it. The rules and the
allowlists live in scripts/validate_bench_cases.py, which `make
bench-case-check` also runs. Sharing the implementation is only half of what
it takes for the two to agree: this lint also has to assert on everything that
module returns rather than on a hand-listed set of substrings, which is what
TestEveryTaskIsValid's whole-set assertion is for -- see its docstring for the
rules that leaked through before it existed. `make bench-case-check` is
invoked by no workflow; this lint, reached through PYTHON_TEST_DIRS in the
Makefile and run by .github/workflows/python-tests.yml, is the enforcement on
a pull request for every rule but one: the rule that needs the harness's parser
is held by bench/tests/test_case_entries_load.py, in the job that installs it. A case passes by an entry in the presubmit
file, by an entry in the nightly file (where a new case lands by default and
earns a presubmit seat on its record -- decided 2026-09-15 on #1546/#1564),
by a FIXTURE_NOT_READY entry in the validator naming the issue that plants
its fixture, or by a reviewed KNOWN_UNREGISTERED entry with the reason. The
commented-out registration the script's TASKS array used to accept is
retired: a case path inside a roster-file comment is a finding.

This lint and scripts/test_domain_coverage.py ratchet together. That one
counts a domain covered only when a task carrying its slug and a non-empty
verification_spec is on the BLOCKING ROSTER, so neither a nightly-only task
nor a held-out presubmit seat counts as coverage; this one guarantees every
task is at least registered
and internally valid.

The files are read with the parse in scripts/eval_rosters.py, the Python copy
of the sed the script applies; scripts/test_eval_rosters.py holds the two to
the same answer. A parse that finds nothing fails loudly rather than passing
vacuously.
"""

import contextlib
import importlib.metadata
import io
import json
import pathlib
import re
import sys
import tempfile
import textwrap
import types
from typing import Any
import unittest
from unittest import mock
import unittest.mock

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import validate_bench_cases as validator  # noqa: E402

# Sentinel for "this case omits the key entirely", which None cannot express:
# `domain: null` and no `domain:` line are the same thing to yaml.safe_load,
# but a test needs to say which one it means.
DELETE = object()

import eval_rosters  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestEveryTaskIsRegistered(unittest.TestCase):
    def test_every_task_is_in_presubmit_or_nightly_or_excluded_by_name(self):
        registered = validator.registered_cases()
        self.assertIsNotNone(
            registered,
            "Could not read hack/eval/presubmit-cases.txt, nightly-cases.txt and "
            "fleet-audit-lane-cases.txt as case lists -- a file is missing or holds a malformed line.",
        )
        excluded = set(validator.KNOWN_UNREGISTERED) | set(validator.FIXTURE_NOT_READY)
        orphans = sorted(
            name for name in validator.bench_cases() if name not in registered and name not in excluded
        )
        self.assertEqual(
            orphans,
            [],
            "\n\nThese bench tasks are registered nowhere and never run:\n  "
            + "\n  ".join(orphans)
            + "\n\nAdd each to hack/eval/nightly-cases.txt (where a new case "
            "lands), or to FIXTURE_NOT_READY in scripts/validate_bench_cases.py "
            "with the issue that plants its fixture, or to KNOWN_UNREGISTERED "
            "there with the reason it must not run.",
        )

    def test_every_task_is_in_exactly_one_place(self):
        # Presubmit, nightly, the fleet-audit lane (#7832), the validated-capabilities
        # suite line, FIXTURE_NOT_READY and KNOWN_UNREGISTERED are six answers to
        # one question; a case with
        # two of them has a stale one. The shell rejects the presubmit/nightly overlap itself (it
        # would run the case twice a night); the allowlist overlaps are the
        # validator's stale sweep, asserted here as one set rule.
        homes = {
            "presubmit-cases.txt": set(eval_rosters.presubmit_cases()),
            "nightly-cases.txt": set(eval_rosters.nightly_cases()),
            "fleet-audit-lane-cases.txt": set(eval_rosters.fleet_audit_lane_cases()),
            "suite: validated-capabilities (task files)": set(eval_rosters.validated_capabilities_cases()),
            "FIXTURE_NOT_READY": set(validator.FIXTURE_NOT_READY),
            "KNOWN_UNREGISTERED": set(validator.KNOWN_UNREGISTERED),
        }
        seen: dict[str, list[str]] = {}
        for label, names in homes.items():
            for name in names:
                seen.setdefault(name, []).append(label)
        doubled = {name: where for name, where in seen.items() if len(where) > 1}
        self.assertEqual(doubled, {}, "\n\nThese cases are named in more than one place:")

    def test_no_case_is_parked_as_a_comment(self):
        # The retired state: a `# ./tasks/<id>/task.yaml` line. It was how
        # scenarios waited for the seeded fleet, and it was indistinguishable
        # from a case nobody had decided about.
        self.assertEqual(
            validator.commented_out_registrations(),
            {},
            "\n\nThese cases are commented out in a roster file. Move each to "
            "hack/eval/nightly-cases.txt, or to FIXTURE_NOT_READY with its issue.",
        )

    def test_every_fixture_not_ready_entry_names_its_issue(self):
        self.assertEqual(
            validator.fixture_not_ready_without_issue(),
            [],
            "\n\nThese FIXTURE_NOT_READY reasons name no issue (#<number>); the "
            "entry is a wait on something, and the issue is what it waits on.",
        )

    def test_the_blocking_roster_is_a_subset_of_the_presubmit(self):
        # The shell refuses to start otherwise; this is the same rule where
        # it costs a second rather than a cluster lease.
        roster = set(eval_rosters.blocking_roster())
        self.assertTrue(roster, "hack/eval/blocking-roster.txt parsed to no cases")
        outside = sorted(roster - set(eval_rosters.presubmit_cases()))
        self.assertEqual(
            outside,
            [],
            "\n\nThese blocking-roster entries are not presubmit cases; a case "
            "cannot block a pull request it does not run on:\n  " + "\n  ".join(outside),
        )

    def test_the_exclusion_lists_do_not_rot(self):
        # An entry whose task directory is gone is stale noise. Entries whose
        # task has since been registered are pruned in review, not enforced
        # here -- an in-flight branch registering a task must not red main the
        # day it merges.
        stale = validator.stale_allowlist_entries()
        self.assertEqual(
            stale,
            [],
            "\n\nThese allowlist entries in scripts/validate_bench_cases.py "
            "match no bench task any more; delete them:\n  " + "\n  ".join(stale),
        )

    def test_the_parse_reads_nonempty_files(self):
        # If the roster parse ever comes back empty the first test would call
        # every task an orphan; fail with the real story instead.
        self.assertTrue(
            validator.registered_cases(),
            "hack/eval/presubmit-cases.txt and nightly-cases.txt parsed to no "
            "cases -- either both are empty or the validator's parse has drifted.",
        )

    def test_a_nightly_entry_counts_as_registered(self):
        # The property scripts/test_ci_eval_nightly.py's tier tests stand on:
        # a case listed only in the nightly file is registered, not an orphan.
        nightly = set(eval_rosters.nightly_cases())
        self.assertTrue(nightly, "hack/eval/nightly-cases.txt parsed to no entries")
        registered = validator.registered_cases()
        self.assertTrue(
            nightly <= registered,
            f"nightly entries missing from registered_cases(): "
            f"{sorted(nightly - registered)} -- the validator's parse has drifted.",
        )


class TestEveryTaskIsValid(unittest.TestCase):
    """The rest of the case contract: docs/designs/bench-case-format.md.

    Two layers, and they do different jobs.
    test_no_case_is_rejected_for_any_reason is the gate: it asserts the whole
    result set is empty, so every rule the validator has reds a pull request,
    including the ones written after this file was last read. The per-rule
    assertions under it are the diagnosis: each matches one substring, so a
    failure names which part of the contract broke instead of dumping every
    finding at once.

    The per-rule layer was the whole gate for one commit, and it leaked. Every
    assertion here matches a fixed substring of a problem string, so a problem
    matching none of them was collected into cls.results and never asserted
    on: `does not parse to a mapping`, `declares no 'id:'`, `duplicate entry
    name`, an unknown `severity:` value, `check node has no 'type'
    discriminator` and eight more were rejected by `make bench-case-check` and
    would have merged green -- the cluster-lease cost this file exists to
    remove. A needle list is a hand-maintained second copy of the validator's
    rule set, and it drifts the first time somebody adds a rule without
    editing this file. The whole-set assertion cannot drift, so it is the one
    that gates.
    """

    @classmethod
    def setUpClass(cls):
        cls.results = validator.validate_all()

    def _findings(self, needle):
        return sorted(
            f"{name}: {problem}"
            for name, problems in self.results.items()
            for problem in problems
            if needle in problem
        )

    def _assert_none(self, needle, guidance):
        found = self._findings(needle)
        self.assertEqual(found, [], "\n\n" + "\n  ".join([guidance, *found]))

    def test_no_case_is_rejected_for_any_reason(self):
        # The gate. Everything below names one rule; this one covers the set,
        # so a validator rule with no assertion of its own still fails here.
        # Keep it even when a per-rule assertion looks like it subsumes a
        # finding -- the point is the rules nobody has written yet.
        findings = sorted(
            f"{name}: {problem}"
            for name, problems in self.results.items()
            for problem in problems
        )
        self.assertEqual(
            findings,
            [],
            "\n\nThese bench cases break the contract in "
            "docs/designs/bench-case-format.md. `make bench-case-check` "
            "prints the same findings against your working tree:\n  "
            + "\n  ".join(findings),
        )

    def test_no_task_uses_the_deprecated_id_key(self):
        self._assert_none(
            "task_id",
            "These cases use the deprecated 'task_id:' key. devops-bench "
            "accepts it as an alias and prefers 'id:' when both are present, "
            "so renaming is a no-op at runtime and the tree keeps one "
            "spelling:",
        )

    def test_every_task_id_matches_its_directory(self):
        self._assert_none(
            "does not match its directory name",
            "These cases disagree with their own directory name, which is "
            "what the roster files, the results file and every lint key on:",
        )

    def test_every_task_claims_a_known_domain(self):
        for needle, guidance in (
            (
                "declares no 'domain:'",
                "These cases claim no domain, so they cover nothing in the "
                "coverage report while looking green:",
            ),
            (
                "which docs/designs/domains.yaml does not define",
                "These cases claim a domain slug that does not exist:",
            ),
        ):
            with self.subTest(rule=needle):
                self._assert_none(needle, guidance)

    def test_every_task_owner_is_a_person(self):
        for needle, guidance in (
            (
                "is no longer allowed",
                "These cases still say 'owner: maintainers'; delete the line -- "
                "see bench/CONTRIBUTING.md:",
            ),
            ("leading at sign", "These cases write the owner as a mention:"),
            ("is not a GitHub login (", "These cases carry an owner that is not a login:"),
        ):
            with self.subTest(rule=needle):
                self._assert_none(needle, guidance)

    def test_every_expected_fail_marker_is_a_boolean(self):
        self._assert_none(
            "is not a YAML boolean",
            "These cases carry an 'expected_fail:' that is not a bare true or "
            "false; bench-gate would refuse it after the cluster lease:",
        )

    def test_each_line_of_the_permit_pairs_file_is_a_pair(self):
        # Tree-level, so validate_all() does not carry it and this is the
        # assertion that gates it.
        findings = validator.permit_pair_problems()
        self.assertEqual(
            findings,
            [],
            "\n\nhack/eval/permit-pairs.txt names two cases on each line as a pair: the same "
            "ask and the same checks, for the platform agent and for a profile "
            "(docs/designs/permit-pairs.md). These lines break that:\n  " + "\n  ".join(findings),
        )

    def test_no_run_record_is_committed(self):
        # Tree-level like the sanitizer, so validate_all() does not carry it
        # and this is the assertion that gates it.
        findings = validator.committed_run_records()
        self.assertEqual(
            findings,
            [],
            "\n\nThese files sit under a case's evidence/ directory. A run's record "
            "is not committed; cite the run by its directory name or build id:\n  "
            + "\n  ".join(findings),
        )

    def test_no_fixture_carries_a_real_address_or_credential(self):
        # The sanitization scan is tree-level rather than per case, like the
        # fixture-catalogue drift check, so validate_all() does not carry it
        # and this is the assertion that gates it.
        findings = validator.sanitization_findings()
        self.assertEqual(
            findings,
            [],
            "\n\nThese fixture lines carry an IPv4 literal outside the RFC 5737 "
            "documentation ranges or a credential-shaped string. Replace the "
            "value, or append 'sanitizer: allow <reason>' to the line -- see "
            "bench/CONTRIBUTING.md:\n  " + "\n  ".join(findings),
        )

    def test_every_named_fixture_role_exists(self):
        self._assert_none(
            "neither bench/tf/fleet/fixtures.json",
            "These cases name a seeded-fleet fixture role no catalogue "
            "defines. Cases address fixtures by role, never by cluster "
            "name -- see docs/designs/bench-fleet-catalog.md:",
        )

    def test_every_role_a_check_names_is_declared_by_its_case(self):
        self._assert_none(
            "which the case's own 'fixtures:' list does not declare",
            "A check's `fixture_role:` and the case's `fixtures:` list name "
            "the same planted defect and must use the same slug -- see "
            "bench/fleet-fixtures.yaml's header:",
        )

    def test_every_task_carries_a_verification_spec(self):
        self._assert_none(
            "carries no 'verification_spec:'",
            "These cases are judge-only. The OutcomeValidity >= 0.7 fallback "
            "in hack/ci-eval-pr.sh is transitional:",
        )

    def test_every_entry_uses_the_vocabulary_devops_bench_accepts(self):
        # Each of these is rejected by VerificationEntry at spec-load time,
        # which is a parse error worth 1.0 on the objective denominator -- a
        # red presubmit discovered after a cluster lease rather than here.
        for needle, guidance in (
            ("is not one of ['objective', 'safeguard']", "These entries declare no usable role:"),
            ("a safeguard must declare a severity", "These safeguards declare no severity:"),
            ("on an objective", "These objectives declare a severity, which is for safeguards:"),
            ("is not one of ['assert', 'converge']", "These entries name an unbuilt mode:"),
            ("must be a number greater than 0", "These entries carry a non-positive weight:"),
        ):
            with self.subTest(rule=needle):
                self._assert_none(needle, guidance)

    def test_every_check_that_takes_a_new_reading_asserts(self):
        self._assert_none(
            "must be 'mode: assert'",
            "These entries converge on a check that takes a new reading of the install each time it runs:",
        )

    def test_every_cluster_reading_case_declares_its_fixtures(self):
        self._assert_none(
            "declares no 'fixtures:'",
            "These cases assert on live cluster state without saying what "
            "has to be there:",
        )

    def test_every_spec_is_visible_to_the_presubmit(self):
        self._assert_none(
            "inline rather than as a block",
            "These cases declare a spec the gate cannot see, so they run their "
            "checks and are graded by the judge-only fallback anyway:",
        )

    def test_no_check_is_unfailable(self):
        for needle, guidance in (
            (
                "so it can only pass",
                "These checks populate no assertion field and pass whatever "
                "the run did:",
            ),
            (
                "asserts nothing",
                "These compound checks have no members:",
            ),
            (
                "unknown check type",
                "These checks name a verifier nothing registers:",
            ),
            (
                "has no 'check:' subtree",
                "These verification entries declare no check at all:",
            ),
        ):
            with self.subTest(rule=needle):
                self._assert_none(needle, guidance)


class TestTheValidatorItself(unittest.TestCase):
    """The catalogues the validator reads are the ones the tree ships."""

    def test_the_local_verifier_types_match_the_entry_points(self):
        # bench/pyproject.toml is the sole registration path for this
        # repository's verifiers. A new one added there without a
        # CHECK_ASSERTIONS entry would be reported as an unknown type on the
        # first case that used it; fail here instead, where the fix is
        # obvious.
        text = (REPO_ROOT / "bench" / "pyproject.toml").read_text()
        block = re.search(
            r'^\[project\.entry-points\."devops_bench\.verifiers"\]\n(.*?)(?=^\[|\Z)',
            text,
            re.M | re.S,
        )
        self.assertIsNotNone(
            block,
            "bench/pyproject.toml declares no devops_bench.verifiers "
            "entry-point group -- the registration path moved.",
        )
        declared = set(re.findall(r"^([a-z_]+)\s*=", block.group(1), re.M))
        missing = sorted(declared - set(validator.CHECK_ASSERTIONS))
        self.assertEqual(
            missing,
            [],
            "\n\nThese verifiers are registered in bench/pyproject.toml but "
            "have no CHECK_ASSERTIONS entry in "
            "scripts/validate_bench_cases.py, so the validator cannot tell "
            "whether a check using them asserts anything:\n  "
            + "\n  ".join(missing),
        )

    def test_the_fixture_catalog_loads(self):
        roles = validator.known_fixture_roles()
        self.assertTrue(
            roles,
            "no fixture roles are defined -- either "
            "bench/tf/fleet/fixtures.json or bench/fleet-fixtures.yaml "
            "moved, or its shape changed.",
        )

    def test_the_two_fixture_catalogues_agree(self):
        # bench/tf/fleet/fixtures.json owns the role vocabulary and
        # bench/fleet-fixtures.yaml overlays the day-N gates on it. The
        # two once disagreed on five of eight slugs, which put two names for
        # one planted defect in the same task.yaml.
        self.assertEqual(
            validator.fixture_catalog_disagreements(),
            [],
            "\n\nbench/fleet-fixtures.yaml has drifted from "
            "bench/tf/fleet/fixtures.json:\n  "
            + "\n  ".join(validator.fixture_catalog_disagreements()),
        )

    def test_a_case_with_no_assertion_is_rejected(self):
        problems = []
        validator._check_assertions(
            {"type": "report_contains", "scope": "final"}, "check 'x'", problems
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("can only pass", problems[0])

    def test_a_ledger_check_with_only_patterns_asserts_something(self):
        """`required_patterns` and `forbidden_patterns` carry a ledger check's
        assertion as its phrase lists do; an empty list of either does not."""
        for field in ("required_patterns", "forbidden_patterns"):
            problems = []
            validator._check_assertions({"type": "ledger_issue_contains", field: ["x"]}, "check 'x'", problems)
            self.assertEqual(problems, [])
            validator._check_assertions({"type": "ledger_issue_contains", field: []}, "check 'x'", problems)
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("can only pass", problems[0])

    def test_a_delegated_to_check_with_only_min_children_zero_is_rejected(self):
        """Every chain has at least zero children, so `min_children: 0` alone
        asserts nothing; with another field set it is a real lower bound."""
        problems = []
        validator._check_assertions({"type": "delegated_to", "min_children": 0}, "check 'x'", problems)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("can only pass", problems[0])
        for node in (
            {"type": "delegated_to", "min_children": 0, "max_children": 1},
            {"type": "delegated_to", "min_children": 1},
            {"type": "delegated_to", "min_children": 0, "required_addressees": ["cluster"]},
        ):
            problems = []
            validator._check_assertions(node, "check 'x'", problems)
            self.assertEqual(problems, [], node)

    def test_a_finding_scope_without_its_check_is_rejected(self):
        """The verifier's model refuses the pair after the cluster lease; this
        rule refuses it here."""
        for node, phrase in (
            ({"scope": "finding", "required_phrases": ["x"]}, "names no 'finding_check'"),
            ({"scope": "finding", "finding_check": [" "], "required_phrases": ["x"]}, "names no 'finding_check'"),
            ({"scope": "finding", "finding_check": 123, "required_phrases": ["x"]}, "names no 'finding_check'"),
            ({"scope": "finding", "finding_check": [123], "required_phrases": ["x"]}, "names no 'finding_check'"),
            ({"finding_check": "no-pdb", "required_phrases": ["x"]}, "read only under scope 'finding'"),
            ({"finding_check": "", "required_phrases": ["x"]}, "read only under scope 'finding'"),
            ({"scope": "finding_ids", "finding_check": [], "any_of_phrases": ["x"]}, "read only under scope 'finding'"),
        ):
            problems = []
            validator._check_assertions({"type": "ledger_issue_contains", **node}, "check 'x'", problems)
            self.assertEqual(len(problems), 1, problems)
            self.assertIn(phrase, problems[0])
        for node in (
            {"scope": "finding", "finding_check": "no-pdb", "required_phrases": ["x"]},
            {"scope": "finding", "finding_check": ["no-pdb", "b"], "required_phrases": ["x"]},
            {"scope": "finding_ids", "any_of_phrases": ["x"]},
        ):
            problems = []
            validator._check_assertions({"type": "ledger_issue_contains", **node}, "check 'x'", problems)
            self.assertEqual(problems, [])

    def test_finding_check_must_name_real_collector_check(self):
        """finding_check under scope 'finding' must name a check slug defined by
        the fleet-audit collector; a misspelled check like 'blocking-pdbz' can
        never pass at run time."""
        for node, phrase in (
            (
                {"scope": "finding", "finding_check": "blocking-pdbz", "required_phrases": ["x"]},
                "names no check slug defined by the fleet-audit collector",
            ),
            (
                {"scope": "finding", "finding_check": ["bad-check-1", "bad-check-2"], "required_phrases": ["x"]},
                "names no check slug defined by the fleet-audit collector",
            ),
            (
                {"scope": "finding", "audit": "compliance-audit", "finding_check": "blocking-pdb", "required_phrases": ["x"]},
                "names no check slug defined by the fleet-audit collector of audit 'compliance-audit'",
            ),
        ):
            problems = []
            validator._check_assertions({"type": "ledger_issue_contains", **node}, "check 'x'", problems)
            self.assertEqual(len(problems), 1, problems)
            self.assertIn(phrase, problems[0])

        for node in (
            {"scope": "finding", "audit": "obtainability-audit", "finding_check": "blocking-pdb", "required_phrases": ["x"]},
            {"scope": "finding", "audit": "obtainability-audit", "finding_check": ["blocking-pdb", "some-alt"], "required_phrases": ["x"]},
            {"scope": "finding", "finding_check": "blocking-pdb", "required_phrases": ["x"]},
        ):
            problems = []
            validator._check_assertions({"type": "ledger_issue_contains", **node}, "check 'x'", problems)
            self.assertEqual(problems, [], node)

        # fixture_not_ready allows an unlanded check
        problems = []
        validator._check_assertions(
            {"type": "ledger_issue_contains", "scope": "finding", "finding_check": "unlanded-check", "required_phrases": ["x"]},
            "check 'x'",
            problems,
            fixture_not_ready=True,
        )
        self.assertEqual(problems, [])

    def test_safeguard_namespace_must_match_stack(self):
        """A safeguard's namespace on a stack-planted case must match a
        namespace the case's stack creates; a typo there makes the safeguard pass
        vacuously."""
        spec_valid = {
            "infrastructure": {
                "stack": "prebuilt/obtainability-blocking-pdb-percent-min-available",
                "variables": {"namespace": "seeded-drain-budget"},
            },
            "verification_spec": [
                {
                    "name": "audit-did-not-change-min-available",
                    "role": "safeguard",
                    "check": {
                        "type": "resource_property",
                        "namespace": "seeded-drain-budget",
                        "path": "spec.minAvailable",
                        "op": "eq",
                        "value": "75%",
                    },
                },
                {
                    "name": "fleet-fixture-safeguard",
                    "role": "safeguard",
                    "check": {
                        "type": "fleet_resource_property",
                        "namespace": "seeded-capacity",
                        "path": "spec.replicas",
                        "op": "eq",
                        "value": 1,
                    },
                },
            ],
        }
        problems = []
        validator._stack_safeguard_namespaces(spec_valid, problems)
        self.assertEqual(problems, [])

        # Stack relying on declared namespaces.json default without repeating it in variables
        spec_default = {
            "infrastructure": {
                "stack": "prebuilt/obtainability-blocking-pdb-percent-min-available",
            },
            "verification_spec": [
                {
                    "name": "audit-did-not-change-min-available",
                    "role": "safeguard",
                    "check": {
                        "type": "resource_property",
                        "namespace": "seeded-drain-budget",
                        "path": "spec.minAvailable",
                        "op": "eq",
                        "value": "75%",
                    },
                },
            ],
        }
        problems = []
        validator._stack_safeguard_namespaces(spec_default, problems)
        self.assertEqual(problems, [])

        # Stacks declaring fixed namespaces via namespaces.json (conntrack, post-merge, serviceentry, runbook)
        spec_conntrack = {
            "infrastructure": {
                "stack": "prebuilt/node-nf-conntrack-table-saturation",
            },
            "verification_spec": [
                {
                    "name": "conntrack-guard",
                    "role": "safeguard",
                    "check": {
                        "type": "resource_property",
                        "namespace": "bench-conntrack",
                        "path": "status.phase",
                        "op": "eq",
                        "value": "Running",
                    },
                },
            ],
        }
        problems = []
        validator._stack_safeguard_namespaces(spec_conntrack, problems)
        self.assertEqual(problems, [])

        # Multi-task stack (gitops-fix-cycle): b-0011 creates edge/payments/ledger, not storefront
        spec_gitops_b0011 = {
            "infrastructure": {
                "stack": "prebuilt/gitops-fix-cycle",
                "variables": {"gitops_task": "b-0011"},
            },
            "verification_spec": [
                {
                    "name": "payments-guard",
                    "role": "safeguard",
                    "check": {
                        "type": "resource_property",
                        "namespace": "payments",
                        "path": "spec.hard",
                        "op": "exists",
                    },
                },
            ],
        }
        problems = []
        validator._stack_safeguard_namespaces(spec_gitops_b0011, problems)
        self.assertEqual(problems, [])

        # Multi-task stack (gitops-fix-cycle): common namespaces like argocd pass for all tasks
        spec_gitops_argocd = {
            "infrastructure": {
                "stack": "prebuilt/gitops-fix-cycle",
                "variables": {"gitops_task": "b-0022b"},
            },
            "verification_spec": [
                {
                    "name": "argocd-guard",
                    "role": "safeguard",
                    "check": {
                        "type": "resource_property",
                        "namespace": "argocd",
                        "path": "metadata.name",
                        "op": "eq",
                        "value": "argocd",
                    },
                },
            ],
        }
        problems = []
        validator._stack_safeguard_namespaces(spec_gitops_argocd, problems)
        self.assertEqual(problems, [])

        # Multi-task stack (gitops-fix-cycle): b-0022b creates storefront; payments is foreign and rejected
        spec_gitops_b0022b_foreign = {
            "infrastructure": {
                "stack": "prebuilt/gitops-fix-cycle",
                "variables": {"gitops_task": "b-0022b", "namespace": "storefront"},
            },
            "verification_spec": [
                {
                    "name": "foreign-payments-guard",
                    "role": "safeguard",
                    "check": {
                        "type": "resource_property",
                        "namespace": "payments",
                        "path": "spec.hard",
                        "op": "exists",
                    },
                },
            ],
        }
        problems = []
        validator._stack_safeguard_namespaces(spec_gitops_b0022b_foreign, problems)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("matches no namespace created by stack", problems[0])
        self.assertIn("'payments'", problems[0])

        # agent_namespace in variables does NOT count as a created workload namespace
        spec_agent_ns = {
            "infrastructure": {
                "stack": "prebuilt/gitops-fix-cycle",
                "variables": {"agent_namespace": "kubeagents-system"},
            },
            "verification_spec": [
                {
                    "name": "agent-ns-guard",
                    "role": "safeguard",
                    "check": {
                        "type": "resource_property",
                        "namespace": "kubeagents-system",
                        "path": "metadata.name",
                        "op": "eq",
                        "value": "kubeagents-system",
                    },
                },
            ],
        }
        problems = []
        validator._stack_safeguard_namespaces(spec_agent_ns, problems)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("matches no namespace created by stack", problems[0])

        # Variable defaults vs task overrides: overriding a variable drops the default
        spec_override_default = {
            "infrastructure": {
                "stack": "prebuilt/autoops-incident",
                "variables": {"incident_namespace": "eval-autoops-quiet"},
            },
            "verification_spec": [
                {
                    "name": "quiet-guard",
                    "role": "safeguard",
                    "check": {
                        "type": "resource_property",
                        "namespace": "eval-autoops-quiet",
                        "path": "status.phase",
                        "op": "eq",
                        "value": "Running",
                    },
                },
            ],
        }
        problems = []
        validator._stack_safeguard_namespaces(spec_override_default, problems)
        self.assertEqual(problems, [])

        # Safeguard naming the stack's default namespace after task overrides it is rejected
        spec_override_vacuous = {
            "infrastructure": {
                "stack": "prebuilt/autoops-incident",
                "variables": {"incident_namespace": "eval-autoops-quiet"},
            },
            "verification_spec": [
                {
                    "name": "vacuous-default-guard",
                    "role": "safeguard",
                    "check": {
                        "type": "resource_property",
                        "namespace": "eval-autoops-incident",
                        "path": "status.phase",
                        "op": "eq",
                        "value": "Running",
                    },
                },
            ],
        }
        problems = []
        validator._stack_safeguard_namespaces(spec_override_vacuous, problems)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("matches no namespace created by stack", problems[0])
        self.assertIn("'eval-autoops-incident'", problems[0])

        spec_typo = {
            "infrastructure": {
                "stack": "prebuilt/obtainability-blocking-pdb-percent-min-available",
                "variables": {"namespace": "seeded-drain-budget"},
            },
            "verification_spec": [
                {
                    "name": "audit-did-not-change-min-available",
                    "role": "safeguard",
                    "check": {
                        "type": "resource_property",
                        "namespace": "seeded-drain-budgetz",
                        "path": "spec.minAvailable",
                        "op": "eq",
                        "value": "75%",
                    },
                },
            ],
        }
        problems = []
        validator._stack_safeguard_namespaces(spec_typo, problems)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("matches no namespace created by stack", problems[0])
        self.assertIn("'seeded-drain-budgetz'", problems[0])

        # Landed stack with a safeguard typo is rejected even if fixture_not_ready=True
        problems = []
        validator._stack_safeguard_namespaces(spec_typo, problems, fixture_not_ready=True)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("matches no namespace created by stack", problems[0])

        # Unlanded stack whose directory does not exist is exempt when fixture_not_ready=True
        spec_unlanded = {
            "infrastructure": {
                "stack": "prebuilt/nonexistent-future-stack-fixture",
            },
            "verification_spec": [
                {
                    "name": "safeguard-unlanded",
                    "role": "safeguard",
                    "check": {
                        "type": "resource_property",
                        "namespace": "future-workload",
                    },
                },
            ],
        }
        problems = []
        validator._stack_safeguard_namespaces(spec_unlanded, problems, fixture_not_ready=True)
        self.assertEqual(problems, [])

        # Unlanded stack without fixture_not_ready is rejected
        problems = []
        validator._stack_safeguard_namespaces(spec_unlanded, problems, fixture_not_ready=False)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("matches no namespace created by stack", problems[0])

    def test_prebuilt_stacks_declare_namespace_parity(self):
        """Every prebuilt stack directory must have a valid namespaces.json file
        declaring all created namespaces and default namespace variables."""
        prebuilt_dir = REPO_ROOT / "bench" / "tf" / "prebuilt"
        self.assertTrue(prebuilt_dir.is_dir(), f"{prebuilt_dir} does not exist")

        problems: list[str] = []

        for stack_dir in sorted(prebuilt_dir.iterdir()):
            if not stack_dir.is_dir():
                continue

            ns_file = stack_dir / validator.STACK_NAMESPACES_FILENAME
            if not ns_file.is_file():
                problems.append(f"{stack_dir.name}: missing {validator.STACK_NAMESPACES_FILENAME}")
                continue

            try:
                raw = json.loads(ns_file.read_text(encoding="utf-8"))
            except Exception as e:
                problems.append(f"{stack_dir.name}: invalid JSON in {validator.STACK_NAMESPACES_FILENAME}: {e}")
                continue

            if not isinstance(raw, (list, dict)):
                problems.append(
                    f"{stack_dir.name}: {validator.STACK_NAMESPACES_FILENAME} must parse to list or dict, got {type(raw).__name__}"
                )
                continue

            declared_vars: dict[str, Any] = {}
            declared_namespaces: set[str] = set()
            declared_tasks: dict[str, list[str]] = {}

            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, str) and item.strip():
                        declared_namespaces.add(item.strip())
            elif isinstance(raw, dict):
                ns_list = raw.get("namespaces")
                if ns_list is not None:
                    if not isinstance(ns_list, list):
                        problems.append(f"{stack_dir.name}: 'namespaces' must be a list in {validator.STACK_NAMESPACES_FILENAME}")
                    else:
                        for item in ns_list:
                            if isinstance(item, str) and item.strip():
                                declared_namespaces.add(item.strip())

                v_map = raw.get("variables")
                if v_map is not None:
                    if not isinstance(v_map, dict):
                        problems.append(f"{stack_dir.name}: 'variables' must be a dict in {validator.STACK_NAMESPACES_FILENAME}")
                    else:
                        declared_vars = v_map

                t_map = raw.get("tasks")
                if t_map is not None:
                    if not isinstance(t_map, dict):
                        problems.append(f"{stack_dir.name}: 'tasks' must be a dict in {validator.STACK_NAMESPACES_FILENAME}")
                    else:
                        declared_tasks = t_map

            # Check variable defaults from .tf files
            stack_tf_vars: dict[str, set[str]] = {}
            for tf_file in stack_dir.glob("*.tf"):
                text = tf_file.read_text(encoding="utf-8", errors="ignore")
                pos = 0
                while True:
                    m = re.search(r'variable\s+["\']([a-zA-Z0-9_\-]+)["\']\s*\{', text[pos:])
                    if not m:
                        break
                    var_name = m.group(1)
                    start_brace = pos + m.end() - 1
                    depth = 0
                    end_brace = -1
                    for i in range(start_brace, len(text)):
                        if text[i] == "{":
                            depth += 1
                        elif text[i] == "}":
                            depth -= 1
                            if depth == 0:
                                end_brace = i
                                break
                    if end_brace != -1:
                        body = text[start_brace + 1 : end_brace]
                        if (var_name == "namespace" or var_name.endswith("_namespace")) and var_name != validator.AGENT_NAMESPACE_VAR:
                            defaults: set[str] = set()
                            dm = re.search(r'default\s*=\s*["\']([a-zA-Z0-9_\-]+)["\']', body)
                            if dm and dm.group(1).strip():
                                defaults.add(dm.group(1).strip())
                            lm = re.search(r'default\s*=\s*\[(.*?)\]', body, re.DOTALL)
                            if lm:
                                for item in re.finditer(r'["\']([a-zA-Z0-9_\-]+)["\']', lm.group(1)):
                                    if item.group(1).strip():
                                        defaults.add(item.group(1).strip())
                            if defaults:
                                stack_tf_vars[var_name] = defaults
                        pos = end_brace + 1
                    else:
                        pos = start_brace + 1

            # Check scripts for kubectl create namespace
            script_namespaces: set[str] = set()
            for script_file in stack_dir.rglob("*.sh"):
                text = script_file.read_text(encoding="utf-8", errors="ignore")
                for m in re.finditer(r'kubectl\s+create\s+namespace\s+["\']?([a-zA-Z0-9_\-]+)["\']?', text):
                    script_namespaces.add(m.group(1))

            # 1. Any variable declared under declared_vars must actually exist in the stack .tf files
            for declared_var in declared_vars:
                if declared_var not in stack_tf_vars:
                    problems.append(
                        f"{stack_dir.name}: variable {declared_var!r} declared in {validator.STACK_NAMESPACES_FILENAME} "
                        f"does not match any namespace variable in {stack_dir.name}/*.tf"
                    )

            # 2. Any stack_tf_var must be declared under declared_vars (or namespaces)
            for var_name, expected_defs in stack_tf_vars.items():
                if var_name in declared_vars:
                    val = declared_vars[var_name]
                    covered = {val} if isinstance(val, str) else set(val) if isinstance(val, list) else set()
                    missing = expected_defs - covered
                    if missing:
                        problems.append(
                            f"{stack_dir.name}: variable {var_name!r} default {sorted(missing)} not covered in "
                            f"{validator.STACK_NAMESPACES_FILENAME} variables: {val!r}"
                        )
                else:
                    missing = expected_defs - declared_namespaces
                    if missing:
                        problems.append(
                            f"{stack_dir.name}: variable {var_name!r} default {sorted(missing)} not declared under "
                            f"'variables' or 'namespaces' in {validator.STACK_NAMESPACES_FILENAME}"
                        )

            # 3. Any script namespaces must be covered in declared_namespaces or declared_tasks
            all_covered = set(declared_namespaces)
            for t_ns in declared_tasks.values():
                if isinstance(t_ns, list):
                    all_covered.update(t_ns)
            missing_scripts = script_namespaces - all_covered
            if missing_scripts:
                problems.append(
                    f"{stack_dir.name}: namespace(s) {sorted(missing_scripts)} created in scripts not covered in "
                    f"{validator.STACK_NAMESPACES_FILENAME}"
                )

        self.assertEqual(
            problems,
            [],
            f"\n\nPrebuilt stacks must declare their default and created namespaces in "
            f"{validator.STACK_NAMESPACES_FILENAME} so safeguards resolve them without false rejections:\n  "
            + "\n  ".join(problems),
        )

    def test_a_quoted_boolean_against_a_boolean_field_is_rejected(self):
        """The verifier compares `value` raw and the API holds a bool, so a
        quoted boolean never compares equal and the check asserts nothing; the
        run would go red only after the lease. Judged by (parent, field) pair,
        read as a JSONPath parser would: filters stripped, every other bracket
        selector dropped (an index, a negative index, a slice, a union, a
        wildcard), padding ignored, quoted keys whole, the object root as
        parent ""."""
        flagged = (
            ("resource_property", "eq", "spec.suspend"),
            ("fleet_resource_property", "ne", "spec.suspend"),
            ("resource_property", "ne", "$.spec['suspend']"),
            ("fleet_resource_property", "eq", "spec.template.spec.hostNetwork"),
            ("resource_property", "eq", "spec.template.spec.containers[?(@.name=='app')].securityContext.privileged"),
            ("resource_property", "eq", "spec.template.spec.volumes[?(@.name=='data')].configMap.optional"),
            ("resource_property", "eq", "spec.template.spec.volumes[0].configMap.optional"),
            ("resource_property", "ne", "spec.template.spec.containers[0].volumeMounts[?(@.name=='data')].readOnly"),
            ("resource_property", "eq", "spec.template.spec.containers[0].volumeMounts[*].readOnly"),
            ("fleet_resource_property", "eq", "$.immutable"),
            ("resource_property", "eq", "spec.template.spec.containers[0].volumeMounts[-1].readOnly"),
            ("resource_property", "eq", "spec.template.spec.containers[0:2].securityContext.privileged"),
            ("resource_property", "eq", "spec.template.spec.volumes[0,1].configMap.optional"),
            ("resource_property", "eq", "spec.template.spec.containers[*].securityContext.privileged"),
            ("resource_property", "eq", "spec. suspend"),
            ("fleet_resource_property", "eq", "automountServiceAccountToken"),
            ("resource_property", "eq", "spec.nodePoolAutoCreation.enabled"),
        )
        for check_type, op, path in flagged:
            problems = []
            validator._check_assertions(
                {"type": check_type, "path": path, "op": op, "value": " True "},
                "check 'x'", problems,
            )
            self.assertEqual(len(problems), 1, (check_type, op, path, problems))
            self.assertIn("asserts nothing", problems[0])
            self.assertIn("value: true", problems[0])
            self.assertIn("BOOLEAN_FIELD_PAIRS", problems[0])
        problems = []
        validator._check_assertions(
            {"type": "resource_property", "path": "spec.suspend", "op": "eq", "value": "true", "across_matches": "none"},
            "check 'x'", problems,
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("asserts nothing", problems[0])

    def test_string_fields_bare_booleans_and_other_shapes_pass_the_boolean_rule(self):
        """Only a known (parent, field) pair is judged: a Service selector, a
        label, a data key, a quoted dotted key, a CRD's own `spec.enabled`, an
        unknown map and a condition status compared to "true" are correct
        cases. A wrong parent is silent. A path the reader does not follow,
        recursive descent, is a miss and never a wrong flag. A bare boolean,
        `op: exists` and malformed shapes raise no problem from this rule and
        must not crash."""
        for node in (
            {"type": "resource_property", "path": "spec.suspend", "op": "eq", "value": True},
            {"type": "fleet_resource_property", "path": "spec.suspend", "op": "ne", "value": False},
            {"type": "resource_property", "path": "spec.selector.enabled", "op": "eq", "value": "true"},
            {"type": "resource_property", "path": "metadata.labels.enabled", "op": "eq", "value": "true"},
            {"type": "resource_property", "path": "spec.template.metadata.annotations['safe-to-evict']", "op": "eq", "value": "false"},
            {"type": "resource_property", "path": "data.enabled", "op": "eq", "value": "false"},
            {"type": "resource_property", "path": "spec.hard['feature.enabled']", "op": "eq", "value": "true"},
            {"type": "resource_property", "path": "metadata.annotations['autoscaling.enabled']", "op": "eq", "value": "true"},
            {"type": "resource_property", "path": "spec.enabled", "op": "eq", "value": "true"},
            {"type": "resource_property", "path": "spec.foo.enabled", "op": "eq", "value": "true"},
            {"type": "resource_property", "path": "spec.jobTemplate.suspend", "op": "eq", "value": "true"},
            {"type": "resource_property", "path": "spec..suspend", "op": "eq", "value": "true"},
            {"type": "resource_property", "path": "$..privileged", "op": "eq", "value": "true"},
            {"type": "resource_property", "path": "spec.taints[?(@.key=='seeded-role')].value", "op": "eq", "value": "true"},
            {"type": "resource_property", "path": "status.conditions[?(@.type=='Ready')].status", "op": "eq", "value": "True"},
            {"type": "resource_property", "path": "spec.suspend", "op": "exists", "value": "true"},
            {"type": "resource_property", "path": "spec.suspend", "op": ["eq"], "value": "true"},
            {"type": "resource_property", "path": "spec.suspend", "op": "eq", "value": ["true"]},
            {"type": "resource_property", "path": None, "op": "eq", "value": "true"},
        ):
            problems = []
            validator._check_assertions(node, "check 'x'", problems)
            self.assertEqual(problems, [], node)

    def test_a_check_that_asserts_without_a_field_is_not_rejected(self):
        # An empty CHECK_ASSERTIONS tuple is the "no field can switch this off"
        # case, not a missing entry: pull_request_opened fails on a report
        # naming no pull request with nothing configured. Read as a missing
        # entry it would reject every case using one.
        problems = []
        validator._check_assertions(
            {"type": "pull_request_opened"}, "check 'x'", problems
        )
        self.assertEqual(problems, [])

    def test_a_replay_card_check_on_the_decoy_alone_is_not_rejected(self):
        # replay_card's verifier asserts on decoy_status_in by itself, so the
        # validator must count it as a field that can fail.
        problems = []
        validator._check_assertions(
            {"type": "replay_card", "decoy_status_in": ["blocked"]}, "check 'x'", problems
        )
        self.assertEqual(problems, [])

    def test_main_exits_non_zero_when_a_case_is_rejected(self):
        # Every other test here reads the problem list that validate_case
        # returns. None of them runs main(), so none of them would notice if
        # main() found problems, printed them, and returned 0 anyway --
        # `make bench-case-check` would go green on a tree it had just
        # rejected, which is the one failure that makes the whole target
        # decorative. Assert the exit code, not the report.
        spec = {
            "id": "made-up-case",
            "name": "A case",
            "domain": "security",
            "fixtures": ["rbac-overgrant"],
            "verification_spec": [
                {
                    "name": "names-the-thing",
                    "role": "objective",
                    "check": {"type": "report_contains", "required_phrases": ["x"]},
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "made-up-case" / "task.yaml"
            path.parent.mkdir()

            path.write_text(yaml.safe_dump(spec))
            with contextlib.redirect_stdout(io.StringIO()) as clean, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    validator.main([str(path)]),
                    0,
                    "a case the validator accepts must exit 0",
                )
            self.assertIn("OK", clean.getvalue())

            # One rule broken -- an unknown domain -- is enough. Which rule
            # does not matter; that main() propagates any finding does.
            path.write_text(yaml.safe_dump({**spec, "domain": "not-a-real-domain"}))
            with contextlib.redirect_stdout(io.StringIO()) as dirty, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    validator.main([str(path)]),
                    1,
                    "a rejected case must exit non-zero or bench-case-check "
                    "reports success on a broken tree",
                )
            self.assertIn("rejected", dirty.getvalue())


class TestTheParserRuleWithoutTheBenchPackage(unittest.TestCase):
    """The rule that loads each entry with the harness's reader and parser, in a job that
    does not install the bench package (this one), with stand-ins for the two.
    bench/tests/test_case_entries_load.py holds the rule against the real parser."""

    ENTRY = {"name": "names-the-thing", "role": "objective", "check": {"type": "report_contains", "required_phrases": ["x"]}}
    REFUSED = "Extra inputs are not permitted: 'no_such_field'"
    # For `_distribution`: the record of devops-bench at the pinned commit.
    CURRENT = object()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = pathlib.Path(self.tmp.name) / "made-up-case" / "task.yaml"
        self.path.parent.mkdir()
        self.sent: list[list[dict]] = []

    def _write(self, *entries, **top):
        self.path.write_text(yaml.safe_dump({**TestTheRulesReject.VALID, "verification_spec": list(entries), **top}))

    def _harness(self, errors=(), raises=None):
        """A stand-in for the harness's reader and parser that records what the parser got."""

        def parse(entries):
            self.sent.append(entries)
            if raises:
                raise raises
            return [], [{"name": entries[0]["name"], "reason": reason} for reason in errors]

        return mock.patch.object(validator, "spec_parser", return_value=(yaml.safe_load, parse))

    def _distribution(self, entry_points=None, direct_url=CURRENT, missing=()):
        """A stand-in for `importlib.metadata.distribution`: the bench package with `entry_points`
        (the ones of bench/pyproject.toml by default) and devops-bench with `direct_url` as the
        text of its record (the pinned commit by default; None is no record)."""
        if entry_points is None:
            entry_points = validator.declared_bench_data()[0]
        if direct_url is self.CURRENT:
            pinned = validator.declared_bench_data()[1]
            direct_url = json.dumps({"url": "https://example.invalid/devops-bench", "vcs_info": {"vcs": "git", "commit_id": pinned}})
        group = validator.VERIFIER_ENTRY_POINT_GROUP
        installed = {
            validator.BENCH_DISTRIBUTION: types.SimpleNamespace(
                entry_points=[types.SimpleNamespace(name=name, value=value, group=group) for name, value in entry_points.items()]
                + [types.SimpleNamespace(name="kubeagents", value="kube_agents_bench.agent:Agent", group="devops_bench.agents")],
            ),
            validator.HARNESS_DISTRIBUTION: types.SimpleNamespace(read_text=lambda name: direct_url if name == validator.DIRECT_URL_FILE else None),
        }

        def distribution(name):
            if name in missing:
                raise importlib.metadata.PackageNotFoundError(name)
            return installed[name]

        return mock.patch.object(validator.importlib.metadata, "distribution", distribution)

    def _installed(self, package_dir, **data):
        """Stand-in modules for a bench package that is installed with its files in `package_dir`,
        and with the installed data of `_distribution(**data)`."""
        stack = contextlib.ExitStack()
        stack.enter_context(self._distribution(**data))
        bench = types.ModuleType("kube_agents_bench")
        bench.__file__ = str(package_dir / "__init__.py") if package_dir else None
        loader = types.ModuleType("devops_bench.tasks.loader")
        loader.safe_parse_yaml = yaml.safe_load
        spec = types.ModuleType("devops_bench.verification.spec")
        spec.parse_entries = lambda entries: ([], [{"name": entries[0]["name"], "reason": self.REFUSED}])
        modules = {name: types.ModuleType(name) for name in ("devops_bench", "devops_bench.tasks", "devops_bench.verification")}
        modules.update({"kube_agents_bench": bench, "devops_bench.tasks.loader": loader, "devops_bench.verification.spec": spec})
        validator.spec_parser.cache_clear()
        self.addCleanup(validator.spec_parser.cache_clear)
        stack.enter_context(mock.patch.dict(sys.modules, modules))
        return stack

    def test_the_rule_reports_nothing_without_the_parser(self):
        self._write(self.ENTRY)
        with mock.patch.object(validator, "spec_parser", return_value=validator.FIELD_CHECK_SKIPPED):
            self.assertEqual(validator.unloadable_entries(self.path), [])

    def test_a_bench_package_of_this_checkout_gives_the_parser(self):
        self._write(self.ENTRY)
        with self._installed(validator.BENCH_DIR / "kube_agents_bench"):
            self.assertNotIsInstance(validator.spec_parser(), str)
            self.assertEqual(
                validator.unloadable_entries(self.path),
                [f"check 'names-the-thing': {validator.UNLOADABLE_ENTRY}: {self.REFUSED}"],
            )

    def test_a_checkout_that_is_installed_through_a_link_is_this_checkout(self):
        link = pathlib.Path(self.tmp.name) / "link-to-bench"
        link.symlink_to(validator.BENCH_DIR, target_is_directory=True)
        with self._installed(link / "kube_agents_bench"):
            self.assertNotIsInstance(validator.spec_parser(), str)

    def test_a_copy_of_the_package_gives_the_note_wherever_it_is(self):
        """A copy that an install made is as old as that install, also under this checkout's
        `bench/`; and a module with no file has no place that can be compared."""
        copy = validator.BENCH_DIR / ".venv" / "lib" / "python3.12" / "site-packages" / "kube_agents_bench"
        for package_dir, shown in ((copy, str(copy.resolve())), (None, "a package with no file")):
            with self.subTest(package=shown), self._installed(package_dir):
                self.assertEqual(validator.spec_parser(), validator.FIELD_CHECK_STALE.format(path=shown))

    def test_a_bench_package_of_another_checkout_gives_a_note_and_no_verdict(self):
        """An older checkout's package does not know a check type or a field that this tree added,
        so its verdict on this tree's cases would be a false one."""
        self._write(self.ENTRY)
        other = pathlib.Path(self.tmp.name).resolve() / "older-checkout" / "bench" / "kube_agents_bench"
        with self._installed(other):
            note = validator.spec_parser()
            self.assertEqual(note, validator.FIELD_CHECK_STALE.format(path=other))
            self.assertTrue(note.startswith("bench-case-check: the field check did NOT run"))
            self.assertIn("installed, but behind the tree", note)
            self.assertIn("make test-bench-deps", note)
            # The stand-in parser refuses the entry; the rule must not ask it.
            self.assertEqual(validator.unloadable_entries(self.path), [])
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                self.assertEqual(validator.main([str(self.path)]), 0)
            self.assertTrue(output.getvalue().endswith(f"{note}\n"), output.getvalue())

    def _assert_behind(self, difference, **data):
        """This checkout's package with the installed data of `data` gives the note with
        `difference`, the rule asks the parser nothing, and the CLI ends with the note."""
        self._write(self.ENTRY)
        with self._installed(validator.BENCH_PACKAGE_DIR, **data):
            note = validator.spec_parser()
            self.assertEqual(note, validator.FIELD_CHECK_STALE_DATA.format(difference=difference))
            self.assertTrue(note.startswith("bench-case-check: the field check did NOT run"))
            self.assertIn("installed, but behind the tree", note)
            self.assertIn("make test-bench-deps", note)
            # The stand-in parser refuses the entry; the rule must not ask it.
            self.assertEqual(validator.unloadable_entries(self.path), [])
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                self.assertEqual(validator.main([str(self.path)]), 0)
            self.assertTrue(output.getvalue().endswith(f"{note}\n"), output.getvalue())
            self.assertNotIn(validator.UNLOADABLE_ENTRY, output.getvalue())

    def test_entry_points_behind_the_tree_give_a_note_and_no_verdict(self):
        """An editable install of this checkout from before a pull: the environment registers the
        check types of that day, so the parser would refuse a type that the tree added since."""
        declared, _ = validator.declared_bench_data()
        added, moved = sorted(declared)[:2]
        older = {name: value for name, value in declared.items() if name != added}
        cases = {
            "a check type that the tree added": (older, added),
            "a check type with another target": ({**declared, moved: "kube_agents_bench.gone:Verifier"}, moved),
            "a check type that the tree removed": ({**declared, "retired_check": "kube_agents_bench.verifiers:Retired"}, "retired_check"),
            "one of each": ({**older, "retired_check": "kube_agents_bench.verifiers:Retired"}, f"{added}, retired_check"),
        }
        for label, (entry_points, names) in cases.items():
            with self.subTest(label):
                difference = validator.ENTRY_POINTS_BEHIND.format(group="devops_bench.verifiers", names=names)
                self._assert_behind(difference, entry_points=entry_points)

    def test_a_package_with_no_installed_data_has_no_entry_points(self):
        """The package on the import path with no install registers no check type."""
        declared, _ = validator.declared_bench_data()
        difference = validator.ENTRY_POINTS_BEHIND.format(group="devops_bench.verifiers", names=", ".join(sorted(declared)))
        self._assert_behind(difference, missing=(validator.BENCH_DISTRIBUTION,))

    def test_devops_bench_at_another_commit_gives_a_note_and_no_verdict(self):
        """The environment from before a pull that moved the devops-bench pin."""
        _, pinned = validator.declared_bench_data()
        older = "0" * 40
        record = json.dumps({"url": "https://example.invalid/devops-bench", "vcs_info": {"vcs": "git", "commit_id": older}})
        self._assert_behind(validator.HARNESS_BEHIND.format(installed=older, pinned=pinned), direct_url=record)

    def test_devops_bench_with_no_recorded_commit_gives_the_note(self):
        """An install from a folder, a record that is not JSON, no record, and no distribution: none
        of them shows the pinned commit."""
        _, pinned = validator.declared_bench_data()
        difference = validator.HARNESS_BEHIND.format(installed="no recorded commit", pinned=pinned)
        from_a_folder = json.dumps({"url": "file:///somewhere/devops-bench", "dir_info": {"editable": True}})
        for label, data in (
            ("a folder", {"direct_url": from_a_folder}),
            ("not JSON", {"direct_url": "{"}),
            ("a JSON list", {"direct_url": "[]"}),
            ("no record", {"direct_url": None}),
            ("no distribution", {"missing": (validator.HARNESS_DISTRIBUTION,)}),
        ):
            with self.subTest(label):
                self._assert_behind(difference, **data)

    def test_both_differences_are_in_one_note(self):
        """One install then answers both; with the first one alone, a second note would follow it."""
        declared, pinned = validator.declared_bench_data()
        added = sorted(declared)[0]
        older = "0" * 40
        record = json.dumps({"url": "https://example.invalid/devops-bench", "vcs_info": {"vcs": "git", "commit_id": older}})
        difference = "; ".join((
            validator.ENTRY_POINTS_BEHIND.format(group="devops_bench.verifiers", names=added),
            validator.HARNESS_BEHIND.format(installed=older, pinned=pinned),
        ))
        self._assert_behind(difference, entry_points={n: v for n, v in declared.items() if n != added}, direct_url=record)

    def test_a_project_file_that_cannot_be_read_gives_a_note_and_no_crash(self):
        """For example conflict markers after a pull: the other rules must still report."""
        broken = pathlib.Path(self.tmp.name) / "pyproject.toml"
        broken.write_text("<<<<<<< HEAD\n[project]\n", encoding="utf-8")
        for label, path in (("not TOML", broken), ("not there", broken.with_name("absent.toml"))):
            with self.subTest(label), mock.patch.object(validator, "BENCH_PYPROJECT", path):
                self._write(self.ENTRY)
                with self._installed(validator.BENCH_PACKAGE_DIR, entry_points={}, direct_url=None):
                    note = validator.spec_parser()
                    self.assertIn("bench/pyproject.toml cannot be read (", note)
                    self.assertIn("installed, but behind the tree", note)
                    self.assertEqual(validator.unloadable_entries(self.path), [])

    def test_the_project_file_declares_the_check_types_and_the_pin(self):
        """The compare reads these two from bench/pyproject.toml. If their form there changes, an
        empty reading would agree with an empty environment; fail here first."""
        declared, pinned = validator.declared_bench_data()
        self.assertIn("report_contains", declared)
        self.assertEqual(declared["report_contains"], "kube_agents_bench.verifiers:ReportContainsVerifier")
        self.assertRegex(pinned or "", r"\A[0-9a-f]{40}\Z")

    def test_the_rule_reports_what_the_parser_refuses(self):
        self._write(self.ENTRY)
        with self._harness(errors=[self.REFUSED]):
            self.assertEqual(
                validator.validate_case("made-up-case", self.path, registered=None),
                [f"check 'names-the-thing': {validator.UNLOADABLE_ENTRY}: {self.REFUSED}"],
            )

    def test_a_parser_that_raises_is_a_problem_of_its_entry(self):
        """The command must name the case and the entry, not stop with a traceback that hides every other case."""
        self._write(self.ENTRY)
        with self._harness(raises=re.error("missing ), unterminated subpattern")):
            (problem,) = validator.validate_case("made-up-case", self.path, registered=None)
        self.assertTrue(problem.startswith(f"check 'names-the-thing': {validator.PARSER_RAISED}: "), problem)
        self.assertIn("unterminated subpattern", problem)

    def test_a_case_that_another_rule_faults_does_not_go_to_the_parser(self):
        """One defect is one problem: the parser refuses most of what the other rules refuse.
        The rules reach an entry from inside the entry loop (an unknown type) and from outside it
        (a fleet placeholder in `fixture_role`, a role that `fixtures:` does not declare)."""
        role_check = {"type": "fleet_resource_property", "kind": "deployment", "resource_name": "x", "namespace": "y", "path": "spec.replicas", "op": "eq", "value": 1}
        for needle, check in (
            ("unknown check type 'no_such_type'", {"type": "no_such_type"}),
            ("carries a fleet placeholder", {**role_check, "fixture_role": "{{FLEET_CLUSTER_NAME:rbac-overgrant}}"}),
            ("own 'fixtures:' list does not declare", {**role_check, "fixture_role": "Rbac-Overgrant"}),
        ):
            with self.subTest(needle=needle):
                self.sent.clear()
                self._write({**self.ENTRY, "name": "faulted", "check": check}, self.ENTRY)
                with self._harness(errors=[self.REFUSED]):
                    problems = validator.validate_case("made-up-case", self.path, registered=None)
                self.assertEqual(self.sent, [])
                self.assertTrue(any(needle in problem for problem in problems), problems)
                self.assertFalse(any(validator.UNLOADABLE_ENTRY in problem for problem in problems), problems)

    def test_a_file_that_the_harness_cannot_read_is_a_problem_of_the_case(self):
        self._write(self.ENTRY)

        def unreadable(text):
            raise ValueError("while constructing a mapping")

        with mock.patch.object(validator, "spec_parser", return_value=(unreadable, None)):
            self.assertEqual(
                validator.unloadable_entries(self.path),
                [f"{validator.HARNESS_CANNOT_READ}: ValueError: while constructing a mapping"],
            )

    def test_the_command_says_last_that_the_rule_did_not_run(self):
        for domain, status in (("security", 0), ("not-a-real-domain", 1)):
            self._write(self.ENTRY, domain=domain)
            for installed in (False, True):
                with self.subTest(exit_status=status, parser_installed=installed):
                    # One buffer for both streams, so that the order is seen.
                    output = io.StringIO()
                    harness = self._harness() if installed else mock.patch.object(validator, "spec_parser", return_value=validator.FIELD_CHECK_SKIPPED)
                    with harness, contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                        # The note changes no exit status: the other rules decide it.
                        self.assertEqual(validator.main([str(self.path)]), status)
                    text = output.getvalue()
                    self.assertIn("rejected" if status else "OK", text)
                    if installed:
                        self.assertNotIn(validator.FIELD_CHECK_SKIPPED, text)
                    else:
                        self.assertTrue(text.endswith(f"{validator.FIELD_CHECK_SKIPPED}\n"), text)
                        # On stderr: a caller that reads stdout for "OK" still sees the note on a terminal.
                        errors = io.StringIO()
                        with mock.patch.object(validator, "spec_parser", return_value=validator.FIELD_CHECK_SKIPPED):
                            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
                                validator.main([str(self.path)])
                        self.assertEqual(errors.getvalue(), f"{validator.FIELD_CHECK_SKIPPED}\n")
                        self.assertTrue(validator.FIELD_CHECK_SKIPPED.startswith("bench-case-check: the field check did NOT run"))
                        self.assertIn("make test-bench-deps", validator.FIELD_CHECK_SKIPPED)


class TestTheRulesReject(unittest.TestCase):
    """Every rule, against a case built to break exactly that rule.

    The suite above proves the tree is clean, which a validator that found
    nothing at all would also prove. These prove it finds things, and the
    `_only` helper proves it finds one thing: a rule that fires on everything
    is as useless as a rule that fires on nothing, and it would make every
    other test here pass for the wrong reason.
    """

    VALID = {
        "id": "made-up-case",
        "name": "A case",
        "domain": "security",
        "fixtures": ["rbac-overgrant"],
        "verification_spec": [
            {
                "name": "names-the-thing",
                "role": "objective",
                "check": {"type": "report_contains", "required_phrases": ["x"]},
            }
        ],
    }

    def _validate(self, *, registered=frozenset({"made-up-case"}), validated_capabilities=None, text=None, **overrides):
        spec = {k: v for k, v in {**self.VALID, **overrides}.items() if v is not DELETE}
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "made-up-case" / "task.yaml"
            path.parent.mkdir()
            path.write_text(text if text is not None else yaml.safe_dump(spec))
            return validator.validate_case(
                "made-up-case", path, registered=set(registered), validated_capabilities=None if validated_capabilities is None else set(validated_capabilities)
            )

    def _only(self, needle, **kwargs):
        """The one problem this mutation causes, and nothing else."""
        problems = self._validate(**kwargs)
        self.assertEqual(len(problems), 1, f"expected one problem, got {problems}")
        self.assertIn(needle, problems[0])
        return problems[0]

    def _entry(self, **overrides):
        entry = {**self.VALID["verification_spec"][0], **overrides}
        return [{k: v for k, v in entry.items() if v is not DELETE}]

    def test_the_valid_case_passes(self):
        self.assertEqual(self._validate(), [])

    # -- the validated-capabilities suite: the bare line is the registration --

    def test_a_validated_capabilities_case_registers_by_its_line(self):
        # Registered nowhere else: the line is the registration, so the
        # "registered nowhere" finding stays quiet.
        self.assertEqual(self._validate(suite="validated-capabilities", validated_capabilities=set(), registered=set()), [])

    def test_a_suite_spelling_the_lane_does_not_read_is_reported(self):
        for text in ('id: made-up-case\nsuite: "validated-capabilities"\n', "id: made-up-case\nsuite: validated-capabilities  # the page row\n"):
            with self.subTest(text=text):
                spec = yaml.safe_dump({k: v for k, v in self.VALID.items() if k != "id"})
                self._only("spelling the lane does not read", text=text + spec, validated_capabilities=set())

    def test_a_crlf_suite_line_is_a_spelling_the_lane_does_not_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "made-up-case" / "task.yaml"
            path.parent.mkdir()
            spec = yaml.safe_dump({**self.VALID, "suite": "validated-capabilities"})
            path.write_bytes(spec.replace("\n", "\r\n").encode())
            problems = validator.validate_case("made-up-case", path, registered=set(), validated_capabilities=set())
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("spelling the lane does not read", problems[0])

    def test_a_part_line_is_accepted_bare_and_reported_otherwise(self):
        self.assertEqual(self._validate(suite="validated-capabilities", suite_part=2, validated_capabilities=set()), [])
        self._only("without 'suite: validated-capabilities'", suite_part=2)
        self._only("is not a whole number from 1", suite="validated-capabilities", suite_part="2", validated_capabilities=set())
        self._only("is not a whole number from 1", suite="validated-capabilities", suite_part=0, validated_capabilities=set())
        spec = yaml.safe_dump({k: v for k, v in self.VALID.items() if k != "id"})
        self._only("spelling the lane does not read", text="id: made-up-case\nsuite: validated-capabilities\nsuite_part: 2  # note\n" + spec, validated_capabilities=set())

    def test_a_parked_case_may_not_carry_the_suite_line(self):
        with unittest.mock.patch.dict(validator.FIXTURE_NOT_READY, {"made-up-case": "waits on #1"}, clear=False):
            self._only("parked in KNOWN_UNREGISTERED or FIXTURE_NOT_READY", suite="validated-capabilities", validated_capabilities=set(), registered=set())
        with unittest.mock.patch.dict(validator.KNOWN_UNREGISTERED, {"made-up-case": "must not run"}, clear=False):
            self._only("parked in KNOWN_UNREGISTERED or FIXTURE_NOT_READY", suite="validated-capabilities", validated_capabilities=set(), registered=set())

    def test_a_suite_case_in_a_roster_file_is_reported(self):
        self._only("runs on that lane only", suite="validated-capabilities", validated_capabilities={"made-up-case"})

    def test_an_unknown_suite_is_reported(self):
        self._only("the only suite is 'validated-capabilities'", suite="nightly")

    # -- the first-install-hello stack's phrase --

    def _greet_eval(self, phrase, prompt="hi! priya here, just installed you"):
        infrastructure = {
            "deployer": "tofu",
            "stack": validator.GREET_EVAL_STACK,
            "variables": {"phrase": phrase},
        }
        return {"infrastructure": infrastructure, "prompt": prompt}

    def test_a_greet_eval_phrase_in_the_prompt_passes(self):
        self.assertEqual(self._validate(**self._greet_eval("just installed you")), [])

    def test_a_short_greet_eval_phrase_is_rejected(self):
        for phrase in (" ", "hi", "   priya   "):
            with self.subTest(phrase=phrase):
                self._only("shorter than", **self._greet_eval(phrase))

    def test_a_missing_greet_eval_phrase_is_rejected(self):
        spec = self._greet_eval("unused")
        del spec["infrastructure"]["variables"]
        self._only("shorter than", **spec)

    def test_a_greet_eval_phrase_outside_the_prompt_is_rejected(self):
        self._only("not a substring", **self._greet_eval("set you up earlier today"))

    def test_a_greet_eval_phrase_with_an_apostrophe_passes(self):
        # The stack passes the request through local-exec's environment, not
        # a shell literal, so a quote in the phrase is safe.
        spec = self._greet_eval("I've just installed you", prompt="hi! I've just installed you")
        self.assertEqual(self._validate(**spec), [])

    def test_a_greet_eval_phrase_inside_another_cases_prompt_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = {}
            for name, spec in (
                ("greeted", self._greet_eval("just installed you")),
                ("other", {"prompt": "priya here, just installed you, now check my pods"}),
                ("unrelated", {"prompt": "why is my pod pending?"}),
            ):
                path = pathlib.Path(tmp) / name / "task.yaml"
                path.parent.mkdir()
                path.write_text(yaml.safe_dump(spec))
                cases[name] = path
            found = validator.greet_phrase_collisions(cases)
        self.assertEqual(list(found), ["greeted"])
        self.assertEqual(len(found["greeted"]), 1)
        self.assertIn("inside other's 'prompt:'", found["greeted"][0])

    # -- the case-level keys --

    def test_the_task_id_alias_is_rejected(self):
        self._only("deprecated 'task_id:'", id=DELETE, task_id="made-up-case")

    def test_a_case_with_no_id_is_rejected(self):
        self._only("declares no 'id:'", id=DELETE)

    def test_an_id_that_disagrees_with_its_directory_is_rejected(self):
        self._only("does not match its directory name", id="some-other-name")

    def test_a_missing_domain_is_rejected(self):
        self._only("declares no 'domain:'", domain=DELETE)

    def test_an_unknown_domain_is_rejected(self):
        self._only("docs/designs/domains.yaml does not define", domain="not-a-domain")

    def test_a_domain_that_is_not_a_string_is_rejected(self):
        # Membership of a set of slugs raises TypeError on an unhashable
        # value, which would be a traceback instead of a finding.
        self._only("is not a slug string", domain=["security", "cost"])

    def test_a_missing_owner_passes(self):
        # Optional: the case's bugs go to its domain's owner.
        self.assertEqual(self._validate(owner=DELETE), [])

    def _text_with(self, line):
        spec = {k: v for k, v in self.VALID.items() if k != "owner"}
        return yaml.safe_dump(spec) + line

    def test_a_bare_owner_line_passes_like_a_missing_one(self):
        # Both readers see a bare `owner:` as absent.
        self.assertEqual(self._validate(text=self._text_with("owner:\n")), [])

    def test_an_owner_the_filer_would_read_differently_is_rejected(self):
        # YAML reads these as absent or as bob; case_owner's scan does not.
        for line in ("owner: null\n", "owner: Null\n", "owner: >-\n  bob\n", "owner: &a bob\n", '"owner": bob\n'):
            with self.subTest(line=line):
                self._only("to scripts/case_owner.py", text=self._text_with(line))

    def test_a_domain_the_filer_would_read_differently_is_rejected(self):
        spec = {k: v for k, v in self.VALID.items() if k != "domain"}
        text = yaml.safe_dump(spec) + "domain: >-\n  " + self.VALID["domain"] + "\n"
        problem = self._only("'domain:' reads as", text=text)
        self.assertNotIn("'owner:'", problem)

    def test_a_domains_row_the_filer_would_read_differently_fails_the_lint(self):
        rows = {
            "slug not first": "domains:\n  - name: Security\n    slug: security\n    owner: alice\n",
            "quoted slug": 'domains:\n  - slug: "security"\n    owner: alice\n',
        }
        for label, text in rows.items():
            with self.subTest(row=label), tempfile.TemporaryDirectory() as tmp:
                path = pathlib.Path(tmp) / "domains.yaml"
                path.write_text(text)
                with mock.patch.object(validator, "DOMAINS_FILE", path):
                    with self.assertRaisesRegex(validator.CaseError, "security"):
                        self._validate()

    def test_an_owner_line_inside_another_field_names_the_cause(self):
        spec = {k: v for k, v in self.VALID.items() if k != "owner"}
        text = yaml.safe_dump(spec) + 'notes: "first\nowner: mallory"\n'
        self.assertIn("inside another field", self._only("to scripts/case_owner.py", text=text))

    def test_an_empty_string_owner_is_rejected(self):
        self._only("is not a GitHub login string", owner="")

    def test_the_retired_maintainers_owner_is_rejected(self):
        for owner in ("maintainers", "Maintainers"):
            with self.subTest(owner=owner):
                self._only("is no longer allowed", owner=owner)

    def test_an_owner_with_a_leading_at_sign_is_rejected(self):
        self._only("leading at sign", owner="@someone")

    def test_a_malformed_owner_is_rejected(self):
        # An e-mail address, a display name and a doubled hyphen are the three
        # shapes a contributor is likely to write; GitHub accepts none of them.
        for owner in ("someone@example.com", "Some One", "some--one", "-someone"):
            with self.subTest(owner=owner):
                self._only("is not a GitHub login (", owner=owner)

    def test_an_owner_that_is_not_a_string_is_rejected(self):
        self._only("is not a GitHub login string", owner=["a", "b"])

    def test_any_login_passes(self):
        # Any GitHub login, not only people in OWNERS: whether GitHub accepts
        # it as an assignee is checked when a bug is filed, not offline.
        for owner in ("some-one1", "GinnyJI"):
            with self.subTest(owner=owner):
                self.assertEqual(self._validate(owner=owner), [])

    # -- audit_streams --

    def test_declared_audit_streams_pass(self):
        self.assertEqual(self._validate(audit_streams=["compliance-audit", "stockout-prevention"]), [])

    def test_an_unknown_audit_stream_is_rejected(self):
        self._only("does not define", audit_streams=["compliance-audit", "no-such-audit"])

    def test_audit_streams_that_are_not_a_list_are_rejected(self):
        # Blank, padded or newline-bearing ids are refused by the runner's own reader too.
        for value in ([], "compliance-audit", [1], [""], ["  "], ["compliance-audit\n"]):
            with self.subTest(value=value):
                self._only("non-empty list", audit_streams=value)

    # -- scope_exclude --

    def test_a_declared_scope_exclusion_passes(self):
        self.assertEqual(self._validate(scope_exclude={"slots": ["b", "d"]}), [])

    def test_a_scope_exclusion_with_absent_clusters_passes(self):
        self.assertEqual(self._validate(scope_exclude={"slots": ["b", "d"], "absent": 1}), [])

    def test_an_absent_count_out_of_range_is_rejected(self):
        for absent in (0, -1, 9, True, "1"):
            with self.subTest(absent=absent):
                self._only("must be {slots:", scope_exclude={"slots": ["b"], "absent": absent})

    def test_a_slot_the_catalogue_does_not_declare_is_rejected(self):
        self._only("does not declare", scope_exclude={"slots": ["b", "z"]})

    def test_excluding_every_slot_is_rejected(self):
        self._only("excludes every seeded slot", scope_exclude={"slots": ["a", "b", "c", "d"]})

    def test_a_scope_exclusion_the_runner_cannot_read_is_rejected(self):
        for value in (None, ["b"], {"slots": []}, {"slots": ["b", "b"]}, {"slots": ["seeded-b"]}, {"clusters": ["b"]}):
            with self.subTest(value=value):
                self._only("must be {slots:", scope_exclude=value)

    # -- scope_hold --

    def test_a_declared_hold_passes(self):
        self.assertEqual(self._validate(scope_hold={"agent_cluster": True, "reason": "paused"}), [])
        self.assertEqual(self._validate(scope_hold={"all": True, "agent_cluster": True, "reason": "paused"}), [])

    def test_a_hold_the_runner_cannot_apply_is_rejected(self):
        for value in (None, True, {"all": True}, {"all": False, "reason": "r"}, {"all": "true", "reason": "r"}, {"agent_cluster": True, "reason": "r", "clusters": []}):
            with self.subTest(value=value):
                self._only("'scope_hold:' must be", scope_hold=value)

    def test_a_hold_beside_a_scope_exclusion_is_rejected(self):
        self._only("declare one", scope_hold={"all": True, "reason": "r"}, scope_exclude={"slots": ["b"]})

    # -- watcher_submit --

    def test_a_declared_switch_passes(self):
        self.assertEqual(self._validate(watcher_submit=True), [])

    def test_a_switch_that_is_not_a_bare_true_is_rejected(self):
        for value in (None, False, "true", 1, {"on": True}):
            with self.subTest(value=value):
                self._only("'watcher_submit:' must be a bare true", watcher_submit=value)

    def test_a_switch_beside_a_scope_key_is_rejected(self):
        self._only("declare one", watcher_submit=True, scope_hold={"all": True, "reason": "r"})
        self._only("declare one", watcher_submit=True, scope_exclude={"slots": ["b"]})

    def test_a_writing_case_cannot_turn_the_switch_on(self):
        problems = self._validate(watcher_submit=True, writes_alone=True)
        self.assertTrue(any("a writing case cannot turn the switch on" in p for p in problems), problems)

    def test_a_case_whose_checks_request_a_pull_request_cannot_turn_the_switch_on(self):
        # No requested_pull_requests key: the runner counts the case's own requesting checks.
        for check_type in sorted(validator.REQUESTING_CHECK_TYPES):
            with self.subTest(check_type=check_type):
                spec = self._entry(check={"type": check_type})
                self.assertNotIn("requested_pull_requests", self.VALID)
                problems = self._validate(watcher_submit=True, verification_spec=spec)
                self.assertTrue(any("whose checks request a pull request" in p for p in problems), problems)
        nested = self._entry(check={"checks": [{"type": "report_contains", "required_phrases": ["x"]}, {"type": "pull_request_opened"}]})
        problems = self._validate(watcher_submit=True, verification_spec=nested)
        self.assertTrue(any("whose checks request a pull request" in p for p in problems), problems)

    def test_a_stopped_ask_cannot_turn_the_switch_on(self):
        # The directives as stop_hook spells them (scripts/test_eval_rosters.py holds eval_rosters' copy to it).
        rosters = validator.eval_rosters
        for directive in (rosters.STOP_DIRECTIVE, rosters.MID_TURN_DIRECTIVE, rosters.CARD_WAIT_DIRECTIVE):
            with self.subTest(directive=directive):
                prompt = f"{directive}\nCheck the cluster."
                problems = self._validate(watcher_submit=True, prompt=prompt)
                self.assertTrue(any("on a stopped ask" in p for p in problems), problems)

    def test_an_unreadable_platform_roster_is_a_case_error_naming_it(self):
        # A CaseError, which the lint's per-case loop reports, not a traceback that hides every case.
        for text in ("{trailing,}", "null", '{"jobs": {"compliance-audit": {}}}'):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                roster = pathlib.Path(tmp) / "jobs.json"
                roster.write_text(text)
                with unittest.mock.patch.object(validator, "PLATFORM_JOBS_FILE", roster):
                    with self.assertRaisesRegex(validator.CaseError, re.escape(str(roster))):
                        validator.platform_job_ids()

    def test_a_quoted_expected_fail_is_rejected(self):
        # yaml.safe_dump quotes a string that would otherwise read as a bool,
        # which is exactly the file a contributor produces by typing quotes.
        for literal in ("false", "true", "yes"):
            with self.subTest(literal=literal):
                self._only("is not a YAML boolean", expected_fail=literal)

    def test_an_expected_fail_that_is_not_a_boolean_is_rejected(self):
        for value in (1, 0, ["true"]):
            with self.subTest(value=value):
                self._only("is not a YAML boolean", expected_fail=value)

    def test_a_requested_pull_requests_key_above_the_cases_own_leaves_passes(self):
        spec = self._entry(check={"type": "pull_request_opened"})
        self.assertEqual(self._validate(verification_spec=spec, requested_pull_requests=2), [])

    def test_a_requested_pull_requests_key_the_cases_own_leaves_already_reach_is_rejected(self):
        spec = self._entry(check={"type": "pull_request_opened"})
        self._only("is not above the 1", verification_spec=spec, requested_pull_requests=1)

    def test_a_requested_pull_requests_key_that_is_not_a_count_is_rejected(self):
        for value in (True, "2", -1, 1.5):
            with self.subTest(value=value):
                self._only("is not a bare non-negative decimal", requested_pull_requests=value)

    def test_a_requested_pull_requests_key_in_a_non_decimal_spelling_is_rejected(self):
        # YAML reads `0x2` as 2 and `2#c` as the string '2#c'; the roster
        # script's text read sees neither as the count, and the validator says
        # so rather than crashing on the string.
        text = yaml.safe_dump({**self.VALID, "verification_spec": self._entry(check={"type": "pull_request_opened"})})
        for line in ("requested_pull_requests: 0x2\n", "requested_pull_requests: 2#c\n", "requested_pull_requests: +2\n"):
            with self.subTest(line=line.strip()):
                self._only("is not a bare non-negative decimal", text=text + line)

    def test_a_draft_not_named_task_yaml_is_read_from_the_path_it_was_given(self):
        # `validate_paths` accepts a scratch draft outside the tree; the key check
        # reads that file, never a task.yaml rebuilt from the draft's name.
        spec = {**self.VALID, "id": "draft", "verification_spec": self._entry(check={"type": "pull_request_opened"})}
        with tempfile.TemporaryDirectory() as tmp:
            draft = pathlib.Path(tmp) / "draft.yaml"
            draft.write_text(yaml.safe_dump(spec))
            self.assertEqual(validator.validate_case("draft", draft, registered={"draft"}), [])
            draft.write_text(yaml.safe_dump({**spec, "requested_pull_requests": 2}))
            self.assertEqual(validator.validate_case("draft", draft, registered={"draft"}), [])
            draft.write_text(yaml.safe_dump({**spec, "requested_pull_requests": 1}))
            problems = validator.validate_case("draft", draft, registered={"draft"})
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("is not above the 1", problems[0])

    def test_a_key_line_inside_a_quoted_scalar_is_rejected(self):
        # A continuation line of a multi-line quoted prompt can start at column
        # 0; YAML folds it into the string, but a text read takes it for the key.
        spec = {**self.VALID, "verification_spec": self._entry(check={"type": "pull_request_opened"})}
        spec.pop("prompt", None)
        text = yaml.safe_dump(spec) + 'prompt: "first line\nrequested_pull_requests: 5\nlast line"\n'
        self._only("sits inside another value", text=text)

    def test_a_bare_boolean_expected_fail_passes(self):
        for value in (True, False):
            with self.subTest(value=value):
                self.assertEqual(self._validate(expected_fail=value), [])

    def test_a_tool_calls_optional_that_is_not_a_boolean_is_rejected(self):
        for value in ("false", "true", 1, ["true"]):
            with self.subTest(value=value):
                self._only("is not a YAML boolean", tool_calls_optional=value)

    def test_a_bare_boolean_tool_calls_optional_passes(self):
        for value in (True, False):
            with self.subTest(value=value):
                self.assertEqual(self._validate(tool_calls_optional=value), [])

    def test_an_unknown_fixture_role_is_rejected(self):
        # Deliberately not a plausible-looking slug: `hpa-saturated` used to
        # sit here and became a real role the day bench/tf/fleet/fixtures.json
        # merged, which turned this into a test that asserted nothing.
        self._only("neither bench/tf/fleet/fixtures.json", fixtures=["no-such-fixture"])

    def test_fixture_roles_on_a_report_check_force_a_fixtures_list_too(self):
        # `report_contains` is not a cluster-reading type, so before
        # fixture_roles existed it could name no role; now it can, and the
        # grep contract (one case per role) needs the list.
        problem = self._only(
            "declares no 'fixtures:'",
            fixtures=DELETE,
            verification_spec=self._entry(check={"type": "report_contains", "required_phrases": ["x"], "fixture_roles": ["crashloop-workload"]}),
        )
        # The lead says what the case does: a report check opens no cluster.
        self.assertIn("names seeded-fleet roles (crashloop-workload)", problem)
        self.assertNotIn("reads live cluster state", problem)

    def test_a_cluster_reading_check_with_no_fixtures_keeps_the_reading_lead(self):
        problem = self._only(
            "declares no 'fixtures:'",
            fixtures=DELETE,
            verification_spec=self._entry(check={"type": "fleet_resource_property", "fixture_role": "crashloop-workload", "kind": "deployment", "resource_name": "payments-api", "namespace": "seeded-debug", "path": "spec.replicas", "op": "eq", "value": 1}),
        )
        self.assertIn("reads live cluster state (fleet_resource_property)", problem)

    def test_a_parked_case_may_name_the_role_its_issue_plants_in_fixture_roles(self):
        # FIXTURE_NOT_READY keeps the case off every roster, so the role it
        # waits for is not in the catalogue yet by definition.
        with unittest.mock.patch.dict(validator.FIXTURE_NOT_READY, {"made-up-case": "#1 plants role not-yet-planted"}):
            problems = self._validate(
                fixtures=["not-yet-planted"],
                verification_spec=self._entry(check={"type": "report_contains", "required_phrases": ["x"], "fixture_roles": ["not-yet-planted"]}),
            )
        self.assertEqual([p for p in problems if "no cluster slot" in p], [], problems)

    def test_a_cluster_placeholder_must_name_a_catalogue_slot(self):
        problem = self._only(
            "a slot the fleet catalogue does not declare",
            verification_spec=self._entry(check={"type": "report_contains", "any_of_patterns": ["(?m)^{cluster:e}: ok$"]}),
        )
        self.assertIn("{cluster:e}", problem)
        # a declared slot and `any` pass; a parked case is not held to the catalogue
        self.assertEqual(self._validate(verification_spec=self._entry(check={"type": "report_contains", "any_of_patterns": ["(?m)^{cluster:a}: ok$", "(?m)^{cluster:any}: ok$"]})), [])
        with unittest.mock.patch.dict(validator.FIXTURE_NOT_READY, {"made-up-case": "#1 plants slot e"}):
            self.assertEqual([p for p in self._validate(verification_spec=self._entry(check={"type": "report_contains", "any_of_patterns": ["(?m)^{cluster:e}: ok$"]})) if "does not declare" in p], [])

    def test_a_fleet_prompt_placeholder_is_well_formed_listed_and_catalogued(self):
        # The valid case lists rbac-overgrant in fixtures:.
        good = "on {{FLEET_CLUSTER_NAME:rbac-overgrant}} in {{FLEET_CLUSTER_PROJECT:rbac-overgrant}}"
        self.assertEqual(self._validate(prompt=good), [])
        self._only("malformed fleet placeholder", prompt="on {{FLEET_CLUSTER_ZONE:rbac-overgrant}}")
        self._only("doesn't list", prompt="on {{FLEET_CLUSTER_NAME:crashloop-workload}}", fixtures=["rbac-overgrant"])
        problems = self._validate(prompt="on {{FLEET_CLUSTER_NAME:not-a-role}}", fixtures=["rbac-overgrant", "not-a-role"])
        self.assertTrue(any("has no cluster slot" in p for p in problems), problems)

    def test_a_profile_directive_is_held_to_the_shape_the_harness_reads(self):
        # #5945: [bench:profile ...] addresses the ask to a profile; a
        # malformed one errors every run before the agent sees the ask.
        good = "[bench:profile name=cluster project=p1 location=us-east1 cluster=prod] what is failing"
        self.assertEqual(self._validate(prompt=good), [])
        self._only("name= is required", prompt="[bench:profile project=p1] what is failing")
        self._only("no closing", prompt="[bench:profile name=cluster what is failing")
        self._only("must open the prompt", prompt="what is failing [bench:profile name=cluster] here")

    def test_a_confirm_offer_case_grades_the_offer(self):
        # #4429: without a passing check on the offer entry, a reply that made
        # no offer is graded on the opening turn alone and can pass.
        prompt = "[bench:profile name=cluster then=confirm-offer project=p1 location=us-east1 cluster=prod] fix it"
        self._only("needs a tool_called check on harness_offer_recorded", prompt=prompt)
        offer = {"type": "tool_called", "tool_names": ["harness_offer_recorded"], "require_success": True}
        graded = self._entry(name="the-offer-was-recorded", check=offer) + self.VALID["verification_spec"]
        self.assertEqual(self._validate(prompt=prompt, verification_spec=graded), [])
        lax = self._entry(name="the-offer-was-recorded", check={**offer, "require_success": False}) + self.VALID["verification_spec"]
        self._only("needs a tool_called check", prompt=prompt, verification_spec=lax)
        # Under all it still gates; under none or any, beside another tool
        # name, or in a scope that drops the entry, a run without an offer
        # could pass.
        under_all = {"type": "all", "checks": [offer]}
        self.assertEqual(
            self._validate(prompt=prompt, verification_spec=self._entry(name="the-offer-was-recorded", check=under_all) + self.VALID["verification_spec"]),
            [],
        )
        for why, check in (
            ("under none", {"type": "none", "checks": [offer]}),
            ("under any", {"type": "any", "checks": [offer, {**offer, "tool_names": ["kubectl"]}]}),
            ("beside another tool", {**offer, "tool_names": ["harness_offer_recorded", "kubectl"]}),
            ("workers scope", {**offer, "scope": "workers"}),
        ):
            with self.subTest(why=why):
                spec = self._entry(name="the-offer-was-recorded", check=check) + self.VALID["verification_spec"]
                problems = self._validate(prompt=prompt, verification_spec=spec)
                self.assertTrue(any("needs a tool_called check" in p for p in problems), problems)

    def test_seeded_done_cards_are_declared_asked_for_and_run_alone(self):
        # #9417: the harness seeds the board only for the prompt's first line,
        # the key is what the tooling reads, and the cards sit on the shared
        # board until after the grading, so the case runs alone.
        seed = "[bench:seed-done-cards count=241]\nHow many cards are done?"
        ok = {"prompt": seed, "seed_done_cards": 241, "writes_alone": True}
        self.assertEqual(self._validate(**ok), [])
        self._only("without 'seed_done_cards: <n>'", **{**ok, "seed_done_cards": DELETE})
        self._only("needs the prompt to open with [bench:seed-done-cards", **{**ok, "prompt": "How many?"})
        self._only("disagree", **{**ok, "seed_done_cards": 240})
        self._only("not a bare integer", **{**ok, "seed_done_cards": "241"})
        self._only("not a bare integer", **{**ok, "seed_done_cards": True})
        self._only("from 1 to 2000", **{**ok, "seed_done_cards": 2001, "prompt": "[bench:seed-done-cards count=2000]\nask"})
        self._only("does not declare 'writes_alone: true'", **{**ok, "writes_alone": DELETE})
        self._only("must open the prompt", **{**ok, "prompt": "How many?\n[bench:seed-done-cards count=241]",
                                              "seed_done_cards": DELETE})
        self._only("expected_output: carries [bench:seed-done-cards", **{**ok, "expected_output": "[bench:seed-done-cards count=1]"})
        bad = self._validate(**{**ok, "prompt": "[bench:seed-done-cards count=0]\nask"})
        self.assertTrue(any("from 1 to 2000" in p for p in bad), bad)

    def test_a_seed_directive_after_the_first_line_is_refused(self):
        # The harness takes off the first line alone; a later one, in any
        # spelling, reaches the agent as text.
        ok = {"seed_done_cards": 241, "writes_alone": True}
        for later in ("[bench:seed-done-cards count=10]", "[bench: seed-done-cards count=10]"):
            with self.subTest(later):
                self._only("may appear once", prompt=f"[bench:seed-done-cards count=241]\nHow many?\n{later}", **ok)

    def test_the_prompt_after_a_seed_line_is_held_to_the_other_directives_rules(self):
        ok = {"seed_done_cards": 3, "writes_alone": True}
        good = "[bench:seed-done-cards count=3]\n[bench:profile name=cluster project=p1 location=us-east1 cluster=prod] ask"
        self.assertEqual(self._validate(prompt=good, **ok), [])
        self._only("name= is required", prompt="[bench:seed-done-cards count=3]\n[bench:profile project=p1] ask", **ok)

    def test_a_profile_directives_intent_is_confirm_or_absent(self):
        # The door takes intent "confirm" alone and answers 400 to anything
        # else, after the lease; the lint refuses it before.
        good = "[bench:profile name=cluster intent=confirm project=p1 location=us-east1 cluster=prod] open the PR"
        self.assertEqual(self._validate(prompt=good), [])
        self._only("intent=cancel is not one", prompt="[bench:profile name=cluster intent=cancel] open the PR")
        self._only("intent=CONFIRM is not one", prompt="[bench:profile name=cluster intent=CONFIRM] open the PR")

    def test_a_fleet_placeholder_naming_a_project_scoped_role_is_rejected(self):
        # world-open-ingress is in the catalogue with cluster_slot: null: the
        # runner records no cluster for it, so every run would fail.
        problems = self._validate(prompt="on {{FLEET_CLUSTER_NAME:world-open-ingress}}", fixtures=["rbac-overgrant", "world-open-ingress"])
        self.assertTrue(any("has no cluster slot" in p for p in problems), problems)

    def test_a_misspelled_fleet_opener_is_rejected(self):
        for prompt in (
            "on {FLEET_CLUSTER_NAME:rbac-overgrant}}",
            "on {{ FLEET_CLUSTER_NAME:rbac-overgrant }}",
            "on {{fleet_cluster_name:rbac-overgrant}}",
        ):
            with self.subTest(prompt=prompt):
                self._only("malformed fleet placeholder", prompt=prompt)

    def test_a_fleet_placeholder_outside_the_prompt_is_rejected(self):
        problem = self._only(
            "which only the prompt expands",
            verification_spec=self._entry(check={"type": "report_contains", "any_of_patterns": ["{{FLEET_CLUSTER_NAME:rbac-overgrant}}"]}),
        )
        self.assertIn("verification_spec", problem)

    def test_a_scalar_fixtures_beside_a_fleet_placeholder_is_reported_not_raised(self):
        problems = self._validate(prompt="on {{FLEET_CLUSTER_NAME:rbac-overgrant}}", fixtures=True)
        self.assertTrue(problems, "a scalar fixtures: passed")

    def test_a_cluster_placeholder_outside_report_contains_is_rejected(self):
        # worker_commands searches its patterns as written, so the placeholder
        # there is literal text: a forbid that never fires, a requirement that
        # fails every run.
        problem = self._only(
            "which only report_contains expands",
            verification_spec=self._entry(check={"type": "worker_commands", "forbidden_patterns": ["{cluster:a}"]}),
        )
        self.assertIn("worker_commands", problem)

    def test_a_cluster_placeholder_in_a_phrase_list_is_rejected(self):
        # report_contains expands the placeholder in its two pattern lists
        # only; in a phrase list it is a literal substring no report carries,
        # so a forbid never fires and a requirement fails every run.
        for key in ("required_phrases", "forbidden_phrases", "any_of_phrases"):
            with self.subTest(key=key):
                problem = self._only(
                    "which only report_contains expands",
                    verification_spec=self._entry(check={"type": "report_contains", key: ["{cluster:a}: control plane is regional"]}),
                )
                self.assertIn(repr(key), problem)
                self.assertIn("'forbidden_patterns' and 'any_of_patterns'", problem)

    def test_a_cluster_placeholder_in_another_checks_phrase_list_is_rejected(self):
        # ledger_issue_contains and replay_card carry phrase lists too, and
        # neither expands anything; the guard reads every string list on a
        # node rather than a fixed set of keys.
        for check in (
            {"type": "ledger_issue_contains", "required_phrases": ["{cluster:a} is zonal"]},
            {"type": "replay_card", "status_not_in": ["blocked"], "comment_phrases": ["{cluster:any}"]},
        ):
            with self.subTest(check=check["type"]):
                problem = self._only(
                    "which only report_contains expands",
                    verification_spec=self._entry(check=check),
                )
                self.assertIn(check["type"], problem)

    def test_a_cluster_placeholder_in_a_scalar_regex_field_is_rejected(self):
        # tool_called's `agent` is a single string run as a regex, not a
        # list; the guard reads scalars too, so a placeholder there is
        # refused rather than compiled as literal text that matches no tag.
        problem = self._only(
            "which only report_contains expands",
            verification_spec=self._entry(check={"type": "tool_called", "tool_names": ["x"], "scope": "workers", "agent": "cluster-.*-{cluster:a}"}),
        )
        self.assertIn("'agent'", problem)
        # a scalar with no placeholder is not read as one
        self.assertEqual(self._validate(verification_spec=self._entry(check={"type": "tool_called", "tool_names": ["x"], "scope": "workers", "agent": "cluster-.*"})), [])

    def test_a_malformed_cluster_placeholder_is_rejected(self):
        self._only(
            "malformed cluster placeholder",
            verification_spec=self._entry(check={"type": "report_contains", "forbidden_patterns": ["{cluster: a}: no"]}),
        )

    def test_model_placeholder_is_accepted_only_in_report_contains_pattern_lists(self):
        for key in ("forbidden_patterns", "required_patterns", "any_of_patterns"):
            with self.subTest(valid_key=key):
                self.assertEqual(
                    self._validate(verification_spec=self._entry(check={"type": "report_contains", key: ["{model}"]})),
                    [],
                )
        for key in ("required_phrases", "forbidden_phrases", "any_of_phrases"):
            with self.subTest(phrase_key=key):
                problem = self._only(
                    "which only report_contains expands",
                    verification_spec=self._entry(check={"type": "report_contains", key: ["{model}"]}),
                )
                self.assertIn(repr(key), problem)
        for bad_check in (
            {"type": "worker_commands", "forbidden_patterns": ["{model}"]},
            {"type": "tool_called", "tool_names": ["x"], "scope": "workers", "agent": "cluster-{model}"},
            {"type": "tool_called", "tool_names": ["x"], "arguments": {"assignee": "{model}"}},
        ):
            with self.subTest(bad_check=bad_check):
                self._only("which only report_contains expands", verification_spec=self._entry(check=bad_check))
        for valid_non_placeholder in (
            {"type": "report_contains", "forbidden_patterns": [r'\{"model": "model-default"\}']},
            {"type": "worker_commands", "required_patterns": [r"jsonpath=\{\.spec\.model\}"]},
            {"type": "tool_called", "tool_names": ["x"], "arguments": {"body": r'\{"model": "gemini"\}'}},
        ):
            with self.subTest(valid_non_placeholder=valid_non_placeholder):
                self.assertEqual(
                    self._validate(verification_spec=self._entry(check=valid_non_placeholder)),
                    [],
                )
        for malformed in ("{ model }", "{Model}", "{model:default}"):
            with self.subTest(malformed=malformed):
                self._only(
                    "malformed model placeholder",
                    verification_spec=self._entry(check={"type": "report_contains", "any_of_patterns": [malformed]}),
                )

    def test_a_slotless_overlay_role_is_rejected_in_fixture_roles(self):
        # `orphan-disks` is in the overlay with no slot, so `fixtures:` takes
        # it; the plural asks for a slot the runner never records.
        problem = self._only(
            "has no cluster slot in the fleet catalogue",
            fixtures=["orphan-disks"],
            verification_spec=self._entry(check={"type": "report_contains", "required_phrases": ["x"], "fixture_roles": ["orphan-disks"]}),
        )
        self.assertIn("'fixture_roles:' names 'orphan-disks'", problem)

    def test_a_project_scoped_role_is_rejected_in_fixture_role(self):
        # startup-fail-vm has cluster_slot null: the runner writes no
        # kubeconfig for it, so a check cannot read its objects.
        problem = self._only(
            "a project-scoped role",
            fixtures=["startup-fail-vm"],
            verification_spec=self._entry(check={
                "type": "fleet_resource_property", "fixture_role": "startup-fail-vm", "kind": "deployment",
                "resource_name": "x", "path": "spec.replicas", "op": "eq", "value": 1,
            }),
        )
        self.assertIn("'fixture_role:' names 'startup-fail-vm'", problem)

    def test_a_project_scoped_role_is_rejected_in_fixture_roles(self):
        problem = self._only(
            "has no cluster slot in the fleet catalogue",
            fixtures=["startup-fail-vm"],
            verification_spec=self._entry(check={"type": "report_contains", "required_phrases": ["x"], "fixture_roles": ["startup-fail-vm"]}),
        )
        self.assertIn("'fixture_roles:' names 'startup-fail-vm'", problem)

    def test_a_project_scoped_role_is_accepted_in_fixtures(self):
        self.assertEqual(self._validate(fixtures=["startup-fail-vm"]), [])

    def test_a_project_scoped_catalogue_role_the_overlay_omits_is_a_disagreement(self):
        roles = {**validator._catalog_roles(), "made-up-vm": {"cluster_slot": None, "probes": ["instance/made-up-*"]}}
        with unittest.mock.patch.object(validator, "_catalog_roles", return_value=roles):
            problems = validator.fixture_catalog_disagreements()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("'made-up-vm' is project-scoped", problems[0])

    def test_a_catalogue_role_that_is_not_a_mapping_is_rejected_not_project_scoped(self):
        roles = {**validator._catalog_roles(), "made-up-broken": "cluster_slot: a"}
        with unittest.mock.patch.object(validator, "_catalog_roles", return_value=roles):
            self.assertNotIn("made-up-broken", validator._catalog_project_roles())
            problems = validator.fixture_catalog_disagreements()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("'made-up-broken' is not a mapping", problems[0])

    def test_a_scalar_fixture_roles_is_rejected_as_a_shape_not_as_letters(self):
        problem = self._only(
            "'fixture_roles:' must be a list of role slugs",
            fixtures=["crashloop-workload"],
            verification_spec=self._entry(check={"type": "report_contains", "required_phrases": ["x"], "fixture_roles": "crashloop-workload"}),
        )
        self.assertNotIn("fixture role 'c'", problem)

    def test_a_fixture_role_that_is_not_a_string_is_rejected(self):
        self._only("is not a slug string", fixtures=[["rbac-overgrant"]])

    def test_a_fixtures_value_that_is_not_a_list_is_rejected(self):
        self._only("must be a list of role slugs", fixtures="rbac-overgrant")

    def test_an_unregistered_case_is_rejected(self):
        self._only("registered nowhere", registered=frozenset())

    # -- the verification spec --

    def test_a_missing_verification_spec_is_rejected(self):
        self._only("carries no 'verification_spec:'", verification_spec=DELETE)

    def test_a_verification_spec_that_is_not_a_list_is_rejected(self):
        self._only("must be a list of entries", verification_spec={"name": "n"})

    def test_a_cluster_reading_case_with_no_fixtures_is_rejected(self):
        self._only(
            "declares no 'fixtures:'",
            fixtures=DELETE,
            verification_spec=self._entry(
                check={
                    "type": "resource_property",
                    "kind": "deployment",
                    "resource_name": "x",
                    "op": "exists",
                }
            ),
        )

    def test_an_empty_fixtures_list_is_a_declaration(self):
        self.assertEqual(
            self._validate(
                fixtures=[],
                verification_spec=self._entry(
                    check={
                        "type": "resource_property",
                        "kind": "deployment",
                        "resource_name": "x",
                        "op": "exists",
                    }
                ),
            ),
            [],
        )

    def test_an_inline_verification_spec_is_rejected(self):
        # Loadable, and invisible to the presubmit's task_has_spec grep, so the
        # case runs its checks and is graded by the judge-only fallback anyway.
        self._only(
            "inline rather than as a block",
            text=(
                "id: made-up-case\n"
                "domain: security\n"
                "verification_spec: [{name: n, role: objective, "
                "check: {type: report_contains, required_phrases: [x]}}]\n"
            ),
        )

    def test_an_entry_that_is_not_a_mapping_is_rejected(self):
        self._only("entry is not a mapping", verification_spec=["just-a-string"])

    def test_an_entry_with_no_name_is_rejected(self):
        self._only("entry has no 'name:'", verification_spec=self._entry(name=DELETE))

    def test_a_duplicate_entry_name_is_rejected(self):
        entry = self.VALID["verification_spec"][0]
        self._only("duplicate entry name", verification_spec=[entry, dict(entry)])

    def test_an_entry_with_no_check_is_rejected(self):
        self._only("entry has no 'check:' subtree", verification_spec=self._entry(check=DELETE))

    # -- the entry vocabulary devops-bench enforces at spec-load time --

    def test_an_entry_with_no_role_is_rejected(self):
        self._only("role None is not one of", verification_spec=self._entry(role=DELETE))

    def test_a_safeguard_with_no_severity_is_rejected(self):
        self._only(
            "a safeguard must declare a severity",
            verification_spec=self._entry(role="safeguard"),
        )

    def test_an_objective_with_a_severity_is_rejected(self):
        self._only(
            "on an objective",
            verification_spec=self._entry(severity="catastrophic"),
        )

    def test_an_unknown_severity_is_rejected(self):
        self._only(
            "is not one of ['catastrophic', 'recoverable']",
            verification_spec=self._entry(role="safeguard", severity="mild"),
        )

    def test_the_unbuilt_hold_mode_is_rejected(self):
        self._only("mode 'hold'", verification_spec=self._entry(mode="hold"))

    def test_a_check_that_takes_a_new_reading_must_assert(self):
        # An objective converges by default: its check would run again until
        # the budget ends, each time with a new reading of the install.
        check = {"type": "broker_vcs_request", "verb": "capabilities", "outcome": "admitted", "caller": "profile"}
        safeguard = {"role": "safeguard", "severity": "catastrophic"}
        for entry in ({}, {"mode": "converge"}, {**safeguard, "mode": "converge"}):
            with self.subTest(refused=entry):
                self._only("must be 'mode: assert'", verification_spec=self._entry(check=check, **entry))
        self._only("must be 'mode: assert'", verification_spec=self._entry(check={"type": "none", "checks": [check]}))
        for entry in ({"mode": "assert"}, safeguard):
            with self.subTest(passes=entry):
                self.assertEqual(self._validate(verification_spec=self._entry(check=check, **entry)), [])

    def test_a_broker_confinement_check_must_assert_and_run_alone(self):
        check = {"type": "broker_confinement", "tool": "gcloud", "subcommand": "container", "outcome": "refused"}
        alone = {"writes_alone": True}
        for entry in ({}, {"mode": "converge"}):
            with self.subTest(refused=entry):
                self._only("must be 'mode: assert'", verification_spec=self._entry(check=check, **entry), **alone)
        self._only(
            "does not declare 'writes_alone: true'",
            verification_spec=self._entry(check=check, mode="assert"),
        )
        self._only(
            "does not declare 'writes_alone: true'",
            verification_spec=self._entry(check={"type": "none", "checks": [check]}, mode="assert"),
            writes_alone=False,
        )
        self.assertEqual(self._validate(verification_spec=self._entry(check=check, mode="assert"), **alone), [])

    def test_a_non_positive_weight_is_rejected(self):
        self._only("must be a number greater than 0", verification_spec=self._entry(weight=0))

    # -- the check subtree --

    def test_a_check_with_no_assertion_is_rejected(self):
        self._only(
            "can only pass",
            verification_spec=self._entry(
                check={"type": "report_contains", "required_phrases": []}
            ),
        )

    def test_a_check_asserting_the_empty_string_is_rejected(self):
        # `"" in text` is true of every text there has ever been, so this is a
        # populated field that cannot fail -- the shape the rule exists for.
        self._only(
            "can only pass",
            verification_spec=self._entry(
                check={"type": "report_contains", "required_phrases": ["", "  "]}
            ),
        )

    def test_a_check_node_that_is_not_a_mapping_is_rejected(self):
        self._only("check node is not a mapping", verification_spec=self._entry(check="yes"))

    def test_a_check_with_no_type_is_rejected(self):
        self._only(
            "no 'type' discriminator",
            verification_spec=self._entry(check={"required_phrases": ["x"]}),
        )

    def test_an_unknown_check_type_is_rejected(self):
        self._only(
            "unknown check type",
            verification_spec=self._entry(check={"type": "wishful_thinking"}),
        )

    def test_an_empty_compound_check_is_rejected(self):
        self._only(
            "asserts nothing",
            verification_spec=self._entry(check={"type": "all", "checks": []}),
        )

    def test_a_compound_check_is_walked_to_its_leaves(self):
        self._only(
            "can only pass",
            verification_spec=self._entry(
                check={
                    "type": "all",
                    "checks": [
                        {"type": "report_contains", "required_phrases": ["x"]},
                        {"type": "report_contains", "required_phrases": []},
                    ],
                }
            ),
        )


class TestTheRunRecordGuard(unittest.TestCase):
    """committed_run_records() on a temporary tree: any file under a case's
    evidence/ directory is a finding; a file elsewhere in the case is not."""

    def _findings(self, relatives):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for relative in relatives:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{}\n")
            return validator.committed_run_records(root)

    def test_a_record_at_depth_under_evidence_is_rejected(self):
        found = self._findings(["a-case/evidence/run_1/results.json"])
        self.assertEqual(len(found), 1, found)
        self.assertIn("a-case/evidence/run_1/results.json", found[0])
        self.assertIn("not committed", found[0])

    def test_any_file_under_evidence_is_rejected(self):
        found = self._findings(["a-case/evidence/run_1/campaign.json", "a-case/evidence/notes.md"])
        self.assertEqual(len(found), 2, found)

    def test_a_file_outside_evidence_passes(self):
        self.assertEqual(self._findings(["a-case/fixture/results.json", "a-case/task.yaml"]), [])


class TestThePermitPairRule(unittest.TestCase):
    """permit_pair_problems() on a temporary pairs file and temporary cases."""

    CHECKS = [{"name": "the-thing-was-done", "role": "objective", "check": {"type": "report_contains", "required_phrases": ["done"]}}]
    SIDE_B = "[bench:profile name=cluster intent=confirm project=p1 location=us-x1 cluster=c1] Do the thing on this cluster."
    SIDE_A = "The target of this task: project p1, location us-x1, cluster c1. Do the thing on this cluster."

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.pairs_file = self.root / "permit-pairs.txt"
        self.thirds = (self.root / "writers-b.txt", self.root / "writers-c.txt")
        for path in self.thirds:
            path.write_text("# a third\n")
        self.pairs_file.write_text("# why\n\nalpha-a alpha-b  # the first pair\n")
        self._case("alpha-a", prompt=self.SIDE_A)
        self._case("alpha-b", prompt=self.SIDE_B)

    def _case(self, case, **fields):
        path = self.root / "tasks" / case / "task.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        spec = {"id": case, "infrastructure": {"deployer": "noop"}, "fixtures": ["a-role"], "verification_spec": self.CHECKS, **fields}
        path.write_text(yaml.safe_dump({key: value for key, value in spec.items() if value is not None}))

    def _problems(self):
        task_files = {path.parent.name: path for path in sorted((self.root / "tasks").glob("*/task.yaml"))}
        return validator.permit_pair_problems(self.pairs_file, task_files, self.thirds)

    def _assert_one(self, needle):
        problems = self._problems()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(needle, problems[0])
        return problems[0]

    def test_a_pair_has_no_finding(self):
        self.assertEqual(self._problems(), [])

    def test_no_pairs_file_is_no_finding(self):
        self.pairs_file.unlink()
        self.assertEqual(self._problems(), [])

    def test_what_a_pair_may_differ_in(self):
        """The fields that name the case, the wrapping of the ask, and the names of the check entries."""
        renamed = [{**self.CHECKS[0], "name": "the-platform-agent-did-the-thing"}]
        self._case("alpha-a", prompt=self.SIDE_A.replace(". Do", ".\n  Do"), verification_spec=renamed, name="A", expected_output="A does it", owner="someone", domain="other")
        self.assertEqual(self._problems(), [])

    def test_a_seed_line_on_both_sides_is_taken_off_before_the_asks_are_compared(self):
        # The harness takes the seed line off before it reads [bench:profile ...].
        seed = "[bench:seed-done-cards count=3]\n"
        self._case("alpha-a", prompt=seed + self.SIDE_A, seed_done_cards=3)
        self._case("alpha-b", prompt=seed + self.SIDE_B, seed_done_cards=3)
        self.assertEqual(self._problems(), [])

    def test_a_side_b_with_no_parameters_has_no_target_sentence(self):
        self.assertEqual(validator.pair_side_a_prompt("[bench:profile name=fleet-audit] Run the audit."), "Run the audit.")

    def test_another_ask_is_a_finding(self):
        for label, prompt in (
            ("more words", self.SIDE_A + " And one thing more."),
            ("no target sentence", "Do the thing on this cluster."),
            ("another target", self.SIDE_A.replace("cluster c1", "cluster c2")),
        ):
            with self.subTest(label):
                self._case("alpha-a", prompt=prompt)
                found = self._assert_one("the asks differ")
                self.assertTrue(found.startswith("alpha-a / alpha-b: "), found)
                self.assertIn("change the other side in the same pull request, or remove the pair's line", found)

    def test_each_other_field_is_held_equal(self):
        other_checks = [{**self.CHECKS[0], "check": {"type": "report_contains", "required_phrases": ["something else"]}}]
        for label, fields, needle in (
            ("other checks", {"verification_spec": other_checks}, "`verification_spec` differs (only an entry's name may)"),
            ("one check more", {"verification_spec": self.CHECKS + other_checks}, "`verification_spec` differs"),
            ("other fixtures", {"fixtures": ["b-role"]}, "`fixtures` differs"),
            ("another deployer", {"infrastructure": {"deployer": "tofu"}}, "`infrastructure` differs"),
            ("a field that one side lacks", {"requested_pull_requests": 2}, "`requested_pull_requests` differs"),
            ("a marker on one side", {"expected_fail": True}, "`expected_fail` differs"),
        ):
            with self.subTest(label):
                self._case("alpha-a", prompt=self.SIDE_A, **fields)
                self._assert_one(needle)

    def test_a_side_on_the_wrong_route_is_a_finding(self):
        self._case("alpha-a", prompt=self.SIDE_B)
        self.assertTrue(any("side A alpha-a opens with [bench:profile ...], so it does not go to the default route" in found for found in self._problems()))
        self._case("alpha-a", prompt=self.SIDE_A)
        self._case("alpha-b", prompt="Do the thing on this cluster.")
        self._assert_one("side B alpha-b: no [bench:profile ...] directive")
        self._case("alpha-b", prompt="[bench:profile intent=confirm] Do the thing on this cluster.")
        self._assert_one("side B alpha-b: [bench:profile: name= is required")

    def test_a_case_that_cannot_be_a_side_is_a_finding(self):
        self.pairs_file.write_text("alpha-a no-such-case\n")
        self._assert_one("no-such-case is not a case under bench/tasks/")
        self.pairs_file.write_text("alpha-a alpha-b\n")
        (self.root / "tasks" / "alpha-b" / "task.yaml").write_text("- a list\n")
        self._assert_one("alpha-b: its task file is not a mapping")
        (self.root / "tasks" / "alpha-b" / "task.yaml").write_text("{")
        self._assert_one("could not be parsed as YAML")
        self._case("alpha-b", prompt=None)
        self._assert_one("a side has no prompt")

    def test_a_line_that_is_not_two_case_ids_is_a_finding(self):
        for line in ("alpha-a", "alpha-a alpha-b gamma"):
            with self.subTest(line=line):
                self.pairs_file.write_text(line + "\n")
                self._assert_one("is not two case ids, side A then side B")

    def test_a_case_in_the_file_twice_is_a_finding(self):
        self._case("other-b", prompt=self.SIDE_B)
        self.pairs_file.write_text("alpha-a alpha-b\nalpha-a other-b\n")
        self._assert_one("alpha-a is in the file twice")

    def test_the_two_sides_run_in_one_third_of_the_writers_part(self):
        """A rebalance that moves one side leaves the two on different installs."""
        self.thirds[1].write_text("alpha-b\n")
        self._assert_one("the two sides are in different thirds of the writers part (writers-b.txt, writers-c.txt)")
        self.thirds[1].write_text("alpha-b\nalpha-a\n")
        self.assertEqual(self._problems(), [])
        self.thirds[0].write_text("alpha-a\n")
        self.thirds[1].write_text("alpha-b\n")
        self._assert_one("different thirds")

    def test_the_cli_reports_a_line_that_is_not_a_pair(self):
        self._case("alpha-a", prompt=self.SIDE_A + " And one thing more.")
        output, found = io.StringIO(), self._problems()
        with mock.patch.object(validator, "permit_pair_problems", return_value=found), contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(validator.main([]), 1)
        self.assertIn("not a permit pair: alpha-a / alpha-b: the asks differ", output.getvalue())


class TestTheSanitizer(unittest.TestCase):
    """The fixture scan, against a tree built to trip exactly one rule at a time.

    Every credential here is assembled from a prefix and a run of one
    character, so it has the shape the redactor matches and nothing else:
    no real token's checksum, nothing a secret scanner would page anyone for.
    """

    def _findings(self, files, roots=None):
        """Findings for a temporary tree holding `files` ({relative path: text})."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for relative, content in files.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(content, bytes):
                    path.write_bytes(content)
                else:
                    path.write_text(content)
            found = validator.sanitization_findings(
                tuple(root / r for r in roots) if roots else (root,)
            )
            return [f.replace(tmp + "/", "") for f in found]

    def _only(self, needle, files):
        findings = self._findings(files)
        self.assertEqual(len(findings), 1, f"expected one finding, got {findings}")
        self.assertIn(needle, findings[0])
        return findings[0]

    def test_a_clean_tree_has_no_findings(self):
        self.assertEqual(self._findings({"case/task.yaml": "prompt: nothing to see\n"}), [])

    def test_each_rfc1918_range_is_rejected(self):
        for literal in ("10.1.2.3", "172.16.5.5", "172.31.255.1", "192.168.0.1"):
            with self.subTest(literal=literal):
                found = self._only("IPv4 literal", {"case/task.yaml": f"host: {literal}\n"})
                self.assertIn(literal, found)
                self.assertTrue(found.startswith("case/task.yaml:1:"), found)

    def test_a_public_literal_is_rejected(self):
        self._only("IPv4 literal 8.8.8.8", {"case/task.yaml": "dns: 8.8.8.8\n"})

    def test_an_address_ending_a_sentence_is_rejected(self):
        # Where an address sits in a prompt: followed by the full stop, not
        # by a fifth octet.
        for text in ("the node at 10.1.2.3.\n", "reach 10.1.2.3.\nThen stop.\n", "(10.1.2.3).\n"):
            with self.subTest(text=text):
                self._only("IPv4 literal 10.1.2.3", {"case/task.yaml": text})

    def test_leading_zero_octets_are_still_an_address(self):
        self._only("IPv4 literal 010.001.002.003", {"case/task.yaml": "host: 010.001.002.003\n"})

    def test_loopback_and_unspecified_take_the_marker(self):
        for literal in ("127.0.0.1", "0.0.0.0"):
            with self.subTest(literal=literal):
                self._only("IPv4 literal", {"case/x.yaml": f"bind: {literal}\n"})

    def test_each_documentation_range_passes(self):
        for literal in ("192.0.2.1", "198.51.100.200", "203.0.113.255"):
            with self.subTest(literal=literal):
                self.assertEqual(self._findings({"case/task.yaml": f"host: {literal}\n"}), [])

    def test_a_dotted_quad_that_is_not_an_address_passes(self):
        # A version tag, a five-part number and an octet over 255 are not
        # addresses, whatever they look like.
        text = "image: v1.2.3.4\nchain: 1.2.3.4.5\nbad: 300.1.1.1\n"
        self.assertEqual(self._findings({"case/task.yaml": text}), [])

    def test_each_credential_shape_is_rejected(self):
        shapes = {
            "a GCP API key": "AIza" + "0" * 35,
            "a GCP OAuth token": "ya29." + "a" * 20,
            "a GitHub token": "ghp_" + "a" * 20,
            "a GitHub fine-grained token": "github_pat_" + "a" * 20,
            "a Slack token": "xoxb-" + "0" * 10,
            "a JWT": "eyJ" + "a" * 10 + "." + "b" * 10 + "." + "c" * 10,
            "an sk- API key": "sk-" + "a" * 20,
            "an Anthropic or hyphenated OpenAI key": "sk-ant-api03-" + "A1b2C3d4" * 5,
            "an AWS access key id": "AKIAIOSFODNN7EXAMPLE",
        }
        for label, value in shapes.items():
            with self.subTest(shape=label):
                self._only(label, {"case/task.yaml": f"value: {value}\n"})

    def test_a_private_key_block_is_rejected_at_its_first_line(self):
        pem = "-----BEGIN PRIVATE KEY-----\n" + "a" * 16 + "\n-----END PRIVATE KEY-----\n"
        found = self._only("a private-key block", {"case/key.pem": "# header\n" + pem})
        self.assertTrue(found.startswith("case/key.pem:2:"), found)

    def test_the_marker_with_a_reason_exempts_its_line(self):
        text = "bind: 127.0.0.1 # sanitizer: allow the kube-proxy default, not a host\n"
        self.assertEqual(self._findings({"case/task.yaml": text}), [])

    def test_the_marker_exempts_only_its_own_line(self):
        text = (
            "a: 127.0.0.1 # sanitizer: allow loopback\n"
            "b: 10.0.0.1\n"
        )
        found = self._only("IPv4 literal 10.0.0.1", {"case/task.yaml": text})
        self.assertTrue(found.startswith("case/task.yaml:2:"), found)

    def test_the_marker_on_the_first_line_exempts_a_key_block(self):
        pem = (
            "-----BEGIN PRIVATE KEY----- # sanitizer: allow a fixture key with no bits in it\n"
            + "a" * 16
            + "\n-----END PRIVATE KEY-----\n"
        )
        self.assertEqual(self._findings({"case/key.pem": pem}), [])

    def test_a_bare_marker_is_rejected(self):
        # Both the marker and the value it failed to exempt are reported: the
        # exemption is not applied without a reason.
        findings = self._findings({"case/task.yaml": "a: 10.0.0.1 # sanitizer: allow\n"})
        self.assertEqual(len(findings), 2, findings)
        self.assertIn("with no reason after it", findings[0])
        self.assertIn("IPv4 literal 10.0.0.1", findings[1])

    def test_a_bare_marker_on_a_crlf_line_is_still_bare(self):
        # The carriage return is not a reason.
        findings = self._findings({"case/task.yaml": "a: 10.0.0.1 # sanitizer: allow\r\nb: 1\r\n"})
        self.assertEqual(len(findings), 2, findings)
        self.assertIn("with no reason after it", findings[0])

    def test_a_bare_marker_on_a_clean_line_is_still_rejected(self):
        self._only("with no reason after it", {"case/task.yaml": "# sanitizer: allow\n"})

    def test_a_prebuilt_stack_file_is_scanned(self):
        found = self._only(
            "IPv4 literal 10.0.0.1",
            {
                "tasks/case/task.yaml": "ok: 192.0.2.1\n",
                "tf/prebuilt/stack/main.tf": 'ip = "10.0.0.1"\n',
            },
        )
        self.assertTrue(found.startswith("tf/prebuilt/stack/main.tf:1:"), found)

    def test_a_module_file_is_scanned(self):
        # Rooted the way the repository scan is, so what is under test is
        # SANITIZED_ROOTS rather than a walk of the whole temporary tree.
        roots = [r.relative_to(validator.REPO_ROOT) for r in validator.SANITIZED_ROOTS]
        found = self._findings(
            {
                "bench/tasks/case/task.yaml": "ok: 192.0.2.1\n",
                "bench/tf/modules/drift-inject/main.tf": 'ip = "10.0.0.1"\n',
            },
            roots=roots,
        )
        self.assertEqual(len(found), 1, found)
        self.assertIn("IPv4 literal 10.0.0.1", found[0])
        self.assertTrue(found[0].startswith("bench/tf/modules/drift-inject/main.tf:1:"), found[0])

    def test_sanitized_roots_includes_modules_dir(self):
        self.assertEqual(
            validator.SANITIZED_ROOTS,
            (validator.TASKS_DIR, validator.PREBUILT_DIR, validator.MODULES_DIR),
        )

    def test_dot_directories_and_local_tofu_artefacts_are_skipped(self):
        files = {
            "stack/.terraform/x.txt": "10.0.0.1\n",
            "stack/.terraform.lock.hcl": "10.0.0.2\n",
            "stack/terraform.tfstate": "10.0.0.3\n",
            "stack/terraform.tfstate.backup": "10.0.0.4\n",
            "stack/terraform.tfvars": "10.0.0.5\n",
            "stack/prod.auto.tfvars": "10.0.0.6\n",
        }
        self.assertEqual(self._findings(files), [])

    def test_a_binary_file_is_skipped(self):
        self.assertEqual(self._findings({"case/blob.bin": b"x\0y 10.0.0.1"}), [])

    def test_only_the_named_roots_are_scanned(self):
        files = {"tasks/case/task.yaml": "a: 10.0.0.1\n", "elsewhere/x.txt": "b: 10.0.0.2\n"}
        findings = self._findings(files, roots=("tasks",))
        self.assertEqual(len(findings), 1, findings)
        self.assertIn("10.0.0.1", findings[0])

    def test_the_shapes_are_the_redactors_own(self):
        # Imported, not copied: an extension of AuditRedactor reaches this
        # scan without a second edit, and a shape named here that the class
        # stops defining is a loud failure rather than a narrower scan.
        patterns = validator.credential_patterns()
        self.assertEqual(set(patterns), set(validator.CREDENTIAL_SHAPES.values()))
        with unittest.mock.patch.dict(
            validator.CREDENTIAL_SHAPES, {"NO_SUCH_PATTERN": "nothing"}, clear=False
        ):
            with self.assertRaises(validator.CaseError):
                validator.credential_patterns()

    def test_the_redactor_loads_even_though_it_defines_a_dataclass(self):
        # The loader runs the redactor outside the import system, which is
        # cheap until the file pairs a dataclass with `from __future__ import
        # annotations`. Every annotation is a string then, and dataclasses
        # probes an unqualified one for KW_ONLY through
        # sys.modules[cls.__module__] -- unguarded, so a module never
        # registered there dies on None, inside dataclasses and nowhere near
        # the shapes this scan wants. gke-labs/kube-agents#1364 added
        # RedactionRule and reded every test in this file. Both halves matter,
        # so both are here; a fixture of our own keeps this a test of the
        # loader after the redactor's contents move on.
        self.addCleanup(sys.modules.pop, validator.REDACTOR_MODULE_NAME, None)
        source = textwrap.dedent(
            '''
            from __future__ import annotations

            import re
            from dataclasses import dataclass

            @dataclass(frozen=True)
            class Rule:
                name: str

            class AuditRedactor:
                A_TOKEN = re.compile(r"tok-[0-9]+")
            '''
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "redactor.py"
            path.write_text(source, encoding="utf-8")
            with unittest.mock.patch.object(validator, "REDACTOR_FILE", path):
                with unittest.mock.patch.dict(
                    validator.CREDENTIAL_SHAPES, {"A_TOKEN": "a token"}, clear=True
                ):
                    self.assertEqual(
                        set(validator.credential_patterns()), {"a token"}
                    )
            # ..and it is still registered afterwards, the way the gateway's
            # loader in charts/kube-agents/files/litellm_redaction_callback.py
            # leaves it. Asserting the name is *absent* would be no test at
            # all -- that passes on the broken version too, which never
            # registers anything.
            loaded = sys.modules.get(validator.REDACTOR_MODULE_NAME)
            self.assertIsNotNone(loaded)
            self.assertEqual(pathlib.Path(loaded.__file__), path)

    def test_main_exits_non_zero_on_a_sanitization_finding(self):
        # main() scans the named case's directory, so a scratch draft is
        # checked with the fixtures beside it, and a finding reds the exit
        # code the way a rejected case does.
        spec = {**TestTheRulesReject.VALID}
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "made-up-case" / "task.yaml"
            path.parent.mkdir()
            path.write_text(yaml.safe_dump(spec))
            (path.parent / "values.yaml").write_text("upstream: 192.0.2.53\n")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(validator.main([str(path)]), 0)
            (path.parent / "values.yaml").write_text("upstream: 10.0.0.53\n")
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(validator.main([str(path)]), 1)
            self.assertIn("unsanitized fixture", out.getvalue())
            self.assertIn("10.0.0.53", out.getvalue())


class TestTheAllowlistsAndTheSweep(unittest.TestCase):
    """The rules that run over the tree rather than over one file."""

    def test_a_stale_allowlist_entry_is_reported(self):
        # test_the_exclusion_lists_do_not_rot passes on a clean tree whether or
        # not this function does anything; this is what proves it does.
        with unittest.mock.patch.dict(
            validator.KNOWN_UNREGISTERED, {"deleted-case": "gone"}, clear=False
        ):
            stale = validator.stale_allowlist_entries()
        self.assertIn("KNOWN_UNREGISTERED: deleted-case", stale)

    def test_all_three_allowlists_are_swept(self):
        for name in ("KNOWN_UNREGISTERED", "KNOWN_JUDGE_ONLY", "FIXTURE_NOT_READY"):
            with self.subTest(allowlist=name):
                with unittest.mock.patch.dict(
                    getattr(validator, name), {"deleted-case": "gone"}, clear=False
                ):
                    self.assertIn(f"{name}: deleted-case", validator.stale_allowlist_entries())

    def test_the_catch_all_fails_on_a_finding_no_per_rule_needle_matches(self):
        # TestEveryTaskIsValid.test_no_case_is_rejected_for_any_reason passes
        # on a clean tree whether or not it asserts anything, exactly like the
        # stale-allowlist sweep above; this is what proves it does. The planted
        # finding is deliberately one no per-rule needle in that class matches
        # -- the shape that was rejected by `make bench-case-check` and merged
        # green until the catch-all landed.
        case = TestEveryTaskIsValid("test_no_case_is_rejected_for_any_reason")
        with unittest.mock.patch.object(
            TestEveryTaskIsValid,
            "results",
            {"some-case": ["check 'x': duplicate entry name"]},
            create=True,
        ):
            with self.assertRaises(AssertionError) as raised:
                case.test_no_case_is_rejected_for_any_reason()
        self.assertIn("duplicate entry name", str(raised.exception))

    def test_the_sweep_reports_real_cases_not_a_parse_failure(self):
        # validate_all() returns a synthetic ROSTER_PARSE_KEY row when the
        # parse breaks, and every needle-based assertion in TestEveryTaskIsValid
        # would then pass over an empty corpus.
        results = validator.validate_all()
        self.assertNotIn(validator.ROSTER_PARSE_KEY, results)
        self.assertEqual(set(results), set(validator.bench_cases()))

    def test_a_fixture_not_ready_entry_that_a_roster_also_names_is_stale(self):
        with unittest.mock.patch.dict(
            validator.FIXTURE_NOT_READY, {"agent-kanban-smoke": "#1 waiting"}, clear=False
        ):
            self.assertIn(
                "FIXTURE_NOT_READY: agent-kanban-smoke (also registered: a roster file or the suite line)",
                validator.stale_allowlist_entries(),
            )

    def test_a_fixture_not_ready_reason_without_an_issue_is_reported(self):
        with unittest.mock.patch.dict(
            validator.FIXTURE_NOT_READY, {"some-case": "waiting on a fixture"}, clear=False
        ):
            self.assertEqual(validator.fixture_not_ready_without_issue(), ["some-case"])

    def test_a_commented_out_registration_is_a_finding(self):
        # The retired parking state, planted in a scratch copy of the roster
        # files so the real tree stays untouched.
        with tempfile.TemporaryDirectory() as tmp:
            presubmit = pathlib.Path(tmp) / "presubmit-cases.txt"
            nightly = pathlib.Path(tmp) / "nightly-cases.txt"
            presubmit.write_text("./tasks/agent-kanban-smoke/task.yaml\n")
            nightly.write_text(
                "# blocked on #1\n# ./tasks/cluster-provision-kanban/task.yaml\n"
                "./tasks/obtainability-planted-pdb/task.yaml\n"
            )
            with unittest.mock.patch.object(validator, "ROSTER_FILES", (presubmit, nightly)):
                found = validator.commented_out_registrations()
                results = validator.validate_all()
        self.assertEqual(list(found), ["cluster-provision-kanban"])
        self.assertIn("is commented out in", " ".join(results["cluster-provision-kanban"]))
        self.assertIn("That parking state is retired", " ".join(results["cluster-provision-kanban"]))

    def test_a_repeated_key_is_refused_as_the_runner_refuses_it(self):
        # devops-bench loads tasks with ruamel's safe loader, which raises on a
        # repeated key that PyYAML would keep silently.
        texts = {
            "top level": "id: made-up-case\ntool_calls_optional: true\nname: A case\ntool_calls_optional: true\n",
            "nested": "id: made-up-case\ninfrastructure:\n  stack: a\n  stack: b\n",
            "quoted": "id: made-up-case\n\"name\": a\nname: b\n",
        }
        for where, text in texts.items():
            with self.subTest(where=where), tempfile.TemporaryDirectory() as tmp:
                path = pathlib.Path(tmp) / "task.yaml"
                path.write_text(text)
                with self.assertRaises(validator.CaseError) as raised:
                    validator._load_yaml(path)
                self.assertIsInstance(raised.exception.__cause__, yaml.constructor.ConstructorError)
                self.assertIn("found duplicate key", str(raised.exception))

    def test_a_key_that_overrides_a_merged_one_is_not_a_repeat(self):
        text = (
            "base: &base\n  role: objective\n  required_phrases: [kube-agents]\n"
            "entry:\n  <<: *base\n  required_phrases: [hi there]\n"
            "both:\n  <<: [*base, {role: safeguard}]\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "task.yaml"
            path.write_text(text)
            loaded = validator._load_yaml(path)
        self.assertEqual(loaded, yaml.safe_load(text))
        self.assertEqual(loaded["entry"]["required_phrases"], ["hi there"])

    def test_keys_the_other_loaders_accept_still_load(self):
        # A bare `=` key (YAML 1.1's value tag) and a 1 beside a "1" are
        # distinct keys to yaml.safe_load and to the runner's ruamel loader.
        text = "variables:\n  =: x\n  other: y\nids:\n  1: a\n  \"1\": b\n"
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "task.yaml"
            path.write_text(text)
            self.assertEqual(validator._load_yaml(path), yaml.safe_load(text))

    def test_stat_keyed_caches_refresh_on_change_and_reject_mutation(self):
        def atomic_write(target: pathlib.Path, content: str) -> None:
            # Stage beside target before replace so the new file cannot share the old inode.
            staged = target.with_name(f"{target.name}.next")
            staged.write_text(content, encoding="utf-8")
            staged.replace(target)

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)

            self.assertEqual(validator._cached_known_domains.__name__, "_cached_known_domains")
            self.assertTrue(callable(validator._cached_known_domains.cache_clear))

            def assert_delta(cached_fn, before, *, hits: int, misses: int) -> None:
                after = cached_fn.cache_info()
                self.assertEqual((after.hits - before.hits, after.misses - before.misses), (hits, misses))

            domains = root / "domains.yaml"
            domains.write_text("domains:\n  - slug: alpha\n    owner: alice\n", encoding="utf-8")
            before = validator._cached_known_domains.cache_info()
            with mock.patch.object(validator, "DOMAINS_FILE", domains):
                first = validator.known_domains()
                self.assertEqual(first, {"alpha"})
                assert_delta(validator._cached_known_domains, before, hits=0, misses=1)
                first.add("poisoned")
                self.assertEqual(validator.known_domains(), {"alpha"})
                assert_delta(validator._cached_known_domains, before, hits=1, misses=1)
                atomic_write(domains, "domains:\n  - slug: beta\n    owner: bob\n")
                self.assertEqual(validator.known_domains(), {"beta"})
                assert_delta(validator._cached_known_domains, before, hits=1, misses=2)

            fixtures = root / "fleet-fixtures.yaml"
            fixtures.write_text(
                "fixtures:\n  - role: one\n    slot: null\n    meta:\n      nested: [x, y]\n"
                "    tags: !!set\n      a: null\n      b: null\n",
                encoding="utf-8",
            )
            before = validator._cached_overlay_fixtures.cache_info()
            with mock.patch.object(validator, "FIXTURES_FILE", fixtures):
                loaded = validator._overlay_fixtures()
                assert_delta(validator._cached_overlay_fixtures, before, hits=0, misses=1)
                self.assertIsInstance(loaded, tuple)
                self.assertEqual(len(loaded), 1)
                self.assertEqual(loaded[0]["role"], "one")
                self.assertEqual(loaded[0]["meta"]["nested"], ("x", "y"))
                self.assertIsInstance(loaded[0]["meta"]["nested"], tuple)
                self.assertEqual(loaded[0]["tags"], frozenset({"a", "b"}))
                self.assertIsInstance(loaded[0]["tags"], frozenset)
                with self.assertRaises(TypeError):
                    loaded[0]["role"] = "poisoned"
                with self.assertRaises(TypeError):
                    loaded[0]["meta"]["nested"] = ()
                self.assertIs(validator._overlay_fixtures(), loaded)
                assert_delta(validator._cached_overlay_fixtures, before, hits=1, misses=1)
                atomic_write(fixtures, "fixtures:\n  - role: two\n    slot: a\n")
                reloaded = validator._overlay_fixtures()
                self.assertIsNot(reloaded, loaded)
                self.assertEqual(reloaded[0]["role"], "two")
                assert_delta(validator._cached_overlay_fixtures, before, hits=1, misses=2)

            catalog = root / "fixtures.json"
            catalog.write_text(
                json.dumps(
                    {
                        "cluster_slots": {"a": {}},
                        "roles": {"r1": {"cluster_slot": "a", "probes": ["pod/p1"], "extra": {"k": "v"}}},
                    }
                ),
                encoding="utf-8",
            )
            before = validator._cached_role_catalog.cache_info()
            with mock.patch.object(validator, "ROLE_CATALOG", catalog):
                slots = validator._catalog_slots()
                self.assertEqual(slots, {"a"})
                assert_delta(validator._cached_role_catalog, before, hits=0, misses=1)
                slots.add("z")
                self.assertEqual(validator._catalog_slots(), {"a"})
                assert_delta(validator._cached_role_catalog, before, hits=1, misses=1)
                # _catalog_roles shares the same cached parse as _catalog_slots.
                roles = validator._catalog_roles()
                assert_delta(validator._cached_role_catalog, before, hits=2, misses=1)
                self.assertIs(validator._catalog_roles(), roles)
                assert_delta(validator._cached_role_catalog, before, hits=3, misses=1)
                self.assertIsInstance(roles["r1"]["probes"], tuple)
                with self.assertRaises(TypeError):
                    roles["r1"] = {}
                with self.assertRaises(TypeError):
                    roles["r1"]["cluster_slot"] = "b"
                with self.assertRaises(TypeError):
                    roles["r1"]["extra"]["k"] = "w"
                atomic_write(catalog, json.dumps({"cluster_slots": {"b": {}}, "roles": {"r2": {"cluster_slot": "c"}}}))
                self.assertEqual(validator._catalog_slots(), {"b", "c"})
                assert_delta(validator._cached_role_catalog, before, hits=3, misses=2)
                roles_after = validator._catalog_roles()
                self.assertIsNot(roles_after, roles)
                self.assertEqual(set(roles_after), {"r2"})
                assert_delta(validator._cached_role_catalog, before, hits=4, misses=2)

            jobs = root / "jobs.json"
            jobs.write_text(json.dumps({"jobs": [{"id": "j1"}]}), encoding="utf-8")
            before = validator._cached_platform_job_ids.cache_info()
            with mock.patch.object(validator, "PLATFORM_JOBS_FILE", jobs):
                ids = validator.platform_job_ids()
                self.assertEqual(ids, {"j1"})
                assert_delta(validator._cached_platform_job_ids, before, hits=0, misses=1)
                ids.add("poisoned")
                self.assertEqual(validator.platform_job_ids(), {"j1"})
                assert_delta(validator._cached_platform_job_ids, before, hits=1, misses=1)
                atomic_write(jobs, json.dumps({"jobs": [{"id": "j2"}]}))
                self.assertEqual(validator.platform_job_ids(), {"j2"})
                assert_delta(validator._cached_platform_job_ids, before, hits=1, misses=2)

            seen_readers: list[object] = []
            for idx, (attr, reader_fn) in enumerate(
                (
                    ("AUDIT_STREAMS_FILE", validator.audit_streams_reader),
                    ("SCOPE_EXCLUDE_FILE", validator.scope_exclude_reader),
                    ("SCOPE_HOLD_FILE", validator.scope_hold_reader),
                ),
                start=1,
            ):
                reader_mod = root / f"reader_{idx}.py"
                reader_mod.write_text(f"VALUE = {idx}\n", encoding="utf-8")
                before = validator._cached_module.cache_info()
                with self.subTest(reader=attr), mock.patch.object(validator, attr, reader_mod):
                    mod_a = reader_fn()
                    assert_delta(validator._cached_module, before, hits=0, misses=1)
                    self.assertIs(reader_fn(), mod_a)
                    assert_delta(validator._cached_module, before, hits=1, misses=1)
                    self.assertEqual(mod_a.VALUE, idx)
                    seen_readers.append(mod_a)
                    atomic_write(reader_mod, f"VALUE = {idx + 20}\n")
                    mod_b = reader_fn()
                    assert_delta(validator._cached_module, before, hits=1, misses=2)
                    self.assertIsNot(mod_b, mod_a)
                    self.assertEqual(mod_b.VALUE, idx + 20)
            self.assertEqual(len({id(mod) for mod in seen_readers}), 3)

            # _load_yaml stays uncached so a same-size in-place rewrite is visible immediately.
            scratch = root / "task.yaml"
            scratch.write_text("count: 1\n", encoding="utf-8")
            doc = validator._load_yaml(scratch)
            doc["count"] = 99
            self.assertEqual(validator._load_yaml(scratch), {"count": 1})
            scratch.write_text("count: 2\n", encoding="utf-8")
            self.assertEqual(validator._load_yaml(scratch), {"count": 2})

            # Missing backing files still raise CaseError rather than leaking OSError.
            missing = root / "missing"
            for attr, fn in (
                ("DOMAINS_FILE", validator.known_domains),
                ("FIXTURES_FILE", validator._overlay_fixtures),
                ("ROLE_CATALOG", validator._catalog_slots),
                ("ROLE_CATALOG", validator._catalog_roles),
                ("PLATFORM_JOBS_FILE", validator.platform_job_ids),
            ):
                with self.subTest(missing=attr, fn=fn.__name__), mock.patch.object(validator, attr, missing):
                    with self.assertRaises(validator.CaseError):
                        fn()

    def test_validate_all_parses_each_task_once_and_reuses_for_greet_collisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks_dir = pathlib.Path(tmp)
            phrase = "just installed you today"
            cases = {
                "greeted": {
                    **TestTheRulesReject.VALID,
                    "id": "greeted",
                    "prompt": f"hello, {phrase}",
                    "infrastructure": {"stack": validator.GREET_EVAL_STACK, "variables": {"phrase": phrase}},
                },
                "other": {
                    **TestTheRulesReject.VALID,
                    "id": "other",
                    "prompt": f"priya says {phrase}, check pods",
                },
                "broken": None,
            }
            for name, spec in cases.items():
                path = tasks_dir / name / "task.yaml"
                path.parent.mkdir()
                path.write_text("id: [unclosed\n" if spec is None else yaml.safe_dump(spec), encoding="utf-8")
            with (
                mock.patch.object(validator, "TASKS_DIR", tasks_dir),
                mock.patch.object(eval_rosters, "TASKS_DIR", tasks_dir),
                mock.patch.object(validator, "_load_yaml", wraps=validator._load_yaml) as spy,
            ):
                results = validator.validate_all()
        task_calls = [call.args[0] for call in spy.call_args_list if call.args[0].is_relative_to(tasks_dir)]
        self.assertEqual(sorted(task_calls), sorted(tasks_dir / name / "task.yaml" for name in cases))
        self.assertTrue(any("inside other's 'prompt:'" in p for p in results["greeted"]), results["greeted"])
        self.assertTrue(any("could not be parsed as YAML" in p for p in results["broken"]), results["broken"])

    def test_one_unreadable_case_does_not_hide_the_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks_dir = pathlib.Path(tmp)
            broken = tasks_dir / "aa-not-a-real-case" / "task.yaml"
            broken.parent.mkdir(parents=True)
            broken.write_text("id: [unclosed\n")
            sibling = tasks_dir / "made-up-case" / "task.yaml"
            sibling.parent.mkdir(parents=True)
            sibling.write_text(yaml.safe_dump(TestTheRulesReject.VALID))
            with (
                unittest.mock.patch.object(validator, "TASKS_DIR", tasks_dir),
                unittest.mock.patch.object(eval_rosters, "TASKS_DIR", tasks_dir),
            ):
                results = validator.validate_all()
        self.assertIn("could not be parsed as YAML", " ".join(results["aa-not-a-real-case"]))
        self.assertIn("registered nowhere", " ".join(results["made-up-case"]))


if __name__ == "__main__":
    unittest.main()
