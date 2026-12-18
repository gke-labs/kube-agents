"""seeded-b's pin is chosen against the REGULAR channel's own version list, and
never asks GKE for an upgrade it refuses.

`bench/tf/fleet/seeded_b_pin.py` is the program behind the stack's `external`
data source. These tests pin what it decides: the lagging version is the
newest previous-minor patch REGULAR itself offers, not the newest across every
channel (the all-channel list put seeded-b on a RAPID patch, and GKE refuses a
minor bump from a patch the enrolled channel does not carry, #3025); a cluster
in the lag minor keeps its running patch, listed or not, so REGULAR moving past
it is a state the fleet holds, unless no route offers that patch, when it steps
to a newer off-REGULAR patch another route offers; a cluster below the lag minor takes the
next minor, stepped first to a newer REGULAR patch of its own minor when its
running one is off-channel, which is the one upgrade GKE allows it; a read that
fails is the data source failing, never a create. A create and the bump into
the lag minor prefer a patch of that minor that validMasterVersions lists and
REGULAR does not, within REGULAR's newest patch of that minor, so seeded-b lands
where the version-offered-off-channel role expects it; a bump into a lower minor
takes REGULAR's newest patch of it.
"""

import importlib.util
import io
import json
import pathlib
import re
import subprocess
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_FLEET_DIR = _REPO_ROOT / "bench" / "tf" / "fleet"
_MODULE_PATH = _FLEET_DIR / "seeded_b_pin.py"

_spec = importlib.util.spec_from_file_location("seeded_b_pin", _MODULE_PATH)
pin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pin)

PROJECT = "kube-agents-evals-7"
ZONE = "us-central1-a"
CLUSTER = "seeded-b"

# Trimmed from `gcloud container get-server-config --zone us-central1-a` on
# 2026-10-14: REGULAR's default had rolled to 1.36, its newest 1.34 and 1.35
# patches trail RAPID's, and the all-channel list leads with RAPID's.
REGULAR_DEFAULT = "1.36.4-gke.1391002"
REGULAR_VALID = [
    "1.36.4-gke.1495002",
    "1.36.4-gke.1391002",
    "1.35.8-gke.1626001",
    "1.35.8-gke.1439001",
    "1.34.11-gke.1209000",
    "1.34.11-gke.1102000",
]
RAPID_VALID = ["1.37.1-gke.1552000", "1.36.4-gke.2046002", "1.35.8-gke.1919000", "1.35.8-gke.1796000", "1.34.12-gke.1153000", "1.34.12-gke.1011000"]
ALL_CHANNEL_VALID = sorted(set(REGULAR_VALID) | set(RAPID_VALID), reverse=True)
RUNNING_RAPID = "1.34.12-gke.1011000"

# Trimmed from `gcloud container get-server-config --zone us-central1-a` on
# 2026-12-14: seeded-b's 1.35.8-gke.1975000 had left every route there, STABLE
# and validMasterVersions still offered 1.35.9-gke.1673001, which REGULAR did
# not, and RAPID's 1.35 patches were newer than every REGULAR 1.35 patch.
WITHDRAWN_RUNNING = "1.35.8-gke.1975000"
WITHDRAWN_REGULAR_DEFAULT = "1.36.6-gke.1146000"
WITHDRAWN_REGULAR_VALID = ["1.36.6-gke.1146000", "1.35.10-gke.1204000", "1.35.10-gke.1122000"]
WITHDRAWN_RAPID_VALID = ["1.37.3-gke.1094000", "1.35.11-gke.1143000", "1.35.11-gke.1059000"]
WITHDRAWN_STABLE_VALID = ["1.35.9-gke.1673001"]
WITHDRAWN_MASTER_VALID = [
    "1.35.11-gke.1143000",
    "1.35.11-gke.1059000",
    "1.35.10-gke.1204000",
    "1.35.10-gke.1122000",
    "1.35.9-gke.1673001",
    "1.35.8-gke.1796003",
]
WITHDRAWN_OFFERED_ELSEWHERE = WITHDRAWN_MASTER_VALID + WITHDRAWN_RAPID_VALID + WITHDRAWN_STABLE_VALID
OFFERED_ONLY_ELSEWHERE = "1.35.9-gke.1673001"


def _withdrawn_server_config():
    return {
        "channels": [
            {"channel": "RAPID", "defaultVersion": "1.37.3-gke.1094000", "validVersions": WITHDRAWN_RAPID_VALID},
            {"channel": "REGULAR", "defaultVersion": WITHDRAWN_REGULAR_DEFAULT, "validVersions": WITHDRAWN_REGULAR_VALID},
            {"channel": "STABLE", "defaultVersion": "1.35.9-gke.1673001", "validVersions": WITHDRAWN_STABLE_VALID},
        ],
        "validMasterVersions": WITHDRAWN_MASTER_VALID,
    }
RUNNING_REGULAR = "1.34.11-gke.1209000"


def _server_config(regular_valid=REGULAR_VALID, regular_default=REGULAR_DEFAULT):
    return {
        "channels": [
            {"channel": "RAPID", "defaultVersion": "1.36.4-gke.2046002", "validVersions": RAPID_VALID},
            {"channel": "REGULAR", "defaultVersion": regular_default, "validVersions": regular_valid},
            {"channel": "STABLE", "defaultVersion": "1.35.6-gke.1250001", "validVersions": ["1.35.6-gke.1250001"]},
        ],
        "defaultClusterVersion": regular_default,
        "validMasterVersions": ALL_CHANNEL_VALID,
    }


NOT_FOUND = "ERROR: (gcloud.container.clusters.describe) ResponseError: code=404, message=Not found: projects/%s/zones/%s/clusters/%s.\n" % (PROJECT, ZONE, CLUSTER)


class _Gcloud:
    """A stand-in for gcloud: one canned answer per subcommand, calls recorded."""

    def __init__(self, server_config=None, describe=None, describe_error=None, server_config_error=None):
        self.server_config = server_config if server_config is not None else _server_config()
        self.describe = describe
        self.describe_error = describe_error
        self.server_config_error = server_config_error
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        assert argv[0] == "gcloud", argv
        if "get-server-config" in argv:
            if self.server_config_error is not None:
                return subprocess.CompletedProcess(argv, 1, "", self.server_config_error)
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.server_config), "")
        assert "describe" in argv, argv
        if self.describe_error is not None:
            return subprocess.CompletedProcess(argv, 1, "", self.describe_error)
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.describe), "")


def _run(gcloud, query=None):
    stdout, stderr = io.StringIO(), io.StringIO()
    body = json.dumps(query if query is not None else {"project": PROJECT, "zone": ZONE, "cluster": CLUSTER})
    pin.gcloud_runner = gcloud
    try:
        code = pin.main(io.StringIO(body), stdout, stderr)
    finally:
        pin.gcloud_runner = subprocess.run
    return code, stdout.getvalue(), stderr.getvalue()


class ChooseTest(unittest.TestCase):
    def test_a_withdrawn_patch_steps_uncapped_when_regular_lists_none_of_its_minor(self):
        # REGULAR has dropped every 1.35 patch, so no REGULAR patch caps the
        # step: it takes the newest patch of the minor another route offers.
        chosen = pin.choose(
            WITHDRAWN_REGULAR_DEFAULT,
            [WITHDRAWN_REGULAR_DEFAULT],
            WITHDRAWN_RUNNING,
            WITHDRAWN_OFFERED_ELSEWHERE,
            WITHDRAWN_MASTER_VALID,
        )
        self.assertEqual(chosen["pin"], "1.35.11-gke.1143000")

    def test_the_lag_target_is_regulars_newest_previous_minor_patch(self):
        chosen = pin.choose(REGULAR_DEFAULT, REGULAR_VALID, None)
        self.assertEqual(chosen["lag_target"], "1.35.8-gke.1626001", "REGULAR's own 1.35, not RAPID's 1.35.8-gke.1919000 that leads the all-channel list")
        self.assertEqual(chosen["pin"], "1.35.8-gke.1626001")
        self.assertFalse(chosen["held"])

    def test_a_create_takes_the_lag_target(self):
        chosen = pin.choose(REGULAR_DEFAULT, REGULAR_VALID, None)
        self.assertEqual(chosen["running_master_version"], "")
        self.assertEqual(chosen["pin"], chosen["lag_target"])

    def test_a_running_patch_regular_does_not_carry_is_held(self):
        # The defect of #3025: seeded-b on RAPID's 1.34.12, REGULAR's 1.34 ends
        # at 1.34.11, so the minor bump to 1.35 would be refused. Hold.
        chosen = pin.choose(REGULAR_DEFAULT, REGULAR_VALID, RUNNING_RAPID)
        self.assertTrue(chosen["held"])
        self.assertEqual(chosen["pin"], RUNNING_RAPID)
        self.assertEqual(chosen["lag_target"], "1.35.8-gke.1626001", "the lag target is still computed and reported")

    def test_a_held_cluster_steps_to_a_newer_regular_patch_of_its_own_minor(self):
        # The one upgrade GKE allows an off-channel cluster: same minor. The
        # morning REGULAR ships a 1.34 patch above the running one, the pin
        # takes it; the apply after that does the minor bump from on-channel.
        valid = ["1.34.13-gke.1000000"] + REGULAR_VALID
        chosen = pin.choose(REGULAR_DEFAULT, valid, RUNNING_RAPID)
        self.assertTrue(chosen["held"])
        self.assertEqual(chosen["pin"], "1.34.13-gke.1000000")

    def test_a_held_cluster_does_not_step_to_an_older_regular_patch(self):
        chosen = pin.choose(REGULAR_DEFAULT, REGULAR_VALID, RUNNING_RAPID)
        self.assertEqual(chosen["pin"], RUNNING_RAPID, "1.34.11-gke.1209000 is below the running 1.34.12; a control plane cannot be downgraded")

    def test_a_running_patch_in_the_lag_minor_is_held_whatever_regular_adds(self):
        # In the lag minor the pin is the running version, listed or not: a
        # pin at REGULAR's newest patch would relist seeded-b on every apply
        # and the upgrades cases read it for a patch REGULAR has moved past.
        chosen = pin.choose(REGULAR_DEFAULT, REGULAR_VALID, "1.35.8-gke.1439001")
        self.assertFalse(chosen["held"])
        self.assertEqual(chosen["pin"], "1.35.8-gke.1439001", "REGULAR's newer 1.35.8-gke.1626001 is not asked for")
        self.assertEqual(chosen["lag_target"], "1.35.8-gke.1626001", "the lag target is still reported")

    def test_a_running_patch_in_the_lag_minor_that_regular_dropped_stays_put(self):
        # The state the upgrades cases read seeded-b for: REGULAR has moved
        # past the running patch. Stepping to a listed patch would relist it.
        chosen = pin.choose(REGULAR_DEFAULT, REGULAR_VALID, "1.35.8-gke.1300000")
        self.assertTrue(chosen["held"])
        self.assertEqual(chosen["pin"], "1.35.8-gke.1300000")

    def test_a_held_patch_in_the_lag_minor_does_not_step(self):
        # The same-minor step exists to make a minor bump possible from an
        # off-channel patch; with no bump due it would only relist the patch.
        chosen = pin.choose(REGULAR_DEFAULT, ["1.35.8-gke.1700000"] + REGULAR_VALID, "1.35.8-gke.1300000")
        self.assertTrue(chosen["held"])
        self.assertEqual(chosen["pin"], "1.35.8-gke.1300000")

    def test_a_running_patch_regular_carries_takes_the_minor_bump(self):
        chosen = pin.choose(REGULAR_DEFAULT, REGULAR_VALID, RUNNING_REGULAR)
        self.assertFalse(chosen["held"])
        self.assertEqual(chosen["pin"], "1.35.8-gke.1626001")

    def test_newest_is_decided_by_number_not_by_list_order(self):
        chosen = pin.choose(REGULAR_DEFAULT, list(reversed(REGULAR_VALID)), None)
        self.assertEqual(chosen["pin"], "1.35.8-gke.1626001")
        chosen = pin.choose("1.35.8-gke.1626001", ["1.34.11-gke.1102000", "1.34.11-gke.1209000"], None)
        self.assertEqual(chosen["pin"], "1.34.11-gke.1209000")
        self.assertGreater(pin.parse_version("1.34.11-gke.1209000"), pin.parse_version("1.34.9-gke.9999999"))

    def test_no_previous_minor_in_regular_is_an_empty_pin_only_on_a_create(self):
        chosen = pin.choose(REGULAR_DEFAULT, ["1.36.4-gke.1391002"], None)
        self.assertEqual(chosen["lag_target"], "")
        self.assertEqual(chosen["pin"], "", "the stack's precondition names the gap; the script does not guess")
        chosen = pin.choose(REGULAR_DEFAULT, ["1.36.4-gke.1391002"], RUNNING_RAPID)
        self.assertEqual(chosen["pin"], RUNNING_RAPID, "a held cluster keeps its version whatever REGULAR offers")
        chosen = pin.choose(REGULAR_DEFAULT, ["1.36.4-gke.1391002", RUNNING_REGULAR], RUNNING_REGULAR)
        self.assertFalse(chosen["held"])
        self.assertEqual(chosen["pin"], RUNNING_REGULAR, "an on-channel cluster with nothing legal to move to keeps its version; the project still applies")

    def test_a_cluster_two_minors_behind_the_target_moves_one_minor_per_apply(self):
        # A hold that outlived a REGULAR roll exits onto an on-channel 1.34
        # with the lag target at 1.36; GKE moves a control plane one minor per
        # upgrade, so the pin is REGULAR's newest 1.35, not the 1.36 target.
        default = "1.37.1-gke.1000000"
        valid = [default, "1.36.4-gke.1495002", "1.35.8-gke.1626001", "1.35.8-gke.1439001", "1.34.13-gke.1000000"]
        chosen = pin.choose(default, valid, "1.34.13-gke.1000000")
        self.assertFalse(chosen["held"])
        self.assertEqual(chosen["lag_target"], "1.36.4-gke.1495002")
        self.assertEqual(chosen["pin"], "1.35.8-gke.1626001")
        chosen = pin.choose(default, [default, "1.36.4-gke.1495002", "1.34.13-gke.1000000"], "1.34.13-gke.1000000")
        self.assertEqual(chosen["pin"], "1.34.13-gke.1000000", "no REGULAR 1.35 to step to: stay, rather than ask for a two-minor jump")
        chosen = pin.choose(default, valid, "1.35.8-gke.1439001")
        self.assertEqual(chosen["pin"], "1.36.4-gke.1495002", "one minor behind the target is the ordinary bump")

    def test_a_lag_minor_patch_no_route_offers_steps_to_one_another_route_offers(self):
        # The 2026-12-06 shape: no route offers the running patch, so the
        # audit grades it critical, correctly, and the offered-elsewhere case
        # fails a correct run. STABLE's 1.35.9 is the patch to move to: off
        # REGULAR, offered, above the running patch, and below REGULAR's 1.35.10.
        chosen = pin.choose(WITHDRAWN_REGULAR_DEFAULT, WITHDRAWN_REGULAR_VALID, WITHDRAWN_RUNNING, WITHDRAWN_OFFERED_ELSEWHERE)
        self.assertTrue(chosen["held"])
        self.assertEqual(chosen["pin"], OFFERED_ONLY_ELSEWHERE)

    def test_a_create_prefers_a_lag_minor_patch_only_another_route_offers(self):
        # Today's shape: a fresh seeded-b lands off REGULAR's roster and still
        # offered, so the version-offered-off-channel role holds on apply day.
        chosen = pin.choose(WITHDRAWN_REGULAR_DEFAULT, WITHDRAWN_REGULAR_VALID, None, WITHDRAWN_OFFERED_ELSEWHERE)
        self.assertEqual(chosen["lag_target"], "1.35.10-gke.1204000")
        self.assertEqual(chosen["pin"], OFFERED_ONLY_ELSEWHERE, "STABLE's 1.35.9, not RAPID's 1.35.11 that is ahead of REGULAR")
        self.assertFalse(chosen["held"])

    def test_a_create_with_no_such_patch_takes_the_lag_target(self):
        offered = [version for version in WITHDRAWN_OFFERED_ELSEWHERE if version in WITHDRAWN_REGULAR_VALID or pin.parse_version(version) > pin.parse_version("1.35.10-gke.1204000")]
        chosen = pin.choose(WITHDRAWN_REGULAR_DEFAULT, WITHDRAWN_REGULAR_VALID, None, offered)
        self.assertEqual(chosen["pin"], "1.35.10-gke.1204000")
        chosen = pin.choose(WITHDRAWN_REGULAR_DEFAULT, WITHDRAWN_REGULAR_VALID, None)
        self.assertEqual(chosen["pin"], "1.35.10-gke.1204000", "routes not read: REGULAR's choice")
        chosen = pin.choose(WITHDRAWN_REGULAR_DEFAULT, ["1.36.6-gke.1146000"], None, WITHDRAWN_OFFERED_ELSEWHERE)
        self.assertEqual(chosen["pin"], "", "no REGULAR patch of the lag minor: no ceiling, so the gap stays the stack's to name")

    def test_a_minor_bump_prefers_a_patch_only_another_route_offers(self):
        default = "1.37.3-gke.1094000"
        valid = [default, "1.36.6-gke.1146000", "1.36.5-gke.1000000", "1.35.10-gke.1204000"]
        offered = ["1.37.3-gke.1094000", "1.36.7-gke.1", "1.36.5-gke.1500000", "1.36.4-gke.1"]
        chosen = pin.choose(default, valid, "1.35.10-gke.1204000", offered)
        self.assertFalse(chosen["held"])
        self.assertEqual(chosen["pin"], "1.36.5-gke.1500000", "newest 1.36 off REGULAR within REGULAR's 1.36.6, not 1.36.7 ahead of it")

    def test_a_catch_up_bump_below_the_lag_minor_takes_regulars_newest(self):
        # 1.34 to 1.35 under a 1.37 default: 1.35 is not the lag minor, so an
        # off-REGULAR 1.35 would count as held there and cost an extra apply
        # back onto REGULAR's list before the bump to 1.36.
        default = "1.37.3-gke.1094000"
        valid = [default, "1.36.6-gke.1146000", "1.35.10-gke.1204000", "1.34.13-gke.1125000"]
        offered = ["1.35.9-gke.1673001", "1.36.5-gke.1500000"]
        chosen = pin.choose(default, valid, "1.34.13-gke.1125000", offered)
        self.assertEqual(chosen["pin"], "1.35.10-gke.1204000")

    def test_a_minor_bump_with_no_such_patch_takes_regulars_newest(self):
        default = "1.37.3-gke.1094000"
        valid = [default, "1.36.6-gke.1146000", "1.35.10-gke.1204000"]
        chosen = pin.choose(default, valid, "1.35.10-gke.1204000", ["1.36.7-gke.1", "1.36.6-gke.1146000", "1.35.11-gke.1"])
        self.assertEqual(chosen["pin"], "1.36.6-gke.1146000")
        chosen = pin.choose(default, [default, "1.35.10-gke.1204000"], "1.35.10-gke.1204000", ["1.36.4-gke.1"])
        self.assertEqual(chosen["pin"], "1.35.10-gke.1204000", "REGULAR lists no 1.36: stay, rather than an uncapped jump")

    def test_the_offered_step_never_picks_a_patch_ahead_of_regular(self):
        # RAPID's 1.35.11 is newer than every REGULAR 1.35 patch: agents read
        # it as current or ahead (version-laggard's not_ahead_of_channel).
        rapid_only = WITHDRAWN_RAPID_VALID
        chosen = pin.choose(WITHDRAWN_REGULAR_DEFAULT, WITHDRAWN_REGULAR_VALID, WITHDRAWN_RUNNING, rapid_only)
        self.assertEqual(chosen["pin"], WITHDRAWN_RUNNING)

    def test_the_offered_step_never_asks_for_a_downgrade(self):
        chosen = pin.choose(WITHDRAWN_REGULAR_DEFAULT, WITHDRAWN_REGULAR_VALID, WITHDRAWN_RUNNING, ["1.35.8-gke.1796003"])
        self.assertEqual(chosen["pin"], WITHDRAWN_RUNNING)

    def test_the_offered_step_never_picks_a_regular_patch(self):
        # A REGULAR patch would put seeded-b back on its channel's roster.
        chosen = pin.choose(WITHDRAWN_REGULAR_DEFAULT, WITHDRAWN_REGULAR_VALID, WITHDRAWN_RUNNING, WITHDRAWN_REGULAR_VALID)
        self.assertEqual(chosen["pin"], WITHDRAWN_RUNNING)

    def test_a_candidate_must_be_in_valid_master_versions(self):
        # Another channel lists a lag-minor patch validMasterVersions does not:
        # GKE may refuse it for a master, so no path picks it.
        master_valid = [version for version in WITHDRAWN_MASTER_VALID if version != OFFERED_ONLY_ELSEWHERE]
        chosen = pin.choose(WITHDRAWN_REGULAR_DEFAULT, WITHDRAWN_REGULAR_VALID, None, WITHDRAWN_OFFERED_ELSEWHERE, master_valid)
        self.assertEqual(chosen["pin"], "1.35.8-gke.1796003", "the create takes the next candidate validMasterVersions lists")
        chosen = pin.choose(WITHDRAWN_REGULAR_DEFAULT, WITHDRAWN_REGULAR_VALID, WITHDRAWN_RUNNING, WITHDRAWN_OFFERED_ELSEWHERE, master_valid)
        self.assertEqual(chosen["pin"], WITHDRAWN_RUNNING, "the step has no candidate above the running patch")
        default = "1.37.3-gke.1094000"
        valid = [default, "1.36.6-gke.1146000", "1.35.10-gke.1204000"]
        chosen = pin.choose(default, valid, "1.35.10-gke.1204000", ["1.36.5-gke.1500000"], ["1.36.6-gke.1146000"])
        self.assertEqual(chosen["pin"], "1.36.6-gke.1146000", "the bump takes REGULAR's newest")
        chosen = pin.choose(WITHDRAWN_REGULAR_DEFAULT, WITHDRAWN_REGULAR_VALID, None, WITHDRAWN_OFFERED_ELSEWHERE, WITHDRAWN_MASTER_VALID)
        self.assertEqual(chosen["pin"], OFFERED_ONLY_ELSEWHERE)

    def test_a_lag_minor_patch_another_route_still_offers_stays_put(self):
        chosen = pin.choose(WITHDRAWN_REGULAR_DEFAULT, WITHDRAWN_REGULAR_VALID, "1.35.8-gke.1796003", WITHDRAWN_OFFERED_ELSEWHERE)
        self.assertEqual(chosen["pin"], "1.35.8-gke.1796003")

    def test_an_entry_of_another_route_that_does_not_parse_is_no_candidate(self):
        chosen = pin.choose(WITHDRAWN_REGULAR_DEFAULT, WITHDRAWN_REGULAR_VALID, WITHDRAWN_RUNNING, ["1.35.9", "latest", OFFERED_ONLY_ELSEWHERE])
        self.assertEqual(chosen["pin"], OFFERED_ONLY_ELSEWHERE)

    def test_a_version_that_does_not_parse_fails_rather_than_misorders(self):
        with self.assertRaises(pin.PinError):
            pin.choose(REGULAR_DEFAULT, REGULAR_VALID + ["1.34.11"], None)
        with self.assertRaises(pin.PinError):
            pin.choose("latest", REGULAR_VALID, None)


class MainTest(unittest.TestCase):
    def test_the_query_drives_both_gcloud_reads_and_the_result_is_a_flat_string_map(self):
        gcloud = _Gcloud(describe={"currentMasterVersion": RUNNING_RAPID})
        code, out, err = _run(gcloud)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(gcloud.calls), 2)
        for argv in gcloud.calls:
            self.assertIn("--project=%s" % PROJECT, argv)
            self.assertIn("--zone=%s" % ZONE, argv)
            self.assertIn("--format=json", argv)
        self.assertIn(CLUSTER, gcloud.calls[1])
        result = json.loads(out)
        self.assertEqual(result["pin"], RUNNING_RAPID)
        self.assertEqual(result["held"], "true")
        self.assertEqual(result["running_master_version"], RUNNING_RAPID)
        self.assertEqual(result["regular_default"], REGULAR_DEFAULT)
        self.assertEqual(result["lag_target"], "1.35.8-gke.1626001")
        for key, value in result.items():
            self.assertIsInstance(value, str, "the external data source takes strings only: %s" % key)

    def test_a_withdrawn_running_patch_is_pinned_to_one_another_route_offers(self):
        gcloud = _Gcloud(server_config=_withdrawn_server_config(), describe={"currentMasterVersion": WITHDRAWN_RUNNING})
        code, out, err = _run(gcloud)
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["pin"], OFFERED_ONLY_ELSEWHERE)
        self.assertEqual(result["held"], "true")
        self.assertEqual(result["lag_target"], "1.35.10-gke.1204000")

    def test_a_cluster_that_does_not_exist_is_a_create(self):
        gcloud = _Gcloud(describe_error=NOT_FOUND)
        code, out, err = _run(gcloud)
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["running_master_version"], "")
        self.assertEqual(result["held"], "false")
        # STABLE's 1.35.6 is off REGULAR and below REGULAR's 1.35.8-gke.1626001,
        # but validMasterVersions does not list it, so GKE may refuse it for a
        # master; RAPID's 1.35.8 patches are newer than REGULAR's. No candidate:
        # the create takes the lag target.
        self.assertEqual(result["pin"], "1.35.8-gke.1626001")
        self.assertEqual(result["lag_target"], "1.35.8-gke.1626001")

    def test_a_describe_failure_that_is_not_not_found_fails_the_read(self):
        # A transient error must not read as "no cluster": that would plan the
        # lag target and ask GKE for the refused bump the hold exists to avoid.
        gcloud = _Gcloud(describe_error="ERROR: (gcloud.container.clusters.describe) ResponseError: code=503, message=backend\n")
        code, out, err = _run(gcloud)
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertIn("describe", err)
        self.assertIn("code=503", err)

    def test_a_failing_server_config_read_fails_the_data_source(self):
        gcloud = _Gcloud(server_config_error="ERROR: (gcloud.container.get-server-config) PERMISSION_DENIED\n")
        code, out, err = _run(gcloud)
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertIn("get-server-config", err)
        self.assertIn("PERMISSION_DENIED", err)

    def test_a_server_config_without_the_channel_fails(self):
        config = _server_config()
        config["channels"] = [entry for entry in config["channels"] if entry["channel"] != "REGULAR"]
        gcloud = _Gcloud(server_config=config, describe_error=NOT_FOUND)
        code, out, err = _run(gcloud)
        self.assertNotEqual(code, 0)
        self.assertIn("REGULAR", err)

    def test_a_regular_entry_without_valid_versions_fails_rather_than_holding(self):
        # An empty list would make every running patch "not carried" and hold
        # the pin for good with exit 0; the document is wrong, so the read fails.
        for missing in (None, []):
            config = _server_config(regular_valid=missing or [])
            if missing is None:
                del [entry for entry in config["channels"] if entry["channel"] == "REGULAR"][0]["validVersions"]
            gcloud = _Gcloud(server_config=config, describe={"currentMasterVersion": RUNNING_REGULAR})
            code, out, err = _run(gcloud)
            self.assertNotEqual(code, 0, repr(missing))
            self.assertEqual(out, "")
            self.assertIn("validVersions", err)

    def test_a_query_missing_a_key_fails(self):
        gcloud = _Gcloud(describe_error=NOT_FOUND)
        code, out, err = _run(gcloud, query={"project": PROJECT, "zone": ZONE})
        self.assertNotEqual(code, 0)
        self.assertIn("cluster", err)
        self.assertEqual(gcloud.calls, [], "nothing is read on a malformed query")


class OfferedRoutesAgreeTest(unittest.TestCase):
    """The pin and the fixture scanner each build "offered by another route"
    from one get-server-config document. If the two sets part, the pin steps
    to a patch the scanner calls drift, or the reverse."""

    def test_the_pin_and_the_scanner_read_the_same_routes(self):
        spec = importlib.util.spec_from_file_location("fleet_fixture_state_for_pin", _REPO_ROOT / "hack" / "fleet-fixture-state.py")
        scanner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scanner)
        for doc in (_server_config(), _withdrawn_server_config()):
            _, _, pin_offered, pin_master = _read_offered(doc)
            self.assertEqual(pin_master, list(doc["validMasterVersions"]))
            self.assertEqual(sorted(pin_offered), sorted(scanner.offered_by_other_routes(doc, pin.CHANNEL)))


def _read_offered(doc):
    gcloud = _Gcloud(server_config=doc)
    pin.gcloud_runner = gcloud
    try:
        return pin.read_server_config(PROJECT, ZONE)
    finally:
        pin.gcloud_runner = subprocess.run


class StackWiringTest(unittest.TestCase):
    def test_the_stack_runs_this_script_through_an_external_data_source(self):
        main_tf = (_FLEET_DIR / "main.tf").read_text()
        self.assertRegex(main_tf, r'data\s+"external"\s+"seeded_b_pin"')
        self.assertIn('"${path.module}/%s"' % _MODULE_PATH.name, main_tf)
        self.assertNotIn(".valid_master_versions", main_tf, "the all-channel list is what put seeded-b on a RAPID patch")
        self.assertNotIn('data "google_container_engine_versions"', main_tf, "the provider has no per-channel valid list; the script reads REGULAR's")
        # The map closes on a line of its own; a `}` inside a "${...}" string
        # does not end it.
        block = re.search(r'data\s+"external"\s+"seeded_b_pin"\s*\{.*?query\s*=\s*\{\n(.*?)\n\s*\}', main_tf, re.DOTALL)
        self.assertIsNotNone(block, "the data source carries a query map")
        query_keys = set(re.findall(r"^\s*(\w+)\s*=", block.group(1), re.MULTILINE))
        self.assertEqual(query_keys, set(pin.QUERY_KEYS), "the query carries exactly what the script reads")


if __name__ == "__main__":
    unittest.main()
