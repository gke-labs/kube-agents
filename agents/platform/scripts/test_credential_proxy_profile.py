"""The broker's profile role (#3889): task credentials, binding and confinement.

A profile worker's kubectl and gcloud reach the shared broker with a projected
ServiceAccount token (the profile audience) and the dispatcher's task
credential in X-Kube-Agents-Task-Credential. These tests hold the broker to:
the credential is verified and bound to the attested pod, UID, profile and
tier; without one only local-only commands run; with one every call is held
to its target cluster and project.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import http.client
import inspect
import json
import logging
import os
import re
import select
import shutil
import socket
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import command_policy
import credential_proxy
import instance_metadata
import no_live_kubectl
import task_confinement
import task_credential
import tier_permissions
import vcs_broker
from credential_proxy import CredentialProxyHandler, Policy
from credential_proxy_client import ClusterTarget
from task_confinement import ConfinementRefusal, confine
from test_task_credential import resigned


def setUpModule():
    # No test here reaches a cluster: a read of the state ConfigMap that a test
    # leaves unstubbed is unreadable, and any other kubectl found on PATH fails
    # the module.
    global _NO_KUBECTL
    _NO_KUBECTL = no_live_kubectl.install()


def tearDownModule():
    _NO_KUBECTL.uninstall()


FIXTURES = Path(__file__).resolve().parents[3] / "a2a" / "taskcred" / "testdata" / "credential_proxy_fixtures.json"
DOC = json.loads(FIXTURES.read_text(encoding="utf-8"))
CASES = {case["name"]: case for case in DOC["cases"]}
VALID = CASES["valid"]

TARGET = ClusterTarget(project="proj-a", location="us-central1", cluster="cluster-a")
CONTEXT = TARGET.context_name
OTHER_CONTEXT = "gke_proj-b_us-central1_cluster-b"
PROFILE_SA = "system:serviceaccount:kubeagents-profiles:agentprofile-auditor-read"
POD = "auditor-read-x7k2p"
POD_UID = "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"


class KubectlConfinementTest(unittest.TestCase):
    """Every way kubectl names a cluster resolves to the target or is refused."""

    def refused(self, argv, kubeconfig_context=None, target=TARGET):
        with self.assertRaises(ConfinementRefusal) as caught:
            confine(argv, kubeconfig_context, target)
        return str(caught.exception)

    def test_naming_no_cluster_gets_the_target_not_the_host(self):
        confined = confine(["kubectl", "get", "pods"], None, TARGET)
        self.assertEqual(CONTEXT, confined.kubeconfig_context)
        self.assertEqual(["kubectl", "get", "pods", f"--context={CONTEXT}"], confined.argv)
        self.assertFalse(confined.isolated)

    def test_the_context_is_named_on_every_call(self):
        # Unconditional: whatever the kubeconfig's current-context says,
        # kubectl selects the target's entry.
        for argv, context in (
            (["kubectl", "get", "pods"], CONTEXT),
            (["kubectl", f"--kubeconfig={CONTEXT}", "get", "pods"], None),
        ):
            with self.subTest(argv=argv):
                confined = confine(argv, context, TARGET)
                self.assertIn(f"--context={CONTEXT}", confined.argv)
        given = ["kubectl", "get", "pods", f"--context={CONTEXT}"]
        self.assertEqual(given, confine(given, None, TARGET).argv)

    def test_the_target_named_every_way_passes(self):
        for argv, context in (
            (["kubectl", "get", "pods", f"--context={CONTEXT}"], None),
            (["kubectl", "--context", CONTEXT, "get", "pods"], None),
            (["kubectl", "get", "pods"], CONTEXT),
            (["kubectl", f"--kubeconfig={CONTEXT}", "get", "pods"], None),
        ):
            with self.subTest(argv=argv, context=context):
                confine(argv, context, TARGET)

    def test_a_kubeconfig_flag_resolves_to_the_target(self):
        # Checked equal to the target and dropped: the broker runs the
        # target's kubeconfig from the structure, with no flag to reroute.
        confined = confine(["kubectl", f"--kubeconfig={CONTEXT}", "get", "pods"], None, TARGET)
        self.assertEqual(CONTEXT, confined.kubeconfig_context)
        self.assertEqual(["kubectl", "get", "pods", f"--context={CONTEXT}"], confined.argv)

    def test_another_context_flag_is_refused(self):
        self.assertIn("--context", self.refused(["kubectl", "get", "pods", f"--context={OTHER_CONTEXT}"]))
        self.refused(["kubectl", "--context", OTHER_CONTEXT, "get", "pods"])
        # kubectl reads the last; every one is checked, so a target first does
        # not cover another after it.
        self.refused(["kubectl", f"--context={CONTEXT}", "get", "pods", f"--context={OTHER_CONTEXT}"])
        self.refused(["kubectl", "get", "pods", "--context="])

    def test_another_kubeconfig_flag_is_refused(self):
        self.assertIn("--kubeconfig", self.refused(["kubectl", f"--kubeconfig={OTHER_CONTEXT}", "get", "pods"]))
        self.refused(["kubectl", "--kubeconfig", "/etc/credential-proxy/kubeconfig", "get", "pods"])
        self.refused(["kubectl", f"--kubeconfig={CONTEXT}", f"--kubeconfig={OTHER_CONTEXT}", "get", "pods"])

    def test_another_kubeconfig_context_is_refused(self):
        self.assertIn("context", self.refused(["kubectl", "get", "pods"], kubeconfig_context=OTHER_CONTEXT))

    # Refused by name, for the redirect itself: the message is the explicit
    # check's, not the unlisted-flag fallback's, so the explicit check is what
    # these pin (the allowlist stands behind it on its own test).
    REDIRECT = "is refused for a profile task: the cluster and the credential are the task's"

    def redirect_refused(self, argv, flag):
        message = self.refused(argv)
        self.assertIn(flag, message)
        self.assertIn(self.REDIRECT, message)

    def test_the_cluster_flag_is_refused(self):
        self.redirect_refused(["kubectl", "get", "pods", "--cluster=gke_proj-b"], "--cluster")

    def test_the_server_flag_is_refused(self):
        self.redirect_refused(["kubectl", "get", "pods", "--server", "https://10.0.0.1"], "--server")
        self.redirect_refused(["kubectl", "get", "pods", "--proxy-url", "http://10.0.0.1:8080"], "--proxy-url")
        self.redirect_refused(["kubectl", "get", "pods", "-s", "https://10.0.0.1"], "-s")
        self.redirect_refused(["kubectl", "get", "pods", "-As", "https://10.0.0.1"], "-s")

    def test_the_user_flag_is_refused(self):
        self.redirect_refused(["kubectl", "get", "pods", "--user=admin"], "--user")

    def test_insecure_skip_tls_verify_is_refused(self):
        self.redirect_refused(["kubectl", "get", "pods", "--insecure-skip-tls-verify"], "--insecure-skip-tls-verify")

    def test_the_other_credential_flags_are_refused(self):
        for flag in ("--token=x", "--as=admin", "--certificate-authority=/x", "--client-key=/x"):
            with self.subTest(flag=flag):
                self.redirect_refused(["kubectl", "get", "pods", flag], flag.split("=")[0])

    def test_an_unlisted_flag_is_refused(self):
        self.refused(["kubectl", "get", "pods", "--subresource", "status"])

    def test_a_raw_collection_read_passes_the_flag_table(self):
        # The value is command_policy's to judge (`kubernetes.raw-path`); the
        # flag table admits the flag so a profile task can page a large kind.
        confine(["kubectl", "get", "--raw", "/api/v1/pods?limit=500"], None, TARGET)

    def test_a_raw_endpoint_read_is_refused_in_every_spelling(self):
        # The rule's exact endpoints (`/metrics`) are the shell role's. The
        # confinement decodes the path as the rule does, so an encoded
        # spelling is the same path, and the query does not hide it.
        for argv in (
            ["kubectl", "get", "--raw", "/metrics"],
            ["kubectl", "get", "--raw=/metrics"],
            ["kubectl", "get", "--raw", "/%6detrics"],
            ["kubectl", "get", "--raw=/%6Detrics"],
            ["kubectl", "get", "--raw", "/metrics?watch=true"],
        ):
            with self.subTest(argv=argv):
                self.assertIn("/metrics", self.refused(argv))

    def test_a_flag_after_double_dash_is_the_remote_commands(self):
        # After `--` the words are the command kubectl exec runs in the pod.
        confine(["kubectl", "exec", "pod/x", "--", "tool", f"--context={OTHER_CONTEXT}"], None, TARGET)


class GcloudConfinementTest(unittest.TestCase):
    """--project, locations, identity and project-less reads."""

    def refused(self, argv, target=TARGET):
        with self.assertRaises(ConfinementRefusal) as caught:
            confine(argv, None, target)
        return str(caught.exception)

    def test_a_refusal_for_another_target_carries_its_flag(self):
        # The broker's confinement counter labels a refusal by this field
        # (#11217); each value is one of CONFINEMENT_FLAGS, never the value.
        for argv, flag in (
            (["gcloud", "container", "clusters", "list", "--project=proj-b"], "--project"),
            (["gcloud", "container", "clusters", "list", "--billing-project=proj-b"], "--billing-project"),
            (["gcloud", "container", "node-pools", "list", "--cluster=cluster-b"], "--cluster"),
            (["gcloud", "compute", "instances", "list", "--zones=us-east1-b,us-east1-c"], "--zones"),
            (["gcloud", "asset", "search-all-resources", "--scope=projects/proj-b"], "--scope"),
            (["gcloud", "container", "clusters", "describe", "cluster-a", "--region=us-east1"], "--region"),
            (["gcloud", "container", "clusters", "describe", "cluster-a", "-z", "us-east1-b"], "-z"),
            (["gcloud", "container", "fleet", "rollouts", "list", "--location=us-east1"], "--location"),
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(ConfinementRefusal) as caught:
                    confine(argv, None, TARGET)
                self.assertEqual(flag, caught.exception.flag)
                self.assertIn(flag, task_confinement.CONFINEMENT_FLAGS)

    def test_a_refusal_that_is_not_about_another_target_carries_no_flag(self):
        for argv in (
            ["gcloud", "config", "set", "project", "other"],
            ["gcloud", "container", "clusters", "list", "--flags-file=/tmp/x"],
            ["gcloud", "container", "clusters", "describe", "projects/proj-b/locations/us-central1/clusters/c"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(ConfinementRefusal) as caught:
                    confine(argv, None, TARGET)
                self.assertIsNone(caught.exception.flag)

    def test_a_missing_project_is_the_targets(self):
        confined = confine(["gcloud", "compute", "instances", "list"], None, TARGET)
        self.assertEqual(["gcloud", "compute", "instances", "list", "--project=proj-a"], confined.argv)
        self.assertIsNone(confined.kubeconfig_context)

    def test_the_target_project_is_kept_as_given(self):
        for argv in (
            ["gcloud", "compute", "instances", "list", "--project=proj-a"],
            ["gcloud", "--project", "proj-a", "compute", "instances", "list"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(
                    ["gcloud", "compute", "instances", "list", "--project=proj-a"], confine(argv, None, TARGET).argv
                )

    def test_a_gke_call_gets_the_target_location_and_cluster(self):
        # Unconditional: gcloud would otherwise take them from compute/region,
        # compute/zone and container/cluster.
        for argv, want in (
            (["gcloud", "container", "clusters", "list"],
             ["gcloud", "container", "clusters", "list", "--project=proj-a", "--location=us-central1"]),
            (["gcloud", "container", "node-pools", "list"],
             ["gcloud", "container", "node-pools", "list", "--project=proj-a", "--location=us-central1", "--cluster=cluster-a"]),
            (["gcloud", "container", "operations", "list", "--location=us-central1"],
             ["gcloud", "container", "operations", "list", "--project=proj-a", "--location=us-central1"]),
            (["gcloud", "container", "clusters", "describe", "cluster-a"],
             ["gcloud", "container", "clusters", "describe", "--project=proj-a", "--location=us-central1", "cluster-a"]),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(want, confine(argv, None, TARGET).argv)

    def test_another_project_is_refused(self):
        self.assertIn("--project", self.refused(["gcloud", "container", "clusters", "list", "--project=proj-b"]))
        self.refused(["gcloud", "--project", "proj-b", "container", "clusters", "list"])
        self.refused(["gcloud", "container", "clusters", "list", "--project=proj-a", "--project=proj-b"])
        self.refused(["gcloud", "logging", "read", "x", "--billing-project=proj-b"])

    def test_impersonation_is_refused(self):
        self.assertIn(
            "--impersonate-service-account",
            self.refused(["gcloud", "container", "clusters", "list", "--impersonate-service-account=sa@proj-a.iam.gserviceaccount.com"]),
        )

    def test_another_account_is_refused(self):
        self.assertIn("--account", self.refused(["gcloud", "container", "clusters", "list", "--account", "someone@example.com"]))

    def test_the_other_identity_flags_are_refused(self):
        for flag in ("--configuration=other", "--access-token-file=/x", "--flags-file=/x.yaml"):
            with self.subTest(flag=flag):
                self.refused(["gcloud", "container", "clusters", "list", flag])

    def test_another_location_or_cluster_is_refused(self):
        self.assertIn("--location", self.refused(["gcloud", "container", "node-pools", "list", "--cluster=cluster-a", "--location=europe-west1"]))
        self.assertIn("--zone", self.refused(["gcloud", "container", "operations", "list", "--zone", "us-central1-a"]))
        self.refused(["gcloud", "container", "operations", "list", "--region=europe-west1"])
        self.assertIn("--cluster", self.refused(["gcloud", "container", "node-pools", "list", "--cluster=cluster-b", "--location=us-central1"]))
        confine(["gcloud", "container", "node-pools", "list", "--cluster=cluster-a", "--location=us-central1"], None, TARGET)

    def test_capacity_advice_may_name_a_zonal_clusters_region(self):
        zonal = ClusterTarget(project="proj-a", location="us-central1-a", cluster="cluster-z")
        for verb in ("capacity-history", "capacity", "calendar-mode"):
            with self.subTest(verb=verb):
                confine(["gcloud", "beta", "compute", "advice", verb, "--region=us-central1"], None, zonal)
                # Another region, a sibling zone, and another region's zone stay refused.
                self.assertIn("or its region, us-central1",
                              self.refused(["gcloud", "beta", "compute", "advice", verb, "--region=us-east1"], zonal))
                self.refused(["gcloud", "beta", "compute", "advice", verb, "--zone=us-central1-b"], zonal)
                self.refused(["gcloud", "beta", "compute", "advice", verb, "--region=us-east1-b"], zonal)
        # A regional cluster's advice names its own region, as before, and no zone.
        confine(["gcloud", "beta", "compute", "advice", "capacity-history", "--region=us-central1"], None, TARGET)
        self.refused(["gcloud", "beta", "compute", "advice", "capacity-history", "--zone=us-central1-a"])

    def test_the_recommender_may_name_a_zone_of_a_regional_clusters_region(self):
        base = ["gcloud", "recommender", "recommendations", "list", "--recommender=google.compute.instance.IdleResourceRecommender"]
        confine([*base, "--location=us-central1-a"], None, TARGET)
        confine([*base, "--location=us-central1-f"], None, TARGET)
        confine([*base, "--location=us-central1"], None, TARGET)
        self.assertIn("or a zone of it", self.refused([*base, "--location=us-east1-b"]))
        self.refused([*base, "--location=us-central10-a"])
        self.refused([*base, "--location=global"])
        # Region to zone only: a zonal cluster's task can't name its region.
        zonal = ClusterTarget(project="proj-a", location="us-central1-a", cluster="cluster-z")
        confine([*base, "--location=us-central1-a"], None, zonal)
        self.refused([*base, "--location=us-central1"], zonal)
        self.refused([*base, "--location=us-central1-b"], zonal)
        # The insights read keeps exact equality.
        self.refused(["gcloud", "recommender", "insights", "list", "--insight-type=x", "--location=us-central1-a"])

    FLEET_ROLLOUT_READS = (
        ["gcloud", "container", "fleet", "rollouts", "list"],
        ["gcloud", "container", "fleet", "rolloutsequences", "list"],
        ["gcloud", "container", "fleet", "rolloutsequences", "describe", "seeded-train"],
    )

    def test_a_fleet_rollout_reads_location_refusal_names_global(self):
        # #11180: these reads take --location=global, so their refusal says so; the message is what
        # tells the model which value to retry with, so it is pinned whole.
        for base in self.FLEET_ROLLOUT_READS:
            with self.subTest(argv=base):
                self.assertEqual(
                    "--location must be this task's location, us-central1 or global",
                    self.refused([*base, "--location=us-east1"]),
                )
                confine([*base, "--location=global"], None, TARGET)

    def test_no_other_location_refusal_names_global(self):
        # Neither --zone/--region on a fleet read nor --location on another read may name global,
        # so neither refusal offers it.
        for argv in (
            [*self.FLEET_ROLLOUT_READS[0], "--zone=us-east1-b"],
            [*self.FLEET_ROLLOUT_READS[0], "--region=us-east1"],
            [*self.FLEET_ROLLOUT_READS[0], "--zone=global"],
            ["gcloud", "container", "operations", "list", "--location=us-east1"],
            ["gcloud", "container", "operations", "list", "--location=global"],
            ["gcloud", "beta", "compute", "advice", "capacity-history", "--region=us-east1"],
        ):
            with self.subTest(argv=argv):
                message = self.refused(argv)
                self.assertIn("must be this task's location, us-central1", message)
                self.assertNotIn("global", message)

    def test_the_fleet_rollout_reads_take_no_containment_hint(self):
        # The global hint is appended after _contained_hint; a fleet read in a containment set would
        # give "..., its region, X or global" unseen, so the sets are held apart.
        for command in task_confinement.GCLOUD_GLOBAL_LOCATION_COMMANDS:
            with self.subTest(command=command):
                self.assertNotIn(command, task_confinement.GCLOUD_REGION_OF_ZONE_COMMANDS)
                self.assertNotIn(command, task_confinement.GCLOUD_ZONE_OF_REGION_COMMANDS)

    def test_containment_reaches_no_other_read(self):
        for argv in (
            ["gcloud", "compute", "instances", "list", "--zone=us-central1-a"],
            ["gcloud", "compute", "disks", "list", "--zone=us-central1-b"],
            ["gcloud", "container", "operations", "list", "--location=us-central1-a"],
            ["gcloud", "compute", "machine-types", "list", "--zone=us-central1-c"],
        ):
            with self.subTest(argv=argv):
                self.refused(argv)

    def test_containment_needs_the_public_location_forms(self):
        odd = ClusterTarget(project="proj-a", location="u-central-a", cluster="cluster-o")
        base = ["gcloud", "recommender", "recommendations", "list", "--recommender=r"]
        confine([*base, "--location=u-central-a"], None, odd)
        self.refused([*base, "--location=u-central-a-b"], odd)
        self.refused(["gcloud", "beta", "compute", "advice", "capacity-history", "--region=u-central"], odd)
        self.refused([*base, "--location=US-CENTRAL1-A"])
        self.refused([*base, "--location=us-central1-a "])
        self.refused([*base, "--location=regions/us-central1-a"])
        # A zone is its region and one letter.
        self.refused([*base, "--location=us-central1-ab"])
        self.refused([*base, "--location=us-central1-a-b"])

    def test_a_region_positional_is_the_clusters_region(self):
        confine(["gcloud", "compute", "regions", "describe", "us-central1", "--format=json(quotas)"], None, TARGET)
        zonal = ClusterTarget(project="proj-a", location="us-central1-a", cluster="cluster-z")
        confine(["gcloud", "compute", "regions", "describe", "us-central1"], None, zonal)
        for region in ("us-east1", "us-central1-a", "https://compute.googleapis.com/compute/v1/projects/proj-a/regions/us-east1",
                       "projects/proj-a/regions/us-central1", "US-CENTRAL1"):
            with self.subTest(region=region):
                self.assertIn("reaches only its own region", self.refused(["gcloud", "compute", "regions", "describe", region]))
        odd = ClusterTarget(project="proj-a", location="u-central-a", cluster="cluster-o")
        self.refused(["gcloud", "compute", "regions", "describe", "u-central-a"], odd)
        # A project task names any region of its project, as before.
        project = task_confinement.project_target_from_claims("proj-a")
        confine(["gcloud", "compute", "regions", "describe", "us-east1"], None, project)

    def test_a_location_in_a_resource_path_is_held_as_a_flag_is(self):
        zonal = ClusterTarget(project="proj-a", location="us-central1-a", cluster="cluster-z")
        own = "https://compute.googleapis.com/compute/v1/projects/proj-a/zones/us-central1-a/instances/vm1"
        confine(["gcloud", "compute", "instances", "describe", own], None, zonal)
        for argv in (
            ["gcloud", "compute", "instances", "describe",
             "https://compute.googleapis.com/compute/v1/projects/proj-a/zones/us-east1-b/instances/vm1"],
            ["gcloud", "compute", "instances", "get-serial-port-output", "projects/proj-a/zones/us-east1-b/instances/vm1"],
            ["gcloud", "compute", "disks", "describe", "zones/us-central1-b/disks/d1"],
            ["gcloud", "compute", "addresses", "describe", "projects/proj-a/regions/us-east1/addresses/a1"],
        ):
            with self.subTest(argv=argv):
                self.assertIn("names a location in a resource path", self.refused(argv, zonal))
        # A regional target holds a zone in a path to itself, as it does a --zone flag.
        self.refused(["gcloud", "compute", "instances", "describe", "zones/us-central1-a/instances/vm1"])
        # The recommender's containment holds in a path as in its flag.
        confine(["gcloud", "recommender", "recommendations", "list", "--recommender=r", "--location=us-central1-a",
                 "--filter=zones/us-central1-b"], None, TARGET)
        self.refused(["gcloud", "recommender", "recommendations", "list", "--recommender=r", "--location=us-central1-a",
                      "--filter=zones/us-east1-b"])
        # A project task names any location of its project, as before.
        project = task_confinement.project_target_from_claims("proj-a")
        confine(["gcloud", "compute", "instances", "get-serial-port-output", "projects/proj-a/zones/us-east1-b/instances/vm1"],
                None, project)

    def test_the_capacity_location_policy_names_zones_of_the_clusters_region(self):
        zonal = ClusterTarget(project="proj-a", location="us-central1-a", cluster="cluster-z")
        base = ["gcloud", "beta", "compute", "advice", "calendar-mode", "--region=us-central1"]
        confine([*base, "--location-policy=us-central1-a=ALLOW,us-central1-b=DENY"], None, zonal)
        confine([*base, "--location-policy=us-central1-f=ALLOW"], None, TARGET)
        for policy in ("us-east1-b=ALLOW", "us-central1-a=ALLOW,us-east1-b=ALLOW", "us-central1=ALLOW", "=ALLOW"):
            with self.subTest(policy=policy):
                self.assertIn("--location-policy names zone", self.refused([*base, f"--location-policy={policy}"], zonal))

    def test_the_plural_location_flags_are_refused_for_a_cluster_task(self):
        for argv in (
            ["gcloud", "compute", "machine-types", "list", "--zones=us-central1-a"],
            ["gcloud", "compute", "machine-types", "list", "--zones", "us-central1-a,us-central1-b"],
            ["gcloud", "compute", "routers", "list", "--regions=us-central1"],
            ["gcloud", "compute", "instances", "list", "--zones=us-central1-a"],
        ):
            with self.subTest(argv=argv):
                self.assertIn("names several locations", self.refused(argv))
        project = task_confinement.project_target_from_claims("proj-a")
        confine(["gcloud", "compute", "machine-types", "list", "--zones=us-central1-a"], None, project)

    def test_project_less_reads_are_refused(self):
        for argv in (
            ["gcloud", "projects", "list"],
            ["gcloud", "beta", "projects", "list"],
            ["gcloud", "projects", "search", "--query=x"],
            ["gcloud", "organizations", "list"],
            ["gcloud", "resource-manager", "folders", "list"],
            ["gcloud", "billing", "accounts", "list"],
            ["gcloud", "asset", "search-all-resources", "--scope=organizations/123"],
            ["gcloud", "asset", "search-all-resources"],
            ["gcloud", "asset", "search-all-iam-policies", "--scope=folders/9"],
            ["gcloud", "logging", "read", "x", "--organization=123"],
            ["gcloud", "storage", "ls", "gs://some-bucket"],
            ["gcloud", "auth", "print-access-token"],
            ["gcloud", "config", "set", "project", "proj-b"],
            ["gcloud", "info"],
        ):
            with self.subTest(argv=argv):
                self.refused(argv)

    def test_a_quota_consumer_above_a_project_is_refused_as_such(self):
        # Refused by the flag, ahead of the allowlist, so a verb that takes
        # --consumer added to the confined table later can't reach a folder
        # or organization through it.
        for verb in (["alpha", "services", "quota", "list", "--service=compute.googleapis.com"],
                     ["container", "clusters", "list"]):
            for consumer in (["--consumer=folders/9"], ["--consumer", "organizations/123"], ["--consumer="],
                             ["--consumer=projects/proj-a/../folders/9"]):
                argv = ["gcloud", *verb, *consumer]
                with self.subTest(argv=argv):
                    self.assertIn("--consumer must name a project", self.refused(argv))
        # Ahead of the command words, too.
        self.assertIn("--consumer must name a project",
                      self.refused(["gcloud", "--consumer=folders/9", "alpha", "services", "quota", "list",
                                    "--service=compute.googleapis.com"]))

    QUOTA = ["gcloud", "alpha", "services", "quota", "list", "--service=compute.googleapis.com"]
    QUOTA_RAN = ["gcloud", "alpha", "services", "quota", "list", "--project=proj-a", "--service=compute.googleapis.com"]

    def test_the_quota_read_of_the_targets_project_runs_with_the_target_project(self):
        # The stockout skill's per-family CPU limit read. It names the project
        # by its consumer, and gets the target's --project like every call.
        for argv, want in (
            ([*self.QUOTA, "--consumer=projects/proj-a"], [*self.QUOTA_RAN, "--consumer=projects/proj-a"]),
            ([*self.QUOTA, "--consumer", "projects/proj-a"], [*self.QUOTA_RAN, "--consumer=projects/proj-a"]),
            (["gcloud", "--project", "proj-a", *self.QUOTA[1:], "--consumer=projects/proj-a"],
             [*self.QUOTA_RAN, "--consumer=projects/proj-a"]),
            ([*self.QUOTA, "--consumer=projects/proj-a", "--flatten=consumerQuotaLimits[].quotaBuckets[]",
              "--format=json"],
             [*self.QUOTA_RAN, "--consumer=projects/proj-a", "--flatten=consumerQuotaLimits[].quotaBuckets[]",
              "--format=json"]),
        ):
            with self.subTest(argv=argv):
                confined = confine(argv, None, TARGET)
                self.assertEqual(want, confined.argv)
                self.assertFalse(confined.isolated)

    def test_the_quota_read_needs_exactly_one_consumer(self):
        # Without one, nothing this side reads names the project whose quotas
        # come back; --project does not. Two are refused even when both are
        # the task's: the read names one project.
        for argv in (
            self.QUOTA,
            [*self.QUOTA, "--project=proj-a"],
            [*self.QUOTA, "--consumer=projects/proj-a", "--consumer=projects/proj-a"],
            [*self.QUOTA, "--consumer=projects/proj-b", "--consumer=projects/proj-a"],
            [*self.QUOTA, "--consumer=projects/proj-a", "--consumer", "projects/proj-b"],
        ):
            with self.subTest(argv=argv):
                self.assertIn("needs exactly one --consumer=projects/proj-a", self.refused(argv))

    def test_a_dangling_empty_or_above_a_project_consumer_is_refused(self):
        for argv, message in (
            ([*self.QUOTA, "--consumer"], "--consumer needs a value"),
            ([*self.QUOTA, "--consumer", ""], "--consumer must name a project"),
            ([*self.QUOTA, "--consumer=projects/proj-a", "--consumer=folders/9"], "--consumer must name a project"),
            ([*self.QUOTA, "--consumer=proj-a"], "--consumer must name a project"),
        ):
            with self.subTest(argv=argv):
                self.assertIn(message, self.refused(argv))

    def test_the_quota_read_of_another_project_is_refused(self):
        for argv in (
            [*self.QUOTA, "--consumer=projects/proj-b"],
            [*self.QUOTA, "--consumer", "projects/proj-b"],
            # Ahead of the command words.
            ["gcloud", "--consumer=projects/proj-b", *self.QUOTA[1:]],
            # A project number is refused, not resolved.
            [*self.QUOTA, "--consumer=projects/123456789012"],
            [*self.QUOTA, "--consumer", "projects/123456789012"],
            # The placeholder the read-only policy's hint gives.
            [*self.QUOTA, "--consumer=projects/<project>"],
            # A scan for `projects/<id>` inside the value reads the task's
            # project in each of these; the whole value is compared.
            [*self.QUOTA, "--consumer=projects/proj-a,proj-b"],
            [*self.QUOTA, "--consumer=projects/proj-a proj-b"],
        ):
            with self.subTest(argv=argv):
                self.assertIn("--consumer must be this task's project, projects/proj-a", self.refused(argv))
        for argv, message in (
            ([*self.QUOTA, "--consumer=projects/proj-a", "--project=proj-b"], "--project must be"),
            ([*self.QUOTA, "--consumer=projects/proj-a", "--billing-project=proj-b"], "--billing-project must be"),
        ):
            with self.subTest(argv=argv):
                self.assertIn(message, self.refused(argv))

    def test_the_quota_read_needs_exactly_one_compute_service(self):
        read = ["gcloud", "alpha", "services", "quota", "list", "--consumer=projects/proj-a"]
        for argv in (
            read,
            [*read, "--service=iam.googleapis.com"],
            [*read, "--service", "container.googleapis.com"],
            [*read, "--service="],
            [*read, "--service=compute.googleapis.com", "--service=iam.googleapis.com"],
            [*read, "--service=compute.googleapis.com", "--service=compute.googleapis.com"],
        ):
            with self.subTest(argv=argv):
                self.assertIn("needs exactly one --service from {compute.googleapis.com}", self.refused(argv))

    def test_the_quota_read_stays_held_when_the_read_only_policy_is_widened(self):
        # The consumer pattern and the service list confinement holds are its
        # own: widening the policy's for the shell widens no profile task.
        widened = frozenset({"compute.googleapis.com", "iam.googleapis.com"})
        with mock.patch.object(command_policy, "QUOTA_PROJECT_CONSUMER_RE", re.compile(r".*")), \
                mock.patch.object(command_policy, "QUOTA_LIST_ALLOWED_SERVICES", widened):
            for argv in (
                [*self.QUOTA, "--consumer=folders/9"],
                [*self.QUOTA, "--consumer=proj-b"],
                [*self.QUOTA, "--consumer=projects/proj-a,proj-b"],
                ["gcloud", "alpha", "services", "quota", "list", "--service=iam.googleapis.com",
                 "--consumer=projects/proj-a"],
            ):
                with self.subTest(argv=argv):
                    self.refused(argv)

    def test_a_consumer_on_another_command_is_refused(self):
        self.assertIn(
            "--consumer selects a quota consumer",
            self.refused(["gcloud", "container", "clusters", "list", "--consumer=projects/proj-a"]),
        )

    def test_the_quota_read_naming_another_location_is_refused(self):
        # The read takes no location flag (it returns every region's limits),
        # so the general rule is the one that applies: a location flag must be
        # the target's, exactly; a zone of the target's region is not.
        for argv, flag in (
            ([*self.QUOTA, "--consumer=projects/proj-a", "--region=europe-west1"], "--region"),
            ([*self.QUOTA, "--consumer=projects/proj-a", "--zone=us-central1-a"], "--zone"),
            ([*self.QUOTA, "--consumer=projects/proj-a", "--location=us-east1"], "--location"),
        ):
            with self.subTest(argv=argv):
                self.assertIn(f"{flag} must be this task's location, us-central1", self.refused(argv))

    def test_project_less_reads_are_named_as_such(self):
        # The allowlist refuses these too; the explicit lists are what tell
        # the model why, so the message is pinned.
        for argv in (
            ["gcloud", "projects", "list"],
            ["gcloud", "beta", "projects", "list"],
            ["gcloud", "projects", "search"],
            ["gcloud", "organizations", "list"],
            ["gcloud", "resource-manager", "folders", "list"],
            ["gcloud", "billing", "budgets", "list"],
            ["gcloud", "storage", "ls", "gs://some-bucket"],
            ["gcloud", "info"],
        ):
            with self.subTest(argv=argv):
                self.assertIn("reads outside any one project", self.refused(argv))

    def test_a_project_scoped_asset_search_passes(self):
        confine(["gcloud", "asset", "search-all-resources", "--scope=projects/proj-a"], None, TARGET)

    def test_projects_names_only_the_target(self):
        confine(["gcloud", "projects", "describe", "proj-a"], None, TARGET)
        self.refused(["gcloud", "projects", "describe", "proj-b"])

    def test_embedded_projects_are_held_to_the_target(self):
        for argv in (
            ["gcloud", "logging", "read", 'logName="projects/proj-b/logs/x"'],
            ["gcloud", "container", "clusters", "describe", "https://container.googleapis.com/v1/projects/proj-b/locations/us-central1/clusters/c"],
            ["gcloud", "container", "clusters", "describe", "projects/proj-a/locations/us-central1/clusters/cluster-b"],
            ["gcloud", "iam", "service-accounts", "list", "--filter=name:projects/proj-b/serviceAccounts/x"],
            ["gcloud", "projects", "get-iam-policy", "projects/123456789"],
        ):
            with self.subTest(argv=argv):
                self.refused(argv)
        confine(["gcloud", "logging", "read", 'logName="projects/proj-a/logs/x"'], None, TARGET)
        confine(["gcloud", "container", "clusters", "describe", "projects/proj-a/locations/us-central1/clusters/cluster-a"], None, TARGET)

    def test_get_credentials_must_name_the_target_exactly(self):
        ok = ["gcloud", "container", "clusters", "get-credentials", "cluster-a", "--location=us-central1"]
        want = ["gcloud", "container", "clusters", "get-credentials", "--project=proj-a", "--location=us-central1", "cluster-a"]
        self.assertEqual(want, confine(ok, None, TARGET).argv)
        # A location gcloud would default is the target's, injected.
        self.assertEqual(
            want,
            confine(["gcloud", "container", "clusters", "get-credentials", "cluster-a"], None, TARGET).argv,
        )
        for argv in (
            ["gcloud", "container", "clusters", "get-credentials", "cluster-b", "--location=us-central1"],
            ["gcloud", "container", "clusters", "get-credentials", "cluster-a", "--location=europe-west1"],
            ["gcloud", "container", "clusters", "get-credentials", "cluster-a", "--location=us-central1", "--project=proj-b"],
            # No "run as given": a cluster gcloud would default is one this
            # side can't see.
            ["gcloud", "container", "clusters", "get-credentials", "--location=us-central1"],
        ):
            with self.subTest(argv=argv):
                self.refused(argv)

    def test_another_cluster_by_positional_is_refused(self):
        self.refused(["gcloud", "container", "clusters", "describe", "cluster-b", "--location=us-central1"])

    def test_an_unknown_flag_is_refused(self):
        self.refused(["gcloud", "container", "clusters", "list", "--some-new-flag", "x"])


PROJECT = task_confinement.ProjectTarget("proj-a")


class ProjectTargetConfinementTest(unittest.TestCase):
    """A project target (#6667, docs/designs/profile-reads-with-no-cluster.md rows 5 and 6)."""

    def refused(self, argv, kubeconfig_context=None):
        with self.assertRaises(ConfinementRefusal) as caught:
            confine(argv, kubeconfig_context, PROJECT)
        return str(caught.exception)

    def test_each_call_carries_the_target_project_and_no_location_or_cluster(self):
        for argv, want in (
            (["gcloud", "compute", "instances", "list"],
             ["gcloud", "compute", "instances", "list", "--project=proj-a"]),
            (["gcloud", "container", "clusters", "list"],
             ["gcloud", "container", "clusters", "list", "--project=proj-a"]),
            (["gcloud", "container", "operations", "list"],
             ["gcloud", "container", "operations", "list", "--project=proj-a"]),
            (["gcloud", "compute", "reservations", "list", "--zone=asia-east1-b"],
             ["gcloud", "compute", "reservations", "list", "--project=proj-a", "--zone=asia-east1-b"]),
            (["gcloud", "container", "get-server-config", "--region=us-east1"],
             ["gcloud", "container", "get-server-config", "--project=proj-a", "--region=us-east1"]),
            (["gcloud", "container", "node-pools", "list", "--cluster=cluster-b", "--location=europe-west1"],
             ["gcloud", "container", "node-pools", "list", "--project=proj-a", "--cluster=cluster-b", "--location=europe-west1"]),
            (["gcloud", "projects", "get-iam-policy", "proj-a"],
             ["gcloud", "projects", "get-iam-policy", "--project=proj-a", "proj-a"]),
        ):
            with self.subTest(argv=argv):
                confined = confine(argv, None, PROJECT)
                self.assertEqual(want, confined.argv)
                self.assertIsNone(confined.kubeconfig_context)
                self.assertFalse(confined.get_credentials)
                self.assertEqual(PROJECT, confined.target)

    def test_a_call_naming_another_project_is_refused_in_each_form(self):
        for argv in (
            ["gcloud", "compute", "instances", "list", "--project=proj-b"],
            ["gcloud", "compute", "instances", "list", "--billing-project=proj-b"],
            ["gcloud", "projects", "get-iam-policy", "proj-b"],
            ["gcloud", "asset", "search-all-resources", "--scope=projects/proj-b"],
            ["gcloud", "artifacts", "docker", "images", "describe", "us-docker.pkg.dev/proj-b/repo/image"],
            ["gcloud", "container", "clusters", "describe", "projects/proj-b/locations/us-central1/clusters/c",
             "--location=us-central1"],
            ["gcloud", "logging", "read", "logName=projects/proj-b/logs/x"],
        ):
            with self.subTest(argv=argv):
                self.assertRegex(self.refused(argv), "proj-a")

    def test_kubectl_and_cluster_credentials_are_refused(self):
        for argv, context in (
            (["kubectl", "get", "pods"], None),
            (["kubectl", "get", "pods", f"--context={CONTEXT}"], None),
            (["kubectl", "version", "--client"], CONTEXT),
            (["gcloud", "container", "clusters", "get-credentials", "cluster-a", "--location=us-central1"], None),
            (["gcloud", "compute", "instances", "list"], CONTEXT),
        ):
            with self.subTest(argv=argv, context=context):
                self.refused(argv, context)
        self.assertTrue(confine(["kubectl", "version", "--client"], None, PROJECT).isolated)

    def test_a_call_that_leaves_a_location_or_cluster_to_a_default_is_refused(self):
        for argv, message in (
            (["gcloud", "container", "clusters", "describe", "cluster-b"], "--location"),
            (["gcloud", "container", "node-pools", "list", "--cluster=cluster-b"], "--location"),
            (["gcloud", "container", "node-pools", "describe", "pool", "--location=us-east1"], "--cluster"),
            (["gcloud", "container", "get-server-config"], "--location"),
        ):
            with self.subTest(argv=argv):
                self.assertIn(message, self.refused(argv))

    def test_a_describe_names_exactly_one_cluster(self):
        for argv in (
            ["gcloud", "container", "clusters", "describe", "--location=us-east1"],
            ["gcloud", "container", "clusters", "describe", "cluster-b", "cluster-c", "--location=us-east1"],
        ):
            with self.subTest(argv=argv):
                self.assertIn("names one cluster", self.refused(argv))

    def test_an_empty_location_or_cluster_value_is_refused(self):
        # gcloud reads an empty --location (or --cluster) as absent and falls
        # back to a stored default, which row 5 rules out.
        for argv in (
            ["gcloud", "container", "clusters", "describe", "cluster-b", "--location="],
            ["gcloud", "container", "clusters", "describe", "cluster-b", "--location", ""],
            ["gcloud", "container", "get-server-config", "--region="],
            ["gcloud", "container", "node-pools", "list", "--cluster=cluster-b", "--zone="],
            ["gcloud", "container", "node-pools", "list", "--cluster=", "--location=us-central1"],
            ["gcloud", "container", "clusters", "list", "--location="],
        ):
            with self.subTest(argv=argv):
                self.assertIn("empty value", self.refused(argv))

    def test_the_member_lookups_are_refused(self):
        for argv in (
            ["gcloud", "compute", "shared-vpc", "list-associated-resources", "proj-a"],
            ["gcloud", "beta", "monitoring", "metrics-scopes", "describe", "proj-a"],
        ):
            with self.subTest(argv=argv):
                self.assertIn("project task doesn't read", self.refused(argv))
        # A cluster target keeps them for its own project.
        confine(["gcloud", "compute", "shared-vpc", "list-associated-resources", "proj-a"], None, TARGET)

    def test_the_quota_read_is_held_to_the_target_project(self):
        # A project target pins no location; its quota read is held to its
        # project and the compute service as a cluster target's is.
        quota = GcloudConfinementTest.QUOTA
        self.assertEqual(
            [*GcloudConfinementTest.QUOTA_RAN, "--consumer=projects/proj-a"],
            confine([*quota, "--consumer=projects/proj-a"], None, PROJECT).argv,
        )
        for argv in (
            [*quota, "--consumer=projects/proj-b"],
            [*quota, "--consumer=projects/123456789012"],
            [*quota, "--consumer", "projects/123456789012"],
        ):
            with self.subTest(argv=argv):
                self.assertIn("--consumer must be this task's project, projects/proj-a", self.refused(argv))
        self.assertIn("needs exactly one --consumer=projects/proj-a", self.refused(quota))
        self.assertIn(
            "needs exactly one --service",
            self.refused(["gcloud", "alpha", "services", "quota", "list", "--service=iam.googleapis.com",
                          "--consumer=projects/proj-a"]),
        )

    def test_a_projectless_read_and_a_scope_above_a_project_stay_refused(self):
        for argv in (
            ["gcloud", "storage", "ls"],
            ["gcloud", "projects", "list"],
            ["gcloud", "compute", "instances", "list", "--organization=123"],
            ["gcloud", "compute", "instances", "list", "--folder=123"],
            ["gcloud", "config", "list"],
            ["gcloud", "auth", "list"],
        ):
            with self.subTest(argv=argv):
                self.refused(argv)


class ConfinedCommandTableTest(unittest.TestCase):
    """gcloud reads are confined only where the table says how they name a project."""

    def test_every_table_entry_is_a_read_the_policy_admits(self):
        self.assertLessEqual(set(task_confinement.GCLOUD_CONFINED_COMMANDS), set(command_policy.GCLOUD_READ_COMMANDS))

    def test_a_profile_quota_service_is_one_the_policy_admits(self):
        # The profile's list is never wider than every caller's.
        self.assertLessEqual(task_confinement.GCLOUD_PROFILE_QUOTA_SERVICES, command_policy.QUOTA_LIST_ALLOWED_SERVICES)

    def test_a_read_missing_from_the_table_is_refused(self):
        # `version` is the one read outside the table that runs: it is
        # local-only (ruling (d)) and names no project at all.
        missing = set(command_policy.GCLOUD_READ_COMMANDS) - set(task_confinement.GCLOUD_CONFINED_COMMANDS) - {("version",)}
        self.assertTrue(missing)
        for command in sorted(missing):
            with self.subTest(command=command):
                with self.assertRaises(ConfinementRefusal):
                    confine(["gcloud", *command], None, TARGET)

    def test_a_read_added_to_the_policy_later_fails_closed(self):
        added = ("compute", "new-surface", "list")
        with mock.patch.object(command_policy, "GCLOUD_READ_COMMANDS", command_policy.GCLOUD_READ_COMMANDS | {added}):
            with self.assertRaisesRegex(ConfinementRefusal, "GCLOUD_CONFINED_COMMANDS"):
                confine(["gcloud", *added], None, TARGET)

    def test_shared_vpc_names_only_the_target_host_project(self):
        with self.assertRaisesRegex(ConfinementRefusal, "another project"):
            confine(["gcloud", "compute", "shared-vpc", "list-associated-resources", "other-proj"], None, TARGET)
        confine(["gcloud", "compute", "shared-vpc", "list-associated-resources", "proj-a"], None, TARGET)

    def test_a_metrics_scope_names_only_the_target(self):
        for scope in ("other-proj", "locations/global/metricsScopes/other-proj", "locations/global/metricsScopes/123"):
            with self.subTest(scope=scope):
                with self.assertRaisesRegex(ConfinementRefusal, "metrics scope"):
                    confine(["gcloud", "beta", "monitoring", "metrics-scopes", "describe", scope], None, TARGET)
        for scope in ("proj-a", "locations/global/metricsScopes/proj-a"):
            with self.subTest(scope=scope):
                confine(["gcloud", "beta", "monitoring", "metrics-scopes", "describe", scope], None, TARGET)

    def test_an_image_names_only_the_target_project(self):
        for image in (
            "us-docker.pkg.dev/other/repo/img:1",
            "europe-west1-docker.pkg.dev/other/repo/img@sha256:abc",
            "gcr.io/other/img",
            "eu.gcr.io/other/img",
            "registry.example.com/proj-a/img",
            "img",
        ):
            with self.subTest(image=image):
                with self.assertRaisesRegex(ConfinementRefusal, "image"):
                    confine(["gcloud", "artifacts", "docker", "images", "describe", image], None, TARGET)
        for image in ("us-docker.pkg.dev/proj-a/repo/img:1", "gcr.io/proj-a/img", "us.gcr.io/proj-a/img@sha256:abc"):
            with self.subTest(image=image):
                confine(["gcloud", "artifacts", "docker", "images", "describe", image], None, TARGET)

    def test_a_kubeconfig_context_for_another_cluster_refuses_a_gcloud_call(self):
        with self.assertRaisesRegex(ConfinementRefusal, "kubeconfig's context"):
            confine(["gcloud", "container", "clusters", "list"], OTHER_CONTEXT, TARGET)
        confine(["gcloud", "container", "clusters", "list"], CONTEXT, TARGET)


class FlagValueTest(unittest.TestCase):
    """A flag's value is read the way the CLI reads it."""

    def test_help_false_is_not_local_only(self):
        for argv in (["kubectl", "get", "pods", "--help=false"], ["gcloud", "container", "clusters", "list", "--help=false"]):
            with self.subTest(argv=argv):
                with self.assertRaisesRegex(ConfinementRefusal, "no target"):
                    confine(argv, None, None)
        confine(["kubectl", "get", "pods", "--help=true"], None, None)

    def test_a_kubectl_help_flag_given_two_times_is_read_by_its_last_value(self):
        # kubectl takes the last value of a flag that is given more than once
        # (#7794). `--help --help=false` runs the command, so it is not
        # local-only; the other order is a help read.
        for flags in (["--help", "--help=false"], ["-h", "--help=false"], ["--help=true", "--help=false"]):
            with self.subTest(flags=flags):
                with self.assertRaisesRegex(ConfinementRefusal, "no target"):
                    confine(["kubectl", "get", "pods", *flags], None, None)
        for flags in (["--help=false", "--help"], ["--help=false", "-h"], ["--help=false", "--help=true"]):
            with self.subTest(flags=flags):
                self.assertTrue(confine(["kubectl", "get", "pods", *flags], None, None).isolated)

    def test_the_log_check_takes_no_call_with_a_flag_it_can_not_read_as_a_help_query(self):
        # The walk reports a flag that the flag tables do not know with no
        # value, so its read of the flags beside it is not kubectl's: a short
        # flag with `=value` is one such form. The log check holds that call
        # as a log read, by itself; confinement refuses the flag after it.
        namespaces = frozenset({"kubeagents", "kubeagents-profiles"})
        for namespace in sorted(namespaces):
            for flags in (["-h=false"], ["--help", "-h=false"], ["--help", "--no-such-flag"]):
                argv = ["kubectl", "logs", "web-1", "-n", namespace, *flags]
                with self.subTest(argv=argv):
                    with self.assertRaises(ConfinementRefusal) as caught:
                        task_confinement.check_log_namespaces(argv, namespaces)
                    self.assertEqual(task_confinement.RULE_PROFILE_LOG_READ, caught.exception.rule)
                    with self.assertRaises(ConfinementRefusal):
                        confine(argv, None, None)
        # A call that the walk reads in full stays a help query.
        task_confinement.check_log_namespaces(["kubectl", "logs", "web-1", "-n", "kubeagents", "--help"], namespaces)

    def test_the_walk_gives_a_scope_flag_its_value(self):
        flags, words = task_confinement._gcloud_walk(["gcloud", "--billing-account", "help", "billing", "budgets", "list"])
        self.assertEqual([("--billing-account", "help")], flags)
        self.assertEqual(["billing", "budgets", "list"], words)
        flags, words = task_confinement._gcloud_walk(["gcloud", "--account=x", "version"])
        self.assertEqual(([("--account", "x")], ["version"]), (flags, words))

    def test_a_scope_or_identity_flag_consumes_its_value(self):
        # Without the value consumed, `help` is the first word and the command
        # reads as local-only help.
        for argv in (
            ["gcloud", "--billing-account", "help", "billing", "budgets", "list"],
            ["gcloud", "--organization", "help", "projects", "list"],
            ["gcloud", "--impersonate-service-account", "help", "compute", "instances", "list"],
            ["gcloud", "--account", "version"],
        ):
            for target in (TARGET, None):
                with self.subTest(argv=argv, target=target):
                    with self.assertRaisesRegex(ConfinementRefusal, argv[1]):
                        confine(argv, None, target)

    def test_an_identity_flag_beside_a_local_only_command_is_refused(self):
        # Local-only runs isolated, but gcloud still holds the broker's own
        # credential there: an identity or scope flag is refused before the
        # local-only check, however local the command is.
        for argv in (
            ["gcloud", "version", "--account=someone@example.com"],
            ["gcloud", "container", "clusters", "list", "--help", "--impersonate-service-account=sa@proj-b.iam.gserviceaccount.com"],
            ["gcloud", "version", "--organization=123"],
        ):
            for target in (TARGET, None):
                with self.subTest(argv=argv, target=target):
                    with self.assertRaisesRegex(ConfinementRefusal, argv[-1].split("=")[0]):
                        confine(argv, None, target)


class StoredDefaultTest(unittest.TestCase):
    """Nothing a profile runs may change what a later bare command targets."""

    def test_gcloud_config_writes_are_refused(self):
        for argv in (
            ["gcloud", "config", "set", "project", "other"],
            ["gcloud", "config", "set", "account", "someone@example.com"],
            ["gcloud", "config", "set", "auth/impersonate_service_account", "sa@other.iam.gserviceaccount.com"],
            ["gcloud", "config", "set", "compute/region", "europe-west1"],
            ["gcloud", "config", "set", "container/cluster", "cluster-b"],
            ["gcloud", "config", "unset", "project"],
            ["gcloud", "config", "configurations", "activate", "other"],
            ["gcloud", "config", "configurations", "create", "other"],
            ["gcloud", "config", "configurations", "delete", "other"],
            ["gcloud", "beta", "config", "set", "project", "other"],
            ["gcloud", "config", "set", "project", "other", "--help"],
        ):
            for target in (TARGET, None):
                with self.subTest(argv=argv, target=target):
                    with self.assertRaisesRegex(ConfinementRefusal, "changes the configuration"):
                        confine(argv, None, target)

    def test_kubectl_config_writes_are_refused(self):
        for argv in (
            ["kubectl", "config", "use-context", OTHER_CONTEXT],
            ["kubectl", "config", "set-context", "--current", "--namespace=x"],
            ["kubectl", "config", "set-cluster", "x"],
            ["kubectl", "config", "set-credentials", "x"],
            ["kubectl", "config", "set", "current-context", OTHER_CONTEXT],
            ["kubectl", "config", "unset", "current-context"],
            ["kubectl", "config", "delete-context", CONTEXT],
            ["kubectl", "config", "rename-context", CONTEXT, "x"],
            ["kubectl", "config", "use-context", OTHER_CONTEXT, "--help"],
        ):
            for target in (TARGET, None):
                with self.subTest(argv=argv, target=target):
                    try:
                        confine(argv, None, target)
                    except ConfinementRefusal as exc:
                        # Refused for the write, or (--current, --namespace
                        # are outside the allowlist) for a flag: either way,
                        # never run.
                        self.assertRegex(str(exc), "changes the kubeconfig|not a flag")
                    else:
                        self.fail(f"{argv} ran")

    def test_the_brokers_own_gcloud_state_is_not_shown(self):
        # config list, config get-value and auth list print the broker's own
        # account and default project: refused with or without a credential,
        # --help or not.
        for argv in (
            ["gcloud", "config", "list"],
            ["gcloud", "config", "get", "project"],
            ["gcloud", "config", "get-value", "account"],
            ["gcloud", "auth", "list"],
            ["gcloud", "beta", "auth", "list"],
            ["gcloud", "auth", "list", "--help"],
        ):
            for target in (TARGET, None):
                with self.subTest(argv=argv, target=target):
                    with self.assertRaisesRegex(ConfinementRefusal, "broker's own account"):
                        confine(argv, None, target)

    def test_the_kubectl_config_reads_still_run(self):
        for argv in (
            ["kubectl", "config", "get-contexts"],
            ["kubectl", "config", "current-context"],
        ):
            with self.subTest(argv=argv):
                self.assertTrue(confine(argv, None, None).isolated)
                self.assertTrue(confine(argv, None, TARGET).isolated)


class LocalOnlyTest(unittest.TestCase):
    """Ruling (d): local-only commands run without a target; nothing else does."""

    def test_local_only_commands_run_without_a_target(self):
        for argv in (
            ["kubectl", "version", "--client"],
            ["kubectl", "get", "pods", "--help"],
            ["gcloud", "version"],
            ["gcloud", "--help"],
            ["gcloud", "container", "clusters", "list", "--help"],
        ):
            with self.subTest(argv=argv):
                confined = confine(argv, None, None)
                self.assertTrue(confined.isolated)
                self.assertIsNone(confined.kubeconfig_context)
                self.assertEqual(argv, confined.argv)

    def test_without_a_target_nothing_else_runs(self):
        for argv, context in (
            (["kubectl", "get", "pods"], None),
            (["kubectl", "version"], None),
            (["kubectl", "version", "--client", f"--context={CONTEXT}"], None),
            (["kubectl", "version", "--client"], CONTEXT),
            (["gcloud", "container", "clusters", "list"], None),
            (["gcloud", "container", "clusters", "list", "--project=proj-a"], None),
            (["gcloud", "projects", "list"], None),
        ):
            with self.subTest(argv=argv, context=context):
                with self.assertRaisesRegex(ConfinementRefusal, "no target|may not name"):
                    confine(argv, context, None)

    def test_the_no_target_refusal_promises_only_what_the_policy_admits(self):
        # `kubectl apply --help` is refused by the policy (#4298), so the
        # message may not promise "--help on a command" runs.
        for argv in (["kubectl", "get", "pods"], ["gcloud", "container", "clusters", "list"]):
            with self.subTest(argv=argv):
                with self.assertRaises(ConfinementRefusal) as caught:
                    confine(argv, None, None)
                self.assertNotRegex(str(caught.exception), r"--help on a command(?! it admits)")
                self.assertIn("the read-only policy admits", str(caught.exception))

    def test_a_local_shaped_gcloud_argv_with_a_separator_is_refused_for_the_separator(self):
        # The `--` refusal precedes the policy call: the policy would judge a
        # reordered argv in which the post-`--` word has become a flag.
        argv = ["gcloud", "container", "clusters", "list", "--help", "--", "--flags-file=/tmp/x"]
        for target in (None, TARGET):
            with self.subTest(target=target):
                with self.assertRaises(ConfinementRefusal) as caught:
                    confine(argv, None, target)
                self.assertEqual(task_confinement.RULE_TASK_TARGET, caught.exception.rule)
                self.assertIsNone(caught.exception.policy_argv)
                self.assertIn("takes no --", str(caught.exception))

    def test_a_target_that_is_not_a_gke_name_is_no_target(self):
        self.assertIsNone(task_confinement.target_from_claims("proj_a", "us-central1", "c"))
        self.assertEqual(TARGET, task_confinement.target_from_claims("proj-a", "us-central1", "cluster-a"))


class _StubAuthenticator:
    authenticates = True

    def __init__(self, principal):
        self.principal = principal

    def authenticate(self, headers):
        return self.principal


class _RecordingExecutor:
    ALLOWED_EXECUTABLES = credential_proxy.CommandExecutor.ALLOWED_EXECUTABLES

    def __init__(self):
        self.calls = []

    def git_lease_violation(self, argv, cwd):
        return None

    def execute(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        return credential_proxy.ExecutionResult(
            exit_code=0, stdout="ran", stderr="", duration_ms=0, truncated=False, timed_out=False,
        )


class ProfileRouteHarness(unittest.TestCase):
    """The broker end to end: header in, binding, confinement, executor out. The
    server and its helpers alone, with no tests, for a class that needs them
    without ProfileRouteTest's."""

    def setUp(self):
        for attribute in (
            "policy", "executor", "enforce_read_only", "max_request_bytes", "authenticator", "profile_gate",
        ):
            self.addCleanup(
                self._restore, attribute, attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        self.executor = _RecordingExecutor()
        CredentialProxyHandler.executor = self.executor
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20
        CredentialProxyHandler.enforce_read_only = True
        self.principal = credential_proxy.Principal(
            workload=PROFILE_SA, uid="sa-uid", role=credential_proxy.CALLER_ROLE_PROFILE, pod=POD, pod_uid=POD_UID,
        )
        CredentialProxyHandler.authenticator = _StubAuthenticator(self.principal)
        self.now = VALID["now"]
        self.identities = {PROFILE_SA: task_credential.ProfileIdentity("auditor", "read")}
        self.set_gate()

        self.records = []
        level = credential_proxy.LOGGER.level
        credential_proxy.LOGGER.setLevel(logging.INFO)
        self.addCleanup(credential_proxy.LOGGER.setLevel, level)
        test = self

        class Capture(logging.Handler):
            def emit(self, record):
                test.records.append(record.getMessage() + " " + json.dumps(getattr(record, "audit", {}), default=str))

        previous = list(credential_proxy.LOGGER.handlers)
        propagate = credential_proxy.LOGGER.propagate
        credential_proxy.LOGGER.handlers = [Capture()]
        credential_proxy.LOGGER.propagate = False
        self.addCleanup(setattr, credential_proxy.LOGGER, "propagate", propagate)
        self.addCleanup(setattr, credential_proxy.LOGGER, "handlers", previous)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    @staticmethod
    def _restore(attribute, was_set, original):
        if was_set:
            setattr(CredentialProxyHandler, attribute, original)
        elif attribute in CredentialProxyHandler.__dict__:
            delattr(CredentialProxyHandler, attribute)

    def set_gate(self, trusted=None, identities=None, lifetime=None):
        CredentialProxyHandler.profile_gate = credential_proxy.ProfileTaskGate(
            trusted=tuple(trusted or DOC["trusted"]),
            identities=self.identities if identities is None else identities,
            max_lifetime_raw=lifetime or f"{DOC['max_lifetime_seconds']}s",
            clock=lambda: self.now,
        )

    def post(self, payload, token=VALID["token"], path="/v1/exec"):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers[credential_proxy.TASK_CREDENTIAL_HEADER] = token
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST",
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def assert_refused(self, status, body, rule):
        self.assertEqual(403, status, body)
        self.assertEqual("SECURITY_POLICY_BLOCKED", body.get("code"), body)
        self.assertEqual(rule, body["rule"])
        self.assertEqual([], self.executor.calls, "a refused call reached the executor")


class ProfileRouteTest(ProfileRouteHarness):
    """The broker end to end: header in, binding, confinement, executor out."""

    # -- a valid credential ------------------------------------------------

    def test_a_bound_credential_runs_kubectl_on_the_target(self):
        status, body = self.post({"argv": ["kubectl", "get", "pods"]})
        self.assertEqual(200, status, body)
        (argv, kwargs), = self.executor.calls
        self.assertEqual(["kubectl", "get", "pods", f"--context={CONTEXT}"], argv)
        self.assertEqual(CONTEXT, kwargs["kubeconfig_context"])
        self.assertFalse(kwargs["confined"].isolated)
        self.assertEqual(argv, kwargs["confined"].argv)

    def test_a_bound_credential_gives_gcloud_the_target_project(self):
        status, body = self.post({"argv": ["gcloud", "container", "clusters", "list"]})
        self.assertEqual(200, status, body)
        (argv, _), = self.executor.calls
        self.assertEqual(["gcloud", "container", "clusters", "list", "--project=proj-a", "--location=us-central1"], argv)

    def test_changing_a_default_is_refused_at_the_proxy(self):
        for argv in (["gcloud", "config", "set", "project", "other"], ["kubectl", "config", "use-context", OTHER_CONTEXT]):
            with self.subTest(argv=argv):
                status, body = self.post({"argv": argv})
                self.assert_refused(status, body, task_confinement.RULE_TASK_TARGET)

    def test_a_call_outside_the_target_is_refused_at_the_proxy(self):
        for argv in (
            ["kubectl", "get", "pods", f"--context={OTHER_CONTEXT}"],
            ["gcloud", "container", "clusters", "list", "--project=proj-b"],
            ["gcloud", "container", "clusters", "get-credentials", "cluster-b", "--location=us-central1"],
        ):
            with self.subTest(argv=argv):
                status, body = self.post({"argv": argv})
                self.assert_refused(status, body, task_confinement.RULE_TASK_TARGET)

    def test_a_quota_read_of_the_tasks_project_runs(self):
        status, body = self.post({"argv": [*GcloudConfinementTest.QUOTA, "--consumer=projects/proj-a"]})
        self.assertEqual(200, status, body)
        (argv, kwargs), = self.executor.calls
        self.assertEqual([*GcloudConfinementTest.QUOTA_RAN, "--consumer=projects/proj-a"], argv)
        self.assertEqual(argv, kwargs["confined"].argv)

    def test_a_quota_read_outside_the_tasks_project_or_the_compute_service_is_refused(self):
        quota = GcloudConfinementTest.QUOTA
        for argv in (
            [*quota, "--consumer=projects/proj-b"],
            quota,
            [*quota, "--consumer=folders/9"],
            [*quota, "--consumer=projects/proj-a", "--consumer=projects/proj-a"],
            [*quota, "--consumer=projects/proj-a", "--region=europe-west1"],
            ["gcloud", "alpha", "services", "quota", "list", "--service=iam.googleapis.com",
             "--consumer=projects/proj-a"],
        ):
            with self.subTest(argv=argv):
                status, body = self.post({"argv": argv})
                self.assert_refused(status, body, task_confinement.RULE_TASK_TARGET)

    def test_a_quota_read_is_held_with_the_read_only_policy_stage_off(self):
        # Confinement holds the consumer and the service itself, not through
        # the read-only policy stage after it.
        CredentialProxyHandler.enforce_read_only = False
        for argv in (
            ["gcloud", "alpha", "services", "quota", "list", "--consumer=projects/proj-a"],
            ["gcloud", "alpha", "services", "quota", "list", "--service=iam.googleapis.com",
             "--consumer=projects/proj-a"],
            [*GcloudConfinementTest.QUOTA, "--consumer=projects/proj-a", "--consumer=projects/proj-a"],
            ["gcloud", "container", "clusters", "list", "--consumer=projects/proj-a"],
        ):
            with self.subTest(argv=argv):
                status, body = self.post({"argv": argv})
                self.assert_refused(status, body, task_confinement.RULE_TASK_TARGET)

    def test_a_shell_quota_read_is_not_held_to_a_task(self):
        # The platform agent's shell has no task: its quota read of another
        # project is bounded by the read-only policy and IAM, not confinement.
        shell = credential_proxy.Principal(workload="system:serviceaccount:ns:shell", role=credential_proxy.CALLER_ROLE_SHELL)
        CredentialProxyHandler.authenticator = _StubAuthenticator(shell)
        argv = [*GcloudConfinementTest.QUOTA, "--consumer=projects/proj-b"]
        status, body = self.post({"argv": argv})
        self.assertEqual(200, status, body)
        (ran, kwargs), = self.executor.calls
        self.assertEqual(argv, ran)
        self.assertNotIn("confined", kwargs)
        status, body = self.post({"argv": [*GcloudConfinementTest.QUOTA, "--consumer=folders/9"]})
        self.assertEqual(403, status, body)
        self.assertEqual("gcp.quota-consumer-project", body["rule"])

    def test_a_task_whose_target_the_install_excludes_is_refused_metadata_reads_included(self):
        import scope_exclude
        import tempfile

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        scope_file = Path(directory.name) / "scope.json"
        scope_file.write_text(json.dumps({"exclude": {"projects": [], "clusters": [
            {"projectId": TARGET.project, "location": TARGET.location, "clusterName": TARGET.cluster}]}}),
            encoding="utf-8")
        self.addCleanup(self._restore, "exclusions", "exclusions" in CredentialProxyHandler.__dict__,
                        CredentialProxyHandler.__dict__.get("exclusions"))
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(path=lambda: str(scope_file))
        for argv in (
            ["kubectl", "get", "pods"],
            ["gcloud", "container", "clusters", "describe", TARGET.cluster],
        ):
            with self.subTest(argv=argv):
                status, body = self.post({"argv": argv})
                self.assert_refused(status, body, scope_exclude.RULE_EXCLUDED_CLUSTER)

    def test_a_describe_of_another_excluded_clusters_node_is_refused_and_by_id_runs(self):
        import scope_exclude
        import tempfile

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        scope_file = Path(directory.name) / "scope.json"
        scope_file.write_text(json.dumps({"exclude": {"projects": [], "clusters": [
            {"projectId": TARGET.project, "location": TARGET.location, "clusterName": "scratch"}]}}),
            encoding="utf-8")
        self.addCleanup(self._restore, "exclusions", "exclusions" in CredentialProxyHandler.__dict__,
                        CredentialProxyHandler.__dict__.get("exclusions"))
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(path=lambda: str(scope_file))
        for argv in (
            ["gcloud", "compute", "instances", "describe", "gke-scratch-default-pool-87211b12-yw3r"],
            ["gcloud", "compute", "disks", "describe", "gke-scratch-default-pool-87211b12-yw3r"],
            ["gcloud", "compute", "instance-groups", "managed", "describe", "gke-scratch-default-pool-87211b12-grp"],
        ):
            with self.subTest(argv=argv):
                self.executor.calls.clear()
                status, body = self.post({"argv": argv})
                self.assert_refused(status, body, scope_exclude.RULE_EXCLUDED_CLUSTER)
        for argv in (
            ["gcloud", "compute", "instances", "describe", "4518279911203456789"],
            ["gcloud", "compute", "instances", "describe", "gke-other-default-pool-87211b12-yw3r"],
        ):
            with self.subTest(runs=argv):
                status, body = self.post({"argv": argv})
                self.assertEqual(200, status, body)

    def test_a_project_task_is_held_to_the_exclusions_and_holds(self):
        # Row 8 of profile-reads-with-no-cluster.md, end to end: an excluded
        # project refuses every command; a hold on every cluster refuses and a
        # hold on one doesn't; the listing filter stays on clusters list; a
        # read naming an excluded cluster is refused.
        import scope_exclude
        import tempfile

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        scope_file = Path(directory.name) / "scope.json"
        hold_file = Path(directory.name) / "hold.json"
        excluded = {"projectId": "proj-a", "location": "us-east1", "clusterName": "scratch"}

        def write(path, document):
            text = json.dumps(document)
            path.write_text(text, encoding="utf-8")
            stamp = path.stat().st_mtime_ns + 1_000_000 * (1 + len(text))
            os.utime(path, ns=(stamp, stamp))

        write(scope_file, {"exclude": {"projects": [], "clusters": [excluded]}})
        write(hold_file, {})
        self.addCleanup(self._restore, "exclusions", "exclusions" in CredentialProxyHandler.__dict__,
                        CredentialProxyHandler.__dict__.get("exclusions"))
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(
            path=lambda: str(scope_file), holds=scope_exclude.Holds(path=lambda: str(hold_file)),
        )
        project = CASES["a project target"]["token"]
        listing = ["gcloud", "container", "clusters", "list"]

        status, body = self.post({"argv": listing}, token=project)
        self.assertEqual(200, status, body)
        self.assertTrue(any(arg.startswith("--filter=") and "scratch" in arg for arg in self.executor.calls[-1][0]),
                        self.executor.calls[-1][0])
        self.executor.calls.clear()
        status, body = self.post(
            {"argv": ["gcloud", "container", "clusters", "describe", "scratch", "--location=us-east1"]}, token=project,
        )
        self.assert_refused(status, body, scope_exclude.RULE_EXCLUDED_CLUSTER)

        write(hold_file, {"clusters": [excluded]})
        status, body = self.post({"argv": listing}, token=project)
        self.assertEqual(200, status, body)
        self.executor.calls.clear()
        write(hold_file, {"all": True})
        status, body = self.post({"argv": listing}, token=project)
        self.assert_refused(status, body, scope_exclude.RULE_HELD_CLUSTER)
        write(hold_file, {})

        with mock.patch.dict(os.environ, {credential_proxy.scope_policy.MANAGEMENT_PROJECT_ENV: "mgmt-proj"}):
            for entries in (["proj-a"], ["proj-*"], ["123456789012"]):
                with self.subTest(exclude_projects=entries):
                    write(scope_file, {"exclude": {"projects": entries, "clusters": []}})
                    status, body = self.post({"argv": ["gcloud", "compute", "instances", "list"]}, token=project)
                    self.assert_refused(status, body, scope_exclude.RULE_EXCLUDED_CLUSTER)
            write(scope_file, {"exclude": {"projects": ["other-*"], "clusters": []}})
            status, body = self.post({"argv": ["gcloud", "compute", "instances", "list"]}, token=project)
            self.assertEqual(200, status, body)

    def test_a_compute_node_listing_runs_with_the_brokers_clause_and_no_other_filter(self):
        # The listing clause for an excluded cluster lands on the same
        # listings whose filters the compute metadata rule pins: the broker's
        # own clause passes it, alone or after a pinned filter, and the same
        # words from the caller, with nothing excluded, are the caller's filter.
        import scope_exclude
        import tempfile

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        scope_file = Path(directory.name) / "scope.json"
        excluded = {"projectId": "proj-a", "location": "us-east1", "clusterName": "scratch"}

        def write(document):
            text = json.dumps(document)
            scope_file.write_text(text, encoding="utf-8")
            stamp = scope_file.stat().st_mtime_ns + 1_000_000 * (1 + len(text))
            os.utime(scope_file, ns=(stamp, stamp))

        write({"exclude": {"projects": [], "clusters": [excluded]}})
        self.addCleanup(self._restore, "exclusions", "exclusions" in CredentialProxyHandler.__dict__,
                        CredentialProxyHandler.__dict__.get("exclusions"))
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(
            path=lambda: str(scope_file), holds=scope_exclude.Holds(path=lambda: ""),
        )
        pinned = sorted(instance_metadata.PINNED_FILTERS)[0]
        clauses = {}
        for token in (VALID["token"], CASES["a project target"]["token"]):
            for words in (("instances", "list"), ("instance-groups", "managed", "list")):
                for caller in ([], [f"--filter={pinned}"]):
                    with self.subTest(words=words, caller=caller, project_task=token != VALID["token"]):
                        self.executor.calls.clear()
                        status, body = self.post({"argv": ["gcloud", "compute", *words, *caller]}, token=token)
                        self.assertEqual(200, status, body)
                        ran = [arg for arg in self.executor.calls[-1][0] if arg.startswith("--filter=")]
                        self.assertEqual(1, len(ran), self.executor.calls[-1][0])
                        self.assertIn("scratch", ran[0])
                        if caller:
                            self.assertTrue(ran[0].startswith(f"--filter=({pinned}) AND "), ran[0])
                        else:
                            clauses[words] = ran[0].removeprefix("--filter=")

        write({"exclude": {"projects": [], "clusters": []}})
        for words, clause in clauses.items():
            for value in (clause, f"({pinned}) AND {clause}"):
                with self.subTest(written_by_the_caller=value, words=words):
                    self.executor.calls.clear()
                    status, body = self.post({"argv": ["gcloud", "compute", *words, f"--filter={value}"]})
                    self.assert_refused(status, body, instance_metadata.RULE_METADATA_FORMAT)

    def test_a_kubeconfig_context_outside_the_target_is_refused(self):
        status, body = self.post({"argv": ["kubectl", "get", "pods"], "kubeconfigContext": OTHER_CONTEXT})
        self.assert_refused(status, body, task_confinement.RULE_TASK_TARGET)

    def test_the_token_is_never_logged_and_its_jti_is(self):
        self.post({"argv": ["kubectl", "get", "pods"]})
        self.post({"argv": ["kubectl", "get", "pods"]}, token=CASES["the nats audience"]["token"])
        joined = "\n".join(self.records)
        self.assertNotIn(VALID["token"], joined)
        self.assertNotIn(VALID["token"].split(".")[2], joined)
        self.assertNotIn(CASES["the nats audience"]["token"].split(".")[2], joined)
        self.assertIn("jti FIXTUREJTI", joined)

    # -- the mandatory credential -------------------------------------------

    def test_no_credential_runs_no_cluster_call(self):
        for argv in (["kubectl", "get", "pods"], ["gcloud", "container", "clusters", "list"]):
            with self.subTest(argv=argv):
                status, body = self.post({"argv": argv}, token=None)
                self.assert_refused(status, body, task_confinement.RULE_TASK_TARGET)

    def test_no_credential_still_runs_local_only_commands_isolated(self):
        status, body = self.post({"argv": ["kubectl", "version", "--client"]}, token=None)
        self.assertEqual(200, status, body)
        (_, kwargs), = self.executor.calls
        self.assertTrue(kwargs["confined"].isolated)
        self.assertIsNone(kwargs["kubeconfig_context"])

    # -- --help parity with the read-only policy (#4298) ------------------------

    HELP_THE_POLICY_REFUSES = (
        ["kubectl", "apply", "--help"],
        ["kubectl", "delete", "--help"],
        ["kubectl", "rollout", "restart", "--help"],
        ["kubectl", "delete", "pods", "-h"],
        ["gcloud", "components", "list", "--help"],
        ["gcloud", "init", "--help"],
    )

    def test_help_on_a_command_the_policy_refuses_gets_the_policys_refusal(self):
        # `--help` makes a command local-only only when command_policy admits
        # it: a write's --help is refused with the policy's own rule and
        # message, with or without a task, not a confinement refusal that
        # promised "--help on a command" runs.
        for argv in self.HELP_THE_POLICY_REFUSES:
            decision = command_policy.evaluate(argv)
            self.assertFalse(decision.allowed, argv)
            for token in (VALID["token"], None):
                with self.subTest(argv=argv, task=token is not None):
                    status, body = self.post({"argv": argv}, token=token)
                    self.assert_refused(status, body, decision.rule_id)
                    # The whole body the policy gate gives (message, verb,
                    # local_render), so the shim's refusal stop reads it alike.
                    self.assertEqual(credential_proxy.read_only_refusal(argv)[0], body)

    def test_help_on_a_command_the_policy_admits_still_runs_isolated(self):
        for argv in (
            ["kubectl", "get", "pods", "--help"],
            ["kubectl", "describe", "pods", "--help"],
            ["gcloud", "container", "clusters", "list", "--help"],
        ):
            for token in (VALID["token"], None):
                with self.subTest(argv=argv, task=token is not None):
                    self.executor.calls.clear()
                    status, body = self.post({"argv": argv}, token=token)
                    self.assertEqual(200, status, body)
                    (ran, kwargs), = self.executor.calls
                    self.assertEqual(argv, ran)
                    self.assertTrue(kwargs["confined"].isolated)
                    self.assertIsNone(kwargs["kubeconfig_context"])

    def test_no_gate_is_no_task(self):
        CredentialProxyHandler.profile_gate = None
        status, body = self.post({"argv": ["kubectl", "get", "pods"]}, token=None)
        self.assert_refused(status, body, task_confinement.RULE_TASK_TARGET)
        status, body = self.post({"argv": ["kubectl", "get", "pods"]})
        self.assert_refused(status, body, credential_proxy.RULE_TASK_CREDENTIAL)

    def test_two_credential_headers_are_refused(self):
        # urllib folds a repeated header into one; http.client sends both.
        body = json.dumps({"argv": ["kubectl", "get", "pods"]}).encode("utf-8")
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
        self.addCleanup(connection.close)
        connection.putrequest("POST", "/v1/exec")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(len(body)))
        connection.putheader(credential_proxy.TASK_CREDENTIAL_HEADER, VALID["token"])
        connection.putheader(credential_proxy.TASK_CREDENTIAL_HEADER, CASES["the nats audience"]["token"])
        connection.endheaders(body)
        response = connection.getresponse()
        self.assert_refused(response.status, json.loads(response.read()), credential_proxy.RULE_TASK_CREDENTIAL)

    # -- the binding ----------------------------------------------------------

    def refused_credential(self):
        status, body = self.post({"argv": ["kubectl", "get", "pods"]})
        self.assert_refused(status, body, credential_proxy.RULE_TASK_CREDENTIAL)
        return body["message"]

    def test_another_pod_is_refused(self):
        CredentialProxyHandler.authenticator = _StubAuthenticator(
            credential_proxy.Principal(workload=PROFILE_SA, role=credential_proxy.CALLER_ROLE_PROFILE, pod="auditor-read-other", pod_uid=POD_UID)
        )
        self.assertIn("another pod", self.refused_credential())

    def test_another_pod_uid_is_refused(self):
        CredentialProxyHandler.authenticator = _StubAuthenticator(
            credential_proxy.Principal(workload=PROFILE_SA, role=credential_proxy.CALLER_ROLE_PROFILE, pod=POD, pod_uid="99999999-0000-0000-0000-000000000000")
        )
        self.assertIn("pod UID", self.refused_credential())

    def test_another_profile_is_refused(self):
        self.set_gate(identities={PROFILE_SA: task_credential.ProfileIdentity("other-profile", "read")})
        self.assertIn("profile", self.refused_credential())

    def test_another_tier_is_refused(self):
        self.set_gate(identities={PROFILE_SA: task_credential.ProfileIdentity("auditor", "unattended")})
        self.assertIn("tier", self.refused_credential())

    def test_an_unmapped_service_account_is_refused(self):
        self.set_gate(identities={})
        self.assertIn("no profile identity", self.refused_credential())

    def test_an_expired_credential_is_refused(self):
        self.now = VALID["claims"]["exp"] + 60
        self.assertIn("expired", self.refused_credential())

    def test_the_wrong_audience_is_refused(self):
        status, body = self.post({"argv": ["kubectl", "get", "pods"]}, token=CASES["the nats audience"]["token"])
        self.assert_refused(status, body, credential_proxy.RULE_TASK_CREDENTIAL)

    def test_an_untrusted_key_is_refused(self):
        self.set_gate(trusted=[DOC["untrusted"]])
        self.assertIn("not a trusted", self.refused_credential())

    def test_an_unusable_lifetime_setting_refuses_every_credential(self):
        self.set_gate(lifetime="forever")
        self.assertIn("A2A_TASK_CREDENTIAL_MAX_LIFETIME", self.refused_credential())

    def test_a_project_task_reads_its_project_and_no_cluster(self):
        # #6667, docs/designs/profile-reads-with-no-cluster.md row 5, end to
        # end: a project target's gcloud reads run with its --project and no
        # location or cluster put in; kubectl reaches no cluster; a local
        # command runs isolated.
        project = CASES["a project target"]["token"]
        for argv, want in (
            (["gcloud", "compute", "instances", "list"],
             ["gcloud", "compute", "instances", "list", "--project=proj-a", instance_metadata.FORCED_FORMAT]),
            (["gcloud", "container", "clusters", "list"],
             ["gcloud", "container", "clusters", "list", "--project=proj-a"]),
            (["gcloud", "container", "clusters", "describe", "cluster-b", "--location=europe-west1"],
             # #8768: a cluster describe's output is read as JSON.
             ["gcloud", "container", "clusters", "describe", "--project=proj-a", "--format=json",
              "--location=europe-west1", "cluster-b"]),
        ):
            with self.subTest(argv=argv):
                self.executor.calls.clear()
                status, body = self.post({"argv": argv}, token=project)
                self.assertEqual(200, status, body)
                (ran, kwargs), = self.executor.calls
                self.assertEqual(want, ran)
                self.assertIsNone(kwargs["kubeconfig_context"])
                self.assertEqual(task_confinement.ProjectTarget("proj-a"), kwargs["confined"].target)
        self.executor.calls.clear()
        status, body = self.post({"argv": ["kubectl", "version", "--client"]}, token=project)
        self.assertEqual(200, status, body)
        self.assertTrue(self.executor.calls[0][1]["confined"].isolated)
        self.executor.calls.clear()
        for payload in (
            {"argv": ["kubectl", "get", "pods"]},
            {"argv": ["gcloud", "container", "clusters", "get-credentials", "cluster-a", "--location=us-central1"]},
            {"argv": ["gcloud", "compute", "instances", "list"], "kubeconfigContext": CONTEXT},
            {"argv": ["gcloud", "compute", "instances", "list", "--project=proj-b"]},
        ):
            with self.subTest(payload=payload):
                status, body = self.post(payload, token=project)
                self.assert_refused(status, body, task_confinement.RULE_TASK_TARGET)
        # Asking for a kubeconfig is refused, not ignored: a project task
        # names no cluster to build one for.
        status, body = self.post({"argv": ["gcloud", "compute", "instances", "list"], "wantsKubeconfig": True}, token=project)
        self.assertEqual(403, status, body)
        self.assertEqual(credential_proxy.RULE_PROJECT_TASK_KUBECONFIG, body["rule"])
        self.assertEqual([], self.executor.calls)

    def test_a_namespace_target_is_refused_whole(self):
        # The broker's half of the state "The proxy or the broker is below A,
        # and a bound credential exists" of
        # docs/designs/profile-namespace-bound.md (#3009): the verifier knows
        # no target key namespace, so the gate refuses the credential itself,
        # with the verifier's reason, for a cluster's kubectl, a gcloud read
        # and a local command alike; nothing reaches the executor, and a POST
        # to each path of the broker is refused.
        bound = CASES["a namespace target"]
        with self.assertRaisesRegex(credential_proxy.TaskCredentialRefused, "unknown key 'namespace'"):
            CredentialProxyHandler.profile_gate.admit(self.principal, bound["token"])
        for argv in (
            ["kubectl", "get", "pods"],
            ["gcloud", "container", "clusters", "list"],
            ["kubectl", "version", "--client"],
        ):
            with self.subTest(argv=argv):
                status, body = self.post({"argv": argv}, token=bound["token"])
                self.assert_refused(status, body, credential_proxy.RULE_TASK_CREDENTIAL)
                self.assertIn("unknown key 'namespace'", body["message"])
        by_role, by_credential = 0, 0
        for path in broker_route_paths():
            with self.subTest(path=path):
                status, body = self.post({"argv": ["kubectl", "get", "pods"]}, token=bound["token"], path=path)
                self.assertEqual(403, status, body)
                # A route the profile role doesn't reach is refused by the
                # role table first; every other one for the credential.
                roles = credential_proxy.required_roles(path)
                if roles and credential_proxy.CALLER_ROLE_PROFILE not in roles:
                    by_role += 1
                    self.assertEqual("CALLER_ROLE_FORBIDDEN", body.get("code"), body)
                else:
                    by_credential += 1
                    self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"), body)
                    self.assertIn("unknown key 'namespace'", body["message"])
        # Each group has a route, so each branch above ran its assertions.
        self.assertGreater(by_role, 0)
        self.assertGreater(by_credential, 0)
        self.assertEqual([], self.executor.calls)

    def test_a_refused_credential_is_refused_even_for_a_local_command(self):
        # A presented credential that fails is loud, not a quiet downgrade to
        # local-only.
        self.set_gate(trusted=[DOC["untrusted"]])
        status, body = self.post({"argv": ["kubectl", "version", "--client"]})
        self.assert_refused(status, body, credential_proxy.RULE_TASK_CREDENTIAL)

    def test_the_route_answers_busy_past_the_profile_share(self):
        slots = credential_proxy.SessionSlots(
            1, role=credential_proxy.CALLER_ROLE_PROFILE, env_name=credential_proxy.ENV_PROFILE_SLOTS,
            bound=credential_proxy.ADMISSION_BOUND_PROFILE,
        )
        CredentialProxyHandler.profile_slots = slots
        self.addCleanup(setattr, CredentialProxyHandler, "profile_slots", None)
        with slots.acquire(credential_proxy.CALLER_ROLE_PROFILE):
            status, body = self.post({"argv": ["kubectl", "get", "pods"]})
            self.assertNotEqual(200, status, body)
            self.assertIn(credential_proxy.ENV_PROFILE_SLOTS, json.dumps(body))
            self.assertEqual([], self.executor.calls)
        status, body = self.post({"argv": ["kubectl", "get", "pods"]})
        self.assertEqual(200, status, body)

    def test_other_roles_ignore_the_header(self):
        shell = credential_proxy.Principal(workload="system:serviceaccount:ns:shell", role=credential_proxy.CALLER_ROLE_SHELL)
        CredentialProxyHandler.authenticator = _StubAuthenticator(shell)
        self.set_gate(trusted=[DOC["untrusted"]])
        status, body = self.post({"argv": ["gcloud", "container", "clusters", "list"]})
        self.assertEqual(200, status, body)
        (_, kwargs), = self.executor.calls
        self.assertIsNone(kwargs["kubeconfig_context"])
        self.assertNotIn("confined", kwargs)

    def test_the_profile_flag_allowlist_is_the_sessions(self):
        status, body = self.post({"argv": ["kubectl", "get", "-f", "/etc/credential-proxy/policy.json"]})
        self.assert_refused(status, body, credential_proxy.RULE_CALLER_KUBECTL_FLAG)

    def test_a_profile_write_the_flag_rule_refuses_is_a_write_refusal(self):
        # The flag rule runs before the read-only rule, so most profile writes
        # with a flag meet it first. A refused write is refused outright, so
        # it carries the mark and the verb words the record names.
        for argv, verb in (
            (["kubectl", "scale", "deploy/kube-dns", "-n", "kube-system", "--replicas=3"], ["scale"]),
            (["kubectl", "apply", "-f", "/tmp/manifest.yaml"], ["apply"]),
        ):
            with self.subTest(argv=argv):
                self.executor.calls.clear()
                status, body = self.post({"argv": argv})
                self.assert_refused(status, body, credential_proxy.RULE_CALLER_KUBECTL_FLAG)
                self.assertIs(True, body[credential_proxy.WRITE_REFUSAL_KEY], body)
                self.assertEqual(verb, body["verb"])

    def test_a_profile_read_the_flag_rule_refuses_is_not_a_write_refusal(self):
        for argv in (
            ["kubectl", "get", "-f", "/etc/credential-proxy/policy.json"],
            ["kubectl", "create", "deployment", "x", "--image=y", "--dry-run=client", "-o", "yaml", "--output-watch-events"],
            # The verb parser stops at -f, but kubectl runs view-last-applied, a read.
            ["kubectl", "apply", "-f", "m.yaml", "view-last-applied"],
            # A help letter in a short cluster only prints help.
            ["kubectl", "delete", "pod", "x", "-hv=9"],
        ):
            with self.subTest(argv=argv):
                self.executor.calls.clear()
                status, body = self.post({"argv": argv})
                self.assert_refused(status, body, credential_proxy.RULE_CALLER_KUBECTL_FLAG)
                self.assertIs(False, body[credential_proxy.WRITE_REFUSAL_KEY], body)

    def test_a_busy_or_pressure_answer_is_never_a_write_refusal(self):
        # Only a policy rule's refusal of a write is marked. A write never
        # reaches the slot (the policy refuses it first, marked); a call that
        # does reach it and meets a capacity answer (no free command slot,
        # resource pressure) gets no mark.
        status, body = self.post({"argv": ["kubectl", "annotate", "deploy/x", "a=b"]})
        self.assertEqual(403, status, body)
        self.assertIs(True, body[credential_proxy.WRITE_REFUSAL_KEY])
        write = {"argv": ["kubectl", "get", "pods"]}
        for refusal in (
            credential_proxy.CommandSlotUnavailable("at the profile share", bound="profile"),
            credential_proxy.ResourcePressure("memory pressure; retry in 5 s", 5),
        ):
            def refusing_slot(handler, role, refusal=refusal):
                raise refusal

            with self.subTest(refusal=type(refusal).__name__), mock.patch.object(CredentialProxyHandler, "_session_slot", refusing_slot):
                status, body = self.post(write)
                self.assertIn(status, (429, 503), body)
                self.assertNotIn(credential_proxy.WRITE_REFUSAL_KEY, body)

    def test_git_is_not_a_profile_executable(self):
        routed = (*credential_proxy.EXEC_ROUTE_EXECUTABLES, "git")
        with mock.patch.object(credential_proxy, "EXEC_ROUTE_EXECUTABLES", routed):
            status, body = self.post({"argv": ["git", "status"]})
        self.assert_refused(status, body, credential_proxy.RULE_CALLER_EXECUTABLE)

    def test_a_task_does_not_reach_cluster_info_dump_past_an_empty_word_or_a_flag(self):
        # kubectl drops an empty argument when it looks for the subcommand and
        # reads past a flag it does not know, so each of these runs `dump`.
        # The flag allowlist and the confinement pass an empty word, so for
        # that one the read-only policy is the check that refuses.
        for argv, rule_id in (
            (["kubectl", "cluster-info", "", "dump"], "kubernetes.unreadable-command"),
            (["kubectl", "cluster-info", "", "dump", "--output", "json"], "kubernetes.unreadable-command"),
            (["kubectl", "", "cluster-info", "dump"], "kubernetes.unreadable-command"),
            (["kubectl", "cluster-info", "--output=json", "dump"], "kubernetes.read-only"),
            (["kubectl", "cluster-info", "-o", "json", "dump"], "kubernetes.read-only"),
            (["kubectl", "cluster-info", "dump"], "kubernetes.read-only"),
        ):
            with self.subTest(argv=argv):
                self.executor.calls.clear()
                status, body = self.post({"argv": argv}, token=VALID["token"])
                self.assert_refused(status, body, rule_id)


class ProfileRouteDenylistTest(ProfileRouteTest):
    """ProfileRouteTest with the shipped credential denylist installed.

    The two rules and the blocked message are copied from the shipped policy
    (k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml);
    neither rule carries a message of its own there. Every inherited test runs
    again with them in place.
    """

    BLOCKED_MESSAGE = "Command blocked for security reasons."
    RULES = (
        (
            "kubernetes.token-disclosure",
            r"\bkubectl\b(?:\s+\S+)*?\s+create\b(?:\s+\S+)*?\s+token\b"
            r"|\bkubectl\b(?:\s+\S+)*?\s+config\b(?:\s+\S+)*?\s+view\b(?:\s+\S+)*?\s+--raw\b",
        ),
        (
            "tool.self-modification",
            r"\bgcloud\b(?:\s+\S+)*?\s+components\b(?:\s+\S+)*?\s+(?:install|update|remove)\b"
            r"|\bgh\b(?:\s+\S+)*?\s+extension\b(?:\s+\S+)*?\s+(?:install|upgrade|remove)\b"
            r"|\bgh\b(?:\s+\S+)*?\s+(?:alias|config)\b(?:\s+\S+)*?\s+(?:set|import|delete)\b",
        ),
    )

    def setUp(self):
        super().setUp()
        CredentialProxyHandler.policy = Policy(
            rules=[
                credential_proxy.Rule(rule_id=rule_id, pattern=re.compile(pattern, re.IGNORECASE | re.MULTILINE),
                                      message=self.BLOCKED_MESSAGE)
                for rule_id, pattern in self.RULES
            ],
            blocked_message=self.BLOCKED_MESSAGE,
        )

    def test_help_on_a_denylisted_command_keeps_the_denylist_rule(self):
        # The help-shaped argv the read-only policy refuses is asked of the
        # denylist first, as the normal path asks it before the read-only
        # gate: its specific rule and message, not kubernetes.read-only.
        for argv, rule_id in (
            (["kubectl", "create", "token", "sa", "--help"], "kubernetes.token-disclosure"),
            (["gcloud", "components", "install", "--help"], "tool.self-modification"),
        ):
            self.assertFalse(command_policy.evaluate(argv).allowed, argv)
            for token in (VALID["token"], None):
                with self.subTest(argv=argv, task=token is not None):
                    self.records.clear()
                    status, body = self.post({"argv": argv}, token=token)
                    self.assert_refused(status, body, rule_id)
                    self.assertEqual(
                        {"status": "blocked", "code": "SECURITY_POLICY_BLOCKED", "rule": rule_id,
                         "message": self.BLOCKED_MESSAGE},
                        body,
                    )
                    blocked = [record for record in self.records if '"status": "blocked"' in record]
                    self.assertTrue(blocked, self.records)
                    for record in blocked:
                        self.assertIn(f'"rule": "{rule_id}"', record)

    def test_a_separator_beside_help_is_refused_for_the_separator(self):
        argv = ["gcloud", "container", "clusters", "list", "--help", "--", "--flags-file=/tmp/x"]
        for token in (VALID["token"], None):
            with self.subTest(task=token is not None):
                status, body = self.post({"argv": argv}, token=token)
                self.assert_refused(status, body, task_confinement.RULE_TASK_TARGET)
                self.assertIn("takes no --", body["message"])


class ConfinementMetricTest(ProfileRouteHarness):
    """kubeagents_task_confinement_total (#11217): one series increment per
    profile caller's exec request at confine(), by tool, subcommand, outcome
    and the flag a refusal named, and none for any other caller."""

    FAMILY = credential_proxy.TASK_CONFINEMENT_METRIC

    def setUp(self):
        super().setUp()
        self.addCleanup(
            self._restore, "metrics", "metrics" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("metrics"),
        )
        CredentialProxyHandler.metrics = credential_proxy.ProxyMetrics()
        rule_id, pattern = ProfileRouteDenylistTest.RULES[0]
        CredentialProxyHandler.policy = Policy(
            rules=[credential_proxy.Rule(rule_id=rule_id, pattern=re.compile(pattern, re.IGNORECASE), message="blocked")],
            blocked_message="blocked",
        )

    def series(self):
        """Each series of the family, as a label dict with its count."""
        out = []
        for line in CredentialProxyHandler.metrics.render().splitlines():
            if line.startswith(self.FAMILY + "{"):
                labels, value = line[len(self.FAMILY) + 1:].rsplit("} ", 1)
                out.append((dict(re.findall(r'(\w+)="([^"]*)"', labels)), int(value)))
        return out

    def only_series(self):
        (labels, value), = self.series()
        self.assertEqual(1, value)
        return labels

    def test_the_family_is_declared_before_any_request(self):
        self.assertIn(f"# TYPE {self.FAMILY} counter", CredentialProxyHandler.metrics.render())
        self.assertEqual([], self.series())

    def test_a_credentialed_admit_counts_admitted_with_no_flag(self):
        status, body = self.post({"argv": ["gcloud", "container", "clusters", "list"]})
        self.assertEqual(200, status, body)
        self.assertEqual(
            {"tool": "gcloud", "subcommand": "container", "outcome": "admitted", "flag": "none"}, self.only_series()
        )

    def test_a_local_only_admit_counts_admitted_local(self):
        status, body = self.post({"argv": ["kubectl", "version", "--client"]})
        self.assertEqual(200, status, body)
        (_, kwargs), = self.executor.calls
        self.assertTrue(kwargs["confined"].isolated)
        self.assertEqual("admitted-local", self.only_series()["outcome"])

    def test_a_refusal_names_its_flag_and_never_the_value(self):
        for argv, flag in (
            (["gcloud", "container", "fleet", "rollouts", "list", "--location=us-east1"], "--location"),
            (["gcloud", "container", "clusters", "list", "--project=proj-b"], "--project"),
            (["gcloud", "container", "clusters", "describe", "cluster-a", "--zone=us-east1-b"], "--zone"),
        ):
            with self.subTest(argv=argv):
                CredentialProxyHandler.metrics = credential_proxy.ProxyMetrics()
                status, body = self.post({"argv": argv})
                self.assert_refused(status, body, task_confinement.RULE_TASK_TARGET)
                labels = self.only_series()
                self.assertEqual(("refused", flag), (labels["outcome"], labels["flag"]))
                exposition = CredentialProxyHandler.metrics.render()
                for value in ("us-east1", "proj-b", "proj-a", "cluster-a", "us-central1"):
                    self.assertNotIn(value, exposition)

    def test_a_refusal_that_names_no_flag_counts_other(self):
        status, body = self.post({"argv": ["kubectl", "get", "pods", f"--context={OTHER_CONTEXT}"]})
        self.assert_refused(status, body, task_confinement.RULE_TASK_TARGET)
        labels = self.only_series()
        self.assertEqual(("refused", "other"), (labels["outcome"], labels["flag"]))

    def test_a_denylist_answer_counts_refused_denylist(self):
        status, body = self.post({"argv": ["kubectl", "create", "token", "sa", "--help"]})
        self.assert_refused(status, body, "kubernetes.token-disclosure")
        self.assertEqual("refused-denylist", self.only_series()["outcome"])

    def test_a_local_only_shape_the_denylist_does_not_match_counts_refused(self):
        # policy_argv is set (the read-only policy judged the help-shaped
        # argv) but the denylist has no rule for it: a confinement refusal,
        # answered with the read-only gate's body, not refused-denylist.
        status, body = self.post({"argv": ["kubectl", "delete", "pod", "x", "--help"]})
        self.assertEqual(403, status, body)
        self.assertNotEqual("kubernetes.token-disclosure", body.get("rule"))
        self.assertEqual([], self.executor.calls)
        labels = self.only_series()
        self.assertEqual(("refused", "other"), (labels["outcome"], labels["flag"]))

    def test_another_caller_adds_no_series(self):
        self.principal = dataclasses.replace(self.principal, role=credential_proxy.CALLER_ROLE_CHAT)
        CredentialProxyHandler.authenticator = _StubAuthenticator(self.principal)
        self.post({"argv": ["gcloud", "container", "clusters", "list", "--project=proj-b"]}, token=None)
        self.assertEqual([], self.series())


# A synthetic token of a shape credential_shapes redacts.
_PROFILE_OUTPUT_TOKEN = "ghp_SyntheticProfileOutput0123456789abcdef"


class _OutputExecutor(_RecordingExecutor):
    """Answers every command with the result a test sets."""

    def __init__(self, result):
        super().__init__()
        self.result = result

    def execute(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        return self.result


class ProfileExecOutputRedactionTest(unittest.TestCase):
    """A profile worker's exec output loses its credential shapes; the rest of the reply stands.

    The route end to end as ProfileRouteTest drives it (its fixture, borrowed
    rather than inherited so its tests do not run twice), with an executor
    whose answer the test chooses.
    """

    setUp = ProfileRouteTest.setUp
    _restore = staticmethod(ProfileRouteTest._restore)
    set_gate = ProfileRouteTest.set_gate
    post = ProfileRouteTest.post

    def answer(self, **fields):
        values = dict(exit_code=0, stdout="", stderr="", duration_ms=0, truncated=False, timed_out=False)
        values.update(fields)
        CredentialProxyHandler.executor = _OutputExecutor(credential_proxy.ExecutionResult(**values))

    def test_a_profile_workers_stdout_and_stderr_are_redacted(self):
        self.answer(
            stdout=f"data:\n  token: {_PROFILE_OUTPUT_TOKEN}\n  region: us-central1\n",
            stderr=f"Authorization: Bearer {_PROFILE_OUTPUT_TOKEN}\n",
            stdout_bytes=64,
        )
        status, body = self.post({"argv": ["kubectl", "get", "configmap", "app", "-o", "yaml"]})
        self.assertEqual(200, status, body)
        self.assertEqual("data:\n  token: [REDACTED]\n  region: us-central1\n", body["stdout"])
        self.assertEqual("Authorization: Bearer [REDACTED]\n", body["stderr"])
        self.assertEqual(64, body["bytesWritten"])
        self.assertTrue(any("command output redacted" in record and "shapes=2" in record for record in self.records))
        self.assertFalse(any(_PROFILE_OUTPUT_TOKEN in record for record in self.records), self.records)

    def test_a_profile_workers_exit_code_is_kept(self):
        self.answer(exit_code=1, stderr=f"error: token {_PROFILE_OUTPUT_TOKEN} rejected\n")
        status, body = self.post({"argv": ["kubectl", "get", "pods"]})
        self.assertEqual(200, status, body)
        self.assertEqual((1, "completed"), (body["exitCode"], body["status"]))
        self.assertEqual("error: token [REDACTED] rejected\n", body["stderr"])

    def test_a_profile_workers_cut_stdout_is_redacted_across_the_cut(self):
        cut = "value: " + _PROFILE_OUTPUT_TOKEN[:12]
        self.answer(stdout=cut, truncated=True, stdout_truncated=True, stdout_bytes=len(cut), output_limit=len(cut))
        status, body = self.post({"argv": ["kubectl", "get", "configmap", "app", "-o", "yaml"]})
        self.assertEqual(200, status, body)
        self.assertEqual("value: [REDACTED]", body["stdout"])
        self.assertEqual((True, len(cut)), (body["stdoutTruncated"], body["bytesWritten"]))

    # A read that prints a stored value's bytes as they are.
    RAW_VALUE_ARGV = ["kubectl", "get", "configmap", "app", "-o", "jsonpath={.data.app}"]

    @staticmethod
    def as_captured(text, encoding):
        """`text` in `encoding`, as the executor hands a command's bytes on (`_bounded_text`)."""
        raw = text.encode(encoding)
        return credential_proxy._bounded_text(raw, len(raw))[0]

    def test_a_profile_workers_stream_with_nul_characters_and_a_shape_under_them_is_the_note(self):
        stdout = self.as_captured(f"data:\n  token: {_PROFILE_OUTPUT_TOKEN}\n  region: us-central1\n", "utf-16-le")
        self.answer(stdout=stdout, stderr="warning: 1 object skipped\n", stdout_bytes=len(stdout))
        status, body = self.post({"argv": self.RAW_VALUE_ARGV})
        self.assertEqual(200, status, body)
        self.assertEqual(credential_proxy.EXEC_OUTPUT_WITHHELD.format(stream="stdout"), body["stdout"])
        self.assertEqual(("warning: 1 object skipped\n", 0, "completed"), (body["stderr"], body["exitCode"], body["status"]))
        self.assertEqual(len(stdout), body["bytesWritten"])
        self.assertTrue(any("command output redacted" in record and "shapes=1" in record for record in self.records))
        # Nothing of the stream is in the answer or in a log line, with the
        # NUL characters or without them.
        for text in [*body.values(), *self.records]:
            self.assertNotIn(credential_proxy.EXEC_OUTPUT_NUL, str(text))
            self.assertNotIn(_PROFILE_OUTPUT_TOKEN[:8], str(text))

    def test_a_profile_workers_printed_value_with_escaped_nul_characters_and_a_shape_is_the_note(self):
        # A JSON object whose value has each NUL character as the escape `\u0000`.
        value = self.as_captured(f"token: {_PROFILE_OUTPUT_TOKEN}\n", "utf-16-le")
        stdout = json.dumps({"apiVersion": "v1", "kind": "ConfigMap", "data": {"app": value}}, indent=4) + "\n"
        self.assertNotIn(credential_proxy.EXEC_OUTPUT_NUL, stdout)
        self.answer(stdout=stdout, stdout_bytes=len(stdout))
        status, body = self.post({"argv": ["kubectl", "get", "configmap", "app", "-o", "json"]})
        self.assertEqual(200, status, body)
        self.assertEqual(credential_proxy.EXEC_OUTPUT_WITHHELD.format(stream="stdout"), body["stdout"])
        self.assertEqual(("", 0, len(stdout)), (body["stderr"], body["exitCode"], body["bytesWritten"]))
        self.assertTrue(any("command output redacted" in record and "shapes=1" in record for record in self.records))
        for text in [*body.values(), *self.records]:
            self.assertNotIn(_PROFILE_OUTPUT_TOKEN[:8], credential_proxy.EXEC_OUTPUT_NUL_FORMS.sub("", str(text)))

    def test_a_profile_workers_stream_with_nul_characters_and_no_shape_is_as_it_came(self):
        stdout = self.as_captured("pod web-0 started\nready 1/1\n", "utf-16-le")
        self.answer(stdout=stdout, stdout_bytes=len(stdout))
        status, body = self.post({"argv": self.RAW_VALUE_ARGV})
        self.assertEqual(200, status, body)
        self.assertEqual((stdout, ""), (body["stdout"], body["stderr"]))
        self.assertFalse(any("command output redacted" in record for record in self.records), self.records)


class ChangedDefaultTest(unittest.TestCase):
    """A stored default that changed anyway does not move a profile's call.

    The real executor runs stub CLIs that resolve their target the way the
    real ones do: an explicit flag first, then the stored default. The
    defaults here point elsewhere (a gcloud configuration naming another
    project, region and cluster; a kubeconfig whose current-context is
    another cluster), as if a write had got past the refusals. The call still
    reaches the token's target, because the injected flags beat the defaults.
    """

    GCLOUD_STUB = """#!{python}
import sys
args = sys.argv[1:]
def flag(name, default):
    value = default
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            value = args[i + 1]
        elif a.startswith(name + "="):
            value = a.split("=", 1)[1]
    return value
# The stored configuration, changed to point elsewhere.
print("project=" + flag("--project", "other-project"))
print("location=" + flag("--location", "europe-west1"))
print("cluster=" + flag("--cluster", "cluster-b"))
"""

    KUBECTL_STUB = """#!{python}
import os, sys
args = sys.argv[1:]
context = None
for i, a in enumerate(args):
    if a == "--context" and i + 1 < len(args):
        context = args[i + 1]
    elif a.startswith("--context="):
        context = a.split("=", 1)[1]
if context is None:
    for line in open(os.environ["KUBECONFIG"]):
        if line.startswith("current-context:"):
            context = line.split(":", 1)[1].strip()
print("context=" + context)
"""

    def setUp(self):
        import sys
        import tempfile

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        for attribute in ("policy", "executor", "enforce_read_only", "max_request_bytes", "authenticator", "profile_gate"):
            self.addCleanup(
                ProfileRouteTest._restore, attribute, attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        policy_path = root / "policy.json"
        policy_path.write_text(json.dumps({"blockedMessage": "blocked", "rules": []}), encoding="utf-8")
        CredentialProxyHandler.policy = Policy.load(str(policy_path))
        executor = credential_proxy.CommandExecutor(
            timeout_seconds=10, max_output_bytes=4096, state_dir=str(root / "state"), scoped_pool=None,
        )
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for name, body in (("gcloud", self.GCLOUD_STUB), ("kubectl", self.KUBECTL_STUB)):
            stub = bin_dir / name
            stub.write_text(body.format(python=sys.executable), encoding="utf-8")
            stub.chmod(0o755)
            executor.executables[name] = str(stub)
        # The kubeconfig the broker resolves for the target, with its
        # current-context moved to another cluster; and the host's, which a
        # call naming no cluster must never reach.
        self.resolved = []
        target_file = root / "target.yaml"
        target_file.write_text(f"apiVersion: v1\nkind: Config\ncurrent-context: {OTHER_CONTEXT}\n", encoding="utf-8")

        def resolve(context, scoped=True):
            self.resolved.append(context)
            return target_file

        executor._resolve_kubeconfig = resolve
        executor._default_kubeconfig = mock.Mock(side_effect=AssertionError("the host kubeconfig was resolved"))
        CredentialProxyHandler.executor = executor
        CredentialProxyHandler.max_request_bytes = 1 << 20
        CredentialProxyHandler.enforce_read_only = True
        CredentialProxyHandler.authenticator = _StubAuthenticator(credential_proxy.Principal(
            workload=PROFILE_SA, role=credential_proxy.CALLER_ROLE_PROFILE, pod=POD, pod_uid=POD_UID,
        ))
        CredentialProxyHandler.profile_gate = credential_proxy.ProfileTaskGate(
            trusted=tuple(DOC["trusted"]),
            identities={PROFILE_SA: task_credential.ProfileIdentity("auditor", "read")},
            max_lifetime_raw="1h",
            clock=lambda: VALID["now"],
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def run_bare(self, argv):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}/v1/exec",
            data=json.dumps({"argv": argv}).encode("utf-8"),
            headers={"Content-Type": "application/json", credential_proxy.TASK_CREDENTIAL_HEADER: VALID["token"]},
            method="POST",
        )
        with urllib.request.urlopen(request) as response:
            body = json.loads(response.read())
        self.assertEqual(0, body["exitCode"], body)
        return dict(line.split("=", 1) for line in body["stdout"].splitlines())

    def test_a_bare_gcloud_call_reaches_the_target_whatever_the_stored_default(self):
        seen = self.run_bare(["gcloud", "container", "node-pools", "list"])
        self.assertEqual({"project": "proj-a", "location": "us-central1", "cluster": "cluster-a"}, seen)
        seen = self.run_bare(["gcloud", "container", "clusters", "list"])
        self.assertEqual(("proj-a", "us-central1"), (seen["project"], seen["location"]))

    def test_a_bare_kubectl_call_reaches_the_target_whatever_the_current_context(self):
        seen = self.run_bare(["kubectl", "get", "pods"])
        self.assertEqual({"context": CONTEXT}, seen)
        self.assertEqual([CONTEXT], self.resolved)

    def post(self, argv, token=VALID["token"]):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers[credential_proxy.TASK_CREDENTIAL_HEADER] = token
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}/v1/exec",
            data=json.dumps({"argv": argv}).encode("utf-8"), headers=headers, method="POST",
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def test_a_kubeconfig_inside_a_flag_value_never_resolves(self):
        # The confinement and the executor read argv once, the same way: a
        # `--kubeconfig` or `--context` sitting where a value goes is refused,
        # never resolved by a second, arity-blind scan.
        for argv in (
            ["kubectl", "config", "get-contexts", "-n", f"--kubeconfig={OTHER_CONTEXT}"],
            ["kubectl", "get", "pods", "-l", "--kubeconfig", OTHER_CONTEXT],
            ["kubectl", "get", "pods", "--field-selector", f"--kubeconfig={OTHER_CONTEXT}"],
            ["kubectl", "get", "pods", "--namespace", f"--context={OTHER_CONTEXT}"],
        ):
            with self.subTest(argv=argv):
                self.resolved.clear()
                status, body = self.post(argv)
                self.assertNotEqual(200, status, body)
                self.assertNotIn(OTHER_CONTEXT, self.resolved)

    def test_get_credentials_with_help_is_an_isolated_help_read(self):
        # Local-only (--help) runs isolated: no get-credentials handling, so
        # no endpoint describe of the cluster the argv names and no
        # kubeconfig, but the synopsis does run (#4298: it ended as a 400).
        executor = CredentialProxyHandler.executor
        describe = mock.Mock(side_effect=AssertionError("a GKE describe ran"))
        executor._endpoint_decision = describe
        executor._execute_get_credentials = mock.Mock(side_effect=AssertionError("get-credentials handling ran"))
        plain = executor._execute
        kubeconfigs = []

        def run(command, **kwargs):
            kubeconfigs.append(kwargs.get("kubeconfig_path"))
            return plain(command, **kwargs)

        executor._execute = run
        for argv in (
            ["gcloud", "container", "clusters", "get-credentials", "cluster-b", "--location=europe-west1",
             "--project=proj-b", "--help"],
            ["gcloud", "container", "clusters", "get-credentials", "cluster-a", "--help"],
            ["gcloud", "container", "clusters", "get-credentials", "c", "--help"],
        ):
            for token in (VALID["token"], None):
                with self.subTest(argv=argv, task=token is not None):
                    kubeconfigs.clear()
                    self.resolved.clear()
                    status, body = self.post(argv, token=token)
                    self.assertEqual(200, status, body)
                    self.assertEqual(0, body["exitCode"], body)
                    self.assertEqual([Path(os.devnull)], kubeconfigs)
                    self.assertEqual([], self.resolved)
        describe.assert_not_called()
        executor._execute_get_credentials.assert_not_called()

    def test_get_credentials_with_flags_between_its_words_is_still_get_credentials(self):
        # Spelt with a flag between the command words, it still reaches the
        # one path that writes a kubeconfig into a scratch file, never a plain
        # run against the broker's own kubeconfig.
        fetched = []

        def fetch(command, stdin, cwd, wants_kubeconfig, caller=None):
            fetched.append(command[1:])
            return credential_proxy.ExecutionResult(
                exit_code=0, stdout="", stderr="", duration_ms=0, truncated=False, timed_out=False,
            )

        CredentialProxyHandler.executor._execute_get_credentials = fetch
        plain = mock.Mock(side_effect=AssertionError("get-credentials ran as a plain command"))
        CredentialProxyHandler.executor._execute = plain
        for argv in (
            ["gcloud", "container", "clusters", "--location=us-central1", "get-credentials", "cluster-a"],
            ["gcloud", "container", "--project=proj-a", "clusters", "get-credentials", "cluster-a"],
            ["gcloud", "--project", "proj-a", "container", "clusters", "get-credentials", "--location",
             "us-central1", "cluster-a"],
        ):
            with self.subTest(argv=argv):
                fetched.clear()
                status, body = self.post(argv)
                self.assertEqual(200, status, body)
                self.assertEqual(1, len(fetched))
                self.assertEqual(["container", "clusters", "get-credentials"], fetched[0][:3])
        plain.assert_not_called()


class ParseOnceTest(unittest.TestCase):
    """One arity-aware parse, one canonical argv, one structure the executor reads."""

    def test_a_flag_shaped_value_is_refused(self):
        for argv in (
            ["kubectl", "config", "get-contexts", "-n", f"--kubeconfig={OTHER_CONTEXT}"],
            ["kubectl", "get", "pods", "-l", "--kubeconfig", OTHER_CONTEXT],
            ["kubectl", "get", "pods", "-n", "--context", OTHER_CONTEXT],
            ["kubectl", "get", "pods", "--namespace=--kubeconfig=x"],
            ["kubectl", "get", "pods", "-n"],
            ["gcloud", "container", "clusters", "list", "--format", "--project=proj-b"],
        ):
            for target in (TARGET, None):
                with self.subTest(argv=argv, target=target):
                    with self.assertRaises(ConfinementRefusal):
                        confine(argv, None, target)

    def test_the_kubectl_argv_is_canonical(self):
        confined = confine(
            ["kubectl", "--namespace", "ns", "get", "-l", "app=x", f"--kubeconfig={CONTEXT}", "pods", "-A"], None, TARGET,
        )
        self.assertEqual(
            ["kubectl", "get", "pods", f"--context={CONTEXT}", "--namespace=ns", "--selector=app=x", "--all-namespaces"],
            confined.argv,
        )
        self.assertEqual(CONTEXT, confined.kubeconfig_context)
        self.assertEqual(("get", "pods"), confined.words)
        # A shorthand takes its value with pflag's arity and is written long.
        self.assertEqual(
            ["kubectl", "get", "pods", f"--context={CONTEXT}", "--namespace=ns", "--output=json"],
            confine(["kubectl", "get", "pods", "-n", "ns", "-ojson"], None, TARGET).argv,
        )
        # Nothing the caller wrote is a --kubeconfig or --context any more:
        # only the one --context the confinement injects.
        for argv in (
            ["kubectl", "get", "pods", "-n", "ns", f"--context={CONTEXT}"],
            ["kubectl", "--kubeconfig", CONTEXT, "get", "pods"],
        ):
            with self.subTest(argv=argv):
                got = confine(argv, None, TARGET).argv
                self.assertEqual([f"--context={CONTEXT}"], [a for a in got if a.startswith(("--context", "--kubeconfig"))])

    def test_the_gcloud_argv_is_canonical_command_words_first(self):
        for argv in (
            ["gcloud", "container", "clusters", "--location=us-central1", "get-credentials", "cluster-a"],
            ["gcloud", "container", "--project=proj-a", "clusters", "get-credentials", "cluster-a"],
            ["gcloud", "--project", "proj-a", "container", "clusters", "get-credentials", "-z", "us-central1", "cluster-a"],
        ):
            with self.subTest(argv=argv):
                confined = confine(argv, None, TARGET)
                self.assertEqual(["gcloud", "container", "clusters", "get-credentials"], confined.argv[:4])
                self.assertEqual("cluster-a", confined.argv[-1])
                self.assertTrue(confined.get_credentials)
                self.assertTrue(credential_proxy._is_get_credentials(confined.argv))
                self.assertEqual(TARGET, credential_proxy._get_credentials_target(confined.argv))
        self.assertEqual(
            ["gcloud", "container", "clusters", "get-credentials", "--project=proj-a", "--zone=us-central1", "cluster-a"],
            confine(["gcloud", "container", "clusters", "get-credentials", "-z", "us-central1", "cluster-a"],
                    None, TARGET).argv,
        )

    def test_a_local_only_command_runs_isolated_with_a_target_too(self):
        for argv in (
            ["gcloud", "container", "clusters", "get-credentials", "cluster-b", "--location=europe-west1",
             "--project=proj-b", "--help"],
            ["gcloud", "container", "clusters", "list", "--help"],
            ["gcloud", "version"],
            ["kubectl", "version", "--client"],
            ["kubectl", "get", "pods", "--help"],
            ["kubectl", "config", "current-context"],
        ):
            for target in (TARGET, None):
                with self.subTest(argv=argv, target=target):
                    confined = confine(argv, None, target)
                    self.assertTrue(confined.isolated)
                    self.assertIsNone(confined.kubeconfig_context)
                    # Nothing injected: no context, no project of the target's.
                    self.assertNotIn(f"--context={CONTEXT}", confined.argv)
                    self.assertNotIn(f"--project={TARGET.project}", confined.argv)

    def test_every_local_only_command_passes_the_read_only_policy(self):
        # What the confinement admits as local-only must be what command_policy
        # admits downstream; otherwise the refusal text promises a command the
        # broker then refuses under another rule.
        for argv in (
            ["kubectl", "version", "--client"],
            ["kubectl", "get", "pods", "--help"],
            ["kubectl", "config", "get-contexts"],
            ["kubectl", "config", "current-context"],
            ["gcloud", "version"],
            ["gcloud", "--help"],
            ["gcloud", "container", "clusters", "list", "--help"],
        ):
            with self.subTest(argv=argv):
                confined = confine(argv, None, None)
                self.assertTrue(command_policy.evaluate(confined.argv).allowed, confined.argv)
        for argv in (
            ["kubectl", "config", "view"],
            ["kubectl", "config", "view", "--flatten"],
            ["kubectl", "config", "get-clusters"],
            ["kubectl", "config", "get-users"],
            ["kubectl", "help"],
            ["kubectl", "options"],
            ["gcloud", "help"],
            ["gcloud", "topic"],
            ["gcloud", "--version"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(ConfinementRefusal):
                    confine(argv, None, None)
        # --help is local-only only where the policy admits the command: the
        # dynamic path, not just the static lists above (#4298). A refused
        # one carries the policy's rule and message, with or without a task.
        for argv in (
            ["kubectl", "apply", "--help"],
            ["kubectl", "delete", "--help"],
            ["kubectl", "rollout", "restart", "--help"],
            ["gcloud", "components", "list", "--help"],
            ["gcloud", "init", "--help"],
        ):
            decision = command_policy.evaluate(argv)
            for target in (TARGET, None):
                with self.subTest(argv=argv, target=target):
                    with self.assertRaises(ConfinementRefusal) as refused:
                        confine(argv, None, target)
                    self.assertEqual(decision.rule_id, refused.exception.rule)
                    self.assertEqual(decision.message, str(refused.exception))
        for argv in (
            ["kubectl", "rollout", "status", "--help"],
            ["gcloud", "container", "clusters", "get-credentials", "c", "--help"],
        ):
            for target in (TARGET, None):
                with self.subTest(argv=argv, target=target):
                    confined = confine(argv, None, target)
                    self.assertTrue(confined.isolated)
                    self.assertFalse(confined.get_credentials)
                    self.assertTrue(command_policy.evaluate(confined.argv).allowed, confined.argv)
        # --version is not local beside a command: it is confined like any read.
        with self.assertRaisesRegex(ConfinementRefusal, "--project"):
            confine(["gcloud", "container", "clusters", "list", "--project=proj-b", "--version"], None, TARGET)


class ConfinedExecutionTest(unittest.TestCase):
    """The executor runs a profile call from the confinement's structure, not a re-parse."""

    def setUp(self):
        executor = credential_proxy.CommandExecutor.__new__(credential_proxy.CommandExecutor)
        executor.executables = {"kubectl": "/bin/kubectl", "gcloud": "/bin/gcloud"}
        executor.kubectl_timeout_seconds = 60
        executor.scoped_pool = None
        self.seen = {}

        def fake_execute(command, **kwargs):
            self.seen["command"], self.seen["kwargs"] = command, kwargs
            return credential_proxy.ExecutionResult(exit_code=0, stdout="", stderr="", duration_ms=0, truncated=False, timed_out=False)

        executor._execute = fake_execute
        executor._default_kubeconfig = mock.Mock(side_effect=AssertionError("the host kubeconfig was resolved"))
        self.resolved = []
        executor._resolve_kubeconfig = lambda context, scoped=True: self.resolved.append(context) or Path("/k")
        executor._reroute_kubeconfig_flags = mock.Mock(side_effect=AssertionError("argv was re-parsed for --kubeconfig"))
        executor._execute_get_credentials = mock.Mock(side_effect=AssertionError("get-credentials handling ran"))
        self.executor = executor

    def test_the_executor_reads_the_confined_structure_not_the_argv(self):
        confined = confine(["kubectl", "get", "pods"], None, TARGET)
        self.executor.execute(confined.argv, confined=confined)
        self.assertEqual([CONTEXT], self.resolved)
        self.assertEqual(Path("/k"), self.seen["kwargs"]["kubeconfig_path"])

    def test_an_isolated_structure_runs_against_no_kubeconfig(self):
        confined = confine(["gcloud", "container", "clusters", "list", "--help"], None, TARGET)
        self.executor.execute(confined.argv, confined=confined)
        self.assertEqual(Path(os.devnull), self.seen["kwargs"]["kubeconfig_path"])
        self.assertEqual([], self.resolved)
        # get-credentials --help is an isolated help read (#4298): no
        # get-credentials handling, no kubeconfig.
        confined = confine(["gcloud", "container", "clusters", "get-credentials", "cluster-b", "--help"], None, TARGET)
        self.assertFalse(confined.get_credentials)
        self.executor.execute(confined.argv, confined=confined)
        self.assertEqual(Path(os.devnull), self.seen["kwargs"]["kubeconfig_path"])
        self.assertEqual([], self.resolved)
        # The executor still refuses a structure that is isolated and
        # get-credentials both: it would describe a cluster an isolated call
        # reaches none of.
        with self.assertRaises(ValueError):
            self.executor.execute(confined.argv, confined=dataclasses.replace(confined, get_credentials=True))

    def test_an_argv_that_is_not_the_confined_one_is_refused(self):
        confined = confine(["kubectl", "get", "pods"], None, TARGET)
        with self.assertRaises(ValueError):
            self.executor.execute(["kubectl", "get", "pods", f"--kubeconfig={OTHER_CONTEXT}"], confined=confined)
        self.assertEqual([], self.resolved)


class ProfileSlotShareTest(unittest.TestCase):
    """Profile work holds a bounded share of the pool, and the shell keeps a slot."""

    def test_the_share_is_named_defaulted_and_clamped_to_the_background_cap(self):
        with mock.patch.dict(os.environ, {credential_proxy.ENV_PROFILE_SLOTS: ""}):
            self.assertEqual(4, credential_proxy.profile_slot_limit_from_env(6))
            # The default clamped on a small pod is expected, so it is quiet.
            with self.assertNoLogs(credential_proxy.LOGGER, level="WARNING"):
                self.assertEqual(2, credential_proxy.profile_slot_limit_from_env(2))
        for raw, background_cap, want, warns in (
            ("3", 6, 3, False),
            ("10", 6, 6, True),  # P = min(P, B): the interactive reserve stays free
            ("x", 6, 4, True),
            ("0", 6, 4, True),
            ("4", 2, 2, True),  # a budget-bound pod (admitted 4, B 2)
        ):
            with self.subTest(raw=raw, background_cap=background_cap):
                with mock.patch.dict(os.environ, {credential_proxy.ENV_PROFILE_SLOTS: raw}):
                    with self.assertLogs(credential_proxy.LOGGER, level="WARNING") if warns else contextlib.nullcontext():
                        self.assertEqual(want, credential_proxy.profile_slot_limit_from_env(background_cap))

    def test_a_profile_past_its_share_is_busy_and_the_shell_is_not(self):
        slots = credential_proxy.SessionSlots(
            1, role=credential_proxy.CALLER_ROLE_PROFILE, env_name=credential_proxy.ENV_PROFILE_SLOTS,
            bound=credential_proxy.ADMISSION_BOUND_PROFILE,
        )
        with slots.acquire(credential_proxy.CALLER_ROLE_PROFILE):
            with self.assertRaises(credential_proxy.CommandSlotUnavailable) as raised:
                with slots.acquire(credential_proxy.CALLER_ROLE_PROFILE):
                    pass
            self.assertEqual(credential_proxy.ADMISSION_BOUND_PROFILE, raised.exception.bound)
            self.assertIn(credential_proxy.ENV_PROFILE_SLOTS, str(raised.exception))
            for role in (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_SESSION):
                with slots.acquire(role):
                    pass
        with slots.acquire(credential_proxy.CALLER_ROLE_PROFILE):
            pass


class ProfileRouteTableTest(unittest.TestCase):
    def test_the_profile_role_reaches_exec_mcp_vcs_the_api_relay_and_the_audit_reports_alone(self):
        # The MCP relay narrows a profile caller to PROFILE_SERVER_TOOLS inside
        # its handler (#3658), the version-control routes to the reads and the
        # permit-gated writes (#3993), the audit-report routes to the report
        # rules (#5619), the schedule tool's route to its fail-closed answer
        # (schedule_tool), the Cloud API relay to PROFILE_API_RELAY_RULES
        # on the project of the task, the sa-role-watch reads to that
        # script's report credential (report_sa_role_watch_permits), and the
        # upgrade-readiness watch's reads to its own
        # (report_upgrade_readiness_watch_permits), the listing-none watch's
        # read to its own (report_listing_none_watch_permits), the weekday
        # recap's events read likewise (report_eod_report_permits), the
        # findings read routes to the findings read rule
        # (findings_read_permitted) and the two findings write routes to the
        # findings write rule (findings_write_permitted); every other route
        # stays closed to the role.
        reached = {
            "/v1/exec",
            credential_proxy.schedule_tool.SCHEDULE_ROUTE,
            credential_proxy.mcp_policy.MCP_RELAY_PREFIX,
            "/v1/vcs/",
            credential_proxy.AUDIT_REPORTS_PREFIX,
            credential_proxy.FINDINGS_PREFIX,
            credential_proxy.API_RELAY_PREFIX,
            credential_proxy.SA_ROLE_WATCH_PREFIX,
            credential_proxy.UPGRADE_READINESS_WATCH_PREFIX,
            credential_proxy.LISTING_NONE_WATCH_PREFIX,
            credential_proxy.EOD_REPORT_PREFIX,
        }
        for prefix, roles in credential_proxy.ROUTE_ROLES:
            with self.subTest(prefix=prefix):
                self.assertEqual(prefix in reached, credential_proxy.CALLER_ROLE_PROFILE in roles)

    def test_the_broker_and_the_verifier_name_one_permit(self):
        self.assertEqual(task_credential.PERMIT_VCS_PROPOSAL_CREATE, credential_proxy.VCS_PROPOSAL_CREATE_PERMIT)
        self.assertIn(credential_proxy.VCS_PROPOSAL_CREATE_PERMIT, task_credential.KNOWN_PERMITS)

    def test_the_profile_vcs_verbs_are_the_reads_and_the_three_gated_writes(self):
        self.assertEqual(PROFILE_VCS_READS | PROFILE_VCS_WRITES, credential_proxy.ROLE_VCS_VERBS[credential_proxy.CALLER_ROLE_PROFILE])
        self.assertEqual(PROFILE_VCS_WRITES, credential_proxy.PROFILE_PERMIT_GATED_VCS_VERBS)
        self.assertEqual(frozenset(), PROFILE_VCS_READS & vcs_broker.WRITE_VERBS)

    def test_an_ungated_profile_write_is_refused_at_import(self):
        for verb in ("branch-delete", "proposal-comment", "issue-create"):
            with self.subTest(verb=verb), self.assertRaisesRegex(ValueError, "without the task credential's permit"):
                credential_proxy._validate_role_vcs_verbs(
                    {credential_proxy.CALLER_ROLE_PROFILE: frozenset({"proposal-view", verb})}
                )
        with self.assertRaisesRegex(ValueError, "does not manage"):
            credential_proxy._validate_role_vcs_verbs(
                {credential_proxy.CALLER_ROLE_MCP: frozenset({"proposal-view", "snapshot"})}
            )
        # `snapshot` passes for the profile role only while
        # vcs_snapshot_is_managed_only, the question that the dispatch asks
        # before it reads a snapshot's source, says yes for the role and the
        # verb: with an answer of no, it is refused.
        selected = {credential_proxy.CALLER_ROLE_PROFILE: frozenset({"proposal-view", "snapshot"})}
        credential_proxy._validate_role_vcs_verbs(selected)
        with self.assertRaisesRegex(ValueError, "not held to a managed repository"):
            credential_proxy._validate_role_vcs_verbs(selected, managed_only=lambda role, verb: False)
        # The check asks for the profile role: an answer of yes for each other
        # role is no hold of this one.
        with self.assertRaisesRegex(ValueError, "not held to a managed repository"):
            credential_proxy._validate_role_vcs_verbs(
                selected, managed_only=lambda role, verb: role != credential_proxy.CALLER_ROLE_PROFILE
            )
        # `capabilities` passes only while vcs_verb_asks_managed_list, the
        # question that the dispatch asks, says yes for the profile role and the
        # verb: with an answer of no, it is refused.
        ungated = {credential_proxy.CALLER_ROLE_PROFILE: frozenset({"proposal-view", "capabilities"})}
        credential_proxy._validate_role_vcs_verbs(ungated)
        with self.assertRaisesRegex(ValueError, "not held to the managed list"):
            credential_proxy._validate_role_vcs_verbs(ungated, asks_managed_list=lambda role, verb: False)
        credential_proxy._validate_role_vcs_verbs(credential_proxy.ROLE_VCS_VERBS)

    def test_the_snapshot_hold_names_one_verb_and_two_roles(self):
        # vcs_snapshot_is_managed_only says yes for `snapshot` and for the
        # curator and the profile role, and for no other pair of a role and a
        # verb. The shipped profile set holds no role-selected verb.
        held = {
            (role, verb)
            for role in (*sorted(credential_proxy.CALLER_ROLES), "")
            for verb in sorted(vcs_broker.VCS_VERBS)
            if credential_proxy.vcs_snapshot_is_managed_only(role, verb)
        }
        self.assertEqual(
            {(credential_proxy.CALLER_ROLE_CURATOR, "snapshot"), (credential_proxy.CALLER_ROLE_PROFILE, "snapshot")},
            held,
        )
        self.assertEqual(frozenset({"snapshot"}), vcs_broker.ROLE_SELECTED_VERBS)
        self.assertEqual(
            frozenset(),
            credential_proxy.ROLE_VCS_VERBS[credential_proxy.CALLER_ROLE_PROFILE] & vcs_broker.ROLE_SELECTED_VERBS,
        )
        self.assertEqual(
            {credential_proxy.CALLER_ROLE_CURATOR, credential_proxy.CALLER_ROLE_PROFILE},
            set(credential_proxy.SNAPSHOT_MANAGED_ONLY_REFUSALS),
        )

    def test_a_role_selected_verb_that_is_added_later_is_refused_for_the_profile_role_at_import(self):
        # The hold names `snapshot`. A verb that becomes role-selected later is
        # not held by it, so the import check refuses the verb in the profile
        # role's set until the dispatch holds it too. `clone` stands in for
        # such a verb: it is in the shipped profile set.
        self.assertIn("clone", credential_proxy.ROLE_VCS_VERBS[credential_proxy.CALLER_ROLE_PROFILE])
        later = vcs_broker.ROLE_SELECTED_VERBS | {"clone"}
        with mock.patch.object(vcs_broker, "ROLE_SELECTED_VERBS", later):
            with self.assertRaisesRegex(ValueError, "clone is not held to a managed repository"):
                credential_proxy._validate_role_vcs_verbs(credential_proxy.ROLE_VCS_VERBS)
        credential_proxy._validate_role_vcs_verbs(credential_proxy.ROLE_VCS_VERBS)

    def test_a_profile_write_outside_the_ownership_check_is_refused_at_import(self):
        # A write added to the profile role and to the permit set, but not to
        # the ownership set, would reach any proposal in a managed repository.
        table = {
            credential_proxy.CALLER_ROLE_PROFILE: credential_proxy.ROLE_VCS_VERBS[credential_proxy.CALLER_ROLE_PROFILE]
            | {"proposal-close"}
        }
        gated = credential_proxy.PROFILE_PERMIT_GATED_VCS_VERBS | {"proposal-close"}
        with self.assertRaisesRegex(ValueError, "without the ownership check"):
            credential_proxy._validate_role_vcs_verbs(table, gated, credential_proxy.PROFILE_OWNERSHIP_GATED_VCS_VERBS)
        with self.assertRaisesRegex(ValueError, "without the ownership check"):
            credential_proxy._validate_role_vcs_verbs(
                credential_proxy.ROLE_VCS_VERBS,
                credential_proxy.PROFILE_PERMIT_GATED_VCS_VERBS,
                frozenset({"publish", "proposal-update"}),
            )
        credential_proxy._validate_role_vcs_verbs(table, gated, credential_proxy.PROFILE_OWNERSHIP_GATED_VCS_VERBS | {"proposal-close"})

    def test_the_shim_and_the_broker_name_one_header(self):
        import credential_proxy_client

        self.assertEqual(credential_proxy.TASK_CREDENTIAL_HEADER, credential_proxy_client.TASK_CREDENTIAL_HEADER)

    def test_kubectl_and_gcloud_only(self):
        self.assertEqual(frozenset({"kubectl", "gcloud"}), credential_proxy.ROLE_EXECUTABLES[credential_proxy.CALLER_ROLE_PROFILE])


# The install's own forge login, and the repository every ownership case is on.
AGENT_LOGIN = "kube-agents[bot]"
OWNED_REPO = "acme/infra"


def _proposal(number, source, author=AGENT_LOGIN, source_repo=OWNED_REPO, state="open"):
    """A proposal as the providers translate one (the neutral shape)."""
    return {
        "number": number, "source": source, "sourceRepo": source_repo, "author": author,
        "state": state, "url": f"https://github.com/{OWNED_REPO}/pull/{number}",
    }


class _OwnershipForge:
    """The two reads require_agent_proposal makes: proposal-view and proposal-list."""

    verbs = ("proposal-view", "proposal-list")

    def __init__(self, proposals):
        self.proposals = dict(proposals)

    def proposal_view(self, api, repo, payload):
        return {"proposal": self.proposals[payload["number"]]}

    def proposal_list(self, api, repo, query):
        return {
            "proposals": [
                item for item in self.proposals.values()
                if item["source"] == query.get("source") and item["state"] == query.get("state")
            ]
        }


def _ownership_broker(forge, viewer, repo=OWNED_REPO):
    """What VcsBroker.require_agent_proposal reads off self: _bind and _viewer."""
    bound = type("Bound", (), {"forge": forge, "repo": repo, "api": staticmethod(lambda *a, **k: None)})()
    return type(
        "OwnershipBroker", (), {"_bind": lambda self, payload: bound, "_viewer": lambda self, b: viewer}
    )()


# The profile role's version-control verbs (#3993), spelled out here rather
# than read off the broker's table, so a change to either side is a red test.
PROFILE_VCS_READS = frozenset(
    {
        "clone", "proposal-view", "proposal-list", "proposal-commits", "branch-view", "identity", "issue-list",
        "issue-view", "capabilities",
    }
)
PROFILE_VCS_WRITES = frozenset({"publish", "proposal-create", "proposal-update"})
PERMIT = CASES["a permit"]
CLAIMS_ONLY = CASES["a claims-only credential: a requester, interactive, no target"]
# The claims-only shape with interactive stripped: no grant-checked turn, so
# no verifier admits it.
REQUESTER_NO_INTERACTIVE = CASES["no target, a requester and no interactive"]
# The task both fixture credentials name, and an expiry well past any test's clock.
TASK_ID = PERMIT["claims"]["task"]
FAR = 4_000_000_000.0


class ProfileTaskWritesTest(unittest.TestCase):
    """The per-task record on its own (#6400): the race, expiry, eviction and a restart."""

    def test_of_two_tasks_publishing_the_same_new_name_the_first_wins(self):
        record = credential_proxy.ProfileTaskWrites()
        asked = []

        def absent_while_the_second_task_arrives():
            # The first task's remote lookup is in flight when the second claims.
            asked.append("first")
            second = record.claim_branch("task-2", FAR, "r", "platform-agent/x", lambda: False)
            self.assertEqual((False, False), second)
            return False

        self.assertEqual((True, True), record.claim_branch("task-1", FAR, "r", "platform-agent/x", absent_while_the_second_task_arrives))
        self.assertEqual(["first"], asked)
        self.assertTrue(record.owns_branch("task-1", "r", "platform-agent/x"))
        self.assertFalse(record.owns_branch("task-2", "r", "platform-agent/x"))
        # The owner publishes again: allowed, not fresh.
        self.assertEqual((True, False), record.claim_branch("task-1", FAR, "r", "platform-agent/x", lambda: True))

    def test_entries_expire_with_the_task(self):
        now = [1000.0]
        record = credential_proxy.ProfileTaskWrites(clock=lambda: now[0])
        record.claim_branch("t", 1100.0, "r", "b", lambda: False)
        record.record_proposal("t", 1100.0, "r", 5)
        self.assertTrue(record.owns_branch("t", "r", "b") and record.owns_proposal("t", "r", 5))
        now[0] = 1100.0
        self.assertFalse(record.owns_branch("t", "r", "b"))
        self.assertFalse(record.owns_proposal("t", "r", 5))

    def test_a_fresh_record_owns_nothing(self):
        record = credential_proxy.ProfileTaskWrites()
        self.assertFalse(record.owns_branch("t", "r", "b"))
        self.assertFalse(record.owns_proposal("t", "r", 1))

    def test_past_the_cap_a_newcomer_is_refused_and_no_live_entry_is_dropped(self):
        record = credential_proxy.ProfileTaskWrites(max_entries=2)
        record.record_proposal("t1", FAR, "r", 1)
        record.claim_branch("t1", FAR, "r", "b1", lambda: False)
        # Full: another task's new proposal goes unrecorded, its new claim is refused.
        record.record_proposal("t2", FAR, "r", 2)
        self.assertEqual((False, False), record.claim_branch("t2", FAR, "r", "b2", lambda: False))
        self.assertFalse(record.owns_proposal("t2", "r", 2))
        self.assertFalse(record.owns_branch("t2", "r", "b2"))
        # The first task's live entries are all still there.
        self.assertTrue(record.owns_proposal("t1", "r", 1) and record.owns_branch("t1", "r", "b1"))

    def test_an_expired_entry_makes_room(self):
        now = [1000.0]
        record = credential_proxy.ProfileTaskWrites(clock=lambda: now[0], max_entries=1)
        record.record_proposal("t1", 1100.0, "r", 1)
        now[0] = 1200.0
        record.record_proposal("t2", 2000.0, "r", 2)
        self.assertTrue(record.owns_proposal("t2", "r", 2))

    def test_ownership_is_per_repository(self):
        # The same number or branch name in another repository is another task's question.
        record = credential_proxy.ProfileTaskWrites()
        record.record_proposal("t", FAR, "acme/infra", 5)
        record.claim_branch("t", FAR, "acme/infra", "platform-agent/x", lambda: False)
        self.assertTrue(record.owns_proposal("t", "acme/infra", 5))
        self.assertFalse(record.owns_proposal("t", "acme/other", 5))
        self.assertFalse(record.owns_branch("t", "acme/other", "platform-agent/x"))

    def test_a_pending_claim_admits_nobody_until_the_remote_says_free(self):
        # Two publishes of one new name from the same task: while the first's
        # lookup is in flight, the second is refused, so it can't ride a claim
        # the lookup is about to drop (the branch turned out to be on the remote).
        record = credential_proxy.ProfileTaskWrites()
        seen = []

        def present_and_raced():
            seen.append(record.claim_branch("t1", FAR, "r", "platform-agent/x", lambda: False))
            seen.append(record.owns_branch("t1", "r", "platform-agent/x"))
            return True

        self.assertEqual((False, False), record.claim_branch("t1", FAR, "r", "platform-agent/x", present_and_raced))
        self.assertEqual([(False, False), False], seen)
        self.assertFalse(record.owns_branch("t1", "r", "platform-agent/x"))

    def test_a_lookup_that_raises_releases_the_claim_and_raises(self):
        record = credential_proxy.ProfileTaskWrites()

        def broken():
            raise OSError("forge down")

        with self.assertRaises(OSError):
            record.claim_branch("t", FAR, "r", "b", broken)
        self.assertEqual((True, True), record.claim_branch("t2", FAR, "r", "b", lambda: False))

    def test_a_lookup_never_confirms_a_claim_that_replaced_its_own(self):
        # The first claim expires while its remote lookup is in flight, and the
        # same task claims the name afresh (and has it confirmed). The first
        # lookup returning must not count the replacement as its own.
        now = [1000.0]
        record = credential_proxy.ProfileTaskWrites(clock=lambda: now[0])

        def expire_and_replace():
            now[0] = 1200.0
            self.assertEqual((True, True), record.claim_branch("t", 5000.0, "r", "b", lambda: False))
            return False

        self.assertEqual((False, False), record.claim_branch("t", 1100.0, "r", "b", expire_and_replace))
        self.assertTrue(record.owns_branch("t", "r", "b"))

    def test_a_release_drops_only_the_holders_claim(self):
        record = credential_proxy.ProfileTaskWrites()
        record.claim_branch("t1", FAR, "r", "b", lambda: False)
        record.release_branch("t2", "r", "b")
        self.assertTrue(record.owns_branch("t1", "r", "b"))
        record.release_branch("t1", "r", "b")
        self.assertFalse(record.owns_branch("t1", "r", "b"))


class ProfileVcsRouteTest(unittest.TestCase):
    """POST /v1/vcs/<verb> for a profile caller, end to end over HTTP.

    Real fixture credentials through the real gate: "valid" carries no permit,
    "a permit" carries vcs:proposal-create, both bound to the same pod. The
    forge is a stand-in: every verb's route is a recording mock, and the
    managed list answers what each test says.
    """

    PAYLOAD = {
        "repository": "https://github.com/acme/infra", "number": 7, "branch": "platform-agent/fix",
        "title": "t", "body": "b",
    }

    setUp_base = ProfileRouteTest.setUp
    _restore = ProfileRouteHarness.__dict__["_restore"]
    set_gate = ProfileRouteTest.set_gate
    post = ProfileRouteTest.post

    def setUp(self):
        self.addCleanup(
            ProfileRouteTest._restore, "vcs", "vcs" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("vcs"),
        )
        self.setUp_base()
        vcs = mock.Mock()
        vcs.snapshot_source.side_effect = lambda repository: (repository, None)
        forge = mock.Mock()
        forge.name = "github"
        forge.hosts = ("github.com",)
        self.forge_stub = forge
        vcs.registry.resolve.return_value = (forge, "acme/infra")
        CredentialProxyHandler.vcs = vcs
        self.vcs = vcs
        self.routes = {verb: mock.Mock(return_value={"ok": verb}) for verb in vcs_broker.VCS_VERBS}
        patcher = mock.patch.object(credential_proxy.vcs_broker, "route_table", return_value=self.routes)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The ownership bar runs the real VcsBroker.require_agent_proposal
        # against a stand-in forge: proposal 7, on platform-agent/fix, is the
        # install's own.
        self.forge = _OwnershipForge({7: _proposal(7, "platform-agent/fix")})
        self.ownership = _ownership_broker(self.forge, viewer=AGENT_LOGIN)
        vcs.require_agent_proposal = mock.Mock(
            side_effect=lambda verb, payload: vcs_broker.VcsBroker.require_agent_proposal(self.ownership, verb, payload)
        )
        # The shell role's branch namespace rule runs the real
        # VcsBroker.require_agent_branch_namespace, which reads the payload alone.
        vcs.require_agent_branch_namespace = mock.Mock(
            side_effect=lambda payload: vcs_broker.VcsBroker.require_agent_branch_namespace(self.ownership, payload)
        )
        self.managed = mock.Mock(return_value=True)
        patcher = mock.patch.object(credential_proxy, "repository_is_managed", self.managed)
        patcher.start()
        self.addCleanup(patcher.stop)
        # acme/infra is a managed repository, not a project one: the project
        # gate (_project_repository_answer) reads its own list, which this
        # stand-in install doesn't mount.
        patcher = mock.patch.object(credential_proxy, "repository_is_project", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The task bar (#6400): a fresh record per test, seeded with what the
        # permit's task made, so the write tests below write on its own work.
        self.record = credential_proxy.ProfileTaskWrites()
        patcher = mock.patch.object(CredentialProxyHandler, "profile_task_writes", self.record)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.key = credential_proxy.task_repository_key(forge, "acme/infra")
        for branch in ("platform-agent/fix", "platform-agent/new-change"):
            self.own_branch(branch)
        self.record.record_proposal(TASK_ID, FAR, self.key, 7)

    def own_branch(self, branch, task=None):
        allowed, _ = self.record.claim_branch(task or TASK_ID, FAR, self.key, branch, lambda: False)
        assert allowed

    # proposal-create from a profile task carries only the fields every adapter
    # reads, so it gets a payload of its own.
    CREATE_PAYLOAD = {
        "repository": "https://github.com/acme/infra", "title": "t", "body": "b",
        "source": "platform-agent/new-change", "target": "main",
    }

    # proposal-update from a profile task carries only which proposal and its
    # text.
    UPDATE_PAYLOAD = {"repository": "https://github.com/acme/infra", "number": 7, "title": "t", "body": "b"}

    def payload_for(self, verb):
        if verb == credential_proxy.providers.BATCH_VERB:
            # The one verb that names its repositories in a list.
            return {"repositories": [self.PAYLOAD["repository"]], "shape": "head-revision"}
        return {"proposal-create": self.CREATE_PAYLOAD, "proposal-update": self.UPDATE_PAYLOAD}.get(verb, self.PAYLOAD)

    def vcs_post(self, verb, token):
        return self.post(self.payload_for(verb), token=token, path=f"/v1/vcs/{verb}")

    def assert_ran(self, verb, status, body):
        self.assertEqual(200, status, body)
        self.assertEqual({"ok": verb}, body)
        route = self.routes[verb]
        route.assert_called_once()
        self.assertEqual((self.payload_for(verb),), route.call_args.args)
        # `clone` and a role-selected `snapshot` get one keyword more: the set
        # of repository roles that the dispatch admits the caller for.
        self.assertEqual({"held_to"} if verb in self.VERBS_WITH_A_SET_OF_ROLES else set(), set(route.call_args.kwargs))

    VERBS_WITH_A_SET_OF_ROLES = frozenset({"clone", "snapshot"})

    def test_the_dispatch_hands_clone_the_roles_that_it_admits_the_caller_for(self):
        # Managed for each caller, and project for the planner's profile alone
        # (project_read_refusal).
        managed, with_project = frozenset({"managed"}), frozenset({"managed", "project"})
        shell = _StubAuthenticator(
            credential_proxy.Principal(workload="system:serviceaccount:ns:agent", uid="u", role=credential_proxy.CALLER_ROLE_SHELL)
        )
        for case, planner, authenticator, token, want in (
            ("the planner's profile", "auditor", None, VALID["token"], with_project),
            ("another profile", "planner", None, VALID["token"], managed),
            ("a profile, no planner named", "", None, VALID["token"], managed),
            ("the shell", "auditor", shell, None, managed),
        ):
            with self.subTest(case=case):
                self.reset()
                with mock.patch.object(CredentialProxyHandler, "planner_profile", planner):
                    if authenticator is not None:
                        with mock.patch.object(CredentialProxyHandler, "authenticator", authenticator):
                            status, body = self.vcs_post("clone", token)
                    else:
                        status, body = self.vcs_post("clone", token)
                self.assertEqual(200, status, body)
                self.routes["clone"].assert_called_once_with(self.payload_for("clone"), held_to=want)

    def test_the_dispatch_hands_a_role_selected_snapshot_each_role_but_project(self):
        shell = _StubAuthenticator(
            credential_proxy.Principal(workload="system:serviceaccount:ns:agent", uid="u", role=credential_proxy.CALLER_ROLE_SHELL)
        )
        no_role = credential_proxy.NullAuthenticator()
        want = frozenset({"managed", "context", "unregistered"})
        self.assertEqual(want, credential_proxy.ROLE_SELECTED_SNAPSHOT_ROLES)
        for case, authenticator in (("the shell", shell), ("a caller with no role", no_role)):
            with self.subTest(case=case):
                self.reset()
                with mock.patch.object(CredentialProxyHandler, "authenticator", authenticator):
                    status, body = self.vcs_post("snapshot", None)
                self.assertEqual(200, status, body)
                self.routes["snapshot"].assert_called_once_with(self.payload_for("snapshot"), held_to=want)
                # The set holds no role that the project gate answers for: the
                # gate admits no caller of a role-selected `snapshot`.
                role = authenticator.authenticate({}).role
                for planner in ("", "auditor"):
                    self.assertIsNotNone(credential_proxy.project_read_refusal(role, None, planner, "snapshot"))

    def assert_permit_refused(self, verb, status, body):
        self.assertEqual(403, status, body)
        self.assertEqual("CALLER_PERMIT_REQUIRED", body.get("code"), body)
        self.assertEqual(credential_proxy.RULE_CALLER_VCS_PERMIT, body["rule"])
        self.routes[verb].assert_not_called()
        # Refused before the managed list or the forge were asked anything.
        self.vcs.registry.resolve.assert_not_called()
        self.managed.assert_not_called()

    def reset(self):
        for route in self.routes.values():
            route.reset_mock()
        self.vcs.registry.resolve.reset_mock()
        self.managed.reset_mock()

    # -- reads -----------------------------------------------------------------

    def test_every_read_verb_runs_with_a_credential_and_no_permit(self):
        for verb in sorted(PROFILE_VCS_READS):
            with self.subTest(verb=verb):
                self.reset()
                status, body = self.vcs_post(verb, VALID["token"])
                self.assert_ran(verb, status, body)

    def test_a_project_task_runs_every_read_verb_as_a_cluster_task_does(self):
        # Row 7 of profile-reads-with-no-cluster.md: no route but /v1/exec reads
        # the target, so a project task reaches the read verbs a cluster task
        # does, with no permit.
        project = CASES["a project target"]["token"]
        for verb in sorted(PROFILE_VCS_READS):
            with self.subTest(verb=verb):
                self.reset()
                status, body = self.vcs_post(verb, project)
                self.assert_ran(verb, status, body)

    def test_a_forge_read_answer_is_redacted_and_a_clone_is_not(self):
        # A forge's text is tool output; a clone's answer is a base64 git
        # bundle, which redaction would corrupt, so it passes as built.
        token_shape = "ghp_SyntheticVcsAnswerToken0123456789abc"
        for verb in sorted(credential_proxy.REDACTED_VCS_READ_VERBS):
            with self.subTest(verb=verb):
                self.reset()
                self.routes[verb].return_value = {"body": f"see {token_shape}", token_shape: 1}
                status, body = self.vcs_post(verb, VALID["token"])
                self.assertEqual(200, status, body)
                self.assertEqual({"body": "see [REDACTED]", "[REDACTED]": 1}, body)
        bundle = {"bundleBase64": "AKIA" + "A" * 16, "branch": "main"}
        self.routes["clone"].return_value = bundle
        status, body = self.vcs_post("clone", VALID["token"])
        self.assertEqual((200, bundle), (status, body))
        self.assertEqual(
            {"clone", "identity", "capabilities", "publish", "proposal-create", "proposal-update"},
            set(PROFILE_VCS_READS | credential_proxy.PROFILE_PERMIT_GATED_VCS_VERBS) - credential_proxy.REDACTED_VCS_READ_VERBS,
        )

    def test_a_profile_vcs_request_takes_the_profile_share_and_the_background_class(self):
        # As on /v1/exec: a profile worker's clone or publish is bounded by
        # profile_slots and admitted as background work, so it can't spend the
        # interactive reserve the shell and the session pods keep.
        sessions, classes = [], []

        def session_slot(handler, role):
            sessions.append(role)
            return contextlib.nullcontext()

        def request_slot(handler, klass=credential_proxy.CLASS_INTERACTIVE):
            classes.append(klass)
            return contextlib.nullcontext()

        with mock.patch.object(CredentialProxyHandler, "_session_slot", session_slot), \
                mock.patch.object(CredentialProxyHandler, "_request_slot", request_slot):
            status, body = self.vcs_post("proposal-list", VALID["token"])
        self.assert_ran("proposal-list", status, body)
        self.assertEqual([credential_proxy.CALLER_ROLE_PROFILE], sessions)
        self.assertEqual([credential_proxy.CLASS_BACKGROUND], classes)

    def test_a_busy_answer_says_whether_it_came_before_admission(self):
        """vcs_call sends a request again only on a refusal that ran nothing (#6247)."""
        busy = credential_proxy.CommandSlotUnavailable("at the profile share", bound="profile")

        def refusing_slot(handler, role):
            raise busy

        with mock.patch.object(CredentialProxyHandler, "_session_slot", refusing_slot):
            status, body = self.vcs_post("proposal-create", PERMIT["token"])
        self.assertEqual(503, status, body)
        self.assertIs(True, body.get(credential_proxy.BUSY_BEFORE_ADMISSION_KEY), body)
        self.routes["proposal-create"].assert_not_called()

        # Past admission -- a credential refresh's wait inside the route, after
        # the forge may have been called -- the answer does not say so.
        self.reset()
        self.routes["proposal-create"].side_effect = credential_proxy.CommandSlotUnavailable(
            "waiting on the refresh", bound="budget"
        )
        status, body = self.vcs_post("proposal-create", PERMIT["token"])
        self.assertEqual(503, status, body)
        self.assertNotIn(credential_proxy.BUSY_BEFORE_ADMISSION_KEY, body)
        import credential_proxy_client

        self.assertEqual(
            credential_proxy.BUSY_BEFORE_ADMISSION_KEY, credential_proxy_client.BUSY_BEFORE_ADMISSION_KEY
        )
    # -- identity with no repository: the managed list (#6389) ------------------

    def test_a_profile_identity_with_no_repository_answers_the_managed_list(self):
        # The gate's own keys, provider type first, as managed_repositories() reads them.
        managed = frozenset({
            "github:github.com/zeta/apps", "gitlab:gitlab.example.com/ops/fleet", "github:github.com/acme/infra",
            "github:github.com/mid/svc", "gitlab:gitlab.example.com/aa/first",
        })
        names = [
            "github.com/acme/infra", "github.com/mid/svc", "github.com/zeta/apps",
            "gitlab.example.com/aa/first", "gitlab.example.com/ops/fleet",
        ]
        for payload in ({}, {"repository": ""}, {"repository": None}, {"login": "someone"}):
            with self.subTest(payload=payload):
                self.reset()
                with mock.patch.object(credential_proxy, "managed_repositories", return_value=managed):
                    status, body = self.post(payload, token=VALID["token"], path="/v1/vcs/identity")
                self.assertEqual(200, status, body)
                # Names a verb accepts as a repository: no provider prefix.
                self.assertEqual({credential_proxy.PROFILE_IDENTITY_MANAGED_KEY: names}, body)
                # Names only: no repository resolved, no forge called, no credential spent.
                self.routes["identity"].assert_not_called()
                self.vcs.registry.resolve.assert_not_called()
                self.managed.assert_not_called()

    def test_only_identity_answers_the_list(self):
        # Another profile verb with no repository takes its normal path (here
        # the stand-in resolver accepts anything); it never answers the list.
        with mock.patch.object(credential_proxy, "managed_repositories", return_value=frozenset({"github:github.com/a/b"})) as listed:
            status, body = self.post({}, token=VALID["token"], path="/v1/vcs/proposal-list")
        self.assertNotIn(credential_proxy.PROFILE_IDENTITY_MANAGED_KEY, body)
        listed.assert_not_called()

    def test_a_profile_identity_with_no_repository_needs_a_task_credential(self):
        with mock.patch.object(credential_proxy, "managed_repositories", return_value=frozenset({"github.com/a/b"})):
            status, body = self.post({}, token=None, path="/v1/vcs/identity")
        self.assertEqual(403, status, body)
        self.assertEqual("CALLER_PERMIT_REQUIRED", body.get("code"), body)

    def test_an_unreadable_managed_list_is_the_managed_checks_503(self):
        with mock.patch.object(credential_proxy, "managed_repositories", side_effect=OSError("unmounted")):
            status, body = self.post({}, token=VALID["token"], path="/v1/vcs/identity")
        self.assertEqual(503, status, body)
        self.assertEqual("MANAGED_REPOSITORIES_UNAVAILABLE", body["code"])

    def test_an_install_with_nothing_registered_answers_an_empty_list(self):
        with mock.patch.object(credential_proxy, "managed_repositories", return_value=frozenset()):
            status, body = self.post({}, token=VALID["token"], path="/v1/vcs/identity")
        self.assertEqual(200, status, body)
        self.assertEqual({credential_proxy.PROFILE_IDENTITY_MANAGED_KEY: []}, body)

    def test_a_profile_identity_naming_a_repository_is_unchanged(self):
        status, body = self.vcs_post("identity", VALID["token"])
        self.assert_ran("identity", status, body)
        self.managed.assert_called_once()

    def test_another_role_keeps_identitys_repository_requirement(self):
        shell = credential_proxy.Principal(workload="system:serviceaccount:ns:shell", uid="u", role=credential_proxy.CALLER_ROLE_SHELL)
        with mock.patch.object(CredentialProxyHandler, "authenticator", _StubAuthenticator(shell)), \
                mock.patch.object(credential_proxy, "managed_repositories", return_value=frozenset({"github.com/a/b"})) as listed:
            status, body = self.post({}, token=None, path="/v1/vcs/identity")
        # It takes identity's normal route, the repository resolved and checked
        # (here the stand-in resolver accepts anything); it never gets the list.
        self.assertNotIn(credential_proxy.PROFILE_IDENTITY_MANAGED_KEY, body)
        self.vcs.registry.resolve.assert_called_once()
        listed.assert_not_called()

    # -- the task bar: only what this task made (#6400) -------------------------

    def assert_not_this_tasks(self, verb, status, body):
        self.assertEqual(403, status, body)
        self.assertEqual(credential_proxy.PROPOSAL_NOT_THIS_TASKS_CODE, body.get("code"), body)
        self.assertEqual(credential_proxy.RULE_CALLER_VCS_OWNERSHIP, body["rule"])
        self.routes[verb].assert_not_called()

    def test_a_task_publishes_a_new_branch_opens_its_proposal_and_updates_it(self):
        self.routes["branch-view"].return_value = {"branch": {"name": "platform-agent/fresh", "exists": False}}
        self.routes["proposal-create"].return_value = {"proposal": {"number": 9, "url": "https://github.com/acme/infra/pull/9"}}
        status, body = self.post_with("publish", branch="platform-agent/fresh")
        self.assertEqual(200, status, body)
        status, body = self.post_with("proposal-create", source="platform-agent/fresh")
        self.assertEqual(200, status, body)
        self.forge.proposals[9] = _proposal(9, "platform-agent/fresh")
        status, body = self.post_with("proposal-update", number=9)
        self.assertEqual(200, status, body)

    def test_a_proposal_the_forge_opened_ready_in_draft_mode_is_still_the_tasks_and_is_logged(self):
        # Draft mode's 409 for a create that landed on the forge: the answer is
        # the refusal, and the proposal is recorded and logged as the write it was.
        refusal = vcs_broker.ProposalOpenedNotDraft("opened ready", status=409, code=vcs_broker.DRAFT_NOT_MADE_CODE, number=9)
        refusal.created = {"proposal": {"number": 9, "url": "https://github.com/acme/infra/pull/9"}}
        self.routes["proposal-create"].side_effect = refusal
        with self.assertLogs(credential_proxy.LOGGER, "INFO") as logged:
            status, body = self.post_with("proposal-create", source="platform-agent/new-change")
        self.assertEqual(409, status, body)
        self.assertEqual(vcs_broker.DRAFT_NOT_MADE_CODE, body.get("code"), body)
        self.assertNotIn(credential_proxy.CLAIM_TOKEN_FIELD, body)
        self.assertTrue(self.record.owns_proposal(TASK_ID, self.key, 9))
        self.assertTrue(self.record.owns_branch(TASK_ID, self.key, "platform-agent/new-change"))
        self.assertTrue(any(credential_proxy.PROFILE_VCS_WRITE_MESSAGE in line for line in logged.output), logged.output)

    def test_another_tasks_proposal_is_refused(self):
        # The install's own (it passes the ownership bar), but another task opened it.
        self.forge.proposals[8] = _proposal(8, "platform-agent/incident")
        self.record.record_proposal("task-2", FAR, self.key, 8)
        status, body = self.post_with("proposal-update", number=8)
        self.assert_not_this_tasks("proposal-update", status, body)

    def test_a_proposal_no_task_recorded_is_refused(self):
        # A restart drops the record: refused, never permitted.
        self.forge.proposals[8] = _proposal(8, "platform-agent/incident")
        status, body = self.post_with("proposal-update", number=8)
        self.assert_not_this_tasks("proposal-update", status, body)

    def test_proposal_create_from_a_branch_this_task_did_not_publish_is_refused(self):
        self.own_branch("platform-agent/incident", task="task-2")
        for source in ("platform-agent/incident", "platform-agent/never-published"):
            with self.subTest(source=source):
                self.reset()
                status, body = self.post_with("proposal-create", source=source)
                self.assert_not_this_tasks("proposal-create", status, body)

    def test_the_key_holds_the_host_and_the_path(self):
        github, enterprise = mock.Mock(), mock.Mock()
        github.name = enterprise.name = "github"
        github.hosts, enterprise.hosts = ("github.com",), ("github.example.com",)
        key = credential_proxy.task_repository_key
        # The same provider and path on two hosts, and two paths on one host, are four records.
        self.assertEqual(4, len({key(f, p) for f in (github, enterprise) for p in ("acme/infra", "acme/other")}))

    def test_the_same_path_on_another_forge_is_another_record(self):
        # The task opened #7 on github.com's acme/infra; GitLab's acme/infra #7,
        # also the install's, is not this task's.
        other = mock.Mock()
        other.name = "gitlab"
        other.hosts = ("gitlab.example.com",)
        self.vcs.registry.resolve.return_value = (other, "acme/infra")
        self.forge.proposals[7] = _proposal(7, "platform-agent/fix")
        status, body = self.post_with("proposal-update", number=7)
        self.assert_not_this_tasks("proposal-update", status, body)
        self.assertNotEqual(
            credential_proxy.task_repository_key(self.forge_stub, "acme/infra"),
            credential_proxy.task_repository_key(other, "acme/infra"),
        )
        self.assertEqual(
            credential_proxy.task_repository_key(self.forge_stub, "Acme/Infra"),
            credential_proxy.task_repository_key(self.forge_stub, "acme/infra"),
        )

    def test_a_task_advances_its_own_branch_after_opening_its_proposal(self):
        self.routes["branch-view"].return_value = {"branch": {"name": "platform-agent/fix", "exists": True}}
        status, body = self.post_with("publish", branch="platform-agent/fix", advance=True)
        self.assertEqual(200, status, body)

    def test_publish_to_a_branch_already_on_the_remote_is_refused(self):
        # Unclaimed but present: another task's, or one from before a restart.
        self.routes["branch-view"].return_value = {"branch": {"name": "platform-agent/old", "exists": True}}
        status, body = self.post_with("publish", branch="platform-agent/old")
        self.assert_not_this_tasks("publish", status, body)
        self.assertFalse(self.record.owns_branch(TASK_ID, self.key, "platform-agent/old"))

    def test_publish_to_a_branch_another_task_claimed_is_refused(self):
        self.own_branch("platform-agent/theirs", task="task-2")
        status, body = self.post_with("publish", branch="platform-agent/theirs")
        self.assert_not_this_tasks("publish", status, body)

    def test_a_remote_lookup_that_fails_is_the_forges_answer(self):
        # Not "another task published it first": the forge's own status, nothing written.
        self.routes["branch-view"].side_effect = credential_proxy.providers.WorkspaceError("forge down", status=502)
        status, body = self.post_with("publish", branch="platform-agent/fresh")
        self.assertEqual(502, status, body)
        self.assertNotEqual(credential_proxy.PROPOSAL_NOT_THIS_TASKS_CODE, body.get("code"))
        self.routes["publish"].assert_not_called()
        self.assertFalse(self.record.owns_branch(TASK_ID, self.key, "platform-agent/fresh"))

    def test_a_branch_name_with_white_space_is_the_same_branch(self):
        self.own_branch("platform-agent/theirs", task="task-2")
        status, body = self.post_with("publish", branch="platform-agent/theirs ")
        self.assert_not_this_tasks("publish", status, body)

    def test_a_failed_publish_releases_its_new_claim(self):
        self.routes["branch-view"].return_value = {"branch": {"name": "platform-agent/fresh", "exists": False}}
        self.routes["publish"].side_effect = credential_proxy.providers.WorkspaceError("push rejected", status=409)
        status, _ = self.post_with("publish", branch="platform-agent/fresh")
        self.assertEqual(409, status)
        self.assertFalse(self.record.owns_branch(TASK_ID, self.key, "platform-agent/fresh"))

    def test_every_read_verb_runs_with_the_permit_too(self):
        for verb in sorted(PROFILE_VCS_READS):
            with self.subTest(verb=verb):
                self.reset()
                status, body = self.vcs_post(verb, PERMIT["token"])
                self.assert_ran(verb, status, body)

    def test_a_read_still_meets_the_managed_list(self):
        self.managed.return_value = False
        status, body = self.vcs_post("proposal-view", VALID["token"])
        self.assertEqual(403, status, body)
        self.assertEqual("REPOSITORY_NOT_MANAGED", body["code"])
        self.routes["proposal-view"].assert_not_called()

    # -- no credential -----------------------------------------------------------

    def test_no_credential_is_refused_for_every_admitted_verb(self):
        for verb in sorted(PROFILE_VCS_READS | PROFILE_VCS_WRITES):
            with self.subTest(verb=verb):
                self.reset()
                status, body = self.vcs_post(verb, None)
                self.assert_permit_refused(verb, status, body)
                self.assertIn("needs a task credential", body["error"])
                # A version-control refusal never carries the write-refusal mark.
                self.assertNotIn(credential_proxy.WRITE_REFUSAL_KEY, body)

    def test_a_claims_only_credential_is_no_task_for_every_admitted_verb(self):
        # A claims-only credential (#5624) is no task: refused every verb,
        # reads included, exactly as no credential is.
        for verb in sorted(PROFILE_VCS_READS | PROFILE_VCS_WRITES):
            with self.subTest(verb=verb):
                self.reset()
                status, body = self.vcs_post(verb, CLAIMS_ONLY["token"])
                self.assert_permit_refused(verb, status, body)
                self.assertIn("needs a task credential", body["error"])

    def test_a_refused_credential_is_refused_whole(self):
        status, body = self.vcs_post("publish", CASES["permits on the nats audience"]["token"])
        self.assertEqual(403, status, body)
        self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, body["rule"])
        self.routes["publish"].assert_not_called()

    # -- writes ------------------------------------------------------------------

    def test_every_write_verb_is_refused_without_the_permit(self):
        for verb in sorted(PROFILE_VCS_WRITES):
            for spelling in (verb, verb.replace("-", "_")):
                with self.subTest(spelling=spelling):
                    self.reset()
                    status, body = self.vcs_post(spelling, VALID["token"])
                    self.assert_permit_refused(verb, status, body)
                    self.assertIn(credential_proxy.VCS_PROPOSAL_CREATE_PERMIT, body["error"])
                    # Not marked: the permit refusal's answer is the patch the
                    # version-control skill gives, so it must not stop the task.
                    self.assertNotIn(credential_proxy.WRITE_REFUSAL_KEY, body)

    def test_a_refused_write_with_a_large_body_still_reads_its_403(self):
        """The refusal comes before the body is read; the broker drains it first,
        or a caller still sending reads a reset in place of the 403 (#6247)."""
        payload = json.dumps({**self.PAYLOAD, "bundle": "x" * (3 << 20)}).encode("utf-8")
        self.assertGreater(len(payload), CredentialProxyHandler.max_request_bytes)
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=30)
        self.addCleanup(connection.close)
        connection.request(
            "POST", "/v1/vcs/publish", body=payload,
            headers={"Content-Type": "application/json", credential_proxy.TASK_CREDENTIAL_HEADER: VALID["token"]},
        )
        response = connection.getresponse()
        body = json.loads(response.read())
        self.assert_permit_refused("publish", response.status, body)

    def test_every_answer_before_the_body_is_read_drains_it_first(self):
        source = inspect.getsource(CredentialProxyHandler._dispatch_vcs_post)
        before_read = source.split("payload = self._read_json_body", 1)[0]
        answers = before_read.count("self._json(")
        self.assertEqual(5, answers, "an answer was added or removed ahead of the body read; drain it")
        self.assertEqual(answers, before_read.count("self._drain_vcs_body(body_limit)"))

    # -- the issue-list query (#6247) ----------------------------------------

    def test_an_issue_list_query_with_a_qualifier_is_refused(self):
        fields = [
            {"query": q}
            for q in (
                "repo:other/secret", "org:acme bug", "is:open user:someone", "crash :x",
                # No colon, yet each would change what GitHub reads after it.
                '"crash', "crash (", "crash\\", "crash OR", "NOT crash", "a AND b",
                "crash\x00", "crash\nmore", "x" * 257,
            )
        ]
        fields += [
            {"labels": ['bug" repo:other/secret "']},
            {"excludeLabels": ["ok", 'x" org:acme "']},
            {"labels": ["a\\"]},
        ]
        for extra in fields:
            with self.subTest(extra=extra):
                self.reset()
                status, body = self.post(
                    {**self.PAYLOAD, **extra}, token=VALID["token"], path="/v1/vcs/issue-list"
                )
                self.assertEqual(403, status, body)
                self.assertEqual(credential_proxy.PROFILE_QUERY_QUALIFIER_CODE, body["code"])
                self.assertEqual(credential_proxy.RULE_CALLER_VCS_QUERY, body["rule"])
                self.routes["issue-list"].assert_not_called()
                # Refused before the forge or the managed list were asked.
                self.vcs.registry.resolve.assert_not_called()

    def test_an_issue_list_query_of_plain_words_runs(self):
        for extra in (
            {"query": "node pressure"}, {}, {"query": ""}, {"query": "or and not ORbit it's #42 a-b/c"},
            {"labels": ["area: networking", "good first issue"], "excludeLabels": ["platform-agent/claimed"]},
        ):
            with self.subTest(extra=extra):
                self.reset()
                payload = {**self.PAYLOAD, **extra}
                status, body = self.post(payload, token=VALID["token"], path="/v1/vcs/issue-list")
                self.assertEqual(200, status, body)
                self.routes["issue-list"].assert_called_once_with(payload)

    def test_the_query_rule_is_the_profile_roles_alone(self):
        refusal = credential_proxy.profile_issue_query_refusal
        self.assertIsNotNone(refusal({"query": "repo:x/y"}))
        self.assertIsNone(refusal({"query": "plain words"}))
        self.assertIsNone(refusal({}))
        self.assertIsNone(refusal({"query": 7}))  # the adapter refuses a non-string
        self.assertIsNotNone(refusal({"labels": ['x" repo:y/z "']}))
        self.assertIsNone(refusal({"labels": "not-a-list"}))
        source = inspect.getsource(CredentialProxyHandler._dispatch_vcs_post)
        self.assertIn('if role == CALLER_ROLE_PROFILE and verb == "issue-list":', source)

    def test_every_write_verb_runs_with_the_permit(self):
        for verb in sorted(PROFILE_VCS_WRITES):
            with self.subTest(verb=verb):
                self.reset()
                status, body = self.vcs_post(verb, PERMIT["token"])
                self.assert_ran(verb, status, body)
                self.managed.assert_called_once()

    def test_a_permitted_write_to_an_unmanaged_repository_is_refused(self):
        # The permit names no repository; the managed list is what bounds
        # where a permitted write may land.
        self.managed.return_value = False
        for verb in sorted(PROFILE_VCS_WRITES):
            with self.subTest(verb=verb):
                self.reset()
                status, body = self.vcs_post(verb, PERMIT["token"])
                self.assertEqual(403, status, body)
                self.assertEqual("REPOSITORY_NOT_MANAGED", body["code"])
                self.routes[verb].assert_not_called()
                self.managed.assert_called_once()

    def test_every_other_verb_is_refused_even_with_the_permit(self):
        others = sorted(vcs_broker.VCS_VERBS - PROFILE_VCS_READS - PROFILE_VCS_WRITES)
        self.assertIn("branch-delete", others)
        self.assertIn("snapshot", others)
        for verb in others:
            with self.subTest(verb=verb):
                self.reset()
                status, body = self.vcs_post(verb, PERMIT["token"])
                self.assertEqual(403, status, body)
                self.assertEqual("CALLER_VERB_FORBIDDEN", body["code"])
                self.routes[verb].assert_not_called()

    # -- ownership (the permit does not reach a person's proposal) -----------------

    def assert_ownership_refused(self, verb, status, body):
        self.assertEqual(403, status, body)
        self.assertEqual("PROPOSAL_NOT_OURS", body.get("code"), body)
        self.assertEqual(credential_proxy.RULE_CALLER_VCS_OWNERSHIP, body["rule"])
        self.routes[verb].assert_not_called()

    def post_with(self, verb, **fields):
        return self.post({**self.payload_for(verb), **fields}, token=PERMIT["token"], path=f"/v1/vcs/{verb}")

    def test_proposal_update_runs_on_the_installs_own_proposal(self):
        status, body = self.post_with("proposal-update")
        self.assertEqual(200, status, body)
        self.routes["proposal-update"].assert_called_once()

    def test_proposal_update_is_refused_on_a_proposal_that_is_not_the_installs(self):
        cases = {
            "a person's proposal": _proposal(8, "platform-agent/fix-2", author="alice"),
            "the install's login, off the branch namespace": _proposal(8, "release-1.2"),
            # A fork's head ref can read platform-agent/... and its author be
            # the install's login; its head repository is still the fork.
            "a fork, with the install's login and a platform-agent/ branch": _proposal(
                8, "platform-agent/fix", source_repo="kube-agents/infra"
            ),
            "a same-name repository under another owner": _proposal(
                8, "platform-agent/fix", source_repo="other-owner/infra"
            ),
            "a deleted fork (no head repository)": _proposal(8, "platform-agent/fix", source_repo=""),
        }
        for name, proposal in cases.items():
            with self.subTest(case=name):
                self.reset()
                self.forge.proposals[8] = proposal
                status, body = self.post_with("proposal-update", number=8)
                self.assert_ownership_refused("proposal-update", status, body)

    def test_a_dotted_top_level_group_is_still_the_installs_own_repository(self):
        # The broker's bound repository is the forge's path, with no host. A
        # GitLab group may carry a dot (my.org/sub/project); taking that for a
        # host and stripping it would find none of the install's proposals.
        dotted = "my.org/sub/project"
        forge = _OwnershipForge({7: _proposal(7, "platform-agent/fix", source_repo=dotted)})
        broker = _ownership_broker(forge, viewer=AGENT_LOGIN, repo=dotted)
        vcs_broker.VcsBroker.require_agent_proposal(broker, "proposal-update", {"number": 7})
        vcs_broker.VcsBroker.require_agent_proposal(
            broker, "publish", {"branch": "platform-agent/fix"}
        )

    def test_proposal_update_is_refused_when_the_credential_cannot_name_itself(self):
        self.ownership = _ownership_broker(self.forge, viewer="")
        status, body = self.post_with("proposal-update")
        self.assert_ownership_refused("proposal-update", status, body)

    def test_publish_is_refused_off_the_branch_namespace(self):
        for branch in ("fix", "main", "release-1.2", "platform-agentx/fix"):
            with self.subTest(branch=branch):
                self.reset()
                status, body = self.post_with("publish", branch=branch)
                self.assert_ownership_refused("publish", status, body)

    def test_publish_is_refused_for_a_ref_spelling_of_a_namespace_branch(self):
        # publish pushes refs/heads/<branch> as given: heads/platform-agent/x
        # would pass a check on its short name and land as
        # refs/heads/heads/platform-agent/x.
        for branch in ("heads/platform-agent/x", "refs/heads/platform-agent/x", "refs/heads/platform-agent/fix"):
            with self.subTest(branch=branch):
                self.reset()
                status, body = self.post_with("publish", branch=branch)
                self.assert_ownership_refused("publish", status, body)

    def test_proposal_update_may_not_edit_labels_even_on_the_installs_own_proposal(self):
        for fields in (
            {"labelsRemove": ["do-not-merge/hold"]},
            {"labelsAdd": ["lgtm"]},
            {"labelsAdd": ["approved"], "labelsRemove": ["do-not-merge/hold"]},
            {"labels": ["lgtm"]},
            {"labelsAdd": []},
        ):
            with self.subTest(fields=fields):
                self.reset()
                status, body = self.post_with("proposal-update", **fields)
                self.assertEqual(403, status, body)
                self.assertEqual("PROFILE_LABELS_FORBIDDEN", body.get("code"), body)
                self.assertEqual(credential_proxy.RULE_CALLER_VCS_LABELS, body["rule"])
                self.routes["proposal-update"].assert_not_called()

    def test_proposal_update_carries_only_the_text(self):
        for fields in ({"target": "main"}, {"state": "closed"}, {"draft": False}):
            with self.subTest(fields=fields):
                self.reset()
                status, body = self.post_with("proposal-update", **fields)
                self.assert_ownership_refused("proposal-update", status, body)
        for fields in ({"title": "new title"}, {"body": "new body"}):
            with self.subTest(fields=fields):
                self.reset()
                status, body = self.post_with("proposal-update", **fields)
                self.assertEqual(200, status, body)
                self.routes["proposal-update"].assert_called_once()

    def test_publish_runs_under_the_branch_namespace(self):
        status, body = self.post_with("publish", branch="platform-agent/new-change")
        self.assertEqual(200, status, body)
        self.routes["publish"].assert_called_once()

    def test_advance_runs_onto_the_installs_own_proposal_branch(self):
        status, body = self.post_with("publish", advance=True)
        self.assertEqual(200, status, body)
        self.routes["publish"].assert_called_once()

    def test_advance_is_refused_onto_a_branch_whose_proposal_is_not_the_installs(self):
        cases = {
            "a person's proposal": _proposal(9, "platform-agent/theirs", author="alice"),
            "a fork's proposal": _proposal(9, "platform-agent/theirs", source_repo="kube-agents/infra"),
            "another owner's same-name repository": _proposal(9, "platform-agent/theirs", source_repo="other-owner/infra"),
        }
        for name, proposal in cases.items():
            with self.subTest(case=name):
                self.reset()
                self.forge.proposals[9] = proposal
                status, body = self.post_with("publish", branch="platform-agent/theirs", advance=True)
                self.assert_ownership_refused("publish", status, body)
        # And a branch with the install's proposal beside a person's.
        self.reset()
        self.forge.proposals[9] = _proposal(9, "platform-agent/fix", author="alice")
        status, body = self.post_with("publish", advance=True)
        self.assert_ownership_refused("publish", status, body)

    def test_advance_is_refused_onto_a_branch_with_no_open_proposal(self):
        status, body = self.post_with("publish", branch="platform-agent/nothing-open", advance=True)
        self.assert_ownership_refused("publish", status, body)

    def test_publish_without_advance_is_refused_onto_a_branch_carrying_anothers_proposal(self):
        # A publish without `advance` still fast-forwards an existing remote
        # branch, so the open proposals on it are checked either way.
        cases = {
            "a person's proposal": _proposal(9, "platform-agent/theirs", author="alice"),
            "a fork's proposal": _proposal(9, "platform-agent/theirs", source_repo="kube-agents/infra"),
            "another owner's same-name repository": _proposal(9, "platform-agent/theirs", source_repo="other-owner/infra"),
        }
        for name, proposal in cases.items():
            with self.subTest(case=name):
                self.reset()
                self.forge.proposals[9] = proposal
                status, body = self.post_with("publish", branch="platform-agent/theirs")
                self.assert_ownership_refused("publish", status, body)
        self.reset()
        self.forge.proposals[9] = _proposal(9, "platform-agent/fix", author="alice")
        status, body = self.post_with("publish")
        self.assert_ownership_refused("publish", status, body)

    def test_publish_without_advance_runs_onto_the_installs_own_proposal_branch(self):
        status, body = self.post_with("publish")  # platform-agent/fix carries proposal 7, the install's
        self.assertEqual(200, status, body)
        self.routes["publish"].assert_called_once()

    def test_publish_is_refused_when_the_open_proposals_fill_a_page(self):
        for number in range(20, 20 + vcs_broker.OPEN_PROPOSALS_ON_A_BRANCH):
            self.forge.proposals[number] = _proposal(number, "platform-agent/busy")
        for advance in (False, True):
            with self.subTest(advance=advance):
                self.reset()
                status, body = self.post_with("publish", branch="platform-agent/busy", advance=advance)
                self.assert_ownership_refused("publish", status, body)

    def test_proposal_create_runs_from_the_installs_own_branch(self):
        status, body = self.post_with("proposal-create", source="platform-agent/new-change")
        self.assertEqual(200, status, body)
        self.routes["proposal-create"].assert_called_once()

    def test_proposal_create_is_refused_off_the_branch_namespace(self):
        # The ref spellings too: one spelling of a branch, the bare name.
        for source in (
            "fix", "main", "refs/heads/main", "release-1.2", "platform-agentx/fix",
            "refs/heads/platform-agent/new-change", "heads/platform-agent/new-change",
        ):
            with self.subTest(source=source):
                self.reset()
                status, body = self.post_with("proposal-create", source=source)
                self.assert_ownership_refused("proposal-create", status, body)

    def test_proposal_create_is_refused_from_a_fork_or_another_repository(self):
        # The cross-repository head form, and every field that could name a
        # source repository on some adapter: none is read today, and none is
        # left for a later adapter to honour.
        for fields in (
            {"source": "kube-agents:platform-agent/fix"},
            {"source": "other-owner:platform-agent/fix"},
            {"sourceRepo": "kube-agents/infra"},
            {"sourceRepo": "other-owner/infra"},
            {"head": "other-owner:platform-agent/fix"},
            {"headRepo": "other-owner/infra"},
            {"head_repo": "other-owner/infra"},
            {"source_project_id": 42},
            {"sourceProject": "other-owner/infra"},
            {"fork": True},
            {"labels": ["lgtm"]},
            {"labelsAdd": ["approved"]},
        ):
            with self.subTest(fields=fields):
                self.reset()
                status, body = self.post_with("proposal-create", **fields)
                self.assert_ownership_refused("proposal-create", status, body)

    # -- the platform agent: its own branch namespace on publish, no other bar -----

    def as_the_shell(self):
        CredentialProxyHandler.authenticator = _StubAuthenticator(
            credential_proxy.Principal(workload="system:serviceaccount:ns:agent", uid="u", role=credential_proxy.CALLER_ROLE_SHELL)
        )

    def shell_post(self, verb, **fields):
        """(what was sent, status, body) of a shell caller's request: the verb's payload with `fields` over it."""
        sent = {**self.payload_for(verb), **fields}
        status, body = self.post(sent, token=None, path=f"/v1/vcs/{verb}")
        return sent, status, body

    def remote_has_branch(self, exists):
        """What the stand-in remote answers a `branch-view`: the branch is there, or it is not."""
        self.routes["branch-view"].return_value = {"branch": {"exists": exists}}

    def assert_namespace_refused(self, branch, status, body):
        self.assertEqual(403, status, body)
        self.assertEqual("blocked", body.get("status"), body)
        self.assertEqual("BRANCH_OUTSIDE_NAMESPACE", body.get("code"), body)
        self.assertEqual(credential_proxy.RULE_CALLER_VCS_BRANCH_NAMESPACE, body["rule"])
        self.assertEqual("caller.vcs-branch-namespace", body["rule"])
        # The text names the branch, and tells the caller where to publish.
        self.assertIn(branch, body["error"])
        self.assertIn("Publish the change on a branch under platform-agent/", body["error"])
        self.routes["publish"].assert_not_called()

    def test_the_shell_publish_to_an_existing_branch_outside_the_namespace_is_refused(self):
        self.as_the_shell()
        self.remote_has_branch(True)
        # release-1.2 carries an open proposal too.
        self.forge.proposals[8] = _proposal(8, "release-1.2", author="alice")
        for branch in ("feature/person", "release-1.2", "fix", "platform-agentx/fix", "Platform-Agent/fix"):
            for advance in (False, True):
                with self.subTest(branch=branch, advance=advance):
                    self.reset()
                    _, status, body = self.shell_post("publish", branch=branch, advance=advance)
                    self.assert_namespace_refused(branch, status, body)

    def test_the_shell_publish_of_a_new_branch_outside_the_namespace_is_refused(self):
        self.as_the_shell()
        self.remote_has_branch(False)
        for branch in ("feature/new-change", "fix/replicas", "platform-agent", "agent/platform-agent/fix"):
            with self.subTest(branch=branch):
                self.reset()
                _, status, body = self.shell_post("publish", branch=branch)
                self.assert_namespace_refused(branch, status, body)

    def test_the_shell_publish_is_held_to_the_name_that_the_push_writes(self):
        # publish pushes refs/heads/<branch> with the name as it came, so each
        # of these names a branch that starts with `heads/` or `refs/`.
        self.as_the_shell()
        for branch in ("heads/platform-agent/x", "refs/heads/platform-agent/x", "refs/heads/platform-agent/fix"):
            with self.subTest(branch=branch):
                self.reset()
                _, status, body = self.shell_post("publish", branch=branch)
                self.assert_namespace_refused(branch, status, body)

    def test_the_shell_publish_with_no_readable_branch_does_not_reach_the_verb(self):
        self.as_the_shell()
        unreadable = {
            "no branch field": None,
            "an empty name": "",
            "a name that is no text": 7,
            "a list of names": ["platform-agent/fix"],
            "a name with a character that no branch has": "platform-agent/fix:main",
            "a name with ..": "platform-agent/../main",
        }
        for name, branch in unreadable.items():
            with self.subTest(case=name):
                self.reset()
                sent = {key: value for key, value in self.payload_for("publish").items() if key != "branch"}
                if branch is not None:
                    sent["branch"] = branch
                status, body = self.post(sent, token=None, path="/v1/vcs/publish")
                # The answer `publish` itself gives for such a name.
                self.assertEqual(400, status, body)
                self.assertEqual("branch is not an acceptable branch name", body.get("error"), body)
                self.routes["publish"].assert_not_called()

    def test_the_namespace_refusal_is_logged_under_its_rule(self):
        self.as_the_shell()
        self.shell_post("publish", branch="feature/person")
        logged = [line for line in self.records if "vcs write refused for a shell caller" in line]
        self.assertEqual(1, len(logged), self.records)
        self.assertIn("verb=publish", logged[0])
        self.assertIn("rule=caller.vcs-branch-namespace", logged[0])

    def test_the_namespace_refusal_redacts_a_branch_name_with_a_credential_shape(self):
        self.as_the_shell()
        _, status, body = self.shell_post("publish", branch=_PROFILE_OUTPUT_TOKEN)
        self.assertEqual(403, status, body)
        self.assertEqual("BRANCH_OUTSIDE_NAMESPACE", body.get("code"), body)
        self.assertIn("Publish the change on a branch under platform-agent/", body["error"])
        for text in [body["error"], *self.records]:
            self.assertNotIn(_PROFILE_OUTPUT_TOKEN, text)
        self.routes["publish"].assert_not_called()

    def test_the_managed_list_answers_before_the_namespace_rule(self):
        self.as_the_shell()
        self.managed.return_value = False
        _, status, body = self.shell_post("publish", branch="feature/person")
        self.assertEqual(403, status, body)
        self.assertEqual("REPOSITORY_NOT_MANAGED", body["code"])
        self.assertNotIn("rule", body)
        CredentialProxyHandler.vcs.require_agent_branch_namespace.assert_not_called()
        self.routes["publish"].assert_not_called()

    def test_the_shell_publish_runs_under_the_namespace_for_a_new_and_an_existing_branch(self):
        self.as_the_shell()
        for exists in (False, True):
            for branch in ("platform-agent/fix", "platform-agent/new-change", "platform-agent/memory/rec-1"):
                for advance in (False, True):
                    with self.subTest(exists=exists, branch=branch, advance=advance):
                        self.reset()
                        self.remote_has_branch(exists)
                        sent, status, body = self.shell_post("publish", branch=branch, advance=advance)
                        self.assertEqual(200, status, body)
                        self.routes["publish"].assert_called_once_with(sent)
        CredentialProxyHandler.vcs.require_agent_proposal.assert_not_called()

    def test_the_shell_publish_with_advance_under_the_namespace_gets_the_verbs_own_answer(self):
        # The bar for `advance` is the verb's (`_require_open_proposal`): its
        # refusal is the answer, with its own status and code.
        self.as_the_shell()
        self.routes["publish"].side_effect = vcs_broker.WorkspaceError(
            "no open proposal on this repository has it as its source", status=409, code="CLONED_BRANCH"
        )
        sent, status, body = self.shell_post("publish", branch="platform-agent/nothing-open", advance=True)
        self.assertEqual(409, status, body)
        self.assertEqual("CLONED_BRANCH", body.get("code"), body)
        self.assertNotIn("rule", body)
        self.routes["publish"].assert_called_once_with(sent)

    def test_the_namespace_rule_is_asked_for_publish_alone(self):
        self.as_the_shell()
        outside = {"branch": "feature/person", "source": "feature/person"}
        for verb in sorted(vcs_broker.VCS_VERBS - {"publish", credential_proxy.PROPOSAL_CLAIM_VERB}):
            with self.subTest(verb=verb):
                self.reset()
                sent, status, body = self.shell_post(verb, **outside)
                self.assertEqual(200, status, body)
                route = self.routes[verb]
                route.assert_called_once()
                self.assertEqual((sent,), route.call_args.args)
                # `clone` and `snapshot` get one keyword more, as in `assert_ran`.
                self.assertEqual({"held_to"} if verb in self.VERBS_WITH_A_SET_OF_ROLES else set(), set(route.call_args.kwargs))
        CredentialProxyHandler.vcs.require_agent_branch_namespace.assert_not_called()

    def test_the_shell_is_held_to_no_part_of_the_ownership_bar_but_the_branch_namespace(self):
        self.as_the_shell()
        self.forge.proposals[8] = _proposal(8, "release-1.2", author="alice")
        self.forge.proposals[9] = _proposal(9, "platform-agent/theirs", author="alice")
        for verb, fields in (
            ("proposal-update", {"number": 8}),
            ("publish", {"branch": "platform-agent/theirs"}),
            ("proposal-create", {"source": "feature/person"}),
            ("proposal-create", {"source": "platform-agent/x", "sourceRepo": "other-owner/infra"}),
            ("proposal-create", {"source": "platform-agent/x", "labels": ["lgtm"]}),
            ("proposal-update", {"number": 8, "labelsAdd": ["lgtm"], "labelsRemove": ["do-not-merge/hold"]}),
            ("proposal-update", {"number": 7, "target": "main"}),
        ):
            with self.subTest(verb=verb, fields=fields):
                self.reset()
                sent, status, body = self.shell_post(verb, **fields)
                self.assertEqual(200, status, body)
                self.routes[verb].assert_called_once_with(sent)
        CredentialProxyHandler.vcs.require_agent_proposal.assert_not_called()

    def test_the_profile_role_keeps_its_own_bar_and_its_own_refusal(self):
        for branch in ("feature/person", "heads/platform-agent/x"):
            with self.subTest(branch=branch):
                self.reset()
                status, body = self.post_with("publish", branch=branch)
                self.assert_ownership_refused("publish", status, body)
        status, body = self.post_with("publish", branch="platform-agent/new-change")
        self.assertEqual(200, status, body)
        CredentialProxyHandler.vcs.require_agent_branch_namespace.assert_not_called()

    def test_the_shell_reaches_every_verb_with_no_task_credential(self):
        CredentialProxyHandler.authenticator = _StubAuthenticator(
            credential_proxy.Principal(workload="system:serviceaccount:ns:agent", uid="u", role=credential_proxy.CALLER_ROLE_SHELL)
        )
        for verb in sorted(vcs_broker.VCS_VERBS):
            with self.subTest(verb=verb):
                self.reset()
                status, body = self.vcs_post(verb, None)
                if verb == credential_proxy.PROPOSAL_CLAIM_VERB:
                    # proposal-claim burns a claim token before its route
                    # runs, and this request presents none, so it stops at
                    # the verb's own check: past every caller gate, which is
                    # what this test is about.
                    self.assertEqual(404, status, body)
                    self.assertEqual("CLAIM_UNKNOWN", body.get("code"), body)
                    continue
                self.assert_ran(verb, status, body)

    # -- the broker's line for a write, and no claim token for the profile role ----

    # What each write verb's forge route answers with here: a publish names its
    # branch, a proposal verb its proposal.
    WRITE_ANSWERS = {
        "publish": {"branch": "platform-agent/fix", "revision": "0a1b2c3", "forge": "github", "repo": "acme/infra"},
        "proposal-create": {"proposal": {"number": 9, "url": "https://github.com/acme/infra/pull/9"}, "repo": "acme/infra"},
        "proposal-update": {"proposal": {"number": 7, "url": "https://github.com/acme/infra/pull/7"}, "repo": "acme/infra"},
    }
    # The fields each line adds to the task, the credential's id and the repository.
    WRITE_FIELDS = {
        "publish": {"branch": "platform-agent/fix"},
        "proposal-create": {"number": 9, "url": "https://github.com/acme/infra/pull/9"},
        "proposal-update": {"number": 7, "url": "https://github.com/acme/infra/pull/7"},
    }

    def write_lines(self):
        """Collect the message and the audit mapping of each write line the broker logs from now on."""
        lines = []

        class Writes(logging.Handler):
            def emit(self, record):
                audit = getattr(record, credential_proxy.AUDIT_EXTRA_KEY, None)
                if isinstance(audit, dict) and audit.get("event_type") == credential_proxy.PROFILE_VCS_WRITE_EVENT:
                    lines.append((record.getMessage(), audit))

        handler = Writes()
        credential_proxy.LOGGER.addHandler(handler)
        self.addCleanup(credential_proxy.LOGGER.removeHandler, handler)
        return lines

    def answer_writes(self):
        for verb, answer in self.WRITE_ANSWERS.items():
            self.routes[verb].return_value = json.loads(json.dumps(answer))

    def fresh_claim_tokens(self):
        tokens = credential_proxy.ClaimTokens()
        patcher = mock.patch.object(CredentialProxyHandler, "claim_tokens", tokens)
        patcher.start()
        self.addCleanup(patcher.stop)
        return tokens

    def as_the_shell(self):
        CredentialProxyHandler.authenticator = _StubAuthenticator(
            credential_proxy.Principal(workload="system:serviceaccount:ns:agent", uid="u", role=credential_proxy.CALLER_ROLE_SHELL)
        )

    def test_each_write_verb_that_succeeds_writes_one_line(self):
        self.assertEqual(PROFILE_VCS_WRITES, set(self.WRITE_ANSWERS))
        lines = self.write_lines()
        for verb in sorted(PROFILE_VCS_WRITES):
            with self.subTest(verb=verb):
                self.reset()
                self.answer_writes()
                del lines[:]
                status, body = self.vcs_post(verb, PERMIT["token"])
                self.assertEqual(200, status, body)
                self.assertEqual(1, len(lines), lines)
                message, audit = lines[0]
                self.assertEqual(
                    {
                        "event_type": "profile_vcs_write", "verb": verb, "task": TASK_ID,
                        "jti": _token_jti(PERMIT["token"]), "repository": self.key, **self.WRITE_FIELDS[verb],
                    },
                    audit,
                )
                self.assertTrue(audit["jti"])
                self.assertTrue(message.startswith("profile vcs write "), message)
                for key, value in audit.items():
                    if key != "event_type":
                        self.assertIn(f"{key}={value}", message)

    def test_a_write_that_is_refused_writes_no_line(self):
        lines = self.write_lines()
        for verb in sorted(PROFILE_VCS_WRITES):
            with self.subTest(verb=verb, refusal="no permit"):
                self.reset()
                self.answer_writes()
                status, body = self.vcs_post(verb, VALID["token"])
                self.assert_permit_refused(verb, status, body)
                self.assertEqual([], lines)
            with self.subTest(verb=verb, refusal="a repository the install does not manage"):
                self.reset()
                self.answer_writes()
                self.managed.return_value = False
                status, body = self.vcs_post(verb, PERMIT["token"])
                self.assertEqual(403, status, body)
                self.assertEqual([], lines)
                self.managed.return_value = True
        with self.subTest(verb="proposal-update", refusal="another task's proposal"):
            self.reset()
            self.answer_writes()
            self.forge.proposals[8] = _proposal(8, "platform-agent/incident")
            self.record.record_proposal("task-2", FAR, self.key, 8)
            status, body = self.post_with("proposal-update", number=8)
            self.assert_not_this_tasks("proposal-update", status, body)
            self.assertEqual([], lines)

    def test_a_write_whose_forge_route_fails_writes_no_line(self):
        lines = self.write_lines()
        for verb in sorted(PROFILE_VCS_WRITES):
            with self.subTest(verb=verb):
                self.reset()
                self.routes[verb].side_effect = PermissionError("declined")
                status, body = self.vcs_post(verb, PERMIT["token"])
                self.assertEqual(403, status, body)
                self.assertEqual([], lines)
                self.routes[verb].side_effect = None

    def test_a_read_verb_writes_no_line(self):
        lines = self.write_lines()
        for verb in sorted(PROFILE_VCS_READS):
            with self.subTest(verb=verb):
                self.reset()
                status, body = self.vcs_post(verb, PERMIT["token"])
                self.assert_ran(verb, status, body)
        self.assertEqual([], lines)

    def test_another_roles_write_writes_no_line(self):
        lines = self.write_lines()
        self.fresh_claim_tokens()
        self.as_the_shell()
        for verb in sorted(PROFILE_VCS_WRITES):
            with self.subTest(verb=verb):
                self.reset()
                self.answer_writes()
                status, body = self.vcs_post(verb, None)
                self.assertEqual(200, status, body)
        self.assertEqual([], lines)

    def test_a_profile_proposal_create_answer_carries_no_claim_token(self):
        tokens = self.fresh_claim_tokens()
        self.answer_writes()
        status, body = self.vcs_post("proposal-create", PERMIT["token"])
        self.assertEqual(200, status, body)
        self.assertEqual(self.WRITE_ANSWERS["proposal-create"], body)
        self.assertNotIn(credential_proxy.CLAIM_TOKEN_FIELD, body)
        self.assertEqual(0, len(tokens))

    def test_another_roles_proposal_create_answer_carries_the_claim_token(self):
        tokens = self.fresh_claim_tokens()
        self.as_the_shell()
        self.answer_writes()
        status, body = self.vcs_post("proposal-create", None)
        self.assertEqual(200, status, body)
        token = body.pop(credential_proxy.CLAIM_TOKEN_FIELD)
        self.assertEqual(self.WRITE_ANSWERS["proposal-create"], body)
        self.assertEqual(1, len(tokens))
        self.assertIsNotNone(tokens.burn(token))

    def test_the_profile_role_cannot_reach_proposal_claim(self):
        status, body = self.post_with(credential_proxy.PROPOSAL_CLAIM_VERB, claim="0" * 64)
        self.assertEqual(403, status, body)
        self.assertEqual("CALLER_VERB_FORBIDDEN", body["code"])
        self.assertEqual(credential_proxy.RULE_CALLER_VCS_VERB, body["rule"])
        self.routes[credential_proxy.PROPOSAL_CLAIM_VERB].assert_not_called()

    # -- the audit record of each request (#6674) ---------------------------------

    def vcs_audits(self, audits, verdicts=1):
        return audits.of(credential_proxy.VCS_AUDIT_TOOL, verdicts)

    def test_a_request_writes_one_audit_record_with_the_task_keys_of_its_credential(self):
        audits = audit_records(self)
        status, body = self.vcs_post("proposal-list", SCHEDULED["token"])
        self.assert_ran("proposal-list", status, body)
        (message, audit), = self.vcs_audits(audits)
        self.assertEqual(
            {
                "task": "task-1", "jti": _token_jti(SCHEDULED["token"]), "profile": "auditor", "tier": "read",
                "trigger": "schedule/compliance-audit", "triggerOrigin": "builtin",
            },
            task_keys_of(audit),
        )
        self.assertEqual(expected_task_keys(SCHEDULED), task_keys_of(audit))
        self.assertTrue(audit["jti"])
        self.assertEqual(
            ("tool_execution_audit", "vcs", "proposal-list", "completed"),
            (audit["event_type"], audit["tool"], audit["subcommand"], audit["status"]),
        )
        self.assertEqual(f"vcs request_id={audit['request_id']} verb=proposal-list outcome=success", message)
        self.assertEqual(POD, audit["pod"])
        self.assertEqual(credential_proxy.CLASS_BACKGROUND, audit["class"])
        self.assertIn("jti FIXTUREJTI", audit["principal"])

    def test_a_credential_with_no_trigger_gives_no_trigger_key_on_the_audit_record(self):
        audits = audit_records(self)
        status, body = self.vcs_post("proposal-list", VALID["token"])
        self.assert_ran("proposal-list", status, body)
        (_, audit), = self.vcs_audits(audits)
        self.assertEqual(
            {"task": "task-1", "jti": _token_jti(VALID["token"]), "profile": "auditor", "tier": "read"},
            task_keys_of(audit),
        )

    def test_a_caller_with_no_task_credential_gets_the_audit_record_with_no_task_key(self):
        audits = audit_records(self)
        self.as_the_shell()
        status, body = self.vcs_post("proposal-list", None)
        self.assertEqual(200, status, body)
        (_, audit), = self.vcs_audits(audits)
        self.assertEqual({}, task_keys_of(audit))
        self.assertEqual(("vcs", "proposal-list", "completed"), (audit["tool"], audit["subcommand"], audit["status"]))
        self.assertEqual(credential_proxy.CLASS_INTERACTIVE, audit["class"])

    def test_the_task_keys_of_the_audit_record_never_come_from_the_request(self):
        audits = audit_records(self)
        status = forged_request(
            self.server.server_port, "POST", "/v1/vcs/proposal-list", SCHEDULED["token"], self.payload_for("proposal-list"),
        )
        self.assertEqual(200, status)
        (message, audit), = self.vcs_audits(audits)
        self.assertEqual(expected_task_keys(SCHEDULED), task_keys_of(audit))
        self.assertNotIn("forged", (message + json.dumps(audit)).lower())
        # A verb outside the route table is caller text: the record has the fixed word.
        forged_request(self.server.server_port, "POST", "/v1/vcs/forged-verb", SCHEDULED["token"], {})
        _, (message, audit) = self.vcs_audits(audits, verdicts=2)
        self.assertEqual((credential_proxy.LABEL_OTHER, "blocked"), (audit["subcommand"], audit["status"]))
        self.assertEqual(expected_task_keys(SCHEDULED), task_keys_of(audit))
        self.assertNotIn("forged", (message + json.dumps(audit)).lower())

    def test_a_refused_write_writes_a_blocked_audit_record_with_the_task_keys(self):
        audits = audit_records(self)
        status, body = self.vcs_post("publish", VALID["token"])
        self.assert_permit_refused("publish", status, body)
        (message, audit), = self.vcs_audits(audits)
        self.assertEqual(("publish", "blocked"), (audit["subcommand"], audit["status"]))
        self.assertEqual(f"vcs request_id={audit['request_id']} verb=publish outcome=blocked", message)
        self.assertEqual(expected_task_keys(VALID), task_keys_of(audit))

    def test_a_write_that_succeeds_keeps_its_write_line_beside_the_audit_record(self):
        lines, audits = self.write_lines(), audit_records(self)
        self.answer_writes()
        status, body = self.vcs_post("proposal-create", PERMIT["token"])
        self.assertEqual(200, status, body)
        (_, audit), = self.vcs_audits(audits)
        self.assertEqual(("proposal-create", "completed"), (audit["subcommand"], audit["status"]))
        self.assertEqual(expected_task_keys(PERMIT), task_keys_of(audit))
        # The write line is as it was: its own event, and none of the record's keys.
        (_, write), = lines
        self.assertEqual({"event_type", "verb", "task", "jti", "repository", "number", "url"}, set(write))

    def test_each_outcome_label_of_the_dispatch_has_an_audit_status(self):
        self.assertEqual(credential_proxy.VCS_STATUSES, set(credential_proxy.VCS_AUDIT_STATUSES))
        # Each label that the dispatch, or a function whose label it returns,
        # names in its source.
        named = set()
        for function in (
            CredentialProxyHandler._dispatch_vcs_post,
            CredentialProxyHandler._answer_managed_repositories,
            CredentialProxyHandler._project_repository_answer,
        ):
            named |= set(re.findall(r"\bTOOL_STATUS_[A-Z]+\b", inspect.getsource(function)))
        labels = {getattr(credential_proxy, name) for name in named}
        self.assertEqual(credential_proxy.VCS_STATUSES, labels)
        for label in labels:
            self.assertIn(label, credential_proxy.VCS_AUDIT_STATUSES)
        self.assertEqual(
            {"success": "completed", "error": "failed", "blocked": "blocked", "busy": "busy", "abandoned": "abandoned"},
            credential_proxy.VCS_AUDIT_STATUSES,
        )

    def test_a_handler_with_no_principal_writes_the_audit_record_with_no_task_key(self):
        # The route tests build such handlers: no principal and no connection.
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.vcs = None
        handler.max_request_bytes = 1 << 20
        handler.path = "/v1/vcs/capabilities"
        answers = []
        handler._json = lambda status, payload: answers.append(status)
        audits = audit_records(self)
        handler._handle_vcs_post()
        (_, audit), = self.vcs_audits(audits)
        self.assertEqual([404], answers)
        self.assertEqual(("", "capabilities", "failed"), (audit["principal"], audit["subcommand"], audit["status"]))
        self.assertEqual({}, task_keys_of(audit))
        self.assertNotIn("pod", audit)


SCHEDULED = CASES["a builtin schedule trigger"]
# Credentials that fail a check of the verifier: the signature, the key, the time.
TAMPERED = CASES["tampered after signing"]
UNTRUSTED = CASES["signed by an untrusted key, naming the trusted one"]
EXPIRED = CASES["expired a minute ago"]
# The task keys of the broker's audit record: the one name of each (#6674).
AUDIT_TASK_KEYS = ("task", "jti", "profile", "tier", "trigger", "triggerOrigin")
# What a request carries, in its body and in its headers, under the names of
# the task keys: none of it reaches a record.
FORGED_BODY_KEYS = {
    "task": "forged-task", "jti": "FORGEDJTI", "profile": "forged-profile", "tier": "forged-tier",
    "trigger": "forged-trigger", "triggerOrigin": "forged-origin", "requestId": "forged-request",
}
FORGED_HEADERS = {
    "task": "forged-task", "jti": "FORGEDJTI", "profile": "forged-profile", "X-Kube-Agents-Task": "forged-task",
}
# A far backstop for the wait on a record that the broker writes after its
# answer (the version-control route's). The wait ends on the record.
AUDIT_RECORD_BACKSTOP_SECONDS = 120


def _token_jti(token):
    """The jti a fixture credential carries, read from its payload segment."""
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["jti"]


def expected_task_keys(case):
    """The task keys of a fixture credential: its claims and its jti, and no other key."""
    claims = case["claims"]
    keys = {"task": claims["task"], "jti": _token_jti(case["token"]), "profile": claims["profile"], "tier": claims["tier"]}
    trigger = claims.get("trigger")
    if trigger:
        keys["trigger"], keys["triggerOrigin"] = trigger["name"], trigger["origin"]
    return keys


def task_keys_of(audit):
    """The task keys an audit mapping carries."""
    return {key: audit[key] for key in AUDIT_TASK_KEYS if key in audit}


class _AuditRecords(logging.Handler):
    """The message and the mapping of each tool-execution audit record the broker logs."""

    def __init__(self):
        super().__init__()
        self.pairs = []
        self._changed = threading.Condition()

    def emit(self, record):
        audit = getattr(record, credential_proxy.AUDIT_EXTRA_KEY, None)
        if isinstance(audit, dict) and audit.get("event_type") == credential_proxy.TOOL_EXECUTION_AUDIT_EVENT:
            with self._changed:
                self.pairs.append((record.getMessage(), audit))
                self._changed.notify_all()

    def of(self, tool, verdicts=1, since=0):
        """Each (message, mapping) of ``tool`` after the first ``since`` records, once ``verdicts`` of them are no `started` record."""

        def found():
            return [pair for pair in self.pairs[since:] if pair[1]["tool"] == tool]

        def enough():
            return sum(1 for _, audit in found() if audit["status"] != "started") >= verdicts

        with self._changed:
            if not self._changed.wait_for(enough, timeout=AUDIT_RECORD_BACKSTOP_SECONDS):
                raise AssertionError(f"{verdicts} verdict record(s) of {tool} did not arrive: {self.pairs}")
            return found()


def audit_records(test):
    """Collect the tool-execution audit records the broker logs from now on."""
    handler = _AuditRecords()
    credential_proxy.LOGGER.addHandler(handler)
    test.addCleanup(credential_proxy.LOGGER.removeHandler, handler)
    return handler


def forged_request(port, method, path, token, payload):
    """Send ``payload`` with FORGED_BODY_KEYS in its body and FORGED_HEADERS beside the credential; the status."""
    headers = {"Content-Type": "application/json", **FORGED_HEADERS}
    if token is not None:
        headers[credential_proxy.TASK_CREDENTIAL_HEADER] = token
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, body=json.dumps({**payload, **FORGED_BODY_KEYS}).encode("utf-8"), headers=headers)
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def request_until_the_close(port, method, path, token, payload):
    """Send one request with FORGED_HEADERS and `Connection: close`; its status and body, once the broker closed.

    The broker closes the connection after its handler left the request, so
    each line that the request writes is in the log when this returns.
    """
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Host": "broker", "Connection": "close", "Content-Type": "application/json", "Content-Length": str(len(body)),
        credential_proxy.TASK_CREDENTIAL_HEADER: token, **FORGED_HEADERS,
    }
    head = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
    with socket.create_connection(("127.0.0.1", port), timeout=AUDIT_RECORD_BACKSTOP_SECONDS) as sock:
        sock.sendall(f"{method} {path} HTTP/1.1\r\n{head}\r\n".encode("ascii") + body)
        response = http.client.HTTPResponse(sock, method=method)
        response.begin()
        answer = response.read()
        if sock.recv(1) != b"":
            raise AssertionError("the broker sent more than one response")
        return response.status, answer


class ProfileWriteRecordTest(unittest.TestCase):
    """The two rules behind the write line and the claim token, with no HTTP."""

    # Every role the broker names, and the socket posture, which has none.
    ROLES = ("",) + tuple(credential_proxy.CALLER_ROLES)

    @staticmethod
    def principal(role=credential_proxy.CALLER_ROLE_PROFILE, **task):
        claims = type("Claims", (), task)() if task else None
        return type("Caller", (), {"role": role, "task": claims})()

    def test_only_a_proposal_create_answer_to_another_role_gets_a_claim_token(self):
        for role in self.ROLES:
            for verb in sorted(vcs_broker.VCS_VERBS):
                with self.subTest(role=role, verb=verb):
                    expected = verb == "proposal-create" and role != "profile"
                    self.assertEqual(expected, credential_proxy.mints_claim_token(role, verb))

    def test_only_the_profile_roles_write_verbs_give_a_record(self):
        caller = {"task": "task-1", "jti": "JTI1"}
        for role in self.ROLES:
            for verb in sorted(vcs_broker.VCS_VERBS):
                with self.subTest(role=role, verb=verb):
                    record = credential_proxy.profile_write_record(self.principal(role, **caller), verb, {}, "github:github.com/acme/infra")
                    if role == "profile" and verb in PROFILE_VCS_WRITES:
                        self.assertEqual(
                            {
                                "event_type": "profile_vcs_write", "verb": verb, "task": "task-1", "jti": "JTI1",
                                "repository": "github:github.com/acme/infra",
                            },
                            record,
                        )
                    else:
                        self.assertIsNone(record)

    def test_a_task_with_no_credential_id_still_gives_a_record(self):
        record = credential_proxy.profile_write_record(self.principal(task="task-1"), "publish", {"branch": "b"}, "r")
        self.assertEqual("", record["jti"])
        self.assertEqual("task-1", record["task"])
        record = credential_proxy.profile_write_record(self.principal(), "publish", {"branch": "b"}, "r")
        self.assertEqual(("", ""), (record["task"], record["jti"]))

    def test_an_answer_that_names_nothing_gives_the_task_and_the_verb(self):
        base = {"event_type": "profile_vcs_write", "task": "task-1", "jti": "JTI1", "repository": "r"}
        caller = self.principal(task="task-1", jti="JTI1")
        answers = (None, [], "text", {}, {"branch": ""}, {"branch": 7}, {"proposal": None}, {"proposal": "text"},
                   {"proposal": {"number": True, "url": ""}}, {"proposal": {"number": "9", "url": 9}})
        for verb in sorted(PROFILE_VCS_WRITES):
            for answer in answers:
                with self.subTest(verb=verb, answer=answer):
                    self.assertEqual({**base, "verb": verb}, credential_proxy.profile_write_record(caller, verb, answer, "r"))

    def test_a_publish_names_the_branch_and_a_proposal_verb_the_number_and_the_url(self):
        caller = self.principal(task="task-1", jti="JTI1")
        answer = {"branch": "platform-agent/fix", "proposal": {"number": 9, "url": "https://forge.example/acme/infra/pull/9"}}
        publish = credential_proxy.profile_write_record(caller, "publish", answer, "r")
        self.assertEqual("platform-agent/fix", publish["branch"])
        self.assertNotIn("number", publish)
        self.assertNotIn("url", publish)
        for verb in ("proposal-create", "proposal-update"):
            with self.subTest(verb=verb):
                record = credential_proxy.profile_write_record(caller, verb, answer, "r")
                self.assertEqual((9, "https://forge.example/acme/infra/pull/9"), (record["number"], record["url"]))
                self.assertNotIn("branch", record)

    def test_a_text_value_is_cleaned_and_capped_for_a_log_line(self):
        caller = self.principal(task="task-1", jti="JTI1")
        # A value with a line break or a space could forge a line or add a
        # `key=value` word to this one's text; neither stays, and no control
        # or format character does either (an escape, a zero-width space).
        forged = "platform-agent/fix\nprofile vcs write verb=publish task=other x\ty\x1bz\u200bw"
        record = credential_proxy.profile_write_record(caller, "publish", {"branch": forged}, "r")
        self.assertEqual("platform-agent/fixprofilevcswriteverb=publishtask=otherxyzw", record["branch"])
        long_branch = "platform-agent/" + "a" * 400
        record = credential_proxy.profile_write_record(caller, "publish", {"branch": long_branch}, "r")
        self.assertLessEqual(len(record["branch"]), credential_proxy.PROFILE_WRITE_BRANCH_LOG_LENGTH)
        url = "https://forge.example/" + "a" * 600
        record = credential_proxy.profile_write_record(caller, "proposal-create", {"proposal": {"number": 1, "url": url}}, "r" * 600)
        self.assertLessEqual(len(record["url"]), credential_proxy.PROFILE_WRITE_VALUE_LOG_LENGTH)
        self.assertLessEqual(len(record["repository"]), credential_proxy.PROFILE_WRITE_VALUE_LOG_LENGTH)


class TaskAuditKeysTest(unittest.TestCase):
    """`task_audit_keys`: the task keys of the broker's audit record, with no HTTP."""

    @staticmethod
    def claims(**changes):
        base = {
            "task": "task-1", "profile": "auditor", "tier": "read", "pod": POD, "pod_uid": POD_UID, "expires": 0,
            "issued_at": 0, "jti": "JTI1", "issuer": "i", "target": None,
        }
        return task_credential.TaskClaims(**{**base, **changes})

    @staticmethod
    def principal(task=None, role=credential_proxy.CALLER_ROLE_PROFILE):
        return credential_proxy.Principal(workload=PROFILE_SA, uid="sa-uid", role=role, pod=POD, pod_uid=POD_UID, task=task)

    def test_the_key_names_are_the_contract(self):
        self.assertEqual(
            AUDIT_TASK_KEYS,
            (
                credential_proxy.TASK_AUDIT_TASK_KEY, credential_proxy.TASK_AUDIT_CREDENTIAL_ID_KEY,
                credential_proxy.TASK_AUDIT_PROFILE_KEY, credential_proxy.TASK_AUDIT_TIER_KEY,
                credential_proxy.TASK_AUDIT_TRIGGER_KEY, credential_proxy.TASK_AUDIT_TRIGGER_ORIGIN_KEY,
            ),
        )

    def test_no_principal_and_no_task_give_no_key(self):
        self.assertEqual({}, credential_proxy.task_audit_keys(None))
        for role in ("",) + tuple(credential_proxy.CALLER_ROLES):
            with self.subTest(role=role):
                self.assertEqual({}, credential_proxy.task_audit_keys(self.principal(role=role)))

    def test_a_task_with_no_trigger_gives_four_keys(self):
        self.assertEqual(
            {"task": "task-1", "jti": "JTI1", "profile": "auditor", "tier": "read"},
            credential_proxy.task_audit_keys(self.principal(self.claims())),
        )

    def test_a_task_with_a_trigger_gives_its_name_and_its_origin_too(self):
        trigger = task_credential.TaskTrigger(name="schedule/compliance-audit", origin="builtin", stream="compliance-audit")
        self.assertEqual(
            {
                "task": "task-1", "jti": "JTI1", "profile": "auditor", "tier": "unattended",
                "trigger": "schedule/compliance-audit", "triggerOrigin": "builtin",
            },
            credential_proxy.task_audit_keys(self.principal(self.claims(tier="unattended", trigger=trigger))),
        )

    def test_the_keys_come_from_the_task_alone(self):
        # The caller text of the principal names another task: it is not read.
        caller = dataclasses.replace(self.principal(self.claims()), caller="task forged-task jti FORGEDJTI")
        self.assertEqual(
            {"task": "task-1", "jti": "JTI1", "profile": "auditor", "tier": "read"},
            credential_proxy.task_audit_keys(caller),
        )

    def test_a_value_is_cleaned_and_capped_for_a_log_line(self):
        # A line break or a space could forge a line or add a word to one;
        # neither stays, and no control or format character does either.
        zero_width_space = chr(0x200B)
        trigger = task_credential.TaskTrigger(name="schedule/a\nforged line\x1b" + zero_width_space, origin="built\tin")
        claims = self.claims(task="task-1\ntask=other x", jti="JTI 1", profile="aud\ritor", tier="re ad", trigger=trigger)
        self.assertEqual(
            {
                "task": "task-1task=otherx", "jti": "JTI1", "profile": "auditor", "tier": "read",
                "trigger": "schedule/aforgedline", "triggerOrigin": "builtin",
            },
            credential_proxy.task_audit_keys(self.principal(claims)),
        )
        keys = credential_proxy.task_audit_keys(self.principal(self.claims(task="t" * 600, jti="j" * 600)))
        self.assertLessEqual(len(keys["task"]), credential_proxy.PROFILE_WRITE_VALUE_LOG_LENGTH)
        self.assertLessEqual(len(keys["jti"]), credential_proxy.PROFILE_WRITE_VALUE_LOG_LENGTH)

    def test_a_value_that_is_no_text_is_empty(self):
        keys = credential_proxy.task_audit_keys(self.principal(self.claims(task=7, jti=None, profile=["auditor"], tier=b"read")))
        self.assertEqual({"task": "", "jti": "", "profile": "", "tier": ""}, keys)


class ProfileAuthenticatorTest(unittest.TestCase):
    """The profile audience and the identity map's ServiceAccounts go together."""

    SHELL = "kubeagents-credential-proxy"
    CHAT = "kubeagents-credential-proxy-chat"
    PROFILE = "kubeagents-credential-proxy-profile"
    AGENT = "system:serviceaccount:kubeagents-system:agent"

    def _authenticator(self, identities=None):
        return credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                self.SHELL: credential_proxy.CALLER_ROLE_SHELL,
                self.CHAT: credential_proxy.CALLER_ROLE_CHAT,
                self.PROFILE: credential_proxy.CALLER_ROLE_PROFILE,
            },
            allowed_callers=frozenset({self.AGENT, PROFILE_SA}),
            profile_identities={PROFILE_SA: task_credential.ProfileIdentity("auditor", "read")} if identities is None else identities,
            api_host="10.0.0.1", api_port="443", ca_file="", token_file="/nonexistent", cache_seconds=0.0,
        )

    def _review(self, username, audience, extra=None):
        user = {"username": username, "uid": "sa-uid", "groups": []}
        if extra is not None:
            user["extra"] = extra
        return {"status": {"authenticated": True, "audiences": [audience], "user": user}}

    def test_a_profile_caller_gets_the_profile_role_with_its_pod_and_uid(self):
        principal = self._authenticator()._principal_from(self._review(
            PROFILE_SA, self.PROFILE,
            {credential_proxy.TOKEN_REVIEW_POD_NAME_EXTRA: [POD], credential_proxy.TOKEN_REVIEW_POD_UID_EXTRA: [POD_UID]},
        ))
        self.assertEqual(credential_proxy.CALLER_ROLE_PROFILE, principal.role)
        self.assertEqual(POD, principal.pod)
        self.assertEqual(POD_UID, principal.pod_uid)

    def test_a_profile_caller_presenting_another_audience_is_refused(self):
        with self.assertRaisesRegex(credential_proxy.AuthenticationError, "only the profile audience"):
            self._authenticator()._principal_from(self._review(PROFILE_SA, self.SHELL))

    def test_another_caller_presenting_the_profile_audience_is_refused(self):
        with self.assertRaisesRegex(credential_proxy.AuthenticationError, "only for profile callers"):
            self._authenticator()._principal_from(self._review(self.AGENT, self.PROFILE))

    def test_an_empty_identity_map_confers_the_role_on_nobody(self):
        with self.assertRaisesRegex(credential_proxy.AuthenticationError, "only for profile callers"):
            self._authenticator(identities={})._principal_from(self._review(PROFILE_SA, self.PROFILE))


class ProfileEnvironmentTest(unittest.TestCase):
    """build_authenticator and build_profile_gate read the operator's rendering."""

    BASE = {
        "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
        "CREDENTIAL_PROXY_ALLOWED_CALLERS": f"system:serviceaccount:ns:agent,{PROFILE_SA}",
        "CREDENTIAL_PROXY_AUDIENCE": "aud-shell",
        "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
        "KUBERNETES_SERVICE_HOST": "10.0.0.1",
    }

    def build(self, **env):
        with mock.patch.dict(os.environ, {**self.BASE, **env}, clear=True):
            authenticator = credential_proxy.build_authenticator()
            return authenticator, credential_proxy.build_profile_gate(authenticator)

    def test_the_profile_role_is_conferred_with_its_map_and_keys(self):
        authenticator, gate = self.build(
            CREDENTIAL_PROXY_PROFILE_AUDIENCE="aud-profile",
            CREDENTIAL_PROXY_PROFILE_IDENTITIES=json.dumps({PROFILE_SA: {"profile": "auditor", "tier": "read"}}),
            A2A_TASK_SIGNING_PUBLIC_KEYS=DOC["trusted"][0],
        )
        self.assertEqual(credential_proxy.CALLER_ROLE_PROFILE, authenticator.audience_roles["aud-profile"])
        self.assertEqual(frozenset({PROFILE_SA}), authenticator.profile_callers)
        self.assertEqual(tuple(DOC["trusted"]), gate.trusted)
        self.assertEqual(task_credential.DEFAULT_MAX_LIFETIME_SECONDS, gate.max_lifetime)

    def test_no_profile_audience_is_no_role_and_no_gate(self):
        authenticator, gate = self.build()
        self.assertNotIn(credential_proxy.CALLER_ROLE_PROFILE, authenticator.audience_roles.values())
        self.assertIsNone(gate)

    def test_a_malformed_identity_map_stops_the_broker(self):
        with self.assertRaisesRegex(RuntimeError, "CREDENTIAL_PROXY_PROFILE_IDENTITIES"):
            self.build(CREDENTIAL_PROXY_PROFILE_AUDIENCE="aud-profile", CREDENTIAL_PROXY_PROFILE_IDENTITIES="[]")

    def test_malformed_keys_stop_the_broker(self):
        identities = json.dumps({PROFILE_SA: {"profile": "auditor", "tier": "read"}})
        for keys in ("not-a-key", ",".join([DOC["trusted"][0], DOC["untrusted"], DOC["trusted"][0]])):
            with self.subTest(keys=keys[:20]):
                with self.assertRaisesRegex(RuntimeError, "A2A_TASK_SIGNING_PUBLIC_KEYS"):
                    self.build(
                        CREDENTIAL_PROXY_PROFILE_AUDIENCE="aud-profile",
                        CREDENTIAL_PROXY_PROFILE_IDENTITIES=identities,
                        A2A_TASK_SIGNING_PUBLIC_KEYS=keys,
                    )

    def test_a_colliding_profile_audience_is_not_conferred(self):
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            authenticator, gate = self.build(CREDENTIAL_PROXY_PROFILE_AUDIENCE="aud-shell")
        self.assertNotIn(credential_proxy.CALLER_ROLE_PROFILE, authenticator.audience_roles.values())
        self.assertIsNone(gate)


class IsolatedExecutionTest(unittest.TestCase):
    """An isolated command runs against an empty kubeconfig, never the host's."""

    def test_isolated_kubectl_reads_no_kubeconfig(self):
        executor = credential_proxy.CommandExecutor.__new__(credential_proxy.CommandExecutor)
        executor.executables = {"kubectl": "/bin/kubectl", "gcloud": "/bin/gcloud"}
        executor.kubectl_timeout_seconds = 60
        seen = {}

        def fake_execute(command, **kwargs):
            seen["command"], seen["kwargs"] = command, kwargs
            return credential_proxy.ExecutionResult(exit_code=0, stdout="", stderr="", duration_ms=0, truncated=False, timed_out=False)

        executor._execute = fake_execute
        executor._default_kubeconfig = mock.Mock(side_effect=AssertionError("the host kubeconfig was resolved"))
        executor._resolve_kubeconfig = mock.Mock(side_effect=AssertionError("a kubeconfig was resolved"))
        confined = confine(["kubectl", "version", "--client"], None, None)
        executor.execute(confined.argv, confined=confined)
        self.assertEqual(Path(os.devnull), seen["kwargs"]["kubeconfig_path"])
        # get-credentials --help with no task is an isolated help read too
        # (#4298); a structure isolated and get-credentials both is refused.
        seen.clear()
        confined = confine(["gcloud", "container", "clusters", "get-credentials", "c", "--help"], None, None)
        executor.execute(confined.argv, confined=confined)
        self.assertEqual(Path(os.devnull), seen["kwargs"]["kubeconfig_path"])
        with self.assertRaises(ValueError):
            executor.execute(confined.argv, confined=dataclasses.replace(confined, get_credentials=True))


REPORT = CASES["a report credential: unattended, a builtin schedule trigger, no target"]
REPORT_STREAM = "/v1/audit-reports/compliance-audit/acme%2Fgitops"
RUN = "20261113T120000.123456Z"
# Every route REPORT_CREDENTIAL_ROUTES admits, one request each.
REPORT_ROUTES = (
    ("GET", "/v1/audit-reports"),
    ("GET", f"{REPORT_STREAM}/latest"),
    ("GET", f"{REPORT_STREAM}/runs"),
    ("GET", f"{REPORT_STREAM}/runs/{RUN}"),
    ("PUT", f"{REPORT_STREAM}/runs/{RUN}"),
    ("PUT", f"{REPORT_STREAM}/latest"),
    ("DELETE", f"{REPORT_STREAM}/latest"),
)


def broker_route_paths() -> list[str]:
    """Every path the broker routes, read from its source and its route tables.

    The /v1/ string literals in credential_proxy.py, the prefixes the handler
    dispatches on, and every ROUTE_ROLES prefix: so a route added to the broker
    later is walked here without anyone listing it.
    """
    source = Path(credential_proxy.__file__).read_text(encoding="utf-8")
    paths = set(re.findall(r'"(/v1/[A-Za-z0-9_./-]*)"', source))
    paths |= {
        credential_proxy.ADMISSION_PATH,
        credential_proxy.API_RELAY_PREFIX,
        credential_proxy.watcher_policy.WATCHER_GCP_PREFIX,
        credential_proxy.watcher_policy.PLATFORM_PUBSUB_PREFIX,
        credential_proxy.watcher_policy.WATCHER_K8S_PREFIX,
        credential_proxy.mcp_policy.MCP_RELAY_PREFIX,
        credential_proxy.feedback_broker.ROUTE,
    }
    paths |= {prefix for prefix, _ in credential_proxy.ROUTE_ROLES}
    # A prefix is walked with something under it, as a caller would send.
    return sorted(path + "x" if path.endswith("/") else path for path in paths)


# request's default: the test class's report credential, where None sends none.
_REPORT_TOKEN = object()


class ReportCredentialTest(unittest.TestCase):
    """A report credential (#5619): no target, admitted to the audit-report routes alone."""

    _restore = staticmethod(ProfileRouteTest._restore)
    set_gate = ProfileRouteTest.set_gate

    # The report credential under test, and the tier its identity runs at.
    report_token = REPORT["token"]
    report_tier = "unattended"

    def setUp(self):
        # The profile route server, with the identity at the report tier.
        ProfileRouteTest.setUp(self)
        # A class that borrows this setUp (RoutePolicyRefusalRecordTest) has no report_tier of its own.
        tier = getattr(self, "report_tier", ReportCredentialTest.report_tier)
        self.identities = {PROFILE_SA: task_credential.ProfileIdentity("auditor", tier)}
        self.set_gate()

    def request(self, method, path, token=_REPORT_TOKEN):
        # token=None sends no credential; by default, the class's report credential.
        token = getattr(self, "report_token", REPORT["token"]) if token is _REPORT_TOKEN else token
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers[credential_proxy.TASK_CREDENTIAL_HEADER] = token
        body = b"{}" if method in ("POST", "PUT") else None
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        try:
            return response.status, json.loads(raw) if raw else {}
        except ValueError:
            return response.status, {"raw": raw.decode("utf-8", "replace")}

    def assert_report_refused(self, status, body):
        self.assertEqual(403, status, body)
        self.assertEqual(credential_proxy.RULE_REPORT_CREDENTIAL_ROUTE, body.get("rule"), body)
        self.assertEqual([], self.executor.calls, "a report credential reached the executor")

    # -- the gate ------------------------------------------------------------

    def test_the_gate_admits_a_report_credential_with_no_target(self):
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, self.report_token)
        self.assertTrue(principal.task.report_only)
        self.assertIsNone(principal.task.target)
        self.assertIsNone(principal.task_target)
        self.assertEqual("compliance-audit", principal.task.trigger.stream)

    def test_the_gate_still_binds_a_report_credential_to_its_pod_and_tier(self):
        for identities in (
            {PROFILE_SA: task_credential.ProfileIdentity("auditor", "read")},
            {PROFILE_SA: task_credential.ProfileIdentity("other", "unattended")},
            {},
        ):
            with self.subTest(identities=identities):
                self.set_gate(identities=identities)
                with self.assertRaises(credential_proxy.TaskCredentialRefused):
                    CredentialProxyHandler.profile_gate.admit(self.principal, self.report_token)
        self.set_gate()
        other_pod = dataclasses.replace(self.principal, pod="auditor-unattended-zzzzz")
        with self.assertRaises(credential_proxy.TaskCredentialRefused):
            CredentialProxyHandler.profile_gate.admit(other_pod, self.report_token)

    # -- default deny ----------------------------------------------------------

    def test_a_report_credential_runs_nothing_on_exec(self):
        for argv in (["kubectl", "get", "pods"], ["gcloud", "config", "list"], ["kubectl", "version", "--client"]):
            with self.subTest(argv=argv):
                connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
                self.addCleanup(connection.close)
                connection.request(
                    "POST", "/v1/exec", body=json.dumps({"argv": argv}).encode("utf-8"),
                    headers={"Content-Type": "application/json", credential_proxy.TASK_CREDENTIAL_HEADER: self.report_token},
                )
                response = connection.getresponse()
                self.assert_report_refused(response.status, json.loads(response.read()))

    def test_every_broker_route_refuses_a_report_credential(self):
        paths = broker_route_paths()
        self.assertIn("/v1/exec", paths)
        self.assertIn(credential_proxy.mcp_policy.MCP_RELAY_PREFIX + "x", paths)
        self.assertIn(credential_proxy.FINDINGS_PREFIX, paths)
        for path in paths:
            for method in ("GET", "POST"):
                if credential_proxy.report_credential_permits(method, path):
                    continue
                # The gate also lets a report credential pass on a findings
                # read route, where the findings rule decides
                # (test_findings_read_routes).
                if credential_proxy.findings_read_permits(method, path):
                    continue
                with self.subTest(method=method, path=path):
                    status, body = self.request(method, path)
                    self.assertEqual(403, status, body)
                    # A route the profile role doesn't reach is refused by the
                    # role table first; every other one by the allowlist.
                    if credential_proxy.required_roles(path) and credential_proxy.CALLER_ROLE_PROFILE not in (
                        credential_proxy.required_roles(path)
                    ):
                        self.assertEqual("CALLER_ROLE_FORBIDDEN", body.get("code"), body)
                    else:
                        self.assertEqual(credential_proxy.RULE_REPORT_CREDENTIAL_ROUTE, body.get("rule"), body)
        self.assertEqual([], self.executor.calls)

    def test_a_route_nobody_listed_is_refused(self):
        # The mutant: a route added to the broker later, with no allowlist
        # entry, is refused to a report credential without any change here.
        for method, path in (
            ("GET", "/v1/findings/a-route-added-later"),
            ("POST", "/v1/findings"),
            ("GET", "/v1/a-route-added-later"),
            ("POST", "/v1/audit-reports"),
            ("POST", f"{REPORT_STREAM}/runs/{RUN}"),
        ):
            with self.subTest(method=method, path=path):
                self.assert_report_refused(*self.request(method, path))

    def test_a_listed_route_passes_the_gate(self):
        # Past the gate, the store routes decide (test_audit_report_routes):
        # here the profile is on no report allowlist, so the answer is theirs,
        # not the allowlist's refusal.
        for method, path in REPORT_ROUTES:
            if method != "GET":
                continue
            with self.subTest(path=path):
                status, body = self.request(method, path)
                self.assertNotEqual(credential_proxy.RULE_REPORT_CREDENTIAL_ROUTE, body.get("rule"), body)

    def test_the_mcp_relay_gives_a_project_task_the_profile_reads(self):
        # Row 7: a project task reaches the Developer Knowledge reads as a
        # cluster task does, and no other server (no gke tool, row 16).
        self.identities = {PROFILE_SA: task_credential.ProfileIdentity("auditor", "read")}
        self.set_gate()
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, CASES["a project target"]["token"])
        self.assertEqual(task_confinement.ProjectTarget("proj-a"), principal.task_target)
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "search_documents", "arguments": {"query": "x"}}}
        decision, offered = credential_proxy.mcp_relay_decision(principal, "developer_knowledge", call)
        self.assertTrue(decision.allowed, decision)
        decision, offered = credential_proxy.mcp_relay_decision(principal, "gke", call)
        self.assertFalse(decision.allowed)
        self.assertEqual(frozenset(), offered)

    def test_the_mcp_relay_treats_a_report_credential_as_no_task(self):
        # Unreachable past the route gate; held here so the relay's own check
        # never reads "has a task" as "is confined".
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, self.report_token)
        decision, offered = credential_proxy.mcp_relay_decision(principal, "developer_knowledge", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search_documents", "arguments": {"query": "x"}},
        })
        self.assertFalse(decision.allowed)
        self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, decision.rule_id)

    def test_a_report_credentials_store_request_writes_the_audit_record_with_its_task_keys(self):
        audits = audit_records(self)
        self.request("GET", "/v1/audit-reports")
        (message, audit), = audits.of(credential_proxy.AUDIT_REPORT_AUDIT_TOOL)
        self.assertEqual(
            {
                "task": "task-1", "jti": _token_jti(self.report_token), "profile": "auditor", "tier": self.report_tier,
                "trigger": "schedule/compliance-audit", "triggerOrigin": "builtin",
            },
            task_keys_of(audit),
        )
        self.assertEqual(("tool_execution_audit", "get"), (audit["event_type"], audit["subcommand"]))
        self.assertTrue(message.startswith("audit-report GET path=/v1/audit-reports principal="), message)

    def test_a_targeted_credential_is_not_held_to_the_report_routes(self):
        self.identities = {PROFILE_SA: task_credential.ProfileIdentity("auditor", "read")}
        self.set_gate()
        status, body = self.request("GET", "/v1/a-route-added-later", token=VALID["token"])
        self.assertNotEqual(credential_proxy.RULE_REPORT_CREDENTIAL_ROUTE, body.get("rule"), body)


class CustomTierReportCredentialTest(ReportCredentialTest):
    """A report credential at a custom unattended-mode tier (#6091).

    The tiers file the broker mounts (A2A_TIERS_FILE) defines nightly in
    unattended mode, so a credential with no target and a trigger at nightly
    is a report credential: admitted on the audit-report routes and refused
    on every other, by every test of ReportCredentialTest. The same credential
    at an interactive-mode tier, or at a tier the file doesn't define, is
    refused at the gate.
    """

    report_token = resigned(REPORT["token"], tier="nightly")
    report_tier = "nightly"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tiers_file = os.path.join(directory.name, "tiers.json")
        self.define_nightly("unattended")
        env = mock.patch.dict(os.environ, {"A2A_TIERS_FILE": self.tiers_file})
        env.start()
        self.addCleanup(env.stop)
        super().setUp()

    def define_nightly(self, mode):
        tmp = self.tiers_file + ".new"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"tiers": [{"name": "nightly", "mode": mode}]}, f)
        os.replace(tmp, self.tiers_file)

    def test_the_gate_refuses_it_at_a_tier_not_known_to_be_unattended(self):
        for name, mode in (("an interactive-mode tier", "interactive"), ("a bad mode", "batch")):
            with self.subTest(tier=name):
                self.define_nightly(mode)
                with self.assertRaises(credential_proxy.TaskCredentialRefused):
                    CredentialProxyHandler.profile_gate.admit(self.principal, self.report_token)
        os.remove(self.tiers_file)
        with self.assertRaises(credential_proxy.TaskCredentialRefused):
            CredentialProxyHandler.profile_gate.admit(self.principal, self.report_token)


REPO_READ = CASES["a repository-read credential: repo_read, no target"]
REPO_READ_WITH_A_PERMIT = CASES["a repository-read credential with a write permit"]


class RepoReadCredentialTest(unittest.TestCase):
    """A repository-read credential (#8290): no target, the version-control read verbs alone.

    The dispatcher mints it for a read-tier task naming no cluster of a profile
    that sets spec.repositoryReads.
    """

    _restore = staticmethod(ProfileRouteTest._restore)
    set_gate = ProfileRouteTest.set_gate

    def setUp(self):
        ProfileRouteTest.setUp(self)

    def request(self, method, path, token=REPO_READ["token"]):
        return ReportCredentialTest.request(self, method, path, token=token)

    def assert_repo_read_refused(self, status, body):
        self.assertEqual(403, status, body)
        self.assertEqual(credential_proxy.RULE_REPO_READ_CREDENTIAL_ROUTE, body.get("rule"), body)
        self.assertEqual([], self.executor.calls, "a repository-read credential reached the executor")

    # -- the gate ------------------------------------------------------------

    def test_the_gate_admits_a_repo_read_credential_with_no_target(self):
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, REPO_READ["token"])
        self.assertTrue(principal.task.repo_read_only)
        self.assertFalse(principal.task.report_only or principal.task.claims_only)
        self.assertIsNone(principal.task.target)
        self.assertIsNone(principal.task_target)
        self.assertEqual(frozenset(), principal.task.permits)

    def test_an_opted_in_persons_turn_gives_up_nothing_for_repo_reads(self):
        # An opted-in profile's interactive turn is minted a repository-read
        # credential in place of a claims-only one. The claims-only one is no
        # task: the gate hands back the principal unchanged, exactly what no
        # credential gets, so it reaches no route the turn now loses. The
        # repository-read one keeps the requester and adds the read verbs.
        gate = CredentialProxyHandler.profile_gate
        self.assertEqual(gate.admit(self.principal, None), gate.admit(self.principal, CLAIMS_ONLY["token"]))
        with_requester = CASES["a repository-read credential with a requester"]
        principal = gate.admit(self.principal, with_requester["token"])
        self.assertTrue(principal.task.repo_read_only)
        self.assertIsNotNone(principal.task.requester)
        self.assertFalse(principal.task.interactive)

    def test_the_gate_still_binds_a_repo_read_credential_to_its_pod_and_tier(self):
        for identities in (
            {PROFILE_SA: task_credential.ProfileIdentity("auditor", "unattended")},
            {PROFILE_SA: task_credential.ProfileIdentity("other", "read")},
            {},
        ):
            with self.subTest(identities=identities):
                self.set_gate(identities=identities)
                with self.assertRaises(credential_proxy.TaskCredentialRefused):
                    CredentialProxyHandler.profile_gate.admit(self.principal, REPO_READ["token"])
        self.set_gate()
        other_pod = dataclasses.replace(self.principal, pod="auditor-read-zzzzz")
        with self.assertRaises(credential_proxy.TaskCredentialRefused):
            CredentialProxyHandler.profile_gate.admit(other_pod, REPO_READ["token"])

    def test_a_repo_read_credential_carrying_a_write_permit_is_refused(self):
        # It never writes: the verifier refuses the permit beside repo_read,
        # so the request is refused whole, on a write verb and a read verb.
        with self.assertRaises(credential_proxy.TaskCredentialRefused):
            CredentialProxyHandler.profile_gate.admit(self.principal, REPO_READ_WITH_A_PERMIT["token"])
        for verb in ("proposal-create", "publish", "issue-view"):
            with self.subTest(verb=verb):
                status, body = self.request("POST", f"/v1/vcs/{verb}", token=REPO_READ_WITH_A_PERMIT["token"])
                self.assertEqual(403, status, body)
                self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"), body)

    # -- default deny ----------------------------------------------------------

    def test_a_repo_read_credential_runs_nothing_on_exec(self):
        for argv in (["kubectl", "get", "pods"], ["gcloud", "config", "list"], ["kubectl", "version", "--client"]):
            with self.subTest(argv=argv):
                connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
                self.addCleanup(connection.close)
                connection.request(
                    "POST", "/v1/exec", body=json.dumps({"argv": argv}).encode("utf-8"),
                    headers={"Content-Type": "application/json", credential_proxy.TASK_CREDENTIAL_HEADER: REPO_READ["token"]},
                )
                response = connection.getresponse()
                self.assert_repo_read_refused(response.status, json.loads(response.read()))

    def test_every_write_and_unlisted_vcs_verb_is_refused(self):
        verbs = set(credential_proxy.ROLE_VCS_VERBS[credential_proxy.CALLER_ROLE_PROFILE]) | {"capabilities", "snapshot"}
        for verb in sorted(verbs - credential_proxy.REPO_READ_VCS_VERBS):
            with self.subTest(verb=verb):
                self.assert_repo_read_refused(*self.request("POST", f"/v1/vcs/{verb}"))
        for path in ("/v1/vcs/issue_list", "/v1/vcs/clone/", "/v1/vcs/clone?x=1", "/v1/vcs/Clone"):
            with self.subTest(path=path):
                self.assert_repo_read_refused(*self.request("POST", path))
        for verb in sorted(credential_proxy.REPO_READ_VCS_VERBS):
            with self.subTest(verb=verb, method="GET"):
                self.assert_repo_read_refused(*self.request("GET", f"/v1/vcs/{verb}"))

    def test_every_broker_route_refuses_a_repo_read_credential(self):
        paths = broker_route_paths()
        self.assertIn("/v1/exec", paths)
        for path in paths:
            for method in ("GET", "POST"):
                if credential_proxy.repo_read_credential_permits(method, path):
                    continue
                with self.subTest(method=method, path=path):
                    status, body = self.request(method, path)
                    self.assertEqual(403, status, body)
                    if credential_proxy.required_roles(path) and credential_proxy.CALLER_ROLE_PROFILE not in (
                        credential_proxy.required_roles(path)
                    ):
                        self.assertEqual("CALLER_ROLE_FORBIDDEN", body.get("code"), body)
                    else:
                        self.assertEqual(credential_proxy.RULE_REPO_READ_CREDENTIAL_ROUTE, body.get("rule"), body)
        self.assertEqual([], self.executor.calls)

    def test_a_listed_verb_passes_the_gate(self):
        # Past the gate, the version-control routes decide; here the answer is
        # theirs, not the allowlist's refusal.
        for verb in sorted(credential_proxy.REPO_READ_VCS_VERBS):
            with self.subTest(verb=verb):
                status, body = self.request("POST", f"/v1/vcs/{verb}")
                self.assertNotEqual(credential_proxy.RULE_REPO_READ_CREDENTIAL_ROUTE, body.get("rule"), body)
                self.assertNotEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"), body)
        self.assertIsNone(credential_proxy.profile_vcs_refusal(
            CredentialProxyHandler.profile_gate.admit(self.principal, REPO_READ["token"]), "clone",
        ))

    def test_the_allowlist_is_exactly_the_seven_read_verbs(self):
        self.assertEqual(
            frozenset({"identity", "clone", "issue-list", "issue-view", "proposal-list", "proposal-view", "branch-view"}),
            credential_proxy.REPO_READ_VCS_VERBS,
        )
        self.assertEqual(
            sorted(("POST", f"/v1/vcs/{verb}") for verb in credential_proxy.REPO_READ_VCS_VERBS),
            sorted((method, pattern.pattern.replace("\\", "")) for method, pattern in credential_proxy.REPO_READ_CREDENTIAL_ROUTES),
        )
        self.assertFalse(credential_proxy.REPO_READ_VCS_VERBS & credential_proxy.PROFILE_PERMIT_GATED_VCS_VERBS)
        self.assertLessEqual(
            credential_proxy.REPO_READ_VCS_VERBS, credential_proxy.ROLE_VCS_VERBS[credential_proxy.CALLER_ROLE_PROFILE],
        )

    def test_the_mcp_relay_treats_a_repo_read_credential_as_no_task(self):
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, REPO_READ["token"])
        decision, _ = credential_proxy.mcp_relay_decision(principal, "developer_knowledge", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search_documents", "arguments": {"query": "x"}},
        })
        self.assertFalse(decision.allowed)
        self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, decision.rule_id)

    def test_a_targeted_credential_is_not_held_to_the_repo_read_routes(self):
        status, body = self.request("POST", "/v1/vcs/publish", token=VALID["token"])
        self.assertNotEqual(credential_proxy.RULE_REPO_READ_CREDENTIAL_ROUTE, body.get("rule"), body)


AUDIT_REPORT_READ = CASES["an audit-report-read credential: audit_report_read, no target"]
# One request for each route AUDIT_REPORT_READ_CREDENTIAL_ROUTES admits.
AUDIT_REPORT_READ_ROUTES = (
    ("GET", "/v1/audit-reports"),
    ("GET", f"{REPORT_STREAM}/latest"),
    ("GET", f"{REPORT_STREAM}/runs"),
    ("GET", f"{REPORT_STREAM}/runs/{RUN}"),
    ("GET", f"{REPORT_STREAM}/runs/state-task-1"),
    ("GET", f"{REPORT_STREAM}/runs/report-task-1"),
)


class AuditReportReadCredentialTest(unittest.TestCase):
    """An audit-report-read credential: no target, the read routes of the audit-report store alone.

    Nothing mints it in this release. The store's own rules behind the route
    list are in test_audit_report_routes.
    """

    _restore = staticmethod(ProfileRouteTest._restore)
    set_gate = ProfileRouteTest.set_gate

    def setUp(self):
        ProfileRouteTest.setUp(self)

    def request(self, method, path, token=AUDIT_REPORT_READ["token"]):
        return ReportCredentialTest.request(self, method, path, token=token)

    def assert_audit_report_read_refused(self, status, body):
        self.assertEqual(403, status, body)
        self.assertEqual(credential_proxy.RULE_AUDIT_REPORT_READ_CREDENTIAL_ROUTE, body.get("rule"), body)
        self.assertEqual([], self.executor.calls, "an audit-report-read credential reached the executor")

    # -- the gate ------------------------------------------------------------

    def test_the_gate_admits_an_audit_report_read_credential_with_no_target(self):
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, AUDIT_REPORT_READ["token"])
        self.assertTrue(principal.task.audit_report_read_only)
        self.assertFalse(principal.task.report_only or principal.task.claims_only or principal.task.repo_read_only)
        self.assertIsNone(principal.task.target)
        self.assertIsNone(principal.task_target)
        self.assertIsNone(principal.task.trigger)
        self.assertEqual(frozenset(), principal.task.permits)

    def test_the_gate_still_binds_it_to_its_pod_its_profile_and_its_tier(self):
        for identities in (
            {PROFILE_SA: task_credential.ProfileIdentity("auditor", "unattended")},
            {PROFILE_SA: task_credential.ProfileIdentity("other", "read")},
            {},
        ):
            with self.subTest(identities=identities):
                self.set_gate(identities=identities)
                with self.assertRaises(credential_proxy.TaskCredentialRefused):
                    CredentialProxyHandler.profile_gate.admit(self.principal, AUDIT_REPORT_READ["token"])
        self.set_gate()
        other_pod = dataclasses.replace(self.principal, pod="auditor-read-zzzzz")
        with self.assertRaises(credential_proxy.TaskCredentialRefused):
            CredentialProxyHandler.profile_gate.admit(other_pod, AUDIT_REPORT_READ["token"])

    def test_the_gate_refuses_each_other_form_of_the_claim(self):
        # Never a permit, no target, no claim of a schedule (a trigger, a
        # scheduled run), no child script: the verifier refuses the claim
        # beside each, so the request is refused whole, on a read route of the
        # store too. A task below a scheduled chain that carries none of these
        # claims is not told apart here: the minter must hold that.
        for name in (
            "an audit-report-read credential with a write permit",
            "an audit-report-read credential with the unattended write permit",
            "an audit-report-read credential with a trigger",
            "an audit-report-read credential with a scheduled run",
            "an audit-report-read credential with interactive",
            "an audit-report-read credential with a child script",
            "an audit-report-read credential claiming repo_read",
            "an audit-report-read credential with a target",
            "a project target with audit_report_read",
            "an audit-report-read credential at a custom tier",
            "audit_report_read false",
            "audit_report_read null",
        ):
            with self.subTest(case=name):
                with self.assertRaises(credential_proxy.TaskCredentialRefused):
                    CredentialProxyHandler.profile_gate.admit(self.principal, CASES[name]["token"])
                status, body = self.request("GET", f"{REPORT_STREAM}/latest", token=CASES[name]["token"])
                self.assertEqual(403, status, body)
                self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"), body)

    def test_a_credential_of_another_shape_is_admitted_as_before(self):
        # The old shapes show no change at the gate: none is an
        # audit-report-read task.
        gate = CredentialProxyHandler.profile_gate
        self.assertEqual(gate.admit(self.principal, None), gate.admit(self.principal, CLAIMS_ONLY["token"]))
        for case in (VALID, REPO_READ):
            principal = gate.admit(self.principal, case["token"])
            self.assertFalse(principal.task.audit_report_read_only)
        self.assertTrue(gate.admit(self.principal, REPO_READ["token"]).task.repo_read_only)
        self.assertIsNotNone(gate.admit(self.principal, VALID["token"]).task_target)

    # -- default deny ----------------------------------------------------------

    def test_it_runs_nothing_on_exec(self):
        for argv in (["kubectl", "get", "pods"], ["gcloud", "config", "list"], ["kubectl", "version", "--client"]):
            with self.subTest(argv=argv):
                connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
                self.addCleanup(connection.close)
                connection.request(
                    "POST", "/v1/exec", body=json.dumps({"argv": argv}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        credential_proxy.TASK_CREDENTIAL_HEADER: AUDIT_REPORT_READ["token"],
                    },
                )
                response = connection.getresponse()
                self.assert_audit_report_read_refused(response.status, json.loads(response.read()))

    def test_every_broker_route_refuses_it(self):
        paths = broker_route_paths()
        self.assertIn("/v1/exec", paths)
        self.assertIn(credential_proxy.mcp_policy.MCP_RELAY_PREFIX + "x", paths)
        self.assertIn(credential_proxy.FINDINGS_PREFIX, paths)
        self.assertIn(credential_proxy.VCS_ROUTE_PREFIX + "x", paths)
        for path in paths:
            for method in ("GET", "POST"):
                if credential_proxy.audit_report_read_credential_permits(method, path):
                    continue
                with self.subTest(method=method, path=path):
                    status, body = self.request(method, path)
                    self.assertEqual(403, status, body)
                    if credential_proxy.required_roles(path) and credential_proxy.CALLER_ROLE_PROFILE not in (
                        credential_proxy.required_roles(path)
                    ):
                        self.assertEqual("CALLER_ROLE_FORBIDDEN", body.get("code"), body)
                    else:
                        self.assertEqual(credential_proxy.RULE_AUDIT_REPORT_READ_CREDENTIAL_ROUTE, body.get("rule"), body)
        self.assertEqual([], self.executor.calls)

    def test_it_reaches_no_other_route_that_a_report_credential_reaches(self):
        # Routes that a report credential can pass the gate on, beside the six
        # reads: two findings reads and the version-control read verbs. And
        # each write of the store, the two records that a run reads back
        # about itself, and a route that a later change adds.
        routes = [("GET", credential_proxy.FINDINGS_RANKED_ROUTE), ("GET", credential_proxy.FINDINGS_LIST_ROUTE)]
        routes += [("POST", credential_proxy.VCS_ROUTE_PREFIX + verb) for verb in sorted(credential_proxy.REPO_READ_VCS_VERBS)]
        routes += [(method, path) for method, path in REPORT_ROUTES if method != "GET"]
        routes += [
            ("GET", f"{REPORT_STREAM}/runs/started-task-1"),
            ("GET", f"{REPORT_STREAM}/runs/declared-task-1"),
            ("PUT", f"{REPORT_STREAM}/runs/started-task-1"),
            ("PUT", f"{REPORT_STREAM}/runs/declared-task-1"),
            ("PUT", f"{REPORT_STREAM}/runs/state-task-1"),
            ("PUT", f"{REPORT_STREAM}/runs/report-task-1"),
            ("GET", "/v1/a-route-added-later"),
            ("GET", "/v1/audit-reports/a-route-added-later/x/y/z/more"),
        ]
        for method, path in routes:
            with self.subTest(method=method, path=path):
                self.assertFalse(credential_proxy.audit_report_read_credential_permits(method, path))
                self.assert_audit_report_read_refused(*self.request(method, path))

    def test_a_listed_route_passes_the_gate(self):
        # Past the gate, the store routes decide (test_audit_report_routes):
        # here the profile is on no reader list, so the answer is theirs, not
        # the refusal of the route list.
        for method, path in AUDIT_REPORT_READ_ROUTES:
            with self.subTest(path=path):
                self.assertTrue(credential_proxy.audit_report_read_credential_permits(method, path))
                status, body = self.request(method, path)
                self.assertNotEqual(credential_proxy.RULE_AUDIT_REPORT_READ_CREDENTIAL_ROUTE, body.get("rule"), body)
                self.assertNotEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"), body)

    def test_the_route_list_is_exactly_the_six_reads(self):
        self.assertEqual(
            [
                ("GET", credential_proxy.AUDIT_REPORTS_PREFIX),
                ("GET", f"{credential_proxy._REPORT_STREAM}/latest"),
                ("GET", f"{credential_proxy._REPORT_STREAM}/runs"),
                ("GET", f"{credential_proxy._REPORT_STREAM}/runs/{credential_proxy._REPORT_RUN_STAMP}"),
                ("GET", f"{credential_proxy._REPORT_STREAM}/runs/{credential_proxy._REPORT_STATE}"),
                ("GET", f"{credential_proxy._REPORT_STREAM}/runs/{credential_proxy._REPORT_REPORT}"),
            ],
            [(method, pattern.pattern) for method, pattern in credential_proxy.AUDIT_REPORT_READ_CREDENTIAL_ROUTES],
        )
        # Each entry is an entry of the report credential's list: the new list
        # is never wider than that one.
        report = [(method, pattern.pattern) for method, pattern in credential_proxy.REPORT_CREDENTIAL_ROUTES]
        for entry in [(method, pattern.pattern) for method, pattern in credential_proxy.AUDIT_REPORT_READ_CREDENTIAL_ROUTES]:
            self.assertIn(entry, report)

    def test_the_mcp_relay_treats_it_as_no_task(self):
        # Unreachable past the route gate; held here so the relay's own check
        # never reads "has a task" as "is confined".
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, AUDIT_REPORT_READ["token"])
        decision, _ = credential_proxy.mcp_relay_decision(principal, "developer_knowledge", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search_documents", "arguments": {"query": "x"}},
        })
        self.assertFalse(decision.allowed)
        self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, decision.rule_id)

    def test_a_targeted_credential_is_not_held_to_the_audit_report_read_routes(self):
        status, body = self.request("GET", "/v1/a-route-added-later", token=VALID["token"])
        self.assertNotEqual(credential_proxy.RULE_AUDIT_REPORT_READ_CREDENTIAL_ROUTE, body.get("rule"), body)


BOUND_NAMESPACE = "team-a"
DOCUMENTATION_RELAY = "/v1/mcp/developer_knowledge"


@dataclasses.dataclass(frozen=True)
class _TargetWithALaterAttribute(task_credential.TaskTarget):
    """A target as a later change could make it: one more attribute."""

    zone: str = ""


class _VerifierThatRetargets:
    """task_credential, with a verify that changes the target it read.

    The verifier refuses the target key ``namespace``, so no token gives the
    gate a target with one; this hands it the valid credential's claims with
    the target ``retarget`` returns.
    """

    TaskCredentialError = task_credential.TaskCredentialError
    bind = staticmethod(task_credential.bind)

    def __init__(self, retarget):
        self.retarget = retarget

    def verify(self, token, trusted, now, max_lifetime):
        claims = task_credential.verify(token, trusted, now, max_lifetime)
        return dataclasses.replace(claims, target=self.retarget(claims.target))


class NamespaceCredentialTest(unittest.TestCase):
    """A credential whose target has a namespace: the documentation relay alone.

    docs/designs/profile-namespace-bound.md, "Each other route". The token is
    the valid cluster credential; the gate's verifier gives its target the
    namespace (_VerifierThatRetargets).
    """

    _restore = staticmethod(ProfileRouteTest._restore)
    set_gate = ProfileRouteTest.set_gate

    def setUp(self):
        ProfileRouteTest.setUp(self)
        self.retarget(lambda target: dataclasses.replace(target, namespace=BOUND_NAMESPACE))

    def retarget(self, function):
        CredentialProxyHandler.profile_gate._verifier = _VerifierThatRetargets(function)

    def request(self, method, path, token=VALID["token"]):
        return ReportCredentialTest.request(self, method, path, token=token)

    def exec(self, argv):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        connection.request(
            "POST", "/v1/exec", body=json.dumps({"argv": argv}).encode("utf-8"),
            headers={"Content-Type": "application/json", credential_proxy.TASK_CREDENTIAL_HEADER: VALID["token"]},
        )
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def assert_namespace_refused(self, status, body):
        self.assertEqual(403, status, body)
        self.assertEqual("SECURITY_POLICY_BLOCKED", body.get("code"), body)
        self.assertEqual(credential_proxy.RULE_NAMESPACE_CREDENTIAL_ROUTE, body.get("rule"), body)
        self.assertEqual([], self.executor.calls, "a credential with a namespace target reached the executor")

    # -- the gate ------------------------------------------------------------

    def test_a_namespace_target_is_never_a_plain_cluster_task(self):
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, VALID["token"])
        self.assertEqual(BOUND_NAMESPACE, principal.task_namespace)
        self.assertIsNone(principal.task_target)
        self.assertEqual(BOUND_NAMESPACE, principal.task.target.namespace)
        self.assertTrue(principal.task.target.is_cluster)
        # An empty namespace is a namespace too: only None says "no namespace".
        self.retarget(lambda target: dataclasses.replace(target, namespace=""))
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, VALID["token"])
        self.assertEqual("", principal.task_namespace)
        self.assertIsNone(principal.task_target)
        self.assert_namespace_refused(*self.exec(["kubectl", "get", "pods"]))

    def test_a_namespace_target_that_names_no_cluster_is_refused_whole(self):
        self.retarget(lambda target: dataclasses.replace(target, location="", cluster="", namespace=BOUND_NAMESPACE))
        with self.assertRaisesRegex(credential_proxy.TaskCredentialRefused, "names no cluster"):
            CredentialProxyHandler.profile_gate.admit(self.principal, VALID["token"])
        status, body = self.request("POST", DOCUMENTATION_RELAY)
        self.assertEqual(403, status, body)
        self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"), body)

    def test_a_cluster_target_has_no_namespace_mark(self):
        self.set_gate()
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, VALID["token"])
        self.assertIsNone(principal.task_namespace)
        self.assertIsNotNone(principal.task_target)
        status, body = self.exec(["kubectl", "get", "pods"])
        self.assertNotEqual(credential_proxy.RULE_NAMESPACE_CREDENTIAL_ROUTE, body.get("rule"), body)

    def test_the_gate_still_binds_a_namespace_credential_to_its_pod(self):
        other_pod = dataclasses.replace(self.principal, pod="another-pod")
        with self.assertRaises(credential_proxy.TaskCredentialRefused):
            CredentialProxyHandler.profile_gate.admit(other_pod, VALID["token"])

    def test_a_target_with_an_attribute_the_broker_does_not_read_is_refused(self):
        self.assertEqual(
            credential_proxy.TASK_TARGET_ATTRIBUTES,
            frozenset(field.name for field in dataclasses.fields(task_credential.TaskTarget)),
        )
        for name, function in (
            ("beside a namespace", lambda target: _TargetWithALaterAttribute(
                **dataclasses.asdict(dataclasses.replace(target, namespace=BOUND_NAMESPACE)), zone="a")),
            ("beside a cluster", lambda target: _TargetWithALaterAttribute(**dataclasses.asdict(target), zone="a")),
            ("with its default", lambda target: _TargetWithALaterAttribute(**dataclasses.asdict(target))),
        ):
            with self.subTest(name):
                self.retarget(function)
                with self.assertRaisesRegex(credential_proxy.TaskCredentialRefused, "attribute this broker does not read"):
                    CredentialProxyHandler.profile_gate.admit(self.principal, VALID["token"])
                status, body = self.exec(["kubectl", "get", "pods"])
                self.assertEqual(403, status, body)
                self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"), body)
        self.assertEqual([], self.executor.calls)

    # -- default deny ----------------------------------------------------------

    def test_the_proxy_has_no_gate_or_its_gate_is_off(self):
        # The broker's test for that state of the release table of
        # docs/designs/profile-namespace-bound.md. The proxy then takes no
        # worker's kubectl, so it can come to /v1/exec; "Each other route"
        # says that the refusal of /v1/exec holds in each release. The broker
        # runs none of it, in the namespace or out of it, and no gcloud and
        # no local command either.
        for argv in (
            ["kubectl", "get", "pods"],
            ["kubectl", "get", "pods", "--namespace", BOUND_NAMESPACE],
            ["kubectl", "get", "pods", "--all-namespaces"],
            ["gcloud", "logging", "read", "resource.type=k8s_container"],
            ["gcloud", "config", "list"],
            ["kubectl", "version", "--client"],
        ):
            with self.subTest(argv=argv):
                self.assert_namespace_refused(*self.exec(argv))

    def test_each_other_route_is_refused(self):
        verbs = set(credential_proxy.ROLE_VCS_VERBS[credential_proxy.CALLER_ROLE_PROFILE]) | {"capabilities", "snapshot"}
        for verb in sorted(verbs):
            with self.subTest(verb=verb):
                self.assert_namespace_refused(*self.request("POST", f"/v1/vcs/{verb}"))
        for method, path in (
            ("GET", "/v1/audit-reports"),
            ("GET", "/v1/audit-reports/compliance-audit/acme%2Fgitops/latest"),
            ("PUT", "/v1/audit-reports/compliance-audit/acme%2Fgitops/latest"),
            ("POST", "/v1/mcp/gke"),
            ("GET", "/v1/a-route-added-later"),
            ("POST", "/v1/a-route-added-later"),
        ):
            with self.subTest(method=method, path=path):
                self.assert_namespace_refused(*self.request(method, path))

    def test_only_the_whole_path_of_the_documentation_relay_is_on_the_list(self):
        for method, path in (
            ("GET", DOCUMENTATION_RELAY),
            ("POST", "/v1/mcp/"),
            ("POST", "/v1/mcp"),
            ("POST", DOCUMENTATION_RELAY + "/"),
            ("POST", DOCUMENTATION_RELAY + "?x=1"),
            ("POST", DOCUMENTATION_RELAY + "/x"),
            ("POST", DOCUMENTATION_RELAY + "x"),
            ("POST", "/v1/mcp/Developer_Knowledge"),
            ("POST", "/v1/mcp/developer-knowledge"),
        ):
            with self.subTest(method=method, path=path):
                self.assert_namespace_refused(*self.request(method, path))

    def test_every_broker_route_refuses_a_namespace_credential(self):
        paths = broker_route_paths()
        self.assertIn("/v1/exec", paths)
        for path in paths:
            for method in ("GET", "POST"):
                if credential_proxy.namespace_credential_permits(method, path):
                    continue
                with self.subTest(method=method, path=path):
                    status, body = self.request(method, path)
                    self.assertEqual(403, status, body)
                    if credential_proxy.required_roles(path) and credential_proxy.CALLER_ROLE_PROFILE not in (
                        credential_proxy.required_roles(path)
                    ):
                        self.assertEqual("CALLER_ROLE_FORBIDDEN", body.get("code"), body)
                    else:
                        self.assertEqual(credential_proxy.RULE_NAMESPACE_CREDENTIAL_ROUTE, body.get("rule"), body)
        self.assertEqual([], self.executor.calls)

    # -- the one route ---------------------------------------------------------

    def test_the_documentation_relay_passes_the_gate(self):
        # Past the gate the relay decides; here the answer is the relay's, not
        # the list's refusal, and the relay reads the caller as a task.
        status, body = self.request("POST", DOCUMENTATION_RELAY)
        self.assertNotEqual(credential_proxy.RULE_NAMESPACE_CREDENTIAL_ROUTE, body.get("rule"), body)
        self.assertNotEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"), body)
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, VALID["token"])
        decision, offered = credential_proxy.mcp_relay_decision(principal, "developer_knowledge", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search_documents", "arguments": {"query": "x"}},
        })
        self.assertTrue(decision.allowed, decision)
        self.assertEqual(credential_proxy.mcp_policy.PROFILE_SERVER_TOOLS["developer_knowledge"], offered)

    def test_the_list_is_exactly_the_documentation_relay(self):
        self.assertEqual(
            [("POST", DOCUMENTATION_RELAY)],
            [(method, pattern.pattern.replace("\\", "")) for method, pattern in credential_proxy.NAMESPACE_CREDENTIAL_ROUTES],
        )
        self.assertTrue(credential_proxy.namespace_credential_permits("POST", DOCUMENTATION_RELAY))
        self.assertIn(credential_proxy.NAMESPACE_CREDENTIAL_MCP_SERVER, credential_proxy.mcp_policy.PROFILE_SERVER_TOOLS)


class UnattendedWriteForgeRulesTest(unittest.TestCase):
    """The forge rules of the unattended write permit: the forge half of row 13
    of docs/designs/unattended-write-permit.md, and the broker's list of forge
    kinds for the permit.

    ``unattended_write_forge_refusal`` reads the forge of a repository and
    nothing else. A forge here is an object of an adapter class with no
    ``__init__`` run: the rule reads the class of the object, the name of that
    class and one more attribute of that class.
    """

    refusal = staticmethod(credential_proxy.unattended_write_forge_refusal)
    providers = credential_proxy.providers
    unknown = credential_proxy.UNATTENDED_WRITE_UNKNOWN_FORGE_REFUSAL
    label_text = credential_proxy.UNATTENDED_WRITE_LABEL_TEXT_REFUSAL
    off_the_list = credential_proxy.UNATTENDED_WRITE_FORGE_KIND_REFUSAL
    kinds = credential_proxy.UNATTENDED_WRITE_FORGE_KINDS

    def adapters(self):
        return [(cls, cls.__new__(cls)) for cls in self.providers.AVAILABLE]

    def test_each_adapter_kind_of_the_image_gets_its_answer(self):
        # The five kinds, each by name. An adapter that joins the image is in
        # no line here, so it changes this test on purpose.
        answers = {
            "github": None,
            "gitea": self.off_the_list,
            "gitlab": self.label_text,
            "bitbucket": self.off_the_list,
            "bitbucket-datacenter": self.off_the_list,
            "azure-devops": self.off_the_list,
        }
        self.assertEqual(sorted(answers), sorted(cls.name for cls in self.providers.AVAILABLE))
        for cls, forge in self.adapters():
            with self.subTest(kind=cls.name):
                self.assertEqual(answers[cls.name], self.refusal(forge))
        self.assertEqual(3, len({self.unknown, self.label_text, self.off_the_list}))

    def test_the_list_is_github_only(self):
        self.assertEqual(frozenset({"github"}), self.kinds)
        # Each name of the list is the name of one adapter class of the image.
        names = [cls.name for cls in self.providers.AVAILABLE]
        for kind in sorted(self.kinds):
            with self.subTest(kind=kind):
                self.assertEqual(1, names.count(kind))

    def test_an_adapter_kind_off_the_list_is_refused_with_a_plain_no_to_the_label_question(self):
        refused = []
        for cls, forge in self.adapters():
            if cls.name in self.kinds:
                continue
            # The rule reads the answer of the adapter class, so the plain
            # "no" is on the class for the time of the call.
            with self.subTest(kind=cls.name), mock.patch.object(cls, "text_sets_labels", False):
                self.assertEqual(self.off_the_list, self.refusal(forge))
                refused.append(cls.name)
        self.assertEqual(["gitlab", "gitea", "bitbucket", "bitbucket-datacenter", "azure-devops"], refused)

    def test_the_kind_is_the_name_of_the_class_and_not_of_the_object(self):
        # An object can give itself a name; the stub of the registry does.
        # The rule reads the class.
        asked = []
        for cls, forge in self.adapters():
            if cls.name in self.kinds or cls.text_sets_labels is not False:
                continue
            asked.append(cls.name)
            for kind in sorted(self.kinds):
                with self.subTest(kind=cls.name, named=kind):
                    forge.name = kind
                    self.assertEqual(self.off_the_list, self.refusal(forge))
        self.assertEqual(["gitea", "bitbucket", "bitbucket-datacenter", "azure-devops"], asked)

    def test_a_name_of_the_list_is_matched_whole(self):
        # A kind whose name only starts like a name of the list, is a part of
        # one, or differs in case, is another kind. The class of an adapter of
        # the list gets such a name here for the time of one call.
        asked = []
        for cls, forge in self.adapters():
            if cls.name not in self.kinds:
                continue
            asked.append(cls.name)
            self.assertIsNone(self.refusal(forge))
            for name in (f"{cls.name}-enterprise", cls.name[:3], cls.name.upper(), ""):
                with self.subTest(kind=cls.name, named=name), mock.patch.object(cls, "name", name):
                    self.assertEqual(self.off_the_list, self.refusal(forge))
            self.assertIsNone(self.refusal(forge))
        self.assertEqual(["github"], asked)

    def test_a_stub_is_a_forge_kind_that_the_broker_does_not_know(self):
        # The registry gives a stub for a host that it has a name for and no
        # credential. The stub has the base class's answer to the label
        # question, so the label question alone would pass it. A name that
        # no adapter has is the same case.
        for name in [*sorted(cls.name for cls in self.providers.AVAILABLE), "sourcehut"]:
            with self.subTest(name=name):
                stub = self.providers.StubForge(name, (f"{name}.example",), "pull request", ["a credential"])
                self.assertIs(False, stub.text_sets_labels)
                self.assertEqual(self.unknown, self.refusal(stub))

    def test_what_is_no_adapter_object_is_refused(self):
        subclasses = [type(f"Local{cls.__name__}", (cls,), {}) for cls in self.providers.AVAILABLE]
        not_known = [
            None,
            object(),
            mock.Mock(),
            mock.Mock(text_sets_labels=False),
            self.providers.Forge,
            self.providers.Forge.__new__(self.providers.Forge),
            *self.providers.AVAILABLE,
            *(sub.__new__(sub) for sub in subclasses),
            # A stand-in that gives an adapter class as its __class__.
            *(mock.Mock(spec=cls, text_sets_labels=False) for cls in self.providers.AVAILABLE),
        ]
        for forge in not_known:
            with self.subTest(forge=repr(forge)):
                self.assertEqual(self.unknown, self.refusal(forge))

    def test_the_class_of_the_forge_is_compared_by_identity(self):
        # The class of the forge is compared by identity with each adapter
        # class: a class that is none of them is refused, whatever it has in
        # common with one.
        for adapter in self.providers.AVAILABLE:
            with self.subTest(kind=adapter.name):
                kind = type(
                    "Kind",
                    (type,),
                    {"__eq__": lambda cls, other: True, "__hash__": lambda cls, adapter=adapter: hash(adapter)},
                )
                other = kind(
                    adapter.__name__,
                    (),
                    {
                        "name": adapter.name,
                        "text_sets_labels": False,
                        "__module__": adapter.__module__,
                        "__qualname__": adapter.__qualname__,
                    },
                )
                self.assertIsNot(other, adapter)
                self.assertIn(other, self.providers.AVAILABLE)
                self.assertIn(other, frozenset(self.providers.AVAILABLE))
                self.assertEqual(
                    (adapter.__module__, adapter.__qualname__), (other.__module__, other.__qualname__)
                )
                self.assertIs(False, other().text_sets_labels)
                self.assertEqual(self.unknown, self.refusal(other()))

    def test_only_a_plain_no_to_the_label_question_passes(self):
        # The rule reads the answer of the adapter class, so the answer is on
        # the class for the time of the call.
        for cls, forge in self.adapters():
            if cls.text_sets_labels is not False:
                continue
            # With a plain "no", a kind of the list passes and each other
            # kind gets the answer of the list.
            want = None if cls.name in self.kinds else self.off_the_list
            self.assertEqual(want, self.refusal(forge))
            for answer in (True, None, 0, "", "no", mock.Mock()):
                with self.subTest(kind=cls.name, answer=repr(answer)):
                    with mock.patch.object(cls, "text_sets_labels", answer):
                        self.assertEqual(self.label_text, self.refusal(forge))
            self.assertEqual(want, self.refusal(forge))

    def test_the_label_answer_is_read_from_the_adapter_class(self):
        # An object of an adapter class that has an answer of its own on it.
        # The rule reads the answer of the class.
        answers_of_the_classes = set()
        for cls, forge in self.adapters():
            own = cls.text_sets_labels
            answers_of_the_classes.add(own)
            # With a plain "no" of the class, a kind of the list passes and
            # each other kind gets the answer of the list.
            with_a_plain_no = None if cls.name in self.kinds else self.off_the_list
            want = with_a_plain_no if own is False else self.label_text
            for answer in (True, False, None, 0, "", "no"):
                with self.subTest(kind=cls.name, answer_on_the_object=repr(answer)):
                    forge.text_sets_labels = answer
                    self.assertIs(cls, type(forge))
                    self.assertIs(answer, forge.text_sets_labels)
                    self.assertEqual(want, self.refusal(forge))
            # The other direction: the class has the other answer for the
            # time of the call, and the object has the adapter's answer.
            other = own is False
            with self.subTest(kind=cls.name, answer_on_the_class=repr(other)):
                forge.text_sets_labels = own
                with mock.patch.object(cls, "text_sets_labels", other):
                    self.assertEqual(self.label_text if other else with_a_plain_no, self.refusal(forge))
            # The rule reads no attribute of the object: the class has a
            # __getattribute__ that raises for the time of the call.
            def no_read(self, name):
                raise AssertionError(f"the rule read {name!r} of the object")

            with self.subTest(kind=cls.name, reads="none of the object"):
                with mock.patch.object(cls, "__getattribute__", no_read):
                    self.assertEqual(want, self.refusal(forge))
        # The control: the adapters of the image give both answers.
        self.assertEqual({True, False}, answers_of_the_classes)

    def test_nothing_calls_the_rule_yet(self):
        # A count of the call text in these two modules: a comment with that
        # text counts too. The change that makes the gate read the permit adds
        # the first call. It removes this test, and it changes the words "no
        # route calls the rule yet" of each conformance row of the forge rule
        # and of its README cell.
        call = "unattended_write_forge_refusal("
        self.assertEqual(1, inspect.getsource(credential_proxy).count(call))
        self.assertEqual(0, inspect.getsource(vcs_broker).count(call))


class TaskKeysOnTheAuditRecordTest(unittest.TestCase):
    """The task keys on the audit record of each broker route that the profile role reaches (#6674).

    Real fixture credentials through the real gate, end to end over HTTP. Each
    record of a request is read: the one before the decision, where the route
    writes one, and the verdict. This server has no version control and the
    schedule tool is off, so those two routes answer a fault and a refusal;
    ProfileVcsRouteTest and test_schedule_tool.py hold their other answers.
    The Cloud API relay is off too, so a read that passes its checks answers a
    fault; test_credential_proxy_profile_relay.py holds a forwarded read. The
    rule of the findings read refuses each credential of this test;
    test_findings_read_routes.py holds a relayed read. The gate of the
    sa-role-watch reads, of the upgrade-readiness watch's reads, of the
    listing-none watch's read and of the weekday recap helper's events read
    refuses each credential of this test too; test_sa_role_watch_routes.py,
    test_upgrade_readiness_watch_routes.py, test_listing_none_watch_routes.py
    and test_eod_report_routes.py hold an admitted read.
    """

    _restore = staticmethod(ProfileRouteTest._restore)
    set_gate = ProfileRouteTest.set_gate

    # The route's request, and the `tool` its record names.
    ROUTES = {
        "exec": ("POST", "/v1/exec", {"argv": ["kubectl", "get", "pods"]}, "kubectl"),
        "vcs": ("POST", "/v1/vcs/proposal-list", {"repository": "https://github.com/acme/infra"}, "vcs"),
        "mcp": (
            "POST", DOCUMENTATION_RELAY,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "search_documents", "arguments": {"query": "x"}}},
            "mcp",
        ),
        "store": ("PUT", f"{REPORT_STREAM}/latest", {}, "audit-report"),
        "schedule": (
            "POST", credential_proxy.schedule_tool.SCHEDULE_ROUTE,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "schedule", "arguments": {"action": "list"}}},
            "schedule",
        ),
        "relay": (
            "GET",
            f"{credential_proxy.API_RELAY_PREFIX}monitoring.googleapis.com/v3/projects/{TARGET.project}/timeSeries",
            {}, "gcp-api",
        ),
        "findings": ("GET", f"{credential_proxy.FINDINGS_PREFIX}/ranked", {}, "findings"),
        "sa-role-watch": ("GET", credential_proxy.SA_ROLE_WATCH_PLATFORM_AGENT_ROUTE, {}, "sa-role-watch"),
        "upgrade-readiness-watch": (
            "GET", credential_proxy.UPGRADE_READINESS_WATCH_PROJECTS_ROUTE, {}, "upgrade-readiness-watch",
        ),
        "listing-none-watch": ("GET", credential_proxy.LISTING_NONE_WATCH_LISTING_ROUTE, {}, "listing-none-watch"),
        "eod-report": ("GET", credential_proxy.EOD_REPORT_EVENTS_ROUTE, {}, "eod-report"),
    }

    def setUp(self):
        ProfileRouteTest.setUp(self)
        self.addCleanup(
            self._restore, "universe_domain", "universe_domain" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("universe_domain"),
        )
        # Not from the environment of the machine that runs the test: the
        # relay's policy reads it.
        CredentialProxyHandler.universe_domain = credential_proxy.credential_proxy_client.DEFAULT_UNIVERSE_DOMAIN
        self.audits = audit_records(self)

    def send(self, route, token, forged=False):
        """Send the route's request; each audit mapping of the route's tool that it left."""
        method, path, payload, tool = self.ROUTES[route]
        before = len(self.audits.pairs)
        if forged:
            forged_request(self.server.server_port, method, path, token, payload)
        else:
            headers = {"Content-Type": "application/json"}
            if token is not None:
                headers[credential_proxy.TASK_CREDENTIAL_HEADER] = token
            connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
            self.addCleanup(connection.close)
            connection.request(method, path, body=json.dumps(payload).encode("utf-8"), headers=headers)
            connection.getresponse().read()
        audits = [audit for _, audit in self.audits.of(tool, since=before)]
        self.assertEqual({tool}, {audit["tool"] for audit in audits})
        return audits

    def test_a_credential_with_a_builtin_schedule_trigger_gives_the_six_keys(self):
        for route in self.ROUTES:
            with self.subTest(route=route):
                audits = self.send(route, SCHEDULED["token"])
                for audit in audits:
                    self.assertEqual(
                        {
                            "task": "task-1", "jti": _token_jti(SCHEDULED["token"]), "profile": "auditor",
                            "tier": "read", "trigger": "schedule/compliance-audit", "triggerOrigin": "builtin",
                        },
                        task_keys_of(audit),
                    )
                    self.assertTrue(audit["jti"])
                    self.assertEqual("tool_execution_audit", audit["event_type"])
                    self.assertEqual(POD, audit["pod"])

    def test_each_record_of_a_request_has_the_keys(self):
        # The exec route, the MCP relay and the Cloud API relay write one
        # record before the decision and one verdict; each other route writes
        # its one line.
        expected = {
            "exec": ["started", "completed"], "vcs": ["failed"], "mcp": ["started", "failed"], "store": 1,
            "schedule": ["blocked"], "relay": ["started", "failed"], "findings": ["blocked"],
            "sa-role-watch": ["blocked"], "upgrade-readiness-watch": ["blocked"], "listing-none-watch": ["blocked"],
            "eod-report": ["blocked"],
        }
        self.assertEqual(set(self.ROUTES), set(expected))
        for route, statuses in expected.items():
            with self.subTest(route=route):
                audits = self.send(route, SCHEDULED["token"])
                if isinstance(statuses, int):
                    self.assertEqual(statuses, len(audits), audits)
                else:
                    self.assertEqual(statuses, [audit["status"] for audit in audits])
                self.assertEqual(1, len({audit["request_id"] for audit in audits}))

    def test_a_credential_with_no_trigger_gives_no_trigger_key(self):
        for route in self.ROUTES:
            with self.subTest(route=route):
                for audit in self.send(route, VALID["token"]):
                    self.assertEqual(
                        {"task": "task-1", "jti": _token_jti(VALID["token"]), "profile": "auditor", "tier": "read"},
                        task_keys_of(audit),
                    )

    def test_a_profile_caller_with_no_task_credential_gets_the_record_with_no_task_key(self):
        for route in self.ROUTES:
            with self.subTest(route=route):
                audits = self.send(route, None)
                for audit in audits:
                    self.assertEqual({}, task_keys_of(audit))
                    self.assertEqual(POD, audit["pod"])
                self.assertEqual("blocked", audits[-1]["status"])

    def test_the_shell_gets_the_record_with_no_task_key(self):
        # The role table gives the shell neither the MCP relay nor the schedule
        # tool's route, so it leaves no record there.
        CredentialProxyHandler.authenticator = _StubAuthenticator(
            credential_proxy.Principal(workload="system:serviceaccount:ns:agent", uid="u", role=credential_proxy.CALLER_ROLE_SHELL)
        )
        for route in ("exec", "vcs", "store", "relay"):
            with self.subTest(route=route):
                for audit in self.send(route, None):
                    self.assertEqual({}, task_keys_of(audit))
                    self.assertNotIn("pod", audit)

    def test_the_task_keys_never_come_from_the_request(self):
        for route in self.ROUTES:
            with self.subTest(route=route):
                audits = self.send(route, SCHEDULED["token"], forged=True)
                for audit in audits:
                    self.assertEqual(expected_task_keys(SCHEDULED), task_keys_of(audit))
                    self.assertNotIn("forged", json.dumps(task_keys_of(audit)).lower())
        with self.subTest("a caller with no task credential"):
            for route in self.ROUTES:
                for audit in self.send(route, None, forged=True):
                    self.assertEqual({}, task_keys_of(audit))

    def test_a_claims_only_credential_gives_no_task_key(self):
        # The gate admits it as no task (ClaimsOnlyCredentialTest), so the
        # record is the one of a caller with no credential.
        for route in self.ROUTES:
            with self.subTest(route=route):
                audits = self.send(route, CLAIMS_ONLY["token"])
                for audit in audits:
                    self.assertEqual({}, task_keys_of(audit))
                    self.assertNotIn("jti", audit["principal"])

    def test_a_credential_that_fails_its_checks_leaves_no_record_with_a_task_key(self):
        # The broker refuses such a request before the route. What it leaves is
        # the refusal line, which has no mapping; no line has a task key, and
        # nothing of the request or of the token is in a line.
        other_pod = dataclasses.replace(self.principal, pod="auditor-read-zzzzz")
        for name, case, principal in (
            ("a bad signature", TAMPERED, self.principal),
            ("signed by an untrusted key", UNTRUSTED, self.principal),
            ("expired", EXPIRED, self.principal),
            ("bound to another pod", SCHEDULED, other_pod),
        ):
            self.now = case["now"]
            CredentialProxyHandler.authenticator = _StubAuthenticator(principal)
            for route, (method, path, payload, _) in self.ROUTES.items():
                with self.subTest(name, route=route):
                    del self.records[:]
                    status, body = request_until_the_close(
                        self.server.server_port, method, path, case["token"], {**payload, **FORGED_BODY_KEYS},
                    )
                    self.assertEqual(403, status, body)
                    self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, json.loads(body).get("rule"), body)
                    refusals = [record for record in self.records if record.startswith("refused a task credential ")]
                    self.assertEqual(1, len(refusals), self.records)
                    # Each line of ProfileRouteTest's capture ends with its mapping: none has one.
                    self.assertTrue(all(record.endswith(" {}") for record in self.records), self.records)
                    text = "\n".join(self.records)
                    for key in AUDIT_TASK_KEYS:
                        self.assertNotIn(f'"{key}"', text)
                    self.assertNotIn("forged", text.lower())
                    self.assertNotIn(case["token"], text)
        self.assertEqual([], self.audits.pairs)
        self.assertEqual([], self.executor.calls)


class RoutePolicyRefusalRecordTest(unittest.TestCase):
    """The audit record of a request that the route list of a verified credential refuses (#6674).

    A report credential, a repository-read credential, an audit-report-read
    credential and a credential with a namespace target, each through the
    real gate over HTTP, on a route that its list does not hold. The refusal line carries the tool-execution audit
    mapping: the tool `route-policy`, blocked, the rule of the list, and the
    task keys of the credential.
    """

    _restore = staticmethod(ProfileRouteTest._restore)
    set_gate = ProfileRouteTest.set_gate
    retarget = NamespaceCredentialTest.retarget

    # The credential kind: the class whose setUp admits it, its fixture, the
    # rule of its route list, and the task keys that its record holds.
    KINDS = {
        "report": (
            ReportCredentialTest, REPORT, credential_proxy.RULE_REPORT_CREDENTIAL_ROUTE,
            {"task", "jti", "profile", "tier", "trigger", "triggerOrigin"},
        ),
        "repository-read": (
            RepoReadCredentialTest, REPO_READ, credential_proxy.RULE_REPO_READ_CREDENTIAL_ROUTE,
            {"task", "jti", "profile", "tier"},
        ),
        "audit-report-read": (
            AuditReportReadCredentialTest, AUDIT_REPORT_READ, credential_proxy.RULE_AUDIT_REPORT_READ_CREDENTIAL_ROUTE,
            {"task", "jti", "profile", "tier"},
        ),
        "namespace": (
            NamespaceCredentialTest, VALID, credential_proxy.RULE_NAMESPACE_CREDENTIAL_ROUTE,
            {"task", "jti", "profile", "tier"},
        ),
    }
    # A route that none of the four lists holds, with text of the caller in its query.
    REFUSED_REQUEST = ("POST", "/v1/exec?task=forged-task", {"argv": ["kubectl", "get", "pods"]})

    def start(self, kind):
        """Start the server that admits ``kind``'s credential; its fixture, its rule and its key names."""
        admits, case, rule, keys = self.KINDS[kind]
        admits.setUp(self)
        self.audits = audit_records(self)
        return case, rule, keys

    def assert_one_record(self, kind):
        case, rule, keys = self.start(kind)
        method, path, payload = self.REFUSED_REQUEST
        status = forged_request(self.server.server_port, method, path, case["token"], payload)
        self.assertEqual(403, status)
        audits = [audit for _, audit in self.audits.pairs]
        self.assertEqual(1, len(audits), self.audits.pairs)
        audit = audits[0]
        self.assertEqual(
            ("route-policy", "other", "blocked", rule),
            (audit["tool"], audit["subcommand"], audit["status"], audit.get("rule")),
        )
        self.assertTrue(audit["request_id"])
        # The keys of the verified credential, and nothing of the request.
        self.assertEqual(keys, set(task_keys_of(audit)))
        self.assertEqual(expected_task_keys(case), task_keys_of(audit))
        self.assertNotIn("forged", json.dumps(audit).lower())
        self.assertEqual([], self.executor.calls)
        # The record is on the refusal line: one line, with the method and the path.
        lines = [record for record in self.records if '"route-policy"' in record]
        self.assertEqual(1, len(lines), self.records)
        self.assertIn(f"method={method} path={path} ", lines[0])
        self.assertNotIn(case["token"], "\n".join(self.records))

    def test_a_report_credential_outside_its_routes_leaves_one_record(self):
        self.assert_one_record("report")

    def test_a_repository_read_credential_outside_its_routes_leaves_one_record(self):
        self.assert_one_record("repository-read")

    def test_an_audit_report_read_credential_outside_its_routes_leaves_one_record(self):
        self.assert_one_record("audit-report-read")

    def test_a_credential_with_a_namespace_target_outside_its_route_leaves_one_record(self):
        self.assert_one_record("namespace")

    def test_a_request_that_the_list_holds_leaves_no_such_record(self):
        # The route writes its own record; the list refused nothing.
        requests = {
            "report": ("GET", "/v1/audit-reports"),
            "repository-read": ("POST", "/v1/vcs/proposal-list"),
            "audit-report-read": ("GET", "/v1/audit-reports"),
            "namespace": ("POST", DOCUMENTATION_RELAY),
        }
        for kind, (method, path) in requests.items():
            with self.subTest(kind):
                case, rule, _ = self.start(kind)
                _, body = ReportCredentialTest.request(self, method, path, token=case["token"])
                self.assertNotEqual(rule, body.get("rule"), body)
                self.assertEqual([], [audit for _, audit in self.audits.pairs if audit["tool"] == "route-policy"])

    def test_a_caller_with_no_task_credential_leaves_no_such_record(self):
        # No credential, no list: the request goes on to its route.
        self.start("report")
        ReportCredentialTest.request(self, "POST", "/v1/exec", token=None)
        self.assertEqual([], [audit for _, audit in self.audits.pairs if audit["tool"] == "route-policy"])


# The read window of a stalled request in RequestBodyThatDoesNotArriveTest, and
# the far backstop of its waits. The window holds the whole request, so it is
# longer than a loaded runner needs to read a head that is already in the socket.
STALL_WINDOW_SECONDS = 2.0
STALL_BACKSTOP_SECONDS = 60
STALL_POLL_SECONDS = 0.05
ANNOUNCED_BODY_BYTES = 1000
STALLED_LINE = "request stalled before its response "


class RequestBodyThatDoesNotArriveTest(unittest.TestCase):
    """A request of a profile task whose body stalls, or whose connection resets (#6674).

    The MCP relay writes the verdict record of the request, and the line that
    says that a request stalled names the task of the caller as its last word.
    """

    _restore = staticmethod(ProfileRouteTest._restore)
    set_gate = ProfileRouteTest.set_gate

    # The routes that read a body under the read window of the request.
    ROUTES = {
        "exec": "/v1/exec",
        "schedule": credential_proxy.schedule_tool.SCHEDULE_ROUTE,
        "mcp": DOCUMENTATION_RELAY,
    }

    def setUp(self):
        ProfileRouteTest.setUp(self)
        self.audits = audit_records(self)

    def short_window(self):
        """Give each request from now on the short read window."""
        window = mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", STALL_WINDOW_SECONDS)
        window.start()
        self.addCleanup(window.stop)

    def head(self, path, token):
        """The request line and the headers of a POST that announces a body, with no end of the head."""
        lines = [
            f"POST {path} HTTP/1.1", "Host: 127.0.0.1", "Content-Type: application/json",
            f"Content-Length: {ANNOUNCED_BODY_BYTES}",
        ]
        if token is not None:
            lines.append(f"{credential_proxy.TASK_CREDENTIAL_HEADER}: {token}")
        return ("\r\n".join(lines) + "\r\n").encode("ascii")

    def connect(self):
        peer = socket.create_connection(("127.0.0.1", self.server.server_port), timeout=STALL_BACKSTOP_SECONDS)
        self.addCleanup(peer.close)
        return peer

    def send_part(self, path, token):
        """Send the head of a POST that announces a body, and the first bytes of that body; the open socket."""
        peer = self.connect()
        peer.sendall(self.head(path, token) + b'\r\n{"jsonrpc": ')
        return peer

    def wait_for(self, found, what):
        deadline = time.monotonic() + STALL_BACKSTOP_SECONDS
        while not found():
            if time.monotonic() > deadline:
                self.fail(f"{what} did not arrive: {self.records}")
            time.sleep(STALL_POLL_SECONDS)
        return found()

    def stalled(self):
        return [record for record in self.records if record.startswith(STALLED_LINE)]

    def the_stalled_line(self, send):
        """The one line that says that a request stalled, after ``send`` sent a part of a request."""
        self.short_window()
        del self.records[:]
        send()
        lines = self.wait_for(self.stalled, "the stalled line")
        self.assertEqual(1, len(lines), self.records)
        return lines[0]

    def mcp_audits(self):
        return [audit for _, audit in self.audits.pairs if audit["tool"] == "mcp"]

    def test_the_stalled_line_names_the_task_of_the_caller(self):
        task = SCHEDULED["claims"]["task"]
        for route, path in self.ROUTES.items():
            with self.subTest(route=route):
                line = self.the_stalled_line(lambda: self.send_part(path, SCHEDULED["token"]))
                # A log line alone: its last word is the task, and it has no mapping.
                self.assertTrue(line.endswith(f" type=TimeoutError task={task} {{}}"), line)
                self.assertNotIn(SCHEDULED["token"], "\n".join(self.records))

    def test_the_stalled_line_of_a_caller_with_no_task_has_no_task(self):
        for route, path in self.ROUTES.items():
            with self.subTest(route=route):
                line = self.the_stalled_line(lambda: self.send_part(path, None))
                self.assertNotIn("task=", line)
                self.assertTrue(line.endswith(" type=TimeoutError {}"), line)

    def test_text_of_the_request_line_is_not_the_last_word_of_the_line(self):
        # The request line is the caller's text. The task that the broker
        # verified is the last word, and a caller with no task has none there.
        path = f"{DOCUMENTATION_RELAY}?task=task-9"
        line = self.the_stalled_line(lambda: self.send_part(path, None))
        self.assertIn(f"requestline=POST {path} HTTP/1.1 ", line)
        self.assertTrue(line.endswith(" type=TimeoutError {}"), line)
        line = self.the_stalled_line(lambda: self.send_part(path, SCHEDULED["token"]))
        self.assertTrue(line.endswith(f" type=TimeoutError task={SCHEDULED['claims']['task']} {{}}"), line)

    def test_a_request_that_stalls_inside_its_head_has_no_task(self):
        # The broker reads the task credential after the head is whole.
        line = self.the_stalled_line(lambda: self.connect().sendall(self.head("/v1/exec", SCHEDULED["token"])))
        self.assertNotIn("task=", line)

    def test_a_later_request_of_the_connection_has_no_task_of_an_earlier_one(self):
        # One write holds the whole first request, with the task credential,
        # and the head of a second request with none, so no idle wait is
        # between the two. The second request stalls inside its head.
        body = json.dumps({"argv": ["kubectl", "get", "pods"]}).encode("utf-8")
        first = "\r\n".join([
            "POST /v1/exec HTTP/1.1", "Host: 127.0.0.1", "Content-Type: application/json",
            f"Content-Length: {len(body)}", f"{credential_proxy.TASK_CREDENTIAL_HEADER}: {SCHEDULED['token']}",
        ]).encode("ascii") + b"\r\n\r\n" + body
        before = len(self.audits.pairs)
        line = self.the_stalled_line(lambda: self.connect().sendall(first + self.head("/v1/exec", None)))
        # The broker served the first request for the task, on the same connection.
        served = [audit for _, audit in self.audits.pairs[before:] if task_keys_of(audit)]
        self.assertTrue(served, self.audits.pairs)
        self.assertEqual(expected_task_keys(SCHEDULED), task_keys_of(served[0]))
        self.assertNotIn("task=", line)
        self.assertTrue(line.endswith(" type=TimeoutError {}"), line)

    def test_the_mcp_relay_writes_its_verdict_record_when_the_body_stalls(self):
        # The stalled line follows the route's last record, so each record of
        # the request is in the log when the line is.
        for name, token, keys in (
            ("a task", SCHEDULED["token"], expected_task_keys(SCHEDULED)),
            ("no task credential", None, {}),
        ):
            with self.subTest(name):
                before = len(self.audits.pairs)
                self.the_stalled_line(lambda: self.send_part(DOCUMENTATION_RELAY, token))
                audits = [audit for _, audit in self.audits.pairs[before:] if audit["tool"] == "mcp"]
                self.assertEqual(["started", "abandoned"], [audit["status"] for audit in audits], self.audits.pairs)
                self.assertEqual(1, len({audit["request_id"] for audit in audits}))
                for audit in audits:
                    self.assertEqual(keys, task_keys_of(audit))

    def test_the_mcp_relay_writes_its_verdict_record_when_the_peer_resets(self):
        # The default read window: it does not end inside this test.
        peer = self.send_part(DOCUMENTATION_RELAY, SCHEDULED["token"])
        self.wait_for(self.mcp_audits, "the started record")
        # The peer resets the connection.
        peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        peer.close()
        audits = self.wait_for(lambda: self.mcp_audits()[1:], "the verdict record")
        self.assertEqual(["abandoned"], [audit["status"] for audit in audits], self.audits.pairs)
        self.assertEqual(expected_task_keys(SCHEDULED), task_keys_of(audits[0]))


UNATTENDED = CASES["the unattended permit, a builtin schedule trigger with a stream"]
UNATTENDED_REPORT = CASES["the unattended permit on a report credential"]


class UnattendedPermitIsInertTest(unittest.TestCase):
    """vcs:unattended-write, which the verifiers know before the broker's gate reads it.

    Until the gate reads the permit (docs/designs/unattended-write-permit.md,
    row 6), a credential that carries it reaches what the same credential
    reaches without it: no version-control write, and for a report credential
    the audit-report routes alone.
    """

    _restore = staticmethod(ProfileRouteTest._restore)
    set_gate = ProfileRouteTest.set_gate
    request = ReportCredentialTest.request
    assert_report_refused = ReportCredentialTest.assert_report_refused

    def setUp(self):
        ProfileRouteTest.setUp(self)

    def admit(self, case, tier):
        self.identities = {PROFILE_SA: task_credential.ProfileIdentity("auditor", tier)}
        self.set_gate()
        return CredentialProxyHandler.profile_gate.admit(self.principal, case["token"])

    def test_the_permit_alone_opens_no_gated_write(self):
        unattended = self.admit(UNATTENDED, "read")
        self.assertEqual(frozenset({task_credential.PERMIT_VCS_UNATTENDED_WRITE}), unattended.task.permits)
        confirmed = self.admit(PERMIT, "read")
        for verb in sorted(credential_proxy.PROFILE_PERMIT_GATED_VCS_VERBS):
            with self.subTest(verb=verb):
                self.assertIsNotNone(credential_proxy.profile_vcs_refusal(unattended, verb))
                self.assertIsNone(credential_proxy.profile_vcs_refusal(confirmed, verb))

    def test_a_report_credential_with_the_permit_reaches_the_report_routes_alone(self):
        principal = self.admit(UNATTENDED_REPORT, "unattended")
        self.assertTrue(principal.task.report_only)
        self.assertEqual(frozenset({task_credential.PERMIT_VCS_UNATTENDED_WRITE}), principal.task.permits)

        def verdict(case, method, path):
            status, body = self.request(method, path, token=case["token"])
            return status, body.get("rule"), body.get("code")

        gated = [f"/v1/vcs/{verb}" for verb in sorted(credential_proxy.PROFILE_PERMIT_GATED_VCS_VERBS)]
        for path in broker_route_paths() + gated:
            for method in ("GET", "POST"):
                with self.subTest(method=method, path=path):
                    # The same answer as the report credential with no permit.
                    got = verdict(UNATTENDED_REPORT, method, path)
                    self.assertEqual(verdict(REPORT, method, path), got)
                    if not credential_proxy.report_credential_permits(method, path):
                        self.assertEqual(403, got[0])
        for path in gated:
            with self.subTest(path=path):
                self.assert_report_refused(*self.request("POST", path, token=UNATTENDED_REPORT["token"]))
        self.assertEqual([], self.executor.calls)


def schedule_trigger(name, stream=None):
    """A built-in schedule's trigger; the stream is the schedule's name unless given."""
    schedule = name.partition("/")[2]
    return task_credential.TaskTrigger(
        name=name, origin=task_credential.TRIGGER_ORIGIN_BUILTIN, stream=schedule if stream is None else stream
    )


class UnattendedWritePinnedBaseRefusalTest(unittest.TestCase):
    """The pinned base rule of the unattended write permit (unattended-write-permit.md, row 16).

    One function on the target of a ``proposal-create`` and the base that the
    install pins for its repository. No gate calls it yet.
    """

    refusal = staticmethod(credential_proxy.unattended_write_pinned_base_refusal)
    no_pin = credential_proxy.UNATTENDED_WRITE_NO_PINNED_BASE_REFUSAL
    not_base = credential_proxy.UNATTENDED_WRITE_TARGET_NOT_BASE_REFUSAL

    # Each target that names the pin `main`, and each that does not.
    THE_BASE = ("main", "refs/heads/main", " main ", "refs/heads/main\n")
    NOT_THE_BASE = (
        "Main",
        "MAIN",
        "heads/main",
        "refs/heads/refs/heads/main",
        "refs/heads/Main",
        "origin/main",
        "refs/remotes/origin/main",
        "refs/remotes/upstream/main",
        "main2",
        "mai",
        "main/x",
        "main/",
        "main.git",
        "release-1.2",
        "platform-agent/schedule/fleet-audit/x",
    )
    NO_BRANCH_NAME = (None, "", " ", 0, 1, True, b"main", ["main"], {"name": "main"}, "-main", "main..x", "main@{1}", "main.lock", "HEAD", "ma in", "a" * 201)

    @staticmethod
    def confirmed(target, pin):
        """What the confirmed path answers for the same target and pin (VcsBroker._refuse_off_base)."""
        broker = mock.Mock(spec=vcs_broker.VcsBroker)
        broker._pinned_base.return_value = pin
        return vcs_broker.VcsBroker._refuse_off_base(broker, mock.Mock(), "acme/infra", target)

    def test_the_two_reasons_are_two_texts(self):
        self.assertNotEqual(self.no_pin, self.not_base)

    def test_the_pinned_base_passes(self):
        for target in self.THE_BASE:
            with self.subTest(target=target):
                self.assertIsNone(self.refusal(target, "main"))
        # A pin with a slash, as it is stored.
        self.assertIsNone(self.refusal("release/1.2", "release/1.2"))
        self.assertIsNone(self.refusal("refs/heads/release/1.2", "release/1.2"))

    def test_a_target_that_is_another_branch_is_refused(self):
        for target in self.NOT_THE_BASE:
            with self.subTest(target=target):
                self.assertEqual(self.not_base, self.refusal(target, "main"))

    def test_a_request_with_no_target_or_no_branch_name_is_refused(self):
        # The row does not name this case. A target that is absent or that is
        # no branch name is not the pinned base.
        for target in self.NO_BRANCH_NAME:
            with self.subTest(target=repr(target)):
                self.assertEqual(self.not_base, self.refusal(target, "main"))

    def test_where_none_is_pinned_each_target_is_refused(self):
        for pin in (None, "", 0, False, True, b"main", ["main"], ("main",), {"main": "main"}, object()):
            for target in (*self.THE_BASE, *self.NOT_THE_BASE, *self.NO_BRANCH_NAME):
                with self.subTest(pin=repr(pin), target=repr(target)):
                    self.assertEqual(self.no_pin, self.refusal(target, pin))

    def test_the_pin_is_compared_as_it_is_given(self):
        # The rule does not hold the pin to a form: parse_pinned_bases does,
        # at boot. A pin with white space or with refs/heads/ in front is
        # compared as it is, so the branch that it would mean does not pass.
        for pin in (" ", " main", "main ", "refs/heads/main"):
            for target in (pin, pin.strip(), "main", "refs/heads/main"):
                with self.subTest(pin=pin, target=target):
                    self.assertEqual(self.not_base, self.refusal(target, pin))
        # So the form of the pin is the caller's to hold. A pin in a spelling
        # that the broker never stores has a target that passes, here and on
        # the confirmed path.
        self.assertIsNone(self.refusal("refs/heads/refs/heads/main", "refs/heads/main"))
        self.assertEqual("refs/heads/main", self.confirmed("refs/heads/refs/heads/main", "refs/heads/main"))
        for unstored in ("refs/heads/main", "refs/heads/refs/heads/main", "heads/main", "HEAD", "-main", " ", ""):
            with self.subTest(unstored=unstored):
                raw = json.dumps([{"repository": "https://github.com/acme/infra", "branch": unstored}])
                try:
                    stored = credential_proxy.parse_pinned_bases(raw)
                except RuntimeError:
                    continue
                self.assertNotIn(unstored, stored.values())

    def test_the_compare_is_the_one_of_the_confirmed_path(self):
        # Two copies of one compare can drift. With a pin, this rule admits a
        # target exactly where the confirmed path admits it.
        for pin in ("main", "release/1.2", "Main"):
            for target in (*self.THE_BASE, *self.NOT_THE_BASE, *self.NO_BRANCH_NAME, pin, f"refs/heads/{pin}"):
                with self.subTest(pin=pin, target=repr(target)):
                    try:
                        admitted = self.confirmed(target, pin) == pin
                    except credential_proxy.providers.WorkspaceError:
                        admitted = False
                    self.assertEqual(admitted, self.refusal(target, pin) is None)
        # With no pin the two differ, by the row: the confirmed path holds the
        # target to no branch, and this rule refuses.
        self.assertIsNone(self.confirmed("anything", None))
        self.assertEqual(self.no_pin, self.refusal("anything", None))

    def test_the_rule_reads_the_target_and_the_pin_alone(self):
        self.assertEqual(["target", "pinned_base"], list(inspect.signature(self.refusal).parameters))

    def test_nothing_calls_the_rule_yet(self):
        # A count of the call text in these two modules: a comment with that
        # text counts too. The change that makes the gate read the permit adds
        # the first call. It removes this test, and it changes the sentence "no
        # request reaches the function" of the conformance row and the words
        # "no route calls the rule yet" of its README cell.
        call = "unattended_write_pinned_base_refusal("
        self.assertEqual(1, inspect.getsource(credential_proxy).count(call))
        self.assertEqual(0, inspect.getsource(vcs_broker).count(call))


class UnattendedWriteCanaryRefusalTest(unittest.TestCase):
    """The canary rule of the unattended write permit (unattended-write-permit.md, row 10).

    One function on the trigger of a task credential. No gate calls it yet.
    """

    refusal = staticmethod(credential_proxy.unattended_write_canary_refusal)
    _restore = staticmethod(ProfileRouteTest._restore)
    set_gate = ProfileRouteTest.set_gate

    def test_the_broker_spells_the_names_of_the_operator_and_the_verifier(self):
        import declared_intent_search

        suffix = credential_proxy.UNATTENDED_WRITE_CANARY_SUFFIX
        self.assertEqual(declared_intent_search.CANARY_STREAM_SUFFIX, suffix)
        go = (FIXTURES.parents[3] / "k8s-operator" / "internal" / "controller" / "platformagent_builtin_schedules.go").read_text()
        self.assertIn(f'const builtinCanarySuffix = "{suffix}"', go)
        self.assertEqual(task_credential.MAX_LABEL, credential_proxy.UNATTENDED_WRITE_SCHEDULE_NAME_MAX)

    def test_a_schedule_whose_name_ends_in_the_suffix_is_refused(self):
        for name in ("schedule/fleet-audit-canary", "schedule/x-canary", "schedule/canary-canary", "schedule/a-canary-canary"):
            for stream in (None, ""):
                with self.subTest(name=name, stream=stream):
                    self.assertEqual(
                        credential_proxy.UNATTENDED_WRITE_CANARY_REFUSAL, self.refusal(schedule_trigger(name, stream))
                    )

    def test_a_stream_that_is_not_the_schedule_name_is_refused(self):
        # The verifier holds a stream that is there equal to the name. A
        # trigger where the two differ names no one schedule, so it is refused
        # whether the suffix is on the stream, on the name or on neither.
        cases = (
            ("schedule/fleet-audit", "fleet-audit-canary"),
            ("schedule/fleet-audit", "fleet-audit-CANARY"),
            ("schedule/fleet-audit", "fleet-audit-canary "),
            ("schedule/fleet-audit", "fleet-audit "),
            ("schedule/fleet-audit", "other"),
            ("schedule/fleet-audit-canary", "fleet-audit"),
        )
        for name, stream in cases:
            with self.subTest(name=name, stream=stream):
                self.assertEqual(
                    credential_proxy.UNATTENDED_WRITE_NO_SCHEDULE_REFUSAL, self.refusal(schedule_trigger(name, stream))
                )

    def test_a_schedule_that_is_no_canary_passes(self):
        names = (
            "schedule/fleet-audit",
            "schedule/canary",
            "schedule/canary-audit",
            "schedule/fleet-canary-audit",
            "schedule/fleet-audit-canary2",
            "schedule/fleet-audit-canaryx",
            "schedule/fleet-auditcanary",
            "schedule/" + "a" * task_credential.MAX_LABEL,
        )
        for name in names:
            for stream in (None, ""):
                with self.subTest(name=name, stream=stream):
                    self.assertIsNone(self.refusal(schedule_trigger(name, stream)))

    def test_a_trigger_with_no_schedule_name_to_read_is_refused(self):
        builtin = task_credential.TRIGGER_ORIGIN_BUILTIN
        triggers = {
            "no trigger": None,
            "not a trigger": object(),
            "a bare source": task_credential.TaskTrigger(name="collector", origin=builtin),
            "the schedule source alone": task_credential.TaskTrigger(name="schedule", origin=builtin),
            "an empty schedule name": task_credential.TaskTrigger(name="schedule/", origin=builtin),
            "another source": task_credential.TaskTrigger(name="collector/fleet-audit", origin=builtin),
            "the source in capitals": task_credential.TaskTrigger(name="Schedule/fleet-audit", origin=builtin),
            "a name in capitals": task_credential.TaskTrigger(name="schedule/Fleet-Audit-CANARY", origin=builtin),
            "a name with a slash": task_credential.TaskTrigger(name="schedule/a/b", origin=builtin),
            "a name with a space after it": task_credential.TaskTrigger(name="schedule/fleet-audit-canary ", origin=builtin),
            "a name with a line end after it": task_credential.TaskTrigger(name="schedule/fleet-audit-canary\n", origin=builtin),
            "a name that ends in a hyphen": task_credential.TaskTrigger(name="schedule/fleet-audit-", origin=builtin),
            "a name longer than a label": task_credential.TaskTrigger(
                name="schedule/" + "a" * (task_credential.MAX_LABEL + 1), origin=builtin
            ),
            "a name that is no text": task_credential.TaskTrigger(name=b"schedule/fleet-audit", origin=builtin),
            "a stream that is no text": task_credential.TaskTrigger(name="schedule/fleet-audit", origin=builtin, stream=None),
        }
        for label, trigger in triggers.items():
            with self.subTest(trigger=label):
                self.assertEqual(credential_proxy.UNATTENDED_WRITE_NO_SCHEDULE_REFUSAL, self.refusal(trigger))

    def test_the_trigger_of_a_verified_credential_is_read_as_the_verifier_made_it(self):
        ProfileRouteTest.setUp(self)
        self.identities = {PROFILE_SA: task_credential.ProfileIdentity("auditor", "read")}
        self.set_gate()
        trigger = CredentialProxyHandler.profile_gate.admit(self.principal, UNATTENDED["token"]).task.trigger
        self.assertFalse(trigger.stream.endswith(credential_proxy.UNATTENDED_WRITE_CANARY_SUFFIX))
        self.assertIsNone(self.refusal(trigger))
        canary = dataclasses.replace(
            trigger,
            name=trigger.name + credential_proxy.UNATTENDED_WRITE_CANARY_SUFFIX,
            stream=trigger.stream + credential_proxy.UNATTENDED_WRITE_CANARY_SUFFIX,
        )
        self.assertEqual(credential_proxy.UNATTENDED_WRITE_CANARY_REFUSAL, self.refusal(canary))


class FindingsQueueWriteCanaryRefusalTest(unittest.TestCase):
    """The suffix rule of the findings queue (platform-as-profile-state-homes.md, "What holds a shadow run").

    One function on the trigger of a task credential. No route calls it yet.
    """

    refusal = staticmethod(credential_proxy.findings_queue_write_canary_refusal)
    _restore = staticmethod(ProfileRouteTest._restore)
    set_gate = ProfileRouteTest.set_gate

    CANARY_NAMES = ("schedule/fleet-audit-canary", "schedule/x-canary", "schedule/canary-canary", "schedule/a-canary-canary")
    PLAIN_NAMES = (
        "schedule/fleet-audit",
        "schedule/canary",
        "schedule/canary-audit",
        "schedule/fleet-canary-audit",
        "schedule/fleet-audit-canary2",
        "schedule/fleet-audit-canaryx",
        "schedule/fleet-auditcanary",
        "schedule/" + "a" * task_credential.MAX_LABEL,
    )
    # A stream that is there and is not the name after schedule/.
    TWO_NAMES = (
        ("schedule/fleet-audit", "fleet-audit-canary"),
        ("schedule/fleet-audit", "fleet-audit-CANARY"),
        ("schedule/fleet-audit", "fleet-audit-canary "),
        ("schedule/fleet-audit", "fleet-audit "),
        ("schedule/fleet-audit", "other"),
        ("schedule/fleet-audit-canary", "fleet-audit"),
    )

    @staticmethod
    def no_one_stream():
        builtin = task_credential.TRIGGER_ORIGIN_BUILTIN
        return {
            "no trigger": None,
            "not a trigger": object(),
            "a bare source": task_credential.TaskTrigger(name="collector", origin=builtin),
            "the schedule source alone": task_credential.TaskTrigger(name="schedule", origin=builtin),
            "an empty name after the source": task_credential.TaskTrigger(name="schedule/", origin=builtin),
            "another source": task_credential.TaskTrigger(name="collector/fleet-audit", origin=builtin),
            "the source in capitals": task_credential.TaskTrigger(name="Schedule/fleet-audit", origin=builtin),
            "a name in capitals": task_credential.TaskTrigger(name="schedule/Fleet-Audit-CANARY", origin=builtin),
            "a name with a slash": task_credential.TaskTrigger(name="schedule/a/b", origin=builtin),
            "a name with a space after it": task_credential.TaskTrigger(name="schedule/fleet-audit-canary ", origin=builtin),
            "a name with a line end after it": task_credential.TaskTrigger(name="schedule/fleet-audit-canary\n", origin=builtin),
            "a name that ends in a hyphen": task_credential.TaskTrigger(name="schedule/fleet-audit-", origin=builtin),
            "a name longer than a label": task_credential.TaskTrigger(
                name="schedule/" + "a" * (task_credential.MAX_LABEL + 1), origin=builtin
            ),
            "a name that is no text": task_credential.TaskTrigger(name=b"schedule/fleet-audit", origin=builtin),
            "a stream that is no text": task_credential.TaskTrigger(name="schedule/fleet-audit", origin=builtin, stream=None),
        }

    def test_a_stream_that_ends_in_the_suffix_is_refused(self):
        for name in self.CANARY_NAMES:
            with self.subTest(name=name):
                self.assertEqual(credential_proxy.FINDINGS_QUEUE_WRITE_CANARY_REFUSAL, self.refusal(schedule_trigger(name)))

    def test_a_stream_that_is_no_canarys_passes(self):
        for name in self.PLAIN_NAMES:
            with self.subTest(name=name):
                self.assertIsNone(self.refusal(schedule_trigger(name)))

    def test_an_empty_stream_leaves_the_name_to_the_suffix_test(self):
        # A trigger that binds no stream names one schedule all the same. What
        # an empty stream means for a queue write is the write route's question.
        for name in self.CANARY_NAMES:
            with self.subTest(name=name):
                self.assertEqual(credential_proxy.FINDINGS_QUEUE_WRITE_CANARY_REFUSAL, self.refusal(schedule_trigger(name, "")))
        for name in self.PLAIN_NAMES:
            with self.subTest(name=name):
                self.assertIsNone(self.refusal(schedule_trigger(name, "")))

    def test_a_stream_that_is_not_the_name_after_the_source_is_refused(self):
        # Such a trigger names no one stream, so it is refused whether the
        # suffix is on the stream, on the name or on neither.
        for name, stream in self.TWO_NAMES:
            with self.subTest(name=name, stream=stream):
                self.assertEqual(
                    credential_proxy.FINDINGS_QUEUE_WRITE_NO_STREAM_REFUSAL, self.refusal(schedule_trigger(name, stream))
                )

    def test_a_trigger_with_no_one_stream_to_read_is_refused(self):
        for label, trigger in self.no_one_stream().items():
            with self.subTest(trigger=label):
                self.assertEqual(credential_proxy.FINDINGS_QUEUE_WRITE_NO_STREAM_REFUSAL, self.refusal(trigger))

    def test_none_is_no_admit_the_origin_is_the_routes_to_check(self):
        # The rule reads the name and the stream. A trigger of an origin that
        # no write route admits passes it, so a caller owes the other checks.
        for origin in ("", "user", None):
            with self.subTest(origin=origin):
                trigger = task_credential.TaskTrigger(name="schedule/fleet-audit", origin=origin, stream="fleet-audit")
                self.assertIsNone(self.refusal(trigger))

    def test_the_rule_answers_as_the_canary_rule_of_the_unattended_write_permit(self):
        # The read of the trigger is a second copy of the one in
        # unattended_write_canary_refusal. The two texts differ, so this
        # compares the class of the answer.
        classes = {
            None: "passes",
            credential_proxy.FINDINGS_QUEUE_WRITE_NO_STREAM_REFUSAL: "names no one schedule",
            credential_proxy.UNATTENDED_WRITE_NO_SCHEDULE_REFUSAL: "names no one schedule",
            credential_proxy.FINDINGS_QUEUE_WRITE_CANARY_REFUSAL: "a canary",
            credential_proxy.UNATTENDED_WRITE_CANARY_REFUSAL: "a canary",
        }
        triggers = dict(self.no_one_stream())
        for name in self.CANARY_NAMES + self.PLAIN_NAMES:
            triggers[name] = schedule_trigger(name)
            triggers[name + ", no stream"] = schedule_trigger(name, "")
        for name, stream in self.TWO_NAMES:
            triggers[f"{name}, stream {stream!r}"] = schedule_trigger(name, stream)
        seen = set()
        for label, trigger in triggers.items():
            with self.subTest(trigger=label):
                ours = classes[self.refusal(trigger)]
                self.assertEqual(classes[credential_proxy.unattended_write_canary_refusal(trigger)], ours)
                seen.add(ours)
        self.assertEqual({"passes", "names no one schedule", "a canary"}, seen)

    def test_the_trigger_of_a_verified_credential_is_read_as_the_verifier_made_it(self):
        ProfileRouteTest.setUp(self)
        self.identities = {PROFILE_SA: task_credential.ProfileIdentity("auditor", "read")}
        self.set_gate()
        trigger = CredentialProxyHandler.profile_gate.admit(self.principal, UNATTENDED["token"]).task.trigger
        self.assertFalse(trigger.stream.endswith(credential_proxy.UNATTENDED_WRITE_CANARY_SUFFIX))
        self.assertIsNone(self.refusal(trigger))
        canary = dataclasses.replace(
            trigger,
            name=trigger.name + credential_proxy.UNATTENDED_WRITE_CANARY_SUFFIX,
            stream=trigger.stream + credential_proxy.UNATTENDED_WRITE_CANARY_SUFFIX,
        )
        self.assertEqual(credential_proxy.FINDINGS_QUEUE_WRITE_CANARY_REFUSAL, self.refusal(canary))


class ClaimsOnlyCredentialTest(unittest.TestCase):
    """A claims-only credential (#5624): bound like any other, then no task.

    No target, a requester and interactive, nothing else. The dispatcher
    mints it for a top-level turn that names no cluster; the broker grants
    it nothing: no cluster call, no MCP read, no version control, no
    audit-report route, and none of what a report credential reaches. Its
    holder gets what a profile caller with no credential gets: local-only
    commands.
    """

    _restore = staticmethod(ProfileRouteTest._restore)
    set_gate = ProfileRouteTest.set_gate
    post = ProfileRouteTest.post
    request = ReportCredentialTest.request

    def setUp(self):
        # The profile route server, with the identity at the read tier the
        # fixture names.
        ProfileRouteTest.setUp(self)

    def test_the_fixture_is_claims_only(self):
        claims = task_credential.verify(
            CLAIMS_ONLY["token"], tuple(DOC["trusted"]), CLAIMS_ONLY["now"], DOC["max_lifetime_seconds"], DOC["skew_seconds"],
        )
        self.assertTrue(claims.claims_only)
        self.assertFalse(claims.report_only)

    # -- the gate ------------------------------------------------------------

    def test_the_gate_admits_it_as_no_task(self):
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, CLAIMS_ONLY["token"])
        self.assertEqual(self.principal, principal)
        self.assertIsNone(principal.task)
        self.assertIsNone(principal.task_target)

    def test_the_gate_still_binds_it_to_its_pod_uid_profile_and_tier(self):
        for identities in (
            {PROFILE_SA: task_credential.ProfileIdentity("auditor", "unattended")},
            {PROFILE_SA: task_credential.ProfileIdentity("other", "read")},
            {},
        ):
            with self.subTest(identities=identities):
                self.set_gate(identities=identities)
                with self.assertRaises(credential_proxy.TaskCredentialRefused):
                    CredentialProxyHandler.profile_gate.admit(self.principal, CLAIMS_ONLY["token"])
        self.set_gate()
        for other in (
            dataclasses.replace(self.principal, pod="auditor-read-zzzzz"),
            dataclasses.replace(self.principal, pod_uid="ffffffff-4f50-6172-8394-a5b6c7d8e9f0"),
        ):
            with self.subTest(principal=other), self.assertRaises(credential_proxy.TaskCredentialRefused):
                CredentialProxyHandler.profile_gate.admit(other, CLAIMS_ONLY["token"])

    def test_a_mis_bound_one_is_refused_on_exec(self):
        self.set_gate(identities={PROFILE_SA: task_credential.ProfileIdentity("auditor", "unattended")})
        status, body = self.post({"argv": ["kubectl", "version", "--client"]}, token=CLAIMS_ONLY["token"])
        self.assertEqual(403, status, body)
        self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"), body)
        self.assertEqual([], self.executor.calls)

    def test_the_gate_refuses_any_other_targetless_credential(self):
        # The gate's own guard, past the verifier: were the verifier to admit a
        # targetless shape that is neither claims-only nor a report
        # credential, the gate still refuses it rather than admitting a task
        # with no target. The verifier is stubbed to return each such shape;
        # binding stays the real one, so only the guard can refuse.
        good = task_credential.verify(
            CLAIMS_ONLY["token"], tuple(DOC["trusted"]), CLAIMS_ONLY["now"], DOC["max_lifetime_seconds"], DOC["skew_seconds"],
        )
        gate = CredentialProxyHandler.profile_gate
        for name, edit in (
            ("a requester and no interactive", {"interactive": False}),
            ("no run claims at all", {"interactive": False, "requester": None}),
            ("a requester and a scheduled run", {"interactive": False,
                                                 "scheduled_run": task_credential.TaskScheduledRun("user", "ns/daily")}),
        ):
            claims = dataclasses.replace(good, **edit)
            self.assertIsNone(claims.target)
            self.assertFalse(claims.claims_only or claims.report_only)
            stub = mock.Mock(wraps=task_credential, TaskCredentialError=task_credential.TaskCredentialError)
            stub.verify.return_value = claims
            with self.subTest(shape=name), mock.patch.object(gate, "_verifier", stub):
                with self.assertRaisesRegex(credential_proxy.TaskCredentialRefused, "names no target"):
                    gate.admit(self.principal, CLAIMS_ONLY["token"])
                stub.bind.assert_called()

    def test_the_gate_refuses_a_target_that_names_no_cluster(self):
        # The gate's own guard, past the verifier: were the verifier to admit a
        # target that names a project alone (#6667), the gate refuses it
        # rather than reading it as a cluster. The verifier is stubbed to
        # return the bound fixture's claims with each such target; binding
        # stays the real one, so only the guard can refuse.
        good = task_credential.verify(
            CLAIMS_ONLY["token"], tuple(DOC["trusted"]), CLAIMS_ONLY["now"], DOC["max_lifetime_seconds"], DOC["skew_seconds"],
        )
        gate = CredentialProxyHandler.profile_gate
        for name, target in (
            ("no cluster", task_credential.TaskTarget("proj", "us-central1", "")),
            ("no location", task_credential.TaskTarget("proj", "", "alpha")),
        ):
            claims = dataclasses.replace(good, target=target)
            self.assertFalse(claims.target.is_cluster)
            self.assertFalse(claims.claims_only or claims.report_only)
            stub = mock.Mock(wraps=task_credential, TaskCredentialError=task_credential.TaskCredentialError)
            stub.verify.return_value = claims
            with self.subTest(target=name), mock.patch.object(gate, "_verifier", stub):
                with self.assertRaisesRegex(credential_proxy.TaskCredentialRefused, "target names no cluster"):
                    gate.admit(self.principal, CLAIMS_ONLY["token"])
                stub.bind.assert_called()
        self.assertTrue(task_credential.TaskTarget("proj", "us-central1", "alpha").is_cluster)

    def test_the_gate_admits_a_project_target_as_a_project_and_never_a_cluster(self):
        # #6667: a project target is admitted as task_confinement.ProjectTarget,
        # a type of its own, so no check written for a cluster reads it as one.
        # A project id that no GKE context could carry is refused.
        good = task_credential.verify(
            CLAIMS_ONLY["token"], tuple(DOC["trusted"]), CLAIMS_ONLY["now"], DOC["max_lifetime_seconds"], DOC["skew_seconds"],
        )
        gate = CredentialProxyHandler.profile_gate
        for project, want in (("proj", task_confinement.ProjectTarget("proj")), ("Proj_A", None)):
            claims = dataclasses.replace(good, target=task_credential.TaskTarget(project, "", ""))
            stub = mock.Mock(wraps=task_credential, TaskCredentialError=task_credential.TaskCredentialError)
            stub.verify.return_value = claims
            with self.subTest(project=project), mock.patch.object(gate, "_verifier", stub):
                if want is None:
                    with self.assertRaisesRegex(credential_proxy.TaskCredentialRefused, "not a GCP project id"):
                        gate.admit(self.principal, CLAIMS_ONLY["token"])
                    continue
                admitted = gate.admit(self.principal, CLAIMS_ONLY["token"])
                self.assertEqual(want, admitted.task_target)
                self.assertNotIsInstance(admitted.task_target, ClusterTarget)
                self.assertIs(claims, admitted.task)
                self.assertIsNone(admitted.schedule_claims)
                stub.bind.assert_called()
                # On the schedule tool's route a project target carries its
                # requester's claims, as a cluster target does (#8970).
                self.assertIsNotNone(claims.requester)
                carried = gate.admit(self.principal, CLAIMS_ONLY["token"], carry_schedule_claims=True)
                self.assertEqual(want, carried.task_target)
                self.assertEqual(
                    credential_proxy.ScheduleClaims(claims.requester, bool(claims.interactive)), carried.schedule_claims
                )
        # A namespace is held only on a cluster target: a project target with
        # one, empty included, is refused rather than admitted as a project.
        for namespace in ("ns", ""):
            claims = dataclasses.replace(good, target=task_credential.TaskTarget("proj", "", "", namespace))
            stub = mock.Mock(wraps=task_credential, TaskCredentialError=task_credential.TaskCredentialError)
            stub.verify.return_value = claims
            with self.subTest(namespace=namespace), mock.patch.object(gate, "_verifier", stub):
                with self.assertRaisesRegex(credential_proxy.TaskCredentialRefused, "names no cluster and has a namespace"):
                    gate.admit(self.principal, CLAIMS_ONLY["token"])

    def test_a_stripped_request_never_passes_a_claim_gated_check(self):
        # The planner's three-layer test, layer 3 (layers 1 and 2 are Go's
        # TestAStrippedRequestNeverPassesAClaimGatedCheck in capability and
        # dispatch). No schedule route reads interactive yet, so this pins
        # the credential reading such a route would rest on: the claims-only
        # shape with interactive stripped fails verification, and the gate
        # refuses it on exec; with the claims stripped altogether (no
        # credential) the caller is no task, so carries no interactive.
        with self.assertRaisesRegex(task_credential.TaskCredentialError, "names no target"):
            task_credential.verify(
                REQUESTER_NO_INTERACTIVE["token"], tuple(DOC["trusted"]), REQUESTER_NO_INTERACTIVE["now"],
                DOC["max_lifetime_seconds"], DOC["skew_seconds"],
            )
        with self.assertRaises(credential_proxy.TaskCredentialRefused):
            CredentialProxyHandler.profile_gate.admit(self.principal, REQUESTER_NO_INTERACTIVE["token"])
        status, body = self.post({"argv": ["kubectl", "version", "--client"]}, token=REQUESTER_NO_INTERACTIVE["token"])
        self.assertEqual(403, status, body)
        self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, body.get("rule"), body)
        self.assertEqual([], self.executor.calls)
        self.assertIsNone(CredentialProxyHandler.profile_gate.admit(self.principal, None).task)

    # -- what it reaches: what no credential reaches ---------------------------

    def test_it_runs_no_cluster_call(self):
        for argv in (["kubectl", "get", "pods"], ["gcloud", "container", "clusters", "list"]):
            with self.subTest(argv=argv):
                status, body = self.post({"argv": argv}, token=CLAIMS_ONLY["token"])
                self.assertEqual(403, status, body)
                self.assertEqual(task_confinement.RULE_TASK_TARGET, body.get("rule"), body)
        self.assertEqual([], self.executor.calls)

    def test_it_still_runs_local_only_commands_isolated(self):
        status, body = self.post({"argv": ["kubectl", "version", "--client"]}, token=CLAIMS_ONLY["token"])
        self.assertEqual(200, status, body)
        (_, kwargs), = self.executor.calls
        self.assertTrue(kwargs["confined"].isolated)
        self.assertIsNone(kwargs["kubeconfig_context"])

    def test_the_mcp_relay_treats_it_as_no_task(self):
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, CLAIMS_ONLY["token"])
        decision, _ = credential_proxy.mcp_relay_decision(principal, "developer_knowledge", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search_documents", "arguments": {"query": "x"}},
        })
        self.assertFalse(decision.allowed)
        self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, decision.rule_id)

    def test_no_version_control_verb_is_open_to_it(self):
        principal = CredentialProxyHandler.profile_gate.admit(self.principal, CLAIMS_ONLY["token"])
        for verb in sorted(PROFILE_VCS_READS | PROFILE_VCS_WRITES):
            with self.subTest(verb=verb):
                self.assertIsNotNone(credential_proxy.profile_vcs_refusal(principal, verb))

    def test_every_broker_route_answers_it_as_no_credential(self):
        # Every route, the audit-report routes, MCP and the gated
        # version-control verbs included: the same answer a profile caller
        # with no credential gets, and never what a report credential gets.
        gated = [f"/v1/vcs/{verb}" for verb in sorted(credential_proxy.PROFILE_PERMIT_GATED_VCS_VERBS)]
        paths = broker_route_paths() + gated + [path for _, path in REPORT_ROUTES]
        self.assertIn("/v1/exec", paths)
        self.assertIn(credential_proxy.mcp_policy.MCP_RELAY_PREFIX + "x", paths)
        for path in paths:
            for method in ("GET", "POST", "PUT", "DELETE"):
                with self.subTest(method=method, path=path):
                    status, body = self.request(method, path, token=CLAIMS_ONLY["token"])
                    want_status, want_body = self.request(method, path, token=None)
                    self.assertEqual((want_status, want_body.get("rule"), want_body.get("code")),
                                     (status, body.get("rule"), body.get("code")))
                    self.assertNotEqual(credential_proxy.RULE_REPORT_CREDENTIAL_ROUTE, body.get("rule"), body)
        self.assertEqual([], self.executor.calls)

    def test_a_store_write_with_no_task_reads_no_install_state(self):
        # Refused for having no task before any key is looked at, so the
        # install's repository list -- a read that can fall back to kubectl
        # with a 30s timeout -- is never started for it (#9218).
        writes = [("PUT", path) for _, path in REPORT_ROUTES] + [("DELETE", path) for _, path in REPORT_ROUTES]
        with mock.patch.object(credential_proxy, "report_install_store_keys",
                               side_effect=AssertionError("read the install's state")) as read:
            for method, path in writes:
                for token in (CLAIMS_ONLY["token"], None):
                    with self.subTest(method=method, path=path, token=token is not None):
                        status, body = self.request(method, path, token=token)
                        if credential_proxy.report_credential_permits(method, path):
                            self.assertEqual((403, credential_proxy.RULE_REPORT_NO_TASK),
                                             (status, body.get("rule")), body)
                        else:
                            self.assertEqual(404, status, body)
        read.assert_not_called()

    def test_refused_routes_with_split_header_and_body_writes_do_not_reset(self):
        # http.client sends headers and body in two writes; when the handler
        # refuses before reading the body (role check, report-credential gate,
        # 404 in do_POST, or 501 in _serve_audit_report_write), it must wait to
        # drain the framed body before flushing the response so a delayed second
        # write does not land in an unread receive buffer at socket close and
        # trigger a TCP RST (#8009, #9218).
        body = b"{}"
        for method, path in (
            ("POST", "/v1/chat/events/ack"),
            ("POST", "/v1/findings"),
            ("PUT", "/v1/exec"),
            ("DELETE", "/v1/exec"),
            ("PUT", f"{REPORT_STREAM}/runs/{RUN}"),
        ):
            for token in (CLAIMS_ONLY["token"], None):
                with self.subTest(method=method, path=path, token=token is not None):
                    connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
                    self.addCleanup(connection.close)
                    connection.putrequest(method, path)
                    connection.putheader("Content-Type", "application/json")
                    connection.putheader("Content-Length", str(len(body)))
                    if token is not None:
                        connection.putheader(credential_proxy.TASK_CREDENTIAL_HEADER, token)
                    connection.endheaders()
                    readable, _, _ = select.select([connection.sock], [], [], 0.05)
                    self.assertEqual([], readable, f"{method} {path}: response flushed before body was sent")
                    connection.send(body)
                    response = connection.getresponse()
                    response.read()
                    self.assertIn(response.status, (403, 404, 501, 503))


class ReportCredentialRoutesTest(unittest.TestCase):
    """REPORT_CREDENTIAL_ROUTES, pinned: an entry added or widened fails here."""

    def test_the_allowlist_is_exactly_the_audit_report_routes(self):
        self.assertEqual(
            [
                ("GET", "/v1/audit-reports"),
                ("GET", "{stream}/latest"),
                ("GET", "{stream}/runs"),
                ("GET", "{stream}/runs/{run}"),
                ("GET", "{stream}/runs/{start}"),
                ("PUT", "{stream}/runs/{run}"),
                ("PUT", "{stream}/runs/{start}"),
                ("GET", "{stream}/runs/{declared}"),
                ("PUT", "{stream}/runs/{declared}"),
                ("GET", "{stream}/runs/{state}"),
                ("PUT", "{stream}/runs/{state}"),
                ("GET", "{stream}/runs/{report}"),
                ("PUT", "{stream}/runs/{report}"),
                ("PUT", "{stream}/latest"),
                ("DELETE", "{stream}/latest"),
            ],
            [
                (method, pattern.pattern.replace(credential_proxy._REPORT_STREAM, "{stream}").replace(
                    credential_proxy._REPORT_RUN_STAMP, "{run}").replace(
                    credential_proxy._REPORT_RUN_START, "{start}").replace(
                    credential_proxy._REPORT_DECLARED, "{declared}").replace(
                    credential_proxy._REPORT_STATE, "{state}").replace(
                    credential_proxy._REPORT_REPORT, "{report}"))
                for method, pattern in credential_proxy.REPORT_CREDENTIAL_ROUTES
            ],
        )

    def test_each_listed_route_is_permitted(self):
        for method, path in REPORT_ROUTES:
            with self.subTest(method=method, path=path):
                self.assertTrue(credential_proxy.report_credential_permits(method, path))

    def test_a_non_github_store_key_is_one_segment(self):
        # github.example.com/team/sub/repo: host, then the path with its own
        # slashes escaped, then the whole key escaped as one segment.
        key = "github.example.com%2Fteam%252Fsub%252Frepo"
        self.assertTrue(credential_proxy.report_credential_permits("GET", f"/v1/audit-reports/fleet-audit/{key}/latest"))
        self.assertTrue(credential_proxy.report_credential_permits("PUT", f"/v1/audit-reports/fleet-audit/{key}/runs/{RUN}"))

    def test_near_misses_are_refused(self):
        for method, path in (
            ("GET", "/v1/audit-reports/"),
            ("GET", "/v1/audit-reports?all=1"),
            ("GET", f"{REPORT_STREAM}/latest/"),
            ("GET", f"{REPORT_STREAM}/latest?x=1"),
            ("GET", f"{REPORT_STREAM}/latest#frag"),
            ("GET", f"{REPORT_STREAM}/runs/{RUN}/x"),
            ("GET", f"{REPORT_STREAM}/runs/20261113T120000Z"),
            ("GET", f"{REPORT_STREAM}/runs/../latest"),
            ("GET", "/v1/audit-reports/compliance-audit/../latest"),
            ("GET", "/v1/audit-reports/compliance-audit/./latest"),
            ("GET", "/v1/audit-reports/compliance-audit/acme/gitops/latest"),
            ("GET", "/v1/audit-reports/Compliance-Audit/acme%2Fgitops/latest"),
            ("GET", "/v1/audit-reports/-audit/acme%2Fgitops/latest"),
            ("GET", "/v1/audit-reports/compliance-audit//latest"),
            ("GET", "/v1/audit-reportsx"),
            ("GET", "//v1/audit-reports"),
            ("PUT", f"{REPORT_STREAM}/runs"),
            ("DELETE", f"{REPORT_STREAM}/runs/{RUN}"),
            ("DELETE", "/v1/audit-reports"),
            ("PATCH", f"{REPORT_STREAM}/latest"),
            ("POST", f"{REPORT_STREAM}/latest"),
            ("get", "/v1/audit-reports"),
            # Escaped traversal and control characters in the store key.
            ("PUT", "/v1/audit-reports/a/%2e%2e/latest"),
            ("PUT", "/v1/audit-reports/a/.%2e/latest"),
            ("PUT", "/v1/audit-reports/a/%2E/latest"),
            ("PUT", "/v1/audit-reports/a/..%2F..%2Fetc/latest"),
            ("PUT", "/v1/audit-reports/a/acme%2F..%2Fother/latest"),
            ("PUT", "/v1/audit-reports/a/acme%252F%252E%252E/latest"),
            ("PUT", "/v1/audit-reports/a/acme%2F/latest"),
            ("PUT", "/v1/audit-reports/a/%2Facme/latest"),
            ("PUT", "/v1/audit-reports/a/%00/latest"),
            ("PUT", "/v1/audit-reports/a/acme%0Agitops/latest"),
            ("PUT", "/v1/audit-reports/a/acme%7Fgitops/latest"),
            ("PUT", "/v1/audit-reports/a/%25252525252e/latest"),
        ):
            with self.subTest(method=method, path=path):
                self.assertFalse(credential_proxy.report_credential_permits(method, path))


class ProfileTierPermissionsRouteTest(ProfileRouteHarness):
    """A profile task whose tier has its own permissions runs no kubectl through the broker
    (tier_permissions, #9367): only kube-proxy can hold its requests to them."""

    def setUp(self):
        self.addCleanup(
            self._restore, "tier_permissions", "tier_permissions" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("tier_permissions"),
        )
        super().setUp()
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        self.path = os.path.join(directory, "tier-permissions.json")
        CredentialProxyHandler.tier_permissions = tier_permissions.TierPermissions(self.path)

    def write(self, text):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_a_narrowed_tiers_kubectl_is_refused(self):
        # The fixture's credential is at the read tier.
        self.write('{"tiers":[{"name":"read","hash":"sha256:11","kubernetes":{"rules":[]}}]}')
        status, body = self.post({"argv": ["kubectl", "get", "pods"]})
        self.assert_refused(status, body, credential_proxy.RULE_TIER_PERMISSIONS)
        self.assertIn("kube-proxy", body["message"])

    def test_a_tier_rendered_deny_all_is_refused_too(self):
        self.write('{"tiers":[{"name":"read","hash":"sha256:00","error":"over budget","kubernetes":{"rules":[]}}]}')
        status, body = self.post({"argv": ["kubectl", "get", "pods"]})
        self.assert_refused(status, body, credential_proxy.RULE_TIER_PERMISSIONS)

    def test_a_narrowed_tiers_gcloud_still_runs(self):
        # The tier's rules are Kubernetes rules: gcloud reaches Google Cloud's APIs, not a cluster's.
        self.write('{"tiers":[{"name":"read","hash":"sha256:11","kubernetes":{"rules":[]}}]}')
        status, body = self.post({"argv": ["gcloud", "container", "clusters", "list"]})
        self.assertEqual(200, status, body)

    def test_a_tier_the_file_does_not_list_is_unchanged(self):
        self.write('{"tiers":[{"name":"oncall","hash":"sha256:11","kubernetes":{"rules":[]}}]}')
        status, body = self.post({"argv": ["kubectl", "get", "pods"]})
        self.assertEqual(200, status, body)

    def test_no_file_narrows_no_tier(self):
        status, body = self.post({"argv": ["kubectl", "get", "pods"]})
        self.assertEqual(200, status, body)

    def test_a_narrowed_tiers_kubectl_is_refused_while_the_worker_is_unrouted(self):
        # When the profile namespace comes back after a blip, the operator's first pass can
        # render the worker pool without KUBE_PROXY_URL for a few minutes, until kube-proxy
        # confirms the route again. In that window the worker's kubectl comes here. The
        # refusal reads only the task's tier and the file, never a route setting, so it holds
        # with or without any kube-proxy variable in either environment.
        self.write('{"tiers":[{"name":"read","hash":"sha256:11","kubernetes":{"rules":[]}}]}')
        for env in (
            {},
            {"KUBE_PROXY_URL": "https://platformagent-kube-proxy.kubeagents-system.svc.cluster.local:8443"},
        ):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                if not env:
                    os.environ.pop("KUBE_PROXY_URL", None)
                self.executor.calls.clear()
                status, body = self.post({"argv": ["kubectl", "get", "pods"]})
                self.assert_refused(status, body, credential_proxy.RULE_TIER_PERMISSIONS)

    def test_an_unreadable_file_refuses_every_profile_kubectl(self):
        self.write("{not json")
        status, body = self.post({"argv": ["kubectl", "get", "pods"]})
        self.assert_refused(status, body, credential_proxy.RULE_TIER_PERMISSIONS)


if __name__ == "__main__":
    unittest.main()

