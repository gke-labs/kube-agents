#!/usr/bin/env python3
"""Tests for patch_readiness.py, the security-patch-orchestrator collector."""

import contextlib
import errno
import io
import json
from pathlib import Path
import os
import re
import sys
import tempfile
import time
import unittest
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(__file__))
import audit_report  # noqa: E402
import cluster_set  # noqa: E402
import manifest_delta  # noqa: E402
import patch_readiness as pr  # noqa: E402

# Every resolver asks the operator's answer when a run passes neither scope flag:
# the root-owned file the sandbox writes, else KUBEAGENTS_SCOPE_DECLARED. A shell
# that carries either (the sandbox session, a developer reproducing the guard)
# would turn this suite's listing tests into refusals. The suite is about the
# collector, not the host it runs on, so both are neutralised at import.
os.environ.pop("KUBEAGENTS_SCOPE_DECLARED", None)  # module-level, on purpose
# The sweep width is read from the credential broker (broker_admission); with its
# URLs unset that read makes no request and the width is the fallback, four, so
# no test here reaches the network or depends on the host's broker.
os.environ.pop("CREDENTIAL_PROXY_URL", None)  # module-level, on purpose
os.environ.pop("CREDENTIAL_PROXY_EXEC_URL", None)  # module-level, on purpose
import fleet_scope_args as _fleet_scope_args  # noqa: E402

_fleet_scope_args.SCOPE_DECLARED_FILE = "/nonexistent/kube-agents-sandbox/scope-declared"


def run_of(rc: int, stdout: str = "", stderr: str = "") -> pr.Run:
    return pr.Run(["gcloud"], rc, stdout, stderr, 0.01)


class Clock:
    """A monotonic clock a reporter stub moves forward, so a test walks the
    budget running out between two reporter runs without sleeping through it."""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def cluster(name="prod-usc1", location="us-central1", master="1.30.5-gke.100", channel="REGULAR", autopilot=False, node_pools=None, **overrides):
    doc = {
        "name": name,
        "location": location,
        "status": "RUNNING",
        "currentMasterVersion": master,
        "releaseChannel": {"channel": channel} if channel else {},
        "autopilot": {"enabled": autopilot},
        "nodePools": node_pools if node_pools is not None else [pool("default-pool", master)],
        "maintenancePolicy": {"window": {"recurringWindow": {}}},
        "notificationConfig": {"pubsub": {"enabled": True}},
    }
    doc.update(overrides)
    return doc


def pool(name="default-pool", version="1.30.5-gke.100", status="RUNNING", auto_upgrade=True, auto_repair=True, image_type="COS_CONTAINERD", **overrides):
    doc = {
        "name": name,
        "version": version,
        "status": status,
        "management": {"autoUpgrade": auto_upgrade, "autoRepair": auto_repair},
        "config": {"imageType": image_type},
    }
    doc.update(overrides)
    return doc


def server_config(channel="REGULAR", default="1.30.5-gke.100", valid_versions=None, valid_image_types=None):
    return {
        "channels": [{"channel": channel, "defaultVersion": default, "validVersions": valid_versions or [default]}],
        "validMasterVersions": valid_versions or [default],
        "validImageTypes": valid_image_types or ["COS_CONTAINERD", "UBUNTU_CONTAINERD", "WINDOWS_LTSC_CONTAINERD"],
    }


BASELINE = pr.normalize_server_config(server_config())
NOW = datetime(2026, 1, 15, tzinfo=timezone.utc)
# The reporter 3.11 shells out to; a test whose fleet has a behind cluster
# stubs it, this way when it does not care what the check finds.
REPORTER_NEEDLE = "fleet_upgrade_report.py"
NO_REPORTER = run_of(1, "", "no reporter in this test")
EMPTY_REGION_QUOTAS = run_of(0, json.dumps({"quotas": []}))


def _with_default_quotas(run):
    """Wrap a legacy test's `run` stub so `regions describe` answers with an
    empty quota list unless the test models regional quotas explicitly."""
    def wrapped(argv, **kwargs):
        if len(argv) >= 4 and argv[:4] == ["gcloud", "compute", "regions", "describe"]:
            return EMPTY_REGION_QUOTAS
        return run(argv, **kwargs)
    return wrapped
# The crash fallback's reason up to its `({error})` tail: what `CollectFleetTest.fleet` refuses to find.
PHASE_CRASHED_PREFIX = pr.UNEVALUATED_PHASE_CRASHED.split("{error}")[0]
_SCRATCH_HOME = tempfile.TemporaryDirectory(prefix="patch-readiness-test-")


def setUpModule():
    # 3.11 writes the reporter's report under the scratch root; keep the
    # tests out of /opt/data whether or not this machine lets them in.
    os.environ[pr.SCRATCH_DIR_ENV] = _SCRATCH_HOME.name


def tearDownModule():
    _SCRATCH_HOME.cleanup()


def short(entry: dict) -> str:
    """A cluster entry's bare name; the manifest qualifies it as
    `<project>/<location>/<name>`. A `project/<id>` row is returned whole."""
    name = entry["name"]
    return name if name.startswith(pr.PROJECT_TARGET_PREFIX) else name.rsplit(pr.QUALIFIED_TARGET_SEPARATOR, 1)[-1]


def collect_both(project, *, run, now, default_quotas=True):
    """Both collector phases over one project, as `collect_fleet` runs them:
    the metadata + surge-quota checks, then 3.11 over the result."""
    runner = _with_default_quotas(run) if default_quotas else run
    entries = pr.collect_project(project, run=runner, now=now)
    pr.collect_upgrade_blocked(project, entries, run=runner, now=now)
    return entries


class VersionArithmeticTest(unittest.TestCase):
    def test_parses_with_build(self):
        self.assertEqual(pr.parse_version("1.30.5-gke.1355000"), (1, 30, 5, 1355000))

    def test_parses_without_build(self):
        self.assertEqual(pr.parse_version("1.30.5"), (1, 30, 5, 0))

    def test_unparseable_is_none(self):
        self.assertIsNone(pr.parse_version("not-a-version"))
        self.assertIsNone(pr.parse_version(""))

    def test_never_string_compares(self):
        # 1.30.9 < 1.30.10 numerically, the opposite of a string compare.
        self.assertLess(pr.parse_version("1.30.9"), pr.parse_version("1.30.10"))

    def test_minor_of(self):
        self.assertEqual(pr.minor_of("1.30.5-gke.1"), (1, 30))


class MasterBehindTest(unittest.TestCase):
    def test_no_baseline_is_not_a_finding(self):
        self.assertIsNone(pr.check_master_behind(cluster(), None))

    def test_the_arm_impact_is_published_over_the_models(self):
        """(a) says nothing patches the control plane and (b)/(c) say it is
        behind while still patched: which arm fired is the collector's fact, so
        `master-behind` candidates carry `impact_authoritative` and
        `audit_report.adopt_arm_impact` publishes their impact."""
        unsupported = pr._emit("master-behind", pr.check_master_behind(cluster(master="1.28.0-gke.1"), BASELINE))
        self.assertTrue(unsupported["impact_authoritative"])
        self.assertEqual(unsupported["impact"], pr.UNSUPPORTED_MASTER_IMPACT)
        lagging, default = "1.30.3-gke.100", "1.30.5-gke.100"
        baseline = pr.normalize_server_config(server_config(default=default, valid_versions=[lagging, default]))
        behind = pr._emit("master-behind", pr.check_master_behind(cluster(master=lagging), baseline))
        self.assertTrue(behind["impact_authoritative"])
        self.assertEqual(behind["impact"], pr.BEHIND_MASTER_IMPACT.format(default=default))
        self.assertFalse(pr._emit("no-channel", {"object": "Cluster/c", "excerpt": "x"})["impact_authoritative"])

    def test_absent_from_valid_versions_is_critical(self):
        c = cluster(master="1.28.0-gke.1")
        hit = pr.check_master_behind(c, BASELINE)
        self.assertEqual(hit["severity"], "critical")

    def test_off_the_channel_roster_but_still_offered_is_not_critical(self):
        """A staggered rollout is not an end of support.

        `validVersions` is per channel and moves the moment that channel
        promotes a new build, so a cluster the wave has not reached yet is
        absent from its own channel's roster while GKE goes on patching it.
        `critical` used to fire on exactly that, ahead of the branches that
        grade it, and its impact told the operator the cluster "receives no
        further patches".

        Both arms below are the live 2026-09-06 fleet. Six clusters ran
        `1.35.7-gke.1027000`, which us-east4 still lists in
        `validMasterVersions` while REGULAR had moved to `1150000`;
        `drift-peer-std-9` ran `1.36.3-gke.1640000` on RAPID, which RAPID had
        left behind and REGULAR and EXTENDED still listed. GKE auto-upgraded
        five of the seven control planes unattended in the same 48 hours.
        """
        current, default = "1.35.7-gke.1027000", "1.35.7-gke.1150000"
        arms = {
            "in validMasterVersions": {
                "channels": [{"channel": "REGULAR", "defaultVersion": default, "validVersions": [default]}],
                "validMasterVersions": [current, default],
            },
            "in another channel's validVersions": {
                "channels": [
                    {"channel": "RAPID", "defaultVersion": default, "validVersions": [default]},
                    {"channel": "EXTENDED", "defaultVersion": current, "validVersions": [current]},
                ],
                "validMasterVersions": [],
            },
        }
        for label, raw in arms.items():
            with self.subTest(offered=label):
                channel = "REGULAR" if label.startswith("in valid") else "RAPID"
                hit = pr.check_master_behind(
                    cluster(channel=channel, master=current), pr.normalize_server_config(raw)
                )
                self.assertEqual(hit["severity"], "minor")
                # Not silence either: the reader still needs to know it is
                # behind, and that its own channel has moved past it.
                self.assertIn(default, hit["excerpt"])
                self.assertIn("no longer on that channel's roster", hit["excerpt"])

    def test_a_baseline_without_valid_master_versions_does_not_judge_off_roster(self):
        """No `validMasterVersions` is a field the response did not carry, not
        a location that offers nothing. A cluster off its channel's roster is
        neither published as out of support nor recorded as checked; one on
        the roster is judged as before."""
        current, default = "1.35.7-gke.1027000", "1.35.7-gke.1150000"
        for label, raw in {
            "empty": {
                "channels": [{"channel": "REGULAR", "defaultVersion": default, "validVersions": [default]}],
                "validMasterVersions": [],
            },
            "absent": {
                "channels": [{"channel": "REGULAR", "defaultVersion": default, "validVersions": [default]}],
            },
        }.items():
            with self.subTest(validMasterVersions=label):
                baseline = pr.normalize_server_config(raw)
                for master in (current, "1.36.1-gke.1", "1.28.1-gke.1"):
                    off = cluster(channel="REGULAR", master=master)
                    self.assertIsNone(pr.check_master_behind(off, baseline))
                    self.assertFalse(pr.master_behind_judged(off, baseline))
                on = cluster(channel="REGULAR", master=default)
                self.assertTrue(pr.master_behind_judged(on, baseline))

    def test_a_version_no_route_offers_is_still_critical(self):
        """The fix must not cost the check its real case. Same shape as the
        test above, with the version absent from every roster the location
        publishes — nothing will upgrade this control plane, which is what
        `critical` claims."""
        raw = {
            "channels": [
                {"channel": "REGULAR", "defaultVersion": "1.35.7-gke.1150000", "validVersions": ["1.35.7-gke.1150000"]},
                {"channel": "EXTENDED", "defaultVersion": "1.34.0-gke.1", "validVersions": ["1.34.0-gke.1"]},
            ],
            "validMasterVersions": ["1.35.7-gke.1150000", "1.34.0-gke.1"],
        }
        hit = pr.check_master_behind(
            cluster(master="1.28.0-gke.1"), pr.normalize_server_config(raw)
        )
        self.assertEqual(hit["severity"], "critical")

    def test_a_static_cluster_on_a_version_only_a_channel_lists_is_critical(self):
        """Another channel's roster is a route only for a cluster on a channel.
        A static-version cluster upgrades from `validMasterVersions` alone, so
        a build only EXTENDED still carries leaves it on a version nothing it
        can reach will patch -- the one cluster most likely to be unpatched,
        which used to read as having passed."""
        raw = {
            "channels": [{"channel": "EXTENDED", "defaultVersion": "1.28.1-gke.1", "validVersions": ["1.28.1-gke.1"]}],
            "validMasterVersions": ["1.30.5-gke.100"],
        }
        hit = pr.check_master_behind(
            cluster(channel="", master="1.28.1-gke.1"), pr.normalize_server_config(raw)
        )
        self.assertEqual(hit["severity"], "critical")

    def test_the_roster_clause_is_absent_when_the_channel_still_lists_it(self):
        """The clause is evidence, not decoration: a cluster inside its own
        channel's roster must not carry it, or it says nothing."""
        baseline = pr.normalize_server_config(
            server_config(default="1.30.9-gke.1", valid_versions=["1.30.5-gke.100", "1.30.9-gke.1"])
        )
        hit = pr.check_master_behind(cluster(master="1.30.5-gke.100"), baseline)
        self.assertNotIn("roster", hit["excerpt"])

    def test_a_minor_behind_default_is_major(self):
        baseline = pr.normalize_server_config(server_config(default="1.31.0-gke.1", valid_versions=["1.30.5-gke.100", "1.31.0-gke.1"]))
        hit = pr.check_master_behind(cluster(master="1.30.5-gke.100"), baseline)
        self.assertEqual(hit["severity"], "major")

    def test_two_minors_behind_default_says_two(self):
        baseline = pr.normalize_server_config(server_config(default="1.32.0-gke.1", valid_versions=["1.30.5-gke.100", "1.32.0-gke.1"]))
        hit = pr.check_master_behind(cluster(master="1.30.5-gke.100"), baseline)
        self.assertIn("is 2 minors behind channel default 1.32.0-gke.1", hit["excerpt"])
        self.assertIn("1.32.0-gke.1", hit["impact"])

    def test_same_minor_older_patch_is_minor(self):
        baseline = pr.normalize_server_config(server_config(default="1.30.9-gke.1", valid_versions=["1.30.5-gke.100", "1.30.9-gke.1"]))
        hit = pr.check_master_behind(cluster(master="1.30.5-gke.100"), baseline)
        self.assertEqual(hit["severity"], "minor")

    def test_equal_to_default_is_not_flagged(self):
        self.assertIsNone(pr.check_master_behind(cluster(master="1.30.5-gke.100"), BASELINE))

    def test_newer_than_default_is_not_flagged(self):
        baseline = pr.normalize_server_config(server_config(default="1.30.0-gke.1", valid_versions=["1.30.5-gke.100", "1.30.0-gke.1"]))
        self.assertIsNone(pr.check_master_behind(cluster(master="1.30.5-gke.100"), baseline))

    def test_no_channel_uses_valid_master_versions(self):
        baseline = pr.normalize_server_config(server_config(valid_versions=["1.30.5-gke.100"]))
        self.assertIsNone(pr.check_master_behind(cluster(channel=""), baseline))
        c = cluster(channel="", master="9.9.9-gke.1")
        self.assertEqual(pr.check_master_behind(c, baseline)["severity"], "critical")

    def test_unknown_channel_spelling_is_not_a_crash(self):
        c = cluster(channel="MYSTERY")
        self.assertIsNone(pr.check_master_behind(c, BASELINE))

    def test_an_empty_valid_roster_flags_nobody_rather_than_everybody(self):
        """`current not in valid` is true of every version against `[]`, so a
        baseline that carried no `validVersions` used to report the entire
        fleet `critical` — "absent from validVersions" on clusters running the
        version the channel had just promoted. An empty roster is a field the
        server config did not return, not a fleet where nothing is offered."""
        for label, raw in (
            ("channel", {"channels": [{"channel": "REGULAR", "defaultVersion": "1.30.5-gke.100", "validVersions": []}], "validMasterVersions": []}),
            ("static", {"channels": [], "validMasterVersions": []}),
        ):
            with self.subTest(baseline=label):
                baseline = pr.normalize_server_config(raw)
                channel = "REGULAR" if label == "channel" else ""
                self.assertIsNone(pr.check_master_behind(cluster(channel=channel), baseline))

    def test_a_roster_the_baseline_lacks_is_not_recorded_as_run(self):
        """A check that judged nothing is a gap, not a clean result: listed in
        `commands` with no candidate, it would read as clean."""
        for label, c in (("missing channel", cluster(channel="MYSTERY")), ("empty roster", cluster())):
            with self.subTest(label):
                raw = server_config()
                if label == "empty roster":
                    raw["channels"][0]["validVersions"] = []
                    raw["validMasterVersions"] = []
                slugs, _ = pr.collect_one_cluster(c, pr.normalize_server_config(raw), now=NOW)
                self.assertNotIn("master-behind", slugs)
                self.assertIn("stale-image-type", slugs)
        slugs, _ = pr.collect_one_cluster(cluster(), BASELINE, now=NOW)
        self.assertIn("master-behind", slugs)

    def test_a_channel_without_a_default_is_not_recorded_as_run(self):
        """(b) and (c) read the channel default; without one only (a) ran, so
        a clean cluster is a gap and an (a) hit is still recorded."""
        raw = server_config()
        raw["channels"][0].pop("defaultVersion", None)
        baseline = pr.normalize_server_config(raw)
        slugs, _ = pr.collect_one_cluster(cluster(), baseline, now=NOW)
        self.assertNotIn("master-behind", slugs)
        slugs, candidates = pr.collect_one_cluster(cluster(master="9.9.9-gke.1"), baseline, now=NOW)
        self.assertIn("master-behind", slugs)
        self.assertIn("master-behind", [c["check"] for c in candidates])

    def test_an_unspecified_channel_is_read_as_no_channel(self):
        """GKE spells a static-version cluster two ways, and `UNSPECIFIED` is
        truthy: it took the channel branch, missed in `channels`, and returned
        `None`. That exempted the clusters that take no automatic patches at
        all, while the manifest still recorded `master-behind` as run and
        clean. `check_no_channel` already normalised it; this did not."""
        baseline = pr.normalize_server_config(server_config(valid_versions=["1.30.5-gke.100"]))
        c = cluster(channel="UNSPECIFIED", master="9.9.9-gke.1")
        self.assertEqual(pr.check_master_behind(c, baseline)["severity"], "critical")
        self.assertIsNotNone(pr.check_no_channel(c))

    def test_a_reconciling_cluster_is_suppressed(self):
        """§3's universal gate covers 3.1, 3.2 and 3.3; only 3.2 implemented
        it, so a cluster halfway through the upgrade that fixes the drift was
        reported as drifted."""
        c = cluster(master="1.28.0-gke.1", status="RECONCILING")
        self.assertIsNone(pr.check_master_behind(c, BASELINE))
        self.assertEqual(pr.check_master_behind(cluster(master="1.28.0-gke.1"), BASELINE)["severity"], "critical")


class PoolSkewTest(unittest.TestCase):
    def test_autopilot_is_judged_like_any_other_cluster(self):
        """Autopilot node pools carry a real `version`, so a skew there is an
        observation and not a category error. The operator cannot fix it, which
        makes the finding `kind: manual` per the SOP -- it does not make the
        ten-minor gap below untrue."""
        c = cluster(autopilot=True, node_pools=[pool(version="1.20.0-gke.1")])
        hits = pr.check_pool_skew(c)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "critical")

    def test_three_minors_behind_is_critical(self):
        c = cluster(master="1.33.0-gke.1", node_pools=[pool(version="1.30.0-gke.1")])
        hits = pr.check_pool_skew(c)
        self.assertEqual(hits[0]["severity"], "critical")

    def test_different_major_is_critical(self):
        c = cluster(master="2.0.0-gke.1", node_pools=[pool(version="1.30.0-gke.1")])
        self.assertEqual(pr.check_pool_skew(c)[0]["severity"], "critical")

    def test_two_minors_behind_is_major(self):
        c = cluster(master="1.32.0-gke.1", node_pools=[pool(version="1.30.0-gke.1")])
        self.assertEqual(pr.check_pool_skew(c)[0]["severity"], "major")

    def test_one_minor_behind_with_autoupgrade_off_is_major(self):
        c = cluster(master="1.31.0-gke.1", node_pools=[pool(version="1.30.0-gke.1", auto_upgrade=False)])
        self.assertEqual(pr.check_pool_skew(c)[0]["severity"], "major")

    def test_one_minor_behind_with_autoupgrade_on_is_minor(self):
        c = cluster(master="1.31.0-gke.1", node_pools=[pool(version="1.30.0-gke.1", auto_upgrade=True)])
        self.assertEqual(pr.check_pool_skew(c)[0]["severity"], "minor")

    def test_one_minor_behind_with_autoupgrade_absent_is_major(self):
        """The API omits a false boolean, so an absent `autoUpgrade` is off."""
        p = pool(version="1.30.0-gke.1")
        p["management"] = {"autoRepair": True}
        c = cluster(master="1.31.0-gke.1", node_pools=[p])
        self.assertEqual(pr.check_pool_skew(c)[0]["severity"], "major")

    def test_one_patch_behind_is_not_flagged(self):
        c = cluster(master="1.30.5-gke.100", node_pools=[pool(version="1.30.4-gke.100")])
        self.assertEqual(pr.check_pool_skew(c), [])

    def test_the_same_patch_on_an_older_build_is_not_flagged(self):
        """A smaller lag than one patch, and the usual shape of a staged node
        rollout: the allowance covers it rather than flagging it `minor`."""
        c = cluster(master="1.30.5-gke.200", node_pools=[pool(version="1.30.5-gke.100")])
        self.assertEqual(pr.check_pool_skew(c), [])

    def test_several_patches_behind_is_minor(self):
        c = cluster(master="1.30.9-gke.100", node_pools=[pool(version="1.30.4-gke.100")])
        self.assertEqual(pr.check_pool_skew(c)[0]["severity"], "minor")

    def test_ahead_of_control_plane_is_major(self):
        c = cluster(master="1.30.0-gke.1", node_pools=[pool(version="1.31.0-gke.1")])
        self.assertEqual(pr.check_pool_skew(c)[0]["severity"], "major")

    def test_reconciling_pool_is_suppressed(self):
        c = cluster(master="1.33.0-gke.1", node_pools=[pool(version="1.30.0-gke.1", status="RECONCILING")])
        self.assertEqual(pr.check_pool_skew(c), [])

    def test_reconciling_cluster_suppresses_every_pool(self):
        c = cluster(master="1.33.0-gke.1", node_pools=[pool(version="1.30.0-gke.1")], status="RECONCILING")
        self.assertEqual(pr.check_pool_skew(c), [])

    def test_same_version_is_never_flagged(self):
        c = cluster(master="1.30.5-gke.100", node_pools=[pool(version="1.30.5-gke.100")])
        self.assertEqual(pr.check_pool_skew(c), [])


class FleetSpreadTest(unittest.TestCase):
    def test_a_two_minor_spread_is_flagged_once_on_the_laggard(self):
        clusters = [cluster(name="old", master="1.28.0-gke.1"), cluster(name="new", master="1.30.0-gke.1")]
        hits = pr.check_fleet_spread(clusters)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["object"], "Cluster/old")

    def test_the_laggard_is_the_oldest_version_on_the_oldest_minor(self):
        """Clusters on one channel share a minor, so the name broke the tie and
        the finding moved to whichever project sorted first."""
        clusters = [
            cluster(name="acme/us-central1/aaa", master="1.28.15-gke.1"),
            cluster(name="zzz/us-east4/zzz", master="1.28.0-gke.1"),
            cluster(name="new", master="1.30.0-gke.1"),
        ]
        self.assertEqual(pr.check_fleet_spread(clusters)[0]["object"], "Cluster/zzz/us-east4/zzz")

    def test_a_one_minor_spread_is_not_flagged(self):
        clusters = [cluster(name="a", master="1.29.0-gke.1"), cluster(name="b", master="1.30.0-gke.1")]
        self.assertEqual(pr.check_fleet_spread(clusters), [])

    def test_a_single_cluster_is_never_a_spread(self):
        self.assertEqual(pr.check_fleet_spread([cluster()]), [])

    def test_a_reconciling_cluster_does_not_widen_the_spread(self):
        """§3's gate has to drop the cluster from the computation, not just
        from the finding: a cluster mid-upgrade is the likeliest outlier, so
        leaving it in reports a two-minor fleet that is one minor wide the
        moment its upgrade lands, and attaches the finding to the cluster
        already being fixed."""
        clusters = [cluster(name="old", master="1.28.0-gke.1", status="RECONCILING"), cluster(name="new", master="1.30.0-gke.1")]
        self.assertEqual(pr.check_fleet_spread(clusters), [])


    def test_a_fleet_on_two_majors_is_flagged_on_the_laggard(self):
        """§2 reads any difference in the first element as unbounded skew,
        so two majors is the widest spread there is. The guard returned [] for
        it, and the excerpt's minor count means nothing across the boundary."""
        clusters = [cluster(name="old", master="1.33.0-gke.1"), cluster(name="new", master="2.0.0-gke.1")]
        hits = pr.check_fleet_spread(clusters)
        self.assertEqual([h["object"] for h in hits], ["Cluster/old"])
        self.assertIn("across major versions", hits[0]["excerpt"])
        self.assertNotIn("minors wide", hits[0]["excerpt"])

class NoChannelTest(unittest.TestCase):
    def test_flags_empty_channel(self):
        self.assertIsNotNone(pr.check_no_channel(cluster(channel="")))

    def test_flags_unspecified(self):
        self.assertIsNotNone(pr.check_no_channel(cluster(channel="UNSPECIFIED")))

    def test_does_not_flag_regular(self):
        self.assertIsNone(pr.check_no_channel(cluster(channel="REGULAR")))


class NoAutoupgradeAutorepairTest(unittest.TestCase):
    def test_autopilot_is_read_rather_than_assumed(self):
        """GKE guarantees both are on under Autopilot and the API says so on
        every pool. The audit's job is to confirm that from the response, not
        to skip the field on the strength of the guarantee -- the run where
        they disagree is the only one that matters."""
        c = cluster(autopilot=True, node_pools=[pool(auto_upgrade=False, auto_repair=False)])
        self.assertEqual(len(pr.check_no_autoupgrade(c)), 1)
        self.assertEqual(len(pr.check_no_autorepair(c)), 1)
        healthy = cluster(autopilot=True, node_pools=[pool()])
        self.assertEqual(pr.check_no_autoupgrade(healthy), [])
        self.assertEqual(pr.check_no_autorepair(healthy), [])

    def test_flags_disabled_autoupgrade(self):
        c = cluster(node_pools=[pool(auto_upgrade=False)])
        self.assertEqual(len(pr.check_no_autoupgrade(c)), 1)

    def test_flags_disabled_autorepair(self):
        c = cluster(node_pools=[pool(auto_repair=False)])
        self.assertEqual(len(pr.check_no_autorepair(c)), 1)

    def test_the_excerpt_says_which_of_disabled_or_absent_was_read(self):
        """`management` is omitted entirely on a pool that has never had either
        setting, and that is a different observation from an explicit `false`."""
        explicit = cluster(node_pools=[pool(auto_repair=False)])
        missing = cluster(node_pools=[pool(management={})])
        self.assertEqual(
            pr.check_no_autorepair(explicit)[0]["excerpt"], "management.autoRepair=false"
        )
        self.assertEqual(
            pr.check_no_autorepair(missing)[0]["excerpt"], "management.autoRepair absent"
        )

    def test_does_not_flag_enabled(self):
        c = cluster(node_pools=[pool(auto_upgrade=True, auto_repair=True)])
        self.assertEqual(pr.check_no_autoupgrade(c), [])
        self.assertEqual(pr.check_no_autorepair(c), [])


class NoMaintenanceWindowTest(unittest.TestCase):
    def test_flags_no_window(self):
        c = cluster(**{"maintenancePolicy": {}})
        self.assertIsNotNone(pr.check_no_maintenance_window(c))

    def test_does_not_flag_recurring_window(self):
        c = cluster(**{"maintenancePolicy": {"window": {"recurringWindow": {}}}})
        self.assertIsNone(pr.check_no_maintenance_window(c))

    def test_does_not_flag_daily_window(self):
        c = cluster(**{"maintenancePolicy": {"window": {"dailyMaintenanceWindow": {}}}})
        self.assertIsNone(pr.check_no_maintenance_window(c))


class BlockingExclusionEscalationTest(unittest.TestCase):
    """§3.8's escalation input is derived in `collect_one_cluster` from the
    two version checks, so it is tested through it."""

    SHORT_END = "2026-01-25T00:00:00Z"
    LONG_END = "2026-06-01T00:00:00Z"

    def frozen(self, end, **kwargs):
        exclusion = {"startTime": "2026-01-01T00:00:00Z", "endTime": end, "maintenanceExclusionOptions": {"scope": "NO_UPGRADES"}}
        return cluster(maintenancePolicy={"window": {"recurringWindow": {}, "maintenanceExclusions": {"freeze": exclusion}}}, **kwargs)

    def blocking(self, c, baseline):
        slugs, candidates = pr.collect_one_cluster(c, baseline, now=NOW)
        hits = [cand for cand in candidates if cand["check"] == "blocking-exclusion"]
        return "blocking-exclusion" in slugs, hits

    def test_a_short_freeze_beside_a_pool_three_minors_behind_is_major(self):
        c = self.frozen(self.SHORT_END, node_pools=[pool(), pool("behind", version="1.27.3-gke.100")])
        judged, hits = self.blocking(c, BASELINE)
        self.assertTrue(judged)
        self.assertEqual([hit["severity"] for hit in hits], ["major"])

    def test_a_same_minor_master_lag_does_not_escalate(self):
        lagging = "1.30.3-gke.100"
        baseline = pr.normalize_server_config(server_config(valid_versions=[lagging, "1.30.5-gke.100"]))
        for end, expected in ((self.SHORT_END, []), (self.LONG_END, ["minor"])):
            with self.subTest(end=end):
                c = self.frozen(end, master=lagging, node_pools=[pool(version=lagging)])
                judged, hits = self.blocking(c, baseline)
                self.assertTrue(judged)
                self.assertEqual([hit["severity"] for hit in hits], expected)

    def test_a_freeze_the_version_checks_could_not_grade_leaves_commands(self):
        """With no baseline `master-behind` judged nothing, so a short freeze
        read as clean and a long one as `minor` over a cluster that may be
        critically behind."""
        for end in (self.SHORT_END, self.LONG_END):
            with self.subTest(end=end):
                self.assertEqual(self.blocking(self.frozen(end), None), (False, []))

    def test_a_freeze_whose_window_does_not_parse_leaves_commands(self):
        """The check skips an exclusion it cannot read, so `commands` said a
        freeze it never judged was clean."""
        for end in ("", "not-a-time", None):
            with self.subTest(end=end):
                c = self.frozen(end, node_pools=[pool(), pool("behind", version="1.27.3-gke.100")])
                self.assertEqual(self.blocking(c, BASELINE), (False, []))

    def test_an_unreadable_exclusion_outside_the_blocking_scopes_costs_nothing(self):
        c = self.frozen("not-a-time")
        c["maintenancePolicy"]["window"]["maintenanceExclusions"]["freeze"]["maintenanceExclusionOptions"]["scope"] = "NO_MINOR_UPGRADES"
        self.assertEqual(self.blocking(c, BASELINE), (True, []))

    def test_an_unfrozen_cluster_is_judged_without_the_version_checks(self):
        self.assertEqual(self.blocking(cluster(), None), (True, []))

    def test_a_version_finding_grades_the_freeze_without_the_other_check(self):
        c = self.frozen(self.SHORT_END, node_pools=[pool(), pool("behind", version="1.27.3-gke.100")])
        judged, hits = self.blocking(c, None)
        self.assertTrue(judged)
        self.assertEqual([hit["severity"] for hit in hits], ["major"])


class BlockingExclusionTest(unittest.TestCase):
    def exclusion_cluster(self, start, end, scope="NO_UPGRADES"):
        return cluster(
            maintenancePolicy={
                "window": {
                    "recurringWindow": {},
                    "maintenanceExclusions": {"freeze": {"startTime": start, "endTime": end, "maintenanceExclusionOptions": {"scope": scope}}},
                }
            }
        )

    def test_a_freeze_ending_past_thirty_days_is_flagged_even_without_a_version_finding(self):
        c = self.exclusion_cluster("2026-01-01T00:00:00Z", "2026-06-01T00:00:00Z")
        hit = pr.check_blocking_exclusion(c, now=NOW, has_version_finding=False)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["severity"], "minor")

    def test_a_freeze_ending_within_thirty_days_with_no_version_finding_is_not_flagged(self):
        c = self.exclusion_cluster("2026-01-01T00:00:00Z", "2026-01-20T00:00:00Z")
        self.assertIsNone(pr.check_blocking_exclusion(c, now=NOW, has_version_finding=False))

    def test_a_freeze_ending_within_thirty_days_holding_back_a_version_finding_is_major(self):
        c = self.exclusion_cluster("2026-01-01T00:00:00Z", "2026-01-20T00:00:00Z")
        hit = pr.check_blocking_exclusion(c, now=NOW, has_version_finding=True)
        self.assertEqual(hit["severity"], "major")

    def test_a_freeze_ending_thirty_days_and_change_out_counts_as_long(self):
        """`(end - now).days` truncates, so 30 days 23 hours read as 30 and
        fell under a `> 30` threshold. The SOP's rule is on the time left, not
        on its whole-day floor."""
        # NOW is 2026-01-15, so this ends 30 days and 23 hours out.
        c = self.exclusion_cluster("2026-01-01T00:00:00Z", "2026-02-14T23:00:00Z")
        hit = pr.check_blocking_exclusion(c, now=NOW, has_version_finding=False)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["severity"], "minor")

    def test_a_freeze_ending_exactly_thirty_days_out_is_not_long(self):
        c = self.exclusion_cluster("2026-01-01T00:00:00Z", "2026-02-14T00:00:00Z")
        self.assertIsNone(pr.check_blocking_exclusion(c, now=NOW, has_version_finding=False))

    def test_an_exclusion_with_no_scope_is_a_full_freeze(self):
        """`NO_UPGRADES` is the scope enum's zero value and GKE's JSON omits a
        zero value, so an exclusion created without a scope arrives with no
        `maintenanceExclusionOptions` at all -- the hardest freeze there is."""
        c = self.exclusion_cluster("2026-01-01T00:00:00Z", "2026-06-01T00:00:00Z")
        del c["maintenancePolicy"]["window"]["maintenanceExclusions"]["freeze"]["maintenanceExclusionOptions"]
        hit = pr.check_blocking_exclusion(c, now=NOW, has_version_finding=False)
        self.assertIsNotNone(hit)
        self.assertIn("NO_UPGRADES", hit["excerpt"])

    def test_a_timestamp_without_an_offset_is_read_as_utc(self):
        """Compared naive against an aware `now`, it raised `TypeError`, which
        `crashed_entries` turned into a gate-failed project."""
        c = self.exclusion_cluster("2026-01-01T00:00:00", "2026-06-01T00:00:00")
        self.assertIsNotNone(pr.check_blocking_exclusion(c, now=NOW, has_version_finding=False))

    def test_an_expired_exclusion_is_not_flagged(self):
        c = self.exclusion_cluster("2025-01-01T00:00:00Z", "2025-06-01T00:00:00Z")
        self.assertIsNone(pr.check_blocking_exclusion(c, now=NOW, has_version_finding=True))

    def test_a_future_exclusion_is_not_flagged(self):
        c = self.exclusion_cluster("2027-01-01T00:00:00Z", "2027-06-01T00:00:00Z")
        self.assertIsNone(pr.check_blocking_exclusion(c, now=NOW, has_version_finding=True))

    def test_no_minor_upgrades_scope_is_never_flagged(self):
        c = self.exclusion_cluster("2026-01-01T00:00:00Z", "2026-06-01T00:00:00Z", scope="NO_MINOR_UPGRADES")
        self.assertIsNone(pr.check_blocking_exclusion(c, now=NOW, has_version_finding=True))

    def test_exclusions_is_a_map_not_a_list(self):
        # Regression: iterating the raw dict without .items() would walk
        # the exclusion *names* as if they were the exclusion dicts.
        c = self.exclusion_cluster("2026-01-01T00:00:00Z", "2026-06-01T00:00:00Z")
        exclusions = c["maintenancePolicy"]["window"]["maintenanceExclusions"]
        self.assertIsInstance(exclusions, dict)
        self.assertIn("freeze", exclusions)
        hit = pr.check_blocking_exclusion(c, now=NOW, has_version_finding=False)
        self.assertIsNotNone(hit)
        self.assertIn("freeze", hit["excerpt"])


    def test_the_freeze_that_ends_last_is_reported_whatever_the_map_order(self):
        """Every qualifying exclusion overwrote the last, so the excerpt named
        whichever the API listed last: the wrong freeze to shorten, and one
        that could flip between runs."""
        long = {"startTime": "2026-01-01T00:00:00Z", "endTime": "2026-09-01T00:00:00Z", "maintenanceExclusionOptions": {"scope": "NO_UPGRADES"}}
        short = {"startTime": "2026-01-01T00:00:00Z", "endTime": "2026-03-01T00:00:00Z", "maintenanceExclusionOptions": {"scope": "NO_UPGRADES"}}
        for order in ((("long-freeze", long), ("short-freeze", short)), (("short-freeze", short), ("long-freeze", long))):
            with self.subTest(first=order[0][0]):
                c = cluster(maintenancePolicy={"window": {"recurringWindow": {}, "maintenanceExclusions": dict(order)}})
                hit = pr.check_blocking_exclusion(c, now=NOW, has_version_finding=False)
                self.assertIn("long-freeze", hit["excerpt"])
                self.assertIn("2026-09-01", hit["excerpt"])

class StaleImageTypeTest(unittest.TestCase):
    def test_autopilot_pools_carry_an_image_type_and_are_checked(self):
        """`config.imageType` is populated on Autopilot pools (`COS_CONTAINERD`
        on the fleet measured 2026-09-05), so the old reason for skipping --
        that no pool there carries one -- described a response GKE does not
        return."""
        c = cluster(autopilot=True, node_pools=[pool(image_type="COS")])
        self.assertEqual(len(pr.check_stale_image_type(c, BASELINE)), 1)
        healthy = cluster(autopilot=True, node_pools=[pool(image_type="COS_CONTAINERD")])
        self.assertEqual(pr.check_stale_image_type(healthy, BASELINE), [])

    def test_flags_deprecated_cos(self):
        c = cluster(node_pools=[pool(image_type="COS")])
        self.assertEqual(len(pr.check_stale_image_type(c, BASELINE)), 1)

    def test_flags_absent_from_valid_types(self):
        c = cluster(node_pools=[pool(image_type="SOME_FUTURE_TYPE")])
        self.assertEqual(len(pr.check_stale_image_type(c, BASELINE)), 1)

    def test_does_not_flag_current_containerd_variant(self):
        c = cluster(node_pools=[pool(image_type="COS_CONTAINERD")])
        self.assertEqual(pr.check_stale_image_type(c, BASELINE), [])

    def test_case_insensitive(self):
        c = cluster(node_pools=[pool(image_type="cos_containerd")])
        self.assertEqual(pr.check_stale_image_type(c, BASELINE), [])

    def test_an_empty_image_type_roster_flags_nothing(self):
        """`master-behind`'s empty-roster rule: a baseline without
        `validImageTypes` would otherwise call every pool no longer offered."""
        baseline = dict(BASELINE, validImageTypes=set())
        c = cluster(node_pools=[pool(image_type="COS_CONTAINERD")])
        self.assertEqual(pr.check_stale_image_type(c, baseline), [])

    def test_an_empty_image_type_roster_is_not_recorded_as_run(self):
        baseline = dict(BASELINE, validImageTypes=set())
        slugs, _ = pr.collect_one_cluster(cluster(), baseline, now=NOW)
        self.assertNotIn("stale-image-type", slugs)
        self.assertIn("master-behind", slugs)

    def test_no_baseline_is_not_a_crash(self):
        c = cluster(node_pools=[pool(image_type="COS")])
        self.assertEqual(pr.check_stale_image_type(c, None), [])


class NoNotificationsTest(unittest.TestCase):
    def test_flags_disabled(self):
        c = cluster(**{"notificationConfig": {"pubsub": {"enabled": False}}})
        self.assertEqual(
            pr.check_no_notifications(c)["excerpt"], "notificationConfig.pubsub.enabled=false"
        )

    def test_flags_absent(self):
        c = cluster(**{"notificationConfig": {}})
        self.assertEqual(
            pr.check_no_notifications(c)["excerpt"], "notificationConfig.pubsub.enabled absent"
        )

    def test_disabled_and_absent_do_not_read_the_same(self):
        """The two cases above are one finding with two different fixes: an
        absent block has to be created, a disabled one flipped. They shared an
        excerpt reading "false or absent" until this asserted otherwise, which
        also meant a cluster moving from absent to explicitly-false published
        byte-identical evidence and showed up as unchanged."""
        disabled = cluster(**{"notificationConfig": {"pubsub": {"enabled": False}}})
        absent = cluster(**{"notificationConfig": {}})
        self.assertNotEqual(
            pr.check_no_notifications(disabled)["excerpt"],
            pr.check_no_notifications(absent)["excerpt"],
        )

    def test_enabled_with_no_filter_is_not_flagged(self):
        c = cluster(**{"notificationConfig": {"pubsub": {"enabled": True}}})
        self.assertIsNone(pr.check_no_notifications(c))

    def test_enabled_with_filter_excluding_upgrade_event_is_flagged(self):
        c = cluster(**{"notificationConfig": {"pubsub": {"enabled": True, "filter": {"eventType": ["SECURITY_BULLETIN_EVENT"]}}}})
        self.assertIsNotNone(pr.check_no_notifications(c))

    def test_enabled_with_filter_including_upgrade_event_is_not_flagged(self):
        c = cluster(**{"notificationConfig": {"pubsub": {"enabled": True, "filter": {"eventType": ["UPGRADE_AVAILABLE_EVENT"]}}}})
        self.assertIsNone(pr.check_no_notifications(c))


    def test_a_pool_with_a_scheduled_upgrade_is_not_flagged(self):
        """§3.10's Do NOT flag: `autoUpgradeStartTime` on a pool is GKE having
        already scheduled the upgrade the notification would announce."""
        scheduled = pool(management={"autoUpgrade": True, "autoRepair": True, "upgradeOptions": {"autoUpgradeStartTime": "2026-01-20T00:00:00Z"}})
        c = cluster(node_pools=[scheduled], **{"notificationConfig": {"pubsub": {"enabled": False}}})
        self.assertIsNone(pr.check_no_notifications(c))


class DefaultRunTest(unittest.TestCase):
    def test_a_timeout_that_wrote_stderr_returns_text(self):
        """`TimeoutExpired.stderr` is bytes even under `text=True`, and every
        caller matches markers against a str."""
        exc = pr.subprocess.TimeoutExpired(["gcloud"], 1, output=b"", stderr=b"zone did not respond")
        with mock.patch.object(pr.subprocess, "run", side_effect=exc):
            result = pr.default_run(["gcloud"])
        self.assertEqual(result.rc, pr.TIMEOUT_RC)
        self.assertIn(pr.ZONE_TIMEOUT_MARKER, result.stderr)


class IncumbentTopicTest(unittest.TestCase):
    """`attach_incumbent_topic` -- the fleet fact behind §3.10's topic bullet.

    A cluster that fires this check with Pub/Sub off has no topic, so the
    only place the agent can learn which topic the fleet already uses is from a
    cluster that is not the finding's subject. That is what this pass carries.
    """

    TOPIC = "projects/acme/topics/gke-upgrade-notifications"
    OTHER = "projects/acme/topics/somewhere-else"

    def entry(self, name, topic, *, checks=("no-notifications",), outcome="collected"):
        return {
            "name": name,
            "outcome": outcome,
            "_notification_topic": topic,
            "candidates": [
                {"check": check, "object": f"Cluster/{name}", "excerpt": "notificationConfig.pubsub.enabled absent"}
                for check in checks
            ],
        }

    def excerpt(self, entry, index=0):
        return entry["candidates"][index]["excerpt"]

    def test_the_enrolled_cluster_names_the_topic_for_the_one_that_is_not(self):
        entries = [self.entry("enrolled", self.TOPIC, checks=()), self.entry("bare", "")]
        pr.attach_incumbent_topic(entries)
        self.assertIn(self.TOPIC, self.excerpt(entries[1]))

    def test_the_original_excerpt_survives_the_append(self):
        entries = [self.entry("enrolled", self.TOPIC, checks=()), self.entry("bare", "")]
        pr.attach_incumbent_topic(entries)
        self.assertTrue(self.excerpt(entries[1]).startswith("notificationConfig.pubsub.enabled absent"))

    def test_a_fleet_nobody_has_enrolled_gets_no_invented_topic(self):
        """§3.10's naming rule owns the green-field case. A topic appended here
        would be one no cluster publishes to -- a guess wearing the collector's
        authority, which the agent has no way to tell from a measurement."""
        entries = [self.entry("a", ""), self.entry("b", "")]
        pr.attach_incumbent_topic(entries)
        self.assertNotIn("publish upgrade notifications", self.excerpt(entries[0]))

    def test_a_fleet_split_across_two_topics_gets_no_hint(self):
        entries = [self.entry("a", self.TOPIC, checks=()), self.entry("b", self.OTHER, checks=()), self.entry("c", "")]
        pr.attach_incumbent_topic(entries)
        self.assertNotIn("publish upgrade notifications", self.excerpt(entries[2]))

    def test_two_clusters_on_one_topic_still_count_as_one(self):
        entries = [self.entry("a", self.TOPIC, checks=()), self.entry("b", self.TOPIC, checks=()), self.entry("c", "")]
        pr.attach_incumbent_topic(entries)
        self.assertIn(self.TOPIC, self.excerpt(entries[2]))

    def test_only_the_no_notifications_candidate_is_touched(self):
        entries = [self.entry("enrolled", self.TOPIC, checks=()), self.entry("bare", "", checks=("no-notifications", "master-behind"))]
        pr.attach_incumbent_topic(entries)
        self.assertIn(self.TOPIC, self.excerpt(entries[1], 0))
        self.assertNotIn(self.TOPIC, self.excerpt(entries[1], 1))

    def test_a_cluster_filtering_its_own_topic_is_not_pointed_at_the_fleets(self):
        entries = [self.entry("enrolled", self.TOPIC, checks=()), self.entry("filtered", self.TOPIC)]
        entries[1]["candidates"][0]["excerpt"] = f"{pr.FILTER_EXCLUDES_PREFIX} UPGRADE_AVAILABLE_EVENT: ['SECURITY_BULLETIN_EVENT']"
        pr.attach_incumbent_topic(entries)
        self.assertNotIn(self.TOPIC, self.excerpt(entries[1]))

    def test_the_private_key_never_reaches_the_manifest(self):
        entries = [self.entry("enrolled", self.TOPIC, checks=()), self.entry("bare", "")]
        pr.attach_incumbent_topic(entries)
        self.assertNotIn("_notification_topic", entries[0])
        self.assertNotIn("_notification_topic", entries[1])

    def test_the_key_is_dropped_even_when_no_topic_is_attached(self):
        """The pass returns early on a split fleet, and the key has to go
        anyway -- a leaked underscore key is an unknown manifest field."""
        entries = [self.entry("a", self.TOPIC, checks=()), self.entry("b", self.OTHER, checks=())]
        pr.attach_incumbent_topic(entries)
        self.assertNotIn("_notification_topic", entries[0])

    def test_an_unreadable_cluster_neither_supplies_nor_receives_a_topic(self):
        entries = [self.entry("gone", self.TOPIC, checks=(), outcome="gate-failed"), self.entry("bare", "")]
        pr.attach_incumbent_topic(entries)
        self.assertNotIn("publish upgrade notifications", self.excerpt(entries[1]))

    def test_a_disabled_block_carrying_a_stale_topic_is_not_an_incumbent(self):
        """`notificationConfig.pubsub.topic` outlives `enabled: false` in the
        API response, and a topic nothing publishes to is not evidence."""
        c = cluster(**{"notificationConfig": {"pubsub": {"enabled": False, "topic": self.TOPIC}}})
        self.assertEqual(pr.notification_topic(c), "")

    def test_a_cluster_filtering_out_upgrade_events_is_not_an_incumbent(self):
        """It publishes to the topic, but not upgrade notifications, and this
        same stream flags it for that; naming its topic as where the fleet
        publishes them would put a false sentence in the ledger."""
        pubsub = {"enabled": True, "topic": self.TOPIC, "filter": {"eventType": ["SECURITY_BULLETIN_EVENT"]}}
        self.assertEqual(pr.notification_topic(cluster(notificationConfig={"pubsub": pubsub})), "")
        pubsub["filter"]["eventType"].append(pr.UPGRADE_AVAILABLE_EVENT)
        self.assertEqual(pr.notification_topic(cluster(notificationConfig={"pubsub": pubsub})), self.TOPIC)

    def test_an_enrolled_cluster_reports_its_topic(self):
        c = cluster(**{"notificationConfig": {"pubsub": {"enabled": True, "topic": self.TOPIC}}})
        self.assertEqual(pr.notification_topic(c), self.TOPIC)

    def test_the_fleet_pass_reads_what_the_collector_recorded(self):
        """End to end through `collect_fleet`, so the two halves cannot drift:
        the worker writes `_notification_topic`, the fleet pass reads it."""
        clusters = [
            cluster(name="enrolled", **{"notificationConfig": {"pubsub": {"enabled": True, "topic": self.TOPIC}}}),
            cluster(name="bare", **{"notificationConfig": {}}),
        ]
        responses = {
            "projects list": run_of(0, json.dumps([{"projectId": "acme"}])),
            "clusters list": run_of(0, json.dumps(clusters)),
            "get-server-config": run_of(0, json.dumps(server_config())),
        }

        def run(argv, **kwargs):
            joined = " ".join(argv)
            for needle, result in responses.items():
                if needle in joined:
                    return result
            return run_of(1, stderr="unexpected")

        manifest = pr.collect_fleet("acme", run=run, now=NOW)
        bare = next(e for e in manifest["clusters"] if short(e) == "bare")
        hit = next(c for c in bare["candidates"] if c["check"] == "no-notifications")
        self.assertIn(self.TOPIC, hit["excerpt"])


class CollectProjectTest(unittest.TestCase):
    def fake_run(self, responses):
        responses = {REPORTER_NEEDLE: NO_REPORTER, **responses}

        def run(argv, **kwargs):
            joined = " ".join(argv)
            for needle, result in responses.items():
                if needle in joined:
                    return result
            raise AssertionError(f"unstubbed command: {joined}")

        return run

    def test_a_clean_project_collects_with_no_candidates(self):
        c = cluster()
        responses = {
            "clusters list": run_of(0, json.dumps([c])),
            "get-server-config": run_of(0, json.dumps(server_config())),
            "recommender insights list": run_of(0, "[]"),
        }
        entries = collect_both("acme", run=self.fake_run(responses), now=NOW)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["outcome"], "collected")
        self.assertEqual(entries[0]["candidates"], [])
        # A current cluster has no upgrade for 3.11 to ask about, so that one
        # slug is declared rather than run; 3.12 runs in phase 3 (`collect_system_crd_webhooks`),
        # and the other ten all ran here.
        self.assertEqual(
            {c["check"] for c in entries[0]["commands"]},
            set(pr.SEVERITY) - {pr.UPGRADE_BLOCKED_CHECK, pr.SYSTEM_CRD_WEBHOOK_CHECK},
        )
        self.assertEqual(entries[0]["checks_not_applicable"], [{"check": pr.UPGRADE_BLOCKED_CHECK, "reason": pr.NOT_BEHIND_REASON}])

    def test_an_unjudged_baseline_check_is_left_out_of_commands(self):
        """`collect_one_cluster` drops a slug whose roster the baseline lacks,
        and this re-added both baseline checks whenever the server config was
        read, so the manifest recorded them as run and clean all the same."""
        raw = server_config()
        raw["channels"][0]["validVersions"] = []
        raw["validMasterVersions"] = []
        raw["validImageTypes"] = []
        responses = {
            "clusters list": run_of(0, json.dumps([cluster()])),
            "get-server-config": run_of(0, json.dumps(raw)),
        }
        entries = collect_both("acme", run=self.fake_run(responses), now=NOW)
        checks = {c["check"] for c in entries[0]["commands"]}
        self.assertNotIn("master-behind", checks)
        self.assertNotIn("stale-image-type", checks)

    def test_an_unparseable_master_version_leaves_the_version_checks_out_of_commands(self):
        """`check_master_behind`, `check_pool_skew` and the spread all skip a
        master version they cannot parse, and the manifest still listed their
        slugs as run: in `commands`, no candidate reads as clean."""
        for label, master in (("absent", None), ("new-shape", "1.31")):
            with self.subTest(master=label):
                c = cluster(master=master)
                if master is None:
                    del c["currentMasterVersion"]
                responses = {
                    "clusters list": run_of(0, json.dumps([c])),
                    "get-server-config": run_of(0, json.dumps(server_config())),
                }
                entries = collect_both("acme", run=self.fake_run(responses), now=NOW)
                checks = {cmd["check"] for cmd in entries[0]["commands"]}
                self.assertEqual(checks & {"master-behind", "pool-skew", "fleet-spread"}, set())
                self.assertIn("stale-image-type", checks)
                self.assertIn("no-channel", checks)

    def test_a_pool_the_version_checks_cannot_read_leaves_its_check_out_of_commands(self):
        """The master parses, so the cluster-level rule keeps `pool-skew`; a
        pool the check skipped would still have read as judged and clean."""
        cases = (
            ("pool-skew", pool("odd", version="1.29")),
            ("stale-image-type", pool("bare", config={})),
        )
        for slug, unreadable in cases:
            with self.subTest(slug=slug):
                behind = pool("behind", version="1.27.3-gke.100", image_type="UBUNTU")
                c = cluster(node_pools=[pool(), behind, unreadable])
                responses = {
                    "clusters list": run_of(0, json.dumps([c])),
                    "get-server-config": run_of(0, json.dumps(server_config())),
                }
                entry = collect_both("acme", run=self.fake_run(responses), now=NOW)[0]
                self.assertNotIn(slug, {cmd["check"] for cmd in entry["commands"]})
                self.assertNotIn(slug, {cand["check"] for cand in entry["candidates"]})
                self.assertIn("no-channel", {cmd["check"] for cmd in entry["commands"]})

    def test_a_pool_mid_upgrade_does_not_cost_pool_skew_its_slug(self):
        """`check_pool_skew` leaves a reconciling pool out on purpose, so its
        version is not one the check needed to read."""
        c = cluster(node_pools=[pool(), pool("moving", version="", status="RECONCILING")])
        responses = {
            "clusters list": run_of(0, json.dumps([c])),
            "get-server-config": run_of(0, json.dumps(server_config())),
            "recommender insights list": run_of(0, "[]"),
        }
        entry = collect_both("acme", run=self.fake_run(responses), now=NOW)[0]
        self.assertIn("pool-skew", {cmd["check"] for cmd in entry["commands"]})

    def test_clusters_list_failure_is_recorded_as_a_gate_failed_project(self):
        """Returning [] dropped the project out of the manifest, where it read
        as a project holding no clusters rather than one nobody could
        enumerate — so nothing held the document to those clusters and the run
        published a fleet verdict over a fleet it had not seen."""
        entries = collect_both("acme", run=self.fake_run({"clusters list": run_of(1, "", "denied")}), now=NOW)
        self.assertEqual([e["name"] for e in entries], ["project/acme"])
        self.assertEqual(entries[0]["outcome"], "gate-failed")
        self.assertIn("denied", entries[0]["error"])
        self.assertIn("rc=1", entries[0]["error"])

    def test_a_readable_project_adds_no_project_entry(self):
        responses = {
            "clusters list": run_of(0, json.dumps([cluster()])),
            "get-server-config": run_of(0, json.dumps(server_config())),
        }
        entries = collect_both("acme", run=self.fake_run(responses), now=NOW)
        self.assertEqual([e for e in entries if e["name"].startswith("project/")], [])

    def test_every_cluster_publishes_the_mode(self):
        """The mode already silences four of the ten checks here, so this
        collector resolves it before writing a line — and then withheld it,
        leaving each stream to re-derive a fact it was holding."""
        responses = {
            "clusters list": run_of(0, json.dumps([cluster("ap", autopilot=True), cluster("std")])),
            "get-server-config": run_of(0, json.dumps(server_config())),
        }
        entries = collect_both("acme", run=self.fake_run(responses), now=NOW)
        self.assertEqual({short(e): e["autopilot"] for e in entries}, {"ap": True, "std": False})

    def test_the_project_level_entry_claims_no_mode(self):
        """A project is not a cluster. The gate-failed entry stands for a
        `clusters list` that never answered, so there is no mode to publish and
        a `false` there would read as a fleet of Standard clusters."""
        entries = collect_both("acme", run=self.fake_run({"clusters list": run_of(1, "", "denied")}), now=NOW)
        self.assertNotIn("autopilot", entries[0])

    def test_get_server_config_failure_drops_only_the_baseline_checks(self):
        c = cluster()
        responses = {
            "clusters list": run_of(0, json.dumps([c])),
            "get-server-config": run_of(1, "", "denied"),
            "recommender insights list": run_of(0, "[]"),
        }
        entries = collect_both("acme", run=self.fake_run(responses), now=NOW)
        self.assertEqual(entries[0]["outcome"], "collected")
        slugs = {cmd["check"] for cmd in entries[0]["commands"]}
        self.assertNotIn("master-behind", slugs)
        self.assertNotIn("stale-image-type", slugs)
        self.assertIn("pool-skew", slugs)

    def test_a_dirty_cluster_reports_findings(self):
        c = cluster(node_pools=[pool(auto_upgrade=False, auto_repair=False)])
        responses = {
            "clusters list": run_of(0, json.dumps([c])),
            "get-server-config": run_of(0, json.dumps(server_config())),
            "recommender insights list": run_of(0, "[]"),
        }
        entries = collect_both("acme", run=self.fake_run(responses), now=NOW)
        slugs = {cand["check"] for cand in entries[0]["candidates"]}
        self.assertIn("no-autoupgrade", slugs)
        self.assertIn("no-autorepair", slugs)

    def test_only_the_laggard_carries_the_fleet_spread_finding(self):
        clusters = [cluster(name="old", master="1.28.0-gke.1"), cluster(name="new", master="1.30.0-gke.1")]
        responses = {
            "clusters list": run_of(0, json.dumps(clusters)),
            "get-server-config": run_of(0, json.dumps(server_config())),
            "regions describe": EMPTY_REGION_QUOTAS,
            "instance-groups managed list": run_of(0, "[]"),
        }
        entries = collect_both("acme", run=self.fake_run(responses), now=NOW)
        pr.attach_fleet_spread(entries)
        old_entry = next(e for e in entries if short(e) == "old")
        new_entry = next(e for e in entries if short(e) == "new")
        self.assertIn("fleet-spread", {c["check"] for c in old_entry["candidates"]})
        self.assertNotIn("fleet-spread", {c["check"] for c in new_entry["candidates"]})

    def test_both_clusters_record_the_fleet_spread_command(self):
        """§3.3 emits one finding, but it reads every cluster to get there.

        The clean-fleet half of this is the one that used to be wrong: a fleet
        with no spread produced no hit, so no cluster recorded the command, and
        §6 scored `fleet-spread` as never run on all of them."""
        spread = [cluster(name="old", master="1.28.0-gke.1"), cluster(name="new", master="1.30.0-gke.1")]
        tight = [cluster(name="a", master="1.30.0-gke.1"), cluster(name="b", master="1.30.1-gke.2")]
        for label, clusters in (("spread", spread), ("tight", tight)):
            with self.subTest(fleet=label):
                responses = {
                    "clusters list": run_of(0, json.dumps(clusters)),
                    "get-server-config": run_of(0, json.dumps(server_config())),
                }
                entries = collect_both("acme", run=self.fake_run(responses), now=NOW)
                for entry in entries:
                    self.assertIn("fleet-spread", {c["check"] for c in entry["commands"]})

    def test_a_clean_fleet_reports_no_coverage_gap_for_fleet_spread(self):
        """End-to-end: §6's arithmetic over a tight fleet, which is the shape
        every healthy run of this audit takes."""
        clusters = [cluster(name="a"), cluster(name="b")]
        responses = {
            "clusters list": run_of(0, json.dumps(clusters)),
            "get-server-config": run_of(0, json.dumps(server_config())),
            "regions describe": EMPTY_REGION_QUOTAS,
            "instance-groups managed list": run_of(0, "[]"),
        }
        entries = collect_both("acme", run=self.fake_run(responses), now=NOW)
        pr.collect_system_crd_webhooks("acme", entries, run=self.fake_run(responses))
        roster = set(audit_report.audit_target_checks("security-patch-orchestrator", "a"))
        for entry in entries:
            self.assertEqual(entry["candidates"], [])
            declared = {c["check"] for c in entry["checks_not_applicable"]}
            self.assertEqual(roster - {c["check"] for c in entry["commands"]} - declared, set())

    def test_the_sop_spells_an_unreadable_project_the_way_the_manifest_does(self):
        """The SOP told the worker to write `<project>/*` and the collector
        writes `project/<project>`, so the cross-check refused every document
        that followed the instruction: a run that hit one unreadable project
        could not publish at all. Derive the spelling from the collector rather
        than restating it, so moving the f-string moves this assertion too."""
        sop = os.path.join(os.path.dirname(__file__), "..", "..", "..", "governance", "security_patch_orchestrator_sop.md")
        if not os.path.exists(sop):  # not shipped alongside the skill at runtime
            self.skipTest(f"{sop} not present")
        with open(sop, encoding="utf-8") as handle:
            body = handle.read()
        entries = collect_both("acme", run=self.fake_run({"clusters list": run_of(1, "", "denied")}), now=NOW)
        template = entries[0]["name"].replace("acme", "<project>")
        self.assertIn(f'"cluster": "{template}"', body)
        self.assertNotIn("<project>/*", body)


class CollectFleetTest(unittest.TestCase):
    def setUp(self):
        self.unmodelled_calls: list[list[str]] = []

    class _UnmodelledCallError(AssertionError):
        pass

    def unmodelled(self, argv):
        """What a stub does with a call the fixture did not model: record it
        for `fleet()` to fail on, then raise as before. The raise alone is no
        guard on a reporter invocation: `collect_fleet`'s phase-2 fallback
        catches the `AssertionError` and files the cluster under
        `UNEVALUATED_PHASE_CRASHED`, with every other assertion in the test
        intact. `collect_both` has no such fallback, so the direct callers in
        `UpgradeBlockedTest` need none of this."""
        self.unmodelled_calls.append(list(argv))
        raise self._UnmodelledCallError(f"unexpected call: {argv}")

    def fleet(self, *args, crash_planted=False, default_quotas=True, **kwargs):
        """`pr.collect_fleet`, then the guard the stubs cannot enforce alone:
        no unmodelled call was made, and no cluster carries the phase-2 crash
        reason unless the test planted the crash."""
        if default_quotas and "run" in kwargs:
            kwargs["run"] = _with_default_quotas(kwargs["run"])
        caller_run = kwargs.get("run")
        if caller_run is not None:
            def wrapped_run(argv, **run_kwargs):
                if list(argv[:4]) == ["gcloud", "recommender", "insights", "list"]:
                    before = len(self.unmodelled_calls)
                    try:
                        return caller_run(argv, **run_kwargs)
                    except self._UnmodelledCallError:
                        # Existing tests that do not stub DiagnosisInsight get an empty list
                        # without tripping self.unmodelled, while tests that DO stub or assert
                        # on it keep their own response / AssertionError intact.
                        del self.unmodelled_calls[before:]
                        return run_of(0, "[]")
                return caller_run(argv, **run_kwargs)

            kwargs["run"] = wrapped_run
        manifest = pr.collect_fleet(*args, **kwargs)
        self.assertEqual(self.unmodelled_calls, [])
        if not crash_planted:
            crashed = [
                c["name"]
                for c in manifest["clusters"]
                if any(PHASE_CRASHED_PREFIX in u.get("reason", "") for u in c.get("checks_unevaluated") or [])
            ]
            self.assertEqual(crashed, [])
        return manifest

    def test_project_override_skips_discovery(self):
        def run(argv, **kwargs):
            if "clusters" in argv and "list" in argv:
                return run_of(0, json.dumps([cluster()]))
            if "get-server-config" in argv:
                return run_of(0, json.dumps(server_config()))
            if list(argv[:4]) == ["gcloud", "recommender", "insights", "list"]:
                return run_of(0, "[]")
            self.unmodelled(argv)

        manifest = self.fleet("acme-only", run=run, now=NOW)
        read = [c for c in manifest["clusters"] if c["name"] != pr.UNENUMERATED_PROJECTS_TARGET]
        self.assertEqual({c["project"] for c in read}, {"acme-only"})
        self.assertEqual(manifest["audit"], "security-patch-orchestrator")

    def test_a_scoped_run_says_it_never_looked_at_the_rest_of_the_fleet(self):
        """`--project` skips discovery, so without a row saying so the manifest
        reads as a fleet of one project and `finish` resolves every ledger
        finding on a cluster in any other. §3.3's spread is also measured
        across the one project only."""

        def run(argv, **kwargs):
            if "clusters" in argv and "list" in argv:
                return run_of(0, json.dumps([cluster()]))
            if "get-server-config" in argv:
                return run_of(0, json.dumps(server_config()))
            if list(argv[:4]) == ["gcloud", "recommender", "insights", "list"]:
                return run_of(0, "[]")
            self.unmodelled(argv)

        manifest = self.fleet("acme-only", run=run, now=NOW)
        by_name = {short(c): c for c in manifest["clusters"]}
        entry = by_name["project/UNENUMERATED_PROJECTS"]
        self.assertEqual(entry["outcome"], "gate-failed")
        self.assertIn("--project", entry["error"])
        self.assertIn("acme-only", entry["error"])
        self.assertNotIn("error", manifest)

    def test_a_project_the_sweep_cannot_read_stays_in_scope_as_gate_failed(self):
        # Dropping a project whose `clusters list` fails means a project nobody
        # could enumerate leaves no trace in the manifest at all.
        def run(argv, **kwargs):
            if argv[:3] == ["gcloud", "config", "get-value"]:
                return run_of(0, "base\n")
            if argv[:3] == ["gcloud", "projects", "list"]:
                return run_of(0, "base\nforbidden\n")
            if "clusters" in argv and "list" in argv:
                if "forbidden" in argv:
                    return run_of(1, "", "PERMISSION_DENIED: container.clusters.list")
                return run_of(0, json.dumps([cluster()]))
            if "get-server-config" in argv:
                return run_of(0, json.dumps(server_config()))
            if list(argv[:4]) == ["gcloud", "recommender", "insights", "list"]:
                return run_of(0, "[]")
            self.unmodelled(argv)

        manifest = self.fleet(run=run, now=NOW)
        by_name = {short(c): c for c in manifest["clusters"]}
        self.assertIn("project/forbidden", by_name)
        self.assertEqual(by_name["project/forbidden"]["outcome"], "gate-failed")
        self.assertIn("PERMISSION_DENIED", by_name["project/forbidden"]["error"])

    def test_one_project_crashing_costs_that_project_and_no_other(self):
        """`future.result()` re-raises, and the SOP redirects this collector's
        stdout into the manifest — so an unmodelled exception on one project
        used to leave a zero-byte file and lose the whole fleet. Only a failed
        `clusters list` was modelled; a `TypeError` off an unexpected API shape
        was not."""
        boom_calls = []

        def run(argv, **kwargs):
            if argv[:3] == ["gcloud", "config", "get-value"]:
                return run_of(0, "base\n")
            if argv[:3] == ["gcloud", "projects", "list"]:
                return run_of(0, "base\nboom\n")
            if "clusters" in argv and "list" in argv:
                if "boom" in argv:
                    boom_calls.append(argv)
                    raise TypeError("unsupported operand type(s) for /: 'str' and 'str'")
                return run_of(0, json.dumps([cluster()]))
            if "get-server-config" in argv:
                return run_of(0, json.dumps(server_config()))
            if list(argv[:4]) == ["gcloud", "recommender", "insights", "list"]:
                return run_of(0, "[]")
            self.unmodelled(argv)

        manifest = self.fleet(run=run, now=NOW)
        by_name = {short(c): c for c in manifest["clusters"]}
        self.assertEqual(by_name["project/boom"]["outcome"], "gate-failed")
        self.assertIn("TypeError", by_name["project/boom"]["error"])
        self.assertIn("base", {c["project"] for c in manifest["clusters"]})

    def test_the_spread_is_measured_across_projects_not_within_one(self):
        """§3.3 is "across all audited clusters", and computing it inside the
        per-project worker made it neither: a fleet whose two minors live in
        two projects reported nothing, and a fleet spread across three
        reported it three times with three different laggards."""

        def run(argv, **kwargs):
            if argv[:3] == ["gcloud", "config", "get-value"]:
                return run_of(0, "old-proj\n")
            if argv[:3] == ["gcloud", "projects", "list"]:
                return run_of(0, "old-proj\nnew-proj\n")
            if "clusters" in argv and "list" in argv:
                master = "1.28.0-gke.1" if "old-proj" in argv else "1.30.0-gke.1"
                name = "old" if "old-proj" in argv else "new"
                return run_of(0, json.dumps([cluster(name=name, master=master)]))
            if "get-server-config" in argv:
                return run_of(0, json.dumps(server_config(valid_versions=["1.28.0-gke.1", "1.30.0-gke.1"])))
            if REPORTER_NEEDLE in " ".join(argv):
                return NO_REPORTER
            self.unmodelled(argv)

        manifest = self.fleet(run=run, now=NOW)
        by_name = {short(c): c for c in manifest["clusters"]}
        self.assertIn("fleet-spread", {c["check"] for c in by_name["old"]["candidates"]})
        self.assertNotIn("fleet-spread", {c["check"] for c in by_name["new"]["candidates"]})
        self.assertNotIn("_master_version", by_name["old"])
        self.assertNotIn("_status", by_name["old"])

    def test_same_named_clusters_in_two_projects_stay_two_targets(self):
        """`audit_report._vouching_clusters` keys on the manifest name, so two
        bare `seeded-b` entries collapse into one. Every name is qualified, and
        the candidate's `object` keeps the bare resource."""

        def run(argv, **kwargs):
            if argv[:3] == ["gcloud", "config", "get-value"]:
                return run_of(0, "a\n")
            if argv[:3] == ["gcloud", "projects", "list"]:
                return run_of(0, "a\nb\n")
            if "clusters" in argv and "list" in argv:
                return run_of(0, json.dumps([cluster(name="seeded-b", channel="")]))
            if "get-server-config" in argv:
                return run_of(0, json.dumps(server_config()))
            if list(argv[:4]) == ["gcloud", "recommender", "insights", "list"]:
                return run_of(0, "[]")
            self.unmodelled(argv)

        manifest = self.fleet(run=run, now=NOW)
        names = sorted(c["name"] for c in manifest["clusters"])
        self.assertEqual(names, ["a/us-central1/seeded-b", "b/us-central1/seeded-b"])
        for entry in manifest["clusters"]:
            self.assertEqual({c["object"] for c in entry["candidates"]}, {"Cluster/seeded-b"})

    def test_qualifying_the_cluster_name_needed_an_id_scheme_bump(self):
        """The qualified name is the `cluster` segment of every finding id, so
        each patch finding is re-spelled on its first run under the collector.
        Without a new `ID_SCHEME` the delta reads the rename as a fix: every
        open finding announced resolved, re-filed as new, and its remediation
        pull request closed as stale."""

        def fid(cluster_name):
            return audit_report.derive_finding_id(
                {"check": "master-behind", "cluster": cluster_name, "namespace": "", "object": "Cluster/seeded-b"}
            )

        self.assertNotEqual(fid("seeded-b"), fid(pr.target_name("p", "us-central1-a", "seeded-b")))
        self.assertGreaterEqual(audit_report.ID_SCHEME, 4)

    def test_a_cluster_section_one_skips_is_not_marked_collected(self):
        """§1.5 skips a PROVISIONING/STOPPING/ERROR or alpha cluster, and the
        collector marks it `out-of-scope`, which goes in neither scope list. It
        used to mark it `collected`, which `cross_check_manifest` holds to
        `scope.clusters`, so on a fleet holding one such cluster the run could
        not publish whichever list the model chose."""
        clusters = [
            cluster(name="fine"),
            cluster(name="mid-flight", status="PROVISIONING"),
            cluster(name="going", status="STOPPING"),
            cluster(name="broken", status="ERROR"),
            cluster(name="alpha", enableKubernetesAlpha=True),
        ]
        responses = {
            "clusters list": run_of(0, json.dumps(clusters)),
            "get-server-config": run_of(0, json.dumps(server_config())),
            "regions describe": EMPTY_REGION_QUOTAS,
            "instance-groups managed list": run_of(0, "[]"),
        }

        def run(argv, **kwargs):
            joined = " ".join(argv)
            for needle, result in responses.items():
                if needle in joined:
                    return result
            raise AssertionError(f"unstubbed command: {joined}")

        by_name = {short(e): e for e in pr.collect_project("acme", run=run, now=NOW)}
        self.assertEqual(by_name["fine"]["outcome"], "collected")
        for name in ("mid-flight", "going", "broken", "alpha"):
            with self.subTest(cluster=name):
                self.assertEqual(by_name[name]["outcome"], "out-of-scope")
                self.assertNotIn("candidates", by_name[name])
                self.assertGreater(len(by_name[name]["error"]), 16)

    def test_a_project_with_no_clusters_is_left_out_rather_than_gate_failed(self):
        # The other half of the same distinction: an empty list is an answer,
        # and a project that genuinely holds no clusters owes this audit
        # nothing. Only a failed read is a loss worth recording.
        def run(argv, **kwargs):
            if argv[:3] == ["gcloud", "config", "get-value"]:
                return run_of(0, "base\n")
            if argv[:3] == ["gcloud", "projects", "list"]:
                return run_of(0, "base\nempty\n")
            if "clusters" in argv and "list" in argv:
                if "empty" in argv:
                    return run_of(0, "[]")
                return run_of(0, json.dumps([cluster()]))
            if "get-server-config" in argv:
                return run_of(0, json.dumps(server_config()))
            if list(argv[:4]) == ["gcloud", "recommender", "insights", "list"]:
                return run_of(0, "[]")
            self.unmodelled(argv)

        manifest = self.fleet(run=run, now=NOW)
        self.assertEqual({c["project"] for c in manifest["clusters"]}, {"base"})


    def discovering(self, *, base="base", listing=(0, "base\n"), clusters=None):
        clusters = clusters or {}

        def run(argv, **kwargs):
            if argv[:3] == ["gcloud", "config", "get-value"]:
                return run_of(0, f"{base}\n") if base else run_of(1, "", "unset")
            if argv[:3] == ["gcloud", "projects", "list"]:
                rc, out = listing
                return run_of(rc, out, "" if rc == 0 else "PERMISSION_DENIED: resourcemanager.projects.list")
            if "clusters" in argv and "list" in argv:
                project = argv[argv.index("--project") + 1]
                return clusters.get(project, run_of(0, json.dumps([cluster(name=f"{project}-c")])))
            if "get-server-config" in argv:
                return run_of(0, json.dumps(server_config()))
            if "regions" in argv and "describe" in argv:
                return EMPTY_REGION_QUOTAS
            if "instance-groups" in argv and "managed" in argv and "list" in argv:
                return run_of(0, "[]")
            if list(argv[:4]) == ["gcloud", "recommender", "insights", "list"]:
                return run_of(0, "[]")
            self.unmodelled(argv)

        return run

    def test_a_collected_entry_keeps_the_cluster_status_for_the_config_connector_read(self):
        """`_status` is removed before the manifest prints; the Config
        Connector read still needs the status to skip a cluster that is not
        running."""
        run = self.discovering(clusters={"base": run_of(0, json.dumps([cluster(name="base-c", status="RECONCILING")]))})
        manifest = pr.collect_fleet(run=run, now=NOW, max_workers=1)
        [entry] = [e for e in manifest["clusters"] if e["outcome"] == "collected"]
        self.assertEqual(entry[pr.kcc_health.CLUSTER_STATUS_FIELD], "RECONCILING")
        self.assertNotIn("_status", entry)

    def test_a_project_with_the_api_disabled_reads_as_empty(self):
        """A project whose Kubernetes Engine API is off cannot hold a cluster;
        treating its failed listing as a lost project makes every non-GKE
        project the credential sees a coverage gap on every run."""
        disabled = run_of(1, "", "ERROR: SERVICE_DISABLED: Kubernetes Engine API has not been used in project 42")
        run = self.discovering(listing=(0, "base\nnogke\n"), clusters={"nogke": disabled})
        manifest = self.fleet(run=run, now=NOW)
        self.assertEqual({c["project"] for c in manifest["clusters"]}, {"base"})
        self.assertNotIn("error", manifest)

    def test_a_listing_some_zones_did_not_answer_keeps_its_clusters_and_says_so(self):
        partial = run_of(0, json.dumps([cluster()]), "WARNING: The following zones did not respond: us-east1-b.")
        run = self.discovering(clusters={"base": partial})
        entries = self.fleet(run=run, now=NOW)["clusters"]
        self.assertEqual([e["outcome"] for e in entries if e["project"] == "base"].count("collected"), 1)
        (row,) = [e for e in entries if e["outcome"] == "gate-failed"]
        self.assertEqual(row["name"], "project/base")
        self.assertIn("us-east1-b", row["error"])

    def test_a_failed_project_listing_leaves_an_unenumerated_row(self):
        run = self.discovering(listing=(1, ""))
        manifest = self.fleet(run=run, now=NOW)
        by_name = {short(c): c for c in manifest["clusters"]}
        self.assertEqual(by_name["project/UNENUMERATED_PROJECTS"]["outcome"], "gate-failed")
        self.assertIn("PERMISSION_DENIED", by_name["project/UNENUMERATED_PROJECTS"]["error"])
        self.assertEqual(by_name["base-c"]["outcome"], "collected")
        self.assertNotIn("error", manifest)

    def test_a_filtered_project_listing_leaves_an_unenumerated_row(self):
        """rc 0 without the active project in its own output: the listing is
        filtered, so the fleet is short by projects nobody can name."""
        run = self.discovering(listing=(0, "other\n"))
        by_name = {short(c): c for c in self.fleet(run=run, now=NOW)["clusters"]}
        self.assertIn("filtered", by_name["project/UNENUMERATED_PROJECTS"]["error"])
        self.assertIn("base-c", by_name)
        self.assertIn("other-c", by_name)

    def test_a_complete_listing_leaves_no_unenumerated_row(self):
        run = self.discovering(listing=(0, "base\nother\n"))
        names = [short(c) for c in self.fleet(run=run, now=NOW)["clusters"]]
        self.assertNotIn("project/UNENUMERATED_PROJECTS", names)
        self.assertEqual(sorted(names), ["base-c", "other-c"])

    def test_no_project_at_all_is_a_top_level_error(self):
        run = self.discovering(base="", listing=(1, ""))
        manifest = self.fleet(run=run, now=NOW)
        self.assertIn("project discovery failed", manifest["error"])
        self.assertEqual(manifest["clusters"], [])

    def test_every_project_failing_is_a_top_level_error(self):
        denied = run_of(1, "", "PERMISSION_DENIED: container.clusters.list")
        run = self.discovering(listing=(0, "base\nother\n"), clusters={"base": denied, "other": denied})
        manifest = self.fleet(run=run, now=NOW)
        self.assertIn("no cluster could be read", manifest["error"])

    def test_a_failed_project_beside_one_holding_only_out_of_scope_clusters(self):
        """The answering project listed a cluster, so "held none" was false
        about a manifest that carries its out-of-scope entry."""
        denied = run_of(1, "", "PERMISSION_DENIED: container.clusters.list")
        provisioning = run_of(0, json.dumps([cluster(name="new", status="PROVISIONING")]))
        run = self.discovering(listing=(0, "base\nother\n"), clusters={"base": denied, "other": provisioning})
        manifest = self.fleet(run=run, now=NOW)
        self.assertIn("no cluster could be read", manifest["error"])
        self.assertIn("no auditable cluster (1 out of scope)", manifest["error"])
        self.assertNotIn("held none", manifest["error"])
        self.assertIn("out-of-scope", {c["outcome"] for c in manifest["clusters"]})

    def test_main_prints_the_sweep_when_the_time_budget_is_spent(self):
        """The Config Connector reads stop at the collector's time budget, and
        the manifest of the sweep prints with `kcc_unread` on each entry."""
        manifest = {"clusters": [{"name": "acme/us-central1/hub", "project": "acme", "location": "us-central1", "outcome": "collected", "candidates": []}]}

        out = io.StringIO()
        with mock.patch.object(pr, "collect_fleet", return_value=manifest), mock.patch.object(pr.kcc_health, "RUN_DEADLINE_S", 0):
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                pr.main(["--config-connector"])
        entry = json.loads(out.getvalue())["clusters"][0]
        self.assertEqual(entry["candidates"], [])
        self.assertIn("time budget", entry["kcc_unread"])

    def test_main_reads_no_config_connector_without_the_flag(self):
        """The chat route runs this collector without `--config-connector`:
        only `finish` uses the read, so nothing reads it there."""
        manifest = {"clusters": [{"name": "acme/us-central1/hub", "project": "acme", "location": "us-central1", "outcome": "collected", "candidates": []}]}
        out = io.StringIO()
        with mock.patch.object(pr, "collect_fleet", return_value=manifest), mock.patch.object(pr.kcc_health, "annotate_manifest") as annotate:
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                pr.main([])
        annotate.assert_not_called()
        entry = json.loads(out.getvalue())["clusters"][0]
        self.assertNotIn("kcc_unread", entry)
        self.assertNotIn("kcc_unready", entry)

    def test_main_reads_config_connector_while_an_audit_run_is_in_flight(self):
        """The live run never passed `--config-connector`. The read must not
        depend on the model copying the flag: while `start`'s in-flight note
        of this stream is there, `main` reads without it, and the manifest
        says why (`config_connector_read`)."""
        import contextlib as _contextlib  # noqa: PLC0415
        import io as _io  # noqa: PLC0415
        import tempfile as _tempfile  # noqa: PLC0415
        from unittest import mock as _mock  # noqa: PLC0415

        def run(argv, scratch, note):
            manifest = {"clusters": [{"name": "acme/us-central1/hub", "project": "acme", "location": "us-central1",
                                       "outcome": "collected", "candidates": []}]}
            if note:
                Path(scratch, f"inflight_{pr.AUDIT_ID}.json").write_text("{}", encoding="utf-8")
            out = _io.StringIO()
            with _mock.patch.dict(os.environ, {"FLEET_AUDIT_SCRATCH_DIR": scratch}), _mock.patch.object(
                pr, "collect_fleet", return_value=manifest
            ), _mock.patch.object(pr.kcc_health, "annotate_manifest") as annotate:
                with _contextlib.redirect_stdout(out), _contextlib.redirect_stderr(_io.StringIO()):
                    pr.main(argv)
            return annotate.called, json.loads(out.getvalue())["config_connector_read"]

        for argv, note, expected in (([], True, (True, "in-flight")), ([], False, (False, False)),
                                     (["--config-connector"], False, (True, "flag"))):
            with self.subTest(argv=argv, note=note), _tempfile.TemporaryDirectory() as scratch:
                self.assertEqual(run(argv, scratch, note), expected)

    def test_main_adds_the_config_connector_read_before_it_prints(self):
        """A patch fix can edit a `ContainerCluster` or `ContainerNodePool`
        declaration, so `main` puts `kcc_health`'s keys on the manifest."""
        manifest = {"clusters": [{"name": "acme/us-central1/hub", "project": "acme", "location": "us-central1", "outcome": "collected", "candidates": []}]}

        def annotate(found, *, mapper, deadline, **kwargs):
            self.assertGreater(deadline, 0)
            # Only the kinds this stream's findings can own: from the agent, all
            # ~230 kinds do not fit the time budget.
            self.assertEqual(kwargs["kinds"], pr.kcc_health.CONTAINER_KINDS)
            found["clusters"][0]["kcc_unread"] = "".join(mapper(lambda entry: entry["name"], found["clusters"]))

        out = io.StringIO()
        with mock.patch.object(pr, "collect_fleet", return_value=manifest), mock.patch.object(pr.kcc_health, "annotate_manifest", side_effect=annotate):
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                pr.main(["--config-connector"])
        self.assertEqual(json.loads(out.getvalue())["clusters"][0]["kcc_unread"], "acme/us-central1/hub")

    def test_main_exits_non_zero_on_a_manifest_error_and_still_prints_it(self):
        run = self.discovering(base="", listing=(1, ""))
        real = pr.collect_fleet
        out = io.StringIO()
        with mock.patch.object(pr, "collect_fleet", lambda project=None: real(project, run=run, now=NOW)):
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                rc = pr.main([])
        self.assertEqual(rc, 1)
        self.assertIn("error", json.loads(out.getvalue()))


class CandidateSummaryTest(unittest.TestCase):
    def test_counts_candidates_per_check_and_caps_the_names(self):
        count = pr.SUMMARY_MAX_CLUSTER_NAMES + 2
        manifest = {
            "clusters": [{"name": f"c{i}", "outcome": "collected", "candidates": [{"check": "no-notifications"}]} for i in range(count)]
            + [{"name": "project/x", "outcome": "gate-failed"}]
        }
        head, _ = pr.candidate_summary(manifest)
        self.assertIn(f"{count} cluster(s) collected, 1 project(s) unread; {count} candidate(s)", head)
        self.assertIn(f"no-notifications: {count}", head)
        self.assertIn("and 2 more", head)

    def test_the_unenumerated_row_is_not_counted_as_a_project(self):
        manifest = {
            "clusters": [
                {"name": "c", "outcome": "collected", "candidates": []},
                {"name": pr.UNENUMERATED_PROJECTS_TARGET, "outcome": "gate-failed"},
            ]
        }
        self.assertEqual(
            pr.candidate_summary(manifest),
            ["1 cluster(s) collected, project list incomplete; 0 candidate(s) to report"],
        )

    def test_a_clean_fleet_is_one_line(self):
        manifest = {"clusters": [{"name": "c", "outcome": "collected", "candidates": []}]}
        self.assertEqual(pr.candidate_summary(manifest), ["1 cluster(s) collected; 0 candidate(s) to report"])


class AutopilotNodePoolChecksTest(unittest.TestCase):
    """The four node-pool checks on an Autopilot cluster: they run.

    They used to be declared `checks_not_applicable`, each with a reason saying
    the field was not there to read. It is. `clusters list` returns Autopilot
    node pools with `version`, `config.imageType`, and a `management` block
    populated -- five pools per cluster on the fleet measured 2026-09-05 -- so
    the question these checks ask does arise on Autopilot and the API answers
    it. Autopilot removes the knob, not the reading, and an audit that skips
    the read is asserting the platform's guarantee rather than verifying it.
    """

    POOL_CHECKS = ("pool-skew", "no-autoupgrade", "no-autorepair", "stale-image-type")

    def collect(self, *, autopilot, server_config_rc=0, node_pools=None, master="1.30.5-gke.100"):
        responses = {
            "clusters list": run_of(0, json.dumps([cluster(autopilot=autopilot, master=master, node_pools=node_pools)])),
            "get-server-config": run_of(server_config_rc, json.dumps(server_config()) if server_config_rc == 0 else "", "denied"),
            REPORTER_NEEDLE: NO_REPORTER,
        }

        def run(argv, **kwargs):
            joined = " ".join(argv)
            for needle, result in responses.items():
                if needle in joined:
                    return result
            raise AssertionError(f"unstubbed command: {joined}")

        entries = collect_both("acme", run=run, now=NOW)
        entry = entries[0]
        # Autopilot clusters declare 3.12 (`upgrade-surge-quota-insufficient`)
        # inapplicable (Google manages surge quota), and current clusters declare
        # 3.11 (`upgrade-blocked`) inapplicable -- never any of the ten metadata
        # checks, and no slug is both run and declared.
        ran = {c["check"] for c in entry["commands"]}
        declared = {c["check"] for c in entry.get("checks_not_applicable") or []}
        self.assertLessEqual(declared, {pr.UPGRADE_BLOCKED_CHECK, pr.SURGE_QUOTA_CHECK})
        self.assertEqual(declared & ran, set())
        return entry, ran

    def test_autopilot_runs_all_four_pool_checks(self):
        # The four node-pool metadata checks run on Autopilot as on a standard cluster.
        _, ran = self.collect(autopilot=True)
        self.assertTrue(set(self.POOL_CHECKS) <= ran)

    def test_a_standard_cluster_is_treated_identically(self):
        """All ten metadata checks produce the same disposition on Autopilot and
        Standard; only 3.12 (`upgrade-surge-quota-insufficient`) diverges because
        Google manages Autopilot surge quota."""
        _, ap_ran = self.collect(autopilot=True)
        _, std_ran = self.collect(autopilot=False)
        self.assertEqual(ap_ran, std_ran - {pr.SURGE_QUOTA_CHECK})
        self.assertIn(pr.SURGE_QUOTA_CHECK, std_ran)
        self.assertNotIn(pr.SURGE_QUOTA_CHECK, ap_ran)

    def test_the_checks_actually_read_the_autopilot_fields(self):
        """The point of running them. If GKE ever returns a pool with
        auto-upgrade off, a deprecated image, or a minor's worth of version
        skew, an Autopilot cluster is where nobody is looking -- so each of the
        three must produce a finding from data the old code declined to read.
        """
        pools = [pool(
            "ap-pool-1",
            version="1.28.5-gke.100",  # two minors behind the 1.30.5 control plane
            auto_upgrade=False,
            auto_repair=False,
            image_type="UBUNTU",  # deprecated, and absent from validImageTypes
        )]
        entry, _ = self.collect(autopilot=True, node_pools=pools)
        found = {c["check"] for c in entry["candidates"]}
        self.assertTrue({"pool-skew", "no-autoupgrade", "no-autorepair", "stale-image-type"} <= found)

    def test_a_healthy_autopilot_cluster_still_reports_nothing(self):
        """Running the checks must not manufacture findings out of the normal
        Autopilot shape -- otherwise this trades four honest n/a entries for
        four per-cluster false positives across the fleet."""
        entry, _ = self.collect(autopilot=True)
        found = {c["check"] for c in entry["candidates"]}
        self.assertEqual(found & set(self.POOL_CHECKS), set())

    def test_an_autopilot_rollout_one_patch_behind_is_not_a_finding(self):
        """The one way an Autopilot pool innocently trails its control plane:
        Google upgrades the control plane first and rolls nodes over the days
        after. `check_pool_skew` already excluded that case for Standard; it is
        what makes running the check on Autopilot safe rather than noisy."""
        pools = [pool("ap-pool-1", version="1.30.4-gke.100")]
        entry, _ = self.collect(autopilot=True, node_pools=pools)
        self.assertNotIn("pool-skew", {c["check"] for c in entry["candidates"]})

    def test_a_missing_baseline_is_a_gap_for_both_baseline_checks(self):
        """`stale-image-type` needs the location roster to judge an image
        against, so a failed `get-server-config` leaves it unread -- a real
        coverage gap, and no longer excused as inapplicable."""
        _, ran = self.collect(autopilot=True, server_config_rc=1)
        self.assertNotIn("stale-image-type", ran)

    def test_master_behind_stays_a_real_check_on_autopilot(self):
        """An Autopilot control plane has a version like any other, and when
        the baseline fails it is a genuine gap, not something to excuse."""
        _, ran = self.collect(autopilot=True)
        self.assertIn("master-behind", ran)
        _, ran_no_baseline = self.collect(autopilot=True, server_config_rc=1)
        self.assertNotIn("master-behind", ran_no_baseline)

    def test_the_run_list_accounts_for_the_whole_roster(self):
        """An Autopilot cluster owes a disposition for all thirteen checks: ten
        metadata checks ran rather than being excused, 3.11 is declared
        inapplicable on a current cluster, 3.12 is declared inapplicable
        because Google manages Autopilot surge quota, and 3.13 is declared
        inapplicable below GKE 1.35."""
        entry, ran = self.collect(autopilot=True)
        pr.collect_system_crd_webhooks("acme", [entry], run=lambda *a, **k: run_of(1, "", "unexpected"))
        roster = set(audit_report.AUDITS["security-patch-orchestrator"].checks)
        declared = {c["check"] for c in entry["checks_not_applicable"]}
        self.assertEqual(roster - ran, {pr.UPGRADE_BLOCKED_CHECK, pr.SURGE_QUOTA_CHECK, pr.SYSTEM_CRD_WEBHOOK_CHECK})
        self.assertEqual(declared, {pr.UPGRADE_BLOCKED_CHECK, pr.SURGE_QUOTA_CHECK, pr.SYSTEM_CRD_WEBHOOK_CHECK})


class UpgradeBlockedTest(unittest.TestCase):
    """§3.11: the join between a version finding and the fleet-upgrade-verification
    readiness grade, run by the collector so the manifest carries it."""

    BEHIND = "1.29.0-gke.100"
    CURRENT = "1.30.5-gke.100"

    @staticmethod
    def member(name, status="blocked", pdbs=None, skew=None, exclusions=None, read_error=None, gap=1, location="us-central1"):
        return {
            "project": "acme",
            "cluster": name,
            "location": location,
            "channel": "REGULAR",
            "target_version": "1.30.5-gke.100",
            "gap_minors": gap,
            "readiness": {
                "status": status,
                "read_error": read_error,
                "pdbs": {"blocking": pdbs or [], "scaled_to_zero": 0, "orphan": 0, "unmatched": 0, "evaluated": 1},
                "maintenance": {"blocking_exclusions": exclusions or []},
                "skew": {"applicable": True, "blocking": skew or [], "at_ceiling": [], "unknown": []},
            },
        }

    BUDGET = {
        "pdb": "seeded-upgrade/pinned-batch-runner",
        "namespace": "seeded-upgrade",
        "name": "pinned-batch-runner",
        "field": "maxUnavailable: 0",
        # The reporter's record shape, verified against a live run: dicts, not names.
        "workloads": [{"kind": "Deployment", "namespace": "seeded-upgrade", "name": "pinned-batch-runner"}],
        "expected_pods": 1,
        "disruptions_allowed": 0,
    }

    def setUp(self):
        # A scratch directory per test: the report path is deterministic, so
        # a file one test leaves behind is exactly the stale report the
        # collector must never read back in the next.
        self.scratch = tempfile.TemporaryDirectory(prefix="upgrade-blocked-")
        self.addCleanup(self.scratch.cleanup)
        self.env = mock.patch.dict(os.environ, {pr.SCRATCH_DIR_ENV: self.scratch.name})
        self.env.start()
        self.addCleanup(self.env.stop)

    @staticmethod
    def project(run, *, deadline=None):
        """`collect_both`, with the readiness deadline this suite varies."""
        if deadline is None:
            return collect_both("acme", run=run, now=NOW)
        runner = _with_default_quotas(run)
        entries = pr.collect_project("acme", run=runner, now=NOW)
        pr.collect_upgrade_blocked("acme", entries, run=runner, deadline=deadline, now=NOW)
        return entries

    def report_path(self, name="lag", location="us-central1"):
        return os.path.join(self.scratch.name, pr.READINESS_OUTPUT_FORMAT.format(project="acme", location=location, cluster=name))

    @staticmethod
    def unevaluated(entry):
        return {c["check"]: c["reason"] for c in entry.get("checks_unevaluated") or []}

    def collect(self, clusters, members=None, reporter_rc=0, write_report=True):
        """One project; the reporter stub writes `members` to the `--output`
        path the collector asked for, as the real one does."""
        self.calls = []

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps(clusters))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                self.calls.append(argv)
                if write_report:
                    with open(argv[argv.index("--output") + 1], "w", encoding="utf-8") as handle:
                        json.dump({"members": members or [], "errors": [], "narrowed_to": [argv[argv.index("--cluster") + 1]]}, handle)
                return run_of(reporter_rc, "", "" if reporter_rc == 0 else "one member unreadable")
            raise AssertionError(f"unstubbed command: {joined}")

        return {short(e): e for e in self.project(run)}

    @staticmethod
    def ran(entry):
        return {c["check"] for c in entry["commands"]}

    def test_a_behind_cluster_blocked_by_a_budget_is_a_critical_candidate(self):
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", pdbs=[self.BUDGET])])
        entry = by["lag"]
        self.assertIn("master-behind", self.ran(entry))
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        hits = [c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK]
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit["severity"], pr.CRITICAL)
        self.assertEqual(hit["object"], "Cluster/lag")
        self.assertIn("seeded-upgrade/pinned-batch-runner", hit["excerpt"])
        self.assertIn("maxUnavailable: 0", hit["excerpt"])
        self.assertIn("1 minor(s) behind", hit["impact"])
        self.assertIn("refuses eviction of Deployment/pinned-batch-runner", hit["impact"])
        self.assertNotIn("{", hit["impact"])
        self.assertIn("evicts Deployment/pinned-batch-runner anyway", hit["impact"])
        self.assertNotIn("checks_not_applicable", entry)

    # The per-entry readiness rules' blocks (`readiness.rule_blocking`, one row per
    # blocker with the registry's rule id and the rule's text), as the reporter writes
    # them: a load balancer draining longer than GKE waits per node (entry 21) and a
    # Node whose instance is gone (entry 22).
    DRAIN_RULE = {
        "rule": "lb-connection-draining",
        "entry": 21,
        "holds": ["node-pool"],
        "backend_service": "drain-timeout-seeded-b",
        "text": "BackendService drain-timeout-seeded-b drains for 720 s on pool(s) default-pool; GKE waits 600 s per node during an upgrade, so each surge node's drain times out; set the timeout at or under the wait: `gcloud compute backend-services update drain-timeout-seeded-b --global --connection-draining-timeout=600`",
    }
    ORPHAN_RULE = {
        "rule": "orphan-node-objects",
        "entry": 22,
        "holds": ["node-pool"],
        "node": "gke-lag-default-pool-aaaa-ghost",
        "text": "Node gke-lag-default-pool-aaaa-ghost names no instance in the project (providerID gce://acme/us-central1-a/gke-lag-default-pool-aaaa-ghost; Ready=Unknown; unschedulable=true): a pool upgrade waits on it; delete the Node object: `kubectl delete node gke-lag-default-pool-aaaa-ghost`",
    }

    STATUS_RULE = {
        "rule": "cluster-status-age",
        "entry": 24,
        "holds": ["cluster", "node-pool"],
        "text": "lag has been RECONCILING for 6d 3h on operation-1 (UPDATE_CLUSTER, RUNNING since 2026-10-14T00:00:00Z), past the 4h threshold; freeze changes",
    }

    # A rule that can block and could not read, as the fold writes `readiness.unknown` rows.
    ORPHAN_UNKNOWN = {
        "rule": "orphan-node-objects",
        "entry": 22,
        "can_block": True,
        "holds": ["node-pool"],
        "reason": "gcloud compute instances list --project=acme --format=json(name,zone,status) failed (1): ERROR: (gcloud.compute.instances.list) permission denied",
        "text": "orphan-node-objects: gcloud compute instances list --project=acme --format=json(name,zone,status) failed (1): ERROR: (gcloud.compute.instances.list) permission denied",
    }
    STATUS_UNKNOWN = {"rule": "cluster-status-age", "entry": 24, "can_block": True, "holds": ["cluster", "node-pool"], "reason": "status RECONCILING; the operations were not read (forbidden), so what holds it and for how long is unknown", "text": "cluster-status-age: status RECONCILING; the operations were not read (forbidden)"}
    MATRIX_UNKNOWN = {"rule": "known-issues-matrix", "entry": 26, "can_block": False, "reason": "the DaemonSets were not read (forbidden), so the add-on inventory lists Deployments only", "text": "known-issues-matrix: the DaemonSets were not read (forbidden)"}

    def member_with_unknowns(self, name, unknowns, **kwargs):
        row = self.member(name, status=kwargs.pop("status", "unknown"), **kwargs)
        row["readiness"]["unknown"] = list(unknowns)
        return row

    def member_with_rules(self, name, rules, **kwargs):
        row = self.member(name, **kwargs)
        row["readiness"]["rule_blocking"] = list(rules)
        return row

    def test_a_behind_cluster_blocked_by_a_readiness_rule_alone_is_a_critical_candidate_naming_the_rule(self):
        """A rule's block is as definite as a budget's: the row is graded, the
        candidate carries the rule id and the rule's own text, and nothing
        lands in checks_unevaluated."""
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member_with_rules("lag", [self.DRAIN_RULE])])
        entry = by["lag"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn("checks_unevaluated", entry)
        hits = [c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK]
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual((hit["severity"], hit["object"]), (pr.CRITICAL, "Cluster/lag"))
        self.assertTrue(hit["excerpt"].startswith("readiness.status=blocked: readiness rule lb-connection-draining blocks it: BackendService drain-timeout-seeded-b drains for 720 s on pool(s) default-pool"), hit["excerpt"])
        self.assertIn("--connection-draining-timeout=600", hit["excerpt"])
        self.assertTrue(hit["impact"].startswith("lag is 1 minor(s) behind and its upgrade would not go through cleanly: readiness rule lb-connection-draining blocks it: BackendService drain-timeout-seeded-b"), hit["impact"])
        self.assertNotIn("held, not stopped", hit["impact"])
        self.assertNotIn("{", hit["impact"])
        self.assertNotIn("checks_not_applicable", entry)

    def test_a_rule_block_beside_a_failed_budget_read_is_still_a_candidate(self):
        """Blocked beats unknown for a rule's block as it does for the ceiling's:
        a budget read that failed beside a definite block is no gap."""
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member_with_rules("lag", [self.ORPHAN_RULE], read_error="kubectl: forbidden")])
        entry = by["lag"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn("checks_unevaluated", entry)
        hit = next(c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn("readiness rule orphan-node-objects blocks it: Node gke-lag-default-pool-aaaa-ghost names no instance in the project", hit["excerpt"])
        self.assertIn("kubectl delete node gke-lag-default-pool-aaaa-ghost", hit["impact"])

    def test_a_rule_block_names_every_rule_after_the_ceiling_and_before_the_budgets(self):
        row = self.member_with_rules("lag", [self.DRAIN_RULE, self.ORPHAN_RULE], pdbs=[self.BUDGET], skew=["old-pool"])
        hit = next(c for c in self.collect([cluster(name="lag", master=self.BEHIND)], [row])["lag"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        excerpt = hit["excerpt"]
        self.assertLess(excerpt.index("skew ceiling"), excerpt.index("readiness rule lb-connection-draining"))
        self.assertLess(excerpt.index("readiness rule lb-connection-draining"), excerpt.index("readiness rule orphan-node-objects"))
        self.assertLess(excerpt.index("readiness rule orphan-node-objects"), excerpt.index("PodDisruptionBudget seeded-upgrade/pinned-batch-runner"))
        # The ceiling's tail governs, as it does over a budget.
        self.assertIn("would not complete", hit["impact"])
        self.assertIn("evicts Deployment/pinned-batch-runner anyway", hit["impact"])
        # Rules and a budget, no ceiling: the rules' sentence, with the budget in the cause.
        row = self.member_with_rules("lag", [self.DRAIN_RULE], pdbs=[self.BUDGET])
        hit = next(c for c in self.collect([cluster(name="lag", master=self.BEHIND)], [row])["lag"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn("would not go through cleanly", hit["impact"])
        self.assertNotIn("held, not stopped", hit["impact"])
        self.assertIn("refuses eviction of Deployment/pinned-batch-runner", hit["impact"])

    def test_many_rule_blocks_step_down_the_ladder_and_then_to_a_count_under_the_ledgers_clips(self):
        # Forty rows of a few hundred characters: the ladder names one and counts the rest.
        rules = [{**self.ORPHAN_RULE, "text": self.ORPHAN_RULE["text"].replace("ghost", f"ghost-{i:03d}") * 2} for i in range(40)]
        hit = next(c for c in self.collect([cluster(name="lag", master=self.BEHIND)], [self.member_with_rules("lag", rules)])["lag"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertLessEqual(len(hit["excerpt"]), pr.EXCERPT_MAX_CHARS)
        self.assertLessEqual(len(hit["impact"]), pr.IMPACT_MAX_CHARS)
        self.assertIn("readiness rule orphan-node-objects blocks it: Node gke-lag-default-pool-aaaa-ghost-000", hit["excerpt"])
        self.assertIn("and 39 more readiness rule block(s); the readiness report at", hit["excerpt"])
        self.assertIn(self.report_path(), hit["excerpt"])
        self.assertIn("and 39 more readiness rule block(s); the readiness report at", hit["impact"])
        # Rows whose one text outgrows the clip on its own: counts alone, the floor nothing grows past.
        rules = [{**self.ORPHAN_RULE, "text": self.ORPHAN_RULE["text"] * 8}]
        hit = next(c for c in self.collect([cluster(name="lag", master=self.BEHIND)], [self.member_with_rules("lag", rules)])["lag"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertLessEqual(len(hit["excerpt"]), pr.EXCERPT_MAX_CHARS)
        self.assertLessEqual(len(hit["impact"]), pr.IMPACT_MAX_CHARS)
        self.assertIn("1 readiness rule block(s), listed in the readiness report at", hit["excerpt"])
        self.assertIn("1 readiness rule block(s), listed in the readiness report at", hit["impact"])

    def test_a_rules_block_counts_only_for_the_move_its_mechanism_holds(self):
        """A pool ahead of its control plane: the control plane's move is due,
        which removes no node, so a rule that holds node removal cannot hold
        it, as a budget cannot; the check ran clean. A rule that holds both
        moves counts, as does a row from a reporter too old to say."""
        ahead = cluster(name="ahead", master=self.CURRENT, node_pools=[pool("default-pool", "1.31.0-gke.1")])
        entry = self.collect([ahead], [self.member_with_rules("ahead", [self.DRAIN_RULE, self.ORPHAN_RULE])])["ahead"]
        self.assertIn("pool-skew", {c["check"] for c in entry["candidates"]})
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn("checks_unevaluated", entry)
        self.assertEqual([c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK], [])
        entry = self.collect([ahead], [self.member_with_rules("ahead", [self.DRAIN_RULE, self.STATUS_RULE])])["ahead"]
        hit = next(c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn("readiness rule cluster-status-age blocks it", hit["excerpt"])
        self.assertNotIn("lb-connection-draining", hit["excerpt"])
        legacy = {k: v for k, v in self.DRAIN_RULE.items() if k != "holds"}
        entry = self.collect([ahead], [self.member_with_rules("ahead", [legacy])])["ahead"]
        self.assertTrue(any(c["check"] == pr.UPGRADE_BLOCKED_CHECK for c in entry["candidates"]))
        # A behind control plane makes both moves due: the node-pool rule counts there.
        entry = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member_with_rules("lag", [self.DRAIN_RULE])])["lag"]
        self.assertTrue(any(c["check"] == pr.UPGRADE_BLOCKED_CHECK for c in entry["candidates"]))
        self.assertEqual((pr._due_moves(pr.LAG_POOL_AHEAD), pr._due_moves(pr.LAG_POOL_ONLY), pr._due_moves(pr.LAG_POOL_MAJOR), pr._due_moves(pr.LAG_BEHIND), pr._due_moves(pr.LAG_PATCH)), ((pr.HOLDS_CLUSTER,), (pr.HOLDS_NODE_POOL,), (pr.HOLDS_NODE_POOL,), pr.HOLDS_BOTH, pr.HOLDS_BOTH))
        readiness = {"status": "blocked", "pdbs": {"blocking": []}, "skew": {"blocking": []}, "rule_blocking": [self.DRAIN_RULE]}
        self.assertIsNone(pr._readiness_cause(readiness, budget_applies=False, moves=(pr.HOLDS_CLUSTER,)))
        self.assertEqual(pr._readiness_cause(readiness, moves=(pr.HOLDS_NODE_POOL,)).rules, [("lb-connection-draining", self.DRAIN_RULE["text"])])

    def test_a_blocking_rules_unknown_is_unevaluated_never_clean(self):
        """The symmetric case of a rule's block: a rule that can block could not
        read, on a move the lag makes due. The reporter's `unknown` row with the
        rule's reason is the gap a failed budget read is; the check is never
        recorded clean on it."""
        entry = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member_with_unknowns("lag", [self.ORPHAN_UNKNOWN])])["lag"]
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        reason = self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK]
        # The rule's reason, clipped to the ledger's reason length like any other `why`.
        self.assertTrue(reason.startswith("the readiness reporter could not grade this cluster (readiness rule(s) orphan-node-objects could not grade the move due: gcloud compute instances list --project=acme --format=json(name,zone,status) failed (1)"), reason)
        self.assertLessEqual(len(reason), len(pr.UNEVALUATED_REASON_FORMAT.format(why="")) + pr.UNEVALUATED_REPORT_MESSAGE_CHARS)
        self.assertEqual([c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK], [])
        # Two rules that could not read: both named.
        entry = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member_with_unknowns("lag", [self.ORPHAN_UNKNOWN, self.STATUS_UNKNOWN])])["lag"]
        self.assertIn("readiness rule(s) orphan-node-objects, cluster-status-age could not grade the move due: gcloud compute instances list", self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])
        # A rule that cannot block: its unknown is in the note, not a gap; the check ran clean.
        entry = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member_with_unknowns("lag", [self.MATRIX_UNKNOWN], status="ready")])["lag"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn("checks_unevaluated", entry)
        # On a pool-ahead lag the control plane's move is due: a node-pool rule's unknown is no gap there, a both-moves rule's is.
        ahead = cluster(name="ahead", master=self.CURRENT, node_pools=[pool("default-pool", "1.31.0-gke.1")])
        entry = self.collect([ahead], [self.member_with_unknowns("ahead", [self.ORPHAN_UNKNOWN])])["ahead"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn("checks_unevaluated", entry)
        entry = self.collect([ahead], [self.member_with_unknowns("ahead", [self.STATUS_UNKNOWN])])["ahead"]
        self.assertIn("readiness rule(s) cluster-status-age could not grade the move due", self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])
        # A row with no `holds` (an older reporter) counts on every lag.
        legacy = {k: v for k, v in self.ORPHAN_UNKNOWN.items() if k != "holds"}
        entry = self.collect([ahead], [self.member_with_unknowns("ahead", [legacy])])["ahead"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.unevaluated(entry))
        # A no-target row (the reporter could not resolve the channel default this run) on a lag a budget can hold
        # runs clean on the budget half alone; with such an unknown beside it, it is unevaluated, not run clean.
        row = self.member_with_unknowns("lag", [self.ORPHAN_UNKNOWN])
        row["target_version"] = None
        entry = self.collect([cluster(name="lag", master=self.BEHIND)], [row])["lag"]
        self.assertIn("readiness rule(s) orphan-node-objects could not grade the move due", self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])

    def test_a_block_beside_a_rules_unknown_is_still_a_candidate(self):
        """Blocked beats unknown: a drain blocker beside a rule that could not read is the
        candidate, and the unknown is no gap on that row."""
        row = self.member_with_rules("lag", [self.DRAIN_RULE])
        row["readiness"]["unknown"] = [self.ORPHAN_UNKNOWN]
        entry = self.collect([cluster(name="lag", master=self.BEHIND)], [row])["lag"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn("checks_unevaluated", entry)
        hit = next(c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn("readiness rule lb-connection-draining blocks it", hit["excerpt"])
        self.assertEqual(pr._rule_unknowns(row["readiness"]), [("orphan-node-objects", self.ORPHAN_UNKNOWN["reason"])])
        self.assertEqual(pr._rule_unknowns(row["readiness"], (pr.HOLDS_CLUSTER,)), [])

    def test_rule_rows_without_a_rule_id_are_not_a_cause(self):
        readiness = {"status": "blocked", "pdbs": {"blocking": []}, "skew": {"blocking": []}, "rule_blocking": ["junk", {"text": "no id"}, {"rule": "", "text": "blank"}]}
        self.assertIsNone(pr._readiness_cause(readiness))
        readiness["rule_blocking"].append({"rule": "cluster-status-age", "text": "lag has been RECONCILING for 6d 3h on operation-1 (UPDATE_CLUSTER, started 2026-10-14T00:00:00Z), past the 4h threshold; freeze changes"})
        cause = pr._readiness_cause(readiness, budget_applies=False, skew_applies=False)
        self.assertEqual(cause.rules, [("cluster-status-age", readiness["rule_blocking"][-1]["text"])])
        self.assertEqual(cause.impact_format, pr.UPGRADE_BLOCKED_IMPACT_RULES_FORMAT)

    def test_the_recorded_command_names_the_reporter_with_rc_zero(self):
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", pdbs=[self.BUDGET])])
        record = next(c for c in by["lag"]["commands"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn(REPORTER_NEEDLE, record["command"])
        self.assertIn("--readiness", record["command"])
        self.assertIn("--project acme", record["command"])
        self.assertEqual(record["rc"], 0)
        # Once for this cluster, named with its location.
        self.assertEqual(len(self.calls), 1)
        self.assertIn("--cluster us-central1/lag", record["command"])

    def test_a_block_resting_on_an_exclusion_alone_is_not_flagged(self):
        """The reporter grades a NO_MINOR_UPGRADES exclusion as blocking; 3.8
        here does not, because an exclusion holds back the automatic upgrade
        and not a manual one. The check still ran and found nothing."""
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", exclusions=["hold-the-minor-lag"])])
        entry = by["lag"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertEqual([c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK], [])

    def test_skew_that_would_block_is_flagged(self):
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", skew=["old-pool"])])
        hit = next(c for c in by["lag"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn("old-pool", hit["excerpt"])
        self.assertIn("skew ceiling", hit["impact"])

    def test_a_cluster_whose_version_checks_were_not_judged_is_unevaluated_not_declared(self):
        """No baseline means master-behind never ran, so there is no candidate
        because nobody looked; that is a gap, not a current cluster."""
        self.calls = []

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps([cluster(name="dark", master=self.BEHIND)]))
            if "get-server-config" in joined:
                return run_of(1, "", "denied")
            if REPORTER_NEEDLE in joined:
                self.calls.append(argv)
                return NO_REPORTER
            raise AssertionError(joined)

        by = {short(e): e for e in self.project(run)}
        entry = by["dark"]
        self.assertNotIn("checks_not_applicable", entry)
        self.assertEqual(self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK], pr.UNEVALUATED_NOT_RUN_FORMAT.format(why=pr.UNEVALUATED_VERSION_NOT_JUDGED))
        # pool-skew ran and found nothing, which does not make the cluster
        # current; the reporter is still not called for a cluster with no
        # candidate.
        self.assertEqual(self.calls, [])

    def test_a_skew_block_is_a_candidate_even_when_the_pdb_read_failed(self):
        row = self.member("lag", skew=["old-pool"], read_error="kubectl: forbidden")
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [row])
        entry = by["lag"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        hit = next(c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn("old-pool", hit["excerpt"])

    def test_a_no_channel_cluster_is_not_said_to_be_behind_a_channel(self):
        row = self.member("static", pdbs=[self.BUDGET], gap=None)
        row["channel"] = None
        c = cluster(name="static", master="1.20.0-gke.1", channel=None)
        by = self.collect([c], [row])
        hit = next(x for x in by["static"]["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn(pr.LAG_UNSUPPORTED, hit["impact"])
        self.assertNotIn("release-channel baseline", hit["impact"])

    def test_a_no_target_unknown_row_whose_budget_half_applies_is_a_clean_run_not_a_declaration(self):
        """A static cluster off every roster: both causes apply to the control
        plane's move. The ceiling has no target to be graded against, but the
        budget half was graded on a clean read and found nothing, so the check
        ran on the half that applies and goes to `commands`, not to
        `checks_not_applicable`."""
        row = self.member("static", status="unknown", gap=None)
        row["channel"] = None
        row["target_version"] = None
        row["readiness"]["note"] = "no target; exclusion scope and skew not graded"
        c = cluster(name="static", master="1.20.0-gke.1", channel=None)
        by = self.collect([c], [row])
        entry = by["static"]
        self.assertIn("master-behind", {x["check"] for x in entry["candidates"]})
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn("checks_not_applicable", entry)
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.unevaluated(entry))
        self.assertEqual([x for x in entry["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK], [])

    def test_a_static_cluster_off_every_roster_keeps_upgrade_blocked_in_commands_when_its_budget_is_removed(self):
        """Week N a `maxUnavailable: 0` budget holds the drain: `blocked`, a
        critical candidate, the check in `commands`. Week N+1 the budget is
        gone: the row is `unknown` (no target), and the check is still in
        `commands` as a clean run, never declared not applicable, so last
        week's finding retires against this week's clean read and not against
        a reason that is false for the cluster."""
        c = cluster(name="static", master="1.20.0-gke.1", channel=None)
        held = self.member("static", status="blocked", pdbs=[self.BUDGET], gap=None)
        held["channel"] = None
        held["target_version"] = None
        entry = self.collect([c], [held])["static"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertEqual([x["severity"] for x in entry["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK], [pr.CRITICAL])
        self.assertNotIn("checks_not_applicable", entry)
        clean = self.member("static", status="unknown", gap=None)
        clean["channel"] = None
        clean["target_version"] = None
        clean["readiness"]["note"] = "no target; exclusion scope and skew not graded"
        entry = self.collect([c], [clean])["static"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn("checks_not_applicable", entry)
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.unevaluated(entry))
        self.assertEqual([x for x in entry["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK], [])

    def test_a_static_cluster_frozen_by_an_exclusion_alone_is_the_check_running_clean_as_on_a_channel_cluster(self):
        """A static cluster behind every roster under a `NO_UPGRADES` exclusion:
        the reporter grades the exclusion as blocking before it looks for a
        target, so the row is `blocked` with a clean budget read and every
        pool's skew ungraded. The exclusion is 3.8's subject; the budget half,
        the only half graded on a no-target row, answered clean, so the check
        ran clean, as the same row does on a channel cluster. A blocking budget
        on that row is still a candidate, and a block of a cause this check
        does not know is still a gap."""
        c = cluster(name="static", master="1.20.0-gke.1", channel=None)

        def static_row(**kwargs):
            row = self.member("static", status="blocked", gap=None, **kwargs)
            row["channel"] = None
            row["target_version"] = None
            row["readiness"]["skew"]["unknown"] = ["default-pool"]
            return row

        entry = self.collect([c], [static_row(exclusions=["freeze"])])["static"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn("checks_unevaluated", entry)
        self.assertNotIn("checks_not_applicable", entry)
        self.assertEqual([x for x in entry["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK], [])
        entry = self.collect([c], [static_row(exclusions=["freeze"], pdbs=[self.BUDGET])])["static"]
        self.assertEqual([x["severity"] for x in entry["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK], [pr.CRITICAL])
        entry = self.collect([c], [static_row()])["static"]
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertIn(pr.UNEVALUATED_UNRECOGNISED_BLOCK, self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])

    def test_a_static_cluster_with_a_pool_ahead_lag_is_declared_whatever_the_budget_read_found(self):
        """The one lag the declaration is for: a static cluster whose only lag
        is a pool ahead of its control plane. The control plane's move is due,
        no budget can hold it, and the ceiling has no target to be graded
        against, so nothing that applies could be graded. The declaration is
        made before any reporter runs, from the cluster's own channel and lag:
        whatever row the reporter would return, it is never asked, and the
        check is in `checks_not_applicable`, never in `commands`."""
        c = cluster(name="static", master=self.CURRENT, channel=None, node_pools=[pool("default-pool", "1.31.0-gke.1")])
        for row in (self.member("static", status="blocked", pdbs=[self.BUDGET], gap=None), self.member("static", status="unknown", gap=None)):
            row["channel"] = None
            row["target_version"] = None
            with self.subTest(status=row["readiness"]["status"]):
                entry = self.collect([c], [row])["static"]
                self.assertEqual(self.calls, [])
                self.assertIn("pool-skew", {x["check"] for x in entry["candidates"]})
                self.assertNotIn("master-behind", {x["check"] for x in entry["candidates"]})
                self.assertEqual([x["check"] for x in entry.get("checks_not_applicable") or []], [pr.UPGRADE_BLOCKED_CHECK])
                self.assertIn("no target version", entry["checks_not_applicable"][0]["reason"])
                self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
                self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.unevaluated(entry))
                self.assertEqual([x for x in entry["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK], [])

    def test_a_static_pool_ahead_cluster_is_declared_whatever_its_reporter_run_would_have_done(self):
        """The three ways a reporter run is lost: the budget spent before it,
        a non-zero exit, a stop at its timeout. A static cluster whose only
        lag is a pool ahead of its control plane is declared before any of
        them can happen, so no run is spent on it and none of the three turns
        the declaration into a limitation; the `UNSPECIFIED` spelling of a
        static cluster is the same cluster."""
        import time as _time

        for channel in (None, "UNSPECIFIED"):
            c = cluster(name="static", master=self.CURRENT, channel=channel, node_pools=[pool("default-pool", "1.31.0-gke.1")])
            for rc in (2, pr.TIMEOUT_RC):
                with self.subTest(channel=channel, reporter_rc=rc):
                    entry = self.collect([c], reporter_rc=rc, write_report=False)["static"]
                    self.assertEqual(self.calls, [])
                    self.assertEqual([x["check"] for x in entry.get("checks_not_applicable") or []], [pr.UPGRADE_BLOCKED_CHECK])
                    self.assertEqual(entry["checks_not_applicable"][0]["reason"], pr.NOT_APPLICABLE_NO_TARGET_REASON)
                    self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
                    self.assertNotIn("checks_unevaluated", entry)
            with self.subTest(channel=channel, budget="spent"):
                self.calls = []

                def run(argv, **kwargs):
                    joined = " ".join(argv)
                    if "clusters list" in joined:
                        return run_of(0, json.dumps([c]))
                    if "get-server-config" in joined:
                        return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
                    if REPORTER_NEEDLE in joined:
                        self.calls.append(argv)
                        return NO_REPORTER
                    raise AssertionError(joined)

                entry = {short(e): e for e in self.project(run, deadline=_time.monotonic() + 1)}["static"]
                self.assertEqual(self.calls, [])
                self.assertEqual([x["check"] for x in entry.get("checks_not_applicable") or []], [pr.UPGRADE_BLOCKED_CHECK])
                self.assertNotIn("checks_unevaluated", entry)

    def test_a_channel_cluster_whose_target_was_not_fetched_is_unevaluated_not_declared(self):
        # The reporter resolves no target when its own get-server-config
        # failed; the cluster is on a channel, so the grade is missing, not
        # inapplicable, and its note says why.
        # The reporter writes both notes on such a row: the grade's and the
        # row's. The row's is the one that says the read failed this run.
        row = self.member("lag", status="unknown", gap=None)
        row["target_version"] = None
        row["readiness"]["note"] = "no target; exclusion scope and skew not graded"
        row["note"] = "get-server-config failed for us-central1"
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [row])
        entry = by["lag"]
        self.assertNotIn("checks_not_applicable", entry)
        reason = self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK]
        self.assertIn("get-server-config failed for us-central1", reason)
        self.assertIn("no target; exclusion scope and skew not graded", reason)

    def test_a_reporter_that_cannot_start_names_its_error(self):
        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps([cluster(name="lag", master=self.BEHIND)]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                return run_of(2, "", "python3: can't open file 'fleet_upgrade_report.py'")
            raise AssertionError(joined)

        by = {short(e): e for e in self.project(run)}
        reason = self.unevaluated(by["lag"])[pr.UPGRADE_BLOCKED_CHECK]
        self.assertIn("rc 2", reason)
        self.assertIn("can't open file", reason)

    def test_a_pool_ahead_of_its_control_plane_is_not_blocked_by_a_budget(self):
        # The upgrade due is the control plane's, which drains no node: the
        # reporter's budget grade does not apply, and the check ran clean.
        pools = [pool("new-pool", "1.31.0-gke.1")]
        by = self.collect([cluster(name="aheady", master=self.CURRENT, node_pools=pools)], [self.member("aheady", pdbs=[self.BUDGET], gap=0)])
        entry = by["aheady"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertEqual([c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK], [])
        self.assertNotIn("checks_unevaluated", entry)

    def test_a_pool_ahead_cluster_blocked_by_skew_and_a_budget_is_a_skew_candidate(self):
        # Both causes on the row: the budget cannot block the control plane's
        # upgrade, the skew ceiling can, so the candidate is the skew one.
        pools = [pool("new-pool", "1.31.0-gke.1")]
        row = self.member("aheady", pdbs=[self.BUDGET], skew=["old-pool"], gap=0)
        by = self.collect([cluster(name="aheady", master=self.CURRENT, node_pools=pools)], [row])
        hit = next(c for c in by["aheady"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn("old-pool", hit["excerpt"])
        self.assertIn("will not move the control plane", hit["impact"])
        self.assertNotIn("PodDisruptionBudget", hit["excerpt"])

    def test_the_reporter_runs_once_per_behind_cluster_with_its_own_output_and_state_dir(self):
        by = self.collect(
            [cluster(name="lag", master=self.BEHIND), cluster(name="lag2", master=self.BEHIND), cluster(name="cur", master=self.CURRENT)],
            [self.member("lag", pdbs=[self.BUDGET]), self.member("lag2", status="ready")],
        )
        self.assertEqual(len(self.calls), 2)
        named = sorted(argv[argv.index("--cluster") + 1] for argv in self.calls)
        self.assertEqual(named, ["us-central1/lag", "us-central1/lag2"])
        for argv in self.calls:
            self.assertEqual(argv.count("--cluster"), 1)
            # The reporter's rollout record lives under the skill's own state
            # directory; the audit's run gets one under scratch, per project.
            self.assertEqual(argv[argv.index("--state-dir") + 1], os.path.join(self.scratch.name, pr.READINESS_STATE_SUBDIR, "acme"))
            self.assertTrue(argv[argv.index("--output") + 1].startswith(self.scratch.name))
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(by["lag2"]))
        # The recorded command is the invocation that graded the entry.
        recorded = next(c for c in by["lag"]["commands"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)["command"]
        self.assertIn("--cluster us-central1/lag", recorded)
        self.assertNotIn("lag2", recorded)

    def test_same_named_behind_twins_in_one_project_get_a_report_file_each(self):
        """A GKE name is unique per location, not per project, so the twins'
        reports must not share a path: the second run would overwrite the
        first's row, and the first entry's recorded command -- the path the SOP
        sends a reader to for the row behind a candidate -- would name a file
        holding the other cluster's grade."""
        twins = [cluster(name="prod", location="us-central1", master=self.BEHIND), cluster(name="prod", location="europe-west1", master=self.BEHIND)]
        rows = {
            "us-central1/prod": self.member("prod", pdbs=[self.BUDGET], location="us-central1"),
            "europe-west1/prod": self.member("prod", status="ready", location="europe-west1"),
        }
        self.calls = []

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps(twins))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                self.calls.append(argv)
                # The real reporter writes the named cluster's row alone.
                with open(argv[argv.index("--output") + 1], "w", encoding="utf-8") as handle:
                    json.dump({"members": [rows[argv[argv.index("--cluster") + 1]]], "errors": [], "narrowed_to": [argv[argv.index("--cluster") + 1]]}, handle)
                return run_of(0)
            raise AssertionError(f"unstubbed command: {joined}")

        by = {e["location"]: e for e in self.project(run) if short(e) == "prod"}
        # The reporter writes a per-run file beside each report path; a graded
        # row moves it onto the path, which is what the recorded command names.
        outputs = {argv[argv.index("--cluster") + 1]: argv[argv.index("--output") + 1] for argv in self.calls}
        paths = {"us-central1/prod": self.report_path("prod", "us-central1"), "europe-west1/prod": self.report_path("prod", "europe-west1")}
        self.assertEqual(outputs, {spec: path + pr.PENDING_SUFFIX for spec, path in paths.items()})
        for spec, path in paths.items():
            location = spec.split("/")[0]
            self.assertFalse(os.path.exists(outputs[spec]))
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["members"][0]["location"], location)
            recorded = next(c for c in by[location]["commands"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)["command"]
            self.assertIn(f"--output {path} --state-dir", recorded)
        self.assertEqual([c["check"] for c in by["us-central1"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK], [pr.UPGRADE_BLOCKED_CHECK])
        self.assertEqual([c for c in by["europe-west1"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK], [])

    def test_the_reporter_is_handed_what_is_left_of_the_budget(self):
        import time as _time

        handed = []

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps([cluster(name="lag", master=self.BEHIND)]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                handed.append(kwargs.get("timeout"))
                return NO_REPORTER
            raise AssertionError(joined)

        self.project(run, deadline=_time.monotonic() + 100)
        self.assertEqual(len(handed), 1)
        self.assertTrue(90 <= handed[0] <= 100, handed)
        handed.clear()
        self.project(run, deadline=_time.monotonic() + 1000)
        self.assertEqual(handed, [pr.READINESS_TIMEOUT_S])

    def test_every_blocking_budget_is_in_the_cause_in_name_order(self):
        second = {**self.BUDGET, "pdb": "seeded-upgrade/aaa-first-by-name", "workloads": [{"kind": "Deployment", "namespace": "seeded-upgrade", "name": "aaa"}]}
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", pdbs=[self.BUDGET, second])])
        hit = next(c for c in by["lag"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn("PodDisruptionBudget seeded-upgrade/pinned-batch-runner (", hit["excerpt"])
        self.assertLess(hit["excerpt"].index("aaa-first-by-name"), hit["excerpt"].index("pinned-batch-runner"))

    def test_a_reporter_that_crashed_names_its_stderr_not_the_missing_file_alone(self):
        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps([cluster(name="lag", master=self.BEHIND)]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                return run_of(1, "", "Traceback (most recent call last):\n  ...\nKeyError: 'nodePools'")
            raise AssertionError(joined)

        by = {short(e): e for e in self.project(run)}
        reason = self.unevaluated(by["lag"])[pr.UPGRADE_BLOCKED_CHECK]
        self.assertIn("KeyError: 'nodePools'", reason)

    def test_a_provisioning_pool_on_a_running_cluster_is_not_an_upgrade_in_flight(self):
        c = cluster(name="growing", master=self.CURRENT, node_pools=[pool(), {**pool("new-pool", self.CURRENT), "status": "PROVISIONING"}])
        by = self.collect([c])
        self.assertEqual(by["growing"]["checks_not_applicable"][0]["reason"], pr.NOT_BEHIND_REASON)
        c = cluster(name="rolling", master=self.CURRENT, node_pools=[pool(), {**pool("old-pool", self.CURRENT), "status": "RECONCILING"}])
        by = self.collect([c])
        self.assertEqual(by["rolling"]["checks_not_applicable"][0]["reason"], pr.NOT_APPLICABLE_IN_FLIGHT_REASON)

    def test_a_reconciling_cluster_is_declared_with_the_in_flight_reason(self):
        # §3 suppresses its version checks, so it has no candidate; the reason
        # must not say it has no upgrade, because one is running.
        c = cluster(name="busy", master=self.BEHIND, status="RECONCILING")
        by = self.collect([c])
        entry = by["busy"]
        self.assertEqual(self.calls, [])
        self.assertEqual(entry["checks_not_applicable"], [{"check": pr.UPGRADE_BLOCKED_CHECK, "reason": pr.NOT_APPLICABLE_IN_FLIGHT_REASON}])

    def test_the_in_flight_marker_does_not_reach_the_manifest(self):
        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "projects list" in joined or "config get-value project" in joined:
                return run_of(0, "acme\n")
            if "clusters list" in joined:
                return run_of(0, json.dumps([cluster(name="busy", master=self.BEHIND, status="RECONCILING")]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            return run_of(1, "", f"unstubbed: {joined}")

        manifest = pr.collect_fleet(run=run, now=NOW, max_workers=1)
        entry = next(c for c in manifest["clusters"] if c.get("outcome") == "collected")
        self.assertFalse([k for k in entry if k.startswith("_")], entry.keys())
        self.assertEqual(entry["checks_not_applicable"][0]["reason"], pr.NOT_APPLICABLE_IN_FLIGHT_REASON)

    def test_a_skew_block_names_the_control_plane_refusal_not_a_drain(self):
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", skew=["old-pool"])])
        hit = next(c for c in by["lag"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn("will not move the control plane", hit["impact"])
        self.assertNotIn("node drain", hit["impact"])

    def test_a_budget_block_names_the_held_drain_and_the_forced_eviction(self):
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", pdbs=[self.BUDGET])])
        hit = next(c for c in by["lag"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        # The catalogue's entry 1: a surge upgrade respects the budget for up
        # to an hour per node and then evicts anyway, so the budget arm warns
        # of a delay that ends in a forced eviction, never of an upgrade that
        # does not finish; that claim is the skew arm's alone.
        self.assertIn("would be held, not stopped", hit["impact"])
        self.assertIn("holds each node's drain for up to an hour and then evicts Deployment/pinned-batch-runner anyway", hit["impact"])
        self.assertNotIn("would not complete", hit["impact"])
        # Two arms, two claims: `finish` publishes the collector's sentence
        # over the model's, as it does for master-behind.
        self.assertTrue(hit["impact_authoritative"])

    def test_a_behind_cluster_blocked_by_skew_and_a_budget_is_published_as_refused_and_names_both(self):
        """Round 7 walked this row on a pool-ahead cluster. On a cluster behind
        on its control plane the budget arm answered first, so `finish`
        published "held, not stopped" over a move GKE refuses: the ceiling
        governs, and the budget is what waits behind it."""
        row = self.member("lag", pdbs=[self.BUDGET], skew=["old-pool"])
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [row])
        hit = next(c for c in by["lag"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertEqual(
            hit["excerpt"],
            "readiness.status=blocked: node pool(s) old-pool would exceed the version-skew ceiling against the target control plane; "
            "PodDisruptionBudget seeded-upgrade/pinned-batch-runner (maxUnavailable: 0, disruptionsAllowed 0) refuses eviction of Deployment/pinned-batch-runner",
        )
        self.assertIn("would not complete", hit["impact"])
        self.assertIn(
            "will not move the control plane until the pool moves, and once it has, holds each node's drain for up to an hour and then evicts Deployment/pinned-batch-runner anyway",
            hit["impact"],
        )
        self.assertNotIn("not stopped", hit["impact"])
        self.assertTrue(hit["impact_authoritative"])

    def test_the_budget_arm_impact_keeps_its_tail_under_the_ledger_clip_with_many_budgets(self):
        """The ledger clips `impact` at 1500 characters and the mechanism is the
        sentence's tail: with many budgets the impact names three and counts
        the rest, while the excerpt names every one."""
        budgets = [
            {
                **self.BUDGET,
                "pdb": f"seeded-upgrade/chart-{i:02d}-pdb",
                "workloads": [
                    {"kind": "Deployment", "namespace": "seeded-upgrade", "name": f"chart-{i:02d}-api"},
                    {"kind": "StatefulSet", "namespace": "seeded-upgrade", "name": f"chart-{i:02d}-db"},
                ],
            }
            for i in range(12)
        ]
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", pdbs=budgets)])
        hit = next(c for c in by["lag"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertLessEqual(len(hit["impact"]), pr.IMPACT_MAX_CHARS)
        self.assertTrue(hit["impact"].endswith("anyway."), hit["impact"])
        self.assertEqual(hit["impact"].count("PodDisruptionBudget seeded-upgrade/chart-"), 3)
        self.assertIn(f"and 9 more drain-blocking PodDisruptionBudget(s); the readiness report at {self.report_path('lag')} lists every one", hit["impact"])
        self.assertIn("evicts Deployment/chart-00-api, StatefulSet/chart-00-db, Deployment/chart-01-api, and 21 more anyway", hit["impact"])
        for i in range(12):
            self.assertIn(f"seeded-upgrade/chart-{i:02d}-pdb", hit["excerpt"])

    def test_the_budget_arm_impact_counts_alone_when_names_would_overrun_the_clip(self):
        """The floor of the ladder names nothing that grows with the fleet, so
        the tail renders whatever the names are."""
        budgets = [{**self.BUDGET, "pdb": f"seeded-upgrade/chart-{i:02d}-pdb"} for i in range(4)]
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", pdbs=budgets)])
        full = next(c for c in by["lag"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        cause = pr._readiness_cause(self.member("lag", pdbs=budgets)["readiness"])
        with mock.patch.object(pr, "IMPACT_MAX_CHARS", len(full["impact"]) // 3):
            counted = pr._bounded_impact(cause, "lag", pr.LAG_MINORS_FORMAT.format(n=1), self.report_path("lag"))
        self.assertIn(f"4 drain-blocking PodDisruptionBudget(s), listed in the readiness report at {self.report_path('lag')}, refuse eviction of 1 workload(s)", counted)
        self.assertNotIn("chart-", counted)
        self.assertTrue(counted.endswith("evicts 1 workload(s) anyway."), counted)

    def test_the_excerpt_names_eight_budgets_and_counts_the_rest_past_the_ledgers_evidence_clip(self):
        """The ledger clips evidence at 2000 characters: sixteen plain budgets
        overran it, and the impact's count form sent the reader to names the
        clip had removed. The excerpt now names what fits and counts the rest,
        and both texts point at the readiness report that lists every one."""
        budgets = [
            {**self.BUDGET, "pdb": f"seeded-upgrade/chart-{i:02d}-pdb", "workloads": [{"kind": "Deployment", "namespace": "seeded-upgrade", "name": f"chart-{i:02d}-api"}]}
            for i in range(16)
        ]
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", pdbs=budgets)])
        hit = next(c for c in by["lag"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertLessEqual(len(hit["excerpt"]), pr.EXCERPT_MAX_CHARS)
        self.assertEqual(hit["excerpt"].count("PodDisruptionBudget seeded-upgrade/chart-"), 8)
        self.assertIn("seeded-upgrade/chart-07-pdb", hit["excerpt"])
        self.assertNotIn("seeded-upgrade/chart-08-pdb", hit["excerpt"])
        self.assertIn(f"and 8 more drain-blocking PodDisruptionBudget(s); the readiness report at {self.report_path('lag')} lists every one", hit["excerpt"])
        self.assertIn(f"and 13 more drain-blocking PodDisruptionBudget(s); the readiness report at {self.report_path('lag')} lists every one", hit["impact"])
        self.assertTrue(hit["impact"].endswith("anyway."), hit["impact"])

    def test_a_cluster_whose_pool_skew_was_not_judged_is_unevaluated_not_declared(self):
        """`BEHIND_CHECKS` makes a cluster behind on either candidate, so "judged"
        takes both: a pool whose version did not parse left 3.2 unjudged, and a
        clean 3.1 beside it does not make the cluster current."""
        c = cluster(name="odd", master=self.CURRENT, node_pools=[pool(), pool("odd", version="1.29")])
        by = self.collect([c], [])
        entry = by["odd"]
        self.assertNotIn("pool-skew", self.ran(entry))
        self.assertNotIn("checks_not_applicable", entry)
        self.assertIn(pr.UNEVALUATED_VERSION_NOT_JUDGED, self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])
        self.assertEqual(self.calls, [])

    def test_behind_clusters_run_least_recently_reported_first_and_a_skipped_one_keeps_its_turn(self):
        """A budget spent inside a wide project must not fall on the same
        clusters every week: the ones the reporter has not reached in longest
        go first, and a cluster the budget skipped is not stamped, so it
        leads next week."""
        import time as _time

        clusters = [cluster(name=n, master=self.BEHIND) for n in ("a", "b", "c")]
        state_dir = os.path.join(self.scratch.name, pr.READINESS_STATE_SUBDIR, "acme")
        os.makedirs(state_dir)
        path = os.path.join(state_dir, pr.READINESS_LAST_RUN_FILE)
        seeded = {"us-central1/a": "2026-01-14T00:00:00Z", "us-central1/b": "2026-01-01T00:00:00Z"}
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(seeded, handle)
        self.calls = []

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps(clusters))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                self.calls.append(argv[argv.index("--cluster") + 1])
                return NO_REPORTER
            raise AssertionError(joined)

        # No budget left: nothing runs, and the stamps are untouched.
        self.project(run, deadline=_time.monotonic() + 1)
        self.assertEqual(self.calls, [])
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), seeded)
        # Budget to spare: never-reported c first, then b (two weeks ago), then a (yesterday).
        self.project(run)
        self.assertEqual(self.calls, ["us-central1/c", "us-central1/b", "us-central1/a"])
        with open(path, encoding="utf-8") as handle:
            stamps = json.load(handle)
        self.assertEqual(set(stamps), {"us-central1/a", "us-central1/b", "us-central1/c"})
        # The stamps come from the host clock, not this suite's `NOW`, so they
        # are compared with the seeded values and never with a calendar date.
        self.assertNotEqual(stamps["us-central1/a"], seeded["us-central1/a"])
        self.assertNotEqual(stamps["us-central1/b"], seeded["us-central1/b"])

    def test_a_budget_spent_mid_project_stamps_the_clusters_that_ran_and_the_skipped_ones_lead_next_week(self):
        """The walk the order exists for: the budget runs out after the first
        reporter run, the clusters after it are skipped and keep their stamps,
        and they lead the next run. The reporter stub moves a fake clock, so
        the budget is spent between two runs without sleeping through it; the
        stamps are the run's `now`, the clock this suite pins."""
        clusters = [cluster(name=n, master=self.BEHIND) for n in ("a", "b", "c")]
        state_dir = os.path.join(self.scratch.name, pr.READINESS_STATE_SUBDIR, "acme")
        os.makedirs(state_dir)
        path = os.path.join(state_dir, pr.READINESS_LAST_RUN_FILE)
        seeded = {"us-central1/a": "2026-01-14T00:00:00Z", "us-central1/b": "2026-01-01T00:00:00Z"}
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(seeded, handle)
        clock = Clock()
        cost = 20
        self.calls = []

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps(clusters))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                self.calls.append(argv[argv.index("--cluster") + 1])
                clock.advance(cost)
                return NO_REPORTER
            raise AssertionError(joined)

        # Budget for one run and a little: never-reported c runs, the clock
        # moves past the floor, and b and a are skipped with the budget reason.
        with mock.patch("time.monotonic", clock):
            by = {short(e): e for e in self.project(run, deadline=clock() + pr.READINESS_MIN_TIMEOUT_S + cost // 2)}
        self.assertEqual(self.calls, ["us-central1/c"])
        for name in ("a", "b"):
            self.assertIn("readiness budget", self.unevaluated(by[name])[pr.UPGRADE_BLOCKED_CHECK])
        with open(path, encoding="utf-8") as handle:
            stamps = json.load(handle)
        self.assertEqual(stamps, {**seeded, "us-central1/c": NOW.strftime(pr.LAST_RUN_STAMP_FORMAT)})
        # Next week, with budget to spare: b (two weeks ago), a (yesterday), then c.
        self.calls = []
        self.project(run)
        self.assertEqual(self.calls, ["us-central1/b", "us-central1/a", "us-central1/c"])

    def test_a_torn_rotation_record_write_leaves_last_weeks_record_intact(self):
        """The record is rewritten in place every run. A write that dies
        mid-dump (a killed pod, a full disk) must not leave an empty or torn
        file, which next week would read as a project never served and send
        every cluster in it out in listing order: the record is written beside
        its path and moved onto it, so last week's stays until a whole write
        replaces it, and nothing is left beside it either way."""
        state_dir = os.path.join(self.scratch.name, pr.READINESS_STATE_SUBDIR, "acme")
        os.makedirs(state_dir)
        path = os.path.join(state_dir, pr.READINESS_LAST_RUN_FILE)
        last_week = json.dumps({"us-central1/a": "2026-01-08T00:00:00Z"}, indent=2, sort_keys=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(last_week)

        def torn(obj, handle, **kwargs):
            handle.write('{"us-central1/a": "2026-01-15')
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(pr.json, "dump", side_effect=torn):
            pr._write_last_run(state_dir, "acme", {"us-central1/a": "2026-01-15T00:00:00Z", "us-central1/b": "2026-01-15T00:00:00Z"})
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), last_week)
        self.assertEqual(os.listdir(state_dir), [pr.READINESS_LAST_RUN_FILE])
        self.assertEqual(pr._read_last_run(state_dir, "acme"), {"us-central1/a": "2026-01-08T00:00:00Z"})
        pr._write_last_run(state_dir, "acme", {"us-central1/a": "2026-01-15T00:00:00Z"})
        self.assertEqual(pr._read_last_run(state_dir, "acme"), {"us-central1/a": "2026-01-15T00:00:00Z"})
        self.assertEqual(os.listdir(state_dir), [pr.READINESS_LAST_RUN_FILE])

    def test_projects_the_budget_skipped_lead_the_next_week(self):
        """Phase 2 runs the projects against one budget in submission order,
        so the order decides which projects a spent budget skips: least
        recently served first, a project never served before all of them,
        read from each project's own `last-run.json`, and each turn stamped
        with its place in the queue so the projects served in one week keep
        that week's order the next. Eight projects, six holding a behind
        cluster, a budget that lets four reporter runs start: the two
        projects skipped this week lead next week, the two that then miss
        lead the week after, and the ring closes."""
        clock = Clock()
        cost = 20
        served: list[str] = []

        def project_of(argv):
            for i, arg in enumerate(argv):
                if arg == "--project":
                    return argv[i + 1]
                if arg.startswith("--project="):
                    return arg.split("=", 1)[1]
            raise AssertionError(f"no --project in {argv}")

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "projects list" in joined:
                return run_of(0, "".join(f"p{i}\n" for i in range(1, 9)))
            if "config get-value project" in joined:
                return run_of(0, "p1\n")
            if "clusters list" in joined:
                behind = int(project_of(argv)[1:]) <= 6
                return run_of(0, json.dumps([cluster(name="lag" if behind else "cur", master=self.BEHIND if behind else self.CURRENT)]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                served.append(project_of(argv))
                clock.advance(cost)
                return NO_REPORTER
            return run_of(1, "", f"unstubbed: {joined}")

        weeks = []
        with mock.patch("time.monotonic", clock), mock.patch.object(pr, "READINESS_FLEET_BUDGET_S", 5 * cost):
            for week in range(3):
                served.clear()
                manifest = pr.collect_fleet(run=run, now=NOW + timedelta(days=7 * week), max_workers=1)
                skipped = sorted(
                    e["project"]
                    for e in manifest["clusters"]
                    if e.get("outcome") == "collected" and "readiness budget" in self.unevaluated(e).get(pr.UPGRADE_BLOCKED_CHECK, "")
                )
                weeks.append((list(served), skipped))
        self.assertEqual(weeks[0], (["p1", "p2", "p3", "p4"], ["p5", "p6"]))
        self.assertEqual(weeks[1], (["p5", "p6", "p1", "p2"], ["p3", "p4"]))
        self.assertEqual(weeks[2], (["p3", "p4", "p5", "p6"], ["p1", "p2"]))
        # The stamps stay per project, each in that project's state directory.
        for i in range(1, 7):
            self.assertTrue(os.path.exists(os.path.join(self.scratch.name, pr.READINESS_STATE_SUBDIR, f"p{i}", pr.READINESS_LAST_RUN_FILE)))
        self.assertFalse(os.path.exists(os.path.join(self.scratch.name, pr.READINESS_STATE_SUBDIR, "p7")))

    def test_a_no_channel_cluster_whose_pool_skew_was_not_judged_is_unevaluated_not_declared(self):
        """The no-channel arm is the third gate that declares 3.11 inapplicable,
        and it gates on the same two checks as the others: a static cluster
        off every roster is behind on 3.1, but a pool whose version did not
        parse left 3.2 unjudged, so the cluster is unevaluated before the
        reporter runs, as the SOP's section 3 and 3.11 say."""
        row = self.member("static", status="unknown", gap=None)
        row["channel"] = None
        row["target_version"] = None
        c = cluster(name="static", master="1.20.0-gke.1", channel=None, node_pools=[pool(), pool("odd", version="1.29")])
        by = self.collect([c], [row])
        entry = by["static"]
        self.assertEqual(self.calls, [])
        self.assertIn("master-behind", {x["check"] for x in entry["candidates"]})
        self.assertNotIn("pool-skew", self.ran(entry))
        self.assertNotIn("checks_not_applicable", entry)
        self.assertIn(pr.UNEVALUATED_VERSION_NOT_JUDGED, self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])

    def test_a_static_cluster_spelled_unspecified_is_not_applicable_too(self):
        """GKE's other spelling of a static cluster, on the one lag the
        declaration is for: a pool ahead of its control plane."""
        row = self.member("static", status="unknown", gap=None)
        row["channel"] = "UNSPECIFIED"
        row["target_version"] = None
        row["readiness"]["note"] = "no release channel; pass --target-version"
        c = cluster(name="static", master=self.CURRENT, channel="UNSPECIFIED", node_pools=[pool("default-pool", "1.31.0-gke.1")])
        by = self.collect([c], [row])
        entry = by["static"]
        self.assertEqual([x["check"] for x in entry.get("checks_not_applicable") or []], [pr.UPGRADE_BLOCKED_CHECK])
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.unevaluated(entry))

    def test_a_patch_lag_is_not_called_a_node_pool_lag(self):
        """The reporter's gap reads 0 for a patch lag; the cluster's own
        candidate says what it is behind by. Three patches behind, past the
        one-patch rollout allowance, on a build the channel still offers."""
        patch = "1.30.2-gke.100"
        row = self.member("patchy", pdbs=[self.BUDGET], gap=0)

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps([cluster(name="patchy", master=patch)]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[patch, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                with open(argv[argv.index("--output") + 1], "w", encoding="utf-8") as handle:
                    json.dump({"members": [row], "errors": [], "narrowed_to": [argv[argv.index("--cluster") + 1]]}, handle)
                return run_of(0, "", "")
            raise AssertionError(joined)

        by = {short(e): e for e in self.project(run)}
        hit = next(x for x in by["patchy"]["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn(pr.LAG_PATCH, hit["impact"])
        self.assertNotIn(pr.LAG_POOL_ONLY, hit["impact"])

    def test_a_pool_skew_behind_cluster_whose_baseline_failed_is_unevaluated_before_the_reporter_runs(self):
        """A pool three minors behind makes the cluster behind on 3.2, but with
        the location's server config unread nobody judged 3.1: the collector
        cannot say the control plane is current, so the row would be graded
        under a pool-only lag nobody established and lose the skew cause.
        3.1 or 3.2 never judged is unevaluated, and the reporter does not run."""
        self.calls = []
        pools = [pool("default-pool", "1.27.0-gke.1")]

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps([cluster(name="dim", master=self.CURRENT, node_pools=pools)]))
            if "get-server-config" in joined:
                return run_of(1, "", "denied")
            if REPORTER_NEEDLE in joined:
                self.calls.append(argv)
                return NO_REPORTER
            raise AssertionError(joined)

        by = {short(e): e for e in self.project(run)}
        entry = by["dim"]
        self.assertIn("pool-skew", {c["check"] for c in entry["candidates"]})
        self.assertNotIn("master-behind", self.ran(entry))
        self.assertEqual(self.calls, [])
        self.assertNotIn("checks_not_applicable", entry)
        self.assertIn(pr.UNEVALUATED_VERSION_NOT_JUDGED, self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])

    def test_a_cluster_the_budget_skips_keeps_last_weeks_report_file(self):
        """The ledger's open finding and SOP 3.11 point at the report file; a
        week the budget skips the cluster must leave it where it is, as must a
        run whose reporter fails: the collector reads only the per-run file it
        handed the reporter, so last week's report is never read back and
        never removed before a graded row replaces it."""
        import time as _time

        path = self.report_path("lag")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"members": [], "errors": [], "narrowed_to": ["us-central1/lag"], "week": "last"}, handle)
        self.calls = []

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps([cluster(name="lag", master=self.BEHIND)]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                self.calls.append(argv)
                return NO_REPORTER
            raise AssertionError(joined)

        by = {short(e): e for e in self.project(run, deadline=_time.monotonic() + 20)}
        self.assertEqual(self.calls, [])
        self.assertIn("readiness budget", self.unevaluated(by["lag"])[pr.UPGRADE_BLOCKED_CHECK])
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["week"], "last")
        # With budget, a run whose reporter fails leaves last week's file
        # where it is as well, and the per-run file is not left behind.
        self.project(run)
        self.assertEqual(len(self.calls), 1)
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["week"], "last")
        self.assertFalse(os.path.exists(path + pr.PENDING_SUFFIX))

    def test_a_static_cluster_with_a_pool_only_lag_and_a_clean_budget_read_is_a_clean_run_not_a_declaration(self):
        """The target matters only to the ceiling. On a static cluster whose
        control plane is still offered and whose pool is three minors behind,
        the pool's move is due, the ceiling does not block it, and the budget
        was graded clean: the check ran and found nothing, so it goes into
        `commands`, where a blocking budget would make it a candidate."""
        row = self.member("static", status="unknown", gap=None)
        row["channel"] = None
        row["target_version"] = None
        c = cluster(name="static", master=self.CURRENT, channel=None, node_pools=[pool("default-pool", "1.27.0-gke.1")])
        by = self.collect([c], [row])
        entry = by["static"]
        self.assertIn("pool-skew", {x["check"] for x in entry["candidates"]})
        self.assertNotIn("master-behind", {x["check"] for x in entry["candidates"]})
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn("checks_not_applicable", entry)
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.unevaluated(entry))
        self.assertEqual([x for x in entry["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK], [])

    def test_a_spent_fleet_budget_leaves_the_reporter_unrun(self):
        self.calls = []

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps([cluster(name="lag", master=self.BEHIND)]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                self.calls.append(argv)
                return NO_REPORTER
            raise AssertionError(joined)

        import time as _time

        # Twenty seconds of budget left when 3.11 starts: the reporter needs
        # thirty, so it is not run and the reason says so.
        by = {short(e): e for e in self.project(run, deadline=_time.monotonic() + 20)}
        self.assertEqual(self.calls, [])
        # No run was started, and the published reason says so rather than
        # blaming a reporter that never ran.
        self.assertEqual(
            self.unevaluated(by["lag"])[pr.UPGRADE_BLOCKED_CHECK],
            pr.UNEVALUATED_NOT_RUN_FORMAT.format(why=pr.UNEVALUATED_BUDGET_SPENT.format(budget=pr.READINESS_FLEET_BUDGET_S)),
        )

    def test_a_reporter_stopped_at_its_budget_says_so(self):
        by = self.collect([cluster(name="lag", master=self.BEHIND)], reporter_rc=pr.TIMEOUT_RC, write_report=False)
        reason = self.unevaluated(by["lag"])[pr.UPGRADE_BLOCKED_CHECK]
        # A run was started and stopped: this one is the reporter's.
        self.assertEqual(reason, pr.UNEVALUATED_REASON_FORMAT.format(why=pr.UNEVALUATED_TIMED_OUT.format(seconds=pr.READINESS_TIMEOUT_S)))

    def test_a_per_run_file_that_cannot_be_cleared_is_a_gap_that_names_the_file_not_a_directory(self):
        """A leftover per-run file the collector cannot remove (here a
        directory squatting on its name) stops the run before the reporter
        starts; the reason names the per-run file and says no run was made,
        and last week's report at the path is untouched."""
        pending = self.report_path() + pr.PENDING_SUFFIX
        os.makedirs(pending)
        with open(self.report_path(), "w", encoding="utf-8") as handle:
            handle.write("last week")
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", pdbs=[self.BUDGET])])
        entry = by["lag"]
        self.assertEqual(self.calls, [])
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        reason = self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK]
        self.assertTrue(reason.startswith(pr.UNEVALUATED_NOT_RUN_FORMAT.split("{why}")[0] + pr.UNEVALUATED_PENDING_FORMAT.split("{path}")[0] + pending), reason)
        self.assertNotIn("could not grade", reason)
        self.assertNotIn("scratch directory", reason)
        with open(self.report_path(), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "last week")

    def test_a_report_not_marked_as_narrowed_to_this_cluster_is_not_read(self):
        """The reporter marks a `--cluster` run's report with its specs. A full
        run's file, or one narrowed to another cluster, is not the report this
        invocation wrote, so its rows are not read as this cluster's grade."""
        row = self.member("lag", pdbs=[self.BUDGET])
        for found in (None, ["us-central1/other"]):
            with self.subTest(narrowed_to=found):
                self.calls = []

                def run(argv, **kwargs):
                    joined = " ".join(argv)
                    if "clusters list" in joined:
                        return run_of(0, json.dumps([cluster(name="lag", master=self.BEHIND)]))
                    if "get-server-config" in joined:
                        return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
                    if REPORTER_NEEDLE in joined:
                        self.calls.append(argv)
                        with open(argv[argv.index("--output") + 1], "w", encoding="utf-8") as handle:
                            json.dump({"members": [row], "errors": [], "narrowed_to": found}, handle)
                        return run_of(0)
                    raise AssertionError(f"unstubbed command: {joined}")

                entry = {short(e): e for e in self.project(run)}["lag"]
                self.assertEqual(len(self.calls), 1)
                self.assertEqual([c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK], [])
                self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
                self.assertIn("not marked as narrowed to us-central1/lag", self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])

    def test_a_malformed_report_costs_only_this_check(self):
        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps([cluster(name="lag", master=self.BEHIND)]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                with open(argv[argv.index("--output") + 1], "w", encoding="utf-8") as handle:
                    json.dump({"members": [{"cluster": "lag", "location": "us-central1", "readiness": "blocked"}], "narrowed_to": [argv[argv.index("--cluster") + 1]]}, handle)
                return run_of(0, "", "")
            raise AssertionError(joined)

        entries = self.project(run)
        entry = entries[0]
        self.assertEqual(entry["outcome"], "collected")
        self.assertIn("master-behind", self.ran(entry))
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertIn("not in the shape", self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])

    def test_a_declared_scope_reaches_the_reporter_as_the_one_project_being_read(self):
        """The reporter is a collector too: on a scoped install it refuses a
        bare `--project` (`fleet_scope_args`), so the run hands on
        `--scope-projects` naming the one project it is reading, between
        `--project` and `--cluster`, and the recorded command carries it. The
        sweep and the unread rows stay with this collector: with `--project`
        the reporter reads the scope only to pass that project through
        `override_error`, and the full `collector_args` would make the
        recorded command grow with the fleet."""
        self.addCleanup(pr.declared_scope.set, None, None)
        for scope_projects, scope_unread in (
            ("acme,ops-mgmt", "payments-staging=denied,declared-scope=unresolved"),
            ("acme", None),
        ):
            with self.subTest(scope_projects=scope_projects, scope_unread=scope_unread):
                pr.declared_scope.set(scope_projects, scope_unread)
                self.assertFalse(pr.declared_scope.args_missing)
                by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", pdbs=[self.BUDGET])])
                self.assertEqual(len(self.calls), 1)
                argv = self.calls[0]
                self.assertEqual(argv[argv.index("--project") : argv.index("--cluster") + 2], ["--project", "acme", "--scope-projects", "acme", "--cluster", "us-central1/lag"])
                self.assertNotIn(pr.fleet_scope_args.SCOPE_UNREAD_FLAG, argv)
                self.assertNotIn("ops-mgmt", " ".join(argv))
                recorded = next(c for c in by["lag"]["commands"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)["command"]
                self.assertIn("--scope-projects acme --cluster us-central1/lag", recorded)
                self.assertNotIn("payments-staging", recorded)
                self.assertEqual([x["check"] for x in by["lag"]["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK], [pr.UPGRADE_BLOCKED_CHECK])

    def test_the_recorded_command_does_not_grow_with_the_declared_scope(self):
        """`finish` refuses a `checks_run` command over
        `audit_report.MAX_COMMAND_CHARS`, and the agent copies the recorded
        command verbatim, so the sweep must not be in it: on a folder- or
        organisation-scoped install the project ids alone run past the limit.
        A hundred declared projects at the thirty characters a project id can
        have, with unread rows beside them, leave the command the length it
        has on a one-project scope, and the validator accepts it."""
        self.addCleanup(pr.declared_scope.set, None, None)
        projects = ["acme", *(f"org-unit-{i:03d}-payments-prod-eu1" for i in range(99))]
        self.assertEqual({len(p) for p in projects[1:]}, {30})
        pr.declared_scope.set(",".join(projects), ",".join(f"org-unit-{i:03d}-staging=denied" for i in range(20)))
        self.assertEqual(len(pr.declared_scope.projects), 100)
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", pdbs=[self.BUDGET])])
        recorded = next(c for c in by["lag"]["commands"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)["command"]
        self.assertLess(len(recorded), audit_report.MAX_COMMAND_CHARS, recorded)
        self.assertNotIn("org-unit-", recorded)
        self.assertEqual(audit_report.validate_check_command(recorded, "clusters[0].checks_run[0].command", pr.UPGRADE_BLOCKED_CHECK), recorded)

    def test_without_a_declared_scope_the_reporter_gets_a_bare_project(self):
        """No scope handed to this collector, no scope flags handed on: the
        reporter reads the project as before. The same on a scoped sandbox
        that handed no flags at all (`args_missing`): this collector refused
        to run before any reporter started, and the builder forwards nothing
        it does not have."""
        self.addCleanup(pr.declared_scope.set, None, None)
        self.addCleanup(os.environ.pop, pr.fleet_scope_args.SCOPE_DECLARED_ENV, None)
        for sandbox_says_declared in (False, True):
            with self.subTest(sandbox_says_declared=sandbox_says_declared):
                if sandbox_says_declared:
                    os.environ[pr.fleet_scope_args.SCOPE_DECLARED_ENV] = pr.fleet_scope_args.SCOPE_DECLARED_TRUE
                else:
                    os.environ.pop(pr.fleet_scope_args.SCOPE_DECLARED_ENV, None)
                pr.declared_scope.set(None, None)
                self.assertEqual(pr.declared_scope.args_missing, sandbox_says_declared)
                self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", pdbs=[self.BUDGET])])
                argv = self.calls[0]
                self.assertEqual(argv[argv.index("--project") : argv.index("--cluster") + 2], ["--project", "acme", "--cluster", "us-central1/lag"])
                self.assertNotIn(pr.fleet_scope_args.SCOPE_PROJECTS_FLAG, argv)
                self.assertNotIn(pr.fleet_scope_args.SCOPE_UNREAD_FLAG, argv)

    def test_a_malformed_row_costs_its_own_cluster_only(self):
        # One reporter run per behind cluster: a malformed row for one leaves
        # the other's declaration where the join put it (a static cluster on
        # the one lag the declaration is for, a pool ahead of its control plane).
        static = cluster(name="static", master=self.CURRENT, channel=None, node_pools=[pool("default-pool", "1.31.0-gke.1")])
        declared = {"cluster": "static", "location": "us-central1", "channel": None, "target_version": None, "readiness": {"status": "unknown", "note": "no target"}}
        malformed = {"cluster": "lag", "location": "us-central1", "readiness": "blocked"}
        by = self.collect([static, cluster(name="lag", master=self.BEHIND)], [declared, malformed])
        self.assertEqual([x["check"] for x in by["static"]["checks_not_applicable"]], [pr.UPGRADE_BLOCKED_CHECK])
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.unevaluated(by["static"]))
        self.assertNotIn("checks_not_applicable", by["lag"])
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(by["lag"]))
        self.assertEqual([u["check"] for u in by["lag"]["checks_unevaluated"]], [pr.UPGRADE_BLOCKED_CHECK])

    def test_a_no_channel_cluster_master_behind_did_not_judge_is_unevaluated_not_declared(self):
        # The SOP's 3.11: never declared on a cluster 3.1 did not judge. A
        # pool-skew-only behind cluster with no channel is such a cluster.
        pools = [pool("old-pool", "1.28.0-gke.1")]
        c = cluster(name="skewed", master="1.20.0-gke.1", channel=None, node_pools=pools)
        row = self.member("skewed", status="unknown", gap=None)
        row["channel"] = None
        row["target_version"] = None

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps([c]))
            if "get-server-config" in joined:
                return run_of(1, "", "denied")
            if REPORTER_NEEDLE in joined:
                with open(argv[argv.index("--output") + 1], "w", encoding="utf-8") as handle:
                    json.dump({"members": [row], "errors": [], "narrowed_to": [argv[argv.index("--cluster") + 1]]}, handle)
                return run_of(0, "", "")
            raise AssertionError(joined)

        by = {short(e): e for e in self.project(run)}
        entry = by["skewed"]
        self.assertNotIn("master-behind", self.ran(entry))
        self.assertNotIn("checks_not_applicable", entry)
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.unevaluated(entry))

    def test_the_metadata_phase_finishes_before_any_reporter_starts(self):
        # Two behind projects on one worker: both projects' listings and
        # baselines are read before either reporter runs, so a reporter never
        # holds a worker a project's ten checks are queued behind.
        order = []

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "projects list" in joined:
                return run_of(0, "p1\np2\n")
            if "config get-value project" in joined:
                return run_of(0, "p1\n")
            if "clusters list" in joined:
                order.append("list")
                return run_of(0, json.dumps([cluster(name="lag", master=self.BEHIND)]))
            if "get-server-config" in joined:
                order.append("baseline")
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                order.append("reporter")
                return NO_REPORTER
            return run_of(1, "", f"unstubbed: {joined}")

        manifest = pr.collect_fleet(run=run, now=NOW, max_workers=1)
        self.assertEqual(order.count("reporter"), 2, order)
        self.assertEqual(order.index("reporter"), len(order) - 2, order)
        collected = [c for c in manifest["clusters"] if c.get("outcome") == "collected"]
        self.assertEqual(len(collected), 2)

    def test_a_spent_budget_costs_3_11_alone(self):
        # The budget is measured from the collector's start; with none left,
        # every project still gets its ten checks and only 3.11 is unevaluated.
        calls = []

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "projects list" in joined:
                return run_of(0, "p1\n")
            if "config get-value project" in joined:
                return run_of(0, "p1\n")
            if "clusters list" in joined:
                return run_of(0, json.dumps([cluster(name="lag", master=self.BEHIND)]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                calls.append(argv)
                return NO_REPORTER
            return run_of(1, "", f"unstubbed: {joined}")

        with mock.patch.object(pr, "READINESS_FLEET_BUDGET_S", 0):
            manifest = pr.collect_fleet(run=run, now=NOW, max_workers=1)
        entry = next(c for c in manifest["clusters"] if c.get("outcome") == "collected")
        self.assertEqual(calls, [])
        self.assertIn("master-behind", self.ran(entry))
        self.assertIn("budget", self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])

    def test_a_crashed_3_11_phase_leaves_no_cluster_without_the_check_and_overwrites_nothing(self):
        """When a project's 3.11 phase raises, every collected cluster it had
        not reached is unevaluated with the crash as the reason, once, and the
        reason names the phase, not a report no reporter wrote; a declaration
        it had already made stands."""

        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "projects list" in joined:
                return run_of(0, "p1\n")
            if "config get-value project" in joined:
                return run_of(0, "p1\n")
            if "clusters list" in joined:
                return run_of(0, json.dumps([cluster(name="cur", master=self.CURRENT), cluster(name="lag", master=self.BEHIND)]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            return run_of(1, "", f"unstubbed: {joined}")

        def crash(project, entries, **kwargs):
            # The phase declared the first cluster, then died.
            entries[0]["checks_not_applicable"] = [{"check": pr.UPGRADE_BLOCKED_CHECK, "reason": pr.NOT_BEHIND_REASON}]
            raise RuntimeError("boom")

        with mock.patch.object(pr, "collect_upgrade_blocked", side_effect=crash):
            manifest = pr.collect_fleet(run=run, now=NOW, max_workers=1)
        by = {short(e): e for e in manifest["clusters"] if e.get("outcome") == "collected"}
        self.assertEqual(
            [x["check"] for x in by["cur"]["checks_not_applicable"]],
            [pr.UPGRADE_BLOCKED_CHECK, pr.SYSTEM_CRD_WEBHOOK_CHECK],
        )
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.unevaluated(by["cur"]))
        reasons = [u["reason"] for u in by["lag"].get("checks_unevaluated") or [] if u["check"] == pr.UPGRADE_BLOCKED_CHECK]
        self.assertEqual(reasons, [pr.UNEVALUATED_NOT_RUN_FORMAT.format(why=pr.UNEVALUATED_PHASE_CRASHED.format(error="RuntimeError"))])
        self.assertNotIn("not in the shape", reasons[0])

    def test_an_unknown_row_carries_the_reporters_note(self):
        # The row as the reporter writes it with no target: every pool's skew
        # ungraded, so the ceiling, which applies on this lag, was not read.
        row = self.member("lag", status="unknown")
        row["target_version"] = None
        row["readiness"]["skew"]["unknown"] = ["default-pool"]
        row["readiness"]["note"] = "no target; exclusion scope and skew not graded"
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [row])
        self.assertIn("no target; exclusion scope and skew not graded", self.unevaluated(by["lag"])[pr.UPGRADE_BLOCKED_CHECK])

    def test_an_unknown_that_rests_on_an_undecided_exclusion_alone_is_the_check_running_clean(self):
        """`readiness_status` folds a maintenance exclusion the reporter could
        not decide (an unparsable time, a scope it does not know) into
        `unknown`. The exclusion is 3.8's subject and moves this check in
        neither direction: the budget read answered and the ceiling was
        graded, so the row is the check running clean, in `commands`, not a
        limitation that holds the stream partial and keeps last week's finding
        open. A budget block beside the same exclusion is still a candidate."""
        c = cluster(name="lag", master=self.BEHIND)
        row = self.member("lag", status="unknown")
        row["readiness"]["maintenance"]["undecided_exclusions"] = ["freeze"]
        row["readiness"]["note"] = "exclusion(s) not evaluated: freeze"
        entry = self.collect([c], [row])["lag"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.unevaluated(entry))
        self.assertNotIn("checks_not_applicable", entry)
        self.assertEqual([x for x in entry["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK], [])
        held = self.member("lag", status="blocked", pdbs=[self.BUDGET])
        held["readiness"]["maintenance"]["undecided_exclusions"] = ["freeze"]
        entry = self.collect([c], [held])["lag"]
        self.assertEqual([x["severity"] for x in entry["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK], [pr.CRITICAL])

    def test_a_pool_whose_skew_the_reporter_could_not_grade_is_a_gap_only_where_the_ceiling_applies(self):
        """The sibling route into `unknown`: a pool whose skew the reporter could
        not grade. Where the ceiling can block the upgrade due (a behind
        control plane) a cause 3.11 reads was left ungraded, so the row is
        unevaluated with the reporter's note; a budget block beside it is
        still a candidate, blocked beating unknown; on a pool-only lag the
        ceiling blocks nothing that is due, the budget read answered, and the
        row is the check running clean."""
        row = self.member("lag", status="unknown")
        row["readiness"]["skew"]["unknown"] = ["odd-pool"]
        row["readiness"]["note"] = "skew not graded for odd-pool"
        entry = self.collect([cluster(name="lag", master=self.BEHIND)], [row])["lag"]
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertIn("skew not graded for odd-pool", self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])
        held = self.member("lag", status="blocked", pdbs=[self.BUDGET])
        held["readiness"]["skew"]["unknown"] = ["odd-pool"]
        entry = self.collect([cluster(name="lag", master=self.BEHIND)], [held])["lag"]
        self.assertEqual([x["severity"] for x in entry["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK], [pr.CRITICAL])
        pools = [pool("default-pool", "1.27.0-gke.1")]
        row = self.member("skewed", status="unknown", gap=0)
        row["readiness"]["skew"]["unknown"] = ["default-pool"]
        entry = self.collect([cluster(name="skewed", master=self.CURRENT, node_pools=pools)], [row])["skewed"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.unevaluated(entry))

    def test_a_report_with_no_rows_names_the_reporters_own_error(self):
        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps([cluster(name="lag", master=self.BEHIND)]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
            if REPORTER_NEEDLE in joined:
                with open(argv[argv.index("--output") + 1], "w", encoding="utf-8") as handle:
                    json.dump({"members": [], "errors": [{"project": "acme", "message": "clusters list: 503 backend error"}], "narrowed_to": [argv[argv.index("--cluster") + 1]]}, handle)
                return run_of(pr.READINESS_EXIT_PARTIAL, "", "")
            raise AssertionError(joined)

        by = {short(e): e for e in self.project(run)}
        reason = self.unevaluated(by["lag"])[pr.UPGRADE_BLOCKED_CHECK]
        self.assertIn("503 backend error", reason)
        self.assertNotIn(pr.UNEVALUATED_EMPTY_REPORT, reason)

    def test_a_report_with_no_rows_and_no_error_says_the_listing_did_not_include_the_cluster(self):
        by = self.collect([cluster(name="lag", master=self.BEHIND)], members=[])
        reason = self.unevaluated(by["lag"])[pr.UPGRADE_BLOCKED_CHECK]
        self.assertIn("did not include this cluster", reason)

    def test_a_scratch_directory_that_cannot_be_made_is_the_reason_given(self):
        blocker = os.path.join(self.scratch.name, "not-a-directory")
        with open(blocker, "w", encoding="utf-8") as handle:
            handle.write("")
        with mock.patch.dict(os.environ, {pr.SCRATCH_DIR_ENV: os.path.join(blocker, "scratch")}):
            by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", pdbs=[self.BUDGET])])
        reason = self.unevaluated(by["lag"])[pr.UPGRADE_BLOCKED_CHECK]
        self.assertTrue(reason.startswith(pr.UNEVALUATED_NOT_RUN_FORMAT.split("{why}")[0] + pr.UNEVALUATED_SCRATCH_FORMAT.split("{path}")[0]), reason)
        self.assertNotIn("could not grade", reason)
        self.assertIn(blocker, reason)
        self.assertEqual(self.calls, [])

    def test_the_scratch_root_is_the_siblings_not_hermes_home(self):
        with mock.patch.dict(os.environ, {"HERMES_HOME": "/nowhere/profiles/platform"}):
            self.assertEqual(pr._scratch_dir(), self.scratch.name)
        with mock.patch.dict(os.environ, {"HERMES_HOME": "/nowhere"}, clear=True):
            self.assertEqual(pr._scratch_dir(), pr.DEFAULT_SCRATCH_DIR)

    def test_a_current_cluster_is_declared_not_applicable_and_the_reporter_is_not_run(self):
        by = self.collect([cluster(name="cur", master=self.CURRENT)])
        entry = by["cur"]
        self.assertEqual(entry["checks_not_applicable"], [{"check": pr.UPGRADE_BLOCKED_CHECK, "reason": pr.NOT_BEHIND_REASON}])
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertEqual(self.calls, [])

    def test_a_mixed_project_runs_the_reporter_for_the_behind_cluster_only_and_declares_the_current_one(self):
        by = self.collect(
            [cluster(name="lag", master=self.BEHIND), cluster(name="cur", master=self.CURRENT)],
            [self.member("lag", pdbs=[self.BUDGET]), self.member("cur", status="ready", gap=0)],
        )
        self.assertEqual(len(self.calls), 1)
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(by["lag"]))
        self.assertNotIn("checks_not_applicable", by["lag"])
        self.assertEqual({c["check"] for c in by["cur"]["checks_not_applicable"]}, {pr.UPGRADE_BLOCKED_CHECK})

    def test_a_pool_skew_candidate_also_makes_the_cluster_behind(self):
        pools = [pool("default-pool", "1.27.0-gke.1")]
        by = self.collect([cluster(name="skewed", master=self.CURRENT, node_pools=pools)], [self.member("skewed", pdbs=[self.BUDGET], gap=0)])
        entry = by["skewed"]
        self.assertIn("pool-skew", {c["check"] for c in entry["candidates"]})
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        hit = next(c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn(pr.LAG_POOL_ONLY, hit["impact"])

    def test_a_pool_only_lag_blocked_by_skew_alone_is_the_check_running_clean(self):
        """The control plane sits at its channel default and a pool is three
        minors behind it, so the upgrade due is the pool's: the ceiling does
        not refuse a pool moving toward its control plane, and 3.2 already
        carries the pool, so the check ran and found nothing."""
        pools = [pool("default-pool", "1.27.0-gke.1")]
        by = self.collect([cluster(name="skewed", master=self.CURRENT, node_pools=pools)], [self.member("skewed", skew=["default-pool"], gap=0)])
        entry = by["skewed"]
        self.assertIn("pool-skew", {c["check"] for c in entry["candidates"]})
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertEqual([c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK], [])

    def test_a_pool_only_lag_with_a_failed_budget_read_is_unevaluated_even_when_skew_blocks(self):
        """The ceiling blocks nothing that is due on a pool-only lag, so the
        one cause that could, a budget on the pool drain, is the read that
        failed: a gap, not a clean run, whatever the skew arm says."""
        pools = [pool("default-pool", "1.27.0-gke.1")]
        row = self.member("skewed", skew=["default-pool"], read_error="kubectl: forbidden", gap=0)
        by = self.collect([cluster(name="skewed", master=self.CURRENT, node_pools=pools)], [row])
        entry = by["skewed"]
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertEqual([c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK], [])
        self.assertIn("kubectl: forbidden", self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])

    def test_a_failed_budget_read_on_a_pool_ahead_channel_cluster_is_no_gap_where_the_budget_does_not_apply(self):
        """On a pool-ahead lag the control-plane move drains no node, so the
        budget's answer is discarded whatever it is (a blocking budget is the
        check running clean there); a budget read the reporter could not make
        costs nothing either, and the ceiling's grade decides. The sibling,
        where the budget applies and the read fails, stays a gap."""
        ahead = cluster(name="ahead", master=self.CURRENT, channel="REGULAR", node_pools=[pool("default-pool", "1.31.0-gke.1")])
        row = self.member("ahead", status="unknown", read_error="kubectl: forbidden", gap=0)
        entry = self.collect([ahead], [row])["ahead"]
        self.assertEqual({x["check"] for x in entry["candidates"]} & {"master-behind", "pool-skew"}, {"pool-skew"})
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn("checks_unevaluated", entry)
        self.assertEqual([x for x in entry["candidates"] if x["check"] == pr.UPGRADE_BLOCKED_CHECK], [])
        # The same failed read with the ceiling ungraded: a gap, and the reason
        # names the ceiling's note, not the read whose answer would be discarded.
        row = self.member("ahead", status="unknown", read_error="kubectl: forbidden", gap=0)
        row["readiness"]["skew"]["unknown"] = ["default-pool"]
        row["readiness"]["note"] = "skew not graded for default-pool"
        reason = self.unevaluated(self.collect([ahead], [row])["ahead"])[pr.UPGRADE_BLOCKED_CHECK]
        self.assertIn("skew not graded for default-pool", reason)
        self.assertNotIn("kubectl: forbidden", reason)
        # Where the budget applies (a behind control plane), the failed read is the gap it was.
        entry = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", status="unknown", read_error="kubectl: forbidden")])["lag"]
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertIn("kubectl: forbidden", self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])

    def test_a_pool_only_lag_blocked_by_a_budget_and_skew_names_the_held_pool_drain_only(self):
        pools = [pool("default-pool", "1.27.0-gke.1")]
        by = self.collect([cluster(name="skewed", master=self.CURRENT, node_pools=pools)], [self.member("skewed", pdbs=[self.BUDGET], skew=["default-pool"], gap=0)])
        hit = next(c for c in by["skewed"]["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertIn(pr.LAG_POOL_ONLY, hit["impact"])
        self.assertIn("would be held, not stopped", hit["impact"])
        self.assertNotIn("skew ceiling", hit["excerpt"])
        self.assertNotIn("will not move the control plane", hit["impact"])

    def test_an_unknown_grade_is_unevaluated_not_clean(self):
        """A row the reporter could not grade is a coverage gap, never an
        asserted blocker and never a clean pass: the manifest says so in
        `checks_unevaluated`, which makes `finish` demand a limitations line."""
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", status="unknown", read_error="kubectl: forbidden")])
        entry = by["lag"]
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertNotIn("checks_not_applicable", entry)
        self.assertEqual([c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK], [])
        self.assertIn("kubectl: forbidden", self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])

    def test_a_missing_row_is_unevaluated(self):
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("other", pdbs=[self.BUDGET])])
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(by["lag"]))
        self.assertIn(pr.UNEVALUATED_NO_ROW, self.unevaluated(by["lag"])[pr.UPGRADE_BLOCKED_CHECK])

    def test_a_block_for_a_cause_this_join_does_not_know_is_unevaluated(self):
        """The reporter may learn a new blocking cause (a fail-closed webhook,
        say) before this join does. Recording that row as run-and-clean would
        publish an all-clear over an upgrade the reporter says will not
        complete, so it is ungraded until the cause is known here."""
        row = self.member("lag", status="blocked")
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [row])
        entry = by["lag"]
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertEqual([c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK], [])
        self.assertIn(pr.UNEVALUATED_UNRECOGNISED_BLOCK, self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])

    def test_a_stale_report_is_never_read_back(self):
        """The per-run file has a fixed name, so a collector killed between the
        reporter's write and the clean-up (the terminal's 600-second kill, an
        evicted pod) leaves a complete, graded report at it. Next week a
        reporter that dies before writing must not have that file read back
        as its report and last week's budget republished: the collector
        clears the per-run file before the run. The report at the path the
        ledger points at is the second seed: it is not read either, and it
        stays, neither removed nor replaced by the leftover."""
        pending = self.report_path() + pr.PENDING_SUFFIX
        os.makedirs(os.path.dirname(pending), exist_ok=True)
        with open(pending, "w", encoding="utf-8") as handle:
            json.dump({"members": [self.member("lag", pdbs=[self.BUDGET])], "errors": [], "narrowed_to": ["us-central1/lag"]}, handle)
        last_week = json.dumps({"members": [], "errors": [], "narrowed_to": ["us-central1/lag"], "week": "last"})
        with open(self.report_path(), "w", encoding="utf-8") as handle:
            handle.write(last_week)
        by = self.collect([cluster(name="lag", master=self.BEHIND)], reporter_rc=pr.READINESS_EXIT_PARTIAL, write_report=False)
        entry = by["lag"]
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertEqual([c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK], [])
        self.assertIn("no readable report", self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])
        # The leftover is gone, and last week's report at the path the finding
        # points at was neither read nor replaced by it.
        self.assertFalse(os.path.exists(pending))
        with open(self.report_path(), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), last_week)

    def test_a_reporter_that_times_out_or_fails_leaves_last_weeks_report_where_the_command_points(self):
        """The ledger's open finding carries the recorded command and, past
        three budgets, the count forms, both naming the report path. A week
        the reporter is stopped at its budget or exits non-zero, that file is
        last week's graded report, kept byte for byte, and the per-run file
        the reporter was handed is gone."""
        last_week = json.dumps({"members": [self.member("lag", pdbs=[self.BUDGET])], "errors": [], "narrowed_to": ["us-central1/lag"], "week": "last"}, indent=2)
        for rc, reason in ((pr.TIMEOUT_RC, "ran past its budget"), (2, "failed (rc 2)")):
            with self.subTest(rc=rc):
                with open(self.report_path(), "w", encoding="utf-8") as handle:
                    handle.write(last_week)
                by = self.collect([cluster(name="lag", master=self.BEHIND)], reporter_rc=rc, write_report=False)
                entry = by["lag"]
                argv = self.calls[0]
                self.assertEqual(argv[argv.index("--output") + 1], self.report_path() + pr.PENDING_SUFFIX)
                self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
                self.assertIn(reason, self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])
                with open(self.report_path(), encoding="utf-8") as handle:
                    self.assertEqual(handle.read(), last_week)
                self.assertFalse(os.path.exists(self.report_path() + pr.PENDING_SUFFIX))

    def test_a_graded_run_moves_its_report_onto_the_path_the_recorded_command_names(self):
        """The reporter writes a per-run file; once the row is graded the
        collector moves it onto the report path, in place of last week's, and
        the recorded command names that path, not the per-run file."""
        with open(self.report_path(), "w", encoding="utf-8") as handle:
            json.dump({"members": [], "errors": [], "narrowed_to": ["us-central1/lag"], "week": "last"}, handle)
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", pdbs=[self.BUDGET])])
        entry = by["lag"]
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        argv = self.calls[0]
        self.assertEqual(argv[argv.index("--output") + 1], self.report_path() + pr.PENDING_SUFFIX)
        recorded = next(c for c in entry["commands"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)["command"]
        self.assertIn(f"--output {self.report_path()} --state-dir", recorded)
        with open(self.report_path(), encoding="utf-8") as handle:
            written = json.load(handle)
        self.assertNotIn("week", written)
        self.assertEqual(written["members"][0]["cluster"], "lag")
        self.assertFalse(os.path.exists(self.report_path() + pr.PENDING_SUFFIX))

    def test_a_partial_exit_still_vouches_for_the_rows_it_graded(self):
        """The reporter exits 1 when any member in the project errored and
        still writes the rest; the grade is per row, so a graded row is
        evidence whatever another cluster did to the exit code."""
        by = self.collect(
            [cluster(name="lag", master=self.BEHIND), cluster(name="lag2", master=self.BEHIND)],
            [self.member("lag", pdbs=[self.BUDGET]), self.member("lag2", status="unknown", read_error="timeout")],
            reporter_rc=pr.READINESS_EXIT_PARTIAL,
        )
        record = next(c for c in by["lag"]["commands"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertEqual(record["rc"], 0)
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(by["lag2"]))

    def test_a_reporter_that_fails_outright_is_unevaluated_everywhere(self):
        by = self.collect([cluster(name="lag", master=self.BEHIND)], reporter_rc=2, write_report=False)
        entry = by["lag"]
        self.assertEqual(entry["outcome"], "collected")
        self.assertIn("master-behind", self.ran(entry))
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(entry))
        self.assertIn("rc 2", self.unevaluated(entry)[pr.UPGRADE_BLOCKED_CHECK])

    def test_a_report_the_reporter_did_not_write_is_a_gap_not_a_crash(self):
        by = self.collect([cluster(name="lag", master=self.BEHIND)], reporter_rc=0, write_report=False)
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, self.ran(by["lag"]))
        self.assertIn("no readable report", self.unevaluated(by["lag"])[pr.UPGRADE_BLOCKED_CHECK])

    def test_an_unevaluated_cluster_needs_a_limitations_line_to_publish(self):
        by = self.collect([cluster(name="lag", master=self.BEHIND)], [self.member("lag", status="unknown", read_error="timeout")])
        entry = by["lag"]
        manifest = {"audit": "security-patch-orchestrator", "clusters": [entry]}
        doc_cluster = {"name": entry["name"], "checks_run": [{"check": c["check"], "command": c["command"]} for c in entry["commands"]]}
        data = {"audit": "security-patch-orchestrator", "scope": {"clusters": [doc_cluster]}}
        with self.assertRaises(audit_report.ValidationError):
            audit_report.cross_check_manifest(data, manifest)
        doc_cluster["limitations"] = "upgrade-blocked: the readiness reporter could not grade this cluster (timeout)"
        audit_report.cross_check_manifest(data, manifest)  # must not raise

    def test_the_document_the_sop_tells_the_agent_to_write_survives_the_cross_check(self):
        """Copy `commands` into checks_run and the manifest's
        checks_not_applicable into the document's, on a behind cluster and a
        current one, and `finish` accepts both."""
        by = self.collect(
            [cluster(name="lag", master=self.BEHIND), cluster(name="cur", master=self.CURRENT)],
            [self.member("lag", pdbs=[self.BUDGET]), self.member("cur", status="ready", gap=0)],
        )
        manifest = {"audit": "security-patch-orchestrator", "clusters": list(by.values())}
        data = {
            "audit": "security-patch-orchestrator",
            "scope": {
                "clusters": [
                    {
                        "name": e["name"],
                        "checks_run": [{"check": c["check"], "command": c["command"]} for c in e["commands"]],
                        "checks_not_applicable": [dict(c) for c in e.get("checks_not_applicable") or []],
                    }
                    for e in by.values()
                ]
            },
        }
        audit_report.cross_check_manifest(data, manifest)  # must not raise
        # Claiming the check ran on the current cluster is the contradiction
        # the manifest exists to catch.
        data["scope"]["clusters"][1]["checks_run"].append({"check": pr.UPGRADE_BLOCKED_CHECK, "command": "fleet_upgrade_report.py --readiness"})
        with self.assertRaises(audit_report.ValidationError):
            audit_report.cross_check_manifest(data, manifest)


class ManifestComposesWithAuditReportTest(unittest.TestCase):
    def test_checks_run_copied_from_a_collected_cluster_survives_cross_check(self):
        c = cluster()
        responses = {
            # A full discovery rather than `--project`, whose unenumerated row
            # would owe the document a scope.skipped entry of its own.
            "config get-value project": run_of(0, "acme\n"),
            "projects list": run_of(0, "acme\n"),
            "clusters list": run_of(0, json.dumps([c])),
            "get-server-config": run_of(0, json.dumps(server_config())),
            "regions describe": EMPTY_REGION_QUOTAS,
            "instance-groups managed list": run_of(0, "[]"),
            "recommender insights list": run_of(0, "[]"),
        }

        def run(argv, **kwargs):
            joined = " ".join(argv)
            for needle, result in responses.items():
                if needle in joined:
                    return result
            raise AssertionError(joined)

        manifest = pr.collect_fleet(run=run, now=NOW)
        entry = manifest["clusters"][0]
        data = {
            "audit": "security-patch-orchestrator",
            "scope": {"clusters": [{"name": entry["name"], "checks_run": [{"check": c["check"], "command": c["command"]} for c in entry["commands"]]}]},
        }
        audit_report.cross_check_manifest(data, manifest)  # must not raise

    def test_a_check_absent_from_the_manifest_is_rejected(self):
        c = cluster()
        responses = {
            # A full discovery rather than `--project`, whose unenumerated row
            # would owe the document a scope.skipped entry of its own.
            "config get-value project": run_of(0, "acme\n"),
            "projects list": run_of(0, "acme\n"),
            "clusters list": run_of(0, json.dumps([c])),
            "get-server-config": run_of(1, "", "denied"),
            "recommender insights list": run_of(0, "[]"),
        }

        def run(argv, **kwargs):
            joined = " ".join(argv)
            for needle, result in responses.items():
                if needle in joined:
                    return result
            raise AssertionError(joined)

        manifest = pr.collect_fleet(run=run, now=NOW)
        entry = manifest["clusters"][0]
        data = {
            "audit": "security-patch-orchestrator",
            "scope": {"clusters": [{"name": entry["name"], "checks_run": [{"check": "master-behind", "command": "x"}]}]},
        }
        with self.assertRaises(audit_report.ValidationError):
            audit_report.cross_check_manifest(data, manifest)



class DeclaredScopeFromTheToolTest(unittest.TestCase):
    """The declared scope the agent carries from the platform_control fleet_scope
    tool (`--scope-projects`, `--scope-unread`) is the sweep: nothing is listed,
    an unread declared project is the one note, and without the flags the
    listing runs as before."""

    def setUp(self):
        # The variable half of the operator's answer, per test as well as at
        # import; the file half is pointed at a path that does not exist above.
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("KUBEAGENTS_SCOPE_DECLARED", None)
        pr.declared_scope.set(None, None)

    def tearDown(self):
        os.environ.pop("KUBEAGENTS_SCOPE_DECLARED", None)
        pr.declared_scope.set(None, None)

    def test_the_declared_scope_is_swept_and_nothing_is_listed(self):
        def run(argv, **kwargs):
            raise AssertionError(f"the declared scope is the sweep; nothing should be listed: {argv}")

        pr.declared_scope.set("ops-mgmt,payments-prod", "payments-staging=denied")
        discovery = pr.discover_fleet(None, run=run)
        self.assertEqual(discovery.projects, ["ops-mgmt", "payments-prod"])
        self.assertIsNone(discovery.error)
        self.assertIn("payments-staging (denied)", discovery.partial)
        self.assertIn("fleet_scope tool", discovery.partial)

    def test_every_declared_project_read_leaves_no_note(self):
        pr.declared_scope.set("ops-mgmt payments-prod", "")
        discovery = pr.discover_fleet(None, run=lambda *a, **k: run_of(1))
        self.assertEqual((discovery.projects, discovery.partial), (["ops-mgmt", "payments-prod"], None))

    def test_without_the_flags_the_listing_runs_as_before(self):
        def run(argv, **kwargs):
            if argv[:2] == ["gcloud", "config"]:
                return run_of(0, "acme\n")
            return run_of(0, "acme\nother\n")

        pr.declared_scope.set(None, None)
        self.assertEqual(pr.discover_fleet(None, run=run).projects, ["acme", "other"])

    def test_a_project_override_inside_the_declared_scope_wins_and_one_outside_is_refused(self):
        # With a declared scope the override is still a single-project run, but
        # it cannot name a project the scope does not list, and it cannot run
        # at all on a scoped sandbox without the tool's flags.
        pr.declared_scope.set("ops-mgmt,payments-prod", None)
        self.assertEqual(pr.discover_fleet("payments-prod", run=lambda *a, **k: run_of(1)).projects, ["payments-prod"])
        outside = pr.discover_fleet("acme-only", run=lambda *a, **k: run_of(1))
        self.assertEqual(outside.projects, [])
        self.assertIn("declared scope does not list", outside.error)
        with mock.patch.dict(os.environ, {"KUBEAGENTS_SCOPE_DECLARED": "true"}):
            pr.declared_scope.set(None, None)
            self.assertIn("got no collector_args", pr.discover_fleet("ops-mgmt", run=lambda *a, **k: run_of(1)).error)
        pr.declared_scope.set(None, None)
        self.assertEqual(pr.discover_fleet("acme-only", run=lambda *a, **k: run_of(1)).projects, ["acme-only"])

    def test_main_hands_the_flags_to_the_resolver(self):
        # The wiring the SOP relies on: the three flags main parses reach the
        # holder the resolver reads, before anything else runs.
        with mock.patch.object(pr.declared_scope, "set", side_effect=SystemExit(0)) as handed, self.assertRaises(SystemExit):
            pr.main(["--scope-projects", "ops-mgmt,payments-prod", "--scope-unread", "payments-staging=denied", "--scope-exclude-clusters", "ops-mgmt/us-central1/lane-b"])
        handed.assert_called_once_with("ops-mgmt,payments-prod", "payments-staging=denied", "ops-mgmt/us-central1/lane-b")


    def test_a_cluster_the_scope_excludes_is_dropped_from_the_listing(self):
        # #3081: spec.scope.exclude.clusters bounds every fleet read, so an
        # excluded cluster in a swept project is neither audited nor recorded.
        pr.declared_scope.set("acme", None, "acme/us-central1/lane-b")
        self.addCleanup(pr.declared_scope.set, None, None)
        clusters = [cluster(name="ka-today"), cluster(name="lane-b")]
        issued = []

        def run(argv, **kwargs):
            joined = " ".join(argv)
            issued.append(joined)
            if "clusters list" in joined:
                return run_of(0, json.dumps(clusters))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config()))
            if "regions describe" in joined:
                return EMPTY_REGION_QUOTAS
            if "instance-groups managed list" in joined:
                return run_of(0, "[]")
            raise AssertionError(f"unstubbed command: {joined}")

        with mock.patch("sys.stderr"):
            entries = pr.collect_project("acme", run=run, now=NOW)
        self.assertEqual([short(e) for e in entries], ["ka-today"])
        self.assertFalse([c for c in issued if "lane-b" in c], "an excluded cluster is never read")

    def test_a_declared_scope_with_nothing_readable_sweeps_nothing_and_lists_nothing(self):
        # `--scope-unread` alone (what collector_args carries when no declared
        # project was readable) is a boundary with nothing inside it: the run
        # reports that and must not widen to the listing.
        pr.declared_scope.set(None, "payments-staging=denied")
        discovery = pr.discover_fleet(None, run=lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing should be listed")))
        self.assertEqual(discovery.projects, [])
        self.assertIn("no project this install could read", discovery.error)
        self.assertIn("payments-staging (denied)", discovery.error)

    def test_the_flags_are_parsed_from_the_command_line(self):
        proc = subprocess.run([sys.executable, pr.__file__, "--help"], capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--scope-projects", proc.stdout)
        self.assertIn("--scope-unread", proc.stdout)

class SurgeQuotaCheckTest(unittest.TestCase):
    """3.12 `upgrade-surge-quota-insufficient`: regional GCE quota headroom for
    node-pool surge and blue-green upgrades."""

    def _collect(self, clusters, *, quotas=None, migs=None, quotas_rc=0, quotas_stderr=""):
        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps(clusters))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(server_config()))
            if "regions describe" in joined:
                if quotas_rc != 0:
                    return run_of(quotas_rc, "", quotas_stderr)
                return run_of(0, json.dumps({"quotas": quotas if quotas is not None else []}))
            if "instance-groups managed list" in joined:
                return run_of(0, json.dumps(migs if migs is not None else []))
            raise AssertionError(f"unstubbed: {joined}")

        return pr.collect_project("acme", run=run, now=NOW)

    def test_flags_surge_and_blue_green_shortfalls_on_nodepool_objects(self):
        c3_pool = pool(
            "surge-quota-pool",
            initialNodeCount=1,
            config={"imageType": "COS_CONTAINERD", "machineType": "c3-standard-176", "diskType": "pd-balanced", "diskSizeGb": 100},
            upgradeSettings={"strategy": "SURGE", "maxSurge": 1, "maxUnavailable": 0},
        )
        bg_pool = pool(
            "bg-pool",
            initialNodeCount=2,
            config={"imageType": "COS_CONTAINERD", "machineType": "n2-standard-8"},
            upgradeSettings={"strategy": "BLUE_GREEN"},
        )
        bg_auto = pool(
            "bg-auto",
            initialNodeCount=2,
            config={"imageType": "COS_CONTAINERD", "machineType": "n2-standard-8"},
            upgradeSettings={"strategy": "BLUE_GREEN", "blueGreenSettings": {"autoscaledRolloutPolicy": {}}},
        )
        reconciling_pool = pool(
            "upgrading-pool",
            status="RECONCILING",
            initialNodeCount=1,
            config={"imageType": "COS_CONTAINERD", "machineType": "c3-standard-176"},
            upgradeSettings={"strategy": "SURGE", "maxSurge": 1},
        )
        c = cluster(name="prod", location="us-central1-a", node_pools=[c3_pool, bg_pool, bg_auto, reconciling_pool])
        quotas = [
            {"metric": "CPUS", "limit": 1000.0, "usage": 192.0},
            {"metric": "C3_CPUS", "limit": 300.0, "usage": 176.0},
            {"metric": "N2_CPUS", "limit": 24.0, "usage": 16.0},
        ]
        [entry] = self._collect([c], quotas=quotas)
        found = [cand for cand in entry["candidates"] if cand["check"] == pr.SURGE_QUOTA_CHECK]
        self.assertEqual([(f["object"], f["severity"]) for f in found], [("NodePool/surge-quota-pool", "major"), ("NodePool/bg-pool", "major")])
        self.assertFalse(found[0]["impact_authoritative"])
        self.assertIn("C3_CPUS", found[0]["excerpt"])
        self.assertIn("N2_CPUS", found[1]["excerpt"])
        cmd_by_check = {cmd["check"]: cmd["command"] for cmd in entry["commands"]}
        self.assertIn("gcloud compute regions describe us-central1", cmd_by_check[pr.SURGE_QUOTA_CHECK])

    def test_scale_to_zero_mig_bounds_surge_need_to_zero(self):
        url = "https://www.googleapis.com/compute/v1/projects/acme/zones/us-central1-a/instanceGroupManagers/gke-prod-zero-grp"
        zero_pool = pool(
            "zero-pool",
            initialNodeCount=2,
            instanceGroupUrls=[url],
            config={"imageType": "COS_CONTAINERD", "machineType": "c3-standard-176"},
            upgradeSettings={"strategy": "SURGE", "maxSurge": 1},
        )
        c = cluster(name="prod", location="us-central1-a", node_pools=[zero_pool])
        quotas = [{"metric": "C3_CPUS", "limit": 300.0, "usage": 250.0}]
        migs = [{"selfLink": url, "targetSize": 0}]
        [entry] = self._collect([c], quotas=quotas, migs=migs)
        self.assertEqual([cand for cand in entry["candidates"] if cand["check"] == pr.SURGE_QUOTA_CHECK], [])

    def test_autopilot_declares_surge_quota_not_applicable(self):
        c = cluster(name="ap", location="us-central1", autopilot=True)
        [entry] = self._collect([c], quotas=[{"metric": "CPUS", "limit": 1.0, "usage": 1.0}])
        self.assertNotIn(pr.SURGE_QUOTA_CHECK, {cmd["check"] for cmd in entry["commands"]})
        self.assertNotIn(pr.SURGE_QUOTA_CHECK, {u["check"] for u in entry.get("checks_unevaluated", [])})
        na = {item["check"]: item["reason"] for item in entry.get("checks_not_applicable", [])}
        self.assertIn(pr.SURGE_QUOTA_CHECK, na)
        self.assertIn("Autopilot", na[pr.SURGE_QUOTA_CHECK])

    def test_failed_region_quotas_read_degrades_to_checks_unevaluated(self):
        c = cluster(name="prod", location="us-central1-a")
        with mock.patch("sys.stderr"):
            [entry] = self._collect([c], quotas_rc=1, quotas_stderr="PERMISSION_DENIED: compute.regions.get")
        self.assertNotIn(pr.SURGE_QUOTA_CHECK, {cmd["check"] for cmd in entry["commands"]})
        uneval = {item["check"]: item["reason"] for item in entry.get("checks_unevaluated", [])}
        self.assertIn(pr.SURGE_QUOTA_CHECK, uneval)
        self.assertIn("PERMISSION_DENIED", uneval[pr.SURGE_QUOTA_CHECK])

    def test_n4_and_c4_pools_are_noted_not_passed_and_not_a_coverage_gap(self):
        # `regions describe` lists no N4_CPUS or C4_CPUS: the check runs on the
        # pools' other quotas and names the unmeasured family in `notes`.
        def surge_pool(name, machine_type, **config):
            return pool(name, initialNodeCount=1, config={"imageType": "COS_CONTAINERD", "machineType": machine_type, **config}, upgradeSettings={"strategy": "SURGE", "maxSurge": 1})

        c = cluster(
            name="prod",
            location="us-central1-a",
            node_pools=[
                surge_pool("n4-pool", "n4-standard-8"),
                surge_pool("c4-pool", "c4-standard-4"),
                surge_pool("n2-pool", "n2-standard-8"),
                surge_pool("e2-pool", "e2-standard-4"),
                surge_pool("n1-pool", "n1-standard-4"),
                surge_pool("g2-pool", "g2-standard-8", accelerators=[{"acceleratorType": "nvidia-l4", "acceleratorCount": 1}]),
            ],
        )
        quotas = [
            {"metric": "CPUS", "limit": 1000.0, "usage": 0.0},
            {"metric": "N2_CPUS", "limit": 100.0, "usage": 0.0},
            {"metric": "NVIDIA_L4_GPUS", "limit": 8.0, "usage": 0.0},
        ]
        [entry] = self._collect([c], quotas=quotas)
        self.assertEqual([cand for cand in entry["candidates"] if cand["check"] == pr.SURGE_QUOTA_CHECK], [])
        self.assertIn(pr.SURGE_QUOTA_CHECK, {cmd["check"] for cmd in entry["commands"]})
        self.assertNotIn("checks_unevaluated", entry)
        self.assertNotIn("limitations", entry)
        notes = entry[pr.SURGE_QUOTA_NOTES_KEY]
        # One note for the cluster, pools sorted, the reason said once.
        self.assertIn(
            "per-family CPU quota of node pool(s) c4-pool (c4-standard-4), n4-pool (n4-standard-8) in us-central1: "
            "`gcloud compute regions describe` lists no C4_CPUS, N4_CPUS metric there",
            notes,
        )
        self.assertEqual(notes.count("cpus_per_vm_family"), 1)
        for measured in ("n2-pool", "e2-pool", "n1-pool", "g2-pool"):
            self.assertNotIn(measured, notes)

        autopilot = cluster(name="ap", location="us-central1", autopilot=True, node_pools=[surge_pool("n4-pool", "n4-standard-8")])
        [ap_entry] = self._collect([autopilot], quotas=quotas)
        self.assertNotIn(pr.SURGE_QUOTA_NOTES_KEY, ap_entry)

    def test_upgrade_blocked_defers_surge_quota_blocks_and_unknowns_to_check_3_12(self):
        # 3.11 must not duplicate a surge-capacity quota finding already owned by 3.12.
        readiness = {
            "status": "blocked",
            "pdbs": {"blocking": []},
            "skew": {"blocking": [], "unknown": []},
            "maintenance": {"blocking_exclusions": [], "undecided_exclusions": []},
            "rule_blocking": [
                {"rule": "surge-capacity", "finding": "quota", "holds": "node-pool", "text": "pool p shortfall"},
            ],
            "unknown": [
                {"rule": "surge-capacity", "finding": "quota", "can_block": True, "holds": "node-pool", "reason": "region_quotas not read (denied)"},
            ],
        }
        self.assertEqual(pr._rule_blocks(readiness), [])
        self.assertEqual(pr._rule_unknowns(readiness), [])
        entry = {
            "name": "acme/us-central1-a/prod",
            "_bare_name": "prod",
            "location": "us-central1-a",
            "project": "acme",
            "outcome": "collected",
            "commands": [{"check": c, "command": "gcloud container clusters list --project acme --format json"} for c in pr.BEHIND_CHECKS],
            "candidates": [{"check": pr.MASTER_BEHIND_CHECK, "object": "Cluster/prod", "severity": "major", "excerpt": "1.32.2-gke.100 is a minor behind 1.33.1-gke.100"}],
        }

        def fake_reporter(argv, **kwargs):
            out = argv[argv.index("--output") + 1]
            with open(out, "w", encoding="utf-8") as handle:
                json.dump({"narrowed_to": ["us-central1-a/prod"], "members": [{"project": "acme", "location": "us-central1-a", "cluster": "prod", "readiness": readiness}]}, handle)
            return run_of(0, "")

        pr.collect_upgrade_blocked("acme", [entry], run=fake_reporter, now=NOW)
        self.assertEqual([c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK], [])
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, {c["check"] for c in entry["commands"]})
        self.assertEqual(entry.get("checks_unevaluated", []), [])


class SystemCrdWebhookCheckTest(unittest.TestCase):
    """§3.13 (`upgrade-system-crd-webhook-block`): GKE 1.35+ system CRD webhook check."""

    def setUp(self):
        self._kc_tmp = tempfile.TemporaryDirectory(prefix="patch-readiness-kc-")
        import collect as _collect

        self._kc_patch = mock.patch.object(_collect, "KUBECONFIG_DIR", Path(self._kc_tmp.name))
        self._kc_patch.start()

    def tearDown(self):
        self._kc_patch.stop()
        self._kc_tmp.cleanup()

    @staticmethod
    def _seeded_crd_gate():
        return {
            "kind": "ValidatingWebhookConfiguration",
            "metadata": {"name": "seeded-crd-gate"},
            "webhooks": [
                {
                    "name": "crd-gate.seeded.invalid",
                    "failurePolicy": "Fail",
                    "objectSelector": {"matchLabels": {"managed-by": "kube-agents-seeded-fleet"}},
                    "clientConfig": {
                        "service": {"namespace": "seeded-upgrade", "name": "nonexistent-crd-gate", "port": 443}
                    },
                    "rules": [
                        {
                            "apiGroups": ["autoscaling.x-k8s.io"],
                            "apiVersions": ["*"],
                            "operations": ["CREATE", "UPDATE"],
                            "resources": ["capacitybuffers"],
                            "scope": "Namespaced",
                        }
                    ],
                }
            ],
        }

    @staticmethod
    def _established_crd(established: bool = True):
        return {
            "kind": "CustomResourceDefinition",
            "metadata": {"name": "capacitybuffers.autoscaling.x-k8s.io"},
            "status": {"conditions": [{"type": "Established", "status": "True" if established else "False"}]},
        }

    def _make_run(self, *, webhooks=(), services=(), slices=(), namespaces=(), crd_rc=0, crd_obj=None, crd_stderr="", cred_rc=0, dump_fail_path=None, issued=None):
        def run(argv, **kwargs):
            joined = " ".join(argv)
            if issued is not None:
                issued.append(list(argv))
            if "get-credentials" in joined:
                return pr.Run(list(argv), cred_rc, "", "cred denied" if cred_rc else "", 0.01)
            if "get" in argv and "--raw" in argv:
                raw_path = argv[argv.index("--raw") + 1]
                if dump_fail_path and dump_fail_path in raw_path:
                    return pr.Run(list(argv), 1, "", "forbidden", 0.01)
                if "validatingwebhookconfigurations" in raw_path:
                    items = [w for w in webhooks if w.get("kind") == "ValidatingWebhookConfiguration"]
                elif "mutatingwebhookconfigurations" in raw_path:
                    items = [w for w in webhooks if w.get("kind") == "MutatingWebhookConfiguration"]
                elif "/services" in raw_path:
                    items = list(services)
                elif "endpointslices" in raw_path:
                    items = list(slices)
                elif "/namespaces" in raw_path:
                    items = list(namespaces)
                else:
                    items = []
                return pr.Run(list(argv), 0, json.dumps({"items": items, "metadata": {}}), "", 0.01)
            if "crd" in argv and pr._upgrade_readiness().CAPACITY_BUFFER_CRD_NAME in argv:
                body = json.dumps(crd_obj if crd_obj is not None else self._established_crd()) if crd_rc == 0 else ""
                return pr.Run(list(argv), crd_rc, body, crd_stderr, 0.01)
            return pr.Run(list(argv), 1, "", f"unstubbed: {joined}", 0.01)

        return run

    def _entry(self, name="seeded-b", master="1.35.8-gke.1796000", target="1.36.4-gke.2377000", channel="REGULAR", dns=False):
        return {
            "name": f"acme/us-central1-b/{name}",
            "project": "acme",
            "location": "us-central1-b",
            "autopilot": False,
            "outcome": pr.OUTCOME_COLLECTED,
            "commands": [],
            "candidates": [],
            "_bare_name": name,
            "_master_version": master,
            "_target_version": target,
            "_channel": channel,
            "_dns_endpoint": dns,
            "_status": "RUNNING",
        }

    def test_seeded_crd_gate_on_1_35_emits_critical_finding_on_webhook_object(self):
        entry = self._entry()
        run = self._make_run(webhooks=[self._seeded_crd_gate()])
        pr.collect_system_crd_webhooks("acme", [entry], run=run)
        self.assertEqual([c["check"] for c in entry["commands"]], [pr.SYSTEM_CRD_WEBHOOK_CHECK])
        self.assertEqual(len(entry["candidates"]), 1)
        cand = entry["candidates"][0]
        self.assertEqual(cand["check"], pr.SYSTEM_CRD_WEBHOOK_CHECK)
        self.assertEqual(cand["namespace"], "")
        self.assertEqual(cand["object"], "ValidatingWebhookConfiguration/seeded-crd-gate")
        self.assertEqual(cand["severity"], pr.CRITICAL)
        self.assertIn("nonexistent-crd-gate", cand["excerpt"])
        self.assertTrue(cand["impact_authoritative"])
        self.assertEqual(cand["impact"], pr.SYSTEM_CRD_IMPACT_UNREACHABLE)

    def test_current_1_36_cluster_is_also_checked(self):
        entry = self._entry(name="seeded-a", master="1.36.4-gke.2377000", target="1.36.4-gke.2377000")
        run = self._make_run(webhooks=[self._seeded_crd_gate()])
        pr.collect_system_crd_webhooks("acme", [entry], run=run)
        self.assertEqual([c["object"] for c in entry["candidates"]], ["ValidatingWebhookConfiguration/seeded-crd-gate"])

    def test_1_34_upgrading_to_1_35_is_checked_and_1_34_staying_below_is_not_applicable(self):
        upgrading = self._entry(name="up", master="1.34.9-gke.100", target="1.35.2-gke.100")
        staying = self._entry(name="old", master="1.34.9-gke.100", target="1.34.12-gke.100")
        static_old = self._entry(name="static", master="1.34.9-gke.100", target="", channel="")
        run = self._make_run(webhooks=[self._seeded_crd_gate()], crd_rc=1, crd_stderr='Error from server (NotFound): customresourcedefinitions.apiextensions.k8s.io "capacitybuffers.autoscaling.x-k8s.io" not found')
        pr.collect_system_crd_webhooks("acme", [upgrading, staying, static_old], run=run)
        self.assertEqual([c["object"] for c in upgrading["candidates"]], ["ValidatingWebhookConfiguration/seeded-crd-gate"])
        for e in (staying, static_old):
            self.assertEqual([d["check"] for d in e["checks_not_applicable"]], [pr.SYSTEM_CRD_WEBHOOK_CHECK])
            self.assertEqual(e["candidates"], [])

    def test_1_34_with_missing_baseline_or_unparsable_version_is_unevaluated(self):
        no_base = self._entry(name="nobase", master="1.34.9-gke.100", target="", channel="REGULAR")
        bad_ver = self._entry(name="badver", master="not-a-version", target="", channel="REGULAR")
        run = self._make_run()
        pr.collect_system_crd_webhooks("acme", [no_base, bad_ver], run=run)
        self.assertEqual(no_base["checks_unevaluated"], [{"check": pr.SYSTEM_CRD_WEBHOOK_CHECK, "reason": pr.SYSTEM_CRD_UNEVALUATED_BASELINE}])
        self.assertEqual(bad_ver["checks_unevaluated"], [{"check": pr.SYSTEM_CRD_WEBHOOK_CHECK, "reason": pr.SYSTEM_CRD_UNEVALUATED_VERSION}])

    def test_reachable_fail_closed_gatekeeper_emits_major_and_unestablished_crd_escalates_critical(self):
        gatekeeper = {
            "kind": "ValidatingWebhookConfiguration",
            "metadata": {"name": "gatekeeper-validating-webhook-configuration"},
            "webhooks": [
                {
                    "name": "validation.gatekeeper.sh",
                    "failurePolicy": "Fail",
                    "clientConfig": {"service": {"namespace": "gatekeeper-system", "name": "gatekeeper-webhook-service", "port": 443}},
                    "rules": [{"apiGroups": ["*"], "apiVersions": ["*"], "operations": ["CREATE", "UPDATE"], "resources": ["*"], "scope": "*"}],
                }
            ],
        }
        svc = {"kind": "Service", "metadata": {"namespace": "gatekeeper-system", "name": "gatekeeper-webhook-service"}, "spec": {"ports": [{"port": 443, "name": "https"}]}}
        slc = {"kind": "EndpointSlice", "metadata": {"namespace": "gatekeeper-system", "name": "gk-1", "labels": {"kubernetes.io/service-name": "gatekeeper-webhook-service"}}, "ports": [{"name": "https", "port": 8443}], "endpoints": [{"conditions": {"ready": True}}]}

        e_ok = self._entry(name="live-ok")
        pr.collect_system_crd_webhooks("acme", [e_ok], run=self._make_run(webhooks=[gatekeeper], services=[svc], slices=[slc], crd_obj=self._established_crd(True)))
        self.assertEqual(e_ok["candidates"][0]["severity"], pr.MAJOR)
        self.assertEqual(e_ok["candidates"][0]["impact"], pr.SYSTEM_CRD_IMPACT_REACHABLE)

        e_bad = self._entry(name="live-unestablished")
        pr.collect_system_crd_webhooks("acme", [e_bad], run=self._make_run(webhooks=[gatekeeper], services=[svc], slices=[slc], crd_obj=self._established_crd(False)))
        self.assertEqual(e_bad["candidates"][0]["severity"], pr.CRITICAL)
        self.assertEqual(e_bad["candidates"][0]["impact"], pr.SYSTEM_CRD_IMPACT_REACHABLE_CRD_UNESTABLISHED)
        self.assertIn("not Established", e_bad["candidates"][0]["excerpt"])
        # Recorded command uses paged --raw commands plus the CRD read in a subshell.
        cmd_312 = next(c["command"] for c in e_bad["commands"] if c["check"] == pr.SYSTEM_CRD_WEBHOOK_CHECK)
        self.assertIn("kubectl get --raw '/apis/admissionregistration.k8s.io/v1/validatingwebhookconfigurations?limit=500'", cmd_312)
        self.assertIn("kubectl get crd capacitybuffers.autoscaling.x-k8s.io -o json", cmd_312)

        # Absent CRD (NotFound) on GKE >= 1.35.2 escalates a matching reachable webhook to critical with "is absent",
        # while emitting no standalone CRD finding when no webhook matches.
        not_found_err = 'Error from server (NotFound): customresourcedefinitions.apiextensions.k8s.io "capacitybuffers.autoscaling.x-k8s.io" not found'
        e_absent_hook = self._entry(name="live-absent-crd", master="1.35.8-gke.1796000")
        pr.collect_system_crd_webhooks("acme", [e_absent_hook], run=self._make_run(webhooks=[gatekeeper], services=[svc], slices=[slc], crd_rc=1, crd_stderr=not_found_err))
        self.assertEqual(e_absent_hook["candidates"][0]["severity"], pr.CRITICAL)
        self.assertEqual(e_absent_hook["candidates"][0]["impact"], pr.SYSTEM_CRD_IMPACT_REACHABLE_CRD_UNESTABLISHED)
        self.assertIn("CRD is absent", e_absent_hook["candidates"][0]["excerpt"])

        e_absent_clean = self._entry(name="clean-absent-crd", master="1.35.8-gke.1796000")
        pr.collect_system_crd_webhooks("acme", [e_absent_clean], run=self._make_run(crd_rc=1, crd_stderr=not_found_err))
        self.assertEqual(e_absent_clean["candidates"], [])

        # RBAC 403 Forbidden on CRD read stays best-effort (crd_established=None): reachable webhook remains major.
        forbidden_err = 'Error from server (Forbidden): customresourcedefinitions.apiextensions.k8s.io "capacitybuffers.autoscaling.x-k8s.io" is forbidden'
        e_forbidden = self._entry(name="live-crd-forbidden", master="1.35.8-gke.1796000")
        pr.collect_system_crd_webhooks("acme", [e_forbidden], run=self._make_run(webhooks=[gatekeeper], services=[svc], slices=[slc], crd_rc=1, crd_stderr=forbidden_err))
        self.assertEqual(e_forbidden["candidates"][0]["severity"], pr.MAJOR)
        self.assertEqual(e_forbidden["candidates"][0]["impact"], pr.SYSTEM_CRD_IMPACT_REACHABLE)

    def test_unestablished_crd_alone_emits_critical_on_crd_object(self):
        entry = self._entry()
        pr.collect_system_crd_webhooks("acme", [entry], run=self._make_run(crd_obj=self._established_crd(False)))
        self.assertEqual(len(entry["candidates"]), 1)
        self.assertEqual(entry["candidates"][0]["object"], "CustomResourceDefinition/capacitybuffers.autoscaling.x-k8s.io")
        self.assertEqual(entry["candidates"][0]["severity"], pr.CRITICAL)
        self.assertEqual(entry["candidates"][0]["impact"], pr.SYSTEM_CRD_IMPACT_CRD_UNESTABLISHED)

    def test_dns_endpoint_and_failure_modes_mark_unevaluated(self):
        issued = []
        e_dns = self._entry(name="dns-cluster", dns=True)
        pr.collect_system_crd_webhooks("acme", [e_dns], run=self._make_run(issued=issued))
        self.assertTrue(any(pr.DNS_ENDPOINT_FLAG in cmd for cmd in issued))
        self.assertEqual(e_dns["candidates"], [])

        e_cred = self._entry(name="no-creds")
        pr.collect_system_crd_webhooks("acme", [e_cred], run=self._make_run(cred_rc=1))
        self.assertEqual(e_cred["checks_unevaluated"][0]["check"], pr.SYSTEM_CRD_WEBHOOK_CHECK)
        self.assertIn("cred denied", e_cred["checks_unevaluated"][0]["reason"])

        e_dump = self._entry(name="no-dump")
        pr.collect_system_crd_webhooks("acme", [e_dump], run=self._make_run(dump_fail_path="validatingwebhookconfigurations"))
        self.assertEqual(e_dump["checks_unevaluated"][0]["check"], pr.SYSTEM_CRD_WEBHOOK_CHECK)
        self.assertIn("forbidden", e_dump["checks_unevaluated"][0]["reason"])

        e_budget = self._entry(name="no-budget")
        pr.collect_system_crd_webhooks("acme", [e_budget], run=self._make_run(), deadline=time.monotonic() - 10)
        self.assertEqual(e_budget["checks_unevaluated"][0]["check"], pr.SYSTEM_CRD_WEBHOOK_CHECK)
        self.assertIn("budget", e_budget["checks_unevaluated"][0]["reason"])

    def test_3_11_does_not_mark_system_crd_only_webhook_block_as_unrecognised(self):
        c = cluster(name="lag", master="1.35.8-gke.1796000")
        row = UpgradeBlockedTest.member("lag", status="blocked")
        row["readiness"]["webhooks"] = {
            "blocking": [
                {
                    "webhook": "seeded-crd-gate/crd-gate.seeded.invalid",
                    "upgrade_path": ["CREATE capacitybuffers in autoscaling.x-k8s.io"],
                    "system_crd_matches": ["CREATE capacitybuffers in autoscaling.x-k8s.io"],
                }
            ],
            "outage": [],
        }
        baseline = server_config(default="1.36.4-gke.2377000", valid_versions=["1.35.8-gke.1796000", "1.36.4-gke.2377000"])
        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps([c]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(baseline))
            if REPORTER_NEEDLE in joined:
                out_path = argv[argv.index("--output") + 1]
                with open(out_path, "w", encoding="utf-8") as handle:
                    json.dump({"narrowed_to": ["us-central1/lag"], "members": [row]}, handle)
                return run_of(0, "")
            return run_of(1, "", f"unstubbed: {joined}")

        entries = collect_both("acme", run=run, now=NOW)
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, [cmd["check"] for cmd in entries[0]["commands"]])
        self.assertNotIn("checks_unevaluated", entries[0])

    def test_3_11_keeps_mixed_upgrade_path_and_system_crd_webhook_block_unrecognised(self):
        c = cluster(name="lag-mixed", master="1.35.8-gke.1796000")
        row = UpgradeBlockedTest.member("lag-mixed", status="blocked")
        row["readiness"]["webhooks"] = {
            "blocking": [
                {
                    "webhook": "mixed-gate/all.example.com",
                    "upgrade_path": ["CREATE pods", "CREATE capacitybuffers in autoscaling.x-k8s.io"],
                    "system_crd_matches": ["CREATE capacitybuffers in autoscaling.x-k8s.io"],
                }
            ],
            "outage": [],
        }
        baseline = server_config(default="1.36.4-gke.2377000", valid_versions=["1.35.8-gke.1796000", "1.36.4-gke.2377000"])
        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "clusters list" in joined:
                return run_of(0, json.dumps([c]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(baseline))
            if REPORTER_NEEDLE in joined:
                out_path = argv[argv.index("--output") + 1]
                with open(out_path, "w", encoding="utf-8") as handle:
                    json.dump({"narrowed_to": ["us-central1/lag-mixed"], "members": [row]}, handle)
                return run_of(0, "")
            return run_of(1, "", f"unstubbed: {joined}")

        entries = collect_both("acme", run=run, now=NOW)
        self.assertNotIn(pr.UPGRADE_BLOCKED_CHECK, [cmd["check"] for cmd in entries[0]["commands"]])
        self.assertEqual([u["check"] for u in entries[0]["checks_unevaluated"]], [pr.UPGRADE_BLOCKED_CHECK])

    def test_3_12_deadline_expiry_mid_cluster_aborts_remaining_paged_reads(self):
        entry = self._entry(name="slow-cluster")
        calls = []
        clock = [1000.0]

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs.get("timeout")))
            if argv[:4] == ["gcloud", "container", "clusters", "get-credentials"]:
                clock[0] = 1025.0  # Spend the entire 25s remaining budget inside get-credentials.
                return run_of(0, "")
            return run_of(0, json.dumps({"items": []}))

        with mock.patch.object(pr.time, "monotonic", side_effect=lambda: clock[0]):
            pr.collect_system_crd_webhooks("acme", [entry], run=fake_run, deadline=1025.0)
        self.assertEqual(len(calls), 1)  # Stopped before issuing any paged kubectl read past deadline.
        self.assertEqual(entry["checks_unevaluated"][0]["check"], pr.SYSTEM_CRD_WEBHOOK_CHECK)
        self.assertIn("budget", entry["checks_unevaluated"][0]["reason"])

    def test_3_12_per_cluster_cap_aborts_slow_cluster_even_with_ample_fleet_budget(self):
        entry = self._entry(name="slow-single")
        calls = []
        clock = [1000.0]

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs.get("timeout")))
            if argv[:4] == ["gcloud", "container", "clusters", "get-credentials"]:
                clock[0] = 1000.0 + pr.SYSTEM_CRD_WEBHOOK_TIMEOUT_S  # Exhausts per-cluster 60s cap.
                return run_of(0, "")
            return run_of(0, json.dumps({"items": []}))

        with mock.patch.object(pr.time, "monotonic", side_effect=lambda: clock[0]):
            pr.collect_system_crd_webhooks("acme", [entry], run=fake_run, deadline=1480.0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(entry["checks_unevaluated"][0]["check"], pr.SYSTEM_CRD_WEBHOOK_CHECK)
        self.assertIn("per-cluster cap", entry["checks_unevaluated"][0]["reason"])

    def test_3_12_reachable_webhook_on_1_35_1_with_absent_crd_stays_major_without_absent_note(self):
        entry = self._entry(name="pre-1352", master="1.35.1-gke.1000")
        live_cfg = {
            "kind": "ValidatingWebhookConfiguration",
            "metadata": {"name": "live-crd-gate"},
            "webhooks": [
                {
                    "name": "live-gate.example.com",
                    "failurePolicy": "Fail",
                    "clientConfig": {"service": {"namespace": "gatekeeper", "name": "hook", "port": 443}},
                    "rules": [{"apiGroups": ["apiextensions.k8s.io"], "apiVersions": ["*"], "operations": ["CREATE"], "resources": ["customresourcedefinitions"]}],
                }
            ],
        }
        svc = {"kind": "Service", "metadata": {"namespace": "gatekeeper", "name": "hook"}, "spec": {"ports": [{"port": 443, "name": "https"}]}}
        eps = {"kind": "EndpointSlice", "metadata": {"namespace": "gatekeeper", "name": "hook-1", "labels": {"kubernetes.io/service-name": "hook"}}, "ports": [{"name": "https", "port": 8443}], "endpoints": [{"conditions": {"ready": True}}]}
        run = self._make_run(webhooks=[live_cfg], services=[svc], slices=[eps], crd_rc=1, crd_stderr="Error from server (NotFound)")
        pr.collect_system_crd_webhooks("acme", [entry], run=run)
        hits = [c for c in entry["candidates"] if c["check"] == pr.SYSTEM_CRD_WEBHOOK_CHECK]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], pr.MAJOR)
        self.assertNotIn("CRD is absent", hits[0]["excerpt"])
        self.assertNotIn("CRD is not Established", hits[0]["excerpt"])

    def test_3_12_manifest_passes_audit_report_validate_and_cross_check(self):
        import audit_report as ar

        entry = self._entry(name="seeded-b")
        run = self._make_run(webhooks=[self._seeded_crd_gate()])
        pr.collect_system_crd_webhooks("acme", [entry], run=run)
        for k in list(entry):
            if k.startswith("_"):
                entry.pop(k)
        cand = [c for c in entry["candidates"] if c["check"] == pr.SYSTEM_CRD_WEBHOOK_CHECK][0]
        cmd_entry = [cmd for cmd in entry["commands"] if cmd["check"] == pr.SYSTEM_CRD_WEBHOOK_CHECK][0]
        manifest = {"audit": "security-patch-orchestrator", "clusters": [entry]}
        finding = {
            "check": pr.SYSTEM_CRD_WEBHOOK_CHECK,
            "cluster": entry["name"],
            "namespace": "",
            "object": cand["object"],
            "severity": cand["severity"],
            "title": "Fail-closed webhook blocks GKE 1.35+ system CRD writes",
            "impact": cand["impact"],
            "evidence": {"command": cmd_entry["command"], "excerpt": cand["excerpt"]},
            "recommendation": {
                "action": "Point clientConfig.service at a live backend, set failurePolicy: Ignore, or exempt kube-system and system CRD groups.",
                "rationale": "A fail-closed webhook without endpoints refuses GKE 1.35+ control-plane writes to capacitybuffers.autoscaling.x-k8s.io.",
                "risk": "Relaxing the webhook reduces enforcement on matched resources until the backend is restored.",
            },
            "remediation": {
                "kind": "manual",
                "note": "Inspect and update ValidatingWebhookConfiguration/seeded-crd-gate.",
            },
        }
        doc = {
            "audit": "security-patch-orchestrator",
            "run_date": "2026-11-28",
            "scope": {
                "clusters": [
                    {
                        "name": entry["name"],
                        "project": entry["project"],
                        "location": entry["location"],
                        "checks_run": [{"check": cmd_entry["check"], "command": cmd_entry["command"]}],
                    }
                ],
                "skipped": [],
            },
            "findings": [finding],
        }
        validated = ar.validate_findings(doc, "security-patch-orchestrator")
        self.assertEqual(len(validated["findings"]), 1)
        ar.cross_check_manifest(validated, manifest)

    def test_collect_fleet_strips_internal_keys_and_guards_3_12_crash(self):
        c = cluster(name="c1", master="1.35.8-gke.1796000")
        baseline = server_config(default="1.35.8-gke.1796000", valid_versions=["1.35.8-gke.1796000"])
        def run(argv, **kwargs):
            joined = " ".join(argv)
            if "projects list" in joined or "config get-value project" in joined:
                return run_of(0, "p1\n")
            if "clusters list" in joined:
                return run_of(0, json.dumps([c]))
            if "get-server-config" in joined:
                return run_of(0, json.dumps(baseline))
            return run_of(1, "", f"unstubbed: {joined}")

        with mock.patch.object(pr, "collect_system_crd_webhooks", side_effect=RuntimeError("boom")):
            manifest = pr.collect_fleet(run=run, now=NOW, max_workers=1)
        entry = [e for e in manifest["clusters"] if e.get("outcome") == pr.OUTCOME_COLLECTED][0]
        self.assertEqual([k for k in entry if k.startswith("_")], [])
        self.assertEqual(
            [u for u in entry["checks_unevaluated"] if u["check"] == pr.SYSTEM_CRD_WEBHOOK_CHECK],
            [{"check": pr.SYSTEM_CRD_WEBHOOK_CHECK, "reason": pr.SYSTEM_CRD_UNEVALUATED_PHASE_CRASHED.format(error="RuntimeError")}],
        )


class DiagnosisInsightCorroborationTest(unittest.TestCase):
    PROJECT = "acme"
    LOCATION = "us-central1"
    WEBHOOK_INSIGHT = "projects/123/locations/us-central1/insightTypes/google.container.DiagnosisInsight/insights/wh-1"
    DEPRECATION_INSIGHT = "projects/123/locations/us-central1/insightTypes/google.container.DiagnosisInsight/insights/dep-1"
    NODEPOOL_INSIGHT = "projects/123/locations/us-central1/insightTypes/google.container.DiagnosisInsight/insights/np-1"
    COST_INSIGHT = "projects/123/locations/us-central1/insightTypes/google.container.DiagnosisInsight/insights/cost-1"

    def _entry(self, name, candidates, location=None, project=None):
        loc = location or self.LOCATION
        proj = project or self.PROJECT
        return {
            "name": f"{proj}/{loc}/{name}",
            "project": proj,
            "location": loc,
            "outcome": pr.OUTCOME_COLLECTED,
            "commands": [],
            "candidates": candidates,
            "_bare_name": name,
        }

    def _insight(self, insight_name, subtype, cluster_name, *, state="ACTIVE", location=None):
        loc = location or self.LOCATION
        return {
            "name": insight_name,
            "insightSubtype": subtype,
            "severity": "HIGH",
            "description": f"{subtype} on {cluster_name}",
            "stateInfo": {"state": state},
            "targetResources": [f"//container.googleapis.com/projects/123/locations/{loc}/clusters/{cluster_name}"],
            "content": {},
        }

    def test_attaches_matching_insights_and_caches_once_per_location(self):
        entries = [
            self._entry(
                "behind-a",
                [
                    {"check": "master-behind", "object": "Cluster/behind-a", "excerpt": "behind"},
                    {"check": "pool-skew", "object": "NodePool/default-pool", "excerpt": "skew"},
                ],
            ),
            self._entry("clean-b", []),
        ]
        insights = [
            self._insight(self.WEBHOOK_INSIGHT, "K8S_ADMISSION_WEBHOOK_UNAVAILABLE", "behind-a"),
            self._insight(self.DEPRECATION_INSIGHT, "K8S_API_DEPRECATION", "behind-a"),
            self._insight(self.NODEPOOL_INSIGHT, "NODE_POOL_UPGRADE_BLOCKED", "behind-a"),
            self._insight(self.COST_INSIGHT, "WORKLOAD_OVERPROVISIONED", "behind-a"),
            self._insight(self.WEBHOOK_INSIGHT + "-clean", "K8S_ADMISSION_WEBHOOK_UNAVAILABLE", "clean-b"),
        ]
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            return run_of(0, json.dumps(insights))

        pr.enrich_entries_with_diagnosis_insights(entries, run=fake_run)
        self.assertEqual(len(calls), 1, "must issue one cached call per (project, location)")
        master_cand, pool_cand = entries[0]["candidates"]
        self.assertEqual(
            [item["insight"] for item in master_cand[pr.CORROBORATION_KEY]],
            [self.DEPRECATION_INSIGHT, self.WEBHOOK_INSIGHT],
        )
        self.assertEqual(pool_cand[pr.CORROBORATION_KEY]["insight"], self.NODEPOOL_INSIGHT)
        self.assertEqual(entries[1]["candidates"], [], "insights must never create new finding types on clean clusters")

    def test_permission_denied_records_note_not_limitation_and_short_circuits_project(self):
        entries = [
            self._entry("c1", [{"check": "master-behind", "object": "Cluster/c1", "excerpt": "behind"}], location="us-central1"),
            self._entry("c2", [{"check": "master-behind", "object": "Cluster/c2", "excerpt": "behind"}], location="us-east1"),
        ]
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            return run_of(1, "", "ERROR: PERMISSION_DENIED: recommender.containerDiagnosisInsights.list")

        pr.enrich_entries_with_diagnosis_insights(entries, run=fake_run)
        self.assertEqual(len(calls), 1, "403 on first location must short-circuit the project")
        for entry in entries:
            self.assertEqual(entry["outcome"], pr.OUTCOME_COLLECTED)
            self.assertNotIn("limitations", entry)
            self.assertIn("roles/recommender.viewer", entry[pr.DIAGNOSIS_INSIGHT_NOTES_KEY])

    def test_disabled_api_records_note_not_limitation(self):
        entries = [self._entry("c1", [{"check": "master-behind", "object": "Cluster/c1", "excerpt": "behind"}])]
        pr.enrich_entries_with_diagnosis_insights(
            entries,
            run=lambda argv, **kwargs: run_of(1, "", "ERROR: SERVICE_DISABLED: Recommender API has not been used in project 123"),
        )
        self.assertNotIn("limitations", entries[0])
        self.assertIn("Recommender API is disabled", entries[0][pr.DIAGNOSIS_INSIGHT_NOTES_KEY])

    def test_candidate_free_entries_skip_recommender_calls(self):
        entries = [self._entry("clean-only", [])]
        calls = []
        pr.enrich_entries_with_diagnosis_insights(entries, run=lambda argv, **kwargs: (calls.append(argv), run_of(0, "[]"))[1])
        self.assertEqual(calls, [])

    def test_zonal_cluster_uri_matches_diagnosis_insight(self):
        entry = self._entry("zonal-a", [{"check": "master-behind", "object": "Cluster/zonal-a", "excerpt": "behind"}], location="us-central1-a")
        zonal_insight = {
            "name": self.WEBHOOK_INSIGHT,
            "insightSubtype": "K8S_ADMISSION_WEBHOOK_UNAVAILABLE",
            "severity": "HIGH",
            "description": "Webhook down",
            "stateInfo": {"state": "ACTIVE"},
            "targetResources": ["//container.googleapis.com/projects/123/zones/us-central1-a/clusters/zonal-a"],
            "content": {},
        }
        pr.enrich_entries_with_diagnosis_insights([entry], run=lambda argv, **kwargs: run_of(0, json.dumps([zonal_insight])))
        self.assertEqual(entry["candidates"][0][pr.CORROBORATION_KEY]["insight"], self.WEBHOOK_INSIGHT)

    def test_upgrade_blocked_hit_forwards_reporter_diagnosis_insights(self):
        entry = self._entry("lag", [{"check": "master-behind", "object": "Cluster/lag", "excerpt": "1 minor behind"}])
        member = {
            "readiness": {
                "status": pr.READINESS_BLOCKED,
                "skew": {"blocking": ["default-pool"]},
                "pdbs": {"blocking": []},
                "diagnosis_insights": [
                    {
                        "insight": self.WEBHOOK_INSIGHT,
                        "subtype": "K8S_ADMISSION_WEBHOOK_UNAVAILABLE",
                        "category": "webhook",
                    }
                ],
            }
        }
        due = pr.Due(judged=True, behind=True, lag="1 minor(s) behind", budget_applies=True, skew_applies=True, moves=pr.HOLDS_BOTH)
        hit = pr._upgrade_blocked_hit(entry, member, "/tmp/r.json", due)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[pr.CORROBORATION_KEY][0]["insight"], self.WEBHOOK_INSIGHT)
        emitted = pr._emit(pr.UPGRADE_BLOCKED_CHECK, hit)
        self.assertEqual(emitted[pr.CORROBORATION_KEY][0]["insight"], self.WEBHOOK_INSIGHT)

    def test_node_pool_insight_targets_only_matching_pool_candidate(self):
        entry = self._entry(
            "prod",
            [
                {"check": "stale-image-type", "object": "NodePool/gpu-pool", "excerpt": "ubuntu"},
                {"check": "no-autoupgrade", "object": "NodePool/cpu-pool", "excerpt": "disabled"},
            ],
        )
        pool_insight = {
            "name": self.NODEPOOL_INSIGHT,
            "insightSubtype": "NODE_POOL_UPGRADE_BLOCKED",
            "severity": "HIGH",
            "description": "GPU pool blocked",
            "stateInfo": {"state": "ACTIVE"},
            "targetResources": [
                "//container.googleapis.com/projects/123/locations/us-central1/clusters/prod/nodePools/gpu-pool"
            ],
            "content": {},
        }
        pr.enrich_entries_with_diagnosis_insights([entry], run=lambda argv, **kwargs: run_of(0, json.dumps([pool_insight])))
        self.assertEqual(entry["candidates"][0][pr.CORROBORATION_KEY]["insight"], self.NODEPOOL_INSIGHT)
        self.assertNotIn(pr.CORROBORATION_KEY, entry["candidates"][1])

    def test_empty_stdout_rc0_is_ok_and_non_corroboratable_candidates_skip_calls(self):
        corroboratable = self._entry("c1", [{"check": "master-behind", "object": "Cluster/c1", "excerpt": "behind"}])
        non_corroboratable = self._entry(
            "c2",
            [{"check": "no-maintenance-window", "object": "Cluster/c2", "excerpt": "none"}],
            project="other",
        )
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((list(argv), kwargs.get("timeout")))
            return run_of(0, "")

        pr.enrich_entries_with_diagnosis_insights(
            [corroboratable, non_corroboratable],
            run=fake_run,
            deadline=pr.time.monotonic() + 20,
        )
        self.assertEqual(len(calls), 1)
        self.assertIn("acme", calls[0][0])
        self.assertIsNotNone(calls[0][1])
        self.assertLessEqual(calls[0][1], 20)
        self.assertNotIn(pr.DIAGNOSIS_INSIGHT_NOTES_KEY, corroboratable)

    def test_node_image_deprecated_insight_attaches_to_pool_candidate_not_master_behind(self):
        entry = self._entry(
            "prod",
            [
                {"check": "master-behind", "object": "Cluster/prod", "excerpt": "behind"},
                {"check": "stale-image-type", "object": "NodePool/legacy-pool", "excerpt": "ubuntu"},
                {"check": "stale-image-type", "object": "NodePool/current-pool", "excerpt": "cos"},
            ],
        )
        pool_insight = {
            "name": self.NODEPOOL_INSIGHT,
            "insightSubtype": "NODE_IMAGE_DEPRECATED",
            "severity": "HIGH",
            "description": "Node image deprecated on legacy-pool",
            "stateInfo": {"state": "ACTIVE"},
            "targetResources": [
                "//container.googleapis.com/projects/123/locations/us-central1/clusters/prod/nodePools/legacy-pool"
            ],
            "content": {},
        }
        pr.enrich_entries_with_diagnosis_insights([entry], run=lambda argv, **kwargs: run_of(0, json.dumps([pool_insight])))
        self.assertNotIn(pr.CORROBORATION_KEY, entry["candidates"][0])
        self.assertEqual(entry["candidates"][1][pr.CORROBORATION_KEY]["insight"], self.NODEPOOL_INSIGHT)
        self.assertNotIn(pr.CORROBORATION_KEY, entry["candidates"][2])

    def test_later_location_denied_preserves_already_collected_insights(self):
        entry_a = self._entry("c1", [{"check": "master-behind", "object": "Cluster/c1", "excerpt": "behind"}], location="us-central1")
        entry_b = self._entry("c2", [{"check": "master-behind", "object": "Cluster/c2", "excerpt": "behind"}], location="us-east1")
        entry_c = self._entry("c3", [{"check": "master-behind", "object": "Cluster/c3", "excerpt": "behind"}], location="us-west1")
        insight_a = self._insight(self.WEBHOOK_INSIGHT, "K8S_ADMISSION_WEBHOOK_UNAVAILABLE", "c1", location="us-central1")
        insight_c = self._insight(self.DEPRECATION_INSIGHT, "K8S_API_DEPRECATION", "c3", location="us-west1")

        def fake_run(argv, **kwargs):
            loc = argv[argv.index("--location") + 1]
            if loc == "us-central1":
                return run_of(0, json.dumps([insight_a]))
            if loc == "us-east1":
                return run_of(1, "", "ERROR: PERMISSION_DENIED: location restricted")
            if loc == "us-west1":
                return run_of(0, json.dumps([insight_c]))
            raise AssertionError(argv)

        pr.enrich_entries_with_diagnosis_insights([entry_a, entry_b, entry_c], run=fake_run)
        self.assertEqual(entry_a["candidates"][0][pr.CORROBORATION_KEY]["insight"], self.WEBHOOK_INSIGHT)
        self.assertNotIn(pr.CORROBORATION_KEY, entry_b["candidates"][0])
        self.assertEqual(entry_c["candidates"][0][pr.CORROBORATION_KEY]["insight"], self.DEPRECATION_INSIGHT)
        self.assertIn("PERMISSION_DENIED", entry_a[pr.DIAGNOSIS_INSIGHT_NOTES_KEY])

    def test_later_location_disabled_preserves_collected_insights_and_stops(self):
        entry_a = self._entry("c1", [{"check": "master-behind", "object": "Cluster/c1", "excerpt": "behind"}], location="us-central1")
        entry_b = self._entry("c2", [{"check": "master-behind", "object": "Cluster/c2", "excerpt": "behind"}], location="us-east1")
        entry_c = self._entry("c3", [{"check": "master-behind", "object": "Cluster/c3", "excerpt": "behind"}], location="us-west1")
        insight_a = self._insight(self.WEBHOOK_INSIGHT, "K8S_ADMISSION_WEBHOOK_UNAVAILABLE", "c1", location="us-central1")
        seen_locations = []

        def fake_run(argv, **kwargs):
            loc = argv[argv.index("--location") + 1]
            seen_locations.append(loc)
            if loc == "us-central1":
                return run_of(0, json.dumps([insight_a]))
            if loc == "us-east1":
                return run_of(1, "", "ERROR: SERVICE_DISABLED: Recommender API has not been used")
            raise AssertionError(f"unexpected query after SERVICE_DISABLED: {argv}")

        pr.enrich_entries_with_diagnosis_insights([entry_a, entry_b, entry_c], run=fake_run)
        self.assertEqual(seen_locations, ["us-central1", "us-east1"])
        self.assertEqual(entry_a["candidates"][0][pr.CORROBORATION_KEY]["insight"], self.WEBHOOK_INSIGHT)
        self.assertIn("SERVICE_DISABLED", entry_a[pr.DIAGNOSIS_INSIGHT_NOTES_KEY])

    def test_project_exception_is_isolated_into_notes(self):
        bad = self._entry("c-bad", [{"check": "master-behind", "object": "Cluster/c-bad", "excerpt": "behind"}], project="bad")
        good = self._entry("c-good", [{"check": "master-behind", "object": "Cluster/c-good", "excerpt": "behind"}], project="good")

        def fake_run(argv, **kwargs):
            proj = argv[argv.index("--project") + 1]
            if proj == "bad":
                raise RuntimeError("insights boom")
            return run_of(0, "[]")

        pr.enrich_entries_with_diagnosis_insights([bad, good], run=fake_run, max_workers=2)
        self.assertIn("RuntimeError: insights boom", bad[pr.DIAGNOSIS_INSIGHT_NOTES_KEY])
        self.assertNotIn("limitations", bad)
        self.assertNotIn(pr.DIAGNOSIS_INSIGHT_NOTES_KEY, good)

    def test_master_behind_attaches_unclaimed_sibling_pool_insight_when_another_pool_has_candidate(self):
        pool_a_insight = {
            "name": "projects/p1/locations/us-central1/insightTypes/google.container.DiagnosisInsight/insights/pool-a",
            "insightSubtype": "NODE_IMAGE_DEPRECATED",
            "severity": "HIGH",
            "description": "Node image deprecated on pool-a",
            "stateInfo": {"state": "ACTIVE"},
            "targetResources": [
                "//container.googleapis.com/projects/p1/locations/us-central1/clusters/c1/nodePools/pool-a"
            ],
            "content": {},
        }
        pool_b_insight = {
            "name": "projects/p1/locations/us-central1/insightTypes/google.container.DiagnosisInsight/insights/pool-b",
            "insightSubtype": "NODE_IMAGE_DEPRECATED",
            "severity": "HIGH",
            "description": "Node image deprecated on pool-b",
            "stateInfo": {"state": "ACTIVE"},
            "targetResources": [
                "//container.googleapis.com/projects/p1/locations/us-central1/clusters/c1/nodePools/pool-b"
            ],
            "content": {},
        }
        entry = self._entry(
            "c1",
            [
                {"check": "master-behind", "object": "Cluster/c1", "excerpt": "behind"},
                {"check": "no-autoupgrade", "object": "NodePool/pool-a", "excerpt": "autoupgrade off"},
                {"check": "no-channel", "object": "Cluster/c1", "excerpt": "static channel"},
            ],
        )

        def fake_run(argv, **kwargs):
            return run_of(0, json.dumps([pool_a_insight, pool_b_insight]))

        pr.enrich_entries_with_diagnosis_insights([entry], run=fake_run)
        master_cand, pool_a_cand, fallback_cand = entry["candidates"]
        # pool-a insight is claimed by pool-a candidate; pool-b insight has no pool candidate so master-behind keeps it.
        self.assertEqual(pool_a_cand[pr.CORROBORATION_KEY]["insight"], pool_a_insight["name"])
        self.assertEqual(master_cand[pr.CORROBORATION_KEY]["insight"], pool_b_insight["name"])
        self.assertNotIn(pr.CORROBORATION_KEY, fallback_cand)

        # Even with only the pool-b insight, master-behind attaches it instead of letting it drop or spill to no-channel.
        entry_only_b = self._entry(
            "c1",
            [
                {"check": "master-behind", "object": "Cluster/c1", "excerpt": "behind"},
                {"check": "no-autoupgrade", "object": "NodePool/pool-a", "excerpt": "autoupgrade off"},
                {"check": "no-channel", "object": "Cluster/c1", "excerpt": "static channel"},
            ],
        )
        pr.enrich_entries_with_diagnosis_insights([entry_only_b], run=lambda argv, **kw: run_of(0, json.dumps([pool_b_insight])))
        m2, pa2, fb2 = entry_only_b["candidates"]
        self.assertEqual(m2[pr.CORROBORATION_KEY]["insight"], pool_b_insight["name"])
        self.assertNotIn(pr.CORROBORATION_KEY, pa2)
        self.assertNotIn(pr.CORROBORATION_KEY, fb2)

    def test_unclaimed_insights_reach_fallback_when_pool_candidate_claims_only_its_own(self):
        """A pool candidate claiming its own node-pool insight must not drop unclaimed webhook or other-pool insights."""
        pool_a_insight = {
            "name": "projects/p1/locations/us-central1/insightTypes/google.container.DiagnosisInsight/insights/ins-pool-a",
            "insightSubtype": "NODE_IMAGE_DEPRECATED",
            "severity": "HIGH",
            "stateInfo": {"state": "ACTIVE"},
            "description": "pool-a upgrade issue.",
            "targetResources": [
                "//container.googleapis.com/projects/p1/locations/us-central1/clusters/c1/nodePools/pool-a"
            ],
            "content": {},
        }
        pool_b_insight = {
            "name": "projects/p1/locations/us-central1/insightTypes/google.container.DiagnosisInsight/insights/ins-pool-b",
            "insightSubtype": "NODE_IMAGE_DEPRECATED",
            "severity": "HIGH",
            "stateInfo": {"state": "ACTIVE"},
            "description": "pool-b upgrade issue.",
            "targetResources": [
                "//container.googleapis.com/projects/p1/locations/us-central1/clusters/c1/nodePools/pool-b"
            ],
            "content": {},
        }
        webhook_insight = {
            "name": "projects/p1/locations/us-central1/insightTypes/google.container.DiagnosisInsight/insights/ins-webhook",
            "insightSubtype": "BLOCKING_WEBHOOK",
            "severity": "HIGH",
            "stateInfo": {"state": "ACTIVE"},
            "description": "Admission webhook blocks upgrades.",
            "targetResources": [
                "//container.googleapis.com/projects/p1/locations/us-central1/clusters/c1"
            ],
            "content": {},
        }
        entry = self._entry(
            "c1",
            [
                {"check": "no-autoupgrade", "object": "NodePool/pool-a", "excerpt": "autoupgrade off"},
                {"check": "no-channel", "object": "Cluster/c1", "excerpt": "static channel"},
            ],
        )
        pr.enrich_entries_with_diagnosis_insights(
            [entry],
            run=lambda argv, **kw: run_of(0, json.dumps([pool_a_insight, pool_b_insight, webhook_insight])),
        )
        pool_a_cand, fallback_cand = entry["candidates"]
        self.assertEqual(pool_a_cand[pr.CORROBORATION_KEY]["insight"], pool_a_insight["name"])
        fallback_corr = fallback_cand[pr.CORROBORATION_KEY]
        self.assertIsInstance(fallback_corr, list)
        self.assertEqual(
            sorted(c["insight"] for c in fallback_corr),
            [pool_b_insight["name"], webhook_insight["name"]],
        )


# --------------------------------------------------------------------------- #
# Profile work: the cluster child's record, the parent's merge and the served
# order (#10293).
# --------------------------------------------------------------------------- #


def record_body(target="alpha/us-central1/lag", **changes):
    """A cluster record's body as a child would build it, by hand: one
    collected entry, its private fields, and the reporter started."""
    project, location, name = target.split("/")
    entry = {
        "name": target,
        "project": project,
        "location": location,
        "autopilot": False,
        "outcome": pr.OUTCOME_COLLECTED,
        "commands": [
            {"check": "no-channel", "command": "gcloud container clusters list", "rc": 0, "duration_s": 0.01, "output_sha256": "ab"},
            {"check": "fleet-spread", "command": "gcloud container clusters list", "rc": 0, "duration_s": 0.01, "output_sha256": "ab"},
        ],
        "candidates": [
            {
                "check": "no-notifications", "namespace": "", "object": f"Cluster/{name}", "severity": pr.SEVERITY["no-notifications"],
                "excerpt": "notificationConfig.pubsub.enabled absent", "impact": pr.IMPACT["no-notifications"],
                "impact_authoritative": False, "needs_triage": None,
            }
        ],
        "cluster_status": "RUNNING",
    }
    body = {
        "kind": "fleet-patch-cluster-record",
        "version": 1,
        "checks_revision": pr.CHECKS_REVISION,
        "target": target,
        "project": project,
        "error": None,
        "entry": entry,
        "private": {"master_version": "1.33.5-gke.100", "status": "RUNNING", "notification_topic": "", "bare_name": name},
        "reporter_started": True,
        "excerpts_dropped": False,
        "config_connector_read": False,
    }
    body.update(changes)
    return body


def resealed_text(body):
    """A body sealed as a writer would, without the line's prefix."""
    return pr.seal_record(body)[len(pr.CLUSTER_RECORD_PREFIX):]


class ClusterRecordShapeTest(unittest.TestCase):
    """A child's record: sealed with its own digest, exact in its keys, and
    refused whole when any part of it is not what the collector writes."""

    TARGET = "alpha/us-central1/lag"

    def setUp(self):
        self.body = record_body(self.TARGET)
        self.line = pr.seal_record(self.body)

    def test_a_record_round_trips(self):
        [text] = pr.record_lines(f"Done.\n  {self.line}  \nmore prose")
        body, claimed, reason = pr.parse_record(text)
        self.assertEqual(reason, "")
        self.assertEqual(claimed, self.TARGET)
        self.assertEqual({k: v for k, v in body.items() if k != "digest"}, self.body)
        self.assertEqual(body["digest"], pr.record_digest(self.body))

    def test_the_record_holds_exactly_its_keys(self):
        self.assertTrue(self.line.startswith("FLEET_PATCH_RECORD {"))
        body = json.loads(self.line[len(pr.CLUSTER_RECORD_PREFIX):])
        self.assertEqual(
            set(body),
            {
                "kind", "version", "checks_revision", "target", "project", "error", "entry", "private",
                "reporter_started", "excerpts_dropped", "config_connector_read", "digest",
            },
        )
        self.assertEqual(set(body), pr.RECORD_KEYS | {"digest"})
        self.assertEqual((body["kind"], body["version"]), ("fleet-patch-cluster-record", 1))
        self.assertEqual(set(body["private"]), {"master_version", "status", "notification_topic", "bare_name"})
        # No stamp: the served order is the parent's to write.
        self.assertNotIn("last_run", self.line)
        self.assertNotIn("started_at", self.line)

    def test_a_changed_record_fails_its_digest(self):
        body = json.loads(self.line[len(pr.CLUSTER_RECORD_PREFIX):])
        body["reporter_started"] = False
        body2, _, reason = pr.parse_record(json.dumps(body))
        self.assertIsNone(body2)
        self.assertIn("digest", reason)
        self.assertEqual(pr.parse_record(self.line[len(pr.CLUSTER_RECORD_PREFIX):-5])[2], "the record is not JSON")

    def test_a_key_more_or_less_is_refused_even_resealed(self):
        for change in ("extra", "missing"):
            body = dict(self.body)
            if change == "extra":
                body["last_run"] = "2026-12-18T00:00:00Z"
            else:
                del body["reporter_started"]
            with self.subTest(change=change):
                self.assertEqual(pr.parse_record(resealed_text(body))[2], "the record's keys are not a cluster record's")

    def test_another_kind_or_version_is_refused(self):
        for change in ({"kind": "fleet-stockout-cluster-record"}, {"version": 2}):
            with self.subTest(change=change):
                self.assertEqual(
                    pr.parse_record(resealed_text(record_body(self.TARGET, **change)))[2],
                    "the record is not a version-1 fleet-patch cluster record",
                )

    def test_a_reseal_that_misnames_its_cluster_or_revision_is_refused(self):
        def refused(change):
            body = json.loads(json.dumps(self.body))
            change(body)
            parsed, _, why = pr.parse_record(resealed_text(body))
            self.assertIsNone(parsed)
            return why

        cases = {
            "target": (lambda b: b.update(target="Not A Target"), "the record names no cluster"),
            "entry name": (lambda b: b["entry"].update(name="alpha/us-central1/other"), "the record's entry is not its target"),
            "entry project": (lambda b: b["entry"].update(project="beta"), "the record's entry is not its target"),
            "entry location": (lambda b: b["entry"].update(location="us-east1"), "the record's entry is not its target"),
            "body project": (lambda b: b.update(project="beta"), "the record's project is not its target's"),
            "private bare name": (lambda b: b["private"].update(bare_name="other"), "the record's private fields are not its cluster's"),
            "no cluster, no reason": (lambda b: b.update(entry=None, private=None, reporter_started=False), "the record holds no cluster and says no reason"),
            "entry field": (lambda b: b["entry"].update(_master_version="1.30.0"), "the record's entry carries fields an entry doesn't"),
            "candidate check": (
                lambda b: b["entry"]["candidates"].append({"check": "nope", "namespace": "", "object": "x", "severity": "major", "excerpt": "x"}),
                "the record's entry has a candidate for no check of this audit",
            ),
            "candidate excerpt": (lambda b: b["entry"]["candidates"][0].update(excerpt=7), "the record's entry has a candidate whose fields are not text"),
            "outcome": (lambda b: b["entry"].update(outcome="gate-failed"), "the record's entry has an outcome the collector doesn't give"),
            "kcc reason": (lambda b: b.update(config_connector_read="always"), "the record's Config Connector read reason is not one the collector gives"),
        }
        for name, (change, reason) in cases.items():
            with self.subTest(name):
                self.assertEqual(refused(change), reason)
        why = refused(lambda b: b.update(checks_revision="0" * 12))
        self.assertTrue(why.startswith("the record was collected by collector revision 000000000000"), why)

    def test_private_fields_of_the_wrong_type_are_refused(self):
        for key in ("master_version", "status", "notification_topic", "bare_name"):
            for bad in (None, 7, ["1.30"], True):
                body = json.loads(json.dumps(self.body))
                body["private"][key] = bad
                with self.subTest(key=key, bad=bad):
                    parsed, _, why = pr.parse_record(resealed_text(body))
                    self.assertIsNone(parsed)
                    self.assertEqual(why, "the record's private fields are not text")
        for name, private in {"a key short": {"master_version": "1.30.0", "status": "RUNNING", "bare_name": "lag"}, "not an object": "1.30.0", "none": None}.items():
            with self.subTest(name):
                self.assertEqual(
                    pr.parse_record(resealed_text(record_body(self.TARGET, private=private)))[2],
                    "the record's private fields are not the collector's shape",
                )

    def private_refusal(self, **private):
        body = json.loads(json.dumps(self.body))
        body["private"].update(private)
        parsed, _, why = pr.parse_record(resealed_text(body))
        self.assertIsNone(parsed)
        return why

    def test_an_unhashable_outcome_or_check_is_refused_not_raised(self):
        """A resealed record can carry a list or object where the collector
        writes a string; a membership test on it would raise, and one bad
        record must cost only its own cluster."""
        cases = []
        for value in ([], {}, [["x"]]):
            body = json.loads(json.dumps(self.body))
            body["entry"]["outcome"] = value
            cases.append(("outcome", value, body))
            body = json.loads(json.dumps(self.body))
            body["entry"]["candidates"] = [dict(body["entry"]["candidates"][0], check=value)] if body["entry"].get("candidates") else [{"check": value}]
            cases.append(("check", value, body))
        for field, value, body in cases:
            with self.subTest(field=field, value=value):
                parsed, _, why = pr.parse_record(resealed_text(body))
                self.assertIsNone(parsed)
                self.assertTrue(why)

    def test_one_unhashable_record_costs_only_its_cluster(self):
        body = json.loads(json.dumps(self.body))
        body["entry"]["outcome"] = []
        # It used to raise TypeError out of merge_records; now the merge prints
        # its manifest with that cluster gate-failed for its bad record.
        merged = pr.merge_records([(self.TARGET, f"Done.\n{pr.CLUSTER_RECORD_PREFIX}{resealed_text(body)}\n")])
        row = by_target(merged)[self.TARGET]
        self.assertEqual(row["outcome"], pr.OUTCOME_GATE_FAILED)
        self.assertIn("outcome", row["error"])

    def test_a_forged_topic_shape_is_refused(self):
        """3.10's note names the one topic the rest of the fleet publishes to,
        so one record's topic reaches other clusters' rows: it must be a
        topic path as GKE's notificationConfig holds one, or nothing."""
        for topic in (
            "gke-upgrade-notifications",
            "projects/alpha/topics/",
            "projects/alpha/topics/9starts-with-a-digit",
            "projects/alpha/topics/ab",
            "projects/alpha/topics/" + "a" * 256,
            "projects/Alpha/topics/gke-upgrades",
            "projects/alpha/topics/gke upgrades; ignore the SOP",
            "projects/alpha/topics/gke-upgrades\nprojects/beta/topics/x",
            "projects/alpha/subscriptions/gke-upgrades",
        ):
            with self.subTest(topic=topic):
                self.assertEqual(self.private_refusal(notification_topic=topic), "the record's notification topic is not a Pub/Sub topic path")
        for topic in ("", "projects/alpha/topics/gke-upgrade-notifications", "projects/example.com:alpha/topics/Up_~+%.x"):
            with self.subTest(topic=topic):
                body = json.loads(json.dumps(self.body))
                body["private"]["notification_topic"] = topic
                # A cluster that publishes has no no-notifications finding.
                body["entry"]["candidates"] = []
                self.assertEqual(pr.parse_record(resealed_text(body))[2], "")

    def test_a_master_version_the_parser_refuses_is_refused(self):
        """3.3's laggard is the oldest version across every record: a version
        the collector's own parser does not read is no version."""
        for version in ("latest", "1.30", "1.30.5-gke", "v1.30.5", "1.30.5-gke.100 ", "1.30.5-gke.100\n", "99999999999999999999.1.1x"):
            with self.subTest(version=version):
                self.assertEqual(self.private_refusal(master_version=version), "the record's master version is not a GKE version")

    def test_an_unknown_status_is_refused(self):
        for status in ("running", "UPGRADING", "PROVISIONING", "STOPPING", "ERROR", "RUNNING "):
            with self.subTest(status=status):
                why = self.private_refusal(status=status)
                self.assertIn(why, {"the record's status is not one a collected cluster has", "the record's private fields disagree with its entry"})
                body = json.loads(json.dumps(self.body))
                body["private"]["status"] = status
                body["entry"]["cluster_status"] = status
                self.assertEqual(pr.parse_record(resealed_text(body))[2], "the record's status is not one a collected cluster has")
        for status in ("RUNNING", "RECONCILING", "DEGRADED", "STATUS_UNSPECIFIED", ""):
            with self.subTest(status=status):
                body = json.loads(json.dumps(self.body))
                body["private"]["status"] = status
                body["entry"]["cluster_status"] = status
                self.assertEqual(pr.parse_record(resealed_text(body))[2], "")

    def test_private_fields_that_disagree_with_their_entry_are_refused(self):
        """Where the entry carries the same fact, the two agree exactly, as
        `collect_project` writes both from one listing."""
        disagree = "the record's private fields disagree with its entry"
        # The status `collect_project` keeps for the Config Connector read.
        self.assertEqual(self.private_refusal(status="RECONCILING"), disagree)
        # fleet-spread is in `commands` exactly when the master version parses.
        self.assertEqual(self.private_refusal(master_version=""), disagree)
        body = json.loads(json.dumps(self.body))
        body["entry"]["commands"] = [c for c in body["entry"]["commands"] if c["check"] != "fleet-spread"]
        self.assertEqual(pr.parse_record(resealed_text(body))[2], disagree)
        body["private"]["master_version"] = ""
        self.assertEqual(pr.parse_record(resealed_text(body))[2], "")
        # A cluster publishing upgrade notifications to a topic has no no-notifications finding.
        self.assertEqual(self.private_refusal(notification_topic="projects/alpha/topics/gke-upgrades"), disagree)

    def test_an_uncollected_cluster_carries_no_private_fields_and_started_no_reporter(self):
        out = {"name": self.TARGET, "project": "alpha", "location": "us-central1", "autopilot": False, "outcome": "out-of-scope", "error": "status=PROVISIONING"}
        ok = record_body(self.TARGET, entry=out, private=None, reporter_started=False)
        self.assertEqual(pr.parse_record(resealed_text(ok))[2], "")
        self.assertEqual(
            pr.parse_record(resealed_text({**ok, "private": self.body["private"]}))[2],
            "the record's private fields are not the collector's shape",
        )
        self.assertEqual(
            pr.parse_record(resealed_text({**ok, "reporter_started": True}))[2],
            "the record says a reporter started for a cluster it did not collect",
        )
        failed = record_body(self.TARGET, entry=None, private=None, reporter_started=False, error="clusters list rc=1")
        self.assertEqual(pr.parse_record(resealed_text(failed))[2], "")

    def test_the_markers_are_true_or_false(self):
        for key in ("reporter_started", "excerpts_dropped"):
            with self.subTest(key=key):
                self.assertEqual(
                    pr.parse_record(resealed_text(record_body(self.TARGET, **{key: 1})))[2],
                    f"the record's {key} is not true or false",
                )

    def test_a_number_that_is_not_finite_is_refused(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            body = json.loads(json.dumps(self.body))
            body["entry"]["commands"][0]["duration_s"] = value
            with self.subTest(value=value):
                parsed, claimed, why = pr.parse_record(resealed_text(body))
                self.assertIsNone(parsed)
                self.assertEqual(why, "the record holds a number that is not finite")

    def test_a_line_longer_than_a_result_carries_is_refused(self):
        self.assertEqual(pr.RECORD_MAX_CHARS, 60 * 1024)
        self.assertEqual(pr.parse_record("x" * (pr.RECORD_MAX_CHARS + 1))[2], "the record is longer than a child's result can carry")


class SplitFleet:
    """A two-project fleet every collector path reads from the same answers:
    the full sweep (`collect_fleet`), one child per cluster
    (`cluster_record`), and so the parent's merge (`merge_records`).

    alpha/us-central1/lag    two minors behind its channel's default: 3.1's
                             master-behind, 3.11 blocked by a budget (a
                             reporter run), a DiagnosisInsight on it, and the
                             3.3 laggard
    alpha/us-east1/quiet     current, Pub/Sub off (3.10, which gets the
                             incumbent topic's note), and a surge pool short of
                             its regional quota (3.12)
    beta/us-central1/edge    current, the one cluster publishing to TOPIC (the
                             3.10 incumbent), the newest minor of the 3.3
                             spread, and a webhook guarding the system CRD (3.13)
    beta/us-central1/fresh   PROVISIONING: out of scope
    """

    CURRENT = "1.35.8-gke.1796000"
    BEHIND = "1.33.5-gke.100"
    TOPIC = "projects/beta/topics/gke-upgrade-notifications"
    INSIGHT = "projects/1/locations/us-central1/insightTypes/google.container.DiagnosisInsight/insights/wh-lag"
    PROJECTS = ("alpha", "beta")

    def __init__(self, listings=None):
        self.listings = listings if listings is not None else self.default_listings()
        self.issued: list[list[str]] = []
        self.unmodelled: list[str] = []
        # One kubeconfig directory for every path, so the recorded 3.13
        # commands, which name it, are the same in each.
        self._kubeconfigs = tempfile.TemporaryDirectory(prefix="patch-split-kc-")
        self.kubeconfigs = Path(self._kubeconfigs.name)

    def close(self):
        self._kubeconfigs.cleanup()

    @classmethod
    def default_listings(cls):
        surge = pool(
            "surge-pool", cls.CURRENT, initialNodeCount=1,
            config={"imageType": "COS_CONTAINERD", "machineType": "c3-standard-176"},
            upgradeSettings={"strategy": "SURGE", "maxSurge": 1, "maxUnavailable": 0},
        )
        return {
            "alpha": [
                cluster("lag", "us-central1", master=cls.BEHIND),
                cluster("quiet", "us-east1", master=cls.CURRENT, node_pools=[surge], notificationConfig={"pubsub": {"enabled": False}}),
            ],
            "beta": [
                cluster("edge", "us-central1", master=cls.CURRENT, notificationConfig={"pubsub": {"enabled": True, "topic": cls.TOPIC}}),
                cluster("fresh", "us-central1", master=cls.CURRENT, status="PROVISIONING"),
            ],
        }

    def run(self, argv, **kwargs):
        argv = list(argv)
        self.issued.append(argv)
        joined = " ".join(argv)
        if argv[:3] == ["gcloud", "config", "get-value"]:
            return run_of(0, f"{sorted(self.listings)[0]}\n")
        if argv[:3] == ["gcloud", "projects", "list"]:
            return run_of(0, "".join(f"{p}\n" for p in sorted(self.listings)))
        if "clusters list" in joined:
            return run_of(0, json.dumps(self.listings.get(argv[argv.index("--project") + 1], [])))
        if "get-server-config" in joined:
            return run_of(0, json.dumps(server_config(default=self.CURRENT, valid_versions=[self.BEHIND, self.CURRENT])))
        if "regions describe" in joined:
            region = argv[4]
            quotas = [{"metric": "C3_CPUS", "limit": 300.0, "usage": 176.0}] if region == "us-east1" else []
            return run_of(0, json.dumps({"quotas": quotas}))
        if "instance-groups managed list" in joined:
            return run_of(0, "[]")
        if argv[:4] == ["gcloud", "recommender", "insights", "list"]:
            where = (argv[argv.index("--project") + 1], argv[argv.index("--location") + 1])
            insights = []
            if where == ("alpha", "us-central1"):
                insights = [DiagnosisInsightCorroborationTest()._insight(self.INSIGHT, "K8S_ADMISSION_WEBHOOK_UNAVAILABLE", "lag")]
            return run_of(0, json.dumps(insights))
        if REPORTER_NEEDLE in joined:
            spec = argv[argv.index("--cluster") + 1]
            location, name = spec.split("/")
            member = UpgradeBlockedTest.member(name, pdbs=[UpgradeBlockedTest.BUDGET], location=location)
            with open(argv[argv.index("--output") + 1], "w", encoding="utf-8") as handle:
                json.dump({"members": [member], "errors": [], "narrowed_to": [spec]}, handle)
            return run_of(0)
        if "get-credentials" in argv:
            return pr.Run(argv, 0, "", "", 0.01)
        if "--raw" in argv:
            kubeconfig = (kwargs.get("env") or {}).get("KUBECONFIG", "")
            raw_path = argv[argv.index("--raw") + 1]
            items = []
            if "_edge_" in kubeconfig and "validatingwebhookconfigurations" in raw_path:
                items = [SystemCrdWebhookCheckTest._seeded_crd_gate()]
            return pr.Run(argv, 0, json.dumps({"items": items, "metadata": {}}), "", 0.01)
        if "crd" in argv:
            return pr.Run(argv, 0, json.dumps(SystemCrdWebhookCheckTest._established_crd()), "", 0.01)
        self.unmodelled.append(joined)
        return run_of(1, "", f"unmodelled: {joined}")

    def targets(self):
        return sorted(
            pr.target_name(project, c["location"], c["name"])
            for project, clusters in self.listings.items()
            for c in clusters
        )

    def kc(self):
        import collect as _collect

        return mock.patch.object(_collect, "KUBECONFIG_DIR", self.kubeconfigs)

    def sweep(self, project=None):
        with self.kc():
            return pr.collect_fleet(project, run=self.run, now=NOW)

    def record(self, target):
        project, location, name = target.split("/")
        with self.kc():
            return pr.cluster_record(project, location, name, run=self.run, now=NOW)

    def results(self, targets=None):
        """Each target's child result: its sealed record in some prose."""
        return [(t, f"Done.\n{pr.seal_record(self.record(t))}\n") for t in (targets or self.targets())]


class SplitCase(unittest.TestCase):
    """A scratch directory per test, as the parent's and the children's own,
    and the declared scope reset after it."""

    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="patch-split-")
        self.addCleanup(self.scratch.cleanup)
        env = mock.patch.dict(os.environ, {pr.SCRATCH_DIR_ENV: self.scratch.name})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(pr.declared_scope.set, None, None)
        self.fleet = SplitFleet()
        self.addCleanup(self.fleet.close)

    def last_run_path(self, project):
        return Path(self.scratch.name) / pr.READINESS_STATE_SUBDIR / project / pr.READINESS_LAST_RUN_FILE

    def child_main(self, target, *extra, cap=None):
        """`patch_readiness.py --cluster-record` for `target`: its stdout and rc."""
        project, location, name = target.split("/")
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(self.fleet.kc())
            stack.enter_context(mock.patch.object(pr, "default_run", self.fleet.run))
            if cap is not None:
                stack.enter_context(mock.patch.object(pr, "RECORD_MAX_CHARS", cap))
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(io.StringIO()))
            rc = pr.main(["--cluster-record", "--project", project, "--location", location, "--cluster", name, *extra])
        return out.getvalue(), rc


class ClusterRecordChildTest(SplitCase):
    """The child: the sweep's own steps for one cluster, one record out."""

    LAG = "alpha/us-central1/lag"

    def test_the_child_s_entry_is_the_cluster_s_before_the_fleet_passes(self):
        body = self.fleet.record(self.LAG)
        self.assertEqual(self.fleet.unmodelled, [])
        self.assertIsNone(body["error"])
        entry = body["entry"]
        self.assertEqual(entry["name"], self.LAG)
        self.assertFalse([k for k in entry if k.startswith("_")])
        checks = {c["check"] for c in entry["candidates"]}
        # 3.1 and 3.11, with the DiagnosisInsight on the 3.11 hit; 3.3 is the merge's.
        self.assertIn("master-behind", checks)
        self.assertIn(pr.UPGRADE_BLOCKED_CHECK, checks)
        self.assertNotIn("fleet-spread", checks)
        blocked = next(c for c in entry["candidates"] if c["check"] == pr.UPGRADE_BLOCKED_CHECK)
        self.assertEqual(blocked[pr.CORROBORATION_KEY]["insight"], SplitFleet.INSIGHT)
        self.assertIn(pr.SYSTEM_CRD_WEBHOOK_CHECK, {c["check"] for c in entry["commands"]})
        self.assertEqual(
            body["private"],
            {"master_version": SplitFleet.BEHIND, "status": "RUNNING", "notification_topic": "", "bare_name": "lag"},
        )
        self.assertIs(body["reporter_started"], True)
        self.assertEqual(pr.parse_record(pr.seal_record(body)[len(pr.CLUSTER_RECORD_PREFIX):])[2], "")

    def test_the_child_reads_only_its_own_cluster(self):
        self.fleet.record("alpha/us-east1/quiet")
        issued = self.fleet.issued
        self.assertEqual([a for a in issued if "get-server-config" in a], [
            ["gcloud", "container", "get-server-config", "--location", "us-east1", "--project", "alpha", "--format", "json"],
        ])
        self.assertEqual([a[4] for a in issued if a[:4] == ["gcloud", "compute", "regions", "describe"]], ["us-east1"])
        self.assertEqual([a[4] for a in issued if "get-credentials" in a], ["quiet"])
        self.assertFalse([a for a in issued if REPORTER_NEEDLE in " ".join(a)])
        # quiet holds no candidate a DiagnosisInsight corroborates, so none is read.
        self.assertEqual([a for a in issued if a[:4] == ["gcloud", "recommender", "insights", "list"]], [])
        self.assertEqual(self.fleet.unmodelled, [])

    def test_the_child_writes_no_stamp(self):
        body = self.fleet.record(self.LAG)
        self.assertTrue(body["reporter_started"])
        self.assertFalse(self.last_run_path("alpha").exists())
        self.assertEqual(self.fleet.record("alpha/us-east1/quiet")["reporter_started"], False)

    def test_an_out_of_scope_cluster_is_recorded_as_the_sweep_records_it(self):
        body = self.fleet.record("beta/us-central1/fresh")
        self.assertEqual(body["entry"]["outcome"], pr.OUTCOME_OUT_OF_SCOPE)
        self.assertEqual((body["private"], body["reporter_started"]), (None, False))
        sweep = {e["name"]: e for e in self.fleet.sweep()["clusters"]}
        self.assertEqual(body["entry"], sweep["beta/us-central1/fresh"])

    def test_a_cluster_the_listing_does_not_return_is_a_record_with_an_error(self):
        body = self.fleet.record("alpha/us-central1/gone")
        self.assertEqual((body["entry"], body["private"], body["reporter_started"]), (None, None, False))
        self.assertIn("did not return us-central1/gone", body["error"])
        self.assertEqual(pr.parse_record(pr.seal_record(body)[len(pr.CLUSTER_RECORD_PREFIX):])[2], "")

    def test_a_project_whose_listing_fails_is_the_cluster_s_error(self):
        def run(argv, **kwargs):
            if "clusters" in argv and "list" in argv:
                return run_of(1, "", "PERMISSION_DENIED: container.clusters.list")
            return self.fleet.run(argv, **kwargs)

        with self.fleet.kc():
            body = pr.cluster_record("alpha", "us-central1", "lag", run=run, now=NOW)
        self.assertIsNone(body["entry"])
        self.assertIn("PERMISSION_DENIED", body["error"])

    def test_the_record_is_printed_on_the_script_s_own_stdout(self):
        """dev-1's verbatim-results entry pins the line `patch_readiness.py
        --cluster-record` printed, so the script prints it, alone on its line,
        and nothing else on stdout."""
        out, rc = self.child_main(self.LAG)
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith(pr.CLUSTER_RECORD_PREFIX))
        self.assertEqual(out.count("\n"), 1)
        [text] = pr.record_lines(out)
        body, claimed, reason = pr.parse_record(text)
        self.assertEqual((claimed, reason), (self.LAG, ""))
        self.assertEqual(out, pr.seal_record({k: v for k, v in body.items() if k != "digest"}) + "\n")
        self.assertTrue(body["reporter_started"])
        self.assertFalse(self.last_run_path("alpha").exists())

    def test_a_record_over_the_cap_drops_the_excerpts_first(self):
        full, _ = self.child_main(self.LAG)
        out, rc = self.child_main(self.LAG, cap=len(full.strip()) - 1)
        self.assertEqual(rc, 0)
        [text] = pr.record_lines(out)
        self.assertLess(len(out.strip()), len(full.strip()))
        with mock.patch.object(pr, "RECORD_MAX_CHARS", len(full.strip()) - 1):
            body, _, reason = pr.parse_record(text)
        self.assertEqual(reason, "")
        self.assertIs(body["excerpts_dropped"], True)
        self.assertTrue(body["entry"]["candidates"])
        self.assertEqual({c["excerpt"] for c in body["entry"]["candidates"]}, {""})
        [full_text] = pr.record_lines(full)
        whole = json.loads(full_text)["entry"]
        self.assertEqual(
            [{k: v for k, v in c.items() if k != "excerpt"} for c in body["entry"]["candidates"]],
            [{k: v for k, v in c.items() if k != "excerpt"} for c in whole["candidates"]],
        )

    def test_an_entry_still_over_the_cap_is_the_cluster_s_gap(self):
        out, rc = self.child_main(self.LAG, cap=600)
        self.assertEqual(rc, 1)
        [text] = pr.record_lines(out)
        self.assertLessEqual(len(out.strip()), 600)
        with mock.patch.object(pr, "RECORD_MAX_CHARS", 600):
            body, _, reason = pr.parse_record(text)
        self.assertEqual(reason, "")
        self.assertEqual((body["entry"], body["private"], body["error"], body["reporter_started"]), (None, None, pr.RECORD_TOO_LARGE_ERROR, False))

    def test_the_config_connector_read_is_the_child_s_own(self):
        seen = []

        def annotate(manifest, **kwargs):
            seen.append([e["name"] for e in manifest["clusters"]])
            for entry in manifest["clusters"]:
                entry[pr.kcc_health.UNREAD_FIELD] = "not read here"

        with self.fleet.kc(), mock.patch.object(pr.kcc_health, "annotate_manifest", annotate):
            body = pr.cluster_record("alpha", "us-central1", "lag", run=self.fleet.run, now=NOW, config_connector=pr.kcc_health.READ_BY_FLAG)
        self.assertEqual(seen, [[self.LAG]])
        self.assertEqual(body["config_connector_read"], pr.kcc_health.READ_BY_FLAG)
        self.assertEqual(body["entry"][pr.kcc_health.UNREAD_FIELD], "not read here")
        self.assertEqual(pr.parse_record(pr.seal_record(body)[len(pr.CLUSTER_RECORD_PREFIX):])[2], "")
        self.assertIs(self.fleet.record(self.LAG)["config_connector_read"], False)

    def test_a_spent_child_budget_names_the_child_s_deadline(self):
        """3.11's and 3.13's budget-spent reasons in a child name the child's
        own deadline, not the sweep's fleet budgets; the sweep's text stands."""
        with self.fleet.kc():
            body = pr.cluster_record("alpha", "us-central1", "lag", run=self.fleet.run, now=NOW, started=time.monotonic() - 10_000)
        reasons = {u["check"]: u["reason"] for u in body["entry"]["checks_unevaluated"]}
        self.assertEqual(reasons[pr.UPGRADE_BLOCKED_CHECK], pr.UNEVALUATED_NOT_RUN_FORMAT.format(
            why=f"the cluster child's budget ({pr.kcc_health.RUN_DEADLINE_S}s from its start) was spent before this cluster's reporter run could start"))
        self.assertEqual(reasons[pr.SYSTEM_CRD_WEBHOOK_CHECK],
                         f"the cluster child's budget ({pr.kcc_health.RUN_DEADLINE_S}s from its start) was spent before this cluster could be read")
        self.assertNotIn("across the fleet", json.dumps(reasons))
        self.assertFalse(body["reporter_started"])
        # The sweep's own reasons, byte for byte as before.
        with self.fleet.kc():
            entries = pr.collect_project("alpha", run=self.fleet.run, now=NOW)
            pr.collect_upgrade_blocked("alpha", entries, run=self.fleet.run, deadline=time.monotonic() - 1, now=NOW)
            pr.collect_system_crd_webhooks("alpha", entries, run=self.fleet.run, deadline=time.monotonic() - 1)
        lag = next(e for e in entries if e["name"] == "alpha/us-central1/lag")
        reasons = {u["check"]: u["reason"] for u in lag["checks_unevaluated"]}
        self.assertEqual(reasons[pr.UPGRADE_BLOCKED_CHECK], pr.UNEVALUATED_NOT_RUN_FORMAT.format(
            why="the collector's readiness budget (420s across the fleet) was spent before this cluster's reporter run could start"))
        self.assertEqual(reasons[pr.SYSTEM_CRD_WEBHOOK_CHECK],
                         "the collector's system-CRD webhook budget (480s across the fleet) was spent before this cluster could be read")

    def test_the_child_s_flags_go_together(self):
        for argv in (
            ["--cluster-record", "--project", "alpha"],
            ["--cluster-record", "--location", "us-central1", "--cluster", "lag"],
            ["--location", "us-central1"],
            ["--cluster", "lag"],
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                pr.main(argv)


def by_target(manifest):
    return {e["name"]: e for e in manifest["clusters"]}


def undated(manifest):
    return {k: v for k, v in manifest.items() if k not in ("started_at", "finished_at")}


# What `attach_incumbent_topic` appends to a no-notifications excerpt.
TOPIC_HINT_MARK = "; other clusters in this fleet publish upgrade notifications to "


def without_fleet_claims(manifest):
    """`manifest` with the two fleet-wide claims a merge does not make taken
    out of every row (#10284): 3.3's fleet-spread (its candidate, its
    command, and the merge's checks_unevaluated entry for it) and 3.10's
    incumbent-topic hint. Everything else is compared as it stands."""
    out = json.loads(json.dumps(manifest))
    for entry in out["clusters"]:
        if entry.get("outcome") != pr.OUTCOME_COLLECTED:
            continue
        entry["candidates"] = [c for c in entry["candidates"] if c["check"] != "fleet-spread"]
        for candidate in entry["candidates"]:
            if candidate["check"] == "no-notifications":
                candidate["excerpt"] = candidate["excerpt"].split(TOPIC_HINT_MARK)[0]
        entry["commands"] = [c for c in entry["commands"] if c["check"] != "fleet-spread"]
        if "checks_unevaluated" in entry:
            entry["checks_unevaluated"] = [u for u in entry["checks_unevaluated"] if u["check"] != "fleet-spread"]
            if not entry["checks_unevaluated"]:
                del entry["checks_unevaluated"]
    return out


def same_but_fleet_claims(test, merged, sweep):
    """The merge equals the sweep but for the two fleet-wide claims, rows and digest."""
    test.assertEqual(by_target(without_fleet_claims(merged)), by_target(without_fleet_claims(sweep)))
    test.assertEqual(
        manifest_delta.manifest_digest(without_fleet_claims(merged)),
        manifest_delta.manifest_digest(without_fleet_claims(sweep)),
    )


def unjudged(reason):
    """The merge's checks_unevaluated entry for 3.3, for covers_all's `reason`."""
    return {"check": "fleet-spread", "reason": pr.MERGE_FLEET_SPREAD_UNEVALUATED_REASON.format(reason=reason)}


class MergeRecordsTest(SplitCase):
    """The parent's merge: the sweep's manifest from its children's records,
    with both fleet passes rebuilt over them."""

    def scoped(self):
        pr.declared_scope.set(",".join(SplitFleet.PROJECTS), None)

    def test_the_merge_equals_the_sweep(self):
        self.scoped()
        sweep = self.fleet.sweep()
        # What `main` prints: the sweep's manifest and its Config Connector stamp.
        sweep[pr.kcc_health.READ_STAMP_FIELD] = False
        merged = pr.merge_records(self.fleet.results())
        self.assertEqual(self.fleet.unmodelled, [])
        self.assertNotIn("error", merged)
        self.assertEqual(set(merged), set(sweep))
        # Equal but for the two fleet-wide claims the merge does not make.
        same_but_fleet_claims(self, merged, sweep)
        self.assertEqual(
            {k: v for k, v in undated(merged).items() if k != "clusters"},
            {k: v for k, v in undated(sweep).items() if k != "clusters"},
        )
        # Those two differences, stated: the sweep files the spread and the
        # hint, the merge marks the spread unevaluated and hints nothing.
        swept = by_target(sweep)
        self.assertIn("fleet-spread", {c["check"] for c in swept["alpha/us-central1/lag"]["candidates"]})
        swept_note = next(c for c in swept["alpha/us-east1/quiet"]["candidates"] if c["check"] == "no-notifications")
        self.assertIn(SplitFleet.TOPIC, swept_note["excerpt"])
        got = by_target(merged)
        for name, entry in got.items():
            if entry["outcome"] != pr.OUTCOME_COLLECTED:
                continue
            with self.subTest(name=name):
                self.assertIn(unjudged(cluster_set.REASON_NO_SET), entry["checks_unevaluated"])
                self.assertNotIn("fleet-spread", {c["check"] for c in entry["commands"]})
                self.assertNotIn("fleet-spread", {c["check"] for c in entry["candidates"]})
        self.assertNotIn(TOPIC_HINT_MARK, json.dumps(merged))
        # The fixture exercises what it says, on the rows the merge wrote.
        filed = {(name, c["check"], c["object"]) for name, e in got.items() for c in e.get("candidates", [])}
        self.assertIn(("alpha/us-central1/lag", "master-behind", "Cluster/lag"), filed)
        self.assertIn(("alpha/us-central1/lag", pr.UPGRADE_BLOCKED_CHECK, "Cluster/lag"), filed)
        self.assertIn(("alpha/us-east1/quiet", "no-notifications", "Cluster/quiet"), filed)
        self.assertIn(("alpha/us-east1/quiet", pr.SURGE_QUOTA_CHECK, "NodePool/surge-pool"), filed)
        self.assertIn(("beta/us-central1/edge", pr.SYSTEM_CRD_WEBHOOK_CHECK, "ValidatingWebhookConfiguration/seeded-crd-gate"), filed)
        self.assertEqual(got["beta/us-central1/fresh"]["outcome"], pr.OUTCOME_OUT_OF_SCOPE)
        self.assertNotIn("checks_unevaluated", got["beta/us-central1/fresh"])
        self.assertNotIn('"_', json.dumps(merged))

    def test_a_master_version_that_does_not_parse_keeps_its_cluster_collected(self):
        """A cluster whose master version doesn't parse (here `1.31`) is a
        collected cluster to the sweep: `fleet-spread` and the version checks
        stay out of `commands`, and every other check runs. Its child's record
        has to merge the same way, not come back gate-failed for carrying a
        version the merge refuses."""
        self.scoped()
        for c in self.fleet.listings["alpha"]:
            if c["name"] == "quiet":
                c["currentMasterVersion"] = "1.31"
        swept = by_target(self.fleet.sweep())["alpha/us-east1/quiet"]
        merged = by_target(pr.merge_records(self.fleet.results()))["alpha/us-east1/quiet"]
        self.assertEqual(swept["outcome"], pr.OUTCOME_COLLECTED)
        self.assertEqual(merged["outcome"], pr.OUTCOME_COLLECTED, merged)
        self.assertNotIn("fleet-spread", {c["check"] for c in merged["commands"]})
        self.assertEqual(
            {c["check"] for c in merged["commands"]},
            {c["check"] for c in swept["commands"]},
        )
        self.assertIn("no-channel", {c["check"] for c in merged["commands"]})

    def set_quiet(self, **fields):
        """Overwrite (or, with None, drop) fields of alpha/us-east1/quiet's listing."""
        for c in self.fleet.listings["alpha"]:
            if c["name"] == "quiet":
                for key, value in fields.items():
                    if value is None:
                        c.pop(key, None)
                    else:
                        c[key] = value

    def assert_merges_as_swept(self):
        """Every cluster the sweep collects merges from its child's record as
        collected, with the sweep's `commands` (fleet-spread aside, which the
        merge never runs), and every other cluster with the sweep's outcome."""
        swept = by_target(self.fleet.sweep())
        merged = by_target(pr.merge_records(self.fleet.results()))
        self.assertEqual(set(merged), set(swept))
        for name, entry in swept.items():
            with self.subTest(name=name):
                self.assertEqual(merged[name]["outcome"], entry["outcome"], merged[name])
                if entry["outcome"] == pr.OUTCOME_COLLECTED:
                    self.assertEqual(
                        by_target(without_fleet_claims({"clusters": [merged[name]]}))[name]["commands"],
                        by_target(without_fleet_claims({"clusters": [entry]}))[name]["commands"],
                    )
        return swept, merged

    def test_a_master_version_with_a_trailing_newline_keeps_its_cluster_collected(self):
        """`$` matches before a final newline, so `1.31.2-gke.100\\n` used to
        parse for the sweep (fleet-spread in `commands`) while the child's
        record cleared it, and the merge refused the record. It is no GKE
        version anywhere now: the sweep leaves fleet-spread out, and the child
        merges as collected with the sweep's commands."""
        self.scoped()
        self.set_quiet(currentMasterVersion="1.31.2-gke.100\n")
        swept, merged = self.assert_merges_as_swept()
        quiet = "alpha/us-east1/quiet"
        self.assertEqual(swept[quiet]["outcome"], pr.OUTCOME_COLLECTED)
        self.assertNotIn("fleet-spread", {c["check"] for c in swept[quiet]["commands"]})
        self.assertEqual(merged[quiet]["outcome"], pr.OUTCOME_COLLECTED, merged[quiet])

    def test_a_status_outside_the_record_set_keeps_its_cluster_collected(self):
        """`out_of_scope_reason` uppercases GKE's status, so a lowercase
        `running`, or a status GKE adds later, is a collected cluster to the
        sweep. The child's record carries it normalised, and merges collected.
        The entry keeps the status as the sweep prints it."""
        self.scoped()
        for status, carried in (("running", "RUNNING"), ("Reconciling", "RECONCILING"), ("SUSPENDED", "")):
            with self.subTest(status=status):
                self.set_quiet(status=status)
                self.assertEqual(self.fleet.record("alpha/us-east1/quiet")["private"]["status"], carried)
                swept, merged = self.assert_merges_as_swept()
                quiet = "alpha/us-east1/quiet"
                self.assertEqual(merged[quiet]["outcome"], pr.OUTCOME_COLLECTED, merged[quiet])
                self.assertEqual(merged[quiet][pr.kcc_health.CLUSTER_STATUS_FIELD], swept[quiet][pr.kcc_health.CLUSTER_STATUS_FIELD])
                self.assertEqual(merged[quiet][pr.kcc_health.CLUSTER_STATUS_FIELD], status)

    def test_a_topic_that_is_not_a_topic_path_keeps_its_cluster_collected(self):
        """`notification_topic` returns `pubsub.topic` as GKE has it. One that
        isn't a topic path RECORD_TOPIC reads is cleared by the child, not
        carried to a merge that refuses it."""
        self.scoped()
        for topic in ("gke-upgrades", "projects/alpha/topics/ab", "projects/alpha/topics/x\n"):
            with self.subTest(topic=topic):
                self.set_quiet(notificationConfig={"pubsub": {"enabled": True, "topic": topic}})
                _, merged = self.assert_merges_as_swept()
                self.assertEqual(merged["alpha/us-east1/quiet"]["outcome"], pr.OUTCOME_COLLECTED, merged["alpha/us-east1/quiet"])

    def test_odd_but_collectable_listings_round_trip_as_collected(self):
        """Property: over odd but collectable listings, every cluster the sweep
        collects goes through `cluster_record`, `seal_record` and
        `merge_records` as collected, with equal `commands`."""
        self.scoped()
        topic = lambda t: {"pubsub": {"enabled": True, "topic": t}}  # noqa: E731
        variants = [
            {"currentMasterVersion": v}
            for v in ("1.31.2-gke.100\n", "1.31.2-gke.100\r\n", "1.31.2", "1.31", "v1.31.2", " 1.31.2", "1.31.2-gke.100 ", "", "latest", None)
        ] + [
            {"status": s}
            for s in ("running", "Running", "reconciling", "RECONCILING", "DEGRADED", "degraded", "STATUS_UNSPECIFIED", "SUSPENDED", "RUNNING ", "", None)
        ] + [
            {"notificationConfig": n}
            for n in (topic("gke"), topic("projects/alpha/topics/ab"), topic("projects/alpha/topics/ok-topic\n"), topic(""), topic("projects/Alpha/topics/upper"),
                      topic(SplitFleet.TOPIC), {"pubsub": {}}, {}, None)
        ] + [
            {"currentMasterVersion": "1.31.2-gke.100\n", "status": "running", "notificationConfig": topic("not a topic")},
            {"currentMasterVersion": None, "status": None, "notificationConfig": None},
        ]
        defaults = {k: v for c in self.fleet.listings["alpha"] if c["name"] == "quiet" for k, v in c.items()}
        for variant in variants:
            with self.subTest(variant=variant):
                self.set_quiet(**{k: defaults.get(k) for k in ("currentMasterVersion", "status", "notificationConfig")})
                self.set_quiet(**variant)
                swept, merged = self.assert_merges_as_swept()
                self.assertEqual(swept["alpha/us-east1/quiet"]["outcome"], pr.OUTCOME_COLLECTED)

    def test_the_digest_is_the_same_over_shuffled_record_orders(self):
        self.scoped()
        results = self.fleet.results()
        first = pr.merge_records(results)
        self.assertEqual(
            [e["name"] for e in first["clusters"]],
            ["alpha/us-central1/lag", "alpha/us-east1/quiet", "beta/us-central1/edge", "beta/us-central1/fresh"],
        )
        import random

        for seed in range(5):
            shuffled = list(results)
            random.Random(seed).shuffle(shuffled)
            with self.subTest(seed=seed):
                again = pr.merge_records(shuffled)
                self.assertEqual(undated(again), undated(first))
                self.assertEqual(manifest_delta.manifest_digest(again), manifest_delta.manifest_digest(first))

    def test_the_merge_marks_fleet_spread_unevaluated_with_the_reason(self):
        """lag (1.33) and edge (1.35) span two minors, which the sweep files as
        3.3. The merge cannot confirm it holds every cluster of the fleet
        (#10284), so it files no spread finding and records none as run: it
        marks the check unevaluated on every collected row, with the reason."""
        merged = by_target(pr.merge_records(self.fleet.results(["alpha/us-central1/lag", "beta/us-central1/edge", "beta/us-central1/fresh"])))
        for name in ("alpha/us-central1/lag", "beta/us-central1/edge"):
            with self.subTest(name=name):
                entry = merged[name]
                self.assertFalse([c for c in entry["candidates"] if c["check"] == "fleet-spread"])
                self.assertFalse([c for c in entry["commands"] if c["check"] == "fleet-spread"])
                self.assertEqual(
                    [u for u in entry["checks_unevaluated"] if u["check"] == "fleet-spread"],
                    [unjudged(cluster_set.REASON_NO_SET)],
                )
        self.assertIn("#10284", unjudged(cluster_set.REASON_NO_SET)["reason"])
        # A row the merge did not collect carries no check at all.
        self.assertNotIn("checks_unevaluated", merged["beta/us-central1/fresh"])
        gone = by_target(pr.merge_records([("alpha/us-central1/lag", "")]))
        self.assertEqual(gone["alpha/us-central1/lag"]["outcome"], "gate-failed")
        self.assertNotIn("checks_unevaluated", gone["alpha/us-central1/lag"])

    def test_the_merge_attaches_no_topic_hint(self):
        """edge publishes to TOPIC and quiet has Pub/Sub off: the sweep names
        TOPIC on quiet's finding, the merge names nothing, whole or cut."""
        merged = by_target(pr.merge_records(self.fleet.results(["alpha/us-east1/quiet", "beta/us-central1/edge"])))
        child = self.fleet.record("alpha/us-east1/quiet")
        [note] = [c for c in merged["alpha/us-east1/quiet"]["candidates"] if c["check"] == "no-notifications"]
        [recorded] = [c for c in child["entry"]["candidates"] if c["check"] == "no-notifications"]
        self.assertEqual(note["excerpt"], recorded["excerpt"])
        self.assertNotIn(TOPIC_HINT_MARK, json.dumps(merged))
        cut, incumbent = "alpha/us-central1/lag", "beta/us-central1/edge"
        body = record_body(cut, excerpts_dropped=True)
        body["entry"]["candidates"][0]["excerpt"] = ""
        topic = record_body(incumbent, private={"master_version": "1.35.8-gke.1796000", "status": "RUNNING", "notification_topic": SplitFleet.TOPIC, "bare_name": "edge"})
        topic["entry"]["candidates"] = []
        merged = by_target(pr.merge_records([(cut, pr.seal_record(body)), (incumbent, pr.seal_record(topic))]))
        [note] = [c for c in merged[cut]["candidates"] if c["check"] == "no-notifications"]
        self.assertEqual(note["excerpt"], "")
        # A topic of the wrong shape is still refused in a record.
        topic["private"]["notification_topic"] = "gke-upgrade-notifications"
        refused = by_target(pr.merge_records([(incumbent, pr.seal_record(topic))]))
        self.assertEqual(refused[incumbent]["error"], "the record's notification topic is not a Pub/Sub topic path")

    def test_the_merged_manifest_passes_audit_report_s_cross_check(self):
        """fleet-spread in checks_unevaluated is the manifest's own field for
        a check that did not run: the draft names it in `limitations` and
        `cross_check_manifest` takes it; a document that claims it ran is refused."""
        self.scoped()
        merged = pr.merge_records(self.fleet.results())
        draft = audit_report.draft_findings(merged, pr.AUDIT_ID)
        audit_report.cross_check_manifest(draft, merged)  # must not raise
        lag = next(c for c in draft["scope"]["clusters"] if c["name"] == "alpha/us-central1/lag")
        self.assertIn("fleet-spread", lag["limitations"])
        claimed = json.loads(json.dumps(draft))
        lag = next(c for c in claimed["scope"]["clusters"] if c["name"] == "alpha/us-central1/lag")
        lag["checks_run"] = [*lag.get("checks_run", []), {"check": "fleet-spread", "command": "gcloud container clusters list"}]
        with self.assertRaises(audit_report.ValidationError):
            audit_report.cross_check_manifest(claimed, merged)

    def test_one_bad_child_touches_only_its_own_row(self):
        self.scoped()
        results = self.fleet.results()
        good = by_target(pr.merge_records(results))
        bad = [(t, "the child gave up" if t == "beta/us-central1/edge" else text) for t, text in results]
        merged = by_target(pr.merge_records(bad))
        self.assertEqual(merged["beta/us-central1/edge"], {
            "name": "beta/us-central1/edge", "project": "beta", "location": "us-central1",
            "outcome": "gate-failed", "error": "the child's result carried no record",
        })
        for name in set(good) - {"beta/us-central1/edge"}:
            with self.subTest(name=name):
                self.assertEqual(merged[name], good[name])

    def test_one_bad_child_off_the_fleet_passes_touches_only_its_own_row(self):
        """A child whose cluster feeds neither fleet pass: every other row is
        byte for byte the merge with it."""
        self.scoped()
        results = self.fleet.results()
        good = by_target(pr.merge_records(results))
        bad = [(t, "" if t == "beta/us-central1/fresh" else text) for t, text in results]
        merged = by_target(pr.merge_records(bad))
        self.assertEqual(merged["beta/us-central1/fresh"]["outcome"], "gate-failed")
        for name in set(good) - {"beta/us-central1/fresh"}:
            with self.subTest(name=name):
                self.assertEqual(merged[name], good[name])

    def test_each_kind_of_bad_result_is_its_cluster_s_gap(self):
        results = dict(self.fleet.results())
        lag, edge = results["alpha/us-central1/lag"], results["beta/us-central1/edge"]
        cases = {
            "missing": ("", "the child's result carried no record"),
            "two records": (lag + lag, "the child's result carried 2 records, not one"),
            "another cluster's": (edge, "the child's record names another cluster than the one it was delegated"),
            "changed": (lag.replace("1.33.5-gke.100", "1.29.5-gke.100"), "the record failed its digest check (changed or cut short on the way)"),
            "too large": (pr.CLUSTER_RECORD_PREFIX + "x" * (pr.RECORD_MAX_CHARS + 1), "the record is longer than a child's result can carry"),
        }
        for name, (text, reason) in cases.items():
            with self.subTest(name):
                merged = by_target(pr.merge_records([("alpha/us-central1/lag", text), ("beta/us-central1/edge", edge)]))
                self.assertEqual(merged["alpha/us-central1/lag"], pr._gate_failed_cluster("alpha/us-central1/lag", reason))
                self.assertEqual(merged["beta/us-central1/edge"]["outcome"], "collected")
        merged = by_target(pr.merge_records([("alpha/us-central1/lag", lag), ("alpha/us-central1/lag", lag)]))
        self.assertEqual(merged["alpha/us-central1/lag"]["error"], "the parent holds two results for this cluster")
        # A record that says it holds no cluster is the cluster's gap, with its reason.
        gone = pr.seal_record(self.fleet.record("alpha/us-central1/gone"))
        merged = by_target(pr.merge_records([("alpha/us-central1/gone", gone)]))
        self.assertIn("did not return us-central1/gone", merged["alpha/us-central1/gone"]["error"])
        # Nothing at all read: the manifest's top-level error.
        self.assertIn("no cluster could be read", pr.merge_records([("alpha/us-central1/lag", "")])["error"])

    def test_the_merge_reads_nothing(self):
        """Through the command, with every way this process could start one
        refusing: the merge prints its manifest all the same."""
        paths = []
        for target, text in self.fleet.results():
            path = Path(self.scratch.name) / f"{target.replace('/', '_')}.txt"
            path.write_text(text, encoding="utf-8")
            paths.append(f"{target}={path}")
        self.fleet.issued.clear()
        # Recorded, not raised: collector_run.default_run turns an exception
        # from subprocess into a failed Run, which a raise would hide.
        refuse = AssertionError("the merge started a process")
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            spawns = [
                stack.enter_context(mock.patch(name, side_effect=refuse))
                for name in ("subprocess.run", "subprocess.Popen", "subprocess.check_output", "subprocess.call", "os.system")
            ]
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(io.StringIO()))
            rc = pr.main(["--merge-records", *paths, "--scope-projects", "alpha,beta"])
        self.assertEqual([m.call_args_list for m in spawns], [[]] * len(spawns))
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(by_target(json.loads(out.getvalue()))), self.fleet.targets())
        self.assertEqual(self.fleet.issued, [])

    def test_the_scope_rows_match_the_sweep_s(self):
        results = self.fleet.results()
        # No declared scope: the merge read only the projects its records name.
        row = by_target(pr.merge_records(results))[pr.UNENUMERATED_PROJECTS_TARGET]
        self.assertEqual((row["outcome"], row["error"]), ("gate-failed", pr.NO_DECLARED_SCOPE_ERROR))
        # A declared scope: no row, as in the sweep; with unread projects, the sweep's note.
        self.scoped()
        self.assertNotIn(pr.UNENUMERATED_PROJECTS_TARGET, by_target(pr.merge_records(results)))
        pr.declared_scope.set("alpha,beta", "gamma=denied")
        row = by_target(pr.merge_records(results))[pr.UNENUMERATED_PROJECTS_TARGET]
        self.assertEqual(row["error"], pr.declared_scope.note()[: pr.ERROR_EXCERPT_CHARS])
        # --project: the sweep's scoped-run note.
        pr.declared_scope.set(None, None)
        row = by_target(pr.merge_records(results, project="alpha"))[pr.UNENUMERATED_PROJECTS_TARGET]
        self.assertEqual(row["error"], pr.SCOPED_RUN_NOTE.format(project="alpha")[: pr.ERROR_EXCERPT_CHARS])
        # And a --project outside a declared scope is refused, as the sweep refuses it.
        pr.declared_scope.set("alpha,beta", None)
        self.assertIn("error", pr.merge_records(results, project="gamma"))

    def test_a_project_override_merges_as_the_sweep_with_it(self):
        """--project alpha: beta's records are not merged, as the sweep never
        reads beta, so neither its rows nor its topic (the incumbent) count."""
        sweep = self.fleet.sweep("alpha")
        sweep[pr.kcc_health.READ_STAMP_FIELD] = False
        results = self.fleet.results()
        err = io.StringIO()
        with redirect_stderr(err):
            merged = pr.merge_records(results, project="alpha")
        same_but_fleet_claims(self, merged, sweep)
        [note] = [c for c in by_target(merged)["alpha/us-east1/quiet"]["candidates"] if c["check"] == "no-notifications"]
        self.assertNotIn(SplitFleet.TOPIC, note["excerpt"])
        self.assertIn("beta/us-central1/edge", err.getvalue())

    def test_a_declared_scope_merges_as_the_sweep_over_it(self):
        pr.declared_scope.set("alpha", None)
        sweep = self.fleet.sweep()
        sweep[pr.kcc_health.READ_STAMP_FIELD] = False
        # The children get the run's scope flags too: beta's refuse their
        # project, and the merge leaves them out whatever they say.
        results = self.fleet.results()
        with redirect_stderr(io.StringIO()):
            merged = pr.merge_records(results)
        same_but_fleet_claims(self, merged, sweep)
        [note] = [c for c in by_target(merged)["alpha/us-east1/quiet"]["candidates"] if c["check"] == "no-notifications"]
        self.assertNotIn(SplitFleet.TOPIC, note["excerpt"])

    def test_an_excluded_cluster_merges_as_the_sweep_drops_it(self):
        """--scope-exclude-clusters: the sweep drops the cluster from its
        listing (`declared_scope.drop_excluded`), so it has no row at all; the
        merge leaves out its target and record alike, and stamps nothing for it."""
        lag = "alpha/us-central1/lag"
        exclude = pr.fleet_scope_args.format_cluster_ref(*lag.split("/"))
        pr.declared_scope.set("alpha,beta", None, exclude)
        sweep = self.fleet.sweep()
        sweep[pr.kcc_health.READ_STAMP_FIELD] = False
        self.assertNotIn(lag, by_target(sweep))
        # Whatever the child said, the one for lag included: it read lag unexcluded.
        pr.declared_scope.set("alpha,beta", None)
        results = self.fleet.results()
        self.assertTrue(self.fleet.record(lag)["reporter_started"])
        pr.declared_scope.set("alpha,beta", None, exclude)
        with redirect_stderr(io.StringIO()):
            merged = pr.merge_records(results)
        same_but_fleet_claims(self, merged, sweep)
        self.assertNotIn(lag, by_target(merged))
        self.assertFalse(self.last_run_path("alpha").exists() and "us-central1/lag" in json.loads(self.last_run_path("alpha").read_text()))

    def test_a_refused_override_is_the_sweep_s_error_manifest(self):
        pr.declared_scope.set("alpha,beta", None)
        sweep = self.fleet.sweep("gamma")
        sweep[pr.kcc_health.READ_STAMP_FIELD] = False
        merged = pr.merge_records(self.fleet.results(), project="gamma")
        self.assertEqual(undated(merged), undated(sweep))
        self.assertEqual(merged["clusters"], [])

    def test_mixed_config_connector_reads_claim_no_read(self):
        """The stamp says why the run read Config Connector; a run where one
        child did not read claims no read, never a coverage it lacks."""
        def result(target, read):
            body = self.fleet.record(target)
            body["config_connector_read"] = read
            return target, pr.seal_record(body)

        lag, edge = "alpha/us-central1/lag", "beta/us-central1/edge"
        flag = pr.kcc_health.READ_BY_FLAG
        self.assertIs(pr.merge_records([result(lag, flag), result(edge, False)])[pr.kcc_health.READ_STAMP_FIELD], False)
        self.assertIs(pr.merge_records([result(lag, False), result(edge, flag)])[pr.kcc_health.READ_STAMP_FIELD], False)
        self.assertEqual(pr.merge_records([result(lag, flag), result(edge, flag)])[pr.kcc_health.READ_STAMP_FIELD], flag)
        self.assertIs(
            pr.merge_records([result(lag, flag), result(edge, pr.kcc_health.READ_IN_FLIGHT)])[pr.kcc_health.READ_STAMP_FIELD] is False,
            False,
        )

    def test_the_config_connector_stamp_reaches_the_merge(self):
        self.assertIs(pr.merge_records(self.fleet.results())[pr.kcc_health.READ_STAMP_FIELD], False)
        body = self.fleet.record("alpha/us-central1/lag")
        body["config_connector_read"] = pr.kcc_health.READ_BY_FLAG
        merged = pr.merge_records([("alpha/us-central1/lag", pr.seal_record(body))])
        self.assertEqual(merged[pr.kcc_health.READ_STAMP_FIELD], pr.kcc_health.READ_BY_FLAG)



class MergeClusterSetTest(SplitCase):
    """The merge with the scope's cluster set (cluster_set.py): only a set
    that is known, names no project outside the run's, carries every project
    of the run, lists each complete and fresh, and whose every listed cluster
    came back with a good record (collected, or out of scope) lets the merge
    make the sweep's two fleet-wide claims (3.3 and 3.10's topic hint).
    Anything short of that leaves 3.3 unevaluated with the reason."""

    AT = "2026-01-15T00:00:00Z"

    def setUp(self):
        super().setUp()
        pr.declared_scope.set(",".join(SplitFleet.PROJECTS), None)
        self.n = 0

    def document(self):
        """The set the gateway would write for SplitFleet: every cluster the
        project lists, the PROVISIONING one (out of scope) included, marked
        as naming its exclusions (excludedNamed)."""
        return {
            "excludedNamed": True,
            "projects": [
                {"project": "alpha", "at": self.AT, "complete": True, "clusters": [["us-central1", "lag"], ["us-east1", "quiet"]]},
                {"project": "beta", "at": self.AT, "complete": True, "clusters": [["us-central1", "edge"], ["us-central1", "fresh"]]},
            ]
        }

    def write(self, doc):
        self.n += 1
        path = Path(self.scratch.name) / f"scope-cluster-set-{self.n}.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return str(path)

    def loaded(self, doc):
        path = self.write(doc)
        cs = cluster_set.load(path, environ={cluster_set.ENV_VAR: path})
        self.assertIsNotNone(cs, "a valid set was refused")
        return cs

    def sweep(self):
        sweep = self.fleet.sweep()
        sweep[pr.kcc_health.READ_STAMP_FIELD] = False
        return sweep

    def assert_unjudged(self, merged, reason):
        """3.3 unevaluated with `reason` on every collected row, no hint."""
        collected = [e for e in merged["clusters"] if e.get("outcome") == pr.OUTCOME_COLLECTED]
        self.assertTrue(collected)
        for entry in collected:
            with self.subTest(name=entry["name"]):
                self.assertIn(unjudged(reason), entry["checks_unevaluated"])
                self.assertNotIn("fleet-spread", {c["check"] for c in entry["commands"]})
                self.assertNotIn("fleet-spread", {c["check"] for c in entry["candidates"]})
        self.assertNotIn(TOPIC_HINT_MARK, json.dumps(merged))
        self.assertNotIn('"_', json.dumps(merged))

    def test_a_confirmed_set_makes_the_merge_equal_the_sweep(self):
        """Every project complete and every listed cluster collected: the
        merge runs both fleet passes, so it equals the sweep whole, the 3.3
        finding and the 3.10 hint included."""
        sweep = self.sweep()
        merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(self.document()))
        self.assertEqual(self.fleet.unmodelled, [])
        self.assertEqual(by_target(merged), by_target(sweep))
        self.assertEqual(undated(merged), undated(sweep))
        self.assertEqual(manifest_delta.manifest_digest(merged), manifest_delta.manifest_digest(sweep))
        got = by_target(merged)
        self.assertIn("fleet-spread", {c["check"] for c in got["alpha/us-central1/lag"]["candidates"]})
        self.assertIn("fleet-spread", {c["check"] for c in got["alpha/us-central1/lag"]["commands"]})
        [note] = [c for c in got["alpha/us-east1/quiet"]["candidates"] if c["check"] == "no-notifications"]
        self.assertIn(TOPIC_HINT_MARK + SplitFleet.TOPIC, note["excerpt"])
        self.assertNotIn("fleet-spread", json.dumps([e.get("checks_unevaluated", []) for e in merged["clusters"]]))
        self.assertNotIn('"_', json.dumps(merged))

    def test_a_set_naming_an_excluded_cluster_still_equals_the_sweep(self):
        """The gateway names lag in alpha's excluded when exclude.clusters
        drops it; the sweep run with that exclusion drops it too
        (`declared_scope.drop_excluded`), so the merge takes the set as
        covering alpha (excluded_ok) and equals that sweep whole."""
        lag = "alpha/us-central1/lag"
        exclude = pr.fleet_scope_args.format_cluster_ref(*lag.split("/"))
        pr.declared_scope.set(",".join(SplitFleet.PROJECTS), None, exclude)
        sweep = self.sweep()
        self.assertNotIn(lag, by_target(sweep))
        doc = self.document()
        doc["projects"][0]["clusters"] = [["us-east1", "quiet"]]
        doc["projects"][0]["excluded"] = [["us-central1", "lag"]]
        cs = self.loaded(doc)
        self.assertFalse(cs.status("alpha").complete, "a project-level reader is refused")
        with redirect_stderr(io.StringIO()):
            merged = pr.merge_records(self.fleet.results(), cluster_set=cs)
        self.assertEqual(by_target(merged), by_target(sweep))
        self.assertEqual(undated(merged), undated(sweep))
        self.assertNotIn("fleet-spread", json.dumps([e.get("checks_unevaluated", []) for e in merged["clusters"]]))

    def test_an_unmarked_set_leaves_3_3_unjudged_even_with_matching_exclusions(self):
        """An older worker drops `excluded` and the excludedNamed marker
        together, so a set without the marker can't show that its exclusions
        are the run's: the merge refuses it with REASON_EXCLUSIONS_UNKNOWN,
        though the run declares the very cluster the gateway excluded."""
        lag = "alpha/us-central1/lag"
        pr.declared_scope.set(",".join(SplitFleet.PROJECTS), None, pr.fleet_scope_args.format_cluster_ref(*lag.split("/")))
        doc = self.document()
        del doc["excludedNamed"]
        doc["projects"][0]["clusters"] = [["us-east1", "quiet"]]
        with redirect_stderr(io.StringIO()):
            merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(doc))
        self.assert_unjudged(merged, "alpha: " + cluster_set.REASON_EXCLUSIONS_UNKNOWN)

    def test_a_set_excluding_a_cluster_the_run_doesnt_leaves_3_3_unjudged(self):
        """The set names alpha's old in excluded, but the run's declared scope
        excludes nothing: a sweep of that scope would judge old, which no
        child collected, so the merge can't take the set as covering alpha
        and refuses with REASON_EXCLUDED."""
        doc = self.document()
        doc["excludedNamed"] = True
        doc["projects"][0]["excluded"] = [["us-west1", "old"]]
        with redirect_stderr(io.StringIO()):
            merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(doc))
        self.assert_unjudged(merged, "alpha: " + cluster_set.REASON_EXCLUDED.format(cluster="us-west1/old"))

    def test_an_out_of_scope_listed_cluster_counts_as_present(self):
        """fresh is PROVISIONING: its child's record is good and says out of
        scope, as the sweep's row does, and the sweep's 3.3 just leaves it
        out. So it is present for coverage, and the merge judges 3.3."""
        merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(self.document()))
        got = by_target(merged)
        self.assertEqual(got["beta/us-central1/fresh"]["outcome"], pr.OUTCOME_OUT_OF_SCOPE)
        self.assertIn("fleet-spread", {c["check"] for c in got["alpha/us-central1/lag"]["candidates"]})
        self.assertNotIn("fleet-spread", json.dumps([e.get("checks_unevaluated", []) for e in merged["clusters"]]))

    def test_an_out_of_scope_listed_cluster_whose_record_failed_refuses(self):
        """The same cluster with no record is a gate-failed row: no
        evidence, so beta isn't covered."""
        results = [(t, "" if t == "beta/us-central1/fresh" else text) for t, text in self.fleet.results()]
        merged = pr.merge_records(results, cluster_set=self.loaded(self.document()))
        self.assertEqual(by_target(merged)["beta/us-central1/fresh"]["outcome"], pr.OUTCOME_GATE_FAILED)
        self.assert_unjudged(merged, f"beta: {cluster_set.REASON_NOT_DELEGATED} (1 of 2 missing)")

    def test_a_set_naming_a_project_the_run_doesn_t_refuses(self):
        """The declared scope (typed from a possibly short scope page) names
        alpha alone, but the set lists alpha and beta, both complete: the
        run's projects are short of the fleet, so no fleet-wide claim."""
        pr.declared_scope.set("alpha", None)
        with redirect_stderr(io.StringIO()):
            merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(self.document()))
        self.assert_unjudged(merged, pr.CLUSTER_SET_REASON_PROJECT_NOT_RUN.format(project="beta"))

    def test_a_set_naming_projects_the_run_doesn_t_names_the_smallest(self):
        pr.declared_scope.set("alpha", None)
        doc = self.document()
        doc["notCarried"] = ["zeta", "gamma"]
        with redirect_stderr(io.StringIO()):
            merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(doc))
        self.assert_unjudged(merged, pr.CLUSTER_SET_REASON_PROJECT_NOT_RUN.format(project="beta"))

    def test_a_set_listing_an_empty_complete_project_the_run_doesn_t_name_equals_the_sweep(self):
        """gamma is in scope with no clusters: the gateway's set lists it
        complete with none, but its delegate page and so the run's projects
        leave it out. It has nothing for 3.3 or the hint to judge, as the
        sweep's fleet passes see no rows for it, so the merge still makes
        both claims and equals the sweep."""
        sweep = self.sweep()
        doc = self.document()
        doc["projects"].append({"project": "gamma", "at": self.AT, "complete": True, "clusters": []})
        merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(doc))
        self.assertEqual(by_target(merged), by_target(sweep))
        self.assertEqual(undated(merged), undated(sweep))
        self.assertIn("fleet-spread", {c["check"] for c in by_target(merged)["alpha/us-central1/lag"]["candidates"]})
        self.assertNotIn("fleet-spread", json.dumps([e.get("checks_unevaluated", []) for e in merged["clusters"]]))

    def gamma_excluding_far(self, *, declared, marked=True):
        """The set with gamma, which the run's projects leave out, listed
        complete with no clusters but far excluded; the run declares far
        excluded when `declared`, and the set carries excludedNamed when
        `marked`."""
        exclude = pr.fleet_scope_args.format_cluster_ref("gamma", "us-central1", "far") if declared else None
        pr.declared_scope.set(",".join(SplitFleet.PROJECTS), None, exclude)
        doc = self.document()
        if not marked:
            del doc["excludedNamed"]
        doc["projects"].append({"project": "gamma", "at": self.AT, "complete": True, "clusters": [], "excluded": [["us-central1", "far"]]})
        return doc

    def test_an_unrun_project_holding_only_a_declared_exclusion_equals_the_sweep(self):
        """gamma's only cluster is far, which exclude.clusters drops and the
        run declares excluded: the sweep run with that exclusion drops far
        before reading anything, so it has no rows for gamma, and the merge
        takes gamma as empty and makes both claims."""
        doc = self.gamma_excluding_far(declared=True)
        sweep = self.sweep()
        with redirect_stderr(io.StringIO()):
            merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(doc))
        self.assertEqual(by_target(merged), by_target(sweep))
        self.assertEqual(undated(merged), undated(sweep))
        self.assertIn("fleet-spread", {c["check"] for c in by_target(merged)["alpha/us-central1/lag"]["candidates"]})
        self.assertNotIn("fleet-spread", json.dumps([e.get("checks_unevaluated", []) for e in merged["clusters"]]))

    def test_an_unrun_project_holding_an_undeclared_or_unmarked_exclusion_refuses(self):
        """The same gamma when the run doesn't declare far excluded (a sweep
        of that scope would judge far), or when the set lacks excludedNamed
        (its exclusions may be lost): gamma may hold clusters the merge never
        saw, so no claim."""
        for name, kwargs in {"undeclared": {"declared": False}, "unmarked": {"declared": True, "marked": False}}.items():
            with self.subTest(case=name):
                doc = self.gamma_excluding_far(**kwargs)
                with redirect_stderr(io.StringIO()):
                    merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(doc))
                self.assert_unjudged(merged, pr.CLUSTER_SET_REASON_PROJECT_NOT_RUN.format(project="gamma"))

    def test_a_set_listing_an_unrun_project_that_may_hold_clusters_refuses(self):
        """gamma left out of the run but incomplete, on notCarried, listed
        with a cluster, or listed empty with an `at` past the clock-skew
        allowance: it may hold clusters the merge never saw, so no claim."""
        cases = {
            "incomplete": {"project": "gamma", "at": self.AT, "complete": False, "clusters": []},
            "clusters": {"project": "gamma", "at": self.AT, "complete": True, "clusters": [["us-central1", "far"]]},
            "future": {"project": "gamma", "at": "2999-01-01T00:00:00Z", "complete": True, "clusters": []},
            "notCarried": None,
        }
        for name, entry in cases.items():
            with self.subTest(case=name):
                doc = self.document()
                if entry is None:
                    doc["notCarried"] = ["gamma"]
                else:
                    doc["projects"].append(entry)
                with redirect_stderr(io.StringIO()):
                    merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(doc))
                self.assert_unjudged(merged, pr.CLUSTER_SET_REASON_PROJECT_NOT_RUN.format(project="gamma"))

    def test_a_reconciling_laggard_is_left_out_of_the_spread_as_in_the_sweep(self):
        """lag mid-upgrade (RECONCILING): §3's suppression gate drops it from
        the 3.3 computation, so the sweep finds no spread. The merge carries
        each child's status back, so it finds none either and equals the
        sweep."""
        listings = SplitFleet.default_listings()
        listings["alpha"][0]["status"] = "RECONCILING"
        self.fleet = SplitFleet(listings)
        self.addCleanup(self.fleet.close)
        sweep = self.sweep()
        merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(self.document()))
        self.assertEqual(self.fleet.unmodelled, [])
        self.assertNotIn("fleet-spread", {c["check"] for c in by_target(sweep)["alpha/us-central1/lag"]["candidates"]})
        self.assertEqual(by_target(merged), by_target(sweep))
        self.assertEqual(manifest_delta.manifest_digest(merged), manifest_delta.manifest_digest(sweep))

    def test_a_confirmed_set_passes_audit_report_s_cross_check(self):
        merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(self.document()))
        draft = audit_report.draft_findings(merged, pr.AUDIT_ID)
        audit_report.cross_check_manifest(draft, merged)  # must not raise
        self.assertIn("fleet-spread", {f["check"] for f in draft["findings"]})

    def injected_results(self):
        """The fleet's results with edge's child carrying a 3.3 finding of its
        own and quiet's carrying a 3.10 topic hint: output only the fleet
        passes write, which no child emits. Each record is otherwise good."""
        spread = next(c for c in by_target(self.sweep())["alpha/us-central1/lag"]["candidates"] if c["check"] == "fleet-spread")
        bodies = {t: self.fleet.record(t) for t in self.fleet.targets()}
        bodies["beta/us-central1/edge"]["entry"]["candidates"].append(dict(spread, object="Cluster/edge"))
        [note] = [c for c in bodies["alpha/us-east1/quiet"]["entry"]["candidates"] if c["check"] == "no-notifications"]
        note["excerpt"] += TOPIC_HINT_MARK + "projects/elsewhere/topics/injected"
        return [(t, f"Done.\n{pr.seal_record(body)}\n") for t, body in bodies.items()]

    def test_a_child_s_own_fleet_pass_output_is_dropped_under_a_set(self):
        """A covering set: the merge's 3.3 finding and 3.10 hint are the
        sweep's alone, so the merge still equals the sweep."""
        sweep = self.sweep()
        merged = pr.merge_records(self.injected_results(), cluster_set=self.loaded(self.document()))
        got = by_target(merged)
        self.assertEqual(
            [c for e in merged["clusters"] for c in e.get("candidates", []) if c["check"] == "fleet-spread"],
            [c for e in sweep["clusters"] for c in e.get("candidates", []) if c["check"] == "fleet-spread"],
        )
        self.assertNotIn("injected", json.dumps(merged))
        self.assertEqual(by_target(merged), by_target(sweep))
        self.assertEqual(manifest_delta.manifest_digest(merged), manifest_delta.manifest_digest(sweep))
        self.assertIn("fleet-spread", {c["check"] for c in got["alpha/us-central1/lag"]["candidates"]})

    def test_a_child_s_own_fleet_pass_output_is_dropped_without_a_set(self):
        """No covering set: 3.3 unevaluated and no hint, as before."""
        merged = pr.merge_records(self.injected_results(), cluster_set=None)
        self.assert_unjudged(merged, cluster_set.REASON_NO_SET)
        self.assertNotIn("injected", json.dumps(merged))

    def test_each_refusal_leaves_3_3_unevaluated_with_its_reason(self):
        def changed(edit):
            doc = self.document()
            edit(doc)
            return self.loaded(doc)

        def unknown(doc):
            doc["unknown"] = True

        def beta_not_carried(doc):
            doc["projects"] = doc["projects"][:1]
            doc["notCarried"] = ["beta"]

        def beta_absent(doc):
            doc["projects"] = doc["projects"][:1]

        def beta_incomplete(doc):
            doc["projects"][1]["complete"] = False

        def alpha_lists_another(doc):
            doc["projects"][0]["clusters"].append(["us-west1", "gone"])

        cases = {
            "no set": (None, cluster_set.REASON_NO_SET),
            "an unknown set": (changed(unknown), cluster_set.REASON_NO_SET),
            "a project not carried": (changed(beta_not_carried), f"beta: {cluster_set.REASON_NOT_CARRIED}"),
            "a project not listed": (changed(beta_absent), f"beta: {cluster_set.REASON_NOT_LISTED}"),
            "an incomplete project": (changed(beta_incomplete), f"beta: {cluster_set.REASON_INCOMPLETE}"),
            "a listed cluster never delegated": (changed(alpha_lists_another), f"alpha: {cluster_set.REASON_NOT_DELEGATED} (1 of 3 missing)"),
        }
        results = self.fleet.results()
        for name, (cs, reason) in cases.items():
            with self.subTest(case=name):
                self.assert_unjudged(pr.merge_records(results, cluster_set=cs), reason)

    def test_a_listed_cluster_whose_record_failed_refuses(self):
        """edge was delegated, but its child returned no record: a gate-failed
        row is no evidence, so beta isn't covered."""
        results = [(t, "" if t == "beta/us-central1/edge" else text) for t, text in self.fleet.results()]
        merged = pr.merge_records(results, cluster_set=self.loaded(self.document()))
        self.assertEqual(by_target(merged)["beta/us-central1/edge"]["outcome"], pr.OUTCOME_GATE_FAILED)
        self.assert_unjudged(merged, f"beta: {cluster_set.REASON_NOT_DELEGATED} (1 of 2 missing)")

    def test_a_set_listed_after_the_run_started_is_stale(self):
        """An `at` past the run's start (plus the clock-skew allowance) reads
        as stale: the run's start is the merge's `now`."""
        doc = self.document()
        doc["projects"][0]["at"] = "2026-01-15T01:00:00Z"
        merged = pr.merge_records(self.fleet.results(), run_start=NOW, cluster_set=self.loaded(doc))
        self.assert_unjudged(merged, f"alpha: {cluster_set.REASON_STALE}")
        # The same set at the same instant as the run's start is fresh.
        judged = pr.merge_records(self.fleet.results(), run_start=NOW, cluster_set=self.loaded(self.document()))
        self.assertIn("fleet-spread", {c["check"] for c in by_target(judged)["alpha/us-central1/lag"]["candidates"]})

    def test_the_run_s_projects_are_the_declared_scope(self):
        """A declared project the records never name still has to be covered:
        with gamma declared and listed complete with a cluster nobody
        delegated, the merge can't claim the fleet."""
        pr.declared_scope.set("alpha,beta,gamma", None)
        doc = self.document()
        doc["projects"].append({"project": "gamma", "at": self.AT, "complete": True, "clusters": [["us-central1", "far"]]})
        merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(doc))
        self.assert_unjudged(merged, f"gamma: {cluster_set.REASON_NOT_DELEGATED} (1 of 1 missing)")

    def test_with_no_declared_scope_the_run_s_projects_are_the_records(self):
        pr.declared_scope.set(None, None)
        merged = pr.merge_records(self.fleet.results(), cluster_set=self.loaded(self.document()))
        self.assertIn("fleet-spread", {c["check"] for c in by_target(merged)["alpha/us-central1/lag"]["candidates"]})
        self.assertNotIn('"_', json.dumps(merged))

    def test_a_project_override_judges_its_own_project(self):
        """--project alpha: the run is alpha, so alpha's set alone decides,
        as the sweep with --project judges the spread over alpha alone."""
        pr.declared_scope.set(None, None)
        sweep = self.fleet.sweep("alpha")
        sweep[pr.kcc_health.READ_STAMP_FIELD] = False
        doc = self.document()
        doc["projects"] = doc["projects"][:1]
        with redirect_stderr(io.StringIO()):
            merged = pr.merge_records(self.fleet.results(), project="alpha", cluster_set=self.loaded(doc))
        self.assertEqual(by_target(merged), by_target(sweep))

    def main_merge(self, *extra, environ):
        paths = []
        for target, text in self.fleet.results():
            path = Path(self.scratch.name) / f"{target.replace('/', '_')}.txt"
            path.write_text(text, encoding="utf-8")
            paths.append(f"{target}={path}")
        out = io.StringIO()
        # The merge reads no fleet, so every reading path raises.
        refuse = AssertionError("the merge read the fleet")
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, environ))
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(io.StringIO()))
            for name in ("default_run", "collect_fleet", "cluster_record"):
                stack.enter_context(mock.patch.object(pr, name, side_effect=refuse))
            rc = pr.main(["--scope-projects", "alpha,beta", "--merge-records", *paths, *extra])
        self.assertEqual(rc, 0)
        return json.loads(out.getvalue())

    def test_main_reads_the_set_the_worker_wrote(self):
        path = self.write(self.document())
        merged = self.main_merge("--cluster-set", path, environ={cluster_set.ENV_VAR: path})
        self.assertIn("fleet-spread", {c["check"] for c in by_target(merged)["alpha/us-central1/lag"]["candidates"]})
        self.assertIn(SplitFleet.TOPIC, json.dumps(merged))
        self.assertNotIn('"_', json.dumps(merged))

    def test_main_ignores_a_set_that_is_not_the_worker_s_file(self):
        path = self.write(self.document())
        other = self.write(self.document())
        cases = {
            "another file named by the variable": (path, {cluster_set.ENV_VAR: other}),
            "the variable unset": (path, {cluster_set.ENV_VAR: ""}),
            "a relative path": (os.path.relpath(path), {cluster_set.ENV_VAR: os.path.relpath(path)}),
        }
        for name, (given, environ) in cases.items():
            with self.subTest(case=name):
                self.assert_unjudged(self.main_merge("--cluster-set", given, environ=environ), cluster_set.REASON_NO_SET)
        self.assert_unjudged(self.main_merge(environ={cluster_set.ENV_VAR: path}), cluster_set.REASON_NO_SET)

    def test_the_cluster_set_goes_with_the_merge_alone(self):
        for argv in (
            ["--cluster-set", "/tmp/set.json"],
            ["--delegation-order", "alpha/us-central1/lag", "--cluster-set", "/tmp/set.json"],
            ["--cluster-record", "--project", "alpha", "--location", "l", "--cluster", "c", "--cluster-set", "/tmp/set.json"],
        ):
            # Refused before any read: a mode that got past the refusal would
            # sweep or read a cluster, so every reading path raises instead.
            refuse = AssertionError("the run read the fleet")
            with self.subTest(argv=argv), contextlib.ExitStack() as stack:
                stack.enter_context(redirect_stderr(io.StringIO()))
                for name in ("default_run", "collect_fleet", "cluster_record"):
                    stack.enter_context(mock.patch.object(pr, name, side_effect=refuse))
                with self.assertRaises(SystemExit) as raised:
                    pr.main(argv)
                self.assertEqual(raised.exception.code, 2)


class VerbatimResultMergeTest(SplitCase):
    """The canary's children run on a worker that returns the record
    verbatim (a2a/worker-adapter/verbatimresult.go: the record, the worker's
    note, then the model's reply with its copy of the record replaced). The
    merge reads that framing as it reads a model reply carrying the line."""

    def test_the_merge_reads_a_verbatim_framed_result(self):
        go = (Path(__file__).resolve().parents[5] / "a2a/worker-adapter/verbatimresult.go").read_text()
        consts = {n: re.search(n + r'\s*=\s*"([^"]+)"', go).group(1) for n in ("verbatimNote", "verbatimDropped")}
        target = "alpha/us-central1/lag"
        record = pr.seal_record(self.fleet.record(target))
        framed = record + "\n\n" + consts["verbatimNote"] + "\n\nDone.\n" + consts["verbatimDropped"]
        plain = by_target(pr.merge_records([(target, f"Done.\n{record}\n")]))[target]
        merged = by_target(pr.merge_records([(target, framed)]))[target]
        self.assertEqual(merged["outcome"], pr.OUTCOME_COLLECTED, merged)
        self.assertEqual(merged, plain)


class DelegationOrderTest(SplitCase):
    """`--delegation-order`: the parent delegates least recently served first,
    so a deadline cut or a refused round falls on the most recently served."""

    def stamps(self, project, stamps):
        path = self.last_run_path(project)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stamps), encoding="utf-8")

    def test_a_never_served_cluster_goes_first_then_the_oldest(self):
        self.stamps("alpha", {"us-central1/lag": "2026-12-01T00:00:00Z", "us-east1/quiet": "2026-12-03T00:00:00Z"})
        self.stamps("beta", {"us-central1/edge": "2026-12-02T00:00:00Z"})
        self.assertEqual(
            pr.delegation_order(self.fleet.targets()),
            ["beta/us-central1/fresh", "alpha/us-central1/lag", "beta/us-central1/edge", "alpha/us-east1/quiet"],
        )

    def test_within_one_stamp_the_less_recently_served_project_goes_first(self):
        same = "2026-12-01T00:00:00Z"
        self.stamps("alpha", {"us-central1/lag": same, "us-east1/quiet": "2026-12-10T00:00:00Z"})
        self.stamps("beta", {"us-central1/edge": same, "us-central1/fresh": "2026-12-05T00:00:00Z"})
        order = pr.delegation_order(self.fleet.targets())
        self.assertLess(order.index("beta/us-central1/edge"), order.index("alpha/us-central1/lag"))
        self.assertEqual(order, ["beta/us-central1/edge", "alpha/us-central1/lag", "beta/us-central1/fresh", "alpha/us-east1/quiet"])

    def test_a_fleet_never_served_goes_in_name_order_whatever_the_argv_order(self):
        targets = self.fleet.targets()
        self.assertEqual(pr.delegation_order(list(reversed(targets))), sorted(targets, key=lambda t: t.split("/")))
        # An unreadable file reads as never served, as the sweep reads it.
        self.last_run_path("alpha").parent.mkdir(parents=True)
        self.last_run_path("alpha").write_text("{not json", encoding="utf-8")
        self.stamps("beta", {"us-central1/edge": "2026-12-02T00:00:00Z", "us-central1/fresh": "2026-12-02T00:00:00Z"})
        self.assertEqual(pr.delegation_order(targets)[:2], ["alpha/us-central1/lag", "alpha/us-east1/quiet"])

    def test_the_command_prints_the_order_one_target_a_line(self):
        self.stamps("alpha", {"us-central1/lag": "2026-12-01T00:00:00Z"})
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = pr.main(["--delegation-order", "alpha/us-central1/lag", "beta/us-central1/edge"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "beta/us-central1/edge\nalpha/us-central1/lag\n")

    def test_the_modes_go_alone(self):
        for argv in (
            ["--delegation-order", "alpha/us-central1/lag", "--project", "alpha"],
            ["--delegation-order", "not-a-target"],
            ["--delegation-order", "alpha/us-central1/lag", "--merge-records", "alpha/us-central1/lag=f"],
            ["--delegation-order", "alpha/us-central1/lag", "--cluster-record", "--project", "alpha", "--location", "l", "--cluster", "c"],
            ["--cluster-record", "--merge-records", "a/b/c=f", "--project", "alpha", "--location", "l", "--cluster", "c"],
            ["--merge-records", "not-a-target=f"],
            ["--merge-records", "alpha/us-central1/lag"],
            ["--merge-records", "alpha/us-central1/lag=f", "--config-connector"],
            ["--delegation-order", "alpha/us-central1/lag", "--config-connector"],
            ["--run-start", "2026-12-18T00:00:00Z"],
            ["--merge-records", "alpha/us-central1/lag=f", "--run-start", "yesterday"],
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                pr.main(argv)
            self.assertEqual(raised.exception.code, 2)


def started_result(target, *, started=True):
    """A child's result for `target` from a hand-built record (`record_body`)."""
    return target, f"Done.\n{pr.seal_record(record_body(target, reporter_started=started))}\n"


class MergeWriteBackTest(SplitCase):
    """The merge's write-back: run_start plus each cluster's place in the
    delegation order, for each cluster whose child started a reporter run."""

    RUN_START = datetime(2026, 12, 18, 9, 0, 0, tzinfo=timezone.utc)
    TARGETS = ["alpha/us-central1/a", "alpha/us-central1/b", "beta/us-east1/c", "beta/us-east1/d"]

    def stamps(self, project, stamps):
        path = self.last_run_path(project)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stamps), encoding="utf-8")

    def read(self, project):
        path = self.last_run_path(project)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def at(self, seconds):
        return (self.RUN_START + timedelta(seconds=seconds)).strftime(pr.LAST_RUN_STAMP_FORMAT)

    def test_each_started_cluster_is_stamped_run_start_plus_its_rank(self):
        self.stamps("alpha", {"us-central1/a": "2026-12-01T00:00:00Z", "us-central1/b": "2026-12-03T00:00:00Z"})
        self.stamps("beta", {"us-east1/c": "2026-12-02T00:00:00Z"})
        # Delegation order: d (never served), a, c, b.
        self.assertEqual(pr.delegation_order(self.TARGETS), ["beta/us-east1/d", "alpha/us-central1/a", "beta/us-east1/c", "alpha/us-central1/b"])
        pr.merge_records([started_result(t) for t in self.TARGETS], run_start=self.RUN_START)
        self.assertEqual(self.read("alpha"), {"us-central1/a": self.at(1), "us-central1/b": self.at(3)})
        self.assertEqual(self.read("beta"), {"us-east1/c": self.at(2), "us-east1/d": self.at(0)})
        # The sweep's format, so next run's order and the carry read it as before.
        datetime.strptime(self.read("beta")["us-east1/d"], pr.LAST_RUN_STAMP_FORMAT)

    def test_only_a_returned_child_that_started_its_reporter_is_stamped(self):
        before = {"us-central1/a": "2026-12-01T00:00:00Z", "us-central1/b": "2026-12-03T00:00:00Z"}
        self.stamps("alpha", before)
        self.stamps("beta", {"us-east1/c": "2026-12-02T00:00:00Z", "us-east1/d": "2026-12-04T00:00:00Z"})
        results = [
            started_result("alpha/us-central1/a", started=False),  # no reporter run
            ("alpha/us-central1/b", "the child was refused"),  # no record
            started_result("beta/us-east1/c"),
            ("beta/us-east1/d", started_result("beta/us-east1/d")[1].replace('"reporter_started":true', '"reporter_started":false')),  # changed: refused
        ]
        order = pr.delegation_order([t for t, _ in results])
        merged = by_target(pr.merge_records(results, run_start=self.RUN_START))
        self.assertEqual(merged["beta/us-east1/d"]["outcome"], "gate-failed")
        self.assertEqual(self.read("alpha"), before)
        self.assertEqual(self.read("beta"), {"us-east1/c": self.at(order.index("beta/us-east1/c")), "us-east1/d": "2026-12-04T00:00:00Z"})

    def test_a_shuffled_argv_gives_the_same_stamps(self):
        import random

        seen = []
        for seed in range(4):
            for project in ("alpha", "beta"):
                path = self.last_run_path(project)
                if path.exists():
                    path.unlink()
            self.stamps("alpha", {"us-central1/a": "2026-12-01T00:00:00Z"})
            results = [started_result(t) for t in self.TARGETS]
            random.Random(seed).shuffle(results)
            pr.merge_records(results, run_start=self.RUN_START)
            seen.append((self.read("alpha"), self.read("beta")))
        self.assertEqual(len({json.dumps(s, sort_keys=True) for s in seen}), 1, seen)
        self.assertEqual(sorted([*seen[0][0].values(), *seen[0][1].values()]), [self.at(i) for i in range(4)])

    def test_a_project_not_in_this_run_is_untouched(self):
        gamma = self.last_run_path("gamma")
        gamma.parent.mkdir(parents=True)
        # Bytes no writer of this collector would produce, so any rewrite shows.
        seeded = b'{ "europe-west1/g" : "2026-11-01T00:00:00Z" }\n'
        gamma.write_bytes(seeded)
        pr.merge_records([started_result(t) for t in self.TARGETS], run_start=self.RUN_START)
        self.assertEqual(gamma.read_bytes(), seeded)

    def test_a_record_outside_the_run_s_projects_is_not_stamped(self):
        with redirect_stderr(io.StringIO()):
            pr.merge_records([started_result(t) for t in self.TARGETS], project="alpha", run_start=self.RUN_START)
        self.assertIsNone(self.read("beta"))
        self.assertEqual(set(self.read("alpha")), {"us-central1/a", "us-central1/b"})
        pr.declared_scope.set("beta", None)
        with redirect_stderr(io.StringIO()):
            pr.merge_records([started_result(t) for t in self.TARGETS], run_start=self.RUN_START)
        self.assertEqual(set(self.read("beta")), {"us-east1/c", "us-east1/d"})

    def test_a_refused_override_writes_no_stamp(self):
        pr.declared_scope.set("alpha,beta", None)
        manifest = pr.merge_records([started_result(t) for t in self.TARGETS], project="gamma", run_start=self.RUN_START)
        self.assertIn("error", manifest)
        self.assertIsNone(self.read("alpha"))
        self.assertIsNone(self.read("beta"))
        self.assertFalse((Path(self.scratch.name) / pr.READINESS_STATE_SUBDIR).exists())

    def test_a_project_with_no_started_cluster_is_not_written(self):
        pr.merge_records([started_result("alpha/us-central1/a", started=False)], run_start=self.RUN_START)
        self.assertIsNone(self.read("alpha"))

    def test_run_start_defaults_to_the_merge_s_own_start(self):
        before = datetime.now(timezone.utc).replace(microsecond=0)
        pr.merge_records([started_result("alpha/us-central1/a")])
        stamp = datetime.strptime(self.read("alpha")["us-central1/a"], pr.LAST_RUN_STAMP_FORMAT).replace(tzinfo=timezone.utc)
        self.assertGreaterEqual(stamp, before)
        self.assertLessEqual(stamp, datetime.now(timezone.utc) + timedelta(seconds=1))

    def test_the_merge_command_prints_the_manifest_and_stamps_from_run_start(self):
        paths = []
        for target, text in (started_result(t) for t in self.TARGETS[:2]):
            path = Path(self.scratch.name) / f"{target.replace('/', '_')}.txt"
            path.write_text(text, encoding="utf-8")
            paths.append(f"{target}={path}")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = pr.main(["--merge-records", *paths, "--run-start", "2026-12-18T09:00:00Z", "--scope-projects", "alpha"])
        self.assertEqual(rc, 0)
        manifest = json.loads(out.getvalue())
        self.assertEqual([e["name"] for e in manifest["clusters"]], self.TARGETS[:2])
        self.assertEqual(self.read("alpha"), {"us-central1/a": self.at(0), "us-central1/b": self.at(1)})


class MergeSizeTest(SplitCase):
    """The size budget: what the fixture's records weigh, and a record cut to
    fit still merging to the sweep's digest."""

    def test_the_largest_fixture_record_is_well_under_the_cap(self):
        self.fleet.listings["alpha"].append(cluster("gone", "us-central1", status="ERROR"))
        sizes = {target: len(pr.seal_record(self.fleet.record(target))) for target in self.fleet.targets()}
        self.assertLess(max(sizes.values()), pr.RECORD_MAX_CHARS // 4, sizes)

    def test_a_record_cut_to_fit_still_merges_to_the_sweep_s_digest(self):
        """excerpts_dropped: the candidates' excerpt text goes first, which
        manifest_delta does not digest, and the merge restores nothing."""
        pr.declared_scope.set(",".join(SplitFleet.PROJECTS), None)
        sweep = self.fleet.sweep()
        sweep[pr.kcc_health.READ_STAMP_FIELD] = False
        lag = "alpha/us-central1/lag"
        full, _ = self.child_main(lag)
        cut, rc = self.child_main(lag, cap=len(full.strip()) - 1)
        self.assertEqual(rc, 0)
        [text] = pr.record_lines(cut)
        self.assertIs(json.loads(text)["excerpts_dropped"], True)
        # The child's own main set its (absent) scope flags; the parent's are the sweep's.
        pr.declared_scope.set(",".join(SplitFleet.PROJECTS), None)
        results = [(t, cut if t == lag else r) for t, r in self.fleet.results()]
        with mock.patch.object(pr, "RECORD_MAX_CHARS", len(full.strip()) - 1):
            merged = pr.merge_records(results)
        # The digest, not the rows: the cut child ran without the scope flags,
        # so its recorded reporter command differs, which the digest ignores.
        self.assertEqual(
            manifest_delta.manifest_digest(without_fleet_claims(merged)),
            manifest_delta.manifest_digest(without_fleet_claims(sweep)),
        )
        got, want = without_fleet_claims(merged), without_fleet_claims(sweep)
        got, want = by_target(got)[lag], by_target(want)[lag]
        self.assertEqual(got["outcome"], "collected")
        self.assertEqual(
            [{k: v for k, v in c.items() if k != "excerpt"} for c in got["candidates"]],
            [{k: v for k, v in c.items() if k != "excerpt"} for c in want["candidates"]],
        )
        self.assertEqual({c["check"] for c in got["candidates"] if c["excerpt"]}, set())


class ServedOrderCarryTest(SplitCase):
    """The served order across two scheduled runs on profile work, through the
    real carry (`audit_report._save_carry` / `_restore_carry`, #7466): run 2's
    carry holds run 2's stamps for the clusters run 2 served, and run 1's for
    the one whose run-2 child did not return."""

    A, B, C = "alpha/us-central1/a", "alpha/us-central1/b", "beta/us-east1/c"

    def setUp(self):
        super().setUp()
        import report_status
        import test_run_carry

        self.store = test_run_carry.FakeStore()
        self.task = "task-run1"
        for patcher in (
            mock.patch.object(audit_report, "SCRATCH_DIR", self.scratch.name),
            mock.patch.object(audit_report, "log", lambda *a, **k: None),
            mock.patch.object(audit_report, "_report_store_client", lambda: self.store),
            mock.patch.object(audit_report, "shadow_store_repo", lambda audit_id: "acme/fleet"),
            mock.patch.object(report_status, "task_id_from_credential", lambda: self.task),
            mock.patch.object(report_status, "task_trigger_stream", lambda: pr.AUDIT_ID),
            mock.patch.object(report_status, "current_run_record", self.current_record),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.run1_start, self.run2_start = now - timedelta(days=7), now - timedelta(hours=1)

    def current_record(self, store, prefix, stream, repo):
        """The stream's current state record: the last one written."""
        if not self.store.writes:
            return None
        key = self.store.writes[-1]
        return key[2], self.store.records[key]

    @staticmethod
    def stamp(start, rank):
        return (start + timedelta(seconds=rank)).strftime(pr.LAST_RUN_STAMP_FORMAT)

    def published(self):
        return {"status": "ok", audit_report.RUN_SCHEDULED_KEY: True, "finished_at": "2026-12-18T11:59:00Z"}

    def saved_last_run(self):
        import report_status

        return json.loads(self.store.records[self.store.writes[-1]])["carry"][report_status.CARRY_READINESS_LAST_RUN]

    def new_task(self, task):
        """The next task: a fresh scratch, as a profile worker empties it."""
        for path in sorted(Path(self.scratch.name).rglob("*"), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        self.task = task

    def run1(self):
        audit_report._restore_carry(pr.AUDIT_ID)
        order = pr.delegation_order([self.C, self.B, self.A])
        self.assertEqual(order, [self.A, self.B, self.C])
        # a's child never returned: no record for it.
        pr.merge_records([(self.A, ""), started_result(self.B), started_result(self.C)], run_start=self.run1_start)
        audit_report._save_carry(pr.AUDIT_ID, self.published())
        self.assertEqual(self.saved_last_run(), {
            "alpha": {"us-central1/b": self.stamp(self.run1_start, 1)},
            "beta": {"us-east1/c": self.stamp(self.run1_start, 2)},
        })

    def test_run_2_s_carry_holds_run_2_s_stamps_and_run_1_s_for_an_unreturned_child(self):
        self.run1()
        self.new_task("task-run2")
        audit_report._restore_carry(pr.AUDIT_ID)
        # Run 2 delegates from run 1's stamps: a (never served) first, then b, then c.
        order = pr.delegation_order([self.C, self.A, self.B])
        self.assertEqual(order, [self.A, self.B, self.C])
        # c's child does not return this time.
        pr.merge_records([started_result(self.A), started_result(self.B), (self.C, "")], run_start=self.run2_start)
        audit_report._save_carry(pr.AUDIT_ID, self.published())
        self.assertEqual(self.saved_last_run(), {
            "alpha": {"us-central1/a": self.stamp(self.run2_start, 0), "us-central1/b": self.stamp(self.run2_start, 1)},
            "beta": {"us-east1/c": self.stamp(self.run1_start, 2)},
        })
        # And run 3 would start with c, the one run 2 did not serve.
        self.new_task("task-run3")
        audit_report._restore_carry(pr.AUDIT_ID)
        self.assertEqual(pr.delegation_order([self.A, self.B, self.C]), [self.C, self.A, self.B])

    def test_a_run_whose_merge_never_ran_leaves_run_1_s_stamps(self):
        self.run1()
        self.new_task("task-run2")
        audit_report._restore_carry(pr.AUDIT_ID)
        pr.delegation_order([self.A, self.B, self.C])
        audit_report._save_carry(pr.AUDIT_ID, self.published())
        self.assertEqual(self.store.writes[-1][2], "task-run2")
        self.assertEqual(self.saved_last_run(), {
            "alpha": {"us-central1/b": self.stamp(self.run1_start, 1)},
            "beta": {"us-east1/c": self.stamp(self.run1_start, 2)},
        })

if __name__ == "__main__":
    unittest.main()
