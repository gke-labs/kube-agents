"""Tests for the reserved auto-merge labels and the broker's proposal-practice-label verb."""

import contextlib
import copy
import inspect
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import automation_rules
from fix_recipes import registry
import automerge_eligibility as ae
import providers
import vcs_broker
from fix_recipes import registry
from workspace_paths import WorkspaceError

ac = registry.checks_module("no-pdb")

CLUSTER = "acme-prod-1/us-central1/fleet-1"
CONTEXT = "gke_acme-prod-1_us-central1_fleet-1"
NS = "shop"
LABELS = {"app": "checkout"}
FID = "no-pdb.acme-prod-1-us-central1-fleet-1.shop.deployment-checkout"
FIX = registry.generator("no-pdb")
NAME, TEXT = FIX.generate({"cluster": CLUSTER, "object": "Deployment/checkout", "namespace": NS, "pod_selector": {"matchLabels": LABELS}}, FID)
PATH = "clusters/fleet-1/shop/checkout-pdb.yaml"


def diff_adding(path: str, text: str) -> str:
    lines = text.split("\n")[:-1]
    return (
        f"diff --git a/{path} b/{path}\n"
        "new file mode 100644\n"
        "index 0000000..653b552\n"
        "--- /dev/null\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)
    )


def deployment(name="checkout", replicas=3, ready=None, labels=None, **meta):
    labels = labels or LABELS
    return {
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": NS, **meta},
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": labels},
            "template": {"metadata": {"labels": labels}},
        },
        "status": {"readyReplicas": replicas if ready is None else ready},
    }


def pdb(name="legacy", labels=None, **spec):
    return {
        "kind": "PodDisruptionBudget",
        "metadata": {"name": name, "namespace": NS},
        "spec": {"selector": {"matchLabels": labels or LABELS}, **spec},
    }


class ReservedLabelTest(unittest.TestCase):
    def test_every_label_write_naming_it_is_refused(self):
        for verb, payload in (
            ("proposal-update", {"labelsAdd": [ae.PRACTICE_LABEL]}),
            ("proposal-update", {"labelsRemove": ["  KUBE-AGENTS:Would-Auto-Merge "]}),
            ("proposal-create", {"labels": ["agent:audit", ae.PRACTICE_LABEL]}),
            ("issue-update", {"labelsAdd": ae.PRACTICE_LABEL}),
            ("label-ensure", {"name": ae.PRACTICE_LABEL}),
            ("proposal-update", {"labelsAdd": [ae.AUTOMERGE_LABEL]}),
            ("label-ensure", {"name": " Kube-Agents:Auto-Merge"}),
            # GitLab joins a label list with commas and splits it again.
            ("proposal-update", {"labelsAdd": ["x," + ae.PRACTICE_LABEL]}),
            ("issue-create", {"labels": ["a, kube-agents:would-auto-merge ,b"]}),
        ):
            with self.subTest(verb=verb, payload=payload):
                self.assertIn("reserved", ae.reserved_label_refusal(verb, payload))

    def test_the_on_label_is_the_one_the_rules_and_the_step_down_name(self):
        self.assertEqual(ae.AUTOMERGE_LABEL, automation_rules.AUTOMERGE_LABEL)

    def test_other_labels_and_filters_pass(self):
        for verb, payload in (
            ("proposal-update", {"labelsAdd": ["agent:audit"]}),
            ("proposal-list", {"excludeLabels": [ae.PRACTICE_LABEL]}),
            ("proposal-list", {"labels": [ae.AUTOMERGE_LABEL]}),
            ("issue-list", {"labels": [ae.PRACTICE_LABEL]}),
            ("proposal-view", {"name": ae.PRACTICE_LABEL}),
            ("label-ensure", {"name": "agent:audit"}),
        ):
            with self.subTest(verb=verb, payload=payload):
                self.assertIsNone(ae.reserved_label_refusal(verb, payload))



class FakeForge:
    name = "github"
    text_sets_labels = False

    labels = True

    def __init__(self, view, moved=False, later=None):
        self.view = view
        self.moved = moved
        self.later = later or {}
        self.calls = []

    def proposal_view(self, api, repo, payload):
        self.calls.append(("proposal-view", payload))
        if len([c for c in self.calls if c[0] == "proposal-view"]) > 1:
            later = {**self.view["proposal"], **self.later}
            return {"proposal": {**later, "sourceRevision": "b" * 40} if self.moved else later}
        return self.view

    def proposal_list(self, api, repo, payload):
        self.calls.append(("proposal-list", payload))
        return {"proposals": [{"number": 7, "labels": ["agent:audit", ae.AUTOMERGE_LABEL]}, {"number": 8, "labels": []}]}

    def label_ensure(self, api, repo, payload):
        self.calls.append(("label-ensure", payload))
        return {}

    def proposal_update(self, api, repo, payload):
        self.calls.append(("proposal-update", payload))
        return {}


ALLOW_DEV = automation_rules.parse("version: 1\nautomerge:\n  allow:\n    - fix: no-pdb\n      environments: [dev]\n")

# Head branches outside `vcs_broker.AGENT_BRANCH_PREFIX`, as a forge can name
# them: another name, a name that only starts like the prefix, another letter
# case, the prefix after other text, `refs/heads/` in front, a space in front.
HEADS_OUTSIDE_THE_NAMESPACE = (
    "fix/raise-pdb",
    "platform-agentx/raise-pdb",
    "Platform-Agent/raise-pdb",
    "x/platform-agent/raise-pdb",
    "refs/heads/platform-agent/raise-pdb",
    " platform-agent/raise-pdb",
)


class PracticeLabelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.reads = []

    def run_verb(self, *, switch="practice", state="open", author="kube-agents[bot]", diff=None, labels=(),
                 rules=ALLOW_DEV, env="dev", items=None, read_code=0, target="main", moved=False,
                 later=None, read_raises=None, dm_refusal=None, source="platform-agent/raise-pdb"):
        view = {
            "proposal": {
                "state": state, "author": author, "labels": list(labels), "target": target, "sourceRevision": "a" * 40,
                "source": source,
            },
            "diff": diff_adding(PATH, TEXT) if diff is None else diff,
        }
        forge = FakeForge(view, moved=moved, later=later)
        items = [deployment()] if items is None else items

        def cluster_read(argv, context):
            self.reads.append((argv, context))
            if read_raises is not None and argv[0] == "kubectl":
                raise read_raises
            if argv[0] == "gcloud":
                return read_code, json.dumps({"resourceLabels": {"environment": env}}), "denied"
            return read_code, json.dumps({"items": items}), "denied"

        broker = vcs_broker.VcsBroker(
            Path(self.tmp.name) / "scratch",
            git_runner=mock.Mock(),
            cluster_read=cluster_read,
            automerge_switch=lambda: switch,
        )
        bound = types.SimpleNamespace(forge=forge, repo="acme/infra", api=None, stamp=lambda r: r, whoami=lambda: "kube-agents[bot]")
        with (
            mock.patch.object(broker, "_bind", return_value=bound),
            mock.patch.object(broker, "_practice_rules", return_value=rules),
            mock.patch.object(broker, "_practice_base", return_value="main"),
            mock.patch.object(broker, "_practice_decision_memory_refusal", return_value=dm_refusal),
        ):
            answer = broker.proposal_practice_label({"repository": "acme/infra", "number": 7})
        return answer, forge.calls

    def writes(self, calls):
        return [c for c in calls if c[0] != "proposal-view"]

    def edit_verb(self, *, recipes=(), base_file=None, head_file=None, labels=()):
        """An edit to one existing manifest, judged with `recipes` opted in;
        `base_file` and `head_file` override what the two reads return."""
        import test_automerge_edit as te

        head = te.BASE.replace("minAvailable: 1  #", "minAvailable: 2  #")
        reads = []

        def read_file(payload, ref, path):
            reads.append((ref, path))
            if ref == "main":
                return base_file or (te.BASE, "", "c" * 40)
            return head_file or (head, "", "a" * 40)

        fixes = {"raise-pdb": te.FIX}
        with (
            mock.patch.object(vcs_broker.fix_recipes_registry, "recipes", return_value=tuple(recipes)),
            mock.patch.object(vcs_broker.fix_recipes_registry, "generator", side_effect=lambda kind: fixes[kind]),
            mock.patch.object(vcs_broker.VcsBroker, "_base_file", lambda self, payload, ref, path: read_file(payload, ref, path)),
        ):
            answer, calls = self.run_verb(diff=te.git_diff(te.BASE, head), labels=labels)
        return answer, calls, reads

    def test_an_edit_with_no_recipe_opted_in_reads_nothing(self):
        answer, calls, reads = self.edit_verb()
        self.assertFalse(answer["labelled"])
        self.assertEqual(answer["reason"], "the proposal edits an existing file, and no fix recipe verifies edits")
        self.assertEqual((reads, self.reads, self.writes(calls)), ([], [], []))

    def test_a_verified_edit_is_still_not_labelled(self):
        import test_automerge_edit as te

        answer, calls, reads = self.edit_verb(recipes=[te.RECIPE], labels=[ae.PRACTICE_LABEL])
        self.assertFalse(answer["labelled"])
        self.assertEqual(answer["reason"], "the edit is the raise-pdb recipe's, but edited manifests are not labelled yet")
        self.assertEqual(reads, [("main", te.PATH), ("platform-agent/raise-pdb", te.PATH)])
        self.assertEqual(self.reads, [], "no cluster is read for an edit yet")
        self.assertEqual(self.writes(calls), [("proposal-update", {"number": 7, "labelsRemove": [ae.PRACTICE_LABEL]})])

    def test_an_edit_whose_base_cannot_be_read_is_refused(self):
        import test_automerge_edit as te

        answer, _, _ = self.edit_verb(recipes=[te.RECIPE], base_file=(None, "not one regular file", ""))
        self.assertIn("could not be read as the edit's base (not one regular file)", answer["reason"])

    def test_an_edit_that_is_not_the_declared_one_is_refused(self):
        import test_automerge_edit as te

        answer, _, _ = self.edit_verb(recipes=[te.RECIPE], base_file=(te.BASE.replace("keep one up", "moved"), "", "c" * 40))
        self.assertEqual(answer["reason"], "the proposal's edit is not exactly one recipe's declared edit")

    def test_the_head_is_read_at_the_proposals_own_revision(self):
        import test_automerge_edit as te

        head = te.BASE.replace("minAvailable: 1  #", "minAvailable: 2  #")
        answer, _, _ = self.edit_verb(recipes=[te.RECIPE], head_file=(head, "", "b" * 40))
        self.assertEqual(answer["reason"], "the proposal's branch moved while its head was read")
        answer, _, _ = self.edit_verb(recipes=[te.RECIPE], head_file=(None, "executable", ""))
        self.assertIn("could not be read as the edit's head (executable)", answer["reason"])
        # A head that is not the diff applied to the base: the base moved, or the diff lies.
        answer, _, _ = self.edit_verb(recipes=[te.RECIPE], head_file=(head.replace("replicas: 3", "replicas: 4"), "", "a" * 40))
        self.assertEqual(answer["reason"], "the proposal's edit is not exactly one recipe's declared edit")

    def test_switch_off_reads_no_cluster_and_writes_nothing(self):
        answer, calls = self.run_verb(switch="off")
        self.assertFalse(answer["labelled"])
        self.assertEqual((calls, self.reads), ([("proposal-view", {"number": 7, "diff": False})], []))

    def test_switch_off_takes_back_a_label_an_earlier_run_left(self):
        answer, calls = self.run_verb(switch="off", labels=[ae.PRACTICE_LABEL])
        self.assertFalse(answer["labelled"])
        self.assertEqual(self.writes(calls), [("proposal-update", {"number": 7, "labelsRemove": [ae.PRACTICE_LABEL]})])
        self.assertEqual(self.reads, [])

    def test_a_push_while_judging_labels_nothing(self):
        answer, calls = self.run_verb(moved=True)
        self.assertFalse(answer["labelled"])
        self.assertEqual(self.writes(calls), [])

    def test_a_push_while_judging_takes_a_carried_label_off(self):
        answer, calls = self.run_verb(moved=True, labels=[ae.PRACTICE_LABEL])
        self.assertFalse(answer["labelled"])
        self.assertEqual(self.writes(calls), [("proposal-update", {"number": 7, "labelsRemove": [ae.PRACTICE_LABEL]})])

    def test_a_merge_while_judging_labels_nothing(self):
        answer, calls = self.run_verb(switch="on", later={"state": "merged"})
        self.assertFalse(answer["labelled"])
        self.assertEqual(self.writes(calls), [])

    def test_no_rules_file_reads_no_cluster(self):
        answer, _ = self.run_verb(rules=automation_rules.Rules(status=automation_rules.ABSENT))
        self.assertFalse(answer["labelled"])
        self.assertEqual(self.reads, [])

    def test_the_answer_names_checks_but_not_what_the_cluster_said(self):
        answer, _ = self.run_verb()
        self.assertEqual(answer["checks"], [{"name": n, "passed": True} for n in ac.CHECK_NAMES])

    def test_an_eligible_fix_is_labelled_from_the_brokers_own_reads(self):
        for switch in ("practice", "on"):
            with self.subTest(switch=switch):
                self.reads = []
                answer, calls = self.run_verb(switch=switch)
                self.assertTrue(answer["labelled"], answer)
                self.assertEqual(answer["label"], ae.LABEL_FOR_SWITCH[switch])
                self.assertEqual(
                    self.writes(calls),
                    [
                        ("label-ensure", mock.ANY),
                        ("proposal-update", {"number": 7, "labelsAdd": [ae.LABEL_FOR_SWITCH[switch]]}),
                    ],
                )
                self.assertEqual(calls[0], ("proposal-view", {"number": 7, "diff": True}))
                self.assertEqual(self.reads[1], (["kubectl", "get", ac.READ_KINDS, "-n", NS, "-o", "json"], CONTEXT))

    def test_each_refusal_labels_nothing(self):
        for name, kwargs in (
            ("closed", {"state": "closed"}),
            ("someone else's", {"author": "mallory"}),
            ("an edited file", {"diff": diff_adding(PATH, TEXT.replace("maxUnavailable: 1", "minAvailable: 3"))}),
            ("two files", {"diff": diff_adding(PATH, TEXT) + diff_adding("x.yaml", "a: 1\n")}),
            ("no rules file", {"rules": automation_rules.Rules(status=automation_rules.ABSENT)}),
            ("prod", {"env": "prod"}),
            ("an unready workload", {"items": [deployment(ready=1)]}),
            ("an unreadable cluster", {"read_code": 1}),
            ("another target", {"target": "rules-of-my-own"}),
            ("another cluster's tree", {"diff": diff_adding("clusters/prod-1/shop/checkout-pdb.yaml", TEXT)}),
        ):
            with self.subTest(name):
                answer, calls = self.run_verb(**kwargs)
                self.assertFalse(answer["labelled"], answer)
                self.assertEqual(self.writes(calls), [])

    def test_a_labelled_fix_that_stops_qualifying_loses_the_label(self):
        answer, calls = self.run_verb(labels=[ae.PRACTICE_LABEL], items=[deployment(), pdb()])
        self.assertFalse(answer["labelled"])
        self.assertEqual(self.writes(calls), [("proposal-update", {"number": 7, "labelsRemove": [ae.PRACTICE_LABEL]})])

    def test_a_switch_change_swaps_the_label(self):
        answer, calls = self.run_verb(switch="practice", labels=[ae.AUTOMERGE_LABEL])
        self.assertEqual(answer["label"], ae.PRACTICE_LABEL)
        self.assertEqual(
            [c[1] for c in self.writes(calls) if c[0] == "proposal-update"],
            [{"number": 7, "labelsAdd": [ae.PRACTICE_LABEL]}, {"number": 7, "labelsRemove": [ae.AUTOMERGE_LABEL]}],
        )

    def test_an_already_labelled_eligible_fix_is_left_alone(self):
        answer, calls = self.run_verb(labels=[ae.PRACTICE_LABEL])
        self.assertTrue(answer["labelled"])
        self.assertEqual(self.writes(calls), [])

    def test_a_file_whose_selector_is_not_the_live_one_is_refused(self):
        # Valid for the generator, so it passes the file check, but the live
        # workload's selector has no such expression: regenerating from the
        # broker's own read gives other bytes.
        selector = {"matchLabels": LABELS, "matchExpressions": [{"key": "app", "operator": "Exists", "extra": "x"}]}
        _, text = FIX.generate(
            {"cluster": CLUSTER, "object": "Deployment/checkout", "namespace": NS, "pod_selector": selector}, FID
        )
        answer, calls = self.run_verb(diff=diff_adding(PATH, text))
        self.assertFalse(answer["labelled"])
        self.assertIn("what the recipe generates from the workload's live selector", answer["reason"])
        self.assertEqual(self.writes(calls), [])

    def test_the_fixture_fix_regenerates_from_the_live_selector(self):
        fix = ae.verify_added_manifest("no-pdb", diff_adding(PATH, TEXT))
        self.assertTrue(ae.regenerates_from(fix, {"pod_selector": deployment()["spec"]["selector"]}))
        self.assertFalse(ae.regenerates_from(fix, {"pod_selector": {"matchLabels": {"app": "other"}}}))

    def test_a_misplaced_budget_says_so_and_reads_nothing(self):
        answer, _ = self.run_verb(diff=diff_adding("apps/shop/checkout-pdb.yaml", TEXT))
        self.assertFalse(answer["labelled"])
        self.assertIn("is not where the budget for", answer["reason"])
        self.assertEqual(self.reads, [])

    def test_a_cluster_name_that_could_be_a_flag_is_not_read(self):
        _, text = FIX.generate(
            {"cluster": "--project=x/us-central1/c", "object": "Deployment/checkout", "namespace": NS, "pod_selector": {"matchLabels": LABELS}},
            FID,
        )
        answer, _ = self.run_verb(diff=diff_adding(PATH, text))
        self.assertFalse(answer["labelled"])
        self.assertEqual(self.reads, [])

    def test_a_forge_whose_comments_set_labels_is_never_labelled(self):
        with mock.patch.object(FakeForge, "text_sets_labels", True, create=True):
            answer, calls = self.run_verb()
        self.assertFalse(answer["labelled"])
        self.assertEqual((self.writes(calls), self.reads), ([], []))

    def test_a_forge_without_labels_reads_no_cluster(self):
        with mock.patch.object(FakeForge, "labels", False):
            answer, calls = self.run_verb()
        self.assertFalse(answer["labelled"])
        self.assertEqual((self.writes(calls), self.reads), ([], []))

    def test_a_read_that_raises_refuses_and_still_takes_the_label_off(self):
        class ExcludedCluster(Exception):
            pass

        answer, calls = self.run_verb(labels=[ae.AUTOMERGE_LABEL], switch="on", read_raises=ExcludedCluster("excluded"))
        self.assertFalse(answer["labelled"])
        self.assertNotIn("excluded", answer["reason"])
        self.assertEqual(self.writes(calls), [("proposal-update", {"number": 7, "labelsRemove": [ae.AUTOMERGE_LABEL]})])

    def test_a_pull_request_that_merged_while_judged_keeps_its_label(self):
        answer, calls = self.run_verb(labels=[ae.AUTOMERGE_LABEL], switch="on", items=[deployment(ready=1)],
                                      later={"state": "merged"})
        self.assertFalse(answer["labelled"])
        self.assertEqual(self.writes(calls), [])

    def test_two_digit_regions_and_long_zone_suffixes_are_read(self):
        for cluster in ("acme-prod-1/europe-west10/fleet-1", "acme-prod-1/us-central1-ai1a/fleet-1"):
            with self.subTest(cluster=cluster):
                self.assertIsNotNone(vcs_broker._gke_cluster(cluster))
        self.assertIsNone(vcs_broker._gke_cluster("acme-prod-1/--zone=x/fleet-1"))

    def test_the_dial_below_auto_merge_holds_back_the_on_label(self):
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=False):
            answer, calls = self.run_verb(switch="on", labels=[ae.AUTOMERGE_LABEL])
            self.assertFalse(answer["labelled"])
            self.assertIn("dial", answer["reason"])
            self.assertEqual(self.writes(calls), [("proposal-update", {"number": 7, "labelsRemove": [ae.AUTOMERGE_LABEL]})])
            answer, _ = self.run_verb(switch="practice")
            self.assertTrue(answer["labelled"])

    def test_a_failed_read_says_nothing_of_what_it_read(self):
        answer, _ = self.run_verb(read_code=1)
        self.assertNotIn("denied", answer["reason"])

    def test_the_verb_is_a_routed_write(self):
        self.assertIn("proposal-practice-label", vcs_broker.VCS_VERBS)
        self.assertIn("proposal-practice-label", vcs_broker.WRITE_VERBS)

    def test_a_schedules_proposal_is_never_labelled(self):
        # docs/designs/unattended-write-permit.md, row 13, rule (a).
        held = vcs_broker.SCHEDULE_HEAD_LABEL_REASON
        unread = vcs_broker.SCHEDULE_HEAD_UNREAD_REASON
        cases = (
            ("platform-agent/schedule", held),
            ("platform-agent/schedule/drift", held),
            ("platform-agent/schedule/drift/fix-1", held),
            ("refs/heads/platform-agent/schedule/drift/fix-1", held),
            ("platform-agent/schedule/drift/../x", held),
            ("platform-agent/Schedule/drift/fix-1", held),
            ("", unread),
            ("  ", unread),
            (None, unread),
            ("refs/pull/7/head", unread),
            ("refs/heads/", unread),
        )
        for switch in ("practice", "on"):
            for source, reason in cases:
                with self.subTest(switch=switch, source=source):
                    self.reads = []
                    answer, calls = self.run_verb(switch=switch, source=source)
                    self.assertFalse(answer["labelled"], answer)
                    self.assertIsNone(answer["label"])
                    self.assertEqual(answer["reason"], reason)
                    self.assertEqual((self.writes(calls), self.reads), ([], []))

    def test_a_schedules_proposal_loses_a_label_it_carries(self):
        answer, calls = self.run_verb(source="platform-agent/schedule/drift/fix-1", labels=[ae.PRACTICE_LABEL])
        self.assertFalse(answer["labelled"], answer)
        self.assertEqual(self.writes(calls), [("proposal-update", {"number": 7, "labelsRemove": [ae.PRACTICE_LABEL]})])

    def test_a_proposal_outside_the_namespace_loses_a_label_it_carries(self):
        for source in HEADS_OUTSIDE_THE_NAMESPACE:
            with self.subTest(source=source):
                answer, calls = self.run_verb(source=source, labels=[ae.PRACTICE_LABEL])
                self.assertFalse(answer["labelled"], answer)
                self.assertEqual(
                    self.writes(calls), [("proposal-update", {"number": 7, "labelsRemove": [ae.PRACTICE_LABEL]})]
                )

    def test_switch_off_answers_off_for_a_schedules_proposal_too(self):
        answer, calls = self.run_verb(switch="off", source="platform-agent/schedule/drift/fix-1")
        self.assertEqual(answer["reason"], "KUBEAGENTS_AUTOMERGE is off")
        self.assertEqual((self.writes(calls), self.reads), ([], []))

    def test_a_branch_beside_the_schedule_namespace_is_labelled(self):
        for source in ("platform-agent/schedules-raise-pdb", "platform-agent/schedule-x", "platform-agent/x/schedule/y"):
            with self.subTest(source=source):
                answer, _ = self.run_verb(source=source)
                self.assertTrue(answer["labelled"], answer)

    def test_a_proposal_outside_the_agent_namespace_is_never_labelled(self):
        # A proposal from a head branch outside the install's namespace gets
        # no auto-merge label, though every check of the recipe passes.
        for switch in ("practice", "on"):
            for source in HEADS_OUTSIDE_THE_NAMESPACE:
                with self.subTest(switch=switch, source=source):
                    answer, calls = self.run_verb(switch=switch, source=source)
                    self.assertFalse(answer["labelled"], answer)
                    self.assertIsNone(answer["label"])
                    self.assertEqual(answer["reason"], vcs_broker.PROPOSAL_NOT_OWN_REASON)
                    self.assertTrue(answer["checks"] and all(c["passed"] for c in answer["checks"]), answer)
                    self.assertEqual(self.writes(calls), [])


class ScheduleBranchTest(unittest.TestCase):
    """`schedule_branch_reserved`: row 7's normal form of a ref."""

    def test_the_namespace_and_each_name_below_it_are_reserved(self):
        for ref in (
            "platform-agent/schedule",
            "platform-agent/schedule/drift",
            "platform-agent/schedule/drift/fix-1",
            "refs/heads/platform-agent/schedule",
            "refs/heads/platform-agent/schedule/drift/fix-1",
            " platform-agent/schedule/drift ",
            "platform-agent/schedule/",
        ):
            with self.subTest(ref=ref):
                self.assertTrue(vcs_broker.schedule_branch_reserved(ref))

    def test_another_spelling_of_a_schedules_branch_is_reserved(self):
        for ref in (
            "platform-agent/Schedule/x",
            "Platform-Agent/SCHEDULE",
            "platform-agent//schedule/x",
            "platform-agent/schedule//x",
            "platform-agent/./schedule/x",
            "/platform-agent/schedule/x",
        ):
            with self.subTest(ref=ref):
                self.assertTrue(vcs_broker.schedule_branch_reserved(ref))

    def test_a_ref_with_two_dots_counts_as_reserved(self):
        for ref in ("platform-agent/schedule/drift/../x", "platform-agent/x/../schedule/y", "main..x"):
            with self.subTest(ref=ref):
                self.assertTrue(vcs_broker.schedule_branch_reserved(ref))

    def test_every_other_branch_passes(self):
        for ref in (
            "main",
            "platform-agent/fix",
            "platform-agent/schedules",
            "platform-agent/schedule-x",
            "platform-agent/x/schedule/y",
            "platform-agent/.schedule/x",
            "schedule/x",
            "refs/heads/platform-agent/fix",
            "refs/heads/refs/heads/platform-agent/schedule/x",
            "heads/platform-agent/schedule/x",
            "refs/pull/7/head",
            "",
        ):
            with self.subTest(ref=ref):
                self.assertFalse(vcs_broker.schedule_branch_reserved(ref))


class ScheduleStreamBranchTest(unittest.TestCase):
    """`under_schedule_stream`: the half of row 7 that admits, for one stream."""

    UNDER_DRIFT = (
        "platform-agent/schedule/drift/fix-1",
        "refs/heads/platform-agent/schedule/drift/fix-1",
        "platform-agent/schedule/drift/2026/fix-1",
        "platform-agent/schedule/drift/Fix_1.patch",
    )
    NOT_UNDER_DRIFT = {
        "another stream": (
            "platform-agent/schedule/audit/fix-1",
            "refs/heads/platform-agent/schedule/audit/fix-1",
            "platform-agent/schedule/audit/drift/fix-1",
        ),
        "a stream whose name starts the same": (
            "platform-agent/schedule/drift-audit/fix-1",
            "platform-agent/schedule/driftx/fix-1",
            "platform-agent/schedule/drift-canary/fix-1",
        ),
        "nothing below the stream": (
            "platform-agent/schedule",
            "platform-agent/schedule/",
            "platform-agent/schedule/drift",
            "platform-agent/schedule/drift/",
            "refs/heads/platform-agent/schedule/drift",
        ),
        "a branch beside the namespace": (
            "main",
            "platform-agent/fix",
            "platform-agent/schedules-fix",
            "platform-agent/schedule-drift/fix-1",
            "platform-agent/x/schedule/drift/fix-1",
            "schedule/drift/fix-1",
            "drift/fix-1",
            "",
        ),
        "two dots": (
            "platform-agent/schedule/drift/../audit/fix-1",
            "platform-agent/schedule/drift/..",
            "platform-agent/schedule/drift/fix..1",
            "platform-agent/schedule/audit/../drift/fix-1",
            "platform-agent/../platform-agent/schedule/drift/fix-1",
        ),
        "another letter case": (
            "platform-agent/schedule/Drift/fix-1",
            "platform-agent/Schedule/drift/fix-1",
            "Platform-Agent/schedule/drift/fix-1",
            "REFS/HEADS/platform-agent/schedule/drift/fix-1",
        ),
        "an empty part or a dot part": (
            "platform-agent/schedule/drift//fix-1",
            "platform-agent/schedule//drift/fix-1",
            "platform-agent//schedule/drift/fix-1",
            "platform-agent/schedule/drift/./fix-1",
            "platform-agent/schedule/drift/a//fix-1",
            "platform-agent/schedule/drift/a/./fix-1",
            "platform-agent/schedule/./drift/fix-1",
            "platform-agent/schedule/drift/fix-1/",
            "platform-agent/schedule/drift/fix-1/.",
            "/platform-agent/schedule/drift/fix-1",
        ),
        "white space around the name": (
            " platform-agent/schedule/drift/fix-1",
            "platform-agent/schedule/drift/fix-1 ",
            "platform-agent/schedule/drift/fix-1\n",
            "\tplatform-agent/schedule/drift/fix-1",
            "platform-agent/schedule/drift/fix-1\r",
            "\x0cplatform-agent/schedule/drift/fix-1",
            "platform-agent/schedule/drift/fix-1\u00a0",
            "refs/heads/ platform-agent/schedule/drift/fix-1",
        ),
        "a ref that is no bare branch after one strip": (
            "refs/heads/refs/heads/platform-agent/schedule/drift/fix-1",
            "platform-agent/refs/heads/schedule/drift/fix-1",
            "platform-agent/schedule/refs/heads/drift/fix-1",
            "x/refs/heads/platform-agent/schedule/drift/fix-1",
            "heads/platform-agent/schedule/drift/fix-1",
            "refs/tags/platform-agent/schedule/drift/fix-1",
            "refs/remotes/origin/platform-agent/schedule/drift/fix-1",
            "refs/pull/7/head",
            "origin/platform-agent/schedule/drift/fix-1",
        ),
    }
    NO_STREAM_NAME = {
        "no text": (None, 7, b"drift", ["drift"]),
        "empty": ("",),
        "a capital": ("Drift", "DRIFT"),
        "white space": ("drift ", " drift", "drift\n", "dri ft"),
        "a hyphen at an end": ("-drift", "drift-", "-"),
        "a slash": ("a/b", "drift/", "/drift", "drift/fix-1"),
        "a dot": (".", "..", "a.b", "drift."),
        "another character": ("drift_1", "drift*", "dr%69ft", "drift\\x", "drıft", "drift\x00"),
        "a digit that is not ASCII": ("\u0663a", "a\u0663a", "a\u0663"),
        "longer than a label": ("a" * 64, "a" * 200),
    }

    def under(self, ref, stream="drift"):
        return vcs_broker.under_schedule_stream(ref, stream)

    def test_a_branch_below_the_streams_prefix_is_under_it(self):
        for ref in self.UNDER_DRIFT:
            with self.subTest(ref=ref):
                self.assertIs(True, self.under(ref))
        for stream in ("a", "7", "compliance-audit", "obtainability-audit-2", "a" * 63):
            with self.subTest(stream=stream):
                self.assertIs(True, self.under(f"platform-agent/schedule/{stream}/x", stream))
                self.assertIs(True, self.under(f"refs/heads/platform-agent/schedule/{stream}/x", stream))

    def test_each_other_ref_is_under_no_prefix_of_the_stream(self):
        for reason, refs in self.NOT_UNDER_DRIFT.items():
            for ref in refs:
                with self.subTest(reason=reason, ref=ref):
                    self.assertIs(False, self.under(ref))

    def test_the_answer_is_for_that_stream_alone(self):
        streams = ("drift", "drift-audit", "drift-canary", "driftx", "audit", "d")
        for owner in streams:
            ref = f"platform-agent/schedule/{owner}/fix-1"
            for stream in streams:
                with self.subTest(ref=ref, stream=stream):
                    self.assertIs(owner == stream, self.under(ref, stream))

    def test_a_stream_that_is_no_stream_name_has_no_branch(self):
        for reason, streams in self.NO_STREAM_NAME.items():
            for stream in streams:
                refs = ["platform-agent/schedule/drift/fix-1", "platform-agent/schedule//fix-1", "platform-agent/schedule/fix-1"]
                # The ref that spells the stream, also for one that is no text.
                refs += [f"platform-agent/schedule/{stream}/fix-1", f"platform-agent/schedule/{stream}fix-1"]
                for ref in refs:
                    with self.subTest(reason=reason, stream=stream, ref=ref):
                        self.assertIs(False, self.under(ref, stream))

    def test_a_ref_that_is_no_text_is_under_no_prefix(self):
        for ref in (None, 7, b"platform-agent/schedule/drift/fix-1", ["platform-agent/schedule/drift/fix-1"]):
            with self.subTest(ref=ref):
                self.assertIs(False, self.under(ref))

    def test_each_ref_under_a_stream_is_reserved_for_schedules(self):
        # The two halves of row 7 agree: a branch that a schedule's permit can
        # reach is one that a task without that permit is refused.
        refs = list(self.UNDER_DRIFT) + [ref for refs in self.NOT_UNDER_DRIFT.values() for ref in refs]
        admitted = [ref for ref in refs if self.under(ref)]
        self.assertEqual(sorted(self.UNDER_DRIFT), sorted(admitted))
        for ref in admitted:
            with self.subTest(ref=ref):
                self.assertTrue(vcs_broker.schedule_branch_reserved(ref))

    def test_the_stream_name_form_is_the_verifiers_and_the_brokers(self):
        import itertools
        import re

        import credential_proxy
        import task_credential

        def brokers(name):
            return (
                re.fullmatch(credential_proxy._REPORT_AUDIT_ID, name) is not None
                and len(name) <= credential_proxy.UNATTENDED_WRITE_SCHEDULE_NAME_MAX
            )

        names = ["".join(letters) for size in range(4) for letters in itertools.product("a7-A./ \n", repeat=size)]
        names += ["a" * size for size in (62, 63, 64, 65)]
        names += ["a" + "-" * 61 + "a", "a" + "-" * 62 + "a", "a" * 62 + "-", "-" + "a" * 62]
        names += [name for streams in self.NO_STREAM_NAME.values() for name in streams if isinstance(name, str)]
        # Each printable ASCII character alone and inside a name.
        names += [form.format(chr(code)) for code in range(32, 127) for form in ("{}", "a{}a")]
        for name in names:
            with self.subTest(name=name):
                ours = vcs_broker.SCHEDULE_STREAM_NAME_RE.fullmatch(name) is not None
                self.assertEqual(task_credential._is_label(name), ours)
                self.assertEqual(brokers(name), ours)

    def test_nothing_calls_the_rule_yet(self):
        # A count of the call text in these two modules: a comment with that
        # text counts too. The change that makes the gate read the permit adds
        # the first call. It removes this test, and it changes the words "no
        # request reaches the function" of the conformance row and "no route
        # calls the rule yet" of its README cell.
        import inspect

        import credential_proxy

        call = "under_schedule_stream("
        self.assertEqual(1, inspect.getsource(vcs_broker).count(call))
        self.assertEqual(0, inspect.getsource(credential_proxy).count(call))


class PracticeRulesTest(unittest.TestCase):
    def rules(self, members=None, error=None):
        import base64
        import io
        import tarfile

        with tempfile.TemporaryDirectory() as tmp:
            broker = vcs_broker.VcsBroker(Path(tmp) / "scratch", git_runner=mock.Mock())
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w") as tar:
                for info, data in members or []:
                    tar.addfile(info, io.BytesIO(data) if data is not None else None)
            answer = {"archiveBase64": base64.b64encode(buffer.getvalue()).decode()}
            with mock.patch.object(broker, "snapshot", side_effect=error, return_value=answer) as snap:
                rules = broker._practice_rules({"repository": "acme/infra"}, "main")
            snap.assert_called_once_with(
                {"repository": "acme/infra", "ref": "main", "paths": [automation_rules.RULES_FILE]}
            )
            return rules

    def file(self, data: bytes, name=automation_rules.RULES_FILE, kind=None):
        import tarfile

        info = tarfile.TarInfo(name)
        info.size = len(data)
        if kind is not None:
            info.type, info.size, data = kind, 0, None
            info.linkname = "elsewhere"
        return info, data

    def test_the_target_branchs_file_is_parsed(self):
        text = b"version: 1\nautomerge:\n  allow:\n    - fix: no-pdb\n      environments: [dev]\n"
        self.assertEqual(self.rules([self.file(text)]).status, automation_rules.LOADED)

    def test_no_file_on_the_branch_is_absent(self):
        refused = WorkspaceError("no such path", code="PATH_NOT_FOUND")
        self.assertEqual(self.rules(error=refused).status, automation_rules.ABSENT)

    def test_a_link_or_an_unreadable_branch_is_refused(self):
        import tarfile

        for members, error in (
            ([self.file(b"", kind=tarfile.SYMTYPE)], None),
            ([self.file(b"\xff\xfe")], None),
            (None, WorkspaceError("boom", status=502)),
        ):
            with self.subTest(members=members, error=error):
                self.assertEqual(self.rules(members, error).status, automation_rules.INVALID)


class PublishDropsLabelTest(unittest.TestCase):
    def test_a_push_to_a_proposal_branch_takes_the_label_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            broker = vcs_broker.VcsBroker(Path(tmp) / "scratch", git_runner=mock.Mock())
            forge = FakeForge({})
            bound = types.SimpleNamespace(forge=forge, repo="acme/infra", api=None)
            broker._drop_practice_label(bound, "platform-agent/x")
        self.assertEqual(
            forge.calls,
            [
                ("proposal-list", {"source": "platform-agent/x", "state": "open"}),
                ("proposal-update", {"number": 7, "labelsRemove": [ae.AUTOMERGE_LABEL]}),
            ],
        )

    def test_a_forge_that_fails_leaves_the_push_standing(self):
        with tempfile.TemporaryDirectory() as tmp:
            broker = vcs_broker.VcsBroker(Path(tmp) / "scratch", git_runner=mock.Mock())
            forge = mock.Mock(labels=True)
            # The broker reads the label answer of the class of the forge, so
            # the class of the stand-in has one.
            type(forge).text_sets_labels = False
            forge.proposal_list.side_effect = WorkspaceError("down", status=502)
            broker._drop_practice_label(types.SimpleNamespace(forge=forge, repo="acme/infra", api=None), "b")


class LabelAnswerOfTheClassTest(unittest.TestCase):
    """The label rules of the broker read `text_sets_labels` of the class of the forge.

    Each forge here has an answer of its own on the object, and its class has
    the other answer for the time of the call.
    """

    text_sets = "on this forge a comment or a description can set a label, so no label is the broker's alone"
    taken_off = ("proposal-update", {"number": 7, "labelsRemove": [ae.AUTOMERGE_LABEL]})

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def broker(self, **settings):
        return vcs_broker.VcsBroker(Path(self.tmp.name) / "scratch", git_runner=mock.Mock(), **settings)

    @contextlib.contextmanager
    def bound(self, of_the_class, view=None):
        forge = FakeForge(view or {})
        forge.text_sets_labels = not of_the_class
        with mock.patch.object(FakeForge, "text_sets_labels", of_the_class):
            yield types.SimpleNamespace(
                forge=forge, repo="acme/infra", api=None, stamp=lambda r: r, whoami=lambda: "kube-agents[bot]"
            )

    def test_each_forge_class_gives_the_answer_as_a_plain_class_value(self):
        # The registry makes each forge object of the broker from one of
        # these classes.
        for cls in (*providers.AVAILABLE, providers.StubForge):
            with self.subTest(forge_class=cls.__name__):
                self.assertIs(type, type(cls))
                self.assertIs(bool, type(inspect.getattr_static(cls, "text_sets_labels")))

    def test_the_practice_refusal_reads_the_class(self):
        closed = {"state": "closed"}
        with self.bound(True) as bound:
            self.assertEqual(self.text_sets, self.broker()._practice_refusal(bound, {}, "kube-agents[bot]", closed, "", []))
        with self.bound(False) as bound:
            self.assertEqual(
                "the proposal is not open", self.broker()._practice_refusal(bound, {}, "kube-agents[bot]", closed, "", [])
            )

    def test_the_risk_label_gate_reads_the_class(self):
        with self.bound(True) as bound:
            self.assertEqual((False, self.text_sets), vcs_broker.VcsBroker._risk_label_gate(bound))
        with self.bound(False) as bound:
            self.assertEqual((True, ""), vcs_broker.VcsBroker._risk_label_gate(bound))

    def test_a_push_takes_a_label_off_by_the_answer_of_the_class(self):
        listed = ("proposal-list", {"source": "platform-agent/x", "state": "open"})
        for of_the_class, want in ((True, [listed]), (False, [listed, self.taken_off])):
            with self.subTest(of_the_class=of_the_class), self.bound(of_the_class) as bound:
                self.broker()._drop_practice_label(bound, "platform-agent/x")
                self.assertEqual(want, bound.forge.calls)

    def test_an_update_takes_a_label_off_by_the_answer_of_the_class(self):
        updated = {"proposal": {"number": 7, "state": "open", "labels": [ae.AUTOMERGE_LABEL]}}
        for of_the_class, want in ((True, []), (False, [self.taken_off])):
            with self.subTest(of_the_class=of_the_class), self.bound(of_the_class) as bound:
                broker = self.broker()
                with (
                    mock.patch.object(broker, "_bind", return_value=bound),
                    mock.patch.object(broker, "_forge_verb", return_value=copy.deepcopy(updated)),
                ):
                    broker.proposal_update({"repository": "acme/infra", "number": 7, "target": "main"})
                self.assertEqual(want, bound.forge.calls)

    def test_the_practice_verb_asks_the_risk_rules_by_the_answer_of_the_class(self):
        view = {
            "proposal": {
                "state": "open", "author": "kube-agents[bot]", "labels": [], "target": "main",
                "sourceRevision": "a" * 40, "source": "platform-agent/raise-pdb",
            },
            "diff": "",
        }
        for of_the_class, asked in ((True, 0), (False, 1)):
            with self.subTest(of_the_class=of_the_class), self.bound(of_the_class, view) as bound:
                broker = self.broker(automerge_switch=lambda: "practice")
                with (
                    mock.patch.object(broker, "_bind", return_value=bound),
                    mock.patch.object(broker, "_practice_refusal", return_value="not the declared fix"),
                    mock.patch.object(broker, "_is_recognized_recipe_proposal", return_value=False),
                    mock.patch.object(broker, "_practice_risk_qualifies", return_value=(False, "", None)) as risk_rules,
                ):
                    answer = broker.proposal_practice_label({"repository": "acme/infra", "number": 7})
                self.assertEqual(asked, risk_rules.call_count)
                self.assertFalse(answer["labelled"])


class ReservedLabelBrokerTest(unittest.TestCase):
    def test_the_forge_verbs_refuse_it_before_any_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            broker = vcs_broker.VcsBroker(Path(tmp) / "scratch", git_runner=mock.Mock())
            forge = mock.Mock()
            bound = types.SimpleNamespace(forge=forge, repo="acme/infra", api=None, stamp=lambda r: r)
            with mock.patch.object(broker, "_bind", return_value=bound):
                for verb, payload in (
                    (broker.proposal_update, {"number": 7, "labelsAdd": [ae.PRACTICE_LABEL]}),
                    (broker.proposal_create, {"labels": [ae.PRACTICE_LABEL]}),
                    (broker.label_ensure, {"name": ae.PRACTICE_LABEL}),
                ):
                    with self.subTest(payload=payload), self.assertRaises(WorkspaceError) as caught:
                        verb({"repository": "acme/infra", **payload})
                    self.assertEqual(caught.exception.fields.get("code"), "RESERVED_LABEL")
            forge.assert_not_called()
            self.assertEqual(forge.method_calls, [])



class BaseFileTest(unittest.TestCase):
    """`_base_file` takes the edit's base only as one small regular file."""

    PATH = "clusters/fleet-1/shop/budgets.yaml"

    def read(self, members):
        import base64
        import io
        import tarfile

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for info, data in members:
                tar.addfile(info, io.BytesIO(data) if data is not None else None)
        snap = {"archiveBase64": base64.b64encode(buf.getvalue()).decode(), "revision": "d" * 40}
        with tempfile.TemporaryDirectory() as tmp:
            broker = vcs_broker.VcsBroker(Path(tmp) / "scratch", git_runner=mock.Mock())
            with mock.patch.object(broker, "snapshot", return_value=snap):
                return broker._base_file({"repository": "acme/infra"}, "main", self.PATH)

    def info(self, name=None, data=b"a: 1\n", mode=0o644, kind=None):
        import tarfile

        info = tarfile.TarInfo(name or self.PATH)
        info.size, info.mode = len(data), mode
        if kind is not None:
            info.type, info.size, info.linkname = kind, 0, "elsewhere.yaml"
        return info, (data if kind is None else None)

    def test_one_regular_file(self):
        self.assertEqual(self.read([self.info()]), ("a: 1\n", "", "d" * 40))

    def test_everything_else_is_refused(self):
        import tarfile

        for members, why in (
            ([self.info(kind=tarfile.SYMTYPE)], "not one regular file"),
            ([self.info(kind=tarfile.LNKTYPE)], "not one regular file"),
            ([self.info(mode=0o755)], "executable"),
            ([self.info(), self.info(name="clusters/fleet-1/other.yaml")], "not one regular file"),
            ([self.info(name="clusters/fleet-1/other.yaml")], "not one regular file"),
            ([self.info(data=b"a: 1\n" + b"#" * (64 * 1024))], "larger than"),
            ([self.info(data=b"a: \xff\n")], "not UTF-8"),
        ):
            with self.subTest(why=why):
                text, said, _ = self.read(members)
                self.assertIsNone(text)
                self.assertIn(why, said)

    def test_a_failed_read_is_a_refusal_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            broker = vcs_broker.VcsBroker(Path(tmp) / "scratch", git_runner=mock.Mock())
            with mock.patch.object(broker, "snapshot", side_effect=WorkspaceError("PATH_NOT_FOUND")):
                self.assertEqual(broker._base_file({}, "main", self.PATH), (None, "not read (WorkspaceError)", ""))
            failed = subprocess.CalledProcessError(128, ["git", "clone"])
            with mock.patch.object(broker, "snapshot", side_effect=failed):
                self.assertEqual(broker._base_file({}, "x", self.PATH), (None, "not read (CalledProcessError)", ""))


class PracticeDecisionMemoryHoldbackTest(unittest.TestCase):
    """Decision Memory `severity: warn` findings hold back recipe auto-merge labelling."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.remote = self.root / "remote.git"
        self.work = self.root / "work"
        self.remote.mkdir()
        self.work.mkdir()
        self._git_env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.bareRepository",
            "GIT_CONFIG_VALUE_0": "explicit",
        }
        subprocess.run(["git", "init", "--bare", "-q", str(self.remote)], env=self._git_env, check=True)
        subprocess.run(
            ["git", "--git-dir=.", "symbolic-ref", "HEAD", "refs/heads/main"],
            cwd=self.remote,
            env=self._git_env,
            check=True,
        )
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.work, env=self._git_env, check=True)
        subprocess.run(["git", "config", "user.email", "bot@example.com"], cwd=self.work, env=self._git_env, check=True)
        subprocess.run(["git", "config", "user.name", "Bot"], cwd=self.work, env=self._git_env, check=True)
        subprocess.run(["git", "remote", "add", "origin", str(self.remote)], cwd=self.work, env=self._git_env, check=True)

    def _push_main(self, files: dict[str, str], msg: str) -> None:
        for rel, content in files.items():
            p = self.work / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.work, env=self._git_env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", msg], cwd=self.work, env=self._git_env, check=True)
        subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=self.work, env=self._git_env, check=True)

    def _run_real_git_practice(
        self,
        *,
        switch: str = "on",
        carried_labels: tuple[str, ...] = (),
        git_override=None,
    ) -> tuple[dict, list]:
        view = {
            "proposal": {
                "state": "open",
                "author": "kube-agents[bot]",
                "labels": list(carried_labels),
                "target": "main",
                "sourceRevision": "a" * 40,
                "source": "platform-agent/no-pdb-checkout",
            },
            "diff": diff_adding(PATH, TEXT),
        }
        forge = FakeForge(view)
        forge.clone_url = lambda _repo: str(self.remote)

        def cluster_read(argv, _context):
            if argv[0] == "gcloud":
                return 0, json.dumps({"resourceLabels": {"environment": "dev"}}), ""
            return 0, json.dumps({"items": [deployment()]}), ""

        def local_git(argv, cwd, check=True, config=(), **_kw):
            if git_override is not None:
                override = git_override(argv, cwd)
                if override is not None:
                    return override
            flags = [flag for k, v in config for flag in ("-c", f"{k}={v}")]
            cmd = [argv[0], *flags, *argv[1:]] if flags else argv
            return subprocess.run(cmd, cwd=str(cwd), env=self._git_env, capture_output=True, text=True, check=check)

        broker = vcs_broker.VcsBroker(
            self.root / "scratch",
            git_runner=local_git,
            cluster_read=cluster_read,
            automerge_switch=lambda: switch,
        )
        bound = types.SimpleNamespace(
            forge=forge,
            repo="acme/infra",
            api=None,
            stamp=lambda r: r,
            whoami=lambda: "kube-agents[bot]",
            ensure=lambda: None,
            git=lambda cwd, *args, check=True, bare=False, **_kw: local_git(
                ["git", "--git-dir=.", *args] if bare else ["git", *args], cwd, check=check
            ),
        )
        with (
            mock.patch.object(broker, "_bind", return_value=bound),
            mock.patch.object(broker, "_practice_rules", return_value=ALLOW_DEV),
            mock.patch.object(broker, "_practice_base", return_value="main"),
            mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
        ):
            return broker.proposal_practice_label({"repository": "acme/infra", "number": 7}), forge.calls

    def test_warn_finding_holds_back_recipe_automerge_and_strips_carried_label(self) -> None:
        self._push_main(
            {
                "knowledge/decisions/DEC-2026-041-pdb-warn.md": (
                    "---\n"
                    "type: decision\n"
                    "id: DEC-2026-041\n"
                    "title: Review new PDBs in shop namespace\n"
                    "status: active\n"
                    "date: 2026-11-15\n"
                    "scope:\n"
                    "  paths:\n"
                    "    - clusters/fleet-1/shop/*-pdb.yaml\n"
                    "guard:\n"
                    "  rule: Require maxUnavailable == 0 on checkout PDBs.\n"
                    "  severity: warn\n"
                    "  expect:\n"
                    "    file: \"clusters/fleet-1/shop/*-pdb.yaml\"\n"
                    "    path: spec.maxUnavailable\n"
                    "    op: \"==\"\n"
                    "    value: 0\n"
                    "---\n\nVerify PDB disruption budget manually.\n"
                ),
            },
            "add warn okf guard for shop pdbs",
        )
        answer, calls = self._run_real_git_practice(switch="on", carried_labels=(ae.AUTOMERGE_LABEL,))
        self.assertFalse(answer["labelled"])
        self.assertIsNone(answer["label"])
        self.assertIn("DEC-2026-041", answer["reason"])
        self.assertIn("Decision Memory warn finding", answer["reason"])
        self.assertIn(("proposal-update", {"number": 7, "labelsRemove": [ae.AUTOMERGE_LABEL]}), calls)
        self.assertFalse(any(c[0] == "label-ensure" for c in calls))

    def test_consistent_okf_guard_does_not_hold_back_recipe_automerge(self) -> None:
        self._push_main(
            {
                "knowledge/decisions/DEC-2026-042-pdb-ok.md": (
                    "---\n"
                    "type: decision\n"
                    "id: DEC-2026-042\n"
                    "title: PDBs must set minAvailable >= 1\n"
                    "status: active\n"
                    "date: 2026-11-15\n"
                    "scope:\n"
                    "  paths:\n"
                    "    - clusters/fleet-1/shop/*-pdb.yaml\n"
                    "guard:\n"
                    "  rule: maxUnavailable must be <= 1 on checkout PDBs.\n"
                    "  severity: warn\n"
                    "  expect:\n"
                    "    file: \"clusters/fleet-1/shop/*-pdb.yaml\"\n"
                    "    path: spec.maxUnavailable\n"
                    "    op: \"<=\"\n"
                    "    value: 1\n"
                    "---\n\nSafe when >= 1.\n"
                ),
            },
            "add consistent okf guard",
        )
        answer, calls = self._run_real_git_practice(switch="on")
        self.assertTrue(answer["labelled"])
        self.assertEqual(answer["label"], ae.AUTOMERGE_LABEL)
        self.assertIn(("proposal-update", {"number": 7, "labelsAdd": [ae.AUTOMERGE_LABEL]}), calls)

    def test_malformed_active_okf_record_fails_closed_for_recipe_automerge(self) -> None:
        self._push_main(
            {
                "knowledge/decisions/DEC-2026-043-broken.md": (
                    "---\n"
                    "type: decision\n"
                    "id: DEC-2026-043\n"
                    "title: Malformed active guard\n"
                    "status: active\n"
                    "scope:\n"
                    "  paths:\n"
                    "    - clusters/fleet-1/shop/*-pdb.yaml\n"
                    "guard:\n"
                    "  severity: bogus-severity\n"
                    "---\n\nBroken.\n"
                ),
            },
            "add malformed active okf record",
        )
        answer, _ = self._run_real_git_practice(switch="on")
        self.assertFalse(answer["labelled"])
        self.assertIsNone(answer["label"])
        self.assertEqual(answer["reason"], vcs_broker.DECISION_MEMORY_HOLDBACK_ERROR_REASON)

    def test_block_finding_holds_back_recipe_automerge(self) -> None:
        self._push_main(
            {
                "knowledge/decisions/DEC-2026-044-pdb-block.md": (
                    "---\n"
                    "type: decision\n"
                    "id: DEC-2026-044\n"
                    "title: Block maxUnavailable != 0 on shop PDBs\n"
                    "status: active\n"
                    "date: 2026-11-15\n"
                    "scope:\n"
                    "  paths:\n"
                    "    - clusters/fleet-1/shop/*-pdb.yaml\n"
                    "guard:\n"
                    "  rule: Require maxUnavailable == 0 on checkout PDBs.\n"
                    "  severity: block\n"
                    "  expect:\n"
                    "    file: \"clusters/fleet-1/shop/*-pdb.yaml\"\n"
                    "    path: spec.maxUnavailable\n"
                    "    op: \"==\"\n"
                    "    value: 0\n"
                    "---\n\nBlock non-zero maxUnavailable.\n"
                ),
            },
            "add block okf guard for shop pdbs",
        )
        answer, calls = self._run_real_git_practice(switch="on")
        self.assertFalse(answer["labelled"])
        self.assertIsNone(answer["label"])
        self.assertIn("Decision Memory block finding", answer["reason"])
        self.assertIn("DEC-2026-044", answer["reason"])
        self.assertFalse(any(c[0] == "label-ensure" for c in calls))

    def test_clone_failure_and_empty_head_fail_closed_for_recipe_automerge(self) -> None:
        cases = (
            (
                "clone_failed",
                lambda argv, _cwd: (
                    subprocess.CompletedProcess(argv, 128, "", "fatal: clone failed")
                    if "clone" in argv
                    else None
                ),
            ),
            (
                "empty_head",
                lambda argv, _cwd: (
                    subprocess.CompletedProcess(argv, 0, "", "")
                    if "rev-parse" in argv and "HEAD" in argv
                    else None
                ),
            ),
        )
        for label, override in cases:
            with self.subTest(case=label):
                answer, calls = self._run_real_git_practice(switch="on", git_override=override)
                self.assertFalse(answer["labelled"])
                self.assertIsNone(answer["label"])
                self.assertEqual(answer["reason"], vcs_broker.DECISION_MEMORY_HOLDBACK_ERROR_REASON)
                self.assertFalse(any(c[0] == "label-ensure" for c in calls))


class ScheduleProposalRiskLabelTest(unittest.TestCase):
    """`proposal_risk_label`, the label write a `publish` and a `proposal-create`
    reach: rule (a) of row 13 of docs/designs/unattended-write-permit.md."""

    class StatusForge(FakeForge):
        commit_statuses = True

        def commit_status_set(self, api, repo, payload):
            self.calls.append(("commit-status", (payload["context"], payload["state"])))
            return {}

    GREEN = ("commit-status", (vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT, "success"))

    def run_verb(self, source, *, switch="practice", labels=(), granted=True, verb="proposal_risk_label", evaluation=None):
        rc = vcs_broker.risk_classifier
        proposal = {
            "state": "open", "author": "kube-agents[bot]", "labels": list(labels), "target": "main",
            "sourceRevision": "a" * 40, "source": source,
        }
        verdict = rc.ClassificationResult(
            risk_level=rc.RISK_LOW, blast_radius=rc.BLAST_LOW, revertability=rc.REVERT_EASY,
            disruptiveness=rc.DISRUPT_NONE, supported=True, effective_changes=True,
        )
        forge = self.StatusForge({"proposal": proposal})
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        broker = vcs_broker.VcsBroker(Path(tmp.name) / "scratch", git_runner=mock.Mock(), automerge_switch=lambda: switch)
        bound = types.SimpleNamespace(forge=forge, repo="acme/infra", api=None, stamp=lambda r: r, whoami=lambda: "kube-agents[bot]")
        # The rules grant the switch's label, or (not `granted`) grant nothing
        # while the recipe check passes, which keeps a carried label.
        # `evaluation` is another answer of the rules, such as a hold.
        evaluated = mock.Mock(
            return_value=evaluation or ((ae.LABEL_FOR_SWITCH[switch], "") if granted else (None, "no rule grants it"))
        )
        with (
            mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
            mock.patch.object(broker, "_bind", return_value=bound),
            mock.patch.object(broker, "_classify_proposal_from_git", return_value=(proposal, verdict, [], False)),
            mock.patch.object(broker, "_risk_proposal_provenance", return_value=(True, "", "main")),
            mock.patch.object(broker, "_evaluate_risk_automerge", evaluated),
            mock.patch.object(broker, "_is_recognized_recipe_proposal", return_value=False),
            mock.patch.object(broker, "_practice_refusal", return_value=None),
        ):
            answer = getattr(broker, verb)({"repository": "acme/infra", "number": 7, "expected_head_sha": "a" * 40})
        return answer, [c for c in forge.calls if c[0] != "proposal-view"], evaluated

    def added(self, calls):
        return [label for c in calls if c[0] == "proposal-update" for label in c[1].get("labelsAdd", ())]

    def removed(self, calls):
        return [label for c in calls if c[0] == "proposal-update" for label in c[1].get("labelsRemove", ())]

    def test_a_branch_beside_the_schedule_namespace_gets_its_auto_merge_label(self):
        for switch in ("practice", "on"):
            with self.subTest(switch=switch):
                answer, calls, evaluated = self.run_verb("platform-agent/schedules-raise-pdb", switch=switch)
                self.assertEqual(answer["label"], ae.LABEL_FOR_SWITCH[switch], answer)
                self.assertIn(ae.LABEL_FOR_SWITCH[switch], self.added(calls))
                self.assertEqual(self.GREEN in calls, switch == "on", calls)
                evaluated.assert_called_once()

    def test_a_schedules_proposal_gets_its_risk_label_and_no_auto_merge_label(self):
        cases = (
            ("platform-agent/schedule/drift/fix-1", vcs_broker.SCHEDULE_HEAD_LABEL_REASON),
            ("refs/heads/platform-agent/schedule/drift/fix-1", vcs_broker.SCHEDULE_HEAD_LABEL_REASON),
            ("", vcs_broker.SCHEDULE_HEAD_UNREAD_REASON),
            (None, vcs_broker.SCHEDULE_HEAD_UNREAD_REASON),
            ("refs/pull/7/head", vcs_broker.SCHEDULE_HEAD_UNREAD_REASON),
        )
        for switch in ("practice", "on"):
            for source, reason in cases:
                with self.subTest(switch=switch, source=source):
                    answer, calls, evaluated = self.run_verb(source, switch=switch)
                    self.assertFalse(answer["labelled"], answer)
                    self.assertIsNone(answer["label"])
                    self.assertEqual(answer["reason"], reason)
                    self.assertEqual(self.added(calls), [answer["risk_label"]])
                    self.assertNotIn(self.GREEN, calls)
                    evaluated.assert_not_called()

    def test_a_proposal_outside_the_namespace_gets_its_risk_label_and_no_auto_merge_label(self):
        # The rules are judged as for any head, and what they grant is not
        # given. Where they grant the on label, the auto-merge status goes
        # `pending` with no status read (this forge has no status read).
        pending = ("commit-status", (vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT, "pending"))
        for switch in ("practice", "on"):
            for source in HEADS_OUTSIDE_THE_NAMESPACE:
                with self.subTest(switch=switch, source=source):
                    answer, calls, evaluated = self.run_verb(source, switch=switch)
                    self.assertFalse(answer["labelled"], answer)
                    self.assertIsNone(answer["label"])
                    self.assertEqual(answer["reason"], vcs_broker.PROPOSAL_NOT_OWN_REASON)
                    self.assertEqual(self.added(calls), [answer["risk_label"]])
                    self.assertNotIn(self.GREEN, calls)
                    self.assertEqual(pending in calls, switch == "on", calls)
                    evaluated.assert_called_once()

    def test_a_schedules_proposal_loses_a_reserved_label_it_carries(self):
        # The rules grant nothing and the recipe check passes: a proposal
        # beside the namespace keeps the label it carries, a schedule's loses it.
        answer, calls, _ = self.run_verb("platform-agent/raise-pdb", labels=[ae.PRACTICE_LABEL], granted=False)
        self.assertEqual(self.removed(calls), [], calls)
        answer, calls, _ = self.run_verb("platform-agent/schedule/drift/fix-1", labels=[ae.PRACTICE_LABEL], granted=False)
        self.assertEqual(self.removed(calls), [ae.PRACTICE_LABEL], calls)

    def test_a_proposal_outside_the_namespace_loses_a_reserved_label_it_carries(self):
        # A proposal under the namespace keeps the label it carries when the
        # rules grant it, and when they grant nothing and the recipe check
        # passes. A proposal outside the namespace loses it in both cases.
        for granted in (True, False):
            with self.subTest(granted=granted):
                answer, calls, _ = self.run_verb("platform-agent/raise-pdb", labels=[ae.PRACTICE_LABEL], granted=granted)
                self.assertEqual(self.removed(calls), [], calls)
                answer, calls, _ = self.run_verb("fix/raise-pdb", labels=[ae.PRACTICE_LABEL], granted=granted)
                self.assertEqual(self.removed(calls), [ae.PRACTICE_LABEL], calls)
                # The answer is the head branch's reason where the rules
                # grant, and the reason of the rules where they do not.
                self.assertEqual(
                    answer["reason"], vcs_broker.PROPOSAL_NOT_OWN_REASON if granted else "no rule grants it"
                )

    def test_the_on_label_comes_off_a_schedules_proposal_under_a_pending_status(self):
        answer, calls, _ = self.run_verb("platform-agent/schedule/drift/fix-1", switch="on", labels=[ae.AUTOMERGE_LABEL])
        self.assertEqual(self.removed(calls), [ae.AUTOMERGE_LABEL], calls)
        self.assertIn(("commit-status", (vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT, "pending")), calls)
        self.assertNotIn(self.GREEN, calls)

    def test_the_on_label_comes_off_a_proposal_outside_the_namespace_under_a_pending_status(self):
        answer, calls, _ = self.run_verb("fix/raise-pdb", switch="on", labels=[ae.AUTOMERGE_LABEL])
        self.assertEqual(self.removed(calls), [ae.AUTOMERGE_LABEL], calls)
        self.assertIn(("commit-status", (vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT, "pending")), calls)
        self.assertNotIn(self.GREEN, calls)

    def test_a_hold_is_answered_for_a_proposal_outside_the_namespace_as_for_any_other(self):
        # A hold on every proposal is judged before the head branch: its
        # reason is the answer, and its `pending` status goes on with no
        # label carried and no status read (this forge has no status read).
        pending = ("commit-status", (vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT, "pending"))
        for source in ("platform-agent/raise-pdb", "fix/raise-pdb"):
            for hold in (vcs_broker.DRAFT_MODE_AUTOMERGE_REASON, vcs_broker.DECISION_MEMORY_HOLDBACK_ERROR_REASON):
                with self.subTest(source=source, hold=hold):
                    answer, calls, _ = self.run_verb(source, switch="on", evaluation=(None, hold))
                    self.assertFalse(answer["labelled"], answer)
                    self.assertEqual(answer["reason"], hold)
                    self.assertIn(pending, calls)
                    self.assertNotIn(self.GREEN, calls)

    def test_the_read_verb_offers_no_label_for_a_schedules_proposal(self):
        for switch in ("practice", "on"):
            with self.subTest(switch=switch):
                answer, _, _ = self.run_verb("platform-agent/schedules-raise-pdb", switch=switch, verb="proposal_classify_risk")
                self.assertEqual(answer["automerge"]["would_label"], ae.LABEL_FOR_SWITCH[switch], answer["automerge"])
                answer, calls, evaluated = self.run_verb(
                    "platform-agent/schedule/drift/fix-1", switch=switch, verb="proposal_classify_risk"
                )
                self.assertFalse(answer["automerge"]["eligible_for_automerge"], answer["automerge"])
                self.assertIsNone(answer["automerge"]["would_label"])
                self.assertEqual(answer["automerge"]["reason"], vcs_broker.SCHEDULE_HEAD_LABEL_REASON)
                self.assertEqual(calls, [])
                evaluated.assert_not_called()

    def test_the_read_verb_offers_no_label_outside_the_namespace(self):
        for switch in ("practice", "on"):
            with self.subTest(switch=switch):
                answer, _, _ = self.run_verb("platform-agent/raise-pdb", switch=switch, verb="proposal_classify_risk")
                self.assertEqual(answer["automerge"]["would_label"], ae.LABEL_FOR_SWITCH[switch], answer["automerge"])
            for source in HEADS_OUTSIDE_THE_NAMESPACE:
                with self.subTest(switch=switch, source=source):
                    answer, calls, evaluated = self.run_verb(source, switch=switch, verb="proposal_classify_risk")
                    self.assertFalse(answer["automerge"]["eligible_for_automerge"], answer["automerge"])
                    self.assertIsNone(answer["automerge"]["would_label"])
                    self.assertEqual(answer["automerge"]["reason"], vcs_broker.PROPOSAL_NOT_OWN_REASON)
                    self.assertEqual(calls, [])
                    evaluated.assert_called_once()


if __name__ == "__main__":
    unittest.main()
