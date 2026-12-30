"""bench/tf/fleet's fleet resource and the standing RolloutSequence seeded-train.

The rollout-sequence precheck case (#3798, #11122) pins `existing 1; plan
blocked`, which needs a fleet and seeded-train on the project. Both resources
are on for a project in var.rollout_sequence_projects, whose default is the
pool, the same list as var.post_merge_sync_projects: the scheduled reconcile
applies this stack to every pool project, so merging is the apply. Both are
create-only: deletion_policy PREVENT, and no reconcile allowlist entry lets a
plan delete or replace either one.
"""

import json
import pathlib
import re
import unittest

_FLEET = pathlib.Path(__file__).resolve().parents[1] / "bench" / "tf" / "fleet"
_FILE = _FLEET / "rollout-sequence.tf"
_GATE = "count = local.rollout_sequence_enabled ? 1 : 0"
_ADDRESSES = ("google_gke_hub_fleet.default", "google_gke_hub_rollout_sequence.seeded_train")
_BLOCK = re.compile(r'^resource "([a-z0-9_]+)" "([a-z0-9_]+)" \{\n(.*?)^\}', re.MULTILINE | re.DOTALL)


def _default_list(variable):
    """The literal project IDs in a variables.tf list's default, in order."""
    variables = (_FLEET / "variables.tf").read_text()
    block = re.search(r'variable "%s" \{(.*?)\n\}' % variable, variables, re.DOTALL).group(1)
    default = re.search(r"default\s+= \[(.*?)\]", block, re.DOTALL).group(1)
    return re.findall(r'"([a-z][a-z0-9-]{4,28}[a-z0-9])"', default)


def _blocks():
    return {f"{rtype}.{rname}": body for rtype, rname, body in _BLOCK.findall(_FILE.read_text())}


class RolloutSequenceFixtureTest(unittest.TestCase):
    def test_the_list_is_the_pool_and_drives_the_switch(self):
        # The pool, as post_merge_sync_projects lists it: every pool project
        # gets the fixture from the reconcile, and a dev fleet passes -var.
        self.assertEqual(_default_list("rollout_sequence_projects"), _default_list("post_merge_sync_projects"))
        self.assertIn("kube-agents-evals", _default_list("rollout_sequence_projects"))
        self.assertIn(
            "rollout_sequence_enabled = contains(var.rollout_sequence_projects, var.project_id)",
            _FILE.read_text(),
        )

    def test_both_resources_are_gated_and_create_only(self):
        blocks = _blocks()
        self.assertEqual(sorted(blocks), sorted(_ADDRESSES))
        for address, body in blocks.items():
            first = next(line.strip() for line in body.splitlines() if line.strip())
            self.assertEqual(first, _GATE, f"{address} is not gated by rollout_sequence_projects")
            self.assertRegex(body, r'deletion_policy\s*=\s*"PREVENT"', f"{address} can be destroyed")

    def test_no_allowlist_entry_lets_the_reconcile_delete_or_replace_them(self):
        allowed = {entry["address"].split("[")[0] for entry in json.loads((_FLEET / "reconcile-allow.json").read_text())}
        for address in _ADDRESSES:
            self.assertNotIn(address, allowed)

    def test_the_sequence_is_the_cases_fixture(self):
        # Three stages: the canary and rest selectors on upgrade_stage, each one
        # resource.labels equality on a key the expression grammar takes, then
        # a catch-all with no selector, all on the project itself.
        body = _blocks()["google_gke_hub_rollout_sequence.seeded_train"]
        self.assertIn('rollout_sequence_id = "seeded-train"', body)
        text = _FILE.read_text()
        self.assertIn('rollout_sequence_stage_labels = ["seeded-regular-canary", "seeded-regular-rest"]', text)
        self.assertIn("label_selector = \"resource.labels.upgrade_stage=='${stages.value}'\"", body)
        self.assertNotIn("upgrade-stage", body)
        # The dynamic canary and rest stages come before the one static stage,
        # which has no selector: the catch-all is last.
        dynamic_at, static_at = body.index('dynamic "stages"'), body.rindex("\n  stages {")
        self.assertLess(dynamic_at, static_at)
        self.assertNotIn("cluster_selector", body[static_at:])
        self.assertEqual(body.count('fleet_projects = ["projects/${var.project_id}"]'), 2)

    def test_the_case_still_names_the_fixture(self):
        task = (_FLEET.parents[1] / "tasks" / "upgrades-readiness-rollout-sequence-precheck" / "task.yaml").read_text()
        self.assertIn("seeded-train", task)
        self.assertIn("upgrade_stage", task)


if __name__ == "__main__":
    unittest.main()
