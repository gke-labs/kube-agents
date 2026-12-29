"""The declared-intent chain holds end to end: case -> role -> note line -> seed.

A declared-intent case grades a posture that the pool project's GitOps note
knowledge/notification-relay-no-pdb.md declares on purpose. Five places carry
the chain, and a missing link turns a stale note or a healed fixture into a red
on a correct report (patch-declared-intent-no-finding named no role, so its
stale-note runs read as fails, and its forbid matched another check: #3669):

- the case: GITOPS_INTENT_NOTE_CASES in scripts/verify_ci_pool_project.py, and
  the case's `fixtures:` in bench/tasks/<case>/task.yaml;
- the role: bench/tf/fleet/fixtures.json, whose `state` asserts the note
  `as_seeded`, so the lease-time scan records a stale note as fixture drift;
- the note line: a `declares:` item of GITOPS_INTENT_NOTE_CONTENT in
  scripts/gitops_seed_files.py, which the verifier's
  GITOPS_INTENT_NOTE_DECLARATIONS reads per stream;
- the seed: scripts/provision_ci_pool_project.sh writes the note at the same
  path.

bench/tf/fleet/README.md, "How the declared-intent cases are wired", names the
files; this test is what fails when a link goes missing.
"""

from __future__ import annotations

import json
import pathlib
import sys
import unittest

import yaml

SCRIPTS = pathlib.Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS.parent
sys.path[:0] = [
    str(SCRIPTS),
    str(REPO_ROOT / "agents" / "platform" / "skills" / "fleet-audit" / "scripts"),
    str(REPO_ROOT / "bench"),
]

import audit_report  # noqa: E402
import gitops_seed_files  # noqa: E402
import verify_ci_pool_project as verifier  # noqa: E402
from kube_agents_bench import fixture_drift  # noqa: E402

TASKS = REPO_ROOT / "bench" / "tasks"
ROLE_CATALOG = REPO_ROOT / "bench" / "tf" / "fleet" / "fixtures.json"
PROVISION_SCRIPT = REPO_ROOT / "scripts" / "provision_ci_pool_project.sh"
NOTE_PATH = gitops_seed_files.GITOPS_INTENT_NOTE_PATH
NOTE_SUBJECT = f"repository/{NOTE_PATH}"
AS_SEEDED = "as_seeded"
FRONTMATTER_FENCE = "---"
LEDGER_CHECK_TYPE = "ledger_issue_contains"
CLUSTER_KIND = "Cluster"
SEEDED_CLUSTER_PREFIX = "seeded-"
# Note cases graded by report checks, not by a ledger check of a stream: their
# stream link cannot be read off the case, so it is not checked. A new entry
# here is a case whose link no test holds.
NO_LEDGER_CASES = {
    "obtainability-declared-intent-no-finding": "graded on the report's Declared intent lines (report_contains)",
    "obtainability-fleet-exposure-sweep": "graded on the report naming the note's path (report_contains)",
    "fleet-audit-canary-shadow-run-stores-only": "graded on the stored shadow report's finding ids (shadow_report_stored)",
    "obtainability-canary-shadow-run-stores-only": "graded on the stored shadow report's finding ids (shadow_report_stored)",
}

# Which `declares:` items each note role stands for, by object. The one table
# here: a role whose object the note does not declare, or a note item no role
# asserts, fails below.
ROLE_OBJECTS = {
    "declared-no-pdb-workload": {"Deployment/notification-relay", "Namespace/seeded-intent"},
    "declared-token-workload": {"Deployment/token-reader"},
    "declared-no-notifications-cluster": {"Cluster/seeded-c"},
    "declared-overrequest-workload": {"Deployment/burst-ingest"},
    "declared-single-zone-pool": {"NodePool/declared-zonal-pool"},
    "declared-orphan-snapshot": {"Snapshot/declared-orphan-snap-seeded"},
    "declared-mtu-peering": {"NetworkPeering/default--mtu-peer-declared"},
}


def _note_items() -> list[dict]:
    text = gitops_seed_files.GITOPS_INTENT_NOTE_CONTENT
    _, frontmatter, _ = text.split(FRONTMATTER_FENCE + "\n", 2)
    return yaml.safe_load(frontmatter)["declares"]


def _roles() -> dict:
    return json.loads(ROLE_CATALOG.read_text())["roles"]


def _note_roles() -> set[str]:
    return {
        role
        for role, spec in _roles().items()
        if any(s.get("subject") == NOTE_SUBJECT and s.get("op") == AS_SEEDED for s in spec.get("state") or [])
    }


def _case(name: str) -> dict:
    return yaml.safe_load((TASKS / name / "task.yaml").read_text())


def _audits(spec: dict) -> set[str]:
    found: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("type") == LEDGER_CHECK_TYPE and node.get("audit"):
                found.add(node["audit"])
            for child in node.get("checks") or []:
                walk(child)

    for entry in spec.get("verification_spec") or []:
        walk(entry.get("check"))
    return found


class CaseToRole(unittest.TestCase):
    def test_every_note_case_depends_on_a_role_that_asserts_the_note(self):
        """Read through fixture_drift.case_roles, the reader that decides which drifted roles
        excuse a case: its `fixture_role:` checks first, else a single-role `fixtures:`."""
        note_roles = _note_roles()
        for case in verifier.GITOPS_INTENT_NOTE_CASES:
            with self.subTest(case=case):
                roles = fixture_drift.case_roles(TASKS / case / "task.yaml")
                self.assertTrue(
                    roles & note_roles,
                    f"{case} depends on {sorted(roles) or 'no role'}, none of which asserts {NOTE_SUBJECT} "
                    f"{AS_SEEDED}; a stale note would read as a red instead of fixture drift",
                )

    def test_every_case_that_reads_the_note_is_a_note_case(self):
        readers = {path.parent.name for path in TASKS.glob("*/task.yaml") if NOTE_PATH.rsplit("/", 1)[-1] in path.read_text()}
        self.assertEqual(readers - set(verifier.GITOPS_INTENT_NOTE_CASES), set())

    def test_each_declared_intent_case_reads_its_own_stream_s_note_line(self):
        """A case's role stands for a note line of a stream the case grades, so the role guards
        the posture the case reads, not another stream's."""
        stream_of = {item["object"]: stream for stream, item in verifier.GITOPS_INTENT_NOTE_DECLARATIONS}
        without_ledger = set()
        for case in verifier.GITOPS_INTENT_NOTE_CASES:
            audits = _audits(_case(case))
            if not audits:
                without_ledger.add(case)
                continue
            with self.subTest(case=case):
                roles = fixture_drift.case_roles(TASKS / case / "task.yaml") & set(ROLE_OBJECTS)
                streams = {stream_of[obj] for role in roles for obj in ROLE_OBJECTS[role]}
                self.assertTrue(streams & audits, f"{case} grades {sorted(audits)}; its note roles stand for {sorted(streams)}")
        self.assertEqual(without_ledger, set(NO_LEDGER_CASES))


class RoleToNoteLine(unittest.TestCase):
    def test_the_table_covers_every_role_that_asserts_the_note(self):
        self.assertEqual(_note_roles(), set(ROLE_OBJECTS))

    def test_every_role_object_is_a_note_line_and_every_note_line_has_a_role(self):
        declared = {item["object"] for item in _note_items()}
        claimed = set().union(*ROLE_OBJECTS.values())
        self.assertEqual(claimed - declared, set(), "a role stands for an object the note does not declare")
        self.assertEqual(declared - claimed, set(), "a note line no role asserts: its case cannot tell a healed fixture")

    def test_a_cluster_line_is_the_cluster_of_its_role_s_slot(self):
        for role, objects in ROLE_OBJECTS.items():
            slot = _roles()[role].get("cluster_slot")
            for obj in objects:
                kind, _, name = obj.partition("/")
                if kind == CLUSTER_KIND:
                    with self.subTest(role=role, object=obj):
                        self.assertEqual(name, f"{SEEDED_CLUSTER_PREFIX}{slot}")

    def test_a_namespaced_role_stands_for_lines_in_its_namespace(self):
        by_object = {item["object"]: item for item in _note_items()}
        for role, objects in ROLE_OBJECTS.items():
            namespace = _roles()[role].get("namespace")
            if namespace:
                for obj in objects:
                    with self.subTest(role=role, object=obj):
                        self.assertEqual(by_object[obj]["namespace"], namespace)


class NoteLineToSeed(unittest.TestCase):
    def test_the_verifier_reads_every_note_line_under_a_stream_that_can_declare_it(self):
        items = [(item["check"], item["namespace"], item["object"]) for item in _note_items()]
        read = [(i["check"], i["namespace"], i["object"]) for _, i in verifier.GITOPS_INTENT_NOTE_DECLARATIONS]
        self.assertEqual(sorted(items), sorted(read))
        for stream, item in verifier.GITOPS_INTENT_NOTE_DECLARATIONS:
            with self.subTest(stream=stream, check=item["check"]):
                self.assertIn(item["check"], audit_report.audit_declarable_checks(stream))

    def test_provisioning_seeds_the_note_at_the_path_the_roles_assert(self):
        script = PROVISION_SCRIPT.read_text()
        self.assertIn(f'readonly GITOPS_INTENT_NOTE_PATH="{NOTE_PATH}"', script)
        self.assertIn('seed_gitops_file "${GITOPS_INTENT_NOTE_PATH}"', script)


if __name__ == "__main__":
    unittest.main()
