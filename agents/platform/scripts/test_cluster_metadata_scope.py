#!/usr/bin/env python3
"""cluster_metadata_scope: GCP metadata reads about a cluster held to the install's
exclusions, for every caller; a hold leaves them alone."""
from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cluster_metadata_scope
from cluster_metadata_scope import check_cluster_reads, filter_is_appendable
from cluster_metadata_scope import scoped_argv as rewrite_logging


def scoped_argv(argv, exclusions):
    """Both halves as the exec route runs them for a caller no task confines: the
    logging rewrite before the gates, the cluster check after, on the same argv."""
    out = rewrite_logging(argv, exclusions)
    check_cluster_reads(out, exclusions)
    return out
from scope_exclude import (
    RULE_EXCLUDE_UNREADABLE,
    RULE_EXCLUDED_CLUSTER,
    ExcludedCluster,
    Exclusions,
    Holds,
)

PROJECT = "payments-staging"
EXCLUDED = {"projectId": PROJECT, "location": "us-central1", "clusterName": "scratch"}
HELD = {"projectId": PROJECT, "location": "us-east1", "clusterName": "paused"}
NUMBERED = {"projectId": "123456789012", "location": "europe-west1", "clusterName": "legacy"}
EXCLUDED_CLAUSE = (
    'NOT resource.labels.cluster_name=~"^(scratch)$"'
    ' AND NOT labels."compute.googleapis.com/resource_name"=~"^gk[e3]-(scratch-)"'
    ' AND NOT protoPayload.resourceName=~"/(instances|disks|instanceGroupManagers|instanceGroups|instanceTemplates|firewalls|addresses|forwardingRules)/gk[e3]-(scratch-)"'
)


def scope(*clusters: dict) -> dict:
    return {"present": True, "projects": [PROJECT], "exclude": {"projects": [], "clusters": list(clusters)}}


class MetadataScopeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.scope_path = Path(temp.name) / "scope.json"
        self.hold_path = Path(temp.name) / "hold.json"
        env = mock.patch.dict(os.environ, {cluster_metadata_scope.DEFAULT_PROJECT_ENV: PROJECT})
        env.start()
        self.addCleanup(env.stop)

    def exclusions(self, *clusters: dict, held: list | None = None, held_all: bool = False) -> Exclusions:
        self.scope_path.write_text(json.dumps(scope(*clusters)), encoding="utf-8")
        hold = ""
        if held is not None or held_all:
            self.hold_path.write_text(json.dumps({"all": held_all, "clusters": held or []}), encoding="utf-8")
            hold = str(self.hold_path)
        return Exclusions(path=lambda: str(self.scope_path), holds=Holds(path=lambda: hold))

    def refused(self, argv: list[str], exclusions: Exclusions) -> ExcludedCluster:
        with self.assertRaises(ExcludedCluster) as caught:
            scoped_argv(argv, exclusions)
        return caught.exception

    # --- container clusters describe / node-pools ------------------------------

    def test_describing_an_excluded_cluster_is_refused_in_every_spelling(self):
        exclusions = self.exclusions(EXCLUDED)
        for argv in (
            ["gcloud", "container", "clusters", "describe", "scratch", "--location", "us-central1"],
            ["gcloud", "container", "clusters", "describe", "scratch", "--region=us-central1", "--project", PROJECT],
            ["gcloud", "beta", "container", "clusters", "describe", "scratch", "--location=us-central1"],
            ["gcloud", "--project", PROJECT, "container", "clusters", "describe", "scratch", "--zone", "us-central1"],
            ["gcloud", "container", "clusters", "describe",
             f"projects/{PROJECT}/locations/us-central1/clusters/scratch"],
            # The location left to gcloud's default: refused on the name alone.
            ["gcloud", "container", "clusters", "describe", "scratch"],
        ):
            with self.subTest(argv=argv):
                exc = self.refused(argv, exclusions)
                self.assertEqual(exc.rule, RULE_EXCLUDED_CLUSTER)
                self.assertIn("scratch", str(exc))

    def test_node_pool_reads_of_an_excluded_cluster_are_refused(self):
        exclusions = self.exclusions(EXCLUDED)
        for argv in (
            ["gcloud", "container", "node-pools", "list", "--cluster", "scratch", "--location", "us-central1"],
            ["gcloud", "container", "node-pools", "describe", "default-pool", "--cluster=scratch",
             "--region", "us-central1"],
            ["gcloud", "container", "node-pools", "list", "--cluster", "scratch"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.refused(argv, exclusions).rule, RULE_EXCLUDED_CLUSTER)

    def test_in_scope_clusters_are_unchanged(self):
        exclusions = self.exclusions(EXCLUDED)
        for argv in (
            ["gcloud", "container", "clusters", "describe", "prod", "--location", "us-central1"],
            # Same name, another location the install doesn't exclude.
            ["gcloud", "container", "clusters", "describe", "scratch", "--location", "us-east4"],
            # Same name and location, another project.
            ["gcloud", "container", "clusters", "describe", "scratch", "--location", "us-central1",
             "--project", "other-project"],
            ["gcloud", "container", "node-pools", "list", "--cluster", "prod", "--location", "us-central1"],
            ["gcloud", "container", "clusters", "list"],
            ["gcloud", "compute", "instances", "list"],
            ["kubectl", "get", "pods"],
        ):
            with self.subTest(argv=argv):
                self.assertIs(scoped_argv(argv, exclusions), argv)

    def test_a_hold_leaves_metadata_reads_alone(self):
        # A hold pauses the agents' reach into a cluster; its metadata stays
        # readable, as the hold's own docs say, even while every cluster is held.
        for exclusions in (self.exclusions(held=[HELD]), self.exclusions(held_all=True)):
            for argv in (
                ["gcloud", "container", "clusters", "describe", "paused", "--location", "us-east1"],
                ["gcloud", "container", "clusters", "describe", "paused"],
                ["gcloud", "container", "node-pools", "list"],
                ["gcloud", "logging", "read", "severity>=ERROR"],
            ):
                with self.subTest(argv=argv):
                    self.assertIs(scoped_argv(argv, exclusions), argv)

    def test_an_entry_spelled_by_project_number_matches_the_name_in_any_project(self):
        exclusions = self.exclusions(NUMBERED)
        argv = ["gcloud", "container", "clusters", "describe", "legacy", "--location", "europe-west1"]
        self.assertEqual(self.refused(argv, exclusions).rule, RULE_EXCLUDED_CLUSTER)

    def test_spellings_the_broker_cannot_read_are_refused_while_any_is_excluded(self):
        exclusions = self.exclusions(EXCLUDED)
        for argv in (
            ["gcloud", "container", "clusters", "describe",
             f"https://container.googleapis.com/v1/projects/{PROJECT}/locations/us-central1/clusters/scratch"],
            ["gcloud", "container", "clusters", "describe",
             f"projects/{PROJECT}/locations/us-central1/clusters/prod/../scratch"],
            ["gcloud", "container", "clusters", "describe",
             f"projects/{PROJECT}/locations/us-central1/clusters/%73cratch"],
            ["gcloud", "container", "node-pools", "describe",
             f"projects/{PROJECT}/locations/us-central1/clusters/scratch/nodePools/default-pool",
             "--cluster", "prod", "--location", "us-central1"],
            ["gcloud", "container", "node-pools", "describe",
             f"projects/{PROJECT}/locations/us-central1/clusters/prod/nodePools/../x", "--cluster", "prod"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.refused(argv, exclusions).rule, RULE_EXCLUDED_CLUSTER)

    def test_a_repeated_or_aliased_location_reads_as_gcloud_reads_it(self):
        exclusions = self.exclusions(EXCLUDED)
        for argv in (
            # -z is --zone: the last value wins, as in gcloud.
            ["gcloud", "container", "clusters", "describe", "scratch", "--zone=us-east4", "-z=us-central1"],
            ["gcloud", "container", "clusters", "describe", "scratch", "--zone", "us-east4", "-z", "us-central1"],
            ["gcloud", "container", "clusters", "describe", "scratch", "-z", "us-east4", "--zone", "us-central1"],
            ["gcloud", "container", "node-pools", "list", "--cluster", "scratch", "--zone=us-east4", "-z=us-central1"],
            # Two different location flags: refused rather than guessed at.
            ["gcloud", "container", "clusters", "describe", "scratch", "--region=us-east4", "--zone=us-central1"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.refused(argv, exclusions).rule, RULE_EXCLUDED_CLUSTER)
        # The last value naming an in-scope location runs.
        argv = ["gcloud", "container", "clusters", "describe", "scratch", "-z", "us-central1", "--zone", "us-east4"]
        self.assertIs(scoped_argv(argv, exclusions), argv)

    def test_a_node_pool_named_in_full_for_an_in_scope_cluster_runs(self):
        exclusions = self.exclusions(EXCLUDED)
        argv = ["gcloud", "container", "node-pools", "describe",
                f"projects/{PROJECT}/locations/us-central1/clusters/prod/nodePools/default-pool"]
        self.assertIs(scoped_argv(argv, exclusions), argv)

    def test_a_help_flag_with_another_value_is_a_read(self):
        # The policy gate reads a help flag as help only when it is bare or
        # valued true (command_policy._gcloud_asks_for_help). Each other
        # spelling is a read there, so it is one here.
        exclusions = self.exclusions(EXCLUDED)
        for flag in ("--help=false", "--help=", "--help=0", "-h=false", "--help=no"):
            with self.subTest(flag=flag):
                out = scoped_argv(["gcloud", "logging", "read", flag, "severity>=ERROR"], exclusions)
                self.assertIn(f"(\nseverity>=ERROR\n) AND {EXCLUDED_CLAUSE}", out)
                with self.assertRaises(ExcludedCluster):
                    scoped_argv([
                        "gcloud", "container", "clusters", "describe", EXCLUDED["clusterName"], flag,
                        f"--location={EXCLUDED['location']}", f"--project={EXCLUDED['projectId']}",
                    ], exclusions)
                with self.assertRaises(ExcludedCluster):
                    scoped_argv([
                        "gcloud", "container", "node-pools", "list", f"--cluster={EXCLUDED['clusterName']}", flag,
                        f"--location={EXCLUDED['location']}", f"--project={EXCLUDED['projectId']}",
                    ], exclusions)
                listing = ["gcloud", "container", "clusters", "list", flag]
                self.assertNotEqual(listing, cluster_metadata_scope.scoped_listing_argv(listing, exclusions))

    def test_a_help_flag_valued_true_is_help(self):
        exclusions = self.exclusions(EXCLUDED)
        for flag in ("--help", "-h", "--help=true", "--help=1"):
            with self.subTest(flag=flag):
                argv = ["gcloud", "logging", "read", flag, "severity>=ERROR"]
                self.assertEqual(argv, scoped_argv(argv, exclusions))
                listing = ["gcloud", "container", "clusters", "list", flag]
                self.assertEqual(listing, cluster_metadata_scope.scoped_listing_argv(listing, exclusions))

    def test_help_reads_nothing_and_passes(self):
        exclusions = self.exclusions(EXCLUDED)
        for argv in (
            ["gcloud", "container", "clusters", "describe", "--help"],
            ["gcloud", "container", "node-pools", "list", "--help"],
            ["gcloud", "logging", "read", "--help"],
        ):
            with self.subTest(argv=argv):
                self.assertIs(scoped_argv(argv, exclusions), argv)

    def test_an_unreadable_flag_is_left_to_the_gates_and_refused_after_them(self):
        # The rewrite leaves it for the policy gates and their own rules; the
        # cluster check, which runs after them, refuses it while any is excluded.
        exclusions = self.exclusions(EXCLUDED)
        argv = ["gcloud", "container", "clusters", "describe", "prod", "--no-such-flag", "x"]
        self.assertIs(rewrite_logging(argv, exclusions), argv)
        with self.assertRaises(ExcludedCluster):
            check_cluster_reads(argv, exclusions)
        self.assertIsNone(check_cluster_reads(argv, self.exclusions()))

    def test_a_describe_naming_no_cluster_is_refused_while_any_is_excluded(self):
        exclusions = self.exclusions(EXCLUDED)
        self.refused(["gcloud", "container", "node-pools", "list"], exclusions)

    def test_nothing_changes_on_an_install_that_excludes_and_holds_nothing(self):
        exclusions = self.exclusions()
        for argv in (
            ["gcloud", "container", "clusters", "describe", "scratch"],
            ["gcloud", "container", "node-pools", "list"],
            ["gcloud", "logging", "read", 'resource.type="k8s_container"', "--limit", "10"],
            ["gcloud", "logging", "read"],
        ):
            with self.subTest(argv=argv):
                self.assertIs(scoped_argv(argv, exclusions), argv)

    def test_an_unreadable_scope_file_refuses_a_metadata_read(self):
        self.scope_path.write_text("{not json", encoding="utf-8")
        exclusions = Exclusions(path=lambda: str(self.scope_path), holds=Holds(path=lambda: ""))
        for argv in (
            ["gcloud", "container", "clusters", "describe", "prod", "--location", "us-central1"],
            ["gcloud", "logging", "read", "severity>=ERROR"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.refused(argv, exclusions).rule, RULE_EXCLUDE_UNREADABLE)

    # --- logging read ---------------------------------------------------------

    def test_a_logging_filter_gets_the_exclusion_anded_on(self):
        exclusions = self.exclusions(EXCLUDED)
        argv = ["gcloud", "logging", "read", 'resource.type="k8s_container"', "--limit", "10"]
        self.assertEqual(
            scoped_argv(argv, exclusions),
            ["gcloud", "logging", "read", f'(\nresource.type="k8s_container"\n) AND {EXCLUDED_CLAUSE}', "--limit", "10"],
        )

    def test_a_logging_read_with_no_filter_gets_the_clause_as_its_filter(self):
        exclusions = self.exclusions(EXCLUDED)
        self.assertEqual(
            scoped_argv(["gcloud", "logging", "read", "--freshness", "1h"], exclusions),
            ["gcloud", "logging", "read", EXCLUDED_CLAUSE, "--freshness", "1h"],
        )
        self.assertEqual(
            scoped_argv(["gcloud", "--project", PROJECT, "beta", "logging", "read"], exclusions),
            ["gcloud", "--project", PROJECT, "beta", "logging", "read", EXCLUDED_CLAUSE],
        )

    def test_adversarial_filters_can_not_shed_the_clause(self):
        # Each filter names the excluded cluster in a way a name parser could
        # miss. None is parsed: the clause is ANDed onto the whole, so whatever
        # the filter matches, the excluded cluster's entries are dropped.
        exclusions = self.exclusions(EXCLUDED)
        for text in (
            'resource.labels.cluster_name="scratch"',
            'resource.labels.cluster_name=scratch',
            'resource.labels.cluster_name:"scrat"',
            'resource.labels.cluster_name=~"^scr.*"',
            'severity>=ERROR OR resource.labels.cluster_name="scratch"',
            'labels."k8s-pod/app"="x" OR resource.labels.cluster_name="scratch"',
            '"scratch"',
            'NOT NOT resource.labels.cluster_name="scratch"',
            '(resource.labels.cluster_name="scratch") OR (severity="INFO")',
            'jsonPayload.message="a \\" quote" OR resource.labels.cluster_name="scratch"',
            "   ",
        ):
            with self.subTest(filter=text):
                out = scoped_argv(["gcloud", "logging", "read", text], exclusions)
                self.assertEqual(len(out), 4)
                self.assertTrue(out[3].endswith(f" AND {EXCLUDED_CLAUSE}") or out[3] == EXCLUDED_CLAUSE, out[3])
                if text.strip():
                    self.assertEqual(out[3], f"(\n{text}\n) AND {EXCLUDED_CLAUSE}")

    def test_filters_that_could_swallow_the_clause_are_refused(self):
        # An open string or a stray parenthesis could turn the appended clause
        # into string content or regroup it, so these are refused, not parsed.
        exclusions = self.exclusions(EXCLUDED)
        for text in (
            'jsonPayload.message="unterminated',
            'severity>=ERROR) OR (resource.labels.cluster_name="scratch"',
            'severity>=ERROR) OR resource.labels.cluster_name="scratch" AND (x',
            '(severity>=ERROR',
            "resource.labels.cluster_name='scratch'",
            'jsonPayload.message="ends in an escape\\"',
            # A comment would swallow the closing parenthesis and the clause.
            'severity>=ERROR -- the rest is a comment',
            'severity>=ERROR --',
            # The reviewer's payload: a comment hides a closing parenthesis, so
            # without the check the clause lands in a comment and every entry
            # comes back.
            'resource.type:* -- (\nresource.type:* ) --',
        ):
            with self.subTest(filter=text):
                self.assertEqual(self.refused(["gcloud", "logging", "read", text], exclusions).rule,
                                 RULE_EXCLUDED_CLUSTER)

    def test_two_filter_positionals_are_refused_while_anything_is_excluded(self):
        exclusions = self.exclusions(EXCLUDED)
        self.refused(["gcloud", "logging", "read", "severity>=ERROR", "extra"], exclusions)

    def test_numbered_clusters_join_the_clause_and_held_ones_do_not(self):
        exclusions = self.exclusions(EXCLUDED, NUMBERED, held=[HELD])
        out = scoped_argv(["gcloud", "logging", "read", "severity>=ERROR"], exclusions)
        # One regex term on the name, however many clusters are excluded: Cloud
        # Logging refuses a filter with too many AND/OR terms. A number-spelled
        # entry is just its name; a held cluster isn't in it.
        self.assertEqual(
            out[3],
            '(\nseverity>=ERROR\n) AND NOT resource.labels.cluster_name=~"^(legacy|scratch)$"'
            ' AND NOT labels."compute.googleapis.com/resource_name"=~"^gk[e3]-(legacy-|scratch-)"'
            ' AND NOT protoPayload.resourceName=~"/(instances|disks|instanceGroupManagers|instanceGroups|instanceTemplates|firewalls|addresses|forwardingRules)/gk[e3]-(legacy-|scratch-)"',
        )

    def test_many_exclusions_still_make_three_terms(self):
        many = [{"projectId": PROJECT, "location": "us-central1", "clusterName": f"c{i}"} for i in range(40)]
        clause = self.exclusions(*many).log_exclusion_clause()
        self.assertNotIn(" OR ", clause)
        self.assertEqual(clause.count(" AND "), 2)
        self.assertEqual(clause.count("=~"), 3)

    def test_the_clause_leaves_out_audit_entries_about_an_excluded_clusters_node(self):
        """An audit entry about a node (an insert, a disk attach) names it in its
        resource name, not in the instance name label."""
        clause = self.exclusions(EXCLUDED).log_exclusion_clause()
        term = clause.split(" AND ")[-1]
        self.assertTrue(term.startswith("NOT protoPayload.resourceName=~"), term)
        regex = term.split("=~", 1)[1].strip('"')
        for resource in (
            "projects/payments-staging/zones/us-central1-a/instances/gke-scratch-default-pool-87211b12-yw3r",
            "projects/payments-staging/zones/us-central1-a/disks/gk3-scratch-pool-1-362a4fd7-6qhq",
            "projects/payments-staging/global/firewalls/gke-scratch-9d3b8e42-all",
            "projects/payments-staging/regions/us-central1/addresses/gk3-scratch-9d3b8e42-pe",
        ):
            with self.subTest(resource=resource):
                self.assertRegex(resource, regex)
        self.assertNotRegex("projects/payments-staging/zones/us-central1-a/instances/gke-other-default-pool-87211b12-yw3r", regex)
        # A cluster's own audit entry about a managed component named gke-<word>.
        self.assertNotRegex(
            "apis/apps/v1/namespaces/kube-system/deployments/gke-scratch-filestorecsi", regex
        )

    def test_a_cluster_named_with_the_time_word_leaves_the_reads_time_bound_on(self):
        """gcloud adds no --freshness bound to a filter that holds the word
        timestamp; the clause matches the same names without it."""
        import logging_reads
        import datetime as _dt

        named = {"projectId": PROJECT, "location": "us-central1", "clusterName": "prod-timestamp-authority"}
        exclusions = self.exclusions(named)
        clause = exclusions.log_exclusion_clause()
        self.assertNotIn("timestamp", clause)
        self.assertIn('timestamp>=', logging_reads.freshness_filter(f"severity>=ERROR AND {clause}", _dt.timedelta(hours=1)))
        pattern = exclusions.node_name_pattern()
        self.assertRegex("gke-prod-timestamp-a-default-pool-87211b12-yw3r", pattern)
        cluster_regex = clause.split("=~", 1)[1].split('"')[1]
        self.assertRegex("prod-timestamp-authority", cluster_regex)

    def test_a_short_name_also_matches_a_cluster_that_starts_with_it_and_a_hyphen(self):
        """A node name can't tell cluster scratch with pool dev-pool from cluster
        scratch-dev with pool pool: more than the exclusion, never less."""
        pattern = self.exclusions(EXCLUDED).node_name_pattern()
        self.assertRegex("gke-scratch-dev-default-pool-87211b12-yw3r", pattern)

    def test_the_clause_leaves_out_the_serial_console_of_an_excluded_clusters_nodes(self):
        """A node's serial console entry (resource type gce_instance) carries no
        cluster label, only the instance name. These are the labels of a live
        entry (GKE Standard, 2026-12-01)."""
        clause = self.exclusions(EXCLUDED).log_exclusion_clause()
        self.assertIn('labels."compute.googleapis.com/resource_name"', clause)
        pattern = self.exclusions(EXCLUDED).node_name_pattern()
        for name in ("gke-scratch-default-pool-87211b12-yw3r", "gk3-scratch-pool-1-362a4fd7-6qhq", "gke-scratch-p-0a1b2c3d-abcd"):
            with self.subTest(name=name):
                self.assertRegex(name, pattern)
        for name in ("gke-scratchpad-default-pool-87211b12-yw3r", "gke-other-default-pool-87211b12-yw3r", "scratch-vm-1", "gke-scratc-pool-0a1b2c3d-abcd"):
            with self.subTest(name=name):
                self.assertNotRegex(name, pattern)

    def test_a_long_cluster_name_is_matched_on_the_characters_every_node_name_keeps(self):
        """Node names read on 2026-12-01: GKE cut cluster agent-harness-dev-cluster to
        16, 20 or 21 characters by the length of the pool's name."""
        long_name = {"projectId": PROJECT, "location": "us-central1", "clusterName": "agent-harness-dev-cluster"}
        pattern = self.exclusions(long_name).node_name_pattern()
        for name in (
            "gke-agent-harness-de-batch-processing-9d3b8e42-6sfr",
            "gke-agent-harness-dev-cl-default-pool-28db1083-iczk",
            "gke-agent-harness-dev-clu-gvisor-pool-182f4b72-fq07",
        ):
            with self.subTest(name=name):
                self.assertRegex(name, pattern)
        self.assertNotRegex("gke-agent-harness-pool-1-28db1083-iczk", pattern)
        # More than the exclusion, never less: a node of cluster agent-harness in
        # a pool whose name starts with "de" shares the 16 characters.
        self.assertRegex("gke-agent-harness-default-pool-28db1083-iczk", pattern)

    def test_nothing_excluded_matches_no_node(self):
        self.assertIsNone(self.exclusions().node_name_pattern())

    def test_an_excluded_nodes_serial_port_read_is_refused(self):
        exclusions = self.exclusions(EXCLUDED)
        for argv in (
            ["gcloud", "compute", "instances", "get-serial-port-output", "gke-scratch-default-pool-87211b12-yw3r", "--zone", "us-central1-a"],
            ["gcloud", "--project", PROJECT, "compute", "instances", "get-serial-port-output", "gk3-scratch-pool-1-362a4fd7-6qhq", "--port=1"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(ExcludedCluster) as caught:
                    check_cluster_reads(argv, exclusions)
                self.assertEqual(caught.exception.rule, RULE_EXCLUDED_CLUSTER)

    def test_a_serial_port_read_by_url_or_resource_name_is_held_as_by_name(self):
        exclusions = self.exclusions(EXCLUDED)
        node = "gke-scratch-default-pool-87211b12-yw3r"
        for spelling in (
            f"https://www.googleapis.com/compute/v1/projects/{PROJECT}/zones/us-central1-a/instances/{node}",
            f"projects/{PROJECT}/zones/us-central1-a/instances/{node}",
        ):
            with self.subTest(spelling=spelling):
                with self.assertRaises(ExcludedCluster):
                    check_cluster_reads(["gcloud", "compute", "instances", "get-serial-port-output", spelling], exclusions)
        other = f"projects/{PROJECT}/zones/us-central1-a/instances/gke-other-default-pool-87211b12-yw3r"
        check_cluster_reads(["gcloud", "compute", "instances", "get-serial-port-output", other], exclusions)

    NODE = "gke-scratch-default-pool-87211b12-yw3r"
    OTHER_NODE = "gke-other-default-pool-87211b12-yw3r"

    def test_an_excluded_clusters_node_disk_or_group_is_not_described(self):
        for argv in (
            ["gcloud", "compute", "instances", "describe", self.NODE, "--zone", "us-central1-a"],
            ["gcloud", "compute", "disks", "describe", f"projects/{PROJECT}/zones/us-central1-a/disks/{self.NODE}"],
            ["gcloud", "compute", "instance-groups", "managed", "describe", "gk3-scratch-pool-1-362a4fd7-grp", "--zone=us-central1-a"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(ExcludedCluster) as caught:
                    check_cluster_reads(argv, self.exclusions(EXCLUDED))
                self.assertEqual(caught.exception.rule, RULE_EXCLUDED_CLUSTER)
                self.assertIn("not described", str(caught.exception))
                check_cluster_reads(argv, self.exclusions())
        check_cluster_reads(["gcloud", "compute", "instances", "describe", self.OTHER_NODE], self.exclusions(EXCLUDED))

    def test_a_describe_by_numeric_id_passes(self):
        # An id names no node to check, and it runs (#8391).
        for words in (("instances", "describe"), ("disks", "describe"), ("instance-groups", "managed", "describe")):
            for name in ("4518279911203456789", "projects/p/zones/z/instances/4518279911203456789"):
                with self.subTest(words=words, name=name):
                    check_cluster_reads(["gcloud", "compute", *words, name, "--zone=z"], self.exclusions(EXCLUDED))

    def test_a_describe_of_an_unreadable_name_is_refused_while_anything_is_excluded(self):
        argv = ["gcloud", "compute", "instances", "describe", "projects/p/zones/z/instances/Bad_Name"]
        with self.assertRaises(ExcludedCluster):
            check_cluster_reads(argv, self.exclusions(EXCLUDED))
        check_cluster_reads(argv, self.exclusions())

    def test_a_read_naming_more_than_one_resource_is_refused_while_anything_is_excluded(self):
        for words in (("instances", "describe"), ("instances", "get-serial-port-output")):
            argv = ["gcloud", "compute", *words, "4518279911203456789", self.NODE]
            with self.subTest(words=words):
                with self.assertRaises(ExcludedCluster):
                    check_cluster_reads(argv, self.exclusions(EXCLUDED))
                check_cluster_reads(argv, self.exclusions())

    def test_an_unwalkable_describe_is_refused_while_anything_is_excluded(self):
        argv = ["gcloud", "compute", "disks", "describe", self.OTHER_NODE, "--no-such-flag"]
        with self.assertRaises(ExcludedCluster):
            check_cluster_reads(argv, self.exclusions(EXCLUDED))

    def test_a_serial_port_read_of_an_unreadable_name_is_refused_while_anything_is_excluded(self):
        for instance in ("projects/p/zones/z/instances/Bad_Name", "4518279911203456789", "projects/p/zones/z/instances/4518279911203456789"):
            with self.subTest(instance=instance):
                argv = ["gcloud", "compute", "instances", "get-serial-port-output", instance]
                with self.assertRaises(ExcludedCluster):
                    check_cluster_reads(argv, self.exclusions(EXCLUDED))
                check_cluster_reads(argv, self.exclusions())

    def test_another_instances_serial_port_read_passes(self):
        argv = ["gcloud", "compute", "instances", "get-serial-port-output", "gke-other-default-pool-87211b12-yw3r", "--zone", "us-central1-a"]
        check_cluster_reads(argv, self.exclusions(EXCLUDED))
        check_cluster_reads(["gcloud", "compute", "instances", "get-serial-port-output", "gke-scratch-default-pool-87211b12-yw3r"], self.exclusions())

    def test_filter_is_appendable(self):
        for text, want in (
            ('a="b"', True),
            ('a="b\\"c"', True),
            ('(a OR b) AND (c)', True),
            ('a="(not a paren"', True),
            ('a="b', False),
            ('a) OR (b', False),
            ('(a', False),
            ("a='b'", False),
            ('a="b -- c"', True),
            ('a="b" -- c', False),
            ('a>-1', True),
        ):
            with self.subTest(text=text):
                self.assertEqual(filter_is_appendable(text), want)



class ListingScopeTest(unittest.TestCase):
    """Project-wide listings (#7031): gcloud's --filter drops excluded clusters."""

    setUp = MetadataScopeTest.setUp
    exclusions = MetadataScopeTest.exclusions

    def listing(self, argv, exclusions):
        return cluster_metadata_scope.scoped_listing_argv(argv, exclusions)

    def test_a_cluster_listing_gets_the_name_clause_on_its_filter(self):
        exclusions = self.exclusions(EXCLUDED, NUMBERED)
        clause = 'NOT name~"^(legacy|scratch)$"'
        for argv, want in (
            (["gcloud", "container", "clusters", "list"], f"--filter={clause}"),
            (["gcloud", "container", "clusters", "list", "--filter=status=RUNNING"], f"--filter=(status=RUNNING) AND {clause}"),
            (["gcloud", "container", "clusters", "list", "--filter", "status=RUNNING"], f"--filter=(status=RUNNING) AND {clause}"),
            # A repeated --filter keeps its last value, as gcloud reads it.
            (["gcloud", "container", "clusters", "list", "--filter=a=b", "--filter=c=d"], f"--filter=(c=d) AND {clause}"),
            (["gcloud", "beta", "container", "clusters", "list", "--format=json"], f"--filter={clause}"),
        ):
            with self.subTest(argv=argv):
                out = self.listing(argv, exclusions)
                self.assertEqual(out[-1], want)
                self.assertEqual(sum(1 for t in out if t.startswith("--filter")), 1)

    def test_an_operations_listing_drops_operations_on_excluded_clusters(self):
        out = self.listing(["gcloud", "container", "operations", "list"], self.exclusions(EXCLUDED))
        self.assertEqual(out[-1], '--filter=NOT targetLink~"/clusters/(scratch)(/|$)"')

    def test_a_filter_that_could_swallow_the_clause_is_refused(self):
        exclusions = self.exclusions(EXCLUDED)
        for text in ('name="open', "name='open", "status=RUNNING) OR (name=scratch", "(a"):
            with self.subTest(filter=text):
                with self.assertRaises(ExcludedCluster):
                    self.listing(["gcloud", "container", "clusters", "list", f"--filter={text}"], exclusions)

    def test_gcloud_quotes_and_double_hyphens_are_ordinary_in_a_listing_filter(self):
        # gcloud's filter language takes single quotes and has no comments, so a
        # name with `--` and a single-quoted value wrap like any other filter.
        exclusions = self.exclusions(EXCLUDED)
        for text in ("name=prod--east", "name='prod'", "labels.team='a b'"):
            with self.subTest(filter=text):
                out = self.listing(["gcloud", "container", "clusters", "list", f"--filter={text}"], exclusions)
                self.assertEqual(out[-1], f'--filter=({text}) AND NOT name~"^(scratch)$"')

    def test_listings_are_unchanged_with_nothing_excluded_and_on_help(self):
        for exclusions, argv in (
            (self.exclusions(), ["gcloud", "container", "clusters", "list", "--filter=x=y"]),
            (self.exclusions(EXCLUDED), ["gcloud", "container", "clusters", "list", "--help"]),
            (self.exclusions(EXCLUDED), ["gcloud", "container", "clusters", "describe", "prod"]),
            (self.exclusions(held=[HELD]), ["gcloud", "container", "clusters", "list"]),
        ):
            with self.subTest(argv=argv):
                self.assertIs(self.listing(argv, exclusions), argv)

    def test_a_name_outside_the_grammar_never_reaches_the_pattern(self):
        # The pattern is built only from names parse_exclusions accepted: a scope
        # file with any other name is refused whole, so the listing is refused
        # rather than given a pattern carrying a metacharacter.
        for bad in ("scr|atch", "a.*", "A", "x)y", 'q"'):
            with self.subTest(name=bad):
                exclusions = self.exclusions({"projectId": PROJECT, "location": "us-central1", "clusterName": bad})
                with self.assertRaises(ExcludedCluster) as caught:
                    self.listing(["gcloud", "container", "clusters", "list"], exclusions)
                self.assertEqual(caught.exception.rule, RULE_EXCLUDE_UNREADABLE)

    def test_a_relayed_cluster_list_drops_excluded_clusters_by_their_own_triple(self):
        exclusions = self.exclusions(EXCLUDED)
        body = json.dumps({"clusters": [
            {"name": "scratch", "location": "us-central1", "status": "RUNNING", "id": "1"},
            {"name": "scratch", "location": "us-east4", "status": "RUNNING", "id": "2"},
            {"name": "prod", "location": "us-central1", "status": "RUNNING", "id": "3"},
        ], "missingZones": []}).encode()
        out = json.loads(cluster_metadata_scope.filtered_cluster_list(body, PROJECT, exclusions))
        self.assertEqual([c["id"] for c in out["clusters"]], ["2", "3"])
        self.assertEqual(out["missingZones"], [])

    NODE = "gke-scratch-default-pool-87211b12-yw3r"
    OTHER_NODE = "gke-other-default-pool-87211b12-yw3r"

    def test_the_compute_node_listings_drop_an_excluded_clusters_nodes_by_name(self):
        # #7066: a node VM, its boot disk and its pool's instance group are each
        # named gke-<cluster>- (gk3- on Autopilot).
        exclusions = self.exclusions(EXCLUDED)
        clause = 'NOT name~"^gk[e3]-(scratch-)"'
        for argv in (
            ["gcloud", "compute", "instances", "list"],
            ["gcloud", "compute", "instance-groups", "managed", "list", "--zones=us-central1-a"],
            ["gcloud", "beta", "compute", "instances", "list"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.listing(argv, exclusions)[-1], f"--filter={clause}")
        out = self.listing(["gcloud", "compute", "instances", "list", "--filter=status=RUNNING"], exclusions)
        self.assertEqual(out[-1], f"--filter=(status=RUNNING) AND {clause}")
        node = exclusions.node_name_pattern()
        for name in (self.NODE, "gk3-scratch-pool-1-362a4fd7-6qhq", "gke-scratch-default-pool-87211b12-grp"):
            with self.subTest(name=name):
                self.assertRegex(name, node)
        self.assertNotRegex(self.OTHER_NODE, node)

    def test_a_disk_listing_drops_boot_disks_and_disks_attached_to_an_excluded_clusters_nodes(self):
        out = self.listing(["gcloud", "compute", "disks", "list", "--project", PROJECT, "--format=json"], self.exclusions(EXCLUDED))
        self.assertEqual(
            out[-1], '--filter=NOT name~"^gk[e3]-(scratch-)" AND NOT users~"/instances/gk[e3]-(scratch-)"',
        )
        users = out[-1].split('"')[3]
        url = f"https://www.googleapis.com/compute/v1/projects/{PROJECT}/zones/us-central1-a/instances/"
        self.assertRegex(url + self.NODE, users)
        self.assertNotRegex(url + self.OTHER_NODE, users)

    def test_a_snapshot_listing_drops_snapshots_of_an_excluded_clusters_node_disks(self):
        exclusions = self.exclusions(EXCLUDED)
        out = self.listing(["gcloud", "compute", "snapshots", "list"], exclusions)
        self.assertEqual(out[-1], '--filter=NOT sourceDisk~"/disks/gk[e3]-(scratch-)"')
        tail = out[-1].split('"')[1]
        disk = "https://www.googleapis.com/compute/v1/projects/{p}/zones/us-central1-a/disks/{d}"
        self.assertRegex(disk.format(p=PROJECT, d=self.NODE), tail)
        self.assertNotRegex(disk.format(p=PROJECT, d=self.OTHER_NODE), tail)
        self.assertNotRegex(disk.format(p=PROJECT, d="data-gke-scratch-1"), tail)

    def test_a_sole_tenant_node_listing_drops_a_node_hosting_an_excluded_clusters_node(self):
        out = self.listing(
            ["gcloud", "compute", "sole-tenancy", "node-groups", "list-nodes", "group-a", "--zone=us-central1-a"],
            self.exclusions(EXCLUDED),
        )
        self.assertEqual(out[-1], '--filter=NOT instances~"/instances/gk[e3]-(scratch-)"')
        tail = out[-1].split('"')[1]
        url = f"https://www.googleapis.com/compute/v1/projects/{PROJECT}/zones/us-central1-a/instances/"
        self.assertRegex(url + self.NODE, tail)
        self.assertNotRegex(url + self.OTHER_NODE, tail)

    def test_an_asset_search_drops_an_excluded_clusters_resources_and_its_nodes(self):
        exclusions = self.exclusions(EXCLUDED)
        out = self.listing(
            ["gcloud", "asset", "search-all-resources", f"--scope=projects/{PROJECT}",
             "--asset-types=container.googleapis.com/Cluster"],
            exclusions,
        )
        cluster_term, node_term = (part.split('"')[1] for part in out[-1].split(" AND "))
        dropped = (
            f"//container.googleapis.com/projects/{PROJECT}/locations/us-central1/clusters/scratch",
            f"//container.googleapis.com/projects/{PROJECT}/locations/us-central1/clusters/scratch/nodePools/default-pool",
            f"//compute.googleapis.com/projects/{PROJECT}/zones/us-central1-a/instances/{self.NODE}",
            f"//compute.googleapis.com/projects/{PROJECT}/zones/us-central1-a/disks/{self.NODE}",
            f"//compute.googleapis.com/projects/{PROJECT}/zones/us-central1-a/instanceGroupManagers/gke-scratch-default-pool-87211b12-grp",
        )
        kept = (
            f"//container.googleapis.com/projects/{PROJECT}/locations/us-central1/clusters/scratchy",
            f"//compute.googleapis.com/projects/{PROJECT}/zones/us-central1-a/instances/{self.OTHER_NODE}",
            f"//compute.googleapis.com/projects/{PROJECT}/zones/us-central1-a/instances/web-gke-scratch-1",
        )
        for name in dropped:
            with self.subTest(dropped=name):
                self.assertTrue(re.search(cluster_term, name) or re.search(node_term, name))
        for name in kept:
            with self.subTest(kept=name):
                self.assertFalse(re.search(cluster_term, name) or re.search(node_term, name))

    def test_the_new_listings_are_unchanged_with_nothing_excluded_and_on_help(self):
        # The helper rewrites one scope file, so each case builds its own.
        for clusters, argv in (
            ((), ["gcloud", "compute", "instances", "list"]),
            ((), ["gcloud", "asset", "search-all-resources"]),
            ((EXCLUDED,), ["gcloud", "compute", "disks", "list", "--help"]),
            ((EXCLUDED,), ["gcloud", "compute", "addresses", "list"]),
            ((EXCLUDED,), ["gcloud", "compute", "instances", "list-usable"]),
        ):
            with self.subTest(argv=argv):
                self.assertIs(self.listing(argv, self.exclusions(*clusters)), argv)

    def test_a_node_listing_whose_filter_could_swallow_the_clause_is_refused(self):
        with self.assertRaises(ExcludedCluster):
            self.listing(["gcloud", "compute", "instances", "list", "--filter=(a"], self.exclusions(EXCLUDED))



class NamespaceLogClauseTest(unittest.TestCase):
    """without_namespace_logs: a `logging read` of the profile role leaves out the
    container logs of the namespaces the broker names, and a read the clause can't
    go on is refused, whether or not the install excludes a cluster."""

    NAMESPACES = frozenset({"kubeagents-system", "kubeagents-profiles"})
    CLAUSE = (
        'NOT (resource.type="k8s_container" AND '
        'resource.labels.namespace_name=~"^(kubeagents-profiles|kubeagents-system)$")'
    )

    def rewrite(self, argv, namespaces=NAMESPACES):
        return cluster_metadata_scope.without_namespace_logs(argv, namespaces)

    def test_the_clause_is_one_term_that_names_each_namespace_in_order(self):
        self.assertEqual(self.CLAUSE, cluster_metadata_scope.namespace_log_clause(self.NAMESPACES))

    def test_a_namespace_named_with_the_time_word_leaves_the_reads_time_bound_on(self):
        """gcloud adds no --freshness bound to a filter that holds the word
        timestamp; the clause matches the same namespaces without it."""
        namespaces = frozenset({"timestamp-ops", "kubeagents-system"})
        clause = cluster_metadata_scope.namespace_log_clause(namespaces)
        self.assertNotIn("timestamp", clause)
        out = self.rewrite(["gcloud", "logging", "read", "severity>=ERROR"], namespaces)
        self.assertNotIn("timestamp", out[3])
        regex = clause.split("=~", 1)[1].split('"')[1]
        for name in namespaces:
            with self.subTest(name=name):
                self.assertRegex(name, regex)
        self.assertNotRegex("timestam-ops", regex)

    def test_a_filter_gets_the_clause_anded_on(self):
        out = self.rewrite(["gcloud", "logging", "read", "severity>=ERROR", "--limit=5"])
        self.assertEqual(["gcloud", "logging", "read", f"(\nseverity>=ERROR\n) AND {self.CLAUSE}", "--limit=5"], out)

    def test_a_read_with_no_filter_gets_the_clause_as_its_filter(self):
        for argv in (["gcloud", "logging", "read"], ["gcloud", "logging", "read", "   "]):
            with self.subTest(argv=argv):
                self.assertEqual(["gcloud", "logging", "read", self.CLAUSE], self.rewrite(argv))

    def test_a_release_track_gets_the_clause_as_well(self):
        out = self.rewrite(["gcloud", "beta", "logging", "read", "severity>=ERROR"])
        self.assertEqual(f"(\nseverity>=ERROR\n) AND {self.CLAUSE}", out[4])

    def test_filters_that_name_the_namespaces_can_not_shed_the_clause(self):
        # None is parsed: the clause is ANDed onto the whole, so whatever the
        # filter matches, the container logs of the two namespaces are dropped.
        for text in (
            'resource.labels.namespace_name="kubeagents-system"',
            'resource.type="k8s_container" AND resource.labels.namespace_name:"kubeagents"',
            'severity>=ERROR OR resource.labels.namespace_name="kubeagents-profiles"',
            'NOT NOT resource.labels.namespace_name="kubeagents-system"',
            '(resource.labels.namespace_name="kubeagents-system") OR (severity="INFO")',
            'jsonPayload.message="a \\" quote" OR resource.labels.namespace_name="kubeagents-system"',
        ):
            with self.subTest(filter=text):
                out = self.rewrite(["gcloud", "logging", "read", text])
                self.assertEqual(f"(\n{text}\n) AND {self.CLAUSE}", out[3])

    def test_filters_that_could_swallow_the_clause_are_refused(self):
        for text in (
            'severity>=ERROR) OR (x="y',
            'severity>=ERROR -- the rest is a comment',
            "severity>=ERROR OR textPayload='x",
            'textPayload="open',
            "(severity>=ERROR",
        ):
            with self.subTest(filter=text):
                with self.assertRaises(cluster_metadata_scope.WithheldLogs):
                    self.rewrite(["gcloud", "logging", "read", text])

    def test_two_filter_positionals_are_refused(self):
        with self.assertRaises(cluster_metadata_scope.WithheldLogs):
            self.rewrite(["gcloud", "logging", "read", "severity>=ERROR", "severity>=INFO"])

    def test_a_read_whose_flags_can_not_be_walked_is_refused(self):
        # scoped_argv passes these to the gates after it. This rule does not
        # rest on a later gate.
        for argv in (
            ["gcloud", "logging", "read", "--log-filter=severity>=ERROR"],
            ["gcloud", "logging", "read", "--", "severity>=ERROR"],
            ["gcloud", "logging", "--unknown-flag", "read"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(cluster_metadata_scope.WithheldLogs):
                    self.rewrite(argv)

    def test_each_read_is_refused_when_the_namespaces_are_not_known(self):
        for namespaces in (None, frozenset()):
            with self.subTest(namespaces=namespaces):
                with self.assertRaises(cluster_metadata_scope.WithheldLogs):
                    self.rewrite(["gcloud", "logging", "read", "severity>=ERROR"], namespaces)

    def test_a_help_query_gets_the_clause_in_each_spelling(self):
        # No spelling of the flag takes a read past the clause.
        for flag in ("--help", "--help=false", "--help=TRUE", "--help=", "-h", "-h=0"):
            with self.subTest(flag=flag):
                out = self.rewrite(["gcloud", "logging", "read", flag, "severity>=ERROR"])
                self.assertIn(f"(\nseverity>=ERROR\n) AND {self.CLAUSE}", out)
                with self.assertRaises(cluster_metadata_scope.WithheldLogs):
                    self.rewrite(["gcloud", "logging", "read", flag], None)

    def test_each_other_command_comes_back_unchanged(self):
        for argv in (
            ["gcloud", "container", "clusters", "list"],
            ["gcloud", "logging", "sinks", "list"],
            ["kubectl", "logs", "web-1"],
            [],
        ):
            with self.subTest(argv=argv):
                self.assertIs(argv, self.rewrite(argv))
                # Also with no namespaces: only a logging read is held up.
                self.assertIs(argv, self.rewrite(argv, None))

    def test_the_clause_goes_on_around_the_exclusion_clause(self):
        scoped = f"(\nseverity>=ERROR\n) AND {EXCLUDED_CLAUSE}"
        out = self.rewrite(["gcloud", "logging", "read", scoped])
        self.assertEqual(f"(\n{scoped}\n) AND {self.CLAUSE}", out[3])


class RelayNamespaceFilterTest(unittest.TestCase):
    """filter_without_namespace_logs: the filter of a profile caller's
    `entries:list` body through the Cloud API relay. It gets the exclusion
    clause and the namespace clause as one clause, and a filter that the clause
    can't go on is refused, also when the install excludes no cluster."""

    NAMESPACES = NamespaceLogClauseTest.NAMESPACES
    CLAUSE = NamespaceLogClauseTest.CLAUSE

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.scope_path = Path(temp.name) / "scope.json"

    def exclusions(self, *clusters: dict) -> Exclusions:
        self.scope_path.write_text(json.dumps(scope(*clusters)), encoding="utf-8")
        return Exclusions(path=lambda: str(self.scope_path), holds=Holds(path=lambda: ""))

    def rewrite(self, text, exclusions="none excluded", namespaces=NAMESPACES):
        if exclusions == "none excluded":
            exclusions = self.exclusions()
        return cluster_metadata_scope.filter_without_namespace_logs(text, exclusions, namespaces)

    def test_a_filter_gets_the_namespace_clause_when_no_cluster_is_excluded(self):
        self.assertEqual(f"(\nseverity>=ERROR\n) AND {self.CLAUSE}", self.rewrite("severity>=ERROR"))

    def test_a_caller_with_no_exclusions_gets_the_namespace_clause_too(self):
        self.assertEqual(f"(\nseverity>=ERROR\n) AND {self.CLAUSE}", self.rewrite("severity>=ERROR", exclusions=None))

    def test_the_two_clauses_go_on_as_one_clause_when_a_cluster_is_excluded(self):
        self.assertEqual(
            f"(\nseverity>=ERROR\n) AND {EXCLUDED_CLAUSE} AND {self.CLAUSE}",
            self.rewrite("severity>=ERROR", exclusions=self.exclusions(EXCLUDED)),
        )

    def test_an_empty_filter_becomes_the_clause(self):
        for text in ("", "   ", "\n"):
            with self.subTest(filter=text):
                self.assertEqual(self.CLAUSE, self.rewrite(text))
                self.assertEqual(
                    f"{EXCLUDED_CLAUSE} AND {self.CLAUSE}", self.rewrite(text, exclusions=self.exclusions(EXCLUDED))
                )

    def test_filters_that_name_the_namespaces_can_not_shed_the_clause(self):
        # None is parsed: the clause is ANDed onto the whole filter.
        for text in (
            'resource.labels.namespace_name="kubeagents-system"',
            'resource.labels.namespace_name=~"^kubeagents-.*"',
            'severity>=ERROR OR resource.labels.namespace_name="kubeagents-profiles"',
            'NOT NOT resource.labels.namespace_name="kubeagents-system"',
            '(resource.type="k8s_container") OR (severity="INFO")',
            'jsonPayload.message="a \\" quote" OR resource.labels.namespace_name="kubeagents-system"',
        ):
            with self.subTest(filter=text):
                self.assertEqual(f"(\n{text}\n) AND {self.CLAUSE}", self.rewrite(text))

    def test_filters_that_could_swallow_the_clause_are_refused(self):
        # With no cluster excluded, and with one: the check does not depend on an exclusion.
        # Each leg writes the scope file for itself: the two share one path.
        for name, excluded in (("none excluded", ()), ("one excluded", (EXCLUDED,))):
            for text in (
                'jsonPayload.message="unterminated',
                'severity>=ERROR) OR (resource.labels.namespace_name="kubeagents-system"',
                '(severity>=ERROR',
                "resource.labels.namespace_name='kubeagents-system'",
                'jsonPayload.message="ends in an escape\\"',
                'severity>=ERROR -- the rest is a comment',
                'resource.type:* -- (\nresource.type:* ) --',
            ):
                with self.subTest(install=name, filter=text):
                    with self.assertRaises(cluster_metadata_scope.WithheldLogs) as caught:
                        self.rewrite(text, exclusions=self.exclusions(*excluded))
                    self.assertEqual(cluster_metadata_scope.WITHHELD_FILTER, str(caught.exception))

    def test_each_filter_is_refused_when_the_namespaces_are_not_known(self):
        for namespaces in (None, frozenset()):
            for text in ("severity>=ERROR", ""):
                with self.subTest(namespaces=namespaces, filter=text):
                    with self.assertRaises(cluster_metadata_scope.WithheldLogs) as caught:
                        self.rewrite(text, namespaces=namespaces)
                    self.assertEqual(cluster_metadata_scope.WITHHELD_NAMESPACES_UNKNOWN, str(caught.exception))

    def test_a_scope_file_that_can_not_be_read_refuses_the_read(self):
        self.scope_path.write_text("{not json", encoding="utf-8")
        exclusions = Exclusions(path=lambda: str(self.scope_path), holds=Holds(path=lambda: ""))
        with self.assertRaises(ExcludedCluster) as caught:
            self.rewrite("severity>=ERROR", exclusions=exclusions)
        self.assertEqual(RULE_EXCLUDE_UNREADABLE, caught.exception.rule)

    def test_the_other_filter_function_is_as_it_was(self):
        # filter_with_exclusion is each other caller's: no clause and no check when nothing is excluded.
        text = "resource.labels.namespace_name='kubeagents-system'"
        self.assertEqual(text, cluster_metadata_scope.filter_with_exclusion(text, self.exclusions()))


if __name__ == "__main__":
    unittest.main()


class UnfilteredComputeReadsAreNamedTest(unittest.TestCase):
    """Every Compute read on the command list is filtered, refused, named on the
    security page as unfiltered, or names nothing of a cluster.

    The page tells an operator which reads still name an excluded cluster or
    its nodes; a read added to the command list fails here until it is placed.
    """

    PAGE = Path(__file__).resolve().parents[3] / "docs/site/src/content/docs/reference/security-and-iam.md"
    # Unfiltered, and named on the page: the words the page names each by.
    ON_THE_PAGE = {
        ("compute", "addresses", "describe"): "`compute addresses list` and `describe`",
        ("compute", "addresses", "list"): "`compute addresses list`",
        ("compute", "backend-services", "list"): "`compute backend-services list`",
        ("compute", "disks", "describe"): "boot disk",
        ("compute", "firewall-rules", "describe"): "`compute firewall-rules list` and `describe`",
        ("compute", "firewall-rules", "list"): "`compute firewall-rules list`",
        ("compute", "forwarding-rules", "describe"): "`compute forwarding-rules list` and `describe`",
        ("compute", "forwarding-rules", "list"): "`compute forwarding-rules list`",
        ("compute", "instance-groups", "managed", "describe"): "instance group by numeric id",
        ("compute", "instance-groups", "managed", "list-instances"): "`compute instance-groups managed list-instances`",
        ("compute", "instance-templates", "list"): "`compute instance-templates list`",
        ("compute", "instances", "describe"): "a describe of one of its nodes",
        ("compute", "networks", "subnets", "describe"): "`compute networks subnets list`, `describe`",
        ("compute", "networks", "subnets", "list"): "`compute networks subnets list`",
        ("compute", "networks", "subnets", "list-usable"): "and `list-usable`",
        ("compute", "routers", "get-nat-mapping-info"): "`compute routers get-nat-mapping-info`",
        ("compute", "routers", "get-status"): "and `get-status`",
        ("compute", "snapshots", "describe"): "`compute snapshots describe`",
        ("compute", "sole-tenancy", "node-groups", "list"): "`compute sole-tenancy node-groups list`",
        ("compute", "target-pools", "list"): "`compute target-pools list`",
    }
    # Reads whose answer carries no cluster or node name.
    NAMES_NOTHING = {
        ("compute", "machine-types", "list"),
        ("compute", "networks", "describe"),
        ("compute", "networks", "list"),
        ("compute", "project-info", "describe"),
        ("compute", "regions", "describe"),
        ("compute", "regions", "list"),
        ("compute", "reservations", "describe"),
        ("compute", "reservations", "list"),
        ("compute", "routers", "describe"),
        ("compute", "routers", "list"),
        ("compute", "security-policies", "list"),
        ("compute", "shared-vpc", "list-associated-resources"),
    }

    def test_each_compute_read_is_placed(self):
        import command_policy

        scope = cluster_metadata_scope
        handled = set(scope.NODE_LISTINGS) | {
            scope.SERIAL_PORT_READ,
            scope.DISKS_LIST,
            scope.SNAPSHOTS_LIST,
            scope.SOLE_TENANT_NODES_LIST,
        }
        reads = {c for c in command_policy.GCLOUD_READ_COMMANDS if c[:1] == ("compute",)}
        unplaced = sorted(reads - handled - set(self.ON_THE_PAGE) - self.NAMES_NOTHING)
        self.assertEqual([], unplaced, "place each new Compute read: filter it, or name it on the security page")
        self.assertEqual(set(), (set(self.ON_THE_PAGE) | self.NAMES_NOTHING) - reads, "a placed read left the command list")

    def test_the_page_names_each_unfiltered_read(self):
        # The two bullets that name the unfiltered reads.
        bullet = " ".join(
            line for line in self.PAGE.read_text(encoding="utf-8").splitlines()
            if line.lstrip().startswith(("- These reads on the command list stay unfiltered", "- These stay unfiltered too"))
        )
        for read, words in self.ON_THE_PAGE.items():
            with self.subTest(read=" ".join(read)):
                self.assertIn(words, bullet)
